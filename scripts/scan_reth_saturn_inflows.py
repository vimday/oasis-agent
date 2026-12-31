#!/usr/bin/env python3
"""Bounded read-only Ethereum Mainnet Rocket Pool Saturn-1 Megapool & NodeDistributor scanner.

Enumerates Rocket Pool node operators at a pinned confirmed Ethereum Mainnet block via bounded
``Multicall3.aggregate3`` batches, dynamically resolving ``rocketNodeManager``,
``rocketMegapoolFactory``, ``rocketNodeDistributorFactory``, and ``rocketDepositPool`` via
``RocketStorage.getAddress(bytes32)``, and computes exact on-chain distributable ``rETH``
protocol rewards for every deployed Saturn-1 Megapool and initialized ``RocketNodeDistributor``.

Empirically verified Mainnet domain invariants (Ethereum Mainnet Osaka block 26.74M):
- ``RocketMegapool.calculatePendingRewards()`` returns 4 uint256 words
  ``(node_rewards_wei, voter_rewards_wei, pdao_rewards_wei, reth_rewards_wei)`` whose sum equals
  ``RocketMegapool.getPendingRewards()`` with ``0 <= reth_rewards_wei <= pending_rewards_wei <=
  eth_balance_wei``. Word 3 (``reth_rewards_wei``) is the exact rETH collateral share to 0 wei.
- Deployed Megapools are partitioned into 5 mutually-exclusive classes:
  ``distributable`` (``reth_rewards_wei > 0 and exiting_validator_count == 0``, immediately
  callable via ``RocketMegapoolDelegate.distribute()``),
  ``exit_locked`` (``reth_rewards_wei > 0 and exiting_validator_count > 0``, where
  ``distribute()`` reverts with ``"Pending validator exit"`` until ``notifyFinalBalance`` drops
  ``exiting_validator_count`` to ``0`` and unlocks accumulated rewards at block ``H+0``),
  ``refund_only`` (``eth_balance_wei > 0 and pending_rewards_wei == 0 and refund_value_wei > 0``),
  ``zero_balance`` (``eth_balance_wei == 0``), and
  ``other_non_distributable`` (remaining).
- Initialized ``RocketNodeDistributor`` contracts are screened cheaply by ``getEthBalance`` first
  (256 per Multicall3 batch at default settings); ONLY non-zero balance distributors query
  ``getUserShare()`` and ``getNodeShare()`` with strict conservation
  ``node_share + user_share == eth_balance_wei``.
- Wave 47/48 empirical Osaka Anvil Mainnet gas increments:
  ``DEFAULT_MEGAPOOL_GAS_COST = 154_142`` (block 26,744,162 ``RocketMegapool.distribute()``),
  ``DEFAULT_NODE_DISTRIBUTOR_GAS_COST = 170_405`` (block 26,744,280 1d
  ``RocketNodeDistributor.distribute()``; CLI overrideable).

Security & authority invariants:
- Observation only: ZERO private keys, ZERO signing, ZERO broadcasts, ZERO paid RPC
  (``rpc_cost_usd_micros: 0``), never reads ``.env``.
- Every JSON-RPC call is reserved BEFORE I/O on an original SQLite ``RpcBudget`` ledger and never
  refunded; worst-case Phase 0+1+2 requests are checked before any network I/O, and remaining
  ledger headroom is verified BEFORE every subsequent phase (including final reorg verification).
- Single-shot stop (ZERO retries) on the first HTTP 429, non-200 HTTP status, JSON-RPC error,
  transport error, reorg/header change at pinned block, or malformed/invalid response.
- Raw request and response SHA-256 provenance recorded for every call and sealed with
  ``evidence_digest_sha256`` and top-level canonical ``report_sha256``.
- 100% pure Python ``int`` accounting and statistics (ZERO ``float``, ZERO ``assert``).
- Locked non-authority flags:
  ``execution_eligible: false``, ``release_permitted: false``,
  ``promotion_evaluated: false``, ``counts_toward_direct_5bps_gate: false``.
- Refuses symlinks, symlink ancestors, and output overwrites.
"""

import argparse
import functools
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

SCAN_SCHEMA: Final[str] = "oasis.reth-saturn-inflow-scan.v1"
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
NODE_MANAGER_STORAGE_KEY: Final[str] = "0x" + keccak(b"contract.addressrocketNodeManager").hex()
MEGAPOOL_FACTORY_STORAGE_KEY: Final[str] = (
    "0x" + keccak(b"contract.addressrocketMegapoolFactory").hex()
)
NODE_DISTRIBUTOR_FACTORY_STORAGE_KEY: Final[str] = (
    "0x" + keccak(b"contract.addressrocketNodeDistributorFactory").hex()
)
DEPOSIT_POOL_STORAGE_KEY: Final[str] = "0x" + keccak(b"contract.addressrocketDepositPool").hex()

# Verified ABI selectors computed dynamically via keccak256 (zero hardcoded typo risk).
SEL_GET_ADDRESS: Final[str] = "0x" + keccak(b"getAddress(bytes32)")[:4].hex()
SEL_AGGREGATE3: Final[str] = "0x" + keccak(b"aggregate3((address,bool,bytes)[])")[:4].hex()
SEL_GET_ETH_BALANCE: Final[str] = "0x" + keccak(b"getEthBalance(address)")[:4].hex()

SEL_GET_TOTAL_COLLATERAL: Final[str] = "0x" + keccak(b"getTotalCollateral()")[:4].hex()
SEL_GET_EXCHANGE_RATE: Final[str] = "0x" + keccak(b"getExchangeRate()")[:4].hex()
SEL_GET_BALANCE: Final[str] = "0x" + keccak(b"getBalance()")[:4].hex()
SEL_GET_EXCESS_BALANCE: Final[str] = "0x" + keccak(b"getExcessBalance()")[:4].hex()

SEL_GET_NODE_COUNT: Final[str] = "0x" + keccak(b"getNodeCount()")[:4].hex()
SEL_GET_NODE_ADDRESSES: Final[str] = "0x" + keccak(b"getNodeAddresses(uint256,uint256)")[:4].hex()
SEL_GET_FEE_DISTRIBUTOR_INITIALISED: Final[str] = (
    "0x" + keccak(b"getFeeDistributorInitialised(address)")[:4].hex()
)

SEL_GET_MEGAPOOL_DEPLOYED: Final[str] = "0x" + keccak(b"getMegapoolDeployed(address)")[:4].hex()
SEL_GET_EXPECTED_ADDRESS: Final[str] = "0x" + keccak(b"getExpectedAddress(address)")[:4].hex()
SEL_GET_PROXY_ADDRESS: Final[str] = "0x" + keccak(b"getProxyAddress(address)")[:4].hex()

SEL_GET_PENDING_REWARDS: Final[str] = "0x" + keccak(b"getPendingRewards()")[:4].hex()
SEL_CALCULATE_PENDING_REWARDS: Final[str] = "0x" + keccak(b"calculatePendingRewards()")[:4].hex()
SEL_GET_REFUND_VALUE: Final[str] = "0x" + keccak(b"getRefundValue()")[:4].hex()
SEL_GET_ACTIVE_VALIDATOR_COUNT: Final[str] = "0x" + keccak(b"getActiveValidatorCount()")[:4].hex()
SEL_GET_EXITING_VALIDATOR_COUNT: Final[str] = "0x" + keccak(b"getExitingValidatorCount()")[:4].hex()
SEL_GET_DEBT: Final[str] = "0x" + keccak(b"getDebt()")[:4].hex()

SEL_GET_USER_SHARE: Final[str] = "0x" + keccak(b"getUserShare()")[:4].hex()
SEL_GET_NODE_SHARE: Final[str] = "0x" + keccak(b"getNodeShare()")[:4].hex()

_SEL_GET_ADDRESS_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_ADDRESS[2:])
_SEL_GET_ETH_BALANCE_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_ETH_BALANCE[2:])
_SEL_GET_TOTAL_COLLATERAL_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_TOTAL_COLLATERAL[2:])
_SEL_GET_EXCHANGE_RATE_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_EXCHANGE_RATE[2:])
_SEL_GET_BALANCE_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_BALANCE[2:])
_SEL_GET_EXCESS_BALANCE_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_EXCESS_BALANCE[2:])
_SEL_GET_NODE_COUNT_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_NODE_COUNT[2:])
_SEL_GET_NODE_ADDRESSES_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_NODE_ADDRESSES[2:])
_SEL_GET_FEE_DISTRIBUTOR_INITIALISED_BYTES: Final[bytes] = bytes.fromhex(
    SEL_GET_FEE_DISTRIBUTOR_INITIALISED[2:]
)
_SEL_GET_MEGAPOOL_DEPLOYED_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_MEGAPOOL_DEPLOYED[2:])
_SEL_GET_EXPECTED_ADDRESS_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_EXPECTED_ADDRESS[2:])
_SEL_GET_PROXY_ADDRESS_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_PROXY_ADDRESS[2:])
_SEL_GET_PENDING_REWARDS_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_PENDING_REWARDS[2:])
_SEL_CALCULATE_PENDING_REWARDS_BYTES: Final[bytes] = bytes.fromhex(
    SEL_CALCULATE_PENDING_REWARDS[2:]
)
_SEL_GET_REFUND_VALUE_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_REFUND_VALUE[2:])
_SEL_GET_ACTIVE_VALIDATOR_COUNT_BYTES: Final[bytes] = bytes.fromhex(
    SEL_GET_ACTIVE_VALIDATOR_COUNT[2:]
)
_SEL_GET_EXITING_VALIDATOR_COUNT_BYTES: Final[bytes] = bytes.fromhex(
    SEL_GET_EXITING_VALIDATOR_COUNT[2:]
)
_SEL_GET_DEBT_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_DEBT[2:])
_SEL_GET_USER_SHARE_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_USER_SHARE[2:])
_SEL_GET_NODE_SHARE_BYTES: Final[bytes] = bytes.fromhex(SEL_GET_NODE_SHARE[2:])

WAD: Final[int] = 10**18
BPS_SCALE: Final[int] = 10_000
BREAKEVEN_SPREAD_BPS: Final[int] = 100

