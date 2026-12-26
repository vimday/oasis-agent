"""Verify synchronous rETH quotes and receipts from original read-only shadow ledgers."""

import argparse
import json
import re
import sqlite3
import sys
from collections import Counter
from collections.abc import Sequence
from itertools import pairwise
from pathlib import Path
from typing import Any

from oasis_agent.fastpath.burn_competition import classify_burners
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts import run_reth_burn_live_shadow as shadow
from scripts.reconstruct_reth_burn_executable_quotes import decode_all_receipt_fills
from scripts.replay_reth_direct_quotes import (
    POOL_IDS,
    Frame,
    SynchronousReceipts,
    _compare,
    _coverage,
    _Evidence,
    _int,
    _utc_ms,
)
from scripts.reth_forward_gate import forward_gate
from scripts.reth_forward_receipts import build_forward_panel


def _ledger(evidence: _Evidence, frames: Sequence[Frame]) -> dict[str, Any]:
    """Verify the reservation chain, then bind each quote to its local I/O interval."""
    path = evidence.root / shadow.LEDGER_NAME
    report = evidence.report
    if not path.is_file() or path.is_symlink() or report["source_alias"] != shadow.SOURCE_ALIAS:
        raise ValueError("original shadow ledger required")
    policy = BudgetPolicy(
        shadow.SOURCE_ALIAS, report["request_cap"], evidence.config["min_interval_ms"]
    )
    with RpcBudget(path, (policy,), read_only=True) as budget:
        if budget.counts()[shadow.SOURCE_ALIAS] != evidence.index:
            raise ValueError("ledger and RPC evidence counts differ")
        # RpcBudget validated the chain in this same read-only transaction.
        stamps = []
        for (raw,) in budget.db.execute("SELECT payload FROM rpc_usage ORDER BY seq"):
            stamps.append(json.loads(raw)["at_ms"])
        digest = budget.db.execute(
            "SELECT digest FROM rpc_usage ORDER BY seq DESC LIMIT 1"
        ).fetchone()[0]
    if (
        stamps[0] < _utc_ms(report["started_at"])
        or stamps[-1] >= _utc_ms(report["retrieved_at"]) + 1000
    ):
        raise ValueError("reservation outside shadow clock interval")
    for frame in frames:
        if not (
            stamps[frame.state_id - 1]
            <= stamps[frame.tick_id - 1]
            <= frame.quoted_at_ms
            <= stamps[frame.logs_id - 1]
        ):
            raise ValueError("quote clock outside state and logs reservations")
    return {
        "ledger_tail_sha256": digest,
        "first_reservation_ms": stamps[0],
        "last_reservation_ms": stamps[-1],
        "request_cap": policy.max_requests,
        "min_interval_ms": policy.min_interval_ms,
    }


def _availability(frames: Sequence[Frame]) -> dict[str, Any]:
    """Count publication opportunities separately from actual traded quantities."""
    counts: dict[str, Counter[str]] = {pid: Counter() for pid in POOL_IDS}
    timely: dict[str, Counter[str]] = {pid: Counter() for pid in POOL_IDS}
    lead = [b.timestamp * 1000 - a.quoted_at_ms for a, b in pairwise(frames)]
    for index, frame in enumerate(frames):
        if frame.ladder is None:
            raise ValueError("missing forward quote ladder")
        for level in frame.ladder["levels"]:
            for quote in level["quotes"]:
                pid = quote["pool_id"]
                counts[pid][quote["status"]] += 1
                if index < len(lead) and lead[index] > 0 and quote["status"] == "quoted":
                    timely[pid][level["reth_out_wei"]] += 1
    return {
        "parent_child_pairs": len(lead),
        "quoted_before_child": sum(t > 0 for t in lead),
        "late_quotes": sum(t <= 0 for t in lead),
        "minimum_lead_ms": min(lead, default=None),
        "maximum_lead_ms": max(lead, default=None),
        "by_pool": {
            pid: {
                "level_status_counts": dict(counts[pid]),
                "timely_quotes_by_reth_wei": dict(timely[pid]),
            }
            for pid in POOL_IDS
        },
    }


def _check_projection(block: dict[str, Any], frame: Frame) -> None:
    expected = [
        {
            "block_number": frame.number,
            "tx_hash": b["tx_hash"],
            "tx_index": b["tx_index"],
            "log_index": b["log_index"],
            "actual_burner": b["burner"],
            "reth_wei": str(b["reth_wei"]),
            "eth_wei": str(b["eth_wei"]),
        }
        for b in sorted(frame.burns.values(), key=lambda item: item["log_index"])
    ]
    rows = block["burn_comparisons"]
    if not isinstance(rows, list) or len(expected) != len(rows):
        raise ValueError("incomplete shadow burn comparisons")
    for row, truth in zip(rows, expected, strict=True):
        if canonical_json({key: row[key] for key in truth}) != canonical_json(truth):
            raise ValueError("shadow burn comparison disagrees with original event")


