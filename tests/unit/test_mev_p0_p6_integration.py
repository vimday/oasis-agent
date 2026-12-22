"""Integration and differential tests for the Oasis-Agent MEV P0-P6 upgrade."""

from __future__ import annotations

import hashlib
import threading
import time
from pathlib import Path

import pytest
from eth_abi.abi import decode
from eth_hash.auto import keccak

from oasis_agent.execution.atomic_bundle import PrecheckGuardSpec, SwapLegSpec
from oasis_agent.execution.batch_bundle import (
    EXECUTE_BATCH_SELECTOR,
    EXECUTE_BATCH_SIGNATURE,
    EXECUTE_BATCH_TYPE,
    BaseValidityPredicate,
    BatchCycleIntent,
    CycleSpec,
    StoragePredicate,
    encode_execute_batch_calldata,
)
from oasis_agent.execution.candidate_arbiter import (
    ArbiterCandidate,
    ArbiterLane,
    ArbiterPolicy,
    ArbitrationDecisionKind,
    ReservationStatus,
    UnifiedCandidateArbiter,
)
from oasis_agent.fastpath.bridge import FastpathBridge
from oasis_agent.fastpath.combo_optimizer import (
    ComboBatchReport,
    ComboOptimizeOptions,
    ComboRouteInput,
    ComboRouteStep,
    optimize_combo_routes_native,
    optimize_megapack,
    optimize_two_route_combo,
    simulate_route_batch_native,
    simulate_route_batch_reference,
)
from oasis_agent.fastpath.conflict_graph import ConflictNode, build_conflict_graph
from oasis_agent.fastpath.dual_path_engine import (
    DualPathArbitrageEngine,
    DualPathConfig,
    MarketStateSnapshot,
)
from oasis_agent.fastpath.lifecycle_model import (
    LifecycleThresholds,
    OpportunityLifecycleModel,
    OpportunitySurvivalSample,
    PoolActivityProfile,
    PoolLifecycleClass,
    SchedulingTier,
)
from oasis_agent.fastpath.numeraire import (
    BASE_CHAIN_ID,
    DEFAULT_BASE_USDC_ADDRESS,
    DEFAULT_BASE_WETH_ADDRESS,
    derive_base_weth_usdc_price_book,
    rank_candidates_by_numeraire,
)
from oasis_agent.fastpath.pool_graph import CycleCandidate, CycleHop, PoolKind, PoolNode

_TOK_A = "0x000000000000000000000000000000000000000a"
_TOK_B = "0x000000000000000000000000000000000000000b"
_TOK_C = "0x000000000000000000000000000000000000000c"
_POOL_1 = "0x0000000000000000000000000000000000000101"
_POOL_2 = "0x0000000000000000000000000000000000000102"
_POOL_3 = "0x0000000000000000000000000000000000000103"
_POOL_4 = "0x0000000000000000000000000000000000000104"
_POOL_5 = "0x0000000000000000000000000000000000000105"
_POOL_6 = "0x0000000000000000000000000000000000000106"
_POOL_EMPTY = "0x00000000000000000000000000000000000001ff"
_EXECUTOR = "0x000000000000000000000000000000000000e001"
_FAST_ACCT = "0x000000000000000000000000000000000000fa01"
_SLOW_ACCT = "0x0000000000000000000000000000000000005101"
_CODE_HASH = "0x" + "11" * 32
_BLOCK_HASH = "0x" + "ab" * 32
_PARENT_HASH = "0x" + "aa" * 32
_TX_DIGEST = "22" * 32


def _assert_batch_reports_equal(
    native: ComboBatchReport,
    ref: ComboBatchReport,
    *,
    allow_below_min_net_total_diff: bool = False,
) -> None:
    """Assert strict 0-wei parity between Rust FFI and Python reference simulation."""
    if allow_below_min_net_total_diff:
        # Rust sums executed + reverted (graph_arb.rs:1383-1416); Python sums all outcomes
        # including below_min_net (combo_optimizer.py:617-618).
        expected_ord = sum(
            o.net_profit_signed
            for o in ref.ordered_outcomes
            if o.status in ("executed", "reverted")
        )
        expected_ind = sum(
            o.net_profit_signed
            for o in ref.independent_outcomes
            if o.status in ("executed", "reverted")
        )
        assert native.ordered_total_net_signed == expected_ord
        assert native.independent_total_net_signed == expected_ind
    else:
        assert native.ordered_total_net_signed == ref.ordered_total_net_signed
        assert native.independent_total_net_signed == ref.independent_total_net_signed
    assert native.ordered_executed_count == ref.ordered_executed_count
    assert native.warm_pools_reused_total == ref.warm_pools_reused_total
    assert native.execution_eligible is False
    assert ref.execution_eligible is False
    assert len(native.ordered_outcomes) == len(ref.ordered_outcomes)
    assert len(native.independent_outcomes) == len(ref.independent_outcomes)

    for arm_name, n_list, r_list in (
        ("ordered", native.ordered_outcomes, ref.ordered_outcomes),
        ("independent", native.independent_outcomes, ref.independent_outcomes),
    ):
        for n_out, r_out in zip(n_list, r_list, strict=True):
            assert n_out.route_id == r_out.route_id, arm_name
            assert n_out.status == r_out.status, arm_name
            assert n_out.amount_in == r_out.amount_in, arm_name
            assert n_out.amount_out == r_out.amount_out, arm_name
            assert n_out.gross_profit_signed == r_out.gross_profit_signed, arm_name
            assert n_out.effective_cost == r_out.effective_cost, arm_name
            assert n_out.net_profit_signed == r_out.net_profit_signed, arm_name
            assert n_out.failure_hop == r_out.failure_hop, arm_name
            assert n_out.cold_pools_touched == r_out.cold_pools_touched, arm_name
            assert n_out.warm_pools_reused == r_out.warm_pools_reused, arm_name
            assert n_out.hops == r_out.hops, arm_name


