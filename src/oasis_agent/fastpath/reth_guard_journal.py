"""Durable, single-writer shadow admission. This module has no RPC or signing interface."""

import json
import os
import re
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from oasis_agent.evidence.sqlite_snapshot import original_rollback_file
from oasis_agent.fastpath.inventory_regime import InventoryRiskPolicy
from oasis_agent.fastpath.reth_attribution import attribute_block
from oasis_agent.fastpath.reth_recovery import (
    SAFETY_V2,
    InventoryProbe,
    Recovery,
    checked_amount,
    recovery_step,
)
from oasis_agent.fastpath.reth_safety import (
    HARD_FAULTS,
    RECENT_LIMIT,
    SOFT_FAULTS,
    TRADE_AMOUNTS,
    checked_trade_total,
    empty_reth_report,
    seal_reth_report,
    validated_reth_summary,
)
from oasis_agent.fastpath.reth_shadow_monitor import (
    BlockObservation,
    BlockShadowEvaluation,
    VirtualInventoryLedger,
    VirtualRebalanceDelta,
)
from oasis_agent.fastpath.shadow_guard import GuardState, advance_guard
from oasis_agent.models.common import canonical_json, sha256_hex

JOURNAL_NAME = "shadow-safety.sqlite3"
SAFETY_NAME = "safety-report.json"
MAX_HEAD_AGE_S = 36
MAX_EVENT_BYTES = 4 * 1024 * 1024


def _digest(value: object) -> str:
    return sha256_hex(canonical_json(value))


def _proof_kind(
    guard: GuardState,
    probe: InventoryProbe,
    *,
    trades: int,
    refill_net: int,
    burns: bool,
    projected_reth: int,
    mark: int,
    remaining_collateral: int,
) -> str:
    """Derive the proof from the candidate flows, including those held in probation."""
    if trades:
        return "inventory"
    if refill_net > 0:
        # A fill-limit halt can coincide with collateral exhaustion. Replenishment
        # proves recovery only if even the enlarged position can be redeemed.
        if guard.allows_shadow or projected_reth * mark <= remaining_collateral * 10**18:
            return "rebalance"
        return "none"
    if not burns and probe.status == "verified":
        return "probe"
    return "none"


def _unchanged(
    proposal: BlockShadowEvaluation, opening: VirtualInventoryLedger
) -> BlockShadowEvaluation:
    """Keep model comparisons while removing every simulated balance change."""
    return replace(
        proposal,
        ledger_before=opening,
        ledger_after=opening,
        rebalance=VirtualRebalanceDelta(False, 0, 0, 0, "guard_blocked"),
        burn_comparisons=tuple(
            replace(
                row,
                virtual_fill_applied=False,
                virtual_fill_status="guard_blocked",
                virtual_fill_reth_wei=0,
                virtual_fill_eth_received_wei=0,
                virtual_fill_replacement_cost_wei=0,
                virtual_fill_gas_cost_wei=0,
                virtual_fill_bribe_wei=0,
                virtual_fill_profit_wei=0,
            )
            if row.virtual_fill_applied
            else row
            for row in proposal.burn_comparisons
        ),
    )


