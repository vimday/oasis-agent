"""Read-only per-block cycle shadow for BSC, Ethereum, Base, Arbitrum and Robinhood Chain.

On start, pools are discovered by asking each configured factory for every pair of the chain's
anchor tokens at one block hash, and each pool's ``factory()``, tokens and the tokens'
``decimals()`` are checked on chain; any disagreement stops the run. Robinhood uses its frozen,
previously verified Uniswap V4 PoolKeys and reads them through StateView.

For each new head from the WebSocket stream (older queued heads are skipped and counted), three
Multicalls pinned by block hash read prices, the bitmap words around each active tick and every
initialized tick in that window. The native Rust core then scans 2-3 hop cycles from the native
and one stable anchor. For a positive candidate, the direct child block's header and receipts are
read to see who traded the candidate pools and at what priority fee. Every ``AUDIT_EVERY``
processed blocks the price Multicall is repeated on a second provider and compared byte for byte.

Every request is reserved on a new ledger first; the first RPC error stops the run. Requests and
responses are kept gzip-compressed. Nothing is signed or sent.

Three properties this module is responsible for:

- **Fee source.** A pool's priced fee comes from the :class:`~oasis_agent.fastpath.venue_fees.
  VenueFeeSpec` attached at discovery, never from a discovery default or a tick spacing. A
  dynamic source whose call is missing stops the read. A venue whose fee is not modelled by any
  source (``UNMODELLED_FEE_VENUES``) makes its candidates ``unknown_cost``.
- **Candidate funnel.** Every candidate the scan produces carries a disposition, and the summary
  reconciles recorded candidates against the total; a cap, an unpriced anchor, an unresolved
  sizing interval or an expired pinned state is counted, never silently dropped.
- **Topology and economics are separate.** A candidate records the rotation-canonical pool
  sequence as its topology and its anchor, amount, cost and net as its economics; the net a
  provably unresolved interval could still hold is reported per asset.
"""

import argparse
import gzip
import json
import re
import ssl
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from itertools import combinations
from pathlib import Path
from queue import Empty, Queue
from typing import IO, Any

import certifi
import httpx
from eth_abi.abi import decode, encode
from websockets.sync.client import connect

from ..models.common import canonical_json, sha256_hex
from ..models.v4 import PoolKey
from ..rpc.budget import BudgetPolicy, RpcBudget
from ..uniswap_v4.fees import calculate_swap_fee
from ..uniswap_v4.pool_id import pool_id_from_key
from .base_log_state import ClDepth, LogStateError, depth_node, depth_window
from .block_snapshot import BlockIdentity, SnapshotChain, SnapshotCoverage
from .bridge import FastpathCallError
from .multicall_universe import (
    MULTICALL3,
    _decode_aggregate3_results,
    _encode_aggregate3_calldata,
    _selector,
)
from .pool_graph import PoolKind, PoolNode, quote_pool, scan_cycles
from .quote_error import (
    ModelErrorTable,
    ScreeningDecision,
    ScreeningSummary,
    load_error_table,
    screen_route,
    summarize,
)
from .state_sync import ReorgDetectedError
from .venue_fees import UNMODELLED_FEE_VENUES, VenueFeeSpec, decode_venue_fee

ZERO = "0x0000000000000000000000000000000000000000"
V3_TIERS_UNI = (100, 500, 3000, 10000)
V3_TIERS_PANCAKE = (100, 500, 2500, 10000)
# Gas envelope in units, an estimate scaled from the lean Base executor (two CL hops measured
# 346k-425k whole-transaction). Not calibrated on these chains.
BASE_GAS = 80_000
CL_HOP_GAS = 140_000
V2_HOP_GAS = 80_000
HALF_WORDS = 1
TICKS_PER_SIDE = 16
AUDIT_EVERY = 25
MAX_COMPETITION_CHECKS = 30
FULL_SCAN_EVERY = 20
MAX_RECONNECTS = 3
# Delay between receiving a head and its pinned read. PublicNode Ethereum announced six heads
# that were canonical but not yet queryable by hash on the first read (2026-11-29).
SETTLE_MS = {"ethereum": 1_500}
# Recorded candidate and skipped-pool caps; both truncations are counted in the summary.
CANDIDATE_CAP = 500
SKIPPED_POOL_CAP = 200
# Venues whose pool fee is per pool rather than an immutable tier or a configured constant.
# A pool on one of them must declare that source; pricing it from a discovery default is the
# 2026-12-03 defect, so a hand-built Spec without it is refused instead of mispriced.
PER_POOL_FEE_VENUES = frozenset({"aerodrome_cl"})
PER_POOL_FEE_V2_VENUES = frozenset({"aerodrome_v2"})


@dataclass(frozen=True)
class Chain:
    chain_id: int
    http: str
    ws: str
    audit: str
    native: str
    stable: str
    tokens: dict[str, int]  # address -> expected decimals (native 0x0 = 18)
    v2: tuple[tuple[str, int, str], ...]  # factory, fee pips, venue
    v3: tuple[tuple[str, tuple[int, ...], str], ...]  # factory, fee tiers, venue
    tip_wei: int
    # Velodrome/Aerodrome volatile V2 factories: getPool(tokenA,tokenB,bool stable=false).
    # The discovery fee is descriptive. Pricing reads getFee(pool, false) at the quote block.
    velo_v2: tuple[tuple[str, int, str], ...] = ()
    # Aerodrome CL (SlipStream) factories: getPool(tokenA,tokenB,int24 tickSpacing) → address.
    # Each entry is (factory, ((tickSpacing, fee_pips), ...), venue). tickSpacingToFee values
    # verified on-chain via factory.tickSpacingToFee(int24) on 2026-12-03; pricing reads pool fee().
    aero_cl: tuple[tuple[str, tuple[tuple[int, int], ...], str], ...] = ()
    state_view: str | None = None

    def require_state_view(self) -> str:
        if not self.state_view:
            raise RuntimeError(f"chain {self.chain_id} lacks a V4 StateView")
        return self.state_view


