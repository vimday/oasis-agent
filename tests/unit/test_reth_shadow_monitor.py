"""Offline unit tests for rETH burn live shadow monitor and CLI (synthetic transports only)."""

import json
import math
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from typing import Any

import httpx
import pytest
from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode

from oasis_agent.fastpath.bridge import (
    FastpathBridge,
    FastpathCallError,
    FastpathUnavailableError,
)
from oasis_agent.fastpath.burn_bribe_model import (
    BRIBE_TRACES_SCHEMA,
    BribeModel,
    compute_trace_sha256,
    estimate_required_builder_payment_wei,
    fit_bribe_model,
    load_bribe_traces,
)
from oasis_agent.fastpath.burn_competition import (
    BASE_FEE_BAND_LABELS,
    BURN_PANEL_SCHEMA,
    ETHER_DEPOSITED_TOPIC0,
    RETH_TOKEN,
    SIZE_BUCKET_LABELS,
    TOKENS_BURNED_TOPIC0,
    WETH,
    BurnerClass,
    assign_base_fee_band,
    assign_size_bucket,
    compute_panel_sha256,
    load_burn_panel,
)
from oasis_agent.fastpath.burn_win_model import (
    BRIBE_SOURCE_EMPIRICAL,
    BRIBE_SOURCE_STATIC,
    BurnWinModel,
    fit_win_model,
)
from oasis_agent.fastpath.cl_depth_quote import (
    DEFAULT_PROBE_SIZE_RETH_WEI,
    DEFAULT_VENUE_TICK_SPACINGS,
    calculate_univ4_swap_fee,
    uniswap_tick_to_sqrt_price_x96,
)
from oasis_agent.fastpath.cl_multitick_router import (
    MultiVenueSplitPlan,
    TickLiquidityDelta,
    build_multivenue_split_ladder,
)
from oasis_agent.fastpath.cl_tick_bitmap import (
    UNIV3_TICK_BITMAP_SELECTOR,
    UNIV4_GET_TICK_BITMAP_SELECTOR,
    VenueBitmapDiscovery,
    build_bitmap_word_plan,
    build_exact_tick_liquidity_plan,
    compute_tick_word_and_bit,
)
from oasis_agent.fastpath.cl_tick_probe import (
    UNIV3_TICKS_SELECTOR,
    UNIV4_GET_TICK_LIQUIDITY_SELECTOR,
    build_adjacent_tick_probe_plan,
    compute_ekubo_tick_info_slot,
    encode_ekubo_tick_info_word,
    extract_anchor_ticks_from_pools,
)
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    EKUBO_ETH_RETH_FEE_U64,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_RETH_VENUE,
    EKUBO_POOLS,
    EKUBO_SLOAD_SELECTOR,
    Q256,
    encode_ekubo_pool_state_word,
    encode_ekubo_sload_calldata,
)
from oasis_agent.fastpath.inventory_regime import (
    WAD,
    ExecutionMode,
    GasProfile,
    InventoryRiskPolicy,
    calibrated_reth_gas_profile,
)
from oasis_agent.fastpath.reth_direct_multitick import (
    MULTITICK_LADDER_SCHEMA,
    MULTITICK_PLAN_SCHEMA,
    multitick_ladder_plan,
)
from oasis_agent.fastpath.reth_direct_quotes import direct_quotes_for_size
from oasis_agent.fastpath.reth_quote_ladder import STANDARD_SIZES_WEI, build_ladder
from oasis_agent.fastpath.reth_shadow_monitor import (
    DEFAULT_BITMAP_EKUBO_STEPS,
    DEFAULT_BITMAP_MAX_TICKS_PER_VENUE,
    DEFAULT_BITMAP_REFRESH_BLOCKS,
    DEFAULT_BITMAP_WORDS_PER_VENUE,
    DEFAULT_ETH_BALANCE_WEI,
    DEFAULT_MIN_DUST_SENTINEL_WEI,
    DEFAULT_REBALANCE_BASE_FEE_CEILING_WEI,
    DEFAULT_REBALANCE_GAS,
    DEFAULT_REBALANCE_TRIGGER_RETH_WEI,
    DEFAULT_RETH_BALANCE_WEI,
    DEFAULT_SHADOW_SPLIT_EXTRA_LEG_GAS,
    LEGACY_SHADOW_SPLIT_EXTRA_LEG_GAS,
    NOT_APPLIED_FILL_STATUS,
    PRICING_MODE_MARGINAL,
    PRICING_MODE_SIZE_AWARE,
    RUST_PARITY_SCOPE_FULL_EV,
    RUST_PARITY_SCOPE_REGIME_ONLY,
    RUST_SPLIT_MODES,
    SHADOW_ONLY_FILL_STATUS,
    SHADOW_REPORT_SCHEMA,
    TRACKED_BURNER_ADDRESS,
    BitmapTickCache,
    BlockObservation,
    ObservedBurn,
    RethShadowConfig,
    VirtualInventoryLedger,
    build_bitmap_venue_bracket,
    build_rust_cl_split_request,
    build_rust_tick_bitmap_scan_request,
    build_shadow_report,
    cross_check_rust_tick_bitmaps,
    diff_rust_split_ladder,
    diff_rust_tick_bitmap_scan,
    evaluate_live_block,
    parse_rust_split_mode,
    preflight_rust_split_bridge,
    rust_split_ladder_from_response,
    select_shadow_gas_profile,
    summarize_shadow_evaluations,
    supports_batched_split_ladder,
    supports_rust_bitmap_scan,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts import probe_reth_cl_tick_bitmaps, run_reth_burn_live_shadow
from scripts.reth_natural_receipts import natural_filter
from scripts.run_reth_burn_live_shadow import (
    LEDGER_NAME,
    MULTICALL3,
    REPORT_NAME,
    SEL_AGGREGATE3,
    SEL_GET_BLOCK_NUMBER,
    SEL_GET_EXCHANGE_RATE,
    SOURCE_ALIAS,
    STOP_FILE_NAME,
    TOTAL_SUBCALLS,
    UNIV3_POOLS,
    UNIV4_POOLS,
    UNIV4_STATE_VIEW,
    MalformedResponse,
    ShadowMonitorFault,
    build_arg_parser,
    build_block_subcalls,
    decode_aggregate3_raw,
    decode_tokens_burned_log,
    effective_cost_wad,
    encode_aggregate3,
    main,
    parse_decimal_units,
    parse_multicall_state,
    run_live_shadow,
    spot_rate_wad,
    strict_json_loads,
    validate_rpc_url,
)
from tests.unit import test_reconstruct_reth_burn_executable_quotes as quotes

TRACKED = TRACKED_BURNER_ADDRESS
ATOMIC = "0x" + "a1" * 20
OTHER = "0x" + "b2" * 20
HOST = "example" + ".invalid"
RPC_URL = "https://" + HOST + "/rpc"

Q96 = 1 << 96
Q192 = 1 << 192
POOL_100 = UNIV3_POOLS[0][1]
POOL_500 = UNIV3_POOLS[1][1]

EXCHANGE_RATE = 1_178_000_000_000_000_000  # 1.178 ETH / rETH
DEX_COST_40BPS = EXCHANGE_RATE * 9_960 // 10_000  # 40 bps below protocol (within 50 bps policy)
SMALL_BURN = 5 * 10**16  # 0.05 rETH
LARGE_BURN = 2 * 10**18  # 2.0 rETH
FEE_LOW = 50_000_000  # 0.05 Gwei
FEE_HIGH = 450_000_000  # 0.45 Gwei


def _tx(n: int) -> str:
    return "0x" + f"{n:064x}"


def _bhash(n: int) -> str:
    return "0x" + f"{0xBB0000 + n:064x}"


def _word(value: int) -> bytes:
    return value.to_bytes(32, "big")


def _int_word(value: int) -> bytes:
    return value.to_bytes(32, "big", signed=True)


def _addr_word(address: str) -> bytes:
    return bytes(12) + bytes.fromhex(address[2:])


def _sqrt_for_wad(rate_wad: int, *, invert: bool = False) -> int:
    """Return integer sqrtPriceX96 closest to ``rate_wad`` (ETH per rETH)."""
    if invert:
        return math.isqrt((Q192 * WAD) // rate_wad)
    return math.isqrt((rate_wad * Q192) // WAD)


def _ekubo_sqrt_raw_for_wad(rate_wad: int) -> int:
    """Return Ekubo uint96 compact float SqrtRatio (bits=1, shift=34) closest to ``rate_wad``."""
    fixed_x128 = math.isqrt((Q256 * WAD) // rate_wad)
    return (1 << 94) | (fixed_x128 >> 34)


def _uniswap_tick_for_sqrt_x96(sqrt_price_x96: int) -> int:
    """Return exact Uniswap active tick such that ``sqrt(t) <= sqrt_price_x96 < sqrt(t + 1)``."""
    lo, hi = -887_272, 887_272
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if uniswap_tick_to_sqrt_price_x96(mid) <= sqrt_price_x96:
            lo = mid
        else:
            hi = mid - 1
    return lo


# --------------------------------------------------------------------------- synthetic panel


def _make_panel_dict(
    spec: list[tuple[str, int, int, int]],
    *,
    extra_receipts: bool = False,
) -> dict[str, Any]:
    """Build a sealed panel; ``spec`` rows are ``(burner, reth_wei, base_fee_wei, count)``."""
    burns: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []
    sampled_per_burner: dict[str, int] = {}
    max_receipts_per_burner = 4 if extra_receipts else 1
    n = 0
    for burner, reth_wei, base_fee, count in spec:
        for _ in range(count):
            n += 1
            tx_hash = _tx(n)
            burns.append(
                {
                    "block_number": 26_680_000 + n,
                    "tx_hash": tx_hash,
                    "tx_index": 0,
                    "log_index": 1,
                    "burner": burner,
                    "reth_wei": str(reth_wei),
                    "eth_wei": str((reth_wei * EXCHANGE_RATE) // WAD),
                    "base_fee_wei": str(base_fee),
                }
            )
            seen = sampled_per_burner.get(burner, 0)
            if burner in (TRACKED, ATOMIC) and seen < max_receipts_per_burner:
                sampled_per_burner[burner] = seen + 1
                logs = [
                    {"address": RETH_TOKEN, "topic0": ETHER_DEPOSITED_TOPIC0},
                    {"address": RETH_TOKEN, "topic0": TOKENS_BURNED_TOPIC0},
                ]
                if burner == ATOMIC:
                    logs.insert(0, {"address": WETH, "topic0": "0x" + "dd" * 32})
                receipts.append(
                    {
                        "tx_hash": tx_hash,
                        "block_number": 26_680_000 + n,
                        "status": 1,
                        "from": burner,
                        "to": "0x" + "c0" * 20,
                        "gas_used": 191_000 if burner == TRACKED else 235_000,
                        "effective_gas_price_wei": str(base_fee),
                        "base_fee_wei": str(base_fee),
                        "priority_fee_wei": "0",
                        "logs": logs,
                    }
                )
    body: dict[str, Any] = {
        "schema": BURN_PANEL_SCHEMA,
        "chain_id": 1,
        "source": RPC_URL,
        "head_block": 26_690_000,
        "head_block_hash": "0x" + "ab" * 32,
        "from_block": 26_680_000,
        "to_block": 26_690_000,
        "retrieved_at": "2026-12-23T06:00:00Z",
        "requests_used": 1,
        "rpc_cost_usd": "0",
        "fault": None,
        "tracked_burner": TRACKED,
        "burns": burns,
        "receipts": receipts,
        "trace_probe": {
            "status": "skipped",
            "tx_hash": None,
            "coinbase_transfer_wei": None,
            "detail": "not requested",
        },
        "evidence": [],
        "execution_eligible": False,
        "release_permitted": False,
        "panel_sha256": "",
    }
    body["panel_sha256"] = compute_panel_sha256(body)
    return body


def _default_spec() -> list[tuple[str, int, int, int]]:
    # High-baseFee small burns: tracked inventory wins 18/20 (~90%, Wilson lower > 69%).
    # Low-baseFee small burns: atomic wins 18/20.
    # Large burns (>= 1 rETH): atomic wins 20/20 (matching empirical 0% tracked share on large).
    return [
        (TRACKED, SMALL_BURN, FEE_HIGH, 18),
        (ATOMIC, SMALL_BURN, FEE_HIGH, 2),
        (TRACKED, SMALL_BURN, FEE_LOW, 2),
        (ATOMIC, SMALL_BURN, FEE_LOW, 18),
        (ATOMIC, LARGE_BURN, FEE_HIGH, 20),
    ]


def _default_win_model() -> BurnWinModel:
    return fit_win_model(load_burn_panel(_make_panel_dict(_default_spec())))


def _write_panel(tmp_path: Path, *, extra_receipts: bool = False) -> Path:
    path = tmp_path / "panel.json"
    path.write_bytes(
        canonical_json(_make_panel_dict(_default_spec(), extra_receipts=extra_receipts))
    )
    return path


# --------------------------------------------------------------------------- VirtualInventoryLedger


def test_virtual_inventory_ledger_defaults_and_strict_types() -> None:
    ledger = VirtualInventoryLedger()
    assert ledger.reth_balance_wei == DEFAULT_RETH_BALANCE_WEI
    assert ledger.eth_balance_wei == DEFAULT_ETH_BALANCE_WEI
    assert ledger.min_dust_sentinel_wei == DEFAULT_MIN_DUST_SENTINEL_WEI
    assert ledger.rebalance_base_fee_ceiling_wei == DEFAULT_REBALANCE_BASE_FEE_CEILING_WEI
    assert ledger.rebalance_trigger_reth_wei == DEFAULT_REBALANCE_TRIGGER_RETH_WEI
    assert ledger.usable_reth_wei == 1_077_000_000_000_000_000

    with pytest.raises(TypeError):
        VirtualInventoryLedger(reth_balance_wei=True)
    with pytest.raises(TypeError):
        VirtualInventoryLedger(eth_balance_wei=1.5)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        VirtualInventoryLedger(reth_balance_wei=-1)


def test_virtual_burn_enforces_dust_sentinel_and_updates_accounting() -> None:
    start = VirtualInventoryLedger()
    reth_burned = 100_000_000_000_000_000  # 0.1 rETH
    eth_received = (reth_burned * EXCHANGE_RATE) // WAD
    replacement_cost = -((-reth_burned * DEX_COST_40BPS) // WAD)
    gas_cost = 193_686 * FEE_HIGH
    bribe = 200_000_000_000_000

    after = start.apply_virtual_burn(
        reth_burned,
        eth_received,
        gas_cost,
        bribe,
        replacement_cost_wei=replacement_cost,
    )
    # Original immutable ledger untouched.
    assert start.reth_balance_wei == DEFAULT_RETH_BALANCE_WEI
    assert start.total_burns == 0

    assert after.reth_balance_wei == DEFAULT_RETH_BALANCE_WEI - reth_burned
    assert after.eth_balance_wei == DEFAULT_ETH_BALANCE_WEI + eth_received - gas_cost - bribe
    assert after.total_burns == 1
    assert after.virtual_wins == 1
    assert after.unrebalanced_fill_count == 1
    assert after.cumulative_gas_spent_wei == gas_cost
    assert after.cumulative_bribes_spent_wei == bribe
    assert after.cumulative_realized_virtual_profit_wei == (
        eth_received - replacement_cost - gas_cost - bribe
    )

    # Exact dust sentinel boundary succeeds (leaving exactly 1 wei).
    exhaust = start.apply_virtual_burn(
        start.usable_reth_wei,
        (start.usable_reth_wei * EXCHANGE_RATE) // WAD,
        1_000,
        2_000,
    )
    assert exhaust.reth_balance_wei == 1
    assert exhaust.cumulative_realized_virtual_profit_wei == -3_000

    # 1 wei past dust sentinel fails closed.
    with pytest.raises(ValueError, match="min_dust_sentinel_wei"):
        start.apply_virtual_burn(start.usable_reth_wei + 1, 10**18, 0, 0)

    # ETH dust sentinel breach also fails closed.
    with pytest.raises(ValueError, match="ETH min_dust_sentinel_wei"):
        start.apply_virtual_burn(10**15, 0, start.eth_balance_wei, 0)


def test_maybe_virtual_rebalance_trigger_rounding_and_ceilings() -> None:
    # Above trigger -> no rebalance even at low baseFee.
    high_reth = VirtualInventoryLedger(reth_balance_wei=DEFAULT_REBALANCE_TRIGGER_RETH_WEI)
    assert high_reth.maybe_virtual_rebalance(FEE_LOW, DEX_COST_40BPS) is high_reth

    # Below trigger, baseFee above ceiling -> no rebalance.
    low_reth = VirtualInventoryLedger(
        reth_balance_wei=400_000_000_000_000_001,
        eth_balance_wei=1_300_000_000_000_000_000,
        unrebalanced_fill_count=5,
    )
    assert (
        low_reth.maybe_virtual_rebalance(DEFAULT_REBALANCE_BASE_FEE_CEILING_WEI + 1, DEX_COST_40BPS)
        is low_reth
    )

    # Below trigger AND baseFee <= ceiling -> rebalances with exact floor/ceil math.
    cost_wad = 1_170_000_000_000_000_003  # odd denominator to stress rounding
    rebal = low_reth.maybe_virtual_rebalance(
        FEE_LOW, cost_wad, rebalance_gas=DEFAULT_REBALANCE_GAS, timestamp_s=1_700_000_123
    )
    expected_gas = DEFAULT_REBALANCE_GAS * FEE_LOW
    available_eth = low_reth.eth_balance_wei - low_reth.min_dust_sentinel_wei - expected_gas
    expected_reth_out = (available_eth * WAD) // cost_wad
    expected_eth_spent = -((-expected_reth_out * cost_wad) // WAD)

    assert rebal.virtual_rebalances_count == 1
    assert rebal.unrebalanced_fill_count == 0
    assert rebal.last_rebal_timestamp_s == 1_700_000_123
    assert rebal.reth_balance_wei == low_reth.reth_balance_wei + expected_reth_out
    assert rebal.eth_balance_wei == low_reth.eth_balance_wei - expected_eth_spent - expected_gas
    assert rebal.eth_balance_wei >= rebal.min_dust_sentinel_wei
    # Conservative rounding invariants: ceiled ETH spend covers exact rETH out; +1 wei rETH wouldn't
    assert expected_eth_spent * WAD >= expected_reth_out * cost_wad
    assert (expected_reth_out + 1) * cost_wad > available_eth * WAD
    assert rebal.cumulative_rebalance_gas_spent_wei == expected_gas
    assert rebal.cumulative_realized_virtual_profit_wei == -expected_gas

    # Insufficient ETH to cover gas + sentinel -> no-op.
    tiny_eth = VirtualInventoryLedger(
        reth_balance_wei=100_000_000_000_000_001,
        eth_balance_wei=expected_gas + 1,
    )
    assert tiny_eth.maybe_virtual_rebalance(FEE_LOW, cost_wad) is tiny_eth

    with pytest.raises(ValueError):
        low_reth.maybe_virtual_rebalance(FEE_LOW, 0)


# --------------------------------------------------------------------------- evaluate_live_block


def test_evaluate_live_block_light_inventory_vs_atomic_and_rebalance_cycle() -> None:
    model = _default_win_model()
    policy = InventoryRiskPolicy(max_inventory_eth_wei=5 * 10**18)
    start_ledger = VirtualInventoryLedger(
        reth_balance_wei=550_000_000_000_000_001,  # 0.55 rETH + 1 wei -> burn drops below 0.50
        eth_balance_wei=DEFAULT_ETH_BALANCE_WEI,
    )

    # Block 1: high baseFee (0.45 Gwei), 2 burns:
    #   - 0.08 rETH small burn won by 0x3f64 -> engine chooses LIGHT_INVENTORY & applies fill
    #   - 2.00 rETH large burn won by ATOMIC -> engine chooses PURE_ATOMIC & skips ledger update
    burn_small = ObservedBurn(
        burner=TRACKED,
        reth_wei=80_000_000_000_000_000,
        eth_wei=(80_000_000_000_000_000 * EXCHANGE_RATE) // WAD,
        tx_hash=_tx(101),
        tx_index=1,
        log_index=2,
    )
    burn_large = ObservedBurn(
        burner=ATOMIC,
        reth_wei=LARGE_BURN,
        eth_wei=(LARGE_BURN * EXCHANGE_RATE) // WAD,
        tx_hash=_tx(102),
        tx_index=2,
        log_index=5,
    )
    obs1 = BlockObservation(
        block_number=26_700_001,
        block_hash=_bhash(1),
        timestamp=1_766_500_012,
        base_fee_wei=FEE_HIGH,
        exchange_rate_wad=EXCHANGE_RATE,
        reth_total_collateral_wei=3 * 10**18,
        best_dex_effective_cost_wad=DEX_COST_40BPS,
        best_dex_liquidity=10**22,
        observed_burns=(burn_large, burn_small),  # unsorted on purpose to test deterministic sort
        best_dex_venue="univ3_100",
        pricing_block_number=26_700_000,
    )
    ev1 = evaluate_live_block(obs1, start_ledger, policy, model)
    assert len(ev1.burn_comparisons) == 2
    # Sorted by (tx_index, log_index): small burn first, large burn second.
    comp_small, comp_large = ev1.burn_comparisons
    assert comp_small.actual_winner_kind == "tracked_burner"
    assert comp_small.engine_mode is ExecutionMode.LIGHT_INVENTORY
    assert comp_small.virtual_fill_applied is True
    assert comp_small.virtual_fill_status == SHADOW_ONLY_FILL_STATUS
    assert comp_small.virtual_fill_reth_wei == burn_small.reth_wei

    assert comp_large.actual_winner_kind == "other"
    assert comp_large.engine_mode is ExecutionMode.PURE_ATOMIC
    assert comp_large.virtual_fill_applied is False
    assert comp_large.virtual_fill_status == NOT_APPLIED_FILL_STATUS

    # Idle collateral evaluated read-only without mutating ledger.
    assert ev1.idle_collateral is not None
    assert ev1.idle_collateral.applied_to_virtual_ledger is False
    # High baseFee -> no rebalance yet even though rETH dropped to 0.47 rETH (< 0.50 trigger).
    assert ev1.rebalance.executed is False
    assert ev1.ledger_after.reth_balance_wei == start_ledger.reth_balance_wei - burn_small.reth_wei
    assert ev1.ledger_after.total_burns == 1
    assert ev1.ledger_after.virtual_rebalances_count == 0

    # Block 2: quiet low-baseFee block (0.05 Gwei, 0 burns) -> triggers virtual rebalance!
    obs2 = BlockObservation(
        block_number=26_700_002,
        block_hash=_bhash(2),
        timestamp=1_766_500_024,
        base_fee_wei=FEE_LOW,
        exchange_rate_wad=EXCHANGE_RATE,
        reth_total_collateral_wei=0,
        best_dex_effective_cost_wad=DEX_COST_40BPS,
        best_dex_liquidity=10**22,
        observed_burns=(),
        best_dex_venue="univ4_stateview",
        pricing_block_number=26_700_001,
    )
    ev2 = evaluate_live_block(obs2, ev1.ledger_after, policy, model)
    assert ev2.idle_collateral is None
    assert ev2.rebalance.executed is True
    assert ev2.rebalance.status == SHADOW_ONLY_FILL_STATUS
    assert ev2.rebalance.reth_acquired_wei > 0
    assert ev2.ledger_after.virtual_rebalances_count == 1
    assert ev2.ledger_after.eth_balance_wei >= 1
    assert ev2.ledger_after.reth_balance_wei > DEFAULT_REBALANCE_TRIGGER_RETH_WEI

    summary = summarize_shadow_evaluations(
        [ev1, ev2], start_ledger=start_ledger, end_ledger=ev2.ledger_after
    )
    assert summary["blocks_observed"] == 2
    assert summary["burns_observed"] == 2
    assert summary["tracked_burner_wins_observed"] == 1
    assert summary["other_burner_wins_observed"] == 1
    assert summary["engine_mode_breakdown"] == {
        "light_inventory": 1,
        "pure_atomic": 1,
        "hybrid_split": 0,
        "reject": 0,
    }
    agree = summary["agreement_with_tracked_on_small_burns"]
    assert agree["small_burns_observed"] == 1
    assert agree["tracked_small_burns_observed"] == 1
    assert agree["tracked_small_burns_engine_inventory"] == 1
    assert agree["tracked_small_burn_agreement_bps"] == 10_000
    assert agree["directional_small_burn_agreement_bps"] == 10_000
    assert summary["virtual_rebalances_count"] == 1
    assert int(summary["counterfactual_nav_delta_vs_hodl_wei"]) > 0


def test_evaluate_live_block_hybrid_split_and_no_liquid_pool_reject() -> None:
    model = _default_win_model()
    policy = InventoryRiskPolicy(max_inventory_eth_wei=5 * 10**18)
    # Resting inventory of 0.03 rETH + 1 wei; observed burn is 0.08 rETH (in 0.01-0.1 small bucket)
    ledger = VirtualInventoryLedger(
        reth_balance_wei=30_000_000_000_000_001,
        eth_balance_wei=DEFAULT_ETH_BALANCE_WEI,
    )
    burn = ObservedBurn(
        burner=TRACKED,
        reth_wei=80_000_000_000_000_000,
        eth_wei=(80_000_000_000_000_000 * EXCHANGE_RATE) // WAD,
        tx_hash=_tx(201),
    )
    obs = BlockObservation(
        block_number=26_700_010,
        block_hash=_bhash(10),
        timestamp=1_766_500_100,
        base_fee_wei=FEE_HIGH,
        exchange_rate_wad=EXCHANGE_RATE,
        reth_total_collateral_wei=10**17,
        best_dex_effective_cost_wad=DEX_COST_40BPS,
        best_dex_liquidity=10**22,
        observed_burns=(burn,),
    )
    ev = evaluate_live_block(obs, ledger, policy, model)
    comp = ev.burn_comparisons[0]
    assert comp.engine_mode is ExecutionMode.HYBRID_SPLIT
    assert comp.virtual_fill_applied is True
    assert comp.virtual_fill_reth_wei == 30_000_000_000_000_000
    assert ev.ledger_after.reth_balance_wei == 1  # dust sentinel preserved

    # No liquid DEX pool fails closed without mutating ledger.
    obs_illiquid = BlockObservation(
        block_number=26_700_011,
        block_hash=_bhash(11),
        timestamp=1_766_500_112,
        base_fee_wei=FEE_HIGH,
        exchange_rate_wad=EXCHANGE_RATE,
        reth_total_collateral_wei=10**17,
        best_dex_effective_cost_wad=None,
        best_dex_liquidity=0,
        observed_burns=(burn,),
    )
    ev_illiquid = evaluate_live_block(obs_illiquid, ledger, policy, model)
    assert ev_illiquid.burn_comparisons[0].engine_mode is ExecutionMode.REJECT
    assert ev_illiquid.burn_comparisons[0].reasons == ("no_liquid_dex_pool",)
    assert ev_illiquid.idle_collateral is not None
    assert ev_illiquid.idle_collateral.engine_mode is ExecutionMode.REJECT
    assert ev_illiquid.ledger_after == ledger


def test_select_shadow_gas_profile_calibration_and_fallback() -> None:
    sparse_panel = load_burn_panel(_make_panel_dict(_default_spec(), extra_receipts=False))
    gp_fallback, src_fallback = select_shadow_gas_profile(sparse_panel, minipool_count=1)
    assert src_fallback == "forensic_default"
    assert gp_fallback == calibrated_reth_gas_profile(1)

    rich_panel = load_burn_panel(_make_panel_dict(_default_spec(), extra_receipts=True))
    gp_panel, src_panel = select_shadow_gas_profile(rich_panel, minipool_count=1)
    assert src_panel == "panel_receipts"
    assert gp_panel.inventory_gas == 191_000
    assert gp_panel.atomic_gas == 235_000


def test_build_shadow_report_deterministic_hash_and_safety_flags() -> None:
    report = build_shadow_report(
        {
            "chain_id": 1,
            "execution_eligible": True,  # forced back to False
            "release_permitted": True,  # forced back to False
            "blocks": [],
        }
    )
    assert report["schema"] == SHADOW_REPORT_SCHEMA
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    assert report["report_sha256"] == sha256_hex(canonical_json(body))


# --------------------------------------------------------------------------- codec & math tests


def test_price_math_exact_floor_and_ceil_both_orientations() -> None:
    for invert, rate in ((False, DEX_COST_40BPS), (True, DEX_COST_40BPS)):
        sqrt_p = _sqrt_for_wad(rate, invert=invert)
        exact_spot = (
            Fraction(Q192 * WAD, sqrt_p * sqrt_p)
            if invert
            else Fraction(sqrt_p * sqrt_p * WAD, Q192)
        )
        assert spot_rate_wad(sqrt_p, invert=invert) == math.floor(exact_spot)
        for fee in (0, 100, 500, 3_000):
            exact_cost = exact_spot * Fraction(1_000_000, 1_000_000 - fee)
            assert effective_cost_wad(sqrt_p, fee, invert=invert) == math.ceil(exact_cost)


def test_strict_json_url_and_decimal_validation() -> None:
    assert strict_json_loads(b'{"a":1,"b":"0x1"}') == {"a": 1, "b": "0x1"}
    with pytest.raises(MalformedResponse):
        strict_json_loads(b'{"a":1,"a":2}')
    with pytest.raises(MalformedResponse):
        strict_json_loads(b'{"a":1.25}')
    with pytest.raises(MalformedResponse):
        strict_json_loads(b'{"a":NaN}')

    assert validate_rpc_url(RPC_URL) == RPC_URL
    with pytest.raises(ValueError):
        validate_rpc_url("http://" + HOST + "/rpc")
    with pytest.raises(ValueError):
        validate_rpc_url("https://" + "u" + ":" + "p" + "@" + HOST + "/rpc")
    with pytest.raises(ValueError):
        validate_rpc_url(RPC_URL + "?k=1")
    with pytest.raises(ValueError):
        validate_rpc_url(RPC_URL + "#frag")

    assert parse_decimal_units("3000", 6, "p") == 3_000_000_000
    assert parse_decimal_units("2999.123456", 6, "p") == 2_999_123_456
    with pytest.raises(ValueError):
        parse_decimal_units("-1", 6, "p")
    with pytest.raises(ValueError):
        parse_decimal_units("1.1234567", 6, "p")


def _build_multicall_returns(
    pricing_block: int,
    *,
    exchange_rate: int = EXCHANGE_RATE,
    total_collateral: int = 2 * 10**18,
    v3_sqrt_100: int | None = None,
    v3_sqrt_500: int | None = None,
    v3_tick_100: int | None = None,
    v3_tick_500: int | None = None,
    v3_liq_100: int = 10**22,
    v3_liq_500: int = 10**21,
    v4_ok: bool = True,
    v4_sqrt: int | None = None,
    v4_tick: int | None = None,
    v4_lp_fee: int = 100,
    v4_protocol_fee: int = 0,
    v4_liq: int = 10**22,
    v4_2_ok: bool | None = None,
    v4_2_sqrt: int | None = None,
    v4_2_tick: int | None = None,
    v4_2_lp_fee: int = 100,
    v4_2_protocol_fee: int = 0,
    v4_2_liq: int = 10**22,
    ekubo_ok: bool = True,
    ekubo_sqrt_raw: int | None = None,
    ekubo_tick: int = -163_000,
    ekubo_liq: int = 3_149_251_304_998_771_085_901,
    ekubo_raw_bytes: bytes | None = None,
    override_block: int | None = None,
    override_token0: str = RETH_TOKEN,
    override_fee_100: int = 100,
    fail_index: int | None = None,
) -> list[tuple[bool, bytes]]:
    sqrt_100 = (
        _sqrt_for_wad(EXCHANGE_RATE * 9_965 // 10_000) if v3_sqrt_100 is None else v3_sqrt_100
    )
    sqrt_500 = (
        _sqrt_for_wad(EXCHANGE_RATE * 9_980 // 10_000) if v3_sqrt_500 is None else v3_sqrt_500
    )
    sqrt_v4 = (
        _sqrt_for_wad(EXCHANGE_RATE * 9_960 // 10_000, invert=True) if v4_sqrt is None else v4_sqrt
    )
    second_v4_ok = v4_ok if v4_2_ok is None else v4_2_ok
    sqrt_v4_2 = (
        _sqrt_for_wad(EXCHANGE_RATE * 9_970 // 10_000, invert=True)
        if v4_2_sqrt is None
        else v4_2_sqrt
    )
    tick_100 = _uniswap_tick_for_sqrt_x96(sqrt_100) if v3_tick_100 is None else v3_tick_100
    tick_500 = _uniswap_tick_for_sqrt_x96(sqrt_500) if v3_tick_500 is None else v3_tick_500
    tick_v4 = _uniswap_tick_for_sqrt_x96(sqrt_v4) if v4_tick is None else v4_tick
    tick_v4_2 = _uniswap_tick_for_sqrt_x96(sqrt_v4_2) if v4_2_tick is None else v4_2_tick
    if ekubo_raw_bytes is not None:
        ekubo_data = ekubo_raw_bytes
    elif ekubo_ok:
        ekubo_raw = (
            _ekubo_sqrt_raw_for_wad(EXCHANGE_RATE * 9_972 // 10_000)
            if ekubo_sqrt_raw is None
            else ekubo_sqrt_raw
        )
        ekubo_data = encode_ekubo_pool_state_word(ekubo_raw, ekubo_tick, ekubo_liq)
    else:
        ekubo_data = b""

    items: list[tuple[bool, bytes]] = [
        (True, _word(pricing_block if override_block is None else override_block)),
        (True, _word(exchange_rate)),
        (True, _word(total_collateral)),
        # UniV3 100 bps pool
        (True, _addr_word(override_token0)),
        (True, _addr_word(WETH)),
        (True, _word(override_fee_100)),
        (True, _word(sqrt_100) + _int_word(tick_100) + _word(0) * 5),
        (True, _word(v3_liq_100)),
        # UniV3 500 bps pool
        (True, _addr_word(RETH_TOKEN)),
        (True, _addr_word(WETH)),
        (True, _word(500)),
        (True, _word(sqrt_500) + _int_word(tick_500) + _word(0) * 5),
        (True, _word(v3_liq_500)),
        # UniV4 StateView pool 1 (direct ETH/rETH 0xc1acf514...)
        (
            v4_ok,
            (_word(sqrt_v4) + _int_word(tick_v4) + _word(v4_protocol_fee) + _word(v4_lp_fee))
            if v4_ok
            else b"",
        ),
        (v4_ok, _word(v4_liq) if v4_ok else b""),
        # UniV4 StateView pool 2 (direct ETH/rETH 0xe8cd99d0...)
        (
            second_v4_ok,
            (
                _word(sqrt_v4_2)
                + _int_word(tick_v4_2)
                + _word(v4_2_protocol_fee)
                + _word(v4_2_lp_fee)
            )
            if second_v4_ok
            else b"",
        ),
        (second_v4_ok, _word(v4_2_liq) if second_v4_ok else b""),
        # Ekubo Core sload(poolId) (direct ETH/rETH 0x964a1828...)
        (ekubo_ok, ekubo_data),
    ]
    if fail_index is not None:
        items[fail_index] = (False, b"")
    return items


def _encode_aggregate3_return(items: list[tuple[bool, bytes]]) -> str:
    return "0x" + abi_encode(["(bool,bytes)[]"], [items]).hex()


def test_multicall_subcalls_allow_failure_and_v4_graceful_handling() -> None:
    expected_v4_ids = {
        "0xc1acf514a3d683d0ea55067995c26db8a8f1b87cb110bb24c1e30d3cd8387741",
        "0xe8cd99d03f69ff1b14b27c1974d2665693d2d8cf3f4b0e3f9133241e02c00d23",
    }
    assert {pool_id for _, pool_id in UNIV4_POOLS} == expected_v4_ids
    assert all(not pool_id.startswith("0xf24af07c") for _, pool_id in UNIV4_POOLS)

    calls = build_block_subcalls()
    assert len(calls) == TOTAL_SUBCALLS == 18
    encoded = encode_aggregate3(calls)
    assert encoded.startswith("0x" + SEL_AGGREGATE3.hex())
    (decoded_calls,) = abi_decode(["(address,bool,bytes)[]"], bytes.fromhex(encoded[2:])[4:])
    # 13 mandatory + 4 UniV4 StateView (allowFailure=True) + 1 Ekubo sload (allowFailure=True).
    assert len(decoded_calls) == 18
    assert all(item[1] is False for item in decoded_calls[:13])
    assert all(
        item[0].lower() == UNIV4_STATE_VIEW and item[1] is True for item in decoded_calls[13:17]
    )
    encoded_pool_ids = {"0x" + item[2][4:].hex() for item in decoded_calls[13:17]}
    assert encoded_pool_ids == expected_v4_ids
    ekubo_call = decoded_calls[17]
    assert ekubo_call[0].lower() == EKUBO_CORE
    assert ekubo_call[1] is True
    assert bytes(ekubo_call[2]) == encode_ekubo_sload_calldata(EKUBO_ETH_RETH_POOL_ID)
    assert bytes(ekubo_call[2])[:4] == EKUBO_SLOAD_SELECTOR

    # 1. Direct ETH/rETH V4 pool 1 beats V3, V4 pool 2, and pricier Ekubo when cheapest.
    ret_v4_best = _build_multicall_returns(100, v4_ok=True, v4_2_ok=True)
    parsed = parse_multicall_state(
        100, decode_aggregate3_raw(_encode_aggregate3_return(ret_v4_best), len(calls))
    )
    assert parsed["best_dex_venue"] == "univ4_eth_reth_c1acf514"
    assert [p["pool_id"] for p in parsed["pools"][2:4]] == [pid for _, pid in UNIV4_POOLS]
    assert parsed["pools"][4]["venue"] == EKUBO_ETH_RETH_VENUE
    assert parsed["pools"][4]["status"] == "ok"

    # 2. Direct ETH/rETH V4 pool 2 wins when cheaper than pool 1, V3, & Ekubo.
    ret_v4_2_best = _build_multicall_returns(
        100,
        v4_sqrt=_sqrt_for_wad(EXCHANGE_RATE * 9_975 // 10_000, invert=True),
        v4_2_sqrt=_sqrt_for_wad(EXCHANGE_RATE * 9_955 // 10_000, invert=True),
    )
    parsed_v4_2 = parse_multicall_state(
        100, decode_aggregate3_raw(_encode_aggregate3_return(ret_v4_2_best), len(calls))
    )
    assert parsed_v4_2["best_dex_venue"] == "univ4_eth_reth_e8cd99d0"

    # 3. Pool 1 fails (allowFailure=True) while pool 2 succeeds -> pool 2 selected without fault!
    ret_v4_partial_fail = _build_multicall_returns(
        100,
        v4_ok=False,
        v4_2_ok=True,
        v4_2_sqrt=_sqrt_for_wad(EXCHANGE_RATE * 9_960 // 10_000, invert=True),
    )
    parsed_partial = parse_multicall_state(
        100, decode_aggregate3_raw(_encode_aggregate3_return(ret_v4_partial_fail), len(calls))
    )
    assert parsed_partial["pools"][2]["status"] == "subcall_failed"
    assert parsed_partial["pools"][2]["usable"] is False
    assert parsed_partial["pools"][3]["status"] == "ok"
    assert parsed_partial["best_dex_venue"] == "univ4_eth_reth_e8cd99d0"

    # 4. Both V4 pools & Ekubo fail (allowFailure=True) -> block succeeds, UniV3 selected!
    ret_v4_fail = _build_multicall_returns(100, v4_ok=False, v4_2_ok=False, ekubo_ok=False)
    parsed_fallback = parse_multicall_state(
        100, decode_aggregate3_raw(_encode_aggregate3_return(ret_v4_fail), len(calls))
    )
    assert parsed_fallback["best_dex_venue"] == "univ3_100"
    assert parsed_fallback["pools"][2]["status"] == "subcall_failed"
    assert parsed_fallback["pools"][3]["status"] == "subcall_failed"
    assert parsed_fallback["pools"][4]["status"] == "subcall_failed"

    # 5. V4 orientation mismatch (price inverted -> ~0.85 instead of ~1.18) -> rejected safely!
    ret_v4_wrong_orient = _build_multicall_returns(
        100,
        v4_sqrt=_sqrt_for_wad(EXCHANGE_RATE, invert=False),
        v4_2_sqrt=_sqrt_for_wad(EXCHANGE_RATE, invert=False),
        ekubo_ok=False,
    )
    parsed_sanity = parse_multicall_state(
        100, decode_aggregate3_raw(_encode_aggregate3_return(ret_v4_wrong_orient), len(calls))
    )
    assert parsed_sanity["pools"][2]["status"] == "orientation_or_price_sanity_mismatch"
    assert parsed_sanity["pools"][3]["status"] == "orientation_or_price_sanity_mismatch"
    assert parsed_sanity["pools"][2]["usable"] is False
    assert parsed_sanity["pools"][3]["usable"] is False
    assert parsed_sanity["best_dex_venue"] == "univ3_100"

    # 6. Mandatory subcall failure faults one-shot.
    ret_mandatory_fail = _build_multicall_returns(100, fail_index=1)
    with pytest.raises(ShadowMonitorFault) as exc_info:
        parse_multicall_state(100, ret_mandatory_fail)
    assert exc_info.value.error_type == "SubcallFailed"

    # 7. Block number mismatch faults one-shot.
    with pytest.raises(ShadowMonitorFault) as exc_info2:
        parse_multicall_state(100, _build_multicall_returns(100, override_block=99))
    assert exc_info2.value.error_type == "BlockNumberMismatch"

    # 8. Token mismatch faults one-shot.
    with pytest.raises(ShadowMonitorFault) as exc_info3:
        parse_multicall_state(100, _build_multicall_returns(100, override_token0=WETH))
    assert exc_info3.value.error_type == "PoolTokenMismatch"

    # 9. Fee mismatch faults one-shot.
    with pytest.raises(ShadowMonitorFault) as exc_info4:
        parse_multicall_state(100, _build_multicall_returns(100, override_fee_100=3000))
    assert exc_info4.value.error_type == "PoolFeeMismatch"


def test_ekubo_live_venue_selection_beats_v3_v4_and_allow_failure_fallbacks() -> None:
    calls = build_block_subcalls()

    # 1. Ekubo beats BOTH UniV3 (100/500) and UniV4 (c1acf514/e8cd99d0) when cheapest!
    ekubo_cheap_raw = _ekubo_sqrt_raw_for_wad(EXCHANGE_RATE * 9_945 // 10_000)
    ret_ekubo_wins = _build_multicall_returns(
        200,
        ekubo_ok=True,
        ekubo_sqrt_raw=ekubo_cheap_raw,
        ekubo_tick=-160_000,
        ekubo_liq=3_149_251_304_998_771_085_901,
    )
    parsed_win = parse_multicall_state(
        200, decode_aggregate3_raw(_encode_aggregate3_return(ret_ekubo_wins), len(calls))
    )
    ekubo_pool = parsed_win["pools"][4]
    assert parsed_win["best_dex_venue"] == EKUBO_ETH_RETH_VENUE
    assert parsed_win["best_dex_effective_cost_wad"] == ekubo_pool["effective_cost_wad"]
    assert parsed_win["best_dex_liquidity"] == 3_149_251_304_998_771_085_901
    assert ekubo_pool["status"] == "ok"
    assert ekubo_pool["usable"] is True
    assert ekubo_pool["tick"] == -160_000
    assert ekubo_pool["fee_u64"] == EKUBO_ETH_RETH_FEE_U64

    # 2. Real mainnet tx 0x582d7584... Ekubo PoolState word decoded inside aggregate3!
    anchor_sqrt_raw = 0x7B6B_618E_9CDF_50D1_826D_63AC
    anchor_exchange_rate = 1_165_000_000_000_000_000
    ret_anchor = _build_multicall_returns(
        201,
        exchange_rate=anchor_exchange_rate,
        v3_sqrt_100=_sqrt_for_wad(1_163_000_000_000_000_000),
        v3_sqrt_500=_sqrt_for_wad(1_163_500_000_000_000_000),
        v4_sqrt=_sqrt_for_wad(1_162_500_000_000_000_000, invert=True),
        v4_2_sqrt=_sqrt_for_wad(1_162_800_000_000_000_000, invert=True),
        ekubo_sqrt_raw=anchor_sqrt_raw,
        ekubo_tick=-148_523,
        ekubo_liq=3_149_251_304_998_771_085_901,
    )
    parsed_anchor = parse_multicall_state(
        201, decode_aggregate3_raw(_encode_aggregate3_return(ret_anchor), len(calls))
    )
    assert parsed_anchor["best_dex_venue"] == EKUBO_ETH_RETH_VENUE
    assert parsed_anchor["best_dex_effective_cost_wad"] == 1_160_699_472_088_972_784
    assert parsed_anchor["pools"][4]["tick"] == -148_523

    # 3. Ekubo allowFailure=True graceful fallback cases (never fault the block):
    #    (a) subcall failed
    p_fail = parse_multicall_state(202, _build_multicall_returns(202, ekubo_ok=False))
    assert p_fail["pools"][4]["status"] == "subcall_failed"
    assert p_fail["pools"][4]["usable"] is False
    assert p_fail["best_dex_venue"] == "univ4_eth_reth_c1acf514"

    #    (b) empty return bytes
    p_empty = parse_multicall_state(
        203, _build_multicall_returns(203, ekubo_ok=True, ekubo_raw_bytes=b"")
    )
    assert p_empty["pools"][4]["status"] == "unexpected_return_size"
    assert p_empty["pools"][4]["usable"] is False
    assert p_empty["best_dex_venue"] == "univ4_eth_reth_c1acf514"

    #    (c) all-zero 32-byte word (uninitialized slot)
    p_zero = parse_multicall_state(
        204, _build_multicall_returns(204, ekubo_ok=True, ekubo_raw_bytes=bytes(32))
    )
    assert p_zero["pools"][4]["status"] == "uninitialized"
    assert p_zero["pools"][4]["usable"] is False
    assert p_zero["best_dex_venue"] == "univ4_eth_reth_c1acf514"

    #    (d) zero liquidity
    p_noliq = parse_multicall_state(
        205,
        _build_multicall_returns(205, ekubo_sqrt_raw=ekubo_cheap_raw, ekubo_liq=0),
    )
    assert p_noliq["pools"][4]["status"] == "zero_liquidity"
    assert p_noliq["pools"][4]["usable"] is False
    assert p_noliq["best_dex_venue"] == "univ4_eth_reth_c1acf514"

    #    (e) out-of-band / inverted price sanity mismatch (~0.85 instead of ~1.18)
    p_bad_price = parse_multicall_state(
        206,
        _build_multicall_returns(
            206, ekubo_sqrt_raw=_ekubo_sqrt_raw_for_wad(850_000_000_000_000_000)
        ),
    )
    assert p_bad_price["pools"][4]["status"] == "orientation_or_price_sanity_mismatch"
    assert p_bad_price["pools"][4]["usable"] is False
    assert p_bad_price["best_dex_venue"] == "univ4_eth_reth_c1acf514"


def test_decode_tokens_burned_log_validation_and_reorg_detection() -> None:
    burn_eth = (SMALL_BURN * EXCHANGE_RATE) // WAD
    valid_log = {
        "address": RETH_TOKEN,
        "blockNumber": hex(26_700_001),
        "blockHash": _bhash(1),
        "transactionHash": _tx(5),
        "transactionIndex": hex(3),
        "logIndex": hex(7),
        "removed": False,
        "topics": [TOKENS_BURNED_TOPIC0, "0x" + "00" * 12 + TRACKED[2:]],
        "data": "0x" + f"{SMALL_BURN:064x}{burn_eth:064x}{1_766_500_012:064x}",
    }
    decoded = decode_tokens_burned_log(
        valid_log, expected_block_number=26_700_001, expected_block_hash=_bhash(1)
    )
    assert decoded.burner == TRACKED
    assert decoded.reth_wei == SMALL_BURN
    assert decoded.eth_wei == burn_eth
    assert decoded.tx_index == 3
    assert decoded.log_index == 7

    with pytest.raises(MalformedResponse):
        decode_tokens_burned_log(
            valid_log | {"removed": True},
            expected_block_number=26_700_001,
            expected_block_hash=_bhash(1),
        )
    with pytest.raises(ShadowMonitorFault) as exc_info:
        decode_tokens_burned_log(
            valid_log | {"blockHash": _bhash(999)},
            expected_block_number=26_700_001,
            expected_block_hash=_bhash(1),
        )
    assert exc_info.value.error_type == "ReorgDetected"


# --------------------------------------------------------------------------- synthetic live node


def _raw_burn_log(
    block_number: int,
    block_hash: str,
    burner: str,
    reth_wei: int,
    tx_n: int,
    *,
    tx_index: int = 0,
    log_index: int = 1,
) -> dict[str, Any]:
    eth_wei = (reth_wei * EXCHANGE_RATE) // WAD
    return {
        "address": RETH_TOKEN,
        "blockNumber": hex(block_number),
        "blockHash": block_hash,
        "transactionHash": _tx(tx_n),
        "transactionIndex": hex(tx_index),
        "logIndex": hex(log_index),
        "removed": False,
        "topics": [TOKENS_BURNED_TOPIC0, "0x" + "00" * 12 + burner[2:]],
        "data": "0x" + f"{reth_wei:064x}{eth_wei:064x}{1_766_500_000:064x}",
    }


class FakeLiveNode:
    """Synthetic JSON-RPC transport verifying pre-I/O RpcBudget reservation on every call."""

    def __init__(
        self,
        out_dir: Path,
        *,
        heads: list[dict[str, Any]],
        logs_by_block: dict[int, list[dict[str, Any]]] | None = None,
        receipts_by_tx: dict[str, dict[str, Any]] | None = None,
        multicall_over: dict[int, dict[str, Any]] | None = None,
        tick_liquidity_by_venue: dict[str, dict[int, tuple[int, int]]] | None = None,
        tick_liquidity_by_block: dict[int, dict[str, dict[int, tuple[int, int]]]] | None = None,
        chain_id_hex: str = "0x1",
        max_requests: int = 60,
        min_interval_ms: int = 0,
        fail_on_call: dict[int, tuple[int, bytes] | Exception] | None = None,
        on_call: Any = None,
    ) -> None:
        self.out_dir = out_dir
        self.heads = list(heads)
        self.head_idx = 0
        self.logs_by_block = logs_by_block or {}
        self.receipts_by_tx = receipts_by_tx or {}
        self.natural_logs: dict[int, list[dict[str, Any]]] = {}
        self.multicall_over = multicall_over or {}
        self.tick_liquidity_by_venue = tick_liquidity_by_venue
        self.tick_liquidity_by_block = tick_liquidity_by_block
        self.chain_id_hex = chain_id_hex
        self.policy = (BudgetPolicy(SOURCE_ALIAS, max_requests, min_interval_ms),)
        self.fail_on_call = fail_on_call or {}
        self.on_call = on_call
        self.calls: list[tuple[str, list[Any]]] = []
        self.multicall_subcall_counts: list[int] = []

    def _serve_tick_probe_subcall(
        self,
        pricing_block: int,
        target: str,
        calldata: bytes,
    ) -> tuple[bool, bytes]:
        table = (
            self.tick_liquidity_by_block.get(pricing_block)
            if self.tick_liquidity_by_block is not None
            else self.tick_liquidity_by_venue
        )
        if table is None:
            return (False, b"")

        addr = target.lower()
        selector = calldata[:4]
        if selector == UNIV3_TICK_BITMAP_SELECTOR and len(calldata) == 36:
            word_pos = int.from_bytes(calldata[4:36], "big", signed=True)
            venue = next((v for v, a, _ in UNIV3_POOLS if a == addr), None)
            if venue is None or venue not in table:
                return (False, b"")
            spacing = DEFAULT_VENUE_TICK_SPACINGS[venue]
            word = 0
            for tick, (gross, _net) in table[venue].items():
                if gross > 0 and tick % spacing == 0:
                    compressed = tick // spacing
                    if (compressed >> 8) == word_pos:
                        word |= 1 << (compressed & 0xFF)
            return (True, _word(word))

        if (
            addr == UNIV4_STATE_VIEW
            and selector == UNIV4_GET_TICK_BITMAP_SELECTOR
            and len(calldata) == 68
        ):
            pool_id = "0x" + calldata[4:36].hex()
            word_pos = int.from_bytes(calldata[36:68], "big", signed=True)
            venue = next((v for v, pid in UNIV4_POOLS if pid == pool_id), None)
            if venue is None or venue not in table:
                return (False, b"")
            spacing = DEFAULT_VENUE_TICK_SPACINGS[venue]
            word = 0
            for tick, (gross, _net) in table[venue].items():
                if gross > 0 and tick % spacing == 0:
                    compressed = tick // spacing
                    if (compressed >> 8) == word_pos:
                        word |= 1 << (compressed & 0xFF)
            return (True, _word(word))

        if selector == UNIV3_TICKS_SELECTOR and len(calldata) == 36:
            tick = int.from_bytes(calldata[4:36], "big", signed=True)
            venue = next((v for v, a, _ in UNIV3_POOLS if a == addr), None)
            if venue is None or venue not in table:
                return (False, b"")
            gross, net = table[venue].get(tick, (0, 0))
            return (
                True,
                abi_encode(
                    [
                        "uint128",
                        "int128",
                        "uint256",
                        "uint256",
                        "int56",
                        "uint160",
                        "uint32",
                        "bool",
                    ],
                    [gross, net, 0, 0, 0, 0, 0, gross > 0],
                ),
            )

        if (
            addr == UNIV4_STATE_VIEW
            and selector == UNIV4_GET_TICK_LIQUIDITY_SELECTOR
            and len(calldata) == 68
        ):
            pool_id = "0x" + calldata[4:36].hex()
            tick = int.from_bytes(calldata[36:68], "big", signed=True)
            venue = next((v for v, pid in UNIV4_POOLS if pid == pool_id), None)
            if venue is None or venue not in table:
                return (False, b"")
            gross, net = table[venue].get(tick, (0, 0))
            return (True, abi_encode(["uint128", "int128"], [gross, net]))

        if addr == EKUBO_CORE and selector == EKUBO_SLOAD_SELECTOR and len(calldata) >= 36:
            ekubo_table = table.get(EKUBO_ETH_RETH_VENUE)
            if ekubo_table is None:
                return (False, b"")
            slot_to_pair = {
                compute_ekubo_tick_info_slot(EKUBO_ETH_RETH_POOL_ID, t): pair
                for t, pair in ekubo_table.items()
            }
            payload = calldata[4:]
            assert len(payload) % 32 == 0
            words: list[bytes] = []
            for offset in range(0, len(payload), 32):
                slot_int = int.from_bytes(payload[offset : offset + 32], "big")
                gross, net = slot_to_pair.get(slot_int, (0, 0))
                words.append(encode_ekubo_tick_info_word(gross, net))
            return (True, b"".join(words))

        return (False, b"")

    def __call__(self, url: str, body: bytes) -> tuple[int, bytes]:
        assert url == RPC_URL
        req = json.loads(body)
        call_id = req["id"]
        method = req["method"]
        params = req["params"]
        self.calls.append((method, params))

        # Hard invariant: request MUST already be reserved on the original SQLite ledger before I/O!
        with RpcBudget(self.out_dir / LEDGER_NAME, self.policy, read_only=True) as budget:
            assert budget.counts()[SOURCE_ALIAS] == len(self.calls)

        if self.on_call is not None:
            self.on_call(len(self.calls), method, params)

        if call_id in self.fail_on_call:
            failure = self.fail_on_call[call_id]
            if isinstance(failure, Exception):
                raise failure
            return failure

        if method == "eth_chainId":
            result: object = self.chain_id_hex
        elif method == "eth_getBlockByNumber":
            head = self.heads[min(self.head_idx, len(self.heads) - 1)]
            self.head_idx += 1
            result = head
        elif method == "eth_call":
            assert params[0]["to"] == MULTICALL3
            if isinstance(params[1], dict):
                head = self.heads[min(self.head_idx, len(self.heads)) - 1]
                parent = params[1]["blockHash"] == head["parentHash"]
                expected = head["parentHash"] if parent else head["hash"]
                assert params[1] == {"blockHash": expected, "requireCanonical": True}
                assert params[1]["requireCanonical"] is True
                pricing_block = int(head["number"], 16) - int(parent)
            else:
                pricing_block = int(params[1], 16)
            over = self.multicall_over.get(pricing_block, {})
            raw_calldata = bytes.fromhex(params[0]["data"][2:])
            assert raw_calldata[:4] == SEL_AGGREGATE3
            (decoded_calls,) = abi_decode(["(address,bool,bytes)[]"], raw_calldata[4:])
            self.multicall_subcall_counts.append(len(decoded_calls))
            is_state_pass = (
                len(decoded_calls) >= TOTAL_SUBCALLS
                and bytes(decoded_calls[1][2])[:4] == SEL_GET_EXCHANGE_RATE
            )
            if is_state_pass:
                items = _build_multicall_returns(pricing_block, **over)
                if len(decoded_calls) > len(items):
                    for target, allow_failure, sub_data in decoded_calls[len(items) :]:
                        assert allow_failure is True
                        items.append(
                            self._serve_tick_probe_subcall(
                                pricing_block, str(target), bytes(sub_data)
                            )
                        )
            else:
                assert len(decoded_calls) >= 1
                assert str(decoded_calls[0][0]).lower() == MULTICALL3
                assert decoded_calls[0][1] is False
                assert bytes(decoded_calls[0][2]) == SEL_GET_BLOCK_NUMBER
                override_block = over.get("override_block")
                items = [
                    (
                        True,
                        _word(pricing_block if override_block is None else override_block),
                    )
                ]
                for target, allow_failure, sub_data in decoded_calls[1:]:
                    assert allow_failure is True
                    items.append(
                        self._serve_tick_probe_subcall(pricing_block, str(target), bytes(sub_data))
                    )
            result = _encode_aggregate3_return(items)
        elif method == "eth_getLogs" and isinstance(params[0]["address"], list):
            head = self.heads[min(self.head_idx, len(self.heads)) - 1]
            assert params == [natural_filter(head["hash"])]
            result = self.natural_logs.get(int(head["number"], 16), [])
        elif method == "eth_getLogs":
            if "blockHash" in params[0]:
                head = self.heads[min(self.head_idx, len(self.heads)) - 1]
                assert params == [
                    {
                        "blockHash": head["hash"],
                        "address": RETH_TOKEN,
                        "topics": [TOKENS_BURNED_TOPIC0],
                    }
                ]
                block_num = int(head["number"], 16)
            else:
                block_num = int(params[0]["fromBlock"], 16)
                assert int(params[0]["toBlock"], 16) == block_num
            result = self.logs_by_block.get(block_num, [])
        elif method == "eth_getTransactionReceipt":
            assert len(params) == 1
            result = self.receipts_by_tx.get(params[0])
        else:
            raise AssertionError(f"unexpected method: {method}")

        payload = canonical_json({"jsonrpc": "2.0", "id": call_id, "result": result})
        return 200, payload


def _header(
    block_number: int, base_fee_wei: int, *, parent_hash: str | None = None
) -> dict[str, Any]:
    return {
        "number": hex(block_number),
        "hash": _bhash(block_number),
        "parentHash": _bhash(block_number - 1) if parent_hash is None else parent_hash,
        "timestamp": hex(1_766_500_000 + (block_number % 10_000) * 12),
        "baseFeePerGas": hex(base_fee_wei),
    }


def _fixed_now() -> datetime:
    return datetime(2026, 12, 23, 6, 45, 0, tzinfo=UTC)


def test_run_live_shadow_end_to_end_dedup_poll_and_evidence_integrity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    panel_path = _write_panel(tmp_path)
    out_dir = tmp_path / "shadow_run"
    b1, b2 = 26_700_100, 26_700_101
    heads = [
        _header(b1, FEE_HIGH),
        _header(b1, FEE_HIGH),  # duplicate poll of same head -> skipped cleanly
        _header(b2, FEE_LOW),
    ]
    logs_by_block = {
        b1: [_raw_burn_log(b1, _bhash(b1), TRACKED, SMALL_BURN, 10)],
        b2: [],
    }
    node = FakeLiveNode(
        out_dir,
        heads=heads,
        logs_by_block=logs_by_block,
        multicall_over={b1 - 1: {"v4_ok": False}},  # verify V4 allowFailure fallback live
        max_requests=20,
    )
    sleep_calls: list[float] = []
    monkeypatch.setattr("scripts.run_reth_burn_live_shadow.time.sleep", sleep_calls.append)
    emitted: list[str] = []
    start_ledger = VirtualInventoryLedger(
        reth_balance_wei=520_000_000_000_000_001,  # burn drops to 0.47 rETH -> b2 rebalances!
        eth_balance_wei=DEFAULT_ETH_BALANCE_WEI,
    )
    report = run_live_shadow(
        panel_path,
        out_dir,
        rpc_url=RPC_URL,
        max_blocks=2,
        max_requests=20,
        poll_interval_s=6.0,
        min_interval_ms=0,
        eth_price_usd="3000",
        initial_ledger=start_ledger,
        http_post=node,
        clock=lambda: 1_766_500_000_000,
        now=lambda: datetime.fromtimestamp(int(heads[-1]["timestamp"], 16), UTC),
        emit_line=emitted.append,
    )
    # Zero real sleeps when synthetic transport injected!
    assert sleep_calls == []
    assert report["schema"] == SHADOW_REPORT_SCHEMA
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["fault"] is None
    assert report["stop_reason"] == "max_blocks_reached"
    assert report["polls_made"] == 3
    # 1 chainId + 3 poll_head + 2 * (eth_call + eth_getLogs) = 8 requests
    assert report["requests_used"] == 8
    assert len(emitted) == 2
    assert json.loads(emitted[0])["block_number"] == b1
    assert json.loads(emitted[1])["rebalanced"] is True
    assert report["summary"]["blocks_observed"] == 2
    assert report["summary"]["burns_observed"] == 1
    assert report["summary"]["tracked_burner_wins_observed"] == 1
    assert report["summary"]["virtual_rebalances_count"] == 1
    assert report["config"]["univ4_pools"] == [
        {"venue": venue, "pool_id": pool_id} for venue, pool_id in UNIV4_POOLS
    ]
    assert report["config"]["bribe_source"] == BRIBE_SOURCE_STATIC
    assert "capture_direct_quotes" not in report["config"]
    assert all("direct_quote_capture" not in row for row in report["blocks"])
    assert [args[1] for method, args in node.calls if method == "eth_call"] == [
        {"blockHash": _bhash(b1 - 1), "requireCanonical": True},
        {"blockHash": _bhash(b2 - 1), "requireCanonical": True},
    ]

    # Verify self-SHA256, strict float-free JSON, and every retained RPC artifact under rpc/.
    report_bytes = (out_dir / REPORT_NAME).read_bytes()
    on_disk = strict_json_loads(report_bytes)
    assert isinstance(on_disk, dict)
    assert on_disk == report
    body = {k: v for k, v in on_disk.items() if k != "report_sha256"}
    assert on_disk["report_sha256"] == sha256_hex(canonical_json(body))
    assert len(on_disk["evidence"]) == 8
    for entry in on_disk["evidence"]:
        req_bytes = (out_dir / entry["request_path"]).read_bytes()
        resp_bytes = (out_dir / entry["response_path"]).read_bytes()
        assert sha256_hex(req_bytes) == entry["request_sha256"]
        assert sha256_hex(resp_bytes) == entry["response_sha256"]


@pytest.mark.parametrize(
    ("override", "error"),
    [
        ({"pricing_mode": "pre_state"}, ValueError),
        ({"v4_orientation": "reth_weth"}, ValueError),
        ({"bitmap_refresh_blocks": 1}, ValueError),
        ({"capture_direct_quotes": 1}, TypeError),
        ({"probe_size_reth_wei": 1 << 127}, ValueError),
    ],
)
def test_capture_direct_quotes_refuses_invalid_mode_before_io(
    tmp_path: Path, override: dict[str, Any], error: type[Exception]
) -> None:
    out_dir = tmp_path / "shadow"
    flags = {"capture_direct_quotes": True, "pricing_mode": "block", **override}
    with pytest.raises(error, match=r"capture_direct_quotes (requires|must be)"):
        run_live_shadow(tmp_path / "no-panel", out_dir, **flags)
    assert not out_dir.exists()


@pytest.mark.parametrize("adjacent", [False, True])
def test_capture_direct_quotes_pins_each_observed_block_without_extra_calls(
    tmp_path: Path, adjacent: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = tmp_path / "shadow"
    block = 26_700_100
    heads = [_header(n, FEE_HIGH) for n in (block, block, block + 1)]
    node = FakeLiveNode(
        out_dir,
        heads=heads,
        max_requests=8,
        multicall_over={n: _block_26694373_multicall_kwargs() for n in (block, block + 1)},
    )
    start = int(heads[0]["timestamp"], 16)
    quoted_after: list[int] = []

    def observe_quote(pools: list[dict[str, Any]], size: int) -> list[dict[str, Any]]:
        rows = direct_quotes_for_size(pools, size)
        quoted_after.append(len(node.calls))
        return rows

    monkeypatch.setattr(run_reth_burn_live_shadow, "direct_quotes_for_size", observe_quote)

    def now() -> datetime:
        if len(node.calls) in (3, 7):
            assert quoted_after[-1] == len(node.calls)
        return datetime.fromtimestamp(start, UTC) + timedelta(
            seconds=12 if len(node.calls) >= 6 else 0, microseconds=100_999 * len(node.calls)
        )

    report = run_live_shadow(
        _write_panel(tmp_path),
        out_dir,
        rpc_url=RPC_URL,
        max_blocks=2,
        max_requests=8,
        min_interval_ms=0,
        pricing_mode="block",
        capture_direct_quotes=True,
        probe_size_reth_wei=SMALL_BURN,
        read_adjacent_ticks=adjacent,
        http_post=node,
        now=now,
        emit_line=lambda _: None,
    )
    assert report["fault"] is None
    assert report["requests_used"] == len(node.calls) == len(report["evidence"]) == 8
    assert report["config"]["capture_direct_quotes"] is True
    assert report["config"]["probe_size_reth_wei"] == str(SMALL_BURN)
    assert "direct_quote_plan" not in report["config"]
    assert not (out_dir / "direct_quote_plan.json").exists()
    assert not (out_dir / "direct-quotes").exists()
    assert quoted_after == [3, 7]
    assert len(report["blocks"]) == 2
    for index, (header_id, state_id, logs_id) in enumerate(((2, 3, 4), (6, 7, 8))):
        row = report["blocks"][index]
        assert row["pricing_block_number"] == row["block_number"] == block + index
        capture = row["direct_quote_capture"]
        assert "ladder" not in capture
        assert capture["header_evidence_id"] == header_id
        assert capture["state_evidence_id"] == state_id
        assert capture["logs_evidence_id"] == logs_id
        # Sample the UTC clock after state pricing, before fetching this block's logs.
        assert capture["quoted_at_ms"] == (start + 12 * index) * 1000 + 100_999 * state_id // 1000
        assert all(q["reth_out_wei"] == str(SMALL_BURN) for q in capture["quotes"])
        assert sorted(q["status"] for q in capture["quotes"]) == [
            "active_tick_boundary",  # e8cd99d0 has only ~0.0131 rETH in this tick.
            "quoted",
            "quoted",
        ]
        evidence = report["evidence"][state_id - 1]
        request = json.loads((out_dir / evidence["request_path"]).read_bytes())
        assert request["method"] == "eth_call"
        assert request["params"][1] == {
            "blockHash": _bhash(block + index),
            "requireCanonical": True,
        }
    assert json.loads((out_dir / REPORT_NAME).read_bytes()) == report
    assert report["execution_eligible"] is report["release_permitted"] is False


@pytest.mark.parametrize(("mode", "burns"), [("multitick", False), ("single_tick", True)])
def test_capture_natural_swaps_requires_multitick_and_burn_receipts_before_io(
    tmp_path: Path, mode: str, burns: bool
) -> None:
    out = tmp_path / "shadow"
    with pytest.raises(ValueError, match="capture_natural_swaps"):
        run_live_shadow(
            tmp_path / "no-panel",
            out,
            pricing_mode="block",
            capture_direct_quotes=True,
            direct_quote_sizes_wei=(10**15, 10**17),
            direct_quote_mode=mode,
            capture_burn_receipts=burns,
            capture_natural_swaps=True,
        )
    assert not out.exists()


def test_capture_burn_receipts_requires_ladder_before_io(tmp_path: Path) -> None:
    out = tmp_path / "shadow"
    with pytest.raises(ValueError, match="capture_burn_receipts"):
        run_live_shadow(
            tmp_path / "no-panel",
            out,
            pricing_mode="block",
            capture_direct_quotes=True,
            capture_burn_receipts=True,
        )
    assert not out.exists()


def _receipt_node(tmp_path: Path, *, max_requests: int = 10) -> FakeLiveNode:
    number = 26_700_000
    hashes = [_tx(21), _tx(12)]
    logs = [
        _raw_burn_log(
            number, _bhash(number), TRACKED, SMALL_BURN, tx_n, tx_index=tx_index, log_index=i
        )
        for i, (tx_n, tx_index) in enumerate(((21, 0), (21, 0), (12, 1)))
    ]
    receipts = {
        tx_hash: {
            "transactionHash": tx_hash,
            "transactionIndex": hex(index),
            "blockNumber": hex(number),
            "blockHash": _bhash(number),
            "from": TRACKED,
            "to": RETH_TOKEN,
            "status": "0x1",
            "gasUsed": hex(120_000),
            "effectiveGasPrice": hex(FEE_LOW + 1),
            "logs": [log.copy() for log in logs if log["transactionHash"] == tx_hash],
        }
        for index, tx_hash in enumerate(hashes)
    }
    head = _header(number, FEE_LOW) | {"transactions": hashes}
    return FakeLiveNode(
        tmp_path / "shadow",
        heads=[head, head.copy(), _header(number + 1, FEE_LOW) | {"transactions": []}],
        max_requests=max_requests,
        logs_by_block={number: logs[::-1]},
        receipts_by_tx=receipts,
        multicall_over={n: _block_26694373_multicall_kwargs() for n in (number, number + 1)},
    )


def test_capture_burn_receipts_cli_hash_pins_logs_and_fetches_once_per_tx(tmp_path: Path) -> None:
    node = _receipt_node(tmp_path)
    exit_code = main(
        [
            "--panel",
            str(_write_panel(tmp_path)),
            "--out-dir",
            str(node.out_dir),
            "--rpc-url",
            RPC_URL,
            "--max-blocks",
            "2",
            "--max-requests",
            "10",
            "--min-interval-ms",
            "0",
            "--pricing-mode",
            "block",
            "--capture-direct-quotes",
            "--direct-quote-sizes-wei",
            "standard",
            "--capture-burn-receipts",
        ],
        http_post=node,
    )
    report = json.loads((node.out_dir / REPORT_NAME).read_bytes())
    assert report["fault"] is None
    assert exit_code == 0
    assert report["config"]["capture_burn_receipts"] is True
    assert "capture_natural_swaps" not in report["config"]
    assert report["requests_used"] == len(node.calls) == 10
    assert node.calls[4:6] == [
        ("eth_getTransactionReceipt", [_tx(21)]),
        ("eth_getTransactionReceipt", [_tx(12)]),
    ]
    assert [row["direct_quote_capture"]["logs_evidence_id"] for row in report["blocks"]] == [4, 10]
    for entry, tx_hash in zip(report["evidence"][4:6], (_tx(21), _tx(12)), strict=True):
        raw = (node.out_dir / entry["response_path"]).read_bytes()
        assert json.loads(raw)["result"] == node.receipts_by_tx[tx_hash]
        assert entry["response_sha256"] == sha256_hex(raw)
    assert report["execution_eligible"] is report["release_permitted"] is False


def _natural_swap_node(tmp_path: Path, *, max_requests: int = 9) -> FakeLiveNode:
    node = _receipt_node(tmp_path, max_requests=max_requests)
    block = 26_700_000
    head = node.heads[0]
    head["transactions"].extend([_tx(19), _tx(17)])
    state = node.multicall_over[block]
    # One burn transaction also trades in the target pool. Only the final
    # two target swaps need additional receipt requests.
    template = node.receipts_by_tx[_tx(12)]
    node.natural_logs[block] = []
    for index, number in enumerate((12, 19, 17), start=1):
        identity = {
            "transactionIndex": hex(index),
            "transactionHash": _tx(number),
            "blockNumber": head["number"],
            "blockHash": head["hash"],
        }
        swap = (
            quotes._univ4_log(
                UNIV4_POOLS[1][1],
                TRACKED,
                -(10**17),
                SMALL_BURN,
                log_index=2 * index + 1,
                sqrt_price=state["v4_2_sqrt"],
                tick=state["v4_2_tick"],
                fee_pips=state["v4_2_lp_fee"],
                liquidity=state["v4_2_liq"],
            )
            | identity
        )
        transfer = (
            quotes._transfer_log(RETH_TOKEN, swap["address"], TRACKED, SMALL_BURN, 2 * index + 2)
            | identity
        )
        node.natural_logs[block].append(swap)
        receipt = node.receipts_by_tx.setdefault(_tx(number), template | identity | {"logs": []})
        receipt["logs"].extend([swap.copy(), transfer])
    return node


def test_capture_natural_swaps_cli_reuses_burn_and_pins_empty_block(tmp_path: Path) -> None:
    node = _natural_swap_node(tmp_path, max_requests=14)
    rc = main(
        [
            "--panel",
            str(_write_panel(tmp_path)),
            "--out-dir",
            str(node.out_dir),
            "--rpc-url",
            RPC_URL,
            "--max-blocks",
            "2",
            "--max-requests",
            "14",
            "--min-interval-ms",
            "0",
            "--pricing-mode",
            "block",
            "--capture-direct-quotes",
            "--direct-quote-sizes-wei",
            "standard",
            "--direct-quote-mode",
            "multitick",
            "--capture-burn-receipts",
            "--capture-natural-swaps",
        ],
        http_post=node,
    )
    report = json.loads((node.out_dir / REPORT_NAME).read_bytes())
    assert report["fault"] is None
    assert rc == 0
    assert report["config"]["capture_natural_swaps"] is True
    assert report["requests_used"] == len(node.calls) == 14
    assert node.calls[4:9] == [
        ("eth_getTransactionReceipt", [_tx(21)]),
        ("eth_getTransactionReceipt", [_tx(12)]),
        ("eth_getLogs", [natural_filter(_bhash(26_700_000))]),
        ("eth_getTransactionReceipt", [_tx(19)]),
        ("eth_getTransactionReceipt", [_tx(17)]),
    ]
    assert node.calls[-1] == (
        "eth_getLogs",
        [natural_filter(_bhash(26_700_001))],
    )
    assert [row["direct_quote_capture"]["logs_evidence_id"] for row in report["blocks"]] == [4, 13]
    assert report["execution_eligible"] is report["release_permitted"] is False
    for evidence in report["evidence"][6:9]:
        response = (node.out_dir / evidence["response_path"]).read_bytes()
        assert sha256_hex(response) == evidence["response_sha256"]


@pytest.mark.parametrize(
    ("case", "cap", "calls", "fault"),
    [
        ("before_state", 4, 2, "BudgetRefused"),
        ("before_burn_receipts", 6, 4, "BudgetRefused"),
        ("before_swap_receipts", 8, 7, "BudgetRefused"),
        ("missing_swap", 9, 7, "MalformedResponse"),
        ("duplicate_log", 9, 7, "MalformedResponse"),
        ("conflicting_log", 9, 7, "MalformedResponse"),
        ("missing_burn", 9, 8, "MalformedResponse"),
        ("null_receipt", 9, 8, "MalformedResponse"),
        ("receipt_reorg", 9, 8, "MalformedResponse"),
        ("rate_limit", 9, 8, "RateLimited"),
        ("stop", 9, 8, "StopRequested"),
    ],
)
def test_capture_natural_swaps_stops_before_next_io_and_omits_unfinished_block(
    tmp_path: Path, case: str, cap: int, calls: int, fault: str
) -> None:
    node = _natural_swap_node(tmp_path, max_requests=cap)
    block = 26_700_000
    swaps = node.natural_logs[block]
    if case == "missing_swap":
        swaps.pop(0)
    elif case == "duplicate_log":
        swaps.append(swaps[-1])
    elif case == "conflicting_log":
        swaps[0]["blockHash"] = _bhash(block + 1)
    elif case == "missing_burn":
        node.receipts_by_tx[_tx(19)]["logs"][-1] = _raw_burn_log(
            block, _bhash(block), TRACKED, SMALL_BURN, 19, tx_index=2, log_index=6
        )
    elif case == "null_receipt":
        del node.receipts_by_tx[_tx(19)]
    elif case == "receipt_reorg":
        node.receipts_by_tx[_tx(19)]["blockHash"] = _bhash(block + 1)
    elif case == "rate_limit":
        node.fail_on_call[8] = (429, b"rate limited")
    elif case == "stop":

        def stop_before_next_receipt(call: int, _method: str, _params: list[Any]) -> None:
            if call == 8:
                (node.out_dir / STOP_FILE_NAME).touch()

        node.on_call = stop_before_next_receipt
    report = run_live_shadow(
        _write_panel(tmp_path),
        node.out_dir,
        rpc_url=RPC_URL,
        pricing_mode="block",
        capture_direct_quotes=True,
        direct_quote_sizes_wei=(10**15, 10**17),
        direct_quote_mode="multitick",
        capture_burn_receipts=True,
        capture_natural_swaps=True,
        max_blocks=1,
        max_requests=cap,
        min_interval_ms=0,
        http_post=node,
        now=_fixed_now,
        emit_line=lambda _: None,
    )
    assert report["fault"]["error_type"] == fault
    assert report["requests_used"] == len(node.calls) == len(report["evidence"]) == calls
    assert report["blocks"] == []
    assert json.loads((node.out_dir / REPORT_NAME).read_bytes()) == report


def _run_receipt_window(
    tmp_path: Path, node: FakeLiveNode, *, max_blocks: int = 2
) -> dict[str, Any]:
    return run_live_shadow(
        _write_panel(tmp_path),
        node.out_dir,
        rpc_url=RPC_URL,
        pricing_mode="block",
        capture_direct_quotes=True,
        direct_quote_sizes_wei=(10**15, 10**17),
        capture_burn_receipts=True,
        max_blocks=max_blocks,
        max_requests=node.policy[0].max_requests,
        min_interval_ms=0,
        http_post=node,
        now=_fixed_now,
        emit_line=lambda _: None,
    )


@pytest.mark.parametrize(
    ("case", "calls", "error"),
    [
        ("duplicate_log", 4, "MalformedResponse"),
        ("no_removed_flag", 4, "MalformedResponse"),
        ("zero_burn", 4, "MalformedResponse"),
        ("noncanonical_index", 4, "MalformedResponse"),
        ("tx_position", 4, "MalformedResponse"),
        ("budget", 4, "BudgetRefused"),
        ("missing", 5, "MalformedResponse"),
        ("wrong_block", 5, "MalformedResponse"),
        ("wrong_tx", 5, "MalformedResponse"),
        ("reverted", 5, "MalformedResponse"),
        ("missing_log", 5, "MalformedResponse"),
        ("changed_log", 5, "MalformedResponse"),
        ("foreign_receipt_log", 5, "MalformedResponse"),
        ("missing_to", 5, "MalformedResponse"),
        ("stop", 5, "StopRequested"),
        ("rate_limit", 6, "RateLimited"),
    ],
)
def test_capture_burn_receipts_fails_closed_without_partial_block(
    tmp_path: Path, case: str, calls: int, error: str
) -> None:
    node = _receipt_node(tmp_path, max_requests=5 if case == "budget" else 10)
    receipt = node.receipts_by_tx[_tx(21)]
    logs = node.logs_by_block[26_700_000]
    if case == "duplicate_log":
        logs.append(logs[0].copy())
    elif case == "no_removed_flag":
        del logs[0]["removed"]
    elif case == "zero_burn":
        logs[0]["data"] = "0x" + "00" * 32 + logs[0]["data"][66:]
    elif case == "noncanonical_index":
        logs[0]["logIndex"] = "0x02"
    elif case == "tx_position":
        logs[0]["transactionIndex"] = "0x0"
    elif case == "missing":
        del node.receipts_by_tx[_tx(21)]
    elif case == "wrong_block":
        receipt["blockHash"] = _bhash(26_700_001)
    elif case == "wrong_tx":
        receipt["transactionHash"] = _tx(12)
    elif case == "reverted":
        receipt["status"] = "0x0"
    elif case == "missing_log":
        receipt["logs"].pop()
    elif case == "changed_log":
        receipt["logs"][0]["data"] = "0x" + "00" * 96
    elif case == "foreign_receipt_log":
        receipt["logs"].append(
            receipt["logs"][0] | {"transactionHash": _tx(99), "topics": [], "logIndex": "0x2"}
        )
    elif case == "missing_to":
        del receipt["to"]
    elif case == "stop":

        def stop_after_first_receipt(call_id: int, _method: str, _params: list[Any]) -> None:
            if call_id == 5:
                (node.out_dir / STOP_FILE_NAME).touch()

        node.on_call = stop_after_first_receipt
    elif case == "rate_limit":
        node.fail_on_call[6] = (429, b"too many requests")
    report = _run_receipt_window(tmp_path, node)
    assert report["fault"]["error_type"] == error
    assert report["requests_used"] == len(node.calls) == len(report["evidence"]) == calls
    assert report["blocks"] == []
    assert (node.out_dir / "direct-quotes" / "003.json").is_file()
    assert json.loads((node.out_dir / REPORT_NAME).read_bytes()) == report


@pytest.mark.parametrize(
    ("case", "error"),
    [
        ("gap", "BlockGap"),
        ("parent", "ReorgDetected"),
        ("head_change", "ReorgDetected"),
        ("regressed_time", "StaleHead"),
    ],
)
def test_capture_burn_receipts_stops_at_noncontiguous_header(
    tmp_path: Path, case: str, error: str
) -> None:
    node = _receipt_node(tmp_path)
    if case == "gap":
        node.heads[1] = _header(26_700_002, FEE_LOW) | {"transactions": []}
    elif case == "parent":
        node.heads[1] = node.heads[2] | {"parentHash": _bhash(123)}
    elif case == "head_change":
        node.heads[1]["transactions"] = []
    else:
        node.heads[1] = node.heads[2] | {"timestamp": node.heads[0]["timestamp"]}
    report = _run_receipt_window(tmp_path, node)
    assert report["fault"]["error_type"] == error
    assert report["requests_used"] == len(node.calls) == 7
    assert node.calls[-1] == ("eth_getBlockByNumber", ["latest", False])
    assert len(report["blocks"]) == 1


@pytest.mark.parametrize("case", ["repeated_transaction", "repeated_block", "first_parent"])
def test_capture_burn_receipts_rejects_nonadjacent_reuse_before_state(
    tmp_path: Path, case: str
) -> None:
    node = _receipt_node(tmp_path, max_requests=12)
    third = _header(26_700_002, FEE_LOW) | {"transactions": []}
    if case == "repeated_transaction":
        third["transactions"] = [_tx(21)]
    else:
        third["hash"] = node.heads[0]["hash" if case == "repeated_block" else "parentHash"]
    node.heads = [node.heads[0], node.heads[2], third]
    report = _run_receipt_window(tmp_path, node, max_blocks=3)
    assert report["fault"]["error_type"] == "ReorgDetected"
    assert report["requests_used"] == len(node.calls) == 10
    assert node.calls[-1] == ("eth_getBlockByNumber", ["latest", False])
    assert len(report["blocks"]) == 2


def test_live_shadow_rejects_boolean_rpc_id_on_first_request(tmp_path: Path) -> None:
    node = _receipt_node(tmp_path)
    node.fail_on_call[1] = (200, canonical_json({"jsonrpc": "2.0", "id": True, "result": "0x1"}))
    report = _run_receipt_window(tmp_path, node)
    assert report["fault"]["error_type"] == "MalformedResponse"
    assert report["requests_used"] == len(node.calls) == 1
    assert report["blocks"] == []


def test_direct_quote_sizes_require_capture_before_io(tmp_path: Path) -> None:
    out = tmp_path / "shadow"
    with pytest.raises(ValueError, match="capture_direct_quotes"):
        run_live_shadow(
            tmp_path / "no-panel",
            out,
            pricing_mode="block",
            direct_quote_sizes_wei=(10**15, 10**17),
        )
    assert not out.exists()


def test_direct_quote_sizes_plan_sync_failure_precedes_ledger_and_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "shadow"
    out.mkdir()
    node = FakeLiveNode(out, heads=[_header(26_700_100, FEE_LOW)])

    def refuse_sync(_fd: int) -> None:
        raise OSError("simulated sync failure")

    monkeypatch.setattr("os.fsync", refuse_sync)
    with pytest.raises(OSError, match="simulated sync failure"):
        run_live_shadow(
            _write_panel(tmp_path),
            out,
            rpc_url=RPC_URL,
            pricing_mode="block",
            capture_direct_quotes=True,
            direct_quote_sizes_wei=(10**15, 10**17),
            http_post=node,
        )
    assert not (out / LEDGER_NAME).exists()
    assert not any(out.iterdir())
    assert not node.calls


def test_direct_quote_sizes_conflicting_capture_keeps_original_and_stops_before_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "shadow"
    block = 26_700_100
    conflict = out / "direct-quotes" / "006.json"

    def place_conflict(call_id: int, method: str, _params: list[Any]) -> None:
        if call_id == 6:
            assert method == "eth_call"
            conflict.write_bytes(b"previous capture")

    node = FakeLiveNode(
        out,
        heads=[_header(n, FEE_LOW) for n in (block, block + 1)],
        multicall_over={n: _block_26694373_multicall_kwargs() for n in (block, block + 1)},
        max_requests=7,
        on_call=place_conflict,
    )
    completed: list[int] = []

    def record_ladder(pools: list[dict[str, Any]], plan: dict[str, Any]) -> dict[str, Any]:
        ladder = build_ladder(pools, plan)
        completed.append(len(node.calls))
        return ladder

    def now() -> datetime:
        if len(node.calls) in (3, 6):
            assert completed[-1] == len(node.calls)
        return _fixed_now() + timedelta(seconds=len(node.calls))

    monkeypatch.setattr(run_reth_burn_live_shadow, "build_ladder", record_ladder)
    report = run_live_shadow(
        _write_panel(tmp_path),
        out,
        rpc_url=RPC_URL,
        pricing_mode="block",
        capture_direct_quotes=True,
        direct_quote_sizes_wei=(10**15, 10**17),
        http_post=node,
        now=now,
        max_blocks=2,
        max_requests=7,
        min_interval_ms=0,
        emit_line=lambda _: None,
    )
    assert report["fault"]["error_type"] == "CaptureWriteError"
    assert completed == [3, 6]
    assert report["requests_used"] == len(node.calls) == 6
    assert len(report["blocks"]) == 1
    assert (out / "direct-quotes" / "003.json").is_file()
    assert conflict.read_bytes() == b"previous capture"
    assert json.loads((out / REPORT_NAME).read_bytes()) == report


@pytest.mark.parametrize("sizes", ["standard", "1000000000000000,100000000000000000"])
def test_direct_quote_sizes_cli_persists_plan_and_quotes_before_logs(
    tmp_path: Path, sizes: str
) -> None:
    out = tmp_path / "shadow"
    block = 26_700_100
    plan_path = out / "direct_quote_plan.json"
    captures = out / "direct-quotes"
    saved: dict[str, bytes] = {}

    def observe(call_id: int, method: str, params: list[Any]) -> None:
        if method == "eth_chainId":
            saved["plan"] = plan_path.read_bytes()
        if method == "eth_getLogs":
            name = f"{call_id - 1:03d}.json"
            saved[name] = (captures / name).read_bytes()

    node = FakeLiveNode(
        out,
        heads=[_header(n, FEE_LOW) for n in (block, block, block + 1)],
        max_requests=8,
        multicall_over={n: _block_26694373_multicall_kwargs() for n in (block, block + 1)},
        on_call=observe,
    )
    result = main(
        [
            "--panel",
            str(_write_panel(tmp_path)),
            "--out-dir",
            str(out),
            "--rpc-url",
            RPC_URL,
            "--max-blocks",
            "2",
            "--max-requests",
            "8",
            "--min-interval-ms",
            "0",
            "--pricing-mode",
            "block",
            "--capture-direct-quotes",
            "--probe-size-reth-wei",
            str(SMALL_BURN),
            "--direct-quote-sizes-wei",
            sizes,
        ],
        http_post=node,
    )
    assert result == 0
    report = json.loads((out / REPORT_NAME).read_bytes())
    assert report["requests_used"] == len(node.calls) == 8
    assert report["execution_eligible"] is report["release_permitted"] is False
    assert "capture_burn_receipts" not in report["config"]
    assert all(
        "fromBlock" in params[0] and "blockHash" not in params[0]
        for method, params in node.calls
        if method == "eth_getLogs"
    )
    plan = report["config"]["direct_quote_plan"]
    assert saved["plan"] == plan_path.read_bytes() == canonical_json(plan)
    assert str(SMALL_BURN) in plan["sizes_wei"]
    if sizes != "standard":
        assert plan["sizes_wei"] == [str(10**15), str(SMALL_BURN), str(10**17)]
    assert sorted(p.name for p in captures.iterdir()) == ["003.json", "007.json"]
    for row, state_id in zip(report["blocks"], (3, 7), strict=True):
        capture = row["direct_quote_capture"]
        name = f"{state_id:03d}.json"
        assert (
            saved[name]
            == (captures / name).read_bytes()
            == canonical_json(
                {
                    "block_number": row["block_number"],
                    "block_hash": row["block_hash"],
                    "capture": {k: v for k, v in capture.items() if k != "logs_evidence_id"},
                }
            )
        )
        ladder = capture["ladder"]
        assert ladder["plan_sha256"] == plan["plan_sha256"]
        assert [level["reth_out_wei"] for level in ladder["levels"]] == plan["sizes_wei"]
        assert (
            ladder["levels"][plan["sizes_wei"].index(str(SMALL_BURN))]["quotes"]
            == capture["quotes"]
        )
        assert set(ladder["curves"]) == {q["pool_id"] for q in capture["quotes"]}


def test_capture_direct_quotes_cli_refuses_unsupported_hash_pin_without_fallback(
    tmp_path: Path,
) -> None:
    out_dir = tmp_path / "shadow"
    block = 26_700_100
    unsupported = canonical_json({"jsonrpc": "2.0", "id": 3, "error": {"code": -32602}})
    node = FakeLiveNode(
        out_dir,
        heads=[_header(block, FEE_LOW)],
        max_requests=4,
        fail_on_call={3: (200, unsupported)},
    )
    result = main(
        [
            "--panel",
            str(_write_panel(tmp_path)),
            "--out-dir",
            str(out_dir),
            "--rpc-url",
            RPC_URL,
            "--max-blocks",
            "1",
            "--max-requests",
            "4",
            "--min-interval-ms",
            "0",
            "--pricing-mode",
            "block",
            "--capture-direct-quotes",
        ],
        http_post=node,
    )
    assert result == 1
    report = json.loads((out_dir / REPORT_NAME).read_bytes())
    assert report["fault"]["error_type"] == "JsonRpcError"
    assert report["requests_used"] == len(node.calls) == 3
    assert node.calls[-1][1][1] == {"blockHash": _bhash(block), "requireCanonical": True}
    assert report["blocks"] == []
    assert report["execution_eligible"] is report["release_permitted"] is False


def test_run_live_shadow_stop_file_halts_before_next_poll(tmp_path: Path) -> None:
    panel_path = _write_panel(tmp_path)
    out_dir = tmp_path / "stop_run"
    b1, b2 = 26_700_200, 26_700_201

    def trigger_stop(call_num: int, method: str, _params: list[Any]) -> None:
        if method == "eth_getLogs" and call_num == 4:
            (out_dir / STOP_FILE_NAME).write_text("halt\n")

    node = FakeLiveNode(
        out_dir,
        heads=[_header(b1, FEE_HIGH), _header(b2, FEE_LOW)],
        on_call=trigger_stop,
        max_requests=20,
    )
    report = run_live_shadow(
        panel_path,
        out_dir,
        rpc_url=RPC_URL,
        max_blocks=5,
        max_requests=20,
        min_interval_ms=0,
        http_post=node,
        clock=lambda: 1_766_500_000_000,
        now=_fixed_now,
        emit_line=lambda _: None,
    )
    assert report["fault"] is None
    assert report["stop_reason"] == "stop_file"
    assert report["summary"]["blocks_observed"] == 1
    assert report["requests_used"] == 4


def test_run_live_shadow_one_shot_faults_preserve_ledger_and_evidence(tmp_path: Path) -> None:
    panel_path = _write_panel(tmp_path)
    b1 = 26_700_300

    # 1. HTTP 429 on eth_getLogs (call_id=4) -> one-shot stop, reservation NOT refunded!
    out_429 = tmp_path / "fault_429"
    node_429 = FakeLiveNode(
        out_429,
        heads=[_header(b1, FEE_HIGH)],
        fail_on_call={4: (429, b"rate limited")},
        max_requests=20,
    )
    rep_429 = run_live_shadow(
        panel_path,
        out_429,
        rpc_url=RPC_URL,
        max_blocks=3,
        max_requests=20,
        min_interval_ms=0,
        http_post=node_429,
        clock=lambda: 1_766_500_000_000,
        now=_fixed_now,
        emit_line=lambda _: None,
    )
    assert rep_429["fault"] is not None
    assert rep_429["fault"]["error_type"] == "RateLimited"
    assert rep_429["requests_used"] == 4
    assert len(rep_429["evidence"]) == 4
    assert (out_429 / rep_429["evidence"][-1]["response_path"]).read_bytes() == b"rate limited"

    # 2. Wrong chainId -> immediate one-shot fault after 1 call.
    out_chain = tmp_path / "fault_chain"
    node_chain = FakeLiveNode(
        out_chain,
        heads=[_header(b1, FEE_HIGH)],
        chain_id_hex="0x2105",
        max_requests=10,
    )
    rep_chain = run_live_shadow(
        panel_path,
        out_chain,
        rpc_url=RPC_URL,
        max_blocks=2,
        max_requests=10,
        min_interval_ms=0,
        http_post=node_chain,
        clock=lambda: 1_766_500_000_000,
        now=_fixed_now,
        emit_line=lambda _: None,
    )
    assert rep_chain["fault"]["error_type"] == "ChainIdMismatch"
    assert rep_chain["requests_used"] == 1

    # 3. Transport error -> one-shot stop, reservation kept.
    out_tx = tmp_path / "fault_transport"
    node_tx = FakeLiveNode(
        out_tx,
        heads=[_header(b1, FEE_HIGH)],
        fail_on_call={2: httpx.ConnectError("offline")},
        max_requests=10,
    )
    rep_tx = run_live_shadow(
        panel_path,
        out_tx,
        rpc_url=RPC_URL,
        max_blocks=2,
        max_requests=10,
        min_interval_ms=0,
        http_post=node_tx,
        clock=lambda: 1_766_500_000_000,
        now=_fixed_now,
        emit_line=lambda _: None,
    )
    assert rep_tx["fault"]["error_type"] == "TransportError"
    assert rep_tx["requests_used"] == 2

    # 4. Float JSON response -> rejected one-shot.
    out_flt = tmp_path / "fault_float"
    node_flt = FakeLiveNode(
        out_flt,
        heads=[_header(b1, FEE_HIGH)],
        fail_on_call={1: (200, b'{"jsonrpc":"2.0","id":1,"result":1.0}')},
        max_requests=10,
    )
    rep_flt = run_live_shadow(
        panel_path,
        out_flt,
        rpc_url=RPC_URL,
        max_blocks=2,
        max_requests=10,
        min_interval_ms=0,
        http_post=node_flt,
        clock=lambda: 1_766_500_000_000,
        now=_fixed_now,
        emit_line=lambda _: None,
    )
    assert rep_flt["fault"]["error_type"] == "MalformedResponse"

    # 5. Reorg between block H and H+1 (parentHash mismatch) -> one-shot stop.
    out_reorg = tmp_path / "fault_reorg"
    node_reorg = FakeLiveNode(
        out_reorg,
        heads=[
            _header(b1, FEE_HIGH),
            _header(b1 + 1, FEE_LOW, parent_hash="0x" + "ff" * 32),
        ],
        max_requests=20,
    )
    rep_reorg = run_live_shadow(
        panel_path,
        out_reorg,
        rpc_url=RPC_URL,
        max_blocks=2,
        max_requests=20,
        min_interval_ms=0,
        http_post=node_reorg,
        clock=lambda: 1_766_500_000_000,
        now=_fixed_now,
        emit_line=lambda _: None,
    )
    assert rep_reorg["fault"]["error_type"] == "ReorgDetected"
    assert rep_reorg["summary"]["blocks_observed"] == 1

    # 6. JSON-RPC error object -> one-shot stop.
    out_rpc_err = tmp_path / "fault_rpc_err"
    node_rpc_err = FakeLiveNode(
        out_rpc_err,
        heads=[_header(b1, FEE_HIGH)],
        fail_on_call={
            2: (
                200,
                canonical_json(
                    {"jsonrpc": "2.0", "id": 2, "error": {"code": -32000, "message": "limit"}}
                ),
            )
        },
        max_requests=10,
    )
    rep_rpc_err = run_live_shadow(
        panel_path,
        out_rpc_err,
        rpc_url=RPC_URL,
        max_blocks=2,
        max_requests=10,
        min_interval_ms=0,
        http_post=node_rpc_err,
        clock=lambda: 1_766_500_000_000,
        now=_fixed_now,
        emit_line=lambda _: None,
    )
    assert rep_rpc_err["fault"]["error_type"] == "JsonRpcError"
    assert rep_rpc_err["requests_used"] == 2

    # 7. Refuses symlinked output directory.
    target_dir = tmp_path / "real_dir"
    target_dir.mkdir()
    symlink_dir = tmp_path / "sym_dir"
    symlink_dir.symlink_to(target_dir)
    with pytest.raises(ValueError, match="symlink"):
        run_live_shadow(
            panel_path,
            symlink_dir,
            rpc_url=RPC_URL,
            http_post=node_rpc_err,
            clock=lambda: 1_766_500_000_000,
        )


def test_run_live_shadow_budget_cap_and_cli_exit_codes(tmp_path: Path) -> None:
    panel_path = _write_panel(tmp_path)
    b1, b2 = 26_700_400, 26_700_401

    # Budget allows chainId (1) + block 1 (poll+call+logs=3) + block 2 poll (1) = 5;
    # remaining < 2 before block 2 reads -> stops cleanly without half-reading block 2.
    out_cap = tmp_path / "budget_cap"
    node_cap = FakeLiveNode(
        out_cap,
        heads=[_header(b1, FEE_HIGH), _header(b2, FEE_LOW)],
        max_requests=5,
    )
    rc = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(out_cap),
            "--rpc-url",
            RPC_URL,
            "--max-blocks",
            "3",
            "--max-requests",
            "5",
            "--min-interval-ms",
            "0",
        ],
        http_post=node_cap,
        clock=lambda: 1_766_500_000_000,
    )
    assert rc == 0
    rep = json.loads((out_cap / REPORT_NAME).read_bytes())
    assert rep["stop_reason"] == "budget_exhausted_before_block_reads"
    assert rep["summary"]["blocks_observed"] == 1
    assert rep["requests_used"] == 5

    # Refusing non-empty output directory returns exit code 2.
    rc_refused = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(out_cap),
            "--rpc-url",
            RPC_URL,
        ],
        http_post=node_cap,
        clock=lambda: 1_766_500_000_000,
    )
    assert rc_refused == 2

    # Faulted run returns exit code 1.
    out_err = tmp_path / "cli_fault"
    node_err = FakeLiveNode(
        out_err,
        heads=[_header(b1, FEE_HIGH)],
        fail_on_call={1: (500, b"boom")},
        max_requests=5,
    )
    rc_fault = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(out_err),
            "--rpc-url",
            RPC_URL,
            "--max-requests",
            "5",
            "--min-interval-ms",
            "0",
        ],
        http_post=node_err,
        clock=lambda: 1_766_500_000_000,
    )
    assert rc_fault == 1


# --------------------------------------------------------------------------- empirical bribe & gas


def _make_bribe_traces(
    specs: list[tuple[str, int, int, int]],
) -> dict[str, Any]:
    miner = "0x" + "95" * 20
    mp1 = "0x" + "11" * 20
    blocks: list[dict[str, Any]] = []
    traces: list[dict[str, Any]] = []
    for idx, (burner_class, base_fee_wei, reth_wei, bribe_bps) in enumerate(specs, start=1):
        blk = 26_680_000 + idx
        bhash = _bhash(blk)
        eth_redeemed = (reth_wei * EXCHANGE_RATE) // WAD
        total_payment = (eth_redeemed * bribe_bps + 9_999) // 10_000
        gas_used = 193_686 if burner_class == "inventory_like" else 342_091
        if burner_class == "inventory_like":
            priority_paid = 0
            coinbase = total_payment
            effective = base_fee_wei
            venues = ["inventory_only"]
            burner = TRACKED
        else:
            prio_gas = total_payment // gas_used
            priority_paid = prio_gas * gas_used
            coinbase = total_payment - priority_paid
            effective = base_fee_wei + prio_gas
            venues = ["ekubo"]
            burner = ATOMIC
        builder_bps = (total_payment * 10_000) // eth_redeemed if eth_redeemed > 0 else None
        coinbase_bps = (coinbase * 10_000) // total_payment if total_payment > 0 else None
        blocks.append(
            {
                "block_number": blk,
                "block_hash": bhash,
                "miner": miner,
                "base_fee_wei": str(base_fee_wei),
            }
        )
        traces.append(
            {
                "tx_hash": _tx(500 + idx),
                "block_number": blk,
                "block_hash": bhash,
                "tx_index": 0,
                "miner": miner,
                "burner": burner,
                "burner_class": burner_class,
                "receipt_class": burner_class,
                "base_fee_band": BASE_FEE_BAND_LABELS[assign_base_fee_band(base_fee_wei)],
                "size_bucket": SIZE_BUCKET_LABELS[assign_size_bucket(reth_wei)],
                "tx_burn_count": 1,
                "reth_burned_wei": str(reth_wei),
                "eth_redeemed_wei": str(eth_redeemed),
                "gas_used": gas_used,
                "effective_gas_price_wei": str(effective),
                "base_fee_wei": str(base_fee_wei),
                "priority_fee_paid_wei": str(priority_paid),
                "base_fee_burned_wei": str(base_fee_wei * gas_used),
                "coinbase_transfer_wei": str(coinbase),
                "total_builder_payment_wei": str(total_payment),
                "builder_payment_bps_of_eth_redeemed": builder_bps,
                "coinbase_share_of_builder_bps": coinbase_bps,
                "traced_minipool_calls": 1,
                "traced_minipool_targets": [mp1],
                "receipt_minipool_logs": 1,
                "burn_call_gas_used": 52_397,
                "distribute_calls_gas_used": 18_478,
                "venues": venues,
            }
        )
    doc: dict[str, Any] = {
        "schema": BRIBE_TRACES_SCHEMA,
        "chain_id": 1,
        "source": RPC_URL,
        "source_alias": SOURCE_ALIAS,
        "panel_sha256": "a" * 64,
        "window": {
            "from_block": 26_680_000,
            "to_block": 26_690_000,
            "panel_receipts": len(traces),
            "max_traces": 48,
            "selected_traces": len(traces),
            "selected_blocks": len(blocks),
            "fetched_blocks": len(blocks),
            "fetched_traces": len(traces),
        },
        "retrieved_at": "2026-12-23T06:00:00Z",
        "requests_used": 1 + len(blocks) + len(traces),
        "request_cap": 120,
        "replayed_responses": 0,
        "rpc_cost_usd": "0",
        "fault": None,
        "tracer_config": {"tracer": "callTracer", "tracerConfig": {"onlyTopCall": False}},
        "selected_tx_hashes": [t["tx_hash"] for t in traces],
        "blocks": blocks,
        "traces": traces,
        "evidence": [],
        "execution_eligible": False,
        "release_permitted": False,
        "trace_sha256": "",
    }
    doc["trace_sha256"] = compute_trace_sha256(doc)
    return doc


def test_select_shadow_gas_profile_overrides_and_validation() -> None:
    panel = load_burn_panel(_make_panel_dict(_default_spec(), extra_receipts=False))
    gp, src = select_shadow_gas_profile(
        panel,
        minipool_count=1,
        inventory_gas_override=201_968,
        atomic_gas_override=227_000,
    )
    assert src == "forensic_default+override"
    assert gp.inventory_gas == 201_968
    assert gp.atomic_gas == 227_000

    with pytest.raises(ValueError, match="positive"):
        select_shadow_gas_profile(panel, inventory_gas_override=0)
    with pytest.raises(ValueError, match="atomic_gas must be >= inventory_gas"):
        select_shadow_gas_profile(
            panel, inventory_gas_override=300_000, atomic_gas_override=227_000
        )


def test_evaluate_live_block_with_empirical_bribe_model_rent_expansion_and_rejection() -> None:
    fee_mid_high = 300_000_000  # 0.2-0.4gwei
    panel_spec = [
        (TRACKED, SMALL_BURN, fee_mid_high, 25),
        (ATOMIC, SMALL_BURN, fee_mid_high, 5),
    ]
    win_model = fit_win_model(load_burn_panel(_make_panel_dict(panel_spec)))
    raw_traces = _make_bribe_traces(
        [
            ("inventory_like", fee_mid_high, 5 * 10**15, 55),
            ("atomic_like", fee_mid_high, SMALL_BURN, 131),
        ]
    )
    bribe_model: BribeModel = fit_bribe_model(load_bribe_traces(raw_traces))
    fork_gas = GasProfile(atomic_gas=342_091, inventory_gas=201_968, replenish_swap_gas=130_000)
    dex_136bps = EXCHANGE_RATE * (10_000 - 136) // 10_000
    policy = InventoryRiskPolicy(max_inventory_eth_wei=5 * 10**18, max_basis_stress_bps=200)
    ledger = VirtualInventoryLedger()

    burn = ObservedBurn(
        burner=TRACKED,
        reth_wei=SMALL_BURN,
        eth_wei=(SMALL_BURN * EXCHANGE_RATE) // WAD,
        tx_hash=_tx(701),
    )
    obs = BlockObservation(
        block_number=26_700_500,
        block_hash=_bhash(500),
        timestamp=1_766_500_500,
        base_fee_wei=fee_mid_high,
        exchange_rate_wad=EXCHANGE_RATE,
        reth_total_collateral_wei=5 * 10**16,
        best_dex_effective_cost_wad=dex_136bps,
        best_dex_liquidity=10**22,
        observed_burns=(burn,),
        best_dex_venue="univ4_eth_reth_c1acf514",
        pricing_block_number=26_700_499,
    )
    static_ev = evaluate_live_block(obs, ledger, policy, win_model, gas_profile=fork_gas)
    emp_ev = evaluate_live_block(
        obs,
        ledger,
        policy,
        win_model,
        gas_profile=fork_gas,
        bribe_model=bribe_model,
        bribe_quantile="p50",
    )
    static_comp = static_ev.burn_comparisons[0]
    emp_comp = emp_ev.burn_comparisons[0]
    expected_bribe = estimate_required_builder_payment_wei(
        bribe_model, BurnerClass.INVENTORY_LIKE, "0.2-0.4gwei", burn.eth_wei, quantile="p50"
    )
    assert emp_comp.decision is not None
    assert emp_comp.decision.bribe_source == BRIBE_SOURCE_EMPIRICAL
    assert emp_comp.decision.empirical_inventory_bribe_wei == expected_bribe
    assert emp_comp.virtual_fill_applied is True
    assert emp_comp.virtual_fill_bribe_wei == expected_bribe
    assert emp_comp.virtual_fill_profit_wei > static_comp.virtual_fill_profit_wei
    assert emp_ev.idle_collateral is not None
    assert emp_ev.idle_collateral.decision is not None
    assert emp_ev.idle_collateral.decision.bribe_source == BRIBE_SOURCE_EMPIRICAL

    # Tight 40 bps spread cannot clear empirical 55 bps / 131 bps bribes -> rejected cleanly!
    obs_tight = BlockObservation(
        block_number=26_700_501,
        block_hash=_bhash(501),
        timestamp=1_766_500_512,
        base_fee_wei=fee_mid_high,
        exchange_rate_wad=EXCHANGE_RATE,
        reth_total_collateral_wei=5 * 10**16,
        best_dex_effective_cost_wad=DEX_COST_40BPS,
        best_dex_liquidity=10**22,
        observed_burns=(burn,),
        best_dex_venue="univ4_eth_reth_e8cd99d0",
    )
    rej_ev = evaluate_live_block(
        obs_tight,
        ledger,
        InventoryRiskPolicy(max_inventory_eth_wei=5 * 10**18),
        win_model,
        gas_profile=fork_gas,
        bribe_model=bribe_model,
    )
    assert rej_ev.burn_comparisons[0].engine_mode is ExecutionMode.REJECT
    assert rej_ev.burn_comparisons[0].virtual_fill_applied is False
    assert rej_ev.ledger_after == ledger

    with pytest.raises(TypeError, match="BribeModel"):
        evaluate_live_block(obs, ledger, policy, win_model, bribe_model="bad")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="bribe_quantile"):
        evaluate_live_block(
            obs, ledger, policy, win_model, bribe_model=bribe_model, bribe_quantile="p99"
        )


def test_run_live_shadow_cli_with_bribe_traces_and_gas_override(tmp_path: Path) -> None:
    panel_path = _write_panel(tmp_path)
    raw_traces = _make_bribe_traces(
        [
            ("inventory_like", FEE_HIGH, 5 * 10**15, 15),  # clears 40 bps spread cleanly
            ("atomic_like", FEE_HIGH, SMALL_BURN, 60),
        ]
    )
    traces_path = tmp_path / "bribe_traces.json"
    traces_path.write_bytes(canonical_json(raw_traces))

    out_dir = tmp_path / "shadow_bribe_run"
    b1 = 26_700_600
    node = FakeLiveNode(
        out_dir,
        heads=[_header(b1, FEE_HIGH)],
        logs_by_block={b1: [_raw_burn_log(b1, _bhash(b1), TRACKED, SMALL_BURN, 77)]},
        max_requests=10,
    )
    rc = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(out_dir),
            "--rpc-url",
            RPC_URL,
            "--max-blocks",
            "1",
            "--max-requests",
            "10",
            "--min-interval-ms",
            "0",
            "--bribe-traces",
            str(traces_path),
            "--bribe-quantile",
            "p75",
            "--inventory-gas-override",
            "201968",
            "--atomic-gas-override",
            "227000",
        ],
        http_post=node,
        clock=lambda: 1_766_500_000_000,
    )
    assert rc == 0
    on_disk = strict_json_loads((out_dir / REPORT_NAME).read_bytes())
    assert isinstance(on_disk, dict)
    cfg = on_disk["config"]
    assert cfg["bribe_source"] == BRIBE_SOURCE_EMPIRICAL
    assert cfg["bribe_trace_sha256"] == raw_traces["trace_sha256"]
    assert cfg["bribe_quantile"] == "p75"
    assert cfg["bribe_traces_used"] == len(raw_traces["traces"])
    assert cfg["inventory_gas"] == 201_968
    assert cfg["atomic_gas"] == 227_000
    assert cfg["inventory_gas_override"] == 201_968
    assert cfg["atomic_gas_override"] == 227_000
    assert cfg["gas_profile_source"] == "forensic_default+override"
    assert cfg["univ4_pools"] == [
        {"venue": venue, "pool_id": pool_id} for venue, pool_id in UNIV4_POOLS
    ]
    comp = on_disk["blocks"][0]["burn_comparisons"][0]
    assert comp["engine_mode"] == "light_inventory"
    assert comp["decision"]["bribe_source"] == BRIBE_SOURCE_EMPIRICAL
    assert comp["decision"]["empirical_inventory_bribe_wei"] is not None
    assert on_disk["blocks"][0]["best_dex_venue"] == "univ4_eth_reth_c1acf514"
    body = {k: v for k, v in on_disk.items() if k != "report_sha256"}
    assert on_disk["report_sha256"] == sha256_hex(canonical_json(body))

    # Bad gas override fails closed with exit code 2 before creating out_dir.
    bad_dir = tmp_path / "bad_override_dir"
    rc_bad = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(bad_dir),
            "--rpc-url",
            RPC_URL,
            "--inventory-gas-override",
            "300000",
            "--atomic-gas-override",
            "227000",
        ],
        http_post=node,
        clock=lambda: 1_766_500_000_000,
    )
    assert rc_bad == 2
    assert not bad_dir.exists()


# --------------------------------------------------------------------------- Rust kernel audit


def _try_native_bridge() -> FastpathBridge | None:
    try:
        bridge = FastpathBridge()
    except FastpathUnavailableError:
        return None
    if getattr(bridge._cdll, "oasis_evaluate_reth_burn_json", None) is None:
        return None
    return bridge


class _DriftingRustBridge:
    """Synthetic bridge injecting a 1-wei drift to prove mismatch detection catches it."""

    def __init__(self, inner: FastpathBridge) -> None:
        self._inner = inner

    def evaluate_reth_burn(self, payload: Any) -> dict[str, Any]:
        result = self._inner.evaluate_reth_burn(payload)
        result["expected_net_profit_wei"] = result["expected_net_profit_wei"] + 1
        result["regime"]["gross_spread_wei"] = result["regime"]["gross_spread_wei"] + 1
        return result


def test_evaluate_live_block_rust_kernel_zero_wei_parity_and_drift_detection() -> None:
    bridge = _try_native_bridge()
    if bridge is None:
        pytest.skip("liboasis_core shared library with oasis_evaluate_reth_burn_json not built")

    model = _default_win_model()
    policy = InventoryRiskPolicy(max_inventory_eth_wei=5 * 10**18)
    start_ledger = VirtualInventoryLedger(
        reth_balance_wei=550_000_000_000_000_001,
        eth_balance_wei=DEFAULT_ETH_BALANCE_WEI,
    )

    burn_small = ObservedBurn(
        burner=TRACKED,
        reth_wei=80_000_000_000_000_000,
        eth_wei=(80_000_000_000_000_000 * EXCHANGE_RATE) // WAD,
        tx_hash=_tx(801),
        tx_index=1,
        log_index=2,
    )
    burn_large = ObservedBurn(
        burner=ATOMIC,
        reth_wei=LARGE_BURN,
        eth_wei=(LARGE_BURN * EXCHANGE_RATE) // WAD,
        tx_hash=_tx(802),
        tx_index=2,
        log_index=3,
    )
    obs = BlockObservation(
        block_number=26_700_800,
        block_hash=_bhash(800),
        timestamp=1_766_500_800,
        base_fee_wei=FEE_HIGH,
        exchange_rate_wad=EXCHANGE_RATE,
        reth_total_collateral_wei=3 * 10**18,
        best_dex_effective_cost_wad=DEX_COST_40BPS,
        best_dex_liquidity=3_149_251_304_998_771_085_901,
        observed_burns=(burn_small, burn_large),
        best_dex_venue=EKUBO_ETH_RETH_VENUE,
        pricing_block_number=26_700_799,
    )
    ev = evaluate_live_block(
        obs,
        start_ledger,
        policy,
        model,
        use_rust_kernel=True,
        rust_bridge=bridge,
    )
    # 2 observed burns + 1 idle collateral = 3 Rust evaluations, 0 mismatches.
    assert ev.rust_kernel_evaluated_count == 3
    assert ev.rust_parity_mismatches == 0
    assert ev.rust_max_latency_us is not None and ev.rust_max_latency_us >= 0
    for comp in ev.burn_comparisons:
        assert comp.rust_mode == comp.engine_mode.value
        assert comp.rust_parity_ok is True
        assert comp.rust_parity_scope == RUST_PARITY_SCOPE_FULL_EV
        assert comp.rust_parity_diffs == ()
        assert comp.rust_latency_us is not None and comp.rust_latency_us >= 0
    assert ev.idle_collateral is not None
    assert ev.idle_collateral.rust_mode == ev.idle_collateral.engine_mode.value
    assert ev.idle_collateral.rust_parity_ok is True
    assert ev.idle_collateral.rust_parity_scope == RUST_PARITY_SCOPE_FULL_EV

    # Hybrid split + regime REJECT (zero spread) also maintain 0-wei full-EV parity.
    thin_ledger = VirtualInventoryLedger(reth_balance_wei=30_000_000_000_000_001)
    ev_hybrid = evaluate_live_block(
        obs, thin_ledger, policy, model, use_rust_kernel=True, rust_bridge=bridge
    )
    assert ev_hybrid.burn_comparisons[0].engine_mode is ExecutionMode.HYBRID_SPLIT
    assert ev_hybrid.burn_comparisons[0].rust_mode == "hybrid_split"
    assert ev_hybrid.rust_parity_mismatches == 0

    obs_reject = BlockObservation(
        block_number=26_700_801,
        block_hash=_bhash(801),
        timestamp=1_766_500_812,
        base_fee_wei=FEE_HIGH,
        exchange_rate_wad=EXCHANGE_RATE,
        reth_total_collateral_wei=10**18,
        best_dex_effective_cost_wad=EXCHANGE_RATE,  # 0 spread -> regime REJECT
        best_dex_liquidity=10**22,
        observed_burns=(burn_small,),
        best_dex_venue=EKUBO_ETH_RETH_VENUE,
    )
    ev_reject = evaluate_live_block(
        obs_reject, start_ledger, policy, model, use_rust_kernel=True, rust_bridge=bridge
    )
    assert ev_reject.burn_comparisons[0].engine_mode is ExecutionMode.REJECT
    assert ev_reject.burn_comparisons[0].rust_mode == "reject"
    assert ev_reject.rust_parity_mismatches == 0

    # With empirical bribe model, regime-level 0-wei parity still holds with 0 mismatches.
    raw_traces = _make_bribe_traces(
        [
            ("inventory_like", FEE_HIGH, 5 * 10**15, 15),
            ("atomic_like", FEE_HIGH, SMALL_BURN, 60),
        ]
    )
    bribe_model = fit_bribe_model(load_bribe_traces(raw_traces))
    ev_bribe = evaluate_live_block(
        obs,
        start_ledger,
        policy,
        model,
        bribe_model=bribe_model,
        use_rust_kernel=True,
        rust_bridge=bridge,
    )
    assert ev_bribe.rust_kernel_evaluated_count == 3
    assert ev_bribe.rust_parity_mismatches == 0
    assert ev_bribe.burn_comparisons[0].rust_parity_scope == RUST_PARITY_SCOPE_REGIME_ONLY
    assert ev_bribe.burn_comparisons[0].rust_parity_ok is True

    # 1-wei drift injected into bridge MUST be flagged in rust_parity_mismatches.
    ev_drift = evaluate_live_block(
        obs,
        start_ledger,
        policy,
        model,
        use_rust_kernel=True,
        rust_bridge=_DriftingRustBridge(bridge),
    )
    assert ev_drift.rust_kernel_evaluated_count == 3
    assert ev_drift.rust_parity_mismatches == 3
    assert "expected_net_profit_wei" in ev_drift.burn_comparisons[0].rust_parity_diffs
    assert "regime.gross_spread_wei" in ev_drift.burn_comparisons[0].rust_parity_diffs

    # Summary aggregates rust counts cleanly across blocks.
    summary = summarize_shadow_evaluations(
        [ev, ev_hybrid, ev_reject],
        start_ledger=start_ledger,
        end_ledger=ev_reject.ledger_after,
    )
    assert summary["rust_kernel_evaluated_count"] == 8
    assert summary["rust_parity_mismatches"] == 0
    assert summary["rust_max_latency_us"] is not None
    assert summary["rust_mean_latency_us"] is not None


def test_run_live_shadow_cli_ekubo_winner_and_use_rust_kernel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    panel_path = _write_panel(tmp_path)
    b1 = 26_700_900
    ekubo_cheap_raw = _ekubo_sqrt_raw_for_wad(EXCHANGE_RATE * 9_945 // 10_000)

    # 1. Fail-closed CLI exit 2 when --use-rust-kernel is passed but native library is unavailable.
    def _raise_unavailable(*_args: Any, **_kwargs: Any) -> Any:
        raise FastpathUnavailableError("native library missing in test")

    monkeypatch.setattr("scripts.run_reth_burn_live_shadow.FastpathBridge", _raise_unavailable)
    bad_rust_dir = tmp_path / "rust_missing_dir"
    node_unused = FakeLiveNode(out_dir=bad_rust_dir, heads=[_header(b1, FEE_HIGH)], max_requests=10)
    rc_missing = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(bad_rust_dir),
            "--rpc-url",
            RPC_URL,
            "--use-rust-kernel",
        ],
        http_post=node_unused,
        clock=lambda: 1_766_500_000_000,
    )
    assert rc_missing == 2
    assert not bad_rust_dir.exists()
    monkeypatch.undo()

    # 2. End-to-end CLI with Ekubo beating UniV3 & UniV4 + compiled Rust kernel 0-wei parity!
    bridge = _try_native_bridge()
    if bridge is None:
        pytest.skip("liboasis_core shared library with oasis_evaluate_reth_burn_json not built")

    out_dir = tmp_path / "shadow_ekubo_rust"
    node = FakeLiveNode(
        out_dir,
        heads=[_header(b1, FEE_HIGH)],
        logs_by_block={b1: [_raw_burn_log(b1, _bhash(b1), TRACKED, SMALL_BURN, 901)]},
        multicall_over={
            b1 - 1: {
                "ekubo_ok": True,
                "ekubo_sqrt_raw": ekubo_cheap_raw,
                "ekubo_tick": -160_000,
                "ekubo_liq": 3_149_251_304_998_771_085_901,
            }
        },
        max_requests=10,
    )
    rc = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(out_dir),
            "--rpc-url",
            RPC_URL,
            "--max-blocks",
            "1",
            "--max-requests",
            "10",
            "--min-interval-ms",
            "0",
            "--use-rust-kernel",
        ],
        http_post=node,
        clock=lambda: 1_766_500_000_000,
        rust_bridge=bridge,
    )
    assert rc == 0
    on_disk = strict_json_loads((out_dir / REPORT_NAME).read_bytes())
    assert isinstance(on_disk, dict)
    assert on_disk["execution_eligible"] is False
    assert on_disk["release_permitted"] is False
    cfg = on_disk["config"]
    assert cfg["ekubo_core"] == EKUBO_CORE
    assert cfg["ekubo_pools"] == [
        {"venue": v, "pool_id": pid, "fee_u64": str(fee)} for v, pid, fee in EKUBO_POOLS
    ]
    assert cfg["use_rust_kernel"] is True

    summary = on_disk["summary"]
    assert summary["rust_kernel_evaluated_count"] == 2  # 1 observed burn + 1 idle collateral
    assert summary["rust_parity_mismatches"] == 0
    assert isinstance(summary["rust_max_latency_us"], int)
    assert isinstance(summary["rust_mean_latency_us"], int)

    blk = on_disk["blocks"][0]
    assert blk["best_dex_venue"] == EKUBO_ETH_RETH_VENUE
    assert blk["rust_kernel_evaluated_count"] == 2
    assert blk["rust_parity_mismatches"] == 0
    assert blk["burn_comparisons"][0]["rust_mode"] == blk["burn_comparisons"][0]["engine_mode"]
    assert blk["burn_comparisons"][0]["rust_parity_ok"] is True
    ekubo_entry = next(p for p in blk["pools"] if p["venue"] == EKUBO_ETH_RETH_VENUE)
    assert ekubo_entry["status"] == "ok"
    assert ekubo_entry["usable"] is True
    assert ekubo_entry["fee_u64"] == str(EKUBO_ETH_RETH_FEE_U64)

    body = {k: v for k, v in on_disk.items() if k != "report_sha256"}
    assert on_disk["report_sha256"] == sha256_hex(canonical_json(body))


# --------------------------------------------------------------------------- size-aware CL depth


def _block_26694373_multicall_kwargs(*, v4_c1_ok: bool = True) -> dict[str, Any]:
    """Exact Ethereum Mainnet block 26,694,373 5-venue state for synthetic Multicall3."""
    return {
        "exchange_rate": 1_178_355_175_113_986_108,
        "total_collateral": 19,
        "v3_sqrt_100": 85_637_899_232_427_994_812_340_728_318,
        "v3_tick_100": 1556,
        "v3_liq_100": 32_424_063_113_306_559_001_106,
        "v3_sqrt_500": 85_529_003_553_096_462_658_773_784_012,
        "v3_tick_500": 1530,
        "v3_liq_500": 37_547_080_933_288_728_225,
        "v4_ok": v4_c1_ok,
        "v4_sqrt": 74_167_827_843_546_299_488_755_410_891,
        "v4_tick": -1321,
        "v4_lp_fee": 20_500,
        "v4_liq": 3_644_117_579_514_972_831_030,
        "v4_2_ok": True,
        "v4_2_sqrt": 73_426_683_810_339_818_845_197_973_707,
        "v4_2_tick": -1521,
        "v4_2_lp_fee": 500,
        "v4_2_liq": 31_192_864_407_995_508_831,
        "ekubo_ok": True,
        "ekubo_sqrt_raw": 38_151_038_918_317_983_575_705_441_693,
        "ekubo_tick": -153_471,
        "ekubo_liq": 3_366_815_367_523_331_029_232,
    }


def test_evaluate_live_block_block_26694373_depth_override_and_cross_tick_reject() -> None:
    """Real block 26,694,373 state: thin e8cd99d0 loses to deep c1acf514 / Ekubo / UniV3-100."""
    model = _default_win_model()
    policy = InventoryRiskPolicy(max_inventory_eth_wei=5 * 10**18, max_basis_stress_bps=200)
    start_ledger = VirtualInventoryLedger()

    # Decode exact 5-venue state via parse_multicall_state.
    ret_5 = _build_multicall_returns(26_694_372, **_block_26694373_multicall_kwargs(v4_c1_ok=True))
    state_5 = parse_multicall_state(26_694_372, ret_5)
    assert state_5["best_dex_venue"] == "univ4_eth_reth_e8cd99d0"  # marginal backward-compat
    assert state_5["marginal_best_dex_venue"] == "univ4_eth_reth_e8cd99d0"
    assert state_5["marginal_spread_bps"] == 114
    assert state_5["depth_best_dex_venue"] == "univ4_eth_reth_c1acf514"
    assert state_5["depth_spread_bps"] == 113
    assert state_5["depth_venue_overrode_marginal"] is True
    assert len(state_5["venue_size_ladder"]) == 4

    # Evaluate block with 4 venues (c1acf514 offline) so 0.08 rETH -> Ekubo, 1.2 rETH -> UniV3-100,
    # and 5.0 rETH -> all_venues_cross_active_tick fail-closed REJECT!
    ret_4 = _build_multicall_returns(26_694_372, **_block_26694373_multicall_kwargs(v4_c1_ok=False))
    state_4 = parse_multicall_state(26_694_372, ret_4)
    rate_4 = state_4["exchange_rate_wad"]
    burn_ekubo = ObservedBurn(
        burner=TRACKED,
        reth_wei=8 * 10**16,  # 0.08 rETH > e8cd99d0 cap (0.013 rETH) -> Ekubo wins!
        eth_wei=(8 * 10**16 * rate_4) // WAD,
        tx_hash=_tx(951),
        tx_index=1,
        log_index=1,
    )
    burn_v3 = ObservedBurn(
        burner=ATOMIC,
        reth_wei=12 * 10**17,  # 1.2 rETH > Ekubo cap (0.826 rETH) -> UniV3-100 wins!
        eth_wei=(12 * 10**17 * rate_4) // WAD,
        tx_hash=_tx(952),
        tx_index=2,
        log_index=2,
    )
    burn_huge = ObservedBurn(
        burner=ATOMIC,
        reth_wei=5 * 10**18,  # 5.0 rETH > all 4 active ticks -> fail-closed REJECT!
        eth_wei=(5 * 10**18 * rate_4) // WAD,
        tx_hash=_tx(953),
        tx_index=3,
        log_index=3,
    )
    obs = BlockObservation(
        block_number=26_694_373,
        block_hash=_bhash(94373),
        timestamp=1_798_044_443,
        base_fee_wei=FEE_HIGH,
        exchange_rate_wad=rate_4,
        reth_total_collateral_wei=10**17,
        best_dex_effective_cost_wad=state_4["best_dex_effective_cost_wad"],
        best_dex_liquidity=state_4["best_dex_liquidity"],
        observed_burns=(burn_ekubo, burn_v3, burn_huge),
        best_dex_venue=state_4["best_dex_venue"],
        pricing_block_number=26_694_372,
        pools=tuple(state_4["pools"]),
    )

    ev_depth = evaluate_live_block(
        obs,
        start_ledger,
        policy,
        model,
        size_aware_pricing=True,
        probe_size_reth_wei=DEFAULT_PROBE_SIZE_RETH_WEI,
    )
    assert ev_depth.marginal_best_dex_venue == "univ4_eth_reth_e8cd99d0"
    assert ev_depth.marginal_spread_bps == 114
    assert ev_depth.depth_best_dex_venue == EKUBO_ETH_RETH_VENUE
    assert ev_depth.best_dex_venue == EKUBO_ETH_RETH_VENUE
    assert ev_depth.depth_venue_overrode_marginal is True
    assert len(ev_depth.venue_size_ladder) == 4

    c_ekubo, c_v3, c_huge = ev_depth.burn_comparisons
    assert c_ekubo.pricing_mode_used == PRICING_MODE_SIZE_AWARE
    assert c_ekubo.quoted_dex_venue == EKUBO_ETH_RETH_VENUE
    assert c_ekubo.depth_overrode_marginal is True
    assert c_ekubo.quoted_crosses_active_tick is False
    assert c_ekubo.engine_mode is ExecutionMode.LIGHT_INVENTORY

    assert c_v3.pricing_mode_used == PRICING_MODE_SIZE_AWARE
    assert c_v3.quoted_dex_venue == "univ3_100"
    assert c_v3.depth_overrode_marginal is True
    assert c_v3.quoted_crosses_active_tick is False
    assert c_v3.engine_mode is ExecutionMode.PURE_ATOMIC

    assert c_huge.pricing_mode_used == PRICING_MODE_SIZE_AWARE
    assert c_huge.engine_mode is ExecutionMode.REJECT
    assert c_huge.reasons == ("all_venues_cross_active_tick",)
    assert c_huge.quoted_dex_venue == "univ3_100"  # deepest fallback, never dust e8cd99d0
    assert c_huge.quoted_dex_effective_cost_wad is None
    assert c_huge.quoted_all_venues_cross_tick is True
    assert c_huge.virtual_fill_applied is False

    # Opt-out (--no-size-aware-pricing): decisions use thin marginal e8cd99d0 while depth metrics
    # remain visible for audit comparison.
    ev_marginal = evaluate_live_block(
        obs,
        start_ledger,
        policy,
        model,
        size_aware_pricing=False,
        probe_size_reth_wei=DEFAULT_PROBE_SIZE_RETH_WEI,
    )
    assert ev_marginal.best_dex_venue == "univ4_eth_reth_e8cd99d0"
    assert ev_marginal.marginal_best_dex_venue == "univ4_eth_reth_e8cd99d0"
    assert ev_marginal.depth_best_dex_venue == EKUBO_ETH_RETH_VENUE
    assert ev_marginal.depth_venue_overrode_marginal is True
    assert ev_marginal.burn_comparisons[0].pricing_mode_used == PRICING_MODE_MARGINAL
    assert ev_marginal.burn_comparisons[0].quoted_dex_venue == "univ4_eth_reth_e8cd99d0"

    summary = summarize_shadow_evaluations(
        [ev_depth], start_ledger=start_ledger, end_ledger=ev_depth.ledger_after
    )
    assert summary["depth_venue_override_count"] == 1
    assert summary["burn_depth_venue_override_count"] == 3
    assert summary["marginal_venue_counts"] == {"univ4_eth_reth_e8cd99d0": 1}
    assert summary["depth_venue_counts"] == {EKUBO_ETH_RETH_VENUE: 1}
    assert summary["latest_marginal_best_dex_venue"] == "univ4_eth_reth_e8cd99d0"
    assert summary["latest_depth_best_dex_venue"] == EKUBO_ETH_RETH_VENUE
    assert summary["latest_probe_size_reth_wei"] == str(DEFAULT_PROBE_SIZE_RETH_WEI)


def test_run_live_shadow_cli_block_26694373_size_aware_and_opt_out_flags(tmp_path: Path) -> None:
    panel_path = _write_panel(tmp_path)
    b1 = 26_694_373
    m_over = {b1 - 1: _block_26694373_multicall_kwargs(v4_c1_ok=True)}

    # 1. Default --size-aware-pricing (True) with --probe-size-reth-wei 100000000000000000:
    #    stdout & shadow_report.json show marginal e8cd99d0 overridden by deep c1acf514!
    out_depth = tmp_path / "shadow_depth_26694373"
    node_depth = FakeLiveNode(
        out_depth,
        heads=[_header(b1, FEE_HIGH)],
        multicall_over=m_over,
        max_requests=10,
    )
    emitted_lines: list[str] = []
    rep_depth = run_live_shadow(
        panel_path,
        out_depth,
        rpc_url=RPC_URL,
        max_blocks=1,
        max_requests=10,
        min_interval_ms=0,
        http_post=node_depth,
        clock=lambda: 1_798_044_443_000,
        now=_fixed_now,
        emit_line=emitted_lines.append,
    )
    assert rep_depth["fault"] is None
    assert rep_depth["execution_eligible"] is False
    assert rep_depth["release_permitted"] is False
    assert rep_depth["config"]["size_aware_pricing"] is True
    assert rep_depth["config"]["probe_size_reth_wei"] == str(DEFAULT_PROBE_SIZE_RETH_WEI)
    assert rep_depth["summary"]["depth_venue_override_count"] == 1
    assert rep_depth["summary"]["latest_marginal_best_dex_venue"] == "univ4_eth_reth_e8cd99d0"
    assert rep_depth["summary"]["latest_depth_best_dex_venue"] == "univ4_eth_reth_c1acf514"

    compact = strict_json_loads(emitted_lines[0].encode())
    assert isinstance(compact, dict)
    assert compact["marginal_best_dex_venue"] == "univ4_eth_reth_e8cd99d0"
    assert compact["marginal_spread_bps"] == 114
    assert compact["depth_best_dex_venue"] == "univ4_eth_reth_c1acf514"
    assert compact["depth_spread_bps"] == 113
    assert compact["best_dex_venue"] == "univ4_eth_reth_c1acf514"
    assert compact["depth_venue_overrode_marginal"] is True

    # Strict float-free JSON and deterministic report_sha256 on disk.
    on_disk = strict_json_loads((out_depth / REPORT_NAME).read_bytes())
    assert isinstance(on_disk, dict)
    assert len(on_disk["blocks"][0]["venue_size_ladder"]) == 4
    body = {k: v for k, v in on_disk.items() if k != "report_sha256"}
    assert on_disk["report_sha256"] == sha256_hex(canonical_json(body))

    # 2. CLI --no-size-aware-pricing + custom --probe-size-reth-wei (1.0 rETH).
    out_marginal = tmp_path / "shadow_no_size_aware"
    node_marginal = FakeLiveNode(
        out_marginal,
        heads=[_header(b1, FEE_HIGH)],
        multicall_over=m_over,
        max_requests=10,
    )
    rc = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(out_marginal),
            "--rpc-url",
            RPC_URL,
            "--max-blocks",
            "1",
            "--max-requests",
            "10",
            "--min-interval-ms",
            "0",
            "--no-size-aware-pricing",
            "--probe-size-reth-wei",
            "1000000000000000000",
        ],
        http_post=node_marginal,
        clock=lambda: 1_798_044_443_000,
    )
    assert rc == 0
    on_disk_m = strict_json_loads((out_marginal / REPORT_NAME).read_bytes())
    assert isinstance(on_disk_m, dict)
    assert on_disk_m["config"]["size_aware_pricing"] is False
    assert on_disk_m["config"]["probe_size_reth_wei"] == "1000000000000000000"
    blk_m = on_disk_m["blocks"][0]
    assert blk_m["best_dex_venue"] == "univ4_eth_reth_e8cd99d0"
    assert blk_m["marginal_best_dex_venue"] == "univ4_eth_reth_e8cd99d0"
    assert blk_m["depth_best_dex_venue"] == "univ4_eth_reth_c1acf514"
    assert blk_m["depth_venue_overrode_marginal"] is True

    # 3. Non-positive --probe-size-reth-wei fails closed with exit code 2.
    bad_probe_dir = tmp_path / "bad_probe_size"
    rc_bad = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(bad_probe_dir),
            "--rpc-url",
            RPC_URL,
            "--probe-size-reth-wei",
            "0",
        ],
        http_post=node_marginal,
        clock=lambda: 1_798_044_443_000,
    )
    assert rc_bad == 2
    assert not bad_probe_dir.exists()