@dataclass(frozen=True, slots=True)
class _Book:
    ledger: VirtualInventoryLedger
    guard: GuardState = field(default_factory=GuardState)
    block: int | None = None
    block_hash: str | None = None
    timestamp: int | None = None
    mark: int | None = None
    blocks: int = 0
    blocked: int = 0
    count: int = 0
    trades: tuple[dict[str, object], ...] = field(default_factory=tuple)
    mtm: int = 0
    trade_net: int = 0
    rebalance_net: int = 0
    last_net: int = 0
    pricing_block: int | None = None
    collateral: int | None = None
    reserve: int | None = None
    recovery: Recovery | None = None

    def report(self, head: str, policy: InventoryRiskPolicy) -> dict[str, object]:
        body = empty_reth_report()
        del body["report_sha256"]
        body.update(self.guard.to_dict())
        body["journal_sha256"] = head
        if self.recovery is not None:
            body.update(schema=SAFETY_V2, recovery=self.recovery.to_dict())
        if self.blocks:
            body.update(
                blocks=self.blocks,
                blocked_blocks=self.blocked,
                trade_count=self.count,
                last_block=self.block,
                last_timestamp=self.timestamp,
                block_hash=self.block_hash,
                pricing_block=self.pricing_block,
                collateral_eth_wei=str(self.collateral),
                next_burn_reserve_wei=str(self.reserve),
                dust_wei=str(max(self.ledger.min_dust_sentinel_wei, policy.min_dust_sentinel_wei)),
                unrebalanced_fills=self.ledger.unrebalanced_fill_count,
                max_unrebalanced_fills=policy.max_unrebalanced_fills,
                recent_trades=list(self.trades),
                inventory_reth_wei=str(self.ledger.reth_balance_wei),
                inventory_eth_wei=str(self.ledger.eth_balance_wei),
                mark_wei=str(self.mark),
                inventory_mtm_wei=str(self.mtm),
                trade_net_wei=str(self.trade_net),
                rebalance_net_wei=str(self.rebalance_net),
                net_profit_wei=str(self.mtm + self.trade_net + self.rebalance_net),
                last_net_profit_wei=str(self.last_net),
            )
        return validated_reth_summary(seal_reth_report(body))

    def replay(self, event: dict[str, Any]) -> _Book:
        """Reduce admitted flows again on open. Never load a serialized balance checkpoint."""
        if self.guard.status in ("locked", "stopped"):
            raise ValueError("terminal shadow guard")
        if not isinstance(event["faults"], list) or (event["faults"] and event["healthy"]):
            raise ValueError("invalid journal fault classification")
        if not event["stop"]:
            allowed = HARD_FAULTS | SOFT_FAULTS if event["hard"] else SOFT_FAULTS
            if not set(event["faults"]) <= allowed or (
                event["hard"] and not HARD_FAULTS.intersection(event["faults"])
            ):
                raise ValueError("invalid journal halt reason")
        recovery = None
        if "recovery" in event:
            supplied = Recovery.read(event["recovery"])
            evidence = "none"
            if not event["stop"] and not event["hard"]:
                observed = _proof_kind(
                    self.guard,
                    supplied.probe,
                    trades=event["candidate_trades"],
                    refill_net=checked_amount(event["candidate_rebalance_net_wei"], signed=True),
                    burns=bool(event["observed_transactions"]),
                    projected_reth=checked_amount(event["projected_reth_wei"]),
                    mark=checked_amount(event["mark_wei"]),
                    remaining_collateral=checked_amount(event["collateral_eth_wei"])
                    - checked_amount(event["observed_redemptions_wei"]),
                )
                if ("probe_unprofitable" in event["faults"]) != (
                    observed == "none" and supplied.probe.status == "unprofitable"
                ):
                    raise ValueError("inconsistent probe rejection")
                if not event["faults"]:
                    evidence = observed
            guard, recovery = recovery_step(
                self.guard,
                self.recovery,
                faults=tuple(event["faults"]),
                evidence=evidence,
                probe=supplied.probe,
                hard=event["hard"],
                stop=event["stop"],
            )
            if recovery != supplied or event["healthy"] is not (recovery.evidence != "none"):
                raise ValueError("inconsistent journal recovery")
        else:
            if (
                self.recovery is not None
                or "probe_unprofitable" in event["faults"]
                or {
                    "candidate_trades",
                    "candidate_rebalance_net_wei",
                    "observed_redemptions_wei",
                    "projected_reth_wei",
                }.intersection(event)
            ):
                raise ValueError("shadow journal version regression")
            guard = advance_guard(
                self.guard,
                faults=tuple(event["faults"]),
                healthy=event["healthy"],
                hard=event["hard"],
                stop=event["stop"],
            )
        if guard.status in ("locked", "stopped"):
            return replace(self, guard=guard, recovery=recovery)
        number, block_hash = event["block_number"], event["block_hash"]
        faults = event["faults"]
        if (
            not all(
                re.fullmatch("[a-f0-9]{64}", event[key])
                for key in ("proposal_sha256", "evidence_sha256")
            )
            or type(event["observed_at"]) is not int
            or type(event["pricing_block"]) is not int
            or event["pricing_block"] not in (number, number - 1)
            or (("post_state_only" in faults) != (event["pricing_block"] == number))
            or (
                ("stale_head" in faults)
                == (0 <= event["observed_at"] - event["timestamp"] <= MAX_HEAD_AGE_S)
            )
            or (("coverage_gap" in faults) != (self.block is not None and number > self.block + 1))
        ):
            raise ValueError("invalid journal block evidence")
        if (
            type(number) is not int
            or number < 0
            or not re.fullmatch("0x[0-9a-f]{64}", block_hash)
            or not re.fullmatch("0x[0-9a-f]{64}", event["parent_hash"])
            or block_hash == event["parent_hash"]
            or type(event["timestamp"]) is not int
            or event["timestamp"] <= (self.timestamp or 0)
            or (
                self.block is not None
                and (
                    number <= self.block
                    or block_hash == self.block_hash
                    or (number == self.block + 1 and self.block_hash != event["parent_hash"])
                )
            )
        ):
            raise ValueError("invalid journal block continuity")
        admitted = self.guard.allows_shadow and guard.allows_shadow and not faults
        transactions = event["observed_transactions"]
        if (
            not isinstance(transactions, list)
            or any(
                not isinstance(tx, str) or not re.fullmatch("0x[0-9a-f]{64}", tx)
                for tx in transactions
            )
            or transactions != sorted(set(transactions))
            or not isinstance(event["trades"], list)
            or not {row["tx_hash"] for row in event["trades"]} <= set(transactions)
        ):
            raise ValueError("invalid journal transaction evidence")
        if not admitted and (event["trades"] or event["rebalance"]["executed"]):
            raise ValueError("blocked shadow balance mutation")
        mark = checked_amount(event["mark_wei"])
        collateral = checked_amount(event["collateral_eth_wei"])
        reserve = checked_amount(event["next_burn_reserve_wei"])
        if ("collateral_depleted" in faults) != (collateral * 10**18 < mark):
            raise ValueError("journal collateral mismatch")
        if recovery:
            proposed = event["candidate_trades"]
            projected = checked_amount(event["projected_reth_wei"])
            redeemed = checked_amount(event["observed_redemptions_wei"])
            refill_net = checked_amount(event["candidate_rebalance_net_wei"], signed=True)
            proof = recovery.evidence
            probe = recovery.probe
            if (
                (
                    (proof == "inventory" or recovery.action == "candidate_rejected")
                    and not transactions
                )
                or type(proposed) is not int
                or proposed < 0
                or (proposed and not transactions)
                or (not transactions and redeemed)
                or (admitted and proposed != len(event["trades"]))
                or (proof == "rebalance" and projected <= self.ledger.reth_balance_wei)
                or (admitted and bool(event["trades"]) != (proof == "inventory"))
                or (admitted and proof == "rebalance" and not event["rebalance"]["executed"])
                or (
                    probe.status == "verified"
                    and (
                        event["pricing_block"] != number - 1
                        or "stale_head" in faults
                        or (probe.size or 0) > self.ledger.usable_reth_wei
                        or (probe.size or 0) * mark > collateral * 10**18
                    )
                )
            ):
                raise ValueError("invalid journal recovery evidence")
        opening = self.ledger.nav_eth_wei(self.mark or mark)
        mtm = self.ledger.nav_eth_wei(mark) - opening
        ledger = self.ledger
        trades = []
        for trade in event["trades"]:
            before = ledger.nav_eth_wei(mark)
            ledger = ledger.apply_virtual_burn(
                int(trade["reth_burned_wei"]),
                int(trade["eth_received_wei"]),
                int(trade["gas_cost_wei"]),
                int(trade["bribe_wei"]),
                replacement_cost_wei=int(trade["replacement_cost_wei"]),
            )
            if ledger.nav_eth_wei(mark) - before != int(trade["net_profit_wei"]):
                raise ValueError("trade reconciliation failed")
            trades.append({"block_number": number, **trade})
        trade_net = ledger.nav_eth_wei(mark) - opening - mtm
        if checked_trade_total(trades, len(trades), number) != trade_net:
            raise ValueError("incoherent journal contribution")
        delta = event["rebalance"]
        cost, gas, received = (
            checked_amount(delta[k]) for k in ("eth_spent_wei", "gas_cost_wei", "reth_acquired_wei")
        )
        if type(delta["executed"]) is not bool or (
            not delta["executed"] and (cost or gas or received)
        ):
            raise ValueError("invalid journal rebalance")
        if delta["executed"]:
            if not cost or not received or cost + gas + reserve > ledger.usable_eth_wei:
                raise ValueError("unfunded journal rebalance")
            ledger = replace(
                ledger,
                eth_balance_wei=ledger.eth_balance_wei - cost - gas,
                reth_balance_wei=ledger.reth_balance_wei + received,
                cumulative_gas_spent_wei=ledger.cumulative_gas_spent_wei + gas,
                cumulative_realized_virtual_profit_wei=(
                    ledger.cumulative_realized_virtual_profit_wei - gas
                ),
                cumulative_rebalance_eth_spent_wei=ledger.cumulative_rebalance_eth_spent_wei + cost,
                cumulative_rebalance_reth_acquired_wei=(
                    ledger.cumulative_rebalance_reth_acquired_wei + received
                ),
                cumulative_rebalance_gas_spent_wei=ledger.cumulative_rebalance_gas_spent_wei + gas,
                virtual_rebalances_count=ledger.virtual_rebalances_count + 1,
                unrebalanced_fill_count=0,
                last_rebal_timestamp_s=event["timestamp"],
            )
        net = ledger.nav_eth_wei(mark) - opening
        if (
            recovery
            and admitted
            and (projected != ledger.reth_balance_wei or refill_net != net - mtm - trade_net)
        ):
            raise ValueError("inconsistent admitted recovery flows")
        if _digest(ledger.to_dict()) != event["ledger_sha256"] or str(net) != event["net_wei"]:
            raise ValueError("journal reconciliation failed")
        return _Book(
            ledger=ledger,
            guard=guard,
            block=number,
            block_hash=block_hash,
            timestamp=event["timestamp"],
            mark=mark,
            blocks=self.blocks + 1,
            blocked=self.blocked + int(not admitted),
            count=self.count + len(trades),
            trades=(*self.trades, *trades)[-RECENT_LIMIT:],
            mtm=self.mtm + mtm,
            trade_net=self.trade_net + trade_net,
            rebalance_net=self.rebalance_net + net - mtm - trade_net,
            last_net=net,
            pricing_block=event["pricing_block"],
            collateral=collateral,
            reserve=reserve,
            recovery=recovery,
        )


