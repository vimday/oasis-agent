"""Verify synchronous rETH quotes and receipts from original read-only shadow ledgers."""

import argparse
import json
import re
import sqlite3
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from itertools import pairwise
from pathlib import Path
from typing import Any

from oasis_agent.evidence.sqlite_snapshot import original_rollback_file
from oasis_agent.fastpath.burn_competition import BurnPanel, classify_burners
from oasis_agent.fastpath.reth_direct_quotes import direct_quotes_for_size
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts import run_reth_burn_live_shadow as shadow
from scripts.reconstruct_reth_burn_executable_quotes import decode_all_receipt_fills
from scripts.replay_reth_direct_quotes import (
    POOL_IDS,
    Frame,
    SynchronousReceipts,
    _CaptureReader,
    _compare,
    _coverage,
    _Evidence,
    _int,
    _utc_ms,
)
from scripts.reth_burn_funding import burn_funding_diagnostic
from scripts.reth_forward_gate import forward_gate
from scripts.reth_forward_journal import ForwardJournal
from scripts.reth_forward_receipts import build_forward_panel
from scripts.reth_hit_coverage import hit_coverage
from scripts.reth_natural_gate import check_closing_prices, compare_natural_block, natural_gate
from scripts.reth_size_opportunities import burn_size_opportunities
from scripts.reth_slot_poll import parse_slot_poll
from scripts.reth_wsteth_receipts import wsteth_burn_routes


def _slot_poll_summary(
    evidence: _CaptureReader, frames: Sequence[Frame], stamps: Sequence[int]
) -> dict[str, Any]:
    """Check every reserved poll, including repeats and a failed terminal poll.

    The capture reader has already reconciled every RPC ID with the raw bytes.
    Only a frame's header ID starts a new slot schedule. A repeated head, even
    at a window boundary, starts the shorter repeat interval instead.
    """
    if not evidence.natural:
        raise ValueError("slot polling requires natural swap capture")
    policy = parse_slot_poll(evidence.config["slot_poll"])
    slot_ms = int(policy["slot_ms"])
    offset_ms = int(policy["offset_ms"])
    repeat_ms = int(policy["repeat_ms"])
    heads = {frame.header_id: frame.timestamp * 1000 for frame in frames}
    polls = [e for e in evidence.entries if e["method"] == "eth_getBlockByNumber"]
    intervals: list[int] = []
    repeat_intervals: list[int] = []
    offsets: list[int] = []
    margins: list[int] = []
    for prior, current in pairwise(polls):
        start = stamps[prior["id"] - 1]
        end = stamps[current["id"] - 1]
        intervals.append(end - start)
        if prior["id"] in heads:
            offset = end - (heads[prior["id"]] + slot_ms)
            offsets.append(offset)
            margin = offset - offset_ms
        else:
            repeat_intervals.append(end - start)
            margin = end - start - repeat_ms
        if margin < 0:
            raise ValueError("head reservation precedes declared slot poll schedule")
        margins.append(margin)
    failed = sum(e["status_code"] != 200 for e in polls)
    # An independently checked competing header used budget but is not a repeat.
    conflicts = int(evidence.head_conflict is not None)
    return {
        **policy,
        "blocks": len(frames),
        "polls": len(polls),
        "repeated_polls": len(polls) - len(frames) - failed - conflicts,
        **({"conflicting_polls": conflicts} if conflicts else {}),
        "failed_polls": failed,
        "minimum_poll_interval_ms": min(intervals, default=None),
        "minimum_repeat_interval_ms": min(repeat_intervals, default=None),
        "minimum_slot_offset_ms": min(offsets, default=None),
        "minimum_schedule_margin_ms": min(margins, default=None),
    }


def _ledger(evidence: _CaptureReader, frames: Sequence[Frame]) -> dict[str, Any]:
    """Verify the reservation chain, then bind each quote to its local I/O interval."""
    path = evidence.root / shadow.LEDGER_NAME
    report = evidence.report
    if report["source_alias"] != shadow.SOURCE_ALIAS:
        raise ValueError("original shadow ledger required")
    policy = BudgetPolicy(
        shadow.SOURCE_ALIAS, report["request_cap"], evidence.config["min_interval_ms"]
    )
    with original_rollback_file(path), RpcBudget(path, (policy,), read_only=True) as budget:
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
        **(
            {"slot_poll": _slot_poll_summary(evidence, frames, stamps)}
            if "slot_poll" in evidence.config
            else {}
        ),
    }


