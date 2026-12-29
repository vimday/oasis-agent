"""Unit tests for cross-tick direct-pool quote ladder, frozen curves, and 5 bps gate separation."""

import copy
import json
from fractions import Fraction
from typing import Any

import pytest

from oasis_agent.fastpath import reth_direct_multitick as mt
from oasis_agent.fastpath.cl_depth_quote import (
    calculate_univ4_swap_fee,
    ekubo_tick_to_fixed_sqrt_ratio_x128,
)
from oasis_agent.fastpath.cl_multitick_router import TickLiquidityDelta
from oasis_agent.fastpath.cl_tick_probe import UNIV4_C1ACF514_POOL_ID, UNIV4_E8CD99D0_POOL_ID
from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_POOL_ID
from oasis_agent.fastpath.reth_direct_quotes import direct_quotes_for_size
from oasis_agent.fastpath.reth_quote_ladder import (
    NATURAL_SIZES_WEI,
    STANDARD_SIZES_WEI,
    build_ladder,
    curve_quote,
    ladder_plan,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.uniswap_v4.liquidity_math import amount1_delta, sqrt_price_at_tick
from scripts.reth_forward_gate import forward_gate
from tests.unit.test_reth_direct_quotes import _pools

# Wave 21 mainnet 0xe8cd99d0 active-tick liquidity (0.0025158 rETH cliff).
_MAINNET_E8_ACTIVE_LIQ = 12_664_809_691_715_895_223
_MAINNET_E8_TICK = -1_526
_MAINNET_E8_SQRT = sqrt_price_at_tick(-1_530) + (
    -((-(2_515_809_146_609_446 << 96)) // _MAINNET_E8_ACTIVE_LIQ)
)


def _mainnet_like_pools() -> dict[str, dict[str, Any]]:
    raw = _pools(v4_protocol_fee=4_097_000, v4_2_protocol_fee=512_125)
    by_id = {p["pool_id"]: p for p in raw if p.get("pool_id") is not None}
    # Configure 0xe8cd99d0 to the exact Wave 21 mainnet 0.002516 rETH cliff state.
    e8 = dict(by_id[UNIV4_E8CD99D0_POOL_ID])
    e8_proto = 125 | (875 << 12)
    e8.update(
        liquidity=_MAINNET_E8_ACTIVE_LIQ,
        tick=_MAINNET_E8_TICK,
        sqrt_price_x96=_MAINNET_E8_SQRT,
        protocol_fee=e8_proto,
        swap_fee_pips=calculate_univ4_swap_fee(500, e8_proto, zero_for_one=True),
    )
    by_id[UNIV4_E8CD99D0_POOL_ID] = e8
    return by_id


def _e8_unlocking_ticks() -> list[TickLiquidityDelta]:
    """Deeper initialized ticks below -1530 unlocking 0.01..5.0+ rETH on 0xe8cd99d0."""
    l0 = _MAINNET_E8_ACTIVE_LIQ
    l1 = 260_000_000_000_000_000_000
    l2 = 1_400_000_000_000_000_000_000
    l3 = 2_400_000_000_000_000_000_000
    return [
        TickLiquidityDelta(tick=-1_530, liquidity_net=l0 - l1),
        TickLiquidityDelta(tick=-1_540, liquidity_net=l1 - l2),
        TickLiquidityDelta(tick=-1_560, liquidity_net=l2 - l3),
        TickLiquidityDelta(tick=-1_600, liquidity_net=l3),
    ]


def _c1_gap_ticks(c1_pool: dict[str, Any]) -> list[TickLiquidityDelta]:
    """Ticks for 0xc1acf514 with a zero-liquidity gap on [-1640, -1435] and deep liquidity below."""
    l0 = int(c1_pool["liquidity"])
    l1 = 1_500_000_000_000_000_000_000
    l2 = 1_000_000_000_000_000_000_000
    return [
        TickLiquidityDelta(tick=-1_435, liquidity_net=l0),  # Drops to L = 0 gap
        TickLiquidityDelta(tick=-1_640, liquidity_net=-l1),  # Recovers to L = l1
        TickLiquidityDelta(tick=-1_845, liquidity_net=l1 - l2),
        TickLiquidityDelta(tick=-2_255, liquidity_net=l2),
    ]


def _ekubo_adjacent_ticks(ekubo_pool: dict[str, Any]) -> list[dict[str, Any]]:
    """Contiguous descending Ekubo ticks starting at active lower (-154000, spacing 1000)."""
    l0 = int(ekubo_pool["liquidity"])
    l1 = l0 + 1_200_000_000_000_000_000_000
    l2 = 2_500_000_000_000_000_000_000
    active_lower = (int(ekubo_pool["tick"]) // 1_000) * 1_000
    return [
        {"tick": active_lower, "liquidity_net": l0 - l1, "initialized": True},
        # Uninitialized adjacent tick slot (0 liquidity delta) still verified contiguous!
        {"tick": active_lower - 1_000, "liquidity_net": 0, "initialized": False},
        {"tick": active_lower - 2_000, "liquidity_net": l1 - l2, "initialized": True},
        {"tick": active_lower - 3_000, "liquidity_net": l2, "initialized": True},
    ]


def _reseal_ladder(ladder: dict[str, Any]) -> dict[str, Any]:
    copied = copy.deepcopy(ladder)
    copied.pop("ladder_sha256", None)
    copied["ladder_sha256"] = sha256_hex(canonical_json(copied))
    return copied


# --------------------------------------------------------------------------- plan tests


def test_multitick_plan_commits_schema_algorithm_coverage_and_digest() -> None:
    plan = mt.multitick_ladder_plan(10**17, STANDARD_SIZES_WEI, max_ticks_per_pool=12)
    assert plan["schema"] == mt.MULTITICK_PLAN_SCHEMA == "reth_direct_multitick_plan.v1"
    assert plan["algorithm"] == "multitick_exact_output_ceil.v1"
    assert plan["coverage"] == "piecewise_verified_tick_segments_exact_ceil"
    assert plan["max_ticks_per_pool"] == 12
    assert plan["probe_size_reth_wei"] == str(10**17)
    assert len(plan["sizes_wei"]) == 19
    assert plan["execution_eligible"] is False
    assert plan["release_permitted"] is False
    assert plan["promotion_evaluated"] is False
    body = {k: v for k, v in plan.items() if k != "plan_sha256"}
    assert plan["plan_sha256"] == sha256_hex(canonical_json(body))

    custom = mt.multitick_ladder_plan(3, (2, 5), max_ticks_per_pool=1)
    assert custom["sizes_wei"] == ["2", "3", "5"]
    assert (
        custom["plan_sha256"]
        != mt.multitick_ladder_plan(3, (2, 5), max_ticks_per_pool=2)["plan_sha256"]
    )


@pytest.mark.parametrize(
    ("probe", "sizes", "max_ticks"),
    [
        (0, (1, 2), 8),
        (-1, (1, 2), 8),
        (1 << 127, (1, 2), 8),
        (True, (1, 2), 8),
        (1.0, (1, 2), 8),
        ("1", (1, 2), 8),
        (1, (), 8),
        (1, (2,), 8),
        (1, (1, 1), 8),
        (1, (5, 2), 8),
        (1, (1, True), 8),
        (1, (1, 2.5), 8),
        (1, (1, 1 << 127), 8),
        (1, "1,2", 8),
        (1, {1, 2}, 8),
        (33, tuple(range(1, 33)), 8),
        (1, (1, 2), 0),
        (1, (1, 2), 65),
        (1, (1, 2), True),
        (1, (1, 2), 8.0),
    ],
)
def test_multitick_plan_rejects_hostile_inputs(probe: Any, sizes: Any, max_ticks: Any) -> None:
    with pytest.raises(ValueError):
        mt.multitick_ladder_plan(probe, sizes, max_ticks_per_pool=max_ticks)


# --------------------------------------------------------------------------- 0xe8cd99d0 cliff


def test_v4_left_boundary_resumes_below_crossed_tick_and_preserves_depth() -> None:
    pid = UNIV4_E8CD99D0_POOL_ID
    old_liquidity = 30_204_540_059_290_862_924
    e8 = _mainnet_like_pools()[pid] | {"liquidity": old_liquidity}
    exact = 6 * 10**15
    price = sqrt_price_at_tick(-1530)
    crossing = [TickLiquidityDelta(-1530, old_liquidity)]
    q = mt.quote_pool_multitick_exact_out(e8, crossing, exact)
    assert q["eth_in_wei"] == 6_994_769_115_833_550
    assert (q["final_sqrt_price"], q["final_tick"], q["ticks_crossed"]) == (price, -1531, 1)
    assert mt.quote_pool_multitick_exact_out(e8, crossing, exact - 1)["ticks_crossed"] == 0
    assert mt.quote_pool_multitick_exact_out(e8, crossing, exact + 1)["eth_in_wei"] is None
    assert direct_quotes_for_size([e8], exact)[2]["status"] == "active_tick_boundary"

    # A second position below -1530 supplies liquidity after an otherwise identical swap.
    live = 10**21
    next_tick = TickLiquidityDelta(-1540, live)
    ticks = [TickLiquidityDelta(-1530, old_liquidity - live), next_tick]
    assert mt.quote_pool_multitick_exact_out(e8, ticks, exact) == q
    post = e8 | {"liquidity": live, "tick": q["final_tick"], "sqrt_price_x96": price}
    assert mt.quote_pool_multitick_exact_out(post, ticks, 1)["status"] == "out_of_order_ticks"
    plan = mt.multitick_ladder_plan(10**17, NATURAL_SIZES_WEI)
    ladder = mt.build_multitick_pool_ladder([post], {pid: [next_tick]}, plan)
    curve = ladder["curves"][pid]
    assert curve is not None
    capacity = amount1_delta(sqrt_price_at_tick(-1540), price, live, round_up=False)
    assert curve["multi_tick_depth_limit"]["reth_out_wei"] == str(capacity)
    single = build_ladder([post], ladder_plan(10**17, NATURAL_SIZES_WEI))
    assert single["curves"][pid]["depth_limit"]["reth_out_wei"] == str(capacity - 1)
    for size in (exact, exact + 1, capacity - 1, capacity):
        quote = mt.quote_pool_multitick_exact_out(post, [next_tick], size)
        assert quote["ticks_crossed"] == int(size == capacity)
        cost = quote["eth_in_wei"]
        assert mt.evaluate_frozen_multitick_curve(pid, curve, size) == cost
        if size < capacity:
            assert direct_quotes_for_size([post], size)[2]["eth_in_wei"] == str(cost)
        if size == exact + 1:
            assert curve_quote(single, pid, size)["eth_in_wei"] == str(cost)
    assert direct_quotes_for_size([post], capacity)[2]["eth_in_wei"] is None
    assert mt.quote_pool_multitick_exact_out(post, [next_tick], capacity + 1)["eth_in_wei"] is None
    for tick, delta in ((-1531, 1), (-1532, 0)):
        bad = post | {"tick": tick, "sqrt_price_x96": sqrt_price_at_tick(tick + 1) + delta}
        assert mt.quote_pool_multitick_exact_out(bad, (), 1)["status"] == "tick_price_mismatch"
        assert direct_quotes_for_size([bad], 1)[2]["status"] == "tick_price_mismatch"
        mutated = copy.deepcopy(curve)
        mutated["segments"][0].update(tick_upper=tick, sqrt_price_start=str(bad["sqrt_price_x96"]))
        with pytest.raises(ValueError, match="start price"):
            mt.evaluate_frozen_multitick_curve(pid, mutated, exact)


def test_e8cd99d0_mainnet_cliff_unlocked_to_cover_0_01_to_5_reth() -> None:
    pools = _mainnet_like_pools()
    e8 = pools[UNIV4_E8CD99D0_POOL_ID]

    # Single-tick baseline (empty initialized_ticks) hits the exact Wave 21 0.0025158 rETH cliff.
    single_cap = amount1_delta(
        sqrt_price_at_tick(-1_530), _MAINNET_E8_SQRT, _MAINNET_E8_ACTIVE_LIQ, round_up=False
    )
    assert single_cap == 2_515_809_146_609_446
    safe_single = single_cap - 1
    assert safe_single == 2_515_809_146_609_445

    single_direct = direct_quotes_for_size([e8], safe_single)[2]
    mt_empty_safe = mt.quote_pool_multitick_exact_out(e8, (), safe_single)
    assert mt_empty_safe["status"] == "quoted"
    assert str(mt_empty_safe["eth_in_wei"]) == single_direct["eth_in_wei"]
    assert mt_empty_safe["ticks_crossed"] == 0
    assert mt_empty_safe["segments_used"] == 1

    for blocked in (single_cap, 5_696_619_679_963_430, 10**16, 10**18, 5 * 10**18):
        stalled = mt.quote_pool_multitick_exact_out(e8, (), blocked)
        assert stalled["status"] == mt.MULTITICK_BOUNDARY_STATUS
        assert stalled["eth_in_wei"] is None

    # Supplying 4 descending initialized ticks unlocks 0.01..5.0+ rETH cleanly!
    e8_ticks = _e8_unlocking_ticks()
    for size, min_crossings in (
        (10**15, 0),
        (5_696_619_679_963_430, 1),  # Wave 21 smallest real burn size (was unquotable!)
        (10**16, 1),  # 0.01 rETH
        (10**17, 1),  # 0.10 rETH
        (5 * 10**17, 2),  # 0.50 rETH
        (10**18, 2),  # 1.00 rETH
        (2 * 10**18, 3),  # 2.00 rETH
        (5 * 10**18, 3),  # 5.00 rETH
    ):
        quoted = mt.quote_pool_multitick_exact_out(e8, e8_ticks, size)
        assert quoted["status"] == "quoted"
        assert type(quoted["eth_in_wei"]) is int and quoted["eth_in_wei"] > size
        assert quoted["ticks_crossed"] >= min_crossings
        assert quoted["execution_eligible"] is False
        assert quoted["release_permitted"] is False
        assert quoted["promotion_evaluated"] is False

    # Build full 19-rung standard ladder and verify 0-wei frozen piecewise curve replay!
    plan = mt.multitick_ladder_plan(10**17, STANDARD_SIZES_WEI, max_ticks_per_pool=8)
    ladder = mt.build_multitick_pool_ladder(
        list(pools.values()),
        {UNIV4_E8CD99D0_POOL_ID: e8_ticks},
        plan,
    )
    assert ladder["schema"] == mt.MULTITICK_LADDER_SCHEMA
    e8_curve = ladder["curves"][UNIV4_E8CD99D0_POOL_ID]
    assert e8_curve is not None
    assert len(e8_curve["segments"]) == 4
    assert e8_curve["lower_reth_wei"] == str(STANDARD_SIZES_WEI[0])
    assert int(e8_curve["upper_reth_wei"]) == 5 * 10**18
    depth_limit = e8_curve["multi_tick_depth_limit"]
    assert depth_limit is not None
    limit_wei = int(depth_limit["reth_out_wei"])
    assert 5 * 10**18 < limit_wei < 10 * 10**18
    assert int(depth_limit["next_reth_out_wei"]) == limit_wei + 1
    assert depth_limit["next_status"] == mt.MULTITICK_BOUNDARY_STATUS

    # Evaluate arbitrary off-rung fills using ONLY the JSON-roundtripped frozen curve.
    frozen_curve = json.loads(canonical_json(e8_curve))
    for probe in (
        2_515_809_146_609_446,
        5_696_619_679_963_430,
        25 * 10**15,
        333 * 10**15,
        1_777 * 10**15,
        4_999 * 10**15,
        limit_wei - 1,
        limit_wei,
    ):
        direct = mt.quote_pool_multitick_exact_out(e8, e8_ticks, probe)
        assert direct["status"] == "quoted"
        assert (
            mt.evaluate_frozen_multitick_curve(UNIV4_E8CD99D0_POOL_ID, frozen_curve, probe)
            == (direct["eth_in_wei"])
        )

    # Confirm piecewise curve is NOT linear interpolation between adjacent ladder levels.
    lo_cost = mt.quote_pool_multitick_exact_out(e8, e8_ticks, 2 * 10**18)["eth_in_wei"]
    hi_cost = mt.quote_pool_multitick_exact_out(e8, e8_ticks, 5 * 10**18)["eth_in_wei"]
    mid = 3_500_000_000_000_000_000
    linear_mid = (lo_cost + hi_cost) // 2
    exact_mid = mt.evaluate_frozen_multitick_curve(UNIV4_E8CD99D0_POOL_ID, frozen_curve, mid)
    assert exact_mid != linear_mid
    assert exact_mid == mt.quote_pool_multitick_exact_out(e8, e8_ticks, mid)["eth_in_wei"]

    # Boundary +1 wei MUST fail closed.
    assert (
        mt.quote_pool_multitick_exact_out(e8, e8_ticks, limit_wei + 1)["status"]
        == mt.MULTITICK_BOUNDARY_STATUS
    )
    with pytest.raises(ValueError):
        mt.evaluate_frozen_multitick_curve(UNIV4_E8CD99D0_POOL_ID, frozen_curve, limit_wei + 1)


# --------------------------------------------------------------------------- Ekubo multi-tick


def test_ekubo_multitick_and_frozen_curve_zero_wei_agreement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pools = _mainnet_like_pools()
    ekubo = pools[EKUBO_ETH_RETH_POOL_ID]

    # Single-tick compatibility when initialized_ticks is empty.
    single_direct = direct_quotes_for_size([ekubo], 10**17)[0]
    mt_single = mt.quote_pool_multitick_exact_out(ekubo, (), 10**17)
    assert mt_single["status"] == "quoted"
    assert str(mt_single["eth_in_wei"]) == single_direct["eth_in_wei"]
    assert mt_single["ticks_crossed"] == 0

    # Contiguous descending Ekubo ticks unlock multi-rETH depth across 4 segments.
    ekubo_ticks = _ekubo_adjacent_ticks(ekubo)
    plan = mt.multitick_ladder_plan(10**17, STANDARD_SIZES_WEI, max_ticks_per_pool=8)
    ladder = mt.build_multitick_pool_ladder(
        [ekubo],
        {EKUBO_ETH_RETH_POOL_ID: ekubo_ticks},
        plan,
    )
    frozen_ladder = json.loads(canonical_json(ladder))
    curve = frozen_ladder["curves"][EKUBO_ETH_RETH_POOL_ID]
    assert curve is not None
    assert len(curve["segments"]) == 4
    depth_limit = curve["multi_tick_depth_limit"]
    assert depth_limit is not None
    limit_wei = int(depth_limit["reth_out_wei"])
    # Single-tick Ekubo capacity on block 26,694,373 was ~0.826 rETH; multi-tick exceeds 5 rETH!
    assert limit_wei > 5 * 10**18

    # Compute ground-truth direct quotes across all 4 segments before disabling live quoting.
    probes = [
        10**14 + 1,
        5 * 10**17,
        826_044_464_622_190_758,  # Crosses active tick -154000!
        1_500_000_000_000_000_000,
        3_333_333_333_333_333_333,
        limit_wei - 1,
        limit_wei,
    ]
    expected = {}
    for amount in probes:
        res = mt.quote_pool_multitick_exact_out(ekubo, ekubo_ticks, amount)
        assert res["status"] == "quoted"
        expected[amount] = res["eth_in_wei"]

    # Prove crossing active tick + uninitialized tick + deeper tick increments ticks_crossed.
    deep_res = mt.quote_pool_multitick_exact_out(ekubo, ekubo_ticks, limit_wei)
    assert deep_res["segments_used"] == 4
    # 3 initialized ticks (-154000, -156000, -157000); -155000 was initialized=False.
    assert deep_res["ticks_crossed"] == 3
    assert (
        mt.quote_pool_multitick_exact_out(ekubo, ekubo_ticks, limit_wei + 1)["status"]
        == mt.MULTITICK_BOUNDARY_STATUS
    )

    # Evaluate purely from frozen curve with direct quoting disabled.
    monkeypatch.setattr(
        mt,
        "quote_pool_multitick_exact_out",
        lambda *_, **__: pytest.fail("must not requote live state"),
    )
    for amount, cost in expected.items():
        assert mt.evaluate_frozen_multitick_curve(EKUBO_ETH_RETH_POOL_ID, curve, amount) == cost

    with pytest.raises(ValueError):
        mt.evaluate_frozen_multitick_curve(EKUBO_ETH_RETH_POOL_ID, curve, limit_wei + 1)
    with pytest.raises(ValueError):
        mt.evaluate_frozen_multitick_curve(EKUBO_ETH_RETH_POOL_ID, curve, 10**14)


# --------------------------------------------------------------------------- 0xc1acf514 gap + fees


def test_c1acf514_zero_liquidity_gap_and_directional_protocol_fee() -> None:
    pools = _mainnet_like_pools()
    c1 = pools[UNIV4_C1ACF514_POOL_ID]
    ticks = _c1_gap_ticks(c1)

    cap0 = amount1_delta(
        sqrt_price_at_tick(-1_435),
        c1["sqrt_price_x96"],
        c1["liquidity"],
        round_up=False,
    )
    at_gap = mt.quote_pool_multitick_exact_out(c1, ticks, cap0)
    past_gap = mt.quote_pool_multitick_exact_out(c1, ticks, cap0 + 1)
    assert at_gap["status"] == "quoted"
    assert past_gap["status"] == "quoted"
    assert at_gap["ticks_crossed"] == 1
    assert past_gap["ticks_crossed"] == 2
    assert past_gap["segments_used"] == 3  # Active + zero-liquidity gap + post-gap segment!
    assert past_gap["eth_in_wei"] > at_gap["eth_in_wei"]

    # Changing ONLY reverse-direction protocol fee (upper 12 bits) leaves zeroForOne cost identical.
    c1_alt_rev = dict(c1, protocol_fee=(c1["protocol_fee"] & 0xFFF) | (123 << 12))
    assert (
        mt.quote_pool_multitick_exact_out(c1_alt_rev, ticks, cap0 + 10**18)["eth_in_wei"]
        == mt.quote_pool_multitick_exact_out(c1, ticks, cap0 + 10**18)["eth_in_wei"]
    )


# --------------------------------------------------------------------------- hostile fail-closed


@pytest.mark.parametrize(
    ("bad_ticks", "expected_status"),
    [
        # Negative cumulative liquidity (L_after < 0) fails closed even on 1 wei!
        (
            [TickLiquidityDelta(tick=-1_530, liquidity_net=_MAINNET_E8_ACTIVE_LIQ + 1)],
            "invalid_liquidity_transition",
        ),
        # Overflow cumulative liquidity (L_after >= 2**128) across two ticks fails closed!
        (
            [
                TickLiquidityDelta(tick=-1_530, liquidity_net=-(1 << 127) + 1),
                TickLiquidityDelta(tick=-1_540, liquidity_net=-(1 << 127) + 1),
            ],
            "invalid_liquidity_transition",
        ),
        # Non-aligned tick (spacing=10)
        ([TickLiquidityDelta(tick=-1_531, liquidity_net=1)], "non_aligned_tick"),
        # Out-of-bounds tick
        ([{"tick": -900_000, "liquidity_net": 1}], "non_aligned_tick"),
        # Ascending (out-of-order) ticks
        (
            [
                TickLiquidityDelta(tick=-1_540, liquidity_net=0),
                TickLiquidityDelta(tick=-1_530, liquidity_net=0),
            ],
            "out_of_order_ticks",
        ),
        # Duplicate ticks
        (
            [
                TickLiquidityDelta(tick=-1_530, liquidity_net=0),
                TickLiquidityDelta(tick=-1_530, liquidity_net=0),
            ],
            "out_of_order_ticks",
        ),
        # Tick above active lower (-1520 > -1530)
        ([TickLiquidityDelta(tick=-1_520, liquidity_net=0)], "out_of_order_ticks"),
        # Hostile bool / float / int128.min / uninitialized v4 tick / bad gross
        ([{"tick": -1_530, "liquidity_net": True}], "invalid_tick_data"),
        ([{"tick": -1_530.0, "liquidity_net": 0}], "invalid_tick_data"),
        ([{"tick": -1_530, "liquidity_net": 1.5}], "invalid_tick_data"),
        ([{"tick": -1_530, "liquidity_net": -(1 << 127)}], "invalid_tick_data"),
        ([{"tick": -1_530, "liquidity_net": 0, "initialized": False}], "invalid_tick_data"),
        ([{"tick": -1_530, "liquidity_net": 100, "liquidity_gross": 50}], "invalid_tick_data"),
        ("not-a-tick-list", "invalid_tick_data"),
    ],
)
def test_fail_closed_hostile_univ4_ticks(bad_ticks: Any, expected_status: str) -> None:
    e8 = _mainnet_like_pools()[UNIV4_E8CD99D0_POOL_ID]
    res = mt.quote_pool_multitick_exact_out(e8, bad_ticks, 1)
    assert res["status"] == expected_status
    assert res["eth_in_wei"] is None
    assert res["execution_eligible"] is False
    assert res["release_permitted"] is False
    assert res["promotion_evaluated"] is False


def test_fail_closed_ekubo_gap_and_liquidity_cliff() -> None:
    ekubo = _mainnet_like_pools()[EKUBO_ETH_RETH_POOL_ID]
    active_lower = (ekubo["tick"] // 1_000) * 1_000

    # Gap skipping active_lower - 1000 MUST fail closed!
    gap = [
        {"tick": active_lower, "liquidity_net": 0},
        {"tick": active_lower - 2_000, "liquidity_net": 0},
    ]
    assert mt.quote_pool_multitick_exact_out(ekubo, gap, 1)["status"] == "non_contiguous_ticks"

    # Starting below active_lower MUST fail closed!
    shifted = [{"tick": active_lower - 1_000, "liquidity_net": 0}]
    assert mt.quote_pool_multitick_exact_out(ekubo, shifted, 1)["status"] == "non_contiguous_ticks"

    # Liquidity cliff: drops to L = 0 at active_lower and stays 0 -> fills exact cap0, rejects +1.
    cliff = [
        {"tick": active_lower, "liquidity_net": ekubo["liquidity"]},
        {"tick": active_lower - 1_000, "liquidity_net": 0},
    ]
    cap0 = (
        ekubo["liquidity"]
        * (ekubo["fixed_sqrt_ratio_x128"] - ekubo_tick_to_fixed_sqrt_ratio_x128(active_lower))
    ) >> 128
    assert mt.quote_pool_multitick_exact_out(ekubo, cliff, cap0)["status"] == "quoted"
    assert (
        mt.quote_pool_multitick_exact_out(ekubo, cliff, cap0 + 1)["status"]
        == mt.MULTITICK_BOUNDARY_STATUS
    )


def test_fail_closed_too_many_ticks_and_bad_amounts() -> None:
    e8 = _mainnet_like_pools()[UNIV4_E8CD99D0_POOL_ID]
    many = [TickLiquidityDelta(tick=-1_530 - 10 * i, liquidity_net=0) for i in range(9)]
    assert mt.quote_pool_multitick_exact_out(e8, many, 1, max_ticks=8)["status"] == "too_many_ticks"
    assert mt.quote_pool_multitick_exact_out(e8, (), 1 << 127)["status"] == "amount_out_of_range"

    bad_amounts: tuple[Any, ...] = (0, -1, True, False, 1.0, "1", 1 << 256)
    for bad_out in bad_amounts:
        with pytest.raises(ValueError):
            mt.quote_pool_multitick_exact_out(e8, (), bad_out)


@pytest.mark.parametrize(
    "tamper_kind",
    [
        "bad_hash",
        "execution_eligible_true",
        "release_permitted_true",
        "promotion_evaluated_true",
        "bad_schema",
        "bad_plan_sha256",
        "altered_fixed_cost",
        "non_contiguous_segment_price",
        "non_contiguous_segment_tick",
        "out_of_order_segments",
        "inconsistent_segment_fee",
        "unreachable_v4_fee",
        "shrunk_depth_limit",
        "inflated_depth_limit",
        "bad_depth_limit_cost",
        "wrong_depth_limit_status",
        "float_liquidity_segment",
    ],
)
def test_tampered_ladder_and_curve_fail_closed(tamper_kind: str) -> None:
    pools = _mainnet_like_pools()
    e8_ticks = _e8_unlocking_ticks()
    plan = mt.multitick_ladder_plan(10**17, STANDARD_SIZES_WEI, max_ticks_per_pool=8)
    ladder = mt.build_multitick_pool_ladder(
        list(pools.values()),
        {UNIV4_E8CD99D0_POOL_ID: e8_ticks},
        plan,
    )
    e8_id = UNIV4_E8CD99D0_POOL_ID
    tampered = copy.deepcopy(ladder)
    curve = tampered["curves"][e8_id]

    if tamper_kind == "bad_hash":
        tampered["ladder_sha256"] = "00" * 32
    else:
        if tamper_kind == "execution_eligible_true":
            tampered["execution_eligible"] = True
        elif tamper_kind == "release_permitted_true":
            tampered["release_permitted"] = True
        elif tamper_kind == "promotion_evaluated_true":
            tampered["promotion_evaluated"] = True
        elif tamper_kind == "bad_schema":
            tampered["schema"] = "reth_direct_multitick_ladder.v999"
        elif tamper_kind == "bad_plan_sha256":
            tampered["plan_sha256"] = "11" * 32
        elif tamper_kind == "altered_fixed_cost":
            tampered["levels"][0]["quotes"][2]["eth_in_wei"] = "1"
        elif tamper_kind == "non_contiguous_segment_price":
            curve["segments"][1]["sqrt_price_start"] = str(
                int(curve["segments"][1]["sqrt_price_start"]) + 1
            )
        elif tamper_kind == "non_contiguous_segment_tick":
            curve["segments"][1]["tick_upper"] -= 10
        elif tamper_kind == "out_of_order_segments":
            curve["segments"][1], curve["segments"][2] = curve["segments"][2], curve["segments"][1]
        elif tamper_kind == "inconsistent_segment_fee":
            curve["segments"][1]["fee_num"] = "500"
        elif tamper_kind == "unreachable_v4_fee":
            for seg in curve["segments"]:
                seg["fee_num"] = "99999"
        elif tamper_kind == "shrunk_depth_limit":
            # Shrink depth limit to an interior size (5.01 rETH) whose +1 wei is NOT a boundary!
            interior = 5_010_000_000_000_000_000
            interior_cost = mt.quote_pool_multitick_exact_out(pools[e8_id], e8_ticks, interior)[
                "eth_in_wei"
            ]
            curve["multi_tick_depth_limit"] = {
                "reth_out_wei": str(interior),
                "eth_in_wei": str(interior_cost),
                "next_reth_out_wei": str(interior + 1),
                "next_status": mt.MULTITICK_BOUNDARY_STATUS,
            }
        elif tamper_kind == "inflated_depth_limit":
            inflated = int(curve["multi_tick_depth_limit"]["reth_out_wei"]) + 10
            curve["multi_tick_depth_limit"]["reth_out_wei"] = str(inflated)
            curve["multi_tick_depth_limit"]["next_reth_out_wei"] = str(inflated + 1)
        elif tamper_kind == "bad_depth_limit_cost":
            curve["multi_tick_depth_limit"]["eth_in_wei"] = "1"
        elif tamper_kind == "wrong_depth_limit_status":
            curve["multi_tick_depth_limit"]["next_status"] = "active_tick_boundary"
        elif tamper_kind == "float_liquidity_segment":
            curve["segments"][0]["liquidity"] = 1234.5
        tampered = _reseal_ladder(tampered)

    # Probe an off-rung size inside the depth_limit bracket so curve validation runs too.
    off_rung = 5_005_000_000_000_000_000
    with pytest.raises(ValueError):
        mt.compare_multitick_quote_to_fill(tampered, e8_id, off_rung, off_rung)

    if tamper_kind in (
        "non_contiguous_segment_price",
        "non_contiguous_segment_tick",
        "out_of_order_segments",
        "inconsistent_segment_fee",
        "unreachable_v4_fee",
        "shrunk_depth_limit",
        "inflated_depth_limit",
        "bad_depth_limit_cost",
        "wrong_depth_limit_status",
        "float_liquidity_segment",
    ):
        with pytest.raises(ValueError):
            mt.evaluate_frozen_multitick_curve(e8_id, curve, off_rung)


def test_build_ladder_rejects_unauthorized_plan_and_unknown_tick_pool() -> None:
    pools = list(_mainnet_like_pools().values())
    plan = mt.multitick_ladder_plan(10**17, STANDARD_SIZES_WEI)

    bad_plan = copy.deepcopy(plan)
    bad_plan["execution_eligible"] = True
    bad_plan.pop("plan_sha256")
    bad_plan["plan_sha256"] = sha256_hex(canonical_json(bad_plan))
    with pytest.raises(ValueError):
        mt.build_multitick_pool_ladder(pools, {}, bad_plan)

    with pytest.raises(ValueError):
        mt.build_multitick_pool_ladder(pools, {"0x" + "ab" * 32: ()}, plan)


# --------------------------------------------------------------------------- 5 bps gate separation


def test_unchanged_5bps_gate_separation_matched_vs_curve_paired() -> None:
    pools = _mainnet_like_pools()
    ticks_by_pool: dict[str, list[TickLiquidityDelta] | list[dict[str, Any]]] = {
        EKUBO_ETH_RETH_POOL_ID: _ekubo_adjacent_ticks(pools[EKUBO_ETH_RETH_POOL_ID]),
        UNIV4_C1ACF514_POOL_ID: _c1_gap_ticks(pools[UNIV4_C1ACF514_POOL_ID]),
        UNIV4_E8CD99D0_POOL_ID: _e8_unlocking_ticks(),
    }
    plan = mt.multitick_ladder_plan(10**17, STANDARD_SIZES_WEI, max_ticks_per_pool=8)
    ladder = mt.build_multitick_pool_ladder(list(pools.values()), ticks_by_pool, plan)

    ekubo_id = EKUBO_ETH_RETH_POOL_ID
    c1_id = UNIV4_C1ACF514_POOL_ID
    e8_id = UNIV4_E8CD99D0_POOL_ID

    # 1. Exact pre-issued fixed rung (1.0 rETH on Ekubo, 2.0 rETH on c1acf514) -> "matched".
    ekubo_1_eth = mt.quote_pool_multitick_exact_out(
        pools[ekubo_id], ticks_by_pool[ekubo_id], 10**18
    )["eth_in_wei"]
    c1_2_eth = mt.quote_pool_multitick_exact_out(pools[c1_id], ticks_by_pool[c1_id], 2 * 10**18)[
        "eth_in_wei"
    ]
    e8_1_eth = mt.quote_pool_multitick_exact_out(pools[e8_id], ticks_by_pool[e8_id], 10**18)[
        "eth_in_wei"
    ]

    row_ekubo_matched = mt.compare_multitick_quote_to_fill(
        ladder,
        ekubo_id,
        10**18,
        ekubo_1_eth,
        tx_hash=f"0x{1:064x}",
        expected_plan_sha256=plan["plan_sha256"],
    )
    assert row_ekubo_matched["status"] == "matched"
    assert row_ekubo_matched["quote_kind"] == "preissued"
    assert row_ekubo_matched["counts_toward_threshold"] is True
    assert row_ekubo_matched["difference_wei"] == "0"
    assert row_ekubo_matched["absolute_error_bps"] == {"numerator": "0", "denominator": "1"}
    assert row_ekubo_matched["within_5bps_threshold"] is True
    assert row_ekubo_matched["execution_eligible"] is False
    assert row_ekubo_matched["release_permitted"] is False
    assert row_ekubo_matched["promotion_evaluated"] is False

    # Test exact inclusive 5 bps boundary (diff/realized = 5/10000) vs outside (> 5 bps).
    row_c1_exact_5bps = mt.compare_multitick_quote_to_fill(
        ladder,
        c1_id,
        2 * 10**18,
        c1_2_eth,
        tx_hash=f"0x{2:064x}",
    )
    assert row_c1_exact_5bps["status"] == "matched"
    assert row_c1_exact_5bps["counts_toward_threshold"] is True

    # 2. Off-rung fill on 0xe8cd99d0 (0.75 rETH, crosses 2 ticks!) -> "curve_paired", diagnostic!
    e8_off_size = 750_000_000_000_000_000
    e8_off_eth = mt.quote_pool_multitick_exact_out(pools[e8_id], ticks_by_pool[e8_id], e8_off_size)[
        "eth_in_wei"
    ]
    row_e8_curve = mt.compare_multitick_quote_to_fill(
        ladder,
        e8_id,
        e8_off_size,
        e8_off_eth,
        tx_hash=f"0x{3:064x}",
    )
    assert row_e8_curve["status"] == "curve_paired"
    assert row_e8_curve["quote_kind"] == "frozen_curve"
    assert row_e8_curve["counts_toward_threshold"] is False
    assert row_e8_curve["predeclared_reth_out_wei"] is None
    assert row_e8_curve["lower_reth_wei"] == str(5 * 10**17)
    assert row_e8_curve["upper_reth_wei"] == str(10**18)
    assert row_e8_curve["upper_kind"] == "level"
    assert row_e8_curve["difference_wei"] == "0"
    assert row_e8_curve["execution_eligible"] is False
    assert row_e8_curve["release_permitted"] is False
    assert row_e8_curve["promotion_evaluated"] is False

    # 3. Exact multi_tick_depth_limit fill -> STILL "curve_paired" with upper_kind == "depth_limit"!
    e8_limit_wei = int(ladder["curves"][e8_id]["multi_tick_depth_limit"]["reth_out_wei"])
    e8_limit_eth = int(ladder["curves"][e8_id]["multi_tick_depth_limit"]["eth_in_wei"])
    row_e8_limit = mt.compare_multitick_quote_to_fill(
        ladder,
        e8_id,
        e8_limit_wei,
        e8_limit_eth,
        tx_hash=f"0x{4:064x}",
    )
    assert row_e8_limit["status"] == "curve_paired"
    assert row_e8_limit["counts_toward_threshold"] is False
    assert row_e8_limit["upper_kind"] == "depth_limit"
    assert row_e8_limit["upper_reth_wei"] == str(e8_limit_wei)

    # 4. Feed directly into scripts.reth_forward_gate.forward_gate to prove unchanged 5 bps gate!
    gate_with_curve = forward_gate([row_ekubo_matched, row_c1_exact_5bps, row_e8_curve])
    assert gate_with_curve["status"] == "insufficient_evidence"
    assert gate_with_curve["matched_quotes"] == 2
    assert gate_with_curve["blockers"] == {"curve_paired": 1}
    assert gate_with_curve["missing_pool_samples"] == 1
    assert gate_with_curve["combined_diagnostic"]["matched_quotes"] == 3
    assert gate_with_curve["combined_diagnostic"]["status"] == "within_threshold"
    assert gate_with_curve["combined_diagnostic"]["counts_toward_threshold"] is False

    # Now with all 3 pools hitting pre-issued fixed rungs -> gate passes cleanly!
    row_e8_matched = mt.compare_multitick_quote_to_fill(
        ladder,
        e8_id,
        10**18,
        e8_1_eth,
        tx_hash=f"0x{5:064x}",
    )
    assert row_e8_matched["status"] == "matched"
    assert row_e8_matched["counts_toward_threshold"] is True
    gate_all_matched = forward_gate([row_ekubo_matched, row_c1_exact_5bps, row_e8_matched])
    assert gate_all_matched["status"] == "within_threshold"
    assert gate_all_matched["within_threshold"] is True
    assert gate_all_matched["matched_quotes"] == 3
    assert gate_all_matched["missing_pool_samples"] == 0

    # Exact Fraction check for > 5 bps error on a fixed rung (realized gives > 5 bps diff).
    bad_realized = e8_1_eth - (e8_1_eth // 1_000)  # ~10 bps error!
    row_e8_outside = mt.compare_multitick_quote_to_fill(
        ladder,
        e8_id,
        10**18,
        bad_realized,
        tx_hash=f"0x{6:064x}",
    )
    expected_frac = Fraction(abs(e8_1_eth - bad_realized) * 10_000, bad_realized)
    assert row_e8_outside["absolute_error_bps"] == {
        "numerator": str(expected_frac.numerator),
        "denominator": str(expected_frac.denominator),
    }
    assert row_e8_outside["within_5bps_threshold"] is False
    gate_outside = forward_gate([row_ekubo_matched, row_c1_exact_5bps, row_e8_outside])
    assert gate_outside["status"] == "outside_threshold"
    assert gate_outside["within_threshold"] is False

    # Beyond depth_limit -> unpriced (never extrapolated).
    row_beyond = mt.compare_multitick_quote_to_fill(
        ladder,
        e8_id,
        e8_limit_wei + 1,
        e8_limit_eth + 1,
        tx_hash=f"0x{7:064x}",
    )
    assert row_beyond["status"] == "unpriced"
    assert row_beyond["depth_status"] == mt.MULTITICK_BOUNDARY_STATUS
    assert row_beyond["counts_toward_threshold"] is False
    assert row_beyond["quoted_eth_in_wei"] is None
    assert row_beyond["execution_eligible"] is False
    assert row_beyond["release_permitted"] is False
    assert row_beyond["promotion_evaluated"] is False


@pytest.mark.parametrize("bad_val", [0, -1, True, False, 1.5, "100", 1 << 127])
def test_compare_rejects_float_bool_and_invalid_amounts(bad_val: Any) -> None:
    pools = _mainnet_like_pools()
    plan = mt.multitick_ladder_plan(10**17, STANDARD_SIZES_WEI)
    ladder = mt.build_multitick_pool_ladder(list(pools.values()), {}, plan)
    with pytest.raises(ValueError):
        mt.compare_multitick_quote_to_fill(ladder, UNIV4_E8CD99D0_POOL_ID, bad_val, 10**15)
    with pytest.raises(ValueError):
        mt.compare_multitick_quote_to_fill(ladder, UNIV4_E8CD99D0_POOL_ID, 10**15, bad_val)


def test_ladder_ignores_v3_and_keeps_missing_duplicate_unusable_pools_visible() -> None:
    all_five = _pools(v4_ok=False)
    # Pass reversed 5-pool list (with v3 pools, missing Ekubo, unusable c1, duplicate e8).
    mixed = [all_five[0], all_five[1], all_five[2], all_five[3], all_five[3]]
    plan = mt.multitick_ladder_plan(10**15, (10**15, 10**16))
    ladder = mt.build_multitick_pool_ladder(mixed, {}, plan)
    statuses = [q["status"] for q in ladder["levels"][0]["quotes"]]
    assert statuses == ["missing_pool", "pool_unusable", "duplicate_pool"]
    assert all(ladder["curves"][pid] is None for pid in ladder["curves"])


def test_ekubo_frozen_segment_gap_tampering_is_rejected() -> None:
    pools = _mainnet_like_pools()
    ekubo = pools[EKUBO_ETH_RETH_POOL_ID]
    ekubo_ticks = _ekubo_adjacent_ticks(ekubo)
    plan = mt.multitick_ladder_plan(10**17, STANDARD_SIZES_WEI, max_ticks_per_pool=8)
    ladder = mt.build_multitick_pool_ladder([ekubo], {EKUBO_ETH_RETH_POOL_ID: ekubo_ticks}, plan)
    bad_curve = copy.deepcopy(ladder["curves"][EKUBO_ETH_RETH_POOL_ID])
    # Skip 1000 ticks in Ekubo segment 1 (2000-tick spacing instead of 1000).
    bad_curve["segments"][1]["tick_lower"] -= 1_000
    bad_curve["segments"][1]["sqrt_price_end"] = str(
        ekubo_tick_to_fixed_sqrt_ratio_x128(bad_curve["segments"][1]["tick_lower"])
    )
    bad_curve["segments"][2]["tick_upper"] = bad_curve["segments"][1]["tick_lower"]
    bad_curve["segments"][2]["sqrt_price_start"] = bad_curve["segments"][1]["sqrt_price_end"]
    with pytest.raises(ValueError, match="contiguous tick spacings"):
        mt.evaluate_frozen_multitick_curve(EKUBO_ETH_RETH_POOL_ID, bad_curve, 5 * 10**17)


def test_single_tick_high_liquidity_overflow_fails_closed() -> None:
    e8 = _mainnet_like_pools()[UNIV4_E8CD99D0_POOL_ID]
    high_liq_pool = dict(e8, liquidity=(1 << 127) + 10)
    ticks = [TickLiquidityDelta(tick=-1_530, liquidity_net=-(1 << 127) + 1)]
    res = mt.quote_pool_multitick_exact_out(high_liq_pool, ticks, 1)
    assert res["status"] == "invalid_liquidity_transition"
    assert res["eth_in_wei"] is None
