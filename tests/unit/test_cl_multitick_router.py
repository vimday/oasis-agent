"""Offline pure-integer unit tests for multi-tick CL stepping & gas-aware split routing."""

import itertools
import json
import math
from fractions import Fraction
from typing import Any

import pytest

from oasis_agent.fastpath.cl_depth_quote import (
    BPS_SCALE,
    EKUBO_MAX_TICK,
    EKUBO_MIN_TICK,
    FEE_PIPS_DENOMINATOR,
    Q64,
    Q96,
    Q128,
    Q256,
    UNISWAP_MAX_TICK,
    UNISWAP_MIN_TICK,
    WAD,
    calculate_univ4_swap_fee,
    ekubo_tick_to_fixed_sqrt_ratio_x128,
    quote_cl_exact_out_eth_for_reth,
    quote_pool_exact_out_eth_for_reth,
    uniswap_tick_to_sqrt_price_x96,
)
from oasis_agent.fastpath.cl_multitick_router import (
    DEFAULT_INCREMENTAL_LEG_GAS,
    DEFAULT_SPLIT_LADDER_PROBE_SIZES_RETH_WEI,
    ClMultiTickQuote,
    MultiVenueSplitPlan,
    TickLiquidityDelta,
    VenueSplitLeg,
    build_multivenue_split_ladder,
    optimize_multivenue_split_exact_out,
    quote_cl_multitick_exact_out,
    quote_pool_multitick_exact_out,
)
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_ETH_RETH_FEE_U64,
    EKUBO_ETH_RETH_VENUE,
    UINT128_MAX,
)

# Exact Ethereum Mainnet block 26,694,373 (pricing block 26,694,372) live 5-venue snapshot.
BLOCK_26694373_EXCHANGE_RATE_WAD = 1_178_355_175_113_986_108
BLOCK_26694373_EKUBO_SQRT_RAW = 38_151_038_918_317_983_575_705_441_693
BLOCK_26694373_EKUBO_FIXED_X128 = 315_147_490_929_457_355_681_905_441_370_911_277_056


def _block_26694373_pools() -> list[dict[str, Any]]:
    """Return the exact 5-venue pool snapshots decoded at Ethereum Mainnet block 26,694,373."""
    return [
        {
            "venue": "univ3_100",
            "orientation": "reth_weth",
            "tick_spacing": 1,
            "fee_pips": 100,
            "tick": 1556,
            "sqrt_price_x96": 85_637_899_232_427_994_812_340_728_318,
            "liquidity": 32_424_063_113_306_559_001_106,
            "spot_rate_wad": 1_168_349_676_985_395_075,
            "effective_cost_wad": 1_168_466_523_637_758_852,
            "usable": True,
            "status": "ok",
        },
        {
            "venue": "univ3_500",
            "orientation": "reth_weth",
            "tick_spacing": 10,
            "fee_pips": 500,
            "tick": 1530,
            "sqrt_price_x96": 85_529_003_553_096_462_658_773_784_012,
            "liquidity": 37_547_080_933_288_728_225,
            "spot_rate_wad": 1_165_380_259_419_191_523,
            "effective_cost_wad": 1_165_963_241_039_711_380,
            "usable": True,
            "status": "ok",
        },
        {
            "venue": "univ4_eth_reth_c1acf514",
            "orientation": "eth_reth",
            "tick_spacing": 205,
            "fee_pips": 20_500,
            "tick": -1321,
            "sqrt_price_x96": 74_167_827_843_546_299_488_755_410_891,
            "liquidity": 3_644_117_579_514_972_831_030,
            "spot_rate_wad": 1_141_111_408_896_162_682,
            "effective_cost_wad": 1_164_993_781_415_173_745,
            "usable": True,
            "status": "ok",
        },
        {
            "venue": "univ4_eth_reth_e8cd99d0",
            "orientation": "eth_reth",
            "tick_spacing": 10,
            "fee_pips": 500,
            "tick": -1521,
            "sqrt_price_x96": 73_426_683_810_339_818_845_197_973_707,
            "liquidity": 31_192_864_407_995_508_831,
            "spot_rate_wad": 1_164_263_650_373_372_501,
            "effective_cost_wad": 1_164_846_073_410_077_541,
            "usable": True,
            "status": "ok",
        },
        {
            "venue": EKUBO_ETH_RETH_VENUE,
            "orientation": "eth_reth",
            "tick_spacing": 1_000,
            "fee_u64": EKUBO_ETH_RETH_FEE_U64,
            "tick": -153_471,
            "sqrt_ratio_raw": BLOCK_26694373_EKUBO_SQRT_RAW,
            "fixed_sqrt_ratio_x128": BLOCK_26694373_EKUBO_FIXED_X128,
            "liquidity": 3_366_815_367_523_331_029_232,
            "spot_rate_wad": 1_165_872_832_499_545_939,
            "effective_cost_wad": 1_166_456_060_529_810_845,
            "usable": True,
            "status": "ok",
        },
    ]


def _assert_no_floats(obj: object) -> None:
    if isinstance(obj, float):
        raise AssertionError(f"float leaked into JSON structure: {obj!r}")
    if isinstance(obj, dict):
        for val in obj.values():
            _assert_no_floats(val)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _assert_no_floats(item)


