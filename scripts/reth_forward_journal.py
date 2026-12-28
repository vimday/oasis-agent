"""Match forward captures to the original safety history, including resumed windows."""

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from oasis_agent.fastpath.inventory_regime import DEFAULT_REPLENISH_SWAP_GAS, GasProfile
from oasis_agent.fastpath.reth_guard_journal import (
    JOURNAL_NAME,
    SAFETY_NAME,
    _Book,
    journal_admission,
    verify_shadow_journal,
)
from oasis_agent.fastpath.reth_safety import validated_reth_summary
from oasis_agent.fastpath.reth_shadow_monitor import (
    RethShadowConfig,
    VirtualInventoryLedger,
    shadow_ledger_summary,
)
from oasis_agent.fastpath.shadow_guard import GuardState
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts import run_reth_burn_live_shadow as shadow
from scripts.replay_reth_direct_quotes import Frame, _CaptureReader, _file


def _configuration(evidence: _CaptureReader) -> dict[str, object]:
    cfg = evidence.config
    flags = RethShadowConfig.from_flags(
        use_rust_kernel=cfg["use_rust_kernel"],
        enable_split_routing=cfg["enable_split_routing"],
        split_extra_leg_gas=cfg["split_extra_leg_gas"],
        rust_split_mode=cfg["rust_split_mode_requested"],
        bitmap_refresh_blocks=cfg["bitmap_refresh_blocks"],
        bitmap_words_per_venue=cfg["bitmap_words_per_venue"],
        bitmap_max_ticks_per_venue=cfg["bitmap_max_ticks_per_venue"],
        bitmap_ekubo_steps=cfg["bitmap_ekubo_steps"],
    )
    if cfg["rust_split_mode"] != flags.rust_split_mode:
        raise ValueError("conflicting shadow mode")
    gas = GasProfile(cfg["atomic_gas"], cfg["inventory_gas"], DEFAULT_REPLENISH_SWAP_GAS)
    return shadow.journal_configuration(
        evidence.report["source"], evidence.report["panel_sha256"], cfg, flags, gas
    )


def _digest(value: object) -> str:
    return sha256_hex(canonical_json(value))


def _block_claim(evidence: _CaptureReader, frame: Frame, block: dict[str, Any]) -> str:
    # Each admission binds requests up to (but excluding) the next poll, even if
    # that poll was a duplicate, an HTTP error or a conflicting header.
    entries = evidence.entries
    end = frame.header_id
    while end < len(entries) and entries[end]["method"] != "eth_getBlockByNumber":
        end += 1
    safety = block["safety"]
    if (
        safety["evidence_sha256"]
        != shadow.block_evidence_sha256(evidence.config, entries[frame.header_id - 1 : end])
        or safety["parent_hash"] != frame.parent_hash
    ):
        raise ValueError("forward admission contradicts raw evidence")
    return _digest(
        {
            "block_number": frame.number,
            "block_hash": frame.block_hash,
            "timestamp": frame.timestamp,
            "pricing_block": block["pricing_block_number"],
            "collateral_eth_wei": str(frame.collateral_wei),
            "mark_wei": str(frame.exchange_rate_wad),
            "next_burn_reserve_wei": block["next_burn_reserve_wei"],
            "observed_transactions": sorted({tx for tx, _ in frame.burns}),
            "observed_redemptions_wei": str(sum(int(b["eth_wei"]) for b in frame.burns.values())),
            "ledger_sha256": _digest(block["ledger_after"]),
            "rebalance": block["rebalance"],
            "safety": {**safety, "candidate_attribution": _digest(safety["candidate_attribution"])},
        }
    )


