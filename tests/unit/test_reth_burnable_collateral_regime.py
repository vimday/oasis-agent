"""Comprehensive unit, Saturn-1 conservation & phantom-trap, compiled Rust parity, dynamic
tick-gas, mocked 10-call live-capture CLI, and 48-case fail-closed tamper-matrix tests for
``oasis_agent.fastpath.reth_burnable_collateral_regime`` and
``scripts.run_reth_burnable_collateral_regime``.
"""

import ast
import copy
import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode
from eth_hash.auto import keccak

from oasis_agent.fastpath import reth_wsteth_quoter as q2
from oasis_agent.fastpath.bridge import FastpathBridge, FastpathUnavailableError
from oasis_agent.fastpath.burn_competition import RETH_TOKEN, WETH
from oasis_agent.fastpath.cl_depth_quote import (
    calculate_univ4_swap_fee,
    ekubo_tick_to_fixed_sqrt_ratio_x128,
)
from oasis_agent.fastpath.cl_multitick_router import TickLiquidityDelta
from oasis_agent.fastpath.cl_tick_bitmap import (
    UNIV3_TICK_BITMAP_SELECTOR,
    UNIV4_GET_TICK_BITMAP_SELECTOR,
    compute_tick_word_and_bit,
)
from oasis_agent.fastpath.cl_tick_probe import (
    UNIV3_100_ADDRESS,
    UNIV3_500_ADDRESS,
    UNIV3_TICKS_SELECTOR,
    UNIV4_C1ACF514_POOL_ID,
    UNIV4_E8CD99D0_POOL_ID,
    UNIV4_GET_TICK_LIQUIDITY_SELECTOR,
    UNIV4_STATE_VIEW,
    compute_ekubo_tick_info_slot,
    encode_ekubo_tick_info_word,
)
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_RETH_VENUE,
    EKUBO_SLOAD_SELECTOR,
    ekubo_to_fixed_x128,
    encode_ekubo_pool_state_word,
)
from oasis_agent.fastpath.reth_burnable_collateral_regime import (
    ACTIONABILITY_PROFITABLE_DUAL_DEEP_2TX,
    ACTIONABILITY_PROFITABLE_SINGLE_TX_EKUBO,
    ACTIONABILITY_PROFITABLE_SINGLE_TX_WSTETH,
    ACTIONABILITY_UNPROFITABLE_AT_LIVE_BASE_FEE,
    ACTIONABILITY_ZERO_BURNABLE_COLLATERAL,
    CAPTURE_MODE_LIVE_MULTICALL3,
    CAPTURE_MODE_OFFLINE,
    COLLATERAL_SNAPSHOT_SCHEMA,
    COLLATERAL_SOURCE_EXPLICIT,
    COLLATERAL_SOURCE_LIVE_MULTICALL3,
    COLLATERAL_SOURCE_SNAPSHOT_JSON,
    COMPUTE_BACKEND_PYTHON_FALLBACK,
    COMPUTE_BACKEND_RUST,
    DEFAULT_REFERENCE_MEGAPOOL_INFLOWS_ETH_WEI,
    LEGACY_ROCKET_DEPOSIT_POOL_ADDRESS,
    MULTICALL3_ADDRESS,
    REPORT_SCHEMA,
    RETH_TOKEN_ADDRESS,
    ROCKET_DEPOSIT_POOL_KEY_BYTES32,
    ROCKET_STORAGE_ADDRESS,
    SEL_AGGREGATE3,
    SEL_GET_ADDRESS,
    SEL_GET_BALANCE,
    SEL_GET_BLOCK_NUMBER,
    SEL_GET_CHAIN_ID,
    SEL_GET_ETH_BALANCE,
    SEL_GET_EXCESS_BALANCE,
    SEL_GET_EXCHANGE_RATE,
    SEL_GET_LAST_BLOCK_HASH,
    SEL_GET_NODE_BALANCE,
    SEL_GET_TOTAL_COLLATERAL,
    ZERO_ADDRESS,
    CollateralAbiDecodeError,
    StrictJsonError,
    analyze_burnable_collateral_regime,
    build_collateral_state,
    build_collateral_state_multicall3_calls,
    classify_immediate_actionability,
    compute_breakeven_base_fee_wei,
    compute_dual_vs_single_crossover_base_fee_wei,
    decode_address_word,
    decode_collateral_state_multicall3_return,
    decode_get_address_return,
    encode_aggregate3_calldata,
    encode_get_address_calldata,
    render_burnable_collateral_regime_markdown,
    seal_burnable_collateral_regime_report,
    seal_collateral_snapshot,
    strict_json_loads,
    verify_burnable_collateral_regime_report,
    verify_collateral_snapshot,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    MAX_MIN_DUAL_LEG_RETH_WEI,
    OSAKA_WHALE_DRILL_SCHEMA,
    RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
    STRATEGY_EKUBO_DIRECT_ONLY,
    STRATEGY_WSTETH_TWO_HOP_ONLY,
    WINNER_NONE_PROFITABLE,
    seal_wsteth_pools_snapshot,
)
from oasis_agent.fastpath.reth_split_backtest import PROBE_SCHEMA, compute_probe_report_sha256
from oasis_agent.fastpath.reth_wsteth_hop import (
    UNIV4_POOL_MANAGER,
    WSTETH_AMOUNT_UNIT,
    WSTETH_TOKEN,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from oasis_agent.uniswap_v4.liquidity_math import sqrt_price_at_tick
from scripts import probe_reth_cl_tick_bitmaps as cl_probe_script
from scripts import run_reth_burnable_collateral_regime as coll_cli
from scripts.probe_reth_wsteth_pools_snapshot import SOURCE_ALIAS
from scripts.run_reth_burn_live_shadow import (
    SEL_FEE,
    SEL_LIQUIDITY,
    SEL_SLOT0,
    SEL_TOKEN0,
    SEL_TOKEN1,
    SEL_V4_GET_LIQUIDITY,
    SEL_V4_GET_SLOT0,
)

WAD = 10**18
GWEI = 10**9

# Exact live Mainnet Saturn-1 proof values at block 26,758,015.
SATURN1_RESOLVED_DP = "0xce15294273cfb9d9b628f4d61636623decdf4fdc"
BLOCK_26758015 = 26_758_015
BLOCK_26758015_HASH = "0x" + "58" * 32
BLOCK_26758015_PARENT_HASH = "0x" + "a1" * 32
BLOCK_26758015_TIMESTAMP = 1_798_830_572
BLOCK_26758015_BASE_FEE_WEI = 200_000_000
BLOCK_26758015_EXCHANGE_RATE_WAD = 1_178_845_000_000_000_000
BLOCK_26758015_DP_BALANCE_WEI = 24_336_320_000_000_000_000  # 24.336320 ETH (all queue-locked!)
BLOCK_26758015_DP_NODE_BALANCE_WEI = 2_808 * WAD  # 2,808.000000 ETH queue demand
BLOCK_26758015_DP_EXCESS_WEI = 0  # 0 wei excess
BLOCK_26758015_RETH_ETH_WEI = 1_967_397_087_627  # 0.000002 ETH direct balance
BLOCK_26758015_TOTAL_COLLATERAL_WEI = 1_967_397_087_627  # Exact 0-wei conservation!
BLOCK_26758015_LEGACY_EXCESS_WEI = 24_336_320_000_000_000_000  # Legacy phantom trap!
CALIBRATED_TICK_GAS = 3_305

REPO_ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = REPO_ROOT.joinpath(
    "src", "oasis_agent", "fastpath", "reth_burnable_collateral_regime.py"
)
SCRIPT_PATH = REPO_ROOT.joinpath("scripts", "run_reth_burnable_collateral_regime.py")


@pytest.fixture(scope="module")
def rust_bridge() -> FastpathBridge:
    try:
        instance = FastpathBridge()
    except FastpathUnavailableError as exc:
        pytest.skip(f"liboasis_core shared library not built: {exc}")
    if instance._eval_reth_dual_deep_2tx_fn is None:
        pytest.skip("liboasis_core missing oasis_evaluate_reth_dual_deep_2tx_json export")
    return instance


def _assert_no_floats(obj: object) -> None:
    assert type(obj) is not float
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            _assert_no_floats(k)
            _assert_no_floats(v)
    elif isinstance(obj, list | tuple):
        for item in obj:
            _assert_no_floats(item)


def _assert_locked_flags(report: Mapping[str, Any]) -> None:
    assert report["shadow_only"] is True
    assert report["observation_only"] is True
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False
    assert type(report["rpc_cost_usd_micros"]) is int
    assert report["rpc_cost_usd_micros"] == 0
    assert type(report["provenance"]["rpc_cost_usd_micros"]) is int
    assert report["provenance"]["rpc_cost_usd_micros"] == 0


def _reseal(doc: Mapping[str, Any]) -> dict[str, Any]:
    return seal_burnable_collateral_regime_report(doc)


def _encode_ekubo_raw_mid(tick: int) -> int:
    lo = ekubo_tick_to_fixed_sqrt_ratio_x128(tick)
    hi = ekubo_tick_to_fixed_sqrt_ratio_x128(tick + 1)
    mid = (lo + hi) // 2
    bits = 1
    shift = 2 + 32 * bits
    return (bits << 94) | (mid >> shift)


def _make_cl_probe(
    *,
    block_number: int = BLOCK_26758015,
    block_hash: str = BLOCK_26758015_HASH,
    timestamp: int | None = BLOCK_26758015_TIMESTAMP,
    base_fee_wei: int | None = BLOCK_26758015_BASE_FEE_WEI,
    exchange_rate_wad: int = BLOCK_26758015_EXCHANGE_RATE_WAD,
    ekubo_liquidity: int = 6_000 * WAD,
    ekubo_tick: int = -145_500,
    ekubo_tick_deltas: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    raw_sqrt = _encode_ekubo_raw_mid(ekubo_tick)
    fixed_sqrt = ekubo_to_fixed_x128(raw_sqrt)
    active_lower = (ekubo_tick // 1_000) * 1_000

    if ekubo_tick_deltas is None:
        l1 = (ekubo_liquidity * 3) // 4
        l2 = ekubo_liquidity // 2
        l3 = ekubo_liquidity // 4
        l4 = ekubo_liquidity // 8
        ekubo_tick_deltas = [
            {"tick": active_lower - 4_000, "liquidity_net": str(l4)},
            {"tick": active_lower - 3_000, "liquidity_net": str(l3 - l4)},
            {"tick": active_lower - 2_000, "liquidity_net": str(l2 - l3)},
            {"tick": active_lower - 1_000, "liquidity_net": str(l1 - l2)},
            {"tick": active_lower, "liquidity_net": str(ekubo_liquidity - l1)},
        ]

    pools: list[dict[str, Any]] = [
        {
            "address": "0x553e9c493678d8606d6a5ba284643db2110df823",
            "effective_cost_wad": "1170225758251795544",
            "fee_pips": 100,
            "liquidity": "207231076146990996711",
            "orientation": "reth_weth",
            "spot_rate_wad": "1170108735675970363",
            "sqrt_price_x96": "85702342881059841580779280873",
            "status": "ok",
            "tick": 1571,
            "tick_spacing": 1,
            "usable": True,
            "venue": "univ3_100",
        },
        {
            "address": EKUBO_CORE,
            "effective_cost_wad": "1157200000000000000",
            "fee_u64": "9223372036854775",
            "fixed_sqrt_ratio_x128": str(fixed_sqrt),
            "liquidity": str(ekubo_liquidity),
            "orientation": "eth_reth",
            "pool_id": EKUBO_ETH_RETH_POOL_ID,
            "spot_rate_wad": "1156600000000000000",
            "sqrt_ratio_raw": str(raw_sqrt),
            "status": "ok",
            "tick": ekubo_tick,
            "tick_spacing": 1000,
            "usable": True,
            "venue": EKUBO_ETH_RETH_VENUE,
        },
    ]
    block_obj: dict[str, Any] = {
        "block_number": block_number,
        "block_hash": block_hash,
    }
    if timestamp is not None:
        block_obj["timestamp"] = timestamp
    if base_fee_wei is not None:
        block_obj["base_fee_wei"] = str(base_fee_wei)

    doc: dict[str, Any] = {
        "schema": PROBE_SCHEMA,
        "chain_id": 1,
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "fault": None,
        "block": block_obj,
        "exchange_rate_wad": str(exchange_rate_wad),
        "pools": pools,
        "tick_deltas_by_venue": {
            "univ3_100": [{"tick": 1572, "liquidity_net": "-207230842049758324360"}],
            EKUBO_ETH_RETH_VENUE: ekubo_tick_deltas,
        },
    }
    doc["report_sha256"] = compute_probe_report_sha256(doc)
    return doc


def _make_wsteth_pools_snapshot(
    *,
    block_number: int = BLOCK_26758015,
    block_hash: str = BLOCK_26758015_HASH,
    multi_v4: bool = True,
    ekubo_tick: int = -216_750,
    ekubo_liq: int = 80_000 * WAD,
    v4_liq: int = 120_000 * WAD,
    v4_tick: int = 654,
    v4_sqrt_price_x96: str = "81864668802076715727670314381",
    provenance: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    ek_raw = _encode_ekubo_raw_mid(ekubo_tick)
    ek_fixed = ekubo_to_fixed_x128(ek_raw)
    ek_active_lower = (ekubo_tick // 100) * 100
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
        "tick": ekubo_tick,
        "liquidity": str(ekubo_liq),
        "usable": True,
        "status": "ok",
    }
    ek_l1 = (ekubo_liq * 3) // 2
    ek_l2 = ekubo_liq * 2
    ek_ticks = [
        {"tick": ek_active_lower, "liquidity_net": ekubo_liq - ek_l1, "initialized": True},
        {"tick": ek_active_lower - 100, "liquidity_net": ek_l1 - ek_l2, "initialized": True},
        {"tick": ek_active_lower - 200, "liquidity_net": 0, "initialized": False},
        {"tick": ek_active_lower - 300, "liquidity_net": 0, "initialized": False},
        {"tick": ek_active_lower - 400, "liquidity_net": ek_l2, "initialized": True},
    ]

    primary_proto = 102_425
    primary_swap_fee = calculate_univ4_swap_fee(
        q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE, primary_proto, zero_for_one=True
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
        "protocol_fee": primary_proto,
        "swap_fee_pips": primary_swap_fee,
        "tick_spacing": q2.UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
        "sqrt_price_x96": v4_sqrt_price_x96,
        "tick": v4_tick,
        "liquidity": str(v4_liq),
        "usable": True,
        "status": "ok",
    }
    v4_l1 = (v4_liq * 4) // 5
    v4_l2 = (v4_liq * 3) // 5
    v4_l3 = (v4_liq * 2) // 5
    v4_primary_ticks = [
        TickLiquidityDelta(tick=v4_tick, liquidity_net=v4_liq - v4_l1),
        TickLiquidityDelta(tick=v4_tick - 4, liquidity_net=v4_l1 - v4_l2),
        TickLiquidityDelta(tick=v4_tick - 14, liquidity_net=v4_l2 - v4_l3),
        TickLiquidityDelta(tick=v4_tick - 54, liquidity_net=v4_l3),
    ]

    if not multi_v4:
        snap = seal_wsteth_pools_snapshot(
            ekubo_eth_wsteth_pool=ek_state,
            univ4_wsteth_reth_pool=v4_primary,
            ekubo_eth_wsteth_ticks=ek_ticks,
            univ4_wsteth_reth_ticks=v4_primary_ticks,
            block_number=block_number,
            block_hash=block_hash,
        )
    else:
        secondary_proto = 1_638_800
        secondary_swap_fee = calculate_univ4_swap_fee(
            q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE, secondary_proto, zero_for_one=True
        )
        v4_secondary: dict[str, Any] = {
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
            "protocol_fee": secondary_proto,
            "swap_fee_pips": secondary_swap_fee,
            "tick_spacing": q2.UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
            "sqrt_price_x96": "81878401383083203901138180977",
            "tick": 658,
            "liquidity": str(8_000 * WAD),
            "usable": True,
            "status": "ok",
        }
        snap = seal_wsteth_pools_snapshot(
            ekubo_eth_wsteth_pool=ek_state,
            univ4_wsteth_reth_pools=[v4_primary, v4_secondary],
            ekubo_eth_wsteth_ticks=ek_ticks,
            univ4_wsteth_reth_ticks_by_pool={
                q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: v4_primary_ticks,
                q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: [
                    TickLiquidityDelta(tick=650, liquidity_net=8_000 * WAD)
                ],
            },
            block_number=block_number,
            block_hash=block_hash,
        )

    if provenance is not None:
        body = {k: v for k, v in snap.items() if k != "report_sha256"}
        body["provenance"] = dict(provenance)
        return {**body, "report_sha256": sha256_hex(canonical_json(body))}
    return snap


def _make_osaka_whale_drill(
    *,
    ekubo_0d_gas: int = 221_400,
    wsteth_0d_gas: int = 331_800,
) -> dict[str, Any]:
    anchor_reth = 20_362_686_000_000_000_000
    anchor_redeemed = 24_004_459_450_665_000_000
    ek_owed = 23_530_327_000_000_000_000
    ws_owed = 23_549_619_000_000_000_000
    exec_bf = 200_000_000
    body: dict[str, Any] = {
        "schema": OSAKA_WHALE_DRILL_SCHEMA,
        "generated_at_utc": "2026-12-31T02:00:00Z",
        "disclaimer": "Synthetic Osaka Anvil fork fixture.",
        "shadow_only": True,
        "real_state_only": False,
        "raw_signed_tx_redacted": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
        "synthetic_whale_exit_deposit_wei": str(anchor_redeemed),
        "fork_provenance": {
            "chain_id": 1,
            "hardfork": "osaka",
            "fork_block_number": BLOCK_26758015,
            "fork_block_hash": BLOCK_26758015_HASH,
            "exchange_rate_wad": str(BLOCK_26758015_EXCHANGE_RATE_WAD),
        },
        "strategies": {
            "atomic_ekubo_single_0d": {
                "strategy": "atomic_ekubo_single_0d",
                "kind": "atomic",
                "executed_on_fork": True,
                "passed": True,
                "status": 1,
                "zero_wei_residuals": True,
                "gas_used": ekubo_0d_gas,
                "reth_burned_wei": str(anchor_reth),
                "eth_owed_wei": str(ek_owed),
                "eth_redeemed_wei": str(anchor_redeemed),
                "gross_profit_wei": str(anchor_redeemed - ek_owed),
                "tx_gas_fee_wei": str(ekubo_0d_gas * exec_bf),
                "net_profit_at_execution_wei": str(
                    anchor_redeemed - ek_owed - ekubo_0d_gas * exec_bf
                ),
            },
            "atomic_wsteth_two_hop_0d": {
                "strategy": "atomic_wsteth_two_hop_0d",
                "kind": "atomic",
                "executed_on_fork": True,
                "passed": True,
                "status": 1,
                "zero_wei_residuals": True,
                "gas_used": wsteth_0d_gas,
                "reth_burned_wei": str(anchor_reth),
                "eth_owed_wei": str(ws_owed),
                "eth_redeemed_wei": str(anchor_redeemed),
                "gross_profit_wei": str(anchor_redeemed - ws_owed),
                "tx_gas_fee_wei": str(wsteth_0d_gas * exec_bf),
                "net_profit_at_execution_wei": str(
                    anchor_redeemed - ws_owed - wsteth_0d_gas * exec_bf
                ),
                "venue_legs": {"univ4_pool_id": q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID},
                "two_hop_conservation": {
                    "wsteth_amount_unit": WSTETH_AMOUNT_UNIT,
                    "univ4_wsteth_in_wei": str(19_100_000_000_000_000_000),
                },
            },
        },
    }
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


def _make_sealed_collateral_snapshot(
    *,
    block_number: int = BLOCK_26758015,
    block_hash: str = BLOCK_26758015_HASH,
    parent_hash: str = BLOCK_26758015_PARENT_HASH,
    exchange_rate_wad: int = BLOCK_26758015_EXCHANGE_RATE_WAD,
    resolved_dp: str = SATURN1_RESOLVED_DP,
    reth_eth_wei: int = BLOCK_26758015_RETH_ETH_WEI,
    dp_balance_wei: int = BLOCK_26758015_DP_BALANCE_WEI,
    dp_excess_wei: int = BLOCK_26758015_DP_EXCESS_WEI,
    dp_node_balance_wei: int | None = BLOCK_26758015_DP_NODE_BALANCE_WEI,
    legacy_excess_wei: int | None = BLOCK_26758015_LEGACY_EXCESS_WEI,
) -> dict[str, Any]:
    state = build_collateral_state(
        resolved_deposit_pool_address=resolved_dp,
        reth_contract_eth_balance_wei=reth_eth_wei,
        deposit_pool_balance_wei=dp_balance_wei,
        deposit_pool_excess_balance_wei=dp_excess_wei,
        reth_total_collateral_wei=reth_eth_wei + dp_excess_wei,
        deposit_pool_node_balance_wei=dp_node_balance_wei,
        legacy_deposit_pool_excess_balance_wei=legacy_excess_wei,
    )
    doc = seal_collateral_snapshot(
        {
            "schema": COLLATERAL_SNAPSHOT_SCHEMA,
            "chain_id": 1,
            "block_number": block_number,
            "block_hash": block_hash,
            "parent_hash": parent_hash,
            "exchange_rate_wad": str(exchange_rate_wad),
            "collateral_state": state,
            "rpc_evidence": [],
            "shadow_only": True,
            "observation_only": True,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
            "rpc_cost_usd_micros": 0,
        }
    )
    assert verify_collateral_snapshot(doc)
    return doc


# ---------------------------------------------------------------------------
# 1. AST static gates (0 floats, 0 assert, 0 /, 0 future imports)
# ---------------------------------------------------------------------------


def test_ast_static_gates_zero_floats_asserts_true_div_and_future_imports() -> None:
    """Both module and CLI strictly forbid floats, assert, true division /, and future imports."""
    banned_future_mod = "__" + "future__"
    for path in (MODULE_PATH, SCRIPT_PATH):
        source = path.read_text(encoding="utf-8")
        assert banned_future_mod not in source, f"banned future token in {path}"
        assert "load_dotenv" not in source and ".env" not in source.split('"""')[-1]
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            assert not isinstance(node, ast.Assert), f"assert forbidden in {path}:{node.lineno}"
            assert not isinstance(node, ast.Div), f"true-div / forbidden in {path}"
            if isinstance(node, ast.Constant):
                assert type(node.value) is not float, f"float literal in {path}:{node.lineno}"
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "float", f"float() call in {path}:{node.lineno}"
            if isinstance(node, ast.ImportFrom):
                assert node.module != banned_future_mod, f"future import in {path}:{node.lineno}"


# ---------------------------------------------------------------------------
# 2. Protocol constants, dynamic keccak selectors, ABI helpers & strict JSON
# ---------------------------------------------------------------------------


def test_protocol_constants_selectors_and_abi_helpers() -> None:
    assert ROCKET_STORAGE_ADDRESS == "0x1d8f8f00cfa6758d7be78336684788fb0ee0fa46"
    assert LEGACY_ROCKET_DEPOSIT_POOL_ADDRESS == "0xdd3f50f8a6cafbe9b31a427582963f465e745af8"
    assert RETH_TOKEN_ADDRESS == "0xae78736cd615f374d3085123a210448e74fc6393"
    assert MULTICALL3_ADDRESS == "0xca11bde05977b3631167028862be2a173976ca11"
    assert keccak(b"contract.addressrocketDepositPool") == ROCKET_DEPOSIT_POOL_KEY_BYTES32

    assert keccak(b"getAddress(bytes32)")[:4] == SEL_GET_ADDRESS
    assert keccak(b"getBalance()")[:4] == SEL_GET_BALANCE
    assert keccak(b"getExcessBalance()")[:4] == SEL_GET_EXCESS_BALANCE
    assert keccak(b"getNodeBalance()")[:4] == SEL_GET_NODE_BALANCE
    assert keccak(b"getTotalCollateral()")[:4] == SEL_GET_TOTAL_COLLATERAL
    assert keccak(b"getExchangeRate()")[:4] == SEL_GET_EXCHANGE_RATE
    assert keccak(b"getEthBalance(address)")[:4] == SEL_GET_ETH_BALANCE
    assert keccak(b"getChainId()")[:4] == SEL_GET_CHAIN_ID
    assert keccak(b"getBlockNumber()")[:4] == SEL_GET_BLOCK_NUMBER
    assert keccak(b"getLastBlockHash()")[:4] == SEL_GET_LAST_BLOCK_HASH
    assert keccak(b"aggregate3((address,bool,bytes)[])")[:4] == SEL_AGGREGATE3

    calldata = encode_get_address_calldata()
    assert calldata == "0x" + (SEL_GET_ADDRESS + ROCKET_DEPOSIT_POOL_KEY_BYTES32).hex()

    padded = "0x" + ("00" * 12) + SATURN1_RESOLVED_DP[2:]
    assert decode_get_address_return(padded) == SATURN1_RESOLVED_DP

    # Rejects dirty upper 12 bytes, zero address, bad length
    with pytest.raises(CollateralAbiDecodeError):
        decode_get_address_return("0x" + ("01" + "00" * 11) + SATURN1_RESOLVED_DP[2:])
    with pytest.raises(CollateralAbiDecodeError):
        decode_get_address_return("0x" + "00" * 32)
    with pytest.raises(CollateralAbiDecodeError):
        decode_address_word(b"\x00" * 20)

    # 10-subcall Multicall3 encoding & decoding round-trip (Saturn-1 & pre-Saturn optional None)
    subcalls = build_collateral_state_multicall3_calls(SATURN1_RESOLVED_DP)
    assert len(subcalls) == 10
    assert subcalls[5][1] is True  # getNodeBalance allowFailure=True
    assert subcalls[9][1] is True  # legacy getExcessBalance allowFailure=True
    encoded_mc = encode_aggregate3_calldata(subcalls)
    assert encoded_mc.startswith("0x" + SEL_AGGREGATE3.hex())

    mc_results = [
        (True, _w(1)),
        (True, _w(BLOCK_26758015)),
        (True, bytes.fromhex(BLOCK_26758015_PARENT_HASH[2:])),
        (True, _w(BLOCK_26758015_DP_BALANCE_WEI)),
        (True, _w(BLOCK_26758015_DP_EXCESS_WEI)),
        (True, _w(BLOCK_26758015_DP_NODE_BALANCE_WEI)),
        (True, _w(BLOCK_26758015_TOTAL_COLLATERAL_WEI)),
        (True, _w(BLOCK_26758015_EXCHANGE_RATE_WAD)),
        (True, _w(BLOCK_26758015_RETH_ETH_WEI)),
        (True, _w(BLOCK_26758015_LEGACY_EXCESS_WEI)),
    ]
    raw_ret = "0x" + abi_encode(["(bool,bytes)[]"], [mc_results]).hex()
    decoded = decode_collateral_state_multicall3_return(
        raw_ret, resolved_deposit_pool_address=SATURN1_RESOLVED_DP
    )
    assert decoded["chain_id"] == 1
    assert decoded["block_number"] == BLOCK_26758015
    assert decoded["collateral_state"]["conservation_verified"] is True
    assert decoded["collateral_state"]["deposit_pool_node_balance_wei"] == str(
        BLOCK_26758015_DP_NODE_BALANCE_WEI
    )

    # Pre-Saturn optional reverts (node balance & legacy excess return success=False)
    mc_pre = list(mc_results)
    mc_pre[5] = (False, b"")
    mc_pre[9] = (False, b"")
    raw_pre = "0x" + abi_encode(["(bool,bytes)[]"], [mc_pre]).hex()
    dec_pre = decode_collateral_state_multicall3_return(
        raw_pre, resolved_deposit_pool_address=SATURN1_RESOLVED_DP
    )
    assert dec_pre["collateral_state"]["deposit_pool_node_balance_wei"] is None
    assert dec_pre["collateral_state"]["legacy_deposit_pool_excess_balance_wei"] is None
    assert dec_pre["collateral_state"]["legacy_excess_phantom_wei"] is None

    # Conservation violation inside Multicall3 decode fails closed!
    mc_bad = list(mc_results)
    mc_bad[6] = (True, _w(BLOCK_26758015_TOTAL_COLLATERAL_WEI + 1))
    raw_bad = "0x" + abi_encode(["(bool,bytes)[]"], [mc_bad]).hex()
    with pytest.raises(ValueError, match="collateral conservation failed"):
        decode_collateral_state_multicall3_return(
            raw_bad, resolved_deposit_pool_address=SATURN1_RESOLVED_DP
        )


def test_strict_json_loads_rejects_floats_duplicates_and_non_finite() -> None:
    assert strict_json_loads(b'{"a":1,"b":"1967397087627","c":null,"d":false}') == {
        "a": 1,
        "b": "1967397087627",
        "c": None,
        "d": False,
    }
    for bad in (
        b'{"x": 1.5}',
        b'{"x": 1e5}',
        b'{"x": NaN}',
        b'{"x": Infinity}',
        b'{"x": -Infinity}',
        b'{"k": 1, "k": 2}',
        b"\xff\xfe",
        b"{not json",
    ):
        with pytest.raises(StrictJsonError):
            strict_json_loads(bad)
    with pytest.raises(TypeError):
        strict_json_loads(123)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 3. Collateral conservation, actionability, breakeven & crossover math
# ---------------------------------------------------------------------------


def test_collateral_conservation_and_integer_math_invariants() -> None:
    # Exact block 26,758,015 conservation succeeds
    state = build_collateral_state(
        resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
        reth_contract_eth_balance_wei=BLOCK_26758015_RETH_ETH_WEI,
        deposit_pool_balance_wei=BLOCK_26758015_DP_BALANCE_WEI,
        deposit_pool_excess_balance_wei=BLOCK_26758015_DP_EXCESS_WEI,
        reth_total_collateral_wei=BLOCK_26758015_TOTAL_COLLATERAL_WEI,
        deposit_pool_node_balance_wei=BLOCK_26758015_DP_NODE_BALANCE_WEI,
        legacy_deposit_pool_excess_balance_wei=BLOCK_26758015_LEGACY_EXCESS_WEI,
    )
    assert state["deposit_pool_upgraded_from_legacy"] is True
    assert state["conservation_verified"] is True
    assert state["queue_locked_deposit_pool_wei"] == str(BLOCK_26758015_DP_BALANCE_WEI)
    assert state["immediately_burnable_eth_wei"] == str(BLOCK_26758015_TOTAL_COLLATERAL_WEI)
    assert state["legacy_excess_phantom_wei"] == str(BLOCK_26758015_LEGACY_EXCESS_WEI)

    # Conservation failure (+1 wei total collateral) fails closed
    with pytest.raises(ValueError, match="collateral conservation failed"):
        build_collateral_state(
            resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
            reth_contract_eth_balance_wei=BLOCK_26758015_RETH_ETH_WEI,
            deposit_pool_balance_wei=BLOCK_26758015_DP_BALANCE_WEI,
            deposit_pool_excess_balance_wei=0,
            reth_total_collateral_wei=BLOCK_26758015_RETH_ETH_WEI + 1,
        )

    # Excess > balance fails closed
    with pytest.raises(ValueError, match="collateral conservation failed"):
        build_collateral_state(
            resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
            reth_contract_eth_balance_wei=0,
            deposit_pool_balance_wei=10 * WAD,
            deposit_pool_excess_balance_wei=10 * WAD + 1,
            reth_total_collateral_wei=10 * WAD + 1,
        )

    # Zero or uppercase resolved address fails closed
    for bad_addr in (ZERO_ADDRESS, SATURN1_RESOLVED_DP.upper(), "0x1234"):
        with pytest.raises(ValueError, match="non-zero 20-byte lowercase"):
            build_collateral_state(
                resolved_deposit_pool_address=bad_addr,
                reth_contract_eth_balance_wei=0,
                deposit_pool_balance_wei=0,
                deposit_pool_excess_balance_wei=0,
                reth_total_collateral_wei=0,
            )

    # Same-contract legacy excess contradiction fails closed
    with pytest.raises(ValueError, match="disagrees with deposit_pool_excess_balance_wei"):
        build_collateral_state(
            resolved_deposit_pool_address=LEGACY_ROCKET_DEPOSIT_POOL_ADDRESS,
            reth_contract_eth_balance_wei=0,
            deposit_pool_balance_wei=10 * WAD,
            deposit_pool_excess_balance_wei=5 * WAD,
            reth_total_collateral_wei=5 * WAD,
            legacy_deposit_pool_excess_balance_wei=6 * WAD,
        )

    # All 5 actionability tiers
    assert (
        classify_immediate_actionability(
            immediately_burnable_eth_wei=0,
            max_burnable_reth_wei=0,
            live_winner=WINNER_NONE_PROFITABLE,
        )
        == ACTIONABILITY_ZERO_BURNABLE_COLLATERAL
    )
    assert (
        classify_immediate_actionability(
            immediately_burnable_eth_wei=1,
            max_burnable_reth_wei=0,
            live_winner=WINNER_NONE_PROFITABLE,
        )
        == ACTIONABILITY_ZERO_BURNABLE_COLLATERAL
    )
    assert (
        classify_immediate_actionability(
            immediately_burnable_eth_wei=BLOCK_26758015_TOTAL_COLLATERAL_WEI,
            max_burnable_reth_wei=1_668_919_228_250,
            live_winner=WINNER_NONE_PROFITABLE,
        )
        == ACTIONABILITY_UNPROFITABLE_AT_LIVE_BASE_FEE
    )
    assert (
        classify_immediate_actionability(
            immediately_burnable_eth_wei=WAD,
            max_burnable_reth_wei=800_000_000_000_000_000,
            live_winner=STRATEGY_EKUBO_DIRECT_ONLY,
        )
        == ACTIONABILITY_PROFITABLE_SINGLE_TX_EKUBO
    )
    assert (
        classify_immediate_actionability(
            immediately_burnable_eth_wei=WAD,
            max_burnable_reth_wei=800_000_000_000_000_000,
            live_winner=STRATEGY_WSTETH_TWO_HOP_ONLY,
        )
        == ACTIONABILITY_PROFITABLE_SINGLE_TX_WSTETH
    )
    assert (
        classify_immediate_actionability(
            immediately_burnable_eth_wei=30 * WAD,
            max_burnable_reth_wei=25 * WAD,
            live_winner=STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
        )
        == ACTIONABILITY_PROFITABLE_DUAL_DEEP_2TX
    )

    # Breakeven & crossover pure-integer math
    be = compute_breakeven_base_fee_wei(feasible=True, gross_spread_wei=WAD, effective_gas=225_950)
    assert be == WAD // 225_950
    assert (
        compute_breakeven_base_fee_wei(feasible=False, gross_spread_wei=WAD, effective_gas=100) == 0
    )
    cross = compute_dual_vs_single_crossover_base_fee_wei(
        dual_feasible=True,
        dual_gross_spread_wei=1_150_000_000_000_000_000,
        dual_effective_gas=560_445,
        single_feasible=True,
        single_gross_spread_wei=800_000_000_000_000_000,
        single_effective_gas=225_950,
    )
    assert cross == 350_000_000_000_000_000 // (560_445 - 225_950)


# ---------------------------------------------------------------------------
# 4. Live block 26,758,015 phantom trap, dust/zero, and positive Megapool inflows
# ---------------------------------------------------------------------------


def test_block_26758015_phantom_liquidity_trap_and_megapool_inflow_frontier(
    rust_bridge: FastpathBridge,
) -> None:
    """Reproduces exact block 26,758,015 queue-locked 24.336 ETH vs 1.97e12 wei burnable proof."""
    probe = _make_cl_probe(ekubo_liquidity=6_000 * WAD)
    pools = _make_wsteth_pools_snapshot(multi_v4=True)

    rep = analyze_burnable_collateral_regime(
        probe,
        pools,
        resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
        reth_contract_eth_balance_wei=BLOCK_26758015_RETH_ETH_WEI,
        deposit_pool_balance_wei=BLOCK_26758015_DP_BALANCE_WEI,
        deposit_pool_excess_balance_wei=BLOCK_26758015_DP_EXCESS_WEI,
        reth_total_collateral_wei=BLOCK_26758015_TOTAL_COLLATERAL_WEI,
        deposit_pool_node_balance_wei=BLOCK_26758015_DP_NODE_BALANCE_WEI,
        legacy_deposit_pool_excess_balance_wei=BLOCK_26758015_LEGACY_EXCESS_WEI,
        bridge=rust_bridge,
        verify_python_parity=True,
    )
    assert verify_burnable_collateral_regime_report(rep) is True
    _assert_no_floats(rep)
    _assert_locked_flags(rep)

    coll = rep["collateral_state"]
    assert coll["resolved_deposit_pool_address"] == SATURN1_RESOLVED_DP
    assert coll["deposit_pool_upgraded_from_legacy"] is True
    assert coll["deposit_pool_node_balance_wei"] == str(BLOCK_26758015_DP_NODE_BALANCE_WEI)
    assert coll["queue_locked_deposit_pool_wei"] == str(BLOCK_26758015_DP_BALANCE_WEI)
    assert coll["immediately_burnable_eth_wei"] == str(BLOCK_26758015_TOTAL_COLLATERAL_WEI)
    assert coll["legacy_excess_phantom_wei"] == str(BLOCK_26758015_LEGACY_EXCESS_WEI)

    assess = rep["immediate_burnable_assessment"]
    assert assess["immediately_burnable_eth_wei"] == str(BLOCK_26758015_TOTAL_COLLATERAL_WEI)
    assert assess["immediate_actionability"] == ACTIONABILITY_UNPROFITABLE_AT_LIVE_BASE_FEE
    assert assess["live_winner"] == WINNER_NONE_PROFITABLE
    assert assess["live_net_profit_wei"] == "0"
    assert assess["smallest_profitable_megapool_inflow_wei"] is not None

    phantom = rep["phantom_deposit_pool_comparison"]
    assert phantom["phantom_liquidity_trap_detected"] is True
    assert phantom["legacy_stale_address_phantom_detected"] is True
    assert phantom["immediate_burnable_winner"] == WINNER_NONE_PROFITABLE
    assert phantom["immediate_burnable_net_profit_wei"] == "0"
    assert phantom["naive_deposit_pool_winner"] != WINNER_NONE_PROFITABLE
    naive_net = int(phantom["naive_deposit_pool_net_profit_wei"], 10)
    assert naive_net > 0
    assert int(phantom["phantom_profit_overstatement_wei"], 10) == naive_net

    # Default Megapool inflow ladder includes 7 ETH (whale Megapool 0x39c3911c ~6.95 ETH unlock)
    inflow_by_wei = {int(row["size_eth_wei"], 10): row for row in rep["megapool_inflow_frontier"]}
    assert 7 * WAD in inflow_by_wei
    row_7eth = inflow_by_wei[7 * WAD]
    assert row_7eth["is_reference_megapool_inflow"] is True
    assert row_7eth["live_winner"] != WINNER_NONE_PROFITABLE
    assert int(row_7eth["live_net_profit_wei"], 10) > 0

    # Zero-float deterministic Markdown rendering
    md1 = render_burnable_collateral_regime_markdown(rep)
    md2 = render_burnable_collateral_regime_markdown(rep)
    assert md1 == md2
    assert REPORT_SCHEMA in md1
    assert SATURN1_RESOLVED_DP in md1
    assert "24.336320" in md1
    assert "unprofitable_at_live_base_fee" in md1


def test_zero_dust_and_positive_direct_megapool_inflow_scenarios(
    rust_bridge: FastpathBridge,
) -> None:
    probe = _make_cl_probe(ekubo_liquidity=6_000 * WAD)
    pools = _make_wsteth_pools_snapshot(multi_v4=True)

    # (a) Zero immediately burnable ETH (0 wei) + 1 wei dust (max_burnable == 0) never crash!
    for tiny_wei in (0, 1):
        rep_zero = analyze_burnable_collateral_regime(
            probe,
            pools,
            resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
            reth_contract_eth_balance_wei=tiny_wei,
            deposit_pool_balance_wei=BLOCK_26758015_DP_BALANCE_WEI,
            deposit_pool_excess_balance_wei=0,
            reth_total_collateral_wei=tiny_wei,
            bridge=rust_bridge,
            verify_python_parity=True,
        )
        assert verify_burnable_collateral_regime_report(rep_zero) is True
        assert (
            rep_zero["immediate_burnable_assessment"]["immediate_actionability"]
            == ACTIONABILITY_ZERO_BURNABLE_COLLATERAL
        )
        assert rep_zero["immediate_burnable_assessment"]["max_burnable_reth_wei"] == "0"
        assert (
            rep_zero["phantom_deposit_pool_comparison"]["phantom_liquidity_trap_detected"] is True
        )

    # (b) Positive direct Megapool inflow: 7 ETH unlocks directly to rETH while 24.336 ETH is locked
    rep_7eth = analyze_burnable_collateral_regime(
        probe,
        pools,
        resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
        reth_contract_eth_balance_wei=7 * WAD,
        deposit_pool_balance_wei=BLOCK_26758015_DP_BALANCE_WEI,
        deposit_pool_excess_balance_wei=0,
        reth_total_collateral_wei=7 * WAD,
        deposit_pool_node_balance_wei=BLOCK_26758015_DP_NODE_BALANCE_WEI,
        legacy_deposit_pool_excess_balance_wei=BLOCK_26758015_LEGACY_EXCESS_WEI,
        bridge=rust_bridge,
        verify_python_parity=True,
    )
    assert verify_burnable_collateral_regime_report(rep_7eth) is True
    assess_7 = rep_7eth["immediate_burnable_assessment"]
    assert assess_7["live_winner"] != WINNER_NONE_PROFITABLE
    assert int(assess_7["live_net_profit_wei"], 10) > 0
    assert assess_7["immediate_actionability"] in {
        ACTIONABILITY_PROFITABLE_SINGLE_TX_EKUBO,
        ACTIONABILITY_PROFITABLE_SINGLE_TX_WSTETH,
        ACTIONABILITY_PROFITABLE_DUAL_DEEP_2TX,
    }
    # 7 ETH deduplicated with reference 7 ETH row!
    row_7 = next(
        r for r in rep_7eth["megapool_inflow_frontier"] if r["size_eth_wei"] == str(7 * WAD)
    )
    assert row_7["is_immediate_burnable_size"] is True
    assert row_7["is_reference_megapool_inflow"] is True
    # Naive 24.336 ETH still overstates profit relative to 7 ETH burnable!
    assert rep_7eth["phantom_deposit_pool_comparison"]["phantom_liquidity_trap_detected"] is True
    assert int(rep_7eth["phantom_deposit_pool_comparison"]["phantom_profit_overstatement_wei"]) > 0

    # (c) Large 30 ETH direct Megapool inflow beats queue-locked 24.336 ETH -> no overstatement!
    rep_30eth = analyze_burnable_collateral_regime(
        probe,
        pools,
        resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
        reth_contract_eth_balance_wei=30 * WAD,
        deposit_pool_balance_wei=BLOCK_26758015_DP_BALANCE_WEI,
        deposit_pool_excess_balance_wei=0,
        reth_total_collateral_wei=30 * WAD,
        bridge=rust_bridge,
        verify_python_parity=True,
    )
    assert verify_burnable_collateral_regime_report(rep_30eth) is True
    assert (
        rep_30eth["immediate_burnable_assessment"]["immediate_actionability"]
        == ACTIONABILITY_PROFITABLE_DUAL_DEEP_2TX
    )
    assert rep_30eth["phantom_deposit_pool_comparison"]["phantom_liquidity_trap_detected"] is False
    assert rep_30eth["phantom_deposit_pool_comparison"]["phantom_profit_overstatement_wei"] == "0"

    # (d) Pre-Saturn non-upgraded DP with zero queue lock (10 ETH all excess, overlaps ref 10 ETH)
    rep_presat = analyze_burnable_collateral_regime(
        probe,
        pools,
        resolved_deposit_pool_address=LEGACY_ROCKET_DEPOSIT_POOL_ADDRESS,
        reth_contract_eth_balance_wei=0,
        deposit_pool_balance_wei=10 * WAD,
        deposit_pool_excess_balance_wei=10 * WAD,
        reth_total_collateral_wei=10 * WAD,
        deposit_pool_node_balance_wei=None,
        legacy_deposit_pool_excess_balance_wei=10 * WAD,
        bridge=rust_bridge,
        verify_python_parity=True,
    )
    assert verify_burnable_collateral_regime_report(rep_presat) is True
    assert rep_presat["collateral_state"]["deposit_pool_upgraded_from_legacy"] is False
    assert rep_presat["collateral_state"]["queue_locked_deposit_pool_wei"] == "0"
    assert rep_presat["collateral_state"]["legacy_excess_phantom_wei"] == "0"
    assert rep_presat["phantom_deposit_pool_comparison"]["phantom_liquidity_trap_detected"] is False
    assert (
        rep_presat["phantom_deposit_pool_comparison"]["legacy_stale_address_phantom_detected"]
        is False
    )
    row_10 = next(
        r for r in rep_presat["megapool_inflow_frontier"] if r["size_eth_wei"] == str(10 * WAD)
    )
    assert row_10["is_immediate_burnable_size"] is True
    assert row_10["is_naive_deposit_pool_size"] is True
    assert row_10["is_reference_megapool_inflow"] is True
    assert len(rep_presat["megapool_inflow_frontier"]) == len(
        DEFAULT_REFERENCE_MEGAPOOL_INFLOWS_ETH_WEI
    )


# ---------------------------------------------------------------------------
# 5. Dynamic tick-gas calibration (3,305) & Rust == Python bit-exact parity
# ---------------------------------------------------------------------------


def test_dynamic_tick_gas_3305_and_rust_vs_python_fallback_parity(
    rust_bridge: FastpathBridge,
) -> None:
    probe = _make_cl_probe(ekubo_liquidity=6_000 * WAD)
    pools = _make_wsteth_pools_snapshot(multi_v4=True)
    drill = _make_osaka_whale_drill()

    rep_static = analyze_burnable_collateral_regime(
        probe,
        pools,
        resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
        reth_contract_eth_balance_wei=BLOCK_26758015_RETH_ETH_WEI,
        deposit_pool_balance_wei=BLOCK_26758015_DP_BALANCE_WEI,
        deposit_pool_excess_balance_wei=0,
        reth_total_collateral_wei=BLOCK_26758015_TOTAL_COLLATERAL_WEI,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        verify_python_parity=True,
    )
    rep_dyn_rust = analyze_burnable_collateral_regime(
        probe,
        pools,
        resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
        reth_contract_eth_balance_wei=BLOCK_26758015_RETH_ETH_WEI,
        deposit_pool_balance_wei=BLOCK_26758015_DP_BALANCE_WEI,
        deposit_pool_excess_balance_wei=0,
        reth_total_collateral_wei=BLOCK_26758015_TOTAL_COLLATERAL_WEI,
        osaka_whale_drill=drill,
        ekubo_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        bridge=rust_bridge,
        verify_python_parity=True,
    )
    rep_dyn_py = analyze_burnable_collateral_regime(
        probe,
        pools,
        resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
        reth_contract_eth_balance_wei=BLOCK_26758015_RETH_ETH_WEI,
        deposit_pool_balance_wei=BLOCK_26758015_DP_BALANCE_WEI,
        deposit_pool_excess_balance_wei=0,
        reth_total_collateral_wei=BLOCK_26758015_TOTAL_COLLATERAL_WEI,
        osaka_whale_drill=drill,
        ekubo_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        allow_python_fallback=True,
    )

    assert verify_burnable_collateral_regime_report(rep_static) is True
    assert verify_burnable_collateral_regime_report(rep_dyn_rust) is True
    assert verify_burnable_collateral_regime_report(rep_dyn_py) is True

    assert rep_dyn_rust["provenance"]["compute_backend"] == COMPUTE_BACKEND_RUST
    assert rep_dyn_py["provenance"]["compute_backend"] == COMPUTE_BACKEND_PYTHON_FALLBACK
    assert (
        rep_dyn_rust["provenance"]["rust_result_sha256"]
        == rep_dyn_py["provenance"]["rust_result_sha256"]
    )
    assert rep_dyn_rust["megapool_inflow_frontier"] == rep_dyn_py["megapool_inflow_frontier"]
    assert (
        rep_dyn_rust["immediate_burnable_assessment"] == rep_dyn_py["immediate_burnable_assessment"]
    )
    assert (
        rep_dyn_rust["phantom_deposit_pool_comparison"]
        == rep_dyn_py["phantom_deposit_pool_comparison"]
    )
    assert rep_dyn_rust["summary"] == rep_dyn_py["summary"]
    assert rep_dyn_rust["gas_model"]["ekubo_0d_gas_source"] == "osaka_whale_drill_calibrated"

    # Cross-tick dynamic gas strictly raises effective gas & lowers net profit on whale inflow
    whale_static = rep_static["megapool_inflow_frontier"][-1]
    whale_dyn = rep_dyn_rust["megapool_inflow_frontier"][-1]
    assert whale_dyn["live_effective_gas"] > whale_static["live_effective_gas"]
    assert int(whale_dyn["live_net_profit_wei"], 10) < int(whale_static["live_net_profit_wei"], 10)


def test_python_fallback_works_standalone_without_native_rust_bridge() -> None:
    """Pure-Python fallback evaluates block 26,758,015 and passes fail-closed verification."""
    probe = _make_cl_probe(ekubo_liquidity=6_000 * WAD)
    pools = _make_wsteth_pools_snapshot(multi_v4=True)
    rep = analyze_burnable_collateral_regime(
        probe,
        pools,
        resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
        reth_contract_eth_balance_wei=BLOCK_26758015_RETH_ETH_WEI,
        deposit_pool_balance_wei=BLOCK_26758015_DP_BALANCE_WEI,
        deposit_pool_excess_balance_wei=0,
        reth_total_collateral_wei=BLOCK_26758015_TOTAL_COLLATERAL_WEI,
        deposit_pool_node_balance_wei=BLOCK_26758015_DP_NODE_BALANCE_WEI,
        legacy_deposit_pool_excess_balance_wei=BLOCK_26758015_LEGACY_EXCESS_WEI,
        allow_python_fallback=True,
    )
    assert verify_burnable_collateral_regime_report(rep) is True
    assert rep["provenance"]["compute_backend"] == COMPUTE_BACKEND_PYTHON_FALLBACK
    assert rep["phantom_deposit_pool_comparison"]["phantom_liquidity_trap_detected"] is True
    assert rep["phantom_deposit_pool_comparison"]["legacy_stale_address_phantom_detected"] is True
    assert (
        rep["immediate_burnable_assessment"]["immediate_actionability"]
        == ACTIONABILITY_UNPROFITABLE_AT_LIVE_BASE_FEE
    )


# ---------------------------------------------------------------------------
# 6. Same-block binding & collateral_snapshot fail-closed refusals
# ---------------------------------------------------------------------------


def test_same_block_binding_and_collateral_snapshot_refusals(
    rust_bridge: FastpathBridge,
) -> None:
    probe = _make_cl_probe()
    pools = _make_wsteth_pools_snapshot(
        provenance={
            "chain_id": 1,
            "block_number": BLOCK_26758015,
            "block_hash": BLOCK_26758015_HASH,
            "parent_hash": BLOCK_26758015_PARENT_HASH,
            "block_timestamp": BLOCK_26758015_TIMESTAMP,
            "base_fee_per_gas_wei": str(BLOCK_26758015_BASE_FEE_WEI),
            "exchange_rate_wad": str(BLOCK_26758015_EXCHANGE_RATE_WAD),
        }
    )
    snap = _make_sealed_collateral_snapshot()

    # Sealed snapshot binds cleanly
    rep = analyze_burnable_collateral_regime(
        probe, pools, collateral_snapshot=snap, bridge=rust_bridge
    )
    assert verify_burnable_collateral_regime_report(rep) is True
    assert rep["provenance"]["collateral_source"] == COLLATERAL_SOURCE_SNAPSHOT_JSON
    assert rep["provenance"]["collateral_snapshot_schema"] == COLLATERAL_SNAPSHOT_SCHEMA
    assert rep["provenance"]["collateral_snapshot_report_sha256"] == snap["report_sha256"]

    # Unsealed valid collateral snapshot also binds cleanly
    unsealed = {
        "chain_id": 1,
        "block_number": BLOCK_26758015,
        "block_hash": BLOCK_26758015_HASH,
        "exchange_rate_wad": str(BLOCK_26758015_EXCHANGE_RATE_WAD),
        "resolved_deposit_pool_address": SATURN1_RESOLVED_DP,
        "reth_contract_eth_balance_wei": str(BLOCK_26758015_RETH_ETH_WEI),
        "deposit_pool_balance_wei": str(BLOCK_26758015_DP_BALANCE_WEI),
        "deposit_pool_excess_balance_wei": "0",
        "reth_total_collateral_wei": str(BLOCK_26758015_TOTAL_COLLATERAL_WEI),
    }
    rep_unsealed = analyze_burnable_collateral_regime(
        probe, pools, collateral_snapshot=unsealed, bridge=rust_bridge
    )
    assert verify_burnable_collateral_regime_report(rep_unsealed) is True
    assert rep_unsealed["provenance"]["collateral_snapshot_schema"] is None

    # Mismatched snapshot block_number / block_hash / parent_hash / exchange_rate refused!
    with pytest.raises(ValueError, match="same-block mismatch"):
        analyze_burnable_collateral_regime(
            probe,
            pools,
            collateral_snapshot=_make_sealed_collateral_snapshot(block_number=BLOCK_26758015 + 1),
            bridge=rust_bridge,
        )
    with pytest.raises(ValueError, match="same-block mismatch"):
        analyze_burnable_collateral_regime(
            probe,
            pools,
            collateral_snapshot=_make_sealed_collateral_snapshot(block_hash="0x" + "ef" * 32),
            bridge=rust_bridge,
        )
    with pytest.raises(ValueError, match="parent_hash mismatch"):
        analyze_burnable_collateral_regime(
            probe,
            pools,
            collateral_snapshot=_make_sealed_collateral_snapshot(parent_hash="0x" + "ee" * 32),
            bridge=rust_bridge,
        )
    with pytest.raises(ValueError, match="exchange_rate_wad mismatch"):
        analyze_burnable_collateral_regime(
            probe,
            pools,
            collateral_snapshot=_make_sealed_collateral_snapshot(
                exchange_rate_wad=BLOCK_26758015_EXCHANGE_RATE_WAD + 1
            ),
            bridge=rust_bridge,
        )

    # Tampered sealed snapshot refused!
    bad_snap = copy.deepcopy(snap)
    bad_snap["collateral_state"]["deposit_pool_balance_wei"] = "999"
    with pytest.raises(ValueError, match="collateral_snapshot failed fail-closed verification"):
        analyze_burnable_collateral_regime(
            probe, pools, collateral_snapshot=bad_snap, bridge=rust_bridge
        )

    # Mixing snapshot + explicit refused!
    with pytest.raises(ValueError, match="not both"):
        analyze_burnable_collateral_regime(
            probe,
            pools,
            collateral_snapshot=snap,
            resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
            bridge=rust_bridge,
        )

    # Pool-to-pool same-block mismatches refused!
    with pytest.raises(ValueError, match="block_number"):
        analyze_burnable_collateral_regime(
            probe,
            _make_wsteth_pools_snapshot(block_number=BLOCK_26758015 + 1),
            collateral_snapshot=snap,
            bridge=rust_bridge,
        )
    with pytest.raises(ValueError, match="block_hash"):
        analyze_burnable_collateral_regime(
            probe,
            _make_wsteth_pools_snapshot(block_hash="0x" + "fe" * 32),
            collateral_snapshot=snap,
            bridge=rust_bridge,
        )


# ---------------------------------------------------------------------------
# 7. CLI tests: offline + mocked 10-call --live-capture + budget/429/reorg
# ---------------------------------------------------------------------------


def _w(val: int, *, signed: bool = False) -> bytes:
    return int(val).to_bytes(32, "big", signed=signed)


def _encode_v4_slot0(sqrt_p: int, tick: int, proto_fee: int, lp_fee: int) -> bytes:
    return b"".join((_w(sqrt_p), _w(tick, signed=True), _w(proto_fee), _w(lp_fee)))


def _encode_v4_tick_liq(gross: int, net: int) -> bytes:
    return b"".join((_w(gross), _w(net, signed=True)))


def _build_bitmap_words(ticks: list[int], spacing: int) -> dict[int, int]:
    words: dict[int, int] = {}
    for tick in ticks:
        word_pos, bit_pos = compute_tick_word_and_bit(tick, spacing)
        words[word_pos] = words.get(word_pos, 0) | (1 << bit_pos)
    return words


def _make_ms_clock(start_ms: int = 1_798_830_000_000) -> Callable[[], int]:
    state = [start_ms]

    def _tick() -> int:
        state[0] += 250
        return state[0]

    return _tick


class _Unified10CallMainnetRpc:
    """Mocked Mainnet JSON-RPC handling 8-call pool snapshots + Call 9 RocketStorage + Call 10."""

    def __init__(
        self,
        *,
        resolved_dp: str = SATURN1_RESOLVED_DP,
        dp_balance_wei: int = BLOCK_26758015_DP_BALANCE_WEI,
        dp_excess_wei: int = BLOCK_26758015_DP_EXCESS_WEI,
        dp_node_balance_wei: int | None = BLOCK_26758015_DP_NODE_BALANCE_WEI,
        reth_eth_wei: int = BLOCK_26758015_RETH_ETH_WEI,
        reth_total_collateral_wei: int = BLOCK_26758015_TOTAL_COLLATERAL_WEI,
        legacy_excess_wei: int | None = BLOCK_26758015_LEGACY_EXCESS_WEI,
        call9_http_status: int = 200,
        call9_zero_address: bool = False,
        call10_http_status: int = 200,
        call10_reorg_parent_hash: str | None = None,
        call10_bad_exchange_rate: int | None = None,
    ) -> None:
        self.block_number = BLOCK_26758015
        self.block_hash = BLOCK_26758015_HASH
        self.parent_hash = BLOCK_26758015_PARENT_HASH
        self.timestamp = BLOCK_26758015_TIMESTAMP
        self.base_fee_wei = BLOCK_26758015_BASE_FEE_WEI
        self.exchange_rate_wad = BLOCK_26758015_EXCHANGE_RATE_WAD
        self.resolved_dp = resolved_dp
        self.dp_balance_wei = dp_balance_wei
        self.dp_excess_wei = dp_excess_wei
        self.dp_node_balance_wei = dp_node_balance_wei
        self.reth_eth_wei = reth_eth_wei
        self.reth_total_collateral_wei = reth_total_collateral_wei
        self.legacy_excess_wei = legacy_excess_wei
        self.call9_http_status = call9_http_status
        self.call9_zero_address = call9_zero_address
        self.call10_http_status = call10_http_status
        self.call10_reorg_parent_hash = call10_reorg_parent_hash
        self.call10_bad_exchange_rate = call10_bad_exchange_rate
        self.rpc_calls: list[dict[str, Any]] = []

        self.v3_100 = (1571, 85_702_342_881_059_841_580_779_280_873, 207_231_076_146_990_996_711)
        self.v3_500 = (1571, 85_702_342_881_059_841_580_779_280_873, 120 * WAD)
        self.v4_c1 = (1571, 85_702_342_881_059_841_580_779_280_873, 90 * WAD)
        self.v4_e8 = (1571, 85_702_342_881_059_841_580_779_280_873, 80 * WAD)

        self.ek_dir_tick = -145_500
        self.ek_dir_raw = _encode_ekubo_raw_mid(self.ek_dir_tick)
        self.ek_dir_liq = 6_000 * WAD
        ek_dir_lower = (self.ek_dir_tick // 1_000) * 1_000
        d1 = (self.ek_dir_liq * 3) // 4
        d2 = self.ek_dir_liq // 2
        d3 = self.ek_dir_liq // 4
        d4 = self.ek_dir_liq // 8
        self.ek_dir_ticks: dict[int, tuple[int, int]] = {
            ek_dir_lower: (self.ek_dir_liq - d1 + WAD, self.ek_dir_liq - d1),
            ek_dir_lower - 1_000: (d1 - d2 + WAD, d1 - d2),
            ek_dir_lower - 2_000: (d2 - d3 + WAD, d2 - d3),
            ek_dir_lower - 3_000: (d3 - d4 + WAD, d3 - d4),
            ek_dir_lower - 4_000: (d4, d4),
        }

        self.ek_ws_tick = -216_750
        self.ek_ws_raw = _encode_ekubo_raw_mid(self.ek_ws_tick)
        self.ek_ws_liq = 80_000 * WAD
        ek_ws_lower = (self.ek_ws_tick // 100) * 100
        w1 = (self.ek_ws_liq * 3) // 2
        w2 = self.ek_ws_liq * 2
        self.ek_ws_ticks: dict[int, tuple[int, int]] = {
            ek_ws_lower: (abs(self.ek_ws_liq - w1) + WAD, self.ek_ws_liq - w1),
            ek_ws_lower - 100: (abs(w1 - w2) + WAD, w1 - w2),
            ek_ws_lower - 400: (w2, w2),
        }

        self.v4_p_tick = 654
        self.v4_p_sqrt = (
            sqrt_price_at_tick(self.v4_p_tick) + sqrt_price_at_tick(self.v4_p_tick + 1)
        ) // 2
        self.v4_p_liq = 120_000 * WAD
        self.v4_p_proto = 102_425
        p1 = (self.v4_p_liq * 4) // 5
        p2 = (self.v4_p_liq * 3) // 5
        p3 = (self.v4_p_liq * 2) // 5
        self.v4_p_ticks: dict[int, tuple[int, int]] = {
            654: (self.v4_p_liq - p1 + WAD, self.v4_p_liq - p1),
            650: (p1 - p2 + WAD, p1 - p2),
            640: (p2 - p3 + WAD, p2 - p3),
            600: (p3, p3),
        }
        self.v4_p_bitmap = _build_bitmap_words(
            list(self.v4_p_ticks), q2.UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING
        )

        self.v4_s_tick = 658
        self.v4_s_sqrt = (
            sqrt_price_at_tick(self.v4_s_tick) + sqrt_price_at_tick(self.v4_s_tick + 1)
        ) // 2
        self.v4_s_liq = 8_000 * WAD
        self.v4_s_proto = 1_638_800
        self.v4_s_ticks: dict[int, tuple[int, int]] = {650: (self.v4_s_liq, self.v4_s_liq)}
        self.v4_s_bitmap = _build_bitmap_words(
            list(self.v4_s_ticks), q2.UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING
        )

        self.ekubo_slot_lookup: dict[int, tuple[int, int]] = {}
        for k in range(64):
            t_dir = ek_dir_lower - k * 1_000
            slot_dir = compute_ekubo_tick_info_slot(EKUBO_ETH_RETH_POOL_ID, t_dir)
            if t_dir in self.ek_dir_ticks:
                self.ekubo_slot_lookup[slot_dir] = self.ek_dir_ticks[t_dir]
            t_ws = ek_ws_lower - k * 100
            slot_ws = compute_ekubo_tick_info_slot(q2.EKUBO_ETH_WSTETH_POOL_ID, t_ws)
            if t_ws in self.ek_ws_ticks:
                self.ekubo_slot_lookup[slot_ws] = self.ek_ws_ticks[t_ws]

    def _respond_subcall(
        self, target: str, calldata: bytes, *, is_call10: bool
    ) -> tuple[bool, bytes]:
        target = target.lower()
        sel, args = calldata[:4], calldata[4:]

        if target == MULTICALL3_ADDRESS:
            if sel == SEL_GET_BLOCK_NUMBER:
                return True, _w(self.block_number)
            if sel == cl_probe_script.SEL_GET_LAST_BLOCK_HASH:
                ph = (
                    self.call10_reorg_parent_hash
                    if (is_call10 and self.call10_reorg_parent_hash is not None)
                    else self.parent_hash
                )
                return True, bytes.fromhex(ph[2:])
            if sel == cl_probe_script.SEL_GET_CHAIN_ID:
                return True, _w(1)
            if sel == SEL_GET_ETH_BALANCE:
                addr = "0x" + args[12:32].hex()
                assert addr == RETH_TOKEN_ADDRESS
                return True, _w(self.reth_eth_wei)

        if target == self.resolved_dp:
            if sel == SEL_GET_BALANCE:
                return True, _w(self.dp_balance_wei)
            if sel == SEL_GET_EXCESS_BALANCE:
                return True, _w(self.dp_excess_wei)
            if sel == SEL_GET_NODE_BALANCE:
                if self.dp_node_balance_wei is None:
                    return False, b""
                return True, _w(self.dp_node_balance_wei)

        if target == LEGACY_ROCKET_DEPOSIT_POOL_ADDRESS and sel == SEL_GET_EXCESS_BALANCE:
            if self.legacy_excess_wei is None:
                return False, b""
            return True, _w(self.legacy_excess_wei)

        if target == RETH_TOKEN_ADDRESS:
            if sel == SEL_GET_EXCHANGE_RATE:
                rate = (
                    self.call10_bad_exchange_rate
                    if (is_call10 and self.call10_bad_exchange_rate is not None)
                    else self.exchange_rate_wad
                )
                return True, _w(rate)
            if sel == SEL_GET_TOTAL_COLLATERAL:
                return True, _w(self.reth_total_collateral_wei)

        if target in (UNIV3_100_ADDRESS, UNIV3_500_ADDRESS):
            fee, (tick, sqrt_p, liq) = (
                (100, self.v3_100) if target == UNIV3_100_ADDRESS else (500, self.v3_500)
            )
            if sel == SEL_TOKEN0:
                return True, _w(int(RETH_TOKEN, 16))
            if sel == SEL_TOKEN1:
                return True, _w(int(WETH, 16))
            if sel == SEL_FEE:
                return True, _w(fee)
            if sel == SEL_SLOT0:
                return True, b"".join(
                    (_w(sqrt_p), _w(tick, signed=True), _w(0), _w(1), _w(1), _w(0), _w(1))
                )
            if sel == SEL_LIQUIDITY:
                return True, _w(liq)
            if sel == UNIV3_TICK_BITMAP_SELECTOR:
                return True, _w(0)
            if sel == UNIV3_TICKS_SELECTOR:
                return True, b"".join(_w(0) for _ in range(8))

        if target == UNIV4_STATE_VIEW:
            pid = "0x" + args[:32].hex()
            if sel == SEL_V4_GET_SLOT0:
                if pid == UNIV4_C1ACF514_POOL_ID:
                    return True, _encode_v4_slot0(self.v4_c1[1], self.v4_c1[0], 0, 20_500)
                if pid == UNIV4_E8CD99D0_POOL_ID:
                    return True, _encode_v4_slot0(self.v4_e8[1], self.v4_e8[0], 0, 500)
                if pid == q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID:
                    return True, _encode_v4_slot0(
                        self.v4_p_sqrt,
                        self.v4_p_tick,
                        self.v4_p_proto,
                        q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
                    )
                if pid == q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID:
                    return True, _encode_v4_slot0(
                        self.v4_s_sqrt,
                        self.v4_s_tick,
                        self.v4_s_proto,
                        q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
                    )
            if sel == SEL_V4_GET_LIQUIDITY:
                liq_map = {
                    UNIV4_C1ACF514_POOL_ID: self.v4_c1[2],
                    UNIV4_E8CD99D0_POOL_ID: self.v4_e8[2],
                    q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: self.v4_p_liq,
                    q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: self.v4_s_liq,
                }
                return True, _w(liq_map[pid])
            if sel == UNIV4_GET_TICK_BITMAP_SELECTOR:
                word_pos = int.from_bytes(args[32:64], "big", signed=True)
                if pid == q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID:
                    return True, _w(self.v4_p_bitmap.get(word_pos, 0))
                if pid == q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID:
                    return True, _w(self.v4_s_bitmap.get(word_pos, 0))
                return True, _w(0)
            if sel == UNIV4_GET_TICK_LIQUIDITY_SELECTOR:
                tick_val = int.from_bytes(args[32:64], "big", signed=True)
                if pid == q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID:
                    gross, net = self.v4_p_ticks[tick_val]
                    return True, _encode_v4_tick_liq(gross, net)
                if pid == q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID:
                    gross, net = self.v4_s_ticks[tick_val]
                    return True, _encode_v4_tick_liq(gross, net)
                return True, _encode_v4_tick_liq(0, 0)

        if target == EKUBO_CORE and sel == EKUBO_SLOAD_SELECTOR:
            if len(args) == 32:
                pid = "0x" + args.hex()
                if pid == EKUBO_ETH_RETH_POOL_ID:
                    return True, encode_ekubo_pool_state_word(
                        self.ek_dir_raw, self.ek_dir_tick, self.ek_dir_liq
                    )
                if pid == q2.EKUBO_ETH_WSTETH_POOL_ID:
                    return True, encode_ekubo_pool_state_word(
                        self.ek_ws_raw, self.ek_ws_tick, self.ek_ws_liq
                    )
            out_words: list[bytes] = []
            for offset in range(0, len(args), 32):
                slot_int = int.from_bytes(args[offset : offset + 32], "big")
                if slot_int in self.ekubo_slot_lookup:
                    gross, net = self.ekubo_slot_lookup[slot_int]
                    out_words.append(encode_ekubo_tick_info_word(gross, net))
                else:
                    out_words.append(b"\x00" * 32)
            return True, b"".join(out_words)

        raise AssertionError(f"unexpected subcall target={target} sel=0x{sel.hex()}")

    def http_post(self, _url: str, body: bytes) -> tuple[int, bytes]:
        req = json.loads(body.decode("utf-8"))
        self.rpc_calls.append(req)
        req_id = req["id"]
        method = req["method"]
        params = req["params"]

        if method == "eth_getBlockByNumber":
            payload = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "number": hex(self.block_number),
                    "hash": self.block_hash,
                    "parentHash": self.parent_hash,
                    "timestamp": hex(self.timestamp),
                    "baseFeePerGas": hex(self.base_fee_wei),
                },
            }
            return 200, json.dumps(payload).encode("utf-8")

        if method == "eth_call":
            call_obj = params[0]
            to_addr = call_obj["to"].lower()
            raw_data = bytes.fromhex(call_obj["data"][2:])

            # Call 9: RocketStorage.getAddress(keccak("contract.addressrocketDepositPool"))
            if to_addr == ROCKET_STORAGE_ADDRESS:
                assert raw_data == SEL_GET_ADDRESS + ROCKET_DEPOSIT_POOL_KEY_BYTES32
                if self.call9_http_status != 200:
                    return self.call9_http_status, b'{"error":"rate limited"}'
                target_dp = ZERO_ADDRESS if self.call9_zero_address else self.resolved_dp
                res_hex = "0x" + ("00" * 12) + target_dp[2:]
                return 200, json.dumps({"jsonrpc": "2.0", "id": req_id, "result": res_hex}).encode(
                    "utf-8"
                )

            # Multicall3.aggregate3 (Calls 1..8 and Call 10)
            assert to_addr == MULTICALL3_ADDRESS
            assert raw_data[:4] == SEL_AGGREGATE3
            (subcalls,) = abi_decode(["(address,bool,bytes)[]"], raw_data[4:])
            is_call10 = any(t.lower() == self.resolved_dp for t, _, _ in subcalls)
            if is_call10 and self.call10_http_status != 200:
                return self.call10_http_status, b'{"error":"rate limited"}'
            results = [self._respond_subcall(t, d, is_call10=is_call10) for t, _, d in subcalls]
            encoded = "0x" + abi_encode(["(bool,bytes)[]"], [results]).hex()
            return 200, json.dumps({"jsonrpc": "2.0", "id": req_id, "result": encoded}).encode(
                "utf-8"
            )

        raise AssertionError(f"unexpected RPC method: {method}")


def test_cli_offline_explicit_snapshot_and_exclusive_writes(
    tmp_path: Path,
    rust_bridge: FastpathBridge,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cl_path = tmp_path.joinpath("cl_probe.json")
    ws_path = tmp_path.joinpath("wsteth_pools.json")
    drill_path = tmp_path.joinpath("osaka_drill.json")
    snap_path = tmp_path.joinpath("collateral_snapshot.json")
    cl_path.write_bytes(canonical_json(_make_cl_probe()) + b"\n")
    ws_path.write_bytes(canonical_json(_make_wsteth_pools_snapshot()) + b"\n")
    drill_path.write_bytes(canonical_json(_make_osaka_whale_drill()) + b"\n")
    snap_path.write_bytes(canonical_json(_make_sealed_collateral_snapshot()) + b"\n")

    # (1) Offline explicit wei flags with calibrated tick gas 3,305 & Python parity
    out_json = tmp_path.joinpath("offline_explicit.json")
    out_md = tmp_path.joinpath("offline_explicit.md")
    rc = coll_cli.main(
        [
            "--cl-probe-json",
            str(cl_path),
            "--wsteth-pools-json",
            str(ws_path),
            "--osaka-whale-drill-json",
            str(drill_path),
            "--resolved-deposit-pool-address",
            "0x" + SATURN1_RESOLVED_DP[2:].upper(),  # CLI normalizes uppercase/checksummed hex
            "--deposit-pool-balance-wei",
            str(BLOCK_26758015_DP_BALANCE_WEI),
            "--deposit-pool-excess-balance-wei",
            str(BLOCK_26758015_DP_EXCESS_WEI),
            "--reth-contract-eth-balance-wei",
            str(BLOCK_26758015_RETH_ETH_WEI),
            "--reth-total-collateral-wei",
            str(BLOCK_26758015_TOTAL_COLLATERAL_WEI),
            "--deposit-pool-node-balance-wei",
            str(BLOCK_26758015_DP_NODE_BALANCE_WEI),
            "--legacy-deposit-pool-excess-balance-wei",
            str(BLOCK_26758015_LEGACY_EXCESS_WEI),
            "--ekubo-per-crossed-tick-gas",
            str(CALIBRATED_TICK_GAS),
            "--wsteth-per-crossed-tick-gas",
            str(CALIBRATED_TICK_GAS),
            "--verify-python-parity",
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ],
        bridge=rust_bridge,
    )
    assert rc == 0
    stdout_doc = strict_json_loads(capsys.readouterr().out)
    assert stdout_doc["schema"] == REPORT_SCHEMA
    assert stdout_doc["capture_mode"] == CAPTURE_MODE_OFFLINE
    assert stdout_doc["capture_requests_used"] == 0
    assert stdout_doc["python_parity_verified"] is True
    assert stdout_doc["phantom_liquidity_trap_detected"] is True
    assert stdout_doc["legacy_stale_address_phantom_detected"] is True
    assert stdout_doc["rpc_cost_usd_micros"] == 0

    disk_doc = strict_json_loads(out_json.read_bytes())
    assert verify_burnable_collateral_regime_report(disk_doc)
    _assert_no_floats(disk_doc)
    _assert_locked_flags(disk_doc)
    assert disk_doc["provenance"]["collateral_source"] == COLLATERAL_SOURCE_EXPLICIT
    assert out_md.is_file()

    # (2) Offline --collateral-snapshot-json mode
    out_snap = tmp_path.joinpath("offline_snap.json")
    rc_snap = coll_cli.main(
        [
            "--cl-probe-json",
            str(cl_path),
            "--wsteth-pools-json",
            str(ws_path),
            "--collateral-snapshot-json",
            str(snap_path),
            "--output-json",
            str(out_snap),
        ],
        bridge=rust_bridge,
    )
    assert rc_snap == 0
    snap_doc = strict_json_loads(out_snap.read_bytes())
    assert verify_burnable_collateral_regime_report(snap_doc)
    assert snap_doc["provenance"]["collateral_source"] == COLLATERAL_SOURCE_SNAPSHOT_JSON

    # (3) Exclusive atomic write refuses overwrite & refuses symlinks
    rc_overwrite = coll_cli.main(
        [
            "--cl-probe-json",
            str(cl_path),
            "--wsteth-pools-json",
            str(ws_path),
            "--collateral-snapshot-json",
            str(snap_path),
            "--output-json",
            str(out_json),
        ],
        bridge=rust_bridge,
    )
    assert rc_overwrite == 2
    assert "refusing to overwrite" in capsys.readouterr().err

    sym_out = tmp_path.joinpath("sym_out.json")
    sym_out.symlink_to(tmp_path.joinpath("nonexistent.json"))
    rc_sym = coll_cli.main(
        [
            "--cl-probe-json",
            str(cl_path),
            "--wsteth-pools-json",
            str(ws_path),
            "--collateral-snapshot-json",
            str(snap_path),
            "--output-json",
            str(sym_out),
        ],
        bridge=rust_bridge,
    )
    assert rc_sym == 2


def test_cli_mocked_10call_live_capture_budget_429_conservation_and_reorg(
    tmp_path: Path,
    rust_bridge: FastpathBridge,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Mocked --live-capture executes exactly 10 free RPC calls and fails closed on every fault."""
    # (1) Happy-path 10-call live capture at exact block 26,758,015 values
    rpc = _Unified10CallMainnetRpc()
    ledger = tmp_path.joinpath("live_ledger.sqlite3")
    ev_dir = tmp_path.joinpath("live_evidence")
    out_json = tmp_path.joinpath("live_regime.json")
    out_md = tmp_path.joinpath("live_regime.md")

    rc = coll_cli.main(
        [
            "--live-capture",
            "--ledger-path",
            str(ledger),
            "--evidence-dir",
            str(ev_dir),
            "--rpc-url",
            "https://ethereum-rpc.publicnode.com",
            "--min-interval-ms",
            "0",
            "--ekubo-per-crossed-tick-gas",
            str(CALIBRATED_TICK_GAS),
            "--wsteth-per-crossed-tick-gas",
            str(CALIBRATED_TICK_GAS),
            "--verify-python-parity",
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ],
        bridge=rust_bridge,
        http_post=rpc.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
    )
    assert rc == 0
    assert len(rpc.rpc_calls) == 10  # 4 cl_probe + 4 wsteth_pools + Call 9 + Call 10!
    stdout_doc = strict_json_loads(capsys.readouterr().out)
    assert stdout_doc["capture_mode"] == CAPTURE_MODE_LIVE_MULTICALL3
    assert stdout_doc["capture_requests_used"] == 10
    assert stdout_doc["resolved_deposit_pool_address"] == SATURN1_RESOLVED_DP
    assert stdout_doc["phantom_liquidity_trap_detected"] is True
    assert stdout_doc["legacy_stale_address_phantom_detected"] is True
    assert stdout_doc["rpc_cost_usd_micros"] == 0

    disk_doc = strict_json_loads(out_json.read_bytes())
    assert verify_burnable_collateral_regime_report(disk_doc)
    assert disk_doc["provenance"]["collateral_source"] == COLLATERAL_SOURCE_LIVE_MULTICALL3
    assert disk_doc["provenance"]["capture_requests_used"] == 10
    assert ev_dir.joinpath("cl_probe.json").is_file()
    assert ev_dir.joinpath("wsteth_pools.json").is_file()
    assert ev_dir.joinpath("collateral_snapshot.json").is_file()
    assert out_md.is_file()
    with RpcBudget(
        ledger, (BudgetPolicy(SOURCE_ALIAS, 10, 0),), require_existing=True, read_only=True
    ) as b_ok:
        assert b_ok.counts()[SOURCE_ALIAS] == 6  # 4 wsteth_pools + Call 9 + Call 10

    # (2) Pre-Saturn optional reverts (getNodeBalance & legacy getExcessBalance fail) succeed!
    rpc_pre = _Unified10CallMainnetRpc(dp_node_balance_wei=None, legacy_excess_wei=None)
    out_pre = tmp_path.joinpath("live_presat.json")
    rc_pre = coll_cli.main(
        [
            "--live-capture",
            "--ledger-path",
            str(tmp_path.joinpath("ledger_pre.sqlite3")),
            "--evidence-dir",
            str(tmp_path.joinpath("ev_pre")),
            "--output-json",
            str(out_pre),
        ],
        bridge=rust_bridge,
        http_post=rpc_pre.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
    )
    assert rc_pre == 0
    assert len(rpc_pre.rpc_calls) == 10
    pre_doc = strict_json_loads(out_pre.read_bytes())
    assert verify_burnable_collateral_regime_report(pre_doc)
    assert pre_doc["collateral_state"]["deposit_pool_node_balance_wei"] is None
    assert pre_doc["collateral_state"]["legacy_deposit_pool_excess_balance_wei"] is None

    # (3) Exhausted SQLite RpcBudget preflight (< 6 remaining) stops BEFORE ANY RPC I/O (0 calls!)
    tight_ledger = tmp_path.joinpath("tight_ledger.sqlite3")
    policy = BudgetPolicy(source=SOURCE_ALIAS, max_requests=6, min_interval_ms=0)
    with RpcBudget(tight_ledger, (policy,)) as budget:
        budget.reserve_now(SOURCE_ALIAS, clock=lambda: 1_798_830_000_000)
    rpc_budget = _Unified10CallMainnetRpc()
    out_budget = tmp_path.joinpath("budget_out.json")
    rc_budget = coll_cli.main(
        [
            "--live-capture",
            "--max-requests",
            "6",
            "--min-interval-ms",
            "0",
            "--ledger-path",
            str(tight_ledger),
            "--evidence-dir",
            str(tmp_path.joinpath("budget_ev")),
            "--output-json",
            str(out_budget),
        ],
        bridge=rust_bridge,
        http_post=rpc_budget.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
    )
    assert rc_budget == 1
    assert len(rpc_budget.rpc_calls) == 0
    assert not out_budget.exists()
    assert "BudgetRefused" in capsys.readouterr().err

    # (4) HTTP 429 on Call 9 stops at 9 calls (ZERO retries) and keeps ledger reservation (5)
    rpc_429_c9 = _Unified10CallMainnetRpc(call9_http_status=429)
    ledger_c9 = tmp_path.joinpath("ledger_429_c9.sqlite3")
    out_c9 = tmp_path.joinpath("out_429_c9.json")
    rc_c9 = coll_cli.main(
        [
            "--live-capture",
            "--min-interval-ms",
            "0",
            "--ledger-path",
            str(ledger_c9),
            "--evidence-dir",
            str(tmp_path.joinpath("ev_429_c9")),
            "--output-json",
            str(out_c9),
        ],
        bridge=rust_bridge,
        http_post=rpc_429_c9.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
    )
    assert rc_c9 == 1
    assert len(rpc_429_c9.rpc_calls) == 9
    assert not out_c9.exists()
    assert "RateLimited" in capsys.readouterr().err
    with RpcBudget(
        ledger_c9, (BudgetPolicy(SOURCE_ALIAS, 10, 0),), require_existing=True, read_only=True
    ) as bc9:
        assert bc9.counts()[SOURCE_ALIAS] == 5

    # (5) HTTP 429 on Call 10 stops at 10 calls (ZERO retries) and keeps ledger reservation (6)
    rpc_429_c10 = _Unified10CallMainnetRpc(call10_http_status=429)
    ledger_c10 = tmp_path.joinpath("ledger_429_c10.sqlite3")
    out_c10 = tmp_path.joinpath("out_429_c10.json")
    rc_c10 = coll_cli.main(
        [
            "--live-capture",
            "--min-interval-ms",
            "0",
            "--ledger-path",
            str(ledger_c10),
            "--evidence-dir",
            str(tmp_path.joinpath("ev_429_c10")),
            "--output-json",
            str(out_c10),
        ],
        bridge=rust_bridge,
        http_post=rpc_429_c10.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
    )
    assert rc_c10 == 1
    assert len(rpc_429_c10.rpc_calls) == 10
    assert not out_c10.exists()
    assert "RateLimited" in capsys.readouterr().err
    with RpcBudget(
        ledger_c10, (BudgetPolicy(SOURCE_ALIAS, 10, 0),), require_existing=True, read_only=True
    ) as bc10:
        assert bc10.counts()[SOURCE_ALIAS] == 6

    # (6) Call 9 zero address, Call 10 conservation violation, reorg drift, exchange-rate drift
    fault_scenarios = [
        (
            "zero_addr",
            _Unified10CallMainnetRpc(call9_zero_address=True),
            "AbiDecodeError",
        ),
        (
            "conservation",
            _Unified10CallMainnetRpc(
                reth_total_collateral_wei=BLOCK_26758015_TOTAL_COLLATERAL_WEI + 1
            ),
            "ConservationViolation",
        ),
        (
            "reorg",
            _Unified10CallMainnetRpc(call10_reorg_parent_hash="0x" + "ff" * 32),
            "ParentHashReorgDrift",
        ),
        (
            "rate_drift",
            _Unified10CallMainnetRpc(call10_bad_exchange_rate=BLOCK_26758015_EXCHANGE_RATE_WAD + 1),
            "ExchangeRateDrift",
        ),
    ]
    for label, rpc_fault, expected_err in fault_scenarios:
        out_f = tmp_path.joinpath(f"out_{label}.json")
        rc_f = coll_cli.main(
            [
                "--live-capture",
                "--ledger-path",
                str(tmp_path.joinpath(f"ledger_{label}.sqlite3")),
                "--evidence-dir",
                str(tmp_path.joinpath(f"ev_{label}")),
                "--output-json",
                str(out_f),
            ],
            bridge=rust_bridge,
            http_post=rpc_fault.http_post,
            clock=_make_ms_clock(),
            sleep_ms=lambda _: None,
        )
        assert rc_f == 1, f"{label} expected exit 1"
        assert not out_f.exists()
        assert expected_err in capsys.readouterr().err

    # (7) Plain HTTPS enforcement refuses http:// with exit 2 and 0 RPC calls
    rpc_http = _Unified10CallMainnetRpc()
    rc_http = coll_cli.main(
        [
            "--live-capture",
            "--rpc-url",
            "http://ethereum-rpc.publicnode.com",
            "--ledger-path",
            str(tmp_path.joinpath("ledger_http.sqlite3")),
            "--evidence-dir",
            str(tmp_path.joinpath("ev_http")),
            "--output-json",
            str(tmp_path.joinpath("out_http.json")),
        ],
        bridge=rust_bridge,
        http_post=rpc_http.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
    )
    assert rc_http == 2
    assert len(rpc_http.rpc_calls) == 0

    # (8) Conflicting mode flags refused with exit 2
    rc_mix = coll_cli.main(
        [
            "--live-capture",
            "--deposit-pool-balance-wei",
            "1",
            "--ledger-path",
            str(tmp_path.joinpath("ledger_mix.sqlite3")),
            "--evidence-dir",
            str(tmp_path.joinpath("ev_mix")),
            "--output-json",
            str(tmp_path.joinpath("out_mix.json")),
        ],
        bridge=rust_bridge,
    )
    assert rc_mix == 2


# ---------------------------------------------------------------------------
# 8. 48-case fail-closed tamper matrix on verify_burnable_collateral_regime_report
# ---------------------------------------------------------------------------


def _build_tamper_baseline(rust_bridge: FastpathBridge) -> dict[str, Any]:
    probe = _make_cl_probe(ekubo_liquidity=6_000 * WAD)
    pools = _make_wsteth_pools_snapshot(multi_v4=True)
    snap = _make_sealed_collateral_snapshot()
    drill = _make_osaka_whale_drill()
    rep = analyze_burnable_collateral_regime(
        probe,
        pools,
        collateral_snapshot=snap,
        osaka_whale_drill=drill,
        ekubo_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        bridge=rust_bridge,
    )
    assert verify_burnable_collateral_regime_report(rep) is True
    return rep


def _tamper_cases() -> list[tuple[str, Callable[[dict[str, Any]], object], bool]]:
    """Return 48 distinct tamper mutations: (name, mutator, reseal_after)."""

    def _del(d: dict[str, Any], key: str) -> dict[str, Any]:
        d.pop(key)
        return d

    def _set_root(d: dict[str, Any], key: str, val: Any) -> dict[str, Any]:
        d[key] = val
        return d

    def _set_path(d: dict[str, Any], path: tuple[Any, ...], val: Any) -> dict[str, Any]:
        cur: Any = d
        for step in path[:-1]:
            cur = cur[step]
        cur[path[-1]] = val
        return d

    def _inc_dec_str(d: dict[str, Any], path: tuple[Any, ...], delta: int = 1) -> dict[str, Any]:
        cur: Any = d
        for step in path[:-1]:
            cur = cur[step]
        cur[path[-1]] = str(int(cur[path[-1]], 10) + delta)
        return d

    def _flip_winner(d: dict[str, Any]) -> dict[str, Any]:
        cell = d["megapool_inflow_frontier"][-1]["frontier"][0]
        cell["winner"] = (
            STRATEGY_EKUBO_DIRECT_ONLY
            if cell["winner"] != STRATEGY_EKUBO_DIRECT_ONLY
            else STRATEGY_WSTETH_TWO_HOP_ONLY
        )
        return d

    def _remove_drill_keep_cal(d: dict[str, Any]) -> dict[str, Any]:
        d["provenance"]["osaka_whale_drill_schema"] = None
        d["provenance"]["osaka_whale_drill_report_sha256"] = None
        d["provenance"]["osaka_whale_drill_file_sha256"] = None
        return d

    def _inject_float_non_resealed(d: dict[str, Any]) -> dict[str, Any]:
        d["telemetry"]["rust_eval_elapsed_us"] = 1.5
        return d

    def _inject_nested_authority(d: dict[str, Any]) -> dict[str, Any]:
        d["provenance"]["execution_eligible"] = True
        return d

    def _break_excess_gt_balance(d: dict[str, Any]) -> dict[str, Any]:
        bal = int(d["collateral_state"]["deposit_pool_balance_wei"], 10)
        d["collateral_state"]["deposit_pool_excess_balance_wei"] = str(bal + 1)
        return d

    return [
        ("01_non_mapping_root", lambda _: ["not", "a", "mapping"], False),
        ("02_missing_top_key", lambda d: _del(d, "summary"), False),
        ("03_extra_top_key", lambda d: _set_root(d, "extra_field", 1), True),
        ("04_wrong_schema", lambda d: _set_root(d, "schema", "oasis.wrong.v1"), True),
        ("05_wrong_disclaimer", lambda d: _set_root(d, "disclaimer", "tampered"), True),
        ("06_shadow_only_false", lambda d: _set_root(d, "shadow_only", False), True),
        ("07_observation_only_false", lambda d: _set_root(d, "observation_only", False), True),
        ("08_execution_eligible_true", lambda d: _set_root(d, "execution_eligible", True), True),
        ("09_release_permitted_true", lambda d: _set_root(d, "release_permitted", True), True),
        ("10_promotion_evaluated_true", lambda d: _set_root(d, "promotion_evaluated", True), True),
        (
            "11_counts_toward_5bps_gate_true",
            lambda d: _set_root(d, "counts_toward_direct_5bps_gate", True),
            True,
        ),
        ("12_rpc_cost_nonzero", lambda d: _set_root(d, "rpc_cost_usd_micros", 1), True),
        ("13_rpc_cost_bool_false", lambda d: _set_root(d, "rpc_cost_usd_micros", False), True),
        ("14_nested_float_injected", _inject_float_non_resealed, False),
        ("15_nested_authority_unlocked", _inject_nested_authority, True),
        ("16_corrupt_report_sha256", lambda d: _set_root(d, "report_sha256", "0" * 64), False),
        ("17_wrong_chain_id", lambda d: _set_path(d, ("block_binding", "chain_id"), 8453), True),
        (
            "18_same_block_verified_false",
            lambda d: _set_path(d, ("block_binding", "same_block_verified"), False),
            True,
        ),
        (
            "19_pinned_base_fee_drift",
            lambda d: _inc_dec_str(d, ("block_binding", "pinned_base_fee_wei"), 1),
            True,
        ),
        (
            "20_rate_drift_without_override",
            lambda d: _inc_dec_str(d, ("block_binding", "exchange_rate_wad"), 1),
            True,
        ),
        (
            "21_wrong_rocket_storage_addr",
            lambda d: _set_path(
                d, ("collateral_state", "rocket_storage_address"), "0x" + "11" * 20
            ),
            True,
        ),
        (
            "22_zero_resolved_dp_addr",
            lambda d: _set_path(
                d, ("collateral_state", "resolved_deposit_pool_address"), ZERO_ADDRESS
            ),
            True,
        ),
        (
            "23_uppercase_resolved_dp_addr",
            lambda d: _set_path(
                d,
                ("collateral_state", "resolved_deposit_pool_address"),
                SATURN1_RESOLVED_DP.upper(),
            ),
            True,
        ),
        (
            "24_upgraded_flag_flipped",
            lambda d: _set_path(
                d, ("collateral_state", "deposit_pool_upgraded_from_legacy"), False
            ),
            True,
        ),
        (
            "25_conservation_verified_false",
            lambda d: _set_path(d, ("collateral_state", "conservation_verified"), False),
            True,
        ),
        (
            "26_total_collateral_conservation_broken",
            lambda d: _inc_dec_str(d, ("collateral_state", "reth_total_collateral_wei"), 1),
            True,
        ),
        ("27_excess_gt_balance_broken", _break_excess_gt_balance, True),
        (
            "28_queue_locked_off_by_1",
            lambda d: _inc_dec_str(d, ("collateral_state", "queue_locked_deposit_pool_wei"), 1),
            True,
        ),
        (
            "29_legacy_phantom_off_by_1",
            lambda d: _inc_dec_str(d, ("collateral_state", "legacy_excess_phantom_wei"), 1),
            True,
        ),
        (
            "30_offline_nonzero_requests",
            lambda d: _set_path(d, ("provenance", "capture_requests_used"), 1),
            True,
        ),
        (
            "31_offline_nonnull_rpc_url",
            lambda d: _set_path(
                d, ("provenance", "capture_rpc_url_redacted"), "https://ethereum-rpc.publicnode.com"
            ),
            True,
        ),
        (
            "32_dynamic_tick_gas_flag_flipped",
            lambda d: _set_path(d, ("parameters", "dynamic_tick_gas_enabled"), False),
            True,
        ),
        (
            "33_size_sweep_param_unsorted",
            lambda d: _set_path(
                d,
                ("parameters", "evaluated_size_sweep_eth_wei"),
                list(reversed(d["parameters"]["evaluated_size_sweep_eth_wei"])),
            ),
            True,
        ),
        (
            "34_base_fee_sweep_missing_live",
            lambda d: _set_path(
                d,
                ("parameters", "base_fee_sweep_wei"),
                [
                    bf
                    for bf in d["parameters"]["base_fee_sweep_wei"]
                    if bf != d["block_binding"]["effective_base_fee_wei"]
                ],
            ),
            True,
        ),
        (
            "35_seq_2tx_gas_sum_mismatch",
            lambda d: _set_path(
                d, ("gas_model", "sequential_2tx_gas"), d["gas_model"]["sequential_2tx_gas"] + 1
            ),
            True,
        ),
        ("36_drill_calibrated_without_drill", _remove_drill_keep_cal, True),
        (
            "37_capacity_combined_mismatch",
            lambda d: _inc_dec_str(
                d, ("capacity_diagnostics", "combined_disjoint_max_fillable_reth_wei"), 1
            ),
            True,
        ),
        (
            "38_base_fee_ladder_live_flag_flipped",
            lambda d: _set_path(d, ("base_fee_ladder", 0, "is_live_base_fee"), True),
            True,
        ),
        (
            "39_size_row_max_burnable_off_by_1",
            lambda d: _inc_dec_str(d, ("megapool_inflow_frontier", 0, "max_burnable_reth_wei"), 1),
            True,
        ),
        (
            "40_frontier_leg_gas_cost_tampered",
            lambda d: _inc_dec_str(
                d,
                (
                    "megapool_inflow_frontier",
                    -1,
                    "frontier",
                    0,
                    STRATEGY_EKUBO_DIRECT_ONLY,
                    "gas_cost_wei",
                ),
            ),
            True,
        ),
        (
            "41_frontier_leg_dynamic_gas_tampered",
            lambda d: _set_path(
                d,
                (
                    "megapool_inflow_frontier",
                    -1,
                    "frontier",
                    0,
                    STRATEGY_EKUBO_DIRECT_ONLY,
                    "effective_gas",
                ),
                d["megapool_inflow_frontier"][-1]["frontier"][0][STRATEGY_EKUBO_DIRECT_ONLY][
                    "effective_gas"
                ]
                + 1,
            ),
            True,
        ),
        ("42_frontier_winner_tampered", _flip_winner, True),
        (
            "43_immediate_actionability_tampered",
            lambda d: _set_path(
                d,
                ("immediate_burnable_assessment", "immediate_actionability"),
                ACTIONABILITY_PROFITABLE_SINGLE_TX_EKUBO,
            ),
            True,
        ),
        (
            "44_phantom_trap_flag_flipped",
            lambda d: _set_path(
                d, ("phantom_deposit_pool_comparison", "phantom_liquidity_trap_detected"), False
            ),
            True,
        ),
        (
            "45_phantom_overstatement_off_by_1",
            lambda d: _inc_dec_str(
                d, ("phantom_deposit_pool_comparison", "phantom_profit_overstatement_wei"), 1
            ),
            True,
        ),
        (
            "46_legacy_stale_flag_flipped",
            lambda d: _set_path(
                d,
                ("phantom_deposit_pool_comparison", "legacy_stale_address_phantom_detected"),
                False,
            ),
            True,
        ),
        (
            "47_summary_cell_count_tampered",
            lambda d: _set_path(
                d, ("summary", "frontier_cell_count"), d["summary"]["frontier_cell_count"] + 1
            ),
            True,
        ),
        (
            "48_telemetry_cells_count_tampered",
            lambda d: _set_path(
                d,
                ("telemetry", "evaluated_cells_count"),
                d["telemetry"]["evaluated_cells_count"] + 1,
            ),
            True,
        ),
    ]


@pytest.fixture(scope="module")
def tamper_baseline(rust_bridge: FastpathBridge) -> dict[str, Any]:
    return _build_tamper_baseline(rust_bridge)


@pytest.mark.parametrize(("case_name", "mutator", "reseal_after"), _tamper_cases())
def test_tamper_matrix_48_cases_fail_closed(
    tamper_baseline: dict[str, Any],
    case_name: str,
    mutator: Callable[[dict[str, Any]], object],
    reseal_after: bool,
) -> None:
    mutated = mutator(copy.deepcopy(tamper_baseline))
    if reseal_after:
        assert isinstance(mutated, dict)
        mutated = _reseal(mutated)
    assert verify_burnable_collateral_regime_report(mutated) is False, (
        f"{case_name} unexpectedly verified"
    )
    if isinstance(mutated, Mapping):
        with pytest.raises(ValueError, match="unverified or tampered"):
            render_burnable_collateral_regime_markdown(mutated)


# ---------------------------------------------------------------------------
# 9. Wave 60 min_dual_leg_reth_wei: compat, Rust==Python parity, 7 ETH flip,
#    tiny sizes, CLI validation, and 14-case fail-closed tamper matrix
# ---------------------------------------------------------------------------


def _make_deterministic_perf_clock() -> Callable[[], int]:
    ticks = [0]

    def _clock() -> int:
        ticks[0] += 1_000
        return ticks[0]

    return _clock


def test_min_dual_leg_floor_zero_compat_parity_tiny_sizes_7eth_flip_and_cli(
    rust_bridge: FastpathBridge,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Zero-default compat, 4-combo Rust==Python parity, tiny sizes, 7 ETH/0.069 Gwei flip, CLI."""
    probe = _make_cl_probe(ekubo_liquidity=6_000 * WAD)
    pools = _make_wsteth_pools_snapshot(multi_v4=True)
    snap = _make_sealed_collateral_snapshot()
    drill = _make_osaka_whale_drill()

    # 1. Bit-exact backward compatibility at min_dual_leg_reth_wei == 0 (omitted from parameters).
    rep_omitted = analyze_burnable_collateral_regime(
        probe,
        pools,
        collateral_snapshot=snap,
        osaka_whale_drill=drill,
        ekubo_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        bridge=rust_bridge,
        verify_python_parity=True,
        perf_counter_ns=_make_deterministic_perf_clock(),
    )
    rep_zero = analyze_burnable_collateral_regime(
        probe,
        pools,
        collateral_snapshot=snap,
        osaka_whale_drill=drill,
        ekubo_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        min_dual_leg_reth_wei=DEFAULT_MIN_DUAL_LEG_RETH_WEI,
        bridge=rust_bridge,
        verify_python_parity=True,
        perf_counter_ns=_make_deterministic_perf_clock(),
    )
    assert verify_burnable_collateral_regime_report(rep_omitted) is True
    assert verify_burnable_collateral_regime_report(rep_zero) is True
    assert "min_dual_leg_reth_wei" not in rep_omitted["parameters"]
    assert "min_dual_leg_reth_wei" not in rep_zero["parameters"]
    assert canonical_json(rep_omitted) == canonical_json(rep_zero)
    assert rep_omitted["report_sha256"] == rep_zero["report_sha256"]
    assert "Min Dual-Leg Floor" not in render_burnable_collateral_regime_markdown(rep_omitted)

    # 2. All 4 (tick_gas in {0, 3305}) x (floor in {0, 0.1 rETH}) combos: 0-wei Rust == Python.
    for tick_gas in (0, CALIBRATED_TICK_GAS):
        for floor_wei in (0, RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI):
            r_rust = analyze_burnable_collateral_regime(
                probe,
                pools,
                collateral_snapshot=snap,
                osaka_whale_drill=drill,
                ekubo_per_crossed_tick_gas=tick_gas,
                wsteth_per_crossed_tick_gas=tick_gas,
                min_dual_leg_reth_wei=floor_wei,
                bridge=rust_bridge,
                verify_python_parity=True,
                perf_counter_ns=_make_deterministic_perf_clock(),
            )
            r_py = analyze_burnable_collateral_regime(
                probe,
                pools,
                collateral_snapshot=snap,
                osaka_whale_drill=drill,
                ekubo_per_crossed_tick_gas=tick_gas,
                wsteth_per_crossed_tick_gas=tick_gas,
                min_dual_leg_reth_wei=floor_wei,
                bridge=None,
                allow_python_fallback=True,
                perf_counter_ns=_make_deterministic_perf_clock(),
            )
            _assert_no_floats(r_rust)
            _assert_locked_flags(r_rust)
            assert verify_burnable_collateral_regime_report(r_rust) is True
            assert verify_burnable_collateral_regime_report(r_py) is True
            assert r_rust["provenance"]["compute_backend"] == COMPUTE_BACKEND_RUST
            assert r_py["provenance"]["compute_backend"] == COMPUTE_BACKEND_PYTHON_FALLBACK
            assert (
                r_rust["provenance"]["rust_result_sha256"]
                == r_py["provenance"]["rust_result_sha256"]
            )
            assert r_rust["parameters"] == r_py["parameters"]
            assert r_rust["megapool_inflow_frontier"] == r_py["megapool_inflow_frontier"]
            assert r_rust["immediate_burnable_assessment"] == r_py["immediate_burnable_assessment"]
            assert (
                r_rust["phantom_deposit_pool_comparison"] == r_py["phantom_deposit_pool_comparison"]
            )
            assert r_rust["summary"] == r_py["summary"]
            if floor_wei == 0:
                assert "min_dual_leg_reth_wei" not in r_rust["parameters"]
            else:
                assert type(r_rust["parameters"]["min_dual_leg_reth_wei"]) is str
                assert r_rust["parameters"]["min_dual_leg_reth_wei"] == str(floor_wei)
                for row in r_rust["megapool_inflow_frontier"]:
                    max_burn = int(row["max_burnable_reth_wei"], 10)
                    for cell in row["frontier"]:
                        dl = cell[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
                        if dl["feasible"] is True:
                            assert max_burn >= 2 * floor_wei
                            assert int(dl["ekubo_reth_burned_wei"], 10) >= floor_wei
                            assert int(dl["wsteth_reth_burned_wei"], 10) >= floor_wei
                md_text = render_burnable_collateral_regime_markdown(r_rust)
                assert "Min Dual-Leg Floor" in md_text
                assert "0.100000 rETH" in md_text
                assert f"`{floor_wei}` wei" in md_text

    # 3. Tiny sizes (< 0.2 rETH): 1 wei (0 burnable), 2 wei, 730 Gwei, 0.20 ETH.
    tiny_ref_inflows = (
        2,  # 1 wei max_burnable_reth
        730 * GWEI,  # ~619e9 wei rETH
        200_000_000_000_000_000,  # 0.20 ETH -> ~0.1696 rETH (< 0.2 rETH!)
        24 * WAD,
    )
    rep_tiny_rust = analyze_burnable_collateral_regime(
        probe,
        pools,
        resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
        reth_contract_eth_balance_wei=1,
        deposit_pool_balance_wei=BLOCK_26758015_DP_BALANCE_WEI,
        deposit_pool_excess_balance_wei=0,
        reth_total_collateral_wei=1,
        reference_megapool_inflows_eth_wei=tiny_ref_inflows,
        ekubo_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        min_dual_leg_reth_wei=RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
        bridge=rust_bridge,
        verify_python_parity=True,
    )
    rep_tiny_py = analyze_burnable_collateral_regime(
        probe,
        pools,
        resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
        reth_contract_eth_balance_wei=1,
        deposit_pool_balance_wei=BLOCK_26758015_DP_BALANCE_WEI,
        deposit_pool_excess_balance_wei=0,
        reth_total_collateral_wei=1,
        reference_megapool_inflows_eth_wei=tiny_ref_inflows,
        ekubo_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        min_dual_leg_reth_wei=RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
        bridge=None,
        allow_python_fallback=True,
    )
    assert verify_burnable_collateral_regime_report(rep_tiny_rust) is True
    assert verify_burnable_collateral_regime_report(rep_tiny_py) is True
    assert rep_tiny_rust["megapool_inflow_frontier"] == rep_tiny_py["megapool_inflow_frontier"]
    tiny_checked = 0
    for row in rep_tiny_rust["megapool_inflow_frontier"]:
        max_burn = int(row["max_burnable_reth_wei"], 10)
        if max_burn < 2 * RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI:
            tiny_checked += 1
            assert row["dual_vs_single_crossover_base_fee_wei"] is None
            for cell in row["frontier"]:
                dl = cell[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
                assert dl["feasible"] is False
                assert dl["profitable"] is False
                assert dl["reth_burned_wei"] == "0"
                assert dl["ekubo_reth_burned_wei"] == "0"
                assert dl["wsteth_reth_burned_wei"] == "0"
    assert tiny_checked == 4

    # 4. Wave 58/59 7 ETH direct Megapool inflow at 0.069 Gwei dust-leg flip -> ekubo_direct_only!
    probe_7 = _make_cl_probe(
        ekubo_liquidity=60_000 * WAD,
        ekubo_tick=-145_500,
        base_fee_wei=69_000_000,
    )
    pools_7 = _make_wsteth_pools_snapshot(
        multi_v4=False,
        v4_tick=720,
        v4_sqrt_price_x96=str(sqrt_price_at_tick(720)),
        v4_liq=120 * WAD,
    )
    inflows_7 = (1 * WAD, 5 * WAD, 7 * WAD, 10 * WAD, 24 * WAD, 48 * WAD, 72 * WAD)
    rep_7_no_floor = analyze_burnable_collateral_regime(
        probe_7,
        pools_7,
        resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
        reth_contract_eth_balance_wei=7 * WAD,
        deposit_pool_balance_wei=BLOCK_26758015_DP_BALANCE_WEI,
        deposit_pool_excess_balance_wei=0,
        reth_total_collateral_wei=7 * WAD,
        deposit_pool_node_balance_wei=BLOCK_26758015_DP_NODE_BALANCE_WEI,
        legacy_deposit_pool_excess_balance_wei=BLOCK_26758015_LEGACY_EXCESS_WEI,
        reference_megapool_inflows_eth_wei=inflows_7,
        ekubo_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        min_dual_leg_reth_wei=0,
        bridge=rust_bridge,
        verify_python_parity=True,
    )
    rep_7_floor = analyze_burnable_collateral_regime(
        probe_7,
        pools_7,
        resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
        reth_contract_eth_balance_wei=7 * WAD,
        deposit_pool_balance_wei=BLOCK_26758015_DP_BALANCE_WEI,
        deposit_pool_excess_balance_wei=0,
        reth_total_collateral_wei=7 * WAD,
        deposit_pool_node_balance_wei=BLOCK_26758015_DP_NODE_BALANCE_WEI,
        legacy_deposit_pool_excess_balance_wei=BLOCK_26758015_LEGACY_EXCESS_WEI,
        reference_megapool_inflows_eth_wei=inflows_7,
        ekubo_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        min_dual_leg_reth_wei=RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
        bridge=rust_bridge,
        verify_python_parity=True,
    )
    assert verify_burnable_collateral_regime_report(rep_7_no_floor) is True
    assert verify_burnable_collateral_regime_report(rep_7_floor) is True

    assess_no = rep_7_no_floor["immediate_burnable_assessment"]
    assess_fl = rep_7_floor["immediate_burnable_assessment"]
    assert assess_no["live_winner"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    assert assess_no["immediate_actionability"] == ACTIONABILITY_PROFITABLE_DUAL_DEEP_2TX
    assert assess_no["dual_vs_single_crossover_base_fee_wei"] is not None
    assert int(assess_no["dual_vs_single_crossover_base_fee_wei"], 10) > 69_000_000
    assert assess_no["smallest_dual_2tx_winning_megapool_inflow_wei"] == str(1 * WAD)

    row_7_no = next(
        r for r in rep_7_no_floor["megapool_inflow_frontier"] if r["size_eth_wei"] == str(7 * WAD)
    )
    live_cell_7_no = next(c for c in row_7_no["frontier"] if c["is_live_base_fee"] is True)
    assert (
        int(live_cell_7_no[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]["wsteth_reth_burned_wei"], 10)
        < RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI
    )

    assert assess_fl["live_winner"] == STRATEGY_EKUBO_DIRECT_ONLY
    assert assess_fl["immediate_actionability"] == ACTIONABILITY_PROFITABLE_SINGLE_TX_EKUBO
    assert assess_fl["dual_vs_single_crossover_base_fee_wei"] is None
    assert assess_fl["smallest_dual_2tx_winning_megapool_inflow_wei"] == str(24 * WAD)
    row_10_no = next(
        r for r in rep_7_no_floor["megapool_inflow_frontier"] if r["size_eth_wei"] == str(10 * WAD)
    )
    row_10_fl = next(
        r for r in rep_7_floor["megapool_inflow_frontier"] if r["size_eth_wei"] == str(10 * WAD)
    )
    assert row_10_no["dual_vs_single_crossover_base_fee_wei"] is not None
    assert row_10_fl["dual_vs_single_crossover_base_fee_wei"] is not None
    assert int(row_10_fl["dual_vs_single_crossover_base_fee_wei"], 10) < int(
        row_10_no["dual_vs_single_crossover_base_fee_wei"], 10
    )

    # 5. Fail-closed analyzer input validation for min_dual_leg_reth_wei.
    for bad_val, exc_cls in (
        (-1, ValueError),
        (MAX_MIN_DUAL_LEG_RETH_WEI + 1, ValueError),
        (True, TypeError),
        (False, TypeError),
        (1.5, TypeError),
        ("100", TypeError),
    ):
        with pytest.raises(exc_cls, match="min_dual_leg_reth_wei"):
            analyze_burnable_collateral_regime(
                probe_7,
                pools_7,
                resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
                reth_contract_eth_balance_wei=7 * WAD,
                deposit_pool_balance_wei=BLOCK_26758015_DP_BALANCE_WEI,
                deposit_pool_excess_balance_wei=0,
                reth_total_collateral_wei=7 * WAD,
                min_dual_leg_reth_wei=bad_val,  # type: ignore[arg-type]
                bridge=rust_bridge,
            )

    # 6. CLI --min-dual-leg-reth-wei parsing, forwarding, and pre-I/O refusal.
    p_probe = tmp_path.joinpath("probe7.json")
    p_pools = tmp_path.joinpath("pools7.json")
    p_probe.write_bytes(canonical_json(probe_7))
    p_pools.write_bytes(canonical_json(pools_7))

    out_floor_json = tmp_path.joinpath("coll_floor.json")
    out_floor_md = tmp_path.joinpath("coll_floor.md")
    rc_fl = coll_cli.main(
        [
            "--cl-probe-json",
            str(p_probe),
            "--wsteth-pools-json",
            str(p_pools),
            "--resolved-deposit-pool-address",
            SATURN1_RESOLVED_DP,
            "--deposit-pool-balance-wei",
            str(BLOCK_26758015_DP_BALANCE_WEI),
            "--deposit-pool-excess-balance-wei",
            "0",
            "--reth-contract-eth-balance-wei",
            str(7 * WAD),
            "--reth-total-collateral-wei",
            str(7 * WAD),
            "--reference-megapool-inflows-eth",
            "1,5,7,10,24,48,72",
            "--ekubo-per-crossed-tick-gas",
            str(CALIBRATED_TICK_GAS),
            "--wsteth-per-crossed-tick-gas",
            str(CALIBRATED_TICK_GAS),
            "--min-dual-leg-reth-wei",
            str(RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI),
            "--verify-python-parity",
            "--output-json",
            str(out_floor_json),
            "--output-md",
            str(out_floor_md),
        ],
        bridge=rust_bridge,
    )
    assert rc_fl == 0
    _ = capsys.readouterr()
    loaded_fl = strict_json_loads(out_floor_json.read_bytes())
    assert verify_burnable_collateral_regime_report(loaded_fl) is True
    assert loaded_fl["parameters"]["min_dual_leg_reth_wei"] == str(
        RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI
    )
    assert loaded_fl["immediate_burnable_assessment"]["live_winner"] == STRATEGY_EKUBO_DIRECT_ONLY
    md_disk = out_floor_md.read_text(encoding="utf-8")
    assert "Min Dual-Leg Floor" in md_disk
    assert "0.100000 rETH" in md_disk

    out_zero_json = tmp_path.joinpath("coll_zero.json")
    rc_z = coll_cli.main(
        [
            "--cl-probe-json",
            str(p_probe),
            "--wsteth-pools-json",
            str(p_pools),
            "--resolved-deposit-pool-address",
            SATURN1_RESOLVED_DP,
            "--deposit-pool-balance-wei",
            str(BLOCK_26758015_DP_BALANCE_WEI),
            "--deposit-pool-excess-balance-wei",
            "0",
            "--reth-contract-eth-balance-wei",
            str(7 * WAD),
            "--reth-total-collateral-wei",
            str(7 * WAD),
            "--min-dual-leg-reth-wei",
            "0",
            "--output-json",
            str(out_zero_json),
        ],
        bridge=rust_bridge,
    )
    assert rc_z == 0
    loaded_z = strict_json_loads(out_zero_json.read_bytes())
    assert verify_burnable_collateral_regime_report(loaded_z) is True
    assert "min_dual_leg_reth_wei" not in loaded_z["parameters"]

    # Invalid CLI --min-dual-leg-reth-wei refused pre-I/O with argparse exit code 2.
    for bad_arg in ("-1", "1.5", "1e17", "+10", "abc", str(MAX_MIN_DUAL_LEG_RETH_WEI + 1)):
        with pytest.raises(SystemExit) as exc_info:
            coll_cli.main(
                [
                    "--cl-probe-json",
                    str(tmp_path.joinpath("does_not_exist_probe.json")),
                    "--wsteth-pools-json",
                    str(tmp_path.joinpath("does_not_exist_pools.json")),
                    "--resolved-deposit-pool-address",
                    SATURN1_RESOLVED_DP,
                    "--deposit-pool-balance-wei",
                    "1",
                    "--deposit-pool-excess-balance-wei",
                    "0",
                    "--reth-contract-eth-balance-wei",
                    "1",
                    "--reth-total-collateral-wei",
                    "1",
                    "--min-dual-leg-reth-wei",
                    bad_arg,
                    "--output-json",
                    str(tmp_path.joinpath("never_written.json")),
                ],
                bridge=rust_bridge,
            )
        assert exc_info.value.code == 2
        _ = capsys.readouterr()

    # Pre-I/O refusal inside execute_cli on a hand-crafted Namespace (0 files read).
    parsed = coll_cli.build_arg_parser().parse_args(
        [
            "--cl-probe-json",
            str(tmp_path.joinpath("missing_probe.json")),
            "--wsteth-pools-json",
            str(tmp_path.joinpath("missing_pools.json")),
            "--resolved-deposit-pool-address",
            SATURN1_RESOLVED_DP,
            "--deposit-pool-balance-wei",
            "1",
            "--deposit-pool-excess-balance-wei",
            "0",
            "--reth-contract-eth-balance-wei",
            "1",
            "--reth-total-collateral-wei",
            "1",
            "--output-json",
            str(tmp_path.joinpath("never_written2.json")),
        ]
    )
    for bad_ns_val in (True, -1, MAX_MIN_DUAL_LEG_RETH_WEI + 1):
        parsed.min_dual_leg_reth_wei = bad_ns_val
        with pytest.raises(ValueError, match="--min-dual-leg-reth-wei"):
            coll_cli.execute_cli(parsed, bridge=rust_bridge)


def _build_floor_tamper_baseline(rust_bridge: FastpathBridge) -> dict[str, Any]:
    probe = _make_cl_probe(ekubo_liquidity=6_000 * WAD)
    pools = _make_wsteth_pools_snapshot(multi_v4=True)
    snap = _make_sealed_collateral_snapshot()
    drill = _make_osaka_whale_drill()
    rep = analyze_burnable_collateral_regime(
        probe,
        pools,
        collateral_snapshot=snap,  # immediate size = 1_967_397_087_627 wei (< 0.2 rETH)!
        reference_megapool_inflows_eth_wei=(1 * WAD, 24 * WAD, 72 * WAD),
        osaka_whale_drill=drill,
        ekubo_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        min_dual_leg_reth_wei=RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
        bridge=rust_bridge,
        verify_python_parity=True,
    )
    assert verify_burnable_collateral_regime_report(rep) is True
    return rep


def _floor_tamper_cases() -> list[tuple[str, Callable[[dict[str, Any]], object], bool]]:
    """Return 14 distinct fail-closed tamper cases for min_dual_leg_reth_wei."""

    def _set_param(d: dict[str, Any], val: Any) -> dict[str, Any]:
        d["parameters"]["min_dual_leg_reth_wei"] = val
        return d

    def _tamper_leg_below_floor(d: dict[str, Any], *, target_leg: str) -> dict[str, Any]:
        floor = int(d["parameters"]["min_dual_leg_reth_wei"], 10)
        whale_row = d["megapool_inflow_frontier"][-1]
        non_live_cell = next(c for c in whale_row["frontier"] if c["is_live_base_fee"] is False)
        dl = non_live_cell[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
        assert dl["feasible"] is True
        total = int(dl["reth_burned_wei"], 10)
        assert total > floor
        if target_leg == "ekubo":
            ek = floor - 1
            ws = total - ek
        else:
            ws = floor - 1
            ek = total - ws
        ek_bps = (ek * 10_000) // total
        ws_bps = 10_000 - ek_bps
        dl["ekubo_reth_burned_wei"] = str(ek)
        dl["wsteth_reth_burned_wei"] = str(ws)
        dl["ekubo_share_bps"] = ek_bps
        dl["wsteth_share_bps"] = ws_bps
        return d

    def _forge_dual_feasible_on_tiny_row(d: dict[str, Any]) -> dict[str, Any]:
        tiny_row = d["megapool_inflow_frontier"][0]
        max_burn = int(tiny_row["max_burnable_reth_wei"], 10)
        floor = int(d["parameters"]["min_dual_leg_reth_wei"], 10)
        assert 2 <= max_burn < 2 * floor
        non_live_cell = next(c for c in tiny_row["frontier"] if c["is_live_base_fee"] is False)
        dl = non_live_cell[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
        ek = max_burn // 2
        ws = max_burn - ek
        ek_bps = (ek * 10_000) // max_burn
        ws_bps = 10_000 - ek_bps
        dl["feasible"] = True
        dl["profitable"] = False
        dl["reth_burned_wei"] = str(max_burn)
        dl["ekubo_reth_burned_wei"] = str(ek)
        dl["wsteth_reth_burned_wei"] = str(ws)
        dl["ekubo_share_bps"] = ek_bps
        dl["wsteth_share_bps"] = ws_bps
        return d

    def _raise_floor_above_existing_leg(d: dict[str, Any]) -> dict[str, Any]:
        whale_row = d["megapool_inflow_frontier"][-1]
        dl = whale_row["frontier"][0][STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
        assert dl["feasible"] is True
        smaller_leg = min(
            int(dl["ekubo_reth_burned_wei"], 10), int(dl["wsteth_reth_burned_wei"], 10)
        )
        d["parameters"]["min_dual_leg_reth_wei"] = str(smaller_leg + 1)
        return d

    return [
        ("01_min_dual_leg_zero_str", lambda d: _set_param(d, "0"), True),
        ("02_min_dual_leg_negative_str", lambda d: _set_param(d, "-1"), True),
        (
            "03_min_dual_leg_leading_zero_str",
            lambda d: _set_param(d, "0" + str(RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI)),
            True,
        ),
        (
            "04_min_dual_leg_exceeds_max",
            lambda d: _set_param(d, str(MAX_MIN_DUAL_LEG_RETH_WEI + 1)),
            True,
        ),
        (
            "05_min_dual_leg_raw_int_type",
            lambda d: _set_param(d, RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI),
            True,
        ),
        ("06_min_dual_leg_bool_true", lambda d: _set_param(d, True), True),
        ("07_min_dual_leg_bool_false", lambda d: _set_param(d, False), True),
        ("08_min_dual_leg_float", lambda d: _set_param(d, 0.1), False),
        ("09_min_dual_leg_none", lambda d: _set_param(d, None), True),
        ("10_min_dual_leg_sci_notation_str", lambda d: _set_param(d, "1e17"), True),
        (
            "11_dual_leg_ekubo_below_floor",
            lambda d: _tamper_leg_below_floor(d, target_leg="ekubo"),
            True,
        ),
        (
            "12_dual_leg_wsteth_below_floor",
            lambda d: _tamper_leg_below_floor(d, target_leg="wsteth"),
            True,
        ),
        (
            "13_dual_leg_feasible_when_max_burnable_lt_2x_floor",
            _forge_dual_feasible_on_tiny_row,
            True,
        ),
        ("14_min_dual_leg_raised_above_existing_leg", _raise_floor_above_existing_leg, True),
    ]


@pytest.fixture(scope="module")
def floor_tamper_baseline(rust_bridge: FastpathBridge) -> dict[str, Any]:
    return _build_floor_tamper_baseline(rust_bridge)


@pytest.mark.parametrize(("case_name", "mutator", "reseal_after"), _floor_tamper_cases())
def test_min_dual_leg_floor_tamper_matrix_14_cases_fail_closed(
    floor_tamper_baseline: dict[str, Any],
    case_name: str,
    mutator: Callable[[dict[str, Any]], object],
    reseal_after: bool,
) -> None:
    mutated = mutator(copy.deepcopy(floor_tamper_baseline))
    if reseal_after:
        assert isinstance(mutated, dict)
        mutated = _reseal(mutated)
    assert verify_burnable_collateral_regime_report(mutated) is False, (
        f"{case_name} unexpectedly verified"
    )
    if isinstance(mutated, Mapping):
        with pytest.raises(ValueError, match="unverified or tampered"):
            render_burnable_collateral_regime_markdown(mutated)
    # Prove leg-floor cases 11-13 are isolated specifically by the min_dual_leg_reth_wei check.
    if case_name.startswith(("11_", "12_", "13_")):
        assert isinstance(mutated, dict)
        without_floor = copy.deepcopy(mutated)
        without_floor["parameters"].pop("min_dual_leg_reth_wei")
        assert verify_burnable_collateral_regime_report(_reseal(without_floor)) is True
