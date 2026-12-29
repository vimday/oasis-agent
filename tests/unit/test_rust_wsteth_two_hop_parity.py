"""Differential 0-wei parity, fail-closed, and release-latency tests for the compiled Rust
checked-U256/U512 ``ETH -> wstETH -> rETH`` two-hop multi-tick quoter
(``oasis_evaluate_wsteth_two_hop_json`` / ``FastpathBridge.evaluate_wsteth_two_hop``).
"""

import copy
import ctypes
import json
import statistics
import time
from collections.abc import Mapping, Sequence
from decimal import Decimal
from types import MappingProxyType
from typing import Any

import pydantic_core
import pytest

from oasis_agent.fastpath import reth_wsteth_quoter as q2
from oasis_agent.fastpath.bridge import (
    FastpathBridge,
    FastpathCallError,
    FastpathUnavailableError,
    _decode_wsteth_two_hop_compact,
    _decode_wsteth_two_hop_result,
    _sanitize_wsteth_two_hop_value,
)
from oasis_agent.fastpath.burn_competition import RETH_TOKEN
from oasis_agent.fastpath.cl_depth_quote import (
    WAD,
    calculate_univ4_swap_fee,
    ekubo_tick_to_fixed_sqrt_ratio_x128,
)
from oasis_agent.fastpath.ekubo_math import EKUBO_CORE, ekubo_to_fixed_x128
from oasis_agent.fastpath.reth_quote_ladder import STANDARD_SIZES_WEI
from oasis_agent.fastpath.reth_wsteth_hop import (
    ETH_IN_UNIT,
    RETH_AMOUNT_UNIT,
    UNIV4_POOL_MANAGER,
    WSTETH_AMOUNT_UNIT,
    WSTETH_TOKEN,
    ZERO_ADDRESS,
)
from oasis_agent.uniswap_v4.liquidity_math import amount1_delta, sqrt_price_at_tick

# Complete live Ethereum Mainnet block 26,725,708 snapshot (Wave 27 Aleph capture).
BLK_26725708_RATE_WAD = 1_178_627_113_708_307_255
BLK_26725708_BASE_FEE = 53_413_247
BLK_26725708_EKUBO_RAW = 37_507_896_968_367_369_079_062_658_470
BLK_26725708_EKUBO_FIXED = 304_098_396_362_563_123_369_168_418_422_101_377_024
BLK_26725708_EKUBO_TICK = -224_849
BLK_26725708_EKUBO_LIQ = 1_280_718_491_661_846_044_347_444

BLK_26725708_PRIM_SQRT = 82_344_928_861_601_755_522_932_526_453
BLK_26725708_PRIM_TICK = 771
BLK_26725708_PRIM_PROTO = 102_425  # zeroForOne = 25 pips -> swapFee = 125 pips
BLK_26725708_PRIM_LIQ = 22_736_421_999_769_337_835_184

BLK_26725708_SEC_SQRT = 82_381_538_302_586_703_777_898_095_756
BLK_26725708_SEC_TICK = 780
BLK_26725708_SEC_PROTO = 1_638_800  # zeroForOne = 400 pips -> swapFee = 2899 pips
BLK_26725708_SEC_LIQ = 6_439_470_205_406_877_788_495

# Observed Wave 23 mainnet slot0 snapshots & block 26,715,160 redemption rate.
W23_PRIM_SQRT = 81_864_668_802_076_715_727_670_314_381
W23_PRIM_TICK = 654
W23_PRIM_LIQ = 100_665_186_451_912_562_370_620
W23_SEC_SQRT = 81_878_401_383_083_203_901_138_180_977
W23_SEC_TICK = 658
W23_SEC_LIQ = 6_439_470_205_406_877_788_495
BLK_26715160_RATE_WAD = 1_178_558_141_180_771_321
BLK_26715160_BASE_FEE = 85_388_374


@pytest.fixture(scope="module")
def bridge() -> FastpathBridge:
    try:
        instance = FastpathBridge()
    except FastpathUnavailableError as exc:
        pytest.skip(f"liboasis_core shared library not built: {exc}")
    if instance._eval_wsteth_two_hop_fn is None:
        pytest.skip("liboasis_core is missing oasis_evaluate_wsteth_two_hop_json export")
    return instance


def _assert_no_floats(obj: object) -> None:
    if isinstance(obj, float):
        raise AssertionError(f"float leaked into payload: {obj!r}")
    if isinstance(obj, Mapping):
        for val in obj.values():
            _assert_no_floats(val)
    elif isinstance(obj, list | tuple):
        for item in obj:
            _assert_no_floats(item)


def _assert_locked_flags(record: Mapping[str, Any]) -> None:
    assert record["counts_toward_direct_5bps_gate"] is False
    assert record["execution_eligible"] is False
    assert record["release_permitted"] is False
    assert record["promotion_evaluated"] is False


def _blk_26725708_ekubo(**overrides: Any) -> dict[str, Any]:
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
        "sqrt_ratio_raw": BLK_26725708_EKUBO_RAW,
        "fixed_sqrt_ratio_x128": BLK_26725708_EKUBO_FIXED,
        "tick": BLK_26725708_EKUBO_TICK,
        "liquidity": BLK_26725708_EKUBO_LIQ,
        "usable": True,
        "status": "ok",
    }
    state.update(overrides)
    return state


def _blk_26725708_primary(**overrides: Any) -> dict[str, Any]:
    proto = overrides.get("protocol_fee", BLK_26725708_PRIM_PROTO)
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
        "token0": WSTETH_TOKEN,
        "token1": RETH_TOKEN,
        "hooks": ZERO_ADDRESS,
        "lp_fee_pips": q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
        "fee_pips": q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
        "protocol_fee": proto,
        "swap_fee_pips": swap_fee,
        "tick_spacing": q2.UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
        "sqrt_price_x96": BLK_26725708_PRIM_SQRT,
        "tick": BLK_26725708_PRIM_TICK,
        "liquidity": BLK_26725708_PRIM_LIQ,
        "usable": True,
        "status": "ok",
    }
    state.update(overrides)
    return state


