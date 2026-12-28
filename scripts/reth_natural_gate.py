"""Assess observed ETH/rETH swaps separately from the direct burn receipt test.

The campaign verifies receipts and pinned frames. A pool swap is one observation,
even when its transaction includes other swaps. No volume implies no price evidence.
"""

import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from fractions import Fraction
from typing import Any

from oasis_agent.fastpath.cl_tick_probe import UNIV4_C1ACF514_POOL_ID, UNIV4_E8CD99D0_POOL_ID
from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_POOL_ID, ekubo_to_fixed_x128
from oasis_agent.fastpath.reth_direct_multitick import (
    MULTITICK_LADDER_SCHEMA,
    compare_multitick_quote_to_fill,
)
from scripts.replay_reth_direct_quotes import Frame, summarize_errors
from scripts.reth_forward_gate import _error, _summary

_VENUES = {
    EKUBO_ETH_RETH_POOL_ID: "ekubo",
    UNIV4_C1ACF514_POOL_ID: "univ4",
    UNIV4_E8CD99D0_POOL_ID: "univ4",
}
_PAIRED = ("matched", "curve_paired")
_FLAGS = {
    "counts_toward_direct_5bps_gate": False,
    "promotion_evaluated": False,
    "execution_eligible": False,
    "release_permitted": False,
}
_LEG_FLAGS = {**_FLAGS, "counts_toward_threshold": False}
_SWAP_FIELDS = ("direction", "pool_id", "tx_hash", "reth_out_wei", "realized_eth_in_wei")


