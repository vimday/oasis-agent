"""Offline pure-integer unit tests for concentrated-liquidity depth quoting & venue ladders."""

import itertools
import json
import math
from decimal import Decimal, getcontext
from fractions import Fraction
from typing import Any

import pytest

from oasis_agent.fastpath.cl_depth_quote import (
    BPS_SCALE,
    DEFAULT_LADDER_PROBE_SIZES_RETH_WEI,
    EKUBO_MAX_TICK,
    EKUBO_MIN_TICK,
    FEE_PIPS_DENOMINATOR,
    Q64,
    Q96,
    Q128,
    Q192,
    Q256,
    UNISWAP_MAX_TICK,
    UNISWAP_MIN_TICK,
    UNIV4_MAX_PROTOCOL_FEE,
    UNIV4_PROTOCOL_FEE_UINT24_MAX,
    WAD,
    ClDepthQuote,
    VenueSelectionForSize,
    build_venue_size_ladder,
    calculate_univ4_swap_fee,
    ekubo_tick_to_fixed_sqrt_ratio_x128,
    parse_optional_univ4_protocol_fee,
    quote_cl_exact_out_eth_for_reth,
    quote_pool_exact_out_eth_for_reth,
    resolve_univ4_pool_swap_fee_pips,
    select_best_venue_for_size,
    uniswap_tick_to_sqrt_price_x96,
)
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_ETH_RETH_FEE_U64,
    EKUBO_ETH_RETH_VENUE,
    ekubo_single_tick_eth_in_for_reth_out,
    ekubo_to_fixed_x128,
)
from oasis_agent.uniswap_v4.liquidity_math import (
    MAX_SQRT_PRICE,
    MIN_SQRT_PRICE,
    sqrt_price_at_tick,
)

# Exact Ethereum Mainnet block 26,694,373 (pricing block 26,694,372) live shadow snapshot.
BLOCK_26694373_EXCHANGE_RATE_WAD = 1_178_355_175_113_986_108
BLOCK_26694373_EKUBO_SQRT_RAW = 38_151_038_918_317_983_575_705_441_693
BLOCK_26694373_EKUBO_FIXED_X128 = 315_147_490_929_457_355_681_905_441_370_911_277_056

# Real Ethereum Mainnet tx 0x582d7584... Ekubo anchor state.
TX_582D7584_EKUBO_SQRT_RAW = 38_196_471_971_014_548_047_673_516_972
TX_582D7584_EKUBO_TICK = -148_523
TX_582D7584_EKUBO_LIQ = 3_149_251_304_998_771_085_901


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


def test_uniswap_tick_to_sqrt_price_x96_exact_parity_and_bounds() -> None:
    assert uniswap_tick_to_sqrt_price_x96(0) == Q96
    assert uniswap_tick_to_sqrt_price_x96(UNISWAP_MIN_TICK) == MIN_SQRT_PRICE
    assert uniswap_tick_to_sqrt_price_x96(UNISWAP_MAX_TICK) == MAX_SQRT_PRICE

    sample_ticks = (
        UNISWAP_MIN_TICK,
        UNISWAP_MIN_TICK + 1,
        -200_000,
        -1_530,
        -1_521,
        -1_435,
        -1_321,
        -205,
        -10,
        -1,
        0,
        1,
        10,
        205,
        1_530,
        1_540,
        1_556,
        1_557,
        200_000,
        UNISWAP_MAX_TICK - 1,
        UNISWAP_MAX_TICK,
    )
    for tick in sample_ticks:
        got = uniswap_tick_to_sqrt_price_x96(tick)
        assert got == sqrt_price_at_tick(tick)
        if tick < UNISWAP_MAX_TICK:
            assert got < uniswap_tick_to_sqrt_price_x96(tick + 1)

    # All four Uniswap v3/v4 pools on block 26,694,373 bracket their on-chain sqrtPriceX96.
    for pool in _block_26694373_pools()[:4]:
        lo = uniswap_tick_to_sqrt_price_x96(pool["tick"])
        hi = uniswap_tick_to_sqrt_price_x96(pool["tick"] + 1)
        assert lo <= pool["sqrt_price_x96"] < hi

    for bad_tick in (UNISWAP_MIN_TICK - 1, UNISWAP_MAX_TICK + 1):
        with pytest.raises(ValueError, match="tick"):
            uniswap_tick_to_sqrt_price_x96(bad_tick)
    for bad_type in (True, False, 1.0, "0"):
        with pytest.raises(TypeError, match="strict int"):
            uniswap_tick_to_sqrt_price_x96(bad_type)  # type: ignore[arg-type]


