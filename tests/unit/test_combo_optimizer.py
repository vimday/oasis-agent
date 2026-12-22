import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.bridge import FastpathBridge, FastpathCallError
from oasis_agent.fastpath.combo_optimizer import (
    ComboOptimizeOptions,
    ComboRouteInput,
    ComboRouteStep,
    evaluate_combo_oos_metrics,
    optimize_combo_routes_native,
    optimize_megapack,
    optimize_two_route_combo,
    simulate_route_batch_native,
    simulate_route_batch_reference,
)
from oasis_agent.fastpath.pool_graph import PoolKind, PoolNode

USDC = "0xusdc"
WETH = "0xweth"
DAI = "0xdai"


def _v2_pool(
    pool_id: str,
    token0: str,
    token1: str,
    r0: int,
    r1: int,
    fee_pips: int = 3000,
) -> PoolNode:
    return PoolNode(
        chain_id=8453,
        pool_id=pool_id,
        kind=PoolKind.V2,
        token0=token0,
        token1=token1,
        decimals0=18,
        decimals1=18,
        fee_pips=fee_pips,
        reserve0=r0,
        reserve1=r1,
    )


def _route(
    route_id: str,
    steps: tuple[tuple[str, str], ...],
    amount_in: int,
    *,
    anchor: str = USDC,
    gas_cost: int = 0,
    failure_cost: int = 0,
    min_net: int = 1,
    warm_discount: int = 0,
    base_tx_amort: int = 0,
    estimated_gas_limit: int = 150_000,
) -> ComboRouteInput:
    return ComboRouteInput(
        route_id=route_id,
        anchor_token=anchor,
        steps=tuple(ComboRouteStep(chain_id=8453, pool_id=pid, token_in=tin) for pid, tin in steps),
        amount_in=amount_in,
        gas_cost_in_anchor=gas_cost,
        failure_cost_in_anchor=failure_cost,
        min_net_in_anchor=min_net,
        warm_pool_discount_in_anchor=warm_discount,
        base_tx_amortization_in_anchor=base_tx_amort,
        estimated_gas_limit=estimated_gas_limit,
    )


def test_ordered_vs_independent_v2_contention_and_order_dependence() -> None:
    # Pool p1 prices WETH cheap relative to p2.
    p1 = _v2_pool("p1", USDC, WETH, 1_000_000, 2_000_000, fee_pips=0)
    p2 = _v2_pool("p2", USDC, WETH, 2_000_000, 1_000_000, fee_pips=0)
    pools = (p1, p2)

    r_small = _route("small", (("p1", USDC), ("p2", WETH)), 10_000)
    r_large = _route("large", (("p1", USDC), ("p2", WETH)), 100_000)

    ab = simulate_route_batch_reference(pools, (r_small, r_large))
    ba = simulate_route_batch_reference(pools, (r_large, r_small))

    assert ab.execution_eligible is False
    # In ordered arm, route 2 sees worse reserves after route 1 consumes arb spread.
    assert ab.ordered_total_net_signed < ab.independent_total_net_signed
    assert ab.ordered_executed_count == 2
    assert ab.warm_pools_reused_total == 2
    # Different ordering produces different aggregate net.
    assert ab.ordered_total_net_signed != ba.ordered_total_net_signed


