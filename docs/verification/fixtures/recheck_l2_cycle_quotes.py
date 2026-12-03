"""Requote a bounded shortlist of Base or Arbitrum cycles on free public RPC.

Carry each hop's canonical quote into the next at the retained end-of-block hash.
Record integer amounts, live pool fees, and differences from the scanner. A quote
excludes transfer behavior, full transaction fees, and inclusion. No keys or writes.
"""

from __future__ import annotations

import argparse
import gzip
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx
from eth_abi.abi import decode
from eth_abi.exceptions import DecodingError
from run_multichain_block_shadow import CHAINS, Lane, sel, word_addr

from oasis_agent.evidence.rpc_validation import rpc_quantity
from oasis_agent.fastpath.multicall_universe import UNIV3_QUOTER_V2
from oasis_agent.models.common import (
    canonical_json,
    normalize_address,
    normalize_hash32,
    normalize_hex,
    sha256_hex,
)
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from oasis_agent.sniping.venues import AERO_FACTORY, SLIPSTREAM

MAX_ROWS = 20
MIN_INTERVAL_MS = 250
ARBITRUM_QUOTER_V2 = "0x61ffe014ba17989e743c5f6cb21bf9697530b21e"
UNISWAP_V2_ROUTER02 = "0x4752ba5dbc23f44d87826276bf6fd6b1c372ad24"
DRPC = {"base": "https://base.drpc.org", "arbitrum": "https://arbitrum.drpc.org"}
OFFICIAL = {"base": "https://mainnet.base.org", "arbitrum": "https://arb1.arbitrum.io/rpc"}


@dataclass(frozen=True)
class Venue:
    factory: str
    quoter: str | None
    pool_key_type: str | None  # None is standard V2 getPair with no fee/spacing argument.


def supported_venues(chain: str) -> dict[str, Venue]:
    cfg = CHAINS[chain]
    uni_quoter = UNIV3_QUOTER_V2 if chain == "base" else ARBITRUM_QUOTER_V2
    venues = {
        name: Venue(factory, uni_quoter, "uint24")
        for factory, _, name in cfg.v3
        if name == "uniswap_v3"
    }
    for factory, _, name in cfg.v2:
        if name == "uniswap_v2":
            venues[name] = Venue(factory, UNISWAP_V2_ROUTER02, None)
    if chain == "base":
        for factory, _, name in cfg.aero_cl:
            venues[name] = Venue(factory, SLIPSTREAM[factory][0], "int24")
        venues["aerodrome_v2"] = Venue(AERO_FACTORY, None, "bool")
    return venues


def rpc_bytes(value: str) -> bytes:
    return bytes.fromhex(normalize_hex(value)[2:])


def uint_amount(value: object) -> int:
    if type(value) is int:
        amount = value
    elif isinstance(value, str) and value.isascii() and value.isdecimal():
        amount = int(value)
    else:
        raise ValueError("amount must be an integer in token base units")
    if not 0 <= amount < 2**256:
        raise ValueError("amount does not fit uint256")
    return amount


def pin_candidates(rows: list[dict], path: Path) -> dict[int, set[str]]:
    needed = {row["best_height"] for row in rows}
    pins: dict[int, set[str]] = {height: set() for height in needed}
    if needed:
        with gzip.open(path, "rt") as heads:
            for line in heads:
                if not line.strip():
                    continue
                head = json.loads(line)["params"]["result"]
                height = rpc_quantity(head["number"])
                if height in needed:
                    pins[height].add(normalize_hash32(head["hash"]))
    return pins


def scalar(abi_type: str, raw: bytes):
    if len(raw) != 32:
        raise ValueError(f"{abi_type} result must be exactly one ABI word")
    return decode([abi_type], raw)[0]


def read_words(lane: Lane, requests: list[tuple[str, bytes]], block_hash: str) -> list[bytes]:
    replies, _ = lane.multicall([(to, True, data) for to, data in requests], block_hash)
    words = []
    for (to, data), (ok, raw) in zip(requests, replies, strict=True):
        if not ok:
            raise ValueError(f"pool or quoter identity check failed: {to} 0x{data[:4].hex()}")
        words.append(raw)
    return words


