"""Deterministic unit tests for Wave 64 Track 3 3-Tx Sequential PBS Spec & Bribe Engine."""

import ast
import copy
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath import pbs_bundle as pbs_mod
from oasis_agent.fastpath import reth_curve_venues as curve_mod
from oasis_agent.fastpath import reth_fluid_wsteth_probe as fluid_mod
from oasis_agent.fastpath import reth_tri_deep_3tx_pbs as mod
from oasis_agent.fastpath import reth_tri_deep_curve_eval as eval_mod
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
from oasis_agent.uniswap_v4.liquidity_math import sqrt_price_at_tick
from scripts import build_reth_tri_deep_3tx_shadow_bundle as cli

WAD = 10**18
GWEI = 10**9

BLOCK_SWEEP = 26_761_117
BLOCK_SWEEP_HASH = "0x" + "11" * 32
BLOCK_CURVE = 26_761_120
BLOCK_CURVE_HASH = "0x" + "22" * 32
BLOCK_CURVE_PARENT_HASH = "0x" + "33" * 32
BLOCK_CURVE_TIMESTAMP = 1_798_855_000
BLOCK_FLUID = 26_761_519
BLOCK_FLUID_HASH = "0x" + "44" * 32
BLOCK_FLUID_PARENT_HASH = "0x" + "55" * 32
BLOCK_FLUID_TIMESTAMP = 1_798_859_800
BLOCK_BASE_FEE_WEI = 250_000_000  # 0.25 Gwei
RETH_RATE_WAD = 1_179_000_000_000_000_000  # 1.179 ETH/rETH
STETH_PER_TOKEN_WAD = 1_228_500_000_000_000_000  # 1.2285 ETH/wstETH

SHA_A = "a" * 64
SHA_B = "b" * 64
SHA_C = "c" * 64
CURVE_POOL_ADDR = "0x2570f1bd5d2735314fc102eb12fc1afe9e6e7193"


def _assert_no_floats(obj: object) -> None:
    assert type(obj) is not float
    if isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_floats(k)
            _assert_no_floats(v)
    elif isinstance(obj, list | tuple):
        for item in obj:
            _assert_no_floats(item)


def _write_json(path: Path, payload: dict[str, Any]) -> Path:
    path.write_bytes(canonical_json(payload) + b"\n")
    return path


def _reseal_spec(spec: dict[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in spec.items() if k != "spec_sha256"}
    return {**body, "spec_sha256": sha256_hex(canonical_json(body))}


def _reseal_report(report: dict[str, Any]) -> dict[str, Any]:
    spec = report.get("pbs_bundle_spec")
    if isinstance(spec, dict) and "spec_sha256" in spec:
        report = {**report, "pbs_bundle_spec": _reseal_spec(spec)}
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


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
    ek_ticks = [
        {
            "tick": ek_active_lower - span_idx * 100,
            "liquidity_net": ek_liq if span_idx == 11 else 0,
            "initialized": True,
        }
        for span_idx in range(12)
    ]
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
    cl_probe: dict[str, Any] | None = None,
    wsteth_pools: dict[str, Any] | None = None,
) -> dict[str, Any]:
    size_ladder = curve_mod.DEFAULT_SIZE_LADDER_ETH
    defaults_by_key: dict[str, tuple[int, int, int, dict[int, int | None]]] = {
        "curve_weth_reth_ng": (
            940_000_000_000_000_000,
            4_520_000_000_000_000_000,
            1_000_000,
            {1: 847_900_000_000_000_000, 5: 4_200_000_000_000_000_000},
        ),
        "curve_weth_reth_crypto": (
            12_510_000_000_000_000_000,
            13_790_000_000_000_000_000,
            4_870_000,
            {
                1: 847_500_000_000_000_000,
                5: 4_215_000_000_000_000_000,
                10: 8_340_000_000_000_000_000,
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
            47_340_000_000_000_000_000,
            6_890_000,
            {
                1: 866_000_000_000_000_000,
                5: 4_326_000_000_000_000_000,
                10: 8_645_000_000_000_000_000,
                24: 20_710_000_000_000_000_000,
                28: 24_080_000_000_000_000_000,
                56: None,
            },
        ),
    }

    pools: dict[str, dict[str, Any]] = {}
    for spec in curve_mod.CANONICAL_CURVE_POOLS:
        bal0, bal1, fee_raw, qmap = defaults_by_key[spec.pool_key]
        quotes_dict: dict[str, dict[str, Any]] = {}
        for size_eth in size_ladder:
            if spec.leg_role == curve_mod.ROLE_DIRECT_WETH_RETH:
                in_wei = size_eth * WAD
            else:
                in_wei = curve_mod.compute_wsteth_input_wei(size_eth, STETH_PER_TOKEN_WAD)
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
        "parent_hash": BLOCK_CURVE_PARENT_HASH,
        "block_timestamp": BLOCK_CURVE_TIMESTAMP,
        "base_fee_wei": str(BLOCK_BASE_FEE_WEI),
        "reth_exchange_rate_wad": str(RETH_RATE_WAD),
        "steth_per_token_wad": str(STETH_PER_TOKEN_WAD),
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


def _make_tri_deep_eval_report(
    *,
    surge_deposits_eth: tuple[int, ...] = (56, 84, 112),
    base_fees_wei: tuple[int, ...] = (250_000_000, 500_000_000),
    same_block: bool = False,
) -> dict[str, Any]:
    cl = _make_cl_probe()
    ws = _make_wsteth_pools_snapshot()
    cv = _make_curve_venues_report(
        block_number=BLOCK_SWEEP if same_block else BLOCK_CURVE,
        block_hash=BLOCK_SWEEP_HASH if same_block else BLOCK_CURVE_HASH,
        cl_probe=cl,
        wsteth_pools=ws,
    )
    report = eval_mod.evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        surge_deposits_eth_wei=[s * WAD for s in surge_deposits_eth],
        base_fees_wei=base_fees_wei,
    )
    assert eval_mod.verify_reth_tri_deep_curve_eval_report(report)
    return report


def _u256_word(val: int) -> bytes:
    return val.to_bytes(32, "big")


def _addr_word(addr: str) -> bytes:
    return b"\x00" * 12 + bytes.fromhex(addr[2:])


def _make_fluid_probe_report(
    *,
    block_number: int = BLOCK_FLUID,
    block_hash: str = BLOCK_FLUID_HASH,
    size_ladder_eth: tuple[int, ...] = fluid_mod.DEFAULT_SIZE_LADDER_ETH,
    withdrawable_wsteth_wei: int = 5_740_140_000_000_000_000_000,
    borrowable_wsteth_wei: int = 4_199_660_000_000_000_000_000,
    fluid_vs_ekubo_gas_delta: int = fluid_mod.DEFAULT_FLUID_VS_EKUBO_GAS_DELTA,
) -> dict[str, Any]:
    center_price_1e27 = STETH_PER_TOKEN_WAD * 10**9
    words = [
        _addr_word(fluid_mod.FLUID_WSTETH_ETH_POOL_ADDRESS),
        _addr_word(fluid_mod.WSTETH_ADDRESS),
        _addr_word(fluid_mod.ETH_SENTINEL_ADDRESS),
        _u256_word(100),  # 1.00 bps fee_pips
        _u256_word(center_price_1e27),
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
        _u256_word(withdrawable_wsteth_wei),
        _u256_word(withdrawable_wsteth_wei * 2),
        _u256_word(3_600),
        _u256_word(3_270_860_000_000_000_000_000),
        _u256_word(6_541_720_000_000_000_000_000),
        _u256_word(3_600),
        _u256_word(borrowable_wsteth_wei),
        _u256_word(borrowable_wsteth_wei * 2),
        _u256_word(3_600),
        _u256_word(3_107_310_000_000_000_000_000),
        _u256_word(6_214_620_000_000_000_000_000),
        _u256_word(3_600),
    ]
    decoded_pool = fluid_mod.decode_fluid_pool_reserves_adjusted(b"".join(words))
    # Calibrate wstETH/ETH output to STETH_PER_TOKEN_WAD with 1.0 bps fee & gentle concave impact.
    base_out_per_eth = (WAD * WAD) // STETH_PER_TOKEN_WAD
    quotes_by_size: dict[str, dict[str, Any]] = {}
    for size_eth in size_ladder_eth:
        # 1.0 bps fee + tiny 0.0002 bps/ETH impact (strictly concave & monotonic).
        eff_factor_ppm = 1_000_000 - 100 - (size_eth // 4)
        out_wei = (size_eth * base_out_per_eth * eff_factor_ppm) // 1_000_000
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
        "parent_hash": BLOCK_FLUID_PARENT_HASH,
        "block_timestamp": BLOCK_FLUID_TIMESTAMP,
        "base_fee_wei": str(BLOCK_BASE_FEE_WEI),
        "steth_per_token_wad": str(STETH_PER_TOKEN_WAD),
        "size_ladder_eth": list(size_ladder_eth),
        "fluid_pool": decoded_pool,
        "quotes_by_size_eth": quotes_by_size,
    }
    report = fluid_mod.build_reth_fluid_wsteth_probe_report(
        snapshot=snapshot,
        capture_mode=fluid_mod.CAPTURE_MODE_OFFLINE_SNAPSHOT,
        fluid_vs_ekubo_gas_delta=fluid_vs_ekubo_gas_delta,
    )
    assert fluid_mod.verify_reth_fluid_wsteth_probe_report(report)
    return report