def test_evaluate_live_block_and_cli_split_routing_ladder_and_opt_out(tmp_path: Path) -> None:
    """Block 26,694,373 split routing beats single at 5 rETH, rescues 20 rETH, & allows opt-out."""
    model = _default_win_model()
    policy = InventoryRiskPolicy(max_inventory_eth_wei=5 * 10**18, max_basis_stress_bps=200)
    start_ledger = VirtualInventoryLedger()

    ret_5 = _build_multicall_returns(26_694_372, **_block_26694373_multicall_kwargs(v4_c1_ok=True))
    state_5 = parse_multicall_state(26_694_372, ret_5)
    obs = BlockObservation(
        block_number=26_694_373,
        block_hash=_bhash(94373),
        timestamp=1_798_044_443,
        base_fee_wei=100_000_000,  # 0.1 Gwei
        exchange_rate_wad=state_5["exchange_rate_wad"],
        reth_total_collateral_wei=10**17,
        best_dex_effective_cost_wad=state_5["best_dex_effective_cost_wad"],
        best_dex_liquidity=state_5["best_dex_liquidity"],
        observed_burns=(),
        best_dex_venue=state_5["best_dex_venue"],
        pricing_block_number=26_694_372,
        pools=tuple(state_5["pools"]),
    )

    # 1. Default enable_split_routing=True: 5-size split ladder beats single at 2/5 rETH and
    #    rescues 20 rETH across c1acf514 + univ3_100 + ekubo!
    ev_split = evaluate_live_block(obs, start_ledger, policy, model, enable_split_routing=True)
    assert ev_split.enable_split_routing is True
    assert len(ev_split.split_routing_ladder) == 5
    assert ev_split.split_beats_single_blocks == 1
    assert ev_split.split_rescued_unfillable_count == 1
    by_size = {plan.total_reth_out_wei: plan for plan in ev_split.split_routing_ladder}
    assert by_size[5 * 10**18].is_split is True
    assert by_size[5 * 10**18].savings_vs_best_single_wei > 0
    assert by_size[20 * 10**18].feasible is True
    assert by_size[20 * 10**18].is_split is True
    assert by_size[20 * 10**18].best_single_venue is None

    compact = ev_split.compact_summary_dict()
    assert compact["enable_split_routing"] is True
    assert compact["split_beats_single_blocks"] == 1
    assert compact["split_rescued_unfillable_count"] == 1

    # 2. enable_split_routing=False disables ladder cleanly.
    ev_no_split = evaluate_live_block(obs, start_ledger, policy, model, enable_split_routing=False)
    assert ev_no_split.enable_split_routing is False
    assert ev_no_split.split_routing_ladder == ()
    assert ev_no_split.split_beats_single_blocks == 0
    assert ev_no_split.split_rescued_unfillable_count == 0

    summary = summarize_shadow_evaluations(
        [ev_split, ev_no_split], start_ledger=start_ledger, end_ledger=ev_no_split.ledger_after
    )
    assert summary["split_beats_single_blocks"] == 1
    assert summary["split_rescued_unfillable_count"] == 1
    assert int(summary["split_max_savings_vs_single_wei"]) > 0

    # 3. End-to-end CLI with --enable-split-routing and --no-split-routing.
    panel_path = _write_panel(tmp_path)
    b1 = 26_694_373
    m_over = {b1 - 1: _block_26694373_multicall_kwargs(v4_c1_ok=True)}

    out_enabled = tmp_path / "shadow_split_enabled"
    node_enabled = FakeLiveNode(
        out_enabled,
        heads=[_header(b1, 100_000_000)],
        multicall_over=m_over,
        max_requests=10,
    )
    rc_en = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(out_enabled),
            "--rpc-url",
            RPC_URL,
            "--max-blocks",
            "1",
            "--max-requests",
            "10",
            "--min-interval-ms",
            "0",
            "--enable-split-routing",
        ],
        http_post=node_enabled,
        clock=lambda: 1_798_044_443_000,
    )
    assert rc_en == 0
    on_disk_en = strict_json_loads((out_enabled / REPORT_NAME).read_bytes())
    assert isinstance(on_disk_en, dict)
    assert on_disk_en["execution_eligible"] is False
    assert on_disk_en["release_permitted"] is False
    assert on_disk_en["config"]["enable_split_routing"] is True
    assert on_disk_en["summary"]["split_beats_single_blocks"] == 1
    assert on_disk_en["summary"]["split_rescued_unfillable_count"] == 1
    assert len(on_disk_en["blocks"][0]["split_routing_ladder"]) == 5
    assert on_disk_en["blocks"][0]["split_beats_single_blocks"] == 1
    assert on_disk_en["blocks"][0]["split_rescued_unfillable_count"] == 1
    body_en = {k: v for k, v in on_disk_en.items() if k != "report_sha256"}
    assert on_disk_en["report_sha256"] == sha256_hex(canonical_json(body_en))

    out_disabled = tmp_path / "shadow_split_disabled"
    node_disabled = FakeLiveNode(
        out_disabled,
        heads=[_header(b1, 100_000_000)],
        multicall_over=m_over,
        max_requests=10,
    )
    rc_dis = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(out_disabled),
            "--rpc-url",
            RPC_URL,
            "--max-blocks",
            "1",
            "--max-requests",
            "10",
            "--min-interval-ms",
            "0",
            "--no-split-routing",
        ],
        http_post=node_disabled,
        clock=lambda: 1_798_044_443_000,
    )
    assert rc_dis == 0
    on_disk_dis = strict_json_loads((out_disabled / REPORT_NAME).read_bytes())
    assert isinstance(on_disk_dis, dict)
    assert on_disk_dis["config"]["enable_split_routing"] is False
    assert on_disk_dis["summary"]["split_beats_single_blocks"] == 0
    assert on_disk_dis["summary"]["split_rescued_unfillable_count"] == 0
    assert on_disk_dis["blocks"][0]["split_routing_ladder"] == []
    body_dis = {k: v for k, v in on_disk_dis.items() if k != "report_sha256"}
    assert on_disk_dis["report_sha256"] == sha256_hex(canonical_json(body_dis))