def test_ekubo_tick_to_fixed_sqrt_ratio_x128_mainnet_anchors_and_precision() -> None:
    assert ekubo_tick_to_fixed_sqrt_ratio_x128(0) == Q128

    # 1. Exact live block 26,694,373 anchor (tick = -153471).
    lo_block = ekubo_tick_to_fixed_sqrt_ratio_x128(-153_471)
    hi_block = ekubo_tick_to_fixed_sqrt_ratio_x128(-153_470)
    assert lo_block <= BLOCK_26694373_EKUBO_FIXED_X128 <= hi_block
    err_block_bps = (
        abs(BLOCK_26694373_EKUBO_FIXED_X128 - lo_block)
        * BPS_SCALE
        // BLOCK_26694373_EKUBO_FIXED_X128
    )
    assert err_block_bps == 0  # strictly < 1 bps

    # 2. Exact mainnet tx 0x582d7584 anchor (tick = -148523).
    tx_fixed = ekubo_to_fixed_x128(TX_582D7584_EKUBO_SQRT_RAW)
    lo_tx = ekubo_tick_to_fixed_sqrt_ratio_x128(TX_582D7584_EKUBO_TICK)
    hi_tx = ekubo_tick_to_fixed_sqrt_ratio_x128(TX_582D7584_EKUBO_TICK + 1)
    assert lo_tx <= tx_fixed <= hi_tx
    err_tx_bps = abs(tx_fixed - lo_tx) * BPS_SCALE // tx_fixed
    assert err_tx_bps == 0  # strictly < 1 bps

    # 3. High-precision verification across full [-88_722_883, +88_722_883] tick domain.
    getcontext().prec = 80
    base = Decimal("1.000001")
    for tick in (
        EKUBO_MIN_TICK,
        -50_000_000,
        -1_000_000,
        -154_000,
        -1,
        0,
        1,
        154_000,
        1_000_000,
        50_000_000,
        EKUBO_MAX_TICK,
    ):
        got = ekubo_tick_to_fixed_sqrt_ratio_x128(tick)
        assert 0 < got < (1 << 192)
        exact = (base ** (Decimal(tick) / Decimal(2))) * Decimal(Q128)
        rel_err = abs(Decimal(got) - exact) / exact
        assert rel_err < Decimal("1e-18")
        if tick < EKUBO_MAX_TICK:
            assert got < ekubo_tick_to_fixed_sqrt_ratio_x128(tick + 1)

    for bad_tick in (EKUBO_MIN_TICK - 1, EKUBO_MAX_TICK + 1):
        with pytest.raises(ValueError, match="tick"):
            ekubo_tick_to_fixed_sqrt_ratio_x128(bad_tick)
    for bad_type in (True, 1.5, "-153471"):
        with pytest.raises(TypeError, match="strict int"):
            ekubo_tick_to_fixed_sqrt_ratio_x128(bad_type)  # type: ignore[arg-type]