@pytest.fixture(scope="module")
def eval_report_fixture() -> dict[str, Any]:
    return _make_tri_deep_eval_report()


@pytest.fixture(scope="module")
def fluid_probe_fixture() -> dict[str, Any]:
    return _make_fluid_probe_report()


# ---------------------------------------------------------------------------
# Group 1: Pure-Integer Bribe Allocation Engine (0-wei Conservation & Lift)
# ---------------------------------------------------------------------------


def test_bribe_proportional_exact_zero_wei_conservation_prime_weights() -> None:
    alloc = mod.allocate_tri_3tx_bribe(
        tx1_net_before_bribe_wei=100_000_000_000_000_003,
        tx2_net_before_bribe_wei=200_000_000_000_000_007,
        tx3_net_before_bribe_wei=300_000_000_000_000_011,
        bribe_share_bps=9_123,
        policy=mod.BRIBE_POLICY_PROPORTIONAL,
    )
    assert alloc.conservation_drift_wei == 0
    assert alloc.tx1_bribe_wei + alloc.tx2_bribe_wei + alloc.tx3_bribe_wei == (
        alloc.total_policy_bribe_wei
    )
    assert alloc.tx1_net_profit_after_bribe_wei >= 0
    assert alloc.tx2_net_profit_after_bribe_wei >= 0
    assert alloc.tx3_net_profit_after_bribe_wei >= 0
    assert alloc.all_txs_solvent_after_bribe is True
    assert mod.verify_bribe_allocation_3tx(alloc.to_dict())
    _assert_no_floats(alloc.to_dict())


def test_bribe_reverse_waterfall_full_tx3_concentration() -> None:
    alloc = mod.allocate_tri_3tx_bribe(
        tx1_net_before_bribe_wei=5 * WAD // 10,
        tx2_net_before_bribe_wei=5 * WAD // 10,
        tx3_net_before_bribe_wei=10 * WAD // 10,
        bribe_share_bps=4_000,  # 0.8 ETH total <= 1.0 ETH tx3 headroom
        policy=mod.BRIBE_POLICY_REVERSE_WATERFALL,
    )
    assert alloc.total_policy_bribe_wei == 8 * WAD // 10
    assert alloc.tx1_bribe_wei == 0
    assert alloc.tx2_bribe_wei == 0
    assert alloc.tx3_bribe_wei == 8 * WAD // 10
    assert alloc.final_tx3_bribe_share_bps == 10_000
    assert alloc.fully_concentrated_on_tx3 is True
    assert alloc.conservation_drift_wei == 0
    assert alloc.tx3_net_profit_after_bribe_wei == 2 * WAD // 10


def test_bribe_reverse_waterfall_spills_tx3_to_tx2_only() -> None:
    alloc = mod.allocate_tri_3tx_bribe(
        tx1_net_before_bribe_wei=5 * WAD // 10,
        tx2_net_before_bribe_wei=5 * WAD // 10,
        tx3_net_before_bribe_wei=4 * WAD // 10,
        bribe_share_bps=5_000,  # 0.7 ETH total -> 0.4 tx3 + 0.3 tx2 + 0 tx1
        policy=mod.BRIBE_POLICY_REVERSE_WATERFALL,
    )
    assert alloc.tx3_bribe_wei == 4 * WAD // 10
    assert alloc.tx2_bribe_wei == 3 * WAD // 10
    assert alloc.tx1_bribe_wei == 0
    assert alloc.tx3_net_profit_after_bribe_wei == 0
    assert alloc.tx2_net_profit_after_bribe_wei == 2 * WAD // 10
    assert alloc.tx1_net_profit_after_bribe_wei == 5 * WAD // 10
    assert alloc.fully_concentrated_on_tx3 is False
    assert alloc.conservation_drift_wei == 0


def test_bribe_reverse_waterfall_spills_all_three_tx3_tx2_tx1() -> None:
    alloc = mod.allocate_tri_3tx_bribe(
        tx1_net_before_bribe_wei=7 * WAD // 10,
        tx2_net_before_bribe_wei=6 * WAD // 10,
        tx3_net_before_bribe_wei=5 * WAD // 10,
        bribe_share_bps=9_000,  # 1.62 ETH -> 0.5 tx3 + 0.6 tx2 + 0.52 tx1
        policy=mod.BRIBE_POLICY_REVERSE_WATERFALL,
    )
    assert alloc.tx3_bribe_wei == 5 * WAD // 10
    assert alloc.tx2_bribe_wei == 6 * WAD // 10
    assert alloc.tx1_bribe_wei == 52 * WAD // 100
    assert alloc.tx1_bribe_wei + alloc.tx2_bribe_wei + alloc.tx3_bribe_wei == (
        alloc.total_policy_bribe_wei
    )
    assert alloc.tx1_net_profit_after_bribe_wei == 18 * WAD // 100
    assert alloc.tx2_net_profit_after_bribe_wei == 0
    assert alloc.tx3_net_profit_after_bribe_wei == 0


def test_bribe_policy_comparison_exact_concentration_lift_bps() -> None:
    cmp_doc = mod.compare_tri_3tx_bribe_policies(
        tx1_net_before_bribe_wei=6 * WAD // 10,
        tx2_net_before_bribe_wei=6 * WAD // 10,
        tx3_net_before_bribe_wei=8 * WAD // 10,
        bribe_share_bps=4_000,
    )
    # Proportional tx3 share = 40% (4000 bps); Reverse waterfall tx3 share = 100% (10000 bps).
    assert cmp_doc["proportional_tx3_share_bps"] == 4_000
    assert cmp_doc["reverse_waterfall_tx3_share_bps"] == 10_000
    assert cmp_doc["bribe_concentration_lift_bps"] == 6_000
    assert cmp_doc["reverse_waterfall_tx3_bribe_delta_wei"] == (
        cmp_doc["reverse_waterfall_tx3_bribe_wei"] - cmp_doc["proportional_tx3_bribe_wei"]
    )


def test_bribe_zero_bps_and_10000_bps_boundary() -> None:
    zero = mod.allocate_tri_3tx_bribe(
        tx1_net_before_bribe_wei=WAD,
        tx2_net_before_bribe_wei=WAD,
        tx3_net_before_bribe_wei=WAD,
        bribe_share_bps=0,
        policy=mod.BRIBE_POLICY_REVERSE_WATERFALL,
    )
    assert zero.total_policy_bribe_wei == 0
    assert (zero.tx1_bribe_wei, zero.tx2_bribe_wei, zero.tx3_bribe_wei) == (0, 0, 0)
    assert zero.final_tx3_bribe_share_bps == 0
    assert zero.fully_concentrated_on_tx3 is False

    full = mod.allocate_tri_3tx_bribe(
        tx1_net_before_bribe_wei=WAD,
        tx2_net_before_bribe_wei=2 * WAD,
        tx3_net_before_bribe_wei=3 * WAD,
        bribe_share_bps=10_000,
        policy=mod.BRIBE_POLICY_REVERSE_WATERFALL,
    )
    assert full.total_policy_bribe_wei == 6 * WAD
    assert (full.tx1_bribe_wei, full.tx2_bribe_wei, full.tx3_bribe_wei) == (WAD, 2 * WAD, 3 * WAD)
    assert full.combined_net_profit_after_bribe_wei == 0
    assert full.all_txs_solvent_after_bribe is True


def test_bribe_uint64_headroom_cap_spills_cleanly_in_both_policies() -> None:
    huge_tx3 = mod.UINT64_MAX + 4 * WAD
    for policy in (mod.BRIBE_POLICY_PROPORTIONAL, mod.BRIBE_POLICY_REVERSE_WATERFALL):
        alloc = mod.allocate_tri_3tx_bribe(
            tx1_net_before_bribe_wei=5 * WAD,
            tx2_net_before_bribe_wei=5 * WAD,
            tx3_net_before_bribe_wei=huge_tx3,
            bribe_share_bps=8_000,
            policy=policy,
        )
        assert alloc.tx3_headroom_wei == mod.UINT64_MAX
        assert alloc.tx3_bribe_wei <= mod.UINT64_MAX
        assert alloc.tx1_bribe_wei <= alloc.tx1_headroom_wei
        assert alloc.tx2_bribe_wei <= alloc.tx2_headroom_wei
        assert alloc.conservation_drift_wei == 0
        assert alloc.tx1_bribe_wei + alloc.tx2_bribe_wei + alloc.tx3_bribe_wei == (
            alloc.total_policy_bribe_wei
        )
        assert mod.verify_bribe_allocation_3tx(alloc.to_dict())


