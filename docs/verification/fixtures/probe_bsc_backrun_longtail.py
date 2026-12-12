"""Long-tail and zero-gas follow-ups to the BSC backrun economics probe, read-only, USD 0.

Two questions the first probe left open (see BSC_BACKRUN_ECONOMICS_20261130.md):

1. Long tail. Only 19 of 404 router swaps touched the 79 anchor-token pools. For every router swap
   the pools that emitted a Swap event are resolved on chain (the pool's factory, tokens and fee,
   then confirmed by the factory's own pair lookup). Pools on the supported factories (Pancake V2
   and V3, Uniswap V3) join the cycle graph together with every pool pairing the tail token with an
   anchor token, so a cycle can close through them.
2. Zero gas. Each block is scanned twice on the same post-inclusion state: once at the block's gas
   price (0.05 gwei, the free-tier floor) and once with gas at zero. That gives the gross ceiling
   and the highest gas price at which each cycle would still break even.

State is the real post-inclusion state read at the block hash. Nothing is signed, broadcast or
submitted as a bundle; no auth header, wallet or token. All endpoints are free public ones and
every read is reserved on the ledger first. Tail-token transfer taxes and honeypots are NOT
modelled, so any tail positive is a model-only upper bound.
"""

from __future__ import annotations

import argparse
import gzip
import threading
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from queue import Empty, Queue

import httpx
from eth_utils.crypto import keccak
from probe_bsc_backrun_economics import (
    MAX_TRACKED,
    ROUTERS,
    _guard,
    stream,
)
from run_multichain_block_shadow import (
    BASE_GAS,
    CHAINS,
    CL_HOP_GAS,
    SETTLE_MS,
    V2_HOP_GAS,
    Chain,
    Lane,
    NonCanonicalError,
    Spec,
    discover,
    head_ts_ms,
    native_price_in_stable,
    read_state,
    scan,
    sel,
    word_int,
)

from oasis_agent.fastpath.multicall_universe import (
    MULTICALL3,
    _decode_aggregate3_results,
    _encode_aggregate3_calldata,
)
from oasis_agent.fastpath.pool_graph import PoolKind
from oasis_agent.fastpath.venue_fees import VenueFeeSpec
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget

SWAP_TOPICS = {
    "0x" + keccak(text=sig).hex()
    for sig in (
        "Swap(address,uint256,uint256,uint256,uint256,address)",  # Uni V2 / PancakeSwap V2
        "Swap(address,address,int256,int256,uint160,uint128,int24)",  # Uni V3
        "Swap(address,address,int256,int256,uint160,uint128,int24,uint128,uint128)",  # Pancake V3
        "Swap(address,address,uint256,uint256,uint256,uint256)",  # Aerodrome V2
    )
}


@dataclass
class Registry:
    """Tail pools and tokens learned from swap logs, with the reason each emitter was skipped."""

    tokens: dict[str, int]  # token -> decimals; starts as the anchors
    anchor_ids: set[str]
    specs: dict[str, Spec] = field(default_factory=dict)
    skipped: dict[str, str] = field(default_factory=dict)
    bad_tokens: set[str] = field(default_factory=set)
    expanded: set[str] = field(default_factory=set)
    pairs_done: set[tuple[str, str]] = field(default_factory=set)
    cap_hits: int = 0


def safe_addr(raw: bytes) -> str | None:
    """An address word, or None when the bytes are not one (hostile contracts return junk)."""
    return "0x" + raw[12:].hex() if len(raw) == 32 and not any(raw[:12]) else None


def swap_emitters(receipts: list, swap_hashes: set[str]) -> dict[str, set[str]]:
    """Addresses that emitted a Swap event inside each router transaction."""
    out: dict[str, set[str]] = {}
    for r in receipts:
        if r["transactionHash"] in swap_hashes:
            out[r["transactionHash"]] = {
                log["address"].lower()
                for log in r["logs"]
                if log["topics"] and log["topics"][0] in SWAP_TOPICS
            }
    return out


