"""Differential 0-wei parity and fail-closed safety tests for the Rust rETH burn kernel."""

import ctypes
import itertools
import json
import statistics
import time
from decimal import Decimal
from typing import Any

import pytest

from oasis_agent.fastpath.bridge import (
    FastpathBridge,
    FastpathCallError,
    FastpathUnavailableError,
)
from oasis_agent.fastpath.burn_competition import (
    BURN_PANEL_SCHEMA,
    RETH_TOKEN,
    TOKENS_BURNED_TOPIC0,
    WETH,
    compute_panel_sha256,
    load_burn_panel,
)
from oasis_agent.fastpath.burn_win_model import (
    BurnWinModel,
    WinClass,
    decide_with_win_model,
    fit_win_model,
)
from oasis_agent.fastpath.inventory_regime import (
    ExecutionMode,
    GasProfile,
    InventoryRiskPolicy,
    InventoryState,
    RegimeDecision,
    RethBurnOpportunity,
    evaluate_inventory_vs_atomic_regime,
)

WAD = 10**18
GWEI = 10**9
PROTOCOL_RATE = 1_178_000_000_000_000_000
INV_ADDR = "0x000000003f645570b6f04a9db0f0623c96a2b081"
ATM_ADDR = "0x" + f"{0xA1:040x}"


@pytest.fixture(scope="module")
def bridge() -> FastpathBridge:
    try:
        instance = FastpathBridge()
    except FastpathUnavailableError as exc:
        pytest.skip(f"liboasis_core shared library not built: {exc}")
    if getattr(instance._cdll, "oasis_evaluate_reth_burn_json", None) is None:
        pytest.skip("liboasis_core is missing oasis_evaluate_reth_burn_json export")
    return instance


def _opp_to_dict(opp: RethBurnOpportunity) -> dict[str, Any]:
    return {
        "chain_id": opp.chain_id,
        "block_number": opp.block_number,
        "base_fee_wei": opp.base_fee_wei,
        "minipool_count": opp.minipool_count,
        "reth_burn_amount_wei": opp.reth_burn_amount_wei,
        "protocol_exchange_rate_wad": opp.protocol_exchange_rate_wad,
        "secondary_dex_rate_wad": opp.secondary_dex_rate_wad,
        "eth_price_usd_micros": opp.eth_price_usd_micros,
        "expected_fills_per_rebalance": opp.expected_fills_per_rebalance,
        "expected_hold_seconds": opp.expected_hold_seconds,
        "competitor_bribe_share_bps": opp.competitor_bribe_share_bps,
    }


def _state_to_dict(state: InventoryState) -> dict[str, Any]:
    return {
        "reth_balance_wei": state.reth_balance_wei,
        "eth_balance_wei": state.eth_balance_wei,
        "cumulative_burned_reth_wei": state.cumulative_burned_reth_wei,
        "unrebalanced_fill_count": state.unrebalanced_fill_count,
        "last_rebal_timestamp_s": state.last_rebal_timestamp_s,
    }


def _policy_to_dict(policy: InventoryRiskPolicy) -> dict[str, Any]:
    return {
        "max_inventory_eth_wei": policy.max_inventory_eth_wei,
        "min_dust_sentinel_wei": policy.min_dust_sentinel_wei,
        "max_basis_stress_bps": policy.max_basis_stress_bps,
        "max_unrebalanced_fills": policy.max_unrebalanced_fills,
        "target_rebal_base_fee_wei": policy.target_rebal_base_fee_wei,
        "annual_staking_carry_bps": policy.annual_staking_carry_bps,
        "annual_capital_cost_bps": policy.annual_capital_cost_bps,
        "min_net_profit_wei": policy.min_net_profit_wei,
        "max_bribe_share_bps": policy.max_bribe_share_bps,
    }


