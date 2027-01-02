"""Comprehensive unit, parity, CLI, and 35-case tamper-matrix tests for
``oasis_agent.fastpath.reth_dual_deep_shadow_monitor`` and
``scripts.run_reth_dual_deep_2tx_shadow_monitor``.
"""

import ast
import copy
import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode

from oasis_agent.fastpath import reth_wsteth_quoter as q2
from oasis_agent.fastpath.bridge import FastpathBridge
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
    EKUBO_ETH_RETH_FEE_U64,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_RETH_VENUE,
    EKUBO_SLOAD_SELECTOR,
    ekubo_to_fixed_x128,
    encode_ekubo_pool_state_word,
)
from oasis_agent.fastpath.pbs_bundle import (
    ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
    ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
    ETHEREUM_MAINNET_CHAIN_ID,
)
from oasis_agent.fastpath.reth_dual_deep_multiblock import (
    DEFAULT_COUNTERFACTUAL_1TX_GAS_ESTIMATE,
    DRILL_SCHEMA,
    STRATEGY_EKUBO_DIRECT_1TX,
    STRATEGY_WSTETH_TWO_HOP_1TX,
    verify_input_dual_deep_2tx_drill_report,
)
from oasis_agent.fastpath.reth_dual_deep_multiblock import (
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX as DRILL_STRATEGY_DUAL,
)
from oasis_agent.fastpath.reth_dual_deep_shadow import (
    CAPTURE_MODE_OFFLINE,
    build_dual_deep_2tx_shadow_bundle,
    verify_dual_deep_2tx_shadow_bundle_report,
)
from oasis_agent.fastpath.reth_dual_deep_shadow_monitor import (
    BPS_DENOM,
    DEFAULT_MAX_ANVIL_PARITY_DRIFT_BPS,
    DEFAULT_PARITY_SCOPE,
    MONITOR_CAPTURE_MODE_LIVE,
    MONITOR_CAPTURE_MODE_MIXED,
    MONITOR_CAPTURE_MODE_OFFLINE,
    PARITY_SCOPE_DUAL_2TX,
    PARITY_SCOPE_SELECTED_ROUTE,
    PARITY_STATUS_EXCEEDED,
    PARITY_STATUS_NOT_EVALUATED,
    PARITY_STATUS_VERIFIED,
    SHADOW_MONITOR_SCHEMA,
    WAD,
    StrictJsonError,
    aggregate_dual_deep_2tx_shadow_bundles,
    compute_latency_stats,
    compute_parity_drift_bps,
    compute_profit_drift_bps,
    integer_percentile,
    render_dual_deep_2tx_shadow_monitor_markdown,
    seal_dual_deep_2tx_shadow_monitor_report,
    strict_json_loads,
    verify_dual_deep_2tx_shadow_monitor_report,
    verify_osaka_drill_for_parity_scope,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    MAX_MIN_DUAL_LEG_RETH_WEI,
    MAX_PER_CROSSED_TICK_GAS,
    MIN_TX_GAS,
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
    ZERO_ADDRESS,
)
from oasis_agent.models.common import canonical_json, normalize_address, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from oasis_agent.uniswap_v4.liquidity_math import sqrt_price_at_tick
from scripts import probe_reth_cl_tick_bitmaps as cl_probe_script
from scripts import run_reth_dual_deep_2tx_shadow_monitor as monitor_cli
from scripts.probe_reth_wsteth_pools_snapshot import SOURCE_ALIAS
from scripts.run_pbs_bundle_fork_drill import (
    EKUBO_CORE_ADDRESS,
    EKUBO_ETH_WSTETH_POOL_ID,
    ROCKET_TOKEN_RETH_ADDRESS,
    UNIV4_POOL_MANAGER_ADDRESS,
    UNIV4_WSTETH_RETH_POOL_ID,
    WETH_ADDRESS,
    WSTETH_ADDRESS,
)
from scripts.run_reth_burn_live_shadow import (
    MULTICALL3,
    SEL_AGGREGATE3,
    SEL_FEE,
    SEL_GET_BLOCK_NUMBER,
    SEL_GET_EXCHANGE_RATE,
    SEL_GET_TOTAL_COLLATERAL,
    SEL_LIQUIDITY,
    SEL_SLOT0,
    SEL_TOKEN0,
    SEL_TOKEN1,
    SEL_V4_GET_LIQUIDITY,
    SEL_V4_GET_SLOT0,
)
from scripts.run_reth_dual_deep_2tx_osaka_drill import (
    compute_drill_summary,
    compute_surge_multi_base_fee_comparison,
    verify_dual_deep_2tx_osaka_drill_report,
)
from scripts.run_reth_whale_exit_osaka_drill import DEFAULT_BASE_FEES_WEI

REPO_ROOT = Path(__file__).resolve().parents[2]
LIB_PATH = REPO_ROOT / "src" / "oasis_agent" / "fastpath" / "reth_dual_deep_shadow_monitor.py"
CLI_PATH = REPO_ROOT / "scripts" / "run_reth_dual_deep_2tx_shadow_monitor.py"

BASE_BLOCK = 26_749_800
BASE_TIMESTAMP = 1_798_700_000
RATE_REGIME_1 = 1_178_845_000_000_000_000
RATE_REGIME_2 = 1_178_916_000_000_000_000
SURGE_72_WEI = 72 * WAD
EXEC_ADDR = "0x1111111111111111111111111111111111111111"


# ---------------------------------------------------------------------------
# Self-contained genuine fixture builders
# ---------------------------------------------------------------------------


def _h32(label: str) -> str:
    return "0x" + sha256_hex(label.encode("utf-8"))