# --------------------------------------------------------------------------- live adjacent ticks


def test_evaluate_live_block_accepts_tick_deltas_and_emits_multitick_metadata() -> None:
    model = _default_win_model()
    policy = InventoryRiskPolicy(max_inventory_eth_wei=5 * 10**18, max_basis_stress_bps=200)
    start_ledger = VirtualInventoryLedger()

    ret_5 = _build_multicall_returns(26_694_372, **_block_26694373_multicall_kwargs(v4_c1_ok=True))
    state_5 = parse_multicall_state(26_694_372, ret_5)
    v3_100_liq = next(p["liquidity"] for p in state_5["pools"] if p["venue"] == "univ3_100")
    ekubo_liq = next(p["liquidity"] for p in state_5["pools"] if p["venue"] == EKUBO_ETH_RETH_VENUE)
    tick_deltas_by_venue = {
        EKUBO_ETH_RETH_VENUE: (
            TickLiquidityDelta(-156_000, ekubo_liq),
            TickLiquidityDelta(-155_000, 0),
            TickLiquidityDelta(-154_000, 0),
        ),
        "univ3_100": (
            TickLiquidityDelta(1_557, 0),
            TickLiquidityDelta(1_558, 0),
            TickLiquidityDelta(1_559, -v3_100_liq),
        ),
    }
    obs = BlockObservation(
        block_number=26_694_373,
        block_hash=_bhash(94373),
        timestamp=1_798_044_443,
        base_fee_wei=100_000_000,
        exchange_rate_wad=state_5["exchange_rate_wad"],
        reth_total_collateral_wei=10**17,
        best_dex_effective_cost_wad=state_5["best_dex_effective_cost_wad"],
        best_dex_liquidity=state_5["best_dex_liquidity"],
        observed_burns=(),
        best_dex_venue=state_5["best_dex_venue"],
        pricing_block_number=26_694_372,
        pools=tuple(state_5["pools"]),
    )

    ev = evaluate_live_block(
        obs,
        start_ledger,
        policy,
        model,
        enable_split_routing=True,
        tick_deltas_by_venue=tick_deltas_by_venue,
    )
    assert ev.multitick_depth_loaded_venues == (EKUBO_ETH_RETH_VENUE, "univ3_100")
    assert ev.multitick_ticks_loaded == 6
    as_dict = ev.to_dict()
    assert as_dict["multitick_depth_loaded_venues"] == [EKUBO_ETH_RETH_VENUE, "univ3_100"]
    assert as_dict["multitick_ticks_loaded"] == 6
    assert sorted(as_dict["multitick_deltas_by_venue"].keys()) == [
        EKUBO_ETH_RETH_VENUE,
        "univ3_100",
    ]
    assert len(as_dict["multitick_deltas_by_venue"]["univ3_100"]) == 3

    # Verify strict validation on malformed tick_deltas_by_venue.
    with pytest.raises(TypeError, match="Mapping"):
        evaluate_live_block(
            obs,
            start_ledger,
            policy,
            model,
            tick_deltas_by_venue=[],  # type: ignore[arg-type]
        )

    summary = summarize_shadow_evaluations(
        [ev], start_ledger=start_ledger, end_ledger=ev.ledger_after
    )
    assert summary["multitick_depth_loaded_venues"] == [EKUBO_ETH_RETH_VENUE, "univ3_100"]
    assert summary["multitick_ticks_loaded"] == 6
    assert summary["multitick_blocks_with_depth"] == 1
    assert sorted(summary["multitick_deltas_by_venue"].keys()) == [
        EKUBO_ETH_RETH_VENUE,
        "univ3_100",
    ]