def _level_status(
    frame: Frame, quote: Mapping[str, Any], single: Mapping[str, Any] | None = None
) -> str:
    if quote["status"] == "quoted" and not frame.depth_verified(
        quote["pool_id"], int(quote["reth_out_wei"]), quote["eth_in_wei"], single
    ):
        return "bitmap_not_revalidated"
    return str(quote["status"])


def _fixed_quote_status(
    parent: Frame | None, current: Frame, row: Mapping[str, Any], sizes: set[str]
) -> str:
    """Measure the offer independently of whether the receipt qualifies as a direct fill."""
    if row["direction"] != "eth_to_reth":
        return "other_direction"
    if row["reth_out_wei"] not in sizes:
        return "amount_not_preissued"
    if parent is None:
        return "missing_parent_capture"
    if parent.quoted_at_ms >= current.timestamp * 1000:
        return "late_quote"
    if parent.ladder is None:
        raise ValueError("missing pinned parent ladder")
    for level in parent.ladder["levels"]:
        if level["reth_out_wei"] == row["reth_out_wei"]:
            for quote in level["quotes"]:
                if quote["pool_id"] == row["pool_id"]:
                    status = _level_status(parent, quote)
                    if status == "bitmap_not_revalidated":
                        return status
                    return "available" if status == "quoted" else "unpriced"
    raise ValueError("pinned level missing from verified parent")


def _availability(
    frames: Sequence[Frame], *, multitick: bool, preceding: Frame | None = None
) -> dict[str, Any]:
    """Count publication opportunities separately from actual traded quantities."""
    counts: dict[str, Counter[str]] = {pid: Counter() for pid in POOL_IDS}
    timely: dict[str, Counter[str]] = {pid: Counter() for pid in POOL_IDS}
    single_counts: dict[str, Counter[str]] = {pid: Counter() for pid in POOL_IDS}
    changes: dict[str, Counter[str]] = {pid: Counter() for pid in POOL_IDS}
    crossed: dict[str, Counter[int]] = {pid: Counter() for pid in POOL_IDS}
    maxima: dict[str, list[int]] = {pid: [] for pid in POOL_IDS}
    baseline: dict[str, list[int]] = {pid: [] for pid in POOL_IDS}
    lead = [b.timestamp * 1000 - a.quoted_at_ms for a, b in pairwise(frames)]
    for index, frame in enumerate(frames):
        if frame.ladder is None:
            raise ValueError("missing forward quote ladder")
        high: dict[str, int] = {}
        single_high: dict[str, int] = {}
        for level in frame.ladder["levels"]:
            amount = int(level["reth_out_wei"])
            single = (
                {q["pool_id"]: q for q in direct_quotes_for_size(frame.pools, amount)}
                if multitick
                else {}
            )
            for quote in level["quotes"]:
                pid = quote["pool_id"]
                status = _level_status(frame, quote, single.get(pid))
                if multitick:
                    ref = single[pid]
                    single_counts[pid][ref["status"]] += 1
                    if ref["status"] == "quoted":
                        single_high[pid] = max(amount, single_high.get(pid, 0))
                    if status == "quoted":
                        high[pid] = max(amount, high.get(pid, 0))
                        crossed[pid][quote["ticks_crossed"]] += 1
                        if ref["status"] != "quoted":
                            changes[pid]["newly_quotable"] += 1
                    elif ref["status"] == "quoted":
                        changes[pid]["lost"] += 1
                counts[pid][status] += 1
                if index < len(lead) and lead[index] > 0 and status == "quoted":
                    timely[pid][level["reth_out_wei"]] += 1
        for pid, value in high.items():
            maxima[pid].append(value)
        for pid, value in single_high.items():
            baseline[pid].append(value)

    # A boundary pair belongs to its child window. Never count that parent twice
    # in the per-block depth totals, even when the new session repeats its header.
    if preceding is not None:
        if preceding.ladder is None:
            raise ValueError("missing boundary ladder")
        lead.append(frames[0].timestamp * 1000 - preceding.quoted_at_ms)
        if lead[-1] > 0:
            for level in preceding.ladder["levels"]:
                for quote in level["quotes"]:
                    if _level_status(preceding, quote) == "quoted":
                        timely[quote["pool_id"]][level["reth_out_wei"]] += 1

    def best_rung(values: list[int]) -> dict[str, Any]:
        return {
            "blocks_without_quote": len(frames) - len(values),
            "min_wei": str(min(values)) if values else None,
            "max_wei": str(max(values)) if values else None,
        }

    def depth(pid: str) -> dict[str, Any]:
        return {
            "single_tick_status_counts": dict(single_counts[pid]),
            "single_tick_quoted": single_counts[pid]["quoted"],
            "multitick_quoted": counts[pid]["quoted"],
            "newly_quotable": changes[pid]["newly_quotable"],
            "lost": changes[pid]["lost"],
            "single_tick_max_rung_reth": best_rung(baseline[pid]),
            "multitick_max_rung_reth": best_rung(maxima[pid]),
            "ticks_crossed_counts": {str(k): v for k, v in sorted(crossed[pid].items())},
            "max_ticks_crossed": max(crossed[pid], default=None),
        }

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
                **({"depth": depth(pid)} if multitick else {}),
            }
            for pid in POOL_IDS
        },
    }