def journal_admission(
    before: GuardState,
    after: GuardState,
    event: dict[str, Any],
    head: str,
    attribution: object,
) -> dict[str, Any]:
    """Publish the same admission projection when writing and auditing an event."""
    return {
        "before": before.to_dict(),
        "after": after.to_dict(),
        "admitted": event["recovery"]["action"] == "admitted",
        "faults": event["faults"],
        "healthy": event["healthy"],
        "recovery": event["recovery"],
        "journal_sha256": head,
        "evidence_sha256": event["evidence_sha256"],
        "parent_hash": event["parent_hash"],
        "observed_at": event["observed_at"],
        "candidate_attribution": attribution,
        "admitted_nav_delta_wei": None if event["hard"] or event["stop"] else event["net_wei"],
    }


class _JournalState:
    """Shared event reduction for restart and read-only verification."""

    def __init__(
        self,
        initial: VirtualInventoryLedger,
        policy: InventoryRiskPolicy,
        configuration: dict[str, object],
    ) -> None:
        self.policy = policy
        self._probe_size = configuration.get("probe_size_reth_wei")
        self._hashes: set[str] = set()
        self._burns: set[str] = set()
        self.book = _Book(initial)
        self.head = _digest(
            {
                "schema": "reth_guard_v1",
                "config": configuration,
                "policy": asdict(policy),
                "initial": initial.to_dict(),
            }
        )

    def _restore(
        self,
        db: sqlite3.Connection,
        inspect: Callable[[int, dict[str, Any], GuardState, _Book, str], None] | None = None,
    ) -> dict[str, object]:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("corrupt shadow journal")
        rows = db.execute("SELECT seq, body, digest FROM events ORDER BY seq")
        for index, (seq, raw, expected) in enumerate(rows, 1):
            if (
                type(seq) is not int
                or seq != index
                or not isinstance(raw, bytes)
                or len(raw) > MAX_EVENT_BYTES
                or sha256_hex(bytes.fromhex(self.head) + raw) != expected
            ):
                raise ValueError("journal digest or configuration mismatch")
            event = json.loads(raw)
            if type(event) is not dict or canonical_json(event) != raw:
                raise ValueError("noncanonical journal event")
            self._check_probe_size(event)
            before = self.book.guard
            self.book = self.book.replay(event)
            self._remember(event)
            self.head = expected
            if inspect is not None:
                inspect(seq, event, before, self.book, expected)
        if db.execute("SELECT id, head FROM cursor").fetchall() != [(1, self.head)]:
            raise ValueError("journal truncated or configuration mismatch")
        return self.report()

    def _check_probe_size(self, event: dict[str, Any]) -> None:
        if "recovery" in event:
            size = Recovery.read(event["recovery"]).probe.size
            if size is not None and size != self._probe_size:
                raise ValueError("journal probe size mismatch")

    def _remember(self, event: dict[str, Any]) -> None:
        if event["stop"] or event["hard"]:
            return
        txs = event["observed_transactions"]
        if event["block_hash"] in self._hashes or not self._burns.isdisjoint(txs):
            raise ValueError("repeated journal evidence")
        self._hashes.update((event["parent_hash"], event["block_hash"]))
        self._burns.update(txs)

    def report(self) -> dict[str, object]:
        return self.book.report(self.head, self.policy)