def discover_for_pairs(lane: Lane, chain: Chain, pairs: set[tuple[str, str]], block_hash: str):
    """Mirror of the shadow framework's discover() for arbitrary token pairs.

    Differences: subcalls may fail (tail contracts are hostile) and a failing or mismatching pool
    is skipped instead of stopping the run. A pool is kept only when the factory's own lookup
    returns it and the pool's factory(), token0() and token1() agree. Supports v2, v3, and
    velo_v2 (Velodrome/Aerodrome volatile-only) factory kinds.
    """
    queries: list[tuple[str, int, str, str, str, bool, str]] = []
    calls: list[tuple[str, bool, bytes]] = []
    for t0, t1 in sorted(pairs):
        for factory, fee, venue in chain.v2:
            calls.append(
                (factory, True, sel("getPair(address,address)", ["address", "address"], (t0, t1)))
            )
            queries.append((factory, fee, venue, t0, t1, False, "v2"))
        for factory, tiers, venue in chain.v3:
            for tier in tiers:
                args = (t0, t1, tier)
                sig = "getPool(address,address,uint24)"
                calls.append((factory, True, sel(sig, ["address", "address", "uint24"], args)))
                queries.append((factory, tier, venue, t0, t1, True, "v3"))
        for factory, fee, venue in chain.velo_v2:
            calls.append(
                (
                    factory,
                    True,
                    sel(
                        "getPool(address,address,bool)",
                        ["address", "address", "bool"],
                        (t0, t1, False),
                    ),
                )
            )
            queries.append((factory, fee, venue, t0, t1, False, "velo"))
        for factory, ts_fees, venue in chain.aero_cl:
            # Aerodrome CL (SlipStream): getPool(tokenA,tokenB,int24 tickSpacing)
            for spacing, fee in ts_fees:
                calls.append(
                    (
                        factory,
                        True,
                        sel(
                            "getPool(address,address,int24)",
                            ["address", "address", "int24"],
                            (t0, t1, spacing),
                        ),
                    )
                )
                queries.append((factory, fee, venue, t0, t1, True, "aero_cl"))
    if not calls:
        return []
    results, _ = lane.multicall(calls, block_hash)
    found = []
    for q, (ok, raw) in zip(queries, results, strict=True):
        pool = safe_addr(raw) if ok else None
        if pool and any(raw):
            found.append([q, pool])
    if not found:
        return []
    checks: list[tuple[str, bool, bytes]] = []
    for (_, _fee, _v, _t0, _t1, cl, _kind), pool in found:
        checks += [(pool, True, sel(name)) for name in ("factory()", "token0()", "token1()")]
        checks.append((pool, True, sel("tickSpacing()") if cl else sel("getReserves()")))
        checks.append((pool, True, sel("liquidity()") if cl else sel("getReserves()")))
    results, _ = lane.multicall(checks, block_hash)
    specs = []
    for i, ((factory, fee, venue, t0, t1, cl, kind), pool) in enumerate(found):
        rows = results[5 * i : 5 * i + 5]
        if not all(ok for ok, _ in rows):
            continue
        f, a, b, s, depth = (raw for _, raw in rows)
        if kind == "velo":
            if (safe_addr(a), safe_addr(b)) != (t0, t1):
                continue
        elif (safe_addr(f), safe_addr(a), safe_addr(b)) != (factory, t0, t1):
            continue
        if cl and len(s) == 32 and len(depth) == 32 and word_int(depth, 0):
            fee_spec = VenueFeeSpec(
                chain_id=chain.chain_id,
                venue=venue,
                pool_kind=PoolKind.V3,
                fee_source="pool_fee_uint24" if kind == "aero_cl" else "v3_static_tier",
                unit="pips",
            )
            specs.append(
                Spec(
                    pool,
                    PoolKind.V3,
                    venue,
                    t0,
                    t1,
                    fee,
                    word_int(s, 0, signed=True),
                    fee_spec=fee_spec,
                )
            )
        elif not cl and len(depth) >= 64 and word_int(depth, 0) and word_int(depth, 1):
            v2_fee_spec = (
                VenueFeeSpec(
                    chain_id=chain.chain_id,
                    venue=venue,
                    pool_kind=PoolKind.V2,
                    fee_source="factory_get_fee_bps",
                    unit="bps",
                )
                if kind == "velo"
                else None
            )
            specs.append(
                Spec(
                    pool,
                    PoolKind.V2,
                    venue,
                    t0,
                    t1,
                    fee,
                    None,
                    volatile_fee_factory=factory if kind == "velo" else None,
                    fee_spec=v2_fee_spec,
                )
            )
    return specs


