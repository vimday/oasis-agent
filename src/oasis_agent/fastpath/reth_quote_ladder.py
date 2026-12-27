"""Precommit exact-output ETH/rETH levels and single-interval integer price curves.

The capture binds this object to a parent block. Replay must compare it with the
ladder rebuilt from that block's original response before using any curve estimate.
"""

import re
from bisect import bisect_left
from collections.abc import Mapping, Sequence
from typing import Any, Final

from oasis_agent.fastpath.cl_depth_quote import (
    FEE_PIPS_DENOMINATOR,
    UNIV4_MAX_PROTOCOL_FEE,
    calculate_univ4_swap_fee,
)
from oasis_agent.fastpath.cl_tick_probe import CANONICAL_RETH_VENUES
from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_FEE_U64, EKUBO_ETH_RETH_POOL_ID
from oasis_agent.fastpath.reth_direct_quotes import _LP_FEES, direct_quotes_for_size
from oasis_agent.models.common import canonical_json, sha256_hex

STANDARD_SIZES_WEI: Final[tuple[int, ...]] = (
    *(m * 10**e for e in range(14, 20) for m in (1, 2, 5)),
    10**20,
)
# Preserve every standard output for a paired comparison on the same future flow.
# The additions are round rETH quantities in the five occupied historical gaps.
NATURAL_SIZES_WEI: Final[tuple[int, ...]] = tuple(
    sorted(
        (
            *STANDARD_SIZES_WEI,
            *(n * 10**15 for n in (6, 7, 8, 9, 12, 14, 16, 18, 30, 40, 60, 80, 750)),
        )
    )
)
_POOLS: Final = dict(
    sorted((pid, venue) for venue, _, _, pid, _ in CANONICAL_RETH_VENUES if pid is not None)
)
_SCHEMA: Final = "reth_direct_ladder.v2"
_MAX_BISECTIONS: Final = 127
_BOUNDARY: Final = "active_tick_boundary"


def _decimal(value: object, bits: int = 127) -> int:
    if (
        type(value) is not str
        or len(value) > 58
        or not re.fullmatch("[1-9][0-9]*", value)
        or int(value) >= 1 << bits
    ):
        raise ValueError("invalid positive decimal integer")
    return int(value)


def _checked(sizes: tuple[int, ...]) -> tuple[int, ...]:
    if (
        type(sizes) is not tuple
        or not 2 <= len(sizes) <= 32
        or any(type(n) is not int or not 0 < n < 1 << 127 for n in sizes)
        or tuple(sorted(set(sizes))) != sizes
    ):
        raise ValueError("expected 2..32 strictly increasing positive int128 amounts")
    return sizes


def parse_ladder_sizes(text: str) -> tuple[int, ...]:
    """Parse a named ladder or a strict, bounded sequence of rETH wei."""
    if type(text) is not str or len(text) > 32 * 40 - 1:
        raise ValueError("invalid ladder sizes")
    if text == "standard":
        return STANDARD_SIZES_WEI
    if text == "natural32":
        return NATURAL_SIZES_WEI
    return _checked(tuple(_decimal(n) for n in text.split(",")))


def ladder_plan(probe: int, sizes: tuple[int, ...]) -> dict[str, Any]:
    """Bind the probe, complete level set and curve rule before observing a fill."""
    if type(probe) is not int or not 0 < probe < 1 << 127:
        raise ValueError("expected positive int128 probe")
    amounts = _checked(tuple(sorted({probe, *_checked(sizes)})))
    plan: dict[str, Any] = {
        "schema": "reth_direct_ladder_plan.v2",
        "probe_size_reth_wei": str(probe),
        "sizes_wei": [str(n) for n in amounts],
        "algorithm": "single_tick_exact_output_ceil.v1",
        "coverage": "adjacent_quoted_levels_open_or_same_pool_depth_limit_right_closed",
        "depth_limit": {
            "rule": "bisect_last_quote_to_first_active_tick_boundary",
            "max_bisections": _MAX_BISECTIONS,
            "next_wei_required": _BOUNDARY,
            "counts_as_fixed_level": False,
        },
    }
    return {**plan, "plan_sha256": sha256_hex(canonical_json(plan))}


