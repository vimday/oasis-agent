"""Fixed-size coverage of locally published quotes, independent of realized fills."""

from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from oasis_agent.fastpath.reth_direct_quotes import direct_quotes_for_size
from scripts.replay_reth_direct_quotes import POOL_IDS, Frame


def _timing(
    pairs: int,
    late: int,
    unconfirmed: int,
    empty: int,
    partial: int,
) -> dict[str, Any]:
    """Distinguish computation, evidence of publication, and executable pool coverage."""
    calculated = pairs - late
    published = calculated - unconfirmed
    usable = published - empty - partial
    return {
        "timing_basis": "first_post_quote_log_reservation_ms",
        "parent_child_pairs": pairs,
        "calculated_before_child": calculated,
        "quoted_before_child": published,
        "late_quotes": late,
        "publication_unconfirmed": unconfirmed,
        "published_without_quotes": empty,
        "published_partial_pools": partial,
        "all_pools_quoted_before_child": usable,
        "timely_share_bps": usable * 10_000 // pairs if pairs else None,
    }


def _level_status(
    frame: Frame, quote: Mapping[str, Any], single: Mapping[str, Any] | None = None
) -> str:
    if quote["status"] == "quoted" and not frame.depth_verified(
        quote["pool_id"], int(quote["reth_out_wei"]), quote["eth_in_wei"], single
    ):
        return "bitmap_not_revalidated"
    return str(quote["status"])


def fixed_quote_status(
    parent: Frame | None, current: Frame, row: Mapping[str, Any], sizes: set[str]
) -> str:
    """Measure the offer independently of whether the receipt qualifies as a direct fill."""
    if row["direction"] != "eth_to_reth":
        return "other_direction"
    if row["reth_out_wei"] not in sizes:
        return "amount_not_preissued"
    if parent is None:
        return "missing_parent_capture"
    if issue := parent.publication_status(current.timestamp):
        return issue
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


def quote_availability(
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
    # A cross-window pair belongs to its child window. Reuse the publication
    # checks for its parent, but count depth only for blocks owned by this window.
    ordered = [preceding, *frames] if preceding is not None else list(frames)
    lead: list[int] = []
    calculation_lead: list[int] = []
    publication_delay: list[int] = []
    issues: Counter[str] = Counter()
    pool_pairs: Counter[str] = Counter()
    empty = partial = 0
    for index, frame in enumerate(ordered):
        boundary = preceding is not None and index == 0
        available: set[str] = set()
        on_time = False
        if index + 1 < len(ordered):
            child = ordered[index + 1]
            issue = frame.publication_status(child.timestamp)
            deadline = child.timestamp * 1000
            lead.append(deadline - frame.publication_bound_ms)
            calculation_lead.append(deadline - frame.quoted_at_ms)
            publication_delay.append(frame.publication_bound_ms - frame.quoted_at_ms)
            if issue is None:
                on_time = True
            else:
                issues[issue] += 1
        if frame.ladder is None:
            raise ValueError("missing forward quote ladder")
        high: dict[str, int] = {}
        single_high: dict[str, int] = {}
        for level in frame.ladder["levels"]:
            amount = int(level["reth_out_wei"])
            single = (
                {q["pool_id"]: q for q in direct_quotes_for_size(frame.pools, amount)}
                if multitick and not boundary
                else {}
            )
            for quote in level["quotes"]:
                pid = quote["pool_id"]
                status = _level_status(frame, quote, single.get(pid))
                if on_time and status == "quoted":
                    available.add(pid)
                    timely[pid][level["reth_out_wei"]] += 1
                if boundary:
                    continue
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
        if on_time:
            pool_pairs.update(available)
            empty += int(not available)
            partial += int(0 < len(available) < len(POOL_IDS))
        for pid, value in high.items():
            maxima[pid].append(value)
        for pid, value in single_high.items():
            baseline[pid].append(value)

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
        **_timing(
            len(lead), issues["late_quote"], issues["publication_unconfirmed"], empty, partial
        ),
        "minimum_calculation_lead_ms": min(calculation_lead, default=None),
        "maximum_publication_delay_bound_ms": max(publication_delay, default=None),
        "minimum_lead_ms": min(lead, default=None),
        "maximum_lead_ms": max(lead, default=None),
        "by_pool": {
            pid: {
                "level_status_counts": dict(counts[pid]),
                "timely_parent_pairs": pool_pairs[pid],
                "timely_quotes_by_reth_wei": dict(timely[pid]),
                **({"depth": depth(pid)} if multitick else {}),
            }
            for pid in POOL_IDS
        },
    }