def test_multitick_matches_single_tick_bit_for_bit_across_all_five_mainnet_venues() -> None:
    """0-wei exact parity with quote_cl_exact_out_eth_for_reth whenever 0 ticks are crossed."""
    pools = _block_26694373_pools()
    for pool in pools:
        probe_small = quote_pool_exact_out_eth_for_reth(
            pool, 10**15, exchange_rate_wad=BLOCK_26694373_EXCHANGE_RATE_WAD
        )
        assert probe_small is not None
        cap = probe_small.max_in_tick_reth_wei
        assert cap > 10**15

        test_sizes = (1, 10**12, 10**15, cap // 2, cap)
        # Build a valid initialized tick delta right on active_tick_bound to confirm
        # supplying tick_deltas NEVER perturbs in-tick bit-for-bit parity either.
        bound = probe_small.active_tick_bound
        deltas = (TickLiquidityDelta(bound, 0),)

        for size in test_sizes:
            single = quote_pool_exact_out_eth_for_reth(
                pool, size, exchange_rate_wad=BLOCK_26694373_EXCHANGE_RATE_WAD
            )
            assert single is not None and single.executable_in_active_tick is True
            for supply_deltas in ((), deltas):
                multi = quote_pool_multitick_exact_out(
                    pool,
                    size,
                    tick_deltas=supply_deltas,
                    exchange_rate_wad=BLOCK_26694373_EXCHANGE_RATE_WAD,
                )
                assert isinstance(multi, ClMultiTickQuote)
                assert multi.fully_filled is True
                assert multi.ticks_crossed == 0
                assert multi.remaining_unfilled_reth_wei == 0
                assert multi.filled_reth_wei == size
                assert multi.eth_in_no_fee_wei == single.eth_in_no_fee_wei
                assert multi.eth_in_wei == single.eth_in_wei
                assert multi.effective_cost_wad == single.effective_cost_wad
                assert multi.marginal_effective_cost_wad == single.marginal_effective_cost_wad
                assert multi.price_impact_bps == single.price_impact_bps
                assert multi.spread_bps == single.spread_bps
                assert multi.final_sqrt_price == single.sqrt_price_next
                assert multi.execution_eligible is False
                assert multi.release_permitted is False

        # +1 wei past active tick without tick_deltas fails closed cleanly.
        over = quote_pool_multitick_exact_out(
            pool, cap + 1, tick_deltas=(), exchange_rate_wad=BLOCK_26694373_EXCHANGE_RATE_WAD
        )
        assert over is not None
        assert over.fully_filled is False
        assert over.filled_reth_wei == cap
        assert over.remaining_unfilled_reth_wei == 1
        assert over.ticks_crossed == 0
        assert over.effective_cost_wad is None
        assert over.price_impact_bps is None
        assert over.spread_bps is None


def test_multitick_eth_reth_downward_crossing_exact_math_and_zero_liq_gap() -> None:
    """eth_reth buying rETH moves sqrtP DOWN; crossing subtracts liquidity_net (L - delta)."""
    ekubo = next(p for p in _block_26694373_pools() if p["venue"] == EKUBO_ETH_RETH_VENUE)
    l0 = ekubo["liquidity"]
    sqrt0 = ekubo["fixed_sqrt_ratio_x128"]
    fee_u64 = ekubo["fee_u64"]

    # Tick book (strictly ascending):
    #   -156_000: liquidity_net = +2*l0 (closes L below -156_000 -> L=0)
    #   -155_000: liquidity_net = -l0   (entering deeper LP going down: L -> L - (-l0) = 2*l0)
    #   -154_000: liquidity_net = +(l0 // 2) (leaving half LP going down: L -> l0 // 2)
    l_seg1 = l0 - (l0 // 2)
    l_seg2 = l_seg1 + l0
    deltas = (
        TickLiquidityDelta(-156_000, l_seg2),
        TickLiquidityDelta(-155_000, -l0),
        TickLiquidityDelta(-154_000, l0 // 2),
    )

    sqrt_154 = ekubo_tick_to_fixed_sqrt_ratio_x128(-154_000)
    sqrt_155 = ekubo_tick_to_fixed_sqrt_ratio_x128(-155_000)
    sqrt_156 = ekubo_tick_to_fixed_sqrt_ratio_x128(-156_000)

    cap0 = (l0 * (sqrt0 - sqrt_154)) // Q128
    cap1 = (l_seg1 * (sqrt_154 - sqrt_155)) // Q128
    cap2 = (l_seg2 * (sqrt_155 - sqrt_156)) // Q128

    # Target order spans Segment 0 (full) + Segment 1 (full) + half of Segment 2 (2 ticks crossed).
    partial2 = cap2 // 2
    target_out = cap0 + cap1 + partial2

    quote = quote_pool_multitick_exact_out(
        ekubo,
        target_out,
        tick_deltas=deltas,
        exchange_rate_wad=BLOCK_26694373_EXCHANGE_RATE_WAD,
    )
    assert quote is not None
    assert quote.fully_filled is True
    assert quote.ticks_crossed == 2
    assert quote.remaining_unfilled_reth_wei == 0
    assert -156_000 <= quote.final_tick < -155_000
    assert sqrt_156 < quote.final_sqrt_price < sqrt_155

    # Exact Fraction reference verification step by step.
    step0_nf = math.ceil(Fraction(l0 * Q128 * (sqrt0 - sqrt_154), sqrt0 * sqrt_154))
    step0_in = math.ceil(Fraction(step0_nf * Q64, Q64 - fee_u64))
    step1_nf = math.ceil(Fraction(l_seg1 * Q128 * (sqrt_154 - sqrt_155), sqrt_154 * sqrt_155))
    step1_in = math.ceil(Fraction(step1_nf * Q64, Q64 - fee_u64))
    ds2 = math.ceil(Fraction(partial2 * Q128, l_seg2))
    sqrt_end = sqrt_155 - ds2
    step2_nf = math.ceil(Fraction(partial2 * Q256, sqrt_155 * sqrt_end))
    step2_in = math.ceil(Fraction(step2_nf * Q64, Q64 - fee_u64))

    assert quote.eth_in_no_fee_wei == step0_nf + step1_nf + step2_nf
    assert quote.eth_in_wei == step0_in + step1_in + step2_in
    assert quote.final_sqrt_price == sqrt_end
    assert quote.effective_cost_wad == math.ceil(Fraction(quote.eth_in_wei * WAD, target_out))
    assert quote.price_impact_bps is not None and quote.price_impact_bps > 0

    # Zero-liquidity gap test: all LP leaves at -154_000 (L -> 0), new LP starts at -155_000.
    gap_deltas = (
        TickLiquidityDelta(-156_000, l0),
        TickLiquidityDelta(-155_000, -l0),
        TickLiquidityDelta(-154_000, l0),
    )
    q_gap = quote_pool_multitick_exact_out(ekubo, cap0 + 10**17, tick_deltas=gap_deltas)
    assert q_gap is not None
    assert q_gap.fully_filled is True
    assert q_gap.ticks_crossed == 2
    # Cost across empty gap [-155_000, -154_000] is 0 wei, so total equals seg0 + 0.1 rETH in seg2.
    ds_gap = math.ceil(Fraction(10**17 * Q128, l0))
    sqrt_gap_end = sqrt_155 - ds_gap
    step_gap_nf = math.ceil(Fraction(10**17 * Q256, sqrt_155 * sqrt_gap_end))
    step_gap_in = math.ceil(Fraction(step_gap_nf * Q64, Q64 - fee_u64))
    assert q_gap.eth_in_no_fee_wei == step0_nf + step_gap_nf
    assert q_gap.eth_in_wei == step0_in + step_gap_in

    # Exhausting past -156_000 (where L drops to 0) fails closed with exact unfilled remainder.
    q_exhaust = quote_pool_multitick_exact_out(
        ekubo, cap0 + cap1 + cap2 + 5 * 10**17, tick_deltas=deltas
    )
    assert q_exhaust is not None
    assert q_exhaust.fully_filled is False
    assert q_exhaust.filled_reth_wei == cap0 + cap1 + cap2
    assert q_exhaust.remaining_unfilled_reth_wei == 5 * 10**17
    assert q_exhaust.ticks_crossed == 3
    assert q_exhaust.effective_cost_wad is None

    # max_tick_steps = 1 stops cleanly after crossing only -154_000 (filling seg0 + seg1).
    q_capped = quote_pool_multitick_exact_out(
        ekubo, target_out, tick_deltas=deltas, max_tick_steps=1
    )
    assert q_capped is not None
    assert q_capped.fully_filled is False
    assert q_capped.ticks_crossed == 1
    assert q_capped.filled_reth_wei == cap0 + cap1
    assert q_capped.remaining_unfilled_reth_wei == partial2


def test_multitick_reth_weth_upward_crossing_exact_math_and_monotonicity() -> None:
    """reth_weth buying rETH moves sqrtP UP; crossing adds liquidity_net (L + delta)."""
    v3 = next(p for p in _block_26694373_pools() if p["venue"] == "univ3_100")
    l0 = v3["liquidity"]
    sqrt0 = v3["sqrt_price_x96"]
    fee_pips = v3["fee_pips"]

    # Upward ticks: 1557 adds +l0/2, 1558 subtracts -l0/2 (back to l0), 1559 closes all (-l0).
    l_seg1 = l0 + (l0 // 2)
    l_seg2 = l_seg1 - (l0 // 2)
    deltas = (
        TickLiquidityDelta(1557, l0 // 2),
        TickLiquidityDelta(1558, -(l0 // 2)),
        TickLiquidityDelta(1559, -l_seg2),
    )

    sqrt_1557 = uniswap_tick_to_sqrt_price_x96(1557)
    sqrt_1558 = uniswap_tick_to_sqrt_price_x96(1558)
    sqrt_1559 = uniswap_tick_to_sqrt_price_x96(1559)

    cap0 = (l0 * Q96 * (sqrt_1557 - sqrt0)) // (sqrt0 * sqrt_1557)
    cap1 = (l_seg1 * Q96 * (sqrt_1558 - sqrt_1557)) // (sqrt_1557 * sqrt_1558)
    cap2 = (l_seg2 * Q96 * (sqrt_1559 - sqrt_1558)) // (sqrt_1558 * sqrt_1559)

    partial2 = cap2 // 3
    target_out = cap0 + cap1 + partial2

    quote = quote_pool_multitick_exact_out(
        v3, target_out, tick_deltas=deltas, exchange_rate_wad=BLOCK_26694373_EXCHANGE_RATE_WAD
    )
    assert quote is not None
    assert quote.fully_filled is True
    assert quote.ticks_crossed == 2
    assert quote.final_tick == 1558
    assert sqrt_1558 < quote.final_sqrt_price < sqrt_1559

    # Independent Fraction reference check.
    step0_nf = math.ceil(Fraction(l0 * (sqrt_1557 - sqrt0), Q96))
    step0_in = math.ceil(Fraction(step0_nf * FEE_PIPS_DENOMINATOR, FEE_PIPS_DENOMINATOR - fee_pips))
    step1_nf = math.ceil(Fraction(l_seg1 * (sqrt_1558 - sqrt_1557), Q96))
    step1_in = math.ceil(Fraction(step1_nf * FEE_PIPS_DENOMINATOR, FEE_PIPS_DENOMINATOR - fee_pips))
    denom2 = l_seg2 * Q96 - partial2 * sqrt_1558
    sqrt_end = math.ceil(Fraction(l_seg2 * Q96 * sqrt_1558, denom2))
    step2_nf = math.ceil(Fraction(l_seg2 * (sqrt_end - sqrt_1558), Q96))
    step2_in = math.ceil(Fraction(step2_nf * FEE_PIPS_DENOMINATOR, FEE_PIPS_DENOMINATOR - fee_pips))

    assert quote.eth_in_no_fee_wei == step0_nf + step1_nf + step2_nf
    assert quote.eth_in_wei == step0_in + step1_in + step2_in
    assert quote.final_sqrt_price == sqrt_end

    # Strict monotonicity across tick boundaries (cap0 - 1 < cap0 < cap0 + 1 < cap0 + cap1 + 1).
    boundary_sizes = (cap0 - 1, cap0, cap0 + 1, cap0 + cap1, cap0 + cap1 + 1, target_out)
    eth_ins: list[int] = []
    for sz in boundary_sizes:
        q = quote_pool_multitick_exact_out(v3, sz, tick_deltas=deltas)
        assert q is not None and q.fully_filled is True
        eth_ins.append(q.eth_in_wei)
    for earlier, later in itertools.pairwise(eth_ins):
        assert later > earlier


def test_multitick_fail_closed_validation_on_hostile_tick_deltas_and_types() -> None:
    pools = {p["venue"]: p for p in _block_26694373_pools()}
    ekubo = pools[EKUBO_ETH_RETH_VENUE]
    v3 = pools["univ3_100"]
    v4 = pools["univ4_eth_reth_e8cd99d0"]

    # 1. Negative liquidity after crossing downward (eth_reth: L - liquidity_net < 0).
    with pytest.raises(ValueError, match="invalid liquidity"):
        quote_pool_multitick_exact_out(
            ekubo,
            2 * 10**18,
            tick_deltas=(TickLiquidityDelta(-154_000, ekubo["liquidity"] + 1),),
        )

    # 2. Negative liquidity after crossing upward (reth_weth: L + liquidity_net < 0).
    with pytest.raises(ValueError, match="invalid liquidity"):
        quote_pool_multitick_exact_out(
            v3,
            3 * 10**18,
            tick_deltas=(TickLiquidityDelta(1557, -(v3["liquidity"] + 1)),),
        )

    # 3. Overflowing uint128 liquidity after crossing.
    with pytest.raises(ValueError, match="invalid liquidity"):
        quote_pool_multitick_exact_out(
            v3,
            3 * 10**18,
            tick_deltas=(TickLiquidityDelta(1557, UINT128_MAX),),
        )

    # 4. Unsorted ticks rejected.
    with pytest.raises(ValueError, match="strictly ascending"):
        quote_pool_multitick_exact_out(
            ekubo,
            10**17,
            tick_deltas=(TickLiquidityDelta(-154_000, 0), TickLiquidityDelta(-155_000, 0)),
        )

    # 5. Duplicate ticks rejected.
    with pytest.raises(ValueError, match="duplicate tick"):
        quote_pool_multitick_exact_out(
            v3,
            10**17,
            tick_deltas=(TickLiquidityDelta(1557, 0), TickLiquidityDelta(1557, 0)),
        )

    # 6. Tick-spacing violation rejected (v4 e8cd99d0 has tick_spacing = 10).
    with pytest.raises(ValueError, match="tick_spacing"):
        quote_pool_multitick_exact_out(
            v4,
            10**16,
            tick_deltas=(TickLiquidityDelta(-1525, 0),),
        )

    # 7. Protocol tick-bounds violation rejected (Uniswap tick outside [-887272, 887272]).
    with pytest.raises(ValueError, match="protocol bounds"):
        quote_pool_multitick_exact_out(
            v3,
            10**16,
            tick_deltas=(TickLiquidityDelta(UNISWAP_MAX_TICK + 1, 0),),
        )
    with pytest.raises(ValueError, match="tick"):
        TickLiquidityDelta(EKUBO_MAX_TICK + 1, 0)
    with pytest.raises(ValueError, match="tick"):
        TickLiquidityDelta(EKUBO_MIN_TICK - 1, 0)
    with pytest.raises(ValueError, match="protocol bounds"):
        quote_pool_multitick_exact_out(
            v3,
            10**16,
            tick_deltas=(TickLiquidityDelta(UNISWAP_MIN_TICK - 1, 0),),
        )

    # 8. Strict integer & shadow-only guards.
    with pytest.raises(TypeError, match="strict int"):
        TickLiquidityDelta(1.0, 0)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="strict int"):
        TickLiquidityDelta(0, True)
    with pytest.raises(ValueError, match="shadow-only"):
        ClMultiTickQuote(
            venue="univ3_100",
            orientation="reth_weth",
            protocol="univ3",
            reth_out_wei=10**16,
            filled_reth_wei=10**16,
            eth_in_no_fee_wei=10**16,
            eth_in_wei=10**16,
            effective_cost_wad=WAD,
            marginal_effective_cost_wad=WAD,
            price_impact_bps=0,
            spread_bps=0,
            ticks_crossed=0,
            remaining_unfilled_reth_wei=0,
            fully_filled=True,
            final_tick=1556,
            final_sqrt_price=Q96,
            execution_eligible=True,
        )


def test_split_router_mainnet_block_26694373_rescues_20_reth_and_2_reth_without_bitmap() -> None:
    """Single-tick-bounded pools (tick_deltas=None) rescue 20 rETH (5 pools) & 2 rETH (4 pools)."""
    pools_5 = _block_26694373_pools()
    base_fee_low = 100_000_000  # 0.1 Gwei -> extra leg gas = 55_000 * 0.1 Gwei = 5.5e12 wei

    # 1. All 5 mainnet pools at 20.0 rETH:
    #    c1acf514 caps at ~19.5423 rETH (< 20 rETH), so NO single venue can fill 20 rETH!
    #    Split router rescues 20.0 rETH inside active ticks combining c1acf514 + ekubo + univ3_100!
    plan_20 = optimize_multivenue_split_exact_out(
        pools_5,
        20 * 10**18,
        BLOCK_26694373_EXCHANGE_RATE_WAD,
        base_fee_wei=base_fee_low,
    )
    assert isinstance(plan_20, MultiVenueSplitPlan)
    assert plan_20.feasible is True
    assert plan_20.is_split is True
    assert plan_20.best_single_venue is None
    assert plan_20.best_single_all_in_cost_wei is None
    assert plan_20.savings_vs_best_single_wei == 0
    assert "split_rescued_unfillable_single_venue" in plan_20.reasons
    assert len(plan_20.legs) in (2, 3)
    assert sum(leg.reth_out_wei for leg in plan_20.legs) == 20 * 10**18
    assert plan_20.total_eth_in_wei == sum(leg.eth_in_wei for leg in plan_20.legs)
    assert plan_20.total_extra_gas_wei == (
        (len(plan_20.legs) - 1) * DEFAULT_INCREMENTAL_LEG_GAS * base_fee_low
    )
    assert plan_20.total_all_in_cost_wei == plan_20.total_eth_in_wei + plan_20.total_extra_gas_wei
    assert plan_20.legs[0].marginal_gas_wei == 0
    assert all(
        leg.marginal_gas_wei == DEFAULT_INCREMENTAL_LEG_GAS * base_fee_low
        for leg in plan_20.legs[1:]
    )
    assert plan_20.execution_eligible is False
    assert plan_20.release_permitted is False

    # 2. 4 pools without 2.05%-fee c1acf514 at 2.0 rETH:
    #    Ekubo (~0.826 rETH) + UniV3-100 (~1.500 rETH) = ~2.326 rETH rescues 2.0 rETH cleanly!
    pools_4 = [p for p in pools_5 if p["venue"] != "univ4_eth_reth_c1acf514"]
    plan_2_4pools = optimize_multivenue_split_exact_out(
        pools_4,
        2 * 10**18,
        BLOCK_26694373_EXCHANGE_RATE_WAD,
        base_fee_wei=base_fee_low,
    )
    assert plan_2_4pools.feasible is True
    assert plan_2_4pools.is_split is True
    assert plan_2_4pools.best_single_venue is None
    assert "split_rescued_unfillable_single_venue" in plan_2_4pools.reasons
    leg_venues = {leg.venue for leg in plan_2_4pools.legs}
    assert {EKUBO_ETH_RETH_VENUE, "univ3_100"}.issubset(leg_venues)
    assert sum(leg.reth_out_wei for leg in plan_2_4pools.legs) == 2 * 10**18

    # 3. 5-size split ladder on live block 26,694,373 pools at 0.1 Gwei:
    ladder = build_multivenue_split_ladder(
        pools_5,
        BLOCK_26694373_EXCHANGE_RATE_WAD,
        base_fee_low,
        probe_sizes_reth_wei=DEFAULT_SPLIT_LADDER_PROBE_SIZES_RETH_WEI,
    )
    assert len(ladder) == 5
    by_size = {plan.total_reth_out_wei: plan for plan in ladder}
    assert by_size[10**17].feasible is True
    assert by_size[20 * 10**18].feasible is True
    assert by_size[20 * 10**18].is_split is True
    assert by_size[20 * 10**18].best_single_venue is None
    # At 5.0 rETH on block 26,694,373, c1acf514 has 15 bps price impact (~1.1667), while
    # ekubo starts at 1.16646 (cap 0.826 rETH), so splitting saves ETH even after 0.1 Gwei gas!
    assert by_size[5 * 10**18].feasible is True
    assert by_size[5 * 10**18].is_split is True
    assert by_size[5 * 10**18].savings_vs_best_single_wei > 0

    # Permutation invariance: reversed pool list yields bit-for-bit identical plan!
    plan_20_rev = optimize_multivenue_split_exact_out(
        list(reversed(pools_5)),
        20 * 10**18,
        BLOCK_26694373_EXCHANGE_RATE_WAD,
        base_fee_wei=base_fee_low,
    )
    assert plan_20_rev == plan_20

    # JSON serialization is 100% float-free.
    serialized = [plan.to_dict() for plan in ladder]
    _assert_no_floats(serialized)
    round_trip = json.loads(json.dumps(serialized))
    _assert_no_floats(round_trip)


def test_split_router_hard_economic_invariant_and_gas_threshold_cutoff() -> None:
    """Split is ONLY chosen when all-in cost strictly beats best single venue after leg gas."""
    # Two identical deep pools at identical starting price: mathematically, splitting 50/50 cuts
    # price impact in half (strict convexity!), saving substantial ETH at low gas, but losing
    # to a single venue when base_fee_wei makes incremental_leg_gas exceed swap savings!
    base_sqrt = uniswap_tick_to_sqrt_price_x96(-1521) + 10**24
    pool_a = {
        "venue": "univ4_eth_reth_pool_a",
        "orientation": "eth_reth",
        "tick_spacing": 200,
        "fee_pips": 500,
        "tick": -1521,
        "sqrt_price_x96": base_sqrt,
        "liquidity": 2 * 10**21,
        "usable": True,
    }
    pool_b = {
        "venue": "univ4_eth_reth_pool_b",
        "orientation": "eth_reth",
        "tick_spacing": 200,
        "fee_pips": 500,
        "tick": -1521,
        "sqrt_price_x96": base_sqrt,
        "liquidity": 2 * 10**21,
        "usable": True,
    }
    pool_c = {
        "venue": "univ4_eth_reth_pool_c",
        "orientation": "eth_reth",
        "tick_spacing": 200,
        "fee_pips": 500,
        "tick": -1521,
        "sqrt_price_x96": base_sqrt,
        "liquidity": 2 * 10**21,
        "usable": True,
    }
    size = 2 * 10**18
    rate = 1_178 * 10**15

    # 1. At 0 baseFee: 2-venue split finds exact convex optimum (<= exact 50/50 integer cost,
    #    within 1e-8 relative wei of 1.0 rETH on the flat 1-wei quantization plateau).
    plan_2_zero = optimize_multivenue_split_exact_out(
        [pool_a, pool_b], size, rate, base_fee_wei=0, max_legs=2
    )
    assert plan_2_zero.feasible is True
    assert plan_2_zero.is_split is True
    assert len(plan_2_zero.legs) == 2
    assert abs(plan_2_zero.legs[0].reth_out_wei - 10**18) <= 10**10
    q_half_a = quote_pool_exact_out_eth_for_reth(pool_a, 10**18)
    q_half_b = quote_pool_exact_out_eth_for_reth(pool_b, 10**18)
    assert q_half_a is not None and q_half_b is not None
    assert q_half_a.eth_in_wei is not None and q_half_b.eth_in_wei is not None
    assert plan_2_zero.total_eth_in_wei is not None
    assert plan_2_zero.total_eth_in_wei <= q_half_a.eth_in_wei + q_half_b.eth_in_wei
    assert plan_2_zero.savings_vs_best_single_wei > 0
    assert plan_2_zero.best_single_all_in_cost_wei is not None
    assert plan_2_zero.total_all_in_cost_wei is not None
    raw_swap_savings = plan_2_zero.best_single_all_in_cost_wei - plan_2_zero.total_all_in_cost_wei
    assert raw_swap_savings == plan_2_zero.savings_vs_best_single_wei

    # Verify our ternary optimizer beats or equals a dense 100-point grid scan.
    for pct in range(1, 100):
        x = (size * pct) // 100
        qa = quote_pool_exact_out_eth_for_reth(pool_a, x)
        qb = quote_pool_exact_out_eth_for_reth(pool_b, size - x)
        assert qa is not None and qb is not None
        assert qa.eth_in_wei is not None and qb.eth_in_wei is not None
        assert plan_2_zero.total_eth_in_wei is not None
        assert plan_2_zero.total_eth_in_wei <= qa.eth_in_wei + qb.eth_in_wei

    # 2. Exact break-even gas cutoff test:
    #    - One wei below break-even -> split STILL wins with strictly positive net savings!
    #    - At or above break-even -> optimizer MUST choose 1-venue single plan (is_split=False)!
    leg_gas = DEFAULT_INCREMENTAL_LEG_GAS
    just_profitable_bf = (raw_swap_savings - 1) // leg_gas
    unprofitable_bf = (raw_swap_savings + leg_gas - 1) // leg_gas
    assert just_profitable_bf * leg_gas < raw_swap_savings
    assert unprofitable_bf * leg_gas >= raw_swap_savings

    plan_below = optimize_multivenue_split_exact_out(
        [pool_a, pool_b],
        size,
        rate,
        base_fee_wei=just_profitable_bf,
        incremental_leg_gas=leg_gas,
        max_legs=2,
    )
    assert plan_below.is_split is True
    assert plan_below.savings_vs_best_single_wei == (
        raw_swap_savings - just_profitable_bf * leg_gas
    )
    assert plan_below.savings_vs_best_single_wei > 0

    plan_above = optimize_multivenue_split_exact_out(
        [pool_a, pool_b],
        size,
        rate,
        base_fee_wei=unprofitable_bf,
        incremental_leg_gas=leg_gas,
        max_legs=2,
    )
    assert plan_above.feasible is True
    assert plan_above.is_split is False
    assert len(plan_above.legs) == 1
    assert plan_above.total_extra_gas_wei == 0
    assert plan_above.savings_vs_best_single_wei == 0
    assert plan_above.reasons == ("single_venue_optimal",)

    # 3. 3-leg split across 3 identical venues at low gas strictly beats 2-leg AND 1-leg!
    plan_3 = optimize_multivenue_split_exact_out(
        [pool_a, pool_b, pool_c],
        size,
        rate,
        base_fee_wei=100_000_000,  # 0.1 Gwei
        max_legs=3,
    )
    plan_2_same_gas = optimize_multivenue_split_exact_out(
        [pool_a, pool_b, pool_c],
        size,
        rate,
        base_fee_wei=100_000_000,
        max_legs=2,
    )
    assert plan_3.feasible is True
    assert plan_3.is_split is True
    assert len(plan_3.legs) == 3
    assert plan_3.total_extra_gas_wei == 2 * DEFAULT_INCREMENTAL_LEG_GAS * 100_000_000
    assert plan_3.total_all_in_cost_wei is not None
    assert plan_2_same_gas.total_all_in_cost_wei is not None
    assert plan_3.total_all_in_cost_wei < plan_2_same_gas.total_all_in_cost_wei
    # Symmetric 3-way split places ~1/3 on each venue (within 1% after coordinate refinement).
    target_third = size // 3
    for leg in plan_3.legs:
        assert abs(leg.reth_out_wei - target_third) <= size // 1_000


def test_split_router_with_multitick_deltas_unlocks_25_reth_and_fails_closed_when_infeasible() -> (
    None
):
    """Supplying tick_deltas_by_venue unlocks multi-tick legs for orders exceeding active ticks."""
    pools_5 = _block_26694373_pools()
    ekubo = next(p for p in pools_5 if p["venue"] == EKUBO_ETH_RETH_VENUE)
    v3_100 = next(p for p in pools_5 if p["venue"] == "univ3_100")

    # Without tick_deltas, 25 rETH exceeds combined single-tick cap (~21.9 rETH) -> infeasible!
    plan_no_deltas = optimize_multivenue_split_exact_out(
        pools_5,
        25 * 10**18,
        BLOCK_26694373_EXCHANGE_RATE_WAD,
        base_fee_wei=100_000_000,
    )
    assert plan_no_deltas.feasible is False
    assert plan_no_deltas.is_split is False
    assert plan_no_deltas.legs == ()
    assert plan_no_deltas.total_eth_in_wei is None
    assert plan_no_deltas.total_all_in_cost_wei is None
    assert plan_no_deltas.effective_cost_wad is None
    assert plan_no_deltas.reasons == ("insufficient_multivenue_capacity",)

    # Supplying initialized adjacent ticks on Ekubo & UniV3-100 unlocks 25 rETH cleanly!
    tick_deltas_by_venue = {
        EKUBO_ETH_RETH_VENUE: (
            TickLiquidityDelta(-156_000, ekubo["liquidity"]),
            TickLiquidityDelta(-155_000, 0),
            TickLiquidityDelta(-154_000, 0),
        ),
        "univ3_100": (
            TickLiquidityDelta(1557, 0),
            TickLiquidityDelta(1558, 0),
            TickLiquidityDelta(1559, -v3_100["liquidity"]),
        ),
    }
    plan_with_deltas = optimize_multivenue_split_exact_out(
        pools_5,
        25 * 10**18,
        BLOCK_26694373_EXCHANGE_RATE_WAD,
        base_fee_wei=100_000_000,
        tick_deltas_by_venue=tick_deltas_by_venue,
    )
    assert plan_with_deltas.feasible is True
    assert plan_with_deltas.is_split is True
    assert sum(leg.reth_out_wei for leg in plan_with_deltas.legs) == 25 * 10**18
    assert any(leg.ticks_crossed > 0 for leg in plan_with_deltas.legs)
    assert plan_with_deltas.total_eth_in_wei is not None
    assert plan_with_deltas.total_all_in_cost_wei == (
        plan_with_deltas.total_eth_in_wei + plan_with_deltas.total_extra_gas_wei
    )

    # Empty / unusable pools fail closed with no_liquid_dex_pool.
    unusable = [p | {"usable": False} for p in pools_5]
    plan_empty = optimize_multivenue_split_exact_out(
        unusable, 10**18, BLOCK_26694373_EXCHANGE_RATE_WAD, base_fee_wei=100_000_000
    )
    assert plan_empty.feasible is False
    assert plan_empty.reasons == ("no_liquid_dex_pool",)

    # Strict input validation & dataclass invariants.
    with pytest.raises(TypeError, match="strict int"):
        optimize_multivenue_split_exact_out(
            pools_5,
            1.5,  # type: ignore[arg-type]
            BLOCK_26694373_EXCHANGE_RATE_WAD,
            base_fee_wei=0,
        )
    with pytest.raises(ValueError, match="non-empty"):
        build_multivenue_split_ladder(
            pools_5, BLOCK_26694373_EXCHANGE_RATE_WAD, 0, probe_sizes_reth_wei=()
        )
    with pytest.raises(ValueError, match="duplicate usable venue"):
        optimize_multivenue_split_exact_out(
            [pools_5[0], pools_5[0]], 10**17, BLOCK_26694373_EXCHANGE_RATE_WAD, base_fee_wei=0
        )
    with pytest.raises(ValueError, match="shadow-only"):
        MultiVenueSplitPlan(
            total_reth_out_wei=10**17,
            total_eth_in_wei=None,
            total_extra_gas_wei=0,
            total_all_in_cost_wei=None,
            effective_cost_wad=None,
            spread_bps=None,
            legs=(),
            best_single_venue=None,
            best_single_all_in_cost_wei=None,
            savings_vs_best_single_wei=0,
            is_split=False,
            feasible=False,
            reasons=("no_liquid_dex_pool",),
            execution_eligible=True,
        )
    with pytest.raises(ValueError, match="strictly positive savings"):
        MultiVenueSplitPlan(
            total_reth_out_wei=2 * 10**17,
            total_eth_in_wei=2 * 10**17,
            total_extra_gas_wei=0,
            total_all_in_cost_wei=2 * 10**17,
            effective_cost_wad=WAD,
            spread_bps=0,
            legs=(
                VenueSplitLeg("a", "univ4", 10**17, 10**17, WAD, 0, 0),
                VenueSplitLeg("b", "univ3", 10**17, 10**17, WAD, 0, 0),
            ),
            best_single_venue="a",
            best_single_all_in_cost_wei=2 * 10**17,
            savings_vs_best_single_wei=0,
            is_split=True,
            feasible=True,
            reasons=("bad",),
        )
    # Verify quote_cl_multitick_exact_out direct API and BPS_SCALE sanity.
    q_direct = quote_cl_multitick_exact_out(
        venue="univ3_100",
        orientation="reth_weth",
        reth_out_wei=10**16,
        tick=v3_100["tick"],
        tick_spacing=1,
        liquidity=v3_100["liquidity"],
        sqrt_price=v3_100["sqrt_price_x96"],
        fee_num=100,
        fee_denom=FEE_PIPS_DENOMINATOR,
    )
    q_single_direct = quote_cl_exact_out_eth_for_reth(
        venue="univ3_100",
        orientation="reth_weth",
        reth_out_wei=10**16,
        tick=v3_100["tick"],
        tick_spacing=1,
        liquidity=v3_100["liquidity"],
        sqrt_price=v3_100["sqrt_price_x96"],
        fee_num=100,
        fee_denom=FEE_PIPS_DENOMINATOR,
    )
    assert q_direct.eth_in_wei == q_single_direct.eth_in_wei
    assert BPS_SCALE == 10_000


def _block_26701700_pools(*, with_protocol_fee: bool = True) -> list[dict[str, Any]]:
    """Return exact Ethereum Mainnet block 26,701,700 5-venue state (Wave 14/15 probe.json)."""
    c1_proto = 4_097_000 if with_protocol_fee else 0
    e8_proto = 512_125 if with_protocol_fee else 0
    return [
        {
            "venue": "univ3_100",
            "orientation": "reth_weth",
            "tick_spacing": 1,
            "fee_pips": 100,
            "tick": 1_571,
            "sqrt_price_x96": 85_702_342_881_059_841_580_779_280_873,
            "liquidity": 207_231_076_146_990_996_711,
            "usable": True,
        },
        {
            "venue": "univ3_500",
            "orientation": "reth_weth",
            "tick_spacing": 10,
            "fee_pips": 500,
            "tick": 1_565,
            "sqrt_price_x96": 85_676_865_908_652_619_632_824_780_235,
            "liquidity": 37_547_080_933_288_728_225,
            "usable": True,
        },
        {
            "venue": "univ4_eth_reth_c1acf514",
            "orientation": "eth_reth",
            "tick_spacing": 205,
            "fee_pips": 20_500,
            "protocol_fee": c1_proto,
            "tick": -1_369,
            "sqrt_price_x96": 73_988_455_748_230_334_615_423_663_893,
            "liquidity": 3_644_117_579_514_972_831_030,
            "usable": True,
        },
        {
            "venue": "univ4_eth_reth_e8cd99d0",
            "orientation": "eth_reth",
            "tick_spacing": 10,
            "fee_pips": 500,
            "protocol_fee": e8_proto,
            "tick": -1_563,
            "sqrt_price_x96": 73_273_101_186_649_378_996_118_074_412,
            "liquidity": 12_664_809_691_715_895_223,
            "usable": True,
        },
        {
            "venue": EKUBO_ETH_RETH_VENUE,
            "orientation": "eth_reth",
            "tick_spacing": 1_000,
            "fee_u64": EKUBO_ETH_RETH_FEE_U64,
            "tick": -158_175,
            "sqrt_ratio_raw": 38_107_944_355_029_531_064_202_071_734,
            "fixed_sqrt_ratio_x128": 314_407_131_969_620_132_676_481_290_300_135_833_600,
            "liquidity": 2_998_579_885_061_731_080_014,
            "usable": True,
        },
    ]


def _block_26701700_tick_deltas() -> dict[str, tuple[TickLiquidityDelta, ...]]:
    """Exact 24 bitmap-discovered tick deltas on Ethereum Mainnet block 26,701,700."""
    return {
        "univ3_100": (
            TickLiquidityDelta(1_572, -207_230_842_049_758_324_360),
            TickLiquidityDelta(1_604, 467_414_764_884_382_081_086_822),
            TickLiquidityDelta(1_609, -467_414_764_884_382_081_086_822),
            TickLiquidityDelta(1_612, 41_018_424_576_100_028_816_951),
            TickLiquidityDelta(1_616, 43_326_871_069_278_439_063_297),
            TickLiquidityDelta(1_618, 46_140_120_558_218_580_558_699),
            TickLiquidityDelta(1_619, 897_680_878_300_143_488_732_965),
            TickLiquidityDelta(1_620, 20_818_451_687_712_353_092_153),
        ),
        "univ3_500": (
            TickLiquidityDelta(1_590, 145_184_812_197_075_760_684),
            TickLiquidityDelta(1_690, -145_184_812_197_075_760_684),
            TickLiquidityDelta(1_930, -30_746_583_760_054_322_625),
            TickLiquidityDelta(2_870, -6_787_419_675_110_510_402),
        ),
        "univ4_eth_reth_c1acf514": (TickLiquidityDelta(-1_435, 3_644_117_579_514_972_831_030),),
        "univ4_eth_reth_e8cd99d0": (
            TickLiquidityDelta(-3_570, 12_090_889_806_664_868_265),
            TickLiquidityDelta(-1_830, 410_327_087_092_509_836),
            TickLiquidityDelta(-1_660, 163_592_797_958_517_122),
        ),
        EKUBO_ETH_RETH_VENUE: (
            TickLiquidityDelta(-166_000, 0),
            TickLiquidityDelta(-165_000, 663_471_091_074_101_103_983),
            TickLiquidityDelta(-164_000, 1_231_518_171_624_183_143_352),
            TickLiquidityDelta(-163_000, 44_800_224_225_427_293_606),
            TickLiquidityDelta(-162_000, 107_122_770_778_636_906_343),
            TickLiquidityDelta(-161_000, 0),
            TickLiquidityDelta(-160_000, 0),
            TickLiquidityDelta(-159_000, 0),
        ),
    }


def test_multitick_router_univ4_protocol_fee_block_26701700_zero_wei_evm_match_and_parity() -> None:
    """Multi-tick quoter and split router honor UniV4 protocol_fee with 0-wei EVM parity."""
    rate_wad = 1_178_421_092_960_049_621
    base_fee_wei = 180_903_106
    pools_proto = _block_26701700_pools(with_protocol_fee=True)
    deltas = _block_26701700_tick_deltas()
    c1 = next(p for p in pools_proto if p["venue"] == "univ4_eth_reth_c1acf514")
    e8 = next(p for p in pools_proto if p["venue"] == "univ4_eth_reth_e8cd99d0")
    reth_out_c1 = 5_084_749_900_694_520_684

    # 1. Exact 0-wei match vs real Ethereum Mainnet EVM (tri_split_20reth.json) and single-tick!
    q_direct = quote_cl_multitick_exact_out(
        venue="univ4_eth_reth_c1acf514",
        orientation="eth_reth",
        reth_out_wei=reth_out_c1,
        tick=c1["tick"],
        tick_spacing=205,
        liquidity=c1["liquidity"],
        sqrt_price=c1["sqrt_price_x96"],
        fee_num=20_500,
        fee_denom=FEE_PIPS_DENOMINATOR,
        tick_deltas=deltas["univ4_eth_reth_c1acf514"],
        exchange_rate_wad=rate_wad,
        protocol="univ4",
        protocol_fee=4_097_000,
    )
    q_pool = quote_pool_multitick_exact_out(
        c1,
        reth_out_c1,
        tick_deltas=deltas["univ4_eth_reth_c1acf514"],
        exchange_rate_wad=rate_wad,
    )
    q_pool_str = quote_pool_multitick_exact_out(
        c1 | {"protocol_fee": "4097000"},
        reth_out_c1,
        tick_deltas=deltas["univ4_eth_reth_c1acf514"],
        exchange_rate_wad=rate_wad,
    )
    q_single = quote_pool_exact_out_eth_for_reth(c1, reth_out_c1, exchange_rate_wad=rate_wad)
    assert q_pool == q_direct
    assert q_pool_str == q_direct
    assert q_direct.fully_filled is True
    assert q_direct.ticks_crossed == 0
    assert q_direct.eth_in_wei == 5_967_336_322_398_841_549
    assert q_direct.final_sqrt_price == 73_877_906_244_081_175_287_309_362_793
    assert q_direct.final_tick == -1_399
    assert q_single is not None
    assert q_direct.eth_in_wei == q_single.eth_in_wei
    assert q_direct.final_sqrt_price == q_single.sqrt_price_next

    # 2. Multi-tick crossing on e8cd99d0 (2 ticks crossed: -1660 & -1830) with protocol_fee=512125.
    e8_folded = e8 | {"fee_pips": 625, "protocol_fee": 0}
    e8_no_proto = e8 | {"protocol_fee": 0}
    q_e8_proto = quote_pool_multitick_exact_out(
        e8, 5 * 10**17, tick_deltas=deltas["univ4_eth_reth_e8cd99d0"], exchange_rate_wad=rate_wad
    )
    q_e8_folded = quote_pool_multitick_exact_out(
        e8_folded,
        5 * 10**17,
        tick_deltas=deltas["univ4_eth_reth_e8cd99d0"],
        exchange_rate_wad=rate_wad,
    )
    q_e8_no_proto = quote_pool_multitick_exact_out(
        e8_no_proto,
        5 * 10**17,
        tick_deltas=deltas["univ4_eth_reth_e8cd99d0"],
        exchange_rate_wad=rate_wad,
    )
    assert q_e8_proto is not None and q_e8_folded is not None and q_e8_no_proto is not None
    assert q_e8_proto.fully_filled is True and q_e8_proto.ticks_crossed >= 2
    assert q_e8_proto == q_e8_folded
    assert q_e8_proto.eth_in_wei > q_e8_no_proto.eth_in_wei

    # 3. Full 5-venue block 26,701,700 split ladder: (lp_fee + protocol_fee) == folded swap_fee!
    pools_folded = []
    for p in pools_proto:
        if p["venue"].startswith("univ4"):
            swap_fee = calculate_univ4_swap_fee(
                p["fee_pips"], p["protocol_fee"], zero_for_one=(p["orientation"] == "eth_reth")
            )
            pools_folded.append(p | {"fee_pips": swap_fee, "protocol_fee": 0})
        else:
            pools_folded.append(dict(p))

    ladder_proto = build_multivenue_split_ladder(
        pools_proto,
        rate_wad,
        base_fee_wei,
        probe_sizes_reth_wei=DEFAULT_SPLIT_LADDER_PROBE_SIZES_RETH_WEI,
        incremental_leg_gas=48_500,
        tick_deltas_by_venue=deltas,
    )
    ladder_folded = build_multivenue_split_ladder(
        pools_folded,
        rate_wad,
        base_fee_wei,
        probe_sizes_reth_wei=DEFAULT_SPLIT_LADDER_PROBE_SIZES_RETH_WEI,
        incremental_leg_gas=48_500,
        tick_deltas_by_venue=deltas,
    )
    assert ladder_proto == ladder_folded
    # 20 rETH tri-split remains feasible and strictly reflects the +10 bps UniV4 protocol fee.
    ladder_no_proto = build_multivenue_split_ladder(
        _block_26701700_pools(with_protocol_fee=False),
        rate_wad,
        base_fee_wei,
        probe_sizes_reth_wei=(20 * 10**18,),
        incremental_leg_gas=48_500,
        tick_deltas_by_venue=deltas,
    )
    plan_20_proto = ladder_proto[-1]
    plan_20_no_proto = ladder_no_proto[0]
    assert plan_20_proto.feasible is True and plan_20_proto.is_split is True
    assert plan_20_proto.total_all_in_cost_wei is not None
    assert plan_20_no_proto.total_all_in_cost_wei is not None
    assert plan_20_proto.total_all_in_cost_wei > plan_20_no_proto.total_all_in_cost_wei

    # 4. Upper-12-bit oneForZero extraction for reth_weth orientation on UniV4.
    asym = (750 << 12) | 125
    q_up_proto = quote_cl_multitick_exact_out(
        venue="univ4_reth_weth_custom",
        orientation="reth_weth",
        reth_out_wei=10**16,
        tick=1_571,
        tick_spacing=1,
        liquidity=207_231_076_146_990_996_711,
        sqrt_price=85_702_342_881_059_841_580_779_280_873,
        fee_num=500,
        fee_denom=FEE_PIPS_DENOMINATOR,
        protocol="univ4",
        protocol_fee=asym,
    )
    q_up_expected = quote_cl_multitick_exact_out(
        venue="univ4_reth_weth_custom",
        orientation="reth_weth",
        reth_out_wei=10**16,
        tick=1_571,
        tick_spacing=1,
        liquidity=207_231_076_146_990_996_711,
        sqrt_price=85_702_342_881_059_841_580_779_280_873,
        fee_num=calculate_univ4_swap_fee(500, asym, zero_for_one=False),
        fee_denom=FEE_PIPS_DENOMINATOR,
        protocol="univ4",
    )
    assert q_up_proto == q_up_expected

    # 5. Fail-closed checks: proto_dir > 1000, non-univ4 protocol_fee, bool/float types.
    with pytest.raises(ValueError, match="MAX_PROTOCOL_FEE"):
        quote_pool_multitick_exact_out(c1 | {"protocol_fee": 1_001}, 10**16)
    with pytest.raises(ValueError, match="only supported for univ4"):
        quote_pool_multitick_exact_out(pools_proto[0] | {"protocol_fee": 125}, 10**16)
    with pytest.raises(TypeError, match="strict int"):
        quote_cl_multitick_exact_out(
            venue="univ4_eth_reth_c1acf514",
            orientation="eth_reth",
            reth_out_wei=10**16,
            tick=c1["tick"],
            tick_spacing=205,
            liquidity=c1["liquidity"],
            sqrt_price=c1["sqrt_price_x96"],
            fee_num=20_500,
            fee_denom=FEE_PIPS_DENOMINATOR,
            protocol="univ4",
            protocol_fee=True,
        )
    with pytest.raises(TypeError, match="strict int"):
        quote_cl_multitick_exact_out(
            venue="univ4_eth_reth_c1acf514",
            orientation="eth_reth",
            reth_out_wei=10**16,
            tick=c1["tick"],
            tick_spacing=205,
            liquidity=c1["liquidity"],
            sqrt_price=c1["sqrt_price_x96"],
            fee_num=20_500,
            fee_denom=FEE_PIPS_DENOMINATOR,
            protocol="univ4",
            protocol_fee=4_097_000.0,  # type: ignore[arg-type]
        )
