"""Unified shadow MEV pipeline wiring P0-P6 and EIP-1153 batch bundle encoding.

Coordinates:
- P0 (`numeraire.py`): exact rational USD_MICROS numeraire ranking.
- P1 (`lifecycle_model.py`): integer EV scoring with conservative rounding.
- P2 (`conflict_graph.py`): shared-pool conflict graph component analysis.
- P3 (`dual_path_engine.py`): isolated fast lane + cancellable background slow lane.
- P4/P6 (`combo_optimizer.py`): native Rust or reference beam mega-pack optimizer.
- P5 (`candidate_arbiter.py`): lane-symmetric superseding & capital reservation.
- EIP-1153 (`batch_bundle.py`): code-hash-pinned `executeBatch` calldata encoding.

Zero signing, key, RPC, or broadcast authority. Every emitted intent carries
`execution_eligible=False` and `release_permitted=False`.
"""

import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import Literal, Self

from oasis_agent.execution.batch_bundle import (
    BPS_DENOMINATOR,
    MAX_CYCLES,
    MAX_LEGS_PER_CYCLE,
    MAX_TOTAL_LEGS,
    MIN_LEGS_PER_CYCLE,
    BaseValidityPredicate,
    BatchCycleIntent,
    CycleSpec,
    PrecheckGuardSpec,
    SwapLegSpec,
    encode_execute_batch_calldata,
)
from oasis_agent.execution.candidate_arbiter import (
    ArbiterCandidate,
    ArbiterLane,
    ArbiterMetrics,
    ArbitrationDecision,
    UnifiedCandidateArbiter,
)
from oasis_agent.models.common import ZERO_ADDRESS, normalize_address, normalize_hash32

from .bridge import FastpathBridge
from .combo_optimizer import (
    ComboOptimizeOptions,
    ComboRouteInput,
    ComboRouteOutcome,
    ComboRouteStep,
    optimize_combo_routes_native,
    optimize_megapack,
)
from .conflict_graph import ConflictGraphReport, ConflictNode, build_conflict_graph
from .dual_path_engine import (
    DualPathArbitrageEngine,
    DualPathConfig,
    DualPathTelemetry,
    FastPathPublishResult,
    MarketStateSnapshot,
)
from .lifecycle_model import PPM_SCALE, OpportunityLifecycleModel
from .numeraire import (
    DEFAULT_BASE_WETH_ADDRESS,
    NumerairePriceBook,
    NumeraireRate,
    NumeraireValuationError,
    ValuedCandidate,
    rank_candidates_by_numeraire,
)
from .pool_graph import CycleCandidate, CycleHop, PoolKind, PoolNode

BidFn = Callable[[int, int, int], int]
"""Callable `(ev_usd_micros, gas_limit, default_priority_fee_wei) -> priority_fee_per_gas_wei`."""


def _require_strict_int(value: object, name: str, *, low: int | None = None) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a strict int, got {type(value).__name__}")
    if low is not None and value < low:
        raise ValueError(f"{name} must be >= {low}, got {value}")
    return value


def _require_nonzero_address(value: str, name: str) -> str:
    normalized = normalize_address(value)
    if normalized == ZERO_ADDRESS:
        raise ValueError(f"{name} must be nonzero")
    return normalized


def default_ev_capped_priority_fee(
    ev_usd_micros: int,
    gas_limit: int,
    default_priority_fee_wei: int,
    *,
    gas_token_rate: NumeraireRate | None = None,
) -> int:
    """Return a non-negative integer priority fee capped by positive EV when rate is known."""
    checked_ev = _require_strict_int(ev_usd_micros, "ev_usd_micros")
    checked_gas = _require_strict_int(gas_limit, "gas_limit", low=1)
    checked_default = _require_strict_int(
        default_priority_fee_wei, "default_priority_fee_wei", low=0
    )
    if checked_ev <= 0:
        return 0
    if gas_token_rate is None:
        return checked_default
    # rate maps 1 wei -> (rate_numerator / rate_denominator) USD_MICROS
    ev_wei = (checked_ev * gas_token_rate.rate_denominator) // gas_token_rate.rate_numerator
    cap_per_gas_wei = ev_wei // checked_gas
    if cap_per_gas_wei <= 0:
        return 0
    return min(checked_default, cap_per_gas_wei)


