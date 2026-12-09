"""Re-derive per-hop model exactness from retained, hash-pinned evidence. Offline, read-only.

The 2026-12-03 reconciliation compared the *historical* scanner's state against the retained
whole-cycle simulations, and its Aerodrome CL hops were priced with the discovery-default fee.
This audit repeats that comparison with the current, gated scanner: it rebuilds each pinned
block's state from the retained wire bytes and quotes every hop with the pool's own fee source.

Nothing is fetched, no ledger is opened, nothing is signed. A hop whose pool the retained
discovery does not cover, or whose pinned state cannot be rebuilt, is reported as not covered
rather than as an exact or inexact observation.
"""

import argparse
import gzip
import json
from collections import Counter
from pathlib import Path
from typing import Any

from eth_abi.abi import decode

from oasis_agent.fastpath import multichain_shadow as shadow
from oasis_agent.fastpath.multicall_universe import MULTICALL3
from oasis_agent.fastpath.pool_graph import quote_pool
from oasis_agent.models.common import canonical_json, sha256_hex

AUDIT_SCHEMA = "oasis.retained-quote-exactness.v1"


class RecordedLane:
    """The retained wire bytes, indexed by pinned block, target and calldata."""

    def __init__(self, path: Path) -> None:
        self.calls: dict[tuple[str, str, bytes], tuple[bool, bytes]] = {}
        self.heights: dict[str, int] = {}
        self.first_head: dict[str, Any] | None = None
        with gzip.open(path, "rt") as lines:
            for line in lines:
                frame = json.loads(line)
                if frame.get("response") is None:
                    continue
                request = json.loads(frame["request"])
                result = json.loads(frame["response"]).get("result")
                if request["method"] == "eth_getBlockByNumber":
                    self.first_head = result
                elif request["method"] == "eth_getBlockByHash" and result is not None:
                    self.heights[result["hash"]] = int(result["number"], 16)
                elif request["method"] == "eth_call" and result is not None:
                    call, pin = request["params"]
                    entries = decode(["(address,bool,bytes)[]"], bytes.fromhex(call["data"][10:]))
                    results = decode(["(bool,bytes)[]"], bytes.fromhex(result[2:]))
                    for (target, _allow, calldata), value in zip(
                        entries[0], results[0], strict=True
                    ):
                        self.calls[pin["blockHash"], target, calldata] = value

    def height_of(self, block_hash: str) -> int | None:
        return self.heights.get(block_hash)

    def multicall(
        self, calls: list[tuple[str, bool, bytes]], block_hash: str
    ) -> tuple[list[tuple[bool, bytes]], str]:
        missing = [call for call in calls if (block_hash, call[0], call[2]) not in self.calls]
        if missing:
            selectors = sorted({data[:4].hex() for _, _, data in missing})
            raise KeyError(
                f"{len(missing)} retained calls are absent at {block_hash}: selectors {selectors}"
            )
        return [self.calls[block_hash, target, data] for target, _, data in calls], ""

    def selector_counts(self) -> dict[str, int]:
        """How many retained responses each 4-byte selector has, across every pinned block."""
        counts: Counter[str] = Counter()
        for _block, _target, calldata in self.calls:
            counts[calldata[:4].hex()] += 1
        return dict(sorted(counts.items()))


