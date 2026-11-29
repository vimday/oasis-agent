"""Re-quote Ethereum shadow candidates hop by hop with the on-chain QuoterV2, read-only.

For each candidate height in a ``run_multichain_block_shadow.py`` Ethereum run, takes the best
candidate (all-V3 routes only) and calls the venue's QuoterV2 ``quoteExactInputSingle`` for every
hop at the probed block hash and again at the direct child's hash, chaining each hop's on-chain
output into the next hop. The candidate's local final output is compared with the on-chain one.
Each Quoter's ``factory()`` is checked first. Every request is reserved on a new ledger.
"""

import argparse
import gzip
import json
import time
from pathlib import Path

import httpx
from eth_abi.abi import decode, encode

from oasis_agent.fastpath.multicall_universe import _selector
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget

SOURCE = "https://ethereum-rpc.publicnode.com"
QUOTERS = {
    "uniswap_v3": (
        "0x61ffe014ba17989e743c5f6cb21bf9697530b21e",
        "0x1f98431c8ad98523631ae4a59f267346ea31f984",
    ),
    "pancake_v3": (
        "0xb048bbc1ee6b733fffcfb9e9cef7375518e25997",
        "0x0bfbcf9fa4f9c56b0f40a671ad40e0805a091865",
    ),
}
QUOTE = _selector("quoteExactInputSingle((address,address,uint256,uint24,uint160))")
MAX_HEIGHTS = 10


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("run", type=Path)
    args = parser.parse_args()
    summary = json.loads((args.run / "summary.json").read_bytes())
    if summary["chain"] != "ethereum":
        raise SystemExit("Ethereum runs only")
    pools = {p["pool_id"]: p for p in json.loads((args.run / "pools.json").read_bytes())["pools"]}
    hashes = {r["height"]: r["hash"] for r in summary["rows"]}
    best: dict[int, dict] = {}
    for c in summary["candidates"]:
        if any(k != "V3" for k in c["kinds"]):
            continue
        if c["height"] not in best or int(c["net_native_wei"]) > int(
            best[c["height"]]["net_native_wei"]
        ):
            best[c["height"]] = c
    if len(best) > MAX_HEIGHTS:
        raise SystemExit("too many heights")
    root: Path = args.root
    root.mkdir(parents=True)
    hops = sum(len(c["pools"]) for c in best.values())
    policies = (BudgetPolicy("quote", 2 * hops + 3 * len(best) + len(QUOTERS) + 2, 120),)
    with RpcBudget(root / "original.sqlite3", policies):
        pass
    n = 0
    with (
        httpx.Client(timeout=15, trust_env=False, follow_redirects=False) as client,
        gzip.open(root / "wire.jsonl.gz", "xt") as wire,
    ):

        def call(method: str, params: list[object]) -> object:
            nonlocal n
            n += 1
            with RpcBudget(root / "original.sqlite3", policies, require_existing=True) as b:
                while wait := b.reserve("quote", now_ms=time.time_ns() // 1_000_000):
                    time.sleep(wait / 1000 + 0.001)
            body = canonical_json({"jsonrpc": "2.0", "id": n, "method": method, "params": params})
            reply = client.post(SOURCE, content=body, headers={"Content-Type": "application/json"})
            wire.write(
                json.dumps(
                    {
                        "n": n,
                        "request": body.decode(),
                        "response_sha256": sha256_hex(reply.content),
                        "response": reply.content.decode(errors="replace"),
                    }
                )
                + "\n"
            )
            env = json.loads(reply.content)
            if reply.status_code != 200 or "result" not in env:
                raise RuntimeError(f"{method} failed: {env.get('error')}")
            return env["result"]

        for venue, (quoter, factory) in QUOTERS.items():
            raw = call("eth_call", [{"to": quoter, "data": _selector("factory()")}, "latest"])
            if "0x" + str(raw)[-40:] != factory:
                raise RuntimeError(f"{venue} quoter factory differs")

        def onchain(c: dict, block_hash: str) -> list[int]:
            amount = int(c["amount_in"])
            token = c["anchor"]
            outs = []
            for pid in c["pools"]:
                p = pools[pid]
                out_token = p["token1"] if token == p["token0"] else p["token0"]
                quoter = QUOTERS[p["venue"]][0]
                data = (
                    QUOTE
                    + encode(
                        ["(address,address,uint256,uint24,uint160)"],
                        [(token, out_token, amount, p["fee_pips"], 0)],
                    ).hex()
                )
                pin = {"blockHash": block_hash, "requireCanonical": True}
                raw = call("eth_call", [{"to": quoter, "data": data}, pin])
                amount = decode(
                    ["uint256", "uint160", "uint32", "uint256"], bytes.fromhex(str(raw)[2:])
                )[0]
                outs.append(amount)
                token = out_token
            if token != c["anchor"]:
                raise RuntimeError("route does not close on its anchor")
            return outs

        rows = []
        for height, c in sorted(best.items()):
            child = call("eth_getBlockByNumber", [hex(height + 1), False])
            assert isinstance(child, dict)
            h_out = onchain(c, hashes[height])
            c_out = onchain(c, child["hash"]) if child["parentHash"] == hashes[height] else None
            local_gross = int(c["amount_out"]) - int(c["amount_in"])
            rows.append(
                {
                    "height": height,
                    "anchor": c["anchor"],
                    "pools": c["pools"],
                    "amount_in": c["amount_in"],
                    "local_out": c["amount_out"],
                    "local_gross": str(local_gross),
                    "local_net": c["net"],
                    "gas_cost_in_anchor": c["gas_cost_in_anchor"],
                    "h_onchain_outputs": [str(x) for x in h_out],
                    "h_onchain_gross": str(h_out[-1] - int(c["amount_in"])),
                    "h_matches_local": str(h_out[-1]) == c["amount_out"],
                    "child_hash": child["hash"],
                    "c_onchain_gross": None
                    if c_out is None
                    else str(c_out[-1] - int(c["amount_in"])),
                }
            )
            print(
                json.dumps(
                    {
                        k: rows[-1][k]
                        for k in (
                            "height",
                            "local_gross",
                            "h_onchain_gross",
                            "h_matches_local",
                            "c_onchain_gross",
                            "gas_cost_in_anchor",
                        )
                    }
                )
            )
    with RpcBudget(root / "original.sqlite3", policies, read_only=True) as budget:
        counts = budget.counts()
    out = {
        "schema": "oasis.eth-candidate-quoter-recheck.v1",
        "run_summary_sha256": sha256_hex((args.run / "summary.json").read_bytes()),
        "rows": rows,
        "ledger": counts,
        "source_sha256": sha256_hex(Path(__file__).read_bytes()),
    }
    (root / "summary.json").write_bytes(canonical_json(out))


if __name__ == "__main__":
    main()