def test_negative_standalone_rescue_via_eip2929_amortization() -> None:
    # Two disjoint profitable-gross routes sharing pool p1; second route loses standalone
    # because of cold gas + base tx cost, but becomes profitable once p1 is warm + tx amortized.
    p1 = _v2_pool("p1", USDC, WETH, 1_000_000, 1_500_000, fee_pips=0)
    p2 = _v2_pool("p2", USDC, WETH, 1_500_000, 1_000_000, fee_pips=0)
    pools = (p1, p2)

    r1 = _route("r1", (("p1", USDC), ("p2", WETH)), 5_000, gas_cost=2_000)
    r2 = _route(
        "r2",
        (("p1", USDC), ("p2", WETH)),
        5_000,
        gas_cost=7_000,
        warm_discount=2_000,
        base_tx_amort=2_000,
    )

    solo2 = simulate_route_batch_reference(pools, (r2,))
    assert solo2.ordered_outcomes[0].status == "below_min_net"

    # With rescue disabled, only r1 is chosen.
    no_rescue = optimize_two_route_combo(
        pools, (r1, r2), allow_conditional_negative_standalone=False
    )
    assert no_rescue.selected_route_ids == ("r1",)

    # With rescue enabled, (r1, r2) beats r1 alone!
    with_rescue = optimize_two_route_combo(
        pools, (r1, r2), allow_conditional_negative_standalone=True
    )
    assert with_rescue.execution_eligible is False
    assert with_rescue.selected_route_ids == ("r1", "r2")
    assert with_rescue.incremental_net_over_best_standalone > 0


def test_negative_standalone_rescue_via_pool_state_mutation() -> None:
    # p1 starts balanced (1M / 1M) and p2 is cheap (1M / 2M).
    # r1 (200k) buys WETH on p2 and sells on p1 (+50k standalone), slightly overshooting
    # equilibrium so reverse r2 (USDC->p1->WETH->p2->USDC) flips from negative standalone
    # to positive conditional!
    p1 = _v2_pool("p1", USDC, WETH, 1_000_000, 1_000_000, fee_pips=0)
    p2 = _v2_pool("p2", USDC, WETH, 1_000_000, 2_000_000, fee_pips=0)
    pools = (p1, p2)

    r1 = _route("r1", (("p2", USDC), ("p1", WETH)), 200_000, gas_cost=0, min_net=1)
    r2 = _route("r2", (("p1", USDC), ("p2", WETH)), 20_000, gas_cost=0, min_net=1)

    solo1 = simulate_route_batch_reference(pools, (r1,))
    assert solo1.ordered_outcomes[0].net_profit_signed > 0
    solo2 = simulate_route_batch_reference(pools, (r2,))
    assert solo2.ordered_outcomes[0].net_profit_signed < 0
    assert solo2.ordered_outcomes[0].status == "below_min_net"

    combo = optimize_two_route_combo(pools, (r1, r2), allow_conditional_negative_standalone=True)
    assert combo.selected_route_ids == ("r1", "r2")
    assert combo.incremental_net_over_best_standalone > 0


def test_aerodrome_stable_and_revert_leaves_state_unchanged() -> None:
    stable = PoolNode(
        chain_id=8453,
        pool_id="s1",
        kind=PoolKind.AERODROME_STABLE,
        token0=USDC,
        token1=DAI,
        decimals0=6,
        decimals1=18,
        fee_pips=400,
        reserve0=1_000_000 * 10**6,
        reserve1=1_000_000 * 10**18,
    )
    # Missing pool triggers revert at hop 1; pool state and warm set stay untouched.
    v2_a = _v2_pool("va", USDC, WETH, 1_000_000, 2_000_000, fee_pips=0)
    v2_b = _v2_pool("vb", USDC, WETH, 2_000_000, 1_000_000, fee_pips=0)
    stable_pair = _route("st", (("s1", USDC), ("s1", DAI)), 10_000 * 10**6, min_net=-(10**18))
    rep_stable = simulate_route_batch_reference((stable,), (stable_pair,))
    assert rep_stable.ordered_outcomes[0].status == "executed"
    assert rep_stable.ordered_outcomes[0].amount_out < 10_000 * 10**6

    r_revert = _route(
        "rev",
        (("va", USDC), ("missing", WETH)),
        10_000,
        failure_cost=123,
        min_net=1,
    )
    r_ok = _route("ok", (("va", USDC), ("vb", WETH)), 10_000, min_net=1)
    # Force valid last pool by placing valid step that triggers revert inside CL without hook.
    cl_pool = PoolNode(
        chain_id=8453,
        pool_id="cl1",
        kind=PoolKind.V3,
        token0=USDC,
        token1=WETH,
        decimals0=18,
        decimals1=18,
        fee_pips=500,
        sqrt_price_x96=2**96,
        tick=0,
        liquidity=10**18,
    )
    r_cl_rev = _route("cl_rev", (("va", USDC), ("cl1", WETH)), 10_000, failure_cost=55)
    # Route fails on hop 1 (no cl_apply_fn), so va reserves and warm set stay clean for r_ok.
    rep = simulate_route_batch_reference((v2_a, v2_b, cl_pool), (r_cl_rev, r_ok))
    assert rep.ordered_outcomes[0].status == "reverted"
    assert rep.ordered_outcomes[0].failure_hop == 1
    assert rep.ordered_outcomes[0].net_profit_signed == -55
    assert rep.ordered_outcomes[1].status == "executed"
    assert rep.ordered_outcomes[1].warm_pools_reused == 0
    assert (
        rep.ordered_outcomes[1].net_profit_signed == rep.independent_outcomes[1].net_profit_signed
    )
    with pytest.raises(ValueError):
        simulate_route_batch_reference((v2_a, v2_b), (r_revert,))


