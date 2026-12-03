"""Check whether the long-tail probe's top cycles really trade, by eth_call simulation. Read-only.

The cycle scanner trusts each pool's reported reserves or liquidity and assumes a plain swap. A
fee-on-transfer token, a sell-blocking token or a nonstandard pool breaks that model while the
scanner still reports a positive net. This executes the literal hop sequence against the real pool
contracts inside one eth_call and reads the balance actually received after every hop.

Two eth_call state overrides make this possible without signing or sending anything:
  1. CycleSim.sol, compiled ahead of time to CycleSim.runtime.hex and never deployed, is placed as
     code at a scratch address.
  2. The scratch address gets the cycle's input amount by overriding the input token's balance
     storage. The slot is found per token by writing a sentinel to keccak(holder ++ slot) for slots
     0..11 and keeping the one where balanceOf reads the sentinel back.

Use --at-seen-block to compare with the scanner at the same block hash. The default probes current
state for persistence. Every request is reserved before I/O; transport faults stop the run. Nothing
is signed or sent. Free public endpoints, USD 0.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import httpx
from eth_abi.abi import decode, encode
from eth_utils.crypto import keccak
from recheck_l2_cycle_quotes import DRPC, pin_candidates
from run_multichain_block_shadow import CHAINS, Lane

from oasis_agent.models.common import canonical_json
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget

RUNTIME_HEX = (Path(__file__).parent / "CycleSim.runtime.hex").read_text().strip()
SCRATCH = "0x00000000000000000000000000000000000c0ffe"
RUN_SELECTOR = "0x" + keccak(text="run(uint256,address[],uint8[],uint256[],address[])")[:4].hex()
# Pancake V2 charges 25 bps, Uniswap V2 and SushiSwap V2 30 bps, Aerodrome V2 (Velodrome fork)
# 30 bps volatile (legacy summary only). V3 hops ignore this field.
V2_FEE_BPS = {
    "pancake_v2": 25,
    "uniswap_v2": 30,
    "sushiswap_v2": 30,
    "baseswap_v2": 30,
    "aerodrome_v2": 30,
    "camelot_v2": 30,
}
MAX_BALANCE_SLOT = 12
SENTINEL = int("5a" * 32, 16)


def balance_key(slot: int) -> str:
    return "0x" + keccak(bytes.fromhex(SCRATCH[2:].rjust(64, "0")) + slot.to_bytes(32, "big")).hex()


def word(value: int) -> str:
    return "0x" + value.to_bytes(32, "big").hex()


def find_balance_slot(lane: Lane, token: str, pin: dict) -> int | None:
    data = "0x70a08231" + SCRATCH[2:].rjust(64, "0")
    for slot in range(MAX_BALANCE_SLOT):
        override = {token: {"stateDiff": {balance_key(slot): word(SENTINEL)}}}
        raw = lane.call("eth_call", [{"to": token, "data": data}, pin, override])
        if isinstance(raw, str) and len(raw) == 66 and int(raw, 16) == SENTINEL:
            return slot
    return None


HOP_FAILED = "0x" + keccak(text="HopFailed(uint256,bytes)")[:4].hex()


def revert_reason(text: str) -> dict:
    """Which hop failed and the pool or token's own revert string, from CycleSim's HopFailed."""
    data = text.split("'data': '")[1].split("'", maxsplit=1)[0] if "'data': '" in text else ""
    if not data.startswith(HOP_FAILED):
        return {"revert_data": data or text}
    hop, inner = decode(["uint256", "bytes"], bytes.fromhex(data[10:]))
    reason = inner.hex()
    if inner[:4] == bytes.fromhex("08c379a0"):  # Error(string)
        reason = decode(["string"], inner[4:])[0]
    elif inner and all(32 <= b < 127 for b in inner):
        reason = inner.decode()
    return {"failed_hop": hop, "reason": reason}


def simulation_bps(row: dict, *, at_seen_block: bool) -> list[int]:
    snapshot_fees = row.get("best_hop_fee_pips")
    fee_bps = []
    for i, (kind, venue) in enumerate(zip(row["kinds"], row["venues"], strict=True)):
        if kind != "V2":
            fee_bps.append(0)
        elif snapshot_fees is not None and at_seen_block:
            fee, residual = divmod(snapshot_fees[i], 100)
            if residual or not 0 <= fee < 10_000:
                raise ValueError(f"{venue} fee is outside the simulator's bps domain")
            fee_bps.append(fee)
        elif snapshot_fees is not None and venue == "aerodrome_v2":
            raise ValueError("a dynamic V2 fee requires a simulation at the seen block")
        else:
            fee_bps.append(V2_FEE_BPS[venue])
    return fee_bps


def simulate(lane: Lane, row: dict, slot: int, pin: dict, *, at_seen_block: bool = False) -> dict:
    amount_in = int(row["best_amount_in"])
    args = encode(
        ["uint256", "address[]", "uint8[]", "uint256[]", "address[]"],
        [
            amount_in,
            row["pools"],
            [0 if k == "V2" else 1 for k in row["kinds"]],
            simulation_bps(row, at_seen_block=at_seen_block),
            row["token_in"],
        ],
    )
    token = row["token_in"][0]
    override = {
        SCRATCH: {"code": RUNTIME_HEX},
        token: {"stateDiff": {balance_key(slot): word(amount_in)}},
    }
    call = {"to": SCRATCH, "data": RUN_SELECTOR + args.hex(), "gas": hex(3_000_000)}
    body = {"jsonrpc": "2.0", "id": 0, "method": "eth_call", "params": [call, pin, override]}
    # A revert is an answer here, not a transport fault, so read the envelope directly instead of
    # letting Lane.call raise on it. The request is still reserved and logged through Lane.
    try:
        raw = lane.call("eth_call", [call, pin, override])
    except RuntimeError as exc:
        text = str(exc)
        if "execution reverted" not in text:
            raise
        return {"outcome": "reverted", "amount_in": str(amount_in), **revert_reason(text)}
    assert isinstance(raw, str)
    outs = list(decode(["uint256[]"], bytes.fromhex(raw[2:]))[0])
    received, gas_used = outs[:-1], outs[-1]
    if len(received) != len(row["pools"]):
        raise ValueError("CycleSim hop count disagrees with the pinned route")
    final = received[-1]
    return {
        "outcome": "profit" if final > amount_in else "loss",
        "amount_in": str(amount_in),
        "received_per_hop": [str(v) for v in received],
        "final_out": str(final),
        "gross": str(final - amount_in),
        "hop_gas_used": gas_used,
        "request_sha256": hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest(),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("summary", type=Path, help="summary.json from probe_bsc_backrun_longtail")
    parser.add_argument("root", type=Path, help="new output directory")
    parser.add_argument("--top", type=int, default=15)
    parser.add_argument("--source", choices=("publicnode", "drpc"), default="publicnode")
    parser.add_argument(
        "--at-seen-block",
        action="store_true",
        help="pin each cycle to the block where it was best (hash from the probe's heads.jsonl.gz)",
    )
    args = parser.parse_args()
    summary = json.loads(args.summary.read_bytes())
    chain = CHAINS[summary["chain"]]
    if args.source == "drpc" and summary["chain"] not in DRPC:
        parser.error("the dRPC source is only configured for Base and Arbitrum")
    source_url = DRPC[summary["chain"]] if args.source == "drpc" else chain.http
    rows = [r for r in summary["cycle_table"] if r.get("token_in")][: args.top]
    anchors = {r["token_in"][0] for r in rows}
    hashes = (
        pin_candidates(rows, args.summary.with_name("heads.jsonl.gz")) if args.at_seen_block else {}
    )
    args.root.mkdir(parents=True, exist_ok=False)
    # Slots are checked in the same state as the route. Reuse only across identical pins and tokens.
    max_pins = (
        len({(r["best_height"], r["token_in"][0]) for r in rows})
        if args.at_seen_block
        else len(anchors)
    )
    policies = (BudgetPolicy("main", 2 + max_pins * MAX_BALANCE_SLOT + len(rows), 125),)
    with RpcBudget(args.root / "original.sqlite3", policies):
        pass
    results = []
    fault = None
    head = None
    slots: dict[str, dict[str, int | None]] = {}
    with httpx.Client(timeout=20, trust_env=False, follow_redirects=False, http2=False) as client:
        lane = Lane(args.root, "main", source_url, policies, client)
        try:
            if lane.call("eth_chainId", []) != hex(chain.chain_id):
                raise RuntimeError("cycle simulation RPC chain ID differs")
            head = lane.call("eth_getBlockByNumber", ["latest", False])
            if not isinstance(head, dict):
                raise ValueError("latest header unavailable")
            pin = {"blockHash": head["hash"], "requireCanonical": True}
            for row in rows:
                at = pin
                if args.at_seen_block:
                    retained = hashes[row["best_height"]]
                    if recorded_hash := row.get("best_block_hash"):
                        retained = retained & {recorded_hash}
                    if len(retained) != 1:
                        raise ValueError(f"missing or ambiguous cycle pin at {row['best_height']}")
                    at = {"blockHash": next(iter(retained)), "requireCanonical": True}
                anchor = row["token_in"][0]
                block_slots = slots.setdefault(at["blockHash"], {})
                if anchor not in block_slots:
                    block_slots[anchor] = find_balance_slot(lane, anchor, at)
                slot = block_slots[anchor]
                res = (
                    {"outcome": "no_balance_slot"}
                    if slot is None
                    else simulate(lane, row, slot, at, at_seen_block=args.at_seen_block)
                )
                res["pinned_block_hash"] = at["blockHash"]
                if args.at_seen_block:
                    res["pinned_block_number"] = row["best_height"]
                    local = row.get("best_hop_outputs")
                    simulated = res.get("received_per_hop")
                    if local is not None and simulated is not None:
                        res["local_hop_outputs"] = local
                        res["hop_deltas_from_local"] = [
                            str(int(sim) - int(model))
                            for sim, model in zip(simulated, local, strict=True)
                        ]
                res.update(
                    pools=row["pools"],
                    kinds=row["kinds"],
                    scope=row["scope"],
                    model_net_usd=row["best_net_usd"],
                    model_blocks_positive=row["blocks_positive"],
                )
                results.append(res)
                print(json.dumps({k: res.get(k) for k in ("outcome", "gross", "model_net_usd")}))
        except (RuntimeError, ValueError, KeyError, TypeError, OSError, httpx.HTTPError) as exc:
            fault = f"{type(exc).__name__}: {exc}"
        finally:
            lane.wire.close()
    with RpcBudget(args.root / "original.sqlite3", policies, read_only=True) as b:
        counts = b.counts()
    out = {
        "schema": "oasis.cycle-tradability.v1",
        "note": "eth_call with state overrides; nothing signed or sent; USD 0",
        "pinned_at": "seen_block" if args.at_seen_block else "latest",
        "chain": summary["chain"],
        "chain_id": chain.chain_id,
        "source": source_url,
        "block": {"number": int(head["number"], 16), "hash": head["hash"]}
        if isinstance(head, dict)
        else None,
        "fault": fault,
        "source_summary_sha256": hashlib.sha256(args.summary.read_bytes()).hexdigest(),
        "simulator_runtime_sha256": hashlib.sha256(bytes.fromhex(RUNTIME_HEX[2:])).hexdigest(),
        "balance_slots": slots,
        "results": results,
        "ledger": counts,
    }
    (args.root / "verify.json").write_bytes(canonical_json(out))
    if fault:
        raise SystemExit(fault)


if __name__ == "__main__":
    main()
