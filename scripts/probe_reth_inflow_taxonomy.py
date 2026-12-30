#!/usr/bin/env python3
"""Bounded read-only Ethereum Mainnet rETH EtherDeposited multi-source inflow taxonomy probe.

Observes live confirmed Ethereum Mainnet ``RocketTokenRETH.EtherDeposited`` and
``RocketTokenRETH.TokensBurned`` logs over a bounded lookback window ``[from_block, to_block]``,
dynamically resolves Rocket Pool registry contracts (``rocketMinipoolManager``,
``rocketDepositPool``, ``rocketSmoothingPool``, ``rocketMegapoolManager``) in ONE ``Multicall3``
batch at the pinned confirmed ``to_block``, and classifies every unique ``EtherDeposited`` sender
into 7 mutually-exclusive source classes using bounded ``Multicall3.aggregate3(allowFailure=True)``
probes:

1. ``deposit_pool`` — sender equals resolved ``rocketDepositPool``
2. ``smoothing_pool`` — sender equals resolved ``rocketSmoothingPool``
3. ``minipool_rewards_sweep`` / ``minipool_full_exit`` — verified via
   ``RocketMinipoolManager.getMinipoolExists(sender) == true``, split per event at
   ``8 * 10**18`` wei (``< 8 ETH`` vs ``>= 8 ETH``)
4. ``megapool`` — Saturn-1 Megapool where ``getActiveValidatorCount()`` returns a 32-byte word
   and ``getNodeShare()`` reverts
5. ``node_distributor`` — RocketNodeDistributor where ``getNodeShare()`` returns a 32-byte word
   and ``getActiveValidatorCount()`` reverts
6. ``other`` — honest fallback for EOAs, unverified contracts, or ambiguous return signatures

Each ``EtherDeposited`` event is cross-matched against ``TokensBurned`` logs by exact
``(block_number, tx_hash)`` (``same_tx_burn_bundled``) and ``block_number``
(``same_block_burn_present``), and Saturn-1 no-arg ``distribute()`` share
(``megapool + node_distributor``) is computed in exact integer wei and basis points.

Security & authority invariants:
- Observation only: ZERO private keys, ZERO signing, ZERO broadcasts, ZERO paid RPC
  (``rpc_cost_usd_micros: 0``), never reads ``.env``.
- Every JSON-RPC call is reserved BEFORE I/O on an original SQLite ``RpcBudget`` ledger and never
  refunded; worst-case base + log-chunk requests are checked before any network I/O, and remaining
  ledger quota is checked BEFORE sending any Multicall3 classification chunks.
- Single-shot stop (ZERO retries) on the first HTTP 429, non-200 HTTP status, JSON-RPC error,
  transport error, reorg/blockHash conflict, removed log, out-of-range log, or malformed payload.
- Raw request and response SHA-256 provenance recorded for every call and sealed with
  ``evidence_digest_sha256`` and top-level canonical ``report_sha256``.
- 100% pure Python ``int`` accounting and statistics (ZERO ``float``, ZERO ``assert``).
- Locked non-authority flags:
  ``execution_eligible: false``, ``release_permitted: false``,
  ``promotion_evaluated: false``, ``counts_toward_direct_5bps_gate: false``.
- Refuses symlinks, symlink ancestors, and output overwrites.
"""

import argparse
import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final, NoReturn
from urllib.parse import urlsplit

import httpx
from eth_abi.abi import decode, encode
from eth_abi.exceptions import DecodingError
from eth_hash.auto import keccak

# Keep the direct script entry point usable outside the repository working directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc import reth_public
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget

PROBE_SCHEMA: Final[str] = "oasis.reth-inflow-taxonomy-probe.v1"
CHAIN_ID: Final[int] = 1
DEFAULT_RPC_URL: Final[str] = "https://ethereum-rpc.publicnode.com"
SOURCE_ALIAS: Final[str] = "publicnode"

# Verified Ethereum Mainnet Rocket Pool & Multicall3 contracts.
ROCKET_STORAGE_ADDRESS: Final[str] = "0x1d8f8f00cfa6758d7be78336684788fb0ee0fa46"
RETH_TOKEN_ADDRESS: Final[str] = "0xae78736cd615f374d3085123a210448e74fc6393"
MULTICALL3_ADDRESS: Final[str] = "0xca11bde05977b3631167028862be2a173976ca11"
ZERO_ADDRESS: Final[str] = "0x0000000000000000000000000000000000000000"
ZERO_HASH32: Final[str] = "0x" + "0" * 64

# RocketStorage lookup keys computed via keccak256.
MINIPOOL_MANAGER_STORAGE_KEY: Final[str] = (
    "0x" + keccak(b"contract.addressrocketMinipoolManager").hex()
)
DEPOSIT_POOL_STORAGE_KEY: Final[str] = "0x" + keccak(b"contract.addressrocketDepositPool").hex()
SMOOTHING_POOL_STORAGE_KEY: Final[str] = "0x" + keccak(b"contract.addressrocketSmoothingPool").hex()
MEGAPOOL_MANAGER_STORAGE_KEY: Final[str] = (
    "0x" + keccak(b"contract.addressrocketMegapoolManager").hex()
)

# Verified ABI function selectors & event topic0 hashes computed via keccak256.
SEL_GET_ADDRESS: Final[str] = "0x" + keccak(b"getAddress(bytes32)")[:4].hex()
SEL_AGGREGATE3: Final[str] = "0x" + keccak(b"aggregate3((address,bool,bytes)[])")[:4].hex()
SEL_GET_MINIPOOL_EXISTS: Final[str] = "0x" + keccak(b"getMinipoolExists(address)")[:4].hex()
SEL_GET_ACTIVE_VALIDATOR_COUNT: Final[str] = "0x" + keccak(b"getActiveValidatorCount()")[:4].hex()
SEL_GET_NODE_SHARE: Final[str] = "0x" + keccak(b"getNodeShare()")[:4].hex()

_SEL_GET_ADDRESS_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_ADDRESS[2:])
_SEL_GET_MINIPOOL_EXISTS_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_MINIPOOL_EXISTS[2:])
_SEL_GET_ACTIVE_VALIDATOR_COUNT_BYTES: Final[bytes] = bytes.fromhex(
    SEL_GET_ACTIVE_VALIDATOR_COUNT[2:]
)
_SEL_GET_NODE_SHARE_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_NODE_SHARE[2:])

ETHER_DEPOSITED_TOPIC0: Final[str] = "0x" + keccak(b"EtherDeposited(address,uint256,uint256)").hex()
TOKENS_BURNED_TOPIC0: Final[str] = (
    "0x" + keccak(b"TokensBurned(address,uint256,uint256,uint256)").hex()
)

# Exact 7 mutually-exclusive source classes.
SOURCE_CLASSES: Final[tuple[str, ...]] = (
    "megapool",
    "node_distributor",
    "minipool_rewards_sweep",
    "minipool_full_exit",
    "deposit_pool",
    "smoothing_pool",
    "other",
)
_SOURCE_CLASS_SET: Final[frozenset[str]] = frozenset(SOURCE_CLASSES)
_NON_MINIPOOL_CLASSES: Final[tuple[str, ...]] = (
    "megapool",
    "node_distributor",
    "deposit_pool",
    "smoothing_pool",
    "other",
)

# Pure-integer unit & protocol bounds.
WAD: Final[int] = 10**18
BPS_SCALE: Final[int] = 10_000
REWARDS_SWEEP_MAX_ETH_WEI: Final[int] = 8 * 10**18
MAX_TOP_SENDERS: Final[int] = 20

DEFAULT_LOOKBACK_BLOCKS: Final[int] = 2_000
MIN_LOOKBACK_BLOCKS: Final[int] = 1
MAX_LOOKBACK_BLOCKS: Final[int] = 20_000

DEFAULT_CHUNK_BLOCKS: Final[int] = 1_000
MIN_CHUNK_BLOCKS: Final[int] = 1
MAX_CHUNK_BLOCKS: Final[int] = 2_000

DEFAULT_CONFIRMATIONS: Final[int] = 12
MIN_CONFIRMATIONS: Final[int] = 0
MAX_CONFIRMATIONS: Final[int] = 100

DEFAULT_BATCH_SIZE: Final[int] = 128
MIN_BATCH_SIZE: Final[int] = 1
MAX_BATCH_SIZE: Final[int] = 256

DEFAULT_MAX_REQUESTS: Final[int] = 80
MIN_MAX_REQUESTS: Final[int] = 10
MAX_MAX_REQUESTS: Final[int] = 500

DEFAULT_MIN_INTERVAL_MS: Final[int] = 100
MAX_MIN_INTERVAL_MS: Final[int] = 60_000

DEFAULT_HTTP_TIMEOUT_S: Final[int] = 30
MIN_HTTP_TIMEOUT_S: Final[int] = 1
MAX_HTTP_TIMEOUT_S: Final[int] = 300

MAX_RESPONSE_BYTES: Final[int] = 32 * 1024 * 1024

ALLOWED_METHODS: Final[frozenset[str]] = frozenset(
    {
        "eth_chainId",
        "eth_getBlockByNumber",
        "eth_call",
        "eth_getLogs",
    }
)

_QTY_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{1,64}$")
_WORD32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{64}$")
_DATA64_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{128}$")
_DATA96_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{192}$")
_HEX_BYTES_RE: Final[re.Pattern[str]] = re.compile(r"^0x(?:[0-9a-fA-F]{2})*$")
_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{40}$")
_LOWER_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{40}$")
_LOWER_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")

_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "provenance",
        "summary",
        "by_source_class",
        "top_senders",
        "evidence",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
        "report_sha256",
    }
)
_PROVENANCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "chain_id",
        "rpc_url_redacted",
        "rocket_storage_address",
        "minipool_manager_address",
        "deposit_pool_address",
        "smoothing_pool_address",
        "megapool_manager_address",
        "reth_address",
        "multicall3_address",
        "from_block",
        "to_block",
        "to_block_hash",
        "to_block_timestamp",
        "block_span",
        "requests_used",
        "rpc_cost_usd_micros",
        "evidence_count",
        "evidence_digest_sha256",
    }
)
_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "total_ether_deposited_events",
        "total_unique_senders",
        "total_deposited_eth_wei",
        "total_tokens_burned_events",
        "total_burned_eth_wei",
        "same_tx_burn_bundled_events",
        "same_tx_burn_bundled_share_bps",
        "same_block_burn_events",
        "same_block_burn_share_bps",
        "distribute_noarg_events",
        "distribute_noarg_event_share_bps",
        "distribute_noarg_eth_wei",
        "distribute_noarg_eth_share_bps",
        "dominant_event_source",
        "dominant_eth_source",
    }
)
_CLASS_ROW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "events_count",
        "unique_senders",
        "event_share_bps",
        "total_eth_wei",
        "eth_share_bps",
        "same_tx_burn_bundled_count",
        "same_tx_burn_share_bps",
        "same_block_burn_count",
        "max_event_eth_wei",
    }
)
_TOP_SENDER_KEYS: Final[frozenset[str]] = frozenset(
    {
        "address",
        "source_class",
        "events_count",
        "total_eth_wei",
        "same_tx_burn_bundled_count",
        "max_event_eth_wei",
    }
)
_EVIDENCE_ENTRY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "id",
        "stage",
        "method",
        "status_code",
        "request_sha256",
        "response_sha256",
    }
)

