"""Compare free BSC data sources on how fast they let us *see* a new block, read-only.

For each source with a WebSocket URL, subscribes to ``newHeads`` and, for every head, records
how far the head arrives behind the block timestamp (``head_delay_ms``) and how long a
``eth_getBlockByHash`` for that exact head takes on the source's HTTP URL (``hash_read_ms``),
noting whether the block is already served. A few ``eth_chainId`` calls measure raw round trip.

Nothing is signed or broadcast. Every endpoint is a free public one; no paid budget is touched.
Requests and responses are kept gzip-compressed and a summary with p50/p90 per source is written.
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

# name -> (ws_url, http_url). All free public endpoints. A source that fails to connect is skipped.
SOURCES: dict[str, tuple[str, str]] = {
    "publicnode": ("wss://bsc-rpc.publicnode.com", "https://bsc-rpc.publicnode.com"),
    "drpc": ("wss://bsc.drpc.org", "https://bsc.drpc.org"),
    "blockrazor": (
        "wss://bsc.blockrazor.xyz",
        "https://bsc.blockrazor.xyz",
    ),
    "nodereal-meganode": (
        "wss://bsc-mainnet.nodereal.io/ws/v1/64",
        "https://bsc-mainnet.nodereal.io/v1/64",
    ),
    "one-rpc": ("", "https://1rpc.io/bnb"),
    "bnbchain-official": ("", "https://bsc-dataseed.bnbchain.org"),
}
HEADS = 80
RTT_SAMPLES = 10
MIN_INTERVAL_MS = 40  # floor between HTTP reads on one source, to stay gentle on free endpoints


def pct(xs: list[float], p: float) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    k = max(0, min(len(xs) - 1, round((len(xs) - 1) * p)))
    return round(xs[k], 1)


def note_error(rec: dict[str, object], msg: str) -> None:
    errs = rec.setdefault("errors", [])
    assert isinstance(errs, list)
    errs.append(msg)


async def probe_source(name: str, ws_url: str, http_url: str, wire) -> dict[str, object]:
    rec: dict[str, object] = {"name": name, "ws_url": ws_url, "http_url": http_url}
    n = [0]
    last_read = [0.0]

    async with httpx.AsyncClient(timeout=15, trust_env=False, follow_redirects=False) as http:

        async def call(method: str, params: list[object]) -> tuple[object, float]:
            gap = MIN_INTERVAL_MS - (time.monotonic() * 1000 - last_read[0])
            if gap > 0:
                await asyncio.sleep(gap / 1000)
            n[0] += 1
            body = json.dumps({"jsonrpc": "2.0", "id": n[0], "method": method, "params": params})
            t0 = time.monotonic()
            reply = await http.post(
                http_url, content=body, headers={"Content-Type": "application/json"}
            )
            dt = (time.monotonic() - t0) * 1000
            last_read[0] = time.monotonic() * 1000
            wire.write(
                json.dumps(
                    {
                        "src": name,
                        "n": n[0],
                        "request": body,
                        "status": reply.status_code,
                        "ms": round(dt, 1),
                        "response": reply.text[:4000],
                    }
                )
                + "\n"
            )
            env = reply.json()
            return env.get("result"), dt

        # Raw round trip on the HTTP URL.
        rtts: list[float] = []
        for _ in range(RTT_SAMPLES):
            try:
                _, dt = await call("eth_chainId", [])
                rtts.append(dt)
            except Exception as exc:  # noqa: BLE001 - record and move on
                note_error(rec, f"chainId: {exc}")
        rec["rtt_p50_ms"] = pct(rtts, 0.5)
        rec["rtt_p90_ms"] = pct(rtts, 0.9)

        if not ws_url:
            rec["note"] = "HTTP only; no newHeads timing"
            rec["requests"] = n[0]
            return rec

        head_delay: list[float] = []
        hash_read: list[float] = []
        served = 0
        try:
            async with websockets.connect(
                ws_url, open_timeout=15, ping_interval=20, max_size=4_000_000
            ) as ws:
                await ws.send(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 0,
                            "method": "eth_subscribe",
                            "params": ["newHeads"],
                        }
                    )
                )
                await asyncio.wait_for(ws.recv(), timeout=15)  # subscription id
                got = 0
                while got < HEADS:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=30))
                    if msg.get("method") != "eth_subscription":
                        continue
                    t_recv = time.time()
                    head = msg["params"]["result"]
                    ts = int(head["timestamp"], 16)
                    bh = head["hash"]
                    head_delay.append(t_recv * 1000 - ts * 1000)
                    try:
                        blk, dt = await call("eth_getBlockByHash", [bh, False])
                        hash_read.append(dt)
                        if isinstance(blk, dict) and blk.get("hash") == bh:
                            served += 1
                    except Exception as exc:  # noqa: BLE001
                        note_error(rec, f"read {bh[:10]}: {exc}")
                    got += 1
        except Exception as exc:  # noqa: BLE001
            note_error(rec, f"ws: {exc}")

        rec["heads"] = len(head_delay)
        rec["head_delay_p50_ms"] = pct(head_delay, 0.5)
        rec["head_delay_p90_ms"] = pct(head_delay, 0.9)
        rec["hash_read_p50_ms"] = pct(hash_read, 0.5)
        rec["hash_read_p90_ms"] = pct(hash_read, 0.9)
        rec["served_by_hash"] = f"{served}/{len(hash_read)}"
        rec["requests"] = n[0]
        return rec


async def amain(root: Path) -> None:
    root.mkdir(parents=True)  # noqa: ASYNC240 - one-shot setup before any await
    rows = []
    with gzip.open(root / "wire.jsonl.gz", "xt") as wire:
        for name, (ws_url, http_url) in SOURCES.items():
            print(f"== {name} ==", flush=True)
            rec = await probe_source(name, ws_url, http_url, wire)
            rows.append(rec)
            keys = (
                "rtt_p50_ms",
                "head_delay_p50_ms",
                "head_delay_p90_ms",
                "hash_read_p50_ms",
                "served_by_hash",
                "heads",
                "errors",
            )
            print(json.dumps({k: rec.get(k) for k in keys}), flush=True)
    out = {
        "schema": "oasis.bsc-free-source-probe.v1",
        "heads_target": HEADS,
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
