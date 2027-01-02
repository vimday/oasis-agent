"""Deterministic unit tests for Wave 64 Track 1 Zero-Shared-Pool Tri-Deep Fluid Evaluator."""

import ast
import copy
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath import reth_curve_venues as curve_mod
from oasis_agent.fastpath import reth_fluid_wsteth_probe as fluid_mod
from oasis_agent.fastpath import reth_tri_deep_curve_eval as w63_mod
from oasis_agent.fastpath import reth_tri_deep_fluid_disjoint as mod
from oasis_agent.fastpath import reth_wsteth_quoter as q2
from oasis_agent.fastpath.burn_competition import RETH_TOKEN
from oasis_agent.fastpath.cl_depth_quote import (
    calculate_univ4_swap_fee,
    ekubo_tick_to_fixed_sqrt_ratio_x128,
)
from oasis_agent.fastpath.cl_multitick_router import TickLiquidityDelta
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_RETH_VENUE,
    ekubo_to_fixed_x128,
)
from oasis_agent.fastpath.reth_dual_deep_whale import seal_wsteth_pools_snapshot
from oasis_agent.fastpath.reth_saturn_unlock_calendar import strict_json_loads
from oasis_agent.fastpath.reth_split_backtest import (
    PROBE_SCHEMA as CL_PROBE_SCHEMA,
)
from oasis_agent.fastpath.reth_split_backtest import (
    compute_probe_report_sha256,
)
from oasis_agent.fastpath.reth_wsteth_hop import (
    UNIV4_POOL_MANAGER,
    WSTETH_TOKEN,
    ZERO_ADDRESS,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from oasis_agent.uniswap_v4.liquidity_math import sqrt_price_at_tick
from scripts import analyze_reth_tri_deep_fluid_disjoint as cli

WAD = 10**18
GWEI = 10**9

# Wave 63 real Ethereum Mainnet blocks (26,761,117 vs Curve 26,761,120 vs Fluid 26,761,519).
BLOCK_SWEEP = 26_761_117
BLOCK_SWEEP_HASH = "0x" + "11" * 32
BLOCK_CURVE = 26_761_120
BLOCK_CURVE_HASH = "0x" + "22" * 32
BLOCK_CURVE_PARENT_HASH = "0x" + "33" * 32
BLOCK_FLUID = 26_761_519
BLOCK_FLUID_HASH = "0x" + "44" * 32
BLOCK_FLUID_PARENT_HASH = "0x" + "55" * 32
BLOCK_SAME = 26_762_000
BLOCK_SAME_HASH = "0x" + "aa" * 32
BLOCK_SAME_PARENT_HASH = "0x" + "bb" * 32
BLOCK_TIMESTAMP = 1_798_855_000
BLOCK_BASE_FEE_WEI = 250_000_000  # 0.25 Gwei
RETH_RATE_WAD = 1_179_000_000_000_000_000  # 1.179 ETH/rETH
STETH_PER_TOKEN_WAD = 1_228_500_000_000_000_000  # 1.2285 ETH/wstETH
FLUID_CENTER_PRICE_1E27 = STETH_PER_TOKEN_WAD * 10**9

LIVE_WITHDRAWABLE_WSTETH_WEI = 5_740_140_000_000_000_000_000
LIVE_WITHDRAWABLE_ETH_WEI = 3_270_860_000_000_000_000_000
LIVE_BORROWABLE_WSTETH_WEI = 4_199_660_000_000_000_000_000
LIVE_BORROWABLE_ETH_WEI = 3_107_310_000_000_000_000_000


def _assert_no_floats(obj: object) -> None:
    assert type(obj) is not float
    if isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_floats(k)
            _assert_no_floats(v)
    elif isinstance(obj, list | tuple):
        for item in obj:
            _assert_no_floats(item)


def _u256_word(val: int) -> bytes:
    return val.to_bytes(32, "big")


def _addr_word(addr: str) -> bytes:
    return b"\x00" * 12 + bytes.fromhex(addr[2:])


def _encode_ekubo_raw_mid(tick: int) -> int:
    lo = ekubo_tick_to_fixed_sqrt_ratio_x128(tick)
    hi = ekubo_tick_to_fixed_sqrt_ratio_x128(tick + 1)
    mid = (lo + hi) // 2
    bits = 1
    shift = 2 + 32 * bits
    return (bits << 94) | (mid >> shift)


def _make_cl_probe(
    *,
    block_number: int = BLOCK_SWEEP,
    block_hash: str = BLOCK_SWEEP_HASH,
    exchange_rate_wad: int = RETH_RATE_WAD,
    ekubo_liquidity: int = 22_000 * WAD,
    ekubo_tick: int = -153_471,
) -> dict[str, Any]:
    raw_sqrt = _encode_ekubo_raw_mid(ekubo_tick)
    fixed_sqrt = ekubo_to_fixed_x128(raw_sqrt)
    active_lower = (ekubo_tick // 1_000) * 1_000
    l1 = (ekubo_liquidity * 3) // 4
    l2 = ekubo_liquidity // 2
    l3 = ekubo_liquidity // 4
    ekubo_deltas = [
        {"tick": active_lower - 3_000, "liquidity_net": str(l3)},
        {"tick": active_lower - 2_000, "liquidity_net": str(l2 - l3)},
        {"tick": active_lower - 1_000, "liquidity_net": str(l1 - l2)},
        {"tick": active_lower, "liquidity_net": str(ekubo_liquidity - l1)},
    ]
    doc: dict[str, Any] = {
        "schema": CL_PROBE_SCHEMA,
        "chain_id": 1,
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "fault": None,
        "block": {
            "block_number": block_number,
            "block_hash": block_hash,
            "base_fee_wei": str(BLOCK_BASE_FEE_WEI),
        },
        "exchange_rate_wad": str(exchange_rate_wad),
        "pools": [
            {
                "address": EKUBO_CORE,
                "effective_cost_wad": "1165900000000000000",
                "fee_u64": "9223372036854775",
                "fixed_sqrt_ratio_x128": str(fixed_sqrt),
                "liquidity": str(ekubo_liquidity),
                "orientation": "eth_reth",
                "pool_id": EKUBO_ETH_RETH_POOL_ID,
                "spot_rate_wad": "1165300000000000000",
                "sqrt_ratio_raw": str(raw_sqrt),
                "status": "ok",
                "tick": ekubo_tick,
                "tick_spacing": 1000,
                "usable": True,
                "venue": EKUBO_ETH_RETH_VENUE,
            }
        ],
        "tick_deltas_by_venue": {EKUBO_ETH_RETH_VENUE: ekubo_deltas},
    }
    doc["report_sha256"] = compute_probe_report_sha256(doc)
    return doc


def _make_wsteth_pools_snapshot(
    *,
    block_number: int = BLOCK_SWEEP,
    block_hash: str = BLOCK_SWEEP_HASH,
    ek_liq: int = 400_000 * WAD,
    ek_tick: int = -216_750,
    ek_lower_tick_spans: int = 12,
    v4_liq: int = 15_000 * WAD,
    v4_tick: int = 595,
) -> dict[str, Any]:
    ek_raw = _encode_ekubo_raw_mid(ek_tick)
    ek_fixed = ekubo_to_fixed_x128(ek_raw)
    ek_active_lower = (ek_tick // 100) * 100
    ek_state: dict[str, Any] = {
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
        "sqrt_ratio_raw": str(ek_raw),
        "fixed_sqrt_ratio_x128": str(ek_fixed),
        "tick": ek_tick,
        "liquidity": str(ek_liq),
        "usable": True,
        "status": "ok",
    }
    ek_ticks: list[dict[str, Any]] = []
    for span_idx in range(ek_lower_tick_spans):
        t_val = ek_active_lower - span_idx * 100
        is_last = span_idx == ek_lower_tick_spans - 1
        ek_ticks.append(
            {
                "tick": t_val,
                "liquidity_net": ek_liq if is_last else 0,
                "initialized": True,
            }
        )

    primary_swap_fee = calculate_univ4_swap_fee(
        q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE, 0, zero_for_one=True
    )
    v4_primary: dict[str, Any] = {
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
        "protocol_fee": 0,
        "swap_fee_pips": primary_swap_fee,
        "tick_spacing": q2.UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
        "sqrt_price_x96": str((sqrt_price_at_tick(v4_tick) + sqrt_price_at_tick(v4_tick + 1)) // 2),
        "tick": v4_tick,
        "liquidity": str(v4_liq),
        "usable": True,
        "status": "ok",
    }
    v4_l1 = (v4_liq * 4) // 5
    v4_l2 = (v4_liq * 3) // 5
    v4_ticks = [
        TickLiquidityDelta(tick=v4_tick, liquidity_net=v4_liq - v4_l1),
        TickLiquidityDelta(tick=v4_tick - 10, liquidity_net=v4_l1 - v4_l2),
        TickLiquidityDelta(tick=v4_tick - 120, liquidity_net=v4_l2),
    ]
    return seal_wsteth_pools_snapshot(
        ekubo_eth_wsteth_pool=ek_state,
        univ4_wsteth_reth_pool=v4_primary,
        ekubo_eth_wsteth_ticks=ek_ticks,
        univ4_wsteth_reth_ticks=v4_ticks,
        block_number=block_number,
        block_hash=block_hash,
    )


def _make_curve_venues_report(
    *,
    block_number: int = BLOCK_CURVE,
    block_hash: str = BLOCK_CURVE_HASH,
    parent_hash: str = BLOCK_CURVE_PARENT_HASH,
    reth_rate_wad: int = RETH_RATE_WAD,
    steth_per_token_wad: int | None = STETH_PER_TOKEN_WAD,
    crypto_reth_reserve_wei: int = 47_340_000_000_000_000_000,
    crypto_quotes: dict[int, int | None] | None = None,
    cl_probe: dict[str, Any] | None = None,
    wsteth_pools: dict[str, Any] | None = None,
) -> dict[str, Any]:
    size_ladder = curve_mod.DEFAULT_SIZE_LADDER_ETH
    default_crypto_quotes: dict[int, int | None] = {
        1: 866_000_000_000_000_000,
        5: 4_326_000_000_000_000_000,
        10: 8_645_000_000_000_000_000,
        24: 20_710_000_000_000_000_000,
        28: 24_080_000_000_000_000_000,
        56: None,
    }
    used_crypto_quotes = default_crypto_quotes if crypto_quotes is None else crypto_quotes

    defaults_by_key: dict[str, tuple[int, int, int, dict[int, int | None]]] = {
        "curve_weth_reth_ng": (
            940_000_000_000_000_000,
            4_520_000_000_000_000_000,
            1_000_000,
            {
                1: 847_900_000_000_000_000,
                5: 4_200_000_000_000_000_000,
                10: None,
                24: None,
                28: None,
                56: None,
            },
        ),
        "curve_weth_reth_crypto": (
            12_510_000_000_000_000_000,
            13_790_000_000_000_000_000,
            4_870_000,
            {
                1: 847_500_000_000_000_000,
                5: 4_215_000_000_000_000_000,
                10: 8_340_000_000_000_000_000,
                24: None,
                28: None,
                56: None,
            },
        ),
        "curve_reth_wsteth_stable": (
            53_550_000_000_000_000_000,
            10_040_000_000_000_000_000,
            4_000_000,
            {
                1: 847_600_000_000_000_000,
                5: 4_232_000_000_000_000_000,
                10: 8_445_000_000_000_000_000,
                24: 20_100_000_000_000_000_000,
                28: 23_350_000_000_000_000_000,
                56: 44_200_000_000_000_000_000,
            },
        ),
        "curve_wsteth_reth_crypto": (
            24_820_000_000_000_000_000,
            crypto_reth_reserve_wei,
            6_890_000,
            used_crypto_quotes,
        ),
    }

    pools: dict[str, dict[str, Any]] = {}
    for spec in curve_mod.CANONICAL_CURVE_POOLS:
        bal0, bal1, fee_raw, qmap = defaults_by_key[spec.pool_key]
        quotes_dict: dict[str, dict[str, Any]] = {}
        for size_eth in size_ladder:
            if spec.leg_role == curve_mod.ROLE_DIRECT_WETH_RETH:
                in_wei: int | None = size_eth * WAD
            elif steth_per_token_wad is not None:
                in_wei = curve_mod.compute_wsteth_input_wei(size_eth, steth_per_token_wad)
            else:
                in_wei = None

            if in_wei is None:
                quotes_dict[str(size_eth)] = {
                    "input_amount_wei": None,
                    "quotable": False,
                    "reth_out_wei": None,
                    "quote_unavailable_reason": curve_mod.QUOTE_UNAVAILABLE_NO_STETH_RATE,
                }
                continue

            out_wei = qmap.get(size_eth)
            if out_wei is None:
                quotes_dict[str(size_eth)] = {
                    "input_amount_wei": str(in_wei),
                    "quotable": False,
                    "reth_out_wei": None,
                    "quote_unavailable_reason": curve_mod.QUOTE_UNAVAILABLE_REVERTED,
                }
            else:
                quotes_dict[str(size_eth)] = {
                    "input_amount_wei": str(in_wei),
                    "quotable": True,
                    "reth_out_wei": str(out_wei),
                    "quote_unavailable_reason": None,
                }

        pools[spec.pool_key] = {
            "address": spec.address,
            "coin0_address": spec.expected_coins[0],
            "coin1_address": spec.expected_coins[1],
            "balance0_wei": str(bal0),
            "balance1_wei": str(bal1),
            "fee_raw": str(fee_raw),
            "quotes_by_size_eth": quotes_dict,
        }

    snapshot = {
        "chain_id": curve_mod.CHAIN_ID,
        "block_number": block_number,
        "block_hash": block_hash,
        "parent_hash": parent_hash,
        "block_timestamp": BLOCK_TIMESTAMP,
        "base_fee_wei": str(BLOCK_BASE_FEE_WEI),
        "reth_exchange_rate_wad": str(reth_rate_wad),
        "steth_per_token_wad": None if steth_per_token_wad is None else str(steth_per_token_wad),
        "size_ladder_eth": list(size_ladder),
        "pools": pools,
    }
    report = curve_mod.build_reth_curve_venues_probe_report(
        snapshot=snapshot,
        capture_mode=curve_mod.CAPTURE_MODE_OFFLINE_SNAPSHOT,
        optional_cl_probe=cl_probe,
        optional_wsteth_pools=wsteth_pools,
    )
    assert curve_mod.verify_reth_curve_venues_probe_report(report)
    return report


def _build_fluid_resolver_27_words(
    *,
    withdrawable_token0_avail: int = LIVE_WITHDRAWABLE_WSTETH_WEI,
    withdrawable_token1_avail: int = LIVE_WITHDRAWABLE_ETH_WEI,
    borrowable_token0_avail: int = LIVE_BORROWABLE_WSTETH_WEI,
    borrowable_token1_avail: int = LIVE_BORROWABLE_ETH_WEI,
    fee_pips: int = 100,
) -> bytes:
    words: list[bytes] = [
        _addr_word(fluid_mod.FLUID_WSTETH_ETH_POOL_ADDRESS),
        _addr_word(fluid_mod.WSTETH_ADDRESS),
        _addr_word(fluid_mod.ETH_SENTINEL_ADDRESS),
        _u256_word(fee_pips),
        _u256_word(FLUID_CENTER_PRICE_1E27),
        _u256_word(8_120_000_000_000_000),
        _u256_word(4_950_000_000_000_000),
        _u256_word(65_000_000_000_000_000),
        _u256_word(81_480_000_000_000_000),
        _u256_word(3_400_000_000_000_000),
        _u256_word(4_210_000_000_000_000),
        _u256_word(5_110_000_000_000_000),
        _u256_word(3_890_000_000_000_000),
        _u256_word(42_000_000_000_000_000),
        _u256_word(52_650_000_000_000_000),
        _u256_word(withdrawable_token0_avail),
        _u256_word(withdrawable_token0_avail * 2),
        _u256_word(3_600),
        _u256_word(withdrawable_token1_avail),
        _u256_word(withdrawable_token1_avail * 2),
        _u256_word(3_600),
        _u256_word(borrowable_token0_avail),
        _u256_word(borrowable_token0_avail * 2),
        _u256_word(3_600),
        _u256_word(borrowable_token1_avail),
        _u256_word(borrowable_token1_avail * 2),
        _u256_word(3_600),
    ]
    return b"".join(words)


def _make_fluid_probe_report(
    *,
    block_number: int = BLOCK_FLUID,
    block_hash: str = BLOCK_FLUID_HASH,
    parent_hash: str = BLOCK_FLUID_PARENT_HASH,
    steth_per_token_wad: int = STETH_PER_TOKEN_WAD,
    withdrawable_token0_avail: int = LIVE_WITHDRAWABLE_WSTETH_WEI,
    borrowable_token0_avail: int = LIVE_BORROWABLE_WSTETH_WEI,
    size_ladder_eth: tuple[int, ...] = fluid_mod.DEFAULT_SIZE_LADDER_ETH,
    rate_scale_bps: int = 9_999,  # 1 bps fee -> ~0.81392 wstETH per ETH matching STETH_PER_TOKEN
    quote_overrides: dict[int, dict[str, Any]] | None = None,
    wsteth_pools: dict[str, Any] | None = None,
) -> dict[str, Any]:
    decoded_pool = fluid_mod.decode_fluid_pool_reserves_adjusted(
        _build_fluid_resolver_27_words(
            withdrawable_token0_avail=withdrawable_token0_avail,
            borrowable_token0_avail=borrowable_token0_avail,
        )
    )
    # 1 ETH -> (WAD * WAD // steth_per_token_wad) * rate_scale_bps // 10_000 (tiny concave impact)
    base_1eth = (WAD * WAD // steth_per_token_wad) * rate_scale_bps // 10_000
    quotes_by_size: dict[str, dict[str, Any]] = {}
    for size_eth in size_ladder_eth:
        if quote_overrides and size_eth in quote_overrides:
            quotes_by_size[str(size_eth)] = dict(quote_overrides[size_eth])
        else:
            # Tiny 0.0002 bps/ETH quadratic concavity matching live Pool #1 (~0.023 bps @ 112 ETH)
            impact_ppm = size_eth // 4
            out_wei = (size_eth * base_1eth * (10_000_000 - impact_ppm)) // 10_000_000
            quotes_by_size[str(size_eth)] = {
                "input_amount_wei": str(size_eth * WAD),
                "quotable": True,
                "fluid_wsteth_out_wei": str(out_wei),
                "quote_unavailable_reason": None,
                "revert_selector": fluid_mod.SEL_FLUID_DEX_SWAP_RESULT_HEX,
            }

    snapshot = {
        "chain_id": fluid_mod.CHAIN_ID,
        "block_number": block_number,
        "block_hash": block_hash,
        "parent_hash": parent_hash,
        "block_timestamp": BLOCK_TIMESTAMP,
        "base_fee_wei": str(BLOCK_BASE_FEE_WEI),
        "steth_per_token_wad": str(steth_per_token_wad),
        "size_ladder_eth": list(size_ladder_eth),
        "fluid_pool": decoded_pool,
        "quotes_by_size_eth": quotes_by_size,
    }
    report = fluid_mod.build_reth_fluid_wsteth_probe_report(
        snapshot=snapshot,
        optional_wsteth_pools=wsteth_pools,
        capture_mode=fluid_mod.CAPTURE_MODE_OFFLINE_SNAPSHOT,
    )
    assert fluid_mod.verify_reth_fluid_wsteth_probe_report(report)
    return report


def _make_baseline_four_bundle(
    *,
    same_block: bool = False,
    ek_liq: int = 400_000 * WAD,
    ek_lower_tick_spans: int = 12,
    fluid_rate_scale_bps: int = 9_999,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    if same_block:
        cl = _make_cl_probe(block_number=BLOCK_SAME, block_hash=BLOCK_SAME_HASH)
        ws = _make_wsteth_pools_snapshot(
            block_number=BLOCK_SAME,
            block_hash=BLOCK_SAME_HASH,
            ek_liq=ek_liq,
            ek_lower_tick_spans=ek_lower_tick_spans,
        )
        cv = _make_curve_venues_report(
            block_number=BLOCK_SAME,
            block_hash=BLOCK_SAME_HASH,
            parent_hash=BLOCK_SAME_PARENT_HASH,
            cl_probe=cl,
            wsteth_pools=ws,
        )
        fl = _make_fluid_probe_report(
            block_number=BLOCK_SAME,
            block_hash=BLOCK_SAME_HASH,
            parent_hash=BLOCK_SAME_PARENT_HASH,
            rate_scale_bps=fluid_rate_scale_bps,
            wsteth_pools=ws,
        )
        return cl, ws, cv, fl

    cl = _make_cl_probe()
    ws = _make_wsteth_pools_snapshot(ek_liq=ek_liq, ek_lower_tick_spans=ek_lower_tick_spans)
    cv = _make_curve_venues_report(cl_probe=cl, wsteth_pools=ws)
    fl = _make_fluid_probe_report(rate_scale_bps=fluid_rate_scale_bps, wsteth_pools=ws)
    return cl, ws, cv, fl


def _reseal(doc: dict[str, Any]) -> dict[str, Any]:
    return mod.seal_reth_tri_deep_fluid_disjoint_report(doc)


def _find_cell(report: dict[str, Any], surge_eth: int, base_fee_wei: int) -> dict[str, Any]:
    target_dep = str(surge_eth * WAD)
    target_bf = str(base_fee_wei)
    for surge in report["per_surge_results"]:
        if surge["surge_deposit_eth_wei"] == target_dep:
            for cell in surge["regimes"]:
                if cell["base_fee_wei"] == target_bf:
                    return cell
    raise AssertionError(f"cell ({surge_eth} ETH, {base_fee_wei} wei) not found")


# ---------------------------------------------------------------------------
# Group 1: Conservative Fluid First-Hop Ladder Oracle
# ---------------------------------------------------------------------------


def test_fluid_ladder_exact_knots_zero_wei_roundtrip() -> None:
    fl = _make_fluid_probe_report()
    ladder, meta = mod._extract_fluid_ladder_oracle(
        fl,
        max_safe_capacity_utilization_bps=mod.DEFAULT_MAX_SAFE_FLUID_CAPACITY_UTILIZATION_BPS,
    )
    assert meta["pool_key"] == mod.POOL_KEY_FLUID_WSTETH_ETH_DEX1
    assert ladder.safe_knot_count == 7
    assert ladder.max_quoted_size_eth == 112
    assert ladder.max_safe_size_eth == 112
    for knot in ladder.knots[1:]:
        assert ladder.quote_exact_in(knot.eth_in_wei) == knot.wsteth_out_wei
        assert ladder.quote_exact_out(knot.wsteth_out_wei) == knot.eth_in_wei


def test_fluid_ladder_conservative_ceil_eth_cost_and_duality() -> None:
    fl = _make_fluid_probe_report()
    ladder, _ = mod._extract_fluid_ladder_oracle(
        fl,
        max_safe_capacity_utilization_bps=mod.DEFAULT_MAX_SAFE_FLUID_CAPACITY_UTILIZATION_BPS,
    )
    prev_eth = 0
    for k0, k1 in zip(ladder.knots, ladder.knots[1:], strict=False):
        for num in (1, 3, 5, 7, 9):
            w_mid = k0.wsteth_out_wei + ((k1.wsteth_out_wei - k0.wsteth_out_wei) * num) // 10
            e_req = ladder.quote_exact_out(w_mid)
            assert e_req is not None
            assert e_req > prev_eth
            # Conservative upper bound: feeding e_req back into exact_in yields >= w_mid!
            w_check = ladder.quote_exact_in(e_req)
            assert w_check is not None
            assert w_check >= w_mid
            # Tightness: e_req - 1 would yield strictly < w_mid (exact integer ceil!).
            if e_req > 1:
                w_minus = ladder.quote_exact_in(e_req - 1)
                assert w_minus is not None
                assert w_minus < w_mid
            prev_eth = e_req


def test_fluid_ladder_strict_zero_extrapolation_beyond_max_quoted() -> None:
    fl = _make_fluid_probe_report(size_ladder_eth=(1, 5, 10, 24, 28))
    ladder, _ = mod._extract_fluid_ladder_oracle(
        fl,
        max_safe_capacity_utilization_bps=mod.DEFAULT_MAX_SAFE_FLUID_CAPACITY_UTILIZATION_BPS,
    )
    assert ladder.max_quoted_size_eth == 28
    assert ladder.max_safe_size_eth == 28
    assert ladder.quote_exact_in(0) is None
    assert ladder.quote_exact_out(0) is None
    assert ladder.quote_exact_in(ladder.max_safe_eth_in_wei) == ladder.max_safe_wsteth_out_wei
    assert ladder.quote_exact_in(ladder.max_safe_eth_in_wei + 1) is None
    assert ladder.quote_exact_out(ladder.max_safe_wsteth_out_wei) == ladder.max_safe_eth_in_wei
    assert ladder.quote_exact_out(ladder.max_safe_wsteth_out_wei + 1) is None


def test_fluid_ladder_enforces_90pct_available_capacity_cap() -> None:
    # Only 50 wstETH total available -> 90% safe cap is 45 wstETH.
    # At ~0.814 wstETH/ETH: 56 ETH yields ~45.58 wstETH (> 45!) so max_safe_size_eth caps at 28!
    fl = _make_fluid_probe_report(
        withdrawable_token0_avail=30 * WAD,
        borrowable_token0_avail=20 * WAD,
    )
    ladder, _ = mod._extract_fluid_ladder_oracle(
        fl,
        max_safe_capacity_utilization_bps=9_000,
    )
    assert ladder.total_available_wsteth_wei == 50 * WAD
    assert ladder.max_safe_wsteth_by_capacity_wei == 45 * WAD
    assert ladder.max_quoted_size_eth == 112
    assert ladder.max_safe_size_eth == 28
    assert ladder.max_safe_wsteth_out_wei <= 45 * WAD
    assert ladder.quote_exact_out(45 * WAD) is None


def test_fluid_ladder_stops_at_unquotable_gap_never_interpolating_across() -> None:
    gap_overrides = {
        28: {
            "input_amount_wei": str(28 * WAD),
            "quotable": False,
            "fluid_wsteth_out_wei": None,
            "quote_unavailable_reason": fluid_mod.QUOTE_UNAVAILABLE_EMPTY_REVERT,
            "revert_selector": None,
        }
    }
    fl = _make_fluid_probe_report(quote_overrides=gap_overrides)
    ladder, _ = mod._extract_fluid_ladder_oracle(fl, max_safe_capacity_utilization_bps=9_000)
    assert ladder.max_quoted_size_eth == 112
    assert ladder.max_safe_size_eth == 24
    assert ladder.safe_knot_count == 4
    assert ladder.quote_exact_in(28 * WAD) is None


def test_fluid_ladder_zero_available_capacity_yields_zero_safe_knots() -> None:
    fl = _make_fluid_probe_report(withdrawable_token0_avail=0, borrowable_token0_avail=0)
    ladder, _ = mod._extract_fluid_ladder_oracle(fl, max_safe_capacity_utilization_bps=9_000)
    assert ladder.safe_knot_count == 0
    assert ladder.max_safe_size_eth is None
    assert ladder.quote_exact_in(1 * WAD) is None
    assert ladder.quote_exact_out(1 * WAD) is None


def test_fluid_ladder_constructor_rejects_bad_knots() -> None:
    bad_knot = mod.FluidLadderKnot(
        size_eth=1,
        eth_in_wei=2 * WAD,  # wrong eth_in_wei != size_eth * WAD
        wsteth_out_wei=WAD,
        capacity_utilization_bps=10,
    )
    with pytest.raises(ValueError, match="size_eth \\* WAD"):
        mod.FluidLadderOracle(
            pool_key=mod.POOL_KEY_FLUID_WSTETH_ETH_DEX1,
            pool_address=fluid_mod.FLUID_WSTETH_ETH_POOL_ADDRESS,
            total_available_wsteth_wei=1_000 * WAD,
            max_safe_capacity_utilization_bps=9_000,
            max_quoted_size_eth=10,
            safe_knots=[bad_knot],
        )


# ---------------------------------------------------------------------------
# Group 2: 0-Wei Exact Parity vs Wave 63 `reth_tri_deep_curve_eval`
# ---------------------------------------------------------------------------


def test_zero_wei_parity_incumbent_a_b_c_vs_wave63_curve_eval_full_30_cell_grid() -> None:
    cl, ws, cv, fl = _make_baseline_four_bundle()
    w63_report = w63_mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
    )
    w64_report = mod.evaluate_reth_tri_deep_fluid_disjoint(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        fluid_probe=fl,
    )
    assert w63_mod.verify_reth_tri_deep_curve_eval_report(w63_report) is True
    assert mod.verify_reth_tri_deep_fluid_disjoint_report(w64_report) is True
    _assert_no_floats(w64_report)

    assert len(w64_report["per_surge_results"]) == 5
    checked_cells = 0
    for s63, s64 in zip(
        w63_report["per_surge_results"], w64_report["per_surge_results"], strict=True
    ):
        assert s63["surge_deposit_eth_wei"] == s64["surge_deposit_eth_wei"]
        assert s63["max_burnable_reth_wei"] == s64["max_burnable_reth_wei"]
        for r63, r64 in zip(s63["regimes"], s64["regimes"], strict=True):
            assert r63["base_fee_wei"] == r64["base_fee_wei"]
            assert r63["incumbent_net_profit_wei"] == r64["incumbent_net_profit_wei"]
            assert (
                r63["shared_first_hop_marginal_slippage_wei"]
                == r64["shared_first_hop_slippage_wei"]
            )
            assert r63["ekubo_first_hop_bottleneck_hit"] == r64["ekubo_first_hop_bottleneck_hit"]
            for k63, k64 in (
                (w63_mod.STRATEGY_INCUMBENT_A, mod.STRATEGY_INCUMBENT_A),
                (w63_mod.STRATEGY_CANDIDATE_B, mod.STRATEGY_CANDIDATE_B),
                (w63_mod.STRATEGY_CANDIDATE_C, mod.STRATEGY_CANDIDATE_C),
            ):
                e63 = r63["strategies"][k63]
                e64 = r64["strategies"][k64]
                for field in (
                    "feasible",
                    "profitable",
                    "ekubo_direct_reth_burned_wei",
                    "univ4_reth_burned_wei",
                    "curve_reth_burned_wei",
                    "total_reth_burned_wei",
                    "ekubo_direct_eth_in_wei",
                    "univ4_wsteth_in_wei",
                    "curve_wsteth_in_wei",
                    "tx2_eth_in_wei",
                    "tx3_eth_in_wei",
                    "tx3_standalone_eth_in_wei",
                    "shared_first_hop_marginal_slippage_wei",
                    "total_eth_in_wei",
                    "eth_redeemed_wei",
                    "gross_profit_wei",
                    "ekubo_direct_ticks_crossed",
                    "ekubo_wsteth_ticks_crossed",
                    "univ4_ticks_crossed",
                    "gas_used",
                    "gas_cost_wei",
                    "net_profit_wei",
                    "policy_max_bribe_wei",
                    "breakeven_base_fee_wei",
                ):
                    assert e63[field] == e64[field], f"mismatch on {k64}.{field}"
            checked_cells += 1
    assert checked_cells == 30


def test_zero_wei_parity_with_dynamic_tick_gas_and_dust_floor() -> None:
    cl, ws, cv, fl = _make_baseline_four_bundle(same_block=True)
    kwargs: dict[str, Any] = {
        "surge_deposits_eth_wei": (28 * WAD, 56 * WAD, 112 * WAD),
        "base_fees_wei": (250_000_000, 1_000_000_000),
        "ekubo_per_crossed_tick_gas": 20_000,
        "wsteth_per_crossed_tick_gas": 30_000,
        "min_dual_leg_reth_wei": 2 * WAD,
    }
    w63 = w63_mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl, wsteth_pools=ws, curve_venues=cv, **kwargs
    )
    w64 = mod.evaluate_reth_tri_deep_fluid_disjoint(
        cl_probe=cl, wsteth_pools=ws, curve_venues=cv, fluid_probe=fl, **kwargs
    )
    assert mod.verify_reth_tri_deep_fluid_disjoint_report(w64) is True
    for s63, s64 in zip(w63["per_surge_results"], w64["per_surge_results"], strict=True):
        for r63, r64 in zip(s63["regimes"], s64["regimes"], strict=True):
            assert (
                r63["strategies"][w63_mod.STRATEGY_INCUMBENT_A]["net_profit_wei"]
                == r64["strategies"][mod.STRATEGY_INCUMBENT_A]["net_profit_wei"]
            )
            assert (
                r63["strategies"][w63_mod.STRATEGY_CANDIDATE_C]["net_profit_wei"]
                == r64["strategies"][mod.STRATEGY_CANDIDATE_C]["net_profit_wei"]
            )


# ---------------------------------------------------------------------------
# Group 3: 5-Pool Disjointness Proof & Shared-First-Hop Slippage Recovery
# ---------------------------------------------------------------------------


def test_candidate_d_five_pool_disjointness_proof_verified() -> None:
    cl, ws, cv, fl = _make_baseline_four_bundle(same_block=True)
    report = mod.evaluate_reth_tri_deep_fluid_disjoint(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        fluid_probe=fl,
        surge_deposits_eth_wei=(56 * WAD, 112 * WAD),
        base_fees_wei=(250_000_000,),
    )
    assert mod.verify_reth_tri_deep_fluid_disjoint_report(report) is True
    proof = report["pool_disjointness_proof"]
    assert proof["candidate_d_disjoint_pools_verified"] is True
    assert proof["candidate_d_unique_pool_count"] == 5
    assert proof["candidate_d_shared_pool_count"] == 0
    assert proof["tx1_pools"] == ["ekubo_eth_reth"]
    assert proof["tx2_pools"] == ["ekubo_eth_wsteth", "univ4_wsteth_reth"]
    assert proof["tx3_pools"] == ["fluid_wsteth_eth_dex1", "curve_wsteth_reth_crypto"]
    assert proof["tx1_tx2_overlap"] == []
    assert proof["tx1_tx3_overlap"] == []
    assert proof["tx2_tx3_overlap"] == []
    assert report["summary"]["candidate_d_disjoint_pools_verified"] is True
    assert report["summary"]["candidate_d_unique_pool_count"] == 5
    assert report["summary"]["candidate_d_shared_pool_count"] == 0


def test_candidate_d_recovers_shared_first_hop_slippage_and_beats_c_net_of_gas() -> None:
    # Shallow Ekubo ETH/wstETH creates heavy shared-pool slippage & tick cap on Candidate C;
    # Fluid Pool #1 eliminates shared-pool slippage completely on Candidate D!
    cl, ws, cv, fl = _make_baseline_four_bundle(
        same_block=True,
        ek_liq=45_000 * WAD,
        ek_lower_tick_spans=4,
    )
    report = mod.evaluate_reth_tri_deep_fluid_disjoint(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        fluid_probe=fl,
        surge_deposits_eth_wei=(28 * WAD, 56 * WAD, 84 * WAD, 112 * WAD),
        base_fees_wei=(250_000_000,),
    )
    assert mod.verify_reth_tri_deep_fluid_disjoint_report(report) is True

    cell_112 = _find_cell(report, 112, 250_000_000)
    entry_c = cell_112["strategies"][mod.STRATEGY_CANDIDATE_C]
    entry_d = cell_112["strategies"][mod.STRATEGY_CANDIDATE_D]
    assert entry_c["shares_ekubo_first_hop"] is True
    assert entry_c["uses_fluid_first_hop"] is False
    assert entry_d["shares_ekubo_first_hop"] is False
    assert entry_d["uses_fluid_first_hop"] is True
    assert entry_d["tx3_first_hop_venue"] == mod.POOL_KEY_FLUID_WSTETH_ETH_DEX1
    assert int(entry_d["shared_first_hop_marginal_slippage_wei"], 10) == 0
    assert int(entry_d["fluid_first_hop_eth_in_wei"], 10) == int(entry_d["tx3_eth_in_wei"], 10) > 0
    assert int(entry_c["fluid_first_hop_eth_in_wei"], 10) == 0

    shared_slip = int(cell_112["shared_first_hop_slippage_wei"], 10)
    recovered = int(cell_112["shared_first_hop_slippage_recovered_wei"], 10)
    d_net = int(cell_112["candidate_d_net_profit_wei"], 10)
    c_net = int(cell_112["candidate_c_net_profit_wei"], 10)
    assert shared_slip > 0
    assert recovered == d_net - c_net > 0
    assert cell_112["candidate_d_beats_c_net_of_gas"] is True
    assert cell_112["candidate_d_beats_incumbent_net_of_gas"] is True
    assert cell_112["best_strategy"] == mod.STRATEGY_CANDIDATE_D
    assert (
        report["eip170_architecture_verdict"]["verdict"]
        == mod.ARCH_VERDICT_EVALUATE_COMPANION_TX3_FLUID_CURVE_EXECUTOR
    )


def test_candidate_c_beats_d_when_ekubo_is_deep_and_fluid_is_worse() -> None:
    # Massive Ekubo ETH/wstETH depth (~0.805 wstETH/ETH) + worse Fluid rate (~0.781 wstETH/ETH)
    # -> shared Ekubo first hop is strictly cheaper than Fluid, so Candidate C beats Candidate D!
    cl, ws, cv, fl = _make_baseline_four_bundle(
        same_block=True,
        ek_liq=4_000_000 * WAD,
        ek_lower_tick_spans=12,
        fluid_rate_scale_bps=9_600,
    )
    report = mod.evaluate_reth_tri_deep_fluid_disjoint(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        fluid_probe=fl,
        surge_deposits_eth_wei=(56 * WAD, 112 * WAD),
        base_fees_wei=(250_000_000,),
    )
    assert mod.verify_reth_tri_deep_fluid_disjoint_report(report) is True
    cell_112 = _find_cell(report, 112, 250_000_000)
    assert cell_112["candidate_d_beats_c_net_of_gas"] is False
    assert int(cell_112["candidate_d_gain_vs_candidate_c_wei"], 10) < 0
    assert cell_112["best_strategy"] == mod.STRATEGY_CANDIDATE_C
    assert (
        report["eip170_architecture_verdict"]["verdict"]
        == mod.ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID
    )


def test_crossover_ekubo_wins_small_surge_while_fluid_disjoint_wins_large_surge() -> None:
    # Calibrate Fluid at ~0.8035 wstETH/ETH (slightly worse than Ekubo's ~0.8051 at small size
    # plus 45k extra gas), while shallow Ekubo hits severe shared-pool slippage at 112 ETH:
    # -> Candidate C beats D at 24 ETH, and Candidate D crosses over and beats C at 112 ETH!
    cl, ws, cv, fl = _make_baseline_four_bundle(
        same_block=True,
        ek_liq=45_000 * WAD,
        ek_lower_tick_spans=4,
        fluid_rate_scale_bps=9_870,
    )
    report = mod.evaluate_reth_tri_deep_fluid_disjoint(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        fluid_probe=fl,
        surge_deposits_eth_wei=(24 * WAD, 28 * WAD, 56 * WAD, 84 * WAD, 112 * WAD),
        base_fees_wei=(250_000_000,),
    )
    assert mod.verify_reth_tri_deep_fluid_disjoint_report(report) is True
    cell_24 = _find_cell(report, 24, 250_000_000)
    cell_112 = _find_cell(report, 112, 250_000_000)
    assert cell_24["candidate_d_beats_c_net_of_gas"] is False
    assert cell_112["candidate_d_beats_c_net_of_gas"] is True
    assert int(cell_112["shared_first_hop_slippage_wei"], 10) > 0
    assert int(cell_112["shared_first_hop_slippage_recovered_wei"], 10) > 0
    assert report["summary"]["first_surge_candidate_d_beats_c_eth_wei"] is not None
    assert int(report["summary"]["first_surge_candidate_d_beats_c_eth_wei"], 10) > 24 * WAD


def test_candidate_d_infeasible_when_fluid_has_zero_safe_knots() -> None:
    cl, ws, cv, _ = _make_baseline_four_bundle(same_block=True)
    fl_empty = _make_fluid_probe_report(
        block_number=BLOCK_SAME,
        block_hash=BLOCK_SAME_HASH,
        parent_hash=BLOCK_SAME_PARENT_HASH,
        withdrawable_token0_avail=0,
        borrowable_token0_avail=0,
    )
    report = mod.evaluate_reth_tri_deep_fluid_disjoint(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        fluid_probe=fl_empty,
        surge_deposits_eth_wei=(56 * WAD,),
        base_fees_wei=(250_000_000,),
    )
    assert mod.verify_reth_tri_deep_fluid_disjoint_report(report) is True
    cell = _find_cell(report, 56, 250_000_000)
    entry_d = cell["strategies"][mod.STRATEGY_CANDIDATE_D]
    assert entry_d["feasible"] is False
    assert entry_d["infeasible_reason"] == mod.REASON_FLUID_NO_SAFE_KNOTS
    assert cell["candidate_d_beats_c_net_of_gas"] is False
    assert cell["strategies"][mod.STRATEGY_INCUMBENT_A]["feasible"] is True
    assert cell["strategies"][mod.STRATEGY_CANDIDATE_C]["feasible"] is True


def test_curve_zero_safe_knots_leaves_only_incumbent_a() -> None:
    cl, ws, _, fl = _make_baseline_four_bundle(same_block=True)
    cv_empty = _make_curve_venues_report(
        block_number=BLOCK_SAME,
        block_hash=BLOCK_SAME_HASH,
        parent_hash=BLOCK_SAME_PARENT_HASH,
        crypto_quotes={1: None, 5: None, 10: None, 24: None, 28: None, 56: None},
    )
    report = mod.evaluate_reth_tri_deep_fluid_disjoint(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv_empty,
        fluid_probe=fl,
        surge_deposits_eth_wei=(28 * WAD, 56 * WAD),
        base_fees_wei=(250_000_000,),
    )
    assert mod.verify_reth_tri_deep_fluid_disjoint_report(report) is True
    cell = _find_cell(report, 56, 250_000_000)
    assert cell["best_strategy"] == mod.STRATEGY_INCUMBENT_A
    for strat in (mod.STRATEGY_CANDIDATE_B, mod.STRATEGY_CANDIDATE_C, mod.STRATEGY_CANDIDATE_D):
        assert cell["strategies"][strat]["feasible"] is False
        assert cell["strategies"][strat]["infeasible_reason"] == mod.REASON_CURVE_NO_SAFE_KNOTS
    assert (
        report["eip170_architecture_verdict"]["verdict"] == mod.ARCH_VERDICT_KEEP_DUAL_DEEP_2TX_ONLY
    )


def test_extreme_base_fee_all_four_unprofitable_selects_none_profitable() -> None:
    cl, ws, cv, fl = _make_baseline_four_bundle(same_block=True)
    report = mod.evaluate_reth_tri_deep_fluid_disjoint(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        fluid_probe=fl,
        surge_deposits_eth_wei=(24 * WAD,),
        base_fees_wei=(50_000 * GWEI,),
    )
    assert mod.verify_reth_tri_deep_fluid_disjoint_report(report) is True
    cell = _find_cell(report, 24, 50_000 * GWEI)
    assert cell["best_strategy"] == mod.WINNER_NONE_PROFITABLE
    assert cell["best_strategy_net_profit_wei"] == "0"
    assert cell["candidate_d_beats_c_net_of_gas"] is False
    assert report["summary"]["none_profitable_count"] == 1


# ---------------------------------------------------------------------------
# Group 4: 4-Artifact Provenance & Cross-Block Drift Transparency
# ---------------------------------------------------------------------------


def test_cross_block_drift_explicitly_recorded_across_all_four_artifacts() -> None:
    cl, ws, cv, fl = _make_baseline_four_bundle(same_block=False)
    report = mod.evaluate_reth_tri_deep_fluid_disjoint(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        fluid_probe=fl,
        surge_deposits_eth_wei=(28 * WAD,),
        base_fees_wei=(250_000_000,),
    )
    assert mod.verify_reth_tri_deep_fluid_disjoint_report(report) is True
    prov = report["provenance"]
    assert prov["capture_mode"] == mod.CAPTURE_MODE_OFFLINE
    assert prov["rpc_requests_used"] == 0
    assert prov["same_block_all_four"] is False
    assert prov["max_block_drift"] == BLOCK_FLUID - BLOCK_SWEEP  # 402
    assert prov["block_drift_wsteth_vs_cl"] == 0
    assert prov["block_drift_curve_vs_cl"] == 3
    assert prov["block_drift_fluid_vs_cl"] == 402
    assert prov["block_drift_curve_vs_wsteth"] == 3
    assert prov["block_drift_fluid_vs_wsteth"] == 402
    assert prov["block_drift_fluid_vs_curve"] == 399
    assert prov["cross_block_caveat_required"] is True
    assert report["summary"]["same_block_all_four"] is False
    assert report["summary"]["max_block_drift"] == 402


def test_same_block_all_four_zero_drift() -> None:
    cl, ws, cv, fl = _make_baseline_four_bundle(same_block=True)
    report = mod.evaluate_reth_tri_deep_fluid_disjoint(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        fluid_probe=fl,
        surge_deposits_eth_wei=(28 * WAD,),
        base_fees_wei=(250_000_000,),
    )
    assert mod.verify_reth_tri_deep_fluid_disjoint_report(report) is True
    prov = report["provenance"]
    assert prov["same_block_all_four"] is True
    assert prov["max_block_drift"] == 0
    assert prov["block_drift_wsteth_vs_cl"] == 0
    assert prov["block_drift_curve_vs_cl"] == 0
    assert prov["block_drift_fluid_vs_cl"] == 0
    assert prov["block_drift_curve_vs_wsteth"] == 0
    assert prov["block_drift_fluid_vs_wsteth"] == 0
    assert prov["block_drift_fluid_vs_curve"] == 0
    assert prov["cross_block_caveat_required"] is False


def test_conflicting_block_hash_at_same_block_number_rejected() -> None:
    cl, ws, cv, _ = _make_baseline_four_bundle(same_block=True)
    fl_bad_hash = _make_fluid_probe_report(
        block_number=BLOCK_SAME,
        block_hash="0x" + "ef" * 32,
        parent_hash=BLOCK_SAME_PARENT_HASH,
    )
    with pytest.raises(ValueError, match="conflicting block_hash"):
        mod.evaluate_reth_tri_deep_fluid_disjoint(
            cl_probe=cl,
            wsteth_pools=ws,
            curve_venues=cv,
            fluid_probe=fl_bad_hash,
            surge_deposits_eth_wei=(28 * WAD,),
            base_fees_wei=(250_000_000,),
        )


def test_live_same_block_mode_rejects_cross_block_drift() -> None:
    cl, ws, cv, fl = _make_baseline_four_bundle(same_block=False)
    with pytest.raises(ValueError, match="same_block_all_four == True"):
        mod.evaluate_reth_tri_deep_fluid_disjoint(
            cl_probe=cl,
            wsteth_pools=ws,
            curve_venues=cv,
            fluid_probe=fl,
            capture_mode=mod.CAPTURE_MODE_LIVE_SAME_BLOCK,
            rpc_requests_used=14,
            rpc_url_redacted="https://ethereum-rpc.publicnode.com",
            pinned_block_number=BLOCK_SWEEP,
            pinned_block_hash=BLOCK_SWEEP_HASH,
            surge_deposits_eth_wei=(28 * WAD,),
            base_fees_wei=(250_000_000,),
        )


def test_tampered_fluid_probe_input_rejected_fail_closed() -> None:
    cl, ws, cv, fl = _make_baseline_four_bundle(same_block=True)
    fl_bad = copy.deepcopy(fl)
    fl_bad["execution_eligible"] = True
    with pytest.raises(ValueError, match="verify_reth_fluid_wsteth_probe_report"):
        mod.evaluate_reth_tri_deep_fluid_disjoint(
            cl_probe=cl,
            wsteth_pools=ws,
            curve_venues=cv,
            fluid_probe=fl_bad,
            surge_deposits_eth_wei=(28 * WAD,),
            base_fees_wei=(250_000_000,),
        )


# ---------------------------------------------------------------------------
# Group 5: EIP-170 Monolithic vs Companion-Tx3 Architecture Verdicts
# ---------------------------------------------------------------------------


def test_eip170_verdict_companion_tx3_vs_expanded_monolithic() -> None:
    cl, ws, cv, fl = _make_baseline_four_bundle(
        same_block=True,
        ek_liq=45_000 * WAD,
        ek_lower_tick_spans=4,
    )
    # 1. Default 2,429 B remaining: 2429 - (1200 + 900) = 329 B < 1024 B floor -> Companion-Tx3!
    rep_comp = mod.evaluate_reth_tri_deep_fluid_disjoint(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        fluid_probe=fl,
        surge_deposits_eth_wei=(112 * WAD,),
        base_fees_wei=(250_000_000,),
    )
    assert mod.verify_reth_tri_deep_fluid_disjoint_report(rep_comp) is True
    arch = rep_comp["eip170_architecture_verdict"]
    assert arch["verdict"] == mod.ARCH_VERDICT_EVALUATE_COMPANION_TX3_FLUID_CURVE_EXECUTOR
    assert arch["main_executor_bytecode_margin_protected"] is True
    mono = arch["monolithic_executor"]
    comp = arch["companion_tx3_executor"]
    assert mono["eip170_executor_remaining_bytes"] == 2_429
    assert mono["estimated_curve_adapter_bytes"] == 1_200
    assert mono["estimated_fluid_adapter_bytes"] == 900
    assert mono["combined_adapter_bytes"] == 2_100
    assert mono["monolithic_post_margin_bytes"] == 329
    assert mono["monolithic_curve_only_post_margin_bytes"] == 1_229
    assert mono["safe_margin_floor_bytes"] == 1_024
    assert mono["monolithic_fits_safely"] is False
    assert mono["monolithic_curve_only_fits_safely"] is True
    assert comp["companion_eip170_budget_bytes"] == 24_576
    assert comp["estimated_companion_bytecode_bytes"] == 6_500
    assert comp["companion_post_margin_bytes"] == 18_076
    assert comp["companion_fits_safely"] is True
    assert comp["main_executor_untouched_margin_bytes"] == 2_429

    # 2. Expanded main executor margin (3,200 B remaining -> 1,100 B >= 1,024 B) -> Monolithic!
    rep_mono = mod.evaluate_reth_tri_deep_fluid_disjoint(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        fluid_probe=fl,
        surge_deposits_eth_wei=(112 * WAD,),
        base_fees_wei=(250_000_000,),
        eip170_executor_remaining_bytes=3_200,
    )
    assert mod.verify_reth_tri_deep_fluid_disjoint_report(rep_mono) is True
    arch_m = rep_mono["eip170_architecture_verdict"]
    assert arch_m["verdict"] == mod.ARCH_VERDICT_EVALUATE_MONOLITHIC_IF_MARGIN_EXPANDED
    assert arch_m["monolithic_executor"]["monolithic_post_margin_bytes"] == 1_100
    assert arch_m["monolithic_executor"]["monolithic_fits_safely"] is True
    assert arch_m["main_executor_bytecode_margin_protected"] is False


def test_eip170_verdict_keep_dual_deep_2tx_only_under_high_threshold() -> None:
    cl, ws, cv, fl = _make_baseline_four_bundle(same_block=True)
    report = mod.evaluate_reth_tri_deep_fluid_disjoint(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        fluid_probe=fl,
        surge_deposits_eth_wei=(28 * WAD, 56 * WAD),
        base_fees_wei=(250_000_000,),
        min_net_gain_wei_threshold=10 * WAD,
    )
    assert mod.verify_reth_tri_deep_fluid_disjoint_report(report) is True
    assert (
        report["eip170_architecture_verdict"]["verdict"] == mod.ARCH_VERDICT_KEEP_DUAL_DEEP_2TX_ONLY
    )
    assert report["eip170_architecture_verdict"]["main_executor_bytecode_margin_protected"] is True


def test_compute_eip170_architecture_verdict_edge_cases() -> None:
    assert (
        mod.compute_eip170_architecture_verdict(
            qualifying_cell_count=0,
            qualifying_max_candidate_b_gain_wei=WAD,
            qualifying_max_candidate_c_gain_wei=WAD,
            qualifying_max_candidate_d_gain_wei=2 * WAD,
            qualifying_max_candidate_d_vs_c_gain_wei=WAD,
            qualifying_any_candidate_d_beats_c=True,
            min_net_gain_wei_threshold=1,
            min_fluid_gain_over_c_wei=1,
            monolithic_fits_safely=False,
            monolithic_curve_only_fits_safely=True,
            companion_fits_safely=True,
        )
        == mod.ARCH_VERDICT_KEEP_DUAL_DEEP_2TX_ONLY
    )
    # Neither monolithic nor companion fits safely, but Curve-only monolithic fits safely:
    assert (
        mod.compute_eip170_architecture_verdict(
            qualifying_cell_count=1,
            qualifying_max_candidate_b_gain_wei=WAD,
            qualifying_max_candidate_c_gain_wei=WAD,
            qualifying_max_candidate_d_gain_wei=2 * WAD,
            qualifying_max_candidate_d_vs_c_gain_wei=WAD,
            qualifying_any_candidate_d_beats_c=True,
            min_net_gain_wei_threshold=1,
            min_fluid_gain_over_c_wei=1,
            monolithic_fits_safely=False,
            monolithic_curve_only_fits_safely=True,
            companion_fits_safely=False,
        )
        == mod.ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID
    )
    # No safe bytecode option at all:
    assert (
        mod.compute_eip170_architecture_verdict(
            qualifying_cell_count=1,
            qualifying_max_candidate_b_gain_wei=WAD,
            qualifying_max_candidate_c_gain_wei=WAD,
            qualifying_max_candidate_d_gain_wei=2 * WAD,
            qualifying_max_candidate_d_vs_c_gain_wei=WAD,
            qualifying_any_candidate_d_beats_c=True,
            min_net_gain_wei_threshold=1,
            min_fluid_gain_over_c_wei=1,
            monolithic_fits_safely=False,
            monolithic_curve_only_fits_safely=False,
            companion_fits_safely=False,
        )
        == mod.ARCH_VERDICT_KEEP_DUAL_DEEP_2TX_ONLY
    )


# ---------------------------------------------------------------------------
# Group 6: Fail-Closed Verifier & 35-Case Tamper Matrix + Markdown Renderer
# ---------------------------------------------------------------------------


def _build_tamper_mutations() -> list[tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]]:
    def _mut(
        fn: Callable[[dict[str, Any]], None], *, reseal: bool = True
    ) -> Callable[[dict[str, Any]], dict[str, Any]]:
        def _apply(base: dict[str, Any]) -> dict[str, Any]:
            doc = copy.deepcopy(base)
            fn(doc)
            return _reseal(doc) if reseal else doc

        return _apply

    def _set_unresealed_sha(d: dict[str, Any]) -> None:
        d["report_sha256"] = "0" * 64

    def _set_wrong_schema(d: dict[str, Any]) -> None:
        d["schema"] = "oasis.reth-tri-deep-fluid-disjoint.v999"

    def _set_wrong_disclaimer(d: dict[str, Any]) -> None:
        d["disclaimer"] = "tampered"

    def _set_extra_top_key(d: dict[str, Any]) -> None:
        d["extra_key"] = 1

    def _set_missing_top_key(d: dict[str, Any]) -> None:
        del d["pool_disjointness_proof"]

    def _set_float_top(d: dict[str, Any]) -> None:
        d["rpc_cost_usd_micros"] = 0.0

    def _set_rpc_cost_nonzero(d: dict[str, Any]) -> None:
        d["rpc_cost_usd_micros"] = 1

    def _set_shadow_false(d: dict[str, Any]) -> None:
        d["shadow_only"] = False

    def _set_obs_false(d: dict[str, Any]) -> None:
        d["observation_only"] = False

    def _set_exec_true(d: dict[str, Any]) -> None:
        d["execution_eligible"] = True

    def _set_release_true(d: dict[str, Any]) -> None:
        d["release_permitted"] = True

    def _set_promo_true(d: dict[str, Any]) -> None:
        d["promotion_evaluated"] = True

    def _set_gate_true(d: dict[str, Any]) -> None:
        d["counts_toward_direct_5bps_gate"] = True

    def _set_nested_exec_true(d: dict[str, Any]) -> None:
        d["summary"]["execution_eligible"] = True

    def _set_bad_binding(d: dict[str, Any]) -> None:
        d["provenance"]["eval_binding_sha256"] = "a" * 64

    def _set_same_block_lie(d: dict[str, Any]) -> None:
        d["provenance"]["same_block_all_four"] = not d["provenance"]["same_block_all_four"]

    def _set_max_drift_lie(d: dict[str, Any]) -> None:
        d["provenance"]["max_block_drift"] += 1

    def _set_pairwise_drift_lie(d: dict[str, Any]) -> None:
        d["provenance"]["block_drift_fluid_vs_curve"] += 1

    def _set_offline_rpc_nonzero(d: dict[str, Any]) -> None:
        d["provenance"]["rpc_requests_used"] = 1

    def _set_offline_pinned_block(d: dict[str, Any]) -> None:
        d["provenance"]["pinned_block_number"] = BLOCK_SAME

    def _set_live_mode_zero_rpcs(d: dict[str, Any]) -> None:
        d["provenance"]["capture_mode"] = mod.CAPTURE_MODE_LIVE_SAME_BLOCK
        d["provenance"]["rpc_url_redacted"] = "https://ethereum-rpc.publicnode.com"
        d["provenance"]["pinned_block_number"] = BLOCK_SAME
        d["provenance"]["pinned_block_hash"] = BLOCK_SAME_HASH

    def _set_live_mode_bad_url(d: dict[str, Any]) -> None:
        d["provenance"]["capture_mode"] = mod.CAPTURE_MODE_LIVE_SAME_BLOCK
        d["provenance"]["rpc_requests_used"] = 14
        d["provenance"]["rpc_url_redacted"] = "http://ethereum-rpc.publicnode.com"
        d["provenance"]["pinned_block_number"] = BLOCK_SAME
        d["provenance"]["pinned_block_hash"] = BLOCK_SAME_HASH

    def _set_curve_extrap_true(d: dict[str, Any]) -> None:
        d["curve_ladder_model"]["extrapolation_permitted"] = True

    def _set_fluid_extrap_true(d: dict[str, Any]) -> None:
        d["fluid_ladder_model"]["extrapolation_permitted"] = True

    def _set_fluid_knot_bad_eth(d: dict[str, Any]) -> None:
        d["fluid_ladder_model"]["knots"][1]["eth_in_wei"] = str(2 * WAD)

    def _set_fluid_cap_math_lie(d: dict[str, Any]) -> None:
        d["fluid_ladder_model"]["max_safe_wsteth_by_capacity_wei"] = str(
            int(d["fluid_ladder_model"]["max_safe_wsteth_by_capacity_wei"], 10) + 1
        )

    def _set_disjoint_shared_count(d: dict[str, Any]) -> None:
        d["pool_disjointness_proof"]["candidate_d_shared_pool_count"] = 1

    def _set_disjoint_verified_false(d: dict[str, Any]) -> None:
        d["pool_disjointness_proof"]["candidate_d_disjoint_pools_verified"] = False

    def _set_disjoint_overlap_injected(d: dict[str, Any]) -> None:
        d["pool_disjointness_proof"]["tx2_tx3_overlap"] = ["ekubo_eth_wsteth"]

    def _set_cap_fluid_mismatch(d: dict[str, Any]) -> None:
        d["capacity_diagnostics"]["fluid_safe_max_wsteth_wei"] = "1"

    def _set_d_nonzero_slippage(d: dict[str, Any]) -> None:
        cell = d["per_surge_results"][0]["regimes"][0]
        ed = cell["strategies"][mod.STRATEGY_CANDIDATE_D]
        ed["tx3_standalone_eth_in_wei"] = str(int(ed["tx3_standalone_eth_in_wei"], 10) - 1)
        ed["shared_first_hop_marginal_slippage_wei"] = "1"

    def _set_d_wrong_fluid_eth(d: dict[str, Any]) -> None:
        cell = d["per_surge_results"][0]["regimes"][0]
        ed = cell["strategies"][mod.STRATEGY_CANDIDATE_D]
        ed["fluid_first_hop_eth_in_wei"] = "0"

    def _set_recovered_slippage_lie(d: dict[str, Any]) -> None:
        cell = d["per_surge_results"][0]["regimes"][0]
        cell["shared_first_hop_slippage_recovered_wei"] = str(
            int(cell["shared_first_hop_slippage_recovered_wei"], 10) + 1
        )

    def _set_d_beats_c_lie(d: dict[str, Any]) -> None:
        cell = d["per_surge_results"][0]["regimes"][0]
        cell["candidate_d_beats_c_net_of_gas"] = not cell["candidate_d_beats_c_net_of_gas"]

    def _set_mono_margin_lie(d: dict[str, Any]) -> None:
        d["eip170_architecture_verdict"]["monolithic_executor"]["monolithic_post_margin_bytes"] = (
            1_500
        )

    def _set_comp_margin_lie(d: dict[str, Any]) -> None:
        d["eip170_architecture_verdict"]["companion_tx3_executor"][
            "companion_post_margin_bytes"
        ] = 9_999

    def _set_verdict_lie(d: dict[str, Any]) -> None:
        d["eip170_architecture_verdict"]["verdict"] = mod.ARCH_VERDICT_KEEP_DUAL_DEEP_2TX_ONLY

    def _set_summary_drift_lie(d: dict[str, Any]) -> None:
        d["summary"]["max_block_drift"] = 99

    return [
        ("unresealed_sha", _mut(_set_unresealed_sha, reseal=False)),
        ("wrong_schema", _mut(_set_wrong_schema)),
        ("wrong_disclaimer", _mut(_set_wrong_disclaimer)),
        ("extra_top_key", _mut(_set_extra_top_key)),
        ("missing_top_key", _mut(_set_missing_top_key)),
        ("float_top", _mut(_set_float_top, reseal=False)),
        ("rpc_cost_nonzero", _mut(_set_rpc_cost_nonzero)),
        ("shadow_false", _mut(_set_shadow_false)),
        ("obs_false", _mut(_set_obs_false)),
        ("exec_true", _mut(_set_exec_true)),
        ("release_true", _mut(_set_release_true)),
        ("promo_true", _mut(_set_promo_true)),
        ("gate_true", _mut(_set_gate_true)),
        ("nested_exec_true", _mut(_set_nested_exec_true)),
        ("bad_binding_sha", _mut(_set_bad_binding)),
        ("same_block_lie", _mut(_set_same_block_lie)),
        ("max_drift_lie", _mut(_set_max_drift_lie)),
        ("pairwise_drift_lie", _mut(_set_pairwise_drift_lie)),
        ("offline_rpc_nonzero", _mut(_set_offline_rpc_nonzero)),
        ("offline_pinned_block", _mut(_set_offline_pinned_block)),
        ("live_mode_zero_rpcs", _mut(_set_live_mode_zero_rpcs)),
        ("live_mode_bad_url", _mut(_set_live_mode_bad_url)),
        ("curve_extrap_true", _mut(_set_curve_extrap_true)),
        ("fluid_extrap_true", _mut(_set_fluid_extrap_true)),
        ("fluid_knot_bad_eth", _mut(_set_fluid_knot_bad_eth)),
        ("fluid_cap_math_lie", _mut(_set_fluid_cap_math_lie)),
        ("disjoint_shared_count", _mut(_set_disjoint_shared_count)),
        ("disjoint_verified_false", _mut(_set_disjoint_verified_false)),
        ("disjoint_overlap_injected", _mut(_set_disjoint_overlap_injected)),
        ("cap_fluid_mismatch", _mut(_set_cap_fluid_mismatch)),
        ("d_nonzero_slippage", _mut(_set_d_nonzero_slippage)),
        ("d_wrong_fluid_eth", _mut(_set_d_wrong_fluid_eth)),
        ("recovered_slippage_lie", _mut(_set_recovered_slippage_lie)),
        ("d_beats_c_lie", _mut(_set_d_beats_c_lie)),
        ("mono_margin_lie", _mut(_set_mono_margin_lie)),
        ("comp_margin_lie", _mut(_set_comp_margin_lie)),
        ("verdict_lie", _mut(_set_verdict_lie)),
        ("summary_drift_lie", _mut(_set_summary_drift_lie)),
    ]


_TAMPER_CASES = _build_tamper_mutations()


@pytest.mark.parametrize(("name", "mutator"), _TAMPER_CASES, ids=[c[0] for c in _TAMPER_CASES])
def test_verifier_rejects_tampered_report(
    name: str, mutator: Callable[[dict[str, Any]], dict[str, Any]]
) -> None:
    cl, ws, cv, fl = _make_baseline_four_bundle(
        same_block=True,
        ek_liq=45_000 * WAD,
        ek_lower_tick_spans=4,
    )
    base = mod.evaluate_reth_tri_deep_fluid_disjoint(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        fluid_probe=fl,
        surge_deposits_eth_wei=(112 * WAD,),
        base_fees_wei=(250_000_000,),
    )
    assert mod.verify_reth_tri_deep_fluid_disjoint_report(base) is True
    tampered = mutator(base)
    assert mod.verify_reth_tri_deep_fluid_disjoint_report(tampered) is False, (
        f"tamper case {name!r} unexpectedly passed verification"
    )


def test_markdown_renderer_valid_and_refuses_unverified() -> None:
    cl, ws, cv, fl = _make_baseline_four_bundle(
        same_block=True,
        ek_liq=45_000 * WAD,
        ek_lower_tick_spans=4,
    )
    report = mod.evaluate_reth_tri_deep_fluid_disjoint(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        fluid_probe=fl,
        surge_deposits_eth_wei=(56 * WAD, 112 * WAD),
        base_fees_wei=(250_000_000,),
    )
    md = mod.render_reth_tri_deep_fluid_disjoint_markdown(report)
    assert mod.TRI_DEEP_FLUID_DISJOINT_SCHEMA in md
    assert mod.ARCH_VERDICT_EVALUATE_COMPANION_TX3_FLUID_CURVE_EXECUTOR in md
    assert "Five-Pool Disjointness Proof" in md
    assert "fluid_wsteth_eth_dex1" in md
    assert "curve_wsteth_reth_crypto" in md

    bad = copy.deepcopy(report)
    bad["report_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="unverified"):
        mod.render_reth_tri_deep_fluid_disjoint_markdown(bad)


# ---------------------------------------------------------------------------
# Group 7: Offline & Live Same-Block CLI, Budget Ledger & Safety Refusals
# ---------------------------------------------------------------------------


def _write_json(path: Path, payload: dict[str, Any]) -> Path:
    path.write_bytes(canonical_json(payload) + b"\n")
    return path


def test_cli_offline_end_to_end_writes_json_and_md(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cl, ws, cv, fl = _make_baseline_four_bundle(same_block=False)
    cl_p = _write_json(tmp_path / "cl.json", cl)
    ws_p = _write_json(tmp_path / "ws.json", ws)
    cv_p = _write_json(tmp_path / "cv.json", cv)
    fl_p = _write_json(tmp_path / "fl.json", fl)
    out_json = tmp_path / "out" / "report.json"
    out_md = tmp_path / "out" / "report.md"

    rc = cli.main(
        [
            "--cl-probe-json",
            str(cl_p),
            "--wsteth-pools-json",
            str(ws_p),
            "--curve-venues-json",
            str(cv_p),
            "--fluid-probe-json",
            str(fl_p),
            "--surge-deposits-eth",
            "28,56,112",
            "--base-fees-gwei",
            "0.25",
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ]
    )
    assert rc == 0
    assert out_json.is_file()
    assert out_md.is_file()
    assert (out_json.stat().st_mode & 0o777) == 0o644

    parsed = strict_json_loads(out_json.read_bytes())
    assert isinstance(parsed, dict)
    assert mod.verify_reth_tri_deep_fluid_disjoint_report(parsed) is True
    assert parsed["provenance"]["capture_mode"] == mod.CAPTURE_MODE_OFFLINE
    assert parsed["provenance"]["rpc_requests_used"] == 0
    assert parsed["provenance"]["same_block_all_four"] is False
    assert parsed["provenance"]["max_block_drift"] == 402
    assert parsed["rpc_cost_usd_micros"] == 0

    stdout_doc = strict_json_loads(capsys.readouterr().out.encode("utf-8"))
    assert isinstance(stdout_doc, dict)
    assert stdout_doc["schema"] == mod.TRI_DEEP_FLUID_DISJOINT_SCHEMA
    assert stdout_doc["execution_eligible"] is False
    assert stdout_doc["release_permitted"] is False


def test_cli_offline_refuses_overwrite_symlink_and_aliasing(tmp_path: Path) -> None:
    cl, ws, cv, fl = _make_baseline_four_bundle(same_block=True)
    cl_p = _write_json(tmp_path / "cl.json", cl)
    ws_p = _write_json(tmp_path / "ws.json", ws)
    cv_p = _write_json(tmp_path / "cv.json", cv)
    fl_p = _write_json(tmp_path / "fl.json", fl)

    existing = tmp_path / "existing.json"
    existing.write_text("{}", encoding="utf-8")
    # 1. Existing output refused.
    rc = cli.main(
        [
            "--cl-probe-json",
            str(cl_p),
            "--wsteth-pools-json",
            str(ws_p),
            "--curve-venues-json",
            str(cv_p),
            "--fluid-probe-json",
            str(fl_p),
            "--output-json",
            str(existing),
        ]
    )
    assert rc == 2

    # 2. Symlink output refused.
    sym_out = tmp_path / "sym_out.json"
    os.symlink(tmp_path / "target.json", sym_out)
    rc_sym = cli.main(
        [
            "--cl-probe-json",
            str(cl_p),
            "--wsteth-pools-json",
            str(ws_p),
            "--curve-venues-json",
            str(cv_p),
            "--fluid-probe-json",
            str(fl_p),
            "--output-json",
            str(sym_out),
        ]
    )
    assert rc_sym == 2

    # 3. Symlink parent directory refused.
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    sym_dir = tmp_path / "sym_dir"
    os.symlink(real_dir, sym_dir)
    rc_sym_dir = cli.main(
        [
            "--cl-probe-json",
            str(cl_p),
            "--wsteth-pools-json",
            str(ws_p),
            "--curve-venues-json",
            str(cv_p),
            "--fluid-probe-json",
            str(fl_p),
            "--output-json",
            str(sym_dir / "out.json"),
        ]
    )
    assert rc_sym_dir == 2

    # 4. Aliasing --output-md == --output-json refused.
    same_out = tmp_path / "same.json"
    rc_alias = cli.main(
        [
            "--cl-probe-json",
            str(cl_p),
            "--wsteth-pools-json",
            str(ws_p),
            "--curve-venues-json",
            str(cv_p),
            "--fluid-probe-json",
            str(fl_p),
            "--output-json",
            str(same_out),
            "--output-md",
            str(same_out),
        ]
    )
    assert rc_alias == 2


def test_cli_refuses_mixed_modes_and_partial_offline_args(tmp_path: Path) -> None:
    cl, ws, cv, _ = _make_baseline_four_bundle(same_block=True)
    cl_p = _write_json(tmp_path / "cl.json", cl)
    out = tmp_path / "out.json"
    # Mixed live + offline refused.
    assert (
        cli.main(
            [
                "--live-same-block",
                "--cl-probe-json",
                str(cl_p),
                "--ledger-path",
                str(tmp_path / "ledger.sqlite3"),
                "--evidence-dir",
                str(tmp_path / "ev"),
                "--output-json",
                str(out),
            ]
        )
        == 2
    )
    # Missing fluid artifact in offline mode refused.
    ws_p = _write_json(tmp_path / "ws.json", ws)
    cv_p = _write_json(tmp_path / "cv.json", cv)
    assert (
        cli.main(
            [
                "--cl-probe-json",
                str(cl_p),
                "--wsteth-pools-json",
                str(ws_p),
                "--curve-venues-json",
                str(cv_p),
                "--output-json",
                str(out),
            ]
        )
        == 2
    )
    # Live mode missing --ledger-path or --evidence-dir refused.
    assert (
        cli.main(
            [
                "--live-same-block",
                "--ledger-path",
                str(tmp_path / "ledger.sqlite3"),
                "--output-json",
                str(out),
            ]
        )
        == 2
    )
    # Non-HTTPS URL in live mode refused.
    assert (
        cli.main(
            [
                "--live-same-block",
                "--rpc-url",
                "http://ethereum-rpc.publicnode.com",
                "--ledger-path",
                str(tmp_path / "ledger.sqlite3"),
                "--evidence-dir",
                str(tmp_path / "ev"),
                "--output-json",
                str(out),
            ]
        )
        == 2
    )


def _mock_header_response(
    *,
    block_number: int = BLOCK_SAME,
    block_hash: str = BLOCK_SAME_HASH,
    parent_hash: str = BLOCK_SAME_PARENT_HASH,
    rpc_id: int = 1,
) -> tuple[int, bytes]:
    payload = {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "result": {
            "number": hex(block_number),
            "hash": block_hash,
            "parentHash": parent_hash,
            "timestamp": hex(BLOCK_TIMESTAMP),
            "baseFeePerGas": hex(BLOCK_BASE_FEE_WEI),
        },
    }
    return 200, canonical_json(payload)


def _install_live_capture_mocks(
    monkeypatch: pytest.MonkeyPatch,
    *,
    cl_doc: dict[str, Any],
    ws_doc: dict[str, Any],
    curve_snap: dict[str, Any],
    fluid_snap: dict[str, Any],
    recorded_blocks: list[tuple[str, int]],
) -> None:
    def _fake_cl(out_path: Path, **kwargs: Any) -> dict[str, Any]:
        recorded_blocks.append(("cl", int(kwargs["block"])))
        post_fn = kwargs["http_post"]
        for _ in range(4):
            post_fn(kwargs["rpc_url"], b'{"mock":"cl"}')
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(canonical_json(cl_doc))
        return copy.deepcopy(cl_doc)

    def _fake_ws(**kwargs: Any) -> dict[str, Any]:
        recorded_blocks.append(("ws", int(kwargs["block"])))
        post_fn = kwargs["http_post"]
        for _ in range(4):
            post_fn(kwargs["rpc_url"], b'{"mock":"ws"}')
        return copy.deepcopy(ws_doc)

    def _fake_curve(**kwargs: Any) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
        recorded_blocks.append(("curve", int(kwargs["block_number"])))
        post_fn = kwargs["http_post"]
        for _ in range(3):
            post_fn(kwargs["rpc_url"], b'{"mock":"curve"}')
        ev = [
            {
                "id": 1,
                "stage": "header",
                "method": "eth_getBlockByNumber",
                "status_code": 200,
                "request_sha256": sha256_hex(b"c1"),
                "response_sha256": sha256_hex(b"r1"),
            },
            {
                "id": 2,
                "stage": "multicall3_batch1_rates_and_pools",
                "method": "eth_call",
                "status_code": 200,
                "request_sha256": sha256_hex(b"c2"),
                "response_sha256": sha256_hex(b"r2"),
            },
            {
                "id": 3,
                "stage": "multicall3_batch2_get_dy_ladder",
                "method": "eth_call",
                "status_code": 200,
                "request_sha256": sha256_hex(b"c3"),
                "response_sha256": sha256_hex(b"r3"),
            },
        ]
        return copy.deepcopy(curve_snap), ev, "https://ethereum-rpc.publicnode.com"

    def _fake_fluid(**kwargs: Any) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
        recorded_blocks.append(("fluid", int(kwargs["block_number"])))
        post_fn = kwargs["http_post"]
        for _ in range(2):
            post_fn(kwargs["rpc_url"], b'{"mock":"fluid"}')
        ev = [
            {
                "id": 1,
                "stage": "header",
                "method": "eth_getBlockByNumber",
                "status_code": 200,
                "request_sha256": sha256_hex(b"f1"),
                "response_sha256": sha256_hex(b"fr1"),
            },
            {
                "id": 2,
                "stage": "multicall3_single_batch_fluid_wsteth",
                "method": "eth_call",
                "status_code": 200,
                "request_sha256": sha256_hex(b"f2"),
                "response_sha256": sha256_hex(b"fr2"),
            },
        ]
        return copy.deepcopy(fluid_snap), ev, "https://ethereum-rpc.publicnode.com"

    monkeypatch.setattr(cli, "run_tick_bitmap_probe", _fake_cl)
    monkeypatch.setattr(cli, "probe_wsteth_pools_snapshot", _fake_ws)
    monkeypatch.setattr(cli, "probe_live_curve_venues_snapshot", _fake_curve)
    monkeypatch.setattr(cli, "probe_live_fluid_wsteth_snapshot", _fake_fluid)


def _make_raw_curve_and_fluid_snapshots(
    *,
    block_number: int = BLOCK_SAME,
    block_hash: str = BLOCK_SAME_HASH,
    parent_hash: str = BLOCK_SAME_PARENT_HASH,
) -> tuple[dict[str, Any], dict[str, Any]]:
    # Reuse the exact snapshots inside the report builders by generating matching dicts.
    size_ladder_c = curve_mod.DEFAULT_SIZE_LADDER_ETH
    crypto_quotes: dict[int, int | None] = {
        1: 866_000_000_000_000_000,
        5: 4_326_000_000_000_000_000,
        10: 8_645_000_000_000_000_000,
        24: 20_710_000_000_000_000_000,
        28: 24_080_000_000_000_000_000,
        56: None,
    }
    defaults_by_key: dict[str, tuple[int, int, int, dict[int, int | None]]] = {
        "curve_weth_reth_ng": (
            940_000_000_000_000_000,
            4_520_000_000_000_000_000,
            1_000_000,
            {1: 847_900_000_000_000_000, 5: None, 10: None, 24: None, 28: None, 56: None},
        ),
        "curve_weth_reth_crypto": (
            12_510_000_000_000_000_000,
            13_790_000_000_000_000_000,
            4_870_000,
            {1: 847_500_000_000_000_000, 5: None, 10: None, 24: None, 28: None, 56: None},
        ),
        "curve_reth_wsteth_stable": (
            53_550_000_000_000_000_000,
            10_040_000_000_000_000_000,
            4_000_000,
            {1: 847_600_000_000_000_000, 5: None, 10: None, 24: None, 28: None, 56: None},
        ),
        "curve_wsteth_reth_crypto": (
            24_820_000_000_000_000_000,
            47_340_000_000_000_000_000,
            6_890_000,
            crypto_quotes,
        ),
    }
    pools: dict[str, dict[str, Any]] = {}
    for spec in curve_mod.CANONICAL_CURVE_POOLS:
        b0, b1, fee_r, qmap = defaults_by_key[spec.pool_key]
        qd: dict[str, dict[str, Any]] = {}
        for sz in size_ladder_c:
            in_w = (
                sz * WAD
                if spec.leg_role == curve_mod.ROLE_DIRECT_WETH_RETH
                else curve_mod.compute_wsteth_input_wei(sz, STETH_PER_TOKEN_WAD)
            )
            out_w = qmap.get(sz)
            qd[str(sz)] = (
                {
                    "input_amount_wei": str(in_w),
                    "quotable": True,
                    "reth_out_wei": str(out_w),
                    "quote_unavailable_reason": None,
                }
                if out_w is not None
                else {
                    "input_amount_wei": str(in_w),
                    "quotable": False,
                    "reth_out_wei": None,
                    "quote_unavailable_reason": curve_mod.QUOTE_UNAVAILABLE_REVERTED,
                }
            )
        pools[spec.pool_key] = {
            "address": spec.address,
            "coin0_address": spec.expected_coins[0],
            "coin1_address": spec.expected_coins[1],
            "balance0_wei": str(b0),
            "balance1_wei": str(b1),
            "fee_raw": str(fee_r),
            "quotes_by_size_eth": qd,
        }
    curve_snap = {
        "chain_id": curve_mod.CHAIN_ID,
        "block_number": block_number,
        "block_hash": block_hash,
        "parent_hash": parent_hash,
        "block_timestamp": BLOCK_TIMESTAMP,
        "base_fee_wei": str(BLOCK_BASE_FEE_WEI),
        "reth_exchange_rate_wad": str(RETH_RATE_WAD),
        "steth_per_token_wad": str(STETH_PER_TOKEN_WAD),
        "size_ladder_eth": list(size_ladder_c),
        "pools": pools,
    }

    decoded_fluid_pool = fluid_mod.decode_fluid_pool_reserves_adjusted(
        _build_fluid_resolver_27_words()
    )
    base_1eth = (WAD * WAD // STETH_PER_TOKEN_WAD) * 9_999 // 10_000
    f_quotes: dict[str, dict[str, Any]] = {}
    for sz in fluid_mod.DEFAULT_SIZE_LADDER_ETH:
        out_w = (sz * base_1eth * (10_000_000 - sz // 4)) // 10_000_000
        f_quotes[str(sz)] = {
            "input_amount_wei": str(sz * WAD),
            "quotable": True,
            "fluid_wsteth_out_wei": str(out_w),
            "quote_unavailable_reason": None,
            "revert_selector": fluid_mod.SEL_FLUID_DEX_SWAP_RESULT_HEX,
        }
    fluid_snap = {
        "chain_id": fluid_mod.CHAIN_ID,
        "block_number": block_number,
        "block_hash": block_hash,
        "parent_hash": parent_hash,
        "block_timestamp": BLOCK_TIMESTAMP,
        "base_fee_wei": str(BLOCK_BASE_FEE_WEI),
        "steth_per_token_wad": str(STETH_PER_TOKEN_WAD),
        "size_ladder_eth": list(fluid_mod.DEFAULT_SIZE_LADDER_ETH),
        "fluid_pool": decoded_fluid_pool,
        "quotes_by_size_eth": f_quotes,
    }
    return curve_snap, fluid_snap


def test_cli_live_same_block_pins_one_block_saves_four_snapshots_and_verifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cl = _make_cl_probe(block_number=BLOCK_SAME, block_hash=BLOCK_SAME_HASH)
    ws = _make_wsteth_pools_snapshot(
        block_number=BLOCK_SAME,
        block_hash=BLOCK_SAME_HASH,
        ek_liq=45_000 * WAD,
        ek_lower_tick_spans=4,
    )
    curve_snap, fluid_snap = _make_raw_curve_and_fluid_snapshots(
        block_number=BLOCK_SAME,
        block_hash=BLOCK_SAME_HASH,
        parent_hash=BLOCK_SAME_PARENT_HASH,
    )
    recorded_blocks: list[tuple[str, int]] = []
    _install_live_capture_mocks(
        monkeypatch,
        cl_doc=cl,
        ws_doc=ws,
        curve_snap=curve_snap,
        fluid_snap=fluid_snap,
        recorded_blocks=recorded_blocks,
    )

    now_ms = [1_798_855_000_000]

    def _clock() -> int:
        now_ms[0] += 200
        return now_ms[0]

    http_calls: list[bytes] = []

    def _http_post(_url: str, body: bytes) -> tuple[int, bytes]:
        http_calls.append(body)
        if b"eth_getBlockByNumber" in body:
            return _mock_header_response(
                block_number=BLOCK_SAME,
                block_hash=BLOCK_SAME_HASH,
                parent_hash=BLOCK_SAME_PARENT_HASH,
            )
        return 200, b'{"jsonrpc":"2.0","id":1,"result":"0x"}'

    ledger = tmp_path / "master_ledger.sqlite3"
    ev_dir = tmp_path / "evidence"
    out_json = tmp_path / "live_report.json"
    out_md = tmp_path / "live_report.md"

    rc = cli.main(
        [
            "--live-same-block",
            "--ledger-path",
            str(ledger),
            "--evidence-dir",
            str(ev_dir),
            "--surge-deposits-eth",
            "56,112",
            "--base-fees-gwei",
            "0.25",
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ],
        http_post=_http_post,
        clock=_clock,
        sleep_ms=lambda _: None,
    )
    assert rc == 0
    assert recorded_blocks == [
        ("cl", BLOCK_SAME),
        ("ws", BLOCK_SAME),
        ("curve", BLOCK_SAME),
        ("fluid", BLOCK_SAME),
    ]
    assert len(http_calls) == 14
    for fname in ("cl_probe.json", "wsteth_pools.json", "curve_venues.json", "fluid_probe.json"):
        assert (ev_dir / fname).is_file()

    # Master ledger recorded all 14 reservations BEFORE I/O.
    policy = BudgetPolicy(
        cli.SOURCE_ALIAS, cli.DEFAULT_LIVE_MAX_REQUESTS, cli.DEFAULT_MIN_INTERVAL_MS
    )
    with RpcBudget(ledger, (policy,), read_only=True) as budget:
        assert budget.counts()[cli.SOURCE_ALIAS] == 14

    parsed = strict_json_loads(out_json.read_bytes())
    assert isinstance(parsed, dict)
    assert mod.verify_reth_tri_deep_fluid_disjoint_report(parsed) is True
    assert parsed["provenance"]["capture_mode"] == mod.CAPTURE_MODE_LIVE_SAME_BLOCK
    assert parsed["provenance"]["same_block_all_four"] is True
    assert parsed["provenance"]["max_block_drift"] == 0
    assert parsed["provenance"]["pinned_block_number"] == BLOCK_SAME
    assert parsed["provenance"]["pinned_block_hash"] == BLOCK_SAME_HASH
    assert parsed["provenance"]["rpc_requests_used"] == 14
    assert parsed["rpc_cost_usd_micros"] == 0


def test_cli_live_same_block_preflight_refuses_insufficient_ledger_budget_zero_io(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / "exhausted.sqlite3"
    policy = BudgetPolicy(cli.SOURCE_ALIAS, 14, 100)
    with RpcBudget(ledger, (policy,)) as budget:
        # Spend 1 request -> only 13 left < 14 worst-case required!
        assert budget.reserve_now(cli.SOURCE_ALIAS, clock=lambda: 1_000_000) == 0

    called = [0]

    def _never_called(_url: str, _body: bytes) -> tuple[int, bytes]:
        called[0] += 1
        return 200, b"{}"

    out_json = tmp_path / "out.json"
    rc = cli.main(
        [
            "--live-same-block",
            "--ledger-path",
            str(ledger),
            "--evidence-dir",
            str(tmp_path / "ev"),
            "--max-requests",
            "14",
            "--min-interval-ms",
            "100",
            "--output-json",
            str(out_json),
        ],
        http_post=_never_called,
        clock=lambda: 2_000_000,
        sleep_ms=lambda _: None,
    )
    assert rc == 1
    assert called[0] == 0
    assert not out_json.exists()


def test_cli_live_same_block_http_429_stops_one_shot_and_never_refunds(tmp_path: Path) -> None:
    ledger = tmp_path / "rate_limited.sqlite3"
    calls = [0]

    def _http_429(_url: str, _body: bytes) -> tuple[int, bytes]:
        calls[0] += 1
        return 429, b"rate limited"

    out_json = tmp_path / "out.json"
    rc = cli.main(
        [
            "--live-same-block",
            "--ledger-path",
            str(ledger),
            "--evidence-dir",
            str(tmp_path / "ev"),
            "--output-json",
            str(out_json),
        ],
        http_post=_http_429,
        clock=lambda: 1_000_000,
        sleep_ms=lambda _: None,
    )
    assert rc == 1
    assert calls[0] == 1  # Zero retries!
    assert not out_json.exists()
    # Failed request stays permanently charged on the original ledger.
    policy = BudgetPolicy(
        cli.SOURCE_ALIAS, cli.DEFAULT_LIVE_MAX_REQUESTS, cli.DEFAULT_MIN_INTERVAL_MS
    )
    with RpcBudget(ledger, (policy,), read_only=True) as budget:
        assert budget.counts()[cli.SOURCE_ALIAS] == 1


def test_cli_live_same_block_refuses_reorg_or_cross_block_drift_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cl = _make_cl_probe(block_number=BLOCK_SAME, block_hash=BLOCK_SAME_HASH)
    ws = _make_wsteth_pools_snapshot(block_number=BLOCK_SAME, block_hash=BLOCK_SAME_HASH)
    curve_snap, fluid_snap = _make_raw_curve_and_fluid_snapshots(
        block_number=BLOCK_SAME,
        block_hash=BLOCK_SAME_HASH,
        parent_hash=BLOCK_SAME_PARENT_HASH,
    )
    # Simulate a reorg on Fluid probe (same block number, DIFFERENT block_hash!).
    fluid_snap["block_hash"] = "0x" + "ff" * 32

    recorded: list[tuple[str, int]] = []
    _install_live_capture_mocks(
        monkeypatch,
        cl_doc=cl,
        ws_doc=ws,
        curve_snap=curve_snap,
        fluid_snap=fluid_snap,
        recorded_blocks=recorded,
    )
    now_ms = [1_798_855_000_000]

    def _clock() -> int:
        now_ms[0] += 200
        return now_ms[0]

    def _http_post(_url: str, body: bytes) -> tuple[int, bytes]:
        if b"eth_getBlockByNumber" in body:
            return _mock_header_response(
                block_number=BLOCK_SAME,
                block_hash=BLOCK_SAME_HASH,
                parent_hash=BLOCK_SAME_PARENT_HASH,
            )
        return 200, b'{"jsonrpc":"2.0","id":1,"result":"0x"}'

    out_json = tmp_path / "drift_out.json"
    rc = cli.main(
        [
            "--live-same-block",
            "--ledger-path",
            str(tmp_path / "drift_ledger.sqlite3"),
            "--evidence-dir",
            str(tmp_path / "ev_drift"),
            "--output-json",
            str(out_json),
        ],
        http_post=_http_post,
        clock=_clock,
        sleep_ms=lambda _: None,
    )
    assert rc == 1
    assert not out_json.exists()
    assert not (tmp_path / "ev_drift" / "fluid_probe.json").exists()


def test_cli_live_same_block_explicit_block_number_mismatch_refused(tmp_path: Path) -> None:
    # Requesting --block-number 26762000 when provider returns 26762001 fails closed on Call 1.
    def _wrong_block(_url: str, _body: bytes) -> tuple[int, bytes]:
        return _mock_header_response(
            block_number=BLOCK_SAME + 1,
            block_hash=BLOCK_SAME_HASH,
            parent_hash=BLOCK_SAME_PARENT_HASH,
        )

    out_json = tmp_path / "wrong_blk.json"
    rc = cli.main(
        [
            "--live-same-block",
            "--block-number",
            str(BLOCK_SAME),
            "--ledger-path",
            str(tmp_path / "blk_ledger.sqlite3"),
            "--evidence-dir",
            str(tmp_path / "ev_blk"),
            "--output-json",
            str(out_json),
        ],
        http_post=_wrong_block,
        clock=lambda: 1_000_000,
        sleep_ms=lambda _: None,
    )
    assert rc == 1
    assert not out_json.exists()


def test_cli_live_same_block_refuses_existing_evidence_snapshot_overwrite(tmp_path: Path) -> None:
    ev_dir = tmp_path / "ev_exists"
    ev_dir.mkdir()
    (ev_dir / "fluid_probe.json").write_text("{}", encoding="utf-8")
    rc = cli.main(
        [
            "--live-same-block",
            "--ledger-path",
            str(tmp_path / "ledger.sqlite3"),
            "--evidence-dir",
            str(ev_dir),
            "--output-json",
            str(tmp_path / "out.json"),
        ]
    )
    assert rc == 2


# ---------------------------------------------------------------------------
# Group 8: AST Code-Standard & Safety Hygiene Gates
# ---------------------------------------------------------------------------


def test_ast_zero_future_imports_across_all_three_new_files() -> None:
    root = Path(__file__).resolve().parents[2]
    targets = (
        root / "src" / "oasis_agent" / "fastpath" / "reth_tri_deep_fluid_disjoint.py",
        root / "scripts" / "analyze_reth_tri_deep_fluid_disjoint.py",
        root / "tests" / "unit" / "test_reth_tri_deep_fluid_disjoint.py",
    )
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module != "__future__", f"banned future import in {path}"


def test_ast_zero_floats_zero_asserts_zero_truediv_in_src_and_scripts() -> None:
    root = Path(__file__).resolve().parents[2]
    targets = (
        root / "src" / "oasis_agent" / "fastpath" / "reth_tri_deep_fluid_disjoint.py",
        root / "scripts" / "analyze_reth_tri_deep_fluid_disjoint.py",
    )
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            assert not isinstance(node, ast.Assert), f"assert found in {path}:{node.lineno}"
            assert not isinstance(node, ast.Div), f"true division '/' found in {path}:{node.lineno}"
            if isinstance(node, ast.Constant):
                assert type(node.value) is not float, f"float literal in {path}:{node.lineno}"
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "float"
            ):
                raise AssertionError(f"float() call in {path}:{node.lineno}")
            if isinstance(node, ast.FunctionDef) and node.name != "_contains_float":
                for child in ast.walk(node):
                    if isinstance(child, ast.Name) and child.id == "float":
                        raise AssertionError(
                            f"float referenced outside _contains_float in {path}:{child.lineno}"
                        )


def test_ast_no_scripts_import_in_src_and_no_signing_or_env_reads() -> None:
    root = Path(__file__).resolve().parents[2]
    src_path = root / "src" / "oasis_agent" / "fastpath" / "reth_tri_deep_fluid_disjoint.py"
    cli_path = root / "scripts" / "analyze_reth_tri_deep_fluid_disjoint.py"

    src_tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
    for node in ast.walk(src_tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("scripts"), f"src imports scripts in {src_path}"
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("scripts"), f"src imports scripts in {src_path}"

    banned_modules = {"eth_account", "dotenv", "web3"}
    for path in (src_path, cli_path):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in banned_modules
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in banned_modules