CHAINS = {
    "bsc": Chain(
        56,
        "https://bsc-rpc.publicnode.com",
        "wss://bsc-rpc.publicnode.com",
        "https://bsc-dataseed.bnbchain.org",
        native="0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c",
        stable="0x55d398326f99059ff775485246999027b3197955",
        tokens={
            "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c": 18,  # WBNB
            "0x55d398326f99059ff775485246999027b3197955": 18,  # USDT
            "0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d": 18,  # USDC
            "0x7130d2a12b9bcbfae4f2634d864a1ee1ce3ead9c": 18,  # BTCB
            "0x2170ed0880ac9a755fd29b2688956bd959f933f8": 18,  # ETH
        },
        v2=(("0xca143ce32fe78f1f7019d7d551a6402fc5350c73", 2500, "pancake_v2"),),
        v3=(
            ("0x0bfbcf9fa4f9c56b0f40a671ad40e0805a091865", V3_TIERS_PANCAKE, "pancake_v3"),
            ("0xdb1d10011ad0ff90774d0c6bb92e5c5c8b4461f7", V3_TIERS_UNI, "uniswap_v3"),
        ),
        tip_wei=50_000_000,
    ),
    "ethereum": Chain(
        1,
        "https://ethereum-rpc.publicnode.com",
        "wss://ethereum-rpc.publicnode.com",
        "https://eth.drpc.org",
        native="0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",
        stable="0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48",
        tokens={
            "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2": 18,  # WETH
            "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48": 6,  # USDC
            "0xdac17f958d2ee523a2206206994597c13d831ec7": 6,  # USDT
            "0x6b175474e89094c44da98b954eedeac495271d0f": 18,  # DAI
            "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599": 8,  # WBTC
        },
        v2=(
            ("0x5c69bee701ef814a2b6a3edd4b1652cb9cc5aa6f", 3000, "uniswap_v2"),
            ("0xc0aee478e3658e2610c5f7a4a2e1777ce9e4f2ac", 3000, "sushiswap_v2"),
        ),
        v3=(
            ("0x1f98431c8ad98523631ae4a59f267346ea31f984", V3_TIERS_UNI, "uniswap_v3"),
            ("0x0bfbcf9fa4f9c56b0f40a671ad40e0805a091865", V3_TIERS_PANCAKE, "pancake_v3"),
        ),
        tip_wei=100_000_000,
    ),
    "robinhood": Chain(
        4663,
        "https://robinhood-rpc.publicnode.com",
        "wss://robinhood-rpc.publicnode.com",
        "https://rpc.mainnet.chain.robinhood.com",
        native=ZERO,
        stable="",
        tokens={},
        v2=(),
        v3=(),
        tip_wei=0,
        state_view="0xf3334192d15450cdd385c8b70e03f9a6bd9e673b",
    ),
    # Base (chain 8453). Addresses verified on-chain 2026-12-02.
    # Uni V2 factory allPairsLength=3 087 980; BaseSwap V2=8 313; SushiSwap V2=6 184;
    # Uni V3 feeAmountTickSpacing(500)=10; Aerodrome V2 getFee(pool,false)=30 bps volatile.
    # Aerodrome CL (SlipStream) factory 0x5e7bb1…6809a, 3 703 pools; getPool(addr,addr,int24
    # tickSpacing); tickSpacingToFee on-chain 2026-12-03: 1→100, 50→500, 100→500, 200→3000,
    # 2000→10000. Pool fee() readable; factory() returns factory (not PoolFees).
    "base": Chain(
        8453,
        "https://base-rpc.publicnode.com",
        "wss://base-rpc.publicnode.com",
        "https://base-rpc.publicnode.com",
        native="0x4200000000000000000000000000000000000006",
        stable="0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",
        tokens={
            "0x4200000000000000000000000000000000000006": 18,  # WETH
            "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913": 6,  # USDC
            "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf": 8,  # cbBTC
            "0xd9aaec86b65d86f6a7b5b1b0c42ffa531710b6ca": 6,  # USDbC
        },
        v2=(
            ("0x8909dc15e40173ff4699343b6eb8132c65e18ec6", 3000, "uniswap_v2"),
            ("0xfda619b6d20975be80a10332cd39b9a4b0faa8bb", 3000, "baseswap_v2"),
            ("0x71524b4f93c58fcbf659783284e38825f0622859", 3000, "sushiswap_v2"),
        ),
        v3=(("0x33128a8fc17869897dce68ed026d694621f6fdfd", V3_TIERS_UNI, "uniswap_v3"),),
        # Aerodrome V2 (Velodrome fork): getPool(tokenA,tokenB,bool stable=false), fee 30 bps.
        velo_v2=(("0x420dd381b31aef6683db6b902084cb0ffece40da", 3000, "aerodrome_v2"),),
        # Aerodrome CL (SlipStream): getPool(tokenA,tokenB,int24 tickSpacing). factory() returns
        # the factory itself (not a PoolFees proxy). tickSpacingToFee verified 2026-12-03.
        aero_cl=(
            (
                "0x5e7bb104d84c7cb9b682aac2f3d509f5f406809a",
                ((1, 100), (50, 500), (100, 500), (200, 3000), (2000, 10000)),
                "aerodrome_cl",
            ),
        ),
        tip_wei=0,
    ),
    # Arbitrum One (chain 42161). Addresses verified on-chain 2026-12-02.
    # Uni V2 allPairsLength=8 901; Camelot V2=4 460 (30 bps confirmed); SushiSwap V2=33 004;
    # Uni V3 feeAmountTickSpacing(500)=10.
    "arbitrum": Chain(
        42161,
        "https://arbitrum-one-rpc.publicnode.com",
        "wss://arbitrum-one-rpc.publicnode.com",
        "https://arbitrum-one-rpc.publicnode.com",
        native="0x82af49447d8a07e3bd95bd0d56f35241523fbab1",
        stable="0xaf88d065e77c8cc2239327c5edb3a432268e5831",
        tokens={
            "0x82af49447d8a07e3bd95bd0d56f35241523fbab1": 18,  # WETH
            "0xaf88d065e77c8cc2239327c5edb3a432268e5831": 6,  # USDC
            "0xfd086bc7cd5c481dcc9c85ebe478a1c0b69fcbb9": 6,  # USDT
            "0x2f2a2543b76a4166549f7aab2e75bef0aefc5b0f": 8,  # WBTC
            "0xda10009cbd5d07dd0cecc66161fc93d7c9000da1": 18,  # DAI
        },
        v2=(
            ("0xf1d7cc64fb4452f05c498126312ebe29f30fbcf9", 3000, "uniswap_v2"),
            ("0x6eccab422d763ac031210895c81787e87b43a652", 3000, "camelot_v2"),
            ("0xc35dadb65012ec5796536bd9864ed8773abc74c4", 3000, "sushiswap_v2"),
        ),
        v3=(("0x1f98431c8ad98523631ae4a59f267346ea31f984", V3_TIERS_UNI, "uniswap_v3"),),
        tip_wei=0,
    ),
}
ROBINHOOD_ROUTES = Path("reports/research/robinhood-next-window-20261127/forward/routes.json")


class Disposition(StrEnum):
    """Where a candidate or a head ended up. A value without a producer below is a bug."""

    QUOTED = "quoted"
    UNKNOWN_COST = "unknown_cost"
    MODEL_ONLY = "model_only"
    TRUNCATED_BY_CAP = "truncated_by_cap"
    NOT_ATTEMPTED_BUDGET = "not_attempted_budget"
    FAILED_VERIFICATION = "failed_verification"
    EXPIRED_STATE = "expired_state"


# `MODEL_ONLY` is a verification level, not a funnel exit: every candidate this iteration records
# carries it, because no per-candidate quoter or whole-cycle simulation is run here.
# `FAILED_VERIFICATION` is reserved for that owner-authorized per-candidate verification and is
# therefore never emitted today; the other five are produced by the paths named here.
DISPOSITION_PRODUCERS = {
    Disposition.QUOTED: "scan_outcome: every hop fee modelled and the anchor price known",
    Disposition.UNKNOWN_COST: "scan_outcome: unpriced anchor, unmodelled-fee venue or no venue map",
    Disposition.MODEL_ONLY: "verification level of every recorded candidate",
    Disposition.TRUNCATED_BY_CAP: "main: candidate or skipped-pool list capped for the summary",
    Disposition.NOT_ATTEMPTED_BUDGET: "main: competition checks capped by MAX_COMPETITION_CHECKS",
    Disposition.FAILED_VERIFICATION: "reserved for per-candidate quoter verification (not run)",
    Disposition.EXPIRED_STATE: "main: pinned head no longer canonical on the source",
}


def sel(signature: str, types: list[str] | None = None, args: tuple[Any, ...] = ()) -> bytes:
    head = bytes.fromhex(_selector(signature)[2:])
    return head + (encode(types, list(args)) if types else b"")


def word_int(raw: bytes, index: int, *, signed: bool = False) -> int:
    return int.from_bytes(raw[32 * index : 32 * index + 32], "big", signed=signed)


def word_addr(raw: bytes) -> str:
    if len(raw) != 32 or any(raw[:12]):
        raise RuntimeError("malformed address word")
    return "0x" + raw[12:].hex()


class NonCanonicalError(RuntimeError):
    """The pinned block hash is no longer canonical on this source."""


