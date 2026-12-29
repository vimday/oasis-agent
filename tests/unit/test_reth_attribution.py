"""Counterfactual rETH ledger replay against synthetic, size-aware pool snapshots."""

from dataclasses import replace

import pytest

from oasis_agent.fastpath.cl_depth_quote import (
    WAD,
    select_best_venue_for_size,
    uniswap_tick_to_sqrt_price_x96,
)
from oasis_agent.fastpath.inventory_regime import ExecutionMode, InventoryRiskPolicy
from oasis_agent.fastpath.reth_attribution import attribute_block
from oasis_agent.fastpath.reth_shadow_monitor import (
    BlockObservation,
    BlockShadowEvaluation,
    ObservedBurn,
    VirtualInventoryLedger,
    evaluate_live_block,
)

from .test_reth_shadow_monitor import EXCHANGE_RATE, FEE_HIGH, FEE_LOW, TRACKED, _default_win_model

POLICY = InventoryRiskPolicy(max_inventory_eth_wei=5 * WAD)
BURN = ObservedBurn(TRACKED, 8 * 10**16, 8 * EXCHANGE_RATE // 100, "0x" + "14" * 32)
INITIAL = VirtualInventoryLedger()


def _snapshot(
    *,
    ledger: VirtualInventoryLedger = INITIAL,
    burns: tuple[ObservedBurn, ...] = (BURN,),
    fee: int = FEE_HIGH,
    depth: bool = True,
    collateral: int = 4 * WAD,
    liquidity: int = 10**26,
) -> tuple[BlockObservation, BlockShadowEvaluation]:
    # A synthetic liquid rETH/WETH pool, with a protocol spread below the policy cap.
    pool = {
        "venue": "univ3_reth_weth_100",
        "orientation": "reth_weth",
        "tick": 1595,
        "tick_spacing": 10,
        "liquidity": liquidity,
        "sqrt_price_x96": uniswap_tick_to_sqrt_price_x96(1595),
        "usable": True,
        "fee_pips": 100,
    }
    quote = select_best_venue_for_size((pool,), BURN.reth_wei, EXCHANGE_RATE)
    obs = BlockObservation(
        block_number=100,
        block_hash="0x" + "12" * 32,
        timestamp=1234,
        base_fee_wei=fee,
        exchange_rate_wad=EXCHANGE_RATE,
        reth_total_collateral_wei=collateral,
        best_dex_effective_cost_wad=quote.marginal_best_effective_cost_wad,
        best_dex_liquidity=liquidity,
        observed_burns=burns,
        best_dex_venue=quote.marginal_best_venue,
        pricing_block_number=99,
        pools=(pool,),
    )
    return obs, evaluate_live_block(
        obs, ledger, POLICY, _default_win_model(), size_aware_pricing=depth
    )


def test_mark_bridge_rounding_and_replacement_are_separate_from_cash() -> None:
    obs, evaluation = _snapshot()
    previous = EXCHANGE_RATE - 7
    report = attribute_block(obs, evaluation, POLICY, previous_mark_wei=previous)
    assert report.faults == () and report.trade_count == 1
    data = report.to_dict()
    trade = data["trades"][0]
    assert trade["mode"] == "light_inventory" and trade["pricing_mode"] == "size_aware"
    cash = BURN.eth_wei - int(trade["gas_cost_wei"]) - int(trade["bribe_wei"])
    before, after = evaluation.ledger_before, evaluation.ledger_after
    assert after.eth_balance_wei == before.eth_balance_wei + cash
    assert after.reth_balance_wei == before.reth_balance_wei - BURN.reth_wei
    assert int(trade["replacement_profit_wei"]) == cash - int(trade["replacement_cost_wei"])
    assert int(trade["net_profit_wei"]) == (
        int(trade["replacement_profit_wei"]) + int(trade["inventory_basis_delta_wei"])
    )
    assert report.net_profit_wei == after.nav_eth_wei(EXCHANGE_RATE) - before.nav_eth_wei(previous)
    assert report.net_profit_wei == int(trade["net_profit_wei"]) + int(data["inventory_mtm_wei"])
    assert data["unexplained_residual_wei"] == "0"
    assert data["ledger_before"] == before.to_dict() and data["ledger_after"] == after.to_dict()
    assert data["execution_eligible"] is data["release_permitted"] is False


def test_partial_hybrid_burn_does_not_inherit_full_size_profit() -> None:
    obs, evaluation = _snapshot(ledger=VirtualInventoryLedger(reth_balance_wei=3 * 10**16 + 1))
    report = attribute_block(obs, evaluation, POLICY)
    comparison = evaluation.burn_comparisons[0]
    assert comparison.engine_mode is ExecutionMode.HYBRID_SPLIT
    assert comparison.expected_net_profit_wei > 0 > comparison.virtual_fill_profit_wei
    assert report.faults == ("inventory_profit_below_minimum",)
    assert report.integrity_faults == ()
    trade = report.to_dict()["trades"][0]
    assert int(trade["reth_burned_wei"]) == 3 * 10**16
    assert int(trade["replacement_profit_wei"]) == comparison.virtual_fill_profit_wei
    assert int(trade["gas_cost_wei"]) == comparison.virtual_fill_gas_cost_wei


def test_partial_hybrid_payment_limit_uses_the_actual_inventory_model_budget() -> None:
    obs, evaluation = _snapshot(ledger=replace(INITIAL, reth_balance_wei=53 * 10**15 + 1))
    comparison = evaluation.burn_comparisons[0]
    report = attribute_block(obs, evaluation, POLICY)
    assert comparison.engine_mode is ExecutionMode.HYBRID_SPLIT
    assert comparison.virtual_fill_profit_wei > 0
    assert report.faults == ("inventory_bribe_share_exceeded",)
    assert report.integrity_faults == ()


def test_low_fee_does_not_prove_profitable_or_bounded_rebalance() -> None:
    ledger = replace(INITIAL, reth_balance_wei=4 * 10**17, eth_balance_wei=10**14)
    obs, evaluation = _snapshot(ledger=ledger, burns=(), fee=FEE_LOW)
    assert evaluation.rebalance.executed
    report = attribute_block(obs, evaluation, POLICY)
    assert report.rebalance_net_wei is not None and report.rebalance_net_wei < 0
    assert report.faults == ("rebalance_profit_below_minimum",)
    stressed = replace(POLICY, max_basis_stress_bps=1)
    obs, evaluation = _snapshot(ledger=replace(ledger, eth_balance_wei=WAD), burns=(), fee=FEE_LOW)
    assert evaluation.rebalance.executed
    assert attribute_block(obs, evaluation, stressed).faults == ("basis_stress_exceeded",)


@pytest.mark.parametrize("extra", [0, 1])
def test_low_fee_rebalance_at_fill_limit_cannot_erase_an_existing_breach(extra: int) -> None:
    count = POLICY.max_unrebalanced_fills + extra
    ledger = replace(INITIAL, unrebalanced_fill_count=count, total_burns=count, virtual_wins=count)
    assert ledger.reth_balance_wei >= ledger.rebalance_trigger_reth_wei
    obs, evaluation = _snapshot(ledger=ledger, burns=(), fee=FEE_LOW)
    assert evaluation.rebalance.executed and evaluation.ledger_after.unrebalanced_fill_count == 0
    report = attribute_block(obs, evaluation, POLICY)
    assert report.faults == (("unrebalanced_fill_limit",) if extra else ())
    assert report.integrity_faults == ()


def test_rebalance_counts_gas_once_and_no_atomic_or_idle_fill() -> None:
    obs, evaluation = _snapshot(
        ledger=VirtualInventoryLedger(reth_balance_wei=4 * 10**17), fee=FEE_LOW
    )
    assert evaluation.burn_comparisons[0].engine_mode is ExecutionMode.PURE_ATOMIC
    assert evaluation.rebalance.executed
    report = attribute_block(obs, evaluation, POLICY)
    assert report.faults == () and report.trade_count == 0
    data = report.to_dict()
    before, after = evaluation.ledger_before, evaluation.ledger_after
    assert report.net_profit_wei == after.nav_eth_wei(EXCHANGE_RATE) - before.nav_eth_wei(
        EXCHANGE_RATE
    )
    assert data["net_profit_wei"] == data["rebalance_net_wei"]
    assert data["rebalance"]["gas_cost_wei"] == str(after.cumulative_gas_spent_wei)
    assert data["next_burn_reserve_wei"] == str(evaluation.next_burn_reserve_wei)
    assert 0 < evaluation.next_burn_reserve_wei <= after.usable_eth_wei
    assert data["unexplained_residual_wei"] == "0"
    corrupt = replace(evaluation.rebalance, gas_cost_wei=evaluation.rebalance.gas_cost_wei + 1)
    bad = attribute_block(obs, replace(evaluation, rebalance=corrupt), POLICY)
    assert "rebalance_mismatch" in bad.integrity_faults and bad.net_profit_wei is None
    omitted = replace(evaluation, rebalance=_snapshot()[1].rebalance, ledger_after=before)
    assert "rebalance_mismatch" in attribute_block(obs, omitted, POLICY).integrity_faults


@pytest.mark.parametrize("rebalance", [False, True])
def test_marginal_cost_cannot_prove_depth(rebalance: bool) -> None:
    obs, evaluation = (
        _snapshot(
            ledger=VirtualInventoryLedger(reth_balance_wei=4 * 10**17), fee=FEE_LOW, depth=False
        )
        if rebalance
        else _snapshot(depth=False)
    )
    result = attribute_block(obs, evaluation, POLICY)
    assert "insufficient_dex_depth" in result.faults and result.integrity_faults == ()


def test_guard_prevents_spending_redemption_to_prepay_gas_and_reusing_collateral() -> None:
    extra = replace(BURN, tx_hash="0x" + "42" * 32, tx_index=1, log_index=1)
    obs, evaluation = _snapshot(
        ledger=VirtualInventoryLedger(eth_balance_wei=1),
        burns=(extra, BURN),
        collateral=BURN.eth_wei,
    )
    report = attribute_block(obs, evaluation, replace(POLICY, max_unrebalanced_fills=1))
    assert report.trade_count == 2
    assert {
        "insufficient_collateral",
        "insufficient_gas_reserve",
        "insufficient_dex_depth",
        "unrebalanced_fill_limit",
    } <= set(report.faults)
    assert [item["tx_index"] for item in report.to_dict()["trades"]] == [0, 1]


def test_neither_missing_rebalance_depth_nor_fictitious_redemption_is_admissible() -> None:
    obs, evaluation = _snapshot(
        ledger=replace(INITIAL, reth_balance_wei=4 * 10**17),
        fee=FEE_LOW,
        burns=(),
        liquidity=10**21,
    )
    assert not evaluation.rebalance.executed
    report = attribute_block(obs, evaluation, POLICY)
    assert report.faults == ("insufficient_dex_depth",) and report.trade_count == 0
    obs, evaluation = _snapshot(burns=(replace(BURN, eth_wei=BURN.eth_wei + WAD),))
    assert "redemption_mismatch" in attribute_block(obs, evaluation, POLICY).faults


def test_no_trade_mark_to_market_and_inventory_cap() -> None:
    obs, evaluation = _snapshot(burns=())
    prior = EXCHANGE_RATE - 10**15
    report = attribute_block(obs, evaluation, POLICY, previous_mark_wei=prior)
    assert report.trade_count == 0 and report.faults == ()
    assert report.net_profit_wei == INITIAL.nav_eth_wei(EXCHANGE_RATE) - INITIAL.nav_eth_wei(prior)
    assert report.inventory_mtm_wei == report.net_profit_wei
    assert attribute_block(obs, evaluation, replace(POLICY, max_inventory_eth_wei=WAD)).faults == (
        "inventory_cap_exceeded",
    )


def test_undated_or_stale_pricing_snapshot_is_blocked() -> None:
    obs, evaluation = _snapshot()
    for number, reason in ((None, "pricing_block_unknown"), (98, "pricing_block_mismatch")):
        report = attribute_block(
            replace(obs, pricing_block_number=number),
            replace(evaluation, pricing_block_number=number),
            POLICY,
        )
        assert reason in report.faults


def test_rebalance_preserves_prepaid_gas_and_does_not_double_count_replacement() -> None:
    ledger = replace(
        INITIAL, reth_balance_wei=55 * 10**16, rebalance_base_fee_ceiling_wei=2 * FEE_HIGH
    )
    obs, evaluation = _snapshot(ledger=ledger)
    report = attribute_block(obs, evaluation, POLICY)
    assert report.faults == () and report.trade_count == 1 and evaluation.rebalance.executed
    trade = report.trades[0]
    assert evaluation.next_burn_reserve_wei == 2 * trade.gas_cost_wei
    assert evaluation.ledger_after.usable_eth_wei >= evaluation.next_burn_reserve_wei
    assert report.rebalance_net_wei is not None
    assert report.net_profit_wei == trade.net_profit_wei + report.rebalance_net_wei
    assert report.net_profit_wei == evaluation.ledger_after.nav_eth_wei(
        EXCHANGE_RATE
    ) - ledger.nav_eth_wei(EXCHANGE_RATE)
    for reserve in (0, trade.gas_cost_wei, 2 * trade.gas_cost_wei + 1):
        changed = replace(evaluation, next_burn_reserve_wei=reserve)
        assert "reserve_mismatch" in attribute_block(obs, changed, POLICY).integrity_faults


def test_unpriced_or_mismatched_evidence_never_produces_an_accepted_profit() -> None:
    obs, evaluation = _snapshot()
    cmp = evaluation.burn_comparisons[0]
    after = evaluation.ledger_after
    for changed, fault in (
        (replace(evaluation, block_hash="0x" + "10" * 32), "snapshot_mismatch"),
        (
            replace(evaluation, burn_comparisons=(replace(cmp, virtual_fill_bribe_wei=0),)),
            "fill_mismatch",
        ),
        (replace(evaluation, ledger_after=replace(after, total_burns=10)), "ledger_mismatch"),
        (
            replace(evaluation, ledger_after=replace(after, eth_balance_wei=10)),
            "unexplained_residual",
        ),
    ):
        audit = attribute_block(obs, changed, POLICY)
        assert fault in audit.integrity_faults and audit.net_profit_wei is None
    duplicate, twice = _snapshot(burns=(BURN, BURN))
    assert "duplicate_burn" in attribute_block(duplicate, twice, POLICY).integrity_faults
    for mark in (0, -1, True, 2**256):
        assert (
            attribute_block(obs, evaluation, POLICY, previous_mark_wei=mark).net_profit_wei is None
        )


def test_earlier_atomic_winner_consumes_protocol_not_virtual_inventory() -> None:
    first = replace(BURN, reth_wei=WAD, eth_wei=EXCHANGE_RATE)
    second = replace(BURN, tx_hash="0x" + "3a" * 32, tx_index=1, log_index=1)
    for remaining in (0, second.eth_wei):
        obs, evaluation = _snapshot(burns=(second, first), collateral=first.eth_wei + remaining)
        assert evaluation.burn_comparisons[0].engine_mode is ExecutionMode.PURE_ATOMIC
        report = attribute_block(obs, evaluation, POLICY)
        assert report.faults == (() if remaining else ("insufficient_collateral",))
        assert report.trade_count == 1 and report.trades[0].tx_hash == second.tx_hash
        assert report.ledger_after.reth_balance_wei == INITIAL.reth_balance_wei - second.reth_wei
