import threading
import time
from collections.abc import Sequence

import pytest

from oasis_agent import execution, fastpath
from oasis_agent.execution import (
    ArbiterLane,
    ArbiterPolicy,
    ReservationStatus,
    UnifiedCandidateArbiter,
)
from oasis_agent.fastpath import (
    BASE_CHAIN_ID,
    DEFAULT_BASE_USDC_ADDRESS,
    DEFAULT_BASE_WETH_ADDRESS,
    ComboRouteInput,
    ComboRouteStep,
    CycleCandidate,
    CycleHop,
    MarketStateSnapshot,
    MevPipelineConfig,
    MevShadowPipeline,
    NumerairePriceBook,
    NumeraireRate,
    PoolKind,
    PoolNode,
    ShadowBundleIntent,
    default_ev_capped_priority_fee,
)
from oasis_agent.fastpath.combo_optimizer import optimize_megapack as real_optimize_megapack

EXECUTOR = "0x1111111111111111111111111111111111111111"
EXECUTOR_CODE_HASH = "0x" + "ab" * 32
FAST_ACCOUNT = "0x2222222222222222222222222222222222222222"
SLOW_ACCOUNT = "0x3333333333333333333333333333333333333333"

USDC = DEFAULT_BASE_USDC_ADDRESS
WETH = DEFAULT_BASE_WETH_ADDRESS
DAI = "0x50c5725949a6f0c72e6c4a641f24049a917db0cb"

POOL_1 = "0x0000000000000000000000000000000000000101"
POOL_2 = "0x0000000000000000000000000000000000000102"
POOL_3 = "0x0000000000000000000000000000000000000103"
POOL_4 = "0x0000000000000000000000000000000000000104"


def _make_config(
    *,
    fast_budget_ms: int = 200,
    slow_budget_ms: int = 2_000,
    validity_block_horizon: int = 1,
    fast_account: str = FAST_ACCOUNT,
    slow_account: str = SLOW_ACCOUNT,
) -> MevPipelineConfig:
    return MevPipelineConfig(
        chain_id=BASE_CHAIN_ID,
        executor_address=EXECUTOR,
        executor_code_hash=EXECUTOR_CODE_HASH,
        fast_account=fast_account,
        slow_account=slow_account,
        fast_budget_ms=fast_budget_ms,
        slow_budget_ms=slow_budget_ms,
        validity_block_horizon=validity_block_horizon,
    )


def _v2_pool(
    pool_id: str,
    token0: str,
    token1: str,
    reserve0: int,
    reserve1: int,
    *,
    fee_pips: int = 0,
    block_number: int = 100,
) -> PoolNode:
    return PoolNode(
        chain_id=BASE_CHAIN_ID,
        pool_id=pool_id,
        kind=PoolKind.V2,
        token0=token0,
        token1=token1,
        decimals0=6 if token0 == USDC else 18,
        decimals1=6 if token1 == USDC else 18,
        fee_pips=fee_pips,
        block_number=block_number,
        reserve0=reserve0,
        reserve1=reserve1,
    )


def _make_price_book(
    block_number: int = 100,
    timestamp_ms: int = 1_700_000_000_000,
) -> NumerairePriceBook:
    # 1 USDC (1e6 raw) = 1_000_000 USD_MICROS -> 1:1 raw
    usdc_rate = NumeraireRate(
        chain_id=BASE_CHAIN_ID,
        token=USDC,
        decimals=6,
        rate_numerator=1,
        rate_denominator=1,
        source="fixture",
        block_number=block_number,
        timestamp_ms=timestamp_ms,
        max_staleness_ms=60_000,
    )
    # 1 WETH (1e18 wei) = 2000 USD = 2_000_000_000 USD_MICROS -> 2_000 / 10**12
    weth_rate = NumeraireRate(
        chain_id=BASE_CHAIN_ID,
        token=WETH,
        decimals=18,
        rate_numerator=2_000,
        rate_denominator=10**12,
        source="fixture",
        block_number=block_number,
        timestamp_ms=timestamp_ms,
        max_staleness_ms=60_000,
    )
    return NumerairePriceBook((usdc_rate, weth_rate))


