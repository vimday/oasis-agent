"""Zero-float Execution-Layer Saturn-1 Megapool Balance & DepositPool Surge Joint Watcher.

Consumes a fail-closed verified Wave 49 ``oasis.reth-saturn-exit-unlock-probe.v1`` baseline,
a pinned Ethereum Mainnet Execution-Layer balance snapshot (offline or captured via a 2-call
``USD 0`` ``Multicall3.aggregate3`` live probe), an optional Consensus-Layer unlock watcher
(``oasis.reth-saturn-unlock-watcher.v1``) or unlock calendar
(``oasis.reth-saturn-unlock-calendar.v1``), and an optional prior sealed
``oasis.reth-saturn-el-balance-watch.v1`` report for multi-tick EL-to-EL delta tracking.

Produces a canonically sealed, deterministically verifiable, observation-only joint report
(``oasis.reth-saturn-el-balance-watch.v1``) featuring:

1. Strict Ethereum Mainnet pinning (``chain_id == 1``), monotonic EL progression
   (``current_block_number >= baseline_block_number``,
   ``current_block_timestamp >= baseline_block_timestamp``), and same-block consistency
   enforcement against both baseline and optional prior EL watch ticks.
2. Exact pure-integer Execution-Layer deltas: ``block_delta``, ``elapsed_block_timestamp_s``,
   ``deposit_pool_delta_wei`` (vs baseline and vs prior EL watch), ``reth_exchange_rate_delta_wad``,
   and per-Megapool signed ``balance_delta_wei`` / ``prior_balance_delta_wei``.
3. Joint Execution-Layer + Consensus-Layer early-activity detection: flags pre-window ETH credits
   (``>= credit_alert_threshold_wei``) or early ``distributeBalance()`` balance drops
   (``<= -credit_alert_threshold_wei``) occurring while ``cl_seconds_until_unlock > 0``.
4. Deterministic 5-tier joint verdict (``el_watch_verdict``) in strict lowest-to-highest
   precedence:
   ``quiet_locked`` < ``deposit_pool_surge_observed`` < ``megapool_balance_credited`` <
   ``megapool_balance_distributed`` < ``early_unlock_shadow_trigger``.
5. Canonical ``Multicall3.aggregate3`` encoding/decoding helpers for the 2-call ``USD 0`` live EL
   probe (``getChainId``, ``getBlockNumber``, ``getLastBlockHash``,
   ``RocketDepositPool.getBalance``, ``RocketTokenRETH.getExchangeRate``, and
   ``Multicall3.getEthBalance(megapool)`` for every tracked Saturn-1 Megapool).

Hard safety invariants:
- Observation & shadow only: ZERO private keys, ZERO signing, ZERO broadcasts, ZERO paid RPC
  (``rpc_cost_usd_micros: 0``), ZERO ``.env`` reads.
- 100% pure Python ``int`` arithmetic and verification (ZERO ``float``, ZERO ``assert``, ZERO
  true-division ``/``).
- Permanently locked non-authority flags everywhere:
  ``execution_eligible: False``, ``release_permitted: False``, ``promotion_evaluated: False``,
  ``counts_toward_direct_5bps_gate: False``, ``shadow_only: True``, ``observation_only: True``,
  ``rpc_cost_usd_micros: 0``.
"""

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final
from urllib.parse import urlsplit

from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode
from eth_abi.exceptions import DecodingError
from eth_hash.auto import keccak

from oasis_agent.fastpath.reth_saturn_unlock_calendar import (
    ALERT_LEVEL_SET,
    CALENDAR_SCHEMA,
    CHAIN_ID,
    EXIT_UNLOCKS_SCHEMA,
    EXIT_WATCH_STATUSES,
    LIFECYCLE_STATE_SET,
    MAX_TRACKED_MEGAPOOLS,
    MULTICALL3_ADDRESS,
    NONE_SECONDS_SORT_SENTINEL,
    RETH_TOKEN_ADDRESS,
    SECONDS_24H,
    SLOTS_PER_EPOCH,
    STATE_BEACON_WITHDRAWABLE_AWAITING_FINAL_PROOF,
    STATE_EXECUTION_UNLOCKED_CALLABLE,
    STATE_IMMINENT_WINDOW_LT_24H,
    WAD,
    ZERO_ADDRESS,
    ZERO_HASH32,
    StrictJsonError,
    format_utc_timestamp,
    strict_json_loads,
    verify_saturn_exit_unlock_input,
    verify_saturn_unlock_calendar_report,
)
from oasis_agent.fastpath.reth_saturn_unlock_watcher import (
    DIFF_STATUS_REMOVED,
    WATCHER_SCHEMA,
    WATCHER_VERDICT_SET,
    verify_saturn_unlock_watcher_report,
)
from oasis_agent.models.common import canonical_json, sha256_hex

EL_BALANCE_WATCH_SCHEMA: Final[str] = "oasis.reth-saturn-el-balance-watch.v1"

DISCLAIMER: Final[str] = (
    "Observation and shadow watch artifact only. Non-executable: zero signing, zero broadcasts, "
    "zero paid RPC (rpc_cost_usd_micros: 0), and strictly excluded from the direct-pool 5 bps "
    "release gate."
)

# Canonical Ethereum Mainnet Rocket Pool contract addresses (lowercase).
ROCKET_STORAGE_ADDRESS: Final[str] = "0x1d8f8f00cfa6758d7be78336684788fb0ee0fa46"
ROCKET_DEPOSIT_POOL_ADDRESS: Final[str] = "0xdd3f50f8a6cafbe9b31a427582963f465e745af8"

# Dynamically computed RocketStorage key & canonical ABI selectors (zero hardcoded typos).
ROCKET_DEPOSIT_POOL_KEY_BYTES32: Final[bytes] = keccak(b"contract.addressrocketDepositPool")
ROCKET_DEPOSIT_POOL_KEY_HEX: Final[str] = "0x" + ROCKET_DEPOSIT_POOL_KEY_BYTES32.hex()

SEL_AGGREGATE3: Final[bytes] = keccak(b"aggregate3((address,bool,bytes)[])")[:4]
SEL_GET_CHAIN_ID: Final[bytes] = keccak(b"getChainId()")[:4]
SEL_GET_BLOCK_NUMBER: Final[bytes] = keccak(b"getBlockNumber()")[:4]
SEL_GET_LAST_BLOCK_HASH: Final[bytes] = keccak(b"getLastBlockHash()")[:4]
SEL_GET_ETH_BALANCE: Final[bytes] = keccak(b"getEthBalance(address)")[:4]
SEL_GET_ADDRESS: Final[bytes] = keccak(b"getAddress(bytes32)")[:4]
SEL_GET_BALANCE: Final[bytes] = keccak(b"getBalance()")[:4]
SEL_GET_EXCESS_BALANCE: Final[bytes] = keccak(b"getExcessBalance()")[:4]
SEL_GET_NODE_BALANCE: Final[bytes] = keccak(b"getNodeBalance()")[:4]
SEL_GET_TOTAL_COLLATERAL: Final[bytes] = keccak(b"getTotalCollateral()")[:4]
SEL_GET_EXCHANGE_RATE: Final[bytes] = keccak(b"getExchangeRate()")[:4]

CAPTURE_MODE_OFFLINE_SNAPSHOT: Final[str] = "offline_snapshot"
CAPTURE_MODE_LIVE_EL_PROBE: Final[str] = "live_el_probe"
CAPTURE_MODES: Final[frozenset[str]] = frozenset(
    {CAPTURE_MODE_OFFLINE_SNAPSHOT, CAPTURE_MODE_LIVE_EL_PROBE}
)

LIVE_EL_EXPECTED_REQUESTS: Final[int] = 2
LIVE_EL_ROCKET_STORAGE_EXPECTED_REQUESTS: Final[int] = 3
MIN_LIVE_EL_REQUESTS: Final[int] = 2
MAX_LIVE_EL_REQUESTS: Final[int] = 6
ALLOWED_EL_RPC_METHODS: Final[frozenset[str]] = frozenset({"eth_getBlockByNumber", "eth_call"})

# Default strict pure-integer thresholds (wei & seconds).
DEFAULT_CREDIT_ALERT_THRESHOLD_WEI: Final[int] = 10**17  # 0.1 ETH
DEFAULT_DEPOSIT_POOL_SURGE_THRESHOLD_WEI: Final[int] = 5 * WAD  # 5 ETH
DEFAULT_EARLY_UNLOCK_TRIGGER_THRESHOLD_WEI: Final[int] = WAD  # 1 ETH
DEFAULT_CL_APPROACHING_WINDOW_S: Final[int] = SECONDS_24H  # 24h
MAX_THRESHOLD_WEI: Final[int] = 1_000_000 * WAD
MAX_CL_APPROACHING_WINDOW_S: Final[int] = 365 * SECONDS_24H
UINT256_MAX: Final[int] = (1 << 256) - 1

# Deterministic 5-tier joint verdicts in strict lowest-to-highest precedence order.
VERDICT_QUIET_LOCKED: Final[str] = "quiet_locked"
VERDICT_DEPOSIT_POOL_SURGE_OBSERVED: Final[str] = "deposit_pool_surge_observed"
VERDICT_MEGAPOOL_BALANCE_CREDITED: Final[str] = "megapool_balance_credited"
VERDICT_MEGAPOOL_BALANCE_DISTRIBUTED: Final[str] = "megapool_balance_distributed"
VERDICT_EARLY_UNLOCK_SHADOW_TRIGGER: Final[str] = "early_unlock_shadow_trigger"

EL_WATCH_VERDICTS_LOW_TO_HIGH: Final[tuple[str, ...]] = (
    VERDICT_QUIET_LOCKED,
    VERDICT_DEPOSIT_POOL_SURGE_OBSERVED,
    VERDICT_MEGAPOOL_BALANCE_CREDITED,
    VERDICT_MEGAPOOL_BALANCE_DISTRIBUTED,
    VERDICT_EARLY_UNLOCK_SHADOW_TRIGGER,
)
EL_WATCH_VERDICT_SET: Final[frozenset[str]] = frozenset(EL_WATCH_VERDICTS_LOW_TO_HIGH)

CL_APPROACHING_OR_CROSSED_STATES: Final[frozenset[str]] = frozenset(
    {
        STATE_EXECUTION_UNLOCKED_CALLABLE,
        STATE_BEACON_WITHDRAWABLE_AWAITING_FINAL_PROOF,
        STATE_IMMINENT_WINDOW_LT_24H,
    }
)

_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_LOWER_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{40}$")
_LOWER_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_HEX_BYTES_RE: Final[re.Pattern[str]] = re.compile(r"^0x(?:[0-9a-fA-F]{2})*$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_POS_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^[1-9][0-9]*$")
_SIGNED_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|-?[1-9][0-9]*)$")

_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "disclaimer",
        "provenance",
        "parameters",
        "baseline_el",
        "current_el",
        "prior_el",
        "cl_context",
        "el_delta",
        "el_watch_verdict",
        "material_activity_detected",
        "summary",
        "megapools",
        "rpc_cost_usd_micros",
        "shadow_only",
        "observation_only",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
        "report_sha256",
    }
)

_REPORT_KEYS_WITH_BURNABLE_AUDIT: Final[frozenset[str]] = _REPORT_KEYS | {
    "burnable_collateral_audit"
}

_BURNABLE_COLLATERAL_AUDIT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "rocket_storage_address",
        "rocket_deposit_pool_key_bytes32",
        "resolved_deposit_pool_address",
        "legacy_deposit_pool_address",
        "deposit_pool_upgraded_from_legacy",
        "reth_token_address",
        "deposit_pool_balance_wei",
        "deposit_pool_excess_balance_wei",
        "deposit_pool_node_balance_wei",
        "queue_locked_deposit_pool_wei",
        "reth_contract_eth_balance_wei",
        "reth_total_collateral_wei",
        "immediately_burnable_eth_wei",
        "conservation_verified",
        "legacy_deposit_pool_excess_balance_wei",
        "legacy_excess_phantom_wei",
        "legacy_stale_address_phantom_detected",
        "deposit_pool_surge_is_queue_locked",
        "immediate_burnable_surge_detected",
    }
)

_BURNABLE_COLLATERAL_AUDIT_REQUIRED_INPUT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "resolved_deposit_pool_address",
        "deposit_pool_excess_balance_wei",
        "reth_contract_eth_balance_wei",
        "reth_total_collateral_wei",
    }
)

_PROVENANCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "chain_id",
        "rpc_cost_usd_micros",
        "capture_mode",
        "el_requests_used",
        "rpc_url_redacted",
        "multicall3_address",
        "deposit_pool_address",
        "reth_token_address",
        "baseline_exit_unlocks_schema",
        "baseline_exit_unlocks_sha256",
        "baseline_exit_unlocks_file_sha256",
        "current_el_snapshot_file_sha256",
        "cl_source_schema",
        "cl_source_sha256",
        "cl_source_file_sha256",
        "cl_strictly_linked_to_baseline",
        "prior_el_watch_schema",
        "prior_el_watch_sha256",
        "prior_el_watch_file_sha256",
        "evidence_count",
        "evidence_digest_sha256",
        "rpc_evidence",
        "watch_binding_sha256",
    }
)

_RPC_EVIDENCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "id",
        "stage",
        "method",
        "status_code",
        "request_sha256",
        "response_sha256",
    }
)

_PARAMETERS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "credit_alert_threshold_wei",
        "deposit_pool_surge_threshold_wei",
        "early_unlock_trigger_threshold_wei",
        "cl_approaching_window_s",
        "max_live_el_requests",
    }
)

_BASELINE_EL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "block_number",
        "block_hash",
        "block_timestamp",
        "block_utc",
        "base_fee_wei",
        "deposit_pool_balance_wei",
        "deposit_pool_excess_wei",
        "reth_exchange_rate_wad",
    }
)

_CURRENT_EL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "block_number",
        "block_hash",
        "parent_hash",
        "block_timestamp",
        "block_utc",
        "base_fee_wei",
        "deposit_pool_balance_wei",
        "deposit_pool_excess_wei",
        "reth_exchange_rate_wad",
    }
)

_PRIOR_EL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "report_sha256",
        "block_number",
        "block_hash",
        "block_timestamp",
        "block_utc",
        "base_fee_wei",
        "deposit_pool_balance_wei",
        "reth_exchange_rate_wad",
        "el_watch_verdict",
    }
)

_CL_CONTEXT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "source_schema",
        "report_sha256",
        "beacon_head_slot",
        "beacon_head_epoch",
        "beacon_head_timestamp_s",
        "beacon_head_utc",
        "global_alert_level",
        "watcher_status_verdict",
        "strictly_linked_to_baseline",
    }
)

_EL_DELTA_KEYS: Final[frozenset[str]] = frozenset(
    {
        "block_delta",
        "elapsed_block_timestamp_s",
        "base_fee_delta_wei",
        "deposit_pool_delta_wei",
        "reth_exchange_rate_delta_wad",
        "prior_block_delta",
        "prior_elapsed_block_timestamp_s",
        "prior_deposit_pool_delta_wei",
        "prior_reth_exchange_rate_delta_wad",
    }
)

_MEGAPOOL_ROW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "megapool",
        "node_address",
        "baseline_watch_status",
        "baseline_exiting_validator_count",
        "baseline_eth_balance_wei",
        "current_eth_balance_wei",
        "balance_delta_wei",
        "prior_eth_balance_wei",
        "prior_balance_delta_wei",
        "early_credit_detected",
        "early_distribution_detected",
        "early_unlock_credit_trigger",
        "cl_lifecycle_state",
        "cl_earliest_unlock_utc_timestamp_s",
        "cl_earliest_unlock_utc",
        "cl_seconds_until_unlock",
        "cl_expected_unlock_eth_wei",
        "cl_alert_level",
        "early_pre_window_activity",
    }
)

_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "el_watch_verdict",
        "material_activity_detected",
        "tracked_megapool_count",
        "total_baseline_megapool_balance_wei",
        "total_current_megapool_balance_wei",
        "total_megapool_balance_delta_wei",
        "total_prior_megapool_balance_delta_wei",
        "credited_megapool_count",
        "distributed_megapool_count",
        "early_unlock_credit_trigger_count",
        "early_pre_window_activity_count",
        "deposit_pool_balance_wei",
        "deposit_pool_delta_wei",
        "prior_deposit_pool_delta_wei",
        "deposit_pool_surge_detected",
        "reth_exchange_rate_wad",
        "reth_exchange_rate_delta_wad",
        "cl_joined",
        "cl_window_approaching_or_crossed",
        "earliest_cl_megapool",
        "earliest_cl_unlock_utc_timestamp_s",
        "earliest_cl_unlock_utc",
        "earliest_cl_seconds_until_unlock",
    }
)

_SNAPSHOT_REQUIRED_KEYS: Final[frozenset[str]] = frozenset(
    {
        "chain_id",
        "block_number",
        "block_hash",
        "block_timestamp",
        "base_fee_wei",
        "deposit_pool_balance_wei",
        "reth_exchange_rate_wad",
        "megapool_balances_wei",
    }
)

_SNAPSHOT_OPTIONAL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "parent_hash",
        "deposit_pool_excess_wei",
        "deposit_pool_address",
        "reth_token_address",
        "multicall3_address",
        "burnable_collateral_audit",
    }
)

_SNAPSHOT_ALLOWED_KEYS: Final[frozenset[str]] = _SNAPSHOT_REQUIRED_KEYS | _SNAPSHOT_OPTIONAL_KEYS


class ElMulticallDecodeError(ValueError):
    """Raised when Multicall3.aggregate3 ABI payload or guard verification fails."""


# ---------------------------------------------------------------------------
# Strict scalar, authority, URL, and canonical digest helpers
# ---------------------------------------------------------------------------