def _v2_and_stable_pools() -> tuple[PoolNode, ...]:
    e18 = 10**18
    return (
        # Skewed V2 pair A/B: B is cheap on pool 1.
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_POOL_1,
            kind=PoolKind.V2,
            token0=_TOK_A,
            token1=_TOK_B,
            decimals0=18,
            decimals1=18,
            fee_pips=3000,
            reserve0=100 * e18,
            reserve1=150 * e18,
        ),
        # Balanced V2 pair A/B.
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_POOL_2,
            kind=PoolKind.V2,
            token0=_TOK_A,
            token1=_TOK_B,
            decimals0=18,
            decimals1=18,
            fee_pips=3000,
            reserve0=120 * e18,
            reserve1=120 * e18,
        ),
        # AerodromeStable pair B/A (different decimals 18/6 on pool 3 & 4 for testing).
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_POOL_3,
            kind=PoolKind.AERODROME_STABLE,
            token0=_TOK_B,
            token1=_TOK_C,
            decimals0=18,
            decimals1=6,
            fee_pips=400,
            reserve0=500_000 * e18,
            reserve1=510_000 * 10**6,
        ),
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_POOL_4,
            kind=PoolKind.AERODROME_STABLE,
            token0=_TOK_A,
            token1=_TOK_C,
            decimals0=18,
            decimals1=6,
            fee_pips=400,
            reserve0=500_000 * e18,
            reserve1=500_000 * 10**6,
        ),
        # Zero-liquidity V2 pair to exercise runtime revert state preservation.
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_POOL_EMPTY,
            kind=PoolKind.V2,
            token0=_TOK_A,
            token1=_TOK_B,
            decimals0=18,
            decimals1=18,
            fee_pips=3000,
            reserve0=0,
            reserve1=0,
        ),
    )


def _rescue_pools() -> tuple[PoolNode, ...]:
    """Pools where route_a shifts pool2 so reverse route_b becomes profitable conditionally."""
    e18 = 10**18
    return (
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_POOL_1,
            kind=PoolKind.V2,
            token0=_TOK_A,
            token1=_TOK_B,
            decimals0=18,
            decimals1=18,
            fee_pips=1000,
            reserve0=100 * e18,
            reserve1=160 * e18,
        ),
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_POOL_2,
            kind=PoolKind.V2,
            token0=_TOK_A,
            token1=_TOK_B,
            decimals0=18,
            decimals1=18,
            fee_pips=1000,
            reserve0=120 * e18,
            reserve1=120 * e18,
        ),
    )


def _three_pool_combo_fixture() -> tuple[tuple[PoolNode, ...], tuple[ComboRouteInput, ...]]:
    """Single connected conflict component supporting up to 3-route combos and rescue."""
    e18 = 10**18
    pools = (
        *_rescue_pools(),
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_POOL_3,
            kind=PoolKind.V2,
            token0=_TOK_A,
            token1=_TOK_B,
            decimals0=18,
            decimals1=18,
            fee_pips=1000,
            reserve0=90 * e18,
            reserve1=140 * e18,
        ),
    )
    fwd_12 = (
        ComboRouteStep(BASE_CHAIN_ID, _POOL_1, _TOK_A),
        ComboRouteStep(BASE_CHAIN_ID, _POOL_2, _TOK_B),
    )
    rev_21 = (
        ComboRouteStep(BASE_CHAIN_ID, _POOL_2, _TOK_A),
        ComboRouteStep(BASE_CHAIN_ID, _POOL_1, _TOK_B),
    )
    fwd_32 = (
        ComboRouteStep(BASE_CHAIN_ID, _POOL_3, _TOK_A),
        ComboRouteStep(BASE_CHAIN_ID, _POOL_2, _TOK_B),
    )
    routes = (
        ComboRouteInput(
            route_id="r_fwd_12_big",
            anchor_token=_TOK_A,
            steps=fwd_12,
            amount_in=18 * e18,
            gas_cost_in_anchor=10**15,
            failure_cost_in_anchor=10**14,
            min_net_in_anchor=1,
            warm_pool_discount_in_anchor=2 * 10**14,
            base_tx_amortization_in_anchor=5 * 10**14,
            estimated_gas_limit=220_000,
        ),
        ComboRouteInput(
            route_id="r_rev_21_rescue",
            anchor_token=_TOK_A,
            steps=rev_21,
            amount_in=1 * e18,
            gas_cost_in_anchor=10**15,
            failure_cost_in_anchor=10**14,
            min_net_in_anchor=1,
            warm_pool_discount_in_anchor=2 * 10**14,
            base_tx_amortization_in_anchor=5 * 10**14,
            estimated_gas_limit=180_000,
        ),
        ComboRouteInput(
            route_id="r_fwd_32_follow",
            anchor_token=_TOK_A,
            steps=fwd_32,
            amount_in=3 * e18,
            gas_cost_in_anchor=10**15,
            failure_cost_in_anchor=10**14,
            min_net_in_anchor=1,
            warm_pool_discount_in_anchor=2 * 10**14,
            base_tx_amortization_in_anchor=5 * 10**14,
            estimated_gas_limit=190_000,
        ),
    )
    return pools, routes