def _observation(
    windows: Sequence[dict[str, Any]], gaps: int, expected: int | None
) -> dict[str, Any]:
    """Roll up disjoint natural scans, including each verified boundary exactly once."""
    blocks = sum(w["blocks"] for w in windows)
    if expected is not None and (gaps or blocks != expected):
        raise ValueError("expected contiguous block count not met")
    availability = [w["availability"] for w in windows]
    pairs = sum(a["parent_child_pairs"] for a in availability)
    if pairs != blocks - len(windows) + sum(w["boundary_lead_ms"] is not None for w in windows):
        raise ValueError("incomplete parent-child coverage")
    by_pool = {}
    for pid in POOL_IDS:
        timely: Counter[str] = Counter()
        for item in availability:
            timely.update(item["by_pool"][pid]["timely_quotes_by_reth_wei"])
        by_pool[pid] = {"timely_quotes_by_reth_wei": dict(timely)}
    return {
        "observed_blocks": blocks,
        "expected_contiguous_blocks": expected,
        "contiguous": gaps == 0,
        "parent_child_pairs": pairs,
        "quoted_before_child": sum(a["quoted_before_child"] for a in availability),
        "late_quotes": sum(a["late_quotes"] for a in availability),
        "by_pool": by_pool,
    }


def _natural_coverage(
    windows: Sequence[dict[str, Any]], events: Sequence[dict[str, Any]]
) -> dict[str, Any]:
    """Separate manager activity, target participation and receipt coverage."""
    scans = [w["natural_scan"] for w in windows]
    swaps = sum(s["ekubo_swaps"] + s["univ4_swaps"] for s in scans)
    transactions = sum(s["swap_transactions"] for s in scans)
    targets = len({r["tx_hash"] for r in events})
    receipts = sum(s["reused_burn_receipts"] + s["additional_receipts"] for s in scans)
    active = sum(s["blocks_with_targets"] for s in scans)
    if (
        any(s["blocks_scanned"] != w["blocks"] for s, w in zip(scans, windows, strict=True))
        or targets != receipts
        or targets > transactions
        or len(events) > swaps
        or active != len({r["block_number"] for r in events})
    ):
        raise ValueError("inconsistent natural scan coverage")
    return {
        "scope": "observed_ekubo_core_and_v4_pool_manager_swaps",
        "blocks_scanned": sum(s["blocks_scanned"] for s in scans),
        "blocks_with_swaps": sum(s["blocks_with_swaps"] for s in scans),
        "blocks_with_targets": active,
        "manager_swaps": swaps,
        "manager_swap_transactions": transactions,
        "target_swaps": len(events),
        "target_swap_transactions": targets,
        "target_receipts_verified": receipts,
        "target_receipt_coverage_bps": receipts * 10_000 // targets if targets else None,
        "target_pools": len(POOL_IDS),
        "pools_with_swaps": len({r["pool_id"] for r in events}),
        "pools_with_buys": len({r["pool_id"] for r in events if r["direction"] == "eth_to_reth"}),
        "pools_with_fixed_matches": len({r["pool_id"] for r in events if r["status"] == "matched"}),
        "counts_toward_threshold": False,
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


def _burn_sizes(
    frames: Sequence[Frame], previous: Frame | None, sizes: tuple[int, ...]
) -> dict[str, Any]:
    """Use the earlier, raw-verified state only when the parent quote was timely."""
    rows = []
    prior = previous
    for frame in frames:
        source = "missing"
        collateral = rate = None
        if (
            prior
            and prior.number + 1 == frame.number
            and prior.block_hash == frame.parent_hash
            and prior.quoted_at_ms < frame.timestamp * 1000
        ):
            source = "preceding_window" if prior is previous else "same_window"
            collateral = str(prior.collateral_wei)
            rate = str(prior.exchange_rate_wad)
        amounts: Counter[tuple[int, str]] = Counter()
        for burn in frame.burns.values():
            amounts[burn["tx_index"], burn["tx_hash"]] += int(burn["reth_wei"])
        for (index, tx), amount in sorted(amounts.items()):
            rows.append(
                {
                    "tx_hash": tx,
                    "tx_index": index,
                    "block_number": frame.number,
                    "tx_reth_burned_wei": str(amount),
                    "parent_source": source,
                    "parent_collateral_wei": collateral,
                    "parent_exchange_rate_wad": rate,
                }
            )
        prior = frame
    return burn_size_opportunities(rows, sizes)


def _read_capture(
    evidence: _CaptureReader,
    raw: SynchronousReceipts,
    previous: Frame | None = None,
    *,
    journal: ForwardJournal,
) -> tuple[list[Frame], dict[str, Any], BurnPanel, dict[str, dict[str, Any]]]:
    """Verify original evidence, ledger and receipts before any comparisons."""
    frames = list(evidence.frames({}, synchronous=raw, preceding=previous))
    expected_files = {
        entry[key] for entry in evidence.entries for key in ("request_path", "response_path")
    }
    if {f"rpc/{p.name}" for p in (evidence.root / "rpc").iterdir()} != expected_files:
        raise ValueError("unaccounted RPC evidence")
    ledger = _ledger(evidence, frames)
    report = evidence.report
    journal.include(evidence, frames)
    if "slot_poll" in evidence.config:
        safety = report["safety"]
        ledger.update(
            safety_report_sha256=safety["report_sha256"],
            guard_status=safety["status"],
            guard_reasons=safety["reasons"],
        )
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
    if "slot_poll" in evidence.config:
        if evidence.plan is None:
            raise ValueError("missing slot observation quote plan")
        sizes = tuple(int(n) for n in evidence.plan["sizes_wei"])
        ledger["burn_size_diagnostic"] = _burn_sizes(frames, previous, sizes)
        ledger["related_routes"] = raw.related_routes.summary()
        if ledger["burn_size_diagnostic"]["transactions"] != len(raw.receipts) or ledger[
            "related_routes"
        ]["blocks_scanned"] != len(frames):
            raise ValueError("incomplete slot observation diagnostics")
    receipts = {
        tx: {"raw_receipt": raw.receipts[tx], "evidence_id": ident, **evidence.digest_pair(ident)}
        for tx, ident in raw.evidence_ids.items()
    }
    if "slot_poll" in evidence.config:
        # Receipt-only explanations must never feed the parent ladder or either fill gate.
        ledger["wsteth_burn_routes"] = wsteth_burn_routes(receipts)
        ledger["burn_funding_diagnostic"] = burn_funding_diagnostic(
            ledger["burn_size_diagnostic"], receipts
        )
    return frames, ledger, panel, receipts


def _window(
    path: Path,
    pin: str,
    seen_blocks: set[str],
    seen_transactions: set[str],
    previous: Frame | None,
    *,
    journal: ForwardJournal,
    verify_headers: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]], Frame, bool, list[dict[str, Any]] | None]:
    evidence = _Evidence(path, pin, verify_headers=verify_headers)
    raw = SynchronousReceipts()
    frames, ledger, panel, receipts = _read_capture(evidence, raw, previous, journal=journal)
    report = evidence.report
    for frame in frames:
        txs = {tx.lower() for tx in raw.headers[frame.number]["transactions"]}
        if frame.block_hash in seen_blocks or not seen_transactions.isdisjoint(txs):
            raise ValueError("duplicate block or transaction across windows")
        seen_blocks.add(frame.block_hash)
        seen_transactions.update(txs)
    fills = decode_all_receipt_fills(panel, receipts, classify_burners(panel))
    preceding = previous if previous and previous.number + 1 == frames[0].number else None
    natural_rows = None
    scan: dict[str, Any] = {}
    if evidence.header_audit is not None:
        scan["header_audit"] = evidence.header_audit.summary()
    if evidence.natural:
        if evidence.plan is None:
            raise ValueError("missing pinned natural plan")
        sizes = set(evidence.plan["sizes_wei"])
        natural_rows = []
        parent = preceding
        for frame in frames:
            events = raw.natural_events[frame.number]
            check_closing_prices(parent, frame, events)
            for event in compare_natural_block(parent, frame, events):
                event["fixed_quote_status"] = _fixed_quote_status(parent, frame, event, sizes)
                natural_rows.append(event)
            parent = frame
        reused = {r["tx_hash"] for r in natural_rows if r["receipt_reused"]}
        targets = {r["tx_hash"] for r in natural_rows}
        scan["natural_scan"] = {
            "sizes_wei": evidence.plan["sizes_wei"],
            "blocks_scanned": len(raw.natural_log_ids),
            "manager_logs": raw.manager_counts["logs"],
            "ekubo_swaps": raw.manager_counts["ekubo_swaps"],
            "univ4_swaps": raw.manager_counts["univ4_swaps"],
            "swap_transactions": raw.manager_counts["swap_transactions"],
            "blocks_with_swaps": raw.manager_counts["blocks_with_swaps"],
            "blocks_with_targets": raw.manager_counts["blocks_with_targets"],
            "manager_log_evidence_ids": list(raw.natural_log_ids.values()),
            "transactions": len(targets),
            "additional_receipts": len(targets - reused),
            "reused_burn_receipts": len(reused),
            "events": len(natural_rows),
        }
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
            "availability": _availability(
                frames, multitick=evidence.multitick, preceding=preceding
            ),
            **scan,
            **ledger,
        },
        rows,
        frames[-1],
        evidence.multitick,
        natural_rows,
    )


