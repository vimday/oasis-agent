"""Differential 0-wei parity, fail-closed, anti-self-bid, and latency tests for
the compiled single-FFI Rust Disjoint Dual-Deep 2-tx Whale Split & Arbitrator kernel
(``oasis_evaluate_reth_dual_deep_2tx_json`` / ``FastpathBridge.evaluate_reth_dual_deep_2tx``).
"""

import copy
import ctypes
import json
import statistics
import time
from collections.abc import Mapping
from typing import Any

import pytest

from oasis_agent.fastpath import reth_wsteth_quoter as q2
from oasis_agent.fastpath.bridge import (
    FastpathBridge,
    FastpathCallError,
    FastpathUnavailableError,
    _decode_reth_dual_deep_2tx_result,
    _sanitize_reth_dual_deep_2tx_value,
)
from oasis_agent.fastpath.burn_competition import RETH_TOKEN
from oasis_agent.fastpath.cl_depth_quote import (
    calculate_univ4_swap_fee,
    ekubo_tick_to_fixed_sqrt_ratio_x128,
)
from oasis_agent.fastpath.cl_multitick_router import TickLiquidityDelta
from oasis_agent.fastpath.ekubo_math import EKUBO_CORE, EKUBO_ETH_RETH_VENUE, ekubo_to_fixed_x128
from oasis_agent.fastpath.reth_dual_deep_whale import (
    DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS,
    DEFAULT_BASE_FEES_WEI,
    DEFAULT_BRIBE_SHARE_BPS,
    DEFAULT_EKUBO_0D_GAS,
    DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
    DEFAULT_MIN_NET_PROFIT_WEI,
    DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI,
    DEFAULT_SEQUENTIAL_2TX_GAS,
    DEFAULT_SPLIT_GRID_STEPS,
    DEFAULT_SURGE_DEPOSITS_ETH_WEI,
    DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
    DEFAULT_WSTETH_TWO_HOP_0D_GAS,
    DUAL_DEEP_2TX_PLAN_SCHEMA,
    MAX_PER_CROSSED_TICK_GAS,
    OSAKA_WHALE_DRILL_SCHEMA,
    RUST_DUAL_DEEP_2TX_SCHEMA,
    STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL,
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
    STRATEGY_EKUBO_DIRECT_ONLY,
    STRATEGY_WSTETH_TWO_HOP_ONLY,
    WINNER_NONE_PROFITABLE,
    analyze_dual_deep_whale_splits,
    build_rust_dual_deep_2tx_request,
    evaluate_dual_deep_whale_splits_rust,
    render_dual_deep_whale_markdown,
    seal_wsteth_pools_snapshot,
    select_single_vs_dual_deep_2tx_plan,
    verify_dual_deep_whale_report,
)
from oasis_agent.fastpath.reth_split_backtest import PROBE_SCHEMA, compute_probe_report_sha256
from oasis_agent.fastpath.reth_wsteth_hop import (
    UNIV4_POOL_MANAGER,
    WSTETH_AMOUNT_UNIT,
    WSTETH_TOKEN,
    ZERO_ADDRESS,
)
from oasis_agent.models.common import canonical_json, sha256_hex

WAD = 10**18
GWEI = 10**9
WAVE49_EXCHANGE_RATE_WAD = 1_178_845_000_000_000_000
WAVE49_BLOCK_NUMBER = 26_747_144
WAVE49_BLOCK_HASH = "0x" + "ce" * 32
EKUBO_DIRECT_POOL_ID = "0x964a1828ae0e55c939c302b3647a65d77f93f950f14723c0ddbc9e7479758116"


@pytest.fixture(scope="module")
def bridge() -> FastpathBridge:
    try:
        instance = FastpathBridge()
    except FastpathUnavailableError as exc:
        pytest.skip(f"liboasis_core shared library not built: {exc}")
    if instance._eval_reth_dual_deep_2tx_fn is None:
        pytest.skip("liboasis_core is missing oasis_evaluate_reth_dual_deep_2tx_json export")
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


def _assert_locked_flags(record: Mapping[str, Any]) -> None:
    assert record["shadow_only"] is True
    assert record["execution_eligible"] is False
    assert record["release_permitted"] is False
    assert record["promotion_evaluated"] is False
    assert record["counts_toward_direct_5bps_gate"] is False


def _encode_ekubo_raw_mid(tick: int) -> int:
    lo = ekubo_tick_to_fixed_sqrt_ratio_x128(tick)
    hi = ekubo_tick_to_fixed_sqrt_ratio_x128(tick + 1)
    mid = (lo + hi) // 2
    bits = 1
    shift = 2 + 32 * bits
    return (bits << 94) | (mid >> shift)


def _make_cl_probe(
    *,
    exchange_rate_wad: int = WAVE49_EXCHANGE_RATE_WAD,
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
            "pool_id": EKUBO_DIRECT_POOL_ID,
            "spot_rate_wad": "1156600000000000000",
            "sqrt_ratio_raw": str(raw_sqrt),
            "status": "ok",
            "tick": ekubo_tick,
            "tick_spacing": 1000,
            "usable": True,
            "venue": EKUBO_ETH_RETH_VENUE,
        },
    ]
    deltas_by_venue: dict[str, list[dict[str, Any]]] = {
        "univ3_100": [{"tick": 1572, "liquidity_net": "-207230842049758324360"}],
        EKUBO_ETH_RETH_VENUE: ekubo_tick_deltas,
    }
    doc: dict[str, Any] = {
        "schema": PROBE_SCHEMA,
        "chain_id": 1,
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "fault": None,
        "block": {
            "block_number": WAVE49_BLOCK_NUMBER,
            "block_hash": WAVE49_BLOCK_HASH,
            "base_fee_wei": str(200_000_000),
        },
        "exchange_rate_wad": str(exchange_rate_wad),
        "pools": pools,
        "tick_deltas_by_venue": deltas_by_venue,
    }
    doc["report_sha256"] = compute_probe_report_sha256(doc)
    return doc


def _make_wsteth_pools_snapshot(
    *,
    multi_v4: bool = False,
    ekubo_tick: int = -216_750,
    ekubo_liq: int = 80_000 * WAD,
    v4_liq: int = 120_000 * WAD,
    shallow_v4_cap: bool = False,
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
    eff_v4_liq = 18_000 * WAD if shallow_v4_cap else v4_liq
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
        "sqrt_price_x96": "81864668802076715727670314381",
        "tick": 654,
        "liquidity": str(eff_v4_liq),
        "usable": True,
        "status": "ok",
    }
    if shallow_v4_cap:
        # Exhaust liquidity after a narrow tick drop so binary search in max_fillable_up_to fires.
        v4_primary_ticks = [
            TickLiquidityDelta(tick=650, liquidity_net=eff_v4_liq),
        ]
    else:
        v4_l1 = (eff_v4_liq * 4) // 5
        v4_l2 = (eff_v4_liq * 3) // 5
        v4_l3 = (eff_v4_liq * 2) // 5
        v4_primary_ticks = [
            TickLiquidityDelta(tick=654, liquidity_net=eff_v4_liq - v4_l1),
            TickLiquidityDelta(tick=650, liquidity_net=v4_l1 - v4_l2),
            TickLiquidityDelta(tick=640, liquidity_net=v4_l2 - v4_l3),
            TickLiquidityDelta(tick=600, liquidity_net=v4_l3),
        ]

    if not multi_v4:
        return seal_wsteth_pools_snapshot(
            ekubo_eth_wsteth_pool=ek_state,
            univ4_wsteth_reth_pool=v4_primary,
            ekubo_eth_wsteth_ticks=ek_ticks,
            univ4_wsteth_reth_ticks=v4_primary_ticks,
            block_number=WAVE49_BLOCK_NUMBER,
            block_hash=WAVE49_BLOCK_HASH,
        )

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
    return seal_wsteth_pools_snapshot(
        ekubo_eth_wsteth_pool=ek_state,
        univ4_wsteth_reth_pools=[v4_primary, v4_secondary],
        ekubo_eth_wsteth_ticks=ek_ticks,
        univ4_wsteth_reth_ticks_by_pool={
            q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: v4_primary_ticks,
            q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: [
                TickLiquidityDelta(tick=650, liquidity_net=8_000 * WAD)
            ],
        },
        block_number=WAVE49_BLOCK_NUMBER,
        block_hash=WAVE49_BLOCK_HASH,
    )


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
            "fork_block_number": WAVE49_BLOCK_NUMBER,
            "fork_block_hash": WAVE49_BLOCK_HASH,
            "exchange_rate_wad": str(WAVE49_EXCHANGE_RATE_WAD),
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


