#!/usr/bin/env python3
"""Bounded read-only Ethereum Mainnet EIP-4895 Rocket Pool minipool withdrawal probe.

Observes live confirmed Ethereum Mainnet blocks over a contiguous window ``[from_block, to_block]``,
inspects consensus-layer EIP-4895 ``block["withdrawals"]`` (converting Gwei amounts strictly to
exact integer wei via ``* 10**9``), dynamically resolves ``rocketMinipoolManager`` via
``RocketStorage.getAddress(bytes32)`` at the pinned ``to_block``, verifies Rocket Pool minipool
membership via bounded ``Multicall3.aggregate3`` ``getMinipoolExists(address)`` batches, and pairs
each verified minipool withdrawal causally against subsequent ``RocketTokenRETH.EtherDeposited``
and same-transaction ``RocketTokenRETH.TokensBurned`` logs.

Empirically verified Mainnet domain invariants:
- In Ethereum JSON-RPC ``eth_getBlockByNumber(blockTag, false)``, each EIP-4895 entry in
  ``block["withdrawals"]`` carries ``amount`` in **Gwei** (hex integer). Exact pure integer
  conversion is ``amount_wei = int(amount_hex, 16) * 1_000_000_000`` (``GWEI_TO_WEI = 10**9``).
- Verified Rocket Pool minipool withdrawals are classified as permissionless ``rewards_sweep`` when
  ``0 < amount_wei < 8 * 10**18`` (``REWARDS_SWEEP_MAX_ETH_WEI``) vs ``full_exit_ge_8eth`` when
  ``amount_wei >= 8 * 10**18``.
- Strict parent-hash contiguity (``block[i].parentHash == block[i-1].hash``) and log ``blockHash``
  agreement against fetched block headers are enforced fail-closed across the entire window.

Security & authority invariants:
- Observation only: ZERO private keys, ZERO signing, ZERO broadcasts, ZERO paid RPC
  (``rpc_cost_usd_micros: 0``), never reads ``.env``.
- Every JSON-RPC call is reserved BEFORE I/O on an original SQLite ``RpcBudget`` ledger and never
  refunded; worst-case requests are checked before any network I/O.
- Single-shot stop (ZERO retries) on the first HTTP 429, non-200 HTTP status, JSON-RPC error,
  transport error, reorg/parent-hash discontinuity, removed log, or malformed payload.
- Raw request and response SHA-256 provenance recorded for every call and sealed with
  ``evidence_digest_sha256`` and top-level canonical ``report_sha256``.
- 100% pure Python ``int`` accounting and statistics (ZERO ``float``, ZERO ``assert``).
- Locked non-authority flags:
  ``execution_eligible: false``, ``release_permitted: false``,
  ``promotion_evaluated: false``, ``counts_toward_direct_5bps_gate: false``.
- Refuses symlinks, symlink ancestors, and output overwrites.
"""

import argparse
import bisect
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

PROBE_SCHEMA: Final[str] = "oasis.reth-eip4895-withdrawal-probe.v1"
CHAIN_ID: Final[int] = 1
DEFAULT_RPC_URL: Final[str] = "https://ethereum-rpc.publicnode.com"
SOURCE_ALIAS: Final[str] = "publicnode"

# Verified Ethereum Mainnet Rocket Pool & Multicall3 contracts.
ROCKET_STORAGE_ADDRESS: Final[str] = "0x1d8f8f00cfa6758d7be78336684788fb0ee0fa46"
RETH_TOKEN_ADDRESS: Final[str] = "0xae78736cd615f374d3085123a210448e74fc6393"
MULTICALL3_ADDRESS: Final[str] = "0xca11bde05977b3631167028862be2a173976ca11"
ZERO_ADDRESS: Final[str] = "0x0000000000000000000000000000000000000000"
ZERO_HASH32: Final[str] = "0x" + "0" * 64

# Dynamic RocketStorage key & ABI selectors / event topics computed via keccak256.
MINIPOOL_MANAGER_STORAGE_KEY: Final[str] = (
    "0x" + keccak(b"contract.addressrocketMinipoolManager").hex()
)
SEL_GET_ADDRESS: Final[str] = "0x" + keccak(b"getAddress(bytes32)")[:4].hex()
SEL_AGGREGATE3: Final[str] = "0x" + keccak(b"aggregate3((address,bool,bytes)[])")[:4].hex()
SEL_GET_MINIPOOL_EXISTS: Final[str] = "0x" + keccak(b"getMinipoolExists(address)")[:4].hex()

_SEL_GET_MINIPOOL_EXISTS_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_MINIPOOL_EXISTS[2:])

ETHER_DEPOSITED_TOPIC0: Final[str] = "0x" + keccak(b"EtherDeposited(address,uint256,uint256)").hex()
TOKENS_BURNED_TOPIC0: Final[str] = (
    "0x" + keccak(b"TokensBurned(address,uint256,uint256,uint256)").hex()
)

# Pure-integer unit & protocol constants.
GWEI_TO_WEI: Final[int] = 10**9
WAD: Final[int] = 10**18
BPS_SCALE: Final[int] = 10_000
REWARDS_SWEEP_MAX_ETH_WEI: Final[int] = 8 * 10**18
MAX_WITHDRAWALS_PER_BLOCK: Final[int] = 16

DEFAULT_CONFIRMATIONS: Final[int] = 12
MIN_CONFIRMATIONS: Final[int] = 0
MAX_CONFIRMATIONS: Final[int] = 100

DEFAULT_BLOCK_COUNT: Final[int] = 60
MIN_BLOCK_COUNT: Final[int] = 1
MAX_BLOCK_COUNT: Final[int] = 240

DEFAULT_BATCH_SIZE: Final[int] = 128
MIN_BATCH_SIZE: Final[int] = 1
MAX_BATCH_SIZE: Final[int] = 256

DEFAULT_MAX_LAG_BLOCKS: Final[int] = 20
MIN_MAX_LAG_BLOCKS: Final[int] = 1
MAX_MAX_LAG_BLOCKS: Final[int] = 240

DEFAULT_MAX_REQUESTS: Final[int] = 150
MIN_MAX_REQUESTS: Final[int] = 10
MAX_MAX_REQUESTS: Final[int] = 500

DEFAULT_MIN_INTERVAL_MS: Final[int] = 100
MAX_MIN_INTERVAL_MS: Final[int] = 60_000

DEFAULT_HTTP_TIMEOUT_S: Final[int] = 30
MIN_HTTP_TIMEOUT_S: Final[int] = 1
MAX_HTTP_TIMEOUT_S: Final[int] = 300

MAX_RESPONSE_BYTES: Final[int] = 32 * 1024 * 1024
MAX_RETAINED_EVENTS: Final[int] = 256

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
_POS_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^[1-9][0-9]*$")

_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "provenance",
        "withdrawal_summary",
        "cooccurrence_summary",
        "capture_lag_summary",
        "withdrawal_events",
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
        "reth_address",
        "multicall3_address",
        "from_block",
        "to_block",
        "from_block_hash",
        "to_block_hash",
        "to_block_timestamp",
        "block_count",
        "requests_used",
        "rpc_cost_usd_micros",
        "evidence_count",
        "evidence_digest_sha256",
    }
)
_WITHDRAWAL_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "total_eip4895_withdrawals",
        "unique_withdrawal_addresses",
        "rp_minipool_withdrawals",
        "rp_unique_minipools_hit",
        "rp_rewards_sweep_count",
        "rp_full_exit_ge_8eth_count",
        "rp_withdrawal_share_bps",
        "total_rp_withdrawal_eth_wei",
        "rp_rewards_sweep_eth_wei",
        "median_rp_rewards_sweep_eth_wei",
        "max_rp_rewards_sweep_eth_wei",
        "total_ether_deposited_logs",
        "total_tokens_burned_logs",
    }
)
_COOCCURRENCE_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "blocks_with_0_rp_sweeps",
        "blocks_with_1_rp_sweep",
        "blocks_with_2_rp_sweeps",
        "blocks_with_3_rp_sweeps",
        "blocks_with_4plus_rp_sweeps",
        "max_rp_sweeps_in_single_block",
        "multi_sweep_blocks_ge_2",
    }
)
_CAPTURE_LAG_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "max_lag_blocks",
        "paired_rewards_sweeps",
        "unpaired_rewards_sweeps",
        "same_tx_burn_paired_count",
        "paired_same_block_h0",
        "paired_within_1_block",
        "paired_within_5_blocks",
        "same_block_capture_share_bps",
        "within_1_block_capture_share_bps",
        "within_5_block_capture_share_bps",
        "lag_blocks_stats",
    }
)
_LAG_QUANTILE_KEYS: Final[frozenset[str]] = frozenset({"n", "min", "p25", "median", "p75", "max"})
_WITHDRAWAL_EVENT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "block_number",
        "block_hash",
        "withdrawal_index",
        "validator_index",
        "minipool_address",
        "amount_gwei",
        "amount_wei",
        "is_rewards_sweep",
        "paired_deposit_block",
        "paired_deposit_tx_hash",
        "paired_deposit_eth_wei",
        "same_tx_burn_paired",
        "lag_blocks",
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
    """Single-shot stop fault for the read-only EIP-4895 withdrawal probe."""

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
        dir=parent, prefix=".tmp-eip4895-probe-", suffix=suffix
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
# Pure-integer scalar, hex, ABI, block/withdrawal, log, and statistical helpers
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


