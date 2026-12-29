"""Independently reconcile counterfactual rETH inventory, in integer ETH and rETH wei.

The protocol exchange rate marks inventory. The DEX ask estimates replacement, not a
second payment. The decision model's win probability, carry, failure reserve and
amortized replenishment costs are forecasts. None changes a virtual cash balance.
"""

from dataclasses import asdict, dataclass, fields, replace
from typing import Any

from .burn_competition import MAINNET_CHAIN_ID
from .cl_depth_quote import (
    BPS_SCALE,
    UINT256_MAX,
    WAD,
    quote_pool_exact_out_eth_for_reth,
    select_best_venue_for_size,
)
from .inventory_regime import ExecutionMode, InventoryRiskPolicy
from .reth_shadow_monitor import (
    DEFAULT_REBALANCE_GAS,
    NOT_APPLIED_FILL_STATUS,
    PRICING_MODE_MARGINAL,
    PRICING_MODE_SIZE_AWARE,
    SHADOW_ONLY_FILL_STATUS,
    BlockObservation,
    BlockShadowEvaluation,
    BurnShadowComparison,
    VirtualInventoryLedger,
    VirtualRebalanceDelta,
)


class _IntegrityFault(ValueError):
    """A retained observation or proposed ledger cannot be reproduced."""


def _uint(value: int) -> int:
    if type(value) is not int or not 0 <= value <= UINT256_MAX:
        raise _IntegrityFault("invalid_input")
    return value


def _ceil(n: int, d: int) -> int:
    return (n + d - 1) // d