# PublicNode answers HTTP 503 "Request body size limit reached" to a ~1 MB eth_call (first full
# run, 2026-12-01); 770 KB still passed. Calls are split below this many hex characters.
MAX_CALLDATA_CHARS = 400_000


class ChunkedLane(Lane):
    """Lane whose Multicall splits into several pinned eth_calls when the body would be too big.

    Every chunk goes through Lane.call, so each one is reserved on the ledger before I/O and kept in
    the wire log. Results are concatenated in call order; the second return value joins the raw
    replies so callers that compare it byte for byte still see every chunk.
    """

    def multicall(self, calls: list[tuple[str, bool, bytes]], block_hash: str):
        chunks: list[list[tuple[str, bool, bytes]]] = []
        current: list[tuple[str, bool, bytes]] = []
        size = 0
        for call in calls:
            weight = 2 * len(call[2]) + 200
            if current and size + weight > MAX_CALLDATA_CHARS:
                chunks.append(current)
                current, size = [], 0
            current.append(call)
            size += weight
        if current or not chunks:
            chunks.append(current)
        pin = {"blockHash": block_hash, "requireCanonical": True}
        results: list[tuple[bool, bytes]] = []
        raws: list[str] = []
        for part in chunks:
            raw = self.call(
                "eth_call",
                [{"to": MULTICALL3, "data": _encode_aggregate3_calldata(part)}, pin],
            )
            if not isinstance(raw, str):
                raise RuntimeError("multicall chunk returned no data")
            results.extend(_decode_aggregate3_results(bytes.fromhex(raw[2:]), len(part)))
            raws.append(raw)
        return tuple(results), "|".join(raws)


# Router contracts whose transactions are backrun targets, per chain. Lowercased. Ethereum entries:
# the V2 router and both V3 routers answered factory()/WETH on 2026-12-02 (Uniswap V2 factory
# 0x5c69..., V3 factory 0x1f98...); the Universal Router entries only have deployed code checked,
# so a wrong label there changes sampling only. Pool trust never depends on the router: every pool
# still has to pass the factory lookup and identity checks in discover_for_pairs().
ROUTERS_BY_CHAIN: dict[str, dict[str, str]] = {
    "bsc": ROUTERS,
    "ethereum": {
        "0x7a250d5630b4cf539739df2c5dacb4c659f2488d": "uniswap_v2_router02",
        "0xe592427a0aece92de3edee1f18e0157c05861564": "uniswap_v3_swap_router",
        "0x68b3465833fb72a70ecdf485e0e4c7bd8665fc45": "uniswap_v3_swap_router02",
        "0x3fc91a3afd70395cd496c647d5a6cc9d4b2b7fad": "uniswap_universal_router_code_only",
        "0x66a9893cc07d91d95644aedd05d03f95e1dba8af": "uniswap_universal_router_v2_code_only",
    },
    # Base and Arbitrum router addresses confirmed to have deployed code on 2026-12-02. Pool
    # trust never depends on the router: every pool still passes the factory lookup and identity
    # checks in discover_for_pairs().
    "base": {
        "0x2626664c2603336e57b271c5c0b26f421741e481": "uniswap_v3_swap_router02",
        "0x3fc91a3afd70395cd496c647d5a6cc9d4b2b7fad": "uniswap_universal_router_code_only",
        "0xcf77a3ba9a5ca399b7c97c74d54e5b1beb874e43": "aerodrome_router",
        "0x827922686190790b37229fd06084350e74485b72": "aerodrome_slipstream_router",
        "0x327df1e6de05895d2ab08513aadd9313fe505d86": "baseswap_router",
        "0x6bbed42c6da8fbf0d2ba55b2fa120c5e0c8d7891": "sushiswap_router",
    },
    "arbitrum": {
        "0x68b3465833fb72a70ecdf485e0e4c7bd8665fc45": "uniswap_v3_swap_router02",
        "0x5e325eda8064b456f4781070c0738d849c824258": "uniswap_universal_router_code_only",
        "0x1b02da8cb0d097eb8d57a175b88c7d8b47997506": "sushiswap_router",
        "0xc873fecbd354f5a56e00e710b90ef4201db2448d": "camelot_router",
    },
}