def test_bribe_rejects_insolvent_leg_overflow_bool_float_and_bad_policy() -> None:
    with pytest.raises(ValueError, match=">= 0"):
        mod.allocate_tri_3tx_bribe(
            tx1_net_before_bribe_wei=WAD,
            tx2_net_before_bribe_wei=WAD,
            tx3_net_before_bribe_wei=-1,
            bribe_share_bps=5_000,
        )
    with pytest.raises(ValueError, match="exceeds combined per-tx"):
        mod.allocate_tri_3tx_bribe(
            tx1_net_before_bribe_wei=mod.UINT64_MAX + WAD,
            tx2_net_before_bribe_wei=mod.UINT64_MAX + WAD,
            tx3_net_before_bribe_wei=mod.UINT64_MAX + WAD,
            bribe_share_bps=10_000,
        )
    with pytest.raises(TypeError, match="strict int"):
        mod.allocate_tri_3tx_bribe(
            tx1_net_before_bribe_wei=True,
            tx2_net_before_bribe_wei=WAD,
            tx3_net_before_bribe_wei=WAD,
            bribe_share_bps=5_000,
        )
    with pytest.raises(ValueError, match="policy must be one of"):
        mod.allocate_tri_3tx_bribe(
            tx1_net_before_bribe_wei=WAD,
            tx2_net_before_bribe_wei=WAD,
            tx3_net_before_bribe_wei=WAD,
            bribe_share_bps=5_000,
            policy="naive_equal",
        )


def test_bribe_zero_tx3_headroom_spills_100_percent_to_tx2_and_tx1() -> None:
    alloc = mod.allocate_tri_3tx_bribe(
        tx1_net_before_bribe_wei=2 * WAD,
        tx2_net_before_bribe_wei=2 * WAD,
        tx3_net_before_bribe_wei=0,
        bribe_share_bps=7_500,
        policy=mod.BRIBE_POLICY_REVERSE_WATERFALL,
    )
    assert alloc.tx3_bribe_wei == 0
    assert alloc.tx2_bribe_wei == 2 * WAD
    assert alloc.tx1_bribe_wei == WAD
    assert alloc.final_tx3_bribe_share_bps == 0
    assert alloc.conservation_drift_wei == 0


# ---------------------------------------------------------------------------
# Group 2: 5-Pool Disjointness Ledger & Shared-Pool Depletion Accounting
# ---------------------------------------------------------------------------


def test_5pool_disjointness_ledger_fluid_mode_passes_3_of_3_admission() -> None:
    ledger = mod.build_5pool_disjointness_ledger(
        architecture_mode=mod.MODE_TRI_DEEP_FLUID_DISJOINT_3TX,
        tx1_pool_keys=(mod.POOL_KEY_EKUBO_ETH_RETH,),
        tx2_pool_keys=(mod.POOL_KEY_EKUBO_ETH_WSTETH, mod.POOL_KEY_UNIV4_WSTETH_RETH),
        tx3_pool_keys=(mod.POOL_KEY_FLUID_WSTETH_ETH_DEX1, mod.POOL_KEY_CURVE_WSTETH_RETH_CRYPTO),
        tx1_pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        tx2_pool_ids=(q2.EKUBO_ETH_WSTETH_POOL_ID, q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID),
        tx3_pool_ids=(fluid_mod.FLUID_WSTETH_ETH_POOL_ADDRESS, CURVE_POOL_ADDR),
        sequential_depletion_accounted=False,  # disjoint mode has 0 shared pools
        block_number=BLOCK_FLUID,
        block_hash=BLOCK_FLUID_HASH,
        exchange_rate_wad=RETH_RATE_WAD,
        base_fee_wei=BLOCK_BASE_FEE_WEI,
        bribe_share_bps=9_000,
        tx1_reth_burned_wei=10 * WAD,
        tx1_eth_in_wei=11 * WAD,
        tx1_gas_used=181_900,
        tx2_reth_burned_wei=10 * WAD,
        tx2_eth_in_wei=11 * WAD,
        tx2_gas_used=271_555,
        tx3_reth_burned_wei=10 * WAD,
        tx3_eth_in_wei=11 * WAD,
        tx3_gas_used=515_000,
    )
    assert ledger["unique_pool_count"] == 5
    assert ledger["pool_overlap_count"] == 0
    assert ledger["all_legs_pool_disjoint"] is True
    assert ledger["shared_pools"] == []
    assert ledger["self_bid_collisions_admitted"] == 0
    assert all(item["anti_self_bid_admitted"] is True for item in ledger["tx_pool_assignments"])
    assert mod.verify_5pool_disjointness_ledger(ledger)


def test_5pool_disjointness_ledger_shared_ekubo_requires_sequential_depletion() -> None:
    kwargs: dict[str, Any] = {
        "architecture_mode": mod.MODE_TRI_DEEP_SHARED_EKUBO_3TX,
        "tx1_pool_keys": (mod.POOL_KEY_EKUBO_ETH_RETH,),
        "tx2_pool_keys": (mod.POOL_KEY_EKUBO_ETH_WSTETH, mod.POOL_KEY_UNIV4_WSTETH_RETH),
        "tx3_pool_keys": (mod.POOL_KEY_EKUBO_ETH_WSTETH, mod.POOL_KEY_CURVE_WSTETH_RETH_CRYPTO),
        "tx1_pool_ids": (EKUBO_ETH_RETH_POOL_ID,),
        "tx2_pool_ids": (q2.EKUBO_ETH_WSTETH_POOL_ID, q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID),
        "tx3_pool_ids": (q2.EKUBO_ETH_WSTETH_POOL_ID, CURVE_POOL_ADDR),
        "block_number": BLOCK_CURVE,
        "block_hash": BLOCK_CURVE_HASH,
        "exchange_rate_wad": RETH_RATE_WAD,
        "base_fee_wei": BLOCK_BASE_FEE_WEI,
        "bribe_share_bps": 9_000,
        "tx1_reth_burned_wei": 10 * WAD,
        "tx1_eth_in_wei": 11 * WAD,
        "tx1_gas_used": 181_900,
        "tx2_reth_burned_wei": 10 * WAD,
        "tx2_eth_in_wei": 11 * WAD,
        "tx2_gas_used": 271_555,
        "tx3_reth_burned_wei": 10 * WAD,
        "tx3_eth_in_wei": 11 * WAD,
        "tx3_gas_used": 470_000,
    }
    # Naive independent quoting MUST be rejected fail-closed!
    with pytest.raises(ValueError, match="sequential_depletion_accounted=True"):
        mod.build_5pool_disjointness_ledger(sequential_depletion_accounted=False, **kwargs)

    ledger = mod.build_5pool_disjointness_ledger(sequential_depletion_accounted=True, **kwargs)
    assert ledger["unique_pool_count"] == 4
    assert ledger["pool_overlap_count"] == 1
    assert ledger["all_legs_pool_disjoint"] is False
    assert ledger["shared_pools"] == [mod.POOL_KEY_EKUBO_ETH_WSTETH]
    assert ledger["sequential_depletion_accounted"] is True
    assert ledger["self_bid_collisions_admitted"] == 0
    assert ledger["tx_pool_assignments"][2]["anti_self_bid_admitted"] is False
    assert ledger["tx_pool_assignments"][2]["anti_self_bid_reason"] == "shared_pool_contention"
    assert ledger["tx_pool_assignments"][2]["conflicting_pool_keys"] == [
        mod.POOL_KEY_EKUBO_ETH_WSTETH
    ]
    assert mod.verify_5pool_disjointness_ledger(ledger)


def test_5pool_disjointness_rejects_duplicate_onchain_pool_id_in_fluid_mode() -> None:
    with pytest.raises(ValueError, match="5-pool disjointness invariant"):
        mod.build_5pool_disjointness_ledger(
            architecture_mode=mod.MODE_TRI_DEEP_FLUID_DISJOINT_3TX,
            tx1_pool_keys=(mod.POOL_KEY_EKUBO_ETH_RETH,),
            tx2_pool_keys=(mod.POOL_KEY_EKUBO_ETH_WSTETH, mod.POOL_KEY_UNIV4_WSTETH_RETH),
            tx3_pool_keys=(
                mod.POOL_KEY_FLUID_WSTETH_ETH_DEX1,
                mod.POOL_KEY_CURVE_WSTETH_RETH_CRYPTO,
            ),
            tx1_pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
            tx2_pool_ids=(q2.EKUBO_ETH_WSTETH_POOL_ID, q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID),
            # Sneak duplicate Ekubo pool ID under fluid pool key!
            tx3_pool_ids=(q2.EKUBO_ETH_WSTETH_POOL_ID, CURVE_POOL_ADDR),
            sequential_depletion_accounted=True,
            block_number=BLOCK_FLUID,
            block_hash=BLOCK_FLUID_HASH,
            exchange_rate_wad=RETH_RATE_WAD,
            base_fee_wei=BLOCK_BASE_FEE_WEI,
            bribe_share_bps=9_000,
            tx1_reth_burned_wei=10 * WAD,
            tx1_eth_in_wei=11 * WAD,
            tx1_gas_used=181_900,
            tx2_reth_burned_wei=10 * WAD,
            tx2_eth_in_wei=11 * WAD,
            tx2_gas_used=271_555,
            tx3_reth_burned_wei=10 * WAD,
            tx3_eth_in_wei=11 * WAD,
            tx3_gas_used=515_000,
        )