@dataclass
class ForwardJournal:
    """Keep only claim digests until all windows of a shared journal are present."""

    path: Path | None = None
    configuration: dict[str, object] = field(default_factory=dict)
    claims: list[str] = field(default_factory=list)
    checkpoints: dict[int, tuple[str, str]] = field(default_factory=dict)
    lock_reason: str | None = None

    def include(self, evidence: _CaptureReader, frames: Sequence[Frame]) -> None:
        report = evidence.report
        # Legacy captures have either no safety data or a complete v1 snapshot.
        # Partial removal of v2 fields must not silently select a weaker verifier.
        if "window_evidence_schema" in evidence.config and not evidence.requires_journal:
            raise ValueError("window evidence requires a v2 safety journal")
        if "slot_poll" in evidence.config and not evidence.requires_journal:
            raise ValueError("slot polling requires a v2 safety journal")
        if "safety" not in report:
            if any("safety" in block for block in report["blocks"]) or any(
                p.exists() or p.is_symlink()
                for p in (evidence.root / SAFETY_NAME, evidence.root / JOURNAL_NAME)
            ):
                raise ValueError("unclaimed shadow safety evidence")
            return
        safety = report["safety"]
        validated_reth_summary(safety)
        if any(
            ("recovery" in block["safety"]) != evidence.requires_journal
            for block in report["blocks"]
        ):
            raise ValueError("inconsistent shadow safety versions")
        if (
            _file(evidence.root / SAFETY_NAME, shadow.MAX_RESPONSE_BYTES) != canonical_json(safety)
            or safety["last_block"] != frames[-1].number
            or safety["block_hash"] != frames[-1].block_hash
            or (report["fault"] is None and safety["status"] in ("locked", "stopped"))
        ):
            raise ValueError("conflicting safety snapshot for forward observation")
        if not evidence.requires_journal:
            return
        self._include_v2(evidence, frames)

    def _include_v2(self, evidence: _CaptureReader, frames: Sequence[Frame]) -> None:
        report = evidence.report
        safety = report["safety"]
        path = evidence.root / JOURNAL_NAME
        config = _configuration(evidence)
        if safety["blocks"] == len(frames):
            self.verify()
            self.path = path
            self.configuration = config
            self.lock_reason = None
            self.claims.clear()
            self.checkpoints.clear()
        elif (
            self.path is None
            or path.exists()
            or path.is_symlink()
            or safety["blocks"] != len(self.claims) + len(frames)
            or canonical_json(config) != canonical_json(self.configuration)
        ):
            raise ValueError("forward windows do not cover one original safety journal")
        self.claims.extend(
            _block_claim(evidence, frame, block)
            for frame, block in zip(frames, report["blocks"], strict=True)
        )
        if report["fault"] is not None:
            self.lock_reason = (
                "reorg_detected"
                if report["fault"]["error_type"] == "ReorgDetected"
                else "observation_failure"
            )
        initial = VirtualInventoryLedger()
        fields = shadow_ledger_summary(initial, initial, None)
        self.checkpoints[len(self.claims) + int(self.lock_reason is not None)] = (
            _digest(safety),
            _digest({key: report["summary"][key] for key in fields}),
        )

    def verify(self) -> None:
        if self.path is None:
            return
        initial = VirtualInventoryLedger()
        window_start = initial
        policy = shadow.default_shadow_policy(initial)
        total = len(self.claims) + int(self.lock_reason is not None)

        def inspect(
            seq: int, event: dict[str, Any], before: GuardState, book: _Book, head: str
        ) -> None:
            nonlocal window_start
            if seq > total or event["stop"] is not False:
                raise ValueError("unexpected safety journal tail")
            if seq > len(self.claims):
                if set(event) != {"faults", "healthy", "hard", "stop", "recovery"} or (
                    event["hard"] is not True or event["faults"] != [self.lock_reason]
                ):
                    raise ValueError("unexpected terminal safety event")
            else:
                if event["hard"] is not False:
                    raise ValueError("unexpected locked block")
                claim = {
                    k: event[k]
                    for k in (
                        "block_number",
                        "block_hash",
                        "timestamp",
                        "pricing_block",
                        "collateral_eth_wei",
                        "mark_wei",
                        "next_burn_reserve_wei",
                        "observed_transactions",
                        "observed_redemptions_wei",
                        "ledger_sha256",
                        "rebalance",
                    )
                }
                claim["safety"] = journal_admission(
                    before, book.guard, event, head, event["proposal_sha256"]
                )
                if _digest(claim) != self.claims[seq - 1]:
                    raise ValueError("forward block disagrees with safety journal")
            if seq in self.checkpoints:
                safety, inventory = self.checkpoints[seq]
                if _digest(book.report(head, policy)) != safety:
                    raise ValueError("forward safety checkpoint mismatch")
                if (
                    _digest(shadow_ledger_summary(window_start, book.ledger, book.mark))
                    != inventory
                ):
                    raise ValueError("forward inventory summary mismatch")
                window_start = book.ledger

        try:
            final = verify_shadow_journal(
                self.path,
                initial=initial,
                policy=policy,
                configuration=self.configuration,
                inspect=inspect,
            )
        except (
            sqlite3.Error,
            OSError,
            LookupError,
            TypeError,
            AttributeError,
            OverflowError,
            RecursionError,
        ) as exc:
            raise ValueError("invalid original forward safety journal") from exc
        if _digest(final) != self.checkpoints[total][0]:
            raise ValueError("truncated forward safety journal")
