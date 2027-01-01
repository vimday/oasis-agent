"""Comprehensive unit, compiled Rust parity, dynamic tick-gas, CLI, and 42-case tamper-matrix
tests for ``oasis_agent.fastpath.reth_live_deposit_regime`` and
``scripts.run_reth_live_deposit_regime``.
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

from oasis_agent.fastpath import reth_saturn_el_balance_watch as el_watch
from oasis_agent.fastpath import reth_saturn_unlock_calendar as saturn_cal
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
from oasis_agent.fastpath.reth_live_deposit_regime import (
    ACTIONABILITY_PROFITABLE_DUAL_DEEP_2TX,
    ACTIONABILITY_PROFITABLE_SINGLE_TX_EKUBO,
    ACTIONABILITY_PROFITABLE_SINGLE_TX_WSTETH,
    ACTIONABILITY_UNPROFITABLE_AT_LIVE_BASE_FEE,
    ACTIONABILITY_ZERO_DEPOSIT_POOL,
    CAPTURE_MODE_LIVE_MULTICALL3,
    CAPTURE_MODE_OFFLINE,
    COMPUTE_BACKEND_PYTHON_FALLBACK,
    COMPUTE_BACKEND_RUST,
    DEPOSIT_POOL_SOURCE_EL_BALANCE_WATCH,
    DEPOSIT_POOL_SOURCE_EXPLICIT,
    DEPOSIT_POOL_SOURCE_LIVE_MULTICALL3,
    REPORT_SCHEMA,
    StrictJsonError,
    analyze_live_deposit_regime,
    classify_live_actionability,
    compute_breakeven_base_fee_wei,
    compute_dual_vs_single_crossover_base_fee_wei,
    render_live_deposit_regime_markdown,
    seal_live_deposit_regime_report,
    strict_json_loads,
    verify_live_deposit_regime_report,
)
from oasis_agent.fastpath.reth_split_backtest import PROBE_SCHEMA, compute_probe_report_sha256
from oasis_agent.fastpath.reth_wsteth_hop import (
    UNIV4_POOL_MANAGER,
    WSTETH_AMOUNT_UNIT,
    WSTETH_TOKEN,
    ZERO_ADDRESS,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from oasis_agent.uniswap_v4.liquidity_math import sqrt_price_at_tick
from scripts import probe_reth_cl_tick_bitmaps as cl_probe_script
from scripts import probe_reth_saturn_exit_unlocks as exit_probe
from scripts import run_reth_live_deposit_regime as regime_cli
from scripts.probe_reth_wsteth_pools_snapshot import SOURCE_ALIAS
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

WAD = 10**18
GWEI = 10**9
PINNED_BLOCK = 26_747_144
PINNED_BLOCK_HASH = "0x" + "ce" * 32
PINNED_PARENT_HASH = "0x" + "aa" * 32
PINNED_TIMESTAMP = 1_798_700_120
PINNED_BASE_FEE_WEI = 200_000_000
EXCHANGE_RATE_WAD = 1_178_845_000_000_000_000
WAVE55_LIVE_DEPOSIT_POOL_WEI = 16_336_320_333_442_741_935
WAVE55_LIVE_DEPOSIT_POOL_ETH_STR = "16.336320333442741935"
CALIBRATED_TICK_GAS = 3_305
REPO_ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = REPO_ROOT.joinpath("src", "oasis_agent", "fastpath", "reth_live_deposit_regime.py")
SCRIPT_PATH = REPO_ROOT.joinpath("scripts", "run_reth_live_deposit_regime.py")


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
    return seal_live_deposit_regime_report(doc)


def _encode_ekubo_raw_mid(tick: int) -> int:
    lo = ekubo_tick_to_fixed_sqrt_ratio_x128(tick)
    hi = ekubo_tick_to_fixed_sqrt_ratio_x128(tick + 1)
    mid = (lo + hi) // 2
    bits = 1
    shift = 2 + 32 * bits
    return (bits << 94) | (mid >> shift)


def _make_cl_probe(
    *,
    block_number: int = PINNED_BLOCK,
    block_hash: str = PINNED_BLOCK_HASH,
    timestamp: int | None = PINNED_TIMESTAMP,
    base_fee_wei: int | None = PINNED_BASE_FEE_WEI,
    exchange_rate_wad: int = EXCHANGE_RATE_WAD,
    ekubo_liquidity: int = 24_000 * WAD,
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
    block_number: int = PINNED_BLOCK,
    block_hash: str = PINNED_BLOCK_HASH,
    multi_v4: bool = False,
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
            "fork_block_number": PINNED_BLOCK,
            "fork_block_hash": PINNED_BLOCK_HASH,
            "exchange_rate_wad": str(EXCHANGE_RATE_WAD),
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


def _make_el_balance_watch_report(
    *,
    deposit_pool_balance_wei: int = WAVE55_LIVE_DEPOSIT_POOL_WEI,
    block_number: int = PINNED_BLOCK,
    block_hash: str = PINNED_BLOCK_HASH,
    block_timestamp: int = PINNED_TIMESTAMP,
    base_fee_wei: int = PINNED_BASE_FEE_WEI,
    exchange_rate_wad: int = EXCHANGE_RATE_WAD,
) -> dict[str, Any]:
    """Build a fail-closed verified Wave 55 ``oasis.reth-saturn-el-balance-watch.v1`` fixture."""
    mp_addr = "0x" + "11" * 20
    node_addr = "0x" + "22" * 20
    pubkey = "0x" + "33" * 48
    base_blk = block_number - 10
    base_ts = block_timestamp - 120
    base_hash = "0x" + "bb" * 32
    ev = [
        {
            "id": i,
            "stage": f"stage_{i}",
            "method": "eth_call" if i > 1 else "eth_getBlockByNumber",
            "status_code": 200,
            "request_sha256": sha256_hex(f"req-{i}".encode()),
            "response_sha256": sha256_hex(f"res-{i}".encode()),
        }
        for i in range(1, 5)
    ]
    mp_gas = 420_000
    proto_wei = 4 * WAD
    baseline_exit = exit_probe.seal_exit_unlock_report(
        {
            "schema": exit_probe.PROBE_SCHEMA,
            "provenance": {
                "chain_id": 1,
                "rpc_url_redacted": "https://ethereum-rpc.publicnode.com",
                "reth_address": exit_probe.RETH_TOKEN_ADDRESS,
                "multicall3_address": exit_probe.MULTICALL3_ADDRESS,
                "block_number": base_blk,
                "block_hash": base_hash,
                "block_timestamp": base_ts,
                "base_fee_per_gas_wei": str(base_fee_wei),
                "baseline_scan_schema": None,
                "baseline_scan_sha256": None,
                "baseline_block_number": None,
                "baseline_block_hash": None,
                "log_from_block": None,
                "log_to_block": None,
                "log_scan_blocks": 0,
                "megapool_gas_cost": mp_gas,
                "validator_batch_size": 128,
                "max_pubkeys_per_megapool": 64,
                "requests_used": 4,
                "rpc_cost_usd_micros": 0,
                "evidence_count": 4,
                "evidence_digest_sha256": sha256_hex(canonical_json(ev)),
            },
            "summary": {
                "watched_count": 1,
                "still_exit_locked_count": 1,
                "unlocked_callable_count": 0,
                "unlocked_swept_count": 0,
                "total_exiting_validators": 1,
                "total_pubkeys_captured": 1,
                "total_locked_distributable_eth_wei": str(proto_wei),
                "total_locked_protocol_share_eth_wei": str(proto_wei),
                "total_callable_protocol_share_eth_wei": "0",
                "total_protocol_share_delta_wei": "0",
                "unlock_deposit_events_observed": 0,
                "unlock_same_tx_bundled_burns_observed": 0,
            },
            "watched_megapools": [
                {
                    "address": mp_addr,
                    "node_address": node_addr,
                    "eth_balance_wei": str(proto_wei),
                    "distributable_balance_wei": str(proto_wei),
                    "protocol_share_eth_wei": str(proto_wei),
                    "refund_value_wei": "0",
                    "active_validator_count": 0,
                    "validator_count": 1,
                    "exiting_validator_count": 1,
                    "locked_validator_count": 0,
                    "debt_wei": "0",
                    "gas_cost": mp_gas,
                    "breakeven_base_fee_wei": str(
                        exit_probe.compute_breakeven_base_fee_wei(proto_wei, mp_gas)
                    ),
                    "status": "exit_locked",
                    "unlocked_since_baseline": False,
                    "baseline_exiting_validator_count": None,
                    "baseline_pending_rewards_wei": None,
                    "baseline_protocol_share_eth_wei": None,
                    "blocks_elapsed": None,
                    "pending_rewards_delta_wei": None,
                    "protocol_share_delta_wei": None,
                    "exiting_validator_count_delta": None,
                    "protocol_share_per_1000_blocks_wei": None,
                    "exiting_validators": [
                        {
                            "validator_id": 0,
                            "pubkey_hex": pubkey,
                            "exiting": True,
                            "locked": False,
                            "exit_balance": "0",
                            "withdrawable_epoch": "0",
                        }
                    ],
                }
            ],
            "unlock_events": [],
            "evidence": ev,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        }
    )
    assert saturn_cal.verify_saturn_exit_unlock_input(baseline_exit)

    snapshot: dict[str, Any] = {
        "chain_id": 1,
        "block_number": block_number,
        "block_hash": block_hash,
        "parent_hash": PINNED_PARENT_HASH,
        "block_timestamp": block_timestamp,
        "base_fee_wei": str(base_fee_wei),
        "deposit_pool_balance_wei": str(deposit_pool_balance_wei),
        "reth_exchange_rate_wad": str(exchange_rate_wad),
        "megapool_balances_wei": {mp_addr: str(proto_wei)},
    }
    report = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=baseline_exit,
        current_el_snapshot=snapshot,
    )
    assert el_watch.verify_saturn_el_balance_watch_report(report)
    return report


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
            assert not isinstance(node, ast.Div), f"true-div / forbidden in {path}:{node.lineno}"
            if isinstance(node, ast.Constant):
                assert type(node.value) is not float, f"float literal in {path}:{node.lineno}"
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "float", f"float() call in {path}:{node.lineno}"
            if isinstance(node, ast.ImportFrom):
                assert node.module != banned_future_mod, f"future import in {path}:{node.lineno}"


# ---------------------------------------------------------------------------
# 2. Strict JSON parser
# ---------------------------------------------------------------------------


def test_strict_json_loads_rejects_floats_duplicates_and_non_finite() -> None:
    assert strict_json_loads(b'{"a":1,"b":"16336320333442741935","c":null,"d":false}') == {
        "a": 1,
        "b": "16336320333442741935",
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
# 3. Exact pure-integer breakeven & 2-tx crossover math
# ---------------------------------------------------------------------------


def test_exact_breakeven_and_dual_vs_single_crossover_integer_math() -> None:
    # Breakeven base fee: gross_spread_wei // effective_gas
    gross = 10**18
    gas = 225_950
    be = compute_breakeven_base_fee_wei(feasible=True, gross_spread_wei=gross, effective_gas=gas)
    assert be == gross // gas
    assert gross - be * gas >= 0
    assert gross - (be + 1) * gas < 0

    assert (
        compute_breakeven_base_fee_wei(feasible=False, gross_spread_wei=gross, effective_gas=gas)
        == 0
    )
    assert compute_breakeven_base_fee_wei(feasible=True, gross_spread_wei=0, effective_gas=gas) == 0
    assert (
        compute_breakeven_base_fee_wei(feasible=True, gross_spread_wei=-100, effective_gas=gas) == 0
    )
    assert (
        compute_breakeven_base_fee_wei(feasible=True, gross_spread_wei=gross, effective_gas=0) == 0
    )

    # 2-tx vs best-single-tx crossover: (dual_gross - single_gross) // (dual_gas - single_gas)
    dual_gross = 1_150_000_000_000_000_000
    single_gross = 800_000_000_000_000_000
    dual_gas = 560_445
    single_gas = 225_950
    cross = compute_dual_vs_single_crossover_base_fee_wei(
        dual_feasible=True,
        dual_gross_spread_wei=dual_gross,
        dual_effective_gas=dual_gas,
        single_feasible=True,
        single_gross_spread_wei=single_gross,
        single_effective_gas=single_gas,
    )
    assert cross == (dual_gross - single_gross) // (dual_gas - single_gas)
    assert cross is not None
    # Below crossover: dual strictly dominates single!
    assert (dual_gross - dual_gas * (cross - 1)) > (single_gross - single_gas * (cross - 1))
    # Above crossover: single strictly dominates dual!
    assert (single_gross - single_gas * (cross + 1)) > (dual_gross - dual_gas * (cross + 1))

    # Exact zero-remainder crossover: tie at exact crossover, dual beats below, single beats above
    exact_delta_gas = 100_000
    exact_cross_target = 500_000_000
    exact_cross = compute_dual_vs_single_crossover_base_fee_wei(
        dual_feasible=True,
        dual_gross_spread_wei=1_000_000_000_000_000 + exact_delta_gas * exact_cross_target,
        dual_effective_gas=300_000,
        single_feasible=True,
        single_gross_spread_wei=1_000_000_000_000_000,
        single_effective_gas=200_000,
    )
    assert exact_cross == exact_cross_target

    # Small delta yielding crossover == 0 (distinct from None!)
    zero_cross = compute_dual_vs_single_crossover_base_fee_wei(
        dual_feasible=True,
        dual_gross_spread_wei=single_gross + 100,
        dual_effective_gas=dual_gas,
        single_feasible=True,
        single_gross_spread_wei=single_gross,
        single_effective_gas=single_gas,
    )
    assert zero_cross == 0

    # Non-crossover cases return None
    assert (
        compute_dual_vs_single_crossover_base_fee_wei(
            dual_feasible=True,
            dual_gross_spread_wei=single_gross,
            dual_effective_gas=dual_gas,
            single_feasible=True,
            single_gross_spread_wei=single_gross,
            single_effective_gas=single_gas,
        )
        is None
    )
    assert (
        compute_dual_vs_single_crossover_base_fee_wei(
            dual_feasible=True,
            dual_gross_spread_wei=dual_gross,
            dual_effective_gas=single_gas,
            single_feasible=True,
            single_gross_spread_wei=single_gross,
            single_effective_gas=single_gas,
        )
        is None
    )
    assert (
        compute_dual_vs_single_crossover_base_fee_wei(
            dual_feasible=False,
            dual_gross_spread_wei=dual_gross,
            dual_effective_gas=dual_gas,
            single_feasible=True,
            single_gross_spread_wei=single_gross,
            single_effective_gas=single_gas,
        )
        is None
    )


def test_crossover_flips_winner_on_real_rust_kernel(rust_bridge: FastpathBridge) -> None:
    """Evaluating at crossover-1 vs crossover+1 flips Rust winner from dual_2tx to single-tx."""
    probe = _make_cl_probe(ekubo_liquidity=6_000 * WAD)
    pools = _make_wsteth_pools_snapshot(multi_v4=True)
    report = analyze_live_deposit_regime(
        probe,
        pools,
        live_deposit_pool_wei=72 * WAD,
        bridge=rust_bridge,
        verify_python_parity=True,
    )
    assert verify_live_deposit_regime_report(report)
    assess = report["live_deposit_pool_assessment"]
    assert assess["live_actionability"] == ACTIONABILITY_PROFITABLE_DUAL_DEEP_2TX
    cross_str = assess["dual_vs_single_crossover_base_fee_wei"]
    assert cross_str is not None
    cross_bf = int(cross_str, 10)
    assert cross_bf > 1

    # Re-evaluate at crossover - 1 and crossover + 1 in one Rust call!
    probe_report = analyze_live_deposit_regime(
        probe,
        pools,
        live_deposit_pool_wei=72 * WAD,
        reference_surges_eth_wei=(72 * WAD,),
        base_fees_wei=(cross_bf - 1, cross_bf + 1),
        base_fee_wei_override=cross_bf - 1,
        bridge=rust_bridge,
        verify_python_parity=True,
    )
    assert verify_live_deposit_regime_report(probe_report)
    frontier = probe_report["deposit_sweep"][0]["frontier"]
    by_bf = {int(row["base_fee_wei"], 10): row for row in frontier}
    assert by_bf[cross_bf - 1]["winner"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    assert by_bf[cross_bf + 1]["winner"] in (
        STRATEGY_EKUBO_DIRECT_ONLY,
        STRATEGY_WSTETH_TWO_HOP_ONLY,
    )


# ---------------------------------------------------------------------------
# 4. All 5 live_actionability classifications (with compiled Rust + parity!)
# ---------------------------------------------------------------------------


def test_all_five_live_actionability_classifications(rust_bridge: FastpathBridge) -> None:
    """Covers every single one of the 5 live_actionability regimes end-to-end on Rust FFI."""
    # (1) zero_deposit_pool (exact 0 ETH + 1 wei dust yielding 0 burnable rETH)
    base_probe = _make_cl_probe()
    base_pools = _make_wsteth_pools_snapshot(multi_v4=True)
    for zero_like in (0, 1):
        rep_zero = analyze_live_deposit_regime(
            base_probe,
            base_pools,
            live_deposit_pool_wei=zero_like,
            bridge=rust_bridge,
            verify_python_parity=True,
        )
        assert verify_live_deposit_regime_report(rep_zero)
        _assert_no_floats(rep_zero)
        _assert_locked_flags(rep_zero)
        assert rep_zero["schema"] == REPORT_SCHEMA
        assert rep_zero["live_deposit_pool_assessment"]["live_actionability"] == (
            ACTIONABILITY_ZERO_DEPOSIT_POOL
        )
        assert rep_zero["live_deposit_pool_assessment"]["max_burnable_reth_wei"] == "0"
        assert rep_zero["live_deposit_pool_assessment"]["live_winner"] == WINNER_NONE_PROFITABLE
        assert (
            rep_zero["live_deposit_pool_assessment"]["dual_vs_single_crossover_base_fee_wei"]
            is None
        )
        assert rep_zero["deposit_sweep"][0]["is_live_deposit_pool_size"] is True
        assert rep_zero["deposit_sweep"][0]["deposit_eth_wei"] == str(zero_like)
        assert rep_zero["summary"]["live_actionability"] == ACTIONABILITY_ZERO_DEPOSIT_POOL
        # Reference sweep still evaluated!
        assert (
            rep_zero["live_deposit_pool_assessment"]["smallest_profitable_reference_deposit_wei"]
            is not None
        )

    # (2) profitable_single_tx_ekubo at exact Wave 55/56 16.336320 ETH live balance
    rep_ek = analyze_live_deposit_regime(
        base_probe,
        base_pools,
        live_deposit_pool_wei=WAVE55_LIVE_DEPOSIT_POOL_WEI,
        bridge=rust_bridge,
        verify_python_parity=True,
    )
    assert verify_live_deposit_regime_report(rep_ek)
    _assert_no_floats(rep_ek)
    _assert_locked_flags(rep_ek)
    assess_ek = rep_ek["live_deposit_pool_assessment"]
    assert assess_ek["live_actionability"] == ACTIONABILITY_PROFITABLE_SINGLE_TX_EKUBO
    assert assess_ek["live_winner"] == STRATEGY_EKUBO_DIRECT_ONLY
    assert assess_ek["best_single_tx_route"] == STRATEGY_EKUBO_DIRECT_ONLY
    assert int(assess_ek["live_net_profit_wei"], 10) > 0
    assert int(assess_ek["breakeven_base_fee_wei"], 10) > PINNED_BASE_FEE_WEI
    live_rows = [r for r in rep_ek["deposit_sweep"] if r["is_live_deposit_pool_size"]]
    assert len(live_rows) == 1
    assert live_rows[0]["deposit_eth_wei"] == str(WAVE55_LIVE_DEPOSIT_POOL_WEI)
    assert live_rows[0]["live_ekubo_share_bps"] == 10_000

    # (3) unprofitable_at_live_base_fee (live base fee strictly above overall breakeven!)
    high_bf = int(assess_ek["breakeven_base_fee_wei"], 10) + 10_000 * GWEI
    rep_unprof = analyze_live_deposit_regime(
        base_probe,
        base_pools,
        live_deposit_pool_wei=WAVE55_LIVE_DEPOSIT_POOL_WEI,
        base_fee_wei_override=high_bf,
        bridge=rust_bridge,
        verify_python_parity=True,
    )
    assert verify_live_deposit_regime_report(rep_unprof)
    assess_unprof = rep_unprof["live_deposit_pool_assessment"]
    assert assess_unprof["live_actionability"] == ACTIONABILITY_UNPROFITABLE_AT_LIVE_BASE_FEE
    assert assess_unprof["live_winner"] == WINNER_NONE_PROFITABLE
    assert assess_unprof["best_single_tx_route"] == WINNER_NONE_PROFITABLE
    assert assess_unprof["live_net_profit_wei"] == "0"
    assert int(assess_unprof["breakeven_base_fee_wei"], 10) > 0

    # (4) profitable_single_tx_wsteth (expensive/uncompetitive Ekubo Direct, cheap deep wstETH)
    expensive_ek_probe = _make_cl_probe(ekubo_tick=-168_000, ekubo_liquidity=100 * WAD)
    rep_ws = analyze_live_deposit_regime(
        expensive_ek_probe,
        base_pools,
        live_deposit_pool_wei=WAVE55_LIVE_DEPOSIT_POOL_WEI,
        bridge=rust_bridge,
        verify_python_parity=True,
    )
    assert verify_live_deposit_regime_report(rep_ws)
    assess_ws = rep_ws["live_deposit_pool_assessment"]
    assert assess_ws["live_actionability"] == ACTIONABILITY_PROFITABLE_SINGLE_TX_WSTETH
    assert assess_ws["live_winner"] == STRATEGY_WSTETH_TWO_HOP_ONLY
    assert assess_ws["best_single_tx_route"] == STRATEGY_WSTETH_TWO_HOP_ONLY
    assert int(assess_ws["live_net_profit_wei"], 10) > 0

    # (5) profitable_dual_deep_2tx (whale split strictly beats both single-tx routes!)
    split_probe = _make_cl_probe(ekubo_liquidity=6_000 * WAD)
    rep_dual = analyze_live_deposit_regime(
        split_probe,
        base_pools,
        live_deposit_pool_wei=72 * WAD,
        bridge=rust_bridge,
        verify_python_parity=True,
    )
    assert verify_live_deposit_regime_report(rep_dual)
    assess_dual = rep_dual["live_deposit_pool_assessment"]
    assert assess_dual["live_actionability"] == ACTIONABILITY_PROFITABLE_DUAL_DEEP_2TX
    assert assess_dual["live_winner"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    assert int(assess_dual["dual_2tx_gain_vs_best_single_wei"], 10) > 0
    assert assess_dual["dual_vs_single_crossover_base_fee_wei"] is not None
    assert assess_dual["smallest_dual_2tx_winning_reference_deposit_wei"] is not None

    # Direct classifier error check on unknown winner
    with pytest.raises(ValueError, match="unsupported live_winner"):
        classify_live_actionability(
            live_deposit_pool_wei=WAD, max_burnable_reth_wei=WAD, live_winner="bogus"
        )


# ---------------------------------------------------------------------------
# 5. Calibrated 3,305 gas/tick dynamic gas + 0-wei Rust == Python parity
# ---------------------------------------------------------------------------


def test_calibrated_3305_tick_gas_rust_python_zero_wei_parity(
    rust_bridge: FastpathBridge,
) -> None:
    """Calibrated 3,305 gas/tick passes 0-wei Rust==Python parity and reflects crossed-tick gas."""
    probe = _make_cl_probe(ekubo_liquidity=6_000 * WAD)
    pools = _make_wsteth_pools_snapshot(multi_v4=True)
    drill = _make_osaka_whale_drill()

    rep_static = analyze_live_deposit_regime(
        probe,
        pools,
        live_deposit_pool_wei=WAVE55_LIVE_DEPOSIT_POOL_WEI,
        osaka_whale_drill=drill,
        ekubo_per_crossed_tick_gas=0,
        wsteth_per_crossed_tick_gas=0,
        bridge=rust_bridge,
        verify_python_parity=True,
    )
    rep_dyn_rust = analyze_live_deposit_regime(
        probe,
        pools,
        live_deposit_pool_wei=WAVE55_LIVE_DEPOSIT_POOL_WEI,
        osaka_whale_drill=drill,
        ekubo_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        bridge=rust_bridge,
        verify_python_parity=True,
    )
    rep_dyn_py = analyze_live_deposit_regime(
        probe,
        pools,
        live_deposit_pool_wei=WAVE55_LIVE_DEPOSIT_POOL_WEI,
        osaka_whale_drill=drill,
        ekubo_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        bridge=None,
        allow_python_fallback=True,
    )

    assert verify_live_deposit_regime_report(rep_static)
    assert verify_live_deposit_regime_report(rep_dyn_rust)
    assert verify_live_deposit_regime_report(rep_dyn_py)
    _assert_no_floats(rep_dyn_rust)
    _assert_locked_flags(rep_dyn_rust)

    assert rep_dyn_rust["provenance"]["compute_backend"] == COMPUTE_BACKEND_RUST
    assert rep_dyn_rust["provenance"]["python_parity_verified"] is True
    assert rep_dyn_py["provenance"]["compute_backend"] == COMPUTE_BACKEND_PYTHON_FALLBACK
    assert rep_dyn_rust["parameters"]["dynamic_tick_gas_enabled"] is True
    assert rep_dyn_rust["gas_model"]["ekubo_0d_gas_source"] == "osaka_whale_drill_calibrated"
    assert rep_dyn_rust["gas_model"]["ekubo_per_crossed_tick_gas"] == CALIBRATED_TICK_GAS
    assert rep_dyn_rust["gas_model"]["wsteth_per_crossed_tick_gas"] == CALIBRATED_TICK_GAS

    # Bit-exact 0-wei agreement between Rust FFI and explicit Python fallback!
    for key in (
        "capacity_diagnostics",
        "base_fee_ladder",
        "deposit_sweep",
        "live_deposit_pool_assessment",
        "summary",
    ):
        assert rep_dyn_rust[key] == rep_dyn_py[key], f"Rust vs Python mismatch on {key}"

    # Verify crossed-tick surcharge actually increases effective_gas on larger deposits!
    whale_static = rep_static["deposit_sweep"][-1]
    whale_dyn = rep_dyn_rust["deposit_sweep"][-1]
    assert whale_dyn["live_ekubo_ticks_crossed"] > 0 or (
        whale_dyn["live_wsteth_ticks_crossed"] is not None
        and whale_dyn["live_wsteth_ticks_crossed"] > 0
    )
    assert whale_dyn["live_effective_gas"] > whale_static["live_effective_gas"]
    assert int(whale_dyn["live_net_profit_wei"], 10) < int(whale_static["live_net_profit_wei"], 10)

    # Zero-float Markdown rendering works cleanly and is deterministic
    md1 = render_live_deposit_regime_markdown(rep_dyn_rust)
    md2 = render_live_deposit_regime_markdown(rep_dyn_rust)
    assert md1 == md2
    assert "oasis.reth-live-deposit-regime.v1" in md1
    assert "16.336320" in md1
    assert "3305" in md1


# ---------------------------------------------------------------------------
# 6. el_balance_watch linkage, deduplication, and fail-closed binding checks
# ---------------------------------------------------------------------------


def test_el_balance_watch_linkage_same_block_cross_block_and_refusals(
    rust_bridge: FastpathBridge,
) -> None:
    probe = _make_cl_probe()
    pools = _make_wsteth_pools_snapshot(
        provenance={
            "chain_id": 1,
            "block_number": PINNED_BLOCK,
            "block_hash": PINNED_BLOCK_HASH,
            "block_timestamp": PINNED_TIMESTAMP,
            "base_fee_per_gas_wei": str(PINNED_BASE_FEE_WEI),
            "exchange_rate_wad": str(EXCHANGE_RATE_WAD),
        }
    )

    # (a) Same-block verified el_balance_watch supplies live_deposit_pool_wei directly
    watch_same = _make_el_balance_watch_report(
        deposit_pool_balance_wei=WAVE55_LIVE_DEPOSIT_POOL_WEI,
        block_number=PINNED_BLOCK,
        block_hash=PINNED_BLOCK_HASH,
    )
    rep_same = analyze_live_deposit_regime(
        probe,
        pools,
        el_balance_watch=watch_same,
        bridge=rust_bridge,
    )
    assert verify_live_deposit_regime_report(rep_same)
    assert rep_same["provenance"]["deposit_pool_source"] == DEPOSIT_POOL_SOURCE_EL_BALANCE_WATCH
    assert rep_same["provenance"]["el_balance_watch_same_block_as_pools"] is True
    assert rep_same["provenance"]["el_balance_watch_block_delta"] == 0
    assert rep_same["live_deposit_pool_assessment"]["live_deposit_pool_wei"] == str(
        WAVE55_LIVE_DEPOSIT_POOL_WEI
    )

    # (b) Matching live_deposit_pool_wei + el_balance_watch succeeds; mismatch fails closed
    rep_both = analyze_live_deposit_regime(
        probe,
        pools,
        live_deposit_pool_wei=WAVE55_LIVE_DEPOSIT_POOL_WEI,
        el_balance_watch=watch_same,
        bridge=rust_bridge,
    )
    assert verify_live_deposit_regime_report(rep_both)
    with pytest.raises(ValueError, match="disagrees with el_balance_watch"):
        analyze_live_deposit_regime(
            probe,
            pools,
            live_deposit_pool_wei=WAVE55_LIVE_DEPOSIT_POOL_WEI + 1,
            el_balance_watch=watch_same,
            bridge=rust_bridge,
        )

    # (c) Cross-block el_balance_watch explicitly records block delta & same_block=False
    watch_later = _make_el_balance_watch_report(
        deposit_pool_balance_wei=WAVE55_LIVE_DEPOSIT_POOL_WEI,
        block_number=PINNED_BLOCK + 319,
        block_hash="0x" + "dd" * 32,
        block_timestamp=PINNED_TIMESTAMP + 319 * 12,
    )
    rep_cross = analyze_live_deposit_regime(
        probe,
        pools,
        el_balance_watch=watch_later,
        bridge=rust_bridge,
    )
    assert verify_live_deposit_regime_report(rep_cross)
    assert rep_cross["provenance"]["el_balance_watch_same_block_as_pools"] is False
    assert rep_cross["provenance"]["el_balance_watch_block_delta"] == 319

    # (d) Same-height reorg/drift in el_balance_watch refused!
    watch_reorg = _make_el_balance_watch_report(
        deposit_pool_balance_wei=WAVE55_LIVE_DEPOSIT_POOL_WEI,
        block_number=PINNED_BLOCK,
        block_hash="0x" + "fe" * 32,
    )
    with pytest.raises(ValueError, match="same-height block_hash mismatch"):
        analyze_live_deposit_regime(probe, pools, el_balance_watch=watch_reorg, bridge=rust_bridge)

    # (e) Tampered el_balance_watch refused!
    tampered_watch = copy.deepcopy(watch_same)
    tampered_watch["current_el"]["deposit_pool_balance_wei"] = "999"
    with pytest.raises(ValueError, match="el_balance_watch failed fail-closed verification"):
        analyze_live_deposit_regime(
            probe, pools, el_balance_watch=tampered_watch, bridge=rust_bridge
        )

    # (f) Same-block binding mismatches between cl_probe and wsteth_pools refused!
    bad_blk_pools = _make_wsteth_pools_snapshot(block_number=PINNED_BLOCK + 1)
    with pytest.raises(ValueError, match="block_number"):
        analyze_live_deposit_regime(
            probe, bad_blk_pools, live_deposit_pool_wei=WAD, bridge=rust_bridge
        )
    bad_hash_pools = _make_wsteth_pools_snapshot(block_hash="0x" + "ef" * 32)
    with pytest.raises(ValueError, match="block_hash"):
        analyze_live_deposit_regime(
            probe, bad_hash_pools, live_deposit_pool_wei=WAD, bridge=rust_bridge
        )
    bad_rate_pools = _make_wsteth_pools_snapshot(
        provenance={
            "chain_id": 1,
            "block_number": PINNED_BLOCK,
            "block_hash": PINNED_BLOCK_HASH,
            "exchange_rate_wad": str(EXCHANGE_RATE_WAD + 1),
        }
    )
    with pytest.raises(ValueError, match="exchange_rate_wad mismatch"):
        analyze_live_deposit_regime(
            probe, bad_rate_pools, live_deposit_pool_wei=WAD, bridge=rust_bridge
        )

    # (g) Overlapping live deposit size & live base fee deduplicate cleanly!
    rep_overlap = analyze_live_deposit_regime(
        probe,
        pools,
        live_deposit_pool_wei=24 * WAD,
        reference_surges_eth_wei=(1 * WAD, 24 * WAD, 72 * WAD),
        base_fees_wei=(50_000_000, PINNED_BASE_FEE_WEI, 1_000_000_000),
        bridge=rust_bridge,
    )
    assert verify_live_deposit_regime_report(rep_overlap)
    assert len(rep_overlap["deposit_sweep"]) == 3
    row_24 = rep_overlap["deposit_sweep"][1]
    assert row_24["is_live_deposit_pool_size"] is True
    assert row_24["is_reference_size"] is True
    assert len(rep_overlap["base_fee_ladder"]) == 3
    assert rep_overlap["base_fee_ladder"][1]["is_live_base_fee"] is True
    assert rep_overlap["base_fee_ladder"][1]["is_reference_base_fee"] is True


# ---------------------------------------------------------------------------
# 7. CLI tests: offline + mocked 9-call --live-capture + budget/429/reorg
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


def _make_ms_clock(start_ms: int = 1_798_700_000_000) -> Callable[[], int]:
    state = [start_ms]

    def _tick() -> int:
        state[0] += 250
        return state[0]

    return _tick


class _Unified9CallMainnetRpc:
    """Mocked Mainnet JSON-RPC handling 8-call Multicall3 snapshots + Call 9 DepositPool."""

    def __init__(
        self,
        *,
        deposit_pool_balance_wei: int = WAVE55_LIVE_DEPOSIT_POOL_WEI,
        call9_http_status: int = 200,
        call9_reorg_parent_hash: str | None = None,
        call9_bad_exchange_rate: int | None = None,
    ) -> None:
        self.block_number = PINNED_BLOCK
        self.block_hash = PINNED_BLOCK_HASH
        self.parent_hash = PINNED_PARENT_HASH
        self.timestamp = PINNED_TIMESTAMP
        self.base_fee_wei = PINNED_BASE_FEE_WEI
        self.exchange_rate_wad = EXCHANGE_RATE_WAD
        self.deposit_pool_balance_wei = deposit_pool_balance_wei
        self.call9_http_status = call9_http_status
        self.call9_reorg_parent_hash = call9_reorg_parent_hash
        self.call9_bad_exchange_rate = call9_bad_exchange_rate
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
        self, target: str, calldata: bytes, *, is_deposit_pool_call: bool
    ) -> tuple[bool, bytes]:
        target = target.lower()
        sel, args = calldata[:4], calldata[4:]

        if target == MULTICALL3:
            if sel == SEL_GET_BLOCK_NUMBER:
                return True, _w(self.block_number)
            if sel == cl_probe_script.SEL_GET_LAST_BLOCK_HASH:
                ph = (
                    self.call9_reorg_parent_hash
                    if (is_deposit_pool_call and self.call9_reorg_parent_hash is not None)
                    else self.parent_hash
                )
                return True, bytes.fromhex(ph[2:])
            if sel == cl_probe_script.SEL_GET_CHAIN_ID:
                return True, _w(1)

        if target == el_watch.ROCKET_DEPOSIT_POOL_ADDRESS and sel == el_watch.SEL_GET_BALANCE:
            return True, _w(self.deposit_pool_balance_wei)

        if target == RETH_TOKEN:
            if sel == SEL_GET_EXCHANGE_RATE:
                rate = (
                    self.call9_bad_exchange_rate
                    if (is_deposit_pool_call and self.call9_bad_exchange_rate is not None)
                    else self.exchange_rate_wad
                )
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
            assert call_obj["to"].lower() == MULTICALL3
            raw_data = bytes.fromhex(call_obj["data"][2:])
            assert raw_data[:4] == SEL_AGGREGATE3
            (subcalls,) = abi_decode(["(address,bool,bytes)[]"], raw_data[4:])
            is_dep = any(t.lower() == el_watch.ROCKET_DEPOSIT_POOL_ADDRESS for t, _, _ in subcalls)
            if is_dep and self.call9_http_status != 200:
                return self.call9_http_status, b'{"error":"rate limited"}'
            results = [
                self._respond_subcall(t, d, is_deposit_pool_call=is_dep) for t, _, d in subcalls
            ]
            encoded = "0x" + abi_encode(["(bool,bytes)[]"], [results]).hex()
            return 200, json.dumps({"jsonrpc": "2.0", "id": req_id, "result": encoded}).encode(
                "utf-8"
            )

        raise AssertionError(f"unexpected RPC method: {method}")


def test_cli_offline_mode_tick_gas_el_watch_and_exclusive_writes(
    tmp_path: Path,
    rust_bridge: FastpathBridge,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cl_path = tmp_path.joinpath("cl_probe.json")
    ws_path = tmp_path.joinpath("wsteth_pools.json")
    drill_path = tmp_path.joinpath("osaka_drill.json")
    watch_path = tmp_path.joinpath("el_watch.json")
    cl_path.write_bytes(canonical_json(_make_cl_probe(ekubo_liquidity=6_000 * WAD)) + b"\n")
    ws_path.write_bytes(canonical_json(_make_wsteth_pools_snapshot(multi_v4=True)) + b"\n")
    drill_path.write_bytes(canonical_json(_make_osaka_whale_drill()) + b"\n")
    watch_path.write_bytes(canonical_json(_make_el_balance_watch_report()) + b"\n")

    out_json = tmp_path.joinpath("offline_regime.json")
    out_md = tmp_path.joinpath("offline_regime.md")
    rc = regime_cli.main(
        [
            "--cl-probe-json",
            str(cl_path),
            "--wsteth-pools-json",
            str(ws_path),
            "--osaka-whale-drill-json",
            str(drill_path),
            "--live-deposit-pool-eth",
            WAVE55_LIVE_DEPOSIT_POOL_ETH_STR,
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
    assert stdout_doc["live_deposit_pool_wei"] == str(WAVE55_LIVE_DEPOSIT_POOL_WEI)
    assert stdout_doc["rpc_cost_usd_micros"] == 0

    disk_doc = strict_json_loads(out_json.read_bytes())
    assert verify_live_deposit_regime_report(disk_doc)
    _assert_no_floats(disk_doc)
    _assert_locked_flags(disk_doc)
    assert disk_doc["provenance"]["deposit_pool_source"] == DEPOSIT_POOL_SOURCE_EXPLICIT
    assert out_md.is_file()

    # Exclusive atomic write refuses overwriting existing output JSON
    rc_overwrite = regime_cli.main(
        [
            "--cl-probe-json",
            str(cl_path),
            "--wsteth-pools-json",
            str(ws_path),
            "--el-balance-watch-json",
            str(watch_path),
            "--output-json",
            str(out_json),
        ],
        bridge=rust_bridge,
    )
    assert rc_overwrite == 2
    assert "refusing to overwrite" in capsys.readouterr().err

    # Offline mode with --el-balance-watch-json
    out_watch_json = tmp_path.joinpath("offline_watch_regime.json")
    rc_watch = regime_cli.main(
        [
            "--cl-probe-json",
            str(cl_path),
            "--wsteth-pools-json",
            str(ws_path),
            "--el-balance-watch-json",
            str(watch_path),
            "--output-json",
            str(out_watch_json),
        ],
        bridge=rust_bridge,
    )
    assert rc_watch == 0
    watch_disk = strict_json_loads(out_watch_json.read_bytes())
    assert verify_live_deposit_regime_report(watch_disk)
    assert watch_disk["provenance"]["deposit_pool_source"] == DEPOSIT_POOL_SOURCE_EL_BALANCE_WATCH

    # Symlink output refused
    sym_out = tmp_path.joinpath("sym_out.json")
    sym_out.symlink_to(tmp_path.joinpath("nonexistent_target.json"))
    rc_sym = regime_cli.main(
        [
            "--cl-probe-json",
            str(cl_path),
            "--wsteth-pools-json",
            str(ws_path),
            "--live-deposit-pool-eth",
            "1",
            "--output-json",
            str(sym_out),
        ],
        bridge=rust_bridge,
    )
    assert rc_sym == 2


def test_cli_mocked_live_capture_9call_8call_budget_429_reorg_and_https(
    tmp_path: Path,
    rust_bridge: FastpathBridge,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Mocked --live-capture executes 9 calls (or 8 with el_watch) and stops fail-closed."""
    # (1) Full 9-call live capture (8 same-block Multicall3 + 1 RocketDepositPool.getBalance())
    rpc = _Unified9CallMainnetRpc(deposit_pool_balance_wei=WAVE55_LIVE_DEPOSIT_POOL_WEI)
    ledger = tmp_path.joinpath("live_ledger.sqlite3")
    ev_dir = tmp_path.joinpath("live_evidence")
    out_json = tmp_path.joinpath("live_regime.json")
    out_md = tmp_path.joinpath("live_regime.md")

    rc = regime_cli.main(
        [
            "--live-capture",
            "--ledger-path",
            str(ledger),
            "--evidence-dir",
            str(ev_dir),
            "--rpc-url",
            "https://ethereum-rpc.publicnode.com",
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
    assert len(rpc.rpc_calls) == 9
    stdout_doc = strict_json_loads(capsys.readouterr().out)
    assert stdout_doc["capture_mode"] == CAPTURE_MODE_LIVE_MULTICALL3
    assert stdout_doc["capture_requests_used"] == 9
    assert stdout_doc["live_deposit_pool_wei"] == str(WAVE55_LIVE_DEPOSIT_POOL_WEI)
    assert stdout_doc["rpc_cost_usd_micros"] == 0

    disk_doc = strict_json_loads(out_json.read_bytes())
    assert verify_live_deposit_regime_report(disk_doc)
    assert disk_doc["provenance"]["deposit_pool_source"] == DEPOSIT_POOL_SOURCE_LIVE_MULTICALL3
    assert disk_doc["provenance"]["capture_requests_used"] == 9
    assert ev_dir.joinpath("cl_probe.json").is_file()
    assert ev_dir.joinpath("wsteth_pools.json").is_file()
    assert ev_dir.joinpath("deposit_pool_probe.json").is_file()
    assert out_md.is_file()

    # (2) Live capture with --el-balance-watch-json executes exactly 8 calls
    watch_path = tmp_path.joinpath("el_watch.json")
    watch_path.write_bytes(canonical_json(_make_el_balance_watch_report()) + b"\n")
    rpc8 = _Unified9CallMainnetRpc()
    rc8 = regime_cli.main(
        [
            "--live-capture",
            "--el-balance-watch-json",
            str(watch_path),
            "--ledger-path",
            str(tmp_path.joinpath("live8_ledger.sqlite3")),
            "--evidence-dir",
            str(tmp_path.joinpath("live8_evidence")),
            "--output-json",
            str(tmp_path.joinpath("live8_regime.json")),
        ],
        bridge=rust_bridge,
        http_post=rpc8.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
    )
    assert rc8 == 0
    assert len(rpc8.rpc_calls) == 8
    assert strict_json_loads(capsys.readouterr().out)["capture_requests_used"] == 8

    # (3) Exhausted SQLite RpcBudget preflight stops BEFORE ANY RPC I/O (0 calls!)
    tight_ledger = tmp_path.joinpath("tight_ledger.sqlite3")
    policy = BudgetPolicy(source=SOURCE_ALIAS, max_requests=5, min_interval_ms=0)
    with RpcBudget(tight_ledger, (policy,)) as budget:
        budget.reserve_now(SOURCE_ALIAS, clock=lambda: 1_798_700_000_000)
    rpc_budget = _Unified9CallMainnetRpc()
    out_budget = tmp_path.joinpath("budget_regime.json")
    rc_budget = regime_cli.main(
        [
            "--live-capture",
            "--max-requests",
            "5",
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

    # (3b) Refuses raising cap on existing ledger (policy tamper -> exit 2, 0 calls!)
    rc_cap_raise = regime_cli.main(
        [
            "--live-capture",
            "--max-requests",
            "10",
            "--min-interval-ms",
            "0",
            "--ledger-path",
            str(tight_ledger),
            "--evidence-dir",
            str(tmp_path.joinpath("budget_raise_ev")),
            "--output-json",
            str(tmp_path.joinpath("budget_raise_out.json")),
        ],
        bridge=rust_bridge,
        http_post=rpc_budget.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
    )
    assert rc_cap_raise == 2
    assert len(rpc_budget.rpc_calls) == 0

    # (4) HTTP 429 on Call 9 stops immediately with ZERO retries and reserves ledger permanently
    rpc_429 = _Unified9CallMainnetRpc(call9_http_status=429)
    ledger_429 = tmp_path.joinpath("ledger_429.sqlite3")
    out_429 = tmp_path.joinpath("out_429.json")
    rc_429 = regime_cli.main(
        [
            "--live-capture",
            "--min-interval-ms",
            "0",
            "--ledger-path",
            str(ledger_429),
            "--evidence-dir",
            str(tmp_path.joinpath("ev_429")),
            "--output-json",
            str(out_429),
        ],
        bridge=rust_bridge,
        http_post=rpc_429.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
    )
    assert rc_429 == 1
    assert len(rpc_429.rpc_calls) == 9  # ZERO retries!
    assert not out_429.exists()
    assert "RateLimited" in capsys.readouterr().err
    with RpcBudget(
        ledger_429,
        (BudgetPolicy(SOURCE_ALIAS, 10, 0),),
        require_existing=True,
        read_only=True,
    ) as b429:
        assert b429.counts()[SOURCE_ALIAS] == 5  # 4 wsteth + 1 failed Call 9 (never refunded!)

    # (5) Call 9 parent_hash reorg drift & exchange-rate drift both fail closed with exit 1
    rpc_reorg = _Unified9CallMainnetRpc(call9_reorg_parent_hash="0x" + "ff" * 32)
    out_reorg = tmp_path.joinpath("out_reorg.json")
    rc_reorg = regime_cli.main(
        [
            "--live-capture",
            "--ledger-path",
            str(tmp_path.joinpath("ledger_reorg.sqlite3")),
            "--evidence-dir",
            str(tmp_path.joinpath("ev_reorg")),
            "--output-json",
            str(out_reorg),
        ],
        bridge=rust_bridge,
        http_post=rpc_reorg.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
    )
    assert rc_reorg == 1
    assert not out_reorg.exists()
    assert "ParentHashReorgDrift" in capsys.readouterr().err

    rpc_rate_drift = _Unified9CallMainnetRpc(call9_bad_exchange_rate=EXCHANGE_RATE_WAD + 1)
    out_rate = tmp_path.joinpath("out_rate_drift.json")
    rc_rate = regime_cli.main(
        [
            "--live-capture",
            "--ledger-path",
            str(tmp_path.joinpath("ledger_rate.sqlite3")),
            "--evidence-dir",
            str(tmp_path.joinpath("ev_rate")),
            "--output-json",
            str(out_rate),
        ],
        bridge=rust_bridge,
        http_post=rpc_rate_drift.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
    )
    assert rc_rate == 1
    assert not out_rate.exists()
    assert "ExchangeRateDrift" in capsys.readouterr().err

    # (6) Plain HTTPS enforcement refuses http:// with exit 2 and 0 RPC calls
    rpc_http = _Unified9CallMainnetRpc()
    rc_http = regime_cli.main(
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

    # (7) Conflicting mode flags refused with exit 2
    rc_bad_mix = regime_cli.main(
        [
            "--live-capture",
            "--live-deposit-pool-eth",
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
    assert rc_bad_mix == 2


# ---------------------------------------------------------------------------
# 8. 42-case fail-closed tamper matrix on verify_live_deposit_regime_report
# ---------------------------------------------------------------------------


def _build_tamper_baseline(rust_bridge: FastpathBridge) -> dict[str, Any]:
    probe = _make_cl_probe(ekubo_liquidity=6_000 * WAD)
    pools = _make_wsteth_pools_snapshot(multi_v4=True)
    watch = _make_el_balance_watch_report(deposit_pool_balance_wei=72 * WAD)
    drill = _make_osaka_whale_drill()
    rep = analyze_live_deposit_regime(
        probe,
        pools,
        el_balance_watch=watch,
        osaka_whale_drill=drill,
        ekubo_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        bridge=rust_bridge,
    )
    assert verify_live_deposit_regime_report(rep) is True
    return rep


def _tamper_cases() -> list[tuple[str, Callable[[dict[str, Any]], object], bool]]:
    """Return 42 distinct tamper mutations: (name, mutator, reseal_after)."""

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
        cell = d["deposit_sweep"][-1]["frontier"][0]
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
            "21_offline_nonzero_requests",
            lambda d: _set_path(d, ("provenance", "capture_requests_used"), 1),
            True,
        ),
        (
            "22_offline_nonnull_rpc_url",
            lambda d: _set_path(
                d, ("provenance", "capture_rpc_url_redacted"), "https://ethereum-rpc.publicnode.com"
            ),
            True,
        ),
        (
            "23_wrong_deposit_pool_address",
            lambda d: _set_path(d, ("provenance", "deposit_pool_address"), "0x" + "00" * 20),
            True,
        ),
        (
            "24_el_watch_block_delta_tampered",
            lambda d: _set_path(d, ("provenance", "el_balance_watch_block_delta"), 1),
            True,
        ),
        (
            "25_el_watch_same_block_flipped",
            lambda d: _set_path(d, ("provenance", "el_balance_watch_same_block_as_pools"), False),
            True,
        ),
        (
            "26_dynamic_tick_gas_flag_flipped",
            lambda d: _set_path(d, ("parameters", "dynamic_tick_gas_enabled"), False),
            True,
        ),
        (
            "27_deposit_sweep_param_unsorted",
            lambda d: _set_path(
                d,
                ("parameters", "deposit_sweep_eth_wei"),
                list(reversed(d["parameters"]["deposit_sweep_eth_wei"])),
            ),
            True,
        ),
        (
            "28_base_fee_sweep_missing_live",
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
            "29_seq_2tx_gas_sum_mismatch",
            lambda d: _set_path(
                d, ("gas_model", "sequential_2tx_gas"), d["gas_model"]["sequential_2tx_gas"] + 1
            ),
            True,
        ),
        ("30_drill_calibrated_without_drill", _remove_drill_keep_cal, True),
        (
            "31_capacity_combined_mismatch",
            lambda d: _inc_dec_str(
                d, ("capacity_diagnostics", "combined_disjoint_max_fillable_reth_wei"), 1
            ),
            True,
        ),
        (
            "32_base_fee_ladder_live_flag_flipped",
            lambda d: _set_path(d, ("base_fee_ladder", 0, "is_live_base_fee"), True),
            True,
        ),
        (
            "33_deposit_max_burnable_off_by_1",
            lambda d: _inc_dec_str(d, ("deposit_sweep", 0, "max_burnable_reth_wei"), 1),
            True,
        ),
        (
            "34_frontier_leg_gas_cost_tampered",
            lambda d: _inc_dec_str(
                d, ("deposit_sweep", -1, "frontier", 0, STRATEGY_EKUBO_DIRECT_ONLY, "gas_cost_wei")
            ),
            True,
        ),
        (
            "35_frontier_leg_net_profit_tampered",
            lambda d: _inc_dec_str(
                d,
                ("deposit_sweep", -1, "frontier", 0, STRATEGY_EKUBO_DIRECT_ONLY, "net_profit_wei"),
            ),
            True,
        ),
        (
            "36_frontier_leg_breakeven_tampered",
            lambda d: _inc_dec_str(
                d,
                (
                    "deposit_sweep",
                    -1,
                    "frontier",
                    0,
                    STRATEGY_EKUBO_DIRECT_ONLY,
                    "breakeven_base_fee_wei",
                ),
            ),
            True,
        ),
        (
            "37_frontier_leg_dynamic_gas_tampered",
            lambda d: _set_path(
                d,
                ("deposit_sweep", -1, "frontier", 0, STRATEGY_EKUBO_DIRECT_ONLY, "effective_gas"),
                d["deposit_sweep"][-1]["frontier"][0][STRATEGY_EKUBO_DIRECT_ONLY]["effective_gas"]
                + 1,
            ),
            True,
        ),
        ("38_frontier_winner_tampered", _flip_winner, True),
        (
            "39_deposit_crossover_tampered",
            lambda d: _inc_dec_str(
                d, ("deposit_sweep", -1, "dual_vs_single_crossover_base_fee_wei"), 1
            ),
            True,
        ),
        (
            "40_live_actionability_tampered",
            lambda d: _set_path(
                d,
                ("live_deposit_pool_assessment", "live_actionability"),
                ACTIONABILITY_PROFITABLE_SINGLE_TX_EKUBO,
            ),
            True,
        ),
        (
            "41_summary_cell_count_tampered",
            lambda d: _set_path(
                d, ("summary", "frontier_cell_count"), d["summary"]["frontier_cell_count"] + 1
            ),
            True,
        ),
        (
            "42_telemetry_cells_count_tampered",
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
def test_tamper_matrix_42_cases_fail_closed(
    tamper_baseline: dict[str, Any],
    case_name: str,
    mutator: Callable[[dict[str, Any]], object],
    reseal_after: bool,
) -> None:
    mutated = mutator(copy.deepcopy(tamper_baseline))
    if reseal_after:
        assert isinstance(mutated, dict)
        mutated = _reseal(mutated)
    assert verify_live_deposit_regime_report(mutated) is False, f"{case_name} unexpectedly verified"
    if isinstance(mutated, Mapping):
        with pytest.raises(ValueError, match="unverified or tampered"):
            render_live_deposit_regime_markdown(mutated)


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
    drill = _make_osaka_whale_drill()

    # 1. Bit-exact backward compatibility at min_dual_leg_reth_wei == 0 (omitted from parameters).
    rep_omitted = analyze_live_deposit_regime(
        probe,
        pools,
        live_deposit_pool_wei=WAVE55_LIVE_DEPOSIT_POOL_WEI,
        osaka_whale_drill=drill,
        ekubo_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        bridge=rust_bridge,
        verify_python_parity=True,
        perf_counter_ns=_make_deterministic_perf_clock(),
    )
    rep_zero = analyze_live_deposit_regime(
        probe,
        pools,
        live_deposit_pool_wei=WAVE55_LIVE_DEPOSIT_POOL_WEI,
        osaka_whale_drill=drill,
        ekubo_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        min_dual_leg_reth_wei=DEFAULT_MIN_DUAL_LEG_RETH_WEI,
        bridge=rust_bridge,
        verify_python_parity=True,
        perf_counter_ns=_make_deterministic_perf_clock(),
    )
    assert verify_live_deposit_regime_report(rep_omitted) is True
    assert verify_live_deposit_regime_report(rep_zero) is True
    assert "min_dual_leg_reth_wei" not in rep_omitted["parameters"]
    assert "min_dual_leg_reth_wei" not in rep_zero["parameters"]
    assert canonical_json(rep_omitted) == canonical_json(rep_zero)
    assert rep_omitted["report_sha256"] == rep_zero["report_sha256"]
    assert "Min Dual-Leg Floor" not in render_live_deposit_regime_markdown(rep_omitted)

    # 2. All 4 (tick_gas in {0, 3305}) x (floor in {0, 0.1 rETH}) combos: 0-wei Rust == Python.
    for tick_gas in (0, CALIBRATED_TICK_GAS):
        for floor_wei in (0, RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI):
            r_rust = analyze_live_deposit_regime(
                probe,
                pools,
                live_deposit_pool_wei=WAVE55_LIVE_DEPOSIT_POOL_WEI,
                osaka_whale_drill=drill,
                ekubo_per_crossed_tick_gas=tick_gas,
                wsteth_per_crossed_tick_gas=tick_gas,
                min_dual_leg_reth_wei=floor_wei,
                bridge=rust_bridge,
                verify_python_parity=True,
                perf_counter_ns=_make_deterministic_perf_clock(),
            )
            r_py = analyze_live_deposit_regime(
                probe,
                pools,
                live_deposit_pool_wei=WAVE55_LIVE_DEPOSIT_POOL_WEI,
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
            assert verify_live_deposit_regime_report(r_rust) is True
            assert verify_live_deposit_regime_report(r_py) is True
            assert r_rust["provenance"]["compute_backend"] == COMPUTE_BACKEND_RUST
            assert r_py["provenance"]["compute_backend"] == COMPUTE_BACKEND_PYTHON_FALLBACK
            assert (
                r_rust["provenance"]["rust_result_sha256"]
                == r_py["provenance"]["rust_result_sha256"]
            )
            assert r_rust["parameters"] == r_py["parameters"]
            assert r_rust["deposit_sweep"] == r_py["deposit_sweep"]
            assert r_rust["live_deposit_pool_assessment"] == r_py["live_deposit_pool_assessment"]
            assert r_rust["summary"] == r_py["summary"]
            if floor_wei == 0:
                assert "min_dual_leg_reth_wei" not in r_rust["parameters"]
            else:
                assert type(r_rust["parameters"]["min_dual_leg_reth_wei"]) is str
                assert r_rust["parameters"]["min_dual_leg_reth_wei"] == str(floor_wei)
                for row in r_rust["deposit_sweep"]:
                    max_burn = int(row["max_burnable_reth_wei"], 10)
                    for cell in row["frontier"]:
                        dl = cell[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
                        if dl["feasible"] is True:
                            assert max_burn >= 2 * floor_wei
                            assert int(dl["ekubo_reth_burned_wei"], 10) >= floor_wei
                            assert int(dl["wsteth_reth_burned_wei"], 10) >= floor_wei
                md_text = render_live_deposit_regime_markdown(r_rust)
                assert "Min Dual-Leg Floor" in md_text
                assert "0.100000 rETH" in md_text
                assert f"`{floor_wei}` wei" in md_text

    # 3. Tiny sizes (< 0.2 rETH): 1 wei (0 burnable), 2 wei (1 wei rETH), 730 Gwei, 0.20 ETH.
    tiny_ref_surges = (
        2,  # 1 wei max_burnable_reth
        730 * GWEI,  # ~619e9 wei rETH
        200_000_000_000_000_000,  # 0.20 ETH -> ~0.1696 rETH (< 0.2 rETH!)
        24 * WAD,
    )
    rep_tiny_rust = analyze_live_deposit_regime(
        probe,
        pools,
        live_deposit_pool_wei=1,  # 0 burnable rETH
        reference_surges_eth_wei=tiny_ref_surges,
        ekubo_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        min_dual_leg_reth_wei=RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
        bridge=rust_bridge,
        verify_python_parity=True,
    )
    rep_tiny_py = analyze_live_deposit_regime(
        probe,
        pools,
        live_deposit_pool_wei=1,
        reference_surges_eth_wei=tiny_ref_surges,
        ekubo_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        min_dual_leg_reth_wei=RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
        bridge=None,
        allow_python_fallback=True,
    )
    assert verify_live_deposit_regime_report(rep_tiny_rust) is True
    assert verify_live_deposit_regime_report(rep_tiny_py) is True
    assert rep_tiny_rust["deposit_sweep"] == rep_tiny_py["deposit_sweep"]
    tiny_checked = 0
    for row in rep_tiny_rust["deposit_sweep"]:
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

    # 4. Wave 58/59 7 ETH at 0.069 Gwei dust-leg flip -> ekubo_direct_only!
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
    sweep_7 = (1 * WAD, 5 * WAD, 7 * WAD, 10 * WAD, 24 * WAD, 48 * WAD, 72 * WAD)
    rep_7_no_floor = analyze_live_deposit_regime(
        probe_7,
        pools_7,
        live_deposit_pool_wei=7 * WAD,
        reference_surges_eth_wei=sweep_7,
        ekubo_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        min_dual_leg_reth_wei=0,
        bridge=rust_bridge,
        verify_python_parity=True,
    )
    rep_7_floor = analyze_live_deposit_regime(
        probe_7,
        pools_7,
        live_deposit_pool_wei=7 * WAD,
        reference_surges_eth_wei=sweep_7,
        ekubo_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        min_dual_leg_reth_wei=RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
        bridge=rust_bridge,
        verify_python_parity=True,
    )
    assert verify_live_deposit_regime_report(rep_7_no_floor) is True
    assert verify_live_deposit_regime_report(rep_7_floor) is True

    assess_no = rep_7_no_floor["live_deposit_pool_assessment"]
    assess_fl = rep_7_floor["live_deposit_pool_assessment"]
    assert assess_no["live_winner"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    assert assess_no["live_actionability"] == ACTIONABILITY_PROFITABLE_DUAL_DEEP_2TX
    assert assess_no["dual_vs_single_crossover_base_fee_wei"] is not None
    assert int(assess_no["dual_vs_single_crossover_base_fee_wei"], 10) > 69_000_000
    assert assess_no["smallest_dual_2tx_winning_reference_deposit_wei"] == str(1 * WAD)

    row_7_no = next(
        r for r in rep_7_no_floor["deposit_sweep"] if r["deposit_eth_wei"] == str(7 * WAD)
    )
    live_cell_7_no = next(c for c in row_7_no["frontier"] if c["is_live_base_fee"] is True)
    assert (
        int(live_cell_7_no[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]["wsteth_reth_burned_wei"], 10)
        < RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI
    )

    assert assess_fl["live_winner"] == STRATEGY_EKUBO_DIRECT_ONLY
    assert assess_fl["live_actionability"] == ACTIONABILITY_PROFITABLE_SINGLE_TX_EKUBO
    assert assess_fl["dual_vs_single_crossover_base_fee_wei"] is None
    assert assess_fl["smallest_dual_2tx_winning_reference_deposit_wei"] == str(24 * WAD)
    row_10_no = next(
        r for r in rep_7_no_floor["deposit_sweep"] if r["deposit_eth_wei"] == str(10 * WAD)
    )
    row_10_fl = next(
        r for r in rep_7_floor["deposit_sweep"] if r["deposit_eth_wei"] == str(10 * WAD)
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
            analyze_live_deposit_regime(
                probe_7,
                pools_7,
                live_deposit_pool_wei=7 * WAD,
                min_dual_leg_reth_wei=bad_val,  # type: ignore[arg-type]
                bridge=rust_bridge,
            )

    # 6. CLI --min-dual-leg-reth-wei parsing, forwarding, and pre-I/O refusal.
    p_probe = tmp_path.joinpath("probe7.json")
    p_pools = tmp_path.joinpath("pools7.json")
    p_probe.write_bytes(canonical_json(probe_7))
    p_pools.write_bytes(canonical_json(pools_7))

    out_floor_json = tmp_path.joinpath("regime_floor.json")
    out_floor_md = tmp_path.joinpath("regime_floor.md")
    rc_fl = regime_cli.main(
        [
            "--cl-probe-json",
            str(p_probe),
            "--wsteth-pools-json",
            str(p_pools),
            "--live-deposit-pool-eth",
            "7",
            "--reference-surges-eth",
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
    assert verify_live_deposit_regime_report(loaded_fl) is True
    assert loaded_fl["parameters"]["min_dual_leg_reth_wei"] == str(
        RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI
    )
    assert loaded_fl["live_deposit_pool_assessment"]["live_winner"] == STRATEGY_EKUBO_DIRECT_ONLY
    md_disk = out_floor_md.read_text(encoding="utf-8")
    assert "Min Dual-Leg Floor" in md_disk
    assert "0.100000 rETH" in md_disk

    out_zero_json = tmp_path.joinpath("regime_zero.json")
    rc_z = regime_cli.main(
        [
            "--cl-probe-json",
            str(p_probe),
            "--wsteth-pools-json",
            str(p_pools),
            "--live-deposit-pool-eth",
            "7",
            "--min-dual-leg-reth-wei",
            "0",
            "--output-json",
            str(out_zero_json),
        ],
        bridge=rust_bridge,
    )
    assert rc_z == 0
    loaded_z = strict_json_loads(out_zero_json.read_bytes())
    assert verify_live_deposit_regime_report(loaded_z) is True
    assert "min_dual_leg_reth_wei" not in loaded_z["parameters"]

    # Invalid CLI --min-dual-leg-reth-wei refused pre-I/O with argparse exit code 2.
    for bad_arg in ("-1", "1.5", "1e17", "+10", "abc", str(MAX_MIN_DUAL_LEG_RETH_WEI + 1)):
        with pytest.raises(SystemExit) as exc_info:
            regime_cli.main(
                [
                    "--cl-probe-json",
                    str(tmp_path.joinpath("does_not_exist_probe.json")),
                    "--wsteth-pools-json",
                    str(tmp_path.joinpath("does_not_exist_pools.json")),
                    "--live-deposit-pool-eth",
                    "7",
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
    parsed = regime_cli.build_arg_parser().parse_args(
        [
            "--cl-probe-json",
            str(tmp_path.joinpath("missing_probe.json")),
            "--wsteth-pools-json",
            str(tmp_path.joinpath("missing_pools.json")),
            "--live-deposit-pool-eth",
            "7",
            "--output-json",
            str(tmp_path.joinpath("never_written2.json")),
        ]
    )
    for bad_ns_val in (True, -1, MAX_MIN_DUAL_LEG_RETH_WEI + 1):
        parsed.min_dual_leg_reth_wei = bad_ns_val
        with pytest.raises(ValueError, match="--min-dual-leg-reth-wei"):
            regime_cli.execute_cli(parsed, bridge=rust_bridge)


def _build_floor_tamper_baseline(rust_bridge: FastpathBridge) -> dict[str, Any]:
    probe = _make_cl_probe(ekubo_liquidity=6_000 * WAD)
    pools = _make_wsteth_pools_snapshot(multi_v4=True)
    drill = _make_osaka_whale_drill()
    rep = analyze_live_deposit_regime(
        probe,
        pools,
        live_deposit_pool_wei=730 * GWEI,  # tiny (< 0.2 rETH) row for tamper #13!
        reference_surges_eth_wei=(1 * WAD, 24 * WAD, 72 * WAD),
        osaka_whale_drill=drill,
        ekubo_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=CALIBRATED_TICK_GAS,
        min_dual_leg_reth_wei=RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
        bridge=rust_bridge,
        verify_python_parity=True,
    )
    assert verify_live_deposit_regime_report(rep) is True
    return rep


def _floor_tamper_cases() -> list[tuple[str, Callable[[dict[str, Any]], object], bool]]:
    """Return 14 distinct fail-closed tamper cases for min_dual_leg_reth_wei."""

    def _set_param(d: dict[str, Any], val: Any) -> dict[str, Any]:
        d["parameters"]["min_dual_leg_reth_wei"] = val
        return d

    def _tamper_leg_below_floor(d: dict[str, Any], *, target_leg: str) -> dict[str, Any]:
        floor = int(d["parameters"]["min_dual_leg_reth_wei"], 10)
        whale_row = d["deposit_sweep"][-1]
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
        tiny_row = d["deposit_sweep"][0]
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
        whale_row = d["deposit_sweep"][-1]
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
    assert verify_live_deposit_regime_report(mutated) is False, f"{case_name} unexpectedly verified"
    if isinstance(mutated, Mapping):
        with pytest.raises(ValueError, match="unverified or tampered"):
            render_live_deposit_regime_markdown(mutated)
    # Prove leg-floor cases 11-13 are isolated specifically by the min_dual_leg_reth_wei check.
    if case_name.startswith(("11_", "12_", "13_")):
        assert isinstance(mutated, dict)
        without_floor = copy.deepcopy(mutated)
        without_floor["parameters"].pop("min_dual_leg_reth_wei")
        assert verify_live_deposit_regime_report(_reseal(without_floor)) is True