@pytest.fixture(scope="module")
def bridge() -> FastpathBridge:
    return FastpathBridge()


def test_native_capabilities_include_batch_and_combo(bridge: FastpathBridge) -> None:
    caps_res = bridge.eval_json({"cmd": "graph_session_capabilities"})
    caps = caps_res.get("capabilities")
    assert isinstance(caps, list)
    assert "stateful_batch_simulation" in caps
    assert "combo_route_optimization" in caps


def test_rust_vs_python_batch_simulation_zero_wei_diff(bridge: FastpathBridge) -> None:
    e18 = 10**18
    pools = _v2_and_stable_pools()
    routes = (
        # Route 1: Profitable V2 A -> B (pool 1) -> A (pool 2), warms pool1 & pool2.
        ComboRouteInput(
            route_id="r1_v2_win",
            anchor_token=_TOK_A,
            steps=(
                ComboRouteStep(BASE_CHAIN_ID, _POOL_1, _TOK_A),
                ComboRouteStep(BASE_CHAIN_ID, _POOL_2, _TOK_B),
            ),
            amount_in=2 * e18,
            gas_cost_in_anchor=5 * 10**15,
            failure_cost_in_anchor=2 * 10**15,
            min_net_in_anchor=1,
            warm_pool_discount_in_anchor=10**15,
            base_tx_amortization_in_anchor=2 * 10**15,
        ),
        # Route 2: Reverted (zero liquidity on hop 2) — must NOT mutate state/warm.
        ComboRouteInput(
            route_id="r2_reverted",
            anchor_token=_TOK_A,
            steps=(
                ComboRouteStep(BASE_CHAIN_ID, _POOL_1, _TOK_A),
                ComboRouteStep(BASE_CHAIN_ID, _POOL_EMPTY, _TOK_B),
            ),
            amount_in=1 * e18,
            gas_cost_in_anchor=5 * 10**15,
            failure_cost_in_anchor=3 * 10**15,
            min_net_in_anchor=1,
            warm_pool_discount_in_anchor=10**15,
            base_tx_amortization_in_anchor=2 * 10**15,
        ),
        # Route 3: Below min_net (absurd floor) — must NOT mutate state/warm.
        ComboRouteInput(
            route_id="r3_below_min_net",
            anchor_token=_TOK_A,
            steps=(
                ComboRouteStep(BASE_CHAIN_ID, _POOL_1, _TOK_A),
                ComboRouteStep(BASE_CHAIN_ID, _POOL_2, _TOK_B),
            ),
            amount_in=1 * e18,
            gas_cost_in_anchor=5 * 10**15,
            failure_cost_in_anchor=2 * 10**15,
            min_net_in_anchor=100 * e18,
            warm_pool_discount_in_anchor=10**15,
            base_tx_amortization_in_anchor=2 * 10**15,
        ),
        # Route 4: 3-hop mixed V2 + AerodromeStable(18/6) reusing warmed pool1.
        ComboRouteInput(
            route_id="r4_mixed_stable_warm",
            anchor_token=_TOK_A,
            steps=(
                ComboRouteStep(BASE_CHAIN_ID, _POOL_1, _TOK_A),
                ComboRouteStep(BASE_CHAIN_ID, _POOL_3, _TOK_B),
                ComboRouteStep(BASE_CHAIN_ID, _POOL_4, _TOK_C),
            ),
            amount_in=1 * e18,
            gas_cost_in_anchor=10**16,
            failure_cost_in_anchor=2 * 10**15,
            min_net_in_anchor=-(10**18),
            warm_pool_discount_in_anchor=2 * 10**15,
            base_tx_amortization_in_anchor=3 * 10**15,
        ),
        # Route 5: Contending V2 route sharing pool1 & pool2 (both warm + base amortized).
        ComboRouteInput(
            route_id="r5_v2_contend",
            anchor_token=_TOK_A,
            steps=(
                ComboRouteStep(BASE_CHAIN_ID, _POOL_1, _TOK_A),
                ComboRouteStep(BASE_CHAIN_ID, _POOL_2, _TOK_B),
            ),
            amount_in=2 * e18,
            gas_cost_in_anchor=5 * 10**15,
            failure_cost_in_anchor=2 * 10**15,
            min_net_in_anchor=1,
            warm_pool_discount_in_anchor=10**15,
            base_tx_amortization_in_anchor=2 * 10**15,
        ),
    )

    native = simulate_route_batch_native(bridge, pools, routes)
    ref = simulate_route_batch_reference(pools, routes)
    _assert_batch_reports_equal(native, ref, allow_below_min_net_total_diff=True)

    # Confirm contention (ordered != independent), status preservation, and warm amortization.
    assert native.ordered_total_net_signed != native.independent_total_net_signed
    assert native.ordered_outcomes[0].status == "executed"
    assert native.ordered_outcomes[1].status == "reverted"
    assert native.ordered_outcomes[1].net_profit_signed == -3 * 10**15
    assert native.ordered_outcomes[2].status == "below_min_net"
    assert native.ordered_outcomes[3].warm_pools_reused == 1
    assert native.ordered_outcomes[3].cold_pools_touched == 2
    assert native.ordered_outcomes[3].effective_cost == 10**16 - 2 * 10**15 - 3 * 10**15
    assert native.ordered_outcomes[4].warm_pools_reused == 2
    assert native.ordered_outcomes[4].effective_cost == 5 * 10**15 - 2 * 10**15 - 2 * 10**15
    assert native.ordered_outcomes[4].amount_out < native.independent_outcomes[4].amount_out


