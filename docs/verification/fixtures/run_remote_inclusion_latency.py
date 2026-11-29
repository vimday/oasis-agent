"""Owner-authorized live probe: inclusion latency when broadcast from a remote host.

Signs zero-value self-transfers locally with the key from ``.env``, then ships only the signed
bytes to a remote host (``oasis-tokyo`` over IAP) that runs ``remote_inclusion_probe.py``: wait
for a new head, send once, poll for the receipt. The key never leaves this process. Locally,
before signing, nonce, pending nonce and balance must agree on two sources; afterwards every
receipt is re-read from two sources and the including block is read to record position and
priority fees. Every local request is reserved on a new ledger first. Raw signed bytes are not
retained; only their SHA-256 and the transaction hash are.
"""

import argparse
import json
import subprocess
import time
from pathlib import Path

import httpx
from eth_account import Account

from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget

ACCOUNT = "0xE653dF20A8c525eDF381942fFC47704B7bDFe97d"
REMOTE = [
    "gcloud",
    "compute",
    "ssh",
    "oasis-tokyo",
    "--project=project-ff5f81e1-75cb-4887-8df",
    "--zone=asia-northeast1-b",
    "--tunnel-through-iap",
    "--command",
]
PROBE = Path(__file__).with_name("remote_inclusion_probe.py")
MAX_TXS = 6
GAS_CAP = 30_000
# chain -> (chain id, read sources, head url, receipt url, send urls, priority wei, max fee wei)
CHAINS = {
    "base": (
        8453,
        ("https://mainnet.base.org", "https://base-rpc.publicnode.com"),
        "https://base-rpc.publicnode.com",
        "https://mainnet-preconf.base.org",
        ("https://mainnet-preconf.base.org", "https://base-rpc.publicnode.com"),
        1_000_000,
        100_000_000,
    ),
    "bsc": (
        56,
        ("https://bsc-dataseed.bnbchain.org", "https://bsc-rpc.publicnode.com"),
        "https://bsc-dataseed.bnbchain.org",
        "https://bsc-dataseed.bnbchain.org",
        ("https://bsc-dataseed.bnbchain.org", "https://bsc-rpc.publicnode.com"),
        50_000_000,
        100_000_000,
    ),
    "robinhood": (
        4663,
        ("https://rpc.mainnet.chain.robinhood.com", "https://robinhood-rpc.publicnode.com"),
        "https://robinhood-rpc.publicnode.com",
        "https://robinhood-rpc.publicnode.com",
        ("https://rpc.mainnet.chain.robinhood.com", "https://robinhood-rpc.publicnode.com"),
        0,
        100_000_000,
    ),
    "ethereum": (
        1,
        ("https://ethereum-rpc.publicnode.com", "https://eth.drpc.org"),
        "https://ethereum-rpc.publicnode.com",
        "https://ethereum-rpc.publicnode.com",
        ("https://ethereum-rpc.publicnode.com",),
        100_000_000,
        400_000_000,
    ),
}


def private_key() -> str:
    for line in Path(".env").read_text().splitlines():
        if line.startswith("OASIS_PRIVATE_KEY="):
            return line.split("=", 1)[1].strip().strip("\"'")
    raise RuntimeError("OASIS_PRIVATE_KEY missing from .env")