def _is_pos_dec_str(value: object) -> bool:
    return type(value) is str and _POS_DEC_RE.fullmatch(value) is not None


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


def decode_abi_address(result: object, label: str) -> str:
    """Decode one 32-byte ABI-encoded address word; reject nonzero high padding bytes."""
    if type(result) is not str or _WORD32_RE.fullmatch(result) is None:
        raise MalformedResponse(f"{label} must return a single 32-byte hex word")
    lowered = result.lower()
    if lowered[2:26] != "0" * 24:
        raise MalformedResponse(f"{label} ABI address has nonzero upper 12 bytes")
    return "0x" + lowered[26:]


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


def decode_word_bool(data: bytes, label: str) -> bool:
    """Decode one 32-byte ABI bool word; reject values other than 0 or 1."""
    if len(data) != 32:
        raise MalformedResponse(f"{label} must return 32 bytes, got {len(data)}")
    if data[:31] != b"\x00" * 31 or data[31] not in (0, 1):
        raise MalformedResponse(f"{label} returned non-canonical ABI bool word")
    return data[31] == 1


def _parse_block_header_basic(raw: object) -> tuple[int, str, int]:
    if not isinstance(raw, dict):
        raise MalformedResponse("block header must be an object")
    number = _parse_hex_qty(raw.get("number"), "block.number")
    block_hash = _parse_hash32(raw.get("hash"), "block.hash")
    timestamp = _parse_hex_qty(raw.get("timestamp"), "block.timestamp")
    if block_hash == ZERO_HASH32:
        raise MalformedResponse("block.hash must not be zero")
    if timestamp < 1:
        raise MalformedResponse("block.timestamp must be >= 1")
    return number, block_hash, timestamp