def _make_snapshot(
    epoch_id: int,
    block_number: int,
    pools: tuple[PoolNode, ...],
    timestamp_ms: int = 1_700_000_000_000,
) -> MarketStateSnapshot:
    return MarketStateSnapshot(
        chain_id=BASE_CHAIN_ID,
        block_number=block_number,
        block_hash="0x" + f"{block_number:064x}",
        parent_hash="0x" + f"{block_number - 1:064x}",
        timestamp_ms=timestamp_ms,
        observed_ns=time.monotonic_ns(),
        epoch_id=epoch_id,
        pools=pools,
        changed_pools=tuple(p.pool_id for p in pools),
        base_fee_per_gas=1_000_000,
        l1_fee_wei=100_000,
    )


def _make_2hop_candidate(
    pool_a: str,
    pool_b: str,
    *,
    amount_in: int,
    amount_out: int,
    gas_cost: int = 0,
    l1_fee: int = 0,
) -> CycleCandidate:
    hops = (
        CycleHop(
            pool_id=pool_a,
            kind=PoolKind.V2,
            token_in=USDC,
            token_out=WETH,
            amount_in=amount_in,
            amount_out=amount_in * 2,
        ),
        CycleHop(
            pool_id=pool_b,
            kind=PoolKind.V2,
            token_in=WETH,
            token_out=USDC,
            amount_in=amount_in * 2,
            amount_out=amount_out,
        ),
    )
    return CycleCandidate(
        chain_id=BASE_CHAIN_ID,
        base_token=USDC,
        hops=hops,
        optimal_amount_in=amount_in,
        amount_out=amount_out,
        gas_cost_in_base=gas_cost,
        l1_fee_in_base=l1_fee,
        net_profit=(amount_out - amount_in) - (gas_cost + l1_fee),
    )


def _make_route(
    route_id: str,
    steps: tuple[tuple[str, str], ...],
    amount_in: int,
    *,
    gas_cost: int = 0,
    warm_discount: int = 0,
    base_tx_amort: int = 0,
) -> ComboRouteInput:
    return ComboRouteInput(
        route_id=route_id,
        anchor_token=USDC,
        steps=tuple(
            ComboRouteStep(chain_id=BASE_CHAIN_ID, pool_id=pid, token_in=tin) for pid, tin in steps
        ),
        amount_in=amount_in,
        gas_cost_in_anchor=gas_cost,
        failure_cost_in_anchor=0,
        min_net_in_anchor=1,
        warm_pool_discount_in_anchor=warm_discount,
        base_tx_amortization_in_anchor=base_tx_amort,
        estimated_gas_limit=220_000,
    )


def _assert_valid_shadow_intent(intent: ShadowBundleIntent, *, horizon: int) -> None:
    assert intent.execution_eligible is False
    assert intent.release_permitted is False
    assert intent.validity_block_max == intent.block_number + horizon
    assert len(intent.calldata_sha256) == 64
    int(intent.calldata_sha256, 16)
    assert len(intent.intent_hash) == 64
    int(intent.intent_hash, 16)
    assert intent.ev_usd_micros > 0
    assert intent.priority_fee_per_gas_wei >= 0


