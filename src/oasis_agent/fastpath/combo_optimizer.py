"""Stateful multi-route batch simulation, 2-route combos (P4), and mega-packing (P6).

Provides:
- Wire-exact native FFI wrappers for `simulate_route_batch` and `optimize_combo_routes`.
- Exact integer pure-Python reference simulator matching `crates/oasis-core/src/pool_math.rs`
  for `V2` and `AerodromeStable` pools (plus optional injected CL state-transition hook).
- Shared-pool connected-component 2-route combo optimizer (P4).
- Budgeted multi-hop mega-pack optimizer (P6) supporting conditional-positive rescue via
  pool state mutation and EIP-2929 warm-pool / base-tx amortization.
- Exact integer OOS evaluation metrics (total net, incremental gain, max drawdown,
  worst-5% tail loss order statistic).

Zero signing, key, RPC, or broadcast authority (`execution_eligible = False`).
"""

import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from .bridge import FastpathBridge, FastpathCallError, parse_int_str
from .pool_graph import CycleHop, PoolKind, PoolNode

_FEE_PIPS_DENOM = 1_000_000
_E18 = 10**18
_CAP_BATCH_SIM = "stateful_batch_simulation"
_CAP_COMBO_OPT = "combo_route_optimization"
_VALID_STATUSES = frozenset({"executed", "reverted", "below_min_net"})

ClApplyFn = Callable[[PoolNode, str, int], tuple[PoolNode, int]]


def _require_strict_int(value: object, name: str, *, non_negative: bool = False) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a strict int, got {type(value).__name__}")
    if non_negative and value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def _require_nonempty_str(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


@dataclass(frozen=True, slots=True)
class ComboRouteStep:
    chain_id: int
    pool_id: str
    token_in: str

    def __post_init__(self) -> None:
        chain_id = _require_strict_int(self.chain_id, "chain_id", non_negative=True)
        if chain_id <= 0:
            raise ValueError("chain_id must be positive")
        object.__setattr__(self, "pool_id", _require_nonempty_str(self.pool_id, "pool_id").lower())
        object.__setattr__(
            self, "token_in", _require_nonempty_str(self.token_in, "token_in").lower()
        )

    def to_wire(self) -> dict[str, object]:
        return {
            "chain_id": self.chain_id,
            "pool_id": self.pool_id,
            "token_in": self.token_in,
        }


@dataclass(frozen=True, slots=True)
class ComboRouteInput:
    """Single candidate cycle route with explicit integer gas and amortization costs."""

    route_id: str
    anchor_token: str
    steps: tuple[ComboRouteStep, ...]
    amount_in: int
    gas_cost_in_anchor: int = 0
    failure_cost_in_anchor: int = 0
    min_net_in_anchor: int = 1
    warm_pool_discount_in_anchor: int = 0
    base_tx_amortization_in_anchor: int = 0
    estimated_gas_limit: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "route_id", _require_nonempty_str(self.route_id, "route_id"))
        object.__setattr__(
            self,
            "anchor_token",
            _require_nonempty_str(self.anchor_token, "anchor_token").lower(),
        )
        if not isinstance(self.steps, tuple) or not self.steps:
            raise ValueError("steps must be a non-empty tuple")
        amount_in = _require_strict_int(self.amount_in, "amount_in", non_negative=True)
        if amount_in <= 0:
            raise ValueError("amount_in must be positive")
        _require_strict_int(self.gas_cost_in_anchor, "gas_cost_in_anchor", non_negative=True)
        _require_strict_int(
            self.failure_cost_in_anchor, "failure_cost_in_anchor", non_negative=True
        )
        _require_strict_int(self.min_net_in_anchor, "min_net_in_anchor")
        _require_strict_int(
            self.warm_pool_discount_in_anchor, "warm_pool_discount_in_anchor", non_negative=True
        )
        _require_strict_int(
            self.base_tx_amortization_in_anchor,
            "base_tx_amortization_in_anchor",
            non_negative=True,
        )
        _require_strict_int(self.estimated_gas_limit, "estimated_gas_limit", non_negative=True)

    def pool_keys(self) -> frozenset[tuple[int, str]]:
        return frozenset((step.chain_id, step.pool_id) for step in self.steps)

    def to_wire(self) -> dict[str, object]:
        # Omit local-only estimated_gas_limit to satisfy Rust deny_unknown_fields.
        return {
            "route_id": self.route_id,
            "anchor_token": self.anchor_token,
            "steps": [step.to_wire() for step in self.steps],
            "amount_in": str(self.amount_in),
            "gas_cost_in_anchor": str(self.gas_cost_in_anchor),
            "failure_cost_in_anchor": str(self.failure_cost_in_anchor),
            "min_net_in_anchor": str(self.min_net_in_anchor),
            "warm_pool_discount_in_anchor": str(self.warm_pool_discount_in_anchor),
            "base_tx_amortization_in_anchor": str(self.base_tx_amortization_in_anchor),
        }


@dataclass(frozen=True, slots=True)
class ComboRouteOutcome:
    route_id: str
    status: Literal["executed", "reverted", "below_min_net"]
    hops: tuple[CycleHop, ...]
    amount_in: int
    amount_out: int
    gross_profit_signed: int
    effective_cost: int
    net_profit_signed: int
    failure_hop: int | None
    cold_pools_touched: int
    warm_pools_reused: int


