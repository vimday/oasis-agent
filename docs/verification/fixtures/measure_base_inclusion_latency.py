"""Owner-authorized live probe: how long a Base transaction takes to reach a flashblock.

Sends at most ``--count`` zero-value self-transfers (21,000 gas, no calldata) from the account
whose key is in ``.env``, one per new head, each after a different offset from when the head was
seen locally. Each is sent once to the official preconfirmation endpoint, which is then polled
for the receipt; the including block is read from two sources to record the position and the
priority fees around it. The run stops at the first send error, nonce or balance disagreement,
or missing receipt, and never resends. Every request is reserved on a new ledger first.

The key is read only inside this process and never printed or written. Raw signed bytes are not
retained; only their SHA-256 and the transaction hash are.
"""

import argparse
import json
import time
from pathlib import Path

import httpx
from eth_account import Account

from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget

CHAIN_ID = 8453
SOURCES = {
    "preconf": "https://mainnet-preconf.base.org",
    "official": "https://mainnet.base.org",
    "state": "https://base-rpc.publicnode.com",
}
ACCOUNT = "0xE653dF20A8c525eDF381942fFC47704B7bDFe97d"
MAX_COUNT = 5
OFFSETS_MS = (0, 400, 800, 1_200, 1_600)
GAS = 21_000
PRIORITY_WEI = 1_000_000
MAX_FEE_WEI = 100_000_000  # 0.1 gwei; worst case 5 x 21,000 x 0.1 gwei = 1.05e13 wei
MIN_BALANCE_WEI = 10**15
POLL_MS = 50
FAST_POLL_S = 4
SLOW_POLL_S = 30
POLICIES = (
    BudgetPolicy("preconf", MAX_COUNT * (60 + FAST_POLL_S * 1000 // POLL_MS + SLOW_POLL_S + 2), 0),
    BudgetPolicy("official", 8 + MAX_COUNT * 3, 100),
    BudgetPolicy("state", 8 + MAX_COUNT * 3, 100),
)


def private_key() -> str:
    for line in Path(".env").read_text().splitlines():
        if line.startswith("OASIS_PRIVATE_KEY="):
            return line.split("=", 1)[1].strip().strip("\"'")
    raise RuntimeError("OASIS_PRIVATE_KEY missing from .env")


class Rpc:
    """JSON-RPC with ledger reservation first and retained request metadata."""

    def __init__(self, root: Path, client: httpx.Client) -> None:
        self.root, self.client, self.count = root, client, 0
        self.meta = (root / "rpc.jsonl").open("x")

    def call(self, source: str, method: str, params: list[object], *, redact: bool = False):
        self.count += 1
        with RpcBudget(self.root / "original.sqlite3", POLICIES, require_existing=True) as budget:
            while wait := budget.reserve(source, now_ms=time.time_ns() // 1_000_000):
                time.sleep(wait / 1000 + 0.001)
        body = canonical_json(
            {"jsonrpc": "2.0", "id": self.count, "method": method, "params": params}
        )
        prefix = self.root / "rpc" / f"{self.count:04d}-{source}-{method}"
        if not redact:
            prefix.with_suffix(".request").write_bytes(body)
        sent_ns, sent_wall = time.monotonic_ns(), time.time_ns()
        reply = self.client.post(
            SOURCES[source], content=body, headers={"Content-Type": "application/json"}
        )
        received_ns = time.monotonic_ns()
        raw = reply.content
        prefix.with_suffix(".response").write_bytes(raw)
        self.meta.write(
            json.dumps(
                {
                    "n": self.count,
                    "source": source,
                    "method": method,
                    "status": reply.status_code,
                    "sent_ns": sent_ns,
                    "sent_wall_ns": sent_wall,
                    "received_ns": received_ns,
                    "request_sha256": sha256_hex(body),
                    "response_sha256": sha256_hex(raw),
                    "request_redacted": redact,
                }
            )
            + "\n"
        )
        self.meta.flush()
        if reply.status_code != 200:
            raise RuntimeError(f"{source} HTTP {reply.status_code}")
        env = json.loads(raw)
        if env.get("id") != self.count or "result" not in env or "error" in env:
            raise RuntimeError(f"{source} RPC error {env.get('error')}")
        return env["result"], sent_ns, received_ns


def account_state(rpc: Rpc) -> dict[str, int]:
    seen = {}
    for source in ("official", "state"):
        latest, _, _ = rpc.call(source, "eth_getTransactionCount", [ACCOUNT, "latest"])
        pending, _, _ = rpc.call(source, "eth_getTransactionCount", [ACCOUNT, "pending"])
        balance, _, _ = rpc.call(source, "eth_getBalance", [ACCOUNT, "latest"])
        seen[source] = (int(latest, 16), int(pending, 16), int(balance, 16))
    if len(set(seen.values())) != 1:
        raise RuntimeError(f"sources disagree on account state: {seen}")
    latest, pending, balance = seen["official"]
    if latest != pending:
        raise RuntimeError("account has a pending transaction")
    return {"nonce": latest, "balance_wei": balance}


def next_head(rpc: Rpc, after: int) -> tuple[int, int, int]:
    """Poll the preconf endpoint until a block above ``after``; return number, base fee, seen."""
    for _ in range(60):
        block, _, received = rpc.call("preconf", "eth_getBlockByNumber", ["latest", False])
        number = int(block["number"], 16)
        if number > after:
            return number, int(block["baseFeePerGas"], 16), received
        time.sleep(POLL_MS / 1000)
    raise RuntimeError("no new head within the poll cap")


def wait_preconf_receipt(rpc: Rpc, tx_hash: str) -> tuple[dict, int]:
    deadline = time.monotonic() + FAST_POLL_S
    while time.monotonic() < deadline:
        receipt, _, received = rpc.call("preconf", "eth_getTransactionReceipt", [tx_hash])
        if receipt:
            return receipt, received
        time.sleep(POLL_MS / 1000)
    deadline = time.monotonic() + SLOW_POLL_S
    while time.monotonic() < deadline:
        receipt, _, received = rpc.call("preconf", "eth_getTransactionReceipt", [tx_hash])
        if receipt:
            return receipt, received
        time.sleep(1)
    raise RuntimeError(f"no preconfirmation receipt for {tx_hash}")


def settled(rpc: Rpc, tx_hash: str, number: int) -> dict[str, object]:
    for _ in range(20):
        head, _, _ = rpc.call("official", "eth_blockNumber", [])
        if int(head, 16) >= number:
            break
        time.sleep(1)
    receipts = {}
    for source in ("official", "state"):
        receipt, _, _ = rpc.call(source, "eth_getTransactionReceipt", [tx_hash])
        if not receipt:
            raise RuntimeError(f"{source} has no receipt for {tx_hash}")
        receipts[source] = {
            k: receipt[k]
            for k in (
                "blockHash",
                "blockNumber",
                "transactionIndex",
                "status",
                "gasUsed",
                "effectiveGasPrice",
            )
        }
    if receipts["official"] != receipts["state"]:
        raise RuntimeError(f"sources disagree on receipt: {receipts}")
    block, _, _ = rpc.call(
        "official", "eth_getBlockByHash", [receipts["official"]["blockHash"], True]
    )
    base_fee = int(block["baseFeePerGas"], 16)
    tips = [
        min(
            int(t.get("maxPriorityFeePerGas", t["gasPrice"]), 16),
            int(t.get("maxFeePerGas", t["gasPrice"]), 16) - base_fee,
        )
        for t in block["transactions"]
        if t["type"] != "0x7e"
    ]
    return {
        "receipt": receipts["official"],
        "block_timestamp": int(block["timestamp"], 16),
        "block_transactions": len(block["transactions"]),
        "block_priority_per_gas": tips,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--count", type=int, default=MAX_COUNT)
    parser.add_argument("--dry-run", action="store_true", help="sign but never send")
    args = parser.parse_args()
    if not 1 <= args.count <= MAX_COUNT:
        raise SystemExit(f"--count must be in 1..{MAX_COUNT}")
    root: Path = args.root
    (root / "rpc").mkdir(parents=True)
    with RpcBudget(root / "original.sqlite3", POLICIES):
        pass
    signer = Account.from_key(private_key())
    if signer.address != ACCOUNT:
        raise RuntimeError("key in .env does not match the authorized account")
    rows: list[dict[str, object]] = []
    fault = None
    with httpx.Client(timeout=10, trust_env=False, follow_redirects=False) as client:
        rpc = Rpc(root, client)
        start = account_state(rpc)
        if start["balance_wei"] < MIN_BALANCE_WEI:
            raise RuntimeError("balance below the floor")
        nonce = start["nonce"]
        head, _, _ = rpc.call("preconf", "eth_blockNumber", [])
        last = int(head, 16)
        try:
            for i in range(args.count):
                offset = OFFSETS_MS[i]
                number, base_fee, seen_ns = next_head(rpc, last)
                if base_fee + PRIORITY_WEI > MAX_FEE_WEI:
                    raise RuntimeError("base fee above the fee cap")
                tx = {
                    "chainId": CHAIN_ID,
                    "nonce": nonce,
                    "to": ACCOUNT,
                    "value": 0,
                    "gas": GAS,
                    "maxPriorityFeePerGas": PRIORITY_WEI,
                    "maxFeePerGas": MAX_FEE_WEI,
                    "data": b"",
                    "type": 2,
                }
                signed = signer.sign_transaction(tx)
                raw = "0x" + bytes(signed.raw_transaction).hex()
                tx_hash = "0x" + bytes(signed.hash).hex()
                row: dict[str, object] = {
                    "i": i,
                    "nonce": nonce,
                    "offset_ms": offset,
                    "head_seen": number,
                    "head_base_fee": base_fee,
                    "tx_hash": tx_hash,
                    "raw_sha256": sha256_hex(bytes(signed.raw_transaction)),
                }
                rows.append(row)
                if args.dry_run:
                    last = number
                    continue
                target = seen_ns + offset * 1_000_000
                while (left := target - time.monotonic_ns()) > 0:
                    time.sleep(left / 1e9)
                result, sent_ns, ack_ns = rpc.call(
                    "preconf", "eth_sendRawTransaction", [raw], redact=True
                )
                if result != tx_hash:
                    raise RuntimeError("node returned a different transaction hash")
                receipt, preconf_ns = wait_preconf_receipt(rpc, tx_hash)
                included = int(receipt["blockNumber"], 16)
                row.update(
                    {
                        "sent_after_head_ms": (sent_ns - seen_ns) / 1e6,
                        "send_ack_ms": (ack_ns - sent_ns) / 1e6,
                        "preconf_receipt_after_send_ms": (preconf_ns - sent_ns) / 1e6,
                        "preconf_block": included,
                        "preconf_index": int(receipt["transactionIndex"], 16),
                        "blocks_after_head": included - number,
                    }
                )
                row["settled"] = settled(rpc, tx_hash, included)
                if row["settled"]["receipt"]["status"] != "0x1":
                    raise RuntimeError("self-transfer did not succeed")
                print(json.dumps({k: v for k, v in row.items() if k != "settled"}), flush=True)
                nonce += 1
                last = included
        except (RuntimeError, ValueError, KeyError, httpx.HTTPError) as exc:  # never retried
            fault = f"{type(exc).__name__}: {exc}"
            print("STOP", fault, flush=True)
        end = account_state(rpc)
    with RpcBudget(root / "original.sqlite3", POLICIES, read_only=True) as budget:
        counts = budget.counts()
    out = {
        "schema": "oasis.base-inclusion-latency.v1",
        "account": ACCOUNT,
        "chain_id": CHAIN_ID,
        "dry_run": args.dry_run,
        "start": start,
        "end": end,
        "spent_wei": start["balance_wei"] - end["balance_wei"],
        "rows": rows,
        "fault": fault,
        "ledger": counts,
        "source_sha256": sha256_hex(Path(__file__).read_bytes()),
    }
    (root / "summary.json").write_bytes(canonical_json(out))


if __name__ == "__main__":
    main()