def test_rust_vs_python_combo_two_route_and_megapack_parity(bridge: FastpathBridge) -> None:
    # Part 1: 2-route combo with conditional negative-standalone rescue.
    e18 = 10**18
    rescue_pools = _rescue_pools()
    rescue_routes = (
        ComboRouteInput(
            route_id="r_primary",
            anchor_token=_TOK_A,
            steps=(
                ComboRouteStep(BASE_CHAIN_ID, _POOL_1, _TOK_A),
                ComboRouteStep(BASE_CHAIN_ID, _POOL_2, _TOK_B),
            ),
            amount_in=20 * e18,
            gas_cost_in_anchor=10**15,
            failure_cost_in_anchor=10**14,
            min_net_in_anchor=1,
            warm_pool_discount_in_anchor=2 * 10**14,
            base_tx_amortization_in_anchor=5 * 10**14,
        ),
        ComboRouteInput(
            route_id="r_negative_standalone_rescued",
            anchor_token=_TOK_A,
            steps=(
                ComboRouteStep(BASE_CHAIN_ID, _POOL_2, _TOK_A),
                ComboRouteStep(BASE_CHAIN_ID, _POOL_1, _TOK_B),
            ),
            amount_in=1 * e18,
            gas_cost_in_anchor=10**15,
            failure_cost_in_anchor=10**14,
            min_net_in_anchor=1,
            warm_pool_discount_in_anchor=2 * 10**14,
            base_tx_amortization_in_anchor=5 * 10**14,
        ),
    )
    # Prove standalone route 2 is non-positive on initial reserves.
    standalone_r2 = simulate_route_batch_reference(rescue_pools, (rescue_routes[1],))
    assert standalone_r2.ordered_executed_count == 0

    opts2 = ComboOptimizeOptions(
        max_bundle_size=2,
        beam_width=8,
        max_evals=128,
        allow_conditional_negative_standalone=True,
        min_marginal_net=1,
    )
    native2 = optimize_combo_routes_native(bridge, rescue_pools, rescue_routes, opts2)
    ref2 = optimize_two_route_combo(
        rescue_pools,
        rescue_routes,
        allow_conditional_negative_standalone=True,
        min_marginal_net=1,
    )
    assert (
        native2.selected_route_ids
        == ref2.selected_route_ids
        == (
            "r_primary",
            "r_negative_standalone_rescued",
        )
    )
    assert native2.best_standalone_net_signed == ref2.best_standalone_net_signed
    assert native2.incremental_net_over_best_standalone == ref2.incremental_net_over_best_standalone
    assert native2.incremental_net_over_best_standalone > 0
    assert native2.conflict_component_count == ref2.conflict_component_count == 1
    _assert_batch_reports_equal(
        native2.ordered_report, ref2.ordered_report, allow_below_min_net_total_diff=True
    )

    # Disabling conditional rescue must keep only the standalone route in both Rust and Python.
    opts2_no_rescue = ComboOptimizeOptions(
        max_bundle_size=2,
        beam_width=8,
        max_evals=128,
        allow_conditional_negative_standalone=False,
        min_marginal_net=1,
    )
    native2_nr = optimize_combo_routes_native(bridge, rescue_pools, rescue_routes, opts2_no_rescue)
    ref2_nr = optimize_two_route_combo(
        rescue_pools,
        rescue_routes,
        allow_conditional_negative_standalone=False,
        min_marginal_net=1,
    )
    assert native2_nr.selected_route_ids == ref2_nr.selected_route_ids == ("r_primary",)
    _assert_batch_reports_equal(native2_nr.ordered_report, ref2_nr.ordered_report)

    # Part 2: 3-route mega-pack parity on a single connected conflict component.
    combo_pools, combo_routes = _three_pool_combo_fixture()
    opts3 = ComboOptimizeOptions(
        max_bundle_size=3,
        beam_width=8,
        max_evals=256,
        allow_conditional_negative_standalone=True,
        min_marginal_net=1,
    )
    native3 = optimize_combo_routes_native(bridge, combo_pools, combo_routes, opts3)
    ref3 = optimize_megapack(combo_pools, combo_routes, opts3)
    assert native3.conflict_component_count == ref3.conflict_component_count == 1
    assert native3.selected_route_ids == ref3.selected_route_ids
    assert native3.best_standalone_net_signed == ref3.best_standalone_net_signed
    assert native3.incremental_net_over_best_standalone == ref3.incremental_net_over_best_standalone
    _assert_batch_reports_equal(
        native3.ordered_report, ref3.ordered_report, allow_below_min_net_total_diff=True
    )


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Known differential discrepancy: Rust graph_arb.rs:1402 excludes below_min_net "
        "from total_net_signed, whereas Python combo_optimizer.py:617-618 sums all outcomes."
    ),
)
def test_known_below_min_net_total_sum_parity(bridge: FastpathBridge) -> None:
    e18 = 10**18
    pools = _rescue_pools()
    route = ComboRouteInput(
        route_id="r_below_min",
        anchor_token=_TOK_A,
        steps=(
            ComboRouteStep(BASE_CHAIN_ID, _POOL_2, _TOK_A),
            ComboRouteStep(BASE_CHAIN_ID, _POOL_1, _TOK_B),
        ),
        amount_in=1 * e18,
        gas_cost_in_anchor=10**15,
        failure_cost_in_anchor=10**14,
        min_net_in_anchor=1,
    )
    native = simulate_route_batch_native(bridge, pools, (route,))
    ref = simulate_route_batch_reference(pools, (route,))
    assert native.ordered_outcomes[0].status == "below_min_net"
    assert ref.ordered_outcomes[0].status == "below_min_net"
    assert native.ordered_total_net_signed == ref.ordered_total_net_signed