def test_run_live_shadow_cli_adjacent_ticks_zero_extra_rpc_and_anchor_tracking(
    tmp_path: Path,
) -> None:
    """Piggybacked adjacent tick reads consume 0 extra RPC calls & track block-to-block ticks."""
    panel_path = _write_panel(tmp_path)
    b1, b2 = 26_694_373, 26_694_374
    block1_kwargs = _block_26694373_multicall_kwargs(v4_c1_ok=True)
    # Block 2 shifts univ3_100 up 2 ticks (1556 -> 1558) and ekubo down 1000 ticks (-154471).
    block2_kwargs = dict(block1_kwargs)
    block2_kwargs["v3_tick_100"] = 1_558
    block2_kwargs["v3_sqrt_100"] = uniswap_tick_to_sqrt_price_x96(1_558) + 10**23
    block2_kwargs["ekubo_tick"] = -154_471

    c1_liq = block1_kwargs["v4_liq"]
    e8_liq = block1_kwargs["v4_2_liq"]
    v3_100_liq = block1_kwargs["v3_liq_100"]
    ekubo_liq = block1_kwargs["ekubo_liq"]

    # Real ABI-encoded synthetic on-chain tick tables across all 5 Ethereum Mainnet venues.
    tick_table: dict[str, dict[int, tuple[int, int]]] = {
        "univ3_100": {
            1_557: (0, 0),
            1_558: (0, 0),
            1_559: (v3_100_liq, -v3_100_liq),
            1_560: (0, 0),
            1_561: (0, 0),
        },
        "univ3_500": {1_540: (0, 0), 1_550: (0, 0), 1_560: (0, 0)},
        "univ4_eth_reth_c1acf514": {
            -1_435: (c1_liq, c1_liq),
            -1_640: (0, 0),
            -1_845: (0, 0),
        },
        "univ4_eth_reth_e8cd99d0": {
            -1_530: (e8_liq, e8_liq),
            -1_540: (0, 0),
            -1_550: (0, 0),
        },
        EKUBO_ETH_RETH_VENUE: {
            -154_000: (0, 0),
            -155_000: (ekubo_liq, 0),
            -156_000: (ekubo_liq, ekubo_liq),
            -157_000: (0, 0),
        },
    }

    # 1. Default --read-adjacent-ticks (True) with --adjacent-tick-steps 3 over 2 blocks:
    #    ZERO extra RPC requests: 1 chainId + 2 * (poll_head + eth_call + eth_getLogs) = 7 calls!
    out_on = tmp_path / "shadow_multitick_on"
    node_on = FakeLiveNode(
        out_on,
        heads=[_header(b1, 100_000_000), _header(b2, 100_000_000)],
        multicall_over={b1 - 1: block1_kwargs, b2 - 1: block2_kwargs},
        tick_liquidity_by_venue=tick_table,
        max_requests=20,
    )
    rc_on = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(out_on),
            "--rpc-url",
            RPC_URL,
            "--max-blocks",
            "2",
            "--max-requests",
            "20",
            "--min-interval-ms",
            "0",
            "--adjacent-tick-steps",
            "3",
        ],
        http_post=node_on,
        clock=lambda: 1_798_044_443_000,
    )
    assert rc_on == 0
    on_disk = strict_json_loads((out_on / REPORT_NAME).read_bytes())
    assert isinstance(on_disk, dict)
    assert on_disk["fault"] is None
    assert on_disk["execution_eligible"] is False
    assert on_disk["release_permitted"] is False
    # Exact 7 JSON-RPC requests (0 extra RPC calls vs single-tick mode!).
    assert on_disk["requests_used"] == 7
    # Every eth_call packed 18 base + 13 tick subcalls = 31 subcalls in ONE aggregate3!
    assert node_on.multicall_subcall_counts == [TOTAL_SUBCALLS + 13, TOTAL_SUBCALLS + 13]
    assert on_disk["config"]["read_adjacent_ticks"] is True
    assert on_disk["config"]["adjacent_tick_steps"] == 3

    # Block 1: all 5 venues match initial anchors -> 5 venues, 15 ticks loaded!
    blk1 = on_disk["blocks"][0]
    assert len(blk1["multitick_depth_loaded_venues"]) == 5
    assert blk1["multitick_ticks_loaded"] == 15
    assert [d["tick"] for d in blk1["multitick_deltas_by_venue"]["univ3_100"]] == [
        1_557,
        1_558,
        1_559,
    ]
    assert [d["tick"] for d in blk1["multitick_deltas_by_venue"][EKUBO_ETH_RETH_VENUE]] == [
        -156_000,
        -155_000,
        -154_000,
    ]

    # Block 2: probed from block 1 anchors (1556 -> [1557, 1558, 1559];
    # -153471 -> [-154k, -155k, -156k]).
    # Live ticks shifted to 1558 (live_bound=1559 -> trims 1557, 1558, keeps [1559]!) and
    # -154471 (live_bound=-155000 -> trims -154000, keeps [-156000, -155000]!).
    blk2 = on_disk["blocks"][1]
    assert len(blk2["multitick_depth_loaded_venues"]) == 5
    assert [d["tick"] for d in blk2["multitick_deltas_by_venue"]["univ3_100"]] == [1_559]
    assert [d["tick"] for d in blk2["multitick_deltas_by_venue"][EKUBO_ETH_RETH_VENUE]] == [
        -156_000,
        -155_000,
    ]
    assert blk2["multitick_ticks_loaded"] == 1 + 3 + 3 + 3 + 2 == 12

    summary = on_disk["summary"]
    assert len(summary["multitick_depth_loaded_venues"]) == 5
    assert summary["multitick_ticks_loaded"] == 27
    assert summary["multitick_blocks_with_depth"] == 2
    assert set(summary["multitick_deltas_by_venue"].keys()) == set(
        blk2["multitick_deltas_by_venue"].keys()
    )
    body_on = {k: v for k, v in on_disk.items() if k != "report_sha256"}
    assert on_disk["report_sha256"] == sha256_hex(canonical_json(body_on))

    # 2. --no-read-adjacent-ticks disables adjacent tick subcalls (only 18 base subcalls).
    out_off = tmp_path / "shadow_multitick_off"
    node_off = FakeLiveNode(
        out_off,
        heads=[_header(b1, 100_000_000)],
        multicall_over={b1 - 1: block1_kwargs},
        tick_liquidity_by_venue=tick_table,
        max_requests=10,
    )
    rc_off = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(out_off),
            "--rpc-url",
            RPC_URL,
            "--max-blocks",
            "1",
            "--max-requests",
            "10",
            "--min-interval-ms",
            "0",
            "--no-read-adjacent-ticks",
        ],
        http_post=node_off,
        clock=lambda: 1_798_044_443_000,
    )
    assert rc_off == 0
    assert node_off.multicall_subcall_counts == [TOTAL_SUBCALLS]
    off_disk = strict_json_loads((out_off / REPORT_NAME).read_bytes())
    assert isinstance(off_disk, dict)
    assert off_disk["config"]["read_adjacent_ticks"] is False
    assert off_disk["blocks"][0]["multitick_depth_loaded_venues"] == []
    assert off_disk["blocks"][0]["multitick_ticks_loaded"] == 0
    assert off_disk["blocks"][0]["multitick_deltas_by_venue"] == {}
    assert off_disk["summary"]["multitick_ticks_loaded"] == 0

    # 3. Direct build_block_subcalls / parse_multicall_state with tick_probe_plan & bad steps guard.
    base_state = parse_multicall_state(b1 - 1, _build_multicall_returns(b1 - 1, **block1_kwargs))
    probe_plan = build_adjacent_tick_probe_plan(
        extract_anchor_ticks_from_pools(base_state["pools"]), steps_per_venue=2
    )
    packed_calls = build_block_subcalls(tick_probe_plan=probe_plan)
    assert len(packed_calls) == TOTAL_SUBCALLS + len(probe_plan.subcalls) == 18 + 9

    bad_steps_dir = tmp_path / "bad_tick_steps"
    rc_bad = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(bad_steps_dir),
            "--rpc-url",
            RPC_URL,
            "--adjacent-tick-steps",
            "9",
        ],
        http_post=node_off,
        clock=lambda: 1_798_044_443_000,
    )
    assert rc_bad == 2
    assert not bad_steps_dir.exists()


