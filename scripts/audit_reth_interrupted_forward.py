"""Audit complete rETH frames before a terminal HTTP error or conflicting head.

This offline command never produces gate results or a resumable session. It verifies
the failed request and original budget too. A partial block, unretained response,
different failure stage or any activity after the failure is out of scope.
"""

import argparse
import json
import re
import sqlite3
import sys
from collections import Counter
from collections.abc import Sequence
from itertools import chain
from pathlib import Path
from typing import Any

from oasis_agent.fastpath.burn_competition import classify_burners
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts import run_reth_burn_live_shadow as shadow
from scripts.reconstruct_reth_burn_executable_quotes import decode_all_receipt_fills
from scripts.replay_reth_direct_quotes import (
    POOL_IDS,
    Frame,
    SynchronousReceipts,
    _CaptureReader,
    _decode_poll,
    _Evidence,
    _int,
    _utc_ms,
)
from scripts.replay_reth_forward import _check_window_timing, _read_capture
from scripts.reth_forward_availability import fixed_quote_status, quote_availability
from scripts.reth_forward_headers import HeaderAudit
from scripts.reth_forward_journal import ForwardJournal
from scripts.reth_natural_gate import check_closing_prices


class _InterruptedPoll(_CaptureReader):
    """A sibling of the complete-session reader, never accepted by replay_forward."""

    def _expected_frames(self, report: dict[str, Any]) -> int:
        limit = _int(report["config"]["max_blocks"], "block count", 10_000)
        count = _int(report["summary"]["blocks_observed"], "observed blocks", limit)
        status = _int(report["evidence"][-1]["status_code"], "terminal HTTP status", 599)
        safety = report["safety"]
        if status == 200:
            if self.header_audit is None or "slot_poll" not in self.config:
                raise ValueError("conflicting head needs slot polling and mainnet header checks")
            kind = "ReorgDetected"
            detail = f"block {safety['last_block']} hash changed"
            reason = "reorg_detected"
        elif status >= 400:
            kind = "RateLimited" if status == 429 else "HttpStatus"
            detail = f"HTTP {status}"
            reason = "observation_failure"
        else:
            raise ValueError("unsupported terminal poll status")
        fault = {"stage": "poll_head", "error_type": kind, "detail": detail}
        if (
            not 0 < count < limit
            or report["fault"] != fault
            or report["stop_reason"] != f"fault:{kind}"
            or safety["status"] != "locked"
            or reason not in safety["reasons"]
        ):
            raise ValueError("expected locked session interrupted while polling head")
        self.http_status = status
        return count

    def _conflicting_head(self, last: Frame) -> dict[str, Any]:
        # Never replace the frame, continue the first stream, or resolve the fork locally.
        raw = self._take_result("eth_getBlockByNumber", ["latest", False])
        HeaderAudit().header(raw)
        other = _decode_poll(raw, synchronous=True)
        last.check_slot_time(other["timestamp"], same_height=True)
        if (
            other["block_number"] != last.number
            or other["block_hash"] == last.block_hash
            or other["parent_hash"] != last.parent_hash
            or other["timestamp"] * 1000 > _utc_ms(self.report["retrieved_at"])
        ):
            raise ValueError("expected two different headers at the same height and parent")
        return {
            "block_number": last.number,
            "observed_hash": last.block_hash,
            "conflicting_hash": other["block_hash"],
            "parent_hash": last.parent_hash,
            "observed_timestamp": last.timestamp,
            "conflicting_timestamp": other["timestamp"],
            "observed_header_id": last.header_id,
            "conflicting_header_id": self.index,
            "undisputed_frames": self.expected_frames - 1,
            "canonical_hash": None,
        }

    def _finish_polls(self, last: Frame, polls: int) -> int:
        # Repeated polls are legitimate only for the exact last observed head.
        while self.index + 1 < len(self.entries):
            raw = self.take("eth_getBlockByNumber", ["latest", False])
            last.check_repeat(_decode_poll(raw, synchronous=True))
            polls += 1
        if self.http_status == 200:
            self.head_conflict = self._conflicting_head(last)
        else:
            self._exchange("eth_getBlockByNumber", ["latest", False], self.http_status)
        return polls + 1


