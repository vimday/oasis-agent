"""Fast/slow dual-path arbitrage orchestration engine (P3).

Isolates the latency-sensitive fast path from slower deep-search workers using
immutable epoch snapshots, a 1-slot drop-oldest mailbox, cooperative cancellation
tokens, strict integer nanosecond deadline enforcement, and symmetric submission
into `UnifiedCandidateArbiter`.

Zero signing, key, RPC, or broadcast authority.
"""

import os
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import Literal, Self

from oasis_agent.execution.candidate_arbiter import (
    ArbiterCandidate,
    ArbiterLane,
    ArbitrationDecision,
    ArbitrationDecisionKind,
    UnifiedCandidateArbiter,
)

from .pool_graph import PoolNode

_NS_PER_MS = 1_000_000


def _require_strict_int(value: object, name: str, *, non_negative: bool = False) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a strict int, got {type(value).__name__}")
    if non_negative and value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def _nearest_rank_percentile_ns(samples: Sequence[int], percentile: int) -> int:
    if not samples:
        return 0
    ordered = sorted(samples)
    idx = (len(ordered) * percentile + 99) // 100 - 1
    clamped = max(0, min(idx, len(ordered) - 1))
    return ordered[clamped]


def pin_current_thread_cpu(core_id: int) -> bool:
    """Best-effort pin current thread to a CPU core; returns False if unsupported."""
    checked_core = _require_strict_int(core_id, "core_id", non_negative=True)
    setter = getattr(os, "sched_setaffinity", None)
    if setter is None:
        return False
    try:
        setter(0, {checked_core})
    except OSError, ValueError:
        return False
    return True


@dataclass(frozen=True, slots=True)
class MarketStateSnapshot:
    """Immutable block-bound snapshot published atomically to both lanes."""

    chain_id: int
    block_number: int
    block_hash: str
    parent_hash: str
    timestamp_ms: int
    observed_ns: int
    epoch_id: int
    pools: tuple[PoolNode, ...]
    changed_pools: tuple[str, ...]
    base_fee_per_gas: int
    l1_fee_wei: int

    def __post_init__(self) -> None:
        chain_id = _require_strict_int(self.chain_id, "chain_id", non_negative=True)
        if chain_id <= 0:
            raise ValueError("chain_id must be positive")
        _require_strict_int(self.block_number, "block_number", non_negative=True)
        if not isinstance(self.block_hash, str) or not self.block_hash.strip():
            raise ValueError("block_hash must be non-empty")
        if not isinstance(self.parent_hash, str) or not self.parent_hash.strip():
            raise ValueError("parent_hash must be non-empty")
        _require_strict_int(self.timestamp_ms, "timestamp_ms", non_negative=True)
        _require_strict_int(self.observed_ns, "observed_ns", non_negative=True)
        _require_strict_int(self.epoch_id, "epoch_id", non_negative=True)
        _require_strict_int(self.base_fee_per_gas, "base_fee_per_gas", non_negative=True)
        _require_strict_int(self.l1_fee_wei, "l1_fee_wei", non_negative=True)


@dataclass(frozen=True, slots=True)
class DualPathConfig:
    """Budgets, concurrency limits, and staleness policy for dual-path execution."""

    fast_budget_ms: int = 40
    slow_budget_ms: int = 160
    slow_max_workers: int = 2
    pin_fast_cpu_core: int | None = None
    drop_stale_fast: bool = True
    cancel_slow_on_new_epoch: bool = True

    def __post_init__(self) -> None:
        fast_ms = _require_strict_int(self.fast_budget_ms, "fast_budget_ms", non_negative=True)
        slow_ms = _require_strict_int(self.slow_budget_ms, "slow_budget_ms", non_negative=True)
        workers = _require_strict_int(self.slow_max_workers, "slow_max_workers", non_negative=True)
        if fast_ms <= 0 or slow_ms <= 0:
            raise ValueError("fast_budget_ms and slow_budget_ms must be positive")
        if workers <= 0:
            raise ValueError("slow_max_workers must be positive")
        if self.pin_fast_cpu_core is not None:
            _require_strict_int(self.pin_fast_cpu_core, "pin_fast_cpu_core", non_negative=True)
        if type(self.drop_stale_fast) is not bool:
            raise TypeError("drop_stale_fast must be a bool")
        if type(self.cancel_slow_on_new_epoch) is not bool:
            raise TypeError("cancel_slow_on_new_epoch must be a bool")


@dataclass(frozen=True, slots=True)
class FastPathPublishResult:
    """Immediate synchronous result returned by `publish_snapshot`."""

    epoch_id: int
    fast_elapsed_ns: int
    fast_dropped_deadline: bool
    fast_decisions: tuple[ArbitrationDecision, ...]
    slow_enqueued: bool
    slow_dropped_superseded: bool
    execution_eligible: Literal[False] = False


