#!/usr/bin/env python3
"""Bounded read-only Saturn-1 ``Pending validator exit`` unlock & validator-pubkey monitor.

Monitors Rocket Pool Saturn-1 Megapools currently blocked by ``"Pending validator exit"`` (or an
explicit watchlist) at a pinned confirmed Ethereum Mainnet block via bounded
``Multicall3.aggregate3`` batches and ``eth_getLogs`` scans:

1. Reads per-Megapool state at the pinned block in bounded Multicall3 batches (9 subcalls/Megapool):
   ``Multicall3.getEthBalance``, ``getPendingRewards``, ``calculatePendingRewards`` (verifying
   ``node + voter + pdao + reth == pending`` and ``0 <= reth <= pending <= eth_balance``),
   ``getRefundValue``, ``getActiveValidatorCount``, ``getValidatorCount``,
   ``getExitingValidatorCount``, ``getLockedValidatorCount``, and ``getDebt``.
2. Enumerates ``getValidatorInfo(uint32 id)`` (14 exact 32-byte words = 448 bytes) across
   ``0..validator_count-1`` on every still-locked Megapool (``exiting_validator_count > 0`` or
   ``locked_validator_count > 0``), verifying exact parity against ``exiting_validator_count`` and
   ``locked_validator_count``.
3. Batches ``getValidatorInfoAndPubkey(uint32 id)`` (576 bytes: 448-byte ``ValidatorInfo`` +
   offset ``480`` + length ``48`` + 48-byte BLS12-381 pubkey + 16-byte zero padding) for every
   identified exiting/locked validator up to ``--max-pubkeys-per-megapool`` (default ``64``).
4. Scans ``RocketTokenRETH.EtherDeposited(from=watched_megapool)`` and ``TokensBurned`` logs over
   ``[from_block, to_block]`` (chunked ``<= 1000`` blocks, default ``baseline_block + 1`` capped to
   ``--max-lookback-blocks`` default ``5000``) to detect live unlock-and-distribute executions and
   whether a same-tx rETH burn was bundled.
5. Computes exact pure-integer baseline diff & reward velocity vs a verified
   ``oasis.reth-saturn-inflow-scan.v1`` snapshot, ranks watched Megapools by unlock imminence, and
   seals the report with canonical ``report_sha256``.

Security & authority invariants:
- Observation only: ZERO private keys, ZERO signing, ZERO broadcasts, ZERO paid RPC
  (``rpc_cost_usd_micros: 0``), never reads ``.env``.
- Every JSON-RPC call is reserved BEFORE I/O on an original SQLite ``RpcBudget`` ledger and never
  refunded; remaining headroom is verified before every phase including final reorg verification.
- Single-shot stop (ZERO retries) on HTTP 429, non-200 HTTP, JSON-RPC error, transport error,
  reorg/blockHash mismatch, removed log, out-of-range log, or malformed/inconsistent ABI response.
- Raw request/response SHA-256 provenance recorded for every call and sealed with
  ``evidence_digest_sha256`` and top-level canonical ``report_sha256``.
- 100% pure Python ``int`` accounting (ZERO ``float``, ZERO ``assert``).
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
from scripts.scan_reth_saturn_inflows import (
    SCAN_SCHEMA as SATURN_SCAN_SCHEMA,
)
from scripts.scan_reth_saturn_inflows import (
    verify_saturn_inflow_scan_report,
)

PROBE_SCHEMA: Final[str] = "oasis.reth-saturn-exit-unlock-probe.v1"
CHAIN_ID: Final[int] = 1
DEFAULT_RPC_URL: Final[str] = "https://ethereum-rpc.publicnode.com"
SOURCE_ALIAS: Final[str] = "publicnode"

# Canonical Ethereum Mainnet RocketTokenRETH & Multicall3 contracts.
RETH_TOKEN_ADDRESS: Final[str] = "0xae78736cd615f374d3085123a210448e74fc6393"
MULTICALL3_ADDRESS: Final[str] = "0xca11bde05977b3631167028862be2a173976ca11"
ZERO_ADDRESS: Final[str] = "0x0000000000000000000000000000000000000000"
ZERO_HASH32: Final[str] = "0x" + "0" * 64
ZERO_PUBKEY48: Final[str] = "0x" + "0" * 96

# Dynamically computed ABI selectors & event topic0 hashes (zero hardcoded typos).
SEL_AGGREGATE3: Final[str] = "0x" + keccak(b"aggregate3((address,bool,bytes)[])")[:4].hex()
SEL_GET_ETH_BALANCE: Final[str] = "0x" + keccak(b"getEthBalance(address)")[:4].hex()
SEL_GET_PENDING_REWARDS: Final[str] = "0x" + keccak(b"getPendingRewards()")[:4].hex()
SEL_CALCULATE_PENDING_REWARDS: Final[str] = "0x" + keccak(b"calculatePendingRewards()")[:4].hex()
SEL_GET_REFUND_VALUE: Final[str] = "0x" + keccak(b"getRefundValue()")[:4].hex()
SEL_GET_ACTIVE_VALIDATOR_COUNT: Final[str] = "0x" + keccak(b"getActiveValidatorCount()")[:4].hex()
SEL_GET_VALIDATOR_COUNT: Final[str] = "0x" + keccak(b"getValidatorCount()")[:4].hex()
SEL_GET_EXITING_VALIDATOR_COUNT: Final[str] = "0x" + keccak(b"getExitingValidatorCount()")[:4].hex()
SEL_GET_LOCKED_VALIDATOR_COUNT: Final[str] = "0x" + keccak(b"getLockedValidatorCount()")[:4].hex()
SEL_GET_DEBT: Final[str] = "0x" + keccak(b"getDebt()")[:4].hex()
SEL_GET_VALIDATOR_INFO: Final[str] = "0x" + keccak(b"getValidatorInfo(uint32)")[:4].hex()
SEL_GET_VALIDATOR_INFO_AND_PUBKEY: Final[str] = (
    "0x" + keccak(b"getValidatorInfoAndPubkey(uint32)")[:4].hex()
)

_SEL_GET_ETH_BALANCE_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_ETH_BALANCE[2:])
_SEL_GET_PENDING_REWARDS_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_PENDING_REWARDS[2:])
_SEL_CALCULATE_PENDING_REWARDS_BYTES: Final[bytes] = bytes.fromhex(
    SEL_CALCULATE_PENDING_REWARDS[2:]
)
_SEL_GET_REFUND_VALUE_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_REFUND_VALUE[2:])
_SEL_GET_ACTIVE_VALIDATOR_COUNT_BYTES: Final[bytes] = bytes.fromhex(
    SEL_GET_ACTIVE_VALIDATOR_COUNT[2:]
)
_SEL_GET_VALIDATOR_COUNT_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_VALIDATOR_COUNT[2:])
_SEL_GET_EXITING_VALIDATOR_COUNT_BYTES: Final[bytes] = bytes.fromhex(
    SEL_GET_EXITING_VALIDATOR_COUNT[2:]
)
_SEL_GET_LOCKED_VALIDATOR_COUNT_BYTES: Final[bytes] = bytes.fromhex(
    SEL_GET_LOCKED_VALIDATOR_COUNT[2:]
)
_SEL_GET_DEBT_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_DEBT[2:])
_SEL_GET_VALIDATOR_INFO_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_VALIDATOR_INFO[2:])
_SEL_GET_VALIDATOR_INFO_AND_PUBKEY_BYTES: Final[bytes] = bytes.fromhex(
    SEL_GET_VALIDATOR_INFO_AND_PUBKEY[2:]
)

ETHER_DEPOSITED_TOPIC0: Final[str] = "0x" + keccak(b"EtherDeposited(address,uint256,uint256)").hex()
TOKENS_BURNED_TOPIC0: Final[str] = (
    "0x" + keccak(b"TokensBurned(address,uint256,uint256,uint256)").hex()
)

WAD: Final[int] = 10**18
BPS_SCALE: Final[int] = 10_000
BREAKEVEN_SPREAD_BPS: Final[int] = 100
VELOCITY_BLOCK_WINDOW: Final[int] = 1_000

DEFAULT_MEGAPOOL_GAS_COST: Final[int] = 154_142
MIN_MEGAPOOL_GAS_COST: Final[int] = 1
MAX_MEGAPOOL_GAS_COST: Final[int] = 1_000_000

DEFAULT_MAX_LOOKBACK_BLOCKS: Final[int] = 5_000
MIN_MAX_LOOKBACK_BLOCKS: Final[int] = 1
MAX_MAX_LOOKBACK_BLOCKS: Final[int] = 20_000

DEFAULT_CHUNK_BLOCKS: Final[int] = 1_000
MIN_CHUNK_BLOCKS: Final[int] = 1
MAX_CHUNK_BLOCKS: Final[int] = 1_000

DEFAULT_CONFIRMATIONS: Final[int] = 12
MIN_CONFIRMATIONS: Final[int] = 0
MAX_CONFIRMATIONS: Final[int] = 100

DEFAULT_MEGAPOOL_BATCH_SIZE: Final[int] = 32
MIN_MEGAPOOL_BATCH_SIZE: Final[int] = 1
MAX_MEGAPOOL_BATCH_SIZE: Final[int] = 64

DEFAULT_VALIDATOR_BATCH_SIZE: Final[int] = 128
MIN_VALIDATOR_BATCH_SIZE: Final[int] = 1
MAX_VALIDATOR_BATCH_SIZE: Final[int] = 256

DEFAULT_MAX_PUBKEYS_PER_MEGAPOOL: Final[int] = 64
MIN_MAX_PUBKEYS_PER_MEGAPOOL: Final[int] = 0
MAX_MAX_PUBKEYS_PER_MEGAPOOL: Final[int] = 256
PUBKEY_MULTICALL_CHUNK_CAP: Final[int] = 64

DEFAULT_MAX_REQUESTS: Final[int] = 120
MIN_MAX_REQUESTS: Final[int] = 1
MAX_MAX_REQUESTS: Final[int] = 1_000

DEFAULT_MIN_INTERVAL_MS: Final[int] = 100
MAX_MIN_INTERVAL_MS: Final[int] = 60_000

DEFAULT_HTTP_TIMEOUT_S: Final[int] = 30
MIN_HTTP_TIMEOUT_S: Final[int] = 1
MAX_HTTP_TIMEOUT_S: Final[int] = 300

MAX_RESPONSE_BYTES: Final[int] = 32 * 1024 * 1024
MAX_INPUT_FILE_BYTES: Final[int] = 32 * 1024 * 1024
MAX_WATCHED_MEGAPOOLS: Final[int] = 256
MAX_VALIDATORS_PER_MEGAPOOL: Final[int] = 10_000

VALIDATOR_INFO_BYTES: Final[int] = 448  # 14 exact 32-byte words
VALIDATOR_INFO_AND_PUBKEY_BYTES: Final[int] = 576  # 14 words + offset(480) + len(48) + 48B + 16B
PUBKEY_OFFSET_BYTES: Final[int] = 480
PUBKEY_LENGTH_BYTES: Final[int] = 48
_MEGAPOOL_STATE_SUBCALLS: Final[int] = 9

WATCH_STATUSES: Final[frozenset[str]] = frozenset(
    {
        "unlocked_callable",
        "exit_locked",
        "unlocked_swept",
        "idle",
    }
)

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
_LOWER_PUBKEY48_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{96}$")
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_SIGNED_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|-?[1-9][0-9]*)$")

_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "provenance",
        "summary",
        "watched_megapools",
        "unlock_events",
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
        "reth_address",
        "multicall3_address",
        "block_number",
        "block_hash",
        "block_timestamp",
        "base_fee_per_gas_wei",
        "baseline_scan_schema",
        "baseline_scan_sha256",
        "baseline_block_number",
        "baseline_block_hash",
        "log_from_block",
        "log_to_block",
        "log_scan_blocks",
        "megapool_gas_cost",
        "validator_batch_size",
        "max_pubkeys_per_megapool",
        "requests_used",
        "rpc_cost_usd_micros",
        "evidence_count",
        "evidence_digest_sha256",
    }
)
_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "watched_count",
        "still_exit_locked_count",
        "unlocked_callable_count",
        "unlocked_swept_count",
        "total_exiting_validators",
        "total_pubkeys_captured",
        "total_locked_distributable_eth_wei",
        "total_locked_protocol_share_eth_wei",
        "total_callable_protocol_share_eth_wei",
        "total_protocol_share_delta_wei",
        "unlock_deposit_events_observed",
        "unlock_same_tx_bundled_burns_observed",
    }
)
_WATCHED_MEGAPOOL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "address",
        "node_address",
        "eth_balance_wei",
        "distributable_balance_wei",
        "protocol_share_eth_wei",
        "refund_value_wei",
        "active_validator_count",
        "validator_count",
        "exiting_validator_count",
        "locked_validator_count",
        "debt_wei",
        "gas_cost",
        "breakeven_base_fee_wei",
        "status",
        "unlocked_since_baseline",
        "baseline_exiting_validator_count",
        "baseline_pending_rewards_wei",
        "baseline_protocol_share_eth_wei",
        "blocks_elapsed",
        "pending_rewards_delta_wei",
        "protocol_share_delta_wei",
        "exiting_validator_count_delta",
        "protocol_share_per_1000_blocks_wei",
        "exiting_validators",
    }
)
_VALIDATOR_ENTRY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "validator_id",
        "pubkey_hex",
        "exiting",
        "locked",
        "exit_balance",
        "withdrawable_epoch",
    }
)
_UNLOCK_EVENT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "block_number",
        "log_index",
        "tx_hash",
        "megapool_address",
        "eth_deposited_wei",
        "same_tx_burn_bundled",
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


class UnlockProbeFault(RuntimeError):
    """Single-shot stop fault for the read-only Saturn-1 exit-unlock monitor."""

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
        dir=parent, prefix=".tmp-saturn-unlock-", suffix=suffix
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
    _write_exclusive_bytes(out_path, encoded, label="--output-json", suffix=".json")


def write_exclusive_markdown(out_path: Path, content: str) -> None:
    """Atomically write UTF-8 Markdown (0644) to a new path; refuse symlinks and overwrites."""
    encoded = content.encode("utf-8")
    _write_exclusive_bytes(out_path, encoded, label="--output-md", suffix=".md")


def _read_regular_file_bytes(path: Path, *, label: str, max_bytes: int) -> bytes:
    _reject_symlink_ancestors(path, label)
    if path.is_symlink() or not path.exists() or not path.is_file():
        raise ValueError(f"{label} must be an existing regular non-symlink file: {path}")
    size = path.stat().st_size
    if size > max_bytes:
        raise ValueError(f"{label} exceeds max size ({size} > {max_bytes})")
    return path.read_bytes()


# ---------------------------------------------------------------------------
# Pure-integer scalar, hex, ABI, Multicall3, log, and ranking helpers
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


def _is_lower_pubkey48(value: object) -> bool:
    return (
        type(value) is str
        and _LOWER_PUBKEY48_RE.fullmatch(value) is not None
        and value != ZERO_PUBKEY48
    )


def _is_nonneg_dec_str(value: object) -> bool:
    return type(value) is str and _NONNEG_DEC_RE.fullmatch(value) is not None


def _is_signed_dec_str(value: object) -> bool:
    return type(value) is str and _SIGNED_DEC_RE.fullmatch(value) is not None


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


def _ceil_div(numerator: int, denominator: int) -> int:
    if numerator <= 0:
        return 0
    return (numerator + denominator - 1) // denominator


def parse_megapool_addresses(raw_csv: str) -> list[str]:
    """Parse a comma-separated list of Ethereum addresses into deduplicated lowercase addresses."""
    if type(raw_csv) is not str or not raw_csv.strip():
        raise ValueError("--megapools must be a non-empty comma-separated list of 0x addresses")
    parts = [part.strip() for part in raw_csv.split(",")]
    if any(not part for part in parts):
        raise ValueError("--megapools contains an empty address entry")
    out: list[str] = []
    seen: set[str] = set()
    for idx, part in enumerate(parts):
        if _ADDR_RE.fullmatch(part) is None:
            raise ValueError(f"--megapools[{idx}] is not a valid 20-byte 0x hex address: {part!r}")
        addr = part.lower()
        if addr == ZERO_ADDRESS:
            raise ValueError(f"--megapools[{idx}] must not be the zero address")
        if addr not in seen:
            seen.add(addr)
            out.append(addr)
    return out


def encode_address_arg_calldata(selector_bytes: bytes, address: str) -> bytes:
    """Encode a single-``address`` Solidity function call."""
    if len(selector_bytes) != 4:
        raise ValueError("selector_bytes must be 4 bytes")
    if not _is_lower_addr(address):
        raise ValueError("address must be a lowercase 20-byte hex address")
    return selector_bytes + (b"\x00" * 12) + bytes.fromhex(address[2:])


def encode_uint32_arg_calldata(selector_bytes: bytes, validator_id: int) -> bytes:
    """Encode a single-``uint32`` Solidity function call."""
    if len(selector_bytes) != 4:
        raise ValueError("selector_bytes must be 4 bytes")
    if type(validator_id) is not int or not (0 <= validator_id < (1 << 32)):
        raise ValueError("validator_id must be a uint32 integer")
    return selector_bytes + validator_id.to_bytes(32, "big")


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


def decode_pending_rewards_tuple(data: bytes, label: str) -> tuple[int, int, int, int]:
    """Decode 4-word ``calculatePendingRewards()`` return ``(node, voter, pdao, reth)``."""
    if len(data) != 128:
        raise MalformedResponse(f"{label} must return 128 bytes (4 uint256), got {len(data)}")
    return (
        int.from_bytes(data[0:32], "big"),
        int.from_bytes(data[32:64], "big"),
        int.from_bytes(data[64:96], "big"),
        int.from_bytes(data[96:128], "big"),
    )


def decode_validator_info(data: bytes, label: str) -> dict[str, Any]:
    """Decode exact 14-word (448-byte) ``RocketMegapool.getValidatorInfo(uint32)`` return."""
    if len(data) != VALIDATOR_INFO_BYTES:
        raise MalformedResponse(
            f"{label} must return {VALIDATOR_INFO_BYTES} bytes (14 words), got {len(data)}"
        )
    words = [data[idx * 32 : (idx + 1) * 32] for idx in range(14)]
    return {
        "deposit_value_gwei": int.from_bytes(words[3], "big"),
        "staked": decode_word_bool(words[4], f"{label}.staked"),
        "exited": decode_word_bool(words[5], f"{label}.exited"),
        "in_queue": decode_word_bool(words[6], f"{label}.in_queue"),
        "in_prestake": decode_word_bool(words[7], f"{label}.in_prestake"),
        "express_used": decode_word_bool(words[8], f"{label}.express_used"),
        "dissolved": decode_word_bool(words[9], f"{label}.dissolved"),
        "exiting": decode_word_bool(words[10], f"{label}.exiting"),
        "locked": decode_word_bool(words[11], f"{label}.locked"),
        "exit_balance": int.from_bytes(words[12], "big"),
        "withdrawable_epoch": int.from_bytes(words[13], "big"),
    }


def decode_validator_info_and_pubkey(
    data: bytes,
    label: str,
    *,
    expected_info_bytes: bytes | None = None,
) -> tuple[dict[str, Any], str]:
    """Decode exact 576-byte ``RocketMegapool.getValidatorInfoAndPubkey(uint32)`` return."""
    if len(data) != VALIDATOR_INFO_AND_PUBKEY_BYTES:
        raise MalformedResponse(
            f"{label} must return {VALIDATOR_INFO_AND_PUBKEY_BYTES} bytes, got {len(data)}"
        )
    info_slice = data[:VALIDATOR_INFO_BYTES]
    if expected_info_bytes is not None and info_slice != expected_info_bytes:
        raise MalformedResponse(
            f"{label} ValidatorInfo bytes diverged from getValidatorInfo at same block"
        )
    info = decode_validator_info(info_slice, f"{label}.info")
    pubkey_offset = int.from_bytes(data[448:480], "big")
    if pubkey_offset != PUBKEY_OFFSET_BYTES:
        raise MalformedResponse(
            f"{label} pubkey ABI byte offset {pubkey_offset} != {PUBKEY_OFFSET_BYTES}"
        )
    pubkey_len = int.from_bytes(data[480:512], "big")
    if pubkey_len != PUBKEY_LENGTH_BYTES:
        raise MalformedResponse(f"{label} pubkey byte length {pubkey_len} != {PUBKEY_LENGTH_BYTES}")
    if data[560:576] != b"\x00" * 16:
        raise MalformedResponse(f"{label} pubkey right-padding bytes are non-zero")
    pubkey_bytes = data[512:560]
    pubkey_hex = "0x" + pubkey_bytes.hex()
    if pubkey_hex == ZERO_PUBKEY48:
        raise MalformedResponse(f"{label} BLS pubkey must not be all-zero")
    return info, pubkey_hex


def compute_breakeven_base_fee_wei(protocol_share_eth_wei: int, gas_cost: int) -> int:
    """Return exact integer ``(protocol_share_eth_wei * 100) // (10_000 * gas_cost)``."""
    if not _is_nonneg_int(protocol_share_eth_wei) or not _is_pos_int(gas_cost):
        raise ValueError("protocol_share_eth_wei must be >= 0 and gas_cost must be >= 1")
    return (protocol_share_eth_wei * BREAKEVEN_SPREAD_BPS) // (BPS_SCALE * gas_cost)