def _reseal(doc: Mapping[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in doc.items() if k != "report_sha256"}
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


def _assert_no_floats(obj: object) -> None:
    assert type(obj) is not float
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            _assert_no_floats(k)
            _assert_no_floats(v)
    elif isinstance(obj, list | tuple):
        for item in obj:
            _assert_no_floats(item)


def _assert_locked_flags(doc: Mapping[str, Any]) -> None:
    assert doc["shadow_only"] is True
    assert doc["unsigned_only"] is True
    assert doc["raw_signed_tx_present"] is False
    assert doc["broadcast_attempted"] is False
    assert doc["execution_eligible"] is False
    assert doc["release_permitted"] is False
    assert doc["promotion_evaluated"] is False
    assert doc["counts_toward_direct_5bps_gate"] is False
    assert type(doc["rpc_cost_usd_micros"]) is int
    assert doc["rpc_cost_usd_micros"] == 0


def _encode_ekubo_raw_mid(tick: int) -> int:
    lo = ekubo_tick_to_fixed_sqrt_ratio_x128(tick)
    hi = ekubo_tick_to_fixed_sqrt_ratio_x128(tick + 1)
    mid = (lo + hi) // 2
    bits = 1
    shift = 2 + 32 * bits
    return (bits << 94) | (mid >> shift)


def _make_perf_clock(start_ns: int = 10_000_000, step_ns: int = 200_000) -> Callable[[], int]:
    cur = start_ns

    def _tick() -> int:
        nonlocal cur
        val = cur
        cur += step_ns
        return val

    return _tick


def _make_ms_clock(start_ms: int = 1_700_000_000_000, step_ms: int = 250) -> Callable[[], int]:
    cur = start_ms

    def _tick() -> int:
        nonlocal cur
        val = cur
        cur += step_ms
        return val

    return _tick


def _make_cl_probe(
    *,
    block_number: int,
    block_hash: str,
    timestamp: int = BASE_TIMESTAMP,
    base_fee_wei: int = 100_000_000,
    exchange_rate_wad: int = RATE_REGIME_1,
    ekubo_liquidity: int = 24_000 * WAD,
    ekubo_tick: int = -145_500,
) -> dict[str, Any]:
    raw_sqrt = _encode_ekubo_raw_mid(ekubo_tick)
    fixed_sqrt = ekubo_to_fixed_x128(raw_sqrt)
    active_lower = (ekubo_tick // 1_000) * 1_000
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
    doc: dict[str, Any] = {
        "schema": PROBE_SCHEMA,
        "chain_id": 1,
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "fault": None,
        "block": {
            "block_number": block_number,
            "block_hash": block_hash,
            "timestamp": timestamp,
            "base_fee_wei": str(base_fee_wei),
        },
        "exchange_rate_wad": str(exchange_rate_wad),
        "pools": [
            {
                "address": EKUBO_CORE,
                "effective_cost_wad": "1157200000000000000",
                "fee_u64": str(EKUBO_ETH_RETH_FEE_U64),
                "fixed_sqrt_ratio_x128": str(fixed_sqrt),
                "liquidity": str(ekubo_liquidity),
                "orientation": "eth_reth",
                "pool_id": EKUBO_ETH_RETH_POOL_ID,
                "spot_rate_wad": "1156600000000000000",
                "sqrt_ratio_raw": str(raw_sqrt),
                "status": "ok",
                "tick": ekubo_tick,
                "tick_spacing": 1_000,
                "usable": True,
                "venue": EKUBO_ETH_RETH_VENUE,
            }
        ],
        "tick_deltas_by_venue": {EKUBO_ETH_RETH_VENUE: ekubo_tick_deltas},
    }
    doc["report_sha256"] = compute_probe_report_sha256(doc)
    return doc


def _make_wsteth_pools(
    *,
    block_number: int,
    block_hash: str,
    ekubo_tick: int = -216_750,
    ekubo_liq: int = 80_000 * WAD,
    v4_liq: int = 120_000 * WAD,
    v4_tick: int = 654,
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

    v4_sqrt = (sqrt_price_at_tick(v4_tick) + sqrt_price_at_tick(v4_tick + 1)) // 2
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
        "sqrt_price_x96": str(v4_sqrt),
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
    return seal_wsteth_pools_snapshot(
        ekubo_eth_wsteth_pool=ek_state,
        univ4_wsteth_reth_pool=v4_primary,
        ekubo_eth_wsteth_ticks=ek_ticks,
        univ4_wsteth_reth_ticks=v4_primary_ticks,
        block_number=block_number,
        block_hash=block_hash,
    )


def _make_osaka_whale_drill(
    *,
    ekubo_0d_gas: int = 210_328,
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
        "disclaimer": "Synthetic Osaka Anvil gas calibration fixture.",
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
            "fork_block_number": BASE_BLOCK,
            "fork_block_hash": _h32(f"blk:{BASE_BLOCK}"),
            "exchange_rate_wad": str(RATE_REGIME_1),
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


def _make_shadow_bundle(
    *,
    block_number: int,
    block_hash: str | None = None,
    base_fee_wei: int = 100_000_000,
    exchange_rate_wad: int = RATE_REGIME_1,
    surge_deposit_eth_wei: int = SURGE_72_WEI,
    ekubo_liquidity: int = 24_000 * WAD,
    ekubo_tick: int = -145_500,
    v4_liq: int = 120_000 * WAD,
    verify_python_parity: bool = False,
    capture_mode: str = CAPTURE_MODE_OFFLINE,
    capture_requests_used: int = 0,
    perf_step_ns: int = 200_000,
    single_tx_best_net_profit_wei: int | None = None,
    ekubo_per_crossed_tick_gas: int = 0,
    wsteth_per_crossed_tick_gas: int = 0,
    min_dual_leg_reth_wei: int = DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    bridge: FastpathBridge | None = None,
) -> dict[str, Any]:
    bhash = _h32(f"blk:{block_number}") if block_hash is None else block_hash
    probe = _make_cl_probe(
        block_number=block_number,
        block_hash=bhash,
        timestamp=BASE_TIMESTAMP + (block_number - BASE_BLOCK) * 12,
        base_fee_wei=base_fee_wei,
        exchange_rate_wad=exchange_rate_wad,
        ekubo_liquidity=ekubo_liquidity,
        ekubo_tick=ekubo_tick,
    )
    pools = _make_wsteth_pools(
        block_number=block_number,
        block_hash=bhash,
        v4_liq=v4_liq,
    )
    whale_drill = _make_osaka_whale_drill()
    bundle = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposit_eth_wei=surge_deposit_eth_wei,
        osaka_whale_drill=whale_drill,
        bridge=bridge,
        allow_python_fallback=bridge is None,
        ekubo_per_crossed_tick_gas=ekubo_per_crossed_tick_gas,
        wsteth_per_crossed_tick_gas=wsteth_per_crossed_tick_gas,
        min_dual_leg_reth_wei=min_dual_leg_reth_wei,
        verify_python_parity=verify_python_parity,
        capture_mode=capture_mode,
        capture_requests_used=capture_requests_used,
        single_tx_best_net_profit_wei=single_tx_best_net_profit_wei,
        perf_counter_ns=_make_perf_clock(step_ns=perf_step_ns),
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(bundle) is True
    return bundle


def _make_osaka_2tx_drill(
    *,
    fork_block_number: int,
    fork_block_hash: str,
    exchange_rate_wad: int = RATE_REGIME_1,
    surges_wei: Sequence[int] = (24 * WAD, 48 * WAD, SURGE_72_WEI),
    dual_gross_by_surge: Sequence[int] | None = None,
    tx1_gas: int = 210_328,
    tx2_gas: int = 331_800,
    ek_share_pct: int = 40,
) -> dict[str, Any]:
    bal_before = 200_000_000_000_000_000
    bfs_list = list(DEFAULT_BASE_FEES_WEI)
    surges_list = list(surges_wei)
    exec_bf = 200_000_000
    cf_gas = DEFAULT_COUNTERFACTUAL_1TX_GAS_ESTIMATE

    if dual_gross_by_surge is None:
        dual_gross_by_surge = [485 * 10**15 + idx * 425 * 10**15 for idx in range(len(surges_list))]

    per_surge_results: list[dict[str, Any]] = []
    for idx, (dep_wei, du_gross) in enumerate(
        zip(surges_list, dual_gross_by_surge, strict=True), 1
    ):
        bal_after = bal_before + dep_wei
        max_burn = (bal_after * WAD) // exchange_rate_wad
        q_single = (max_burn * 9) // 10
        eth_red = (q_single * exchange_rate_wad) // WAD
        ek_gross = max(1, (du_gross * 90) // 100)
        ws_gross = max(1, (du_gross * 92) // 100)

        ek_fee = tx1_gas * exec_bf
        ek_rec: dict[str, Any] = {
            "strategy": STRATEGY_EKUBO_DIRECT_1TX,
            "tx_count": 1,
            "path": "executeAtomicBurnEkuboPacked",
            "executed_on_fork": True,
            "execution_skipped_reason": None,
            "passed": True,
            "executor_address": EXEC_ADDR,
            "tx_hash": _h32(f"drill:{fork_block_number}:s{idx}:ek"),
            "block_number": fork_block_number + idx * 10,
            "nonce": idx * 10,
            "status": 1,
            "gas_used": tx1_gas,
            "calldata_bytes": ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
            "access_list_entries": 1,
            "access_list_storage_keys": 1,
            "effective_gas_price_wei": str(exec_bf),
            "block_base_fee_wei": str(exec_bf),
            "tx_gas_fee_wei": str(ek_fee),
            "expected_reth_burn_wei": str(q_single),
            "total_reth_burned_wei": str(q_single),
            "total_eth_owed_wei": str(eth_red - ek_gross),
            "total_eth_redeemed_wei": str(eth_red),
            "total_gross_profit_wei": str(ek_gross),
            "total_bribe_paid_wei": "0",
            "net_profit_at_execution_wei": str(ek_gross - ek_fee),
            "ekubo_pool_id": EKUBO_ETH_RETH_POOL_ID,
            "univ4_pool_id": None,
            "tokens_burned_event_count": 1,
            "single_burn_verified": True,
            "zero_inventory_start": True,
            "zero_wei_residuals": True,
            "executor_reth_after_wei": "0",
            "executor_weth_after_wei": "0",
            "executor_wsteth_after_wei": "0",
            "residuals_wei": {
                "executor_eth": "0",
                "executor_reth": "0",
                "executor_weth": "0",
                "executor_wsteth": "0",
                "coinbase": "0",
                "operator": "0",
                "log_eth": "0",
                "log_reth": "0",
            },
        }

        ws_fee = tx2_gas * exec_bf
        ws_rec: dict[str, Any] = {
            "strategy": STRATEGY_WSTETH_TWO_HOP_1TX,
            "tx_count": 1,
            "path": "executeAtomicBurnWstethTwoHopPacked",
            "executed_on_fork": True,
            "execution_skipped_reason": None,
            "passed": True,
            "executor_address": EXEC_ADDR,
            "tx_hash": _h32(f"drill:{fork_block_number}:s{idx}:ws"),
            "block_number": fork_block_number + idx * 10 + 1,
            "nonce": idx * 10 + 1,
            "status": 1,
            "gas_used": tx2_gas,
            "calldata_bytes": ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
            "access_list_entries": 1,
            "access_list_storage_keys": 1,
            "effective_gas_price_wei": str(exec_bf),
            "block_base_fee_wei": str(exec_bf),
            "tx_gas_fee_wei": str(ws_fee),
            "expected_reth_burn_wei": str(q_single),
            "total_reth_burned_wei": str(q_single),
            "total_eth_owed_wei": str(eth_red - ws_gross),
            "total_eth_redeemed_wei": str(eth_red),
            "total_gross_profit_wei": str(ws_gross),
            "total_bribe_paid_wei": "0",
            "net_profit_at_execution_wei": str(ws_gross - ws_fee),
            "ekubo_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
            "univ4_pool_id": UNIV4_WSTETH_RETH_POOL_ID,
            "tokens_burned_event_count": 1,
            "single_burn_verified": True,
            "zero_inventory_start": True,
            "zero_wei_residuals": True,
            "executor_reth_after_wei": "0",
            "executor_weth_after_wei": "0",
            "executor_wsteth_after_wei": "0",
            "residuals_wei": {
                "executor_eth": "0",
                "executor_reth": "0",
                "executor_weth": "0",
                "executor_wsteth": "0",
                "coinbase": "0",
                "operator": "0",
                "log_eth": "0",
                "log_reth": "0",
            },
            "two_hop_conservation": {
                "wsteth_amount_unit": WSTETH_AMOUNT_UNIT,
                "ekubo_wsteth_out_wei": str(q_single),
                "wsteth_transfer_wei": str(q_single),
                "univ4_wsteth_in_wei": str(q_single),
                "wsteth_transfer_verified": True,
                "wsteth_conservation_verified": True,
            },
        }

        comb_gas = tx1_gas + tx2_gas
        q1 = (q_single * ek_share_pct) // 100
        q2 = q_single - q1
        ek_bps = (q1 * BPS_DENOM) // (q1 + q2)
        ws_bps = BPS_DENOM - ek_bps
        du_owed = eth_red - du_gross
        du_fee = comb_gas * exec_bf
        tx1_blk = fork_block_number + idx * 10 + 2
        du_rec: dict[str, Any] = {
            "strategy": DRILL_STRATEGY_DUAL,
            "tx_count": 2,
            "paths": ["executeAtomicBurnEkuboPacked", "executeAtomicBurnWstethTwoHopPacked"],
            "executed_on_fork": True,
            "dual_split_executed": True,
            "skip_reason": None,
            "passed": True,
            "executor_address": EXEC_ADDR,
            "same_block_verified": True,
            "consecutive_nonces_verified": True,
            "pool_disjointness_verified": True,
            "tx1_ekubo_pool_id": EKUBO_ETH_RETH_POOL_ID,
            "tx2_ekubo_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
            "tx2_univ4_pool_id": UNIV4_WSTETH_RETH_POOL_ID,
            "tx1_gas_used": tx1_gas,
            "tx2_gas_used": tx2_gas,
            "combined_gas_used": comb_gas,
            "tx1_calldata_bytes": ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
            "tx2_calldata_bytes": ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
            "combined_calldata_bytes": (
                ATOMIC_EKUBO_PACKED_CALLDATA_BYTES + ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES
            ),
            "tx1_reth_burned_wei": str(q1),
            "tx2_reth_burned_wei": str(q2),
            "total_reth_burned_wei": str(q1 + q2),
            "ekubo_share_bps": ek_bps,
            "wsteth_share_bps": ws_bps,
            "total_eth_owed_wei": str(du_owed),
            "total_eth_redeemed_wei": str(eth_red),
            "total_gross_profit_wei": str(du_gross),
            "total_bribe_paid_wei": "0",
            "total_tx_gas_fee_wei": str(du_fee),
            "net_profit_at_execution_wei": str(du_gross - du_fee),
            "tokens_burned_event_count": 2,
            "two_tokens_burned_verified": True,
            "zero_inventory_start": True,
            "zero_wei_residuals": True,
            "executor_reth_after_wei": "0",
            "executor_weth_after_wei": "0",
            "executor_wsteth_after_wei": "0",
            "residuals_wei": {
                "executor_eth": "0",
                "executor_reth": "0",
                "executor_weth": "0",
                "executor_wsteth": "0",
                "coinbase": "0",
                "operator": "0",
                "log_eth": "0",
                "log_reth": "0",
            },
            "counterfactual_1tx_gas_bound": {
                "counterfactual_only": True,
                "counterfactual_1tx_gas_estimate": cf_gas,
                "combined_2tx_gas_used": comb_gas,
                "gas_savings_vs_2tx": comb_gas - cf_gas,
            },
            "tx1": {
                "path": "executeAtomicBurnEkuboPacked",
                "tx_hash": _h32(f"drill:{fork_block_number}:s{idx}:du1"),
                "block_number": tx1_blk,
                "transaction_index": 0,
                "nonce": idx * 10 + 2,
                "status": 1,
                "gas_used": tx1_gas,
                "calldata_bytes": ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
                "access_list_entries": 1,
                "effective_gas_price_wei": str(exec_bf),
                "block_base_fee_wei": str(exec_bf),
                "tx_gas_fee_wei": str(tx1_gas * exec_bf),
                "expected_reth_burn_wei": str(q1),
                "reth_burned_wei": str(q1),
                "eth_owed_wei": str(du_owed // 2),
                "eth_redeemed_wei": str(eth_red // 2),
                "gross_profit_wei": str(du_gross // 2),
                "bribe_paid_wei": "0",
                "tokens_burned_event_count": 1,
                "single_burn_verified": True,
                "ekubo_pool_id": EKUBO_ETH_RETH_POOL_ID,
                "ekubo_swap_verified": True,
            },
            "tx2": {
                "path": "executeAtomicBurnWstethTwoHopPacked",
                "tx_hash": _h32(f"drill:{fork_block_number}:s{idx}:du2"),
                "block_number": tx1_blk,
                "transaction_index": 1,
                "nonce": idx * 10 + 3,
                "status": 1,
                "gas_used": tx2_gas,
                "calldata_bytes": ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
                "access_list_entries": 1,
                "effective_gas_price_wei": str(exec_bf),
                "block_base_fee_wei": str(exec_bf),
                "tx_gas_fee_wei": str(tx2_gas * exec_bf),
                "expected_reth_burn_wei": str(q2),
                "reth_burned_wei": str(q2),
                "eth_owed_wei": str(du_owed - du_owed // 2),
                "eth_redeemed_wei": str(eth_red - eth_red // 2),
                "gross_profit_wei": str(du_gross - du_gross // 2),
                "bribe_paid_wei": "0",
                "tokens_burned_event_count": 1,
                "single_burn_verified": True,
                "ekubo_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
                "ekubo_swap_verified": True,
                "univ4_pool_id": UNIV4_WSTETH_RETH_POOL_ID,
                "univ4_swap_verified": True,
                "two_hop_conservation": {
                    "wsteth_amount_unit": WSTETH_AMOUNT_UNIT,
                    "ekubo_wsteth_out_wei": str(q2),
                    "wsteth_transfer_wei": str(q2),
                    "univ4_wsteth_in_wei": str(q2),
                    "wsteth_transfer_verified": True,
                    "wsteth_conservation_verified": True,
                },
            },
        }
        strategies = {
            STRATEGY_EKUBO_DIRECT_1TX: ek_rec,
            STRATEGY_WSTETH_TWO_HOP_1TX: ws_rec,
            DRILL_STRATEGY_DUAL: du_rec,
        }
        multi_bf = compute_surge_multi_base_fee_comparison(
            strategies=strategies,
            base_fees_wei=bfs_list,
            bribe_share_bps=9_000,
            counterfactual_1tx_gas_estimate=cf_gas,
        )
        per_surge_results.append(
            {
                "surge_id": f"surge_{idx:02d}",
                "synthetic_surge_deposit_eth_wei": str(dep_wei),
                "reth_eth_balance_after_injection_wei": str(bal_after),
                "max_burnable_reth_wei": str(max_burn),
                "sizing_quotes": {},
                "strategies": strategies,
                "multi_base_fee_comparison": multi_bf,
                "surge_passed": True,
            }
        )

    summary = compute_drill_summary(
        per_surge_results=per_surge_results,
        base_fees_wei=bfs_list,
        counterfactual_1tx_gas_estimate=cf_gas,
    )
    doc: dict[str, Any] = {
        "schema": DRILL_SCHEMA,
        "generated_at_utc": "2026-12-31T08:00:00Z",
        "disclaimer": "Synthetic Osaka 2-tx parity fixture.",
        "real_state_only": False,
        "raw_signed_tx_redacted": True,
        "all_surges_passed": summary["all_surges_passed"],
        "all_invariants_passed": summary["all_invariants_passed"],
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
        "fork_provenance": {
            "anvil_backend": "local",
            "hardfork": "osaka",
            "fork_url_redacted": "https://ethereum-rpc.publicnode.com",
            "chain_id": ETHEREUM_MAINNET_CHAIN_ID,
            "fork_block_number": fork_block_number,
            "fork_block_hash": fork_block_hash,
            "fork_block_timestamp": BASE_TIMESTAMP,
            "fork_base_fee_wei": str(exec_bf),
            "state_block_number": fork_block_number + 1,
            "state_block_hash": _h32(f"state:{fork_block_number}"),
            "state_timestamp": BASE_TIMESTAMP + 12,
            "execution_base_fee_wei": str(exec_bf),
            "reth_address": normalize_address(ROCKET_TOKEN_RETH_ADDRESS),
            "reth_code_sha256": sha256_hex(b"reth"),
            "ekubo_core_address": normalize_address(EKUBO_CORE_ADDRESS),
            "ekubo_code_sha256": sha256_hex(b"ekubo"),
            "univ4_pool_manager_address": normalize_address(UNIV4_POOL_MANAGER_ADDRESS),
            "univ4_code_sha256": sha256_hex(b"univ4"),
            "weth_address": normalize_address(WETH_ADDRESS),
            "weth_code_sha256": sha256_hex(b"weth"),
            "wsteth_address": normalize_address(WSTETH_ADDRESS),
            "wsteth_code_sha256": sha256_hex(b"wsteth"),
            "atomic_executor_address": EXEC_ADDR,
            "ekubo_direct_pool_id": EKUBO_ETH_RETH_POOL_ID,
            "wsteth_leg1_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
            "wsteth_leg2_pool_id": UNIV4_WSTETH_RETH_POOL_ID,
            "pool_disjointness_verified": True,
            "reth_eth_balance_before_injection_wei": str(bal_before),
            "exchange_rate_wad": str(exchange_rate_wad),
            "exchange_rate_source": "getExchangeRate",
            "surge_deposits_eth_wei": [str(d) for d in surges_list],
            "base_fees_wei": [str(bf) for bf in bfs_list],
            "bribe_wei": "0",
            "bribe_share_bps": 9_000,
            "sizing_grid_steps": 20,
            "min_dual_leg_reth_wei": str(10**17),
            "counterfactual_1tx_gas_estimate": cf_gas,
            "counterfactual_only": True,
        },
        "per_surge_results": per_surge_results,
        "summary": summary,
    }
    sealed = _reseal(doc)
    assert verify_dual_deep_2tx_osaka_drill_report(sealed) is True
    assert verify_input_dual_deep_2tx_drill_report(sealed, require_all_invariants_passed=True)
    return sealed


# ---------------------------------------------------------------------------
# Multi-block mocked Mainnet Multicall3 RPC simulator
# ---------------------------------------------------------------------------


def _w(value: int, *, signed: bool = False) -> bytes:
    return value.to_bytes(32, "big", signed=signed)


def _encode_v4_slot0(sqrt_price_x96: int, tick: int, protocol_fee: int, lp_fee: int) -> bytes:
    return (
        sqrt_price_x96.to_bytes(32, "big")
        + tick.to_bytes(32, "big", signed=True)
        + protocol_fee.to_bytes(32, "big")
        + lp_fee.to_bytes(32, "big")
    )


def _encode_v4_tick_liq(liquidity_gross: int, liquidity_net: int) -> bytes:
    return liquidity_gross.to_bytes(32, "big") + liquidity_net.to_bytes(32, "big", signed=True)


def _build_bitmap_words(ticks: Sequence[int], tick_spacing: int) -> dict[int, int]:
    words: dict[int, int] = {}
    for t_val in ticks:
        word_pos, bit_pos = compute_tick_word_and_bit(t_val, tick_spacing)
        words[word_pos] = words.get(word_pos, 0) | (1 << bit_pos)
    return words


class _MultiBlockMainnetRpc:
    """Serves ``eth_blockNumber``, ``eth_getBlockByNumber``, and 8-call ``Multicall3`` per block."""

    def __init__(
        self,
        *,
        head_sequence: Sequence[int],
        rate_by_block: Mapping[int, int] | None = None,
        base_fee_by_block: Mapping[int, int] | None = None,
        fail_429_on_call: int | None = None,
    ) -> None:
        self.head_sequence = list(head_sequence)
        self.head_idx = 0
        self.rate_by_block = dict(rate_by_block or {})
        self.base_fee_by_block = dict(base_fee_by_block or {})
        self.fail_429_on_call = fail_429_on_call
        self.rpc_calls: list[dict[str, Any]] = []

        self.ek_dir_tick = -145_500
        self.ek_dir_raw = _encode_ekubo_raw_mid(self.ek_dir_tick)
        self.ek_dir_liq = 24_000 * WAD
        ek_dir_lower = (self.ek_dir_tick // 1_000) * 1_000
        l1 = (self.ek_dir_liq * 3) // 4
        l2 = self.ek_dir_liq // 2
        l3 = self.ek_dir_liq // 4
        l4 = self.ek_dir_liq // 8
        self.ek_dir_ticks: dict[int, tuple[int, int]] = {
            ek_dir_lower: (abs(self.ek_dir_liq - l1) + WAD, self.ek_dir_liq - l1),
            ek_dir_lower - 1_000: (abs(l1 - l2) + WAD, l1 - l2),
            ek_dir_lower - 2_000: (abs(l2 - l3) + WAD, l2 - l3),
            ek_dir_lower - 3_000: (abs(l3 - l4) + WAD, l3 - l4),
            ek_dir_lower - 4_000: (l4, l4),
        }

        self.v3_100 = (1_571, 85_702_342_881_059_841_580_779_280_873, 200 * WAD)
        self.v3_500 = (1_530, 85_529_003_553_096_462_658_773_784_012, 50 * WAD)
        self.v4_c1 = (-1_321, 74_167_827_843_546_299_488_755_410_891, 500 * WAD)
        self.v4_e8 = (-1_521, 73_426_683_810_339_818_845_197_973_707, 50 * WAD)

        self.ek_ws_tick = -216_750
        self.ek_ws_raw = _encode_ekubo_raw_mid(self.ek_ws_tick)
        self.ek_ws_liq = 80_000 * WAD
        ek_ws_lower = (self.ek_ws_tick // 100) * 100
        ws_l1 = (self.ek_ws_liq * 3) // 2
        ws_l2 = self.ek_ws_liq * 2
        self.ek_ws_ticks: dict[int, tuple[int, int]] = {
            ek_ws_lower: (abs(self.ek_ws_liq - ws_l1) + WAD, self.ek_ws_liq - ws_l1),
            ek_ws_lower - 100: (abs(ws_l1 - ws_l2) + WAD, ws_l1 - ws_l2),
            ek_ws_lower - 400: (ws_l2, ws_l2),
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

    def _respond_subcall(self, block_num: int, target: str, calldata: bytes) -> tuple[bool, bytes]:
        target = target.lower()
        sel, args = calldata[:4], calldata[4:]
        parent_hash = _h32(f"parent:{block_num}")
        rate = self.rate_by_block.get(block_num, RATE_REGIME_1)

        if target == MULTICALL3:
            if sel == SEL_GET_BLOCK_NUMBER:
                return True, _w(block_num)
            if sel == cl_probe_script.SEL_GET_LAST_BLOCK_HASH:
                return True, bytes.fromhex(parent_hash[2:])
            if sel == cl_probe_script.SEL_GET_CHAIN_ID:
                return True, _w(1)

        if target == RETH_TOKEN:
            if sel == SEL_GET_EXCHANGE_RATE:
                return True, _w(rate)
            if sel == SEL_GET_TOTAL_COLLATERAL:
                return True, _w(10**21)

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
        if self.fail_429_on_call is not None and len(self.rpc_calls) == self.fail_429_on_call:
            return 429, b'{"error":"rate limited"}'

        req_id = req["id"]
        method = req["method"]
        params = req["params"]

        if method == "eth_blockNumber":
            head = self.head_sequence[min(self.head_idx, len(self.head_sequence) - 1)]
            self.head_idx += 1
            return 200, json.dumps({"jsonrpc": "2.0", "id": req_id, "result": hex(head)}).encode(
                "utf-8"
            )

        if method == "eth_getBlockByNumber":
            tag = params[0]
            blk_num = (
                self.head_sequence[max(0, self.head_idx - 1)] if tag == "latest" else int(tag, 16)
            )
            bf = self.base_fee_by_block.get(blk_num, 100_000_000 + (blk_num % 100) * 1_000_000)
            payload = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "number": hex(blk_num),
                    "hash": _h32(f"blk:{blk_num}"),
                    "parentHash": _h32(f"parent:{blk_num}"),
                    "timestamp": hex(BASE_TIMESTAMP + (blk_num - BASE_BLOCK) * 12),
                    "baseFeePerGas": hex(bf),
                },
            }
            return 200, json.dumps(payload).encode("utf-8")

        if method == "eth_call":
            call_obj, blk_tag = params[0], params[1]
            blk_num = int(blk_tag, 16)
            assert call_obj["to"].lower() == MULTICALL3
            raw_data = bytes.fromhex(call_obj["data"][2:])
            assert raw_data[:4] == SEL_AGGREGATE3
            (subcalls,) = abi_decode(["(address,bool,bytes)[]"], raw_data[4:])
            results = [self._respond_subcall(blk_num, t, d) for t, _, d in subcalls]
            encoded = "0x" + abi_encode(["(bool,bytes)[]"], [results]).hex()
            return 200, json.dumps({"jsonrpc": "2.0", "id": req_id, "result": encoded}).encode(
                "utf-8"
            )

        raise AssertionError(f"unexpected RPC method: {method}")


# ---------------------------------------------------------------------------
# 1. Static AST invariants & pure-integer math helpers
# ---------------------------------------------------------------------------


def test_source_files_have_zero_floats_zero_asserts_zero_div_and_no_future_imports() -> None:
    """AST-verify zero floats, zero asserts, zero '/', zero future imports, zero .env refs."""
    for path in (LIB_PATH, CLI_PATH):
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        docstring_nodes: set[int] = set()
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
                and node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                docstring_nodes.add(id(node.body[0].value))

        for node in ast.walk(tree):
            assert not isinstance(node, ast.Assert), f"assert banned in {path}:{node.lineno}"
            if isinstance(node, ast.ImportFrom):
                assert node.module != "__future__", f"future import banned in {path}:{node.lineno}"
            if isinstance(node, ast.Constant):
                assert type(node.value) is not float, f"float literal banned in {path}"
                if isinstance(node.value, str) and id(node) not in docstring_nodes:
                    assert ".env" not in node.value, f"unexpected .env literal in {path}"
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                raise AssertionError(f"float division '/' banned in {path}:{node.lineno}")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "float", f"float() call banned in {path}"


def test_integer_percentiles_drift_math_and_strict_json_parser() -> None:
    """Verify exact nearest-rank percentiles, profit/parity drift bps, and strict JSON parser."""
    assert integer_percentile([42], 50) == 42
    assert integer_percentile([42], 95) == 42
    assert integer_percentile([20, 10], 50) == 10
    assert integer_percentile([20, 10], 95) == 20
    seq20 = list(range(1, 21))
    assert integer_percentile(seq20, 50) == 10
    assert integer_percentile(seq20, 95) == 19
    assert integer_percentile(seq20, 100) == 20

    stats = compute_latency_stats([7_000, 6_500, 6_800, 9_200, 6_900])
    assert stats == {"min": 6_500, "p50": 6_900, "p95": 9_200, "max": 9_200}

    assert compute_profit_drift_bps(0, 1_000, 1_000) == 0
    assert compute_profit_drift_bps(50, 1_000, 1_025) == 500
    assert compute_profit_drift_bps(50, 0, 100) == 5_000
    assert compute_profit_drift_bps(50, 0, 0) == 0

    # Conservative ceiling parity drift bps: 0 -> 0, 1 wei -> 1 bps, 5 bps -> 5, 5.01 bps -> 6.
    assert compute_parity_drift_bps(0, 10_000) == 0
    assert compute_parity_drift_bps(1, 10_000) == 1
    assert compute_parity_drift_bps(5, 10_000) == 5
    assert compute_parity_drift_bps(501, 1_000_000) == 6

    with pytest.raises(ValueError, match="non-empty"):
        integer_percentile([], 50)
    with pytest.raises(TypeError, match="strict int"):
        integer_percentile([True], 50)
    with pytest.raises(ValueError, match="percentile"):
        integer_percentile([1], 0)

    assert strict_json_loads(b'{"a": 1, "b": -2}') == {"a": 1, "b": -2}
    with pytest.raises(StrictJsonError, match="duplicate"):
        strict_json_loads(b'{"a": 1, "a": 2}')
    with pytest.raises(StrictJsonError, match="floating-point"):
        strict_json_loads(b'{"a": 1.5}')
    with pytest.raises(StrictJsonError, match="floating-point"):
        strict_json_loads(b'{"a": NaN}')


# ---------------------------------------------------------------------------
# 2. Multi-block offline aggregation & hot-path vs parity latency separation
# ---------------------------------------------------------------------------


def test_multiblock_offline_aggregation_drift_and_hotpath_latency_separation() -> None:
    """Verify ascending sort, drift metrics, regime count, win-rate, and latency bucketing."""
    b_high = _make_shadow_bundle(
        block_number=BASE_BLOCK + 40,
        base_fee_wei=180_000_000,
        exchange_rate_wad=RATE_REGIME_2,
        ekubo_liquidity=30_000 * WAD,
        verify_python_parity=False,
        perf_step_ns=1_000_000,  # fast hotpath
    )
    b_low = _make_shadow_bundle(
        block_number=BASE_BLOCK + 10,
        base_fee_wei=60_000_000,
        exchange_rate_wad=RATE_REGIME_1,
        ekubo_liquidity=20_000 * WAD,
        verify_python_parity=True,
        perf_step_ns=25_000_000,  # slow offline parity-checked sample!
    )
    b_mid = _make_shadow_bundle(
        block_number=BASE_BLOCK + 25,
        base_fee_wei=110_000_000,
        exchange_rate_wad=RATE_REGIME_1,
        ekubo_liquidity=24_000 * WAD,
        verify_python_parity=False,
        perf_step_ns=2_000_000,  # fast hotpath
        single_tx_best_net_profit_wei=5 * WAD,  # incumbent dominates -> dual_2tx loses this block
    )

    # Pass intentionally unsorted!
    report = aggregate_dual_deep_2tx_shadow_bundles([b_high, b_low, b_mid])
    _assert_no_floats(report)
    _assert_locked_flags(report)
    assert report["schema"] == SHADOW_MONITOR_SCHEMA
    assert verify_dual_deep_2tx_shadow_monitor_report(report) is True

    # Ascending block order & window summary
    samples = report["per_block_samples"]
    assert [s["block_number"] for s in samples] == [
        BASE_BLOCK + 10,
        BASE_BLOCK + 25,
        BASE_BLOCK + 40,
    ]
    ws = report["window_summary"]
    assert ws["sample_count"] == 3
    assert ws["min_block_number"] == BASE_BLOCK + 10
    assert ws["max_block_number"] == BASE_BLOCK + 40
    assert ws["block_span"] == 30
    assert ws["total_capture_requests_used"] == 0
    assert ws["rpc_cost_usd_micros"] == 0
    assert ws["dual_2tx_selected_count"] == 2
    assert ws["other_or_none_selected_count"] == 1
    assert ws["dual_2tx_win_rate_bps"] == 6_666
    assert report["provenance"]["monitor_capture_mode"] == MONITOR_CAPTURE_MODE_OFFLINE

    # Drift metrics
    dm = report["drift_metrics"]
    assert dm["base_fee_wei"] == {
        "min": 60_000_000,
        "median": 110_000_000,
        "max": 180_000_000,
        "drift_range_wei": 120_000_000,
    }
    assert dm["exchange_rate_wad"]["regime_count"] == 2
    assert dm["exchange_rate_wad"]["distinct_exchange_rates_wad"] == [RATE_REGIME_1, RATE_REGIME_2]
    assert dm["gain_vs_incumbent_wei"]["min"] < 0  # external incumbent dominated b_mid
    assert dm["gain_vs_incumbent_wei"]["max"] > 0
    assert dm["ekubo_share_bps"]["drift_bps"] == (
        dm["ekubo_share_bps"]["max"] - dm["ekubo_share_bps"]["min"]
    )

    # Latency telemetry cleanly separates hotpath-only (n=2) from parity-checked (n=1)!
    lt = report["latency_telemetry"]
    assert lt["all_samples"]["sample_count"] == 3
    assert lt["hotpath_only_samples"]["sample_count"] == 2
    assert lt["parity_verified_sample_count"] == 1
    assert (
        lt["hotpath_only_samples"]["total_compute_us"]["max"]
        < lt["all_samples"]["total_compute_us"]["max"]
    )

    # Safety invariants
    si = report["safety_invariants"]
    assert si["all_disjoint_pools_verified"] is True
    assert si["total_self_bid_collisions_admitted"] == 0
    assert si["all_unsigned_only"] is True
    assert si["any_raw_signed_tx_present"] is False
    assert si["any_broadcast_attempted"] is False
    assert si["all_same_block_verified"] is True
    assert si["all_safety_invariants_passed"] is True

    # Parity not evaluated when no drills passed
    assert report["osaka_anvil_parity"]["parity_status"] == PARITY_STATUS_NOT_EVALUATED

    # Markdown rendering works on verified report and refuses tampered report
    md = render_dual_deep_2tx_shadow_monitor_markdown(report)
    assert SHADOW_MONITOR_SCHEMA in md
    assert str(BASE_BLOCK + 10) in md
    tampered = copy.deepcopy(report)
    tampered["window_summary"]["sample_count"] = 99
    with pytest.raises(ValueError, match="unverified"):
        render_dual_deep_2tx_shadow_monitor_markdown(tampered)


def test_all_parity_checked_window_emits_null_hotpath_bucket_and_rejects_bad_inputs() -> None:
    """When all inputs have python_parity_verified=True, hotpath bucket is cleanly null."""
    b1 = _make_shadow_bundle(block_number=BASE_BLOCK + 1, verify_python_parity=True)
    report = aggregate_dual_deep_2tx_shadow_bundles([b1])
    assert verify_dual_deep_2tx_shadow_monitor_report(report) is True
    hp = report["latency_telemetry"]["hotpath_only_samples"]
    assert hp["sample_count"] == 0
    assert hp["total_compute_us"] is None
    assert hp["rust_plan_us"] is None

    # Duplicate block rejected
    with pytest.raises(ValueError, match="duplicate block_number"):
        aggregate_dual_deep_2tx_shadow_bundles([b1, copy.deepcopy(b1)])

    # Mismatched surge size rejected (must be apples-to-apples!)
    b_diff_surge = _make_shadow_bundle(block_number=BASE_BLOCK + 2, surge_deposit_eth_wei=48 * WAD)
    with pytest.raises(ValueError, match="mismatched surge_deposit_eth_wei"):
        aggregate_dual_deep_2tx_shadow_bundles([b1, b_diff_surge])

    # Corrupted input shadow bundle rejected fail-closed
    bad_bundle = copy.deepcopy(b1)
    bad_bundle["shadow_bundle"]["tx_count"] = 99
    with pytest.raises(ValueError, match="verify_dual_deep_2tx_shadow_bundle_report"):
        aggregate_dual_deep_2tx_shadow_bundles([bad_bundle])

    # Empty bundle list rejected
    with pytest.raises(ValueError, match="between"):
        aggregate_dual_deep_2tx_shadow_bundles([])


# ---------------------------------------------------------------------------
# 3. Sampled unmodified-bytecode Osaka Anvil EVM parity cross-check
# ---------------------------------------------------------------------------


def test_osaka_anvil_parity_exact_match_drift_breach_and_hash_mismatch_rejection() -> None:
    """Verify exact EVM parity match, drift-threshold breach, unmatched drills, and hash refusal."""
    blk1 = BASE_BLOCK + 5
    blk2 = BASE_BLOCK + 15
    bf1 = 100_000_000
    b1 = _make_shadow_bundle(block_number=blk1, base_fee_wei=bf1, exchange_rate_wad=RATE_REGIME_1)
    b2 = _make_shadow_bundle(block_number=blk2, base_fee_wei=bf1, exchange_rate_wad=RATE_REGIME_1)
    assert b1["plan"]["selected_plan"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX

    offline_net = b1["plan"]["dual_2tx_net_profit_wei"]
    comb_gas = 210_328 + 331_800
    # Construct Osaka drill whose EVM net profit at bf1 equals offline_net EXACTLY (0 wei diff)!
    exact_gross = offline_net + comb_gas * bf1
    drill_exact = _make_osaka_2tx_drill(
        fork_block_number=blk1,
        fork_block_hash=b1["block_binding"]["block_hash"],
        exchange_rate_wad=RATE_REGIME_1,
        dual_gross_by_surge=[exact_gross // 3, (exact_gross * 2) // 3, exact_gross],
    )
    drill_unmatched = _make_osaka_2tx_drill(
        fork_block_number=BASE_BLOCK + 999,
        fork_block_hash=_h32("blk:unmatched"),
    )

    rep_ok = aggregate_dual_deep_2tx_shadow_bundles(
        [b1, b2],
        osaka_drills=[drill_exact, drill_unmatched],
        max_anvil_parity_drift_bps=DEFAULT_MAX_ANVIL_PARITY_DRIFT_BPS,
    )
    assert verify_dual_deep_2tx_shadow_monitor_report(rep_ok) is True
    par = rep_ok["osaka_anvil_parity"]
    assert par["supplied_drill_count"] == 2
    assert par["matched_block_count"] == 1
    assert par["unmatched_drill_count"] == 1
    assert par["unmatched_drill_block_numbers"] == [BASE_BLOCK + 999]
    assert par["parity_status"] == PARITY_STATUS_VERIFIED
    assert par["all_matched_within_drift_threshold"] is True
    assert par["max_observed_abs_diff_wei"] == 0
    assert par["max_observed_abs_diff_bps_of_surge"] == 0
    assert par["max_observed_abs_diff_bps_of_evm_profit"] == 0
    chk = par["matched_checks"][0]
    assert chk["block_number"] == blk1
    assert chk["net_profit_diff_wei"] == 0
    assert chk["within_drift_threshold"] is True
    assert chk["exchange_rate_matched"] is True

    # Drift threshold breach: shift EVM gross by 2% of offline_net -> ~200 bps > 5 bps threshold.
    drifted_gross = exact_gross - (offline_net // 50)
    drill_drifted = _make_osaka_2tx_drill(
        fork_block_number=blk1,
        fork_block_hash=b1["block_binding"]["block_hash"],
        exchange_rate_wad=RATE_REGIME_1,
        dual_gross_by_surge=[drifted_gross // 3, (drifted_gross * 2) // 3, drifted_gross],
    )
    rep_breach = aggregate_dual_deep_2tx_shadow_bundles(
        [b1, b2], osaka_drills=[drill_drifted], max_anvil_parity_drift_bps=5
    )
    assert verify_dual_deep_2tx_shadow_monitor_report(rep_breach) is True
    par_b = rep_breach["osaka_anvil_parity"]
    assert par_b["parity_status"] == PARITY_STATUS_EXCEEDED
    assert par_b["all_matched_within_drift_threshold"] is False
    assert par_b["matched_checks"][0]["within_drift_threshold"] is False
    assert par_b["max_observed_abs_diff_bps_of_evm_profit"] > 5

    # Mismatched block_hash on matched block -> FAIL CLOSED ValueError!
    drill_wrong_hash = _make_osaka_2tx_drill(
        fork_block_number=blk1,
        fork_block_hash=_h32("wrong_hash"),
        dual_gross_by_surge=[exact_gross // 3, (exact_gross * 2) // 3, exact_gross],
    )
    with pytest.raises(ValueError, match="block_hash mismatch"):
        aggregate_dual_deep_2tx_shadow_bundles([b1], osaka_drills=[drill_wrong_hash])

    # Corrupted Osaka drill report -> FAIL CLOSED ValueError!
    bad_drill = copy.deepcopy(drill_exact)
    bad_drill["execution_eligible"] = True
    with pytest.raises(ValueError, match="failed fail-closed verification"):
        aggregate_dual_deep_2tx_shadow_bundles([b1], osaka_drills=[bad_drill])

    # Duplicate fork_block_number in osaka_drills -> FAIL CLOSED ValueError!
    with pytest.raises(ValueError, match="duplicate fork_block_number"):
        aggregate_dual_deep_2tx_shadow_bundles([b1], osaka_drills=[drill_exact, drill_exact])


# ---------------------------------------------------------------------------
# 4. Composable CLI tests (offline, live offsets, live poll, budget & faults)
# ---------------------------------------------------------------------------


def test_cli_offline_composition_and_exclusive_output_protection(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Offline mode ingests retained bundles + Osaka drill with 0 RPC and refuses overwrites."""
    b1 = _make_shadow_bundle(block_number=BASE_BLOCK + 1, base_fee_wei=100_000_000)
    b2 = _make_shadow_bundle(
        block_number=BASE_BLOCK + 20,
        base_fee_wei=150_000_000,
        exchange_rate_wad=RATE_REGIME_2,
    )
    offline_net = b1["plan"]["dual_2tx_net_profit_wei"]
    comb_gas = 210_328 + 331_800
    exact_gross = offline_net + comb_gas * 100_000_000
    drill = _make_osaka_2tx_drill(
        fork_block_number=BASE_BLOCK + 1,
        fork_block_hash=b1["block_binding"]["block_hash"],
        dual_gross_by_surge=[exact_gross // 3, (exact_gross * 2) // 3, exact_gross],
    )

    p_b1 = tmp_path / "b1.json"
    p_b2 = tmp_path / "b2.json"
    p_drill = tmp_path / "drill.json"
    p_b1.write_bytes(canonical_json(b1))
    p_b2.write_bytes(canonical_json(b2))
    p_drill.write_bytes(canonical_json(drill))

    out_json = tmp_path / "monitor.json"
    out_md = tmp_path / "monitor.md"

    rc = monitor_cli.main(
        [
            "--existing-shadow-bundle-json",
            str(p_b2),
            "--existing-shadow-bundle-json",
            str(p_b1),
            "--existing-osaka-drill-json",
            str(p_drill),
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ]
    )
    assert rc == 0
    stdout_doc = strict_json_loads(capsys.readouterr().out)
    assert isinstance(stdout_doc, Mapping)
    assert stdout_doc["schema"] == SHADOW_MONITOR_SCHEMA
    assert stdout_doc["sample_count"] == 2
    assert stdout_doc["total_capture_requests_used"] == 0
    assert stdout_doc["osaka_parity_status"] == PARITY_STATUS_VERIFIED
    assert stdout_doc["live_osaka_verified_block"] is None
    assert stdout_doc["live_osaka_drill_json"] is None
    _assert_locked_flags(stdout_doc)

    disk_report = strict_json_loads(out_json.read_bytes())
    assert verify_dual_deep_2tx_shadow_monitor_report(disk_report) is True
    assert out_md.is_file()
    assert SHADOW_MONITOR_SCHEMA in out_md.read_text(encoding="utf-8")

    # Refuses overwrite of existing --output-json (exit 2)
    rc_dup = monitor_cli.main(
        [
            "--existing-shadow-bundle-json",
            str(p_b1),
            "--output-json",
            str(out_json),
        ]
    )
    assert rc_dup == 2

    # Refuses symlink --output-json (exit 2)
    sym_out = tmp_path / "sym_out.json"
    sym_out.symlink_to(tmp_path / "nonexistent_target.json")
    rc_sym = monitor_cli.main(
        [
            "--existing-shadow-bundle-json",
            str(p_b1),
            "--output-json",
            str(sym_out),
        ]
    )
    assert rc_sym == 2


def test_cli_live_sample_offsets_composable_budget_preflight_and_429_stop(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Live --live-sample-offsets runs exact 1 + 8*K calls, respects RpcBudget, and stops on 429."""
    head = BASE_BLOCK + 50
    whale_drill_path = tmp_path / "whale_drill.json"
    whale_drill_path.write_bytes(canonical_json(_make_osaka_whale_drill()))

    existing_b = _make_shadow_bundle(block_number=BASE_BLOCK + 5, exchange_rate_wad=RATE_REGIME_1)
    existing_path = tmp_path / "existing_b.json"
    existing_path.write_bytes(canonical_json(existing_b))

    rpc = _MultiBlockMainnetRpc(
        head_sequence=[head],
        rate_by_block={head - 20: RATE_REGIME_1, head: RATE_REGIME_2},
        base_fee_by_block={head - 20: 90_000_000, head: 140_000_000},
    )
    ledger_path = tmp_path / "monitor_ledger.sqlite3"
    evidence_dir = tmp_path / "live_evidence"
    out_json = tmp_path / "live_monitor.json"
    out_md = tmp_path / "live_monitor.md"

    # 1 head query + 2 offsets * 8 calls = exact 17 calls; cap at exact 17!
    rc = monitor_cli.main(
        [
            "--existing-shadow-bundle-json",
            str(existing_path),
            "--live-sample-offsets",
            "20,0",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(ledger_path),
            "--evidence-dir",
            str(evidence_dir),
            "--max-requests",
            "17",
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ],
        http_post=rpc.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
        perf_counter_ns=_make_perf_clock(step_ns=300_000),
    )
    assert rc == 0
    assert len(rpc.rpc_calls) == 17
    assert rpc.rpc_calls[0]["method"] == "eth_blockNumber"

    # Verify original SQLite RpcBudget ledger recorded exact 17 cumulative requests.
    with RpcBudget(ledger_path, (BudgetPolicy(SOURCE_ALIAS, 17, 0),), read_only=True) as budget:
        assert budget.counts()[SOURCE_ALIAS] == 17

    disk_report = strict_json_loads(out_json.read_bytes())
    assert isinstance(disk_report, Mapping)
    assert verify_dual_deep_2tx_shadow_monitor_report(disk_report) is True
    assert disk_report["provenance"]["monitor_capture_mode"] == MONITOR_CAPTURE_MODE_MIXED
    ws = disk_report["window_summary"]
    assert ws["sample_count"] == 3
    assert ws["head_query_requests_used"] == 1
    assert ws["bundle_capture_requests_used"] == 16
    assert ws["total_capture_requests_used"] == 17
    assert disk_report["drift_metrics"]["exchange_rate_wad"]["regime_count"] == 2
    # Default verify_python_parity=False keeps all 3 samples in hotpath_only_samples!
    assert disk_report["latency_telemetry"]["hotpath_only_samples"]["sample_count"] == 3
    assert (evidence_dir / f"shadow_bundle_block_{head - 20}.json").is_file()
    assert (evidence_dir / f"shadow_bundle_block_{head}.json").is_file()

    # Budget exhaustion preflight: reusing the SAME exhausted ledger stops BEFORE any HTTP call!
    rpc_reuse = _MultiBlockMainnetRpc(head_sequence=[head + 10])
    rc_exhausted = monitor_cli.main(
        [
            "--live-sample-offsets",
            "0",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(ledger_path),
            "--evidence-dir",
            str(tmp_path / "ev_reuse"),
            "--max-requests",
            "17",
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--output-json",
            str(tmp_path / "out_reuse.json"),
        ],
        http_post=rpc_reuse.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
    )
    assert rc_exhausted == 1
    assert len(rpc_reuse.rpc_calls) == 0
    assert not (tmp_path / "out_reuse.json").exists()

    # Preflight refusal when --max-requests < worst-case 1 + 8*2 = 17 (e.g. 16): ZERO HTTP calls!
    rpc_short = _MultiBlockMainnetRpc(head_sequence=[head])
    rc_short = monitor_cli.main(
        [
            "--live-sample-offsets",
            "20,0",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(tmp_path / "short_ledger.sqlite3"),
            "--evidence-dir",
            str(tmp_path / "short_ev"),
            "--max-requests",
            "16",
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--output-json",
            str(tmp_path / "short_out.json"),
        ],
        http_post=rpc_short.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
    )
    assert rc_short == 1
    assert len(rpc_short.rpc_calls) == 0

    # HTTP 429 on Call 1 stops immediately with ZERO retries and burns 1 ledger slot.
    rpc_429 = _MultiBlockMainnetRpc(head_sequence=[head], fail_429_on_call=1)
    ledger_429 = tmp_path / "ledger_429.sqlite3"
    rc_429 = monitor_cli.main(
        [
            "--live-sample-offsets",
            "0",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(ledger_429),
            "--evidence-dir",
            str(tmp_path / "ev_429"),
            "--max-requests",
            "20",
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--output-json",
            str(tmp_path / "out_429.json"),
        ],
        http_post=rpc_429.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
    )
    assert rc_429 == 1
    assert len(rpc_429.rpc_calls) == 1
    assert "429" in capsys.readouterr().err
    with RpcBudget(ledger_429, (BudgetPolicy(SOURCE_ALIAS, 20, 0),), read_only=True) as budget:
        assert budget.counts()[SOURCE_ALIAS] == 1

    # Missing --osaka-whale-drill-json in live mode refused (exit 2) with 0 HTTP calls.
    rpc_no_drill = _MultiBlockMainnetRpc(head_sequence=[head])
    rc_no_drill = monitor_cli.main(
        [
            "--live-sample-offsets",
            "0",
            "--ledger-path",
            str(tmp_path / "nd_ledger.sqlite3"),
            "--evidence-dir",
            str(tmp_path / "nd_ev"),
            "--output-json",
            str(tmp_path / "nd_out.json"),
        ],
        http_post=rpc_no_drill.http_post,
    )
    assert rc_no_drill == 2
    assert len(rpc_no_drill.rpc_calls) == 0


def test_cli_live_poll_blocks_distinct_collection_regression_and_max_polls_stop(
    tmp_path: Path,
) -> None:
    """--live-poll-blocks collects N distinct blocks, skips duplicates, fails closed on issues."""
    whale_drill_path = tmp_path / "whale_drill.json"
    whale_drill_path.write_bytes(canonical_json(_make_osaka_whale_drill()))

    # Poll sequence returns duplicate BASE_BLOCK+100 twice, then advances to +101!
    rpc = _MultiBlockMainnetRpc(
        head_sequence=[BASE_BLOCK + 100, BASE_BLOCK + 100, BASE_BLOCK + 101],
    )
    sleeps: list[int] = []
    out_json = tmp_path / "poll_monitor.json"
    ledger_path = tmp_path / "poll_ledger.sqlite3"

    rc = monitor_cli.main(
        [
            "--live-poll-blocks",
            "2",
            "--poll-interval-s",
            "3",
            "--max-polls",
            "5",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(ledger_path),
            "--evidence-dir",
            str(tmp_path / "poll_ev"),
            "--max-requests",
            "30",
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--output-json",
            str(out_json),
        ],
        http_post=rpc.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
        sleep_s=sleeps.append,
        perf_counter_ns=_make_perf_clock(step_ns=250_000),
    )
    assert rc == 0
    assert sleeps == [3, 3]
    # 3 eth_blockNumber polls + 2 captured blocks * 8 calls = 19 total calls!
    assert len(rpc.rpc_calls) == 19
    rep = strict_json_loads(out_json.read_bytes())
    assert isinstance(rep, Mapping)
    assert verify_dual_deep_2tx_shadow_monitor_report(rep) is True
    assert rep["provenance"]["monitor_capture_mode"] == MONITOR_CAPTURE_MODE_LIVE
    assert rep["window_summary"]["head_query_requests_used"] == 3
    assert rep["window_summary"]["total_capture_requests_used"] == 19
    assert [s["block_number"] for s in rep["per_block_samples"]] == [
        BASE_BLOCK + 100,
        BASE_BLOCK + 101,
    ]

    # Head regression fails closed (exit 1)!
    rpc_regress = _MultiBlockMainnetRpc(head_sequence=[BASE_BLOCK + 200, BASE_BLOCK + 199])
    rc_reg = monitor_cli.main(
        [
            "--live-poll-blocks",
            "2",
            "--poll-interval-s",
            "0",
            "--max-polls",
            "4",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(tmp_path / "reg_ledger.sqlite3"),
            "--evidence-dir",
            str(tmp_path / "reg_ev"),
            "--max-requests",
            "30",
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--output-json",
            str(tmp_path / "reg_out.json"),
        ],
        http_post=rpc_regress.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
        sleep_s=lambda _: None,
    )
    assert rc_reg == 1
    assert not (tmp_path / "reg_out.json").exists()

    # Stuck head hits --max-polls and fails closed (exit 1)!
    rpc_stuck = _MultiBlockMainnetRpc(head_sequence=[BASE_BLOCK + 300])
    rc_stuck = monitor_cli.main(
        [
            "--live-poll-blocks",
            "2",
            "--poll-interval-s",
            "0",
            "--max-polls",
            "3",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(tmp_path / "stuck_ledger.sqlite3"),
            "--evidence-dir",
            str(tmp_path / "stuck_ev"),
            "--max-requests",
            "30",
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--output-json",
            str(tmp_path / "stuck_out.json"),
        ],
        http_post=rpc_stuck.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
        sleep_s=lambda _: None,
    )
    assert rc_stuck == 1
    assert not (tmp_path / "stuck_out.json").exists()


# ---------------------------------------------------------------------------
# 5. Comprehensive 35-case Tamper Matrix on verify_dual_deep_2tx_shadow_monitor_report
# ---------------------------------------------------------------------------


def _build_baseline_monitor_report_with_parity() -> dict[str, Any]:
    blk1 = BASE_BLOCK + 10
    blk2 = BASE_BLOCK + 20
    blk3 = BASE_BLOCK + 35
    b1 = _make_shadow_bundle(
        block_number=blk1,
        base_fee_wei=80_000_000,
        exchange_rate_wad=RATE_REGIME_1,
        verify_python_parity=False,
        perf_step_ns=1_000_000,
    )
    b2 = _make_shadow_bundle(
        block_number=blk2,
        base_fee_wei=120_000_000,
        exchange_rate_wad=RATE_REGIME_1,
        verify_python_parity=True,
        perf_step_ns=15_000_000,
    )
    b3 = _make_shadow_bundle(
        block_number=blk3,
        base_fee_wei=160_000_000,
        exchange_rate_wad=RATE_REGIME_2,
        verify_python_parity=False,
        perf_step_ns=1_500_000,
    )
    offline_net = b1["plan"]["dual_2tx_net_profit_wei"]
    comb_gas = 210_328 + 331_800
    exact_gross = offline_net + comb_gas * 80_000_000
    drill = _make_osaka_2tx_drill(
        fork_block_number=blk1,
        fork_block_hash=b1["block_binding"]["block_hash"],
        exchange_rate_wad=RATE_REGIME_1,
        dual_gross_by_surge=[exact_gross // 3, (exact_gross * 2) // 3, exact_gross],
    )
    report = aggregate_dual_deep_2tx_shadow_bundles([b1, b2, b3], osaka_drills=[drill])
    assert verify_dual_deep_2tx_shadow_monitor_report(report) is True
    return report


def _tamper_cases() -> list[tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]]:
    def _case(
        fn: Callable[[dict[str, Any]], None], *, reseal: bool = True
    ) -> Callable[[dict[str, Any]], dict[str, Any]]:
        def _apply(rep: dict[str, Any]) -> dict[str, Any]:
            mut = copy.deepcopy(rep)
            fn(mut)
            return _reseal(mut) if reseal else mut

        return _apply

    def _forged_bundle_cd(d: dict[str, Any]) -> None:
        forged_sha = "f" * 64
        d["per_block_samples"][0]["bundle_calldata_sha256"] = forged_sha
        d["provenance"]["bundle_calldatas_digest_sha256"] = sha256_hex(
            canonical_json([s["bundle_calldata_sha256"] for s in d["per_block_samples"]])
        )

    def _dup_block(d: dict[str, Any]) -> None:
        d["per_block_samples"][1]["block_number"] = d["per_block_samples"][0]["block_number"]

    def _unsorted_blocks(d: dict[str, Any]) -> None:
        d["per_block_samples"][0], d["per_block_samples"][1] = (
            d["per_block_samples"][1],
            d["per_block_samples"][0],
        )

    def _collision_admitted(d: dict[str, Any]) -> None:
        d["per_block_samples"][0]["self_bid_collisions_admitted"] = 1
        d["safety_invariants"]["total_self_bid_collisions_admitted"] = 1

    def _float_in_report(d: dict[str, Any]) -> None:
        d["window_summary"]["block_span"] = 25.0

    def _bad_tel_sum(d: dict[str, Any]) -> None:
        tel = d["per_block_samples"][0]["telemetry"]
        tel["total_compute_us"] = tel["rust_plan_us"]

    return [
        (
            "tampered_report_sha256_raw",
            _case(lambda d: d.__setitem__("report_sha256", "0" * 64), reseal=False),
        ),
        (
            "wrong_schema",
            _case(lambda d: d.__setitem__("schema", "oasis.fake-monitor.v9")),
        ),
        (
            "top_execution_eligible_true",
            _case(lambda d: d.__setitem__("execution_eligible", True)),
        ),
        (
            "top_release_permitted_true",
            _case(lambda d: d.__setitem__("release_permitted", True)),
        ),
        (
            "top_promotion_evaluated_true",
            _case(lambda d: d.__setitem__("promotion_evaluated", True)),
        ),
        (
            "top_counts_toward_direct_5bps_gate_true",
            _case(lambda d: d.__setitem__("counts_toward_direct_5bps_gate", True)),
        ),
        (
            "nested_window_summary_execution_eligible_true",
            _case(lambda d: d["window_summary"].__setitem__("execution_eligible", True)),
        ),
        (
            "top_shadow_only_false",
            _case(lambda d: d.__setitem__("shadow_only", False)),
        ),
        (
            "top_unsigned_only_false",
            _case(lambda d: d.__setitem__("unsigned_only", False)),
        ),
        (
            "top_raw_signed_tx_present_true",
            _case(lambda d: d.__setitem__("raw_signed_tx_present", True)),
        ),
        (
            "top_broadcast_attempted_true",
            _case(lambda d: d.__setitem__("broadcast_attempted", True)),
        ),
        (
            "top_rpc_cost_usd_micros_nonzero",
            _case(lambda d: d.__setitem__("rpc_cost_usd_micros", 1)),
        ),
        (
            "window_summary_rpc_cost_nonzero",
            _case(lambda d: d["window_summary"].__setitem__("rpc_cost_usd_micros", 5)),
        ),
        ("float_injected", _case(_float_in_report)),
        ("duplicate_block_number", _case(_dup_block)),
        ("unsorted_blocks", _case(_unsorted_blocks)),
        (
            "forged_win_rate_bps",
            _case(lambda d: d["window_summary"].__setitem__("dual_2tx_win_rate_bps", 9_999)),
        ),
        (
            "forged_block_span",
            _case(lambda d: d["window_summary"].__setitem__("block_span", 999)),
        ),
        (
            "forged_net_profit_median",
            _case(lambda d: d["drift_metrics"]["net_profit_wei"].__setitem__("median", 123)),
        ),
        (
            "forged_net_profit_drift_bps",
            _case(lambda d: d["drift_metrics"]["net_profit_wei"].__setitem__("drift_bps", 777)),
        ),
        (
            "forged_ekubo_share_drift_bps",
            _case(lambda d: d["drift_metrics"]["ekubo_share_bps"].__setitem__("drift_bps", 123)),
        ),
        (
            "forged_exchange_rate_regime_count",
            _case(lambda d: d["drift_metrics"]["exchange_rate_wad"].__setitem__("regime_count", 9)),
        ),
        (
            "forged_hotpath_p95_us",
            _case(
                lambda d: d["latency_telemetry"]["hotpath_only_samples"][
                    "total_compute_us"
                ].__setitem__("p95", 1)
            ),
        ),
        (
            "forged_all_samples_rust_p50_us",
            _case(
                lambda d: d["latency_telemetry"]["all_samples"]["rust_plan_us"].__setitem__(
                    "p50", 999_999
                )
            ),
        ),
        ("forged_sample_bundle_calldata_sha256", _case(_forged_bundle_cd)),
        (
            "forged_bundle_calldatas_digest_sha256",
            _case(
                lambda d: d["provenance"].__setitem__("bundle_calldatas_digest_sha256", "a" * 64)
            ),
        ),
        ("self_bid_collisions_admitted_gt_zero", _case(_collision_admitted)),
        (
            "safety_all_disjoint_pools_verified_false",
            _case(
                lambda d: d["safety_invariants"].__setitem__("all_disjoint_pools_verified", False)
            ),
        ),
        (
            "sample_unsigned_only_false",
            _case(lambda d: d["per_block_samples"][0].__setitem__("unsigned_only", False)),
        ),
        (
            "sample_raw_signed_tx_present_true",
            _case(lambda d: d["per_block_samples"][0].__setitem__("raw_signed_tx_present", True)),
        ),
        (
            "sample_broadcast_attempted_true",
            _case(lambda d: d["per_block_samples"][0].__setitem__("broadcast_attempted", True)),
        ),
        (
            "forged_parity_within_threshold",
            _case(
                lambda d: d["osaka_anvil_parity"]["matched_checks"][0].__setitem__(
                    "within_drift_threshold", False
                )
            ),
        ),
        (
            "forged_parity_abs_diff_bps_evm",
            _case(
                lambda d: d["osaka_anvil_parity"]["matched_checks"][0].__setitem__(
                    "abs_diff_bps_of_evm_profit", 99
                )
            ),
        ),
        (
            "forged_parity_block_hash",
            _case(
                lambda d: d["osaka_anvil_parity"]["matched_checks"][0].__setitem__(
                    "block_hash", _h32("forged")
                )
            ),
        ),
        ("forged_telemetry_total_lt_components", _case(_bad_tel_sum)),
        ("extra_unknown_top_level_key", _case(lambda d: d.__setitem__("extra_injected", 1))),
    ]


@pytest.mark.parametrize(("case_name", "mutator"), _tamper_cases())
def test_tamper_matrix_rejects_all_forgeries(
    case_name: str,
    mutator: Callable[[dict[str, Any]], dict[str, Any]],
) -> None:
    """All 36 tamper cases fail closed in verify_dual_deep_2tx_shadow_monitor_report."""
    baseline = _build_baseline_monitor_report_with_parity()
    forged = mutator(baseline)
    assert verify_dual_deep_2tx_shadow_monitor_report(forged) is False, (
        f"tamper case {case_name!r} unexpectedly passed verification"
    )


def test_seal_rejects_floats_existing_sha_and_unlocked_authority() -> None:
    """seal_dual_deep_2tx_shadow_monitor_report refuses floats, pre-sealed body, unlocked flags."""
    with pytest.raises(ValueError, match="floating-point"):
        seal_dual_deep_2tx_shadow_monitor_report({"x": 1.25})
    with pytest.raises(ValueError, match="report_sha256"):
        seal_dual_deep_2tx_shadow_monitor_report({"report_sha256": "0" * 64})
    with pytest.raises(ValueError, match="unlocked authority"):
        seal_dual_deep_2tx_shadow_monitor_report({"nested": {"execution_eligible": True}})


# ---------------------------------------------------------------------------
# 6. Automated live head-block Osaka Anvil parity verification (--live-osaka-verify-latest)
# ---------------------------------------------------------------------------


def _build_matching_live_drill_for_block(
    *,
    evidence_dir: Path,
    fork_block_number: int,
    surges_eth_wei: Sequence[int],
    extra_gross_delta_wei: int = 0,
    override_block_hash: str | None = None,
    override_fork_block_number: int | None = None,
    override_surges_wei: Sequence[int] | None = None,
) -> dict[str, Any]:
    """Build a verified Osaka 2-tx drill calibrated against the captured live shadow bundle."""
    bundle_path = evidence_dir / f"shadow_bundle_block_{fork_block_number}.json"
    bundle = strict_json_loads(bundle_path.read_bytes())
    assert isinstance(bundle, Mapping)
    effective_bf = int(bundle["block_binding"]["effective_base_fee_wei"])
    offline_net = int(bundle["plan"]["dual_2tx_net_profit_wei"])
    tx1_gas = 210_328
    tx2_gas = 331_800
    exact_gross = offline_net + (tx1_gas + tx2_gas) * effective_bf + extra_gross_delta_wei
    surges_to_build = list(surges_eth_wei if override_surges_wei is None else override_surges_wei)
    return _make_osaka_2tx_drill(
        fork_block_number=(
            fork_block_number if override_fork_block_number is None else override_fork_block_number
        ),
        fork_block_hash=(
            str(bundle["block_binding"]["block_hash"])
            if override_block_hash is None
            else override_block_hash
        ),
        exchange_rate_wad=int(bundle["block_binding"]["exchange_rate_wad"]),
        surges_wei=surges_to_build,
        dual_gross_by_surge=[exact_gross for _ in surges_to_build],
        tx1_gas=tx1_gas,
        tx2_gas=tx2_gas,
    )


def test_live_osaka_verify_latest_cli_validation_and_backend_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject --live-osaka-verify-latest without live mode; verify backend & runner wiring."""
    existing_b = _make_shadow_bundle(block_number=BASE_BLOCK + 5)
    existing_path = tmp_path / "existing_b.json"
    existing_path.write_bytes(canonical_json(existing_b))
    whale_drill_path = tmp_path / "whale_drill.json"
    whale_drill_path.write_bytes(canonical_json(_make_osaka_whale_drill()))

    runner_calls: list[dict[str, Any]] = []

    def _forbid_runner(**kwargs: Any) -> Mapping[str, Any]:
        runner_calls.append(kwargs)
        raise AssertionError("Osaka drill runner must not be invoked when preflight fails")

    # 1. Reject --live-osaka-verify-latest with offline-only bundle input (no live capture mode).
    rc_offline = monitor_cli.main(
        [
            "--existing-shadow-bundle-json",
            str(existing_path),
            "--live-osaka-verify-latest",
            "--output-json",
            str(tmp_path / "out_offline.json"),
        ],
        osaka_drill_runner=_forbid_runner,
    )
    assert rc_offline == 2
    assert len(runner_calls) == 0
    assert not (tmp_path / "out_offline.json").exists()

    # 2. Reject invalid --live-osaka-timeout-s (> 600), bad base fees, bad docker image, huge surge.
    rpc = _MultiBlockMainnetRpc(head_sequence=[BASE_BLOCK + 50])
    for extra_flags in (
        ["--live-osaka-timeout-s", "601"],
        ["--live-osaka-base-fees-gwei", "0,0.2"],
        ["--live-osaka-docker-image", "bad image ref"],
        ["--surge-eth", "10001"],
    ):
        rc_bad = monitor_cli.main(
            [
                "--live-sample-offsets",
                "0",
                "--live-osaka-verify-latest",
                "--osaka-whale-drill-json",
                str(whale_drill_path),
                "--ledger-path",
                str(tmp_path / "bad_ledger.sqlite3"),
                "--evidence-dir",
                str(tmp_path / "bad_ev"),
                "--output-json",
                str(tmp_path / "bad_out.json"),
                *extra_flags,
            ],
            http_post=rpc.http_post,
            osaka_drill_runner=_forbid_runner,
        )
        assert rc_bad == 2
    assert len(rpc.rpc_calls) == 0
    assert len(runner_calls) == 0

    # 3. Backend resolution across host, docker, auto, and missing binaries.
    assert (
        monitor_cli.resolve_live_osaka_anvil_backend("host", which_fn=lambda name: f"/bin/{name}")
        == "local"
    )
    assert (
        monitor_cli.resolve_live_osaka_anvil_backend("docker", which_fn=lambda name: f"/bin/{name}")
        == "docker"
    )
    assert (
        monitor_cli.resolve_live_osaka_anvil_backend("auto", which_fn=lambda name: f"/bin/{name}")
        == "local"
    )
    assert (
        monitor_cli.resolve_live_osaka_anvil_backend(
            "auto",
            which_fn=lambda name: "/usr/bin/docker" if name == "docker" else None,
        )
        == "docker"
    )
    with pytest.raises(RuntimeError, match="anvil"):
        monitor_cli.resolve_live_osaka_anvil_backend("host", which_fn=lambda _: None)
    with pytest.raises(RuntimeError, match="docker"):
        monitor_cli.resolve_live_osaka_anvil_backend("docker", which_fn=lambda _: None)
    with pytest.raises(RuntimeError, match="neither"):
        monitor_cli.resolve_live_osaka_anvil_backend("auto", which_fn=lambda _: None)
    with pytest.raises(ValueError, match="--live-osaka-anvil-mode"):
        monitor_cli.resolve_live_osaka_anvil_backend("bogus", which_fn=lambda _: "/bin/x")

    # 4. Pure-integer wei->decimal ETH formatter round-trip.
    assert monitor_cli._format_wei_as_decimal_eth(72 * WAD) == "72"
    assert monitor_cli._format_wei_as_decimal_eth(24_004_459_450_665_000_000) == "24.004459450665"
    assert monitor_cli._format_wei_as_decimal_eth(1) == "0.000000000000000001"
    with pytest.raises(ValueError, match="positive"):
        monitor_cli._format_wei_as_decimal_eth(0)

    # 5. Default runner wires exact arguments through to run_dual_deep_2tx_osaka_drill.
    captured_drill_kwargs: list[dict[str, Any]] = []

    def _fake_run_drill(**kwargs: Any) -> dict[str, Any]:
        captured_drill_kwargs.append(kwargs)
        return {"stub": True}

    monkeypatch.setattr(monitor_cli, "run_dual_deep_2tx_osaka_drill", _fake_run_drill)
    monkeypatch.setattr(
        monitor_cli.shutil,
        "which",
        lambda name: "/usr/bin/docker" if name == "docker" else None,
    )
    out_j = tmp_path / "live_osaka_drill_blk99.json"
    out_m = tmp_path / "live_osaka_drill_blk99.md"
    res = monitor_cli._default_live_osaka_drill_runner(
        fork_block_number=BASE_BLOCK + 99,
        rpc_url="https://ethereum-rpc.publicnode.com",
        surges_eth_wei=(SURGE_72_WEI,),
        anvil_mode="auto",
        docker_image="ghcr.io/foundry-rs/foundry:latest",
        base_fees_gwei="0.05,0.1,0.3,0.6,2.0",
        timeout_s=240,
        output_json=out_j,
        output_md=out_m,
    )
    assert res == {"stub": True}
    assert len(captured_drill_kwargs) == 1
    assert captured_drill_kwargs[0] == {
        "out_path": out_j,
        "markdown_out_path": out_m,
        "anvil_backend": "docker",
        "hardfork": "osaka",
        "docker_image": "ghcr.io/foundry-rs/foundry:latest",
        "fork_url": "https://ethereum-rpc.publicnode.com",
        "fork_block": BASE_BLOCK + 99,
        "surge_deposits_eth": "72",
        "base_fees_gwei": "0.05,0.1,0.3,0.6,2.0",
        "startup_timeout_s": 240,
        "min_dual_leg_reth_wei": 0,
        "sizing_grid_steps": 40,
        "bribe_share_bps": 9_000,
        "slippage_bps": 0,
        "ekubo_per_crossed_tick_gas": 0,
        "wsteth_per_crossed_tick_gas": 0,
    }


def test_cli_live_osaka_verify_latest_offsets_composition_and_two_block_parity(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Mocked live Osaka drill on highest live block composes with existing drill -> 2 matched."""
    earlier_blk = BASE_BLOCK + 5
    head = BASE_BLOCK + 50
    whale_drill_path = tmp_path / "whale_drill.json"
    whale_drill_path.write_bytes(canonical_json(_make_osaka_whale_drill()))

    existing_b = _make_shadow_bundle(
        block_number=earlier_blk,
        base_fee_wei=100_000_000,
        exchange_rate_wad=RATE_REGIME_1,
    )
    existing_offline_net = int(existing_b["plan"]["dual_2tx_net_profit_wei"])
    existing_comb_gas = 210_328 + 331_800
    existing_exact_gross = existing_offline_net + existing_comb_gas * 100_000_000
    existing_drill = _make_osaka_2tx_drill(
        fork_block_number=earlier_blk,
        fork_block_hash=existing_b["block_binding"]["block_hash"],
        exchange_rate_wad=RATE_REGIME_1,
        surges_wei=(SURGE_72_WEI,),
        dual_gross_by_surge=[existing_exact_gross],
    )

    existing_b_path = tmp_path / "existing_b.json"
    existing_drill_path = tmp_path / "existing_drill.json"
    existing_b_path.write_bytes(canonical_json(existing_b))
    existing_drill_path.write_bytes(canonical_json(existing_drill))

    rpc = _MultiBlockMainnetRpc(
        head_sequence=[head],
        rate_by_block={head - 20: RATE_REGIME_1, head: RATE_REGIME_2},
        base_fee_by_block={head - 20: 90_000_000, head: 140_000_000},
    )
    ledger_path = tmp_path / "monitor_ledger.sqlite3"
    evidence_dir = tmp_path / "live_evidence"
    out_json = tmp_path / "live_monitor_osaka.json"
    out_md = tmp_path / "live_monitor_osaka.md"

    runner_calls: list[dict[str, Any]] = []

    def _mock_osaka_runner(
        *,
        fork_block_number: int,
        rpc_url: str,
        surges_eth_wei: tuple[int, ...],
        anvil_mode: str,
        docker_image: str,
        base_fees_gwei: str,
        timeout_s: int,
        output_json: Path,
        output_md: Path,
    ) -> Mapping[str, Any]:
        runner_calls.append(
            {
                "fork_block_number": fork_block_number,
                "rpc_url": rpc_url,
                "surges_eth_wei": surges_eth_wei,
                "anvil_mode": anvil_mode,
                "docker_image": docker_image,
                "base_fees_gwei": base_fees_gwei,
                "timeout_s": timeout_s,
                "output_json": output_json,
                "output_md": output_md,
            }
        )
        drill = _build_matching_live_drill_for_block(
            evidence_dir=evidence_dir,
            fork_block_number=fork_block_number,
            surges_eth_wei=surges_eth_wei,
        )
        output_json.write_bytes(canonical_json(drill) + b"\n")
        output_md.write_text("# Live Osaka Drill\n", encoding="utf-8")
        return drill

    rc = monitor_cli.main(
        [
            "--existing-shadow-bundle-json",
            str(existing_b_path),
            "--existing-osaka-drill-json",
            str(existing_drill_path),
            "--live-sample-offsets",
            "20,0",
            "--live-osaka-verify-latest",
            "--live-osaka-anvil-mode",
            "docker",
            "--live-osaka-docker-image",
            "ghcr.io/foundry-rs/foundry:stable",
            "--live-osaka-base-fees-gwei",
            "0.05,0.1,0.3,0.6,2.0",
            "--live-osaka-timeout-s",
            "180",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(ledger_path),
            "--evidence-dir",
            str(evidence_dir),
            "--max-requests",
            "20",
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ],
        http_post=rpc.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
        perf_counter_ns=_make_perf_clock(step_ns=300_000),
        osaka_drill_runner=_mock_osaka_runner,
    )
    assert rc == 0
    assert len(runner_calls) == 1
    expected_drill_json = evidence_dir / f"live_osaka_drill_blk{head}.json"
    expected_drill_md = evidence_dir / f"live_osaka_drill_blk{head}.md"
    assert runner_calls[0] == {
        "fork_block_number": head,
        "rpc_url": monitor_cli.DEFAULT_RPC_URL,
        "surges_eth_wei": (SURGE_72_WEI,),
        "anvil_mode": "docker",
        "docker_image": "ghcr.io/foundry-rs/foundry:stable",
        "base_fees_gwei": "0.05,0.1,0.3,0.6,2.0",
        "timeout_s": 180,
        "output_json": expected_drill_json,
        "output_md": expected_drill_md,
    }
    assert expected_drill_json.is_file()
    assert expected_drill_md.is_file()

    stdout_doc = strict_json_loads(capsys.readouterr().out)
    assert isinstance(stdout_doc, Mapping)
    assert stdout_doc["schema"] == SHADOW_MONITOR_SCHEMA
    assert stdout_doc["osaka_matched_blocks"] == 2
    assert stdout_doc["osaka_parity_status"] == PARITY_STATUS_VERIFIED
    assert stdout_doc["live_osaka_verified_block"] == head
    assert stdout_doc["live_osaka_drill_json"] == str(expected_drill_json)
    _assert_locked_flags(stdout_doc)

    disk_report = strict_json_loads(out_json.read_bytes())
    assert isinstance(disk_report, Mapping)
    assert verify_dual_deep_2tx_shadow_monitor_report(disk_report) is True
    _assert_no_floats(disk_report)
    _assert_locked_flags(disk_report)
    parity = disk_report["osaka_anvil_parity"]
    assert parity["supplied_drill_count"] == 2
    assert parity["matched_block_count"] == 2
    assert parity["unmatched_drill_count"] == 0
    assert parity["all_matched_within_drift_threshold"] is True
    assert parity["parity_status"] == PARITY_STATUS_VERIFIED
    assert [c["block_number"] for c in parity["matched_checks"]] == [earlier_blk, head]
    assert disk_report["provenance"]["source_osaka_drill_count"] == 2
    assert disk_report["provenance"]["source_osaka_drill_file_sha256s"] == [
        sha256_hex(existing_drill_path.read_bytes()),
        sha256_hex(expected_drill_json.read_bytes()),
    ]
    assert out_md.is_file()

    # Also verify --live-poll-blocks selects the highest polled block and persists JSON+MD even
    # when the injectable runner returns the verified dict without writing files itself.
    poll_ev = tmp_path / "poll_ev"
    poll_out = tmp_path / "poll_out.json"
    poll_rpc = _MultiBlockMainnetRpc(head_sequence=[BASE_BLOCK + 100, BASE_BLOCK + 101])
    poll_calls: list[int] = []

    def _poll_runner(**kwargs: Any) -> Mapping[str, Any]:
        poll_calls.append(int(kwargs["fork_block_number"]))
        return _build_matching_live_drill_for_block(
            evidence_dir=poll_ev,
            fork_block_number=int(kwargs["fork_block_number"]),
            surges_eth_wei=kwargs["surges_eth_wei"],
        )

    rc_poll = monitor_cli.main(
        [
            "--live-poll-blocks",
            "2",
            "--poll-interval-s",
            "0",
            "--max-polls",
            "4",
            "--live-osaka-verify-latest",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(tmp_path / "poll_ledger.sqlite3"),
            "--evidence-dir",
            str(poll_ev),
            "--max-requests",
            "30",
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--output-json",
            str(poll_out),
        ],
        http_post=poll_rpc.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
        sleep_s=lambda _: None,
        osaka_drill_runner=_poll_runner,
    )
    assert rc_poll == 0
    assert poll_calls == [BASE_BLOCK + 101]
    assert (poll_ev / f"live_osaka_drill_blk{BASE_BLOCK + 101}.json").is_file()
    assert (poll_ev / f"live_osaka_drill_blk{BASE_BLOCK + 101}.md").is_file()
    poll_stdout = strict_json_loads(capsys.readouterr().out)
    assert isinstance(poll_stdout, Mapping)
    assert poll_stdout["live_osaka_verified_block"] == BASE_BLOCK + 101
    assert poll_stdout["osaka_matched_blocks"] == 1
    assert poll_stdout["osaka_parity_status"] == PARITY_STATUS_VERIFIED


def test_cli_live_osaka_verify_latest_preflight_duplicate_block_and_existing_output_refusal(
    tmp_path: Path,
) -> None:
    """Refuse duplicate fork_block_number and pre-existing/symlink live drill files pre-Anvil."""
    head = BASE_BLOCK + 60
    whale_drill_path = tmp_path / "whale_drill.json"
    whale_drill_path.write_bytes(canonical_json(_make_osaka_whale_drill()))

    dup_drill = _make_osaka_2tx_drill(
        fork_block_number=head,
        fork_block_hash=_h32(f"block:{head}"),
        surges_wei=(SURGE_72_WEI,),
        dual_gross_by_surge=[10**18],
    )
    dup_drill_path = tmp_path / "dup_drill.json"
    dup_drill_path.write_bytes(canonical_json(dup_drill))

    runner_calls: list[int] = []

    def _forbid_runner(**kwargs: Any) -> Mapping[str, Any]:
        runner_calls.append(int(kwargs["fork_block_number"]))
        raise AssertionError("runner must not be called when preflight refuses")

    # 1. Duplicate block in --live-sample-offsets caught right after eth_blockNumber (1 RPC only!).
    rpc_dup_off = _MultiBlockMainnetRpc(head_sequence=[head])
    rc_dup_off = monitor_cli.main(
        [
            "--existing-osaka-drill-json",
            str(dup_drill_path),
            "--live-sample-offsets",
            "10,0",
            "--live-osaka-verify-latest",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(tmp_path / "dup_off_ledger.sqlite3"),
            "--evidence-dir",
            str(tmp_path / "dup_off_ev"),
            "--max-requests",
            "20",
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--output-json",
            str(tmp_path / "dup_off_out.json"),
        ],
        http_post=rpc_dup_off.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
        osaka_drill_runner=_forbid_runner,
    )
    assert rc_dup_off == 2
    assert len(runner_calls) == 0
    assert len(rpc_dup_off.rpc_calls) == 1
    assert not (tmp_path / "dup_off_out.json").exists()

    # 2. Duplicate block in --live-poll-blocks caught before launching Anvil runner.
    rpc_dup_poll = _MultiBlockMainnetRpc(head_sequence=[head - 1, head])
    rc_dup_poll = monitor_cli.main(
        [
            "--existing-osaka-drill-json",
            str(dup_drill_path),
            "--live-poll-blocks",
            "2",
            "--poll-interval-s",
            "0",
            "--max-polls",
            "4",
            "--live-osaka-verify-latest",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(tmp_path / "dup_poll_ledger.sqlite3"),
            "--evidence-dir",
            str(tmp_path / "dup_poll_ev"),
            "--max-requests",
            "30",
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--output-json",
            str(tmp_path / "dup_poll_out.json"),
        ],
        http_post=rpc_dup_poll.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
        sleep_s=lambda _: None,
        osaka_drill_runner=_forbid_runner,
    )
    assert rc_dup_poll == 2
    assert len(runner_calls) == 0
    assert not (tmp_path / "dup_poll_out.json").exists()

    # 3. Pre-existing JSON, pre-existing MD, and symlink JSON inside --evidence-dir all refused!
    for idx, kind in enumerate(("existing_json", "existing_md", "symlink_json")):
        ev_dir = tmp_path / f"preexist_ev_{idx}"
        ev_dir.mkdir(parents=True, exist_ok=True)
        if kind == "existing_json":
            (ev_dir / f"live_osaka_drill_blk{head}.json").write_text("{}", encoding="utf-8")
        elif kind == "existing_md":
            (ev_dir / f"live_osaka_drill_blk{head}.md").write_text("old", encoding="utf-8")
        else:
            (ev_dir / f"live_osaka_drill_blk{head}.json").symlink_to(tmp_path / "target.json")

        rpc_pre = _MultiBlockMainnetRpc(head_sequence=[head])
        rc_pre = monitor_cli.main(
            [
                "--live-sample-offsets",
                "0",
                "--live-osaka-verify-latest",
                "--osaka-whale-drill-json",
                str(whale_drill_path),
                "--ledger-path",
                str(tmp_path / f"pre_ledger_{idx}.sqlite3"),
                "--evidence-dir",
                str(ev_dir),
                "--max-requests",
                "20",
                "--min-interval-ms",
                "0",
                "--allow-python-fallback",
                "--output-json",
                str(tmp_path / f"pre_out_{idx}.json"),
            ],
            http_post=rpc_pre.http_post,
            clock=_make_ms_clock(),
            sleep_ms=lambda _: None,
            osaka_drill_runner=_forbid_runner,
        )
        assert rc_pre == 2, f"expected refusal for {kind}"
        assert len(runner_calls) == 0
        assert len(rpc_pre.rpc_calls) == 1
        assert not (tmp_path / f"pre_out_{idx}.json").exists()


def test_cli_live_osaka_verify_latest_fail_closed_corrupt_hash_mismatch_and_drift_exceeded(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fail closed on corrupt drill invariants, hash/block mismatch, and drift_exceeded."""
    head = BASE_BLOCK + 80
    whale_drill_path = tmp_path / "whale_drill.json"
    whale_drill_path.write_bytes(canonical_json(_make_osaka_whale_drill()))

    # 1. Corrupt invariants (all_invariants_passed=False) -> refused (exit 2), no output JSON.
    ev_corrupt = tmp_path / "ev_corrupt"
    out_corrupt = tmp_path / "out_corrupt.json"

    def _corrupt_invariants_runner(**kwargs: Any) -> Mapping[str, Any]:
        drill = _build_matching_live_drill_for_block(
            evidence_dir=ev_corrupt,
            fork_block_number=int(kwargs["fork_block_number"]),
            surges_eth_wei=kwargs["surges_eth_wei"],
        )
        bad = copy.deepcopy(drill)
        bad["all_invariants_passed"] = False
        bad["summary"]["all_invariants_passed"] = False
        return _reseal(bad)

    rc_corrupt = monitor_cli.main(
        [
            "--live-sample-offsets",
            "0",
            "--live-osaka-verify-latest",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(tmp_path / "corrupt_ledger.sqlite3"),
            "--evidence-dir",
            str(ev_corrupt),
            "--max-requests",
            "20",
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--output-json",
            str(out_corrupt),
        ],
        http_post=_MultiBlockMainnetRpc(head_sequence=[head]).http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
        osaka_drill_runner=_corrupt_invariants_runner,
    )
    assert rc_corrupt == 2
    assert not out_corrupt.exists()

    # 2. Mismatched fork_block_hash -> refused (exit 2), no output JSON.
    ev_hash = tmp_path / "ev_hash"
    out_hash = tmp_path / "out_hash.json"

    def _bad_hash_runner(**kwargs: Any) -> Mapping[str, Any]:
        return _build_matching_live_drill_for_block(
            evidence_dir=ev_hash,
            fork_block_number=int(kwargs["fork_block_number"]),
            surges_eth_wei=kwargs["surges_eth_wei"],
            override_block_hash=_h32("wrong_fork_block_hash"),
        )

    rc_hash = monitor_cli.main(
        [
            "--live-sample-offsets",
            "0",
            "--live-osaka-verify-latest",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(tmp_path / "hash_ledger.sqlite3"),
            "--evidence-dir",
            str(ev_hash),
            "--max-requests",
            "20",
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--output-json",
            str(out_hash),
        ],
        http_post=_MultiBlockMainnetRpc(head_sequence=[head]).http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
        osaka_drill_runner=_bad_hash_runner,
    )
    assert rc_hash == 2
    assert not out_hash.exists()

    # 3. Mismatched fork_block_number -> refused (exit 2), no output JSON.
    ev_blk = tmp_path / "ev_blk"
    out_blk = tmp_path / "out_blk.json"

    def _bad_block_runner(**kwargs: Any) -> Mapping[str, Any]:
        return _build_matching_live_drill_for_block(
            evidence_dir=ev_blk,
            fork_block_number=int(kwargs["fork_block_number"]),
            surges_eth_wei=kwargs["surges_eth_wei"],
            override_fork_block_number=int(kwargs["fork_block_number"]) - 1,
        )

    rc_blk = monitor_cli.main(
        [
            "--live-sample-offsets",
            "0",
            "--live-osaka-verify-latest",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(tmp_path / "blk_ledger.sqlite3"),
            "--evidence-dir",
            str(ev_blk),
            "--max-requests",
            "20",
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--output-json",
            str(out_blk),
        ],
        http_post=_MultiBlockMainnetRpc(head_sequence=[head]).http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
        osaka_drill_runner=_bad_block_runner,
    )
    assert rc_blk == 2
    assert not out_blk.exists()

    # 4. Missing required surge level -> refused (exit 2), no output JSON.
    ev_surge = tmp_path / "ev_surge"
    out_surge = tmp_path / "out_surge.json"

    def _wrong_surge_runner(**kwargs: Any) -> Mapping[str, Any]:
        return _build_matching_live_drill_for_block(
            evidence_dir=ev_surge,
            fork_block_number=int(kwargs["fork_block_number"]),
            surges_eth_wei=kwargs["surges_eth_wei"],
            override_surges_wei=(24 * WAD,),
        )

    rc_surge = monitor_cli.main(
        [
            "--live-sample-offsets",
            "0",
            "--live-osaka-verify-latest",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(tmp_path / "surge_ledger.sqlite3"),
            "--evidence-dir",
            str(ev_surge),
            "--max-requests",
            "20",
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--output-json",
            str(out_surge),
        ],
        http_post=_MultiBlockMainnetRpc(head_sequence=[head]).http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
        osaka_drill_runner=_wrong_surge_runner,
    )
    assert rc_surge == 2
    assert not out_surge.exists()

    # 5. Valid live Osaka drill drifting beyond threshold -> parity_status == drift_exceeded.
    ev_drift = tmp_path / "ev_drift"
    out_drift = tmp_path / "out_drift.json"

    def _drifted_runner(**kwargs: Any) -> Mapping[str, Any]:
        drill = _build_matching_live_drill_for_block(
            evidence_dir=ev_drift,
            fork_block_number=int(kwargs["fork_block_number"]),
            surges_eth_wei=kwargs["surges_eth_wei"],
            extra_gross_delta_wei=1 * WAD,  # 1 ETH divergence >> 50 bps threshold
        )
        kwargs["output_json"].write_bytes(canonical_json(drill) + b"\n")
        kwargs["output_md"].write_text("# Drifted Osaka Drill\n", encoding="utf-8")
        return drill

    capsys.readouterr()
    rc_drift = monitor_cli.main(
        [
            "--live-sample-offsets",
            "0",
            "--live-osaka-verify-latest",
            "--max-anvil-parity-drift-bps",
            "50",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(tmp_path / "drift_ledger.sqlite3"),
            "--evidence-dir",
            str(ev_drift),
            "--max-requests",
            "20",
            "--min-interval-ms",
            "0",
            "--allow-python-fallback",
            "--output-json",
            str(out_drift),
        ],
        http_post=_MultiBlockMainnetRpc(head_sequence=[head]).http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
        osaka_drill_runner=_drifted_runner,
    )
    assert rc_drift == 0
    drift_stdout = strict_json_loads(capsys.readouterr().out)
    assert isinstance(drift_stdout, Mapping)
    assert drift_stdout["osaka_parity_status"] == PARITY_STATUS_EXCEEDED
    assert drift_stdout["osaka_matched_blocks"] == 1
    assert drift_stdout["live_osaka_verified_block"] == head

    drift_report = strict_json_loads(out_drift.read_bytes())
    assert isinstance(drift_report, Mapping)
    assert verify_dual_deep_2tx_shadow_monitor_report(drift_report) is True
    parity = drift_report["osaka_anvil_parity"]
    assert parity["parity_status"] == PARITY_STATUS_EXCEEDED
    assert parity["all_matched_within_drift_threshold"] is False
    assert parity["matched_block_count"] == 1
    assert parity["matched_checks"][0]["within_drift_threshold"] is False


# ---------------------------------------------------------------------------
# 7. Wave 57: Optional zero-default cross-tick dynamic gas in shadow monitor
# ---------------------------------------------------------------------------


def test_dynamic_cross_tick_gas_monitor_bit_identical_default_and_calibrated_osaka_parity() -> None:
    """Default (0, 0) monitor is bit-identical; calibrated (3305, 3305) aligns gas_diff to +4."""
    rust_bridge = FastpathBridge()
    assert rust_bridge._eval_reth_dual_deep_2tx_fn is not None

    blk1 = BASE_BLOCK + 501
    blk2 = BASE_BLOCK + 511
    bf1 = 200_000_000

    # 1. Default omitted vs explicit (0, 0): 100% bit-identical JSON, report_sha256, and Markdown.
    b1_def = _make_shadow_bundle(
        block_number=blk1, base_fee_wei=bf1, bridge=rust_bridge, verify_python_parity=True
    )
    b1_zero = _make_shadow_bundle(
        block_number=blk1,
        base_fee_wei=bf1,
        ekubo_per_crossed_tick_gas=0,
        wsteth_per_crossed_tick_gas=0,
        bridge=rust_bridge,
        verify_python_parity=True,
    )
    mon_def = aggregate_dual_deep_2tx_shadow_bundles([b1_def])
    mon_zero = aggregate_dual_deep_2tx_shadow_bundles([b1_zero])
    assert verify_dual_deep_2tx_shadow_monitor_report(mon_def) is True
    assert "ekubo_per_crossed_tick_gas" not in mon_def["per_block_samples"][0]
    assert "wsteth_per_crossed_tick_gas" not in mon_def["per_block_samples"][0]
    assert canonical_json(mon_def) == canonical_json(mon_zero)
    assert mon_def["report_sha256"] == mon_zero["report_sha256"]
    md_def = render_dual_deep_2tx_shadow_monitor_markdown(mon_def)
    assert md_def == render_dual_deep_2tx_shadow_monitor_markdown(mon_zero)
    assert "Cross-Tick Gas Calibration" not in md_def

    # 2. Calibrated (3_305, 3_305) with compiled Rust + verify_python_parity=True!
    b1_cal = _make_shadow_bundle(
        block_number=blk1,
        base_fee_wei=bf1,
        ekubo_per_crossed_tick_gas=3_305,
        wsteth_per_crossed_tick_gas=3_305,
        bridge=rust_bridge,
        verify_python_parity=True,
    )
    b2_cal = _make_shadow_bundle(
        block_number=blk2,
        base_fee_wei=bf1,
        ekubo_per_crossed_tick_gas=3_305,
        wsteth_per_crossed_tick_gas=3_305,
        bridge=rust_bridge,
        verify_python_parity=False,
    )
    assert b1_cal["plan"]["selected_plan"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    cal_total_gas = int(b1_cal["shadow_bundle"]["total_estimated_gas"])
    base_seq_gas = int(b1_cal["parameters"]["sequential_2tx_gas"])
    assert cal_total_gas > base_seq_gas

    # Match real EVM Osaka drill with +4 gas residual (offline = evm + 4)!
    evm_total_gas = cal_total_gas - 4
    evm_tx1_gas = int(b1_cal["shadow_bundle"]["transactions"][0]["estimated_gas"]) - 2
    evm_tx2_gas = evm_total_gas - evm_tx1_gas
    cal_offline_net = int(b1_cal["plan"]["dual_2tx_net_profit_wei"])
    exact_gross = cal_offline_net + cal_total_gas * bf1
    drill_cal = _make_osaka_2tx_drill(
        fork_block_number=blk1,
        fork_block_hash=b1_cal["block_binding"]["block_hash"],
        exchange_rate_wad=RATE_REGIME_1,
        dual_gross_by_surge=[exact_gross // 3, (exact_gross * 2) // 3, exact_gross],
        tx1_gas=evm_tx1_gas,
        tx2_gas=evm_tx2_gas,
    )

    mon_cal = aggregate_dual_deep_2tx_shadow_bundles(
        [b1_cal, b2_cal],
        osaka_drills=[drill_cal],
        max_anvil_parity_drift_bps=DEFAULT_MAX_ANVIL_PARITY_DRIFT_BPS,
    )
    _assert_no_floats(mon_cal)
    _assert_locked_flags(mon_cal)
    assert verify_dual_deep_2tx_shadow_monitor_report(mon_cal) is True

    sample1 = mon_cal["per_block_samples"][0]
    assert sample1["ekubo_per_crossed_tick_gas"] == 3_305
    assert sample1["wsteth_per_crossed_tick_gas"] == 3_305
    assert sample1["total_estimated_gas"] == cal_total_gas
    assert sample1["sequential_2tx_gas"] == cal_total_gas

    chk = mon_cal["osaka_anvil_parity"]["matched_checks"][0]
    assert chk["offline_sequential_2tx_gas"] == cal_total_gas
    assert chk["evm_combined_gas_used"] == evm_total_gas
    assert chk["gas_diff"] == 4
    assert chk["abs_diff_wei"] == 4 * bf1
    assert mon_cal["osaka_anvil_parity"]["parity_status"] == PARITY_STATUS_VERIFIED

    md_cal = render_dual_deep_2tx_shadow_monitor_markdown(mon_cal)
    assert "Cross-Tick Gas Calibration" in md_cal
    assert "+3,305" in md_cal

    # 3. Mixed window combining a retained default-0 bundle and a calibrated dynamic bundle.
    mon_mixed = aggregate_dual_deep_2tx_shadow_bundles([b1_def, b2_cal])
    assert verify_dual_deep_2tx_shadow_monitor_report(mon_mixed) is True
    assert "ekubo_per_crossed_tick_gas" not in mon_mixed["per_block_samples"][0]
    assert mon_mixed["per_block_samples"][1]["ekubo_per_crossed_tick_gas"] == 3_305


def test_monitor_cli_dynamic_cross_tick_gas_flags_and_live_osaka_verify_latest(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Monitor CLI wires --ekubo/wsteth-per-crossed-tick-gas into live bundles + Osaka parity."""
    rust_bridge = FastpathBridge()
    assert rust_bridge._eval_reth_dual_deep_2tx_fn is not None

    whale_drill_path = tmp_path / "whale_drill.json"
    whale_drill_path.write_bytes(canonical_json(_make_osaka_whale_drill()) + b"\n")

    head = BASE_BLOCK + 777
    ev_dir = tmp_path / "ev_cal"
    out_json = tmp_path / "monitor_cal.json"
    out_md = tmp_path / "monitor_cal.md"

    def _calibrated_live_drill_runner(**kwargs: Any) -> Mapping[str, Any]:
        blk_num = int(kwargs["fork_block_number"])
        bundle_path = ev_dir / f"shadow_bundle_block_{blk_num}.json"
        bundle = strict_json_loads(bundle_path.read_bytes())
        assert isinstance(bundle, Mapping)
        assert bundle["parameters"]["ekubo_per_crossed_tick_gas"] == 3_305
        assert bundle["parameters"]["wsteth_per_crossed_tick_gas"] == 3_305
        cal_total_gas = int(bundle["shadow_bundle"]["total_estimated_gas"])
        assert cal_total_gas > int(bundle["parameters"]["sequential_2tx_gas"])
        evm_tx1_gas = int(bundle["shadow_bundle"]["transactions"][0]["estimated_gas"]) - 2
        evm_tx2_gas = cal_total_gas - 4 - evm_tx1_gas
        bf = int(bundle["block_binding"]["effective_base_fee_wei"])
        offline_net = int(bundle["plan"]["dual_2tx_net_profit_wei"])
        exact_gross = offline_net + cal_total_gas * bf
        drill = _make_osaka_2tx_drill(
            fork_block_number=blk_num,
            fork_block_hash=str(bundle["block_binding"]["block_hash"]),
            exchange_rate_wad=int(bundle["block_binding"]["exchange_rate_wad"]),
            surges_wei=tuple(kwargs["surges_eth_wei"]),
            dual_gross_by_surge=[exact_gross for _ in kwargs["surges_eth_wei"]],
            tx1_gas=evm_tx1_gas,
            tx2_gas=evm_tx2_gas,
        )
        kwargs["output_json"].write_bytes(canonical_json(drill) + b"\n")
        kwargs["output_md"].write_text("# Calibrated Live Osaka Drill\n", encoding="utf-8")
        return drill

    rc = monitor_cli.main(
        [
            "--live-sample-offsets",
            "0",
            "--live-osaka-verify-latest",
            "--ekubo-per-crossed-tick-gas",
            "3305",
            "--wsteth-per-crossed-tick-gas",
            "3305",
            "--verify-python-parity",
            "--osaka-whale-drill-json",
            str(whale_drill_path),
            "--ledger-path",
            str(tmp_path / "cal_ledger.sqlite3"),
            "--evidence-dir",
            str(ev_dir),
            "--max-requests",
            "20",
            "--min-interval-ms",
            "0",
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ],
        bridge=rust_bridge,
        http_post=_MultiBlockMainnetRpc(head_sequence=[head]).http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
        osaka_drill_runner=_calibrated_live_drill_runner,
    )
    assert rc == 0
    capsys.readouterr()

    report = strict_json_loads(out_json.read_bytes())
    assert isinstance(report, Mapping)
    assert verify_dual_deep_2tx_shadow_monitor_report(report) is True
    sample = report["per_block_samples"][0]
    assert sample["ekubo_per_crossed_tick_gas"] == 3_305
    assert sample["wsteth_per_crossed_tick_gas"] == 3_305
    chk = report["osaka_anvil_parity"]["matched_checks"][0]
    assert chk["offline_sequential_2tx_gas"] == sample["total_estimated_gas"]
    assert chk["gas_diff"] == 4
    assert report["osaka_anvil_parity"]["parity_status"] == PARITY_STATUS_VERIFIED
    assert "+3,305" in out_md.read_text(encoding="utf-8")

    # Reject negative, > 200_000, float, and non-int CLI values fail-closed (SystemExit 2).
    for flag in ("--ekubo-per-crossed-tick-gas", "--wsteth-per-crossed-tick-gas"):
        for bad_arg in ("-1", str(MAX_PER_CROSSED_TICK_GAS + 1), "3305.5", "bad"):
            bad_out = tmp_path / f"bad_mon_{flag.strip('-')}_{bad_arg}.json"
            with pytest.raises(SystemExit) as exc_info:
                monitor_cli.main(
                    [
                        "--live-sample-offsets",
                        "0",
                        flag,
                        bad_arg,
                        "--output-json",
                        str(bad_out),
                    ]
                )
            assert exc_info.value.code == 2
            assert not bad_out.exists()
    capsys.readouterr()

    # Crafted Namespace invalid tick gas refused BEFORE any RPC call.
    rpc_calls = 0

    def _counting_http(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal rpc_calls
        rpc_calls += 1
        raise AssertionError("RPC must not be called on invalid cross-tick gas arguments")

    parser = monitor_cli.build_arg_parser()
    for attr in ("ekubo_per_crossed_tick_gas", "wsteth_per_crossed_tick_gas"):
        for bad_ns_val in (-1, MAX_PER_CROSSED_TICK_GAS + 1, True, 3305.0):
            ns = parser.parse_args(
                [
                    "--live-sample-offsets",
                    "0",
                    "--osaka-whale-drill-json",
                    str(whale_drill_path),
                    "--ledger-path",
                    str(tmp_path / f"ns_ledger_{attr}_{type(bad_ns_val).__name__}.sqlite3"),
                    "--evidence-dir",
                    str(tmp_path / f"ns_ev_{attr}_{type(bad_ns_val).__name__}"),
                    "--output-json",
                    str(tmp_path / f"ns_out_{attr}_{type(bad_ns_val).__name__}.json"),
                ]
            )
            setattr(ns, attr, bad_ns_val)
            with pytest.raises(ValueError, match="0\\.\\.200000"):
                monitor_cli.execute_cli(ns, http_post=_counting_http)
    assert rpc_calls == 0


def test_monitor_dynamic_cross_tick_gas_tamper_matrix() -> None:
    """Monitor verifier rejects forged dynamic tick gas, 0/0 keys, and gas parity tampering."""
    rust_bridge = FastpathBridge()
    assert rust_bridge._eval_reth_dual_deep_2tx_fn is not None

    blk1 = BASE_BLOCK + 801
    bf1 = 200_000_000
    b1_def = _make_shadow_bundle(block_number=blk1, base_fee_wei=bf1, bridge=rust_bridge)
    b1_cal = _make_shadow_bundle(
        block_number=blk1,
        base_fee_wei=bf1,
        ekubo_per_crossed_tick_gas=3_305,
        wsteth_per_crossed_tick_gas=3_305,
        bridge=rust_bridge,
    )
    cal_gas = int(b1_cal["shadow_bundle"]["total_estimated_gas"])
    evm_tx1_gas = int(b1_cal["shadow_bundle"]["transactions"][0]["estimated_gas"]) - 2
    evm_tx2_gas = cal_gas - 4 - evm_tx1_gas
    exact_gross = int(b1_cal["plan"]["dual_2tx_net_profit_wei"]) + cal_gas * bf1
    drill = _make_osaka_2tx_drill(
        fork_block_number=blk1,
        fork_block_hash=b1_cal["block_binding"]["block_hash"],
        exchange_rate_wad=RATE_REGIME_1,
        dual_gross_by_surge=[exact_gross // 3, (exact_gross * 2) // 3, exact_gross],
        tx1_gas=evm_tx1_gas,
        tx2_gas=evm_tx2_gas,
    )

    clean_def = aggregate_dual_deep_2tx_shadow_bundles([b1_def])
    clean_cal = aggregate_dual_deep_2tx_shadow_bundles([b1_cal], osaka_drills=[drill])
    assert verify_dual_deep_2tx_shadow_monitor_report(clean_def) is True
    assert verify_dual_deep_2tx_shadow_monitor_report(clean_cal) is True

    tamper_cases: list[tuple[str, dict[str, Any]]] = []

    # 1. Explicit both-zero keys injected into default-0 monitor sample.
    m1 = copy.deepcopy(clean_def)
    m1["per_block_samples"][0]["ekubo_per_crossed_tick_gas"] = 0
    m1["per_block_samples"][0]["wsteth_per_crossed_tick_gas"] = 0
    tamper_cases.append(("default_sample_explicit_both_zero", _reseal(m1)))

    # 2. Both-zero forged on calibrated sample.
    m2 = copy.deepcopy(clean_cal)
    m2["per_block_samples"][0]["ekubo_per_crossed_tick_gas"] = 0
    m2["per_block_samples"][0]["wsteth_per_crossed_tick_gas"] = 0
    tamper_cases.append(("calibrated_sample_forged_both_zero", _reseal(m2)))

    # 3-4. Partial dynamic key present.
    m3 = copy.deepcopy(clean_cal)
    del m3["per_block_samples"][0]["wsteth_per_crossed_tick_gas"]
    tamper_cases.append(("sample_missing_wsteth_tick_gas", _reseal(m3)))

    m4 = copy.deepcopy(clean_cal)
    del m4["per_block_samples"][0]["ekubo_per_crossed_tick_gas"]
    tamper_cases.append(("sample_missing_ekubo_tick_gas", _reseal(m4)))

    # 5-10. Invalid types / bounds on sample per-crossed-tick gas.
    for label, key, bad_val in (
        ("sample_ek_tick_gas_negative", "ekubo_per_crossed_tick_gas", -1),
        ("sample_ws_tick_gas_negative", "wsteth_per_crossed_tick_gas", -1),
        (
            "sample_ek_tick_gas_above_max",
            "ekubo_per_crossed_tick_gas",
            MAX_PER_CROSSED_TICK_GAS + 1,
        ),
        (
            "sample_ws_tick_gas_above_max",
            "wsteth_per_crossed_tick_gas",
            MAX_PER_CROSSED_TICK_GAS + 1,
        ),
        ("sample_ek_tick_gas_bool", "ekubo_per_crossed_tick_gas", True),
        ("sample_ws_tick_gas_float", "wsteth_per_crossed_tick_gas", 3305.0),
    ):
        mut = copy.deepcopy(clean_cal)
        mut["per_block_samples"][0][key] = bad_val
        tamper_cases.append((label, _reseal(mut)))

    # 11. Forged total_estimated_gas mismatching sequential_2tx_gas on dual_2tx sample.
    m11 = copy.deepcopy(clean_cal)
    m11["per_block_samples"][0]["total_estimated_gas"] += 1
    tamper_cases.append(("sample_forged_total_estimated_gas", _reseal(m11)))

    # 12. Forged offline_sequential_2tx_gas in parity check.
    m12 = copy.deepcopy(clean_cal)
    m12["osaka_anvil_parity"]["matched_checks"][0]["offline_sequential_2tx_gas"] -= 10
    m12["osaka_anvil_parity"]["matched_checks"][0]["gas_diff"] -= 10
    tamper_cases.append(("parity_forged_offline_sequential_2tx_gas", _reseal(m12)))

    # 13. Forged gas_diff in parity check.
    m13 = copy.deepcopy(clean_cal)
    m13["osaka_anvil_parity"]["matched_checks"][0]["gas_diff"] = 0
    tamper_cases.append(("parity_forged_gas_diff", _reseal(m13)))

    for name, mutated in tamper_cases:
        assert verify_dual_deep_2tx_shadow_monitor_report(mutated) is False, (
            f"monitor dynamic tick gas tamper case {name!r} unexpectedly passed verification"
        )


# ---------------------------------------------------------------------------
# 8. Wave 58 adaptive selected-route Osaka parity & 34-case tamper matrix
# ---------------------------------------------------------------------------


def _make_adaptive_osaka_drill(
    *,
    fork_block_number: int,
    fork_block_hash: str,
    exchange_rate_wad: int = RATE_REGIME_1,
    surges_wei: Sequence[int] = (7 * WAD,),
    ek_gross_by_surge: Sequence[int | None] | None = None,
    ws_gross_by_surge: Sequence[int | None] | None = None,
    dual_gross_by_surge: Sequence[int | None] | None = None,
    ek_gas: int = 210_328,
    ws_gas: int = 331_800,
    tx1_gas: int = 210_328,
    tx2_gas: int = 331_800,
    ek_share_pct: int = 40,
    dual_skip_reason: str = "single_venue_saturated_full_surge",
) -> dict[str, Any]:
    """Build a genuine sealed Osaka drill supporting arbitrary 1-tx / 2-tx execution combos."""
    bal_before = 200_000_000_000_000_000
    bfs_list = list(DEFAULT_BASE_FEES_WEI)
    surges_list = list(surges_wei)
    exec_bf = 200_000_000
    cf_gas = DEFAULT_COUNTERFACTUAL_1TX_GAS_ESTIMATE

    n_s = len(surges_list)
    ek_list: list[int | None] = (
        list(ek_gross_by_surge) if ek_gross_by_surge is not None else [120 * 10**15] * n_s
    )
    ws_list: list[int | None] = (
        list(ws_gross_by_surge) if ws_gross_by_surge is not None else [110 * 10**15] * n_s
    )
    du_list: list[int | None] = (
        list(dual_gross_by_surge) if dual_gross_by_surge is not None else [130 * 10**15] * n_s
    )

    per_surge_results: list[dict[str, Any]] = []
    for idx, (dep_wei, ek_g, ws_g, du_g) in enumerate(
        zip(surges_list, ek_list, ws_list, du_list, strict=True), 1
    ):
        bal_after = bal_before + dep_wei
        max_burn = (bal_after * WAD) // exchange_rate_wad
        q_single = (max_burn * 9) // 10
        eth_red = (q_single * exchange_rate_wad) // WAD

        if ek_g is not None:
            ek_fee = ek_gas * exec_bf
            ek_rec: dict[str, Any] = {
                "strategy": STRATEGY_EKUBO_DIRECT_1TX,
                "tx_count": 1,
                "path": "executeAtomicBurnEkuboPacked",
                "executed_on_fork": True,
                "execution_skipped_reason": None,
                "passed": True,
                "executor_address": EXEC_ADDR,
                "tx_hash": _h32(f"adp:{fork_block_number}:s{idx}:ek"),
                "block_number": fork_block_number + idx * 10,
                "nonce": idx * 10,
                "status": 1,
                "gas_used": ek_gas,
                "calldata_bytes": ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
                "access_list_entries": 1,
                "access_list_storage_keys": 1,
                "effective_gas_price_wei": str(exec_bf),
                "block_base_fee_wei": str(exec_bf),
                "tx_gas_fee_wei": str(ek_fee),
                "expected_reth_burn_wei": str(q_single),
                "total_reth_burned_wei": str(q_single),
                "total_eth_owed_wei": str(eth_red - ek_g),
                "total_eth_redeemed_wei": str(eth_red),
                "total_gross_profit_wei": str(ek_g),
                "total_bribe_paid_wei": "0",
                "net_profit_at_execution_wei": str(ek_g - ek_fee),
                "ekubo_pool_id": EKUBO_ETH_RETH_POOL_ID,
                "univ4_pool_id": None,
                "tokens_burned_event_count": 1,
                "single_burn_verified": True,
                "zero_inventory_start": True,
                "zero_wei_residuals": True,
                "executor_reth_after_wei": "0",
                "executor_weth_after_wei": "0",
                "executor_wsteth_after_wei": "0",
                "residuals_wei": {
                    "executor_eth": "0",
                    "executor_reth": "0",
                    "executor_weth": "0",
                    "executor_wsteth": "0",
                    "coinbase": "0",
                    "operator": "0",
                    "log_eth": "0",
                    "log_reth": "0",
                },
            }
        else:
            ek_rec = {
                "strategy": STRATEGY_EKUBO_DIRECT_1TX,
                "tx_count": 1,
                "path": "executeAtomicBurnEkuboPacked",
                "executed_on_fork": False,
                "execution_skipped_reason": "no_positive_spread_on_fork",
                "passed": False,
                "executor_address": EXEC_ADDR,
                "tx_hash": None,
                "block_number": None,
                "nonce": None,
                "status": None,
                "gas_used": 0,
                "calldata_bytes": 0,
                "access_list_entries": 0,
                "access_list_storage_keys": 0,
                "effective_gas_price_wei": "0",
                "block_base_fee_wei": "0",
                "tx_gas_fee_wei": "0",
                "expected_reth_burn_wei": "0",
                "total_reth_burned_wei": "0",
                "total_eth_owed_wei": "0",
                "total_eth_redeemed_wei": "0",
                "total_gross_profit_wei": "0",
                "total_bribe_paid_wei": "0",
                "net_profit_at_execution_wei": "0",
                "ekubo_pool_id": None,
                "univ4_pool_id": None,
                "tokens_burned_event_count": 0,
                "single_burn_verified": False,
                "zero_inventory_start": True,
                "zero_wei_residuals": False,
                "executor_reth_after_wei": "0",
                "executor_weth_after_wei": "0",
                "executor_wsteth_after_wei": "0",
                "residuals_wei": {},
            }

        if ws_g is not None:
            ws_fee = ws_gas * exec_bf
            ws_rec: dict[str, Any] = {
                "strategy": STRATEGY_WSTETH_TWO_HOP_1TX,
                "tx_count": 1,
                "path": "executeAtomicBurnWstethTwoHopPacked",
                "executed_on_fork": True,
                "execution_skipped_reason": None,
                "passed": True,
                "executor_address": EXEC_ADDR,
                "tx_hash": _h32(f"adp:{fork_block_number}:s{idx}:ws"),
                "block_number": fork_block_number + idx * 10 + 1,
                "nonce": idx * 10 + 1,
                "status": 1,
                "gas_used": ws_gas,
                "calldata_bytes": ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
                "access_list_entries": 1,
                "access_list_storage_keys": 1,
                "effective_gas_price_wei": str(exec_bf),
                "block_base_fee_wei": str(exec_bf),
                "tx_gas_fee_wei": str(ws_fee),
                "expected_reth_burn_wei": str(q_single),
                "total_reth_burned_wei": str(q_single),
                "total_eth_owed_wei": str(eth_red - ws_g),
                "total_eth_redeemed_wei": str(eth_red),
                "total_gross_profit_wei": str(ws_g),
                "total_bribe_paid_wei": "0",
                "net_profit_at_execution_wei": str(ws_g - ws_fee),
                "ekubo_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
                "univ4_pool_id": UNIV4_WSTETH_RETH_POOL_ID,
                "tokens_burned_event_count": 1,
                "single_burn_verified": True,
                "zero_inventory_start": True,
                "zero_wei_residuals": True,
                "executor_reth_after_wei": "0",
                "executor_weth_after_wei": "0",
                "executor_wsteth_after_wei": "0",
                "residuals_wei": {
                    "executor_eth": "0",
                    "executor_reth": "0",
                    "executor_weth": "0",
                    "executor_wsteth": "0",
                    "coinbase": "0",
                    "operator": "0",
                    "log_eth": "0",
                    "log_reth": "0",
                },
                "two_hop_conservation": {
                    "wsteth_amount_unit": WSTETH_AMOUNT_UNIT,
                    "ekubo_wsteth_out_wei": str(q_single),
                    "wsteth_transfer_wei": str(q_single),
                    "univ4_wsteth_in_wei": str(q_single),
                    "wsteth_transfer_verified": True,
                    "wsteth_conservation_verified": True,
                },
            }
        else:
            ws_rec = {
                "strategy": STRATEGY_WSTETH_TWO_HOP_1TX,
                "tx_count": 1,
                "path": "executeAtomicBurnWstethTwoHopPacked",
                "executed_on_fork": False,
                "execution_skipped_reason": "no_positive_spread_on_fork",
                "passed": False,
                "executor_address": EXEC_ADDR,
                "tx_hash": None,
                "block_number": None,
                "nonce": None,
                "status": None,
                "gas_used": 0,
                "calldata_bytes": 0,
                "access_list_entries": 0,
                "access_list_storage_keys": 0,
                "effective_gas_price_wei": "0",
                "block_base_fee_wei": "0",
                "tx_gas_fee_wei": "0",
                "expected_reth_burn_wei": "0",
                "total_reth_burned_wei": "0",
                "total_eth_owed_wei": "0",
                "total_eth_redeemed_wei": "0",
                "total_gross_profit_wei": "0",
                "total_bribe_paid_wei": "0",
                "net_profit_at_execution_wei": "0",
                "ekubo_pool_id": None,
                "univ4_pool_id": None,
                "tokens_burned_event_count": 0,
                "single_burn_verified": False,
                "zero_inventory_start": True,
                "zero_wei_residuals": False,
                "executor_reth_after_wei": "0",
                "executor_weth_after_wei": "0",
                "executor_wsteth_after_wei": "0",
                "residuals_wei": {},
                "two_hop_conservation": None,
            }

        if du_g is not None:
            comb_gas = tx1_gas + tx2_gas
            q1 = (q_single * ek_share_pct) // 100
            q2 = q_single - q1
            ek_bps = (q1 * BPS_DENOM) // (q1 + q2)
            ws_bps = BPS_DENOM - ek_bps
            du_owed = eth_red - du_g
            du_fee = comb_gas * exec_bf
            tx1_blk = fork_block_number + idx * 10 + 2
            du_rec: dict[str, Any] = {
                "strategy": DRILL_STRATEGY_DUAL,
                "tx_count": 2,
                "paths": ["executeAtomicBurnEkuboPacked", "executeAtomicBurnWstethTwoHopPacked"],
                "executed_on_fork": True,
                "dual_split_executed": True,
                "skip_reason": None,
                "passed": True,
                "executor_address": EXEC_ADDR,
                "same_block_verified": True,
                "consecutive_nonces_verified": True,
                "pool_disjointness_verified": True,
                "tx1_ekubo_pool_id": EKUBO_ETH_RETH_POOL_ID,
                "tx2_ekubo_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
                "tx2_univ4_pool_id": UNIV4_WSTETH_RETH_POOL_ID,
                "tx1_gas_used": tx1_gas,
                "tx2_gas_used": tx2_gas,
                "combined_gas_used": comb_gas,
                "tx1_calldata_bytes": ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
                "tx2_calldata_bytes": ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
                "combined_calldata_bytes": (
                    ATOMIC_EKUBO_PACKED_CALLDATA_BYTES + ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES
                ),
                "tx1_reth_burned_wei": str(q1),
                "tx2_reth_burned_wei": str(q2),
                "total_reth_burned_wei": str(q1 + q2),
                "ekubo_share_bps": ek_bps,
                "wsteth_share_bps": ws_bps,
                "total_eth_owed_wei": str(du_owed),
                "total_eth_redeemed_wei": str(eth_red),
                "total_gross_profit_wei": str(du_g),
                "total_bribe_paid_wei": "0",
                "total_tx_gas_fee_wei": str(du_fee),
                "net_profit_at_execution_wei": str(du_g - du_fee),
                "tokens_burned_event_count": 2,
                "two_tokens_burned_verified": True,
                "zero_inventory_start": True,
                "zero_wei_residuals": True,
                "executor_reth_after_wei": "0",
                "executor_weth_after_wei": "0",
                "executor_wsteth_after_wei": "0",
                "residuals_wei": {
                    "executor_eth": "0",
                    "executor_reth": "0",
                    "executor_weth": "0",
                    "executor_wsteth": "0",
                    "coinbase": "0",
                    "operator": "0",
                    "log_eth": "0",
                    "log_reth": "0",
                },
                "counterfactual_1tx_gas_bound": {
                    "counterfactual_only": True,
                    "counterfactual_1tx_gas_estimate": cf_gas,
                    "combined_2tx_gas_used": comb_gas,
                    "gas_savings_vs_2tx": comb_gas - cf_gas,
                },
                "tx1": {
                    "path": "executeAtomicBurnEkuboPacked",
                    "tx_hash": _h32(f"adp:{fork_block_number}:s{idx}:du1"),
                    "block_number": tx1_blk,
                    "transaction_index": 0,
                    "nonce": idx * 10 + 2,
                    "status": 1,
                    "gas_used": tx1_gas,
                    "calldata_bytes": ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
                    "access_list_entries": 1,
                    "effective_gas_price_wei": str(exec_bf),
                    "block_base_fee_wei": str(exec_bf),
                    "tx_gas_fee_wei": str(tx1_gas * exec_bf),
                    "expected_reth_burn_wei": str(q1),
                    "reth_burned_wei": str(q1),
                    "eth_owed_wei": str(du_owed // 2),
                    "eth_redeemed_wei": str(eth_red // 2),
                    "gross_profit_wei": str(du_g // 2),
                    "bribe_paid_wei": "0",
                    "tokens_burned_event_count": 1,
                    "single_burn_verified": True,
                    "ekubo_pool_id": EKUBO_ETH_RETH_POOL_ID,
                    "ekubo_swap_verified": True,
                },
                "tx2": {
                    "path": "executeAtomicBurnWstethTwoHopPacked",
                    "tx_hash": _h32(f"adp:{fork_block_number}:s{idx}:du2"),
                    "block_number": tx1_blk,
                    "transaction_index": 1,
                    "nonce": idx * 10 + 3,
                    "status": 1,
                    "gas_used": tx2_gas,
                    "calldata_bytes": ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
                    "access_list_entries": 1,
                    "effective_gas_price_wei": str(exec_bf),
                    "block_base_fee_wei": str(exec_bf),
                    "tx_gas_fee_wei": str(tx2_gas * exec_bf),
                    "expected_reth_burn_wei": str(q2),
                    "reth_burned_wei": str(q2),
                    "eth_owed_wei": str(du_owed - du_owed // 2),
                    "eth_redeemed_wei": str(eth_red - eth_red // 2),
                    "gross_profit_wei": str(du_g - du_g // 2),
                    "bribe_paid_wei": "0",
                    "tokens_burned_event_count": 1,
                    "single_burn_verified": True,
                    "ekubo_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
                    "ekubo_swap_verified": True,
                    "univ4_pool_id": UNIV4_WSTETH_RETH_POOL_ID,
                    "univ4_swap_verified": True,
                    "two_hop_conservation": {
                        "wsteth_amount_unit": WSTETH_AMOUNT_UNIT,
                        "ekubo_wsteth_out_wei": str(q2),
                        "wsteth_transfer_wei": str(q2),
                        "univ4_wsteth_in_wei": str(q2),
                        "wsteth_transfer_verified": True,
                        "wsteth_conservation_verified": True,
                    },
                },
            }
        else:
            du_rec = {
                "strategy": DRILL_STRATEGY_DUAL,
                "tx_count": 2,
                "paths": ["executeAtomicBurnEkuboPacked", "executeAtomicBurnWstethTwoHopPacked"],
                "executed_on_fork": False,
                "dual_split_executed": False,
                "skip_reason": dual_skip_reason,
                "passed": False,
                "executor_address": EXEC_ADDR,
                "same_block_verified": False,
                "consecutive_nonces_verified": False,
                "pool_disjointness_verified": False,
                "tx1_ekubo_pool_id": None,
                "tx2_ekubo_pool_id": None,
                "tx2_univ4_pool_id": None,
                "tx1_gas_used": 0,
                "tx2_gas_used": 0,
                "combined_gas_used": 0,
                "tx1_calldata_bytes": 0,
                "tx2_calldata_bytes": 0,
                "combined_calldata_bytes": 0,
                "tx1_reth_burned_wei": "0",
                "tx2_reth_burned_wei": "0",
                "total_reth_burned_wei": "0",
                "ekubo_share_bps": 0,
                "wsteth_share_bps": 0,
                "total_eth_owed_wei": "0",
                "total_eth_redeemed_wei": "0",
                "total_gross_profit_wei": "0",
                "total_bribe_paid_wei": "0",
                "total_tx_gas_fee_wei": "0",
                "net_profit_at_execution_wei": "0",
                "tokens_burned_event_count": 0,
                "two_tokens_burned_verified": False,
                "zero_inventory_start": True,
                "zero_wei_residuals": False,
                "executor_reth_after_wei": "0",
                "executor_weth_after_wei": "0",
                "executor_wsteth_after_wei": "0",
                "residuals_wei": {},
                "counterfactual_1tx_gas_bound": {
                    "counterfactual_only": True,
                    "counterfactual_1tx_gas_estimate": cf_gas,
                    "combined_2tx_gas_used": 0,
                    "gas_savings_vs_2tx": 0,
                },
                "tx1": None,
                "tx2": None,
            }

        strategies = {
            STRATEGY_EKUBO_DIRECT_1TX: ek_rec,
            STRATEGY_WSTETH_TWO_HOP_1TX: ws_rec,
            DRILL_STRATEGY_DUAL: du_rec,
        }
        multi_bf = compute_surge_multi_base_fee_comparison(
            strategies=strategies,
            base_fees_wei=bfs_list,
            bribe_share_bps=9_000,
            counterfactual_1tx_gas_estimate=cf_gas,
        )
        executed_any = any(s["executed_on_fork"] is True for s in strategies.values())
        all_exec_pass = all(
            s["passed"] is True for s in strategies.values() if s["executed_on_fork"] is True
        )
        per_surge_results.append(
            {
                "surge_id": f"surge_{idx:02d}",
                "synthetic_surge_deposit_eth_wei": str(dep_wei),
                "reth_eth_balance_after_injection_wei": str(bal_after),
                "max_burnable_reth_wei": str(max_burn),
                "sizing_quotes": {},
                "strategies": strategies,
                "multi_base_fee_comparison": multi_bf,
                "surge_passed": bool(executed_any and all_exec_pass),
            }
        )

    summary = compute_drill_summary(
        per_surge_results=per_surge_results,
        base_fees_wei=bfs_list,
        counterfactual_1tx_gas_estimate=cf_gas,
    )
    doc: dict[str, Any] = {
        "schema": DRILL_SCHEMA,
        "generated_at_utc": "2027-01-01T14:00:00Z",
        "disclaimer": "Synthetic adaptive Osaka parity fixture.",
        "real_state_only": False,
        "raw_signed_tx_redacted": True,
        "all_surges_passed": summary["all_surges_passed"],
        "all_invariants_passed": summary["all_invariants_passed"],
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
        "fork_provenance": {
            "anvil_backend": "local",
            "hardfork": "osaka",
            "fork_url_redacted": "https://ethereum-rpc.publicnode.com",
            "chain_id": ETHEREUM_MAINNET_CHAIN_ID,
            "fork_block_number": fork_block_number,
            "fork_block_hash": fork_block_hash,
            "fork_block_timestamp": BASE_TIMESTAMP,
            "fork_base_fee_wei": str(exec_bf),
            "state_block_number": fork_block_number + 1,
            "state_block_hash": _h32(f"adp-state:{fork_block_number}"),
            "state_timestamp": BASE_TIMESTAMP + 12,
            "execution_base_fee_wei": str(exec_bf),
            "reth_address": normalize_address(ROCKET_TOKEN_RETH_ADDRESS),
            "reth_code_sha256": sha256_hex(b"reth"),
            "ekubo_core_address": normalize_address(EKUBO_CORE_ADDRESS),
            "ekubo_code_sha256": sha256_hex(b"ekubo"),
            "univ4_pool_manager_address": normalize_address(UNIV4_POOL_MANAGER_ADDRESS),
            "univ4_code_sha256": sha256_hex(b"univ4"),
            "weth_address": normalize_address(WETH_ADDRESS),
            "weth_code_sha256": sha256_hex(b"weth"),
            "wsteth_address": normalize_address(WSTETH_ADDRESS),
            "wsteth_code_sha256": sha256_hex(b"wsteth"),
            "atomic_executor_address": EXEC_ADDR,
            "ekubo_direct_pool_id": EKUBO_ETH_RETH_POOL_ID,
            "wsteth_leg1_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
            "wsteth_leg2_pool_id": UNIV4_WSTETH_RETH_POOL_ID,
            "pool_disjointness_verified": True,
            "reth_eth_balance_before_injection_wei": str(bal_before),
            "exchange_rate_wad": str(exchange_rate_wad),
            "exchange_rate_source": "getExchangeRate",
            "surge_deposits_eth_wei": [str(d) for d in surges_list],
            "base_fees_wei": [str(bf) for bf in bfs_list],
            "bribe_wei": "0",
            "bribe_share_bps": 9_000,
            "sizing_grid_steps": 20,
            "min_dual_leg_reth_wei": str(10**17),
            "counterfactual_1tx_gas_estimate": cf_gas,
            "counterfactual_only": True,
        },
        "per_surge_results": per_surge_results,
        "summary": summary,
    }
    sealed = _reseal(doc)
    assert verify_dual_deep_2tx_osaka_drill_report(sealed) is True
    return sealed


def test_default_dual_2tx_parity_scope_bit_exact_backward_compatible() -> None:
    """Default parity_scope='dual_2tx' is 100% bit-exact identical to Wave 54-57 reports."""
    blk1 = BASE_BLOCK + 901
    blk2 = BASE_BLOCK + 902
    bf1 = 100_000_000
    b1 = _make_shadow_bundle(block_number=blk1, base_fee_wei=bf1)
    b2 = _make_shadow_bundle(block_number=blk2, base_fee_wei=150_000_000)

    comb_gas = 210_328 + 331_800
    exact_gross = int(b1["plan"]["dual_2tx_net_profit_wei"]) + comb_gas * bf1
    drill = _make_osaka_2tx_drill(
        fork_block_number=blk1,
        fork_block_hash=b1["block_binding"]["block_hash"],
        dual_gross_by_surge=[exact_gross // 3, (exact_gross * 2) // 3, exact_gross],
    )

    rep_omitted = aggregate_dual_deep_2tx_shadow_bundles([b1, b2], osaka_drills=[drill])
    rep_explicit = aggregate_dual_deep_2tx_shadow_bundles(
        [b1, b2], osaka_drills=[drill], parity_scope=PARITY_SCOPE_DUAL_2TX
    )
    assert DEFAULT_PARITY_SCOPE == PARITY_SCOPE_DUAL_2TX
    assert canonical_json(rep_omitted) == canonical_json(rep_explicit)
    assert rep_omitted["report_sha256"] == rep_explicit["report_sha256"]
    assert verify_dual_deep_2tx_shadow_monitor_report(rep_omitted) is True

    par = rep_omitted["osaka_anvil_parity"]
    for absent_summary_key in (
        "parity_scope",
        "all_matched_winner_agreed",
        "winner_agreement_count",
        "max_observed_selected_route_abs_diff_wei",
        "max_observed_selected_route_abs_diff_bps_of_surge",
        "max_observed_selected_route_abs_diff_bps_of_evm_profit",
    ):
        assert absent_summary_key not in par
    chk = par["matched_checks"][0]
    for absent_chk_key in (
        "evm_selected_plan",
        "winner_agreement",
        "selected_route_offline_net_profit_wei",
        "selected_route_evm_executed",
        "selected_route_within_drift_threshold",
    ):
        assert absent_chk_key not in chk

    md_omitted = render_dual_deep_2tx_shadow_monitor_markdown(rep_omitted)
    md_explicit = render_dual_deep_2tx_shadow_monitor_markdown(rep_explicit)
    assert md_omitted == md_explicit
    assert "Parity Scope:" not in md_omitted
    assert "Winner Agreed" not in md_omitted

    # Zero-drill reports: default omits selected-route keys; selected_route includes them cleanly.
    rep_no_drill_def = aggregate_dual_deep_2tx_shadow_bundles([b1])
    rep_no_drill_sel = aggregate_dual_deep_2tx_shadow_bundles(
        [b1], parity_scope=PARITY_SCOPE_SELECTED_ROUTE
    )
    assert verify_dual_deep_2tx_shadow_monitor_report(rep_no_drill_def) is True
    assert verify_dual_deep_2tx_shadow_monitor_report(rep_no_drill_sel) is True
    assert "parity_scope" not in rep_no_drill_def["osaka_anvil_parity"]
    par_sel0 = rep_no_drill_sel["osaka_anvil_parity"]
    assert par_sel0["parity_scope"] == PARITY_SCOPE_SELECTED_ROUTE
    assert par_sel0["parity_status"] == PARITY_STATUS_NOT_EVALUATED
    assert par_sel0["all_matched_within_drift_threshold"] is True
    assert par_sel0["all_matched_winner_agreed"] is True
    assert par_sel0["winner_agreement_count"] == 0
    assert par_sel0["max_observed_selected_route_abs_diff_wei"] is None
    assert par_sel0["max_observed_selected_route_abs_diff_bps_of_surge"] is None
    assert par_sel0["max_observed_selected_route_abs_diff_bps_of_evm_profit"] is None

    # Invalid parity_scope rejected fail-closed.
    for bad_scope in ("", "unknown", "SELECTED_ROUTE", None, 1, True):
        with pytest.raises(ValueError, match="parity_scope"):
            aggregate_dual_deep_2tx_shadow_bundles([b1], parity_scope=bad_scope)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="parity_scope"):
            verify_osaka_drill_for_parity_scope(drill, parity_scope=bad_scope)  # type: ignore[arg-type]


def test_selected_route_parity_ekubo_1tx_winner_including_skipped_dual_2tx() -> None:
    """At 7 ETH where Ekubo 1-tx (100B) wins and 2-tx is skipped, selected_route verifies."""
    rust_bridge = FastpathBridge()
    assert rust_bridge._eval_reth_dual_deep_2tx_fn is not None

    blk = BASE_BLOCK + 911
    surge_7 = 7 * WAD
    bf = 200_000_000  # 0.2 Gwei
    b_ek = _make_shadow_bundle(
        block_number=blk,
        base_fee_wei=bf,
        surge_deposit_eth_wei=surge_7,
        ekubo_liquidity=60_000 * WAD,
        v4_liq=2_000 * WAD,
        bridge=rust_bridge,
    )
    assert b_ek["plan"]["selected_plan"] == STRATEGY_EKUBO_DIRECT_ONLY
    assert b_ek["shadow_bundle"]["tx_count"] == 1
    assert b_ek["shadow_bundle"]["total_calldata_bytes"] == ATOMIC_EKUBO_PACKED_CALLDATA_BYTES

    sel_net = int(b_ek["plan"]["selected_net_profit_wei"])
    sel_gas = int(b_ek["shadow_bundle"]["total_estimated_gas"])
    evm_ek_gas = sel_gas - 42
    evm_ek_gross = sel_net + evm_ek_gas * bf + 500_000_000_000  # tiny 0.0005 mETH diff (<= 1 bps)

    # Genuine Osaka drill where dual_deep_sequential_2tx was skipped as unfeasible!
    drill_skipped_dual = _make_adaptive_osaka_drill(
        fork_block_number=blk,
        fork_block_hash=b_ek["block_binding"]["block_hash"],
        surges_wei=(surge_7,),
        ek_gross_by_surge=(evm_ek_gross,),
        ws_gross_by_surge=(max(1, evm_ek_gross // 2),),
        dual_gross_by_surge=(None,),
        ek_gas=evm_ek_gas,
        ws_gas=331_800,
    )
    assert drill_skipped_dual["all_surges_passed"] is True
    assert drill_skipped_dual["all_invariants_passed"] is False
    assert drill_skipped_dual["summary"]["dual_splits_executed_count"] == 0

    # Wave 54-57 dual_2tx scope STILL rejects skipped-dual drills fail-closed.
    assert (
        verify_osaka_drill_for_parity_scope(drill_skipped_dual, parity_scope=PARITY_SCOPE_DUAL_2TX)
        is False
    )
    assert (
        verify_osaka_drill_for_parity_scope(
            drill_skipped_dual, parity_scope=PARITY_SCOPE_SELECTED_ROUTE
        )
        is True
    )
    with pytest.raises(ValueError, match="failed fail-closed verification"):
        aggregate_dual_deep_2tx_shadow_bundles(
            [b_ek], osaka_drills=[drill_skipped_dual], parity_scope=PARITY_SCOPE_DUAL_2TX
        )

    rep = aggregate_dual_deep_2tx_shadow_bundles(
        [b_ek],
        osaka_drills=[drill_skipped_dual],
        parity_scope=PARITY_SCOPE_SELECTED_ROUTE,
    )
    assert verify_dual_deep_2tx_shadow_monitor_report(rep) is True
    _assert_no_floats(rep)
    _assert_locked_flags(rep)

    par = rep["osaka_anvil_parity"]
    assert par["parity_scope"] == PARITY_SCOPE_SELECTED_ROUTE
    assert par["parity_status"] == PARITY_STATUS_VERIFIED
    assert par["all_matched_within_drift_threshold"] is True
    assert par["all_matched_winner_agreed"] is True
    assert par["winner_agreement_count"] == 1
    assert par["max_observed_selected_route_abs_diff_wei"] == 500_000_000_000
    assert par["max_observed_selected_route_abs_diff_bps_of_surge"] <= 1

    chk = par["matched_checks"][0]
    assert chk["offline_selected_plan"] == STRATEGY_EKUBO_DIRECT_ONLY
    assert chk["evm_selected_plan"] == STRATEGY_EKUBO_DIRECT_ONLY
    assert chk["winner_agreement"] is True
    assert chk["evm_dual_2tx_executed"] is False
    assert chk["selected_route_offline_net_profit_wei"] == sel_net
    assert chk["selected_route_offline_gas"] == sel_gas
    assert chk["selected_route_offline_calldata_bytes"] == 100
    assert chk["selected_route_evm_executed"] is True
    assert chk["selected_route_evm_gross_profit_wei"] == evm_ek_gross
    assert chk["selected_route_evm_gas_used"] == evm_ek_gas
    assert chk["selected_route_evm_net_profit_wei"] == evm_ek_gross - evm_ek_gas * bf
    assert chk["selected_route_net_profit_diff_wei"] == -500_000_000_000
    assert chk["selected_route_abs_diff_wei"] == 500_000_000_000
    assert chk["selected_route_gas_diff"] == 42
    assert chk["selected_route_within_drift_threshold"] is True

    md = render_dual_deep_2tx_shadow_monitor_markdown(rep)
    assert "Parity Scope: `selected_route`" in md
    assert "Winner Agreement: `1/1` (`all_matched_winner_agreed=True`)" in md
    assert "`ekubo_direct_only`" in md
    assert "`100 B`" in md
    assert "`+42`" in md


def test_selected_route_parity_wsteth_1tx_dual_2tx_none_profitable_and_tie_break() -> None:
    """selected_route handles wsteth 1-tx (164B), dual 2-tx (264B), none_profitable & tie-break."""
    # 1. wsteth_two_hop_only (164 B, 1-tx winner)
    blk_ws = BASE_BLOCK + 921
    surge_7 = 7 * WAD
    bf = 200_000_000
    b_ws = _make_shadow_bundle(
        block_number=blk_ws,
        base_fee_wei=bf,
        surge_deposit_eth_wei=surge_7,
        ekubo_liquidity=5 * WAD,
        v4_liq=120_000 * WAD,
    )
    assert b_ws["plan"]["selected_plan"] == STRATEGY_WSTETH_TWO_HOP_ONLY
    assert b_ws["shadow_bundle"]["total_calldata_bytes"] == 164
    ws_off_net = int(b_ws["plan"]["selected_net_profit_wei"])
    ws_off_gas = int(b_ws["shadow_bundle"]["total_estimated_gas"])
    evm_ws_gas = ws_off_gas + 15
    evm_ws_gross = ws_off_net + evm_ws_gas * bf
    drill_ws = _make_adaptive_osaka_drill(
        fork_block_number=blk_ws,
        fork_block_hash=b_ws["block_binding"]["block_hash"],
        surges_wei=(surge_7,),
        ek_gross_by_surge=(max(1, evm_ws_gross // 4),),
        ws_gross_by_surge=(evm_ws_gross,),
        dual_gross_by_surge=(None,),
        ek_gas=210_328,
        ws_gas=evm_ws_gas,
    )
    rep_ws = aggregate_dual_deep_2tx_shadow_bundles(
        [b_ws], osaka_drills=[drill_ws], parity_scope=PARITY_SCOPE_SELECTED_ROUTE
    )
    assert verify_dual_deep_2tx_shadow_monitor_report(rep_ws) is True
    chk_ws = rep_ws["osaka_anvil_parity"]["matched_checks"][0]
    assert rep_ws["osaka_anvil_parity"]["parity_status"] == PARITY_STATUS_VERIFIED
    assert chk_ws["evm_selected_plan"] == STRATEGY_WSTETH_TWO_HOP_ONLY
    assert chk_ws["winner_agreement"] is True
    assert chk_ws["selected_route_offline_calldata_bytes"] == 164
    assert chk_ws["selected_route_evm_gas_used"] == evm_ws_gas
    assert chk_ws["selected_route_gas_diff"] == -15
    assert chk_ws["selected_route_abs_diff_wei"] == 0
    assert chk_ws["selected_route_within_drift_threshold"] is True

    # 2. dual_deep_sequential_2tx (264 B, 2-tx winner)
    blk_du = BASE_BLOCK + 922
    b_du = _make_shadow_bundle(block_number=blk_du, base_fee_wei=100_000_000)
    assert b_du["plan"]["selected_plan"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    du_off_net = int(b_du["plan"]["selected_net_profit_wei"])
    du_gas = 210_328 + 331_800
    du_gross = du_off_net + du_gas * 100_000_000
    drill_du = _make_adaptive_osaka_drill(
        fork_block_number=blk_du,
        fork_block_hash=b_du["block_binding"]["block_hash"],
        surges_wei=(SURGE_72_WEI,),
        ek_gross_by_surge=(max(1, (du_gross * 85) // 100),),
        ws_gross_by_surge=(max(1, (du_gross * 88) // 100),),
        dual_gross_by_surge=(du_gross,),
    )
    rep_du = aggregate_dual_deep_2tx_shadow_bundles(
        [b_du], osaka_drills=[drill_du], parity_scope=PARITY_SCOPE_SELECTED_ROUTE
    )
    assert verify_dual_deep_2tx_shadow_monitor_report(rep_du) is True
    chk_du = rep_du["osaka_anvil_parity"]["matched_checks"][0]
    assert rep_du["osaka_anvil_parity"]["parity_status"] == PARITY_STATUS_VERIFIED
    assert chk_du["evm_selected_plan"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    assert chk_du["winner_agreement"] is True
    assert chk_du["selected_route_offline_calldata_bytes"] == 264
    assert chk_du["selected_route_evm_executed"] is True
    assert chk_du["selected_route_evm_gross_profit_wei"] == chk_du["evm_gross_profit_wei"]
    assert chk_du["selected_route_evm_gas_used"] == chk_du["evm_combined_gas_used"]
    assert chk_du["selected_route_evm_net_profit_wei"] == chk_du["evm_net_profit_wei"]
    assert chk_du["selected_route_abs_diff_wei"] == 0

    # 3. none_profitable (0 B, high base fee makes every executed strategy net <= 0)
    blk_np = BASE_BLOCK + 923
    huge_bf = 50_000 * 10**9  # 50,000 Gwei -> gas cost ~10 ETH > spread on 7 ETH
    b_np = _make_shadow_bundle(
        block_number=blk_np,
        base_fee_wei=huge_bf,
        surge_deposit_eth_wei=surge_7,
    )
    assert b_np["plan"]["selected_plan"] == WINNER_NONE_PROFITABLE
    drill_np = _make_adaptive_osaka_drill(
        fork_block_number=blk_np,
        fork_block_hash=b_np["block_binding"]["block_hash"],
        surges_wei=(surge_7,),
        ek_gross_by_surge=(100 * 10**15,),
        ws_gross_by_surge=(90 * 10**15,),
        dual_gross_by_surge=(110 * 10**15,),
    )
    rep_np = aggregate_dual_deep_2tx_shadow_bundles(
        [b_np], osaka_drills=[drill_np], parity_scope=PARITY_SCOPE_SELECTED_ROUTE
    )
    assert verify_dual_deep_2tx_shadow_monitor_report(rep_np) is True
    chk_np = rep_np["osaka_anvil_parity"]["matched_checks"][0]
    assert rep_np["osaka_anvil_parity"]["parity_status"] == PARITY_STATUS_VERIFIED
    assert chk_np["evm_selected_plan"] == WINNER_NONE_PROFITABLE
    assert chk_np["winner_agreement"] is True
    assert chk_np["selected_route_offline_calldata_bytes"] == 0
    assert chk_np["selected_route_evm_executed"] is False
    assert chk_np["selected_route_evm_gross_profit_wei"] == 0
    assert chk_np["selected_route_evm_gas_used"] == 0
    assert chk_np["selected_route_evm_net_profit_wei"] == 0
    assert chk_np["selected_route_abs_diff_wei"] == 0
    assert chk_np["selected_route_abs_diff_bps_of_evm_profit"] is None
    assert chk_np["selected_route_within_drift_threshold"] is True
    assert (
        rep_np["osaka_anvil_parity"]["max_observed_selected_route_abs_diff_bps_of_evm_profit"]
        is None
    )

    # 4. Exact deterministic tie-break rank: ekubo > wsteth > dual_2tx on equal EVM net profit.
    target_net = 100 * 10**15
    ek_tie_gross = target_net + 210_328 * bf
    ws_tie_gross = target_net + 331_800 * bf
    du_tie_gross = target_net + (210_328 + 331_800) * bf

    # Tie: ekubo == wsteth == dual_2tx -> ekubo_direct_only wins
    drill_tie_all = _make_adaptive_osaka_drill(
        fork_block_number=blk_ws,
        fork_block_hash=b_ws["block_binding"]["block_hash"],
        surges_wei=(surge_7,),
        ek_gross_by_surge=(ek_tie_gross,),
        ws_gross_by_surge=(ws_tie_gross,),
        dual_gross_by_surge=(du_tie_gross,),
    )
    rep_tie_all = aggregate_dual_deep_2tx_shadow_bundles(
        [b_ws], osaka_drills=[drill_tie_all], parity_scope=PARITY_SCOPE_SELECTED_ROUTE
    )
    assert (
        rep_tie_all["osaka_anvil_parity"]["matched_checks"][0]["evm_selected_plan"]
        == STRATEGY_EKUBO_DIRECT_ONLY
    )

    # Tie: wsteth == dual_2tx (> ekubo) -> wsteth_two_hop_only wins
    drill_tie_ws_du = _make_adaptive_osaka_drill(
        fork_block_number=blk_ws,
        fork_block_hash=b_ws["block_binding"]["block_hash"],
        surges_wei=(surge_7,),
        ek_gross_by_surge=(ek_tie_gross - 1,),
        ws_gross_by_surge=(ws_tie_gross,),
        dual_gross_by_surge=(du_tie_gross,),
    )
    rep_tie_ws_du = aggregate_dual_deep_2tx_shadow_bundles(
        [b_ws], osaka_drills=[drill_tie_ws_du], parity_scope=PARITY_SCOPE_SELECTED_ROUTE
    )
    assert (
        rep_tie_ws_du["osaka_anvil_parity"]["matched_checks"][0]["evm_selected_plan"]
        == STRATEGY_WSTETH_TWO_HOP_ONLY
    )


def test_selected_route_parity_winner_disagreement_drift_and_drill_invariant_guards() -> None:
    """Winner disagreement forces drift_threshold_exceeded even when route profit is exact."""
    blk1 = BASE_BLOCK + 931
    blk2 = BASE_BLOCK + 932
    surge_7 = 7 * WAD
    bf = 200_000_000

    b1 = _make_shadow_bundle(
        block_number=blk1,
        base_fee_wei=bf,
        surge_deposit_eth_wei=surge_7,
        ekubo_liquidity=60_000 * WAD,
        v4_liq=2_000 * WAD,
    )
    b2 = _make_shadow_bundle(
        block_number=blk2,
        base_fee_wei=bf,
        surge_deposit_eth_wei=surge_7,
        ekubo_liquidity=60_000 * WAD,
        v4_liq=2_000 * WAD,
    )
    assert b1["plan"]["selected_plan"] == STRATEGY_EKUBO_DIRECT_ONLY
    assert b2["plan"]["selected_plan"] == STRATEGY_EKUBO_DIRECT_ONLY

    ek_net_1 = int(b1["plan"]["selected_net_profit_wei"])
    ek_gas_1 = int(b1["shadow_bundle"]["total_estimated_gas"])
    ek_gross_1 = ek_net_1 + ek_gas_1 * bf

    # Disagreement: Ekubo net profit matches offline EXACTLY (0 wei diff), but EVM wstETH is higher!
    drill_disagree = _make_adaptive_osaka_drill(
        fork_block_number=blk1,
        fork_block_hash=b1["block_binding"]["block_hash"],
        surges_wei=(surge_7,),
        ek_gross_by_surge=(ek_gross_1,),
        ws_gross_by_surge=(ek_gross_1 + 50 * 10**15,),
        dual_gross_by_surge=(None,),
        ek_gas=ek_gas_1,
        ws_gas=331_800,
    )
    rep_dis = aggregate_dual_deep_2tx_shadow_bundles(
        [b1], osaka_drills=[drill_disagree], parity_scope=PARITY_SCOPE_SELECTED_ROUTE
    )
    assert verify_dual_deep_2tx_shadow_monitor_report(rep_dis) is True
    par_dis = rep_dis["osaka_anvil_parity"]
    chk_dis = par_dis["matched_checks"][0]
    assert chk_dis["offline_selected_plan"] == STRATEGY_EKUBO_DIRECT_ONLY
    assert chk_dis["evm_selected_plan"] == STRATEGY_WSTETH_TWO_HOP_ONLY
    assert chk_dis["winner_agreement"] is False
    assert chk_dis["selected_route_abs_diff_wei"] == 0
    assert chk_dis["selected_route_within_drift_threshold"] is True
    assert par_dis["all_matched_winner_agreed"] is False
    assert par_dis["winner_agreement_count"] == 0
    assert par_dis["all_matched_within_drift_threshold"] is False
    assert par_dis["parity_status"] == PARITY_STATUS_EXCEEDED

    # Multi-block mixed: block 1 agrees + exact, block 2 disagrees (EVM picks dual_2tx)
    ek_net_2 = int(b2["plan"]["selected_net_profit_wei"])
    ek_gas_2 = int(b2["shadow_bundle"]["total_estimated_gas"])
    ek_gross_2 = ek_net_2 + ek_gas_2 * bf
    drill_ok_1 = _make_adaptive_osaka_drill(
        fork_block_number=blk1,
        fork_block_hash=b1["block_binding"]["block_hash"],
        surges_wei=(surge_7,),
        ek_gross_by_surge=(ek_gross_1,),
        ws_gross_by_surge=(max(1, ek_gross_1 // 2),),
        dual_gross_by_surge=(None,),
        ek_gas=ek_gas_1,
    )
    drill_du_wins_2 = _make_adaptive_osaka_drill(
        fork_block_number=blk2,
        fork_block_hash=b2["block_binding"]["block_hash"],
        surges_wei=(surge_7,),
        ek_gross_by_surge=(ek_gross_2,),
        ws_gross_by_surge=(max(1, ek_gross_2 // 2),),
        dual_gross_by_surge=(ek_gross_2 + 100 * 10**15,),
        ek_gas=ek_gas_2,
    )
    rep_mix = aggregate_dual_deep_2tx_shadow_bundles(
        [b1, b2],
        osaka_drills=[drill_ok_1, drill_du_wins_2],
        parity_scope=PARITY_SCOPE_SELECTED_ROUTE,
    )
    assert verify_dual_deep_2tx_shadow_monitor_report(rep_mix) is True
    par_mix = rep_mix["osaka_anvil_parity"]
    assert par_mix["matched_block_count"] == 2
    assert par_mix["winner_agreement_count"] == 1
    assert par_mix["all_matched_winner_agreed"] is False
    assert par_mix["parity_status"] == PARITY_STATUS_EXCEEDED

    # External incumbent offline -> winner_agreement False, selected_route_evm_executed False
    b_ext = _make_shadow_bundle(
        block_number=BASE_BLOCK + 933,
        base_fee_wei=bf,
        surge_deposit_eth_wei=surge_7,
        single_tx_best_net_profit_wei=5 * WAD,
    )
    drill_ext = _make_adaptive_osaka_drill(
        fork_block_number=BASE_BLOCK + 933,
        fork_block_hash=b_ext["block_binding"]["block_hash"],
        surges_wei=(surge_7,),
        ek_gross_by_surge=(ek_gross_1,),
        ws_gross_by_surge=(max(1, ek_gross_1 // 2),),
        dual_gross_by_surge=(None,),
    )
    rep_ext = aggregate_dual_deep_2tx_shadow_bundles(
        [b_ext], osaka_drills=[drill_ext], parity_scope=PARITY_SCOPE_SELECTED_ROUTE
    )
    assert verify_dual_deep_2tx_shadow_monitor_report(rep_ext) is True
    chk_ext = rep_ext["osaka_anvil_parity"]["matched_checks"][0]
    assert chk_ext["winner_agreement"] is False
    assert chk_ext["selected_route_evm_executed"] is False
    assert chk_ext["selected_route_evm_net_profit_wei"] == 0
    assert rep_ext["osaka_anvil_parity"]["parity_status"] == PARITY_STATUS_EXCEEDED

    # Drill with NO strategy executed (all_surges_passed=False) is rejected under selected_route!
    drill_none_exec = _make_adaptive_osaka_drill(
        fork_block_number=blk1,
        fork_block_hash=b1["block_binding"]["block_hash"],
        surges_wei=(surge_7,),
        ek_gross_by_surge=(None,),
        ws_gross_by_surge=(None,),
        dual_gross_by_surge=(None,),
    )
    assert drill_none_exec["all_surges_passed"] is False
    assert (
        verify_osaka_drill_for_parity_scope(
            drill_none_exec, parity_scope=PARITY_SCOPE_SELECTED_ROUTE
        )
        is False
    )
    with pytest.raises(ValueError, match="failed fail-closed verification"):
        aggregate_dual_deep_2tx_shadow_bundles(
            [b1], osaka_drills=[drill_none_exec], parity_scope=PARITY_SCOPE_SELECTED_ROUTE
        )


def test_selected_route_parity_tamper_matrix() -> None:
    """35-case tamper matrix covering selected_route keys, mixed keys, winner agreement, math."""
    blk1 = BASE_BLOCK + 941
    blk2 = BASE_BLOCK + 942
    surge_7 = 7 * WAD
    bf = 200_000_000

    b1 = _make_shadow_bundle(
        block_number=blk1,
        base_fee_wei=bf,
        surge_deposit_eth_wei=surge_7,
        ekubo_liquidity=60_000 * WAD,
        v4_liq=2_000 * WAD,
    )
    b2 = _make_shadow_bundle(
        block_number=blk2,
        base_fee_wei=bf,
        surge_deposit_eth_wei=surge_7,
        ekubo_liquidity=60_000 * WAD,
        v4_liq=2_000 * WAD,
    )
    ek_net = int(b1["plan"]["selected_net_profit_wei"])
    ek_gas = int(b1["shadow_bundle"]["total_estimated_gas"])
    ek_gross = (
        ek_net + ek_gas * bf + 100_000_000_000
    )  # non-zero tiny diff so bps_of_evm_profit >= 1

    drill_1 = _make_adaptive_osaka_drill(
        fork_block_number=blk1,
        fork_block_hash=b1["block_binding"]["block_hash"],
        surges_wei=(surge_7,),
        ek_gross_by_surge=(ek_gross,),
        ws_gross_by_surge=(max(1, ek_gross // 2),),
        dual_gross_by_surge=(None,),
        ek_gas=ek_gas,
    )
    drill_2 = _make_adaptive_osaka_drill(
        fork_block_number=blk2,
        fork_block_hash=b2["block_binding"]["block_hash"],
        surges_wei=(surge_7,),
        ek_gross_by_surge=(ek_gross,),
        ws_gross_by_surge=(max(1, ek_gross // 2),),
        dual_gross_by_surge=(None,),
        ek_gas=ek_gas,
    )
    drill_disagree = _make_adaptive_osaka_drill(
        fork_block_number=blk1,
        fork_block_hash=b1["block_binding"]["block_hash"],
        surges_wei=(surge_7,),
        ek_gross_by_surge=(ek_net + ek_gas * bf,),
        ws_gross_by_surge=(ek_net + ek_gas * bf + 50 * 10**15,),
        dual_gross_by_surge=(None,),
        ek_gas=ek_gas,
    )

    clean_sel = aggregate_dual_deep_2tx_shadow_bundles(
        [b1, b2], osaka_drills=[drill_1, drill_2], parity_scope=PARITY_SCOPE_SELECTED_ROUTE
    )
    clean_dis = aggregate_dual_deep_2tx_shadow_bundles(
        [b1], osaka_drills=[drill_disagree], parity_scope=PARITY_SCOPE_SELECTED_ROUTE
    )
    clean_sel_0 = aggregate_dual_deep_2tx_shadow_bundles(
        [b1], parity_scope=PARITY_SCOPE_SELECTED_ROUTE
    )

    # Also build a clean default dual_2tx report and a dual_2tx-winning selected_route report
    b_du = _make_shadow_bundle(block_number=BASE_BLOCK + 943, base_fee_wei=100_000_000)
    du_gas = 210_328 + 331_800
    du_gross = int(b_du["plan"]["dual_2tx_net_profit_wei"]) + du_gas * 100_000_000
    drill_du = _make_adaptive_osaka_drill(
        fork_block_number=BASE_BLOCK + 943,
        fork_block_hash=b_du["block_binding"]["block_hash"],
        surges_wei=(SURGE_72_WEI,),
        ek_gross_by_surge=(max(1, (du_gross * 85) // 100),),
        ws_gross_by_surge=(max(1, (du_gross * 88) // 100),),
        dual_gross_by_surge=(du_gross,),
    )
    clean_def = aggregate_dual_deep_2tx_shadow_bundles([b_du], osaka_drills=[drill_du])
    clean_sel_du = aggregate_dual_deep_2tx_shadow_bundles(
        [b_du], osaka_drills=[drill_du], parity_scope=PARITY_SCOPE_SELECTED_ROUTE
    )

    # High-base-fee none_profitable selected_route report
    b_np = _make_shadow_bundle(
        block_number=BASE_BLOCK + 944, base_fee_wei=50_000 * 10**9, surge_deposit_eth_wei=surge_7
    )
    drill_np = _make_adaptive_osaka_drill(
        fork_block_number=BASE_BLOCK + 944,
        fork_block_hash=b_np["block_binding"]["block_hash"],
        surges_wei=(surge_7,),
        ek_gross_by_surge=(100 * 10**15,),
        ws_gross_by_surge=(90 * 10**15,),
        dual_gross_by_surge=(110 * 10**15,),
    )
    clean_sel_np = aggregate_dual_deep_2tx_shadow_bundles(
        [b_np], osaka_drills=[drill_np], parity_scope=PARITY_SCOPE_SELECTED_ROUTE
    )

    for ok_rep in (clean_sel, clean_dis, clean_sel_0, clean_def, clean_sel_du, clean_sel_np):
        assert verify_dual_deep_2tx_shadow_monitor_report(ok_rep) is True

    tamper_cases: list[tuple[str, dict[str, Any]]] = []

    # 1. Invalid parity_scope string in selected_route summary
    t1 = copy.deepcopy(clean_sel)
    t1["osaka_anvil_parity"]["parity_scope"] = "unknown_scope"
    tamper_cases.append(("invalid_parity_scope_str", _reseal(t1)))

    # 2. parity_scope="dual_2tx" WITH selected_route extra keys
    t2 = copy.deepcopy(clean_sel)
    t2["osaka_anvil_parity"]["parity_scope"] = PARITY_SCOPE_DUAL_2TX
    tamper_cases.append(("dual_2tx_scope_with_selected_route_keys", _reseal(t2)))

    # 3. parity_scope="dual_2tx" injected alone into default report
    t3 = copy.deepcopy(clean_def)
    t3["osaka_anvil_parity"]["parity_scope"] = PARITY_SCOPE_DUAL_2TX
    tamper_cases.append(("default_report_with_extra_parity_scope", _reseal(t3)))

    # 4. Partial selected_route summary keys (missing all_matched_winner_agreed)
    t4 = copy.deepcopy(clean_sel)
    del t4["osaka_anvil_parity"]["all_matched_winner_agreed"]
    tamper_cases.append(("missing_all_matched_winner_agreed", _reseal(t4)))

    # 5. Partial selected_route summary keys (missing max_observed_selected_route_abs_diff_wei)
    t5 = copy.deepcopy(clean_sel)
    del t5["osaka_anvil_parity"]["max_observed_selected_route_abs_diff_wei"]
    tamper_cases.append(("missing_max_selected_route_abs_diff_wei", _reseal(t5)))

    # 6. Mixed keys: default summary with selected_route check
    t6 = copy.deepcopy(clean_def)
    t6["osaka_anvil_parity"]["matched_checks"][0] = copy.deepcopy(
        clean_sel_du["osaka_anvil_parity"]["matched_checks"][0]
    )
    tamper_cases.append(("default_summary_with_selected_route_check", _reseal(t6)))

    # 7. Mixed keys: selected_route summary with default check
    t7 = copy.deepcopy(clean_sel_du)
    t7["osaka_anvil_parity"]["matched_checks"][0] = copy.deepcopy(
        clean_def["osaka_anvil_parity"]["matched_checks"][0]
    )
    tamper_cases.append(("selected_route_summary_with_default_check", _reseal(t7)))

    # 8. Mixed keys across two matched checks in one selected_route report
    t8 = copy.deepcopy(clean_sel)
    for k in (
        "evm_selected_plan",
        "winner_agreement",
        "selected_route_offline_net_profit_wei",
        "selected_route_offline_gas",
        "selected_route_offline_calldata_bytes",
        "selected_route_evm_executed",
        "selected_route_evm_gross_profit_wei",
        "selected_route_evm_gas_used",
        "selected_route_evm_net_profit_wei",
        "selected_route_net_profit_diff_wei",
        "selected_route_abs_diff_wei",
        "selected_route_abs_diff_bps_of_surge",
        "selected_route_abs_diff_bps_of_evm_profit",
        "selected_route_gas_diff",
        "selected_route_within_drift_threshold",
    ):
        del t8["osaka_anvil_parity"]["matched_checks"][1][k]
    tamper_cases.append(("mixed_check_keys_across_blocks", _reseal(t8)))

    # 9. Raw drill strategy name ("ekubo_direct_only_1tx") in evm_selected_plan
    t9 = copy.deepcopy(clean_sel)
    t9["osaka_anvil_parity"]["matched_checks"][0]["evm_selected_plan"] = STRATEGY_EKUBO_DIRECT_1TX
    tamper_cases.append(("raw_drill_name_in_evm_selected_plan", _reseal(t9)))

    # 10. Forged winner_agreement flipped True -> False when plans match
    t10 = copy.deepcopy(clean_sel)
    t10["osaka_anvil_parity"]["matched_checks"][0]["winner_agreement"] = False
    t10["osaka_anvil_parity"]["winner_agreement_count"] = 1
    t10["osaka_anvil_parity"]["all_matched_winner_agreed"] = False
    t10["osaka_anvil_parity"]["all_matched_within_drift_threshold"] = False
    t10["osaka_anvil_parity"]["parity_status"] = PARITY_STATUS_EXCEEDED
    tamper_cases.append(("forged_winner_agreement_false_on_match", _reseal(t10)))

    # 11. Forged winner_agreement flipped False -> True when plans disagree
    t11 = copy.deepcopy(clean_dis)
    t11["osaka_anvil_parity"]["matched_checks"][0]["winner_agreement"] = True
    t11["osaka_anvil_parity"]["winner_agreement_count"] = 1
    t11["osaka_anvil_parity"]["all_matched_winner_agreed"] = True
    t11["osaka_anvil_parity"]["all_matched_within_drift_threshold"] = True
    t11["osaka_anvil_parity"]["parity_status"] = PARITY_STATUS_VERIFIED
    tamper_cases.append(("forged_winner_agreement_true_on_mismatch", _reseal(t11)))

    # 12. Forged selected_route_offline_net_profit_wei mismatching sample
    t12 = copy.deepcopy(clean_sel)
    t12["osaka_anvil_parity"]["matched_checks"][0]["selected_route_offline_net_profit_wei"] += 1
    tamper_cases.append(("forged_selected_route_offline_net_profit", _reseal(t12)))

    # 13. Forged selected_route_offline_gas mismatching sample
    t13 = copy.deepcopy(clean_sel)
    t13["osaka_anvil_parity"]["matched_checks"][0]["selected_route_offline_gas"] += 10
    t13["osaka_anvil_parity"]["matched_checks"][0]["selected_route_gas_diff"] += 10
    tamper_cases.append(("forged_selected_route_offline_gas", _reseal(t13)))

    # 14. Forged selected_route_offline_calldata_bytes (264 instead of 100)
    t14 = copy.deepcopy(clean_sel)
    t14["osaka_anvil_parity"]["matched_checks"][0]["selected_route_offline_calldata_bytes"] = 264
    tamper_cases.append(("forged_selected_route_calldata_bytes", _reseal(t14)))

    # 15. Forged selected_route_evm_executed=False with nonzero gross/gas
    t15 = copy.deepcopy(clean_dis)
    t15["osaka_anvil_parity"]["matched_checks"][0]["selected_route_evm_executed"] = False
    tamper_cases.append(("forged_unexecuted_with_nonzero_gross_gas", _reseal(t15)))

    # 16. Forged selected_route_evm_net_profit_wei != gross - gas * bf
    t16 = copy.deepcopy(clean_sel)
    t16["osaka_anvil_parity"]["matched_checks"][0]["selected_route_evm_net_profit_wei"] += 1
    tamper_cases.append(("forged_selected_route_evm_net_profit", _reseal(t16)))

    # 17. Forged selected_route_net_profit_diff_wei
    t17 = copy.deepcopy(clean_sel)
    t17["osaka_anvil_parity"]["matched_checks"][0]["selected_route_net_profit_diff_wei"] = 0
    tamper_cases.append(("forged_selected_route_net_profit_diff", _reseal(t17)))

    # 18. Forged selected_route_abs_diff_wei
    t18 = copy.deepcopy(clean_sel)
    t18["osaka_anvil_parity"]["matched_checks"][0]["selected_route_abs_diff_wei"] = 0
    tamper_cases.append(("forged_selected_route_abs_diff_wei", _reseal(t18)))

    # 19. Forged selected_route_abs_diff_bps_of_surge off-by-1
    t19 = copy.deepcopy(clean_sel)
    t19["osaka_anvil_parity"]["matched_checks"][0]["selected_route_abs_diff_bps_of_surge"] += 1
    t19["osaka_anvil_parity"]["max_observed_selected_route_abs_diff_bps_of_surge"] += 1
    tamper_cases.append(("forged_selected_route_bps_of_surge", _reseal(t19)))

    # 20. Forged selected_route_abs_diff_bps_of_evm_profit (wrong int & bool True)
    t20 = copy.deepcopy(clean_sel)
    t20["osaka_anvil_parity"]["matched_checks"][0]["selected_route_abs_diff_bps_of_evm_profit"] += 1
    t20["osaka_anvil_parity"]["max_observed_selected_route_abs_diff_bps_of_evm_profit"] += 1
    tamper_cases.append(("forged_selected_route_bps_of_evm_profit", _reseal(t20)))

    t21 = copy.deepcopy(clean_sel)
    t21["osaka_anvil_parity"]["matched_checks"][0]["selected_route_abs_diff_bps_of_evm_profit"] = (
        True
    )
    tamper_cases.append(("bool_in_selected_route_bps_of_evm_profit", _reseal(t21)))

    # 22. Forged selected_route_gas_diff
    t22 = copy.deepcopy(clean_sel)
    t22["osaka_anvil_parity"]["matched_checks"][0]["selected_route_gas_diff"] += 5
    tamper_cases.append(("forged_selected_route_gas_diff", _reseal(t22)))

    # 23. Forged selected_route_within_drift_threshold flipped True -> False
    t23 = copy.deepcopy(clean_sel)
    t23["osaka_anvil_parity"]["matched_checks"][0]["selected_route_within_drift_threshold"] = False
    t23["osaka_anvil_parity"]["all_matched_within_drift_threshold"] = False
    t23["osaka_anvil_parity"]["parity_status"] = PARITY_STATUS_EXCEEDED
    tamper_cases.append(("forged_selected_route_within_threshold", _reseal(t23)))

    # 24. Forged all_matched_winner_agreed=True when winner disagreed
    t24 = copy.deepcopy(clean_dis)
    t24["osaka_anvil_parity"]["all_matched_winner_agreed"] = True
    tamper_cases.append(("forged_all_matched_winner_agreed_true", _reseal(t24)))

    # 25. Forged winner_agreement_count off-by-1 and bool True
    t25 = copy.deepcopy(clean_sel)
    t25["osaka_anvil_parity"]["winner_agreement_count"] = 1
    tamper_cases.append(("forged_winner_agreement_count_off_by_1", _reseal(t25)))

    t26 = copy.deepcopy(clean_dis)
    t26["osaka_anvil_parity"]["winner_agreement_count"] = False
    tamper_cases.append(("bool_in_winner_agreement_count", _reseal(t26)))

    # 27. Forged parity_status="verified_within_threshold" when winner disagreed (drift was 0!)
    t27 = copy.deepcopy(clean_dis)
    t27["osaka_anvil_parity"]["all_matched_within_drift_threshold"] = True
    t27["osaka_anvil_parity"]["parity_status"] = PARITY_STATUS_VERIFIED
    tamper_cases.append(("forged_verified_status_on_winner_disagreement", _reseal(t27)))

    # 28. Forged max_observed_selected_route_abs_diff_wei mismatch
    t28 = copy.deepcopy(clean_sel)
    t28["osaka_anvil_parity"]["max_observed_selected_route_abs_diff_wei"] += 1
    tamper_cases.append(("forged_max_selected_route_abs_diff_wei", _reseal(t28)))

    # 29. Forged selected_route_evm_gross_profit_wei disagreeing with evm_gross_profit_wei on 2-tx
    t29 = copy.deepcopy(clean_sel_du)
    t29["osaka_anvil_parity"]["matched_checks"][0]["selected_route_evm_gross_profit_wei"] += 1
    t29["osaka_anvil_parity"]["matched_checks"][0]["selected_route_evm_net_profit_wei"] += 1
    t29["osaka_anvil_parity"]["matched_checks"][0]["selected_route_net_profit_diff_wei"] -= 1
    t29["osaka_anvil_parity"]["matched_checks"][0]["selected_route_abs_diff_wei"] = 1
    t29["osaka_anvil_parity"]["matched_checks"][0]["selected_route_abs_diff_bps_of_surge"] = 1
    t29["osaka_anvil_parity"]["matched_checks"][0]["selected_route_abs_diff_bps_of_evm_profit"] = 1
    t29["osaka_anvil_parity"]["max_observed_selected_route_abs_diff_wei"] = 1
    t29["osaka_anvil_parity"]["max_observed_selected_route_abs_diff_bps_of_surge"] = 1
    t29["osaka_anvil_parity"]["max_observed_selected_route_abs_diff_bps_of_evm_profit"] = 1
    tamper_cases.append(("forged_2tx_selected_route_evm_gross_mismatch", _reseal(t29)))

    # 30. Forged evm_selected_plan="dual_deep_sequential_2tx" when evm_dual_2tx_executed=False
    t30 = copy.deepcopy(clean_dis)
    t30["osaka_anvil_parity"]["matched_checks"][0]["evm_selected_plan"] = (
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    )
    tamper_cases.append(("forged_dual_2tx_evm_winner_when_unexecuted", _reseal(t30)))

    # 31. Forged evm_selected_plan="none_profitable" when evm_dual_2tx_executed=True & evm_net > 0
    t31 = copy.deepcopy(clean_sel_du)
    t31["osaka_anvil_parity"]["matched_checks"][0]["evm_selected_plan"] = WINNER_NONE_PROFITABLE
    t31["osaka_anvil_parity"]["matched_checks"][0]["winner_agreement"] = False
    t31["osaka_anvil_parity"]["winner_agreement_count"] = 0
    t31["osaka_anvil_parity"]["all_matched_winner_agreed"] = False
    t31["osaka_anvil_parity"]["all_matched_within_drift_threshold"] = False
    t31["osaka_anvil_parity"]["parity_status"] = PARITY_STATUS_EXCEEDED
    tamper_cases.append(("forged_none_profitable_when_dual_2tx_profitable", _reseal(t31)))

    # 32. Forged selected_route_evm_executed=True when offline_selected_plan="none_profitable"
    t32 = copy.deepcopy(clean_sel_np)
    t32["osaka_anvil_parity"]["matched_checks"][0]["selected_route_evm_executed"] = True
    tamper_cases.append(("forged_evm_executed_true_on_none_profitable", _reseal(t32)))

    # 33. Forged selected_route_evm_gas_used < MIN_TX_GAS on executed 1-tx Ekubo route
    t33 = copy.deepcopy(clean_sel)
    low_gas = MIN_TX_GAS - 1
    chk33 = t33["osaka_anvil_parity"]["matched_checks"][0]
    chk33["selected_route_evm_gas_used"] = low_gas
    chk33["selected_route_evm_gross_profit_wei"] = (
        chk33["selected_route_evm_net_profit_wei"] + low_gas * bf
    )
    chk33["selected_route_gas_diff"] = chk33["selected_route_offline_gas"] - low_gas
    tamper_cases.append(("forged_sub_min_tx_gas_on_1tx_selected_route", _reseal(t33)))

    # 34. Forged 0-matched-blocks selected_route summary with wrong winner_agreement_count / max
    t34 = copy.deepcopy(clean_sel_0)
    t34["osaka_anvil_parity"]["winner_agreement_count"] = 1
    tamper_cases.append(("forged_zero_match_winner_agreement_count", _reseal(t34)))

    # 35. Float injected into selected_route_abs_diff_wei
    t35 = copy.deepcopy(clean_sel)
    t35["osaka_anvil_parity"]["matched_checks"][0]["selected_route_abs_diff_wei"] = 1.0
    tamper_cases.append(("float_in_selected_route_abs_diff_wei", _reseal(t35)))

    assert len(tamper_cases) >= 34
    for name, mutated in tamper_cases:
        assert verify_dual_deep_2tx_shadow_monitor_report(mutated) is False, (
            f"selected_route tamper case {name!r} unexpectedly passed verification"
        )


# ---------------------------------------------------------------------------
# 9. Wave 59 min_dual_leg_reth_wei floor: 4-combo compat, 7 ETH fix & tamper matrix
# ---------------------------------------------------------------------------


def test_min_dual_leg_floor_monitor_zero_compat_all_4_combos_and_7eth_winner_agreement() -> None:
    """Monitor omits min_dual_leg_reth_wei at 0, accepts all 4 combos, and resolves 7 ETH parity."""
    rust_bridge = FastpathBridge()
    assert rust_bridge._eval_reth_dual_deep_2tx_fn is not None

    # 1. Default 0 omits min_dual_leg_reth_wei from sample & Markdown identically.
    blk0 = BASE_BLOCK + 1301
    b_def = _make_shadow_bundle(block_number=blk0, bridge=rust_bridge)
    b_zero = _make_shadow_bundle(block_number=blk0, min_dual_leg_reth_wei=0, bridge=rust_bridge)
    m_def = aggregate_dual_deep_2tx_shadow_bundles([b_def])
    m_zero = aggregate_dual_deep_2tx_shadow_bundles([b_zero])
    assert "min_dual_leg_reth_wei" not in m_def["per_block_samples"][0]
    assert canonical_json(m_def) == canonical_json(m_zero)
    md_def = render_dual_deep_2tx_shadow_monitor_markdown(m_def)
    assert "Min Dual-Leg Floor" not in md_def

    # 2. All 4 combinations (tick_gas == 0 vs > 0) x (min_dual_leg == 0 vs 0.1 rETH) in one window.
    combos = (
        (0, 0, 0),
        (3_305, 3_305, 0),
        (0, 0, RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI),
        (3_305, 3_305, RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI),
    )
    bundles_4 = [
        _make_shadow_bundle(
            block_number=BASE_BLOCK + 1310 + idx,
            ekubo_per_crossed_tick_gas=ek_tg,
            wsteth_per_crossed_tick_gas=ws_tg,
            min_dual_leg_reth_wei=floor_wei,
            bridge=rust_bridge,
        )
        for idx, (ek_tg, ws_tg, floor_wei) in enumerate(combos)
    ]
    mon_4 = aggregate_dual_deep_2tx_shadow_bundles(bundles_4)
    _assert_no_floats(mon_4)
    _assert_locked_flags(mon_4)
    assert verify_dual_deep_2tx_shadow_monitor_report(mon_4) is True
    assert "min_dual_leg_reth_wei" not in mon_4["per_block_samples"][0]
    assert "min_dual_leg_reth_wei" not in mon_4["per_block_samples"][1]
    assert (
        mon_4["per_block_samples"][2]["min_dual_leg_reth_wei"]
        == RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI
    )
    assert (
        mon_4["per_block_samples"][3]["min_dual_leg_reth_wei"]
        == RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI
    )
    md_4 = render_dual_deep_2tx_shadow_monitor_markdown(mon_4)
    assert "Min Dual-Leg Floor" in md_4
    assert "0.1000 rETH" in md_4

    # 3. Wave 58 7 ETH / 0.0765 Gwei dust-leg parity fix under selected_route:
    #    floor=0 disagrees with EVM ekubo_direct_only; floor=0.1 rETH hits winner_agreement=True.
    blk7 = BASE_BLOCK + 1320
    bhash7 = _h32(f"blk:{blk7}")
    bf7 = 76_500_000
    probe7 = _make_cl_probe(
        block_number=blk7,
        block_hash=bhash7,
        timestamp=BASE_TIMESTAMP + 1320 * 12,
        base_fee_wei=bf7,
        ekubo_liquidity=60_000 * WAD,
        ekubo_tick=-145_500,
    )
    pools7 = _make_wsteth_pools(
        block_number=blk7,
        block_hash=bhash7,
        v4_tick=720,
        v4_liq=120 * WAD,
    )
    b7_no_floor = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe7,
        wsteth_pools=pools7,
        surge_deposit_eth_wei=7 * WAD,
        bridge=rust_bridge,
        ekubo_per_crossed_tick_gas=3_305,
        wsteth_per_crossed_tick_gas=3_305,
        min_dual_leg_reth_wei=0,
    )
    b7_floor = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe7,
        wsteth_pools=pools7,
        surge_deposit_eth_wei=7 * WAD,
        bridge=rust_bridge,
        ekubo_per_crossed_tick_gas=3_305,
        wsteth_per_crossed_tick_gas=3_305,
        min_dual_leg_reth_wei=RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
    )
    assert b7_no_floor["plan"]["selected_plan"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    assert b7_floor["plan"]["selected_plan"] == STRATEGY_EKUBO_DIRECT_ONLY

    ek_gas = int(b7_floor["shadow_bundle"]["total_estimated_gas"])
    ek_gross = int(b7_floor["plan"]["selected_net_profit_wei"]) + ek_gas * bf7
    drill7 = _make_adaptive_osaka_drill(
        fork_block_number=blk7,
        fork_block_hash=bhash7,
        surges_wei=(7 * WAD,),
        ek_gross_by_surge=(ek_gross,),
        ws_gross_by_surge=(max(1, ek_gross // 2),),
        dual_gross_by_surge=(None,),
        ek_gas=ek_gas,
    )

    mon_no_floor = aggregate_dual_deep_2tx_shadow_bundles(
        [b7_no_floor],
        osaka_drills=[drill7],
        parity_scope=PARITY_SCOPE_SELECTED_ROUTE,
    )
    assert verify_dual_deep_2tx_shadow_monitor_report(mon_no_floor) is True
    assert mon_no_floor["osaka_anvil_parity"]["matched_checks"][0]["winner_agreement"] is False
    assert mon_no_floor["osaka_anvil_parity"]["parity_status"] == PARITY_STATUS_EXCEEDED

    mon_floor = aggregate_dual_deep_2tx_shadow_bundles(
        [b7_floor],
        osaka_drills=[drill7],
        parity_scope=PARITY_SCOPE_SELECTED_ROUTE,
    )
    assert verify_dual_deep_2tx_shadow_monitor_report(mon_floor) is True
    assert mon_floor["osaka_anvil_parity"]["matched_checks"][0]["winner_agreement"] is True
    assert mon_floor["osaka_anvil_parity"]["parity_status"] == PARITY_STATUS_VERIFIED


def test_monitor_min_dual_leg_floor_tamper_matrix() -> None:
    """Monitor verifier rejects forged 0-present, invalid types/bounds, and leg-floor violations."""
    rust_bridge = FastpathBridge()
    assert rust_bridge._eval_reth_dual_deep_2tx_fn is not None

    blk = BASE_BLOCK + 1350
    b_def = _make_shadow_bundle(block_number=blk, bridge=rust_bridge)
    b_floor = _make_shadow_bundle(
        block_number=blk,
        ekubo_per_crossed_tick_gas=3_305,
        wsteth_per_crossed_tick_gas=3_305,
        min_dual_leg_reth_wei=RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
        bridge=rust_bridge,
    )
    clean_def = aggregate_dual_deep_2tx_shadow_bundles([b_def])
    clean_floor = aggregate_dual_deep_2tx_shadow_bundles([b_floor])
    assert verify_dual_deep_2tx_shadow_monitor_report(clean_def) is True
    assert verify_dual_deep_2tx_shadow_monitor_report(clean_floor) is True

    tamper_cases: list[tuple[str, dict[str, Any]]] = []

    # 1-2. Explicit 0 injected into default or floor sample.
    m1 = copy.deepcopy(clean_def)
    m1["per_block_samples"][0]["min_dual_leg_reth_wei"] = 0
    tamper_cases.append(("default_sample_explicit_zero_floor", _reseal(m1)))

    m2 = copy.deepcopy(clean_floor)
    m2["per_block_samples"][0]["min_dual_leg_reth_wei"] = 0
    tamper_cases.append(("floor_sample_forged_zero_floor", _reseal(m2)))

    # 3-7. Invalid types & bounds.
    for label, bad_val in (
        ("sample_floor_negative", -1),
        ("sample_floor_above_max", MAX_MIN_DUAL_LEG_RETH_WEI + 1),
        ("sample_floor_bool", True),
        ("sample_floor_float", 100.0),
        ("sample_floor_string", str(RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI)),
    ):
        mut = copy.deepcopy(clean_floor)
        mut["per_block_samples"][0]["min_dual_leg_reth_wei"] = bad_val
        tamper_cases.append((label, _reseal(mut)))

    # 8. Partial tick-gas key combined with min_dual_leg_reth_wei.
    m8 = copy.deepcopy(clean_floor)
    del m8["per_block_samples"][0]["wsteth_per_crossed_tick_gas"]
    tamper_cases.append(("sample_partial_tick_gas_with_floor", _reseal(m8)))

    # 9-10. Dual-2tx sample legs below min_dual_leg_reth_wei.
    s0 = clean_floor["per_block_samples"][0]
    m9 = copy.deepcopy(clean_floor)
    m9["per_block_samples"][0]["min_dual_leg_reth_wei"] = int(s0["ekubo_reth_wei"]) + 1
    tamper_cases.append(("sample_ekubo_leg_below_floor", _reseal(m9)))

    m10 = copy.deepcopy(clean_floor)
    m10["per_block_samples"][0]["min_dual_leg_reth_wei"] = int(s0["wsteth_reth_wei"]) + 1
    tamper_cases.append(("sample_wsteth_leg_below_floor", _reseal(m10)))

    for name, mutated in tamper_cases:
        assert verify_dual_deep_2tx_shadow_monitor_report(mutated) is False, (
            f"monitor min_dual_leg_reth_wei tamper case {name!r} unexpectedly passed verification"
        )
