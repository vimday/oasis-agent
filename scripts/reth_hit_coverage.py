"""Attribute natural swap coverage to the verified fixed levels of one pinned plan.

The replay verifies receipts, timestamps, plan identity and price comparisons. Here
every stage uses all known ETH to rETH events in its cohort as the denominator.
"""

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from fractions import Fraction
from statistics import median
from typing import Any

from oasis_agent.fastpath.cl_tick_probe import UNIV4_C1ACF514_POOL_ID, UNIV4_E8CD99D0_POOL_ID
from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_POOL_ID
from oasis_agent.fastpath.reth_quote_ladder import STANDARD_SIZES_WEI

_POOLS = (EKUBO_ETH_RETH_POOL_ID, UNIV4_C1ACF514_POOL_ID, UNIV4_E8CD99D0_POOL_ID)
_DIRECTIONS = ("eth_to_reth", "reth_to_eth", "unknown")
_ON_LEVEL = (
    "available",
    "missing_parent_capture",
    "late_quote",
    "publication_unconfirmed",
    "unpriced",
    "bitmap_not_revalidated",
)
_STANDARD = frozenset(STANDARD_SIZES_WEI)


def _validate(rows: Sequence[Mapping[str, Any]], levels: frozenset[int]) -> None:
    positions: set[tuple[int, int]] = set()
    transactions: dict[str, tuple[int, bool]] = {}
    for row in rows:
        if (
            not isinstance(row, Mapping)
            or row.get("pool_id") not in _POOLS
            or row.get("direction") not in _DIRECTIONS
            or type(row.get("burn_in_receipt")) is not bool
            or not isinstance(row.get("tx_hash"), str)
            or not row["tx_hash"]
            or not isinstance(row.get("status"), str)
            or not row["status"]
            or any(type(row.get(k)) is not int or row[k] < 0 for k in ("block_number", "log_index"))
        ):
            raise ValueError("invalid natural comparison identity")
        position = row["block_number"], row["log_index"]
        if position in positions:
            raise ValueError("duplicate natural swap position")
        positions.add(position)
        tx_info = row["block_number"], row["burn_in_receipt"]
        if transactions.setdefault(row["tx_hash"], tx_info) != tx_info:
            raise ValueError("conflicting transaction receipt identity")
        quote = row.get("fixed_quote_status")
        matched = row["status"] == "matched"
        if row.get("counts_toward_threshold") is not matched:
            raise ValueError("inconsistent fixed match classification")
        text = row.get("reth_out_wei")
        if row["direction"] != "eth_to_reth":
            if (
                quote != "other_direction"
                or text is not None
                or row["status"] in ("matched", "curve_paired")
            ):
                raise ValueError("non-forward event claims a fixed quote")
            continue
        if (
            type(text) is not str
            or not re.fullmatch("[1-9][0-9]{0,38}", text)
            or int(text) > 1 << 127
        ):
            raise ValueError("invalid observed rETH output")
        on_level = int(text) in levels
        if quote not in (_ON_LEVEL if on_level else ("amount_not_preissued",)):
            raise ValueError("quote status disagrees with the pinned sizes")
        if row["status"] == "curve_paired" and on_level:
            raise ValueError("curve observation at a fixed level")
        if matched and (
            quote != "available"
            or row.get("event_status") != "candidate"
            or row.get("quote_kind") != "preissued"
            or row.get("predeclared_reth_out_wei") != text
            or row.get("depth_status") != "quoted"
            or row.get("fill_match") != "exact"
        ):
            raise ValueError("unverified fixed match")


def _stages(forward: list[Mapping[str, Any]], levels: frozenset[int]) -> dict[str, Any]:
    hits = [r for r in forward if int(r["reth_out_wei"]) in levels]
    available = [r for r in hits if r["fixed_quote_status"] == "available"]
    matches = sum(r["status"] == "matched" for r in available)
    total = len(forward)
    gap = None
    if levels and total:
        amounts = (int(r["reth_out_wei"]) for r in forward)
        distance = median(Fraction(min(abs(q - level) for level in levels), q) for q in amounts)
        gap = {"numerator": distance.numerator, "denominator": distance.denominator}
    return {
        "amount_hits": len(hits),
        "amount_hits_bps": len(hits) * 10_000 // total if total else None,
        "available_quotes": len(available),
        "available_quotes_bps": len(available) * 10_000 // total if total else None,
        "fixed_matches": matches,
        "fixed_matches_bps": matches * 10_000 // total if total else None,
        "amount_blockers": dict(
            Counter(
                "amount_not_preissued"
                if r["fixed_quote_status"] == "amount_not_preissued"
                else "other_group"
                for r in forward
                if int(r["reth_out_wei"]) not in levels
            )
        ),
        "quote_blockers": dict(
            Counter(r["fixed_quote_status"] for r in hits if r["fixed_quote_status"] != "available")
        ),
        "match_blockers": dict(Counter(r["status"] for r in available if r["status"] != "matched")),
        "median_nearest_quantity_gap": gap,
    }


def _cohort(rows: Sequence[Mapping[str, Any]], levels: frozenset[int]) -> dict[str, Any]:
    forward = [r for r in rows if r["direction"] == "eth_to_reth"]
    additional = _stages(forward, levels - _STANDARD)
    directions = Counter(r["direction"] for r in rows)
    burns = sum(r["burn_in_receipt"] for r in rows)
    return {
        "events": len(rows),
        "unique_transactions": len({r["tx_hash"] for r in rows}),
        "burn_receipt_events": burns,
        "non_burn_events": len(rows) - burns,
        "direction_counts": {k: directions[k] for k in _DIRECTIONS},
        "forward_events": len(forward),
        "forward_transactions": len({r["tx_hash"] for r in forward}),
        "baseline": _stages(forward, levels & _STANDARD),
        "additional": additional,
        "combined": _stages(forward, levels),
        "fixed_hits_improved": additional["fixed_matches"] > 0
        if forward and levels >= _STANDARD
        else None,
    }


def hit_coverage(rows: Sequence[Mapping[str, Any]], sizes: Sequence[int]) -> dict[str, Any]:
    """Split fixed hits by size group. The nearest gap is relative output quantity only."""
    if (
        not isinstance(sizes, Sequence)
        or isinstance(sizes, str | bytes | bytearray)
        or not 2 <= len(sizes) <= 32
        or any(type(n) is not int or not 0 < n < 1 << 127 for n in sizes)
        or tuple(sizes) != tuple(sorted(set(sizes)))
    ):
        raise ValueError("expected 2..32 strictly increasing positive int128 sizes")
    levels = frozenset(sizes)
    _validate(rows, levels)
    return {
        **_cohort(rows, levels),
        "scope": "fixed_quantity_coverage_diagnostic",
        "denominator": "forward_events",
        "quantity_gap_unit": "absolute_reth_wei_distance_divided_by_observed_reth_wei",
        "sizes_wei": list(map(str, sizes)),
        "baseline_sizes_wei": [str(q) for q in sizes if q in _STANDARD],
        "additional_sizes_wei": [str(q) for q in sizes if q not in _STANDARD],
        "covers_full_baseline": levels >= _STANDARD,
        "by_pool": {
            pid: _cohort([r for r in rows if r["pool_id"] == pid], levels) for pid in _POOLS
        },
        "by_burn": {
            label: _cohort([r for r in rows if r["burn_in_receipt"] is burn], levels)
            for label, burn in (("burn", True), ("non_burn", False))
        },
        "counts_toward_threshold": False,
        "counts_toward_direct_5bps_gate": False,
        "promotion_evaluated": False,
        "execution_eligible": False,
        "release_permitted": False,
    }