# --------------------------------------------------------------------------- Rust split routing

_RUST_SPLIT_REQUEST_KEYS = frozenset(
    {
        "exchange_rate_wad",
        "base_fee_wei",
        "pools",
        "probe_sizes_reth_wei",
        "incremental_leg_gas",
        "max_legs",
        "grid_chunks",
        "max_tick_steps",
        "tick_deltas_by_venue",
    }
)
# Mirrors the Rust `ClDepthPoolInput` `#[serde(deny_unknown_fields)]` struct field-for-field.
_RUST_POOL_INPUT_KEYS = frozenset(
    {
        "venue",
        "usable",
        "orientation",
        "protocol",
        "tick",
        "tick_spacing",
        "liquidity",
        "sqrt_price_x96",
        "fee_pips",
        "fixed_sqrt_ratio_x128",
        "sqrt_ratio_raw",
        "fee_u64",
        "ekubo_state_word_hex",
        "pool_id",
    }
)
SPLIT_BASE_FEE = 100_000_000  # 0.1 Gwei


def _assert_no_float_values(obj: object) -> None:
    assert not isinstance(obj, float), f"float leaked: {obj!r}"
    if isinstance(obj, dict):
        for val in obj.values():
            _assert_no_float_values(val)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _assert_no_float_values(item)


def _plan_to_decoded_dict(plan: MultiVenueSplitPlan) -> dict[str, Any]:
    """Return the exact decoded-int dict schema `FastpathBridge.optimize_cl_split` produces."""
    return {
        "total_reth_out_wei": plan.total_reth_out_wei,
        "total_eth_in_wei": plan.total_eth_in_wei,
        "total_extra_gas_wei": plan.total_extra_gas_wei,
        "total_all_in_cost_wei": plan.total_all_in_cost_wei,
        "effective_cost_wad": plan.effective_cost_wad,
        "spread_bps": plan.spread_bps,
        "legs": [
            {
                "venue": leg.venue,
                "protocol": leg.protocol,
                "reth_out_wei": leg.reth_out_wei,
                "eth_in_wei": leg.eth_in_wei,
                "effective_cost_wad": leg.effective_cost_wad,
                "marginal_gas_wei": leg.marginal_gas_wei,
                "ticks_crossed": leg.ticks_crossed,
            }
            for leg in plan.legs
        ],
        "best_single_venue": plan.best_single_venue,
        "best_single_all_in_cost_wei": plan.best_single_all_in_cost_wei,
        "savings_vs_best_single_wei": plan.savings_vs_best_single_wei,
        "is_split": plan.is_split,
        "feasible": plan.feasible,
        "reasons": list(plan.reasons),
        "execution_eligible": False,
        "release_permitted": False,
    }


class _PythonSplitBridge:
    """Pure-Python `optimize_cl_split` stand-in enforcing the strict Rust request schema.

    An optional ``mutate`` hook drifts the decoded response to prove mismatch detection.
    """

    def __init__(self, mutate: Any = None, *, raise_exc: Exception | None = None) -> None:
        self.requests: list[dict[str, Any]] = []
        self._mutate = mutate
        self._raise_exc = raise_exc

    def optimize_cl_split(self, request: Any) -> dict[str, Any]:
        assert set(request) <= _RUST_SPLIT_REQUEST_KEYS
        for pool in request["pools"]:
            assert set(pool) <= _RUST_POOL_INPUT_KEYS
            assert all(value is not None for value in pool.values())
        _assert_no_float_values(request)
        self.requests.append(dict(request))
        if self._raise_exc is not None:
            raise self._raise_exc
        raw_deltas = request.get("tick_deltas_by_venue")
        deltas = (
            None
            if raw_deltas is None
            else {
                venue: tuple(
                    TickLiquidityDelta(entry["tick"], int(entry["liquidity_net"]))
                    for entry in entries
                )
                for venue, entries in raw_deltas.items()
            }
        )
        ladder = build_multivenue_split_ladder(
            request["pools"],
            request["exchange_rate_wad"],
            request["base_fee_wei"],
            probe_sizes_reth_wei=tuple(request["probe_sizes_reth_wei"]),
            incremental_leg_gas=request["incremental_leg_gas"],
            max_legs=request.get("max_legs", 3),
            tick_deltas_by_venue=deltas,
            grid_chunks=request.get("grid_chunks", 20),
            max_tick_steps=request.get("max_tick_steps", 64),
        )
        response: dict[str, Any] = {
            "exchange_rate_wad": request["exchange_rate_wad"],
            "base_fee_wei": request["base_fee_wei"],
            "ladder": [_plan_to_decoded_dict(plan) for plan in ladder],
            "execution_eligible": False,
            "release_permitted": False,
        }
        if self._mutate is not None:
            self._mutate(response)
        return response


def _try_split_bridge(*, require_reth_burn: bool = False) -> FastpathBridge | None:
    try:
        bridge = FastpathBridge()
    except FastpathUnavailableError:
        return None
    if getattr(bridge._cdll, "oasis_optimize_cl_split_json", None) is None:
        return None
    if require_reth_burn and getattr(bridge._cdll, "oasis_evaluate_reth_burn_json", None) is None:
        return None
    return bridge


def _split_obs_26694373(*, base_fee_wei: int = SPLIT_BASE_FEE) -> BlockObservation:
    ret_5 = _build_multicall_returns(26_694_372, **_block_26694373_multicall_kwargs(v4_c1_ok=True))
    state_5 = parse_multicall_state(26_694_372, ret_5)
    return BlockObservation(
        block_number=26_694_373,
        block_hash=_bhash(94373),
        timestamp=1_798_044_443,
        base_fee_wei=base_fee_wei,
        exchange_rate_wad=state_5["exchange_rate_wad"],
        reth_total_collateral_wei=10**17,
        best_dex_effective_cost_wad=state_5["best_dex_effective_cost_wad"],
        best_dex_liquidity=state_5["best_dex_liquidity"],
        observed_burns=(),
        best_dex_venue=state_5["best_dex_venue"],
        pricing_block_number=26_694_372,
        pools=tuple(state_5["pools"]),
    )


def _split_tick_deltas_5_venue() -> dict[str, tuple[TickLiquidityDelta, ...]]:
    """Adjacent initialized ticks across all 5 venues (same shape as live --read-adjacent-ticks)."""
    kw = _block_26694373_multicall_kwargs(v4_c1_ok=True)
    return {
        "univ3_100": (
            TickLiquidityDelta(1_557, 0),
            TickLiquidityDelta(1_558, 0),
            TickLiquidityDelta(1_559, -kw["v3_liq_100"]),
        ),
        "univ3_500": (
            TickLiquidityDelta(1_540, 0),
            TickLiquidityDelta(1_550, 0),
            TickLiquidityDelta(1_560, 0),
        ),
        "univ4_eth_reth_c1acf514": (
            TickLiquidityDelta(-1_845, 0),
            TickLiquidityDelta(-1_640, 0),
            TickLiquidityDelta(-1_435, kw["v4_liq"]),
        ),
        "univ4_eth_reth_e8cd99d0": (
            TickLiquidityDelta(-1_550, 0),
            TickLiquidityDelta(-1_540, 0),
            TickLiquidityDelta(-1_530, kw["v4_2_liq"]),
        ),
        EKUBO_ETH_RETH_VENUE: (
            TickLiquidityDelta(-156_000, kw["ekubo_liq"]),
            TickLiquidityDelta(-155_000, 0),
            TickLiquidityDelta(-154_000, 0),
        ),
    }


def _split_eval(obs: BlockObservation, **kwargs: Any) -> Any:
    return evaluate_live_block(
        obs,
        VirtualInventoryLedger(),
        InventoryRiskPolicy(max_inventory_eth_wei=5 * 10**18, max_basis_stress_bps=200),
        _default_win_model(),
        **kwargs,
    )


def _assert_split_telemetry_is_pure_int(record: dict[str, Any]) -> None:
    for key in (
        "split_extra_leg_gas",
        "rust_split_evaluated_count",
        "rust_split_batched_calls",
        "rust_split_parity_mismatches",
    ):
        assert type(record[key]) is int, key
    for key in (
        "rust_split_mean_latency_us",
        "rust_split_max_latency_us",
        "python_split_mean_latency_us",
        "rust_split_speedup_bps",
    ):
        assert record[key] is None or type(record[key]) is int, key
    assert record["rust_split_mode"] in RUST_SPLIT_MODES
    _assert_no_float_values(record)


def test_split_extra_leg_gas_default_calibration_and_override_propagation() -> None:
    """Wave 13 Aleph Osaka 48,500-gas calibration is the default and overrides propagate."""
    assert DEFAULT_SHADOW_SPLIT_EXTRA_LEG_GAS == 48_500
    assert LEGACY_SHADOW_SPLIT_EXTRA_LEG_GAS == 55_000
    assert RethShadowConfig().split_extra_leg_gas == 48_500
    assert RethShadowConfig().rust_split_mode == "off"
    assert RethShadowConfig().to_dict()["execution_eligible"] is False

    obs = _split_obs_26694373()
    sizes = tuple(sorted({*(10**17, 10**18, 2 * 10**18, 5 * 10**18, 20 * 10**18)}))

    ev_default = _split_eval(obs)
    assert ev_default.split_extra_leg_gas == 48_500
    assert ev_default.rust_split_mode == "off"
    assert ev_default.python_split_latency_ns is not None
    assert ev_default.rust_split_latency_ns is None
    expected_default = build_multivenue_split_ladder(
        obs.pools,
        obs.exchange_rate_wad,
        obs.base_fee_wei,
        probe_sizes_reth_wei=sizes,
        incremental_leg_gas=48_500,
    )
    assert ev_default.split_routing_ladder == expected_default
    split_plans = [p for p in ev_default.split_routing_ladder if p.feasible and p.is_split]
    assert split_plans
    for plan in split_plans:
        assert plan.total_extra_gas_wei == (len(plan.legs) - 1) * 48_500 * SPLIT_BASE_FEE

    # Explicit override and the legacy incremental_leg_gas alias both propagate exactly.
    ev_55k = _split_eval(obs, split_extra_leg_gas=55_000)
    ev_alias = _split_eval(obs, incremental_leg_gas=55_000)
    expected_55k = build_multivenue_split_ladder(
        obs.pools,
        obs.exchange_rate_wad,
        obs.base_fee_wei,
        probe_sizes_reth_wei=sizes,
        incremental_leg_gas=55_000,
    )
    assert ev_55k.split_extra_leg_gas == ev_alias.split_extra_leg_gas == 55_000
    assert ev_55k.split_routing_ladder == ev_alias.split_routing_ladder == expected_55k
    assert ev_55k.split_routing_ladder != ev_default.split_routing_ladder
    assert _split_eval(obs, split_extra_leg_gas=0).split_extra_leg_gas == 0

    with pytest.raises(ValueError, match="conflicting"):
        _split_eval(obs, split_extra_leg_gas=48_500, incremental_leg_gas=55_000)
    with pytest.raises(TypeError, match="split_extra_leg_gas"):
        _split_eval(obs, split_extra_leg_gas=True)
    with pytest.raises(ValueError, match="split_extra_leg_gas"):
        _split_eval(obs, split_extra_leg_gas=-1)
    with pytest.raises(TypeError, match="split_extra_leg_gas"):
        RethShadowConfig(split_extra_leg_gas=48_500.0)  # type: ignore[arg-type]

    record = ev_default.to_dict()
    assert record["split_extra_leg_gas"] == 48_500
    assert record["rust_split_mode"] == "off"
    assert record["rust_split_evaluated_count"] == 0
    assert record["rust_split_mean_latency_us"] is None
    assert type(record["python_split_mean_latency_us"]) is int
    _assert_split_telemetry_is_pure_int(record)
    assert ev_default.compact_summary_dict()["split_extra_leg_gas"] == 48_500

    summary = summarize_shadow_evaluations(
        [ev_default, ev_55k], start_ledger=VirtualInventoryLedger(), end_ledger=ev_55k.ledger_after
    )
    assert summary["split_extra_leg_gas"] == 55_000  # latest block when not supplied
    assert summary["rust_split_mode"] == "off"
    assert summary["python_split_calls"] == 2
    assert type(summary["python_split_mean_latency_us"]) is int
    assert summary["rust_split_mean_latency_us"] is None
    assert summary["rust_split_speedup_bps"] is None
    _assert_split_telemetry_is_pure_int(summary)
    explicit = summarize_shadow_evaluations(
        [],
        start_ledger=VirtualInventoryLedger(),
        end_ledger=VirtualInventoryLedger(),
        split_extra_leg_gas=48_500,
        rust_split_mode="parity",
    )
    assert explicit["split_extra_leg_gas"] == 48_500
    assert explicit["rust_split_mode"] == "parity"
    assert explicit["rust_split_evaluated_count"] == 0


def test_rust_split_config_mode_resolution_and_fail_closed_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve = RethShadowConfig.from_flags
    assert resolve(use_rust_kernel=True, enable_split_routing=True).rust_split_mode == "parity"
    assert resolve(use_rust_kernel=False, enable_split_routing=True).rust_split_mode == "off"
    assert resolve(use_rust_kernel=True, enable_split_routing=False).rust_split_mode == "off"
    for mode in RUST_SPLIT_MODES:
        cfg = resolve(use_rust_kernel=True, enable_split_routing=True, rust_split_mode=mode)
        assert cfg.rust_split_mode == mode
    assert (
        resolve(
            use_rust_kernel=False, enable_split_routing=True, rust_split_mode="off"
        ).rust_split_mode
        == "off"
    )
    for mode in ("parity", "primary"):
        with pytest.raises(ValueError, match="use-rust-kernel"):
            resolve(use_rust_kernel=False, enable_split_routing=True, rust_split_mode=mode)
        with pytest.raises(ValueError, match="enable_split_routing"):
            resolve(use_rust_kernel=True, enable_split_routing=False, rust_split_mode=mode)
    with pytest.raises(ValueError, match="rust_split_mode"):
        resolve(use_rust_kernel=True, enable_split_routing=True, rust_split_mode="fast")
    with pytest.raises(ValueError, match="rust_split_mode"):
        parse_rust_split_mode("PARITY")
    with pytest.raises(TypeError, match="use_rust_kernel"):
        resolve(use_rust_kernel=1, enable_split_routing=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="shadow-only"):
        RethShadowConfig(execution_eligible=True)

    obs = _split_obs_26694373()
    with pytest.raises(ValueError, match="enable_split_routing"):
        _split_eval(
            obs,
            enable_split_routing=False,
            rust_split_mode="parity",
            rust_split_bridge=_PythonSplitBridge(),
        )
    with pytest.raises(ValueError, match="rust_split_mode"):
        _split_eval(obs, rust_split_mode="turbo")
    with pytest.raises(TypeError, match="optimize_cl_split"):
        _split_eval(obs, rust_split_mode="parity", rust_split_bridge=object())

    # Fail closed when no split bridge is injected and the native library cannot load.
    def _raise_unavailable(*_args: Any, **_kwargs: Any) -> Any:
        raise FastpathUnavailableError("native library missing in test")

    monkeypatch.setattr(
        "oasis_agent.fastpath.reth_shadow_monitor.FastpathBridge", _raise_unavailable
    )
    for mode in ("parity", "primary"):
        with pytest.raises(FastpathUnavailableError):
            _split_eval(obs, rust_split_mode=mode)
    # "off" never touches the native library.
    assert _split_eval(obs, rust_split_mode="off").rust_split_mode == "off"


def test_build_rust_cl_split_request_projects_strict_schema() -> None:
    obs = _split_obs_26694373()
    deltas = _split_tick_deltas_5_venue()
    request = build_rust_cl_split_request(
        obs.pools,
        obs.exchange_rate_wad,
        obs.base_fee_wei,
        probe_sizes_reth_wei=(10**17, 5 * 10**18),
        incremental_leg_gas=48_500,
        tick_deltas_by_venue=deltas,
    )
    assert set(request) == _RUST_SPLIT_REQUEST_KEYS
    assert request["incremental_leg_gas"] == 48_500
    assert request["probe_sizes_reth_wei"] == [10**17, 5 * 10**18]
    assert len(request["pools"]) == len(obs.pools) == 5
    for projected, original in zip(request["pools"], obs.pools, strict=True):
        assert set(projected) <= _RUST_POOL_INPUT_KEYS
        assert "address" not in projected and "status" not in projected
        assert projected["usable"] is original["usable"]
        for key, value in projected.items():
            assert original.get(key) == value
    assert request["tick_deltas_by_venue"]["univ3_100"][2] == {
        "tick": 1_559,
        "liquidity_net": str(-_block_26694373_multicall_kwargs()["v3_liq_100"]),
    }
    _assert_no_float_values(request)
    no_deltas = build_rust_cl_split_request(
        obs.pools,
        obs.exchange_rate_wad,
        obs.base_fee_wei,
        probe_sizes_reth_wei=(10**17,),
        incremental_leg_gas=0,
    )
    assert "tick_deltas_by_venue" not in no_deltas

    with pytest.raises(TypeError, match="usable"):
        build_rust_cl_split_request(
            [{"venue": "univ3_100", "usable": 1}],
            obs.exchange_rate_wad,
            0,
            probe_sizes_reth_wei=(1,),
            incremental_leg_gas=0,
        )
    with pytest.raises(TypeError, match="incremental_leg_gas"):
        build_rust_cl_split_request(
            obs.pools,
            obs.exchange_rate_wad,
            0,
            probe_sizes_reth_wei=(1,),
            incremental_leg_gas=1.0,  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="non-empty"):
        build_rust_cl_split_request(
            obs.pools, obs.exchange_rate_wad, 0, probe_sizes_reth_wei=(), incremental_leg_gas=0
        )
    with pytest.raises(TypeError, match="TickLiquidityDelta"):
        build_rust_cl_split_request(
            obs.pools,
            obs.exchange_rate_wad,
            0,
            probe_sizes_reth_wei=(1,),
            incremental_leg_gas=0,
            tick_deltas_by_venue={"univ3_100": [(1_557, 0)]},  # type: ignore[list-item]
        )


def test_rust_split_parity_mode_zero_mismatch_and_one_wei_drift_detection() -> None:
    """Parity mode keeps the Python ladder, cross-checks Rust, and flags any 1-wei drift."""
    obs = _split_obs_26694373()
    deltas = _split_tick_deltas_5_venue()
    ev_python = _split_eval(obs, tick_deltas_by_venue=deltas)

    exact = _PythonSplitBridge()
    ev_parity = _split_eval(
        obs, tick_deltas_by_venue=deltas, rust_split_mode="parity", rust_split_bridge=exact
    )
    assert len(exact.requests) == 1
    assert exact.requests[0]["incremental_leg_gas"] == 48_500
    assert exact.requests[0]["base_fee_wei"] == obs.base_fee_wei
    assert exact.requests[0]["exchange_rate_wad"] == obs.exchange_rate_wad
    assert set(exact.requests[0]["tick_deltas_by_venue"]) == set(deltas)
    assert ev_parity.rust_split_mode == "parity"
    assert ev_parity.split_routing_ladder == ev_python.split_routing_ladder
    assert ev_parity.rust_split_evaluated_count == len(ev_python.split_routing_ladder) == 5
    assert ev_parity.rust_split_parity_mismatches == 0
    assert ev_parity.rust_split_parity_diffs == ()
    assert type(ev_parity.rust_split_latency_ns) is int
    assert type(ev_parity.python_split_latency_ns) is int
    assert ev_parity.rust_split_speedup_bps == _expected_speedup_bps(ev_parity)
    record = ev_parity.to_dict()
    _assert_split_telemetry_is_pure_int(record)
    assert record["rust_split_mean_latency_us"] == ev_parity.rust_split_latency_ns // 1_000
    assert record["rust_split_max_latency_us"] == record["rust_split_mean_latency_us"]
    compact = ev_parity.compact_summary_dict()
    assert compact["rust_split_evals"] == 5
    assert compact["rust_split_mismatches"] == 0

    # 1-wei drift in a plan total.
    def _drift_total(resp: dict[str, Any]) -> None:
        resp["ladder"][3]["total_eth_in_wei"] += 1

    ev_drift = _split_eval(
        obs,
        tick_deltas_by_venue=deltas,
        rust_split_mode="parity",
        rust_split_bridge=_PythonSplitBridge(_drift_total),
    )
    assert ev_drift.rust_split_parity_mismatches == 1
    assert ev_drift.rust_split_parity_diffs == ("ladder[3].total_eth_in_wei",)
    assert ev_drift.split_routing_ladder == ev_python.split_routing_ladder  # Python stays primary

    # 1-wei drift inside a leg plus bool->int type drift on another plan.
    def _drift_leg_and_type(resp: dict[str, Any]) -> None:
        resp["ladder"][4]["legs"][0]["eth_in_wei"] -= 1
        resp["ladder"][0]["feasible"] = int(resp["ladder"][0]["feasible"])

    ev_leg = _split_eval(
        obs,
        tick_deltas_by_venue=deltas,
        rust_split_mode="parity",
        rust_split_bridge=_PythonSplitBridge(_drift_leg_and_type),
    )
    assert ev_leg.rust_split_parity_mismatches == 2
    assert "ladder[4].legs[0].eth_in_wei" in ev_leg.rust_split_parity_diffs
    assert "ladder[0].feasible" in ev_leg.rust_split_parity_diffs

    # Dropped plan / unsafe flags / Rust rejection are all counted divergences.
    ev_short = _split_eval(
        obs,
        rust_split_mode="parity",
        rust_split_bridge=_PythonSplitBridge(lambda resp: resp["ladder"].pop()),
    )
    assert ev_short.rust_split_parity_mismatches == 1
    assert "ladder.length" in ev_short.rust_split_parity_diffs
    ev_unsafe = _split_eval(
        obs,
        rust_split_mode="parity",
        rust_split_bridge=_PythonSplitBridge(
            lambda resp: resp.__setitem__("execution_eligible", True)
        ),
    )
    assert ev_unsafe.rust_split_parity_mismatches == 5
    ev_error = _split_eval(
        obs,
        tick_deltas_by_venue=deltas,
        rust_split_mode="parity",
        rust_split_bridge=_PythonSplitBridge(raise_exc=FastpathCallError("boom")),
    )
    assert ev_error.rust_split_parity_mismatches == 5
    assert ev_error.rust_split_parity_diffs == ("rust_error:FastpathCallError: boom",)
    assert ev_error.split_routing_ladder == ev_python.split_routing_ladder

    summary = summarize_shadow_evaluations(
        [ev_parity, ev_drift, ev_leg],
        start_ledger=VirtualInventoryLedger(),
        end_ledger=ev_leg.ledger_after,
    )
    assert summary["rust_split_mode"] == "parity"
    assert summary["rust_split_evaluated_count"] == 15
    assert summary["rust_split_parity_mismatches"] == 3
    assert summary["rust_split_calls"] == summary["python_split_calls"] == 3
    rust_ns = sum(ev.rust_split_latency_ns for ev in (ev_parity, ev_drift, ev_leg))
    py_ns = sum(ev.python_split_latency_ns for ev in (ev_parity, ev_drift, ev_leg))
    assert summary["rust_split_mean_latency_us"] == rust_ns // 3 // 1_000
    assert summary["python_split_mean_latency_us"] == py_ns // 3 // 1_000
    assert summary["rust_split_speedup_bps"] == py_ns * 10_000 // rust_ns
    _assert_split_telemetry_is_pure_int(summary)

    # Direct diff helper is strict on types and values.
    response = _PythonSplitBridge().optimize_cl_split(
        build_rust_cl_split_request(
            obs.pools,
            obs.exchange_rate_wad,
            obs.base_fee_wei,
            probe_sizes_reth_wei=(10**17, 5 * 10**18, 20 * 10**18),
            incremental_leg_gas=48_500,
        )
    )
    py_ladder = build_multivenue_split_ladder(
        obs.pools,
        obs.exchange_rate_wad,
        obs.base_fee_wei,
        probe_sizes_reth_wei=(10**17, 5 * 10**18, 20 * 10**18),
        incremental_leg_gas=48_500,
    )
    assert diff_rust_split_ladder(response, py_ladder) == (0, ())
    response["ladder"][1]["spread_bps"] = str(response["ladder"][1]["spread_bps"])
    assert diff_rust_split_ladder(response, py_ladder) == (1, ("ladder[1].spread_bps",))
    assert diff_rust_split_ladder(["bad"], py_ladder)[0] == 3