def test_quote_cl_exact_out_both_orientations_exact_math_and_tick_boundaries() -> None:
    pools = {p["venue"]: p for p in _block_26694373_pools()}

    # 1. Ekubo (eth_reth, Q128, fee_u64 / 2^64): matches ekubo_math to 0 wei AND exact tick bound.
    ekubo = pools[EKUBO_ETH_RETH_VENUE]
    q_ekubo = quote_pool_exact_out_eth_for_reth(
        ekubo, 10**17, exchange_rate_wad=BLOCK_26694373_EXCHANGE_RATE_WAD
    )
    assert isinstance(q_ekubo, ClDepthQuote)
    assert q_ekubo.protocol == "ekubo"
    assert q_ekubo.orientation == "eth_reth"
    assert q_ekubo.active_tick_bound == -154_000
    sqrt_lower_ekubo = ekubo_tick_to_fixed_sqrt_ratio_x128(-154_000)
    expected_cap_ekubo = (
        ekubo["liquidity"] * (ekubo["fixed_sqrt_ratio_x128"] - sqrt_lower_ekubo)
    ) // Q128
    assert q_ekubo.max_in_tick_reth_wei == expected_cap_ekubo
    assert q_ekubo.executable_in_active_tick is True
    assert q_ekubo.crosses_active_tick is False
    assert q_ekubo.active_tick_fill_bps == BPS_SCALE
    ref_eth_in = ekubo_single_tick_eth_in_for_reth_out(
        BLOCK_26694373_EKUBO_SQRT_RAW,
        ekubo["liquidity"],
        EKUBO_ETH_RETH_FEE_U64,
        10**17,
    )
    assert q_ekubo.eth_in_wei is not None
    assert q_ekubo.eth_in_wei == ref_eth_in
    assert q_ekubo.marginal_effective_cost_wad == ekubo["effective_cost_wad"]
    assert q_ekubo.effective_cost_wad == math.ceil(Fraction(q_ekubo.eth_in_wei * WAD, 10**17))
    assert q_ekubo.execution_eligible is False
    assert q_ekubo.release_permitted is False

    # Exact tick-capacity boundary succeeds; +1 wei fails closed.
    q_ekubo_max = quote_pool_exact_out_eth_for_reth(
        ekubo, expected_cap_ekubo, exchange_rate_wad=BLOCK_26694373_EXCHANGE_RATE_WAD
    )
    assert q_ekubo_max is not None
    assert q_ekubo_max.executable_in_active_tick is True
    assert q_ekubo_max.sqrt_price_next is not None
    assert sqrt_lower_ekubo <= q_ekubo_max.sqrt_price_next < ekubo["fixed_sqrt_ratio_x128"]

    q_ekubo_over = quote_pool_exact_out_eth_for_reth(
        ekubo, expected_cap_ekubo + 1, exchange_rate_wad=BLOCK_26694373_EXCHANGE_RATE_WAD
    )
    assert q_ekubo_over is not None
    assert q_ekubo_over.executable_in_active_tick is False
    assert q_ekubo_over.crosses_active_tick is True
    assert q_ekubo_over.eth_in_wei is None
    assert q_ekubo_over.effective_cost_wad is None
    assert q_ekubo_over.price_impact_bps is None
    assert q_ekubo_over.spread_bps is None
    assert q_ekubo_over.active_tick_fill_bps == (expected_cap_ekubo * BPS_SCALE) // (
        expected_cap_ekubo + 1
    )

    # 2. UniV3 (reth_weth, Q96, fee_pips / 1e6): exact Fraction check & upper tick boundary.
    v3_100 = pools["univ3_100"]
    q_v3 = quote_pool_exact_out_eth_for_reth(
        v3_100, 10**18, exchange_rate_wad=BLOCK_26694373_EXCHANGE_RATE_WAD
    )
    assert q_v3 is not None
    assert q_v3.protocol == "univ3"
    assert q_v3.orientation == "reth_weth"
    assert q_v3.active_tick_bound == 1_557
    sqrt_upper_v3 = uniswap_tick_to_sqrt_price_x96(1_557)
    expected_cap_v3 = (v3_100["liquidity"] * Q96 * (sqrt_upper_v3 - v3_100["sqrt_price_x96"])) // (
        v3_100["sqrt_price_x96"] * sqrt_upper_v3
    )
    assert q_v3.max_in_tick_reth_wei == expected_cap_v3
    assert q_v3.executable_in_active_tick is True
    denom = v3_100["liquidity"] * Q96 - 10**18 * v3_100["sqrt_price_x96"]
    expected_sqrt_next = math.ceil(
        Fraction(v3_100["liquidity"] * Q96 * v3_100["sqrt_price_x96"], denom)
    )
    expected_no_fee = math.ceil(
        Fraction(v3_100["liquidity"] * (expected_sqrt_next - v3_100["sqrt_price_x96"]), Q96)
    )
    expected_eth_in = math.ceil(
        Fraction(expected_no_fee * FEE_PIPS_DENOMINATOR, FEE_PIPS_DENOMINATOR - 100)
    )
    assert q_v3.sqrt_price_next == expected_sqrt_next
    assert q_v3.eth_in_no_fee_wei == expected_no_fee
    assert q_v3.eth_in_wei == expected_eth_in
    assert q_v3.marginal_effective_cost_wad == v3_100["effective_cost_wad"]

    # Boundary check on reth_weth: exact max succeeds with sqrt_next <= sqrt_upper; +1 crosses.
    q_v3_max = quote_pool_exact_out_eth_for_reth(v3_100, expected_cap_v3)
    assert q_v3_max is not None
    assert q_v3_max.executable_in_active_tick is True
    assert q_v3_max.sqrt_price_next is not None
    assert v3_100["sqrt_price_x96"] < q_v3_max.sqrt_price_next <= sqrt_upper_v3

    q_v3_over = quote_pool_exact_out_eth_for_reth(v3_100, expected_cap_v3 + 1)
    assert q_v3_over is not None
    assert q_v3_over.executable_in_active_tick is False
    assert q_v3_over.crosses_active_tick is True
    assert q_v3_over.eth_in_wei is None
    assert q_v3_over.effective_cost_wad is None

    # 3. Strict monotonicity of effective_cost_wad across increasing sizes inside active tick.
    c1 = pools["univ4_eth_reth_c1acf514"]
    costs = []
    for size in (10**16, 10**17, 10**18, 5 * 10**18, 10 * 10**18):
        q = quote_pool_exact_out_eth_for_reth(c1, size)
        assert q is not None and q.executable_in_active_tick and q.effective_cost_wad is not None
        assert q.effective_cost_wad >= q.marginal_effective_cost_wad
        costs.append(q.effective_cost_wad)
    for earlier, later in itertools.pairwise(costs):
        assert later > earlier

    # 4. Zero liquidity & price-on-bound fail closed safely.
    q_zero_liq = quote_cl_exact_out_eth_for_reth(
        venue="univ4_eth_reth_e8cd99d0",
        orientation="eth_reth",
        reth_out_wei=10**16,
        tick=-1521,
        tick_spacing=10,
        liquidity=0,
        sqrt_price=pools["univ4_eth_reth_e8cd99d0"]["sqrt_price_x96"],
        fee_num=500,
        fee_denom=FEE_PIPS_DENOMINATOR,
    )
    assert q_zero_liq.executable_in_active_tick is False
    assert q_zero_liq.crosses_active_tick is True
    assert q_zero_liq.max_in_tick_reth_wei == 0
    assert q_zero_liq.active_tick_fill_bps == 0
    assert q_zero_liq.eth_in_wei is None

    # Price sitting right on lower tick boundary -> 0 capacity in active tick.
    q_on_bound = quote_cl_exact_out_eth_for_reth(
        venue="univ4_eth_reth_e8cd99d0",
        orientation="eth_reth",
        reth_out_wei=10**16,
        tick=-1530,
        tick_spacing=10,
        liquidity=10**22,
        sqrt_price=uniswap_tick_to_sqrt_price_x96(-1530),
        fee_num=500,
        fee_denom=FEE_PIPS_DENOMINATOR,
    )
    assert q_on_bound.executable_in_active_tick is False
    assert q_on_bound.max_in_tick_reth_wei == 0