# ---------------------------------------------------------------------------
# Group 3: Non-Splitting 3-Tx PBS Builder Bundle Spec (All 4 Builders)
# ---------------------------------------------------------------------------


def test_unsigned_3tx_pbs_spec_all_four_builders_and_non_splitting_guarantees() -> None:
    spec = mod.build_unsigned_sequential_3tx_pbs_bundle_spec(
        architecture_mode=mod.MODE_TRI_DEEP_FLUID_DISJOINT_3TX,
        state_block_number=BLOCK_FLUID,
        timestamp=BLOCK_FLUID_TIMESTAMP,
        base_nonce=42,
        tx1_intent_sha256=SHA_A,
        tx2_intent_sha256=SHA_B,
        tx3_intent_sha256=SHA_C,
        bribe_policy=mod.BRIBE_POLICY_REVERSE_WATERFALL,
        tx1_bribe_wei=0,
        tx2_bribe_wei=0,
        tx3_bribe_wei=500_000_000_000_000_000,
    )
    doc = spec.to_dict()
    assert mod.verify_unsigned_sequential_3tx_pbs_bundle_spec(doc)
    assert doc["tx_count"] == 3
    assert doc["revertingTxHashes"] == []
    assert doc["droppingTxHashes"] == []
    assert doc["canRevert"] == [False, False, False]
    assert doc["strict_sequential_nonces"] is True
    assert (doc["tx1_nonce"], doc["tx2_nonce"], doc["tx3_nonce"]) == (42, 43, 44)
    assert doc["unsigned_only"] is True
    assert doc["raw_signed_tx_present"] is False
    assert doc["broadcast_attempted"] is False

    # Refund alignment: Titan refundIndex=2 & Beaverbuild refundTxHashes=[tx3_placeholder_hash].
    refund = doc["refund_recipient_alignment"]
    assert refund["refundIndex"] == 2
    assert refund["refundTxHashes"] == [doc["tx3_placeholder_hash"]]
    assert refund["alignment_status"] == mod.REFUND_ALIGNMENT_FULLY_CONCENTRATED_TX3

    # All 4 canonical builders present and matched to pbs_bundle.DEFAULT_PBS_BUILDERS_BY_NAME.
    assert doc["builder_targets"] == ["titan", "beaverbuild", "buildernet", "flashbots"]
    for builder in mod.CANONICAL_3TX_PBS_BUILDERS:
        bp = doc["builder_previews"][builder]
        endpoint = pbs_mod.DEFAULT_PBS_BUILDERS_BY_NAME[builder]
        assert bp["rpc_url"] == endpoint.rpc_url
        assert bp["protocol"] == endpoint.protocol
        assert bp["revertingTxHashes"] == []
        assert bp["droppingTxHashes"] == []
        assert bp["canRevert"] == [False, False, False]
        assert bp["unsigned_only"] is True
        assert bp["broadcast_attempted"] is False
    assert doc["builder_previews"]["titan"]["refundIndex"] == 2
    assert doc["builder_previews"]["beaverbuild"]["refundTxHashes"] == [doc["tx3_placeholder_hash"]]
    _assert_no_floats(doc)


def test_unsigned_3tx_pbs_spec_refund_alignment_statuses_and_nonce_max_bound() -> None:
    zero_spec = mod.build_unsigned_sequential_3tx_pbs_bundle_spec(
        architecture_mode=mod.MODE_TRI_DEEP_SHARED_EKUBO_3TX,
        state_block_number=BLOCK_CURVE,
        timestamp=BLOCK_CURVE_TIMESTAMP,
        base_nonce=mod.MAX_BASE_NONCE,
        tx1_intent_sha256=SHA_A,
        tx2_intent_sha256=SHA_B,
        tx3_intent_sha256=SHA_C,
        bribe_policy=mod.BRIBE_POLICY_PROPORTIONAL,
        tx1_bribe_wei=0,
        tx2_bribe_wei=0,
        tx3_bribe_wei=0,
        builder_targets=("titan", "beaverbuild"),
    )
    assert zero_spec.tx3_nonce == mod.UINT64_MAX
    assert zero_spec.refund_recipient_alignment["alignment_status"] == (
        mod.REFUND_ALIGNMENT_ZERO_BRIBE
    )

    tail_spec = mod.build_unsigned_sequential_3tx_pbs_bundle_spec(
        architecture_mode=mod.MODE_TRI_DEEP_SHARED_EKUBO_3TX,
        state_block_number=BLOCK_CURVE,
        timestamp=BLOCK_CURVE_TIMESTAMP,
        base_nonce=0,
        tx1_intent_sha256=SHA_A,
        tx2_intent_sha256=SHA_B,
        tx3_intent_sha256=SHA_C,
        bribe_policy=mod.BRIBE_POLICY_REVERSE_WATERFALL,
        tx1_bribe_wei=0,
        tx2_bribe_wei=100,
        tx3_bribe_wei=300,
    )
    assert tail_spec.refund_recipient_alignment["alignment_status"] == (
        mod.REFUND_ALIGNMENT_TAIL_SPILL_TX3_TX2
    )

    dist_spec = mod.build_unsigned_sequential_3tx_pbs_bundle_spec(
        architecture_mode=mod.MODE_TRI_DEEP_SHARED_EKUBO_3TX,
        state_block_number=BLOCK_CURVE,
        timestamp=BLOCK_CURVE_TIMESTAMP,
        base_nonce=0,
        tx1_intent_sha256=SHA_A,
        tx2_intent_sha256=SHA_B,
        tx3_intent_sha256=SHA_C,
        bribe_policy=mod.BRIBE_POLICY_PROPORTIONAL,
        tx1_bribe_wei=100,
        tx2_bribe_wei=200,
        tx3_bribe_wei=300,
    )
    assert dist_spec.refund_recipient_alignment["alignment_status"] == (
        mod.REFUND_ALIGNMENT_DISTRIBUTED_3TX
    )


def test_unsigned_3tx_pbs_spec_rejects_nonce_overflow_and_invalid_builders() -> None:
    with pytest.raises(ValueError, match="base_nonce"):
        mod.build_unsigned_sequential_3tx_pbs_bundle_spec(
            architecture_mode=mod.MODE_TRI_DEEP_FLUID_DISJOINT_3TX,
            state_block_number=BLOCK_FLUID,
            timestamp=BLOCK_FLUID_TIMESTAMP,
            base_nonce=mod.MAX_BASE_NONCE + 1,
            tx1_intent_sha256=SHA_A,
            tx2_intent_sha256=SHA_B,
            tx3_intent_sha256=SHA_C,
            bribe_policy=mod.BRIBE_POLICY_PROPORTIONAL,
            tx1_bribe_wei=1,
            tx2_bribe_wei=1,
            tx3_bribe_wei=1,
        )
    with pytest.raises(ValueError, match="builder_targets"):
        mod.build_unsigned_sequential_3tx_pbs_bundle_spec(
            architecture_mode=mod.MODE_TRI_DEEP_FLUID_DISJOINT_3TX,
            state_block_number=BLOCK_FLUID,
            timestamp=BLOCK_FLUID_TIMESTAMP,
            base_nonce=0,
            tx1_intent_sha256=SHA_A,
            tx2_intent_sha256=SHA_B,
            tx3_intent_sha256=SHA_C,
            bribe_policy=mod.BRIBE_POLICY_PROPORTIONAL,
            tx1_bribe_wei=1,
            tx2_bribe_wei=1,
            tx3_bribe_wei=1,
            builder_targets=("unknown_builder",),
        )
    with pytest.raises(ValueError, match="duplicate builder"):
        mod.build_unsigned_sequential_3tx_pbs_bundle_spec(
            architecture_mode=mod.MODE_TRI_DEEP_FLUID_DISJOINT_3TX,
            state_block_number=BLOCK_FLUID,
            timestamp=BLOCK_FLUID_TIMESTAMP,
            base_nonce=0,
            tx1_intent_sha256=SHA_A,
            tx2_intent_sha256=SHA_B,
            tx3_intent_sha256=SHA_C,
            bribe_policy=mod.BRIBE_POLICY_PROPORTIONAL,
            tx1_bribe_wei=1,
            tx2_bribe_wei=1,
            tx3_bribe_wei=1,
            builder_targets=("titan", "titan"),
        )


# ---------------------------------------------------------------------------
# Group 4: Fluid Conservative Oracle & End-to-End 3-Tx Orchestrator
# ---------------------------------------------------------------------------