def parse_block_with_withdrawals(raw: object, *, expected_number: int) -> dict[str, Any]:
    """Parse one confirmed block header and its EIP-4895 ``withdrawals`` array fail-closed."""
    number, block_hash, timestamp = _parse_block_header_basic(raw)
    if not isinstance(raw, dict):
        raise MalformedResponse("block header must be an object")
    if number != expected_number:
        raise MalformedResponse(f"block.number {number} != expected {expected_number}")
    parent_hash = _parse_hash32(raw.get("parentHash"), "block.parentHash")
    if number > 0 and parent_hash == ZERO_HASH32:
        raise MalformedResponse("non-genesis block.parentHash must not be zero")
    raw_withdrawals = raw.get("withdrawals")
    if not isinstance(raw_withdrawals, list):
        raise MalformedResponse("block.withdrawals must be a list (post-Shanghai EIP-4895 block)")
    if len(raw_withdrawals) > MAX_WITHDRAWALS_PER_BLOCK:
        raise MalformedResponse(
            f"block.withdrawals length {len(raw_withdrawals)} exceeds EIP-4895 cap "
            f"({MAX_WITHDRAWALS_PER_BLOCK})"
        )

    withdrawals: list[dict[str, Any]] = []
    seen_indices: set[int] = set()
    for pos, item in enumerate(raw_withdrawals):
        if not isinstance(item, dict):
            raise MalformedResponse(f"withdrawals[{pos}] must be an object")
        w_index = _parse_hex_qty(item.get("index"), f"withdrawals[{pos}].index")
        v_index = _parse_hex_qty(item.get("validatorIndex"), f"withdrawals[{pos}].validatorIndex")
        addr = _parse_address(item.get("address"), f"withdrawals[{pos}].address")
        amount_gwei = _parse_hex_qty(item.get("amount"), f"withdrawals[{pos}].amount")
        if w_index in seen_indices:
            raise MalformedResponse(f"duplicate withdrawal index {w_index} in block {number}")
        seen_indices.add(w_index)
        amount_wei = amount_gwei * GWEI_TO_WEI
        withdrawals.append(
            {
                "block_number": number,
                "block_hash": block_hash,
                "withdrawal_index": w_index,
                "validator_index": v_index,
                "address": addr,
                "amount_gwei": amount_gwei,
                "amount_wei": amount_wei,
            }
        )

    return {
        "block_number": number,
        "block_hash": block_hash,
        "parent_hash": parent_hash,
        "timestamp": timestamp,
        "withdrawals": withdrawals,
    }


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
    data = log.get("data")
    if type(data) is not str or _DATA64_RE.fullmatch(data) is None:
        raise MalformedResponse("EtherDeposited data must be two 32-byte words")
    amount_eth_wei = int(data[2:66], 16)
    event_time = int(data[66:130], 16)
    return {
        "block_number": _parse_hex_qty(log.get("blockNumber"), "log.blockNumber"),
        "block_hash": _parse_hash32(log.get("blockHash"), "log.blockHash"),
        "tx_hash": _parse_hash32(log.get("transactionHash"), "log.transactionHash"),
        "tx_index": _parse_hex_qty(log.get("transactionIndex"), "log.transactionIndex"),
        "log_index": _parse_hex_qty(log.get("logIndex"), "log.logIndex"),
        "from_address": "0x" + topic1[26:],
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
    return {
        "block_number": _parse_hex_qty(log.get("blockNumber"), "log.blockNumber"),
        "block_hash": _parse_hash32(log.get("blockHash"), "log.blockHash"),
        "tx_hash": _parse_hash32(log.get("transactionHash"), "log.transactionHash"),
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


def _share_bps(count: int, total: int) -> int:
    if total == 0:
        return 0
    return (count * BPS_SCALE) // total


def _nearest_rank(sorted_values: Sequence[int], percentile: int) -> int:
    rank = max(1, -(-(percentile * len(sorted_values)) // 100))
    return sorted_values[rank - 1]


def _integer_quantiles(values: Sequence[int]) -> dict[str, int | None]:
    ordered = sorted(values)
    if not ordered:
        return {
            "n": 0,
            "min": None,
            "p25": None,
            "median": None,
            "p75": None,
            "max": None,
        }
    return {
        "n": len(ordered),
        "min": ordered[0],
        "p25": _nearest_rank(ordered, 25),
        "median": _nearest_rank(ordered, 50),
        "p75": _nearest_rank(ordered, 75),
        "max": ordered[-1],
    }


def _lower_median(values: Sequence[int]) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    return _nearest_rank(ordered, 50)


def worst_case_probe_requests(*, block_count: int, batch_size: int) -> int:
    """Return exact worst-case JSON-RPC call count for a complete EIP-4895 withdrawal probe."""
    exists_chunks = _ceil_div(block_count * MAX_WITHDRAWALS_PER_BLOCK, batch_size)
    # eth_chainId(1) + eth_getBlockByNumber("latest")(1) + block_count block header fetches
    # + eth_call resolve RocketMinipoolManager(1) + Multicall3 getMinipoolExists chunks
    # + eth_getLogs EtherDeposited(1) + eth_getLogs TokensBurned(1)
    return 1 + 1 + block_count + 1 + exists_chunks + 1 + 1


# ---------------------------------------------------------------------------
# Pure-integer EIP-4895 co-occurrence & causal deposit+burn pairing analysis
# ---------------------------------------------------------------------------


def analyze_eip4895_withdrawals(
    *,
    from_block: int,
    to_block: int,
    all_withdrawals: Sequence[Mapping[str, Any]],
    rp_minipool_addresses: frozenset[str],
    ether_deposited_logs: Sequence[Mapping[str, Any]],
    tokens_burned_logs: Sequence[Mapping[str, Any]],
    max_lag_blocks: int,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """Compute exact integer withdrawal, co-occurrence, capture-lag summaries & bounded events."""
    if not _is_nonneg_int(from_block) or not _is_nonneg_int(to_block) or from_block > to_block:
        raise ValueError("invalid block bounds")
    if not (
        type(max_lag_blocks) is int and MIN_MAX_LAG_BLOCKS <= max_lag_blocks <= MAX_MAX_LAG_BLOCKS
    ):
        raise ValueError(
            f"max_lag_blocks must be an integer in {MIN_MAX_LAG_BLOCKS}..{MAX_MAX_LAG_BLOCKS}"
        )

    block_count = to_block - from_block + 1
    total_eip4895 = len(all_withdrawals)
    unique_addresses = {w["address"] for w in all_withdrawals}

    # Index EtherDeposited logs strictly by minipool sender (from_address), sorted canonically.
    deposits_by_from: dict[str, list[Mapping[str, Any]]] = {}
    for dep in ether_deposited_logs:
        deposits_by_from.setdefault(dep["from_address"], []).append(dep)
    deposit_blocks_by_from: dict[str, list[int]] = {}
    for sender, logs in deposits_by_from.items():
        logs.sort(key=lambda d: (d["block_number"], d["tx_index"], d["log_index"]))
        deposit_blocks_by_from[sender] = [d["block_number"] for d in logs]

    burn_tx_keys: set[tuple[int, str]] = {
        (b["block_number"], b["tx_hash"]) for b in tokens_burned_logs
    }

    rp_withdrawals = sorted(
        (w for w in all_withdrawals if w["address"] in rp_minipool_addresses),
        key=lambda w: (w["block_number"], w["withdrawal_index"]),
    )

    rp_unique_minipools: set[str] = set()
    rp_rewards_sweep_count = 0
    rp_full_exit_count = 0
    total_rp_withdrawal_eth_wei = 0
    rp_rewards_sweep_amounts: list[int] = []
    sweeps_per_block: dict[int, int] = dict.fromkeys(range(from_block, to_block + 1), 0)

    paired_rewards_sweeps = 0
    unpaired_rewards_sweeps = 0
    same_tx_burn_paired_count = 0
    paired_same_block_h0 = 0
    paired_within_1_block = 0
    paired_within_5_blocks = 0
    sweep_lags: list[int] = []

    event_rows: list[dict[str, Any]] = []

    for w in rp_withdrawals:
        blk = w["block_number"]
        mp_addr = w["address"]
        amt_gwei = w["amount_gwei"]
        amt_wei = w["amount_wei"]
        is_sweep = 0 < amt_wei < REWARDS_SWEEP_MAX_ETH_WEI
        is_full_exit = amt_wei >= REWARDS_SWEEP_MAX_ETH_WEI

        rp_unique_minipools.add(mp_addr)
        total_rp_withdrawal_eth_wei += amt_wei
        if is_sweep:
            rp_rewards_sweep_count += 1
            rp_rewards_sweep_amounts.append(amt_wei)
            sweeps_per_block[blk] = sweeps_per_block.get(blk, 0) + 1
        elif is_full_exit:
            rp_full_exit_count += 1

        paired_deposit_block: int | None = None
        paired_deposit_tx_hash: str | None = None
        paired_deposit_eth_wei: str | None = None
        same_tx_burn_paired = False
        lag_blocks: int | None = None

        mp_dep_blocks = deposit_blocks_by_from.get(mp_addr)
        if mp_dep_blocks:
            idx = bisect.bisect_left(mp_dep_blocks, blk)
            if idx < len(mp_dep_blocks):
                cand = deposits_by_from[mp_addr][idx]
                delta = cand["block_number"] - blk
                if 0 <= delta <= max_lag_blocks:
                    paired_deposit_block = cand["block_number"]
                    paired_deposit_tx_hash = cand["tx_hash"]
                    paired_deposit_eth_wei = str(cand["amount_eth_wei"])
                    same_tx_burn_paired = (cand["block_number"], cand["tx_hash"]) in burn_tx_keys
                    lag_blocks = delta

        if is_sweep:
            if lag_blocks is not None:
                paired_rewards_sweeps += 1
                sweep_lags.append(lag_blocks)
                if same_tx_burn_paired:
                    same_tx_burn_paired_count += 1
                if lag_blocks == 0:
                    paired_same_block_h0 += 1
                if lag_blocks <= 1:
                    paired_within_1_block += 1
                if lag_blocks <= 5:
                    paired_within_5_blocks += 1
            else:
                unpaired_rewards_sweeps += 1

        if len(event_rows) < MAX_RETAINED_EVENTS:
            event_rows.append(
                {
                    "block_number": blk,
                    "block_hash": w["block_hash"],
                    "withdrawal_index": w["withdrawal_index"],
                    "validator_index": w["validator_index"],
                    "minipool_address": mp_addr,
                    "amount_gwei": str(amt_gwei),
                    "amount_wei": str(amt_wei),
                    "is_rewards_sweep": is_sweep,
                    "paired_deposit_block": paired_deposit_block,
                    "paired_deposit_tx_hash": paired_deposit_tx_hash,
                    "paired_deposit_eth_wei": paired_deposit_eth_wei,
                    "same_tx_burn_paired": same_tx_burn_paired,
                    "lag_blocks": lag_blocks,
                }
            )

    b0 = b1 = b2 = b3 = b4 = 0
    max_sweeps_single_block = 0
    for count in sweeps_per_block.values():
        if count > max_sweeps_single_block:
            max_sweeps_single_block = count
        if count == 0:
            b0 += 1
        elif count == 1:
            b1 += 1
        elif count == 2:
            b2 += 1
        elif count == 3:
            b3 += 1
        else:
            b4 += 1

    if b0 + b1 + b2 + b3 + b4 != block_count:
        raise ValueError("cooccurrence buckets failed to partition block_count")

    med_sweep = _lower_median(rp_rewards_sweep_amounts)
    max_sweep = max(rp_rewards_sweep_amounts) if rp_rewards_sweep_amounts else 0
    rp_rewards_sweep_eth_wei = sum(rp_rewards_sweep_amounts)

    withdrawal_summary: dict[str, Any] = {
        "total_eip4895_withdrawals": total_eip4895,
        "unique_withdrawal_addresses": len(unique_addresses),
        "rp_minipool_withdrawals": len(rp_withdrawals),
        "rp_unique_minipools_hit": len(rp_unique_minipools),
        "rp_rewards_sweep_count": rp_rewards_sweep_count,
        "rp_full_exit_ge_8eth_count": rp_full_exit_count,
        "rp_withdrawal_share_bps": _share_bps(len(rp_withdrawals), total_eip4895),
        "total_rp_withdrawal_eth_wei": str(total_rp_withdrawal_eth_wei),
        "rp_rewards_sweep_eth_wei": str(rp_rewards_sweep_eth_wei),
        "median_rp_rewards_sweep_eth_wei": None if med_sweep is None else str(med_sweep),
        "max_rp_rewards_sweep_eth_wei": str(max_sweep),
        "total_ether_deposited_logs": len(ether_deposited_logs),
        "total_tokens_burned_logs": len(tokens_burned_logs),
    }
    cooccurrence_summary: dict[str, Any] = {
        "blocks_with_0_rp_sweeps": b0,
        "blocks_with_1_rp_sweep": b1,
        "blocks_with_2_rp_sweeps": b2,
        "blocks_with_3_rp_sweeps": b3,
        "blocks_with_4plus_rp_sweeps": b4,
        "max_rp_sweeps_in_single_block": max_sweeps_single_block,
        "multi_sweep_blocks_ge_2": b2 + b3 + b4,
    }
    capture_lag_summary: dict[str, Any] = {
        "max_lag_blocks": max_lag_blocks,
        "paired_rewards_sweeps": paired_rewards_sweeps,
        "unpaired_rewards_sweeps": unpaired_rewards_sweeps,
        "same_tx_burn_paired_count": same_tx_burn_paired_count,
        "paired_same_block_h0": paired_same_block_h0,
        "paired_within_1_block": paired_within_1_block,
        "paired_within_5_blocks": paired_within_5_blocks,
        "same_block_capture_share_bps": _share_bps(paired_same_block_h0, rp_rewards_sweep_count),
        "within_1_block_capture_share_bps": _share_bps(
            paired_within_1_block, rp_rewards_sweep_count
        ),
        "within_5_block_capture_share_bps": _share_bps(
            paired_within_5_blocks, rp_rewards_sweep_count
        ),
        "lag_blocks_stats": _integer_quantiles(sweep_lags),
    }
    return withdrawal_summary, cooccurrence_summary, capture_lag_summary, event_rows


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
    confirmations: int,
    block_count: int,
    batch_size: int,
    max_lag_blocks: int,
    max_requests: int,
    min_interval_ms: int,
    http_timeout_s: int,
) -> str:
    redacted_url = redact_rpc_url(rpc_url)
    if to_block is not None and not _is_nonneg_int(to_block):
        raise ValueError("to_block must be a non-negative integer")
    checks: tuple[tuple[str, object, int, int], ...] = (
        ("confirmations", confirmations, MIN_CONFIRMATIONS, MAX_CONFIRMATIONS),
        ("block_count", block_count, MIN_BLOCK_COUNT, MAX_BLOCK_COUNT),
        ("batch_size", batch_size, MIN_BATCH_SIZE, MAX_BATCH_SIZE),
        ("max_lag_blocks", max_lag_blocks, MIN_MAX_LAG_BLOCKS, MAX_MAX_LAG_BLOCKS),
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


def run_eip4895_withdrawal_probe(
    *,
    ledger_db: Path,
    rpc_url: str = DEFAULT_RPC_URL,
    to_block: int | None = None,
    confirmations: int = DEFAULT_CONFIRMATIONS,
    block_count: int = DEFAULT_BLOCK_COUNT,
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_lag_blocks: int = DEFAULT_MAX_LAG_BLOCKS,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    min_interval_ms: int = DEFAULT_MIN_INTERVAL_MS,
    http_timeout_s: int = DEFAULT_HTTP_TIMEOUT_S,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep_ms: Callable[[int], None] = _sleep_ms,
) -> dict[str, Any]:
    """Execute the bounded read-only Mainnet EIP-4895 withdrawal probe and return sealed JSON."""
    redacted_url = _validate_probe_params(
        rpc_url=rpc_url,
        to_block=to_block,
        confirmations=confirmations,
        block_count=block_count,
        batch_size=batch_size,
        max_lag_blocks=max_lag_blocks,
        max_requests=max_requests,
        min_interval_ms=min_interval_ms,
        http_timeout_s=http_timeout_s,
    )
    needed = worst_case_probe_requests(block_count=block_count, batch_size=batch_size)
    if max_requests < needed:
        raise ProbeFault(
            "preflight",
            "BudgetRefused",
            f"max_requests ({max_requests}) below worst-case required ({needed})",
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
    if remaining < needed:
        if owned_client is not None:
            owned_client.close()
        raise ProbeFault(
            "preflight",
            "BudgetRefused",
            f"remaining ledger quota ({remaining}) below worst-case required ({needed})",
            requests_used=0,
            evidence=(),
        )

    try:
        # 1. Verify eth_chainId == 1 and resolve confirmed window [from_block, to_block].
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
            head_number, _, _ = _parse_block_header_basic(raw_latest)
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
        from_block = pinned_to_block - block_count + 1
        if from_block < 0:
            raise ProbeFault(
                "confirmed_block",
                "WindowBeforeGenesis",
                f"to_block {pinned_to_block} too small for block_count {block_count}",
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )

        # 2. Fetch block headers across [from_block, to_block] & enforce parent-hash contiguity.
        blocks: list[dict[str, Any]] = []
        block_hashes: dict[int, str] = {}
        all_withdrawals: list[dict[str, Any]] = []

        for blk_num in range(from_block, pinned_to_block + 1):
            if blk_num == head_number:
                raw_block = raw_latest
            else:
                raw_block = rpc.call("block_header", "eth_getBlockByNumber", [hex(blk_num), False])
            try:
                parsed_block = parse_block_with_withdrawals(raw_block, expected_number=blk_num)
            except MalformedResponse as exc:
                raise ProbeFault(
                    "block_header",
                    "MalformedResponse",
                    str(exc),
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                ) from exc

            if blocks:
                prev_hash = blocks[-1]["block_hash"]
                if parsed_block["parent_hash"] != prev_hash:
                    raise ProbeFault(
                        "block_header",
                        "ReorgDetected",
                        (
                            f"parentHash discontinuity at block {blk_num}: "
                            f"{parsed_block['parent_hash']} != {prev_hash}"
                        ),
                        requests_used=rpc.count,
                        evidence=rpc.evidence,
                    )
            blocks.append(parsed_block)
            block_hashes[blk_num] = parsed_block["block_hash"]
            all_withdrawals.extend(parsed_block["withdrawals"])

        from_block_hash: str = blocks[0]["block_hash"]
        to_block_hash: str = blocks[-1]["block_hash"]
        to_block_timestamp: int = blocks[-1]["timestamp"]
        pinned_tag = hex(pinned_to_block)

        # 3. Dynamically resolve RocketMinipoolManager via RocketStorage.getAddress at to_block.
        get_addr_calldata = SEL_GET_ADDRESS + MINIPOOL_MANAGER_STORAGE_KEY[2:]
        raw_mgr_word = rpc.call(
            "resolve_minipool_manager",
            "eth_call",
            [{"to": ROCKET_STORAGE_ADDRESS, "data": get_addr_calldata}, pinned_tag],
        )
        try:
            minipool_manager_address = decode_abi_address(
                raw_mgr_word, "RocketStorage.getAddress(rocketMinipoolManager)"
            )
        except MalformedResponse as exc:
            raise ProbeFault(
                "resolve_minipool_manager",
                "MalformedResponse",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc
        if minipool_manager_address == ZERO_ADDRESS:
            raise ProbeFault(
                "resolve_minipool_manager",
                "ZeroMinipoolManagerAddress",
                "RocketStorage.getAddress resolved zero address for rocketMinipoolManager",
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )

        # 4. Deduplicate unique withdrawal addresses & verify getMinipoolExists via Multicall3.
        unique_addresses = sorted({w["address"] for w in all_withdrawals})
        rp_minipool_set: set[str] = set()
        if unique_addresses:
            exists_calls = [
                (minipool_manager_address, False, encode_get_minipool_exists_calldata(addr))
                for addr in unique_addresses
            ]
            exists_results = rpc.multicall3_chunked(
                "minipool_exists",
                exists_calls,
                pinned_tag=pinned_tag,
                batch_size=batch_size,
            )
            try:
                for addr, (ok, ret_bytes) in zip(unique_addresses, exists_results, strict=True):
                    if not ok:
                        raise MalformedResponse(f"getMinipoolExists({addr}) subcall failed")
                    if decode_word_bool(ret_bytes, f"getMinipoolExists({addr})"):
                        rp_minipool_set.add(addr)
            except MalformedResponse as exc:
                raise ProbeFault(
                    "minipool_exists",
                    "MalformedResponse",
                    str(exc),
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                ) from exc

        # 5. Fetch EtherDeposited & TokensBurned logs over [from_block, to_block] & verify hashes.
        raw_dep_logs = rpc.call(
            "logs_ether_deposited",
            "eth_getLogs",
            [
                {
                    "address": RETH_TOKEN_ADDRESS,
                    "topics": [ETHER_DEPOSITED_TOPIC0],
                    "fromBlock": hex(from_block),
                    "toBlock": hex(pinned_to_block),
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
        ether_deposited_parsed: list[dict[str, Any]] = []
        seen_dep_keys: set[tuple[str, int]] = set()
        try:
            for item in raw_dep_logs:
                dep = decode_ether_deposited_log(item)
                if not (from_block <= dep["block_number"] <= pinned_to_block):
                    raise MalformedResponse("EtherDeposited log outside requested block window")
                if block_hashes.get(dep["block_number"]) != dep["block_hash"]:
                    raise MalformedResponse(
                        "EtherDeposited log blockHash conflicts with fetched block header (reorg)"
                    )
                dedup_key = (dep["tx_hash"], dep["log_index"])
                if dedup_key in seen_dep_keys:
                    raise MalformedResponse("duplicate EtherDeposited log")
                seen_dep_keys.add(dedup_key)
                ether_deposited_parsed.append(dep)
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
                    "fromBlock": hex(from_block),
                    "toBlock": hex(pinned_to_block),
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
        tokens_burned_parsed: list[dict[str, Any]] = []
        seen_burn_keys: set[tuple[str, int]] = set()
        try:
            for item in raw_burn_logs:
                burn = decode_tokens_burned_log(item)
                if not (from_block <= burn["block_number"] <= pinned_to_block):
                    raise MalformedResponse("TokensBurned log outside requested block window")
                if block_hashes.get(burn["block_number"]) != burn["block_hash"]:
                    raise MalformedResponse(
                        "TokensBurned log blockHash conflicts with fetched block header (reorg)"
                    )
                dedup_key = (burn["tx_hash"], burn["log_index"])
                if dedup_key in seen_burn_keys:
                    raise MalformedResponse("duplicate TokensBurned log")
                seen_burn_keys.add(dedup_key)
                tokens_burned_parsed.append(burn)
        except MalformedResponse as exc:
            raise ProbeFault(
                "logs_tokens_burned",
                "MalformedResponse",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc
    finally:
        if owned_client is not None:
            owned_client.close()

    withdrawal_summary, cooccurrence_summary, capture_lag_summary, withdrawal_events = (
        analyze_eip4895_withdrawals(
            from_block=from_block,
            to_block=pinned_to_block,
            all_withdrawals=all_withdrawals,
            rp_minipool_addresses=frozenset(rp_minipool_set),
            ether_deposited_logs=ether_deposited_parsed,
            tokens_burned_logs=tokens_burned_parsed,
            max_lag_blocks=max_lag_blocks,
        )
    )

    evidence_list = list(rpc.evidence)
    evidence_digest = sha256_hex(canonical_json(evidence_list))
    provenance: dict[str, Any] = {
        "chain_id": CHAIN_ID,
        "rpc_url_redacted": redacted_url,
        "rocket_storage_address": ROCKET_STORAGE_ADDRESS,
        "minipool_manager_address": minipool_manager_address,
        "reth_address": RETH_TOKEN_ADDRESS,
        "multicall3_address": MULTICALL3_ADDRESS,
        "from_block": from_block,
        "to_block": pinned_to_block,
        "from_block_hash": from_block_hash,
        "to_block_hash": to_block_hash,
        "to_block_timestamp": to_block_timestamp,
        "block_count": block_count,
        "requests_used": rpc.count,
        "rpc_cost_usd_micros": 0,
        "evidence_count": len(evidence_list),
        "evidence_digest_sha256": evidence_digest,
    }

    report = seal_probe_report(
        {
            "schema": PROBE_SCHEMA,
            "provenance": provenance,
            "withdrawal_summary": withdrawal_summary,
            "cooccurrence_summary": cooccurrence_summary,
            "capture_lag_summary": capture_lag_summary,
            "withdrawal_events": withdrawal_events,
            "evidence": evidence_list,
            **_authority_flags(),
        }
    )
    if not verify_eip4895_withdrawal_probe_report(report):
        raise ValueError("internal self-verification failed on freshly built EIP-4895 probe report")
    return report


# ---------------------------------------------------------------------------
# Fail-closed verifier
# ---------------------------------------------------------------------------


def _verify_lag_quantiles(
    raw: object,
    *,
    expected_n: int,
    max_lag_blocks: int,
    h0_count: int,
    within_1_count: int,
    within_5_count: int,
) -> bool:
    if not isinstance(raw, Mapping) or set(raw) != _LAG_QUANTILE_KEYS:
        return False
    n = raw["n"]
    if not _is_nonneg_int(n) or n != expected_n:
        return False
    if n == 0:
        return all(raw[k] is None for k in ("min", "p25", "median", "p75", "max"))
    v_min = raw["min"]
    v_p25 = raw["p25"]
    v_med = raw["median"]
    v_p75 = raw["p75"]
    v_max = raw["max"]
    if (
        type(v_min) is not int
        or type(v_p25) is not int
        or type(v_med) is not int
        or type(v_p75) is not int
        or type(v_max) is not int
    ):
        return False
    if not (0 <= v_min <= v_p25 <= v_med <= v_p75 <= v_max <= max_lag_blocks):
        return False
    if (h0_count > 0) != (v_min == 0):
        return False
    if (h0_count == expected_n) != (v_max == 0):
        return False
    if (within_1_count > 0) != (v_min <= 1):
        return False
    if (within_1_count == expected_n) != (v_max <= 1):
        return False
    if (within_5_count > 0) != (v_min <= 5):
        return False
    return (within_5_count == expected_n) == (v_max <= 5)


def _verify_provenance(prov: object, evidence: object) -> tuple[int, int, str, str, int] | None:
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
    if not _is_lower_addr(mm_addr) or mm_addr == ZERO_ADDRESS:
        return None
    if prov["reth_address"] != RETH_TOKEN_ADDRESS:
        return None
    if prov["multicall3_address"] != MULTICALL3_ADDRESS:
        return None

    from_block = prov["from_block"]
    to_block = prov["to_block"]
    from_block_hash = prov["from_block_hash"]
    to_block_hash = prov["to_block_hash"]
    to_block_ts = prov["to_block_timestamp"]
    block_count = prov["block_count"]
    requests_used = prov["requests_used"]
    rpc_cost = prov["rpc_cost_usd_micros"]
    evidence_count = prov["evidence_count"]
    evidence_digest = prov["evidence_digest_sha256"]

    if (
        not _is_nonneg_int(from_block)
        or not _is_nonneg_int(to_block)
        or from_block > to_block
        or not _is_lower_hash32(from_block_hash)
        or from_block_hash == ZERO_HASH32
        or not _is_lower_hash32(to_block_hash)
        or to_block_hash == ZERO_HASH32
        or (from_block == to_block and from_block_hash != to_block_hash)
        or (from_block < to_block and from_block_hash == to_block_hash)
        or not _is_pos_int(to_block_ts)
        or not _is_pos_int(block_count)
        or not (MIN_BLOCK_COUNT <= block_count <= MAX_BLOCK_COUNT)
        or block_count != to_block - from_block + 1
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
    return from_block, to_block, from_block_hash, to_block_hash, block_count


def _verify_summaries(
    ws: object,
    co: object,
    lag: object,
    *,
    block_count: int,
) -> tuple[int, int, int, int, int] | None:
    if (
        not isinstance(ws, Mapping)
        or set(ws) != _WITHDRAWAL_SUMMARY_KEYS
        or not isinstance(co, Mapping)
        or set(co) != _COOCCURRENCE_SUMMARY_KEYS
        or not isinstance(lag, Mapping)
        or set(lag) != _CAPTURE_LAG_SUMMARY_KEYS
    ):
        return None

    total_w = ws["total_eip4895_withdrawals"]
    uniq_addr = ws["unique_withdrawal_addresses"]
    rp_w = ws["rp_minipool_withdrawals"]
    rp_uniq = ws["rp_unique_minipools_hit"]
    rp_sweeps = ws["rp_rewards_sweep_count"]
    rp_exits = ws["rp_full_exit_ge_8eth_count"]
    rp_share_bps = ws["rp_withdrawal_share_bps"]
    tot_rp_wei_s = ws["total_rp_withdrawal_eth_wei"]
    sweep_wei_s = ws["rp_rewards_sweep_eth_wei"]
    med_sweep_s = ws["median_rp_rewards_sweep_eth_wei"]
    max_sweep_s = ws["max_rp_rewards_sweep_eth_wei"]
    dep_logs = ws["total_ether_deposited_logs"]
    burn_logs = ws["total_tokens_burned_logs"]

    if (
        not _is_nonneg_int(total_w)
        or total_w > block_count * MAX_WITHDRAWALS_PER_BLOCK
        or not _is_nonneg_int(uniq_addr)
        or uniq_addr > total_w
        or (uniq_addr == 0) != (total_w == 0)
        or not _is_nonneg_int(rp_w)
        or rp_w > total_w
        or not _is_nonneg_int(rp_uniq)
        or rp_uniq > rp_w
        or rp_uniq > uniq_addr
        or (rp_uniq == 0) != (rp_w == 0)
        or not _is_nonneg_int(rp_sweeps)
        or not _is_nonneg_int(rp_exits)
        or rp_sweeps + rp_exits > rp_w
        or type(rp_share_bps) is not int
        or rp_share_bps != _share_bps(rp_w, total_w)
        or not _is_nonneg_dec_str(tot_rp_wei_s)
        or not _is_nonneg_dec_str(sweep_wei_s)
        or not _is_nonneg_dec_str(max_sweep_s)
        or not _is_nonneg_int(dep_logs)
        or not _is_nonneg_int(burn_logs)
    ):
        return None

    tot_rp_wei = int(tot_rp_wei_s, 10)
    sweep_wei = int(sweep_wei_s, 10)
    max_sweep_wei = int(max_sweep_s, 10)
    if (
        tot_rp_wei % GWEI_TO_WEI != 0
        or sweep_wei % GWEI_TO_WEI != 0
        or max_sweep_wei % GWEI_TO_WEI != 0
        or sweep_wei > tot_rp_wei
        or tot_rp_wei - sweep_wei < rp_exits * REWARDS_SWEEP_MAX_ETH_WEI
        or (rp_exits == 0 and tot_rp_wei != sweep_wei)
    ):
        return None

    if rp_sweeps == 0:
        if sweep_wei != 0 or med_sweep_s is not None or max_sweep_wei != 0:
            return None
    else:
        if not _is_pos_dec_str(med_sweep_s) or max_sweep_wei <= 0:
            return None
        med_sweep_wei = int(med_sweep_s, 10)
        if (
            med_sweep_wei % GWEI_TO_WEI != 0
            or not (GWEI_TO_WEI <= med_sweep_wei <= max_sweep_wei < REWARDS_SWEEP_MAX_ETH_WEI)
            or sweep_wei < rp_sweeps * GWEI_TO_WEI
            or sweep_wei < max_sweep_wei
            or sweep_wei > max_sweep_wei * rp_sweeps
        ):
            return None
        if rp_sweeps == 1 and not (med_sweep_wei == max_sweep_wei == sweep_wei):
            return None

    b0 = co["blocks_with_0_rp_sweeps"]
    b1 = co["blocks_with_1_rp_sweep"]
    b2 = co["blocks_with_2_rp_sweeps"]
    b3 = co["blocks_with_3_rp_sweeps"]
    b4 = co["blocks_with_4plus_rp_sweeps"]
    max_in_blk = co["max_rp_sweeps_in_single_block"]
    multi_ge_2 = co["multi_sweep_blocks_ge_2"]

    if (
        not _is_nonneg_int(b0)
        or not _is_nonneg_int(b1)
        or not _is_nonneg_int(b2)
        or not _is_nonneg_int(b3)
        or not _is_nonneg_int(b4)
        or not _is_nonneg_int(max_in_blk)
        or not _is_nonneg_int(multi_ge_2)
        or b0 + b1 + b2 + b3 + b4 != block_count
        or multi_ge_2 != b2 + b3 + b4
        or max_in_blk > MAX_WITHDRAWALS_PER_BLOCK
        or max_in_blk > rp_sweeps
    ):
        return None

    if b4 > 0:
        if max_in_blk < 4:
            return None
    elif b3 > 0:
        if max_in_blk != 3:
            return None
    elif b2 > 0:
        if max_in_blk != 2:
            return None
    elif b1 > 0:
        if max_in_blk != 1:
            return None
    elif max_in_blk != 0:
        return None

    base_sweeps = b1 + 2 * b2 + 3 * b3
    if b4 == 0:
        if rp_sweeps != base_sweeps:
            return None
    else:
        if not (base_sweeps + 4 * b4 <= rp_sweeps <= base_sweeps + b4 * max_in_blk):
            return None
        if b4 == 1 and rp_sweeps != base_sweeps + max_in_blk:
            return None

    max_lag = lag["max_lag_blocks"]
    paired = lag["paired_rewards_sweeps"]
    unpaired = lag["unpaired_rewards_sweeps"]
    same_tx_burn = lag["same_tx_burn_paired_count"]
    h0 = lag["paired_same_block_h0"]
    w1 = lag["paired_within_1_block"]
    w5 = lag["paired_within_5_blocks"]
    h0_bps = lag["same_block_capture_share_bps"]
    w1_bps = lag["within_1_block_capture_share_bps"]
    w5_bps = lag["within_5_block_capture_share_bps"]

    if (
        type(max_lag) is not int
        or not (MIN_MAX_LAG_BLOCKS <= max_lag <= MAX_MAX_LAG_BLOCKS)
        or not _is_nonneg_int(paired)
        or not _is_nonneg_int(unpaired)
        or not _is_nonneg_int(same_tx_burn)
        or not _is_nonneg_int(h0)
        or not _is_nonneg_int(w1)
        or not _is_nonneg_int(w5)
        or not (0 <= h0 <= w1 <= w5 <= paired <= rp_sweeps)
        or paired + unpaired != rp_sweeps
        or same_tx_burn > paired
        or (dep_logs == 0 and paired != 0)
        or (burn_logs == 0 and same_tx_burn != 0)
        or (max_lag <= 1 and w1 != paired)
        or (max_lag <= 5 and w5 != paired)
        or type(h0_bps) is not int
        or h0_bps != _share_bps(h0, rp_sweeps)
        or type(w1_bps) is not int
        or w1_bps != _share_bps(w1, rp_sweeps)
        or type(w5_bps) is not int
        or w5_bps != _share_bps(w5, rp_sweeps)
    ):
        return None

    if not _verify_lag_quantiles(
        lag["lag_blocks_stats"],
        expected_n=paired,
        max_lag_blocks=max_lag,
        h0_count=h0,
        within_1_count=w1,
        within_5_count=w5,
    ):
        return None

    return rp_w, max_lag, dep_logs, burn_logs, block_count


def _verify_withdrawal_events(
    rows: object,
    *,
    from_block: int,
    to_block: int,
    from_block_hash: str,
    to_block_hash: str,
    rp_minipool_withdrawals: int,
    max_lag_blocks: int,
    total_ether_deposited_logs: int,
    total_tokens_burned_logs: int,
    ws: Mapping[str, Any],
    co: Mapping[str, Any],
    lag: Mapping[str, Any],
) -> bool:
    if not isinstance(rows, list):
        return False
    expected_len = min(rp_minipool_withdrawals, MAX_RETAINED_EVENTS)
    if len(rows) != expected_len:
        return False

    prev_key: tuple[int, int] | None = None
    seen_block_hashes: dict[int, str] = {from_block: from_block_hash, to_block: to_block_hash}
    unique_mps: set[str] = set()
    tot_wei = 0
    sweep_amounts: list[int] = []
    full_exit_count = 0
    sweeps_per_block: dict[int, int] = dict.fromkeys(range(from_block, to_block + 1), 0)

    paired_sweeps = 0
    same_tx_burn_sweeps = 0
    h0_sweeps = 0
    w1_sweeps = 0
    w5_sweeps = 0
    sweep_lags: list[int] = []

    for row in rows:
        if not isinstance(row, Mapping) or set(row) != _WITHDRAWAL_EVENT_KEYS:
            return False
        blk = row["block_number"]
        blk_hash = row["block_hash"]
        w_idx = row["withdrawal_index"]
        v_idx = row["validator_index"]
        mp_addr = row["minipool_address"]
        amt_gwei_s = row["amount_gwei"]
        amt_wei_s = row["amount_wei"]
        is_sweep = row["is_rewards_sweep"]
        same_tx_burn = row["same_tx_burn_paired"]

        if (
            not _is_nonneg_int(blk)
            or not (from_block <= blk <= to_block)
            or not _is_lower_hash32(blk_hash)
            or blk_hash == ZERO_HASH32
            or not _is_nonneg_int(w_idx)
            or not _is_nonneg_int(v_idx)
            or not _is_lower_addr(mp_addr)
            or mp_addr == ZERO_ADDRESS
            or not _is_nonneg_dec_str(amt_gwei_s)
            or not _is_nonneg_dec_str(amt_wei_s)
            or type(is_sweep) is not bool
            or type(same_tx_burn) is not bool
        ):
            return False

        known_hash = seen_block_hashes.get(blk)
        if known_hash is not None and known_hash != blk_hash:
            return False
        seen_block_hashes[blk] = blk_hash

        key = (blk, w_idx)
        if prev_key is not None and key <= prev_key:
            return False
        prev_key = key

        amt_gwei = int(amt_gwei_s, 10)
        amt_wei = int(amt_wei_s, 10)
        if amt_wei != amt_gwei * GWEI_TO_WEI:
            return False
        if is_sweep is not (0 < amt_wei < REWARDS_SWEEP_MAX_ETH_WEI):
            return False

        p_blk = row["paired_deposit_block"]
        p_tx = row["paired_deposit_tx_hash"]
        p_eth = row["paired_deposit_eth_wei"]
        p_lag = row["lag_blocks"]

        if p_blk is None:
            if p_tx is not None or p_eth is not None or p_lag is not None or same_tx_burn:
                return False
        else:
            if (
                total_ether_deposited_logs == 0
                or not _is_nonneg_int(p_blk)
                or not (blk <= p_blk <= to_block)
                or not _is_lower_hash32(p_tx)
                or p_tx == ZERO_HASH32
                or not _is_nonneg_dec_str(p_eth)
                or not _is_nonneg_int(p_lag)
                or p_lag != p_blk - blk
                or p_lag > max_lag_blocks
                or (total_tokens_burned_logs == 0 and same_tx_burn)
            ):
                return False

        unique_mps.add(mp_addr)
        tot_wei += amt_wei
        if is_sweep:
            sweep_amounts.append(amt_wei)
            sweeps_per_block[blk] = sweeps_per_block.get(blk, 0) + 1
            if p_lag is not None:
                paired_sweeps += 1
                sweep_lags.append(p_lag)
                if same_tx_burn:
                    same_tx_burn_sweeps += 1
                if p_lag == 0:
                    h0_sweeps += 1
                if p_lag <= 1:
                    w1_sweeps += 1
                if p_lag <= 5:
                    w5_sweeps += 1
        elif amt_wei >= REWARDS_SWEEP_MAX_ETH_WEI:
            full_exit_count += 1

    if rp_minipool_withdrawals <= MAX_RETAINED_EVENTS:
        med = _lower_median(sweep_amounts)
        mx = max(sweep_amounts) if sweep_amounts else 0
        b0 = sum(1 for c in sweeps_per_block.values() if c == 0)
        b1 = sum(1 for c in sweeps_per_block.values() if c == 1)
        b2 = sum(1 for c in sweeps_per_block.values() if c == 2)
        b3 = sum(1 for c in sweeps_per_block.values() if c == 3)
        b4 = sum(1 for c in sweeps_per_block.values() if c >= 4)
        max_blk_sweeps = max(sweeps_per_block.values(), default=0)
        if (
            len(unique_mps) != ws["rp_unique_minipools_hit"]
            or len(sweep_amounts) != ws["rp_rewards_sweep_count"]
            or full_exit_count != ws["rp_full_exit_ge_8eth_count"]
            or str(tot_wei) != ws["total_rp_withdrawal_eth_wei"]
            or str(sum(sweep_amounts)) != ws["rp_rewards_sweep_eth_wei"]
            or (None if med is None else str(med)) != ws["median_rp_rewards_sweep_eth_wei"]
            or str(mx) != ws["max_rp_rewards_sweep_eth_wei"]
            or b0 != co["blocks_with_0_rp_sweeps"]
            or b1 != co["blocks_with_1_rp_sweep"]
            or b2 != co["blocks_with_2_rp_sweeps"]
            or b3 != co["blocks_with_3_rp_sweeps"]
            or b4 != co["blocks_with_4plus_rp_sweeps"]
            or max_blk_sweeps != co["max_rp_sweeps_in_single_block"]
            or (b2 + b3 + b4) != co["multi_sweep_blocks_ge_2"]
            or paired_sweeps != lag["paired_rewards_sweeps"]
            or same_tx_burn_sweeps != lag["same_tx_burn_paired_count"]
            or h0_sweeps != lag["paired_same_block_h0"]
            or w1_sweeps != lag["paired_within_1_block"]
            or w5_sweeps != lag["paired_within_5_blocks"]
            or _integer_quantiles(sweep_lags) != lag["lag_blocks_stats"]
        ):
            return False
    else:
        if (
            len(unique_mps) > ws["rp_unique_minipools_hit"]
            or len(sweep_amounts) > ws["rp_rewards_sweep_count"]
            or full_exit_count > ws["rp_full_exit_ge_8eth_count"]
            or tot_wei > int(ws["total_rp_withdrawal_eth_wei"], 10)
            or sum(sweep_amounts) > int(ws["rp_rewards_sweep_eth_wei"], 10)
            or paired_sweeps > lag["paired_rewards_sweeps"]
            or same_tx_burn_sweeps > lag["same_tx_burn_paired_count"]
            or h0_sweeps > lag["paired_same_block_h0"]
            or w1_sweeps > lag["paired_within_1_block"]
            or w5_sweeps > lag["paired_within_5_blocks"]
        ):
            return False

    return True


def verify_eip4895_withdrawal_probe_report(report: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-eip4895-withdrawal-probe.v1`` reports."""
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
    from_block, to_block, from_block_hash, to_block_hash, block_count = prov_checked

    ws = report["withdrawal_summary"]
    co = report["cooccurrence_summary"]
    lag = report["capture_lag_summary"]
    summaries_checked = _verify_summaries(ws, co, lag, block_count=block_count)
    if summaries_checked is None:
        return False
    rp_w, max_lag, dep_logs, burn_logs, _ = summaries_checked

    return _verify_withdrawal_events(
        report["withdrawal_events"],
        from_block=from_block,
        to_block=to_block,
        from_block_hash=from_block_hash,
        to_block_hash=to_block_hash,
        rp_minipool_withdrawals=rp_w,
        max_lag_blocks=max_lag,
        total_ether_deposited_logs=dep_logs,
        total_tokens_burned_logs=burn_logs,
        ws=ws,
        co=co,
        lag=lag,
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


def render_eip4895_withdrawal_probe_markdown(report: Mapping[str, Any]) -> str:
    """Render a deterministic zero-float Markdown executive summary for a verified probe report."""
    if not verify_eip4895_withdrawal_probe_report(report):
        raise ValueError("cannot render Markdown for unverified EIP-4895 withdrawal probe report")

    prov = report["provenance"]
    ws = report["withdrawal_summary"]
    co = report["cooccurrence_summary"]
    lag = report["capture_lag_summary"]
    stats = lag["lag_blocks_stats"]
    events = report["withdrawal_events"]

    if stats["n"] == 0:
        lag_stats_text = "N/A (`n = 0`)"
    else:
        lag_stats_text = (
            f"n={stats['n']:,} · min={stats['min']} · p25={stats['p25']} · "
            f"median={stats['median']} · p75={stats['p75']} · max={stats['max']} blocks"
        )

    med_sweep_text = (
        "N/A"
        if ws["median_rp_rewards_sweep_eth_wei"] is None
        else f"`{_fmt_wei_eth(ws['median_rp_rewards_sweep_eth_wei'])} ETH`"
    )

    lines = [
        "# Ethereum Mainnet EIP-4895 Rocket Pool Minipool Withdrawal & Causal Capture Probe",
        "",
        (
            "> **Shadow Read-Only Evidence**: `execution_eligible=false`, "
            "`release_permitted=false`, `promotion_evaluated=false`, "
            "`counts_toward_direct_5bps_gate=false`, `rpc_cost_usd_micros=0`."
        ),
        "",
        "## 1. Provenance & Contiguous Block Window",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Schema | `{report['schema']}` |",
        f"| Report SHA-256 | `{report['report_sha256']}` |",
        f"| Chain ID | `{prov['chain_id']}` |",
        f"| RPC Endpoint (Redacted) | `{prov['rpc_url_redacted']}` |",
        f"| RocketStorage | `{prov['rocket_storage_address']}` |",
        (
            f"| RocketMinipoolManager (Resolved at `to_block`) | "
            f"`{prov['minipool_manager_address']}` |"
        ),
        f"| RocketTokenRETH | `{prov['reth_address']}` |",
        f"| Multicall3 | `{prov['multicall3_address']}` |",
        (
            f"| Confirmed Block Window | `{prov['from_block']:,}` .. `{prov['to_block']:,}` "
            f"(`{prov['block_count']:,}` contiguous blocks) |"
        ),
        f"| Pinned `from_block_hash` | `{prov['from_block_hash']}` |",
        f"| Pinned `to_block_hash` | `{prov['to_block_hash']}` |",
        f"| Pinned `to_block_timestamp` | `{prov['to_block_timestamp']}` |",
        (
            f"| RPC Requests / Evidence | `{prov['requests_used']}` calls "
            f"(cost `{prov['rpc_cost_usd_micros']}` USD micros) |"
        ),
        f"| Evidence Digest SHA-256 | `{prov['evidence_digest_sha256']}` |",
        "",
        "## 2. EIP-4895 Withdrawal & Rocket Pool Minipool Summary",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Total EIP-4895 Withdrawals | `{ws['total_eip4895_withdrawals']:,}` |",
        f"| Unique Withdrawal Addresses | `{ws['unique_withdrawal_addresses']:,}` |",
        (
            f"| Rocket Pool Minipool Withdrawals | `{ws['rp_minipool_withdrawals']:,}` "
            f"({_fmt_bps_pct(ws['rp_withdrawal_share_bps'])}) |"
        ),
        f"| Unique RP Minipools Hit | `{ws['rp_unique_minipools_hit']:,}` |",
        f"| RP Rewards Sweeps (`0 < wei < 8 ETH`) | `{ws['rp_rewards_sweep_count']:,}` |",
        f"| RP Full Exits (`>= 8 ETH`) | `{ws['rp_full_exit_ge_8eth_count']:,}` |",
        (
            f"| Total RP Withdrawal ETH | `{_fmt_wei_eth(ws['total_rp_withdrawal_eth_wei'])} ETH` "
            f"(`{ws['total_rp_withdrawal_eth_wei']}` wei) |"
        ),
        (
            f"| RP Rewards Sweep ETH | `{_fmt_wei_eth(ws['rp_rewards_sweep_eth_wei'])} ETH` "
            f"(`{ws['rp_rewards_sweep_eth_wei']}` wei) |"
        ),
        f"| Median RP Rewards Sweep ETH | {med_sweep_text} |",
        f"| Max RP Rewards Sweep ETH | `{_fmt_wei_eth(ws['max_rp_rewards_sweep_eth_wei'])} ETH` |",
        f"| `rETH.EtherDeposited` Logs in Window | `{ws['total_ether_deposited_logs']:,}` |",
        f"| `rETH.TokensBurned` Logs in Window | `{ws['total_tokens_burned_logs']:,}` |",
        "",
        "## 3. Per-Block Rewards-Sweep Co-Occurrence Distribution",
        "",
        "| Bucket | Blocks |",
        "| --- | --- |",
        f"| `k = 0` RP rewards sweeps | `{co['blocks_with_0_rp_sweeps']:,}` |",
        f"| `k = 1` RP rewards sweep | `{co['blocks_with_1_rp_sweep']:,}` |",
        f"| `k = 2` RP rewards sweeps | `{co['blocks_with_2_rp_sweeps']:,}` |",
        f"| `k = 3` RP rewards sweeps | `{co['blocks_with_3_rp_sweeps']:,}` |",
        f"| `k >= 4` RP rewards sweeps | `{co['blocks_with_4plus_rp_sweeps']:,}` |",
        f"| Multi-Sweep Blocks (`k >= 2`) | `{co['multi_sweep_blocks_ge_2']:,}` |",
        f"| Max RP Sweeps in a Single Block | `{co['max_rp_sweeps_in_single_block']:,}` |",
        "",
        "## 4. Causal Deposit & Same-Tx Burn Capture Lag Summary",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Pairing Horizon (`max_lag_blocks`) | `{lag['max_lag_blocks']}` blocks |",
        (
            f"| Paired Rewards Sweeps | `{lag['paired_rewards_sweeps']:,}` / "
            f"`{ws['rp_rewards_sweep_count']:,}` |"
        ),
        f"| Unpaired Rewards Sweeps | `{lag['unpaired_rewards_sweeps']:,}` |",
        f"| Same-Tx `TokensBurned` Paired | `{lag['same_tx_burn_paired_count']:,}` |",
        (
            f"| Same-Block `H+0` Capture | `{lag['paired_same_block_h0']:,}` "
            f"({_fmt_bps_pct(lag['same_block_capture_share_bps'])}) |"
        ),
        (
            f"| Within `H+1` Block Capture | `{lag['paired_within_1_block']:,}` "
            f"({_fmt_bps_pct(lag['within_1_block_capture_share_bps'])}) |"
        ),
        (
            f"| Within `H+5` Blocks Capture | `{lag['paired_within_5_blocks']:,}` "
            f"({_fmt_bps_pct(lag['within_5_block_capture_share_bps'])}) |"
        ),
        f"| Lag Quantiles (`lag_blocks_stats`) | {lag_stats_text} |",
    ]

    if events:
        lines.extend(
            [
                "",
                "## 5. Sample Verified Rocket Pool Minipool Withdrawal Events",
                "",
                (
                    "| Block | W-Idx | Minipool | Amount (ETH) | Type | "
                    "Paired Block | Lag | Same-Tx Burn |"
                ),
                "| --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for row in events[:16]:
            if row["is_rewards_sweep"]:
                kind = "rewards_sweep"
            elif int(row["amount_wei"], 10) >= REWARDS_SWEEP_MAX_ETH_WEI:
                kind = "full_exit_ge_8eth"
            else:
                kind = "zero_wei"
            p_blk = (
                "-" if row["paired_deposit_block"] is None else f"`{row['paired_deposit_block']:,}`"
            )
            p_lag = "-" if row["lag_blocks"] is None else f"`+{row['lag_blocks']}`"
            burn_flag = "yes" if row["same_tx_burn_paired"] else "no"
            lines.append(
                f"| `{row['block_number']:,}` | `{row['withdrawal_index']}` | "
                f"`{row['minipool_address']}` | `{_fmt_wei_eth(row['amount_wei'])}` | "
                f"`{kind}` | {p_blk} | {p_lag} | `{burn_flag}` |"
            )

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Bounded read-only Ethereum Mainnet EIP-4895 Rocket Pool minipool withdrawal "
            "& causal EtherDeposited/TokensBurned capture probe."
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
        "--confirmations",
        type=int,
        default=DEFAULT_CONFIRMATIONS,
        help=(
            f"Confirmation depth below latest ({MIN_CONFIRMATIONS}..{MAX_CONFIRMATIONS}, "
            f"default {DEFAULT_CONFIRMATIONS})."
        ),
    )
    parser.add_argument(
        "--block-count",
        type=int,
        default=DEFAULT_BLOCK_COUNT,
        help=(
            f"Number of contiguous confirmed blocks to inspect "
            f"({MIN_BLOCK_COUNT}..{MAX_BLOCK_COUNT}, default {DEFAULT_BLOCK_COUNT})."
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
        "--max-lag-blocks",
        type=int,
        default=DEFAULT_MAX_LAG_BLOCKS,
        help=(
            f"Maximum withdrawal-to-EtherDeposited causal lag in blocks "
            f"({MIN_MAX_LAG_BLOCKS}..{MAX_MAX_LAG_BLOCKS}, default {DEFAULT_MAX_LAG_BLOCKS})."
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

        report = run_eip4895_withdrawal_probe(
            ledger_db=args.ledger_db,
            rpc_url=args.rpc_url,
            to_block=args.to_block,
            confirmations=args.confirmations,
            block_count=args.block_count,
            batch_size=args.batch_size,
            max_lag_blocks=args.max_lag_blocks,
            max_requests=args.max_requests,
            min_interval_ms=args.min_interval_ms,
            http_timeout_s=args.http_timeout_s,
            http_post=http_post,
            clock=clock,
            sleep_ms=sleep_ms,
        )
        markdown_text = (
            render_eip4895_withdrawal_probe_markdown(report)
            if args.markdown_out is not None
            else None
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
    ws = report["withdrawal_summary"]
    co = report["cooccurrence_summary"]
    lag = report["capture_lag_summary"]
    print(
        json.dumps(
            {
                "schema": report["schema"],
                "out": str(args.out),
                "markdown_out": None if args.markdown_out is None else str(args.markdown_out),
                "minipool_manager_address": prov["minipool_manager_address"],
                "from_block": prov["from_block"],
                "to_block": prov["to_block"],
                "block_count": prov["block_count"],
                "requests_used": prov["requests_used"],
                "total_eip4895_withdrawals": ws["total_eip4895_withdrawals"],
                "rp_rewards_sweep_count": ws["rp_rewards_sweep_count"],
                "rp_full_exit_ge_8eth_count": ws["rp_full_exit_ge_8eth_count"],
                "multi_sweep_blocks_ge_2": co["multi_sweep_blocks_ge_2"],
                "paired_rewards_sweeps": lag["paired_rewards_sweeps"],
                "same_tx_burn_paired_count": lag["same_tx_burn_paired_count"],
                "same_block_capture_share_bps": lag["same_block_capture_share_bps"],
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