def _expected_speedup_bps(ev: Any) -> int | None:
    if not ev.python_split_latency_ns or not ev.rust_split_latency_ns:
        return None
    return int(ev.python_split_latency_ns * 10_000 // ev.rust_split_latency_ns)


def test_rust_split_primary_mode_identical_ladder_and_summary_metrics() -> None:
    """Primary mode builds the ladder from Rust output with identical downstream metrics."""
    obs = _split_obs_26694373()
    deltas = _split_tick_deltas_5_venue()
    probe = 25 * 10**18  # adds a 6th multi-tick 25 rETH rung to the ladder
    ev_python = _split_eval(obs, tick_deltas_by_venue=deltas, probe_size_reth_wei=probe)
    ev_primary = _split_eval(
        obs,
        tick_deltas_by_venue=deltas,
        probe_size_reth_wei=probe,
        rust_split_mode="primary",
        rust_split_bridge=_PythonSplitBridge(),
    )
    assert ev_primary.rust_split_mode == "primary"
    assert len(ev_primary.split_routing_ladder) == 6
    assert ev_primary.split_routing_ladder == ev_python.split_routing_ladder
    assert ev_primary.python_split_latency_ns is None  # Python optimizer skipped
    assert type(ev_primary.rust_split_latency_ns) is int
    assert ev_primary.rust_split_speedup_bps is None
    assert ev_primary.rust_split_evaluated_count == 6
    assert ev_primary.rust_split_parity_mismatches == 0
    assert ev_primary.split_beats_single_blocks == ev_python.split_beats_single_blocks == 1
    assert ev_primary.split_rescued_unfillable_count == ev_python.split_rescued_unfillable_count
    py_record = ev_python.to_dict()
    primary_record = ev_primary.to_dict()
    assert primary_record["split_routing_ladder"] == py_record["split_routing_ladder"]
    _assert_split_telemetry_is_pure_int(primary_record)

    def _summ(ev: Any) -> dict[str, Any]:
        return summarize_shadow_evaluations(
            [ev], start_ledger=VirtualInventoryLedger(), end_ledger=ev.ledger_after
        )

    py_summary, primary_summary = _summ(ev_python), _summ(ev_primary)
    for key in (
        "split_beats_single_blocks",
        "split_max_savings_vs_single_wei",
        "split_rescued_unfillable_count",
    ):
        assert primary_summary[key] == py_summary[key]
    assert int(primary_summary["split_max_savings_vs_single_wei"]) > 0
    assert primary_summary["rust_split_mode"] == "primary"
    assert primary_summary["python_split_mean_latency_us"] is None
    assert type(primary_summary["rust_split_mean_latency_us"]) is int

    # Primary fails closed on any malformed, unsafe, inconsistent, or misordered Rust output.
    def _bad(mutate: Any) -> None:
        with pytest.raises(ValueError):
            _split_eval(
                obs, rust_split_mode="primary", rust_split_bridge=_PythonSplitBridge(mutate)
            )

    _bad(lambda resp: resp["ladder"][3].__setitem__("execution_eligible", True))
    _bad(lambda resp: resp["ladder"].pop())
    _bad(lambda resp: resp["ladder"].reverse())
    _bad(lambda resp: resp["ladder"][3].__setitem__("total_eth_in_wei", True))
    _bad(lambda resp: resp["ladder"][3]["legs"][0].__setitem__("eth_in_wei", 1))
    _bad(lambda resp: resp.__setitem__("release_permitted", True))
    with pytest.raises(FastpathCallError):
        _split_eval(
            obs,
            rust_split_mode="primary",
            rust_split_bridge=_PythonSplitBridge(raise_exc=FastpathCallError("boom")),
        )

    # Preflight accepts a healthy bridge and rejects broken ones fail-closed.
    preflight_rust_split_bridge(_PythonSplitBridge())
    with pytest.raises(FastpathCallError):
        preflight_rust_split_bridge(_PythonSplitBridge(raise_exc=FastpathCallError("no export")))
    with pytest.raises(FastpathCallError, match="malformed"):
        preflight_rust_split_bridge(_PythonSplitBridge(lambda resp: resp["ladder"].clear()))


def test_rust_split_real_bridge_zero_wei_parity_5_venue_adjacent_ticks() -> None:
    """Compiled Rust optimizer: 0-wei parity on block 26,694,373 5-venue + adjacent ticks."""
    bridge = _try_split_bridge()
    if bridge is None:
        pytest.skip("liboasis_core with oasis_optimize_cl_split_json not built")
    preflight_rust_split_bridge(bridge)
    deltas = _split_tick_deltas_5_venue()
    for base_fee in (SPLIT_BASE_FEE, 450_000_000, 3_000_000_000):
        obs = _split_obs_26694373(base_fee_wei=base_fee)
        for leg_gas in (48_500, 55_000, 0):
            for tick_deltas in (deltas, None):
                kwargs: dict[str, Any] = {
                    "tick_deltas_by_venue": tick_deltas,
                    "split_extra_leg_gas": leg_gas,
                    "probe_size_reth_wei": 25 * 10**18,
                }
                ev_parity = _split_eval(
                    obs, rust_split_mode="parity", rust_split_bridge=bridge, **kwargs
                )
                assert ev_parity.rust_split_parity_diffs == ()
                assert ev_parity.rust_split_parity_mismatches == 0
                assert ev_parity.rust_split_evaluated_count == 6
                ev_primary = _split_eval(
                    obs, rust_split_mode="primary", rust_split_bridge=bridge, **kwargs
                )
                assert ev_primary.split_routing_ladder == ev_parity.split_routing_ladder
                assert ev_primary.split_beats_single_blocks == ev_parity.split_beats_single_blocks

    # Bridge fallback: use_rust_kernel's FastpathBridge also serves optimize_cl_split.
    obs = _split_obs_26694373()
    ev_fallback = _split_eval(
        obs,
        tick_deltas_by_venue=deltas,
        use_rust_kernel=True,
        rust_bridge=bridge,
        rust_split_mode="parity",
    )
    assert ev_fallback.rust_split_parity_mismatches == 0
    assert ev_fallback.rust_split_speedup_bps == _expected_speedup_bps(ev_fallback)
    assert type(ev_fallback.rust_split_speedup_bps) is int
    assert ev_fallback.rust_split_speedup_bps > 0
    _assert_split_telemetry_is_pure_int(ev_fallback.to_dict())

    # Rust multi-tick traversal is exercised (ticks crossed on at least one rung).
    sizes = (10**17, 5 * 10**18, 20 * 10**18, 25 * 10**18)
    response = bridge.optimize_cl_split(
        build_rust_cl_split_request(
            obs.pools,
            obs.exchange_rate_wad,
            obs.base_fee_wei,
            probe_sizes_reth_wei=sizes,
            incremental_leg_gas=48_500,
            tick_deltas_by_venue=deltas,
        )
    )
    rust_ladder = rust_split_ladder_from_response(response, sizes)
    py_ladder = build_multivenue_split_ladder(
        obs.pools,
        obs.exchange_rate_wad,
        obs.base_fee_wei,
        probe_sizes_reth_wei=sizes,
        incremental_leg_gas=48_500,
        tick_deltas_by_venue=deltas,
    )
    assert rust_ladder == py_ladder
    assert any(leg.ticks_crossed > 0 for plan in rust_ladder for leg in plan.legs)


def test_cli_split_extra_leg_gas_and_rust_split_mode_parsing(tmp_path: Path) -> None:
    parser = build_arg_parser()
    base = ["--panel", "p.json", "--out-dir", "out"]
    defaults = parser.parse_args(base)
    assert defaults.split_extra_leg_gas == 48_500
    assert type(defaults.split_extra_leg_gas) is int
    assert defaults.rust_split_mode is None
    parsed = parser.parse_args(
        [*base, "--split-extra-leg-gas", "55000", "--rust-split-mode", "primary"]
    )
    assert parsed.split_extra_leg_gas == 55_000
    assert parsed.rust_split_mode == "primary"
    assert parser.parse_args([*base, "--split-extra-leg-gas", "0"]).split_extra_leg_gas == 0
    for bad in ("-1", "1e3", "4.5", "+5", "48_500", " 1", ""):
        with pytest.raises(SystemExit):
            parser.parse_args([*base, "--split-extra-leg-gas", bad])
    with pytest.raises(SystemExit):
        parser.parse_args([*base, "--rust-split-mode", "turbo"])

    # Fail closed before creating the output directory when the mode cannot be honored.
    panel_path = _write_panel(tmp_path)
    node = FakeLiveNode(out_dir=tmp_path / "unused", heads=[_header(1, FEE_HIGH)], max_requests=10)
    for extra in (
        ["--rust-split-mode", "parity"],
        ["--rust-split-mode", "primary"],
        ["--use-rust-kernel", "--no-split-routing", "--rust-split-mode", "parity"],
    ):
        out_dir = tmp_path / ("refused_" + "_".join(extra).replace("-", ""))
        rc = main(
            ["--panel", str(panel_path), "--out-dir", str(out_dir), "--rpc-url", RPC_URL, *extra],
            http_post=node,
            clock=lambda: 1_798_044_443_000,
        )
        assert rc == 2
        assert not out_dir.exists()

    # run_live_shadow refuses a broken split bridge at preflight, before any output or RPC.
    class _NeverCalledBurnBridge:
        def evaluate_reth_burn(self, payload: Any) -> dict[str, Any]:
            raise AssertionError("must not be reached")

    broken_dir = tmp_path / "broken_split_bridge"
    with pytest.raises(FastpathCallError):
        run_live_shadow(
            panel_path,
            broken_dir,
            rpc_url=RPC_URL,
            use_rust_kernel=True,
            rust_bridge=_NeverCalledBurnBridge(),
            rust_split_bridge=_PythonSplitBridge(raise_exc=FastpathCallError("no export")),
            http_post=node,
        )
    assert not broken_dir.exists()
    with pytest.raises(ValueError, match="split_extra_leg_gas"):
        run_live_shadow(panel_path, tmp_path / "neg_gas", rpc_url=RPC_URL, split_extra_leg_gas=-1)
    with pytest.raises(TypeError, match="optimize_cl_split"):
        run_live_shadow(
            panel_path,
            tmp_path / "bad_bridge",
            rpc_url=RPC_URL,
            rust_split_bridge=object(),  # type: ignore[arg-type]
        )


def test_run_live_shadow_cli_rust_split_parity_primary_and_off_end_to_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Live CLI: default parity (0-wei), primary (identical ladder), and explicit off."""
    bridge = _try_split_bridge(require_reth_burn=True)
    if bridge is None:
        pytest.skip("liboasis_core with split + reth-burn exports not built")
    panel_path = _write_panel(tmp_path)
    b1, b2 = 26_694_373, 26_694_374
    kw = _block_26694373_multicall_kwargs(v4_c1_ok=True)
    block2_kwargs = dict(kw)
    block2_kwargs["ekubo_tick"] = -154_471
    tick_table: dict[str, dict[int, tuple[int, int]]] = {
        "univ3_100": {
            1_557: (0, 0),
            1_558: (0, 0),
            1_559: (kw["v3_liq_100"], -kw["v3_liq_100"]),
        },
        "univ3_500": {1_540: (0, 0), 1_550: (0, 0), 1_560: (0, 0)},
        "univ4_eth_reth_c1acf514": {
            -1_435: (kw["v4_liq"], kw["v4_liq"]),
            -1_640: (0, 0),
            -1_845: (0, 0),
        },
        "univ4_eth_reth_e8cd99d0": {
            -1_530: (kw["v4_2_liq"], kw["v4_2_liq"]),
            -1_540: (0, 0),
            -1_550: (0, 0),
        },
        EKUBO_ETH_RETH_VENUE: {
            -154_000: (0, 0),
            -155_000: (kw["ekubo_liq"], 0),
            -156_000: (kw["ekubo_liq"], kw["ekubo_liq"]),
        },
    }

    def _run(name: str, extra: list[str]) -> tuple[dict[str, Any], dict[str, Any]]:
        out_dir = tmp_path / name
        node = FakeLiveNode(
            out_dir,
            heads=[_header(b1, SPLIT_BASE_FEE), _header(b2, SPLIT_BASE_FEE)],
            multicall_over={b1 - 1: kw, b2 - 1: block2_kwargs},
            tick_liquidity_by_venue=tick_table,
            max_requests=20,
        )
        rc = main(
            [
                "--panel",
                str(panel_path),
                "--out-dir",
                str(out_dir),
                "--rpc-url",
                RPC_URL,
                "--max-blocks",
                "2",
                "--max-requests",
                "20",
                "--min-interval-ms",
                "0",
                "--adjacent-tick-steps",
                "3",
                "--use-rust-kernel",
                *extra,
            ],
            http_post=node,
            clock=lambda: 1_798_044_443_000,
            rust_bridge=bridge,
        )
        assert rc == 0
        final = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        on_disk = strict_json_loads((out_dir / REPORT_NAME).read_bytes())
        assert isinstance(on_disk, dict)
        assert on_disk["fault"] is None
        assert on_disk["execution_eligible"] is False
        assert on_disk["release_permitted"] is False
        body = {k: v for k, v in on_disk.items() if k != "report_sha256"}
        assert on_disk["report_sha256"] == sha256_hex(canonical_json(body))
        return on_disk, final

    parity, parity_final = _run("split_parity_default", [])
    assert parity["config"]["rust_split_mode"] == "parity"
    assert parity["config"]["rust_split_mode_requested"] is None
    assert parity["config"]["split_extra_leg_gas"] == 48_500
    assert "rust_split_lib_path" in parity["config"]
    p_sum = parity["summary"]
    assert p_sum["rust_split_mode"] == "parity"
    assert p_sum["split_extra_leg_gas"] == 48_500
    assert p_sum["rust_split_evaluated_count"] == 10
    assert p_sum["rust_split_parity_mismatches"] == 0
    assert p_sum["rust_split_calls"] == p_sum["python_split_calls"] == 2
    assert type(p_sum["rust_split_speedup_bps"]) is int and p_sum["rust_split_speedup_bps"] > 0
    assert p_sum["rust_split_speedup_bps"] == (
        p_sum["python_split_total_latency_ns"] * 10_000 // p_sum["rust_split_total_latency_ns"]
    )
    _assert_split_telemetry_is_pure_int(p_sum)
    for blk in parity["blocks"]:
        assert blk["multitick_ticks_loaded"] > 0
        assert blk["rust_split_parity_mismatches"] == 0
        assert blk["rust_split_parity_diffs"] == []
        _assert_split_telemetry_is_pure_int(blk)
    assert parity_final["rust_split_mode"] == "parity"
    assert parity_final["split_extra_leg_gas"] == 48_500
    assert parity_final["rust_split_parity_mismatches"] == 0
    assert parity_final["rust_split_evaluated_count"] == 10
    assert type(parity_final["rust_split_speedup_bps"]) is int

    primary, primary_final = _run(
        "split_primary", ["--rust-split-mode", "primary", "--split-extra-leg-gas", "48500"]
    )
    assert primary["config"]["rust_split_mode_requested"] == "primary"
    pr_sum = primary["summary"]
    assert pr_sum["rust_split_mode"] == "primary"
    assert pr_sum["python_split_mean_latency_us"] is None
    assert pr_sum["rust_split_speedup_bps"] is None
    for key in (
        "split_beats_single_blocks",
        "split_rescued_unfillable_count",
        "split_max_savings_vs_single_wei",
    ):
        assert pr_sum[key] == p_sum[key]
    for blk_primary, blk_parity in zip(primary["blocks"], parity["blocks"], strict=True):
        assert blk_primary["split_routing_ladder"] == blk_parity["split_routing_ladder"]
        assert blk_primary["split_beats_single_blocks"] == blk_parity["split_beats_single_blocks"]
    assert primary_final["rust_split_mode"] == "primary"
    assert primary_final["rust_split_speedup_bps"] is None

    off, off_final = _run(
        "split_off", ["--rust-split-mode", "off", "--split-extra-leg-gas", "55000"]
    )
    assert off["summary"]["rust_split_mode"] == "off"
    assert off["summary"]["split_extra_leg_gas"] == 55_000
    assert off["summary"]["rust_split_evaluated_count"] == 0
    assert off["summary"]["rust_split_mean_latency_us"] is None
    assert type(off["summary"]["python_split_mean_latency_us"]) is int
    assert "rust_split_lib_path" not in off["config"]
    assert off_final["rust_split_mode"] == "off"
    assert "rust_split_evaluated_count" not in off_final


# --------------------------------------------------------------------------- Wave 14 tickBitmap


def _assert_bitmap_telemetry_is_pure_int(record: dict[str, Any]) -> None:
    for key in (
        "bitmap_refresh_blocks",
        "bitmap_refresh_count",
        "bitmap_cached_hit_blocks",
        "bitmap_initialized_ticks_discovered",
    ):
        assert type(record[key]) is int, key
    if "rust_bitmap_scans" in record:
        assert type(record["rust_bitmap_scans"]) is int
        assert type(record["rust_bitmap_parity_mismatches"]) is int
        assert (
            record["rust_bitmap_mean_latency_us"] is None
            or type(record["rust_bitmap_mean_latency_us"]) is int
        )
        assert (
            record["rust_bitmap_max_latency_us"] is None
            or type(record["rust_bitmap_max_latency_us"]) is int
        )
    cliffs = record["bitmap_liquidity_cliffs"]
    assert isinstance(cliffs, dict)
    for venue, cliff in cliffs.items():
        assert isinstance(venue, str) and venue
        assert cliff is None or type(cliff) is int
    _assert_no_float_values(record)


def _bitmap_mega_burn_scenario() -> tuple[
    dict[int, dict[str, Any]],
    dict[int, dict[str, dict[int, tuple[int, int]]]],
]:
    """4-block synthetic Mainnet fixture where bitmap discovery rescues 20 rETH mega-burns.

    - ``univ3_100`` has thin active liquidity (``2e21``) at tick 1556, and a deep initialized
      range starting at tick ``1565`` (9 ticks away — completely invisible to blind ``+/-3``
      probes!) adding ``+45e21`` liquidity up to a cliff at ``1572`` (and a deeper tick ``1580``
      after Block 3's tick jump).
    - ``univ4_eth_reth_c1acf514`` has ``2.2e21`` active liquidity (~11.8 rETH) before its exact
      ``-1435`` cliff; ``univ4_eth_reth_e8cd99d0`` reaches its exact ``-3570`` cliff; Ekubo has
      ``1.5e21`` (~0.37 rETH).
    - Result: no single venue can fill 20 rETH, and blind ``+/-3`` probes leave 20 rETH
      UNFILLABLE, while bitmap discovery unlocks a 3-way split rescue!
    """
    b1, b2, b3, b4 = 26_694_373, 26_694_374, 26_694_375, 26_694_376
    base_v3_liq = 2_000_000_000_000_000_000_000
    v3_step_add = 45_000_000_000_000_000_000_000
    v3_post_1565_liq = base_v3_liq + v3_step_add
    v4_c1_liq = 2_200_000_000_000_000_000_000
    ekubo_liq = 1_500_000_000_000_000_000_000

    blk1 = _block_26694373_multicall_kwargs(v4_c1_ok=True)
    blk1["v3_liq_100"] = base_v3_liq
    blk1["v4_liq"] = v4_c1_liq
    blk1["ekubo_liq"] = ekubo_liq

    # Block 2: minor move INSIDE cached bracket (1556 -> 1560, still < 1565!).
    blk2 = dict(blk1)
    blk2["v3_tick_100"] = 1_560
    blk2["v3_sqrt_100"] = uniswap_tick_to_sqrt_price_x96(1_560) + 10**23

    # Block 3: tick jump PAST cached nearest tick 1565 (1560 -> 1566), triggering bracket exit!
    blk3 = dict(blk1)
    blk3["v3_tick_100"] = 1_566
    blk3["v3_sqrt_100"] = uniswap_tick_to_sqrt_price_x96(1_566) + 10**23
    blk3["v3_liq_100"] = v3_post_1565_liq

    # Block 4: stays at 1566; triggers periodic refresh at blocks_observed == 3 (% 3 == 0).
    blk4 = dict(blk3)

    v3_500_liq = blk1["v3_liq_500"]
    v4_e8_liq = blk1["v4_2_liq"]
    ticks_common: dict[str, dict[int, tuple[int, int]]] = {
        "univ3_100": {
            1_565: (v3_step_add, v3_step_add),
            1_572: (v3_post_1565_liq, -v3_post_1565_liq),
            1_580: (base_v3_liq, 0),
        },
        "univ3_500": {
            1_560: (v3_500_liq, -v3_500_liq),
        },
        "univ4_eth_reth_c1acf514": {
            -1_435: (v4_c1_liq, v4_c1_liq),
        },
        "univ4_eth_reth_e8cd99d0": {
            -3_570: (v4_e8_liq, v4_e8_liq),
        },
        EKUBO_ETH_RETH_VENUE: {
            -154_000: (ekubo_liq, ekubo_liq),
        },
    }
    ticks_after_jump = dict(ticks_common)
    ticks_after_jump["univ3_100"] = {
        1_565: (v3_step_add, v3_step_add),
        1_572: (v3_post_1565_liq, -v3_post_1565_liq),
        1_580: (base_v3_liq, 0),
    }

    multicall_over = {
        b1 - 1: blk1,
        b2 - 1: blk2,
        b3 - 1: blk3,
        b4 - 1: blk4,
    }
    ticks_by_block = {
        b1 - 1: ticks_common,
        b2 - 1: ticks_common,
        b3 - 1: ticks_after_jump,
        b4 - 1: ticks_after_jump,
    }
    return multicall_over, ticks_by_block


def test_bitmap_config_and_cli_fail_closed_validation(tmp_path: Path) -> None:
    """RethShadowConfig, CLI parser, and run_live_shadow fail closed on invalid bitmap options."""
    cfg = RethShadowConfig()
    assert cfg.bitmap_refresh_blocks == DEFAULT_BITMAP_REFRESH_BLOCKS == 0
    assert cfg.bitmap_words_per_venue == DEFAULT_BITMAP_WORDS_PER_VENUE == 2
    assert cfg.bitmap_max_ticks_per_venue == DEFAULT_BITMAP_MAX_TICKS_PER_VENUE == 8
    assert cfg.bitmap_ekubo_steps == DEFAULT_BITMAP_EKUBO_STEPS == 8
    assert cfg.bitmap_enabled is False
    assert cfg.to_dict()["bitmap_refresh_blocks"] == 0
    assert cfg.to_dict()["execution_eligible"] is False
    assert cfg.to_dict()["release_permitted"] is False

    enabled = RethShadowConfig.from_flags(
        use_rust_kernel=False,
        enable_split_routing=True,
        bitmap_refresh_blocks=3,
        bitmap_words_per_venue=4,
        bitmap_max_ticks_per_venue=16,
        bitmap_ekubo_steps=16,
    )
    assert enabled.bitmap_enabled is True
    assert enabled.bitmap_refresh_blocks == 3
    assert enabled.bitmap_words_per_venue == 4
    assert enabled.bitmap_max_ticks_per_venue == 16
    assert enabled.bitmap_ekubo_steps == 16

    # Reject bools, floats, negatives, and out-of-range ints on RethShadowConfig.
    bad_type_cases: tuple[dict[str, Any], ...] = (
        {"bitmap_refresh_blocks": True},
        {"bitmap_refresh_blocks": 3.0},
        {"bitmap_words_per_venue": True},
        {"bitmap_words_per_venue": 2.0},
        {"bitmap_max_ticks_per_venue": False},
        {"bitmap_ekubo_steps": 8.0},
    )
    for bad_type_kwargs in bad_type_cases:
        with pytest.raises(TypeError):
            RethShadowConfig(**bad_type_kwargs)

    bad_range_cases: tuple[dict[str, Any], ...] = (
        {"bitmap_refresh_blocks": -1},
        {"bitmap_words_per_venue": 0},
        {"bitmap_words_per_venue": 5},
        {"bitmap_max_ticks_per_venue": 0},
        {"bitmap_max_ticks_per_venue": 17},
        {"bitmap_ekubo_steps": 0},
        {"bitmap_ekubo_steps": 17},
    )
    for bad_range_kwargs in bad_range_cases:
        with pytest.raises(ValueError):
            RethShadowConfig(**bad_range_kwargs)

    # CLI parser: defaults and strict base-10 digit parsing (SystemExit(2) on bad values).
    parser = build_arg_parser()
    base = ["--panel", "p.json", "--out-dir", "out"]
    defaults = parser.parse_args(base)
    assert defaults.bitmap_refresh_blocks == 0
    assert defaults.bitmap_words_per_venue == 2
    assert defaults.bitmap_max_ticks_per_venue == 8
    assert defaults.bitmap_ekubo_steps == 8
    parsed = parser.parse_args(
        [
            *base,
            "--bitmap-refresh-blocks",
            "3",
            "--bitmap-words-per-venue",
            "4",
            "--bitmap-max-ticks-per-venue",
            "12",
            "--bitmap-ekubo-steps",
            "6",
        ]
    )
    assert parsed.bitmap_refresh_blocks == 3
    assert parsed.bitmap_words_per_venue == 4
    assert parsed.bitmap_max_ticks_per_venue == 12
    assert parsed.bitmap_ekubo_steps == 6

    for flag, bad_values in (
        ("--bitmap-refresh-blocks", ("-1", "1e2", "3.0", "+3", "1_0", " 1", "", "true")),
        ("--bitmap-words-per-venue", ("0", "5", "-1", "2.0", "+2", "true")),
        ("--bitmap-max-ticks-per-venue", ("0", "17", "-1", "8.0", "1_2", "false")),
        ("--bitmap-ekubo-steps", ("0", "17", "-2", "4.5", "+4", "")),
    ):
        for bad in bad_values:
            with pytest.raises(SystemExit) as exc_info:
                parser.parse_args([*base, flag, bad])
            assert exc_info.value.code == 2

    # run_live_shadow refuses invalid bitmap args and non-canonical v4_orientation before any RPC.
    panel_path = _write_panel(tmp_path)
    node = FakeLiveNode(out_dir=tmp_path / "unused", heads=[_header(1, FEE_HIGH)], max_requests=10)
    bad_dir = tmp_path / "bad_bitmap_v4_orient"
    rc = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(bad_dir),
            "--rpc-url",
            RPC_URL,
            "--v4-orientation",
            "reth_weth",
            "--bitmap-refresh-blocks",
            "3",
        ],
        http_post=node,
        clock=lambda: 1_798_044_443_000,
    )
    assert rc == 2
    assert not bad_dir.exists()
    assert node.calls == []

    # Mutually exclusive tick_probe_plan and exact_tick_plan in build_block_subcalls / parse.
    adj = build_adjacent_tick_probe_plan({"univ3_100": 1_556}, steps_per_venue=1)
    exact = build_exact_tick_liquidity_plan({"univ3_100": (1_565,)})
    with pytest.raises(ValueError, match="mutually exclusive"):
        build_block_subcalls(tick_probe_plan=adj, exact_tick_plan=exact)
    with pytest.raises(ValueError, match="mutually exclusive"):
        parse_multicall_state(
            100, _build_multicall_returns(100), tick_probe_plan=adj, exact_tick_plan=exact
        )


def test_bitmap_venue_bracket_and_cache_lifecycle() -> None:
    """Bracket math detects both ahead and behind tick-boundary exits in both orientations."""
    # Upward venue (univ3_100, spacing=1, active=1556, start=1557 in word 6, bit 21):
    # bit 15 (tick 1551) set behind, bit 29 (tick 1565) set ahead.
    word_up = (1 << 15) | (1 << 29)
    disc_up = VenueBitmapDiscovery(
        venue="univ3_100",
        protocol="univ3",
        orientation="reth_weth",
        tick_spacing=1,
        active_tick=1_556,
        word_positions=(6, 7),
        bitmap_words=(word_up, 0),
        total_initialized_ticks_in_window=1,
        initialized_ticks=(1_565,),
        window_start_tick=1_557,
        window_end_tick=2_047,
        complete=True,
        status="ok",
    )
    br_up = build_bitmap_venue_bracket(disc_up)
    assert br_up is not None
    assert br_up.contains(1_556) is True
    assert br_up.contains(1_564) is True  # _active_bound=1565 -> exact!
    assert br_up.contains(1_565) is False  # crossed past 1565 -> exit!
    assert br_up.contains(1_551) is True  # _active_bound=1552, no set bit in 1552..1564!
    assert br_up.contains(1_550) is False  # _active_bound=1551, missed behind bit 1551 -> exit!
    assert br_up.contains(True) is False

    # Downward venue (univ4 c1acf514, spacing=205, active=-1321, compressed=-7, word=-1, bit=249):
    # bit 249 (tick -1435) set ahead, bit 251 (compressed -5, tick -1025) set behind.
    word_down = (1 << 249) | (1 << 251)
    disc_down = VenueBitmapDiscovery(
        venue="univ4_eth_reth_c1acf514",
        protocol="univ4",
        orientation="eth_reth",
        tick_spacing=205,
        active_tick=-1_321,
        word_positions=(-1, -2),
        bitmap_words=(word_down, 0),
        total_initialized_ticks_in_window=1,
        initialized_ticks=(-1_435,),
        window_start_tick=-1_435,
        window_end_tick=-104_960,
        complete=True,
        status="ok",
    )
    br_down = build_bitmap_venue_bracket(disc_down)
    assert br_down is not None
    assert br_down.contains(-1_321) is True
    assert br_down.contains(-1_435) is True  # compressed=-7 -> exact!
    assert br_down.contains(-1_436) is False  # compressed=-8, crossed past -1435 -> exit!
    assert br_down.contains(-1_230) is True  # compressed=-6, below behind bit -5 -> exact!
    assert br_down.contains(-1_025) is False  # compressed=-5, missed behind bit -1025 -> exit!

    cache = BitmapTickCache()
    assert cache.scheduled_refresh_reason(0, 3) == "initial"
    cache.last_bitmap_refresh_block = 100
    assert cache.scheduled_refresh_reason(1, 3) is None
    assert cache.scheduled_refresh_reason(2, 3) is None
    assert cache.scheduled_refresh_reason(3, 3) == "periodic"


def test_run_live_shadow_bitmap_refresh_cache_hit_bracket_exit_and_budget_cap(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Multi-block live shadow run with --bitmap-refresh-blocks 3 (0 extra RPC on cache hit)."""
    panel_path = _write_panel(tmp_path)
    b1, b2, b3, b4 = 26_694_373, 26_694_374, 26_694_375, 26_694_376
    multicall_over, ticks_by_block = _bitmap_mega_burn_scenario()

    # Baseline comparison: blind +/-3 adjacent ticks on Block 1 CANNOT rescue 20 rETH!
    out_blind = tmp_path / "shadow_blind_adj"
    node_blind = FakeLiveNode(
        out_blind,
        heads=[_header(b1, SPLIT_BASE_FEE)],
        multicall_over={b1 - 1: multicall_over[b1 - 1]},
        tick_liquidity_by_block={b1 - 1: ticks_by_block[b1 - 1]},
        max_requests=20,
    )
    rc_blind = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(out_blind),
            "--rpc-url",
            RPC_URL,
            "--max-blocks",
            "1",
            "--max-requests",
            "20",
            "--min-interval-ms",
            "0",
            "--adjacent-tick-steps",
            "3",
        ],
        http_post=node_blind,
        clock=lambda: 1_798_044_443_000,
    )
    assert rc_blind == 0
    capsys.readouterr()
    blind_disk = strict_json_loads((out_blind / REPORT_NAME).read_bytes())
    assert isinstance(blind_disk, dict)
    assert blind_disk["summary"]["bitmap_refresh_blocks"] == 0
    assert blind_disk["summary"]["bitmap_refresh_count"] == 0
    assert blind_disk["summary"]["bitmap_cached_hit_blocks"] == 0
    assert blind_disk["summary"]["bitmap_initialized_ticks_discovered"] == 0
    assert blind_disk["summary"]["bitmap_liquidity_cliffs"] == {}
    assert blind_disk["blocks"][0]["split_routing_ladder"][-1]["feasible"] is False
    assert blind_disk["summary"]["split_rescued_unfillable_count"] == 0

    # Bitmap-wired 4-block run with --bitmap-refresh-blocks 3 (alongside --read-adjacent-ticks):
    # - Block 1: initial refresh (Pass 1 base + Pass 2 bitmap + Pass 3 exact) = 6 RPCs
    # - Block 2: CACHE HIT with 0 extra RPCs (poll + 1 piggybacked eth_call + logs = 3 RPCs -> 9)
    # - Block 3: tick jump 1560->1566 exits cached bracket -> bracket_exit refresh (+5 -> 14)
    # - Block 4: blocks_observed == 3 (% 3 == 0) -> automatic periodic refresh (+5 -> 19)
    out_bm = tmp_path / "shadow_bitmap_4blocks"
    node_bm = FakeLiveNode(
        out_bm,
        heads=[
            _header(b1, SPLIT_BASE_FEE),
            _header(b2, SPLIT_BASE_FEE),
            _header(b3, SPLIT_BASE_FEE),
            _header(b4, SPLIT_BASE_FEE),
        ],
        multicall_over=multicall_over,
        tick_liquidity_by_block=ticks_by_block,
        max_requests=30,
    )
    rc_bm = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(out_bm),
            "--rpc-url",
            RPC_URL,
            "--max-blocks",
            "4",
            "--max-requests",
            "30",
            "--min-interval-ms",
            "0",
            "--read-adjacent-ticks",
            "--bitmap-refresh-blocks",
            "3",
            "--bitmap-words-per-venue",
            "2",
            "--bitmap-max-ticks-per-venue",
            "8",
            "--bitmap-ekubo-steps",
            "8",
        ],
        http_post=node_bm,
        clock=lambda: 1_798_044_443_000,
    )
    assert rc_bm == 0
    cli_final = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    bm_disk = strict_json_loads((out_bm / REPORT_NAME).read_bytes())
    assert isinstance(bm_disk, dict)
    assert bm_disk["fault"] is None
    assert bm_disk["stop_reason"] == "max_blocks_reached"
    assert bm_disk["execution_eligible"] is False
    assert bm_disk["release_permitted"] is False
    # Exact RPC budget proof:
    # 1 chainId + B1(1 poll + 3 eth_call + 1 logs) + B2(1 poll + 1 eth_call + 1 logs)
    # + B3(1 poll + 3 eth_call + 1 logs) + B4(1 poll + 3 eth_call + 1 logs) = 19 RPCs!
    assert bm_disk["requests_used"] == 19
    assert [m for m, _ in node_bm.calls].count("eth_call") == 10
    # Pass 1 on scheduled refresh Block 1 sent ONLY the 18 base subcalls (superseding blind +/-3!).
    assert node_bm.multicall_subcall_counts[0] == TOTAL_SUBCALLS
    # Block 1 Pass 2 = 1 guard + 4 * 2 words = 9 subcalls; Pass 3 = 1 guard + 6 + 1 Ekubo = 8.
    assert node_bm.multicall_subcall_counts[1] == 9
    assert node_bm.multicall_subcall_counts[2] == 8
    # Block 2 piggybacked Pass 1 = 18 base + 6 exact + 1 Ekubo = 25 subcalls in ONE eth_call!
    assert node_bm.multicall_subcall_counts[3] == TOTAL_SUBCALLS + 7
    # Block 4 scheduled periodic refresh Pass 1 also sent ONLY the 18 base subcalls.
    assert node_bm.multicall_subcall_counts[7] == TOTAL_SUBCALLS

    blk1, blk2, blk3, blk4 = bm_disk["blocks"]
    # Block 1: initial refresh discovers deep tick 1565 + cliffs -1435/-3570, rescues 20 rETH!
    assert blk1["bitmap_refresh_count"] == 1
    assert blk1["bitmap_cached_hit_blocks"] == 0
    assert blk1["bitmap_refresh_reason"] == "initial"
    assert blk1["bitmap_extra_rpc_calls"] == 2
    assert blk1["bitmap_initialized_ticks_discovered"] == 6
    assert blk1["bitmap_initialized_ticks_by_venue"]["univ3_100"] == [1_565, 1_572, 1_580]
    assert blk1["bitmap_liquidity_cliffs"]["univ4_eth_reth_c1acf514"] == -1_435
    assert blk1["bitmap_liquidity_cliffs"]["univ4_eth_reth_e8cd99d0"] == -3_570
    assert blk1["bitmap_liquidity_cliffs"]["univ3_100"] == 1_572
    assert blk1["split_routing_ladder"][-1]["total_reth_out_wei"] == str(20 * 10**18)
    assert blk1["split_routing_ladder"][-1]["feasible"] is True
    assert blk1["split_routing_ladder"][-1]["is_split"] is True
    assert blk1["split_routing_ladder"][-1]["best_single_venue"] is None
    assert blk1["split_rescued_unfillable_count"] >= 1
    _assert_bitmap_telemetry_is_pure_int(blk1)

    # Block 2: CACHE HIT with ZERO extra RPC calls, piggybacked exact ticks still rescue 20 rETH!
    assert blk2["bitmap_refresh_count"] == 0
    assert blk2["bitmap_cached_hit_blocks"] == 1
    assert blk2["bitmap_refresh_reason"] is None
    assert blk2["bitmap_extra_rpc_calls"] == 0
    assert blk2["bitmap_initialized_ticks_discovered"] == 6
    assert blk2["bitmap_liquidity_cliffs"]["univ4_eth_reth_c1acf514"] == -1_435
    assert blk2["bitmap_liquidity_cliffs"]["univ4_eth_reth_e8cd99d0"] == -3_570
    assert blk2["split_routing_ladder"][-1]["feasible"] is True
    assert blk2["split_rescued_unfillable_count"] >= 1
    _assert_bitmap_telemetry_is_pure_int(blk2)

    # Block 3: tick jumped past cached boundary 1565 -> automatic bracket_exit refresh!
    assert blk3["bitmap_refresh_count"] == 1
    assert blk3["bitmap_cached_hit_blocks"] == 0
    assert blk3["bitmap_refresh_reason"] == "bracket_exit"
    assert blk3["bitmap_extra_rpc_calls"] == 2
    assert blk3["bitmap_initialized_ticks_by_venue"]["univ3_100"] == [1_572, 1_580]
    assert blk3["bitmap_initialized_ticks_discovered"] == 5
    assert blk3["bitmap_liquidity_cliffs"]["univ4_eth_reth_c1acf514"] == -1_435
    _assert_bitmap_telemetry_is_pure_int(blk3)

    # Block 4: periodic refresh at blocks_observed == 3 (% 3 == 0).
    assert blk4["bitmap_refresh_count"] == 1
    assert blk4["bitmap_cached_hit_blocks"] == 0
    assert blk4["bitmap_refresh_reason"] == "periodic"
    assert blk4["bitmap_extra_rpc_calls"] == 2
    _assert_bitmap_telemetry_is_pure_int(blk4)

    summary = bm_disk["summary"]
    assert summary["bitmap_refresh_blocks"] == 3
    assert summary["bitmap_refresh_count"] == 3
    assert summary["bitmap_cached_hit_blocks"] == 1
    assert summary["bitmap_extra_rpc_calls"] == 6
    assert summary["bitmap_initialized_ticks_discovered"] == 5
    assert summary["bitmap_liquidity_cliffs"]["univ4_eth_reth_c1acf514"] == -1_435
    assert summary["bitmap_liquidity_cliffs"]["univ4_eth_reth_e8cd99d0"] == -3_570
    assert summary["split_rescued_unfillable_count"] >= 2
    _assert_bitmap_telemetry_is_pure_int(summary)

    # CLI final JSON carries all pure-integer bitmap telemetry and shadow safety flags.
    assert cli_final["bitmap_refresh_blocks"] == 3
    assert cli_final["bitmap_refresh_count"] == 3
    assert cli_final["bitmap_cached_hit_blocks"] == 1
    assert cli_final["bitmap_initialized_ticks_discovered"] == 5
    assert cli_final["bitmap_liquidity_cliffs"]["univ4_eth_reth_c1acf514"] == -1_435
    assert cli_final["bitmap_liquidity_cliffs"]["univ4_eth_reth_e8cd99d0"] == -3_570
    assert cli_final["split_rescued_unfillable_count"] >= 2
    assert cli_final["execution_eligible"] is False
    assert cli_final["release_permitted"] is False
    _assert_bitmap_telemetry_is_pure_int(cli_final)

    body = {k: v for k, v in bm_disk.items() if k != "report_sha256"}
    assert bm_disk["report_sha256"] == sha256_hex(canonical_json(body))

    # Fail-closed RpcBudget test: max_requests=12 completes Block 1 (6) + Block 2 cache hit (9),
    # polls Block 3 (10) + Pass 1 (11), detects bracket exit (needs 3 more, only 1 left), and
    # stops cleanly before Pass 2 without ever exceeding cap!
    out_cap = tmp_path / "shadow_bitmap_budget_cap"
    node_cap = FakeLiveNode(
        out_cap,
        heads=[
            _header(b1, SPLIT_BASE_FEE),
            _header(b2, SPLIT_BASE_FEE),
            _header(b3, SPLIT_BASE_FEE),
        ],
        multicall_over=multicall_over,
        tick_liquidity_by_block=ticks_by_block,
        max_requests=12,
    )
    rc_cap = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(out_cap),
            "--rpc-url",
            RPC_URL,
            "--max-blocks",
            "3",
            "--max-requests",
            "12",
            "--min-interval-ms",
            "0",
            "--bitmap-refresh-blocks",
            "3",
        ],
        http_post=node_cap,
        clock=lambda: 1_798_044_443_000,
    )
    assert rc_cap == 0
    capsys.readouterr()
    cap_disk = strict_json_loads((out_cap / REPORT_NAME).read_bytes())
    assert isinstance(cap_disk, dict)
    assert cap_disk["fault"] is None
    assert cap_disk["stop_reason"] == "budget_exhausted_before_bitmap_refresh"
    assert cap_disk["requests_used"] == 11
    assert cap_disk["requests_used"] <= 12
    assert cap_disk["summary"]["blocks_observed"] == 2
    assert cap_disk["summary"]["bitmap_refresh_count"] == 1
    assert cap_disk["summary"]["bitmap_cached_hit_blocks"] == 1