@dataclass(frozen=True, slots=True)
class ComboBatchReport:
    ordered_outcomes: tuple[ComboRouteOutcome, ...]
    independent_outcomes: tuple[ComboRouteOutcome, ...]
    ordered_total_net_signed: int
    independent_total_net_signed: int
    ordered_executed_count: int
    warm_pools_reused_total: int
    elapsed_ns: int
    execution_eligible: Literal[False] = False


@dataclass(frozen=True, slots=True)
class ComboOptimizeOptions:
    max_bundle_size: int = 2
    beam_width: int = 8
    max_evals: int = 256
    allow_conditional_negative_standalone: bool = True
    min_marginal_net: int = 1
    max_total_hops: int = 16
    max_gas_limit: int | None = None

    def __post_init__(self) -> None:
        size = _require_strict_int(self.max_bundle_size, "max_bundle_size", non_negative=True)
        beam = _require_strict_int(self.beam_width, "beam_width", non_negative=True)
        evals = _require_strict_int(self.max_evals, "max_evals", non_negative=True)
        if not 1 <= size <= 8:
            raise ValueError("max_bundle_size must be in 1..8")
        if not 1 <= beam <= 64:
            raise ValueError("beam_width must be in 1..64")
        if not 1 <= evals <= 10_000:
            raise ValueError("max_evals must be in 1..10_000")
        if type(self.allow_conditional_negative_standalone) is not bool:
            raise TypeError("allow_conditional_negative_standalone must be a bool")
        _require_strict_int(self.min_marginal_net, "min_marginal_net", non_negative=True)
        hops = _require_strict_int(self.max_total_hops, "max_total_hops", non_negative=True)
        if not 1 <= hops <= 16:
            raise ValueError("max_total_hops must be in 1..16")
        if self.max_gas_limit is not None:
            gas = _require_strict_int(self.max_gas_limit, "max_gas_limit", non_negative=True)
            if gas <= 0:
                raise ValueError("max_gas_limit must be positive")

    def to_wire(self) -> dict[str, object]:
        return {
            "max_bundle_size": self.max_bundle_size,
            "beam_width": self.beam_width,
            "max_evals": self.max_evals,
            "allow_conditional_negative_standalone": self.allow_conditional_negative_standalone,
            "min_marginal_net": str(self.min_marginal_net),
        }


@dataclass(frozen=True, slots=True)
class MegaPackResult:
    selected_route_ids: tuple[str, ...]
    ordered_report: ComboBatchReport
    best_standalone_route_id: str | None
    best_standalone_net_signed: int
    incremental_net_over_best_standalone: int
    conflict_component_count: int
    evals_used: int
    total_hops: int
    total_gas_limit: int
    cancelled: bool
    elapsed_ns: int
    execution_eligible: Literal[False] = False


@dataclass(frozen=True, slots=True)
class ComboOosMetrics:
    block_count: int
    total_combo_net: int
    total_standalone_net: int
    incremental_gain: int
    max_drawdown: int
    worst_5pct_tail_loss: int
    positive_block_count: int
    execution_eligible: Literal[False] = False


def _v2_swap_exact_in(
    reserve_in: int,
    reserve_out: int,
    fee_pips: int,
    amount_in: int,
) -> tuple[int, int]:
    """Exact integer V2 swap matching `crates/oasis-core/src/pool_math.rs`."""
    if amount_in <= 0:
        raise ValueError("amount_in must be positive")
    if reserve_in <= 0 or reserve_out <= 0:
        raise ValueError("insufficient pool liquidity")
    if not 0 <= fee_pips < _FEE_PIPS_DENOM:
        raise ValueError("invalid fee_pips")
    amount_in_with_fee = amount_in * (_FEE_PIPS_DENOM - fee_pips)
    denom = reserve_in * _FEE_PIPS_DENOM + amount_in_with_fee
    amount_out = (amount_in_with_fee * reserve_out) // denom
    if amount_out >= reserve_out:
        raise ValueError("insufficient pool liquidity")
    fee_paid = (amount_in * fee_pips + _FEE_PIPS_DENOM - 1) // _FEE_PIPS_DENOM
    return amount_out, fee_paid


def _stable_f(x0: int, y: int) -> int:
    a = (x0 * y) // _E18
    x2 = (x0 * x0) // _E18
    y2 = (y * y) // _E18
    return (a * (x2 + y2)) // _E18


def _stable_d(x0: int, y: int) -> int:
    y2 = (y * y) // _E18
    term1 = ((3 * x0) * y2) // _E18
    x2 = (x0 * x0) // _E18
    term2 = (x2 * x0) // _E18
    return term1 + term2


def _stable_get_y(x0: int, xy: int, y: int) -> int:
    for _ in range(255):
        k = _stable_f(x0, y)
        d = _stable_d(x0, y)
        if d == 0:
            raise ValueError("AerodromeStable Newton-Raphson did not converge")
        if k < xy:
            diff = xy - k
            dy = (diff * _E18) // d
            if dy == 0:
                if _stable_f(x0, y + 1) >= xy:
                    return y + 1
                dy = 1
            y += dy
        else:
            diff = k - xy
            dy = (diff * _E18) // d
            if dy == 0:
                if k == xy:
                    return y
                if y == 0:
                    return 0
                if _stable_f(x0, y - 1) < xy:
                    return y
                dy = 1
            if dy > y:
                raise ValueError("AerodromeStable Newton-Raphson underflow")
            y -= dy
    raise ValueError("AerodromeStable Newton-Raphson did not converge in 255 iterations")