HttpPost = reth_public.HttpPost
validate_rpc_url = reth_public.validate_rpc_url


class MalformedResponse(ValueError):
    """A JSON-RPC provider response failed structural or semantic validation."""


class ProbeFault(RuntimeError):
    """Single-shot stop fault for the read-only rETH inflow taxonomy probe."""

    def __init__(
        self,
        stage: str,
        error_type: str,
        detail: str,
        *,
        requests_used: int = 0,
        evidence: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        super().__init__(f"{stage}: {error_type}: {detail}")
        self.stage = stage
        self.error_type = error_type
        self.detail = detail
        self.requests_used = requests_used
        self.evidence = [dict(item) for item in evidence]


def _authority_flags() -> dict[str, bool]:
    return {
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


# ---------------------------------------------------------------------------
# Strict JSON, zero-float, authority, URL redaction, and safe filesystem helpers
# ---------------------------------------------------------------------------


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise MalformedResponse(f"duplicate JSON field: {key!r}")
        result[key] = value
    return result


def _reject_number(_: str) -> NoReturn:
    raise MalformedResponse("nonstandard or floating-point JSON number")


def strict_json_loads(raw: bytes) -> object:
    """Parse UTF-8 JSON while rejecting duplicate keys, floats, and NaN/Infinity."""
    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_number,
            parse_float=_reject_number,
        )
    except MalformedResponse:
        raise
    except (UnicodeDecodeError, ValueError) as exc:
        raise MalformedResponse(f"invalid JSON: {type(exc).__name__}") from exc


def _contains_float(value: object) -> bool:
    if isinstance(value, float):
        return True
    if isinstance(value, Mapping):
        return any(_contains_float(k) or _contains_float(v) for k, v in value.items())
    if isinstance(value, list | tuple):
        return any(_contains_float(item) for item in value)
    return False


def _has_unlocked_nested_authority(obj: object) -> bool:
    if isinstance(obj, Mapping):
        for flag in (
            "execution_eligible",
            "release_permitted",
            "promotion_evaluated",
            "counts_toward_direct_5bps_gate",
        ):
            if flag in obj and obj[flag] is not False:
                return True
        return any(_has_unlocked_nested_authority(child) for child in obj.values())
    if isinstance(obj, list | tuple):
        return any(_has_unlocked_nested_authority(child) for child in obj)
    return False


def redact_rpc_url(url: str) -> str:
    """Validate and redact an HTTPS RPC URL so path tokens cannot leak into provenance."""
    validate_rpc_url(url)
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port is not None else host
    path = parts.path if parts.path in {"", "/"} else "/<redacted>"
    return f"{parts.scheme}://{netloc}{path}"


def _is_macos_system_alias(part: Path) -> bool:
    return (
        sys.platform == "darwin"
        and part.parent == Path("/")
        and part.name in {"var", "tmp"}
        and part.resolve() == Path("/private") / part.name
    )


def _reject_symlink_ancestors(path: Path, label: str) -> None:
    for part in (path, *path.absolute().parents):
        if part.is_symlink() and not _is_macos_system_alias(part):
            raise ValueError(f"refusing symlink component in {label}: {part}")


def _preflight_exclusive_output(out_path: Path, label: str) -> Path:
    _reject_symlink_ancestors(out_path, label)
    if out_path.is_symlink() or out_path.exists():
        raise FileExistsError(
            f"refusing to overwrite existing path or symlink ({label}): {out_path}"
        )
    parent = out_path.parent
    if parent.exists():
        _reject_symlink_ancestors(parent, f"{label} parent")
        if not parent.is_dir():
            raise ValueError(f"{label} parent is not a directory: {parent}")
    return parent


def _write_exclusive_bytes(out_path: Path, encoded: bytes, *, label: str, suffix: str) -> None:
    parent = _preflight_exclusive_output(out_path, label)
    if not parent.exists():
        parent.mkdir(parents=True, exist_ok=True)
    _reject_symlink_ancestors(parent, f"{label} parent")
    if not parent.is_dir():
        raise ValueError(f"{label} parent is not a directory: {parent}")
    with tempfile.NamedTemporaryFile(
        dir=parent, prefix=".tmp-inflow-taxonomy-", suffix=suffix
    ) as staged:
        staged.write(encoded)
        staged.flush()
        os.fchmod(staged.fileno(), 0o644)
        os.fsync(staged.fileno())
        os.link(staged.name, out_path)


def write_exclusive_canonical_json(out_path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write canonical JSON (0644) to a new path; refuse symlinks and overwrites."""
    if _contains_float(payload):
        raise ValueError("refusing to write JSON payload containing floats")
    encoded = canonical_json(payload) + b"\n"
    _write_exclusive_bytes(out_path, encoded, label="--out", suffix=".json")


def write_exclusive_markdown(out_path: Path, content: str) -> None:
    """Atomically write UTF-8 Markdown (0644) to a new path; refuse symlinks and overwrites."""
    encoded = content.encode("utf-8")
    _write_exclusive_bytes(out_path, encoded, label="--markdown-out", suffix=".md")


# ---------------------------------------------------------------------------
# Pure-integer scalar, hex, ABI, block header, and log decoding helpers
# ---------------------------------------------------------------------------


def _is_nonneg_int(value: object) -> bool:
    return type(value) is int and value >= 0


def _is_pos_int(value: object) -> bool:
    return type(value) is int and value >= 1


def _is_sha256(value: object) -> bool:
    return type(value) is str and _SHA256_RE.fullmatch(value) is not None


def _is_lower_addr(value: object) -> bool:
    return type(value) is str and _LOWER_ADDR_RE.fullmatch(value) is not None


def _is_lower_hash32(value: object) -> bool:
    return type(value) is str and _LOWER_HASH32_RE.fullmatch(value) is not None


def _is_nonneg_dec_str(value: object) -> bool:
    return type(value) is str and _NONNEG_DEC_RE.fullmatch(value) is not None


def _parse_hex_qty(value: object, label: str) -> int:
    if type(value) is not str or _QTY_RE.fullmatch(value) is None:
        raise MalformedResponse(f"{label} must be a hex quantity")
    return int(value, 16)


def _parse_hash32(value: object, label: str) -> str:
    if type(value) is not str or _WORD32_RE.fullmatch(value) is None:
        raise MalformedResponse(f"{label} must be a 32-byte hex string")
    return value.lower()


def _parse_address(value: object, label: str) -> str:
    if type(value) is not str or _ADDR_RE.fullmatch(value) is None:
        raise MalformedResponse(f"{label} must be a 20-byte hex address")
    return value.lower()


def decode_word_address(data: bytes, label: str) -> str:
    """Decode one 32-byte ABI address word; reject nonzero high 12 padding bytes."""
    if len(data) != 32:
        raise MalformedResponse(f"{label} must return 32 bytes, got {len(data)}")
    if data[:12] != b"\x00" * 12:
        raise MalformedResponse(f"{label} ABI address has nonzero upper 12 bytes")
    return "0x" + data[12:].hex()


def decode_word_bool(data: bytes, label: str) -> bool:
    """Decode one 32-byte ABI bool word; reject values other than 0 or 1."""
    if len(data) != 32:
        raise MalformedResponse(f"{label} must return 32 bytes, got {len(data)}")
    if data[:31] != b"\x00" * 31 or data[31] not in (0, 1):
        raise MalformedResponse(f"{label} returned non-canonical ABI bool word")
    return data[31] == 1


def encode_get_address_calldata(storage_key_hex: str) -> bytes:
    """Encode ``RocketStorage.getAddress(bytes32)`` subcall calldata."""
    if not _is_lower_hash32(storage_key_hex):
        raise ValueError("storage_key_hex must be a lowercase 32-byte hex hash")
    return _SEL_GET_ADDRESS_BYTES + bytes.fromhex(storage_key_hex[2:])


def encode_get_minipool_exists_calldata(address: str) -> bytes:
    """Encode ``RocketMinipoolManager.getMinipoolExists(address)`` subcall calldata."""
    if not _is_lower_addr(address):
        raise ValueError("address must be a lowercase 20-byte hex address")
    return _SEL_GET_MINIPOOL_EXISTS_BYTES + (b"\x00" * 12) + bytes.fromhex(address[2:])


def encode_aggregate3_calldata(calls: Sequence[tuple[str, bool, bytes]]) -> str:
    """Encode ``Multicall3.aggregate3((address,bool,bytes)[])`` hex calldata."""
    packed: list[tuple[str, bool, bytes]] = []
    for target, allow_failure, data in calls:
        if not _is_lower_addr(target):
            raise ValueError(f"multicall target must be a lowercase hex address: {target!r}")
        if type(allow_failure) is not bool:
            raise TypeError("allow_failure must be a strict bool")
        packed.append((target, allow_failure, data))
    return SEL_AGGREGATE3 + encode(["(address,bool,bytes)[]"], [packed]).hex()


def decode_aggregate3_result(
    result: object, expected_count: int, label: str
) -> list[tuple[bool, bytes]]:
    """Decode ``Multicall3.aggregate3`` ABI return bytes fail-closed."""
    if type(result) is not str or _HEX_BYTES_RE.fullmatch(result) is None:
        raise MalformedResponse(f"{label} must return an even-length 0x hex string")
    raw = bytes.fromhex(result[2:])
    try:
        (decoded,) = decode(["(bool,bytes)[]"], raw, strict=True)
    except DecodingError as exc:
        raise MalformedResponse(f"{label} invalid Multicall3.aggregate3 ABI return") from exc
    if len(decoded) != expected_count:
        raise MalformedResponse(
            f"{label} Multicall3 result count {len(decoded)} != expected {expected_count}"
        )
    out: list[tuple[bool, bytes]] = []
    for item in decoded:
        success, ret = item
        if type(success) is not bool or not isinstance(ret, bytes):
            raise MalformedResponse(f"{label} invalid Multicall3 result element types")
        out.append((success, ret))
    return out


def _parse_block_header(raw: object, *, expected_number: int | None = None) -> tuple[int, str, int]:
    if not isinstance(raw, dict):
        raise MalformedResponse("block header must be an object")
    number = _parse_hex_qty(raw.get("number"), "block.number")
    block_hash = _parse_hash32(raw.get("hash"), "block.hash")
    timestamp = _parse_hex_qty(raw.get("timestamp"), "block.timestamp")
    if block_hash == ZERO_HASH32:
        raise MalformedResponse("block.hash must not be zero")
    if timestamp < 1:
        raise MalformedResponse("block.timestamp must be >= 1")
    if expected_number is not None and number != expected_number:
        raise MalformedResponse(f"block.number {number} != expected {expected_number}")
    return number, block_hash, timestamp


def decode_ether_deposited_log(log: object) -> dict[str, Any]:
    """Decode one ``RocketTokenRETH.EtherDeposited`` log; fail closed on removed/malformed."""
    if not isinstance(log, dict):
        raise MalformedResponse("EtherDeposited log must be an object")
    if "removed" in log and log["removed"] is not False:
        raise MalformedResponse("removed (reorged) EtherDeposited log rejected")
    if _parse_address(log.get("address"), "log.address") != RETH_TOKEN_ADDRESS:
        raise MalformedResponse("EtherDeposited log address is not rETH")
    topics = log.get("topics")
    if not isinstance(topics, list) or len(topics) != 2:
        raise MalformedResponse("EtherDeposited log must have exactly two topics")
    if _parse_hash32(topics[0], "topic0") != ETHER_DEPOSITED_TOPIC0:
        raise MalformedResponse("log topic0 is not EtherDeposited")
    topic1 = _parse_hash32(topics[1], "topic1")
    if topic1[2:26] != "0" * 24:
        raise MalformedResponse("EtherDeposited from topic has nonzero high bytes")
    from_address = "0x" + topic1[26:]
    if from_address == ZERO_ADDRESS:
        raise MalformedResponse("EtherDeposited from address must not be zero")
    data = log.get("data")
    if type(data) is not str or _DATA64_RE.fullmatch(data) is None:
        raise MalformedResponse("EtherDeposited data must be two 32-byte words")
    amount_eth_wei = int(data[2:66], 16)
    event_time = int(data[66:130], 16)
    block_hash = _parse_hash32(log.get("blockHash"), "log.blockHash")
    tx_hash = _parse_hash32(log.get("transactionHash"), "log.transactionHash")
    if block_hash == ZERO_HASH32 or tx_hash == ZERO_HASH32:
        raise MalformedResponse("EtherDeposited log hashes must not be zero")
    return {
        "block_number": _parse_hex_qty(log.get("blockNumber"), "log.blockNumber"),
        "block_hash": block_hash,
        "tx_hash": tx_hash,
        "tx_index": _parse_hex_qty(log.get("transactionIndex"), "log.transactionIndex"),
        "log_index": _parse_hex_qty(log.get("logIndex"), "log.logIndex"),
        "from_address": from_address,
        "amount_eth_wei": amount_eth_wei,
        "event_time": event_time,
    }


def decode_tokens_burned_log(log: object) -> dict[str, Any]:
    """Decode one ``RocketTokenRETH.TokensBurned`` log; fail closed on removed/malformed."""
    if not isinstance(log, dict):
        raise MalformedResponse("TokensBurned log must be an object")
    if "removed" in log and log["removed"] is not False:
        raise MalformedResponse("removed (reorged) TokensBurned log rejected")
    if _parse_address(log.get("address"), "log.address") != RETH_TOKEN_ADDRESS:
        raise MalformedResponse("TokensBurned log address is not rETH")
    topics = log.get("topics")
    if not isinstance(topics, list) or len(topics) != 2:
        raise MalformedResponse("TokensBurned log must have exactly two topics")
    if _parse_hash32(topics[0], "topic0") != TOKENS_BURNED_TOPIC0:
        raise MalformedResponse("log topic0 is not TokensBurned")
    topic1 = _parse_hash32(topics[1], "topic1")
    if topic1[2:26] != "0" * 24:
        raise MalformedResponse("TokensBurned burner topic has nonzero high bytes")
    data = log.get("data")
    if type(data) is not str or _DATA96_RE.fullmatch(data) is None:
        raise MalformedResponse("TokensBurned data must be three 32-byte words")
    reth_wei = int(data[2:66], 16)
    eth_wei = int(data[66:130], 16)
    event_time = int(data[130:194], 16)
    block_hash = _parse_hash32(log.get("blockHash"), "log.blockHash")
    tx_hash = _parse_hash32(log.get("transactionHash"), "log.transactionHash")
    if block_hash == ZERO_HASH32 or tx_hash == ZERO_HASH32:
        raise MalformedResponse("TokensBurned log hashes must not be zero")
    return {
        "block_number": _parse_hex_qty(log.get("blockNumber"), "log.blockNumber"),
        "block_hash": block_hash,
        "tx_hash": tx_hash,
        "tx_index": _parse_hex_qty(log.get("transactionIndex"), "log.transactionIndex"),
        "log_index": _parse_hex_qty(log.get("logIndex"), "log.logIndex"),
        "burner": "0x" + topic1[26:],
        "reth_wei": reth_wei,
        "eth_wei": eth_wei,
        "event_time": event_time,
    }


def _ceil_div(numerator: int, denominator: int) -> int:
    if numerator <= 0:
        return 0
    return (numerator + denominator - 1) // denominator


def _share_bps(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        return 0
    return (numerator * BPS_SCALE) // denominator


def worst_case_base_requests(
    *,
    lookback_blocks: int,
    chunk_blocks: int,
    confirmations: int,
    to_block: int | None = None,
) -> int:
    """Return exact worst-case RPC call count for base metadata + RocketStorage + log chunks."""
    chunks = _ceil_div(lookback_blocks, chunk_blocks)
    block_calls = 2 if (confirmations > 0 or to_block is not None) else 1
    # eth_chainId(1) + latest/confirmed block(1..2) + 1 Multicall3 resolve(4 keys)
    # + 2 * chunks eth_getLogs (EtherDeposited + TokensBurned)
    return 1 + block_calls + 1 + 2 * chunks


def classify_unknown_sender_probe(
    *,
    minipool_result: tuple[bool, bytes],
    active_validator_count_result: tuple[bool, bytes],
    node_share_result: tuple[bool, bytes],
    sender: str,
) -> str:
    """Classify one non-deposit-pool/non-smoothing-pool sender from its 3 Multicall3 probes.

    Returns one of ``"minipool"``, ``"megapool"``, ``"node_distributor"``, or ``"other"``.
    Fails closed with ``MalformedResponse`` if ``RocketMinipoolManager.getMinipoolExists`` reverts
    or returns a non-canonical ABI bool word.
    """
    ok_mp, ret_mp = minipool_result
    if not ok_mp:
        raise MalformedResponse(f"getMinipoolExists({sender}) subcall reverted")
    if decode_word_bool(ret_mp, f"getMinipoolExists({sender})"):
        return "minipool"

    ok_active, ret_active = active_validator_count_result
    ok_share, ret_share = node_share_result
    active_word_ok = ok_active and len(ret_active) == 32
    share_word_ok = ok_share and len(ret_share) == 32

    if active_word_ok and not ok_share:
        return "megapool"
    if share_word_ok and not ok_active:
        return "node_distributor"
    return "other"


def _compute_dominant_sources(
    by_source_class: Mapping[str, Mapping[str, Any]],
) -> tuple[str | None, str | None]:
    best_event_cls: str | None = None
    best_event_count = 0
    best_eth_cls: str | None = None
    best_eth_wei = 0
    for cls in SOURCE_CLASSES:
        row = by_source_class[cls]
        ev_count = row["events_count"]
        eth_wei = int(row["total_eth_wei"], 10)
        if ev_count > best_event_count:
            best_event_count = ev_count
            best_event_cls = cls
        if eth_wei > best_eth_wei:
            best_eth_wei = eth_wei
            best_eth_cls = cls
    return best_event_cls, best_eth_cls


# ---------------------------------------------------------------------------
# Pure-integer multi-source inflow taxonomy analysis
# ---------------------------------------------------------------------------


def analyze_inflow_taxonomy(
    *,
    ether_deposited_logs: Sequence[Mapping[str, Any]],
    tokens_burned_logs: Sequence[Mapping[str, Any]],
    deposit_pool_address: str,
    smoothing_pool_address: str,
    sender_kinds: Mapping[str, str],
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Compute exact pure-integer taxonomy ``summary``, ``by_source_class``, and ``top_senders``."""
    if not _is_lower_addr(deposit_pool_address) or deposit_pool_address == ZERO_ADDRESS:
        raise ValueError("deposit_pool_address must be a non-zero lowercase hex address")
    if not _is_lower_addr(smoothing_pool_address) or smoothing_pool_address == ZERO_ADDRESS:
        raise ValueError("smoothing_pool_address must be a non-zero lowercase hex address")
    if deposit_pool_address == smoothing_pool_address:
        raise ValueError("deposit_pool_address and smoothing_pool_address must differ")

    burn_tx_keys: set[tuple[int, str]] = {
        (b["block_number"], b["tx_hash"]) for b in tokens_burned_logs
    }
    burn_blocks: set[int] = {b["block_number"] for b in tokens_burned_logs}
    total_tokens_burned_events = len(tokens_burned_logs)
    total_burned_eth_wei = sum(int(b["eth_wei"]) for b in tokens_burned_logs)

    class_events: dict[str, int] = dict.fromkeys(SOURCE_CLASSES, 0)
    class_senders: dict[str, set[str]] = {cls: set() for cls in SOURCE_CLASSES}
    class_eth_wei: dict[str, int] = dict.fromkeys(SOURCE_CLASSES, 0)
    class_same_tx_burn: dict[str, int] = dict.fromkeys(SOURCE_CLASSES, 0)
    class_same_block_burn: dict[str, int] = dict.fromkeys(SOURCE_CLASSES, 0)
    class_max_eth_wei: dict[str, int] = dict.fromkeys(SOURCE_CLASSES, 0)

    sender_acc: dict[str, dict[str, Any]] = {}
    total_events = 0
    total_deposited_eth_wei = 0
    same_tx_burn_total = 0
    same_block_burn_total = 0

    for ev in ether_deposited_logs:
        sender: str = ev["from_address"]
        amount_wei = int(ev["amount_eth_wei"])
        blk = int(ev["block_number"])
        tx_hash: str = ev["tx_hash"]

        if sender == deposit_pool_address:
            base_kind = "deposit_pool"
            source_class = "deposit_pool"
        elif sender == smoothing_pool_address:
            base_kind = "smoothing_pool"
            source_class = "smoothing_pool"
        else:
            kind = sender_kinds.get(sender)
            if kind == "minipool":
                base_kind = "minipool"
                source_class = (
                    "minipool_rewards_sweep"
                    if amount_wei < REWARDS_SWEEP_MAX_ETH_WEI
                    else "minipool_full_exit"
                )
            elif kind in {"megapool", "node_distributor", "other"}:
                base_kind = kind
                source_class = kind
            else:
                raise ValueError(f"missing or invalid classification for sender {sender}")

        same_tx = (blk, tx_hash) in burn_tx_keys
        same_block = blk in burn_blocks

        total_events += 1
        total_deposited_eth_wei += amount_wei
        if same_tx:
            same_tx_burn_total += 1
        if same_block:
            same_block_burn_total += 1

        class_events[source_class] += 1
        class_senders[source_class].add(sender)
        class_eth_wei[source_class] += amount_wei
        if same_tx:
            class_same_tx_burn[source_class] += 1
        if same_block:
            class_same_block_burn[source_class] += 1
        if amount_wei > class_max_eth_wei[source_class]:
            class_max_eth_wei[source_class] = amount_wei

        s_entry = sender_acc.get(sender)
        if s_entry is None:
            s_entry = {
                "address": sender,
                "base_kind": base_kind,
                "has_full_exit": False,
                "events_count": 0,
                "total_eth_wei": 0,
                "same_tx_burn_bundled_count": 0,
                "max_event_eth_wei": 0,
            }
            sender_acc[sender] = s_entry
        s_entry["events_count"] += 1
        s_entry["total_eth_wei"] += amount_wei
        if same_tx:
            s_entry["same_tx_burn_bundled_count"] += 1
        if amount_wei > s_entry["max_event_eth_wei"]:
            s_entry["max_event_eth_wei"] = amount_wei
        if base_kind == "minipool" and amount_wei >= REWARDS_SWEEP_MAX_ETH_WEI:
            s_entry["has_full_exit"] = True

    by_source_class: dict[str, dict[str, Any]] = {}
    for cls in SOURCE_CLASSES:
        ev_cnt = class_events[cls]
        eth_sum = class_eth_wei[cls]
        tx_burn_cnt = class_same_tx_burn[cls]
        by_source_class[cls] = {
            "events_count": ev_cnt,
            "unique_senders": len(class_senders[cls]),
            "event_share_bps": _share_bps(ev_cnt, total_events),
            "total_eth_wei": str(eth_sum),
            "eth_share_bps": _share_bps(eth_sum, total_deposited_eth_wei),
            "same_tx_burn_bundled_count": tx_burn_cnt,
            "same_tx_burn_share_bps": _share_bps(tx_burn_cnt, ev_cnt),
            "same_block_burn_count": class_same_block_burn[cls],
            "max_event_eth_wei": str(class_max_eth_wei[cls]),
        }

    distribute_noarg_events = class_events["megapool"] + class_events["node_distributor"]
    distribute_noarg_eth_wei = class_eth_wei["megapool"] + class_eth_wei["node_distributor"]
    dominant_event_source, dominant_eth_source = _compute_dominant_sources(by_source_class)

    summary: dict[str, Any] = {
        "total_ether_deposited_events": total_events,
        "total_unique_senders": len(sender_acc),
        "total_deposited_eth_wei": str(total_deposited_eth_wei),
        "total_tokens_burned_events": total_tokens_burned_events,
        "total_burned_eth_wei": str(total_burned_eth_wei),
        "same_tx_burn_bundled_events": same_tx_burn_total,
        "same_tx_burn_bundled_share_bps": _share_bps(same_tx_burn_total, total_events),
        "same_block_burn_events": same_block_burn_total,
        "same_block_burn_share_bps": _share_bps(same_block_burn_total, total_events),
        "distribute_noarg_events": distribute_noarg_events,
        "distribute_noarg_event_share_bps": _share_bps(distribute_noarg_events, total_events),
        "distribute_noarg_eth_wei": str(distribute_noarg_eth_wei),
        "distribute_noarg_eth_share_bps": _share_bps(
            distribute_noarg_eth_wei, total_deposited_eth_wei
        ),
        "dominant_event_source": dominant_event_source,
        "dominant_eth_source": dominant_eth_source,
    }

    ranked = sorted(
        sender_acc.values(),
        key=lambda row: (-row["total_eth_wei"], -row["events_count"], row["address"]),
    )[:MAX_TOP_SENDERS]
    top_senders: list[dict[str, Any]] = []
    for row in ranked:
        if row["base_kind"] == "minipool":
            reported_class = (
                "minipool_full_exit" if row["has_full_exit"] else "minipool_rewards_sweep"
            )
        else:
            reported_class = row["base_kind"]
        top_senders.append(
            {
                "address": row["address"],
                "source_class": reported_class,
                "events_count": row["events_count"],
                "total_eth_wei": str(row["total_eth_wei"]),
                "same_tx_burn_bundled_count": row["same_tx_burn_bundled_count"],
                "max_event_eth_wei": str(row["max_event_eth_wei"]),
            }
        )

    return summary, by_source_class, top_senders


# ---------------------------------------------------------------------------
# Ledger-bounded single-shot JSON-RPC client
# ---------------------------------------------------------------------------


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


def _sleep_ms(wait_ms: int) -> None:
    if wait_ms <= 0:
        return
    # Integer millisecond budget delay; never enters accounting or JSON output.
    time.sleep((wait_ms + 1) / 1000)


def make_http_post(timeout_s: int = DEFAULT_HTTP_TIMEOUT_S) -> tuple[httpx.Client, HttpPost]:
    client = httpx.Client(timeout=timeout_s, follow_redirects=False, trust_env=False)
    return client, reth_public.bounded_post(client, MAX_RESPONSE_BYTES, MalformedResponse)


class _ProbeRpc:
    """Original-ledger bounded JSON-RPC lane with single-shot stop and SHA-256 provenance."""

    def __init__(
        self,
        ledger_path: Path,
        url: str,
        policy: BudgetPolicy,
        http_post: HttpPost,
        clock: Callable[[], int],
        sleep_ms: Callable[[int], None],
    ) -> None:
        self.ledger_path = ledger_path
        self.url = url
        self.policies = (policy,)
        self.http_post = http_post
        self.clock = clock
        self.sleep_ms = sleep_ms
        self.count = 0
        self.evidence: list[dict[str, Any]] = []

    def used_on_ledger(self) -> int:
        with RpcBudget(self.ledger_path, self.policies, read_only=True) as budget:
            return budget.counts()[SOURCE_ALIAS]

    def remaining_on_ledger(self) -> int:
        return self.policies[0].max_requests - self.used_on_ledger()

    def call(self, stage: str, method: str, params: list[object]) -> object:
        if method not in ALLOWED_METHODS:
            raise ProbeFault(
                stage,
                "MethodNotAllowed",
                method,
                requests_used=self.count,
                evidence=self.evidence,
            )
        try:
            while True:
                with RpcBudget(self.ledger_path, self.policies, require_existing=True) as budget:
                    wait = budget.reserve_now(SOURCE_ALIAS, clock=self.clock)
                if not wait:
                    break
                self.sleep_ms(wait)
        except ValueError as exc:
            raise ProbeFault(
                stage,
                "BudgetRefused",
                str(exc),
                requests_used=self.count,
                evidence=self.evidence,
            ) from exc

        self.count += 1
        call_id = self.count
        body = canonical_json({"jsonrpc": "2.0", "id": call_id, "method": method, "params": params})
        status = 0
        raw = b""
        transport_error: Exception | None = None
        try:
            status, raw = self.http_post(self.url, body)
        except (httpx.HTTPError, OSError, MalformedResponse) as exc:
            transport_error = exc

        self.evidence.append(
            {
                "id": call_id,
                "stage": stage,
                "method": method,
                "status_code": status,
                "request_sha256": sha256_hex(body),
                "response_sha256": sha256_hex(raw),
            }
        )

        if transport_error is not None:
            raise ProbeFault(
                stage,
                "TransportError",
                type(transport_error).__name__,
                requests_used=self.count,
                evidence=self.evidence,
            )
        if status == 429:
            raise ProbeFault(
                stage,
                "RateLimited",
                "HTTP 429",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if status != 200:
            raise ProbeFault(
                stage,
                "HttpStatus",
                f"HTTP {status}",
                requests_used=self.count,
                evidence=self.evidence,
            )

        try:
            envelope = strict_json_loads(raw)
        except MalformedResponse as exc:
            raise ProbeFault(
                stage,
                "MalformedResponse",
                str(exc),
                requests_used=self.count,
                evidence=self.evidence,
            ) from exc

        if not isinstance(envelope, dict) or envelope.get("jsonrpc") != "2.0":
            raise ProbeFault(
                stage,
                "MalformedResponse",
                "not a JSON-RPC 2.0 object",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if envelope.get("id") != call_id:
            raise ProbeFault(
                stage,
                "MalformedResponse",
                "JSON-RPC id mismatch",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if "error" in envelope:
            err = envelope["error"]
            code = err.get("code") if isinstance(err, dict) else None
            raise ProbeFault(
                stage,
                "JsonRpcError",
                f"code {code!r}",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if "result" not in envelope:
            raise ProbeFault(
                stage,
                "MalformedResponse",
                "missing result",
                requests_used=self.count,
                evidence=self.evidence,
            )
        return envelope["result"]

    def multicall3_chunked(
        self,
        stage: str,
        calls: Sequence[tuple[str, bool, bytes]],
        *,
        pinned_tag: str,
        batch_size: int,
    ) -> list[tuple[bool, bytes]]:
        """Execute ``calls`` via bounded ``Multicall3.aggregate3`` chunks at ``pinned_tag``."""
        results: list[tuple[bool, bytes]] = []
        for offset in range(0, len(calls), batch_size):
            chunk = calls[offset : offset + batch_size]
            calldata = encode_aggregate3_calldata(chunk)
            raw = self.call(
                stage,
                "eth_call",
                [{"to": MULTICALL3_ADDRESS, "data": calldata}, pinned_tag],
            )
            try:
                decoded = decode_aggregate3_result(raw, len(chunk), stage)
            except MalformedResponse as exc:
                raise ProbeFault(
                    stage,
                    "MalformedResponse",
                    str(exc),
                    requests_used=self.count,
                    evidence=self.evidence,
                ) from exc
            results.extend(decoded)
        return results


def _validate_probe_params(
    *,
    rpc_url: str,
    to_block: int | None,
    lookback_blocks: int,
    chunk_blocks: int,
    confirmations: int,
    batch_size: int,
    max_requests: int,
    min_interval_ms: int,
    http_timeout_s: int,
) -> str:
    redacted_url = redact_rpc_url(rpc_url)
    if to_block is not None and not _is_nonneg_int(to_block):
        raise ValueError("to_block must be a non-negative integer")
    checks: tuple[tuple[str, object, int, int], ...] = (
        ("lookback_blocks", lookback_blocks, MIN_LOOKBACK_BLOCKS, MAX_LOOKBACK_BLOCKS),
        ("chunk_blocks", chunk_blocks, MIN_CHUNK_BLOCKS, MAX_CHUNK_BLOCKS),
        ("confirmations", confirmations, MIN_CONFIRMATIONS, MAX_CONFIRMATIONS),
        ("batch_size", batch_size, MIN_BATCH_SIZE, MAX_BATCH_SIZE),
        ("max_requests", max_requests, MIN_MAX_REQUESTS, MAX_MAX_REQUESTS),
        ("min_interval_ms", min_interval_ms, 0, MAX_MIN_INTERVAL_MS),
        ("http_timeout_s", http_timeout_s, MIN_HTTP_TIMEOUT_S, MAX_HTTP_TIMEOUT_S),
    )
    for label, value, low, high in checks:
        if type(value) is not int or not (low <= value <= high):
            raise ValueError(f"{label} must be an integer in {low}..{high}")
    return redacted_url


def _prepare_ledger(*, ledger_db: Path, policy: BudgetPolicy) -> None:
    _reject_symlink_ancestors(ledger_db, "--ledger-db")
    if ledger_db.is_symlink():
        raise ValueError(f"refusing symlink ledger: {ledger_db}")
    if ledger_db.exists():
        if not ledger_db.is_file():
            raise ValueError(f"ledger path is not a regular file: {ledger_db}")
        with RpcBudget(ledger_db, (policy,), require_existing=True):
            pass
    else:
        parent = ledger_db.parent
        if not parent.exists():
            parent.mkdir(parents=True, exist_ok=True)
        _reject_symlink_ancestors(parent, "ledger parent")
        with RpcBudget(ledger_db, (policy,)):
            pass


def seal_probe_report(body: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` over all fields except ``report_sha256``."""
    stripped = {k: v for k, v in body.items() if k != "report_sha256"}
    if _contains_float(stripped):
        raise ValueError("cannot seal report containing floats")
    digest = sha256_hex(canonical_json(stripped))
    return {**stripped, "report_sha256": digest}


def run_inflow_taxonomy_probe(
    *,
    ledger_db: Path,
    rpc_url: str = DEFAULT_RPC_URL,
    to_block: int | None = None,
    lookback_blocks: int = DEFAULT_LOOKBACK_BLOCKS,
    chunk_blocks: int = DEFAULT_CHUNK_BLOCKS,
    confirmations: int = DEFAULT_CONFIRMATIONS,
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    min_interval_ms: int = DEFAULT_MIN_INTERVAL_MS,
    http_timeout_s: int = DEFAULT_HTTP_TIMEOUT_S,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep_ms: Callable[[int], None] = _sleep_ms,
) -> dict[str, Any]:
    """Execute the bounded read-only Mainnet rETH inflow taxonomy probe and return sealed JSON."""
    redacted_url = _validate_probe_params(
        rpc_url=rpc_url,
        to_block=to_block,
        lookback_blocks=lookback_blocks,
        chunk_blocks=chunk_blocks,
        confirmations=confirmations,
        batch_size=batch_size,
        max_requests=max_requests,
        min_interval_ms=min_interval_ms,
        http_timeout_s=http_timeout_s,
    )
    base_needed = worst_case_base_requests(
        lookback_blocks=lookback_blocks,
        chunk_blocks=chunk_blocks,
        confirmations=confirmations,
        to_block=to_block,
    )
    if max_requests < base_needed:
        raise ProbeFault(
            "preflight",
            "BudgetRefused",
            f"max_requests ({max_requests}) below worst-case base+log required ({base_needed})",
            requests_used=0,
            evidence=(),
        )
    policy = BudgetPolicy(SOURCE_ALIAS, max_requests, min_interval_ms)
    _prepare_ledger(ledger_db=ledger_db, policy=policy)

    owned_client: httpx.Client | None = None
    if http_post is None:
        owned_client, active_post = make_http_post(http_timeout_s)
    else:
        active_post = http_post

    rpc = _ProbeRpc(ledger_db, rpc_url, policy, active_post, clock, sleep_ms)
    remaining = rpc.remaining_on_ledger()
    if remaining < base_needed:
        if owned_client is not None:
            owned_client.close()
        raise ProbeFault(
            "preflight",
            "BudgetRefused",
            f"remaining ledger quota ({remaining}) below worst-case base+log required "
            f"({base_needed})",
            requests_used=0,
            evidence=(),
        )

    try:
        # 1. Verify eth_chainId == 1 and pin confirmed block header (to_block).
        raw_chain_id = rpc.call("chain_id", "eth_chainId", [])
        try:
            chain_id = _parse_hex_qty(raw_chain_id, "eth_chainId")
        except MalformedResponse as exc:
            raise ProbeFault(
                "chain_id",
                "MalformedResponse",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc
        if chain_id != CHAIN_ID:
            raise ProbeFault(
                "chain_id",
                "ChainIdMismatch",
                f"expected chain_id {CHAIN_ID}, got {chain_id}",
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )

        raw_latest = rpc.call("latest_block", "eth_getBlockByNumber", ["latest", False])
        try:
            head_number, head_hash, head_timestamp = _parse_block_header(raw_latest)
        except MalformedResponse as exc:
            raise ProbeFault(
                "latest_block",
                "MalformedResponse",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc

        confirmed_ceiling = head_number - confirmations
        if confirmed_ceiling < 0:
            raise ProbeFault(
                "confirmed_block",
                "WindowAheadOfHead",
                f"head {head_number} below confirmations {confirmations}",
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )
        pinned_to_block = confirmed_ceiling if to_block is None else to_block
        if pinned_to_block > confirmed_ceiling:
            raise ProbeFault(
                "confirmed_block",
                "UnconfirmedBlock",
                (
                    f"requested to_block {pinned_to_block} exceeds confirmed ceiling "
                    f"{confirmed_ceiling}"
                ),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )

        if pinned_to_block == head_number:
            to_block_hash = head_hash
            to_block_timestamp = head_timestamp
        else:
            raw_confirmed = rpc.call(
                "confirmed_block", "eth_getBlockByNumber", [hex(pinned_to_block), False]
            )
            try:
                _, to_block_hash, to_block_timestamp = _parse_block_header(
                    raw_confirmed, expected_number=pinned_to_block
                )
            except MalformedResponse as exc:
                raise ProbeFault(
                    "confirmed_block",
                    "MalformedResponse",
                    str(exc),
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                ) from exc

        from_block = max(0, pinned_to_block - lookback_blocks + 1)
        block_span = pinned_to_block - from_block + 1
        pinned_tag = hex(pinned_to_block)

        # 2. Resolve 4 Rocket Pool contracts via RocketStorage.getAddress in ONE Multicall3 batch.
        resolve_specs: tuple[tuple[str, str], ...] = (
            ("rocketMinipoolManager", MINIPOOL_MANAGER_STORAGE_KEY),
            ("rocketDepositPool", DEPOSIT_POOL_STORAGE_KEY),
            ("rocketSmoothingPool", SMOOTHING_POOL_STORAGE_KEY),
            ("rocketMegapoolManager", MEGAPOOL_MANAGER_STORAGE_KEY),
        )
        resolve_calls = [
            (ROCKET_STORAGE_ADDRESS, False, encode_get_address_calldata(storage_key))
            for _, storage_key in resolve_specs
        ]
        resolve_calldata = encode_aggregate3_calldata(resolve_calls)
        raw_resolve = rpc.call(
            "resolve_rocket_contracts",
            "eth_call",
            [{"to": MULTICALL3_ADDRESS, "data": resolve_calldata}, pinned_tag],
        )
        try:
            decoded_resolve = decode_aggregate3_result(
                raw_resolve, len(resolve_specs), "resolve_rocket_contracts"
            )
            resolved_addrs: dict[str, str] = {}
            for (name, _), (ok, ret_bytes) in zip(resolve_specs, decoded_resolve, strict=True):
                if not ok:
                    raise MalformedResponse(f"RocketStorage.getAddress({name}) reverted")
                addr = decode_word_address(ret_bytes, f"RocketStorage.getAddress({name})")
                if addr == ZERO_ADDRESS:
                    raise MalformedResponse(f"RocketStorage.getAddress({name}) resolved zero")
                resolved_addrs[name] = addr
            if resolved_addrs["rocketDepositPool"] == resolved_addrs["rocketSmoothingPool"]:
                raise MalformedResponse(
                    "rocketDepositPool and rocketSmoothingPool resolved identical address"
                )
        except MalformedResponse as exc:
            raise ProbeFault(
                "resolve_rocket_contracts",
                "MalformedResponse",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc

        minipool_manager_address = resolved_addrs["rocketMinipoolManager"]
        deposit_pool_address = resolved_addrs["rocketDepositPool"]
        smoothing_pool_address = resolved_addrs["rocketSmoothingPool"]
        megapool_manager_address = resolved_addrs["rocketMegapoolManager"]

        # 3. Fetch chunked EtherDeposited & TokensBurned logs across [from_block, pinned_to_block].
        block_hashes: dict[int, str] = {pinned_to_block: to_block_hash}
        seen_dep_keys: set[tuple[str, int]] = set()
        seen_burn_keys: set[tuple[str, int]] = set()
        deposits_parsed: list[dict[str, Any]] = []
        burns_parsed: list[dict[str, Any]] = []

        cursor = from_block
        while cursor <= pinned_to_block:
            chunk_end = min(cursor + chunk_blocks - 1, pinned_to_block)

            raw_dep_logs = rpc.call(
                "logs_ether_deposited",
                "eth_getLogs",
                [
                    {
                        "address": RETH_TOKEN_ADDRESS,
                        "topics": [ETHER_DEPOSITED_TOPIC0],
                        "fromBlock": hex(cursor),
                        "toBlock": hex(chunk_end),
                    }
                ],
            )
            if not isinstance(raw_dep_logs, list):
                raise ProbeFault(
                    "logs_ether_deposited",
                    "MalformedResponse",
                    "eth_getLogs result must be a list",
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                )
            try:
                for item in raw_dep_logs:
                    dep = decode_ether_deposited_log(item)
                    if not (cursor <= dep["block_number"] <= chunk_end):
                        raise MalformedResponse("EtherDeposited log outside requested chunk")
                    dedup_key = (dep["tx_hash"], dep["log_index"])
                    if dedup_key in seen_dep_keys:
                        raise MalformedResponse("duplicate EtherDeposited log")
                    known_hash = block_hashes.get(dep["block_number"])
                    if known_hash is not None and known_hash != dep["block_hash"]:
                        raise MalformedResponse(
                            "conflicting blockHash across logs (possible reorg)"
                        )
                    block_hashes[dep["block_number"]] = dep["block_hash"]
                    seen_dep_keys.add(dedup_key)
                    deposits_parsed.append(dep)
            except MalformedResponse as exc:
                raise ProbeFault(
                    "logs_ether_deposited",
                    "MalformedResponse",
                    str(exc),
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                ) from exc

            raw_burn_logs = rpc.call(
                "logs_tokens_burned",
                "eth_getLogs",
                [
                    {
                        "address": RETH_TOKEN_ADDRESS,
                        "topics": [TOKENS_BURNED_TOPIC0],
                        "fromBlock": hex(cursor),
                        "toBlock": hex(chunk_end),
                    }
                ],
            )
            if not isinstance(raw_burn_logs, list):
                raise ProbeFault(
                    "logs_tokens_burned",
                    "MalformedResponse",
                    "eth_getLogs result must be a list",
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                )
            try:
                for item in raw_burn_logs:
                    burn = decode_tokens_burned_log(item)
                    if not (cursor <= burn["block_number"] <= chunk_end):
                        raise MalformedResponse("TokensBurned log outside requested chunk")
                    dedup_key = (burn["tx_hash"], burn["log_index"])
                    if dedup_key in seen_burn_keys:
                        raise MalformedResponse("duplicate TokensBurned log")
                    known_hash = block_hashes.get(burn["block_number"])
                    if known_hash is not None and known_hash != burn["block_hash"]:
                        raise MalformedResponse(
                            "conflicting blockHash across logs (possible reorg)"
                        )
                    block_hashes[burn["block_number"]] = burn["block_hash"]
                    seen_burn_keys.add(dedup_key)
                    burns_parsed.append(burn)
            except MalformedResponse as exc:
                raise ProbeFault(
                    "logs_tokens_burned",
                    "MalformedResponse",
                    str(exc),
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                ) from exc

            cursor = chunk_end + 1

        # 4. Classify unique unknown senders via bounded Multicall3(allowFailure=True) chunks.
        known_fixed = {deposit_pool_address, smoothing_pool_address}
        unknown_senders = sorted(
            {
                dep["from_address"]
                for dep in deposits_parsed
                if dep["from_address"] not in known_fixed
            }
        )
        sender_kinds: dict[str, str] = {}
        if unknown_senders:
            classify_calls: list[tuple[str, bool, bytes]] = []
            for sender in unknown_senders:
                classify_calls.append(
                    (minipool_manager_address, True, encode_get_minipool_exists_calldata(sender))
                )
                classify_calls.append((sender, True, _SEL_GET_ACTIVE_VALIDATOR_COUNT_BYTES))
                classify_calls.append((sender, True, _SEL_GET_NODE_SHARE_BYTES))

            classify_chunks_needed = _ceil_div(len(classify_calls), batch_size)
            remaining_before_classify = rpc.remaining_on_ledger()
            if remaining_before_classify < classify_chunks_needed:
                raise ProbeFault(
                    "classify_senders",
                    "BudgetRefused",
                    (
                        f"remaining ledger quota ({remaining_before_classify}) below required "
                        f"Multicall3 classification chunks ({classify_chunks_needed})"
                    ),
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                )

            classify_results = rpc.multicall3_chunked(
                "classify_senders",
                classify_calls,
                pinned_tag=pinned_tag,
                batch_size=batch_size,
            )
            try:
                for idx, sender in enumerate(unknown_senders):
                    base_idx = idx * 3
                    sender_kinds[sender] = classify_unknown_sender_probe(
                        minipool_result=classify_results[base_idx],
                        active_validator_count_result=classify_results[base_idx + 1],
                        node_share_result=classify_results[base_idx + 2],
                        sender=sender,
                    )
            except MalformedResponse as exc:
                raise ProbeFault(
                    "classify_senders",
                    "MalformedResponse",
                    str(exc),
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                ) from exc
    finally:
        if owned_client is not None:
            owned_client.close()

    summary, by_source_class, top_senders = analyze_inflow_taxonomy(
        ether_deposited_logs=deposits_parsed,
        tokens_burned_logs=burns_parsed,
        deposit_pool_address=deposit_pool_address,
        smoothing_pool_address=smoothing_pool_address,
        sender_kinds=sender_kinds,
    )

    evidence_list = list(rpc.evidence)
    evidence_digest = sha256_hex(canonical_json(evidence_list))
    provenance: dict[str, Any] = {
        "chain_id": CHAIN_ID,
        "rpc_url_redacted": redacted_url,
        "rocket_storage_address": ROCKET_STORAGE_ADDRESS,
        "minipool_manager_address": minipool_manager_address,
        "deposit_pool_address": deposit_pool_address,
        "smoothing_pool_address": smoothing_pool_address,
        "megapool_manager_address": megapool_manager_address,
        "reth_address": RETH_TOKEN_ADDRESS,
        "multicall3_address": MULTICALL3_ADDRESS,
        "from_block": from_block,
        "to_block": pinned_to_block,
        "to_block_hash": to_block_hash,
        "to_block_timestamp": to_block_timestamp,
        "block_span": block_span,
        "requests_used": rpc.count,
        "rpc_cost_usd_micros": 0,
        "evidence_count": len(evidence_list),
        "evidence_digest_sha256": evidence_digest,
    }

    report = seal_probe_report(
        {
            "schema": PROBE_SCHEMA,
            "provenance": provenance,
            "summary": summary,
            "by_source_class": by_source_class,
            "top_senders": top_senders,
            "evidence": evidence_list,
            **_authority_flags(),
        }
    )
    if not verify_inflow_taxonomy_probe_report(report):
        raise ValueError(
            "internal self-verification failed on freshly built inflow taxonomy probe report"
        )
    return report


# ---------------------------------------------------------------------------
# Fail-closed verifier
# ---------------------------------------------------------------------------


def _verify_provenance(prov: object, evidence: object) -> tuple[str, str] | None:
    if not isinstance(prov, Mapping) or set(prov) != _PROVENANCE_KEYS:
        return None
    if type(prov["chain_id"]) is not int or prov["chain_id"] != CHAIN_ID:
        return None
    rpc_url = prov["rpc_url_redacted"]
    if type(rpc_url) is not str or not rpc_url.startswith("https://"):
        return None
    if any(ch.isspace() or ch in "?#@" for ch in rpc_url):
        return None
    if prov["rocket_storage_address"] != ROCKET_STORAGE_ADDRESS:
        return None
    mm_addr = prov["minipool_manager_address"]
    dp_addr = prov["deposit_pool_address"]
    sp_addr = prov["smoothing_pool_address"]
    mp_addr = prov["megapool_manager_address"]
    for addr in (mm_addr, dp_addr, sp_addr, mp_addr):
        if not _is_lower_addr(addr) or addr == ZERO_ADDRESS:
            return None
    if dp_addr == sp_addr:
        return None
    if prov["reth_address"] != RETH_TOKEN_ADDRESS:
        return None
    if prov["multicall3_address"] != MULTICALL3_ADDRESS:
        return None

    from_block = prov["from_block"]
    to_block = prov["to_block"]
    to_block_hash = prov["to_block_hash"]
    to_block_ts = prov["to_block_timestamp"]
    block_span = prov["block_span"]
    requests_used = prov["requests_used"]
    rpc_cost = prov["rpc_cost_usd_micros"]
    evidence_count = prov["evidence_count"]
    evidence_digest = prov["evidence_digest_sha256"]

    if (
        not _is_nonneg_int(from_block)
        or not _is_nonneg_int(to_block)
        or from_block > to_block
        or not _is_lower_hash32(to_block_hash)
        or to_block_hash == ZERO_HASH32
        or not _is_pos_int(to_block_ts)
        or not _is_pos_int(block_span)
        or not (MIN_LOOKBACK_BLOCKS <= block_span <= MAX_LOOKBACK_BLOCKS)
        or block_span != to_block - from_block + 1
        or not _is_pos_int(requests_used)
        or type(rpc_cost) is not int
        or rpc_cost != 0
        or not _is_pos_int(evidence_count)
        or evidence_count != requests_used
        or not _is_sha256(evidence_digest)
    ):
        return None

    if not isinstance(evidence, list) or len(evidence) != evidence_count:
        return None
    expected_id = 1
    for entry in evidence:
        if not isinstance(entry, Mapping) or set(entry) != _EVIDENCE_ENTRY_KEYS:
            return None
        if (
            type(entry["id"]) is not int
            or entry["id"] != expected_id
            or type(entry["stage"]) is not str
            or not entry["stage"].strip()
            or entry["method"] not in ALLOWED_METHODS
            or not _is_nonneg_int(entry["status_code"])
            or not _is_sha256(entry["request_sha256"])
            or not _is_sha256(entry["response_sha256"])
        ):
            return None
        expected_id += 1
    if sha256_hex(canonical_json(evidence)) != evidence_digest:
        return None
    return dp_addr, sp_addr


def _verify_summary_and_classes(
    summary: object,
    by_source_class: object,
) -> bool:
    if (
        not isinstance(summary, Mapping)
        or set(summary) != _SUMMARY_KEYS
        or not isinstance(by_source_class, Mapping)
        or set(by_source_class) != _SOURCE_CLASS_SET
    ):
        return False

    total_events = summary["total_ether_deposited_events"]
    total_unique = summary["total_unique_senders"]
    total_dep_wei_s = summary["total_deposited_eth_wei"]
    total_burn_events = summary["total_tokens_burned_events"]
    total_burn_wei_s = summary["total_burned_eth_wei"]
    same_tx_events = summary["same_tx_burn_bundled_events"]
    same_tx_bps = summary["same_tx_burn_bundled_share_bps"]
    same_blk_events = summary["same_block_burn_events"]
    same_blk_bps = summary["same_block_burn_share_bps"]
    noarg_events = summary["distribute_noarg_events"]
    noarg_ev_bps = summary["distribute_noarg_event_share_bps"]
    noarg_wei_s = summary["distribute_noarg_eth_wei"]
    noarg_eth_bps = summary["distribute_noarg_eth_share_bps"]
    dom_event = summary["dominant_event_source"]
    dom_eth = summary["dominant_eth_source"]

    if (
        not _is_nonneg_int(total_events)
        or not _is_nonneg_int(total_unique)
        or total_unique > total_events
        or (total_unique == 0) != (total_events == 0)
        or not _is_nonneg_dec_str(total_dep_wei_s)
        or not _is_nonneg_int(total_burn_events)
        or not _is_nonneg_dec_str(total_burn_wei_s)
        or not _is_nonneg_int(same_tx_events)
        or type(same_tx_bps) is not int
        or not _is_nonneg_int(same_blk_events)
        or type(same_blk_bps) is not int
        or not _is_nonneg_int(noarg_events)
        or type(noarg_ev_bps) is not int
        or not _is_nonneg_dec_str(noarg_wei_s)
        or type(noarg_eth_bps) is not int
    ):
        return False

    total_dep_wei = int(total_dep_wei_s, 10)
    total_burn_wei = int(total_burn_wei_s, 10)
    noarg_wei = int(noarg_wei_s, 10)

    if (
        (total_events == 0 and total_dep_wei != 0)
        or (total_burn_events == 0 and total_burn_wei != 0)
        or not (0 <= same_tx_events <= same_blk_events <= total_events)
        or (total_burn_events == 0 and (same_tx_events != 0 or same_blk_events != 0))
        or same_tx_bps != _share_bps(same_tx_events, total_events)
        or same_blk_bps != _share_bps(same_blk_events, total_events)
        or noarg_events > total_events
        or noarg_wei > total_dep_wei
        or noarg_ev_bps != _share_bps(noarg_events, total_events)
        or noarg_eth_bps != _share_bps(noarg_wei, total_dep_wei)
    ):
        return False

    sum_events = 0
    sum_eth_wei = 0
    sum_same_tx = 0
    sum_same_blk = 0

    for cls in SOURCE_CLASSES:
        row = by_source_class[cls]
        if not isinstance(row, Mapping) or set(row) != _CLASS_ROW_KEYS:
            return False
        ev_cnt = row["events_count"]
        u_cnt = row["unique_senders"]
        ev_bps = row["event_share_bps"]
        eth_s = row["total_eth_wei"]
        eth_bps = row["eth_share_bps"]
        tx_cnt = row["same_tx_burn_bundled_count"]
        tx_bps = row["same_tx_burn_share_bps"]
        blk_cnt = row["same_block_burn_count"]
        max_s = row["max_event_eth_wei"]

        if (
            not _is_nonneg_int(ev_cnt)
            or not _is_nonneg_int(u_cnt)
            or u_cnt > ev_cnt
            or (u_cnt == 0) != (ev_cnt == 0)
            or type(ev_bps) is not int
            or ev_bps != _share_bps(ev_cnt, total_events)
            or not _is_nonneg_dec_str(eth_s)
            or type(eth_bps) is not int
            or not _is_nonneg_int(tx_cnt)
            or type(tx_bps) is not int
            or not _is_nonneg_int(blk_cnt)
            or not _is_nonneg_dec_str(max_s)
        ):
            return False

        eth_val = int(eth_s, 10)
        max_val = int(max_s, 10)
        if (
            eth_bps != _share_bps(eth_val, total_dep_wei)
            or not (0 <= tx_cnt <= blk_cnt <= ev_cnt)
            or tx_bps != _share_bps(tx_cnt, ev_cnt)
            or (ev_cnt == 0 and (eth_val != 0 or max_val != 0))
            or (ev_cnt > 0 and not (max_val <= eth_val <= max_val * ev_cnt))
            or (ev_cnt == 1 and max_val != eth_val)
        ):
            return False

        if cls in {"deposit_pool", "smoothing_pool"} and u_cnt > 1:
            return False
        if cls == "minipool_rewards_sweep" and max_val >= REWARDS_SWEEP_MAX_ETH_WEI:
            return False
        if (
            cls == "minipool_full_exit"
            and ev_cnt > 0
            and (
                max_val < REWARDS_SWEEP_MAX_ETH_WEI or eth_val < ev_cnt * REWARDS_SWEEP_MAX_ETH_WEI
            )
        ):
            return False

        sum_events += ev_cnt
        sum_eth_wei += eth_val
        sum_same_tx += tx_cnt
        sum_same_blk += blk_cnt

    if (
        sum_events != total_events
        or sum_eth_wei != total_dep_wei
        or sum_same_tx != same_tx_events
        or sum_same_blk != same_blk_events
    ):
        return False

    non_mp_unique = sum(by_source_class[cls]["unique_senders"] for cls in _NON_MINIPOOL_CLASSES)
    mp_sweep_u = by_source_class["minipool_rewards_sweep"]["unique_senders"]
    mp_exit_u = by_source_class["minipool_full_exit"]["unique_senders"]
    if not (
        non_mp_unique + max(mp_sweep_u, mp_exit_u)
        <= total_unique
        <= non_mp_unique + mp_sweep_u + mp_exit_u
    ):
        return False

    expected_noarg_events = (
        by_source_class["megapool"]["events_count"]
        + by_source_class["node_distributor"]["events_count"]
    )
    expected_noarg_wei = int(by_source_class["megapool"]["total_eth_wei"], 10) + int(
        by_source_class["node_distributor"]["total_eth_wei"], 10
    )
    if noarg_events != expected_noarg_events or noarg_wei != expected_noarg_wei:
        return False

    expected_dom_event, expected_dom_eth = _compute_dominant_sources(by_source_class)
    if dom_event is not None and type(dom_event) is not str:
        return False
    if dom_eth is not None and type(dom_eth) is not str:
        return False
    return dom_event == expected_dom_event and dom_eth == expected_dom_eth


def _verify_top_senders(
    rows: object,
    *,
    summary: Mapping[str, Any],
    by_source_class: Mapping[str, Mapping[str, Any]],
    deposit_pool_address: str,
    smoothing_pool_address: str,
) -> bool:
    if not isinstance(rows, list):
        return False
    total_unique = summary["total_unique_senders"]
    expected_len = min(total_unique, MAX_TOP_SENDERS)
    if len(rows) != expected_len:
        return False

    prev_key: tuple[int, int, str] | None = None
    seen_addrs: set[str] = set()
    sum_events = 0
    sum_eth_wei = 0
    sum_same_tx = 0
    row_count_by_cls: dict[str, int] = dict.fromkeys(SOURCE_CLASSES, 0)
    ev_by_cls: dict[str, int] = dict.fromkeys(SOURCE_CLASSES, 0)
    eth_by_cls: dict[str, int] = dict.fromkeys(SOURCE_CLASSES, 0)
    tx_by_cls: dict[str, int] = dict.fromkeys(SOURCE_CLASSES, 0)
    max_by_cls: dict[str, int] = dict.fromkeys(SOURCE_CLASSES, 0)

    total_burn_events = summary["total_tokens_burned_events"]

    for row in rows:
        if not isinstance(row, Mapping) or set(row) != _TOP_SENDER_KEYS:
            return False
        addr = row["address"]
        src_cls = row["source_class"]
        ev_cnt = row["events_count"]
        eth_s = row["total_eth_wei"]
        tx_cnt = row["same_tx_burn_bundled_count"]
        max_s = row["max_event_eth_wei"]

        if (
            not _is_lower_addr(addr)
            or addr == ZERO_ADDRESS
            or addr in seen_addrs
            or type(src_cls) is not str
            or src_cls not in _SOURCE_CLASS_SET
            or not _is_pos_int(ev_cnt)
            or not _is_nonneg_dec_str(eth_s)
            or not _is_nonneg_int(tx_cnt)
            or tx_cnt > ev_cnt
            or (total_burn_events == 0 and tx_cnt != 0)
            or not _is_nonneg_dec_str(max_s)
        ):
            return False

        if (addr == deposit_pool_address) != (src_cls == "deposit_pool"):
            return False
        if (addr == smoothing_pool_address) != (src_cls == "smoothing_pool"):
            return False

        eth_val = int(eth_s, 10)
        max_val = int(max_s, 10)
        if not (max_val <= eth_val <= max_val * ev_cnt):
            return False
        if ev_cnt == 1 and max_val != eth_val:
            return False
        if src_cls == "minipool_full_exit" and max_val < REWARDS_SWEEP_MAX_ETH_WEI:
            return False
        if src_cls == "minipool_rewards_sweep" and max_val >= REWARDS_SWEEP_MAX_ETH_WEI:
            return False

        sort_key = (-eth_val, -ev_cnt, addr)
        if prev_key is not None and sort_key <= prev_key:
            return False
        prev_key = sort_key
        seen_addrs.add(addr)

        sum_events += ev_cnt
        sum_eth_wei += eth_val
        sum_same_tx += tx_cnt
        row_count_by_cls[src_cls] += 1
        ev_by_cls[src_cls] += ev_cnt
        eth_by_cls[src_cls] += eth_val
        tx_by_cls[src_cls] += tx_cnt
        if max_val > max_by_cls[src_cls]:
            max_by_cls[src_cls] = max_val

    tot_events = summary["total_ether_deposited_events"]
    tot_eth = int(summary["total_deposited_eth_wei"], 10)
    tot_tx = summary["same_tx_burn_bundled_events"]
    mp_tot_ev = (
        by_source_class["minipool_rewards_sweep"]["events_count"]
        + by_source_class["minipool_full_exit"]["events_count"]
    )
    mp_tot_eth = int(by_source_class["minipool_rewards_sweep"]["total_eth_wei"], 10) + int(
        by_source_class["minipool_full_exit"]["total_eth_wei"], 10
    )
    mp_tot_tx = (
        by_source_class["minipool_rewards_sweep"]["same_tx_burn_bundled_count"]
        + by_source_class["minipool_full_exit"]["same_tx_burn_bundled_count"]
    )

    if total_unique <= MAX_TOP_SENDERS:
        if sum_events != tot_events or sum_eth_wei != tot_eth or sum_same_tx != tot_tx:
            return False
        for cls in _NON_MINIPOOL_CLASSES:
            c_row = by_source_class[cls]
            if (
                row_count_by_cls[cls] != c_row["unique_senders"]
                or ev_by_cls[cls] != c_row["events_count"]
                or eth_by_cls[cls] != int(c_row["total_eth_wei"], 10)
                or tx_by_cls[cls] != c_row["same_tx_burn_bundled_count"]
                or max_by_cls[cls] != int(c_row["max_event_eth_wei"], 10)
            ):
                return False
        if (
            row_count_by_cls["minipool_full_exit"]
            != by_source_class["minipool_full_exit"]["unique_senders"]
            or row_count_by_cls["minipool_rewards_sweep"]
            > by_source_class["minipool_rewards_sweep"]["unique_senders"]
            or ev_by_cls["minipool_rewards_sweep"] + ev_by_cls["minipool_full_exit"] != mp_tot_ev
            or eth_by_cls["minipool_rewards_sweep"] + eth_by_cls["minipool_full_exit"] != mp_tot_eth
            or tx_by_cls["minipool_rewards_sweep"] + tx_by_cls["minipool_full_exit"] != mp_tot_tx
        ):
            return False
    else:
        if sum_events > tot_events or sum_eth_wei > tot_eth or sum_same_tx > tot_tx:
            return False
        for cls in _NON_MINIPOOL_CLASSES:
            c_row = by_source_class[cls]
            if (
                row_count_by_cls[cls] > c_row["unique_senders"]
                or ev_by_cls[cls] > c_row["events_count"]
                or eth_by_cls[cls] > int(c_row["total_eth_wei"], 10)
                or tx_by_cls[cls] > c_row["same_tx_burn_bundled_count"]
                or max_by_cls[cls] > int(c_row["max_event_eth_wei"], 10)
            ):
                return False
        if (
            row_count_by_cls["minipool_full_exit"]
            > by_source_class["minipool_full_exit"]["unique_senders"]
            or row_count_by_cls["minipool_rewards_sweep"]
            > by_source_class["minipool_rewards_sweep"]["unique_senders"]
            or ev_by_cls["minipool_rewards_sweep"] + ev_by_cls["minipool_full_exit"] > mp_tot_ev
            or eth_by_cls["minipool_rewards_sweep"] + eth_by_cls["minipool_full_exit"] > mp_tot_eth
            or tx_by_cls["minipool_rewards_sweep"] + tx_by_cls["minipool_full_exit"] > mp_tot_tx
        ):
            return False

    return True


def verify_inflow_taxonomy_probe_report(report: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-inflow-taxonomy-probe.v1`` reports."""
    if not isinstance(report, Mapping) or _contains_float(report):
        return False
    if _has_unlocked_nested_authority(report):
        return False
    if set(report) != _REPORT_KEYS:
        return False
    if report["schema"] != PROBE_SCHEMA:
        return False
    for flag, expected in _authority_flags().items():
        if report[flag] is not expected:
            return False

    report_sha = report["report_sha256"]
    if not _is_sha256(report_sha):
        return False
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != report_sha:
        return False

    prov_checked = _verify_provenance(report["provenance"], report["evidence"])
    if prov_checked is None:
        return False
    deposit_pool_address, smoothing_pool_address = prov_checked

    summary = report["summary"]
    by_source_class = report["by_source_class"]
    if not _verify_summary_and_classes(summary, by_source_class):
        return False

    return _verify_top_senders(
        report["top_senders"],
        summary=summary,
        by_source_class=by_source_class,
        deposit_pool_address=deposit_pool_address,
        smoothing_pool_address=smoothing_pool_address,
    )


# ---------------------------------------------------------------------------
# Pure-integer deterministic Markdown formatter (zero floats)
# ---------------------------------------------------------------------------


def _fmt_bps_pct(bps: int) -> str:
    sign = "-" if bps < 0 else ""
    whole, frac = divmod(abs(bps), 100)
    return f"{sign}{whole:,}.{frac:02d}%"


def _fmt_wei_eth(wei_str: str, *, decimals: int = 6) -> str:
    wei = int(wei_str, 10)
    scale = 10 ** (18 - decimals)
    whole, rem = divmod(wei, WAD)
    frac = rem // scale
    return f"{whole:,}.{frac:0{decimals}d}"


def render_inflow_taxonomy_probe_markdown(report: Mapping[str, Any]) -> str:
    """Render a deterministic zero-float Markdown executive summary for a verified probe report."""
    if not verify_inflow_taxonomy_probe_report(report):
        raise ValueError("cannot render Markdown for unverified inflow taxonomy probe report")

    prov = report["provenance"]
    summary = report["summary"]
    by_cls = report["by_source_class"]
    top_senders = report["top_senders"]

    dom_ev = summary["dominant_event_source"] or "N/A"
    dom_eth = summary["dominant_eth_source"] or "N/A"

    lines = [
        "# Ethereum Mainnet rETH EtherDeposited Multi-Source Inflow Taxonomy Probe",
        "",
        (
            "> **Shadow Read-Only Evidence**: `execution_eligible=false`, "
            "`release_permitted=false`, `promotion_evaluated=false`, "
            "`counts_toward_direct_5bps_gate=false`, `rpc_cost_usd_micros=0`."
        ),
        "",
        "## 1. Provenance & Pinned Rocket Pool Registry",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Schema | `{report['schema']}` |",
        f"| Report SHA-256 | `{report['report_sha256']}` |",
        f"| Chain ID | `{prov['chain_id']}` |",
        f"| RPC Endpoint (Redacted) | `{prov['rpc_url_redacted']}` |",
        f"| RocketStorage | `{prov['rocket_storage_address']}` |",
        f"| RocketMinipoolManager | `{prov['minipool_manager_address']}` |",
        f"| RocketDepositPool | `{prov['deposit_pool_address']}` |",
        f"| RocketSmoothingPool | `{prov['smoothing_pool_address']}` |",
        f"| RocketMegapoolManager | `{prov['megapool_manager_address']}` |",
        f"| RocketTokenRETH | `{prov['reth_address']}` |",
        f"| Multicall3 | `{prov['multicall3_address']}` |",
        (
            f"| Confirmed Block Window | `{prov['from_block']:,}` .. `{prov['to_block']:,}` "
            f"(`{prov['block_span']:,}` blocks) |"
        ),
        f"| Pinned `to_block_hash` | `{prov['to_block_hash']}` |",
        f"| Pinned `to_block_timestamp` | `{prov['to_block_timestamp']}` |",
        (
            f"| RPC Requests / Evidence | `{prov['requests_used']}` calls "
            f"(cost `{prov['rpc_cost_usd_micros']}` USD micros) |"
        ),
        f"| Evidence Digest SHA-256 | `{prov['evidence_digest_sha256']}` |",
        "",
        "## 2. Window Summary & Saturn-1 `distribute()` Share",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Total `EtherDeposited` Events | `{summary['total_ether_deposited_events']:,}` |",
        f"| Total Unique Senders | `{summary['total_unique_senders']:,}` |",
        (
            f"| Total Deposited ETH | `{_fmt_wei_eth(summary['total_deposited_eth_wei'])} ETH` "
            f"(`{summary['total_deposited_eth_wei']}` wei) |"
        ),
        f"| Total `TokensBurned` Events | `{summary['total_tokens_burned_events']:,}` |",
        (
            f"| Total Burned ETH | `{_fmt_wei_eth(summary['total_burned_eth_wei'])} ETH` "
            f"(`{summary['total_burned_eth_wei']}` wei) |"
        ),
        (
            f"| Same-Tx Burn Bundled Events | `{summary['same_tx_burn_bundled_events']:,}` "
            f"({_fmt_bps_pct(summary['same_tx_burn_bundled_share_bps'])}) |"
        ),
        (
            f"| Same-Block Burn Events | `{summary['same_block_burn_events']:,}` "
            f"({_fmt_bps_pct(summary['same_block_burn_share_bps'])}) |"
        ),
        (
            f"| Saturn-1 `distribute()` Events (`megapool + node_distributor`) | "
            f"`{summary['distribute_noarg_events']:,}` "
            f"({_fmt_bps_pct(summary['distribute_noarg_event_share_bps'])}) |"
        ),
        (
            f"| Saturn-1 `distribute()` ETH (`megapool + node_distributor`) | "
            f"`{_fmt_wei_eth(summary['distribute_noarg_eth_wei'])} ETH` "
            f"({_fmt_bps_pct(summary['distribute_noarg_eth_share_bps'])}) |"
        ),
        f"| Dominant Event Source | `{dom_ev}` |",
        f"| Dominant ETH Source | `{dom_eth}` |",
        "",
        "## 3. Breakdown by Source Class",
        "",
        (
            "| Source Class | Events | Unique Senders | Event Share | Total ETH | "
            "ETH Share | Same-Tx Burn | Same-Tx Share | Same-Block Burn | Max Event ETH |"
        ),
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]

    for cls in SOURCE_CLASSES:
        row = by_cls[cls]
        lines.append(
            f"| `{cls}` | `{row['events_count']:,}` | `{row['unique_senders']:,}` | "
            f"{_fmt_bps_pct(row['event_share_bps'])} | "
            f"`{_fmt_wei_eth(row['total_eth_wei'])}` | "
            f"{_fmt_bps_pct(row['eth_share_bps'])} | "
            f"`{row['same_tx_burn_bundled_count']:,}` | "
            f"{_fmt_bps_pct(row['same_tx_burn_share_bps'])} | "
            f"`{row['same_block_burn_count']:,}` | "
            f"`{_fmt_wei_eth(row['max_event_eth_wei'])}` |"
        )

    if top_senders:
        lines.extend(
            [
                "",
                "## 4. Top Senders (Up to 20)",
                "",
                (
                    "| Rank | Address | Source Class | Events | Total ETH | "
                    "Same-Tx Burn | Max Event ETH |"
                ),
                "| --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for rank, row in enumerate(top_senders, start=1):
            lines.append(
                f"| `{rank}` | `{row['address']}` | `{row['source_class']}` | "
                f"`{row['events_count']:,}` | `{_fmt_wei_eth(row['total_eth_wei'])}` | "
                f"`{row['same_tx_burn_bundled_count']:,}` | "
                f"`{_fmt_wei_eth(row['max_event_eth_wei'])}` |"
            )

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Bounded read-only Ethereum Mainnet rETH EtherDeposited multi-source inflow "
            "taxonomy probe (Saturn-1 Megapool, NodeDistributor, Classic Minipool, "
            "DepositPool, SmoothingPool)."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--rpc-url",
        default=DEFAULT_RPC_URL,
        help=f"Plain HTTPS Mainnet JSON-RPC URL (default {DEFAULT_RPC_URL}).",
    )
    parser.add_argument(
        "--ledger-db",
        type=Path,
        required=True,
        help="Original SQLite RpcBudget ledger path (reserved before I/O, never refunded).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="New output path for sealed canonical JSON report (refuses overwrite & symlinks).",
    )
    parser.add_argument(
        "--markdown-out",
        type=Path,
        default=None,
        help="Optional new output path for deterministic zero-float Markdown report.",
    )
    parser.add_argument(
        "--to-block",
        type=int,
        default=None,
        help="Optional pinned confirmed end block (must be <= head - confirmations).",
    )
    parser.add_argument(
        "--lookback-blocks",
        type=int,
        default=DEFAULT_LOOKBACK_BLOCKS,
        help=(
            f"Number of confirmed blocks to scan "
            f"({MIN_LOOKBACK_BLOCKS}..{MAX_LOOKBACK_BLOCKS}, default {DEFAULT_LOOKBACK_BLOCKS})."
        ),
    )
    parser.add_argument(
        "--chunk-blocks",
        type=int,
        default=DEFAULT_CHUNK_BLOCKS,
        help=(
            f"Max blocks per eth_getLogs chunk "
            f"({MIN_CHUNK_BLOCKS}..{MAX_CHUNK_BLOCKS}, default {DEFAULT_CHUNK_BLOCKS})."
        ),
    )
    parser.add_argument(
        "--confirmations",
        type=int,
        default=DEFAULT_CONFIRMATIONS,
        help=(
            f"Confirmation depth below latest ({MIN_CONFIRMATIONS}..{MAX_CONFIRMATIONS}, "
            f"default {DEFAULT_CONFIRMATIONS})."
        ),
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=(
            f"Multicall3 subcalls per batch ({MIN_BATCH_SIZE}..{MAX_BATCH_SIZE}, "
            f"default {DEFAULT_BATCH_SIZE})."
        ),
    )
    parser.add_argument(
        "--max-requests",
        type=int,
        default=DEFAULT_MAX_REQUESTS,
        help=(
            f"Cumulative RPC request budget cap ({MIN_MAX_REQUESTS}..{MAX_MAX_REQUESTS}, "
            f"default {DEFAULT_MAX_REQUESTS})."
        ),
    )
    parser.add_argument(
        "--min-interval-ms",
        type=int,
        default=DEFAULT_MIN_INTERVAL_MS,
        help=(
            f"Minimum integer millisecond interval between RPC calls "
            f"(0..{MAX_MIN_INTERVAL_MS}, default {DEFAULT_MIN_INTERVAL_MS})."
        ),
    )
    parser.add_argument(
        "--http-timeout-s",
        type=int,
        default=DEFAULT_HTTP_TIMEOUT_S,
        help=(
            f"HTTP request timeout in seconds ({MIN_HTTP_TIMEOUT_S}..{MAX_HTTP_TIMEOUT_S}, "
            f"default {DEFAULT_HTTP_TIMEOUT_S})."
        ),
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep_ms: Callable[[int], None] = _sleep_ms,
) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        _preflight_exclusive_output(args.out, "--out")
        out_resolved = args.out.resolve(strict=False)
        ledger_resolved = args.ledger_db.resolve(strict=False)
        if ledger_resolved == out_resolved:
            raise ValueError("--ledger-db must differ from --out")
        if args.markdown_out is not None:
            md_resolved = args.markdown_out.resolve(strict=False)
            if md_resolved in (out_resolved, ledger_resolved):
                raise ValueError("--markdown-out must differ from --out and --ledger-db")
            _preflight_exclusive_output(args.markdown_out, "--markdown-out")

        report = run_inflow_taxonomy_probe(
            ledger_db=args.ledger_db,
            rpc_url=args.rpc_url,
            to_block=args.to_block,
            lookback_blocks=args.lookback_blocks,
            chunk_blocks=args.chunk_blocks,
            confirmations=args.confirmations,
            batch_size=args.batch_size,
            max_requests=args.max_requests,
            min_interval_ms=args.min_interval_ms,
            http_timeout_s=args.http_timeout_s,
            http_post=http_post,
            clock=clock,
            sleep_ms=sleep_ms,
        )
        markdown_text = (
            render_inflow_taxonomy_probe_markdown(report) if args.markdown_out is not None else None
        )
        write_exclusive_canonical_json(args.out, report)
        if args.markdown_out is not None and markdown_text is not None:
            write_exclusive_markdown(args.markdown_out, markdown_text)
    except ProbeFault as exc:
        print(f"probe fault ({exc.stage}/{exc.error_type}): {exc.detail}", file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    prov = report["provenance"]
    summary = report["summary"]
    print(
        json.dumps(
            {
                "schema": report["schema"],
                "out": str(args.out),
                "markdown_out": None if args.markdown_out is None else str(args.markdown_out),
                "from_block": prov["from_block"],
                "to_block": prov["to_block"],
                "block_span": prov["block_span"],
                "requests_used": prov["requests_used"],
                "total_ether_deposited_events": summary["total_ether_deposited_events"],
                "total_unique_senders": summary["total_unique_senders"],
                "distribute_noarg_events": summary["distribute_noarg_events"],
                "distribute_noarg_event_share_bps": summary["distribute_noarg_event_share_bps"],
                "distribute_noarg_eth_share_bps": summary["distribute_noarg_eth_share_bps"],
                "dominant_event_source": summary["dominant_event_source"],
                "dominant_eth_source": summary["dominant_eth_source"],
                "report_sha256": report["report_sha256"],
                **_authority_flags(),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
