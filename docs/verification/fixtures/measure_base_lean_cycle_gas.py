"""Measure a lean CL cycle executor's whole-transaction gas on Base, unsigned.

For every H probe in a retained shadow run, simulates the full cycle (real pool swaps, callback
payments, final profit check) with ``eth_simulateV1`` on top of the probed block. The executor
code and its anchor balance are state overrides; the sender is a burn address and validation is
off, so nothing is signed and no account is needed. Two sources answer each height and must agree
on status, gas and output. Every request is reserved on a new ledger first; the first refusal
stops the run.
"""

import argparse
import json
import time
from pathlib import Path

import httpx
from eth_abi.abi import decode
from eth_hash.auto import keccak

from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget

SOURCES = {"official": "https://mainnet.base.org", "state": "https://base-rpc.publicnode.com"}
MAX_HEIGHTS = 40
EXECUTOR = "0x" + "00" * 18 + "1ea7"
SENDER = "0x000000000000000000000000000000000000dead"
WETH = "0x4200000000000000000000000000000000000006"
USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
BALANCE_SLOT = {USDC: 9, WETH: 3}  # FiatToken v2 and WETH9 balance mappings
GAS_LIMIT = 3_000_000
TOKEN0 = "0x0dfe1681"


def policies() -> tuple[BudgetPolicy, ...]:
    return tuple(BudgetPolicy(s, MAX_HEIGHTS * 2, 250) for s in SOURCES)


def balance_key(holder: str, slot: int) -> str:
    return "0x" + keccak(bytes.fromhex(holder[2:].rjust(64, "0") + format(slot, "064x"))).hex()


def cycle_calldata(hops: list[list[str]], anchor: str, amount: int) -> str:
    """Packed executor calldata. CL pools sort tokens, so zeroForOne is tokenIn < tokenOut."""
    out = amount.to_bytes(16, "big") + (0).to_bytes(16, "big")
    for i, (pool, token_in) in enumerate(hops):
        token_out = hops[i + 1][1] if i + 1 < len(hops) else anchor
        zero_for_one = int(token_in.lower(), 16) < int(token_out.lower(), 16)
        out += bytes.fromhex(pool[2:]) + bytes.fromhex(token_in[2:]) + bytes([zero_for_one])
    return "0x" + out.hex()


def simulation(height: int, runtime: str, anchor: str, amount: int, data: str) -> list[object]:
    overrides = {
        EXECUTOR: {"code": runtime},
        anchor: {"stateDiff": {balance_key(EXECUTOR, BALANCE_SLOT[anchor]): f"0x{amount:064x}"}},
    }
    call = {"from": SENDER, "to": EXECUTOR, "gas": hex(GAS_LIMIT), "data": data}
    return [
        {
            "blockStateCalls": [{"calls": [call], "stateOverrides": overrides}],
            "traceTransfers": False,
            "validation": False,
        },
        hex(height),
    ]


def ask(root: Path, client: httpx.Client, source: str, n: int, method: str, params) -> object:
    with RpcBudget(root / "original.sqlite3", policies(), require_existing=True) as budget:
        while wait := budget.reserve(source, now_ms=time.time_ns() // 1_000_000):
            time.sleep(wait / 1000 + 0.001)
    body = canonical_json({"jsonrpc": "2.0", "id": n, "method": method, "params": params})
    prefix = root / f"{n:03d}-{source}"
    prefix.with_suffix(".request").write_bytes(body)
    reply = client.post(SOURCES[source], content=body, headers={"Content-Type": "application/json"})
    prefix.with_suffix(".response").write_bytes(reply.content)
    if reply.status_code != 200:
        raise RuntimeError(f"{source} HTTP refusal {reply.status_code}")
    env = json.loads(reply.content)
    if env.get("id") != n or "result" not in env:
        raise RuntimeError(f"{source} RPC refusal {env.get('error')}")
    return env["result"]


def outcome(result: object, height: int, block_hash: str) -> dict:
    (block,) = result  # type: ignore[misc]
    if int(block["number"], 16) != height + 1 or block["parentHash"] != block_hash:
        raise RuntimeError("simulation is not built on the probed block")
    (call,) = block["calls"]
    row = {"status": int(call["status"], 16), "gas_used": int(call["gasUsed"], 16)}
    raw = call.get("returnData", "0x")
    if row["status"] == 1:
        (row["final_output"],) = (str(x) for x in decode(["uint256"], bytes.fromhex(raw[2:])))
    else:
        row["revert"] = raw
    return row


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("run", type=Path)
    parser.add_argument("--runtime", type=Path, required=True)
    args = parser.parse_args()
    root: Path = args.root
    runtime = args.runtime.read_text().strip()
    summary = json.loads((args.run / "summary.json").read_bytes())
    probes = [p for p in summary["probes"] if p["stage"] == "H" and "onchain_gross" in p]
    if len(probes) > MAX_HEIGHTS:
        raise RuntimeError("too many probed heights for the request cap")
    root.mkdir(parents=True)
    with RpcBudget(root / "original.sqlite3", policies()):
        pass
    rows, n = [], 0
    with httpx.Client(timeout=10, trust_env=False, follow_redirects=False) as client:
        for p in probes:
            data = cycle_calldata(p["hops"], p["anchor"], int(p["amount_in"]))
            params = simulation(p["height"], runtime, p["anchor"], int(p["amount_in"]), data)
            answers = {}
            for source in SOURCES:
                n += 1
                answers[source] = outcome(
                    ask(root, client, source, n, "eth_simulateV1", params), p["height"], p["hash"]
                )
            if answers["official"] != answers["state"]:
                raise RuntimeError(f"sources disagree at {p['height']}: {answers}")
            got = answers["official"]
            rows.append(
                {
                    "height": p["height"],
                    "hash": p["hash"],
                    "anchor": p["anchor"],
                    "hops": p["hops"],
                    "amount_in": p["amount_in"],
                    "probe_final_output": p["onchain_outputs"][-1],
                    "probe_envelope_gas": p["measured_gas_with_transfers"],
                    "local_matches_onchain": p["local_matches_onchain"],
                    "calldata_bytes": (len(data) - 2) // 2,
                    **got,
                }
            )
            print(p["height"], len(p["hops"]), got["status"], got["gas_used"], flush=True)
    with RpcBudget(root / "original.sqlite3", policies(), read_only=True) as budget:
        counts = budget.counts()
    out = {
        "schema": "oasis.base-lean-cycle-gas.v1",
        "run": str(args.run),
        "run_summary_sha256": sha256_hex((args.run / "summary.json").read_bytes()),
        "runtime_sha256": sha256_hex(bytes.fromhex(runtime[2:])),
        "source_sha256": sha256_hex(Path(__file__).read_bytes()),
        "executor": EXECUTOR,
        "sender": SENDER,
        "rows": rows,
        "ledger": counts,
        "usd": 0,
        "execution_eligible": False,
    }
    (root / "summary.json").write_bytes(canonical_json(out))


if __name__ == "__main__":
    main()