def verify_shadow_journal(
    path: Path,
    *,
    initial: VirtualInventoryLedger,
    policy: InventoryRiskPolicy,
    configuration: dict[str, object],
    inspect: Callable[[int, dict[str, Any], GuardState, _Book, str], None],
) -> dict[str, object]:
    """Replay the original database in one read transaction, without resuming its writer."""
    state = _JournalState(initial, policy, configuration)
    with (
        original_rollback_file(path),
        closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0)) as db,
    ):
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        return state._restore(db, inspect)


class ShadowJournal(_JournalState):
    """Persist a decision before publishing it. Existing databases require explicit resume."""

    def __init__(
        self,
        path: Path,
        *,
        resume: bool,
        initial: VirtualInventoryLedger,
        policy: InventoryRiskPolicy,
        configuration: dict[str, object],
    ) -> None:
        self.path = path
        super().__init__(initial, policy, configuration)
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError("unsafe shadow journal path")
        if not resume:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        if not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError("original shadow journal required")
        self._original = path.stat()
        self.db = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=0)
        try:
            self.db.execute("PRAGMA trusted_schema=OFF")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("PRAGMA locking_mode=EXCLUSIVE")
            self.db.execute("BEGIN EXCLUSIVE")
            if resume:
                self._restore(self.db)
            else:
                self.db.execute("CREATE TABLE cursor (id INTEGER PRIMARY KEY, head TEXT NOT NULL)")
                self.db.execute("INSERT INTO cursor VALUES (1, ?)", (self.head,))
                self.db.execute(
                    "CREATE TABLE events (seq INTEGER PRIMARY KEY, body BLOB NOT NULL,"
                    " digest TEXT NOT NULL UNIQUE)"
                )
            self.db.commit()
        except sqlite3.Error, ValueError, TypeError, KeyError, OverflowError, RecursionError:
            self.db.close()
            raise

    def close(self) -> None:
        self.db.close()

    def _append(self, event: dict[str, Any]) -> None:
        if (
            not os.path.samestat(self._original, self.path.lstat())
            or self.path.stat().st_nlink != 1
        ):
            raise ValueError("shadow journal replaced")
        raw = canonical_json(event)
        if len(raw) > MAX_EVENT_BYTES:
            raise ValueError("oversized shadow event")
        digest = sha256_hex(bytes.fromhex(self.head) + raw)
        self._check_probe_size(event)
        book = self.book.replay(event)
        book.report(digest, self.policy)
        with self.db:
            if (
                self.db.execute(
                    "UPDATE cursor SET head=? WHERE id=1 AND head=?", (digest, self.head)
                ).rowcount
                != 1
            ):
                raise ValueError("shadow writer conflict")
            self.db.execute("INSERT INTO events(body,digest) VALUES (?,?)", (raw, digest))
        self.book, self.head = book, digest
        self._remember(event)

    def lock(self, reason: str, *, stop: bool = False) -> None:
        if self.book.guard.status not in ("stopped", "locked"):
            _, recovery = recovery_step(
                self.book.guard,
                self.book.recovery,
                faults=(reason,),
                evidence="none",
                probe=InventoryProbe(),
                hard=True,
                stop=stop,
            )
            self._append(
                {
                    "faults": [reason],
                    "healthy": False,
                    "hard": True,
                    "stop": stop,
                    "recovery": recovery.to_dict(),
                }
            )

    def assess(
        self,
        observation: BlockObservation,
        proposal: BlockShadowEvaluation,
        *,
        parent_hash: str,
        observed_at: int,
        evidence_sha256: str,
        inventory_gas: int,
        probe: InventoryProbe,
        probe_disagreement: bool,
        stop: bool = False,
    ) -> tuple[BlockShadowEvaluation, dict[str, Any]]:
        """Stage a whole block. Only a verified positive inventory leg may enter the book."""
        before = self.book
        attribution = attribute_block(
            observation, proposal, self.policy, previous_mark_wei=before.mark
        )
        detail = attribution.to_dict()
        hard = list(attribution.integrity_faults)
        expected_reserve = inventory_gas * max(
            self.policy.target_rebal_base_fee_wei,
            before.ledger.rebalance_base_fee_ceiling_wei,
            observation.base_fee_wei,
        )
        if observation.pricing_block_number is None:
            hard.append("pricing_block_mismatch")
        if proposal.inventory_gas_units != inventory_gas or proposal.next_burn_reserve_wei != max(
            expected_reserve, before.ledger.peak_burn_gas_wei
        ):
            hard.append("reserve_mismatch")
        faults = list(attribution.faults)
        if proposal.ledger_before != before.ledger:
            hard.append("opening_ledger_mismatch")
        if (
            probe_disagreement
            or proposal.rust_parity_mismatches
            or proposal.rust_split_parity_mismatches
            or proposal.rust_bitmap_parity_mismatches
            or (
                proposal.unified_rust_block_audit
                and proposal.unified_rust_block_audit.parity_mismatches
            )
        ):
            hard.append("kernel_disagreement")
        txs = sorted({row.tx_hash for row in observation.observed_burns})
        if observation.block_hash in self._hashes or not self._burns.isdisjoint(txs):
            hard.append("replayed_evidence")
        if observation.block_hash == parent_hash or (
            before.block is not None
            and (
                observation.block_number <= before.block
                or observation.block_hash == before.block_hash
                or observation.timestamp <= (before.timestamp or 0)
                or (
                    observation.block_number == before.block + 1
                    and parent_hash != before.block_hash
                )
            )
        ):
            hard.append("chain_discontinuity")
        if before.block is not None and observation.block_number > before.block + 1:
            faults.append("coverage_gap")
        if not 0 <= observed_at - observation.timestamp <= MAX_HEAD_AGE_S:
            faults.append("stale_head")
        if observation.pricing_block_number == observation.block_number:
            faults.append("post_state_only")
        if observation.reth_total_collateral_wei * 10**18 < observation.exchange_rate_wad:
            faults.append("collateral_depleted")
        cost = observation.best_dex_effective_cost_wad
        if cost is None or observation.best_dex_liquidity == 0:
            faults.append("missing_liquidity")
        elif cost >= observation.exchange_rate_wad:
            faults.append("spread_closed")
        if any(
            row.virtual_fill_status == "skipped_dust_sentinel_guard"
            for row in proposal.burn_comparisons
        ):
            faults.append("dust_sentinel_breach")
        if probe.size is not None and probe.size != proposal.probe_size_reth_wei:
            hard.append("quote_mismatch")
        if (
            "stale_head" in faults
            or "post_state_only" in faults
            or ("insufficient_dex_depth" in faults and (not txs or proposal.rebalance.executed))
        ):
            probe = InventoryProbe()
        if (
            proposal.burn_comparisons
            and not attribution.trade_count
            and all(
                max(row.inventory_ev_wei, row.atomic_ev_wei) <= 0
                for row in proposal.burn_comparisons
            )
        ):
            faults.append("no_positive_ev")
        redeemed = sum(burn.eth_wei for burn in observation.observed_burns)
        projected = proposal.ledger_after.reth_balance_wei
        evidence = _proof_kind(
            before.guard,
            probe,
            trades=attribution.trade_count,
            refill_net=attribution.rebalance_net_wei or 0,
            burns=bool(proposal.burn_comparisons),
            projected_reth=projected,
            mark=observation.exchange_rate_wad,
            remaining_collateral=observation.reth_total_collateral_wei - redeemed,
        )
        if evidence == "none" and probe.status == "unprofitable":
            faults.append("probe_unprofitable")
        reasons = list(dict.fromkeys([*hard, *faults]))
        _, recovery = recovery_step(
            before.guard,
            before.recovery,
            faults=tuple(reasons),
            evidence="none" if reasons or stop else evidence,
            probe=probe,
            hard=bool(hard),
            stop=stop,
        )
        admitted = recovery.action == "admitted"
        result = proposal if admitted else _unchanged(proposal, before.ledger)
        trades = (
            [
                {k: row[k] for k in ("tx_hash", "log_index", *TRADE_AMOUNTS)}
                for row in detail["trades"]
            ]
            if admitted
            else []
        )
        mark = observation.exchange_rate_wad
        net = result.ledger_after.nav_eth_wei(mark) - before.ledger.nav_eth_wei(before.mark or mark)
        event = {
            "block_number": observation.block_number,
            "block_hash": observation.block_hash,
            "parent_hash": parent_hash,
            "timestamp": observation.timestamp,
            "observed_at": observed_at,
            "pricing_block": observation.pricing_block_number,
            "collateral_eth_wei": str(observation.reth_total_collateral_wei),
            "next_burn_reserve_wei": str(proposal.next_burn_reserve_wei),
            "mark_wei": str(mark),
            "evidence_sha256": evidence_sha256,
            "proposal_sha256": _digest(detail),
            "observed_transactions": txs,
            "candidate_trades": attribution.trade_count,
            "candidate_rebalance_net_wei": str(attribution.rebalance_net_wei or 0),
            "projected_reth_wei": str(projected),
            "observed_redemptions_wei": str(redeemed),
            "faults": reasons,
            "healthy": recovery.evidence != "none",
            "recovery": recovery.to_dict(),
            "hard": bool(hard),
            "stop": stop,
            "trades": trades,
            "rebalance": result.rebalance.to_dict(),
            "ledger_sha256": _digest(result.ledger_after.to_dict()),
            "net_wei": str(net),
        }
        self._append(event)
        return result, journal_admission(before.guard, self.book.guard, event, self.head, detail)
