#!/usr/bin/env python3
"""Bounded read-only Ethereum Mainnet RocketDepositPool.DepositReceived 0d shadow probe.

Observes live confirmed Mainnet ``RocketDepositPool`` ``DepositReceived`` inflows and subsequent
``RocketTokenRETH`` ``TokensBurned`` events over a bounded confirmed block window, dynamically
resolving the current ``RocketDepositPool`` address via ``RocketStorage.getAddress(bytes32)`` at
the pinned ``to_block`` (never hardcoding stale pre-Houston addresses).

Security & authority invariants:
- Observation only: ZERO private keys, ZERO signing, ZERO broadcasts, ZERO paid RPC
  (``rpc_cost_usd_micros: 0``), never reads ``.env``.
- Every JSON-RPC call is reserved BEFORE I/O on an original SQLite ``RpcBudget`` ledger and never
  refunded; worst-case requests are checked before any network I/O.
- Single-shot stop (ZERO retries) on the first HTTP 429, non-200 HTTP status, JSON-RPC error,
  transport error, reorg/removed log, or malformed payload.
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
from eth_hash.auto import keccak

# Keep the direct script entry point usable outside the repository working directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc import reth_public
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget

PROBE_SCHEMA: Final[str] = "oasis.reth-deposit-pool-inflow-probe.v1"
CHAIN_ID: Final[int] = 1
DEFAULT_RPC_URL: Final[str] = "https://ethereum-rpc.publicnode.com"
SOURCE_ALIAS: Final[str] = "publicnode"

# Canonical Ethereum Mainnet Rocket Pool contracts & ABI selectors/topics.
ROCKET_STORAGE_ADDRESS: Final[str] = "0x1d8f8f00cfa6758d7be78336684788fb0ee0fa46"
RETH_TOKEN_ADDRESS: Final[str] = "0xae78736cd615f374d3085123a210448e74fc6393"
ZERO_ADDRESS: Final[str] = "0x0000000000000000000000000000000000000000"
ZERO_HASH32: Final[str] = "0x" + "0" * 64

DEPOSIT_POOL_STORAGE_KEY: Final[str] = "0x" + keccak(b"contract.addressrocketDepositPool").hex()
SEL_GET_ADDRESS: Final[str] = "0x" + keccak(b"getAddress(bytes32)")[:4].hex()
SEL_GET_BALANCE: Final[str] = "0x" + keccak(b"getBalance()")[:4].hex()
SEL_GET_EXCESS_BALANCE: Final[str] = "0x" + keccak(b"getExcessBalance()")[:4].hex()
SEL_GET_TOTAL_COLLATERAL: Final[str] = "0x" + keccak(b"getTotalCollateral()")[:4].hex()
SEL_GET_EXCHANGE_RATE: Final[str] = "0x" + keccak(b"getExchangeRate()")[:4].hex()

DEPOSIT_RECEIVED_TOPIC0: Final[str] = (
    "0x" + keccak(b"DepositReceived(address,uint256,uint256)").hex()
)
TOKENS_BURNED_TOPIC0: Final[str] = (
    "0x" + keccak(b"TokensBurned(address,uint256,uint256,uint256)").hex()
)

WAD: Final[int] = 10**18
BPS_SCALE: Final[int] = 10_000

DEFAULT_LOOKBACK_BLOCKS: Final[int] = 2_000
MIN_LOOKBACK_BLOCKS: Final[int] = 1
MAX_LOOKBACK_BLOCKS: Final[int] = 20_000

DEFAULT_CHUNK_BLOCKS: Final[int] = 500
MIN_CHUNK_BLOCKS: Final[int] = 1
MAX_CHUNK_BLOCKS: Final[int] = 2_000

DEFAULT_CONFIRMATIONS: Final[int] = 12
MIN_CONFIRMATIONS: Final[int] = 0
MAX_CONFIRMATIONS: Final[int] = 100

DEFAULT_MAX_REQUESTS: Final[int] = 60
MIN_MAX_REQUESTS: Final[int] = 10
MAX_MAX_REQUESTS: Final[int] = 500

DEFAULT_MAX_LAG_BLOCKS: Final[int] = 50
MIN_MAX_LAG_BLOCKS: Final[int] = 1
MAX_MAX_LAG_BLOCKS: Final[int] = 500

DEFAULT_WHALE_THRESHOLD_ETH_WEI: Final[int] = 1_000_000_000_000_000_000
DEFAULT_MIN_INTERVAL_MS: Final[int] = 150
MAX_MIN_INTERVAL_MS: Final[int] = 60_000
DEFAULT_HTTP_TIMEOUT_S: Final[int] = 30
MAX_RESPONSE_BYTES: Final[int] = 32 * 1024 * 1024
MAX_RETAINED_DEPOSITS: Final[int] = 500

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
        "current_state",
        "deposit_summary",
        "capture_lag_summary",
        "deposits",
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
        "deposit_pool_address",
        "reth_address",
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
_CURRENT_STATE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "deposit_pool_balance_wei",
        "deposit_pool_excess_balance_wei",
        "reth_total_collateral_wei",
        "exchange_rate_wad",
        "max_burnable_reth_wei",
    }
)
_DEPOSIT_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "total_deposits",
        "whale_deposits_ge_threshold",
        "whale_threshold_eth_wei",
        "total_deposit_eth_wei",
        "median_deposit_eth_wei",
        "max_deposit_eth_wei",
        "total_burns_in_window",
        "total_burn_eth_wei",
    }
)
_CAPTURE_LAG_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "max_lag_blocks",
        "paired_deposits",
        "unpaired_beyond_horizon",
        "paired_same_block_h0",
        "paired_within_1_block",
        "paired_within_5_blocks",
        "same_block_backrun_share_bps",
        "within_1_block_capture_share_bps",
        "within_5_block_capture_share_bps",
        "whale_paired_same_block_h0",
        "whale_same_block_share_bps",
        "lag_blocks_stats",
    }
)
_LAG_QUANTILE_KEYS: Final[frozenset[str]] = frozenset({"n", "min", "p25", "median", "p75", "max"})
_DEPOSIT_ROW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "block_number",
        "block_hash",
        "tx_hash",
        "tx_index",
        "log_index",
        "from_address",
        "amount_eth_wei",
        "event_time",
        "is_whale",
        "paired",
        "lag_blocks",
        "paired_burn_block",
        "paired_burn_tx_hash",
        "paired_burn_tx_index",
        "paired_burn_log_index",
        "paired_burn_eth_wei",
        "paired_burn_reth_wei",
        "paired_burner",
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
    """Single-shot stop fault for the read-only deposit pool shadow probe."""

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
        dir=parent, prefix=".tmp-deposit-probe-", suffix=suffix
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
# Pure-integer scalar, hex, ABI, log, and statistical helpers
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


def decode_abi_uint256(result: object, label: str) -> int:
    """Decode one 32-byte ABI-encoded uint256 word from an ``eth_call`` hex result."""
    if type(result) is not str or _WORD32_RE.fullmatch(result) is None:
        raise MalformedResponse(f"{label} must return a single 32-byte hex word")
    return int(result, 16)


def decode_abi_address(result: object, label: str) -> str:
    """Decode one 32-byte ABI-encoded address word; reject nonzero high padding bytes."""
    if type(result) is not str or _WORD32_RE.fullmatch(result) is None:
        raise MalformedResponse(f"{label} must return a single 32-byte hex word")
    lowered = result.lower()
    if lowered[2:26] != "0" * 24:
        raise MalformedResponse(f"{label} ABI address has nonzero upper 12 bytes")
    return "0x" + lowered[26:]


def decode_deposit_received_log(log: object, expected_pool_address: str) -> dict[str, Any]:
    """Decode one ``RocketDepositPool.DepositReceived`` log; fail closed on removed/malformed."""
    if not isinstance(log, dict):
        raise MalformedResponse("DepositReceived log must be an object")
    if "removed" in log and log["removed"] is not False:
        raise MalformedResponse("removed (reorged) DepositReceived log rejected")
    if _parse_address(log.get("address"), "log.address") != expected_pool_address:
        raise MalformedResponse("DepositReceived log address mismatch")
    topics = log.get("topics")
    if not isinstance(topics, list) or len(topics) != 2:
        raise MalformedResponse("DepositReceived log must have exactly two topics")
    if _parse_hash32(topics[0], "topic0") != DEPOSIT_RECEIVED_TOPIC0:
        raise MalformedResponse("log topic0 is not DepositReceived")
    topic1 = _parse_hash32(topics[1], "topic1")
    if topic1[2:26] != "0" * 24:
        raise MalformedResponse("DepositReceived from topic has nonzero high bytes")
    data = log.get("data")
    if type(data) is not str or _DATA64_RE.fullmatch(data) is None:
        raise MalformedResponse("DepositReceived data must be two 32-byte words")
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


def compute_max_burnable_reth_wei(reth_total_collateral_wei: int, exchange_rate_wad: int) -> int:
    """Return exact integer floor ``(reth_total_collateral_wei * 10**18) // exchange_rate_wad``."""
    if not _is_nonneg_int(reth_total_collateral_wei) or not _is_pos_int(exchange_rate_wad):
        raise ValueError("collateral must be >= 0 and exchange_rate_wad must be >= 1")
    return (reth_total_collateral_wei * WAD) // exchange_rate_wad