def _ordered(rows: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Validate canonical log positions across all pools without merging a transaction."""
    blocks: dict[int, str] = {}
    heights: dict[str, int] = {}
    positions: dict[str, tuple[int, int]] = {}
    slots: dict[tuple[int, int], str] = {}
    for row in rows:
        if not isinstance(row, Mapping) or (
            type(row.get("pool_id")) is not str
            or row["pool_id"] not in _VENUES
            or row.get("venue") != _VENUES[row["pool_id"]]
            or row.get("direction") not in ("eth_to_reth", "reth_to_eth", "unknown")
            or type(row.get("burn_in_receipt")) is not bool
            or type(row.get("status")) is not str
            or not row["status"]
        ):
            raise ValueError("invalid target swap identity or direction")
        for key in ("block_number", "tx_index", "log_index"):
            if type(row.get(key)) is not int or not 0 <= row[key] < 1 << 64:
                raise ValueError(f"invalid {key}")
        for key in ("block_hash", "tx_hash"):
            if type(row.get(key)) is not str or not re.fullmatch("0x[0-9a-f]{64}", row[key]):
                raise ValueError(f"invalid {key}")
        n, block, tx = row["block_number"], row["block_hash"], row["tx_hash"]
        slot = n, row["tx_index"]
        if (
            blocks.setdefault(n, block) != block
            or heights.setdefault(block, n) != n
            or positions.setdefault(tx, slot) != slot
            or slots.setdefault(slot, tx) != tx
        ):
            raise ValueError("conflicting target swap block or transaction")
    ordered = sorted(rows, key=lambda r: (r["block_number"], r["log_index"]))
    last_block = last_tx = last_log = -1
    for row in ordered:
        if row["block_number"] == last_block and (
            row["log_index"] == last_log or row["tx_index"] < last_tx
        ):
            raise ValueError("duplicate or conflicting target swap log")
        last_block, last_tx, last_log = row["block_number"], row["tx_index"], row["log_index"]
    return ordered


def _pair(previous: Frame | None, current: Frame, row: dict[str, Any]) -> None:
    if row["direction"] != "eth_to_reth":
        row["status"] = (
            "reverse_direction" if row["direction"] == "reth_to_eth" else "unknown_direction"
        )
        return
    if previous is None or previous.number + 1 != current.number:
        row["status"] = "missing_parent_capture"
        return
    row.update(
        quote_block_number=previous.number,
        quote_block_hash=previous.block_hash,
        quoted_at_ms=previous.quoted_at_ms,
        quote_shadow_report_sha256=previous.report_hash,
        parent_header_evidence_id=previous.header_id,
        state_evidence_id=previous.state_id,
        tick_evidence_id=previous.tick_id,
    )
    if previous.published_by_ms is not None:
        row["published_by_ms"] = previous.published_by_ms
    if reason := previous.publication_status(current.timestamp):
        row["status"] = reason
        return
    if previous.ladder is None or previous.ladder.get("schema") != MULTITICK_LADDER_SCHEMA:
        row["status"] = "missing_multitick_ladder"
        return
    for key in ("reth_out_wei", "realized_eth_in_wei"):
        value = row.get(key)
        if (
            type(value) is not str
            or not re.fullmatch("[1-9][0-9]{0,38}", value)
            or int(value) >= 1 << 127
        ):
            row["status"] = "unsupported_amount"
            return
    comparison = compare_multitick_quote_to_fill(
        previous.ladder,
        row["pool_id"],
        int(row["reth_out_wei"]),
        int(row["realized_eth_in_wei"]),
        tx_hash=row["tx_hash"],
    )
    if comparison["status"] in _PAIRED and not previous.depth_verified(
        row["pool_id"], int(row["reth_out_wei"]), comparison["quoted_eth_in_wei"]
    ):
        row["status"] = "bitmap_not_revalidated"
        return
    row.update(comparison)


def check_closing_prices(
    previous: Frame | None, current: Frame, events: Sequence[Mapping[str, Any]]
) -> None:
    """Check each swap against its pool's preceding price, then reconcile the closing slots.

    Liquidity can change independently. Equal endpoints cannot exclude a missing round trip.
    """

    def prices(frame: Frame) -> dict[str, tuple[int, int]]:
        result = {}
        for pool in frame.pools:
            pid = pool.get("pool_id")
            if pid not in _VENUES:
                continue
            key = "sqrt_ratio_raw" if pid == EKUBO_ETH_RETH_POOL_ID else "sqrt_price_x96"
            if (
                pid in result
                or type(pool.get("tick")) is not int
                or type(pool.get(key)) is not int
                or pool[key] <= 0
            ):
                raise ValueError("invalid natural pool closing price")
            result[pid] = (pool["tick"], pool[key])
        if result.keys() != _VENUES.keys():
            raise ValueError("missing natural pool closing price")
        return result

    close = prices(current)
    expected = prices(previous) if previous and previous.number + 1 == current.number else {}
    for event in sorted(events, key=lambda row: row["log_index"]):
        pid = event["pool_id"]
        ekubo = pid == EKUBO_ETH_RETH_POOL_ID
        key = "post_swap_sqrt_ratio_raw" if ekubo else "post_swap_sqrt_price_x96"
        raw = event.get(key)
        direction = event.get("direction")
        if (
            pid not in _VENUES
            or direction not in ("eth_to_reth", "reth_to_eth", "unknown")
            or type(event.get("post_swap_tick")) is not int
            or type(raw) is not str
            or not re.fullmatch("[1-9][0-9]{0,48}", raw)
            or int(raw) >= 1 << (96 if ekubo else 160)
        ):
            raise ValueError("invalid natural swap price or direction")
        price = int(raw)
        if pid in expected and direction != "unknown":
            # ETH is token0. A positive v4 output requires a nonzero sqrt-price
            # delta. Allow ties at Ekubo's compact precision and compare decoded ratios.
            before = expected[pid][1]
            delta = (
                ekubo_to_fixed_x128(price) - ekubo_to_fixed_x128(before)
                if ekubo
                else price - before
            )
            movement = -delta if direction == "eth_to_reth" else delta
            if movement < 0 or (movement == 0 and not ekubo):
                raise ValueError("swap direction disagrees with pool price movement")
        expected[pid] = (event["post_swap_tick"], price)
    if any(value != close[pid] for pid, value in expected.items()):
        raise ValueError("manager swap history disagrees with pool closing price")


def compare_natural_block(
    previous: Frame | None, current: Frame, events: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Compare a block's target logs against the adjacent, already sealed parent only."""
    if (
        previous is not None
        and previous.number + 1 == current.number
        and (
            previous.block_hash != current.parent_hash
            or previous.timestamp >= current.timestamp
            or previous.quoted_at_ms < previous.timestamp * 1000
        )
    ):
        raise ValueError("inconsistent natural quote parent")
    swaps: Counter[str] = Counter()
    transactions: dict[str, set[str]] = defaultdict(set)
    rows = []
    for event in _ordered(events):
        if (
            event["block_number"] != current.number
            or event["block_hash"] != current.block_hash
            or event["status"] in _PAIRED
        ):
            raise ValueError("unexpected block or preclassified target swap")
        pid, tx = event["pool_id"], event["tx_hash"]
        transactions[pid].add(tx)
        row = {
            **event,
            **_FLAGS,
            "event_status": event["status"],
            "counts_toward_threshold": False,
            "parent_hash": current.parent_hash,
            "child_timestamp": current.timestamp,
            "prior_same_pool_swaps": swaps[pid],
            "prior_same_pool_transactions": len(transactions[pid]) - 1,
        }
        # Price at most once per swap. A delivered leg is not evidence of the
        # whole route, so only the original candidates can update the outer row.
        leg = dict(event.get("pool_leg_diagnostic", {"status": "missing_delivery_evidence"}))
        if leg["status"] in _PAIRED:
            raise ValueError("preclassified pool leg")
        if event["status"] == "candidate" or leg["status"] == "delivered":
            comparison = {k: event.get(k) for k in _SWAP_FIELDS}
            _pair(previous, current, comparison)
            if event["status"] == "candidate":
                row.update(comparison)
            if leg["status"] == "delivered":
                leg.update(comparison)
        row["pool_leg_diagnostic"] = {**leg, **_LEG_FLAGS}
        swaps[pid] += 1
        rows.append(row)
    return rows


def _flow(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    buys = sum(r["direction"] == "eth_to_reth" for r in rows)
    matched = sum(r["status"] == "matched" for r in rows)
    return {
        "events": len(rows),
        "unique_transactions": len({r["tx_hash"] for r in rows}),
        "burn_receipt_events": sum(r["burn_in_receipt"] for r in rows),
        "direction_counts": dict(Counter(r["direction"] for r in rows)),
        "forward_events": buys,
        "fixed_matches": matched,
        "fixed_match_share_bps": matched * 10_000 // buys if buys else None,
        "with_prior_same_pool_transaction": sum(
            r["prior_same_pool_transactions"] > 0 for r in rows
        ),
    }


def _leg_diagnostic(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Report pool input errors with explicit exclusions and no gate decision."""
    errors: dict[str, list[Fraction]] = defaultdict(list)
    plans = set()
    for row in rows:
        leg = row["pool_leg_diagnostic"]
        if any(leg.get(key) is not False for key in _LEG_FLAGS):
            raise ValueError("unexpected pool leg authority")
        if leg["status"] not in _PAIRED:
            continue
        if (
            row["direction"] != "eth_to_reth"
            or leg.get("delivery") not in ("direct", "third_party", "forwarded", "burned")
            or leg["transfer_log_index"] <= row["log_index"]
            or leg["quote_block_hash"] != row["parent_hash"]
            or leg["quote_block_number"] + 1 != row["block_number"]
            or any(leg[k] != row[k] for k in _SWAP_FIELDS)
            or (
                leg["delivery"] in ("forwarded", "burned")
                and leg.get("downstream_log_index", -1) <= leg["transfer_log_index"]
            )
        ):
            raise ValueError("inconsistent pool leg evidence")
        plans.add(leg["plan_sha256"])
        errors[row["pool_id"]].append(_error(leg, child_timestamp=row["child_timestamp"]))
    if len(plans) > 1:
        raise ValueError("mixed pool leg quote plans")

    def stats(group: Sequence[Mapping[str, Any]], values: list[Fraction]) -> dict[str, Any]:
        summary = summarize_errors(values)
        del summary["within_threshold"]
        legs = [r["pool_leg_diagnostic"] for r in group]
        statuses = Counter(item["status"] for item in legs)
        return {
            **_LEG_FLAGS,
            **summary,
            "events": len(group),
            "additional_pairs": sum(
                r["status"] not in _PAIRED and r["pool_leg_diagnostic"]["status"] in _PAIRED
                for r in group
            ),
            "fixed_matches": statuses.pop("matched", 0),
            "curve_pairs": statuses.pop("curve_paired", 0),
            "exclusions": dict(statuses),
            "delivery_counts": dict(
                Counter(item["delivery"] for item in legs if "delivery" in item)
            ),
        }

    return {
        **stats(rows, [e for group in errors.values() for e in group]),
        "scope": "delivered_pool_swap_events",
        "by_pool": {
            pid: stats([r for r in rows if r["pool_id"] == pid], errors[pid]) for pid in _VENUES
        },
    }


def natural_gate(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Check all forward swaps. Unresolved directions block, reverse swaps only count as flow."""
    observations = []
    plans = set()
    by_order: dict[tuple[str, bool], list[Fraction]] = defaultdict(list)
    ordered = _ordered(rows)
    for row in ordered:
        status = row["status"]
        if any(row.get(key) is not False for key in _FLAGS):
            raise ValueError("unexpected burn gate authority")
        error = None
        if status in _PAIRED:
            if (
                row["direction"] != "eth_to_reth"
                or row.get("event_status") != "candidate"
                or row["quote_block_hash"] != row["parent_hash"]
                or row["quote_block_number"] + 1 != row["block_number"]
                or row.get("counts_toward_threshold") is not (status == "matched")
            ):
                raise ValueError("inconsistent natural comparison")
            plans.add(row["plan_sha256"])
            error = _error(row, child_timestamp=row["child_timestamp"])
            by_order[row["pool_id"], row["prior_same_pool_transactions"] > 0].append(error)
        if row["direction"] == "reth_to_eth":
            if row.get("reth_out_wei") is not None or row.get("realized_eth_in_wei") is not None:
                raise ValueError("reverse swap contains forward amounts")
            continue
        observations.append((status, row["pool_id"], error))
    if len(plans) > 1:
        raise ValueError("mixed natural quote plans")
    flow = _flow(ordered)
    flow["by_pool"] = {pid: _flow([r for r in ordered if r["pool_id"] == pid]) for pid in _VENUES}
    return {
        **_summary(observations, include_curves=False),
        **_FLAGS,
        "scope": "natural_eth_to_reth_swap_events",
        "flow": flow,
        "pool_leg_diagnostic": _leg_diagnostic(ordered),
        # Descriptive only. A preceding swap is not proof of causation.
        "order_diagnostic": {
            "scope": "matched_and_curve_paired",
            "counts_toward_threshold": False,
            "counts_toward_direct_5bps_gate": False,
            "by_pool": {
                pid: {
                    "first_transaction": summarize_errors(by_order[pid, False]),
                    "after_other_transaction": summarize_errors(by_order[pid, True]),
                }
                for pid in _VENUES
            },
        },
        "comparison_counts": dict(Counter(r["status"] for r in ordered)),
        "combined_diagnostic": {**_summary(observations, include_curves=True), **_FLAGS},
    }
