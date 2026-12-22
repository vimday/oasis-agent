import threading
import time

import pytest

from oasis_agent.execution.candidate_arbiter import (
    ArbiterCandidate,
    ArbiterLane,
    ReservationStatus,
    UnifiedCandidateArbiter,
)
from oasis_agent.fastpath.dual_path_engine import (
    DualPathArbitrageEngine,
    DualPathConfig,
    MarketStateSnapshot,
    pin_current_thread_cpu,
)


def _snapshot(epoch_id: int) -> MarketStateSnapshot:
    return MarketStateSnapshot(
        chain_id=8453,
        block_number=1000 + epoch_id,
        block_hash="0x" + f"{epoch_id:064x}",
        parent_hash="0x" + f"{max(0, epoch_id - 1):064x}",
        timestamp_ms=1_700_000_000_000 + epoch_id * 2000,
        observed_ns=time.monotonic_ns(),
        epoch_id=epoch_id,
        pools=(),
        changed_pools=("0xpool1",),
        base_fee_per_gas=1_000_000,
        l1_fee_wei=500_000,
    )


def _cand(
    candidate_id: str,
    lane: ArbiterLane,
    epoch_id: int,
    ev_usd_micros: int,
) -> ArbiterCandidate:
    acct = (
        "0x1111111111111111111111111111111111111111"
        if lane == ArbiterLane.FAST
        else "0x2222222222222222222222222222222222222222"
    )
    return ArbiterCandidate(
        candidate_id=candidate_id,
        lane=lane,
        chain_id=8453,
        account=acct,
        epoch_id=epoch_id,
        block_number=1000 + epoch_id,
        block_hash="0x" + f"{epoch_id:064x}",
        pools=frozenset({"0xpool1"}),
        route_ids=(f"r-{candidate_id}",),
        anchor_token="0xusdc",
        principal_base_units=1_000_000,
        capital_usd_micros=1_000_000,
        net_profit_usd_micros=ev_usd_micros,
        ev_usd_micros=ev_usd_micros,
        revert_cost_usd_micros=1_000,
        gas_limit=200_000,
        priority_fee_per_gas_wei=1_000_000,
    )


def test_slow_path_blocking_does_not_delay_fast_path() -> None:
    arbiter = UnifiedCandidateArbiter()
    slow_started = threading.Event()
    slow_release = threading.Event()

    def fast_fn(snap: MarketStateSnapshot, _cancel: threading.Event) -> list[ArbiterCandidate]:
        return [
            _cand(
                f"fast-{snap.epoch_id}",
                ArbiterLane.FAST,
                snap.epoch_id,
                50_000 + snap.epoch_id * 5_000,
            )
        ]

    def slow_fn(snap: MarketStateSnapshot, cancel: threading.Event) -> list[ArbiterCandidate]:
        slow_started.set()
        slow_release.wait(timeout=0.5)
        if cancel.is_set():
            return []
        return [_cand(f"slow-{snap.epoch_id}", ArbiterLane.SLOW, snap.epoch_id, 60_000)]

    with DualPathArbitrageEngine(
        fast_fn,
        slow_fn,
        arbiter,
        DualPathConfig(fast_budget_ms=40, slow_budget_ms=600, slow_max_workers=1),
    ) as engine:
        t0 = time.monotonic()
        r1 = engine.publish_snapshot(_snapshot(1))
        elapsed_ms = (time.monotonic() - t0) * 1000
        assert elapsed_ms < 50
        assert r1.execution_eligible is False
        assert r1.fast_dropped_deadline is False
        assert len(r1.fast_decisions) == 1
        assert r1.fast_decisions[0].accepted is True

        assert slow_started.wait(timeout=1.0)
        # Publish epoch 2 while epoch 1 slow worker is blocked; fast path stays immediate.
        t1 = time.monotonic()
        r2 = engine.publish_snapshot(_snapshot(2))
        elapsed2_ms = (time.monotonic() - t1) * 1000
        assert elapsed2_ms < 50
        assert r2.fast_decisions[0].accepted is True
        slow_release.set()

    tel = engine.telemetry()
    assert tel.fast_runs == 2
    assert tel.execution_eligible is False
    assert tel.slow_cancelled_stale >= 1