def test_megapack_limits_and_cancel_event() -> None:
    p1 = _v2_pool("p1", USDC, WETH, 1_000_000, 1_500_000, fee_pips=0)
    p2 = _v2_pool("p2", USDC, WETH, 1_500_000, 1_000_000, fee_pips=0)
    p3 = _v2_pool("p3", USDC, DAI, 1_000_000, 1_500_000, fee_pips=0)
    p4 = _v2_pool("p4", USDC, DAI, 1_500_000, 1_000_000, fee_pips=0)
    pools = (p1, p2, p3, p4)

    r1 = _route("r1", (("p1", USDC), ("p2", WETH)), 10_000, estimated_gas_limit=150_000)
    r2 = _route("r2", (("p3", USDC), ("p4", DAI)), 10_000, estimated_gas_limit=150_000)
    r3 = _route("r3", (("p1", USDC), ("p2", WETH)), 5_000, estimated_gas_limit=150_000)

    # Hop limit = 3 allows only one 2-hop route.
    limited_hops = optimize_megapack(
        pools, (r1, r2, r3), ComboOptimizeOptions(max_bundle_size=4, max_total_hops=3)
    )
    assert len(limited_hops.selected_route_ids) == 1
    assert limited_hops.total_hops == 2

    # Gas limit = 320_000 allows 2 routes, forbids 3.
    limited_gas = optimize_megapack(
        pools,
        (r1, r2, r3),
        ComboOptimizeOptions(max_bundle_size=4, max_total_hops=16, max_gas_limit=320_000),
    )
    assert len(limited_gas.selected_route_ids) == 2
    assert limited_gas.total_gas_limit <= 320_000

    # Pre-set cancel event aborts cleanly.
    cancel = threading.Event()
    cancel.set()
    cancelled = optimize_megapack(pools, (r1, r2, r3), cancel_event=cancel)
    assert cancelled.cancelled is True
    assert cancelled.selected_route_ids == ()
    assert cancelled.execution_eligible is False