def replay_forward(
    paths: Sequence[Path],
    expected_plan_sha256: str,
    *,
    require_natural_swaps: bool = False,
    expected_contiguous_blocks: int | None = None,
    verify_mainnet_headers: bool = False,
    expected_slot_poll_ms: tuple[int, int] | None = None,
    minimum_timely_bps: int | None = None,
) -> dict[str, Any]:
    """Require one externally pinned plan and chronological, disjoint complete captures."""
    if not paths or not re.fullmatch("[0-9a-f]{64}", expected_plan_sha256):
        raise ValueError("expected a window and a pinned SHA-256 quote plan")
    if type(require_natural_swaps) is not bool or type(verify_mainnet_headers) is not bool:
        raise ValueError("expected boolean verification options")
    if minimum_timely_bps is not None and (
        type(minimum_timely_bps) is not int or not 0 <= minimum_timely_bps <= 10_000
    ):
        raise ValueError("expected minimum timely share in 0..10000 bps")
    if expected_slot_poll_ms is not None and (
        type(expected_slot_poll_ms) is not tuple
        or len(expected_slot_poll_ms) != 2
        or any(type(t) is not int for t in expected_slot_poll_ms)
    ):
        raise ValueError("expected slot offset and repeat interval in integer milliseconds")
    if expected_contiguous_blocks is not None and (
        type(expected_contiguous_blocks) is not int or expected_contiguous_blocks < 1
    ):
        raise ValueError("expected contiguous blocks must be a positive integer")
    windows: list[dict[str, Any]] = []
    comparisons: list[dict[str, Any]] = []
    natural: list[dict[str, Any]] = []
    has_natural: bool | None = None
    seen_blocks: set[str] = set()
    seen_transactions: set[str] = set()
    gaps = 0
    previous: Frame | None = None
    is_multitick: bool | None = None
    journal = ForwardJournal()
    for path in paths:
        try:
            window, rows, previous, window_multitick, events = _window(
                path,
                expected_plan_sha256,
                seen_blocks,
                seen_transactions,
                previous,
                journal=journal,
                verify_headers=verify_mainnet_headers,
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
        if expected_slot_poll_ms is not None:
            policy = window.get("slot_poll")
            if not policy or (policy["offset_ms"], policy["repeat_ms"]) != expected_slot_poll_ms:
                raise ValueError("missing or mismatched slot polling policy")
        if has_natural is None:
            has_natural = events is not None
        if has_natural != (events is not None) or (require_natural_swaps and events is None):
            raise ValueError("mixed or missing natural swap coverage")
        if events is not None:
            natural.extend(events)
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
                or window["first_reservation_ms"]
                < last["last_reservation_ms"]
                + max(window["min_interval_ms"], last["min_interval_ms"])
                or (gap == 0 and window["parent_hash"] != last["head_hash"])
                or (gap > 0 and window["parent_hash"] in seen_blocks)
            ):
                raise ValueError("overlapping, inverted or conflicting windows")
            gaps += gap
        windows.append(window)
        comparisons.extend(rows)
    journal.verify()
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
    if expected_slot_poll_ms is not None:
        data["expected_slot_poll_ms"] = list(expected_slot_poll_ms)
    if has_natural or expected_contiguous_blocks is not None or minimum_timely_bps is not None:
        observation = _observation(windows, gaps, expected_contiguous_blocks)
        if minimum_timely_bps is not None:
            pairs = observation["parent_child_pairs"]
            timely = observation["quoted_before_child"]
            if not pairs or timely * 10_000 < pairs * minimum_timely_bps:
                raise ValueError("insufficient timely parent-child quotes")
            observation["minimum_timely_bps"] = minimum_timely_bps
            observation["timely_share_bps"] = timely * 10_000 // pairs
        data["observation"] = observation
    if has_natural:
        published = tuple(int(n) for n in windows[0]["natural_scan"]["sizes_wei"])
        data["natural_quote_validation"] = {
            **natural_gate(natural),
            "scan_coverage": _natural_coverage(windows, natural),
            "fixed_hit_coverage": hit_coverage(natural, published),
            "comparisons": natural,
            "plan_pin_matched": True,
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
    parser.add_argument(
        "--minimum-timely-bps",
        type=int,
        help="Require a nonempty set of parent-child pairs and this fraction quoted on time",
    )
    parser.add_argument(
        "--expected-slot-poll-ms",
        nargs=2,
        type=int,
        metavar=("OFFSET", "REPEAT"),
        help="Require the precommitted Ethereum slot offset and unchanged-head interval in ms",
    )
    parser.add_argument(
        "--verify-mainnet-headers",
        action="store_true",
        help="Rebuild every retained Prague header and check observed log Bloom membership",
    )
    parser.add_argument(
        "--expected-contiguous-blocks",
        type=int,
        help="Require exactly this many consecutive observed blocks across all windows",
    )
    parser.add_argument(
        "--require-natural-swaps",
        action="store_true",
        help="Reject any window without a complete three-pool manager scan",
    )
    parser.add_argument("--out", type=Path, required=True, help="New JSON file, never overwritten")
    args = parser.parse_args(argv)
    try:
        result = replay_forward(
            args.shadow,
            args.expected_direct_plan_sha256,
            require_natural_swaps=args.require_natural_swaps,
            expected_contiguous_blocks=args.expected_contiguous_blocks,
            minimum_timely_bps=args.minimum_timely_bps,
            verify_mainnet_headers=args.verify_mainnet_headers,
            expected_slot_poll_ms=tuple(args.expected_slot_poll_ms)
            if args.expected_slot_poll_ms is not None
            else None,
        )
        shadow._retain_direct_quote(args.out, result)
    except (OSError, ValueError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    gate = result["direct_quote_validation"]
    natural = result.get("natural_quote_validation")
    details = {}
    if natural is not None:
        coverage = natural["fixed_hit_coverage"]
        details = {
            "natural_status": natural["status"],
            "natural_events": natural["flow"]["events"],
            "manager_swaps": natural["scan_coverage"]["manager_swaps"],
            "pools_with_swaps": natural["scan_coverage"]["pools_with_swaps"],
            "pools_with_fixed_matches": natural["scan_coverage"]["pools_with_fixed_matches"],
            "fixed_match_share_bps": natural["flow"]["fixed_match_share_bps"],
            "natural_matched_quotes": natural["matched_quotes"],
            "natural_missing_pool_samples": natural["missing_pool_samples"],
            "observed_blocks": result["observation"]["observed_blocks"],
            "forward_events": coverage["forward_events"],
            "standard_matches": coverage["baseline"]["fixed_matches"],
            "additional_matches": coverage["additional"]["fixed_matches"],
        }
    print(
        json.dumps(
            {
                "report_sha256": result["report_sha256"],
                "status": gate["status"],
                "matched_quotes": gate["matched_quotes"],
                "transactions": gate["unique_transactions"],
                "missing_pool_samples": gate["missing_pool_samples"],
                **details,
                "requests_used": 0,
            },
            sort_keys=True,
        )
    )
    passed = gate["within_threshold"] is True
    return 0 if passed and (natural is None or natural["within_threshold"] is True) else 3


if __name__ == "__main__":
    raise SystemExit(main())