@dataclass(frozen=True, slots=True)
class MevPipelineConfig:
    """Immutable configuration for the unified P0-P6 shadow MEV pipeline."""

    chain_id: int
    executor_address: str
    executor_code_hash: str
    fast_account: str
    slow_account: str
    fast_budget_ms: int = 40
    slow_budget_ms: int = 160
    fast_max_hops: int = 2
    slow_max_hops: int = 3
    max_bundle_size: int = 3
    max_total_hops: int = 16
    max_gas_limit: int = 3_000_000
    base_gas_fast: int = 155_000
    per_hop_gas: int = 90_000
    warm_pool_gas_discount: int = 2_500
    base_tx_amortization_gas: int = 21_000
    early_abort_gas: int = 63_092
    default_priority_fee_wei: int = 1_000_000
    deadline_horizon_s: int = 12
    validity_block_horizon: int = 1
    min_ev_usd_micros: int = 1

    def __post_init__(self) -> None:
        _require_strict_int(self.chain_id, "chain_id", low=1)
        executor_address = _require_nonzero_address(self.executor_address, "executor_address")
        executor_code_hash = normalize_hash32(self.executor_code_hash, "executor_code_hash")
        if int(executor_code_hash, 16) == 0:
            raise ValueError("executor_code_hash must be nonzero")
        fast_account = _require_nonzero_address(self.fast_account, "fast_account")
        slow_account = _require_nonzero_address(self.slow_account, "slow_account")

        _require_strict_int(self.fast_budget_ms, "fast_budget_ms", low=1)
        _require_strict_int(self.slow_budget_ms, "slow_budget_ms", low=1)
        fast_max_hops = _require_strict_int(self.fast_max_hops, "fast_max_hops", low=2)
        slow_max_hops = _require_strict_int(self.slow_max_hops, "slow_max_hops", low=2)
        if fast_max_hops > MAX_LEGS_PER_CYCLE:
            raise ValueError(f"fast_max_hops must be <= {MAX_LEGS_PER_CYCLE}")
        if slow_max_hops > MAX_LEGS_PER_CYCLE:
            raise ValueError(f"slow_max_hops must be <= {MAX_LEGS_PER_CYCLE}")
        max_bundle_size = _require_strict_int(self.max_bundle_size, "max_bundle_size", low=1)
        if max_bundle_size > MAX_CYCLES:
            raise ValueError(f"max_bundle_size must be <= {MAX_CYCLES}")
        max_total_hops = _require_strict_int(self.max_total_hops, "max_total_hops", low=1)
        if max_total_hops > MAX_TOTAL_LEGS:
            raise ValueError(f"max_total_hops must be <= {MAX_TOTAL_LEGS}")

        _require_strict_int(self.max_gas_limit, "max_gas_limit", low=1)
        _require_strict_int(self.base_gas_fast, "base_gas_fast", low=0)
        _require_strict_int(self.per_hop_gas, "per_hop_gas", low=0)
        _require_strict_int(self.warm_pool_gas_discount, "warm_pool_gas_discount", low=0)
        _require_strict_int(self.base_tx_amortization_gas, "base_tx_amortization_gas", low=0)
        _require_strict_int(self.early_abort_gas, "early_abort_gas", low=0)
        _require_strict_int(self.default_priority_fee_wei, "default_priority_fee_wei", low=0)
        _require_strict_int(self.deadline_horizon_s, "deadline_horizon_s", low=1)
        _require_strict_int(self.validity_block_horizon, "validity_block_horizon", low=1)
        _require_strict_int(self.min_ev_usd_micros, "min_ev_usd_micros", low=1)

        object.__setattr__(self, "executor_address", executor_address)
        object.__setattr__(self, "executor_code_hash", executor_code_hash)
        object.__setattr__(self, "fast_account", fast_account)
        object.__setattr__(self, "slow_account", slow_account)


@dataclass(frozen=True, slots=True)
class ShadowBundleIntent:
    """Shadow-only accepted bundle commitment with EIP-1153 calldata digest."""

    candidate_id: str
    lane: ArbiterLane
    epoch_id: int
    block_number: int
    block_hash: str
    route_ids: tuple[str, ...]
    pools: frozenset[str]
    anchor_token: str
    net_profit_usd_micros: int
    ev_usd_micros: int
    priority_fee_per_gas_wei: int
    calldata_sha256: str
    intent_hash: str
    validity_block_max: int
    execution_eligible: Literal[False] = False
    release_permitted: Literal[False] = False


@dataclass(frozen=True, slots=True)
class MevPipelineBlockSummary:
    """Immediate synchronous summary returned for each processed block snapshot."""

    epoch_id: int
    block_number: int
    block_hash: str
    fast_publish_result: FastPathPublishResult
    fast_intents: tuple[ShadowBundleIntent, ...]
    conflict_component_count: int
    execution_eligible: Literal[False] = False