# ---------------------------------------------------------------------------
# Pure-integer deposit-to-burn capture-lag & survival analysis
# ---------------------------------------------------------------------------


def analyze_deposit_burn_pairing(
    deposits: Sequence[Mapping[str, Any]],
    burns: Sequence[Mapping[str, Any]],
    *,
    max_lag_blocks: int,
    whale_threshold_eth_wei: int,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """Pair each deposit with the first subsequent burn within ``max_lag_blocks``."""
    if not (
        type(max_lag_blocks) is int and MIN_MAX_LAG_BLOCKS <= max_lag_blocks <= MAX_MAX_LAG_BLOCKS
    ):
        raise ValueError(
            f"max_lag_blocks must be an integer in {MIN_MAX_LAG_BLOCKS}..{MAX_MAX_LAG_BLOCKS}"
        )
    if not _is_pos_int(whale_threshold_eth_wei):
        raise ValueError("whale_threshold_eth_wei must be a positive integer")

    ordered_deposits = sorted(
        deposits, key=lambda d: (d["block_number"], d["tx_index"], d["log_index"])
    )
    ordered_burns = sorted(burns, key=lambda b: (b["block_number"], b["tx_index"], b["log_index"]))
    burn_keys = [(b["block_number"], b["tx_index"], b["log_index"]) for b in ordered_burns]

    total_deposits = len(ordered_deposits)
    whale_deposits = 0
    deposit_amounts: list[int] = []
    total_deposit_eth_wei = 0

    paired_deposits = 0
    unpaired_beyond_horizon = 0
    paired_same_block_h0 = 0
    paired_within_1_block = 0
    paired_within_5_blocks = 0
    whale_paired_same_block_h0 = 0
    lags: list[int] = []

    deposit_rows: list[dict[str, Any]] = []

    for dep in ordered_deposits:
        amount = dep["amount_eth_wei"]
        is_whale = amount >= whale_threshold_eth_wei
        if is_whale:
            whale_deposits += 1
        deposit_amounts.append(amount)
        total_deposit_eth_wei += amount

        pos_d = (dep["block_number"], dep["tx_index"], dep["log_index"])
        idx = bisect.bisect_right(burn_keys, pos_d)

        paired = False
        lag_blocks: int | None = None
        paired_burn_block: int | None = None
        paired_burn_tx_hash: str | None = None
        paired_burn_tx_index: int | None = None
        paired_burn_log_index: int | None = None
        paired_burn_eth_wei: str | None = None
        paired_burn_reth_wei: str | None = None
        paired_burner: str | None = None

        if idx < len(ordered_burns):
            cand = ordered_burns[idx]
            delta = cand["block_number"] - dep["block_number"]
            if 0 <= delta <= max_lag_blocks:
                paired = True
                lag_blocks = delta
                paired_burn_block = cand["block_number"]
                paired_burn_tx_hash = cand["tx_hash"]
                paired_burn_tx_index = cand["tx_index"]
                paired_burn_log_index = cand["log_index"]
                paired_burn_eth_wei = str(cand["eth_wei"])
                paired_burn_reth_wei = str(cand["reth_wei"])
                paired_burner = cand["burner"]

                paired_deposits += 1
                lags.append(delta)
                if delta == 0:
                    paired_same_block_h0 += 1
                    if is_whale:
                        whale_paired_same_block_h0 += 1
                if delta <= 1:
                    paired_within_1_block += 1
                if delta <= 5:
                    paired_within_5_blocks += 1

        if not paired:
            unpaired_beyond_horizon += 1

        if len(deposit_rows) < MAX_RETAINED_DEPOSITS:
            deposit_rows.append(
                {
                    "block_number": dep["block_number"],
                    "block_hash": dep["block_hash"],
                    "tx_hash": dep["tx_hash"],
                    "tx_index": dep["tx_index"],
                    "log_index": dep["log_index"],
                    "from_address": dep["from_address"],
                    "amount_eth_wei": str(amount),
                    "event_time": dep["event_time"],
                    "is_whale": is_whale,
                    "paired": paired,
                    "lag_blocks": lag_blocks,
                    "paired_burn_block": paired_burn_block,
                    "paired_burn_tx_hash": paired_burn_tx_hash,
                    "paired_burn_tx_index": paired_burn_tx_index,
                    "paired_burn_log_index": paired_burn_log_index,
                    "paired_burn_eth_wei": paired_burn_eth_wei,
                    "paired_burn_reth_wei": paired_burn_reth_wei,
                    "paired_burner": paired_burner,
                }
            )

    median_dep = _lower_median(deposit_amounts)
    max_dep = max(deposit_amounts) if deposit_amounts else None
    total_burns_in_window = len(ordered_burns)
    total_burn_eth_wei = sum(b["eth_wei"] for b in ordered_burns)

    deposit_summary: dict[str, Any] = {
        "total_deposits": total_deposits,
        "whale_deposits_ge_threshold": whale_deposits,
        "whale_threshold_eth_wei": str(whale_threshold_eth_wei),
        "total_deposit_eth_wei": str(total_deposit_eth_wei),
        "median_deposit_eth_wei": None if median_dep is None else str(median_dep),
        "max_deposit_eth_wei": None if max_dep is None else str(max_dep),
        "total_burns_in_window": total_burns_in_window,
        "total_burn_eth_wei": str(total_burn_eth_wei),
    }
    capture_lag_summary: dict[str, Any] = {
        "max_lag_blocks": max_lag_blocks,
        "paired_deposits": paired_deposits,
        "unpaired_beyond_horizon": unpaired_beyond_horizon,
        "paired_same_block_h0": paired_same_block_h0,
        "paired_within_1_block": paired_within_1_block,
        "paired_within_5_blocks": paired_within_5_blocks,
        "same_block_backrun_share_bps": _share_bps(paired_same_block_h0, total_deposits),
        "within_1_block_capture_share_bps": _share_bps(paired_within_1_block, total_deposits),
        "within_5_block_capture_share_bps": _share_bps(paired_within_5_blocks, total_deposits),
        "whale_paired_same_block_h0": whale_paired_same_block_h0,
        "whale_same_block_share_bps": _share_bps(whale_paired_same_block_h0, whale_deposits),
        "lag_blocks_stats": _integer_quantiles(lags),
    }
    return deposit_summary, capture_lag_summary, deposit_rows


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


def _validate_probe_params(
    *,
    rpc_url: str,
    lookback_blocks: int,
    chunk_blocks: int,
    confirmations: int,
    max_requests: int,
    max_lag_blocks: int,
    whale_threshold_eth_wei: int,
    min_interval_ms: int,
) -> str:
    redacted_url = redact_rpc_url(rpc_url)
    checks: tuple[tuple[str, object, int, int], ...] = (
        ("lookback_blocks", lookback_blocks, MIN_LOOKBACK_BLOCKS, MAX_LOOKBACK_BLOCKS),
        ("chunk_blocks", chunk_blocks, MIN_CHUNK_BLOCKS, MAX_CHUNK_BLOCKS),
        ("confirmations", confirmations, MIN_CONFIRMATIONS, MAX_CONFIRMATIONS),
        ("max_requests", max_requests, MIN_MAX_REQUESTS, MAX_MAX_REQUESTS),
        ("max_lag_blocks", max_lag_blocks, MIN_MAX_LAG_BLOCKS, MAX_MAX_LAG_BLOCKS),
        ("min_interval_ms", min_interval_ms, 0, MAX_MIN_INTERVAL_MS),
    )
    for label, value, low, high in checks:
        if type(value) is not int or not (low <= value <= high):
            raise ValueError(f"{label} must be an integer in {low}..{high}")
    if not _is_pos_int(whale_threshold_eth_wei):
        raise ValueError("whale_threshold_eth_wei must be a positive integer")
    return redacted_url


def _prepare_ledger(
    *,
    ledger_path: Path,
    allow_existing_ledger: bool,
    policy: BudgetPolicy,
) -> None:
    _reject_symlink_ancestors(ledger_path, "--ledger")
    if ledger_path.is_symlink():
        raise ValueError(f"refusing symlink ledger: {ledger_path}")
    if ledger_path.exists():
        if not allow_existing_ledger:
            raise FileExistsError(f"refusing to reuse or overwrite sibling ledger: {ledger_path}")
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


def worst_case_probe_requests(
    *, lookback_blocks: int, chunk_blocks: int, confirmations: int
) -> int:
    """Return exact worst-case RPC call count for a complete probe run."""
    chunks = (lookback_blocks + chunk_blocks - 1) // chunk_blocks
    block_calls = 2 if confirmations > 0 else 1
    # eth_chainId(1) + block(1..2) + getAddress(1) + 4 state calls + 2 * chunks eth_getLogs
    return 1 + block_calls + 1 + 4 + 2 * chunks


def seal_probe_report(body: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` over all fields except ``report_sha256``."""
    stripped = {k: v for k, v in body.items() if k != "report_sha256"}
    if _contains_float(stripped):
        raise ValueError("cannot seal report containing floats")
    digest = sha256_hex(canonical_json(stripped))
    return {**stripped, "report_sha256": digest}


def run_deposit_pool_probe(
    *,
    ledger_path: Path,
    allow_existing_ledger: bool = False,
    rpc_url: str = DEFAULT_RPC_URL,
    lookback_blocks: int = DEFAULT_LOOKBACK_BLOCKS,
    chunk_blocks: int = DEFAULT_CHUNK_BLOCKS,
    confirmations: int = DEFAULT_CONFIRMATIONS,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    max_lag_blocks: int = DEFAULT_MAX_LAG_BLOCKS,
    whale_threshold_eth_wei: int = DEFAULT_WHALE_THRESHOLD_ETH_WEI,
    min_interval_ms: int = DEFAULT_MIN_INTERVAL_MS,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep_ms: Callable[[int], None] = _sleep_ms,
) -> dict[str, Any]:
    """Execute the bounded read-only Mainnet DepositReceived shadow probe and return sealed JSON."""
    redacted_url = _validate_probe_params(
        rpc_url=rpc_url,
        lookback_blocks=lookback_blocks,
        chunk_blocks=chunk_blocks,
        confirmations=confirmations,
        max_requests=max_requests,
        max_lag_blocks=max_lag_blocks,
        whale_threshold_eth_wei=whale_threshold_eth_wei,
        min_interval_ms=min_interval_ms,
    )
    needed = worst_case_probe_requests(
        lookback_blocks=lookback_blocks,
        chunk_blocks=chunk_blocks,
        confirmations=confirmations,
    )
    if not allow_existing_ledger and max_requests < needed:
        raise ProbeFault(
            "preflight",
            "BudgetRefused",
            f"max_requests ({max_requests}) below worst-case required ({needed})",
            requests_used=0,
            evidence=(),
        )
    policy = BudgetPolicy(SOURCE_ALIAS, max_requests, min_interval_ms)
    _prepare_ledger(
        ledger_path=ledger_path,
        allow_existing_ledger=allow_existing_ledger,
        policy=policy,
    )

    owned_client: httpx.Client | None = None
    if http_post is None:
        owned_client, active_post = make_http_post(DEFAULT_HTTP_TIMEOUT_S)
    else:
        active_post = http_post

    rpc = _ProbeRpc(ledger_path, rpc_url, policy, active_post, clock, sleep_ms)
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

        to_block = head_number - confirmations
        if to_block < 0:
            raise ProbeFault(
                "confirmed_block",
                "WindowAheadOfHead",
                f"head {head_number} below confirmations {confirmations}",
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )
        if confirmations == 0:
            to_block_hash = head_hash
            to_block_timestamp = head_timestamp
        else:
            raw_confirmed = rpc.call(
                "confirmed_block", "eth_getBlockByNumber", [hex(to_block), False]
            )
            try:
                _, to_block_hash, to_block_timestamp = _parse_block_header(
                    raw_confirmed, expected_number=to_block
                )
            except MalformedResponse as exc:
                raise ProbeFault(
                    "confirmed_block",
                    "MalformedResponse",
                    str(exc),
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                ) from exc

        from_block = max(0, to_block - lookback_blocks + 1)
        block_span = to_block - from_block + 1
        pinned_tag = hex(to_block)

        # 2. Dynamically resolve RocketDepositPool via RocketStorage.getAddress at to_block.
        get_addr_calldata = SEL_GET_ADDRESS + DEPOSIT_POOL_STORAGE_KEY[2:]
        raw_pool_word = rpc.call(
            "resolve_deposit_pool",
            "eth_call",
            [{"to": ROCKET_STORAGE_ADDRESS, "data": get_addr_calldata}, pinned_tag],
        )
        try:
            deposit_pool_address = decode_abi_address(raw_pool_word, "RocketStorage.getAddress")
        except MalformedResponse as exc:
            raise ProbeFault(
                "resolve_deposit_pool",
                "MalformedResponse",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc
        if deposit_pool_address == ZERO_ADDRESS:
            raise ProbeFault(
                "resolve_deposit_pool",
                "ZeroDepositPoolAddress",
                "RocketStorage.getAddress resolved 0x0000...0000 for rocketDepositPool",
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )

        # 3. Query pinned to_block state on RocketDepositPool & RocketTokenRETH.
        raw_dp_bal = rpc.call(
            "state_deposit_pool_balance",
            "eth_call",
            [{"to": deposit_pool_address, "data": SEL_GET_BALANCE}, pinned_tag],
        )
        raw_dp_excess = rpc.call(
            "state_deposit_pool_excess",
            "eth_call",
            [{"to": deposit_pool_address, "data": SEL_GET_EXCESS_BALANCE}, pinned_tag],
        )
        raw_collateral = rpc.call(
            "state_reth_collateral",
            "eth_call",
            [{"to": RETH_TOKEN_ADDRESS, "data": SEL_GET_TOTAL_COLLATERAL}, pinned_tag],
        )
        raw_rate = rpc.call(
            "state_reth_exchange_rate",
            "eth_call",
            [{"to": RETH_TOKEN_ADDRESS, "data": SEL_GET_EXCHANGE_RATE}, pinned_tag],
        )
        try:
            dp_balance_wei = decode_abi_uint256(raw_dp_bal, "RocketDepositPool.getBalance")
            dp_excess_wei = decode_abi_uint256(raw_dp_excess, "RocketDepositPool.getExcessBalance")
            reth_collateral_wei = decode_abi_uint256(
                raw_collateral, "RocketTokenRETH.getTotalCollateral"
            )
            exchange_rate_wad = decode_abi_uint256(raw_rate, "RocketTokenRETH.getExchangeRate")
            if exchange_rate_wad == 0:
                raise MalformedResponse("RocketTokenRETH.getExchangeRate returned zero")
        except MalformedResponse as exc:
            raise ProbeFault(
                "pinned_state",
                "MalformedResponse",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc

        max_burnable_reth_wei = compute_max_burnable_reth_wei(
            reth_collateral_wei, exchange_rate_wad
        )

        # 4. Chunked eth_getLogs for DepositReceived & TokensBurned across [from_block, to_block].
        block_hashes: dict[int, str] = {to_block: to_block_hash}
        seen_deposit_keys: set[tuple[str, int]] = set()
        seen_burn_keys: set[tuple[str, int]] = set()
        deposits_parsed: list[dict[str, Any]] = []
        burns_parsed: list[dict[str, Any]] = []

        cursor = from_block
        while cursor <= to_block:
            chunk_end = min(cursor + chunk_blocks - 1, to_block)
            raw_dep_logs = rpc.call(
                "logs_deposit_received",
                "eth_getLogs",
                [
                    {
                        "address": deposit_pool_address,
                        "topics": [DEPOSIT_RECEIVED_TOPIC0],
                        "fromBlock": hex(cursor),
                        "toBlock": hex(chunk_end),
                    }
                ],
            )
            if not isinstance(raw_dep_logs, list):
                raise ProbeFault(
                    "logs_deposit_received",
                    "MalformedResponse",
                    "eth_getLogs result must be a list",
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                )
            try:
                for item in raw_dep_logs:
                    dep = decode_deposit_received_log(item, deposit_pool_address)
                    if not (cursor <= dep["block_number"] <= chunk_end):
                        raise MalformedResponse("DepositReceived log outside requested chunk")
                    dedup_key = (dep["tx_hash"], dep["log_index"])
                    if dedup_key in seen_deposit_keys:
                        raise MalformedResponse("duplicate DepositReceived log")
                    known_hash = block_hashes.get(dep["block_number"])
                    if known_hash is not None and known_hash != dep["block_hash"]:
                        raise MalformedResponse(
                            "conflicting blockHash across logs (possible reorg)"
                        )
                    block_hashes[dep["block_number"]] = dep["block_hash"]
                    seen_deposit_keys.add(dedup_key)
                    deposits_parsed.append(dep)
            except MalformedResponse as exc:
                raise ProbeFault(
                    "logs_deposit_received",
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
    finally:
        if owned_client is not None:
            owned_client.close()

    deposit_summary, capture_lag_summary, deposit_rows = analyze_deposit_burn_pairing(
        deposits_parsed,
        burns_parsed,
        max_lag_blocks=max_lag_blocks,
        whale_threshold_eth_wei=whale_threshold_eth_wei,
    )

    evidence_list = list(rpc.evidence)
    evidence_digest = sha256_hex(canonical_json(evidence_list))
    provenance: dict[str, Any] = {
        "chain_id": CHAIN_ID,
        "rpc_url_redacted": redacted_url,
        "rocket_storage_address": ROCKET_STORAGE_ADDRESS,
        "deposit_pool_address": deposit_pool_address,
        "reth_address": RETH_TOKEN_ADDRESS,
        "from_block": from_block,
        "to_block": to_block,
        "to_block_hash": to_block_hash,
        "to_block_timestamp": to_block_timestamp,
        "block_span": block_span,
        "requests_used": rpc.count,
        "rpc_cost_usd_micros": 0,
        "evidence_count": len(evidence_list),
        "evidence_digest_sha256": evidence_digest,
    }
    current_state: dict[str, Any] = {
        "deposit_pool_balance_wei": str(dp_balance_wei),
        "deposit_pool_excess_balance_wei": str(dp_excess_wei),
        "reth_total_collateral_wei": str(reth_collateral_wei),
        "exchange_rate_wad": str(exchange_rate_wad),
        "max_burnable_reth_wei": str(max_burnable_reth_wei),
    }

    report = seal_probe_report(
        {
            "schema": PROBE_SCHEMA,
            "provenance": provenance,
            "current_state": current_state,
            "deposit_summary": deposit_summary,
            "capture_lag_summary": capture_lag_summary,
            "deposits": deposit_rows,
            "evidence": evidence_list,
            **_authority_flags(),
        }
    )
    if not verify_reth_deposit_pool_probe_report(report):
        raise ValueError("internal self-verification failed on freshly built probe report")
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
    dp_addr = prov["deposit_pool_address"]
    if not _is_lower_addr(dp_addr) or dp_addr == ZERO_ADDRESS:
        return None
    if prov["reth_address"] != RETH_TOKEN_ADDRESS:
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
    return from_block, to_block


def _verify_current_state(cs: object) -> bool:
    if not isinstance(cs, Mapping) or set(cs) != _CURRENT_STATE_KEYS:
        return False
    bal = cs["deposit_pool_balance_wei"]
    exc = cs["deposit_pool_excess_balance_wei"]
    coll = cs["reth_total_collateral_wei"]
    rate = cs["exchange_rate_wad"]
    burnable = cs["max_burnable_reth_wei"]
    if (
        not _is_nonneg_dec_str(bal)
        or not _is_nonneg_dec_str(exc)
        or not _is_nonneg_dec_str(coll)
        or not _is_pos_dec_str(rate)
        or not _is_nonneg_dec_str(burnable)
    ):
        return False
    expected_burnable = str((int(coll, 10) * WAD) // int(rate, 10))
    return type(burnable) is str and burnable == expected_burnable


def _verify_deposit_and_lag_summaries(
    ds: object, lag: object
) -> tuple[int, int, int, int, int] | None:
    if (
        not isinstance(ds, Mapping)
        or set(ds) != _DEPOSIT_SUMMARY_KEYS
        or not isinstance(lag, Mapping)
        or set(lag) != _CAPTURE_LAG_SUMMARY_KEYS
    ):
        return None

    total_dep = ds["total_deposits"]
    whale_dep = ds["whale_deposits_ge_threshold"]
    whale_thresh_str = ds["whale_threshold_eth_wei"]
    total_dep_eth_str = ds["total_deposit_eth_wei"]
    med_dep_str = ds["median_deposit_eth_wei"]
    max_dep_str = ds["max_deposit_eth_wei"]
    total_burns = ds["total_burns_in_window"]
    total_burn_eth_str = ds["total_burn_eth_wei"]

    if (
        not _is_nonneg_int(total_dep)
        or not _is_nonneg_int(whale_dep)
        or whale_dep > total_dep
        or not _is_pos_dec_str(whale_thresh_str)
        or not _is_nonneg_dec_str(total_dep_eth_str)
        or not _is_nonneg_int(total_burns)
        or not _is_nonneg_dec_str(total_burn_eth_str)
    ):
        return None

    whale_thresh = int(whale_thresh_str, 10)
    total_dep_eth = int(total_dep_eth_str, 10)
    if total_dep == 0:
        if (
            total_dep_eth != 0
            or med_dep_str is not None
            or max_dep_str is not None
            or whale_dep != 0
        ):
            return None
    else:
        if not _is_nonneg_dec_str(med_dep_str) or not _is_nonneg_dec_str(max_dep_str):
            return None
        med_dep = int(med_dep_str, 10)
        max_dep = int(max_dep_str, 10)
        if not (0 <= med_dep <= max_dep <= total_dep_eth):
            return None
        if total_dep == 1 and not (med_dep == max_dep == total_dep_eth):
            return None
        if whale_dep > 0 and (max_dep < whale_thresh or total_dep_eth < whale_dep * whale_thresh):
            return None
    if total_burns == 0 and total_burn_eth_str != "0":
        return None

    max_lag = lag["max_lag_blocks"]
    paired = lag["paired_deposits"]
    unpaired = lag["unpaired_beyond_horizon"]
    h0 = lag["paired_same_block_h0"]
    w1 = lag["paired_within_1_block"]
    w5 = lag["paired_within_5_blocks"]
    h0_bps = lag["same_block_backrun_share_bps"]
    w1_bps = lag["within_1_block_capture_share_bps"]
    w5_bps = lag["within_5_block_capture_share_bps"]
    whale_h0 = lag["whale_paired_same_block_h0"]
    whale_h0_bps = lag["whale_same_block_share_bps"]

    if (
        type(max_lag) is not int
        or not (MIN_MAX_LAG_BLOCKS <= max_lag <= MAX_MAX_LAG_BLOCKS)
        or not _is_nonneg_int(paired)
        or not _is_nonneg_int(unpaired)
        or not _is_nonneg_int(h0)
        or not _is_nonneg_int(w1)
        or not _is_nonneg_int(w5)
        or not _is_nonneg_int(whale_h0)
        or not (0 <= h0 <= w1 <= w5 <= paired <= total_dep)
        or paired + unpaired != total_dep
        or whale_h0 > whale_dep
        or whale_h0 > h0
        or (total_burns == 0 and paired != 0)
        or (max_lag <= 1 and w1 != paired)
        or (max_lag <= 5 and w5 != paired)
        or type(h0_bps) is not int
        or h0_bps != _share_bps(h0, total_dep)
        or type(w1_bps) is not int
        or w1_bps != _share_bps(w1, total_dep)
        or type(w5_bps) is not int
        or w5_bps != _share_bps(w5, total_dep)
        or type(whale_h0_bps) is not int
        or whale_h0_bps != _share_bps(whale_h0, whale_dep)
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

    return total_dep, whale_thresh, max_lag, paired, total_burns


def _verify_deposit_rows(
    rows: object,
    *,
    from_block: int,
    to_block: int,
    total_deposits: int,
    whale_threshold: int,
    max_lag_blocks: int,
    ds: Mapping[str, Any],
    lag: Mapping[str, Any],
) -> bool:
    if not isinstance(rows, list):
        return False
    expected_len = min(total_deposits, MAX_RETAINED_DEPOSITS)
    if len(rows) != expected_len:
        return False

    prev_key: tuple[int, int, int] | None = None
    amounts: list[int] = []
    lags: list[int] = []
    whale_count = 0
    paired_count = 0
    h0_count = 0
    w1_count = 0
    w5_count = 0
    whale_h0_count = 0

    for row in rows:
        if not isinstance(row, Mapping) or set(row) != _DEPOSIT_ROW_KEYS:
            return False
        blk = row["block_number"]
        tx_i = row["tx_index"]
        log_i = row["log_index"]
        evt_time = row["event_time"]
        amt_str = row["amount_eth_wei"]
        is_whale = row["is_whale"]
        paired = row["paired"]
        if (
            not _is_nonneg_int(blk)
            or not (from_block <= blk <= to_block)
            or not _is_lower_hash32(row["block_hash"])
            or not _is_lower_hash32(row["tx_hash"])
            or not _is_nonneg_int(tx_i)
            or not _is_nonneg_int(log_i)
            or not _is_lower_addr(row["from_address"])
            or not _is_nonneg_dec_str(amt_str)
            or not _is_nonneg_int(evt_time)
            or type(is_whale) is not bool
            or type(paired) is not bool
        ):
            return False
        key = (blk, tx_i, log_i)
        if prev_key is not None and key <= prev_key:
            return False
        prev_key = key

        amt = int(amt_str, 10)
        if is_whale is not (amt >= whale_threshold):
            return False
        amounts.append(amt)
        if is_whale:
            whale_count += 1

        lag_val = row["lag_blocks"]
        b_blk = row["paired_burn_block"]
        b_tx_h = row["paired_burn_tx_hash"]
        b_tx_i = row["paired_burn_tx_index"]
        b_log_i = row["paired_burn_log_index"]
        b_eth = row["paired_burn_eth_wei"]
        b_reth = row["paired_burn_reth_wei"]
        b_burner = row["paired_burner"]

        if not paired:
            if any(
                v is not None
                for v in (lag_val, b_blk, b_tx_h, b_tx_i, b_log_i, b_eth, b_reth, b_burner)
            ):
                return False
        else:
            if (
                not _is_nonneg_int(lag_val)
                or lag_val > max_lag_blocks
                or not _is_nonneg_int(b_blk)
                or b_blk != blk + lag_val
                or b_blk > to_block
                or not _is_lower_hash32(b_tx_h)
                or not _is_nonneg_int(b_tx_i)
                or not _is_nonneg_int(b_log_i)
                or (b_blk, b_tx_i, b_log_i) <= key
                or not _is_nonneg_dec_str(b_eth)
                or not _is_nonneg_dec_str(b_reth)
                or not _is_lower_addr(b_burner)
            ):
                return False
            paired_count += 1
            lags.append(lag_val)
            if lag_val == 0:
                h0_count += 1
                if is_whale:
                    whale_h0_count += 1
            if lag_val <= 1:
                w1_count += 1
            if lag_val <= 5:
                w5_count += 1

    # When not truncated, rows must exactly reproduce every summary aggregate.
    if total_deposits <= MAX_RETAINED_DEPOSITS:
        med = _lower_median(amounts)
        mx = max(amounts) if amounts else None
        if (
            whale_count != ds["whale_deposits_ge_threshold"]
            or str(sum(amounts)) != ds["total_deposit_eth_wei"]
            or (None if med is None else str(med)) != ds["median_deposit_eth_wei"]
            or (None if mx is None else str(mx)) != ds["max_deposit_eth_wei"]
            or paired_count != lag["paired_deposits"]
            or h0_count != lag["paired_same_block_h0"]
            or w1_count != lag["paired_within_1_block"]
            or w5_count != lag["paired_within_5_blocks"]
            or whale_h0_count != lag["whale_paired_same_block_h0"]
            or _integer_quantiles(lags) != lag["lag_blocks_stats"]
        ):
            return False

    return True


def verify_reth_deposit_pool_probe_report(report: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-deposit-pool-inflow-probe.v1`` reports."""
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

    bounds = _verify_provenance(report["provenance"], report["evidence"])
    if bounds is None:
        return False
    from_block, to_block = bounds

    if not _verify_current_state(report["current_state"]):
        return False

    ds = report["deposit_summary"]
    lag = report["capture_lag_summary"]
    summary_checked = _verify_deposit_and_lag_summaries(ds, lag)
    if summary_checked is None:
        return False
    total_dep, whale_thresh, max_lag, _, _ = summary_checked

    return _verify_deposit_rows(
        report["deposits"],
        from_block=from_block,
        to_block=to_block,
        total_deposits=total_dep,
        whale_threshold=whale_thresh,
        max_lag_blocks=max_lag,
        ds=ds,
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


def render_reth_deposit_pool_probe_markdown(report: Mapping[str, Any]) -> str:
    """Render a deterministic zero-float Markdown executive summary for a verified probe report."""
    if not verify_reth_deposit_pool_probe_report(report):
        raise ValueError("cannot render Markdown for unverified deposit pool probe report")

    prov = report["provenance"]
    cs = report["current_state"]
    ds = report["deposit_summary"]
    lag = report["capture_lag_summary"]
    stats = lag["lag_blocks_stats"]

    if stats["n"] == 0:
        lag_stats_text = "N/A (`n = 0`)"
    else:
        lag_stats_text = (
            f"n={stats['n']:,} · min={stats['min']} · p25={stats['p25']} · "
            f"median={stats['median']} · p75={stats['p75']} · max={stats['max']} blocks"
        )

    med_dep_text = (
        "N/A"
        if ds["median_deposit_eth_wei"] is None
        else f"`{_fmt_wei_eth(ds['median_deposit_eth_wei'])} ETH`"
    )
    max_dep_text = (
        "N/A"
        if ds["max_deposit_eth_wei"] is None
        else f"`{_fmt_wei_eth(ds['max_deposit_eth_wei'])} ETH`"
    )

    whale_thresh_eth = _fmt_wei_eth(ds["whale_threshold_eth_wei"], decimals=4)
    lines = [
        "# RocketDepositPool `DepositReceived` 0d Whale-Deposit Shadow Probe",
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
        f"| RocketDepositPool (Resolved at `to_block`) | `{prov['deposit_pool_address']}` |",
        f"| RocketTokenRETH | `{prov['reth_address']}` |",
        (
            f"| Confirmed Block Window | `{prov['from_block']:,}` .. `{prov['to_block']:,}` "
            f"(span `{prov['block_span']:,}` blocks) |"
        ),
        f"| Pinned `to_block_hash` | `{prov['to_block_hash']}` |",
        f"| Pinned `to_block_timestamp` | `{prov['to_block_timestamp']}` |",
        (
            f"| RPC Requests / Evidence | `{prov['requests_used']}` calls "
            f"(cost `{prov['rpc_cost_usd_micros']}` USD micros) |"
        ),
        f"| Evidence Digest SHA-256 | `{prov['evidence_digest_sha256']}` |",
        "",
        "## 2. Pinned On-Chain State at `to_block`",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        (
            f"| DepositPool Balance | `{_fmt_wei_eth(cs['deposit_pool_balance_wei'])} ETH` "
            f"(`{cs['deposit_pool_balance_wei']}` wei) |"
        ),
        (
            f"| DepositPool Excess Balance | "
            f"`{_fmt_wei_eth(cs['deposit_pool_excess_balance_wei'])} ETH` "
            f"(`{cs['deposit_pool_excess_balance_wei']}` wei) |"
        ),
        (
            f"| rETH Total Collateral | `{_fmt_wei_eth(cs['reth_total_collateral_wei'])} ETH` "
            f"(`{cs['reth_total_collateral_wei']}` wei) |"
        ),
        (
            f"| rETH Exchange Rate (WAD) | `{_fmt_wei_eth(cs['exchange_rate_wad'])} ETH/rETH` "
            f"(`{cs['exchange_rate_wad']}`) |"
        ),
        (
            f"| Max Burnable rETH | `{_fmt_wei_eth(cs['max_burnable_reth_wei'])} rETH` "
            f"(`{cs['max_burnable_reth_wei']}` wei) |"
        ),
        "",
        "## 3. Deposit Inflow & Burn Summary",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Total `DepositReceived` Events | `{ds['total_deposits']:,}` |",
        (
            f"| Whale Deposits (`>= {whale_thresh_eth} ETH`) "
            f"| `{ds['whale_deposits_ge_threshold']:,}` |"
        ),
        f"| Total Deposit Volume | `{_fmt_wei_eth(ds['total_deposit_eth_wei'])} ETH` |",
        f"| Median Deposit Size | {med_dep_text} |",
        f"| Max Deposit Size | {max_dep_text} |",
        f"| Total `TokensBurned` Events in Window | `{ds['total_burns_in_window']:,}` |",
        f"| Total Burn ETH Redeemed | `{_fmt_wei_eth(ds['total_burn_eth_wei'])} ETH` |",
        "",
        "## 4. Deposit-to-Burn Capture Lag & Survival Analysis",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Pairing Horizon (`max_lag_blocks`) | `{lag['max_lag_blocks']}` blocks |",
        f"| Paired Deposits | `{lag['paired_deposits']:,}` / `{ds['total_deposits']:,}` |",
        f"| Unpaired Beyond Horizon | `{lag['unpaired_beyond_horizon']:,}` |",
        (
            f"| Same-Block `H+0` Backrun | `{lag['paired_same_block_h0']:,}` "
            f"({_fmt_bps_pct(lag['same_block_backrun_share_bps'])}) |"
        ),
        (
            f"| Within `H+1` Block Capture | `{lag['paired_within_1_block']:,}` "
            f"({_fmt_bps_pct(lag['within_1_block_capture_share_bps'])}) |"
        ),
        (
            f"| Within `H+5` Blocks Capture | `{lag['paired_within_5_blocks']:,}` "
            f"({_fmt_bps_pct(lag['within_5_block_capture_share_bps'])}) |"
        ),
        (
            f"| Whale Same-Block `H+0` Backrun | `{lag['whale_paired_same_block_h0']:,}` / "
            f"`{ds['whale_deposits_ge_threshold']:,}` "
            f"({_fmt_bps_pct(lag['whale_same_block_share_bps'])}) |"
        ),
        f"| Lag Quantiles (`lag_blocks_stats`) | {lag_stats_text} |",
    ]

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Bounded read-only Ethereum Mainnet RocketDepositPool.DepositReceived 0d "
            "whale-deposit shadow probe."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--rpc-url",
        default=DEFAULT_RPC_URL,
        help=f"Plain HTTPS Mainnet JSON-RPC URL (default {DEFAULT_RPC_URL}).",
    )
    parser.add_argument(
        "--lookback-blocks",
        type=int,
        default=DEFAULT_LOOKBACK_BLOCKS,
        help=(
            f"Confirmed lookback window in blocks ({MIN_LOOKBACK_BLOCKS}..{MAX_LOOKBACK_BLOCKS}, "
            f"default {DEFAULT_LOOKBACK_BLOCKS})."
        ),
    )
    parser.add_argument(
        "--chunk-blocks",
        type=int,
        default=DEFAULT_CHUNK_BLOCKS,
        help=(
            f"eth_getLogs chunk size in blocks ({MIN_CHUNK_BLOCKS}..{MAX_CHUNK_BLOCKS}, "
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
        "--max-requests",
        type=int,
        default=DEFAULT_MAX_REQUESTS,
        help=(
            f"Cumulative RPC request budget cap ({MIN_MAX_REQUESTS}..{MAX_MAX_REQUESTS}, "
            f"default {DEFAULT_MAX_REQUESTS})."
        ),
    )
    parser.add_argument(
        "--max-lag-blocks",
        type=int,
        default=DEFAULT_MAX_LAG_BLOCKS,
        help=(
            f"Maximum deposit-to-burn pairing lag in blocks "
            f"({MIN_MAX_LAG_BLOCKS}..{MAX_MAX_LAG_BLOCKS}, default {DEFAULT_MAX_LAG_BLOCKS})."
        ),
    )
    parser.add_argument(
        "--whale-threshold-eth-wei",
        type=int,
        default=DEFAULT_WHALE_THRESHOLD_ETH_WEI,
        help=(
            "Whale deposit ETH threshold in wei "
            f"(default {DEFAULT_WHALE_THRESHOLD_ETH_WEI} = 1 ETH)."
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
        "--ledger",
        type=Path,
        default=None,
        help=(
            "Optional original SQLite RpcBudget ledger path (preserves cumulative quota across "
            "runs; defaults to a fresh sibling ledger next to --out)."
        ),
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
        if args.markdown_out is not None:
            if args.markdown_out.resolve(strict=False) == args.out.resolve(strict=False):
                raise ValueError("--markdown-out must differ from --out")
            _preflight_exclusive_output(args.markdown_out, "--markdown-out")

        if args.ledger is None:
            ledger_path = args.out.parent / f"{args.out.stem}.rpc_ledger.sqlite3"
            allow_existing_ledger = False
        else:
            ledger_path = args.ledger
            allow_existing_ledger = True

        report = run_deposit_pool_probe(
            ledger_path=ledger_path,
            allow_existing_ledger=allow_existing_ledger,
            rpc_url=args.rpc_url,
            lookback_blocks=args.lookback_blocks,
            chunk_blocks=args.chunk_blocks,
            confirmations=args.confirmations,
            max_requests=args.max_requests,
            max_lag_blocks=args.max_lag_blocks,
            whale_threshold_eth_wei=args.whale_threshold_eth_wei,
            min_interval_ms=args.min_interval_ms,
            http_post=http_post,
            clock=clock,
            sleep_ms=sleep_ms,
        )
        markdown_text = (
            render_reth_deposit_pool_probe_markdown(report)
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
    ds = report["deposit_summary"]
    lag = report["capture_lag_summary"]
    print(
        json.dumps(
            {
                "schema": report["schema"],
                "out": str(args.out),
                "markdown_out": None if args.markdown_out is None else str(args.markdown_out),
                "deposit_pool_address": prov["deposit_pool_address"],
                "from_block": prov["from_block"],
                "to_block": prov["to_block"],
                "requests_used": prov["requests_used"],
                "total_deposits": ds["total_deposits"],
                "whale_deposits_ge_threshold": ds["whale_deposits_ge_threshold"],
                "paired_same_block_h0": lag["paired_same_block_h0"],
                "same_block_backrun_share_bps": lag["same_block_backrun_share_bps"],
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
