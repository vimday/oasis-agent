"""End-to-end unit, compiled Rust parity, ABI-decode, tamper-matrix, and CLI tests for
``oasis_agent.fastpath.reth_dual_deep_shadow`` and ``scripts.run_reth_dual_deep_2tx_shadow``.
"""

import copy
import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode
from web3 import Web3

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
    DEFAULT_SEQUENTIAL_2TX_PBS_BUILDERS,
    DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG,
    REFUND_ALIGNMENT_FINAL_TX,
    REFUND_ALIGNMENT_SOLVENT_SPLIT,
    UNSIGNED_SEQUENTIAL_2TX_PBS_SPEC_SCHEMA,
    build_unsigned_sequential_2tx_pbs_bundle_spec,
    verify_unsigned_sequential_2tx_pbs_bundle_spec,
)
from oasis_agent.fastpath.reth_dual_deep_shadow import (
    BRIBE_CONCENTRATION_MODE_FINAL_TX,
    BRIBE_POLICY_NONE,
    BRIBE_POLICY_SINGLE_TX,
    BRIBE_POLICY_TX2_FULL,
    BRIBE_POLICY_TX2_SOLVENT_SPLIT,
    CAPTURE_MODE_LIVE_MULTICALL3,
    CAPTURE_MODE_OFFLINE,
    COMPUTE_BACKEND_PYTHON_FALLBACK,
    COMPUTE_BACKEND_RUST,
    DEFAULT_EKUBO_SQRT_RATIO_LIMIT,
    DEFAULT_SHADOW_EXECUTOR_ADDRESS,
    DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96,
    DUAL_2TX_TOTAL_CALLDATA_BYTES,
    EKUBO_ETH_RETH_POOL_CONFIG,
    EKUBO_PACKED_SELECTOR_HEX,
    SHADOW_BUNDLE_SCHEMA,
    WSTETH_PACKED_SELECTOR_HEX,
    build_dual_deep_2tx_shadow_bundle,
    decode_atomic_ekubo_packed_calldata,
    decode_atomic_wsteth_two_hop_packed_calldata,
    render_dual_deep_2tx_shadow_bundle_markdown,
    verify_dual_deep_2tx_shadow_bundle_report,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    MAX_MIN_DUAL_LEG_RETH_WEI,
    MAX_PER_CROSSED_TICK_GAS,
    OSAKA_WHALE_DRILL_SCHEMA,
    RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
    STRATEGY_EKUBO_DIRECT_ONLY,
    STRATEGY_WSTETH_TWO_HOP_ONLY,
    WINNER_NONE_PROFITABLE,
    seal_wsteth_pools_snapshot,
)
from oasis_agent.fastpath.reth_split_backtest import (
    PROBE_SCHEMA,
    compute_probe_report_sha256,
    loads_strict_json,
)
from oasis_agent.fastpath.reth_wsteth_hop import (
    UNIV4_POOL_MANAGER,
    WSTETH_AMOUNT_UNIT,
    WSTETH_TOKEN,
    ZERO_ADDRESS,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.uniswap_v4.liquidity_math import sqrt_price_at_tick
from scripts import probe_reth_cl_tick_bitmaps as cl_probe_script
from scripts import run_reth_dual_deep_2tx_shadow as shadow_cli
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
from scripts.run_reth_dynamic_pbs_drill import (
    encode_atomic_ekubo_packed_calldata,
    encode_atomic_wsteth_two_hop_packed_calldata,
)

WAD = 10**18
GWEI = 10**9
PINNED_BLOCK = 26_747_144
PINNED_BLOCK_HASH = "0x" + "ce" * 32
PINNED_PARENT_HASH = "0x" + "aa" * 32
PINNED_TIMESTAMP = 1_798_700_120
PINNED_BASE_FEE_WEI = 200_000_000
EXCHANGE_RATE_WAD = 1_178_845_000_000_000_000
REPO_ROOT = Path(__file__).resolve().parents[2]
COMPILED_ATOMIC_EXECUTOR_ABI = (
    REPO_ROOT
    / "contracts"
    / "out"
    / "OasisAtomicRethBurnExecutor.sol"
    / "OasisAtomicRethBurnExecutor.json"
)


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


def _assert_all_safety_flags(report: Mapping[str, Any]) -> None:
    assert report["shadow_only"] is True
    assert report["unsigned_only"] is True
    assert report["raw_signed_tx_present"] is False
    assert report["broadcast_attempted"] is False
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False
    assert type(report["rpc_cost_usd_micros"]) is int
    assert report["rpc_cost_usd_micros"] == 0


def _reseal_report(doc: Mapping[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in doc.items() if k != "report_sha256"}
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
            },
        ],
        "tick_deltas_by_venue": {
            EKUBO_ETH_RETH_VENUE: ekubo_tick_deltas,
        },
    }
    doc["report_sha256"] = compute_probe_report_sha256(doc)
    return doc