@dataclass(slots=True)
class _EpochContext:
    price_book: NumerairePriceBook
    fast_candidates: tuple[CycleCandidate, ...]
    slow_candidates: tuple[CycleCandidate, ...]
    slow_routes: tuple[ComboRouteInput, ...]
    survival_ppm: int
    revert_cost_usd_micros: int
    fast_conflict_component_count: int = 0
    slow_conflict_report: ConflictGraphReport | None = None


def _build_pool_index(pools: Sequence[PoolNode]) -> dict[tuple[int, str], PoolNode]:
    index: dict[tuple[int, str], PoolNode] = {}
    for pool in pools:
        key = (pool.chain_id, pool.pool_id.lower())
        if key in index:
            raise ValueError(
                f"duplicate pool in snapshot: chain_id={pool.chain_id} pool_id={pool.pool_id}"
            )
        index[key] = pool
    return index


def _resolve_swap_leg(
    hop: CycleHop,
    *,
    chain_id: int,
    pool_index: Mapping[tuple[int, str], PoolNode],
) -> SwapLegSpec:
    pool = pool_index.get((chain_id, hop.pool_id.lower()))
    if pool is None:
        raise ValueError(f"unknown pool {hop.pool_id!r} on chain_id={chain_id}")
    token_in = hop.token_in.lower()
    token_out = hop.token_out.lower()
    t0 = pool.token0.lower()
    t1 = pool.token1.lower()
    if token_in == t0 and token_out == t1:
        zero_for_one = True
    elif token_in == t1 and token_out == t0:
        zero_for_one = False
    else:
        raise ValueError(
            f"hop tokens ({hop.token_in}->{hop.token_out}) do not match "
            f"pool {hop.pool_id} ({pool.token0}, {pool.token1})"
        )
    v2_fee_bps = 0
    if pool.kind in (PoolKind.V2, PoolKind.AERODROME_STABLE):
        v2_fee_bps = pool.fee_pips // 100
        if v2_fee_bps >= BPS_DENOMINATOR:
            raise ValueError(f"pool {hop.pool_id} fee_pips={pool.fee_pips} exceeds BPS denominator")
    return SwapLegSpec(
        pool=hop.pool_id,
        token_in=hop.token_in,
        token_out=hop.token_out,
        zero_for_one=zero_for_one,
        sqrt_price_limit_x96=0,
        v2_fee_bps=v2_fee_bps,
    )


def _build_cycle_spec(
    amount_in: int,
    hops: Sequence[CycleHop],
    *,
    chain_id: int,
    pool_index: Mapping[tuple[int, str], PoolNode],
) -> CycleSpec:
    if not MIN_LEGS_PER_CYCLE <= len(hops) <= MAX_LEGS_PER_CYCLE:
        raise ValueError(
            f"cycle hop count {len(hops)} outside [{MIN_LEGS_PER_CYCLE}, {MAX_LEGS_PER_CYCLE}]"
        )
    legs = tuple(_resolve_swap_leg(hop, chain_id=chain_id, pool_index=pool_index) for hop in hops)
    return CycleSpec(initial_amount=amount_in, legs=legs)


def _candidate_to_combo_route(
    candidate: CycleCandidate,
    route_id: str,
    config: MevPipelineConfig,
) -> ComboRouteInput:
    steps = tuple(
        ComboRouteStep(
            chain_id=candidate.chain_id,
            pool_id=hop.pool_id,
            token_in=hop.token_in,
        )
        for hop in candidate.hops
    )
    gas_limit = config.base_gas_fast + len(candidate.hops) * config.per_hop_gas
    return ComboRouteInput(
        route_id=route_id,
        anchor_token=candidate.base_token,
        steps=steps,
        amount_in=candidate.optimal_amount_in,
        gas_cost_in_anchor=candidate.gas_cost_in_base + candidate.l1_fee_in_base,
        failure_cost_in_anchor=0,
        min_net_in_anchor=1,
        warm_pool_discount_in_anchor=0,
        base_tx_amortization_in_anchor=0,
        estimated_gas_limit=gas_limit,
    )


class _ObservingArbiter:
    """Thin proxy recording accepted intents immediately upon real arbiter reservation."""

    def __init__(
        self,
        arbiter: UnifiedCandidateArbiter,
        on_decision: Callable[[ArbiterCandidate, ArbitrationDecision], None],
    ) -> None:
        self._arbiter = arbiter
        self._on_decision = on_decision

    def submit_candidate(
        self,
        candidate: ArbiterCandidate,
        *,
        current_epoch: int,
    ) -> ArbitrationDecision:
        decision = self._arbiter.submit_candidate(candidate, current_epoch=current_epoch)
        self._on_decision(candidate, decision)
        return decision