def test_end_to_end_p0_through_p6_pipeline(tmp_path: Path) -> None:
    # === P0: Exact integer numeraire valuation & cross-anchor ranking ===
    # WETH/USDC price = 3000 USDC/WETH from 3 pinned pools (median = 3_000_000_000 micro-USDC/WETH).
    e18 = 10**18
    ts_ms = 1_700_000_000_000
    weth_usdc_pools = (
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_POOL_1,
            kind=PoolKind.V2,
            token0=DEFAULT_BASE_WETH_ADDRESS,
            token1=DEFAULT_BASE_USDC_ADDRESS,
            decimals0=18,
            decimals1=6,
            fee_pips=3000,
            reserve0=100 * e18,
            reserve1=299_000 * 10**6,
        ),
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_POOL_2,
            kind=PoolKind.V2,
            token0=DEFAULT_BASE_WETH_ADDRESS,
            token1=DEFAULT_BASE_USDC_ADDRESS,
            decimals0=18,
            decimals1=6,
            fee_pips=3000,
            reserve0=100 * e18,
            reserve1=300_000 * 10**6,
        ),
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_POOL_3,
            kind=PoolKind.V2,
            token0=DEFAULT_BASE_WETH_ADDRESS,
            token1=DEFAULT_BASE_USDC_ADDRESS,
            decimals0=18,
            decimals1=6,
            fee_pips=3000,
            reserve0=100 * e18,
            reserve1=305_000 * 10**6,
        ),
    )
    price_book = derive_base_weth_usdc_price_book(
        weth_usdc_pools,
        block_number=63_622_325,
        timestamp_ms=ts_ms,
        max_staleness_ms=1_800_000,
    )
    # Candidate WETH has huge raw wei (1e15 wei = $3.00) vs USDC (5_000_000 = $5.00).
    cand_weth = CycleCandidate(
        chain_id=BASE_CHAIN_ID,
        base_token=DEFAULT_BASE_WETH_ADDRESS,
        hops=(
            CycleHop(_POOL_1, PoolKind.V2, DEFAULT_BASE_WETH_ADDRESS, _TOK_B, e18, e18),
            CycleHop(_POOL_2, PoolKind.V2, _TOK_B, DEFAULT_BASE_WETH_ADDRESS, e18, e18 + 10**15),
        ),
        optimal_amount_in=e18,
        amount_out=e18 + 10**15,
        gas_cost_in_base=0,
        l1_fee_in_base=0,
        net_profit=10**15,
    )
    cand_usdc = CycleCandidate(
        chain_id=BASE_CHAIN_ID,
        base_token=DEFAULT_BASE_USDC_ADDRESS,
        hops=(
            CycleHop(_POOL_1, PoolKind.V2, DEFAULT_BASE_USDC_ADDRESS, _TOK_B, 10**9, 10**9),
            CycleHop(
                _POOL_3, PoolKind.V2, _TOK_B, DEFAULT_BASE_USDC_ADDRESS, 10**9, 10**9 + 5_000_000
            ),
        ),
        optimal_amount_in=10**9,
        amount_out=10**9 + 5_000_000,
        gas_cost_in_base=0,
        l1_fee_in_base=0,
        net_profit=5_000_000,
    )
    ranked = rank_candidates_by_numeraire((cand_weth, cand_usdc), price_book, as_of_ms=ts_ms)
    assert ranked[0].candidate.base_token == DEFAULT_BASE_USDC_ADDRESS
    assert ranked[0].net_profit_usd_micros == 5_000_000
    assert ranked[1].net_profit_usd_micros == 3_000_000

    # === P1: Lifecycle modeling & scheduling tiers + exact integer EV ===
    lifecycle = OpportunityLifecycleModel(
        thresholds=LifecycleThresholds(),
        profiles=(
            PoolActivityProfile(_POOL_1, 1000, 120, 500, 20, 2, 10),  # HIGH_FREQ -> FAST_PATH_ONLY
            PoolActivityProfile(_POOL_2, 1000, 10, 20, 10, 4, 10),  # MEDIUM_FREQ -> BOUNDED_COMBO
            PoolActivityProfile(_POOL_3, 1000, 2, 5, 5, 8, 10),  # LOW_FREQ -> DEEP_COMBO
            PoolActivityProfile(_POOL_4, 1000, 2, 5, 5, 9, 10),  # LOW_FREQ -> DEEP_COMBO
        ),
    )
    cls1, tier1 = lifecycle.classify_pool(PoolActivityProfile(_POOL_1, 1000, 120, 500, 20, 2, 10))
    assert cls1 == PoolLifecycleClass.HIGH_FREQ_CORE
    assert tier1 == SchedulingTier.FAST_PATH_ONLY
    assert lifecycle.route_scheduling_tier((_POOL_1, _POOL_3)) == SchedulingTier.FAST_PATH_ONLY
    assert lifecycle.route_scheduling_tier((_POOL_2, _POOL_3)) == SchedulingTier.BOUNDED_COMBO
    assert lifecycle.route_scheduling_tier((_POOL_3, _POOL_4)) == SchedulingTier.DEEP_COMBO

    samples = (
        OpportunitySurvivalSample("s1", (_POOL_3,), 2, 40, True),
        OpportunitySurvivalSample("s2", (_POOL_3,), 2, 90, False),
        OpportunitySurvivalSample("s3", (_POOL_3,), 2, 150, True, censored=True),
    )
    km = lifecycle.build_kaplan_meier_curve(samples, latency_buckets_ms=(50, 100, 200))
    assert km[0].survival_ppm == 1_000_000
    assert km[1].survival_ppm == 500_000
    assert km[2].survival_ppm == 500_000

    ev_fast = lifecycle.compute_expected_value(
        p_win_ppm=600_000,
        p_revert_ppm=200_000,
        win_net_usd_micros=5_000_000,
        revert_cost_usd_micros=200_000,
    )
    assert ev_fast.estimable is True
    assert ev_fast.ev_usd_micros == 2_960_000

    # === P2: Shared-pool conflict graph & universal common pools ===
    conflict_report = build_conflict_graph(
        (
            ConflictNode(
                "n1",
                "r1",
                DEFAULT_BASE_USDC_ADDRESS,
                frozenset({_POOL_1, _POOL_2}),
                2,
                5_000_000,
                2_960_000,
            ),
            ConflictNode(
                "n2",
                "r2",
                DEFAULT_BASE_WETH_ADDRESS,
                frozenset({_POOL_1, _POOL_3}),
                2,
                3_000_000,
                1_800_000,
            ),
            ConflictNode(
                "n3",
                "r3",
                DEFAULT_BASE_USDC_ADDRESS,
                frozenset({_POOL_5, _POOL_6}),
                2,
                2_000_000,
                1_200_000,
            ),
        )
    )
    assert conflict_report.component_count == 2
    assert conflict_report.components[0].common_pools == frozenset({_POOL_1})
    assert all(c.mwis_exact for c in conflict_report.components)
    assert conflict_report.independent_mwis_count == 2
    assert conflict_report.total_mwis_weight_usd_micros == 4_160_000

    # === P3 + P4/P6 + P5: Dual-path engine + MegaPack + SQLite Arbiter ===
    combo_pools, combo_routes = _three_pool_combo_fixture()
    db_path = tmp_path / "arbiter_p0_p6.sqlite3"
    policy = ArbiterPolicy(
        global_cap_usd_micros=500_000_000,
        fast_lane_cap_usd_micros=250_000_000,
        slow_lane_cap_usd_micros=250_000_000,
        min_ev_improvement_usd_micros=1,
        enforce_disjoint_lane_accounts=True,
        inventory_caps_base_units={(BASE_CHAIN_ID, _SLOW_ACCT, _TOK_A): 100 * e18},
    )
    slow_done = threading.Event()
    epoch2_started = threading.Event()
    epoch2_cancelled = threading.Event()

    def _fast_fn(snap: MarketStateSnapshot, _cancel: threading.Event) -> list[ArbiterCandidate]:
        return [
            ArbiterCandidate(
                candidate_id=f"fast-ep{snap.epoch_id}",
                lane=ArbiterLane.FAST,
                chain_id=snap.chain_id,
                account=_FAST_ACCT,
                epoch_id=snap.epoch_id,
                block_number=snap.block_number,
                block_hash=snap.block_hash,
                pools=frozenset({_POOL_1, _POOL_2}),
                route_ids=("r_fwd_12_big",),
                anchor_token=_TOK_A,
                principal_base_units=18 * e18,
                capital_usd_micros=54_000_000,
                net_profit_usd_micros=4_000_000,
                ev_usd_micros=ev_fast.ev_usd_micros or 0,
                revert_cost_usd_micros=200_000,
                gas_limit=220_000,
                priority_fee_per_gas_wei=1_000_000,
            )
        ]

    combo_result_holder: list[tuple[str, ...]] = []

    def _slow_fn(snap: MarketStateSnapshot, cancel: threading.Event) -> list[ArbiterCandidate]:
        if snap.epoch_id == 2:
            epoch2_started.set()
            cancelled = cancel.wait(timeout=2.0)
            if cancelled:
                epoch2_cancelled.set()
            return []
        pack = optimize_megapack(
            combo_pools,
            combo_routes,
            ComboOptimizeOptions(max_bundle_size=3, beam_width=8, max_evals=128),
            cancel_event=cancel,
        )
        assert pack.execution_eligible is False
        assert pack.incremental_net_over_best_standalone > 0
        combo_result_holder.append(pack.selected_route_ids)
        slow_ev = lifecycle.compute_expected_value(
            p_win_ppm=600_000,
            p_revert_ppm=200_000,
            win_net_usd_micros=9_000_000,
            revert_cost_usd_micros=200_000,
        )
        assert slow_ev.ev_usd_micros is not None
        slow_done.set()
        return [
            ArbiterCandidate(
                candidate_id=f"slow-megapack-ep{snap.epoch_id}",
                lane=ArbiterLane.SLOW,
                chain_id=snap.chain_id,
                account=_SLOW_ACCT,
                epoch_id=snap.epoch_id,
                block_number=snap.block_number,
                block_hash=snap.block_hash,
                pools=frozenset({_POOL_1, _POOL_2}),
                route_ids=pack.selected_route_ids,
                anchor_token=_TOK_A,
                principal_base_units=19 * e18,
                capital_usd_micros=57_000_000,
                net_profit_usd_micros=9_000_000,
                ev_usd_micros=slow_ev.ev_usd_micros,
                revert_cost_usd_micros=200_000,
                gas_limit=pack.total_gas_limit,
                priority_fee_per_gas_wei=1_200_000,
                compute_elapsed_ns=pack.elapsed_ns,
            )
        ]

    arbiter = UnifiedCandidateArbiter(policy, db_path=db_path)
    engine = DualPathArbitrageEngine(
        _fast_fn,
        _slow_fn,
        arbiter,
        config=DualPathConfig(fast_budget_ms=500, slow_budget_ms=2000, slow_max_workers=1),
    )
    try:
        snap1 = MarketStateSnapshot(
            chain_id=BASE_CHAIN_ID,
            block_number=63_622_325,
            block_hash=_BLOCK_HASH,
            parent_hash=_PARENT_HASH,
            timestamp_ms=ts_ms,
            observed_ns=time.monotonic_ns(),
            epoch_id=1,
            pools=combo_pools,
            changed_pools=(_POOL_1, _POOL_2),
            base_fee_per_gas=1_000_000,
            l1_fee_wei=50_000,
        )
        fast_res = engine.publish_snapshot(snap1)
        assert fast_res.execution_eligible is False
        assert fast_res.fast_dropped_deadline is False
        assert len(fast_res.fast_decisions) == 1
        assert fast_res.fast_decisions[0].kind == ArbitrationDecisionKind.ACCEPTED
        assert fast_res.fast_decisions[0].execution_eligible is False

        # Wait for slow worker to run optimize_megapack and supersede fast-ep1.
        assert slow_done.wait(timeout=2.0)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if arbiter.metrics().fast_superseded_by_slow == 1:
                break
            time.sleep(0.01)

        assert arbiter.get_status("fast-ep1") == ReservationStatus.SUPERSEDED
        assert arbiter.get_status("slow-megapack-ep1") == ReservationStatus.RESERVED
        metrics = arbiter.metrics()
        assert metrics.fast_superseded_by_slow == 1
        assert metrics.slow_superseded_by_fast == 0
        assert engine.telemetry().execution_eligible is False
        assert engine.telemetry().slow_promoted_over_fast == 1

        # Trigger epoch 2 slow task, then advance to epoch 3 to verify cooperative cancellation.
        snap2 = MarketStateSnapshot(
            chain_id=BASE_CHAIN_ID,
            block_number=63_622_326,
            block_hash=_BLOCK_HASH,
            parent_hash=_PARENT_HASH,
            timestamp_ms=ts_ms + 2000,
            observed_ns=time.monotonic_ns(),
            epoch_id=2,
            pools=combo_pools,
            changed_pools=(_POOL_1,),
            base_fee_per_gas=1_000_000,
            l1_fee_wei=50_000,
        )
        engine.publish_snapshot(snap2)
        assert epoch2_started.wait(timeout=2.0)

        snap3 = MarketStateSnapshot(
            chain_id=BASE_CHAIN_ID,
            block_number=63_622_327,
            block_hash=_BLOCK_HASH,
            parent_hash=_PARENT_HASH,
            timestamp_ms=ts_ms + 4000,
            observed_ns=time.monotonic_ns(),
            epoch_id=3,
            pools=combo_pools,
            changed_pools=(_POOL_1,),
            base_fee_per_gas=1_000_000,
            l1_fee_wei=50_000,
        )
        engine.publish_snapshot(snap3)
        assert epoch2_cancelled.wait(timeout=2.0)
    finally:
        engine.shutdown(timeout_s=2.0)

    # Mark winning candidate submitted -> unknown, close SQLite, reload and verify lock persists.
    arbiter.mark_submitted("slow-megapack-ep1", nonce=7, tx_hash_digest=_TX_DIGEST)
    arbiter.mark_unknown("slow-megapack-ep1", reason="rpc_timeout_ambiguous_receipt")
    arbiter.close()

    with UnifiedCandidateArbiter(policy, db_path=db_path) as reloaded:
        assert reloaded.get_status("slow-megapack-ep1") == ReservationStatus.UNKNOWN
        assert reloaded.metrics().unresolved_commitments_held == 1
        conflict_dec = reloaded.submit_candidate(
            ArbiterCandidate(
                candidate_id="challenger-after-reload",
                lane=ArbiterLane.FAST,
                chain_id=BASE_CHAIN_ID,
                account=_FAST_ACCT,
                epoch_id=3,
                block_number=63_622_327,
                block_hash=_BLOCK_HASH,
                pools=frozenset({_POOL_1}),
                route_ids=("r_conflict",),
                anchor_token=_TOK_A,
                principal_base_units=1 * e18,
                capital_usd_micros=3_000_000,
                net_profit_usd_micros=20_000_000,
                ev_usd_micros=15_000_000,
                revert_cost_usd_micros=100_000,
                gas_limit=150_000,
                priority_fee_per_gas_wei=2_000_000,
            ),
            current_epoch=3,
        )
        assert conflict_dec.accepted is False
        assert conflict_dec.kind == ArbitrationDecisionKind.REJECTED_SELF_BID_INFLIGHT

        nonce_dec = reloaded.submit_candidate(
            ArbiterCandidate(
                candidate_id="same-acct-after-reload",
                lane=ArbiterLane.SLOW,
                chain_id=BASE_CHAIN_ID,
                account=_SLOW_ACCT,
                epoch_id=3,
                block_number=63_622_327,
                block_hash=_BLOCK_HASH,
                pools=frozenset({_POOL_5}),
                route_ids=("r_disjoint",),
                anchor_token=_TOK_A,
                principal_base_units=1 * e18,
                capital_usd_micros=3_000_000,
                net_profit_usd_micros=10_000_000,
                ev_usd_micros=8_000_000,
                revert_cost_usd_micros=100_000,
                gas_limit=150_000,
                priority_fee_per_gas_wei=2_000_000,
            ),
            current_epoch=3,
        )
        assert nonce_dec.accepted is False
        assert nonce_dec.kind == ArbitrationDecisionKind.REJECTED_NONCE_LOCKED

    # === Batch Bundle ABI encoding & deterministic SHA-256 commitment ===
    validity = BaseValidityPredicate(
        block_number_max=63_622_328,
        storage_predicates=(
            StoragePredicate(
                address=_POOL_1,
                slot="0x" + "08".rjust(64, "0"),
                expected_value="0x" + "01".rjust(64, "0"),
            ),
        ),
    )
    intent = BatchCycleIntent(
        chain_id=BASE_CHAIN_ID,
        executor_address=_EXECUTOR,
        executor_code_hash=_CODE_HASH,
        nonce=1,
        deadline=1_700_000_060,
        profit_token=_TOK_A,
        min_net_profit=10**15,
        guard=PrecheckGuardSpec(pool=_POOL_1, min_sqrt_price_x96=100, max_sqrt_price_x96=200),
        cycles=(
            CycleSpec(
                initial_amount=18 * e18,
                legs=(
                    SwapLegSpec(_POOL_1, _TOK_A, _TOK_B, True, 0, 10),
                    SwapLegSpec(_POOL_2, _TOK_B, _TOK_A, False, 0, 10),
                ),
            ),
            CycleSpec(
                initial_amount=1 * e18,
                legs=(
                    SwapLegSpec(_POOL_2, _TOK_A, _TOK_B, True, 0, 10),
                    SwapLegSpec(_POOL_1, _TOK_B, _TOK_A, False, 0, 10),
                ),
            ),
        ),
        validity=validity,
    )
    calldata_a, digest_a = encode_execute_batch_calldata(intent)
    calldata_b, digest_b = encode_execute_batch_calldata(intent)
    assert calldata_a == calldata_b
    assert digest_a == digest_b == hashlib.sha256(calldata_a).hexdigest()
    assert calldata_a[:4] == EXECUTE_BATCH_SELECTOR == keccak(EXECUTE_BATCH_SIGNATURE.encode())[:4]

    (decoded,) = decode([EXECUTE_BATCH_TYPE], calldata_a[4:])
    assert decoded[0] == 1  # nonce
    assert decoded[1] == 1_700_000_060  # deadline
    assert decoded[2].lower() == _TOK_A  # profitToken
    assert decoded[3] == 10**15  # minNetProfit
    assert len(decoded[5]) == 2  # 2 cycles packed atomically