def _make_wsteth_pools_snapshot(
    *,
    block_number: int = PINNED_BLOCK,
    block_hash: str = PINNED_BLOCK_HASH,
    multi_v4: bool = True,
    secondary_only: bool = False,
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

    sec_tick = 650
    sec_sqrt = (sqrt_price_at_tick(sec_tick) + sqrt_price_at_tick(sec_tick + 1)) // 2
    sec_proto = 0
    sec_swap_fee = calculate_univ4_swap_fee(
        q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE, sec_proto, zero_for_one=True
    )
    sec_liq = v4_liq if secondary_only else 8_000 * WAD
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
        "protocol_fee": sec_proto,
        "swap_fee_pips": sec_swap_fee,
        "tick_spacing": q2.UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
        "sqrt_price_x96": str(sec_sqrt),
        "tick": sec_tick,
        "liquidity": str(sec_liq),
        "usable": True,
        "status": "ok",
    }
    v4_sec_ticks = [TickLiquidityDelta(tick=sec_tick - 50, liquidity_net=sec_liq)]

    if secondary_only:
        return seal_wsteth_pools_snapshot(
            ekubo_eth_wsteth_pool=ek_state,
            univ4_wsteth_reth_pool=v4_secondary,
            ekubo_eth_wsteth_ticks=ek_ticks,
            univ4_wsteth_reth_ticks=v4_sec_ticks,
            block_number=block_number,
            block_hash=block_hash,
        )
    if not multi_v4:
        return seal_wsteth_pools_snapshot(
            ekubo_eth_wsteth_pool=ek_state,
            univ4_wsteth_reth_pool=v4_primary,
            ekubo_eth_wsteth_ticks=ek_ticks,
            univ4_wsteth_reth_ticks=v4_primary_ticks,
            block_number=block_number,
            block_hash=block_hash,
        )
    return seal_wsteth_pools_snapshot(
        ekubo_eth_wsteth_pool=ek_state,
        univ4_wsteth_reth_pools=[v4_primary, v4_secondary],
        ekubo_eth_wsteth_ticks=ek_ticks,
        univ4_wsteth_reth_ticks_by_pool={
            q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: v4_primary_ticks,
            q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: v4_sec_ticks,
        },
        block_number=block_number,
        block_hash=block_hash,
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


def _make_perf_clock(start_ns: int = 10_000_000, step_ns: int = 250_000) -> Callable[[], int]:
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


# ---------------------------------------------------------------------------
# 1. Compiled Rust E2E dual_deep_sequential_2tx shadow bundle + ABI decoding
# ---------------------------------------------------------------------------


def test_compiled_rust_e2e_dual_deep_2tx_shadow_bundle_and_abi_decode(
    rust_bridge: FastpathBridge,
) -> None:
    """Full compiled Rust E2E 2-tx shadow bundle with exact 100B+164B=264B ABI decode & parity."""
    probe = _make_cl_probe()
    pools = _make_wsteth_pools_snapshot(multi_v4=True)
    drill = _make_osaka_whale_drill(ekubo_0d_gas=221_400, wsteth_0d_gas=331_800)

    report = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=109 * WAD,
        deadline_offset_s=36,
        slippage_bps=25,
        bribe_share_bps=9_000,
        verify_python_parity=True,
    )

    _assert_no_floats(report)
    _assert_all_safety_flags(report)
    assert report["schema"] == SHADOW_BUNDLE_SCHEMA
    assert verify_dual_deep_2tx_shadow_bundle_report(report) is True

    # Same-block & Osaka calibration provenance.
    blk = report["block_binding"]
    assert blk["block_number"] == PINNED_BLOCK
    assert blk["block_hash"] == PINNED_BLOCK_HASH
    assert blk["same_block_verified"] is True
    assert blk["deadline"] == PINNED_TIMESTAMP + 36
    assert blk["effective_base_fee_wei"] == PINNED_BASE_FEE_WEI
    assert report["provenance"]["compute_backend"] == COMPUTE_BACKEND_RUST
    assert report["provenance"]["rust_kernel_used"] is True
    assert report["provenance"]["python_parity_verified"] is True
    assert report["parameters"]["ekubo_0d_gas"] == 221_400
    assert report["parameters"]["wsteth_two_hop_0d_gas"] == 331_800
    assert report["parameters"]["sequential_2tx_gas"] == 221_400 + 331_800
    assert report["parameters"]["executor_address"] == DEFAULT_SHADOW_EXECUTOR_ADDRESS
    assert report["parameters"]["executor_shadow_placeholder"] is True

    # Plan & AntiSelfBidLedger audit trace.
    plan = report["plan"]
    assert plan["selected_plan"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    assert plan["tx_count"] == 2
    ledger = report["anti_self_bid_ledger"]
    assert ledger["disjoint_pools_verified"] is True
    assert ledger["tx1_pools"] == [EKUBO_ETH_RETH_POOL_ID]
    assert ledger["tx2_pools"] == [
        q2.EKUBO_ETH_WSTETH_POOL_ID,
        q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
    ]
    assert ledger["pool_intersection_count"] == 0
    assert ledger["pool_intersection"] == []
    assert ledger["self_bid_collisions_admitted"] == 0
    assert ledger["disjoint_leg_admission"]["applicable"] is True
    assert ledger["disjoint_leg_admission"]["both_legs_admitted"] is True
    assert ledger["incumbent_dominance_check"]["challenger_action"] == "replaced"
    assert ledger["incumbent_dominance_check"]["active_winner_route"] == (
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    )
    assert ledger["incumbent_dominance_check"]["locked_submitted"] is True

    # Shadow bundle exact 100B + 164B = 264B packed calldata & bribe conservation.
    bundle = report["shadow_bundle"]
    assert bundle["tx_count"] == 2
    assert bundle["skip_reason"] is None
    assert bundle["total_calldata_bytes"] == DUAL_2TX_TOTAL_CALLDATA_BYTES == 264
    tx1, tx2 = bundle["transactions"]
    assert tx1["nonce_offset"] == 0
    assert tx1["entrypoint"] == "executeAtomicBurnEkuboPacked"
    assert tx1["selector_hex"] == EKUBO_PACKED_SELECTOR_HEX
    assert tx1["calldata_bytes"] == ATOMIC_EKUBO_PACKED_CALLDATA_BYTES == 100
    assert tx1["reth_amount_wei"] == plan["ekubo_reth_wei"]
    assert tx1["unsigned_only"] is True
    assert tx1["raw_signed_tx_present"] is False

    assert tx2["nonce_offset"] == 1
    assert tx2["entrypoint"] == "executeAtomicBurnWstethTwoHopPacked"
    assert tx2["selector_hex"] == WSTETH_PACKED_SELECTOR_HEX
    assert tx2["calldata_bytes"] == ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES == 164
    assert tx2["reth_amount_wei"] == plan["wsteth_reth_wei"]
    assert tx2["unsigned_only"] is True
    assert tx2["raw_signed_tx_present"] is False

    # Exact bribe conservation and per-tx on-chain solvency.
    assert tx1["bribe_wei"] + tx2["bribe_wei"] == plan["policy_max_bribe_wei"]
    assert tx1["expected_gross_profit_wei"] >= tx1["bribe_wei"] + tx1["min_net_eth_after_bribe_wei"]
    assert tx2["expected_gross_profit_wei"] >= tx2["bribe_wei"] + tx2["min_net_eth_after_bribe_wei"]
    assert bundle["bundle_calldata_sha256"] == sha256_hex(
        canonical_json([tx1["calldata_sha256"], tx2["calldata_sha256"]])
    )

    # Cross-check exact calldata bytes against run_reth_dynamic_pbs_drill encoders!
    drill_tx1_cd = encode_atomic_ekubo_packed_calldata(
        pool_config=EKUBO_ETH_RETH_POOL_CONFIG,
        abs_swap_amount_wei=tx1["reth_amount_wei"],
        sqrt_ratio_limit=DEFAULT_EKUBO_SQRT_RATIO_LIMIT,
        bribe_wei=tx1["bribe_wei"],
        min_reth_out_wei=tx1["reth_amount_wei"],
        deadline=tx1["deadline"],
        min_net_eth_after_bribe_wei=tx1["min_net_eth_after_bribe_wei"],
        skip_ahead=0,
        minipools=(),
    )
    drill_tx2_cd = encode_atomic_wsteth_two_hop_packed_calldata(
        ekubo_pool_config=DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG,
        intermediate_token=WSTETH_TOKEN,
        univ4_fee=tx2["univ4_fee"],
        univ4_tick_spacing=tx2["univ4_tick_spacing"],
        ekubo_skip_ahead=0,
        reth_out_wei=tx2["reth_amount_wei"],
        ekubo_sqrt_ratio_limit=DEFAULT_EKUBO_SQRT_RATIO_LIMIT,
        bribe_wei=tx2["bribe_wei"],
        max_eth_owed_wei=tx2["max_eth_in_wei"],
        min_reth_out_wei=tx2["reth_amount_wei"],
        deadline=tx2["deadline"],
        univ4_sqrt_price_limit_x96=DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96,
        min_net_eth_after_bribe_wei=tx2["min_net_eth_after_bribe_wei"],
        univ4_hooks=ZERO_ADDRESS,
        minipools=(),
        reth_address=RETH_TOKEN,
    )
    assert tx1["calldata_hex"] == drill_tx1_cd
    assert tx2["calldata_hex"] == drill_tx2_cd

    # Unpack bitfields directly and assert exact round-trip fidelity.
    dec1 = decode_atomic_ekubo_packed_calldata(tx1["calldata_hex"])
    assert dec1["abs_swap_amount_wei"] == tx1["reth_amount_wei"]
    assert dec1["bribe_wei"] == tx1["bribe_wei"]
    assert dec1["deadline"] == blk["deadline"]
    assert dec1["min_reth_out_wei"] == tx1["reth_amount_wei"]
    assert dec1["min_net_eth_after_bribe_wei"] == tx1["min_net_eth_after_bribe_wei"]

    dec2 = decode_atomic_wsteth_two_hop_packed_calldata(tx2["calldata_hex"])
    assert dec2["reth_out_wei"] == tx2["reth_amount_wei"]
    assert dec2["max_eth_owed_wei"] == tx2["max_eth_in_wei"]
    assert dec2["bribe_wei"] == tx2["bribe_wei"]
    assert dec2["deadline"] == blk["deadline"]
    assert dec2["univ4_fee"] == q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE
    assert dec2["univ4_tick_spacing"] == q2.UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING
    assert dec2["intermediate_token"] == WSTETH_TOKEN

    # If Solidity artifacts are compiled locally, decode directly against compiled ABI!
    if COMPILED_ATOMIC_EXECUTOR_ABI.is_file():
        abi = json.loads(COMPILED_ATOMIC_EXECUTOR_ABI.read_text(encoding="utf-8"))["abi"]
        contract = Web3().eth.contract(abi=abi)
        fn1, fn1_args = contract.decode_function_input(tx1["calldata_hex"])
        assert fn1.fn_name == "executeAtomicBurnEkuboPacked"
        assert "0x" + bytes(fn1_args["poolConfig"]).hex() == EKUBO_ETH_RETH_POOL_CONFIG
        assert str(fn1_args["word0"]) == tx1["packed_words"][0]
        assert str(fn1_args["word1"]) == tx1["packed_words"][1]

        fn2, fn2_args = contract.decode_function_input(tx2["calldata_hex"])
        assert fn2.fn_name == "executeAtomicBurnWstethTwoHopPacked"
        assert "0x" + bytes(fn2_args["ekuboPoolConfig"]).hex() == (
            DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG
        )
        assert [str(fn2_args[f"word{i}"]) for i in range(4)] == tx2["packed_words"]

    # Telemetry strict non-negative integer microseconds.
    tel = report["telemetry"]
    assert all(type(v) is int and v >= 0 for v in tel.values())
    assert tel["total_compute_us"] >= (
        tel["rust_plan_us"] + tel["calldata_encode_us"] + tel["ledger_admit_us"]
    )


def test_bribe_backloaded_full_vs_solvent_split_and_python_fallback_parity(
    rust_bridge: FastpathBridge,
) -> None:
    """Verify full tx2 bribe back-loading, solvent split, secondary V4 pool & Python parity."""
    probe = _make_cl_probe()
    pools = _make_wsteth_pools_snapshot(multi_v4=True)
    custom_exec = "0x1111111111111111111111111111111111112222"

    # Low bribe_share_bps (20%) fits entirely on tx2 -> tx1.bribe_wei == 0 ("tx2_backloaded_full")!
    rep_full = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        bridge=rust_bridge,
        surge_deposit_eth_wei=109 * WAD,
        executor_address=custom_exec,
        bribe_share_bps=2_000,
        perf_counter_ns=_make_perf_clock(),
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(rep_full) is True
    assert rep_full["parameters"]["executor_shadow_placeholder"] is False
    assert rep_full["shadow_bundle"]["bribe_allocation_policy"] == BRIBE_POLICY_TX2_FULL
    tx1_f, tx2_f = rep_full["shadow_bundle"]["transactions"]
    assert tx1_f["bribe_wei"] == 0
    assert tx2_f["bribe_wei"] == rep_full["plan"]["policy_max_bribe_wei"]

    # High bribe_share_bps (90%) triggers solvent split while conserving exact total bribe!
    rep_split = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        bridge=rust_bridge,
        surge_deposit_eth_wei=109 * WAD,
        bribe_share_bps=9_000,
        perf_counter_ns=_make_perf_clock(),
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(rep_split) is True
    assert rep_split["shadow_bundle"]["bribe_allocation_policy"] == BRIBE_POLICY_TX2_SOLVENT_SPLIT
    tx1_s, tx2_s = rep_split["shadow_bundle"]["transactions"]
    assert tx1_s["bribe_wei"] + tx2_s["bribe_wei"] == rep_split["plan"]["policy_max_bribe_wei"]
    assert tx2_s["bribe_wei"] > 0

    # Explicit allow_python_fallback=True produces byte-identical bundle calldata!
    rep_py = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        bridge=None,
        allow_python_fallback=True,
        surge_deposit_eth_wei=109 * WAD,
        executor_address=custom_exec,
        bribe_share_bps=2_000,
        perf_counter_ns=_make_perf_clock(),
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(rep_py) is True
    assert rep_py["provenance"]["compute_backend"] == COMPUTE_BACKEND_PYTHON_FALLBACK
    assert rep_py["provenance"]["rust_kernel_used"] is False
    assert rep_py["shadow_bundle"] == rep_full["shadow_bundle"]
    assert rep_py["plan"] == rep_full["plan"]

    # Secondary UniV4 Leg 2 pool (fee=2500, tick_spacing=25) encodes exact secondary pool params!
    pools_sec = _make_wsteth_pools_snapshot(secondary_only=True)
    rep_sec = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools_sec,
        bridge=rust_bridge,
        surge_deposit_eth_wei=109 * WAD,
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(rep_sec) is True
    assert rep_sec["shadow_bundle"]["tx_count"] == 2
    tx2_sec = rep_sec["shadow_bundle"]["transactions"][1]
    assert tx2_sec["univ4_leg2_venue"] == q2.UNIV4_WSTETH_RETH_SECONDARY_VENUE
    assert tx2_sec["univ4_leg2_pool_id"] == q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID
    assert tx2_sec["univ4_fee"] == q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE
    assert tx2_sec["univ4_tick_spacing"] == q2.UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING
    assert rep_sec["anti_self_bid_ledger"]["tx2_pools"] == [
        q2.EKUBO_ETH_WSTETH_POOL_ID,
        q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
    ]


# ---------------------------------------------------------------------------
# 2. AntiSelfBidLedger tie preservation, single-venue 1-tx & 0-tx fallbacks
# ---------------------------------------------------------------------------


def test_anti_self_bid_tie_preservation_and_single_venue_and_none_fallbacks(
    rust_bridge: FastpathBridge,
) -> None:
    """Verify exact tie preservation, 1-tx Ekubo (100B), 1-tx wstETH (164B), and 0-tx skip."""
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

    # First obtain exact dual_2tx net profit on 109 ETH.
    base_rep = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        bridge=rust_bridge,
        surge_deposit_eth_wei=109 * WAD,
    )
    assert base_rep["plan"]["selected_plan"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    dual_net = base_rep["plan"]["dual_2tx_net_profit_wei"]

    # A. Exact 0-wei tie with external light_inventory incumbent -> incumbent preserved (0-tx)!
    tie_rep = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        bridge=rust_bridge,
        surge_deposit_eth_wei=109 * WAD,
        single_tx_best_net_profit_wei=dual_net,
        single_tx_incumbent_route="light_inventory",
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(tie_rep) is True
    assert tie_rep["plan"]["selected_plan"] == "light_inventory"
    assert tie_rep["shadow_bundle"]["tx_count"] == 0
    assert tie_rep["shadow_bundle"]["transactions"] == []
    assert tie_rep["shadow_bundle"]["total_calldata_bytes"] == 0
    assert tie_rep["shadow_bundle"]["bundle_calldata_sha256"] is None
    assert tie_rep["shadow_bundle"]["skip_reason"] == "external_incumbent_preserved:light_inventory"
    dom = tie_rep["anti_self_bid_ledger"]["incumbent_dominance_check"]
    assert dom["challenger_admitted"] is False
    assert dom["challenger_reason"] == "lower_or_equal_ev_than_incumbent"
    assert dom["active_winner_route"] == "light_inventory"

    # B. External incumbent strictly lower by -1 wei -> dual_2tx replaces incumbent!
    beat_rep = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        bridge=rust_bridge,
        surge_deposit_eth_wei=109 * WAD,
        single_tx_best_net_profit_wei=dual_net - 1,
        single_tx_incumbent_route="light_inventory",
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(beat_rep) is True
    assert beat_rep["plan"]["selected_plan"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    assert beat_rep["shadow_bundle"]["tx_count"] == 2
    assert beat_rep["anti_self_bid_ledger"]["incumbent_dominance_check"]["challenger_action"] == (
        "replaced"
    )

    # C. Single-venue Ekubo Direct 1-tx fallback (100 B)!
    ek_rep = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        bridge=rust_bridge,
        surge_deposit_eth_wei=5 * WAD,
        base_fee_wei=20 * GWEI,
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(ek_rep) is True
    assert ek_rep["plan"]["selected_plan"] == STRATEGY_EKUBO_DIRECT_ONLY
    assert ek_rep["shadow_bundle"]["tx_count"] == 1
    assert ek_rep["shadow_bundle"]["total_calldata_bytes"] == 100
    assert ek_rep["shadow_bundle"]["bribe_allocation_policy"] == BRIBE_POLICY_SINGLE_TX
    assert ek_rep["shadow_bundle"]["transactions"][0]["calldata_bytes"] == 100
    assert (
        ek_rep["shadow_bundle"]["transactions"][0]["bribe_wei"]
        == (ek_rep["plan"]["policy_max_bribe_wei"])
    )

    # D. Single-venue wstETH Two-Hop 1-tx fallback (164 B)!
    # Make Ekubo Direct overpriced (tick = -168_000 -> above exchange rate) so wstETH wins 1-tx.
    probe_expensive_ek = _make_cl_probe(ekubo_tick=-168_000, ekubo_liquidity=5_000 * WAD)
    ws_rep = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe_expensive_ek,
        wsteth_pools=pools,
        bridge=rust_bridge,
        surge_deposit_eth_wei=10 * WAD,
        base_fee_wei=200_000_000,
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(ws_rep) is True
    assert ws_rep["plan"]["selected_plan"] == STRATEGY_WSTETH_TWO_HOP_ONLY
    assert ws_rep["shadow_bundle"]["tx_count"] == 1
    assert ws_rep["shadow_bundle"]["total_calldata_bytes"] == 164
    assert ws_rep["shadow_bundle"]["bribe_allocation_policy"] == BRIBE_POLICY_SINGLE_TX
    assert ws_rep["shadow_bundle"]["transactions"][0]["calldata_bytes"] == 164
    assert (
        ws_rep["shadow_bundle"]["transactions"][0]["bribe_wei"]
        == (ws_rep["plan"]["policy_max_bribe_wei"])
    )

    # E. Extreme base fee -> none_profitable (0-tx)!
    none_rep = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        bridge=rust_bridge,
        surge_deposit_eth_wei=24 * WAD,
        base_fee_wei=50_000 * GWEI,
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(none_rep) is True
    assert none_rep["plan"]["selected_plan"] == WINNER_NONE_PROFITABLE
    assert none_rep["shadow_bundle"]["tx_count"] == 0
    assert none_rep["shadow_bundle"]["transactions"] == []
    assert none_rep["shadow_bundle"]["total_calldata_bytes"] == 0
    assert none_rep["shadow_bundle"]["bundle_calldata_sha256"] is None
    assert none_rep["shadow_bundle"]["bribe_allocation_policy"] == BRIBE_POLICY_NONE
    assert none_rep["shadow_bundle"]["skip_reason"] == "no_profitable_plan"


# ---------------------------------------------------------------------------
# 3. Fail-closed block-number/block-hash drift & input validation refusal
# ---------------------------------------------------------------------------


def test_fail_closed_block_drift_hash_mismatch_and_invalid_params(
    rust_bridge: FastpathBridge,
) -> None:
    """Block number drift, block hash mismatch, and bad params must all fail closed."""
    probe = _make_cl_probe(block_number=PINNED_BLOCK, block_hash=PINNED_BLOCK_HASH)

    # 1. Block number drift.
    pools_drift_num = _make_wsteth_pools_snapshot(
        block_number=PINNED_BLOCK + 1, block_hash=PINNED_BLOCK_HASH
    )
    with pytest.raises(ValueError, match="block_number"):
        build_dual_deep_2tx_shadow_bundle(
            cl_probe=probe,
            wsteth_pools=pools_drift_num,
            bridge=rust_bridge,
            surge_deposit_eth_wei=72 * WAD,
        )

    # 2. Same block number, different block hash (reorg!).
    pools_drift_hash = _make_wsteth_pools_snapshot(
        block_number=PINNED_BLOCK, block_hash="0x" + "df" * 32
    )
    with pytest.raises(ValueError, match="block_hash"):
        build_dual_deep_2tx_shadow_bundle(
            cl_probe=probe,
            wsteth_pools=pools_drift_hash,
            bridge=rust_bridge,
            surge_deposit_eth_wei=72 * WAD,
        )

    # 3. Missing base fee in both snapshots when base_fee_wei omitted.
    probe_no_bf = _make_cl_probe(base_fee_wei=None)
    pools = _make_wsteth_pools_snapshot()
    with pytest.raises(ValueError, match="base_fee_wei"):
        build_dual_deep_2tx_shadow_bundle(
            cl_probe=probe_no_bf,
            wsteth_pools=pools,
            bridge=rust_bridge,
            surge_deposit_eth_wei=72 * WAD,
        )

    # 4. Synthetic timestamp fallback works cleanly when block header omits timestamp.
    probe_no_ts = _make_cl_probe(timestamp=None)
    rep_no_ts = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe_no_ts,
        wsteth_pools=pools,
        bridge=rust_bridge,
        surge_deposit_eth_wei=72 * WAD,
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(rep_no_ts) is True
    assert rep_no_ts["block_binding"]["timestamp_source"] == "synthetic_block_derived"

    # 5. Parameter bounds & zero-address / float / bool-as-int refusals.
    with pytest.raises(ValueError, match="zero address"):
        build_dual_deep_2tx_shadow_bundle(
            cl_probe=probe,
            wsteth_pools=pools,
            bridge=rust_bridge,
            surge_deposit_eth_wei=72 * WAD,
            executor_address=ZERO_ADDRESS,
        )
    with pytest.raises(ValueError, match="deadline_offset_s"):
        build_dual_deep_2tx_shadow_bundle(
            cl_probe=probe,
            wsteth_pools=pools,
            bridge=rust_bridge,
            surge_deposit_eth_wei=72 * WAD,
            deadline_offset_s=301,
        )
    with pytest.raises(ValueError, match="slippage_bps"):
        build_dual_deep_2tx_shadow_bundle(
            cl_probe=probe,
            wsteth_pools=pools,
            bridge=rust_bridge,
            surge_deposit_eth_wei=72 * WAD,
            slippage_bps=501,
        )
    with pytest.raises(TypeError, match="strict int"):
        build_dual_deep_2tx_shadow_bundle(
            cl_probe=probe,
            wsteth_pools=pools,
            bridge=rust_bridge,
            surge_deposit_eth_wei=True,  # type: ignore[arg-type]
        )
    with pytest.raises(TypeError, match="strict int"):
        build_dual_deep_2tx_shadow_bundle(
            cl_probe=probe,
            wsteth_pools=pools,
            bridge=rust_bridge,
            surge_deposit_eth_wei=72 * WAD,
            slippage_bps=1.5,  # type: ignore[arg-type]
        )


# ---------------------------------------------------------------------------
# 4. Comprehensive 24-vector raw & resealed tamper matrix + Markdown renderer
# ---------------------------------------------------------------------------


def _build_tamper_cases(clean: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    cases: list[tuple[str, dict[str, Any]]] = []

    # 1. Raw tamper breaks report_sha256.
    c1 = copy.deepcopy(dict(clean))
    c1["shadow_bundle"]["total_bribe_wei"] += 1
    cases.append(("raw_total_bribe_tamper", c1))

    # 2. Raw bad report_sha256 format.
    c2 = copy.deepcopy(dict(clean))
    c2["report_sha256"] = "not-a-sha256"
    cases.append(("raw_bad_sha256_format", c2))

    # 3-10. Resealed safety & non-authority flag unlocks.
    for flag, bad_val in (
        ("shadow_only", False),
        ("unsigned_only", False),
        ("raw_signed_tx_present", True),
        ("broadcast_attempted", True),
        ("execution_eligible", True),
        ("release_permitted", True),
        ("promotion_evaluated", True),
        ("counts_toward_direct_5bps_gate", True),
    ):
        mut = copy.deepcopy(dict(clean))
        mut[flag] = bad_val
        cases.append((f"resealed_{flag}", _reseal_report(mut)))

    # 11. Resealed non-zero rpc_cost_usd_micros.
    c11 = copy.deepcopy(dict(clean))
    c11["rpc_cost_usd_micros"] = 1
    cases.append(("resealed_nonzero_rpc_cost", _reseal_report(c11)))

    # 12. Resealed nested shadow_bundle authority unlock.
    c12 = copy.deepcopy(dict(clean))
    c12["shadow_bundle"]["execution_eligible"] = True
    cases.append(("resealed_nested_bundle_exec_eligible", _reseal_report(c12)))

    # 13. Resealed disjoint_pools_verified=False.
    c13 = copy.deepcopy(dict(clean))
    c13["anti_self_bid_ledger"]["disjoint_pools_verified"] = False
    cases.append(("resealed_disjoint_pools_false", _reseal_report(c13)))

    # 14. Resealed overlapping tx2_pools (pool collision!).
    c14 = copy.deepcopy(dict(clean))
    c14["anti_self_bid_ledger"]["tx2_pools"][0] = EKUBO_ETH_RETH_POOL_ID
    cases.append(("resealed_overlapping_tx2_pools", _reseal_report(c14)))

    # 15. Resealed self_bid_collisions_admitted=1.
    c15 = copy.deepcopy(dict(clean))
    c15["anti_self_bid_ledger"]["self_bid_collisions_admitted"] = 1
    cases.append(("resealed_self_bid_collision_admitted", _reseal_report(c15)))

    # 16. Resealed tx1 calldata byte flip (stale calldata_sha256).
    c16 = copy.deepcopy(dict(clean))
    raw1 = bytearray.fromhex(c16["shadow_bundle"]["transactions"][0]["calldata_hex"][2:])
    raw1[-1] ^= 0x01
    c16["shadow_bundle"]["transactions"][0]["calldata_hex"] = "0x" + raw1.hex()
    cases.append(("resealed_tx1_calldata_byte_flip_stale_sha", _reseal_report(c16)))

    # 17. Resealed tx1 calldata byte flip WITH recomputed calldata_sha256 & bundle_calldata_sha256!
    c17 = copy.deepcopy(dict(clean))
    raw1_b = bytearray.fromhex(c17["shadow_bundle"]["transactions"][0]["calldata_hex"][2:])
    raw1_b[-1] ^= 0x01
    c17["shadow_bundle"]["transactions"][0]["calldata_hex"] = "0x" + raw1_b.hex()
    c17["shadow_bundle"]["transactions"][0]["calldata_sha256"] = sha256_hex(bytes(raw1_b))
    c17["shadow_bundle"]["bundle_calldata_sha256"] = sha256_hex(
        canonical_json([tx["calldata_sha256"] for tx in c17["shadow_bundle"]["transactions"]])
    )
    cases.append(("resealed_tx1_calldata_flip_recomputed_sha", _reseal_report(c17)))

    # 18. Resealed tx2 selector corruption with recomputed digests.
    c18 = copy.deepcopy(dict(clean))
    raw2 = bytearray.fromhex(c18["shadow_bundle"]["transactions"][1]["calldata_hex"][2:])
    raw2[0] ^= 0xFF
    c18["shadow_bundle"]["transactions"][1]["calldata_hex"] = "0x" + raw2.hex()
    c18["shadow_bundle"]["transactions"][1]["calldata_sha256"] = sha256_hex(bytes(raw2))
    c18["shadow_bundle"]["bundle_calldata_sha256"] = sha256_hex(
        canonical_json([tx["calldata_sha256"] for tx in c18["shadow_bundle"]["transactions"]])
    )
    cases.append(("resealed_tx2_selector_corrupted", _reseal_report(c18)))

    # 19. Resealed bribe conservation violation (tx1 + tx2 != policy_max_bribe_wei).
    c19 = copy.deepcopy(dict(clean))
    c19["shadow_bundle"]["policy_max_bribe_wei"] += 1
    cases.append(("resealed_bribe_conservation_broken", _reseal_report(c19)))

    # 20. Resealed bundle_calldata_sha256 corruption.
    c20 = copy.deepcopy(dict(clean))
    c20["shadow_bundle"]["bundle_calldata_sha256"] = "0" * 64
    cases.append(("resealed_bundle_calldata_sha256_bad", _reseal_report(c20)))

    # 21. Resealed block_binding.same_block_verified=False.
    c21 = copy.deepcopy(dict(clean))
    c21["block_binding"]["same_block_verified"] = False
    cases.append(("resealed_same_block_false", _reseal_report(c21)))

    # 22. Resealed deadline mismatch (deadline != reference_timestamp + deadline_offset_s).
    c22 = copy.deepcopy(dict(clean))
    c22["block_binding"]["deadline"] += 1
    cases.append(("resealed_deadline_arithmetic_mismatch", _reseal_report(c22)))

    # 23. Resealed telemetry total_compute_us < component sum.
    c23 = copy.deepcopy(dict(clean))
    c23["telemetry"]["rust_plan_us"] = 500
    c23["telemetry"]["calldata_encode_us"] = 500
    c23["telemetry"]["ledger_admit_us"] = 500
    c23["telemetry"]["total_compute_us"] = 100
    cases.append(("resealed_telemetry_sum_violation", _reseal_report(c23)))

    # 24. Resealed float injection in telemetry.
    c24 = copy.deepcopy(dict(clean))
    c24["telemetry"]["total_compute_us"] = 123.5
    cases.append(("resealed_float_injection", _reseal_report(c24)))

    # 25. Resealed plan_sha256 tamper.
    c25 = copy.deepcopy(dict(clean))
    c25["plan"]["selected_net_profit_wei"] += 1
    cases.append(("resealed_plan_body_tamper", _reseal_report(c25)))

    # 26. Resealed executor_shadow_placeholder lie.
    c26 = copy.deepcopy(dict(clean))
    c26["parameters"]["executor_shadow_placeholder"] = False
    c26["shadow_bundle"]["executor_shadow_placeholder"] = False
    cases.append(("resealed_placeholder_flag_lie", _reseal_report(c26)))

    return cases


def test_26_vector_raw_and_resealed_tamper_matrix_and_markdown_renderer(
    rust_bridge: FastpathBridge,
) -> None:
    """Every raw and resealed tamper vector is rejected fail-closed; clean Markdown renders."""
    probe = _make_cl_probe()
    pools = _make_wsteth_pools_snapshot(multi_v4=True)
    clean = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        bridge=rust_bridge,
        surge_deposit_eth_wei=109 * WAD,
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(clean) is True

    tamper_cases = _build_tamper_cases(clean)
    assert len(tamper_cases) >= 24
    for name, mutated in tamper_cases:
        assert verify_dual_deep_2tx_shadow_bundle_report(mutated) is False, (
            f"tamper vector {name!r} unexpectedly passed verification"
        )

    md = render_dual_deep_2tx_shadow_bundle_markdown(clean)
    assert SHADOW_BUNDLE_SCHEMA in md
    assert "executeAtomicBurnEkuboPacked" in md
    assert "executeAtomicBurnWstethTwoHopPacked" in md
    assert "264 B" in md
    assert "unsigned_only=true" in md
    assert "broadcast_attempted=false" in md

    with pytest.raises(ValueError, match="unverified"):
        render_dual_deep_2tx_shadow_bundle_markdown(tamper_cases[0][1])


# ---------------------------------------------------------------------------
# 5. Offline CLI + symlink/overwrite refusal tests
# ---------------------------------------------------------------------------


def test_offline_cli_and_symlink_overwrite_refusals(
    tmp_path: Path,
    rust_bridge: FastpathBridge,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Offline 0-RPC CLI runs E2E with Rust bridge and refuses overwrites & symlinks."""
    cl_path = tmp_path / "cl_probe.json"
    ws_path = tmp_path / "wsteth_pools.json"
    drill_path = tmp_path / "osaka_drill.json"
    cl_path.write_bytes(canonical_json(_make_cl_probe()) + b"\n")
    ws_path.write_bytes(canonical_json(_make_wsteth_pools_snapshot(multi_v4=True)) + b"\n")
    drill_path.write_bytes(canonical_json(_make_osaka_whale_drill()) + b"\n")

    out_json = tmp_path / "shadow_bundle.json"
    out_md = tmp_path / "shadow_bundle.md"

    rc = shadow_cli.main(
        [
            "--cl-probe-json",
            str(cl_path),
            "--wsteth-pools-json",
            str(ws_path),
            "--osaka-whale-drill-json",
            str(drill_path),
            "--surge-deposit-eth",
            "109",
            "--slippage-bps",
            "15",
            "--verify-python-parity",
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ],
        bridge=rust_bridge,
    )
    assert rc == 0
    stdout_doc = loads_strict_json(capsys.readouterr().out)
    assert stdout_doc["schema"] == SHADOW_BUNDLE_SCHEMA
    assert stdout_doc["capture_mode"] == CAPTURE_MODE_OFFLINE
    assert stdout_doc["capture_requests_used"] == 0
    assert stdout_doc["tx_count"] == 2
    assert stdout_doc["total_calldata_bytes"] == 264
    assert stdout_doc["rpc_cost_usd_micros"] == 0

    disk_report = loads_strict_json(out_json.read_bytes())
    assert verify_dual_deep_2tx_shadow_bundle_report(disk_report) is True
    assert disk_report["provenance"]["cl_probe_file_sha256"] == sha256_hex(cl_path.read_bytes())
    assert disk_report["provenance"]["wsteth_pools_file_sha256"] == sha256_hex(ws_path.read_bytes())
    assert out_md.is_file() and "264 B" in out_md.read_text(encoding="utf-8")

    # Overwrite refusal on existing --output-json (exit 2).
    rc_overwrite = shadow_cli.main(
        [
            "--cl-probe-json",
            str(cl_path),
            "--wsteth-pools-json",
            str(ws_path),
            "--output-json",
            str(out_json),
        ],
        bridge=rust_bridge,
    )
    assert rc_overwrite == 2
    assert "refused" in capsys.readouterr().err

    # Symlink output refusal (exit 2).
    sym_out = tmp_path / "sym_out.json"
    sym_out.symlink_to(tmp_path / "real_target.json")
    rc_sym = shadow_cli.main(
        [
            "--cl-probe-json",
            str(cl_path),
            "--wsteth-pools-json",
            str(ws_path),
            "--output-json",
            str(sym_out),
        ],
        bridge=rust_bridge,
    )
    assert rc_sym == 2
    assert "symlink" in capsys.readouterr().err

    # Symlink input refusal (exit 2).
    sym_in = tmp_path / "sym_cl.json"
    sym_in.symlink_to(cl_path)
    rc_sym_in = shadow_cli.main(
        [
            "--cl-probe-json",
            str(sym_in),
            "--wsteth-pools-json",
            str(ws_path),
            "--output-json",
            str(tmp_path / "never_written.json"),
        ],
        bridge=rust_bridge,
    )
    assert rc_sym_in == 2
    assert not (tmp_path / "never_written.json").exists()

    # Mixing offline and live flags refused (exit 2).
    rc_mix = shadow_cli.main(
        [
            "--cl-probe-json",
            str(cl_path),
            "--wsteth-pools-json",
            str(ws_path),
            "--live-block",
            "latest",
            "--ledger-path",
            str(tmp_path / "ledger.sqlite3"),
            "--evidence-dir",
            str(tmp_path / "ev"),
            "--output-json",
            str(tmp_path / "mix.json"),
        ],
        bridge=rust_bridge,
    )
    assert rc_mix == 2


# ---------------------------------------------------------------------------
# 6. Mocked Live Same-Block 8-Call Free Multicall3 CLI + Reorg Refusal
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


class _Unified8CallMainnetRpc:
    """Simulates a pinned Ethereum Mainnet block serving BOTH 4-call probes (8 calls total)."""

    def __init__(
        self,
        *,
        block_number: int = PINNED_BLOCK,
        block_hash: str = PINNED_BLOCK_HASH,
        reorg_second_header_hash: str | None = None,
    ) -> None:
        self.block_number = block_number
        self.block_hash = block_hash
        self.parent_hash = PINNED_PARENT_HASH
        self.timestamp = PINNED_TIMESTAMP
        self.base_fee_wei = PINNED_BASE_FEE_WEI
        self.exchange_rate_wad = EXCHANGE_RATE_WAD
        self.reorg_second_header_hash = reorg_second_header_hash
        self.header_calls = 0
        self.rpc_calls: list[dict[str, Any]] = []

        # Direct Ekubo ETH/rETH pool (-145_500, deep multi-tick ladder).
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

        # Direct UniV3/UniV4 pools (standard valid states so CL probe succeeds cleanly).
        self.v3_100 = (1_571, 85_702_342_881_059_841_580_779_280_873, 200 * WAD)
        self.v3_500 = (1_530, 85_529_003_553_096_462_658_773_784_012, 50 * WAD)
        self.v4_c1 = (-1_321, 74_167_827_843_546_299_488_755_410_891, 500 * WAD)
        self.v4_e8 = (-1_521, 73_426_683_810_339_818_845_197_973_707, 50 * WAD)

        # Leg 1 Ekubo ETH/wstETH pool.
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

        # Leg 2 UniV4 wstETH/rETH primary + secondary pools.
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
        self.v4_s_ticks: dict[int, tuple[int, int]] = {
            650: (self.v4_s_liq, self.v4_s_liq),
        }
        self.v4_s_bitmap = _build_bitmap_words(
            list(self.v4_s_ticks), q2.UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING
        )

        # Ekubo tick slot reverse lookup across BOTH Ekubo pools!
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

    def _respond_subcall(self, target: str, calldata: bytes) -> tuple[bool, bytes]:
        target = target.lower()
        sel, args = calldata[:4], calldata[4:]

        if target == MULTICALL3:
            if sel == SEL_GET_BLOCK_NUMBER:
                return True, _w(self.block_number)
            if sel == cl_probe_script.SEL_GET_LAST_BLOCK_HASH:
                return True, bytes.fromhex(self.parent_hash[2:])
            if sel == cl_probe_script.SEL_GET_CHAIN_ID:
                return True, _w(1)

        if target == RETH_TOKEN:
            if sel == SEL_GET_EXCHANGE_RATE:
                return True, _w(self.exchange_rate_wad)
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
            self.header_calls += 1
            bhash = (
                self.reorg_second_header_hash
                if (self.header_calls == 2 and self.reorg_second_header_hash is not None)
                else self.block_hash
            )
            payload = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "number": hex(self.block_number),
                    "hash": bhash,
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
            results = [self._respond_subcall(t, d) for t, _, d in subcalls]
            encoded = "0x" + abi_encode(["(bool,bytes)[]"], [results]).hex()
            payload = {"jsonrpc": "2.0", "id": req_id, "result": encoded}
            return 200, json.dumps(payload).encode("utf-8")

        raise AssertionError(f"unexpected RPC method: {method}")


def test_mocked_live_same_block_8_call_multicall3_cli_and_reorg_refusal(
    tmp_path: Path,
    rust_bridge: FastpathBridge,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Live mode executes EXACTLY 8 free Multicall3 calls on one block and rejects reorgs."""
    rpc = _Unified8CallMainnetRpc()
    ledger_path = tmp_path / "wsteth_ledger.sqlite3"
    evidence_dir = tmp_path / "evidence"
    out_json = tmp_path / "live_shadow_bundle.json"
    out_md = tmp_path / "live_shadow_bundle.md"

    rc = shadow_cli.main(
        [
            "--live-block",
            "latest",
            "--ledger-path",
            str(ledger_path),
            "--evidence-dir",
            str(evidence_dir),
            "--rpc-url",
            "https://ethereum-rpc.publicnode.com",
            "--surge-deposit-eth",
            "109",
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
    assert len(rpc.rpc_calls) == 8
    # Call 1 resolves "latest"; Call 5 explicitly pins hex(PINNED_BLOCK)!
    assert rpc.rpc_calls[0]["method"] == "eth_getBlockByNumber"
    assert rpc.rpc_calls[0]["params"] == ["latest", False]
    assert rpc.rpc_calls[4]["method"] == "eth_getBlockByNumber"
    assert rpc.rpc_calls[4]["params"] == [hex(PINNED_BLOCK), False]

    stdout_doc = loads_strict_json(capsys.readouterr().out)
    assert stdout_doc["capture_mode"] == CAPTURE_MODE_LIVE_MULTICALL3
    assert stdout_doc["capture_requests_used"] == 8
    assert stdout_doc["tx_count"] == 2
    assert stdout_doc["total_calldata_bytes"] == 264
    assert stdout_doc["rpc_cost_usd_micros"] == 0

    disk_report = loads_strict_json(out_json.read_bytes())
    assert verify_dual_deep_2tx_shadow_bundle_report(disk_report) is True
    assert disk_report["block_binding"]["block_number"] == PINNED_BLOCK
    assert disk_report["block_binding"]["block_hash"] == PINNED_BLOCK_HASH
    assert disk_report["provenance"]["capture_mode"] == CAPTURE_MODE_LIVE_MULTICALL3
    assert disk_report["provenance"]["capture_requests_used"] == 8
    assert (evidence_dir / "cl_probe.json").is_file()
    assert (evidence_dir / "wsteth_pools.json").is_file()
    assert ledger_path.is_file()
    assert out_md.is_file()

    # Reorg between Call 1 and Call 5 -> strict block_hash mismatch fails closed (exit 2)!
    rpc_reorg = _Unified8CallMainnetRpc(reorg_second_header_hash="0x" + "fe" * 32)
    out_reorg = tmp_path / "reorg_shadow_bundle.json"
    rc_reorg = shadow_cli.main(
        [
            "--live-block",
            str(PINNED_BLOCK),
            "--ledger-path",
            str(tmp_path / "reorg_ledger.sqlite3"),
            "--evidence-dir",
            str(tmp_path / "reorg_evidence"),
            "--output-json",
            str(out_reorg),
        ],
        bridge=rust_bridge,
        http_post=rpc_reorg.http_post,
        clock=_make_ms_clock(),
        sleep_ms=lambda _: None,
    )
    assert rc_reorg == 2
    assert "reorg/drift" in capsys.readouterr().err
    assert not out_reorg.exists()


def test_calldata_decoders_reject_corrupt_length_selector_and_reserved_bits(
    rust_bridge: FastpathBridge,
) -> None:
    """Packed calldata decoders fail closed on bad length, selector, or reserved bits."""
    probe = _make_cl_probe()
    pools = _make_wsteth_pools_snapshot(multi_v4=True)
    report = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        bridge=rust_bridge,
        surge_deposit_eth_wei=109 * WAD,
    )
    tx1, tx2 = report["shadow_bundle"]["transactions"]

    # Bad length
    with pytest.raises(ValueError, match="100 bytes"):
        decode_atomic_ekubo_packed_calldata(tx1["calldata_hex"] + "00")
    with pytest.raises(ValueError, match="164 bytes"):
        decode_atomic_wsteth_two_hop_packed_calldata(tx2["calldata_hex"] + "00")

    # Bad selector
    with pytest.raises(ValueError, match="selector mismatch"):
        decode_atomic_ekubo_packed_calldata("0xdeadbeef" + tx1["calldata_hex"][10:])
    with pytest.raises(ValueError, match="selector mismatch"):
        decode_atomic_wsteth_two_hop_packed_calldata("0xdeadbeef" + tx2["calldata_hex"][10:])

    # Reserved bit [255] set in Ekubo word1
    d1 = decode_atomic_ekubo_packed_calldata(tx1["calldata_hex"])
    bad_w1 = d1["word1"] | (1 << 255)
    bad_cd1 = (
        EKUBO_PACKED_SELECTOR_HEX
        + abi_encode(
            ["bytes32", "uint256", "uint256"],
            [bytes.fromhex(EKUBO_ETH_RETH_POOL_CONFIG[2:]), d1["word0"], bad_w1],
        ).hex()
    )
    with pytest.raises(ValueError, match="reserved bit"):
        decode_atomic_ekubo_packed_calldata(bad_cd1)

    # Reserved bit [239] set in wstETH word0 and bit [224] set in word3
    d2 = decode_atomic_wsteth_two_hop_packed_calldata(tx2["calldata_hex"])
    bad_ws_w0 = d2["word0"] | (1 << 239)
    bad_cd2_w0 = (
        WSTETH_PACKED_SELECTOR_HEX
        + abi_encode(
            ["bytes32", "uint256", "uint256", "uint256", "uint256"],
            [
                bytes.fromhex(DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG[2:]),
                bad_ws_w0,
                d2["word1"],
                d2["word2"],
                d2["word3"],
            ],
        ).hex()
    )
    with pytest.raises(ValueError, match="word0 reserved"):
        decode_atomic_wsteth_two_hop_packed_calldata(bad_cd2_w0)

    bad_ws_w3 = d2["word3"] | (1 << 224)
    bad_cd2_w3 = (
        WSTETH_PACKED_SELECTOR_HEX
        + abi_encode(
            ["bytes32", "uint256", "uint256", "uint256", "uint256"],
            [
                bytes.fromhex(DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG[2:]),
                d2["word0"],
                d2["word1"],
                d2["word2"],
                bad_ws_w3,
            ],
        ).hex()
    )
    with pytest.raises(ValueError, match="word3 reserved"):
        decode_atomic_wsteth_two_hop_packed_calldata(bad_cd2_w3)


def test_provenance_timestamp_and_base_fee_drift_refused(
    rust_bridge: FastpathBridge,
) -> None:
    """Disagreeing block_timestamp or base_fee between cl_probe and wsteth_pools fails closed."""
    probe = _make_cl_probe(timestamp=PINNED_TIMESTAMP, base_fee_wei=PINNED_BASE_FEE_WEI)
    base_pools = _make_wsteth_pools_snapshot()

    def _with_prov(ts: int, bf: int) -> dict[str, Any]:
        mut = {k: v for k, v in base_pools.items() if k != "report_sha256"}
        mut["provenance"] = {
            "block_number": PINNED_BLOCK,
            "block_hash": PINNED_BLOCK_HASH,
            "block_timestamp": ts,
            "base_fee_per_gas_wei": str(bf),
        }
        return {**mut, "report_sha256": sha256_hex(canonical_json(mut))}

    with pytest.raises(ValueError, match="timestamp mismatch"):
        build_dual_deep_2tx_shadow_bundle(
            cl_probe=probe,
            wsteth_pools=_with_prov(PINNED_TIMESTAMP + 12, PINNED_BASE_FEE_WEI),
            bridge=rust_bridge,
            surge_deposit_eth_wei=72 * WAD,
        )

    with pytest.raises(ValueError, match="base_fee mismatch"):
        build_dual_deep_2tx_shadow_bundle(
            cl_probe=probe,
            wsteth_pools=_with_prov(PINNED_TIMESTAMP, PINNED_BASE_FEE_WEI + 1),
            bridge=rust_bridge,
            surge_deposit_eth_wei=72 * WAD,
        )


# ---------------------------------------------------------------------------
# 8. Wave 57: Optional zero-default cross-tick dynamic gas calibration
# ---------------------------------------------------------------------------


def _make_deterministic_perf_clock(
    start_ns: int = 10_000_000,
    step_ns: int = 250_000,
) -> Callable[[], int]:
    cur = start_ns

    def _tick() -> int:
        nonlocal cur
        val = cur
        cur += step_ns
        return val

    return _tick


def test_dynamic_cross_tick_gas_default_zero_bit_identical_and_calibrated_rust_python_parity(
    rust_bridge: FastpathBridge,
) -> None:
    """Default (0, 0) emits zero new keys/hashes; calibrated (3305, 3305) matches Rust == Python."""
    probe = _make_cl_probe()
    pools = _make_wsteth_pools_snapshot(multi_v4=True)
    drill = _make_osaka_whale_drill(ekubo_0d_gas=221_400, wsteth_0d_gas=331_800)

    # 1. Default omitted vs explicit (0, 0): 100% bit-for-bit identical JSON, hashes & Markdown.
    default_omitted = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=109 * WAD,
        deadline_offset_s=36,
        slippage_bps=25,
        bribe_share_bps=9_000,
        verify_python_parity=True,
        perf_counter_ns=_make_deterministic_perf_clock(),
    )
    default_zero = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=109 * WAD,
        deadline_offset_s=36,
        slippage_bps=25,
        bribe_share_bps=9_000,
        ekubo_per_crossed_tick_gas=0,
        wsteth_per_crossed_tick_gas=0,
        verify_python_parity=True,
        perf_counter_ns=_make_deterministic_perf_clock(),
    )
    assert "ekubo_per_crossed_tick_gas" not in default_omitted["parameters"]
    assert "wsteth_per_crossed_tick_gas" not in default_omitted["parameters"]
    assert canonical_json(default_omitted) == canonical_json(default_zero)
    assert default_omitted["report_sha256"] == default_zero["report_sha256"]
    assert (
        default_omitted["shadow_bundle"]["bundle_calldata_sha256"]
        == default_zero["shadow_bundle"]["bundle_calldata_sha256"]
    )
    md_default = render_dual_deep_2tx_shadow_bundle_markdown(default_omitted)
    assert md_default == render_dual_deep_2tx_shadow_bundle_markdown(default_zero)
    assert "Dynamic Cross-Tick Gas Calibration" not in md_default

    # 2. Calibrated (3_305, 3_305) with compiled Rust + verify_python_parity=True AND fallback.
    cal_rust = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=109 * WAD,
        deadline_offset_s=36,
        slippage_bps=25,
        bribe_share_bps=9_000,
        ekubo_per_crossed_tick_gas=3_305,
        wsteth_per_crossed_tick_gas=3_305,
        verify_python_parity=True,
        perf_counter_ns=_make_deterministic_perf_clock(),
    )
    cal_py = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        osaka_whale_drill=drill,
        bridge=None,
        allow_python_fallback=True,
        surge_deposit_eth_wei=109 * WAD,
        deadline_offset_s=36,
        slippage_bps=25,
        bribe_share_bps=9_000,
        ekubo_per_crossed_tick_gas=3_305,
        wsteth_per_crossed_tick_gas=3_305,
        perf_counter_ns=_make_deterministic_perf_clock(),
    )
    _assert_no_floats(cal_rust)
    _assert_all_safety_flags(cal_rust)
    assert verify_dual_deep_2tx_shadow_bundle_report(cal_rust) is True
    assert verify_dual_deep_2tx_shadow_bundle_report(cal_py) is True
    assert cal_rust["provenance"]["compute_backend"] == COMPUTE_BACKEND_RUST
    assert cal_rust["provenance"]["python_parity_verified"] is True
    assert cal_py["provenance"]["compute_backend"] == COMPUTE_BACKEND_PYTHON_FALLBACK

    # Exact 0-wei Rust == Python fallback parity across plan, gas, bribe, and packed calldata.
    assert cal_rust["plan"] == cal_py["plan"]
    assert cal_rust["shadow_bundle"] == cal_py["shadow_bundle"]
    assert cal_rust["parameters"] == cal_py["parameters"]
    assert cal_rust["parameters"]["ekubo_per_crossed_tick_gas"] == 3_305
    assert cal_rust["parameters"]["wsteth_per_crossed_tick_gas"] == 3_305

    base_ek_gas = cal_rust["parameters"]["ekubo_0d_gas"]
    base_ws_gas = cal_rust["parameters"]["wsteth_two_hop_0d_gas"]
    base_seq_gas = cal_rust["parameters"]["sequential_2tx_gas"]
    cal_bundle = cal_rust["shadow_bundle"]
    tx1, tx2 = cal_bundle["transactions"]
    assert tx1["estimated_gas"] >= base_ek_gas
    assert tx2["estimated_gas"] >= base_ws_gas
    assert (tx1["estimated_gas"] - base_ek_gas) % 3_305 == 0
    assert (tx2["estimated_gas"] - base_ws_gas) % 3_305 == 0
    assert cal_bundle["total_estimated_gas"] == (
        base_seq_gas + (tx1["estimated_gas"] - base_ek_gas) + (tx2["estimated_gas"] - base_ws_gas)
    )
    assert (
        cal_bundle["total_estimated_gas"] > default_omitted["shadow_bundle"]["total_estimated_gas"]
    )

    # Net profit and bribe strictly reflect exact dynamic gas cost.
    joint_redeemed = (
        cal_bundle["total_reth_amount_wei"] * cal_rust["block_binding"]["exchange_rate_wad"]
    ) // WAD
    expected_net = (
        joint_redeemed
        - cal_bundle["total_quoted_eth_in_wei"]
        - cal_bundle["total_estimated_gas"] * cal_rust["parameters"]["base_fee_wei"]
    )
    assert cal_rust["plan"]["selected_net_profit_wei"] == expected_net
    assert (
        cal_rust["plan"]["selected_net_profit_wei"]
        < (default_omitted["plan"]["selected_net_profit_wei"])
    )
    assert (
        cal_rust["plan"]["policy_max_bribe_wei"] < (default_omitted["plan"]["policy_max_bribe_wei"])
    )
    assert tx1["bribe_wei"] + tx2["bribe_wei"] == cal_rust["plan"]["policy_max_bribe_wei"]
    assert tx1["expected_gross_profit_wei"] >= tx1["bribe_wei"] + tx1["min_net_eth_after_bribe_wei"]
    assert tx2["expected_gross_profit_wei"] >= tx2["bribe_wei"] + tx2["min_net_eth_after_bribe_wei"]

    # Markdown renders dynamic cross-tick gas calibration cleanly.
    md_cal = render_dual_deep_2tx_shadow_bundle_markdown(cal_rust)
    assert "Dynamic Cross-Tick Gas Calibration" in md_cal
    assert "+3,305 gas/tick" in md_cal
    assert f"{cal_bundle['total_estimated_gas']:,}" in md_cal

    # 3. Asymmetric dynamic tick gas: (3_305, 0) and (0, 3_305) with Rust == Python parity.
    ek_only_cal = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=109 * WAD,
        ekubo_per_crossed_tick_gas=3_305,
        wsteth_per_crossed_tick_gas=0,
        verify_python_parity=True,
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(ek_only_cal) is True
    assert ek_only_cal["parameters"]["ekubo_per_crossed_tick_gas"] == 3_305
    assert ek_only_cal["parameters"]["wsteth_per_crossed_tick_gas"] == 0
    assert ek_only_cal["shadow_bundle"]["transactions"][1]["estimated_gas"] == base_ws_gas

    ws_only_cal = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=109 * WAD,
        ekubo_per_crossed_tick_gas=0,
        wsteth_per_crossed_tick_gas=3_305,
        verify_python_parity=True,
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(ws_only_cal) is True
    assert ws_only_cal["parameters"]["ekubo_per_crossed_tick_gas"] == 0
    assert ws_only_cal["parameters"]["wsteth_per_crossed_tick_gas"] == 3_305
    assert ws_only_cal["shadow_bundle"]["transactions"][0]["estimated_gas"] == base_ek_gas

    # 4. Single-tx plans & none_profitable with dynamic cross-tick gas active.
    ek_single_cal = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        bridge=rust_bridge,
        surge_deposit_eth_wei=5 * WAD,
        base_fee_wei=20 * GWEI,
        ekubo_per_crossed_tick_gas=3_305,
        wsteth_per_crossed_tick_gas=3_305,
        verify_python_parity=True,
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(ek_single_cal) is True
    assert ek_single_cal["plan"]["selected_plan"] == STRATEGY_EKUBO_DIRECT_ONLY
    assert (
        ek_single_cal["shadow_bundle"]["total_estimated_gas"]
        == (ek_single_cal["shadow_bundle"]["transactions"][0]["estimated_gas"])
    )

    probe_exp_ek = _make_cl_probe(ekubo_tick=-168_000, ekubo_liquidity=5_000 * WAD)
    ws_single_cal = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe_exp_ek,
        wsteth_pools=pools,
        bridge=rust_bridge,
        surge_deposit_eth_wei=10 * WAD,
        base_fee_wei=PINNED_BASE_FEE_WEI,
        ekubo_per_crossed_tick_gas=3_305,
        wsteth_per_crossed_tick_gas=3_305,
        verify_python_parity=True,
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(ws_single_cal) is True
    assert ws_single_cal["plan"]["selected_plan"] == STRATEGY_WSTETH_TWO_HOP_ONLY
    assert (
        ws_single_cal["shadow_bundle"]["total_estimated_gas"]
        == (ws_single_cal["shadow_bundle"]["transactions"][0]["estimated_gas"])
    )

    none_cal = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        bridge=rust_bridge,
        surge_deposit_eth_wei=24 * WAD,
        base_fee_wei=50_000 * GWEI,
        ekubo_per_crossed_tick_gas=3_305,
        wsteth_per_crossed_tick_gas=3_305,
        verify_python_parity=True,
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(none_cal) is True
    assert none_cal["plan"]["selected_plan"] == WINNER_NONE_PROFITABLE
    assert none_cal["shadow_bundle"]["total_estimated_gas"] == 0
    assert none_cal["parameters"]["ekubo_per_crossed_tick_gas"] == 3_305


def test_dynamic_cross_tick_gas_validation_and_cli_flags(
    tmp_path: Path,
    rust_bridge: FastpathBridge,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """API and CLI strictly enforce 0..=200_000 integer bounds and wire flags end-to-end."""
    probe = _make_cl_probe()
    pools = _make_wsteth_pools_snapshot(multi_v4=True)

    # Direct API strict rejections (negative, > MAX, bool, float, str).
    for kwarg in ("ekubo_per_crossed_tick_gas", "wsteth_per_crossed_tick_gas"):
        with pytest.raises(ValueError, match=kwarg):
            build_dual_deep_2tx_shadow_bundle(
                cl_probe=probe,
                wsteth_pools=pools,
                bridge=rust_bridge,
                surge_deposit_eth_wei=72 * WAD,
                **{kwarg: -1},
            )
        with pytest.raises(ValueError, match=kwarg):
            build_dual_deep_2tx_shadow_bundle(
                cl_probe=probe,
                wsteth_pools=pools,
                bridge=rust_bridge,
                surge_deposit_eth_wei=72 * WAD,
                **{kwarg: MAX_PER_CROSSED_TICK_GAS + 1},
            )
        for bad_val in (True, False, 3305.0, "3305"):
            with pytest.raises(TypeError, match=kwarg):
                build_dual_deep_2tx_shadow_bundle(
                    cl_probe=probe,
                    wsteth_pools=pools,
                    bridge=rust_bridge,
                    surge_deposit_eth_wei=72 * WAD,
                    **{kwarg: bad_val},  # type: ignore[arg-type]
                )

    cl_path = tmp_path / "cl_probe.json"
    ws_path = tmp_path / "wsteth_pools.json"
    cl_path.write_bytes(canonical_json(probe) + b"\n")
    ws_path.write_bytes(canonical_json(pools) + b"\n")

    # CLI offline with calibrated (3305, 3305) + parity verification.
    out_cal = tmp_path / "cal_bundle.json"
    out_md = tmp_path / "cal_bundle.md"
    rc = shadow_cli.main(
        [
            "--cl-probe-json",
            str(cl_path),
            "--wsteth-pools-json",
            str(ws_path),
            "--surge-deposit-eth",
            "109",
            "--ekubo-per-crossed-tick-gas",
            "3305",
            "--wsteth-per-crossed-tick-gas",
            "3305",
            "--verify-python-parity",
            "--output-json",
            str(out_cal),
            "--output-md",
            str(out_md),
        ],
        bridge=rust_bridge,
        perf_counter_ns=_make_deterministic_perf_clock(),
    )
    assert rc == 0
    capsys.readouterr()
    cal_doc = loads_strict_json(out_cal.read_bytes())
    assert verify_dual_deep_2tx_shadow_bundle_report(cal_doc) is True
    assert cal_doc["parameters"]["ekubo_per_crossed_tick_gas"] == 3_305
    assert cal_doc["parameters"]["wsteth_per_crossed_tick_gas"] == 3_305
    assert (
        cal_doc["shadow_bundle"]["total_estimated_gas"]
        > (cal_doc["parameters"]["sequential_2tx_gas"])
    )
    assert "+3,305 gas/tick" in out_md.read_text(encoding="utf-8")

    # CLI default vs explicit 0/0 produces bit-identical output JSON & hashes.
    out_def = tmp_path / "def_bundle.json"
    out_zero = tmp_path / "zero_bundle.json"
    assert (
        shadow_cli.main(
            [
                "--cl-probe-json",
                str(cl_path),
                "--wsteth-pools-json",
                str(ws_path),
                "--surge-deposit-eth",
                "109",
                "--output-json",
                str(out_def),
            ],
            bridge=rust_bridge,
            perf_counter_ns=_make_deterministic_perf_clock(),
        )
        == 0
    )
    assert (
        shadow_cli.main(
            [
                "--cl-probe-json",
                str(cl_path),
                "--wsteth-pools-json",
                str(ws_path),
                "--surge-deposit-eth",
                "109",
                "--ekubo-per-crossed-tick-gas",
                "0",
                "--wsteth-per-crossed-tick-gas",
                "0",
                "--output-json",
                str(out_zero),
            ],
            bridge=rust_bridge,
            perf_counter_ns=_make_deterministic_perf_clock(),
        )
        == 0
    )
    capsys.readouterr()
    assert out_def.read_bytes() == out_zero.read_bytes()

    # CLI parser rejects negative, > 200_000, float, non-int fail-closed (SystemExit 2).
    for flag in ("--ekubo-per-crossed-tick-gas", "--wsteth-per-crossed-tick-gas"):
        for bad_arg in ("-1", str(MAX_PER_CROSSED_TICK_GAS + 1), "3305.5", "notanint"):
            bad_out = tmp_path / f"bad_{flag.strip('-')}_{bad_arg}.json"
            with pytest.raises(SystemExit) as exc_info:
                shadow_cli.main(
                    [
                        "--cl-probe-json",
                        str(cl_path),
                        "--wsteth-pools-json",
                        str(ws_path),
                        flag,
                        bad_arg,
                        "--output-json",
                        str(bad_out),
                    ],
                    bridge=rust_bridge,
                )
            assert exc_info.value.code == 2
            assert not bad_out.exists()
    capsys.readouterr()

    # Crafted Namespace bypass rejected in execute_cli BEFORE any I/O.
    parser = shadow_cli.build_arg_parser()
    for attr in ("ekubo_per_crossed_tick_gas", "wsteth_per_crossed_tick_gas"):
        for bad_ns_val in (-1, MAX_PER_CROSSED_TICK_GAS + 1, True, 3305.0):
            ns = parser.parse_args(
                [
                    "--cl-probe-json",
                    str(cl_path),
                    "--wsteth-pools-json",
                    str(ws_path),
                    "--output-json",
                    str(tmp_path / f"ns_{attr}_{type(bad_ns_val).__name__}.json"),
                ]
            )
            setattr(ns, attr, bad_ns_val)
            with pytest.raises(ValueError, match="0\\.\\.200000"):
                shadow_cli.execute_cli(ns, bridge=rust_bridge)


def test_dynamic_cross_tick_gas_tamper_matrix(rust_bridge: FastpathBridge) -> None:
    """Fail-closed tamper matrix rejects forged dynamic tick gas params, gas totals, and 0/0."""
    probe = _make_cl_probe()
    pools = _make_wsteth_pools_snapshot(multi_v4=True)
    drill = _make_osaka_whale_drill(ekubo_0d_gas=221_400, wsteth_0d_gas=331_800)

    clean_default = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=109 * WAD,
    )
    clean_cal = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=109 * WAD,
        ekubo_per_crossed_tick_gas=3_305,
        wsteth_per_crossed_tick_gas=3_305,
    )
    clean_ek_only = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=109 * WAD,
        ekubo_per_crossed_tick_gas=3_305,
        wsteth_per_crossed_tick_gas=0,
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(clean_default) is True
    assert verify_dual_deep_2tx_shadow_bundle_report(clean_cal) is True
    assert verify_dual_deep_2tx_shadow_bundle_report(clean_ek_only) is True

    tamper_cases: list[tuple[str, dict[str, Any]]] = []

    # 1. Explicit both-zero keys injected into default-0 report.
    m1 = copy.deepcopy(clean_default)
    m1["parameters"]["ekubo_per_crossed_tick_gas"] = 0
    m1["parameters"]["wsteth_per_crossed_tick_gas"] = 0
    tamper_cases.append(("default_explicit_both_zero_keys", _reseal_report(m1)))

    # 2. Only ekubo_per_crossed_tick_gas present (missing wsteth key).
    m2 = copy.deepcopy(clean_cal)
    del m2["parameters"]["wsteth_per_crossed_tick_gas"]
    tamper_cases.append(("missing_wsteth_tick_gas_key", _reseal_report(m2)))

    # 3. Only wsteth_per_crossed_tick_gas present (missing ekubo key).
    m3 = copy.deepcopy(clean_cal)
    del m3["parameters"]["ekubo_per_crossed_tick_gas"]
    tamper_cases.append(("missing_ekubo_tick_gas_key", _reseal_report(m3)))

    # 4-8. Invalid parameter types / bounds for per-crossed-tick gas.
    for label, key, bad_val in (
        ("forged_ek_tick_gas_negative", "ekubo_per_crossed_tick_gas", -1),
        ("forged_ws_tick_gas_negative", "wsteth_per_crossed_tick_gas", -1),
        (
            "forged_ek_tick_gas_above_max",
            "ekubo_per_crossed_tick_gas",
            MAX_PER_CROSSED_TICK_GAS + 1,
        ),
        (
            "forged_ws_tick_gas_above_max",
            "wsteth_per_crossed_tick_gas",
            MAX_PER_CROSSED_TICK_GAS + 1,
        ),
        ("forged_ek_tick_gas_bool", "ekubo_per_crossed_tick_gas", True),
        ("forged_ws_tick_gas_float", "wsteth_per_crossed_tick_gas", 3305.0),
    ):
        mut = copy.deepcopy(clean_cal)
        mut["parameters"][key] = bad_val
        tamper_cases.append((label, _reseal_report(mut)))

    # 9. Both-zero explicit keys on calibrated bundle.
    m9 = copy.deepcopy(clean_cal)
    m9["parameters"]["ekubo_per_crossed_tick_gas"] = 0
    m9["parameters"]["wsteth_per_crossed_tick_gas"] = 0
    tamper_cases.append(("calibrated_forged_both_zero", _reseal_report(m9)))

    # 10. Forged ekubo_per_crossed_tick_gas breaking modulo congruence on tx1.estimated_gas.
    m10 = copy.deepcopy(clean_cal)
    m10["parameters"]["ekubo_per_crossed_tick_gas"] = 3_304
    tamper_cases.append(("forged_ek_tick_gas_breaks_divisibility", _reseal_report(m10)))

    # 11. Forged total_estimated_gas mismatch (+1).
    m11 = copy.deepcopy(clean_cal)
    m11["shadow_bundle"]["total_estimated_gas"] += 1
    tamper_cases.append(("forged_total_estimated_gas_plus_1", _reseal_report(m11)))

    # 12. Forged tx1.estimated_gas & total_estimated_gas by +3305 (valid multiple) with stale net.
    m12 = copy.deepcopy(clean_cal)
    m12["shadow_bundle"]["transactions"][0]["estimated_gas"] += 3_305
    m12["shadow_bundle"]["total_estimated_gas"] += 3_305
    tamper_cases.append(("forged_tx1_and_total_gas_stale_net_profit", _reseal_report(m12)))

    # 13. Forged tx1.estimated_gas below base ekubo_0d_gas.
    m13 = copy.deepcopy(clean_cal)
    m13["shadow_bundle"]["transactions"][0]["estimated_gas"] = (
        m13["parameters"]["ekubo_0d_gas"] - 3_305
    )
    m13["shadow_bundle"]["total_estimated_gas"] = (
        m13["parameters"]["sequential_2tx_gas"]
        + (
            m13["shadow_bundle"]["transactions"][0]["estimated_gas"]
            - m13["parameters"]["ekubo_0d_gas"]
        )
        + (
            m13["shadow_bundle"]["transactions"][1]["estimated_gas"]
            - m13["parameters"]["wsteth_two_hop_0d_gas"]
        )
    )
    tamper_cases.append(("forged_tx1_gas_below_base_0d", _reseal_report(m13)))

    # 14. Forged tx2 extra gas when wsteth_per_crossed_tick_gas == 0 on asymmetric bundle.
    m14 = copy.deepcopy(clean_ek_only)
    m14["shadow_bundle"]["transactions"][1]["estimated_gas"] += 3_305
    m14["shadow_bundle"]["total_estimated_gas"] += 3_305
    tamper_cases.append(("forged_ws_extra_gas_when_ws_tick_gas_zero", _reseal_report(m14)))

    # 15. Forged total_estimated_gas on default-0 bundle.
    m15 = copy.deepcopy(clean_default)
    m15["shadow_bundle"]["total_estimated_gas"] += 3_305
    tamper_cases.append(("forged_default_zero_total_estimated_gas", _reseal_report(m15)))

    # 16. Forged stripped dynamic keys on calibrated bundle (total_estimated_gas != seq_2tx_gas).
    m16 = copy.deepcopy(clean_cal)
    del m16["parameters"]["ekubo_per_crossed_tick_gas"]
    del m16["parameters"]["wsteth_per_crossed_tick_gas"]
    tamper_cases.append(("stripped_dynamic_keys_from_calibrated_bundle", _reseal_report(m16)))

    for name, mutated in tamper_cases:
        assert verify_dual_deep_2tx_shadow_bundle_report(mutated) is False, (
            f"dynamic tick gas tamper case {name!r} unexpectedly passed verification"
        )


