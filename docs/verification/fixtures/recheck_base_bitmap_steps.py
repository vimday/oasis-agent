"""Re-quote every retained H probe hop with TickBitmap word steps on hash-pinned state.

For each H probe in one or more retained shadow runs, reads pool state and depth on the probed
block hash, then quotes every hop locally twice from the probe's on-chain hop input: once with the
listed-tick walk and once with word-edge steps. Both are compared to the retained on-chain hop
output. No probe call is made, so the only requests are three pinned Multicalls per height (state,
bitmap words, ticks). Every request is reserved on a new ledger first. Nothing is signed.
"""

import argparse
import json
from dataclasses import replace
from pathlib import Path

import httpx
import run_base_log_state_shadow as shadow
from replay_base_slipstream_off_by_one import spec_for

from oasis_agent.fastpath.base_log_state import depth_node
from oasis_agent.fastpath.pool_graph import quote_pool
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget

MAX_HEIGHTS = 40
POLICIES = (BudgetPolicy("probe", MAX_HEIGHTS * 4, 250),)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("runs", type=Path, nargs="+")
    args = parser.parse_args()
    root: Path = args.root
    jobs = []
    for run in args.runs:
        probes = json.loads((run / "summary.json").read_bytes())["probes"]
        jobs.extend((run, p) for p in probes if p["stage"] == "H" and "onchain_outputs" in p)
    if len(jobs) > MAX_HEIGHTS:
        raise RuntimeError("too many probed heights for the request cap")
    (root / "rpc").mkdir(parents=True)
    with RpcBudget(root / "original.sqlite3", POLICIES):
        pass
    rows = []
    with httpx.Client(timeout=10, trust_env=False, follow_redirects=False) as client:
        lane = shadow.Lane(root, "probe", POLICIES, client)
        for run, p in jobs:
            height = p["height"]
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
                listed = quote_pool(replace(node, bitmap_tick_spacing=None), token_in, amount)
                stepped = quote_pool(node, token_in, amount)
                hops.append(
                    {
                        "pool": pool,
                        "kind": node.kind.value,
                        "bitmap_tick_spacing": node.bitmap_tick_spacing,
                        "amount_in": str(amount),
                        "listed_out": str(listed.amount_out),
                        "stepped_out": str(stepped.amount_out),
                        "onchain_out": p["onchain_outputs"][i],
                    }
                )
            rows.append(
                {
                    "run": str(run),
                    "height": height,
                    "hash": p["hash"],
                    "window_local_matches_onchain": p["local_matches_onchain"],
                    "listed_matches": all(h["listed_out"] == h["onchain_out"] for h in hops),
                    "stepped_matches": all(h["stepped_out"] == h["onchain_out"] for h in hops),
                    "hops": hops,
                }
            )
            print(height, rows[-1]["listed_matches"], rows[-1]["stepped_matches"], flush=True)
    with RpcBudget(root / "original.sqlite3", POLICIES, read_only=True) as budget:
        counts = budget.counts()
    out = {
        "schema": "oasis.base-bitmap-step-recheck.v1",
        "runs": [
            {"run": str(r), "summary_sha256": sha256_hex((r / "summary.json").read_bytes())}
            for r in args.runs
        ],
        "source_sha256": sha256_hex(Path(__file__).read_bytes()),
        "rows": rows,
        "ledger": counts,
        "usd": 0,
    }
    (root / "summary.json").write_bytes(canonical_json(out))


if __name__ == "__main__":
    main()