def _assert_regime_exact_parity(rust_regime: dict[str, Any], py_regime: RegimeDecision) -> None:
    assert rust_regime["mode"] == py_regime.mode.value
    assert rust_regime["recommended_inventory_reth_wei"] == py_regime.recommended_inventory_reth_wei
    assert rust_regime["recommended_atomic_reth_wei"] == py_regime.recommended_atomic_reth_wei
    assert rust_regime["gross_spread_wei"] == py_regime.gross_spread_wei
    assert rust_regime["atomic_gas_cost_wei"] == py_regime.atomic_gas_cost_wei
    assert rust_regime["inventory_gas_cost_wei"] == py_regime.inventory_gas_cost_wei
    assert rust_regime["gas_advantage_wei"] == py_regime.gas_advantage_wei
    assert rust_regime["amortized_rebal_cost_wei"] == py_regime.amortized_rebal_cost_wei
    assert rust_regime["net_carry_and_risk_wei"] == py_regime.net_carry_and_risk_wei
    assert rust_regime["atomic_max_bribe_wei"] == py_regime.atomic_max_bribe_wei
    assert rust_regime["inventory_max_bribe_wei"] == py_regime.inventory_max_bribe_wei
    assert rust_regime["bid_advantage_wei"] == py_regime.bid_advantage_wei
    assert rust_regime["base_fee_flip_wei"] == py_regime.base_fee_flip_wei
    assert rust_regime["recommended_bribe_wei"] == py_regime.recommended_bribe_wei
    assert rust_regime["expected_net_profit_wei"] == py_regime.expected_net_profit_wei
    assert rust_regime["rejection_reasons"] == list(py_regime.rejection_reasons)