def _reseal_rust_response(doc: Mapping[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in doc.items() if k != "result_sha256"}
    return {**body, "result_sha256": sha256_hex(canonical_json(body))}


# ---------------------------------------------------------------------------
# 1. Exact 0-wei bit-for-bit Rust vs Python parity across regimes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("multi_v4", [False, True])
def test_rust_vs_python_0_wei_exact_parity_default_matrix(
    bridge: FastpathBridge, multi_v4: bool
) -> None:
    """Full 6 surges x 5 base fees matrix matches Python to 0 wei on every single field."""
    probe = _make_cl_probe()
    pools = _make_wsteth_pools_snapshot(multi_v4=multi_v4)

    rust_res = evaluate_dual_deep_whale_splits_rust(
        bridge,
        cl_probe=probe,
        wsteth_pools=pools,
        verify_python_parity=True,
    )
    py_report = analyze_dual_deep_whale_splits(
        cl_probe=probe,
        wsteth_pools=pools,
    )

    _assert_no_floats(rust_res)
    _assert_locked_flags(rust_res)
    _assert_locked_flags(rust_res["summary"])
    assert rust_res["schema"] == RUST_DUAL_DEEP_2TX_SCHEMA
    assert rust_res["capacity_diagnostics"] == py_report["capacity_diagnostics"]
    assert rust_res["per_surge_results"] == py_report["per_surge_results"]
    assert rust_res["summary"] == py_report["summary"]

    # Independent canonical SHA-256 verification.
    body = {k: v for k, v in rust_res.items() if k != "result_sha256"}
    assert sha256_hex(canonical_json(body)) == rust_res["result_sha256"]

    # Permuting input surge & base_fee ordering produces bit-identical result_sha256.
    rust_rev = evaluate_dual_deep_whale_splits_rust(
        bridge,
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposits_eth_wei=tuple(reversed(DEFAULT_SURGE_DEPOSITS_ETH_WEI)),
        base_fees_wei=tuple(reversed(DEFAULT_BASE_FEES_WEI)),
    )
    assert rust_rev["result_sha256"] == rust_res["result_sha256"]
    assert rust_rev == rust_res


@pytest.mark.parametrize("grid_steps", [4, 15, 40, 100])
def test_rust_vs_python_0_wei_parity_across_grid_steps_and_shallow_capacity_walls(
    bridge: FastpathBridge, grid_steps: int
) -> None:
    """Exercise shallow capacity walls (binary search in max_fillable_up_to) & grid sizes."""
    probe = _make_cl_probe(ekubo_liquidity=6_000 * WAD)
    pools = _make_wsteth_pools_snapshot(multi_v4=True, shallow_v4_cap=True)

    rust_res = evaluate_dual_deep_whale_splits_rust(
        bridge,
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposits_eth_wei=(5 * WAD, 24 * WAD, 72 * WAD, 120 * WAD),
        base_fees_wei=(0, 200_000_000, 10 * GWEI, 500 * GWEI),
        split_grid_steps=grid_steps,
        verify_python_parity=True,
    )
    _assert_no_floats(rust_res)
    _assert_locked_flags(rust_res)
    cap = rust_res["capacity_diagnostics"]
    # Confirm binary search hit real pool depth ceilings strictly below max_surge_burnable.
    assert int(cap["ekubo_direct_max_fillable_reth_wei"], 10) < int(
        cap["max_surge_burnable_reth_wei"], 10
    )
    assert int(cap["wsteth_two_hop_max_fillable_reth_wei"], 10) < int(
        cap["max_surge_burnable_reth_wei"], 10
    )


def test_rust_vs_python_0_wei_parity_osaka_drill_gas_overrides_and_winner_flip(
    bridge: FastpathBridge,
) -> None:
    """Verify Osaka drill gas calibration, explicit overrides, bribe tiers & 1-tx winner flips."""
    probe = _make_cl_probe(ekubo_liquidity=45_000 * WAD, ekubo_tick=-145_500)
    pools = _make_wsteth_pools_snapshot(multi_v4=False, ekubo_liq=60_000 * WAD, v4_liq=90_000 * WAD)
    drill = _make_osaka_whale_drill(ekubo_0d_gas=221_400, wsteth_0d_gas=331_800)

    # 1. Osaka drill calibrated gas + custom bribe share + custom threshold.
    res_drill = evaluate_dual_deep_whale_splits_rust(
        bridge,
        cl_probe=probe,
        wsteth_pools=pools,
        osaka_whale_drill=drill,
        exchange_rate_wad_override=1_180_000_000_000_000_000,
        surge_deposits_eth_wei=(12 * WAD, 48 * WAD, 109 * WAD),
        base_fees_wei=(0, 50_000_000, 10 * GWEI, 250 * GWEI),
        bribe_share_bps=9_500,
        min_net_profit_wei=10**14,
        recommend_1tx_savings_threshold_wei=5 * 10**14,
        verify_python_parity=True,
    )
    assert res_drill["parameters"]["ekubo_0d_gas"] == 221_400
    assert res_drill["parameters"]["wsteth_two_hop_0d_gas"] == 331_800
    assert res_drill["parameters"]["sequential_2tx_gas"] == 221_400 + 331_800
    assert res_drill["parameters"]["exchange_rate_wad"] == "1180000000000000000"

    # 2. Construct an exact counterfactual 1-tx winner flip via explicit gas & base_fee.
    probe_flip = _make_cl_probe(ekubo_liquidity=24_000 * WAD, ekubo_tick=-145_500)
    base_eval = evaluate_dual_deep_whale_splits_rust(
        bridge,
        cl_probe=probe_flip,
        wsteth_pools=pools,
        surge_deposits_eth_wei=(72 * WAD,),
        base_fees_wei=(0,),
    )
    strats_0 = base_eval["per_surge_results"][0]["regimes"][0]["strategies"]
    ek_gross = int(strats_0[STRATEGY_EKUBO_DIRECT_ONLY]["gross_profit_wei"], 10)
    ws_gross = int(strats_0[STRATEGY_WSTETH_TWO_HOP_ONLY]["gross_profit_wei"], 10)
    dual_gross = int(strats_0[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]["gross_profit_wei"], 10)
    best_single_gas = (
        DEFAULT_EKUBO_0D_GAS if ek_gross >= ws_gross else DEFAULT_WSTETH_TWO_HOP_0D_GAS
    )
    gross_edge = dual_gross - max(ek_gross, ws_gross)
    assert gross_edge > 0
    # Choose base_fee so 2-tx extra gas exceeds gross_edge while 1-tx extra gas is below it!
    extra_2tx = DEFAULT_SEQUENTIAL_2TX_GAS - best_single_gas
    extra_1tx = DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS - best_single_gas
    bf_low = gross_edge // extra_2tx + 1
    bf_high = gross_edge // extra_1tx - 1
    assert bf_low <= bf_high
    flip_bf = (bf_low + bf_high) // 2

    res_flip = evaluate_dual_deep_whale_splits_rust(
        bridge,
        cl_probe=probe_flip,
        wsteth_pools=pools,
        surge_deposits_eth_wei=(72 * WAD,),
        base_fees_wei=(flip_bf,),
        recommend_1tx_savings_threshold_wei=10 * WAD,  # huge so ONLY flip triggers recommend
        verify_python_parity=True,
    )
    reg_flip = res_flip["per_surge_results"][0]["regimes"][0]
    assert reg_flip["winner_deployable_today"] in (
        STRATEGY_EKUBO_DIRECT_ONLY,
        STRATEGY_WSTETH_TWO_HOP_ONLY,
    )
    assert (
        reg_flip["winner_with_counterfactual_1tx"] == STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL
    )
    assert reg_flip["counterfactual_1tx_flips_winner"] is True
    assert res_flip["summary"]["counterfactual_1tx_winner_flip_count"] == 1
    assert res_flip["summary"]["recommend_new_1tx_contract_entrypoint"] is True


def test_rust_direct_ffi_infeasible_venue_and_default_2tx_gas(bridge: FastpathBridge) -> None:
    """Direct bridge call covers omitted sequential_2tx_gas and unusable wstETH leg."""
    probe = _make_cl_probe()
    pools = _make_wsteth_pools_snapshot(multi_v4=False)
    wire = build_rust_dual_deep_2tx_request(
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposits_eth_wei=(24 * WAD,),
        base_fees_wei=(100_000_000,),
    )
    wire.pop("sequential_2tx_gas")
    wire["univ4_wsteth_reth_pools"][0]["usable"] = False

    res = bridge.evaluate_reth_dual_deep_2tx(wire)
    _assert_no_floats(res)
    _assert_locked_flags(res)
    assert res["parameters"]["sequential_2tx_gas"] == DEFAULT_SEQUENTIAL_2TX_GAS
    assert res["capacity_diagnostics"]["wsteth_two_hop_max_fillable_reth_wei"] == "0"
    reg = res["per_surge_results"][0]["regimes"][0]
    assert reg["strategies"][STRATEGY_WSTETH_TWO_HOP_ONLY]["feasible"] is False
    assert reg["strategies"][STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]["feasible"] is False
    assert reg["winner_deployable_today"] == STRATEGY_EKUBO_DIRECT_ONLY
    assert res["summary"]["dual_2tx_wins_count"] == 0


# ---------------------------------------------------------------------------
# 2. select_single_vs_dual_deep_2tx_plan & strict anti-self-bid dominance
# ---------------------------------------------------------------------------


def test_select_single_vs_dual_deep_2tx_plan_and_strict_anti_self_bid(
    bridge: FastpathBridge,
) -> None:
    """Prove dual_2tx wins strictly, single venue wins small surges, and ties preserve incumbent."""
    # Deep Ekubo top tick beats wstETH + dual on 24 ETH, then loses to dual_2tx on 109 ETH.
    ek_tick = -145_500
    active_lower = (ek_tick // 1_000) * 1_000
    deltas = [
        {"tick": active_lower - 2_000, "liquidity_net": str(10_000 * WAD)},
        {"tick": active_lower - 1_000, "liquidity_net": str(10_000 * WAD)},
        {"tick": active_lower, "liquidity_net": str(40_000 * WAD)},
    ]
    probe = _make_cl_probe(
        ekubo_liquidity=60_000 * WAD, ekubo_tick=ek_tick, ekubo_tick_deltas=deltas
    )
    pools = _make_wsteth_pools_snapshot(multi_v4=True)

    # 1. Large surge (109 ETH): dual_deep_sequential_2tx strictly beats internal single venues.
    plan_large = select_single_vs_dual_deep_2tx_plan(
        bridge,
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposit_eth_wei=109 * WAD,
        base_fee_wei=200_000_000,
        verify_python_parity=True,
    )
    _assert_no_floats(plan_large)
    _assert_locked_flags(plan_large)
    assert plan_large["schema"] == DUAL_DEEP_2TX_PLAN_SCHEMA
    assert plan_large["selected_plan"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    assert plan_large["tx_count"] == 2
    assert plan_large["ekubo_reth_wei"] > 0
    assert plan_large["wsteth_reth_wei"] > 0
    assert plan_large["total_reth_wei"] == (
        plan_large["ekubo_reth_wei"] + plan_large["wsteth_reth_wei"]
    )
    assert plan_large["ekubo_share_bps"] + plan_large["wsteth_share_bps"] == 10_000
    assert plan_large["policy_max_bribe_wei"] > 0
    assert plan_large["dual_2tx_gain_vs_incumbent_wei"] > 0
    assert plan_large["anti_self_bid_passed"] is True
    assert plan_large["anti_self_bid_reason"] == "dual_2tx_strictly_dominates_incumbent"
    body_l = {k: v for k, v in plan_large.items() if k != "plan_sha256"}
    assert sha256_hex(canonical_json(body_l)) == plan_large["plan_sha256"]

    dual_net = plan_large["dual_2tx_net_profit_wei"]

    # 2. Exact 0-wei tie against external light_inventory incumbent -> incumbent preserved!
    plan_tie = select_single_vs_dual_deep_2tx_plan(
        bridge,
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposit_eth_wei=109 * WAD,
        base_fee_wei=200_000_000,
        single_tx_best_net_profit_wei=dual_net,
        single_tx_incumbent_route="light_inventory",
        single_tx_incumbent_policy_max_bribe_wei=dual_net // 2,
    )
    assert plan_tie["selected_plan"] == "light_inventory"
    assert plan_tie["tx_count"] == 1
    assert plan_tie["selected_net_profit_wei"] == dual_net
    assert plan_tie["policy_max_bribe_wei"] == dual_net // 2
    assert plan_tie["dual_2tx_gain_vs_incumbent_wei"] == 0
    assert plan_tie["anti_self_bid_passed"] is True
    assert plan_tie["anti_self_bid_reason"] == "single_tx_incumbent_tie_preserved"

    # 3. External incumbent strictly higher by +1 wei -> external incumbent wins!
    plan_ext_wins = select_single_vs_dual_deep_2tx_plan(
        bridge,
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposit_eth_wei=109 * WAD,
        base_fee_wei=200_000_000,
        single_tx_best_net_profit_wei=dual_net + 1,
        single_tx_incumbent_route="light_inventory",
    )
    assert plan_ext_wins["selected_plan"] == "light_inventory"
    assert plan_ext_wins["tx_count"] == 1
    assert plan_ext_wins["dual_2tx_gain_vs_incumbent_wei"] == -1
    assert plan_ext_wins["anti_self_bid_reason"] == "single_tx_incumbent_dominates_dual_2tx"

    # 4. External incumbent strictly lower by -1 wei -> dual_2tx strictly beats by +1 wei!
    plan_dual_by_1wei = select_single_vs_dual_deep_2tx_plan(
        bridge,
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposit_eth_wei=109 * WAD,
        base_fee_wei=200_000_000,
        single_tx_best_net_profit_wei=dual_net - 1,
        single_tx_incumbent_route="light_inventory",
    )
    assert plan_dual_by_1wei["selected_plan"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    assert plan_dual_by_1wei["tx_count"] == 2
    assert plan_dual_by_1wei["dual_2tx_gain_vs_incumbent_wei"] == 1
    assert plan_dual_by_1wei["anti_self_bid_reason"] == "dual_2tx_strictly_dominates_incumbent"

    # 5. Small surge (5 ETH) where single venue beats 2-tx (2-tx extra gas outweighs split gain).
    plan_small = select_single_vs_dual_deep_2tx_plan(
        bridge,
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposit_eth_wei=5 * WAD,
        base_fee_wei=20 * GWEI,
    )
    assert plan_small["selected_plan"] in (
        STRATEGY_EKUBO_DIRECT_ONLY,
        STRATEGY_WSTETH_TWO_HOP_ONLY,
    )
    assert plan_small["tx_count"] == 1
    assert plan_small["anti_self_bid_reason"] == "single_tx_incumbent_dominates_dual_2tx"

    # 6. Extreme base fee where nothing is profitable -> none_profitable (tx_count == 0).
    plan_none = select_single_vs_dual_deep_2tx_plan(
        bridge,
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposit_eth_wei=24 * WAD,
        base_fee_wei=50_000 * GWEI,
    )
    assert plan_none["selected_plan"] == WINNER_NONE_PROFITABLE
    assert plan_none["tx_count"] == 0
    assert plan_none["selected_net_profit_wei"] == 0
    assert plan_none["policy_max_bribe_wei"] == 0
    assert plan_none["anti_self_bid_reason"] == "no_profitable_plan"


# ---------------------------------------------------------------------------
# 3. Fail-closed validation, sanitizer & tamper rejection matrix
# ---------------------------------------------------------------------------


def test_bridge_and_ffi_reject_malformed_requests(bridge: FastpathBridge) -> None:
    probe = _make_cl_probe()
    pools = _make_wsteth_pools_snapshot(multi_v4=False)
    valid = build_rust_dual_deep_2tx_request(
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposits_eth_wei=(24 * WAD,),
        base_fees_wei=(200_000_000,),
    )

    # Sanitizer rejects floats & disallowed booleans.
    with pytest.raises(TypeError, match="float"):
        _sanitize_reth_dual_deep_2tx_value({"exchange_rate_wad": 1.17}, "request")
    with pytest.raises(TypeError, match="boolean"):
        _sanitize_reth_dual_deep_2tx_value({"bribe_share_bps": True}, "request")

    # Unknown field fails closed at Rust serde boundary.
    bad_unknown = {**valid, "rogue_field": 1}
    with pytest.raises(FastpathCallError, match="unknown field"):
        bridge.evaluate_reth_dual_deep_2tx(bad_unknown)

    # NUL byte in string field fails closed before ctypes call.
    bad_nul = copy.deepcopy(valid)
    bad_nul["ekubo_direct_pool"]["venue"] = EKUBO_ETH_RETH_VENUE + "\x00"
    with pytest.raises(FastpathCallError, match="NUL"):
        bridge.evaluate_reth_dual_deep_2tx(bad_nul)

    # Bounds & uniqueness violations fail closed in Rust.
    bad_cases: list[dict[str, Any]] = [
        {**valid, "surge_deposits_eth_wei": []},
        {**valid, "surge_deposits_eth_wei": [str((i + 1) * WAD) for i in range(33)]},
        {**valid, "surge_deposits_eth_wei": [str(24 * WAD), str(24 * WAD)]},
        {**valid, "base_fees_wei": []},
        {**valid, "base_fees_wei": [str(i) for i in range(17)]},
        {**valid, "base_fees_wei": ["100", "100"]},
        {**valid, "split_grid_steps": 3},
        {**valid, "split_grid_steps": 101},
        {**valid, "bribe_share_bps": 10_001},
        {**valid, "ekubo_0d_gas": 20_999},
        {**valid, "wsteth_two_hop_0d_gas": 20_999},
        {**valid, "sequential_2tx_gas": 41_999},
        {**valid, "atomic_1tx_counterfactual_gas": 20_999},
        {**valid, "exchange_rate_wad": "0"},
        {**valid, "recommend_1tx_savings_threshold_wei": "0"},
        {**valid, "max_ticks_per_pool": 0},
        {**valid, "max_ticks_per_pool": 65},
        {**valid, "univ4_wsteth_reth_pools": []},
    ]
    for bad in bad_cases:
        with pytest.raises(FastpathCallError):
            bridge.evaluate_reth_dual_deep_2tx(bad)


def test_decoder_and_wrapper_reject_tampered_and_unlocked_responses(
    bridge: FastpathBridge,
) -> None:
    probe = _make_cl_probe()
    pools = _make_wsteth_pools_snapshot(multi_v4=False)
    wire = build_rust_dual_deep_2tx_request(
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposits_eth_wei=(24 * WAD, 72 * WAD),
        base_fees_wei=(200_000_000,),
    )
    clean = bridge.evaluate_reth_dual_deep_2tx(wire)

    # 1. Raw tamper breaks result_sha256 in bridge decoder.
    tampered_sha = copy.deepcopy(clean)
    tampered_sha["summary"]["dual_2tx_wins_count"] += 1
    with pytest.raises(FastpathCallError, match="result_sha256 mismatch"):
        _decode_reth_dual_deep_2tx_result(tampered_sha)

    # 2. Unlocked authority flags rejected even when resealed!
    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        bad_root = _reseal_rust_response({**clean, flag: True})
        with pytest.raises(FastpathCallError):
            _decode_reth_dual_deep_2tx_result(bad_root)

        bad_sum = copy.deepcopy(clean)
        bad_sum["summary"][flag] = True
        with pytest.raises(FastpathCallError):
            _decode_reth_dual_deep_2tx_result(_reseal_rust_response(bad_sum))

    # 3. shadow_only=False rejected even when resealed.
    with pytest.raises(FastpathCallError, match="shadow_only"):
        _decode_reth_dual_deep_2tx_result(_reseal_rust_response({**clean, "shadow_only": False}))

    # 4. Wrong schema & extra root key rejected.
    with pytest.raises(FastpathCallError, match="schema"):
        _decode_reth_dual_deep_2tx_result(
            _reseal_rust_response({**clean, "schema": "oasis.wrong.v1"})
        )
    with pytest.raises(FastpathCallError):
        _decode_reth_dual_deep_2tx_result({**clean, "extra_key": 1})

    # 5. Wrapper rejects resealed accounting drift & catches 1-wei parity drift via mock bridge.
    class _TamperedBridge:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def evaluate_reth_dual_deep_2tx(self, _request: Mapping[str, Any]) -> dict[str, Any]:
            return self._payload

    bad_acct = copy.deepcopy(clean)
    strat_2tx = bad_acct["per_surge_results"][0]["regimes"][0]["strategies"][
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    ]
    strat_2tx["net_profit_wei"] = str(int(strat_2tx["net_profit_wei"], 10) + 1)
    with pytest.raises(ValueError, match="failed accounting check"):
        evaluate_dual_deep_whale_splits_rust(
            _TamperedBridge(_reseal_rust_response(bad_acct)),
            cl_probe=probe,
            wsteth_pools=pools,
            surge_deposits_eth_wei=(24 * WAD, 72 * WAD),
            base_fees_wei=(200_000_000,),
        )

    # Corrupt input cl_probe SHA-256 fails closed before FFI.
    bad_probe = copy.deepcopy(probe)
    bad_probe["exchange_rate_wad"] = str(WAVE49_EXCHANGE_RATE_WAD + 1)
    with pytest.raises(ValueError, match="report_sha256"):
        evaluate_dual_deep_whale_splits_rust(
            bridge,
            cl_probe=bad_probe,
            wsteth_pools=pools,
        )


# ---------------------------------------------------------------------------
# 4. Release latency & speedup check
# ---------------------------------------------------------------------------


def test_rust_dual_deep_2tx_is_faster_than_python(bridge: FastpathBridge) -> None:
    """Confirm single-FFI Rust kernel beats Python on full 6-surge x 5-base-fee sweep."""
    probe = _make_cl_probe()
    pools = _make_wsteth_pools_snapshot(multi_v4=True)
    wire = build_rust_dual_deep_2tx_request(
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposits_eth_wei=DEFAULT_SURGE_DEPOSITS_ETH_WEI,
        base_fees_wei=DEFAULT_BASE_FEES_WEI,
        ekubo_0d_gas_override=DEFAULT_EKUBO_0D_GAS,
        wsteth_two_hop_0d_gas_override=DEFAULT_WSTETH_TWO_HOP_0D_GAS,
        sequential_2tx_gas_override=DEFAULT_SEQUENTIAL_2TX_GAS,
        atomic_1tx_counterfactual_gas=DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS,
        bribe_share_bps=DEFAULT_BRIBE_SHARE_BPS,
        split_grid_steps=DEFAULT_SPLIT_GRID_STEPS,
        min_net_profit_wei=DEFAULT_MIN_NET_PROFIT_WEI,
        recommend_1tx_savings_threshold_wei=DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI,
    )

    # Warm once then time.
    rust_warm = bridge.evaluate_reth_dual_deep_2tx(wire)
    t0 = time.perf_counter_ns()
    rust_timed = bridge.evaluate_reth_dual_deep_2tx(wire)
    rust_ns = time.perf_counter_ns() - t0

    t1 = time.perf_counter_ns()
    py_report = analyze_dual_deep_whale_splits(
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposits_eth_wei=DEFAULT_SURGE_DEPOSITS_ETH_WEI,
        base_fees_wei=DEFAULT_BASE_FEES_WEI,
    )
    py_ns = time.perf_counter_ns() - t1

    assert rust_warm["result_sha256"] == rust_timed["result_sha256"]
    assert rust_timed["per_surge_results"] == py_report["per_surge_results"]
    assert rust_timed["summary"] == py_report["summary"]
    assert rust_ns < py_ns, f"expected Rust ({rust_ns} ns) < Python ({py_ns} ns)"


def _make_32_ekubo_30_univ4_fixtures() -> tuple[dict[str, Any], dict[str, Any]]:
    """Build realistic 32-tick Ekubo Direct + 30-tick UniV4 wstETH/rETH snapshot fixtures."""
    ek_tick = -145_500
    ek_raw = _encode_ekubo_raw_mid(ek_tick)
    ek_fixed = ekubo_to_fixed_x128(ek_raw)
    ek_lower = (ek_tick // 1_000) * 1_000
    ek_liqs = [max(2_000 * WAD, (24_000 - i * 650) * WAD) for i in range(32)]
    ek_deltas: list[dict[str, Any]] = []
    for i in range(31, -1, -1):
        tick_val = ek_lower - i * 1_000
        l_above = ek_liqs[i]
        l_below = ek_liqs[i + 1] if i + 1 < 32 else 0
        ek_deltas.append({"tick": tick_val, "liquidity_net": str(l_above - l_below)})
    assert len(ek_deltas) == 32

    probe: dict[str, Any] = {
        "schema": PROBE_SCHEMA,
        "chain_id": 1,
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "fault": None,
        "block": {
            "block_number": 26_748_313,
            "block_hash": "0x" + "ab" * 32,
            "base_fee_wei": "50000000",
        },
        "exchange_rate_wad": str(WAVE49_EXCHANGE_RATE_WAD),
        "pools": [
            {
                "address": EKUBO_CORE,
                "effective_cost_wad": "1157200000000000000",
                "fee_u64": "9223372036854775",
                "fixed_sqrt_ratio_x128": str(ek_fixed),
                "liquidity": str(ek_liqs[0]),
                "orientation": "eth_reth",
                "pool_id": EKUBO_DIRECT_POOL_ID,
                "spot_rate_wad": "1156600000000000000",
                "sqrt_ratio_raw": str(ek_raw),
                "status": "ok",
                "tick": ek_tick,
                "tick_spacing": 1_000,
                "usable": True,
                "venue": EKUBO_ETH_RETH_VENUE,
            }
        ],
        "tick_deltas_by_venue": {EKUBO_ETH_RETH_VENUE: ek_deltas},
    }
    probe["report_sha256"] = compute_probe_report_sha256(probe)

    ws_ek_tick = -216_750
    ws_ek_raw = _encode_ekubo_raw_mid(ws_ek_tick)
    ws_ek_fixed = ekubo_to_fixed_x128(ws_ek_raw)
    ws_ek_lower = (ws_ek_tick // 100) * 100
    ws_ek_liqs = [(80_000 + i * 5_000) * WAD for i in range(16)]
    ws_ek_ticks: list[dict[str, Any]] = []
    for i in range(16):
        l_above = ws_ek_liqs[i]
        l_below = ws_ek_liqs[i + 1] if i + 1 < 16 else 0
        ws_ek_ticks.append(
            {
                "tick": ws_ek_lower - i * 100,
                "liquidity_net": l_above - l_below,
                "initialized": True,
            }
        )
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
        "sqrt_ratio_raw": str(ws_ek_raw),
        "fixed_sqrt_ratio_x128": str(ws_ek_fixed),
        "tick": ws_ek_tick,
        "liquidity": str(ws_ek_liqs[0]),
        "usable": True,
        "status": "ok",
    }

    primary_proto = 102_425
    primary_swap_fee = calculate_univ4_swap_fee(
        q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE, primary_proto, zero_for_one=True
    )
    v4_liqs = [max(5_000 * WAD, (120_000 - i * 3_500) * WAD) for i in range(30)]
    v4_prim_ticks: list[TickLiquidityDelta] = []
    for i in range(30):
        l_above = v4_liqs[i]
        l_below = v4_liqs[i + 1] if i + 1 < 30 else 0
        v4_prim_ticks.append(TickLiquidityDelta(tick=654 - i * 2, liquidity_net=l_above - l_below))
    assert len(v4_prim_ticks) == 30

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
        "sqrt_price_x96": "81864668802076715727670314381",
        "tick": 654,
        "liquidity": str(v4_liqs[0]),
        "usable": True,
        "status": "ok",
    }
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
    pools = seal_wsteth_pools_snapshot(
        ekubo_eth_wsteth_pool=ek_state,
        univ4_wsteth_reth_pools=[v4_primary, v4_secondary],
        ekubo_eth_wsteth_ticks=ws_ek_ticks,
        univ4_wsteth_reth_ticks_by_pool={
            q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: v4_prim_ticks,
            q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: [
                TickLiquidityDelta(tick=650, liquidity_net=4_000 * WAD),
                TickLiquidityDelta(tick=625, liquidity_net=2_000 * WAD),
                TickLiquidityDelta(tick=600, liquidity_net=2_000 * WAD),
            ],
        },
        block_number=26_748_313,
        block_hash="0x" + "ab" * 32,
    )
    return probe, pools


def test_rust_vs_python_0_wei_parity_32_ekubo_30_univ4_multitick_and_latency(
    bridge: FastpathBridge,
) -> None:
    """Verify 0-wei bit-exact parity, canonical SHA-256 & sub-ms release FFI latency
    on a 32-Ekubo-tick + 30-UniV4-tick multi-tick snapshot (single-cell 72 ETH + 30-cell matrix).
    """
    probe, pools = _make_32_ekubo_30_univ4_fixtures()

    # 1. Exact 0-wei parity on single-cell 72 ETH @ 0.05 Gwei and full 30-cell matrix.
    rust_1cell = evaluate_dual_deep_whale_splits_rust(
        bridge,
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposits_eth_wei=(72 * WAD,),
        base_fees_wei=(50_000_000,),
        verify_python_parity=True,
    )
    py_1cell = analyze_dual_deep_whale_splits(
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposits_eth_wei=(72 * WAD,),
        base_fees_wei=(50_000_000,),
    )
    _assert_no_floats(rust_1cell)
    _assert_locked_flags(rust_1cell)
    _assert_locked_flags(rust_1cell["summary"])
    assert rust_1cell["capacity_diagnostics"] == py_1cell["capacity_diagnostics"]
    assert rust_1cell["per_surge_results"] == py_1cell["per_surge_results"]
    assert rust_1cell["summary"] == py_1cell["summary"]
    body_1 = {k: v for k, v in rust_1cell.items() if k != "result_sha256"}
    assert sha256_hex(canonical_json(body_1)) == rust_1cell["result_sha256"]
    reg_1 = rust_1cell["per_surge_results"][0]["regimes"][0]
    assert reg_1["winner_deployable_today"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    assert reg_1["strategies"][STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]["ekubo_ticks_crossed"] >= 3

    rust_30cell = evaluate_dual_deep_whale_splits_rust(
        bridge,
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposits_eth_wei=DEFAULT_SURGE_DEPOSITS_ETH_WEI,
        base_fees_wei=DEFAULT_BASE_FEES_WEI,
        verify_python_parity=True,
    )
    py_30cell = analyze_dual_deep_whale_splits(
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposits_eth_wei=DEFAULT_SURGE_DEPOSITS_ETH_WEI,
        base_fees_wei=DEFAULT_BASE_FEES_WEI,
    )
    _assert_no_floats(rust_30cell)
    _assert_locked_flags(rust_30cell)
    assert rust_30cell["capacity_diagnostics"] == py_30cell["capacity_diagnostics"]
    assert rust_30cell["per_surge_results"] == py_30cell["per_surge_results"]
    assert rust_30cell["summary"] == py_30cell["summary"]
    body_30 = {k: v for k, v in rust_30cell.items() if k != "result_sha256"}
    assert sha256_hex(canonical_json(body_30)) == rust_30cell["result_sha256"]

    # Order-invariance check on full 30-cell matrix.
    rust_30cell_rev = evaluate_dual_deep_whale_splits_rust(
        bridge,
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposits_eth_wei=tuple(reversed(DEFAULT_SURGE_DEPOSITS_ETH_WEI)),
        base_fees_wei=tuple(reversed(DEFAULT_BASE_FEES_WEI)),
    )
    assert rust_30cell_rev["result_sha256"] == rust_30cell["result_sha256"]

    # 2. Release-mode pure C-FFI latency regression assertions (single-cell & 30-cell).
    if "release" not in bridge.lib_path.parts:
        return

    raw_fn = bridge._eval_reth_dual_deep_2tx_fn
    assert raw_fn is not None

    def _measure_ffi_median_ms(
        surges: tuple[int, ...],
        fees: tuple[int, ...],
        expected_sha: str,
        runs: int = 25,
    ) -> float:
        wire = build_rust_dual_deep_2tx_request(
            cl_probe=probe,
            wsteth_pools=pools,
            surge_deposits_eth_wei=surges,
            base_fees_wei=fees,
        )
        sanitized = _sanitize_reth_dual_deep_2tx_value(wire, "request")
        raw_bytes = json.dumps(sanitized, separators=(",", ":")).encode("utf-8")
        # Warmup and verify ok + exact sha256.
        for _ in range(30):
            ptr = raw_fn(raw_bytes)
            assert ptr
            try:
                out_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
            finally:
                bridge._free_fn(ptr)
            assert out_bytes is not None
        parsed = json.loads(out_bytes)
        assert parsed["ok"] is True
        assert parsed["result"]["result_sha256"] == expected_sha

        timings_ns: list[int] = []
        for _ in range(runs):
            t0 = time.perf_counter_ns()
            ptr = raw_fn(raw_bytes)
            assert ptr
            try:
                _ = ctypes.cast(ptr, ctypes.c_char_p).value
            finally:
                bridge._free_fn(ptr)
            timings_ns.append(time.perf_counter_ns() - t0)
        return statistics.median(timings_ns) / 1_000_000.0

    ffi_1cell_ms = _measure_ffi_median_ms((72 * WAD,), (50_000_000,), rust_1cell["result_sha256"])
    ffi_30cell_ms = _measure_ffi_median_ms(
        DEFAULT_SURGE_DEPOSITS_ETH_WEI,
        DEFAULT_BASE_FEES_WEI,
        rust_30cell["result_sha256"],
    )
    assert ffi_1cell_ms < 1.0, (
        f"expected single-cell 72 ETH pure Rust FFI p50 < 1.0 ms, got {ffi_1cell_ms:.3f} ms"
    )
    assert ffi_30cell_ms < 2.5, (
        f"expected 30-cell matrix pure Rust FFI p50 < 2.5 ms, got {ffi_30cell_ms:.3f} ms"
    )


# ---------------------------------------------------------------------------
# 5. Wave 56 Track 2: Cross-tick sensitive dynamic gas calibration (0-wei parity)
# ---------------------------------------------------------------------------


def test_cross_tick_dynamic_gas_default_zero_bit_identical_and_no_extra_keys(
    bridge: FastpathBridge,
) -> None:
    """Default 0 (omitted or explicit) produces bit-identical JSON and hashes with zero new keys."""
    assert DEFAULT_EKUBO_PER_CROSSED_TICK_GAS == 0
    assert DEFAULT_WSTETH_PER_CROSSED_TICK_GAS == 0
    assert MAX_PER_CROSSED_TICK_GAS == 200_000

    probe, pools = _make_32_ekubo_30_univ4_fixtures()

    rust_omitted = evaluate_dual_deep_whale_splits_rust(
        bridge,
        cl_probe=probe,
        wsteth_pools=pools,
        verify_python_parity=True,
    )
    rust_explicit_zero = evaluate_dual_deep_whale_splits_rust(
        bridge,
        cl_probe=probe,
        wsteth_pools=pools,
        ekubo_per_crossed_tick_gas=0,
        wsteth_per_crossed_tick_gas=0,
        verify_python_parity=True,
    )
    assert rust_explicit_zero == rust_omitted
    assert rust_explicit_zero["result_sha256"] == rust_omitted["result_sha256"]

    # Direct FFI call passing explicit 0 values must ALSO produce bit-identical output & hash.
    wire_explicit = build_rust_dual_deep_2tx_request(cl_probe=probe, wsteth_pools=pools)
    assert "ekubo_per_crossed_tick_gas" not in wire_explicit
    assert "wsteth_per_crossed_tick_gas" not in wire_explicit
    wire_with_zeros = {
        **wire_explicit,
        "ekubo_per_crossed_tick_gas": 0,
        "wsteth_per_crossed_tick_gas": 0,
    }
    direct_zero = bridge.evaluate_reth_dual_deep_2tx(wire_with_zeros)
    assert direct_zero == rust_omitted
    assert direct_zero["result_sha256"] == rust_omitted["result_sha256"]

    py_omitted = analyze_dual_deep_whale_splits(cl_probe=probe, wsteth_pools=pools)
    py_explicit_zero = analyze_dual_deep_whale_splits(
        cl_probe=probe,
        wsteth_pools=pools,
        ekubo_per_crossed_tick_gas=0,
        wsteth_per_crossed_tick_gas=0,
    )
    assert py_explicit_zero == py_omitted
    assert py_explicit_zero["report_sha256"] == py_omitted["report_sha256"]
    assert verify_dual_deep_whale_report(py_omitted) is True

    # Zero new serialized keys when both per-tick gas params are 0.
    assert "ekubo_per_crossed_tick_gas" not in rust_omitted["parameters"]
    assert "wsteth_per_crossed_tick_gas" not in rust_omitted["parameters"]
    assert "ekubo_per_crossed_tick_gas" not in py_omitted["parameters"]
    assert "wsteth_per_crossed_tick_gas" not in py_omitted["parameters"]
    assert "ekubo_per_crossed_tick_gas" not in py_omitted["provenance"]["gas_calibration_source"]
    assert "wsteth_per_crossed_tick_gas" not in py_omitted["provenance"]["gas_calibration_source"]
    sample_strats = rust_omitted["per_surge_results"][0]["regimes"][0]["strategies"]
    for s_entry in sample_strats.values():
        assert "wsteth_ticks_crossed" not in s_entry

    plan_omitted = select_single_vs_dual_deep_2tx_plan(
        bridge,
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposit_eth_wei=72 * WAD,
        base_fee_wei=200_000_000,
    )
    plan_zero = select_single_vs_dual_deep_2tx_plan(
        bridge,
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposit_eth_wei=72 * WAD,
        base_fee_wei=200_000_000,
        ekubo_per_crossed_tick_gas=0,
        wsteth_per_crossed_tick_gas=0,
    )
    assert plan_zero == plan_omitted
    assert plan_zero["plan_sha256"] == plan_omitted["plan_sha256"]


@pytest.mark.parametrize(
    ("ek_tick_gas", "ws_tick_gas"),
    [
        (15_000, 18_000),
        (15_000, 0),
        (0, 18_000),
    ],
)
def test_rust_vs_python_0_wei_parity_dynamic_cross_tick_gas_all_30_cells_and_plan(
    bridge: FastpathBridge, ek_tick_gas: int, ws_tick_gas: int
) -> None:
    """Calibrated positive per-crossed-tick gas achieves 0-wei Rust == Python parity on 30 cells."""
    probe, pools = _make_32_ekubo_30_univ4_fixtures()

    rust_res = evaluate_dual_deep_whale_splits_rust(
        bridge,
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposits_eth_wei=DEFAULT_SURGE_DEPOSITS_ETH_WEI,
        base_fees_wei=DEFAULT_BASE_FEES_WEI,
        ekubo_per_crossed_tick_gas=ek_tick_gas,
        wsteth_per_crossed_tick_gas=ws_tick_gas,
        verify_python_parity=True,
    )
    py_report = analyze_dual_deep_whale_splits(
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposits_eth_wei=DEFAULT_SURGE_DEPOSITS_ETH_WEI,
        base_fees_wei=DEFAULT_BASE_FEES_WEI,
        ekubo_per_crossed_tick_gas=ek_tick_gas,
        wsteth_per_crossed_tick_gas=ws_tick_gas,
    )

    _assert_no_floats(rust_res)
    _assert_no_floats(py_report)
    _assert_locked_flags(rust_res)
    _assert_locked_flags(rust_res["summary"])
    assert verify_dual_deep_whale_report(py_report) is True

    md = render_dual_deep_whale_markdown(py_report)
    assert f"+{ek_tick_gas:,}" in md
    assert f"+{ws_tick_gas:,}" in md

    assert rust_res["parameters"]["ekubo_per_crossed_tick_gas"] == ek_tick_gas
    assert rust_res["parameters"]["wsteth_per_crossed_tick_gas"] == ws_tick_gas
    assert py_report["parameters"]["ekubo_per_crossed_tick_gas"] == ek_tick_gas
    assert py_report["parameters"]["wsteth_per_crossed_tick_gas"] == ws_tick_gas
    assert rust_res["capacity_diagnostics"] == py_report["capacity_diagnostics"]
    assert rust_res["per_surge_results"] == py_report["per_surge_results"]
    assert rust_res["summary"] == py_report["summary"]

    body = {k: v for k, v in rust_res.items() if k != "result_sha256"}
    assert sha256_hex(canonical_json(body)) == rust_res["result_sha256"]

    # Order-invariance check across reversed surge & base-fee inputs.
    rust_rev = evaluate_dual_deep_whale_splits_rust(
        bridge,
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposits_eth_wei=tuple(reversed(DEFAULT_SURGE_DEPOSITS_ETH_WEI)),
        base_fees_wei=tuple(reversed(DEFAULT_BASE_FEES_WEI)),
        ekubo_per_crossed_tick_gas=ek_tick_gas,
        wsteth_per_crossed_tick_gas=ws_tick_gas,
    )
    assert rust_rev["result_sha256"] == rust_res["result_sha256"]
    assert rust_rev == rust_res

    # Verify exact effective gas formula on every cell & strategy.
    saw_ek_multitick = False
    saw_ws_multitick = False
    for surge in rust_res["per_surge_results"]:
        for reg in surge["regimes"]:
            strats = reg["strategies"]
            s_ek = strats[STRATEGY_EKUBO_DIRECT_ONLY]
            s_ws = strats[STRATEGY_WSTETH_TWO_HOP_ONLY]
            s_2tx = strats[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
            s_1tx = strats[STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL]

            assert s_ek["wsteth_ticks_crossed"] == 0
            assert s_ws["ekubo_ticks_crossed"] == 0
            assert s_ek["gas_used"] == (
                DEFAULT_EKUBO_0D_GAS + s_ek["ekubo_ticks_crossed"] * ek_tick_gas
            )
            assert s_ws["gas_used"] == (
                DEFAULT_WSTETH_TWO_HOP_0D_GAS + s_ws["wsteth_ticks_crossed"] * ws_tick_gas
            )
            assert s_2tx["ekubo_ticks_crossed"] == s_1tx["ekubo_ticks_crossed"]
            assert s_2tx["wsteth_ticks_crossed"] == s_1tx["wsteth_ticks_crossed"]
            extra_dual = (
                s_2tx["ekubo_ticks_crossed"] * ek_tick_gas
                + s_2tx["wsteth_ticks_crossed"] * ws_tick_gas
            )
            assert s_2tx["gas_used"] == DEFAULT_SEQUENTIAL_2TX_GAS + extra_dual
            assert s_1tx["gas_used"] == DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS + extra_dual
            if s_2tx["ekubo_ticks_crossed"] > 0:
                saw_ek_multitick = True
            if s_2tx["wsteth_ticks_crossed"] > 0:
                saw_ws_multitick = True

    assert saw_ek_multitick is True
    assert saw_ws_multitick is True

    # Parity on base_fee=0 with positive per-tick gas: effective gas still increases, gas_cost=0.
    rust_bf0 = evaluate_dual_deep_whale_splits_rust(
        bridge,
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposits_eth_wei=(72 * WAD,),
        base_fees_wei=(0,),
        ekubo_per_crossed_tick_gas=ek_tick_gas,
        wsteth_per_crossed_tick_gas=ws_tick_gas,
        verify_python_parity=True,
    )
    s2_bf0 = rust_bf0["per_surge_results"][0]["regimes"][0]["strategies"][
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    ]
    assert s2_bf0["gas_cost_wei"] == "0"
    assert s2_bf0["gas_used"] == (
        DEFAULT_SEQUENTIAL_2TX_GAS
        + s2_bf0["ekubo_ticks_crossed"] * ek_tick_gas
        + s2_bf0["wsteth_ticks_crossed"] * ws_tick_gas
    )

    # Parity on select_single_vs_dual_deep_2tx_plan.
    plan = select_single_vs_dual_deep_2tx_plan(
        bridge,
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposit_eth_wei=72 * WAD,
        base_fee_wei=2 * GWEI,
        ekubo_per_crossed_tick_gas=ek_tick_gas,
        wsteth_per_crossed_tick_gas=ws_tick_gas,
        verify_python_parity=True,
    )
    _assert_no_floats(plan)
    _assert_locked_flags(plan)
    assert plan["schema"] == DUAL_DEEP_2TX_PLAN_SCHEMA
    assert plan["anti_self_bid_passed"] is True
    plan_body = {k: v for k, v in plan.items() if k != "plan_sha256"}
    assert sha256_hex(canonical_json(plan_body)) == plan["plan_sha256"]


def test_cross_tick_dynamic_gas_monotonicity_single_tick_invariance_and_boundary_avoidance(
    bridge: FastpathBridge,
) -> None:
    """Verify single-tick invariance, multi-tick monotonicity, and tick-boundary avoidance."""
    # 1. Single-tick fills (ticks_crossed == 0 on BOTH legs) are 100% untouched even at max gas.
    deep_probe = _make_cl_probe(ekubo_liquidity=500_000 * WAD, ekubo_tick=-145_500)
    deep_pools = _make_wsteth_pools_snapshot(
        multi_v4=False, ekubo_liq=500_000 * WAD, v4_liq=500_000 * WAD
    )
    res_zero = evaluate_dual_deep_whale_splits_rust(
        bridge,
        cl_probe=deep_probe,
        wsteth_pools=deep_pools,
        surge_deposits_eth_wei=(5 * WAD,),
        base_fees_wei=(2 * GWEI,),
        ekubo_per_crossed_tick_gas=0,
        wsteth_per_crossed_tick_gas=0,
        verify_python_parity=True,
    )
    res_max = evaluate_dual_deep_whale_splits_rust(
        bridge,
        cl_probe=deep_probe,
        wsteth_pools=deep_pools,
        surge_deposits_eth_wei=(5 * WAD,),
        base_fees_wei=(2 * GWEI,),
        ekubo_per_crossed_tick_gas=MAX_PER_CROSSED_TICK_GAS,
        wsteth_per_crossed_tick_gas=MAX_PER_CROSSED_TICK_GAS,
        verify_python_parity=True,
    )
    for s_name in (
        STRATEGY_EKUBO_DIRECT_ONLY,
        STRATEGY_WSTETH_TWO_HOP_ONLY,
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
        STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL,
    ):
        e0 = res_zero["per_surge_results"][0]["regimes"][0]["strategies"][s_name]
        em = res_max["per_surge_results"][0]["regimes"][0]["strategies"][s_name]
        assert e0["ekubo_ticks_crossed"] == 0
        assert em["ekubo_ticks_crossed"] == 0
        assert em["wsteth_ticks_crossed"] == 0
        assert em["gas_used"] == e0["gas_used"]
        assert em["gas_cost_wei"] == e0["gas_cost_wei"]
        assert em["net_profit_wei"] == e0["net_profit_wei"]
        assert em["ekubo_reth_burned_wei"] == e0["ekubo_reth_burned_wei"]
        assert em["wsteth_reth_burned_wei"] == e0["wsteth_reth_burned_wei"]

    # 2. Multi-tick monotonicity across increasing per-crossed-tick gas schedule.
    probe_mt, pools_mt = _make_32_ekubo_30_univ4_fixtures()
    bf = 2 * GWEI
    levels = (0, 15_000, 60_000, 200_000)
    runs = [
        evaluate_dual_deep_whale_splits_rust(
            bridge,
            cl_probe=probe_mt,
            wsteth_pools=pools_mt,
            surge_deposits_eth_wei=(72 * WAD, 120 * WAD),
            base_fees_wei=(bf,),
            ekubo_per_crossed_tick_gas=lvl,
            wsteth_per_crossed_tick_gas=lvl,
            verify_python_parity=True,
        )
        for lvl in levels
    ]
    for s_idx in range(2):
        for i in range(len(levels) - 1):
            lvl_a = levels[i]
            lvl_b = levels[i + 1]
            delta_g = lvl_b - lvl_a
            s2_a = runs[i]["per_surge_results"][s_idx]["regimes"][0]["strategies"][
                STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
            ]
            s2_b = runs[i + 1]["per_surge_results"][s_idx]["regimes"][0]["strategies"][
                STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
            ]
            net_a = int(s2_a["net_profit_wei"], 10)
            net_b = int(s2_b["net_profit_wei"], 10)
            ek_b = s2_b["ekubo_ticks_crossed"]
            ws_b = s2_b["wsteth_ticks_crossed"]
            assert ek_b + ws_b > 0
            assert s2_b["gas_used"] > DEFAULT_SEQUENTIAL_2TX_GAS
            # Economic soundness: net_b <= net_a - (ek_b + ws_b) * delta_g * bf
            # (exact equality when split is fixed; strict decrease >= new ticks if re-optimized).
            assert net_b <= net_a - (ek_b + ws_b) * delta_g * bf
            if (
                s2_a["ekubo_reth_burned_wei"] == s2_b["ekubo_reth_burned_wei"]
                and s2_a["wsteth_reth_burned_wei"] == s2_b["wsteth_reth_burned_wei"]
            ):
                assert net_a - net_b == (ek_b + ws_b) * delta_g * bf

    # 3. Tick-gas-aware re-optimization: at high base fee, avoids uneconomic tick crossings!
    high_bf = 500 * GWEI
    res_no_tgas = evaluate_dual_deep_whale_splits_rust(
        bridge,
        cl_probe=probe_mt,
        wsteth_pools=pools_mt,
        surge_deposits_eth_wei=(72 * WAD,),
        base_fees_wei=(high_bf,),
        ekubo_per_crossed_tick_gas=0,
        wsteth_per_crossed_tick_gas=0,
        verify_python_parity=True,
    )
    res_hi_tgas = evaluate_dual_deep_whale_splits_rust(
        bridge,
        cl_probe=probe_mt,
        wsteth_pools=pools_mt,
        surge_deposits_eth_wei=(72 * WAD,),
        base_fees_wei=(high_bf,),
        ekubo_per_crossed_tick_gas=MAX_PER_CROSSED_TICK_GAS,
        wsteth_per_crossed_tick_gas=MAX_PER_CROSSED_TICK_GAS,
        verify_python_parity=True,
    )
    ek0 = res_no_tgas["per_surge_results"][0]["regimes"][0]["strategies"][
        STRATEGY_EKUBO_DIRECT_ONLY
    ]
    ek_hi = res_hi_tgas["per_surge_results"][0]["regimes"][0]["strategies"][
        STRATEGY_EKUBO_DIRECT_ONLY
    ]
    assert ek_hi["ekubo_ticks_crossed"] < ek0["ekubo_ticks_crossed"]
    # Re-optimized Ekubo allocation strictly beats holding the old tick-heavy allocation!
    old_alloc_at_hi_net = (
        int(ek0["gross_profit_wei"], 10)
        - (DEFAULT_EKUBO_0D_GAS + ek0["ekubo_ticks_crossed"] * MAX_PER_CROSSED_TICK_GAS) * high_bf
    )
    assert int(ek_hi["net_profit_wei"], 10) > old_alloc_at_hi_net

    s2_0 = res_no_tgas["per_surge_results"][0]["regimes"][0]["strategies"][
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    ]
    s2_hi = res_hi_tgas["per_surge_results"][0]["regimes"][0]["strategies"][
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    ]
    assert s2_hi["profitable"] is True
    assert s2_hi["ekubo_ticks_crossed"] < s2_0["ekubo_ticks_crossed"]

    # 4. Release-mode single-cell latency guard for calibrated dynamic cross-tick gas.
    if "release" in bridge.lib_path.parts and bridge._eval_reth_dual_deep_2tx_fn is not None:
        raw_fn = bridge._eval_reth_dual_deep_2tx_fn
        wire_dyn = build_rust_dual_deep_2tx_request(
            cl_probe=probe_mt,
            wsteth_pools=pools_mt,
            surge_deposits_eth_wei=(72 * WAD,),
            base_fees_wei=(2 * GWEI,),
            ekubo_per_crossed_tick_gas=15_000,
            wsteth_per_crossed_tick_gas=18_000,
        )
        raw_bytes = json.dumps(
            _sanitize_reth_dual_deep_2tx_value(wire_dyn, "request"),
            separators=(",", ":"),
        ).encode("utf-8")
        for _ in range(20):
            ptr = raw_fn(raw_bytes)
            assert ptr
            bridge._free_fn(ptr)
        timings_ns: list[int] = []
        for _ in range(25):
            t0 = time.perf_counter_ns()
            ptr = raw_fn(raw_bytes)
            assert ptr
            try:
                _ = ctypes.cast(ptr, ctypes.c_char_p).value
            finally:
                bridge._free_fn(ptr)
            timings_ns.append(time.perf_counter_ns() - t0)
        dyn_1cell_ms = statistics.median(timings_ns) / 1_000_000.0
        assert dyn_1cell_ms < 1.0, (
            f"expected dynamic 1-cell pure Rust FFI p50 < 1.0 ms, got {dyn_1cell_ms:.3f} ms"
        )


def test_cross_tick_dynamic_gas_fail_closed_inputs_and_tamper_matrix(
    bridge: FastpathBridge,
) -> None:
    """Reject negative, float, bool, and >200_000 per-tick gas inputs and dynamic tampers."""
    probe, pools = _make_32_ekubo_30_univ4_fixtures()
    valid_wire = build_rust_dual_deep_2tx_request(
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposits_eth_wei=(72 * WAD,),
        base_fees_wei=(2 * GWEI,),
    )

    bad_values: tuple[tuple[object, type[Exception]], ...] = (
        (-1, ValueError),
        (MAX_PER_CROSSED_TICK_GAS + 1, ValueError),
        (True, TypeError),
        (False, TypeError),
        (1.5, TypeError),
        (0.0, TypeError),
        ("15000", TypeError),
    )
    for field in ("ekubo_per_crossed_tick_gas", "wsteth_per_crossed_tick_gas"):
        for bad_val, expected_exc in bad_values:
            kwargs: dict[str, Any] = {field: bad_val}
            with pytest.raises(expected_exc):
                analyze_dual_deep_whale_splits(cl_probe=probe, wsteth_pools=pools, **kwargs)
            with pytest.raises(expected_exc):
                build_rust_dual_deep_2tx_request(cl_probe=probe, wsteth_pools=pools, **kwargs)
            with pytest.raises(expected_exc):
                evaluate_dual_deep_whale_splits_rust(
                    bridge, cl_probe=probe, wsteth_pools=pools, **kwargs
                )
            with pytest.raises(expected_exc):
                select_single_vs_dual_deep_2tx_plan(
                    bridge,
                    cl_probe=probe,
                    wsteth_pools=pools,
                    surge_deposit_eth_wei=72 * WAD,
                    base_fee_wei=2 * GWEI,
                    **kwargs,
                )

        # Direct Rust FFI & sanitizer rejection.
        for ffi_bad in (-1, MAX_PER_CROSSED_TICK_GAS + 1, "15000.0", "-5"):
            with pytest.raises(FastpathCallError):
                bridge.evaluate_reth_dual_deep_2tx({**valid_wire, field: ffi_bad})
        for san_bad in (True, False, 1.5, 0.0):
            with pytest.raises(TypeError):
                _sanitize_reth_dual_deep_2tx_value({**valid_wire, field: san_bad}, "request")

    # Tamper matrix on dynamic cross-tick gas Rust response & Python report.
    dyn_wire = build_rust_dual_deep_2tx_request(
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposits_eth_wei=(72 * WAD,),
        base_fees_wei=(2 * GWEI,),
        ekubo_per_crossed_tick_gas=15_000,
        wsteth_per_crossed_tick_gas=18_000,
    )
    clean_rust = bridge.evaluate_reth_dual_deep_2tx(dyn_wire)
    clean_py = analyze_dual_deep_whale_splits(
        cl_probe=probe,
        wsteth_pools=pools,
        surge_deposits_eth_wei=(72 * WAD,),
        base_fees_wei=(2 * GWEI,),
        ekubo_per_crossed_tick_gas=15_000,
        wsteth_per_crossed_tick_gas=18_000,
    )
    assert verify_dual_deep_whale_report(clean_py) is True

    def _reseal_py(doc: Mapping[str, Any]) -> dict[str, Any]:
        body = {k: v for k, v in doc.items() if k != "report_sha256"}
        return {**body, "report_sha256": sha256_hex(canonical_json(body))}

    # 1. Both dynamic param fields set to 0 while present -> rejected by decoder & verifier.
    m_both_zero_rust = copy.deepcopy(clean_rust)
    m_both_zero_rust["parameters"]["ekubo_per_crossed_tick_gas"] = 0
    m_both_zero_rust["parameters"]["wsteth_per_crossed_tick_gas"] = 0
    with pytest.raises(FastpathCallError, match="at least one > 0"):
        _decode_reth_dual_deep_2tx_result(_reseal_rust_response(m_both_zero_rust))

    m_both_zero_py = copy.deepcopy(clean_py)
    m_both_zero_py["parameters"]["ekubo_per_crossed_tick_gas"] = 0
    m_both_zero_py["parameters"]["wsteth_per_crossed_tick_gas"] = 0
    assert verify_dual_deep_whale_report(_reseal_py(m_both_zero_py)) is False

    # 2. Mixed keyset: missing wsteth_ticks_crossed on a dynamic strategy -> rejected.
    m_mixed_rust = copy.deepcopy(clean_rust)
    del m_mixed_rust["per_surge_results"][0]["regimes"][0]["strategies"][
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    ]["wsteth_ticks_crossed"]
    with pytest.raises(FastpathCallError):
        _decode_reth_dual_deep_2tx_result(_reseal_rust_response(m_mixed_rust))

    m_mixed_py = copy.deepcopy(clean_py)
    del m_mixed_py["per_surge_results"][0]["regimes"][0]["strategies"][
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    ]["wsteth_ticks_crossed"]
    assert verify_dual_deep_whale_report(_reseal_py(m_mixed_py)) is False

    # 3. Missing per-tick keys in gas_calibration_source -> rejected.
    m_gsrc_py = copy.deepcopy(clean_py)
    del m_gsrc_py["provenance"]["gas_calibration_source"]["ekubo_per_crossed_tick_gas"]
    assert verify_dual_deep_whale_report(_reseal_py(m_gsrc_py)) is False

    # 4. Tampered gas_used (recomputed gas_cost & net_profit but wrong tick gas) -> rejected!
    m_gas_py = copy.deepcopy(clean_py)
    s2 = m_gas_py["per_surge_results"][0]["regimes"][0]["strategies"][
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    ]
    s2["gas_used"] = DEFAULT_SEQUENTIAL_2TX_GAS  # dropped tick gas!
    s2["gas_cost_wei"] = str(DEFAULT_SEQUENTIAL_2TX_GAS * 2 * GWEI)
    s2["net_profit_wei"] = str(int(s2["gross_profit_wei"], 10) - int(s2["gas_cost_wei"], 10))
    assert verify_dual_deep_whale_report(_reseal_py(m_gas_py)) is False

    # 5. Non-zero wsteth_ticks_crossed on ekubo_direct_only -> rejected!
    m_ek_ws = copy.deepcopy(clean_py)
    m_ek_ws["per_surge_results"][0]["regimes"][0]["strategies"][STRATEGY_EKUBO_DIRECT_ONLY][
        "wsteth_ticks_crossed"
    ] = 1
    assert verify_dual_deep_whale_report(_reseal_py(m_ek_ws)) is False

    # 6. Wrapper catches dynamic gas_used tamper even after resealing result_sha256!
    class _StaticBridge:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def evaluate_reth_dual_deep_2tx(self, _request: Mapping[str, Any]) -> dict[str, Any]:
            return self._payload

    m_gas_rust = copy.deepcopy(clean_rust)
    rs2 = m_gas_rust["per_surge_results"][0]["regimes"][0]["strategies"][
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    ]
    rs2["gas_used"] = DEFAULT_SEQUENTIAL_2TX_GAS
    rs2["gas_cost_wei"] = str(DEFAULT_SEQUENTIAL_2TX_GAS * 2 * GWEI)
    rs2["net_profit_wei"] = str(int(rs2["gross_profit_wei"], 10) - int(rs2["gas_cost_wei"], 10))
    with pytest.raises(ValueError, match="failed accounting check"):
        evaluate_dual_deep_whale_splits_rust(
            _StaticBridge(_reseal_rust_response(m_gas_rust)),
            cl_probe=probe,
            wsteth_pools=pools,
            surge_deposits_eth_wei=(72 * WAD,),
            base_fees_wei=(2 * GWEI,),
            ekubo_per_crossed_tick_gas=15_000,
            wsteth_per_crossed_tick_gas=18_000,
        )
