"""Verify whether the free BSC tier can profitably backrun, read-only, USD 0.

This answers one question: when we see a swap on PublicNode's free pending-transaction stream and
that swap lands in a block, is there a reverse cycle we could have backrun it with for net profit,
after gas and after the free-tier 0.05 gwei minimum bundle gas price?

The profit is measured on the REAL on-chain pool state AFTER the target swap executes, not a
real-time simulation: for each matched swap we read every touched pool at the swap's own block hash
(the post-inclusion state already reflects the price the swap pushed), then run the native Rust
cycle scanner locally. This has zero simulation error — it is the actual state a backrun placed in
the next block would have started from.

Pipeline per matched swap:
  1. subscribe newPendingTransactions + newHeads on PublicNode (free, no token);
  2. record the first-seen time of each pending hash (no RPC per pending tx);
  3. per new head, read the block with full transactions once and take every tx sent to a known
     router, flagging whether it was seen pending; read the block receipts to find which discovered
     pools each swap touched, and read the post-inclusion state of all pools at the block hash;
  4. run scan_cycles locally over that state; a positive cycle through a pool the swap touched is
     attributed to it as a backrun. net_profit already nets gas at the block's base+tip valuation;
  5. recheck the candidate under the free-tier floor: recompute gas at max(block gas price,
     0.05 gwei) and report whether it stays positive.

Nothing is signed, broadcast, or submitted as a bundle. No auth header, no wallet, no token. Every
RPC read is reserved on the original ledger first; the first error stops the run. All endpoints are
free public ones; USD 0. Research only.
"""

from __future__ import annotations

import argparse
import gzip
import json
import ssl
import threading
import time
from pathlib import Path
from queue import Queue

import certifi
import httpx

# Reuse the verified shadow framework: chain config, ledgered JSON-RPC lane, pool discovery,
# post-inclusion state read, and the native cycle scan. Imported, not reimplemented.
from run_multichain_block_shadow import (
    BASE_GAS,
    CHAINS,
    CL_HOP_GAS,
    V2_HOP_GAS,
    Lane,
    NonCanonicalError,
    discover,
    read_state,
    scan,
)
from websockets.sync.client import connect

from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget

# Free-tier floor: bloXroute documents sub-0.05-gwei bundles as a paid Enterprise privilege, so a
# free backrun must price its own gas at or above this to reach a block.
FREE_FLOOR_GWEI = 0.05
FREE_FLOOR_WEI = int(FREE_FLOOR_GWEI * 1e9)

# BSC routers whose swaps we treat as backrun targets. Lowercased. PancakeSwap v2/v3 routers and
# the universal/smart routers that carry the bulk of BSC DEX flow.
ROUTERS: dict[str, str] = {
    "0x10ed43c718714eb63d5aa57b78b54704e256024e": "pancake_v2_router",
    "0x13f4ea83d0bd40e75c8222255bc855a974568dd4": "pancake_v3_smart_router",
    "0x1b81d678ffb9c0263b24a97847620c99d213eb14": "pancake_smart_router_v3",
    "0xb971ef87ede563556b2ed4b1c0b0019111dd85d2": "pancake_universal_router",
    "0x1a0a18ac4becddbd6389559687d1a73d8927e416": "pancake_universal_router_v2",
}

MAX_TRACKED = 200_000  # bound the first-seen map on a firehose


def pct(xs: list[float], p: float) -> float | None:
    if not xs:
        return None
    s = sorted(xs)
    k = max(0, min(len(s) - 1, round((len(s) - 1) * p)))
    return round(s[k], 1)