def test_run_live_shadow_bitmap_real_rust_bridge_parity_and_primary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Real compiled FastpathBridge parity & primary on bitmap-discovered multi-tick ladders."""
    bridge = _try_split_bridge(require_reth_burn=True)
    if bridge is None:
        pytest.skip("liboasis_core with split + reth-burn exports not built")
    panel_path = _write_panel(tmp_path)
    b1, b2, b3 = 26_694_373, 26_694_374, 26_694_375
    multicall_over, ticks_by_block = _bitmap_mega_burn_scenario()

    def _run_mode(name: str, mode: str) -> tuple[dict[str, Any], dict[str, Any]]:
        out_dir = tmp_path / name
        node = FakeLiveNode(
            out_dir,
            heads=[
                _header(b1, SPLIT_BASE_FEE),
                _header(b2, SPLIT_BASE_FEE),
                _header(b3, SPLIT_BASE_FEE),
            ],
            multicall_over=multicall_over,
            tick_liquidity_by_block=ticks_by_block,
            max_requests=25,
        )
        rc = main(
            [
                "--panel",
                str(panel_path),
                "--out-dir",
                str(out_dir),
                "--rpc-url",
                RPC_URL,
                "--max-blocks",
                "3",
                "--max-requests",
                "25",
                "--min-interval-ms",
                "0",
                "--use-rust-kernel",
                "--rust-split-mode",
                mode,
                "--bitmap-refresh-blocks",
                "3",
                "--bitmap-words-per-venue",
                "2",
                "--bitmap-max-ticks-per-venue",
                "8",
                "--bitmap-ekubo-steps",
                "8",
            ],
            http_post=node,
            clock=lambda: 1_798_044_443_000,
            rust_bridge=bridge,
        )
        assert rc == 0
        final = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        on_disk = strict_json_loads((out_dir / REPORT_NAME).read_bytes())
        assert isinstance(on_disk, dict)
        assert on_disk["fault"] is None
        assert on_disk["requests_used"] == 14
        assert on_disk["execution_eligible"] is False
        assert on_disk["release_permitted"] is False
        return on_disk, final

    parity, parity_final = _run_mode("bitmap_rust_parity", "parity")
    p_sum = parity["summary"]
    assert p_sum["rust_split_mode"] == "parity"
    assert p_sum["rust_split_evaluated_count"] == 15
    assert p_sum["rust_split_parity_mismatches"] == 0
    assert type(p_sum["rust_split_speedup_bps"]) is int and p_sum["rust_split_speedup_bps"] > 0
    assert p_sum["bitmap_refresh_count"] == 2
    assert p_sum["bitmap_cached_hit_blocks"] == 1
    assert p_sum["split_rescued_unfillable_count"] >= 2
    _assert_split_telemetry_is_pure_int(p_sum)
    _assert_bitmap_telemetry_is_pure_int(p_sum)
    assert parity_final["rust_split_parity_mismatches"] == 0
    assert parity_final["rust_split_evaluated_count"] == 15
    assert type(parity_final["rust_split_speedup_bps"]) is int
    assert parity_final["bitmap_cached_hit_blocks"] == 1
    assert parity_final["execution_eligible"] is False
    assert parity_final["release_permitted"] is False

    # 20 rETH is feasible on Block 1 (initial refresh) AND Block 2 (0-extra-RPC cache hit)!
    for blk in parity["blocks"][:2]:
        mega = blk["split_routing_ladder"][-1]
        assert mega["total_reth_out_wei"] == str(20 * 10**18)
        assert mega["feasible"] is True
        assert mega["is_split"] is True
        assert mega["best_single_venue"] is None
        assert blk["rust_split_parity_mismatches"] == 0

    primary, primary_final = _run_mode("bitmap_rust_primary", "primary")
    pr_sum = primary["summary"]
    assert pr_sum["rust_split_mode"] == "primary"
    assert pr_sum["rust_split_evaluated_count"] == 15
    assert pr_sum["rust_split_parity_mismatches"] == 0
    assert pr_sum["bitmap_refresh_count"] == 2
    assert pr_sum["bitmap_cached_hit_blocks"] == 1
    assert pr_sum["split_rescued_unfillable_count"] == p_sum["split_rescued_unfillable_count"]
    assert pr_sum["bitmap_liquidity_cliffs"] == p_sum["bitmap_liquidity_cliffs"]
    _assert_split_telemetry_is_pure_int(pr_sum)
    _assert_bitmap_telemetry_is_pure_int(pr_sum)
    assert primary_final["rust_split_mode"] == "primary"
    assert (
        primary_final["split_rescued_unfillable_count"] == p_sum["split_rescued_unfillable_count"]
    )

    # Byte-for-byte identical split ladders between Python (parity) & Rust (primary) across blocks!
    for blk_pr, blk_pa in zip(primary["blocks"], parity["blocks"], strict=True):
        assert blk_pr["split_routing_ladder"] == blk_pa["split_routing_ladder"]
        assert blk_pr["split_rescued_unfillable_count"] == blk_pa["split_rescued_unfillable_count"]
        assert blk_pr["bitmap_liquidity_cliffs"] == blk_pa["bitmap_liquidity_cliffs"]
        assert (
            blk_pr["split_routing_ladder"][-1]["feasible"] is True or blk_pr is primary["blocks"][2]
        )


def test_live_v4_slot0_protocol_fee_propagation_and_zero_wei_rust_parity() -> None:
    """Live StateView.getSlot0() protocolFee propagates to spot, depth, split, and Rust parity."""
    # Exact Ethereum Mainnet block 26,701,700 5-venue state (both UniV4 pools have protocolFee!).
    b_block = 26_701_700
    rate_wad = 1_178_421_092_960_049_621
    base_fee_wei = 180_903_106
    c1_sqrt = 73_988_455_748_230_334_615_423_663_893
    e8_sqrt = 73_273_101_186_649_378_996_118_074_412
    kwargs_26701700: dict[str, Any] = {
        "exchange_rate": rate_wad,
        "total_collateral": 10**18,
        "v3_sqrt_100": 85_702_342_881_059_841_580_779_280_873,
        "v3_tick_100": 1_571,
        "v3_liq_100": 207_231_076_146_990_996_711,
        "v3_sqrt_500": 85_676_865_908_652_619_632_824_780_235,
        "v3_tick_500": 1_565,
        "v3_liq_500": 37_547_080_933_288_728_225,
        "v4_ok": True,
        "v4_sqrt": c1_sqrt,
        "v4_tick": -1_369,
        "v4_lp_fee": 20_500,
        "v4_protocol_fee": 4_097_000,  # (1000 << 12) | 1000 -> swap_fee = 21_480
        "v4_liq": 3_644_117_579_514_972_831_030,
        "v4_2_ok": True,
        "v4_2_sqrt": e8_sqrt,
        "v4_2_tick": -1_563,
        "v4_2_lp_fee": 500,
        "v4_2_protocol_fee": 512_125,  # (125 << 12) | 125 -> swap_fee = 625
        "v4_2_liq": 12_664_809_691_715_895_223,
        "ekubo_ok": True,
        "ekubo_sqrt_raw": 38_107_944_355_029_531_064_202_071_734,
        "ekubo_tick": -158_175,
        "ekubo_liq": 2_998_579_885_061_731_080_014,
    }

    # 1. parse_multicall_state records lp_fee_pips, protocol_fee, swap_fee_pips, and spot cost.
    state = parse_multicall_state(b_block, _build_multicall_returns(b_block, **kwargs_26701700))
    by_venue = {p["venue"]: p for p in state["pools"]}
    c1 = by_venue["univ4_eth_reth_c1acf514"]
    e8 = by_venue["univ4_eth_reth_e8cd99d0"]
    assert c1["usable"] is True and c1["status"] == "ok"
    assert c1["fee_pips"] == 20_500
    assert c1["lp_fee_pips"] == 20_500
    assert c1["protocol_fee"] == 4_097_000
    assert c1["swap_fee_pips"] == calculate_univ4_swap_fee(20_500, 4_097_000, zero_for_one=True)
    assert c1["swap_fee_pips"] == 21_480
    assert c1["effective_cost_wad"] == effective_cost_wad(c1_sqrt, 21_480, invert=True)
    assert c1["effective_cost_wad"] > effective_cost_wad(c1_sqrt, 20_500, invert=True)

    assert e8["usable"] is True and e8["status"] == "ok"
    assert e8["fee_pips"] == 500
    assert e8["lp_fee_pips"] == 500
    assert e8["protocol_fee"] == 512_125
    assert e8["swap_fee_pips"] == 625
    assert e8["effective_cost_wad"] == effective_cost_wad(e8_sqrt, 625, invert=True)
    assert e8["effective_cost_wad"] > effective_cost_wad(e8_sqrt, 500, invert=True)

    # Marginal cost reflects real swap_fee_pips (no 10-bps phantom spread!).
    assert state["marginal_best_dex_venue"] == "univ4_eth_reth_e8cd99d0"
    assert state["marginal_best_dex_effective_cost_wad"] == e8["effective_cost_wad"]

    # 2. Fail-closed graceful handling of invalid protocol_fee (>1000) or 100% swap_fee.
    bad_proto_state = parse_multicall_state(
        b_block,
        _build_multicall_returns(
            b_block,
            **(kwargs_26701700 | {"v4_protocol_fee": (1_000 << 12) | 1_001}),
        ),
    )
    bad_c1 = next(p for p in bad_proto_state["pools"] if p["venue"] == "univ4_eth_reth_c1acf514")
    assert bad_c1["usable"] is False
    assert bad_c1["status"] == "invalid_protocol_fee"
    assert bad_c1["swap_fee_pips"] is None

    sat_swap_state = parse_multicall_state(
        b_block,
        _build_multicall_returns(
            b_block,
            **(kwargs_26701700 | {"v4_lp_fee": 999_999, "v4_protocol_fee": 1_000}),
        ),
    )
    sat_c1 = next(p for p in sat_swap_state["pools"] if p["venue"] == "univ4_eth_reth_c1acf514")
    assert sat_c1["usable"] is False
    assert sat_c1["status"] == "invalid_swap_fee"

    # 3. Rust projection in both reth_shadow_monitor & probe_reth_cl_tick_bitmaps folds
    #    protocol_fee into fee_pips and omits protocol_fee (ZERO double-counting!).
    rust_req = build_rust_cl_split_request(
        state["pools"],
        rate_wad,
        base_fee_wei,
        probe_sizes_reth_wei=(10**17, 10**18, 5 * 10**18),
        incremental_leg_gas=48_500,
    )
    rust_by_venue = {p["venue"]: p for p in rust_req["pools"]}
    assert rust_by_venue["univ4_eth_reth_c1acf514"]["fee_pips"] == 21_480
    assert "protocol_fee" not in rust_by_venue["univ4_eth_reth_c1acf514"]
    assert "swap_fee_pips" not in rust_by_venue["univ4_eth_reth_c1acf514"]
    assert rust_by_venue["univ4_eth_reth_e8cd99d0"]["fee_pips"] == 625
    assert "protocol_fee" not in rust_by_venue["univ4_eth_reth_e8cd99d0"]
    assert rust_by_venue["univ3_100"]["fee_pips"] == 100
    assert rust_by_venue["univ3_500"]["fee_pips"] == 500

    # Unusable pool with invalid_protocol_fee does not crash build_rust_cl_split_request.
    bad_rust_req = build_rust_cl_split_request(
        bad_proto_state["pools"],
        rate_wad,
        base_fee_wei,
        probe_sizes_reth_wei=(10**17,),
        incremental_leg_gas=48_500,
    )
    bad_rust_c1 = next(p for p in bad_rust_req["pools"] if p["venue"] == "univ4_eth_reth_c1acf514")
    assert bad_rust_c1["usable"] is False

    probe_c1 = probe_reth_cl_tick_bitmaps._rust_pool(c1)
    probe_e8 = probe_reth_cl_tick_bitmaps._rust_pool(e8)
    assert probe_c1["fee_pips"] == 21_480 and "protocol_fee" not in probe_c1
    assert probe_e8["fee_pips"] == 625 and "protocol_fee" not in probe_e8
    assert set(probe_c1) <= set(probe_reth_cl_tick_bitmaps.RUST_POOL_KEYS)
    assert probe_reth_cl_tick_bitmaps._rust_pool(bad_c1)["usable"] is False

    # 4. evaluate_live_block parity mode: 0-wei parity with _PythonSplitBridge AND real Rust!
    deltas_26701700: dict[str, tuple[TickLiquidityDelta, ...]] = {
        "univ3_100": (
            TickLiquidityDelta(1_572, -207_230_842_049_758_324_360),
            TickLiquidityDelta(1_604, 467_414_764_884_382_081_086_822),
            TickLiquidityDelta(1_609, -467_414_764_884_382_081_086_822),
            TickLiquidityDelta(1_612, 41_018_424_576_100_028_816_951),
            TickLiquidityDelta(1_616, 43_326_871_069_278_439_063_297),
            TickLiquidityDelta(1_618, 46_140_120_558_218_580_558_699),
            TickLiquidityDelta(1_619, 897_680_878_300_143_488_732_965),
            TickLiquidityDelta(1_620, 20_818_451_687_712_353_092_153),
        ),
        "univ3_500": (
            TickLiquidityDelta(1_590, 145_184_812_197_075_760_684),
            TickLiquidityDelta(1_690, -145_184_812_197_075_760_684),
            TickLiquidityDelta(1_930, -30_746_583_760_054_322_625),
            TickLiquidityDelta(2_870, -6_787_419_675_110_510_402),
        ),
        "univ4_eth_reth_c1acf514": (TickLiquidityDelta(-1_435, 3_644_117_579_514_972_831_030),),
        "univ4_eth_reth_e8cd99d0": (
            TickLiquidityDelta(-3_570, 12_090_889_806_664_868_265),
            TickLiquidityDelta(-1_830, 410_327_087_092_509_836),
            TickLiquidityDelta(-1_660, 163_592_797_958_517_122),
        ),
        EKUBO_ETH_RETH_VENUE: (
            TickLiquidityDelta(-166_000, 0),
            TickLiquidityDelta(-165_000, 663_471_091_074_101_103_983),
            TickLiquidityDelta(-164_000, 1_231_518_171_624_183_143_352),
            TickLiquidityDelta(-163_000, 44_800_224_225_427_293_606),
            TickLiquidityDelta(-162_000, 107_122_770_778_636_906_343),
            TickLiquidityDelta(-161_000, 0),
            TickLiquidityDelta(-160_000, 0),
            TickLiquidityDelta(-159_000, 0),
        ),
    }
    obs = BlockObservation(
        block_number=b_block + 1,
        block_hash=_bhash(701701),
        timestamp=1_798_133_027,
        base_fee_wei=base_fee_wei,
        exchange_rate_wad=rate_wad,
        reth_total_collateral_wei=10**18,
        best_dex_effective_cost_wad=state["best_dex_effective_cost_wad"],
        best_dex_liquidity=state["best_dex_liquidity"],
        observed_burns=(),
        best_dex_venue=state["best_dex_venue"],
        pricing_block_number=b_block,
        pools=tuple(state["pools"]),
    )
    ev_py_bridge = _split_eval(
        obs,
        tick_deltas_by_venue=deltas_26701700,
        rust_split_mode="parity",
        rust_split_bridge=_PythonSplitBridge(),
    )
    assert ev_py_bridge.rust_split_evaluated_count == 5
    assert ev_py_bridge.rust_split_parity_mismatches == 0
    assert ev_py_bridge.rust_split_parity_diffs == ()
    assert ev_py_bridge.split_routing_ladder[-1].feasible is True

    real_bridge = _try_split_bridge()
    if real_bridge is not None:
        ev_real = _split_eval(
            obs,
            tick_deltas_by_venue=deltas_26701700,
            rust_split_mode="parity",
            rust_split_bridge=real_bridge,
        )
        assert ev_real.rust_split_evaluated_count == 5
        assert ev_real.rust_split_parity_mismatches == 0
        assert ev_real.rust_split_parity_diffs == ()
        assert ev_real.split_routing_ladder == ev_py_bridge.split_routing_ladder
        # Verify real Rust primary mode is byte-for-byte identical to Python parity mode!
        ev_primary = _split_eval(
            obs,
            tick_deltas_by_venue=deltas_26701700,
            rust_split_mode="primary",
            rust_split_bridge=real_bridge,
        )
        assert ev_primary.split_routing_ladder == ev_real.split_routing_ladder


def test_probe_reth_cl_tick_bitmaps_protocol_fee_end_to_end_rust_parity(tmp_path: Path) -> None:
    """End-to-end 4-RPC bitmap probe with live block 26,701,700 UniV4 protocolFee + 0-wei Rust."""
    b_block = 26_701_700
    block_hash = _bhash(701700)
    parent_hash = _bhash(701699)
    rate_wad = 1_178_421_092_960_049_621
    base_fee_wei = 180_903_106
    c1_sqrt = 73_988_455_748_230_334_615_423_663_893
    e8_sqrt = 73_273_101_186_649_378_996_118_074_412
    c1_liq = 3_644_117_579_514_972_831_030
    e8_liq = 12_664_809_691_715_895_223
    pass1_base = _build_multicall_returns(
        b_block,
        exchange_rate=rate_wad,
        total_collateral=10**18,
        v3_sqrt_100=85_702_342_881_059_841_580_779_280_873,
        v3_tick_100=1_571,
        v3_liq_100=207_231_076_146_990_996_711,
        v3_sqrt_500=85_676_865_908_652_619_632_824_780_235,
        v3_tick_500=1_565,
        v3_liq_500=37_547_080_933_288_728_225,
        v4_ok=True,
        v4_sqrt=c1_sqrt,
        v4_tick=-1_369,
        v4_lp_fee=20_500,
        v4_protocol_fee=4_097_000,
        v4_liq=c1_liq,
        v4_2_ok=True,
        v4_2_sqrt=e8_sqrt,
        v4_2_tick=-1_563,
        v4_2_lp_fee=500,
        v4_2_protocol_fee=512_125,
        v4_2_liq=e8_liq,
        ekubo_ok=True,
        ekubo_sqrt_raw=38_107_944_355_029_531_064_202_071_734,
        ekubo_tick=-158_175,
        ekubo_liq=2_998_579_885_061_731_080_014,
    )
    v4_c1_id = UNIV4_POOLS[0][1]
    ekubo_slots = {
        compute_ekubo_tick_info_slot(EKUBO_ETH_RETH_POOL_ID, -159_000 - 1_000 * k): (0, 0)
        for k in range(16)
    }

    def _http_post(_url: str, body: bytes) -> tuple[int, bytes]:
        req = json.loads(body)
        if req["method"] == "eth_getBlockByNumber":
            result: object = {
                "number": hex(b_block),
                "hash": block_hash,
                "parentHash": parent_hash,
                "timestamp": hex(1_798_133_015),
                "baseFeePerGas": hex(base_fee_wei),
            }
            return 200, json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}).encode()
        data = bytes.fromhex(req["params"][0]["data"][2:])
        (calls,) = abi_decode(["(address,bool,bytes)[]"], data[4:])
        if len(calls) == TOTAL_SUBCALLS + 2:
            items = [
                *pass1_base,
                (True, _word(1)),
                (True, bytes.fromhex(parent_hash[2:])),
            ]
        else:
            items = []
            for target, _allow, raw_cd in calls:
                tgt = target.lower()
                sel = bytes(raw_cd[:4])
                args = bytes(raw_cd[4:])
                if tgt == MULTICALL3 and sel == SEL_GET_BLOCK_NUMBER:
                    items.append((True, _word(b_block)))
                elif (
                    tgt == MULTICALL3 and sel == probe_reth_cl_tick_bitmaps.SEL_GET_LAST_BLOCK_HASH
                ):
                    items.append((True, bytes.fromhex(parent_hash[2:])))
                elif sel == UNIV3_TICK_BITMAP_SELECTOR:
                    items.append((True, _word(0)))
                elif sel == UNIV4_GET_TICK_BITMAP_SELECTOR:
                    pid = "0x" + args[:32].hex()
                    wpos = int.from_bytes(args[32:], "big", signed=True)
                    # Bit 249 in word -1 for c1acf514 = tick -1435 (exact mainnet cliff!).
                    word_val = (1 << 249) if (pid == v4_c1_id and wpos == -1) else 0
                    items.append((True, _word(word_val)))
                elif sel == UNIV4_GET_TICK_LIQUIDITY_SELECTOR:
                    pid = "0x" + args[:32].hex()
                    t = int.from_bytes(args[32:], "big", signed=True)
                    if pid == v4_c1_id and t == -1_435:
                        items.append((True, _word(c1_liq) + _int_word(c1_liq)))
                    else:
                        items.append((True, _word(0) + _word(0)))
                elif tgt == EKUBO_CORE and sel == EKUBO_SLOAD_SELECTOR:
                    slots = [
                        int.from_bytes(args[i : i + 32], "big") for i in range(0, len(args), 32)
                    ]
                    words = [
                        encode_ekubo_tick_info_word(*ekubo_slots.get(slot, (0, 0)))
                        for slot in slots
                    ]
                    items.append((True, b"".join(words)))
                else:
                    items.append((False, b""))
        encoded = "0x" + abi_encode(["(bool,bytes)[]"], [items]).hex()
        return 200, json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": encoded}).encode()

    real_bridge = _try_split_bridge()
    kernel: Any = real_bridge if real_bridge is not None else _PythonSplitBridge()
    report = probe_reth_cl_tick_bitmaps.run_tick_bitmap_probe(
        tmp_path / "probe_proto.json",
        rpc_url=RPC_URL,
        min_interval_ms=0,
        probe_sizes_reth_wei=(10**17, 10**18, 5 * 10**18),
        use_rust_kernel=True,
        rust_kernel=kernel,
        block=b_block,
        http_post=_http_post,
        clock=lambda: 1_798_133_015_000,
    )
    assert report["fault"] is None
    assert report["rpc"]["requests_used"] == 4
    pools_by_venue = {p["venue"]: p for p in report["pools"]}
    assert pools_by_venue["univ4_eth_reth_c1acf514"]["lp_fee_pips"] == 20_500
    assert pools_by_venue["univ4_eth_reth_c1acf514"]["protocol_fee"] == 4_097_000
    assert pools_by_venue["univ4_eth_reth_c1acf514"]["swap_fee_pips"] == 21_480
    assert pools_by_venue["univ4_eth_reth_c1acf514"]["effective_cost_wad"] == str(
        effective_cost_wad(c1_sqrt, 21_480, invert=True)
    )
    assert pools_by_venue["univ4_eth_reth_e8cd99d0"]["lp_fee_pips"] == 500
    assert pools_by_venue["univ4_eth_reth_e8cd99d0"]["protocol_fee"] == 512_125
    assert pools_by_venue["univ4_eth_reth_e8cd99d0"]["swap_fee_pips"] == 625
    assert pools_by_venue["univ4_eth_reth_e8cd99d0"]["effective_cost_wad"] == str(
        effective_cost_wad(e8_sqrt, 625, invert=True)
    )
    assert report["rust_kernel"]["status"] == "ok"
    assert report["rust_kernel"]["parity_ok"] is True
    assert report["rust_kernel"]["mismatches"] == []
    assert report["rust_kernel"]["max_abs_diff_wei"] == "0"
    _assert_no_float_values(report)


# --------------------------------------------------------------------------- Wave 16 batched FFI


def _try_wave16_bridge() -> FastpathBridge | None:
    bridge = _try_split_bridge(require_reth_burn=True)
    if bridge is None:
        return None
    if not supports_batched_split_ladder(bridge) or not supports_rust_bitmap_scan(bridge):
        return None
    return bridge


def _block_26701700_protocol_fee_observation() -> tuple[
    BlockObservation,
    dict[str, tuple[TickLiquidityDelta, ...]],
]:
    """Exact Ethereum Mainnet block 26,701,700 state with live UniV4 protocolFee values."""
    b_block = 26_701_700
    rate_wad = 1_178_421_092_960_049_621
    base_fee_wei = 180_903_106
    kwargs_26701700: dict[str, Any] = {
        "exchange_rate": rate_wad,
        "total_collateral": 10**18,
        "v3_sqrt_100": 85_702_342_881_059_841_580_779_280_873,
        "v3_tick_100": 1_571,
        "v3_liq_100": 207_231_076_146_990_996_711,
        "v3_sqrt_500": 85_676_865_908_652_619_632_824_780_235,
        "v3_tick_500": 1_565,
        "v3_liq_500": 37_547_080_933_288_728_225,
        "v4_ok": True,
        "v4_sqrt": 73_988_455_748_230_334_615_423_663_893,
        "v4_tick": -1_369,
        "v4_lp_fee": 20_500,
        "v4_protocol_fee": 4_097_000,  # (1000 << 12) | 1000 -> swap_fee = 21_480
        "v4_liq": 3_644_117_579_514_972_831_030,
        "v4_2_ok": True,
        "v4_2_sqrt": 73_273_101_186_649_378_996_118_074_412,
        "v4_2_tick": -1_563,
        "v4_2_lp_fee": 500,
        "v4_2_protocol_fee": 512_125,  # (125 << 12) | 125 -> swap_fee = 625
        "v4_2_liq": 12_664_809_691_715_895_223,
        "ekubo_ok": True,
        "ekubo_sqrt_raw": 38_107_944_355_029_531_064_202_071_734,
        "ekubo_tick": -158_175,
        "ekubo_liq": 2_998_579_885_061_731_080_014,
    }
    state = parse_multicall_state(b_block, _build_multicall_returns(b_block, **kwargs_26701700))
    deltas: dict[str, tuple[TickLiquidityDelta, ...]] = {
        "univ3_100": (
            TickLiquidityDelta(1_572, -207_230_842_049_758_324_360),
            TickLiquidityDelta(1_604, 467_414_764_884_382_081_086_822),
            TickLiquidityDelta(1_609, -467_414_764_884_382_081_086_822),
            TickLiquidityDelta(1_612, 41_018_424_576_100_028_816_951),
            TickLiquidityDelta(1_616, 43_326_871_069_278_439_063_297),
            TickLiquidityDelta(1_618, 46_140_120_558_218_580_558_699),
            TickLiquidityDelta(1_619, 897_680_878_300_143_488_732_965),
            TickLiquidityDelta(1_620, 20_818_451_687_712_353_092_153),
        ),
        "univ3_500": (
            TickLiquidityDelta(1_590, 145_184_812_197_075_760_684),
            TickLiquidityDelta(1_690, -145_184_812_197_075_760_684),
            TickLiquidityDelta(1_930, -30_746_583_760_054_322_625),
            TickLiquidityDelta(2_870, -6_787_419_675_110_510_402),
        ),
        "univ4_eth_reth_c1acf514": (TickLiquidityDelta(-1_435, 3_644_117_579_514_972_831_030),),
        "univ4_eth_reth_e8cd99d0": (
            TickLiquidityDelta(-3_570, 12_090_889_806_664_868_265),
            TickLiquidityDelta(-1_830, 410_327_087_092_509_836),
            TickLiquidityDelta(-1_660, 163_592_797_958_517_122),
        ),
        EKUBO_ETH_RETH_VENUE: (
            TickLiquidityDelta(-166_000, 0),
            TickLiquidityDelta(-165_000, 663_471_091_074_101_103_983),
            TickLiquidityDelta(-164_000, 1_231_518_171_624_183_143_352),
            TickLiquidityDelta(-163_000, 44_800_224_225_427_293_606),
            TickLiquidityDelta(-162_000, 107_122_770_778_636_906_343),
            TickLiquidityDelta(-161_000, 0),
            TickLiquidityDelta(-160_000, 0),
            TickLiquidityDelta(-159_000, 0),
        ),
    }
    obs = BlockObservation(
        block_number=b_block + 1,
        block_hash=_bhash(701701),
        timestamp=1_798_133_027,
        base_fee_wei=base_fee_wei,
        exchange_rate_wad=rate_wad,
        reth_total_collateral_wei=10**18,
        best_dex_effective_cost_wad=state["best_dex_effective_cost_wad"],
        best_dex_liquidity=state["best_dex_liquidity"],
        observed_burns=(),
        best_dex_venue=state["best_dex_venue"],
        pricing_block_number=b_block,
        pools=tuple(state["pools"]),
    )
    return obs, deltas


def test_real_rust_batched_split_ladder_parity_primary_and_protocol_fee(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real FastpathBridge single-FFI batched optimize_cl_split_ladder in parity & primary modes."""
    bridge = _try_wave16_bridge()
    if bridge is None:
        pytest.skip("liboasis_core without Wave 16 batched split ladder + bitmap exports")

    assert supports_batched_split_ladder(bridge) is True
    assert supports_rust_bitmap_scan(bridge) is True

    # Spy on both C-ABI entry points to prove preflight hits both and evaluate hits ONLY batched!
    single_calls: list[dict[str, Any]] = []
    batched_calls: list[dict[str, Any]] = []
    orig_single = bridge.optimize_cl_split
    orig_batched = bridge.optimize_cl_split_ladder

    def _spy_single(req: Any) -> dict[str, Any]:
        single_calls.append(dict(req))
        return orig_single(req)

    def _spy_batched(req: Any) -> dict[str, Any]:
        batched_calls.append(dict(req))
        return orig_batched(req)

    monkeypatch.setattr(bridge, "optimize_cl_split", _spy_single)
    monkeypatch.setattr(bridge, "optimize_cl_split_ladder", _spy_batched)

    preflight_rust_split_bridge(bridge)
    assert len(single_calls) == 1
    assert len(batched_calls) == 1
    assert batched_calls[0]["probe_sizes_reth_wei"] == [1, 2]
    single_calls.clear()
    batched_calls.clear()

    obs, deltas = _block_26701700_protocol_fee_observation()

    # 1. Parity mode: ONE single batched FFI call solves all 5 probe sizes with 0 mismatches!
    ev_parity = _split_eval(
        obs,
        tick_deltas_by_venue=deltas,
        rust_split_mode="parity",
        rust_split_bridge=bridge,
    )
    assert len(batched_calls) == 1
    assert len(single_calls) == 0
    assert batched_calls[0]["probe_sizes_reth_wei"] == [
        10**17,
        10**18,
        2 * 10**18,
        5 * 10**18,
        20 * 10**18,
    ]
    assert ev_parity.rust_split_batched_calls == 1
    assert ev_parity.rust_split_evaluated_count == 5
    assert ev_parity.rust_split_parity_mismatches == 0
    assert ev_parity.rust_split_parity_diffs == ()
    assert type(ev_parity.rust_split_latency_us) is int
    assert type(ev_parity.rust_split_speedup_bps) is int
    parity_record = ev_parity.to_dict()
    assert parity_record["rust_split_batched_calls"] == 1
    assert ev_parity.compact_summary_dict()["rust_split_batched_calls"] == 1
    _assert_split_telemetry_is_pure_int(parity_record)

    # 2. Primary mode: ONE single batched FFI call produces the identical 5-size ladder!
    ev_primary = _split_eval(
        obs,
        tick_deltas_by_venue=deltas,
        rust_split_mode="primary",
        rust_split_bridge=bridge,
    )
    assert len(batched_calls) == 2
    assert len(single_calls) == 0
    assert ev_primary.rust_split_batched_calls == 1
    assert ev_primary.rust_split_evaluated_count == 5
    assert ev_primary.rust_split_parity_mismatches == 0
    assert ev_primary.split_routing_ladder == ev_parity.split_routing_ladder
    primary_record = ev_primary.to_dict()
    assert primary_record["rust_split_batched_calls"] == 1
    _assert_split_telemetry_is_pure_int(primary_record)

    # 3. Verify 0-wei zero-double-counting parity against raw lp_fee + protocol_fee in Rust!
    raw_pools: list[dict[str, Any]] = []
    for pool in obs.pools:
        entry: dict[str, Any] = {"usable": pool["usable"]}
        for key in (
            "venue",
            "orientation",
            "protocol",
            "tick",
            "tick_spacing",
            "liquidity",
            "sqrt_price_x96",
            "fee_pips",
            "protocol_fee",
            "fixed_sqrt_ratio_x128",
            "sqrt_ratio_raw",
            "fee_u64",
            "pool_id",
        ):
            if pool.get(key) is not None:
                entry[key] = pool[key]
        raw_pools.append(entry)
    c1_raw = next(p for p in raw_pools if p["venue"] == "univ4_eth_reth_c1acf514")
    assert c1_raw["fee_pips"] == 20_500
    assert c1_raw["protocol_fee"] == 4_097_000
    raw_resp = orig_batched(
        {
            "exchange_rate_wad": obs.exchange_rate_wad,
            "base_fee_wei": obs.base_fee_wei,
            "pools": raw_pools,
            "probe_sizes_reth_wei": [10**17, 10**18, 2 * 10**18, 5 * 10**18, 20 * 10**18],
            "incremental_leg_gas": DEFAULT_SHADOW_SPLIT_EXTRA_LEG_GAS,
            "tick_deltas_by_venue": {
                venue: [delta.to_dict() for delta in venue_deltas]
                for venue, venue_deltas in sorted(deltas.items())
            },
        }
    )
    raw_ladder = rust_split_ladder_from_response(
        raw_resp, (10**17, 10**18, 2 * 10**18, 5 * 10**18, 20 * 10**18)
    )
    assert raw_ladder == ev_parity.split_routing_ladder == ev_primary.split_routing_ladder

    summary = summarize_shadow_evaluations(
        [ev_parity, ev_primary],
        start_ledger=VirtualInventoryLedger(),
        end_ledger=ev_primary.ledger_after,
    )
    assert summary["rust_split_batched_calls"] == 2
    assert summary["rust_split_evaluated_count"] == 10
    assert summary["rust_split_parity_mismatches"] == 0
    _assert_split_telemetry_is_pure_int(summary)

    # 4. Preflight fails closed if optimize_cl_split_ladder returns malformed or errored output.
    class _BrokenBatchedBridge(_PythonSplitBridge):
        def optimize_cl_split_ladder(self, request: Any) -> dict[str, Any]:
            raise FastpathCallError("broken batched ladder")

    with pytest.raises(FastpathCallError, match="broken batched ladder"):
        preflight_rust_split_bridge(_BrokenBatchedBridge())

    class _MalformedBatchedBridge(_PythonSplitBridge):
        def optimize_cl_split_ladder(self, request: Any) -> dict[str, Any]:
            resp = self.optimize_cl_split(request)
            resp["ladder"].pop()
            return resp

    with pytest.raises(FastpathCallError, match="malformed"):
        preflight_rust_split_bridge(_MalformedBatchedBridge())