def recheck(lane: Lane, row: dict, venues: dict[str, Venue], chain, result: dict) -> None:
    pools = [normalize_address(pool) for pool in row["pools"]]
    tokens = [normalize_address(token) for token in row["token_in"]]
    if not 2 <= len(pools) <= 3 or len(set(pools)) != len(pools):
        raise ValueError("cycle must have two or three distinct pools")
    if len(tokens) != len(pools) or tokens[0] != normalize_address(row["anchor"]):
        raise ValueError("cycle token path differs from its anchor")
    token_pairs = list(zip(tokens, tokens[1:] + tokens[:1], strict=True))
    policies = [venues[name] for name in row["venues"]]
    legs = list(zip(pools, token_pairs, policies, row["kinds"], strict=True))
    expected_out = row.get("best_amount_out")
    expected_hops = row.get("best_hop_outputs")
    if expected_hops is not None and len(expected_hops) != len(pools):
        raise ValueError("local quote hop count differs from cycle")
    first_amount = uint_amount(row["best_amount_in"])
    if first_amount == 0:
        raise ValueError("cycle input is zero")

    block_hash = result["block_hash"]
    pin = {"blockHash": block_hash, "requireCanonical": True}
    block = lane.call("eth_getBlockByHash", [block_hash, False])
    if (
        not isinstance(block, dict)
        or normalize_hash32(block["hash"]) != block_hash
        or rpc_quantity(block["number"]) != row["best_height"]
    ):
        raise ValueError("provider did not confirm the retained block identity")
    result["block_base_fee_wei"] = str(rpc_quantity(block["baseFeePerGas"]))

    assets = sorted(set(tokens))
    requests = [(token, sel("decimals()")) for token in assets]
    for pool, (token_in, token_out), venue, kind in legs:
        if token_in == token_out or (kind == "V2") != (venue.pool_key_type in (None, "bool")):
            raise ValueError("cycle kind or direction differs from the venue")
        discriminator = {"bool": "stable()", "int24": "tickSpacing()", "uint24": "fee()"}
        requests.extend((pool, sel(method)) for method in ("factory()", "token0()", "token1()"))
        if venue.pool_key_type is not None:
            requests.append((pool, sel(discriminator[venue.pool_key_type])))
        if venue.quoter:
            requests.append((venue.quoter, sel("factory()")))
        if venue.pool_key_type == "int24":
            requests.append((pool, sel("fee()")))
    values = iter(read_words(lane, requests, block_hash))
    decimals = {token: scalar("uint8", next(values)) for token in assets}
    if any(decimals[token] != chain.tokens.get(token, decimals[token]) for token in assets):
        raise ValueError("pinned token decimals differ from chain configuration")
    result["token_decimals"] = decimals

    amount = first_amount
    factory_queries = []
    for pool, (token_in, token_out), venue, _ in legs:
        factory, token0, token1 = (word_addr(next(values)) for _ in range(3))
        if factory != venue.factory or (token0, token1) != tuple(sorted((token_in, token_out))):
            raise ValueError(f"pinned pool identity differs: {pool}")
        arg_type = venue.pool_key_type
        key = scalar(arg_type, next(values)) if arg_type is not None else None
        if venue.quoter and word_addr(next(values)) != factory:
            raise ValueError(f"pinned quoter factory differs: {venue.quoter}")
        fee_pips = 3000 if arg_type is None else key
        if arg_type == "int24":
            fee_pips = scalar("uint24", next(values))
            if key <= 0:
                raise ValueError(f"nonpositive tick spacing: {pool}")
        if arg_type == "bool" and key:
            raise ValueError(f"stable curve is outside this scan: {pool}")
        factory_queries.append(
            (
                factory,
                sel("getPair(address,address)", ["address", "address"], (token0, token1))
                if arg_type is None
                else sel(
                    f"getPool(address,address,{arg_type})",
                    ["address", "address", arg_type],
                    (token0, token1, key),
                ),
            )
        )
        hop = {
            "pool": pool,
            "factory": factory,
            "quoter": venue.quoter,
            "token_in": token_in,
            "token_out": token_out,
            "tick_spacing": key if arg_type == "int24" else None,
            "fee_pips": fee_pips if venue.quoter else None,
        }
        if not venue.quoter:
            factory_queries.append(
                (factory, sel("getFee(address,bool)", ["address", "bool"], (pool, False)))
            )
        result["hops"].append(hop)

    lookups = iter(read_words(lane, factory_queries, block_hash))
    for hop in result["hops"]:
        if word_addr(next(lookups)) != hop["pool"]:
            raise ValueError(f"factory lookup differs from the candidate: {hop['pool']}")
        if not hop["quoter"]:
            hop["fee_pips"] = scalar("uint256", next(lookups)) * 100
        if not 0 <= hop["fee_pips"] < 1_000_000:
            raise ValueError(f"invalid pinned swap fee: {hop['pool']}")

    code_digests = {}
    for address in sorted(set(pools) | {venue.quoter for venue in policies if venue.quoter}):
        code = rpc_bytes(lane.call("eth_getCode", [address, pin]))
        if not code:
            raise ValueError(f"contract has no code at pin: {address}")
        code_digests[address] = sha256_hex(code)
    result["runtime_sha256"] = code_digests

    for index, (hop, venue) in enumerate(zip(result["hops"], policies, strict=True)):
        hop["amount_in"] = str(amount)
        if venue.pool_key_type is None:
            data = sel(
                "getAmountsOut(uint256,address[])",
                ["uint256", "address[]"],
                (amount, [hop["token_in"], hop["token_out"]]),
            )
            target = venue.quoter
        elif venue.quoter:
            arg_type = venue.pool_key_type
            abi = f"(address,address,uint256,{arg_type},uint160)"
            key = hop["tick_spacing"] if arg_type == "int24" else hop["fee_pips"]
            data = sel(
                f"quoteExactInputSingle({abi})",
                [abi],
                [(hop["token_in"], hop["token_out"], amount, key, 0)],
            )
            target = venue.quoter
        else:
            data = sel(
                "getAmountOut(uint256,address)", ["uint256", "address"], (amount, hop["token_in"])
            )
            target = hop["pool"]
        ((ok, raw),), _ = lane.multicall([(target, True, data)], block_hash)
        if not ok:
            hop["revert_data"] = "0x" + raw.hex()
            result["outcome"] = "quote_reverted"
            return
        if venue.pool_key_type is None:
            if len(raw) != 128:
                raise ValueError("V2 Router02 must return two amounts")
            (amounts,) = decode(["uint256[]"], raw)
            if len(amounts) != 2 or amounts[0] != amount:
                raise ValueError("V2 Router02 result disagrees with the quoted input")
            amount = amounts[1]
        elif venue.quoter:
            if len(raw) != 128:
                raise ValueError("QuoterV2 result must contain exactly four ABI words")
            amount, sqrt, crossed, gas = decode(["uint256", "uint160", "uint32", "uint256"], raw)
            hop.update(sqrt_price_after_x96=str(sqrt), ticks_crossed=crossed, quoter_gas=gas)
        else:
            amount = scalar("uint256", raw)
        hop["amount_out"] = str(amount)
        if expected_hops is not None:
            hop["model_amount_out"] = str(uint_amount(expected_hops[index]))
            hop["quote_minus_model"] = str(amount - int(hop["model_amount_out"]))
        if amount == 0 and index + 1 < len(legs):
            result["outcome"] = "zero_intermediate_output"
            return
    result.update(outcome="quoted", amount_out=str(amount), gross=str(amount - first_amount))
    if expected_out is not None:
        result["quote_minus_model"] = str(amount - uint_amount(expected_out))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("summary", type=Path, help="long-tail scanner summary.json")
    parser.add_argument("root", type=Path, help="new evidence directory")
    parser.add_argument("--top", type=int, choices=range(1, MAX_ROWS + 1), default=15)
    parser.add_argument(
        "--source", choices=("publicnode", "drpc", "official"), default="publicnode"
    )
    args = parser.parse_args()

    summary_bytes = args.summary.read_bytes()
    summary = json.loads(summary_bytes)
    name = summary["chain"]
    if name not in DRPC:
        parser.error("expected a Base or Arbitrum scanner summary")
    chain = CHAINS[name]
    url = {"publicnode": chain.http, "drpc": DRPC[name], "official": OFFICIAL[name]}[args.source]
    venues = supported_venues(name)
    rows = summary["cycle_table"][: args.top]
    heads_path = args.summary.with_name("heads.jsonl.gz")
    pins = pin_candidates(rows, heads_path)
    plan = {
        "schema": "oasis.l2-cycle-quotes.v1",
        "chain": name,
        "chain_id": chain.chain_id,
        "source": url,
        "input_sha256": sha256_hex(summary_bytes),
        "heads_sha256": sha256_hex(heads_path.read_bytes()) if rows else None,
        "code_sha256": sha256_hex(Path(__file__).read_bytes()),
        "usd": 0,
        "max_requests": 1 + 12 * len(rows),
        "request_interval_ms": MIN_INTERVAL_MS,
        "started_utc": datetime.now(UTC).isoformat(),
        "checked_rows": len(rows),
    }
    args.root.mkdir(parents=True)
    (args.root / "plan.json").write_bytes(canonical_json(plan))
    policies = (BudgetPolicy(args.source, plan["max_requests"], MIN_INTERVAL_MS),)
    ledger = args.root / "original.sqlite3"
    with RpcBudget(ledger, policies):
        pass

    results = []
    fault = None
    with httpx.Client(timeout=15, trust_env=False, follow_redirects=False) as client:
        lane = Lane(args.root, args.source, url, policies, client)
        try:
            for rank, row in enumerate(rows, 1):
                result = {
                    "rank": rank,
                    "block_number": row["best_height"],
                    "anchor": row["anchor"],
                    "amount_in": row["best_amount_in"],
                    "model_amount_out": row.get("best_amount_out"),
                    "model_net_usd": row.get("best_net_usd"),
                    "venues": row["venues"],
                    "hops": [],
                    "outcome": "incomplete",
                }
                results.append(result)
                unsupported = sorted(set(row["venues"] or ()) - venues.keys())
                hashes = pins[row["best_height"]]
                if unsupported or not row["venues"]:
                    result.update(outcome="unsupported_venue", unsupported_venues=unsupported)
                    continue
                recorded_hash = row.get("best_block_hash")
                if recorded_hash:
                    recorded_hash = normalize_hash32(recorded_hash)
                    hashes = hashes & {recorded_hash}
                if len(hashes) != 1:
                    result.update(
                        outcome="missing_or_ambiguous_pin", retained_hashes=sorted(hashes)
                    )
                    continue
                if lane.count == 0 and rpc_quantity(lane.call("eth_chainId", [])) != chain.chain_id:
                    raise ValueError("RPC chain id differs from the scan")
                result["block_hash"] = next(iter(hashes))
                result["first_request"] = lane.count + 1
                try:
                    recheck(lane, row, venues, chain, result)
                finally:
                    result["last_request"] = lane.count
                    result["retrieved_utc"] = datetime.now(UTC).isoformat()
                print(
                    json.dumps(
                        {
                            k: result.get(k)
                            for k in ("rank", "outcome", "gross", "quote_minus_model")
                        }
                    )
                )
        except (
            RuntimeError,
            ValueError,
            TypeError,
            OverflowError,
            KeyError,
            OSError,
            DecodingError,
            httpx.HTTPError,
        ) as exc:
            fault = f"{type(exc).__name__}: {exc}"
        finally:
            lane.wire.close()

    with RpcBudget(ledger, policies, read_only=True) as budget:
        counts = budget.counts()
    report = plan | {
        "results": results,
        "ledger": counts,
        "fault": fault,
        "finished_utc": datetime.now(UTC).isoformat(),
    }
    (args.root / "quote.json").write_bytes(canonical_json(report))
    if fault:
        raise SystemExit(fault)


if __name__ == "__main__":
    main()
