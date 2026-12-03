"""Measure Base or Arbitrum anchor-pool activity with bounded free HTTP RPC reads.

Discover the configured pool universe at the window end. Scan its Swap events
over a fixed range and optionally model cycles at up to three spaced active
block ends. Coverage is single-source observation, and cycles are model quotes.
"""

from __future__ import annotations

import argparse
import gzip
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import httpx
from eth_abi.exceptions import DecodingError
from eth_utils.crypto import keccak
from probe_bsc_backrun_longtail import ChunkedLane, breakeven_gwei, cycle_table, hop_path
from run_multichain_block_shadow import CHAINS, discover, native_price_in_stable, read_state, scan

from oasis_agent.evidence.rpc_validation import rpc_quantity, strict_list, strict_object
from oasis_agent.fastpath.pool_graph import PoolKind
from oasis_agent.models.common import (
    canonical_json,
    normalize_address,
    normalize_hash32,
    sha256_hex,
)
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget

SOURCES = {"base": "https://mainnet.base.org", "arbitrum": "https://arb1.arbitrum.io/rpc"}
WINDOWS = {"base": 240, "arbitrum": 192}
LOG_CHUNK = 48
MAX_BLOCKS = 480
INTERVAL_MS = 500
SWAP_TOPICS = tuple(
    "0x" + keccak(text=sig).hex()
    for sig in (
        "Swap(address,uint256,uint256,uint256,uint256,address)",
        "Swap(address,address,uint256,uint256,uint256,uint256)",  # Aerodrome V2
        "Swap(address,address,int256,int256,uint160,uint128,int24)",  # Uni V3 / Slipstream
    )
)


def block_at(lane: ChunkedLane, tag: str) -> dict:
    head = strict_object(lane.call("eth_getBlockByNumber", [tag, False]), "block")
    height = rpc_quantity(head["number"])
    if tag != "latest" and height != rpc_quantity(tag):
        raise ValueError("provider returned the wrong block height")
    seconds = rpc_quantity(head["timestamp"])
    milliseconds = next(
        (rpc_quantity(head[k]) for k in ("timestampMs", "milliTimestamp") if k in head),
        seconds * 1000,
    )
    if not seconds or milliseconds // 1000 != seconds:
        raise ValueError("inconsistent block timestamps")
    return {
        "height": height,
        "hash": normalize_hash32(head["hash"]),
        "time_ms": milliseconds,
        "base_fee_wei": rpc_quantity(head["baseFeePerGas"]),
    }


def swap_logs(lane: ChunkedLane, addresses: dict[str, str], start: int, end: int) -> list[tuple]:
    rules = {
        "fromBlock": hex(start),
        "toBlock": hex(end),
        "address": sorted(addresses),
        "topics": [list(SWAP_TOPICS)],
    }
    raw = strict_list(lane.call("eth_getLogs", [rules]), "Swap logs")
    result = []
    for item in raw:
        log = strict_object(item, "Swap log")
        height = rpc_quantity(log["blockNumber"])
        contract = normalize_address(log["address"])
        topics = strict_list(log["topics"], "Swap log topics")
        if (
            not start <= height <= end
            or log["removed"] is not False
            or contract not in addresses
            or len(topics) != 3
            or normalize_hash32(topics[0]) != addresses[contract]
        ):
            raise ValueError("Swap log disagrees with its requested range, emitter, or event")
        result.append(
            (
                height,
                normalize_hash32(log["blockHash"]),
                normalize_hash32(log["transactionHash"]),
                rpc_quantity(log["logIndex"]),
                contract,
            )
        )
    return result