def _aerodrome_stable_swap_exact_in(
    reserve_in: int,
    reserve_out: int,
    decimals_in: int,
    decimals_out: int,
    fee_pips: int,
    amount_in: int,
) -> tuple[int, int]:
    """Exact integer AerodromeStable swap matching `crates/oasis-core/src/pool_math.rs`."""
    if amount_in <= 0:
        raise ValueError("amount_in must be positive")
    if reserve_in <= 0 or reserve_out <= 0:
        raise ValueError("insufficient pool liquidity")
    if not 0 <= fee_pips < _FEE_PIPS_DENOM:
        raise ValueError("invalid fee_pips")
    if decimals_in > 36 or decimals_out > 36:
        raise ValueError("decimals exceed maximum 36")

    scale_in = 10**decimals_in
    scale_out = 10**decimals_out
    rx = (reserve_in * _E18) // scale_in
    ry = (reserve_out * _E18) // scale_out
    if rx == 0 or ry == 0:
        raise ValueError("insufficient pool liquidity")
    xy = _stable_f(rx, ry)
    if xy == 0:
        raise ValueError("insufficient pool liquidity")

    amount_in_after_fee = (amount_in * (_FEE_PIPS_DENOM - fee_pips)) // _FEE_PIPS_DENOM
    fee_paid = amount_in - amount_in_after_fee
    dx = (amount_in_after_fee * _E18) // scale_in
    if dx == 0:
        return 0, fee_paid

    y_new = _stable_get_y(rx + dx, xy, ry)
    if y_new > ry:
        raise ValueError("insufficient pool liquidity")
    amount_out = ((ry - y_new) * scale_out) // _E18
    if amount_out >= reserve_out:
        raise ValueError("insufficient pool liquidity")
    return amount_out, fee_paid


def _apply_pool_exact_in(
    pool: PoolNode,
    token_in: str,
    amount_in: int,
    *,
    cl_apply_fn: ClApplyFn | None,
) -> tuple[PoolNode, str, int]:
    norm_in = token_in.lower()
    t0 = pool.token0.lower()
    t1 = pool.token1.lower()
    if norm_in == t0:
        zero_for_one = True
        token_out = t1
    elif norm_in == t1:
        zero_for_one = False
        token_out = t0
    else:
        raise ValueError(f"token {norm_in} does not belong to pool {pool.pool_id}")

    if pool.kind in (PoolKind.V2, PoolKind.AERODROME_STABLE):
        if pool.reserve0 is None or pool.reserve1 is None:
            raise ValueError(f"pool {pool.pool_id} missing reserves")
        if zero_for_one:
            r_in, r_out, d_in, d_out = pool.reserve0, pool.reserve1, pool.decimals0, pool.decimals1
        else:
            r_in, r_out, d_in, d_out = pool.reserve1, pool.reserve0, pool.decimals1, pool.decimals0

        if pool.kind == PoolKind.V2:
            amount_out, _ = _v2_swap_exact_in(r_in, r_out, pool.fee_pips, amount_in)
        else:
            amount_out, _ = _aerodrome_stable_swap_exact_in(
                r_in, r_out, d_in, d_out, pool.fee_pips, amount_in
            )
        new_r_in = r_in + amount_in
        new_r_out = r_out - amount_out
        if new_r_out <= 0:
            raise ValueError("insufficient pool liquidity after swap")
        mutated = (
            replace(pool, reserve0=new_r_in, reserve1=new_r_out)
            if zero_for_one
            else replace(pool, reserve0=new_r_out, reserve1=new_r_in)
        )
        return mutated, token_out, amount_out

    if cl_apply_fn is None:
        raise ValueError(
            f"pool kind {pool.kind.value} requires cl_apply_fn or native Rust simulation"
        )
    mutated_pool, amount_out = cl_apply_fn(pool, norm_in, amount_in)
    return mutated_pool, token_out, amount_out


def _validate_batch_inputs(
    pools: Sequence[PoolNode],
    routes: Sequence[ComboRouteInput],
) -> dict[tuple[int, str], PoolNode]:
    if not routes:
        raise ValueError("routes must be non-empty")
    pool_map: dict[tuple[int, str], PoolNode] = {}
    for pool in pools:
        key = (pool.chain_id, pool.pool_id.lower())
        pool_map[key] = pool

    seen_ids: set[str] = set()
    for route in routes:
        if route.route_id in seen_ids:
            raise ValueError(f"duplicate route_id: {route.route_id!r}")
        seen_ids.add(route.route_id)
        if route.steps[0].token_in != route.anchor_token:
            raise ValueError(
                f"route {route.route_id!r} first step token_in must match anchor_token"
            )
        last_step = route.steps[-1]
        last_pool = pool_map.get((last_step.chain_id, last_step.pool_id))
        if last_pool is None:
            raise ValueError(
                f"route {route.route_id!r} references missing pool "
                f"({last_step.chain_id}, {last_step.pool_id})"
            )
        t0, t1 = last_pool.token0.lower(), last_pool.token1.lower()
        if last_step.token_in == t0:
            last_out = t1
        elif last_step.token_in == t1:
            last_out = t0
        else:
            raise ValueError(
                f"route {route.route_id!r} last token_in not in pool {last_step.pool_id}"
            )
        if last_out != route.anchor_token:
            raise ValueError(f"route {route.route_id!r} last step output must equal anchor_token")
    return pool_map


