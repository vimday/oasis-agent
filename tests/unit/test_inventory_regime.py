"""Unit tests for the pure-integer rETH burn inventory vs. atomic regime engine."""

import json

import pytest

from oasis_agent.fastpath import (
    ExecutionMode,
    GasProfile,
    InventoryRiskPolicy,
    InventoryState,
    RegimeDecision,
    ReplenishmentPlan,
    RethBurnOpportunity,
    calibrated_reth_gas_profile,
    compute_base_fee_flip_wei,
    evaluate_inventory_vs_atomic_regime,
    plan_batch_replenishment,
    sweep_base_fee_regimes,
)

WAD = 10**18
GWEI = 10**9
PROTOCOL_RATE = 1_130_000_000_000_000_000  # 1.13 ETH/rETH
DEX_RATE_20BPS_DISC = 1_127_740_000_000_000_000  # 20 bps below protocol rate


def _default_policy(**overrides: int) -> InventoryRiskPolicy:
    base: dict[str, int] = {
        "max_inventory_eth_wei": 5 * WAD,
        "min_dust_sentinel_wei": 1,
        "max_basis_stress_bps": 50,
        "max_unrebalanced_fills": 8,
        "target_rebal_base_fee_wei": 100_000_000,  # 0.1 Gwei
        "annual_staking_carry_bps": 300,
        "annual_capital_cost_bps": 500,
        "min_net_profit_wei": 1,
        "max_bribe_share_bps": 9_500,
    }
    base.update(overrides)
    return InventoryRiskPolicy(**base)


def _default_opp(**overrides: int) -> RethBurnOpportunity:
    base: dict[str, int] = {
        "chain_id": 1,
        "block_number": 21_500_000,
        "base_fee_wei": 300_000_000,  # 0.3 Gwei
        "minipool_count": 0,
        "reth_burn_amount_wei": 52_680_000_000_000_000,  # 0.05268 rETH
        "protocol_exchange_rate_wad": PROTOCOL_RATE,
        "secondary_dex_rate_wad": DEX_RATE_20BPS_DISC,
        "eth_price_usd_micros": 3_200_000_000,
        "expected_fills_per_rebalance": 8,
        "expected_hold_seconds": 3_600,
        "competitor_bribe_share_bps": 8_500,
    }
    base.update(overrides)
    return RethBurnOpportunity(**base)


def test_calibrated_gas_curves_and_linear_extrapolation() -> None:
    gp0 = calibrated_reth_gas_profile(0)
    gp1 = calibrated_reth_gas_profile(1)
    gp2 = calibrated_reth_gas_profile(2)
    assert (gp0.atomic_gas, gp0.inventory_gas, gp0.replenish_swap_gas) == (
        181_900,
        144_500,
        130_000,
    )
    assert (gp1.atomic_gas, gp1.inventory_gas) == (228_500, 193_686)
    assert (gp2.atomic_gas, gp2.inventory_gas) == (269_000, 236_000)

    # Check exact deltas and dust sentinel default.
    assert gp0.gas_delta == 37_400
    assert gp1.gas_delta == 34_814
    assert gp2.gas_delta == 33_000
    assert gp0.dust_sentinel_saved_gas == 17_100

    # Linear extrapolation for 3..8 preserves atomic_gas >= inventory_gas > 0.
    prev = gp2
    for count in range(3, 9):
        gp = calibrated_reth_gas_profile(count)
        assert gp.atomic_gas - prev.atomic_gas == 40_500
        assert gp.inventory_gas - prev.inventory_gas == 42_314
        assert gp.atomic_gas >= gp.inventory_gas > 0
        assert gp.replenish_swap_gas == 130_000
        prev = gp

    with pytest.raises(ValueError, match="minipool_count"):
        calibrated_reth_gas_profile(9)
    with pytest.raises(ValueError, match="minipool_count"):
        calibrated_reth_gas_profile(-1)
    with pytest.raises(TypeError, match="strict int"):
        calibrated_reth_gas_profile(True)


