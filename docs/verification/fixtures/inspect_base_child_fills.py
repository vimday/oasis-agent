"""Read who filled each probed Base route in the direct child block, read-only.

For every probed height in one or more shadow runs, reads the child block's receipts once
(``eth_getBlockReceipts`` by the C hash the probe used) and records each transaction that touched
a route pool: position, sender, target, gas, effective price, priority fee, L1 fee, status and the
anchor-token flow into its target. Reverted transactions to the same targets are listed too, since
a losing bid still pays on Base. Child base fees come from the retained head frames, so no header
is read. Every request is reserved on a new ledger first; the first refusal stops the run.
Nothing is signed.
"""

import argparse
import json
import time
from pathlib import Path

import httpx

from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget

SOURCE = "https://base-rpc.publicnode.com"
MAX_BLOCKS = 120
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


def policies() -> tuple[BudgetPolicy, ...]:
    return (BudgetPolicy("fills", MAX_BLOCKS, 250),)


def call(root: Path, client: httpx.Client, n: int, block_hash: str) -> list[dict]:
    with RpcBudget(root / "original.sqlite3", policies(), require_existing=True) as budget:
        while wait := budget.reserve("fills", now_ms=time.time_ns() // 1_000_000):
            time.sleep(wait / 1000 + 0.001)
    body = canonical_json(
        {"jsonrpc": "2.0", "id": n, "method": "eth_getBlockReceipts", "params": [block_hash]}
    )
    prefix = root / f"fills-{n:03d}"
    prefix.with_suffix(".request").write_bytes(body)
    reply = client.post(SOURCE, content=body, headers={"Content-Type": "application/json"})
    prefix.with_suffix(".response").write_bytes(reply.content)
    if reply.status_code != 200:
        raise RuntimeError(f"HTTP refusal {reply.status_code}")
    env = json.loads(reply.content)
    if env.get("id") != n or not isinstance(env.get("result"), list) or not env["result"]:
        raise RuntimeError(f"RPC refusal {env.get('error')}")
    receipts = env["result"]
    if any(r.get("blockHash") != block_hash for r in receipts):
        raise RuntimeError("receipts are not from the requested block")
    return receipts


def head_base_fees(run: Path) -> dict[str, int]:
    """Base fee per head hash from the retained stream frames."""
    fees: dict[str, int] = {}
    with (run / "frames.jsonl").open("rb") as frames:
        for line in frames:
            msg = json.loads(json.loads(line)["frame"])
            result = msg.get("params", {}).get("result")
            if isinstance(result, dict) and "baseFeePerGas" in result and "parentHash" in result:
                fees[result["hash"]] = int(result["baseFeePerGas"], 16)
    return fees


def _addr(word: str) -> str:
    return "0x" + word[-40:].lower()


def fill_rows(receipts: list[dict], pools: set[str], anchor: str, base_fee: int) -> dict:
    touched, targets = [], set()
    for rc in receipts:
        logs = rc["logs"]
        if not any(log["address"].lower() in pools for log in logs):
            continue
        target = (rc.get("to") or "").lower()
        sender = rc["from"].lower()
        flow = 0
        for log in logs:
            topics = log["topics"]
            if log["address"].lower() != anchor or len(topics) != 3 or topics[0] != TRANSFER:
                continue
            value = int(log["data"], 16)
            if _addr(topics[2]) in (target, sender):
                flow += value
            if _addr(topics[1]) in (target, sender):
                flow -= value
        price = int(rc["effectiveGasPrice"], 16)
        gas = int(rc["gasUsed"], 16)
        targets.add(target)
        touched.append(
            {
                "index": int(rc["transactionIndex"], 16),
                "hash": rc["transactionHash"],
                "from": sender,
                "to": target,
                "status": rc["status"],
                "gas_used": gas,
                "effective_gas_price": price,
                "priority_per_gas": price - base_fee,
                "l2_fee_wei": price * gas,
                "priority_fee_wei": (price - base_fee) * gas,
                "l1_fee_wei": int(rc.get("l1Fee", "0x0"), 16),
                "route_pools_touched": sorted(
                    {log["address"].lower() for log in logs if log["address"].lower() in pools}
                ),
                "anchor_net_into_target_or_sender": str(flow),
            }
        )
    reverted = [
        {
            "index": int(rc["transactionIndex"], 16),
            "hash": rc["transactionHash"],
            "from": rc["from"].lower(),
            "to": (rc.get("to") or "").lower(),
            "gas_used": int(rc["gasUsed"], 16),
            "priority_per_gas": int(rc["effectiveGasPrice"], 16) - base_fee,
            "l1_fee_wei": int(rc.get("l1Fee", "0x0"), 16),
        }
        for rc in receipts
        if rc["status"] == "0x0" and (rc.get("to") or "").lower() in targets
    ]
    tips = sorted(
        (int(rc["effectiveGasPrice"], 16) - base_fee for rc in receipts if rc.get("to")),
        reverse=True,
    )
    return {
        "transactions": len(receipts),
        "touched": touched,
        "reverted_to_same_targets": reverted,
        "top_priority_per_gas": tips[:8],
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("runs", type=Path, nargs="+")
    args = parser.parse_args()
    root: Path = args.root
    jobs = []
    for run in args.runs:
        summary = json.loads((run / "summary.json").read_bytes())
        fees = head_base_fees(run)
        by_height: dict[int, dict] = {}
        for probe in summary["probes"]:
            if "onchain_gross" in probe:
                by_height.setdefault(probe["height"], {})[probe["stage"]] = probe
        for height, stages in sorted(by_height.items()):
            if "H" in stages and "C" in stages:
                jobs.append((run, height, stages, fees.get(stages["C"]["hash"])))
    if len(jobs) > MAX_BLOCKS:
        raise RuntimeError("too many probed heights for the request cap")
    if any(fee is None for *_, fee in jobs):
        raise RuntimeError("a child base fee is missing from the retained frames")
    root.mkdir(parents=True)
    with RpcBudget(root / "original.sqlite3", policies()):
        pass
    rows = []
    with httpx.Client(timeout=8, trust_env=False, follow_redirects=False) as client:
        for n, (run, height, stages, base_fee) in enumerate(jobs, 1):
            h, c = stages["H"], stages["C"]
            receipts = call(root, client, n, c["hash"])
            fills = fill_rows(receipts, {p.lower() for p in h["pools"]}, h["anchor"], base_fee)
            rows.append(
                {
                    "run": str(run),
                    "height": height,
                    "child_hash": c["hash"],
                    "child_base_fee": base_fee,
                    "anchor": h["anchor"],
                    "pools": h["pools"],
                    "amount_in": h["amount_in"],
                    "local_matches_onchain": h["local_matches_onchain"],
                    "h_gross": h["onchain_gross"],
                    "h_net_after_measured_gas": h["net_after_measured_gas"],
                    "h_measured_gas": h["measured_gas_with_transfers"],
                    "c_gross": c["onchain_gross"],
                    "eth_price_micro_usdc": h["eth_price_micro_usdc"],
                    "scan_label": h.get("scan_label"),
                    **fills,
                }
            )
    with RpcBudget(root / "original.sqlite3", policies(), read_only=True) as budget:
        counts = budget.counts()
    summary_out = {
        "schema": "oasis.base-child-fills.v1",
        "source": SOURCE,
        "runs": [
            {"run": str(r), "summary_sha256": sha256_hex((r / "summary.json").read_bytes())}
            for r in args.runs
        ],
        "rows": rows,
        "ledger": counts,
        "driver_sha256": sha256_hex(Path(__file__).read_bytes()),
        "usd": 0,
    }
    (root / "summary.json").write_bytes(canonical_json(summary_out))
    print(json.dumps({"heights": len(rows), "ledger": counts}, indent=1))


if __name__ == "__main__":
    main()