class MevShadowPipeline:
    """End-to-end shadow MEV pipeline combining P0-P6 with EIP-1153 bundle encoding."""

    def __init__(
        self,
        config: MevPipelineConfig,
        *,
        arbiter: UnifiedCandidateArbiter | None = None,
        lifecycle_model: OpportunityLifecycleModel | None = None,
        bid_fn: BidFn | None = None,
        bridge: FastpathBridge | None = None,
    ) -> None:
        if not isinstance(config, MevPipelineConfig):
            raise TypeError("config must be a MevPipelineConfig")
        self._config = config
        self._arbiter = arbiter if arbiter is not None else UnifiedCandidateArbiter()
        if (
            self._arbiter.policy.enforce_disjoint_lane_accounts
            and config.fast_account == config.slow_account
        ):
            raise ValueError(
                "fast_account and slow_account must be disjoint when arbiter enforces it"
            )
        self._lifecycle_model = (
            lifecycle_model if lifecycle_model is not None else OpportunityLifecycleModel()
        )
        self._bid_fn = bid_fn
        self._bridge = bridge

        self._lock = threading.Lock()
        self._seq_counter = 0
        self._epoch_contexts: dict[int, _EpochContext] = {}
        self._pending_intents: dict[str, ShadowBundleIntent] = {}
        self._accepted_intents: list[ShadowBundleIntent] = []

        self._observing_arbiter = _ObservingArbiter(self._arbiter, self._record_decision)
        dual_config = DualPathConfig(
            fast_budget_ms=config.fast_budget_ms,
            slow_budget_ms=config.slow_budget_ms,
            slow_max_workers=1,
            drop_stale_fast=True,
            cancel_slow_on_new_epoch=True,
        )
        self._engine = DualPathArbitrageEngine(
            fast_fn=self._run_fast_lane,
            slow_fn=self._run_slow_lane,
            arbiter=self._observing_arbiter,  # type: ignore[arg-type]
            config=dual_config,
        )

    @property
    def config(self) -> MevPipelineConfig:
        return self._config

    @property
    def arbiter(self) -> UnifiedCandidateArbiter:
        return self._arbiter

    @property
    def lifecycle_model(self) -> OpportunityLifecycleModel:
        return self._lifecycle_model

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.shutdown()

    def _next_seq(self) -> int:
        with self._lock:
            self._seq_counter += 1
            return self._seq_counter

    def _record_decision(
        self,
        candidate: ArbiterCandidate,
        decision: ArbitrationDecision,
    ) -> None:
        with self._lock:
            intent = self._pending_intents.pop(candidate.candidate_id, None)
            if decision.accepted and intent is not None:
                self._accepted_intents.append(intent)

    def _compute_priority_fee(
        self,
        *,
        ev_usd_micros: int,
        gas_limit: int,
        chain_id: int,
        price_book: NumerairePriceBook,
        as_of_ms: int,
    ) -> int:
        if self._bid_fn is not None:
            fee = self._bid_fn(ev_usd_micros, gas_limit, self._config.default_priority_fee_wei)
            return _require_strict_int(fee, "bid_fn result", low=0)
        gas_token_rate: NumeraireRate | None = None
        try:
            gas_token_rate = price_book.get_rate(
                chain_id, DEFAULT_BASE_WETH_ADDRESS, as_of_ms=as_of_ms
            )
        except NumeraireValuationError:
            gas_token_rate = None
        return default_ev_capped_priority_fee(
            ev_usd_micros,
            gas_limit,
            self._config.default_priority_fee_wei,
            gas_token_rate=gas_token_rate,
        )

    def _encode_shadow_bundle(
        self,
        *,
        candidate_id: str,
        lane: ArbiterLane,
        snapshot: MarketStateSnapshot,
        route_ids: tuple[str, ...],
        pools: frozenset[str],
        anchor_token: str,
        cycles: tuple[CycleSpec, ...],
        min_net_profit_raw: int,
        net_profit_usd_micros: int,
        ev_usd_micros: int,
        priority_fee_per_gas_wei: int,
        nonce: int,
    ) -> ShadowBundleIntent:
        deadline = (snapshot.timestamp_ms // 1000) + self._config.deadline_horizon_s
        if deadline < 1:
            deadline = self._config.deadline_horizon_s
        validity_block_max = snapshot.block_number + self._config.validity_block_horizon
        intent = BatchCycleIntent(
            chain_id=snapshot.chain_id,
            executor_address=self._config.executor_address,
            executor_code_hash=self._config.executor_code_hash,
            nonce=nonce,
            deadline=deadline,
            profit_token=anchor_token,
            min_net_profit=max(0, min_net_profit_raw),
            guard=PrecheckGuardSpec(pool=ZERO_ADDRESS, min_sqrt_price_x96=0, max_sqrt_price_x96=0),
            cycles=cycles,
            validity=BaseValidityPredicate(block_number_max=validity_block_max),
        )
        _, calldata_sha256 = encode_execute_batch_calldata(intent)
        return ShadowBundleIntent(
            candidate_id=candidate_id,
            lane=lane,
            epoch_id=snapshot.epoch_id,
            block_number=snapshot.block_number,
            block_hash=snapshot.block_hash.lower(),
            route_ids=route_ids,
            pools=pools,
            anchor_token=anchor_token.lower(),
            net_profit_usd_micros=net_profit_usd_micros,
            ev_usd_micros=ev_usd_micros,
            priority_fee_per_gas_wei=priority_fee_per_gas_wei,
            calldata_sha256=calldata_sha256,
            intent_hash=intent.intent_hash,
            validity_block_max=validity_block_max,
        )

    def _score_ev(
        self,
        *,
        net_profit_usd_micros: int,
        survival_ppm: int,
        revert_cost_usd_micros: int,
    ) -> int | None:
        breakdown = self._lifecycle_model.compute_expected_value(
            p_win_ppm=survival_ppm,
            p_revert_ppm=PPM_SCALE - survival_ppm,
            win_net_usd_micros=net_profit_usd_micros,
            revert_cost_usd_micros=revert_cost_usd_micros,
        )
        if not breakdown.estimable or breakdown.ev_usd_micros is None:
            return None
        return breakdown.ev_usd_micros

    def _run_fast_lane(
        self,
        snapshot: MarketStateSnapshot,
        cancel_event: threading.Event,
    ) -> Sequence[ArbiterCandidate]:
        with self._lock:
            ctx = self._epoch_contexts.get(snapshot.epoch_id)
        if ctx is None or cancel_event.is_set() or not ctx.fast_candidates:
            return ()

        pool_index = _build_pool_index(snapshot.pools)
        ranked = rank_candidates_by_numeraire(
            ctx.fast_candidates,
            ctx.price_book,
            as_of_ms=snapshot.timestamp_ms,
        )
        eligible: list[tuple[int, ValuedCandidate, CycleSpec, int]] = []
        conflict_nodes: list[ConflictNode] = []

        for idx, valued in enumerate(ranked):
            if cancel_event.is_set():
                return ()
            cand = valued.candidate
            if cand.chain_id != snapshot.chain_id:
                raise ValueError(
                    f"fast candidate chain_id={cand.chain_id} != "
                    f"snapshot chain_id={snapshot.chain_id}"
                )
            if len(cand.hops) > self._config.fast_max_hops:
                continue
            ev_usd_micros = self._score_ev(
                net_profit_usd_micros=valued.net_profit_usd_micros,
                survival_ppm=ctx.survival_ppm,
                revert_cost_usd_micros=ctx.revert_cost_usd_micros,
            )
            if ev_usd_micros is None:
                continue
            pool_ids = frozenset(hop.pool_id.lower() for hop in cand.hops)
            conflict_nodes.append(
                ConflictNode(
                    candidate_id=f"fast-node-e{snapshot.epoch_id}-{idx}",
                    route_key=valued.route_key,
                    anchor_token=cand.base_token,
                    pool_ids=pool_ids,
                    hop_count=len(cand.hops),
                    net_profit_usd_micros=valued.net_profit_usd_micros,
                    ev_usd_micros=ev_usd_micros,
                )
            )
            if ev_usd_micros < self._config.min_ev_usd_micros:
                continue
            gas_limit = self._config.base_gas_fast + len(cand.hops) * self._config.per_hop_gas
            if gas_limit > self._config.max_gas_limit:
                continue
            cycle = _build_cycle_spec(
                cand.optimal_amount_in,
                cand.hops,
                chain_id=snapshot.chain_id,
                pool_index=pool_index,
            )
            eligible.append((ev_usd_micros, valued, cycle, gas_limit))

        conflict_report = build_conflict_graph(conflict_nodes)
        ctx.fast_conflict_component_count = conflict_report.component_count

        eligible.sort(key=lambda item: (-item[0], item[1].route_key))
        arbiter_candidates: list[ArbiterCandidate] = []
        pending_batch: dict[str, ShadowBundleIntent] = {}

        for ev_usd_micros, valued, cycle, gas_limit in eligible:
            if cancel_event.is_set():
                return ()
            cand = valued.candidate
            seq = self._next_seq()
            candidate_id = f"fast-e{snapshot.epoch_id}-b{snapshot.block_number}-{seq}"
            anchor_token = cand.base_token.lower()
            pools = frozenset(hop.pool_id.lower() for hop in cand.hops)
            route_ids = (valued.route_key,)
            priority_fee = self._compute_priority_fee(
                ev_usd_micros=ev_usd_micros,
                gas_limit=gas_limit,
                chain_id=snapshot.chain_id,
                price_book=ctx.price_book,
                as_of_ms=snapshot.timestamp_ms,
            )
            shadow_intent = self._encode_shadow_bundle(
                candidate_id=candidate_id,
                lane=ArbiterLane.FAST,
                snapshot=snapshot,
                route_ids=route_ids,
                pools=pools,
                anchor_token=anchor_token,
                cycles=(cycle,),
                min_net_profit_raw=cand.net_profit,
                net_profit_usd_micros=valued.net_profit_usd_micros,
                ev_usd_micros=ev_usd_micros,
                priority_fee_per_gas_wei=priority_fee,
                nonce=seq,
            )
            pending_batch[candidate_id] = shadow_intent
            arbiter_candidates.append(
                ArbiterCandidate(
                    candidate_id=candidate_id,
                    lane=ArbiterLane.FAST,
                    chain_id=snapshot.chain_id,
                    account=self._config.fast_account,
                    epoch_id=snapshot.epoch_id,
                    block_number=snapshot.block_number,
                    block_hash=snapshot.block_hash,
                    pools=pools,
                    route_ids=route_ids,
                    anchor_token=anchor_token,
                    principal_base_units=cand.optimal_amount_in,
                    capital_usd_micros=valued.principal_usd_micros,
                    net_profit_usd_micros=valued.net_profit_usd_micros,
                    ev_usd_micros=ev_usd_micros,
                    revert_cost_usd_micros=ctx.revert_cost_usd_micros,
                    gas_limit=gas_limit,
                    priority_fee_per_gas_wei=priority_fee,
                )
            )

        with self._lock:
            self._pending_intents.update(pending_batch)
        return tuple(arbiter_candidates)

    def _run_slow_lane(
        self,
        snapshot: MarketStateSnapshot,
        cancel_event: threading.Event,
    ) -> Sequence[ArbiterCandidate]:
        with self._lock:
            ctx = self._epoch_contexts.get(snapshot.epoch_id)
        if ctx is None or cancel_event.is_set():
            return ()
        if not ctx.slow_candidates and not ctx.slow_routes:
            return ()

        pool_index = _build_pool_index(snapshot.pools)
        conflict_nodes: list[ConflictNode] = []
        derived_routes: list[ComboRouteInput] = []

        if ctx.slow_candidates:
            ranked = rank_candidates_by_numeraire(
                ctx.slow_candidates,
                ctx.price_book,
                as_of_ms=snapshot.timestamp_ms,
            )
            for idx, valued in enumerate(ranked):
                if cancel_event.is_set():
                    return ()
                cand = valued.candidate
                if cand.chain_id != snapshot.chain_id:
                    raise ValueError(
                        f"slow candidate chain_id={cand.chain_id} != "
                        f"snapshot chain_id={snapshot.chain_id}"
                    )
                if len(cand.hops) > self._config.slow_max_hops:
                    continue
                ev_usd_micros = self._score_ev(
                    net_profit_usd_micros=valued.net_profit_usd_micros,
                    survival_ppm=ctx.survival_ppm,
                    revert_cost_usd_micros=ctx.revert_cost_usd_micros,
                )
                if ev_usd_micros is None:
                    continue
                pool_ids = frozenset(hop.pool_id.lower() for hop in cand.hops)
                conflict_nodes.append(
                    ConflictNode(
                        candidate_id=f"slow-node-e{snapshot.epoch_id}-{idx}",
                        route_key=valued.route_key,
                        anchor_token=cand.base_token,
                        pool_ids=pool_ids,
                        hop_count=len(cand.hops),
                        net_profit_usd_micros=valued.net_profit_usd_micros,
                        ev_usd_micros=ev_usd_micros,
                    )
                )
                if not ctx.slow_routes and ev_usd_micros >= self._config.min_ev_usd_micros:
                    derived_routes.append(
                        _candidate_to_combo_route(
                            cand,
                            route_id=f"slow-r{idx}-{valued.route_key}",
                            config=self._config,
                        )
                    )

        ctx.slow_conflict_report = build_conflict_graph(conflict_nodes)
        if cancel_event.is_set():
            return ()

        routes = ctx.slow_routes or tuple(derived_routes)
        if not routes:
            return ()

        routes_by_anchor: dict[str, list[ComboRouteInput]] = {}
        for route in routes:
            routes_by_anchor.setdefault(route.anchor_token.lower(), []).append(route)

        options = ComboOptimizeOptions(
            max_bundle_size=min(self._config.max_bundle_size, MAX_CYCLES),
            beam_width=8,
            max_evals=256,
            allow_conditional_negative_standalone=True,
            min_marginal_net=1,
            max_total_hops=min(self._config.max_total_hops, MAX_TOTAL_LEGS),
            max_gas_limit=self._config.max_gas_limit,
        )

        arbiter_candidates: list[ArbiterCandidate] = []
        pending_batch: dict[str, ShadowBundleIntent] = {}

        for anchor_token in sorted(routes_by_anchor):
            if cancel_event.is_set():
                return ()
            anchor_routes = tuple(routes_by_anchor[anchor_token])
            if self._bridge is not None:
                result = optimize_combo_routes_native(
                    self._bridge,
                    snapshot.pools,
                    anchor_routes,
                    options,
                )
            else:
                result = optimize_megapack(
                    snapshot.pools,
                    anchor_routes,
                    options,
                    cancel_event=cancel_event,
                )
            if cancel_event.is_set() or result.cancelled:
                return ()

            executed: tuple[ComboRouteOutcome, ...] = tuple(
                outcome
                for outcome in result.ordered_report.ordered_outcomes
                if outcome.status == "executed"
            )
            if not executed:
                continue

            total_net_raw = sum(outcome.net_profit_signed for outcome in executed)
            total_principal_raw = sum(outcome.amount_in for outcome in executed)
            net_profit_usd_micros = ctx.price_book.value_profit_usd_micros(
                snapshot.chain_id,
                anchor_token,
                total_net_raw,
                as_of_ms=snapshot.timestamp_ms,
            )
            capital_usd_micros = ctx.price_book.value_cost_usd_micros(
                snapshot.chain_id,
                anchor_token,
                total_principal_raw,
                as_of_ms=snapshot.timestamp_ms,
            )
            ev_usd_micros = self._score_ev(
                net_profit_usd_micros=net_profit_usd_micros,
                survival_ppm=ctx.survival_ppm,
                revert_cost_usd_micros=ctx.revert_cost_usd_micros,
            )
            if ev_usd_micros is None or ev_usd_micros < self._config.min_ev_usd_micros:
                continue

            gas_limit = (
                result.total_gas_limit
                if result.total_gas_limit > 0
                else self._config.base_gas_fast + result.total_hops * self._config.per_hop_gas
            )
            if gas_limit > self._config.max_gas_limit:
                continue

            cycles = tuple(
                _build_cycle_spec(
                    outcome.amount_in,
                    outcome.hops,
                    chain_id=snapshot.chain_id,
                    pool_index=pool_index,
                )
                for outcome in executed
            )
            route_ids = tuple(outcome.route_id for outcome in executed)
            pools = frozenset(hop.pool_id.lower() for outcome in executed for hop in outcome.hops)
            priority_fee = self._compute_priority_fee(
                ev_usd_micros=ev_usd_micros,
                gas_limit=gas_limit,
                chain_id=snapshot.chain_id,
                price_book=ctx.price_book,
                as_of_ms=snapshot.timestamp_ms,
            )
            seq = self._next_seq()
            candidate_id = (
                f"slow-e{snapshot.epoch_id}-b{snapshot.block_number}-{anchor_token[-6:]}-{seq}"
            )
            shadow_intent = self._encode_shadow_bundle(
                candidate_id=candidate_id,
                lane=ArbiterLane.SLOW,
                snapshot=snapshot,
                route_ids=route_ids,
                pools=pools,
                anchor_token=anchor_token,
                cycles=cycles,
                min_net_profit_raw=total_net_raw,
                net_profit_usd_micros=net_profit_usd_micros,
                ev_usd_micros=ev_usd_micros,
                priority_fee_per_gas_wei=priority_fee,
                nonce=seq,
            )
            pending_batch[candidate_id] = shadow_intent
            arbiter_candidates.append(
                ArbiterCandidate(
                    candidate_id=candidate_id,
                    lane=ArbiterLane.SLOW,
                    chain_id=snapshot.chain_id,
                    account=self._config.slow_account,
                    epoch_id=snapshot.epoch_id,
                    block_number=snapshot.block_number,
                    block_hash=snapshot.block_hash,
                    pools=pools,
                    route_ids=route_ids,
                    anchor_token=anchor_token,
                    principal_base_units=total_principal_raw,
                    capital_usd_micros=capital_usd_micros,
                    net_profit_usd_micros=net_profit_usd_micros,
                    ev_usd_micros=ev_usd_micros,
                    revert_cost_usd_micros=ctx.revert_cost_usd_micros,
                    gas_limit=gas_limit,
                    priority_fee_per_gas_wei=priority_fee,
                    compute_elapsed_ns=result.elapsed_ns,
                )
            )

        with self._lock:
            self._pending_intents.update(pending_batch)
            # Prune superseded epoch contexts once slow work finishes.
            stale_epochs = [ep for ep in self._epoch_contexts if ep < snapshot.epoch_id]
            for ep in stale_epochs:
                self._epoch_contexts.pop(ep, None)

        arbiter_candidates.sort(key=lambda c: (-c.ev_usd_micros, c.candidate_id))
        return tuple(arbiter_candidates)

    def process_snapshot(
        self,
        snapshot: MarketStateSnapshot,
        *,
        price_book: NumerairePriceBook,
        fast_candidates: Sequence[CycleCandidate],
        slow_candidates: Sequence[CycleCandidate] = (),
        slow_routes: Sequence[ComboRouteInput] = (),
        survival_ppm: int = 500_000,
        revert_cost_usd_micros: int = 50_000,
    ) -> MevPipelineBlockSummary:
        """Process one block snapshot immediately on fast lane and enqueue slow lane."""
        if snapshot.chain_id != self._config.chain_id:
            raise ValueError(
                f"snapshot chain_id={snapshot.chain_id} != config chain_id={self._config.chain_id}"
            )
        checked_survival = _require_strict_int(survival_ppm, "survival_ppm", low=0)
        if checked_survival > PPM_SCALE:
            raise ValueError(f"survival_ppm must be in 0..{PPM_SCALE}")
        checked_revert_cost = _require_strict_int(
            revert_cost_usd_micros, "revert_cost_usd_micros", low=0
        )

        ctx = _EpochContext(
            price_book=price_book,
            fast_candidates=tuple(fast_candidates),
            slow_candidates=tuple(slow_candidates),
            slow_routes=tuple(slow_routes),
            survival_ppm=checked_survival,
            revert_cost_usd_micros=checked_revert_cost,
        )
        with self._lock:
            self._epoch_contexts[snapshot.epoch_id] = ctx

        try:
            publish_result = self._engine.publish_snapshot(snapshot)
        except Exception:
            with self._lock:
                self._epoch_contexts.pop(snapshot.epoch_id, None)
            raise

        accepted_fast_ids = {
            decision.candidate_id for decision in publish_result.fast_decisions if decision.accepted
        }
        with self._lock:
            fast_intents = tuple(
                intent
                for intent in self._accepted_intents
                if intent.candidate_id in accepted_fast_ids
            )
            # Clear un-submitted fast pending entries if fast lane dropped them on deadline.
            if publish_result.fast_dropped_deadline:
                stale_fast = [
                    cid
                    for cid, intent in self._pending_intents.items()
                    if intent.epoch_id == snapshot.epoch_id and intent.lane == ArbiterLane.FAST
                ]
                for cid in stale_fast:
                    self._pending_intents.pop(cid, None)

        return MevPipelineBlockSummary(
            epoch_id=snapshot.epoch_id,
            block_number=snapshot.block_number,
            block_hash=snapshot.block_hash.lower(),
            fast_publish_result=publish_result,
            fast_intents=fast_intents,
            conflict_component_count=ctx.fast_conflict_component_count,
        )

    def accepted_intents(self) -> tuple[ShadowBundleIntent, ...]:
        """Return immutable snapshot of all accepted shadow bundle intents (fast and slow)."""
        with self._lock:
            return tuple(self._accepted_intents)

    def telemetry(self) -> DualPathTelemetry:
        """Return dual-path latency and promotion telemetry."""
        return self._engine.telemetry()

    def arbiter_metrics(self) -> ArbiterMetrics:
        """Return P5 arbiter accounting and conflict prevention telemetry."""
        return self._arbiter.metrics()

    def shutdown(self, timeout_s: float = 2.0) -> None:
        """Cooperatively cancel background slow lane and join worker threads."""
        self._engine.shutdown(timeout_s=timeout_s)
        with self._lock:
            self._epoch_contexts.clear()
            self._pending_intents.clear()


__all__ = [
    "BidFn",
    "MevPipelineBlockSummary",
    "MevPipelineConfig",
    "MevShadowPipeline",
    "ShadowBundleIntent",
    "default_ev_capped_priority_fee",
]