def classify_watched_status(
    *,
    current_exiting: int,
    reth_rewards_wei: int,
    baseline_exiting: int | None,
) -> str:
    """Classify one watched Megapool into the exact 4-state unlock taxonomy."""
    if current_exiting > 0:
        return "exit_locked"
    if reth_rewards_wei > 0:
        return "unlocked_callable"
    if baseline_exiting is not None and baseline_exiting > 0:
        return "unlocked_swept"
    return "idle"


def watched_megapool_sort_key(row: Mapping[str, Any]) -> tuple[int, int, int, str]:
    """Return exact unlock-imminence sort tuple for a watched Megapool row."""
    status = str(row["status"])
    rank = 0 if status == "unlocked_callable" else 1 if status == "exit_locked" else 2
    exiting = int(row["exiting_validator_count"])
    proto = int(row["protocol_share_eth_wei"])
    return (rank, exiting, -proto, str(row["address"]))


def sort_watched_megapools(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return deterministically sorted copy of watched Megapool dicts by unlock imminence."""
    return [dict(item) for item in sorted(rows, key=watched_megapool_sort_key)]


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


def load_verified_saturn_scan_baseline(
    path: Path,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Fail-closed load ``oasis.reth-saturn-inflow-scan.v1`` and extract exit-locked baselines."""
    raw = _read_regular_file_bytes(path, label="--saturn-scan-json", max_bytes=MAX_INPUT_FILE_BYTES)
    parsed = strict_json_loads(raw)
    if not isinstance(parsed, Mapping) or not verify_saturn_inflow_scan_report(parsed):
        raise ValueError(
            f"--saturn-scan-json failed fail-closed {SATURN_SCAN_SCHEMA} verification: {path}"
        )
    prov = parsed["provenance"]
    meta: dict[str, Any] = {
        "baseline_scan_schema": SATURN_SCAN_SCHEMA,
        "baseline_scan_sha256": str(parsed["report_sha256"]),
        "baseline_block_number": int(prov["block_number"]),
        "baseline_block_hash": str(prov["block_hash"]),
    }
    baselines: dict[str, dict[str, Any]] = {}
    for row in parsed["exit_locked_megapools"]:
        addr = str(row["address"])
        baselines[addr] = {
            "node_address": str(row["node_address"]),
            "baseline_exiting_validator_count": int(row["exiting_validator_count"]),
            "baseline_pending_rewards_wei": int(row["distributable_balance_wei"], 10),
            "baseline_protocol_share_eth_wei": int(row["protocol_share_eth_wei"], 10),
        }
    return meta, baselines


def worst_case_preflight_requests(
    *,
    watched_count: int,
    megapool_batch_size: int,
    confirmations: int,
    to_block: int | None = None,
) -> int:
    """Return minimum required RPC calls before network I/O (chainId + headers + state + reorg)."""
    block_calls = 1 if (to_block is None and confirmations == 0) else 2
    state_rpcs = _ceil_div(watched_count, megapool_batch_size) if watched_count > 0 else 0
    return 1 + block_calls + state_rpcs + 1


# ---------------------------------------------------------------------------
# Ledger-bounded single-shot JSON-RPC client
# ---------------------------------------------------------------------------


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


def _sleep_ms(wait_ms: int) -> None:
    if wait_ms <= 0:
        return
    time.sleep((wait_ms + 1) / 1000)


def make_http_post(timeout_s: int = DEFAULT_HTTP_TIMEOUT_S) -> tuple[httpx.Client, HttpPost]:
    client = httpx.Client(timeout=timeout_s, follow_redirects=False, trust_env=False)
    return client, reth_public.bounded_post(client, MAX_RESPONSE_BYTES, MalformedResponse)


class _UnlockProbeRpc:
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

    def require_headroom(self, stage: str, needed_rpcs: int) -> None:
        remaining = self.remaining_on_ledger()
        if remaining < needed_rpcs:
            raise UnlockProbeFault(
                stage,
                "BudgetRefused",
                f"remaining ledger quota ({remaining}) below required ({needed_rpcs})",
                requests_used=self.count,
                evidence=self.evidence,
            )

    def call(self, stage: str, method: str, params: list[object]) -> object:
        if method not in ALLOWED_METHODS:
            raise UnlockProbeFault(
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
            raise UnlockProbeFault(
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
            raise UnlockProbeFault(
                stage,
                "TransportError",
                type(transport_error).__name__,
                requests_used=self.count,
                evidence=self.evidence,
            )
        if status == 429:
            raise UnlockProbeFault(
                stage,
                "RateLimited",
                "HTTP 429",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if status != 200:
            raise UnlockProbeFault(
                stage,
                "HttpStatus",
                f"HTTP {status}",
                requests_used=self.count,
                evidence=self.evidence,
            )

        try:
            envelope = strict_json_loads(raw)
        except MalformedResponse as exc:
            raise UnlockProbeFault(
                stage,
                "MalformedResponse",
                str(exc),
                requests_used=self.count,
                evidence=self.evidence,
            ) from exc

        if not isinstance(envelope, dict) or envelope.get("jsonrpc") != "2.0":
            raise UnlockProbeFault(
                stage,
                "MalformedResponse",
                "not a JSON-RPC 2.0 object",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if envelope.get("id") != call_id:
            raise UnlockProbeFault(
                stage,
                "MalformedResponse",
                "JSON-RPC id mismatch",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if "error" in envelope:
            err = envelope["error"]
            code = err.get("code") if isinstance(err, dict) else None
            raise UnlockProbeFault(
                stage,
                "JsonRpcError",
                f"code {code!r}",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if "result" not in envelope:
            raise UnlockProbeFault(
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
        chunk_subcalls: int,
    ) -> list[tuple[bool, bytes]]:
        """Execute ``calls`` via bounded ``Multicall3.aggregate3`` chunks at ``pinned_tag``."""
        results: list[tuple[bool, bytes]] = []
        for offset in range(0, len(calls), chunk_subcalls):
            chunk = calls[offset : offset + chunk_subcalls]
            calldata = encode_aggregate3_calldata(chunk)
            raw = self.call(
                stage,
                "eth_call",
                [{"to": MULTICALL3_ADDRESS, "data": calldata}, pinned_tag],
            )
            try:
                decoded = decode_aggregate3_result(raw, len(chunk), stage)
            except MalformedResponse as exc:
                raise UnlockProbeFault(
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
    from_block: int | None,
    max_lookback_blocks: int,
    chunk_blocks: int,
    confirmations: int,
    megapool_batch_size: int,
    validator_batch_size: int,
    max_pubkeys_per_megapool: int,
    megapool_gas_cost: int,
    max_requests: int,
    min_interval_ms: int,
    http_timeout_s: int,
) -> str:
    redacted_url = redact_rpc_url(rpc_url)
    if to_block is not None and not _is_nonneg_int(to_block):
        raise ValueError("to_block must be a non-negative integer")
    if from_block is not None and not _is_nonneg_int(from_block):
        raise ValueError("from_block must be a non-negative integer")
    if from_block is not None and to_block is not None and from_block > to_block:
        raise ValueError("from_block must be <= to_block")
    checks: tuple[tuple[str, object, int, int], ...] = (
        (
            "max_lookback_blocks",
            max_lookback_blocks,
            MIN_MAX_LOOKBACK_BLOCKS,
            MAX_MAX_LOOKBACK_BLOCKS,
        ),
        ("chunk_blocks", chunk_blocks, MIN_CHUNK_BLOCKS, MAX_CHUNK_BLOCKS),
        ("confirmations", confirmations, MIN_CONFIRMATIONS, MAX_CONFIRMATIONS),
        (
            "megapool_batch_size",
            megapool_batch_size,
            MIN_MEGAPOOL_BATCH_SIZE,
            MAX_MEGAPOOL_BATCH_SIZE,
        ),
        (
            "validator_batch_size",
            validator_batch_size,
            MIN_VALIDATOR_BATCH_SIZE,
            MAX_VALIDATOR_BATCH_SIZE,
        ),
        (
            "max_pubkeys_per_megapool",
            max_pubkeys_per_megapool,
            MIN_MAX_PUBKEYS_PER_MEGAPOOL,
            MAX_MAX_PUBKEYS_PER_MEGAPOOL,
        ),
        ("megapool_gas_cost", megapool_gas_cost, MIN_MEGAPOOL_GAS_COST, MAX_MEGAPOOL_GAS_COST),
        ("max_requests", max_requests, MIN_MAX_REQUESTS, MAX_MAX_REQUESTS),
        ("min_interval_ms", min_interval_ms, 0, MAX_MIN_INTERVAL_MS),
        ("http_timeout_s", http_timeout_s, MIN_HTTP_TIMEOUT_S, MAX_HTTP_TIMEOUT_S),
    )
    for label, value, low, high in checks:
        if type(value) is not int or not (low <= value <= high):
            raise ValueError(f"{label} must be an integer in {low}..{high}")
    return redacted_url


def _prepare_ledger(*, ledger_path: Path, policy: BudgetPolicy) -> None:
    _reject_symlink_ancestors(ledger_path, "--ledger-path")
    if ledger_path.is_symlink():
        raise ValueError(f"refusing symlink ledger: {ledger_path}")
    if ledger_path.exists():
        if not ledger_path.is_file():
            raise ValueError(f"ledger path is not a regular file: {ledger_path}")
        with RpcBudget(ledger_path, (policy,), require_existing=True):
            pass
    else:
        parent = ledger_path.parent
        if not parent.exists():
            parent.mkdir(parents=True, exist_ok=True)
        _reject_symlink_ancestors(parent, "ledger parent")
        with RpcBudget(ledger_path, (policy,)):
            pass


def seal_exit_unlock_report(body: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` over all fields except ``report_sha256``."""
    stripped = {k: v for k, v in body.items() if k != "report_sha256"}
    if _contains_float(stripped):
        raise ValueError("cannot seal report containing floats")
    digest = sha256_hex(canonical_json(stripped))
    return {**stripped, "report_sha256": digest}


def _resolve_log_window(
    *,
    pinned_block: int,
    baseline_block_number: int | None,
    explicit_from_block: int | None,
    max_lookback_blocks: int,
    has_watched: bool,
) -> tuple[int | None, int | None, int]:
    if not has_watched:
        return None, None, 0
    if explicit_from_block is not None:
        if explicit_from_block > pinned_block:
            raise UnlockProbeFault(
                "window",
                "InvalidWindow",
                f"from_block ({explicit_from_block}) exceeds pinned_block ({pinned_block})",
            )
        span = pinned_block - explicit_from_block + 1
        if span > max_lookback_blocks:
            raise UnlockProbeFault(
                "window",
                "WindowTooLarge",
                f"log window span ({span}) exceeds max_lookback_blocks ({max_lookback_blocks})",
            )
        return explicit_from_block, pinned_block, span

    if baseline_block_number is not None:
        if pinned_block == baseline_block_number:
            return None, None, 0
        raw_from = baseline_block_number + 1
        capped_from = max(raw_from, pinned_block - max_lookback_blocks + 1)
        return capped_from, pinned_block, pinned_block - capped_from + 1

    capped_from = max(0, pinned_block - max_lookback_blocks + 1)
    return capped_from, pinned_block, pinned_block - capped_from + 1


# ---------------------------------------------------------------------------
# Main read-only Saturn-1 exit-unlock probe
# ---------------------------------------------------------------------------


def probe_saturn_exit_unlocks(
    *,
    ledger_path: Path,
    saturn_scan_json: Path | None = None,
    megapools: Sequence[str] = (),
    rpc_url: str = DEFAULT_RPC_URL,
    to_block: int | None = None,
    from_block: int | None = None,
    max_lookback_blocks: int = DEFAULT_MAX_LOOKBACK_BLOCKS,
    chunk_blocks: int = DEFAULT_CHUNK_BLOCKS,
    confirmations: int = DEFAULT_CONFIRMATIONS,
    megapool_batch_size: int = DEFAULT_MEGAPOOL_BATCH_SIZE,
    validator_batch_size: int = DEFAULT_VALIDATOR_BATCH_SIZE,
    max_pubkeys_per_megapool: int = DEFAULT_MAX_PUBKEYS_PER_MEGAPOOL,
    megapool_gas_cost: int = DEFAULT_MEGAPOOL_GAS_COST,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    min_interval_ms: int = DEFAULT_MIN_INTERVAL_MS,
    http_timeout_s: int = DEFAULT_HTTP_TIMEOUT_S,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep_ms: Callable[[int], None] = _sleep_ms,
) -> dict[str, Any]:
    """Run bounded read-only Saturn-1 exit-unlock & validator-pubkey monitor."""
    if saturn_scan_json is None and not megapools:
        raise ValueError("provide at least one of saturn_scan_json or megapools")

    redacted_url = _validate_probe_params(
        rpc_url=rpc_url,
        to_block=to_block,
        from_block=from_block,
        max_lookback_blocks=max_lookback_blocks,
        chunk_blocks=chunk_blocks,
        confirmations=confirmations,
        megapool_batch_size=megapool_batch_size,
        validator_batch_size=validator_batch_size,
        max_pubkeys_per_megapool=max_pubkeys_per_megapool,
        megapool_gas_cost=megapool_gas_cost,
        max_requests=max_requests,
        min_interval_ms=min_interval_ms,
        http_timeout_s=http_timeout_s,
    )

    baseline_meta: dict[str, Any] | None = None
    baselines_by_addr: dict[str, dict[str, Any]] = {}
    if saturn_scan_json is not None:
        baseline_meta, baselines_by_addr = load_verified_saturn_scan_baseline(saturn_scan_json)

    watched_set: set[str] = set(baselines_by_addr.keys())
    for idx, raw_addr in enumerate(megapools):
        if type(raw_addr) is not str or _ADDR_RE.fullmatch(raw_addr) is None:
            raise ValueError(f"megapools[{idx}] must be a 20-byte 0x hex address: {raw_addr!r}")
        addr = raw_addr.lower()
        if addr == ZERO_ADDRESS:
            raise ValueError(f"megapools[{idx}] must not be the zero address")
        watched_set.add(addr)

    watched_addrs = sorted(watched_set)
    if len(watched_addrs) > MAX_WATCHED_MEGAPOOLS:
        raise ValueError(
            f"watched megapools count ({len(watched_addrs)}) exceeds cap ({MAX_WATCHED_MEGAPOOLS})"
        )

    preflight_needed = worst_case_preflight_requests(
        watched_count=len(watched_addrs),
        megapool_batch_size=megapool_batch_size,
        confirmations=confirmations,
        to_block=to_block,
    )
    if max_requests < preflight_needed:
        raise UnlockProbeFault(
            "preflight",
            "BudgetRefused",
            f"max_requests ({max_requests}) below worst-case preflight ({preflight_needed})",
            requests_used=0,
            evidence=(),
        )
    policy = BudgetPolicy(SOURCE_ALIAS, max_requests, min_interval_ms)
    _prepare_ledger(ledger_path=ledger_path, policy=policy)

    owned_client: httpx.Client | None = None
    if http_post is None:
        owned_client, active_post = make_http_post(http_timeout_s)
    else:
        active_post = http_post

    rpc = _UnlockProbeRpc(ledger_path, rpc_url, policy, active_post, clock, sleep_ms)
    remaining = rpc.remaining_on_ledger()
    if remaining < preflight_needed:
        if owned_client is not None:
            owned_client.close()
        raise UnlockProbeFault(
            "preflight",
            "BudgetRefused",
            f"remaining ledger quota ({remaining}) below worst-case preflight ({preflight_needed})",
            requests_used=0,
            evidence=(),
        )

    try:
        # Phase 0: verify eth_chainId == 1 and pin confirmed block header.
        raw_chain_id = rpc.call("chain_id", "eth_chainId", [])
        try:
            chain_id = _parse_hex_qty(raw_chain_id, "eth_chainId")
        except MalformedResponse as exc:
            raise UnlockProbeFault(
                "chain_id",
                "MalformedResponse",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc
        if chain_id != CHAIN_ID:
            raise UnlockProbeFault(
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
            raise UnlockProbeFault(
                "latest_block",
                "MalformedResponse",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc

        confirmed_ceiling = head_number - confirmations
        if confirmed_ceiling < 0:
            raise UnlockProbeFault(
                "confirmed_block",
                "WindowAheadOfHead",
                f"head {head_number} below confirmations {confirmations}",
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )
        pinned_block = confirmed_ceiling if to_block is None else to_block
        if pinned_block > confirmed_ceiling:
            raise UnlockProbeFault(
                "confirmed_block",
                "UnconfirmedBlock",
                f"requested to_block {pinned_block} exceeds confirmed ceiling {confirmed_ceiling}",
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )

        baseline_block_number: int | None = (
            None if baseline_meta is None else int(baseline_meta["baseline_block_number"])
        )
        if baseline_block_number is not None and pinned_block < baseline_block_number:
            raise UnlockProbeFault(
                "confirmed_block",
                "BlockBeforeBaseline",
                f"pinned_block ({pinned_block}) precedes baseline_block ({baseline_block_number})",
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
                raise UnlockProbeFault(
                    "confirmed_block",
                    "MalformedResponse",
                    str(exc),
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                ) from exc

        if (
            baseline_meta is not None
            and pinned_block == baseline_block_number
            and block_hash != baseline_meta["baseline_block_hash"]
        ):
            raise UnlockProbeFault(
                "confirmed_block",
                "ReorgDetected",
                (
                    f"pinned block {pinned_block} hash {block_hash} disagrees with "
                    f"baseline scan block hash {baseline_meta['baseline_block_hash']}"
                ),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )

        pinned_tag = hex(pinned_block)

        try:
            log_from_block, log_to_block, log_scan_blocks = _resolve_log_window(
                pinned_block=pinned_block,
                baseline_block_number=baseline_block_number,
                explicit_from_block=from_block,
                max_lookback_blocks=max_lookback_blocks,
                has_watched=bool(watched_addrs),
            )
        except UnlockProbeFault as exc:
            raise UnlockProbeFault(
                exc.stage,
                exc.error_type,
                exc.detail,
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc

        # Phase 1: Per-Megapool state snapshot via bounded Multicall3.aggregate3 batches.
        mp_states: dict[str, dict[str, Any]] = {}
        if watched_addrs:
            phase1_rpcs = _ceil_div(len(watched_addrs), megapool_batch_size)
            rpc.require_headroom("megapool_state", phase1_rpcs + 1)

            state_calls: list[tuple[str, bool, bytes]] = []
            for mp_addr in watched_addrs:
                state_calls.extend(
                    (
                        (
                            MULTICALL3_ADDRESS,
                            False,
                            encode_address_arg_calldata(_SEL_GET_ETH_BALANCE_BYTES, mp_addr),
                        ),
                        (mp_addr, False, _SEL_GET_PENDING_REWARDS_BYTES),
                        (mp_addr, False, _SEL_CALCULATE_PENDING_REWARDS_BYTES),
                        (mp_addr, False, _SEL_GET_REFUND_VALUE_BYTES),
                        (mp_addr, False, _SEL_GET_ACTIVE_VALIDATOR_COUNT_BYTES),
                        (mp_addr, False, _SEL_GET_VALIDATOR_COUNT_BYTES),
                        (mp_addr, False, _SEL_GET_EXITING_VALIDATOR_COUNT_BYTES),
                        (mp_addr, False, _SEL_GET_LOCKED_VALIDATOR_COUNT_BYTES),
                        (mp_addr, False, _SEL_GET_DEBT_BYTES),
                    )
                )
            state_res = rpc.multicall3_chunked(
                "megapool_state",
                state_calls,
                pinned_tag=pinned_tag,
                chunk_subcalls=megapool_batch_size * _MEGAPOOL_STATE_SUBCALLS,
            )
            try:
                for idx, mp_addr in enumerate(watched_addrs):
                    base = idx * _MEGAPOOL_STATE_SUBCALLS
                    chunk = state_res[base : base + _MEGAPOOL_STATE_SUBCALLS]
                    if not all(ok for ok, _ in chunk):
                        raise MalformedResponse(f"megapool state subcall reverted for {mp_addr}")
                    eth_balance_wei = decode_word_uint256(chunk[0][1], f"{mp_addr}.getEthBalance")
                    pending_rewards_wei = decode_word_uint256(
                        chunk[1][1], f"{mp_addr}.getPendingRewards"
                    )
                    (
                        node_rewards_wei,
                        voter_rewards_wei,
                        pdao_rewards_wei,
                        reth_rewards_wei,
                    ) = decode_pending_rewards_tuple(
                        chunk[2][1], f"{mp_addr}.calculatePendingRewards"
                    )
                    refund_value_wei = decode_word_uint256(chunk[3][1], f"{mp_addr}.getRefundValue")
                    active_validator_count = decode_word_uint256(
                        chunk[4][1], f"{mp_addr}.getActiveValidatorCount"
                    )
                    validator_count = decode_word_uint256(
                        chunk[5][1], f"{mp_addr}.getValidatorCount"
                    )
                    exiting_validator_count = decode_word_uint256(
                        chunk[6][1], f"{mp_addr}.getExitingValidatorCount"
                    )
                    locked_validator_count = decode_word_uint256(
                        chunk[7][1], f"{mp_addr}.getLockedValidatorCount"
                    )
                    debt_wei = decode_word_uint256(chunk[8][1], f"{mp_addr}.getDebt")

                    split_sum = (
                        node_rewards_wei + voter_rewards_wei + pdao_rewards_wei + reth_rewards_wei
                    )
                    if split_sum != pending_rewards_wei:
                        raise MalformedResponse(
                            f"{mp_addr} calculatePendingRewards sum {split_sum} != "
                            f"getPendingRewards {pending_rewards_wei}"
                        )
                    if not (0 <= reth_rewards_wei <= pending_rewards_wei <= eth_balance_wei):
                        raise MalformedResponse(
                            f"{mp_addr} invalid reward hierarchy "
                            f"reth={reth_rewards_wei} pending={pending_rewards_wei} "
                            f"eth={eth_balance_wei}"
                        )
                    if validator_count > MAX_VALIDATORS_PER_MEGAPOOL:
                        raise MalformedResponse(
                            f"{mp_addr} validator_count ({validator_count}) exceeds cap "
                            f"({MAX_VALIDATORS_PER_MEGAPOOL})"
                        )
                    if (
                        active_validator_count > validator_count
                        or exiting_validator_count > validator_count
                        or locked_validator_count > validator_count
                    ):
                        raise MalformedResponse(
                            f"{mp_addr} validator count invariant failed "
                            f"(active={active_validator_count}, exiting={exiting_validator_count}, "
                            f"locked={locked_validator_count}, total={validator_count})"
                        )

                    mp_states[mp_addr] = {
                        "eth_balance_wei": eth_balance_wei,
                        "pending_rewards_wei": pending_rewards_wei,
                        "reth_rewards_wei": reth_rewards_wei,
                        "refund_value_wei": refund_value_wei,
                        "active_validator_count": active_validator_count,
                        "validator_count": validator_count,
                        "exiting_validator_count": exiting_validator_count,
                        "locked_validator_count": locked_validator_count,
                        "debt_wei": debt_wei,
                    }
            except MalformedResponse as exc:
                raise UnlockProbeFault(
                    "megapool_state",
                    "MalformedResponse",
                    str(exc),
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                ) from exc

        # Phase 2: Enumerate getValidatorInfo(uint32) and capture pubkeys on still-locked MPs.
        exiting_validators_by_mp: dict[str, list[dict[str, Any]]] = {
            addr: [] for addr in watched_addrs
        }
        for mp_addr in watched_addrs:
            st = mp_states[mp_addr]
            exiting_cnt = st["exiting_validator_count"]
            locked_cnt = st["locked_validator_count"]
            val_cnt = st["validator_count"]
            if exiting_cnt == 0 and locked_cnt == 0:
                continue

            info_rpcs = _ceil_div(val_cnt, validator_batch_size)
            rpc.require_headroom("validator_info", info_rpcs + 1)

            info_calls = [
                (
                    mp_addr,
                    False,
                    encode_uint32_arg_calldata(_SEL_GET_VALIDATOR_INFO_BYTES, vid),
                )
                for vid in range(val_cnt)
            ]
            info_res = rpc.multicall3_chunked(
                "validator_info",
                info_calls,
                pinned_tag=pinned_tag,
                chunk_subcalls=validator_batch_size,
            )

            flagged_entries: list[tuple[int, dict[str, Any], bytes]] = []
            observed_exiting = 0
            observed_locked = 0
            try:
                for vid, (ok, raw_info) in enumerate(info_res):
                    if not ok:
                        raise MalformedResponse(f"{mp_addr}.getValidatorInfo({vid}) reverted")
                    decoded_info = decode_validator_info(
                        raw_info, f"{mp_addr}.getValidatorInfo({vid})"
                    )
                    if decoded_info["exiting"]:
                        observed_exiting += 1
                    if decoded_info["locked"]:
                        observed_locked += 1
                    if decoded_info["exiting"] or decoded_info["locked"]:
                        flagged_entries.append((vid, decoded_info, raw_info))

                if observed_exiting != exiting_cnt:
                    raise MalformedResponse(
                        f"{mp_addr} getValidatorInfo exiting count {observed_exiting} != "
                        f"getExitingValidatorCount {exiting_cnt}"
                    )
                if observed_locked != locked_cnt:
                    raise MalformedResponse(
                        f"{mp_addr} getValidatorInfo locked count {observed_locked} != "
                        f"getLockedValidatorCount {locked_cnt}"
                    )
            except MalformedResponse as exc:
                raise UnlockProbeFault(
                    "validator_info",
                    "MalformedResponse",
                    str(exc),
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                ) from exc

            # Phase 2b: Batch getValidatorInfoAndPubkey(uint32) up to max_pubkeys_per_megapool.
            pubkey_targets = flagged_entries[:max_pubkeys_per_megapool]
            pubkeys_by_vid: dict[int, str] = {}
            if pubkey_targets:
                pk_chunk = min(validator_batch_size, PUBKEY_MULTICALL_CHUNK_CAP)
                pk_rpcs = _ceil_div(len(pubkey_targets), pk_chunk)
                rpc.require_headroom("validator_pubkeys", pk_rpcs + 1)

                pk_calls = [
                    (
                        mp_addr,
                        False,
                        encode_uint32_arg_calldata(_SEL_GET_VALIDATOR_INFO_AND_PUBKEY_BYTES, vid),
                    )
                    for vid, _, _ in pubkey_targets
                ]
                pk_res = rpc.multicall3_chunked(
                    "validator_pubkeys",
                    pk_calls,
                    pinned_tag=pinned_tag,
                    chunk_subcalls=pk_chunk,
                )
                try:
                    for (vid, _, raw_info_bytes), (ok, raw_pk) in zip(
                        pubkey_targets, pk_res, strict=True
                    ):
                        if not ok:
                            raise MalformedResponse(
                                f"{mp_addr}.getValidatorInfoAndPubkey({vid}) reverted"
                            )
                        _, pubkey_hex = decode_validator_info_and_pubkey(
                            raw_pk,
                            f"{mp_addr}.getValidatorInfoAndPubkey({vid})",
                            expected_info_bytes=raw_info_bytes,
                        )
                        pubkeys_by_vid[vid] = pubkey_hex
                except MalformedResponse as exc:
                    raise UnlockProbeFault(
                        "validator_pubkeys",
                        "MalformedResponse",
                        str(exc),
                        requests_used=rpc.count,
                        evidence=rpc.evidence,
                    ) from exc

            exiting_validators_by_mp[mp_addr] = [
                {
                    "validator_id": vid,
                    "pubkey_hex": pubkeys_by_vid.get(vid),
                    "exiting": info["exiting"],
                    "locked": info["locked"],
                    "exit_balance": str(info["exit_balance"]),
                    "withdrawable_epoch": str(info["withdrawable_epoch"]),
                }
                for vid, info, _ in flagged_entries
            ]

        # Phase 3: Scan RocketTokenRETH.EtherDeposited(from=watched_megapool) + TokensBurned logs.
        unlock_events: list[dict[str, Any]] = []
        if log_from_block is not None and log_to_block is not None and log_scan_blocks > 0:
            chunks: list[tuple[int, int]] = []
            cursor = log_from_block
            while cursor <= log_to_block:
                end = min(log_to_block, cursor + chunk_blocks - 1)
                chunks.append((cursor, end))
                cursor = end + 1

            # Require at least enough headroom for all EtherDeposited chunks + final reorg check.
            rpc.require_headroom("unlock_logs", len(chunks) + 1)

            sender_topics = ["0x" + ("0" * 24) + addr[2:] for addr in watched_addrs]
            block_hashes_seen: dict[int, str] = {pinned_block: block_hash}
            seen_deposit_keys: set[tuple[int, int]] = set()
            raw_unlock_deposits: list[dict[str, Any]] = []
            burn_tx_keys: set[tuple[int, str]] = set()

            for chunk_idx, (c_from, c_to) in enumerate(chunks):
                raw_dep_logs = rpc.call(
                    "unlock_deposit_logs",
                    "eth_getLogs",
                    [
                        {
                            "fromBlock": hex(c_from),
                            "toBlock": hex(c_to),
                            "address": RETH_TOKEN_ADDRESS,
                            "topics": [ETHER_DEPOSITED_TOPIC0, sender_topics],
                        }
                    ],
                )
                if not isinstance(raw_dep_logs, list):
                    raise UnlockProbeFault(
                        "unlock_deposit_logs",
                        "MalformedResponse",
                        "eth_getLogs(EtherDeposited) result must be a list",
                        requests_used=rpc.count,
                        evidence=rpc.evidence,
                    )

                chunk_deposits: list[dict[str, Any]] = []
                try:
                    for raw_log in raw_dep_logs:
                        ev = decode_ether_deposited_log(raw_log)
                        blk = ev["block_number"]
                        if not (c_from <= blk <= c_to):
                            raise MalformedResponse(
                                f"EtherDeposited log block {blk} outside [{c_from}, {c_to}]"
                            )
                        if ev["from_address"] not in watched_set:
                            raise MalformedResponse(
                                f"EtherDeposited log sender {ev['from_address']} not in watchlist"
                            )
                        existing_hash = block_hashes_seen.get(blk)
                        if existing_hash is not None and existing_hash != ev["block_hash"]:
                            raise MalformedResponse(
                                f"reorg/conflicting blockHash at block {blk}: "
                                f"{existing_hash} vs {ev['block_hash']}"
                            )
                        block_hashes_seen[blk] = ev["block_hash"]
                        dep_key = (blk, ev["log_index"])
                        if dep_key in seen_deposit_keys:
                            raise MalformedResponse(
                                f"duplicate EtherDeposited log at block={blk} logIndex={dep_key[1]}"
                            )
                        seen_deposit_keys.add(dep_key)
                        chunk_deposits.append(ev)
                except MalformedResponse as exc:
                    raise UnlockProbeFault(
                        "unlock_deposit_logs",
                        "MalformedResponse",
                        str(exc),
                        requests_used=rpc.count,
                        evidence=rpc.evidence,
                    ) from exc

                if chunk_deposits:
                    raw_unlock_deposits.extend(chunk_deposits)
                    remaining_dep_chunks = len(chunks) - chunk_idx - 1
                    rpc.require_headroom("unlock_burn_logs", 1 + remaining_dep_chunks + 1)
                    raw_burn_logs = rpc.call(
                        "unlock_burn_logs",
                        "eth_getLogs",
                        [
                            {
                                "fromBlock": hex(c_from),
                                "toBlock": hex(c_to),
                                "address": RETH_TOKEN_ADDRESS,
                                "topics": [TOKENS_BURNED_TOPIC0],
                            }
                        ],
                    )
                    if not isinstance(raw_burn_logs, list):
                        raise UnlockProbeFault(
                            "unlock_burn_logs",
                            "MalformedResponse",
                            "eth_getLogs(TokensBurned) result must be a list",
                            requests_used=rpc.count,
                            evidence=rpc.evidence,
                        )
                    try:
                        for raw_log in raw_burn_logs:
                            bev = decode_tokens_burned_log(raw_log)
                            b_blk = bev["block_number"]
                            if not (c_from <= b_blk <= c_to):
                                raise MalformedResponse(
                                    f"TokensBurned log block {b_blk} outside [{c_from}, {c_to}]"
                                )
                            existing_hash = block_hashes_seen.get(b_blk)
                            if existing_hash is not None and existing_hash != bev["block_hash"]:
                                raise MalformedResponse(
                                    f"reorg/conflicting blockHash on TokensBurned at block {b_blk}"
                                )
                            block_hashes_seen[b_blk] = bev["block_hash"]
                            burn_tx_keys.add((b_blk, bev["tx_hash"]))
                    except MalformedResponse as exc:
                        raise UnlockProbeFault(
                            "unlock_burn_logs",
                            "MalformedResponse",
                            str(exc),
                            requests_used=rpc.count,
                            evidence=rpc.evidence,
                        ) from exc

            raw_unlock_deposits.sort(key=lambda item: (item["block_number"], item["log_index"]))
            unlock_events = [
                {
                    "block_number": item["block_number"],
                    "log_index": item["log_index"],
                    "tx_hash": item["tx_hash"],
                    "megapool_address": item["from_address"],
                    "eth_deposited_wei": str(item["amount_eth_wei"]),
                    "same_tx_burn_bundled": (item["block_number"], item["tx_hash"]) in burn_tx_keys,
                }
                for item in raw_unlock_deposits
            ]

        # Phase 4: Final pinned-block reorg verification across multi-phase snapshot.
        rpc.require_headroom("reorg_check", 1)
        raw_reorg = rpc.call("reorg_check", "eth_getBlockByNumber", [pinned_tag, False])
        try:
            _, final_hash, final_timestamp, final_base_fee = _parse_block_header(
                raw_reorg, expected_number=pinned_block
            )
        except MalformedResponse as exc:
            raise UnlockProbeFault(
                "reorg_check",
                "MalformedResponse",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc
        if (
            final_hash != block_hash
            or final_timestamp != block_timestamp
            or final_base_fee != base_fee_wei
        ):
            raise UnlockProbeFault(
                "reorg_check",
                "ReorgDetected",
                f"pinned block {pinned_block} changed during probe ({block_hash} -> {final_hash})",
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )
    finally:
        if owned_client is not None:
            owned_client.close()

    # Phase 5: Assemble baseline diffs, velocity, unlock imminence ranking, and exact summary.
    raw_watched_rows: list[dict[str, Any]] = []
    for mp_addr in watched_addrs:
        st = mp_states[mp_addr]
        baseline_row = baselines_by_addr.get(mp_addr)
        node_addr: str | None = None if baseline_row is None else str(baseline_row["node_address"])
        eth_bal = int(st["eth_balance_wei"])
        pending = int(st["pending_rewards_wei"])
        reth_share = int(st["reth_rewards_wei"])
        refund = int(st["refund_value_wei"])
        active_cnt = int(st["active_validator_count"])
        val_cnt = int(st["validator_count"])
        exiting_cnt = int(st["exiting_validator_count"])
        locked_cnt = int(st["locked_validator_count"])
        debt = int(st["debt_wei"])

        base_exiting: int | None = (
            None if baseline_row is None else int(baseline_row["baseline_exiting_validator_count"])
        )
        base_pending: int | None = (
            None if baseline_row is None else int(baseline_row["baseline_pending_rewards_wei"])
        )
        base_proto: int | None = (
            None if baseline_row is None else int(baseline_row["baseline_protocol_share_eth_wei"])
        )

        blocks_elapsed: int | None = None
        pending_delta: int | None = None
        proto_delta: int | None = None
        exiting_delta: int | None = None
        velocity_1000: int | None = None
        unlocked_since_baseline = False

        if (
            baseline_row is not None
            and baseline_block_number is not None
            and base_exiting is not None
            and base_pending is not None
            and base_proto is not None
        ):
            blocks_elapsed = pinned_block - baseline_block_number
            pending_delta = pending - base_pending
            proto_delta = reth_share - base_proto
            exiting_delta = exiting_cnt - base_exiting
            if blocks_elapsed > 0:
                velocity_1000 = (proto_delta * VELOCITY_BLOCK_WINDOW) // blocks_elapsed
            unlocked_since_baseline = base_exiting > 0 and exiting_cnt == 0

        status = classify_watched_status(
            current_exiting=exiting_cnt,
            reth_rewards_wei=reth_share,
            baseline_exiting=base_exiting,
        )
        be_wei = compute_breakeven_base_fee_wei(reth_share, megapool_gas_cost)

        raw_watched_rows.append(
            {
                "address": mp_addr,
                "node_address": node_addr,
                "eth_balance_wei": str(eth_bal),
                "distributable_balance_wei": str(pending),
                "protocol_share_eth_wei": str(reth_share),
                "refund_value_wei": str(refund),
                "active_validator_count": active_cnt,
                "validator_count": val_cnt,
                "exiting_validator_count": exiting_cnt,
                "locked_validator_count": locked_cnt,
                "debt_wei": str(debt),
                "gas_cost": megapool_gas_cost,
                "breakeven_base_fee_wei": str(be_wei),
                "status": status,
                "unlocked_since_baseline": unlocked_since_baseline,
                "baseline_exiting_validator_count": base_exiting,
                "baseline_pending_rewards_wei": (
                    None if base_pending is None else str(base_pending)
                ),
                "baseline_protocol_share_eth_wei": (
                    None if base_proto is None else str(base_proto)
                ),
                "blocks_elapsed": blocks_elapsed,
                "pending_rewards_delta_wei": (
                    None if pending_delta is None else str(pending_delta)
                ),
                "protocol_share_delta_wei": None if proto_delta is None else str(proto_delta),
                "exiting_validator_count_delta": exiting_delta,
                "protocol_share_per_1000_blocks_wei": (
                    None if velocity_1000 is None else str(velocity_1000)
                ),
                "exiting_validators": exiting_validators_by_mp[mp_addr],
            }
        )

    watched_megapools = sort_watched_megapools(raw_watched_rows)

    still_exit_locked_count = sum(1 for r in watched_megapools if r["status"] == "exit_locked")
    unlocked_callable_count = sum(
        1 for r in watched_megapools if r["status"] == "unlocked_callable"
    )
    unlocked_swept_count = sum(1 for r in watched_megapools if r["status"] == "unlocked_swept")
    total_exiting_validators = sum(r["exiting_validator_count"] for r in watched_megapools)
    total_pubkeys_captured = sum(
        1 for r in watched_megapools for v in r["exiting_validators"] if v["pubkey_hex"] is not None
    )
    total_locked_distributable = sum(
        int(r["distributable_balance_wei"], 10)
        for r in watched_megapools
        if r["status"] == "exit_locked"
    )
    total_locked_protocol_share = sum(
        int(r["protocol_share_eth_wei"], 10)
        for r in watched_megapools
        if r["status"] == "exit_locked"
    )
    total_callable_protocol_share = sum(
        int(r["protocol_share_eth_wei"], 10)
        for r in watched_megapools
        if r["status"] == "unlocked_callable"
    )
    total_protocol_share_delta = sum(
        int(r["protocol_share_delta_wei"], 10)
        for r in watched_megapools
        if r["protocol_share_delta_wei"] is not None
    )
    unlock_same_tx_bundled_burns = sum(1 for ev in unlock_events if ev["same_tx_burn_bundled"])

    evidence_list = list(rpc.evidence)
    evidence_digest = sha256_hex(canonical_json(evidence_list))
    provenance: dict[str, Any] = {
        "chain_id": CHAIN_ID,
        "rpc_url_redacted": redacted_url,
        "reth_address": RETH_TOKEN_ADDRESS,
        "multicall3_address": MULTICALL3_ADDRESS,
        "block_number": pinned_block,
        "block_hash": block_hash,
        "block_timestamp": block_timestamp,
        "base_fee_per_gas_wei": str(base_fee_wei),
        "baseline_scan_schema": (
            None if baseline_meta is None else baseline_meta["baseline_scan_schema"]
        ),
        "baseline_scan_sha256": (
            None if baseline_meta is None else baseline_meta["baseline_scan_sha256"]
        ),
        "baseline_block_number": (
            None if baseline_meta is None else baseline_meta["baseline_block_number"]
        ),
        "baseline_block_hash": (
            None if baseline_meta is None else baseline_meta["baseline_block_hash"]
        ),
        "log_from_block": log_from_block,
        "log_to_block": log_to_block,
        "log_scan_blocks": log_scan_blocks,
        "megapool_gas_cost": megapool_gas_cost,
        "validator_batch_size": validator_batch_size,
        "max_pubkeys_per_megapool": max_pubkeys_per_megapool,
        "requests_used": rpc.count,
        "rpc_cost_usd_micros": 0,
        "evidence_count": len(evidence_list),
        "evidence_digest_sha256": evidence_digest,
    }
    summary: dict[str, Any] = {
        "watched_count": len(watched_megapools),
        "still_exit_locked_count": still_exit_locked_count,
        "unlocked_callable_count": unlocked_callable_count,
        "unlocked_swept_count": unlocked_swept_count,
        "total_exiting_validators": total_exiting_validators,
        "total_pubkeys_captured": total_pubkeys_captured,
        "total_locked_distributable_eth_wei": str(total_locked_distributable),
        "total_locked_protocol_share_eth_wei": str(total_locked_protocol_share),
        "total_callable_protocol_share_eth_wei": str(total_callable_protocol_share),
        "total_protocol_share_delta_wei": str(total_protocol_share_delta),
        "unlock_deposit_events_observed": len(unlock_events),
        "unlock_same_tx_bundled_burns_observed": unlock_same_tx_bundled_burns,
    }

    report = seal_exit_unlock_report(
        {
            "schema": PROBE_SCHEMA,
            "provenance": provenance,
            "summary": summary,
            "watched_megapools": watched_megapools,
            "unlock_events": unlock_events,
            "evidence": evidence_list,
            **_authority_flags(),
        }
    )
    if not verify_saturn_exit_unlock_report(report):
        raise ValueError("internal self-verification failed on freshly built exit-unlock probe")
    return report


# ---------------------------------------------------------------------------
# Fail-closed verifier
# ---------------------------------------------------------------------------


def _verify_provenance(
    prov: object, evidence: object
) -> tuple[int, int | None, int | None, int | None, int, int, int] | None:
    if not isinstance(prov, Mapping) or set(prov) != _PROVENANCE_KEYS:
        return None
    if type(prov["chain_id"]) is not int or prov["chain_id"] != CHAIN_ID:
        return None
    rpc_url = prov["rpc_url_redacted"]
    if type(rpc_url) is not str or not rpc_url.startswith("https://"):
        return None
    if any(ch.isspace() or ch in "?#@" for ch in rpc_url):
        return None
    if prov["reth_address"] != RETH_TOKEN_ADDRESS:
        return None
    if prov["multicall3_address"] != MULTICALL3_ADDRESS:
        return None

    block_number = prov["block_number"]
    block_hash = prov["block_hash"]
    block_ts = prov["block_timestamp"]
    base_fee_str = prov["base_fee_per_gas_wei"]
    mp_gas = prov["megapool_gas_cost"]
    val_batch = prov["validator_batch_size"]
    max_pk = prov["max_pubkeys_per_megapool"]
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
        or type(mp_gas) is not int
        or not (MIN_MEGAPOOL_GAS_COST <= mp_gas <= MAX_MEGAPOOL_GAS_COST)
        or type(val_batch) is not int
        or not (MIN_VALIDATOR_BATCH_SIZE <= val_batch <= MAX_VALIDATOR_BATCH_SIZE)
        or type(max_pk) is not int
        or not (MIN_MAX_PUBKEYS_PER_MEGAPOOL <= max_pk <= MAX_MAX_PUBKEYS_PER_MEGAPOOL)
        or not _is_pos_int(requests_used)
        or type(rpc_cost) is not int
        or rpc_cost != 0
        or not _is_pos_int(evidence_count)
        or evidence_count != requests_used
        or not _is_sha256(evidence_digest)
    ):
        return None

    base_schema = prov["baseline_scan_schema"]
    base_sha = prov["baseline_scan_sha256"]
    base_block = prov["baseline_block_number"]
    base_hash = prov["baseline_block_hash"]
    base_fields = (base_schema, base_sha, base_block, base_hash)
    if all(item is None for item in base_fields):
        checked_base_block: int | None = None
    elif all(item is not None for item in base_fields):
        if (
            base_schema != SATURN_SCAN_SCHEMA
            or not _is_sha256(base_sha)
            or not _is_nonneg_int(base_block)
            or base_block > block_number
            or not _is_lower_hash32(base_hash)
            or base_hash == ZERO_HASH32
            or (base_block == block_number and base_hash != block_hash)
        ):
            return None
        checked_base_block = base_block
    else:
        return None

    log_from = prov["log_from_block"]
    log_to = prov["log_to_block"]
    log_span = prov["log_scan_blocks"]
    if not _is_nonneg_int(log_span) or log_span > MAX_MAX_LOOKBACK_BLOCKS:
        return None
    if log_span == 0:
        if log_from is not None or log_to is not None:
            return None
        checked_log_from: int | None = None
        checked_log_to: int | None = None
    else:
        if (
            not _is_nonneg_int(log_from)
            or not _is_nonneg_int(log_to)
            or log_from > log_to
            or log_to > block_number
            or log_to - log_from + 1 != log_span
        ):
            return None
        checked_log_from = log_from
        checked_log_to = log_to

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

    return (
        block_number,
        checked_base_block,
        checked_log_from,
        checked_log_to,
        log_span,
        mp_gas,
        max_pk,
    )


def _verify_validator_list(
    entries: object,
    *,
    validator_count: int,
    exiting_validator_count: int,
    locked_validator_count: int,
    max_pubkeys_per_megapool: int,
) -> int | None:
    if not isinstance(entries, list):
        return None
    if exiting_validator_count == 0 and locked_validator_count == 0:
        return 0 if not entries else None

    prev_vid = -1
    exiting_seen = 0
    locked_seen = 0
    pubkeys_captured = 0
    expected_pk_count = min(len(entries), max_pubkeys_per_megapool)

    for idx, item in enumerate(entries):
        if not isinstance(item, Mapping) or set(item) != _VALIDATOR_ENTRY_KEYS:
            return None
        vid = item["validator_id"]
        pk = item["pubkey_hex"]
        is_exiting = item["exiting"]
        is_locked = item["locked"]
        exit_bal = item["exit_balance"]
        withdrawable_ep = item["withdrawable_epoch"]
        if (
            not _is_nonneg_int(vid)
            or vid >= validator_count
            or vid <= prev_vid
            or type(is_exiting) is not bool
            or type(is_locked) is not bool
            or not (is_exiting or is_locked)
            or not _is_nonneg_dec_str(exit_bal)
            or not _is_nonneg_dec_str(withdrawable_ep)
        ):
            return None
        if idx < expected_pk_count:
            if not _is_lower_pubkey48(pk):
                return None
            pubkeys_captured += 1
        elif pk is not None:
            return None
        if is_exiting:
            exiting_seen += 1
        if is_locked:
            locked_seen += 1
        prev_vid = vid

    if exiting_seen != exiting_validator_count or locked_seen != locked_validator_count:
        return None
    return pubkeys_captured


def _verify_body(
    summary: object,
    watched_megapools: object,
    unlock_events: object,
    *,
    block_number: int,
    baseline_block_number: int | None,
    log_from_block: int | None,
    log_to_block: int | None,
    log_scan_blocks: int,
    megapool_gas_cost: int,
    max_pubkeys_per_megapool: int,
) -> bool:
    if not isinstance(summary, Mapping) or set(summary) != _SUMMARY_KEYS:
        return False
    if not isinstance(watched_megapools, list) or not isinstance(unlock_events, list):
        return False
    if len(watched_megapools) > MAX_WATCHED_MEGAPOOLS:
        return False
    if not watched_megapools and log_scan_blocks != 0:
        return False

    seen_addrs: set[str] = set()
    prev_sort_key: tuple[int, int, int, str] | None = None
    still_locked = 0
    unlocked_callable = 0
    unlocked_swept = 0
    total_exiting = 0
    total_pubkeys = 0
    locked_dist_sum = 0
    locked_proto_sum = 0
    callable_proto_sum = 0
    total_proto_delta = 0

    for row in watched_megapools:
        if not isinstance(row, Mapping) or set(row) != _WATCHED_MEGAPOOL_KEYS:
            return False
        addr = row["address"]
        node_addr = row["node_address"]
        eth_s = row["eth_balance_wei"]
        dist_s = row["distributable_balance_wei"]
        proto_s = row["protocol_share_eth_wei"]
        ref_s = row["refund_value_wei"]
        active_cnt = row["active_validator_count"]
        val_cnt = row["validator_count"]
        exiting_cnt = row["exiting_validator_count"]
        locked_cnt = row["locked_validator_count"]
        debt_s = row["debt_wei"]
        gas_cost = row["gas_cost"]
        be_s = row["breakeven_base_fee_wei"]
        status = row["status"]
        unlocked_flag = row["unlocked_since_baseline"]

        if (
            not _is_lower_addr(addr)
            or addr == ZERO_ADDRESS
            or addr in seen_addrs
            or (
                node_addr is not None
                and (not _is_lower_addr(node_addr) or node_addr == ZERO_ADDRESS)
            )
            or not _is_nonneg_dec_str(eth_s)
            or not _is_nonneg_dec_str(dist_s)
            or not _is_nonneg_dec_str(proto_s)
            or not _is_nonneg_dec_str(ref_s)
            or not _is_nonneg_int(active_cnt)
            or not _is_nonneg_int(val_cnt)
            or val_cnt > MAX_VALIDATORS_PER_MEGAPOOL
            or not _is_nonneg_int(exiting_cnt)
            or not _is_nonneg_int(locked_cnt)
            or active_cnt > val_cnt
            or exiting_cnt > val_cnt
            or locked_cnt > val_cnt
            or not _is_nonneg_dec_str(debt_s)
            or type(gas_cost) is not int
            or gas_cost != megapool_gas_cost
            or not _is_nonneg_dec_str(be_s)
            or type(status) is not str
            or status not in WATCH_STATUSES
            or type(unlocked_flag) is not bool
        ):
            return False

        eth_wei = int(eth_s, 10)
        dist_wei = int(dist_s, 10)
        proto_wei = int(proto_s, 10)
        be_wei = int(be_s, 10)
        if not (0 <= proto_wei <= dist_wei <= eth_wei):
            return False
        if be_wei != compute_breakeven_base_fee_wei(proto_wei, gas_cost):
            return False

        base_exit = row["baseline_exiting_validator_count"]
        base_pend_s = row["baseline_pending_rewards_wei"]
        base_proto_s = row["baseline_protocol_share_eth_wei"]
        blk_elapsed = row["blocks_elapsed"]
        pend_delta_s = row["pending_rewards_delta_wei"]
        proto_delta_s = row["protocol_share_delta_wei"]
        exit_delta = row["exiting_validator_count_delta"]
        vel_s = row["protocol_share_per_1000_blocks_wei"]

        base_bundle = (
            base_exit,
            base_pend_s,
            base_proto_s,
            blk_elapsed,
            pend_delta_s,
            proto_delta_s,
            exit_delta,
        )
        if all(item is None for item in base_bundle):
            if vel_s is not None or unlocked_flag is not False:
                return False
            checked_base_exit: int | None = None
        elif all(item is not None for item in base_bundle):
            if baseline_block_number is None:
                return False
            if (
                not _is_pos_int(base_exit)
                or not _is_nonneg_dec_str(base_pend_s)
                or not _is_nonneg_dec_str(base_proto_s)
                or not _is_nonneg_int(blk_elapsed)
                or blk_elapsed != block_number - baseline_block_number
                or not _is_signed_dec_str(pend_delta_s)
                or not _is_signed_dec_str(proto_delta_s)
                or type(exit_delta) is not int
            ):
                return False
            exp_pend_delta = dist_wei - int(base_pend_s, 10)
            exp_proto_delta = proto_wei - int(base_proto_s, 10)
            exp_exit_delta = exiting_cnt - base_exit
            if (
                int(pend_delta_s, 10) != exp_pend_delta
                or int(proto_delta_s, 10) != exp_proto_delta
                or exit_delta != exp_exit_delta
                or unlocked_flag is not (exiting_cnt == 0)
            ):
                return False
            if blk_elapsed == 0:
                if vel_s is not None:
                    return False
            else:
                exp_vel = (exp_proto_delta * VELOCITY_BLOCK_WINDOW) // blk_elapsed
                if not _is_signed_dec_str(vel_s) or int(vel_s, 10) != exp_vel:
                    return False
            total_proto_delta += exp_proto_delta
            checked_base_exit = base_exit
        else:
            return False

        exp_status = classify_watched_status(
            current_exiting=exiting_cnt,
            reth_rewards_wei=proto_wei,
            baseline_exiting=checked_base_exit,
        )
        if status != exp_status:
            return False

        pk_cnt = _verify_validator_list(
            row["exiting_validators"],
            validator_count=val_cnt,
            exiting_validator_count=exiting_cnt,
            locked_validator_count=locked_cnt,
            max_pubkeys_per_megapool=max_pubkeys_per_megapool,
        )
        if pk_cnt is None:
            return False

        sort_key = watched_megapool_sort_key(row)
        if prev_sort_key is not None and not (prev_sort_key < sort_key):
            return False
        prev_sort_key = sort_key
        seen_addrs.add(addr)

        if status == "exit_locked":
            still_locked += 1
            locked_dist_sum += dist_wei
            locked_proto_sum += proto_wei
        elif status == "unlocked_callable":
            unlocked_callable += 1
            callable_proto_sum += proto_wei
        elif status == "unlocked_swept":
            unlocked_swept += 1

        total_exiting += exiting_cnt
        total_pubkeys += pk_cnt

    if log_scan_blocks == 0 and unlock_events:
        return False

    prev_ev_key: tuple[int, int] | None = None
    bundled_burns = 0
    for ev in unlock_events:
        if not isinstance(ev, Mapping) or set(ev) != _UNLOCK_EVENT_KEYS:
            return False
        ev_blk = ev["block_number"]
        ev_log_idx = ev["log_index"]
        ev_tx = ev["tx_hash"]
        ev_mp = ev["megapool_address"]
        ev_eth = ev["eth_deposited_wei"]
        ev_bundled = ev["same_tx_burn_bundled"]
        if (
            not _is_nonneg_int(ev_blk)
            or not _is_nonneg_int(ev_log_idx)
            or log_from_block is None
            or log_to_block is None
            or not (log_from_block <= ev_blk <= log_to_block)
            or not _is_lower_hash32(ev_tx)
            or ev_tx == ZERO_HASH32
            or not _is_lower_addr(ev_mp)
            or ev_mp not in seen_addrs
            or not _is_nonneg_dec_str(ev_eth)
            or type(ev_bundled) is not bool
        ):
            return False
        ev_key = (ev_blk, ev_log_idx)
        if prev_ev_key is not None and not (prev_ev_key < ev_key):
            return False
        prev_ev_key = ev_key
        if ev_bundled:
            bundled_burns += 1

    expected_summary: dict[str, Any] = {
        "watched_count": len(watched_megapools),
        "still_exit_locked_count": still_locked,
        "unlocked_callable_count": unlocked_callable,
        "unlocked_swept_count": unlocked_swept,
        "total_exiting_validators": total_exiting,
        "total_pubkeys_captured": total_pubkeys,
        "total_locked_distributable_eth_wei": str(locked_dist_sum),
        "total_locked_protocol_share_eth_wei": str(locked_proto_sum),
        "total_callable_protocol_share_eth_wei": str(callable_proto_sum),
        "total_protocol_share_delta_wei": str(total_proto_delta),
        "unlock_deposit_events_observed": len(unlock_events),
        "unlock_same_tx_bundled_burns_observed": bundled_burns,
    }
    return dict(summary) == expected_summary


def verify_saturn_exit_unlock_report(payload: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-saturn-exit-unlock-probe.v1`` reports."""
    if not isinstance(payload, Mapping) or _contains_float(payload):
        return False
    if _has_unlocked_nested_authority(payload):
        return False
    if set(payload) != _REPORT_KEYS:
        return False
    if payload["schema"] != PROBE_SCHEMA:
        return False
    for flag, expected in _authority_flags().items():
        if payload[flag] is not expected:
            return False

    report_sha = payload["report_sha256"]
    if not _is_sha256(report_sha):
        return False
    body = {k: v for k, v in payload.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != report_sha:
        return False

    prov_checked = _verify_provenance(payload["provenance"], payload["evidence"])
    if prov_checked is None:
        return False
    (
        block_number,
        baseline_block_number,
        log_from_block,
        log_to_block,
        log_scan_blocks,
        mp_gas,
        max_pk,
    ) = prov_checked

    return _verify_body(
        payload["summary"],
        payload["watched_megapools"],
        payload["unlock_events"],
        block_number=block_number,
        baseline_block_number=baseline_block_number,
        log_from_block=log_from_block,
        log_to_block=log_to_block,
        log_scan_blocks=log_scan_blocks,
        megapool_gas_cost=mp_gas,
        max_pubkeys_per_megapool=max_pk,
    )


# ---------------------------------------------------------------------------
# Pure-integer deterministic Markdown formatter (zero floats)
# ---------------------------------------------------------------------------


def _fmt_signed_wei_eth(wei_str: str, *, decimals: int = 6) -> str:
    val = int(wei_str, 10)
    sign = "-" if val < 0 else "+" if val > 0 else ""
    mag = -val if val < 0 else val
    scale = 10 ** (18 - decimals)
    whole, rem = divmod(mag, WAD)
    frac = rem // scale
    return f"{sign}{whole:,}.{frac:0{decimals}d}"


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


def render_saturn_exit_unlock_markdown(report: Mapping[str, Any]) -> str:
    """Render deterministic zero-float Markdown report for a verified exit-unlock probe."""
    if not verify_saturn_exit_unlock_report(report):
        raise ValueError("cannot render Markdown for unverified saturn exit-unlock probe report")

    prov = report["provenance"]
    s = report["summary"]
    watched = report["watched_megapools"]
    unlock_events = report["unlock_events"]

    log_window = (
        f"`{prov['log_from_block']:,}..{prov['log_to_block']:,}` ({prov['log_scan_blocks']:,} blks)"
        if prov["log_scan_blocks"] > 0
        else "`none (0 blocks)`"
    )
    baseline_str = (
        f"`block {prov['baseline_block_number']:,}` (`{prov['baseline_scan_sha256'][:12]}...`)"
        if prov["baseline_block_number"] is not None
        else "`none (explicit watchlist)`"
    )

    lines = [
        "# Rocket Pool Saturn-1 Exit-Locked Megapool Unlock & Validator-Pubkey Monitor",
        "",
        (
            "> **Shadow Read-Only Evidence**: `execution_eligible=false`, "
            "`release_permitted=false`, `promotion_evaluated=false`, "
            "`counts_toward_direct_5bps_gate=false`, `rpc_cost_usd_micros=0`."
        ),
        "",
        "## 1. Provenance & Diff Window",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Schema | `{report['schema']}` |",
        f"| Report SHA-256 | `{report['report_sha256']}` |",
        f"| Chain ID | `{prov['chain_id']}` |",
        f"| RPC Endpoint (Redacted) | `{prov['rpc_url_redacted']}` |",
        (
            f"| RocketTokenRETH / Multicall3 | `{prov['reth_address']}` / "
            f"`{prov['multicall3_address']}` |"
        ),
        f"| Pinned Block | `{prov['block_number']:,}` (`{prov['block_hash']}`) |",
        f"| Block Timestamp | `{prov['block_timestamp']}` |",
        (
            f"| Base Fee per Gas | `{_fmt_wei_gwei(prov['base_fee_per_gas_wei'])} gwei` "
            f"(`{prov['base_fee_per_gas_wei']}` wei) |"
        ),
        f"| Baseline Saturn Scan | {baseline_str} |",
        f"| Unlock Log Window | {log_window} |",
        (
            f"| Megapool Gas / Validator Batch / Max Pubkeys | "
            f"`{prov['megapool_gas_cost']:,}` / `{prov['validator_batch_size']}` / "
            f"`{prov['max_pubkeys_per_megapool']}` |"
        ),
        (
            f"| RPC Requests / Cost | `{prov['requests_used']}` calls "
            f"(`{prov['rpc_cost_usd_micros']}` USD micros) |"
        ),
        f"| Evidence Digest SHA-256 | `{prov['evidence_digest_sha256']}` |",
        "",
        "## 2. Unlock Watchlist Summary",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Watched Megapools | `{s['watched_count']:,}` |",
        (
            f"| Still Exit-Locked / Unlocked Callable / Unlocked Swept | "
            f"`{s['still_exit_locked_count']:,}` / `{s['unlocked_callable_count']:,}` / "
            f"`{s['unlocked_swept_count']:,}` |"
        ),
        (
            f"| Exiting Validators / BLS Pubkeys Captured | "
            f"`{s['total_exiting_validators']:,}` / `{s['total_pubkeys_captured']:,}` |"
        ),
        (
            f"| Locked Distributable / Protocol Share ETH | "
            f"`{_fmt_wei_eth(s['total_locked_distributable_eth_wei'])} ETH` / "
            f"`{_fmt_wei_eth(s['total_locked_protocol_share_eth_wei'])} ETH` |"
        ),
        (
            f"| Callable Protocol Share ETH | "
            f"`{_fmt_wei_eth(s['total_callable_protocol_share_eth_wei'])} ETH` |"
        ),
        (
            f"| Total Protocol Share Delta vs Baseline | "
            f"`{_fmt_signed_wei_eth(s['total_protocol_share_delta_wei'])} ETH` |"
        ),
        (
            f"| Unlock Deposit Events / Same-Tx Burn Bundled | "
            f"`{s['unlock_deposit_events_observed']:,}` / "
            f"`{s['unlock_same_tx_bundled_burns_observed']:,}` |"
        ),
        "",
        "## 3. Watched Megapools (Ranked by Unlock Imminence)",
        "",
    ]

    if watched:
        lines.extend(
            [
                (
                    "| Rank | Status | Megapool | Exiting / Locked / Total | "
                    "Protocol Share | Delta vs Baseline | Velocity (/1k blks) | "
                    "Breakeven Base Fee | Pubkeys |"
                ),
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for rank, row in enumerate(watched, start=1):
            pk_captured = sum(1 for v in row["exiting_validators"] if v["pubkey_hex"] is not None)
            delta_txt = (
                "N/A"
                if row["protocol_share_delta_wei"] is None
                else f"{_fmt_signed_wei_eth(row['protocol_share_delta_wei'])} ETH"
            )
            vel_txt = (
                "N/A"
                if row["protocol_share_per_1000_blocks_wei"] is None
                else f"{_fmt_signed_wei_eth(row['protocol_share_per_1000_blocks_wei'])} ETH"
            )
            lines.append(
                f"| {rank} | `{row['status']}` | `{row['address']}` | "
                f"`{row['exiting_validator_count']:,}` / `{row['locked_validator_count']:,}` / "
                f"`{row['validator_count']:,}` | "
                f"`{_fmt_wei_eth(row['protocol_share_eth_wei'])} ETH` | "
                f"`{delta_txt}` | `{vel_txt}` | "
                f"`{_fmt_wei_gwei(row['breakeven_base_fee_wei'])} gwei` | "
                f"`{pk_captured}/{len(row['exiting_validators'])}` |"
            )
    else:
        lines.append("_No watched Megapools._")

    lines.extend(["", "## 4. Observed Unlock Deposit Events", ""])
    if unlock_events:
        lines.extend(
            [
                "| Block | Log Index | Megapool | ETH Deposited | Same-Tx Burn Bundled | Tx Hash |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
        )
        lines.extend(
            f"| `{ev['block_number']:,}` | `{ev['log_index']}` | `{ev['megapool_address']}` | "
            f"`{_fmt_wei_eth(ev['eth_deposited_wei'])} ETH` | "
            f"`{ev['same_tx_burn_bundled']}` | `{ev['tx_hash']}` |"
            for ev in unlock_events
        )
    else:
        lines.append("_No unlock EtherDeposited events observed in scan window._")

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Bounded read-only Ethereum Mainnet Saturn-1 exit-locked Megapool unlock & "
            "validator-pubkey monitor."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--rpc-url",
        default=DEFAULT_RPC_URL,
        help=f"Plain HTTPS Mainnet JSON-RPC URL (default {DEFAULT_RPC_URL}).",
    )
    parser.add_argument(
        "--ledger-path",
        type=Path,
        required=True,
        help="Original SQLite RpcBudget ledger path (reserved before I/O, never refunded).",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        required=True,
        help="New output path for sealed canonical JSON report (refuses overwrite & symlinks).",
    )
    parser.add_argument(
        "--output-md",
        type=Path,
        default=None,
        help="Optional new output path for deterministic zero-float Markdown report.",
    )
    parser.add_argument(
        "--saturn-scan-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed oasis.reth-saturn-inflow-scan.v1 report providing exit-locked "
            "Megapool watchlist and baseline diff state."
        ),
    )
    parser.add_argument(
        "--megapools",
        default=None,
        help="Optional comma-separated explicit Megapool 0x addresses (deduplicated with scan).",
    )
    parser.add_argument(
        "--to-block",
        type=int,
        default=None,
        help="Optional pinned confirmed block number (must be <= head - confirmations).",
    )
    parser.add_argument(
        "--from-block",
        type=int,
        default=None,
        help="Optional explicit log-scan start block (must satisfy span <= max-lookback-blocks).",
    )
    parser.add_argument(
        "--max-lookback-blocks",
        type=int,
        default=DEFAULT_MAX_LOOKBACK_BLOCKS,
        help=(
            f"Maximum log-scan lookback blocks ({MIN_MAX_LOOKBACK_BLOCKS}.."
            f"{MAX_MAX_LOOKBACK_BLOCKS}, default {DEFAULT_MAX_LOOKBACK_BLOCKS})."
        ),
    )
    parser.add_argument(
        "--chunk-blocks",
        type=int,
        default=DEFAULT_CHUNK_BLOCKS,
        help=(
            f"Block chunk size per eth_getLogs call ({MIN_CHUNK_BLOCKS}..{MAX_CHUNK_BLOCKS}, "
            f"default {DEFAULT_CHUNK_BLOCKS})."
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
        "--megapool-batch-size",
        type=int,
        default=DEFAULT_MEGAPOOL_BATCH_SIZE,
        help=(
            f"Megapools per Multicall3 state batch ({MIN_MEGAPOOL_BATCH_SIZE}.."
            f"{MAX_MEGAPOOL_BATCH_SIZE}, default {DEFAULT_MEGAPOOL_BATCH_SIZE})."
        ),
    )
    parser.add_argument(
        "--validator-batch-size",
        type=int,
        default=DEFAULT_VALIDATOR_BATCH_SIZE,
        help=(
            f"Validators per Multicall3 getValidatorInfo batch ({MIN_VALIDATOR_BATCH_SIZE}.."
            f"{MAX_VALIDATOR_BATCH_SIZE}, default {DEFAULT_VALIDATOR_BATCH_SIZE})."
        ),
    )
    parser.add_argument(
        "--max-pubkeys-per-megapool",
        type=int,
        default=DEFAULT_MAX_PUBKEYS_PER_MEGAPOOL,
        help=(
            f"Maximum exiting/locked validator BLS pubkeys fetched per Megapool "
            f"({MIN_MAX_PUBKEYS_PER_MEGAPOOL}..{MAX_MAX_PUBKEYS_PER_MEGAPOOL}, "
            f"default {DEFAULT_MAX_PUBKEYS_PER_MEGAPOOL})."
        ),
    )
    parser.add_argument(
        "--megapool-gas-cost",
        type=int,
        default=DEFAULT_MEGAPOOL_GAS_COST,
        help=(
            f"Empirical RocketMegapool.distribute() gas cost ({MIN_MEGAPOOL_GAS_COST}.."
            f"{MAX_MEGAPOOL_GAS_COST}, default {DEFAULT_MEGAPOOL_GAS_COST})."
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
        _preflight_exclusive_output(args.output_json, "--output-json")
        out_resolved = args.output_json.resolve(strict=False)
        ledger_resolved = args.ledger_path.resolve(strict=False)
        if ledger_resolved == out_resolved:
            raise ValueError("--ledger-path must differ from --output-json")
        if args.output_md is not None:
            md_resolved = args.output_md.resolve(strict=False)
            if md_resolved in (out_resolved, ledger_resolved):
                raise ValueError("--output-md must differ from --output-json and --ledger-path")
            _preflight_exclusive_output(args.output_md, "--output-md")

        explicit_megapools = (
            parse_megapool_addresses(args.megapools) if args.megapools is not None else []
        )

        report = probe_saturn_exit_unlocks(
            ledger_path=args.ledger_path,
            saturn_scan_json=args.saturn_scan_json,
            megapools=explicit_megapools,
            rpc_url=args.rpc_url,
            to_block=args.to_block,
            from_block=args.from_block,
            max_lookback_blocks=args.max_lookback_blocks,
            chunk_blocks=args.chunk_blocks,
            confirmations=args.confirmations,
            megapool_batch_size=args.megapool_batch_size,
            validator_batch_size=args.validator_batch_size,
            max_pubkeys_per_megapool=args.max_pubkeys_per_megapool,
            megapool_gas_cost=args.megapool_gas_cost,
            max_requests=args.max_requests,
            min_interval_ms=args.min_interval_ms,
            http_timeout_s=args.http_timeout_s,
            http_post=http_post,
            clock=clock,
            sleep_ms=sleep_ms,
        )
        markdown_text = (
            render_saturn_exit_unlock_markdown(report) if args.output_md is not None else None
        )
        write_exclusive_canonical_json(args.output_json, report)
        if args.output_md is not None and markdown_text is not None:
            write_exclusive_markdown(args.output_md, markdown_text)
    except UnlockProbeFault as exc:
        print(f"unlock probe fault ({exc.stage}/{exc.error_type}): {exc.detail}", file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    prov = report["provenance"]
    s = report["summary"]
    print(
        json.dumps(
            {
                "schema": report["schema"],
                "output_json": str(args.output_json),
                "output_md": None if args.output_md is None else str(args.output_md),
                "block_number": prov["block_number"],
                "requests_used": prov["requests_used"],
                "watched_count": s["watched_count"],
                "still_exit_locked_count": s["still_exit_locked_count"],
                "unlocked_callable_count": s["unlocked_callable_count"],
                "unlocked_swept_count": s["unlocked_swept_count"],
                "total_exiting_validators": s["total_exiting_validators"],
                "total_pubkeys_captured": s["total_pubkeys_captured"],
                "total_locked_protocol_share_eth_wei": s["total_locked_protocol_share_eth_wei"],
                "total_callable_protocol_share_eth_wei": s["total_callable_protocol_share_eth_wei"],
                "total_protocol_share_delta_wei": s["total_protocol_share_delta_wei"],
                "unlock_deposit_events_observed": s["unlock_deposit_events_observed"],
                "unlock_same_tx_bundled_burns_observed": s["unlock_same_tx_bundled_burns_observed"],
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
