"""Pure-integer rETH burn light-inventory vs. pure-atomic regime-switching engine.

Evaluates whether a Rocket Pool rETH burn arbitrage opportunity should execute via:
- ``LIGHT_INVENTORY``: burn resting rETH inventory (saving swap/flash overhead),
- ``PURE_ATOMIC``: flash/swap rETH and burn atomically (zero inventory hold risk),
- ``HYBRID_SPLIT``: exhaust usable resting rETH inventory and cover overflow atomically,
- ``REJECT``: fail closed on invalid, stressed, or unprofitable inputs.

All monetary, rate, gas, and fee values are strict Python ``int`` values (never
``bool`` or ``float``). Profits are floored, costs are ceiled, and at least
``min_dust_sentinel_wei`` is preserved untouched in both rETH and ETH balances.

Zero signing, RPC, key, or broadcast authority (``execution_eligible = False``).
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Final

WAD: Final[int] = 10**18
BPS_SCALE: Final[int] = 10_000
SECONDS_PER_YEAR: Final[int] = 31_536_000
DEFAULT_REPLENISH_SWAP_GAS: Final[int] = 130_000
DEFAULT_DUST_SENTINEL_SAVED_GAS: Final[int] = 17_100
MAX_MINIPOOL_COUNT: Final[int] = 8

# Live forensic calibration points: (atomic_gas, inventory_gas) per minipool count.
_CALIBRATED_GAS_CURVES: Final[tuple[tuple[int, int], ...]] = (
    (181_900, 144_500),  # 0d
    (228_500, 193_686),  # 1d
    (269_000, 236_000),  # 2d
)
_ATOMIC_MARGINAL_STEP: Final[int] = _CALIBRATED_GAS_CURVES[2][0] - _CALIBRATED_GAS_CURVES[1][0]
_INVENTORY_MARGINAL_STEP: Final[int] = _CALIBRATED_GAS_CURVES[2][1] - _CALIBRATED_GAS_CURVES[1][1]


def _check_strict_int(value: object, name: str, *, non_negative: bool = False) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a strict int, got {type(value).__name__}")
    if non_negative and value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def _check_positive_int(value: object, name: str) -> int:
    checked = _check_strict_int(value, name, non_negative=True)
    if checked <= 0:
        raise ValueError(f"{name} must be positive")
    return checked


def _check_bps(value: object, name: str) -> int:
    checked = _check_strict_int(value, name, non_negative=True)
    if checked > BPS_SCALE:
        raise ValueError(f"{name} must be in 0..{BPS_SCALE}")
    return checked


def _ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return -((-numerator) // denominator)


def _compute_net_carry_wei(
    *,
    notional_eth_wei: int,
    annual_staking_carry_bps: int,
    annual_capital_cost_bps: int,
    expected_hold_seconds: int,
) -> int:
    """Compute signed net carry in wei with conservative rounding.

    Positive carry income is floored; negative carry cost is ceiled in magnitude.
    """
    if notional_eth_wei <= 0 or expected_hold_seconds <= 0:
        return 0
    net_carry_bps = annual_staking_carry_bps - annual_capital_cost_bps
    if net_carry_bps == 0:
        return 0
    denominator = BPS_SCALE * SECONDS_PER_YEAR
    numerator = notional_eth_wei * abs(net_carry_bps) * expected_hold_seconds
    if net_carry_bps > 0:
        return numerator // denominator
    return -_ceil_div(numerator, denominator)


class ExecutionMode(StrEnum):
    """Execution regime selected for an rETH burn arbitrage opportunity."""

    PURE_ATOMIC = "pure_atomic"
    LIGHT_INVENTORY = "light_inventory"
    HYBRID_SPLIT = "hybrid_split"
    REJECT = "reject"


@dataclass(frozen=True, slots=True)
class GasProfile:
    """Calibrated gas consumption profile for atomic vs. inventory rETH burns."""

    atomic_gas: int
    inventory_gas: int
    replenish_swap_gas: int
    dust_sentinel_saved_gas: int = DEFAULT_DUST_SENTINEL_SAVED_GAS

    def __post_init__(self) -> None:
        atomic = _check_positive_int(self.atomic_gas, "atomic_gas")
        inventory = _check_positive_int(self.inventory_gas, "inventory_gas")
        if atomic < inventory:
            raise ValueError("atomic_gas must be >= inventory_gas")
        _check_strict_int(self.replenish_swap_gas, "replenish_swap_gas", non_negative=True)
        _check_strict_int(
            self.dust_sentinel_saved_gas, "dust_sentinel_saved_gas", non_negative=True
        )

    @property
    def gas_delta(self) -> int:
        """Gas saved per burn by executing from resting inventory."""
        return self.atomic_gas - self.inventory_gas


@dataclass(frozen=True, slots=True)
class InventoryRiskPolicy:
    """Hard owner-approved risk, carry, and replenishment policy bounds."""

    max_inventory_eth_wei: int
    min_dust_sentinel_wei: int = 1
    max_basis_stress_bps: int = 50
    max_unrebalanced_fills: int = 8
    target_rebal_base_fee_wei: int = 100_000_000  # 0.1 Gwei
    annual_staking_carry_bps: int = 300
    annual_capital_cost_bps: int = 500
    min_net_profit_wei: int = 1
    max_bribe_share_bps: int = 9_500

    def __post_init__(self) -> None:
        _check_positive_int(self.max_inventory_eth_wei, "max_inventory_eth_wei")
        _check_strict_int(self.min_dust_sentinel_wei, "min_dust_sentinel_wei", non_negative=True)
        _check_bps(self.max_basis_stress_bps, "max_basis_stress_bps")
        _check_positive_int(self.max_unrebalanced_fills, "max_unrebalanced_fills")
        _check_strict_int(
            self.target_rebal_base_fee_wei, "target_rebal_base_fee_wei", non_negative=True
        )
        _check_bps(self.annual_staking_carry_bps, "annual_staking_carry_bps")
        _check_bps(self.annual_capital_cost_bps, "annual_capital_cost_bps")
        _check_strict_int(self.min_net_profit_wei, "min_net_profit_wei", non_negative=True)
        _check_bps(self.max_bribe_share_bps, "max_bribe_share_bps")


@dataclass(frozen=True, slots=True)
class InventoryState:
    """Authoritative integer-base-unit vault balance and fill tracking state."""

    reth_balance_wei: int
    eth_balance_wei: int
    cumulative_burned_reth_wei: int = 0
    unrebalanced_fill_count: int = 0
    last_rebal_timestamp_s: int = 0

    def __post_init__(self) -> None:
        _check_strict_int(self.reth_balance_wei, "reth_balance_wei", non_negative=True)
        _check_strict_int(self.eth_balance_wei, "eth_balance_wei", non_negative=True)
        _check_strict_int(
            self.cumulative_burned_reth_wei, "cumulative_burned_reth_wei", non_negative=True
        )
        _check_strict_int(
            self.unrebalanced_fill_count, "unrebalanced_fill_count", non_negative=True
        )
        _check_strict_int(self.last_rebal_timestamp_s, "last_rebal_timestamp_s", non_negative=True)


@dataclass(frozen=True, slots=True)
class RethBurnOpportunity:
    """Immutable snapshot of a single rETH protocol burn arbitrage candidate."""

    chain_id: int
    block_number: int
    base_fee_wei: int
    minipool_count: int
    reth_burn_amount_wei: int
    protocol_exchange_rate_wad: int
    secondary_dex_rate_wad: int
    eth_price_usd_micros: int
    expected_fills_per_rebalance: int = 8
    expected_hold_seconds: int = 3_600
    competitor_bribe_share_bps: int = 8_500

    def __post_init__(self) -> None:
        _check_positive_int(self.chain_id, "chain_id")
        _check_strict_int(self.block_number, "block_number", non_negative=True)
        _check_strict_int(self.base_fee_wei, "base_fee_wei", non_negative=True)
        mp = _check_strict_int(self.minipool_count, "minipool_count", non_negative=True)
        if mp > MAX_MINIPOOL_COUNT:
            raise ValueError(f"minipool_count must be in 0..{MAX_MINIPOOL_COUNT}")
        # Economic quantities are strict ints; non-positive values fail closed in evaluation.
        _check_strict_int(self.reth_burn_amount_wei, "reth_burn_amount_wei")
        _check_strict_int(self.protocol_exchange_rate_wad, "protocol_exchange_rate_wad")
        _check_strict_int(self.secondary_dex_rate_wad, "secondary_dex_rate_wad")
        _check_positive_int(self.eth_price_usd_micros, "eth_price_usd_micros")
        _check_positive_int(self.expected_fills_per_rebalance, "expected_fills_per_rebalance")
        _check_strict_int(self.expected_hold_seconds, "expected_hold_seconds", non_negative=True)
        _check_bps(self.competitor_bribe_share_bps, "competitor_bribe_share_bps")


@dataclass(frozen=True, slots=True)
class RegimeDecision:
    """Pure-integer regime comparison and sizing decision (no signing authority)."""

    mode: ExecutionMode
    recommended_inventory_reth_wei: int
    recommended_atomic_reth_wei: int
    gross_spread_wei: int
    atomic_gas_cost_wei: int
    inventory_gas_cost_wei: int
    gas_advantage_wei: int
    amortized_rebal_cost_wei: int
    net_carry_and_risk_wei: int
    atomic_max_bribe_wei: int
    inventory_max_bribe_wei: int
    bid_advantage_wei: int
    base_fee_flip_wei: int
    recommended_bribe_wei: int
    expected_net_profit_wei: int
    rejection_reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ReplenishmentPlan:
    """Async ETH -> rETH batch replenishment plan preserving the dust sentinel."""

    should_replenish: bool
    eth_to_swap_wei: int
    expected_reth_out_wei: int
    estimated_gas_cost_wei: int
    reason: str
    triggers: tuple[str, ...]


def calibrated_reth_gas_profile(minipool_count: int) -> GasProfile:
    """Return a forensic-calibrated GasProfile for ``minipool_count`` in ``0..8``.

    Calibration points match live measurements:
    - ``0d``: 181,900 atomic vs 144,500 inventory
    - ``1d``: 228,500 atomic vs 193,686 inventory
    - ``2d``: 269,000 atomic vs 236,000 inventory
    - ``3..8``: linear extrapolation from the ``1d -> 2d`` marginal step.
    """
    mp = _check_strict_int(minipool_count, "minipool_count", non_negative=True)
    if mp > MAX_MINIPOOL_COUNT:
        raise ValueError(f"minipool_count must be in 0..{MAX_MINIPOOL_COUNT}")
    if mp < len(_CALIBRATED_GAS_CURVES):
        atomic_gas, inventory_gas = _CALIBRATED_GAS_CURVES[mp]
    else:
        extra = mp - 2
        base_atomic, base_inventory = _CALIBRATED_GAS_CURVES[2]
        atomic_gas = base_atomic + extra * _ATOMIC_MARGINAL_STEP
        inventory_gas = base_inventory + extra * _INVENTORY_MARGINAL_STEP
    return GasProfile(
        atomic_gas=atomic_gas,
        inventory_gas=inventory_gas,
        replenish_swap_gas=DEFAULT_REPLENISH_SWAP_GAS,
        dust_sentinel_saved_gas=DEFAULT_DUST_SENTINEL_SAVED_GAS,
    )


def compute_base_fee_flip_wei(
    gas_profile: GasProfile,
    *,
    amortized_fixed_cost_wei: int,
    bribe_share_bps: int = 8_500,
) -> int:
    """Return ceiling ``baseFee`` (wei) where bribe share of gas delta covers fixed cost.

    Solves ``(bribe_share_bps / 10_000) * (gas_delta * baseFee) >= amortized_fixed_cost_wei``
    using exact integer ceiling division.
    """
    if not isinstance(gas_profile, GasProfile):
        raise TypeError(f"gas_profile must be a GasProfile, got {type(gas_profile).__name__}")
    fixed_cost = _check_strict_int(
        amortized_fixed_cost_wei, "amortized_fixed_cost_wei", non_negative=True
    )
    share_bps = _check_bps(bribe_share_bps, "bribe_share_bps")
    if fixed_cost == 0:
        return 0
    denominator = share_bps * gas_profile.gas_delta
    if denominator <= 0:
        raise ValueError(
            "cannot compute finite base_fee flip when gas_delta or bribe_share_bps is 0"
        )
    return _ceil_div(fixed_cost * BPS_SCALE, denominator)


def _reject_decision(
    *,
    reasons: tuple[str, ...],
    gross_spread_wei: int = 0,
    atomic_gas_cost_wei: int = 0,
    inventory_gas_cost_wei: int = 0,
    amortized_rebal_cost_wei: int = 0,
    net_carry_and_risk_wei: int = 0,
    atomic_max_bribe_wei: int = 0,
    inventory_max_bribe_wei: int = 0,
    base_fee_flip_wei: int = 0,
    expected_net_profit_wei: int = 0,
) -> RegimeDecision:
    return RegimeDecision(
        mode=ExecutionMode.REJECT,
        recommended_inventory_reth_wei=0,
        recommended_atomic_reth_wei=0,
        gross_spread_wei=gross_spread_wei,
        atomic_gas_cost_wei=atomic_gas_cost_wei,
        inventory_gas_cost_wei=inventory_gas_cost_wei,
        gas_advantage_wei=atomic_gas_cost_wei - inventory_gas_cost_wei,
        amortized_rebal_cost_wei=amortized_rebal_cost_wei,
        net_carry_and_risk_wei=net_carry_and_risk_wei,
        atomic_max_bribe_wei=atomic_max_bribe_wei,
        inventory_max_bribe_wei=inventory_max_bribe_wei,
        bid_advantage_wei=inventory_max_bribe_wei - atomic_max_bribe_wei,
        base_fee_flip_wei=base_fee_flip_wei,
        recommended_bribe_wei=0,
        expected_net_profit_wei=expected_net_profit_wei,
        rejection_reasons=reasons,
    )


def evaluate_inventory_vs_atomic_regime(
    opp: RethBurnOpportunity,
    state: InventoryState,
    policy: InventoryRiskPolicy,
    gas_profile: GasProfile | None = None,
) -> RegimeDecision:
    """Evaluate light-inventory, hybrid-split, pure-atomic, or reject for an rETH burn."""
    if not isinstance(opp, RethBurnOpportunity):
        raise TypeError("opp must be a RethBurnOpportunity")
    if not isinstance(state, InventoryState):
        raise TypeError("state must be an InventoryState")
    if not isinstance(policy, InventoryRiskPolicy):
        raise TypeError("policy must be an InventoryRiskPolicy")

    gp = calibrated_reth_gas_profile(opp.minipool_count) if gas_profile is None else gas_profile
    if not isinstance(gp, GasProfile):
        raise TypeError("gas_profile must be a GasProfile or None")

    input_reasons: list[str] = []
    if opp.protocol_exchange_rate_wad <= 0:
        input_reasons.append("non_positive_protocol_rate")
    if opp.secondary_dex_rate_wad <= 0:
        input_reasons.append("non_positive_dex_rate")
    if opp.reth_burn_amount_wei <= 0:
        input_reasons.append("non_positive_burn_amount")
    if input_reasons:
        return _reject_decision(reasons=tuple(input_reasons))

    rate_spread_wad = opp.protocol_exchange_rate_wad - opp.secondary_dex_rate_wad
    if rate_spread_wad <= 0:
        return _reject_decision(reasons=("non_positive_spread",))

    gross_spread_wei = (opp.reth_burn_amount_wei * rate_spread_wad) // WAD
    atomic_gas_cost_wei = opp.base_fee_wei * gp.atomic_gas
    inventory_gas_cost_wei = opp.base_fee_wei * gp.inventory_gas
    gas_advantage_wei = atomic_gas_cost_wei - inventory_gas_cost_wei

    fills_per_rebal = max(1, opp.expected_fills_per_rebalance)
    rebal_base_fee_wei = min(opp.base_fee_wei, policy.target_rebal_base_fee_wei)
    amortized_rebal_cost_wei = _ceil_div(
        gp.replenish_swap_gas * rebal_base_fee_wei, fills_per_rebal
    )
    target_amortized_rebal_cost_wei = _ceil_div(
        gp.replenish_swap_gas * policy.target_rebal_base_fee_wei, fills_per_rebal
    )

    usable_reth = max(0, state.reth_balance_wei - policy.min_dust_sentinel_wei)
    held_eth_value_wei = (usable_reth * opp.protocol_exchange_rate_wad) // WAD
    carry_notional_eth_wei = min(held_eth_value_wei, policy.max_inventory_eth_wei)
    net_carry_and_risk_wei = _compute_net_carry_wei(
        notional_eth_wei=carry_notional_eth_wei,
        annual_staking_carry_bps=policy.annual_staking_carry_bps,
        annual_capital_cost_bps=policy.annual_capital_cost_bps,
        expected_hold_seconds=opp.expected_hold_seconds,
    )

    carry_drag_wei = max(0, -net_carry_and_risk_wei)
    flip_fixed_cost_wei = target_amortized_rebal_cost_wei + carry_drag_wei
    if gp.gas_delta > 0 and opp.competitor_bribe_share_bps > 0:
        base_fee_flip_wei = compute_base_fee_flip_wei(
            gp,
            amortized_fixed_cost_wei=flip_fixed_cost_wei,
            bribe_share_bps=opp.competitor_bribe_share_bps,
        )
    else:
        base_fee_flip_wei = 0

    atomic_surplus_wei = gross_spread_wei - atomic_gas_cost_wei
    inventory_surplus_wei = (
        gross_spread_wei
        - inventory_gas_cost_wei
        - amortized_rebal_cost_wei
        + net_carry_and_risk_wei
    )

    atomic_max_bribe_wei = (
        (atomic_surplus_wei * policy.max_bribe_share_bps) // BPS_SCALE
        if atomic_surplus_wei > 0
        else 0
    )
    inventory_max_bribe_wei = (
        (inventory_surplus_wei * policy.max_bribe_share_bps) // BPS_SCALE
        if inventory_surplus_wei > 0
        else 0
    )
    bid_advantage_wei = inventory_max_bribe_wei - atomic_max_bribe_wei

    effective_bribe_share_bps = min(opp.competitor_bribe_share_bps, policy.max_bribe_share_bps)
    atomic_bribe_wei = (
        (atomic_surplus_wei * effective_bribe_share_bps) // BPS_SCALE
        if atomic_surplus_wei > 0
        else 0
    )
    atomic_net_profit_wei = atomic_surplus_wei - atomic_bribe_wei

    inventory_bribe_wei = (
        (inventory_surplus_wei * effective_bribe_share_bps) // BPS_SCALE
        if inventory_surplus_wei > 0
        else 0
    )
    inventory_net_profit_wei = inventory_surplus_wei - inventory_bribe_wei

    spread_bps = (rate_spread_wad * BPS_SCALE) // opp.protocol_exchange_rate_wad
    basis_stress_breached = spread_bps > policy.max_basis_stress_bps
    inventory_economical = (
        not basis_stress_breached
        and inventory_max_bribe_wei > atomic_max_bribe_wei
        and inventory_net_profit_wei >= policy.min_net_profit_wei
    )

    reasons: list[str] = []
    if basis_stress_breached:
        reasons.append("basis_stress_limit_exceeded")

    if usable_reth == 0:
        if atomic_max_bribe_wei > 0 and atomic_net_profit_wei >= policy.min_net_profit_wei:
            return RegimeDecision(
                mode=ExecutionMode.PURE_ATOMIC,
                recommended_inventory_reth_wei=0,
                recommended_atomic_reth_wei=opp.reth_burn_amount_wei,
                gross_spread_wei=gross_spread_wei,
                atomic_gas_cost_wei=atomic_gas_cost_wei,
                inventory_gas_cost_wei=inventory_gas_cost_wei,
                gas_advantage_wei=gas_advantage_wei,
                amortized_rebal_cost_wei=amortized_rebal_cost_wei,
                net_carry_and_risk_wei=net_carry_and_risk_wei,
                atomic_max_bribe_wei=atomic_max_bribe_wei,
                inventory_max_bribe_wei=inventory_max_bribe_wei,
                bid_advantage_wei=bid_advantage_wei,
                base_fee_flip_wei=base_fee_flip_wei,
                recommended_bribe_wei=atomic_bribe_wei,
                expected_net_profit_wei=atomic_net_profit_wei,
                rejection_reasons=(),
            )
        reasons.append("no_usable_inventory")
        if atomic_max_bribe_wei <= 0:
            reasons.append("atomic_unprofitable_after_gas")
        elif atomic_net_profit_wei < policy.min_net_profit_wei:
            reasons.append("below_min_net_profit")
        return _reject_decision(
            reasons=tuple(reasons),
            gross_spread_wei=gross_spread_wei,
            atomic_gas_cost_wei=atomic_gas_cost_wei,
            inventory_gas_cost_wei=inventory_gas_cost_wei,
            amortized_rebal_cost_wei=amortized_rebal_cost_wei,
            net_carry_and_risk_wei=net_carry_and_risk_wei,
            atomic_max_bribe_wei=atomic_max_bribe_wei,
            inventory_max_bribe_wei=inventory_max_bribe_wei,
            base_fee_flip_wei=base_fee_flip_wei,
            expected_net_profit_wei=atomic_net_profit_wei,
        )

    if opp.reth_burn_amount_wei > usable_reth:
        if inventory_economical:
            return RegimeDecision(
                mode=ExecutionMode.HYBRID_SPLIT,
                recommended_inventory_reth_wei=usable_reth,
                recommended_atomic_reth_wei=opp.reth_burn_amount_wei - usable_reth,
                gross_spread_wei=gross_spread_wei,
                atomic_gas_cost_wei=atomic_gas_cost_wei,
                inventory_gas_cost_wei=inventory_gas_cost_wei,
                gas_advantage_wei=gas_advantage_wei,
                amortized_rebal_cost_wei=amortized_rebal_cost_wei,
                net_carry_and_risk_wei=net_carry_and_risk_wei,
                atomic_max_bribe_wei=atomic_max_bribe_wei,
                inventory_max_bribe_wei=inventory_max_bribe_wei,
                bid_advantage_wei=bid_advantage_wei,
                base_fee_flip_wei=base_fee_flip_wei,
                recommended_bribe_wei=inventory_bribe_wei,
                expected_net_profit_wei=inventory_net_profit_wei,
                rejection_reasons=(),
            )
        if atomic_surplus_wei > 0 and atomic_net_profit_wei >= policy.min_net_profit_wei:
            return RegimeDecision(
                mode=ExecutionMode.PURE_ATOMIC,
                recommended_inventory_reth_wei=0,
                recommended_atomic_reth_wei=opp.reth_burn_amount_wei,
                gross_spread_wei=gross_spread_wei,
                atomic_gas_cost_wei=atomic_gas_cost_wei,
                inventory_gas_cost_wei=inventory_gas_cost_wei,
                gas_advantage_wei=gas_advantage_wei,
                amortized_rebal_cost_wei=amortized_rebal_cost_wei,
                net_carry_and_risk_wei=net_carry_and_risk_wei,
                atomic_max_bribe_wei=atomic_max_bribe_wei,
                inventory_max_bribe_wei=inventory_max_bribe_wei,
                bid_advantage_wei=bid_advantage_wei,
                base_fee_flip_wei=base_fee_flip_wei,
                recommended_bribe_wei=atomic_bribe_wei,
                expected_net_profit_wei=atomic_net_profit_wei,
                rejection_reasons=(),
            )
        reasons.append("below_min_net_profit")
        return _reject_decision(
            reasons=tuple(reasons),
            gross_spread_wei=gross_spread_wei,
            atomic_gas_cost_wei=atomic_gas_cost_wei,
            inventory_gas_cost_wei=inventory_gas_cost_wei,
            amortized_rebal_cost_wei=amortized_rebal_cost_wei,
            net_carry_and_risk_wei=net_carry_and_risk_wei,
            atomic_max_bribe_wei=atomic_max_bribe_wei,
            inventory_max_bribe_wei=inventory_max_bribe_wei,
            base_fee_flip_wei=base_fee_flip_wei,
            expected_net_profit_wei=max(inventory_net_profit_wei, atomic_net_profit_wei),
        )

    if inventory_economical:
        return RegimeDecision(
            mode=ExecutionMode.LIGHT_INVENTORY,
            recommended_inventory_reth_wei=opp.reth_burn_amount_wei,
            recommended_atomic_reth_wei=0,
            gross_spread_wei=gross_spread_wei,
            atomic_gas_cost_wei=atomic_gas_cost_wei,
            inventory_gas_cost_wei=inventory_gas_cost_wei,
            gas_advantage_wei=gas_advantage_wei,
            amortized_rebal_cost_wei=amortized_rebal_cost_wei,
            net_carry_and_risk_wei=net_carry_and_risk_wei,
            atomic_max_bribe_wei=atomic_max_bribe_wei,
            inventory_max_bribe_wei=inventory_max_bribe_wei,
            bid_advantage_wei=bid_advantage_wei,
            base_fee_flip_wei=base_fee_flip_wei,
            recommended_bribe_wei=inventory_bribe_wei,
            expected_net_profit_wei=inventory_net_profit_wei,
            rejection_reasons=(),
        )

    if atomic_surplus_wei > 0 and atomic_net_profit_wei >= policy.min_net_profit_wei:
        return RegimeDecision(
            mode=ExecutionMode.PURE_ATOMIC,
            recommended_inventory_reth_wei=0,
            recommended_atomic_reth_wei=opp.reth_burn_amount_wei,
            gross_spread_wei=gross_spread_wei,
            atomic_gas_cost_wei=atomic_gas_cost_wei,
            inventory_gas_cost_wei=inventory_gas_cost_wei,
            gas_advantage_wei=gas_advantage_wei,
            amortized_rebal_cost_wei=amortized_rebal_cost_wei,
            net_carry_and_risk_wei=net_carry_and_risk_wei,
            atomic_max_bribe_wei=atomic_max_bribe_wei,
            inventory_max_bribe_wei=inventory_max_bribe_wei,
            bid_advantage_wei=bid_advantage_wei,
            base_fee_flip_wei=base_fee_flip_wei,
            recommended_bribe_wei=atomic_bribe_wei,
            expected_net_profit_wei=atomic_net_profit_wei,
            rejection_reasons=(),
        )

    reasons.append("below_min_net_profit")
    return _reject_decision(
        reasons=tuple(reasons),
        gross_spread_wei=gross_spread_wei,
        atomic_gas_cost_wei=atomic_gas_cost_wei,
        inventory_gas_cost_wei=inventory_gas_cost_wei,
        amortized_rebal_cost_wei=amortized_rebal_cost_wei,
        net_carry_and_risk_wei=net_carry_and_risk_wei,
        atomic_max_bribe_wei=atomic_max_bribe_wei,
        inventory_max_bribe_wei=inventory_max_bribe_wei,
        base_fee_flip_wei=base_fee_flip_wei,
        expected_net_profit_wei=max(inventory_net_profit_wei, atomic_net_profit_wei),
    )


def plan_batch_replenishment(
    state: InventoryState,
    policy: InventoryRiskPolicy,
    *,
    current_base_fee_wei: int,
    current_dex_rate_wad: int,
    protocol_rate_wad: int,
    now_s: int,
    replenish_swap_gas: int = DEFAULT_REPLENISH_SWAP_GAS,
) -> ReplenishmentPlan:
    """Plan an async ETH -> rETH batch replenishment while preserving ETH dust sentinel."""
    if not isinstance(state, InventoryState):
        raise TypeError("state must be an InventoryState")
    if not isinstance(policy, InventoryRiskPolicy):
        raise TypeError("policy must be an InventoryRiskPolicy")
    base_fee = _check_strict_int(current_base_fee_wei, "current_base_fee_wei", non_negative=True)
    dex_rate = _check_strict_int(current_dex_rate_wad, "current_dex_rate_wad")
    proto_rate = _check_strict_int(protocol_rate_wad, "protocol_rate_wad")
    now = _check_strict_int(now_s, "now_s", non_negative=True)
    swap_gas = _check_strict_int(replenish_swap_gas, "replenish_swap_gas", non_negative=True)

    estimated_gas_cost_wei = base_fee * swap_gas
    if proto_rate <= 0 or dex_rate <= 0:
        return ReplenishmentPlan(
            should_replenish=False,
            eth_to_swap_wei=0,
            expected_reth_out_wei=0,
            estimated_gas_cost_wei=estimated_gas_cost_wei,
            reason="non_positive_exchange_rate",
            triggers=(),
        )
    if now < state.last_rebal_timestamp_s:
        return ReplenishmentPlan(
            should_replenish=False,
            eth_to_swap_wei=0,
            expected_reth_out_wei=0,
            estimated_gas_cost_wei=estimated_gas_cost_wei,
            reason="stale_clock_before_last_rebalance",
            triggers=(),
        )

    spread_wad = proto_rate - dex_rate
    if spread_wad <= 0:
        return ReplenishmentPlan(
            should_replenish=False,
            eth_to_swap_wei=0,
            expected_reth_out_wei=0,
            estimated_gas_cost_wei=estimated_gas_cost_wei,
            reason="non_positive_spread",
            triggers=(),
        )

    target_reth_wei = (policy.max_inventory_eth_wei * WAD) // proto_rate
    usable_reth_wei = max(0, state.reth_balance_wei - policy.min_dust_sentinel_wei)
    reth_deficit_wei = max(0, target_reth_wei - usable_reth_wei)

    triggers: list[str] = []
    if state.unrebalanced_fill_count >= policy.max_unrebalanced_fills:
        triggers.append("max_unrebalanced_fills")
    if usable_reth_wei < target_reth_wei // 2:
        triggers.append("low_reth_inventory")
    if base_fee <= policy.target_rebal_base_fee_wei and reth_deficit_wei > 0:
        triggers.append("low_base_fee_window")

    if not triggers:
        return ReplenishmentPlan(
            should_replenish=False,
            eth_to_swap_wei=0,
            expected_reth_out_wei=0,
            estimated_gas_cost_wei=estimated_gas_cost_wei,
            reason="no_replenishment_trigger",
            triggers=(),
        )

    if reth_deficit_wei == 0:
        return ReplenishmentPlan(
            should_replenish=False,
            eth_to_swap_wei=0,
            expected_reth_out_wei=0,
            estimated_gas_cost_wei=estimated_gas_cost_wei,
            reason="inventory_at_target",
            triggers=tuple(triggers),
        )

    spendable_eth_wei = max(
        0, state.eth_balance_wei - policy.min_dust_sentinel_wei - estimated_gas_cost_wei
    )
    current_reth_eth_value_wei = (state.reth_balance_wei * proto_rate) // WAD
    remaining_cap_eth_wei = max(0, policy.max_inventory_eth_wei - current_reth_eth_value_wei)
    needed_eth_wei = _ceil_div(reth_deficit_wei * dex_rate, WAD)
    eth_to_swap_wei = min(spendable_eth_wei, remaining_cap_eth_wei, needed_eth_wei)
    expected_reth_out_wei = (eth_to_swap_wei * WAD) // dex_rate

    if eth_to_swap_wei <= 0 or expected_reth_out_wei <= 0:
        return ReplenishmentPlan(
            should_replenish=False,
            eth_to_swap_wei=0,
            expected_reth_out_wei=0,
            estimated_gas_cost_wei=estimated_gas_cost_wei,
            reason="insufficient_spendable_eth_or_at_cap",
            triggers=tuple(triggers),
        )

    return ReplenishmentPlan(
        should_replenish=True,
        eth_to_swap_wei=eth_to_swap_wei,
        expected_reth_out_wei=expected_reth_out_wei,
        estimated_gas_cost_wei=estimated_gas_cost_wei,
        reason="replenish_approved",
        triggers=tuple(triggers),
    )


def sweep_base_fee_regimes(
    base_fees_wei: Sequence[int],
    *,
    base_opp: RethBurnOpportunity,
    state: InventoryState,
    policy: InventoryRiskPolicy,
) -> tuple[dict[str, object], ...]:
    """Sweep base fees deterministically and return JSON-safe decision records."""
    if not isinstance(base_opp, RethBurnOpportunity):
        raise TypeError("base_opp must be a RethBurnOpportunity")
    rows: list[dict[str, object]] = []
    for raw_fee in base_fees_wei:
        fee_wei = _check_strict_int(raw_fee, "base_fee_wei", non_negative=True)
        opp = replace(base_opp, base_fee_wei=fee_wei)
        decision = evaluate_inventory_vs_atomic_regime(opp, state, policy)
        rows.append(
            {
                "base_fee_wei": fee_wei,
                "mode": decision.mode.value,
                "recommended_inventory_reth_wei": decision.recommended_inventory_reth_wei,
                "recommended_atomic_reth_wei": decision.recommended_atomic_reth_wei,
                "gross_spread_wei": decision.gross_spread_wei,
                "atomic_gas_cost_wei": decision.atomic_gas_cost_wei,
                "inventory_gas_cost_wei": decision.inventory_gas_cost_wei,
                "gas_advantage_wei": decision.gas_advantage_wei,
                "amortized_rebal_cost_wei": decision.amortized_rebal_cost_wei,
                "net_carry_and_risk_wei": decision.net_carry_and_risk_wei,
                "atomic_max_bribe_wei": decision.atomic_max_bribe_wei,
                "inventory_max_bribe_wei": decision.inventory_max_bribe_wei,
                "bid_advantage_wei": decision.bid_advantage_wei,
                "base_fee_flip_wei": decision.base_fee_flip_wei,
                "recommended_bribe_wei": decision.recommended_bribe_wei,
                "expected_net_profit_wei": decision.expected_net_profit_wei,
                "rejection_reasons": list(decision.rejection_reasons),
            }
        )
    return tuple(rows)