def _run_single_route(
    route: ComboRouteInput,
    base_state: dict[tuple[int, str], PoolNode],
    warm_set: set[tuple[int, str]],
    *,
    executed_so_far: int,
    cl_apply_fn: ClApplyFn | None,
) -> tuple[ComboRouteOutcome, dict[tuple[int, str], PoolNode], set[tuple[int, str]]]:
    touched = route.pool_keys()
    warm_reused = len(touched & warm_set)
    cold_touched = len(touched - warm_set)

    working = dict(base_state)
    hops: list[CycleHop] = []
    current_amount = route.amount_in

    for hop_idx, step in enumerate(route.steps):
        key = (step.chain_id, step.pool_id)
        pool = working.get(key)
        if pool is None:
            return (
                ComboRouteOutcome(
                    route_id=route.route_id,
                    status="reverted",
                    hops=tuple(hops),
                    amount_in=route.amount_in,
                    amount_out=0,
                    gross_profit_signed=0,
                    effective_cost=route.failure_cost_in_anchor,
                    net_profit_signed=-route.failure_cost_in_anchor,
                    failure_hop=hop_idx,
                    cold_pools_touched=cold_touched,
                    warm_pools_reused=warm_reused,
                ),
                base_state,
                warm_set,
            )
        try:
            next_pool, token_out, amount_out = _apply_pool_exact_in(
                pool,
                step.token_in,
                current_amount,
                cl_apply_fn=cl_apply_fn,
            )
        except ValueError:
            return (
                ComboRouteOutcome(
                    route_id=route.route_id,
                    status="reverted",
                    hops=tuple(hops),
                    amount_in=route.amount_in,
                    amount_out=0,
                    gross_profit_signed=0,
                    effective_cost=route.failure_cost_in_anchor,
                    net_profit_signed=-route.failure_cost_in_anchor,
                    failure_hop=hop_idx,
                    cold_pools_touched=cold_touched,
                    warm_pools_reused=warm_reused,
                ),
                base_state,
                warm_set,
            )
        working[key] = next_pool
        hops.append(
            CycleHop(
                pool_id=pool.pool_id.lower(),
                kind=pool.kind,
                token_in=step.token_in,
                token_out=token_out,
                amount_in=current_amount,
                amount_out=amount_out,
            )
        )
        current_amount = amount_out

    if hops[-1].token_out != route.anchor_token:
        return (
            ComboRouteOutcome(
                route_id=route.route_id,
                status="reverted",
                hops=tuple(hops),
                amount_in=route.amount_in,
                amount_out=0,
                gross_profit_signed=0,
                effective_cost=route.failure_cost_in_anchor,
                net_profit_signed=-route.failure_cost_in_anchor,
                failure_hop=len(hops) - 1,
                cold_pools_touched=cold_touched,
                warm_pools_reused=warm_reused,
            ),
            base_state,
            warm_set,
        )

    gross_signed = current_amount - route.amount_in
    discount = warm_reused * route.warm_pool_discount_in_anchor
    if executed_so_far > 0:
        discount += route.base_tx_amortization_in_anchor
    effective_cost = max(0, route.gas_cost_in_anchor - discount)
    net_signed = gross_signed - effective_cost

    if net_signed < route.min_net_in_anchor:
        return (
            ComboRouteOutcome(
                route_id=route.route_id,
                status="below_min_net",
                hops=tuple(hops),
                amount_in=route.amount_in,
                amount_out=current_amount,
                gross_profit_signed=gross_signed,
                effective_cost=effective_cost,
                net_profit_signed=net_signed,
                failure_hop=None,
                cold_pools_touched=cold_touched,
                warm_pools_reused=warm_reused,
            ),
            base_state,
            warm_set,
        )

    updated_warm = set(warm_set)
    updated_warm.update(touched)
    return (
        ComboRouteOutcome(
            route_id=route.route_id,
            status="executed",
            hops=tuple(hops),
            amount_in=route.amount_in,
            amount_out=current_amount,
            gross_profit_signed=gross_signed,
            effective_cost=effective_cost,
            net_profit_signed=net_signed,
            failure_hop=None,
            cold_pools_touched=cold_touched,
            warm_pools_reused=warm_reused,
        ),
        working,
        updated_warm,
    )