def test_mainnet_block_26694373_five_venue_ladder_and_depth_overrides() -> None:
    pools = _block_26694373_pools()
    ladder = build_venue_size_ladder(
        pools,
        BLOCK_26694373_EXCHANGE_RATE_WAD,
        probe_sizes_reth_wei=DEFAULT_LADDER_PROBE_SIZES_RETH_WEI,
    )
    assert len(ladder) == 4
    by_size = {entry.reth_out_wei: entry for entry in ladder}

    # Marginal 0-size winner across all 5 pools is thin univ4_eth_reth_e8cd99d0 (L ~ 31.19).
    for entry in ladder:
        assert isinstance(entry, VenueSelectionForSize)
        assert entry.marginal_best_venue == "univ4_eth_reth_e8cd99d0"
        assert entry.execution_eligible is False
        assert entry.release_permitted is False

    # At 0.01 rETH: thin e8cd99d0 suffers price impact (4 bps) and loses to deep c1acf514!
    s_001 = by_size[10**16]
    assert s_001.selected_venue == "univ4_eth_reth_c1acf514"
    assert s_001.depth_overrode_marginal is True
    assert s_001.all_venues_cross_tick is False
    assert s_001.executable_venues_count == 5
    q_e8_001 = next(q for q in s_001.quotes if q.venue == "univ4_eth_reth_e8cd99d0")
    q_c1_001 = next(q for q in s_001.quotes if q.venue == "univ4_eth_reth_c1acf514")
    assert q_e8_001.effective_cost_wad is not None and q_c1_001.effective_cost_wad is not None
    assert q_e8_001.effective_cost_wad > q_c1_001.effective_cost_wad

    # At 0.1 rETH: BOTH thin pools (e8cd99d0 & univ3_500) blow through their active ticks!
    s_01 = by_size[10**17]
    assert s_01.selected_venue == "univ4_eth_reth_c1acf514"
    assert s_01.depth_overrode_marginal is True
    assert s_01.executable_venues_count == 3
    q_by_venue_01 = {q.venue: q for q in s_01.quotes}
    assert q_by_venue_01["univ4_eth_reth_e8cd99d0"].crosses_active_tick is True
    assert q_by_venue_01["univ3_500"].crosses_active_tick is True
    assert q_by_venue_01[EKUBO_ETH_RETH_VENUE].executable_in_active_tick is True
    assert q_by_venue_01["univ3_100"].executable_in_active_tick is True
    assert q_by_venue_01["univ4_eth_reth_c1acf514"].executable_in_active_tick is True

    # At 1.0 rETH: Ekubo (cap ~0.826 rETH) crosses too; c1acf514 & univ3_100 still execute!
    s_1 = by_size[10**18]
    assert s_1.selected_venue == "univ4_eth_reth_c1acf514"
    assert s_1.executable_venues_count == 2
    assert next(q for q in s_1.quotes if q.venue == EKUBO_ETH_RETH_VENUE).crosses_active_tick

    # At 5.0 rETH: only c1acf514 (cap ~19.54 rETH) stays inside its active tick.
    s_5 = by_size[5 * 10**18]
    assert s_5.selected_venue == "univ4_eth_reth_c1acf514"
    assert s_5.executable_venues_count == 1
    assert s_5.all_venues_cross_tick is False

    # At 20.0 rETH: ALL 5 venues cross active tick -> deterministic fallback to deepest capacity!
    s_20 = select_best_venue_for_size(pools, 20 * 10**18, BLOCK_26694373_EXCHANGE_RATE_WAD)
    assert s_20.all_venues_cross_tick is True
    assert s_20.executable_venues_count == 0
    assert s_20.effective_cost_wad is None
    assert s_20.spread_bps is None
    assert s_20.selected_venue == "univ4_eth_reth_c1acf514"
    assert s_20.depth_overrode_marginal is True

    # Without 2.05%-fee c1acf514, observe full progression: e8cd99d0 -> Ekubo -> UniV3-100!
    four_pools = [p for p in pools if p["venue"] != "univ4_eth_reth_c1acf514"]
    four_ladder = {
        entry.reth_out_wei: entry
        for entry in build_venue_size_ladder(
            four_pools,
            BLOCK_26694373_EXCHANGE_RATE_WAD,
            probe_sizes_reth_wei=(10**16, 10**17, 10**18, 5 * 10**18),
        )
    }
    assert four_ladder[10**16].selected_venue == "univ4_eth_reth_e8cd99d0"
    assert four_ladder[10**16].depth_overrode_marginal is False
    assert four_ladder[10**17].selected_venue == EKUBO_ETH_RETH_VENUE
    assert four_ladder[10**17].depth_overrode_marginal is True
    assert four_ladder[10**18].selected_venue == "univ3_100"
    assert four_ladder[10**18].depth_overrode_marginal is True
    # At 5 rETH, all 4 cross active tick -> deepest univ3_100 (1.50 rETH), NEVER dust e8cd99d0!
    assert four_ladder[5 * 10**18].all_venues_cross_tick is True
    assert four_ladder[5 * 10**18].selected_venue == "univ3_100"
    assert four_ladder[5 * 10**18].effective_cost_wad is None

    # JSON serialization is 100% float-free.
    serialized = [entry.to_dict() for entry in ladder]
    _assert_no_floats(serialized)
    round_trip = json.loads(json.dumps(serialized))
    _assert_no_floats(round_trip)