def scan_at(lane, chain, spec_by_id, head, changed):
    height, block_hash = head["height"], head["hash"]
    # Camelot V2 directional fees and stable curves are outside this model.
    specs = [spec for spec in spec_by_id.values() if spec.venue != "camelot_v2"]
    nodes, _, skipped = read_state(lane, chain, specs, block_hash, height)
    changed = sorted(changed.intersection(nodes))
    gas_wei = head["base_fee_wei"] + chain.tip_wei
    gross, evaluated, _ = scan(chain, nodes, 0, changed)
    at_gas, _, _ = scan(chain, nodes, gas_wei, changed)
    at_gas_routes = {(c["anchor"], tuple(c["pools"])) for c in at_gas}
    price = native_price_in_stable(chain, nodes)
    scale = 10 ** (18 + chain.tokens[chain.stable])
    for c in gross:
        c["token_in"], c["venues"] = hop_path(c, spec_by_id) or (None, None)
        c["net_usd"] = int(c["net_native_wei"]) * price / scale if price else None
        c["breakeven_gwei"] = breakeven_gwei(c)
        c["scope"] = "anchor_only"
        c["height"] = height
        c["hop_fee_pips"] = [nodes[pool].fee_pips for pool in c["pools"]]
        c["positive_at_gas"] = (c["anchor"], tuple(c["pools"])) in at_gas_routes
    return (
        head
        | {
            "graph_pools": len(nodes),
            "changed_graph_pools": len(changed),
            "state_skipped": skipped,
            "cycles_evaluated": evaluated,
            "positive_at_zero_gas": len(gross),
            "positive_at_base_fee": len(at_gas),
        },
        gross,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--chain", required=True, choices=tuple(SOURCES))
    parser.add_argument("--blocks", type=int, choices=range(1, MAX_BLOCKS + 1), metavar="1..480")
    parser.add_argument("--end-block", type=int)
    parser.add_argument("--state-samples", type=int, choices=range(4), default=3)
    parser.add_argument(
        "--max-requests", type=int, choices=range(1, 81), default=40, metavar="1..80"
    )
    args = parser.parse_args()
    size = args.blocks if args.blocks is not None else WINDOWS[args.chain]
    if args.end_block is not None and args.end_block < size:
        parser.error("--end-block must allow the full range of non-genesis blocks")
    chain = CHAINS[args.chain]
    source = SOURCES[args.chain]
    args.root.mkdir(parents=True)
    ledger = args.root / "original.sqlite3"
    policies = (BudgetPolicy("main", args.max_requests, INTERVAL_MS),)
    with RpcBudget(ledger, policies):
        pass
    report = {
        "schema": "oasis.l2-anchor-swap-logs.v1",
        "chain": args.chain,
        "chain_id": chain.chain_id,
        "source": source,
        "started_utc": datetime.now(UTC).isoformat(),
        "requested_blocks": size,
        "max_requests": args.max_requests,
        "request_interval_ms": INTERVAL_MS,
        "state_samples": args.state_samples,
        "source_sha256": sha256_hex(Path(__file__).read_bytes()),
        "coverage_complete": False,
        "usd": 0,
    }
    (args.root / "plan.json").write_bytes(canonical_json(report))
    checked_ranges, blocks, positives = [], [], []
    active, tx_heights, fault = {}, {}, None
    with (
        httpx.Client(timeout=12, trust_env=False, follow_redirects=False) as client,
        gzip.open(args.root / "heads.jsonl.gz", "xt") as heads,
    ):
        lane = ChunkedLane(args.root, "main", source, policies, client)
        try:
            if rpc_quantity(lane.call("eth_chainId", [])) != chain.chain_id:
                raise ValueError("RPC chain differs from the requested chain")
            end = block_at(lane, "latest" if args.end_block is None else hex(args.end_block))
            first = end["height"] - size + 1
            if first < 1:
                raise ValueError("current height does not allow the requested window")
            start = block_at(lane, hex(first))
            if end["time_ms"] < start["time_ms"]:
                raise ValueError("window timestamps move backwards")
            report.update(start=start, end=end, time_span_ms=end["time_ms"] - start["time_ms"])
            specs = {s.pool_id: s for s in discover(lane, chain, end["hash"])}
            if not specs:
                raise ValueError("no active anchor pools discovered")
            report["anchor_pools"] = sorted(specs)
            report["pools_by_venue"] = dict(Counter(s.venue for s in specs.values()))
            addresses = {
                pool: SWAP_TOPICS[2 if s.kind == PoolKind.V3 else int(s.venue == "aerodrome_v2")]
                for pool, s in specs.items()
            }
            for low in range(first, end["height"] + 1, LOG_CHUNK):
                high = min(low + LOG_CHUNK - 1, end["height"])
                chunk = {}
                chunk_txs = {}
                for height, block_hash, tx_hash, index, pool in swap_logs(
                    lane, addresses, low, high
                ):
                    row = chunk.setdefault(
                        height, {"hash": block_hash, "indices": set(), "pools": set()}
                    )
                    tx_height = tx_heights.get(tx_hash, chunk_txs.setdefault(tx_hash, height))
                    if row["hash"] != block_hash or index in row["indices"] or tx_height != height:
                        raise ValueError("conflicting or duplicate log identity")
                    row["indices"].add(index)
                    row["pools"].add(pool)
                active.update(chunk)
                tx_heights.update(chunk_txs)
                checked_ranges.append([low, high])
            for edge in (start, end):
                height = edge["height"]
                reread = block_at(lane, hex(height))
                if reread != edge or active.get(height, edge)["hash"] != edge["hash"]:
                    raise ValueError("range endpoint changed during the scan")
            report["coverage_complete"] = True
            heights = sorted(active)
            count = min(len(heights), args.state_samples)
            for i in range(count):
                height = heights[i * (len(heights) - 1) // max(1, count - 1)]
                head = block_at(lane, hex(height))
                if head["hash"] != active[height]["hash"]:
                    raise ValueError("active sample block differs from the log pin")
                block, found = scan_at(lane, chain, specs, head, active[height]["pools"])
                frame = {"number": hex(height), "hash": head["hash"]}
                heads.write(canonical_json({"params": {"result": frame}}).decode() + "\n")
                blocks.append(block)
                positives.extend(found)
        except (
            RuntimeError,
            TypeError,
            ValueError,
            KeyError,
            OSError,
            DecodingError,
            httpx.HTTPError,
        ) as exc:
            fault = f"{type(exc).__name__}: {exc}"
        finally:
            lane.wire.close()
    with RpcBudget(ledger, policies, read_only=True) as budget:
        counts = budget.counts()
    cycles = cycle_table(positives, blocks)[:100]
    for cycle in cycles:
        cycle["best_block_hash"] = active[cycle["best_height"]]["hash"]
    report.update(
        fault=fault,
        ledger=counts,
        checked_ranges=checked_ranges,
        swap_logs=sum(len(row["indices"]) for row in active.values()),
        transactions=len(tx_heights),
        active_blocks=len(active),
        active_block_hashes={str(h): active[h]["hash"] for h in sorted(active)},
        blocks=blocks,
        cycle_table=cycles,
    )
    (args.root / "summary.json").write_bytes(canonical_json(report))
    print(
        {
            key: report[key]
            for key in (
                "coverage_complete",
                "active_blocks",
                "transactions",
                "swap_logs",
                "fault",
                "ledger",
            )
        }
    )
    if fault:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