def simulate_route_batch_reference(
    pools: Sequence[PoolNode],
    routes: Sequence[ComboRouteInput],
    *,
    cl_apply_fn: ClApplyFn | None = None,
) -> ComboBatchReport:
    """Exact pure-Python reference implementation of stateful multi-route simulation."""
    start_ns = time.monotonic_ns()
    initial_state = _validate_batch_inputs(pools, routes)

    ordered_state = dict(initial_state)
    warm_set: set[tuple[int, str]] = set()
    ordered_outcomes: list[ComboRouteOutcome] = []
    ordered_executed = 0
    warm_reused_total = 0

    for route in routes:
        outcome, ordered_state, warm_set = _run_single_route(
            route,
            ordered_state,
            warm_set,
            executed_so_far=ordered_executed,
            cl_apply_fn=cl_apply_fn,
        )
        ordered_outcomes.append(outcome)
        if outcome.status == "executed":
            ordered_executed += 1
            warm_reused_total += outcome.warm_pools_reused

    independent_outcomes: list[ComboRouteOutcome] = []
    for route in routes:
        ind_outcome, _, _ = _run_single_route(
            route,
            dict(initial_state),
            set(),
            executed_so_far=0,
            cl_apply_fn=cl_apply_fn,
        )
        independent_outcomes.append(ind_outcome)

    elapsed_ns = time.monotonic_ns() - start_ns
    return ComboBatchReport(
        ordered_outcomes=tuple(ordered_outcomes),
        independent_outcomes=tuple(independent_outcomes),
        # Unexecuted ``below_min_net`` routes do not mutate state or realize PnL; sum executed +
        # reverted only to match Rust ``graph_arb.rs`` identically.
        ordered_total_net_signed=sum(
            o.net_profit_signed for o in ordered_outcomes if o.status in ("executed", "reverted")
        ),
        independent_total_net_signed=sum(
            o.net_profit_signed
            for o in independent_outcomes
            if o.status in ("executed", "reverted")
        ),
        ordered_executed_count=ordered_executed,
        warm_pools_reused_total=warm_reused_total,
        elapsed_ns=elapsed_ns,
    )


def _require_ffi_int(value: object, name: str) -> int:
    if type(value) is not int or value < 0:
        raise FastpathCallError(f"expected non-negative integer for {name}, got {value!r}")
    return value


def _require_capability(bridge: FastpathBridge, capability: str) -> None:
    caps = bridge.eval_json({"cmd": "graph_session_capabilities"}).get("capabilities")
    if not isinstance(caps, list) or capability not in caps:
        raise FastpathCallError(f"native graph lacks capability {capability!r}")


def _parse_route_outcome(raw: object) -> ComboRouteOutcome:
    if not isinstance(raw, Mapping):
        raise FastpathCallError("route outcome must be an object")
    status = str(raw.get("status", ""))
    if status not in _VALID_STATUSES:
        raise FastpathCallError(f"invalid route outcome status: {status!r}")
    raw_hops = raw.get("hops")
    if not isinstance(raw_hops, list):
        raise FastpathCallError("route outcome hops must be a list")
    hops = tuple(
        CycleHop(
            pool_id=str(h["pool_id"]),
            kind=PoolKind(str(h["kind"])),
            token_in=str(h["token_in"]),
            token_out=str(h["token_out"]),
            amount_in=parse_int_str(h.get("amount_in"), "amount_in"),
            amount_out=parse_int_str(h.get("amount_out"), "amount_out"),
        )
        for h in raw_hops
    )
    failure_hop_raw = raw.get("failure_hop")
    if failure_hop_raw is not None:
        failure_hop = _require_ffi_int(failure_hop_raw, "failure_hop")
    else:
        failure_hop = None
    cold = _require_ffi_int(raw.get("cold_pools_touched"), "cold_pools_touched")
    warm = _require_ffi_int(raw.get("warm_pools_reused"), "warm_pools_reused")
    typed_status: Literal["executed", "reverted", "below_min_net"]
    if status == "executed":
        typed_status = "executed"
    elif status == "reverted":
        typed_status = "reverted"
    else:
        typed_status = "below_min_net"
    return ComboRouteOutcome(
        route_id=str(raw["route_id"]),
        status=typed_status,
        hops=hops,
        amount_in=parse_int_str(raw.get("amount_in"), "amount_in"),
        amount_out=parse_int_str(raw.get("amount_out"), "amount_out"),
        gross_profit_signed=parse_int_str(raw.get("gross_profit_signed"), "gross_profit_signed"),
        effective_cost=parse_int_str(raw.get("effective_cost"), "effective_cost"),
        net_profit_signed=parse_int_str(raw.get("net_profit_signed"), "net_profit_signed"),
        failure_hop=failure_hop,
        cold_pools_touched=cold,
        warm_pools_reused=warm,
    )


def _parse_batch_report(raw: Mapping[str, Any]) -> ComboBatchReport:
    ordered_raw = raw.get("ordered_outcomes")
    independent_raw = raw.get("independent_outcomes")
    if not isinstance(ordered_raw, list) or not isinstance(independent_raw, list):
        raise FastpathCallError("batch report outcomes must be lists")
    return ComboBatchReport(
        ordered_outcomes=tuple(_parse_route_outcome(item) for item in ordered_raw),
        independent_outcomes=tuple(_parse_route_outcome(item) for item in independent_raw),
        ordered_total_net_signed=parse_int_str(
            raw.get("ordered_total_net_signed"), "ordered_total_net_signed"
        ),
        independent_total_net_signed=parse_int_str(
            raw.get("independent_total_net_signed"), "independent_total_net_signed"
        ),
        ordered_executed_count=_require_ffi_int(
            raw.get("ordered_executed_count"), "ordered_executed_count"
        ),
        warm_pools_reused_total=_require_ffi_int(
            raw.get("warm_pools_reused_total"), "warm_pools_reused_total"
        ),
        elapsed_ns=_require_ffi_int(raw.get("elapsed_ns"), "elapsed_ns"),
    )


def simulate_route_batch_native(
    bridge: FastpathBridge,
    pools: Sequence[PoolNode],
    routes: Sequence[ComboRouteInput],
) -> ComboBatchReport:
    """Run stateful multi-route batch simulation over native Rust FFI."""
    _require_capability(bridge, _CAP_BATCH_SIM)
    result = bridge.eval_json(
        {
            "cmd": "simulate_route_batch",
            "pools": [pool.to_wire() for pool in pools],
            "routes": [route.to_wire() for route in routes],
        }
    )
    return _parse_batch_report(result)


