"""Measure reachability and latency to free BSC private-relay endpoints, read-only.

For each relay this sends only harmless probes: a JSON-RPC ``eth_chainId`` (and, where the host
answers public reads, ``eth_blockNumber``) over HTTPS, timing the round trip. It NEVER submits a
bundle, a transaction, or any signing-bearing method; no key, auth header or wallet is used. Hosts
that gate reads behind an Authorization header are expected to reject with an auth error, which is
recorded as "reachable, auth-gated" rather than a failure — the point is the network path and TLS
round trip from this host, not access.

This supports the owner's free-tier evaluation of BSC private bundle channels. Research only;
sending a bundle is a separate, explicitly authorized live action and is out of scope here.
"""

from __future__ import annotations

import argparse
import gzip
import json
import time
from pathlib import Path

import httpx

# name -> (url, note). All documented free/public relay or builder endpoints. Read-only probes only.
RELAYS: dict[str, tuple[str, str]] = {
    "48club-rpc": ("https://rpc.48.club", "48 Club public RPC, free unsigned guest"),
    "48club-puissant": (
        "https://puissant-builder.48.club",
        "48 Club Puissant builder (eth_sendBundle)",
    ),
    "blockrazor-bsc": (
        "https://bsc.blockrazor.xyz",
        "BlockRazor BSC general RPC (eth_sendMevBundle)",
    ),
    "bloxroute-protect": ("https://bsc.rpc.blxrbdn.com", "bloXroute BSC protect RPC"),
    "bloxroute-cloud-api": (
        "https://api.blxrbdn.com",
        "bloXroute Cloud API (blxr_submit_bundle, auth-gated)",
    ),
}
SAMPLES = 8
MIN_INTERVAL_MS = 50


def pct(xs: list[float], p: float) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    k = max(0, min(len(xs) - 1, round((len(xs) - 1) * p)))
    return round(xs[k], 1)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    root: Path = args.root
    root.mkdir(parents=True)
    rows = []
    n = 0
    with (
        httpx.Client(timeout=10, trust_env=False, follow_redirects=False) as client,
        gzip.open(root / "wire.jsonl.gz", "xt") as wire,
    ):
        last = [0.0]

        def call(url: str, method: str) -> tuple[int, str, float]:
            nonlocal n
            gap = MIN_INTERVAL_MS - (time.monotonic() * 1000 - last[0])
            if gap > 0:
                time.sleep(gap / 1000)
            n += 1
            body = json.dumps({"jsonrpc": "2.0", "id": n, "method": method, "params": []})
            t0 = time.monotonic()
            try:
                reply = client.post(url, content=body, headers={"Content-Type": "application/json"})
                dt = (time.monotonic() - t0) * 1000
                last[0] = time.monotonic() * 1000
                text = reply.text[:600]
                status = reply.status_code
            except Exception as exc:  # noqa: BLE001 - record transport failure and move on
                dt = (time.monotonic() - t0) * 1000
                last[0] = time.monotonic() * 1000
                status, text = -1, f"transport error: {exc}"
            wire.write(
                json.dumps(
                    {
                        "n": n,
                        "url": url,
                        "method": method,
                        "status": status,
                        "ms": round(dt, 1),
                        "response": text,
                    }
                )
                + "\n"
            )
            return status, text, dt

        for name, (url, note) in RELAYS.items():
            rec: dict[str, object] = {"name": name, "url": url, "note": note}
            rtts: list[float] = []
            chain_id: str | None = None
            auth_gated = False
            for _ in range(SAMPLES):
                status, text, dt = call(url, "eth_chainId")
                if status == 200:
                    try:
                        res = json.loads(text)
                    except json.JSONDecodeError:
                        res = {}
                    if isinstance(res, dict) and "result" in res:
                        rtts.append(dt)
                        chain_id = str(res["result"])
                    elif isinstance(res, dict) and "error" in res:
                        auth_gated = True
                        rtts.append(dt)
                elif status in (401, 403):
                    auth_gated = True
                    rtts.append(dt)
                elif status > 0:
                    rtts.append(dt)
            rec["chain_id"] = chain_id
            rec["auth_gated"] = auth_gated
            rec["rtt_p50_ms"] = pct(rtts, 0.5)
            rec["rtt_min_ms"] = round(min(rtts), 1) if rtts else None
            rec["samples_ok"] = len(rtts)
            if chain_id is not None:
                rec["reachable"] = "yes, public read"
            elif auth_gated:
                rec["reachable"] = "yes, auth-gated (expected)"
            elif rtts:
                rec["reachable"] = "yes, non-200"
            else:
                rec["reachable"] = "no"
            rows.append(rec)
            keys = ("reachable", "chain_id", "rtt_p50_ms", "rtt_min_ms", "samples_ok")
            print(name, json.dumps({k: rec.get(k) for k in keys}))
    out = {
        "schema": "oasis.bsc-relay-latency.v1",
        "note": "read-only reachability and latency; no bundle or transaction sent; no auth used",
        "samples_per_relay": SAMPLES,
        "rows": rows,
        "usd": 0,
    }
    (root / "summary.json").write_text(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