class Lane:
    """JSON-RPC to one source with ledger reservation first and gzip-retained wire bytes."""

    def __init__(
        self,
        root: Path,
        key: str,
        url: str,
        policies: tuple[BudgetPolicy, ...],
        client: httpx.Client,
    ) -> None:
        self.root, self.key, self.url, self.policies, self.client = root, key, url, policies, client
        self.count = 0
        self.exchanges: list[tuple[str, str]] = []
        self.wire = gzip.open(root / f"wire-{key}.jsonl.gz", "xt")  # noqa: SIM115 - closed in main

    def call(self, method: str, params: list[object]) -> object:
        self.count += 1
        with RpcBudget(self.root / "original.sqlite3", self.policies, require_existing=True) as b:
            while wait := b.reserve_now(self.key):
                time.sleep(wait / 1000 + 0.001)
        body = canonical_json(
            {"jsonrpc": "2.0", "id": self.count, "method": method, "params": params}
        )
        sent = time.monotonic_ns()
        try:
            reply = self.client.post(
                self.url, content=body, headers={"Content-Type": "application/json"}
            )
        except httpx.HTTPError as exc:
            self.wire.write(
                json.dumps(
                    {
                        "n": self.count,
                        "received_at_unix_ns": time.time_ns(),
                        "status": None,
                        "request": body.decode(),
                        "request_sha256": sha256_hex(body),
                        "transport_error": type(exc).__name__,
                    }
                )
                + "\n"
            )
            raise
        raw = reply.content
        req_digest = sha256_hex(body)
        resp_digest = sha256_hex(raw)
        self.exchanges.append((req_digest, resp_digest))
        self.wire.write(
            json.dumps(
                {
                    "n": self.count,
                    "rtt_ms": round((time.monotonic_ns() - sent) / 1e6, 2),
                    "received_at_unix_ns": time.time_ns(),
                    "status": reply.status_code,
                    "request": body.decode(),
                    "request_sha256": req_digest,
                    "response_sha256": resp_digest,
                    "response": raw.decode(errors="replace"),
                }
            )
            + "\n"
        )
        if reply.status_code != 200:
            raise RuntimeError(f"{self.key} HTTP {reply.status_code}")
        env = json.loads(raw)
        error = env.get("error")
        if (
            isinstance(error, dict)
            and error.get("code") == -32001
            and "canonical hash" in str(error.get("message"))
        ):
            raise NonCanonicalError(str(error.get("message")))
        if env.get("id") != self.count or "error" in env or "result" not in env:
            raise RuntimeError(f"{self.key} {method} error {env.get('error')}")
        return env["result"]

    def multicall(
        self, calls: list[tuple[str, bool, bytes]], block_hash: str
    ) -> tuple[Sequence[tuple[bool, bytes]], str]:
        pin = {"blockHash": block_hash, "requireCanonical": True}
        raw = self.call(
            "eth_call", [{"to": MULTICALL3, "data": _encode_aggregate3_calldata(calls)}, pin]
        )
        if not isinstance(raw, str) or len(raw) % 2 or re.fullmatch(r"0x[0-9a-fA-F]+", raw) is None:
            raise RuntimeError("malformed multicall response")
        return _decode_aggregate3_results(bytes.fromhex(raw[2:]), len(calls)), raw


@dataclass(frozen=True)
class Spec:
    pool_id: str
    kind: PoolKind
    venue: str
    token0: str
    token1: str
    # Discovery-time value only. It is never the priced fee: see `fee_spec`.
    fee_pips: int
    spacing: int | None
    v4_key: PoolKey | None = None
    volatile_fee_factory: str | None = None
    # Declares how the priced fee is obtained. None means a configured constant that this module
    # never reads on chain (an immutable pair fee); the summary reports it as an unverified model.
    fee_spec: VenueFeeSpec | None = None

    def decode_fee(self, raw: bytes) -> int:
        if self.fee_spec is None:
            raise RuntimeError(f"{self.pool_id} lacks a fee source for the quoted block")
        return decode_venue_fee(self.fee_spec, raw)


def _velo_fee_spec(chain: Chain, venue: str) -> VenueFeeSpec:
    return VenueFeeSpec(
        chain_id=chain.chain_id,
        venue=venue,
        pool_kind=PoolKind.V2,
        fee_source="factory_get_fee_bps",
        unit="bps",
    )


def _aero_cl_fee_spec(chain: Chain, venue: str) -> VenueFeeSpec:
    return VenueFeeSpec(
        chain_id=chain.chain_id,
        venue=venue,
        pool_kind=PoolKind.V3,
        fee_source="pool_fee_uint24",
        unit="pips",
    )


def _v3_fee_spec(chain: Chain, venue: str) -> VenueFeeSpec:
    return VenueFeeSpec(
        chain_id=chain.chain_id,
        venue=venue,
        pool_kind=PoolKind.V3,
        fee_source="v3_static_tier",
        unit="pips",
    )


def discover(lane: Lane, chain: Chain, block_hash: str) -> list[Spec]:
    """Factory lookups for every anchor-token pair, then identity checks on each found pool.

    Supports three factory kinds:
    - v2: standard Uniswap V2 getPair(tokenA,tokenB) → address
    - v3: Uniswap V3 getPool(tokenA,tokenB,uint24 fee) → address, one call per fee tier
    - velo_v2: Velodrome/Aerodrome getPool(tokenA,tokenB,bool stable=false) → address; volatile
      pools only (stable=true curves use a different invariant and are not modelled here)
    """
    tokens = sorted(chain.tokens)
    # kind tag: "v2", "v3", "velo", "aero_cl"
    queries: list[tuple[str, int, str, str, str, bool, str]] = []
    calls: list[tuple[str, bool, bytes]] = []
    for a, b in combinations(tokens, 2):
        t0, t1 = sorted((a, b))
        for factory, fee, venue in chain.v2:
            calls.append(
                (factory, True, sel("getPair(address,address)", ["address", "address"], (t0, t1)))
            )
            queries.append((factory, fee, venue, t0, t1, False, "v2"))
        for factory, tiers, venue in chain.v3:
            for tier in tiers:
                calls.append(
                    (
                        factory,
                        True,
                        sel(
                            "getPool(address,address,uint24)",
                            ["address", "address", "uint24"],
                            (t0, t1, tier),
                        ),
                    )
                )
                queries.append((factory, tier, venue, t0, t1, True, "v3"))
        for factory, fee, venue in chain.velo_v2:
            # volatile=false (0); stable pools use a different curve and are excluded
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
    calls.extend((token, False, sel("decimals()")) for token in tokens)
    results, _ = lane.multicall(calls, block_hash)
    for token, (ok, raw) in zip(tokens, results[len(queries) :], strict=True):
        if not ok or word_int(raw, 0) != chain.tokens[token]:
            raise RuntimeError(f"decimals of {token} disagree with the configured value")
    found = []
    for q, (ok, raw) in zip(queries, results[: len(queries)], strict=True):
        if ok and len(raw) == 32 and any(raw):
            found.append((q, word_addr(raw)))
    checks: list[tuple[str, bool, bytes]] = []
    for (_factory, _fee, _venue, _t0, _t1, cl, _kind), pool in found:
        checks += [
            (pool, False, sel("factory()")),
            (pool, False, sel("token0()")),
            (pool, False, sel("token1()")),
        ]
        checks.append((pool, False, sel("tickSpacing()") if cl else sel("getReserves()")))
        checks.append((pool, False, sel("liquidity()") if cl else sel("getReserves()")))
    results, _ = lane.multicall(checks, block_hash)
    specs = []
    for i, ((factory, fee, venue, t0, t1, cl, kind), pool) in enumerate(found):
        factory_word, token0_word, token1_word, spacing_word, depth_word = (
            raw for _, raw in results[5 * i : 5 * i + 5]
        )
        # velo_v2 pools report factory() as the PoolFees contract address, not the factory itself;
        # skip the factory cross-check for them and trust the factory's own pool lookup instead.
        if kind != "velo" and (
            word_addr(factory_word),
            word_addr(token0_word),
            word_addr(token1_word),
        ) != (factory, t0, t1):
            raise RuntimeError(f"{pool} identity disagrees with its factory lookup")
        if kind == "velo" and (word_addr(token0_word), word_addr(token1_word)) != (t0, t1):
            raise RuntimeError(f"{pool} token identity disagrees with velo factory lookup")
        if cl:
            if word_int(depth_word, 0) == 0:
                continue
            fee_spec = (
                _aero_cl_fee_spec(chain, venue) if kind == "aero_cl" else _v3_fee_spec(chain, venue)
            )
            specs.append(
                Spec(
                    pool,
                    PoolKind.V3,
                    venue,
                    t0,
                    t1,
                    fee,
                    word_int(spacing_word, 0, signed=True),
                    fee_spec=fee_spec,
                )
            )
        else:
            if word_int(depth_word, 0) == 0 or word_int(depth_word, 1) == 0:
                continue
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
                    fee_spec=_velo_fee_spec(chain, venue) if kind == "velo" else None,
                )
            )
    return specs