# Empirically measured Wave 47/48 Osaka Anvil Mainnet distribute() gas increments.
DEFAULT_MEGAPOOL_GAS_COST: Final[int] = 154_142
DEFAULT_NODE_DISTRIBUTOR_GAS_COST: Final[int] = 170_405
MIN_SOURCE_GAS_COST: Final[int] = 1
MAX_SOURCE_GAS_COST: Final[int] = 1_000_000

SCAN_MODES: Final[frozenset[str]] = frozenset({"all", "latest", "strided"})
SOURCE_KINDS: Final[frozenset[str]] = frozenset({"megapool", "node_distributor"})
LOCK_REASON_PENDING_VALIDATOR_EXIT: Final[str] = "pending_validator_exit"

MAX_NODES_SAFETY_CAP: Final[int] = 10_000

DEFAULT_NODE_PAGE_SIZE: Final[int] = 500
MIN_NODE_PAGE_SIZE: Final[int] = 1
MAX_NODE_PAGE_SIZE: Final[int] = 1_000
MAX_NODE_PAGES_PER_MULTICALL: Final[int] = 5

DEFAULT_BATCH_SIZE: Final[int] = 128
MIN_BATCH_SIZE: Final[int] = 1
MAX_BATCH_SIZE: Final[int] = 256
MAX_MEGAPOOLS_PER_MULTICALL: Final[int] = 64
MAX_DISTRIBUTOR_BALANCES_PER_MULTICALL: Final[int] = 256

DEFAULT_CONFIRMATIONS: Final[int] = 12
MIN_CONFIRMATIONS: Final[int] = 0
MAX_CONFIRMATIONS: Final[int] = 100

DEFAULT_MAX_REQUESTS: Final[int] = 120
MIN_MAX_REQUESTS: Final[int] = 1
MAX_MAX_REQUESTS: Final[int] = 1_000

DEFAULT_MIN_INTERVAL_MS: Final[int] = 100
MAX_MIN_INTERVAL_MS: Final[int] = 60_000

DEFAULT_HTTP_TIMEOUT_S: Final[int] = 30
MIN_HTTP_TIMEOUT_S: Final[int] = 1
MAX_HTTP_TIMEOUT_S: Final[int] = 300

MAX_RESPONSE_BYTES: Final[int] = 32 * 1024 * 1024
MAX_RETAINED_CANDIDATES: Final[int] = 256

_RESOLVE_CONTRACT_CALLS: Final[int] = 4
_PROTOCOL_STATE_CALLS: Final[int] = 5
_MEGAPOOL_STATE_CALLS: Final[int] = 7
_DISTRIBUTOR_SHARE_CALLS: Final[int] = 2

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
        "protocol_state",
        "summary",
        "candidates",
        "exit_locked_megapools",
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
        "node_manager_address",
        "megapool_factory_address",
        "node_distributor_factory_address",
        "deposit_pool_address",
        "reth_address",
        "multicall3_address",
        "block_number",
        "block_hash",
        "block_timestamp",
        "base_fee_per_gas_wei",
        "scan_mode",
        "skip_node_distributors",
        "megapool_gas_cost",
        "node_distributor_gas_cost",
        "requests_used",
        "rpc_cost_usd_micros",
        "evidence_count",
        "evidence_digest_sha256",
    }
)
_PROTOCOL_STATE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "reth_total_collateral_wei",
        "reth_exchange_rate_wad",
        "deposit_pool_balance_wei",
        "deposit_pool_excess_wei",
        "total_nodes_onchain",
        "nodes_scanned",
    }
)
_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "megapools_deployed",
        "megapools_active_validators_total",
        "megapools_with_balance",
        "megapools_refund_only",
        "megapools_distributable",
        "megapool_distributable_eth_wei",
        "megapool_protocol_share_eth_wei",
        "megapools_exit_locked",
        "megapool_exit_locked_distributable_eth_wei",
        "megapool_exit_locked_protocol_share_eth_wei",
        "megapool_refund_balance_eth_wei",
        "node_distributors_initialised",
        "node_distributors_with_balance",
        "node_distributors_distributable",
        "node_distributor_distributable_eth_wei",
        "node_distributor_protocol_share_eth_wei",
        "total_distributable_candidates",
        "total_protocol_share_eth_wei",
        "candidates_exceeding_100bps_breakeven",
    }
)
_CANDIDATE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "address",
        "node_address",
        "source_kind",
        "eth_balance_wei",
        "distributable_balance_wei",
        "protocol_share_eth_wei",
        "refund_value_wei",
        "active_validator_count",
        "exiting_validator_count",
        "debt_wei",
        "gas_cost",
        "breakeven_base_fee_wei",
        "allowlisted",
    }
)
_EXIT_LOCKED_MEGAPOOL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "address",
        "node_address",
        "source_kind",
        "eth_balance_wei",
        "distributable_balance_wei",
        "protocol_share_eth_wei",
        "refund_value_wei",
        "active_validator_count",
        "exiting_validator_count",
        "debt_wei",
        "gas_cost",
        "breakeven_base_fee_wei",
        "lock_reason",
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
    """Single-shot stop fault for the read-only Saturn-1 inflow scanner."""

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
        dir=parent, prefix=".tmp-saturn-scan-", suffix=suffix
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


# ---------------------------------------------------------------------------
# Pure-integer scalar, hex, ABI, Multicall3, and rational ranking helpers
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


def _ceil_div(numerator: int, denominator: int) -> int:
    if numerator <= 0:
        return 0
    return (numerator + denominator - 1) // denominator


def encode_get_address_calldata(storage_key_hex: str) -> bytes:
    """Encode ``RocketStorage.getAddress(bytes32)`` subcall calldata."""
    if not _is_lower_hash32(storage_key_hex):
        raise ValueError("storage_key_hex must be a lowercase 32-byte hex string")
    return _SEL_GET_ADDRESS_BYTES + bytes.fromhex(storage_key_hex[2:])


def encode_address_arg_calldata(selector_bytes: bytes, address: str) -> bytes:
    """Encode a single-``address`` Solidity function call."""
    if len(selector_bytes) != 4:
        raise ValueError("selector_bytes must be 4 bytes")
    if not _is_lower_addr(address):
        raise ValueError("address must be a lowercase 20-byte hex address")
    return selector_bytes + (b"\x00" * 12) + bytes.fromhex(address[2:])


def encode_get_node_addresses_calldata(offset: int, limit: int) -> bytes:
    """Encode ``RocketNodeManager.getNodeAddresses(uint256,uint256)`` subcall calldata."""
    if not _is_nonneg_int(offset) or offset >= (1 << 256):
        raise ValueError("offset must be a uint256")
    if not _is_pos_int(limit) or limit >= (1 << 256):
        raise ValueError("limit must be a positive uint256")
    return _SEL_GET_NODE_ADDRESSES_BYTES + offset.to_bytes(32, "big") + limit.to_bytes(32, "big")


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


def decode_address_array(data: bytes, label: str) -> list[str]:
    """Decode canonical Solidity ABI ``address[]`` return data fail-closed."""
    if len(data) < 64 or (len(data) % 32) != 0:
        raise MalformedResponse(f"{label} invalid ABI address[] length {len(data)}")
    head_offset = int.from_bytes(data[:32], "big")
    if head_offset != 32:
        raise MalformedResponse(f"{label} non-canonical ABI address[] offset {head_offset}")
    count = int.from_bytes(data[32:64], "big")
    expected_len = 64 + count * 32
    if len(data) != expected_len:
        raise MalformedResponse(
            f"{label} ABI address[] byte length {len(data)} != expected {expected_len}"
        )
    addresses: list[str] = []
    for idx in range(count):
        start = 64 + idx * 32
        addresses.append(decode_word_address(data[start : start + 32], f"{label}[{idx}]"))
    return addresses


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


def compute_breakeven_base_fee_wei(protocol_share_eth_wei: int, gas_cost: int) -> int:
    """Return exact integer ``(protocol_share_eth_wei * 100) // (10_000 * gas_cost)``."""
    if not _is_nonneg_int(protocol_share_eth_wei) or not _is_pos_int(gas_cost):
        raise ValueError("protocol_share_eth_wei must be >= 0 and gas_cost must be >= 1")
    return (protocol_share_eth_wei * BREAKEVEN_SPREAD_BPS) // (BPS_SCALE * gas_cost)


def _compare_candidate_rows(left: Mapping[str, Any], right: Mapping[str, Any]) -> int:
    """Order descending by rational ``protocol_share / gas_cost``, desc share, asc address."""
    l_proto = int(left["protocol_share_eth_wei"])
    r_proto = int(right["protocol_share_eth_wei"])
    l_gas = int(left["gas_cost"])
    r_gas = int(right["gas_cost"])
    lhs = l_proto * r_gas
    rhs = r_proto * l_gas
    if lhs != rhs:
        return -1 if lhs > rhs else 1
    if l_proto != r_proto:
        return -1 if l_proto > r_proto else 1
    l_addr = str(left["address"])
    r_addr = str(right["address"])
    if l_addr != r_addr:
        return -1 if l_addr < r_addr else 1
    return 0


