"""Remote half of the inclusion-latency probe. Standard library only; holds no key.

Reads a job of already-signed transactions from stdin, waits for each new head on the head
source, sleeps the job's offset, sends the raw transaction once to its send endpoint, and polls
the receipt source until the receipt appears. Every request is first reserved in a local sqlite
counter capped by the job; the first error stops the run and nothing is resent. Prints one JSON
result on stdout. Raw transactions are never written to disk or echoed.
"""

import http.client
import json
import socket
import sqlite3
import sys
import time
from typing import Any
from urllib.parse import urlparse


class Lane:
    def __init__(self, cap: int, ledger: str) -> None:
        self.db = sqlite3.connect(ledger, isolation_level=None)
        self.db.execute("create table if not exists r (n integer primary key, url text, m text)")
        if self.db.execute("select count(*) from r").fetchone()[0]:
            raise RuntimeError("ledger is not new")
        self.cap, self.conns, self.log = cap, {}, []

    def call(self, url: str, method: str, params: list) -> tuple[Any, int, int]:
        n = self.db.execute("select count(*) from r").fetchone()[0]
        if n >= self.cap:
            raise RuntimeError("request cap reached")
        self.db.execute("insert into r (url, m) values (?, ?)", (url, method))
        u = urlparse(url)
        if not u.hostname or u.scheme != "https":
            raise RuntimeError("https endpoint required")
        conn = self.conns.get(u.hostname)
        if conn is None:
            conn = http.client.HTTPSConnection(u.hostname, 443, timeout=8)
            self.conns[u.hostname] = conn
        body = json.dumps(
            {"jsonrpc": "2.0", "id": n + 1, "method": method, "params": params}
        ).encode()
        sent, wall = time.monotonic_ns(), time.time_ns()
        conn.request("POST", u.path or "/", body, {"Content-Type": "application/json"})
        reply = conn.getresponse()
        raw = reply.read()
        got = time.monotonic_ns()
        self.log.append(
            {
                "n": n + 1,
                "host": u.hostname,
                "m": method,
                "status": reply.status,
                "rtt_ms": round((got - sent) / 1e6, 2),
                "wall_ns": wall,
            }
        )
        if reply.status != 200:
            raise RuntimeError(f"{u.hostname} HTTP {reply.status}")
        env = json.loads(raw)
        if "error" in env or "result" not in env:
            raise RuntimeError(f"{u.hostname} {method} error {env.get('error')}")
        return env["result"], sent, wall


def head(block: dict) -> tuple[int, int]:
    for key in ("timestampMs", "milliTimestamp"):
        if key in block:
            return int(block["number"], 16), int(block[key], 16)
    return int(block["number"], 16), int(block["timestamp"], 16) * 1000


def main() -> None:
    job = json.loads(sys.stdin.read())
    lane = Lane(int(job["cap"]), job["ledger"])
    rows, fault = [], None
    try:
        number, _ = head(lane.call(job["head_url"], "eth_getBlockByNumber", ["latest", False])[0])
        last = number
        for tx in job["txs"]:
            while True:
                block, _, wall = lane.call(
                    job["head_url"], "eth_getBlockByNumber", ["latest", False]
                )
                number, ts_ms = head(block)
                if number > last:
                    break
                time.sleep(job["poll_ms"] / 1000)
            seen_wall = wall
            target = time.monotonic_ns() + int(tx["offset_ms"]) * 1_000_000
            while (left := target - time.monotonic_ns()) > 0:
                time.sleep(left / 1e9)
            result, sent, sent_wall = lane.call(
                tx["send_url"], "eth_sendRawTransaction", [tx["raw"]]
            )
            ack = time.monotonic_ns()
            if result != tx["hash"]:
                raise RuntimeError("endpoint returned a different hash")
            deadline = time.monotonic() + job["receipt_timeout_s"]
            receipt, rwall = None, 0
            while time.monotonic() < deadline:
                receipt, _, rwall = lane.call(
                    job["receipt_url"], "eth_getTransactionReceipt", [tx["hash"]]
                )
                if receipt:
                    break
                time.sleep(job["poll_ms"] / 1000)
            if not receipt:
                raise RuntimeError(f"no receipt for {tx['hash']}")
            included = int(receipt["blockNumber"], 16)
            rows.append(
                {
                    "hash": tx["hash"],
                    "nonce": tx["nonce"],
                    "offset_ms": tx["offset_ms"],
                    "send_host": urlparse(tx["send_url"]).hostname,
                    "head_seen": number,
                    "head_ts_ms": ts_ms,
                    "head_seen_after_block_ts_ms": round(seen_wall / 1e6 - ts_ms, 1),
                    "sent_wall_ns": sent_wall,
                    "send_ack_ms": round((ack - sent) / 1e6, 2),
                    "receipt_seen_after_send_ms": round((rwall - sent_wall) / 1e6, 1),
                    "included": included,
                    "blocks_after_head": included - number,
                    "index": int(receipt["transactionIndex"], 16),
                    "status": receipt["status"],
                }
            )
            last = included
    except (RuntimeError, OSError, ValueError, KeyError, http.client.HTTPException) as exc:
        fault = f"{type(exc).__name__}: {exc}"
    print(
        json.dumps(
            {
                "host": socket.gethostname(),
                "chain": job["chain"],
                "rows": rows,
                "fault": fault,
                "requests": len(lane.log),
                "log": lane.log,
            }
        )
    )


if __name__ == "__main__":
    main()