def _sha256(path: Path) -> str:
    return sha256_hex(path.read_bytes())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scan-dir", type=Path, required=True, help="retained scan directory")
    parser.add_argument("--verify", type=Path, required=True, help="retained verify.json")
    parser.add_argument("--chain", default="base", choices=sorted(shadow.CHAINS))
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    wire = args.scan_dir / "wire-main.jsonl.gz"
    summary_path = args.scan_dir / "summary.json"
    lane = RecordedLane(wire)
    if lane.first_head is None:
        raise SystemExit(f"{wire} retains no block header")
    chain = shadow.CHAINS[args.chain]
    specs = shadow.discover(lane, chain, lane.first_head["hash"])
    by_id = {spec.pool_id: spec for spec in specs}
    summary = json.loads(summary_path.read_bytes())
    verify = json.loads(args.verify.read_bytes())
    if verify["source_summary_sha256"] != _sha256(summary_path):
        raise SystemExit("the retained verify.json does not bind this scan summary")
    rows = list(
        zip(summary["cycle_table"][: len(verify["results"])], verify["results"], strict=True)
    )
    counters: Counter[str] = Counter()
    hops: list[dict[str, Any]] = []
    for rank, (cycle, result) in enumerate(rows, start=1):
        if cycle["pools"] != result["pools"]:
            raise SystemExit(f"row {rank} pairs a cycle with a different pool sequence")
        if "received_per_hop" not in result:
            counters["reverted_runs"] += 1
            continue
        block_hash = result["pinned_block_hash"]
        height = result.get("pinned_block_number")
        if height is None:
            height = lane.height_of(block_hash)
        if height is None:
            counters["state_unavailable_runs"] += 1
            hops.append({"rank": rank, "covered": False, "reason": "pinned height not retained"})
            continue
        height = int(height)
        try:
            nodes, _, _skipped = shadow.read_state(lane, chain, specs, block_hash, height)
        except (KeyError, RuntimeError, ValueError) as error:
            counters["state_unavailable_runs"] += 1
            hops.append(
                {"rank": rank, "covered": False, "reason": f"{type(error).__name__}: {error}"}
            )
            continue
        amount = int(cycle["best_amount_in"])
        for index, pool_id in enumerate(cycle["pools"]):
            observed = int(result["received_per_hop"][index])
            token = cycle["token_in"][index]
            venue = cycle["venues"][index]
            spec = by_id.get(pool_id)
            node = nodes.get(pool_id)
            if spec is None or node is None:
                counters[f"{venue}_not_covered"] += 1
                hops.append(
                    {
                        "rank": rank,
                        "hop": index,
                        "pool": pool_id,
                        "venue": venue,
                        "covered": False,
                        "reason": "pool absent from retained discovery or pinned state",
                    }
                )
                amount = observed
                continue
            modelled = quote_pool(node, token, amount).amount_out
            counters[f"{venue}_observed"] += 1
            counters[f"{venue}_exact"] += int(modelled == observed)
            hops.append(
                {
                    "rank": rank,
                    "hop": index,
                    "pool": pool_id,
                    "venue": venue,
                    "covered": True,
                    "fee_pips": node.fee_pips,
                    "amount_in": str(amount),
                    "observed": str(observed),
                    "modelled": str(modelled),
                    "delta": str(modelled - observed),
                    "exact": modelled == observed,
                }
            )
            amount = observed
    report = {
        "schema": AUDIT_SCHEMA,
        "execution_eligible": False,
        "edge_claim": "not_supported",
        "chain": args.chain,
        "chain_id": chain.chain_id,
        "note": (
            "state rebuilt from retained wire bytes with the current fee source; no request was "
            "sent and no ledger was opened"
        ),
        "inputs": {
            "wire_path": str(wire),
            "wire_sha256": _sha256(wire),
            "summary_path": str(summary_path),
            "summary_sha256": _sha256(summary_path),
            "verify_path": str(args.verify),
            "verify_sha256": _sha256(args.verify),
            "multicall3": MULTICALL3,
        },
        "discovered_pools": len(specs),
        "discovered_pools_by_venue": dict(Counter(spec.venue for spec in specs)),
        "retained_selector_counts": lane.selector_counts(),
        "per_pool_fee_selector": shadow.sel("fee()")[:4].hex(),
        "counters": dict(sorted(counters.items())),
        "hops": hops,
    }
    args.out.write_bytes(canonical_json(report))
    print(
        json.dumps(
            {
                "hops": len(hops),
                "counters": report["counters"],
                "report_sha256": sha256_hex(args.out.read_bytes()),
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