def test_real_rust_scan_tick_bitmaps_live_refresh_and_wave14_2word_parity(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Real FastpathBridge scan_tick_bitmaps parity on Wave 14 2-word bitmaps and live shadow."""
    bridge = _try_wave16_bridge()
    if bridge is None:
        pytest.skip("liboasis_core without Wave 16 batched split ladder + bitmap exports")

    # 1. Direct 2-word Wave 14 bitmap parity: c1acf514 -1435 cliff + univ3_100 15-tick bitmap!
    obs_26701700, _ = _block_26701700_protocol_fee_observation()
    pools_by_venue = {p["venue"]: p for p in obs_26701700.pools}
    bm_plan = build_bitmap_word_plan(pools_by_venue, words_per_venue=2)

    def _pack_words(ticks: tuple[int, ...], spacing: int) -> dict[int, int]:
        words: dict[int, int] = {}
        for tick in ticks:
            wpos, bpos = compute_tick_word_and_bit(tick, spacing)
            words[wpos] = words.get(wpos, 0) | (1 << bpos)
        return words

    # Include behind-active bits (1556, 1571 on univ3_100; -1230 on c1acf514) that MUST be masked!
    venue_words: dict[str, dict[int, int]] = {
        "univ3_100": _pack_words(
            (
                1_556,
                1_571,
                1_572,
                1_604,
                1_609,
                1_612,
                1_616,
                1_618,
                1_619,
                1_620,
                1_650,
                1_700,
                1_750,
                1_792,
                1_800,
                1_850,
                1_900,
            ),
            1,
        ),
        "univ3_500": _pack_words((1_560, 1_590, 1_690, 1_930, 2_870), 10),
        "univ4_eth_reth_c1acf514": _pack_words((-1_230, -1_435), 205),
        "univ4_eth_reth_e8cd99d0": _pack_words((-1_550, -1_660, -1_830, -3_570), 10),
    }
    pass2_raw = [
        (True, _word(venue_words[spec.venue].get(wp, 0)))
        for spec in bm_plan.venue_specs
        for wp in spec.word_positions
    ]
    audit = cross_check_rust_tick_bitmaps(bridge, bm_plan, pass2_raw, max_ticks_per_venue=8)
    assert audit is not None
    assert audit.rust_bitmap_scans == 1
    assert audit.rust_bitmap_parity_mismatches == 0
    assert audit.rust_bitmap_parity_diffs == ()
    assert type(audit.rust_bitmap_latency_ns) is int and audit.rust_bitmap_latency_ns >= 0
    assert audit.execution_eligible is False
    assert audit.release_permitted is False

    # 2. Full live shadow CLI run: --use-rust-kernel + --bitmap-refresh-blocks 3 (parity & primary)
    #    PLUS --rust-split-mode off (verifying bitmap scan runs whenever --use-rust-kernel is on!).
    panel_path = _write_panel(tmp_path)
    b1, b2, b3 = 26_694_373, 26_694_374, 26_694_375
    multicall_over, ticks_by_block = _bitmap_mega_burn_scenario()

    for mode in ("parity", "primary", "off"):
        out_dir = tmp_path / f"wave16_live_{mode}"
        node = FakeLiveNode(
            out_dir,
            heads=[
                _header(b1, SPLIT_BASE_FEE),
                _header(b2, SPLIT_BASE_FEE),
                _header(b3, SPLIT_BASE_FEE),
            ],
            multicall_over=multicall_over,
            tick_liquidity_by_block=ticks_by_block,
            max_requests=25,
        )
        rc = main(
            [
                "--panel",
                str(panel_path),
                "--out-dir",
                str(out_dir),
                "--rpc-url",
                RPC_URL,
                "--max-blocks",
                "3",
                "--max-requests",
                "25",
                "--min-interval-ms",
                "0",
                "--use-rust-kernel",
                "--rust-split-mode",
                mode,
                "--bitmap-refresh-blocks",
                "3",
                "--bitmap-words-per-venue",
                "2",
                "--bitmap-max-ticks-per-venue",
                "8",
                "--bitmap-ekubo-steps",
                "8",
            ],
            http_post=node,
            clock=lambda: 1_798_044_443_000,
            rust_bridge=bridge,
        )
        assert rc == 0
        cli_final = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        report = strict_json_loads((out_dir / REPORT_NAME).read_bytes())
        assert isinstance(report, dict)
        assert report["fault"] is None
        assert report["execution_eligible"] is False
        assert report["release_permitted"] is False
        assert "rust_bitmap_lib_path" in report["config"]

        blk1, blk2, blk3 = report["blocks"]
        # Block 1 (initial refresh) & Block 3 (bracket exit refresh): Rust bitmap scan ran!
        for refresh_blk in (blk1, blk3):
            assert refresh_blk["bitmap_refresh_count"] == 1
            assert refresh_blk["rust_bitmap_scans"] == 1
            assert refresh_blk["rust_bitmap_parity_mismatches"] == 0
            assert refresh_blk["rust_bitmap_parity_diffs"] == []
            assert type(refresh_blk["rust_bitmap_mean_latency_us"]) is int
            assert type(refresh_blk["rust_bitmap_max_latency_us"]) is int
            assert refresh_blk["bitmap_liquidity_cliffs"]["univ4_eth_reth_c1acf514"] == -1_435
            _assert_bitmap_telemetry_is_pure_int(refresh_blk)
            _assert_split_telemetry_is_pure_int(refresh_blk)
        # Block 2 (cache hit): 0 extra RPCs, 0 Rust bitmap scans!
        assert blk2["bitmap_cached_hit_blocks"] == 1
        assert blk2["rust_bitmap_scans"] == 0
        assert blk2["rust_bitmap_parity_mismatches"] == 0
        assert blk2["rust_bitmap_mean_latency_us"] is None
        assert blk2["rust_bitmap_max_latency_us"] is None

        summary = report["summary"]
        assert summary["rust_bitmap_scans"] == 2
        assert summary["rust_bitmap_parity_mismatches"] == 0
        assert type(summary["rust_bitmap_mean_latency_us"]) is int
        assert type(summary["rust_bitmap_max_latency_us"]) is int
        assert summary["rust_bitmap_max_latency_us"] >= summary["rust_bitmap_mean_latency_us"]
        expected_batched = 0 if mode == "off" else 3
        assert summary["rust_split_batched_calls"] == expected_batched
        assert summary["rust_split_parity_mismatches"] == 0
        _assert_bitmap_telemetry_is_pure_int(summary)
        _assert_split_telemetry_is_pure_int(summary)

        assert cli_final["rust_bitmap_scans"] == 2
        assert cli_final["rust_bitmap_parity_mismatches"] == 0
        assert type(cli_final["rust_bitmap_mean_latency_us"]) is int
        assert type(cli_final["rust_bitmap_max_latency_us"]) is int
        if mode != "off":
            assert cli_final["rust_split_batched_calls"] == 3
        _assert_bitmap_telemetry_is_pure_int(cli_final)


def test_rust_bitmap_mismatch_detection_when_fake_bridge_drops_one_tick(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fake Rust bridge dropping 1 initialized tick records rust_bitmap_parity_mismatches == 1."""
    real_bridge = _try_wave16_bridge()
    if real_bridge is None:
        pytest.skip("liboasis_core without Wave 16 batched split ladder + bitmap exports")

    class _DroppingTickBitmapBridge:
        """Delegates to real FastpathBridge except drops 1 initialized tick on univ3_100."""

        def __init__(self, inner: FastpathBridge, *, also_drop_total: bool = False) -> None:
            self._inner = inner
            self._also_drop_total = also_drop_total
            self.scan_calls: int = 0

        def evaluate_reth_burn(self, payload: Any) -> dict[str, Any]:
            return self._inner.evaluate_reth_burn(payload)

        def optimize_cl_split(self, request: Any) -> dict[str, Any]:
            return self._inner.optimize_cl_split(request)

        def optimize_cl_split_ladder(self, request: Any) -> dict[str, Any]:
            return self._inner.optimize_cl_split_ladder(request)

        def scan_tick_bitmaps(self, request: Any) -> dict[str, Any]:
            self.scan_calls += 1
            resp = self._inner.scan_tick_bitmaps(request)
            for item in resp["results"]:
                if item["venue"] == "univ3_100" and item["initialized_ticks"]:
                    item["initialized_ticks"] = item["initialized_ticks"][:-1]
                    if self._also_drop_total:
                        item["total_initialized_ticks_in_window"] -= 1
            return resp

    # 1. Direct cross-check catches 1 dropped tick (both with and without total count drift).
    obs_26701700, _ = _block_26701700_protocol_fee_observation()
    pools_by_venue = {p["venue"]: p for p in obs_26701700.pools}
    bm_plan = build_bitmap_word_plan(pools_by_venue, words_per_venue=2)
    wpos_100, bpos_100 = compute_tick_word_and_bit(1_572, 1)
    wpos_c1, bpos_c1 = compute_tick_word_and_bit(-1_435, 205)
    pass2_raw = [
        (
            True,
            _word(
                (1 << bpos_100)
                if (spec.venue == "univ3_100" and wp == wpos_100)
                else (
                    (1 << bpos_c1)
                    if (spec.venue == "univ4_eth_reth_c1acf514" and wp == wpos_c1)
                    else 0
                )
            ),
        )
        for spec in bm_plan.venue_specs
        for wp in spec.word_positions
    ]
    for also_drop_total in (False, True):
        fake = _DroppingTickBitmapBridge(real_bridge, also_drop_total=also_drop_total)
        audit = cross_check_rust_tick_bitmaps(fake, bm_plan, pass2_raw, max_ticks_per_venue=8)
        assert audit is not None
        assert audit.rust_bitmap_scans == 1
        assert audit.rust_bitmap_parity_mismatches == 1
        assert "univ3_100.initialized_ticks" in audit.rust_bitmap_parity_diffs
        if also_drop_total:
            assert "univ3_100.total_initialized_ticks_in_window" in audit.rust_bitmap_parity_diffs

    # Error / unsafe-flag resilience on parity scan.
    class _ErrorBitmapBridge:
        def scan_tick_bitmaps(self, request: Any) -> dict[str, Any]:
            raise FastpathCallError("bitmap scan boom")

    err_audit = cross_check_rust_tick_bitmaps(
        _ErrorBitmapBridge(), bm_plan, pass2_raw, max_ticks_per_venue=8
    )
    assert err_audit is not None
    assert err_audit.rust_bitmap_scans == 1
    assert err_audit.rust_bitmap_parity_mismatches == 4
    assert err_audit.rust_bitmap_parity_diffs == ("rust_error:FastpathCallError: bitmap scan boom",)

    req_dict = build_rust_tick_bitmap_scan_request(
        {
            spec.venue: VenueBitmapDiscovery(
                venue=spec.venue,
                protocol=spec.protocol,
                orientation=spec.orientation,
                tick_spacing=spec.tick_spacing,
                active_tick=spec.active_tick,
                word_positions=spec.word_positions,
                bitmap_words=(0,) * len(spec.word_positions),
                total_initialized_ticks_in_window=0,
                initialized_ticks=(),
                window_start_tick=spec.active_tick,
                window_end_tick=spec.active_tick,
                complete=True,
                status="ok",
            )
            for spec in bm_plan.venue_specs
        },
        max_ticks_per_venue=8,
    )
    assert len(req_dict["venues"]) == 4
    mismatches_unsafe, diffs_unsafe = diff_rust_tick_bitmap_scan(
        {"results": [], "execution_eligible": True, "release_permitted": False},
        {},
        {},
    )
    assert mismatches_unsafe == 1
    assert diffs_unsafe == ("response:unsafe_flags",)

    # Retain the first disagreement and lock before the next head poll.
    panel_path = _write_panel(tmp_path)
    b1, b2 = 26_694_373, 26_694_374
    multicall_over, ticks_by_block = _bitmap_mega_burn_scenario()
    out_dir = tmp_path / "bitmap_mismatch_live"
    node = FakeLiveNode(
        out_dir,
        heads=[_header(b1, SPLIT_BASE_FEE), _header(b2, SPLIT_BASE_FEE)],
        multicall_over={b1 - 1: multicall_over[b1 - 1], b2 - 1: multicall_over[b2 - 1]},
        tick_liquidity_by_block={b1 - 1: ticks_by_block[b1 - 1], b2 - 1: ticks_by_block[b2 - 1]},
        max_requests=20,
    )
    dropping_bridge = _DroppingTickBitmapBridge(real_bridge, also_drop_total=True)
    rc = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(out_dir),
            "--rpc-url",
            RPC_URL,
            "--max-blocks",
            "2",
            "--max-requests",
            "20",
            "--min-interval-ms",
            "0",
            "--use-rust-kernel",
            "--bitmap-refresh-blocks",
            "3",
            "--bitmap-words-per-venue",
            "2",
            "--bitmap-max-ticks-per-venue",
            "8",
            "--bitmap-ekubo-steps",
            "8",
        ],
        http_post=node,
        clock=lambda: 1_798_044_443_000,
        rust_bridge=dropping_bridge,
    )
    assert rc == 1
    cli_final = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    report = strict_json_loads((out_dir / REPORT_NAME).read_bytes())
    assert isinstance(report, dict)
    assert report["fault"]["error_type"] == "SafetyLocked"
    assert report["safety"]["status"] == "locked"
    assert "kernel_disagreement" in report["safety"]["reasons"]
    assert report["summary"]["virtual_fills_applied"] == 0
    assert report["requests_used"] == len(node.calls) == 6
    assert dropping_bridge.scan_calls == 1
    (blk1,) = report["blocks"]
    assert blk1["rust_bitmap_scans"] == 1
    assert blk1["rust_bitmap_parity_mismatches"] == 1
    assert "univ3_100.initialized_ticks" in blk1["rust_bitmap_parity_diffs"]
    assert blk1["safety"]["admitted"] is False
    assert report["summary"]["rust_bitmap_scans"] == 1
    assert report["summary"]["rust_bitmap_parity_mismatches"] == 1
    assert type(report["summary"]["rust_bitmap_mean_latency_us"]) is int
    assert type(report["summary"]["rust_bitmap_max_latency_us"]) is int
    assert cli_final["rust_bitmap_scans"] == 1
    assert cli_final["rust_bitmap_parity_mismatches"] == 1
    # Python discovery remained authoritative and still rescued the 20 rETH mega-burn!
    assert blk1["split_routing_ladder"][-1]["feasible"] is True
    assert blk1["split_routing_ladder"][-1]["is_split"] is True


def test_legacy_bridge_fallback_without_batched_ladder_or_bitmap_scan(
    tmp_path: Path,
) -> None:
    """Mock/legacy bridges lacking optimize_cl_split_ladder or scan_tick_bitmaps degrade cleanly."""
    obs = _split_obs_26694373()
    deltas = _split_tick_deltas_5_venue()

    # 1. Pure-Python legacy mock exposing ONLY optimize_cl_split (no batched ladder/bitmap scan).
    legacy_split = _PythonSplitBridge()
    assert not hasattr(legacy_split, "optimize_cl_split_ladder")
    assert not hasattr(legacy_split, "scan_tick_bitmaps")
    assert supports_batched_split_ladder(legacy_split) is False
    assert supports_rust_bitmap_scan(legacy_split) is False

    preflight_rust_split_bridge(legacy_split)
    assert len(legacy_split.requests) == 1
    legacy_split.requests.clear()

    ev_parity = _split_eval(
        obs,
        tick_deltas_by_venue=deltas,
        rust_split_mode="parity",
        rust_split_bridge=legacy_split,
    )
    assert len(legacy_split.requests) == 1
    assert ev_parity.rust_split_batched_calls == 0
    assert ev_parity.rust_split_evaluated_count == 5
    assert ev_parity.rust_split_parity_mismatches == 0

    ev_primary = _split_eval(
        obs,
        tick_deltas_by_venue=deltas,
        rust_split_mode="primary",
        rust_split_bridge=legacy_split,
    )
    assert len(legacy_split.requests) == 2
    assert ev_primary.rust_split_batched_calls == 0
    assert ev_primary.rust_split_evaluated_count == 5
    assert ev_primary.split_routing_ladder == ev_parity.split_routing_ladder

    summary = summarize_shadow_evaluations(
        [ev_parity, ev_primary],
        start_ledger=VirtualInventoryLedger(),
        end_ledger=ev_primary.ledger_after,
    )
    assert summary["rust_split_batched_calls"] == 0
    assert summary["rust_bitmap_scans"] == 0
    assert summary["rust_bitmap_parity_mismatches"] == 0
    assert summary["rust_bitmap_mean_latency_us"] is None
    assert summary["rust_bitmap_max_latency_us"] is None
    _assert_split_telemetry_is_pure_int(summary)

    # 2. Live shadow monitor with custom mock burn + split bridges lacking scan_tick_bitmaps
    #    handles bitmap refresh blocks cleanly without raising!
    class _LegacyBurnAndSplitBridge(_PythonSplitBridge):
        def evaluate_reth_burn(self, payload: Any) -> dict[str, Any]:
            # Not triggered when observed_burns is empty and idle collateral is evaluated only
            # with a valid bridge: return minimal fail-closed regime response if invoked.
            real = _try_split_bridge(require_reth_burn=True)
            if real is not None:
                return real.evaluate_reth_burn(payload)
            raise FastpathCallError("no native reth_burn")

    real_bridge = _try_split_bridge(require_reth_burn=True)
    if real_bridge is not None:
        panel_path = _write_panel(tmp_path)
        b1 = 26_694_373
        multicall_over, ticks_by_block = _bitmap_mega_burn_scenario()
        out_dir = tmp_path / "legacy_bridge_bitmap_run"
        node = FakeLiveNode(
            out_dir,
            heads=[_header(b1, SPLIT_BASE_FEE)],
            multicall_over={b1 - 1: multicall_over[b1 - 1]},
            tick_liquidity_by_block={b1 - 1: ticks_by_block[b1 - 1]},
            max_requests=15,
        )
        legacy_combined = _LegacyBurnAndSplitBridge()
        report = run_live_shadow(
            panel_path,
            out_dir,
            rpc_url=RPC_URL,
            max_blocks=1,
            max_requests=15,
            min_interval_ms=0,
            use_rust_kernel=True,
            rust_bridge=legacy_combined,
            rust_split_mode="parity",
            rust_split_bridge=legacy_combined,
            bitmap_refresh_blocks=3,
            http_post=node,
            clock=lambda: 1_798_044_443_000,
            emit_line=lambda _: None,
        )
        assert report["fault"] is None
        assert report["summary"]["rust_split_batched_calls"] == 0
        assert report["summary"]["rust_split_parity_mismatches"] == 0
        assert report["summary"]["rust_bitmap_scans"] == 0
        assert report["summary"]["rust_bitmap_parity_mismatches"] == 0
        assert report["summary"]["rust_bitmap_mean_latency_us"] is None
        assert report["summary"]["rust_bitmap_max_latency_us"] is None

        # 3. Simulated pre-Wave-16 FastpathBridge (missing new C symbols) degrades cleanly!
        saved_lad = real_bridge._optimize_cl_split_ladder_fn
        saved_bm = real_bridge._scan_tick_bitmaps_fn
        try:
            real_bridge._optimize_cl_split_ladder_fn = None
            real_bridge._scan_tick_bitmaps_fn = None
            assert supports_batched_split_ladder(real_bridge) is False
            assert supports_rust_bitmap_scan(real_bridge) is False
            preflight_rust_split_bridge(real_bridge)
            ev_fb = _split_eval(
                obs,
                tick_deltas_by_venue=deltas,
                rust_split_mode="parity",
                rust_split_bridge=real_bridge,
            )
            assert ev_fb.rust_split_batched_calls == 0
            assert ev_fb.rust_split_parity_mismatches == 0
            assert ev_fb.rust_split_evaluated_count == 5
        finally:
            real_bridge._optimize_cl_split_ladder_fn = saved_lad
            real_bridge._scan_tick_bitmaps_fn = saved_bm

        # Invalid rust_bitmap_bridge fails closed before any I/O.
        with pytest.raises(TypeError, match="scan_tick_bitmaps"):
            run_live_shadow(
                panel_path,
                tmp_path / "bad_bm_bridge",
                rpc_url=RPC_URL,
                rust_bitmap_bridge=object(),  # type: ignore[arg-type]
            )


# --------------------------------------------------------------------------- Wave 23 multitick


@pytest.mark.parametrize(
    "kwargs",
    [
        {"direct_quote_mode": "bogus"},
        {"direct_quote_mode": 123},
        {"direct_quote_max_ticks_per_pool": 0},
        {"direct_quote_max_ticks_per_pool": 65},
        {"direct_quote_max_ticks_per_pool": True},
        {
            "direct_quote_mode": "multitick",
            "capture_direct_quotes": False,
            "direct_quote_sizes_wei": (10**15, 10**17),
            "pricing_mode": "block",
            "read_adjacent_ticks": True,
        },
        {
            "direct_quote_mode": "multitick",
            "capture_direct_quotes": True,
            "direct_quote_sizes_wei": None,
            "pricing_mode": "block",
            "read_adjacent_ticks": True,
        },
        {
            "direct_quote_mode": "multitick",
            "capture_direct_quotes": True,
            "direct_quote_sizes_wei": (10**15, 10**17),
            "pricing_mode": "block",
            "read_adjacent_ticks": False,
            "bitmap_refresh_blocks": 0,
        },
        {
            "direct_quote_mode": "multitick",
            "capture_direct_quotes": True,
            "direct_quote_sizes_wei": (10**15, 10**17),
            "pricing_mode": "pre_state",
            "read_adjacent_ticks": True,
        },
        {
            "direct_quote_mode": "multitick",
            "capture_direct_quotes": True,
            "direct_quote_sizes_wei": (10**15, 10**17),
            "pricing_mode": "block",
            "v4_orientation": "reth_weth",
            "read_adjacent_ticks": True,
        },
    ],
)
def test_direct_quote_mode_multitick_refuses_invalid_config_before_io(
    tmp_path: Path, kwargs: dict[str, Any]
) -> None:
    out_dir = tmp_path / "bad_multitick"
    with pytest.raises(ValueError):
        run_live_shadow(tmp_path / "no-panel", out_dir, **kwargs)
    assert not out_dir.exists()


@pytest.mark.parametrize(
    "extra_args",
    [
        [
            "--capture-direct-quotes",
            "--pricing-mode",
            "block",
            "--direct-quote-sizes-wei",
            "standard",
            "--direct-quote-mode",
            "multitick",
            "--no-read-adjacent-ticks",
            "--bitmap-refresh-blocks",
            "0",
        ],
        [
            "--capture-direct-quotes",
            "--pricing-mode",
            "block",
            "--direct-quote-mode",
            "multitick",
            "--read-adjacent-ticks",
        ],
    ],
)
def test_direct_quote_mode_multitick_cli_refuses_invalid_combos_before_io(
    tmp_path: Path, extra_args: list[str]
) -> None:
    out_dir = tmp_path / "cli_bad_multitick"
    rc = main(
        [
            "--panel",
            str(tmp_path / "no-panel"),
            "--out-dir",
            str(out_dir),
            "--rpc-url",
            RPC_URL,
            *extra_args,
        ]
    )
    assert rc == 2
    assert not out_dir.exists()


def test_direct_quote_mode_multitick_cli_adjacent_and_bitmap_unlock_e8_and_order_io(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI multitick capture writes plan before chainId and frame after ticks / before logs."""
    panel_path = _write_panel(tmp_path)
    e8_liq = 12_664_809_691_715_895_223
    e8_sqrt = uniswap_tick_to_sqrt_price_x96(-1_530) + (
        -((-(2_515_809_146_609_446 << 96)) // e8_liq)
    )
    base = _block_26694373_multicall_kwargs()
    base.update(v4_2_liq=e8_liq, v4_2_tick=-1_526, v4_2_sqrt=e8_sqrt)
    e8_l1 = 260_000_000_000_000_000_000
    e8_l2 = 1_400_000_000_000_000_000_000
    ek_l0 = int(base["ekubo_liq"])
    ek_l1 = ek_l0 + 1_200_000_000_000_000_000_000
    ticks = {
        "univ3_100": {},
        "univ3_500": {},
        "univ4_eth_reth_e8cd99d0": {
            -1_530: (abs(e8_liq - e8_l1), e8_liq - e8_l1),
            -1_540: (abs(e8_l1 - e8_l2), e8_l1 - e8_l2),
            -1_560: (e8_l2, e8_l2),
        },
        "univ4_eth_reth_c1acf514": {
            -1_435: (int(base["v4_liq"]), int(base["v4_liq"])),
        },
        EKUBO_ETH_RETH_VENUE: {
            -154_000: (abs(ek_l0 - ek_l1), ek_l0 - ek_l1),
            -156_000: (ek_l1, ek_l1),
        },
    }
    expected_plan = multitick_ladder_plan(10**17, STANDARD_SIZES_WEI, max_ticks_per_pool=6)
    b1, b2 = 26_700_300, 26_700_301

    # 1. Adjacent-tick multitick mode (0 extra RPC calls).
    out_adj = tmp_path / "mt_adj"
    plan_adj = out_adj / "direct_quote_plan.json"
    saved_adj: dict[str, bytes] = {}

    def observe_adj(call_id: int, method: str, _params: list[Any]) -> None:
        if method == "eth_chainId":
            saved_adj["plan"] = plan_adj.read_bytes()
        elif method == "eth_getLogs":
            name = f"{call_id - 1:03d}.json"
            saved_adj[name] = (out_adj / "direct-quotes" / name).read_bytes()

    node_adj = FakeLiveNode(
        out_adj,
        heads=[_header(b1, FEE_LOW), _header(b2, FEE_LOW)],
        multicall_over={b1: dict(base), b2: dict(base)},
        tick_liquidity_by_venue=ticks,
        max_requests=10,
        on_call=observe_adj,
    )
    rc_adj = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(out_adj),
            "--rpc-url",
            RPC_URL,
            "--max-blocks",
            "2",
            "--max-requests",
            "10",
            "--min-interval-ms",
            "0",
            "--pricing-mode",
            "block",
            "--capture-direct-quotes",
            "--direct-quote-sizes-wei",
            "standard",
            "--direct-quote-mode",
            "multitick",
            "--direct-quote-max-ticks-per-pool",
            "6",
            "--read-adjacent-ticks",
            "--adjacent-tick-steps",
            "8",
            "--no-split-routing",
        ],
        http_post=node_adj,
    )
    assert rc_adj == 0
    cli_adj = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert cli_adj["direct_quote_mode"] == "multitick"
    assert cli_adj["direct_quote_max_ticks_per_pool"] == 6
    assert saved_adj["plan"] == canonical_json(expected_plan)
    assert sorted(saved_adj) == ["003.json", "006.json", "plan"]
    rep_adj = json.loads((out_adj / REPORT_NAME).read_bytes())
    assert rep_adj["config"]["direct_quote_plan"]["schema"] == MULTITICK_PLAN_SCHEMA
    assert rep_adj["config"]["direct_quote_plan"]["plan_sha256"] == expected_plan["plan_sha256"]
    dc0 = rep_adj["blocks"][0]["direct_quote_capture"]
    assert dc0["ladder"]["schema"] == MULTITICK_LADDER_SCHEMA
    assert dc0["state_evidence_id"] == dc0["tick_evidence_id"] == 3
    assert dc0["logs_evidence_id"] == 4
    # 0.05 rETH fixed rung on 0xe8cd99d0 is quoted across ticks!
    lvl_005 = next(lv for lv in dc0["ladder"]["levels"] if lv["reth_out_wei"] == str(5 * 10**16))
    e8_005 = next(
        q_row for q_row in lvl_005["quotes"] if q_row["venue"] == "univ4_eth_reth_e8cd99d0"
    )
    assert e8_005["status"] == "quoted"
    assert e8_005["ticks_crossed"] >= 1

    # 2. Bitmap-refresh multitick mode (Block 0 refreshes Pass 2+3 pinned to blockHash; B1 hit).
    out_bm = tmp_path / "mt_bm"
    saved_bm: dict[str, bytes] = {}

    def observe_bm(call_id: int, method: str, _params: list[Any]) -> None:
        if method == "eth_getLogs":
            name = f"{call_id - 1:03d}.json"
            saved_bm[name] = (out_bm / "direct-quotes" / name).read_bytes()

    node_bm = FakeLiveNode(
        out_bm,
        heads=[_header(b1, FEE_LOW), _header(b2, FEE_LOW)],
        multicall_over={b1: dict(base), b2: dict(base)},
        tick_liquidity_by_venue=ticks,
        max_requests=15,
        on_call=observe_bm,
    )
    rc_bm = main(
        [
            "--panel",
            str(panel_path),
            "--out-dir",
            str(out_bm),
            "--rpc-url",
            RPC_URL,
            "--max-blocks",
            "2",
            "--max-requests",
            "15",
            "--min-interval-ms",
            "0",
            "--pricing-mode",
            "block",
            "--capture-direct-quotes",
            "--direct-quote-sizes-wei",
            "standard",
            "--direct-quote-mode",
            "multitick",
            "--direct-quote-max-ticks-per-pool",
            "6",
            "--bitmap-refresh-blocks",
            "3",
            "--no-split-routing",
        ],
        http_post=node_bm,
    )
    assert rc_bm == 0
    capsys.readouterr()
    assert sorted(saved_bm) == ["005.json", "008.json"]
    rep_bm = json.loads((out_bm / REPORT_NAME).read_bytes())
    assert rep_bm["blocks"][0]["direct_quote_capture"]["state_evidence_id"] == 3
    assert rep_bm["blocks"][0]["direct_quote_capture"]["tick_evidence_id"] == 5
    assert rep_bm["blocks"][0]["direct_quote_capture"]["logs_evidence_id"] == 6
    assert rep_bm["blocks"][1]["direct_quote_capture"]["state_evidence_id"] == 8
    assert rep_bm["blocks"][1]["direct_quote_capture"]["tick_evidence_id"] == 8
    assert rep_bm["blocks"][1]["direct_quote_capture"]["logs_evidence_id"] == 9
    # Every eth_call (including Pass 2 bitmap words and Pass 3 exact ticks) is blockHash-pinned!
    eth_calls = [params for method, params in node_bm.calls if method == "eth_call"]
    assert len(eth_calls) == 4
    assert all(
        isinstance(params[1], dict) and params[1].get("requireCanonical") is True
        for params in eth_calls
    )