def robinhood_specs(chain: Chain) -> list[Spec]:
    routes = json.loads(ROBINHOOD_ROUTES.read_bytes())
    keys = {tuple(k) for route in routes.values() for k in route["pools"]}
    specs = []
    fee_spec = VenueFeeSpec(
        chain_id=chain.chain_id,
        venue="uniswap_v4",
        pool_kind=PoolKind.V4,
        fee_source="v4_slot0_dynamic",
        unit="pips",
    )
    for c0, c1, fee, spacing, hooks in sorted(keys):
        if hooks != ZERO:
            raise RuntimeError("hooked V4 pools are outside this model")
        key = PoolKey(c0, c1, fee, spacing, hooks)
        specs.append(
            Spec(
                pool_id_from_key(key),
                PoolKind.V4,
                "uniswap_v4",
                key.currency0,
                key.currency1,
                fee,
                spacing,
                key,
                fee_spec=fee_spec,
            )
        )
    return specs


V3_TICKS_ABI = ["uint128", "int128", "uint256", "uint256", "int56", "uint160", "uint32", "bool"]
# SlipStream (Aerodrome CL) inserts two staking/gauge fields after feeGrowthOutside1X128,
# shifting tickCumulativeOutside..initialized to words 6-9. Layout verified on-chain 2026-12-03
# against WETH/USDC tickSpacing=200 pool 0x148bc4...74746f tick -200800.
CL_TICKS_ABI_10 = [
    "uint128",  # liquidityGross
    "int128",  # liquidityNet
    "uint256",  # feeGrowthOutside0X128
    "uint256",  # feeGrowthOutside1X128
    "uint256",  # stakedLiquidityNet (SlipStream-specific)
    "uint256",  # secondsPerBoostedLiquidityPeriodX128 (SlipStream-specific)
    "int56",  # tickCumulativeOutside
    "uint160",  # secondsPerLiquidityOutsideX128
    "uint32",  # secondsOutside
    "bool",  # initialized
]


def _fee_call(s: Spec) -> tuple[str, bool, bytes] | None:
    """The pinned call that yields this pool's priced fee, or None for a constant fee.

    `price_calls` and `read_state` both go through this function, so the call that is issued and
    the word that is decoded cannot drift apart.
    """
    spec = s.fee_spec
    if s.venue in PER_POOL_FEE_VENUES and (spec is None or spec.fee_source != "pool_fee_uint24"):
        raise RuntimeError(f"{s.pool_id} on {s.venue} must declare a pool fee() source")
    if s.venue in PER_POOL_FEE_V2_VENUES and (
        spec is None or spec.fee_source != "factory_get_fee_bps"
    ):
        raise RuntimeError(f"{s.pool_id} on {s.venue} must declare a factory getFee source")
    if spec is None or not spec.dynamic:
        return None
    if spec.fee_source == "factory_get_fee_bps":
        if s.volatile_fee_factory is None:
            raise RuntimeError(f"{s.pool_id} declares a factory fee source without a factory")
        return (
            s.volatile_fee_factory,
            False,
            sel("getFee(address,bool)", ["address", "bool"], (s.pool_id, False)),
        )
    if spec.fee_source == "pool_fee_uint24":
        return (s.pool_id, False, sel("fee()"))
    raise RuntimeError(f"{s.pool_id} fee source {spec.fee_source} has no fee call")


def price_calls(chain: Chain, specs: list[Spec]) -> list[tuple[str, bool, bytes]]:
    calls: list[tuple[str, bool, bytes]] = [(MULTICALL3, False, sel("getChainId()"))]
    for s in specs:
        if s.kind == PoolKind.V2:
            calls.append((s.pool_id, False, sel("getReserves()")))
        elif s.kind == PoolKind.V3:
            calls += [(s.pool_id, False, sel("slot0()")), (s.pool_id, False, sel("liquidity()"))]
        else:
            args = (bytes.fromhex(s.pool_id[2:]),)
            sv = chain.require_state_view()
            calls += [
                (sv, False, sel("getSlot0(bytes32)", ["bytes32"], args)),
                (sv, False, sel("getLiquidity(bytes32)", ["bytes32"], args)),
            ]
        fee_call = _fee_call(s)
        if fee_call is not None:
            calls.append(fee_call)
    return calls


def bitmap_call(chain: Chain, s: Spec, word: int) -> tuple[str, bool, bytes]:
    if s.kind == PoolKind.V4:
        return (
            chain.require_state_view(),
            False,
            sel(
                "getTickBitmap(bytes32,int16)",
                ["bytes32", "int16"],
                (bytes.fromhex(s.pool_id[2:]), word),
            ),
        )
    return (s.pool_id, False, sel("tickBitmap(int16)", ["int16"], (word,)))


def tick_call(chain: Chain, s: Spec, tick: int) -> tuple[str, bool, bytes]:
    if s.kind == PoolKind.V4:
        return (
            chain.require_state_view(),
            False,
            sel(
                "getTickLiquidity(bytes32,int24)",
                ["bytes32", "int24"],
                (bytes.fromhex(s.pool_id[2:]), tick),
            ),
        )
    return (s.pool_id, False, sel("ticks(int24)", ["int24"], (tick,)))