def router_swaps(block: dict, routers: dict[str, str], first_seen: dict[str, int]) -> list[dict]:
    """Transactions sent to a known router, flagged with whether they were seen pending first."""
    out = []
    for tx in block.get("transactions", []):
        if not isinstance(tx, dict):
            continue
        to = (tx.get("to") or "").lower()
        if to in routers:
            h = tx["hash"]
            out.append(
                {
                    "hash": h,
                    "router": routers[to],
                    "seen_pending": h in first_seen,
                    "first_seen": first_seen.get(h),
                }
            )
    return out


def pct4(xs: list[float], p: float) -> float | None:
    """Percentile kept to 4 decimals; break-even prices sit well below 0.1 gwei."""
    if not xs:
        return None
    s = sorted(xs)
    return round(s[max(0, min(len(s) - 1, round((len(s) - 1) * p)))], 4)


def hop_path(c: dict, spec_by_id: dict[str, Spec]) -> tuple[list[str], list[str]] | None:
    """Token spent by each hop and each hop's venue, walking the cycle from its anchor."""
    token, spent, venues = c["anchor"], [], []
    for pid in c["pools"]:
        spec = spec_by_id.get(pid)
        if spec is None or token not in (spec.token0, spec.token1):
            return None
        spent.append(token)
        venues.append(spec.venue)
        token = spec.token1 if token == spec.token0 else spec.token0
    return (spent, venues) if token == c["anchor"] else None


MAX_TAIL_TOKENS = 150  # each tail token adds up to 5 anchor pairings, bounding the graph and RPC


def learn_emitters(
    lane: Lane, chain: Chain, reg: Registry, emitters: set[str], block_hash: str
) -> list[Spec]:
    """Resolve unknown Swap emitters to pools, then pair each new tail token with the anchors.

    Returns the specs added in this call. The emitter's own factory/token0/token1 answers are
    only trusted after the factory's pair lookup returns the same pool.
    """
    fresh = sorted(e for e in emitters if e not in reg.specs and e not in reg.skipped)
    if not fresh:
        return []
    ident = []
    for pool in fresh:
        ident += [(pool, True, sel(name)) for name in ("token0()", "token1()")]
    results, _ = lane.multicall(ident, block_hash)
    pairs: set[tuple[str, str]] = set()
    new_tokens: dict[str, str] = {}
    for i, pool in enumerate(fresh):
        rows = results[2 * i : 2 * i + 2]
        t0 = safe_addr(rows[0][1]) if rows[0][0] else None
        t1 = safe_addr(rows[1][1]) if rows[1][0] else None
        if not t0 or not t1:
            reg.skipped[pool] = "no token0/token1"
            continue
        pairs.add(tuple(sorted((t0, t1))))
        for t in (t0, t1):
            if t not in reg.tokens:
                new_tokens[t] = pool
    if new_tokens:
        order = sorted(new_tokens)
        dec, _ = lane.multicall([(t, True, sel("decimals()")) for t in order], block_hash)
        for t, (ok, raw) in zip(order, dec, strict=True):
            value = word_int(raw, 0) if ok and len(raw) == 32 else None
            if value is None or not 0 < value <= 36:
                reg.bad_tokens.add(t)
            elif len([k for k in reg.tokens if k not in chain.tokens]) >= MAX_TAIL_TOKENS:
                reg.cap_hits += 1
                reg.bad_tokens.add(t)
            else:
                reg.tokens[t] = value
    # The emitted pools themselves, plus each new tail token against every anchor.
    for t in new_tokens:
        if t in reg.tokens and t not in chain.tokens:
            pairs |= {tuple(sorted((t, a))) for a in chain.tokens}
    pairs = {p for p in pairs if p[0] in reg.tokens and p[1] in reg.tokens}
    pairs -= reg.pairs_done
    reg.pairs_done |= pairs
    added: list[Spec] = []
    for spec in discover_for_pairs(lane, chain, pairs, block_hash):
        if spec.pool_id not in reg.specs and spec.pool_id not in reg.anchor_ids:
            reg.specs[spec.pool_id] = spec
            added.append(spec)
    for pool in fresh:
        if pool not in reg.specs and pool not in reg.skipped and pool not in reg.anchor_ids:
            reg.skipped[pool] = "no factory-confirmed pool or empty"
    return added


