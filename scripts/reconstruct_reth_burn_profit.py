"""Reconstruct per-burn spot profit upper bounds for Rocket Pool rETH burns (read-only).

Observation only: no keys, no signing, no state changes. For a deterministic stratified sample
of burn blocks ``N`` from a retained ``oasis.reth-burn-panel.v1`` panel, one archive
``eth_call`` per block reads the pre-state at block ``N - 1`` through Multicall3
``aggregate3``: the rETH protocol exchange rate and ``token0``/``token1``/``fee``/``slot0``/
``liquidity`` of the two Uniswap v3 rETH/WETH pools. Multicall3 ``getBlockNumber()`` must equal
``N - 1`` and every subcall must succeed; ``token0`` must be rETH and ``token1`` WETH.

Economics (strict integers, wei; profit floored, cost ceiled):

- ``effective_cost_wad`` = ceil(spot WETH per rETH * 1e6 / (1e6 - fee_pips)) from the exact
  ``sqrtPriceX96``; the best pool is the lowest effective cost with nonzero liquidity.
- ``buy_cost_wei`` = ceil(reth_wei * effective_cost_wad / 1e18). Price impact is ignored, so the
  cost is understated and ``gross_spread_upper_wei`` = eth_wei - buy_cost_wei is an upper bound.
  For inventory burners the same figure is the replacement-at-spot opportunity cost.
- With a sampled receipt, ``net_before_bribe_upper_wei`` = gross - gas_used * effective price
  (minus the traced ``block.coinbase`` transfer when the panel's trace probe covered the tx).

Every JSON-RPC request is reserved on a fresh original SQLite ``RpcBudget`` ledger before I/O and
never refunded. The first HTTP non-200, HTTP 429, JSON-RPC error, transport failure, malformed
response, failed subcall, or failed assertion stops the run one-shot and writes a partial
``profit.json`` with ``fault`` set. Raw request and response bytes are retained under ``rpc/``.
"""

import argparse
import json
import re
import sys
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import urlsplit

import httpx
from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode
from eth_abi.exceptions import DecodingError
from eth_hash.auto import keccak