class _FakeBridge(FastpathBridge):
    def __init__(self, caps: list[str]) -> None:
        self._caps = caps
        self.commands: list[dict[str, Any]] = []

    @property
    def lib_path(self) -> Path:
        return Path("/fake/liboasis_core.dylib")

    def eval_json(self, command: Mapping[str, object]) -> dict[str, Any]:
        cmd = dict(command)
        self.commands.append(cmd)
        if cmd["cmd"] == "graph_session_capabilities":
            return {"capabilities": self._caps}
        report = {
            "ordered_outcomes": [
                {
                    "route_id": "r1",
                    "status": "executed",
                    "hops": [
                        {
                            "pool_id": "p1",
                            "kind": "V2",
                            "token_in": USDC,
                            "token_out": WETH,
                            "amount_in": "100",
                            "amount_out": "200",
                        }
                    ],
                    "amount_in": "100",
                    "amount_out": "120",
                    "gross_profit_signed": "20",
                    "effective_cost": "5",
                    "net_profit_signed": "15",
                    "failure_hop": None,
                    "cold_pools_touched": 2,
                    "warm_pools_reused": 0,
                }
            ],
            "independent_outcomes": [],
            "ordered_total_net_signed": "15",
            "independent_total_net_signed": "15",
            "ordered_executed_count": 1,
            "warm_pools_reused_total": 0,
            "elapsed_ns": 1234,
        }
        if cmd["cmd"] == "simulate_route_batch":
            return report
        if cmd["cmd"] == "optimize_combo_routes":
            return {
                "selected_route_ids": ["r1"],
                "ordered_report": report,
                "best_standalone_route_id": "r1",
                "best_standalone_net_signed": "15",
                "incremental_net_signed": "0",
                "conflict_component_count": 1,
                "evals_used": 1,
                "elapsed_ns": 2000,
            }
        raise AssertionError(f"unexpected command: {cmd}")


def test_native_ffi_wrappers_match_rust_wire_contract() -> None:
    p1 = _v2_pool("p1", USDC, WETH, 1_000_000, 1_500_000)
    r1 = _route("r1", (("p1", USDC), ("p1", WETH)), 100, estimated_gas_limit=180_000)

    missing_cap = _FakeBridge(caps=["graph_session_v1"])
    with pytest.raises(FastpathCallError):
        simulate_route_batch_native(missing_cap, (p1,), (r1,))

    bridge = _FakeBridge(caps=["stateful_batch_simulation", "combo_route_optimization"])
    sim_rep = simulate_route_batch_native(bridge, (p1,), (r1,))
    assert sim_rep.ordered_total_net_signed == 15
    assert sim_rep.execution_eligible is False

    # Ensure Rust deny_unknown_fields won't reject local-only estimated_gas_limit.
    sent_route = bridge.commands[1]["routes"][0]
    assert "estimated_gas_limit" not in sent_route
    assert set(sent_route.keys()) == {
        "route_id",
        "anchor_token",
        "steps",
        "amount_in",
        "gas_cost_in_anchor",
        "failure_cost_in_anchor",
        "min_net_in_anchor",
        "warm_pool_discount_in_anchor",
        "base_tx_amortization_in_anchor",
    }

    opt_rep = optimize_combo_routes_native(bridge, (p1,), (r1,), ComboOptimizeOptions())
    assert opt_rep.selected_route_ids == ("r1",)
    assert opt_rep.total_gas_limit == 180_000
    assert opt_rep.execution_eligible is False


def test_evaluate_combo_oos_metrics_exact_integers() -> None:
    combo = [10, -4, -6, 15, -20, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5]
    standalone = [8, -4, -6, 10, -20, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5]
    metrics = evaluate_combo_oos_metrics(combo, standalone)
    assert metrics.execution_eligible is False
    assert metrics.block_count == 20
    assert metrics.total_combo_net == sum(combo)
    assert metrics.total_standalone_net == sum(standalone)
    assert metrics.incremental_gain == 7
    # Peak after block 3 (idx 3): 10 - 4 - 6 + 15 = 15; then -20 -> equity -5 => drawdown 20.
    assert metrics.max_drawdown == 20
    assert metrics.worst_5pct_tail_loss == 20
    assert metrics.positive_block_count == 17

    with pytest.raises(TypeError):
        evaluate_combo_oos_metrics([1.5], [1])  # type: ignore[list-item]
    with pytest.raises(ValueError):
        evaluate_combo_oos_metrics([], [])