def _blk_26725708_secondary(**overrides: Any) -> dict[str, Any]:
    proto = overrides.get("protocol_fee", BLK_26725708_SEC_PROTO)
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
        "token0": WSTETH_TOKEN,
        "token1": RETH_TOKEN,
        "hooks": ZERO_ADDRESS,
        "lp_fee_pips": q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
        "fee_pips": q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
        "protocol_fee": proto,
        "swap_fee_pips": swap_fee,
        "tick_spacing": q2.UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
        "sqrt_price_x96": BLK_26725708_SEC_SQRT,
        "tick": BLK_26725708_SEC_TICK,
        "liquidity": BLK_26725708_SEC_LIQ,
        "usable": True,
        "status": "ok",
    }
    state.update(overrides)
    return state


def _w23_primary(**overrides: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "sqrt_price_x96": W23_PRIM_SQRT,
        "tick": W23_PRIM_TICK,
        "liquidity": W23_PRIM_LIQ,
        **overrides,
    }
    return _blk_26725708_primary(**params)


def _w23_secondary(**overrides: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "sqrt_price_x96": W23_SEC_SQRT,
        "tick": W23_SEC_TICK,
        "liquidity": W23_SEC_LIQ,
        **overrides,
    }
    return _blk_26725708_secondary(**params)