def read_state_with_coverage(
    lane: Lane, chain: Chain, specs: list[Spec], block_hash: str, height: int
) -> tuple[dict[str, PoolNode], str, list[tuple[str, str]], SnapshotCoverage]:
    """Three pinned Multicalls plus derived coverage (pages, ticks, fee completeness)."""
    results, price_raw = lane.multicall(price_calls(chain, specs), block_hash)
    if not all(ok for ok, _ in results):
        raise RuntimeError("price Multicall had a failed subcall")
    if word_int(results[0][1], 0) != chain.chain_id:
        raise RuntimeError("pinned read chain id mismatch")
    nodes: dict[str, PoolNode] = {}
    cl: dict[str, tuple[Spec, int, int, int, int]] = {}  # id -> spec, sqrtP, tick, liq, spacing
    i = 1
    for s in specs:
        dec0 = chain.tokens.get(s.token0, 18)
        dec1 = chain.tokens.get(s.token1, 18)
        base = PoolNode(
            chain.chain_id, s.pool_id, s.kind, s.token0, s.token1, dec0, dec1, s.fee_pips, height
        )
        if s.kind == PoolKind.V2:
            raw = results[i][1]
            i += 1
            fee = s.fee_pips
            if _fee_call(s) is not None:
                # A declared dynamic source is the only priced fee; the discovery value is never
                # a fallback, so a missing or malformed word stops the read.
                fee = s.decode_fee(results[i][1])
                i += 1
            r0, r1 = word_int(raw, 0), word_int(raw, 1)
            if r0 and r1:
                nodes[s.pool_id] = replace(base, reserve0=r0, reserve1=r1, fee_pips=fee)
            continue
        slot, liq = results[i][1], results[i + 1][1]
        i += 2
        sqrt_p, tick = word_int(slot, 0), word_int(slot, 1, signed=True)
        fee = s.fee_pips
        if s.kind == PoolKind.V4:
            if s.fee_spec is None or s.fee_spec.fee_source != "v4_slot0_dynamic":
                raise RuntimeError(f"{s.pool_id} is a V4 pool without a declared fee source")
            fee = calculate_swap_fee(word_int(slot, 3), word_int(slot, 2) >> 12)
        elif _fee_call(s) is not None:
            fee = s.decode_fee(results[i][1])
            i += 1
        liquidity = word_int(liq, 0)
        if sqrt_p and liquidity:
            if type(s.spacing) is not int or s.spacing <= 0:
                raise RuntimeError(f"{s.pool_id} requires positive tick spacing")
            cl[s.pool_id] = (s, sqrt_p, tick, liquidity, s.spacing)
            nodes[s.pool_id] = replace(base, fee_pips=fee)
    windows = {}
    calls: list[tuple[str, bool, bytes]] = []
    for pid, (s, _, tick, _, spacing) in cl.items():
        lower, upper, words = depth_window(tick, spacing, HALF_WORDS)
        windows[pid] = (lower, upper, words, len(calls))
        calls += [bitmap_call(chain, s, w) for w in words]
    bitmaps, _ = lane.multicall(calls, block_hash) if calls else ([], "")
    tick_calls: list[tuple[str, bool, bytes]] = []
    owners: list[tuple[str, int]] = []
    bounds: dict[str, tuple[int, int]] = {}
    ticks_expected = 0
    for pid, (lower, upper, words, start) in windows.items():
        s, _, tick, _, spacing = cl[pid]
        initialized = []
        for offset, w in enumerate(words):
            ok, raw = bitmaps[start + offset]
            if not ok:
                raise RuntimeError(f"{pid} bitmap read failed")
            bits = int.from_bytes(raw, "big")
            while bits:
                bit = (bits & -bits).bit_length() - 1
                bits &= bits - 1
                initialized.append((w * 256 + bit) * spacing)
        ticks_expected += len(initialized)
        below = [t for t in initialized if t <= tick][-(TICKS_PER_SIDE + 1) :]
        above = [t for t in initialized if t > tick][: TICKS_PER_SIDE + 1]
        low = below[0] if len(below) > TICKS_PER_SIDE else lower
        high = above[-1] if len(above) > TICKS_PER_SIDE else upper
        bounds[pid] = (low, high)
        for t in initialized:
            if low < t < high:
                owners.append((pid, t))
                tick_calls.append(tick_call(chain, s, t))
    values, _ = lane.multicall(tick_calls, block_hash) if tick_calls else ([], "")
    nets: dict[str, dict[int, int]] = {pid: {} for pid in windows}
    for (pid, t), (ok, raw) in zip(owners, values, strict=True):
        if not ok:
            raise RuntimeError(f"{pid} tick read failed")
        if cl[pid][0].kind == PoolKind.V4:
            gross, net = decode(["uint128", "int128"], raw)
            initialized_flag = gross > 0
        else:
            if len(raw) >= 320:
                fields = decode(CL_TICKS_ABI_10, raw[: 32 * 10])
            elif len(raw) >= 256:
                fields = decode(V3_TICKS_ABI, raw[: 32 * 8])
            else:
                fields = None
            if fields is None:
                raise RuntimeError(f"{pid} ticks() returned {len(raw)} bytes")
            gross, net, initialized_flag = fields[0], fields[1], fields[-1]
        if not initialized_flag or gross <= 0 or abs(net) > gross:
            raise RuntimeError(f"{pid} bitmap marks an uninitialized or inconsistent tick")
        nets[pid][t] = net
    skipped = []
    for pid, (s, sqrt_p, tick, liquidity, spacing) in cl.items():
        low, high = bounds[pid]
        template = nodes[pid]
        if s.kind == PoolKind.V4:
            # depth_node sets legacy bitmap steps, which a V4 PoolNode rejects. Build from a
            # V3-kind copy, then restore V4 with V4 word steps and rounding.
            template = replace(template, kind=PoolKind.V3)
        try:
            node = depth_node(
                template,
                sqrt_price_x96=sqrt_p,
                tick=tick,
                liquidity=liquidity,
                depth=ClDepth(spacing, low, high, nets[pid]),
                height=height,
            )
        except LogStateError as exc:
            skipped.append((pid, str(exc)))
            nodes.pop(pid)
            continue
        if s.kind == PoolKind.V4:
            node = replace(
                node, kind=PoolKind.V4, bitmap_tick_spacing=None, v4_tick_spacing=spacing
            )
        nodes[pid] = node
    coverage = SnapshotCoverage(
        pages_expected=len(calls),
        pages_read=len(bitmaps),
        ticks_expected=ticks_expected,
        ticks_read=len(owners),
        fee_read=True,
        source_conflict=False,
        note=(
            f"{len(cl)} CL pools across {len(calls)} bitmap words "
            f"(TICKS_PER_SIDE={TICKS_PER_SIDE}); {len(skipped)} skipped"
        ),
    )
    return nodes, price_raw, skipped, coverage


def read_state(
    lane: Lane, chain: Chain, specs: list[Spec], block_hash: str, height: int
) -> tuple[dict[str, PoolNode], str, list[tuple[str, str]]]:
    """Three pinned Multicalls: prices, bitmap words around each tick, initialized ticks."""
    nodes, price_raw, skipped, _coverage = read_state_with_coverage(
        lane, chain, specs, block_hash, height
    )
    return nodes, price_raw, skipped