def optimize_combo_routes_native(
    bridge: FastpathBridge,
    pools: Sequence[PoolNode],
    candidates: Sequence[ComboRouteInput],
    options: ComboOptimizeOptions,
) -> MegaPackResult:
    """Run combo route optimization over native Rust FFI."""
    _require_capability(bridge, _CAP_COMBO_OPT)
    result = bridge.eval_json(
        {
            "cmd": "optimize_combo_routes",
            "pools": [pool.to_wire() for pool in pools],
            "candidates": [cand.to_wire() for cand in candidates],
            "options": options.to_wire(),
        }
    )
    raw_selected = result.get("selected_route_ids")
    if not isinstance(raw_selected, list) or any(not isinstance(r, str) for r in raw_selected):
        raise FastpathCallError("selected_route_ids must be a list of strings")
    selected_ids = tuple(raw_selected)
    raw_report = result.get("ordered_report")
    if not isinstance(raw_report, Mapping):
        raise FastpathCallError("ordered_report must be an object")
    ordered_report = _parse_batch_report(raw_report)
    best_id_raw = result.get("best_standalone_route_id")
    best_id = None if best_id_raw is None else str(best_id_raw)
    by_id = {c.route_id: c for c in candidates}
    total_hops = sum(len(by_id[rid].steps) for rid in selected_ids if rid in by_id)
    total_gas = sum(by_id[rid].estimated_gas_limit for rid in selected_ids if rid in by_id)
    return MegaPackResult(
        selected_route_ids=selected_ids,
        ordered_report=ordered_report,
        best_standalone_route_id=best_id,
        best_standalone_net_signed=parse_int_str(
            result.get("best_standalone_net_signed"), "best_standalone_net_signed"
        ),
        incremental_net_over_best_standalone=parse_int_str(
            result.get("incremental_net_signed"), "incremental_net_signed"
        ),
        conflict_component_count=_require_ffi_int(
            result.get("conflict_component_count"), "conflict_component_count"
        ),
        evals_used=_require_ffi_int(result.get("evals_used"), "evals_used"),
        total_hops=total_hops,
        total_gas_limit=total_gas,
        cancelled=False,
        elapsed_ns=_require_ffi_int(result.get("elapsed_ns"), "elapsed_ns"),
    )


def _shared_pool_components(routes: Sequence[ComboRouteInput]) -> list[list[int]]:
    n = len(routes)
    pool_sets = [r.pool_keys() for r in routes]
    visited = [False] * n
    components: list[list[int]] = []
    for start in range(n):
        if visited[start]:
            continue
        comp: list[int] = []
        queue: deque[int] = deque([start])
        visited[start] = True
        while queue:
            idx = queue.popleft()
            comp.append(idx)
            for other in range(n):
                if not visited[other] and not pool_sets[idx].isdisjoint(pool_sets[other]):
                    visited[other] = True
                    queue.append(other)
        components.append(comp)
    return components


def _bundle_within_limits(
    route_seq: Sequence[ComboRouteInput],
    options: ComboOptimizeOptions,
) -> bool:
    if len(route_seq) > options.max_bundle_size:
        return False
    if sum(len(r.steps) for r in route_seq) > options.max_total_hops:
        return False
    if options.max_gas_limit is not None:
        return sum(r.estimated_gas_limit for r in route_seq) <= options.max_gas_limit
    return True


def _executed_total_net(report: ComboBatchReport) -> int:
    return sum(o.net_profit_signed for o in report.ordered_outcomes if o.status == "executed")


def _all_executed(report: ComboBatchReport) -> bool:
    return report.ordered_executed_count == len(report.ordered_outcomes)


