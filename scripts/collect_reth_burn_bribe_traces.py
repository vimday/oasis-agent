"""Collect ledger-bounded, read-only Ethereum Mainnet rETH burn bribe traces.

Observation only: no keys, no signing, no state changes. Selects a deterministic stratified
sample of receipts from a retained ``oasis.reth-burn-panel.v1`` panel, fetches each unique
block header once via ``eth_getBlockByNumber`` to verify the block and obtain the authoritative
``miner`` (``block.coinbase``), and traces each selected transaction with
``debug_traceTransaction`` (``callTracer``, ``onlyTopCall: false``).

Every JSON-RPC request is reserved on the original SQLite ``RpcBudget`` ledger before I/O and
never refunded. The first HTTP non-200, HTTP 429, JSON-RPC error, transport failure, or
malformed payload stops the run one-shot and writes a partial ``bribe_traces.json`` with
``fault`` set. Raw request and response bytes are retained under ``rpc/`` with SHA-256 digests.
"""

import argparse
import json
import re
import sys
import time
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import urlsplit

import httpx
from eth_hash.auto import keccak

from oasis_agent.fastpath.burn_competition import (
    BASE_FEE_BAND_LABELS,
    BPS_SCALE,
    RETH_TOKEN,
    SIZE_BUCKET_LABELS,
    BurnerClass,
    BurnPanel,
    BurnRecord,
    ReceiptRecord,
    assign_base_fee_band,
    assign_size_bucket,
    classify_burners,
    classify_receipt,
    estimate_minipool_count,
    load_burn_panel,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget

SCHEMA = "oasis.reth-burn-bribe-traces.v1"
RESUME_SCHEMA = "oasis.reth-burn-bribe-traces-resume.v1"
CHAIN_ID = 1
DEFAULT_RPC_URL = "https://eth.drpc.org"
SOURCE_ALIAS = "drpc"
LEDGER_NAME = "original.sqlite3"
TRACES_NAME = "bribe_traces.json"
MAX_RESPONSE_BYTES = 64 * 1024 * 1024
ALLOWED_METHODS = frozenset({"eth_chainId", "eth_getBlockByNumber", "debug_traceTransaction"})
TRACE_CONFIG: dict[str, object] = {
    "tracer": "callTracer",
    "tracerConfig": {"onlyTopCall": False},
}

SEL_DISTRIBUTE_BALANCE = "0x" + keccak(b"distributeBalance(bool)")[:4].hex()
SEL_RETH_BURN = "0x" + keccak(b"burn(uint256)")[:4].hex()

VENUE_ADDRESSES: dict[str, str] = {
    "ekubo": "0x00000000000014aa86c5d3c41765bb24e11bd701",
    "univ4": "0x000000000004444c5dc75cb358380d2e3de08a90",
    "univ3_001": "0x553e9c493678d8606d6a5ba284643db2110df823",
    "univ3_005": "0xa4e0faa58465a2d369aa21b3e42d43374c6f9613",
    "fluid": "0x52aa899454998be5b000ad077a46bbe360f4e497",
    "morpho": "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb",
}
VENUE_BY_ADDRESS: dict[str, str] = {address: name for name, address in VENUE_ADDRESSES.items()}
INVENTORY_ONLY_VENUE = "inventory_only"

HttpPost = Callable[[str, bytes], tuple[int, bytes]]

_QTY = re.compile(r"0x[0-9a-fA-F]{1,64}")
_HASH32 = re.compile(r"0x[0-9a-fA-F]{64}")
_ADDR = re.compile(r"0x[0-9a-fA-F]{40}")
_HEX_DATA = re.compile(r"0x(?:[0-9a-fA-F]{2})*")
_METHOD_SAFE = re.compile(r"[A-Za-z_]{1,48}")


class MalformedResponse(ValueError):
    """A provider response failed structural or semantic validation."""


class CollectorFault(Exception):
    """One-shot stop condition; carries the ``fault`` fields of ``bribe_traces.json``."""

    def __init__(self, stage: str, error_type: str, detail: str) -> None:
        super().__init__(f"{stage}: {error_type}: {detail}")
        self.stage, self.error_type, self.detail = stage, error_type, detail

    def as_dict(self) -> dict[str, str]:
        return {"stage": self.stage, "error_type": self.error_type, "detail": self.detail}


# --------------------------------------------------------------------------- validation


def _malformed(message: str) -> NoReturn:
    raise MalformedResponse(message)


def _qty(value: object, label: str) -> int:
    if not isinstance(value, str) or _QTY.fullmatch(value) is None:
        _malformed(f"{label} must be a hex quantity")
    return int(value, 16)


def _hash32(value: object, label: str) -> str:
    if not isinstance(value, str) or _HASH32.fullmatch(value) is None:
        _malformed(f"{label} must be a 32-byte hex string")
    return value.lower()


def _address(value: object, label: str) -> str:
    if not isinstance(value, str) or _ADDR.fullmatch(value) is None:
        _malformed(f"{label} must be a 20-byte hex address")
    return value.lower()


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


# --------------------------------------------------------------------------- receipt selection


@dataclass(frozen=True, slots=True)
class SelectedReceipt:
    """One panel receipt enriched with its matching burn aggregate and stratification labels."""

    receipt: ReceiptRecord
    tx_index: int
    burner: str
    burner_class: BurnerClass
    receipt_class: BurnerClass
    tx_burn_count: int
    reth_burned_wei: int
    eth_redeemed_wei: int
    base_fee_wei: int | None
    base_fee_band_index: int
    size_bucket_index: int


def _spread[T](items: Sequence[T], k: int) -> list[T]:
    n = len(items)
    if k <= 0 or n == 0:
        return []
    if k >= n:
        return list(items)
    if k == 1:
        return [items[(n - 1) // 2]]
    return [items[i * (n - 1) // (k - 1)] for i in range(k)]


def _waterfill_strata(
    strata: Mapping[tuple[int, int], Sequence[SelectedReceipt]], quota: int
) -> list[SelectedReceipt]:
    if quota <= 0 or not strata:
        return []
    keys = sorted(strata)
    alloc: dict[tuple[int, int], int] = dict.fromkeys(keys, 0)
    remaining = quota
    while remaining > 0:
        active = [key for key in keys if alloc[key] < len(strata[key])]
        if not active:
            break
        step = remaining // len(active)
        if step == 0:
            for key in active[:remaining]:
                alloc[key] += 1
            break
        for key in active:
            add = min(step, len(strata[key]) - alloc[key])
            alloc[key] += add
            remaining -= add
    chosen: list[SelectedReceipt] = []
    for key in keys:
        chosen.extend(_spread(strata[key], alloc[key]))
    return chosen


def select_trace_receipts(panel: BurnPanel, max_traces: int) -> list[SelectedReceipt]:
    """Deterministic stratified receipt selection from ``panel.receipts``.

    Prioritizes all ``inventory_like`` receipts first (up to half of ``max_traces``, evenly
    spread by block), then fills remaining quota with ``atomic_like`` receipts stratified across
    ``(base_fee_band, size_bucket)`` and evenly spread by block. If ``atomic_like`` receipts are
    scarce, remaining quota refills from ``inventory_like`` receipts evenly spread by block.
    """
    if not isinstance(panel, BurnPanel):
        raise TypeError("panel must be a BurnPanel")
    if type(max_traces) is not int or max_traces < 0:
        raise ValueError("max_traces must be a non-negative integer")
    if max_traces == 0 or not panel.receipts:
        return []

    classes = classify_burners(panel)
    burns_by_tx: dict[str, list[BurnRecord]] = defaultdict(list)
    for burn in sorted(panel.burns, key=lambda b: (b.block_number, b.tx_index, b.log_index)):
        burns_by_tx[burn.tx_hash].append(burn)

    candidates: list[SelectedReceipt] = []
    for receipt in panel.receipts:
        tx_burns = burns_by_tx[receipt.tx_hash]
        primary = max(tx_burns, key=lambda b: (b.reth_wei, -b.log_index))
        reth_total = sum(b.reth_wei for b in tx_burns)
        eth_total = sum(b.eth_wei for b in tx_burns)
        base_fee = (
            receipt.base_fee_wei if receipt.base_fee_wei is not None else tx_burns[0].base_fee_wei
        )
        band_index = (
            assign_base_fee_band(base_fee) if base_fee is not None else len(BASE_FEE_BAND_LABELS)
        )
        size_index = assign_size_bucket(reth_total)
        candidates.append(
            SelectedReceipt(
                receipt=receipt,
                tx_index=tx_burns[0].tx_index,
                burner=primary.burner,
                burner_class=classes.get(primary.burner, BurnerClass.UNKNOWN),
                receipt_class=classify_receipt(receipt),
                tx_burn_count=len(tx_burns),
                reth_burned_wei=reth_total,
                eth_redeemed_wei=eth_total,
                base_fee_wei=base_fee,
                base_fee_band_index=band_index,
                size_bucket_index=size_index,
            )
        )

    candidates.sort(
        key=lambda item: (item.receipt.block_number, item.tx_index, item.receipt.tx_hash)
    )

    inventory: list[SelectedReceipt] = []
    atomic: list[SelectedReceipt] = []
    for item in candidates:
        effective = (
            item.burner_class
            if item.burner_class is not BurnerClass.UNKNOWN
            else item.receipt_class
        )
        if effective is BurnerClass.INVENTORY_LIKE:
            inventory.append(item)
        else:
            atomic.append(item)

    inv_cap = max(1, max_traces // 2)
    inv_initial_count = min(len(inventory), inv_cap)
    atomic_quota = max_traces - inv_initial_count

    atomic_strata: dict[tuple[int, int], list[SelectedReceipt]] = defaultdict(list)
    for item in atomic:
        atomic_strata[(item.base_fee_band_index, item.size_bucket_index)].append(item)
    atomic_chosen = _waterfill_strata(atomic_strata, atomic_quota)

    inv_final_count = min(len(inventory), max_traces - len(atomic_chosen))
    inv_chosen = _spread(inventory, inv_final_count)

    selected = inv_chosen + atomic_chosen
    selected.sort(key=lambda item: (item.receipt.block_number, item.tx_index, item.receipt.tx_hash))
    return selected


# --------------------------------------------------------------------------- call tree walking


def walk_call_tree(frame: object, miner: str) -> dict[str, Any]:
    """Walk a ``callTracer`` tree, skipping reverted subtrees, and extract bribe/venue fields.

    Any frame with ``error`` or ``revertReason`` is skipped along with its entire subtree because
    reverted subcalls transfer 0 ETH and revert all nested state effects.
    """
    miner_addr = _address(miner, "miner")
    if not isinstance(frame, dict) or not isinstance(frame.get("type"), str) or not frame["type"]:
        _malformed("callTracer root frame must be an object with a non-empty type")

    coinbase_wei = 0
    minipool_calls = 0
    minipool_targets: set[str] = set()
    burn_call_gas = 0
    distribute_calls_gas = 0
    venues: set[str] = set()

    stack: list[object] = [frame]
    while stack:
        node = stack.pop()
        if not isinstance(node, dict):
            _malformed("callTracer frame must be an object")
        kind_raw = node.get("type")
        if not isinstance(kind_raw, str) or not kind_raw:
            _malformed("callTracer frame missing type")
        if node.get("error") or node.get("revertReason"):
            continue

        kind = kind_raw.upper()
        to_raw = node.get("to")
        to_addr = None if to_raw is None else _address(to_raw, "call.to")

        value_raw = node.get("value")
        value_wei = 0 if value_raw is None or value_raw == "0x" else _qty(value_raw, "call.value")

        gas_raw = node.get("gasUsed")
        gas_used = 0 if gas_raw is None or gas_raw == "0x" else _qty(gas_raw, "call.gasUsed")

        input_raw = node.get("input")
        selector: str | None = None
        if input_raw is not None:
            if not isinstance(input_raw, str) or _HEX_DATA.fullmatch(input_raw) is None:
                _malformed("call.input must be 0x-prefixed even-length hex")
            if len(input_raw) >= 10:
                selector = input_raw[:10].lower()

        if kind in {"CALL", "SELFDESTRUCT", "SUICIDE"} and to_addr == miner_addr:
            coinbase_wei += value_wei

        # Match external CALL frames only so Rocket Pool minipool proxy DELEGATECALLs are not
        # double-counted and ERC-20 burn calls on foreign tokens are ignored.
        if kind == "CALL" and selector == SEL_DISTRIBUTE_BALANCE and to_addr is not None:
            minipool_calls += 1
            minipool_targets.add(to_addr)
            distribute_calls_gas += gas_used

        if kind == "CALL" and selector == SEL_RETH_BURN and to_addr == RETH_TOKEN:
            burn_call_gas += gas_used

        if to_addr is not None and to_addr in VENUE_BY_ADDRESS:
            venues.add(VENUE_BY_ADDRESS[to_addr])

        children = node.get("calls", [])
        if children is None:
            children = []
        if not isinstance(children, list):
            _malformed("callTracer calls must be a list")
        stack.extend(reversed(children))

    return {
        "coinbase_transfer_wei": coinbase_wei,
        "traced_minipool_calls": minipool_calls,
        "traced_minipool_targets": sorted(minipool_targets),
        "burn_call_gas_used": burn_call_gas,
        "distribute_calls_gas_used": distribute_calls_gas,
        "venues": sorted(venues) if venues else [INVENTORY_ONLY_VENUE],
    }


def parse_block_header(
    block: object,
    expected_block: int,
    *,
    panel: BurnPanel,
    expected_tx_hashes: Sequence[str],
    expected_base_fee: int | None,
) -> dict[str, Any]:
    """Validate an ``eth_getBlockByNumber(hex, false)`` result and extract miner/hash/baseFee."""
    if not isinstance(block, dict):
        _malformed("block header must be an object")
    reported = _qty(block.get("number"), "block.number")
    if reported != expected_block:
        raise CollectorFault(
            f"block:{expected_block}",
            "BlockNumberMismatch",
            f"block header reported {reported} != {expected_block}",
        )
    block_hash = _hash32(block.get("hash"), "block.hash")
    if expected_block == panel.head_block and block_hash != panel.head_block_hash:
        raise CollectorFault(
            f"block:{expected_block}",
            "BlockHashMismatch",
            f"head block hash {block_hash} != panel {panel.head_block_hash}",
        )
    miner = _address(block.get("miner"), "block.miner")

    base_fee_raw = block.get("baseFeePerGas")
    block_base_fee: int | None = None
    if base_fee_raw is not None:
        block_base_fee = _qty(base_fee_raw, "block.baseFeePerGas")
        if expected_base_fee is not None and block_base_fee != expected_base_fee:
            raise CollectorFault(
                f"block:{expected_block}",
                "BaseFeeMismatch",
                f"block baseFeePerGas {block_base_fee} != panel {expected_base_fee}",
            )

    if "transactions" in block:
        raw_txs = block["transactions"]
        if not isinstance(raw_txs, list):
            _malformed("block.transactions must be a list")
        tx_set = {_hash32(item, "block.transactions[]") for item in raw_txs}
        for tx_hash in expected_tx_hashes:
            if tx_hash not in tx_set:
                raise CollectorFault(
                    f"block:{expected_block}",
                    "TxNotInBlock",
                    f"tx {tx_hash} missing from block {expected_block}",
                )

    return {
        "block_number": expected_block,
        "block_hash": block_hash,
        "miner": miner,
        "base_fee_wei": None if block_base_fee is None else str(block_base_fee),
    }


def build_trace_row(
    item: SelectedReceipt, block_info: Mapping[str, Any], tree: Mapping[str, Any]
) -> dict[str, Any]:
    """Assemble one pure-integer JSON-safe trace record for ``oasis.reth-burn-bribe-traces.v1``."""
    receipt = item.receipt
    block_base_fee = None if block_info["base_fee_wei"] is None else int(block_info["base_fee_wei"])
    base_fee_wei = item.base_fee_wei if item.base_fee_wei is not None else block_base_fee
    if base_fee_wei is None:
        _malformed(f"missing baseFeePerGas for block {receipt.block_number}")
    if block_base_fee is not None and base_fee_wei != block_base_fee:
        _malformed(f"baseFeePerGas mismatch on block {receipt.block_number}")

    priority_per_gas = max(0, receipt.effective_gas_price_wei - base_fee_wei)
    priority_fee_paid_wei = priority_per_gas * receipt.gas_used
    base_fee_burned_wei = base_fee_wei * receipt.gas_used
    coinbase_wei = int(tree["coinbase_transfer_wei"])
    total_builder_payment_wei = priority_fee_paid_wei + coinbase_wei

    builder_bps = (
        (total_builder_payment_wei * BPS_SCALE) // item.eth_redeemed_wei
        if item.eth_redeemed_wei > 0
        else None
    )
    coinbase_share_bps = (
        (coinbase_wei * BPS_SCALE) // total_builder_payment_wei
        if total_builder_payment_wei > 0
        else None
    )

    return {
        "tx_hash": receipt.tx_hash,
        "block_number": receipt.block_number,
        "block_hash": block_info["block_hash"],
        "tx_index": item.tx_index,
        "miner": block_info["miner"],
        "burner": item.burner,
        "burner_class": item.burner_class.value,
        "receipt_class": item.receipt_class.value,
        "base_fee_band": BASE_FEE_BAND_LABELS[assign_base_fee_band(base_fee_wei)],
        "size_bucket": SIZE_BUCKET_LABELS[item.size_bucket_index],
        "tx_burn_count": item.tx_burn_count,
        "reth_burned_wei": str(item.reth_burned_wei),
        "eth_redeemed_wei": str(item.eth_redeemed_wei),
        "gas_used": receipt.gas_used,
        "effective_gas_price_wei": str(receipt.effective_gas_price_wei),
        "base_fee_wei": str(base_fee_wei),
        "priority_fee_paid_wei": str(priority_fee_paid_wei),
        "base_fee_burned_wei": str(base_fee_burned_wei),
        "coinbase_transfer_wei": str(coinbase_wei),
        "total_builder_payment_wei": str(total_builder_payment_wei),
        "builder_payment_bps_of_eth_redeemed": builder_bps,
        "coinbase_share_of_builder_bps": coinbase_share_bps,
        "traced_minipool_calls": int(tree["traced_minipool_calls"]),
        "traced_minipool_targets": list(tree["traced_minipool_targets"]),
        "receipt_minipool_logs": estimate_minipool_count(receipt),
        "burn_call_gas_used": int(tree["burn_call_gas_used"]),
        "distribute_calls_gas_used": int(tree["distribute_calls_gas_used"]),
        "venues": list(tree["venues"]),
    }


def build_traces_document(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Return the output document sealed with deterministic ``trace_sha256``."""
    doc = {key: value for key, value in fields.items() if key != "trace_sha256"}
    doc["trace_sha256"] = sha256_hex(canonical_json(doc))
    return doc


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
            raise CollectorFault(stage, "MethodNotAllowed", method)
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
            raise CollectorFault(stage, "BudgetRefused", str(exc)) from exc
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
            raise CollectorFault(stage, "TransportError", type(transport_error).__name__)
        if status == 429:
            raise CollectorFault(stage, "RateLimited", "HTTP 429")
        if status != 200:
            raise CollectorFault(stage, "HttpStatus", f"HTTP {status}")
        return self._decode(stage, raw, call_id)

    def _decode(self, stage: str, raw: bytes, call_id: int) -> object:
        try:
            envelope = _strict_json(raw)
        except MalformedResponse as exc:
            raise CollectorFault(stage, "MalformedResponse", str(exc)) from exc
        if not isinstance(envelope, dict) or envelope.get("jsonrpc") != "2.0":
            raise CollectorFault(stage, "MalformedResponse", "not a JSON-RPC 2.0 object")
        if envelope.get("id") != call_id:
            raise CollectorFault(stage, "MalformedResponse", "JSON-RPC id mismatch")
        if "error" in envelope:
            error = envelope["error"]
            code = error.get("code") if isinstance(error, dict) else None
            raise CollectorFault(stage, "JsonRpcError", f"code {code!r}")
        if "result" not in envelope:
            raise CollectorFault(stage, "MalformedResponse", "missing result")
        return envelope["result"]


# --------------------------------------------------------------------------- collector


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


def _load_panel(panel_path: Path) -> BurnPanel:
    panel = load_burn_panel(panel_path)
    if panel.fault is not None:
        raise ValueError("panel carries a collector fault; refusing a partial panel")
    if not panel.burns or not panel.receipts:
        raise ValueError("panel has no receipts to trace")
    return panel


def _prepare_resume(
    out_dir: Path,
    rpc_url: str,
    panel: BurnPanel,
    selected_tx_hashes: Sequence[str],
    policy: BudgetPolicy,
    http_post: HttpPost,
    clock: Callable[[], int],
    sleep: Callable[[float], None],
    now: Callable[[], datetime],
) -> _Rpc:
    """Continue a faulted run on its original ledger, replaying retained verified 200 responses.

    The ledger is never recreated or replaced. Every retained request/response file must match
    its recorded SHA-256; non-200 or error responses are re-requested and re-reserved. The
    previous ``bribe_traces.json`` is archived as ``bribe_traces.attempt-N.json``.
    """
    traces_path = out_dir / TRACES_NAME
    ledger = out_dir / LEDGER_NAME
    if out_dir.is_symlink() or traces_path.is_symlink() or ledger.is_symlink():
        raise ValueError("resume refuses symlinked run paths")
    if not traces_path.is_file() or not ledger.is_file():
        raise FileNotFoundError("resume requires an existing bribe_traces.json and original ledger")
    raw_traces = traces_path.read_bytes()
    previous = _strict_json(raw_traces)
    if not isinstance(previous, dict) or previous.get("schema") != SCHEMA:
        raise ValueError("resume: previous bribe_traces schema mismatch")
    body = {k: v for k, v in previous.items() if k != "trace_sha256"}
    if previous.get("trace_sha256") != sha256_hex(canonical_json(body)):
        raise ValueError("resume: previous trace_sha256 integrity check failed")
    if previous.get("source") != rpc_url:
        raise ValueError("resume: --rpc-url differs from the original run")
    if previous.get("panel_sha256") != panel.panel_sha256:
        raise ValueError("resume: --panel differs from the original run")
    if previous.get("selected_tx_hashes") != list(selected_tx_hashes):
        raise ValueError("resume: selected_tx_hashes differs from the original run")
    fault_obj = previous.get("fault")
    if fault_obj is None:
        raise ValueError("resume: previous run completed without a fault; nothing to resume")
    if not isinstance(fault_obj, dict):
        raise ValueError("resume: malformed fault object")
    evidence = previous.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        raise ValueError("resume: previous bribe_traces has no evidence")
    # Opening read-only verifies the audit chain and refuses any changed cap or interval.
    with RpcBudget(ledger, (policy,), read_only=True):
        pass

    rpc = _Rpc(out_dir, rpc_url, policy, http_post, clock, sleep)
    root = out_dir.resolve()
    last_id = 0
    # A fault other than BudgetRefused/MethodNotAllowed was caused by the final evidence entry
    # itself; never replay a response that failed semantic validation on the previous attempt.
    skip_final_replay = fault_obj.get("error_type") not in {"BudgetRefused", "MethodNotAllowed"}
    for idx, entry in enumerate(evidence):
        if not isinstance(entry, dict):
            raise ValueError("resume: malformed evidence entry")
        call_id = entry.get("id")
        if type(call_id) is not int or call_id <= last_id:
            raise ValueError("resume: evidence ids must be strictly increasing integers")
        last_id = call_id
        paths: list[Path] = []
        for key in ("request_path", "response_path"):
            raw_rel = entry.get(key)
            if not isinstance(raw_rel, str):
                raise ValueError(f"resume: evidence {call_id} missing {key}")
            candidate = out_dir / raw_rel
            if candidate.is_symlink():
                raise ValueError(f"resume: evidence {call_id} {key} is a symlink")
            resolved = candidate.resolve()
            if not resolved.is_relative_to(root / "rpc") or not resolved.is_file():
                raise ValueError(f"resume: evidence {call_id} path escapes rpc/ or is missing")
            paths.append(resolved)
        request_bytes, response_bytes = paths[0].read_bytes(), paths[1].read_bytes()
        if sha256_hex(request_bytes) != entry.get("request_sha256") or sha256_hex(
            response_bytes
        ) != entry.get("response_sha256"):
            raise ValueError(f"resume: retained bytes for evidence id {call_id} do not verify")
        decoded = _strict_json(request_bytes)
        if (
            not isinstance(decoded, dict)
            or decoded.get("id") != call_id
            or decoded.get("method") != entry.get("method")
            or not isinstance(decoded.get("params"), list)
        ):
            raise ValueError(f"resume: retained request {call_id} does not match evidence")
        key = (str(decoded["method"]), canonical_json(decoded["params"]))
        if entry.get("status_code") != 200 or (skip_final_replay and idx == len(evidence) - 1):
            rpc.replay.pop(key, None)
            continue
        try:
            envelope = _strict_json(response_bytes)
        except MalformedResponse:
            rpc.replay.pop(key, None)
            continue
        if (
            not isinstance(envelope, dict)
            or envelope.get("id") != call_id
            or "error" in envelope
            or "result" not in envelope
        ):
            rpc.replay.pop(key, None)
            continue
        rpc.replay[key] = (call_id, response_bytes)
    rpc.count = last_id
    rpc.evidence = list(evidence)

    attempt = 1
    while (out_dir / f"bribe_traces.attempt-{attempt}.json").exists():
        attempt += 1
    archived = out_dir / f"bribe_traces.attempt-{attempt}.json"
    archived.write_bytes(raw_traces)
    resume_record: dict[str, Any] = {
        "schema": RESUME_SCHEMA,
        "resumed_at": now().astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "previous_traces": archived.name,
        "previous_trace_sha256": previous["trace_sha256"],
        "previous_fault": previous["fault"],
        "previous_requests_used": previous.get("requests_used"),
        "replayable_responses": len(rpc.replay),
        "ledger": LEDGER_NAME,
        "execution_eligible": False,
        "release_permitted": False,
    }
    resume_record["report_sha256"] = sha256_hex(canonical_json(resume_record))
    (out_dir / f"resume-{attempt}.json").write_bytes(canonical_json(resume_record))
    return rpc


def _fetch_traces(
    rpc: _Rpc,
    panel: BurnPanel,
    selected: Sequence[SelectedReceipt],
    blocks: dict[int, dict[str, Any]],
    traces: list[dict[str, Any]],
) -> None:
    chain = rpc.call("chain_id", "eth_chainId", [])
    if not isinstance(chain, str) or re.fullmatch(r"0x[0-9a-fA-F]{1,16}", chain) is None:
        raise CollectorFault("chain_id", "MalformedResponse", "eth_chainId not a quantity")
    if int(chain, 16) != CHAIN_ID:
        raise CollectorFault("chain_id", "ChainIdMismatch", f"chain {int(chain, 16)}")

    block_txs: dict[int, list[str]] = defaultdict(list)
    block_base_fees: dict[int, int | None] = {}
    for item in selected:
        blk = item.receipt.block_number
        block_txs[blk].append(item.receipt.tx_hash)
        if blk not in block_base_fees and item.base_fee_wei is not None:
            block_base_fees[blk] = item.base_fee_wei

    for item in selected:
        blk = item.receipt.block_number
        if blk not in blocks:
            stage = f"block:{blk}"
            raw_block = rpc.call(stage, "eth_getBlockByNumber", [hex(blk), False])
            try:
                blocks[blk] = parse_block_header(
                    raw_block,
                    blk,
                    panel=panel,
                    expected_tx_hashes=block_txs[blk],
                    expected_base_fee=block_base_fees.get(blk),
                )
            except MalformedResponse as exc:
                raise CollectorFault(stage, "MalformedResponse", str(exc)) from exc

        tx_hash = item.receipt.tx_hash
        trace_stage = f"trace:{tx_hash}"
        raw_frame = rpc.call(trace_stage, "debug_traceTransaction", [tx_hash, TRACE_CONFIG])
        try:
            if not isinstance(raw_frame, dict):
                _malformed("callTracer result must be an object")
            if raw_frame.get("error") or raw_frame.get("revertReason"):
                _malformed("root call frame reverted on a status=1 receipt")
            tree = walk_call_tree(raw_frame, blocks[blk]["miner"])
            traces.append(build_trace_row(item, blocks[blk], tree))
        except MalformedResponse as exc:
            raise CollectorFault(trace_stage, "MalformedResponse", str(exc)) from exc


def collect_bribe_traces(
    panel_path: Path,
    out_dir: Path,
    *,
    rpc_url: str = DEFAULT_RPC_URL,
    max_traces: int = 48,
    max_requests: int = 120,
    min_interval_ms: int = 200,
    resume: bool = False,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], datetime] = _utc_now,
) -> dict[str, Any]:
    """Collect bribe traces into ``out_dir/bribe_traces.json`` and return the sealed document."""
    validate_rpc_url(rpc_url)
    if type(max_traces) is not int or not 1 <= max_traces <= 10_000:
        raise ValueError("max_traces must be an integer in 1..10000")
    policy = BudgetPolicy(SOURCE_ALIAS, max_requests, min_interval_ms)
    panel = _load_panel(panel_path)
    selected = select_trace_receipts(panel, max_traces)
    unique_blocks = sorted({item.receipt.block_number for item in selected})
    selected_tx_hashes = [item.receipt.tx_hash for item in selected]
    planned_requests = 1 + len(unique_blocks) + len(selected)
    if not resume and planned_requests > max_requests:
        raise ValueError(
            f"planned requests ({planned_requests} = 1 + {len(unique_blocks)} blocks "
            f"+ {len(selected)} traces) exceeds max_requests ({max_requests})"
        )

    if resume:
        rpc = _prepare_resume(
            out_dir,
            rpc_url,
            panel,
            selected_tx_hashes,
            policy,
            http_post or make_http_post(),
            clock,
            sleep,
            now,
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
    blocks: dict[int, dict[str, Any]] = {}
    traces: list[dict[str, Any]] = []
    fault: dict[str, str] | None = None
    try:
        _fetch_traces(rpc, panel, selected, blocks, traces)
    except CollectorFault as exc:
        fault = exc.as_dict()

    document = build_traces_document(
        {
            "schema": SCHEMA,
            "chain_id": CHAIN_ID,
            "source": rpc_url,
            "source_alias": SOURCE_ALIAS,
            "panel_sha256": panel.panel_sha256,
            "window": {
                "from_block": panel.from_block,
                "to_block": panel.to_block,
                "panel_receipts": len(panel.receipts),
                "max_traces": max_traces,
                "selected_traces": len(selected),
                "selected_blocks": len(unique_blocks),
                "fetched_blocks": len(blocks),
                "fetched_traces": len(traces),
            },
            "retrieved_at": retrieved_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "requests_used": rpc.used(),
            "request_cap": max_requests,
            "replayed_responses": rpc.replayed,
            "rpc_cost_usd": "0",
            "fault": fault,
            "tracer_config": TRACE_CONFIG,
            "selected_tx_hashes": selected_tx_hashes,
            "blocks": [blocks[n] for n in sorted(blocks)],
            "traces": traces,
            "evidence": rpc.evidence,
            "execution_eligible": False,
            "release_permitted": False,
        }
    )
    tmp = out_dir / (TRACES_NAME + ".tmp")
    tmp.write_bytes(canonical_json(document))
    tmp.replace(out_dir / TRACES_NAME)
    return document


# --------------------------------------------------------------------------- CLI


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--panel", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--rpc-url", default=DEFAULT_RPC_URL)
    parser.add_argument("--max-traces", type=int, default=48)
    parser.add_argument("--max-requests", type=int, default=120)
    parser.add_argument("--min-interval-ms", type=int, default=200)
    parser.add_argument(
        "--resume",
        action="store_true",
        help="continue a faulted run in --out-dir on its original ledger, replaying retained bytes",
    )
    return parser


def main(argv: Sequence[str] | None = None, *, http_post: HttpPost | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        document = collect_bribe_traces(
            args.panel,
            args.out_dir,
            rpc_url=args.rpc_url,
            max_traces=args.max_traces,
            max_requests=args.max_requests,
            min_interval_ms=args.min_interval_ms,
            resume=args.resume,
            http_post=http_post,
        )
    except (FileExistsError, FileNotFoundError, ValueError, TypeError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    summary = {
        "bribe_traces": str(args.out_dir / TRACES_NAME),
        "trace_sha256": document["trace_sha256"],
        "selected_traces": document["window"]["selected_traces"],
        "fetched_traces": document["window"]["fetched_traces"],
        "fetched_blocks": document["window"]["fetched_blocks"],
        "requests_used": document["requests_used"],
        "fault": document["fault"],
    }
    print(json.dumps(summary, sort_keys=True))
    return 1 if document["fault"] is not None else 0


if __name__ == "__main__":
    raise SystemExit(main())