def test_compute_base_fee_flip_wei_is_exact_integer_ceiling() -> None:
    gp = calibrated_reth_gas_profile(0)
    fixed = 4_205_000_000_000
    flip = compute_base_fee_flip_wei(gp, amortized_fixed_cost_wei=fixed, bribe_share_bps=8_500)
    assert isinstance(flip, int)
    # At flip, bribe share of gas delta meets or exceeds fixed cost.
    assert 8_500 * gp.gas_delta * flip >= fixed * 10_000
    # One wei below flip must be strictly less than fixed cost.
    assert 8_500 * gp.gas_delta * (flip - 1) < fixed * 10_000

    assert compute_base_fee_flip_wei(gp, amortized_fixed_cost_wei=0) == 0

    zero_delta = GasProfile(atomic_gas=100_000, inventory_gas=100_000, replenish_swap_gas=130_000)
    with pytest.raises(ValueError, match="cannot compute finite"):
        compute_base_fee_flip_wei(zero_delta, amortized_fixed_cost_wei=1_000)
    with pytest.raises(ValueError, match="cannot compute finite"):
        compute_base_fee_flip_wei(gp, amortized_fixed_cost_wei=1_000, bribe_share_bps=0)


def test_regime_flip_from_0_05_gwei_atomic_to_0_3_to_0_6_gwei_inventory() -> None:
    policy = _default_policy()
    state = InventoryState(reth_balance_wei=1 * WAD + 1, eth_balance_wei=2 * WAD)

    low_fee = evaluate_inventory_vs_atomic_regime(
        _default_opp(base_fee_wei=50_000_000), state, policy
    )
    mid_low_fee = evaluate_inventory_vs_atomic_regime(
        _default_opp(base_fee_wei=100_000_000), state, policy
    )
    mid_high_fee = evaluate_inventory_vs_atomic_regime(
        _default_opp(base_fee_wei=300_000_000), state, policy
    )
    high_fee = evaluate_inventory_vs_atomic_regime(
        _default_opp(base_fee_wei=600_000_000), state, policy
    )

    assert isinstance(low_fee, RegimeDecision)
    assert low_fee.mode is ExecutionMode.PURE_ATOMIC
    assert low_fee.bid_advantage_wei < 0
    assert mid_low_fee.mode is ExecutionMode.PURE_ATOMIC

    assert 100_000_000 < low_fee.base_fee_flip_wei < 300_000_000
    assert mid_high_fee.mode is ExecutionMode.LIGHT_INVENTORY
    assert mid_high_fee.bid_advantage_wei > 0
    assert mid_high_fee.recommended_inventory_reth_wei == 52_680_000_000_000_000
    assert mid_high_fee.recommended_atomic_reth_wei == 0

    assert high_fee.mode is ExecutionMode.LIGHT_INVENTORY
    assert high_fee.bid_advantage_wei > mid_high_fee.bid_advantage_wei


def test_positive_carry_favors_light_inventory_with_lower_flip() -> None:
    state = InventoryState(reth_balance_wei=1 * WAD + 1, eth_balance_wei=2 * WAD)
    negative_carry_policy = _default_policy(
        annual_staking_carry_bps=300, annual_capital_cost_bps=500
    )
    positive_carry_policy = _default_policy(
        annual_staking_carry_bps=500, annual_capital_cost_bps=300
    )

    neg = evaluate_inventory_vs_atomic_regime(
        _default_opp(base_fee_wei=100_000_000), state, negative_carry_policy
    )
    pos = evaluate_inventory_vs_atomic_regime(
        _default_opp(base_fee_wei=100_000_000), state, positive_carry_policy
    )
    assert neg.net_carry_and_risk_wei < 0
    assert pos.net_carry_and_risk_wei > 0
    assert pos.base_fee_flip_wei < neg.base_fee_flip_wei
    assert pos.mode is ExecutionMode.LIGHT_INVENTORY


def test_20_37_reth_overflow_routes_hybrid_split_or_pure_atomic() -> None:
    policy = _default_policy()
    state = InventoryState(reth_balance_wei=2 * WAD + 1, eth_balance_wei=1 * WAD)
    burn_20_37 = 20_370_000_000_000_000_000

    # At 0.6 Gwei, inventory is economical -> HYBRID_SPLIT preserving 1 wei dust sentinel.
    hybrid = evaluate_inventory_vs_atomic_regime(
        _default_opp(base_fee_wei=600_000_000, reth_burn_amount_wei=burn_20_37),
        state,
        policy,
    )
    assert hybrid.mode is ExecutionMode.HYBRID_SPLIT
    assert hybrid.recommended_inventory_reth_wei == 2 * WAD
    assert hybrid.recommended_atomic_reth_wei == burn_20_37 - 2 * WAD
    assert state.reth_balance_wei - hybrid.recommended_inventory_reth_wei == 1

    # At 0.05 Gwei, atomic beats inventory -> PURE_ATOMIC for full 20.37 rETH.
    atomic = evaluate_inventory_vs_atomic_regime(
        _default_opp(base_fee_wei=50_000_000, reth_burn_amount_wei=burn_20_37),
        state,
        policy,
    )
    assert atomic.mode is ExecutionMode.PURE_ATOMIC
    assert atomic.recommended_inventory_reth_wei == 0
    assert atomic.recommended_atomic_reth_wei == burn_20_37


