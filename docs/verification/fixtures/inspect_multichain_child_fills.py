"""Read-only: who traded the candidate pools in each candidate's direct child block.

For each distinct positive height in a ``run_multichain_block_shadow.py`` run, reads the child
header by number (checking its parent hash equals the probed hash) and the child's receipts, and
lists every transaction whose logs touch a candidate pool: position, sender, target, status, gas
and priority fee per gas. Every request is reserved on a new ledger first; the first error stops
the run. Requests and responses are kept gzip-compressed.
"""

import argparse
import gzip
import json
import time
from pathlib import Path

import httpx

from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget

SOURCES = {
    "bsc": "https://bsc-rpc.publicnode.com",
    "ethereum": "https://ethereum-rpc.publicnode.com",
    "robinhood": "https://robinhood-rpc.publicnode.com",
}
MAX_HEIGHTS = 40


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("run", type=Path)
    args = parser.parse_args()
    summary = json.loads((args.run / "summary.json").read_bytes())
    url = SOURCES[summary["chain"]]
    hashes = {r["height"]: r["hash"] for r in summary["rows"]}
    by_height: dict[int, set[str]] = {}
    for c in summary["candidates"]:
        by_height.setdefault(c["height"], set()).update(p.lower() for p in c["pools"])
    if len(by_height) > MAX_HEIGHTS:
        raise SystemExit("too many candidate heights for the cap")
    root: Path = args.root
    root.mkdir(parents=True)
    policies = (BudgetPolicy("child", 2 * len(by_height) + 2, 150),)
    with RpcBudget(root / "original.sqlite3", policies):
        pass
    rows, n = [], 0
    with (
        httpx.Client(timeout=20, trust_env=False, follow_redirects=False) as client,
        gzip.open(root / "wire.jsonl.gz", "xt") as wire,
    ):

        def call(method: str, params: list[object]) -> object:
            nonlocal n
            n += 1
            with RpcBudget(root / "original.sqlite3", policies, require_existing=True) as b:
                while wait := b.reserve("child", now_ms=time.time_ns() // 1_000_000):
                    time.sleep(wait / 1000 + 0.001)
            body = canonical_json({"jsonrpc": "2.0", "id": n, "method": method, "params": params})
            reply = client.post(url, content=body, headers={"Content-Type": "application/json"})
            wire.write(
                json.dumps(
                    {
                        "n": n,
                        "request": body.decode(),
                        "status": reply.status_code,
                        "response_sha256": sha256_hex(reply.content),
                        "response": reply.content.decode(errors="replace"),
                    }
                )
                + "\n"
            )
            env = json.loads(reply.content)
            if reply.status_code != 200 or "error" in env or env.get("result") is None:
                raise RuntimeError(f"{method} failed: {env.get('error')}")
            return env["result"]

        for height, pools in sorted(by_height.items()):
            child = call("eth_getBlockByNumber", [hex(height + 1), False])
            assert isinstance(child, dict)
            if child["parentHash"] != hashes[height]:
                rows.append({"height": height, "reorged": True})
                continue
            receipts = call("eth_getBlockReceipts", [child["hash"]])
            assert isinstance(receipts, list)
            base_fee = int(child.get("baseFeePerGas", "0x0"), 16)
            touched = []
            for r in receipts:
                if r["blockHash"] != child["hash"]:
                    raise RuntimeError("receipt block hash differs from the child")
                hit = sorted({log["address"].lower() for log in r["logs"]} & pools)
                if hit:
                    touched.append(
                        {
                            "index": int(r["transactionIndex"], 16),
                            "from": r["from"],
                            "to": r["to"],
                            "status": r["status"],
                            "gas_used": int(r["gasUsed"], 16),
                            "priority_per_gas": int(r["effectiveGasPrice"], 16) - base_fee,
                            "pools": hit,
                            "covers_all_candidate_pools": set(hit) == pools,
                        }
                    )
            rows.append(
                {
                    "height": height,
                    "child": height + 1,
                    "child_hash": child["hash"],
                    "transactions": len(receipts),
                    "candidate_pools": sorted(pools),
                    "touched": touched,
                }
            )
    with RpcBudget(root / "original.sqlite3", policies, read_only=True) as budget:
        counts = budget.counts()
    out = {
        "schema": "oasis.multichain-child-fills.v1",
        "chain": summary["chain"],
        "run_summary_sha256": sha256_hex((args.run / "summary.json").read_bytes()),
        "rows": rows,
        "ledger": counts,
        "source_sha256": sha256_hex(Path(__file__).read_bytes()),
    }
    (root / "summary.json").write_bytes(canonical_json(out))
    for r in rows:
        print(
            r["height"],
            r.get("transactions"),
            [
                (
                    t["index"],
                    (t["to"] or "")[:10],
                    t["status"],
                    t["priority_per_gas"],
                    t["covers_all_candidate_pools"],
                )
                for t in r.get("touched", [])
            ][:6],
        )


if __name__ == "__main__":
    main()