def _window(
    path: Path, pin: str, seen_blocks: set[str], seen_transactions: set[str], previous: Frame | None
) -> tuple[dict[str, Any], list[dict[str, Any]], Frame, bool]:
    evidence = _Evidence(path, pin)
    raw = SynchronousReceipts()
    frames = list(evidence.frames({}, synchronous=raw))
    expected_files = {
        entry[key] for entry in evidence.entries for key in ("request_path", "response_path")
    }
    if {f"rpc/{p.name}" for p in (evidence.root / "rpc").iterdir()} != expected_files:
        raise ValueError("unaccounted RPC evidence")
    ledger = _ledger(evidence, frames)
    report = evidence.report
    panel = build_forward_panel(
        source=report["source"],
        retrieved_at=report["retrieved_at"],
        headers=raw.headers,
        logs=raw.logs,
        receipts=raw.receipts,
    )
    summary = report["summary"]
    if (
        _int(summary["blocks_observed"], "summary height count") != len(frames)
        or _int(summary["burns_observed"], "summary burn count") != len(panel.burns)
        or any(
            _int(block["observed_burns_count"], "block burn count") != len(frame.burns)
            or block["execution_eligible"] is not False
            or block["release_permitted"] is not False
            for block, frame in zip(report["blocks"], frames, strict=True)
        )
    ):
        raise ValueError("inconsistent shadow counts or authority")
    for block, frame in zip(report["blocks"], frames, strict=True):
        _check_projection(block, frame)
        txs = {tx.lower() for tx in raw.headers[frame.number]["transactions"]}
        if frame.block_hash in seen_blocks or not seen_transactions.isdisjoint(txs):
            raise ValueError("duplicate block or transaction across windows")
        seen_blocks.add(frame.block_hash)
        seen_transactions.update(txs)
    receipts = {
        tx: {"raw_receipt": raw.receipts[tx], "evidence_id": ident, **evidence.digest_pair(ident)}
        for tx, ident in raw.evidence_ids.items()
    }
    fills = decode_all_receipt_fills(panel, receipts, classify_burners(panel))
    preceding = previous if previous and previous.number + 1 == frames[0].number else None
    comparison = _compare(evidence, panel, fills, receipts, frames, preceding=preceding)
    rows = comparison["comparisons"]
    if (
        comparison["overlapping_burns"] != len(panel.burns)
        or comparison["overlapping_blocks"] != len(frames)
        or len(rows) != len(receipts)
        or {r["tx_hash"] for r in rows} != receipts.keys()
    ):
        raise ValueError("incomplete synchronous comparison coverage")
    indexed = {f["tx_hash"]: f for f in fills}
    for row in rows:
        fill = indexed[row["tx_hash"]]
        row.update(
            shadow_report_sha256=report["report_sha256"],
            venue_class=fill["venue_class"],
            fill_venue=fill["fill_venue"],
            observed_swap_pool_ids=[
                swap["pool_id"] for venue in ("ekubo_swaps", "univ4_swaps") for swap in fill[venue]
            ],
            tx_burn_count=fill["tx_burn_count"],
            tx_reth_burned_wei=fill["tx_reth_burned_wei"],
        )
    return (
        {
            "shadow_report_sha256": report["report_sha256"],
            "shadow_file_sha256": evidence.file_hash,
            "shadow_source_sha256": evidence.source_hash,
            "started_at": report["started_at"],
            "retrieved_at": report["retrieved_at"],
            "from_block": frames[0].number,
            "parent_hash": frames[0].parent_hash,
            "first_timestamp": frames[0].timestamp,
            "to_block": frames[-1].number,
            "head_hash": frames[-1].block_hash,
            "last_timestamp": frames[-1].timestamp,
            "blocks": len(frames),
            "burn_count": len(panel.burns),
            "receipt_count": len(receipts),
            "capture_requests": evidence.index,
            "probe_size_reth_wei": str(evidence.probe),
            "coverage": comparison["coverage"],
            "boundary_lead_ms": frames[0].timestamp * 1000 - preceding.quoted_at_ms
            if preceding
            else None,
            "preceding_quote_report_sha256": preceding.report_hash if preceding else None,
            "availability": _availability(frames),
            **ledger,
        },
        rows,
        frames[-1],
        evidence.multitick,
    )


