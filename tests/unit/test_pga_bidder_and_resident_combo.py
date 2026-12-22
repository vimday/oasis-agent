"""Tests for ResidentPoolGraph combo FFI and integer-only Base PGA EV bidder."""

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.bridge import FastpathBridge, FastpathCallError
from oasis_agent.fastpath.combo_optimizer import (
    ComboOptimizeOptions,
    ComboRouteInput,
    ComboRouteStep,
    optimize_combo_routes_native,
    simulate_route_batch_native,
)
from oasis_agent.fastpath.pga_bidder import (
    PPM_SCALE,
    PgaBidPolicy,
    PgaCompetitorPoint,
    calibrate_pga_ladder_from_w3000,
    select_optimal_pga_bid,
)
from oasis_agent.fastpath.pool_graph import PoolKind, PoolNode
from oasis_agent.fastpath.resident_graph import GraphBlock, ResidentPoolGraph

_NATIVE_LIB = Path(
    "/Users/metaverse/funspace/oasis-agent/crates/target/release/liboasis_core.dylib"
)
_W3000_FILLS = Path(
    "/Users/metaverse/funspace/oasis-agent/reports/research/"
    "base-child-fills-w3000-20261129/summary.json"
)


def _hash(value: int) -> str:
    return f"0x{value:064x}"


def _pool(pool_id: str, reserve1: int, *, block_number: int = 100) -> PoolNode:
    return PoolNode(
        8453,
        pool_id,
        PoolKind.V2,
        "token-a",
        "token-b",
        18,
        6,
        3_000,
        block_number=block_number,
        timestamp_ms=20_000,
        reserve0=100_000,
        reserve1=reserve1,
    )


def _routes() -> tuple[ComboRouteInput, ...]:
    steps = (
        ComboRouteStep(8453, "p1", "token-a"),
        ComboRouteStep(8453, "p2", "token-b"),
    )
    return (
        ComboRouteInput(
            route_id="r1",
            anchor_token="token-a",
            steps=steps,
            amount_in=100,
            gas_cost_in_anchor=5,
            failure_cost_in_anchor=2,
            min_net_in_anchor=0,
            warm_pool_discount_in_anchor=1,
            base_tx_amortization_in_anchor=1,
            estimated_gas_limit=300_000,
        ),
        ComboRouteInput(
            route_id="r2",
            anchor_token="token-a",
            steps=steps,
            amount_in=40,
            gas_cost_in_anchor=5,
            failure_cost_in_anchor=2,
            min_net_in_anchor=0,
            warm_pool_discount_in_anchor=2,
            base_tx_amortization_in_anchor=1,
            estimated_gas_limit=280_000,
        ),
    )


def _require_native_bridge() -> FastpathBridge:
    if not _NATIVE_LIB.is_file():
        pytest.skip(f"native library not available at {_NATIVE_LIB}")
    return FastpathBridge(lib_path=_NATIVE_LIB)


def test_resident_combo_matches_stateless_and_tracks_advance() -> None:
    bridge = _require_native_bridge()
    first = GraphBlock(8453, 100, _hash(100), _hash(99))
    second = GraphBlock(8453, 101, _hash(101), first.block_hash)
    fork = GraphBlock(8453, 101, _hash(999), first.block_hash)
    pools = (_pool("p1", 220_000), _pool("p2", 100_000))
    routes = _routes()
    options = ComboOptimizeOptions(
        max_bundle_size=2,
        beam_width=8,
        max_evals=100,
        allow_conditional_negative_standalone=True,
        min_marginal_net=0,
    )

    stateless_batch = simulate_route_batch_native(bridge, pools, routes)
    stateless_combo = optimize_combo_routes_native(bridge, pools, routes, options)

    with ResidentPoolGraph(first, pools, bridge=bridge) as graph:
        sess_batch = graph.simulate_batch(first, routes)
        assert replace(sess_batch, elapsed_ns=0) == replace(stateless_batch, elapsed_ns=0)
        assert sess_batch.execution_eligible is False

        sess_combo = graph.optimize_combo(first, routes, options)
        assert replace(
            sess_combo,
            elapsed_ns=0,
            ordered_report=replace(sess_combo.ordered_report, elapsed_ns=0),
        ) == replace(
            stateless_combo,
            elapsed_ns=0,
            ordered_report=replace(stateless_combo.ordered_report, elapsed_ns=0),
        )
        assert sess_combo.execution_eligible is False

        # Advance mutated reserves and confirm resident simulation reflects the new state.
        mutated_p1 = _pool("p1", 110_000, block_number=101)
        graph.advance(second, (mutated_p1,))
        updated_pools = (mutated_p1, pools[1])
        advanced_batch = graph.simulate_batch(second, routes)
        expected_advanced = simulate_route_batch_native(bridge, updated_pools, routes)
        assert replace(advanced_batch, elapsed_ns=0) == replace(expected_advanced, elapsed_ns=0)
        assert advanced_batch.ordered_total_net_signed != sess_batch.ordered_total_net_signed

        # Mismatched block binding invalidates session until full replacement.
        with pytest.raises(FastpathCallError):
            graph.simulate_batch(fork, routes)
        with pytest.raises(FastpathCallError, match="full replacement"):
            graph.optimize_combo(second, routes, options)

        graph.replace(fork, tuple(replace(p, block_number=101) for p in pools))
        recovered = graph.simulate_batch(fork, routes)
        assert replace(recovered, elapsed_ns=0) == replace(stateless_batch, elapsed_ns=0)