def _authority_flags() -> dict[str, Any]:
    return {
        "rpc_cost_usd_micros": 0,
        "shadow_only": True,
        "observation_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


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
        if "shadow_only" in obj and obj["shadow_only"] is not True:
            return True
        if "observation_only" in obj and obj["observation_only"] is not True:
            return True
        if "rpc_cost_usd_micros" in obj and (
            type(obj["rpc_cost_usd_micros"]) is not int or obj["rpc_cost_usd_micros"] != 0
        ):
            return True
        return any(_has_unlocked_nested_authority(child) for child in obj.values())
    if isinstance(obj, list | tuple):
        return any(_has_unlocked_nested_authority(child) for child in obj)
    return False


def _is_int(value: object) -> bool:
    return type(value) is int


def _is_nonneg_int(value: object) -> bool:
    return type(value) is int and value >= 0


def _is_pos_int(value: object) -> bool:
    return type(value) is int and value >= 1


def _is_sha256(value: object) -> bool:
    return type(value) is str and _SHA256_RE.fullmatch(value) is not None


def _is_opt_sha256(value: object) -> bool:
    return value is None or _is_sha256(value)


def _is_lower_addr(value: object) -> bool:
    return (
        type(value) is str and _LOWER_ADDR_RE.fullmatch(value) is not None and value != ZERO_ADDRESS
    )


def _is_lower_hash32(value: object) -> bool:
    return (
        type(value) is str
        and _LOWER_HASH32_RE.fullmatch(value) is not None
        and value != ZERO_HASH32
    )


def _is_nonneg_dec_str(value: object) -> bool:
    return type(value) is str and _NONNEG_DEC_RE.fullmatch(value) is not None


def _is_opt_nonneg_dec_str(value: object) -> bool:
    return value is None or _is_nonneg_dec_str(value)


def _is_pos_dec_str(value: object) -> bool:
    return type(value) is str and _POS_DEC_RE.fullmatch(value) is not None


def _is_signed_dec_str(value: object) -> bool:
    return type(value) is str and _SIGNED_DEC_RE.fullmatch(value) is not None


def _is_valid_redacted_https_url(value: object) -> bool:
    if type(value) is not str or not value.startswith("https://"):
        return False
    if any(ch.isspace() or ord(ch) < 32 or ch in "?#@" for ch in value):
        return False
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname:
        return False
    try:
        _ = parts.port
    except ValueError:
        return False
    return True


def _parse_uint256_input(value: object, label: str, *, allow_zero: bool = True) -> int:
    if type(value) is int:
        parsed = value
    elif type(value) is str and _NONNEG_DEC_RE.fullmatch(value) is not None:
        parsed = int(value, 10)
    else:
        raise ValueError(f"{label} must be a non-negative integer or canonical base-10 string")
    if parsed < 0 or parsed > UINT256_MAX:
        raise ValueError(f"{label} out of uint256 range: {parsed}")
    if not allow_zero and parsed == 0:
        raise ValueError(f"{label} must be positive")
    return parsed


def compute_watch_binding_sha256(
    *,
    chain_id: int,
    baseline_exit_unlocks_sha256: str,
    current_block_number: int,
    current_block_hash: str,
    cl_source_sha256: str | None,
    prior_el_watch_sha256: str | None,
) -> str:
    """Compute canonical provenance binding digest across baseline, current EL, CL, and prior."""
    payload = {
        "chain_id": chain_id,
        "baseline_exit_unlocks_sha256": baseline_exit_unlocks_sha256,
        "current_block_number": current_block_number,
        "current_block_hash": current_block_hash,
        "cl_source_sha256": cl_source_sha256,
        "prior_el_watch_sha256": prior_el_watch_sha256,
    }
    return sha256_hex(canonical_json(payload))


# ---------------------------------------------------------------------------
# Canonical Multicall3.aggregate3 encoding/decoding for 2-call live EL probe
# ---------------------------------------------------------------------------


def encode_rocket_storage_get_address_calldata(
    key_bytes32: bytes = ROCKET_DEPOSIT_POOL_KEY_BYTES32,
) -> str:
    """Encode ``RocketStorage.getAddress(bytes32)`` 0x-prefixed hex calldata (36 bytes)."""
    if not isinstance(key_bytes32, bytes) or len(key_bytes32) != 32:
        raise ValueError("key_bytes32 must be exactly 32 bytes")
    return "0x" + (SEL_GET_ADDRESS + key_bytes32).hex()


def decode_address_word(raw_bytes: bytes, label: str = "RocketStorage.getAddress") -> str:
    """Decode a canonical 32-byte ABI address word, rejecting dirty upper bytes and zero."""
    if not isinstance(raw_bytes, bytes) or len(raw_bytes) != 32:
        raise ElMulticallDecodeError(f"{label} must return exactly 32 bytes")
    if raw_bytes[:12] != b"\x00" * 12:
        raise ElMulticallDecodeError(f"{label} has non-zero upper 12 padding bytes")
    addr = "0x" + raw_bytes[12:].hex()
    if addr == ZERO_ADDRESS:
        raise ElMulticallDecodeError(f"{label} resolved to zero address")
    return addr


def decode_rocket_storage_get_address_return(
    result: object,
    label: str = "RocketStorage.getAddress",
) -> str:
    """Decode a standalone JSON-RPC ``eth_call`` hex return for ``getAddress(bytes32)``."""
    if type(result) is not str or _HEX_BYTES_RE.fullmatch(result) is None:
        raise ElMulticallDecodeError(f"{label} return must be 0x-prefixed even-length hex")
    return decode_address_word(bytes.fromhex(result[2:]), label)


def encode_get_eth_balance_calldata(address: str) -> bytes:
    """Encode ``Multicall3.getEthBalance(address)`` calldata (36 bytes)."""
    if not _is_lower_addr(address):
        raise ValueError(f"megapool address must be a non-zero lowercase hex address: {address!r}")
    return SEL_GET_ETH_BALANCE + (b"\x00" * 12) + bytes.fromhex(address[2:])


def encode_aggregate3_calldata(calls: Sequence[tuple[str, bool, bytes]]) -> str:
    """Encode ``Multicall3.aggregate3((address,bool,bytes)[])`` 0x-prefixed hex calldata."""
    packed: list[tuple[str, bool, bytes]] = []
    for target, allow_failure, data in calls:
        if not _is_lower_addr(target):
            raise ValueError(f"multicall target must be a non-zero lowercase address: {target!r}")
        if type(allow_failure) is not bool:
            raise TypeError("allow_failure must be a strict bool")
        if not isinstance(data, bytes):
            raise TypeError("calldata must be bytes")
        packed.append((target, allow_failure, data))
    encoded = abi_encode(["(address,bool,bytes)[]"], [packed])
    return "0x" + (SEL_AGGREGATE3 + encoded).hex()


def decode_aggregate3_return(result: object, expected_count: int) -> list[tuple[bool, bytes]]:
    """Decode ``Multicall3.aggregate3`` return data fail-closed with canonical ABI verification."""
    if not _is_nonneg_int(expected_count):
        raise ValueError("expected_count must be a non-negative integer")
    if type(result) is not str or _HEX_BYTES_RE.fullmatch(result) is None:
        raise ElMulticallDecodeError("aggregate3 return must be 0x-prefixed even-length hex")
    raw = bytes.fromhex(result[2:])
    try:
        (items,) = abi_decode(["(bool,bytes)[]"], raw, strict=True)
    except (DecodingError, ValueError, OverflowError) as exc:
        raise ElMulticallDecodeError(
            f"aggregate3 return undecodable: {type(exc).__name__}"
        ) from exc
    if abi_encode(["(bool,bytes)[]"], [list(items)]) != raw:
        raise ElMulticallDecodeError("aggregate3 return is not canonically ABI-encoded")
    if len(items) != expected_count:
        raise ElMulticallDecodeError(
            f"aggregate3 returned {len(items)} results, expected {expected_count}"
        )
    out: list[tuple[bool, bytes]] = []
    for success, data in items:
        if type(success) is not bool or not isinstance(data, bytes):
            raise ElMulticallDecodeError("aggregate3 item has non-canonical types")
        out.append((success, data))
    return out


def _decode_uint256_word(data: bytes, label: str) -> int:
    if len(data) != 32:
        raise ElMulticallDecodeError(f"{label} must return exactly 32 bytes, got {len(data)}")
    return int.from_bytes(data, "big")


def _decode_hash32_word(data: bytes, label: str) -> str:
    if len(data) != 32:
        raise ElMulticallDecodeError(f"{label} must return exactly 32 bytes, got {len(data)}")
    return "0x" + data.hex()


def build_el_watch_multicall3_calls(
    megapool_addresses: Sequence[str],
) -> tuple[list[str], list[tuple[str, bool, bytes]]]:
    """Build deterministic ``Multicall3.aggregate3`` subcalls for one pinned EL snapshot.

    Subcall order:
      - ``[0]`` ``Multicall3.getChainId()``
      - ``[1]`` ``Multicall3.getBlockNumber()``
      - ``[2]`` ``Multicall3.getLastBlockHash()``
      - ``[3]`` ``RocketDepositPool.getBalance()``
      - ``[4]`` ``RocketTokenRETH.getExchangeRate()``
      - ``[5 + i]`` ``Multicall3.getEthBalance(megapool_i)`` for sorted unique tracked Megapools.

    Returns ``(sorted_megapools, subcalls)``.
    """
    if len(megapool_addresses) > MAX_TRACKED_MEGAPOOLS:
        raise ValueError(
            f"megapool_addresses exceeds max {MAX_TRACKED_MEGAPOOLS}: {len(megapool_addresses)}"
        )
    seen: set[str] = set()
    cleaned: list[str] = []
    for addr in megapool_addresses:
        if not _is_lower_addr(addr):
            raise ValueError(f"invalid tracked megapool address: {addr!r}")
        if addr in seen:
            raise ValueError(f"duplicate tracked megapool address: {addr}")
        seen.add(addr)
        cleaned.append(addr)
    sorted_addrs = sorted(cleaned)

    calls: list[tuple[str, bool, bytes]] = [
        (MULTICALL3_ADDRESS, False, SEL_GET_CHAIN_ID),
        (MULTICALL3_ADDRESS, False, SEL_GET_BLOCK_NUMBER),
        (MULTICALL3_ADDRESS, False, SEL_GET_LAST_BLOCK_HASH),
        (ROCKET_DEPOSIT_POOL_ADDRESS, False, SEL_GET_BALANCE),
        (RETH_TOKEN_ADDRESS, False, SEL_GET_EXCHANGE_RATE),
    ]
    calls.extend(
        (MULTICALL3_ADDRESS, False, encode_get_eth_balance_calldata(addr)) for addr in sorted_addrs
    )
    return sorted_addrs, calls


def decode_el_watch_multicall3_results(
    results: Sequence[tuple[bool, bytes]],
    *,
    megapool_addresses: Sequence[str],
    expected_block_number: int,
    expected_parent_hash: str,
) -> dict[str, Any]:
    """Decode and verify guards + balances from ``build_el_watch_multicall3_calls`` output."""
    if not _is_pos_int(expected_block_number):
        raise ValueError("expected_block_number must be a positive integer")
    if not _is_lower_hash32(expected_parent_hash):
        raise ValueError("expected_parent_hash must be a non-zero lowercase 32-byte hash")
    sorted_addrs, _ = build_el_watch_multicall3_calls(megapool_addresses)
    if list(megapool_addresses) != sorted_addrs:
        raise ValueError("megapool_addresses must be passed in sorted canonical order")
    expected_len = 5 + len(sorted_addrs)
    if len(results) != expected_len:
        raise ElMulticallDecodeError(
            f"multicall3 results length {len(results)} != expected {expected_len}"
        )

    for idx, (success, _) in enumerate(results):
        if success is not True:
            raise ElMulticallDecodeError(f"multicall3 subcall[{idx}] failed (allowFailure=False)")

    chain_id = _decode_uint256_word(results[0][1], "Multicall3.getChainId")
    if chain_id != CHAIN_ID:
        raise ElMulticallDecodeError(f"chain_id mismatch: got {chain_id}, expected {CHAIN_ID}")

    mc_block = _decode_uint256_word(results[1][1], "Multicall3.getBlockNumber")
    if mc_block != expected_block_number:
        raise ElMulticallDecodeError(
            f"block_number drift across RPC calls: multicall={mc_block}, "
            f"header={expected_block_number}"
        )

    mc_parent_hash = _decode_hash32_word(results[2][1], "Multicall3.getLastBlockHash")
    if mc_parent_hash != expected_parent_hash:
        raise ElMulticallDecodeError(
            f"reorg/parent_hash drift: getLastBlockHash={mc_parent_hash}, "
            f"header.parentHash={expected_parent_hash}"
        )

    deposit_pool_balance_wei = _decode_uint256_word(results[3][1], "RocketDepositPool.getBalance")
    reth_exchange_rate_wad = _decode_uint256_word(results[4][1], "RocketTokenRETH.getExchangeRate")
    if reth_exchange_rate_wad == 0:
        raise ElMulticallDecodeError("RocketTokenRETH.getExchangeRate returned 0")

    balances: dict[str, int] = {}
    for offset, addr in enumerate(sorted_addrs):
        bal = _decode_uint256_word(results[5 + offset][1], f"Multicall3.getEthBalance({addr})")
        balances[addr] = bal

    return {
        "chain_id": chain_id,
        "block_number": mc_block,
        "parent_hash": mc_parent_hash,
        "deposit_pool_balance_wei": deposit_pool_balance_wei,
        "reth_exchange_rate_wad": reth_exchange_rate_wad,
        "megapool_balances_wei": balances,
    }


def _normalize_sorted_megapools(megapool_addresses: Sequence[str]) -> list[str]:
    if len(megapool_addresses) > MAX_TRACKED_MEGAPOOLS:
        raise ValueError(
            f"megapool_addresses exceeds max {MAX_TRACKED_MEGAPOOLS}: {len(megapool_addresses)}"
        )
    seen: set[str] = set()
    cleaned: list[str] = []
    for addr in megapool_addresses:
        if not _is_lower_addr(addr):
            raise ValueError(f"invalid tracked megapool address: {addr!r}")
        if addr in seen:
            raise ValueError(f"duplicate tracked megapool address: {addr}")
        seen.add(addr)
        cleaned.append(addr)
    return sorted(cleaned)


def build_el_watch_multicall3_with_burnable_collateral_calls(
    megapool_addresses: Sequence[str],
    *,
    resolved_deposit_pool_address: str,
) -> tuple[list[str], list[tuple[str, bool, bytes]]]:
    """Build deterministic ``Multicall3.aggregate3`` subcalls for RocketStorage + collateral audit.

    Subcall order:
      - ``[0]`` ``Multicall3.getChainId()``
      - ``[1]`` ``Multicall3.getBlockNumber()``
      - ``[2]`` ``Multicall3.getLastBlockHash()``
      - ``[3]`` ``resolved_dp.getBalance()``
      - ``[4]`` ``resolved_dp.getExcessBalance()``
      - ``[5]`` ``resolved_dp.getNodeBalance()`` (``allowFailure=True``)
      - ``[6]`` ``RocketTokenRETH.getTotalCollateral()``
      - ``[7]`` ``RocketTokenRETH.getExchangeRate()``
      - ``[8]`` ``Multicall3.getEthBalance(RocketTokenRETH)``
      - ``[9]`` ``legacy_dp.getExcessBalance()`` (``allowFailure=True``)
      - ``[10 + i]`` ``Multicall3.getEthBalance(megapool_i)`` for sorted unique tracked Megapools.
    """
    if not _is_lower_addr(resolved_deposit_pool_address):
        raise ValueError(
            f"resolved_deposit_pool_address must be a non-zero lowercase hex address: "
            f"{resolved_deposit_pool_address!r}"
        )
    sorted_addrs = _normalize_sorted_megapools(megapool_addresses)
    calls: list[tuple[str, bool, bytes]] = [
        (MULTICALL3_ADDRESS, False, SEL_GET_CHAIN_ID),
        (MULTICALL3_ADDRESS, False, SEL_GET_BLOCK_NUMBER),
        (MULTICALL3_ADDRESS, False, SEL_GET_LAST_BLOCK_HASH),
        (resolved_deposit_pool_address, False, SEL_GET_BALANCE),
        (resolved_deposit_pool_address, False, SEL_GET_EXCESS_BALANCE),
        (resolved_deposit_pool_address, True, SEL_GET_NODE_BALANCE),
        (RETH_TOKEN_ADDRESS, False, SEL_GET_TOTAL_COLLATERAL),
        (RETH_TOKEN_ADDRESS, False, SEL_GET_EXCHANGE_RATE),
        (MULTICALL3_ADDRESS, False, encode_get_eth_balance_calldata(RETH_TOKEN_ADDRESS)),
        (ROCKET_DEPOSIT_POOL_ADDRESS, True, SEL_GET_EXCESS_BALANCE),
    ]
    calls.extend(
        (MULTICALL3_ADDRESS, False, encode_get_eth_balance_calldata(addr)) for addr in sorted_addrs
    )
    return sorted_addrs, calls


def encode_live_el_watch_multicall3_with_burnable_collateral(
    megapool_addresses: Sequence[str],
    *,
    resolved_deposit_pool_address: str,
) -> str:
    """Encode the single pinned same-block ``Multicall3.aggregate3`` call with collateral audit."""
    _, calls = build_el_watch_multicall3_with_burnable_collateral_calls(
        megapool_addresses,
        resolved_deposit_pool_address=resolved_deposit_pool_address,
    )
    return encode_aggregate3_calldata(calls)


def decode_live_el_watch_multicall3_with_burnable_collateral(
    result: object,
    *,
    megapool_addresses: Sequence[str],
    resolved_deposit_pool_address: str,
    expected_block_number: int,
    expected_parent_hash: str,
) -> dict[str, Any]:
    """Decode and verify guards, collateral conservation, and Megapool balances fail-closed."""
    if not _is_pos_int(expected_block_number):
        raise ValueError("expected_block_number must be a positive integer")
    if not _is_lower_hash32(expected_parent_hash):
        raise ValueError("expected_parent_hash must be a non-zero lowercase 32-byte hash")
    sorted_addrs, subcalls = build_el_watch_multicall3_with_burnable_collateral_calls(
        megapool_addresses,
        resolved_deposit_pool_address=resolved_deposit_pool_address,
    )
    items = decode_aggregate3_return(result, len(subcalls))

    required_indices = (0, 1, 2, 3, 4, 6, 7, 8, *range(10, 10 + len(sorted_addrs)))
    for idx in required_indices:
        if items[idx][0] is not True:
            raise ElMulticallDecodeError(f"multicall3 subcall[{idx}] failed (allowFailure=False)")

    chain_id = _decode_uint256_word(items[0][1], "Multicall3.getChainId")
    if chain_id != CHAIN_ID:
        raise ElMulticallDecodeError(f"chain_id mismatch: got {chain_id}, expected {CHAIN_ID}")

    mc_block = _decode_uint256_word(items[1][1], "Multicall3.getBlockNumber")
    if mc_block != expected_block_number:
        raise ElMulticallDecodeError(
            f"block_number drift across RPC calls: multicall={mc_block}, "
            f"header={expected_block_number}"
        )

    mc_parent_hash = _decode_hash32_word(items[2][1], "Multicall3.getLastBlockHash")
    if mc_parent_hash != expected_parent_hash:
        raise ElMulticallDecodeError(
            f"reorg/parent_hash drift: getLastBlockHash={mc_parent_hash}, "
            f"header.parentHash={expected_parent_hash}"
        )

    deposit_pool_balance_wei = _decode_uint256_word(items[3][1], "resolved_dp.getBalance")
    deposit_pool_excess_balance_wei = _decode_uint256_word(
        items[4][1], "resolved_dp.getExcessBalance"
    )
    node_ok, node_raw = items[5]
    deposit_pool_node_balance_wei: int | None = (
        _decode_uint256_word(node_raw, "resolved_dp.getNodeBalance") if node_ok else None
    )
    reth_total_collateral_wei = _decode_uint256_word(
        items[6][1], "RocketTokenRETH.getTotalCollateral"
    )
    reth_exchange_rate_wad = _decode_uint256_word(items[7][1], "RocketTokenRETH.getExchangeRate")
    if reth_exchange_rate_wad == 0:
        raise ElMulticallDecodeError("RocketTokenRETH.getExchangeRate returned 0")
    reth_contract_eth_balance_wei = _decode_uint256_word(
        items[8][1], "Multicall3.getEthBalance(RocketTokenRETH)"
    )
    legacy_ok, legacy_raw = items[9]
    legacy_deposit_pool_excess_balance_wei: int | None = (
        _decode_uint256_word(legacy_raw, "legacy_dp.getExcessBalance") if legacy_ok else None
    )

    if deposit_pool_excess_balance_wei > deposit_pool_balance_wei:
        raise ElMulticallDecodeError(
            f"collateral conservation failed: deposit_pool_excess_balance_wei "
            f"({deposit_pool_excess_balance_wei}) > deposit_pool_balance_wei "
            f"({deposit_pool_balance_wei})"
        )
    expected_total_collateral = reth_contract_eth_balance_wei + deposit_pool_excess_balance_wei
    if reth_total_collateral_wei != expected_total_collateral:
        raise ElMulticallDecodeError(
            f"collateral conservation failed: reth_total_collateral_wei "
            f"({reth_total_collateral_wei}) != reth_contract_eth_balance_wei "
            f"({reth_contract_eth_balance_wei}) + deposit_pool_excess_balance_wei "
            f"({deposit_pool_excess_balance_wei}) = {expected_total_collateral}"
        )
    if (
        resolved_deposit_pool_address == ROCKET_DEPOSIT_POOL_ADDRESS
        and legacy_deposit_pool_excess_balance_wei is not None
        and legacy_deposit_pool_excess_balance_wei != deposit_pool_excess_balance_wei
    ):
        raise ElMulticallDecodeError(
            "legacy_dp.getExcessBalance disagrees with resolved_dp.getExcessBalance when "
            "resolved_deposit_pool_address == legacy"
        )

    balances: dict[str, int] = {}
    for offset, addr in enumerate(sorted_addrs):
        bal = _decode_uint256_word(items[10 + offset][1], f"Multicall3.getEthBalance({addr})")
        balances[addr] = bal

    return {
        "chain_id": chain_id,
        "block_number": mc_block,
        "parent_hash": mc_parent_hash,
        "resolved_deposit_pool_address": resolved_deposit_pool_address,
        "deposit_pool_balance_wei": deposit_pool_balance_wei,
        "deposit_pool_excess_balance_wei": deposit_pool_excess_balance_wei,
        "deposit_pool_node_balance_wei": deposit_pool_node_balance_wei,
        "reth_contract_eth_balance_wei": reth_contract_eth_balance_wei,
        "reth_total_collateral_wei": reth_total_collateral_wei,
        "reth_exchange_rate_wad": reth_exchange_rate_wad,
        "legacy_deposit_pool_excess_balance_wei": legacy_deposit_pool_excess_balance_wei,
        "megapool_balances_wei": balances,
    }


def build_burnable_collateral_audit(
    *,
    resolved_deposit_pool_address: str,
    deposit_pool_balance_wei: int,
    deposit_pool_excess_balance_wei: int,
    reth_contract_eth_balance_wei: int,
    reth_total_collateral_wei: int,
    deposit_pool_surge_detected: bool,
    deposit_pool_surge_threshold_wei: int,
    deposit_pool_node_balance_wei: int | None = None,
    legacy_deposit_pool_excess_balance_wei: int | None = None,
) -> dict[str, Any]:
    """Construct and fail-closed verify the canonical 19-key ``burnable_collateral_audit`` block."""
    if not _is_lower_addr(resolved_deposit_pool_address):
        raise ValueError(
            f"resolved_deposit_pool_address must be a non-zero lowercase hex address: "
            f"{resolved_deposit_pool_address!r}"
        )
    if type(deposit_pool_surge_detected) is not bool:
        raise ValueError("deposit_pool_surge_detected must be a strict bool")
    if (
        not _is_pos_int(deposit_pool_surge_threshold_wei)
        or deposit_pool_surge_threshold_wei > MAX_THRESHOLD_WEI
    ):
        raise ValueError(
            f"deposit_pool_surge_threshold_wei must be in 1..{MAX_THRESHOLD_WEI}, "
            f"got {deposit_pool_surge_threshold_wei!r}"
        )

    dp_bal = _parse_uint256_input(deposit_pool_balance_wei, "deposit_pool_balance_wei")
    dp_excess = _parse_uint256_input(
        deposit_pool_excess_balance_wei, "deposit_pool_excess_balance_wei"
    )
    reth_eth = _parse_uint256_input(reth_contract_eth_balance_wei, "reth_contract_eth_balance_wei")
    total_coll = _parse_uint256_input(reth_total_collateral_wei, "reth_total_collateral_wei")
    dp_node = (
        None
        if deposit_pool_node_balance_wei is None
        else _parse_uint256_input(deposit_pool_node_balance_wei, "deposit_pool_node_balance_wei")
    )
    legacy_excess = (
        None
        if legacy_deposit_pool_excess_balance_wei is None
        else _parse_uint256_input(
            legacy_deposit_pool_excess_balance_wei,
            "legacy_deposit_pool_excess_balance_wei",
        )
    )

    if dp_excess > dp_bal:
        raise ValueError(
            f"collateral conservation failed: deposit_pool_excess_balance_wei ({dp_excess}) > "
            f"deposit_pool_balance_wei ({dp_bal})"
        )
    expected_total = reth_eth + dp_excess
    if total_coll != expected_total:
        raise ValueError(
            f"collateral conservation failed: reth_total_collateral_wei ({total_coll}) != "
            f"reth_contract_eth_balance_wei ({reth_eth}) + "
            f"deposit_pool_excess_balance_wei ({dp_excess}) = {expected_total}"
        )

    upgraded = resolved_deposit_pool_address != ROCKET_DEPOSIT_POOL_ADDRESS
    if not upgraded and legacy_excess is not None and legacy_excess != dp_excess:
        raise ValueError(
            f"legacy_deposit_pool_excess_balance_wei ({legacy_excess}) disagrees with "
            f"deposit_pool_excess_balance_wei ({dp_excess}) when resolved == legacy"
        )

    queue_locked = dp_bal - dp_excess
    immediately_burnable = total_coll
    legacy_phantom: int | None = (
        None if legacy_excess is None else max(0, legacy_excess - dp_excess)
    )
    legacy_stale_phantom_detected = upgraded and legacy_phantom is not None and legacy_phantom > 0
    dp_surge_is_queue_locked = (
        deposit_pool_surge_detected is True
        and immediately_burnable < deposit_pool_surge_threshold_wei
        and queue_locked > 0
    )
    immediate_burnable_surge_detected = immediately_burnable >= deposit_pool_surge_threshold_wei

    return {
        "rocket_storage_address": ROCKET_STORAGE_ADDRESS,
        "rocket_deposit_pool_key_bytes32": ROCKET_DEPOSIT_POOL_KEY_HEX,
        "resolved_deposit_pool_address": resolved_deposit_pool_address,
        "legacy_deposit_pool_address": ROCKET_DEPOSIT_POOL_ADDRESS,
        "deposit_pool_upgraded_from_legacy": upgraded,
        "reth_token_address": RETH_TOKEN_ADDRESS,
        "deposit_pool_balance_wei": str(dp_bal),
        "deposit_pool_excess_balance_wei": str(dp_excess),
        "deposit_pool_node_balance_wei": None if dp_node is None else str(dp_node),
        "queue_locked_deposit_pool_wei": str(queue_locked),
        "reth_contract_eth_balance_wei": str(reth_eth),
        "reth_total_collateral_wei": str(total_coll),
        "immediately_burnable_eth_wei": str(immediately_burnable),
        "conservation_verified": True,
        "legacy_deposit_pool_excess_balance_wei": (
            None if legacy_excess is None else str(legacy_excess)
        ),
        "legacy_excess_phantom_wei": None if legacy_phantom is None else str(legacy_phantom),
        "legacy_stale_address_phantom_detected": legacy_stale_phantom_detected,
        "deposit_pool_surge_is_queue_locked": dp_surge_is_queue_locked,
        "immediate_burnable_surge_detected": immediate_burnable_surge_detected,
    }


# ---------------------------------------------------------------------------
# Verdict & sorting deterministic pure-integer logic
# ---------------------------------------------------------------------------


def megapool_el_watch_sort_key(row: Mapping[str, Any]) -> tuple[int, int, str]:
    """Deterministic sort key: earliest CL unlock UTC ascending, then lowercase address."""
    ts = row["cl_earliest_unlock_utc_timestamp_s"]
    if ts is None:
        return (1, NONE_SECONDS_SORT_SENTINEL, str(row["megapool"]))
    return (0, int(ts), str(row["megapool"]))


def compute_cl_window_approaching_or_crossed(
    rows: Sequence[Mapping[str, Any]],
    *,
    cl_approaching_window_s: int,
) -> bool:
    """Return True iff any tracked Megapool CL countdown approaches (<= window) or crossed."""
    for row in rows:
        lc = row["cl_lifecycle_state"]
        secs = row["cl_seconds_until_unlock"]
        if lc in CL_APPROACHING_OR_CROSSED_STATES:
            return True
        if secs is not None and int(secs) <= cl_approaching_window_s:
            return True
    return False


def determine_el_watch_verdict(
    *,
    deposit_pool_balance_wei: int,
    deposit_pool_delta_wei: int | None,
    deposit_pool_surge_threshold_wei: int,
    early_unlock_trigger_threshold_wei: int,
    credited_megapool_count: int,
    distributed_megapool_count: int,
    early_unlock_credit_trigger_count: int,
    cl_window_approaching_or_crossed: bool,
) -> tuple[str, bool]:
    """Return ``(el_watch_verdict, deposit_pool_surge_detected)`` using strict 5-tier precedence.

    Precedence (highest to lowest):
      5. ``early_unlock_shadow_trigger``: any Megapool credited >= ``early_unlock_trigger`` OR
         (``deposit_pool_balance_wei >= early_unlock_trigger`` AND CL window approaches/crosses).
      4. ``megapool_balance_distributed``: any Megapool dropped >= ``credit_alert_threshold``.
      3. ``megapool_balance_credited``: any Megapool credited >= ``credit_alert_threshold``.
      2. ``deposit_pool_surge_observed``: ``deposit_pool_balance_wei >= surge_threshold`` OR
         ``deposit_pool_delta_wei >= surge_threshold``.
      1. ``quiet_locked``: none of the above.
    """
    deposit_pool_surge_detected = deposit_pool_balance_wei >= deposit_pool_surge_threshold_wei or (
        deposit_pool_delta_wei is not None
        and deposit_pool_delta_wei >= deposit_pool_surge_threshold_wei
    )

    if early_unlock_credit_trigger_count > 0 or (
        cl_window_approaching_or_crossed
        and deposit_pool_balance_wei >= early_unlock_trigger_threshold_wei
    ):
        return VERDICT_EARLY_UNLOCK_SHADOW_TRIGGER, deposit_pool_surge_detected
    if distributed_megapool_count > 0:
        return VERDICT_MEGAPOOL_BALANCE_DISTRIBUTED, deposit_pool_surge_detected
    if credited_megapool_count > 0:
        return VERDICT_MEGAPOOL_BALANCE_CREDITED, deposit_pool_surge_detected
    if deposit_pool_surge_detected:
        return VERDICT_DEPOSIT_POOL_SURGE_OBSERVED, deposit_pool_surge_detected
    return VERDICT_QUIET_LOCKED, deposit_pool_surge_detected


# ---------------------------------------------------------------------------
# Sealing & builder validation
# ---------------------------------------------------------------------------


def seal_saturn_el_balance_watch_report(body: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` over all fields except ``report_sha256``."""
    stripped = {k: v for k, v in body.items() if k != "report_sha256"}
    if _contains_float(stripped):
        raise ValueError("cannot seal EL balance watch report containing floats")
    digest = sha256_hex(canonical_json(stripped))
    return {**stripped, "report_sha256": digest}


def _validate_current_el_snapshot(
    snapshot: object,
    *,
    expected_megapools: set[str],
    require_parent_hash: bool,
    has_external_burnable_audit: bool = False,
) -> dict[str, Any]:
    if not isinstance(snapshot, Mapping) or _contains_float(snapshot):
        raise ValueError("current_el_snapshot must be a float-free mapping")
    keys = set(snapshot)
    missing = _SNAPSHOT_REQUIRED_KEYS - keys
    extra = keys - _SNAPSHOT_ALLOWED_KEYS
    if missing:
        raise ValueError(f"current_el_snapshot missing required keys: {sorted(missing)}")
    if extra:
        raise ValueError(f"current_el_snapshot has unexpected keys: {sorted(extra)}")

    chain_id = snapshot["chain_id"]
    if type(chain_id) is not int or chain_id != CHAIN_ID:
        raise ValueError(f"current_el_snapshot.chain_id must be {CHAIN_ID}, got {chain_id!r}")

    block_number = snapshot["block_number"]
    if not _is_pos_int(block_number):
        raise ValueError("current_el_snapshot.block_number must be a positive integer")

    block_hash = snapshot["block_hash"]
    if not _is_lower_hash32(block_hash):
        raise ValueError("current_el_snapshot.block_hash must be a non-zero lowercase 32-byte hash")

    parent_hash = snapshot.get("parent_hash")
    if parent_hash is not None and not _is_lower_hash32(parent_hash):
        raise ValueError(
            "current_el_snapshot.parent_hash must be None or a non-zero lowercase 32-byte hash"
        )
    if require_parent_hash and parent_hash is None:
        raise ValueError("live_el_probe mode requires current_el_snapshot.parent_hash")

    block_timestamp = snapshot["block_timestamp"]
    if not _is_pos_int(block_timestamp):
        raise ValueError("current_el_snapshot.block_timestamp must be a positive integer")

    base_fee_wei = _parse_uint256_input(
        snapshot["base_fee_wei"], "current_el_snapshot.base_fee_wei"
    )
    deposit_pool_balance_wei = _parse_uint256_input(
        snapshot["deposit_pool_balance_wei"], "current_el_snapshot.deposit_pool_balance_wei"
    )
    reth_exchange_rate_wad = _parse_uint256_input(
        snapshot["reth_exchange_rate_wad"],
        "current_el_snapshot.reth_exchange_rate_wad",
        allow_zero=False,
    )

    dp_excess_raw = snapshot.get("deposit_pool_excess_wei")
    if dp_excess_raw is None:
        deposit_pool_excess_wei: int | None = None
    else:
        deposit_pool_excess_wei = _parse_uint256_input(
            dp_excess_raw, "current_el_snapshot.deposit_pool_excess_wei"
        )
        if deposit_pool_excess_wei > deposit_pool_balance_wei:
            raise ValueError(
                "current_el_snapshot.deposit_pool_excess_wei cannot exceed deposit_pool_balance_wei"
            )

    raw_snap_audit = snapshot.get("burnable_collateral_audit")
    if raw_snap_audit is not None and not isinstance(raw_snap_audit, Mapping):
        raise ValueError("current_el_snapshot.burnable_collateral_audit must be a mapping or None")
    has_audit = has_external_burnable_audit or raw_snap_audit is not None

    snapshot_dp_addr: str | None = None
    if "deposit_pool_address" in snapshot:
        raw_dp_addr = snapshot["deposit_pool_address"]
        if has_audit:
            if not _is_lower_addr(raw_dp_addr):
                raise ValueError(
                    "current_el_snapshot.deposit_pool_address must be a non-zero lowercase address"
                )
            snapshot_dp_addr = str(raw_dp_addr)
        elif raw_dp_addr != ROCKET_DEPOSIT_POOL_ADDRESS:
            raise ValueError(
                "current_el_snapshot.deposit_pool_address must equal canonical RocketDepositPool"
            )
        else:
            snapshot_dp_addr = ROCKET_DEPOSIT_POOL_ADDRESS

    if "reth_token_address" in snapshot and snapshot["reth_token_address"] != RETH_TOKEN_ADDRESS:
        raise ValueError("current_el_snapshot.reth_token_address must equal canonical rETH token")
    if "multicall3_address" in snapshot and snapshot["multicall3_address"] != MULTICALL3_ADDRESS:
        raise ValueError("current_el_snapshot.multicall3_address must equal canonical Multicall3")

    raw_balances = snapshot["megapool_balances_wei"]
    if not isinstance(raw_balances, Mapping):
        raise ValueError("current_el_snapshot.megapool_balances_wei must be a mapping")
    parsed_balances: dict[str, int] = {}
    for addr, raw_bal in raw_balances.items():
        if not _is_lower_addr(addr):
            raise ValueError(f"invalid megapool address in current_el_snapshot: {addr!r}")
        parsed_balances[addr] = _parse_uint256_input(
            raw_bal, f"current_el_snapshot.megapool_balances_wei[{addr}]"
        )
    if set(parsed_balances) != expected_megapools:
        missing_mp = sorted(expected_megapools - set(parsed_balances))
        extra_mp = sorted(set(parsed_balances) - expected_megapools)
        raise ValueError(
            f"current_el_snapshot.megapool_balances_wei address mismatch "
            f"(missing={missing_mp}, extra={extra_mp})"
        )

    return {
        "chain_id": chain_id,
        "block_number": block_number,
        "block_hash": block_hash,
        "parent_hash": parent_hash,
        "block_timestamp": block_timestamp,
        "base_fee_wei": base_fee_wei,
        "deposit_pool_address": snapshot_dp_addr,
        "deposit_pool_balance_wei": deposit_pool_balance_wei,
        "deposit_pool_excess_wei": deposit_pool_excess_wei,
        "reth_exchange_rate_wad": reth_exchange_rate_wad,
        "megapool_balances_wei": parsed_balances,
        "burnable_collateral_audit": raw_snap_audit,
    }


def _parse_burnable_collateral_audit_input(
    raw_audit: Mapping[str, Any],
    *,
    curr_dp_bal_wei: int,
    curr_dp_excess_wei: int | None,
    snapshot_dp_addr: str | None,
    deposit_pool_surge_detected: bool,
    deposit_pool_surge_threshold_wei: int,
) -> dict[str, Any]:
    if not isinstance(raw_audit, Mapping) or _contains_float(raw_audit):
        raise ValueError("burnable_collateral_audit must be a float-free mapping")
    keys = set(raw_audit)
    missing = _BURNABLE_COLLATERAL_AUDIT_REQUIRED_INPUT_KEYS - keys
    extra = keys - _BURNABLE_COLLATERAL_AUDIT_KEYS
    if missing:
        raise ValueError(f"burnable_collateral_audit missing required keys: {sorted(missing)}")
    if extra:
        raise ValueError(f"burnable_collateral_audit has unexpected keys: {sorted(extra)}")

    if (
        "rocket_storage_address" in raw_audit
        and raw_audit["rocket_storage_address"] != ROCKET_STORAGE_ADDRESS
    ):
        raise ValueError(
            "burnable_collateral_audit.rocket_storage_address must equal canonical RocketStorage"
        )
    if (
        "rocket_deposit_pool_key_bytes32" in raw_audit
        and raw_audit["rocket_deposit_pool_key_bytes32"] != ROCKET_DEPOSIT_POOL_KEY_HEX
    ):
        raise ValueError(
            "burnable_collateral_audit.rocket_deposit_pool_key_bytes32 must equal canonical key"
        )
    if (
        "legacy_deposit_pool_address" in raw_audit
        and raw_audit["legacy_deposit_pool_address"] != ROCKET_DEPOSIT_POOL_ADDRESS
    ):
        raise ValueError(
            "burnable_collateral_audit.legacy_deposit_pool_address must equal legacy "
            "RocketDepositPool"
        )
    if "reth_token_address" in raw_audit and raw_audit["reth_token_address"] != RETH_TOKEN_ADDRESS:
        raise ValueError(
            "burnable_collateral_audit.reth_token_address must equal canonical rETH token"
        )

    resolved_dp = raw_audit["resolved_deposit_pool_address"]
    if not _is_lower_addr(resolved_dp):
        raise ValueError(
            "burnable_collateral_audit.resolved_deposit_pool_address must be a non-zero "
            "lowercase address"
        )
    if snapshot_dp_addr is not None and snapshot_dp_addr != resolved_dp:
        raise ValueError(
            f"current_el_snapshot.deposit_pool_address ({snapshot_dp_addr}) conflicts with "
            f"burnable_collateral_audit.resolved_deposit_pool_address ({resolved_dp})"
        )

    if "deposit_pool_balance_wei" in raw_audit:
        audit_dp_bal = _parse_uint256_input(
            raw_audit["deposit_pool_balance_wei"],
            "burnable_collateral_audit.deposit_pool_balance_wei",
        )
        if audit_dp_bal != curr_dp_bal_wei:
            raise ValueError(
                f"burnable_collateral_audit.deposit_pool_balance_wei ({audit_dp_bal}) conflicts "
                f"with current_el.deposit_pool_balance_wei ({curr_dp_bal_wei})"
            )

    dp_excess = _parse_uint256_input(
        raw_audit["deposit_pool_excess_balance_wei"],
        "burnable_collateral_audit.deposit_pool_excess_balance_wei",
    )
    if curr_dp_excess_wei is not None and curr_dp_excess_wei != dp_excess:
        raise ValueError(
            f"current_el_snapshot.deposit_pool_excess_wei ({curr_dp_excess_wei}) conflicts with "
            f"burnable_collateral_audit.deposit_pool_excess_balance_wei ({dp_excess})"
        )

    dp_node_raw = raw_audit.get("deposit_pool_node_balance_wei")
    dp_node: int | None = (
        None
        if dp_node_raw is None
        else _parse_uint256_input(
            dp_node_raw, "burnable_collateral_audit.deposit_pool_node_balance_wei"
        )
    )
    reth_eth = _parse_uint256_input(
        raw_audit["reth_contract_eth_balance_wei"],
        "burnable_collateral_audit.reth_contract_eth_balance_wei",
    )
    total_coll = _parse_uint256_input(
        raw_audit["reth_total_collateral_wei"],
        "burnable_collateral_audit.reth_total_collateral_wei",
    )
    legacy_raw = raw_audit.get("legacy_deposit_pool_excess_balance_wei")
    legacy_excess: int | None = (
        None
        if legacy_raw is None
        else _parse_uint256_input(
            legacy_raw, "burnable_collateral_audit.legacy_deposit_pool_excess_balance_wei"
        )
    )

    canonical = build_burnable_collateral_audit(
        resolved_deposit_pool_address=str(resolved_dp),
        deposit_pool_balance_wei=curr_dp_bal_wei,
        deposit_pool_excess_balance_wei=dp_excess,
        reth_contract_eth_balance_wei=reth_eth,
        reth_total_collateral_wei=total_coll,
        deposit_pool_surge_detected=deposit_pool_surge_detected,
        deposit_pool_surge_threshold_wei=deposit_pool_surge_threshold_wei,
        deposit_pool_node_balance_wei=dp_node,
        legacy_deposit_pool_excess_balance_wei=legacy_excess,
    )

    # If the caller supplied any pre-derived fields, verify every one matches fail-closed.
    for bool_key in (
        "deposit_pool_upgraded_from_legacy",
        "conservation_verified",
        "legacy_stale_address_phantom_detected",
        "deposit_pool_surge_is_queue_locked",
        "immediate_burnable_surge_detected",
    ):
        if bool_key in raw_audit and (
            type(raw_audit[bool_key]) is not bool or raw_audit[bool_key] is not canonical[bool_key]
        ):
            raise ValueError(
                f"burnable_collateral_audit.{bool_key} conflicts with canonical value "
                f"{canonical[bool_key]!r}"
            )
    for int_key in ("queue_locked_deposit_pool_wei", "immediately_burnable_eth_wei"):
        if int_key in raw_audit:
            parsed_val = _parse_uint256_input(
                raw_audit[int_key], f"burnable_collateral_audit.{int_key}"
            )
            if str(parsed_val) != canonical[int_key]:
                raise ValueError(
                    f"burnable_collateral_audit.{int_key} ({parsed_val}) conflicts with "
                    f"canonical value ({canonical[int_key]})"
                )
    if "legacy_excess_phantom_wei" in raw_audit:
        raw_phantom = raw_audit["legacy_excess_phantom_wei"]
        if canonical["legacy_excess_phantom_wei"] is None:
            if raw_phantom is not None:
                raise ValueError(
                    "burnable_collateral_audit.legacy_excess_phantom_wei must be None when "
                    "legacy_deposit_pool_excess_balance_wei is None"
                )
        else:
            parsed_phantom = _parse_uint256_input(
                raw_phantom, "burnable_collateral_audit.legacy_excess_phantom_wei"
            )
            if str(parsed_phantom) != canonical["legacy_excess_phantom_wei"]:
                raise ValueError(
                    f"burnable_collateral_audit.legacy_excess_phantom_wei ({parsed_phantom}) "
                    f"conflicts with canonical value ({canonical['legacy_excess_phantom_wei']})"
                )

    return canonical


def _validate_rpc_evidence_list(
    rpc_evidence: Sequence[Mapping[str, Any]],
    *,
    capture_mode: str,
    el_requests_used: int,
    min_live_requests: int = MIN_LIVE_EL_REQUESTS,
) -> list[dict[str, Any]]:
    if capture_mode == CAPTURE_MODE_OFFLINE_SNAPSHOT:
        if el_requests_used != 0 or len(rpc_evidence) != 0:
            raise ValueError(
                "offline_snapshot mode requires el_requests_used == 0 and empty rpc_evidence"
            )
        return []

    if not (min_live_requests <= el_requests_used <= MAX_LIVE_EL_REQUESTS):
        raise ValueError(
            f"live_el_probe mode requires el_requests_used in "
            f"{min_live_requests}..{MAX_LIVE_EL_REQUESTS}, got {el_requests_used}"
        )
    if len(rpc_evidence) != el_requests_used:
        raise ValueError(
            f"rpc_evidence length ({len(rpc_evidence)}) must equal "
            f"el_requests_used ({el_requests_used})"
        )

    normalized: list[dict[str, Any]] = []
    for expected_id, entry in enumerate(rpc_evidence, start=1):
        if not isinstance(entry, Mapping) or set(entry) != _RPC_EVIDENCE_KEYS:
            raise ValueError(f"rpc_evidence[{expected_id - 1}] has invalid keys")
        if (
            type(entry["id"]) is not int
            or entry["id"] != expected_id
            or type(entry["stage"]) is not str
            or not entry["stage"].strip()
            or entry["method"] not in ALLOWED_EL_RPC_METHODS
            or not _is_nonneg_int(entry["status_code"])
            or not _is_sha256(entry["request_sha256"])
            or not _is_sha256(entry["response_sha256"])
        ):
            raise ValueError(f"rpc_evidence[{expected_id - 1}] failed field validation")
        normalized.append(
            {
                "id": entry["id"],
                "stage": entry["stage"],
                "method": entry["method"],
                "status_code": entry["status_code"],
                "request_sha256": entry["request_sha256"],
                "response_sha256": entry["response_sha256"],
            }
        )
    return normalized


def _extract_cl_join(
    *,
    baseline_exit_sha: str,
    optional_unlock_watcher: Mapping[str, Any] | None,
    optional_unlock_calendar: Mapping[str, Any] | None,
    allow_independent_cl_snapshot: bool,
) -> tuple[dict[str, Any] | None, dict[str, dict[str, Any]]]:
    if optional_unlock_watcher is not None and optional_unlock_calendar is not None:
        raise ValueError(
            "cannot supply both optional_unlock_watcher and optional_unlock_calendar; choose one"
        )
    if optional_unlock_watcher is None and optional_unlock_calendar is None:
        return None, {}

    if optional_unlock_watcher is not None:
        if not verify_saturn_unlock_watcher_report(optional_unlock_watcher):
            raise ValueError(
                f"optional_unlock_watcher failed fail-closed {WATCHER_SCHEMA} verification"
            )
        w_prov = optional_unlock_watcher["provenance"]
        curr_snap = optional_unlock_watcher["calendar_snapshots"]["current"]
        strictly_linked = (
            w_prov["current_exit_unlocks_sha256"] == baseline_exit_sha
            or w_prov["baseline_exit_unlocks_sha256"] == baseline_exit_sha
        )
        if not strictly_linked and not allow_independent_cl_snapshot:
            raise ValueError(
                "optional_unlock_watcher exit_unlocks_sha256 does not match baseline_exit_unlocks "
                "(pass allow_independent_cl_snapshot=True to explicitly allow independent CL join)"
            )
        head_slot = int(curr_snap["beacon_head_slot"])
        head_epoch = int(curr_snap["beacon_head_epoch"])
        head_ts = int(curr_snap["beacon_head_timestamp_s"])
        cl_context: dict[str, Any] = {
            "source_schema": WATCHER_SCHEMA,
            "report_sha256": str(optional_unlock_watcher["report_sha256"]),
            "beacon_head_slot": head_slot,
            "beacon_head_epoch": head_epoch,
            "beacon_head_timestamp_s": head_ts,
            "beacon_head_utc": format_utc_timestamp(head_ts),
            "global_alert_level": str(
                optional_unlock_watcher["summary"]["current_global_alert_level"]
            ),
            "watcher_status_verdict": str(optional_unlock_watcher["watcher_status_verdict"]),
            "strictly_linked_to_baseline": strictly_linked,
        }
        cl_by_mp: dict[str, dict[str, Any]] = {}
        for diff_row in optional_unlock_watcher["megapool_diffs"]:
            if diff_row["diff_status"] == DIFF_STATUS_REMOVED:
                continue
            ts_val = diff_row["current_earliest_unlock_utc_timestamp_s"]
            cl_by_mp[str(diff_row["megapool"])] = {
                "cl_lifecycle_state": str(diff_row["current_lifecycle_state"]),
                "cl_earliest_unlock_utc_timestamp_s": None if ts_val is None else int(ts_val),
                "cl_earliest_unlock_utc": (
                    None if ts_val is None else format_utc_timestamp(int(ts_val))
                ),
                "cl_seconds_until_unlock": (
                    None
                    if diff_row["current_countdown_s"] is None
                    else int(diff_row["current_countdown_s"])
                ),
                "cl_expected_unlock_eth_wei": str(diff_row["current_eth_to_unlock_wei"]),
                "cl_alert_level": str(diff_row["current_alert_level"]),
            }
        return cl_context, cl_by_mp

    # optional_unlock_calendar path
    if optional_unlock_calendar is None or not verify_saturn_unlock_calendar_report(
        optional_unlock_calendar
    ):
        raise ValueError(
            f"optional_unlock_calendar failed fail-closed {CALENDAR_SCHEMA} verification"
        )
    c_prov = optional_unlock_calendar["provenance"]
    strictly_linked = c_prov["exit_unlocks_sha256"] == baseline_exit_sha
    if not strictly_linked and not allow_independent_cl_snapshot:
        raise ValueError(
            "optional_unlock_calendar exit_unlocks_sha256 does not match baseline_exit_unlocks "
            "(pass allow_independent_cl_snapshot=True to explicitly allow independent CL join)"
        )
    head_slot = int(c_prov["beacon_head_slot"])
    head_epoch = int(c_prov["beacon_head_epoch"])
    head_ts = int(c_prov["beacon_head_timestamp_s"])
    cl_context = {
        "source_schema": CALENDAR_SCHEMA,
        "report_sha256": str(optional_unlock_calendar["report_sha256"]),
        "beacon_head_slot": head_slot,
        "beacon_head_epoch": head_epoch,
        "beacon_head_timestamp_s": head_ts,
        "beacon_head_utc": format_utc_timestamp(head_ts),
        "global_alert_level": str(optional_unlock_calendar["schedule"]["global_alert_level"]),
        "watcher_status_verdict": None,
        "strictly_linked_to_baseline": strictly_linked,
    }
    cl_by_mp = {}
    for mp_row in optional_unlock_calendar["megapools"]:
        ts_val = mp_row["earliest_unlock_timestamp_s"]
        cl_by_mp[str(mp_row["address"])] = {
            "cl_lifecycle_state": str(mp_row["lifecycle_state"]),
            "cl_earliest_unlock_utc_timestamp_s": None if ts_val is None else int(ts_val),
            "cl_earliest_unlock_utc": (
                None if ts_val is None else format_utc_timestamp(int(ts_val))
            ),
            "cl_seconds_until_unlock": (
                None
                if mp_row["seconds_until_unlock"] is None
                else int(mp_row["seconds_until_unlock"])
            ),
            "cl_expected_unlock_eth_wei": str(mp_row["pending_protocol_share_eth_wei"]),
            "cl_alert_level": str(mp_row["alert_level"]),
        }
    return cl_context, cl_by_mp


def _resolve_optional_baseline_scalar(
    caller_val: int | None,
    prior_raw: str | None,
    *,
    label: str,
    allow_zero: bool,
) -> int | None:
    parsed_caller: int | None = None
    if caller_val is not None:
        if type(caller_val) is not int:
            raise ValueError(f"{label} must be an integer or None")
        parsed_caller = _parse_uint256_input(caller_val, label, allow_zero=allow_zero)

    parsed_prior: int | None = None if prior_raw is None else int(prior_raw, 10)

    if parsed_caller is not None and parsed_prior is not None and parsed_caller != parsed_prior:
        raise ValueError(
            f"{label} ({parsed_caller}) conflicts with optional_prior_el_watch baseline "
            f"({parsed_prior})"
        )
    return parsed_caller if parsed_caller is not None else parsed_prior


def build_saturn_el_balance_watch_report(
    *,
    baseline_exit_unlocks: Mapping[str, Any],
    current_el_snapshot: Mapping[str, Any],
    optional_unlock_watcher: Mapping[str, Any] | None = None,
    optional_unlock_calendar: Mapping[str, Any] | None = None,
    optional_prior_el_watch: Mapping[str, Any] | None = None,
    baseline_deposit_pool_balance_wei: int | None = None,
    baseline_deposit_pool_excess_wei: int | None = None,
    baseline_reth_exchange_rate_wad: int | None = None,
    credit_alert_threshold_wei: int = DEFAULT_CREDIT_ALERT_THRESHOLD_WEI,
    deposit_pool_surge_threshold_wei: int = DEFAULT_DEPOSIT_POOL_SURGE_THRESHOLD_WEI,
    early_unlock_trigger_threshold_wei: int = DEFAULT_EARLY_UNLOCK_TRIGGER_THRESHOLD_WEI,
    cl_approaching_window_s: int = DEFAULT_CL_APPROACHING_WINDOW_S,
    allow_independent_cl_snapshot: bool = False,
    capture_mode: str = CAPTURE_MODE_OFFLINE_SNAPSHOT,
    el_requests_used: int = 0,
    rpc_url_redacted: str | None = None,
    rpc_evidence: Sequence[Mapping[str, Any]] = (),
    baseline_exit_unlocks_file_sha256: str | None = None,
    current_el_snapshot_file_sha256: str | None = None,
    cl_source_file_sha256: str | None = None,
    prior_el_watch_file_sha256: str | None = None,
    burnable_collateral_audit: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build, seal, and self-verify an ``oasis.reth-saturn-el-balance-watch.v1`` report."""
    if type(allow_independent_cl_snapshot) is not bool:
        raise ValueError("allow_independent_cl_snapshot must be a strict bool")
    if burnable_collateral_audit is not None and not isinstance(burnable_collateral_audit, Mapping):
        raise ValueError("burnable_collateral_audit must be a mapping or None")
    if type(capture_mode) is not str or capture_mode not in CAPTURE_MODES:
        raise ValueError(f"capture_mode must be one of {sorted(CAPTURE_MODES)}")
    if not _is_nonneg_int(el_requests_used):
        raise ValueError("el_requests_used must be a non-negative integer")
    if capture_mode == CAPTURE_MODE_OFFLINE_SNAPSHOT:
        if rpc_url_redacted is not None:
            raise ValueError("offline_snapshot mode requires rpc_url_redacted is None")
    elif not _is_valid_redacted_https_url(rpc_url_redacted):
        raise ValueError("live_el_probe mode requires a valid redacted HTTPS rpc_url_redacted")

    for name, value in (
        ("baseline_exit_unlocks_file_sha256", baseline_exit_unlocks_file_sha256),
        ("current_el_snapshot_file_sha256", current_el_snapshot_file_sha256),
        ("cl_source_file_sha256", cl_source_file_sha256),
        ("prior_el_watch_file_sha256", prior_el_watch_file_sha256),
    ):
        if not _is_opt_sha256(value):
            raise ValueError(f"{name} must be None or a 64-hex sha256")

    for name, thresh in (
        ("credit_alert_threshold_wei", credit_alert_threshold_wei),
        ("deposit_pool_surge_threshold_wei", deposit_pool_surge_threshold_wei),
        ("early_unlock_trigger_threshold_wei", early_unlock_trigger_threshold_wei),
    ):
        if not _is_pos_int(thresh) or thresh > MAX_THRESHOLD_WEI:
            raise ValueError(f"{name} must be in 1..{MAX_THRESHOLD_WEI}, got {thresh!r}")
    if credit_alert_threshold_wei > early_unlock_trigger_threshold_wei:
        raise ValueError(
            "credit_alert_threshold_wei cannot exceed early_unlock_trigger_threshold_wei"
        )
    if not _is_nonneg_int(cl_approaching_window_s) or (
        cl_approaching_window_s > MAX_CL_APPROACHING_WINDOW_S
    ):
        raise ValueError(
            f"cl_approaching_window_s must be in 0..{MAX_CL_APPROACHING_WINDOW_S}, "
            f"got {cl_approaching_window_s!r}"
        )

    has_snapshot_audit = (
        isinstance(current_el_snapshot, Mapping)
        and current_el_snapshot.get("burnable_collateral_audit") is not None
    )
    has_burnable_audit = burnable_collateral_audit is not None or has_snapshot_audit
    evidence_list = _validate_rpc_evidence_list(
        rpc_evidence,
        capture_mode=capture_mode,
        el_requests_used=el_requests_used,
        min_live_requests=(
            LIVE_EL_ROCKET_STORAGE_EXPECTED_REQUESTS if has_burnable_audit else MIN_LIVE_EL_REQUESTS
        ),
    )

    if not verify_saturn_exit_unlock_input(baseline_exit_unlocks):
        raise ValueError(
            f"baseline_exit_unlocks failed fail-closed {EXIT_UNLOCKS_SCHEMA} verification"
        )

    base_prov = baseline_exit_unlocks["provenance"]
    baseline_sha = str(baseline_exit_unlocks["report_sha256"])
    base_block = int(base_prov["block_number"])
    base_hash = str(base_prov["block_hash"])
    base_ts = int(base_prov["block_timestamp"])
    base_fee_wei = int(str(base_prov["base_fee_per_gas_wei"]), 10)

    baseline_rows_by_mp: dict[str, Mapping[str, Any]] = {
        str(row["address"]): row for row in baseline_exit_unlocks["watched_megapools"]
    }

    parsed_curr = _validate_current_el_snapshot(
        current_el_snapshot,
        expected_megapools=set(baseline_rows_by_mp),
        require_parent_hash=(capture_mode == CAPTURE_MODE_LIVE_EL_PROBE),
        has_external_burnable_audit=(burnable_collateral_audit is not None),
    )

    curr_block = int(parsed_curr["block_number"])
    curr_hash = str(parsed_curr["block_hash"])
    curr_parent_hash: str | None = parsed_curr["parent_hash"]
    curr_ts = int(parsed_curr["block_timestamp"])
    curr_base_fee_wei = int(parsed_curr["base_fee_wei"])
    snapshot_dp_addr: str | None = parsed_curr["deposit_pool_address"]
    curr_dp_bal_wei = int(parsed_curr["deposit_pool_balance_wei"])
    curr_dp_excess_wei: int | None = parsed_curr["deposit_pool_excess_wei"]
    curr_rate_wad = int(parsed_curr["reth_exchange_rate_wad"])
    curr_balances: dict[str, int] = parsed_curr["megapool_balances_wei"]
    snap_audit_raw: Mapping[str, Any] | None = parsed_curr["burnable_collateral_audit"]

    # Monotonicity and same-block consistency vs baseline_exit_unlocks.
    if curr_block < base_block:
        raise ValueError(
            f"non-monotonic EL block rollback: current {curr_block} < baseline {base_block}"
        )
    if curr_ts < base_ts:
        raise ValueError(
            f"non-monotonic EL timestamp rollback: current {curr_ts} < baseline {base_ts}"
        )
    if curr_block == base_block:
        if curr_hash != base_hash:
            raise ValueError(
                f"conflicting EL block_hash at identical block {curr_block}: "
                f"{base_hash} != {curr_hash}"
            )
        if curr_ts != base_ts:
            raise ValueError(
                f"conflicting EL block_timestamp at identical block {curr_block}: "
                f"{base_ts} != {curr_ts}"
            )
        if curr_base_fee_wei != base_fee_wei:
            raise ValueError(
                f"conflicting EL base_fee_wei at identical block {curr_block}: "
                f"{base_fee_wei} != {curr_base_fee_wei}"
            )
        for mp_addr, base_row in baseline_rows_by_mp.items():
            base_bal = int(str(base_row["eth_balance_wei"]), 10)
            if curr_balances[mp_addr] != base_bal:
                raise ValueError(
                    f"conflicting Megapool balance at identical block {curr_block} for {mp_addr}: "
                    f"{base_bal} != {curr_balances[mp_addr]}"
                )

    # Optional prior EL watch validation & multi-tick consistency.
    prior_el_summary: dict[str, Any] | None = None
    prior_balances_by_mp: dict[str, int] = {}
    prior_block: int | None = None
    prior_ts: int | None = None
    prior_dp_bal_wei: int | None = None
    prior_rate_wad: int | None = None
    prior_sha: str | None = None

    if optional_prior_el_watch is not None:
        if not verify_saturn_el_balance_watch_report(optional_prior_el_watch):
            raise ValueError(
                f"optional_prior_el_watch failed fail-closed {EL_BALANCE_WATCH_SCHEMA} verification"
            )
        prior_prov = optional_prior_el_watch["provenance"]
        if prior_prov["baseline_exit_unlocks_sha256"] != baseline_sha:
            raise ValueError(
                "optional_prior_el_watch baseline_exit_unlocks_sha256 does not match "
                "baseline_exit_unlocks"
            )
        prior_curr = optional_prior_el_watch["current_el"]
        prior_block = int(prior_curr["block_number"])
        prior_hash = str(prior_curr["block_hash"])
        prior_ts = int(prior_curr["block_timestamp"])
        prior_base_fee_wei = int(str(prior_curr["base_fee_wei"]), 10)
        prior_dp_bal_wei = int(str(prior_curr["deposit_pool_balance_wei"]), 10)
        prior_rate_wad = int(str(prior_curr["reth_exchange_rate_wad"]), 10)
        prior_sha = str(optional_prior_el_watch["report_sha256"])

        prior_balances_by_mp = {
            str(r["megapool"]): int(str(r["current_eth_balance_wei"]), 10)
            for r in optional_prior_el_watch["megapools"]
        }
        if set(prior_balances_by_mp) != set(baseline_rows_by_mp):
            raise ValueError(
                "optional_prior_el_watch tracked Megapools do not match baseline_exit_unlocks"
            )

        if curr_block < prior_block:
            raise ValueError(
                f"non-monotonic EL block rollback vs prior EL watch: "
                f"current {curr_block} < prior {prior_block}"
            )
        if curr_ts < prior_ts:
            raise ValueError(
                f"non-monotonic EL timestamp rollback vs prior EL watch: "
                f"current {curr_ts} < prior {prior_ts}"
            )
        if curr_block == prior_block:
            if (
                curr_hash != prior_hash
                or curr_ts != prior_ts
                or curr_base_fee_wei != prior_base_fee_wei
                or curr_dp_bal_wei != prior_dp_bal_wei
                or curr_rate_wad != prior_rate_wad
            ):
                raise ValueError(
                    f"conflicting EL state at identical block {curr_block} vs prior EL watch"
                )
            for mp_addr, prior_bal in prior_balances_by_mp.items():
                if curr_balances[mp_addr] != prior_bal:
                    raise ValueError(
                        f"conflicting Megapool balance at identical block {curr_block} vs prior "
                        f"EL watch for {mp_addr}"
                    )

        prior_el_summary = {
            "report_sha256": prior_sha,
            "block_number": prior_block,
            "block_hash": prior_hash,
            "block_timestamp": prior_ts,
            "block_utc": format_utc_timestamp(prior_ts),
            "base_fee_wei": str(prior_base_fee_wei),
            "deposit_pool_balance_wei": str(prior_dp_bal_wei),
            "reth_exchange_rate_wad": str(prior_rate_wad),
            "el_watch_verdict": str(optional_prior_el_watch["el_watch_verdict"]),
        }

        prior_base_el = optional_prior_el_watch["baseline_el"]
        resolved_base_dp = _resolve_optional_baseline_scalar(
            baseline_deposit_pool_balance_wei,
            prior_base_el["deposit_pool_balance_wei"],
            label="baseline_deposit_pool_balance_wei",
            allow_zero=True,
        )
        resolved_base_dp_excess = _resolve_optional_baseline_scalar(
            baseline_deposit_pool_excess_wei,
            prior_base_el["deposit_pool_excess_wei"],
            label="baseline_deposit_pool_excess_wei",
            allow_zero=True,
        )
        resolved_base_rate = _resolve_optional_baseline_scalar(
            baseline_reth_exchange_rate_wad,
            prior_base_el["reth_exchange_rate_wad"],
            label="baseline_reth_exchange_rate_wad",
            allow_zero=False,
        )
    else:
        if prior_el_watch_file_sha256 is not None:
            raise ValueError(
                "prior_el_watch_file_sha256 requires optional_prior_el_watch to be provided"
            )
        resolved_base_dp = _resolve_optional_baseline_scalar(
            baseline_deposit_pool_balance_wei,
            None,
            label="baseline_deposit_pool_balance_wei",
            allow_zero=True,
        )
        resolved_base_dp_excess = _resolve_optional_baseline_scalar(
            baseline_deposit_pool_excess_wei,
            None,
            label="baseline_deposit_pool_excess_wei",
            allow_zero=True,
        )
        resolved_base_rate = _resolve_optional_baseline_scalar(
            baseline_reth_exchange_rate_wad,
            None,
            label="baseline_reth_exchange_rate_wad",
            allow_zero=False,
        )

    if resolved_base_dp_excess is not None and resolved_base_dp is None:
        raise ValueError(
            "baseline_deposit_pool_excess_wei requires baseline_deposit_pool_balance_wei"
        )
    if (
        resolved_base_dp_excess is not None
        and resolved_base_dp is not None
        and resolved_base_dp_excess > resolved_base_dp
    ):
        raise ValueError(
            "baseline_deposit_pool_excess_wei cannot exceed baseline_deposit_pool_balance_wei"
        )
    if curr_block == base_block:
        if resolved_base_dp is not None and resolved_base_dp != curr_dp_bal_wei:
            raise ValueError(
                f"conflicting deposit_pool_balance_wei at identical block {curr_block}: "
                f"{resolved_base_dp} != {curr_dp_bal_wei}"
            )
        if resolved_base_rate is not None and resolved_base_rate != curr_rate_wad:
            raise ValueError(
                f"conflicting reth_exchange_rate_wad at identical block {curr_block}: "
                f"{resolved_base_rate} != {curr_rate_wad}"
            )

    # Optional CL join (watcher or calendar).
    cl_context, cl_by_mp = _extract_cl_join(
        baseline_exit_sha=baseline_sha,
        optional_unlock_watcher=optional_unlock_watcher,
        optional_unlock_calendar=optional_unlock_calendar,
        allow_independent_cl_snapshot=allow_independent_cl_snapshot,
    )
    if cl_context is None and cl_source_file_sha256 is not None:
        raise ValueError("cl_source_file_sha256 requires a CL watcher or calendar input")

    # Build per-Megapool records.
    raw_rows: list[dict[str, Any]] = []
    for mp_addr, base_row in baseline_rows_by_mp.items():
        base_bal = int(str(base_row["eth_balance_wei"]), 10)
        curr_bal = curr_balances[mp_addr]
        delta_wei = curr_bal - base_bal

        if optional_prior_el_watch is not None:
            prior_bal_val = prior_balances_by_mp[mp_addr]
            prior_bal_opt: int | None = prior_bal_val
            prior_delta_opt: int | None = curr_bal - prior_bal_val
        else:
            prior_bal_opt = None
            prior_delta_opt = None

        early_credit = delta_wei >= credit_alert_threshold_wei
        early_dist = delta_wei <= -credit_alert_threshold_wei
        early_trigger = delta_wei >= early_unlock_trigger_threshold_wei

        cl_row = cl_by_mp.get(mp_addr)
        if cl_row is not None:
            cl_lc: str | None = cl_row["cl_lifecycle_state"]
            cl_ts: int | None = cl_row["cl_earliest_unlock_utc_timestamp_s"]
            cl_utc: str | None = cl_row["cl_earliest_unlock_utc"]
            cl_secs: int | None = cl_row["cl_seconds_until_unlock"]
            cl_exp_eth: str | None = cl_row["cl_expected_unlock_eth_wei"]
            cl_alert: str | None = cl_row["cl_alert_level"]
        else:
            cl_lc = None
            cl_ts = None
            cl_utc = None
            cl_secs = None
            cl_exp_eth = None
            cl_alert = None

        early_pre_window = (early_credit or early_dist) and cl_secs is not None and cl_secs > 0

        raw_rows.append(
            {
                "megapool": mp_addr,
                "node_address": base_row["node_address"],
                "baseline_watch_status": str(base_row["status"]),
                "baseline_exiting_validator_count": int(base_row["exiting_validator_count"]),
                "baseline_eth_balance_wei": str(base_bal),
                "current_eth_balance_wei": str(curr_bal),
                "balance_delta_wei": str(delta_wei),
                "prior_eth_balance_wei": None if prior_bal_opt is None else str(prior_bal_opt),
                "prior_balance_delta_wei": (
                    None if prior_delta_opt is None else str(prior_delta_opt)
                ),
                "early_credit_detected": early_credit,
                "early_distribution_detected": early_dist,
                "early_unlock_credit_trigger": early_trigger,
                "cl_lifecycle_state": cl_lc,
                "cl_earliest_unlock_utc_timestamp_s": cl_ts,
                "cl_earliest_unlock_utc": cl_utc,
                "cl_seconds_until_unlock": cl_secs,
                "cl_expected_unlock_eth_wei": cl_exp_eth,
                "cl_alert_level": cl_alert,
                "early_pre_window_activity": early_pre_window,
            }
        )

    megapools = sorted(raw_rows, key=megapool_el_watch_sort_key)

    # Aggregate summary & deltas.
    total_base_bal = sum(int(r["baseline_eth_balance_wei"], 10) for r in megapools)
    total_curr_bal = sum(int(r["current_eth_balance_wei"], 10) for r in megapools)
    total_delta_bal = total_curr_bal - total_base_bal
    total_prior_delta_bal: int | None = (
        None
        if optional_prior_el_watch is None
        else sum(int(str(r["prior_balance_delta_wei"]), 10) for r in megapools)
    )
    credited_cnt = sum(1 for r in megapools if r["early_credit_detected"])
    distributed_cnt = sum(1 for r in megapools if r["early_distribution_detected"])
    trigger_cnt = sum(1 for r in megapools if r["early_unlock_credit_trigger"])
    pre_window_cnt = sum(1 for r in megapools if r["early_pre_window_activity"])

    dp_delta_wei: int | None = (
        None if resolved_base_dp is None else curr_dp_bal_wei - resolved_base_dp
    )
    rate_delta_wad: int | None = (
        None if resolved_base_rate is None else curr_rate_wad - resolved_base_rate
    )
    prior_dp_delta_wei: int | None = (
        None if prior_dp_bal_wei is None else curr_dp_bal_wei - prior_dp_bal_wei
    )
    prior_rate_delta_wad: int | None = (
        None if prior_rate_wad is None else curr_rate_wad - prior_rate_wad
    )

    cl_approaching = compute_cl_window_approaching_or_crossed(
        megapools,
        cl_approaching_window_s=cl_approaching_window_s,
    )
    verdict, dp_surge = determine_el_watch_verdict(
        deposit_pool_balance_wei=curr_dp_bal_wei,
        deposit_pool_delta_wei=dp_delta_wei,
        deposit_pool_surge_threshold_wei=deposit_pool_surge_threshold_wei,
        early_unlock_trigger_threshold_wei=early_unlock_trigger_threshold_wei,
        credited_megapool_count=credited_cnt,
        distributed_megapool_count=distributed_cnt,
        early_unlock_credit_trigger_count=trigger_cnt,
        cl_window_approaching_or_crossed=cl_approaching,
    )
    material_activity = verdict != VERDICT_QUIET_LOCKED

    resolved_audit: dict[str, Any] | None = None
    if snap_audit_raw is not None:
        resolved_audit = _parse_burnable_collateral_audit_input(
            snap_audit_raw,
            curr_dp_bal_wei=curr_dp_bal_wei,
            curr_dp_excess_wei=curr_dp_excess_wei,
            snapshot_dp_addr=snapshot_dp_addr,
            deposit_pool_surge_detected=dp_surge,
            deposit_pool_surge_threshold_wei=deposit_pool_surge_threshold_wei,
        )
    if burnable_collateral_audit is not None:
        param_audit = _parse_burnable_collateral_audit_input(
            burnable_collateral_audit,
            curr_dp_bal_wei=curr_dp_bal_wei,
            curr_dp_excess_wei=curr_dp_excess_wei,
            snapshot_dp_addr=snapshot_dp_addr,
            deposit_pool_surge_detected=dp_surge,
            deposit_pool_surge_threshold_wei=deposit_pool_surge_threshold_wei,
        )
        if resolved_audit is not None and resolved_audit != param_audit:
            raise ValueError(
                "burnable_collateral_audit parameter conflicts with "
                "current_el_snapshot.burnable_collateral_audit"
            )
        resolved_audit = param_audit

    if resolved_audit is not None:
        curr_dp_excess_wei = int(resolved_audit["deposit_pool_excess_balance_wei"], 10)
        if (
            optional_prior_el_watch is not None
            and curr_block == prior_block
            and isinstance(optional_prior_el_watch.get("burnable_collateral_audit"), Mapping)
        ):
            prior_audit = optional_prior_el_watch["burnable_collateral_audit"]
            for audit_field in (
                "resolved_deposit_pool_address",
                "deposit_pool_balance_wei",
                "deposit_pool_excess_balance_wei",
                "reth_contract_eth_balance_wei",
                "reth_total_collateral_wei",
            ):
                if resolved_audit[audit_field] != prior_audit[audit_field]:
                    raise ValueError(
                        f"conflicting burnable_collateral_audit.{audit_field} at identical "
                        f"block {curr_block} vs prior EL watch"
                    )

    provenance_dp_address = (
        ROCKET_DEPOSIT_POOL_ADDRESS
        if resolved_audit is None
        else str(resolved_audit["resolved_deposit_pool_address"])
    )

    earliest_cl_row = next(
        (r for r in megapools if r["cl_earliest_unlock_utc_timestamp_s"] is not None),
        None,
    )

    el_delta: dict[str, Any] = {
        "block_delta": curr_block - base_block,
        "elapsed_block_timestamp_s": curr_ts - base_ts,
        "base_fee_delta_wei": str(curr_base_fee_wei - base_fee_wei),
        "deposit_pool_delta_wei": None if dp_delta_wei is None else str(dp_delta_wei),
        "reth_exchange_rate_delta_wad": None if rate_delta_wad is None else str(rate_delta_wad),
        "prior_block_delta": None if prior_block is None else curr_block - prior_block,
        "prior_elapsed_block_timestamp_s": None if prior_ts is None else curr_ts - prior_ts,
        "prior_deposit_pool_delta_wei": (
            None if prior_dp_delta_wei is None else str(prior_dp_delta_wei)
        ),
        "prior_reth_exchange_rate_delta_wad": (
            None if prior_rate_delta_wad is None else str(prior_rate_delta_wad)
        ),
    }

    cl_source_schema = None if cl_context is None else str(cl_context["source_schema"])
    cl_source_sha = None if cl_context is None else str(cl_context["report_sha256"])
    cl_linked: bool | None = (
        None if cl_context is None else bool(cl_context["strictly_linked_to_baseline"])
    )

    provenance: dict[str, Any] = {
        "chain_id": CHAIN_ID,
        "rpc_cost_usd_micros": 0,
        "capture_mode": capture_mode,
        "el_requests_used": el_requests_used,
        "rpc_url_redacted": rpc_url_redacted,
        "multicall3_address": MULTICALL3_ADDRESS,
        "deposit_pool_address": provenance_dp_address,
        "reth_token_address": RETH_TOKEN_ADDRESS,
        "baseline_exit_unlocks_schema": EXIT_UNLOCKS_SCHEMA,
        "baseline_exit_unlocks_sha256": baseline_sha,
        "baseline_exit_unlocks_file_sha256": baseline_exit_unlocks_file_sha256,
        "current_el_snapshot_file_sha256": current_el_snapshot_file_sha256,
        "cl_source_schema": cl_source_schema,
        "cl_source_sha256": cl_source_sha,
        "cl_source_file_sha256": cl_source_file_sha256,
        "cl_strictly_linked_to_baseline": cl_linked,
        "prior_el_watch_schema": None if prior_sha is None else EL_BALANCE_WATCH_SCHEMA,
        "prior_el_watch_sha256": prior_sha,
        "prior_el_watch_file_sha256": prior_el_watch_file_sha256,
        "evidence_count": len(evidence_list),
        "evidence_digest_sha256": sha256_hex(canonical_json(evidence_list)),
        "rpc_evidence": evidence_list,
        "watch_binding_sha256": compute_watch_binding_sha256(
            chain_id=CHAIN_ID,
            baseline_exit_unlocks_sha256=baseline_sha,
            current_block_number=curr_block,
            current_block_hash=curr_hash,
            cl_source_sha256=cl_source_sha,
            prior_el_watch_sha256=prior_sha,
        ),
    }

    parameters: dict[str, Any] = {
        "credit_alert_threshold_wei": str(credit_alert_threshold_wei),
        "deposit_pool_surge_threshold_wei": str(deposit_pool_surge_threshold_wei),
        "early_unlock_trigger_threshold_wei": str(early_unlock_trigger_threshold_wei),
        "cl_approaching_window_s": cl_approaching_window_s,
        "max_live_el_requests": MAX_LIVE_EL_REQUESTS,
    }

    baseline_el: dict[str, Any] = {
        "block_number": base_block,
        "block_hash": base_hash,
        "block_timestamp": base_ts,
        "block_utc": format_utc_timestamp(base_ts),
        "base_fee_wei": str(base_fee_wei),
        "deposit_pool_balance_wei": None if resolved_base_dp is None else str(resolved_base_dp),
        "deposit_pool_excess_wei": (
            None if resolved_base_dp_excess is None else str(resolved_base_dp_excess)
        ),
        "reth_exchange_rate_wad": None if resolved_base_rate is None else str(resolved_base_rate),
    }

    current_el: dict[str, Any] = {
        "block_number": curr_block,
        "block_hash": curr_hash,
        "parent_hash": curr_parent_hash,
        "block_timestamp": curr_ts,
        "block_utc": format_utc_timestamp(curr_ts),
        "base_fee_wei": str(curr_base_fee_wei),
        "deposit_pool_balance_wei": str(curr_dp_bal_wei),
        "deposit_pool_excess_wei": None if curr_dp_excess_wei is None else str(curr_dp_excess_wei),
        "reth_exchange_rate_wad": str(curr_rate_wad),
    }

    summary: dict[str, Any] = {
        "el_watch_verdict": verdict,
        "material_activity_detected": material_activity,
        "tracked_megapool_count": len(megapools),
        "total_baseline_megapool_balance_wei": str(total_base_bal),
        "total_current_megapool_balance_wei": str(total_curr_bal),
        "total_megapool_balance_delta_wei": str(total_delta_bal),
        "total_prior_megapool_balance_delta_wei": (
            None if total_prior_delta_bal is None else str(total_prior_delta_bal)
        ),
        "credited_megapool_count": credited_cnt,
        "distributed_megapool_count": distributed_cnt,
        "early_unlock_credit_trigger_count": trigger_cnt,
        "early_pre_window_activity_count": pre_window_cnt,
        "deposit_pool_balance_wei": str(curr_dp_bal_wei),
        "deposit_pool_delta_wei": None if dp_delta_wei is None else str(dp_delta_wei),
        "prior_deposit_pool_delta_wei": (
            None if prior_dp_delta_wei is None else str(prior_dp_delta_wei)
        ),
        "deposit_pool_surge_detected": dp_surge,
        "reth_exchange_rate_wad": str(curr_rate_wad),
        "reth_exchange_rate_delta_wad": None if rate_delta_wad is None else str(rate_delta_wad),
        "cl_joined": cl_context is not None,
        "cl_window_approaching_or_crossed": cl_approaching,
        "earliest_cl_megapool": None if earliest_cl_row is None else earliest_cl_row["megapool"],
        "earliest_cl_unlock_utc_timestamp_s": (
            None
            if earliest_cl_row is None
            else earliest_cl_row["cl_earliest_unlock_utc_timestamp_s"]
        ),
        "earliest_cl_unlock_utc": (
            None if earliest_cl_row is None else earliest_cl_row["cl_earliest_unlock_utc"]
        ),
        "earliest_cl_seconds_until_unlock": (
            None if earliest_cl_row is None else earliest_cl_row["cl_seconds_until_unlock"]
        ),
    }

    report_body: dict[str, Any] = {
        "schema": EL_BALANCE_WATCH_SCHEMA,
        "disclaimer": DISCLAIMER,
        "provenance": provenance,
        "parameters": parameters,
        "baseline_el": baseline_el,
        "current_el": current_el,
        "prior_el": prior_el_summary,
        "cl_context": cl_context,
        "el_delta": el_delta,
        "el_watch_verdict": verdict,
        "material_activity_detected": material_activity,
        "summary": summary,
        "megapools": megapools,
        **_authority_flags(),
    }
    if resolved_audit is not None:
        report_body["burnable_collateral_audit"] = resolved_audit

    report = seal_saturn_el_balance_watch_report(report_body)
    if not verify_saturn_el_balance_watch_report(report):
        raise RuntimeError(f"internal self-verification failed for {EL_BALANCE_WATCH_SCHEMA}")
    return report


# ---------------------------------------------------------------------------
# Fail-closed verifier
# ---------------------------------------------------------------------------


def _verify_provenance(
    prov: object,
    *,
    curr_block: int,
    curr_hash: str,
    cl_context: Mapping[str, Any] | None,
    prior_el: Mapping[str, Any] | None,
    expected_deposit_pool_address: str = ROCKET_DEPOSIT_POOL_ADDRESS,
    min_live_requests: int = MIN_LIVE_EL_REQUESTS,
) -> bool:
    if not isinstance(prov, Mapping) or set(prov) != _PROVENANCE_KEYS:
        return False
    mode = prov["capture_mode"]
    reqs = prov["el_requests_used"]
    rpc_url = prov["rpc_url_redacted"]
    ev_count = prov["evidence_count"]
    ev_digest = prov["evidence_digest_sha256"]
    evidence = prov["rpc_evidence"]
    if (
        type(prov["chain_id"]) is not int
        or prov["chain_id"] != CHAIN_ID
        or type(prov["rpc_cost_usd_micros"]) is not int
        or prov["rpc_cost_usd_micros"] != 0
        or type(mode) is not str
        or mode not in CAPTURE_MODES
        or not _is_nonneg_int(reqs)
        or prov["multicall3_address"] != MULTICALL3_ADDRESS
        or prov["deposit_pool_address"] != expected_deposit_pool_address
        or prov["reth_token_address"] != RETH_TOKEN_ADDRESS
        or prov["baseline_exit_unlocks_schema"] != EXIT_UNLOCKS_SCHEMA
        or not _is_sha256(prov["baseline_exit_unlocks_sha256"])
        or not _is_opt_sha256(prov["baseline_exit_unlocks_file_sha256"])
        or not _is_opt_sha256(prov["current_el_snapshot_file_sha256"])
        or not _is_opt_sha256(prov["cl_source_file_sha256"])
        or not _is_opt_sha256(prov["prior_el_watch_file_sha256"])
        or not _is_nonneg_int(ev_count)
        or not _is_sha256(ev_digest)
        or not isinstance(evidence, list)
        or len(evidence) != ev_count
        or ev_count != reqs
    ):
        return False

    if mode == CAPTURE_MODE_OFFLINE_SNAPSHOT:
        if reqs != 0 or rpc_url is not None:
            return False
    else:
        if not (min_live_requests <= reqs <= MAX_LIVE_EL_REQUESTS):
            return False
        if not _is_valid_redacted_https_url(rpc_url):
            return False

    for expected_id, entry in enumerate(evidence, start=1):
        if not isinstance(entry, Mapping) or set(entry) != _RPC_EVIDENCE_KEYS:
            return False
        if (
            type(entry["id"]) is not int
            or entry["id"] != expected_id
            or type(entry["stage"]) is not str
            or not entry["stage"].strip()
            or entry["method"] not in ALLOWED_EL_RPC_METHODS
            or not _is_nonneg_int(entry["status_code"])
            or not _is_sha256(entry["request_sha256"])
            or not _is_sha256(entry["response_sha256"])
        ):
            return False
    if sha256_hex(canonical_json(evidence)) != ev_digest:
        return False

    if cl_context is None:
        if (
            prov["cl_source_schema"] is not None
            or prov["cl_source_sha256"] is not None
            or prov["cl_source_file_sha256"] is not None
            or prov["cl_strictly_linked_to_baseline"] is not None
        ):
            return False
    else:
        if (
            prov["cl_source_schema"] != cl_context["source_schema"]
            or prov["cl_source_sha256"] != cl_context["report_sha256"]
            or type(prov["cl_strictly_linked_to_baseline"]) is not bool
            or prov["cl_strictly_linked_to_baseline"] != cl_context["strictly_linked_to_baseline"]
        ):
            return False

    if prior_el is None:
        if (
            prov["prior_el_watch_schema"] is not None
            or prov["prior_el_watch_sha256"] is not None
            or prov["prior_el_watch_file_sha256"] is not None
        ):
            return False
    else:
        if (
            prov["prior_el_watch_schema"] != EL_BALANCE_WATCH_SCHEMA
            or prov["prior_el_watch_sha256"] != prior_el["report_sha256"]
        ):
            return False

    expected_binding = compute_watch_binding_sha256(
        chain_id=CHAIN_ID,
        baseline_exit_unlocks_sha256=str(prov["baseline_exit_unlocks_sha256"]),
        current_block_number=curr_block,
        current_block_hash=curr_hash,
        cl_source_sha256=prov["cl_source_sha256"],
        prior_el_watch_sha256=prov["prior_el_watch_sha256"],
    )
    return (
        type(prov["watch_binding_sha256"]) is str
        and prov["watch_binding_sha256"] == expected_binding
    )


def _verify_parameters(params: object) -> tuple[int, int, int, int] | None:
    if not isinstance(params, Mapping) or set(params) != _PARAMETERS_KEYS:
        return None
    if (
        not _is_pos_dec_str(params["credit_alert_threshold_wei"])
        or not _is_pos_dec_str(params["deposit_pool_surge_threshold_wei"])
        or not _is_pos_dec_str(params["early_unlock_trigger_threshold_wei"])
        or not _is_nonneg_int(params["cl_approaching_window_s"])
        or type(params["max_live_el_requests"]) is not int
        or params["max_live_el_requests"] != MAX_LIVE_EL_REQUESTS
    ):
        return None
    credit = int(params["credit_alert_threshold_wei"], 10)
    surge = int(params["deposit_pool_surge_threshold_wei"], 10)
    trigger = int(params["early_unlock_trigger_threshold_wei"], 10)
    cl_win = int(params["cl_approaching_window_s"])
    if (
        credit > MAX_THRESHOLD_WEI
        or surge > MAX_THRESHOLD_WEI
        or trigger > MAX_THRESHOLD_WEI
        or credit > trigger
        or cl_win > MAX_CL_APPROACHING_WINDOW_S
    ):
        return None
    return credit, surge, trigger, cl_win


def _verify_el_blocks_and_deltas(
    *,
    baseline_el: object,
    current_el: object,
    prior_el: object,
    el_delta: object,
    capture_mode: str,
) -> tuple[int, int, int | None, int | None, int, int, int | None, int | None] | None:
    if (
        not isinstance(baseline_el, Mapping)
        or set(baseline_el) != _BASELINE_EL_KEYS
        or not isinstance(current_el, Mapping)
        or set(current_el) != _CURRENT_EL_KEYS
        or not isinstance(el_delta, Mapping)
        or set(el_delta) != _EL_DELTA_KEYS
    ):
        return None

    base_blk = baseline_el["block_number"]
    base_hash = baseline_el["block_hash"]
    base_ts = baseline_el["block_timestamp"]
    if (
        not _is_nonneg_int(base_blk)
        or not _is_lower_hash32(base_hash)
        or not _is_pos_int(base_ts)
        or baseline_el["block_utc"] != format_utc_timestamp(base_ts)
        or not _is_nonneg_dec_str(baseline_el["base_fee_wei"])
    ):
        return None
    base_fee = int(baseline_el["base_fee_wei"], 10)

    base_dp_raw = baseline_el["deposit_pool_balance_wei"]
    base_dp_exc_raw = baseline_el["deposit_pool_excess_wei"]
    base_rate_raw = baseline_el["reth_exchange_rate_wad"]
    if base_dp_raw is None:
        if base_dp_exc_raw is not None:
            return None
        base_dp: int | None = None
    else:
        if not _is_nonneg_dec_str(base_dp_raw):
            return None
        base_dp = int(base_dp_raw, 10)
        if base_dp_exc_raw is not None and (
            not _is_nonneg_dec_str(base_dp_exc_raw) or int(base_dp_exc_raw, 10) > base_dp
        ):
            return None

    if base_rate_raw is None:
        base_rate: int | None = None
    else:
        if not _is_pos_dec_str(base_rate_raw):
            return None
        base_rate = int(base_rate_raw, 10)

    curr_blk = current_el["block_number"]
    curr_hash = current_el["block_hash"]
    curr_parent = current_el["parent_hash"]
    curr_ts = current_el["block_timestamp"]
    if (
        not _is_pos_int(curr_blk)
        or not _is_lower_hash32(curr_hash)
        or (curr_parent is not None and not _is_lower_hash32(curr_parent))
        or (capture_mode == CAPTURE_MODE_LIVE_EL_PROBE and curr_parent is None)
        or not _is_pos_int(curr_ts)
        or current_el["block_utc"] != format_utc_timestamp(curr_ts)
        or not _is_nonneg_dec_str(current_el["base_fee_wei"])
        or not _is_nonneg_dec_str(current_el["deposit_pool_balance_wei"])
        or not _is_pos_dec_str(current_el["reth_exchange_rate_wad"])
    ):
        return None
    curr_fee = int(current_el["base_fee_wei"], 10)
    curr_dp = int(current_el["deposit_pool_balance_wei"], 10)
    curr_rate = int(current_el["reth_exchange_rate_wad"], 10)
    curr_exc_raw = current_el["deposit_pool_excess_wei"]
    if curr_exc_raw is not None and (
        not _is_nonneg_dec_str(curr_exc_raw) or int(curr_exc_raw, 10) > curr_dp
    ):
        return None

    if curr_blk < base_blk or curr_ts < base_ts:
        return None
    if curr_blk == base_blk and (
        curr_hash != base_hash
        or curr_ts != base_ts
        or curr_fee != base_fee
        or (base_dp is not None and base_dp != curr_dp)
        or (base_rate is not None and base_rate != curr_rate)
    ):
        return None

    expected_dp_delta = None if base_dp is None else curr_dp - base_dp
    expected_rate_delta = None if base_rate is None else curr_rate - base_rate

    if (
        type(el_delta["block_delta"]) is not int
        or el_delta["block_delta"] != curr_blk - base_blk
        or type(el_delta["elapsed_block_timestamp_s"]) is not int
        or el_delta["elapsed_block_timestamp_s"] != curr_ts - base_ts
        or el_delta["base_fee_delta_wei"] != str(curr_fee - base_fee)
        or el_delta["deposit_pool_delta_wei"]
        != (None if expected_dp_delta is None else str(expected_dp_delta))
        or el_delta["reth_exchange_rate_delta_wad"]
        != (None if expected_rate_delta is None else str(expected_rate_delta))
    ):
        return None

    prior_dp_delta: int | None = None
    prior_blk_num: int | None = None
    if prior_el is None:
        if (
            el_delta["prior_block_delta"] is not None
            or el_delta["prior_elapsed_block_timestamp_s"] is not None
            or el_delta["prior_deposit_pool_delta_wei"] is not None
            or el_delta["prior_reth_exchange_rate_delta_wad"] is not None
        ):
            return None
    else:
        if not isinstance(prior_el, Mapping) or set(prior_el) != _PRIOR_EL_KEYS:
            return None
        p_blk = prior_el["block_number"]
        p_hash = prior_el["block_hash"]
        p_ts = prior_el["block_timestamp"]
        if (
            not _is_sha256(prior_el["report_sha256"])
            or not _is_pos_int(p_blk)
            or not _is_lower_hash32(p_hash)
            or not _is_pos_int(p_ts)
            or prior_el["block_utc"] != format_utc_timestamp(p_ts)
            or not _is_nonneg_dec_str(prior_el["base_fee_wei"])
            or not _is_nonneg_dec_str(prior_el["deposit_pool_balance_wei"])
            or not _is_pos_dec_str(prior_el["reth_exchange_rate_wad"])
            or prior_el["el_watch_verdict"] not in EL_WATCH_VERDICT_SET
        ):
            return None
        p_fee = int(prior_el["base_fee_wei"], 10)
        p_dp = int(prior_el["deposit_pool_balance_wei"], 10)
        p_rate = int(prior_el["reth_exchange_rate_wad"], 10)
        if not (base_blk <= p_blk <= curr_blk) or not (base_ts <= p_ts <= curr_ts):
            return None
        if p_blk == curr_blk and (
            p_hash != curr_hash
            or p_ts != curr_ts
            or p_fee != curr_fee
            or p_dp != curr_dp
            or p_rate != curr_rate
        ):
            return None
        if p_blk == base_blk and (p_hash != base_hash or p_ts != base_ts or p_fee != base_fee):
            return None
        prior_dp_delta = curr_dp - p_dp
        prior_blk_num = p_blk
        if (
            type(el_delta["prior_block_delta"]) is not int
            or el_delta["prior_block_delta"] != curr_blk - p_blk
            or type(el_delta["prior_elapsed_block_timestamp_s"]) is not int
            or el_delta["prior_elapsed_block_timestamp_s"] != curr_ts - p_ts
            or el_delta["prior_deposit_pool_delta_wei"] != str(prior_dp_delta)
            or el_delta["prior_reth_exchange_rate_delta_wad"] != str(curr_rate - p_rate)
        ):
            return None

    return (
        base_blk,
        curr_blk,
        prior_blk_num,
        expected_dp_delta,
        curr_dp,
        curr_rate,
        expected_rate_delta,
        prior_dp_delta,
    )


def _verify_cl_context(cl_context: object) -> bool:
    if cl_context is None:
        return True
    if not isinstance(cl_context, Mapping) or set(cl_context) != _CL_CONTEXT_KEYS:
        return False
    schema = cl_context["source_schema"]
    slot = cl_context["beacon_head_slot"]
    epoch = cl_context["beacon_head_epoch"]
    ts = cl_context["beacon_head_timestamp_s"]
    verdict = cl_context["watcher_status_verdict"]
    if (
        schema not in {CALENDAR_SCHEMA, WATCHER_SCHEMA}
        or not _is_sha256(cl_context["report_sha256"])
        or not _is_nonneg_int(slot)
        or not _is_nonneg_int(epoch)
        or epoch != slot // SLOTS_PER_EPOCH
        or not _is_pos_int(ts)
        or cl_context["beacon_head_utc"] != format_utc_timestamp(ts)
        or cl_context["global_alert_level"] not in ALERT_LEVEL_SET
        or type(cl_context["strictly_linked_to_baseline"]) is not bool
    ):
        return False
    if schema == CALENDAR_SCHEMA:
        return verdict is None
    return type(verdict) is str and verdict in WATCHER_VERDICT_SET


def _verify_megapools(
    megapools: object,
    *,
    credit_threshold: int,
    trigger_threshold: int,
    has_prior: bool,
    has_cl: bool,
    same_block_as_baseline: bool,
    same_block_as_prior: bool,
) -> bool:
    if not isinstance(megapools, list) or len(megapools) > MAX_TRACKED_MEGAPOOLS:
        return False
    seen: set[str] = set()
    prev_key: tuple[int, int, str] | None = None

    for row in megapools:
        if not isinstance(row, Mapping) or set(row) != _MEGAPOOL_ROW_KEYS:
            return False
        addr = row["megapool"]
        node = row["node_address"]
        if (
            not _is_lower_addr(addr)
            or addr in seen
            or (node is not None and not _is_lower_addr(node))
            or row["baseline_watch_status"] not in EXIT_WATCH_STATUSES
            or not _is_nonneg_int(row["baseline_exiting_validator_count"])
            or not _is_nonneg_dec_str(row["baseline_eth_balance_wei"])
            or not _is_nonneg_dec_str(row["current_eth_balance_wei"])
            or not _is_signed_dec_str(row["balance_delta_wei"])
            or type(row["early_credit_detected"]) is not bool
            or type(row["early_distribution_detected"]) is not bool
            or type(row["early_unlock_credit_trigger"]) is not bool
            or type(row["early_pre_window_activity"]) is not bool
        ):
            return False
        seen.add(addr)

        base_bal = int(row["baseline_eth_balance_wei"], 10)
        curr_bal = int(row["current_eth_balance_wei"], 10)
        delta_bal = int(row["balance_delta_wei"], 10)
        if delta_bal != curr_bal - base_bal:
            return False
        if same_block_as_baseline and curr_bal != base_bal:
            return False

        if has_prior:
            if not _is_nonneg_dec_str(row["prior_eth_balance_wei"]) or not _is_signed_dec_str(
                row["prior_balance_delta_wei"]
            ):
                return False
            prior_bal = int(row["prior_eth_balance_wei"], 10)
            prior_delta = int(row["prior_balance_delta_wei"], 10)
            if prior_delta != curr_bal - prior_bal:
                return False
            if same_block_as_prior and curr_bal != prior_bal:
                return False
        else:
            if row["prior_eth_balance_wei"] is not None or (
                row["prior_balance_delta_wei"] is not None
            ):
                return False

        expected_credit = delta_bal >= credit_threshold
        expected_dist = delta_bal <= -credit_threshold
        expected_trigger = delta_bal >= trigger_threshold
        if (
            row["early_credit_detected"] is not expected_credit
            or row["early_distribution_detected"] is not expected_dist
            or row["early_unlock_credit_trigger"] is not expected_trigger
        ):
            return False

        cl_lc = row["cl_lifecycle_state"]
        cl_ts = row["cl_earliest_unlock_utc_timestamp_s"]
        cl_utc = row["cl_earliest_unlock_utc"]
        cl_secs = row["cl_seconds_until_unlock"]
        cl_exp = row["cl_expected_unlock_eth_wei"]
        cl_al = row["cl_alert_level"]

        if not has_cl and cl_lc is not None:
            return False
        if cl_lc is None:
            if any(x is not None for x in (cl_ts, cl_utc, cl_secs, cl_exp, cl_al)):
                return False
        else:
            if (
                cl_lc not in LIFECYCLE_STATE_SET
                or cl_al not in ALERT_LEVEL_SET
                or not _is_nonneg_dec_str(cl_exp)
                or (cl_secs is not None and not _is_nonneg_int(cl_secs))
            ):
                return False
            if cl_ts is None:
                if cl_utc is not None:
                    return False
            else:
                if not _is_pos_int(cl_ts) or cl_utc != format_utc_timestamp(cl_ts):
                    return False

        expected_pre = (expected_credit or expected_dist) and cl_secs is not None and cl_secs > 0
        if row["early_pre_window_activity"] is not expected_pre:
            return False

        sort_key = megapool_el_watch_sort_key(row)
        if prev_key is not None and sort_key <= prev_key:
            return False
        prev_key = sort_key

    return True


def _verify_burnable_collateral_audit(
    audit: object,
    *,
    curr_dp_wei: int,
    curr_dp_excess_raw: object,
    expected_surge: bool,
    surge_thresh: int,
) -> str | None:
    """Verify ``burnable_collateral_audit`` fail-closed; return resolved deposit pool address."""
    if not isinstance(audit, Mapping) or set(audit) != _BURNABLE_COLLATERAL_AUDIT_KEYS:
        return None
    if (
        audit["rocket_storage_address"] != ROCKET_STORAGE_ADDRESS
        or audit["rocket_deposit_pool_key_bytes32"] != ROCKET_DEPOSIT_POOL_KEY_HEX
        or not _is_lower_addr(audit["resolved_deposit_pool_address"])
        or audit["legacy_deposit_pool_address"] != ROCKET_DEPOSIT_POOL_ADDRESS
        or type(audit["deposit_pool_upgraded_from_legacy"]) is not bool
        or audit["reth_token_address"] != RETH_TOKEN_ADDRESS
        or not _is_nonneg_dec_str(audit["deposit_pool_balance_wei"])
        or not _is_nonneg_dec_str(audit["deposit_pool_excess_balance_wei"])
        or not _is_opt_nonneg_dec_str(audit["deposit_pool_node_balance_wei"])
        or not _is_nonneg_dec_str(audit["queue_locked_deposit_pool_wei"])
        or not _is_nonneg_dec_str(audit["reth_contract_eth_balance_wei"])
        or not _is_nonneg_dec_str(audit["reth_total_collateral_wei"])
        or not _is_nonneg_dec_str(audit["immediately_burnable_eth_wei"])
        or audit["conservation_verified"] is not True
        or not _is_opt_nonneg_dec_str(audit["legacy_deposit_pool_excess_balance_wei"])
        or not _is_opt_nonneg_dec_str(audit["legacy_excess_phantom_wei"])
        or type(audit["legacy_stale_address_phantom_detected"]) is not bool
        or type(audit["deposit_pool_surge_is_queue_locked"]) is not bool
        or type(audit["immediate_burnable_surge_detected"]) is not bool
    ):
        return None

    resolved_dp = str(audit["resolved_deposit_pool_address"])
    upgraded = resolved_dp != ROCKET_DEPOSIT_POOL_ADDRESS
    if audit["deposit_pool_upgraded_from_legacy"] is not upgraded:
        return None

    dp_bal = int(audit["deposit_pool_balance_wei"], 10)
    dp_excess = int(audit["deposit_pool_excess_balance_wei"], 10)
    queue_locked = int(audit["queue_locked_deposit_pool_wei"], 10)
    reth_eth = int(audit["reth_contract_eth_balance_wei"], 10)
    total_coll = int(audit["reth_total_collateral_wei"], 10)
    imm_burn = int(audit["immediately_burnable_eth_wei"], 10)
    if any(
        val > UINT256_MAX
        for val in (dp_bal, dp_excess, queue_locked, reth_eth, total_coll, imm_burn)
    ):
        return None

    if audit["deposit_pool_node_balance_wei"] is not None and (
        int(audit["deposit_pool_node_balance_wei"], 10) > UINT256_MAX
    ):
        return None

    if dp_bal != curr_dp_wei:
        return None
    if curr_dp_excess_raw != audit["deposit_pool_excess_balance_wei"]:
        return None
    if dp_excess > dp_bal:
        return None
    if queue_locked != dp_bal - dp_excess:
        return None
    if total_coll != reth_eth + dp_excess:
        return None
    if imm_burn != total_coll:
        return None

    raw_legacy_excess = audit["legacy_deposit_pool_excess_balance_wei"]
    raw_legacy_phantom = audit["legacy_excess_phantom_wei"]
    if raw_legacy_excess is None:
        if raw_legacy_phantom is not None:
            return None
        if audit["legacy_stale_address_phantom_detected"] is not False:
            return None
    else:
        if raw_legacy_phantom is None:
            return None
        legacy_excess = int(raw_legacy_excess, 10)
        legacy_phantom = int(raw_legacy_phantom, 10)
        if legacy_excess > UINT256_MAX or legacy_phantom > UINT256_MAX:
            return None
        if not upgraded and legacy_excess != dp_excess:
            return None
        expected_phantom = max(0, legacy_excess - dp_excess)
        if legacy_phantom != expected_phantom:
            return None
        expected_stale_phantom = upgraded and expected_phantom > 0
        if audit["legacy_stale_address_phantom_detected"] is not expected_stale_phantom:
            return None

    expected_queue_locked_surge = (
        expected_surge is True and imm_burn < surge_thresh and queue_locked > 0
    )
    expected_imm_surge = imm_burn >= surge_thresh
    if (
        audit["deposit_pool_surge_is_queue_locked"] is not expected_queue_locked_surge
        or audit["immediate_burnable_surge_detected"] is not expected_imm_surge
    ):
        return None

    return resolved_dp


def verify_saturn_el_balance_watch_report(report: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-saturn-el-balance-watch.v1`` reports."""
    if not isinstance(report, Mapping) or _contains_float(report):
        return False
    if _has_unlocked_nested_authority(report):
        return False
    report_keys = set(report)
    if report_keys not in (_REPORT_KEYS, _REPORT_KEYS_WITH_BURNABLE_AUDIT):
        return False
    has_burnable_audit = "burnable_collateral_audit" in report
    if report["schema"] != EL_BALANCE_WATCH_SCHEMA:
        return False
    if type(report["disclaimer"]) is not str or not report["disclaimer"].strip():
        return False
    if (
        type(report["rpc_cost_usd_micros"]) is not int
        or report["rpc_cost_usd_micros"] != 0
        or report["shadow_only"] is not True
        or report["observation_only"] is not True
        or report["execution_eligible"] is not False
        or report["release_permitted"] is not False
        or report["promotion_evaluated"] is not False
        or report["counts_toward_direct_5bps_gate"] is not False
    ):
        return False

    report_sha = report["report_sha256"]
    if not _is_sha256(report_sha):
        return False
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != report_sha:
        return False

    params_res = _verify_parameters(report["parameters"])
    if params_res is None:
        return False
    credit_thresh, surge_thresh, trigger_thresh, cl_window_s = params_res

    prov = report["provenance"]
    if not isinstance(prov, Mapping) or "capture_mode" not in prov:
        return False
    capture_mode = prov["capture_mode"]
    if type(capture_mode) is not str or capture_mode not in CAPTURE_MODES:
        return False

    cl_context = report["cl_context"]
    if not _verify_cl_context(cl_context):
        return False

    el_res = _verify_el_blocks_and_deltas(
        baseline_el=report["baseline_el"],
        current_el=report["current_el"],
        prior_el=report["prior_el"],
        el_delta=report["el_delta"],
        capture_mode=capture_mode,
    )
    if el_res is None:
        return False
    (
        base_blk,
        curr_blk,
        prior_blk,
        dp_delta_wei,
        curr_dp_wei,
        curr_rate_wad,
        rate_delta_wad,
        prior_dp_delta_wei,
    ) = el_res

    curr_hash = str(report["current_el"]["block_hash"])
    prior_el = report["prior_el"]

    megapools = report["megapools"]
    if not _verify_megapools(
        megapools,
        credit_threshold=credit_thresh,
        trigger_threshold=trigger_thresh,
        has_prior=(prior_el is not None),
        has_cl=(cl_context is not None),
        same_block_as_baseline=(curr_blk == base_blk),
        same_block_as_prior=(prior_blk is not None and curr_blk == prior_blk),
    ):
        return False

    summary = report["summary"]
    if not isinstance(summary, Mapping) or set(summary) != _SUMMARY_KEYS:
        return False

    total_base = sum(int(r["baseline_eth_balance_wei"], 10) for r in megapools)
    total_curr = sum(int(r["current_eth_balance_wei"], 10) for r in megapools)
    total_delta = total_curr - total_base
    total_prior_delta: int | None = (
        None if prior_el is None else sum(int(r["prior_balance_delta_wei"], 10) for r in megapools)
    )
    credited_cnt = sum(1 for r in megapools if r["early_credit_detected"])
    distributed_cnt = sum(1 for r in megapools if r["early_distribution_detected"])
    trigger_cnt = sum(1 for r in megapools if r["early_unlock_credit_trigger"])
    pre_window_cnt = sum(1 for r in megapools if r["early_pre_window_activity"])

    cl_approaching = compute_cl_window_approaching_or_crossed(
        megapools,
        cl_approaching_window_s=cl_window_s,
    )
    expected_verdict, expected_surge = determine_el_watch_verdict(
        deposit_pool_balance_wei=curr_dp_wei,
        deposit_pool_delta_wei=dp_delta_wei,
        deposit_pool_surge_threshold_wei=surge_thresh,
        early_unlock_trigger_threshold_wei=trigger_thresh,
        credited_megapool_count=credited_cnt,
        distributed_megapool_count=distributed_cnt,
        early_unlock_credit_trigger_count=trigger_cnt,
        cl_window_approaching_or_crossed=cl_approaching,
    )
    expected_material = expected_verdict != VERDICT_QUIET_LOCKED

    expected_dp_addr = ROCKET_DEPOSIT_POOL_ADDRESS
    if has_burnable_audit:
        verified_dp_addr = _verify_burnable_collateral_audit(
            report["burnable_collateral_audit"],
            curr_dp_wei=curr_dp_wei,
            curr_dp_excess_raw=report["current_el"]["deposit_pool_excess_wei"],
            expected_surge=expected_surge,
            surge_thresh=surge_thresh,
        )
        if verified_dp_addr is None:
            return False
        expected_dp_addr = verified_dp_addr

    if not _verify_provenance(
        prov,
        curr_block=curr_blk,
        curr_hash=curr_hash,
        cl_context=cl_context,
        prior_el=prior_el,
        expected_deposit_pool_address=expected_dp_addr,
        min_live_requests=(
            LIVE_EL_ROCKET_STORAGE_EXPECTED_REQUESTS if has_burnable_audit else MIN_LIVE_EL_REQUESTS
        ),
    ):
        return False

    earliest_cl = next(
        (r for r in megapools if r["cl_earliest_unlock_utc_timestamp_s"] is not None),
        None,
    )

    return not (
        report["el_watch_verdict"] != expected_verdict
        or report["material_activity_detected"] is not expected_material
        or summary["el_watch_verdict"] != expected_verdict
        or summary["material_activity_detected"] is not expected_material
        or type(summary["tracked_megapool_count"]) is not int
        or summary["tracked_megapool_count"] != len(megapools)
        or summary["total_baseline_megapool_balance_wei"] != str(total_base)
        or summary["total_current_megapool_balance_wei"] != str(total_curr)
        or summary["total_megapool_balance_delta_wei"] != str(total_delta)
        or summary["total_prior_megapool_balance_delta_wei"]
        != (None if total_prior_delta is None else str(total_prior_delta))
        or type(summary["credited_megapool_count"]) is not int
        or summary["credited_megapool_count"] != credited_cnt
        or type(summary["distributed_megapool_count"]) is not int
        or summary["distributed_megapool_count"] != distributed_cnt
        or type(summary["early_unlock_credit_trigger_count"]) is not int
        or summary["early_unlock_credit_trigger_count"] != trigger_cnt
        or type(summary["early_pre_window_activity_count"]) is not int
        or summary["early_pre_window_activity_count"] != pre_window_cnt
        or summary["deposit_pool_balance_wei"] != str(curr_dp_wei)
        or summary["deposit_pool_delta_wei"]
        != (None if dp_delta_wei is None else str(dp_delta_wei))
        or summary["prior_deposit_pool_delta_wei"]
        != (None if prior_dp_delta_wei is None else str(prior_dp_delta_wei))
        or summary["deposit_pool_surge_detected"] is not expected_surge
        or summary["reth_exchange_rate_wad"] != str(curr_rate_wad)
        or summary["reth_exchange_rate_delta_wad"]
        != (None if rate_delta_wad is None else str(rate_delta_wad))
        or summary["cl_joined"] is not (cl_context is not None)
        or summary["cl_window_approaching_or_crossed"] is not cl_approaching
        or summary["earliest_cl_megapool"]
        != (None if earliest_cl is None else earliest_cl["megapool"])
        or summary["earliest_cl_unlock_utc_timestamp_s"]
        != (None if earliest_cl is None else earliest_cl["cl_earliest_unlock_utc_timestamp_s"])
        or summary["earliest_cl_unlock_utc"]
        != (None if earliest_cl is None else earliest_cl["cl_earliest_unlock_utc"])
        or summary["earliest_cl_seconds_until_unlock"]
        != (None if earliest_cl is None else earliest_cl["cl_seconds_until_unlock"])
    )


# ---------------------------------------------------------------------------
# Zero-float Markdown renderer
# ---------------------------------------------------------------------------


def _fmt_wei_eth(wei: int) -> str:
    sign = "-" if wei < 0 else ""
    mag = abs(wei)
    whole = mag // WAD
    frac = (mag % WAD) // 10**12
    return f"{sign}{whole:,}.{frac:06d} ETH"


def _fmt_signed_wei_eth(wei: int) -> str:
    if wei == 0:
        return "0.000000 ETH"
    sign = "+" if wei > 0 else "-"
    mag = abs(wei)
    whole = mag // WAD
    frac = (mag % WAD) // 10**12
    return f"{sign}{whole:,}.{frac:06d} ETH"


def _fmt_wad_rate(wad: int) -> str:
    sign = "-" if wad < 0 else ""
    mag = abs(wad)
    whole = mag // WAD
    frac = (mag % WAD) // 10**12
    return f"{sign}{whole:,}.{frac:06d} ETH per rETH"


def _fmt_signed_wad_rate(wad: int) -> str:
    if wad == 0:
        return "0.000000"
    sign = "+" if wad > 0 else "-"
    mag = abs(wad)
    whole = mag // WAD
    frac = (mag % WAD) // 10**12
    return f"{sign}{whole:,}.{frac:06d}"


def _fmt_wei_gwei(wei: int) -> str:
    sign = "-" if wei < 0 else ""
    mag = abs(wei)
    whole = mag // 10**9
    frac = (mag % 10**9) // 10**6
    return f"{sign}{whole:,}.{frac:03d} Gwei"


def _fmt_duration_seconds(seconds: int | None) -> str:
    if seconds is None:
        return "N/A"
    if seconds == 0:
        return "0s"
    sign = "-" if seconds < 0 else ""
    rem = abs(seconds)
    days, rem = divmod(rem, SECONDS_24H)
    hours, rem = divmod(rem, 3_600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    if minutes or hours or days:
        parts.append(f"{minutes}m")
    if not days and (secs or not parts):
        parts.append(f"{secs}s")
    return sign + " ".join(parts)


def render_saturn_el_balance_watch_markdown(report: Mapping[str, Any]) -> str:
    """Render a deterministic, zero-float Markdown report for a verified EL watch artifact."""
    if not verify_saturn_el_balance_watch_report(report):
        raise ValueError(f"cannot render unverified {EL_BALANCE_WATCH_SCHEMA} report")

    prov = report["provenance"]
    params = report["parameters"]
    base_el = report["baseline_el"]
    curr_el = report["current_el"]
    prior_el = report["prior_el"]
    cl_ctx = report["cl_context"]
    delta = report["el_delta"]
    summary = report["summary"]
    megapools = report["megapools"]

    base_dp_fmt = (
        "N/A"
        if base_el["deposit_pool_balance_wei"] is None
        else _fmt_wei_eth(int(base_el["deposit_pool_balance_wei"], 10))
    )
    dp_delta_fmt = (
        "N/A"
        if delta["deposit_pool_delta_wei"] is None
        else _fmt_signed_wei_eth(int(delta["deposit_pool_delta_wei"], 10))
    )
    base_rate_fmt = (
        "N/A"
        if base_el["reth_exchange_rate_wad"] is None
        else _fmt_wad_rate(int(base_el["reth_exchange_rate_wad"], 10))
    )
    rate_delta_fmt = (
        "N/A"
        if delta["reth_exchange_rate_delta_wad"] is None
        else _fmt_signed_wad_rate(int(delta["reth_exchange_rate_delta_wad"], 10))
    )

    lines: list[str] = [
        "# Saturn-1 Execution-Layer Megapool Balance & DepositPool Surge Joint Watcher",
        "",
        f"> **Disclaimer**: {report['disclaimer']}",
        "",
        "## Joint Verdict & Authority Boundary",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Schema | `{report['schema']}` |",
        f"| Report SHA-256 | `{report['report_sha256']}` |",
        f"| Watch Binding SHA-256 | `{prov['watch_binding_sha256']}` |",
        f"| Capture Mode | `{prov['capture_mode']}` |",
        (
            f"| EL Requests Used / RPC Cost | `{prov['el_requests_used']}` / "
            f"`{report['rpc_cost_usd_micros']} USD micros` |"
        ),
        f"| EL Watch Verdict | **`{report['el_watch_verdict']}`** |",
        f"| Material Activity Detected | `{report['material_activity_detected']}` |",
        f"| DepositPool Surge Detected | `{summary['deposit_pool_surge_detected']}` |",
        (
            f"| CL Joined / Approaching Window | `{summary['cl_joined']}` / "
            f"`{summary['cl_window_approaching_or_crossed']}` |"
        ),
        (
            f"| Thresholds (Credit / Trigger / Surge) | "
            f"`{_fmt_wei_eth(int(params['credit_alert_threshold_wei'], 10))}` / "
            f"`{_fmt_wei_eth(int(params['early_unlock_trigger_threshold_wei'], 10))}` / "
            f"`{_fmt_wei_eth(int(params['deposit_pool_surge_threshold_wei'], 10))}` |"
        ),
        (
            f"| Authority Flags | `shadow_only={report['shadow_only']}`, "
            f"`observation_only={report['observation_only']}`, "
            f"`execution_eligible={report['execution_eligible']}`, "
            f"`release_permitted={report['release_permitted']}`, "
            f"`promotion_evaluated={report['promotion_evaluated']}`, "
            f"`counts_toward_direct_5bps_gate={report['counts_toward_direct_5bps_gate']}` |"
        ),
        "",
        "## Execution-Layer Progression & DepositPool State",
        "",
        "| Metric | Baseline | Current | Delta |",
        "| --- | ---: | ---: | ---: |",
        (
            f"| Block Number | `{base_el['block_number']:,}` | "
            f"`{curr_el['block_number']:,}` | `+{delta['block_delta']:,}` |"
        ),
        (
            f"| Block UTC | `{base_el['block_utc']}` | `{curr_el['block_utc']}` | "
            f"`{_fmt_duration_seconds(delta['elapsed_block_timestamp_s'])}` |"
        ),
        (
            f"| Base Fee | `{_fmt_wei_gwei(int(base_el['base_fee_wei'], 10))}` | "
            f"`{_fmt_wei_gwei(int(curr_el['base_fee_wei'], 10))}` | "
            f"`{_fmt_wei_gwei(int(delta['base_fee_delta_wei'], 10))}` |"
        ),
        (
            f"| RocketDepositPool Balance | `{base_dp_fmt}` | "
            f"`{_fmt_wei_eth(int(curr_el['deposit_pool_balance_wei'], 10))}` | "
            f"`{dp_delta_fmt}` |"
        ),
        (
            f"| rETH Exchange Rate | `{base_rate_fmt}` | "
            f"`{_fmt_wad_rate(int(curr_el['reth_exchange_rate_wad'], 10))}` | "
            f"`{rate_delta_fmt}` |"
        ),
        (
            f"| Total Tracked Megapool ETH | "
            f"`{_fmt_wei_eth(int(summary['total_baseline_megapool_balance_wei'], 10))}` | "
            f"`{_fmt_wei_eth(int(summary['total_current_megapool_balance_wei'], 10))}` | "
            f"`{_fmt_signed_wei_eth(int(summary['total_megapool_balance_delta_wei'], 10))}` |"
        ),
        "",
    ]

    if "burnable_collateral_audit" in report:
        audit = report["burnable_collateral_audit"]
        node_bal_fmt = (
            "N/A"
            if audit["deposit_pool_node_balance_wei"] is None
            else (
                f"{_fmt_wei_eth(int(audit['deposit_pool_node_balance_wei'], 10))} "
                f"(`{audit['deposit_pool_node_balance_wei']}` wei)"
            )
        )
        legacy_exc_fmt = (
            "N/A"
            if audit["legacy_deposit_pool_excess_balance_wei"] is None
            else (
                f"{_fmt_wei_eth(int(audit['legacy_deposit_pool_excess_balance_wei'], 10))} "
                f"(`{audit['legacy_deposit_pool_excess_balance_wei']}` wei)"
            )
        )
        legacy_phantom_fmt = (
            "N/A"
            if audit["legacy_excess_phantom_wei"] is None
            else (
                f"{_fmt_wei_eth(int(audit['legacy_excess_phantom_wei'], 10))} "
                f"(`{audit['legacy_excess_phantom_wei']}` wei)"
            )
        )
        lines.extend(
            [
                "## Burnable Collateral & Queue-Lock Audit",
                "",
                "| Field | Value |",
                "| --- | --- |",
                f"| RocketStorage | `{audit['rocket_storage_address']}` |",
                f"| RocketStorage DepositPool Key | `{audit['rocket_deposit_pool_key_bytes32']}` |",
                (
                    f"| Resolved RocketDepositPool | `{audit['resolved_deposit_pool_address']}` "
                    f"(upgraded from legacy `{audit['deposit_pool_upgraded_from_legacy']}`) |"
                ),
                f"| Legacy RocketDepositPool | `{audit['legacy_deposit_pool_address']}` |",
                (
                    f"| DepositPool getBalance() | "
                    f"`{_fmt_wei_eth(int(audit['deposit_pool_balance_wei'], 10))}` "
                    f"(`{audit['deposit_pool_balance_wei']}` wei) |"
                ),
                f"| DepositPool getNodeBalance() | {node_bal_fmt} |",
                (
                    f"| DepositPool getExcessBalance() | "
                    f"`{_fmt_wei_eth(int(audit['deposit_pool_excess_balance_wei'], 10))}` "
                    f"(`{audit['deposit_pool_excess_balance_wei']}` wei) |"
                ),
                (
                    f"| Queue-Locked DepositPool ETH | "
                    f"`{_fmt_wei_eth(int(audit['queue_locked_deposit_pool_wei'], 10))}` "
                    f"(`{audit['queue_locked_deposit_pool_wei']}` wei) |"
                ),
                (
                    f"| RocketTokenRETH Direct ETH Balance | "
                    f"`{_fmt_wei_eth(int(audit['reth_contract_eth_balance_wei'], 10))}` "
                    f"(`{audit['reth_contract_eth_balance_wei']}` wei) |"
                ),
                (
                    f"| RocketTokenRETH getTotalCollateral() (Immediately Burnable) | "
                    f"`{_fmt_wei_eth(int(audit['immediately_burnable_eth_wei'], 10))}` "
                    f"(`{audit['immediately_burnable_eth_wei']}` wei, conservation "
                    f"`{audit['conservation_verified']}`) |"
                ),
                (
                    f"| Legacy DepositPool getExcessBalance() | {legacy_exc_fmt} "
                    f"(phantom {legacy_phantom_fmt}) |"
                ),
                (
                    f"| Legacy Stale-Address Phantom Detected | "
                    f"**`{audit['legacy_stale_address_phantom_detected']}`** |"
                ),
                (
                    f"| DepositPool Surge Is Queue-Locked | "
                    f"**`{audit['deposit_pool_surge_is_queue_locked']}`** |"
                ),
                (
                    f"| Immediate Burnable Surge Detected | "
                    f"**`{audit['immediate_burnable_surge_detected']}`** |"
                ),
                "",
            ]
        )

    if prior_el is not None:
        prior_mp_delta_fmt = _fmt_signed_wei_eth(
            int(summary["total_prior_megapool_balance_delta_wei"], 10)
        )
        lines.extend(
            [
                "## Prior EL Watch Multi-Tick Delta",
                "",
                "| Metric | Prior Tick | Current Tick | Tick Delta |",
                "| --- | ---: | ---: | ---: |",
                (
                    f"| Block Number | `{prior_el['block_number']:,}` | "
                    f"`{curr_el['block_number']:,}` | `+{delta['prior_block_delta']:,}` |"
                ),
                (
                    f"| DepositPool Balance | "
                    f"`{_fmt_wei_eth(int(prior_el['deposit_pool_balance_wei'], 10))}` | "
                    f"`{_fmt_wei_eth(int(curr_el['deposit_pool_balance_wei'], 10))}` | "
                    f"`{_fmt_signed_wei_eth(int(delta['prior_deposit_pool_delta_wei'], 10))}` |"
                ),
                (
                    f"| Prior Verdict | `{prior_el['el_watch_verdict']}` | "
                    f"`{report['el_watch_verdict']}` | `{prior_mp_delta_fmt}` |"
                ),
                "",
            ]
        )

    if cl_ctx is not None:
        lines.extend(
            [
                "## Consensus-Layer Joint Context",
                "",
                "| Field | Value |",
                "| --- | --- |",
                f"| CL Source Schema | `{cl_ctx['source_schema']}` |",
                (
                    f"| Beacon Head Slot / Epoch | `{cl_ctx['beacon_head_slot']:,}` / "
                    f"`{cl_ctx['beacon_head_epoch']:,}` |"
                ),
                f"| Beacon Head UTC | `{cl_ctx['beacon_head_utc']}` |",
                f"| Global Alert Level | `{cl_ctx['global_alert_level']}` |",
                f"| Strictly Linked to Baseline | `{cl_ctx['strictly_linked_to_baseline']}` |",
                (
                    f"| Earliest CL Unlock | `{summary['earliest_cl_megapool'] or 'N/A'}` at "
                    f"`{summary['earliest_cl_unlock_utc'] or 'N/A'}` "
                    f"(`{_fmt_duration_seconds(summary['earliest_cl_seconds_until_unlock'])}`) |"
                ),
                "",
            ]
        )

    lines.extend(["## Tracked Saturn-1 Megapool EL Balances & CL Countdown", ""])
    if megapools:
        lines.extend(
            [
                (
                    "| Megapool | Baseline ETH | Current ETH | Delta vs Base | "
                    "Credit / Dist | CL State | CL Countdown | CL Earliest UTC | Pre-Window |"
                ),
                "| --- | ---: | ---: | ---: | --- | --- | ---: | --- | --- |",
            ]
        )
        lines.extend(
            f"| `{row['megapool']}` | "
            f"`{_fmt_wei_eth(int(row['baseline_eth_balance_wei'], 10))}` | "
            f"`{_fmt_wei_eth(int(row['current_eth_balance_wei'], 10))}` | "
            f"`{_fmt_signed_wei_eth(int(row['balance_delta_wei'], 10))}` | "
            f"`{row['early_credit_detected']}` / `{row['early_distribution_detected']}` | "
            f"`{row['cl_lifecycle_state'] or 'N/A'}` | "
            f"`{_fmt_duration_seconds(row['cl_seconds_until_unlock'])}` | "
            f"`{row['cl_earliest_unlock_utc'] or 'N/A'}` | "
            f"`{row['early_pre_window_activity']}` |"
            for row in megapools
        )
    else:
        lines.append("_No tracked Saturn-1 Megapools in baseline._")

    lines.append("")
    return "\n".join(lines)


__all__ = [
    "ALLOWED_EL_RPC_METHODS",
    "CAPTURE_MODES",
    "CAPTURE_MODE_LIVE_EL_PROBE",
    "CAPTURE_MODE_OFFLINE_SNAPSHOT",
    "CHAIN_ID",
    "CL_APPROACHING_OR_CROSSED_STATES",
    "DEFAULT_CL_APPROACHING_WINDOW_S",
    "DEFAULT_CREDIT_ALERT_THRESHOLD_WEI",
    "DEFAULT_DEPOSIT_POOL_SURGE_THRESHOLD_WEI",
    "DEFAULT_EARLY_UNLOCK_TRIGGER_THRESHOLD_WEI",
    "DISCLAIMER",
    "EL_BALANCE_WATCH_SCHEMA",
    "EL_WATCH_VERDICTS_LOW_TO_HIGH",
    "EL_WATCH_VERDICT_SET",
    "LIVE_EL_EXPECTED_REQUESTS",
    "LIVE_EL_ROCKET_STORAGE_EXPECTED_REQUESTS",
    "MAX_CL_APPROACHING_WINDOW_S",
    "MAX_LIVE_EL_REQUESTS",
    "MAX_THRESHOLD_WEI",
    "MIN_LIVE_EL_REQUESTS",
    "MULTICALL3_ADDRESS",
    "RETH_TOKEN_ADDRESS",
    "ROCKET_DEPOSIT_POOL_ADDRESS",
    "ROCKET_DEPOSIT_POOL_KEY_BYTES32",
    "ROCKET_DEPOSIT_POOL_KEY_HEX",
    "ROCKET_STORAGE_ADDRESS",
    "SEL_AGGREGATE3",
    "SEL_GET_ADDRESS",
    "SEL_GET_BALANCE",
    "SEL_GET_BLOCK_NUMBER",
    "SEL_GET_CHAIN_ID",
    "SEL_GET_ETH_BALANCE",
    "SEL_GET_EXCESS_BALANCE",
    "SEL_GET_EXCHANGE_RATE",
    "SEL_GET_LAST_BLOCK_HASH",
    "SEL_GET_NODE_BALANCE",
    "SEL_GET_TOTAL_COLLATERAL",
    "VERDICT_DEPOSIT_POOL_SURGE_OBSERVED",
    "VERDICT_EARLY_UNLOCK_SHADOW_TRIGGER",
    "VERDICT_MEGAPOOL_BALANCE_CREDITED",
    "VERDICT_MEGAPOOL_BALANCE_DISTRIBUTED",
    "VERDICT_QUIET_LOCKED",
    "ElMulticallDecodeError",
    "StrictJsonError",
    "build_burnable_collateral_audit",
    "build_el_watch_multicall3_calls",
    "build_el_watch_multicall3_with_burnable_collateral_calls",
    "build_saturn_el_balance_watch_report",
    "compute_cl_window_approaching_or_crossed",
    "compute_watch_binding_sha256",
    "decode_address_word",
    "decode_aggregate3_return",
    "decode_el_watch_multicall3_results",
    "decode_live_el_watch_multicall3_with_burnable_collateral",
    "decode_rocket_storage_get_address_return",
    "determine_el_watch_verdict",
    "encode_aggregate3_calldata",
    "encode_get_eth_balance_calldata",
    "encode_live_el_watch_multicall3_with_burnable_collateral",
    "encode_rocket_storage_get_address_calldata",
    "megapool_el_watch_sort_key",
    "render_saturn_el_balance_watch_markdown",
    "seal_saturn_el_balance_watch_report",
    "strict_json_loads",
    "verify_saturn_el_balance_watch_report",
]
