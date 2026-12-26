"""Offline unit tests for pure-integer ETH -> wstETH -> rETH two-hop pre-trade quoter."""

import copy
import json
from fractions import Fraction
from typing import Any

import pytest

from oasis_agent.fastpath import reth_wsteth_quoter as q2
from oasis_agent.fastpath.burn_competition import RETH_TOKEN
from oasis_agent.fastpath.cl_depth_quote import (
    calculate_univ4_swap_fee,
    ekubo_tick_to_fixed_sqrt_ratio_x128,
)
from oasis_agent.fastpath.cl_multitick_router import TickLiquidityDelta
from oasis_agent.fastpath.ekubo_math import EKUBO_CORE, ekubo_to_fixed_x128
from oasis_agent.fastpath.reth_quote_ladder import STANDARD_SIZES_WEI
from oasis_agent.fastpath.reth_wsteth_hop import (
    ETH_IN_UNIT,
    RETH_AMOUNT_UNIT,
    ROUTE_CLASS_WSTETH_TWO_HOP,
    UNIV4_POOL_MANAGER,
    WSTETH_AMOUNT_UNIT,
    WSTETH_TOKEN,
    ZERO_ADDRESS,
    decode_wsteth_two_hop_burn_receipt,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.uniswap_v4.liquidity_math import amount1_delta, sqrt_price_at_tick
from tests.unit.test_reth_wsteth_hop import _wsteth_two_hop_receipt

# Observed Ethereum Mainnet slot0 snapshots for primary (0xf24af07c) & secondary (0x5a28ed79).
_PRIMARY_SQRT = 81_864_668_802_076_715_727_670_314_381
_PRIMARY_TICK = 654
_PRIMARY_PROTO = 102_425  # zeroForOne = 25 pips -> swapFee = 125 pips
_PRIMARY_LIQ = 100_665_186_451_912_562_370_620

_SECONDARY_SQRT = 81_878_401_383_083_203_901_138_180_977
_SECONDARY_TICK = 658
_SECONDARY_PROTO = 1_638_800  # zeroForOne = 400 pips -> swapFee = 2899 pips
_SECONDARY_LIQ = 6_439_470_205_406_877_788_495


def _encode_ekubo_raw_mid(tick: int) -> int:
    lo = ekubo_tick_to_fixed_sqrt_ratio_x128(tick)
    hi = ekubo_tick_to_fixed_sqrt_ratio_x128(tick + 1)
    mid = (lo + hi) // 2
    bits = 1
    shift = 2 + 32 * bits
    return (bits << 94) | (mid >> shift)


# Mainnet-like Ekubo Core ETH/wstETH pool (0xb89fdd4f...31a1):
# ~1.242 ETH/wstETH -> with UniV4 ~0.9366 wstETH/rETH gives ~1.1635 ETH/rETH (~55 bps below 1.170).
_EKUBO_TICK = -216_750
_EKUBO_RAW = _encode_ekubo_raw_mid(_EKUBO_TICK)
_EKUBO_FIXED = ekubo_to_fixed_x128(_EKUBO_RAW)
_EKUBO_LIQ = 40_000_000_000_000_000_000_000  # ~40,000 L (~0.92 wstETH per 50-tick half-band)


def _mainnet_ekubo_state(**overrides: Any) -> dict[str, Any]:
    state: dict[str, Any] = {
        "pool_id": q2.EKUBO_ETH_WSTETH_POOL_ID,
        "venue": q2.EKUBO_ETH_WSTETH_VENUE,
        "protocol": "ekubo",
        "address": EKUBO_CORE,
        "orientation": "eth_wsteth",
        "token0": ZERO_ADDRESS,
        "token1": WSTETH_TOKEN,
        "pool_config": q2.EKUBO_ETH_WSTETH_POOL_CONFIG,
        "tick_spacing": q2.EKUBO_ETH_WSTETH_TICK_SPACING,
        "fee_u64": q2.EKUBO_ETH_WSTETH_FEE_U64,
        "sqrt_ratio_raw": _EKUBO_RAW,
        "fixed_sqrt_ratio_x128": _EKUBO_FIXED,
        "tick": _EKUBO_TICK,
        "liquidity": _EKUBO_LIQ,
        "usable": True,
        "status": "ok",
    }
    state.update(overrides)
    return state


def _mainnet_v4_primary_state(**overrides: Any) -> dict[str, Any]:
    proto = overrides.get("protocol_fee", _PRIMARY_PROTO)
    swap_fee = (
        calculate_univ4_swap_fee(q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE, proto, zero_for_one=True)
        if type(proto) is int and 0 <= proto <= 0xFFFFFF and (proto & 0xFFF) <= 1_000
        else 125
    )
    state: dict[str, Any] = {
        "pool_id": q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
        "venue": q2.UNIV4_WSTETH_RETH_PRIMARY_VENUE,
        "protocol": "univ4",
        "address": UNIV4_POOL_MANAGER,
        "orientation": "wsteth_reth",
        "currency0": WSTETH_TOKEN,
        "currency1": RETH_TOKEN,
        "hooks": ZERO_ADDRESS,
        "lp_fee_pips": q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
        "fee_pips": q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
        "protocol_fee": proto,
        "swap_fee_pips": swap_fee,
        "tick_spacing": q2.UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
        "sqrt_price_x96": _PRIMARY_SQRT,
        "tick": _PRIMARY_TICK,
        "liquidity": _PRIMARY_LIQ,
        "usable": True,
        "status": "ok",
    }
    state.update(overrides)
    return state


def _mainnet_v4_secondary_state(**overrides: Any) -> dict[str, Any]:
    proto = overrides.get("protocol_fee", _SECONDARY_PROTO)
    swap_fee = (
        calculate_univ4_swap_fee(q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE, proto, zero_for_one=True)
        if type(proto) is int and 0 <= proto <= 0xFFFFFF and (proto & 0xFFF) <= 1_000
        else 2_899
    )
    state: dict[str, Any] = {
        "pool_id": q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
        "venue": q2.UNIV4_WSTETH_RETH_SECONDARY_VENUE,
        "protocol": "univ4",
        "address": UNIV4_POOL_MANAGER,
        "orientation": "wsteth_reth",
        "currency0": WSTETH_TOKEN,
        "currency1": RETH_TOKEN,
        "hooks": ZERO_ADDRESS,
        "lp_fee_pips": q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
        "fee_pips": q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
        "protocol_fee": proto,
        "swap_fee_pips": swap_fee,
        "tick_spacing": q2.UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
        "sqrt_price_x96": _SECONDARY_SQRT,
        "tick": _SECONDARY_TICK,
        "liquidity": _SECONDARY_LIQ,
        "usable": True,
        "status": "ok",
    }
    state.update(overrides)
    return state


def _ekubo_ticks_deep(ekubo_state: dict[str, Any]) -> list[dict[str, Any]]:
    l0 = int(ekubo_state["liquidity"])
    l1 = 120_000_000_000_000_000_000_000
    l2 = 250_000_000_000_000_000_000_000
    active_lower = (int(ekubo_state["tick"]) // 100) * 100
    return [
        {"tick": active_lower, "liquidity_net": l0 - l1, "initialized": True},
        {"tick": active_lower - 100, "liquidity_net": 0, "initialized": False},
        {"tick": active_lower - 200, "liquidity_net": l1 - l2, "initialized": True},
        {"tick": active_lower - 300, "liquidity_net": 0, "initialized": False},
        {"tick": active_lower - 400, "liquidity_net": l2, "initialized": True},
    ]


def _v4_primary_ticks_deep() -> list[TickLiquidityDelta]:
    l0 = _PRIMARY_LIQ
    l1 = 85_000_000_000_000_000_000_000
    l2 = 120_000_000_000_000_000_000_000
    l3 = 90_000_000_000_000_000_000_000
    return [
        TickLiquidityDelta(tick=654, liquidity_net=l0 - l1),
        TickLiquidityDelta(tick=653, liquidity_net=l1 - l2),
        TickLiquidityDelta(tick=652, liquidity_net=l2 - l3),
        TickLiquidityDelta(tick=650, liquidity_net=l3),
    ]


def _v4_secondary_ticks_deep() -> list[TickLiquidityDelta]:
    l0 = _SECONDARY_LIQ
    l1 = 15_000_000_000_000_000_000_000
    l2 = 12_000_000_000_000_000_000_000
    return [
        TickLiquidityDelta(tick=650, liquidity_net=l0),  # Zero-liquidity gap [625, 650)
        TickLiquidityDelta(tick=625, liquidity_net=-l1),
        TickLiquidityDelta(tick=600, liquidity_net=l1 - l2),
        TickLiquidityDelta(tick=550, liquidity_net=l2),
    ]


def _assert_no_floats(obj: object) -> None:
    assert type(obj) is not float
    if isinstance(obj, dict):
        for value in obj.values():
            _assert_no_floats(value)
    elif isinstance(obj, list | tuple):
        for item in obj:
            _assert_no_floats(item)


def _reseal_ladder(ladder: dict[str, Any]) -> dict[str, Any]:
    copied = copy.deepcopy(ladder)
    copied.pop("ladder_sha256", None)
    copied["ladder_sha256"] = sha256_hex(canonical_json(copied))
    return copied


# ---------------------------------------------------------------------------
# Cryptographic pool key & constant verification
# ---------------------------------------------------------------------------


def test_cryptographic_mainnet_pool_ids_and_config_exact_match() -> None:
    assert q2.WSTETH_TWO_HOP_PLAN_SCHEMA == "reth_wsteth_two_hop_plan.v1"
    assert q2.WSTETH_TWO_HOP_LADDER_SCHEMA == "reth_wsteth_two_hop_ladder.v1"
    assert q2.EKUBO_ETH_WSTETH_FEE_U64 == 922_337_203_685_478
    assert q2.EKUBO_ETH_WSTETH_TICK_SPACING == 100
    expected_config = f"0x{((922_337_203_685_478 << 32) | 0x80000000 | 100):064x}"
    assert expected_config == q2.EKUBO_ETH_WSTETH_POOL_CONFIG
    assert q2.EKUBO_ETH_WSTETH_POOL_CONFIG.endswith("000346dc5d63886680000064")

    ekubo_computed = q2.compute_ekubo_pool_id(
        ZERO_ADDRESS, WSTETH_TOKEN, q2.EKUBO_ETH_WSTETH_POOL_CONFIG
    )
    assert ekubo_computed == q2.EKUBO_ETH_WSTETH_POOL_ID
    assert ekubo_computed.startswith("0xb89fdd4f") and ekubo_computed.endswith("441f31a1")

    primary_computed = q2.compute_univ4_pool_id(
        WSTETH_TOKEN,
        RETH_TOKEN,
        q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
        q2.UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
        ZERO_ADDRESS,
    )
    assert primary_computed == q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID
    assert primary_computed.startswith("0xf24af07c") and primary_computed.endswith("095b4f4d")

    secondary_computed = q2.compute_univ4_pool_id(
        WSTETH_TOKEN,
        RETH_TOKEN,
        q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
        q2.UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
        ZERO_ADDRESS,
    )
    assert secondary_computed == q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID
    assert secondary_computed.startswith("0x5a28ed79") and secondary_computed.endswith("80b43cc")

    assert q2.CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS == (
        q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
        q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
    )


# ---------------------------------------------------------------------------
# Live mainnet snapshot pricing across 0.01..10.0 rETH
# ---------------------------------------------------------------------------


def test_mainnet_snapshot_two_hop_pricing_0_01_to_10_reth() -> None:
    ekubo = _mainnet_ekubo_state()
    primary = _mainnet_v4_primary_state()
    secondary = _mainnet_v4_secondary_state()
    ekubo_ticks = _ekubo_ticks_deep(ekubo)
    primary_ticks = _v4_primary_ticks_deep()
    secondary_ticks = _v4_secondary_ticks_deep()

    # Exact Rocket Pool rETH exchange rate ~1.170 ETH/rETH, 0.2 gwei base fee, 250k gas.
    exchange_rate_wad = 1_170_000_000_000_000_000
    base_fee_wei = 200_000_000
    gas_used = 250_000

    sizes = (
        10**16,  # 0.01 rETH
        10**17,  # 0.10 rETH
        5 * 10**17,  # 0.50 rETH
        10**18,  # 1.00 rETH
        3 * 10**18,  # 3.00 rETH (fits primary single active tick!)
        5 * 10**18,  # 5.00 rETH (crosses tick 654 on primary)
        10 * 10**18,  # 10.00 rETH (multi-tick on BOTH Ekubo and UniV4!)
    )
    prev_eth_in = 0
    prev_eff_wad = 0

    for size in sizes:
        res_primary = q2.quote_wsteth_two_hop_exact_out(
            ekubo,
            primary,
            size,
            ekubo_ticks=ekubo_ticks,
            v4_ticks=primary_ticks,
            exchange_rate_wad=exchange_rate_wad,
            gas_used=gas_used,
            base_fee_wei=base_fee_wei,
        )
        res_secondary = q2.quote_wsteth_two_hop_exact_out(
            ekubo,
            secondary,
            size,
            ekubo_ticks=ekubo_ticks,
            v4_ticks=secondary_ticks,
            exchange_rate_wad=exchange_rate_wad,
            gas_used=gas_used,
            base_fee_wei=base_fee_wei,
        )
        _assert_no_floats(res_primary)
        _assert_no_floats(res_secondary)

        assert res_primary["status"] == "quoted"
        assert res_secondary["status"] == "quoted"
        assert res_primary["eth_in_unit"] == ETH_IN_UNIT == "ETH_wei"
        assert res_primary["wsteth_intermediate_unit"] == WSTETH_AMOUNT_UNIT == "wstETH_wei"
        assert res_primary["reth_out_unit"] == RETH_AMOUNT_UNIT == "rETH_wei"

        # Strict unit separation: wstETH intermediate < rETH out < ETH in!
        assert res_primary["wsteth_intermediate_wei"] < size < res_primary["eth_in_wei"]
        assert res_primary["eth_in_wei"] > prev_eth_in
        assert res_primary["effective_eth_per_reth_wad"] >= prev_eff_wad
        prev_eth_in = res_primary["eth_in_wei"]
        prev_eff_wad = res_primary["effective_eth_per_reth_wad"]

        # Primary (1.25 bps) strictly beats secondary (28.99 bps) across all covered sizes.
        assert res_primary["eth_in_wei"] < res_secondary["eth_in_wei"]

        # Exact integer redemption, spread, and gas arithmetic.
        expected_redeemed = (size * exchange_rate_wad) // 10**18
        expected_gross = expected_redeemed - res_primary["eth_in_wei"]
        expected_bps = (expected_gross * 10_000) // res_primary["eth_in_wei"]
        expected_gas = gas_used * base_fee_wei
        assert res_primary["eth_redeemed_wei"] == expected_redeemed
        assert res_primary["gross_spread_wei"] == expected_gross
        assert res_primary["gross_spread_bps"] == expected_bps
        assert res_primary["gas_cost_wei"] == expected_gas
        assert res_primary["net_before_bribe_wei"] == expected_gross - expected_gas

        for locked in (res_primary, res_secondary):
            assert locked["counts_toward_direct_5bps_gate"] is False
            assert locked["execution_eligible"] is False
            assert locked["release_permitted"] is False
            assert locked["promotion_evaluated"] is False

    # Confirm 10.0 rETH genuinely crosses ticks on BOTH Leg 1 (Ekubo) and Leg 2 (UniV4).
    ten_reth = q2.quote_wsteth_two_hop_exact_out(
        ekubo, primary, 10 * 10**18, ekubo_ticks=ekubo_ticks, v4_ticks=primary_ticks
    )
    assert ten_reth["leg1_ticks_crossed"] >= 1
    assert ten_reth["leg2_ticks_crossed"] == 2
    assert ten_reth["total_ticks_crossed"] == (
        ten_reth["leg1_ticks_crossed"] + ten_reth["leg2_ticks_crossed"]
    )


# ---------------------------------------------------------------------------
# Best-pool selection: 0xf24af07c (1.25 bps) vs 0x5a28ed79 (28.99 bps)
# ---------------------------------------------------------------------------


def test_select_best_pool_prefers_primary_then_falls_back_to_secondary_on_depth_boundary() -> None:
    ekubo = _mainnet_ekubo_state()
    ekubo_ticks = _ekubo_ticks_deep(ekubo)
    primary = _mainnet_v4_primary_state()
    secondary = _mainnet_v4_secondary_state()
    secondary_ticks = _v4_secondary_ticks_deep()

    # At 1.0 rETH (both single-tick & multi-tick): primary (1.25 bps) beats secondary (28.99 bps).
    sel_1 = q2.select_best_wsteth_two_hop_quote(
        ekubo,
        [secondary, primary],
        10**18,
        ekubo_ticks=ekubo_ticks,
        v4_ticks_by_pool={q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: secondary_ticks},
    )
    assert sel_1["status"] == "quoted"
    assert sel_1["selected_v4_pool_id"] == q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID
    assert sel_1["selected_v4_venue"] == q2.UNIV4_WSTETH_RETH_PRIMARY_VENUE
    assert sel_1["quoted_pool_count"] == 2
    assert set(sel_1["pool_quotes"]) == set(q2.CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS)
    assert (
        sel_1["pool_quotes"][q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID]["eth_in_wei"]
        < sel_1["pool_quotes"][q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID]["eth_in_wei"]
    )

    # At 5.0 rETH with NO deeper ticks on primary (primary active tick caps at ~3.881 rETH!),
    # primary hits multi_tick_boundary and secondary (with deeper ticks) wins deterministically!
    primary_cap = amount1_delta(
        sqrt_price_at_tick(654), _PRIMARY_SQRT, _PRIMARY_LIQ, round_up=False
    )
    assert 3_880_000_000_000_000_000 < primary_cap < 3_882_000_000_000_000_000

    sel_5 = q2.select_best_wsteth_two_hop_quote(
        ekubo,
        [primary, secondary],
        5 * 10**18,
        ekubo_ticks=ekubo_ticks,
        v4_ticks_by_pool={q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: secondary_ticks},
    )
    assert sel_5["status"] == "quoted"
    assert sel_5["selected_v4_pool_id"] == q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID
    assert sel_5["selected_v4_venue"] == q2.UNIV4_WSTETH_RETH_SECONDARY_VENUE
    assert sel_5["quoted_pool_count"] == 1
    assert (
        sel_5["pool_quotes"][q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID]["status"]
        == q2.MULTITICK_BOUNDARY_STATUS
    )
    assert sel_5["pool_quotes"][q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID]["status"] == "quoted"
    assert sel_5["counts_toward_direct_5bps_gate"] is False
    assert sel_5["execution_eligible"] is False
    assert sel_5["release_permitted"] is False
    assert sel_5["promotion_evaluated"] is False

    # Duplicate canonical primary pool fails closed on primary while secondary still quotes!
    sel_dup = q2.select_best_wsteth_two_hop_quote(
        ekubo, [primary, primary, secondary], 10**17, ekubo_ticks=ekubo_ticks
    )
    assert sel_dup["pool_quotes"][q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID]["status"] == (
        "duplicate_pool"
    )
    assert sel_dup["selected_v4_pool_id"] == q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID

    # Deterministic tie-break by lexicographical pool_id when eth_in_wei is identical (1 wei out).
    sel_tie = q2.select_best_wsteth_two_hop_quote(
        ekubo, [primary, secondary], 1, ekubo_ticks=ekubo_ticks
    )
    assert (
        sel_tie["pool_quotes"][q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID]["eth_in_wei"]
        == sel_tie["pool_quotes"][q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID]["eth_in_wei"]
    )
    assert sel_tie["selected_v4_pool_id"] == q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID


# ---------------------------------------------------------------------------
# Gas break-even comparison: 250k atomic executor vs 530k competitor median
# ---------------------------------------------------------------------------


def test_gas_breakeven_250k_atomic_vs_530k_competitor_median() -> None:
    ekubo = _mainnet_ekubo_state()
    primary = _mainnet_v4_primary_state()
    ekubo_ticks = _ekubo_ticks_deep(ekubo)
    primary_ticks = _v4_primary_ticks_deep()

    # Choose a 0.5 rETH trade with a ~15 bps gross spread (~8.7e14 wei) at 2.5 gwei base fee:
    # - 250k gas atomic executor costs 6.25e14 wei -> profitable!
    # - 530k gas competitor median costs 1.325e15 wei -> unprofitable!
    size = 5 * 10**17
    base_quote = q2.quote_wsteth_two_hop_exact_out(
        ekubo, primary, size, ekubo_ticks=ekubo_ticks, v4_ticks=primary_ticks
    )
    assert base_quote["status"] == "quoted"
    eth_in = base_quote["eth_in_wei"]
    # Set exchange_rate_wad so eth_redeemed is ~15 bps above eth_in.
    target_redeemed = eth_in + (eth_in * 15) // 10_000
    exchange_rate_wad = (target_redeemed * 10**18) // size + 1

    priced_quote = q2.quote_wsteth_two_hop_exact_out(
        ekubo,
        primary,
        size,
        ekubo_ticks=ekubo_ticks,
        v4_ticks=primary_ticks,
        exchange_rate_wad=exchange_rate_wad,
    )
    base_fee_wei = 2_500_000_000  # 2.5 gwei
    be = q2.compare_two_hop_gas_breakeven(
        priced_quote,
        base_fee_wei=base_fee_wei,
        atomic_gas_used=250_000,
        competitor_gas_used=530_000,
    )
    _assert_no_floats(be)
    assert be["atomic_gas_used"] == 250_000
    assert be["competitor_gas_used"] == 530_000
    assert be["atomic_gas_cost_wei"] == 250_000 * base_fee_wei == 625_000_000_000_000
    assert be["competitor_gas_cost_wei"] == 530_000 * base_fee_wei == 1_325_000_000_000_000
    assert be["gas_savings_wei"] == 280_000 * base_fee_wei == 700_000_000_000_000
    assert be["atomic_breakeven_spread_bps"] < be["competitor_breakeven_spread_bps"]
    assert be["atomic_profitable"] is True
    assert be["competitor_profitable"] is False
    assert be["atomic_net_before_bribe_wei"] > 0 > be["competitor_net_before_bribe_wei"]
    assert be["counts_toward_direct_5bps_gate"] is False
    assert be["execution_eligible"] is False
    assert be["release_permitted"] is False
    assert be["promotion_evaluated"] is False


# ---------------------------------------------------------------------------
# Sealed two-hop ladder, frozen curve replay, and 3-leg fill comparison
# ---------------------------------------------------------------------------


def test_ladder_frozen_curve_and_compare_to_verified_wsteth_attribution() -> None:
    ekubo = _mainnet_ekubo_state()
    primary = _mainnet_v4_primary_state()
    secondary = _mainnet_v4_secondary_state()
    ekubo_ticks = _ekubo_ticks_deep(ekubo)
    primary_ticks = _v4_primary_ticks_deep()
    secondary_ticks = _v4_secondary_ticks_deep()

    plan = q2.wsteth_two_hop_ladder_plan(10**17, STANDARD_SIZES_WEI, max_ticks_per_pool=8)
    assert plan["schema"] == q2.WSTETH_TWO_HOP_PLAN_SCHEMA
    assert plan["counts_toward_direct_5bps_gate"] is False
    assert plan["execution_eligible"] is False
    assert plan["release_permitted"] is False
    assert plan["promotion_evaluated"] is False

    ladder = q2.build_wsteth_two_hop_ladder(
        ekubo,
        [primary, secondary],
        plan,
        ekubo_ticks=ekubo_ticks,
        v4_ticks_by_pool={
            q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: primary_ticks,
            q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: secondary_ticks,
        },
    )
    _assert_no_floats(ladder)
    assert ladder["schema"] == q2.WSTETH_TWO_HOP_LADDER_SCHEMA
    assert ladder["plan_sha256"] == plan["plan_sha256"]
    assert ladder["counts_toward_direct_5bps_gate"] is False
    assert ladder["execution_eligible"] is False
    assert ladder["release_permitted"] is False
    assert ladder["promotion_evaluated"] is False

    # JSON round-trip frozen ladder before replaying curves or comparing fills.
    frozen_ladder = json.loads(canonical_json(ladder))
    p_curve = frozen_ladder["leg2_curves"][q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID]
    assert p_curve is not None
    depth_limit = p_curve["two_hop_depth_limit"]
    assert depth_limit is not None
    limit_wei = int(depth_limit["reth_out_wei"])
    assert int(depth_limit["next_reth_out_wei"]) == limit_wei + 1
    assert depth_limit["next_status"] == q2.MULTITICK_BOUNDARY_STATUS
    assert depth_limit["next_failed_leg"] in ("leg1", "leg2")

    # Verify 0-wei agreement between frozen curve replay and live two-hop quoting on off-rung sizes.
    for probe in (750_000_000_000_000_000, 4_250_000_000_000_000_000, limit_wei - 1, limit_wei):
        live = q2.quote_wsteth_two_hop_exact_out(
            ekubo, primary, probe, ekubo_ticks=ekubo_ticks, v4_ticks=primary_ticks
        )
        assert live["status"] == "quoted"
        fw, fe = q2.evaluate_frozen_two_hop_curve(
            q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
            frozen_ladder["leg1_curve"],
            p_curve,
            probe,
        )
        assert (fw, fe) == (live["wsteth_intermediate_wei"], live["eth_in_wei"])

    # 1. Exact fixed-rung WstethTwoHopAttribution (1.0 rETH via primary 0xf24af07c) -> 0 bps!
    quote_1 = q2.quote_wsteth_two_hop_exact_out(
        ekubo, primary, 10**18, ekubo_ticks=ekubo_ticks, v4_ticks=primary_ticks
    )
    receipt_exact = _wsteth_two_hop_receipt(
        tx_n=101,
        eth_in_wei=quote_1["eth_in_wei"],
        wsteth_wei=quote_1["wsteth_intermediate_wei"],
        reth_wei=10**18,
        eth_redeemed_wei=1_172_000_000_000_000_000,
        ekubo_pool_id=q2.EKUBO_ETH_WSTETH_POOL_ID,
        univ4_pool_id=q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
    )
    attr_exact = decode_wsteth_two_hop_burn_receipt(receipt_exact)
    assert attr_exact.route_class == ROUTE_CLASS_WSTETH_TWO_HOP
    assert attr_exact.conservation_verified is True

    cmp_single = q2.compare_wsteth_two_hop_quote_to_fill(quote_1, attr_exact)
    cmp_ladder = q2.compare_wsteth_two_hop_quote_to_fill(
        frozen_ladder, attr_exact, expected_plan_sha256=plan["plan_sha256"]
    )
    for cmp_res, expected_src in (
        (cmp_single, "single_quote"),
        (cmp_ladder, "preissued_ladder_level"),
    ):
        _assert_no_floats(cmp_res)
        assert cmp_res["status"] == "matched"
        assert cmp_res["quote_source"] == expected_src
        assert cmp_res["leg2_wsteth_in_error_bps"] == {"numerator": "0", "denominator": "1"}
        assert cmp_res["leg1_eth_in_error_bps"] == {"numerator": "0", "denominator": "1"}
        assert cmp_res["leg1_eth_per_wsteth_error_bps"] == {"numerator": "0", "denominator": "1"}
        assert cmp_res["end_to_end_eth_per_reth_error_bps"] == {
            "numerator": "0",
            "denominator": "1",
        }
        assert cmp_res["counts_toward_direct_5bps_gate"] is False
        assert cmp_res["execution_eligible"] is False
        assert cmp_res["release_permitted"] is False
        assert cmp_res["promotion_evaluated"] is False

    # 2. Off-rung fill with realistic slippage on BOTH legs -> exact Fraction error bps on 3 legs!
    off_size = 1_350_000_000_000_000_000
    live_off = q2.quote_wsteth_two_hop_exact_out(
        ekubo, primary, off_size, ekubo_ticks=ekubo_ticks, v4_ticks=primary_ticks
    )
    real_w = live_off["wsteth_intermediate_wei"] + 250_000_000_000_000  # ~2 bps worse Leg 2
    real_e = live_off["eth_in_wei"] + 500_000_000_000_000  # ~3.2 bps worse total ETH
    attr_off = decode_wsteth_two_hop_burn_receipt(
        _wsteth_two_hop_receipt(
            tx_n=102,
            eth_in_wei=real_e,
            wsteth_wei=real_w,
            reth_wei=off_size,
            eth_redeemed_wei=1_585_000_000_000_000_000,
            ekubo_pool_id=q2.EKUBO_ETH_WSTETH_POOL_ID,
            univ4_pool_id=q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
        )
    )
    cmp_off = q2.compare_wsteth_two_hop_quote_to_fill(frozen_ladder, attr_off)
    assert cmp_off["status"] == "curve_paired"
    assert cmp_off["quote_source"] == "frozen_ladder_curve"
    assert cmp_off["upper_kind"] == "level"
    exp_leg2_frac = Fraction(abs(live_off["wsteth_intermediate_wei"] - real_w) * 10_000, real_w)
    exp_leg1_frac = Fraction(abs(live_off["eth_in_wei"] - real_e) * 10_000, real_e)
    q_rate = Fraction(live_off["eth_in_wei"], live_off["wsteth_intermediate_wei"])
    r_rate = Fraction(real_e, real_w)
    exp_leg1_rate_frac = abs(q_rate - r_rate) * 10_000 / r_rate
    assert cmp_off["leg2_wsteth_in_error_bps"] == {
        "numerator": str(exp_leg2_frac.numerator),
        "denominator": str(exp_leg2_frac.denominator),
    }
    assert cmp_off["leg1_eth_in_error_bps"] == {
        "numerator": str(exp_leg1_frac.numerator),
        "denominator": str(exp_leg1_frac.denominator),
    }
    assert cmp_off["leg1_eth_per_wsteth_error_bps"] == {
        "numerator": str(exp_leg1_rate_frac.numerator),
        "denominator": str(exp_leg1_rate_frac.denominator),
    }
    assert cmp_off["end_to_end_eth_per_reth_error_bps"] == {
        "numerator": str(exp_leg1_frac.numerator),
        "denominator": str(exp_leg1_frac.denominator),
    }
    assert cmp_off["counts_toward_direct_5bps_gate"] is False

    # 3. Fill beyond depth limit -> unpriced (never extrapolated) + secondary pool fill supported!
    attr_beyond = decode_wsteth_two_hop_burn_receipt(
        _wsteth_two_hop_receipt(
            tx_n=103,
            eth_in_wei=int(depth_limit["eth_in_wei"]) + 10**15,
            wsteth_wei=int(depth_limit["wsteth_intermediate_wei"]) + 10**15,
            reth_wei=limit_wei + 1,
            eth_redeemed_wei=int(depth_limit["eth_in_wei"]) + 2 * 10**15,
            ekubo_pool_id=q2.EKUBO_ETH_WSTETH_POOL_ID,
            univ4_pool_id=q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
        )
    )
    cmp_beyond = q2.compare_wsteth_two_hop_quote_to_fill(frozen_ladder, attr_beyond)
    assert cmp_beyond["status"] == "unpriced"
    assert cmp_beyond["depth_status"] == q2.MULTITICK_BOUNDARY_STATUS
    assert cmp_beyond["counts_toward_direct_5bps_gate"] is False

    # 4. Also verify best-pool selection dict comparison on secondary pool (0x5a28ed79)!
    sel_sec = q2.select_best_wsteth_two_hop_quote(
        ekubo,
        [primary, secondary],
        10**18,
        ekubo_ticks=ekubo_ticks,
        v4_ticks_by_pool={
            q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: primary_ticks,
            q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: secondary_ticks,
        },
    )
    sec_q = sel_sec["pool_quotes"][q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID]
    attr_sec = decode_wsteth_two_hop_burn_receipt(
        _wsteth_two_hop_receipt(
            tx_n=104,
            eth_in_wei=sec_q["eth_in_wei"],
            wsteth_wei=sec_q["wsteth_intermediate_wei"],
            reth_wei=10**18,
            eth_redeemed_wei=1_172_000_000_000_000_000,
            ekubo_pool_id=q2.EKUBO_ETH_WSTETH_POOL_ID,
            univ4_pool_id=q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
        )
    )
    cmp_sec = q2.compare_wsteth_two_hop_quote_to_fill(sel_sec, attr_sec)
    assert cmp_sec["status"] == "matched"
    assert cmp_sec["leg2_pool_id"] == q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID
    assert cmp_sec["end_to_end_eth_per_reth_error_bps"] == {"numerator": "0", "denominator": "1"}
    assert cmp_sec["counts_toward_direct_5bps_gate"] is False


# ---------------------------------------------------------------------------
# Fail-closed hostile input tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_val", [0, -1, True, False, 1.5, "100", 1 << 256])
def test_rejects_floats_bools_and_invalid_amounts(bad_val: Any) -> None:
    ekubo = _mainnet_ekubo_state()
    primary = _mainnet_v4_primary_state()
    with pytest.raises(ValueError):
        q2.quote_univ4_wsteth_reth_exact_out(primary, (), bad_val)
    with pytest.raises(ValueError):
        q2.quote_ekubo_eth_wsteth_exact_out(ekubo, (), bad_val)
    with pytest.raises(ValueError):
        q2.quote_wsteth_two_hop_exact_out(ekubo, primary, bad_val)


@pytest.mark.parametrize(
    ("overrides", "expected_status"),
    [
        ({"orientation": "eth_reth"}, "pool_identity_mismatch"),
        ({"orientation": "reth_wsteth"}, "pool_identity_mismatch"),
        ({"currency0": RETH_TOKEN, "currency1": WSTETH_TOKEN}, "pool_identity_mismatch"),
        ({"hooks": WSTETH_TOKEN}, "pool_identity_mismatch"),
        ({"pool_id": "0x" + "11" * 32}, "unknown_pool"),
        ({"usable": False}, "pool_unusable"),
        ({"usable": 1}, "pool_unusable"),
        ({"status": "stale"}, "pool_unusable"),
        ({"tick_spacing": 25}, "invalid_pool_state"),
        ({"tick_spacing": 1.0}, "invalid_pool_state"),
        ({"liquidity": True}, "invalid_pool_state"),
        ({"liquidity": 123.5}, "invalid_pool_state"),
        ({"protocol_fee": 1_001}, "invalid_protocol_fee"),
        ({"protocol_fee": 1_001 << 12}, "invalid_protocol_fee"),
        ({"swap_fee_pips": 999}, "invalid_pool_state"),
        ({"tick": 655}, "tick_price_mismatch"),
    ],
)
def test_fail_closed_hostile_v4_pool_states(
    overrides: dict[str, Any], expected_status: str
) -> None:
    bad_v4 = _mainnet_v4_primary_state(**overrides)
    res = q2.quote_univ4_wsteth_reth_exact_out(bad_v4, (), 10**16)
    assert res["status"] == expected_status
    assert res["wsteth_in_wei"] is None
    assert res["counts_toward_direct_5bps_gate"] is False
    assert res["execution_eligible"] is False


@pytest.mark.parametrize(
    ("overrides", "expected_status"),
    [
        ({"orientation": "eth_reth"}, "pool_identity_mismatch"),
        ({"orientation": "wsteth_eth"}, "pool_identity_mismatch"),
        ({"token0": WSTETH_TOKEN, "token1": ZERO_ADDRESS}, "pool_identity_mismatch"),
        ({"pool_config": "0x" + "00" * 32}, "pool_identity_mismatch"),
        ({"pool_id": "0x" + "22" * 32}, "unknown_pool"),
        ({"tick_spacing": 1_000}, "invalid_pool_state"),
        ({"fee_u64": 9_223_372_036_854_775}, "invalid_pool_state"),
        ({"liquidity": 1.5}, "invalid_pool_state"),
        ({"liquidity": False}, "invalid_pool_state"),
        ({"fixed_sqrt_ratio_x128": _EKUBO_FIXED + 1}, "invalid_pool_state"),
        ({"tick": _EKUBO_TICK + 1}, "tick_price_mismatch"),
    ],
)
def test_fail_closed_hostile_ekubo_pool_states(
    overrides: dict[str, Any], expected_status: str
) -> None:
    bad_ekubo = _mainnet_ekubo_state(**overrides)
    res = q2.quote_ekubo_eth_wsteth_exact_out(bad_ekubo, (), 10**16)
    assert res["status"] == expected_status
    assert res["eth_in_wei"] is None


def test_fail_closed_non_aligned_out_of_order_non_contiguous_and_cliff_ticks() -> None:
    secondary = _mainnet_v4_secondary_state()
    ekubo = _mainnet_ekubo_state()

    # Non-aligned v4 tick (spacing = 25)
    assert (
        q2.quote_univ4_wsteth_reth_exact_out(
            secondary, [TickLiquidityDelta(tick=651, liquidity_net=0)], 10**16
        )["status"]
        == "non_aligned_tick"
    )
    # Out-of-order v4 ticks (ascending instead of descending)
    assert (
        q2.quote_univ4_wsteth_reth_exact_out(
            secondary,
            [
                TickLiquidityDelta(tick=625, liquidity_net=0),
                TickLiquidityDelta(tick=650, liquidity_net=0),
            ],
            10**16,
        )["status"]
        == "out_of_order_ticks"
    )
    # Invalid negative cumulative liquidity transition on v4
    assert (
        q2.quote_univ4_wsteth_reth_exact_out(
            secondary,
            [TickLiquidityDelta(tick=650, liquidity_net=_SECONDARY_LIQ + 1)],
            1,
        )["status"]
        == "invalid_liquidity_transition"
    )
    # Float / bool tick fields fail closed
    assert (
        q2.quote_univ4_wsteth_reth_exact_out(secondary, [{"tick": 650.0, "liquidity_net": 0}], 1)[
            "status"
        ]
        == "invalid_tick_data"
    )
    assert (
        q2.quote_univ4_wsteth_reth_exact_out(secondary, [{"tick": 650, "liquidity_net": True}], 1)[
            "status"
        ]
        == "invalid_tick_data"
    )

    # Non-contiguous Ekubo ticks (skipping active_lower - 100) fail closed!
    active_lower = (_EKUBO_TICK // 100) * 100
    assert (
        q2.quote_ekubo_eth_wsteth_exact_out(
            ekubo,
            [
                {"tick": active_lower, "liquidity_net": 0},
                {"tick": active_lower - 200, "liquidity_net": 0},
            ],
            1,
        )["status"]
        == "non_contiguous_ticks"
    )
    # Non-aligned Ekubo tick
    assert (
        q2.quote_ekubo_eth_wsteth_exact_out(
            ekubo, [{"tick": active_lower - 50, "liquidity_net": 0}], 1
        )["status"]
        == "non_aligned_tick"
    )
    # Ekubo liquidity cliff: drops to L = 0 at active_lower -> exact cap succeeds, +1 fails closed.
    ek_cap = (
        _EKUBO_LIQ * (_EKUBO_FIXED - ekubo_tick_to_fixed_sqrt_ratio_x128(active_lower))
    ) >> 128
    cliff = [
        {"tick": active_lower, "liquidity_net": _EKUBO_LIQ},
        {"tick": active_lower - 100, "liquidity_net": 0},
    ]
    assert q2.quote_ekubo_eth_wsteth_exact_out(ekubo, cliff, ek_cap)["status"] == "quoted"
    assert (
        q2.quote_ekubo_eth_wsteth_exact_out(ekubo, cliff, ek_cap + 1)["status"]
        == q2.MULTITICK_BOUNDARY_STATUS
    )


@pytest.mark.parametrize(
    "tamper_kind",
    [
        "tampered_ladder_sha256",
        "execution_eligible_true",
        "release_permitted_true",
        "promotion_evaluated_true",
        "counts_toward_gate_true",
        "bad_schema",
        "bad_plan_sha256",
        "tampered_leg1_segment_fee",
        "tampered_leg2_segment_price",
        "shrunk_depth_limit",
    ],
)
def test_tampered_ladder_and_unauthorized_flags_fail_closed(tamper_kind: str) -> None:
    ekubo = _mainnet_ekubo_state()
    primary = _mainnet_v4_primary_state()
    secondary = _mainnet_v4_secondary_state()
    ekubo_ticks = _ekubo_ticks_deep(ekubo)
    primary_ticks = _v4_primary_ticks_deep()

    plan = q2.wsteth_two_hop_ladder_plan(10**17, STANDARD_SIZES_WEI, max_ticks_per_pool=8)
    ladder = q2.build_wsteth_two_hop_ladder(
        ekubo,
        [primary, secondary],
        plan,
        ekubo_ticks=ekubo_ticks,
        v4_ticks_by_pool={q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: primary_ticks},
    )
    quote_1 = q2.quote_wsteth_two_hop_exact_out(
        ekubo, primary, 10**18, ekubo_ticks=ekubo_ticks, v4_ticks=primary_ticks
    )
    attr = decode_wsteth_two_hop_burn_receipt(
        _wsteth_two_hop_receipt(
            tx_n=200,
            eth_in_wei=quote_1["eth_in_wei"],
            wsteth_wei=quote_1["wsteth_intermediate_wei"],
            reth_wei=10**18,
            eth_redeemed_wei=1_172_000_000_000_000_000,
            ekubo_pool_id=q2.EKUBO_ETH_WSTETH_POOL_ID,
            univ4_pool_id=q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
        )
    )

    tampered = copy.deepcopy(ladder)
    p_curve = tampered["leg2_curves"][q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID]
    if tamper_kind == "tampered_ladder_sha256":
        tampered["ladder_sha256"] = "00" * 32
    else:
        if tamper_kind == "execution_eligible_true":
            tampered["execution_eligible"] = True
        elif tamper_kind == "release_permitted_true":
            tampered["release_permitted"] = True
        elif tamper_kind == "promotion_evaluated_true":
            tampered["promotion_evaluated"] = True
        elif tamper_kind == "counts_toward_gate_true":
            tampered["counts_toward_direct_5bps_gate"] = True
        elif tamper_kind == "bad_schema":
            tampered["schema"] = "reth_wsteth_two_hop_ladder.v999"
        elif tamper_kind == "bad_plan_sha256":
            tampered["plan_sha256"] = "11" * 32
        elif tamper_kind == "tampered_leg1_segment_fee":
            tampered["leg1_curve"]["segments"][0]["fee_num"] = "12345"
        elif tamper_kind == "tampered_leg2_segment_price":
            p_curve["segments"][1]["sqrt_price_start"] = str(
                int(p_curve["segments"][1]["sqrt_price_start"]) + 1
            )
        elif tamper_kind == "shrunk_depth_limit":
            # Shrink depth limit to an interior size inside the ladder whose +1 wei is NOT a cliff!
            upper_val = int(p_curve["upper_reth_wei"])
            interior = upper_val + 10**16
            live_int = q2.quote_wsteth_two_hop_exact_out(
                ekubo, primary, interior, ekubo_ticks=ekubo_ticks, v4_ticks=primary_ticks
            )
            assert live_int["status"] == "quoted"
            p_curve["two_hop_depth_limit"] = {
                "reth_out_wei": str(interior),
                "wsteth_intermediate_wei": str(live_int["wsteth_intermediate_wei"]),
                "eth_in_wei": str(live_int["eth_in_wei"]),
                "next_reth_out_wei": str(interior + 1),
                "next_status": q2.MULTITICK_BOUNDARY_STATUS,
                "next_failed_leg": "leg2",
            }
        tampered = _reseal_ladder(tampered)

    # Probe an off-rung size inside the depth_limit bracket when testing shrunk_depth_limit.
    if tamper_kind == "shrunk_depth_limit":
        upper_val = int(
            ladder["leg2_curves"][q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID]["upper_reth_wei"]
        )
        probe_size = upper_val + 5 * 10**15
        live_probe = q2.quote_wsteth_two_hop_exact_out(
            ekubo, primary, probe_size, ekubo_ticks=ekubo_ticks, v4_ticks=primary_ticks
        )
        attr = decode_wsteth_two_hop_burn_receipt(
            _wsteth_two_hop_receipt(
                tx_n=201,
                eth_in_wei=live_probe["eth_in_wei"],
                wsteth_wei=live_probe["wsteth_intermediate_wei"],
                reth_wei=probe_size,
                eth_redeemed_wei=live_probe["eth_in_wei"] + 10**16,
                ekubo_pool_id=q2.EKUBO_ETH_WSTETH_POOL_ID,
                univ4_pool_id=q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
            )
        )

    with pytest.raises(ValueError):
        q2.compare_wsteth_two_hop_quote_to_fill(tampered, attr)

    # Also reject unauthorized execution_eligible=True directly on a single quote record!
    bad_single = dict(quote_1, execution_eligible=True)
    with pytest.raises(ValueError, match="unauthorized authority flag"):
        q2.compare_wsteth_two_hop_quote_to_fill(bad_single, attr)

    # Reject unauthorized execution_eligible=True on a ladder plan!
    bad_plan = copy.deepcopy(plan)
    bad_plan["execution_eligible"] = True
    bad_plan.pop("plan_sha256")
    bad_plan["plan_sha256"] = sha256_hex(canonical_json(bad_plan))
    with pytest.raises(ValueError):
        q2.build_wsteth_two_hop_ladder(ekubo, [primary], bad_plan)

    # Reject unverified conservation attribution!
    reverted_receipt = _wsteth_two_hop_receipt(
        tx_n=202,
        ekubo_pool_id=q2.EKUBO_ETH_WSTETH_POOL_ID,
        univ4_pool_id=q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
    )
    reverted_receipt["status"] = "0x0"
    unverified_attr = decode_wsteth_two_hop_burn_receipt(reverted_receipt)
    with pytest.raises(ValueError, match="verified wsteth_two_hop"):
        q2.compare_wsteth_two_hop_quote_to_fill(quote_1, unverified_attr)


@pytest.mark.parametrize(
    ("probe", "sizes", "max_ticks"),
    [
        (0, (1, 2), 8),
        (True, (1, 2), 8),
        (1.0, (1, 2), 8),
        (1, (2,), 8),
        (1, (5, 2), 8),
        (1, (1, True), 8),
        (1, (1, 2.5), 8),
        (1, (1, 2), 0),
        (1, (1, 2), 65),
        (1, (1, 2), True),
    ],
)
def test_plan_rejects_hostile_inputs(probe: Any, sizes: Any, max_ticks: Any) -> None:
    with pytest.raises(ValueError):
        q2.wsteth_two_hop_ladder_plan(probe, sizes, max_ticks_per_pool=max_ticks)


def test_corrupt_ekubo_state_is_not_masked_by_leg2_boundary_and_helpers_fail_closed() -> None:
    bad_ekubo = _mainnet_ekubo_state(orientation="eth_reth")
    primary = _mainnet_v4_primary_state()
    # 5.0 rETH exceeds primary active tick (~3.881 rETH), yet corrupt Ekubo MUST surface!
    res = q2.quote_wsteth_two_hop_exact_out(bad_ekubo, primary, 5 * 10**18)
    assert res["status"] == "pool_identity_mismatch"
    assert res["failed_leg"] == "leg1"
    assert res["eth_in_wei"] is None

    # Pool-ID helpers reject reversed token ordering.
    with pytest.raises(ValueError, match="token0 < token1"):
        q2.compute_ekubo_pool_id(WSTETH_TOKEN, ZERO_ADDRESS, q2.EKUBO_ETH_WSTETH_POOL_CONFIG)
    with pytest.raises(ValueError, match="currency0 < currency1"):
        q2.compute_univ4_pool_id(RETH_TOKEN, WSTETH_TOKEN, 100, 1, ZERO_ADDRESS)

    # Gas break-even fails closed on unauthorized flag, float base fee, or missing gross_spread_wei.
    good_quote = q2.quote_wsteth_two_hop_exact_out(
        _mainnet_ekubo_state(), primary, 10**17, exchange_rate_wad=1_170_000_000_000_000_000
    )
    with pytest.raises(ValueError, match="unauthorized authority flag"):
        q2.compare_two_hop_gas_breakeven(
            dict(good_quote, execution_eligible=True), base_fee_wei=1_000_000_000
        )
    with pytest.raises(ValueError, match="strict int"):
        q2.compare_two_hop_gas_breakeven(good_quote, base_fee_wei=1.5)  # type: ignore[arg-type]
    no_rate_quote = q2.quote_wsteth_two_hop_exact_out(_mainnet_ekubo_state(), primary, 10**17)
    with pytest.raises(ValueError, match="gross_spread_wei"):
        q2.compare_two_hop_gas_breakeven(no_rate_quote, base_fee_wei=1_000_000_000)