def observation_summary(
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
        by_pool[pid] = {
            "timely_quotes_by_reth_wei": dict(timely),
            "timely_parent_pairs": sum(
                a["by_pool"][pid]["timely_parent_pairs"] for a in availability
            ),
        }
    return {
        "observed_blocks": blocks,
        "expected_contiguous_blocks": expected,
        "contiguous": gaps == 0,
        **_timing(
            pairs,
            sum(a["late_quotes"] for a in availability),
            sum(a["publication_unconfirmed"] for a in availability),
            sum(a["published_without_quotes"] for a in availability),
            sum(a["published_partial_pools"] for a in availability),
        ),
        "by_pool": by_pool,
    }


def parent_predicted_quote_availability(
    frames: Sequence[Frame], *, multitick: bool, preceding: Frame | None = None
) -> dict[str, Any]:
    """Measure publication timeliness and pool coverage for parent-minipool-predicted quotes."""
    counts: dict[str, Counter[str]] = {pid: Counter() for pid in POOL_IDS}
    timely_levels: Counter[str] = Counter()
    pool_pairs: Counter[str] = Counter()
    ordered = [preceding, *frames] if preceding is not None else list(frames)
    lead: list[int] = []
    calculation_lead: list[int] = []
    publication_delay: list[int] = []
    issues: Counter[str] = Counter()
    total_pairs = 0
    pairs_with_withdrawals = 0
    pairs_with_verified_minipools = 0
    pairs_with_predicted_sizes = 0
    empty = partial = 0
    blocks_with_withdrawals = 0
    blocks_with_verified_minipools = 0
    blocks_with_predicted_sizes = 0
    total_withdrawals = 0
    total_verified_minipools = 0
    total_predicted_sizes = 0

    for index, frame in enumerate(ordered):
        boundary = preceding is not None and index == 0
        prediction = frame.parent_minipool_prediction
        if prediction is None:
            raise ValueError("missing verified parent_minipool_prediction on frame")
        w_count = int(prediction["withdrawals_count"])
        m_count = len(prediction["verified_minipools"])
        levels = prediction["levels"]
        p_count = len(levels)

        if not boundary:
            total_withdrawals += w_count
            total_verified_minipools += m_count
            total_predicted_sizes += p_count
            blocks_with_withdrawals += int(w_count > 0)
            blocks_with_verified_minipools += int(m_count > 0)
            blocks_with_predicted_sizes += int(p_count > 0)

        on_time = False
        has_child = index + 1 < len(ordered)
        if has_child:
            total_pairs += 1
            pairs_with_withdrawals += int(w_count > 0)
            pairs_with_verified_minipools += int(m_count > 0)
            if p_count > 0:
                pairs_with_predicted_sizes += 1
                child = ordered[index + 1]
                issue = frame.publication_status(child.timestamp)
                deadline = child.timestamp * 1000
                lead.append(deadline - frame.publication_bound_ms)
                calculation_lead.append(deadline - frame.quoted_at_ms)
                publication_delay.append(frame.publication_bound_ms - frame.quoted_at_ms)
                if issue is None:
                    on_time = True
                else:
                    issues[issue] += 1

        available: set[str] = set()
        for level in levels:
            amount = int(level["reth_out_wei"])
            single = (
                {q["pool_id"]: q for q in direct_quotes_for_size(frame.pools, amount)}
                if multitick and not boundary
                else {}
            )
            for quote in level["quotes"]:
                pid = quote["pool_id"]
                status = _level_status(frame, quote, single.get(pid))
                if on_time and status == "quoted":
                    available.add(pid)
                    timely_levels[pid] += 1
                if not boundary:
                    counts[pid][status] += 1
        if on_time:
            pool_pairs.update(available)
            empty += int(not available)
            partial += int(0 < len(available) < len(POOL_IDS))

    timing = _timing(
        pairs_with_predicted_sizes,
        issues["late_quote"],
        issues["publication_unconfirmed"],
        empty,
        partial,
    )
    return {
        **timing,
        "total_parent_child_pairs": total_pairs,
        "pairs_with_withdrawals": pairs_with_withdrawals,
        "pairs_with_verified_minipools": pairs_with_verified_minipools,
        "pairs_with_predicted_sizes": pairs_with_predicted_sizes,
        "pairs_without_predicted_sizes": total_pairs - pairs_with_predicted_sizes,
        "blocks_observed": len(frames),
        "blocks_with_withdrawals": blocks_with_withdrawals,
        "blocks_with_verified_minipools": blocks_with_verified_minipools,
        "blocks_with_predicted_sizes": blocks_with_predicted_sizes,
        "total_withdrawals": total_withdrawals,
        "total_verified_minipools": total_verified_minipools,
        "total_predicted_sizes": total_predicted_sizes,
        "minimum_calculation_lead_ms": min(calculation_lead, default=None),
        "maximum_publication_delay_bound_ms": max(publication_delay, default=None),
        "minimum_lead_ms": min(lead, default=None),
        "maximum_lead_ms": max(lead, default=None),
        "by_pool": {
            pid: {
                "level_status_counts": dict(counts[pid]),
                "timely_predicted_pairs": pool_pairs[pid],
                "timely_quoted_levels": timely_levels[pid],
            }
            for pid in POOL_IDS
        },
        "counts_toward_static_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def parent_predicted_availability_summary(
    windows: Sequence[dict[str, Any]], gaps: int
) -> dict[str, Any]:
    """Roll up parent-minipool-predicted quote availability across verified windows."""
    items = [w["parent_predicted_availability"] for w in windows]
    predicted_pairs = sum(a["pairs_with_predicted_sizes"] for a in items)
    total_pairs = sum(a["total_parent_child_pairs"] for a in items)
    min_calc_leads = [
        a["minimum_calculation_lead_ms"]
        for a in items
        if a["minimum_calculation_lead_ms"] is not None
    ]
    max_pub_delays = [
        a["maximum_publication_delay_bound_ms"]
        for a in items
        if a["maximum_publication_delay_bound_ms"] is not None
    ]
    min_leads = [a["minimum_lead_ms"] for a in items if a["minimum_lead_ms"] is not None]
    max_leads = [a["maximum_lead_ms"] for a in items if a["maximum_lead_ms"] is not None]
    by_pool = {}
    for pid in POOL_IDS:
        status_counts: Counter[str] = Counter()
        for a in items:
            status_counts.update(a["by_pool"][pid]["level_status_counts"])
        by_pool[pid] = {
            "level_status_counts": dict(status_counts),
            "timely_predicted_pairs": sum(
                a["by_pool"][pid]["timely_predicted_pairs"] for a in items
            ),
            "timely_quoted_levels": sum(a["by_pool"][pid]["timely_quoted_levels"] for a in items),
        }
    return {
        "observed_blocks": sum(a["blocks_observed"] for a in items),
        "contiguous": gaps == 0,
        **_timing(
            predicted_pairs,
            sum(a["late_quotes"] for a in items),
            sum(a["publication_unconfirmed"] for a in items),
            sum(a["published_without_quotes"] for a in items),
            sum(a["published_partial_pools"] for a in items),
        ),
        "total_parent_child_pairs": total_pairs,
        "pairs_with_withdrawals": sum(a["pairs_with_withdrawals"] for a in items),
        "pairs_with_verified_minipools": sum(a["pairs_with_verified_minipools"] for a in items),
        "pairs_with_predicted_sizes": predicted_pairs,
        "pairs_without_predicted_sizes": total_pairs - predicted_pairs,
        "blocks_with_withdrawals": sum(a["blocks_with_withdrawals"] for a in items),
        "blocks_with_verified_minipools": sum(a["blocks_with_verified_minipools"] for a in items),
        "blocks_with_predicted_sizes": sum(a["blocks_with_predicted_sizes"] for a in items),
        "total_withdrawals": sum(a["total_withdrawals"] for a in items),
        "total_verified_minipools": sum(a["total_verified_minipools"] for a in items),
        "total_predicted_sizes": sum(a["total_predicted_sizes"] for a in items),
        "minimum_calculation_lead_ms": min(min_calc_leads, default=None),
        "maximum_publication_delay_bound_ms": max(max_pub_delays, default=None),
        "minimum_lead_ms": min(min_leads, default=None),
        "maximum_lead_ms": max(max_leads, default=None),
        "by_pool": by_pool,
        "counts_toward_static_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