def _build_win_model(
    spec: list[tuple[str, int, int, int]],
    *,
    min_trials: int = 1,
) -> BurnWinModel:
    burns: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []
    sampled: set[str] = set()
    n = 0
    for burner, reth_wei, base_fee, count in spec:
        for _ in range(count):
            n += 1
            tx_hash = "0x" + f"{n:064x}"
            burns.append(
                {
                    "block_number": 1_000 + n,
                    "tx_hash": tx_hash,
                    "tx_index": 0,
                    "log_index": 1,
                    "burner": burner,
                    "reth_wei": str(reth_wei),
                    "eth_wei": str(reth_wei * 11 // 10),
                    "base_fee_wei": str(base_fee),
                }
            )
            if burner not in sampled:
                sampled.add(burner)
                logs = [{"address": RETH_TOKEN, "topic0": TOKENS_BURNED_TOPIC0}]
                if burner == ATM_ADDR:
                    logs.insert(0, {"address": WETH, "topic0": "0x" + "dd" * 32})
                receipts.append(
                    {
                        "tx_hash": tx_hash,
                        "block_number": 1_000 + n,
                        "status": 1,
                        "from": burner,
                        "to": "0x" + f"{0xC0DE:040x}",
                        "gas_used": 200_000,
                        "effective_gas_price_wei": str(base_fee),
                        "base_fee_wei": str(base_fee),
                        "priority_fee_wei": "0",
                        "logs": logs,
                    }
                )
    raw: dict[str, Any] = {
        "schema": BURN_PANEL_SCHEMA,
        "chain_id": 1,
        "source": "https://example.invalid",
        "head_block": 9_000,
        "head_block_hash": "0x" + "ab" * 32,
        "from_block": 1_000,
        "to_block": 9_000,
        "retrieved_at": "2026-12-23T08:00:00Z",
        "requests_used": 1,
        "rpc_cost_usd": "0",
        "fault": None,
        "tracked_burner": INV_ADDR,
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
    raw["panel_sha256"] = compute_panel_sha256(raw)
    return fit_win_model(load_burn_panel(raw), min_trials=min_trials)


def test_dense_regime_grid_zero_wei_parity(bridge: FastpathBridge) -> None:
    """Prove 0-wei parity across a dense (size x base_fee x spread x minipools x state) grid."""
    policy = InventoryRiskPolicy(max_inventory_eth_wei=5 * WAD)
    policy_dict = _policy_to_dict(policy)

    sizes_reth_wei = (
        0,
        5 * 10**15,
        52_680_000_000_000_000,
        1 * WAD,
        20_370_000_000_000_000_000,  # > u64::MAX!
    )
    base_fees_wei = (
        0,
        50_000_000,
        100_000_000,
        200_000_000,
        300_000_000,
        600_000_000,
        2_000_000_000,
    )
    spreads_bps = (0, 5, 20, 50, 51, 80)
    minipool_counts = (0, 1, 2, 5, 8)
    states = (
        InventoryState(reth_balance_wei=0, eth_balance_wei=0),
        InventoryState(reth_balance_wei=1, eth_balance_wei=1 * WAD),
        InventoryState(reth_balance_wei=1 * WAD + 1, eth_balance_wei=2 * WAD),
        InventoryState(reth_balance_wei=2 * WAD + 1, eth_balance_wei=4 * WAD),
    )

    seen_modes: set[str] = set()
    evaluated = 0
    for size, fee, spread_bps, mp, state in itertools.product(
        sizes_reth_wei, base_fees_wei, spreads_bps, minipool_counts, states
    ):
        dex_rate = PROTOCOL_RATE - (PROTOCOL_RATE * spread_bps) // 10_000
        opp = RethBurnOpportunity(
            chain_id=1,
            block_number=21_500_000,
            base_fee_wei=fee,
            minipool_count=mp,
            reth_burn_amount_wei=size,
            protocol_exchange_rate_wad=PROTOCOL_RATE,
            secondary_dex_rate_wad=dex_rate,
            eth_price_usd_micros=3_200_000_000,
        )
        py_regime = evaluate_inventory_vs_atomic_regime(opp, state, policy)
        rust = bridge.evaluate_reth_burn(
            {
                "opportunity": _opp_to_dict(opp),
                "state": _state_to_dict(state),
                "policy": policy_dict,
            }
        )

        assert rust["execution_eligible"] is False
        assert rust["release_permitted"] is False
        _assert_regime_exact_parity(rust["regime"], py_regime)

        # Without win_override/bribe_override, top-level decision matches regime bit-for-bit.
        assert rust["mode"] == py_regime.mode.value
        assert rust["regime_mode"] == py_regime.mode.value
        assert rust["recommended_inventory_reth_wei"] == py_regime.recommended_inventory_reth_wei
        assert rust["recommended_atomic_reth_wei"] == py_regime.recommended_atomic_reth_wei
        assert rust["recommended_bribe_wei"] == py_regime.recommended_bribe_wei
        assert rust["expected_net_profit_wei"] == py_regime.expected_net_profit_wei
        assert rust["reasons"] == list(py_regime.rejection_reasons)

        seen_modes.add(rust["mode"])
        evaluated += 1

    assert evaluated == 5 * 7 * 6 * 5 * 4
    assert seen_modes == {"pure_atomic", "light_inventory", "hybrid_split", "reject"}


def test_positive_carry_custom_gas_and_boundary_policies_parity(bridge: FastpathBridge) -> None:
    """Verify 0-wei parity across carry signs, custom gas_profile aliases, and boundary policies."""
    state_inv = InventoryState(reth_balance_wei=1 * WAD + 1, eth_balance_wei=2 * WAD)
    state_dust = InventoryState(reth_balance_wei=1, eth_balance_wei=2 * WAD)

    policy_variants = (
        InventoryRiskPolicy(
            max_inventory_eth_wei=5 * WAD,
            annual_staking_carry_bps=500,
            annual_capital_cost_bps=300,
        ),
        InventoryRiskPolicy(
            max_inventory_eth_wei=5 * WAD,
            annual_staking_carry_bps=400,
            annual_capital_cost_bps=400,
        ),
        InventoryRiskPolicy(
            max_inventory_eth_wei=5 * WAD,
            max_bribe_share_bps=0,
            min_net_profit_wei=0,
        ),
        InventoryRiskPolicy(
            max_inventory_eth_wei=5 * WAD,
            min_dust_sentinel_wei=100,
            target_rebal_base_fee_wei=0,
        ),
    )
    opp_variants = (
        RethBurnOpportunity(
            chain_id=1,
            block_number=21_500_000,
            base_fee_wei=150_000_000,
            minipool_count=1,
            reth_burn_amount_wei=52_680_000_000_000_000,
            protocol_exchange_rate_wad=PROTOCOL_RATE,
            secondary_dex_rate_wad=PROTOCOL_RATE - (PROTOCOL_RATE * 20) // 10_000,
            eth_price_usd_micros=3_200_000_000,
            expected_fills_per_rebalance=1,
            expected_hold_seconds=0,
            competitor_bribe_share_bps=0,
        ),
        RethBurnOpportunity(
            chain_id=1,
            block_number=21_500_000,
            base_fee_wei=300_000_000,
            minipool_count=2,
            reth_burn_amount_wei=-5,
            protocol_exchange_rate_wad=PROTOCOL_RATE,
            secondary_dex_rate_wad=PROTOCOL_RATE - 1_000,
            eth_price_usd_micros=3_200_000_000,
        ),
        RethBurnOpportunity(
            chain_id=1,
            block_number=21_500_000,
            base_fee_wei=300_000_000,
            minipool_count=0,
            reth_burn_amount_wei=1 * WAD,
            protocol_exchange_rate_wad=0,
            secondary_dex_rate_wad=0,
            eth_price_usd_micros=3_200_000_000,
        ),
        RethBurnOpportunity(
            chain_id=1,
            block_number=21_500_000,
            base_fee_wei=300_000_000,
            minipool_count=0,
            reth_burn_amount_wei=1 * WAD,
            protocol_exchange_rate_wad=PROTOCOL_RATE,
            secondary_dex_rate_wad=PROTOCOL_RATE + 1,
            eth_price_usd_micros=3_200_000_000,
        ),
    )

    custom_gp = GasProfile(atomic_gas=250_000, inventory_gas=210_000, replenish_swap_gas=145_000)

    for policy, opp, state in itertools.product(
        policy_variants, opp_variants, (state_inv, state_dust)
    ):
        for gp_key in (None, "rebalance_gas", "replenish_swap_gas"):
            py_gp = None if gp_key is None else custom_gp
            py_regime = evaluate_inventory_vs_atomic_regime(opp, state, policy, py_gp)
            payload: dict[str, Any] = {
                "opportunity": _opp_to_dict(opp),
                "state": _state_to_dict(state),
                "policy": _policy_to_dict(policy),
            }
            if gp_key is not None:
                payload["gas_profile"] = {
                    "atomic_gas": custom_gp.atomic_gas,
                    "inventory_gas": custom_gp.inventory_gas,
                    gp_key: custom_gp.replenish_swap_gas,
                }
            rust = bridge.evaluate_reth_burn(payload)
            _assert_regime_exact_parity(rust["regime"], py_regime)
            assert rust["mode"] == py_regime.mode.value
            assert rust["expected_net_profit_wei"] == py_regime.expected_net_profit_wei
            assert rust["execution_eligible"] is False
            assert rust["release_permitted"] is False


def test_dense_win_model_ev_zero_wei_parity(bridge: FastpathBridge) -> None:
    """Prove 0-wei exact parity against Python `decide_with_win_model` across EV scenarios."""
    policy = InventoryRiskPolicy(max_inventory_eth_wei=5 * WAD)
    policy_dict = _policy_to_dict(policy)

    mid = 5 * 10**16
    large = 2 * WAD
    fee_low = 70_000_000
    fee_high = 300_000_000

    models = (
        _build_win_model([(INV_ADDR, mid, fee_high, 90), (ATM_ADDR, mid, fee_high, 10)]),
        _build_win_model([(INV_ADDR, mid, fee_high, 52), (ATM_ADDR, mid, fee_high, 48)]),
        _build_win_model([(INV_ADDR, mid, fee_high, 10), (ATM_ADDR, mid, fee_high, 90)]),
        _build_win_model([(INV_ADDR, large, fee_high, 20), (ATM_ADDR, large, fee_high, 80)]),
        _build_win_model([(INV_ADDR, mid, fee_high, 3)], min_trials=10),  # prior-only -> reject
    )
    sizes = (5 * 10**15, mid, large, 20_370_000_000_000_000_000)
    fees = (fee_low, fee_high, 600_000_000)
    spreads_bps = (0, 20, 60)
    states = (
        InventoryState(reth_balance_wei=1, eth_balance_wei=1 * WAD),
        InventoryState(reth_balance_wei=1 * WAD + 1, eth_balance_wei=2 * WAD),
    )
    revert_costs = (0, 1, 50_000_000_000_000, 10**18)
    opp_costs = (0, 10_000_000_000_000)

    seen_modes: set[str] = set()
    evaluated = 0
    for model, size, fee, spread_bps, state, use_lb, revert_cost, opp_cost in itertools.product(
        models, sizes, fees, spreads_bps, states, (True, False), revert_costs, opp_costs
    ):
        dex_rate = PROTOCOL_RATE - (PROTOCOL_RATE * spread_bps) // 10_000
        opp = RethBurnOpportunity(
            chain_id=1,
            block_number=9_000,
            base_fee_wei=fee,
            minipool_count=1,
            reth_burn_amount_wei=size,
            protocol_exchange_rate_wad=PROTOCOL_RATE,
            secondary_dex_rate_wad=dex_rate,
            eth_price_usd_micros=3_000_000_000,
        )
        py_ev = decide_with_win_model(
            opp,
            state,
            policy,
            model,
            revert_cost_wei=revert_cost,
            opportunity_cost_wei=opp_cost,
            use_lower_bound=use_lb,
        )
        inv_p, inv_lo, inv_hi, inv_lvl = model.win_probability_ppm(
            size, fee, WinClass.INVENTORY_LIKE
        )
        atm_p, atm_lo, atm_hi, atm_lvl = model.win_probability_ppm(
            size, fee, WinClass.NON_INVENTORY
        )
        rust = bridge.evaluate_reth_burn(
            {
                "opportunity": _opp_to_dict(opp),
                "state": _state_to_dict(state),
                "policy": policy_dict,
                "win_override": {
                    "inventory_win_ppm": inv_p,
                    "inventory_lower_ppm": inv_lo,
                    "inventory_upper_ppm": inv_hi,
                    "inventory_win_level": inv_lvl.value,
                    "atomic_win_ppm": atm_p,
                    "atomic_lower_ppm": atm_lo,
                    "atomic_upper_ppm": atm_hi,
                    "atomic_win_level": atm_lvl.value,
                    "use_lower_bound": use_lb,
                },
                "revert_cost_wei": revert_cost,
                "opportunity_cost_wei": opp_cost,
            }
        )

        assert rust["execution_eligible"] is False
        assert rust["release_permitted"] is False
        assert rust["mode"] == py_ev.mode.value
        assert rust["regime_mode"] == py_ev.regime_mode.value
        assert rust["inventory_ev_wei"] == py_ev.inventory_ev_wei
        assert rust["atomic_ev_wei"] == py_ev.atomic_ev_wei
        assert rust["inventory_net_wei"] == py_ev.inventory_net_wei
        assert rust["atomic_net_wei"] == py_ev.atomic_net_wei
        assert rust["inventory_win_ppm"] == py_ev.inventory_win_ppm
        assert rust["inventory_lower_ppm"] == py_ev.inventory_lower_ppm
        assert rust["inventory_upper_ppm"] == py_ev.inventory_upper_ppm
        assert rust["inventory_win_used_ppm"] == py_ev.inventory_win_used_ppm
        assert rust["inventory_win_level"] == py_ev.inventory_win_level.value
        assert rust["atomic_win_ppm"] == py_ev.atomic_win_ppm
        assert rust["atomic_lower_ppm"] == py_ev.atomic_lower_ppm
        assert rust["atomic_upper_ppm"] == py_ev.atomic_upper_ppm
        assert rust["atomic_win_level"] == py_ev.atomic_win_level.value
        assert rust["revert_cost_wei"] == py_ev.revert_cost_wei
        assert rust["opportunity_cost_wei"] == py_ev.opportunity_cost_wei
        assert rust["recommended_inventory_reth_wei"] == py_ev.recommended_inventory_reth_wei
        assert rust["recommended_atomic_reth_wei"] == py_ev.recommended_atomic_reth_wei
        assert rust["recommended_bribe_wei"] == py_ev.recommended_bribe_wei
        assert rust["expected_net_profit_wei"] == py_ev.expected_net_profit_wei
        assert rust["reasons"] == list(py_ev.reasons)
        _assert_regime_exact_parity(rust["regime"], py_ev.regime)

        seen_modes.add(rust["mode"])
        evaluated += 1

    assert evaluated == 5 * 4 * 3 * 3 * 2 * 2 * 4 * 2
    assert seen_modes == {"pure_atomic", "light_inventory", "hybrid_split", "reject"}


def test_empirical_bribe_override_floor_and_policy_cap(bridge: FastpathBridge) -> None:
    """Empirical builder bribe floor enforces minimum bribe and rejects above policy cap."""
    policy = InventoryRiskPolicy(max_inventory_eth_wei=5 * WAD)
    state = InventoryState(reth_balance_wei=1 * WAD + 1, eth_balance_wei=2 * WAD)
    opp = RethBurnOpportunity(
        chain_id=1,
        block_number=21_500_000,
        base_fee_wei=600_000_000,
        minipool_count=0,
        reth_burn_amount_wei=52_680_000_000_000_000,
        protocol_exchange_rate_wad=1_130_000_000_000_000_000,
        secondary_dex_rate_wad=1_127_740_000_000_000_000,
        eth_price_usd_micros=3_200_000_000,
    )
    py_regime = evaluate_inventory_vs_atomic_regime(opp, state, policy)
    assert py_regime.mode is ExecutionMode.LIGHT_INVENTORY
    assert py_regime.inventory_max_bribe_wei > py_regime.atomic_max_bribe_wei

    base_payload: dict[str, Any] = {
        "opportunity": _opp_to_dict(opp),
        "state": _state_to_dict(state),
        "policy": _policy_to_dict(policy),
        "win_override": {
            "inventory_win_ppm": 300_000,
            "inventory_lower_ppm": 200_000,
            "atomic_win_ppm": 900_000,
            "use_lower_bound": True,
        },
    }

    # Floor below both model bribes does not alter bribe or net; atomic wins EV at 90% win rate.
    low_floor = py_regime.atomic_max_bribe_wei // 2
    assert low_floor > 0
    low_res = bridge.evaluate_reth_burn({**base_payload, "bribe_override_wei": low_floor})
    assert low_res["mode"] == "pure_atomic"  # atomic wins EV when affordable
    assert low_res["bribe_override_wei"] == low_floor
    assert low_res["recommended_bribe_wei"] >= low_floor

    # Floor above atomic_max_bribe_wei but within inventory_max_bribe_wei prices out atomic.
    mid_floor = py_regime.inventory_max_bribe_wei - 5
    assert mid_floor > py_regime.atomic_max_bribe_wei
    mid_res = bridge.evaluate_reth_burn({**base_payload, "bribe_override_wei": mid_floor})
    assert mid_res["mode"] == "light_inventory"
    assert mid_res["recommended_bribe_wei"] == mid_floor
    assert "atomic_bribe_floor_exceeds_max_bribe" in mid_res["reasons"]
    expected_inv_surplus = (
        py_regime.gross_spread_wei
        - py_regime.inventory_gas_cost_wei
        - py_regime.amortized_rebal_cost_wei
        + py_regime.net_carry_and_risk_wei
    )
    assert mid_res["expected_net_profit_wei"] == expected_inv_surplus - mid_floor
    assert mid_res["execution_eligible"] is False
    assert mid_res["release_permitted"] is False

    # Floor above inventory_max_bribe_wei fails closed to REJECT.
    high_floor = py_regime.inventory_max_bribe_wei + 1
    high_res = bridge.evaluate_reth_burn({**base_payload, "bribe_override_wei": high_floor})
    assert high_res["mode"] == "reject"
    assert high_res["recommended_bribe_wei"] == 0
    assert high_res["expected_net_profit_wei"] == 0
    assert "inventory_bribe_floor_exceeds_max_bribe" in high_res["reasons"]
    assert "atomic_bribe_floor_exceeds_max_bribe" in high_res["reasons"]
    assert high_res["execution_eligible"] is False
    assert high_res["release_permitted"] is False


def test_fail_closed_malformed_float_negative_and_overflow(bridge: FastpathBridge) -> None:
    """Verify both Python bridge and raw Rust C-ABI fail closed on malformed inputs."""
    valid: dict[str, Any] = {
        "opportunity": {
            "chain_id": 1,
            "block_number": 21_500_000,
            "base_fee_wei": 300_000_000,
            "minipool_count": 0,
            "reth_burn_amount_wei": 52_680_000_000_000_000,
            "protocol_exchange_rate_wad": 1_130_000_000_000_000_000,
            "secondary_dex_rate_wad": 1_127_740_000_000_000_000,
            "eth_price_usd_micros": 3_200_000_000,
        },
        "state": {
            "reth_balance_wei": 1 * WAD + 1,
            "eth_balance_wei": 2 * WAD,
        },
        "policy": {
            "max_inventory_eth_wei": 5 * WAD,
        },
    }

    # Python layer rejects floats, booleans in integer fields, Decimal, and non-mappings.
    with pytest.raises(TypeError, match="float"):
        bridge.evaluate_reth_burn(
            {**valid, "opportunity": {**valid["opportunity"], "base_fee_wei": 300_000_000.0}}
        )
    with pytest.raises(TypeError, match="float"):
        bridge.evaluate_reth_burn({**valid, "revert_cost_wei": 0.5})
    with pytest.raises(TypeError, match="boolean"):
        bridge.evaluate_reth_burn(
            {**valid, "opportunity": {**valid["opportunity"], "minipool_count": True}}
        )
    with pytest.raises(TypeError):
        bridge.evaluate_reth_burn(
            {**valid, "opportunity": {**valid["opportunity"], "base_fee_wei": Decimal(1)}}
        )
    with pytest.raises(TypeError, match="mapping"):
        bridge.evaluate_reth_burn(["not", "a", "mapping"])  # type: ignore[arg-type]

    # Rust kernel rejects negative unsigned fields, bad bounds, unknown keys, bad strings, overflow.
    rust_reject_cases: list[dict[str, Any]] = [
        {**valid, "opportunity": {**valid["opportunity"], "base_fee_wei": -1}},
        {**valid, "opportunity": {**valid["opportunity"], "minipool_count": 9}},
        {**valid, "opportunity": {**valid["opportunity"], "chain_id": 0}},
        {**valid, "opportunity": {**valid["opportunity"], "eth_price_usd_micros": 0}},
        {**valid, "opportunity": {**valid["opportunity"], "base_fee_wei": "01"}},
        {**valid, "opportunity": {**valid["opportunity"], "base_fee_wei": "1.5"}},
        {**valid, "opportunity": {**valid["opportunity"], "base_fee_wei": "1e9"}},
        {**valid, "opportunity": {**valid["opportunity"], "reth_burn_amount_wei": "-0"}},
        {**valid, "opportunity": {**valid["opportunity"], "extra_field": 1}},
        {**valid, "state": {**valid["state"], "reth_balance_wei": -1}},
        {**valid, "state": {**valid["state"], "eth_balance_wei": -1}},
        {**valid, "policy": {**valid["policy"], "max_inventory_eth_wei": 0}},
        {**valid, "policy": {**valid["policy"], "max_basis_stress_bps": 10_001}},
        {**valid, "revert_cost_wei": -1},
        {**valid, "bribe_override_wei": -1},
        {
            **valid,
            "gas_profile": {"atomic_gas": 100_000, "inventory_gas": 200_000, "rebalance_gas": 0},
        },
        {
            **valid,
            "win_override": {
                "inventory_win_ppm": 500_000,
                "inventory_lower_ppm": 600_000,
                "atomic_win_ppm": 500_000,
                "use_lower_bound": True,
            },
        },
        {
            **valid,
            "win_override": {
                "inventory_win_ppm": 1_000_001,
                "inventory_lower_ppm": 0,
                "atomic_win_ppm": 500_000,
                "use_lower_bound": True,
            },
        },
        # u128 parse overflow (2^128)
        {**valid, "opportunity": {**valid["opportunity"], "base_fee_wei": 1 << 128}},
        # u128 multiplication overflow (base_fee_wei * atomic_gas)
        {**valid, "opportunity": {**valid["opportunity"], "base_fee_wei": (1 << 127) - 1}},
    ]
    for bad_payload in rust_reject_cases:
        with pytest.raises(FastpathCallError):
            bridge.evaluate_reth_burn(bad_payload)

    # Direct raw C-ABI checks (bypassing Python sanitizer) confirm Rust rejects floats/bools/null.
    raw_fn = bridge._eval_reth_burn_fn
    assert raw_fn is not None
    raw_bad_inputs: list[bytes | None] = [
        None,
        b"",
        b"{not json",
        json.dumps({**valid, "opportunity": {**valid["opportunity"], "base_fee_wei": 1.5}}).encode(
            "utf-8"
        ),
        json.dumps({**valid, "opportunity": {**valid["opportunity"], "base_fee_wei": True}}).encode(
            "utf-8"
        ),
        json.dumps({**valid, "opportunity": {**valid["opportunity"], "base_fee_wei": -1}}).encode(
            "utf-8"
        ),
    ]
    for raw_in in raw_bad_inputs:
        ptr = raw_fn(raw_in)
        assert ptr
        try:
            out_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
        finally:
            bridge._free_fn(ptr)
        assert out_bytes is not None
        resp = json.loads(out_bytes.decode("utf-8"))
        assert resp["ok"] is False, f"expected raw C-ABI rejection for {raw_in!r}, got {resp}"


def test_microsecond_latency_sanity(bridge: FastpathBridge) -> None:
    """Confirm end-to-end ctypes + Rust rETH burn kernel runs in microseconds."""
    payload: dict[str, Any] = {
        "opportunity": {
            "chain_id": 1,
            "block_number": 21_500_000,
            "base_fee_wei": 300_000_000,
            "minipool_count": 1,
            "reth_burn_amount_wei": 52_680_000_000_000_000,
            "protocol_exchange_rate_wad": PROTOCOL_RATE,
            "secondary_dex_rate_wad": PROTOCOL_RATE - (PROTOCOL_RATE * 20) // 10_000,
            "eth_price_usd_micros": 3_200_000_000,
        },
        "state": {
            "reth_balance_wei": 1 * WAD + 1,
            "eth_balance_wei": 2 * WAD,
        },
        "policy": {
            "max_inventory_eth_wei": 5 * WAD,
        },
        "win_override": {
            "inventory_win_ppm": 650_000,
            "inventory_lower_ppm": 520_000,
            "atomic_win_ppm": 350_000,
            "use_lower_bound": True,
        },
        "revert_cost_wei": 1_000_000_000_000,
    }
    for _ in range(100):
        res = bridge.evaluate_reth_burn(payload)
        assert res["execution_eligible"] is False
        assert res["release_permitted"] is False

    samples_ns: list[int] = []
    for _ in range(1_000):
        t0 = time.perf_counter_ns()
        res = bridge.evaluate_reth_burn(payload)
        t1 = time.perf_counter_ns()
        samples_ns.append(t1 - t0)
        assert res["mode"] == "light_inventory"

    median_us = statistics.median(samples_ns) / 1_000.0
    p95_us = sorted(samples_ns)[int(len(samples_ns) * 0.95)] / 1_000.0
    # Generous CI-safe ceiling (5 ms); local release builds typically run in ~20-80 us.
    assert median_us < 5_000.0, f"unexpectedly slow median latency: {median_us:.1f} us"
    assert p95_us < 20_000.0, f"unexpectedly slow p95 latency: {p95_us:.1f} us"