def test_resident_combo_legacy_session_lacks_capabilities() -> None:
    class LegacyBridge(FastpathBridge):
        def __init__(self) -> None:
            self.calls: list[object] = []

        def eval_json(self, command: Mapping[str, object]) -> dict[str, Any]:
            cmd = command["cmd"]
            self.calls.append(cmd)
            if cmd == "graph_session_capabilities":
                return {
                    "service": "oasis-core",
                    "abi_version": 1,
                    "capabilities": [
                        "graph_session_v1",
                        "atomic_successor_updates",
                        "batched_anchor_scan",
                        "shadow_only",
                    ],
                    "build_id": "a" * 64,
                    "max_anchors": 8,
                }
            if cmd == "graph_session_open":
                return {
                    "session_id": 1,
                    "block": command["block"],
                    "pool_count": len(command["pools"]),  # type: ignore[arg-type]
                    "valid": True,
                }
            if cmd == "graph_session_close":
                return {"session_id": 1, "closed": True}
            raise AssertionError(f"unexpected cmd: {cmd}")

    bridge = LegacyBridge()
    block = GraphBlock(8453, 100, _hash(100), _hash(99))
    routes = _routes()
    options = ComboOptimizeOptions()
    with ResidentPoolGraph(block, (_pool("p1", 220_000),), bridge=bridge) as graph:
        with pytest.raises(FastpathCallError, match="stateful_batch_simulation"):
            graph.simulate_batch(block, routes)
        with pytest.raises(FastpathCallError, match="combo_route_optimization"):
            graph.optimize_combo(block, routes, options)
    assert "graph_session_simulate_batch" not in bridge.calls
    assert "graph_session_optimize_combo" not in bridge.calls


def test_pga_strict_type_validation() -> None:
    with pytest.raises(TypeError):
        PgaCompetitorPoint(priority_fee_wei=True, win_prob_ppm=500_000)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        PgaCompetitorPoint(priority_fee_wei=1_000, win_prob_ppm=0.5)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="win_prob_ppm"):
        PgaCompetitorPoint(priority_fee_wei=1_000, win_prob_ppm=PPM_SCALE + 1)
    with pytest.raises(TypeError):
        PgaBidPolicy(max_bid_share_ppm=True, max_priority_fee_wei=10_000_000)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        PgaBidPolicy(
            max_bid_share_ppm=500_000,
            max_priority_fee_wei=10_000_000,
            early_abort_guard_enabled=1,  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match=">="):
        PgaBidPolicy(
            max_bid_share_ppm=500_000,
            max_priority_fee_wei=100,
            min_priority_fee_wei=1_000,
        )

    ladder = (PgaCompetitorPoint(priority_fee_wei=5_000_000, win_prob_ppm=PPM_SCALE),)
    policy = PgaBidPolicy(max_bid_share_ppm=500_000, max_priority_fee_wei=50_000_000)
    with pytest.raises(TypeError):
        select_optimal_pga_bid(
            gross_edge_usd_micros=50_000.0,  # type: ignore[arg-type]
            base_fee_per_gas_wei=5_000_000,
            l1_fee_wei=500_000_000,
            win_gas=370_000,
            eth_price_micro_usdc=2_000_000_000,
            survival_ppm=800_000,
            ladder=ladder,
            policy=policy,
        )
    with pytest.raises(TypeError):
        select_optimal_pga_bid(
            gross_edge_usd_micros=50_000,
            base_fee_per_gas_wei=5_000_000,
            l1_fee_wei=500_000_000,
            win_gas=370_000,
            eth_price_micro_usdc=2_000_000_000,
            survival_ppm=False,  # type: ignore[arg-type]
            ladder=ladder,
            policy=policy,
        )