def stream(url: str, out: Queue, stop: threading.Event, frames) -> None:
    """Subscribe to newPendingTransactions and newHeads on one free WebSocket.

    Pending hashes carry only a first-seen timestamp (no RPC). Heads are forwarded with their
    receive time so the main loop can read the block and match it against seen pending hashes.
    """
    ctx = ssl.create_default_context(cafile=certifi.where())
    with connect(
        url,
        ssl=ctx,
        open_timeout=10,
        close_timeout=1,
        proxy=None,
        max_size=8 << 20,
        ping_interval=20,
    ) as ws:
        ws.send(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "eth_subscribe",
                    "params": ["newPendingTransactions"],
                }
            )
        )
        ws.send(
            json.dumps(
                {"jsonrpc": "2.0", "id": 2, "method": "eth_subscribe", "params": ["newHeads"]}
            )
        )
        # Both subscriptions stream at once, so a pending notification can arrive between the two
        # acks. Dispatch every message by shape: a reply carrying our request id is an ack (or a
        # refusal we must raise on); notifications are forwarded, including any that arrive before
        # both acks land, so early pending hashes are not dropped.
        while not stop.is_set():
            try:
                raw = ws.recv(timeout=30)
            except TimeoutError:
                out.put(("error", "no message for 30 s"))
                return
            now = time.monotonic_ns()
            msg = json.loads(raw)
            if msg.get("method") != "eth_subscription":
                if "id" in msg and "result" not in msg:
                    raise RuntimeError(f"subscription id {msg.get('id')} refused: {msg}")
                continue
            result = msg["params"]["result"]
            if isinstance(result, str):  # a pending tx hash
                out.put(("pending", (result, now)))
            elif isinstance(result, dict) and "number" in result:  # a new head
                frames.write((raw if isinstance(raw, str) else raw.decode()) + "\n")
                out.put(("head", (result, now)))


def _guard(fn, q: Queue, stop: threading.Event, *args) -> None:
    try:
        fn(*args)
    except Exception as exc:  # noqa: BLE001 - reported to the main loop as a fatal stream error
        if not stop.is_set():
            q.put(("error", f"stream {type(exc).__name__}: {exc}"))


def matched_swaps(block: dict, first_seen: dict[str, float]) -> list[dict]:
    """Router swaps in `block`, flagged with whether we also saw them on the pending stream.

    Backrun economics depend only on there being a router swap and the post-inclusion state it
    left; pending visibility governs only the lead time, so it is recorded per swap (seen_pending,
    lead_ms) rather than used to filter. This keeps the economic sample at the real router-swap
    rate instead of our local pending coverage, which varies with distance to the node.
    """
    out = []
    for tx in block.get("transactions", []):
        if not isinstance(tx, dict):
            continue
        to = (tx.get("to") or "").lower()
        if to not in ROUTERS:
            continue
        h = tx["hash"]
        out.append(
            {
                "hash": h,
                "index": int(tx["transactionIndex"], 16),
                "router": ROUTERS[to],
                "to": to,
                "seen_pending": h in first_seen,
                "first_seen": first_seen.get(h),
            }
        )
    return out