def replay_forward(paths: Sequence[Path], expected_plan_sha256: str) -> dict[str, Any]:
    """Require one externally pinned plan and chronological, disjoint complete captures."""
    if not paths or not re.fullmatch("[0-9a-f]{64}", expected_plan_sha256):
        raise ValueError("expected a window and a pinned SHA-256 quote plan")
    windows: list[dict[str, Any]] = []
    comparisons: list[dict[str, Any]] = []
    seen_blocks: set[str] = set()
    seen_transactions: set[str] = set()
    gaps = 0
    previous: Frame | None = None
    is_multitick: bool | None = None
    for path in paths:
        try:
            window, rows, previous, window_multitick = _window(
                path, expected_plan_sha256, seen_blocks, seen_transactions, previous
            )
        except (
            LookupError,
            TypeError,
            AttributeError,
            OverflowError,
            shadow.ShadowMonitorFault,
            sqlite3.Error,
        ) as exc:
            raise ValueError("invalid forward evidence or ledger") from exc
        if is_multitick is None:
            is_multitick = window_multitick
        elif window_multitick != is_multitick:
            raise ValueError("mixed single-tick and multitick windows")
        if windows:
            last = windows[-1]
            gap = window["from_block"] - last["to_block"] - 1
            if (
                gap < 0
                or window["shadow_source_sha256"] != last["shadow_source_sha256"]
                or window["first_timestamp"] <= last["last_timestamp"]
                or window["first_reservation_ms"] < last["last_reservation_ms"]
                or (gap == 0 and window["parent_hash"] != last["head_hash"])
                or (gap > 0 and window["parent_hash"] in seen_blocks)
            ):
                raise ValueError("overlapping, inverted or conflicting windows")
            gaps += gap
        windows.append(window)
        comparisons.extend(rows)
    # Expose one authoritative, transaction-weighted result to the existing read-only radar.
    gate = forward_gate(comparisons)
    by_tx = {
        r["tx_hash"]: {"fill_pool_id_or_address": r["pool_id"], "fill_match": r["fill_match"]}
        for r in comparisons
    }
    coverage = _coverage(
        int(windows[0]["probe_size_reth_wei"]), set(by_tx), set(), by_tx, comparisons
    )
    scope = (
        "preissued_ladder_exact_output_multitick"
        if is_multitick
        else "preissued_ladder_exact_output_single_tick"
    )
    data = {
        "schema": "oasis.reth-forward-replay.v1",
        "chain_id": shadow.CHAIN_ID,
        "scope": "observed_windows_only",
        "expected_direct_plan_sha256": expected_plan_sha256,
        "windows": windows,
        "unobserved_blocks_between_windows": gaps,
        "capture_requests": sum(w["capture_requests"] for w in windows),
        "requests_used": 0,
        "direct_quote_validation": {
            **gate,
            "scope": scope,
            "comparisons": comparisons,
            "coverage": coverage,
            "plan_pin_matched": True,
            "fixed_size_blockers": {
                "pools_without_level_matches": [
                    pid for pid, stats in gate["by_pool"].items() if stats["missing_samples"]
                ],
                "transactions_without_level_match": gate["blockers"],
            },
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
        },
        "denominator": "realized_eth_in_wei",
        "source_clock_independently_verified": False,
        "independent_chain_verification": False,
        "promotion_evaluated": False,
        "execution_eligible": False,
        "release_permitted": False,
    }
    return {**data, "report_sha256": sha256_hex(canonical_json(data))}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--shadow",
        action="append",
        type=Path,
        required=True,
        help="Repeat in chronological order for disjoint windows",
    )
    parser.add_argument("--expected-direct-plan-sha256", required=True)
    parser.add_argument("--out", type=Path, required=True, help="New JSON file, never overwritten")
    args = parser.parse_args(argv)
    try:
        result = replay_forward(args.shadow, args.expected_direct_plan_sha256)
        shadow._retain_direct_quote(args.out, result)
    except (OSError, ValueError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    gate = result["direct_quote_validation"]
    print(
        json.dumps(
            {
                "report_sha256": result["report_sha256"],
                "status": gate["status"],
                "matched_quotes": gate["matched_quotes"],
                "transactions": gate["unique_transactions"],
                "missing_pool_samples": gate["missing_pool_samples"],
                "requests_used": 0,
            },
            sort_keys=True,
        )
    )
    return 0 if gate["within_threshold"] is True else 3


if __name__ == "__main__":
    raise SystemExit(main())