def test_select_best_venue_tie_breaking_unusable_and_strict_validation() -> None:
    # Identical cost tie-breaks by highest max_in_tick_reth_wei, then venue name.
    base_sqrt = uniswap_tick_to_sqrt_price_x96(-1521) + 10**24
    pool_shallow = {
        "venue": "a_shallow",
        "orientation": "eth_reth",
        "tick_spacing": 10,
        "fee_pips": 500,
        "tick": -1521,
        "sqrt_price_x96": base_sqrt,
        "liquidity": 10**23,
        "usable": True,
    }
    pool_deep = {
        "venue": "z_deep",
        "orientation": "eth_reth",
        "tick_spacing": 200,
        "fee_pips": 500,
        "tick": -1521,
        "sqrt_price_x96": base_sqrt,
        "liquidity": 10**23,
        "usable": True,
    }
    # At 10**15 wei, both pools have the exact same L & sqrtP so identical effective_cost_wad,
    # but z_deep has larger tick_spacing -> higher max_in_tick_reth_wei -> wins tie-break!
    tie = select_best_venue_for_size([pool_shallow, pool_deep], 10**15, 1_178 * 10**15)
    assert tie.selected_venue == "z_deep"

    # All-unusable pools return clean empty selection.
    empty = select_best_venue_for_size(
        [pool_shallow | {"usable": False}, pool_deep | {"liquidity": 0}],
        10**16,
        BLOCK_26694373_EXCHANGE_RATE_WAD,
    )
    assert empty.selected_venue is None
    assert empty.selected_quote is None
    assert empty.usable_venues_count == 0
    assert empty.all_venues_cross_tick is False

    # Strict validation rejects floats, bools, empty ladders, and execution_eligible=True.
    with pytest.raises(TypeError, match="strict int"):
        select_best_venue_for_size([], 1.5, BLOCK_26694373_EXCHANGE_RATE_WAD)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="non-empty"):
        build_venue_size_ladder([], BLOCK_26694373_EXCHANGE_RATE_WAD, ())
    with pytest.raises(ValueError, match="shadow-only"):
        ClDepthQuote(
            venue="univ3_100",
            orientation="reth_weth",
            protocol="univ3",
            reth_out_wei=10**16,
            tick=1556,
            tick_spacing=1,
            active_tick_bound=1557,
            liquidity=10**22,
            max_in_tick_reth_wei=10**18,
            executable_in_active_tick=True,
            crosses_active_tick=False,
            active_tick_fill_bps=BPS_SCALE,
            marginal_effective_cost_wad=10**18,
            eth_in_no_fee_wei=10**16,
            eth_in_wei=10**16,
            effective_cost_wad=10**18,
            price_impact_bps=0,
            spread_bps=0,
            sqrt_price_next=Q96,
            execution_eligible=True,
        )
    # Verify constants sanity (Q64/Q192/Q256 imported cleanly).
    assert Q64 == 1 << 64
    assert Q192 == 1 << 192
    assert Q256 == 1 << 256