def test_fluid_conservative_oracle_exact_knot_interior_and_no_extrapolation(
    fluid_probe_fixture: dict[str, Any],
) -> None:
    rows = fluid_probe_fixture["ladder_quotes"]
    row_28 = next(r for r in rows if r["size_eth"] == 28)
    row_56 = next(r for r in rows if r["size_eth"] == 56)
    row_112 = next(r for r in rows if r["size_eth"] == 112)
    w_28 = int(row_28["fluid_wsteth_out_wei"], 10)
    w_56 = int(row_56["fluid_wsteth_out_wei"], 10)
    w_112 = int(row_112["fluid_wsteth_out_wei"], 10)

    # Exact knot hit reproduces exact ETH input with 0-wei drift.
    q_exact = mod.quote_fluid_first_hop_conservative_eth_in_wei(
        fluid_probe_fixture, wsteth_needed_wei=w_28
    )
    assert q_exact["fluid_disjoint_tx3_eth_in_wei"] == 28 * WAD
    assert q_exact["extrapolation_permitted"] is False

    # Interior midpoint uses ceiling division (strictly conservative upper bound on cost).
    w_mid = (w_28 + w_56) // 2 + 1
    q_mid = mod.quote_fluid_first_hop_conservative_eth_in_wei(
        fluid_probe_fixture, wsteth_needed_wei=w_mid
    )
    assert 28 * WAD < q_mid["fluid_disjoint_tx3_eth_in_wei"] < 56 * WAD

    # Extrapolation beyond highest verified knot is strictly forbidden!
    with pytest.raises(ValueError, match="extrapolation is forbidden"):
        mod.quote_fluid_first_hop_conservative_eth_in_wei(
            fluid_probe_fixture, wsteth_needed_wei=w_112 + 1
        )


def test_e2e_shared_ekubo_3tx_both_bribe_policies(eval_report_fixture: dict[str, Any]) -> None:
    rep_prop = mod.build_tri_deep_3tx_shadow_bundle_from_eval(
        tri_deep_eval=eval_report_fixture,
        surge_deposit_eth_wei=112 * WAD,
        base_fee_wei=250_000_000,
        bribe_policy=mod.BRIBE_POLICY_PROPORTIONAL,
        base_nonce=10,
    )
    rep_rw = mod.build_tri_deep_3tx_shadow_bundle_from_eval(
        tri_deep_eval=eval_report_fixture,
        surge_deposit_eth_wei=112 * WAD,
        base_fee_wei=250_000_000,
        bribe_policy=mod.BRIBE_POLICY_REVERSE_WATERFALL,
        base_nonce=10,
    )
    for rep in (rep_prop, rep_rw):
        assert mod.verify_tri_deep_3tx_shadow_bundle_report(rep)
        assert rep["architecture_mode"] == mod.MODE_TRI_DEEP_SHARED_EKUBO_3TX
        assert rep["fluid_first_hop_model"] is None
        assert rep["disjointness_ledger"]["unique_pool_count"] == 4
        assert rep["disjointness_ledger"]["pool_overlap_count"] == 1
        assert rep["disjointness_ledger"]["shared_pools"] == [mod.POOL_KEY_EKUBO_ETH_WSTETH]
        assert rep["disjointness_ledger"]["all_legs_pool_disjoint"] is False
        assert rep["disjointness_ledger"]["sequential_depletion_accounted"] is True
        assert rep["disjointness_ledger"]["self_bid_collisions_admitted"] == 0
        assert rep["bribe_allocation"]["conservation_drift_wei"] == 0
        assert rep["bribe_allocation"]["all_txs_solvent_after_bribe"] is True
        assert rep["pbs_bundle_spec"]["tx_nonces"] == [10, 11, 12]
        _assert_no_floats(rep)

    # Reverse waterfall concentrates strictly more bribe onto tx3 than proportional!
    assert (
        rep_rw["bribe_allocation"]["tx3_bribe_wei"] > rep_prop["bribe_allocation"]["tx3_bribe_wei"]
    )
    assert rep_rw["summary"]["bribe_concentration_lift_bps"] > 0
    assert (
        rep_rw["summary"]["bribe_concentration_lift_bps"]
        == rep_rw["bribe_allocation"]["final_tx3_bribe_share_bps"]
        - rep_prop["bribe_allocation"]["final_tx3_bribe_share_bps"]
    )


def test_e2e_fluid_disjoint_3tx_5pool_disjoint_and_markdown(
    eval_report_fixture: dict[str, Any],
    fluid_probe_fixture: dict[str, Any],
) -> None:
    report = mod.build_tri_deep_3tx_shadow_bundle_from_eval(
        tri_deep_eval=eval_report_fixture,
        fluid_probe=fluid_probe_fixture,
        surge_deposit_eth_wei=112 * WAD,
        base_fee_wei=250_000_000,
        bribe_policy=mod.BRIBE_POLICY_REVERSE_WATERFALL,
        bribe_share_bps=9_000,
        base_nonce=5,
    )
    assert mod.verify_tri_deep_3tx_shadow_bundle_report(report)
    assert report["architecture_mode"] == mod.MODE_TRI_DEEP_FLUID_DISJOINT_3TX
    assert report["disjointness_ledger"]["unique_pool_count"] == 5
    assert report["disjointness_ledger"]["pool_overlap_count"] == 0
    assert report["disjointness_ledger"]["all_legs_pool_disjoint"] is True
    assert report["disjointness_ledger"]["shared_pools"] == []
    assert report["disjointness_ledger"]["self_bid_collisions_admitted"] == 0
    assert report["fluid_first_hop_model"] is not None
    assert report["fluid_first_hop_model"]["pool_key"] == mod.POOL_KEY_FLUID_WSTETH_ETH_DEX1
    assert report["fluid_first_hop_model"]["extrapolation_permitted"] is False
    assert report["provenance"]["timestamp_source"] == mod.TIMESTAMP_SOURCE_FLUID_HEADER
    assert report["provenance"]["reference_timestamp"] == BLOCK_FLUID_TIMESTAMP
    assert report["pbs_bundle_spec"]["tx_order"] == [
        "ekubo_direct",
        "ekubo_wsteth_univ4",
        "fluid_wsteth_curve",
    ]
    _assert_no_floats(report)

    md = mod.render_tri_deep_3tx_shadow_bundle_markdown(report)
    assert "tri_deep_fluid_disjoint_3tx" in md
    assert "reverse_waterfall_final_tx" in md
    assert "refundIndex=2" in md
    assert "fluid_wsteth_eth_dex1" in md
    assert "rpc_cost_usd_micros=0" in md


def test_e2e_rejects_mode_conflict_tampered_inputs_and_missing_cell(
    eval_report_fixture: dict[str, Any],
    fluid_probe_fixture: dict[str, Any],
) -> None:
    with pytest.raises(ValueError, match="conflicts with fluid_probe"):
        mod.build_tri_deep_3tx_shadow_bundle_from_eval(
            tri_deep_eval=eval_report_fixture,
            surge_deposit_eth_wei=112 * WAD,
            base_fee_wei=250_000_000,
            architecture_mode=mod.MODE_TRI_DEEP_FLUID_DISJOINT_3TX,
        )
    with pytest.raises(ValueError, match="conflicts with fluid_probe"):
        mod.build_tri_deep_3tx_shadow_bundle_from_eval(
            tri_deep_eval=eval_report_fixture,
            fluid_probe=fluid_probe_fixture,
            surge_deposit_eth_wei=112 * WAD,
            base_fee_wei=250_000_000,
            architecture_mode=mod.MODE_TRI_DEEP_SHARED_EKUBO_3TX,
        )
    with pytest.raises(ValueError, match="not found in tri_deep_eval"):
        mod.build_tri_deep_3tx_shadow_bundle_from_eval(
            tri_deep_eval=eval_report_fixture,
            surge_deposit_eth_wei=999 * WAD,
            base_fee_wei=250_000_000,
        )
    bad_eval = copy.deepcopy(eval_report_fixture)
    bad_eval["rpc_cost_usd_micros"] = 1
    with pytest.raises(ValueError, match="tri_deep_eval failed fail-closed verification"):
        mod.build_tri_deep_3tx_shadow_bundle_from_eval(
            tri_deep_eval=bad_eval,
            surge_deposit_eth_wei=112 * WAD,
            base_fee_wei=250_000_000,
        )
    bad_fluid = copy.deepcopy(fluid_probe_fixture)
    bad_fluid["execution_eligible"] = True
    with pytest.raises(ValueError, match="fluid_probe failed fail-closed verification"):
        mod.build_tri_deep_3tx_shadow_bundle_from_eval(
            tri_deep_eval=eval_report_fixture,
            fluid_probe=bad_fluid,
            surge_deposit_eth_wei=112 * WAD,
            base_fee_wei=250_000_000,
        )


def test_markdown_renderer_refuses_tampered_report(
    eval_report_fixture: dict[str, Any],
) -> None:
    report = mod.build_tri_deep_3tx_shadow_bundle_from_eval(
        tri_deep_eval=eval_report_fixture,
        surge_deposit_eth_wei=112 * WAD,
        base_fee_wei=250_000_000,
    )
    bad = copy.deepcopy(report)
    bad["unsigned_only"] = False
    with pytest.raises(ValueError, match="refusing to render"):
        mod.render_tri_deep_3tx_shadow_bundle_markdown(bad)


