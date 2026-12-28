"""Recompute the rETH 5 bps check from verified transaction rows across windows.

The caller verifies original evidence, compatible windows and complete capture
coverage. A comparison list alone cannot reveal burns absent from all its rows.
"""

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from fractions import Fraction
from typing import Any

from scripts.replay_reth_direct_quotes import (
    POOL_IDS,
    THRESHOLD_BPS,
    _publication_status,
    summarize_errors,
)


def _wei(row: Mapping[str, Any], key: str) -> int:
    value = row.get(key)
    if type(value) is not str or not re.fullmatch("[1-9][0-9]{0,38}", value):
        raise ValueError(f"invalid {key}")
    amount = int(value)
    if amount >= 1 << 127:
        raise ValueError(f"out-of-range {key}")
    return amount


def _error(row: Mapping[str, Any], *, child_timestamp: int | None = None) -> Fraction:
    """Recompute from integer costs and reject incompatible cohort labels or ratios."""
    # Legacy aggregate-only rows can lack timing fields. A supplied clock must
    # be complete and consistent, including for a diagnostic nested pool leg.
    if child_timestamp is not None or any(
        key in row for key in ("quoted_at_ms", "published_by_ms", "child_timestamp")
    ):
        generated = row.get("quoted_at_ms")
        cutoff = row.get("child_timestamp") if child_timestamp is None else child_timestamp
        if _publication_status(generated, row.get("published_by_ms", generated), cutoff):
            raise ValueError("unverified timely publication")
    if (
        row.get("pool_id") not in POOL_IDS
        or row.get("fill_match") != "exact"
        or row.get("depth_status") != "quoted"
    ):
        raise ValueError("invalid direct quote comparison")
    amount = _wei(row, "reth_out_wei")
    if row["status"] == "matched":
        if row.get("quote_kind") != "preissued" or _wei(row, "predeclared_reth_out_wei") != amount:
            raise ValueError("inconsistent fixed-size match")
    else:
        upper = _wei(row, "upper_reth_wei")
        kind = row.get("upper_kind")
        if (
            row.get("quote_kind") != "frozen_curve"
            or row.get("predeclared_reth_out_wei") is not None
            or kind not in ("level", "depth_limit")
            or not _wei(row, "lower_reth_wei") < amount <= upper
            or (amount == upper and kind != "depth_limit")
        ):
            raise ValueError("inconsistent frozen curve match")
    paid = _wei(row, "realized_eth_in_wei")
    difference = _wei(row, "quoted_eth_in_wei") - paid
    error = Fraction(abs(difference) * 10_000, paid)
    if row.get("difference_wei") != str(difference) or row.get("absolute_error_bps") != {
        "numerator": str(error.numerator),
        "denominator": str(error.denominator),
    }:
        raise ValueError("comparison costs disagree with the recorded error")
    return error


def _decision(exceeded: bool, incomplete: bool) -> dict[str, Any]:
    if exceeded:
        return {"status": "outside_threshold", "within_threshold": False}
    if incomplete:
        return {"status": "insufficient_evidence", "within_threshold": None}
    return {"status": "within_threshold", "within_threshold": True}


def _summary(
    rows: Sequence[tuple[str, str | None, Fraction | None]], *, include_curves: bool
) -> dict[str, Any]:
    samples: dict[str, list[Fraction]] = {pid: [] for pid in POOL_IDS}
    blockers: Counter[str] = Counter()
    blocked_by_pool: dict[str, Counter[str]] = {pid: Counter() for pid in POOL_IDS}
    for status, pid, error in rows:
        if pid is not None and error is not None and (include_curves or status == "matched"):
            samples[pid].append(error)
        else:
            blockers[status] += 1
            if pid is not None:
                blocked_by_pool[pid][status] += 1

    by_pool: dict[str, Any] = {}
    combined = summarize_errors([e for group in samples.values() for e in group])
    pooled = combined.pop("within_threshold")
    exceeded = pooled is False
    missing = 0
    for pid, group in samples.items():
        stats = summarize_errors(group)
        median_ok = stats.pop("within_threshold")
        exceeded |= median_ok is False
        missing += int(not group)
        blocked = blocked_by_pool[pid]
        reason = None
        if median_ok is False:
            reason = "median_above_threshold"
        elif not group:
            reason = "missing_sample"
        elif blocked:
            reason = "unmatched_observations"
        by_pool[pid] = {
            **stats,
            **_decision(median_ok is False, not group or bool(blocked)),
            "median_within_threshold": median_ok,
            "reason": reason,
            "missing_samples": int(not group),
            "blockers": dict(sorted(blocked.items())),
        }
    return {
        **combined,
        **_decision(exceeded, bool(missing or blockers)),
        "threshold_bps": THRESHOLD_BPS,
        "pooled_within_threshold": pooled,
        "by_pool": by_pool,
        "missing_pool_samples": missing,
        "blockers": dict(sorted(blockers.items())),
        "counts_toward_threshold": not include_curves,
    }


def forward_gate(comparisons: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Reject duplicate transactions and keep every unmatched observation as a blocker.

    Missing sample counts describe the one-observation minimum per pool only.
    More samples cannot remove existing blockers or guarantee acceptable medians.
    """
    seen: set[str] = set()
    counts: Counter[str] = Counter()
    rows = []
    for row in comparisons:
        if not isinstance(row, Mapping):
            raise ValueError("invalid comparison row")
        tx = row.get("tx_hash")
        status = row.get("status")
        if type(tx) is not str or not re.fullmatch("0x[0-9a-f]{64}", tx):
            raise ValueError("invalid transaction hash")
        if tx in seen:
            raise ValueError("duplicate comparison transaction")
        if type(status) is not str or not re.fullmatch("[a-z][a-z_]{0,63}", status):
            raise ValueError("invalid comparison status")
        seen.add(tx)
        counts[status] += 1
        pid = row.get("pool_id")
        error = _error(row) if status in ("matched", "curve_paired") else None
        rows.append((status, pid if pid in POOL_IDS else None, error))
    return {
        **_summary(rows, include_curves=False),
        "unique_transactions": len(seen),
        "comparison_counts": dict(sorted(counts.items())),
        "combined_diagnostic": _summary(rows, include_curves=True),
    }