# Exact Ethereum Mainnet block 26,701,700 live StateView.getSlot0() UniV4 anchors
# verified against real Ethereum Mainnet EVM bytecode (tri_split_20reth.json).
BLOCK_26701700_EXCHANGE_RATE_WAD = 1_178_421_092_960_049_621
BLOCK_26701700_C1_SQRT_X96 = 73_988_455_748_230_334_615_423_663_893
BLOCK_26701700_C1_TICK = -1_369
BLOCK_26701700_C1_LIQ = 3_644_117_579_514_972_831_030
BLOCK_26701700_C1_LP_FEE = 20_500
BLOCK_26701700_C1_PROTOCOL_FEE = 4_097_000  # (1000 << 12) | 1000
BLOCK_26701700_C1_RETH_OUT = 5_084_749_900_694_520_684
BLOCK_26701700_C1_EVM_ETH_IN = 5_967_336_322_398_841_549
BLOCK_26701700_C1_EVM_POST_SQRT_X96 = 73_877_906_244_081_175_287_309_362_793

BLOCK_26701700_E8_SQRT_X96 = 73_273_101_186_649_378_996_118_074_412
BLOCK_26701700_E8_TICK = -1_563
BLOCK_26701700_E8_LIQ = 12_664_809_691_715_895_223
BLOCK_26701700_E8_LP_FEE = 500
BLOCK_26701700_E8_PROTOCOL_FEE = 512_125  # (125 << 12) | 125


def test_calculate_univ4_swap_fee_canonical_mainnet_and_fail_closed() -> None:
    """Canonical @uniswap/v4-core ProtocolFeeLibrary.calculateSwapFee + strict bounds."""
    assert UNIV4_MAX_PROTOCOL_FEE == 1_000
    assert UNIV4_PROTOCOL_FEE_UINT24_MAX == 0xFFFFFF

    # Real Mainnet block 26,701,700 direct ETH/rETH pools (zero_for_one=True).
    assert (
        calculate_univ4_swap_fee(
            BLOCK_26701700_C1_LP_FEE, BLOCK_26701700_C1_PROTOCOL_FEE, zero_for_one=True
        )
        == 21_480
    )
    assert (
        calculate_univ4_swap_fee(
            BLOCK_26701700_E8_LP_FEE, BLOCK_26701700_E8_PROTOCOL_FEE, zero_for_one=True
        )
        == 625
    )

    # Asymmetric packed uint24: lower 12 bits = zeroForOne, upper 12 bits = oneForZero.
    asymmetric = (750 << 12) | 250
    assert calculate_univ4_swap_fee(20_500, asymmetric, zero_for_one=True) == (
        250 + 20_500 - (250 * 20_500) // FEE_PIPS_DENOMINATOR
    )
    assert calculate_univ4_swap_fee(20_500, asymmetric, zero_for_one=False) == (
        750 + 20_500 - (750 * 20_500) // FEE_PIPS_DENOMINATOR
    )
    assert calculate_univ4_swap_fee(20_500, asymmetric, zero_for_one=False) == 21_235

    # protocol_fee == 0 (or active-direction == 0) is 100% backward compatible.
    for lp_fee in (0, 100, 500, 3_000, 20_500, 999_999, 1_000_000):
        assert calculate_univ4_swap_fee(lp_fee, 0, zero_for_one=True) == lp_fee
        assert calculate_univ4_swap_fee(lp_fee, 0, zero_for_one=False) == lp_fee
    only_one_for_zero = 1_000 << 12
    assert calculate_univ4_swap_fee(20_500, only_one_for_zero, zero_for_one=True) == 20_500
    assert calculate_univ4_swap_fee(20_500, only_one_for_zero, zero_for_one=False) == 21_480

    # Saturation at 100% swap fee matches ProtocolFeeLibrary.calculateSwapFee.
    assert calculate_univ4_swap_fee(999_999, 1_000, zero_for_one=True) == 1_000_000
    assert calculate_univ4_swap_fee(1_000_000, 4_097_000, zero_for_one=True) == 1_000_000

    # Fail-closed ValueError on directional proto_dir > 1000 or out-of-range ints.
    for bad_proto, zfo in (
        (1_001, True),
        ((500 << 12) | 1_001, True),
        (1_001 << 12, False),
        ((1_001 << 12) | 500, False),
        (0xFFF, True),
        (0xFFFFFF, False),
        (-1, True),
        (0x1_000_000, True),
    ):
        with pytest.raises(ValueError):
            calculate_univ4_swap_fee(500, bad_proto, zero_for_one=zfo)
    for bad_lp in (-1, FEE_PIPS_DENOMINATOR + 1):
        with pytest.raises(ValueError, match="lp_fee_pips"):
            calculate_univ4_swap_fee(bad_lp, 0, zero_for_one=True)

    # Fail-closed TypeError on bool, float, str, or non-bool zero_for_one.
    for bad_lp_type in (True, False, 500.0, "500"):
        with pytest.raises(TypeError, match="strict int"):
            calculate_univ4_swap_fee(bad_lp_type, 0, zero_for_one=True)  # type: ignore[arg-type]
    for bad_proto_type in (True, False, 4_097_000.0, "4097000"):
        with pytest.raises(TypeError, match="strict int"):
            calculate_univ4_swap_fee(500, bad_proto_type, zero_for_one=True)  # type: ignore[arg-type]
    for bad_zfo in (1, 0, "true", None):
        with pytest.raises(TypeError, match="bool"):
            calculate_univ4_swap_fee(500, 0, zero_for_one=bad_zfo)  # type: ignore[arg-type]


