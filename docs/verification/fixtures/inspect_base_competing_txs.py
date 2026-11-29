"""Read who consumed a probed opportunity: transaction and receipt for given hashes, read-only.

Records sender, target, selector, position, gas, fee caps and effective price. Every request is
reserved on the original ledger first; the first refusal stops the run. Nothing is signed.
"""

import argparse
import json
import time
from pathlib import Path

import httpx

from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget

SOURCE = "https://base-rpc.publicnode.com"
POLICIES = (BudgetPolicy("inspect", 24, 250),)


def call(root: Path, client: httpx.Client, n: int, method: str, params: list[object]) -> dict:
    with RpcBudget(root / "original.sqlite3", POLICIES, require_existing=True) as budget:
        while wait := budget.reserve("inspect", now_ms=time.time_ns() // 1_000_000):
            time.sleep(wait / 1000 + 0.001)
    body = canonical_json({"jsonrpc": "2.0", "id": n, "method": method, "params": params})
    prefix = root / f"inspect-{n:02d}-{method}"
    prefix.with_suffix(".request").write_bytes(body)
    reply = client.post(SOURCE, content=body, headers={"Content-Type": "application/json"})
    prefix.with_suffix(".response").write_bytes(reply.content)
    if reply.status_code != 200:
        raise RuntimeError(f"HTTP refusal {reply.status_code}")
    env = json.loads(reply.content)
    if env.get("id") != n or not isinstance(env.get("result"), dict):
        raise RuntimeError(f"RPC refusal {env.get('error')}")
    return env["result"]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("hashes", nargs="+")
    args = parser.parse_args()
    root: Path = args.root
    root.mkdir(parents=True)
    if len(args.hashes) * 2 > POLICIES[0].max_requests:
        raise RuntimeError("too many hashes for the request cap")
    with RpcBudget(root / "original.sqlite3", POLICIES):
        pass
    rows = []
    with httpx.Client(timeout=8, trust_env=False, follow_redirects=False) as client:
        n = 0
        for tx_hash in args.hashes:
            n += 1
            tx = call(root, client, n, "eth_getTransactionByHash", [tx_hash])
            n += 1
            rc = call(root, client, n, "eth_getTransactionReceipt", [tx_hash])
            base_fee = int(rc["effectiveGasPrice"], 16) - int(
                tx.get("maxPriorityFeePerGas", "0x0"), 16
            )
            rows.append(
                {
                    "hash": tx_hash,
                    "block": int(tx["blockNumber"], 16),
                    "index": int(tx["transactionIndex"], 16),
                    "from": tx["from"],
                    "to": tx["to"],
                    "selector": tx["input"][:10],
                    "input_bytes": (len(tx["input"]) - 2) // 2,
                    "type": tx["type"],
                    "max_fee_per_gas": int(tx.get("maxFeePerGas", tx["gasPrice"]), 16),
                    "max_priority_fee_per_gas": int(tx.get("maxPriorityFeePerGas", "0x0"), 16),
                    "effective_gas_price": int(rc["effectiveGasPrice"], 16),
                    "implied_base_fee_if_tip_paid_in_full": base_fee,
                    "gas_used": int(rc["gasUsed"], 16),
                    "l1_fee": int(rc.get("l1Fee", "0x0"), 16),
                    "status": rc["status"],
                    "logs": len(rc["logs"]),
                }
            )
    with RpcBudget(root / "original.sqlite3", POLICIES, read_only=True) as budget:
        counts = budget.counts()
    summary = {
        "schema": "oasis.base-competing-tx.v1",
        "source": SOURCE,
        "rows": rows,
        "ledger": counts,
        "driver_sha256": sha256_hex(Path(__file__).read_bytes()),
        "usd": 0,
    }
    (root / "summary.json").write_bytes(canonical_json(summary))
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