def test_new_epoch_cancels_stale_slow_and_drops_superseded_mailbox() -> None:
    arbiter = UnifiedCandidateArbiter()
    first_started = threading.Event()
    first_cancelled = threading.Event()
    release_first = threading.Event()
    completed_epochs: list[int] = []

    def slow_fn(snap: MarketStateSnapshot, cancel: threading.Event) -> list[ArbiterCandidate]:
        if snap.epoch_id == 1:
            first_started.set()
            if cancel.wait(timeout=1.0):
                first_cancelled.set()
            release_first.wait(timeout=1.0)
            return [_cand("stale-slow", ArbiterLane.SLOW, snap.epoch_id, 999_999)]
        completed_epochs.append(snap.epoch_id)
        return []

    with DualPathArbitrageEngine(
        lambda _s, _c: (),
        slow_fn,
        arbiter,
        DualPathConfig(fast_budget_ms=40, slow_budget_ms=500, slow_max_workers=1),
    ) as engine:
        engine.publish_snapshot(_snapshot(1))
        assert first_started.wait(timeout=1.0)
        engine.publish_snapshot(_snapshot(2))
        # Epoch 3 supersedes unstarted epoch 2 in the 1-slot mailbox.
        r3 = engine.publish_snapshot(_snapshot(3))
        assert r3.slow_dropped_superseded is True
        assert first_cancelled.wait(timeout=1.0)
        release_first.set()

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and 3 not in completed_epochs:
            time.sleep(0.01)

    tel = engine.telemetry()
    assert tel.slow_dropped_superseded == 1
    assert tel.slow_cancelled_stale >= 1
    assert 2 not in completed_epochs
    assert 3 in completed_epochs
    assert tel.missed_opportunities >= 1


def test_slow_path_promotes_over_fast_path_via_arbiter() -> None:
    arbiter = UnifiedCandidateArbiter()
    slow_done = threading.Event()

    def fast_fn(snap: MarketStateSnapshot, _cancel: threading.Event) -> list[ArbiterCandidate]:
        return [_cand("f1", ArbiterLane.FAST, snap.epoch_id, 40_000)]

    def slow_fn(snap: MarketStateSnapshot, _cancel: threading.Event) -> list[ArbiterCandidate]:
        return [_cand("s1", ArbiterLane.SLOW, snap.epoch_id, 90_000)]

    with DualPathArbitrageEngine(
        fast_fn,
        slow_fn,
        arbiter,
        DualPathConfig(fast_budget_ms=40, slow_budget_ms=200, slow_max_workers=1),
    ) as engine:
        res = engine.publish_snapshot(_snapshot(1))
        assert res.fast_decisions[0].accepted is True
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if engine.telemetry().slow_completed == 1:
                slow_done.set()
                break
            time.sleep(0.005)
        assert slow_done.is_set()

    assert arbiter.get_status("f1") == ReservationStatus.SUPERSEDED
    assert arbiter.get_status("s1") == ReservationStatus.RESERVED
    tel = engine.telemetry()
    assert tel.slow_promoted_over_fast == 1
    assert tel.fast_p50_ns >= 0
    assert tel.fast_p95_ns >= tel.fast_p50_ns
    assert tel.fast_p99_ns >= tel.fast_p95_ns


def test_fast_deadline_drop_and_epoch_monotonicity_and_cpu_pin() -> None:
    arbiter = UnifiedCandidateArbiter()

    def slow_fast_fn(snap: MarketStateSnapshot, _cancel: threading.Event) -> list[ArbiterCandidate]:
        time.sleep(0.02)
        return [_cand("late-fast", ArbiterLane.FAST, snap.epoch_id, 10_000)]

    with DualPathArbitrageEngine(
        slow_fast_fn,
        lambda _s, _c: (),
        arbiter,
        DualPathConfig(fast_budget_ms=5, slow_budget_ms=200, slow_max_workers=1),
    ) as engine:
        r = engine.publish_snapshot(_snapshot(1))
        assert r.fast_dropped_deadline is True
        assert r.fast_decisions == ()
        with pytest.raises(ValueError):
            engine.publish_snapshot(_snapshot(1))

    tel = engine.telemetry()
    assert tel.fast_deadline_drops == 1
    assert tel.missed_opportunities == 1

    # Graceful no-op on macOS, bool return everywhere.
    assert isinstance(pin_current_thread_cpu(0), bool)
    with pytest.raises(TypeError):
        pin_current_thread_cpu(True)  # type: ignore[arg-type]