@dataclass(frozen=True, slots=True)
class DualPathTelemetry:
    """Latency percentiles and lifecycle counters across fast and slow lanes."""

    fast_runs: int
    fast_latencies_ns: tuple[int, ...]
    fast_p50_ns: int
    fast_p95_ns: int
    fast_p99_ns: int
    fast_deadline_drops: int
    slow_submitted: int
    slow_completed: int
    slow_cancelled_stale: int
    slow_dropped_superseded: int
    slow_deadline_drops: int
    slow_promoted_over_fast: int
    missed_opportunities: int
    execution_eligible: Literal[False] = False


@dataclass(slots=True)
class _SlowWorkItem:
    snapshot: MarketStateSnapshot
    cancel_event: threading.Event


class DualPathArbitrageEngine:
    """Coordinates an isolated fast lane and a cancellable background slow lane."""

    def __init__(
        self,
        fast_fn: Callable[[MarketStateSnapshot, threading.Event], Sequence[ArbiterCandidate]],
        slow_fn: Callable[[MarketStateSnapshot, threading.Event], Sequence[ArbiterCandidate]],
        arbiter: UnifiedCandidateArbiter,
        config: DualPathConfig | None = None,
    ) -> None:
        self._fast_fn = fast_fn
        self._slow_fn = slow_fn
        self._arbiter = arbiter
        self._config = config if config is not None else DualPathConfig()

        self._cond = threading.Condition()
        self._shutdown = False
        self._current_epoch: int | None = None
        self._mailbox: _SlowWorkItem | None = None
        self._active_slow_tokens: dict[int, threading.Event] = {}
        self._fast_pinned = False

        self._fast_latencies_ns: list[int] = []
        self._fast_runs = 0
        self._fast_deadline_drops = 0
        self._slow_submitted = 0
        self._slow_completed = 0
        self._slow_cancelled_stale = 0
        self._slow_dropped_superseded = 0
        self._slow_deadline_drops = 0
        self._slow_promoted_over_fast = 0
        self._missed_opportunities = 0

        self._workers: list[threading.Thread] = []
        for idx in range(self._config.slow_max_workers):
            thread = threading.Thread(
                target=self._slow_worker_loop,
                name=f"oasis-slow-worker-{idx}",
                daemon=True,
            )
            self._workers.append(thread)
            thread.start()

    @property
    def config(self) -> DualPathConfig:
        return self._config

    @property
    def current_epoch(self) -> int | None:
        with self._cond:
            return self._current_epoch

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.shutdown()

    def publish_snapshot(self, snapshot: MarketStateSnapshot) -> FastPathPublishResult:
        """Publish a newer epoch snapshot, run fast lane immediately, and queue slow lane."""
        with self._cond:
            if self._shutdown:
                raise RuntimeError("DualPathArbitrageEngine is shut down")
            if self._current_epoch is not None and snapshot.epoch_id <= self._current_epoch:
                raise ValueError(
                    f"epoch_id must strictly increase: {snapshot.epoch_id} <= {self._current_epoch}"
                )
            self._current_epoch = snapshot.epoch_id
            if self._config.cancel_slow_on_new_epoch:
                for token in self._active_slow_tokens.values():
                    token.set()
                if self._mailbox is not None:
                    self._mailbox.cancel_event.set()

        if self._config.pin_fast_cpu_core is not None and not self._fast_pinned:
            pin_current_thread_cpu(self._config.pin_fast_cpu_core)
            self._fast_pinned = True

        fast_cancel = threading.Event()
        start_ns = time.monotonic_ns()
        fast_candidates = tuple(self._fast_fn(snapshot, fast_cancel))
        fast_elapsed_ns = time.monotonic_ns() - start_ns

        fast_budget_ns = self._config.fast_budget_ms * _NS_PER_MS
        dropped_deadline = False
        decisions: list[ArbitrationDecision] = []

        with self._cond:
            self._fast_runs += 1
            self._fast_latencies_ns.append(fast_elapsed_ns)
            is_stale = self._current_epoch != snapshot.epoch_id
            if self._config.drop_stale_fast and fast_elapsed_ns > fast_budget_ns:
                dropped_deadline = True
                self._fast_deadline_drops += 1
                self._missed_opportunities += len(fast_candidates)
            elif is_stale:
                self._missed_opportunities += len(fast_candidates)

        if not dropped_deadline and not is_stale:
            for candidate in fast_candidates:
                with self._cond:
                    if self._current_epoch != snapshot.epoch_id:
                        self._missed_opportunities += 1
                        continue
                    epoch_for_submit = self._current_epoch
                decision = self._arbiter.submit_candidate(candidate, current_epoch=epoch_for_submit)
                decisions.append(decision)

        slow_dropped_superseded = False
        slow_enqueued = False
        slow_token = threading.Event()
        with self._cond:
            if not self._shutdown and self._current_epoch == snapshot.epoch_id:
                if self._mailbox is not None:
                    self._mailbox.cancel_event.set()
                    self._slow_dropped_superseded += 1
                    slow_dropped_superseded = True
                self._mailbox = _SlowWorkItem(snapshot=snapshot, cancel_event=slow_token)
                self._slow_submitted += 1
                slow_enqueued = True
                self._cond.notify()

        return FastPathPublishResult(
            epoch_id=snapshot.epoch_id,
            fast_elapsed_ns=fast_elapsed_ns,
            fast_dropped_deadline=dropped_deadline,
            fast_decisions=tuple(decisions),
            slow_enqueued=slow_enqueued,
            slow_dropped_superseded=slow_dropped_superseded,
        )

    def _slow_worker_loop(self) -> None:
        slow_budget_ns = self._config.slow_budget_ms * _NS_PER_MS
        while True:
            with self._cond:
                while self._mailbox is None and not self._shutdown:
                    self._cond.wait()
                if self._shutdown:
                    return
                item = self._mailbox
                self._mailbox = None
                if item is None:
                    continue
                if item.cancel_event.is_set() or self._current_epoch != item.snapshot.epoch_id:
                    self._slow_cancelled_stale += 1
                    continue
                self._active_slow_tokens[item.snapshot.epoch_id] = item.cancel_event

            start_ns = time.monotonic_ns()
            try:
                slow_candidates = tuple(self._slow_fn(item.snapshot, item.cancel_event))
            finally:
                elapsed_ns = time.monotonic_ns() - start_ns
                with self._cond:
                    if self._active_slow_tokens.get(item.snapshot.epoch_id) is item.cancel_event:
                        del self._active_slow_tokens[item.snapshot.epoch_id]

            with self._cond:
                stale_or_cancelled = (
                    item.cancel_event.is_set()
                    or self._shutdown
                    or self._current_epoch != item.snapshot.epoch_id
                )
                if stale_or_cancelled:
                    self._slow_cancelled_stale += 1
                    if slow_candidates:
                        self._missed_opportunities += len(slow_candidates)
                    continue
                if elapsed_ns > slow_budget_ns:
                    self._slow_deadline_drops += 1
                    if slow_candidates:
                        self._missed_opportunities += len(slow_candidates)
                    continue

            promoted = 0
            for candidate in slow_candidates:
                with self._cond:
                    if (
                        item.cancel_event.is_set()
                        or self._shutdown
                        or self._current_epoch != item.snapshot.epoch_id
                    ):
                        self._missed_opportunities += 1
                        continue
                    epoch_for_submit = self._current_epoch
                decision = self._arbiter.submit_candidate(candidate, current_epoch=epoch_for_submit)
                if (
                    decision.kind == ArbitrationDecisionKind.ACCEPTED_SUPERSEDED_INCUMBENT
                    and candidate.lane == ArbiterLane.SLOW
                ):
                    promoted += 1

            with self._cond:
                self._slow_completed += 1
                self._slow_promoted_over_fast += promoted

    def shutdown(self, timeout_s: float = 2.0) -> None:
        """Cooperatively cancel in-flight slow tasks and join worker threads."""
        with self._cond:
            self._shutdown = True
            for token in self._active_slow_tokens.values():
                token.set()
            if self._mailbox is not None:
                self._mailbox.cancel_event.set()
                self._mailbox = None
            self._cond.notify_all()

        deadline = time.monotonic() + max(0.0, timeout_s)
        for thread in self._workers:
            remaining = max(0.0, deadline - time.monotonic())
            thread.join(timeout=remaining)

    def telemetry(self) -> DualPathTelemetry:
        with self._cond:
            latencies = tuple(self._fast_latencies_ns)
            return DualPathTelemetry(
                fast_runs=self._fast_runs,
                fast_latencies_ns=latencies,
                fast_p50_ns=_nearest_rank_percentile_ns(latencies, 50),
                fast_p95_ns=_nearest_rank_percentile_ns(latencies, 95),
                fast_p99_ns=_nearest_rank_percentile_ns(latencies, 99),
                fast_deadline_drops=self._fast_deadline_drops,
                slow_submitted=self._slow_submitted,
                slow_completed=self._slow_completed,
                slow_cancelled_stale=self._slow_cancelled_stale,
                slow_dropped_superseded=self._slow_dropped_superseded,
                slow_deadline_drops=self._slow_deadline_drops,
                slow_promoted_over_fast=self._slow_promoted_over_fast,
                missed_opportunities=self._missed_opportunities,
            )


__all__ = [
    "DualPathArbitrageEngine",
    "DualPathConfig",
    "DualPathTelemetry",
    "FastPathPublishResult",
    "MarketStateSnapshot",
    "pin_current_thread_cpu",
]