def sort_candidates(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return deterministically sorted copy of candidate dicts using exact rational ordering."""
    return [dict(item) for item in sorted(rows, key=functools.cmp_to_key(_compare_candidate_rows))]


def sort_exit_locked_megapools(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return deterministically sorted copy of exit-locked Megapools (desc share, asc address)."""
    return [
        dict(item)
        for item in sorted(
            rows,
            key=lambda row: (-int(row["protocol_share_eth_wei"]), str(row["address"])),
        )
    ]


def plan_node_pages(
    total_nodes_onchain: int,
    *,
    scan_mode: str,
    max_nodes: int,
    node_page_size: int,
) -> tuple[list[tuple[int, int]], int]:
    """Compute exact non-overlapping ``(offset, limit)`` pages and target node count."""
    if not _is_nonneg_int(total_nodes_onchain):
        raise ValueError("total_nodes_onchain must be a non-negative integer")
    if scan_mode not in SCAN_MODES:
        raise ValueError(f"scan_mode must be one of {sorted(SCAN_MODES)}")
    if not (type(max_nodes) is int and 0 <= max_nodes <= MAX_NODES_SAFETY_CAP):
        raise ValueError(f"max_nodes must be an integer in 0..{MAX_NODES_SAFETY_CAP}")
    if not (
        type(node_page_size) is int and MIN_NODE_PAGE_SIZE <= node_page_size <= MAX_NODE_PAGE_SIZE
    ):
        raise ValueError(f"node_page_size must be in {MIN_NODE_PAGE_SIZE}..{MAX_NODE_PAGE_SIZE}")

    if total_nodes_onchain == 0:
        return [], 0

    effective_cap = MAX_NODES_SAFETY_CAP if max_nodes == 0 else min(max_nodes, MAX_NODES_SAFETY_CAP)
    target_nodes = min(total_nodes_onchain, effective_cap)

    if scan_mode == "all" or target_nodes == total_nodes_onchain:
        pages: list[tuple[int, int]] = []
        offset = 0
        while offset < target_nodes:
            limit = min(node_page_size, target_nodes - offset)
            pages.append((offset, limit))
            offset += limit
        return pages, target_nodes

    if scan_mode == "latest":
        start = total_nodes_onchain - target_nodes
        pages = []
        offset = start
        while offset < total_nodes_onchain:
            limit = min(node_page_size, total_nodes_onchain - offset)
            pages.append((offset, limit))
            offset += limit
        return pages, target_nodes

    # strided mode with target_nodes < total_nodes_onchain:
    # Span all non-overlapping registry pages (bounded by MAX_NODES_SAFETY_CAP).
    total_pages = _ceil_div(total_nodes_onchain, node_page_size)
    max_pages_budget = max(1, _ceil_div(MAX_NODES_SAFETY_CAP, node_page_size))
    if total_pages <= max_pages_budget:
        pages = []
        offset = 0
        while offset < total_nodes_onchain:
            limit = min(node_page_size, total_nodes_onchain - offset)
            pages.append((offset, limit))
            offset += limit
        return pages, target_nodes

    selected_page_indices = sorted(
        {(i * total_pages) // max_pages_budget for i in range(max_pages_budget)}
    )
    pages = []
    for page_idx in selected_page_indices:
        offset = page_idx * node_page_size
        limit = min(node_page_size, total_nodes_onchain - offset)
        if limit > 0:
            pages.append((offset, limit))
    return pages, target_nodes


def select_strided_nodes(collected_nodes: Sequence[str], target_nodes: int) -> list[str]:
    """Deterministically stride ``target_nodes`` uniformly across ``collected_nodes``."""
    total = len(collected_nodes)
    if target_nodes <= 0 or total == 0:
        return []
    if target_nodes >= total:
        return list(collected_nodes)
    return [collected_nodes[(i * total) // target_nodes] for i in range(target_nodes)]


def worst_case_preflight_requests(
    *,
    scan_mode: str,
    max_nodes: int,
    node_page_size: int,
    batch_size: int,
    confirmations: int,
    to_block: int | None = None,
) -> int:
    """Return worst-case JSON-RPC calls required before network I/O (Phase 0 + 1 + 2 + reorg)."""
    block_calls = 1 if (to_block is None and confirmations == 0) else 2
    resolve_rpcs = _ceil_div(_RESOLVE_CONTRACT_CALLS, batch_size)
    state_rpcs = _ceil_div(_PROTOCOL_STATE_CALLS, batch_size)
    pages_per_call = min(batch_size, MAX_NODE_PAGES_PER_MULTICALL)
    if max_nodes > 0 and scan_mode in {"all", "latest"}:
        phase2_rpcs = _ceil_div(_ceil_div(max_nodes, node_page_size), pages_per_call)
    else:
        phase2_rpcs = 1
    reorg_check_rpcs = 1
    return 1 + block_calls + resolve_rpcs + state_rpcs + phase2_rpcs + reorg_check_rpcs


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

    def require_headroom(self, stage: str, needed_rpcs: int) -> None:
        remaining = self.remaining_on_ledger()
        if remaining < needed_rpcs:
            raise ScanFault(
                stage,
                "BudgetRefused",
                f"remaining ledger quota ({remaining}) below required ({needed_rpcs})",
                requests_used=self.count,
                evidence=self.evidence,
            )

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
    scan_mode: str,
    max_nodes: int,
    node_page_size: int,
    batch_size: int,
    skip_node_distributors: bool,
    megapool_gas_cost: int,
    node_distributor_gas_cost: int,
    max_requests: int,
    min_interval_ms: int,
    http_timeout_s: int,
) -> str:
    redacted_url = redact_rpc_url(rpc_url)
    if scan_mode not in SCAN_MODES:
        raise ValueError(f"scan_mode must be one of {sorted(SCAN_MODES)}")
    if type(skip_node_distributors) is not bool:
        raise TypeError("skip_node_distributors must be a strict bool")
    if to_block is not None and not _is_nonneg_int(to_block):
        raise ValueError("to_block must be a non-negative integer")
    checks: tuple[tuple[str, object, int, int], ...] = (
        ("confirmations", confirmations, MIN_CONFIRMATIONS, MAX_CONFIRMATIONS),
        ("max_nodes", max_nodes, 0, MAX_NODES_SAFETY_CAP),
        ("node_page_size", node_page_size, MIN_NODE_PAGE_SIZE, MAX_NODE_PAGE_SIZE),
        ("batch_size", batch_size, MIN_BATCH_SIZE, MAX_BATCH_SIZE),
        ("megapool_gas_cost", megapool_gas_cost, MIN_SOURCE_GAS_COST, MAX_SOURCE_GAS_COST),
        (
            "node_distributor_gas_cost",
            node_distributor_gas_cost,
            MIN_SOURCE_GAS_COST,
            MAX_SOURCE_GAS_COST,
        ),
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


def seal_scan_report(body: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` over all fields except ``report_sha256``."""
    stripped = {k: v for k, v in body.items() if k != "report_sha256"}
    if _contains_float(stripped):
        raise ValueError("cannot seal report containing floats")
    digest = sha256_hex(canonical_json(stripped))
    return {**stripped, "report_sha256": digest}


def scan_saturn_inflows(
    *,
    ledger_path: Path,
    rpc_url: str = DEFAULT_RPC_URL,
    to_block: int | None = None,
    confirmations: int = DEFAULT_CONFIRMATIONS,
    scan_mode: str = "all",
    max_nodes: int = 0,
    node_page_size: int = DEFAULT_NODE_PAGE_SIZE,
    batch_size: int = DEFAULT_BATCH_SIZE,
    skip_node_distributors: bool = False,
    megapool_gas_cost: int = DEFAULT_MEGAPOOL_GAS_COST,
    node_distributor_gas_cost: int = DEFAULT_NODE_DISTRIBUTOR_GAS_COST,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    min_interval_ms: int = DEFAULT_MIN_INTERVAL_MS,
    http_timeout_s: int = DEFAULT_HTTP_TIMEOUT_S,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep_ms: Callable[[int], None] = _sleep_ms,
) -> dict[str, Any]:
    """Execute bounded read-only Saturn-1 Megapool & NodeDistributor scan and return sealed JSON."""
    redacted_url = _validate_scan_params(
        rpc_url=rpc_url,
        to_block=to_block,
        confirmations=confirmations,
        scan_mode=scan_mode,
        max_nodes=max_nodes,
        node_page_size=node_page_size,
        batch_size=batch_size,
        skip_node_distributors=skip_node_distributors,
        megapool_gas_cost=megapool_gas_cost,
        node_distributor_gas_cost=node_distributor_gas_cost,
        max_requests=max_requests,
        min_interval_ms=min_interval_ms,
        http_timeout_s=http_timeout_s,
    )
    preflight_needed = worst_case_preflight_requests(
        scan_mode=scan_mode,
        max_nodes=max_nodes,
        node_page_size=node_page_size,
        batch_size=batch_size,
        confirmations=confirmations,
        to_block=to_block,
    )
    if max_requests < preflight_needed:
        raise ScanFault(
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

    rpc = _ScanRpc(ledger_path, rpc_url, policy, active_post, clock, sleep_ms)
    remaining = rpc.remaining_on_ledger()
    if remaining < preflight_needed:
        if owned_client is not None:
            owned_client.close()
        raise ScanFault(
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

        # Phase 1a: Resolve all 4 dynamic Rocket Pool registry contracts via RocketStorage.
        resolve_specs: tuple[tuple[str, str], ...] = (
            ("rocketNodeManager", NODE_MANAGER_STORAGE_KEY),
            ("rocketMegapoolFactory", MEGAPOOL_FACTORY_STORAGE_KEY),
            ("rocketNodeDistributorFactory", NODE_DISTRIBUTOR_FACTORY_STORAGE_KEY),
            ("rocketDepositPool", DEPOSIT_POOL_STORAGE_KEY),
        )
        resolve_calls = [
            (ROCKET_STORAGE_ADDRESS, False, encode_get_address_calldata(storage_key))
            for _, storage_key in resolve_specs
        ]
        resolve_res = rpc.multicall3_chunked(
            "resolve_contracts",
            resolve_calls,
            pinned_tag=pinned_tag,
            chunk_subcalls=batch_size,
        )
        try:
            resolved_addrs: dict[str, str] = {}
            for (name, _), (ok, ret_bytes) in zip(resolve_specs, resolve_res, strict=True):
                if not ok:
                    raise MalformedResponse(f"RocketStorage.getAddress({name}) reverted")
                addr = decode_word_address(ret_bytes, f"RocketStorage.getAddress({name})")
                if addr == ZERO_ADDRESS:
                    raise MalformedResponse(f"RocketStorage.getAddress({name}) resolved zero")
                resolved_addrs[name] = addr
            if len(set(resolved_addrs.values())) != len(resolve_specs):
                raise MalformedResponse("RocketStorage resolved colliding registry addresses")
        except MalformedResponse as exc:
            raise ScanFault(
                "resolve_contracts",
                "MalformedResponse",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc

        node_manager_address = resolved_addrs["rocketNodeManager"]
        megapool_factory_address = resolved_addrs["rocketMegapoolFactory"]
        node_distributor_factory_address = resolved_addrs["rocketNodeDistributorFactory"]
        deposit_pool_address = resolved_addrs["rocketDepositPool"]

        # Phase 1b: Query protocol state + total node count at pinned_block.
        state_calls: list[tuple[str, bool, bytes]] = [
            (node_manager_address, False, _SEL_GET_NODE_COUNT_BYTES),
            (RETH_TOKEN_ADDRESS, False, _SEL_GET_TOTAL_COLLATERAL_BYTES),
            (RETH_TOKEN_ADDRESS, False, _SEL_GET_EXCHANGE_RATE_BYTES),
            (deposit_pool_address, False, _SEL_GET_BALANCE_BYTES),
            (deposit_pool_address, False, _SEL_GET_EXCESS_BALANCE_BYTES),
        ]
        state_res = rpc.multicall3_chunked(
            "protocol_state",
            state_calls,
            pinned_tag=pinned_tag,
            chunk_subcalls=batch_size,
        )
        try:
            if not all(ok for ok, _ in state_res):
                raise MalformedResponse("protocol_state subcall reverted")
            total_nodes_onchain = decode_word_uint256(
                state_res[0][1], "RocketNodeManager.getNodeCount"
            )
            reth_total_collateral_wei = decode_word_uint256(
                state_res[1][1], "RocketTokenRETH.getTotalCollateral"
            )
            reth_exchange_rate_wad = decode_word_uint256(
                state_res[2][1], "RocketTokenRETH.getExchangeRate"
            )
            deposit_pool_balance_wei = decode_word_uint256(
                state_res[3][1], "RocketDepositPool.getBalance"
            )
            deposit_pool_excess_wei = decode_word_uint256(
                state_res[4][1], "RocketDepositPool.getExcessBalance"
            )
            if reth_exchange_rate_wad == 0:
                raise MalformedResponse("RocketTokenRETH.getExchangeRate returned zero")
        except MalformedResponse as exc:
            raise ScanFault(
                "protocol_state",
                "MalformedResponse",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc

        # Phase 2: Enumerate node addresses via packed getNodeAddresses(offset, limit) pages.
        pages, target_nodes = plan_node_pages(
            total_nodes_onchain,
            scan_mode=scan_mode,
            max_nodes=max_nodes,
            node_page_size=node_page_size,
        )
        scanned_nodes: list[str] = []
        if pages:
            pages_per_call = min(batch_size, MAX_NODE_PAGES_PER_MULTICALL)
            phase2_rpcs = _ceil_div(len(pages), pages_per_call)
            rpc.require_headroom("enumerate_nodes", phase2_rpcs + 1)

            page_calls = [
                (
                    node_manager_address,
                    False,
                    encode_get_node_addresses_calldata(offset, limit),
                )
                for offset, limit in pages
            ]
            page_res = rpc.multicall3_chunked(
                "enumerate_nodes",
                page_calls,
                pinned_tag=pinned_tag,
                chunk_subcalls=pages_per_call,
            )
            collected_nodes: list[str] = []
            seen_nodes: set[str] = set()
            try:
                for (offset, limit), (ok, ret_bytes) in zip(pages, page_res, strict=True):
                    if not ok:
                        raise MalformedResponse(f"getNodeAddresses({offset}, {limit}) reverted")
                    addrs = decode_address_array(ret_bytes, f"getNodeAddresses({offset}, {limit})")
                    if len(addrs) != limit:
                        raise MalformedResponse(
                            f"getNodeAddresses({offset}, {limit}) returned {len(addrs)} != {limit}"
                        )
                    for addr in addrs:
                        if addr == ZERO_ADDRESS:
                            raise MalformedResponse(
                                f"getNodeAddresses({offset}, {limit}) contained zero address"
                            )
                        if addr in seen_nodes:
                            raise MalformedResponse(f"duplicate node address {addr}")
                        seen_nodes.add(addr)
                        collected_nodes.append(addr)
            except MalformedResponse as exc:
                raise ScanFault(
                    "enumerate_nodes",
                    "MalformedResponse",
                    str(exc),
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                ) from exc

            if scan_mode == "strided" and len(collected_nodes) > target_nodes:
                scanned_nodes = select_strided_nodes(collected_nodes, target_nodes)
            else:
                scanned_nodes = collected_nodes[:target_nodes]

        # Phase 3: Discover deployed Saturn-1 Megapools & initialized RocketNodeDistributors.
        deployed_megapools: list[tuple[str, str]] = []
        initialised_distributors: list[tuple[str, str]] = []
        seen_megapool_addrs: set[str] = set()
        seen_distributor_addrs: set[str] = set()

        if scanned_nodes:
            calls_per_node = 2 if skip_node_distributors else 4
            phase3_rpcs = _ceil_div(len(scanned_nodes), batch_size)
            rpc.require_headroom("discover_contracts", phase3_rpcs + 1)

            discover_calls: list[tuple[str, bool, bytes]] = []
            for node_addr in scanned_nodes:
                discover_calls.append(
                    (
                        megapool_factory_address,
                        False,
                        encode_address_arg_calldata(_SEL_GET_MEGAPOOL_DEPLOYED_BYTES, node_addr),
                    )
                )
                discover_calls.append(
                    (
                        megapool_factory_address,
                        False,
                        encode_address_arg_calldata(_SEL_GET_EXPECTED_ADDRESS_BYTES, node_addr),
                    )
                )
                if not skip_node_distributors:
                    discover_calls.append(
                        (
                            node_manager_address,
                            False,
                            encode_address_arg_calldata(
                                _SEL_GET_FEE_DISTRIBUTOR_INITIALISED_BYTES, node_addr
                            ),
                        )
                    )
                    discover_calls.append(
                        (
                            node_distributor_factory_address,
                            False,
                            encode_address_arg_calldata(_SEL_GET_PROXY_ADDRESS_BYTES, node_addr),
                        )
                    )

            discover_res = rpc.multicall3_chunked(
                "discover_contracts",
                discover_calls,
                pinned_tag=pinned_tag,
                chunk_subcalls=batch_size * calls_per_node,
            )
            try:
                for idx, node_addr in enumerate(scanned_nodes):
                    base = idx * calls_per_node
                    ok_dep, raw_dep = discover_res[base]
                    ok_exp, raw_exp = discover_res[base + 1]
                    if not ok_dep or not ok_exp:
                        raise MalformedResponse(f"megapool discovery reverted for node {node_addr}")
                    is_deployed = decode_word_bool(raw_dep, f"getMegapoolDeployed({node_addr})")
                    mp_addr = decode_word_address(raw_exp, f"getExpectedAddress({node_addr})")
                    if is_deployed:
                        if mp_addr == ZERO_ADDRESS:
                            raise MalformedResponse(
                                f"deployed megapool resolved zero address for node {node_addr}"
                            )
                        if mp_addr in seen_megapool_addrs or mp_addr in seen_distributor_addrs:
                            raise MalformedResponse(f"duplicate megapool address {mp_addr}")
                        seen_megapool_addrs.add(mp_addr)
                        deployed_megapools.append((node_addr, mp_addr))

                    if not skip_node_distributors:
                        ok_init, raw_init = discover_res[base + 2]
                        ok_proxy, raw_proxy = discover_res[base + 3]
                        if not ok_init or not ok_proxy:
                            raise MalformedResponse(
                                f"distributor discovery reverted for node {node_addr}"
                            )
                        is_init = decode_word_bool(
                            raw_init, f"getFeeDistributorInitialised({node_addr})"
                        )
                        dist_addr = decode_word_address(raw_proxy, f"getProxyAddress({node_addr})")
                        if is_init:
                            if dist_addr == ZERO_ADDRESS:
                                raise MalformedResponse(
                                    f"initialised distributor resolved zero for node {node_addr}"
                                )
                            if (
                                dist_addr in seen_distributor_addrs
                                or dist_addr in seen_megapool_addrs
                            ):
                                raise MalformedResponse(
                                    f"duplicate or colliding distributor address {dist_addr}"
                                )
                            seen_distributor_addrs.add(dist_addr)
                            initialised_distributors.append((node_addr, dist_addr))
            except MalformedResponse as exc:
                raise ScanFault(
                    "discover_contracts",
                    "MalformedResponse",
                    str(exc),
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                ) from exc

        # Phase 4: Inspect every deployed Saturn-1 Megapool.
        megapools_active_validators_total = 0
        megapools_with_balance = 0
        megapools_refund_only = 0
        megapools_distributable = 0
        megapool_distributable_eth_wei = 0
        megapool_protocol_share_eth_wei = 0
        megapools_exit_locked = 0
        megapool_exit_locked_distributable_eth_wei = 0
        megapool_exit_locked_protocol_share_eth_wei = 0
        megapool_refund_balance_eth_wei = 0
        raw_candidates: list[dict[str, Any]] = []
        raw_exit_locked: list[dict[str, Any]] = []

        if deployed_megapools:
            mp_per_call = min(batch_size, MAX_MEGAPOOLS_PER_MULTICALL)
            phase4_rpcs = _ceil_div(len(deployed_megapools), mp_per_call)
            rpc.require_headroom("megapool_state", phase4_rpcs + 1)

            mp_calls: list[tuple[str, bool, bytes]] = []
            for _, mp_addr in deployed_megapools:
                mp_calls.extend(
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
                        (mp_addr, False, _SEL_GET_EXITING_VALIDATOR_COUNT_BYTES),
                        (mp_addr, False, _SEL_GET_DEBT_BYTES),
                    )
                )

            mp_res = rpc.multicall3_chunked(
                "megapool_state",
                mp_calls,
                pinned_tag=pinned_tag,
                chunk_subcalls=mp_per_call * _MEGAPOOL_STATE_CALLS,
            )
            try:
                for idx, (node_addr, mp_addr) in enumerate(deployed_megapools):
                    base = idx * _MEGAPOOL_STATE_CALLS
                    chunk = mp_res[base : base + _MEGAPOOL_STATE_CALLS]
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
                    exiting_validator_count = decode_word_uint256(
                        chunk[5][1], f"{mp_addr}.getExitingValidatorCount"
                    )
                    debt_wei = decode_word_uint256(chunk[6][1], f"{mp_addr}.getDebt")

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

                    megapools_active_validators_total += active_validator_count
                    megapool_refund_balance_eth_wei += refund_value_wei
                    if eth_balance_wei > 0:
                        megapools_with_balance += 1

                    if reth_rewards_wei > 0:
                        be_wei = compute_breakeven_base_fee_wei(reth_rewards_wei, megapool_gas_cost)
                        if exiting_validator_count == 0:
                            megapools_distributable += 1
                            megapool_distributable_eth_wei += pending_rewards_wei
                            megapool_protocol_share_eth_wei += reth_rewards_wei
                            raw_candidates.append(
                                {
                                    "address": mp_addr,
                                    "node_address": node_addr,
                                    "source_kind": "megapool",
                                    "eth_balance_wei": eth_balance_wei,
                                    "distributable_balance_wei": pending_rewards_wei,
                                    "protocol_share_eth_wei": reth_rewards_wei,
                                    "refund_value_wei": refund_value_wei,
                                    "active_validator_count": active_validator_count,
                                    "exiting_validator_count": 0,
                                    "debt_wei": debt_wei,
                                    "gas_cost": megapool_gas_cost,
                                    "breakeven_base_fee_wei": be_wei,
                                    "allowlisted": True,
                                }
                            )
                        else:
                            megapools_exit_locked += 1
                            megapool_exit_locked_distributable_eth_wei += pending_rewards_wei
                            megapool_exit_locked_protocol_share_eth_wei += reth_rewards_wei
                            raw_exit_locked.append(
                                {
                                    "address": mp_addr,
                                    "node_address": node_addr,
                                    "source_kind": "megapool",
                                    "eth_balance_wei": eth_balance_wei,
                                    "distributable_balance_wei": pending_rewards_wei,
                                    "protocol_share_eth_wei": reth_rewards_wei,
                                    "refund_value_wei": refund_value_wei,
                                    "active_validator_count": active_validator_count,
                                    "exiting_validator_count": exiting_validator_count,
                                    "debt_wei": debt_wei,
                                    "gas_cost": megapool_gas_cost,
                                    "breakeven_base_fee_wei": be_wei,
                                    "lock_reason": LOCK_REASON_PENDING_VALIDATOR_EXIT,
                                }
                            )
                    elif eth_balance_wei > 0 and pending_rewards_wei == 0 and refund_value_wei > 0:
                        megapools_refund_only += 1
            except MalformedResponse as exc:
                raise ScanFault(
                    "megapool_state",
                    "MalformedResponse",
                    str(exc),
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                ) from exc

        # Phase 5: Inspect initialized RocketNodeDistributors (unless skipped).
        node_distributors_with_balance = 0
        node_distributors_distributable = 0
        node_distributor_distributable_eth_wei = 0
        node_distributor_protocol_share_eth_wei = 0

        if not skip_node_distributors and initialised_distributors:
            # Step 5a: Cheap balance screening (256 per call at default batch_size=128).
            bal_per_call = min(MAX_DISTRIBUTOR_BALANCES_PER_MULTICALL, batch_size * 2)
            phase5a_rpcs = _ceil_div(len(initialised_distributors), bal_per_call)
            rpc.require_headroom("distributor_balances", phase5a_rpcs + 1)

            bal_calls = [
                (
                    MULTICALL3_ADDRESS,
                    False,
                    encode_address_arg_calldata(_SEL_GET_ETH_BALANCE_BYTES, dist_addr),
                )
                for _, dist_addr in initialised_distributors
            ]
            bal_res = rpc.multicall3_chunked(
                "distributor_balances",
                bal_calls,
                pinned_tag=pinned_tag,
                chunk_subcalls=bal_per_call,
            )
            nonzero_distributors: list[tuple[str, str, int]] = []
            try:
                for (node_addr, dist_addr), (ok, ret_bytes) in zip(
                    initialised_distributors, bal_res, strict=True
                ):
                    if not ok:
                        raise MalformedResponse(f"{dist_addr}.getEthBalance reverted")
                    eth_bal = decode_word_uint256(ret_bytes, f"{dist_addr}.getEthBalance")
                    if eth_bal > 0:
                        nonzero_distributors.append((node_addr, dist_addr, eth_bal))
            except MalformedResponse as exc:
                raise ScanFault(
                    "distributor_balances",
                    "MalformedResponse",
                    str(exc),
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                ) from exc

            node_distributors_with_balance = len(nonzero_distributors)

            # Step 5b: Query getUserShare() + getNodeShare() ONLY for non-zero distributors.
            if nonzero_distributors:
                phase5b_rpcs = _ceil_div(len(nonzero_distributors), batch_size)
                rpc.require_headroom("distributor_shares", phase5b_rpcs + 1)

                share_calls: list[tuple[str, bool, bytes]] = []
                for _, dist_addr, _ in nonzero_distributors:
                    share_calls.append((dist_addr, False, _SEL_GET_USER_SHARE_BYTES))
                    share_calls.append((dist_addr, False, _SEL_GET_NODE_SHARE_BYTES))

                share_res = rpc.multicall3_chunked(
                    "distributor_shares",
                    share_calls,
                    pinned_tag=pinned_tag,
                    chunk_subcalls=batch_size * _DISTRIBUTOR_SHARE_CALLS,
                )
                try:
                    for idx, (node_addr, dist_addr, eth_bal) in enumerate(nonzero_distributors):
                        base = idx * _DISTRIBUTOR_SHARE_CALLS
                        ok_user, raw_user = share_res[base]
                        ok_node, raw_node = share_res[base + 1]
                        if not ok_user or not ok_node:
                            raise MalformedResponse(
                                f"{dist_addr} getUserShare/getNodeShare reverted"
                            )
                        user_share_wei = decode_word_uint256(raw_user, f"{dist_addr}.getUserShare")
                        node_share_wei = decode_word_uint256(raw_node, f"{dist_addr}.getNodeShare")
                        if node_share_wei + user_share_wei != eth_bal:
                            raise MalformedResponse(
                                f"{dist_addr} node_share ({node_share_wei}) + user_share "
                                f"({user_share_wei}) != eth_balance ({eth_bal})"
                            )
                        if user_share_wei > 0:
                            node_distributors_distributable += 1
                            node_distributor_distributable_eth_wei += eth_bal
                            node_distributor_protocol_share_eth_wei += user_share_wei
                            raw_candidates.append(
                                {
                                    "address": dist_addr,
                                    "node_address": node_addr,
                                    "source_kind": "node_distributor",
                                    "eth_balance_wei": eth_bal,
                                    "distributable_balance_wei": eth_bal,
                                    "protocol_share_eth_wei": user_share_wei,
                                    "refund_value_wei": 0,
                                    "active_validator_count": 0,
                                    "exiting_validator_count": 0,
                                    "debt_wei": 0,
                                    "gas_cost": node_distributor_gas_cost,
                                    "breakeven_base_fee_wei": compute_breakeven_base_fee_wei(
                                        user_share_wei, node_distributor_gas_cost
                                    ),
                                    "allowlisted": True,
                                }
                            )
                except MalformedResponse as exc:
                    raise ScanFault(
                        "distributor_shares",
                        "MalformedResponse",
                        str(exc),
                        requests_used=rpc.count,
                        evidence=rpc.evidence,
                    ) from exc

        # Phase 6: Final pinned-block reorg verification across multi-phase snapshot.
        rpc.require_headroom("reorg_check", 1)
        raw_reorg = rpc.call("reorg_check", "eth_getBlockByNumber", [pinned_tag, False])
        try:
            _, final_hash, final_timestamp, final_base_fee = _parse_block_header(
                raw_reorg, expected_number=pinned_block
            )
        except MalformedResponse as exc:
            raise ScanFault(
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
            raise ScanFault(
                "reorg_check",
                "ReorgDetected",
                f"pinned block {pinned_block} changed during scan ({block_hash} -> {final_hash})",
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )
    finally:
        if owned_client is not None:
            owned_client.close()

    # Deterministic pure-integer rational sorting and serialization.
    ranked = sort_candidates(raw_candidates)
    ranked_exit_locked = sort_exit_locked_megapools(raw_exit_locked)
    total_distributable_candidates = megapools_distributable + node_distributors_distributable
    total_protocol_share_eth_wei = (
        megapool_protocol_share_eth_wei + node_distributor_protocol_share_eth_wei
    )
    candidates_exceeding_100bps_breakeven = sum(
        1 for row in ranked if row["breakeven_base_fee_wei"] >= base_fee_wei
    )

    candidates_out: list[dict[str, Any]] = [
        {
            "address": row["address"],
            "node_address": row["node_address"],
            "source_kind": row["source_kind"],
            "eth_balance_wei": str(row["eth_balance_wei"]),
            "distributable_balance_wei": str(row["distributable_balance_wei"]),
            "protocol_share_eth_wei": str(row["protocol_share_eth_wei"]),
            "refund_value_wei": str(row["refund_value_wei"]),
            "active_validator_count": row["active_validator_count"],
            "exiting_validator_count": row["exiting_validator_count"],
            "debt_wei": str(row["debt_wei"]),
            "gas_cost": row["gas_cost"],
            "breakeven_base_fee_wei": str(row["breakeven_base_fee_wei"]),
            "allowlisted": True,
        }
        for row in ranked[:MAX_RETAINED_CANDIDATES]
    ]
    exit_locked_out: list[dict[str, Any]] = [
        {
            "address": row["address"],
            "node_address": row["node_address"],
            "source_kind": "megapool",
            "eth_balance_wei": str(row["eth_balance_wei"]),
            "distributable_balance_wei": str(row["distributable_balance_wei"]),
            "protocol_share_eth_wei": str(row["protocol_share_eth_wei"]),
            "refund_value_wei": str(row["refund_value_wei"]),
            "active_validator_count": row["active_validator_count"],
            "exiting_validator_count": row["exiting_validator_count"],
            "debt_wei": str(row["debt_wei"]),
            "gas_cost": row["gas_cost"],
            "breakeven_base_fee_wei": str(row["breakeven_base_fee_wei"]),
            "lock_reason": LOCK_REASON_PENDING_VALIDATOR_EXIT,
        }
        for row in ranked_exit_locked
    ]

    evidence_list = list(rpc.evidence)
    evidence_digest = sha256_hex(canonical_json(evidence_list))
    provenance: dict[str, Any] = {
        "chain_id": CHAIN_ID,
        "rpc_url_redacted": redacted_url,
        "rocket_storage_address": ROCKET_STORAGE_ADDRESS,
        "node_manager_address": node_manager_address,
        "megapool_factory_address": megapool_factory_address,
        "node_distributor_factory_address": node_distributor_factory_address,
        "deposit_pool_address": deposit_pool_address,
        "reth_address": RETH_TOKEN_ADDRESS,
        "multicall3_address": MULTICALL3_ADDRESS,
        "block_number": pinned_block,
        "block_hash": block_hash,
        "block_timestamp": block_timestamp,
        "base_fee_per_gas_wei": str(base_fee_wei),
        "scan_mode": scan_mode,
        "skip_node_distributors": skip_node_distributors,
        "megapool_gas_cost": megapool_gas_cost,
        "node_distributor_gas_cost": node_distributor_gas_cost,
        "requests_used": rpc.count,
        "rpc_cost_usd_micros": 0,
        "evidence_count": len(evidence_list),
        "evidence_digest_sha256": evidence_digest,
    }
    protocol_state: dict[str, Any] = {
        "reth_total_collateral_wei": str(reth_total_collateral_wei),
        "reth_exchange_rate_wad": str(reth_exchange_rate_wad),
        "deposit_pool_balance_wei": str(deposit_pool_balance_wei),
        "deposit_pool_excess_wei": str(deposit_pool_excess_wei),
        "total_nodes_onchain": total_nodes_onchain,
        "nodes_scanned": len(scanned_nodes),
    }
    summary: dict[str, Any] = {
        "megapools_deployed": len(deployed_megapools),
        "megapools_active_validators_total": megapools_active_validators_total,
        "megapools_with_balance": megapools_with_balance,
        "megapools_refund_only": megapools_refund_only,
        "megapools_distributable": megapools_distributable,
        "megapool_distributable_eth_wei": str(megapool_distributable_eth_wei),
        "megapool_protocol_share_eth_wei": str(megapool_protocol_share_eth_wei),
        "megapools_exit_locked": megapools_exit_locked,
        "megapool_exit_locked_distributable_eth_wei": str(
            megapool_exit_locked_distributable_eth_wei
        ),
        "megapool_exit_locked_protocol_share_eth_wei": str(
            megapool_exit_locked_protocol_share_eth_wei
        ),
        "megapool_refund_balance_eth_wei": str(megapool_refund_balance_eth_wei),
        "node_distributors_initialised": len(initialised_distributors),
        "node_distributors_with_balance": node_distributors_with_balance,
        "node_distributors_distributable": node_distributors_distributable,
        "node_distributor_distributable_eth_wei": str(node_distributor_distributable_eth_wei),
        "node_distributor_protocol_share_eth_wei": str(node_distributor_protocol_share_eth_wei),
        "total_distributable_candidates": total_distributable_candidates,
        "total_protocol_share_eth_wei": str(total_protocol_share_eth_wei),
        "candidates_exceeding_100bps_breakeven": candidates_exceeding_100bps_breakeven,
    }

    report = seal_scan_report(
        {
            "schema": SCAN_SCHEMA,
            "provenance": provenance,
            "protocol_state": protocol_state,
            "summary": summary,
            "candidates": candidates_out,
            "exit_locked_megapools": exit_locked_out,
            "evidence": evidence_list,
            **_authority_flags(),
        }
    )
    if not verify_saturn_inflow_scan_report(report):
        raise ValueError("internal self-verification failed on freshly built saturn inflow scan")
    return report


# ---------------------------------------------------------------------------
# Fail-closed verifier
# ---------------------------------------------------------------------------


def _verify_provenance(prov: object, evidence: object) -> tuple[int, bool, int, int] | None:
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
    if prov["reth_address"] != RETH_TOKEN_ADDRESS:
        return None
    if prov["multicall3_address"] != MULTICALL3_ADDRESS:
        return None

    resolved_fields = (
        "node_manager_address",
        "megapool_factory_address",
        "node_distributor_factory_address",
        "deposit_pool_address",
    )
    resolved_addrs: list[str] = []
    for field in resolved_fields:
        addr = prov[field]
        if not _is_lower_addr(addr) or addr == ZERO_ADDRESS:
            return None
        resolved_addrs.append(addr)
    if len(set(resolved_addrs)) != len(resolved_fields):
        return None

    block_number = prov["block_number"]
    block_hash = prov["block_hash"]
    block_ts = prov["block_timestamp"]
    base_fee_str = prov["base_fee_per_gas_wei"]
    scan_mode = prov["scan_mode"]
    skip_nd = prov["skip_node_distributors"]
    mp_gas = prov["megapool_gas_cost"]
    nd_gas = prov["node_distributor_gas_cost"]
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
        or type(skip_nd) is not bool
        or type(mp_gas) is not int
        or not (MIN_SOURCE_GAS_COST <= mp_gas <= MAX_SOURCE_GAS_COST)
        or type(nd_gas) is not int
        or not (MIN_SOURCE_GAS_COST <= nd_gas <= MAX_SOURCE_GAS_COST)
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
    return int(base_fee_str, 10), skip_nd, mp_gas, nd_gas


def _verify_protocol_state(ps: object) -> int | None:
    if not isinstance(ps, Mapping) or set(ps) != _PROTOCOL_STATE_KEYS:
        return None
    coll = ps["reth_total_collateral_wei"]
    rate = ps["reth_exchange_rate_wad"]
    dp_bal = ps["deposit_pool_balance_wei"]
    dp_exc = ps["deposit_pool_excess_wei"]
    total_nodes = ps["total_nodes_onchain"]
    nodes_scanned = ps["nodes_scanned"]
    if (
        not _is_nonneg_dec_str(coll)
        or not _is_pos_dec_str(rate)
        or not _is_nonneg_dec_str(dp_bal)
        or not _is_nonneg_dec_str(dp_exc)
        or type(total_nodes) is not int
        or total_nodes < 0
        or type(nodes_scanned) is not int
        or nodes_scanned < 0
        or nodes_scanned > total_nodes
        or nodes_scanned > MAX_NODES_SAFETY_CAP
    ):
        return None
    return nodes_scanned


def _verify_summary_and_candidates(
    summary: object,
    candidates: object,
    exit_locked_megapools: object,
    *,
    nodes_scanned: int,
    skip_node_distributors: bool,
    base_fee_wei: int,
    megapool_gas_cost: int,
    node_distributor_gas_cost: int,
) -> bool:
    if not isinstance(summary, Mapping) or set(summary) != _SUMMARY_KEYS:
        return False
    if not isinstance(candidates, list) or not isinstance(exit_locked_megapools, list):
        return False

    mp_dep = summary["megapools_deployed"]
    mp_val = summary["megapools_active_validators_total"]
    mp_bal = summary["megapools_with_balance"]
    mp_ref = summary["megapools_refund_only"]
    mp_dist_cnt = summary["megapools_distributable"]
    mp_dist_s = summary["megapool_distributable_eth_wei"]
    mp_proto_s = summary["megapool_protocol_share_eth_wei"]
    mp_lock_cnt = summary["megapools_exit_locked"]
    mp_lock_dist_s = summary["megapool_exit_locked_distributable_eth_wei"]
    mp_lock_proto_s = summary["megapool_exit_locked_protocol_share_eth_wei"]
    mp_ref_s = summary["megapool_refund_balance_eth_wei"]
    nd_init = summary["node_distributors_initialised"]
    nd_bal = summary["node_distributors_with_balance"]
    nd_dist_cnt = summary["node_distributors_distributable"]
    nd_dist_s = summary["node_distributor_distributable_eth_wei"]
    nd_proto_s = summary["node_distributor_protocol_share_eth_wei"]
    tot_cands = summary["total_distributable_candidates"]
    tot_proto_s = summary["total_protocol_share_eth_wei"]
    be_cnt = summary["candidates_exceeding_100bps_breakeven"]

    if (
        not _is_nonneg_int(mp_dep)
        or not _is_nonneg_int(mp_val)
        or not _is_nonneg_int(mp_bal)
        or not _is_nonneg_int(mp_ref)
        or not _is_nonneg_int(mp_dist_cnt)
        or not _is_nonneg_int(mp_lock_cnt)
        or not _is_nonneg_int(nd_init)
        or not _is_nonneg_int(nd_bal)
        or not _is_nonneg_int(nd_dist_cnt)
        or not _is_nonneg_int(tot_cands)
        or not _is_nonneg_int(be_cnt)
        or not _is_nonneg_dec_str(mp_dist_s)
        or not _is_nonneg_dec_str(mp_proto_s)
        or not _is_nonneg_dec_str(mp_lock_dist_s)
        or not _is_nonneg_dec_str(mp_lock_proto_s)
        or not _is_nonneg_dec_str(mp_ref_s)
        or not _is_nonneg_dec_str(nd_dist_s)
        or not _is_nonneg_dec_str(nd_proto_s)
        or not _is_nonneg_dec_str(tot_proto_s)
    ):
        return False

    if (
        mp_dep > nodes_scanned
        or mp_bal > mp_dep
        or mp_ref + mp_dist_cnt + mp_lock_cnt > mp_bal
        or (skip_node_distributors and nd_init != 0)
        or nd_init > nodes_scanned
        or nd_bal > nd_init
        or nd_dist_cnt > nd_bal
        or tot_cands != mp_dist_cnt + nd_dist_cnt
        or be_cnt > tot_cands
    ):
        return False

    mp_dist_wei = int(mp_dist_s, 10)
    mp_proto_wei = int(mp_proto_s, 10)
    mp_lock_dist_wei = int(mp_lock_dist_s, 10)
    mp_lock_proto_wei = int(mp_lock_proto_s, 10)
    mp_ref_wei = int(mp_ref_s, 10)
    nd_dist_wei = int(nd_dist_s, 10)
    nd_proto_wei = int(nd_proto_s, 10)
    tot_proto_wei = int(tot_proto_s, 10)

    if mp_dep == 0 and (mp_val != 0 or mp_ref_wei != 0):
        return False
    if mp_proto_wei > mp_dist_wei or mp_lock_proto_wei > mp_lock_dist_wei:
        return False
    if nd_proto_wei > nd_dist_wei:
        return False
    if mp_dist_cnt == 0 and (mp_dist_wei != 0 or mp_proto_wei != 0):
        return False
    if mp_dist_cnt > 0 and mp_proto_wei < mp_dist_cnt:
        return False
    if mp_lock_cnt == 0 and (mp_lock_dist_wei != 0 or mp_lock_proto_wei != 0):
        return False
    if mp_lock_cnt > 0 and mp_lock_proto_wei < mp_lock_cnt:
        return False
    if nd_dist_cnt == 0 and (nd_dist_wei != 0 or nd_proto_wei != 0):
        return False
    if nd_dist_cnt > 0 and nd_proto_wei < nd_dist_cnt:
        return False
    if tot_proto_wei != mp_proto_wei + nd_proto_wei:
        return False

    expected_len = min(tot_cands, MAX_RETAINED_CANDIDATES)
    if len(candidates) != expected_len or len(exit_locked_megapools) != mp_lock_cnt:
        return False

    seen_addrs: set[str] = set()
    prev_tuple: tuple[int, int, str] | None = None
    mp_seen = 0
    mp_dist_sum = 0
    mp_proto_sum = 0
    mp_ref_sum = 0
    mp_val_sum = 0
    nd_seen = 0
    nd_dist_sum = 0
    nd_proto_sum = 0
    pass_count = 0

    for row in candidates:
        if not isinstance(row, Mapping) or set(row) != _CANDIDATE_KEYS:
            return False
        addr = row["address"]
        node_addr = row["node_address"]
        kind = row["source_kind"]
        eth_s = row["eth_balance_wei"]
        dist_s = row["distributable_balance_wei"]
        proto_s = row["protocol_share_eth_wei"]
        ref_s = row["refund_value_wei"]
        active_val = row["active_validator_count"]
        exiting_val = row["exiting_validator_count"]
        debt_s = row["debt_wei"]
        gas_cost = row["gas_cost"]
        be_s = row["breakeven_base_fee_wei"]
        allowlisted = row["allowlisted"]

        if (
            not _is_lower_addr(addr)
            or addr == ZERO_ADDRESS
            or addr in seen_addrs
            or not _is_lower_addr(node_addr)
            or node_addr == ZERO_ADDRESS
            or type(kind) is not str
            or kind not in SOURCE_KINDS
            or not _is_pos_dec_str(eth_s)
            or not _is_pos_dec_str(dist_s)
            or not _is_pos_dec_str(proto_s)
            or not _is_nonneg_dec_str(ref_s)
            or not _is_nonneg_int(active_val)
            or type(exiting_val) is not int
            or exiting_val != 0
            or not _is_nonneg_dec_str(debt_s)
            or not _is_pos_int(gas_cost)
            or not _is_nonneg_dec_str(be_s)
            or allowlisted is not True
        ):
            return False

        eth_wei = int(eth_s, 10)
        dist_wei = int(dist_s, 10)
        proto_wei = int(proto_s, 10)
        ref_wei = int(ref_s, 10)
        be_wei = int(be_s, 10)
        if not (1 <= proto_wei <= dist_wei <= eth_wei):
            return False

        if kind == "megapool":
            if gas_cost != megapool_gas_cost:
                return False
            mp_seen += 1
            mp_dist_sum += dist_wei
            mp_proto_sum += proto_wei
            mp_ref_sum += ref_wei
            mp_val_sum += active_val
        else:
            if (
                skip_node_distributors
                or gas_cost != node_distributor_gas_cost
                or dist_wei != eth_wei
                or ref_wei != 0
                or active_val != 0
                or debt_s != "0"
            ):
                return False
            nd_seen += 1
            nd_dist_sum += dist_wei
            nd_proto_sum += proto_wei

        expected_be = compute_breakeven_base_fee_wei(proto_wei, gas_cost)
        if be_wei != expected_be:
            return False

        if prev_tuple is not None:
            p_proto, p_gas, p_addr = prev_tuple
            lhs = p_proto * gas_cost
            rhs = proto_wei * p_gas
            ordered = (
                lhs > rhs
                or (lhs == rhs and p_proto > proto_wei)
                or (lhs == rhs and p_proto == proto_wei and p_addr < addr)
            )
            if not ordered:
                return False
        prev_tuple = (proto_wei, gas_cost, addr)
        seen_addrs.add(addr)
        if be_wei >= base_fee_wei:
            pass_count += 1

    prev_lock: tuple[int, str] | None = None
    lock_dist_sum = 0
    lock_proto_sum = 0
    lock_ref_sum = 0
    lock_val_sum = 0

    for row in exit_locked_megapools:
        if not isinstance(row, Mapping) or set(row) != _EXIT_LOCKED_MEGAPOOL_KEYS:
            return False
        addr = row["address"]
        node_addr = row["node_address"]
        kind = row["source_kind"]
        eth_s = row["eth_balance_wei"]
        dist_s = row["distributable_balance_wei"]
        proto_s = row["protocol_share_eth_wei"]
        ref_s = row["refund_value_wei"]
        active_val = row["active_validator_count"]
        exiting_val = row["exiting_validator_count"]
        debt_s = row["debt_wei"]
        gas_cost = row["gas_cost"]
        be_s = row["breakeven_base_fee_wei"]
        lock_reason = row["lock_reason"]

        if (
            not _is_lower_addr(addr)
            or addr == ZERO_ADDRESS
            or addr in seen_addrs
            or not _is_lower_addr(node_addr)
            or node_addr == ZERO_ADDRESS
            or kind != "megapool"
            or not _is_pos_dec_str(eth_s)
            or not _is_pos_dec_str(dist_s)
            or not _is_pos_dec_str(proto_s)
            or not _is_nonneg_dec_str(ref_s)
            or not _is_nonneg_int(active_val)
            or not _is_pos_int(exiting_val)
            or not _is_nonneg_dec_str(debt_s)
            or not _is_pos_int(gas_cost)
            or gas_cost != megapool_gas_cost
            or not _is_nonneg_dec_str(be_s)
            or lock_reason != LOCK_REASON_PENDING_VALIDATOR_EXIT
        ):
            return False

        eth_wei = int(eth_s, 10)
        dist_wei = int(dist_s, 10)
        proto_wei = int(proto_s, 10)
        ref_wei = int(ref_s, 10)
        be_wei = int(be_s, 10)
        if not (1 <= proto_wei <= dist_wei <= eth_wei):
            return False
        if be_wei != compute_breakeven_base_fee_wei(proto_wei, gas_cost):
            return False

        if prev_lock is not None:
            p_proto, p_addr = prev_lock
            if not (p_proto > proto_wei or (p_proto == proto_wei and p_addr < addr)):
                return False
        prev_lock = (proto_wei, addr)
        seen_addrs.add(addr)
        lock_dist_sum += dist_wei
        lock_proto_sum += proto_wei
        lock_ref_sum += ref_wei
        lock_val_sum += active_val

    if lock_dist_sum != mp_lock_dist_wei or lock_proto_sum != mp_lock_proto_wei:
        return False
    if mp_val_sum + lock_val_sum > mp_val or mp_ref_sum + lock_ref_sum + mp_ref > mp_ref_wei:
        return False

    if tot_cands <= MAX_RETAINED_CANDIDATES:
        if (
            mp_seen != mp_dist_cnt
            or mp_dist_sum != mp_dist_wei
            or mp_proto_sum != mp_proto_wei
            or nd_seen != nd_dist_cnt
            or nd_dist_sum != nd_dist_wei
            or nd_proto_sum != nd_proto_wei
            or pass_count != be_cnt
        ):
            return False
    else:
        if (
            mp_seen > mp_dist_cnt
            or mp_dist_sum > mp_dist_wei
            or mp_proto_sum > mp_proto_wei
            or nd_seen > nd_dist_cnt
            or nd_dist_sum > nd_dist_wei
            or nd_proto_sum > nd_proto_wei
        ):
            return False
        if pass_count < MAX_RETAINED_CANDIDATES:
            if be_cnt != pass_count:
                return False
        elif not (MAX_RETAINED_CANDIDATES <= be_cnt <= tot_cands):
            return False

    return True


def verify_saturn_inflow_scan_report(payload: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-saturn-inflow-scan.v1`` reports."""
    if not isinstance(payload, Mapping) or _contains_float(payload):
        return False
    if _has_unlocked_nested_authority(payload):
        return False
    if set(payload) != _REPORT_KEYS:
        return False
    if payload["schema"] != SCAN_SCHEMA:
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
    base_fee_wei, skip_nd, mp_gas, nd_gas = prov_checked

    nodes_scanned = _verify_protocol_state(payload["protocol_state"])
    if nodes_scanned is None:
        return False

    return _verify_summary_and_candidates(
        payload["summary"],
        payload["candidates"],
        payload["exit_locked_megapools"],
        nodes_scanned=nodes_scanned,
        skip_node_distributors=skip_nd,
        base_fee_wei=base_fee_wei,
        megapool_gas_cost=mp_gas,
        node_distributor_gas_cost=nd_gas,
    )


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


def render_saturn_inflow_scan_markdown(report: Mapping[str, Any]) -> str:
    """Render deterministic zero-float Markdown executive summary for a verified Saturn-1 scan."""
    if not verify_saturn_inflow_scan_report(report):
        raise ValueError("cannot render Markdown for unverified saturn inflow scan report")

    prov = report["provenance"]
    ps = report["protocol_state"]
    s = report["summary"]
    candidates = report["candidates"]
    exit_locked = report["exit_locked_megapools"]

    lines = [
        "# Rocket Pool Saturn-1 Megapool & NodeDistributor Live Pending-Rewards Scan",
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
        f"| RocketNodeManager (Resolved) | `{prov['node_manager_address']}` |",
        f"| RocketMegapoolFactory (Resolved) | `{prov['megapool_factory_address']}` |",
        (
            f"| RocketNodeDistributorFactory (Resolved) | "
            f"`{prov['node_distributor_factory_address']}` |"
        ),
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
            f"| Scan Mode / Skip Distributors | `{prov['scan_mode']}` / "
            f"`{prov['skip_node_distributors']}` |"
        ),
        (
            f"| Gas Costs (Megapool / NodeDistributor) | "
            f"`{prov['megapool_gas_cost']:,}` / `{prov['node_distributor_gas_cost']:,}` gas |"
        ),
        (
            f"| RPC Requests / Evidence | `{prov['requests_used']}` calls "
            f"(cost `{prov['rpc_cost_usd_micros']}` USD micros) |"
        ),
        f"| Evidence Digest SHA-256 | `{prov['evidence_digest_sha256']}` |",
        "",
        "## 2. Pinned Protocol State",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        (
            f"| Nodes Scanned / Total On-Chain | "
            f"`{ps['nodes_scanned']:,}` / `{ps['total_nodes_onchain']:,}` |"
        ),
        f"| rETH Total Collateral | `{_fmt_wei_eth(ps['reth_total_collateral_wei'])} ETH` |",
        f"| rETH Exchange Rate | `{_fmt_wei_eth(ps['reth_exchange_rate_wad'])} ETH/rETH` |",
        f"| DepositPool Balance | `{_fmt_wei_eth(ps['deposit_pool_balance_wei'])} ETH` |",
        f"| DepositPool Excess Balance | `{_fmt_wei_eth(ps['deposit_pool_excess_wei'])} ETH` |",
        "",
        "## 3. Saturn-1 Megapool & NodeDistributor Pending-Rewards Summary",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        (
            f"| Megapools Deployed / Active Validators | "
            f"`{s['megapools_deployed']:,}` / `{s['megapools_active_validators_total']:,}` |"
        ),
        (
            f"| Megapools With Balance / Refund-Only / Callable / Exit-Locked | "
            f"`{s['megapools_with_balance']:,}` / `{s['megapools_refund_only']:,}` / "
            f"`{s['megapools_distributable']:,}` / `{s['megapools_exit_locked']:,}` |"
        ),
        (
            f"| Megapool Callable Distributable / Protocol Share ETH | "
            f"`{_fmt_wei_eth(s['megapool_distributable_eth_wei'])} ETH` / "
            f"`{_fmt_wei_eth(s['megapool_protocol_share_eth_wei'])} ETH` |"
        ),
        (
            f"| Megapool Exit-Locked Watchlist Distributable / Protocol Share ETH | "
            f"`{_fmt_wei_eth(s['megapool_exit_locked_distributable_eth_wei'])} ETH` / "
            f"`{_fmt_wei_eth(s['megapool_exit_locked_protocol_share_eth_wei'])} ETH` |"
        ),
        (
            f"| Megapool Total Unclaimed Refund Balance | "
            f"`{_fmt_wei_eth(s['megapool_refund_balance_eth_wei'])} ETH` |"
        ),
        (
            f"| NodeDistributors Initialised / With Balance / Distributable | "
            f"`{s['node_distributors_initialised']:,}` / "
            f"`{s['node_distributors_with_balance']:,}` / "
            f"`{s['node_distributors_distributable']:,}` |"
        ),
        (
            f"| NodeDistributor Distributable / Protocol Share ETH | "
            f"`{_fmt_wei_eth(s['node_distributor_distributable_eth_wei'])} ETH` / "
            f"`{_fmt_wei_eth(s['node_distributor_protocol_share_eth_wei'])} ETH` |"
        ),
        (
            f"| Total Immediately Callable Candidates / Protocol Share ETH | "
            f"`{s['total_distributable_candidates']:,}` / "
            f"`{_fmt_wei_eth(s['total_protocol_share_eth_wei'])} ETH` |"
        ),
        (
            f"| Candidates Exceeding 100 bps Gas Breakeven | "
            f"`{s['candidates_exceeding_100bps_breakeven']:,}` / "
            f"`{s['total_distributable_candidates']:,}` |"
        ),
    ]

    lines.extend(
        [
            "",
            "## 4. Immediately Callable Candidates (Sorted by Protocol ETH / Gas)",
            "",
        ]
    )
    if candidates:
        lines.extend(
            [
                (
                    "| Rank | Source | Address | Node | ETH Balance | Distributable | "
                    "Protocol Share | Gas | Breakeven Base Fee |"
                ),
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for rank, row in enumerate(candidates[:20], start=1):
            lines.append(
                f"| {rank} | `{row['source_kind']}` | `{row['address']}` | "
                f"`{row['node_address']}` | "
                f"`{_fmt_wei_eth(row['eth_balance_wei'])} ETH` | "
                f"`{_fmt_wei_eth(row['distributable_balance_wei'])} ETH` | "
                f"`{_fmt_wei_eth(row['protocol_share_eth_wei'])} ETH` | "
                f"`{row['gas_cost']:,}` | "
                f"`{_fmt_wei_gwei(row['breakeven_base_fee_wei'])} gwei` |"
            )
    else:
        lines.append("_None immediately callable at pinned block._")

    lines.extend(
        [
            "",
            "## 5. Pending Validator Exit-Locked Unlock Watchlist (Sorted by Protocol Share)",
            "",
        ]
    )
    if exit_locked:
        lines.extend(
            [
                (
                    "| Rank | Address | Node | Exiting Vals | Active Vals | ETH Balance | "
                    "Distributable | Protocol Share | Gas | Breakeven Base Fee | Lock Reason |"
                ),
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for rank, row in enumerate(exit_locked[:20], start=1):
            lines.append(
                f"| {rank} | `{row['address']}` | `{row['node_address']}` | "
                f"`{row['exiting_validator_count']:,}` | "
                f"`{row['active_validator_count']:,}` | "
                f"`{_fmt_wei_eth(row['eth_balance_wei'])} ETH` | "
                f"`{_fmt_wei_eth(row['distributable_balance_wei'])} ETH` | "
                f"`{_fmt_wei_eth(row['protocol_share_eth_wei'])} ETH` | "
                f"`{row['gas_cost']:,}` | "
                f"`{_fmt_wei_gwei(row['breakeven_base_fee_wei'])} gwei` | "
                f"`{row['lock_reason']}` |"
            )
    else:
        lines.append("_None locked by pending validator exits at pinned block._")

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Bounded read-only Ethereum Mainnet Rocket Pool Saturn-1 Megapool & "
            "RocketNodeDistributor Multicall3 pending-rewards scanner."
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
        "--scan-mode",
        choices=("all", "latest", "strided"),
        default="all",
        help="Node enumeration mode: all, latest, or strided (default all).",
    )
    parser.add_argument(
        "--max-nodes",
        type=int,
        default=0,
        help=(
            f"Maximum nodes to scan (0 = all nodes up to safety cap {MAX_NODES_SAFETY_CAP}, "
            "default 0)."
        ),
    )
    parser.add_argument(
        "--node-page-size",
        type=int,
        default=DEFAULT_NODE_PAGE_SIZE,
        help=(
            f"Nodes per getNodeAddresses page ({MIN_NODE_PAGE_SIZE}..{MAX_NODE_PAGE_SIZE}, "
            f"default {DEFAULT_NODE_PAGE_SIZE})."
        ),
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=(
            f"Entities per Multicall3 batch ({MIN_BATCH_SIZE}..{MAX_BATCH_SIZE}, "
            f"default {DEFAULT_BATCH_SIZE})."
        ),
    )
    parser.add_argument(
        "--skip-node-distributors",
        action="store_true",
        help="Skip RocketNodeDistributor discovery and balance/share queries.",
    )
    parser.add_argument(
        "--megapool-gas-cost",
        type=int,
        default=DEFAULT_MEGAPOOL_GAS_COST,
        help=(
            f"Empirical RocketMegapool.distribute() gas cost "
            f"({MIN_SOURCE_GAS_COST}..{MAX_SOURCE_GAS_COST}, default {DEFAULT_MEGAPOOL_GAS_COST})."
        ),
    )
    parser.add_argument(
        "--node-distributor-gas-cost",
        type=int,
        default=DEFAULT_NODE_DISTRIBUTOR_GAS_COST,
        help=(
            f"Empirical RocketNodeDistributor.distribute() gas cost "
            f"({MIN_SOURCE_GAS_COST}..{MAX_SOURCE_GAS_COST}, "
            f"default {DEFAULT_NODE_DISTRIBUTOR_GAS_COST})."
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

        report = scan_saturn_inflows(
            ledger_path=args.ledger_path,
            rpc_url=args.rpc_url,
            to_block=args.to_block,
            confirmations=args.confirmations,
            scan_mode=args.scan_mode,
            max_nodes=args.max_nodes,
            node_page_size=args.node_page_size,
            batch_size=args.batch_size,
            skip_node_distributors=args.skip_node_distributors,
            megapool_gas_cost=args.megapool_gas_cost,
            node_distributor_gas_cost=args.node_distributor_gas_cost,
            max_requests=args.max_requests,
            min_interval_ms=args.min_interval_ms,
            http_timeout_s=args.http_timeout_s,
            http_post=http_post,
            clock=clock,
            sleep_ms=sleep_ms,
        )
        markdown_text = (
            render_saturn_inflow_scan_markdown(report) if args.output_md is not None else None
        )
        write_exclusive_canonical_json(args.output_json, report)
        if args.output_md is not None and markdown_text is not None:
            write_exclusive_markdown(args.output_md, markdown_text)
    except ScanFault as exc:
        print(f"scan fault ({exc.stage}/{exc.error_type}): {exc.detail}", file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    prov = report["provenance"]
    ps = report["protocol_state"]
    s = report["summary"]
    print(
        json.dumps(
            {
                "schema": report["schema"],
                "output_json": str(args.output_json),
                "output_md": None if args.output_md is None else str(args.output_md),
                "block_number": prov["block_number"],
                "requests_used": prov["requests_used"],
                "nodes_scanned": ps["nodes_scanned"],
                "megapools_deployed": s["megapools_deployed"],
                "megapools_distributable": s["megapools_distributable"],
                "megapools_exit_locked": s["megapools_exit_locked"],
                "megapool_exit_locked_protocol_share_eth_wei": s[
                    "megapool_exit_locked_protocol_share_eth_wei"
                ],
                "node_distributors_initialised": s["node_distributors_initialised"],
                "node_distributors_distributable": s["node_distributors_distributable"],
                "total_distributable_candidates": s["total_distributable_candidates"],
                "total_protocol_share_eth_wei": s["total_protocol_share_eth_wei"],
                "candidates_exceeding_100bps_breakeven": s["candidates_exceeding_100bps_breakeven"],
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
