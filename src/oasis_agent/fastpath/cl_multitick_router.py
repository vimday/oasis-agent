"""Pure-integer multi-tick CL bitmap stepper and gas-aware cross-venue split-order router.

Extends :mod:`oasis_agent.fastpath.cl_depth_quote` from single-active-tick depth quoting to:

1. Deterministic multi-tick concentrated-liquidity exact-output stepping across initialized
   adjacent ticks in both pool orientations:
   - ``eth_reth`` (``token0 = ETH``, ``token1 = rETH``: Ekubo Q128 / UniV4 Q96): buying rETH
     moves ``sqrtP`` downward across ticks; crossing downward subtracts ``liquidity_net``
     (``L_next = L - liquidity_net``).
   - ``reth_weth`` (``token0 = rETH``, ``token1 = WETH``: UniV3 Q96): buying rETH moves
     ``sqrtP`` upward across ticks; crossing upward adds ``liquidity_net``
     (``L_next = L + liquidity_net``).
   Matches :func:`oasis_agent.fastpath.cl_depth_quote.quote_cl_exact_out_eth_for_reth`
   bit-for-bit (0 wei diff) whenever ``reth_out_wei <= max_in_tick_reth_wei`` (0 ticks crossed).

2. Gas-aware cross-venue split-order optimization for exact-output rETH burns across both
   single-tick-bounded pools (zero extra RPC bitmap calls) and multi-tick pools (when
   ``tick_deltas_by_venue`` is provided). Prices each candidate with a calibrated gas schedule
   or the legacy linear extra-leg charge. Chooses a multi-venue split
   ONLY when ``split_all_in_cost_wei < best_single_all_in_cost_wei`` or when no single venue
   can fill ``total_reth_out_wei`` inside active/reachable ticks while a split can fill 100%.

All prices, capacities, fees, impacts, gas costs, and spreads use strict Python ``int`` values
(never ``bool`` or ``float``). ETH inputs/costs are ceiled; rETH capacities are floored.
Zero network, RPC, key, signing, or broadcast authority: every output carries
``execution_eligible = False`` and ``release_permitted = False``.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations
from math import comb
from typing import Any, Final

from oasis_agent.fastpath.cl_depth_quote import (
    BPS_SCALE,
    DEFAULT_VENUE_ORIENTATIONS,
    DEFAULT_VENUE_TICK_SPACINGS,
    EKUBO_MAX_TICK,
    EKUBO_MIN_TICK,
    FEE_PIPS_DENOMINATOR,
    Q64,
    Q96,
    Q128,
    Q192,
    Q256,
    UNISWAP_MAX_TICK,
    UNISWAP_MIN_TICK,
    UNIV4_PROTOCOL_FEE_UINT24_MAX,
    WAD,
    calculate_univ4_swap_fee,
    ekubo_tick_to_fixed_sqrt_ratio_x128,
    parse_optional_univ4_protocol_fee,
    resolve_univ4_pool_swap_fee_pips,
    uniswap_tick_to_sqrt_price_x96,
)
from oasis_agent.fastpath.ekubo_math import UINT128_MAX

UINT160_MAX: Final[int] = (1 << 160) - 1
UINT192_MAX: Final[int] = (1 << 192) - 1
UINT256_MAX: Final[int] = (1 << 256) - 1

DEFAULT_MAX_TICK_STEPS: Final[int] = 64
DEFAULT_INCREMENTAL_LEG_GAS: Final[int] = 55_000
DEFAULT_MAX_LEGS: Final[int] = 3
DEFAULT_GRID_CHUNKS: Final[int] = 20
DEFAULT_SPLIT_LADDER_PROBE_SIZES_RETH_WEI: Final[tuple[int, ...]] = (
    10**17,  # 0.1 rETH
    10**18,  # 1.0 rETH
    2 * 10**18,  # 2.0 rETH
    5 * 10**18,  # 5.0 rETH
    20 * 10**18,  # 20.0 rETH
)

_MAX_EXHAUSTIVE_SUBSETS: Final[int] = 64
_TERNARY_BRUTE_THRESHOLD: Final[int] = 12


def _check_strict_int(
    value: object,
    name: str,
    *,
    low: int | None = None,
    high: int | None = None,
) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a strict int, got {type(value).__name__}")
    if low is not None and value < low:
        raise ValueError(f"{name} must be >= {low}, got {value}")
    if high is not None and value > high:
        raise ValueError(f"{name} must be <= {high}, got {value}")
    return value


def _ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return -((-numerator) // denominator)


def _compute_spread_bps(exchange_rate_wad: int, dex_cost_wad: int | None) -> int | None:
    if dex_cost_wad is None or dex_cost_wad <= 0:
        return None
    diff = exchange_rate_wad - dex_cost_wad
    if diff >= 0:
        return (diff * BPS_SCALE) // exchange_rate_wad
    return -_ceil_div((-diff) * BPS_SCALE, exchange_rate_wad)


@dataclass(frozen=True, slots=True)
class SplitRouteGas:
    """Total gas units for each supported route shape, shared with the Rust ladder."""

    single: int
    ekubo_single: int
    dual: int
    tri: int

    def __post_init__(self) -> None:
        for name in ("single", "ekubo_single", "dual", "tri"):
            _check_strict_int(getattr(self, name), name, low=0, high=UINT256_MAX)

    def units(self, count: int, protocol: str) -> int:
        if count == 1:
            return self.ekubo_single if protocol == "ekubo" else self.single
        if count == 2:
            return self.dual
        if count == 3:
            return self.tri
        raise ValueError("route_gas requires one to three active legs")

    def leg_units(self, count: int, protocol: str) -> tuple[int, ...]:
        """Nonnegative accounting allocation, even for a discounted third leg."""
        total = self.units(count, protocol)
        if count == 1:
            return (total,)
        if count == 2:
            return (0, total)
        second = min(self.dual, total)
        return (0, second, total - second)


@dataclass(frozen=True, slots=True)
class TickLiquidityDelta:
    """Immutable initialized tick liquidity delta (``liquidity_net`` at aligned ``tick``)."""

    tick: int
    liquidity_net: int

    def __post_init__(self) -> None:
        _check_strict_int(self.tick, "tick", low=EKUBO_MIN_TICK, high=EKUBO_MAX_TICK)
        _check_strict_int(self.liquidity_net, "liquidity_net", low=-UINT128_MAX, high=UINT128_MAX)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tick": self.tick,
            "liquidity_net": str(self.liquidity_net),
        }


@dataclass(frozen=True, slots=True)
class ClMultiTickQuote:
    """Immutable pure-integer multi-tick exact-output quote for buying rETH with ETH."""

    venue: str
    orientation: str
    protocol: str
    reth_out_wei: int
    filled_reth_wei: int
    eth_in_no_fee_wei: int
    eth_in_wei: int
    effective_cost_wad: int | None
    marginal_effective_cost_wad: int
    price_impact_bps: int | None
    spread_bps: int | None
    ticks_crossed: int
    remaining_unfilled_reth_wei: int
    fully_filled: bool
    final_tick: int
    final_sqrt_price: int
    execution_eligible: bool = False
    release_permitted: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.venue, str) or not self.venue:
            raise ValueError("venue must be a non-empty string")
        if self.orientation not in ("eth_reth", "reth_weth"):
            raise ValueError("orientation must be 'eth_reth' or 'reth_weth'")
        if self.protocol not in ("ekubo", "univ4", "univ3"):
            raise ValueError("protocol must be 'ekubo', 'univ4', or 'univ3'")
        _check_strict_int(self.reth_out_wei, "reth_out_wei", low=1)
        _check_strict_int(self.filled_reth_wei, "filled_reth_wei", low=0, high=self.reth_out_wei)
        _check_strict_int(
            self.remaining_unfilled_reth_wei,
            "remaining_unfilled_reth_wei",
            low=0,
            high=self.reth_out_wei,
        )
        if self.filled_reth_wei + self.remaining_unfilled_reth_wei != self.reth_out_wei:
            raise ValueError(
                "filled_reth_wei + remaining_unfilled_reth_wei must equal reth_out_wei"
            )
        _check_strict_int(self.eth_in_no_fee_wei, "eth_in_no_fee_wei", low=0)
        _check_strict_int(self.eth_in_wei, "eth_in_wei", low=0)
        _check_strict_int(self.marginal_effective_cost_wad, "marginal_effective_cost_wad", low=1)
        _check_strict_int(self.ticks_crossed, "ticks_crossed", low=0)
        if not isinstance(self.fully_filled, bool):
            raise TypeError("fully_filled must be a bool")
        _check_strict_int(self.final_tick, "final_tick", low=EKUBO_MIN_TICK, high=EKUBO_MAX_TICK)
        _check_strict_int(self.final_sqrt_price, "final_sqrt_price", low=1)
        if self.fully_filled:
            if self.remaining_unfilled_reth_wei != 0:
                raise ValueError("fully_filled quote must have remaining_unfilled_reth_wei == 0")
            _check_strict_int(self.eth_in_no_fee_wei, "eth_in_no_fee_wei", low=1)
            _check_strict_int(self.eth_in_wei, "eth_in_wei", low=1)
            _check_strict_int(self.effective_cost_wad, "effective_cost_wad", low=1)
            _check_strict_int(self.price_impact_bps, "price_impact_bps", low=0)
            if self.spread_bps is not None:
                _check_strict_int(self.spread_bps, "spread_bps")
        else:
            if self.remaining_unfilled_reth_wei <= 0:
                raise ValueError("unfilled quote must have remaining_unfilled_reth_wei > 0")
            if (
                self.effective_cost_wad is not None
                or self.price_impact_bps is not None
                or self.spread_bps is not None
            ):
                raise ValueError("unfilled quote must fail closed with None cost/impact/spread")
        if self.execution_eligible is not False or self.release_permitted is not False:
            raise ValueError("ClMultiTickQuote is shadow-only")

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe float-free dictionary with wei/wad values as decimal strings."""
        return {
            "venue": self.venue,
            "orientation": self.orientation,
            "protocol": self.protocol,
            "reth_out_wei": str(self.reth_out_wei),
            "filled_reth_wei": str(self.filled_reth_wei),
            "eth_in_no_fee_wei": str(self.eth_in_no_fee_wei),
            "eth_in_wei": str(self.eth_in_wei),
            "effective_cost_wad": (
                None if self.effective_cost_wad is None else str(self.effective_cost_wad)
            ),
            "marginal_effective_cost_wad": str(self.marginal_effective_cost_wad),
            "price_impact_bps": self.price_impact_bps,
            "spread_bps": self.spread_bps,
            "ticks_crossed": self.ticks_crossed,
            "remaining_unfilled_reth_wei": str(self.remaining_unfilled_reth_wei),
            "fully_filled": self.fully_filled,
            "final_tick": self.final_tick,
            "final_sqrt_price": str(self.final_sqrt_price),
            "execution_eligible": False,
            "release_permitted": False,
        }