def optimize_two_route_combo(
    pools: Sequence[PoolNode],
    candidates: Sequence[ComboRouteInput],
    *,
    allow_conditional_negative_standalone: bool = True,
    min_marginal_net: int = 1,
    max_total_hops: int = 16,
    max_gas_limit: int | None = None,
    cl_apply_fn: ClApplyFn | None = None,
) -> MegaPackResult:
    """Evaluate all singletons and ordered pairs (i, j) in shared-pool components (P4)."""
    start_ns = time.monotonic_ns()
    _validate_batch_inputs(pools, candidates)
    options = ComboOptimizeOptions(
        max_bundle_size=2,
        beam_width=16,
        max_evals=10_000,
        allow_conditional_negative_standalone=allow_conditional_negative_standalone,
        min_marginal_net=min_marginal_net,
        max_total_hops=max_total_hops,
        max_gas_limit=max_gas_limit,
    )
    components = _shared_pool_components(candidates)
    evals = 0

    standalone_nets: dict[int, int] = {}
    best_standalone_idx: int | None = None
    best_standalone_net = 0
    best_seq: tuple[ComboRouteInput, ...] = ()
    best_report: ComboBatchReport | None = None
    best_net = 0

    for idx, route in enumerate(candidates):
        if not _bundle_within_limits((route,), options):
            standalone_nets[idx] = -1
            continue
        rep = simulate_route_batch_reference(pools, (route,), cl_apply_fn=cl_apply_fn)
        evals += 1
        net = _executed_total_net(rep)
        standalone_nets[idx] = net if rep.ordered_executed_count == 1 else -1
        if rep.ordered_executed_count == 1 and (
            best_standalone_idx is None or net > best_standalone_net
        ):
            best_standalone_idx = idx
            best_standalone_net = net
        if rep.ordered_executed_count == 1 and net > best_net:
            best_net = net
            best_seq = (route,)
            best_report = rep

    for comp in components:
        if len(comp) < 2:
            continue
        for i in comp:
            route_i = candidates[i]
            if not _bundle_within_limits((route_i,), options):
                continue
            prefix_net = max(0, standalone_nets[i])
            if standalone_nets[i] <= 0:
                continue
            for j in comp:
                if i == j:
                    continue
                if not allow_conditional_negative_standalone and standalone_nets[j] <= 0:
                    continue
                pair = (route_i, candidates[j])
                if not _bundle_within_limits(pair, options):
                    continue
                rep = simulate_route_batch_reference(pools, pair, cl_apply_fn=cl_apply_fn)
                evals += 1
                if not _all_executed(rep):
                    continue
                pair_net = _executed_total_net(rep)
                marginal = pair_net - prefix_net
                required_marginal = max(1, min_marginal_net)
                if marginal >= required_marginal and pair_net > best_net:
                    best_net = pair_net
                    best_seq = pair
                    best_report = rep

    if best_report is None:
        empty_report = ComboBatchReport(
            ordered_outcomes=(),
            independent_outcomes=(),
            ordered_total_net_signed=0,
            independent_total_net_signed=0,
            ordered_executed_count=0,
            warm_pools_reused_total=0,
            elapsed_ns=time.monotonic_ns() - start_ns,
        )
        return MegaPackResult(
            selected_route_ids=(),
            ordered_report=empty_report,
            best_standalone_route_id=(
                None if best_standalone_idx is None else candidates[best_standalone_idx].route_id
            ),
            best_standalone_net_signed=best_standalone_net,
            incremental_net_over_best_standalone=0,
            conflict_component_count=len(components),
            evals_used=evals,
            total_hops=0,
            total_gas_limit=0,
            cancelled=False,
            elapsed_ns=time.monotonic_ns() - start_ns,
        )

    return MegaPackResult(
        selected_route_ids=tuple(r.route_id for r in best_seq),
        ordered_report=best_report,
        best_standalone_route_id=(
            None if best_standalone_idx is None else candidates[best_standalone_idx].route_id
        ),
        best_standalone_net_signed=best_standalone_net,
        incremental_net_over_best_standalone=best_net - best_standalone_net,
        conflict_component_count=len(components),
        evals_used=evals,
        total_hops=sum(len(r.steps) for r in best_seq),
        total_gas_limit=sum(r.estimated_gas_limit for r in best_seq),
        cancelled=False,
        elapsed_ns=time.monotonic_ns() - start_ns,
    )