def _value(reth: int, mark: int) -> int:
    return _uint(reth * mark // WAD)


def _check_basis(mark: int, ask: int, policy: InventoryRiskPolicy, faults: set[str]) -> None:
    if (mark - ask) * BPS_SCALE // mark > policy.max_basis_stress_bps:
        faults.add("basis_stress_exceeded")


@dataclass(frozen=True, slots=True)
class TradeAttribution:
    tx_hash: str
    tx_index: int
    log_index: int
    mode: str
    pricing_mode: str
    venue: str | None
    reth_burned_wei: int
    eth_received_wei: int
    replacement_cost_wei: int
    gas_cost_wei: int
    bribe_wei: int
    replacement_profit_wei: int
    inventory_basis_delta_wei: int
    net_profit_wei: int
    eth_after_wei: int
    reth_after_wei: int

    def to_dict(self) -> dict[str, Any]:
        return {k: str(v) if k.endswith("_wei") else v for k, v in asdict(self).items()}


@dataclass(frozen=True, slots=True)
class BlockAttribution:
    """Proposed virtual changes, including diagnostics for a block refused by risk."""

    observation: BlockObservation
    ledger_before: VirtualInventoryLedger
    ledger_after: VirtualInventoryLedger
    previous_mark_wei: int | None
    mark_wei: int | None
    faults: tuple[str, ...]
    integrity_faults: tuple[str, ...]
    next_burn_reserve_wei: int | None = None
    trades: tuple[TradeAttribution, ...] = ()
    rebalance: VirtualRebalanceDelta | None = None
    opening_nav_wei: int | None = None
    closing_nav_wei: int | None = None
    inventory_mtm_wei: int | None = None
    rebalance_net_wei: int | None = None
    unexplained_residual_wei: int | None = None
    net_profit_wei: int | None = None

    @property
    def trade_count(self) -> int:
        return len(self.trades)

    def to_dict(self) -> dict[str, Any]:
        obs = self.observation
        amounts = {
            "previous_mark_wei": self.previous_mark_wei,
            "mark_wei": self.mark_wei,
            "next_burn_reserve_wei": self.next_burn_reserve_wei,
            "opening_nav_wei": self.opening_nav_wei,
            "closing_nav_wei": self.closing_nav_wei,
            "inventory_mtm_wei": self.inventory_mtm_wei,
            "replacement_profit_wei": sum(t.replacement_profit_wei for t in self.trades)
            if self.inventory_mtm_wei is not None
            else None,
            "inventory_basis_delta_wei": sum(t.inventory_basis_delta_wei for t in self.trades)
            if self.inventory_mtm_wei is not None
            else None,
            "rebalance_net_wei": self.rebalance_net_wei,
            "unexplained_residual_wei": self.unexplained_residual_wei,
            "net_profit_wei": self.net_profit_wei,
        }
        return {
            "schema": "oasis.reth-block-attribution.v1",
            "chain_id": obs.chain_id,
            "block_number": obs.block_number,
            "block_hash": obs.block_hash,
            "timestamp": obs.timestamp,
            "pricing_block_number": obs.pricing_block_number,
            "mark_source": "protocol_exchange_rate",
            **{k: None if v is None else str(v) for k, v in amounts.items()},
            "trade_count": self.trade_count,
            "trades": [trade.to_dict() for trade in self.trades],
            "rebalance": self.rebalance.to_dict() if self.rebalance else None,
            "ledger_before": self.ledger_before.to_dict(),
            "ledger_after": self.ledger_after.to_dict(),
            "faults": list(self.faults),
            "integrity_faults": list(self.integrity_faults),
            "execution_eligible": False,
            "release_permitted": False,
        }


def _snapshot(obs: BlockObservation, evaluation: BlockShadowEvaluation, faults: set[str]) -> None:
    if obs.chain_id != MAINNET_CHAIN_ID or type(evaluation.size_aware_pricing) is not bool:
        raise _IntegrityFault("snapshot_mismatch")
    for field in (
        "block_number",
        "block_hash",
        "timestamp",
        "base_fee_wei",
        "exchange_rate_wad",
        "pricing_block_number",
        "reth_total_collateral_wei",
    ):
        expected = getattr(obs, field)
        reported = getattr(evaluation, field)
        if type(reported) is not type(expected) or reported != expected:
            raise _IntegrityFault("snapshot_mismatch")
        if isinstance(expected, int):
            _uint(expected)
    if obs.pricing_block_number is None:
        faults.add("pricing_block_unknown")
    elif obs.pricing_block_number not in (obs.block_number, obs.block_number - 1):
        raise _IntegrityFault("pricing_block_mismatch")
    for ledger in (evaluation.ledger_before, evaluation.ledger_after):
        for item in fields(ledger):
            value = getattr(ledger, item.name)
            _uint(abs(value) if item.name == "cumulative_realized_virtual_profit_wei" else value)
        if ledger.last_rebal_timestamp_s > obs.timestamp:
            raise _IntegrityFault("snapshot_mismatch")

    burns = sorted(obs.observed_burns, key=lambda b: (b.tx_index, b.log_index))
    if len(burns) != len(evaluation.burn_comparisons):
        raise _IntegrityFault("burn_order_mismatch")
    if len({b.log_index for b in burns}) != len(burns):
        raise _IntegrityFault("duplicate_burn")
    tx_positions: dict[str, int] = {}
    tx_hashes: dict[int, str] = {}
    previous_log = -1
    for burn, row in zip(burns, evaluation.burn_comparisons, strict=True):
        if (
            burn.log_index <= previous_log
            or tx_positions.setdefault(burn.tx_hash, burn.tx_index) != burn.tx_index
            or tx_hashes.setdefault(burn.tx_index, burn.tx_hash) != burn.tx_hash
            or row.tx_hash != burn.tx_hash
            or row.actual_burner != burn.burner
            or _uint(row.block_number) != obs.block_number
            or _uint(row.tx_index) != burn.tx_index
            or _uint(row.log_index) != burn.log_index
            or _uint(row.reth_wei) != burn.reth_wei
            or _uint(row.eth_wei) != burn.eth_wei
        ):
            raise _IntegrityFault("burn_order_mismatch")
        previous_log = burn.log_index


def _check_inventory(
    ledger: VirtualInventoryLedger, policy: InventoryRiskPolicy, mark: int, faults: set[str]
) -> None:
    floor = max(policy.min_dust_sentinel_wei, ledger.min_dust_sentinel_wei)
    if min(ledger.eth_balance_wei, ledger.reth_balance_wei) < floor:
        faults.add("dust_sentinel_breach")
    if ledger.reth_balance_wei * mark > policy.max_inventory_eth_wei * WAD:
        faults.add("inventory_cap_exceeded")
    if ledger.unrebalanced_fill_count > policy.max_unrebalanced_fills:
        faults.add("unrebalanced_fill_limit")


def _inventory_gas_cost(evaluation: BlockShadowEvaluation, policy: InventoryRiskPolicy) -> int:
    reserve = _uint(evaluation.next_burn_reserve_wei)
    ceiling = max(
        policy.target_rebal_base_fee_wei,
        evaluation.ledger_before.rebalance_base_fee_ceiling_wei,
        evaluation.base_fee_wei,
    )
    units = _uint(evaluation.inventory_gas_units)
    if not units or reserve != max(units * ceiling, evaluation.ledger_before.peak_burn_gas_wei):
        raise _IntegrityFault("reserve_mismatch")
    return units * evaluation.base_fee_wei


def _inventory_quote(
    obs: BlockObservation, row: BurnShadowComparison, use_depth: bool, faults: set[str]
) -> int:
    cost = row.quoted_dex_effective_cost_wad
    if cost is None:
        raise _IntegrityFault("quote_mismatch")
    if not use_depth or not obs.pools:
        if (
            row.pricing_mode_used != PRICING_MODE_MARGINAL
            or obs.best_dex_liquidity <= 0
            or cost != obs.best_dex_effective_cost_wad
            or row.quoted_dex_venue != obs.best_dex_venue
        ):
            raise _IntegrityFault("quote_mismatch")
        faults.add("insufficient_dex_depth")
        return _uint(cost)

    selection = select_best_venue_for_size(obs.pools, row.reth_wei, obs.exchange_rate_wad)
    quote = selection.selected_quote
    if (
        quote is None
        or row.pricing_mode_used != PRICING_MODE_SIZE_AWARE
        or quote.effective_cost_wad != cost
        or quote.venue != row.quoted_dex_venue
        or quote.max_in_tick_reth_wei != row.quoted_max_in_tick_reth_wei
        or quote.active_tick_fill_bps != row.quoted_active_tick_fill_bps
        or quote.price_impact_bps != row.quoted_price_impact_bps
        or row.quoted_crosses_active_tick is not False
        or row.quoted_all_venues_cross_tick is not False
    ):
        raise _IntegrityFault("quote_mismatch")
    if not quote.executable_in_active_tick or quote.eth_in_wei is None:
        faults.add("insufficient_dex_depth")
    return _uint(cost)


def _check_replacements(
    obs: BlockObservation, trades: list[TradeAttribution], faults: set[str]
) -> None:
    """A single snapshot cannot supply its first marginal units more than once."""
    requirements: dict[str, tuple[int, int]] = {}
    for trade in trades:
        if trade.pricing_mode != PRICING_MODE_SIZE_AWARE or trade.venue is None:
            faults.add("insufficient_dex_depth")
            continue
        amount, cost = requirements.get(trade.venue, (0, 0))
        requirements[trade.venue] = (
            _uint(amount + trade.reth_burned_wei),
            _uint(cost + trade.replacement_cost_wei),
        )
    for venue, (amount, budget) in requirements.items():
        pools = [p for p in obs.pools if p.get("venue") == venue]
        if len(pools) != 1:
            raise _IntegrityFault("quote_mismatch")
        quote = quote_pool_exact_out_eth_for_reth(pools[0], amount)
        if (
            quote is None
            or not quote.executable_in_active_tick
            or quote.eth_in_wei is None
            or quote.eth_in_wei > budget
        ):
            faults.add("insufficient_dex_depth")


def _burn(
    obs: BlockObservation,
    row: BurnShadowComparison,
    before: VirtualInventoryLedger,
    policy: InventoryRiskPolicy,
    use_depth: bool,
    faults: set[str],
) -> TradeAttribution | None:
    decision = row.decision
    mode = row.engine_mode
    amount = _uint(row.recommended_inventory_reth_wei)
    atomic = _uint(row.recommended_atomic_reth_wei)
    bribe = _uint(row.recommended_bribe_wei)
    if decision is None:
        if mode is not ExecutionMode.REJECT or amount or atomic or bribe:
            raise _IntegrityFault("decision_mismatch")
    elif (
        decision.mode is not mode
        or _uint(decision.recommended_inventory_reth_wei) != amount
        or _uint(decision.recommended_atomic_reth_wei) != atomic
        or _uint(decision.recommended_bribe_wei) != bribe
        or decision.expected_net_profit_wei != row.expected_net_profit_wei
        or decision.inventory_ev_wei != row.inventory_ev_wei
        or decision.atomic_ev_wei != row.atomic_ev_wei
        or (mode is not ExecutionMode.REJECT and amount + atomic != row.reth_wei)
    ):
        raise _IntegrityFault("decision_mismatch")
    actual = (
        _uint(row.virtual_fill_reth_wei),
        _uint(row.virtual_fill_eth_received_wei),
        _uint(row.virtual_fill_replacement_cost_wei),
        _uint(row.virtual_fill_gas_cost_wei),
        _uint(row.virtual_fill_bribe_wei),
        row.virtual_fill_profit_wei,
    )
    if type(row.virtual_fill_profit_wei) is not int or type(row.virtual_fill_applied) is not bool:
        raise _IntegrityFault("invalid_input")
    if mode is ExecutionMode.REJECT or mode is ExecutionMode.PURE_ATOMIC:
        if (
            amount
            or row.virtual_fill_applied
            or any(actual)
            or row.virtual_fill_status != NOT_APPLIED_FILL_STATUS
        ):
            raise _IntegrityFault("fill_mismatch")
        return None
    available = max(0, before.reth_balance_wei - policy.min_dust_sentinel_wei)
    if (
        decision is None
        or not amount
        or amount != min(available, row.reth_wei)
        or mode is not (ExecutionMode.HYBRID_SPLIT if atomic else ExecutionMode.LIGHT_INVENTORY)
    ):
        raise _IntegrityFault("decision_mismatch")

    regime = decision.regime
    gas = _uint(regime.inventory_gas_cost_wei)
    ask = _inventory_quote(obs, row, use_depth, faults)
    mark = obs.exchange_rate_wad
    gross = row.reth_wei * (mark - ask) // WAD
    surplus = gross - gas - regime.amortized_rebal_cost_wei + regime.net_carry_and_risk_wei
    if (
        regime.gross_spread_wei != gross
        or decision.expected_net_profit_wei != surplus - bribe
        or decision.inventory_ev_wei <= 0
        or decision.inventory_net_wei != decision.expected_net_profit_wei
    ):
        raise _IntegrityFault("decision_mismatch")
    # The protocol reports the floored ETH value of one whole rETH. A direct
    # redemption may use the more precise ratio but cannot exceed this interval.
    if not row.reth_wei * mark // WAD <= row.eth_wei < _ceil(row.reth_wei * (mark + 1), WAD):
        faults.add("redemption_mismatch")
    received = row.eth_wei * amount // row.reth_wei
    paid = _ceil(bribe * amount, row.reth_wei)
    new_reth = before.reth_balance_wei - amount
    new_eth = before.eth_balance_wei + received - gas - paid
    if min(new_reth, new_eth) < before.min_dust_sentinel_wei:
        if (
            row.virtual_fill_applied
            or any(actual)
            or row.virtual_fill_status != "skipped_dust_sentinel_guard"
        ):
            raise _IntegrityFault("fill_mismatch")
        faults.add("dust_sentinel_breach")
        return None
    replacement = _ceil(amount * ask, WAD)
    profit = received - replacement - gas - paid
    if (
        not row.virtual_fill_applied
        or row.virtual_fill_status != SHADOW_ONLY_FILL_STATUS
        or actual != (amount, received, replacement, gas, paid, profit)
    ):
        raise _IntegrityFault("fill_mismatch")
    # The partial leg still pays the full inventory transaction gas and
    # carries the same opening position. Apply the model's limits to that
    # leg, without posting either forecast to cash.
    _check_basis(mark, ask, policy, faults)
    leg_surplus = surplus - gross + amount * (mark - ask) // WAD
    if min(profit, leg_surplus - paid) < policy.min_net_profit_wei:
        faults.add("inventory_profit_below_minimum")
    elif paid * BPS_SCALE > leg_surplus * policy.max_bribe_share_bps:
        faults.add("inventory_bribe_share_exceeded")
    basis = replacement + _value(new_reth, mark) - _value(before.reth_balance_wei, mark)
    return TradeAttribution(
        row.tx_hash,
        row.tx_index,
        row.log_index,
        mode.value,
        row.pricing_mode_used,
        row.quoted_dex_venue,
        amount,
        received,
        replacement,
        gas,
        paid,
        profit,
        basis,
        profit + basis,
        new_eth,
        new_reth,
    )


def _rebalance_price(
    obs: BlockObservation,
    evaluation: BlockShadowEvaluation,
    before: VirtualInventoryLedger,
    policy: InventoryRiskPolicy,
    faults: set[str],
    cash: int,
) -> int | None:
    due = (
        before.reth_balance_wei < before.rebalance_trigger_reth_wei
        or before.unrebalanced_fill_count >= policy.max_unrebalanced_fills
    )
    if not due or obs.base_fee_wei > before.rebalance_base_fee_ceiling_wei or cash <= 0:
        return None
    ask = obs.best_dex_effective_cost_wad
    if ask is None and obs.pools:
        probe = select_best_venue_for_size(
            obs.pools, evaluation.probe_size_reth_wei, obs.exchange_rate_wad
        )
        ask = probe.marginal_best_effective_cost_wad
    if ask is None or obs.best_dex_liquidity <= 0:
        faults.add("insufficient_dex_depth")
        return None
    if evaluation.size_aware_pricing and obs.pools:
        estimate = cash * WAD // ask
        if not estimate:
            return None
        quote = select_best_venue_for_size(obs.pools, estimate, obs.exchange_rate_wad)
        ask = quote.effective_cost_wad
        if ask is None:
            faults.add("insufficient_dex_depth")
    else:
        faults.add("insufficient_dex_depth")
    return ask


def _rebalance(
    obs: BlockObservation,
    evaluation: BlockShadowEvaluation,
    before: VirtualInventoryLedger,
    policy: InventoryRiskPolicy,
    faults: set[str],
) -> tuple[VirtualInventoryLedger, int]:
    """Reproduce the monitor's default rebalance and independently price its final size."""
    row = evaluation.rebalance
    if type(row.executed) is not bool:
        raise _IntegrityFault("invalid_input")
    spent, acquired, gas = (
        _uint(row.eth_spent_wei),
        _uint(row.reth_acquired_wei),
        _uint(row.gas_cost_wei),
    )
    expected_gas = _uint(DEFAULT_REBALANCE_GAS * obs.base_fee_wei)
    cash = before.usable_eth_wei - expected_gas - evaluation.next_burn_reserve_wei
    ask = _rebalance_price(obs, evaluation, before, policy, faults, cash)
    if ask is None or cash * WAD // ask == 0:
        if row.executed or spent or acquired or gas or row.status != NOT_APPLIED_FILL_STATUS:
            raise _IntegrityFault("rebalance_mismatch")
        return before, 0
    if (
        not row.executed
        or row.status != SHADOW_ONLY_FILL_STATUS
        or gas != expected_gas
        or acquired != cash * WAD // ask
        or spent != _ceil(acquired * ask, WAD)
    ):
        raise _IntegrityFault("rebalance_mismatch")
    if evaluation.size_aware_pricing and obs.pools:
        actual = select_best_venue_for_size(
            obs.pools, acquired, obs.exchange_rate_wad
        ).selected_quote
        if (
            actual is None
            or not actual.executable_in_active_tick
            or actual.eth_in_wei is None
            or actual.eth_in_wei > spent
        ):
            faults.add("insufficient_dex_depth")
    after = replace(
        before,
        eth_balance_wei=before.eth_balance_wei - spent - gas,
        reth_balance_wei=before.reth_balance_wei + acquired,
        virtual_rebalances_count=before.virtual_rebalances_count + 1,
        cumulative_gas_spent_wei=before.cumulative_gas_spent_wei + gas,
        cumulative_rebalance_gas_spent_wei=before.cumulative_rebalance_gas_spent_wei + gas,
        cumulative_rebalance_reth_acquired_wei=before.cumulative_rebalance_reth_acquired_wei
        + acquired,
        cumulative_rebalance_eth_spent_wei=before.cumulative_rebalance_eth_spent_wei + spent,
        cumulative_realized_virtual_profit_wei=before.cumulative_realized_virtual_profit_wei - gas,
        last_rebal_timestamp_s=obs.timestamp,
        unrebalanced_fill_count=0,
    )
    mark = obs.exchange_rate_wad
    _check_basis(mark, ask, policy, faults)
    value_change = _value(after.reth_balance_wei, mark) - _value(before.reth_balance_wei, mark)
    net = value_change - spent - gas
    if net < policy.min_net_profit_wei:
        faults.add("rebalance_profit_below_minimum")
    return after, net


def attribute_block(
    observation: BlockObservation,
    evaluation: BlockShadowEvaluation,
    policy: InventoryRiskPolicy,
    *,
    previous_mark_wei: int | None = None,
) -> BlockAttribution:
    """Replay the proposed block. Reject the entire proposal on any fault.

    Economic refusals retain their hypothetical NAV change. Integrity failures
    invalidate it. An absent starting mark means this is the first observation.
    """
    obs = observation
    before, after = evaluation.ledger_before, evaluation.ledger_after
    faults: set[str] = set()
    try:
        _snapshot(obs, evaluation, faults)
        mark = _uint(obs.exchange_rate_wad)
        prior = mark if previous_mark_wei is None else _uint(previous_mark_wei)
        if not prior or not mark:
            raise _IntegrityFault("invalid_input")
        current = before
        _check_inventory(before, policy, mark, faults)
        gas = _inventory_gas_cost(evaluation, policy)
        if gas > current.usable_eth_wei:
            faults.add("insufficient_gas_reserve")
        collateral = obs.reth_total_collateral_wei
        trades: list[TradeAttribution] = []
        for row in evaluation.burn_comparisons:
            trade = _burn(obs, row, current, policy, evaluation.size_aware_pricing, faults)
            # Earlier on-chain redemptions consume protocol collateral in log order,
            # including atomic winners and rejected opportunities. Only our modeled
            # inventory leg changes the virtual wallet. Do not count a refill without
            # independent evidence between two logs.
            available = collateral
            collateral = max(0, collateral - row.eth_wei)
            if trade is None:
                continue
            if gas != trade.gas_cost_wei:
                raise _IntegrityFault("reserve_mismatch")
            if gas > current.usable_eth_wei:
                faults.add("insufficient_gas_reserve")
            trades.append(trade)
            if trade.eth_received_wei > available:
                faults.add("insufficient_collateral")
            current = replace(
                current,
                reth_balance_wei=trade.reth_after_wei,
                eth_balance_wei=trade.eth_after_wei,
                total_burns=current.total_burns + 1,
                virtual_wins=current.virtual_wins + 1,
                unrebalanced_fill_count=current.unrebalanced_fill_count + 1,
                cumulative_reth_burned_wei=current.cumulative_reth_burned_wei
                + trade.reth_burned_wei,
                cumulative_eth_received_wei=current.cumulative_eth_received_wei
                + trade.eth_received_wei,
                cumulative_gas_spent_wei=current.cumulative_gas_spent_wei + trade.gas_cost_wei,
                peak_burn_gas_wei=max(current.peak_burn_gas_wei, trade.gas_cost_wei),
                cumulative_bribes_spent_wei=current.cumulative_bribes_spent_wei + trade.bribe_wei,
                cumulative_realized_virtual_profit_wei=current.cumulative_realized_virtual_profit_wei
                + trade.replacement_profit_wei,
            )
            _check_inventory(current, policy, mark, faults)

        _check_replacements(obs, trades, faults)
        expected, rebalance_net = _rebalance(obs, evaluation, current, policy, faults)
        _check_inventory(expected, policy, mark, faults)
        opening = _uint(before.nav_eth_wei(prior))
        closing = _uint(after.nav_eth_wei(mark))
        mtm = _value(before.reth_balance_wei, mark) - _value(before.reth_balance_wei, prior)
        net = mtm + sum(t.net_profit_wei for t in trades) + rebalance_net
        residual = closing - opening - net
    except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
        code = str(exc) if isinstance(exc, _IntegrityFault) else "invalid_input"
        return BlockAttribution(obs, before, after, None, None, (code,), (code,))

    hard: list[str] = []
    if after != expected:
        hard.append("ledger_mismatch")
    if residual:
        hard.append("unexplained_residual")
    return BlockAttribution(
        observation=obs,
        ledger_before=before,
        ledger_after=after,
        previous_mark_wei=previous_mark_wei,
        mark_wei=mark,
        faults=(*hard, *sorted(faults)),
        integrity_faults=tuple(hard),
        next_burn_reserve_wei=evaluation.next_burn_reserve_wei,
        trades=tuple(trades),
        rebalance=evaluation.rebalance,
        opening_nav_wei=opening,
        closing_nav_wei=closing,
        inventory_mtm_wei=mtm,
        rebalance_net_wei=rebalance_net,
        unexplained_residual_wei=residual,
        net_profit_wei=None if hard else net,
    )