def test_pga_owner_caps_and_guard_ev_gain() -> None:
    ladder = (
        PgaCompetitorPoint(priority_fee_wei=10_000_000, win_prob_ppm=400_000),
        PgaCompetitorPoint(priority_fee_wei=25_000_000, win_prob_ppm=750_000),
        PgaCompetitorPoint(priority_fee_wei=60_000_000, win_prob_ppm=PPM_SCALE),
    )

    # Cap by max_priority_fee_wei prevents jumping to 60_000_001 even though EV would rise.
    fee_cap_policy = PgaBidPolicy(
        max_bid_share_ppm=950_000,
        max_priority_fee_wei=30_000_000,
        early_abort_guard_enabled=True,
    )
    fee_capped = select_optimal_pga_bid(
        gross_edge_usd_micros=200_000,
        base_fee_per_gas_wei=5_000_000,
        l1_fee_wei=500_000_000,
        win_gas=370_000,
        eth_price_micro_usdc=2_000_000_000,
        survival_ppm=700_000,
        ladder=ladder,
        policy=fee_cap_policy,
    )
    assert fee_capped.should_bid is True
    assert fee_capped.execution_eligible is False
    assert fee_capped.optimal_priority_fee_wei == 25_000_001
    assert fee_capped.capped_by == "max_priority_fee"
    assert fee_capped.guarded_ev_gain_usd_micros > 0
    assert fee_capped.win_prob_ppm == 750_000
    assert fee_capped.revert_prob_ppm == PPM_SCALE - (700_000 * 750_000) // PPM_SCALE

    # Cap by max_bid_share_ppm stops at share limit below max_priority_fee_wei.
    share_cap_policy = PgaBidPolicy(
        max_bid_share_ppm=120_000,
        max_priority_fee_wei=200_000_000,
        early_abort_guard_enabled=True,
    )
    share_capped = select_optimal_pga_bid(
        gross_edge_usd_micros=200_000,
        base_fee_per_gas_wei=5_000_000,
        l1_fee_wei=500_000_000,
        win_gas=370_000,
        eth_price_micro_usdc=2_000_000_000,
        survival_ppm=700_000,
        ladder=ladder,
        policy=share_cap_policy,
    )
    assert share_capped.should_bid is True
    assert share_capped.capped_by == "max_bid_share"
    assert share_capped.bid_share_of_edge_ppm <= 120_000
    assert share_capped.guarded_ev_gain_usd_micros > 0


def test_pga_winners_curse_and_fail_closed_cases() -> None:
    policy = PgaBidPolicy(
        max_bid_share_ppm=500_000,
        max_priority_fee_wei=50_000_000,
        min_ev_usd_micros=100,
    )
    ladder = (PgaCompetitorPoint(priority_fee_wei=5_000_000, win_prob_ppm=PPM_SCALE),)

    # Zero survival -> fail closed
    zero_surv = select_optimal_pga_bid(
        gross_edge_usd_micros=50_000,
        base_fee_per_gas_wei=5_000_000,
        l1_fee_wei=500_000_000,
        win_gas=370_000,
        eth_price_micro_usdc=2_000_000_000,
        survival_ppm=0,
        ladder=ladder,
        policy=policy,
    )
    assert zero_surv.should_bid is False
    assert zero_surv.capped_by == "no_positive_ev"

    # Empty ladder -> fail closed
    empty_ladder = select_optimal_pga_bid(
        gross_edge_usd_micros=50_000,
        base_fee_per_gas_wei=5_000_000,
        l1_fee_wei=500_000_000,
        win_gas=370_000,
        eth_price_micro_usdc=2_000_000_000,
        survival_ppm=900_000,
        ladder=(),
        policy=policy,
    )
    assert empty_ladder.should_bid is False
    assert empty_ladder.capped_by == "no_positive_ev"

    # Winner's curse: tiny edge vs steep revert cost and low survival
    curse = select_optimal_pga_bid(
        gross_edge_usd_micros=10_000,
        base_fee_per_gas_wei=5_000_000,
        l1_fee_wei=500_000_000,
        win_gas=370_000,
        eth_price_micro_usdc=2_000_000_000,
        survival_ppm=100_000,
        ladder=(PgaCompetitorPoint(priority_fee_wei=20_000_000, win_prob_ppm=PPM_SCALE),),
        policy=PgaBidPolicy(
            max_bid_share_ppm=900_000,
            max_priority_fee_wei=100_000_000,
            early_abort_guard_enabled=False,
        ),
    )
    assert curse.should_bid is False
    assert curse.capped_by == "no_positive_ev"
    assert curse.execution_eligible is False


def test_pga_calibrates_monotonic_ladder_from_w3000() -> None:
    if not _W3000_FILLS.is_file():
        pytest.skip(f"w3000 fills file not available at {_W3000_FILLS}")
    ladder = calibrate_pga_ladder_from_w3000(_W3000_FILLS)
    assert len(ladder) >= 5
    fees = [pt.priority_fee_wei for pt in ladder]
    probs = [pt.win_prob_ppm for pt in ladder]
    assert fees == sorted(set(fees))
    assert probs == sorted(probs)
    assert probs[0] > 0
    assert probs[-1] == PPM_SCALE
    assert all(type(pt.priority_fee_wei) is int and type(pt.win_prob_ppm) is int for pt in ladder)