@dataclass(frozen=True, slots=True)
class VenueSplitLeg:
    """One venue leg inside a :class:`MultiVenueSplitPlan`."""

    venue: str
    protocol: str
    reth_out_wei: int
    eth_in_wei: int
    effective_cost_wad: int
    marginal_gas_wei: int
    ticks_crossed: int

    def __post_init__(self) -> None:
        if not isinstance(self.venue, str) or not self.venue:
            raise ValueError("venue must be a non-empty string")
        if self.protocol not in ("ekubo", "univ4", "univ3"):
            raise ValueError("protocol must be 'ekubo', 'univ4', or 'univ3'")
        _check_strict_int(self.reth_out_wei, "reth_out_wei", low=1)
        _check_strict_int(self.eth_in_wei, "eth_in_wei", low=1)
        _check_strict_int(self.effective_cost_wad, "effective_cost_wad", low=1)
        _check_strict_int(self.marginal_gas_wei, "marginal_gas_wei", low=0)
        _check_strict_int(self.ticks_crossed, "ticks_crossed", low=0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "venue": self.venue,
            "protocol": self.protocol,
            "reth_out_wei": str(self.reth_out_wei),
            "eth_in_wei": str(self.eth_in_wei),
            "effective_cost_wad": str(self.effective_cost_wad),
            "marginal_gas_wei": str(self.marginal_gas_wei),
            "ticks_crossed": self.ticks_crossed,
        }