def _target_activity(
    frames: Sequence[Frame], raw: SynchronousReceipts, sizes: set[str]
) -> dict[str, Any]:
    """Limit both sides of the diagnostic to this interval. Never price a fill here."""
    events: list[dict[str, Any]] = []
    offers: Counter[str] = Counter()
    parent = None
    for frame in frames:
        rows = raw.natural_events[frame.number]
        events.extend(rows)
        for row in rows:
            if row["direction"] == "eth_to_reth":
                offers[fixed_quote_status(parent, frame, row, sizes)] += 1
        parent = frame
    buys = [e for e in events if e["direction"] == "eth_to_reth"]
    hits = sum(e["reth_out_wei"] in sizes for e in buys)
    return {
        "target_swaps": len(events),
        "target_transactions": len({e["tx_hash"] for e in events}),
        "by_pool": {pid: sum(e["pool_id"] == pid for e in events) for pid in POOL_IDS},
        "pools_with_buys": len({e["pool_id"] for e in buys}),
        "forward_events": len(buys),
        "exact_quantity_hits_only": hits,
        "quantity_hit_rate_bps": hits * 10_000 // len(buys) if buys else None,
        "fixed_quote_status_counts": dict(offers),
    }


def _audit(
    evidence: _InterruptedPoll, pin: str, expected_blocks: int, preceding_windows: Sequence[Path]
) -> dict[str, Any]:
    report = evidence.report
    if (
        not evidence.natural
        or evidence.plan is None
        or evidence.config["max_blocks"] != expected_blocks
    ):
        raise ValueError("expected the declared length and complete natural scans")
    # Replay the whole journal once. Only the interrupted window contributes to diagnostics.
    history = ForwardJournal()
    prior: Frame | None = None
    prefix: list[dict[str, Any]] = []
    transactions: set[str] = set()
    complete = (
        _Evidence(path, pin, verify_headers=evidence.header_audit is not None)
        for path in preceding_windows
    )
    for window in chain(complete, (evidence,)):
        if preceding_windows and (
            not window.natural
            or not window.requires_journal
            or window.report["safety"]["blocks"] != len(history.claims) + window.expected_frames
        ):
            raise ValueError("expected every resumed window of one original safety journal")
        raw = SynchronousReceipts()
        frames, ledger, panel, receipts = _read_capture(window, raw, prior, journal=history)
        if prior is not None:
            _check_window_timing(prefix[-1], ledger, started_at=window.report["started_at"])
            if frames[0].number != prior.number + 1 or frames[0].parent_hash != prior.block_hash:
                raise ValueError("nonconsecutive resumed windows")
        fills = decode_all_receipt_fills(panel, receipts, classify_burners(panel))
        if len(fills) != len(receipts) or {f["tx_hash"] for f in fills} != receipts.keys():
            raise ValueError("incomplete burn receipt projection")
        for frame in frames:
            if preceding_windows:
                txs = {tx.lower() for tx in raw.headers[frame.number]["transactions"]}
                if not transactions.isdisjoint(txs):
                    raise ValueError("repeated transaction across resumed windows")
                transactions.update(txs)
            check_closing_prices(prior, frame, raw.natural_events[frame.number])
            prior = frame
        if window is not evidence:
            prefix.append(
                {
                    "shadow_file_sha256": window.file_hash,
                    "shadow_report_sha256": window.report["report_sha256"],
                    "safety_report_sha256": window.report["safety"]["report_sha256"],
                    "from_block": frames[0].number,
                    "to_block": frames[-1].number,
                    "retrieved_at": window.report["retrieved_at"],
                    "capture_requests": window.index,
                    "ledger_tail_sha256": ledger["ledger_tail_sha256"],
                    "last_reservation_ms": ledger["last_reservation_ms"],
                    "min_interval_ms": ledger["min_interval_ms"],
                }
            )
    history.verify()
    if prefix:
        ledger["preceding_windows"] = prefix
    sizes = set(evidence.plan["sizes_wei"])
    if evidence.head_conflict is not None:
        ledger["head_conflict"] = evidence.head_conflict
        # Keep the complete observed stream above the diagnostic cut. Neither branch
        # can supply a verified child for the last parent in the common prefix.
        common = frames[:-1]
        ledger["undisputed"] = {
            "blocks": len(common),
            "to_block": common[-1].number if common else None,
            **_target_activity(common, raw, sizes),
            "availability": quote_availability(common, multitick=True),
        }
    data = {
        "schema": "oasis.reth-interrupted-forward-audit.v1",
        "scope": "completed_frames_before_terminal_poll_failure",
        "status": "interrupted",
        "chain_id": report["chain_id"],
        "expected_direct_plan_sha256": pin,
        "shadow_report_sha256": report["report_sha256"],
        "shadow_file_sha256": evidence.file_hash,
        "shadow_source_sha256": evidence.source_hash,
        "safety_report_sha256": report["safety"]["report_sha256"],
        "guard_status": report["safety"]["status"],
        "started_at": report["started_at"],
        "retrieved_at": report["retrieved_at"],
        "expected_blocks": expected_blocks,
        "observed_blocks": len(frames),
        "missing_blocks": expected_blocks - len(frames),
        "from_block": frames[0].number,
        "parent_hash": frames[0].parent_hash,
        "to_block": frames[-1].number,
        "head_hash": frames[-1].block_hash,
        "http_status": evidence.http_status,
        "failed_poll": evidence.entries[-1],
        "capture_requests": evidence.index,
        "header_audit": evidence.header_audit.summary() if evidence.header_audit else None,
        "burns": len(panel.burns),
        "burn_receipts": len(receipts),
        "burn_venue_classes": dict(Counter(f["venue_class"] for f in fills)),
        "scan": {
            "blocks": len(raw.natural_log_ids),
            "manager_logs": raw.manager_counts["logs"],
            "ekubo_swaps": raw.manager_counts["ekubo_swaps"],
            "univ4_swaps": raw.manager_counts["univ4_swaps"],
            "swap_transactions": raw.manager_counts["swap_transactions"],
            "blocks_with_swaps": raw.manager_counts["blocks_with_swaps"],
            **_target_activity(frames, raw, sizes),
        },
        "availability": quote_availability(frames, multitick=True),
        **ledger,
        "requests_used": 0,
        "acceptance_evaluated": False,
        "counts_toward_5bps_gate": False,
        "promotion_evaluated": False,
        "execution_eligible": False,
        "release_permitted": False,
    }
    return {**data, "report_sha256": sha256_hex(canonical_json(data))}


