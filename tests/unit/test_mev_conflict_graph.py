"""Unit tests for shared-pool conflict graphs and MWIS selection."""

from __future__ import annotations

from pathlib import Path

import pytest

from oasis_agent.fastpath.conflict_graph import (
    ConflictNode,
    analyze_retained_base_w3000_conflicts,
    build_conflict_graph,
)

_RETAINED_W3000_PROBE = Path(
    "/Users/metaverse/funspace/oasis-agent/reports/research/"
    "base-log-probe-w3000-20261129/summary.json"
)


def _node(cid: str, pools: tuple[str, ...], weight: int) -> ConflictNode:
    return ConflictNode(
        candidate_id=cid,
        route_key=f"route:{cid}",
        anchor_token="usdc",
        pool_ids=frozenset(pools),
        hop_count=len(pools),
        net_profit_usd_micros=weight,
        ev_usd_micros=weight,
    )


def test_disjoint_components() -> None:
    report = build_conflict_graph(
        (
            _node("a", ("p1", "p2"), 100),
            _node("b", ("p3", "p4"), 250),
        )
    )
    assert report.total_nodes == 2
    assert report.distinct_pool_combos == 2
    assert report.component_count == 2
    assert report.total_edges == 0
    assert report.independent_mwis_count == 2
    assert report.total_mwis_weight_usd_micros == 350


def test_clique_and_star_common_pool() -> None:
    star = build_conflict_graph(
        (
            _node("a", ("hub", "p1"), 50),
            _node("b", ("hub", "p2"), 120),
            _node("c", ("hub", "p3"), 80),
        )
    )
    assert star.component_count == 1
    assert star.total_edges == 3
    comp = star.components[0]
    assert comp.common_pools == frozenset({"hub"})
    assert comp.mwis_node_ids == ("b",)
    assert comp.mwis_weight_usd_micros == 120
    assert comp.mwis_exact is True


def test_exact_mwis_beats_greedy_myopic_pick() -> None:
    # Center node "mid" has weight 100 and conflicts with both "left" (60) and "right" (60).
    # Greedy picks "mid" (100); exact MWIS picks {"left", "right"} (120).
    nodes = (
        _node("mid", ("p1", "p2"), 100),
        _node("left", ("p1", "p3"), 60),
        _node("right", ("p2", "p4"), 60),
    )
    exact_report = build_conflict_graph(nodes, exact_mwis_limit=24)
    assert exact_report.components[0].mwis_exact is True
    assert exact_report.components[0].mwis_node_ids == ("left", "right")
    assert exact_report.components[0].mwis_weight_usd_micros == 120

    greedy_report = build_conflict_graph(nodes, exact_mwis_limit=2)
    assert greedy_report.components[0].mwis_exact is False
    assert greedy_report.components[0].mwis_node_ids == ("mid",)
    assert greedy_report.components[0].mwis_weight_usd_micros == 100


def test_nonpositive_nodes_excluded_from_mwis() -> None:
    report = build_conflict_graph(
        (
            _node("neg", ("hub", "p1"), -50),
            _node("zero", ("hub", "p2"), 0),
            _node("pos", ("hub", "p3"), 10),
        )
    )
    assert report.components[0].mwis_node_ids == ("pos",)
    assert report.components[0].mwis_weight_usd_micros == 10

    all_nonpos = build_conflict_graph(
        (
            _node("neg1", ("p1",), -5),
            _node("zero1", ("p2",), 0),
        )
    )
    assert all_nonpos.independent_mwis_count == 0
    assert all_nonpos.total_mwis_weight_usd_micros == 0


def test_duplicate_candidate_id_rejected() -> None:
    with pytest.raises(ValueError, match="duplicate candidate_id"):
        build_conflict_graph((_node("dup", ("p1",), 10), _node("dup", ("p2",), 20)))


@pytest.mark.skipif(
    not _RETAINED_W3000_PROBE.is_file(), reason="retained w3000 artifact unavailable"
)
def test_analyze_retained_base_w3000_conflicts() -> None:
    analysis = analyze_retained_base_w3000_conflicts(_RETAINED_W3000_PROBE)
    assert analysis["positive_height_count"] == 36
    highlights = analysis["highlights"]
    assert isinstance(highlights, dict)
    assert set(highlights.keys()) == {"63622325", "63623165", "63623336"}