def _cost(pool_id: str, curve: Mapping[str, Any], amount: int) -> int:
    """Use only captured coefficients, preserving all three rounding steps."""
    ekubo = pool_id == EKUBO_ETH_RETH_POOL_ID
    price = _decimal(curve["sqrt_price"], 192 if ekubo else 160)
    liquidity = _decimal(curve["liquidity"], 128)
    fee = _decimal(curve["fee_num"], 64)
    bits, denominator = (128, 1 << 64) if ekubo else (96, FEE_PIPS_DENOMINATOR)
    if curve["fraction_bits"] != str(bits) or curve["fee_den"] != str(denominator):
        raise ValueError("wrong curve units")
    if ekubo:
        if fee != EKUBO_ETH_RETH_FEE_U64:
            raise ValueError("invalid Ekubo fee")
    else:
        lp = _LP_FEES[pool_id]
        if not lp <= fee <= calculate_univ4_swap_fee(lp, UNIV4_MAX_PROTOCOL_FEE, zero_for_one=True):
            raise ValueError("unreachable v4 fee")
    q = 1 << bits
    delta = -(-(amount * q) // liquidity)
    if delta >= price or fee >= denominator:
        raise ValueError("invalid frozen curve")
    # Nested upward divisions in v4 amount0Delta equal one division by the product.
    net = -(-(liquidity * q * delta) // (price * (price - delta)))
    gross = -(-(net * denominator) // (denominator - fee))
    if not 0 < gross < 1 << 127:
        raise ValueError("out-of-range ETH input")
    return gross


def _depth_limit(
    pool: Mapping[str, Any], index: int, lower: int, upper: int
) -> dict[str, str] | None:
    """Bisect only during capture. Keep a quoted low and a proven boundary high."""
    low, high = lower, upper
    cost = None
    for _ in range(_MAX_BISECTIONS):
        if high - low <= 1:
            break
        mid = (low + high) // 2
        row = direct_quotes_for_size((pool,), mid)[index]
        if row["status"] == "quoted":
            low, cost = mid, row["eth_in_wei"]
        elif row["status"] == _BOUNDARY:
            high = mid
        else:
            return None
    if cost is None or high != low + 1:
        return None
    return {
        "reth_out_wei": str(low),
        "eth_in_wei": cost,
        "next_reth_out_wei": str(high),
        "next_status": _BOUNDARY,
    }


def build_ladder(pools: Sequence[Mapping[str, Any]], plan: Mapping[str, Any]) -> dict[str, Any]:
    """Capture quotes before the next block, retaining failed levels and their reasons."""
    texts = plan.get("sizes_wei")
    if type(texts) is not list or not 2 <= len(texts) <= 32:
        raise ValueError("invalid ladder sizes")
    sizes = tuple(_decimal(text) for text in texts)
    probe = _decimal(plan.get("probe_size_reth_wei"))
    if plan != ladder_plan(probe, sizes):
        raise ValueError("invalid ladder plan")
    levels: list[dict[str, Any]] = [
        {"reth_out_wei": str(n), "quotes": direct_quotes_for_size(pools, n)} for n in sizes
    ]
    curves: dict[str, Any] = {}
    for index, pid in enumerate(_POOLS):
        fixed = [level["quotes"][index] for level in levels]
        rows = [row for row in fixed if row["status"] == "quoted"]
        if not rows:
            curves[pid] = None
            continue
        # A successful quote already verified the unique pool, fee, tick and direction.
        pool = next(p for p in pools if p.get("pool_id") == pid)
        ekubo = pid == EKUBO_ETH_RETH_POOL_ID
        curve: dict[str, Any] = {
            "lower_reth_wei": rows[0]["reth_out_wei"],
            "upper_reth_wei": rows[-1]["reth_out_wei"],
            "fraction_bits": "128" if ekubo else "96",
            "sqrt_price": str(pool["fixed_sqrt_ratio_x128" if ekubo else "sqrt_price_x96"]),
            "liquidity": str(pool["liquidity"]),
            "fee_num": str(EKUBO_ETH_RETH_FEE_U64 if ekubo else pool["swap_fee_pips"]),
            "fee_den": str(1 << 64) if ekubo else "1000000",
            "depth_limit": None,
        }
        stop = len(rows)
        if stop < len(fixed) and all(q["status"] == _BOUNDARY for q in fixed[stop:]):
            point = _depth_limit(pool, index, sizes[stop - 1], sizes[stop])
            if point is not None:
                curve["depth_limit"] = point
                rows.append(point)
        if any(
            str(_cost(pid, curve, int(row["reth_out_wei"]))) != row["eth_in_wei"] for row in rows
        ):
            raise ValueError("frozen curve disagrees with a captured quote")
        curves[pid] = curve
    ladder = {
        "schema": _SCHEMA,
        "plan_sha256": plan["plan_sha256"],
        "probe_size_reth_wei": str(probe),
        "levels": levels,
        "curves": curves,
    }
    return {**ladder, "ladder_sha256": sha256_hex(canonical_json(ladder))}


def curve_quote(ladder: Mapping[str, Any], pool_id: str, reth_out_wei: int) -> dict[str, Any]:
    """Evaluate strict level interiors or a precomputed extension through its safe endpoint."""
    result: dict[str, Any] = {
        "status": "invalid_ladder",
        "eth_in_wei": None,
        "lower_reth_wei": None,
        "upper_reth_wei": None,
        "upper_kind": None,
    }
    if type(pool_id) is not str or pool_id not in _POOLS:
        return {**result, "status": "unknown_pool"}
    if type(reth_out_wei) is not int or not 0 < reth_out_wei < 1 << 127:
        return {**result, "status": "amount_out_of_range"}
    try:
        levels = ladder["levels"]
        if ladder["schema"] != _SCHEMA or type(levels) is not list or not 2 <= len(levels) <= 32:
            return result
        body = {k: v for k, v in ladder.items() if k != "ladder_sha256"}
        if ladder["ladder_sha256"] != sha256_hex(canonical_json(body)):
            return result
        sizes = tuple(_decimal(level["reth_out_wei"]) for level in levels)
        probe = _decimal(ladder["probe_size_reth_wei"])
        if probe not in sizes or ladder_plan(probe, sizes)["plan_sha256"] != ladder["plan_sha256"]:
            return result
        right = bisect_left(sizes, reth_out_wei)
        if right < len(sizes) and sizes[right] == reth_out_wei:
            return {**result, "status": "exact_level"}
        if not 0 < right < len(sizes):
            return {**result, "status": "outside_ladder"}
        lo, hi = sizes[right - 1], sizes[right]
        result.update(lower_reth_wei=str(lo), upper_reth_wei=str(hi), upper_kind="level")
        costs: list[int] = []
        index = list(_POOLS).index(pool_id)
        for position, level in enumerate(levels):
            quotes = level["quotes"]
            if [(q["pool_id"], q["venue"]) for q in quotes] != list(_POOLS.items()):
                return result
            row = quotes[index]
            if row["reth_out_wei"] != level["reth_out_wei"]:
                return result
            # Successful levels of a single active interval must form a prefix.
            if row["status"] == "quoted":
                if position != len(costs):
                    return result
                costs.append(_decimal(row["eth_in_wei"]))
            elif row["eth_in_wei"] is not None:
                return result
        if right > len(costs):
            return {**result, "status": "unquoted_endpoint"}
        curve = ladder["curves"][pool_id]
        if curve["lower_reth_wei"] != str(sizes[0]) or curve["upper_reth_wei"] != str(
            sizes[len(costs) - 1]
        ):
            return result
        lower = costs[right - 1]
        if right == len(costs):
            point = curve["depth_limit"]
            if point is None or any(
                level["quotes"][index]["status"] != _BOUNDARY for level in levels[right:]
            ):
                return {**result, "status": "unquoted_endpoint"}
            limit = _decimal(point["reth_out_wei"])
            if (
                not lo < limit < hi
                or point["next_reth_out_wei"] != str(limit + 1)
                or point["next_status"] != _BOUNDARY
            ):
                return result
            if reth_out_wei > limit:
                return {**result, "status": "unquoted_endpoint"}
            hi, upper = limit, _decimal(point["eth_in_wei"])
            result.update(upper_reth_wei=str(hi), upper_kind="depth_limit")
        else:
            upper = costs[right]
        if lower != _cost(pool_id, curve, lo) or upper != _cost(pool_id, curve, hi):
            return result
        cost = _cost(pool_id, curve, reth_out_wei)
        if not lower <= cost <= upper:
            return result
        return {**result, "status": "quoted", "eth_in_wei": str(cost)}
    except TypeError, KeyError, ValueError, IndexError:
        return result