def touched_pools(receipts: list, pool_ids: set[str], swap_hashes: set[str]) -> dict[str, set[str]]:
    """Pool ids touched by each matched swap, read from its receipt logs (addresses only)."""
    by_hash: dict[str, set[str]] = {}
    for r in receipts:
        h = r["transactionHash"]
        if h not in swap_hashes:
            continue
        hit = {log["address"].lower() for log in r["logs"]} & pool_ids
        if hit:
            by_hash[h] = hit
    return by_hash


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--blocks", type=int, default=300, help="blocks to scan before stopping")
    parser.add_argument("--max-swaps", type=int, default=200, help="matched swaps before stopping")
    args = parser.parse_args()
    chain = CHAINS["bsc"]
    root: Path = args.root
    root.mkdir(parents=True)

    # Budget: one block read per head, plus read_state (~4 multicalls) + one receipts read per
    # block that carries a matched swap. Generous ceiling; the first error still stops the run.
    policies = (BudgetPolicy("main", args.blocks * 8 + 20, 0),)
    with RpcBudget(root / "original.sqlite3", policies):
        pass

    first_seen: dict[str, float] = {}
    swaps: list[dict] = []  # one row per matched swap, with lead time and backrun outcome
    backrun_rows: list[dict] = []  # per block that had matched swaps
    noncanonical: list[dict] = []
    pending_seen = 0
    fault = None
    q: Queue = Queue()
    stop = threading.Event()

    with (
        httpx.Client(timeout=15, trust_env=False, follow_redirects=False, http2=False) as client,
        gzip.open(root / "heads.jsonl.gz", "xt") as frames,
    ):
        lane = Lane(root, "main", chain.http, policies, client)
        try:
            latest = lane.call("eth_getBlockByNumber", ["latest", False])
            assert isinstance(latest, dict)
            specs = discover(lane, chain, latest["hash"])
            pool_ids = {s.pool_id for s in specs}
            (root / "pools.json").write_bytes(
                canonical_json(
                    {
                        "block": latest["number"],
                        "hash": latest["hash"],
                        "pools": [
                            {**s.__dict__, "kind": s.kind.value, "v4_key": None} for s in specs
                        ],
                    }
                )
            )
            print(f"bsc: {len(specs)} pools at {int(latest['number'], 16)}", flush=True)

            thread = threading.Thread(
                target=lambda: _guard(stream, q, stop, chain.ws, q, stop, frames), daemon=True
            )
            thread.start()

            blocks_done = 0
            while blocks_done < args.blocks and len(swaps) < args.max_swaps:
                kind, item = q.get(timeout=90)
                if kind == "error":
                    raise RuntimeError(item)
                if kind == "pending":
                    h, now = item
                    pending_seen += 1
                    if len(first_seen) < MAX_TRACKED and h not in first_seen:
                        first_seen[h] = now
                    continue
                # a new head
                head, received = item
                blocks_done += 1
                block = lane.call("eth_getBlockByHash", [head["hash"], True])
                if not isinstance(block, dict):
                    continue
                matches = matched_swaps(block, first_seen)
                if not matches:
                    continue
                # Post-inclusion real state: the target swaps (and the rest of the block) have
                # executed. This is the exact state a next-block backrun would start from.
                try:
                    nodes, _, _ = read_state(
                        lane, chain, specs, head["hash"], int(head["number"], 16)
                    )
                except NonCanonicalError as exc:
                    noncanonical.append({"hash": head["hash"], "error": str(exc)})
                    if len(noncanonical) > max(5, blocks_done // 20):
                        raise RuntimeError("too many replaced heads") from exc
                    continue
                gas_wei = int(head.get("baseFeePerGas", "0x0"), 16) + chain.tip_wei
                found, evaluated, _ = scan(chain, nodes, gas_wei)
                receipts = lane.call("eth_getBlockReceipts", [head["hash"]])
                assert isinstance(receipts, list)
                swap_hashes = {m["hash"] for m in matches}
                touched = touched_pools(receipts, pool_ids, swap_hashes)
                _record_block(
                    chain,
                    nodes,
                    found,
                    matches,
                    touched,
                    received,
                    gas_wei,
                    int(head["number"], 16),
                    evaluated,
                    swaps,
                    backrun_rows,
                )
                print(
                    f"bsc: block {int(head['number'], 16)} matched={len(matches)} "
                    f"positives={len(found)} total_swaps={len(swaps)}",
                    flush=True,
                )
        except (RuntimeError, ValueError, KeyError, OSError, httpx.HTTPError) as exc:
            fault = f"{type(exc).__name__}: {exc}"
            print("STOP", fault, flush=True)
        finally:
            stop.set()
            lane.wire.close()

    _write_summary(root, args, swaps, backrun_rows, noncanonical, pending_seen, fault, policies)


def _record_block(
    chain,
    nodes,
    found,
    matches,
    touched,
    received,
    gas_wei,
    height,
    evaluated,
    swaps,
    backrun_rows,
) -> None:
    """Attribute positive cycles to the swaps that touched their pools; recheck the free floor.

    A candidate cycle is attributed to a matched swap when the swap's touched pools intersect the
    cycle's pools: the swap pushed the price those pools now show, so that cycle is a backrun of it.
    net_profit is already net of gas at the block valuation. We additionally report the net under
    the free-tier floor (gas priced at max(block, 0.05 gwei)) so the "is the free tier enough"
    question is answered at the price a free backrun must actually pay.
    """
    # Net is compared in native wei (net_native_wei) so native-anchored and stable-anchored
    # candidates share one unit; mixing raw anchor nets would compare wei against stable base units.
    floor_cache: dict[str, int] | None = None  # pool id -> best floor-priced net, once per block
    block_positive = False
    for m in matches:
        lead_ms = round((received - m["first_seen"]) / 1e6, 1) if m["seen_pending"] else None
        hit_pools = touched.get(m["hash"], set())
        attributed = [c for c in found if hit_pools & set(c["pools"])] if hit_pools else []
        best = max((int(c["net_native_wei"]) for c in attributed), default=None)
        row = {
            "height": height,
            "hash": m["hash"],
            "router": m["router"],
            "index": m["index"],
            "seen_pending": m["seen_pending"],
            "lead_ms": lead_ms,
            "touched_pools": sorted(hit_pools),
            "backrun_positive": best is not None and best > 0,
            "best_net_native_wei": str(best) if best is not None else None,
        }
        if row["backrun_positive"]:
            block_positive = True
            if gas_wei >= FREE_FLOOR_WEI:
                row["free_floor_net_native_wei"] = row["best_net_native_wei"]
                row["meets_free_floor"] = True
            else:
                if floor_cache is None:
                    floor_found, _, _ = scan(chain, nodes, FREE_FLOOR_WEI)
                    floor_cache = {}
                    for c in floor_found:
                        for p in c["pools"]:
                            floor_cache[p] = max(floor_cache.get(p, 0), int(c["net_native_wei"]))
                floor_best = max((floor_cache.get(p, 0) for p in hit_pools), default=0)
                row["free_floor_net_native_wei"] = str(floor_best)
                row["meets_free_floor"] = floor_best > 0
            row["free_floor_gas_wei"] = max(gas_wei, FREE_FLOOR_WEI)
        swaps.append(row)
    backrun_rows.append(
        {
            "height": height,
            "matched_swaps": len(matches),
            "positives": len(found),
            "cycles_evaluated": evaluated,
            "gas_wei": gas_wei,
            "any_backrun_positive": block_positive,
        }
    )


def _write_summary(root, args, swaps, backrun_rows, noncanonical, pending_seen, fault, policies):
    with RpcBudget(root / "original.sqlite3", policies, read_only=True) as budget:
        counts = budget.counts()
    positive = [s for s in swaps if s["backrun_positive"]]
    floor_positive = [s for s in positive if s.get("meets_free_floor")]
    seen_pending = [s for s in swaps if s["seen_pending"]]
    # The real economic denominator: router swaps that touched a pool we can actually route
    # through. A swap into a long-tail token we hold no anchor pool for can never be backrun by us,
    # so counting it against the hit rate would understate the edge on reachable flow.
    routable = [s for s in swaps if s["touched_pools"]]
    leads = [s["lead_ms"] for s in seen_pending if s["lead_ms"] is not None]
    pos_nets = [int(s["best_net_native_wei"]) for s in positive]
    out = {
        "schema": "oasis.bsc-backrun-economics.v1",
        "note": (
            "read-only; post-inclusion real state; no bundle sent; no auth; free endpoints; USD 0"
        ),
        "chain": "bsc",
        "blocks_target": args.blocks,
        "max_swaps": args.max_swaps,
        "pending_seen": pending_seen,
        "matched_swaps": len(swaps),
        "matched_seen_pending": len(seen_pending),
        "pending_coverage_pct": (round(100 * len(seen_pending) / len(swaps), 1) if swaps else None),
        "routable_swaps": len(routable),
        "backrun_positive_swaps": len(positive),
        "backrun_positive_rate_pct": (
            round(100 * len(positive) / len(routable), 2) if routable else None
        ),
        "backrun_positive_meeting_free_floor": len(floor_positive),
        "positive_heights": len({s["height"] for s in positive}),
        "lead_ms_p50": pct(leads, 0.5),
        "lead_ms_p90": pct(leads, 0.9),
        "net_native_wei_p50": str(sorted(pos_nets)[len(pos_nets) // 2]) if pos_nets else None,
        "net_native_wei_max": str(max(pos_nets)) if pos_nets else None,
        "free_floor_gwei": FREE_FLOOR_GWEI,
        "routers": ROUTERS,
        "gas_model": {
            "base": BASE_GAS,
            "cl_hop": CL_HOP_GAS,
            "v2_hop": V2_HOP_GAS,
            "tip_wei": CHAINS["bsc"].tip_wei,
            "calibrated": False,
        },
        "swaps": swaps[:1000],
        "blocks": backrun_rows,
        "noncanonical_heads": noncanonical,
        "fault": fault,
        "ledger": counts,
        "source_sha256": sha256_hex(Path(__file__).read_bytes()),
    }
    (root / "summary.json").write_bytes(canonical_json(out))
    print(
        json.dumps(
            {
                k: out[k]
                for k in (
                    "matched_swaps",
                    "backrun_positive_swaps",
                    "backrun_positive_meeting_free_floor",
                    "lead_ms_p50",
                    "net_native_wei_p50",
                    "fault",
                    "ledger",
                )
            }
        )
    )


if __name__ == "__main__":
    main()
