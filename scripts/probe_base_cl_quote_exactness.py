"""Measure post-fix Base Aerodrome CL (and V3/V2) quote exactness against on-chain Quoters.

Read-only, free public Base RPC only (USD 0). Discovers Base anchor pools with the gated
`multichain_shadow.discover`, reads pinned state with `read_state_with_coverage` (which
queries per-pool `fee()` selector `ddca3f43` for every Aerodrome CL pool and factory
`getFee(pool, false)` `cc56b2c5` for Aerodrome V2), verifies the exact block identity on an
independent free Base RPC, and compares `quote_pool(...)` outputs against the on-chain
canonical Quoter in both swap directions across two test scales.

Every request is reserved on a fresh `RpcBudget` ledger before I/O, wire bytes are retained
gzip-compressed, and the first RPC error or HTTP 429 stops the run immediately. Leaves
`error_bound_pips: null` (`OWNER DECISION`) and `execution_eligible: false`.
"""

import argparse
import gzip
import json
import re
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import httpx
from eth_abi.abi import decode

from oasis_agent.evidence.rpc_validation import rpc_quantity
from oasis_agent.fastpath import multichain_shadow as shadow
from oasis_agent.fastpath.bridge import FastpathCallError
from oasis_agent.fastpath.multicall_universe import (
    MULTICALL3,
    UNIV3_QUOTER_V2,
    _decode_aggregate3_results,
    _encode_aggregate3_calldata,
)
from oasis_agent.fastpath.pool_graph import PoolNode, quote_pool
from oasis_agent.models.common import (
    canonical_json,
    normalize_address,
    normalize_hash32,
    normalize_hex,
    sha256_hex,
)
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from oasis_agent.sniping.venues import AERO_FACTORY, SLIPSTREAM

PROBE_SCHEMA = "oasis.base-cl-quote-exactness.v1"
MIN_INTERVAL_MS = 250
BASE_QUOTER_SOURCES = {
    "drpc": "https://base.drpc.org",
    "official": "https://mainnet.base.org",
    "publicnode": "https://base-rpc.publicnode.com",
}
# Two test scales per token (small ~2-3 USD and medium ~100-300 USD) in exact integer base units
# so quotes cover both zero-tick-crossing and multi-tick-crossing CL swaps.
DEFAULT_TEST_AMOUNTS: dict[str, tuple[int, ...]] = {
    "0x4200000000000000000000000000000000000006": (10**15, 10**17),  # WETH: 0.001, 0.1
    "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913": (2 * 10**6, 200 * 10**6),  # USDC: 2, 200
    "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf": (3_000, 300_000),  # cbBTC: 0.00003, 0.003
    "0xd9aaec86b65d86f6a7b5b1b0c42ffa531710b6ca": (2 * 10**6, 200 * 10**6),  # USDbC: 2, 200
}
SLIPSTREAM_FACTORY = "0x5e7bb104d84c7cb9b682aac2f3d509f5f406809a"
SLIPSTREAM_QUOTER = SLIPSTREAM[SLIPSTREAM_FACTORY][0]


class RpcLane(Protocol):
    def call(self, method: str, params: list[object]) -> object: ...
    def multicall(
        self, calls: list[tuple[str, bool, bytes]], block_hash: str
    ) -> tuple[Sequence[tuple[bool, bytes]], str]: ...