class Rpc:
    def __init__(self, root: Path, client: httpx.Client, sources: tuple[str, str]) -> None:
        self.root, self.client, self.sources, self.count = root, client, sources, 0
        self.policies = tuple(BudgetPolicy(f"s{i}", 60, 50) for i in range(len(sources)))

    def call(self, i: int, method: str, params: list[object]) -> object:
        self.count += 1
        with RpcBudget(self.root / "original.sqlite3", self.policies, require_existing=True) as b:
            while wait := b.reserve(f"s{i}", now_ms=time.time_ns() // 1_000_000):
                time.sleep(wait / 1000 + 0.001)
        body = canonical_json(
            {"jsonrpc": "2.0", "id": self.count, "method": method, "params": params}
        )
        prefix = self.root / "rpc" / f"{self.count:04d}-s{i}-{method}"
        prefix.with_suffix(".request").write_bytes(body)
        reply = self.client.post(
            self.sources[i], content=body, headers={"Content-Type": "application/json"}
        )
        prefix.with_suffix(".response").write_bytes(reply.content)
        if reply.status_code != 200:
            raise RuntimeError(f"source {i} HTTP {reply.status_code}")
        env = json.loads(reply.content)
        if "error" in env or "result" not in env:
            raise RuntimeError(f"source {i} RPC error {env.get('error')}")
        return env["result"]

    def agreed(self, method: str, params: list[object]) -> object:
        values = [self.call(i, method, params) for i in range(len(self.sources))]
        if any(v != values[0] for v in values):
            raise RuntimeError(f"sources disagree on {method}")
        return values[0]


def tip(tx: dict, base_fee: int) -> int:
    if "maxPriorityFeePerGas" in tx:
        return min(int(tx["maxPriorityFeePerGas"], 16), int(tx["maxFeePerGas"], 16) - base_fee)
    return int(tx["gasPrice"], 16) - base_fee


def run_probe(host: str, job: bytes) -> dict:
    if host == "local":
        import certifi  # noqa: PLC0415

        cmd = ["env", f"SSL_CERT_FILE={certifi.where()}", "python3", str(PROBE)]
    else:
        stage = subprocess.run(
            [*REMOTE, "cat > /tmp/remote_inclusion_probe.py"],
            input=PROBE.read_bytes(),
            capture_output=True,
            timeout=120,
            check=True,
        )
        del stage
        cmd = [*REMOTE, "python3 /tmp/remote_inclusion_probe.py"]
    done = subprocess.run(cmd, input=job, capture_output=True, timeout=900, check=False)
    lines = done.stdout.decode().strip().splitlines()
    if not lines:
        raise RuntimeError(f"probe produced no result (exit {done.returncode})")
    return json.loads(lines[-1])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--chain", choices=sorted(CHAINS), required=True)
    parser.add_argument("--host", choices=("tokyo", "local"), default="tokyo")
    parser.add_argument("--offsets", default="0,100,200,300")
    args = parser.parse_args()
    offsets = [int(x) for x in args.offsets.split(",")]
    if not 1 <= len(offsets) <= MAX_TXS:
        raise SystemExit(f"between 1 and {MAX_TXS} offsets")
    chain_id, sources, head_url, receipt_url, send_urls, priority, max_fee = CHAINS[args.chain]
    root: Path = args.root
    (root / "rpc").mkdir(parents=True)
    signer = Account.from_key(private_key())
    if signer.address != ACCOUNT:
        raise RuntimeError("key in .env does not match the authorized account")
    with httpx.Client(timeout=10, trust_env=False, follow_redirects=False) as client:
        rpc = Rpc(root, client, sources)
        with RpcBudget(root / "original.sqlite3", rpc.policies):
            pass
        if int(str(rpc.agreed("eth_chainId", [])), 16) != chain_id:
            raise RuntimeError("chain id differs")
        nonce = int(str(rpc.agreed("eth_getTransactionCount", [ACCOUNT, "latest"])), 16)
        if int(str(rpc.agreed("eth_getTransactionCount", [ACCOUNT, "pending"])), 16) != nonce:
            raise RuntimeError("account has a pending transaction")
        balance = int(str(rpc.agreed("eth_getBalance", [ACCOUNT, "latest"])), 16)
        gas = int(str(rpc.call(0, "eth_estimateGas", [{"from": ACCOUNT, "to": ACCOUNT}])), 16)
        latest = rpc.call(0, "eth_getBlockByNumber", ["latest", False])
        base_fee = int(latest.get("baseFeePerGas", "0x0"), 16)  # type: ignore[union-attr]
        if gas > GAS_CAP or base_fee + priority > max_fee:
            raise RuntimeError(f"gas {gas} or base fee {base_fee} above cap")
        worst = len(offsets) * gas * max_fee
        if worst * 2 > balance:
            raise RuntimeError(f"worst case {worst} wei exceeds half the balance {balance}")
        txs, public = [], []
        for i, offset in enumerate(offsets):
            signed = signer.sign_transaction(
                {
                    "chainId": chain_id,
                    "nonce": nonce + i,
                    "to": ACCOUNT,
                    "value": 0,
                    "gas": gas,
                    "maxPriorityFeePerGas": priority,
                    "maxFeePerGas": max_fee,
                    "data": b"",
                    "type": 2,
                }
            )
            raw = bytes(signed.raw_transaction)
            entry = {
                "nonce": nonce + i,
                "offset_ms": offset,
                "hash": "0x" + bytes(signed.hash).hex(),
                "send_url": send_urls[i % len(send_urls)],
            }
            public.append({**entry, "raw_sha256": sha256_hex(raw)})
            txs.append({**entry, "raw": "0x" + raw.hex()})
        job = {
            "chain": args.chain,
            "cap": 40 * len(offsets) + 400,
            "ledger": f"/tmp/oasis-inclusion-{args.chain}-{time.time_ns()}.sqlite3",
            "head_url": head_url,
            "receipt_url": receipt_url,
            "poll_ms": 25 if args.chain != "ethereum" else 250,
            "receipt_timeout_s": 30 if args.chain != "ethereum" else 90,
            "txs": txs,
        }
        result = run_probe(args.host, json.dumps(job).encode())
        del txs, job
        settled = []
        for row in result["rows"]:
            for _ in range(30):
                receipts = [
                    rpc.call(i, "eth_getTransactionReceipt", [row["hash"]])
                    for i in range(len(sources))
                ]
                if all(receipts):
                    break
                time.sleep(1)
            keys = (
                "blockHash",
                "blockNumber",
                "transactionIndex",
                "status",
                "gasUsed",
                "effectiveGasPrice",
            )
            views = [{k: r[k] for k in keys} for r in receipts]  # type: ignore[index]
            if any(v != views[0] for v in views):
                raise RuntimeError("sources disagree on a receipt")
            block = rpc.call(0, "eth_getBlockByHash", [views[0]["blockHash"], True])
            fee = int(block.get("baseFeePerGas", "0x0"), 16)  # type: ignore[union-attr]
            ours = int(views[0]["transactionIndex"], 16)
            tips = [
                tip(t, fee)
                for t in block["transactions"]  # type: ignore[index]
                if t["type"] != "0x7e" and int(t.get("gasPrice", "0x1"), 16) > 0
            ]
            settled.append(
                {
                    "receipt": views[0],
                    "block_transactions": len(block["transactions"]),  # type: ignore[index]
                    "higher_tip_before": sum(1 for t in tips[:ours] if t > priority),
                    "block_priority_per_gas": tips,
                }
            )
        end_nonce = int(str(rpc.agreed("eth_getTransactionCount", [ACCOUNT, "latest"])), 16)
        end_balance = int(str(rpc.agreed("eth_getBalance", [ACCOUNT, "latest"])), 16)
    out = {
        "schema": "oasis.remote-inclusion-latency.v1",
        "chain": args.chain,
        "host": args.host,
        "account": ACCOUNT,
        "start": {"nonce": nonce, "balance_wei": balance},
        "end": {"nonce": end_nonce, "balance_wei": end_balance},
        "spent_wei": balance - end_balance,
        "signed": public,
        "remote": result,
        "settled": settled,
        "local_requests": rpc.count,
        "source_sha256": sha256_hex(Path(__file__).read_bytes()),
        "probe_sha256": sha256_hex(PROBE.read_bytes()),
    }
    (root / "summary.json").write_bytes(canonical_json(out))
    print(
        json.dumps(
            {"fault": result["fault"], "rows": result["rows"], "spent_wei": out["spent_wei"]}
        )
    )


if __name__ == "__main__":
    main()