def test_1_wei_dust_sentinel_forces_pure_atomic_when_usable_is_zero() -> None:
    policy = _default_policy(min_dust_sentinel_wei=1)
    dust_only_state = InventoryState(reth_balance_wei=1, eth_balance_wei=1 * WAD)

    decision = evaluate_inventory_vs_atomic_regime(
        _default_opp(base_fee_wei=600_000_000), dust_only_state, policy
    )
    assert decision.mode is ExecutionMode.PURE_ATOMIC
    assert decision.recommended_inventory_reth_wei == 0
    assert decision.recommended_atomic_reth_wei == 52_680_000_000_000_000


def test_amortized_k_fill_replenishment_triggers_and_dust_preservation() -> None:
    policy = _default_policy(max_inventory_eth_wei=5 * WAD, max_unrebalanced_fills=8)

    # Trigger on max_unrebalanced_fills and low_reth_inventory; verify ETH dust + gas kept.
    state = InventoryState(
        reth_balance_wei=1 * WAD + 1,
        eth_balance_wei=2 * WAD,
        unrebalanced_fill_count=8,
        last_rebal_timestamp_s=1_000,
    )
    plan = plan_batch_replenishment(
        state,
        policy,
        current_base_fee_wei=200_000_000,
        current_dex_rate_wad=DEX_RATE_20BPS_DISC,
        protocol_rate_wad=PROTOCOL_RATE,
        now_s=2_000,
    )
    assert isinstance(plan, ReplenishmentPlan)
    assert plan.should_replenish is True
    assert "max_unrebalanced_fills" in plan.triggers
    assert "low_reth_inventory" in plan.triggers
    assert "low_base_fee_window" not in plan.triggers
    assert plan.estimated_gas_cost_wei == 200_000_000 * 130_000
    assert (
        state.eth_balance_wei - plan.eth_to_swap_wei - plan.estimated_gas_cost_wei
        >= policy.min_dust_sentinel_wei
    )
    # Exact dust sentinel preservation when ETH is constraining.
    assert (
        state.eth_balance_wei - plan.eth_to_swap_wei - plan.estimated_gas_cost_wei
        == policy.min_dust_sentinel_wei
    )

    # Trigger on low_base_fee_window even when fill count is low and inventory is above half.
    trough_state = InventoryState(
        reth_balance_wei=3 * WAD,
        eth_balance_wei=4 * WAD,
        unrebalanced_fill_count=2,
        last_rebal_timestamp_s=1_000,
    )
    trough_plan = plan_batch_replenishment(
        trough_state,
        policy,
        current_base_fee_wei=80_000_000,
        current_dex_rate_wad=DEX_RATE_20BPS_DISC,
        protocol_rate_wad=PROTOCOL_RATE,
        now_s=2_000,
    )
    assert trough_plan.should_replenish is True
    assert trough_plan.triggers == ("low_base_fee_window",)

    # ETH balance equal to dust sentinel leaves zero spendable ETH.
    dust_eth_plan = plan_batch_replenishment(
        InventoryState(reth_balance_wei=1, eth_balance_wei=1, unrebalanced_fill_count=8),
        policy,
        current_base_fee_wei=50_000_000,
        current_dex_rate_wad=DEX_RATE_20BPS_DISC,
        protocol_rate_wad=PROTOCOL_RATE,
        now_s=2_000,
    )
    assert dust_eth_plan.should_replenish is False
    assert dust_eth_plan.eth_to_swap_wei == 0

    # Stale clock fails closed.
    stale_plan = plan_batch_replenishment(
        state,
        policy,
        current_base_fee_wei=50_000_000,
        current_dex_rate_wad=DEX_RATE_20BPS_DISC,
        protocol_rate_wad=PROTOCOL_RATE,
        now_s=999,
    )
    assert stale_plan.should_replenish is False
    assert stale_plan.reason == "stale_clock_before_last_rebalance"