class ReplayWireLane:
    """Strictly sequential offline replay of a retained `wire-*.jsonl.gz` capture."""

    def __init__(self, path: Path) -> None:
        self._frames: list[tuple[dict[str, Any], object]] = []
        with gzip.open(path, "rt") as handle:
            for line in handle:
                if not line.strip():
                    continue
                row = json.loads(line)
                if row.get("status") != 200 or row.get("response") is None:
                    raise ValueError(f"wire {path} contains non-200 frame {row.get('n')}")
                req = json.loads(row["request"])
                resp = json.loads(row["response"])
                if "error" in resp or "result" not in resp:
                    raise ValueError(f"wire {path} frame {row.get('n')} carries RPC error")
                self._frames.append((req, resp["result"]))
        self._index = 0

    def call(self, method: str, params: list[object]) -> object:
        if self._index >= len(self._frames):
            raise ValueError(f"retained wire exhausted before {method}")
        req, result = self._frames[self._index]
        self._index += 1
        if req.get("method") != method or req.get("params") != params:
            raise ValueError(
                f"wire frame {self._index} mismatch: expected {method}, got {req.get('method')}"
            )
        return result

    def multicall(
        self, calls: list[tuple[str, bool, bytes]], block_hash: str
    ) -> tuple[Sequence[tuple[bool, bytes]], str]:
        pin = {"blockHash": block_hash, "requireCanonical": True}
        raw = self.call(
            "eth_call", [{"to": MULTICALL3, "data": _encode_aggregate3_calldata(calls)}, pin]
        )
        if not isinstance(raw, str) or not re.fullmatch(r"0x(?:[0-9a-fA-F]{2})+", raw):
            raise ValueError("invalid aggregate3 RPC byte string")
        return _decode_aggregate3_results(bytes.fromhex(raw[2:]), len(calls)), raw

    @property
    def consumed_all(self) -> bool:
        return self._index == len(self._frames)


def _delta_pips(delta: int, quote_out: int) -> int:
    if quote_out <= 0:
        return 0
    return delta * 1_000_000 // quote_out


def _quoter_call(
    spec: shadow.Spec,
    token_in: str,
    token_out: str,
    amount_in: int,
    node_fee_pips: int,
) -> tuple[str, str | None, bytes] | None:
    """Return `(target, quoter_address_or_none, calldata)` for one hop, or None if unsupported."""
    if spec.venue == "aerodrome_cl":
        if type(spec.spacing) is not int or not 0 < spec.spacing < 2**23:
            raise ValueError("invalid Aerodrome tick spacing")
        abi = "(address,address,uint256,int24,uint160)"
        data = shadow.sel(
            f"quoteExactInputSingle({abi})",
            [abi],
            [(token_in, token_out, amount_in, spec.spacing, 0)],
        )
        return SLIPSTREAM_QUOTER, SLIPSTREAM_QUOTER, data
    if spec.venue == "uniswap_v3":
        abi = "(address,address,uint256,uint24,uint160)"
        data = shadow.sel(
            f"quoteExactInputSingle({abi})",
            [abi],
            [(token_in, token_out, amount_in, node_fee_pips, 0)],
        )
        return UNIV3_QUOTER_V2, UNIV3_QUOTER_V2, data
    if spec.venue == "aerodrome_v2":
        data = shadow.sel(
            "getAmountOut(uint256,address)", ["uint256", "address"], (amount_in, token_in)
        )
        return spec.pool_id, None, data
    return None


def _decode_quoter_reply(venue: str, raw: bytes) -> tuple[int, int | None, int | None, str | None]:
    """Decode `(amount_out, ticks_crossed, quoter_gas, sqrt_after)` from one quoter reply."""
    if venue in ("aerodrome_cl", "uniswap_v3"):
        if len(raw) != 128:
            raise ValueError(f"{venue} quoter returned {len(raw)} bytes, expected 128")
        out, sqrt_after, crossed, gas = decode(["uint256", "uint160", "uint32", "uint256"], raw)
        return int(out), int(crossed), int(gas), str(sqrt_after)
    if venue == "aerodrome_v2":
        if len(raw) != 32:
            raise ValueError(f"aerodrome_v2 getAmountOut returned {len(raw)} bytes, expected 32")
        (out,) = decode(["uint256"], raw)
        return int(out), None, None, None
    raise ValueError(f"unsupported venue for quoter decoding: {venue}")


def _factory_for_spec(chain: shadow.Chain, spec: shadow.Spec) -> str:
    if spec.venue == "aerodrome_cl":
        return SLIPSTREAM_FACTORY
    if spec.venue == "aerodrome_v2":
        return AERO_FACTORY
    for factory, _tiers, venue in chain.v3:
        if venue == spec.venue:
            return factory.lower()
    for factory, _fee, venue in (*chain.v2, *chain.velo_v2):
        if venue == spec.venue:
            return factory.lower()
    raise ValueError(f"unknown factory for venue {spec.venue}")