from oasis_agent.fastpath.burn_competition import (
    BASE_FEE_BAND_LABELS,
    BPS_SCALE,
    RETH_TOKEN,
    SIZE_BUCKET_LABELS,
    WETH,
    BurnerClass,
    BurnPanel,
    BurnRecord,
    ReceiptRecord,
    assign_base_fee_band,
    assign_size_bucket,
    classify_burners,
    load_burn_panel,
    nearest_rank,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget

SCHEMA = "oasis.reth-burn-profit.v1"
RESUME_SCHEMA = "oasis.reth-burn-profit-resume.v1"
CHAIN_ID = 1
DEFAULT_RPC_URL = "https://eth.drpc.org"
SOURCE_ALIAS = "drpc"
MULTICALL3 = "0xca11bde05977b3631167028862be2a173976ca11"
# (pool address, expected fee in pips); token0 must be rETH and token1 WETH.
POOLS: tuple[tuple[str, int], ...] = (
    ("0x553e9c493678d8606d6a5ba284643db2110df823", 100),
    ("0xa4e0faa58465a2d369aa21b3e42d43374c6f9613", 500),
)
WAD = 10**18
FEE_DENOMINATOR = 1_000_000
Q192 = 1 << 192
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
LEDGER_NAME = "original.sqlite3"
PROFIT_NAME = "profit.json"
ALLOWED_METHODS = frozenset({"eth_chainId", "eth_call"})
COST_BASIS_BUY = "spot_upper_bound"
COST_BASIS_INVENTORY = "spot_upper_bound_replacement_opportunity_cost"

HttpPost = Callable[[str, bytes], tuple[int, bytes]]


def _selector(signature: str) -> bytes:
    return keccak(signature.encode())[:4]


SEL_AGGREGATE3 = _selector("aggregate3((address,bool,bytes)[])")
SEL_GET_BLOCK_NUMBER = _selector("getBlockNumber()")
SEL_GET_BLOCK_HASH = _selector("getBlockHash(uint256)")
SEL_GET_EXCHANGE_RATE = _selector("getExchangeRate()")
SEL_TOKEN0 = _selector("token0()")
SEL_TOKEN1 = _selector("token1()")
SEL_FEE = _selector("fee()")
SEL_SLOT0 = _selector("slot0()")
SEL_LIQUIDITY = _selector("liquidity()")
POOL_SUBCALLS = 5
HEADER_SUBCALLS = 3
SUBCALLS_PER_BLOCK = HEADER_SUBCALLS + POOL_SUBCALLS * len(POOLS)

_HEX_DATA = re.compile(r"0x(?:[0-9a-fA-F]{2})*")
_METHOD_SAFE = re.compile(r"[A-Za-z_]{1,48}")


class MalformedResponse(ValueError):
    """A provider response failed structural or semantic validation."""


class ReconstructionFault(Exception):
    """One-shot stop condition; carries the ``fault`` fields of ``profit.json``."""

    def __init__(self, stage: str, error_type: str, detail: str) -> None:
        super().__init__(f"{stage}: {error_type}: {detail}")
        self.stage, self.error_type, self.detail = stage, error_type, detail

    def as_dict(self) -> dict[str, str]:
        return {"stage": self.stage, "error_type": self.error_type, "detail": self.detail}


def _malformed(message: str) -> NoReturn:
    raise MalformedResponse(message)


def _ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return -(-numerator // denominator)


# --------------------------------------------------------------------------- strict JSON


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            _malformed("duplicate JSON field")
        result[key] = value
    return result


def _reject_number(_: str) -> NoReturn:
    _malformed("nonstandard or floating-point JSON number")


def _strict_json(raw: bytes) -> object:
    try:
        return json.loads(
            raw,
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_number,
            parse_float=_reject_number,
        )
    except MalformedResponse:
        raise
    except (ValueError, UnicodeDecodeError) as exc:
        raise MalformedResponse(f"invalid JSON: {type(exc).__name__}") from exc


def validate_rpc_url(url: str) -> str:
    """Accept only a plain https URL without credentials, query, or fragment."""
    if not isinstance(url, str) or not url or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ValueError("RPC URL must be a non-empty string without whitespace")
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise ValueError("RPC URL must use https")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError("RPC URL must not contain userinfo")
    if parts.query or "?" in url:
        raise ValueError("RPC URL must not contain a query")
    if parts.fragment or "#" in url:
        raise ValueError("RPC URL must not contain a fragment")
    if not parts.hostname:
        raise ValueError("RPC URL must contain a host")
    _ = parts.port  # raises ValueError on an invalid port
    return url


# --------------------------------------------------------------------------- price math


def spot_rate_wad(sqrt_price_x96: int) -> int:
    """Floor of token1 per token0 (WETH per rETH, both 18 decimals) scaled by 1e18."""
    if type(sqrt_price_x96) is not int or not 0 < sqrt_price_x96 < (1 << 160):
        raise ValueError("sqrtPriceX96 must be a positive uint160")
    return (sqrt_price_x96 * sqrt_price_x96 * WAD) >> 192


def effective_cost_wad(sqrt_price_x96: int, fee_pips: int) -> int:
    """Ceil of the fee-inclusive WETH cost per rETH (1e18 scale), from the exact sqrt price."""
    if type(fee_pips) is not int or not 0 <= fee_pips < FEE_DENOMINATOR:
        raise ValueError("fee_pips must be in 0..999999")
    spot_rate_wad(sqrt_price_x96)  # range check
    return _ceil_div(
        sqrt_price_x96 * sqrt_price_x96 * WAD * FEE_DENOMINATOR,
        Q192 * (FEE_DENOMINATOR - fee_pips),
    )


def buy_cost_wei(reth_wei: int, cost_wad: int) -> int:
    """Ceil of the WETH spent to buy ``reth_wei`` at ``cost_wad`` (price impact ignored)."""
    if type(reth_wei) is not int or reth_wei < 0 or type(cost_wad) is not int or cost_wad <= 0:
        raise ValueError("reth_wei must be >= 0 and cost_wad > 0")
    return _ceil_div(reth_wei * cost_wad, WAD)


def select_best_pool(pools: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """Lowest effective cost among pools with nonzero liquidity; ties keep the earlier pool."""
    best: Mapping[str, Any] | None = None
    for pool in pools:
        if pool["liquidity"] <= 0:
            continue
        if best is None or pool["effective_cost_wad"] < best["effective_cost_wad"]:
            best = pool
    return best


# --------------------------------------------------------------------------- block selection


def _spread(items: Sequence[int], k: int) -> list[int]:
    n = len(items)
    if k <= 0 or n == 0:
        return []
    if k >= n:
        return list(items)
    if k == 1:
        return [items[(n - 1) // 2]]
    return [items[i * (n - 1) // (k - 1)] for i in range(k)]


def select_blocks(panel: BurnPanel, max_blocks: int) -> list[int]:
    """Deterministic stratified sample of unique burn blocks, ascending.

    All blocks holding a sampled receipt come first (evenly spread if they alone exceed the cap);
    the remaining quota is split evenly between tracked-burner blocks and all other burn blocks,
    each spread evenly by block number, with any shortfall in one stratum refilled by the other.
    """
    if type(max_blocks) is not int or max_blocks < 0:
        raise ValueError("max_blocks must be a non-negative integer")
    receipt_txs = {receipt.tx_hash for receipt in panel.receipts}
    all_blocks = {burn.block_number for burn in panel.burns}
    receipt_blocks = sorted({b.block_number for b in panel.burns if b.tx_hash in receipt_txs})
    if len(receipt_blocks) >= max_blocks:
        return sorted(_spread(receipt_blocks, max_blocks))
    chosen = set(receipt_blocks)
    remaining = max_blocks - len(chosen)
    tracked_all = {b.block_number for b in panel.burns if b.burner == panel.tracked_burner}
    tracked = sorted(tracked_all - chosen)
    rest = sorted(all_blocks - tracked_all - chosen)
    k_tracked = min(len(tracked), (remaining + 1) // 2)
    k_rest = min(len(rest), remaining - k_tracked)
    k_tracked = min(len(tracked), remaining - k_rest)
    chosen.update(_spread(tracked, k_tracked))
    chosen.update(_spread(rest, k_rest))
    return sorted(chosen)


# --------------------------------------------------------------------------- multicall codec


def block_subcalls(pre_block: int) -> list[tuple[str, bytes]]:
    """Ordered ``(target, calldata)`` subcalls read at ``pre_block`` (= burn block - 1)."""
    if type(pre_block) is not int or pre_block < 1:
        raise ValueError("pre_block must be a positive integer")
    calls = [
        (MULTICALL3, SEL_GET_BLOCK_NUMBER),
        (MULTICALL3, SEL_GET_BLOCK_HASH + (pre_block - 1).to_bytes(32, "big")),
        (RETH_TOKEN, SEL_GET_EXCHANGE_RATE),
    ]
    for address, _ in POOLS:
        calls.extend(
            (address, selector)
            for selector in (SEL_TOKEN0, SEL_TOKEN1, SEL_FEE, SEL_SLOT0, SEL_LIQUIDITY)
        )
    return calls


def encode_aggregate3(calls: Sequence[tuple[str, bytes]]) -> str:
    """Encode ``aggregate3`` calldata with ``allowFailure = true`` on every subcall."""
    payload = abi_encode(
        ["(address,bool,bytes)[]"], [[(target, True, data) for target, data in calls]]
    )
    return "0x" + (SEL_AGGREGATE3 + payload).hex()


def decode_aggregate3(result: object, expected: int) -> list[bytes]:
    """Strictly decode ``(bool success, bytes returnData)[]``; any failed subcall faults."""
    if not isinstance(result, str) or _HEX_DATA.fullmatch(result) is None:
        _malformed("eth_call result must be 0x-prefixed even-length hex")
    raw = bytes.fromhex(result[2:])
    try:
        (items,) = abi_decode(["(bool,bytes)[]"], raw)
    except (DecodingError, ValueError, OverflowError) as exc:
        raise MalformedResponse(f"aggregate3 return undecodable: {type(exc).__name__}") from exc
    if abi_encode(["(bool,bytes)[]"], [list(items)]) != raw:
        _malformed("aggregate3 return is not canonically encoded")
    if len(items) != expected:
        _malformed(f"aggregate3 returned {len(items)} results, expected {expected}")
    failed = [index for index, (success, _) in enumerate(items) if success is not True]
    if failed:
        raise ReconstructionFault("pre_state", "SubcallFailed", f"subcall indexes {failed}")
    return [bytes(data) for _, data in items]


def _word_uint(data: bytes, label: str, bits: int = 256) -> int:
    if len(data) != 32:
        _malformed(f"{label} must return exactly one 32-byte word")
    value = int.from_bytes(data, "big")
    if value >> bits:
        _malformed(f"{label} exceeds uint{bits}")
    return value


def _word_address(data: bytes, label: str) -> str:
    return "0x" + _word_uint(data, label, 160).to_bytes(20, "big").hex()


def _word_int24(data: bytes, label: str) -> int:
    value = int.from_bytes(data, "big", signed=True)
    if not -(1 << 23) <= value < (1 << 23):
        _malformed(f"{label} is not a sign-extended int24")
    return value


def parse_block_state(burn_block: int, returns: Sequence[bytes]) -> dict[str, Any]:
    """Validate one block's subcall returns and derive per-pool prices."""
    pre_block = burn_block - 1
    if len(returns) != SUBCALLS_PER_BLOCK:
        _malformed("unexpected subcall result count")
    reported = _word_uint(returns[0], "getBlockNumber")
    if reported != pre_block:
        raise ReconstructionFault(
            "pre_state", "BlockNumberMismatch", f"eth_call at {pre_block} reported {reported}"
        )
    parent_hash = _word_uint(returns[1], "getBlockHash")
    if parent_hash == 0:
        _malformed("getBlockHash(pre_block - 1) returned zero")
    rate = _word_uint(returns[2], "getExchangeRate")
    if rate == 0:
        _malformed("rETH exchange rate is zero")
    pools: list[dict[str, Any]] = []
    for index, (address, fee_pips) in enumerate(POOLS):
        part = returns[HEADER_SUBCALLS + POOL_SUBCALLS * index :][:POOL_SUBCALLS]
        token0 = _word_address(part[0], "token0")
        token1 = _word_address(part[1], "token1")
        if token0 != RETH_TOKEN or token1 != WETH:
            raise ReconstructionFault(
                "pre_state", "PoolTokenMismatch", f"{address} token0={token0} token1={token1}"
            )
        fee_read = _word_uint(part[2], "fee", 24)
        if fee_read != fee_pips:
            raise ReconstructionFault(
                "pre_state", "PoolFeeMismatch", f"{address} fee {fee_read} != {fee_pips}"
            )
        slot0 = part[3]
        if len(slot0) != 7 * 32:
            _malformed("slot0 must return seven words")
        sqrt_price = _word_uint(slot0[:32], "slot0.sqrtPriceX96", 160)
        if sqrt_price == 0:
            _malformed("slot0.sqrtPriceX96 is zero (uninitialized pool)")
        tick = _word_int24(slot0[32:64], "slot0.tick")
        liquidity = _word_uint(part[4], "liquidity", 128)
        pools.append(
            {
                "address": address,
                "fee_pips": fee_pips,
                "token0": token0,
                "token1": token1,
                "sqrt_price_x96": sqrt_price,
                "tick": tick,
                "liquidity": liquidity,
                "spot_rate_wad": spot_rate_wad(sqrt_price),
                "effective_cost_wad": effective_cost_wad(sqrt_price, fee_pips),
            }
        )
    best = select_best_pool(pools)
    return {
        "block_number": burn_block,
        "pre_state_block": pre_block,
        "pre_state_parent_hash": "0x" + parent_hash.to_bytes(32, "big").hex(),
        "exchange_rate_wad": rate,
        "pools": pools,
        "best_pool": None if best is None else best["address"],
    }


def _block_state_json(state: Mapping[str, Any]) -> dict[str, Any]:
    return {
        **state,
        "exchange_rate_wad": str(state["exchange_rate_wad"]),
        "pools": [
            {
                **pool,
                "sqrt_price_x96": str(pool["sqrt_price_x96"]),
                "liquidity": str(pool["liquidity"]),
                "spot_rate_wad": str(pool["spot_rate_wad"]),
                "effective_cost_wad": str(pool["effective_cost_wad"]),
            }
            for pool in state["pools"]
        ],
    }


# --------------------------------------------------------------------------- per-burn economics


def _allocate_ceil(total: int, weight: int, weight_sum: int, count: int) -> int:
    if count == 1:
        return total
    if weight_sum <= 0:
        return _ceil_div(total, count)
    return _ceil_div(total * weight, weight_sum)


def compute_burn_rows(
    panel: BurnPanel,
    states: Mapping[int, Mapping[str, Any]],
    classes: Mapping[str, BurnerClass],
) -> list[dict[str, Any]]:
    """One row per panel burn whose block pre-state was fetched, in (block, log) order.

    Gas (and any traced coinbase transfer) is per transaction; when one transaction holds several
    burns it is allocated pro rata by rETH amount, each share ceiled (conservative).
    """
    receipts: dict[str, ReceiptRecord] = {r.tx_hash: r for r in panel.receipts}
    tx_burns: dict[str, list[BurnRecord]] = defaultdict(list)
    for burn in panel.burns:
        tx_burns[burn.tx_hash].append(burn)
    trace = panel.trace_probe
    rows: list[dict[str, Any]] = []
    for burn in sorted(panel.burns, key=lambda b: (b.block_number, b.log_index)):
        state = states.get(burn.block_number)
        if state is None:
            continue
        burner_class = classes.get(burn.burner, BurnerClass.UNKNOWN)
        best = next((p for p in state["pools"] if p["address"] == state["best_pool"]), None)
        cost_wad = None if best is None else best["effective_cost_wad"]
        buy = None if cost_wad is None else buy_cost_wei(burn.reth_wei, cost_wad)
        gross = None if buy is None else burn.eth_wei - buy
        siblings = tx_burns[burn.tx_hash]
        weight_sum = sum(b.reth_wei for b in siblings)
        receipt = receipts.get(burn.tx_hash)
        gas_cost = None
        if receipt is not None:
            gas_cost = _allocate_ceil(
                receipt.gas_used * receipt.effective_gas_price_wei,
                burn.reth_wei,
                weight_sum,
                len(siblings),
            )
        coinbase = None
        if (
            trace.status == "supported"
            and trace.tx_hash == burn.tx_hash
            and trace.coinbase_transfer_wei is not None
        ):
            coinbase = _allocate_ceil(
                trace.coinbase_transfer_wei, burn.reth_wei, weight_sum, len(siblings)
            )
        net = None
        if gross is not None and gas_cost is not None:
            net = gross - gas_cost - (coinbase or 0)
        band = None if burn.base_fee_wei is None else assign_base_fee_band(burn.base_fee_wei)
        rows.append(
            {
                "block_number": burn.block_number,
                "tx_hash": burn.tx_hash,
                "log_index": burn.log_index,
                "burner": burn.burner,
                "class": burner_class.value,
                "size_bucket": SIZE_BUCKET_LABELS[assign_size_bucket(burn.reth_wei)],
                "base_fee_wei": None if burn.base_fee_wei is None else str(burn.base_fee_wei),
                "base_fee_band": None if band is None else BASE_FEE_BAND_LABELS[band],
                "eth_wei": str(burn.eth_wei),
                "reth_wei": str(burn.reth_wei),
                "tx_burn_count": len(siblings),
                "cost_basis": (
                    COST_BASIS_INVENTORY
                    if burner_class is BurnerClass.INVENTORY_LIKE
                    else COST_BASIS_BUY
                ),
                "best_pool": state["best_pool"],
                "effective_cost_wad": None if cost_wad is None else str(cost_wad),
                "buy_cost_wei": None if buy is None else str(buy),
                "gross_spread_upper_wei": None if gross is None else str(gross),
                "gas_cost_wei": None if gas_cost is None else str(gas_cost),
                "coinbase_transfer_wei": None if coinbase is None else str(coinbase),
                "net_before_bribe_upper_wei": None if net is None else str(net),
            }
        )
    return rows


def _segment(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    rows = list(rows)
    gross = sorted(
        int(r["gross_spread_upper_wei"]) for r in rows if r["gross_spread_upper_wei"] is not None
    )
    net = sorted(
        int(r["net_before_bribe_upper_wei"])
        for r in rows
        if r["net_before_bribe_upper_wei"] is not None
    )
    nonpositive = sum(1 for value in gross if value <= 0)
    return {
        "n": len(rows),
        "n_priced": len(gross),
        "gross_upper_sum_wei": str(sum(gross)) if gross else None,
        "gross_upper_median_wei": str(nearest_rank(gross, 50)) if gross else None,
        "gross_nonpositive": {
            "numerator": nonpositive,
            "denominator": len(gross),
            "share_bps": nonpositive * BPS_SCALE // len(gross) if gross else None,
        },
        "net_known_n": len(net),
        "net_upper_median_wei": str(nearest_rank(net, 50)) if net else None,
    }


def compute_aggregates(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Integer aggregates by burner class, base-fee band, and size bucket (nearest-rank)."""

    def group(key: str, labels: Sequence[str]) -> dict[str, Any]:
        result = {label: _segment(r for r in rows if r[key] == label) for label in labels}
        unknown = [r for r in rows if r[key] is None]
        if unknown:
            result["unknown"] = _segment(unknown)
        return result

    return {
        "all": _segment(rows),
        "by_class": group("class", [c.value for c in BurnerClass]),
        "by_base_fee_band": group("base_fee_band", BASE_FEE_BAND_LABELS),
        "by_size_bucket": group("size_bucket", SIZE_BUCKET_LABELS),
    }


def build_profit(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Return the document with ``profit_sha256`` over the canonical JSON of all other fields."""
    profit = {key: value for key, value in fields.items() if key != "profit_sha256"}
    profit["profit_sha256"] = sha256_hex(canonical_json(profit))
    return profit


# --------------------------------------------------------------------------- transport


def make_http_post(timeout_s: float = 30.0) -> HttpPost:
    """Return a bounded https poster: no redirects, capped response size."""
    client = httpx.Client(timeout=timeout_s, follow_redirects=False)

    def http_post(url: str, body: bytes) -> tuple[int, bytes]:
        with client.stream(
            "POST", url, content=body, headers={"Content-Type": "application/json"}
        ) as reply:
            chunks: list[bytes] = []
            size = 0
            for chunk in reply.iter_bytes():
                size += len(chunk)
                if size > MAX_RESPONSE_BYTES:
                    raise MalformedResponse("response exceeds size cap")
                chunks.append(chunk)
            return reply.status_code, b"".join(chunks)

    return http_post


class _Rpc:
    """Ledger-reserved JSON-RPC lane that retains raw bytes and evidence per call."""

    def __init__(
        self,
        root: Path,
        url: str,
        policy: BudgetPolicy,
        http_post: HttpPost,
        clock: Callable[[], int],
        sleep: Callable[[float], None],
    ) -> None:
        self.root, self.url, self.policies = root, url, (policy,)
        self.http_post, self.clock, self.sleep = http_post, clock, sleep
        self.count = 0
        self.evidence: list[dict[str, Any]] = []
        # Retained verified 200 responses from an earlier faulted run on this same ledger, keyed
        # by (method, canonical params). Replays spend no budget and add no new evidence.
        self.replay: dict[tuple[str, bytes], tuple[int, bytes]] = {}
        self.replayed = 0

    def used(self) -> int:
        with RpcBudget(self.root / LEDGER_NAME, self.policies, read_only=True) as budget:
            return int(budget.counts()[SOURCE_ALIAS])

    def call(self, stage: str, method: str, params: list[object]) -> object:
        if method not in ALLOWED_METHODS or _METHOD_SAFE.fullmatch(method) is None:
            raise ReconstructionFault(stage, "MethodNotAllowed", method)
        cached = self.replay.pop((method, canonical_json(params)), None)
        if cached is not None:
            self.replayed += 1
            return self._decode(stage, cached[1], cached[0])
        try:
            while True:
                with RpcBudget(
                    self.root / LEDGER_NAME, self.policies, require_existing=True
                ) as budget:
                    wait = budget.reserve_now(SOURCE_ALIAS, clock=self.clock)
                if not wait:
                    break
                self.sleep(wait / 1000 + 0.001)
        except ValueError as exc:
            raise ReconstructionFault(stage, "BudgetRefused", str(exc)) from exc
        self.count += 1
        call_id = self.count
        name = f"{call_id:03d}-{method}"
        body = canonical_json({"jsonrpc": "2.0", "id": call_id, "method": method, "params": params})
        request_path = f"rpc/{name}.request"
        response_path = f"rpc/{name}.response"
        (self.root / request_path).write_bytes(body)
        status, raw, transport_error = 0, b"", None
        try:
            status, raw = self.http_post(self.url, body)
        except (httpx.HTTPError, OSError, MalformedResponse) as exc:
            transport_error = exc
        (self.root / response_path).write_bytes(raw)
        self.evidence.append(
            {
                "id": call_id,
                "method": method,
                "status_code": status,
                "request_sha256": sha256_hex(body),
                "response_sha256": sha256_hex(raw),
                "request_path": request_path,
                "response_path": response_path,
            }
        )
        if transport_error is not None:
            raise ReconstructionFault(stage, "TransportError", type(transport_error).__name__)
        if status == 429:
            raise ReconstructionFault(stage, "RateLimited", "HTTP 429")
        if status != 200:
            raise ReconstructionFault(stage, "HttpStatus", f"HTTP {status}")
        return self._decode(stage, raw, call_id)

    def _decode(self, stage: str, raw: bytes, call_id: int) -> object:
        try:
            envelope = _strict_json(raw)
        except MalformedResponse as exc:
            raise ReconstructionFault(stage, "MalformedResponse", str(exc)) from exc
        if not isinstance(envelope, dict) or envelope.get("jsonrpc") != "2.0":
            raise ReconstructionFault(stage, "MalformedResponse", "not a JSON-RPC 2.0 object")
        if envelope.get("id") != call_id:
            raise ReconstructionFault(stage, "MalformedResponse", "JSON-RPC id mismatch")
        if "error" in envelope:
            error = envelope["error"]
            code = error.get("code") if isinstance(error, dict) else None
            raise ReconstructionFault(stage, "JsonRpcError", f"code {code!r}")
        if "result" not in envelope:
            raise ReconstructionFault(stage, "MalformedResponse", "missing result")
        return envelope["result"]


# --------------------------------------------------------------------------- run


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


def _load_panel(panel_path: Path) -> BurnPanel:
    panel = load_burn_panel(panel_path)
    if panel.fault is not None:
        raise ValueError("panel carries a collector fault; refusing a partial panel")
    if not panel.burns:
        raise ValueError("panel has no burns")
    return panel


def reconstruct(
    panel_path: Path,
    out_dir: Path,
    *,
    rpc_url: str = DEFAULT_RPC_URL,
    max_requests: int = 300,
    min_interval_ms: int = 150,
    max_blocks: int = 280,
    resume: bool = False,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], datetime] = _utc_now,
) -> dict[str, Any]:
    """Reconstruct per-burn profit into ``out_dir`` and return it (also written to disk)."""
    validate_rpc_url(rpc_url)
    if type(max_blocks) is not int or not 1 <= max_blocks <= 10_000:
        raise ValueError("max_blocks must be an integer in 1..10000")
    policy = BudgetPolicy(SOURCE_ALIAS, max_requests, min_interval_ms)
    if max_blocks + 1 > max_requests:
        raise ValueError("max_blocks + 1 (eth_chainId) exceeds max_requests")
    panel = _load_panel(panel_path)
    selected = select_blocks(panel, max_blocks)
    if resume:
        rpc = _prepare_resume(
            out_dir, rpc_url, panel, policy, http_post or make_http_post(), clock, sleep, now
        )
    else:
        if out_dir.exists() and (not out_dir.is_dir() or any(out_dir.iterdir())):
            raise FileExistsError(f"output directory must be new or empty: {out_dir}")
        (out_dir / "rpc").mkdir(parents=True, exist_ok=True)
        ledger = out_dir / LEDGER_NAME
        if ledger.exists():
            raise FileExistsError("refusing to reuse an existing RPC ledger")
        with RpcBudget(ledger, (policy,)):
            pass
        rpc = _Rpc(out_dir, rpc_url, policy, http_post or make_http_post(), clock, sleep)

    retrieved_at = now()
    states: dict[int, dict[str, Any]] = {}
    fault: dict[str, str] | None = None
    try:
        _fetch_states(rpc, selected, states)
    except ReconstructionFault as exc:
        fault = exc.as_dict()

    classes = classify_burners(panel)
    rows = compute_burn_rows(panel, states, classes)
    profit = build_profit(
        {
            "schema": SCHEMA,
            "chain_id": CHAIN_ID,
            "source": rpc_url,
            "source_alias": SOURCE_ALIAS,
            "panel_sha256": panel.panel_sha256,
            "window": {
                "from_block": panel.from_block,
                "to_block": panel.to_block,
                "panel_burns": len(panel.burns),
                "unique_burn_blocks": len({b.block_number for b in panel.burns}),
                "max_blocks": max_blocks,
                "selected_blocks": len(selected),
                "fetched_blocks": len(states),
            },
            "retrieved_at": retrieved_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "requests_used": rpc.used(),
            "request_cap": max_requests,
            "replayed_responses": rpc.replayed,
            "rpc_cost_usd": "0",
            "fault": fault,
            "method": {
                "pre_state": "eth_call at burn block - 1 via Multicall3 aggregate3",
                "multicall3": MULTICALL3,
                "reth": RETH_TOKEN,
                "weth": WETH,
                "pools": [{"address": a, "fee_pips": f} for a, f in POOLS],
                "cost_basis": COST_BASIS_BUY,
                "price_impact": "ignored: buy cost understated, gross spread is an upper bound",
                "intra_block_order": "ignored: every burn in block N uses the block N-1 state",
                "multi_burn_tx_gas": "pro rata by reth_wei, each share ceiled",
                "coinbase_transfer": "subtracted only where the panel trace probe covered the tx",
            },
            "selected_blocks": selected,
            "block_states": [_block_state_json(states[n]) for n in sorted(states)],
            "burns": rows,
            "aggregates": compute_aggregates(rows),
            "evidence": rpc.evidence,
            "execution_eligible": False,
            "release_permitted": False,
        }
    )
    tmp = out_dir / (PROFIT_NAME + ".tmp")
    tmp.write_bytes(canonical_json(profit))
    tmp.replace(out_dir / PROFIT_NAME)
    return profit


def _fetch_states(rpc: _Rpc, selected: Sequence[int], states: dict[int, dict[str, Any]]) -> None:
    chain = rpc.call("chain_id", "eth_chainId", [])
    if not isinstance(chain, str) or re.fullmatch(r"0x[0-9a-fA-F]{1,16}", chain) is None:
        raise ReconstructionFault("chain_id", "MalformedResponse", "eth_chainId not a quantity")
    if int(chain, 16) != CHAIN_ID:
        raise ReconstructionFault("chain_id", "ChainIdMismatch", f"chain {int(chain, 16)}")
    for burn_block in selected:
        calls = block_subcalls(burn_block - 1)
        stage = f"pre_state:{burn_block}"
        result = rpc.call(
            stage,
            "eth_call",
            [{"to": MULTICALL3, "data": encode_aggregate3(calls)}, hex(burn_block - 1)],
        )
        try:
            returns = decode_aggregate3(result, len(calls))
            states[burn_block] = parse_block_state(burn_block, returns)
        except ReconstructionFault as exc:
            raise ReconstructionFault(stage, exc.error_type, exc.detail) from exc
        except (MalformedResponse, ValueError) as exc:
            raise ReconstructionFault(stage, "MalformedResponse", str(exc)) from exc


def _prepare_resume(
    out_dir: Path,
    rpc_url: str,
    panel: BurnPanel,
    policy: BudgetPolicy,
    http_post: HttpPost,
    clock: Callable[[], int],
    sleep: Callable[[float], None],
    now: Callable[[], datetime],
) -> _Rpc:
    """Continue a faulted run on its original ledger, replaying retained verified 200 responses.

    The ledger is never recreated or replaced (its frozen policy also refuses a changed cap).
    Every retained request/response file must match its recorded SHA-256; non-200 or error
    responses are re-requested and re-reserved. The previous ``profit.json`` is archived.
    """
    profit_path = out_dir / PROFIT_NAME
    ledger = out_dir / LEDGER_NAME
    if out_dir.is_symlink() or profit_path.is_symlink() or ledger.is_symlink():
        raise ValueError("resume refuses symlinked run paths")
    if not profit_path.is_file() or not ledger.is_file():
        raise FileNotFoundError("resume requires an existing profit.json and original ledger")
    raw_profit = profit_path.read_bytes()
    previous = json.loads(raw_profit)
    if not isinstance(previous, dict) or previous.get("schema") != SCHEMA:
        raise ValueError("resume: previous profit schema mismatch")
    body = {k: v for k, v in previous.items() if k != "profit_sha256"}
    if previous.get("profit_sha256") != sha256_hex(canonical_json(body)):
        raise ValueError("resume: previous profit_sha256 integrity check failed")
    if previous.get("source") != rpc_url:
        raise ValueError("resume: --rpc-url differs from the original run")
    if previous.get("panel_sha256") != panel.panel_sha256:
        raise ValueError("resume: --panel differs from the original run")
    if previous.get("fault") is None:
        raise ValueError("resume: previous run completed without a fault; nothing to resume")
    evidence = previous.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        raise ValueError("resume: previous profit has no evidence")
    # Opening read-only verifies the audit chain and refuses any changed cap or interval.
    with RpcBudget(ledger, (policy,), read_only=True):
        pass

    rpc = _Rpc(out_dir, rpc_url, policy, http_post, clock, sleep)
    root = out_dir.resolve()
    last_id = 0
    for entry in evidence:
        if not isinstance(entry, dict):
            raise ValueError("resume: malformed evidence entry")
        call_id = entry.get("id")
        if type(call_id) is not int or call_id <= last_id:
            raise ValueError("resume: evidence ids must be strictly increasing integers")
        last_id = call_id
        paths = []
        for key in ("request_path", "response_path"):
            path = (out_dir / str(entry.get(key))).resolve()
            if not path.is_relative_to(root / "rpc") or not path.is_file():
                raise ValueError(f"resume: evidence {call_id} path escapes rpc/ or is missing")
            paths.append(path)
        request, response = paths[0].read_bytes(), paths[1].read_bytes()
        if sha256_hex(request) != entry.get("request_sha256") or sha256_hex(response) != entry.get(
            "response_sha256"
        ):
            raise ValueError(f"resume: retained bytes for evidence id {call_id} do not verify")
        if entry.get("status_code") != 200:
            continue
        decoded = json.loads(request)
        if decoded.get("id") != call_id or decoded.get("method") != entry.get("method"):
            raise ValueError(f"resume: retained request {call_id} does not match evidence")
        try:
            envelope = _strict_json(response)
        except MalformedResponse:
            continue
        if (
            not isinstance(envelope, dict)
            or envelope.get("id") != call_id
            or "error" in envelope
            or "result" not in envelope
        ):
            continue
        rpc.replay[(str(decoded["method"]), canonical_json(decoded["params"]))] = (
            call_id,
            response,
        )
    rpc.count = last_id
    rpc.evidence = list(evidence)

    attempt = 1
    while (out_dir / f"profit.attempt-{attempt}.json").exists():
        attempt += 1
    archived = out_dir / f"profit.attempt-{attempt}.json"
    archived.write_bytes(raw_profit)
    (out_dir / f"resume-{attempt}.json").write_bytes(
        canonical_json(
            {
                "schema": RESUME_SCHEMA,
                "resumed_at": now().astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "previous_profit": archived.name,
                "previous_profit_sha256": previous["profit_sha256"],
                "previous_fault": previous["fault"],
                "previous_requests_used": previous.get("requests_used"),
                "replayable_responses": len(rpc.replay),
                "ledger": LEDGER_NAME,
            }
        )
    )
    return rpc


# --------------------------------------------------------------------------- CLI


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--panel", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--rpc-url", default=DEFAULT_RPC_URL)
    parser.add_argument("--max-requests", type=int, default=300)
    parser.add_argument("--min-interval-ms", type=int, default=150)
    parser.add_argument("--max-blocks", type=int, default=280)
    parser.add_argument(
        "--resume",
        action="store_true",
        help="continue a faulted run in --out on its original ledger, replaying retained bytes",
    )
    return parser


def main(argv: Sequence[str] | None = None, *, http_post: HttpPost | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        profit = reconstruct(
            args.panel,
            args.out,
            rpc_url=args.rpc_url,
            max_requests=args.max_requests,
            min_interval_ms=args.min_interval_ms,
            max_blocks=args.max_blocks,
            resume=args.resume,
            http_post=http_post,
        )
    except (FileExistsError, FileNotFoundError, ValueError, TypeError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    summary = {
        "profit": str(args.out / PROFIT_NAME),
        "profit_sha256": profit["profit_sha256"],
        "selected_blocks": profit["window"]["selected_blocks"],
        "fetched_blocks": profit["window"]["fetched_blocks"],
        "burn_rows": len(profit["burns"]),
        "requests_used": profit["requests_used"],
        "fault": profit["fault"],
    }
    print(json.dumps(summary, sort_keys=True))
    return 1 if profit["fault"] is not None else 0


if __name__ == "__main__":
    raise SystemExit(main())
