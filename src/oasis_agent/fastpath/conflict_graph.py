"""Shared-pool conflict graph and maximum-weight independent set (MWIS) selection."""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from .bridge import require_int

_BASE_WETH_ADDRESS: Final[str] = "0x4200000000000000000000000000000000000006"
_BASE_USDC_ADDRESS: Final[str] = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
HIGHLIGHT_HEIGHTS: Final[tuple[int, ...]] = (63622325, 63623165, 63623336)

WeightField = Literal["ev_usd_micros", "net_profit_usd_micros"]


def _check_int(value: object, name: str, *, non_negative: bool = False) -> int:
    return require_int(value, name, non_negative=non_negative)  # type: ignore[arg-type]


def _parse_int_field(value: object, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        return int(value.strip(), 10)
    raise ValueError(f"{name} must be an integer or base-10 string")


@dataclass(frozen=True, slots=True)
class ConflictNode:
    """Single arbitrage candidate node in a shared-pool conflict graph."""

    candidate_id: str
    route_key: str
    anchor_token: str
    pool_ids: frozenset[str]
    hop_count: int
    net_profit_usd_micros: int
    ev_usd_micros: int

    def __post_init__(self) -> None:
        if not isinstance(self.candidate_id, str) or not self.candidate_id.strip():
            raise ValueError("candidate_id must be a non-empty string")
        if not isinstance(self.route_key, str) or not self.route_key.strip():
            raise ValueError("route_key must be a non-empty string")
        if not isinstance(self.anchor_token, str) or not self.anchor_token.strip():
            raise ValueError("anchor_token must be a non-empty string")
        if not self.pool_ids or any(not isinstance(p, str) or not p.strip() for p in self.pool_ids):
            raise ValueError("pool_ids must be a non-empty frozenset of non-empty strings")
        hops = _check_int(self.hop_count, "hop_count", non_negative=True)
        if hops <= 0:
            raise ValueError("hop_count must be positive")
        _check_int(self.net_profit_usd_micros, "net_profit_usd_micros")
        _check_int(self.ev_usd_micros, "ev_usd_micros")
        object.__setattr__(self, "candidate_id", self.candidate_id.strip())
        object.__setattr__(self, "route_key", self.route_key.strip())
        object.__setattr__(self, "anchor_token", self.anchor_token.strip().lower())
        object.__setattr__(self, "pool_ids", frozenset(p.strip().lower() for p in self.pool_ids))


@dataclass(frozen=True, slots=True)
class ConflictComponent:
    """Connected component of pool-conflicting candidates and its MWIS solution."""

    component_id: int
    node_ids: tuple[str, ...]
    union_pools: frozenset[str]
    common_pools: frozenset[str]
    edge_count: int
    mwis_node_ids: tuple[str, ...]
    mwis_weight_usd_micros: int
    mwis_exact: bool


@dataclass(frozen=True, slots=True)
class ConflictGraphReport:
    """Summary of conflict structure and independent opportunities across candidates."""

    total_nodes: int
    distinct_pool_combos: int
    component_count: int
    total_edges: int
    independent_mwis_count: int
    total_mwis_weight_usd_micros: int
    components: tuple[ConflictComponent, ...]


def _node_weight(node: ConflictNode, weight_field: WeightField) -> int:
    if weight_field == "ev_usd_micros":
        return node.ev_usd_micros
    if weight_field == "net_profit_usd_micros":
        return node.net_profit_usd_micros
    raise ValueError(f"unsupported weight_field: {weight_field!r}")


def _solve_mwis_exact(
    eligible: Sequence[ConflictNode],
    weights: Sequence[int],
) -> tuple[tuple[str, ...], int]:
    """Exact branch-and-bound MWIS solver using integer bitmasks."""
    n = len(eligible)
    if n == 0:
        return (), 0

    # Order descending by weight then candidate_id for fast pruning.
    order = sorted(range(n), key=lambda i: (-weights[i], eligible[i].candidate_id))
    ordered_nodes = [eligible[i] for i in order]
    ordered_weights = [weights[i] for i in order]

    adj_mask = [0] * n
    for i in range(n):
        pools_i = ordered_nodes[i].pool_ids
        for j in range(i + 1, n):
            if pools_i & ordered_nodes[j].pool_ids:
                adj_mask[i] |= 1 << j
                adj_mask[j] |= 1 << i

    suffix_sum = [0] * (n + 1)
    for i in range(n - 1, -1, -1):
        suffix_sum[i] = suffix_sum[i + 1] + ordered_weights[i]

    best_weight = 0
    best_mask = 0
    best_ids: tuple[str, ...] = ()

    def _search(idx: int, avail_mask: int, chosen_mask: int, cur_weight: int) -> None:
        nonlocal best_weight, best_mask, best_ids
        if cur_weight > best_weight:
            best_weight = cur_weight
            best_mask = chosen_mask
            best_ids = tuple(
                sorted(ordered_nodes[i].candidate_id for i in range(n) if chosen_mask & (1 << i))
            )
        elif cur_weight == best_weight and cur_weight > 0:
            candidate_ids = tuple(
                sorted(ordered_nodes[i].candidate_id for i in range(n) if chosen_mask & (1 << i))
            )
            if not best_ids or (len(candidate_ids), candidate_ids) < (len(best_ids), best_ids):
                best_mask = chosen_mask
                best_ids = candidate_ids

        if idx >= n or avail_mask == 0:
            return

        # Tight upper bound: sum of weights of remaining available nodes.
        upper = cur_weight
        rem = avail_mask
        while rem:
            lsb = rem & -rem
            bit_idx = lsb.bit_length() - 1
            upper += ordered_weights[bit_idx]
            rem ^= lsb
        if upper < best_weight:
            return
        if upper == best_weight and best_weight > 0:
            # Cannot strictly beat current weight; skip when remaining bound cannot improve.
            return

        # Advance to next available node >= idx.
        rem_idx = avail_mask >> idx
        if rem_idx == 0:
            return
        next_idx = idx + (rem_idx & -rem_idx).bit_length() - 1
        bit = 1 << next_idx

        # Branch 1: include next_idx (exclude itself and all neighbors).
        _search(
            next_idx + 1,
            avail_mask & ~bit & ~adj_mask[next_idx],
            chosen_mask | bit,
            cur_weight + ordered_weights[next_idx],
        )

        # Branch 2: exclude next_idx.
        _search(
            next_idx + 1,
            avail_mask & ~bit,
            chosen_mask,
            cur_weight,
        )

    _search(0, (1 << n) - 1, 0, 0)
    del best_mask
    return best_ids, best_weight


def _solve_mwis_greedy(
    eligible: Sequence[ConflictNode],
    weights: Sequence[int],
) -> tuple[tuple[str, ...], int]:
    """Deterministic descending-weight greedy independent set fallback."""
    order = sorted(range(len(eligible)), key=lambda i: (-weights[i], eligible[i].candidate_id))
    used_pools: set[str] = set()
    chosen_ids: list[str] = []
    total_weight = 0
    for idx in order:
        node = eligible[idx]
        if used_pools & node.pool_ids:
            continue
        used_pools.update(node.pool_ids)
        chosen_ids.append(node.candidate_id)
        total_weight += weights[idx]
    return tuple(sorted(chosen_ids)), total_weight


def build_conflict_graph(
    nodes: Sequence[ConflictNode],
    *,
    exact_mwis_limit: int = 24,
    weight_field: WeightField = "ev_usd_micros",
) -> ConflictGraphReport:
    """Build pool-overlap conflict graph and compute per-component MWIS selections."""
    checked_limit = _check_int(exact_mwis_limit, "exact_mwis_limit", non_negative=True)
    if weight_field not in ("ev_usd_micros", "net_profit_usd_micros"):
        raise ValueError(f"unsupported weight_field: {weight_field!r}")

    seen_ids: set[str] = set()
    for node in nodes:
        if not isinstance(node, ConflictNode):
            raise TypeError("nodes must contain ConflictNode instances")
        if node.candidate_id in seen_ids:
            raise ValueError(f"duplicate candidate_id: {node.candidate_id!r}")
        seen_ids.add(node.candidate_id)

    n = len(nodes)
    distinct_combos = len({node.pool_ids for node in nodes})
    if n == 0:
        return ConflictGraphReport(
            total_nodes=0,
            distinct_pool_combos=0,
            component_count=0,
            total_edges=0,
            independent_mwis_count=0,
            total_mwis_weight_usd_micros=0,
            components=(),
        )

    adj: list[list[int]] = [[] for _ in range(n)]
    total_edges = 0
    for i in range(n):
        pools_i = nodes[i].pool_ids
        for j in range(i + 1, n):
            if pools_i & nodes[j].pool_ids:
                adj[i].append(j)
                adj[j].append(i)
                total_edges += 1

    visited = [False] * n
    raw_components: list[ConflictComponent] = []
    for start in range(n):
        if visited[start]:
            continue
        queue: deque[int] = deque([start])
        visited[start] = True
        comp_indices: list[int] = []
        while queue:
            cur = queue.popleft()
            comp_indices.append(cur)
            for nxt in adj[cur]:
                if not visited[nxt]:
                    visited[nxt] = True
                    queue.append(nxt)

        comp_nodes = [nodes[i] for i in comp_indices]
        comp_node_ids = tuple(sorted(node.candidate_id for node in comp_nodes))
        union_pools = frozenset().union(*(node.pool_ids for node in comp_nodes))
        common_pools = frozenset(comp_nodes[0].pool_ids).intersection(
            *(node.pool_ids for node in comp_nodes[1:])
        )
        comp_edge_count = sum(len(adj[i]) for i in comp_indices) // 2

        eligible_nodes: list[ConflictNode] = []
        eligible_weights: list[int] = []
        for node in comp_nodes:
            weight = _node_weight(node, weight_field)
            if weight > 0:
                eligible_nodes.append(node)
                eligible_weights.append(weight)

        use_exact = len(comp_nodes) <= checked_limit
        if use_exact:
            mwis_ids, mwis_weight = _solve_mwis_exact(eligible_nodes, eligible_weights)
        else:
            mwis_ids, mwis_weight = _solve_mwis_greedy(eligible_nodes, eligible_weights)

        raw_components.append(
            ConflictComponent(
                component_id=0,
                node_ids=comp_node_ids,
                union_pools=union_pools,
                common_pools=common_pools,
                edge_count=comp_edge_count,
                mwis_node_ids=mwis_ids,
                mwis_weight_usd_micros=mwis_weight,
                mwis_exact=use_exact,
            )
        )

    raw_components.sort(key=lambda c: (-c.mwis_weight_usd_micros, c.node_ids))
    components = tuple(
        ConflictComponent(
            component_id=idx,
            node_ids=c.node_ids,
            union_pools=c.union_pools,
            common_pools=c.common_pools,
            edge_count=c.edge_count,
            mwis_node_ids=c.mwis_node_ids,
            mwis_weight_usd_micros=c.mwis_weight_usd_micros,
            mwis_exact=c.mwis_exact,
        )
        for idx, c in enumerate(raw_components)
    )

    return ConflictGraphReport(
        total_nodes=n,
        distinct_pool_combos=distinct_combos,
        component_count=len(components),
        total_edges=total_edges,
        independent_mwis_count=sum(len(c.mwis_node_ids) for c in components),
        total_mwis_weight_usd_micros=sum(c.mwis_weight_usd_micros for c in components),
        components=components,
    )


def _nearest_eth_price(height: int, prices_by_height: Mapping[int, int]) -> int:
    if height in prices_by_height:
        return prices_by_height[height]
    best_height = min(prices_by_height, key=lambda h: (abs(h - height), h))
    return prices_by_height[best_height]


def _raw_net_to_usd_micros(raw_net: int, anchor: str, eth_price_micro_usdc: int) -> int:
    norm = anchor.strip().lower()
    if norm == "usdc" or norm == _BASE_USDC_ADDRESS:
        return raw_net
    if norm == "weth" or norm == _BASE_WETH_ADDRESS:
        return (raw_net * eth_price_micro_usdc) // 10**18
    raise ValueError(f"unsupported anchor token: {anchor!r}")


def _serialize_report(height: int, report: ConflictGraphReport) -> dict[str, object]:
    universal_shared = (
        sorted(report.components[0].common_pools) if report.component_count == 1 else []
    )
    return {
        "height": height,
        "total_nodes": report.total_nodes,
        "distinct_pool_combos": report.distinct_pool_combos,
        "component_count": report.component_count,
        "total_edges": report.total_edges,
        "independent_mwis_count": report.independent_mwis_count,
        "total_mwis_weight_usd_micros": report.total_mwis_weight_usd_micros,
        "all_components_exact": all(c.mwis_exact for c in report.components),
        "universal_common_pools": universal_shared,
        "components": [
            {
                "component_id": c.component_id,
                "node_count": len(c.node_ids),
                "union_pool_count": len(c.union_pools),
                "common_pools": sorted(c.common_pools),
                "edge_count": c.edge_count,
                "mwis_node_ids": list(c.mwis_node_ids),
                "mwis_weight_usd_micros": c.mwis_weight_usd_micros,
                "mwis_exact": c.mwis_exact,
            }
            for c in report.components
        ],
    }


def analyze_retained_base_w3000_conflicts(
    probe_summary_path: Path,
    *,
    exact_mwis_limit: int = 24,
) -> dict[str, object]:
    """Analyze shared-pool conflicts across all positive heights in a w3000 probe summary."""
    raw = json.loads(probe_summary_path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError("probe summary JSON root must be an object")
    positives = raw.get("positives")
    probes = raw.get("probes")
    if not isinstance(positives, list) or not isinstance(probes, list):
        raise ValueError("probe summary must contain 'positives' and 'probes' lists")

    prices_by_height: dict[int, int] = {}
    for entry in probes:
        if not isinstance(entry, Mapping):
            continue
        height = _check_int(entry["height"], "probe.height", non_negative=True)
        prices_by_height[height] = _parse_int_field(
            entry["eth_price_micro_usdc"], "eth_price_micro_usdc"
        )
    if not prices_by_height:
        raise ValueError("probe summary contains no eth_price_micro_usdc quotes")

    by_height: dict[int, list[Mapping[str, object]]] = {}
    for pos in positives:
        if not isinstance(pos, Mapping):
            continue
        height = _check_int(pos["height"], "positive.height", non_negative=True)
        by_height.setdefault(height, []).append(pos)

    per_height: list[dict[str, object]] = []
    highlights: dict[str, dict[str, object]] = {}
    total_raw_candidates = 0
    total_distinct_combos = 0
    total_components = 0
    total_independent_mwis = 0
    single_component_heights = 0
    heights_with_universal_pool = 0

    for height in sorted(by_height):
        entries = by_height[height]
        eth_px = _nearest_eth_price(height, prices_by_height)
        nodes: list[ConflictNode] = []
        for idx, entry in enumerate(entries):
            pools_raw = entry.get("pools")
            if not isinstance(pools_raw, list) or not pools_raw:
                raise ValueError(f"positive at height {height} missing pools list")
            pool_ids = frozenset(str(p).lower() for p in pools_raw)
            anchor = str(entry["anchor"]).lower()
            raw_net = _parse_int_field(entry["net"], "positive.net")
            net_usd = _raw_net_to_usd_micros(raw_net, anchor, eth_px)
            route_key = f"{height}:{anchor}:{'->'.join(str(p).lower() for p in pools_raw)}"
            nodes.append(
                ConflictNode(
                    candidate_id=f"{height}:{idx}:{anchor}",
                    route_key=route_key,
                    anchor_token=anchor,
                    pool_ids=pool_ids,
                    hop_count=len(pools_raw),
                    net_profit_usd_micros=net_usd,
                    ev_usd_micros=net_usd,
                )
            )
        report = build_conflict_graph(
            nodes,
            exact_mwis_limit=exact_mwis_limit,
            weight_field="net_profit_usd_micros",
        )
        serialized = _serialize_report(height, report)
        per_height.append(serialized)
        total_raw_candidates += report.total_nodes
        total_distinct_combos += report.distinct_pool_combos
        total_components += report.component_count
        total_independent_mwis += report.independent_mwis_count
        if report.component_count == 1:
            single_component_heights += 1
            if report.components[0].common_pools:
                heights_with_universal_pool += 1
        if height in HIGHLIGHT_HEIGHTS:
            highlights[str(height)] = serialized

    return {
        "schema": "oasis.conflict-graph-analysis.v1",
        "probe_summary_path": str(probe_summary_path),
        "positive_height_count": len(per_height),
        "total_raw_candidates": total_raw_candidates,
        "total_distinct_pool_combos": total_distinct_combos,
        "total_components": total_components,
        "total_independent_mwis": total_independent_mwis,
        "single_component_heights": single_component_heights,
        "heights_with_universal_pool": heights_with_universal_pool,
        "highlights": highlights,
        "per_height": per_height,
    }
