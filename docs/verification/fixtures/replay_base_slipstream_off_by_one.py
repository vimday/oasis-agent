"""Re-read two Slipstream pools at the exact probed hashes and re-quote the mismatched hop.

The 3,000-head shadow window had two H probes where the local model was one base unit higher
than the pool on a Slipstream middle hop. This reads slot0, liquidity, fee and depth again on the
same block hash, quotes the hop with the same Rust model, and runs the read-only probe on that
single hop with the same input. If the fresh-state quote still differs, the bug is in the math;
if it matches, the log-advanced state had drifted. Every request is reserved on a new ledger
first. Nothing is signed.
"""

import argparse
import json
from pathlib import Path

import httpx
import run_base_log_state_shadow as shadow

from oasis_agent.fastpath.base_log_state import depth_node
from oasis_agent.fastpath.pool_graph import quote_pool
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget

POLICIES = (BudgetPolicy("probe", 24, 250),)
RUN = Path("reports/research/base-log-probe-w3000-20261129")
ROSTER = Path("reports/research/base-pool-identity-20261129/expanded_roster.json")
CASES = (
    # height, mismatched hop index
    (63622325, 0),
    (63623336, 1),
)


def spec_for(pool_id: str) -> shadow.DiscoveredPool:
    rows = json.loads(ROSTER.read_bytes())["pool_specs"]
    (row,) = (r for r in rows if r["pool_id"] == pool_id)
    fields = {k: row[k] for k in shadow.DiscoveredPool.__dataclass_fields__}
    fields["kind"] = shadow.PoolKind(fields["kind"])
    return shadow.DiscoveredPool(**fields)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    root: Path = args.root
    (root / "rpc").mkdir(parents=True)
    with RpcBudget(root / "original.sqlite3", POLICIES):
        pass
    runtime = shadow.PROBE_RUNTIME.read_text().strip()
    if sha256_hex(runtime.encode()) != shadow.PROBE_RUNTIME_SHA256:
        raise RuntimeError("probe runtime changed")
    probes = {
        p["height"]: p
        for p in json.loads((RUN / "summary.json").read_bytes())["probes"]
        if p["stage"] == "H"
    }
    rows = []
    with httpx.Client(timeout=10, trust_env=False, follow_redirects=False) as client:
        lane = shadow.Lane(root, "probe", POLICIES, client)
        for height, index in CASES:
            p = probes[height]
            specs = tuple(spec_for(pool) for pool, _ in p["hops"])
            nodes, spacings, _ = shadow.pinned_read(lane, specs, p["hash"], height)
            depths = shadow.depth_read(lane, nodes, spacings, p["hash"])
            hops = []
            for i, (pool, token_in) in enumerate(p["hops"]):
                node = nodes[pool]
                if pool in depths:
                    node = depth_node(
                        node,
                        sqrt_price_x96=node.sqrt_price_x96,
                        tick=node.tick,
                        liquidity=node.liquidity,
                        depth=depths[pool],
                        height=height,
                    )
                amount = int(p["amount_in"]) if i == 0 else int(p["onchain_outputs"][i - 1])
                fresh = quote_pool(node, token_in, amount).amount_out
                hops.append(
                    {
                        "pool": pool,
                        "token_in": token_in,
                        "amount_in": str(amount),
                        "fresh_local_out": str(fresh),
                        "window_local_out": p["local_outputs"][i],
                        "onchain_out": p["onchain_outputs"][i],
                        "node": node.to_wire() if i == index else None,
                    }
                )
            pool, token_in = p["hops"][index]
            single, gas = shadow.probe_call(
                lane, runtime, [(pool, token_in)], int(hops[index]["amount_in"]), p["hash"]
            )
            rows.append(
                {
                    "height": height,
                    "hash": p["hash"],
                    "mismatched_hop": index,
                    "hops": hops,
                    "single_hop_onchain_out": str(single[0]),
                    "single_hop_gas": gas[0],
                }
            )
            print(height, [(h["fresh_local_out"], h["onchain_out"]) for h in hops], single)
    with RpcBudget(root / "original.sqlite3", POLICIES, read_only=True) as budget:
        counts = budget.counts()
    out = {
        "schema": "oasis.base-slipstream-off-by-one.v1",
        "run_summary_sha256": sha256_hex((RUN / "summary.json").read_bytes()),
        "roster_sha256": sha256_hex(ROSTER.read_bytes()),
        "source_sha256": sha256_hex(Path(__file__).read_bytes()),
        "rows": rows,
        "ledger": counts,
        "usd": 0,
    }
    (root / "summary.json").write_bytes(canonical_json(out))


if __name__ == "__main__":
    main()