def optimize_megapack(
    pools: Sequence[PoolNode],
    candidates: Sequence[ComboRouteInput],
    options: ComboOptimizeOptions | None = None,
    *,
    cancel_event: threading.Event | None = None,
    cl_apply_fn: ClApplyFn | None = None,
) -> MegaPackResult:
    """Budgeted beam/greedy multi-route mega-pack optimizer (P6)."""
    start_ns = time.monotonic_ns()
    opts = options if options is not None else ComboOptimizeOptions(max_bundle_size=8)
    _validate_batch_inputs(pools, candidates)
    components = _shared_pool_components(candidates)

    evals = 0
    cancelled = False
    standalone_nets: dict[int, int] = {}
    best_standalone_idx: int | None = None
    best_standalone_net = 0
    best_seq: tuple[ComboRouteInput, ...] = ()
    best_report: ComboBatchReport | None = None
    best_net = 0

    for idx, route in enumerate(candidates):
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        if not _bundle_within_limits((route,), opts):
            standalone_nets[idx] = -1
            continue
        if evals >= opts.max_evals:
            break
        rep = simulate_route_batch_reference(pools, (route,), cl_apply_fn=cl_apply_fn)
        evals += 1
        net = _executed_total_net(rep)
        standalone_nets[idx] = net if rep.ordered_executed_count == 1 else -1
        if rep.ordered_executed_count == 1 and (
            best_standalone_idx is None or net > best_standalone_net
        ):
            best_standalone_idx = idx
            best_standalone_net = net
        if rep.ordered_executed_count == 1 and net > best_net:
            best_net = net
            best_seq = (route,)
            best_report = rep

    required_marginal = max(1, opts.min_marginal_net)

    # Seed beam with positive standalone singletons (sorted descending by net).
    seed_indices = sorted(
        (idx for idx, net in standalone_nets.items() if net > 0),
        key=lambda idx: (-standalone_nets[idx], candidates[idx].route_id),
    )
    beam: list[tuple[tuple[int, ...], int, ComboBatchReport]] = []
    for idx in seed_indices[: opts.beam_width]:
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        rep = simulate_route_batch_reference(pools, (candidates[idx],), cl_apply_fn=cl_apply_fn)
        beam.append(((idx,), _executed_total_net(rep), rep))

    depth = 1
    while not cancelled and beam and depth < opts.max_bundle_size and evals < opts.max_evals:
        next_beam_map: dict[tuple[int, ...], tuple[int, ComboBatchReport]] = {}
        for prefix_indices, prefix_net, _ in beam:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            prefix_set = set(prefix_indices)
            prefix_pools: set[tuple[int, str]] = set()
            for p_idx in prefix_indices:
                prefix_pools.update(candidates[p_idx].pool_keys())

            for cand_idx, cand in enumerate(candidates):
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break
                if cand_idx in prefix_set:
                    continue
                if evals >= opts.max_evals:
                    break
                cand_standalone = standalone_nets.get(cand_idx, -1)
                if cand_standalone <= 0:
                    if not opts.allow_conditional_negative_standalone:
                        continue
                    shares_pool = not prefix_pools.isdisjoint(cand.pool_keys())
                    has_amortization = (
                        cand.warm_pool_discount_in_anchor > 0
                        or cand.base_tx_amortization_in_anchor > 0
                    )
                    if not (shares_pool or has_amortization):
                        continue

                new_indices = (*prefix_indices, cand_idx)
                new_seq = tuple(candidates[i] for i in new_indices)
                if not _bundle_within_limits(new_seq, opts):
                    continue
                rep = simulate_route_batch_reference(pools, new_seq, cl_apply_fn=cl_apply_fn)
                evals += 1
                if not _all_executed(rep):
                    continue
                new_net = _executed_total_net(rep)
                marginal = new_net - prefix_net
                if marginal < required_marginal:
                    continue
                prev = next_beam_map.get(new_indices)
                if prev is None or new_net > prev[0]:
                    next_beam_map[new_indices] = (new_net, rep)
                if new_net > best_net:
                    best_net = new_net
                    best_seq = new_seq
                    best_report = rep
            if cancelled or evals >= opts.max_evals:
                break

        beam = [
            (idxs, net_val, rep_val)
            for idxs, (net_val, rep_val) in sorted(
                next_beam_map.items(),
                key=lambda kv: (-kv[1][0], kv[0]),
            )[: opts.beam_width]
        ]
        depth += 1

    if best_report is None:
        empty_report = ComboBatchReport(
            ordered_outcomes=(),
            independent_outcomes=(),
            ordered_total_net_signed=0,
            independent_total_net_signed=0,
            ordered_executed_count=0,
            warm_pools_reused_total=0,
            elapsed_ns=time.monotonic_ns() - start_ns,
        )
        return MegaPackResult(
            selected_route_ids=(),
            ordered_report=empty_report,
            best_standalone_route_id=(
                None if best_standalone_idx is None else candidates[best_standalone_idx].route_id
            ),
            best_standalone_net_signed=best_standalone_net,
            incremental_net_over_best_standalone=0,
            conflict_component_count=len(components),
            evals_used=evals,
            total_hops=0,
            total_gas_limit=0,
            cancelled=cancelled,
            elapsed_ns=time.monotonic_ns() - start_ns,
        )

    return MegaPackResult(
        selected_route_ids=tuple(r.route_id for r in best_seq),
        ordered_report=best_report,
        best_standalone_route_id=(
            None if best_standalone_idx is None else candidates[best_standalone_idx].route_id
        ),
        best_standalone_net_signed=best_standalone_net,
        incremental_net_over_best_standalone=best_net - best_standalone_net,
        conflict_component_count=len(components),
        evals_used=evals,
        total_hops=sum(len(r.steps) for r in best_seq),
        total_gas_limit=sum(r.estimated_gas_limit for r in best_seq),
        cancelled=cancelled,
        elapsed_ns=time.monotonic_ns() - start_ns,
    )


def evaluate_combo_oos_metrics(
    block_nets: Sequence[int],
    standalone_nets: Sequence[int],
) -> ComboOosMetrics:
    """Compute exact integer OOS performance, drawdown, and worst-5% tail loss."""
    if not block_nets or len(block_nets) != len(standalone_nets):
        raise ValueError("block_nets and standalone_nets must be non-empty and equal length")
    checked_combo = tuple(_require_strict_int(v, "block_net") for v in block_nets)
    checked_standalone = tuple(_require_strict_int(v, "standalone_net") for v in standalone_nets)

    equity = 0
    peak = 0
    max_drawdown = 0
    for net in checked_combo:
        equity += net
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, peak - equity)

    sorted_nets = sorted(checked_combo)
    n = len(sorted_nets)
    tail_idx = max(0, (n * 5) // 100 - 1) if n >= 20 else 0
    worst_5pct_tail_loss = max(0, -sorted_nets[tail_idx])

    total_combo = sum(checked_combo)
    total_standalone = sum(checked_standalone)
    return ComboOosMetrics(
        block_count=n,
        total_combo_net=total_combo,
        total_standalone_net=total_standalone,
        incremental_gain=total_combo - total_standalone,
        max_drawdown=max_drawdown,
        worst_5pct_tail_loss=worst_5pct_tail_loss,
        positive_block_count=sum(1 for v in checked_combo if v > 0),
    )


__all__ = [
    "ClApplyFn",
    "ComboBatchReport",
    "ComboOosMetrics",
    "ComboOptimizeOptions",
    "ComboRouteInput",
    "ComboRouteOutcome",
    "ComboRouteStep",
    "MegaPackResult",
    "evaluate_combo_oos_metrics",
    "optimize_combo_routes_native",
    "optimize_megapack",
    "simulate_route_batch_native",
    "simulate_route_batch_reference",
]