def run_probe(
    *,
    main_lane: RpcLane,
    quoter_lane: RpcLane,
    main_source: str,
    quoter_source: str,
    venues_filter: frozenset[str] = frozenset({"aerodrome_cl", "uniswap_v3", "aerodrome_v2"}),
    max_pools_per_venue: int = 12,
    test_amounts: dict[str, tuple[int, ...]] | None = None,
) -> dict[str, Any]:
    """Run one pinned-block Base quote-exactness comparison across active discovered pools."""
    chain = shadow.CHAINS["base"]
    amounts_by_token = DEFAULT_TEST_AMOUNTS if test_amounts is None else test_amounts

    if rpc_quantity(main_lane.call("eth_chainId", [])) != chain.chain_id:
        raise ValueError("main RPC chain_id mismatch")
    if rpc_quantity(quoter_lane.call("eth_chainId", [])) != chain.chain_id:
        raise ValueError("quoter RPC chain_id mismatch")

    head = main_lane.call("eth_getBlockByNumber", ["latest", False])
    if not isinstance(head, dict):
        raise ValueError("main RPC did not return latest block header")
    block_hash = normalize_hash32(head["hash"])
    parent_hash = normalize_hash32(head["parentHash"])
    state_root = normalize_hash32(head["stateRoot"])
    block_number = rpc_quantity(head["number"])
    base_fee_wei = rpc_quantity(head.get("baseFeePerGas", "0x0"))

    # Confirm the exact same canonical block hash on the independent quoter provider.
    quoter_head = quoter_lane.call("eth_getBlockByHash", [block_hash, False])
    if (
        not isinstance(quoter_head, dict)
        or normalize_hash32(quoter_head["hash"]) != block_hash
        or rpc_quantity(quoter_head["number"]) != block_number
    ):
        raise ValueError("quoter RPC disagreed on pinned block identity")

    specs = shadow.discover(main_lane, chain, block_hash)  # type: ignore[arg-type]
    nodes, _price_raw, skipped, coverage = shadow.read_state_with_coverage(
        main_lane,  # type: ignore[arg-type]
        chain,
        specs,
        block_hash,
        block_number,
    )

    fee_selector = shadow.sel("fee()")[:4].hex()
    get_fee_selector = shadow.sel("getFee(address,bool)")[:4].hex()
    cl_specs = [s for s in specs if s.venue == "aerodrome_cl"]
    v2_aero_specs = [s for s in specs if s.venue == "aerodrome_v2"]

    selected: list[shadow.Spec] = []
    per_venue_count: Counter[str] = Counter()
    for spec in specs:
        if spec.venue not in venues_filter or spec.pool_id not in nodes:
            continue
        if per_venue_count[spec.venue] >= max_pools_per_venue:
            continue
        per_venue_count[spec.venue] += 1
        selected.append(spec)

    # Verify independent runtime code identity for selected pools and quoters at the same pin.
    pin = {"blockHash": block_hash, "requireCanonical": True}
    quoter_addrs: set[str] = set()
    for spec in selected:
        if spec.venue == "aerodrome_cl":
            quoter_addrs.add(SLIPSTREAM_QUOTER)
        elif spec.venue == "uniswap_v3":
            quoter_addrs.add(UNIV3_QUOTER_V2)

    runtime_sha256: dict[str, str] = {}
    for address in sorted({s.pool_id for s in selected} | quoter_addrs):
        code_hex = quoter_lane.call("eth_getCode", [address, pin])
        if not isinstance(code_hex, str):
            raise ValueError(f"missing code response at {address}")
        code_bytes = bytes.fromhex(normalize_hex(code_hex)[2:])
        if not code_bytes:
            raise ValueError(f"empty code at {address}")
        runtime_sha256[address] = sha256_hex(code_bytes)

    # Independently confirm per-pool fee() on Aerodrome CL pools from the quoter provider.
    cl_selected = [s for s in selected if s.venue == "aerodrome_cl"]
    if cl_selected:
        fee_checks = [(s.pool_id, False, shadow.sel("fee()")) for s in cl_selected]
        fee_replies, _ = quoter_lane.multicall(fee_checks, block_hash)
        for spec, (ok, raw) in zip(cl_selected, fee_replies, strict=True):
            if not ok or len(raw) != 32:
                raise ValueError(f"quoter source fee() read failed for {spec.pool_id}")
            (quoter_fee,) = decode(["uint24"], raw)
            if int(quoter_fee) != nodes[spec.pool_id].fee_pips:
                raise ValueError(f"two-source fee() mismatch on {spec.pool_id}")

    # Build batched Multicall quote requests for every selected pool x direction x test amount.
    planned_quotes: list[tuple[shadow.Spec, PoolNode, str, str, int, str | None]] = []
    multicall_entries: list[tuple[str, bool, bytes]] = []
    for spec in selected:
        node = nodes[spec.pool_id]
        for token_in, token_out in ((spec.token0, spec.token1), (spec.token1, spec.token0)):
            for amount_in in amounts_by_token.get(token_in, ()):
                built = _quoter_call(spec, token_in, token_out, amount_in, node.fee_pips)
                if built is None:
                    continue
                target, quoter_addr, calldata = built
                planned_quotes.append((spec, node, token_in, token_out, amount_in, quoter_addr))
                multicall_entries.append((target, True, calldata))

    replies, _ = (
        quoter_lane.multicall(multicall_entries, block_hash) if multicall_entries else ([], "")
    )

    rows: list[dict[str, Any]] = []
    venue_stats: dict[str, dict[str, int]] = {}
    for (spec, node, token_in, token_out, amount_in, quoter_addr), (ok, raw) in zip(
        planned_quotes, replies, strict=True
    ):
        stats = venue_stats.setdefault(
            spec.venue,
            {
                "observations": 0,
                "exact": 0,
                "max_abs_delta_pips": 0,
                "quoter_reverted": 0,
                "model_failed": 0,
                "ticks_crossed_observations": 0,
                "ticks_crossed_exact": 0,
            },
        )
        try:
            model_out: int | None = quote_pool(node, token_in, amount_in).amount_out
            model_err: str | None = None
        except (RuntimeError, ValueError, FastpathCallError) as exc:
            model_out = None
            model_err = str(exc)

        if not ok:
            stats["quoter_reverted"] += 1
            rows.append(
                {
                    "evidence": "quoter",
                    "chain_id": chain.chain_id,
                    "block_number": block_number,
                    "block_hash": block_hash,
                    "pool": spec.pool_id,
                    "factory": _factory_for_spec(chain, spec),
                    "venue": spec.venue,
                    "quoter": quoter_addr,
                    "fee_pips": node.fee_pips,
                    "tick_spacing": spec.spacing,
                    "token_in": normalize_address(token_in),
                    "token_out": normalize_address(token_out),
                    "amount_in": str(amount_in),
                    "model_amount_out": None if model_out is None else str(model_out),
                    "model_error": model_err,
                    "quote_amount_out": None,
                    "outcome": "quoter_reverted",
                    "revert_hex": "0x" + raw.hex()[:128],
                    "delta": None,
                    "delta_pips": None,
                    "exact": False,
                    "ticks_crossed": None,
                    "runtime_sha256": runtime_sha256[spec.pool_id],
                    "execution_eligible": False,
                }
            )
            continue

        quote_out, ticks_crossed, quoter_gas, sqrt_after = _decode_quoter_reply(spec.venue, raw)
        if model_out is None:
            stats["model_failed"] += 1
            rows.append(
                {
                    "evidence": "quoter",
                    "chain_id": chain.chain_id,
                    "block_number": block_number,
                    "block_hash": block_hash,
                    "pool": spec.pool_id,
                    "factory": _factory_for_spec(chain, spec),
                    "venue": spec.venue,
                    "quoter": quoter_addr,
                    "fee_pips": node.fee_pips,
                    "tick_spacing": spec.spacing,
                    "token_in": normalize_address(token_in),
                    "token_out": normalize_address(token_out),
                    "amount_in": str(amount_in),
                    "model_amount_out": None,
                    "model_error": model_err,
                    "quote_amount_out": str(quote_out),
                    "outcome": "model_failed",
                    "delta": None,
                    "delta_pips": None,
                    "exact": False,
                    "ticks_crossed": ticks_crossed,
                    "quoter_gas": quoter_gas,
                    "sqrt_price_after_x96": sqrt_after,
                    "runtime_sha256": runtime_sha256[spec.pool_id],
                    "execution_eligible": False,
                }
            )
            continue

        delta = quote_out - model_out
        delta_pips = _delta_pips(delta, quote_out)
        is_exact = delta == 0
        stats["observations"] += 1
        stats["exact"] += int(is_exact)
        stats["max_abs_delta_pips"] = max(stats["max_abs_delta_pips"], abs(delta_pips))
        if ticks_crossed is not None and ticks_crossed > 0:
            stats["ticks_crossed_observations"] += 1
            stats["ticks_crossed_exact"] += int(is_exact)
        rows.append(
            {
                "evidence": "quoter",
                "chain_id": chain.chain_id,
                "block_number": block_number,
                "block_hash": block_hash,
                "pool": spec.pool_id,
                "factory": _factory_for_spec(chain, spec),
                "venue": spec.venue,
                "quoter": quoter_addr,
                "fee_pips": node.fee_pips,
                "tick_spacing": spec.spacing,
                "token_in": normalize_address(token_in),
                "token_out": normalize_address(token_out),
                "amount_in": str(amount_in),
                "model_amount_out": str(model_out),
                "quote_amount_out": str(quote_out),
                "outcome": "compared",
                "delta": str(delta),
                "delta_pips": delta_pips,
                "exact": is_exact,
                "ticks_crossed": ticks_crossed,
                "quoter_gas": quoter_gas,
                "sqrt_price_after_x96": sqrt_after,
                "runtime_sha256": runtime_sha256[spec.pool_id],
                "execution_eligible": False,
            }
        )

    classes = {
        venue: {
            "venue": venue,
            **stats,
            "error_bound_pips": None,
            "error_bound_status": "OWNER DECISION - not registered",
            "status": "research_filter_only",
        }
        for venue, stats in sorted(venue_stats.items())
    }

    report: dict[str, Any] = {
        "schema": PROBE_SCHEMA,
        "execution_eligible": False,
        "edge_claim": "not_supported",
        "chain": "base",
        "chain_id": chain.chain_id,
        "usd": 0,
        "main_source": main_source,
        "quoter_source": quoter_source,
        "retrieved_utc": datetime.now(UTC).isoformat(),
        "block": {
            "number": block_number,
            "hash": block_hash,
            "parent_hash": parent_hash,
            "state_root": state_root,
            "base_fee_wei": str(base_fee_wei),
            "two_source_confirmed": True,
        },
        "discovery": {
            "discovered_pools": len(specs),
            "active_nodes": len(nodes),
            "skipped_pools": len(skipped),
            "selected_pools": len(selected),
            "discovered_by_venue": dict(sorted(Counter(s.venue for s in specs).items())),
            "selected_by_venue": dict(sorted(per_venue_count.items())),
        },
        "fee_reads": {
            "per_pool_fee_selector": fee_selector,
            "aerodrome_cl_fee_calls_issued": len(cl_specs),
            "aerodrome_cl_two_source_fee_confirmed": len(cl_selected),
            "factory_get_fee_selector": get_fee_selector,
            "aerodrome_v2_fee_calls_issued": len(v2_aero_specs),
        },
        "snapshot_coverage": {
            "status": coverage.status.value,
            "complete": coverage.complete,
            "pages_expected": coverage.pages_expected,
            "pages_read": coverage.pages_read,
            "ticks_expected": coverage.ticks_expected,
            "ticks_read": coverage.ticks_read,
            "fee_read": coverage.fee_read,
            "source_conflict": coverage.source_conflict,
            "note": coverage.note,
        },
        "classes": classes,
        "rows": rows,
        "code_sha256": sha256_hex(Path(__file__).read_bytes()),
    }
    report["report_sha256"] = sha256_hex(canonical_json(report))
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out_dir", type=Path, help="new evidence directory for wire + ledger")
    parser.add_argument(
        "--quoter-source",
        choices=sorted(BASE_QUOTER_SOURCES),
        default="drpc",
        help="independent free Base RPC for canonical Quoter verification",
    )
    parser.add_argument("--max-pools-per-venue", type=int, default=12)
    parser.add_argument(
        "--replay-dir",
        type=Path,
        help="offline replay of an existing retained capture directory (zero RPC calls)",
    )
    parser.add_argument(
        "--fixture-out",
        type=Path,
        help="optional tracked fixture output path (no credentials, canonical JSON)",
    )
    args = parser.parse_args()

    chain = shadow.CHAINS["base"]
    quoter_url = BASE_QUOTER_SOURCES[args.quoter_source]
    policies = (
        BudgetPolicy("main", 16, MIN_INTERVAL_MS),
        BudgetPolicy("quoter", 64, MIN_INTERVAL_MS),
    )

    if args.replay_dir is not None:
        capture_dir = args.replay_dir
        main_replay = ReplayWireLane(capture_dir / "wire-main.jsonl.gz")
        quoter_replay = ReplayWireLane(capture_dir / "wire-quoter.jsonl.gz")
        report = run_probe(
            main_lane=main_replay,
            quoter_lane=quoter_replay,
            main_source=chain.http,
            quoter_source=quoter_url,
            max_pools_per_venue=args.max_pools_per_venue,
        )
        if not main_replay.consumed_all or not quoter_replay.consumed_all:
            raise SystemExit("offline wire replay did not consume every retained frame")
        ledger_path = capture_dir / "original.sqlite3"
        out_dir = capture_dir
    else:
        if args.out_dir.exists():
            raise SystemExit(f"evidence directory already exists: {args.out_dir}")
        args.out_dir.mkdir(parents=True)
        ledger_path = args.out_dir / "original.sqlite3"
        with RpcBudget(ledger_path, policies):
            pass
        with httpx.Client(
            timeout=20, trust_env=False, follow_redirects=False, http2=False
        ) as client:
            main_lane = shadow.Lane(args.out_dir, "main", chain.http, policies, client)
            quoter_lane = shadow.Lane(args.out_dir, "quoter", quoter_url, policies, client)
            try:
                report = run_probe(
                    main_lane=main_lane,
                    quoter_lane=quoter_lane,
                    main_source=chain.http,
                    quoter_source=quoter_url,
                    max_pools_per_venue=args.max_pools_per_venue,
                )
            finally:
                main_lane.wire.close()
                quoter_lane.wire.close()
        out_dir = args.out_dir

    with RpcBudget(ledger_path, policies, read_only=True) as budget:
        counts = budget.counts()
    report["ledger"] = counts
    report["wire_sha256"] = {
        "main": sha256_hex((out_dir / "wire-main.jsonl.gz").read_bytes()),
        "quoter": sha256_hex((out_dir / "wire-quoter.jsonl.gz").read_bytes()),
    }
    report.pop("report_sha256", None)
    report["report_sha256"] = sha256_hex(canonical_json(report))

    encoded = canonical_json(report) + b"\n"
    (out_dir / "report.json").write_bytes(encoded)
    if args.fixture_out is not None:
        args.fixture_out.write_bytes(encoded)

    print(
        json.dumps(
            {
                "block_number": report["block"]["number"],
                "block_hash": report["block"]["hash"],
                "classes": report["classes"],
                "fee_reads": report["fee_reads"],
                "ledger": counts,
                "report_sha256": report["report_sha256"],
                "execution_eligible": report["execution_eligible"],
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
