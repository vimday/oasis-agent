#!/usr/bin/env python3
"""Bounded read-only Ethereum Mainnet Rocket Pool active minipool Multicall3 scanner.

Scans active Rocket Pool minipools at a pinned confirmed Mainnet block via bounded
``Multicall3.aggregate3`` batches, dynamically resolving ``rocketMinipoolManager`` and
``rocketDepositPool`` via ``RocketStorage.getAddress(bytes32)``.

Empirically verified Mainnet domain invariants:
- Rocket Pool ``distributeBalance(true)`` distributes
  ``balance = address(this).balance - nodeRefundBalance`` and requires
  ``status == 2`` (Staking), ``finalised == False``, and ``0 < balance < 8 ether``.
- Many active minipools hold unclaimed ``nodeRefundBalance == eth_balance_wei``
  (yielding ``distributable_balance_wei == 0``), which are tracked in
  ``excluded_refund_only_count`` and never treated as distributable rewards.
- Every eligible rewards-only minipool queries ``calculateUserShare(distributable_balance_wei)``
  on-chain via ``Multicall3.aggregate3`` to obtain exact ``protocol_share_eth_wei``, validating
  ``0 <= protocol_share_eth_wei <= distributable_balance_wei``.

Security & authority invariants:
- Observation only: ZERO private keys, ZERO signing, ZERO broadcasts, ZERO paid RPC
  (``rpc_cost_usd_micros: 0``), never reads ``.env``.
- Every JSON-RPC call is reserved BEFORE I/O on an original SQLite ``RpcBudget`` ledger and never
  refunded; worst-case requests are checked before any network I/O.
- Single-shot stop (ZERO retries) on the first HTTP 429, non-200 HTTP status, JSON-RPC error,
  transport error, or malformed/invalid response.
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

from oasis_agent.fastpath.reth_minipool_scheduler import (
    MAX_MINIPOOL_GAS_COST,
    MIN_MINIPOOL_GAS_COST,
    DistributableMinipool,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc import reth_public
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget

SCAN_SCHEMA: Final[str] = "oasis.reth-active-minipool-scan.v1"
CHAIN_ID: Final[int] = 1
DEFAULT_RPC_URL: Final[str] = "https://ethereum-rpc.publicnode.com"
SOURCE_ALIAS: Final[str] = "publicnode"

# Canonical Ethereum Mainnet Rocket Pool & Multicall3 contracts.
ROCKET_STORAGE_ADDRESS: Final[str] = "0x1d8f8f00cfa6758d7be78336684788fb0ee0fa46"
RETH_TOKEN_ADDRESS: Final[str] = "0xae78736cd615f374d3085123a210448e74fc6393"
MULTICALL3_ADDRESS: Final[str] = "0xca11bde05977b3631167028862be2a173976ca11"
ZERO_ADDRESS: Final[str] = "0x0000000000000000000000000000000000000000"
ZERO_HASH32: Final[str] = "0x" + "0" * 64

# Dynamic RocketStorage keys (keccak256 of canonical storage key strings).
MINIPOOL_MANAGER_STORAGE_KEY: Final[str] = (
    "0x" + keccak(b"contract.addressrocketMinipoolManager").hex()
)
DEPOSIT_POOL_STORAGE_KEY: Final[str] = "0x" + keccak(b"contract.addressrocketDepositPool").hex()

# Verified ABI selectors computed dynamically via keccak256 (zero hardcoded typo risk).
SEL_GET_ADDRESS: Final[str] = "0x" + keccak(b"getAddress(bytes32)")[:4].hex()
SEL_AGGREGATE3: Final[str] = "0x" + keccak(b"aggregate3((address,bool,bytes)[])")[:4].hex()
SEL_GET_ETH_BALANCE: Final[str] = "0x" + keccak(b"getEthBalance(address)")[:4].hex()

SEL_GET_MINIPOOL_COUNT: Final[str] = "0x" + keccak(b"getMinipoolCount()")[:4].hex()
SEL_GET_STAKING_MINIPOOL_COUNT: Final[str] = "0x" + keccak(b"getStakingMinipoolCount()")[:4].hex()
SEL_GET_MINIPOOL_AT: Final[str] = "0x" + keccak(b"getMinipoolAt(uint256)")[:4].hex()

SEL_GET_TOTAL_COLLATERAL: Final[str] = "0x" + keccak(b"getTotalCollateral()")[:4].hex()
SEL_GET_EXCHANGE_RATE: Final[str] = "0x" + keccak(b"getExchangeRate()")[:4].hex()

SEL_GET_BALANCE: Final[str] = "0x" + keccak(b"getBalance()")[:4].hex()
SEL_GET_EXCESS_BALANCE: Final[str] = "0x" + keccak(b"getExcessBalance()")[:4].hex()

SEL_GET_STATUS: Final[str] = "0x" + keccak(b"getStatus()")[:4].hex()
SEL_GET_FINALISED: Final[str] = "0x" + keccak(b"getFinalised()")[:4].hex()
SEL_GET_NODE_REFUND_BALANCE: Final[str] = "0x" + keccak(b"getNodeRefundBalance()")[:4].hex()
SEL_GET_NODE_DEPOSIT_BALANCE: Final[str] = "0x" + keccak(b"getNodeDepositBalance()")[:4].hex()
SEL_GET_USER_DEPOSIT_BALANCE: Final[str] = "0x" + keccak(b"getUserDepositBalance()")[:4].hex()
SEL_GET_NODE_FEE: Final[str] = "0x" + keccak(b"getNodeFee()")[:4].hex()
SEL_CALCULATE_USER_SHARE: Final[str] = "0x" + keccak(b"calculateUserShare(uint256)")[:4].hex()

_SEL_GET_ADDRESS_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_ADDRESS[2:])
_SEL_GET_ETH_BALANCE_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_ETH_BALANCE[2:])
_SEL_GET_MINIPOOL_COUNT_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_MINIPOOL_COUNT[2:])
_SEL_GET_STAKING_MINIPOOL_COUNT_BYTES: Final[bytes] = bytes.fromhex(
    SEL_GET_STAKING_MINIPOOL_COUNT[2:]
)
_SEL_GET_MINIPOOL_AT_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_MINIPOOL_AT[2:])
_SEL_GET_TOTAL_COLLATERAL_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_TOTAL_COLLATERAL[2:])
_SEL_GET_EXCHANGE_RATE_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_EXCHANGE_RATE[2:])
_SEL_GET_BALANCE_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_BALANCE[2:])
_SEL_GET_EXCESS_BALANCE_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_EXCESS_BALANCE[2:])
_SEL_GET_STATUS_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_STATUS[2:])
_SEL_GET_FINALISED_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_FINALISED[2:])
_SEL_GET_NODE_REFUND_BALANCE_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_NODE_REFUND_BALANCE[2:])
_SEL_GET_NODE_DEPOSIT_BALANCE_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_NODE_DEPOSIT_BALANCE[2:])
_SEL_GET_USER_DEPOSIT_BALANCE_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_USER_DEPOSIT_BALANCE[2:])
_SEL_GET_NODE_FEE_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_NODE_FEE[2:])
_SEL_CALCULATE_USER_SHARE_BYTES: Final[bytes] = bytes.fromhex(SEL_CALCULATE_USER_SHARE[2:])

WAD: Final[int] = 10**18
BPS_SCALE: Final[int] = 10_000
BREAKEVEN_SPREAD_BPS: Final[int] = 100
MINIPOOL_STATUS_STAKING: Final[int] = 2
REWARDS_ONLY_MAX_ETH_WEI: Final[int] = 8 * 10**18

# Wave 44 Osaka Mainnet block 26,742,094 empirical minipool distributeBalance(true) gas curve.
EMPIRICAL_FIRST_MINIPOOL_GAS: Final[int] = 51_481
EMPIRICAL_ADDITIONAL_MINIPOOL_GAS: Final[int] = 44_932

SCAN_MODES: Final[frozenset[str]] = frozenset({"latest", "strided"})

DEFAULT_CONFIRMATIONS: Final[int] = 12
MIN_CONFIRMATIONS: Final[int] = 0
MAX_CONFIRMATIONS: Final[int] = 100

DEFAULT_SAMPLE_COUNT: Final[int] = 128
MIN_SAMPLE_COUNT: Final[int] = 1
MAX_SAMPLE_COUNT: Final[int] = 512

DEFAULT_STRIDE: Final[int] = 1
MIN_STRIDE: Final[int] = 1
MAX_STRIDE: Final[int] = 1_000_000

DEFAULT_BATCH_SIZE: Final[int] = 64
MIN_BATCH_SIZE: Final[int] = 1
MAX_BATCH_SIZE: Final[int] = 128

DEFAULT_MAX_REQUESTS: Final[int] = 60
MIN_MAX_REQUESTS: Final[int] = 10
MAX_MAX_REQUESTS: Final[int] = 500

DEFAULT_MIN_INTERVAL_MS: Final[int] = 150
MAX_MIN_INTERVAL_MS: Final[int] = 60_000

DEFAULT_HTTP_TIMEOUT_S: Final[int] = 30
MIN_HTTP_TIMEOUT_S: Final[int] = 1
MAX_HTTP_TIMEOUT_S: Final[int] = 300

MAX_RESPONSE_BYTES: Final[int] = 32 * 1024 * 1024
MAX_TOP_CANDIDATES: Final[int] = 32
_METADATA_CALLS_PER_MINIPOOL: Final[int] = 7
_RESOLVE_CONTRACT_CALLS: Final[int] = 2
_NETWORK_STATE_CALLS: Final[int] = 6

ALLOWED_METHODS: Final[frozenset[str]] = frozenset(
    {
        "eth_chainId",
        "eth_getBlockByNumber",
        "eth_call",
    }
)

_QTY_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{1,64}$")
_WORD32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{64}$")
_HEX_BYTES_RE: Final[re.Pattern[str]] = re.compile(r"^0x(?:[0-9a-fA-F]{2})*$")
_LOWER_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{40}$")
_LOWER_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_POS_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^[1-9][0-9]*$")

_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "provenance",
        "network_state",
        "scan_summary",
        "top_candidates",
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
        "reth_address",
        "multicall3_address",
        "block_number",
        "block_hash",
        "block_timestamp",
        "base_fee_per_gas_wei",
        "scan_mode",
        "sample_count_requested",
        "requests_used",
        "rpc_cost_usd_micros",
        "evidence_count",
        "evidence_digest_sha256",
    }
)
_NETWORK_STATE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "total_minipools_on_chain",
        "staking_minipools_on_chain",
        "deposit_pool_balance_wei",
        "deposit_pool_excess_balance_wei",
        "reth_total_collateral_wei",
        "exchange_rate_wad",
        "existing_max_burnable_reth_wei",
    }
)
_SCAN_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "minipools_sampled",
        "multicall_failures",
        "staking_sampled",
        "non_finalised_staking_sampled",
        "with_nonzero_eth_balance",
        "excluded_refund_only_count",
        "excluded_above_8eth_count",
        "eligible_rewards_only_count",
        "total_distributable_eth_wei",
        "total_protocol_share_eth_wei",
        "top_1_protocol_share_eth_wei",
        "top_2_protocol_share_eth_wei",
        "top_8_protocol_share_eth_wei",
        "top_8_max_additional_burnable_reth_wei",
        "empirical_first_minipool_gas",
        "empirical_additional_minipool_gas",
        "min_protocol_share_to_cover_1st_mp_gas_at_100bps_wei",
        "candidates_above_1st_mp_gas_breakeven_100bps",
    }
)
_CANDIDATE_ROW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "index",
        "address",
        "eth_balance_wei",
        "node_refund_balance_wei",
        "distributable_balance_wei",
        "protocol_share_eth_wei",
        "node_deposit_wei",
        "user_deposit_wei",
        "node_fee_wad",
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


class ScanFault(RuntimeError):
    """Single-shot stop fault for the read-only active minipool scanner."""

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
        dir=parent, prefix=".tmp-minipool-scan-", suffix=suffix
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
# Pure-integer scalar, hex, ABI, and Multicall3 helpers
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


def encode_get_address_calldata(storage_key_hex: str) -> bytes:
    """Encode ``RocketStorage.getAddress(bytes32)`` subcall calldata."""
    if not _is_lower_hash32(storage_key_hex):
        raise ValueError("storage_key_hex must be a lowercase 32-byte hex string")
    return _SEL_GET_ADDRESS_BYTES + bytes.fromhex(storage_key_hex[2:])


def encode_get_minipool_at_calldata(index: int) -> bytes:
    """Encode ``RocketMinipoolManager.getMinipoolAt(uint256)`` subcall calldata."""
    if not _is_nonneg_int(index) or index >= (1 << 256):
        raise ValueError("minipool index must be a uint256")
    return _SEL_GET_MINIPOOL_AT_BYTES + index.to_bytes(32, "big")


def encode_get_eth_balance_calldata(address: str) -> bytes:
    """Encode ``Multicall3.getEthBalance(address)`` subcall calldata."""
    if not _is_lower_addr(address):
        raise ValueError("address must be a lowercase 20-byte hex address")
    return _SEL_GET_ETH_BALANCE_BYTES + (b"\x00" * 12) + bytes.fromhex(address[2:])


def encode_calculate_user_share_calldata(balance_wei: int) -> bytes:
    """Encode ``RocketMinipoolDelegate.calculateUserShare(uint256)`` subcall calldata."""
    if not _is_nonneg_int(balance_wei) or balance_wei >= (1 << 256):
        raise ValueError("balance_wei must be a uint256")
    return _SEL_CALCULATE_USER_SHARE_BYTES + balance_wei.to_bytes(32, "big")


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


def decode_word_uint256(data: bytes, label: str) -> int:
    """Decode one 32-byte big-endian ABI uint256 word."""
    if len(data) != 32:
        raise MalformedResponse(f"{label} must return 32 bytes, got {len(data)}")
    return int.from_bytes(data, "big")


def decode_word_bool(data: bytes, label: str) -> bool:
    """Decode one 32-byte ABI bool word; reject values other than 0 or 1."""
    if len(data) != 32:
        raise MalformedResponse(f"{label} must return 32 bytes, got {len(data)}")
    if data[:31] != b"\x00" * 31 or data[31] not in (0, 1):
        raise MalformedResponse(f"{label} returned non-canonical ABI bool word")
    return data[31] == 1


def decode_word_address(data: bytes, label: str) -> str:
    """Decode one 32-byte ABI address word; reject nonzero high 12 padding bytes."""
    if len(data) != 32:
        raise MalformedResponse(f"{label} must return 32 bytes, got {len(data)}")
    if data[:12] != b"\x00" * 12:
        raise MalformedResponse(f"{label} ABI address has nonzero upper 12 bytes")
    return "0x" + data[12:].hex()


def compute_max_burnable_reth_wei(eth_collateral_wei: int, exchange_rate_wad: int) -> int:
    """Return exact integer floor ``(eth_collateral_wei * 10**18) // exchange_rate_wad``."""
    if not _is_nonneg_int(eth_collateral_wei) or not _is_pos_int(exchange_rate_wad):
        raise ValueError("collateral must be >= 0 and exchange_rate_wad must be >= 1")
    return (eth_collateral_wei * WAD) // exchange_rate_wad