def test_block_26701700_univ4_c1acf514_zero_wei_evm_match_and_e8cd99d0() -> None:
    """Exact 0-wei match against real Mainnet block 26,701,700 UniV4 EVM bytecode."""
    # 1. Direct quote_cl_exact_out_eth_for_reth with protocol_fee=4_097_000 -> 0 wei EVM diff!
    q_direct = quote_cl_exact_out_eth_for_reth(
        venue="univ4_eth_reth_c1acf514",
        orientation="eth_reth",
        reth_out_wei=BLOCK_26701700_C1_RETH_OUT,
        tick=BLOCK_26701700_C1_TICK,
        tick_spacing=205,
        liquidity=BLOCK_26701700_C1_LIQ,
        sqrt_price=BLOCK_26701700_C1_SQRT_X96,
        fee_num=BLOCK_26701700_C1_LP_FEE,
        fee_denom=FEE_PIPS_DENOMINATOR,
        exchange_rate_wad=BLOCK_26701700_EXCHANGE_RATE_WAD,
        protocol="univ4",
        protocol_fee=BLOCK_26701700_C1_PROTOCOL_FEE,
    )
    assert q_direct.executable_in_active_tick is True
    assert q_direct.eth_in_wei == BLOCK_26701700_C1_EVM_ETH_IN
    assert q_direct.sqrt_price_next == BLOCK_26701700_C1_EVM_POST_SQRT_X96

    # Verify protocol_fee=0 reproduces the prior ~10-bps (0.00597 ETH) underestimate.
    q_no_proto = quote_cl_exact_out_eth_for_reth(
        venue="univ4_eth_reth_c1acf514",
        orientation="eth_reth",
        reth_out_wei=BLOCK_26701700_C1_RETH_OUT,
        tick=BLOCK_26701700_C1_TICK,
        tick_spacing=205,
        liquidity=BLOCK_26701700_C1_LIQ,
        sqrt_price=BLOCK_26701700_C1_SQRT_X96,
        fee_num=BLOCK_26701700_C1_LP_FEE,
        fee_denom=FEE_PIPS_DENOMINATOR,
        exchange_rate_wad=BLOCK_26701700_EXCHANGE_RATE_WAD,
        protocol="univ4",
    )
    assert q_no_proto.eth_in_wei == 5_961_365_939_962_955_010
    assert q_direct.eth_in_wei - q_no_proto.eth_in_wei == 5_970_382_435_886_539

    # 2. Pool dict with int or canonical decimal str protocol_fee (+ informational swap_fee_pips)
    #    computes exact 0-wei EVM match with ZERO double-counting.
    c1_pool: dict[str, Any] = {
        "venue": "univ4_eth_reth_c1acf514",
        "orientation": "eth_reth",
        "tick_spacing": 205,
        "fee_pips": BLOCK_26701700_C1_LP_FEE,
        "lp_fee_pips": BLOCK_26701700_C1_LP_FEE,
        "protocol_fee": BLOCK_26701700_C1_PROTOCOL_FEE,
        "swap_fee_pips": 21_480,
        "tick": BLOCK_26701700_C1_TICK,
        "sqrt_price_x96": BLOCK_26701700_C1_SQRT_X96,
        "liquidity": BLOCK_26701700_C1_LIQ,
        "usable": True,
    }
    q_pool_int = quote_pool_exact_out_eth_for_reth(
        c1_pool, BLOCK_26701700_C1_RETH_OUT, exchange_rate_wad=BLOCK_26701700_EXCHANGE_RATE_WAD
    )
    q_pool_str = quote_pool_exact_out_eth_for_reth(
        c1_pool | {"protocol_fee": str(BLOCK_26701700_C1_PROTOCOL_FEE)},
        BLOCK_26701700_C1_RETH_OUT,
        exchange_rate_wad=BLOCK_26701700_EXCHANGE_RATE_WAD,
    )
    assert q_pool_int == q_direct
    assert q_pool_str == q_direct

    # 3. Real Mainnet block 26,701,700 UniV4 e8cd99d0 (lp_fee=500, proto=512125 -> swap_fee=625).
    e8_pool: dict[str, Any] = {
        "venue": "univ4_eth_reth_e8cd99d0",
        "orientation": "eth_reth",
        "tick_spacing": 10,
        "fee_pips": BLOCK_26701700_E8_LP_FEE,
        "protocol_fee": BLOCK_26701700_E8_PROTOCOL_FEE,
        "tick": BLOCK_26701700_E8_TICK,
        "sqrt_price_x96": BLOCK_26701700_E8_SQRT_X96,
        "liquidity": BLOCK_26701700_E8_LIQ,
        "usable": True,
    }
    q_e8_proto = quote_pool_exact_out_eth_for_reth(
        e8_pool, 10**15, exchange_rate_wad=BLOCK_26701700_EXCHANGE_RATE_WAD
    )
    q_e8_explicit = quote_cl_exact_out_eth_for_reth(
        venue="univ4_eth_reth_e8cd99d0",
        orientation="eth_reth",
        reth_out_wei=10**15,
        tick=BLOCK_26701700_E8_TICK,
        tick_spacing=10,
        liquidity=BLOCK_26701700_E8_LIQ,
        sqrt_price=BLOCK_26701700_E8_SQRT_X96,
        fee_num=625,
        fee_denom=FEE_PIPS_DENOMINATOR,
        exchange_rate_wad=BLOCK_26701700_EXCHANGE_RATE_WAD,
        protocol="univ4",
    )
    assert q_e8_proto == q_e8_explicit

    # 4. Venue selection & ladder honor protocol_fee when comparing pools.
    sel = select_best_venue_for_size([c1_pool, e8_pool], 10**15, BLOCK_26701700_EXCHANGE_RATE_WAD)
    assert sel.selected_venue == "univ4_eth_reth_e8cd99d0"
    assert sel.effective_cost_wad == q_e8_explicit.effective_cost_wad
    assert sel.marginal_best_effective_cost_wad == q_e8_explicit.marginal_effective_cost_wad

    # 5. Parser & fail-closed checks (malformed strings, non-univ4 protocol_fee, 100% swap fee).
    assert parse_optional_univ4_protocol_fee(None) == 0
    assert parse_optional_univ4_protocol_fee("0") == 0
    assert parse_optional_univ4_protocol_fee("4097000") == 4_097_000
    for bad_str in ("", "-1", "+1", "0125", " 125", "125.0", "0x10", "16777216"):
        with pytest.raises(ValueError):
            parse_optional_univ4_protocol_fee(bad_str)
    for bad_obj in (True, False, 1.5, [1]):
        with pytest.raises(TypeError):
            parse_optional_univ4_protocol_fee(bad_obj)
    with pytest.raises(ValueError, match="only supported for univ4"):
        resolve_univ4_pool_swap_fee_pips(
            venue="univ3_100",
            protocol="univ3",
            orientation="reth_weth",
            lp_fee_pips=100,
            protocol_fee=512_125,
        )
    with pytest.raises(ValueError, match="only supported for univ4"):
        quote_pool_exact_out_eth_for_reth(
            _block_26694373_pools()[0] | {"protocol_fee": 100}, 10**16
        )
    with pytest.raises(ValueError, match="only supported for univ4"):
        quote_pool_exact_out_eth_for_reth(
            _block_26694373_pools()[4] | {"protocol_fee": 100}, 10**16
        )
    # 999_999 lp_fee + 1_000 proto -> 1_000_000 swap fee fails closed for exact-out!
    with pytest.raises(ValueError, match="swap_fee_pips"):
        quote_pool_exact_out_eth_for_reth(c1_pool | {"fee_pips": 999_999}, 10**15)