def tail_chain(chain: Chain, reg: Registry) -> Chain:
    """Chain view whose decimals table includes the tail tokens (read_state looks them up)."""
    return replace(chain, tokens=dict(reg.tokens))


def cycle_units(kinds: list[str]) -> int:
    """Gas units the scan charges a cycle: base plus per-hop V2 or concentrated-liquidity cost."""
    return BASE_GAS + sum(V2_HOP_GAS if k == "V2" else CL_HOP_GAS for k in kinds)


def breakeven_gwei(c: dict) -> float:
    """Highest gas price (gwei) at which a zero-gas cycle still nets >= 0, in native units."""
    return int(c["net_native_wei"]) / cycle_units(c["kinds"]) / 1e9


def classify(c: dict, anchor_ids: set[str]) -> str:
    return "anchor_only" if all(p in anchor_ids for p in c["pools"]) else "touches_tail"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--chain", choices=sorted(ROUTERS_BY_CHAIN), default="bsc")
    parser.add_argument("--blocks", type=int, default=300)
    parser.add_argument("--max-swaps", type=int, default=400)
    parser.add_argument("--max-requests", type=int)
    parser.add_argument("--min-interval-ms", type=int, default=0)
    parser.add_argument(
        "--max-seconds",
        type=int,
        default=1200,
        help="wall-clock stop so the summary is always written; an outer kill loses it",
    )
    args = parser.parse_args()
    chain = CHAINS[args.chain]
    routers = ROUTERS_BY_CHAIN[args.chain]
    tag = args.chain
    root: Path = args.root
    root.mkdir(parents=True, exist_ok=False)
    # Per router block: 1 block + 1 receipts + discovery and 3 state multicalls, each split into
    # several eth_calls once the graph grows.
    max_requests = args.max_requests if args.max_requests is not None else args.blocks * 24 + 40
    policies = (BudgetPolicy("main", max_requests, args.min_interval_ms),)
    with RpcBudget(root / "original.sqlite3", policies):
        pass

    first_seen: dict[str, int] = {}
    swaps: list[dict] = []
    blocks: list[dict] = []
    positives: list[dict] = []
    noncanonical: list[dict] = []
    receipts_missing: list[int] = []
    pending_seen = 0
    sampled_heads = []
    fault = None
    reg = Registry(dict(chain.tokens), set())
    q: Queue = Queue()
    stop = threading.Event()
    with (
        httpx.Client(timeout=20, trust_env=False, follow_redirects=False, http2=False) as client,
        gzip.open(root / "heads.jsonl.gz", "xt") as frames,
    ):
        lane = ChunkedLane(root, "main", chain.http, policies, client)
        try:
            latest = lane.call("eth_getBlockByNumber", ["latest", False])
            if not isinstance(latest, dict):
                raise RuntimeError("latest block missing")
            anchor_specs = discover(lane, chain, latest["hash"])
            reg = Registry(dict(chain.tokens), {s.pool_id for s in anchor_specs})
            print(f"{tag}: {len(anchor_specs)} anchor pools", flush=True)
            threading.Thread(
                target=lambda: _guard(stream, q, stop, chain.ws, q, stop, frames), daemon=True
            ).start()
            done = 0
            deadline = time.monotonic() + args.max_seconds
            while done < args.blocks and len(swaps) < args.max_swaps:
                if time.monotonic() > deadline:
                    print("deadline reached", flush=True)
                    break
                try:
                    kind, item = q.get(timeout=90)
                except Empty as exc:
                    raise RuntimeError("no stream event for 90 s") from exc
                if kind == "error":
                    raise RuntimeError(item)
                if kind == "pending":
                    h, now = item
                    pending_seen += 1
                    if len(first_seen) < MAX_TRACKED and h not in first_seen:
                        first_seen[h] = now
                    continue
                head, received = item
                done += 1
                height = int(head["number"], 16)
                sampled_heads.append(
                    {
                        "height": height,
                        "hash": head["hash"],
                        "time_ms": head_ts_ms(head),
                    }
                )
                # Ethereum PublicNode announces some heads before they are readable by hash.
                if settle := SETTLE_MS.get(args.chain, 0):
                    time.sleep(max(0, received + settle * 1_000_000 - time.monotonic_ns()) / 1e9)
                block = lane.call("eth_getBlockByHash", [head["hash"], True])
                matches = (
                    router_swaps(block, routers, first_seen) if isinstance(block, dict) else []
                )
                if not matches:
                    continue
                receipts = lane.call("eth_getBlockReceipts", [head["hash"]])
                if receipts is None:
                    # Ethereum PublicNode can serve the block before its receipts (2026-12-02).
                    # Skip and count it; no retry, so the ledger stays one request per read.
                    receipts_missing.append(height)
                    if len(receipts_missing) > max(5, done // 5):
                        raise RuntimeError("receipts unavailable for too many heads")
                    continue
                if not isinstance(receipts, list):
                    raise RuntimeError(f"receipts at {height} are not a list")
                emitted = swap_emitters(receipts, {m["hash"] for m in matches})
                try:
                    added = learn_emitters(
                        lane, chain, reg, set().union(*emitted.values()), head["hash"]
                    )
                    specs = anchor_specs + list(reg.specs.values())
                    nodes, _, skipped = read_state(
                        lane, tail_chain(chain, reg), specs, head["hash"], height
                    )
                except NonCanonicalError as exc:
                    noncanonical.append({"height": height, "error": str(exc)})
                    if len(noncanonical) > max(5, done // 20):
                        raise RuntimeError("too many replaced heads") from exc
                    continue
                gas_wei = int(head.get("baseFeePerGas", "0x0"), 16) + chain.tip_wei
                at_gas, evaluated, _ = scan(tail_chain(chain, reg), nodes, gas_wei)
                gross, _, _ = scan(tail_chain(chain, reg), nodes, 0)
                at_gas_routes = {(c["anchor"], tuple(c["pools"])) for c in at_gas}
                price = native_price_in_stable(tail_chain(chain, reg), nodes)
                spec_by_id = {s.pool_id: s for s in specs}
                # price is stable base units per 1e18 native; USDC is 6 decimals on Ethereum.
                usd_dec = chain.tokens[chain.stable]
                for c in gross:
                    path = hop_path(c, spec_by_id)
                    c["token_in"], c["venues"] = path or (None, None)
                    c["net_usd"] = (
                        round(int(c["net_native_wei"]) * price / 10 ** (18 + usd_dec), 4)
                        if price
                        else None
                    )
                    c["breakeven_gwei"] = round(breakeven_gwei(c), 4)
                    c["scope"] = classify(c, reg.anchor_ids)
                    c["height"] = height
                    c["block_hash"] = head["hash"]
                    c["hop_fee_pips"] = [nodes[p].fee_pips for p in c["pools"]]
                    c["positive_at_gas"] = (c["anchor"], tuple(c["pools"])) in at_gas_routes
                    positives.append(c)
                for m in matches:
                    pools = emitted.get(m["hash"], set())
                    tail = sorted(pools - reg.anchor_ids)
                    swaps.append(
                        {
                            "height": height,
                            "hash": m["hash"],
                            "router": m["router"],
                            "seen_pending": m["seen_pending"],
                            "lead_ms": (
                                round((received - m["first_seen"]) / 1e6, 1)
                                if m["seen_pending"]
                                else None
                            ),
                            "emitters": len(pools),
                            "anchor_pools": len(pools & reg.anchor_ids),
                            "tail_pools_in_graph": sum(p in reg.specs for p in tail),
                            "tail_pools_skipped": sum(p in reg.skipped for p in tail),
                        }
                    )
                blocks.append(
                    {
                        "height": height,
                        "router_swaps": len(matches),
                        "graph_pools": len(nodes),
                        "tail_pools_added": len(added),
                        "state_skipped": len(skipped),
                        "cycles_evaluated": evaluated,
                        "positive_at_gas": len(at_gas),
                        "positive_at_zero_gas": len(gross),
                    }
                )
                print(
                    f"{tag}: {height} swaps={len(matches)} graph={len(nodes)} "
                    f"+{len(added)} tail pos@gas={len(at_gas)} pos@0={len(gross)} "
                    f"total={len(swaps)}",
                    flush=True,
                )
        except (RuntimeError, ValueError, KeyError, TypeError, OSError, httpx.HTTPError) as exc:
            fault = f"{type(exc).__name__}: {exc}"
            print("STOP", fault, flush=True)
        finally:
            stop.set()
            lane.wire.close()
    write_summary(
        root,
        policies,
        args,
        reg,
        swaps,
        blocks,
        positives,
        noncanonical,
        pending_seen,
        fault,
        routers,
        receipts_missing,
        sampled_heads,
    )
    if fault:
        raise SystemExit(1)


def longest_run(heights: list[int], all_heights: list[int]) -> int:
    """Longest streak of consecutive observed router blocks in which the cycle was positive."""
    seen = set(heights)
    best = run = 0
    for h in all_heights:
        run = run + 1 if h in seen else 0
        best = max(best, run)
    return best


def cycle_table(positives: list[dict], blocks: list[dict]) -> list[dict]:
    """One row per distinct pool set: scope, size, persistence and how often the state moved."""
    all_heights = [b["height"] for b in blocks]
    groups: dict[tuple[str, ...], list[dict]] = {}
    for c in positives:
        groups.setdefault(tuple(sorted(c["pools"])), []).append(c)
    rows = []
    for cs in groups.values():
        best = max(cs, key=lambda c: int(c["net_native_wei"]))
        heights = sorted({c["height"] for c in cs})
        rows.append(
            {
                # Hop order, so each kind lines up with its pool. The grouping key is sorted.
                "pools": list(best["pools"]),
                "kinds": best["kinds"],
                "venues": best.get("venues"),
                "token_in": best.get("token_in"),
                "anchor": best["anchor"],
                "best_height": best["height"],
                "best_block_hash": best.get("block_hash"),
                "scope": best["scope"],
                "blocks_positive": len(heights),
                "longest_run": longest_run(heights, all_heights),
                "distinct_states": len({(c["amount_in"], c["amount_out"]) for c in cs}),
                "best_net_usd": best["net_usd"],
                "best_amount_in": best["amount_in"],
                "best_amount_out": best["amount_out"],
                "best_hop_outputs": best["hop_outputs"],
                "best_hop_fee_pips": best["hop_fee_pips"],
                "best_breakeven_gwei": best["breakeven_gwei"],
                "positive_at_gas_in_blocks": sum(c["positive_at_gas"] for c in cs),
                "first_height": heights[0],
                "last_height": heights[-1],
            }
        )
    return sorted(rows, key=lambda r: -(r["best_net_usd"] or 0))


def write_summary(
    root,
    policies,
    args,
    reg,
    swaps,
    blocks,
    positives,
    noncanonical,
    pending_seen,
    fault,
    routers,
    receipts_missing,
    sampled_heads,
):
    chain = CHAINS[args.chain]
    with RpcBudget(root / "original.sqlite3", policies, read_only=True) as b:
        counts = b.counts()
    at_gas = [c for c in positives if c["positive_at_gas"]]
    table = cycle_table(positives, blocks)
    tail_pos = [c for c in positives if c["scope"] == "touches_tail"]
    anchor_pos = [c for c in positives if c["scope"] == "anchor_only"]
    breakevens = [c["breakeven_gwei"] for c in positives]
    swaps_with_tail = [s for s in swaps if s["tail_pools_in_graph"]]
    out = {
        "schema": "oasis.bsc-backrun-longtail.v1",
        "note": "read-only; post-inclusion state; tail-token tax and honeypot not modelled; USD 0",
        "chain": args.chain,
        "chain_id": chain.chain_id,
        "source": chain.http,
        "sampled_heads": sampled_heads,
        "blocks_with_router_swaps": len(blocks),
        "router_swaps": len(swaps),
        "swaps_with_pool_in_graph": sum(
            1 for s in swaps if s["anchor_pools"] or s["tail_pools_in_graph"]
        ),
        "swaps_with_tail_pool_in_graph": len(swaps_with_tail),
        "swaps_with_only_unsupported_pools": sum(
            1
            for s in swaps
            if s["emitters"] and not s["anchor_pools"] and not s["tail_pools_in_graph"]
        ),
        "swaps_without_swap_event": sum(1 for s in swaps if not s["emitters"]),
        "tail_pools_in_graph": len(reg.specs),
        "tail_pools_skipped": dict(Counter(reg.skipped.values())),
        "tail_tokens": len([t for t in reg.tokens if t not in chain.tokens]),
        "tail_token_cap_hits": reg.cap_hits,
        "bad_tail_tokens": len(reg.bad_tokens),
        "zero_gas_positive_cycles": len(positives),
        "zero_gas_positive_anchor_only": len(anchor_pos),
        "zero_gas_positive_touching_tail": len(tail_pos),
        "positive_at_free_floor_gas": len(at_gas),
        "breakeven_gwei_p50": pct4(breakevens, 0.5),
        "breakeven_gwei_p90": pct4(breakevens, 0.9),
        "breakeven_gwei_max": max(breakevens) if breakevens else None,
        "pending_seen": pending_seen,
        "distinct_cycles": len(table),
        "distinct_cycles_anchor_only": sum(r["scope"] == "anchor_only" for r in table),
        "distinct_cycles_touching_tail": sum(r["scope"] == "touches_tail" for r in table),
        "distinct_cycles_positive_at_gas": sum(r["positive_at_gas_in_blocks"] > 0 for r in table),
        "cycles_persisting_3plus_blocks": sum(r["longest_run"] >= 3 for r in table),
        "cycles_with_frozen_state": sum(
            r["distinct_states"] == 1 and r["blocks_positive"] > 1 for r in table
        ),
        "best_net_usd": max((r["best_net_usd"] or 0 for r in table), default=0),
        "cycle_table": table[:100],
        "swaps": swaps[:1000],
        "blocks": blocks,
        "noncanonical_heads": noncanonical,
        "receipts_unavailable_heights": receipts_missing,
        "fault": fault,
        "ledger": counts,
        "routers": routers,
        "gas_model": {
            "base": BASE_GAS,
            "cl_hop": CL_HOP_GAS,
            "v2_hop": V2_HOP_GAS,
            "tip_wei": chain.tip_wei,
            "calibrated": False,
        },
        "source_sha256": sha256_hex(Path(__file__).read_bytes()),
    }
    (root / "summary.json").write_bytes(canonical_json(out))
    keys = (
        "router_swaps",
        "swaps_with_pool_in_graph",
        "swaps_with_tail_pool_in_graph",
        "tail_pools_in_graph",
        "zero_gas_positive_cycles",
        "zero_gas_positive_touching_tail",
        "distinct_cycles",
        "distinct_cycles_positive_at_gas",
        "cycles_with_frozen_state",
        "best_net_usd",
        "breakeven_gwei_max",
        "fault",
        "ledger",
    )
    print({k: out[k] for k in keys})


if __name__ == "__main__":
    main()