# ---------------------------------------------------------------------------
# Group 5: 35+ Fail-Closed Tamper Cases (Raw & Resealed Verification Matrix)
# ---------------------------------------------------------------------------


def _tamper_raw_digest(r: dict[str, Any]) -> dict[str, Any]:
    r["parameters"]["base_nonce"] = 999
    return r  # deliberately NOT resealed


def _tamper_spec_reverting_tx_hashes(r: dict[str, Any]) -> dict[str, Any]:
    r["pbs_bundle_spec"]["revertingTxHashes"] = ["0x" + "ab" * 32]
    return _reseal_report(r)


def _tamper_spec_dropping_tx_hashes(r: dict[str, Any]) -> dict[str, Any]:
    r["pbs_bundle_spec"]["droppingTxHashes"] = ["0x" + "cd" * 32]
    return _reseal_report(r)


def _tamper_spec_can_revert_tx2(r: dict[str, Any]) -> dict[str, Any]:
    r["pbs_bundle_spec"]["canRevert"] = [False, True, False]
    return _reseal_report(r)


def _tamper_spec_can_revert_tx3(r: dict[str, Any]) -> dict[str, Any]:
    r["pbs_bundle_spec"]["canRevert"] = [False, False, True]
    return _reseal_report(r)


def _tamper_spec_allow_partial(r: dict[str, Any]) -> dict[str, Any]:
    r["pbs_bundle_spec"]["allow_partial_inclusion"] = True
    return _reseal_report(r)


def _tamper_titan_reverting_hashes(r: dict[str, Any]) -> dict[str, Any]:
    r["pbs_bundle_spec"]["builder_previews"]["titan"]["revertingTxHashes"] = ["0x" + "11" * 32]
    return _reseal_report(r)


def _tamper_beaver_dropping_hashes(r: dict[str, Any]) -> dict[str, Any]:
    r["pbs_bundle_spec"]["builder_previews"]["beaverbuild"]["droppingTxHashes"] = ["0x" + "22" * 32]
    return _reseal_report(r)


def _tamper_buildernet_body_can_revert(r: dict[str, Any]) -> dict[str, Any]:
    r["pbs_bundle_spec"]["builder_previews"]["buildernet"]["body"][2]["canRevert"] = True
    return _reseal_report(r)


def _tamper_flashbots_method_send_bundle(r: dict[str, Any]) -> dict[str, Any]:
    r["pbs_bundle_spec"]["builder_previews"]["flashbots"]["method"] = "mev_sendBundle"
    return _reseal_report(r)


def _tamper_titan_wrong_refund_index(r: dict[str, Any]) -> dict[str, Any]:
    r["pbs_bundle_spec"]["builder_previews"]["titan"]["refundIndex"] = 1
    return _reseal_report(r)


def _tamper_beaver_wrong_refund_tx_hashes(r: dict[str, Any]) -> dict[str, Any]:
    tx2_hash = r["pbs_bundle_spec"]["tx2_placeholder_hash"]
    r["pbs_bundle_spec"]["builder_previews"]["beaverbuild"]["refundTxHashes"] = [tx2_hash]
    return _reseal_report(r)


def _tamper_refund_alignment_index(r: dict[str, Any]) -> dict[str, Any]:
    r["pbs_bundle_spec"]["refund_recipient_alignment"]["refundIndex"] = 0
    return _reseal_report(r)


def _tamper_nonce_discontinuity_spec(r: dict[str, Any]) -> dict[str, Any]:
    r["pbs_bundle_spec"]["tx3_nonce"] = r["pbs_bundle_spec"]["tx2_nonce"] + 2
    r["pbs_bundle_spec"]["tx_nonces"] = [
        r["pbs_bundle_spec"]["tx1_nonce"],
        r["pbs_bundle_spec"]["tx2_nonce"],
        r["pbs_bundle_spec"]["tx3_nonce"],
    ]
    return _reseal_report(r)


def _tamper_nonce_discontinuity_leg(r: dict[str, Any]) -> dict[str, Any]:
    r["legs"][1]["nonce"] = r["legs"][0]["nonce"] + 5
    return _reseal_report(r)


def _tamper_strict_sequential_nonces_false(r: dict[str, Any]) -> dict[str, Any]:
    r["pbs_bundle_spec"]["strict_sequential_nonces"] = False
    return _reseal_report(r)


def _tamper_bribe_1wei_drift_tx3(r: dict[str, Any]) -> dict[str, Any]:
    r["bribe_allocation"]["tx3_bribe_wei"] += 1
    r["bribe_allocation"]["sum_tx_bribes_wei"] += 1
    return _reseal_report(r)


def _tamper_bribe_1wei_shift_tx1_to_tx3(r: dict[str, Any]) -> dict[str, Any]:
    if r["bribe_allocation"]["tx1_bribe_wei"] > 0:
        r["bribe_allocation"]["tx1_bribe_wei"] -= 1
        r["bribe_allocation"]["tx3_bribe_wei"] += 1
    else:
        r["bribe_allocation"]["tx3_bribe_wei"] -= 1
        r["bribe_allocation"]["tx1_bribe_wei"] += 1
    return _reseal_report(r)


def _tamper_bribe_solvency_breach_negative_after(r: dict[str, Any]) -> dict[str, Any]:
    r["bribe_allocation"]["tx3_bribe_wei"] = r["bribe_allocation"]["tx3_headroom_wei"] + 1
    r["bribe_allocation"]["tx3_net_profit_after_bribe_wei"] = -1
    r["bribe_allocation"]["all_txs_solvent_after_bribe"] = False
    return _reseal_report(r)


def _tamper_bribe_swap_policy_label(r: dict[str, Any]) -> dict[str, Any]:
    other = (
        mod.BRIBE_POLICY_PROPORTIONAL
        if r["parameters"]["bribe_policy"] == mod.BRIBE_POLICY_REVERSE_WATERFALL
        else mod.BRIBE_POLICY_REVERSE_WATERFALL
    )
    r["parameters"]["bribe_policy"] = other
    r["bribe_allocation"]["policy"] = other
    r["pbs_bundle_spec"]["bribe_policy"] = other
    r["summary"]["bribe_policy"] = other
    return _reseal_report(r)


def _tamper_bribe_concentration_lift_bps(r: dict[str, Any]) -> dict[str, Any]:
    r["bribe_policy_comparison"]["bribe_concentration_lift_bps"] += 1
    r["summary"]["bribe_concentration_lift_bps"] += 1
    return _reseal_report(r)


def _tamper_5pool_unique_count_4(r: dict[str, Any]) -> dict[str, Any]:
    r["disjointness_ledger"]["unique_pool_count"] = 4
    r["summary"]["unique_pool_count"] = 4
    return _reseal_report(r)


def _tamper_5pool_overlap_count_1(r: dict[str, Any]) -> dict[str, Any]:
    r["disjointness_ledger"]["pool_overlap_count"] = 1
    r["summary"]["pool_overlap_count"] = 1
    return _reseal_report(r)


def _tamper_5pool_disjoint_false(r: dict[str, Any]) -> dict[str, Any]:
    r["disjointness_ledger"]["all_legs_pool_disjoint"] = False
    r["summary"]["all_legs_pool_disjoint"] = False
    return _reseal_report(r)


def _tamper_self_bid_collision_admitted_1(r: dict[str, Any]) -> dict[str, Any]:
    r["disjointness_ledger"]["self_bid_collisions_admitted"] = 1
    r["summary"]["self_bid_collisions_admitted"] = 1
    return _reseal_report(r)


def _tamper_fluid_model_extrapolation_true(r: dict[str, Any]) -> dict[str, Any]:
    r["fluid_first_hop_model"]["extrapolation_permitted"] = True
    return _reseal_report(r)


def _tamper_fluid_model_missing_in_fluid_mode(r: dict[str, Any]) -> dict[str, Any]:
    r["fluid_first_hop_model"] = None
    return _reseal_report(r)


def _tamper_auth_shadow_only_false(r: dict[str, Any]) -> dict[str, Any]:
    r["shadow_only"] = False
    return _reseal_report(r)


def _tamper_auth_observation_only_false(r: dict[str, Any]) -> dict[str, Any]:
    r["observation_only"] = False
    return _reseal_report(r)


def _tamper_auth_unsigned_only_false(r: dict[str, Any]) -> dict[str, Any]:
    r["unsigned_only"] = False
    return _reseal_report(r)


def _tamper_auth_raw_signed_tx_present_true(r: dict[str, Any]) -> dict[str, Any]:
    r["raw_signed_tx_present"] = True
    return _reseal_report(r)


def _tamper_auth_broadcast_attempted_true(r: dict[str, Any]) -> dict[str, Any]:
    r["broadcast_attempted"] = True
    return _reseal_report(r)


def _tamper_auth_rpc_cost_nonzero(r: dict[str, Any]) -> dict[str, Any]:
    r["rpc_cost_usd_micros"] = 1
    return _reseal_report(r)


def _tamper_auth_execution_eligible_true(r: dict[str, Any]) -> dict[str, Any]:
    r["execution_eligible"] = True
    return _reseal_report(r)