@dataclass(frozen=True, slots=True)
class MultiVenueSplitPlan:
    """Deterministic gas-aware cross-venue split-order routing plan (shadow-only)."""

    total_reth_out_wei: int
    total_eth_in_wei: int | None
    total_extra_gas_wei: int
    total_all_in_cost_wei: int | None
    effective_cost_wad: int | None
    spread_bps: int | None
    legs: tuple[VenueSplitLeg, ...]
    best_single_venue: str | None
    best_single_all_in_cost_wei: int | None
    savings_vs_best_single_wei: int
    is_split: bool
    feasible: bool
    reasons: tuple[str, ...]
    execution_eligible: bool = False
    release_permitted: bool = False

    def __post_init__(self) -> None:
        _check_strict_int(self.total_reth_out_wei, "total_reth_out_wei", low=1)
        _check_strict_int(self.total_extra_gas_wei, "total_extra_gas_wei", low=0)
        _check_strict_int(self.savings_vs_best_single_wei, "savings_vs_best_single_wei", low=0)
        if not isinstance(self.is_split, bool):
            raise TypeError("is_split must be a bool")
        if not isinstance(self.feasible, bool):
            raise TypeError("feasible must be a bool")
        if not isinstance(self.legs, tuple):
            raise TypeError("legs must be a tuple of VenueSplitLeg")
        for leg in self.legs:
            if not isinstance(leg, VenueSplitLeg):
                raise TypeError("every leg must be a VenueSplitLeg")
        if not isinstance(self.reasons, tuple):
            raise TypeError("reasons must be a tuple of strings")
        for reason in self.reasons:
            if not isinstance(reason, str):
                raise TypeError("every reason must be a string")
        if self.best_single_venue is not None and (
            not isinstance(self.best_single_venue, str) or not self.best_single_venue
        ):
            raise ValueError("best_single_venue must be a non-empty string or None")
        if self.best_single_all_in_cost_wei is not None:
            _check_strict_int(
                self.best_single_all_in_cost_wei, "best_single_all_in_cost_wei", low=1
            )
        if self.feasible:
            if not self.legs:
                raise ValueError("feasible plan must have at least one leg")
            if sum(leg.reth_out_wei for leg in self.legs) != self.total_reth_out_wei:
                raise ValueError("sum of leg.reth_out_wei must equal total_reth_out_wei")
            eth_in = _check_strict_int(self.total_eth_in_wei, "total_eth_in_wei", low=1)
            all_in = _check_strict_int(self.total_all_in_cost_wei, "total_all_in_cost_wei", low=1)
            if eth_in != sum(leg.eth_in_wei for leg in self.legs):
                raise ValueError("total_eth_in_wei must equal sum of leg.eth_in_wei")
            if self.total_extra_gas_wei != sum(leg.marginal_gas_wei for leg in self.legs):
                raise ValueError("total_extra_gas_wei must equal sum of leg.marginal_gas_wei")
            if all_in != eth_in + self.total_extra_gas_wei:
                raise ValueError("total_all_in_cost_wei must equal total_eth_in_wei + extra_gas")
            _check_strict_int(self.effective_cost_wad, "effective_cost_wad", low=1)
            if self.spread_bps is not None:
                # A native overflow must not become a valid plan on Python fallback.
                _check_strict_int(
                    self.spread_bps, "spread_bps", low=-(1 << 127), high=(1 << 127) - 1
                )
            if self.is_split != (len(self.legs) > 1):
                raise ValueError("is_split must equal (len(legs) > 1)")
            if self.best_single_all_in_cost_wei is not None:
                expected_savings = self.best_single_all_in_cost_wei - all_in
                if expected_savings < 0:
                    raise ValueError("feasible plan cannot cost more than best_single_all_in_cost")
                if self.savings_vs_best_single_wei != expected_savings:
                    raise ValueError(
                        "savings_vs_best_single_wei must equal best_single - total_all_in_cost"
                    )
                if self.is_split and self.savings_vs_best_single_wei <= 0:
                    raise ValueError(
                        "split plan over a feasible single venue requires strictly positive savings"
                    )
            elif self.savings_vs_best_single_wei != 0:
                raise ValueError(
                    "savings_vs_best_single_wei must be 0 when no single venue is feasible"
                )
        else:
            if (
                self.legs
                or self.is_split
                or self.total_eth_in_wei is not None
                or self.total_all_in_cost_wei is not None
                or self.effective_cost_wad is not None
                or self.spread_bps is not None
                or self.total_extra_gas_wei != 0
                or self.savings_vs_best_single_wei != 0
            ):
                raise ValueError("infeasible plan must fail closed with empty legs and None costs")
        if self.execution_eligible is not False or self.release_permitted is not False:
            raise ValueError("MultiVenueSplitPlan is shadow-only")

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe float-free dictionary with wei/wad values as decimal strings."""
        return {
            "total_reth_out_wei": str(self.total_reth_out_wei),
            "total_eth_in_wei": (
                None if self.total_eth_in_wei is None else str(self.total_eth_in_wei)
            ),
            "total_extra_gas_wei": str(self.total_extra_gas_wei),
            "total_all_in_cost_wei": (
                None if self.total_all_in_cost_wei is None else str(self.total_all_in_cost_wei)
            ),
            "effective_cost_wad": (
                None if self.effective_cost_wad is None else str(self.effective_cost_wad)
            ),
            "spread_bps": self.spread_bps,
            "legs": [leg.to_dict() for leg in self.legs],
            "best_single_venue": self.best_single_venue,
            "best_single_all_in_cost_wei": (
                None
                if self.best_single_all_in_cost_wei is None
                else str(self.best_single_all_in_cost_wei)
            ),
            "savings_vs_best_single_wei": str(self.savings_vs_best_single_wei),
            "is_split": self.is_split,
            "feasible": self.feasible,
            "reasons": list(self.reasons),
            "execution_eligible": False,
            "release_permitted": False,
        }


def _validate_tick_deltas(
    tick_deltas: Sequence[TickLiquidityDelta],
    *,
    tick_spacing: int,
    min_tick: int,
    max_tick: int,
) -> tuple[TickLiquidityDelta, ...]:
    if isinstance(tick_deltas, (str, bytes, bytearray)):
        raise TypeError("tick_deltas must be a sequence of TickLiquidityDelta")
    validated: list[TickLiquidityDelta] = []
    prev_tick: int | None = None
    for idx, entry in enumerate(tick_deltas):
        if not isinstance(entry, TickLiquidityDelta):
            raise TypeError(
                f"tick_deltas[{idx}] must be a TickLiquidityDelta, got {type(entry).__name__}"
            )
        if entry.tick < min_tick or entry.tick > max_tick:
            raise ValueError(
                f"tick_deltas[{idx}].tick {entry.tick} outside protocol bounds "
                f"[{min_tick}, {max_tick}]"
            )
        if entry.tick % tick_spacing != 0:
            raise ValueError(
                f"tick_deltas[{idx}].tick {entry.tick} violates tick_spacing {tick_spacing}"
            )
        if prev_tick is not None:
            if entry.tick == prev_tick:
                raise ValueError(f"duplicate tick {entry.tick} in tick_deltas")
            if entry.tick < prev_tick:
                raise ValueError(
                    f"tick_deltas must be strictly ascending by tick ({prev_tick} -> {entry.tick})"
                )
        prev_tick = entry.tick
        validated.append(entry)
    return tuple(validated)


def _tick_at_sqrt_price(
    sqrt_price: int,
    *,
    is_ekubo: bool,
    lo: int,
    hi: int,
) -> int:
    tick_fn = ekubo_tick_to_fixed_sqrt_ratio_x128 if is_ekubo else uniswap_tick_to_sqrt_price_x96
    min_tick = EKUBO_MIN_TICK if is_ekubo else UNISWAP_MIN_TICK
    max_tick = EKUBO_MAX_TICK if is_ekubo else UNISWAP_MAX_TICK
    low = max(min_tick, min(lo, hi))
    high = min(max_tick, max(lo, hi))
    if sqrt_price < tick_fn(low):
        low = min_tick
    if sqrt_price >= tick_fn(high):
        if high < max_tick and sqrt_price >= tick_fn(high + 1):
            high = max_tick
        else:
            return high
    while low < high:
        mid = (low + high + 1) // 2
        if tick_fn(mid) <= sqrt_price:
            low = mid
        else:
            high = mid - 1
    return low


@dataclass(frozen=True, slots=True)
class _WalkResult:
    filled_reth_wei: int
    remaining_reth_wei: int
    eth_in_no_fee_wei: int
    eth_in_wei: int
    ticks_crossed: int
    final_sqrt_price: int
    final_tick_lo: int
    final_tick_hi: int
    ended_on_tick: int | None


def _walk_cl_ticks_exact_out(
    *,
    orientation: str,
    reth_out_wei: int,
    tick: int,
    tick_spacing: int,
    liquidity: int,
    sqrt_price: int,
    fee_num: int,
    fee_denom: int,
    is_ekubo: bool,
    directional_deltas: tuple[TickLiquidityDelta, ...],
    max_tick_steps: int,
) -> _WalkResult:
    if is_ekubo:
        q_scale = Q128
        q_sq = Q256
        min_tick, max_tick = EKUBO_MIN_TICK, EKUBO_MAX_TICK
        tick_fn = ekubo_tick_to_fixed_sqrt_ratio_x128
    else:
        q_scale = Q96
        q_sq = Q192
        min_tick, max_tick = UNISWAP_MIN_TICK, UNISWAP_MAX_TICK
        tick_fn = uniswap_tick_to_sqrt_price_x96

    is_down = orientation == "eth_reth"
    active_bound = (
        max(min_tick, (tick // tick_spacing) * tick_spacing)
        if is_down
        else min(max_tick, ((tick // tick_spacing) + 1) * tick_spacing)
    )

    remaining = reth_out_wei
    cur_liq = liquidity
    sqrt_curr = sqrt_price
    cur_tick_hint = tick
    total_no_fee = 0
    total_eth_in = 0
    ticks_crossed = 0
    delta_idx = 0
    num_deltas = len(directional_deltas)
    final_lo = active_bound if is_down else tick
    final_hi = tick if is_down else active_bound
    ended_on_tick: int | None = None

    while remaining > 0:
        next_delta: TickLiquidityDelta | None
        if delta_idx < num_deltas:
            delta_entry = directional_deltas[delta_idx]
            next_delta = delta_entry
            target_tick = delta_entry.tick
            has_boundary_delta = True
        elif ticks_crossed == 0:
            # No directional initialized tick data: fail-closed at the single active tick bound.
            next_delta = None
            target_tick = active_bound
            has_boundary_delta = False
        else:
            # Allow one adjacent tick spacing beyond the last crossed initialized tick, then
            # fail closed so we never extrapolate unverified liquidity to MIN_TICK/MAX_TICK.
            last_crossed = directional_deltas[delta_idx - 1].tick
            next_delta = None
            target_tick = (
                max(min_tick, last_crossed - tick_spacing)
                if is_down
                else min(max_tick, last_crossed + tick_spacing)
            )
            has_boundary_delta = False
            if target_tick == last_crossed or cur_liq == 0:
                break

        sqrt_target = tick_fn(target_tick)

        if is_down:
            if cur_liq == 0 or sqrt_curr <= sqrt_target:
                step_cap = 0
            else:
                step_cap = (cur_liq * (sqrt_curr - sqrt_target)) // q_scale
        else:
            if cur_liq == 0 or sqrt_target <= sqrt_curr:
                step_cap = 0
            else:
                step_cap = (cur_liq * q_scale * (sqrt_target - sqrt_curr)) // (
                    sqrt_curr * sqrt_target
                )

        if cur_liq > 0 and remaining <= step_cap:
            # Order completes inside the current constant-liquidity segment.
            if is_down:
                delta_sqrt = _ceil_div(remaining * q_scale, cur_liq)
                sqrt_next = sqrt_curr - delta_sqrt
                if sqrt_next <= 0:
                    break
                step_no_fee = _ceil_div(remaining * q_sq, sqrt_curr * sqrt_next)
                final_lo = target_tick
                final_hi = cur_tick_hint
            else:
                denom = cur_liq * q_scale - remaining * sqrt_curr
                if denom <= 0:
                    break
                sqrt_next = _ceil_div(cur_liq * q_scale * sqrt_curr, denom)
                if sqrt_next <= sqrt_curr:
                    sqrt_next = sqrt_curr + 1
                step_no_fee = _ceil_div(cur_liq * (sqrt_next - sqrt_curr), q_scale)
                final_lo = cur_tick_hint
                final_hi = target_tick

            step_eth_in = _ceil_div(step_no_fee * fee_denom, fee_denom - fee_num)
            total_no_fee += step_no_fee
            total_eth_in += step_eth_in
            sqrt_curr = sqrt_next
            remaining = 0
            ended_on_tick = None
            break

        # Exhaust the current segment up to target_tick.
        can_cross = has_boundary_delta and next_delta is not None and ticks_crossed < max_tick_steps
        if step_cap == 0 and not can_cross:
            break
        if cur_liq > 0:
            if is_down and sqrt_curr > sqrt_target:
                step_no_fee = _ceil_div(
                    cur_liq * q_scale * (sqrt_curr - sqrt_target),
                    sqrt_curr * sqrt_target,
                )
                step_eth_in = _ceil_div(step_no_fee * fee_denom, fee_denom - fee_num)
                total_no_fee += step_no_fee
                total_eth_in += step_eth_in
                remaining -= step_cap
                sqrt_curr = sqrt_target
                ended_on_tick = target_tick
            elif not is_down and sqrt_target > sqrt_curr:
                step_no_fee = _ceil_div(cur_liq * (sqrt_target - sqrt_curr), q_scale)
                step_eth_in = _ceil_div(step_no_fee * fee_denom, fee_denom - fee_num)
                total_no_fee += step_no_fee
                total_eth_in += step_eth_in
                remaining -= step_cap
                sqrt_curr = sqrt_target
                ended_on_tick = target_tick
            else:
                ended_on_tick = target_tick if sqrt_curr == sqrt_target else ended_on_tick
        else:
            # Zero-liquidity gap: advance price across empty range at 0 cost if crossing ahead.
            if can_cross and (
                (is_down and sqrt_curr > sqrt_target) or (not is_down and sqrt_target > sqrt_curr)
            ):
                sqrt_curr = sqrt_target
                ended_on_tick = target_tick

        if not can_cross or next_delta is None:
            break

        # Cross initialized tick target_tick and apply liquidity_net (fail-closed on out-of-range).
        next_liq = (
            cur_liq - next_delta.liquidity_net if is_down else cur_liq + next_delta.liquidity_net
        )
        if next_liq < 0 or next_liq > UINT128_MAX:
            raise ValueError(
                f"invalid liquidity {next_liq} after crossing tick {target_tick} "
                f"(orientation={orientation!r}, liquidity_net={next_delta.liquidity_net})"
            )
        cur_liq = next_liq
        ticks_crossed += 1
        delta_idx += 1
        cur_tick_hint = max(min_tick, target_tick - 1) if is_down else target_tick
        ended_on_tick = cur_tick_hint

    filled = reth_out_wei - remaining
    if filled == 0:
        total_no_fee = 0
        total_eth_in = 0
        sqrt_curr = sqrt_price
        ended_on_tick = tick
    return _WalkResult(
        filled_reth_wei=filled,
        remaining_reth_wei=remaining,
        eth_in_no_fee_wei=total_no_fee,
        eth_in_wei=total_eth_in,
        ticks_crossed=ticks_crossed,
        final_sqrt_price=sqrt_curr,
        final_tick_lo=final_lo,
        final_tick_hi=final_hi,
        ended_on_tick=ended_on_tick,
    )


def quote_cl_multitick_exact_out(
    *,
    venue: str,
    orientation: str,
    reth_out_wei: int,
    tick: int,
    tick_spacing: int,
    liquidity: int,
    sqrt_price: int,
    fee_num: int,
    fee_denom: int,
    tick_deltas: Sequence[TickLiquidityDelta] = (),
    max_tick_steps: int = DEFAULT_MAX_TICK_STEPS,
    is_ekubo: bool = False,
    exchange_rate_wad: int | None = None,
    protocol: str | None = None,
    protocol_fee: int = 0,
) -> ClMultiTickQuote:
    """Compute an exact pure-integer multi-tick ETH-in quote for ``reth_out_wei`` rETH out.

    ``tick_deltas`` must be strictly ascending by ``tick``, with every tick aligned to
    ``tick_spacing`` and inside protocol tick bounds. Raises ``ValueError`` fail-closed on
    unsorted/duplicate ticks, tick-spacing violations, or negative/overflowing liquidity after
    applying ``liquidity_net``.

    When ``reth_out_wei <= max_in_tick_reth_wei`` (0 ticks crossed), matches
    :func:`oasis_agent.fastpath.cl_depth_quote.quote_cl_exact_out_eth_for_reth` bit-for-bit.
    """
    if not isinstance(venue, str) or not venue:
        raise ValueError("venue must be a non-empty string")
    if orientation not in ("eth_reth", "reth_weth"):
        raise ValueError("orientation must be 'eth_reth' or 'reth_weth'")
    if not isinstance(is_ekubo, bool):
        raise TypeError("is_ekubo must be a bool")

    out_wei = _check_strict_int(reth_out_wei, "reth_out_wei", low=1)
    spacing = _check_strict_int(tick_spacing, "tick_spacing", low=1)
    liq = _check_strict_int(liquidity, "liquidity", low=0, high=UINT128_MAX)
    f_denom = _check_strict_int(fee_denom, "fee_denom", low=1)
    f_num = _check_strict_int(fee_num, "fee_num", low=0, high=f_denom - 1)
    checked_proto = _check_strict_int(
        protocol_fee, "protocol_fee", low=0, high=UNIV4_PROTOCOL_FEE_UINT24_MAX
    )
    checked_max_steps = _check_strict_int(max_tick_steps, "max_tick_steps", low=0)
    if exchange_rate_wad is not None:
        _check_strict_int(exchange_rate_wad, "exchange_rate_wad", low=1)

    if is_ekubo:
        q_sq = Q256
        min_tick, max_tick = EKUBO_MIN_TICK, EKUBO_MAX_TICK
        checked_tick = _check_strict_int(tick, "tick", low=min_tick, high=max_tick)
        sqrt_p = _check_strict_int(sqrt_price, "sqrt_price", low=1, high=UINT192_MAX)
        resolved_protocol = "ekubo" if protocol is None else protocol
    else:
        q_sq = Q192
        min_tick, max_tick = UNISWAP_MIN_TICK, UNISWAP_MAX_TICK
        checked_tick = _check_strict_int(tick, "tick", low=min_tick, high=max_tick)
        sqrt_p = _check_strict_int(sqrt_price, "sqrt_price", low=1, high=UINT160_MAX)
        if protocol is not None:
            resolved_protocol = protocol
        elif venue.startswith("univ3"):
            resolved_protocol = "univ3"
        else:
            resolved_protocol = "univ4"

    if checked_proto != 0:
        if resolved_protocol != "univ4":
            raise ValueError(
                f"protocol_fee is only supported for univ4 pools, got {resolved_protocol!r}"
            )
        if f_denom != FEE_PIPS_DENOMINATOR:
            raise ValueError(
                f"univ4 protocol_fee requires fee_denom == {FEE_PIPS_DENOMINATOR}, got {f_denom}"
            )
        f_num = calculate_univ4_swap_fee(
            f_num,
            checked_proto,
            zero_for_one=(orientation == "eth_reth"),
        )
        f_num = _check_strict_int(f_num, "effective_swap_fee_pips", low=0, high=f_denom - 1)

    validated_deltas = _validate_tick_deltas(
        tick_deltas,
        tick_spacing=spacing,
        min_tick=min_tick,
        max_tick=max_tick,
    )

    if orientation == "eth_reth":
        marginal_cost = _ceil_div(q_sq * WAD * f_denom, sqrt_p * sqrt_p * (f_denom - f_num))
        active_bound = max(min_tick, (checked_tick // spacing) * spacing)
        directional = tuple(d for d in reversed(validated_deltas) if d.tick <= active_bound)
    else:
        marginal_cost = _ceil_div(sqrt_p * sqrt_p * WAD * f_denom, q_sq * (f_denom - f_num))
        active_bound = min(max_tick, ((checked_tick // spacing) + 1) * spacing)
        directional = tuple(d for d in validated_deltas if d.tick >= active_bound)

    walk = _walk_cl_ticks_exact_out(
        orientation=orientation,
        reth_out_wei=out_wei,
        tick=checked_tick,
        tick_spacing=spacing,
        liquidity=liq,
        sqrt_price=sqrt_p,
        fee_num=f_num,
        fee_denom=f_denom,
        is_ekubo=is_ekubo,
        directional_deltas=directional,
        max_tick_steps=checked_max_steps,
    )

    fully_filled = walk.remaining_reth_wei == 0
    if walk.ended_on_tick is not None:
        final_tick = walk.ended_on_tick
    elif walk.filled_reth_wei == 0:
        final_tick = checked_tick
    else:
        final_tick = _tick_at_sqrt_price(
            walk.final_sqrt_price,
            is_ekubo=is_ekubo,
            lo=walk.final_tick_lo,
            hi=walk.final_tick_hi,
        )

    eff_cost_wad: int | None
    impact_bps: int | None
    spread_bps: int | None
    if fully_filled:
        eff_cost = _ceil_div(walk.eth_in_wei * WAD, out_wei)
        eff_cost_wad = eff_cost
        if eff_cost > marginal_cost:
            impact_bps = _ceil_div((eff_cost - marginal_cost) * BPS_SCALE, marginal_cost)
        else:
            impact_bps = 0
        spread_bps = (
            None if exchange_rate_wad is None else _compute_spread_bps(exchange_rate_wad, eff_cost)
        )
    else:
        eff_cost_wad = None
        impact_bps = None
        spread_bps = None

    return ClMultiTickQuote(
        venue=venue,
        orientation=orientation,
        protocol=resolved_protocol,
        reth_out_wei=out_wei,
        filled_reth_wei=walk.filled_reth_wei,
        eth_in_no_fee_wei=walk.eth_in_no_fee_wei,
        eth_in_wei=walk.eth_in_wei,
        effective_cost_wad=eff_cost_wad,
        marginal_effective_cost_wad=marginal_cost,
        price_impact_bps=impact_bps,
        spread_bps=spread_bps,
        ticks_crossed=walk.ticks_crossed,
        remaining_unfilled_reth_wei=walk.remaining_reth_wei,
        fully_filled=fully_filled,
        final_tick=final_tick,
        final_sqrt_price=walk.final_sqrt_price,
    )


@dataclass(frozen=True, slots=True)
class _ParsedPool:
    venue: str
    orientation: str
    protocol: str
    tick: int
    tick_spacing: int
    liquidity: int
    sqrt_price: int
    fee_num: int
    fee_denom: int
    is_ekubo: bool
    directional_deltas: tuple[TickLiquidityDelta, ...]


def _parse_usable_pool(
    pool: Mapping[str, Any],
    *,
    tick_deltas: Sequence[TickLiquidityDelta],
) -> _ParsedPool | None:
    if not isinstance(pool, Mapping):
        raise TypeError("pool must be a mapping")
    if not pool.get("usable", False):
        return None
    liq = _check_strict_int(pool.get("liquidity"), "pool.liquidity", low=0, high=UINT128_MAX)
    venue = pool.get("venue")
    if not isinstance(venue, str) or not venue:
        raise ValueError("pool.venue must be a non-empty string")

    raw_spacing = pool.get("tick_spacing", DEFAULT_VENUE_TICK_SPACINGS.get(venue))
    if raw_spacing is None:
        raise ValueError(f"unknown tick_spacing for venue {venue!r}")
    tick_spacing = _check_strict_int(raw_spacing, f"{venue}.tick_spacing", low=1)

    raw_orientation = pool.get("orientation", DEFAULT_VENUE_ORIENTATIONS.get(venue))
    if not isinstance(raw_orientation, str) or raw_orientation not in ("eth_reth", "reth_weth"):
        raise ValueError(f"invalid orientation {raw_orientation!r} for venue {venue!r}")

    tick = pool.get("tick")
    if type(tick) is not int:
        raise TypeError(f"{venue}.tick must be a strict int")

    explicit_protocol = pool.get("protocol")
    if explicit_protocol is not None and explicit_protocol not in ("ekubo", "univ4", "univ3"):
        raise ValueError(f"invalid protocol {explicit_protocol!r} for venue {venue!r}")

    is_ekubo = "fixed_sqrt_ratio_x128" in pool or "fee_u64" in pool or venue.startswith("ekubo")
    if is_ekubo:
        if explicit_protocol in ("univ3", "univ4"):
            raise ValueError(f"{venue}.protocol mismatch for Ekubo pool: {explicit_protocol!r}")
        if (
            parse_optional_univ4_protocol_fee(pool.get("protocol_fee"), f"{venue}.protocol_fee")
            != 0
        ):
            raise ValueError(f"{venue}.protocol_fee is only supported for univ4 pools")
        min_tick, max_tick = EKUBO_MIN_TICK, EKUBO_MAX_TICK
        checked_tick = _check_strict_int(tick, f"{venue}.tick", low=min_tick, high=max_tick)
        sqrt_price = _check_strict_int(
            pool.get("fixed_sqrt_ratio_x128"),
            f"{venue}.fixed_sqrt_ratio_x128",
            low=1,
            high=UINT192_MAX,
        )
        fee_num = _check_strict_int(pool.get("fee_u64"), f"{venue}.fee_u64", low=0, high=Q64 - 1)
        fee_denom = Q64
        protocol = "ekubo"
    else:
        if explicit_protocol == "ekubo":
            raise ValueError(f"{venue}.protocol mismatch for Uniswap pool: 'ekubo'")
        min_tick, max_tick = UNISWAP_MIN_TICK, UNISWAP_MAX_TICK
        checked_tick = _check_strict_int(tick, f"{venue}.tick", low=min_tick, high=max_tick)
        sqrt_price = _check_strict_int(
            pool.get("sqrt_price_x96"),
            f"{venue}.sqrt_price_x96",
            low=1,
            high=UINT160_MAX,
        )
        raw_fee_pips = _check_strict_int(
            pool.get("fee_pips"),
            f"{venue}.fee_pips",
            low=0,
            high=FEE_PIPS_DENOMINATOR - 1,
        )
        fee_denom = FEE_PIPS_DENOMINATOR
        protocol = (
            explicit_protocol
            if isinstance(explicit_protocol, str)
            else ("univ3" if venue.startswith("univ3") else "univ4")
        )
        fee_num = resolve_univ4_pool_swap_fee_pips(
            venue=venue,
            protocol=protocol,
            orientation=raw_orientation,
            lp_fee_pips=raw_fee_pips,
            protocol_fee=pool.get("protocol_fee"),
        )

    validated_deltas = _validate_tick_deltas(
        tick_deltas,
        tick_spacing=tick_spacing,
        min_tick=min_tick,
        max_tick=max_tick,
    )
    if raw_orientation == "eth_reth":
        active_bound = max(min_tick, (checked_tick // tick_spacing) * tick_spacing)
        directional = tuple(d for d in reversed(validated_deltas) if d.tick <= active_bound)
    else:
        active_bound = min(max_tick, ((checked_tick // tick_spacing) + 1) * tick_spacing)
        directional = tuple(d for d in validated_deltas if d.tick >= active_bound)

    if liq == 0 and not directional:
        return None

    return _ParsedPool(
        venue=venue,
        orientation=raw_orientation,
        protocol=protocol,
        tick=checked_tick,
        tick_spacing=tick_spacing,
        liquidity=liq,
        sqrt_price=sqrt_price,
        fee_num=fee_num,
        fee_denom=fee_denom,
        is_ekubo=is_ekubo,
        directional_deltas=directional,
    )


def quote_pool_multitick_exact_out(
    pool: Mapping[str, Any],
    reth_out_wei: int,
    *,
    tick_deltas: Sequence[TickLiquidityDelta] = (),
    max_tick_steps: int = DEFAULT_MAX_TICK_STEPS,
    exchange_rate_wad: int | None = None,
) -> ClMultiTickQuote | None:
    """Quote a decoded live/shadow pool mapping across initialized adjacent ticks."""
    parsed = _parse_usable_pool(pool, tick_deltas=tick_deltas)
    if parsed is None:
        return None
    return quote_cl_multitick_exact_out(
        venue=parsed.venue,
        orientation=parsed.orientation,
        reth_out_wei=reth_out_wei,
        tick=parsed.tick,
        tick_spacing=parsed.tick_spacing,
        liquidity=parsed.liquidity,
        sqrt_price=parsed.sqrt_price,
        fee_num=parsed.fee_num,
        fee_denom=parsed.fee_denom,
        tick_deltas=tick_deltas,
        max_tick_steps=max_tick_steps,
        is_ekubo=parsed.is_ekubo,
        exchange_rate_wad=exchange_rate_wad,
        protocol=parsed.protocol,
    )


class _VenueCostOracle:
    """Cached pure-integer exact-output ETH cost oracle for one parsed venue."""

    __slots__ = ("_cache", "cap_reth_wei", "full_walk", "max_tick_steps", "pool")

    def __init__(
        self,
        pool: _ParsedPool,
        total_reth_out_wei: int,
        max_tick_steps: int,
    ) -> None:
        self.pool = pool
        self.max_tick_steps = max_tick_steps
        self._cache: dict[int, tuple[int, int]] = {}
        self.full_walk = _walk_cl_ticks_exact_out(
            orientation=pool.orientation,
            reth_out_wei=total_reth_out_wei,
            tick=pool.tick,
            tick_spacing=pool.tick_spacing,
            liquidity=pool.liquidity,
            sqrt_price=pool.sqrt_price,
            fee_num=pool.fee_num,
            fee_denom=pool.fee_denom,
            is_ekubo=pool.is_ekubo,
            directional_deltas=pool.directional_deltas,
            max_tick_steps=max_tick_steps,
        )
        self.cap_reth_wei = self.full_walk.filled_reth_wei
        if self.full_walk.remaining_reth_wei == 0:
            self._cache[total_reth_out_wei] = (
                self.full_walk.eth_in_wei,
                self.full_walk.ticks_crossed,
            )

    def quote_cost_and_ticks(self, reth_out_wei: int) -> tuple[int, int]:
        if reth_out_wei == 0:
            return 0, 0
        cached = self._cache.get(reth_out_wei)
        if cached is not None:
            return cached
        walk = _walk_cl_ticks_exact_out(
            orientation=self.pool.orientation,
            reth_out_wei=reth_out_wei,
            tick=self.pool.tick,
            tick_spacing=self.pool.tick_spacing,
            liquidity=self.pool.liquidity,
            sqrt_price=self.pool.sqrt_price,
            fee_num=self.pool.fee_num,
            fee_denom=self.pool.fee_denom,
            is_ekubo=self.pool.is_ekubo,
            directional_deltas=self.pool.directional_deltas,
            max_tick_steps=self.max_tick_steps,
        )
        if walk.remaining_reth_wei != 0:
            raise ValueError(
                f"venue {self.pool.venue!r} could not fill {reth_out_wei} wei "
                f"(cap={self.cap_reth_wei})"
            )
        pair = (walk.eth_in_wei, walk.ticks_crossed)
        self._cache[reth_out_wei] = pair
        return pair

    def cost_wei(self, reth_out_wei: int) -> int:
        return self.quote_cost_and_ticks(reth_out_wei)[0]


def _optimize_pair_exact_integer(
    oracle_a: _VenueCostOracle,
    oracle_b: _VenueCostOracle,
    pair_total_wei: int,
    *,
    lo: int,
    hi: int,
    grid_chunks: int,
) -> tuple[int, int]:
    """Find ``(best_x_a, best_swap_cost_wei)`` minimizing ``cost_a(x) + cost_b(total - x)``."""
    best_x = lo
    best_cost = oracle_a.cost_wei(lo) + oracle_b.cost_wei(pair_total_wei - lo)
    if lo == hi:
        return best_x, best_cost

    def _eval(x: int) -> int:
        nonlocal best_x, best_cost
        val = oracle_a.cost_wei(x) + oracle_b.cost_wei(pair_total_wei - x)
        if val < best_cost or (val == best_cost and x > best_x):
            best_cost = val
            best_x = x
        return val

    span = hi - lo
    if span <= _TERNARY_BRUTE_THRESHOLD:
        for x in range(lo + 1, hi + 1):
            _eval(x)
        return best_x, best_cost

    # 1. Coarse grid scan across [lo, hi] (including both endpoints).
    steps = min(grid_chunks, span)
    grid_pts: list[int] = [lo]
    for idx in range(1, steps):
        pt = lo + (span * idx) // steps
        if pt > grid_pts[-1]:
            grid_pts.append(pt)
    if hi > grid_pts[-1]:
        grid_pts.append(hi)

    grid_vals = [best_cost if pt == lo else _eval(pt) for pt in grid_pts]
    min_val = min(grid_vals)
    best_indices = [idx for idx, val in enumerate(grid_vals) if val == min_val]
    left = grid_pts[max(0, best_indices[0] - 1)]
    right = grid_pts[min(len(grid_pts) - 1, best_indices[-1] + 1)]

    # 2. Convex integer ternary search narrowing to <= _TERNARY_BRUTE_THRESHOLD.
    while right - left > _TERNARY_BRUTE_THRESHOLD:
        third = (right - left) // 3
        m1 = left + third
        m2 = right - third
        v1 = _eval(m1)
        v2 = _eval(m2)
        if v1 < v2:
            right = m2
        elif v1 > v2:
            left = m1
        else:
            left = m1
            right = m2

    # 3. Exact brute-force finish over the final narrow integer interval.
    for x in range(left, right + 1):
        _eval(x)

    return best_x, best_cost


def _optimize_subset_greedy_and_refine(
    oracles: Sequence[_VenueCostOracle],
    total_reth_out_wei: int,
    *,
    grid_chunks: int,
    keep_all_legs: bool,
) -> tuple[dict[int, int], int] | None:
    """Allocate ``total_reth_out_wei`` across ``oracles`` via marginal chunks + pairwise polish."""
    k = len(oracles)
    if k < 2 or total_reth_out_wei < k:
        return None
    if sum(o.cap_reth_wei for o in oracles) < total_reth_out_wei:
        return None

    # Phase 1: discrete marginal-cost chunk allocation.
    # A discounted third leg must stay active even if its final wei costs more
    # than the other swaps. The unconstrained pair was already evaluated separately.
    minimum = 1 if keep_all_legs else 0
    remaining = total_reth_out_wei - k * minimum
    num_chunks = min(max(grid_chunks, k * 4), remaining)
    base_chunk, rem = divmod(remaining, max(1, num_chunks))

    alloc = [minimum] * k
    cur_costs = [o.cost_wei(1) for o in oracles] if keep_all_legs else [0] * k

    for chunk_idx in range(num_chunks):
        chunk_rem = base_chunk + (1 if chunk_idx < rem else 0)
        while chunk_rem > 0:
            best_i = -1
            best_marginal_wad = UINT256_MAX
            best_step = 0
            best_new_cost = 0
            for idx, oracle in enumerate(oracles):
                headroom = oracle.cap_reth_wei - alloc[idx]
                if headroom <= 0:
                    continue
                step = min(chunk_rem, headroom)
                new_cost = oracle.cost_wei(alloc[idx] + step)
                delta_cost = new_cost - cur_costs[idx]
                marginal_wad = _ceil_div(delta_cost * WAD, step)
                if marginal_wad < best_marginal_wad or (
                    marginal_wad == best_marginal_wad
                    and best_i != -1
                    and oracle.pool.venue < oracles[best_i].pool.venue
                ):
                    best_marginal_wad = marginal_wad
                    best_i = idx
                    best_step = step
                    best_new_cost = new_cost
            if best_i < 0:
                return None
            alloc[best_i] += best_step
            cur_costs[best_i] = best_new_cost
            chunk_rem -= best_step

    # Phase 2: pairwise exact integer coordinate-descent refinement (strictly convex polish).
    for _ in range(3):
        improved = False
        for i in range(k):
            for j in range(i + 1, k):
                pair_total = alloc[i] + alloc[j]
                if pair_total <= 0:
                    continue
                lo = max(minimum, pair_total - oracles[j].cap_reth_wei)
                hi = min(oracles[i].cap_reth_wei, pair_total - minimum)
                if lo >= hi:
                    continue
                old_pair_cost = cur_costs[i] + cur_costs[j]
                new_x, new_pair_cost = _optimize_pair_exact_integer(
                    oracles[i],
                    oracles[j],
                    pair_total,
                    lo=lo,
                    hi=hi,
                    grid_chunks=grid_chunks,
                )
                if new_pair_cost < old_pair_cost:
                    alloc[i] = new_x
                    alloc[j] = pair_total - new_x
                    cur_costs[i] = oracles[i].cost_wei(alloc[i])
                    cur_costs[j] = oracles[j].cost_wei(alloc[j])
                    improved = True
        if not improved:
            break

    active = {idx: amt for idx, amt in enumerate(alloc) if amt > 0}
    if len(active) < 2:
        return None
    swap_cost = sum(cur_costs[idx] for idx in active)
    return active, swap_cost


def _build_legs_from_allocations(
    allocations: Sequence[tuple[_VenueCostOracle, int]],
    *,
    leg_gas_wei: Sequence[int],
) -> tuple[VenueSplitLeg, ...]:
    ordered = sorted(allocations, key=lambda item: (-item[1], item[0].pool.venue))
    legs: list[VenueSplitLeg] = []
    for idx, (oracle, reth_out) in enumerate(ordered):
        eth_in, ticks_crossed = oracle.quote_cost_and_ticks(reth_out)
        eff_cost = _ceil_div(eth_in * WAD, reth_out)
        legs.append(
            VenueSplitLeg(
                venue=oracle.pool.venue,
                protocol=oracle.pool.protocol,
                reth_out_wei=reth_out,
                eth_in_wei=eth_in,
                effective_cost_wad=eff_cost,
                marginal_gas_wei=leg_gas_wei[idx],
                ticks_crossed=ticks_crossed,
            )
        )
    return tuple(legs)


def optimize_multivenue_split_exact_out(
    pools: Sequence[Mapping[str, Any]],
    total_reth_out_wei: int,
    exchange_rate_wad: int,
    *,
    base_fee_wei: int,
    incremental_leg_gas: int = DEFAULT_INCREMENTAL_LEG_GAS,
    route_gas: SplitRouteGas | None = None,
    max_legs: int = DEFAULT_MAX_LEGS,
    tick_deltas_by_venue: Mapping[str, Sequence[TickLiquidityDelta]] | None = None,
    grid_chunks: int = DEFAULT_GRID_CHUNKS,
    max_tick_steps: int = DEFAULT_MAX_TICK_STEPS,
) -> MultiVenueSplitPlan:
    """Find the gas-aware optimal single- or multi-venue exact-output route for rETH.

    Evaluates:
    1. Every feasible 1-venue candidate, including the Ekubo-specific gas charge.
    2. Every feasible 2-venue split via coarse grid + exact convex integer ternary search.
    3. Multi-venue splits up to ``max_legs`` via discrete marginal-cost allocation plus
       pairwise exact integer refinement.

    When provided, ``route_gas`` replaces the linear extra-leg charge everywhere, including
    the single-venue benchmark. A split must beat the best single after gas or
    fill the requested size when no single venue can.
    """
    out_wei = _check_strict_int(total_reth_out_wei, "total_reth_out_wei", low=1)
    rate_wad = _check_strict_int(exchange_rate_wad, "exchange_rate_wad", low=1)
    fee_wei = _check_strict_int(base_fee_wei, "base_fee_wei", low=0, high=UINT256_MAX)
    leg_gas = _check_strict_int(incremental_leg_gas, "incremental_leg_gas", low=0)
    checked_max_legs = _check_strict_int(max_legs, "max_legs", low=1)
    checked_chunks = _check_strict_int(grid_chunks, "grid_chunks", low=2)
    checked_max_steps = _check_strict_int(max_tick_steps, "max_tick_steps", low=0)
    if tick_deltas_by_venue is not None and not isinstance(tick_deltas_by_venue, Mapping):
        raise TypeError("tick_deltas_by_venue must be a Mapping or None")

    if route_gas is not None:
        if not isinstance(route_gas, SplitRouteGas):
            raise TypeError("route_gas must be a SplitRouteGas")
        if checked_max_legs > 3:
            raise ValueError("route_gas supports at most three legs")
        largest = max(route_gas.single, route_gas.ekubo_single, route_gas.dual, route_gas.tri)
        _check_strict_int(largest * fee_wei, "route gas cost", high=UINT256_MAX)

    def _all_in(swap_wei: int, count: int, protocol: str) -> int:
        units = (count - 1) * leg_gas if route_gas is None else route_gas.units(count, protocol)
        return _check_strict_int(swap_wei + units * fee_wei, "all-in cost", high=UINT256_MAX)

    parsed_pools: list[_ParsedPool] = []
    seen_venues: set[str] = set()
    for pool in pools:
        if not isinstance(pool, Mapping):
            raise TypeError("each pool must be a Mapping")
        venue_raw = pool.get("venue")
        deltas: Sequence[TickLiquidityDelta] = ()
        if (
            tick_deltas_by_venue is not None
            and isinstance(venue_raw, str)
            and venue_raw in tick_deltas_by_venue
        ):
            deltas = tick_deltas_by_venue[venue_raw]
        parsed = _parse_usable_pool(pool, tick_deltas=deltas)
        if parsed is None:
            continue
        if parsed.venue in seen_venues:
            raise ValueError(f"duplicate usable venue {parsed.venue!r} in pools")
        seen_venues.add(parsed.venue)
        parsed_pools.append(parsed)

    parsed_pools.sort(key=lambda item: item.venue)
    oracles = [
        oracle
        for parsed in parsed_pools
        if (oracle := _VenueCostOracle(parsed, out_wei, checked_max_steps)).cap_reth_wei > 0
    ]

    if not oracles:
        return MultiVenueSplitPlan(
            total_reth_out_wei=out_wei,
            total_eth_in_wei=None,
            total_extra_gas_wei=0,
            total_all_in_cost_wei=None,
            effective_cost_wad=None,
            spread_bps=None,
            legs=(),
            best_single_venue=None,
            best_single_all_in_cost_wei=None,
            savings_vs_best_single_wei=0,
            is_split=False,
            feasible=False,
            reasons=("no_liquid_dex_pool",),
        )

    # 1. Every feasible single-venue candidate.
    single_candidates = [o for o in oracles if o.full_walk.remaining_reth_wei == 0]
    best_single: _VenueCostOracle | None = None
    best_single_cost: int | None = None
    if single_candidates:
        best_single = min(
            single_candidates,
            key=lambda o: (
                _all_in(o.full_walk.eth_in_wei, 1, o.pool.protocol),
                -o.cap_reth_wei,
                o.pool.venue,
            ),
        )
        best_single_cost = _all_in(best_single.full_walk.eth_in_wei, 1, best_single.pool.protocol)

    # Track the best multi-leg split candidate: (all_in_cost, num_legs, venue_key, allocations).
    best_split_key: tuple[int, int, tuple[str, ...]] | None = None
    best_split_allocs: tuple[tuple[_VenueCostOracle, int], ...] | None = None

    def _consider_split(allocs: Sequence[tuple[_VenueCostOracle, int]], swap_cost: int) -> None:
        nonlocal best_split_key, best_split_allocs
        ordered = tuple(sorted(allocs, key=lambda item: (-item[1], item[0].pool.venue)))
        all_in_cost = _all_in(swap_cost, len(ordered), ordered[0][0].pool.protocol)
        key = (all_in_cost, len(ordered), tuple(o.pool.venue for o, _ in ordered))
        if best_split_key is None or key < best_split_key:
            best_split_key = key
            best_split_allocs = ordered

    # 2. Every feasible 2-venue split via exact convex integer search.
    if checked_max_legs >= 2 and len(oracles) >= 2 and out_wei >= 2:
        for oracle_a, oracle_b in combinations(oracles, 2):
            if oracle_a.cap_reth_wei + oracle_b.cap_reth_wei < out_wei:
                continue
            lo = max(1, out_wei - oracle_b.cap_reth_wei)
            hi = min(oracle_a.cap_reth_wei, out_wei - 1)
            if lo > hi:
                continue
            best_x, swap_cost = _optimize_pair_exact_integer(
                oracle_a,
                oracle_b,
                out_wei,
                lo=lo,
                hi=hi,
                grid_chunks=checked_chunks,
            )
            _consider_split(
                ((oracle_a, best_x), (oracle_b, out_wei - best_x)),
                swap_cost,
            )

    # 3. Up to max_legs >= 3 via discrete marginal-cost allocation + pairwise refinement.
    if checked_max_legs >= 3 and len(oracles) >= 3:
        cap_sorted = sorted(oracles, key=lambda o: (-o.cap_reth_wei, o.pool.venue))
        max_k = min(checked_max_legs, len(oracles))
        for k in range(3, max_k + 1):
            if out_wei < k:
                break
            if sum(o.cap_reth_wei for o in cap_sorted[:k]) < out_wei:
                continue
            if comb(len(oracles), k) <= _MAX_EXHAUSTIVE_SUBSETS:
                subsets: Sequence[tuple[_VenueCostOracle, ...]] = tuple(combinations(oracles, k))
            else:
                # Deterministic shortlist of top-capacity + top-marginal-cost pools.
                by_marginal = sorted(
                    oracles,
                    key=lambda o: (o.cost_wei(1), -o.cap_reth_wei, o.pool.venue),
                )
                shortlist_map: dict[str, _VenueCostOracle] = {}
                for o in (*cap_sorted[: k + 2], *by_marginal[: k + 2]):
                    shortlist_map[o.pool.venue] = o
                shortlist = sorted(shortlist_map.values(), key=lambda o: o.pool.venue)
                subsets = tuple(combinations(shortlist, k))
            for subset in subsets:
                if sum(o.cap_reth_wei for o in subset) < out_wei:
                    continue
                res = _optimize_subset_greedy_and_refine(
                    subset,
                    out_wei,
                    grid_chunks=checked_chunks,
                    keep_all_legs=(
                        route_gas is not None and fee_wei > 0 and route_gas.tri < route_gas.dual
                    ),
                )
                if res is None:
                    continue
                active_map, swap_cost = res
                _consider_split(
                    tuple((subset[idx], amt) for idx, amt in active_map.items()),
                    swap_cost,
                )

    # 4. Select once and reconcile the itemized legs against the same objective.
    if (
        best_split_key is not None
        and best_split_allocs is not None
        and (best_single_cost is None or best_split_key[0] < best_single_cost)
    ):
        selected = best_split_allocs
        ranked_cost = best_split_key[0]
        reason = (
            "split_rescued_unfillable_single_venue"
            if best_single_cost is None
            else "split_beats_single_after_gas"
        )
    elif best_single is not None and best_single_cost is not None:
        selected = ((best_single, out_wei),)
        ranked_cost = best_single_cost
        reason = "single_venue_optimal"
    else:
        return MultiVenueSplitPlan(
            total_reth_out_wei=out_wei,
            total_eth_in_wei=None,
            total_extra_gas_wei=0,
            total_all_in_cost_wei=None,
            effective_cost_wad=None,
            spread_bps=None,
            legs=(),
            best_single_venue=None,
            best_single_all_in_cost_wei=None,
            savings_vs_best_single_wei=0,
            is_split=False,
            feasible=False,
            reasons=("insufficient_multivenue_capacity",),
        )

    charges = (
        (0,) + (leg_gas,) * (len(selected) - 1)
        if route_gas is None
        else route_gas.leg_units(len(selected), selected[0][0].pool.protocol)
    )
    legs = _build_legs_from_allocations(
        selected, leg_gas_wei=tuple(charge * fee_wei for charge in charges)
    )
    total_eth_in = sum(leg.eth_in_wei for leg in legs)
    total_extra_gas = sum(leg.marginal_gas_wei for leg in legs)
    if total_eth_in + total_extra_gas != ranked_cost:
        raise ValueError("ranked route cost does not reconcile to quoted legs and gas")
    eff_cost = _ceil_div(ranked_cost * WAD, out_wei)
    return MultiVenueSplitPlan(
        total_reth_out_wei=out_wei,
        total_eth_in_wei=total_eth_in,
        total_extra_gas_wei=total_extra_gas,
        total_all_in_cost_wei=ranked_cost,
        effective_cost_wad=eff_cost,
        spread_bps=_compute_spread_bps(rate_wad, eff_cost),
        legs=legs,
        best_single_venue=None if best_single is None else best_single.pool.venue,
        best_single_all_in_cost_wei=best_single_cost,
        savings_vs_best_single_wei=(
            0 if best_single_cost is None else best_single_cost - ranked_cost
        ),
        is_split=len(legs) > 1,
        feasible=True,
        reasons=(reason,),
    )


def build_multivenue_split_ladder(
    pools: Sequence[Mapping[str, Any]],
    exchange_rate_wad: int,
    base_fee_wei: int,
    *,
    probe_sizes_reth_wei: Sequence[int] = DEFAULT_SPLIT_LADDER_PROBE_SIZES_RETH_WEI,
    incremental_leg_gas: int = DEFAULT_INCREMENTAL_LEG_GAS,
    route_gas: SplitRouteGas | None = None,
    max_legs: int = DEFAULT_MAX_LEGS,
    tick_deltas_by_venue: Mapping[str, Sequence[TickLiquidityDelta]] | None = None,
    grid_chunks: int = DEFAULT_GRID_CHUNKS,
    max_tick_steps: int = DEFAULT_MAX_TICK_STEPS,
) -> tuple[MultiVenueSplitPlan, ...]:
    """Evaluate gas-aware cross-venue split routing across an ordered ladder of rETH burn sizes."""
    rate_wad = _check_strict_int(exchange_rate_wad, "exchange_rate_wad", low=1)
    fee_wei = _check_strict_int(base_fee_wei, "base_fee_wei", low=0, high=UINT256_MAX)
    if not probe_sizes_reth_wei:
        raise ValueError("probe_sizes_reth_wei must be non-empty")
    checked_sizes = tuple(
        _check_strict_int(size, f"probe_sizes_reth_wei[{idx}]", low=1)
        for idx, size in enumerate(probe_sizes_reth_wei)
    )
    return tuple(
        optimize_multivenue_split_exact_out(
            pools,
            size,
            rate_wad,
            base_fee_wei=fee_wei,
            incremental_leg_gas=incremental_leg_gas,
            route_gas=route_gas,
            max_legs=max_legs,
            tick_deltas_by_venue=tick_deltas_by_venue,
            grid_chunks=grid_chunks,
            max_tick_steps=max_tick_steps,
        )
        for size in checked_sizes
    )


__all__ = [
    "DEFAULT_GRID_CHUNKS",
    "DEFAULT_INCREMENTAL_LEG_GAS",
    "DEFAULT_MAX_LEGS",
    "DEFAULT_MAX_TICK_STEPS",
    "DEFAULT_SPLIT_LADDER_PROBE_SIZES_RETH_WEI",
    "ClMultiTickQuote",
    "MultiVenueSplitPlan",
    "SplitRouteGas",
    "TickLiquidityDelta",
    "VenueSplitLeg",
    "build_multivenue_split_ladder",
    "optimize_multivenue_split_exact_out",
    "quote_cl_multitick_exact_out",
    "quote_pool_multitick_exact_out",
]