def audit_interrupted(
    path: Path,
    expected_plan_sha256: str,
    *,
    expected_blocks: int,
    verify_mainnet_headers: bool = False,
    preceding_windows: Sequence[Path] = (),
) -> dict[str, Any]:
    """Validate all reservations and bytes through the terminal head poll."""
    if (
        not isinstance(expected_plan_sha256, str)
        or not re.fullmatch("[0-9a-f]{64}", expected_plan_sha256)
        or type(expected_blocks) is not int
        or not 1 < expected_blocks <= 10_000
        or type(verify_mainnet_headers) is not bool
    ):
        raise ValueError("expected an external plan hash, length and boolean verification option")
    try:
        capture = _InterruptedPoll(
            path, expected_plan_sha256, verify_headers=verify_mainnet_headers
        )
        return _audit(capture, expected_plan_sha256, expected_blocks, preceding_windows)
    except (
        LookupError,
        TypeError,
        AttributeError,
        OverflowError,
        sqlite3.Error,
        shadow.ShadowMonitorFault,
    ) as exc:
        raise ValueError("invalid interrupted capture or original ledger") from exc


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--shadow", type=Path, required=True)
    parser.add_argument(
        "--preceding-window",
        type=Path,
        action="append",
        default=[],
        help="Complete report from the same safety journal, repeat in chronological order",
    )
    parser.add_argument("--expected-direct-plan-sha256", required=True)
    parser.add_argument("--expected-blocks", type=int, required=True)
    parser.add_argument("--verify-mainnet-headers", action="store_true")
    parser.add_argument("--out", type=Path, required=True, help="New diagnostics file")
    args = parser.parse_args(argv)
    try:
        result = audit_interrupted(
            args.shadow,
            args.expected_direct_plan_sha256,
            expected_blocks=args.expected_blocks,
            verify_mainnet_headers=args.verify_mainnet_headers,
            preceding_windows=args.preceding_window,
        )
        shadow._retain_direct_quote(args.out, result)
    except (OSError, ValueError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    fields = (
        "status",
        "report_sha256",
        "observed_blocks",
        "missing_blocks",
        "http_status",
        "capture_requests",
        "acceptance_evaluated",
        "requests_used",
    )
    print(json.dumps({k: result[k] for k in fields}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