def test_min_dual_leg_floor_zero_compat_all_4_combos_wave58_7eth_regression_and_cli(
    rust_bridge: FastpathBridge,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Default 0 is bit-identical; 4 combos match Rust == Python; 7 ETH dust leg fixed; CLI ok."""
    probe = _make_cl_probe()
    pools = _make_wsteth_pools_snapshot(multi_v4=True)
    drill = _make_osaka_whale_drill(ekubo_0d_gas=221_400, wsteth_0d_gas=331_800)

    # 1. Default omitted vs explicit min_dual_leg_reth_wei=0: 100% bit-for-bit identical.
    b_omitted = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=109 * WAD,
        verify_python_parity=True,
        perf_counter_ns=_make_deterministic_perf_clock(),
    )
    b_zero = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=109 * WAD,
        min_dual_leg_reth_wei=DEFAULT_MIN_DUAL_LEG_RETH_WEI,
        verify_python_parity=True,
        perf_counter_ns=_make_deterministic_perf_clock(),
    )
    assert "min_dual_leg_reth_wei" not in b_omitted["parameters"]
    assert canonical_json(b_omitted) == canonical_json(b_zero)
    assert b_omitted["report_sha256"] == b_zero["report_sha256"]
    md_omitted = render_dual_deep_2tx_shadow_bundle_markdown(b_omitted)
    assert md_omitted == render_dual_deep_2tx_shadow_bundle_markdown(b_zero)
    assert "Min Dual-Leg Floor" not in md_omitted

    # 2. All 4 combinations (tick_gas == 0 vs 3305) x (min_dual_leg == 0 vs 0.1 rETH):
    #    exact 0-wei Rust == Python fallback parity & valid verification.
    for ek_tg, ws_tg in ((0, 0), (3_305, 3_305)):
        for floor_wei in (0, RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI):
            r_rust = build_dual_deep_2tx_shadow_bundle(
                cl_probe=probe,
                wsteth_pools=pools,
                osaka_whale_drill=drill,
                bridge=rust_bridge,
                surge_deposit_eth_wei=109 * WAD,
                ekubo_per_crossed_tick_gas=ek_tg,
                wsteth_per_crossed_tick_gas=ws_tg,
                min_dual_leg_reth_wei=floor_wei,
                verify_python_parity=True,
                perf_counter_ns=_make_deterministic_perf_clock(),
            )
            r_py = build_dual_deep_2tx_shadow_bundle(
                cl_probe=probe,
                wsteth_pools=pools,
                osaka_whale_drill=drill,
                bridge=None,
                allow_python_fallback=True,
                surge_deposit_eth_wei=109 * WAD,
                ekubo_per_crossed_tick_gas=ek_tg,
                wsteth_per_crossed_tick_gas=ws_tg,
                min_dual_leg_reth_wei=floor_wei,
                perf_counter_ns=_make_deterministic_perf_clock(),
            )
            _assert_no_floats(r_rust)
            _assert_all_safety_flags(r_rust)
            assert verify_dual_deep_2tx_shadow_bundle_report(r_rust) is True
            assert verify_dual_deep_2tx_shadow_bundle_report(r_py) is True
            assert r_rust["plan"] == r_py["plan"]
            assert r_rust["shadow_bundle"] == r_py["shadow_bundle"]
            assert r_rust["parameters"] == r_py["parameters"]
            if floor_wei == 0:
                assert "min_dual_leg_reth_wei" not in r_rust["parameters"]
            else:
                assert r_rust["parameters"]["min_dual_leg_reth_wei"] == floor_wei
                assert r_rust["plan"]["ekubo_reth_wei"] >= floor_wei
                assert r_rust["plan"]["wsteth_reth_wei"] >= floor_wei
                md_f = render_dual_deep_2tx_shadow_bundle_markdown(r_rust)
                assert "Min Dual-Leg Floor" in md_f
                assert "0.100000 rETH" in md_f

    # 3. Wave 58 7 ETH / 0.0765 Gwei dust-leg regression in shadow bundle:
    #    floor=0 picks degenerate dual_2tx (264 B, wsteth < 0.1 rETH),
    #    floor=0.1 rETH cleanly picks ekubo_direct_only (100 B).
    probe_7 = _make_cl_probe(
        ekubo_liquidity=60_000 * WAD,
        ekubo_tick=-145_500,
        base_fee_wei=76_500_000,
    )
    pools_7 = _make_wsteth_pools_snapshot(multi_v4=False, v4_tick=720, v4_liq=120 * WAD)
    b7_no_floor = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe_7,
        wsteth_pools=pools_7,
        bridge=rust_bridge,
        surge_deposit_eth_wei=7 * WAD,
        ekubo_per_crossed_tick_gas=3_305,
        wsteth_per_crossed_tick_gas=3_305,
        min_dual_leg_reth_wei=0,
        verify_python_parity=True,
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(b7_no_floor) is True
    assert b7_no_floor["plan"]["selected_plan"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    assert b7_no_floor["shadow_bundle"]["total_calldata_bytes"] == DUAL_2TX_TOTAL_CALLDATA_BYTES
    assert b7_no_floor["plan"]["wsteth_reth_wei"] < RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI

    b7_floor = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe_7,
        wsteth_pools=pools_7,
        bridge=rust_bridge,
        surge_deposit_eth_wei=7 * WAD,
        ekubo_per_crossed_tick_gas=3_305,
        wsteth_per_crossed_tick_gas=3_305,
        min_dual_leg_reth_wei=RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
        verify_python_parity=True,
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(b7_floor) is True
    assert (
        b7_floor["parameters"]["min_dual_leg_reth_wei"] == RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI
    )
    assert b7_floor["plan"]["selected_plan"] == STRATEGY_EKUBO_DIRECT_ONLY
    assert b7_floor["shadow_bundle"]["tx_count"] == 1
    assert b7_floor["shadow_bundle"]["total_calldata_bytes"] == ATOMIC_EKUBO_PACKED_CALLDATA_BYTES

    # 4. Offline CLI --min-dual-leg-reth-wei flag & fail-closed validation.
    p_probe = tmp_path / "probe7.json"
    p_pools = tmp_path / "pools7.json"
    p_probe.write_bytes(canonical_json(probe_7))
    p_pools.write_bytes(canonical_json(pools_7))
    out_j = tmp_path / "shadow7_floor.json"
    out_m = tmp_path / "shadow7_floor.md"
    rc = shadow_cli.main(
        [
            "--cl-probe-json",
            str(p_probe),
            "--wsteth-pools-json",
            str(p_pools),
            "--surge-deposit-eth",
            "7",
            "--ekubo-per-crossed-tick-gas",
            "3305",
            "--wsteth-per-crossed-tick-gas",
            "3305",
            "--min-dual-leg-reth-wei",
            str(RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI),
            "--verify-python-parity",
            "--output-json",
            str(out_j),
            "--output-md",
            str(out_m),
        ],
        bridge=rust_bridge,
    )
    assert rc == 0
    capsys.readouterr()
    cli_doc = loads_strict_json(out_j.read_bytes())
    assert isinstance(cli_doc, Mapping)
    assert verify_dual_deep_2tx_shadow_bundle_report(cli_doc) is True
    assert cli_doc["parameters"]["min_dual_leg_reth_wei"] == RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI
    assert cli_doc["plan"]["selected_plan"] == STRATEGY_EKUBO_DIRECT_ONLY
    assert "Min Dual-Leg Floor" in out_m.read_text(encoding="utf-8")

    # Invalid CLI / Namespace values rejected fail-closed.
    for bad_cli in ("-1", str(MAX_MIN_DUAL_LEG_RETH_WEI + 1), "1.5"):
        with pytest.raises(SystemExit) as exc_info:
            shadow_cli.main(
                [
                    "--cl-probe-json",
                    str(p_probe),
                    "--wsteth-pools-json",
                    str(p_pools),
                    "--min-dual-leg-reth-wei",
                    bad_cli,
                    "--output-json",
                    str(tmp_path / f"bad_{bad_cli}.json"),
                ],
                bridge=rust_bridge,
            )
        assert exc_info.value.code == 2
        capsys.readouterr()

    parser = shadow_cli.build_arg_parser()
    for bad_ns_val in (-1, MAX_MIN_DUAL_LEG_RETH_WEI + 1, True, 1.5, "100"):
        ns = parser.parse_args(
            [
                "--cl-probe-json",
                str(p_probe),
                "--wsteth-pools-json",
                str(p_pools),
                "--output-json",
                str(tmp_path / f"bad_ns_{type(bad_ns_val).__name__}_{bad_ns_val}.json"),
            ]
        )
        ns.min_dual_leg_reth_wei = bad_ns_val
        with pytest.raises(ValueError, match="--min-dual-leg-reth-wei"):
            shadow_cli.execute_cli(ns, bridge=rust_bridge)


def test_min_dual_leg_floor_tamper_matrix(rust_bridge: FastpathBridge) -> None:
    """Fail-closed tamper matrix rejects 0-present, invalid types/bounds, and floor violations."""
    probe = _make_cl_probe()
    pools = _make_wsteth_pools_snapshot(multi_v4=True)
    drill = _make_osaka_whale_drill(ekubo_0d_gas=221_400, wsteth_0d_gas=331_800)

    clean_def = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=109 * WAD,
    )
    clean_floor = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=109 * WAD,
        ekubo_per_crossed_tick_gas=3_305,
        wsteth_per_crossed_tick_gas=3_305,
        min_dual_leg_reth_wei=RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
    )
    probe_7 = _make_cl_probe(
        ekubo_liquidity=60_000 * WAD,
        ekubo_tick=-145_500,
        base_fee_wei=76_500_000,
    )
    pools_7 = _make_wsteth_pools_snapshot(multi_v4=False, v4_tick=720, v4_liq=120 * WAD)
    clean_single_floor = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe_7,
        wsteth_pools=pools_7,
        bridge=rust_bridge,
        surge_deposit_eth_wei=7 * WAD,
        min_dual_leg_reth_wei=RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(clean_def) is True
    assert verify_dual_deep_2tx_shadow_bundle_report(clean_floor) is True
    assert verify_dual_deep_2tx_shadow_bundle_report(clean_single_floor) is True

    tamper_cases: list[tuple[str, dict[str, Any]]] = []

    # 1. Explicit 0 injected into default-0 or floor report.
    m1 = copy.deepcopy(clean_def)
    m1["parameters"]["min_dual_leg_reth_wei"] = 0
    tamper_cases.append(("default_explicit_zero_floor", _reseal_report(m1)))

    m2 = copy.deepcopy(clean_floor)
    m2["parameters"]["min_dual_leg_reth_wei"] = 0
    tamper_cases.append(("calibrated_forged_zero_floor", _reseal_report(m2)))

    # 3-7. Invalid types & bounds.
    for label, bad_val in (
        ("floor_negative", -1),
        ("floor_above_max", MAX_MIN_DUAL_LEG_RETH_WEI + 1),
        ("floor_bool", True),
        ("floor_float", 100.0),
        ("floor_string", str(RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI)),
    ):
        mut = copy.deepcopy(clean_floor)
        mut["parameters"]["min_dual_leg_reth_wei"] = bad_val
        tamper_cases.append((label, _reseal_report(mut)))

    # 8. Partial tick-gas key combined with min_dual_leg_reth_wei.
    m8 = copy.deepcopy(clean_floor)
    del m8["parameters"]["wsteth_per_crossed_tick_gas"]
    tamper_cases.append(("partial_tick_gas_with_floor", _reseal_report(m8)))

    # 9-10. Forged floor exceeding selected dual_2tx ekubo_reth_wei / wsteth_reth_wei.
    ek_reth = int(clean_floor["plan"]["ekubo_reth_wei"])
    ws_reth = int(clean_floor["plan"]["wsteth_reth_wei"])
    m9 = copy.deepcopy(clean_floor)
    m9["parameters"]["min_dual_leg_reth_wei"] = ek_reth + 1
    tamper_cases.append(("dual_ekubo_leg_below_floor", _reseal_report(m9)))

    m10 = copy.deepcopy(clean_floor)
    m10["parameters"]["min_dual_leg_reth_wei"] = ws_reth + 1
    tamper_cases.append(("dual_wsteth_leg_below_floor", _reseal_report(m10)))

    # 11. Single-tx winner where dual_2tx_feasible=True but dual_2tx_wsteth_reth_wei < floor.
    m11 = copy.deepcopy(clean_single_floor)
    m11["parameters"]["min_dual_leg_reth_wei"] = int(m11["plan"]["dual_2tx_wsteth_reth_wei"]) + 1
    tamper_cases.append(("single_winner_feasible_dual_leg_below_floor", _reseal_report(m11)))

    for name, mutated in tamper_cases:
        assert verify_dual_deep_2tx_shadow_bundle_report(mutated) is False, (
            f"min_dual_leg_reth_wei tamper case {name!r} unexpectedly passed verification"
        )


# ---------------------------------------------------------------------------
# Wave 61: Opt-In Non-Splitting 2-tx PBS Bundle Spec Wiring & Tamper Matrix
# ---------------------------------------------------------------------------


def _reseal_pbs_spec(spec: dict[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in spec.items() if k != "spec_sha256"}
    return {**body, "spec_sha256": sha256_hex(canonical_json(body))}


def test_include_pbs_bundle_spec_opt_in_backward_compat_and_single_tx_omission(
    rust_bridge: FastpathBridge,
) -> None:
    """Default False is bit-exact compatible; True attaches verified 2-tx spec & omits on 1-tx."""
    probe = _make_cl_probe()
    pools = _make_wsteth_pools_snapshot(multi_v4=True)
    drill = _make_osaka_whale_drill(ekubo_0d_gas=221_400, wsteth_0d_gas=331_800)

    # 1. Default omitted vs explicit include_pbs_bundle_spec=False: 100% bit-exact identical.
    b_omitted = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=72 * WAD,
        perf_counter_ns=_make_perf_clock(),
    )
    b_false = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=72 * WAD,
        include_pbs_bundle_spec=False,
        perf_counter_ns=_make_perf_clock(),
    )
    assert "pbs_bundle_spec" not in b_omitted["shadow_bundle"]
    assert "pbs_bundle_spec" not in b_false["shadow_bundle"]
    assert canonical_json(b_omitted) == canonical_json(b_false)
    assert b_omitted["report_sha256"] == b_false["report_sha256"]
    assert render_dual_deep_2tx_shadow_bundle_markdown(
        b_omitted
    ) == render_dual_deep_2tx_shadow_bundle_markdown(b_false)

    # 2. Opt-in True on dual_deep_sequential_2tx attaches verified non-splitting spec.
    b_spec = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=72 * WAD,
        include_pbs_bundle_spec=True,
        perf_counter_ns=_make_perf_clock(),
    )
    assert b_spec["plan"]["selected_plan"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    assert verify_dual_deep_2tx_shadow_bundle_report(b_spec) is True
    sb = b_spec["shadow_bundle"]
    assert "pbs_bundle_spec" in sb
    spec = sb["pbs_bundle_spec"]
    assert verify_unsigned_sequential_2tx_pbs_bundle_spec(spec) is True
    assert spec["schema"] == UNSIGNED_SEQUENTIAL_2TX_PBS_SPEC_SCHEMA
    assert spec["state_block_number"] == b_spec["block_binding"]["block_number"]
    assert spec["target_block_number"] == b_spec["block_binding"]["block_number"] + 1
    assert spec["timestamp"] == b_spec["block_binding"]["reference_timestamp"]
    assert spec["tx1_calldata_sha256"] == sb["transactions"][0]["calldata_sha256"]
    assert spec["tx2_calldata_sha256"] == sb["transactions"][1]["calldata_sha256"]
    assert spec["tx1_bribe_wei"] == sb["transactions"][0]["bribe_wei"]
    assert spec["tx2_bribe_wei"] == sb["transactions"][1]["bribe_wei"]
    assert spec["combined_bribe_wei"] == sb["total_bribe_wei"]
    assert spec["reverting_tx_hashes"] == []
    assert spec["dropping_tx_hashes"] == []
    assert spec["can_revert_flags"] == [False, False]
    assert spec["eth_call_bundle_preview"]["revertingTxHashes"] == []
    assert spec["eth_call_bundle_preview"]["droppingTxHashes"] == []
    assert spec["mev_sim_bundle_preview"]["privacy"]["builders"] == list(
        DEFAULT_SEQUENTIAL_2TX_PBS_BUILDERS
    )
    if sb["bribe_allocation_policy"] == BRIBE_POLICY_TX2_FULL:
        assert spec["bribe_concentrated_on_final_tx"] is True
        assert spec["final_tx_bribe_share_bps"] == 10_000
        assert spec["builder_refund_alignment_note"] == REFUND_ALIGNMENT_FINAL_TX
    else:
        assert sb["bribe_allocation_policy"] == BRIBE_POLICY_TX2_SOLVENT_SPLIT
        assert spec["bribe_concentrated_on_final_tx"] is False
        assert spec["builder_refund_alignment_note"] == REFUND_ALIGNMENT_SOLVENT_SPLIT

    md_spec = render_dual_deep_2tx_shadow_bundle_markdown(b_spec)
    assert "PBS Bundle Spec (Non-Splitting)" in md_spec
    assert UNSIGNED_SEQUENTIAL_2TX_PBS_SPEC_SCHEMA in md_spec

    # 3. Also test explicit tx2_backloaded_full (low bribe_share_bps=1000) vs solvent split (9999).
    b_full = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=72 * WAD,
        bribe_share_bps=1_000,
        include_pbs_bundle_spec=True,
    )
    assert b_full["shadow_bundle"]["bribe_allocation_policy"] == BRIBE_POLICY_TX2_FULL
    assert b_full["shadow_bundle"]["pbs_bundle_spec"]["bribe_concentrated_on_final_tx"] is True
    assert b_full["shadow_bundle"]["pbs_bundle_spec"]["final_tx_bribe_share_bps"] == 10_000
    assert (
        b_full["shadow_bundle"]["pbs_bundle_spec"]["builder_refund_alignment_note"]
        == REFUND_ALIGNMENT_FINAL_TX
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(b_full) is True

    b_split = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=72 * WAD,
        bribe_share_bps=9_999,
        include_pbs_bundle_spec=True,
    )
    assert b_split["shadow_bundle"]["bribe_allocation_policy"] == BRIBE_POLICY_TX2_SOLVENT_SPLIT
    assert b_split["shadow_bundle"]["pbs_bundle_spec"]["bribe_concentrated_on_final_tx"] is False
    assert (
        b_split["shadow_bundle"]["pbs_bundle_spec"]["builder_refund_alignment_note"]
        == REFUND_ALIGNMENT_SOLVENT_SPLIT
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(b_split) is True

    # 4. Single-tx winner & none_profitable cleanly omit pbs_bundle_spec even when opt-in True.
    b_ek_only = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        bridge=rust_bridge,
        surge_deposit_eth_wei=5 * WAD,
        base_fee_wei=20 * GWEI,
        include_pbs_bundle_spec=True,
    )
    assert b_ek_only["plan"]["selected_plan"] == STRATEGY_EKUBO_DIRECT_ONLY
    assert "pbs_bundle_spec" not in b_ek_only["shadow_bundle"]
    assert verify_dual_deep_2tx_shadow_bundle_report(b_ek_only) is True

    b_none = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        bridge=rust_bridge,
        surge_deposit_eth_wei=24 * WAD,
        base_fee_wei=50_000 * GWEI,
        include_pbs_bundle_spec=True,
    )
    assert b_none["plan"]["selected_plan"] == WINNER_NONE_PROFITABLE
    assert "pbs_bundle_spec" not in b_none["shadow_bundle"]
    assert verify_dual_deep_2tx_shadow_bundle_report(b_none) is True

    # 5. Non-bool include_pbs_bundle_spec raises TypeError.
    for bad_flag in (1, 0, "true", None):
        with pytest.raises(TypeError, match="include_pbs_bundle_spec"):
            build_dual_deep_2tx_shadow_bundle(
                cl_probe=probe,
                wsteth_pools=pools,
                bridge=rust_bridge,
                surge_deposit_eth_wei=72 * WAD,
                include_pbs_bundle_spec=bad_flag,  # type: ignore[arg-type]
            )


def test_include_pbs_bundle_spec_shadow_bundle_tamper_matrix(rust_bridge: FastpathBridge) -> None:
    """Fail-closed verifier rejects every tampered/mismatched pbs_bundle_spec even if resealed."""
    probe = _make_cl_probe()
    pools = _make_wsteth_pools_snapshot(multi_v4=True)
    drill = _make_osaka_whale_drill(ekubo_0d_gas=221_400, wsteth_0d_gas=331_800)

    clean = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=72 * WAD,
        bribe_share_bps=1_000,
        include_pbs_bundle_spec=True,
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(clean) is True

    clean_1tx = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        bridge=rust_bridge,
        surge_deposit_eth_wei=5 * WAD,
        base_fee_wei=20 * GWEI,
        include_pbs_bundle_spec=False,
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(clean_1tx) is True

    blk = clean["block_binding"]
    tx0 = clean["shadow_bundle"]["transactions"][0]
    tx1 = clean["shadow_bundle"]["transactions"][1]

    def _mutate_spec(fn: Any, *, reseal_spec: bool = True) -> dict[str, Any]:
        doc = copy.deepcopy(clean)
        spec = doc["shadow_bundle"]["pbs_bundle_spec"]
        fn(spec)
        if reseal_spec:
            doc["shadow_bundle"]["pbs_bundle_spec"] = _reseal_pbs_spec(spec)
        return _reseal_report(doc)

    tamper_cases: list[tuple[str, dict[str, Any]]] = [
        (
            "bad_spec_sha256_outer_resealed",
            _mutate_spec(lambda s: s.update({"spec_sha256": "0" * 64}), reseal_spec=False),
        ),
        (
            "tampered_reverting_tx_hashes",
            _mutate_spec(
                lambda s: s["eth_call_bundle_preview"].update(
                    {"revertingTxHashes": ["0x" + "aa" * 32]}
                )
            ),
        ),
        (
            "tampered_dropping_tx_hashes",
            _mutate_spec(
                lambda s: s["eth_call_bundle_preview"].update(
                    {"droppingTxHashes": ["0x" + "bb" * 32]}
                )
            ),
        ),
        (
            "tampered_can_revert_true",
            _mutate_spec(
                lambda s: s["mev_sim_bundle_preview"]["body"][1].update({"canRevert": True})
            ),
        ),
        (
            "tampered_send_bundle_method",
            _mutate_spec(
                lambda s: s["mev_sim_bundle_preview"].update({"method": "mev_sendBundle"})
            ),
        ),
    ]

    # Validly self-sealed specs that disagree with outer shadow_bundle fields.
    def _swap_valid_spec(**overrides: Any) -> dict[str, Any]:
        params: dict[str, Any] = {
            "state_block_number": blk["block_number"],
            "timestamp": blk["reference_timestamp"],
            "tx1_calldata_sha256": tx0["calldata_sha256"],
            "tx2_calldata_sha256": tx1["calldata_sha256"],
            "tx1_bribe_wei": tx0["bribe_wei"],
            "tx2_bribe_wei": tx1["bribe_wei"],
            **overrides,
        }
        doc = copy.deepcopy(clean)
        doc["shadow_bundle"]["pbs_bundle_spec"] = build_unsigned_sequential_2tx_pbs_bundle_spec(
            **params
        ).to_dict()
        return _reseal_report(doc)

    tamper_cases.extend(
        [
            ("mismatched_tx1_calldata_sha256", _swap_valid_spec(tx1_calldata_sha256="f" * 64)),
            ("mismatched_tx2_calldata_sha256", _swap_valid_spec(tx2_calldata_sha256="e" * 64)),
            (
                "mismatched_bribe_wei",
                _swap_valid_spec(tx1_bribe_wei=1, tx2_bribe_wei=max(0, tx1["bribe_wei"] - 1)),
            ),
            (
                "mismatched_state_block_number",
                _swap_valid_spec(state_block_number=blk["block_number"] + 1),
            ),
            (
                "mismatched_timestamp",
                _swap_valid_spec(timestamp=blk["reference_timestamp"] + 12),
            ),
        ]
    )

    # Injecting a valid pbs_bundle_spec onto a 1-tx shadow bundle must fail closed.
    inj_1tx = copy.deepcopy(clean_1tx)
    inj_1tx["shadow_bundle"]["pbs_bundle_spec"] = copy.deepcopy(
        clean["shadow_bundle"]["pbs_bundle_spec"]
    )
    tamper_cases.append(("pbs_spec_injected_on_1tx_plan", _reseal_report(inj_1tx)))

    for name, mutated in tamper_cases:
        assert verify_dual_deep_2tx_shadow_bundle_report(mutated) is False, (
            f"pbs_bundle_spec tamper case {name!r} unexpectedly passed verification"
        )


# ---------------------------------------------------------------------------
# Wave 62: Opt-In Final-Tx Bribe Concentration (`concentrate_bribe_on_final_tx`)
# ---------------------------------------------------------------------------


def test_concentrate_bribe_on_final_tx_compat_partial_full_zero_and_single_tx(
    rust_bridge: FastpathBridge,
) -> None:
    """Default False is bit-exact compatible; True concentrates onto tx2 safely up to headroom."""
    # Use a 28 ETH dual_deep_sequential_2tx fixture where tx1 (Ekubo) earns the majority of
    # gross profit and tx2 (wstETH) has strictly smaller pre-bribe net headroom (< 90% combined).
    probe_28 = _make_cl_probe(ekubo_liquidity=12_000 * WAD)
    pools_28 = _make_wsteth_pools_snapshot(multi_v4=True, v4_liq=45_000 * WAD)
    drill = _make_osaka_whale_drill(ekubo_0d_gas=221_400, wsteth_0d_gas=331_800)

    # 1. Default omitted vs explicit concentrate_bribe_on_final_tx=False: 100% bit-exact identical.
    b_omitted = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe_28,
        wsteth_pools=pools_28,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=28 * WAD,
        perf_counter_ns=_make_perf_clock(),
    )
    b_false = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe_28,
        wsteth_pools=pools_28,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=28 * WAD,
        concentrate_bribe_on_final_tx=False,
        perf_counter_ns=_make_perf_clock(),
    )
    assert b_omitted["plan"]["selected_plan"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    assert "bribe_concentration_policy" not in b_omitted["shadow_bundle"]
    assert "bribe_concentration_policy" not in b_false["shadow_bundle"]
    assert canonical_json(b_omitted) == canonical_json(b_false)
    assert b_omitted["report_sha256"] == b_false["report_sha256"]
    assert render_dual_deep_2tx_shadow_bundle_markdown(
        b_omitted
    ) == render_dual_deep_2tx_shadow_bundle_markdown(b_false)

    # 2. Partial concentration on 28 ETH (high bribe_share_bps=9000): tx2 capped at exact
    #    pre-bribe net headroom max(0, tx2_gross - tx2_gas_cost) so tx2 stays net-profitable!
    b_partial = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe_28,
        wsteth_pools=pools_28,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=28 * WAD,
        bribe_share_bps=9_000,
        include_pbs_bundle_spec=True,
        concentrate_bribe_on_final_tx=True,
        perf_counter_ns=_make_perf_clock(),
    )
    assert b_partial["plan"]["selected_plan"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    assert verify_dual_deep_2tx_shadow_bundle_report(b_partial) is True
    sb_p = b_partial["shadow_bundle"]
    tx1_p, tx2_p = sb_p["transactions"]
    bf_p = int(b_partial["block_binding"]["effective_base_fee_wei"])
    tx1_headroom_p = max(0, tx1_p["expected_gross_profit_wei"] - tx1_p["estimated_gas"] * bf_p)
    tx2_headroom_p = max(0, tx2_p["expected_gross_profit_wei"] - tx2_p["estimated_gas"] * bf_p)
    combined_p = sb_p["policy_max_bribe_wei"]
    assert combined_p > tx2_headroom_p > 0

    conc_p = sb_p["bribe_concentration_policy"]
    assert conc_p["mode"] == BRIBE_CONCENTRATION_MODE_FINAL_TX
    assert conc_p["combined_bribe_wei"] == combined_p
    assert conc_p["tx2_max_bribe_headroom_wei"] == tx2_headroom_p
    assert conc_p["tx2_bribe_wei"] == tx2_headroom_p
    assert conc_p["tx1_bribe_wei"] == combined_p - tx2_headroom_p
    assert conc_p["tx1_bribe_wei"] > 0
    assert conc_p["tx1_bribe_wei"] <= tx1_headroom_p
    assert conc_p["tx1_bribe_wei"] + conc_p["tx2_bribe_wei"] == combined_p
    assert conc_p["fully_concentrated_on_final_tx"] is False
    assert conc_p["final_tx_bribe_share_bps"] == (tx2_headroom_p * 10_000) // combined_p
    assert 0 < conc_p["final_tx_bribe_share_bps"] < 10_000
    assert sb_p["bribe_allocation_policy"] == BRIBE_POLICY_TX2_SOLVENT_SPLIT

    # Encoded packed calldatas carry exact shifted tx1/tx2 bribes.
    dec_tx1_p = decode_atomic_ekubo_packed_calldata(tx1_p["calldata_hex"])
    dec_tx2_p = decode_atomic_wsteth_two_hop_packed_calldata(tx2_p["calldata_hex"])
    assert dec_tx1_p["bribe_wei"] == conc_p["tx1_bribe_wei"] == tx1_p["bribe_wei"]
    assert dec_tx2_p["bribe_wei"] == conc_p["tx2_bribe_wei"] == tx2_p["bribe_wei"]
    assert tx2_p["expected_gross_profit_wei"] - tx2_p["bribe_wei"] >= tx2_p["estimated_gas"] * bf_p

    # PBS bundle spec agrees 100% with bribe_concentration_policy.
    pbs_p = sb_p["pbs_bundle_spec"]
    assert verify_unsigned_sequential_2tx_pbs_bundle_spec(pbs_p) is True
    assert pbs_p["tx1_bribe_wei"] == conc_p["tx1_bribe_wei"]
    assert pbs_p["tx2_bribe_wei"] == conc_p["tx2_bribe_wei"]
    assert pbs_p["combined_bribe_wei"] == conc_p["combined_bribe_wei"]
    assert pbs_p["final_tx_bribe_share_bps"] == conc_p["final_tx_bribe_share_bps"]
    assert pbs_p["bribe_concentrated_on_final_tx"] is False
    assert pbs_p["builder_refund_alignment_note"] == REFUND_ALIGNMENT_SOLVENT_SPLIT

    md_p = render_dual_deep_2tx_shadow_bundle_markdown(b_partial)
    assert "Final-Tx Bribe Concentration" in md_p
    assert BRIBE_CONCENTRATION_MODE_FINAL_TX in md_p

    # 3. Full 100% concentration (combined_bribe <= tx2_headroom -> tx1_bribe == 0, 10_000 bps!).
    b_full = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe_28,
        wsteth_pools=pools_28,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=28 * WAD,
        bribe_share_bps=1_000,
        include_pbs_bundle_spec=True,
        concentrate_bribe_on_final_tx=True,
        perf_counter_ns=_make_perf_clock(),
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(b_full) is True
    sb_f = b_full["shadow_bundle"]
    conc_f = sb_f["bribe_concentration_policy"]
    assert conc_f["tx1_bribe_wei"] == 0
    assert conc_f["tx2_bribe_wei"] == conc_f["combined_bribe_wei"] > 0
    assert conc_f["tx2_bribe_wei"] <= conc_f["tx2_max_bribe_headroom_wei"]
    assert conc_f["fully_concentrated_on_final_tx"] is True
    assert conc_f["final_tx_bribe_share_bps"] == 10_000
    assert sb_f["bribe_allocation_policy"] == BRIBE_POLICY_TX2_FULL
    assert sb_f["pbs_bundle_spec"]["bribe_concentrated_on_final_tx"] is True
    assert sb_f["pbs_bundle_spec"]["final_tx_bribe_share_bps"] == 10_000
    assert sb_f["pbs_bundle_spec"]["builder_refund_alignment_note"] == REFUND_ALIGNMENT_FINAL_TX
    assert (
        decode_atomic_ekubo_packed_calldata(sb_f["transactions"][0]["calldata_hex"])["bribe_wei"]
        == 0
    )
    assert (
        decode_atomic_wsteth_two_hop_packed_calldata(sb_f["transactions"][1]["calldata_hex"])[
            "bribe_wei"
        ]
        == conc_f["combined_bribe_wei"]
    )

    # 4. Zero-bribe (bribe_share_bps=0) edge case: fully_concentrated=False, share_bps=0.
    b_zero = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe_28,
        wsteth_pools=pools_28,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=28 * WAD,
        bribe_share_bps=0,
        include_pbs_bundle_spec=True,
        concentrate_bribe_on_final_tx=True,
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(b_zero) is True
    conc_z = b_zero["shadow_bundle"]["bribe_concentration_policy"]
    assert conc_z["combined_bribe_wei"] == 0
    assert conc_z["tx1_bribe_wei"] == 0
    assert conc_z["tx2_bribe_wei"] == 0
    assert conc_z["fully_concentrated_on_final_tx"] is False
    assert conc_z["final_tx_bribe_share_bps"] == 0
    assert b_zero["shadow_bundle"]["pbs_bundle_spec"]["bribe_concentrated_on_final_tx"] is False
    assert b_zero["shadow_bundle"]["pbs_bundle_spec"]["final_tx_bribe_share_bps"] == 0

    # 5. Gas-cost headroom protection boundary: concentrate=True leaves >= tx2_gas_cost after bribe
    #    whereas concentrate=False uses tx2_gross - 1 (spending into tx2's gas cost).
    tx2_bribe_default = b_omitted["shadow_bundle"]["transactions"][1]["bribe_wei"]
    tx2_bribe_conc = sb_p["transactions"][1]["bribe_wei"]
    assert tx2_bribe_conc < tx2_bribe_default
    assert tx2_bribe_default - tx2_bribe_conc == tx2_p["estimated_gas"] * bf_p - 1

    # 6. Single-tx & none_profitable plans cleanly omit bribe_concentration_policy even if True.
    b_ek = build_dual_deep_2tx_shadow_bundle(
        cl_probe=_make_cl_probe(),
        wsteth_pools=_make_wsteth_pools_snapshot(multi_v4=True),
        bridge=rust_bridge,
        surge_deposit_eth_wei=5 * WAD,
        base_fee_wei=20 * GWEI,
        concentrate_bribe_on_final_tx=True,
    )
    assert b_ek["plan"]["selected_plan"] == STRATEGY_EKUBO_DIRECT_ONLY
    assert "bribe_concentration_policy" not in b_ek["shadow_bundle"]
    assert verify_dual_deep_2tx_shadow_bundle_report(b_ek) is True

    b_none = build_dual_deep_2tx_shadow_bundle(
        cl_probe=_make_cl_probe(),
        wsteth_pools=_make_wsteth_pools_snapshot(multi_v4=True),
        bridge=rust_bridge,
        surge_deposit_eth_wei=24 * WAD,
        base_fee_wei=50_000 * GWEI,
        concentrate_bribe_on_final_tx=True,
    )
    assert b_none["plan"]["selected_plan"] == WINNER_NONE_PROFITABLE
    assert "bribe_concentration_policy" not in b_none["shadow_bundle"]
    assert verify_dual_deep_2tx_shadow_bundle_report(b_none) is True

    # 7. Non-bool concentrate_bribe_on_final_tx raises TypeError.
    for bad_flag in (1, 0, "true", None):
        with pytest.raises(TypeError, match="concentrate_bribe_on_final_tx"):
            build_dual_deep_2tx_shadow_bundle(
                cl_probe=probe_28,
                wsteth_pools=pools_28,
                bridge=rust_bridge,
                surge_deposit_eth_wei=28 * WAD,
                concentrate_bribe_on_final_tx=bad_flag,  # type: ignore[arg-type]
            )


def test_concentrate_bribe_on_final_tx_tamper_matrix(rust_bridge: FastpathBridge) -> None:
    """Fail-closed verifier rejects every tampered/mismatched bribe_concentration_policy."""
    probe_28 = _make_cl_probe(ekubo_liquidity=12_000 * WAD)
    pools_28 = _make_wsteth_pools_snapshot(multi_v4=True, v4_liq=45_000 * WAD)
    drill = _make_osaka_whale_drill(ekubo_0d_gas=221_400, wsteth_0d_gas=331_800)

    clean = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe_28,
        wsteth_pools=pools_28,
        osaka_whale_drill=drill,
        bridge=rust_bridge,
        surge_deposit_eth_wei=28 * WAD,
        bribe_share_bps=9_000,
        include_pbs_bundle_spec=True,
        concentrate_bribe_on_final_tx=True,
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(clean) is True
    assert clean["shadow_bundle"]["bribe_concentration_policy"]["tx1_bribe_wei"] > 0

    clean_1tx = build_dual_deep_2tx_shadow_bundle(
        cl_probe=_make_cl_probe(),
        wsteth_pools=_make_wsteth_pools_snapshot(multi_v4=True),
        bridge=rust_bridge,
        surge_deposit_eth_wei=5 * WAD,
        base_fee_wei=20 * GWEI,
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(clean_1tx) is True

    def _mutate_conc(fn: Any) -> dict[str, Any]:
        doc = copy.deepcopy(clean)
        fn(doc["shadow_bundle"]["bribe_concentration_policy"])
        return _reseal_report(doc)

    tamper_cases: list[tuple[str, dict[str, Any]]] = [
        ("extra_key", _mutate_conc(lambda c: c.update({"extra": 1}))),
        ("missing_key", _mutate_conc(lambda c: c.pop("mode"))),
        ("wrong_mode", _mutate_conc(lambda c: c.update({"mode": "equal_split"}))),
        ("float_value", _mutate_conc(lambda c: c.update({"final_tx_bribe_share_bps": 1000.0}))),
        ("bool_as_int", _mutate_conc(lambda c: c.update({"tx1_bribe_wei": True}))),
        (
            "headroom_plus_1",
            _mutate_conc(
                lambda c: c.update(
                    {"tx2_max_bribe_headroom_wei": c["tx2_max_bribe_headroom_wei"] + 1}
                )
            ),
        ),
        (
            "headroom_minus_1",
            _mutate_conc(
                lambda c: c.update(
                    {"tx2_max_bribe_headroom_wei": c["tx2_max_bribe_headroom_wei"] - 1}
                )
            ),
        ),
        (
            "sum_conservation_broken",
            _mutate_conc(lambda c: c.update({"tx1_bribe_wei": c["tx1_bribe_wei"] + 1})),
        ),
        (
            "combined_mismatch",
            _mutate_conc(lambda c: c.update({"combined_bribe_wei": c["combined_bribe_wei"] - 1})),
        ),
        (
            "fully_concentrated_flipped",
            _mutate_conc(lambda c: c.update({"fully_concentrated_on_final_tx": True})),
        ),
        (
            "final_share_bps_off_by_1",
            _mutate_conc(
                lambda c: c.update({"final_tx_bribe_share_bps": c["final_tx_bribe_share_bps"] + 1})
            ),
        ),
        (
            "bribe_shifted_within_policy_only",
            _mutate_conc(
                lambda c: c.update(
                    {
                        "tx1_bribe_wei": c["tx1_bribe_wei"] + 100,
                        "tx2_bribe_wei": c["tx2_bribe_wei"] - 100,
                    }
                )
            ),
        ),
    ]

    # Tamper bribe_allocation_policy string mismatch with concentrated tx1_bribe > 0.
    bad_policy_str = copy.deepcopy(clean)
    bad_policy_str["shadow_bundle"]["bribe_allocation_policy"] = BRIBE_POLICY_TX2_FULL
    tamper_cases.append(("mismatched_policy_string", _reseal_report(bad_policy_str)))

    # Inject valid bribe_concentration_policy onto a 1-tx shadow bundle (resealed).
    inj_1tx = copy.deepcopy(clean_1tx)
    inj_1tx["shadow_bundle"]["bribe_concentration_policy"] = copy.deepcopy(
        clean["shadow_bundle"]["bribe_concentration_policy"]
    )
    tamper_cases.append(("injected_on_1tx_bundle", _reseal_report(inj_1tx)))

    # Tamper tx1/tx2 actual bribes AND re-encode packed calldata to shift 1_000 wei off tx2 while
    # updating bribe_concentration_policy & pbs_bundle_spec — verifier MUST still reject because
    # tx2_bribe != min(combined, tx2_max_headroom)!
    shifted = copy.deepcopy(clean)
    sb_s = shifted["shadow_bundle"]
    tx0_s, tx1_s = sb_s["transactions"]
    delta = 1_000
    tx0_s["bribe_wei"] += delta
    tx1_s["bribe_wei"] -= delta
    tx0_s["min_net_eth_after_bribe_wei"] = max(
        1, tx0_s["eth_redeemed_wei"] - tx0_s["max_eth_in_wei"] - tx0_s["bribe_wei"]
    )
    tx1_s["min_net_eth_after_bribe_wei"] = max(
        1, tx1_s["eth_redeemed_wei"] - tx1_s["max_eth_in_wei"] - tx1_s["bribe_wei"]
    )
    raw0 = encode_atomic_ekubo_packed_calldata(
        pool_config=bytes.fromhex(tx0_s["ekubo_pool_config"][2:]),
        abs_swap_amount_wei=tx0_s["reth_amount_wei"],
        sqrt_ratio_limit=tx0_s["sqrt_ratio_limit"],
        bribe_wei=tx0_s["bribe_wei"],
        min_reth_out_wei=tx0_s["reth_amount_wei"],
        deadline=tx0_s["deadline"],
        min_net_eth_after_bribe_wei=tx0_s["min_net_eth_after_bribe_wei"],
        skip_ahead=tx0_s["skip_ahead"],
        minipools=(),
    )
    raw1 = encode_atomic_wsteth_two_hop_packed_calldata(
        ekubo_pool_config=bytes.fromhex(tx1_s["ekubo_pool_config"][2:]),
        intermediate_token=Web3.to_checksum_address(tx1_s["intermediate_token"]),
        univ4_fee=tx1_s["univ4_fee"],
        univ4_tick_spacing=tx1_s["univ4_tick_spacing"],
        ekubo_skip_ahead=tx1_s["ekubo_skip_ahead"],
        reth_out_wei=tx1_s["reth_amount_wei"],
        ekubo_sqrt_ratio_limit=tx1_s["ekubo_sqrt_ratio_limit"],
        bribe_wei=tx1_s["bribe_wei"],
        max_eth_owed_wei=tx1_s["max_eth_in_wei"],
        min_reth_out_wei=tx1_s["reth_amount_wei"],
        deadline=tx1_s["deadline"],
        univ4_sqrt_price_limit_x96=tx1_s["univ4_sqrt_price_limit_x96"],
        min_net_eth_after_bribe_wei=tx1_s["min_net_eth_after_bribe_wei"],
        univ4_hooks=Web3.to_checksum_address(tx1_s["univ4_hooks"]),
        minipools=(),
        reth_address=Web3.to_checksum_address(RETH_TOKEN),
    )
    dec0 = decode_atomic_ekubo_packed_calldata(raw0)
    dec1 = decode_atomic_wsteth_two_hop_packed_calldata(raw1)
    tx0_s["calldata_hex"] = raw0
    tx0_s["calldata_sha256"] = sha256_hex(bytes.fromhex(raw0[2:]))
    tx0_s["packed_words"] = [str(dec0["word0"]), str(dec0["word1"])]
    tx1_s["calldata_hex"] = raw1
    tx1_s["calldata_sha256"] = sha256_hex(bytes.fromhex(raw1[2:]))
    tx1_s["packed_words"] = [
        str(dec1["word0"]),
        str(dec1["word1"]),
        str(dec1["word2"]),
        str(dec1["word3"]),
    ]
    sb_s["bundle_calldata_sha256"] = sha256_hex(
        canonical_json([tx0_s["calldata_sha256"], tx1_s["calldata_sha256"]])
    )
    sb_s["bribe_concentration_policy"]["tx1_bribe_wei"] = tx0_s["bribe_wei"]
    sb_s["bribe_concentration_policy"]["tx2_bribe_wei"] = tx1_s["bribe_wei"]
    sb_s["bribe_concentration_policy"]["final_tx_bribe_share_bps"] = (
        tx1_s["bribe_wei"] * 10_000
    ) // sb_s["policy_max_bribe_wei"]
    sb_s["pbs_bundle_spec"] = build_unsigned_sequential_2tx_pbs_bundle_spec(
        state_block_number=shifted["block_binding"]["block_number"],
        timestamp=shifted["block_binding"]["reference_timestamp"],
        tx1_calldata_sha256=tx0_s["calldata_sha256"],
        tx2_calldata_sha256=tx1_s["calldata_sha256"],
        tx1_bribe_wei=tx0_s["bribe_wei"],
        tx2_bribe_wei=tx1_s["bribe_wei"],
    ).to_dict()
    tamper_cases.append(("reencoded_under_concentrated_tx2", _reseal_report(shifted)))

    for name, mutated in tamper_cases:
        assert verify_dual_deep_2tx_shadow_bundle_report(mutated) is False, (
            f"bribe_concentration_policy tamper case {name!r} unexpectedly passed verification"
        )


def test_shadow_cli_concentrate_bribe_on_final_tx_and_pbs_spec(
    rust_bridge: FastpathBridge,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI wires --concentrate-bribe-on-final-tx & --include-pbs-bundle-spec fail-closed."""
    p_cl = tmp_path / "cl_probe.json"
    p_ws = tmp_path / "wsteth_pools.json"
    p_cl.write_bytes(canonical_json(_make_cl_probe(ekubo_liquidity=12_000 * WAD)))
    p_ws.write_bytes(
        canonical_json(_make_wsteth_pools_snapshot(multi_v4=True, v4_liq=45_000 * WAD))
    )

    out_def = tmp_path / "default.json"
    out_conc = tmp_path / "concentrated.json"
    out_conc_md = tmp_path / "concentrated.md"

    rc_def = shadow_cli.main(
        [
            "--cl-probe-json",
            str(p_cl),
            "--wsteth-pools-json",
            str(p_ws),
            "--surge-deposit-eth",
            "28",
            "--bribe-share-bps",
            "9000",
            "--output-json",
            str(out_def),
        ],
        bridge=rust_bridge,
        perf_counter_ns=_make_perf_clock(),
    )
    assert rc_def == 0
    capsys.readouterr()
    doc_def = loads_strict_json(out_def.read_bytes())
    assert isinstance(doc_def, Mapping)
    assert "bribe_concentration_policy" not in doc_def["shadow_bundle"]
    assert "pbs_bundle_spec" not in doc_def["shadow_bundle"]

    rc_conc = shadow_cli.main(
        [
            "--cl-probe-json",
            str(p_cl),
            "--wsteth-pools-json",
            str(p_ws),
            "--surge-deposit-eth",
            "28",
            "--bribe-share-bps",
            "9000",
            "--concentrate-bribe-on-final-tx",
            "--include-pbs-bundle-spec",
            "--output-json",
            str(out_conc),
            "--output-md",
            str(out_conc_md),
        ],
        bridge=rust_bridge,
        perf_counter_ns=_make_perf_clock(),
    )
    assert rc_conc == 0
    capsys.readouterr()
    doc_conc = loads_strict_json(out_conc.read_bytes())
    assert isinstance(doc_conc, Mapping)
    assert verify_dual_deep_2tx_shadow_bundle_report(doc_conc) is True
    assert doc_conc["shadow_bundle"]["bribe_concentration_policy"]["mode"] == (
        BRIBE_CONCENTRATION_MODE_FINAL_TX
    )
    assert (
        doc_conc["shadow_bundle"]["pbs_bundle_spec"]["schema"]
        == UNSIGNED_SEQUENTIAL_2TX_PBS_SPEC_SCHEMA
    )
    assert "Final-Tx Bribe Concentration" in out_conc_md.read_text(encoding="utf-8")

    # Crafted non-bool Namespace bypass rejected before I/O.
    parser = shadow_cli.build_arg_parser()
    ns = parser.parse_args(
        [
            "--cl-probe-json",
            str(p_cl),
            "--wsteth-pools-json",
            str(p_ws),
            "--output-json",
            str(tmp_path / "never.json"),
        ]
    )
    ns.concentrate_bribe_on_final_tx = "yes"
    with pytest.raises(TypeError, match="--concentrate-bribe-on-final-tx"):
        shadow_cli.execute_cli(ns, bridge=rust_bridge)
    assert not (tmp_path / "never.json").exists()