def _tamper_auth_release_permitted_true(r: dict[str, Any]) -> dict[str, Any]:
    r["release_permitted"] = True
    return _reseal_report(r)


def _tamper_auth_promotion_evaluated_true(r: dict[str, Any]) -> dict[str, Any]:
    r["promotion_evaluated"] = True
    return _reseal_report(r)


def _tamper_auth_direct_5bps_gate_true(r: dict[str, Any]) -> dict[str, Any]:
    r["counts_toward_direct_5bps_gate"] = True
    return _reseal_report(r)


def _tamper_inject_float(r: dict[str, Any]) -> dict[str, Any]:
    r["summary"]["builder_count"] = float(r["summary"]["builder_count"])
    return _reseal_report(r)


def _tamper_target_block_gap(r: dict[str, Any]) -> dict[str, Any]:
    r["provenance"]["target_block_number"] = r["provenance"]["state_block_number"] + 2
    r["pbs_bundle_spec"]["target_block_number"] = r["provenance"]["target_block_number"]
    return _reseal_report(r)


def _tamper_leg_intent_sha(r: dict[str, Any]) -> dict[str, Any]:
    r["legs"][2]["intent_sha256"] = "0" * 64
    return _reseal_report(r)


def _tamper_eth_call_preview_send_bundle(r: dict[str, Any]) -> dict[str, Any]:
    r["pbs_bundle_spec"]["eth_call_bundle_preview"]["method"] = "eth_sendBundle"
    return _reseal_report(r)


def _tamper_nested_forbidden_raw_signed_tx(r: dict[str, Any]) -> dict[str, Any]:
    r["pbs_bundle_spec"]["eth_call_bundle_preview"]["raw_signed_tx"] = "0xdeadbeef"
    return _reseal_report(r)


FLUID_TAMPER_CASES: list[tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]] = [
    ("raw_unresealed_digest_mismatch", _tamper_raw_digest),
    ("spec_non_empty_revertingTxHashes", _tamper_spec_reverting_tx_hashes),
    ("spec_non_empty_droppingTxHashes", _tamper_spec_dropping_tx_hashes),
    ("spec_canRevert_tx2_true", _tamper_spec_can_revert_tx2),
    ("spec_canRevert_tx3_true", _tamper_spec_can_revert_tx3),
    ("spec_allow_partial_inclusion_true", _tamper_spec_allow_partial),
    ("titan_non_empty_revertingTxHashes", _tamper_titan_reverting_hashes),
    ("beaver_non_empty_droppingTxHashes", _tamper_beaver_dropping_hashes),
    ("buildernet_body_canRevert_true", _tamper_buildernet_body_can_revert),
    ("flashbots_forbidden_mev_sendBundle", _tamper_flashbots_method_send_bundle),
    ("eth_call_preview_forbidden_eth_sendBundle", _tamper_eth_call_preview_send_bundle),
    ("nested_forbidden_raw_signed_tx_key", _tamper_nested_forbidden_raw_signed_tx),
    ("titan_wrong_refundIndex", _tamper_titan_wrong_refund_index),
    ("beaver_wrong_refundTxHashes", _tamper_beaver_wrong_refund_tx_hashes),
    ("refund_alignment_wrong_index", _tamper_refund_alignment_index),
    ("nonce_discontinuity_in_spec", _tamper_nonce_discontinuity_spec),
    ("nonce_discontinuity_in_leg", _tamper_nonce_discontinuity_leg),
    ("strict_sequential_nonces_false", _tamper_strict_sequential_nonces_false),
    ("bribe_1wei_conservation_drift", _tamper_bribe_1wei_drift_tx3),
    ("bribe_1wei_policy_violation_shift", _tamper_bribe_1wei_shift_tx1_to_tx3),
    ("bribe_tx3_solvency_breach", _tamper_bribe_solvency_breach_negative_after),
    ("bribe_policy_label_swap", _tamper_bribe_swap_policy_label),
    ("bribe_concentration_lift_tamper", _tamper_bribe_concentration_lift_bps),
    ("five_pool_unique_count_4", _tamper_5pool_unique_count_4),
    ("five_pool_overlap_count_1", _tamper_5pool_overlap_count_1),
    ("five_pool_disjoint_false", _tamper_5pool_disjoint_false),
    ("self_bid_collision_admitted_1", _tamper_self_bid_collision_admitted_1),
    ("fluid_model_extrapolation_true", _tamper_fluid_model_extrapolation_true),
    ("fluid_model_missing_in_fluid_mode", _tamper_fluid_model_missing_in_fluid_mode),
    ("auth_shadow_only_false", _tamper_auth_shadow_only_false),
    ("auth_observation_only_false", _tamper_auth_observation_only_false),
    ("auth_unsigned_only_false", _tamper_auth_unsigned_only_false),
    ("auth_raw_signed_tx_present_true", _tamper_auth_raw_signed_tx_present_true),
    ("auth_broadcast_attempted_true", _tamper_auth_broadcast_attempted_true),
    ("auth_rpc_cost_nonzero", _tamper_auth_rpc_cost_nonzero),
    ("auth_execution_eligible_true", _tamper_auth_execution_eligible_true),
    ("auth_release_permitted_true", _tamper_auth_release_permitted_true),
    ("auth_promotion_evaluated_true", _tamper_auth_promotion_evaluated_true),
    ("auth_direct_5bps_gate_true", _tamper_auth_direct_5bps_gate_true),
    ("inject_float_value", _tamper_inject_float),
    ("target_block_gap", _tamper_target_block_gap),
    ("leg_intent_sha_tamper", _tamper_leg_intent_sha),
]


@pytest.mark.parametrize(
    "case_name,mutator", FLUID_TAMPER_CASES, ids=[c[0] for c in FLUID_TAMPER_CASES]
)
def test_fail_closed_tamper_matrix_fluid_disjoint(
    case_name: str,
    mutator: Callable[[dict[str, Any]], dict[str, Any]],
    eval_report_fixture: dict[str, Any],
    fluid_probe_fixture: dict[str, Any],
) -> None:
    baseline = mod.build_tri_deep_3tx_shadow_bundle_from_eval(
        tri_deep_eval=eval_report_fixture,
        fluid_probe=fluid_probe_fixture,
        surge_deposit_eth_wei=112 * WAD,
        base_fee_wei=250_000_000,
        bribe_policy=mod.BRIBE_POLICY_REVERSE_WATERFALL,
        base_nonce=3,
    )
    assert mod.verify_tri_deep_3tx_shadow_bundle_report(baseline)
    tampered = mutator(copy.deepcopy(baseline))
    assert not mod.verify_tri_deep_3tx_shadow_bundle_report(tampered), (
        f"tamper case {case_name!r} unexpectedly passed fail-closed verification"
    )


def _tamper_shared_depletion_false(r: dict[str, Any]) -> dict[str, Any]:
    r["disjointness_ledger"]["sequential_depletion_accounted"] = False
    r["summary"]["sequential_depletion_accounted"] = False
    return _reseal_report(r)


def _tamper_shared_pools_empty(r: dict[str, Any]) -> dict[str, Any]:
    r["disjointness_ledger"]["shared_pools"] = []
    return _reseal_report(r)


def _tamper_shared_claim_disjoint_true(r: dict[str, Any]) -> dict[str, Any]:
    r["disjointness_ledger"]["all_legs_pool_disjoint"] = True
    r["disjointness_ledger"]["pool_overlap_count"] = 0
    r["summary"]["all_legs_pool_disjoint"] = True
    r["summary"]["pool_overlap_count"] = 0
    return _reseal_report(r)


def _tamper_shared_tx3_admitted_true(r: dict[str, Any]) -> dict[str, Any]:
    r["disjointness_ledger"]["tx_pool_assignments"][2]["anti_self_bid_admitted"] = True
    r["disjointness_ledger"]["tx_pool_assignments"][2]["anti_self_bid_action"] = "admitted"
    return _reseal_report(r)


SHARED_TAMPER_CASES: list[tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]] = [
    ("shared_sequential_depletion_false", _tamper_shared_depletion_false),
    ("shared_pools_emptied", _tamper_shared_pools_empty),
    ("shared_falsely_claims_disjoint", _tamper_shared_claim_disjoint_true),
    ("shared_tx3_parallel_admitted_true", _tamper_shared_tx3_admitted_true),
]


@pytest.mark.parametrize(
    "case_name,mutator", SHARED_TAMPER_CASES, ids=[c[0] for c in SHARED_TAMPER_CASES]
)
def test_fail_closed_tamper_matrix_shared_ekubo(
    case_name: str,
    mutator: Callable[[dict[str, Any]], dict[str, Any]],
    eval_report_fixture: dict[str, Any],
) -> None:
    baseline = mod.build_tri_deep_3tx_shadow_bundle_from_eval(
        tri_deep_eval=eval_report_fixture,
        surge_deposit_eth_wei=112 * WAD,
        base_fee_wei=250_000_000,
        bribe_policy=mod.BRIBE_POLICY_PROPORTIONAL,
    )
    assert mod.verify_tri_deep_3tx_shadow_bundle_report(baseline)
    tampered = mutator(copy.deepcopy(baseline))
    assert not mod.verify_tri_deep_3tx_shadow_bundle_report(tampered), (
        f"shared-mode tamper case {case_name!r} unexpectedly passed verification"
    )


