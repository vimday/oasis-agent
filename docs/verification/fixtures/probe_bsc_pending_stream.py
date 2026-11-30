"""Measure whether free BSC endpoints give a usable pending-transaction stream, read-only.

For each source with a WebSocket, subscribes to ``newPendingTransactions`` and ``newHeads``. It
records the first time each pending hash is seen. For every new block it fetches the block with full
transactions once, and for each included transaction that was seen pending, computes the lead time
(block receive time minus first-seen time) — how far ahead of inclusion the source let us see it.
It reports, per source: whether the pending subscription is accepted at all, pending-tx rate, the
share of included transactions that were seen pending first, and the lead-time distribution.

This tests whether the free tier offers early opportunity visibility, which the paid block/mempool
streams otherwise sell. Nothing is signed or broadcast; only eth_subscribe and one block read per
head. All endpoints are free public ones; no paid budget, no auth header, no wallet. Research only.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import time
from pathlib import Path

import httpx
import websockets

# name -> (ws_url, http_url). Free endpoints that need no token.
# Token-gated relays (bloXroute Cloud API) are out of scope here.
SOURCES: dict[str, tuple[str, str]] = {
    "publicnode": ("wss://bsc-rpc.publicnode.com", "https://bsc-rpc.publicnode.com"),
    "48club-rpc": ("wss://rpc.48.club", "https://rpc.48.club"),
    "48club-puissant": ("wss://puissant-builder.48.club/", "https://puissant-builder.48.club"),
    "blockrazor": ("wss://bsc.blockrazor.xyz", "https://bsc.blockrazor.xyz"),
}
BLOCKS = 20
MAX_TRACKED = 200_000  # cap the first-seen map so memory stays bounded on a firehose


def pct(xs: list[float], p: float) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    k = max(0, min(len(xs) - 1, round((len(xs) - 1) * p)))
    return round(xs[k], 1)


async def probe(name: str, ws_url: str, http_url: str, wire) -> dict[str, object]:
    rec: dict[str, object] = {"name": name, "ws_url": ws_url}
    first_seen: dict[str, float] = {}
    leads: list[float] = []
    pending_count = 0
    included = 0
    seen_included = 0
    pending_ok = False
    errors: list[str] = []

    async def read_block(client: httpx.AsyncClient, bh: str) -> dict | None:
        body = json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "eth_getBlockByHash", "params": [bh, True]}
        )
        reply = await client.post(
            http_url, content=body, headers={"Content-Type": "application/json"}
        )
        wire.write(
            json.dumps({"src": name, "kind": "block", "hash": bh, "status": reply.status_code})
            + "\n"
        )
        env = reply.json()
        res = env.get("result")
        return res if isinstance(res, dict) else None

    try:
        async with (
            httpx.AsyncClient(timeout=15, trust_env=False, follow_redirects=False) as client,
            websockets.connect(ws_url, open_timeout=15, ping_interval=20, max_size=8_000_000) as ws,
        ):
            await ws.send(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "eth_subscribe",
                        "params": ["newPendingTransactions"],
                    }
                )
            )
            reply1 = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
            pending_ok = "result" in reply1
            if not pending_ok:
                errors.append(f"pending sub rejected: {reply1.get('error')}")
            await ws.send(
                json.dumps(
                    {"jsonrpc": "2.0", "id": 2, "method": "eth_subscribe", "params": ["newHeads"]}
                )
            )
            await asyncio.wait_for(ws.recv(), timeout=15)  # newHeads sub id (id=2)

            blocks = 0
            while blocks < BLOCKS:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=60))
                if msg.get("method") != "eth_subscription":
                    continue
                result = msg["params"]["result"]
                now = time.time()
                if isinstance(result, str):  # a pending tx hash
                    pending_count += 1
                    if len(first_seen) < MAX_TRACKED and result not in first_seen:
                        first_seen[result] = now
                elif isinstance(result, dict) and "number" in result:  # a new head
                    blocks += 1
                    blk = await read_block(client, result["hash"])
                    if blk is None:
                        continue
                    for tx in blk.get("transactions", []):
                        h = tx["hash"] if isinstance(tx, dict) else tx
                        included += 1
                        if h in first_seen:
                            seen_included += 1
                            leads.append((now - first_seen[h]) * 1000)
    except Exception as exc:  # noqa: BLE001 - record and summarize what we got
        errors.append(f"{type(exc).__name__}: {exc}")

    rec["pending_subscription"] = "accepted" if pending_ok else "rejected"
    rec["pending_seen"] = pending_count
    rec["included_txs"] = included
    rec["included_seen_pending"] = seen_included
    rec["coverage_pct"] = round(100 * seen_included / included, 1) if included else None
    rec["lead_ms_p50"] = pct(leads, 0.5)
    rec["lead_ms_p90"] = pct(leads, 0.9)
    rec["errors"] = errors or None
    return rec


async def amain(root: Path) -> None:
    root.mkdir(parents=True)  # noqa: ASYNC240 - one-shot setup before any await
    rows = []
    with gzip.open(root / "wire.jsonl.gz", "xt") as wire:
        for name, (ws_url, http_url) in SOURCES.items():
            print(f"== {name} ==", flush=True)
            rec = await probe(name, ws_url, http_url, wire)
            rows.append(rec)
            keys = (
                "pending_subscription",
                "pending_seen",
                "coverage_pct",
                "lead_ms_p50",
                "lead_ms_p90",
                "errors",
            )
            print(json.dumps({k: rec.get(k) for k in keys}), flush=True)
    out = {
        "schema": "oasis.bsc-pending-stream.v1",
        "note": "read-only eth_subscribe; no tx sent; no auth; free endpoints only",
        "blocks_target": BLOCKS,
        "rows": rows,
        "usd": 0,
    }
    (root / "summary.json").write_text(json.dumps(out, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    asyncio.run(amain(args.root))


if __name__ == "__main__":
    main()