def test_amortized_rebal_cost_scales_inversely_with_k_fills() -> None:
    policy = _default_policy()
    state = InventoryState(reth_balance_wei=1 * WAD + 1, eth_balance_wei=2 * WAD)
    k1 = evaluate_inventory_vs_atomic_regime(
        _default_opp(base_fee_wei=100_000_000, expected_fills_per_rebalance=1), state, policy
    )
    k8 = evaluate_inventory_vs_atomic_regime(
        _default_opp(base_fee_wei=100_000_000, expected_fills_per_rebalance=8), state, policy
    )
    assert k1.amortized_rebal_cost_wei == 130_000 * 100_000_000
    assert k8.amortized_rebal_cost_wei == (130_000 * 100_000_000) // 8
    assert k1.base_fee_flip_wei > k8.base_fee_flip_wei


def test_fail_closed_rejections_and_basis_stress() -> None:
    policy = _default_policy()
    state = InventoryState(reth_balance_wei=1 * WAD + 1, eth_balance_wei=2 * WAD)

    # Non-positive rates, spread, and burn amount.
    assert (
        evaluate_inventory_vs_atomic_regime(
            _default_opp(protocol_exchange_rate_wad=0), state, policy
        ).mode
        is ExecutionMode.REJECT
    )
    assert (
        evaluate_inventory_vs_atomic_regime(
            _default_opp(secondary_dex_rate_wad=0), state, policy
        ).mode
        is ExecutionMode.REJECT
    )
    assert (
        evaluate_inventory_vs_atomic_regime(
            _default_opp(secondary_dex_rate_wad=PROTOCOL_RATE), state, policy
        ).mode
        is ExecutionMode.REJECT
    )
    assert (
        evaluate_inventory_vs_atomic_regime(
            _default_opp(secondary_dex_rate_wad=PROTOCOL_RATE + 1), state, policy
        ).mode
        is ExecutionMode.REJECT
    )
    assert (
        evaluate_inventory_vs_atomic_regime(
            _default_opp(reth_burn_amount_wei=0), state, policy
        ).mode
        is ExecutionMode.REJECT
    )
    assert (
        evaluate_inventory_vs_atomic_regime(
            _default_opp(reth_burn_amount_wei=-5), state, policy
        ).mode
        is ExecutionMode.REJECT
    )

    # Unprofitable tiny spread at high base fee rejects cleanly.
    unprofitable = evaluate_inventory_vs_atomic_regime(
        _default_opp(
            base_fee_wei=10 * GWEI,
            secondary_dex_rate_wad=PROTOCOL_RATE - 1_000_000_000,
        ),
        state,
        policy,
    )
    assert unprofitable.mode is ExecutionMode.REJECT
    assert "below_min_net_profit" in unprofitable.rejection_reasons

    # Basis stress (> 50 bps) disables inventory mode and falls back to PURE_ATOMIC.
    stressed_dex_rate = PROTOCOL_RATE - (PROTOCOL_RATE * 80) // 10_000
    stressed = evaluate_inventory_vs_atomic_regime(
        _default_opp(base_fee_wei=600_000_000, secondary_dex_rate_wad=stressed_dex_rate),
        state,
        policy,
    )
    assert stressed.mode is ExecutionMode.PURE_ATOMIC

    # Strict int / dataclass validation rejects bool and inverted gas profiles.
    with pytest.raises(TypeError, match="strict int"):
        GasProfile(atomic_gas=True, inventory_gas=1, replenish_swap_gas=0)
    with pytest.raises(ValueError, match="atomic_gas must be >= inventory_gas"):
        GasProfile(atomic_gas=100, inventory_gas=200, replenish_swap_gas=0)


def test_sweep_base_fee_regimes_is_deterministic_json_safe() -> None:
    policy = _default_policy()
    state = InventoryState(reth_balance_wei=1 * WAD + 1, eth_balance_wei=2 * WAD)
    fees = [50_000_000, 100_000_000, 150_000_000, 300_000_000, 600_000_000]
    rows = sweep_base_fee_regimes(fees, base_opp=_default_opp(), state=state, policy=policy)
    assert len(rows) == len(fees)
    assert rows[0]["mode"] == "pure_atomic"
    assert rows[-1]["mode"] == "light_inventory"
    encoded = json.dumps(list(rows), sort_keys=True)
    decoded = json.loads(encoded)
    assert len(decoded) == len(fees)
    assert decoded[0]["base_fee_wei"] == 50_000_000