def _wait_until(predicate, timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_package_exports_are_wired() -> None:
    for name in (
        "NumerairePriceBook",
        "OpportunityLifecycleModel",
        "build_conflict_graph",
        "DualPathArbitrageEngine",
        "optimize_megapack",
        "optimize_combo_routes_native",
        "MevShadowPipeline",
        "MevPipelineConfig",
        "ShadowBundleIntent",
        "MevPipelineBlockSummary",
        "default_ev_capped_priority_fee",
    ):
        assert hasattr(fastpath, name), f"missing fastpath export: {name}"
        assert name in fastpath.__all__

    for name in (
        "ExecutionStateMachine",
        "UnifiedCandidateArbiter",
        "ArbiterCandidate",
        "ArbiterLane",
        "ArbiterPolicy",
        "BatchCycleIntent",
        "BaseValidityPredicate",
        "CycleSpec",
        "SwapLegSpec",
        "encode_execute_batch_calldata",
    ):
        assert hasattr(execution, name), f"missing execution export: {name}"
        assert name in execution.__all__


def test_default_ev_capped_priority_fee_and_disjoint_accounts() -> None:
    weth_rate = NumeraireRate(
        chain_id=BASE_CHAIN_ID,
        token=WETH,
        decimals=18,
        rate_numerator=2_000,
        rate_denominator=10**12,
        source="fixture",
        block_number=100,
        timestamp_ms=1_700_000_000_000,
        max_staleness_ms=60_000,
    )
    assert default_ev_capped_priority_fee(0, 200_000, 1_000_000, gas_token_rate=weth_rate) == 0
    assert default_ev_capped_priority_fee(-5, 200_000, 1_000_000, gas_token_rate=weth_rate) == 0
    # 1 USD_MICROS = 5e8 wei -> over 500_000 gas = 1000 wei/gas cap (< default 1_000_000)
    capped = default_ev_capped_priority_fee(1, 500_000, 1_000_000, gas_token_rate=weth_rate)
    assert capped == 1_000
    # Large EV -> clamped at default_priority_fee_wei
    high_ev = default_ev_capped_priority_fee(
        10_000_000, 200_000, 1_000_000, gas_token_rate=weth_rate
    )
    assert high_ev == 1_000_000

    with pytest.raises(ValueError, match="disjoint"):
        MevShadowPipeline(_make_config(fast_account=FAST_ACCOUNT, slow_account=FAST_ACCOUNT))


def test_multi_block_fast_isolation_slow_megapack_promotion_and_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two lucrative pairs sharing POOL_1 so a 2-cycle mega-pack promotes over single fast cycle.
    pools = (
        _v2_pool(POOL_1, USDC, WETH, 1_000_000, 2_000_000, fee_pips=0),
        _v2_pool(POOL_2, USDC, WETH, 2_000_000, 1_000_000, fee_pips=0),
        _v2_pool(POOL_3, USDC, WETH, 2_500_000, 1_000_000, fee_pips=0),
        _v2_pool(POOL_4, USDC, DAI, 1_000_000, 1_000_000, fee_pips=0),
    )
    price_book = _make_price_book()

    # Fast candidate uses POOL_1 + POOL_2 for moderate profit (50_000 raw = $0.05).
    fast_cand = _make_2hop_candidate(
        POOL_1,
        POOL_2,
        amount_in=100_000,
        amount_out=150_000,
    )
    # Slow routes form a profitable 2-cycle mega-pack touching POOL_1 (conflicts with fast_cand!).
    slow_r1 = _make_route("r1", ((POOL_1, USDC), (POOL_2, WETH)), amount_in=200_000)
    slow_r2 = _make_route("r2", ((POOL_1, USDC), (POOL_3, WETH)), amount_in=200_000)

    # Gate epoch 1 slow worker to prove fast lane returns immediately & epoch 2 cancels epoch 1.
    epoch1_started = threading.Event()
    epoch1_release = threading.Event()
    call_count = 0

    def gated_optimize_megapack(
        p: Sequence[PoolNode],
        candidates: Sequence[ComboRouteInput],
        options,
        *,
        cancel_event: threading.Event | None = None,
        cl_apply_fn=None,
    ):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            epoch1_started.set()
            # Cooperatively wait until cancelled or released.
            while not epoch1_release.is_set():
                if cancel_event is not None and cancel_event.is_set():
                    break
                time.sleep(0.005)
        return real_optimize_megapack(
            p,
            candidates,
            options,
            cancel_event=cancel_event,
            cl_apply_fn=cl_apply_fn,
        )

    monkeypatch.setattr(
        "oasis_agent.fastpath.mev_pipeline.optimize_megapack",
        gated_optimize_megapack,
    )

    arbiter = UnifiedCandidateArbiter(
        policy=ArbiterPolicy(
            global_cap_usd_micros=500_000_000,
            fast_lane_cap_usd_micros=250_000_000,
            slow_lane_cap_usd_micros=250_000_000,
            min_ev_improvement_usd_micros=1,
            enforce_disjoint_lane_accounts=True,
        )
    )
    horizon = 2
    config = _make_config(validity_block_horizon=horizon)

    with MevShadowPipeline(config, arbiter=arbiter) as pipeline:
        # Epoch 1: fast lane returns immediately while slow worker is gated.
        snap1 = _make_snapshot(epoch_id=1, block_number=100, pools=pools)
        t0 = time.monotonic()
        summary1 = pipeline.process_snapshot(
            snap1,
            price_book=price_book,
            fast_candidates=(fast_cand,),
            slow_routes=(slow_r1, slow_r2),
            survival_ppm=900_000,
            revert_cost_usd_micros=1_000,
        )
        fast_wall_s = time.monotonic() - t0
        assert fast_wall_s < 0.2
        assert summary1.execution_eligible is False
        assert summary1.epoch_id == 1
        assert summary1.block_number == 100
        assert summary1.conflict_component_count == 1
        assert len(summary1.fast_intents) == 1
        fast_intent_e1 = summary1.fast_intents[0]
        assert fast_intent_e1.lane == ArbiterLane.FAST
        _assert_valid_shadow_intent(fast_intent_e1, horizon=horizon)

        # Wait until epoch 1 slow worker enters optimizer, then advance to epoch 2 to cancel it.
        assert epoch1_started.wait(timeout=2.0)

        snap2 = _make_snapshot(epoch_id=2, block_number=101, pools=pools)
        fast_cand_e2 = _make_2hop_candidate(
            POOL_1,
            POOL_2,
            amount_in=100_000,
            amount_out=160_000,
        )
        summary2 = pipeline.process_snapshot(
            snap2,
            price_book=price_book,
            fast_candidates=(fast_cand_e2,),
            slow_routes=(slow_r1, slow_r2),
            survival_ppm=900_000,
            revert_cost_usd_micros=1_000,
        )
        assert len(summary2.fast_intents) == 1
        fast_intent_e2 = summary2.fast_intents[0]
        _assert_valid_shadow_intent(fast_intent_e2, horizon=horizon)
        # Release gate in case anything still waits.
        epoch1_release.set()

        # Wait for epoch 2 slow combo to finish and promote over epoch 2 fast lane.
        assert _wait_until(lambda: pipeline.telemetry().slow_completed >= 1, timeout_s=2.0)
        assert _wait_until(lambda: pipeline.telemetry().slow_cancelled_stale >= 1, timeout_s=2.0)

        intents = pipeline.accepted_intents()
        e1_slow = [i for i in intents if i.epoch_id == 1 and i.lane == ArbiterLane.SLOW]
        e2_slow = [i for i in intents if i.epoch_id == 2 and i.lane == ArbiterLane.SLOW]
        assert e1_slow == []
        assert len(e2_slow) == 1

        slow_combo = e2_slow[0]
        _assert_valid_shadow_intent(slow_combo, horizon=horizon)
        assert len(slow_combo.route_ids) == 2
        assert slow_combo.ev_usd_micros > fast_intent_e2.ev_usd_micros

        for intent in intents:
            _assert_valid_shadow_intent(intent, horizon=horizon)

        metrics = pipeline.arbiter_metrics()
        telemetry = pipeline.telemetry()
        assert telemetry.slow_promoted_over_fast == 1
        assert metrics.fast_superseded_by_slow == 1
        assert metrics.duplicate_bids_prevented == 0
        assert arbiter.get_status(fast_intent_e2.candidate_id) == ReservationStatus.SUPERSEDED
        assert arbiter.get_status(slow_combo.candidate_id) == ReservationStatus.RESERVED


def test_fail_closed_on_unknown_pool_and_bad_bid_fn() -> None:
    pools = (_v2_pool(POOL_1, USDC, WETH, 1_000_000, 2_000_000),)
    price_book = _make_price_book()
    snap = _make_snapshot(epoch_id=1, block_number=100, pools=pools)
    bad_cand = _make_2hop_candidate(POOL_1, POOL_2, amount_in=10_000, amount_out=20_000)

    with MevShadowPipeline(_make_config()) as pipeline:
        with pytest.raises(ValueError, match="unknown pool"):
            pipeline.process_snapshot(
                snap,
                price_book=price_book,
                fast_candidates=(bad_cand,),
                survival_ppm=900_000,
                revert_cost_usd_micros=0,
            )
        assert pipeline.accepted_intents() == ()
        assert pipeline.arbiter_metrics().accepted_count == 0

    pools2 = (
        _v2_pool(POOL_1, USDC, WETH, 1_000_000, 2_000_000),
        _v2_pool(POOL_2, USDC, WETH, 2_000_000, 1_000_000),
    )
    snap2 = _make_snapshot(epoch_id=1, block_number=100, pools=pools2)
    good_cand = _make_2hop_candidate(POOL_1, POOL_2, amount_in=10_000, amount_out=20_000)

    with MevShadowPipeline(
        _make_config(),
        bid_fn=lambda _ev, _gas, _default: -1,
    ) as pipeline_bad_bid:
        with pytest.raises(ValueError, match="bid_fn result"):
            pipeline_bad_bid.process_snapshot(
                snap2,
                price_book=price_book,
                fast_candidates=(good_cand,),
                survival_ppm=900_000,
                revert_cost_usd_micros=0,
            )
        assert pipeline_bad_bid.accepted_intents() == ()
