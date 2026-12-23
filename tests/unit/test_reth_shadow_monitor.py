"""Offline unit tests for rETH burn live shadow monitor and CLI (synthetic transports only)."""

import json
import math
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

import httpx
import pytest
from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode

from oasis_agent.fastpath.burn_competition import (
    BURN_PANEL_SCHEMA,
    ETHER_DEPOSITED_TOPIC0,
    RETH_TOKEN,
    TOKENS_BURNED_TOPIC0,
    WETH,
    compute_panel_sha256,
    load_burn_panel,
)
from oasis_agent.fastpath.burn_win_model import BurnWinModel, fit_win_model
from oasis_agent.fastpath.inventory_regime import (
    WAD,
    ExecutionMode,
    InventoryRiskPolicy,
    calibrated_reth_gas_profile,
)
from oasis_agent.fastpath.reth_shadow_monitor import (
    DEFAULT_ETH_BALANCE_WEI,
    DEFAULT_MIN_DUST_SENTINEL_WEI,
    DEFAULT_REBALANCE_BASE_FEE_CEILING_WEI,
    DEFAULT_REBALANCE_GAS,
    DEFAULT_REBALANCE_TRIGGER_RETH_WEI,
    DEFAULT_RETH_BALANCE_WEI,
    NOT_APPLIED_FILL_STATUS,
    SHADOW_ONLY_FILL_STATUS,
    SHADOW_REPORT_SCHEMA,
    TRACKED_BURNER_ADDRESS,
    BlockObservation,
    ObservedBurn,
    VirtualInventoryLedger,
    build_shadow_report,
    evaluate_live_block,
    select_shadow_gas_profile,
    summarize_shadow_evaluations,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts.run_reth_burn_live_shadow import (
    LEDGER_NAME,
    MULTICALL3,
    REPORT_NAME,
    SEL_AGGREGATE3,
    SOURCE_ALIAS,
    STOP_FILE_NAME,
    UNIV3_POOLS,
    UNIV4_DOMINANT_POOL_ID,
    UNIV4_STATE_VIEW,
    MalformedResponse,
    ShadowMonitorFault,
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
        VirtualInventoryLedger(reth_balance_wei=True)  # type: ignore[arg-type]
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
    v3_liq_100: int = 10**22,
    v3_liq_500: int = 10**21,
    v4_ok: bool = True,
    v4_sqrt: int | None = None,
    v4_lp_fee: int = 100,
    v4_liq: int = 10**22,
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
    items: list[tuple[bool, bytes]] = [
        (True, _word(pricing_block if override_block is None else override_block)),
        (True, _word(exchange_rate)),
        (True, _word(total_collateral)),
        # UniV3 100 bps pool
        (True, _addr_word(override_token0)),
        (True, _addr_word(WETH)),
        (True, _word(override_fee_100)),
        (True, _word(sqrt_100) + _int_word(-10) + _word(0) * 5),
        (True, _word(v3_liq_100)),
        # UniV3 500 bps pool
        (True, _addr_word(RETH_TOKEN)),
        (True, _addr_word(WETH)),
        (True, _word(500)),
        (True, _word(sqrt_500) + _int_word(-12) + _word(0) * 5),
        (True, _word(v3_liq_500)),
        # UniV4 StateView
        (
            v4_ok,
            (_word(sqrt_v4) + _int_word(-1600) + _word(0) + _word(v4_lp_fee)) if v4_ok else b"",
        ),
        (v4_ok, _word(v4_liq) if v4_ok else b""),
    ]
    if fail_index is not None:
        items[fail_index] = (False, b"")
    return items


def _encode_aggregate3_return(items: list[tuple[bool, bytes]]) -> str:
    return "0x" + abi_encode(["(bool,bytes)[]"], [items]).hex()


def test_multicall_subcalls_allow_failure_and_v4_graceful_handling() -> None:
    calls = build_block_subcalls()
    encoded = encode_aggregate3(calls)
    assert encoded.startswith("0x" + SEL_AGGREGATE3.hex())
    (decoded_calls,) = abi_decode(["(address,bool,bytes)[]"], bytes.fromhex(encoded[2:])[4:])
    # Last 2 subcalls are UniV4 StateView with allowFailure=True; all earlier are False.
    assert len(decoded_calls) == 15
    assert all(item[1] is False for item in decoded_calls[:-2])
    assert all(
        item[0].lower() == UNIV4_STATE_VIEW and item[1] is True for item in decoded_calls[-2:]
    )

    # 1. V4 beats V3 when valid & cheaper.
    ret_v4_best = _build_multicall_returns(100, v4_ok=True)
    parsed = parse_multicall_state(
        100, decode_aggregate3_raw(_encode_aggregate3_return(ret_v4_best), len(calls))
    )
    assert parsed["best_dex_venue"] == "univ4_stateview"

    # 2. V4 subcall fails (allowFailure=True) -> block succeeds, UniV3 selected!
    ret_v4_fail = _build_multicall_returns(100, v4_ok=False)
    parsed_fallback = parse_multicall_state(
        100, decode_aggregate3_raw(_encode_aggregate3_return(ret_v4_fail), len(calls))
    )
    assert parsed_fallback["best_dex_venue"] == "univ3_100"
    assert parsed_fallback["pools"][-1]["status"] == "subcall_failed"
    assert parsed_fallback["pools"][-1]["usable"] is False

    # 3. V4 orientation mismatch (price inverted -> ~0.85 instead of ~1.18) -> rejected safely!
    ret_v4_wrong_orient = _build_multicall_returns(
        100, v4_sqrt=_sqrt_for_wad(EXCHANGE_RATE, invert=False)
    )
    parsed_sanity = parse_multicall_state(
        100, decode_aggregate3_raw(_encode_aggregate3_return(ret_v4_wrong_orient), len(calls))
    )
    assert parsed_sanity["pools"][-1]["status"] == "orientation_or_price_sanity_mismatch"
    assert parsed_sanity["pools"][-1]["usable"] is False
    assert parsed_sanity["best_dex_venue"] == "univ3_100"

    # 4. Mandatory subcall failure faults one-shot.
    ret_mandatory_fail = _build_multicall_returns(100, fail_index=1)
    with pytest.raises(ShadowMonitorFault) as exc_info:
        parse_multicall_state(100, ret_mandatory_fail)
    assert exc_info.value.error_type == "SubcallFailed"

    # 5. Block number mismatch faults one-shot.
    with pytest.raises(ShadowMonitorFault) as exc_info2:
        parse_multicall_state(100, _build_multicall_returns(100, override_block=99))
    assert exc_info2.value.error_type == "BlockNumberMismatch"

    # 6. Token mismatch faults one-shot.
    with pytest.raises(ShadowMonitorFault) as exc_info3:
        parse_multicall_state(100, _build_multicall_returns(100, override_token0=WETH))
    assert exc_info3.value.error_type == "PoolTokenMismatch"

    # 7. Fee mismatch faults one-shot.
    with pytest.raises(ShadowMonitorFault) as exc_info4:
        parse_multicall_state(100, _build_multicall_returns(100, override_fee_100=3000))
    assert exc_info4.value.error_type == "PoolFeeMismatch"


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
        multicall_over: dict[int, dict[str, Any]] | None = None,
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
        self.multicall_over = multicall_over or {}
        self.chain_id_hex = chain_id_hex
        self.policy = (BudgetPolicy(SOURCE_ALIAS, max_requests, min_interval_ms),)
        self.fail_on_call = fail_on_call or {}
        self.on_call = on_call
        self.calls: list[tuple[str, list[Any]]] = []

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
            pricing_block = int(params[1], 16)
            over = self.multicall_over.get(pricing_block, {})
            result = _encode_aggregate3_return(_build_multicall_returns(pricing_block, **over))
        elif method == "eth_getLogs":
            block_num = int(params[0]["fromBlock"], 16)
            assert int(params[0]["toBlock"], 16) == block_num
            result = self.logs_by_block.get(block_num, [])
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
        now=_fixed_now,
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
    assert report["config"]["univ4_pool_id"] == UNIV4_DOMINANT_POOL_ID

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