def _ekubo_ticks_deep(ekubo_state: Mapping[str, Any]) -> list[dict[str, Any]]:
    l0 = int(ekubo_state["liquidity"])
    l1 = 1_400_000_000_000_000_000_000_000
    l2 = 1_800_000_000_000_000_000_000_000
    active_lower = (int(ekubo_state["tick"]) // 100) * 100
    return [
        {"tick": active_lower, "liquidity_net": l0 - l1, "initialized": True},
        {"tick": active_lower - 100, "liquidity_net": 0, "initialized": False},
        {"tick": active_lower - 200, "liquidity_net": l1 - l2, "initialized": True},
        {"tick": active_lower - 300, "liquidity_net": 0, "initialized": False},
        {"tick": active_lower - 400, "liquidity_net": l2, "initialized": True},
    ]


def _assert_pool_quote_parity(rust_q: Mapping[str, Any], py_q: Mapping[str, Any]) -> None:
    _assert_locked_flags(rust_q)
    assert rust_q["eth_in_unit"] == py_q["eth_in_unit"] == ETH_IN_UNIT
    assert (
        rust_q["wsteth_intermediate_unit"] == py_q["wsteth_intermediate_unit"] == WSTETH_AMOUNT_UNIT
    )
    assert rust_q["reth_out_unit"] == py_q["reth_out_unit"] == RETH_AMOUNT_UNIT
    assert rust_q["leg1_pool_id"] == py_q["leg1_pool_id"]
    assert rust_q["leg1_venue"] == py_q["leg1_venue"]
    assert rust_q["leg2_pool_id"] == py_q["leg2_pool_id"]
    assert rust_q["leg2_venue"] == py_q["leg2_venue"]
    assert rust_q["reth_out_wei"] == py_q["reth_out_wei"]
    assert rust_q["status"] == py_q["status"]
    assert rust_q["failed_leg"] == py_q["failed_leg"]
    assert rust_q["wsteth_intermediate_wei"] == py_q["wsteth_intermediate_wei"]
    assert rust_q["eth_in_wei"] == py_q["eth_in_wei"]

    if py_q["status"] in ("missing_pool", "duplicate_pool"):
        return

    for key in (
        "effective_eth_per_reth_wad",
        "leg1_ticks_crossed",
        "leg2_ticks_crossed",
        "total_ticks_crossed",
        "exchange_rate_wad",
        "eth_redeemed_wei",
        "gross_spread_wei",
        "gross_spread_bps",
        "gas_used",
        "base_fee_wei",
        "gas_cost_wei",
        "net_before_bribe_wei",
        "gas_share_of_gross_bps",
    ):
        assert rust_q[key] == py_q[key], f"mismatch on {key}: rust={rust_q[key]} py={py_q[key]}"

    for leg_key in ("leg1", "leg2"):
        r_leg = rust_q[leg_key]
        p_leg = py_q[leg_key]
        if p_leg is None:
            assert r_leg is None
        else:
            assert r_leg is not None
            _assert_locked_flags(r_leg)
            assert r_leg == p_leg, f"{leg_key} mismatch:\nrust={r_leg}\npy={p_leg}"


def _assert_batch_parity(
    bridge: FastpathBridge,
    *,
    ekubo_pool: Mapping[str, Any],
    v4_pools: Sequence[Mapping[str, Any]],
    sizes_wei: Sequence[int],
    ekubo_ticks: Sequence[Mapping[str, Any]] = (),
    v4_ticks_by_pool: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    max_ticks: int = 8,
    exchange_rate_wad: int | None = None,
    gas_used: int | None = None,
    base_fee_wei: int | None = None,
    atomic_gas_used: int | None = None,
    competitor_gas_used: int | None = None,
) -> dict[str, Any]:
    req: dict[str, Any] = {
        "ekubo_pool": dict(ekubo_pool),
        "v4_pools": [dict(p) for p in v4_pools],
        "reth_out_sizes_wei": list(sizes_wei),
        "ekubo_ticks": [dict(t) for t in ekubo_ticks],
        "v4_ticks_by_pool": (
            {}
            if v4_ticks_by_pool is None
            else {pid: [dict(t) for t in ticks] for pid, ticks in v4_ticks_by_pool.items()}
        ),
        "max_ticks": max_ticks,
    }
    if exchange_rate_wad is not None:
        req["exchange_rate_wad"] = exchange_rate_wad
    if gas_used is not None:
        req["gas_used"] = gas_used
    if base_fee_wei is not None:
        req["base_fee_wei"] = base_fee_wei
    if atomic_gas_used is not None:
        req["atomic_gas_used"] = atomic_gas_used
    if competitor_gas_used is not None:
        req["competitor_gas_used"] = competitor_gas_used

    rust_resp = bridge.evaluate_wsteth_two_hop(req)
    _assert_no_floats(rust_resp)
    _assert_locked_flags(rust_resp)
    assert rust_resp["schema"] == "oasis.rust-wsteth-two-hop-eval.v1"
    assert rust_resp["eth_in_unit"] == ETH_IN_UNIT
    assert rust_resp["wsteth_intermediate_unit"] == WSTETH_AMOUNT_UNIT
    assert rust_resp["reth_out_unit"] == RETH_AMOUNT_UNIT
    assert rust_resp["leg1_pool_id"] == q2.EKUBO_ETH_WSTETH_POOL_ID
    assert rust_resp["leg2_pool_ids"] == list(q2.CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS)
    assert len(rust_resp["results"]) == len(sizes_wei)

    for rust_sel, size in zip(rust_resp["results"], sizes_wei, strict=True):
        _assert_locked_flags(rust_sel)
        py_sel = q2.select_best_wsteth_two_hop_quote(
            ekubo_pool,
            v4_pools,
            size,
            ekubo_ticks=ekubo_ticks,
            v4_ticks_by_pool=v4_ticks_by_pool,
            max_ticks=max_ticks,
            exchange_rate_wad=exchange_rate_wad,
            gas_used=gas_used,
            base_fee_wei=base_fee_wei,
        )
        assert rust_sel["reth_out_wei"] == py_sel["reth_out_wei"] == size
        assert rust_sel["status"] == py_sel["status"]
        assert rust_sel["selected_v4_pool_id"] == py_sel["selected_v4_pool_id"]
        assert rust_sel["selected_v4_venue"] == py_sel["selected_v4_venue"]
        assert rust_sel["eth_in_wei"] == py_sel["eth_in_wei"]
        assert rust_sel["wsteth_intermediate_wei"] == py_sel["wsteth_intermediate_wei"]
        assert rust_sel["quoted_pool_count"] == py_sel["quoted_pool_count"]
        assert rust_sel["evaluated_pool_count"] == py_sel["evaluated_pool_count"] == 2
        assert set(rust_sel["pool_quotes"]) == set(py_sel["pool_quotes"])

        for pid in q2.CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS:
            _assert_pool_quote_parity(rust_sel["pool_quotes"][pid], py_sel["pool_quotes"][pid])

        if py_sel["selected_quote"] is None:
            assert rust_sel["selected_quote"] is None
            assert rust_sel["gas_breakeven"] is None
        else:
            assert rust_sel["selected_quote"] is not None
            _assert_pool_quote_parity(rust_sel["selected_quote"], py_sel["selected_quote"])
            if exchange_rate_wad is not None and base_fee_wei is not None:
                py_be = q2.compare_two_hop_gas_breakeven(
                    py_sel["selected_quote"],
                    base_fee_wei=base_fee_wei,
                    atomic_gas_used=(
                        q2.DEFAULT_ATOMIC_TWO_HOP_GAS
                        if atomic_gas_used is None
                        else atomic_gas_used
                    ),
                    competitor_gas_used=(
                        q2.DEFAULT_COMPETITOR_MEDIAN_GAS
                        if competitor_gas_used is None
                        else competitor_gas_used
                    ),
                )
                assert rust_sel["gas_breakeven"] == py_be
            else:
                assert rust_sel["gas_breakeven"] is None

    return rust_resp


def _call_raw_c_abi(bridge: FastpathBridge, raw_bytes: bytes | None) -> dict[str, Any]:
    raw_fn = bridge._eval_wsteth_two_hop_fn
    assert raw_fn is not None
    ptr = raw_fn(raw_bytes)
    assert ptr
    try:
        out_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
    finally:
        bridge._free_fn(ptr)
    assert out_bytes is not None
    decoded = json.loads(out_bytes.decode("utf-8"))
    assert isinstance(decoded, dict)
    _assert_no_floats(decoded)
    return decoded


# --------------------------------------------------------------------------- 1. Live mainnet parity


def test_live_mainnet_block_26725708_19size_ladder_zero_wei_parity(
    bridge: FastpathBridge,
) -> None:
    """0-wei differential parity across ALL 19 STANDARD_SIZES_WEI rungs on live block 26,725,708."""
    ekubo = _blk_26725708_ekubo()
    primary = _blk_26725708_primary()
    secondary = _blk_26725708_secondary()

    assert ekubo_to_fixed_x128(BLK_26725708_EKUBO_RAW) == BLK_26725708_EKUBO_FIXED

    resp = _assert_batch_parity(
        bridge,
        ekubo_pool=ekubo,
        v4_pools=[primary, secondary],
        sizes_wei=STANDARD_SIZES_WEI,
        exchange_rate_wad=BLK_26725708_RATE_WAD,
        gas_used=271_555,
        base_fee_wei=BLK_26725708_BASE_FEE,
        atomic_gas_used=271_555,
        competitor_gas_used=530_916,
    )

    by_size = {row["reth_out_wei"]: row for row in resp["results"]}
    # 0.001 rETH & 0.1 rETH: primary (1.25 bps) wins cleanly.
    assert by_size[10**15]["selected_v4_pool_id"] == q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID
    assert by_size[10**17]["selected_v4_pool_id"] == q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID
    assert by_size[10**17]["wsteth_intermediate_wei"] == 92_585_201_934_505_763
    assert by_size[10**17]["eth_in_wei"] == 115_934_837_770_908_812
    # 1.0 rETH: live mainnet depth-boundary fallback (primary exhausted -> secondary wins!).
    assert (
        by_size[10**18]["pool_quotes"][q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID]["status"]
        == q2.MULTITICK_BOUNDARY_STATUS
    )
    assert by_size[10**18]["selected_v4_pool_id"] == q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID
    assert by_size[10**18]["wsteth_intermediate_wei"] == 927_737_447_756_713_192
    assert by_size[10**18]["eth_in_wei"] == 1_161_710_151_682_273_311
    # 5.0 rETH: both single-tick pools hit multi_tick_boundary.
    assert by_size[5 * 10**18]["status"] == q2.MULTITICK_BOUNDARY_STATUS


# --------------------------------------------------------------------------- 2. Multi-tick parity


def test_multitick_word_boundary_gap_tick_and_deep_crossings_zero_wei_parity(
    bridge: FastpathBridge,
) -> None:
    """0-wei parity on 1-4 ticks, tick-512 word boundary, gap tick, and Ekubo multi-tick."""
    ekubo = _blk_26725708_ekubo()
    ekubo_ticks = _ekubo_ticks_deep(ekubo)

    # A. Wave 23 mainnet slot0 primary (1-4 ticks) + secondary (zero-liquidity gap [625, 650)).
    primary = _w23_primary()
    secondary = _w23_secondary()
    p_l0 = W23_PRIM_LIQ
    p_l1 = 85_000_000_000_000_000_000_000
    p_l2 = 120_000_000_000_000_000_000_000
    p_l3 = 90_000_000_000_000_000_000_000
    primary_ticks = [
        {"tick": 654, "liquidity_net": p_l0 - p_l1},
        {"tick": 653, "liquidity_net": p_l1 - p_l2},
        {"tick": 652, "liquidity_net": p_l2 - p_l3},
        {"tick": 650, "liquidity_net": p_l3},
    ]
    s_l0 = W23_SEC_LIQ
    s_l1 = 15_000_000_000_000_000_000_000
    s_l2 = 12_000_000_000_000_000_000_000
    secondary_ticks = [
        {"tick": 650, "liquidity_net": s_l0},  # zero-liquidity gap [625, 650)
        {"tick": 625, "liquidity_net": -s_l1},
        {"tick": 600, "liquidity_net": s_l1 - s_l2},
        {"tick": 550, "liquidity_net": s_l2},
    ]
    cap_p0 = amount1_delta(sqrt_price_at_tick(654), W23_PRIM_SQRT, p_l0, round_up=False)
    cap_p1 = amount1_delta(sqrt_price_at_tick(653), sqrt_price_at_tick(654), p_l1, round_up=False)
    cap_s0 = amount1_delta(sqrt_price_at_tick(650), W23_SEC_SQRT, s_l0, round_up=False)

    deep_sizes = (
        1,
        10**15,
        10**17,
        10**18,
        cap_p0 - 1,
        cap_p0,
        cap_p0 + 1,
        5 * 10**18,
        cap_p0 + cap_p1,
        cap_p0 + cap_p1 + 1,
        10 * 10**18,
        cap_s0 + 1,
        15 * 10**18,
        25 * 10**18,
    )
    deep_resp = _assert_batch_parity(
        bridge,
        ekubo_pool=ekubo,
        v4_pools=[primary, secondary],
        sizes_wei=deep_sizes,
        ekubo_ticks=ekubo_ticks,
        v4_ticks_by_pool={
            q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: primary_ticks,
            q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: secondary_ticks,
        },
        exchange_rate_wad=BLK_26715160_RATE_WAD,
        gas_used=271_555,
        base_fee_wei=BLK_26715160_BASE_FEE,
    )
    deep_by_size = {row["reth_out_wei"]: row for row in deep_resp["results"]}
    assert deep_by_size[10**17]["selected_quote"]["eth_redeemed_wei"] == 117_855_814_118_077_132
    assert deep_by_size[15 * 10**18]["selected_quote"]["leg2_ticks_crossed"] == 3
    assert (
        deep_by_size[cap_s0 + 1]["pool_quotes"][q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID][
            "leg2_ticks_crossed"
        ]
        == 2
    )

    # B. 256-tick TickBitmap word boundary around tick 512 on primary 0xf24af07c.
    wb_tick = 514
    wb_sqrt = (sqrt_price_at_tick(wb_tick) + sqrt_price_at_tick(wb_tick + 1)) // 2
    wb_l0 = 40_000_000_000_000_000_000_000
    wb_l1 = 90_000_000_000_000_000_000_000
    wb_primary = _w23_primary(tick=wb_tick, sqrt_price_x96=wb_sqrt, liquidity=wb_l0)
    cap_wb_word = amount1_delta(sqrt_price_at_tick(512), wb_sqrt, wb_l0, round_up=False)
    cap_wb_505 = cap_wb_word + amount1_delta(
        sqrt_price_at_tick(505), sqrt_price_at_tick(512), wb_l0, round_up=False
    )
    wb_resp = _assert_batch_parity(
        bridge,
        ekubo_pool=ekubo,
        v4_pools=[wb_primary],
        sizes_wei=(
            10**17,
            cap_wb_word - 1,
            cap_wb_word,
            cap_wb_word + 1,
            cap_wb_505,
            cap_wb_505 + 1,
        ),
        ekubo_ticks=ekubo_ticks,
        v4_ticks_by_pool={
            q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: [
                {"tick": 505, "liquidity_net": wb_l0 - wb_l1},
                {"tick": 500, "liquidity_net": wb_l1},
            ]
        },
    )
    assert wb_resp["results"][3]["selected_quote"]["leg2"]["ticks_crossed"] == 0
    assert wb_resp["results"][3]["selected_quote"]["leg2"]["segments_used"] == 2
    assert wb_resp["results"][5]["selected_quote"]["leg2"]["ticks_crossed"] == 1
    assert wb_resp["results"][5]["selected_quote"]["leg2"]["segments_used"] == 3

    # C. Starting exactly on initialized tick boundary 654 & high-L > Q96 rounding stress.
    hi_sqrt = sqrt_price_at_tick(654) + 777
    hi_l0 = (1 << 98) + 123_456_789
    hi_l1 = (1 << 97) + 987_654_321
    cap_hi_0 = amount1_delta(sqrt_price_at_tick(654), hi_sqrt, hi_l0, round_up=False)
    _assert_batch_parity(
        bridge,
        ekubo_pool=ekubo,
        v4_pools=[_w23_primary(tick=654, sqrt_price_x96=hi_sqrt, liquidity=hi_l0)],
        sizes_wei=(1, 2, 10**6, cap_hi_0 - 1, cap_hi_0, cap_hi_0 + 1),
        ekubo_ticks=ekubo_ticks,
        v4_ticks_by_pool={
            q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: [
                {"tick": 654, "liquidity_net": hi_l0 - hi_l1},
                {"tick": 653, "liquidity_net": hi_l1},
            ]
        },
    )
    _assert_batch_parity(
        bridge,
        ekubo_pool=ekubo,
        v4_pools=[
            _w23_primary(
                tick=654,
                sqrt_price_x96=sqrt_price_at_tick(654),
                liquidity=50_000_000_000_000_000_000_000,
            )
        ],
        sizes_wei=(1, 10**17, 10**18),
        ekubo_ticks=ekubo_ticks,
        v4_ticks_by_pool={
            q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: [
                {
                    "tick": 654,
                    "liquidity_net": 50_000_000_000_000_000_000_000
                    - 90_000_000_000_000_000_000_000,
                },
                {"tick": 653, "liquidity_net": 90_000_000_000_000_000_000_000},
            ]
        },
    )

    # D. Ekubo multi-tick crossing + Ekubo liquidity cliff (L drops to 0 at active_lower).
    low_l = 40_000_000_000_000_000_000_000  # ~40,000 L so 10 rETH crosses Ekubo ticks!
    low_ek = _blk_26725708_ekubo(liquidity=low_l)
    ek_lower = (BLK_26725708_EKUBO_TICK // 100) * 100
    ek_cap = (
        low_l * (BLK_26725708_EKUBO_FIXED - ekubo_tick_to_fixed_sqrt_ratio_x128(ek_lower))
    ) >> 128
    # Find rETH out near Ekubo multi-tick crossing and verify 0-wei parity!
    ek_resp = _assert_batch_parity(
        bridge,
        ekubo_pool=low_ek,
        v4_pools=[primary],
        sizes_wei=(10**17, 10**18, 5 * 10**18, 10 * 10**18),
        ekubo_ticks=[
            {"tick": ek_lower, "liquidity_net": low_l - 120_000_000_000_000_000_000_000},
            {"tick": ek_lower - 100, "liquidity_net": 0, "initialized": False},
            {"tick": ek_lower - 200, "liquidity_net": 120_000_000_000_000_000_000_000},
        ],
        v4_ticks_by_pool={q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: primary_ticks},
    )
    assert ek_cap > 0
    assert ek_resp["results"][3]["selected_quote"]["leg1_ticks_crossed"] >= 1
    assert ek_resp["results"][3]["selected_quote"]["leg2_ticks_crossed"] == 2


# --------------------------------------------------------------------------- 3. Fallback & edges


def test_depth_fallback_unusable_duplicate_negative_spread_and_tiebreak_parity(
    bridge: FastpathBridge,
) -> None:
    """0-wei parity on boundary fallback, duplicate/unusable pools, negative spread & tie-break."""
    ekubo = _blk_26725708_ekubo()
    ekubo_ticks = _ekubo_ticks_deep(ekubo)
    primary = _w23_primary()
    secondary = _w23_secondary()
    secondary_ticks = [
        {"tick": 650, "liquidity_net": W23_SEC_LIQ},
        {"tick": 625, "liquidity_net": -15_000_000_000_000_000_000_000},
        {"tick": 600, "liquidity_net": 3_000_000_000_000_000_000_000},
        {"tick": 550, "liquidity_net": 12_000_000_000_000_000_000_000},
    ]

    # 1. Primary exhausted (no deeper ticks -> ~3.881 rETH cap) -> secondary wins at 5.0 rETH!
    fb_resp = _assert_batch_parity(
        bridge,
        ekubo_pool=ekubo,
        v4_pools=[primary, secondary],
        sizes_wei=(1, 10**18, 5 * 10**18),
        ekubo_ticks=ekubo_ticks,
        v4_ticks_by_pool={q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: secondary_ticks},
        exchange_rate_wad=WAD,  # Intentionally low rate -> negative spread floor bps!
        gas_used=250_000,
        base_fee_wei=2_500_000_000,
    )
    # 1 wei tie-break -> secondary (0x5a28...) < primary (0xf24a...)
    assert fb_resp["results"][0]["selected_v4_pool_id"] == q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID
    # 1.0 rETH -> primary wins with negative gross spread bps!
    assert fb_resp["results"][1]["selected_v4_pool_id"] == q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID
    assert fb_resp["results"][1]["selected_quote"]["gross_spread_wei"] < 0
    assert fb_resp["results"][1]["selected_quote"]["gross_spread_bps"] < 0
    assert fb_resp["results"][1]["selected_quote"]["gas_share_of_gross_bps"] is None
    # 5.0 rETH -> primary hits multi_tick_boundary, secondary wins!
    assert fb_resp["results"][2]["selected_v4_pool_id"] == q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID
    assert (
        fb_resp["results"][2]["pool_quotes"][q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID]["status"]
        == q2.MULTITICK_BOUNDARY_STATUS
    )

    # 2. Primary unusable -> secondary wins!
    _assert_batch_parity(
        bridge,
        ekubo_pool=ekubo,
        v4_pools=[_w23_primary(usable=False), secondary],
        sizes_wei=(10**17,),
        ekubo_ticks=ekubo_ticks,
    )

    # 3. Duplicate primary pool -> primary gets duplicate_pool, secondary wins!
    dup_resp = _assert_batch_parity(
        bridge,
        ekubo_pool=ekubo,
        v4_pools=[primary, primary, secondary],
        sizes_wei=(10**17,),
        ekubo_ticks=ekubo_ticks,
    )
    assert (
        dup_resp["results"][0]["pool_quotes"][q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID]["status"]
        == "duplicate_pool"
    )
    assert dup_resp["results"][0]["selected_v4_pool_id"] == q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID

    # 4. Unusable Ekubo is NOT masked behind Leg 2 multi_tick_boundary.
    ek_bad_resp = _assert_batch_parity(
        bridge,
        ekubo_pool=_blk_26725708_ekubo(usable=False),
        v4_pools=[primary],
        sizes_wei=(5 * 10**18,),
    )
    assert (
        ek_bad_resp["results"][0]["pool_quotes"][q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID]["status"]
        == "pool_unusable"
    )
    assert (
        ek_bad_resp["results"][0]["pool_quotes"][q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID]["failed_leg"]
        == "leg1"
    )

    # 5. Leg 2 succeeds (including multi-tick) while Leg 1 fails (unusable & boundary),
    # plus partial optional metadata combos (rate without gas_used, gas_used without rate).
    ek_bad_quoted_l2 = _assert_batch_parity(
        bridge,
        ekubo_pool=_blk_26725708_ekubo(usable=False),
        v4_pools=[primary, secondary],
        sizes_wei=(10**17, 5 * 10**18),
        v4_ticks_by_pool={q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: secondary_ticks},
        exchange_rate_wad=BLK_26715160_RATE_WAD,
        gas_used=271_555,
        base_fee_wei=BLK_26715160_BASE_FEE,
    )
    assert (
        ek_bad_quoted_l2["results"][0]["pool_quotes"][q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID][
            "failed_leg"
        ]
        == "leg1"
    )
    assert (
        ek_bad_quoted_l2["results"][1]["pool_quotes"][q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID][
            "leg2_ticks_crossed"
        ]
        >= 1
    )

    # Ekubo liquidity cliff (Leg 2 succeeds, Leg 1 hits multi_tick_boundary).
    ek_cliff = _blk_26725708_ekubo(liquidity=1_000_000_000_000_000_000)
    ek_cliff_resp = _assert_batch_parity(
        bridge,
        ekubo_pool=ek_cliff,
        v4_pools=[primary, secondary],
        sizes_wei=(10**17, 10**18),
        ekubo_ticks=[
            {
                "tick": (BLK_26725708_EKUBO_TICK // 100) * 100,
                "liquidity_net": 1_000_000_000_000_000_000,
            }
        ],
    )
    assert (
        ek_cliff_resp["results"][1]["pool_quotes"][q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID]["status"]
        == q2.MULTITICK_BOUNDARY_STATUS
    )
    assert (
        ek_cliff_resp["results"][1]["pool_quotes"][q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID][
            "failed_leg"
        ]
        == "leg1"
    )

    # Metadata combos: (rate + base_fee without gas_used) and (gas_used + base_fee without rate).
    _assert_batch_parity(
        bridge,
        ekubo_pool=ekubo,
        v4_pools=[primary, secondary],
        sizes_wei=(10**17, 10**18),
        ekubo_ticks=ekubo_ticks,
        exchange_rate_wad=BLK_26715160_RATE_WAD,
        base_fee_wei=BLK_26715160_BASE_FEE,
    )
    _assert_batch_parity(
        bridge,
        ekubo_pool=ekubo,
        v4_pools=[primary, secondary],
        sizes_wei=(10**17, 10**18),
        ekubo_ticks=ekubo_ticks,
        gas_used=271_555,
        base_fee_wei=BLK_26715160_BASE_FEE,
    )


# --------------------------------------------------------------------------- 4. Fail-closed checks


def test_hostile_inputs_wrong_units_and_tampered_authority_flags_fail_closed(
    bridge: FastpathBridge,
) -> None:
    """Reject floats, bools, unknown fields, hostile ticks, bad pool IDs, wrong units & flags."""
    valid_req: dict[str, Any] = {
        "ekubo_pool": _blk_26725708_ekubo(),
        "v4_pools": [_blk_26725708_primary(), _blk_26725708_secondary()],
        "reth_out_sizes_wei": [10**17],
        "ekubo_ticks": [],
        "v4_ticks_by_pool": {},
        "max_ticks": 8,
        "exchange_rate_wad": BLK_26725708_RATE_WAD,
        "gas_used": 271_555,
        "base_fee_wei": BLK_26725708_BASE_FEE,
    }

    # 1. Python bridge sanitizer rejects floats, bools on numeric fields, Decimal, non-mappings.
    with pytest.raises(TypeError, match="float"):
        bridge.evaluate_wsteth_two_hop({**valid_req, "base_fee_wei": float("53413247.5")})
    with pytest.raises(TypeError, match="boolean"):
        bridge.evaluate_wsteth_two_hop({**valid_req, "gas_used": True})
    with pytest.raises(TypeError, match="boolean"):
        bridge.evaluate_wsteth_two_hop({**valid_req, "reth_out_sizes_wei": [True]})
    with pytest.raises(TypeError, match="boolean"):
        bridge.evaluate_wsteth_two_hop(
            {**valid_req, "ekubo_pool": {**valid_req["ekubo_pool"], "liquidity": False}}
        )
    with pytest.raises(TypeError):
        bridge.evaluate_wsteth_two_hop({**valid_req, "exchange_rate_wad": Decimal(WAD)})
    with pytest.raises(TypeError, match="mapping"):
        bridge.evaluate_wsteth_two_hop(["not", "a", "mapping"])  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="keys must be strings"):
        bridge.evaluate_wsteth_two_hop({**valid_req, 123: "bad_key"})  # type: ignore[dict-item]

    # MappingProxyType works and caller request dict is never mutated.
    proxy_resp = bridge.evaluate_wsteth_two_hop(MappingProxyType(valid_req))
    _assert_locked_flags(proxy_resp)
    assert isinstance(valid_req["exchange_rate_wad"], int)

    # 2. Rust kernel fails closed on hostile / malformed payloads.
    active_ek_lower = (BLK_26725708_EKUBO_TICK // 100) * 100
    reject_cases: list[dict[str, Any]] = [
        {**valid_req, "rogue_field": 1},
        {**valid_req, "reth_out_sizes_wei": []},
        {**valid_req, "reth_out_sizes_wei": [10**16] * 33},
        {**valid_req, "reth_out_sizes_wei": [0]},
        {**valid_req, "reth_out_sizes_wei": [-1]},
        {**valid_req, "reth_out_sizes_wei": [1 << 127]},
        {**valid_req, "max_ticks": 0},
        {**valid_req, "max_ticks": 65},
        {**valid_req, "exchange_rate_wad": 0},
        {**valid_req, "atomic_gas_used": 0},
        {**valid_req, "competitor_gas_used": 0},
        {**valid_req, "ekubo_pool": _blk_26725708_ekubo(pool_id="0x" + "22" * 32)},
        {**valid_req, "ekubo_pool": _blk_26725708_ekubo(orientation="eth_reth")},
        {**valid_req, "ekubo_pool": _blk_26725708_ekubo(fee_u64=9_223_372_036_854_775)},
        {**valid_req, "ekubo_pool": _blk_26725708_ekubo(tick=BLK_26725708_EKUBO_TICK + 1)},
        {**valid_req, "v4_pools": [_blk_26725708_primary(pool_id="0x" + "11" * 32)]},
        {**valid_req, "v4_pools": [_blk_26725708_primary(orientation="eth_reth")]},
        {**valid_req, "v4_pools": [_blk_26725708_primary(protocol_fee=1_001)]},
        {**valid_req, "v4_pools": [_blk_26725708_primary(protocol_fee=1_001 << 12)]},
        {**valid_req, "v4_pools": [_blk_26725708_primary(tick=BLK_26725708_PRIM_TICK + 1)]},
        {**valid_req, "v4_ticks_by_pool": {"0x" + "33" * 32: []}},
        {
            **valid_req,
            "v4_ticks_by_pool": {
                q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: [{"tick": 751, "liquidity_net": 0}]
            },
        },
        {
            **valid_req,
            "v4_ticks_by_pool": {
                q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: [
                    {"tick": 725, "liquidity_net": 0},
                    {"tick": 750, "liquidity_net": 0},
                ]
            },
        },
        {
            **valid_req,
            "ekubo_ticks": [
                {"tick": active_ek_lower, "liquidity_net": 0},
                {"tick": active_ek_lower - 200, "liquidity_net": 0},
            ],
        },
        {
            **valid_req,
            "v4_ticks_by_pool": {
                q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: [
                    {"tick": 775, "liquidity_net": BLK_26725708_SEC_LIQ + 1}
                ]
            },
        },
        {
            **valid_req,
            "v4_pools": [
                _blk_26725708_primary(),
                _blk_26725708_secondary(liquidity=(1 << 128) - 5),
            ],
            "v4_ticks_by_pool": {
                q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: [{"tick": 775, "liquidity_net": -10}]
            },
        },
    ]
    for bad_req in reject_cases:
        with pytest.raises(FastpathCallError):
            bridge.evaluate_wsteth_two_hop(bad_req)

    # 3. Raw C-ABI null / empty / malformed JSON / JSON float fail closed.
    for raw_in in (None, b"", b"{not json", b'{"ekubo_pool":{},"reth_out_sizes_wei":[1.5]}'):
        raw_resp = _call_raw_c_abi(bridge, raw_in)
        assert raw_resp["ok"] is False

    # 4. Response decoder rejects tampered authority flags, wrong units, bad schema, extra fields.
    encoded = json.dumps(
        {
            "ekubo_pool": {
                **valid_req["ekubo_pool"],
                "fee_u64": str(valid_req["ekubo_pool"]["fee_u64"]),
                "sqrt_ratio_raw": str(valid_req["ekubo_pool"]["sqrt_ratio_raw"]),
                "fixed_sqrt_ratio_x128": str(valid_req["ekubo_pool"]["fixed_sqrt_ratio_x128"]),
                "liquidity": str(valid_req["ekubo_pool"]["liquidity"]),
            },
            "v4_pools": [
                {
                    **p,
                    "sqrt_price_x96": str(p["sqrt_price_x96"]),
                    "liquidity": str(p["liquidity"]),
                }
                for p in valid_req["v4_pools"]
            ],
            "reth_out_sizes_wei": [str(10**17)],
            "exchange_rate_wad": str(BLK_26725708_RATE_WAD),
            "gas_used": 271_555,
            "base_fee_wei": str(BLK_26725708_BASE_FEE),
        }
    ).encode("utf-8")
    good_raw = _call_raw_c_abi(bridge, encoded)["result"]
    assert _decode_wsteth_two_hop_result(good_raw)["execution_eligible"] is False

    for flag in (
        "counts_toward_direct_5bps_gate",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
    ):
        with pytest.raises(FastpathCallError, match=flag):
            _decode_wsteth_two_hop_result({**good_raw, flag: True})
        tampered_nested = copy.deepcopy(good_raw)
        tampered_nested["results"][0]["selected_quote"]["leg2"][flag] = True
        with pytest.raises(FastpathCallError, match=flag):
            _decode_wsteth_two_hop_result(tampered_nested)
        tampered_be = copy.deepcopy(good_raw)
        tampered_be["results"][0]["gas_breakeven"][flag] = True
        with pytest.raises(FastpathCallError, match=flag):
            _decode_wsteth_two_hop_result(tampered_be)

    # Wrong unit tags fail closed!
    bad_unit_root = {**good_raw, "eth_in_unit": WSTETH_AMOUNT_UNIT}
    with pytest.raises(FastpathCallError, match="eth_in_unit"):
        _decode_wsteth_two_hop_result(bad_unit_root)
    bad_unit_leg2 = copy.deepcopy(good_raw)
    bad_unit_leg2["results"][0]["selected_quote"]["leg2"]["input_unit"] = ETH_IN_UNIT
    with pytest.raises(FastpathCallError, match="input_unit"):
        _decode_wsteth_two_hop_result(bad_unit_leg2)

    # Bad schema & unexpected extra key fail closed!
    with pytest.raises(FastpathCallError, match="schema"):
        _decode_wsteth_two_hop_result({**good_raw, "schema": "tampered.v1"})
    with pytest.raises(FastpathCallError, match="key mismatch"):
        _decode_wsteth_two_hop_result({**good_raw, "rogue": 1})

    # 4b. Compact wire decoder matches verbose bit-for-bit and rejects tampered payloads!
    with pytest.raises(FastpathCallError, match="compact_wire"):
        bridge.evaluate_wsteth_two_hop({**valid_req, "compact_wire": True})
    with pytest.raises(FastpathCallError, match="compact_wire"):
        bridge.evaluate_wsteth_two_hop({**valid_req, "compact_wire": False})

    compact_encoded = json.dumps(
        {
            "ekubo_pool": {
                **valid_req["ekubo_pool"],
                "fee_u64": str(valid_req["ekubo_pool"]["fee_u64"]),
                "sqrt_ratio_raw": str(valid_req["ekubo_pool"]["sqrt_ratio_raw"]),
                "fixed_sqrt_ratio_x128": str(valid_req["ekubo_pool"]["fixed_sqrt_ratio_x128"]),
                "liquidity": str(valid_req["ekubo_pool"]["liquidity"]),
            },
            "v4_pools": [
                {
                    **p,
                    "sqrt_price_x96": str(p["sqrt_price_x96"]),
                    "liquidity": str(p["liquidity"]),
                }
                for p in valid_req["v4_pools"]
            ],
            "reth_out_sizes_wei": [str(10**17)],
            "exchange_rate_wad": str(BLK_26725708_RATE_WAD),
            "gas_used": 271_555,
            "base_fee_wei": str(BLK_26725708_BASE_FEE),
            "compact_wire": True,
        }
    ).encode("utf-8")
    good_compact = _call_raw_c_abi(bridge, compact_encoded)["result"]
    assert _decode_wsteth_two_hop_compact(good_compact) == _decode_wsteth_two_hop_result(good_raw)

    for flag in (
        "counts_toward_direct_5bps_gate",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
    ):
        with pytest.raises(FastpathCallError, match=flag):
            _decode_wsteth_two_hop_compact({**good_compact, flag: True})
    with pytest.raises(FastpathCallError, match="eth_in_unit"):
        _decode_wsteth_two_hop_compact({**good_compact, "eth_in_unit": WSTETH_AMOUNT_UNIT})
    with pytest.raises(FastpathCallError, match="schema"):
        _decode_wsteth_two_hop_compact({**good_compact, "schema": "tampered.compact.v1"})
    with pytest.raises(FastpathCallError, match="key mismatch"):
        _decode_wsteth_two_hop_compact({**good_compact, "rogue": 1})

    bad_compact_row = copy.deepcopy(good_compact)
    bad_compact_row["rows"][0][0] = "0100"
    with pytest.raises(FastpathCallError, match="unsigned integer string"):
        _decode_wsteth_two_hop_compact(bad_compact_row)

    bad_compact_bool = copy.deepcopy(good_compact)
    bad_compact_bool["rows"][0][2] = True
    with pytest.raises(FastpathCallError, match="quoted_pool_count"):
        _decode_wsteth_two_hop_compact(bad_compact_bool)

    bad_compact_float = copy.deepcopy(good_compact)
    bad_compact_float["rows"][0][5][7] = 1.5
    with pytest.raises(FastpathCallError, match="leg int check"):
        _decode_wsteth_two_hop_compact(bad_compact_float)

    # 5. Missing optional C-ABI symbol fails closed cleanly.
    saved = bridge._eval_wsteth_two_hop_fn
    try:
        bridge._eval_wsteth_two_hop_fn = None
        with pytest.raises(FastpathCallError, match="oasis_evaluate_wsteth_two_hop_json"):
            bridge.evaluate_wsteth_two_hop(valid_req)
    finally:
        bridge._eval_wsteth_two_hop_fn = saved


# --------------------------------------------------------------------------- 5. Release latency


def test_wsteth_two_hop_19size_ladder_release_latency_under_2ms(
    bridge: FastpathBridge,
) -> None:
    """Verify single-FFI 19-size multi-tick ladder evaluation runs < 2.0 ms p50 in release."""
    if "release" not in bridge.lib_path.parts:
        pytest.skip(f"release binary required for latency assertion; loaded {bridge.lib_path}")

    ekubo = _blk_26725708_ekubo()
    primary = _blk_26725708_primary()
    secondary = _blk_26725708_secondary()
    p_l0 = BLK_26725708_PRIM_LIQ
    p_l1 = 80_000_000_000_000_000_000_000
    p_l2 = 120_000_000_000_000_000_000_000
    s_l0 = BLK_26725708_SEC_LIQ
    s_l1 = 15_000_000_000_000_000_000_000

    req: dict[str, Any] = {
        "ekubo_pool": ekubo,
        "v4_pools": [primary, secondary],
        "reth_out_sizes_wei": list(STANDARD_SIZES_WEI),
        "ekubo_ticks": _ekubo_ticks_deep(ekubo),
        "v4_ticks_by_pool": {
            q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: [
                {"tick": 771, "liquidity_net": p_l0 - p_l1},
                {"tick": 770, "liquidity_net": p_l1 - p_l2},
                {"tick": 768, "liquidity_net": p_l2},
            ],
            q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: [
                {"tick": 775, "liquidity_net": s_l0 - s_l1},
                {"tick": 750, "liquidity_net": s_l1},
            ],
        },
        "max_ticks": 8,
        "exchange_rate_wad": BLK_26725708_RATE_WAD,
        "gas_used": 271_555,
        "base_fee_wei": BLK_26725708_BASE_FEE,
        "atomic_gas_used": 271_555,
        "competitor_gas_used": 530_916,
    }
    assert len(req["reth_out_sizes_wei"]) == 19

    # Warmup 10 rounds, then measure 100 full 19-size ladder single-FFI calls
    # plus phase breakdown (py_enc_ms, ffi_ms, py_dec_ms).
    for _ in range(10):
        resp = bridge.evaluate_wsteth_two_hop(req)
        assert resp["execution_eligible"] is False
        assert len(resp["results"]) == 19

    # Verify 0-wei differential parity on the exact benchmark payload!
    _assert_batch_parity(
        bridge,
        ekubo_pool=ekubo,
        v4_pools=[primary, secondary],
        sizes_wei=STANDARD_SIZES_WEI,
        ekubo_ticks=req["ekubo_ticks"],
        v4_ticks_by_pool=req["v4_ticks_by_pool"],
        max_ticks=8,
        exchange_rate_wad=BLK_26725708_RATE_WAD,
        gas_used=271_555,
        base_fee_wei=BLK_26725708_BASE_FEE,
        atomic_gas_used=271_555,
        competitor_gas_used=530_916,
    )

    timings_ns: list[int] = []
    for _ in range(100):
        t0 = time.perf_counter_ns()
        resp = bridge.evaluate_wsteth_two_hop(req)
        timings_ns.append(time.perf_counter_ns() - t0)
        assert resp["release_permitted"] is False

    raw_fn = bridge._eval_wsteth_two_hop_fn
    assert raw_fn is not None
    enc_ns: list[int] = []
    ffi_ns: list[int] = []
    dec_ns: list[int] = []
    for _ in range(100):
        t0 = time.perf_counter_ns()
        sanitized = _sanitize_wsteth_two_hop_value(req, "request")
        assert isinstance(sanitized, dict)
        wire_payload = dict(sanitized)
        wire_payload["compact_wire"] = True
        encoded = pydantic_core.to_json(wire_payload)
        t1 = time.perf_counter_ns()
        ptr = raw_fn(encoded)
        assert ptr
        try:
            raw_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
        finally:
            bridge._free_fn(ptr)
        assert raw_bytes is not None
        t2 = time.perf_counter_ns()
        parsed: Any = pydantic_core.from_json(raw_bytes, allow_inf_nan=False, cache_strings="all")
        decoded = _decode_wsteth_two_hop_compact(parsed["result"])
        t3 = time.perf_counter_ns()
        assert decoded["release_permitted"] is False
        enc_ns.append(t1 - t0)
        ffi_ns.append(t2 - t1)
        dec_ns.append(t3 - t2)

    timings_ns.sort()
    p50_ms = statistics.median(timings_ns) / 1_000_000.0
    p95_ms = timings_ns[94] / 1_000_000.0
    py_enc_ms = statistics.median(enc_ns) / 1_000_000.0
    ffi_ms = statistics.median(ffi_ns) / 1_000_000.0
    py_dec_ms = statistics.median(dec_ns) / 1_000_000.0
    print(
        f"wsteth_two_hop_19size_release_latency: "
        f"py_enc_ms={py_enc_ms:.3f}ms ffi_ms={ffi_ms:.3f}ms py_dec_ms={py_dec_ms:.3f}ms "
        f"total_p50_ms={p50_ms:.3f}ms total_p95_ms={p95_ms:.3f}ms"
    )
    assert p50_ms < 2.0, f"expected release p50 < 2.0ms, got p50={p50_ms:.3f}ms p95={p95_ms:.3f}ms"