def compute_1st_mp_gas_breakeven_100bps_wei(base_fee_per_gas_wei: int) -> int:
    """Return exact minimum protocol share wei to cover 1st-minipool gas at 100 bps spread."""
    if not _is_nonneg_int(base_fee_per_gas_wei):
        raise ValueError("base_fee_per_gas_wei must be a non-negative integer")
    return EMPIRICAL_FIRST_MINIPOOL_GAS * base_fee_per_gas_wei * (BPS_SCALE // BREAKEVEN_SPREAD_BPS)


def _ceil_div(numerator: int, denominator: int) -> int:
    if numerator <= 0:
        return 0
    return (numerator + denominator - 1) // denominator


def worst_case_scan_requests(
    *,
    sample_count: int,
    batch_size: int,
    confirmations: int,
    to_block: int | None = None,
) -> int:
    """Return exact worst-case JSON-RPC call count for a complete active minipool scan."""
    block_calls = 1 if (to_block is None and confirmations == 0) else 2
    resolve_chunks = _ceil_div(_RESOLVE_CONTRACT_CALLS, batch_size)
    state_chunks = _ceil_div(_NETWORK_STATE_CALLS, batch_size)
    addr_chunks = _ceil_div(sample_count, batch_size)
    meta_chunks = _ceil_div(sample_count * _METADATA_CALLS_PER_MINIPOOL, batch_size)
    share_chunks = _ceil_div(sample_count, batch_size)
    return (
        1 + block_calls + resolve_chunks + state_chunks + addr_chunks + meta_chunks + share_chunks
    )


def select_minipool_indices(
    total_minipools_on_chain: int,
    *,
    scan_mode: str,
    sample_count: int,
    start_index: int | None = None,
    stride: int = DEFAULT_STRIDE,
) -> list[int]:
    """Deterministically select distinct ascending minipool registry indices to sample."""
    if not _is_nonneg_int(total_minipools_on_chain):
        raise ValueError("total_minipools_on_chain must be a non-negative integer")
    if scan_mode not in SCAN_MODES:
        raise ValueError(f"scan_mode must be one of {sorted(SCAN_MODES)}")
    if not (type(sample_count) is int and MIN_SAMPLE_COUNT <= sample_count <= MAX_SAMPLE_COUNT):
        raise ValueError(f"sample_count must be in {MIN_SAMPLE_COUNT}..{MAX_SAMPLE_COUNT}")
    if not (type(stride) is int and MIN_STRIDE <= stride <= MAX_STRIDE):
        raise ValueError(f"stride must be in {MIN_STRIDE}..{MAX_STRIDE}")
    if start_index is not None and not _is_nonneg_int(start_index):
        raise ValueError("start_index must be a non-negative integer")

    if total_minipools_on_chain == 0:
        return []

    if start_index is not None:
        if start_index >= total_minipools_on_chain:
            raise ValueError(
                f"start_index ({start_index}) >= total_minipools_on_chain "
                f"({total_minipools_on_chain})"
            )
        return [
            idx
            for i in range(sample_count)
            if (idx := start_index + i * stride) < total_minipools_on_chain
        ]

    if scan_mode == "latest":
        selected: list[int] = []
        cursor = total_minipools_on_chain - 1
        while cursor >= 0 and len(selected) < sample_count:
            selected.append(cursor)
            cursor -= stride
        selected.reverse()
        return selected

    # strided mode without explicit start_index: span the registry uniformly when stride == 1.
    effective_stride = max(1, total_minipools_on_chain // sample_count) if stride == 1 else stride
    return [
        idx for i in range(sample_count) if (idx := i * effective_stride) < total_minipools_on_chain
    ]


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


class _ScanRpc:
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
            raise ScanFault(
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
            raise ScanFault(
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
            raise ScanFault(
                stage,
                "TransportError",
                type(transport_error).__name__,
                requests_used=self.count,
                evidence=self.evidence,
            )
        if status == 429:
            raise ScanFault(
                stage,
                "RateLimited",
                "HTTP 429",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if status != 200:
            raise ScanFault(
                stage,
                "HttpStatus",
                f"HTTP {status}",
                requests_used=self.count,
                evidence=self.evidence,
            )

        try:
            envelope = strict_json_loads(raw)
        except MalformedResponse as exc:
            raise ScanFault(
                stage,
                "MalformedResponse",
                str(exc),
                requests_used=self.count,
                evidence=self.evidence,
            ) from exc

        if not isinstance(envelope, dict) or envelope.get("jsonrpc") != "2.0":
            raise ScanFault(
                stage,
                "MalformedResponse",
                "not a JSON-RPC 2.0 object",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if envelope.get("id") != call_id:
            raise ScanFault(
                stage,
                "MalformedResponse",
                "JSON-RPC id mismatch",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if "error" in envelope:
            err = envelope["error"]
            code = err.get("code") if isinstance(err, dict) else None
            raise ScanFault(
                stage,
                "JsonRpcError",
                f"code {code!r}",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if "result" not in envelope:
            raise ScanFault(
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
                raise ScanFault(
                    stage,
                    "MalformedResponse",
                    str(exc),
                    requests_used=self.count,
                    evidence=self.evidence,
                ) from exc
            results.extend(decoded)
        return results


def _parse_block_header(
    raw: object, *, expected_number: int | None = None
) -> tuple[int, str, int, int]:
    if not isinstance(raw, dict):
        raise MalformedResponse("block header must be an object")
    number = _parse_hex_qty(raw.get("number"), "block.number")
    block_hash = _parse_hash32(raw.get("hash"), "block.hash")
    timestamp = _parse_hex_qty(raw.get("timestamp"), "block.timestamp")
    base_fee_wei = _parse_hex_qty(raw.get("baseFeePerGas"), "block.baseFeePerGas")
    if block_hash == ZERO_HASH32:
        raise MalformedResponse("block.hash must not be zero")
    if timestamp < 1:
        raise MalformedResponse("block.timestamp must be >= 1")
    if expected_number is not None and number != expected_number:
        raise MalformedResponse(f"block.number {number} != expected {expected_number}")
    return number, block_hash, timestamp, base_fee_wei


def _validate_scan_params(
    *,
    rpc_url: str,
    to_block: int | None,
    confirmations: int,
    sample_count: int,
    scan_mode: str,
    start_index: int | None,
    stride: int,
    batch_size: int,
    max_requests: int,
    min_interval_ms: int,
    http_timeout_s: int,
) -> str:
    redacted_url = redact_rpc_url(rpc_url)
    if scan_mode not in SCAN_MODES:
        raise ValueError(f"scan_mode must be one of {sorted(SCAN_MODES)}")
    if to_block is not None and not _is_nonneg_int(to_block):
        raise ValueError("to_block must be a non-negative integer")
    if start_index is not None and not _is_nonneg_int(start_index):
        raise ValueError("start_index must be a non-negative integer")
    checks: tuple[tuple[str, object, int, int], ...] = (
        ("confirmations", confirmations, MIN_CONFIRMATIONS, MAX_CONFIRMATIONS),
        ("sample_count", sample_count, MIN_SAMPLE_COUNT, MAX_SAMPLE_COUNT),
        ("stride", stride, MIN_STRIDE, MAX_STRIDE),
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


def seal_scan_report(body: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` over all fields except ``report_sha256``."""
    stripped = {k: v for k, v in body.items() if k != "report_sha256"}
    if _contains_float(stripped):
        raise ValueError("cannot seal report containing floats")
    digest = sha256_hex(canonical_json(stripped))
    return {**stripped, "report_sha256": digest}


def run_active_minipool_scan(
    *,
    ledger_db: Path,
    rpc_url: str = DEFAULT_RPC_URL,
    to_block: int | None = None,
    confirmations: int = DEFAULT_CONFIRMATIONS,
    sample_count: int = DEFAULT_SAMPLE_COUNT,
    scan_mode: str = "latest",
    start_index: int | None = None,
    stride: int = DEFAULT_STRIDE,
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    min_interval_ms: int = DEFAULT_MIN_INTERVAL_MS,
    http_timeout_s: int = DEFAULT_HTTP_TIMEOUT_S,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep_ms: Callable[[int], None] = _sleep_ms,
) -> dict[str, Any]:
    """Execute the bounded read-only Mainnet active minipool scan and return sealed JSON."""
    redacted_url = _validate_scan_params(
        rpc_url=rpc_url,
        to_block=to_block,
        confirmations=confirmations,
        sample_count=sample_count,
        scan_mode=scan_mode,
        start_index=start_index,
        stride=stride,
        batch_size=batch_size,
        max_requests=max_requests,
        min_interval_ms=min_interval_ms,
        http_timeout_s=http_timeout_s,
    )
    needed = worst_case_scan_requests(
        sample_count=sample_count,
        batch_size=batch_size,
        confirmations=confirmations,
        to_block=to_block,
    )
    if max_requests < needed:
        raise ScanFault(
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

    rpc = _ScanRpc(ledger_db, rpc_url, policy, active_post, clock, sleep_ms)
    remaining = rpc.remaining_on_ledger()
    if remaining < needed:
        if owned_client is not None:
            owned_client.close()
        raise ScanFault(
            "preflight",
            "BudgetRefused",
            f"remaining ledger quota ({remaining}) below worst-case required ({needed})",
            requests_used=0,
            evidence=(),
        )

    try:
        # 1. Verify eth_chainId == 1 and pin confirmed block header.
        raw_chain_id = rpc.call("chain_id", "eth_chainId", [])
        try:
            chain_id = _parse_hex_qty(raw_chain_id, "eth_chainId")
        except MalformedResponse as exc:
            raise ScanFault(
                "chain_id",
                "MalformedResponse",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc
        if chain_id != CHAIN_ID:
            raise ScanFault(
                "chain_id",
                "ChainIdMismatch",
                f"expected chain_id {CHAIN_ID}, got {chain_id}",
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )

        raw_latest = rpc.call("latest_block", "eth_getBlockByNumber", ["latest", False])
        try:
            head_number, head_hash, head_timestamp, head_base_fee = _parse_block_header(raw_latest)
        except MalformedResponse as exc:
            raise ScanFault(
                "latest_block",
                "MalformedResponse",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc

        confirmed_ceiling = head_number - confirmations
        if confirmed_ceiling < 0:
            raise ScanFault(
                "confirmed_block",
                "WindowAheadOfHead",
                f"head {head_number} below confirmations {confirmations}",
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )
        pinned_block = confirmed_ceiling if to_block is None else to_block
        if pinned_block > confirmed_ceiling:
            raise ScanFault(
                "confirmed_block",
                "UnconfirmedBlock",
                f"requested to_block {pinned_block} exceeds confirmed ceiling {confirmed_ceiling}",
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )
        if pinned_block == head_number:
            block_hash = head_hash
            block_timestamp = head_timestamp
            base_fee_wei = head_base_fee
        else:
            raw_pinned = rpc.call(
                "confirmed_block", "eth_getBlockByNumber", [hex(pinned_block), False]
            )
            try:
                _, block_hash, block_timestamp, base_fee_wei = _parse_block_header(
                    raw_pinned, expected_number=pinned_block
                )
            except MalformedResponse as exc:
                raise ScanFault(
                    "confirmed_block",
                    "MalformedResponse",
                    str(exc),
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                ) from exc

        pinned_tag = hex(pinned_block)

        # 2. Dynamically resolve RocketMinipoolManager & RocketDepositPool via RocketStorage.
        resolve_res = rpc.multicall3_chunked(
            "resolve_contracts",
            [
                (
                    ROCKET_STORAGE_ADDRESS,
                    False,
                    encode_get_address_calldata(MINIPOOL_MANAGER_STORAGE_KEY),
                ),
                (
                    ROCKET_STORAGE_ADDRESS,
                    False,
                    encode_get_address_calldata(DEPOSIT_POOL_STORAGE_KEY),
                ),
            ],
            pinned_tag=pinned_tag,
            batch_size=batch_size,
        )
        try:
            if not resolve_res[0][0] or not resolve_res[1][0]:
                raise MalformedResponse("RocketStorage.getAddress subcall failed")
            minipool_manager_address = decode_word_address(
                resolve_res[0][1], "RocketStorage.getAddress(rocketMinipoolManager)"
            )
            deposit_pool_address = decode_word_address(
                resolve_res[1][1], "RocketStorage.getAddress(rocketDepositPool)"
            )
        except MalformedResponse as exc:
            raise ScanFault(
                "resolve_contracts",
                "MalformedResponse",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc
        if minipool_manager_address == ZERO_ADDRESS:
            raise ScanFault(
                "resolve_contracts",
                "ZeroContractAddress",
                "RocketStorage.getAddress resolved zero address for rocketMinipoolManager",
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )
        if deposit_pool_address == ZERO_ADDRESS:
            raise ScanFault(
                "resolve_contracts",
                "ZeroContractAddress",
                "RocketStorage.getAddress resolved zero address for rocketDepositPool",
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )

        # 3. Query global network state via Multicall3 at pinned_block.
        state_res = rpc.multicall3_chunked(
            "network_state",
            [
                (minipool_manager_address, False, _SEL_GET_MINIPOOL_COUNT_BYTES),
                (minipool_manager_address, False, _SEL_GET_STAKING_MINIPOOL_COUNT_BYTES),
                (deposit_pool_address, False, _SEL_GET_BALANCE_BYTES),
                (deposit_pool_address, False, _SEL_GET_EXCESS_BALANCE_BYTES),
                (RETH_TOKEN_ADDRESS, False, _SEL_GET_TOTAL_COLLATERAL_BYTES),
                (RETH_TOKEN_ADDRESS, False, _SEL_GET_EXCHANGE_RATE_BYTES),
            ],
            pinned_tag=pinned_tag,
            batch_size=batch_size,
        )
        try:
            if not all(ok for ok, _ in state_res):
                raise MalformedResponse("network_state subcall failed")
            total_minipools = decode_word_uint256(
                state_res[0][1], "RocketMinipoolManager.getMinipoolCount"
            )
            staking_minipools = decode_word_uint256(
                state_res[1][1], "RocketMinipoolManager.getStakingMinipoolCount"
            )
            dp_balance_wei = decode_word_uint256(state_res[2][1], "RocketDepositPool.getBalance")
            dp_excess_wei = decode_word_uint256(
                state_res[3][1], "RocketDepositPool.getExcessBalance"
            )
            reth_collateral_wei = decode_word_uint256(
                state_res[4][1], "RocketTokenRETH.getTotalCollateral"
            )
            exchange_rate_wad = decode_word_uint256(
                state_res[5][1], "RocketTokenRETH.getExchangeRate"
            )
            if staking_minipools > total_minipools:
                raise MalformedResponse(
                    f"staking_minipools ({staking_minipools}) > total_minipools ({total_minipools})"
                )
            if exchange_rate_wad == 0:
                raise MalformedResponse("RocketTokenRETH.getExchangeRate returned zero")
        except MalformedResponse as exc:
            raise ScanFault(
                "network_state",
                "MalformedResponse",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc

        existing_max_burnable_reth_wei = compute_max_burnable_reth_wei(
            reth_collateral_wei, exchange_rate_wad
        )

        # 4. Select minipool indices and resolve their addresses in bounded Multicall3 chunks.
        try:
            indices = select_minipool_indices(
                total_minipools,
                scan_mode=scan_mode,
                sample_count=sample_count,
                start_index=start_index,
                stride=stride,
            )
        except ValueError as exc:
            raise ScanFault(
                "index_selection",
                "InvalidIndexRange",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc

        sampled_pairs: list[tuple[int, str]] = []
        if indices:
            addr_calls = [
                (minipool_manager_address, False, encode_get_minipool_at_calldata(idx))
                for idx in indices
            ]
            addr_res = rpc.multicall3_chunked(
                "minipool_addresses",
                addr_calls,
                pinned_tag=pinned_tag,
                batch_size=batch_size,
            )
            seen_addrs: set[str] = set()
            try:
                for idx, (ok, data) in zip(indices, addr_res, strict=True):
                    if not ok:
                        raise MalformedResponse(f"getMinipoolAt({idx}) reverted")
                    mp_addr = decode_word_address(data, f"getMinipoolAt({idx})")
                    if mp_addr == ZERO_ADDRESS:
                        raise MalformedResponse(f"getMinipoolAt({idx}) returned zero address")
                    if mp_addr in seen_addrs:
                        raise MalformedResponse(
                            f"duplicate minipool address {mp_addr} at index {idx}"
                        )
                    seen_addrs.add(mp_addr)
                    sampled_pairs.append((idx, mp_addr))
            except MalformedResponse as exc:
                raise ScanFault(
                    "minipool_addresses",
                    "MalformedResponse",
                    str(exc),
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                ) from exc

        # 5. Fetch 7 metadata words per minipool via bounded Multicall3 chunks (allowFailure=True).
        multicall_failures = 0
        staking_sampled = 0
        non_finalised_staking_sampled = 0
        with_nonzero_eth_balance = 0
        excluded_refund_only_count = 0
        excluded_above_8eth_count = 0
        eligible_prelim: list[dict[str, Any]] = []

        if sampled_pairs:
            meta_calls: list[tuple[str, bool, bytes]] = []
            for _, mp_addr in sampled_pairs:
                meta_calls.extend(
                    (
                        (MULTICALL3_ADDRESS, True, encode_get_eth_balance_calldata(mp_addr)),
                        (mp_addr, True, _SEL_GET_STATUS_BYTES),
                        (mp_addr, True, _SEL_GET_FINALISED_BYTES),
                        (mp_addr, True, _SEL_GET_NODE_REFUND_BALANCE_BYTES),
                        (mp_addr, True, _SEL_GET_NODE_DEPOSIT_BALANCE_BYTES),
                        (mp_addr, True, _SEL_GET_USER_DEPOSIT_BALANCE_BYTES),
                        (mp_addr, True, _SEL_GET_NODE_FEE_BYTES),
                    )
                )
            meta_res = rpc.multicall3_chunked(
                "minipool_metadata",
                meta_calls,
                pinned_tag=pinned_tag,
                batch_size=batch_size,
            )
            try:
                for pos, (mp_idx, mp_addr) in enumerate(sampled_pairs):
                    base = pos * _METADATA_CALLS_PER_MINIPOOL
                    chunk = meta_res[base : base + _METADATA_CALLS_PER_MINIPOOL]
                    if any((not ok) or len(ret) == 0 for ok, ret in chunk):
                        multicall_failures += 1
                        continue
                    eth_balance_wei = decode_word_uint256(chunk[0][1], f"{mp_addr}.getEthBalance")
                    status = decode_word_uint256(chunk[1][1], f"{mp_addr}.getStatus")
                    finalised = decode_word_bool(chunk[2][1], f"{mp_addr}.getFinalised")
                    node_refund_wei = decode_word_uint256(
                        chunk[3][1], f"{mp_addr}.getNodeRefundBalance"
                    )
                    node_deposit_wei = decode_word_uint256(
                        chunk[4][1], f"{mp_addr}.getNodeDepositBalance"
                    )
                    user_deposit_wei = decode_word_uint256(
                        chunk[5][1], f"{mp_addr}.getUserDepositBalance"
                    )
                    node_fee_wad = decode_word_uint256(chunk[6][1], f"{mp_addr}.getNodeFee")

                    if status != MINIPOOL_STATUS_STAKING:
                        continue
                    staking_sampled += 1
                    if finalised:
                        continue
                    non_finalised_staking_sampled += 1
                    if eth_balance_wei == 0:
                        continue
                    with_nonzero_eth_balance += 1

                    distributable_wei = (
                        eth_balance_wei - node_refund_wei
                        if eth_balance_wei > node_refund_wei
                        else 0
                    )
                    if distributable_wei == 0:
                        excluded_refund_only_count += 1
                        continue
                    if distributable_wei >= REWARDS_ONLY_MAX_ETH_WEI:
                        excluded_above_8eth_count += 1
                        continue
                    eligible_prelim.append(
                        {
                            "index": mp_idx,
                            "address": mp_addr,
                            "eth_balance_wei": eth_balance_wei,
                            "node_refund_balance_wei": node_refund_wei,
                            "distributable_balance_wei": distributable_wei,
                            "node_deposit_wei": node_deposit_wei,
                            "user_deposit_wei": user_deposit_wei,
                            "node_fee_wad": node_fee_wad,
                        }
                    )
            except MalformedResponse as exc:
                raise ScanFault(
                    "minipool_metadata",
                    "MalformedResponse",
                    str(exc),
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                ) from exc

        # 6. Query exact on-chain calculateUserShare(distributable_balance_wei) for all eligible.
        ranked_candidates: list[dict[str, Any]] = []
        if eligible_prelim:
            share_calls = [
                (
                    item["address"],
                    False,
                    encode_calculate_user_share_calldata(item["distributable_balance_wei"]),
                )
                for item in eligible_prelim
            ]
            share_res = rpc.multicall3_chunked(
                "user_shares",
                share_calls,
                pinned_tag=pinned_tag,
                batch_size=batch_size,
            )
            try:
                for item, (ok, ret) in zip(eligible_prelim, share_res, strict=True):
                    if not ok:
                        raise MalformedResponse(f"{item['address']}.calculateUserShare reverted")
                    protocol_share_wei = decode_word_uint256(
                        ret, f"{item['address']}.calculateUserShare"
                    )
                    if protocol_share_wei > item["distributable_balance_wei"]:
                        raise MalformedResponse(
                            f"{item['address']}.calculateUserShare ({protocol_share_wei}) "
                            f"exceeds distributable_balance_wei "
                            f"({item['distributable_balance_wei']})"
                        )
                    ranked_candidates.append(
                        {
                            **item,
                            "protocol_share_eth_wei": protocol_share_wei,
                        }
                    )
            except MalformedResponse as exc:
                raise ScanFault(
                    "user_shares",
                    "MalformedResponse",
                    str(exc),
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                ) from exc
    finally:
        if owned_client is not None:
            owned_client.close()

    # 7. Deterministic ranking & pure-integer aggregate computation.
    ranked_candidates.sort(key=lambda row: (-row["protocol_share_eth_wei"], row["address"]))

    eligible_rewards_only_count = len(ranked_candidates)
    total_distributable_eth_wei = sum(row["distributable_balance_wei"] for row in ranked_candidates)
    total_protocol_share_eth_wei = sum(row["protocol_share_eth_wei"] for row in ranked_candidates)
    top_1_proto = sum(row["protocol_share_eth_wei"] for row in ranked_candidates[:1])
    top_2_proto = sum(row["protocol_share_eth_wei"] for row in ranked_candidates[:2])
    top_8_proto = sum(row["protocol_share_eth_wei"] for row in ranked_candidates[:8])
    top_8_max_additional_burnable_reth_wei = compute_max_burnable_reth_wei(
        top_8_proto, exchange_rate_wad
    )
    min_share_100bps_wei = compute_1st_mp_gas_breakeven_100bps_wei(base_fee_wei)
    candidates_above_breakeven = sum(
        1
        for row in ranked_candidates
        if row["protocol_share_eth_wei"] > 0
        and row["protocol_share_eth_wei"] >= min_share_100bps_wei
    )

    top_candidates: list[dict[str, Any]] = [
        {
            "index": row["index"],
            "address": row["address"],
            "eth_balance_wei": str(row["eth_balance_wei"]),
            "node_refund_balance_wei": str(row["node_refund_balance_wei"]),
            "distributable_balance_wei": str(row["distributable_balance_wei"]),
            "protocol_share_eth_wei": str(row["protocol_share_eth_wei"]),
            "node_deposit_wei": str(row["node_deposit_wei"]),
            "user_deposit_wei": str(row["user_deposit_wei"]),
            "node_fee_wad": str(row["node_fee_wad"]),
        }
        for row in ranked_candidates[:MAX_TOP_CANDIDATES]
    ]

    evidence_list = list(rpc.evidence)
    evidence_digest = sha256_hex(canonical_json(evidence_list))
    provenance: dict[str, Any] = {
        "chain_id": CHAIN_ID,
        "rpc_url_redacted": redacted_url,
        "rocket_storage_address": ROCKET_STORAGE_ADDRESS,
        "minipool_manager_address": minipool_manager_address,
        "deposit_pool_address": deposit_pool_address,
        "reth_address": RETH_TOKEN_ADDRESS,
        "multicall3_address": MULTICALL3_ADDRESS,
        "block_number": pinned_block,
        "block_hash": block_hash,
        "block_timestamp": block_timestamp,
        "base_fee_per_gas_wei": str(base_fee_wei),
        "scan_mode": scan_mode,
        "sample_count_requested": sample_count,
        "requests_used": rpc.count,
        "rpc_cost_usd_micros": 0,
        "evidence_count": len(evidence_list),
        "evidence_digest_sha256": evidence_digest,
    }
    network_state: dict[str, Any] = {
        "total_minipools_on_chain": total_minipools,
        "staking_minipools_on_chain": staking_minipools,
        "deposit_pool_balance_wei": str(dp_balance_wei),
        "deposit_pool_excess_balance_wei": str(dp_excess_wei),
        "reth_total_collateral_wei": str(reth_collateral_wei),
        "exchange_rate_wad": str(exchange_rate_wad),
        "existing_max_burnable_reth_wei": str(existing_max_burnable_reth_wei),
    }
    scan_summary: dict[str, Any] = {
        "minipools_sampled": len(sampled_pairs),
        "multicall_failures": multicall_failures,
        "staking_sampled": staking_sampled,
        "non_finalised_staking_sampled": non_finalised_staking_sampled,
        "with_nonzero_eth_balance": with_nonzero_eth_balance,
        "excluded_refund_only_count": excluded_refund_only_count,
        "excluded_above_8eth_count": excluded_above_8eth_count,
        "eligible_rewards_only_count": eligible_rewards_only_count,
        "total_distributable_eth_wei": str(total_distributable_eth_wei),
        "total_protocol_share_eth_wei": str(total_protocol_share_eth_wei),
        "top_1_protocol_share_eth_wei": str(top_1_proto),
        "top_2_protocol_share_eth_wei": str(top_2_proto),
        "top_8_protocol_share_eth_wei": str(top_8_proto),
        "top_8_max_additional_burnable_reth_wei": str(top_8_max_additional_burnable_reth_wei),
        "empirical_first_minipool_gas": EMPIRICAL_FIRST_MINIPOOL_GAS,
        "empirical_additional_minipool_gas": EMPIRICAL_ADDITIONAL_MINIPOOL_GAS,
        "min_protocol_share_to_cover_1st_mp_gas_at_100bps_wei": str(min_share_100bps_wei),
        "candidates_above_1st_mp_gas_breakeven_100bps": candidates_above_breakeven,
    }

    report = seal_scan_report(
        {
            "schema": SCAN_SCHEMA,
            "provenance": provenance,
            "network_state": network_state,
            "scan_summary": scan_summary,
            "top_candidates": top_candidates,
            "evidence": evidence_list,
            **_authority_flags(),
        }
    )
    if not verify_active_minipool_scan_report(report):
        raise ValueError("internal self-verification failed on freshly built active minipool scan")
    return report


# ---------------------------------------------------------------------------
# Fail-closed verifier & scheduler extractor
# ---------------------------------------------------------------------------


def _verify_provenance(prov: object, evidence: object) -> tuple[int, int] | None:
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
    if (
        not _is_lower_addr(mm_addr)
        or mm_addr == ZERO_ADDRESS
        or not _is_lower_addr(dp_addr)
        or dp_addr == ZERO_ADDRESS
    ):
        return None
    if prov["reth_address"] != RETH_TOKEN_ADDRESS:
        return None
    if prov["multicall3_address"] != MULTICALL3_ADDRESS:
        return None

    block_number = prov["block_number"]
    block_hash = prov["block_hash"]
    block_ts = prov["block_timestamp"]
    base_fee_str = prov["base_fee_per_gas_wei"]
    scan_mode = prov["scan_mode"]
    sample_req = prov["sample_count_requested"]
    requests_used = prov["requests_used"]
    rpc_cost = prov["rpc_cost_usd_micros"]
    evidence_count = prov["evidence_count"]
    evidence_digest = prov["evidence_digest_sha256"]

    if (
        not _is_nonneg_int(block_number)
        or not _is_lower_hash32(block_hash)
        or block_hash == ZERO_HASH32
        or not _is_pos_int(block_ts)
        or not _is_nonneg_dec_str(base_fee_str)
        or type(scan_mode) is not str
        or scan_mode not in SCAN_MODES
        or type(sample_req) is not int
        or not (MIN_SAMPLE_COUNT <= sample_req <= MAX_SAMPLE_COUNT)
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
    return int(base_fee_str, 10), sample_req


def _verify_network_state(ns: object) -> tuple[int, int] | None:
    if not isinstance(ns, Mapping) or set(ns) != _NETWORK_STATE_KEYS:
        return None
    total_mp = ns["total_minipools_on_chain"]
    staking_mp = ns["staking_minipools_on_chain"]
    dp_bal = ns["deposit_pool_balance_wei"]
    dp_exc = ns["deposit_pool_excess_balance_wei"]
    coll = ns["reth_total_collateral_wei"]
    rate = ns["exchange_rate_wad"]
    burnable = ns["existing_max_burnable_reth_wei"]
    if (
        not _is_nonneg_int(total_mp)
        or not _is_nonneg_int(staking_mp)
        or staking_mp > total_mp
        or not _is_nonneg_dec_str(dp_bal)
        or not _is_nonneg_dec_str(dp_exc)
        or not _is_nonneg_dec_str(coll)
        or not _is_pos_dec_str(rate)
        or not _is_nonneg_dec_str(burnable)
    ):
        return None
    rate_int = int(rate, 10)
    expected_burnable = str((int(coll, 10) * WAD) // rate_int)
    if burnable != expected_burnable:
        return None
    return total_mp, rate_int


def _verify_scan_summary(
    ss: object,
    *,
    sample_count_requested: int,
    total_minipools_on_chain: int,
    base_fee_wei: int,
    exchange_rate_wad: int,
) -> tuple[int, int, int, int, int, int, int, int] | None:
    if not isinstance(ss, Mapping) or set(ss) != _SCAN_SUMMARY_KEYS:
        return None

    sampled = ss["minipools_sampled"]
    failures = ss["multicall_failures"]
    staking = ss["staking_sampled"]
    non_fin = ss["non_finalised_staking_sampled"]
    nonzero = ss["with_nonzero_eth_balance"]
    excl_refund = ss["excluded_refund_only_count"]
    excl_8eth = ss["excluded_above_8eth_count"]
    eligible = ss["eligible_rewards_only_count"]
    emp_1st = ss["empirical_first_minipool_gas"]
    emp_add = ss["empirical_additional_minipool_gas"]
    above_be = ss["candidates_above_1st_mp_gas_breakeven_100bps"]

    if (
        not _is_nonneg_int(sampled)
        or not _is_nonneg_int(failures)
        or not _is_nonneg_int(staking)
        or not _is_nonneg_int(non_fin)
        or not _is_nonneg_int(nonzero)
        or not _is_nonneg_int(excl_refund)
        or not _is_nonneg_int(excl_8eth)
        or not _is_nonneg_int(eligible)
        or sampled > sample_count_requested
        or sampled > total_minipools_on_chain
        or failures > sampled
        or staking > sampled - failures
        or non_fin > staking
        or nonzero > non_fin
        or excl_refund + excl_8eth + eligible != nonzero
        or type(emp_1st) is not int
        or emp_1st != EMPIRICAL_FIRST_MINIPOOL_GAS
        or type(emp_add) is not int
        or emp_add != EMPIRICAL_ADDITIONAL_MINIPOOL_GAS
        or not _is_nonneg_int(above_be)
        or above_be > eligible
    ):
        return None

    tot_dist_s = ss["total_distributable_eth_wei"]
    tot_proto_s = ss["total_protocol_share_eth_wei"]
    top_1_s = ss["top_1_protocol_share_eth_wei"]
    top_2_s = ss["top_2_protocol_share_eth_wei"]
    top_8_s = ss["top_8_protocol_share_eth_wei"]
    top_8_reth_s = ss["top_8_max_additional_burnable_reth_wei"]
    min_share_s = ss["min_protocol_share_to_cover_1st_mp_gas_at_100bps_wei"]

    if (
        not _is_nonneg_dec_str(tot_dist_s)
        or not _is_nonneg_dec_str(tot_proto_s)
        or not _is_nonneg_dec_str(top_1_s)
        or not _is_nonneg_dec_str(top_2_s)
        or not _is_nonneg_dec_str(top_8_s)
        or not _is_nonneg_dec_str(top_8_reth_s)
        or not _is_nonneg_dec_str(min_share_s)
    ):
        return None

    tot_dist = int(tot_dist_s, 10)
    tot_proto = int(tot_proto_s, 10)
    top_1 = int(top_1_s, 10)
    top_2 = int(top_2_s, 10)
    top_8 = int(top_8_s, 10)
    expected_min_share = compute_1st_mp_gas_breakeven_100bps_wei(base_fee_wei)
    expected_top_8_reth = str((top_8 * WAD) // exchange_rate_wad)

    if (
        not (0 <= top_1 <= top_2 <= top_8 <= tot_proto <= tot_dist)
        or top_8_reth_s != expected_top_8_reth
        or min_share_s != str(expected_min_share)
    ):
        return None
    if eligible == 0:
        if tot_dist != 0 or tot_proto != 0 or top_1 != 0 or top_2 != 0 or top_8 != 0:
            return None
    else:
        if tot_dist < eligible or tot_dist >= eligible * REWARDS_ONLY_MAX_ETH_WEI:
            return None
        if eligible == 1 and not (top_1 == top_2 == top_8 == tot_proto):
            return None
        if eligible <= 2 and not (top_2 == top_8 == tot_proto):
            return None
        if eligible <= 8 and top_8 != tot_proto:
            return None

    return eligible, tot_dist, tot_proto, top_1, top_2, top_8, expected_min_share, above_be


def _verify_top_candidates(
    rows: object,
    *,
    total_minipools_on_chain: int,
    eligible: int,
    tot_dist: int,
    tot_proto: int,
    top_1: int,
    top_2: int,
    top_8: int,
    min_share_wei: int,
    above_be: int,
) -> bool:
    if not isinstance(rows, list):
        return False
    expected_len = min(eligible, MAX_TOP_CANDIDATES)
    if len(rows) != expected_len:
        return False

    seen_indices: set[int] = set()
    seen_addrs: set[str] = set()
    prev_sort_key: tuple[int, str] | None = None
    proto_shares: list[int] = []
    dist_balances: list[int] = []
    pass_count = 0

    for row in rows:
        if not isinstance(row, Mapping) or set(row) != _CANDIDATE_ROW_KEYS:
            return False
        idx = row["index"]
        addr = row["address"]
        eth_s = row["eth_balance_wei"]
        ref_s = row["node_refund_balance_wei"]
        dist_s = row["distributable_balance_wei"]
        proto_s = row["protocol_share_eth_wei"]
        ndep_s = row["node_deposit_wei"]
        udep_s = row["user_deposit_wei"]
        fee_s = row["node_fee_wad"]

        if (
            not _is_nonneg_int(idx)
            or idx >= total_minipools_on_chain
            or idx in seen_indices
            or not _is_lower_addr(addr)
            or addr == ZERO_ADDRESS
            or addr in seen_addrs
            or not _is_pos_dec_str(eth_s)
            or not _is_nonneg_dec_str(ref_s)
            or not _is_pos_dec_str(dist_s)
            or not _is_nonneg_dec_str(proto_s)
            or not _is_nonneg_dec_str(ndep_s)
            or not _is_nonneg_dec_str(udep_s)
            or not _is_nonneg_dec_str(fee_s)
        ):
            return False

        eth_bal = int(eth_s, 10)
        refund = int(ref_s, 10)
        dist = int(dist_s, 10)
        proto = int(proto_s, 10)
        if (
            refund >= eth_bal
            or dist != eth_bal - refund
            or dist >= REWARDS_ONLY_MAX_ETH_WEI
            or proto > dist
        ):
            return False

        sort_key = (-proto, addr)
        if prev_sort_key is not None and sort_key <= prev_sort_key:
            return False
        prev_sort_key = sort_key
        seen_indices.add(idx)
        seen_addrs.add(addr)
        proto_shares.append(proto)
        dist_balances.append(dist)
        if proto > 0 and proto >= min_share_wei:
            pass_count += 1

    if sum(proto_shares[:1]) != top_1:
        return False
    if sum(proto_shares[:2]) != top_2:
        return False
    if sum(proto_shares[:8]) != top_8:
        return False

    if eligible <= MAX_TOP_CANDIDATES:
        if (
            sum(dist_balances) != tot_dist
            or sum(proto_shares) != tot_proto
            or pass_count != above_be
        ):
            return False
    else:
        if sum(dist_balances) > tot_dist or sum(proto_shares) > tot_proto:
            return False
        if pass_count < MAX_TOP_CANDIDATES:
            if above_be != pass_count:
                return False
        elif not (MAX_TOP_CANDIDATES <= above_be <= eligible):
            return False

    return True


def verify_active_minipool_scan_report(report: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-active-minipool-scan.v1`` reports."""
    if not isinstance(report, Mapping) or _contains_float(report):
        return False
    if _has_unlocked_nested_authority(report):
        return False
    if set(report) != _REPORT_KEYS:
        return False
    if report["schema"] != SCAN_SCHEMA:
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
    base_fee_wei, sample_req = prov_checked

    ns_checked = _verify_network_state(report["network_state"])
    if ns_checked is None:
        return False
    total_mp, rate_wad = ns_checked

    ss_checked = _verify_scan_summary(
        report["scan_summary"],
        sample_count_requested=sample_req,
        total_minipools_on_chain=total_mp,
        base_fee_wei=base_fee_wei,
        exchange_rate_wad=rate_wad,
    )
    if ss_checked is None:
        return False
    eligible, tot_dist, tot_proto, top_1, top_2, top_8, min_share_wei, above_be = ss_checked

    return _verify_top_candidates(
        report["top_candidates"],
        total_minipools_on_chain=total_mp,
        eligible=eligible,
        tot_dist=tot_dist,
        tot_proto=tot_proto,
        top_1=top_1,
        top_2=top_2,
        top_8=top_8,
        min_share_wei=min_share_wei,
        above_be=above_be,
    )


def extract_distributable_minipools(
    report: Mapping[str, Any],
    *,
    marginal_gas: int = EMPIRICAL_ADDITIONAL_MINIPOOL_GAS,
) -> tuple[DistributableMinipool, ...]:
    """Extract verified ``DistributableMinipool`` candidates for ``reth_minipool_scheduler``.

    Fails closed unless ``verify_active_minipool_scan_report(report)`` passes and
    ``marginal_gas`` is a strict integer within scheduler gas bounds.
    """
    if not verify_active_minipool_scan_report(report):
        raise ValueError("refusing to extract minipools from unverified active minipool scan")
    if type(marginal_gas) is not int or not (
        MIN_MINIPOOL_GAS_COST <= marginal_gas <= MAX_MINIPOOL_GAS_COST
    ):
        raise ValueError(
            f"marginal_gas must be a strict int in {MIN_MINIPOOL_GAS_COST}..{MAX_MINIPOOL_GAS_COST}"
        )

    out: list[DistributableMinipool] = []
    for row in report["top_candidates"]:
        protocol_share_wei = int(row["protocol_share_eth_wei"], 10)
        if protocol_share_wei <= 0:
            continue
        distributable_wei = int(row["distributable_balance_wei"], 10)
        out.append(
            DistributableMinipool(
                address=row["address"],
                eth_balance_wei=distributable_wei,
                protocol_share_eth_wei=protocol_share_wei,
                gas_cost=marginal_gas,
                allowlisted=True,
            )
        )
    return tuple(out)


# ---------------------------------------------------------------------------
# Pure-integer deterministic Markdown formatter (zero floats)
# ---------------------------------------------------------------------------


def _fmt_wei_eth(wei_str: str, *, decimals: int = 6) -> str:
    wei = int(wei_str, 10)
    scale = 10 ** (18 - decimals)
    whole, rem = divmod(wei, WAD)
    frac = rem // scale
    return f"{whole:,}.{frac:0{decimals}d}"


def _fmt_wei_gwei(wei_str: str) -> str:
    wei = int(wei_str, 10)
    whole, rem = divmod(wei, 10**9)
    frac = rem // 10**6
    return f"{whole:,}.{frac:03d}"


def render_active_minipool_scan_markdown(report: Mapping[str, Any]) -> str:
    """Render a deterministic zero-float Markdown executive summary for a verified scan report."""
    if not verify_active_minipool_scan_report(report):
        raise ValueError("cannot render Markdown for unverified active minipool scan report")

    prov = report["provenance"]
    ns = report["network_state"]
    ss = report["scan_summary"]
    top = report["top_candidates"]

    lines = [
        "# Rocket Pool Active Minipool Distributable Rewards Scan",
        "",
        (
            "> **Shadow Read-Only Evidence**: `execution_eligible=false`, "
            "`release_permitted=false`, `promotion_evaluated=false`, "
            "`counts_toward_direct_5bps_gate=false`, `rpc_cost_usd_micros=0`."
        ),
        "",
        "## 1. Provenance & Dynamic Contract Resolution",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Schema | `{report['schema']}` |",
        f"| Report SHA-256 | `{report['report_sha256']}` |",
        f"| Chain ID | `{prov['chain_id']}` |",
        f"| RPC Endpoint (Redacted) | `{prov['rpc_url_redacted']}` |",
        f"| RocketStorage | `{prov['rocket_storage_address']}` |",
        f"| RocketMinipoolManager (Resolved) | `{prov['minipool_manager_address']}` |",
        f"| RocketDepositPool (Resolved) | `{prov['deposit_pool_address']}` |",
        f"| RocketTokenRETH | `{prov['reth_address']}` |",
        f"| Multicall3 | `{prov['multicall3_address']}` |",
        f"| Pinned Block | `{prov['block_number']:,}` (`{prov['block_hash']}`) |",
        f"| Block Timestamp | `{prov['block_timestamp']}` |",
        (
            f"| Base Fee per Gas | `{_fmt_wei_gwei(prov['base_fee_per_gas_wei'])} gwei` "
            f"(`{prov['base_fee_per_gas_wei']}` wei) |"
        ),
        (
            f"| Scan Mode / Requested Sample | `{prov['scan_mode']}` / "
            f"`{prov['sample_count_requested']}` |"
        ),
        (
            f"| RPC Requests / Evidence | `{prov['requests_used']}` calls "
            f"(cost `{prov['rpc_cost_usd_micros']}` USD micros) |"
        ),
        f"| Evidence Digest SHA-256 | `{prov['evidence_digest_sha256']}` |",
        "",
        "## 2. Pinned Network State",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        (
            f"| On-Chain Minipools (Staking / Total) | `{ns['staking_minipools_on_chain']:,}` / "
            f"`{ns['total_minipools_on_chain']:,}` |"
        ),
        f"| DepositPool Balance | `{_fmt_wei_eth(ns['deposit_pool_balance_wei'])} ETH` |",
        (
            f"| DepositPool Excess Balance | "
            f"`{_fmt_wei_eth(ns['deposit_pool_excess_balance_wei'])} ETH` |"
        ),
        f"| rETH Total Collateral | `{_fmt_wei_eth(ns['reth_total_collateral_wei'])} ETH` |",
        f"| rETH Exchange Rate | `{_fmt_wei_eth(ns['exchange_rate_wad'])} ETH/rETH` |",
        (
            f"| Existing Max Burnable rETH | "
            f"`{_fmt_wei_eth(ns['existing_max_burnable_reth_wei'])} rETH` |"
        ),
        "",
        "## 3. Scan Funnel & Distributable Protocol ETH Summary",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        (
            f"| Sampled / Multicall Failures | `{ss['minipools_sampled']:,}` / "
            f"`{ss['multicall_failures']:,}` |"
        ),
        (
            f"| Staking / Non-Finalised Staking | `{ss['staking_sampled']:,}` / "
            f"`{ss['non_finalised_staking_sampled']:,}` |"
        ),
        f"| Non-Zero ETH Balance (Non-Finalised Staking) | `{ss['with_nonzero_eth_balance']:,}` |",
        f"| Excluded Refund-Only (`distributable == 0`) | `{ss['excluded_refund_only_count']:,}` |",
        f"| Excluded `>= 8 ETH` (Non-Rewards-Only) | `{ss['excluded_above_8eth_count']:,}` |",
        f"| Eligible Rewards-Only (`0 < dist < 8 ETH`) | `{ss['eligible_rewards_only_count']:,}` |",
        (
            f"| Total Distributable / Protocol Share ETH | "
            f"`{_fmt_wei_eth(ss['total_distributable_eth_wei'])} ETH` / "
            f"`{_fmt_wei_eth(ss['total_protocol_share_eth_wei'])} ETH` |"
        ),
        (
            f"| Top-1 / Top-2 / Top-8 Protocol Share ETH | "
            f"`{_fmt_wei_eth(ss['top_1_protocol_share_eth_wei'])}` / "
            f"`{_fmt_wei_eth(ss['top_2_protocol_share_eth_wei'])}` / "
            f"`{_fmt_wei_eth(ss['top_8_protocol_share_eth_wei'])} ETH` |"
        ),
        (
            f"| Top-8 Max Additional Burnable rETH | "
            f"`{_fmt_wei_eth(ss['top_8_max_additional_burnable_reth_wei'])} rETH` |"
        ),
        (
            f"| Empirical Distribute Gas (1st / 2nd+) | "
            f"`{ss['empirical_first_minipool_gas']:,}` / "
            f"`{ss['empirical_additional_minipool_gas']:,}` gas |"
        ),
        (
            f"| 1st-MP Gas Breakeven @ 100 bps | "
            f"`{_fmt_wei_eth(ss['min_protocol_share_to_cover_1st_mp_gas_at_100bps_wei'])} ETH` "
            f"(`{ss['candidates_above_1st_mp_gas_breakeven_100bps']:,}` / "
            f"`{ss['eligible_rewards_only_count']:,}` candidates) |"
        ),
    ]

    if top:
        lines.extend(
            [
                "",
                "## 4. Top Ranked Eligible Candidates",
                "",
                (
                    "| Rank | Index | Minipool | ETH Balance | Node Refund | "
                    "Distributable | Protocol Share |"
                ),
                "| --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for rank, row in enumerate(top[:16], start=1):
            lines.append(
                f"| {rank} | `{row['index']}` | `{row['address']}` | "
                f"`{_fmt_wei_eth(row['eth_balance_wei'])} ETH` | "
                f"`{_fmt_wei_eth(row['node_refund_balance_wei'])} ETH` | "
                f"`{_fmt_wei_eth(row['distributable_balance_wei'])} ETH` | "
                f"`{_fmt_wei_eth(row['protocol_share_eth_wei'])} ETH` |"
            )

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Bounded read-only Ethereum Mainnet Rocket Pool active minipool "
            "Multicall3 distributable-rewards scanner."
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
        help="Optional pinned confirmed block number (must be <= head - confirmations).",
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
        "--sample-count",
        type=int,
        default=DEFAULT_SAMPLE_COUNT,
        help=(
            f"Number of minipools to sample ({MIN_SAMPLE_COUNT}..{MAX_SAMPLE_COUNT}, "
            f"default {DEFAULT_SAMPLE_COUNT})."
        ),
    )
    parser.add_argument(
        "--scan-mode",
        choices=("latest", "strided"),
        default="latest",
        help="Registry sampling mode: latest or strided (default latest).",
    )
    parser.add_argument(
        "--start-index",
        type=int,
        default=None,
        help="Optional non-negative starting registry index.",
    )
    parser.add_argument(
        "--stride",
        type=int,
        default=DEFAULT_STRIDE,
        help=f"Index stride ({MIN_STRIDE}..{MAX_STRIDE}, default {DEFAULT_STRIDE}).",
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

        report = run_active_minipool_scan(
            ledger_db=args.ledger_db,
            rpc_url=args.rpc_url,
            to_block=args.to_block,
            confirmations=args.confirmations,
            sample_count=args.sample_count,
            scan_mode=args.scan_mode,
            start_index=args.start_index,
            stride=args.stride,
            batch_size=args.batch_size,
            max_requests=args.max_requests,
            min_interval_ms=args.min_interval_ms,
            http_timeout_s=args.http_timeout_s,
            http_post=http_post,
            clock=clock,
            sleep_ms=sleep_ms,
        )
        markdown_text = (
            render_active_minipool_scan_markdown(report) if args.markdown_out is not None else None
        )
        write_exclusive_canonical_json(args.out, report)
        if args.markdown_out is not None and markdown_text is not None:
            write_exclusive_markdown(args.markdown_out, markdown_text)
    except ScanFault as exc:
        print(f"scan fault ({exc.stage}/{exc.error_type}): {exc.detail}", file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    prov = report["provenance"]
    ss = report["scan_summary"]
    print(
        json.dumps(
            {
                "schema": report["schema"],
                "out": str(args.out),
                "markdown_out": None if args.markdown_out is None else str(args.markdown_out),
                "minipool_manager_address": prov["minipool_manager_address"],
                "deposit_pool_address": prov["deposit_pool_address"],
                "block_number": prov["block_number"],
                "requests_used": prov["requests_used"],
                "minipools_sampled": ss["minipools_sampled"],
                "eligible_rewards_only_count": ss["eligible_rewards_only_count"],
                "excluded_refund_only_count": ss["excluded_refund_only_count"],
                "top_1_protocol_share_eth_wei": ss["top_1_protocol_share_eth_wei"],
                "top_8_protocol_share_eth_wei": ss["top_8_protocol_share_eth_wei"],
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