def native_price_in_stable(chain: Chain, nodes: dict[str, PoolNode]) -> int | None:
    """Stable base units per 1e18 native units, the median over native/stable pools."""
    prices = []
    for n in nodes.values():
        if {n.token0, n.token1} != {chain.native, chain.stable}:
            continue
        try:
            q = quote_pool(n, chain.native, 10**15)
        except RuntimeError, ValueError, FastpathCallError:
            continue
        prices.append(q.amount_out * 1000)
    prices.sort()
    return prices[len(prices) // 2] if prices else None


def state_key(n: PoolNode) -> tuple[object, ...]:
    return (n.fee_pips, n.reserve0, n.reserve1, n.sqrt_price_x96, n.tick, n.liquidity, n.ticks)


def topology_key(pool_ids: Sequence[str]) -> str:
    """Rotation-canonical pool sequence: the same cycle entered from another hop is one topology.

    Direction is preserved, so a cycle and its reverse stay distinct.
    """
    ids = [pool_id.lower() for pool_id in pool_ids]
    if not ids:
        raise ValueError("a topology needs at least one pool")
    start = min(range(len(ids)), key=lambda index: ids[index])
    return "|".join(ids[start:] + ids[:start])


@dataclass(frozen=True)
class ScanOutcome:
    """One scan's candidates plus every count the summary must reconcile."""

    candidates: list[dict[str, Any]]
    cycles_evaluated: int
    elapsed_ns: int
    sizing_residuals: int
    # Per anchor token, the largest net an unresolved interval could still hold.
    missed_net_upper_by_asset: dict[str, int]
    unpriced_anchors: list[str]
    topology_groups: int
    screening_decisions: tuple[ScreeningDecision, ...] = ()
    screening_summary: ScreeningSummary | None = None


class HeadSnapshotTracker:
    """Track canonical block identities and surface superseded snapshots on reorgs."""

    def __init__(self, chain_id: int, source: str) -> None:
        self.chain_id = chain_id
        self.source = source
        self.chain = SnapshotChain()
        self.reorg_events: list[dict[str, Any]] = []
        self.status_counts: dict[str, int] = {}
        self.superseded_candidates: int = 0

    def record_head(
        self,
        *,
        head: Mapping[str, Any],
        received_unix_ns: int,
        request_digests: tuple[str, ...],
        response_digests: tuple[str, ...],
        coverage: SnapshotCoverage,
    ) -> tuple[BlockIdentity, tuple[BlockIdentity, ...]]:
        """Append one verified head snapshot; on conflict/reorg return superseded snapshots."""
        height = int(head["number"], 16)
        identity = BlockIdentity.from_exchange(
            chain_id=self.chain_id,
            block_number=height,
            block_hash=str(head["hash"]).lower(),
            parent_hash=str(head["parentHash"]).lower(),
            state_root=str(head["stateRoot"]).lower(),
            source=self.source,
            received_unix_ns=received_unix_ns,
            request_digests=request_digests,
            response_digests=response_digests,
        )
        status_key = coverage.status.value
        self.status_counts[status_key] = self.status_counts.get(status_key, 0) + 1
        superseded: tuple[BlockIdentity, ...] = ()
        try:
            self.chain.append(identity)
        except ReorgDetectedError as exc:
            # Find the deepest retained ancestor below the incoming height so rollback_to
            # explicitly names every superseded snapshot before accepting the replacement.
            identities = self.chain.identities()
            ancestor = next(
                (item for item in reversed(identities) if item.block_number < height), None
            )
            if ancestor is not None:
                superseded = self.chain.rollback_to(ancestor.block_number, ancestor.block_hash)
                # If the incoming block still disagrees with the retained ancestor (deeper reorg),
                # drop the ancestor too by starting a fresh chain segment while keeping the record.
                try:
                    self.chain.append(identity)
                except ReorgDetectedError:
                    superseded = (*superseded, *reversed(self.chain.identities()))
                    self.chain = SnapshotChain()
                    self.chain.append(identity)
            else:
                superseded = tuple(reversed(identities))
                self.chain = SnapshotChain()
                self.chain.append(identity)
            self.reorg_events.append(
                {
                    "height": height,
                    "block_hash": identity.block_hash,
                    "parent_hash": identity.parent_hash,
                    "reason": str(exc),
                    "superseded_heights": [item.block_number for item in superseded],
                    "superseded_hashes": [item.block_hash for item in superseded],
                }
            )
        return identity, superseded

    def summary(self) -> dict[str, Any]:
        head = self.chain.head
        return {
            "missing_heights": self.chain.missing_heights,
            "reorg_count": len(self.reorg_events),
            "reorg_events": self.reorg_events,
            "superseded_candidates": self.superseded_candidates,
            "snapshot_statuses": dict(sorted(self.status_counts.items())),
            "head_height": None if head is None else head.block_number,
            "head_hash": None if head is None else head.block_hash,
        }


def scan_outcome(
    chain: Chain,
    nodes: dict[str, PoolNode],
    gas_wei: int,
    changed: list[str] | None = None,
    *,
    venues: Mapping[str, str] | None,
    error_table: ModelErrorTable | None = None,
) -> ScanOutcome:
    """Scan both anchors and keep topology, economics and every funnel count apart.

    `venues` maps pool id to venue. Without it no hop's fee model can be asserted, so every
    candidate is `unknown_cost` rather than priced on an unverified assumption. When
    `error_table` is supplied, every quoted candidate is screened through
    :func:`~oasis_agent.fastpath.quote_error.screen_route`; unregistered bounds stay
    `not_estimable`.
    """
    pools = list(nodes.values())
    price = native_price_in_stable(chain, nodes)
    anchors: list[tuple[str, int, int, Callable[[int], int]]] = [
        (chain.native, 10**15, 10**19, lambda x: x)
    ]
    # A stable anchor whose native price is unknown cannot express its gas cost, so it is not
    # scanned and the gap is reported. It is never scanned with a zero or guessed conversion.
    unpriced: list[str] = []
    if chain.stable:
        if price is None:
            unpriced.append(chain.stable)
        else:
            unit = 10 ** chain.tokens[chain.stable]
            native_price = price
            anchors.append(
                (chain.stable, unit, unit * 10_000, lambda x: -(-x * native_price // 10**18))
            )
    found: list[dict[str, Any]] = []
    decisions: list[ScreeningDecision] = []
    evaluated, elapsed, residuals = 0, 0, 0
    missed: dict[str, int] = {}
    for token, low, high, conv in anchors:
        report = scan_cycles(
            pools,
            [token],
            max_hops=3,
            min_amount_in=low,
            max_amount_in=high,
            gas_cost_in_base=conv(BASE_GAS * gas_wei),
            cl_hop_gas_cost_in_base=conv(CL_HOP_GAS * gas_wei),
            v2_hop_gas_cost_in_base=conv(V2_HOP_GAS * gas_wei),
            deduplicate_cycles=True,
            changed_pools=changed,
        )
        evaluated += report.cycles_evaluated
        elapsed += report.elapsed_ns
        # An older native library omits residuals; coverage is then unknown, not empty.
        if report.sizing_residuals is None:
            raise RuntimeError("the native scan did not report its sizing residuals")
        residuals += len(report.sizing_residuals)
        for residual in report.sizing_residuals:
            asset = residual.base_token
            missed[asset] = max(missed.get(asset, 0), residual.net_profit_upper)
        for c in report.candidates:
            pool_ids = [h.pool_id for h in c.hops]
            # A hop whose venue is absent from the map is as unmodelled as one on a venue with
            # no fee model: a partial map must not silently assert a fee for it.
            fee_model_known = venues is not None and all(
                venues.get(pool_id) is not None and venues.get(pool_id) not in UNMODELLED_FEE_VENUES
                for pool_id in pool_ids
            )
            if token == chain.native:
                native_net = str(c.net_profit)
            elif price is None:
                raise RuntimeError("a non-native anchor requires the native price")
            else:
                native_net = str(c.net_profit * 10**18 // price)
            model_gross = max(0, c.amount_out - c.optimal_amount_in)
            full_cost = c.gas_cost_in_base + c.l1_fee_in_base
            if venues is None or not fee_model_known:
                hop_label = (
                    "+".join(venues.get(pid, "unknown") for pid in pool_ids)
                    if venues is not None
                    else "unknown"
                )
                decision = ScreeningDecision(
                    status="not_estimable",
                    venue=hop_label,
                    model_gross=model_gross,
                    error_bound_pips=None,
                    lower_gross=None,
                    full_cost=full_cost,
                    reason="fee model unknown for at least one hop",
                )
            elif error_table is None:
                decision = ScreeningDecision(
                    status="not_estimable",
                    venue="+".join(venues[pid] for pid in pool_ids),
                    model_gross=model_gross,
                    error_bound_pips=None,
                    lower_gross=None,
                    full_cost=full_cost,
                    reason="no registered model-error table supplied",
                )
            else:
                decision = screen_route(
                    error_table,
                    [venues[pid] for pid in pool_ids],
                    model_gross,
                    full_cost,
                )
            decisions.append(decision)
            found.append(
                {
                    "anchor": token,
                    "amount_in": str(c.optimal_amount_in),
                    "amount_out": str(c.amount_out),
                    "gas_cost_in_anchor": str(c.gas_cost_in_base),
                    "net": str(c.net_profit),
                    "net_native_wei": native_net,
                    "pools": pool_ids,
                    "kinds": [h.kind.value for h in c.hops],
                    "hop_outputs": [str(h.amount_out) for h in c.hops],
                    "topology_key": topology_key(pool_ids),
                    "disposition": (
                        Disposition.QUOTED if fee_model_known else Disposition.UNKNOWN_COST
                    ).value,
                    "verification": Disposition.MODEL_ONLY.value,
                    "screening": {
                        "status": decision.status,
                        "venue": decision.venue,
                        "error_bound_pips": decision.error_bound_pips,
                        "lower_gross": (
                            None if decision.lower_gross is None else str(decision.lower_gross)
                        ),
                        "reason": decision.reason,
                    },
                }
            )
    return ScanOutcome(
        candidates=found,
        cycles_evaluated=evaluated,
        elapsed_ns=elapsed,
        sizing_residuals=residuals,
        missed_net_upper_by_asset=missed,
        unpriced_anchors=unpriced,
        topology_groups=len({c["topology_key"] for c in found}),
        screening_decisions=tuple(decisions),
        screening_summary=summarize(decisions),
    )


def scan(
    chain: Chain, nodes: dict[str, PoolNode], gas_wei: int, changed: list[str] | None = None
) -> tuple[list[dict[str, Any]], int, int]:
    """Retained-fixture entry point: candidates, cycles evaluated and native elapsed ns.

    No venue map is supplied here, so every candidate is `unknown_cost`; the live runner calls
    `scan_outcome` with the discovered venues.
    """
    outcome = scan_outcome(chain, nodes, gas_wei, changed, venues=None)
    return outcome.candidates, outcome.cycles_evaluated, outcome.elapsed_ns


def competition(
    lane: Lane, child: dict[str, Any], pools: set[str], specs: dict[str, Spec]
) -> dict[str, Any]:
    receipts = lane.call("eth_getBlockReceipts", [child["hash"]])
    if not isinstance(receipts, list) or not receipts:
        return {"child": int(child["number"], 16), "unavailable": True, "touched": []}
    base_fee = int(child.get("baseFeePerGas", "0x0"), 16)
    touched = []
    for r in receipts:
        if r["blockHash"] != child["hash"]:
            raise RuntimeError("receipt block hash differs from the child")
        hit = sorted({log["address"].lower() for log in r["logs"]} & pools)
        v4_hit = [
            p
            for p in pools
            if specs[p].kind == PoolKind.V4
            and any(len(log["topics"]) > 1 and log["topics"][1] == p for log in r["logs"])
        ]
        if hit or v4_hit:
            touched.append(
                {
                    "index": int(r["transactionIndex"], 16),
                    "from": r["from"],
                    "to": r["to"],
                    "status": r["status"],
                    "gas_used": int(r["gasUsed"], 16),
                    "priority_per_gas": int(r["effectiveGasPrice"], 16) - base_fee,
                    "pools": hit + v4_hit,
                }
            )
    return {"child": int(child["number"], 16), "transactions": len(receipts), "touched": touched}


def stream(url: str, out: Queue[tuple[str, Any]], stop: threading.Event, frames: IO[str]) -> None:
    ctx = ssl.create_default_context(cafile=certifi.where())
    with connect(
        url,
        ssl=ctx,
        open_timeout=8,
        close_timeout=1,
        proxy=None,
        max_size=1 << 20,
        ping_interval=20,
    ) as ws:
        ws.send(
            json.dumps(
                {"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe", "params": ["newHeads"]}
            )
        )
        ack = json.loads(ws.recv(timeout=8))
        if "result" not in ack:
            raise RuntimeError(f"subscription refused: {ack}")
        while not stop.is_set():
            try:
                raw = ws.recv(timeout=30)
            except TimeoutError:
                out.put(("error", "no head for 30 s"))
                return
            received = time.monotonic_ns()
            wall = time.time_ns()
            frames.write(raw if isinstance(raw, str) else raw.decode())
            frames.write("\n")
            msg = json.loads(raw)
            out.put(("head", (msg["params"]["result"], received, wall)))


def head_ts_ms(h: dict[str, Any]) -> int:
    for k in ("timestampMs", "milliTimestamp"):
        if k in h:
            return int(h[k], 16)
    return int(h["timestamp"], 16) * 1000


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--chain", choices=sorted(CHAINS), required=True)
    parser.add_argument("--heads", type=int, default=300, help="heads to process")
    parser.add_argument("--min-gap-ms", type=int, default=0, help="skip heads arriving sooner")
    parser.add_argument(
        "--error-table",
        type=Path,
        help="optional registered model-error table JSON for conservative quote screening",
    )
    args = parser.parse_args()
    error_table = load_error_table(args.error_table) if args.error_table is not None else None
    error_table_sha256 = (
        sha256_hex(args.error_table.read_bytes()) if args.error_table is not None else None
    )
    chain = CHAINS[args.chain]
    root: Path = args.root
    root.mkdir(parents=True)
    policies = (
        BudgetPolicy("main", args.heads * 4 + MAX_COMPETITION_CHECKS + 10, 0),
        BudgetPolicy("audit", args.heads // AUDIT_EVERY + 4, 100),
    )
    with RpcBudget(root / "original.sqlite3", policies):
        pass
    rows: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    screening_decisions: list[ScreeningDecision] = []
    comps: list[dict[str, Any]] = []
    audits: list[dict[str, Any]] = []
    skipped_pools: list[tuple[int, str, str]] = []
    by_id: dict[str, Spec] = {}
    queued_skips = gap_skips = 0
    competition_dropped = 0
    residuals_total = 0
    missed_net: dict[str, int] = {}
    unpriced_anchors: set[str] = set()
    topology_groups = 0
    noncanonical: list[dict[str, object]] = []
    reconnects: list[dict[str, object]] = []
    tracker = HeadSnapshotTracker(chain.chain_id, f"{args.chain}_main")
    fault = None
    q: Queue[tuple[str, Any]] = Queue()
    stop = threading.Event()
    with (
        httpx.Client(timeout=10, trust_env=False, follow_redirects=False, http2=False) as client,
        gzip.open(root / "frames.jsonl.gz", "xt") as frames,
    ):
        main_lane = Lane(root, "main", chain.http, policies, client)
        audit_lane = Lane(root, "audit", chain.audit, policies, client)
        try:
            latest = main_lane.call("eth_getBlockByNumber", ["latest", False])
            if (
                not isinstance(latest, dict)
                or not isinstance(latest.get("hash"), str)
                or re.fullmatch(r"0x[0-9a-fA-F]{64}", latest["hash"]) is None
                or not isinstance(latest.get("number"), str)
                or re.fullmatch(r"0x(?:0|[1-9a-fA-F][0-9a-fA-F]*)", latest["number"]) is None
            ):
                raise RuntimeError("invalid latest block identity")
            specs = (
                robinhood_specs(chain)
                if chain.state_view
                else discover(main_lane, chain, latest["hash"])
            )
            by_id = {s.pool_id: s for s in specs}
            (root / "pools.json").write_bytes(
                canonical_json(
                    {
                        "block": latest["number"],
                        "hash": latest["hash"],
                        "pools": [
                            {
                                **{
                                    key: value
                                    for key, value in s.__dict__.items()
                                    if key != "fee_spec"
                                },
                                "kind": s.kind.value,
                                "v4_key": None,
                                "fee_spec": (
                                    s.fee_spec.model_dump(mode="json") if s.fee_spec else None
                                ),
                            }
                            for s in specs
                        ],
                    }
                )
            )
            print(f"{args.chain}: {len(specs)} pools at {int(latest['number'], 16)}", flush=True)
            thread = threading.Thread(
                target=lambda: _guard(stream, chain.ws, q, stop, frames), daemon=True
            )
            thread.start()
            pending: dict[str, list[dict[str, Any]]] = {}
            due: list[tuple[list[dict[str, Any]], dict[str, Any]]] = []
            max_pending_height = 0
            previous: dict[str, tuple[object, ...]] = {}
            last_processed_ns = 0
            prev_hash = None
            venues = {pool_id: spec.venue for pool_id, spec in by_id.items()}
            while len(rows) < args.heads:
                kind, item = q.get(timeout=60)
                if kind == "error":
                    raise RuntimeError(item)
                if kind == "reconnect":
                    reconnects.append({"after_rows": len(rows), "reason": item})
                    continue
                drained = [item]
                while True:  # newest head wins; count the ones skipped
                    try:
                        kind2, item2 = q.get_nowait()
                    except Empty:
                        break
                    if kind2 == "error":
                        raise RuntimeError(item2)
                    if kind2 == "reconnect":
                        reconnects.append({"after_rows": len(rows), "reason": item2})
                        continue
                    queued_skips += 1
                    drained.append(item2)
                head, received, wall = drained[-1]
                # Children seen in an earlier iteration have had a block to settle receipts.
                for cands, child_head in due:
                    if len(comps) < MAX_COMPETITION_CHECKS:
                        pools = {p for c in cands for p in c["pools"]}
                        comps.append(
                            {
                                "parent": cands[0]["height"],
                                **competition(main_lane, child_head, pools, by_id),
                            }
                        )
                    else:
                        competition_dropped += 1
                due = [
                    (pending.pop(h["parentHash"].lower()), h)
                    for h, _, _ in drained
                    if h["parentHash"].lower() in pending
                ]
                if any(int(h["number"], 16) > max_pending_height + 1 for h, _, _ in drained):
                    pending.clear()
                if received - last_processed_ns < args.min_gap_ms * 1_000_000:
                    gap_skips += 1
                    continue
                last_processed_ns = received
                height = int(head["number"], 16)
                # Some sources announce a head before its state is queryable by hash.
                settle = received + SETTLE_MS.get(args.chain, 0) * 1_000_000
                while (left := settle - time.monotonic_ns()) > 0:
                    time.sleep(left / 1e9)
                exchanges_before = len(main_lane.exchanges)
                try:
                    nodes, price_raw, skipped, coverage = read_state_with_coverage(
                        main_lane, chain, specs, head["hash"], height
                    )
                except NonCanonicalError as exc:
                    # Not queryable by hash after the settle delay. Not retried.
                    noncanonical.append({"height": height, "hash": head["hash"], "error": str(exc)})
                    if len(noncanonical) > max(5, len(rows) // 20):
                        raise RuntimeError("too many replaced heads") from exc
                    continue
                read_done = time.monotonic_ns()
                head_exchanges = main_lane.exchanges[exchanges_before:]
                _identity, superseded = tracker.record_head(
                    head=head,
                    received_unix_ns=wall,
                    request_digests=tuple(req for req, _ in head_exchanges),
                    response_digests=tuple(resp for _, resp in head_exchanges),
                    coverage=coverage,
                )
                for dropped in superseded:
                    superseded_cands = pending.pop(dropped.block_hash, [])
                    tracker.superseded_candidates += len(superseded_cands)
                skipped_pools += [(height, *s) for s in skipped]
                gas_wei = int(head.get("baseFeePerGas", "0x0"), 16) + chain.tip_wei
                keys = {pid: state_key(n) for pid, n in nodes.items()}
                full = len(rows) % FULL_SCAN_EVERY == 0 or set(keys) != set(previous)
                changed = None if full else [pid for pid in keys if keys[pid] != previous[pid]]
                previous = keys
                outcome = scan_outcome(
                    chain,
                    nodes,
                    gas_wei,
                    changed,
                    venues=venues,
                    error_table=error_table,
                )
                scan_done = time.monotonic_ns()
                for c in outcome.candidates:
                    c["height"] = height
                candidates += outcome.candidates
                screening_decisions.extend(outcome.screening_decisions)
                residuals_total += outcome.sizing_residuals
                topology_groups = max(topology_groups, outcome.topology_groups)
                unpriced_anchors.update(outcome.unpriced_anchors)
                for asset, upper in outcome.missed_net_upper_by_asset.items():
                    missed_net[asset] = max(missed_net.get(asset, 0), upper)
                if outcome.candidates:
                    pending[head["hash"].lower()] = outcome.candidates
                    max_pending_height = height
                rows.append(
                    {
                        "height": height,
                        "hash": head["hash"],
                        "continuous": prev_hash is None or head["parentHash"] == prev_hash,
                        "coverage_status": coverage.status.value,
                        "head_after_block_ts_ms": round(wall / 1e6 - head_ts_ms(head), 1),
                        "read_ms": round((read_done - received) / 1e6, 1),
                        "scan_done_ms": round((scan_done - received) / 1e6, 1),
                        "native_scan_ms": round(outcome.elapsed_ns / 1e6, 2),
                        "pools": len(nodes),
                        "cycles": outcome.cycles_evaluated,
                        "positives": len(outcome.candidates),
                        "sizing_residuals": outcome.sizing_residuals,
                        "changed_pools": None if changed is None else len(changed),
                    }
                )
                prev_hash = head["hash"]
                if len(rows) % AUDIT_EVERY == 0:
                    _, audit_raw = audit_lane.multicall(price_calls(chain, specs), head["hash"])
                    audits.append({"height": height, "match": audit_raw == price_raw})
                    if audit_raw != price_raw:
                        raise RuntimeError(f"audit source disagrees at {height}")
                if len(rows) % 50 == 0:
                    print(
                        f"{args.chain}: {len(rows)} heads, {len(candidates)} positives", flush=True
                    )
        except (RuntimeError, ValueError, KeyError, OSError, httpx.HTTPError) as exc:
            fault = f"{type(exc).__name__}: {exc}"
            print("STOP", fault, flush=True)
        finally:
            stop.set()
            main_lane.wire.close()
            audit_lane.wire.close()
    with RpcBudget(root / "original.sqlite3", policies, read_only=True) as budget:
        counts = budget.counts()

    def pct(key: str, p: float) -> float | None:
        v = sorted(r[key] for r in rows)
        return v[min(len(v) - 1, int(len(v) * p))] if v else None

    dispositions = {
        disposition.value: sum(1 for c in candidates if c["disposition"] == disposition.value)
        for disposition in (Disposition.QUOTED, Disposition.UNKNOWN_COST)
    }
    screening_summary = summarize(screening_decisions)
    out = {
        "schema": "oasis.multichain-block-shadow.v1",
        "execution_eligible": False,
        "chain": args.chain,
        "chain_id": chain.chain_id,
        "pools": len(by_id),
        "heads_processed": len(rows),
        "queued_skips": queued_skips,
        "gap_skips": gap_skips,
        "discontinuities": sum(not r["continuous"] for r in rows),
        "noncanonical_heads": noncanonical,
        "reconnects": reconnects,
        "settle_ms": SETTLE_MS.get(args.chain, 0),
        "timing_ms": {
            k: {"p50": pct(k, 0.5), "p90": pct(k, 0.9), "p99": pct(k, 0.99)}
            for k in ("head_after_block_ts_ms", "read_ms", "scan_done_ms", "native_scan_ms")
        },
        "positives": len(candidates),
        "positive_heights": len({c["height"] for c in candidates}),
        "snapshot_chain": tracker.summary(),
        "funnel": {
            "candidates_total": len(candidates),
            "candidates_recorded": min(len(candidates), CANDIDATE_CAP),
            "candidates_dropped_by_cap": max(0, len(candidates) - CANDIDATE_CAP),
            "dispositions": dispositions,
            "verification": Disposition.MODEL_ONLY.value,
            "screening": {
                **screening_summary.model_dump(mode="json"),
                "error_table_sha256": error_table_sha256,
            },
            "sizing_residuals_count": residuals_total,
            "missed_net_upper_by_asset": missed_net,
            "unpriced_anchors": sorted(unpriced_anchors),
            "topology_groups": topology_groups,
            "skipped_pools_total": len(skipped_pools),
            "skipped_pools_dropped_by_cap": max(0, len(skipped_pools) - SKIPPED_POOL_CAP),
            "competition_checks_dropped_by_budget": competition_dropped,
            "expired_state_heads": len(noncanonical),
            "superseded_candidates": tracker.superseded_candidates,
        },
        "candidates": candidates[:CANDIDATE_CAP],
        "competition": comps,
        "audits": audits,
        "skipped_pools": skipped_pools[:SKIPPED_POOL_CAP],
        "rows": rows,
        "fault": fault,
        "ledger": counts,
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
    print(
        json.dumps(
            {
                k: out[k]
                for k in (
                    "chain",
                    "pools",
                    "heads_processed",
                    "positives",
                    "positive_heights",
                    "timing_ms",
                    "fault",
                    "ledger",
                )
            }
        )
    )


def _guard(fn: Callable[..., None], *args: Any) -> None:
    """Run the head stream, reconnecting at most MAX_RECONNECTS times; each one is reported."""
    q, stop = args[1], args[2]
    for attempt in range(MAX_RECONNECTS + 1):
        try:
            fn(*args)
            return
        except Exception as exc:  # noqa: BLE001 - reported; the gap shows as a discontinuity
            reason = f"stream {type(exc).__name__}: {exc}"
            if stop.is_set() or attempt == MAX_RECONNECTS:
                q.put(("error", reason))
                return
            q.put(("reconnect", reason))
            time.sleep(1)