# ---------------------------------------------------------------------------
# Group 6: CLI End-to-End, Symlink & Overwrite Refusal, and AST Gates
# ---------------------------------------------------------------------------


def test_cli_e2e_fluid_disjoint_and_shared_ekubo(
    tmp_path: Path,
    eval_report_fixture: dict[str, Any],
    fluid_probe_fixture: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    eval_path = _write_json(tmp_path.joinpath("tri_eval.json"), eval_report_fixture)
    fluid_path = _write_json(tmp_path.joinpath("fluid_probe.json"), fluid_probe_fixture)

    # 1. Fluid-disjoint 3-tx reverse-waterfall run.
    out_fluid_json = tmp_path.joinpath("bundle_fluid.json")
    out_fluid_md = tmp_path.joinpath("bundle_fluid.md")
    rc1 = cli.main(
        [
            "--tri-deep-eval-json",
            str(eval_path),
            "--fluid-probe-json",
            str(fluid_path),
            "--surge-eth",
            "112",
            "--base-fee-gwei",
            "0.25",
            "--bribe-policy",
            "reverse_waterfall_final_tx",
            "--bribe-share-bps",
            "9000",
            "--base-nonce",
            "7",
            "--output-json",
            str(out_fluid_json),
            "--output-md",
            str(out_fluid_md),
        ]
    )
    assert rc1 == 0
    stdout1 = strict_json_loads(capsys.readouterr().out.strip().encode("utf-8"))
    assert isinstance(stdout1, dict)
    assert stdout1["schema"] == mod.SHADOW_BUNDLE_3TX_SCHEMA
    assert stdout1["architecture_mode"] == mod.MODE_TRI_DEEP_FLUID_DISJOINT_3TX
    assert stdout1["rpc_cost_usd_micros"] == 0
    assert stdout1["unsigned_only"] is True
    assert stdout1["execution_eligible"] is False

    written1 = strict_json_loads(out_fluid_json.read_bytes())
    assert isinstance(written1, dict)
    assert mod.verify_tri_deep_3tx_shadow_bundle_report(written1)
    assert written1["disjointness_ledger"]["unique_pool_count"] == 5
    assert written1["pbs_bundle_spec"]["tx_nonces"] == [7, 8, 9]
    assert out_fluid_md.is_file()
    assert "5-Pool Disjointness Ledger" in out_fluid_md.read_text(encoding="utf-8")

    # 2. Shared-Ekubo 3-tx proportional run (56 ETH surge, no --fluid-probe-json).
    out_shared_json = tmp_path.joinpath("bundle_shared.json")
    rc2 = cli.main(
        [
            "--tri-deep-eval-json",
            str(eval_path),
            "--surge-eth",
            "56",
            "--base-fee-gwei",
            "0.25",
            "--bribe-policy",
            "proportional_net_profit",
            "--base-nonce",
            "0",
            "--output-json",
            str(out_shared_json),
        ]
    )
    assert rc2 == 0
    written2 = strict_json_loads(out_shared_json.read_bytes())
    assert isinstance(written2, dict)
    assert mod.verify_tri_deep_3tx_shadow_bundle_report(written2)
    assert written2["architecture_mode"] == mod.MODE_TRI_DEEP_SHARED_EKUBO_3TX
    assert written2["disjointness_ledger"]["shared_pools"] == [mod.POOL_KEY_EKUBO_ETH_WSTETH]
    assert written2["disjointness_ledger"]["sequential_depletion_accounted"] is True


def test_cli_refuses_overwrite_symlinks_aliasing_and_tampered_inputs(
    tmp_path: Path,
    eval_report_fixture: dict[str, Any],
) -> None:
    eval_path = _write_json(tmp_path.joinpath("tri_eval.json"), eval_report_fixture)

    # 1. Existing output file overwrite refusal.
    existing = tmp_path.joinpath("existing.json")
    existing.write_text("{}", encoding="utf-8")
    rc = cli.main(["--tri-deep-eval-json", str(eval_path), "--output-json", str(existing)])
    assert rc == 2
    assert existing.read_text(encoding="utf-8") == "{}"

    # 2. Symlink output refusal.
    target = tmp_path.joinpath("target.json")
    symlink_out = tmp_path.joinpath("link_out.json")
    os.symlink(target, symlink_out)
    rc_sym = cli.main(["--tri-deep-eval-json", str(eval_path), "--output-json", str(symlink_out)])
    assert rc_sym == 2
    assert not target.exists()

    # 3. Symlink parent directory refusal.
    real_dir = tmp_path.joinpath("real_dir")
    real_dir.mkdir()
    link_dir = tmp_path.joinpath("link_dir")
    os.symlink(real_dir, link_dir)
    rc_dir = cli.main(
        [
            "--tri-deep-eval-json",
            str(eval_path),
            "--output-json",
            str(link_dir.joinpath("out.json")),
        ]
    )
    assert rc_dir == 2

    # 4. Symlink input refusal.
    link_in = tmp_path.joinpath("link_eval.json")
    os.symlink(eval_path, link_in)
    rc_in = cli.main(
        [
            "--tri-deep-eval-json",
            str(link_in),
            "--output-json",
            str(tmp_path.joinpath("never1.json")),
        ]
    )
    assert rc_in == 2
    assert not tmp_path.joinpath("never1.json").exists()

    # 5. Output-json == output-md aliasing refusal.
    same_out = tmp_path.joinpath("same.json")
    rc_same = cli.main(
        [
            "--tri-deep-eval-json",
            str(eval_path),
            "--output-json",
            str(same_out),
            "--output-md",
            str(same_out),
        ]
    )
    assert rc_same == 2
    assert not same_out.exists()

    # 6. Tampered input refusal without creating output.
    bad_eval = copy.deepcopy(eval_report_fixture)
    bad_eval["execution_eligible"] = True
    bad_path = _write_json(tmp_path.joinpath("bad_eval.json"), bad_eval)
    never_out = tmp_path.joinpath("never2.json")
    rc_bad = cli.main(["--tri-deep-eval-json", str(bad_path), "--output-json", str(never_out)])
    assert rc_bad == 2
    assert not never_out.exists()


def test_same_block_all_inputs_no_cross_block_caveat() -> None:
    same_eval = _make_tri_deep_eval_report(same_block=True)
    same_fluid = _make_fluid_probe_report(
        block_number=BLOCK_SWEEP,
        block_hash=BLOCK_SWEEP_HASH,
    )
    report = mod.build_tri_deep_3tx_shadow_bundle_from_eval(
        tri_deep_eval=same_eval,
        fluid_probe=same_fluid,
        surge_deposit_eth_wei=112 * WAD,
        base_fee_wei=250_000_000,
        bribe_policy=mod.BRIBE_POLICY_REVERSE_WATERFALL,
    )
    assert mod.verify_tri_deep_3tx_shadow_bundle_report(report)
    assert report["provenance"]["same_block_all_inputs"] is True
    assert report["provenance"]["cross_block_caveat_required"] is False
    assert report["provenance"]["block_drift_curve_vs_cl"] == 0
    assert report["provenance"]["block_drift_fluid_vs_cl"] == 0
    assert report["provenance"]["block_drift_fluid_vs_curve"] == 0
    md = mod.render_tri_deep_3tx_shadow_bundle_markdown(report)
    assert "Cross-Block Provenance Caveat" not in md


def test_ast_code_standards_zero_future_assert_float_div_and_network() -> None:
    """Enforce Python 3.15 standards, 0-float, 0-assert, 0-div, and 0-RPC via AST."""
    root = Path(__file__).resolve().parents[2]
    src_path = root.joinpath("src", "oasis_agent", "fastpath", "reth_tri_deep_3tx_pbs.py")
    cli_path = root.joinpath("scripts", "build_reth_tri_deep_3tx_shadow_bundle.py")
    test_path = Path(__file__).resolve()

    banned_net_modules = frozenset({"httpx", "requests", "urllib", "socket", "web3", "aiohttp"})

    # 1. Zero __future__ imports across all 3 new files.
    for path in (src_path, cli_path, test_path):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module != "__future__", f"banned future import in {path}"

    # 2. Zero assert, zero float literals/calls, zero true-div (/), zero network in src & scripts.
    for path in (src_path, cli_path):
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            assert not isinstance(node, ast.Assert), f"banned assert in {path}:{node.lineno}"
            assert not isinstance(node, ast.Div), (
                f"banned true-division '/' in {path}:{node.lineno}"
            )
            if isinstance(node, ast.Constant):
                assert type(node.value) is not float, f"banned float literal in {path}"
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "float", f"banned float() call in {path}"
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top not in banned_net_modules, f"banned network import {top} in {path}"
            if isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                assert top not in banned_net_modules, f"banned network import {top} in {path}"
        assert "dotenv" not in source.lower()
        assert f"private{'_'}key" not in source.lower()
