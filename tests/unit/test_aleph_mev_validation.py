"""Offline unit tests for scripts/run_aleph_mev_validation.py."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest
from eth_abi.abi import decode

from oasis_agent.execution.batch_bundle import (
    EXECUTE_BATCH_SELECTOR,
    EXECUTE_BATCH_TYPE,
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
    ArbiterPolicy,
    UnifiedCandidateArbiter,
)
from oasis_agent.fastpath.base_log_state import BASE_CHAIN_ID
from oasis_agent.fastpath.pool_graph import CycleCandidate, CycleHop, PoolKind, PoolNode
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts.run_aleph_mev_validation import (
    _AsyncHttpLaneWorker,
    _AuditJob,
    _encode_shadow_intent,
    _FeeJob,
    _FeeSnapshot,
    _LedgerLane,
    _ShadowObservingArbiter,
    build_live_shadow_policies,
    run_hardware_stress,
)


def test_build_live_shadow_policies_bounds_free_budget() -> None:
    policies = build_live_shadow_policies(300)
    by_source = {p.source: p for p in policies}
    assert by_source["ws"].max_requests == 4
    assert by_source["seed"].max_requests == 10
    assert by_source["fee"].max_requests == 300 // 8 + 4
    assert by_source["audit"].max_requests == (300 // 32 + 2) * 3
    for name in ("seed", "fee", "audit"):
        assert by_source[name].min_interval_ms == 250


def test_build_live_shadow_policies_rejects_invalid_heads() -> None:
    with pytest.raises(ValueError, match="positive integer"):
        build_live_shadow_policies(0)
    with pytest.raises(ValueError, match="positive integer"):
        build_live_shadow_policies(-5)


def test_run_hardware_stress_offline_parity_and_schema(tmp_path: Path) -> None:
    out_dir = tmp_path / "aleph_stress"
    summary = run_hardware_stress(out_dir=out_dir, blocks=20, iterations=5)
    assert summary["schema"] == "oasis.aleph-mev-validation.v1"
    assert summary["mode"] == "hardware_stress"
    assert summary["execution_eligible"] is False
    assert summary["release_permitted"] is False
    assert summary["usd"] == 0
    assert summary["ffi_benchmark"]["resident_batch_zero_wei_parity"] is True
    assert summary["ffi_benchmark"]["combo_zero_wei_parity"] is True
    assert summary["dual_path_isolation_stress"]["unpinned"]["blocks"] == 20
    assert summary["dual_path_isolation_stress"]["pinned_core_0"]["blocks"] == 20
    assert (out_dir / "summary.json").is_file()


def test_encode_shadow_intent_uses_validity_field() -> None:
    tok_a = "0x" + "00" * 19 + "0a"
    tok_b = "0x" + "00" * 19 + "0b"
    p1 = "0x" + "00" * 18 + "0101"
    p2 = "0x" + "00" * 18 + "0102"
    pools = {
        p1: PoolNode(
            BASE_CHAIN_ID, p1, PoolKind.V2, tok_a, tok_b, 18, 18, 3000, reserve0=100, reserve1=100
        ),
        p2: PoolNode(
            BASE_CHAIN_ID, p2, PoolKind.V2, tok_b, tok_a, 18, 18, 3000, reserve0=100, reserve1=100
        ),
    }
    cand = CycleCandidate(
        chain_id=BASE_CHAIN_ID,
        base_token=tok_a,
        hops=(
            CycleHop(p1, PoolKind.V2, tok_a, tok_b, 10, 11),
            CycleHop(p2, PoolKind.V2, tok_b, tok_a, 11, 12),
        ),
        optimal_amount_in=10,
        amount_out=12,
        gas_cost_in_base=1,
        l1_fee_in_base=0,
        net_profit=1,
    )
    digest = _encode_shadow_intent(
        cand=cand,
        pools_by_id=pools,
        block_number=73_846_627,
        timestamp_ms=1_798_000_000_000,
        nonce=1,
    )
    assert len(digest) == 64
    assert all(ch in "0123456789abcdef" for ch in digest)


def test_async_http_worker_coalesces_fee_jobs_and_publishes_atomically() -> None:
    started = threading.Event()
    release = threading.Event()
    seen_heights: list[int] = []
    seen_lock = threading.Lock()

    def fee_fn(job: _FeeJob) -> _FeeSnapshot:
        with seen_lock:
            seen_heights.append(job.height)
        if job.height == 100:
            started.set()
            assert release.wait(timeout=2.0)
        return _FeeSnapshot(
            block_height=job.height,
            block_hash=job.block_hash,
            pool_fees={"0xpool": job.height},
            l1_fee_wei=job.height * 10,
            base_fee_per_gas=job.base_fee_per_gas,
        )

    def audit_fn(job: _AuditJob) -> dict[str, Any]:
        return {"height": job.height, "block_hash": job.block_hash, "pools": 0, "mismatched": []}

    worker = _AsyncHttpLaneWorker(fee_fn=fee_fn, audit_fn=audit_fn, max_queue_size=4)
    try:
        t0 = time.monotonic()
        assert worker.submit_fee(100, "0x" + "01" * 32, 1_000) is True
        assert started.wait(timeout=2.0)
        # Queue bursts while height 100 is still blocked inside HTTP call.
        assert worker.submit_fee(108, "0x" + "02" * 32, 2_000) is True
        assert worker.submit_fee(116, "0x" + "03" * 32, 3_000) is True
        assert worker.submit_fee(124, "0x" + "04" * 32, 4_000) is True
        submit_elapsed = time.monotonic() - t0
        assert submit_elapsed < 0.25
        # Snapshot is not yet populated while first refresh is in flight.
        assert worker.latest_fee_snapshot() is None

        release.set()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            snap = worker.latest_fee_snapshot()
            if snap is not None and snap.block_height == 124:
                break
            time.sleep(0.01)

        snap = worker.latest_fee_snapshot()
        assert snap is not None
        assert snap.block_height == 124
        assert snap.pool_fees == {"0xpool": 124}
        assert snap.l1_fee_wei == 1_240
        assert snap.base_fee_per_gas == 4_000
        stats = worker.stats()
        assert stats["background_fee_refreshes"] == 2
        assert stats["background_fee_coalesced"] == 2
        assert stats["async_http_worker_fault"] is None
        with seen_lock:
            assert seen_heights == [100, 124]
    finally:
        worker.close(timeout=2.0)


def test_async_http_worker_propagates_fatal_error_one_shot() -> None:
    def fee_fn(_job: _FeeJob) -> _FeeSnapshot:
        raise RuntimeError("fee HTTP refusal 429")

    def audit_fn(job: _AuditJob) -> dict[str, Any]:
        return {"height": job.height, "block_hash": job.block_hash, "pools": 0, "mismatched": []}

    worker = _AsyncHttpLaneWorker(fee_fn=fee_fn, audit_fn=audit_fn, max_queue_size=4)
    try:
        assert worker.submit_fee(100, "0x" + "01" * 32, 1_000) is True
        assert worker.fatal_event.wait(timeout=2.0)
        with pytest.raises(RuntimeError, match="429"):
            worker.check_fault()
        assert worker.submit_fee(108, "0x" + "02" * 32, 1_000) is False
        assert worker.submit_audit(128, "0x" + "03" * 32, {}) is False
        stats = worker.stats()
        assert "429" in str(stats["async_http_worker_fault"])
    finally:
        worker.close(timeout=2.0)


def test_async_http_worker_propagates_audit_mismatch() -> None:
    def fee_fn(job: _FeeJob) -> _FeeSnapshot:
        return _FeeSnapshot(job.height, job.block_hash, {}, 0, job.base_fee_per_gas)

    def audit_fn(job: _AuditJob) -> dict[str, Any]:
        return {
            "height": job.height,
            "block_hash": job.block_hash,
            "pools": 2,
            "mismatched": ["0xdead"],
        }

    worker = _AsyncHttpLaneWorker(fee_fn=fee_fn, audit_fn=audit_fn, max_queue_size=4)
    try:
        assert worker.submit_audit(256, "0x" + "aa" * 32, {}) is True
        assert worker.fatal_event.wait(timeout=2.0)
        with pytest.raises(RuntimeError, match="audit mismatch at 256"):
            worker.check_fault()
        stats = worker.stats()
        assert stats["background_audit_checks"] == 1
        assert stats["audit_mismatches"] == 1
        assert len(stats["audits"]) == 1
    finally:
        worker.close(timeout=2.0)


def test_ledger_lane_serializes_sqlite_budget_reservations(tmp_path: Path) -> None:
    (tmp_path / "rpc").mkdir()
    policies = (BudgetPolicy("fee", 20, 0),)
    with RpcBudget(tmp_path / "original.sqlite3", policies):
        pass

    lock = threading.Lock()

    def handler(request: httpx.Request) -> httpx.Response:
        req = json.loads(request.content)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": req["id"], "result": "0x1"})

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        lane = _LedgerLane(tmp_path, "fee", policies, client, ledger_lock=lock)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: lane.call("eth_blockNumber", []), range(8)))

    assert results == ["0x1"] * 8
    with RpcBudget(tmp_path / "original.sqlite3", policies, read_only=True) as budget:
        assert budget.counts()["fee"] == 8


def test_shadow_observing_arbiter_tracks_dual_lane_intents() -> None:
    tok_a = "0x" + "00" * 19 + "0a"
    tok_b = "0x" + "00" * 19 + "0b"
    p1 = "0x" + "00" * 18 + "0101"
    p2 = "0x" + "00" * 18 + "0102"
    cycle = CycleSpec(
        initial_amount=100,
        legs=(
            SwapLegSpec(p1, tok_a, tok_b, True, 0, 30),
            SwapLegSpec(p2, tok_b, tok_a, False, 0, 30),
        ),
    )
    arbiter = UnifiedCandidateArbiter(
        ArbiterPolicy(
            global_cap_usd_micros=500_000_000,
            fast_lane_cap_usd_micros=250_000_000,
            slow_lane_cap_usd_micros=250_000_000,
        )
    )
    observer = _ShadowObservingArbiter(arbiter)
    observer.register_pending(
        "slow-1",
        cycles=(cycle,),
        profit_token=tok_a,
        min_net_profit=5,
        block_number=1000,
        timestamp_ms=1_800_000_000_000,
    )
    cand = ArbiterCandidate(
        candidate_id="slow-1",
        lane=ArbiterLane.SLOW,
        chain_id=BASE_CHAIN_ID,
        account="0x" + "22" * 20,
        epoch_id=1,
        block_number=1000,
        block_hash="0x" + "ab" * 32,
        pools=frozenset({p1, p2}),
        route_ids=("r1",),
        anchor_token=tok_a,
        principal_base_units=100,
        capital_usd_micros=100_000,
        net_profit_usd_micros=10_000,
        ev_usd_micros=5_000,
        revert_cost_usd_micros=500,
        gas_limit=250_000,
        priority_fee_per_gas_wei=1_000_000,
    )
    dec = observer.submit_candidate(cand, current_epoch=1)
    assert dec.accepted is True
    assert observer.shadow_intents_encoded == 1
    assert len(observer.encoded_digests) == 1

    # Confirm the helper encodes valid executeBatch calldata with block_number_max = +2.
    intent = BatchCycleIntent(
        chain_id=BASE_CHAIN_ID,
        executor_address="0x" + "aa" * 20,
        executor_code_hash="0x" + "bb" * 32,
        nonce=1,
        deadline=1_800_000_012,
        profit_token=tok_a,
        min_net_profit=5,
        guard=PrecheckGuardSpec(pool="0x" + "00" * 20),
        cycles=(cycle,),
        validity=BaseValidityPredicate(block_number_max=1002),
    )
    raw, digest = encode_execute_batch_calldata(intent)
    assert raw[:4] == EXECUTE_BATCH_SELECTOR
    assert digest == observer.encoded_digests[0]
    decoded = decode([EXECUTE_BATCH_TYPE], raw[4:])
    assert decoded[0][0] == 1
    assert len(decoded[0][5]) == 1
    arbiter.close()
