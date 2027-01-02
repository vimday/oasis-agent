"""Zero-float Rocket Pool Saturn-1 Megapool Exit-Settlement & Collateral-Buffer Forecaster.

Pure-integer, read-only, zero-cost (``USD 0``) forecaster grounded in verified Rocket Pool
v1.4/v1.4.1 Solidity source (``RocketMegapoolDelegate``, ``RocketTokenRETH``,
``RocketDepositPool``, ``RocketMinipoolQueue``, ``RocketDAOProtocolSettingsNetwork``,
``RocketDAOProtocolSettingsMegapool``, ``RocketDAOProtocolSettingsDeposit``, and
``RocketStorage``).

Core capabilities:
1. Canonical 2-batch ``Multicall3.aggregate3`` encoding/decoding for the 3-RPC ``USD 0`` live
   Mainnet capture (``eth_getBlockByNumber`` + Batch 1 resolving ``RocketStorage`` contracts,
   ``deposit.pool.requested.total``, ``RocketTokenRETH`` supply/rate/collateral, and per-Megapool
   state + Batch 2 querying all dynamically resolved Saturn-1 contracts and
   ``rETH.getEthValue(totalSupply)`` at the exact same pinned block and parent hash).
2. ABI version classification: ``v1.4_6arg`` when ``rocketMegapoolManager`` and
   ``beaconStateVerifier`` match the pinned Saturn-1 v1.4 Mainnet addresses, otherwise
   ``upgraded_check_v141_gloas_abi``.
3. Exact pure-integer Solidity collateral-buffer & queue conservation identities:
   - ``target_collateral_eth_wei = (reth_total_supply_eth_value_wei * target_collateral_rate_wad)
     // 10**18``
   - ``collateral_shortfall_eth_wei = max(0, target_collateral_eth_wei -
     reth_contract_eth_balance_wei)``
   - Fail-closed 0-wei ``rETH`` collateral conservation:
     ``reth_total_collateral_wei == reth_contract_eth_balance_wei +
     deposit_pool_excess_balance_wei``
   - Fail-closed 0-wei ``DepositPool`` excess identity:
     ``deposit_pool_excess_balance_wei == max(0, deposit_pool_balance_wei -
     (minipool_queue_effective_capacity_wei + requested_total_wei))``
4. Exact Saturn-1 ``RocketMegapoolDelegate._calculateCapitalDispersal`` +
   ``_notifyFinalBalance`` pure-integer helper honoring 4 ETH reduced bond, 32 ETH validator
   deposit principal, slashing shortfall hitting ``node_share`` before ``to_user``, pre-existing
   ``debt`` repayment from ``node_share`` to ``to_user``, and sequential multi-exit state updates.
5. Per-Megapool & aggregate burnable-collateral retention vs DepositPool sweep forecasting,
   DepositPool queue-bypass classification, single-exit routing regime band classification
   (``dual_deep_sequential_2tx_zone`` >= 24 ETH, ``ekubo_direct_zone`` >= 1 ETH, else
   ``below_min_profitable``), and optional Consensus-Layer unlock countdown join from verified
   ``oasis.reth-saturn-joint-watch.v1`` or ``oasis.reth-saturn-unlock-calendar.v1`` artifacts.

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
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlsplit

from eth_hash.auto import keccak

from oasis_agent.fastpath.reth_saturn_el_balance_watch import (
    ROCKET_STORAGE_ADDRESS,
    ElMulticallDecodeError,
    decode_address_word,
    decode_aggregate3_return,
    encode_aggregate3_calldata,
    encode_get_eth_balance_calldata,
)
from oasis_agent.fastpath.reth_saturn_joint_watch import (
    JOINT_WATCH_SCHEMA,
    verify_saturn_joint_watch_report,
)
from oasis_agent.fastpath.reth_saturn_unlock_calendar import (
    ALERT_LEVEL_SET,
    CALENDAR_SCHEMA,
    CHAIN_ID,
    LIFECYCLE_STATE_SET,
    MAX_TRACKED_MEGAPOOLS,
    MAX_VALIDATORS_PER_MEGAPOOL,
    MULTICALL3_ADDRESS,
    NONE_SECONDS_SORT_SENTINEL,
    RETH_TOKEN_ADDRESS,
    SECONDS_PER_SLOT,
    SLOTS_PER_EPOCH,
    WAD,
    ZERO_ADDRESS,
    ZERO_HASH32,
    StrictJsonError,
    format_utc_timestamp,
    strict_json_loads,
    verify_saturn_unlock_calendar_report,
)
from oasis_agent.models.common import canonical_json, sha256_hex

EXIT_SETTLEMENT_FORECAST_SCHEMA: Final[str] = "oasis.reth-saturn-exit-settlement-forecast.v1"

DISCLAIMER: Final[str] = (
    "Observation and shadow exit-settlement forecast artifact only. Non-executable: zero signing, "
    "zero broadcasts, zero paid RPC (rpc_cost_usd_micros: 0), and strictly excluded from the "
    "direct-pool 5 bps release gate."
)

# Pinned Ethereum Mainnet Rocket Pool Saturn-1 v1.4 contract addresses (lowercase).
V14_ROCKET_MEGAPOOL_MANAGER_ADDRESS: Final[str] = "0xf2ccd522ba5ffeda28fe0389963845d61f342034"
V14_BEACON_STATE_VERIFIER_ADDRESS: Final[str] = "0xe9a114c50f26001443b91079ab5573a90d2d8469"

ABI_VERSION_V14_6ARG: Final[str] = "v1.4_6arg"
ABI_VERSION_UPGRADED_CHECK_V141_GLOAS: Final[str] = "upgraded_check_v141_gloas_abi"
ABI_VERSION_SET: Final[frozenset[str]] = frozenset(
    {ABI_VERSION_V14_6ARG, ABI_VERSION_UPGRADED_CHECK_V141_GLOAS}
)

# Dynamically computed RocketStorage keys (verified against RocketBase.sol & RocketDepositPool.sol).
ROCKET_STORAGE_CONTRACT_NAMES: Final[tuple[str, ...]] = (
    "rocketDepositPool",
    "rocketMinipoolQueue",
    "rocketMegapoolManager",
    "beaconStateVerifier",
    "rocketDAOProtocolSettingsNetwork",
    "rocketDAOProtocolSettingsMegapool",
    "rocketDAOProtocolSettingsDeposit",
)
KEY_ROCKET_DEPOSIT_POOL: Final[bytes] = keccak(b"contract.addressrocketDepositPool")
KEY_ROCKET_MINIPOOL_QUEUE: Final[bytes] = keccak(b"contract.addressrocketMinipoolQueue")
KEY_ROCKET_MEGAPOOL_MANAGER: Final[bytes] = keccak(b"contract.addressrocketMegapoolManager")
KEY_BEACON_STATE_VERIFIER: Final[bytes] = keccak(b"contract.addressbeaconStateVerifier")
KEY_ROCKET_DAO_SETTINGS_NETWORK: Final[bytes] = keccak(
    b"contract.addressrocketDAOProtocolSettingsNetwork"
)
KEY_ROCKET_DAO_SETTINGS_MEGAPOOL: Final[bytes] = keccak(
    b"contract.addressrocketDAOProtocolSettingsMegapool"
)
KEY_ROCKET_DAO_SETTINGS_DEPOSIT: Final[bytes] = keccak(
    b"contract.addressrocketDAOProtocolSettingsDeposit"
)
KEY_DEPOSIT_POOL_REQUESTED_TOTAL: Final[bytes] = keccak(b"deposit.pool.requested.total")

# Dynamically computed 4-byte Solidity ABI selectors.
SEL_GET_CHAIN_ID: Final[bytes] = keccak(b"getChainId()")[:4]
SEL_GET_BLOCK_NUMBER: Final[bytes] = keccak(b"getBlockNumber()")[:4]
SEL_GET_LAST_BLOCK_HASH: Final[bytes] = keccak(b"getLastBlockHash()")[:4]
SEL_GET_ADDRESS: Final[bytes] = keccak(b"getAddress(bytes32)")[:4]
SEL_GET_UINT: Final[bytes] = keccak(b"getUint(bytes32)")[:4]
SEL_TOTAL_SUPPLY: Final[bytes] = keccak(b"totalSupply()")[:4]
SEL_GET_EXCHANGE_RATE: Final[bytes] = keccak(b"getExchangeRate()")[:4]
SEL_GET_TOTAL_COLLATERAL: Final[bytes] = keccak(b"getTotalCollateral()")[:4]
SEL_GET_COLLATERAL_RATE: Final[bytes] = keccak(b"getCollateralRate()")[:4]
SEL_GET_ETH_VALUE: Final[bytes] = keccak(b"getEthValue(uint256)")[:4]
SEL_GET_BALANCE: Final[bytes] = keccak(b"getBalance()")[:4]
SEL_GET_EXCESS_BALANCE: Final[bytes] = keccak(b"getExcessBalance()")[:4]
SEL_GET_NODE_BALANCE: Final[bytes] = keccak(b"getNodeBalance()")[:4]
SEL_GET_EFFECTIVE_CAPACITY: Final[bytes] = keccak(b"getEffectiveCapacity()")[:4]
SEL_GET_TARGET_RETH_COLLATERAL_RATE: Final[bytes] = keccak(b"getTargetRethCollateralRate()")[:4]
SEL_GET_RETH_DEPOSIT_DELAY: Final[bytes] = keccak(b"getRethDepositDelay()")[:4]
SEL_GET_USER_DISTRIBUTE_DELAY: Final[bytes] = keccak(b"getUserDistributeDelay()")[:4]
SEL_GET_USER_DISTRIBUTE_DELAY_WITH_SHORTFALL: Final[bytes] = keccak(
    b"getUserDistributeDelayWithShortfall()"
)[:4]
SEL_GET_TIME_BEFORE_DISSOLVE: Final[bytes] = keccak(b"getTimeBeforeDissolve()")[:4]
SEL_GET_DEPOSIT_ENABLED: Final[bytes] = keccak(b"getDepositEnabled()")[:4]
SEL_GET_ASSIGN_DEPOSITS_ENABLED: Final[bytes] = keccak(b"getAssignDepositsEnabled()")[:4]
SEL_GET_MAXIMUM_DEPOSIT_POOL_SIZE: Final[bytes] = keccak(b"getMaximumDepositPoolSize()")[:4]
SEL_GET_USER_CAPITAL: Final[bytes] = keccak(b"getUserCapital()")[:4]
SEL_GET_NODE_BOND: Final[bytes] = keccak(b"getNodeBond()")[:4]
SEL_GET_DEBT: Final[bytes] = keccak(b"getDebt()")[:4]
SEL_GET_ACTIVE_VALIDATOR_COUNT: Final[bytes] = keccak(b"getActiveValidatorCount()")[:4]
SEL_GET_EXITING_VALIDATOR_COUNT: Final[bytes] = keccak(b"getExitingValidatorCount()")[:4]
SEL_GET_LOCKED_VALIDATOR_COUNT: Final[bytes] = keccak(b"getLockedValidatorCount()")[:4]

# Pure-integer Ethereum & Rocket Pool Saturn-1 protocol constants.
EPOCH_SECONDS: Final[int] = SLOTS_PER_EPOCH * SECONDS_PER_SLOT  # 384 seconds
VALIDATOR_DEPOSIT_BALANCE_WEI: Final[int] = 32 * WAD
SATURN_REDUCED_NODE_BOND_WEI: Final[int] = 4 * WAD
SATURN_DEFAULT_TO_USER_PER_VAL_WEI: Final[int] = 28 * WAD

REGIME_DUAL_DEEP_2TX_THRESHOLD_WEI: Final[int] = 24 * WAD
REGIME_EKUBO_DIRECT_THRESHOLD_WEI: Final[int] = WAD
REGIME_DUAL_DEEP_2TX_ZONE: Final[str] = "dual_deep_sequential_2tx_zone"
REGIME_EKUBO_DIRECT_ZONE: Final[str] = "ekubo_direct_zone"
REGIME_BELOW_MIN_PROFITABLE: Final[str] = "below_min_profitable"
REGIME_BAND_SET: Final[frozenset[str]] = frozenset(
    {
        REGIME_DUAL_DEEP_2TX_ZONE,
        REGIME_EKUBO_DIRECT_ZONE,
        REGIME_BELOW_MIN_PROFITABLE,
    }
)

CAPTURE_MODE_OFFLINE_SNAPSHOT: Final[str] = "offline_snapshot"
CAPTURE_MODE_LIVE_EL_PROBE: Final[str] = "live_el_probe"
CAPTURE_MODES: Final[frozenset[str]] = frozenset(
    {CAPTURE_MODE_OFFLINE_SNAPSHOT, CAPTURE_MODE_LIVE_EL_PROBE}
)

LIVE_FORECAST_EXPECTED_REQUESTS: Final[int] = 3
MIN_LIVE_FORECAST_REQUESTS: Final[int] = 3
MAX_LIVE_FORECAST_REQUESTS: Final[int] = 6
ALLOWED_FORECAST_RPC_METHODS: Final[frozenset[str]] = frozenset(
    {"eth_getBlockByNumber", "eth_call"}
)
LIVE_EVIDENCE_STAGE_SEQUENCE: Final[tuple[tuple[str, str], ...]] = (
    ("header", "eth_getBlockByNumber"),
    ("multicall3_batch1_storage_and_megapools", "eth_call"),
    ("multicall3_batch2_resolved_settings", "eth_call"),
)
CL_SOURCE_SCHEMAS: Final[frozenset[str]] = frozenset({JOINT_WATCH_SCHEMA, CALENDAR_SCHEMA})

UINT32_MAX: Final[int] = (1 << 32) - 1
UINT64_MAX: Final[int] = (1 << 64) - 1
UINT256_MAX: Final[int] = (1 << 256) - 1
MAX_DELAY_EPOCHS: Final[int] = 1_000_000
MAX_DISSOLVE_SECONDS: Final[int] = 100 * 365 * 86_400

_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_LOWER_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{40}$")
_LOWER_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_POS_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^[1-9][0-9]*$")

# Exact schema key sets for fail-closed verification.
_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "disclaimer",
        "provenance",
        "rocket_storage",
        "protocol_settings",
        "collateral_buffer",
        "deposit_pool_queue",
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

_PROVENANCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "chain_id",
        "rpc_cost_usd_micros",
        "capture_mode",
        "el_requests_used",
        "rpc_url_redacted",
        "multicall3_address",
        "rocket_storage_address",
        "reth_token_address",
        "block_number",
        "block_hash",
        "parent_hash",
        "block_timestamp",
        "block_utc",
        "base_fee_wei",
        "offline_snapshot_file_sha256",
        "cl_source_schema",
        "cl_source_sha256",
        "cl_source_file_sha256",
        "evidence_count",
        "evidence_digest_sha256",
        "rpc_evidence",
        "forecast_binding_sha256",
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

_ROCKET_STORAGE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "rocket_storage_address",
        "rocket_deposit_pool_address",
        "rocket_minipool_queue_address",
        "rocket_megapool_manager_address",
        "beacon_state_verifier_address",
        "rocket_dao_settings_network_address",
        "rocket_dao_settings_megapool_address",
        "rocket_dao_settings_deposit_address",
        "expected_v14_megapool_manager_address",
        "expected_v14_beacon_state_verifier_address",
        "abi_version",
        "is_v14_6arg",
    }
)

_PROTOCOL_SETTINGS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "target_collateral_rate_wad",
        "reth_deposit_delay_blocks",
        "user_distribute_delay_epochs",
        "no_exclusive_window_epochs",
        "no_exclusive_window_seconds",
        "shortfall_delay_epochs",
        "shortfall_delay_seconds",
        "time_before_dissolve_seconds",
        "deposit_enabled",
        "assign_deposits_enabled",
        "maximum_deposit_pool_size_wei",
    }
)

_COLLATERAL_BUFFER_KEYS: Final[frozenset[str]] = frozenset(
    {
        "reth_total_supply_wei",
        "reth_total_supply_eth_value_wei",
        "reth_exchange_rate_wad",
        "reth_contract_eth_balance_wei",
        "deposit_pool_excess_balance_wei",
        "reth_total_collateral_wei",
        "reth_total_collateral_conservation_verified",
        "reth_collateral_rate_wad",
        "target_collateral_rate_wad",
        "target_collateral_eth_wei",
        "collateral_shortfall_eth_wei",
        "collateral_excess_above_target_eth_wei",
        "immediately_burnable_eth_wei",
        "buffer_accepts_direct_retention",
    }
)

_DEPOSIT_POOL_QUEUE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "deposit_pool_balance_wei",
        "deposit_pool_excess_balance_wei",
        "deposit_pool_node_balance_wei",
        "minipool_queue_effective_capacity_wei",
        "requested_total_wei",
        "queue_total_demand_wei",
        "expected_dp_excess_wei",
        "deposit_pool_excess_identity_verified",
        "queue_deficit_to_excess_wei",
        "queue_locked_deposit_pool_wei",
        "deposit_pool_is_queue_locked",
    }
)

_MEGAPOOL_ROW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "megapool",
        "eth_balance_wei",
        "user_capital_wei",
        "node_bond_wei",
        "debt_wei",
        "active_validator_count",
        "exiting_validator_count",
        "locked_validator_count",
        "per_validator_node_share_eth_wei",
        "per_validator_to_user_eth_wei",
        "per_validator_debt_repaid_eth_wei",
        "total_exiting_to_node_eth_wei",
        "total_exiting_to_user_eth_wei",
        "total_exiting_debt_repaid_eth_wei",
        "remaining_debt_after_exits_wei",
        "cumulative_retained_burnable_eth_wei",
        "cumulative_swept_to_deposit_pool_eth_wei",
        "bypasses_deposit_pool_queue",
        "single_exit_regime_band",
        "cl_node_address",
        "cl_lifecycle_state",
        "cl_alert_level",
        "cl_earliest_unlock_utc_timestamp_s",
        "cl_earliest_unlock_utc",
        "cl_seconds_until_unlock",
        "cl_slashed_validator_count",
    }
)

_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "abi_version",
        "tracked_megapool_count",
        "megapools_with_exiting_validators",
        "total_active_validator_count",
        "total_exiting_validator_count",
        "total_locked_validator_count",
        "total_megapool_eth_balance_wei",
        "total_megapool_user_capital_wei",
        "total_megapool_node_bond_wei",
        "total_megapool_debt_wei",
        "total_exiting_to_node_eth_wei",
        "total_exiting_to_user_eth_wei",
        "total_exiting_debt_repaid_eth_wei",
        "collateral_shortfall_eth_wei",
        "aggregate_retained_burnable_eth_wei",
        "aggregate_swept_to_deposit_pool_eth_wei",
        "remaining_collateral_shortfall_after_exits_wei",
        "aggregate_bypasses_deposit_pool_queue",
        "queue_total_demand_wei",
        "queue_deficit_to_excess_wei",
        "no_exclusive_window_epochs",
        "no_exclusive_window_seconds",
        "shortfall_delay_epochs",
        "time_before_dissolve_seconds",
        "dual_deep_2tx_zone_megapool_count",
        "ekubo_direct_zone_megapool_count",
        "below_min_profitable_megapool_count",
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
        "parent_hash",
        "block_timestamp",
        "base_fee_wei",
        "rocket_storage",
        "protocol_settings",
        "collateral_state",
        "deposit_pool_state",
        "megapools",
    }
)
_SNAPSHOT_ROCKET_STORAGE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "rocket_deposit_pool_address",
        "rocket_minipool_queue_address",
        "rocket_megapool_manager_address",
        "beacon_state_verifier_address",
        "rocket_dao_settings_network_address",
        "rocket_dao_settings_megapool_address",
        "rocket_dao_settings_deposit_address",
    }
)
_SNAPSHOT_PROTOCOL_SETTINGS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "target_collateral_rate_wad",
        "reth_deposit_delay_blocks",
        "user_distribute_delay_epochs",
        "shortfall_delay_epochs",
        "time_before_dissolve_seconds",
        "deposit_enabled",
        "assign_deposits_enabled",
        "maximum_deposit_pool_size_wei",
    }
)
_SNAPSHOT_COLLATERAL_STATE_REQUIRED_KEYS: Final[frozenset[str]] = frozenset(
    {
        "reth_total_supply_wei",
        "reth_total_supply_eth_value_wei",
        "reth_exchange_rate_wad",
        "reth_contract_eth_balance_wei",
        "reth_total_collateral_wei",
    }
)
_SNAPSHOT_COLLATERAL_STATE_ALLOWED_KEYS: Final[frozenset[str]] = (
    _SNAPSHOT_COLLATERAL_STATE_REQUIRED_KEYS | frozenset({"reth_collateral_rate_wad"})
)
_SNAPSHOT_DEPOSIT_POOL_REQUIRED_KEYS: Final[frozenset[str]] = frozenset(
    {
        "deposit_pool_balance_wei",
        "deposit_pool_excess_balance_wei",
        "minipool_queue_effective_capacity_wei",
        "requested_total_wei",
    }
)
_SNAPSHOT_DEPOSIT_POOL_ALLOWED_KEYS: Final[frozenset[str]] = (
    _SNAPSHOT_DEPOSIT_POOL_REQUIRED_KEYS | frozenset({"deposit_pool_node_balance_wei"})
)
_SNAPSHOT_MEGAPOOL_STATE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "eth_balance_wei",
        "user_capital_wei",
        "node_bond_wei",
        "debt_wei",
        "active_validator_count",
        "exiting_validator_count",
        "locked_validator_count",
    }
)


@dataclass(frozen=True, slots=True)
class CapitalDispersalResult:
    """Pure-integer output of Saturn-1 ``_calculateCapitalDispersal`` + ``_notifyFinalBalance``."""

    deposit_balance_wei: int
    withdrawal_balance_wei: int
    node_share_wei: int
    user_share_wei: int
    shortfall_wei: int
    to_node_eth_wei: int
    to_user_eth_wei: int
    debt_repaid_eth_wei: int
    new_debt_incurred_eth_wei: int
    remaining_debt_wei: int
    incurs_shortfall: bool
    new_node_bond_wei: int
    new_active_validator_count: int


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


def _is_pos_dec_str(value: object) -> bool:
    return type(value) is str and _POS_DEC_RE.fullmatch(value) is not None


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


def _parse_uint256_input(
    value: object,
    label: str,
    *,
    allow_zero: bool = True,
    max_value: int = UINT256_MAX,
) -> int:
    if type(value) is int:
        parsed = value
    elif type(value) is str and _NONNEG_DEC_RE.fullmatch(value) is not None:
        parsed = int(value, 10)
    else:
        raise ValueError(f"{label} must be a non-negative integer or canonical base-10 string")
    if parsed < 0 or parsed > max_value:
        raise ValueError(f"{label} out of allowed range 0..{max_value}: {parsed}")
    if not allow_zero and parsed == 0:
        raise ValueError(f"{label} must be positive")
    return parsed


def _parse_strict_int(
    value: object,
    label: str,
    *,
    min_value: int = 0,
    max_value: int = UINT64_MAX,
) -> int:
    if type(value) is not int or not (min_value <= value <= max_value):
        raise ValueError(f"{label} must be an integer in {min_value}..{max_value}, got {value!r}")
    return value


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


def compute_forecast_binding_sha256(
    *,
    chain_id: int,
    block_number: int,
    block_hash: str,
    parent_hash: str,
    cl_source_sha256: str | None,
    megapool_addresses: Sequence[str],
) -> str:
    """Compute canonical provenance binding digest across block, CL source, and Megapool set."""
    payload = {
        "chain_id": chain_id,
        "block_number": block_number,
        "block_hash": block_hash,
        "parent_hash": parent_hash,
        "cl_source_sha256": cl_source_sha256,
        "megapool_addresses": sorted(megapool_addresses),
    }
    return sha256_hex(canonical_json(payload))


# ---------------------------------------------------------------------------
# Protocol classification & exact Saturn-1 capital-dispersal pure-int math
# ---------------------------------------------------------------------------


def classify_megapool_abi_version(
    rocket_megapool_manager_address: str,
    beacon_state_verifier_address: str,
) -> str:
    """Classify Saturn-1 Megapool proof ABI version from RocketStorage-resolved addresses."""
    if not _is_lower_addr(rocket_megapool_manager_address):
        raise ValueError(
            f"rocket_megapool_manager_address must be a non-zero lowercase address: "
            f"{rocket_megapool_manager_address!r}"
        )
    if not _is_lower_addr(beacon_state_verifier_address):
        raise ValueError(
            f"beacon_state_verifier_address must be a non-zero lowercase address: "
            f"{beacon_state_verifier_address!r}"
        )
    if (
        rocket_megapool_manager_address == V14_ROCKET_MEGAPOOL_MANAGER_ADDRESS
        and beacon_state_verifier_address == V14_BEACON_STATE_VERIFIER_ADDRESS
    ):
        return ABI_VERSION_V14_6ARG
    return ABI_VERSION_UPGRADED_CHECK_V141_GLOAS


def classify_single_exit_regime_band(per_validator_to_user_eth_wei: int) -> str:
    """Classify single-validator exit ``toUser`` inflow into Osaka routing regime band."""
    if not _is_nonneg_int(per_validator_to_user_eth_wei):
        raise ValueError("per_validator_to_user_eth_wei must be a non-negative integer")
    if per_validator_to_user_eth_wei >= REGIME_DUAL_DEEP_2TX_THRESHOLD_WEI:
        return REGIME_DUAL_DEEP_2TX_ZONE
    if per_validator_to_user_eth_wei >= REGIME_EKUBO_DIRECT_THRESHOLD_WEI:
        return REGIME_EKUBO_DIRECT_ZONE
    return REGIME_BELOW_MIN_PROFITABLE


def calculate_saturn_capital_dispersal(
    *,
    active_validator_count: int,
    node_bond_wei: int,
    debt_wei: int = 0,
    deposit_balance_wei: int = VALIDATOR_DEPOSIT_BALANCE_WEI,
    withdrawal_balance_wei: int | None = None,
    slashing_shortfall_wei: int | None = None,
    node_bond_per_validator_wei: int = SATURN_REDUCED_NODE_BOND_WEI,
    node_queued_bond_wei: int | None = None,
) -> CapitalDispersalResult:
    """Exact pure-integer Saturn-1 ``_calculateCapitalDispersal`` + ``_notifyFinalBalance`` math.

    Mirrors ``RocketMegapoolDelegate.sol`` (v1.4/v1.4.1):
    1. Computes ``node_share`` and ``user_share`` for a validator exiting from
       ``active_validator_count`` to ``active_validator_count - 1`` under the 4 ETH Saturn-1
       reduced bond curve. When ``node_queued_bond_wei`` is omitted (7-call EL snapshot),
       ``effective_bond`` uses ``max(node_bond_wei, active_validator_count *
       node_bond_per_validator_wei)`` so Megapools with queued validators preserve the exact
       ``nodeBond + nodeQueuedBond`` bond-requirement delta while still clamping ``node_share``
       by ``min(deposit_balance_wei, node_bond_wei)``.
    2. Applies optional slashing shortfall (either via ``withdrawal_balance_wei`` or
       ``slashing_shortfall_wei``) to ``to_node`` FIRST before ``to_user``.
    3. If ``to_user < user_share``, records ``new_debt_incurred = user_share - to_user`` and
       ``incurs_shortfall = True``.
    4. Repays any existing ``debt`` from remaining ``to_node`` into ``to_user`` first.
    5. Conserves ``to_node_eth_wei + to_user_eth_wei == withdrawal_balance_wei`` to 0 wei.
    """
    active = _parse_strict_int(
        active_validator_count,
        "active_validator_count",
        min_value=1,
        max_value=MAX_VALIDATORS_PER_MEGAPOOL,
    )
    node_bond = _parse_uint256_input(node_bond_wei, "node_bond_wei")
    debt = _parse_uint256_input(debt_wei, "debt_wei")
    deposit_bal = _parse_uint256_input(deposit_balance_wei, "deposit_balance_wei", allow_zero=False)
    bond_per_val = _parse_uint256_input(node_bond_per_validator_wei, "node_bond_per_validator_wei")
    if bond_per_val > deposit_bal:
        raise ValueError("node_bond_per_validator_wei cannot exceed deposit_balance_wei")

    if withdrawal_balance_wei is not None and slashing_shortfall_wei is not None:
        raise ValueError("specify at most one of withdrawal_balance_wei or slashing_shortfall_wei")
    if slashing_shortfall_wei is not None:
        slashing = _parse_uint256_input(
            slashing_shortfall_wei, "slashing_shortfall_wei", max_value=deposit_bal
        )
        withdrawal_bal = deposit_bal - slashing
    elif withdrawal_balance_wei is not None:
        withdrawal_bal = _parse_uint256_input(withdrawal_balance_wei, "withdrawal_balance_wei")
    else:
        withdrawal_bal = deposit_bal

    new_active = active - 1
    new_bond_requirement = new_active * bond_per_val
    if node_queued_bond_wei is not None:
        queued_bond = _parse_uint256_input(node_queued_bond_wei, "node_queued_bond_wei")
        effective_bond = node_bond + queued_bond
    else:
        inferred_curve_bond = active * bond_per_val
        effective_bond = max(node_bond, inferred_curve_bond)

    node_share = 0
    if new_bond_requirement < effective_bond:
        node_share = effective_bond - new_bond_requirement
    if node_share > deposit_bal:
        node_share = deposit_bal
    if node_share > node_bond:
        node_share = node_bond
    user_share = deposit_bal - node_share

    to_node = node_share
    shortfall = 0
    if withdrawal_bal < deposit_bal:
        shortfall = deposit_bal - withdrawal_bal
        to_node = 0 if shortfall > to_node else to_node - shortfall

    to_user = withdrawal_bal - to_node
    new_debt_incurred = 0
    incurs_shortfall = False
    running_debt = debt
    if to_user < user_share:
        new_debt_incurred = user_share - to_user
        running_debt += new_debt_incurred
        incurs_shortfall = True

    debt_repaid = 0
    if to_node > 0 and running_debt > 0:
        if to_node > running_debt:
            debt_repaid = running_debt
            to_node -= running_debt
            to_user += running_debt
            running_debt = 0
        else:
            debt_repaid = to_node
            to_user += to_node
            running_debt -= to_node
            to_node = 0

    return CapitalDispersalResult(
        deposit_balance_wei=deposit_bal,
        withdrawal_balance_wei=withdrawal_bal,
        node_share_wei=node_share,
        user_share_wei=user_share,
        shortfall_wei=shortfall,
        to_node_eth_wei=to_node,
        to_user_eth_wei=to_user,
        debt_repaid_eth_wei=debt_repaid,
        new_debt_incurred_eth_wei=new_debt_incurred,
        remaining_debt_wei=running_debt,
        incurs_shortfall=incurs_shortfall,
        new_node_bond_wei=node_bond - node_share,
        new_active_validator_count=new_active,
    )


def simulate_megapool_exit_settlement(
    *,
    active_validator_count: int,
    exiting_validator_count: int,
    node_bond_wei: int,
    debt_wei: int = 0,
    deposit_balance_wei: int = VALIDATOR_DEPOSIT_BALANCE_WEI,
    node_bond_per_validator_wei: int = SATURN_REDUCED_NODE_BOND_WEI,
) -> dict[str, int]:
    """Simulate sequential exit settlement for a Megapool's exiting validators (pure integer).

    Returns per-validator first-exit amounts (or 0 if ``active_validator_count == 0``) plus
    cumulative totals across ``exiting_validator_count`` sequential exits honoring ``debt_wei``.
    """
    active = _parse_strict_int(
        active_validator_count,
        "active_validator_count",
        min_value=0,
        max_value=MAX_VALIDATORS_PER_MEGAPOOL,
    )
    exiting = _parse_strict_int(
        exiting_validator_count,
        "exiting_validator_count",
        min_value=0,
        max_value=active,
    )
    node_bond = _parse_uint256_input(node_bond_wei, "node_bond_wei")
    debt = _parse_uint256_input(debt_wei, "debt_wei")

    if active == 0:
        return {
            "per_validator_node_share_eth_wei": 0,
            "per_validator_to_user_eth_wei": 0,
            "per_validator_debt_repaid_eth_wei": 0,
            "total_exiting_to_node_eth_wei": 0,
            "total_exiting_to_user_eth_wei": 0,
            "total_exiting_debt_repaid_eth_wei": 0,
            "remaining_debt_after_exits_wei": debt,
        }

    first_exit = calculate_saturn_capital_dispersal(
        active_validator_count=active,
        node_bond_wei=node_bond,
        debt_wei=debt,
        deposit_balance_wei=deposit_balance_wei,
        node_bond_per_validator_wei=node_bond_per_validator_wei,
    )

    total_to_node = 0
    total_to_user = 0
    total_debt_repaid = 0
    cur_active = active
    cur_node_bond = node_bond
    cur_debt = debt
    for _ in range(exiting):
        step = calculate_saturn_capital_dispersal(
            active_validator_count=cur_active,
            node_bond_wei=cur_node_bond,
            debt_wei=cur_debt,
            deposit_balance_wei=deposit_balance_wei,
            node_bond_per_validator_wei=node_bond_per_validator_wei,
        )
        total_to_node += step.to_node_eth_wei
        total_to_user += step.to_user_eth_wei
        total_debt_repaid += step.debt_repaid_eth_wei
        cur_active = step.new_active_validator_count
        cur_node_bond = step.new_node_bond_wei
        cur_debt = step.remaining_debt_wei

    return {
        "per_validator_node_share_eth_wei": first_exit.to_node_eth_wei,
        "per_validator_to_user_eth_wei": first_exit.to_user_eth_wei,
        "per_validator_debt_repaid_eth_wei": first_exit.debt_repaid_eth_wei,
        "total_exiting_to_node_eth_wei": total_to_node,
        "total_exiting_to_user_eth_wei": total_to_user,
        "total_exiting_debt_repaid_eth_wei": total_debt_repaid,
        "remaining_debt_after_exits_wei": cur_debt,
    }


# ---------------------------------------------------------------------------
# Canonical Multicall3 Batch 1 & Batch 2 encoding / decoding (3-RPC live probe)
# ---------------------------------------------------------------------------


def _decode_uint256_word(data: bytes, label: str) -> int:
    if len(data) != 32:
        raise ElMulticallDecodeError(f"{label} must return exactly 32 bytes, got {len(data)}")
    return int.from_bytes(data, "big")


def _decode_uint32_word(data: bytes, label: str) -> int:
    val = _decode_uint256_word(data, label)
    if val > UINT32_MAX:
        raise ElMulticallDecodeError(f"{label} exceeds uint32 range: {val}")
    return val


def _decode_bool_word(data: bytes, label: str) -> bool:
    val = _decode_uint256_word(data, label)
    if val not in {0, 1}:
        raise ElMulticallDecodeError(f"{label} returned non-canonical ABI bool word: {val}")
    return val == 1


def _decode_hash32_word(data: bytes, label: str) -> str:
    if len(data) != 32:
        raise ElMulticallDecodeError(f"{label} must return exactly 32 bytes, got {len(data)}")
    return "0x" + data.hex()


def encode_rocket_storage_get_uint_calldata(key_bytes32: bytes) -> bytes:
    """Encode ``RocketStorage.getUint(bytes32)`` 36-byte calldata."""
    if not isinstance(key_bytes32, bytes) or len(key_bytes32) != 32:
        raise ValueError("key_bytes32 must be exactly 32 bytes")
    return SEL_GET_UINT + key_bytes32


def encode_rocket_storage_get_address_bytes(key_bytes32: bytes) -> bytes:
    """Encode ``RocketStorage.getAddress(bytes32)`` 36-byte calldata."""
    if not isinstance(key_bytes32, bytes) or len(key_bytes32) != 32:
        raise ValueError("key_bytes32 must be exactly 32 bytes")
    return SEL_GET_ADDRESS + key_bytes32


def encode_reth_get_eth_value_calldata(reth_amount_wei: int) -> bytes:
    """Encode ``RocketTokenRETH.getEthValue(uint256)`` 36-byte calldata."""
    amt = _parse_uint256_input(reth_amount_wei, "reth_amount_wei")
    return SEL_GET_ETH_VALUE + amt.to_bytes(32, "big")


def build_exit_settlement_batch1_calls(
    megapool_addresses: Sequence[str],
) -> tuple[list[str], list[tuple[str, bool, bytes]]]:
    """Build deterministic ``Multicall3.aggregate3`` Batch 1 subcalls.

    Subcall order:
      - ``[0..2]`` Multicall3 guards: ``getChainId()``, ``getBlockNumber()``, ``getLastBlockHash()``
      - ``[3..9]`` ``RocketStorage.getAddress`` for the 7 Saturn-1 protocol contracts
      - ``[10]`` ``RocketStorage.getUint(keccak256("deposit.pool.requested.total"))``
      - ``[11..15]`` ``RocketTokenRETH`` ``totalSupply()``, ``getExchangeRate()``,
        ``getTotalCollateral()``, ``getCollateralRate()``, ``Multicall3.getEthBalance(rETH)``
      - ``[16 + 7*i .. 16 + 7*i + 6]`` for each sorted unique tracked Megapool:
        ``getEthBalance``, ``getUserCapital``, ``getNodeBond``, ``getDebt``,
        ``getActiveValidatorCount``, ``getExitingValidatorCount``, ``getLockedValidatorCount``.
    """
    sorted_addrs = _normalize_sorted_megapools(megapool_addresses)
    calls: list[tuple[str, bool, bytes]] = [
        (MULTICALL3_ADDRESS, False, SEL_GET_CHAIN_ID),
        (MULTICALL3_ADDRESS, False, SEL_GET_BLOCK_NUMBER),
        (MULTICALL3_ADDRESS, False, SEL_GET_LAST_BLOCK_HASH),
        (
            ROCKET_STORAGE_ADDRESS,
            False,
            encode_rocket_storage_get_address_bytes(KEY_ROCKET_DEPOSIT_POOL),
        ),
        (
            ROCKET_STORAGE_ADDRESS,
            False,
            encode_rocket_storage_get_address_bytes(KEY_ROCKET_MINIPOOL_QUEUE),
        ),
        (
            ROCKET_STORAGE_ADDRESS,
            False,
            encode_rocket_storage_get_address_bytes(KEY_ROCKET_MEGAPOOL_MANAGER),
        ),
        (
            ROCKET_STORAGE_ADDRESS,
            False,
            encode_rocket_storage_get_address_bytes(KEY_BEACON_STATE_VERIFIER),
        ),
        (
            ROCKET_STORAGE_ADDRESS,
            False,
            encode_rocket_storage_get_address_bytes(KEY_ROCKET_DAO_SETTINGS_NETWORK),
        ),
        (
            ROCKET_STORAGE_ADDRESS,
            False,
            encode_rocket_storage_get_address_bytes(KEY_ROCKET_DAO_SETTINGS_MEGAPOOL),
        ),
        (
            ROCKET_STORAGE_ADDRESS,
            False,
            encode_rocket_storage_get_address_bytes(KEY_ROCKET_DAO_SETTINGS_DEPOSIT),
        ),
        (
            ROCKET_STORAGE_ADDRESS,
            False,
            encode_rocket_storage_get_uint_calldata(KEY_DEPOSIT_POOL_REQUESTED_TOTAL),
        ),
        (RETH_TOKEN_ADDRESS, False, SEL_TOTAL_SUPPLY),
        (RETH_TOKEN_ADDRESS, False, SEL_GET_EXCHANGE_RATE),
        (RETH_TOKEN_ADDRESS, False, SEL_GET_TOTAL_COLLATERAL),
        (RETH_TOKEN_ADDRESS, False, SEL_GET_COLLATERAL_RATE),
        (MULTICALL3_ADDRESS, False, encode_get_eth_balance_calldata(RETH_TOKEN_ADDRESS)),
    ]
    for addr in sorted_addrs:
        calls.extend(
            [
                (MULTICALL3_ADDRESS, False, encode_get_eth_balance_calldata(addr)),
                (addr, False, SEL_GET_USER_CAPITAL),
                (addr, False, SEL_GET_NODE_BOND),
                (addr, False, SEL_GET_DEBT),
                (addr, False, SEL_GET_ACTIVE_VALIDATOR_COUNT),
                (addr, False, SEL_GET_EXITING_VALIDATOR_COUNT),
                (addr, False, SEL_GET_LOCKED_VALIDATOR_COUNT),
            ]
        )
    return sorted_addrs, calls


def encode_exit_settlement_batch1_calldata(megapool_addresses: Sequence[str]) -> str:
    """Encode ``Multicall3.aggregate3`` Batch 1 0x-prefixed hex calldata."""
    _, calls = build_exit_settlement_batch1_calls(megapool_addresses)
    return encode_aggregate3_calldata(calls)


def decode_exit_settlement_batch1_result(
    result: object,
    *,
    megapool_addresses: Sequence[str],
    expected_block_number: int,
    expected_parent_hash: str,
) -> dict[str, Any]:
    """Decode and verify Batch 1 guards, RocketStorage addresses, rETH, and Megapool state."""
    if not _is_pos_int(expected_block_number):
        raise ValueError("expected_block_number must be a positive integer")
    if not _is_lower_hash32(expected_parent_hash):
        raise ValueError("expected_parent_hash must be a non-zero lowercase 32-byte hash")
    sorted_addrs, calls = build_exit_settlement_batch1_calls(megapool_addresses)
    items = decode_aggregate3_return(result, len(calls))

    for idx, (success, _) in enumerate(items):
        if success is not True:
            raise ElMulticallDecodeError(f"batch1 subcall[{idx}] failed (allowFailure=False)")

    chain_id = _decode_uint256_word(items[0][1], "Multicall3.getChainId")
    if chain_id != CHAIN_ID:
        raise ElMulticallDecodeError(f"chain_id mismatch: got {chain_id}, expected {CHAIN_ID}")
    mc_block = _decode_uint256_word(items[1][1], "Multicall3.getBlockNumber")
    if mc_block != expected_block_number:
        raise ElMulticallDecodeError(
            f"batch1 block_number drift: multicall={mc_block}, header={expected_block_number}"
        )
    mc_parent = _decode_hash32_word(items[2][1], "Multicall3.getLastBlockHash")
    if mc_parent != expected_parent_hash:
        raise ElMulticallDecodeError(
            f"batch1 reorg/parent_hash drift: getLastBlockHash={mc_parent}, "
            f"header.parentHash={expected_parent_hash}"
        )

    rocket_storage = {
        "rocket_deposit_pool_address": decode_address_word(
            items[3][1], "RocketStorage.getAddress(rocketDepositPool)"
        ),
        "rocket_minipool_queue_address": decode_address_word(
            items[4][1], "RocketStorage.getAddress(rocketMinipoolQueue)"
        ),
        "rocket_megapool_manager_address": decode_address_word(
            items[5][1], "RocketStorage.getAddress(rocketMegapoolManager)"
        ),
        "beacon_state_verifier_address": decode_address_word(
            items[6][1], "RocketStorage.getAddress(beaconStateVerifier)"
        ),
        "rocket_dao_settings_network_address": decode_address_word(
            items[7][1], "RocketStorage.getAddress(rocketDAOProtocolSettingsNetwork)"
        ),
        "rocket_dao_settings_megapool_address": decode_address_word(
            items[8][1], "RocketStorage.getAddress(rocketDAOProtocolSettingsMegapool)"
        ),
        "rocket_dao_settings_deposit_address": decode_address_word(
            items[9][1], "RocketStorage.getAddress(rocketDAOProtocolSettingsDeposit)"
        ),
    }
    requested_total_wei = _decode_uint256_word(
        items[10][1], "RocketStorage.getUint(deposit.pool.requested.total)"
    )
    reth_total_supply_wei = _decode_uint256_word(items[11][1], "RocketTokenRETH.totalSupply")
    reth_exchange_rate_wad = _decode_uint256_word(items[12][1], "RocketTokenRETH.getExchangeRate")
    if reth_exchange_rate_wad == 0:
        raise ElMulticallDecodeError("RocketTokenRETH.getExchangeRate returned 0")
    reth_total_collateral_wei = _decode_uint256_word(
        items[13][1], "RocketTokenRETH.getTotalCollateral"
    )
    reth_collateral_rate_wad = _decode_uint256_word(
        items[14][1], "RocketTokenRETH.getCollateralRate"
    )
    reth_contract_eth_balance_wei = _decode_uint256_word(
        items[15][1], "Multicall3.getEthBalance(RocketTokenRETH)"
    )

    megapools: dict[str, dict[str, Any]] = {}
    for idx, addr in enumerate(sorted_addrs):
        off = 16 + 7 * idx
        eth_bal = _decode_uint256_word(items[off][1], f"Multicall3.getEthBalance({addr})")
        user_cap = _decode_uint256_word(items[off + 1][1], f"{addr}.getUserCapital")
        node_bond = _decode_uint256_word(items[off + 2][1], f"{addr}.getNodeBond")
        debt = _decode_uint256_word(items[off + 3][1], f"{addr}.getDebt")
        active = _decode_uint32_word(items[off + 4][1], f"{addr}.getActiveValidatorCount")
        exiting = _decode_uint32_word(items[off + 5][1], f"{addr}.getExitingValidatorCount")
        locked = _decode_uint32_word(items[off + 6][1], f"{addr}.getLockedValidatorCount")
        if active > MAX_VALIDATORS_PER_MEGAPOOL:
            raise ElMulticallDecodeError(
                f"{addr}.getActiveValidatorCount exceeds max {MAX_VALIDATORS_PER_MEGAPOOL}: "
                f"{active}"
            )
        if exiting > active:
            raise ElMulticallDecodeError(
                f"{addr}: exiting_validator_count ({exiting}) > active_validator_count ({active})"
            )
        if locked > active:
            raise ElMulticallDecodeError(
                f"{addr}: locked_validator_count ({locked}) > active_validator_count ({active})"
            )
        megapools[addr] = {
            "eth_balance_wei": eth_bal,
            "user_capital_wei": user_cap,
            "node_bond_wei": node_bond,
            "debt_wei": debt,
            "active_validator_count": active,
            "exiting_validator_count": exiting,
            "locked_validator_count": locked,
        }

    return {
        "chain_id": chain_id,
        "block_number": mc_block,
        "parent_hash": mc_parent,
        "rocket_storage": rocket_storage,
        "requested_total_wei": requested_total_wei,
        "reth_total_supply_wei": reth_total_supply_wei,
        "reth_exchange_rate_wad": reth_exchange_rate_wad,
        "reth_total_collateral_wei": reth_total_collateral_wei,
        "reth_collateral_rate_wad": reth_collateral_rate_wad,
        "reth_contract_eth_balance_wei": reth_contract_eth_balance_wei,
        "megapools": megapools,
    }


def build_exit_settlement_batch2_calls(
    *,
    rocket_deposit_pool_address: str,
    rocket_minipool_queue_address: str,
    rocket_dao_settings_network_address: str,
    rocket_dao_settings_megapool_address: str,
    rocket_dao_settings_deposit_address: str,
    reth_total_supply_wei: int,
) -> list[tuple[str, bool, bytes]]:
    """Build deterministic ``Multicall3.aggregate3`` Batch 2 subcalls for resolved contracts.

    Subcall order:
      - ``[0..2]`` Multicall3 guards: ``getChainId()``, ``getBlockNumber()``, ``getLastBlockHash()``
      - ``[3..5]`` resolved ``RocketDepositPool``: ``getBalance()``, ``getExcessBalance()``,
        ``getNodeBalance()`` (``allowFailure=True``)
      - ``[6]`` resolved ``RocketMinipoolQueue.getEffectiveCapacity()``
      - ``[7..8]`` resolved ``RocketDAOProtocolSettingsNetwork``:
        ``getTargetRethCollateralRate()``, ``getRethDepositDelay()``
      - ``[9..11]`` resolved ``RocketDAOProtocolSettingsMegapool``:
        ``getUserDistributeDelay()``, ``getUserDistributeDelayWithShortfall()``,
        ``getTimeBeforeDissolve()``
      - ``[12..14]`` resolved ``RocketDAOProtocolSettingsDeposit``:
        ``getDepositEnabled()``, ``getAssignDepositsEnabled()``, ``getMaximumDepositPoolSize()``
      - ``[15]`` ``RocketTokenRETH.getEthValue(reth_total_supply_wei)``.
    """
    for label, addr in (
        ("rocket_deposit_pool_address", rocket_deposit_pool_address),
        ("rocket_minipool_queue_address", rocket_minipool_queue_address),
        ("rocket_dao_settings_network_address", rocket_dao_settings_network_address),
        ("rocket_dao_settings_megapool_address", rocket_dao_settings_megapool_address),
        ("rocket_dao_settings_deposit_address", rocket_dao_settings_deposit_address),
    ):
        if not _is_lower_addr(addr):
            raise ValueError(f"{label} must be a non-zero lowercase address: {addr!r}")
    get_eth_val_data = encode_reth_get_eth_value_calldata(reth_total_supply_wei)
    return [
        (MULTICALL3_ADDRESS, False, SEL_GET_CHAIN_ID),
        (MULTICALL3_ADDRESS, False, SEL_GET_BLOCK_NUMBER),
        (MULTICALL3_ADDRESS, False, SEL_GET_LAST_BLOCK_HASH),
        (rocket_deposit_pool_address, False, SEL_GET_BALANCE),
        (rocket_deposit_pool_address, False, SEL_GET_EXCESS_BALANCE),
        (rocket_deposit_pool_address, True, SEL_GET_NODE_BALANCE),
        (rocket_minipool_queue_address, False, SEL_GET_EFFECTIVE_CAPACITY),
        (rocket_dao_settings_network_address, False, SEL_GET_TARGET_RETH_COLLATERAL_RATE),
        (rocket_dao_settings_network_address, False, SEL_GET_RETH_DEPOSIT_DELAY),
        (rocket_dao_settings_megapool_address, False, SEL_GET_USER_DISTRIBUTE_DELAY),
        (
            rocket_dao_settings_megapool_address,
            False,
            SEL_GET_USER_DISTRIBUTE_DELAY_WITH_SHORTFALL,
        ),
        (rocket_dao_settings_megapool_address, False, SEL_GET_TIME_BEFORE_DISSOLVE),
        (rocket_dao_settings_deposit_address, False, SEL_GET_DEPOSIT_ENABLED),
        (rocket_dao_settings_deposit_address, False, SEL_GET_ASSIGN_DEPOSITS_ENABLED),
        (rocket_dao_settings_deposit_address, False, SEL_GET_MAXIMUM_DEPOSIT_POOL_SIZE),
        (RETH_TOKEN_ADDRESS, False, get_eth_val_data),
    ]


def encode_exit_settlement_batch2_calldata(
    *,
    rocket_deposit_pool_address: str,
    rocket_minipool_queue_address: str,
    rocket_dao_settings_network_address: str,
    rocket_dao_settings_megapool_address: str,
    rocket_dao_settings_deposit_address: str,
    reth_total_supply_wei: int,
) -> str:
    """Encode ``Multicall3.aggregate3`` Batch 2 0x-prefixed hex calldata."""
    calls = build_exit_settlement_batch2_calls(
        rocket_deposit_pool_address=rocket_deposit_pool_address,
        rocket_minipool_queue_address=rocket_minipool_queue_address,
        rocket_dao_settings_network_address=rocket_dao_settings_network_address,
        rocket_dao_settings_megapool_address=rocket_dao_settings_megapool_address,
        rocket_dao_settings_deposit_address=rocket_dao_settings_deposit_address,
        reth_total_supply_wei=reth_total_supply_wei,
    )
    return encode_aggregate3_calldata(calls)


def decode_exit_settlement_batch2_result(
    result: object,
    *,
    expected_block_number: int,
    expected_parent_hash: str,
    batch1: Mapping[str, Any],
) -> dict[str, Any]:
    """Decode Batch 2 and enforce 0-wei collateral conservation & DepositPool excess identity."""
    if not _is_pos_int(expected_block_number):
        raise ValueError("expected_block_number must be a positive integer")
    if not _is_lower_hash32(expected_parent_hash):
        raise ValueError("expected_parent_hash must be a non-zero lowercase 32-byte hash")
    items = decode_aggregate3_return(result, 16)

    for idx in (0, 1, 2, 3, 4, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15):
        if items[idx][0] is not True:
            raise ElMulticallDecodeError(f"batch2 subcall[{idx}] failed (allowFailure=False)")

    chain_id = _decode_uint256_word(items[0][1], "Multicall3.getChainId")
    if chain_id != CHAIN_ID:
        raise ElMulticallDecodeError(f"batch2 chain_id mismatch: {chain_id} != {CHAIN_ID}")
    mc_block = _decode_uint256_word(items[1][1], "Multicall3.getBlockNumber")
    if mc_block != expected_block_number:
        raise ElMulticallDecodeError(
            f"batch2 block_number drift: multicall={mc_block}, header={expected_block_number}"
        )
    mc_parent = _decode_hash32_word(items[2][1], "Multicall3.getLastBlockHash")
    if mc_parent != expected_parent_hash:
        raise ElMulticallDecodeError(
            f"batch2 reorg/parent_hash drift: getLastBlockHash={mc_parent}, "
            f"header.parentHash={expected_parent_hash}"
        )

    dp_balance_wei = _decode_uint256_word(items[3][1], "RocketDepositPool.getBalance")
    dp_excess_wei = _decode_uint256_word(items[4][1], "RocketDepositPool.getExcessBalance")
    node_ok, node_raw = items[5]
    dp_node_balance_wei: int | None = (
        _decode_uint256_word(node_raw, "RocketDepositPool.getNodeBalance") if node_ok else None
    )
    mq_effective_capacity_wei = _decode_uint256_word(
        items[6][1], "RocketMinipoolQueue.getEffectiveCapacity"
    )
    target_collateral_rate_wad = _decode_uint256_word(
        items[7][1], "RocketDAOProtocolSettingsNetwork.getTargetRethCollateralRate"
    )
    if target_collateral_rate_wad > WAD:
        raise ElMulticallDecodeError(
            f"target_collateral_rate_wad exceeds 1e18 WAD: {target_collateral_rate_wad}"
        )
    reth_deposit_delay_blocks = _decode_uint256_word(
        items[8][1], "RocketDAOProtocolSettingsNetwork.getRethDepositDelay"
    )
    user_distribute_delay_epochs = _decode_uint256_word(
        items[9][1], "RocketDAOProtocolSettingsMegapool.getUserDistributeDelay"
    )
    shortfall_delay_epochs = _decode_uint256_word(
        items[10][1], "RocketDAOProtocolSettingsMegapool.getUserDistributeDelayWithShortfall"
    )
    time_before_dissolve_seconds = _decode_uint256_word(
        items[11][1], "RocketDAOProtocolSettingsMegapool.getTimeBeforeDissolve"
    )
    if user_distribute_delay_epochs > MAX_DELAY_EPOCHS:
        raise ElMulticallDecodeError(
            f"user_distribute_delay_epochs out of bounds: {user_distribute_delay_epochs}"
        )
    if shortfall_delay_epochs > MAX_DELAY_EPOCHS:
        raise ElMulticallDecodeError(
            f"shortfall_delay_epochs out of bounds: {shortfall_delay_epochs}"
        )
    if time_before_dissolve_seconds > MAX_DISSOLVE_SECONDS:
        raise ElMulticallDecodeError(
            f"time_before_dissolve_seconds out of bounds: {time_before_dissolve_seconds}"
        )
    deposit_enabled = _decode_bool_word(
        items[12][1], "RocketDAOProtocolSettingsDeposit.getDepositEnabled"
    )
    assign_deposits_enabled = _decode_bool_word(
        items[13][1], "RocketDAOProtocolSettingsDeposit.getAssignDepositsEnabled"
    )
    maximum_deposit_pool_size_wei = _decode_uint256_word(
        items[14][1], "RocketDAOProtocolSettingsDeposit.getMaximumDepositPoolSize"
    )
    reth_total_supply_eth_value_wei = _decode_uint256_word(
        items[15][1], "RocketTokenRETH.getEthValue(totalSupply)"
    )

    # Cross-batch fail-closed 0-wei conservation & identity checks.
    reth_contract_bal = _parse_uint256_input(
        batch1.get("reth_contract_eth_balance_wei"), "batch1.reth_contract_eth_balance_wei"
    )
    reth_total_collateral = _parse_uint256_input(
        batch1.get("reth_total_collateral_wei"), "batch1.reth_total_collateral_wei"
    )
    reth_collateral_rate = _parse_uint256_input(
        batch1.get("reth_collateral_rate_wad"), "batch1.reth_collateral_rate_wad"
    )
    requested_total_wei = _parse_uint256_input(
        batch1.get("requested_total_wei"), "batch1.requested_total_wei"
    )

    expected_total_collateral = reth_contract_bal + dp_excess_wei
    if reth_total_collateral != expected_total_collateral:
        raise ElMulticallDecodeError(
            f"rETH collateral conservation failed: totalCollateral ({reth_total_collateral}) != "
            f"rethBalance ({reth_contract_bal}) + dpExcess ({dp_excess_wei})"
        )

    queue_total_demand_wei = mq_effective_capacity_wei + requested_total_wei
    expected_dp_excess = max(0, dp_balance_wei - queue_total_demand_wei)
    if dp_excess_wei != expected_dp_excess:
        raise ElMulticallDecodeError(
            f"DepositPool excess identity failed: getExcessBalance() ({dp_excess_wei}) != "
            f"max(0, dpBalance ({dp_balance_wei}) - queueDemand ({queue_total_demand_wei})) = "
            f"{expected_dp_excess}"
        )

    expected_collateral_rate = (
        WAD
        if reth_total_supply_eth_value_wei == 0
        else (WAD * reth_contract_bal) // reth_total_supply_eth_value_wei
    )
    if reth_collateral_rate != expected_collateral_rate:
        raise ElMulticallDecodeError(
            f"rETH collateral rate mismatch: getCollateralRate() ({reth_collateral_rate}) != "
            f"expected ({expected_collateral_rate})"
        )

    return {
        "chain_id": chain_id,
        "block_number": mc_block,
        "parent_hash": mc_parent,
        "deposit_pool_balance_wei": dp_balance_wei,
        "deposit_pool_excess_balance_wei": dp_excess_wei,
        "deposit_pool_node_balance_wei": dp_node_balance_wei,
        "minipool_queue_effective_capacity_wei": mq_effective_capacity_wei,
        "target_collateral_rate_wad": target_collateral_rate_wad,
        "reth_deposit_delay_blocks": reth_deposit_delay_blocks,
        "user_distribute_delay_epochs": user_distribute_delay_epochs,
        "shortfall_delay_epochs": shortfall_delay_epochs,
        "time_before_dissolve_seconds": time_before_dissolve_seconds,
        "deposit_enabled": deposit_enabled,
        "assign_deposits_enabled": assign_deposits_enabled,
        "maximum_deposit_pool_size_wei": maximum_deposit_pool_size_wei,
        "reth_total_supply_eth_value_wei": reth_total_supply_eth_value_wei,
    }


# ---------------------------------------------------------------------------
# CL artifact extraction & Megapool sorting
# ---------------------------------------------------------------------------


def extract_cl_unlock_context(
    *,
    optional_joint_watch: Mapping[str, Any] | None = None,
    optional_unlock_calendar: Mapping[str, Any] | None = None,
) -> tuple[str | None, str | None, dict[str, dict[str, Any]]]:
    """Fail-closed verify optional CL source and extract per-Megapool unlock countdown context."""
    if optional_joint_watch is not None and optional_unlock_calendar is not None:
        raise ValueError("cannot combine optional_joint_watch with optional_unlock_calendar")
    if optional_joint_watch is not None:
        if not verify_saturn_joint_watch_report(optional_joint_watch):
            raise ValueError("optional_joint_watch failed fail-closed verification")
        context: dict[str, dict[str, Any]] = {}
        for row in optional_joint_watch["megapools"]:
            mp = str(row["megapool"])
            context[mp] = {
                "cl_node_address": row["node_address"],
                "cl_lifecycle_state": row["lifecycle_state"],
                "cl_alert_level": row["alert_level"],
                "cl_earliest_unlock_utc_timestamp_s": row["earliest_unlock_utc_timestamp_s"],
                "cl_earliest_unlock_utc": row["earliest_unlock_utc"],
                "cl_seconds_until_unlock": row["seconds_until_unlock"],
                "cl_slashed_validator_count": row["slashed_validator_count"],
            }
        return (
            JOINT_WATCH_SCHEMA,
            str(optional_joint_watch["report_sha256"]),
            context,
        )

    if optional_unlock_calendar is not None:
        if not verify_saturn_unlock_calendar_report(optional_unlock_calendar):
            raise ValueError("optional_unlock_calendar failed fail-closed verification")
        cal_context: dict[str, dict[str, Any]] = {}
        for row in optional_unlock_calendar["megapools"]:
            mp = str(row["address"])
            cal_context[mp] = {
                "cl_node_address": row["node_address"],
                "cl_lifecycle_state": row["lifecycle_state"],
                "cl_alert_level": row["alert_level"],
                "cl_earliest_unlock_utc_timestamp_s": row["earliest_unlock_timestamp_s"],
                "cl_earliest_unlock_utc": row["earliest_unlock_utc"],
                "cl_seconds_until_unlock": row["seconds_until_unlock"],
                "cl_slashed_validator_count": row["slashed_validator_count"],
            }
        return (
            CALENDAR_SCHEMA,
            str(optional_unlock_calendar["report_sha256"]),
            cal_context,
        )

    return None, None, {}


def megapool_forecast_sort_key(row: Mapping[str, Any]) -> tuple[int, str]:
    """Deterministic ordering: earliest CL unlock UTC timestamp ascending, then address."""
    ts = row.get("cl_earliest_unlock_utc_timestamp_s")
    rank_ts = ts if type(ts) is int and ts >= 0 else NONE_SECONDS_SORT_SENTINEL
    return (rank_ts, str(row["megapool"]))


# ---------------------------------------------------------------------------
# Report sealing, building, and fail-closed verification
# ---------------------------------------------------------------------------


def seal_saturn_exit_settlement_forecast_report(report: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of the report with canonical ``report_sha256`` computed over all other keys."""
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    if _contains_float(body):
        raise ValueError("cannot seal report containing float values")
    sealed = dict(body)
    sealed["report_sha256"] = sha256_hex(canonical_json(body))
    return sealed


def _validate_rpc_evidence_entries(
    rpc_evidence: Sequence[Mapping[str, Any]],
    *,
    capture_mode: str,
    el_requests_used: int,
) -> list[dict[str, Any]]:
    if capture_mode == CAPTURE_MODE_OFFLINE_SNAPSHOT:
        if el_requests_used != 0 or len(rpc_evidence) != 0:
            raise ValueError("offline_snapshot mode requires el_requests_used == 0 and no evidence")
        return []
    if capture_mode != CAPTURE_MODE_LIVE_EL_PROBE:
        raise ValueError(f"unsupported capture_mode: {capture_mode!r}")
    if el_requests_used != LIVE_FORECAST_EXPECTED_REQUESTS:
        raise ValueError(
            f"live_el_probe mode requires el_requests_used == {LIVE_FORECAST_EXPECTED_REQUESTS}, "
            f"got {el_requests_used}"
        )
    if len(rpc_evidence) != LIVE_FORECAST_EXPECTED_REQUESTS:
        raise ValueError(
            f"live_el_probe mode requires {LIVE_FORECAST_EXPECTED_REQUESTS} rpc_evidence items, "
            f"got {len(rpc_evidence)}"
        )
    cleaned: list[dict[str, Any]] = []
    for idx, item in enumerate(rpc_evidence, start=1):
        if not isinstance(item, Mapping) or set(item) != _RPC_EVIDENCE_KEYS:
            raise ValueError(f"rpc_evidence[{idx}] has invalid keys")
        exp_stage, exp_method = LIVE_EVIDENCE_STAGE_SEQUENCE[idx - 1]
        if item["id"] != idx or type(item["id"]) is not int:
            raise ValueError(f"rpc_evidence[{idx}] id must equal {idx}")
        if item["stage"] != exp_stage:
            raise ValueError(f"rpc_evidence[{idx}] stage must equal {exp_stage!r}")
        if item["method"] != exp_method or item["method"] not in ALLOWED_FORECAST_RPC_METHODS:
            raise ValueError(f"rpc_evidence[{idx}] method must equal {exp_method!r}")
        if type(item["status_code"]) is not int or item["status_code"] != 200:
            raise ValueError(f"rpc_evidence[{idx}] status_code must equal 200")
        if not _is_sha256(item["request_sha256"]) or not _is_sha256(item["response_sha256"]):
            raise ValueError(f"rpc_evidence[{idx}] hashes must be lowercase 64-hex SHA-256")
        cleaned.append(
            {
                "id": idx,
                "stage": exp_stage,
                "method": exp_method,
                "status_code": 200,
                "request_sha256": str(item["request_sha256"]),
                "response_sha256": str(item["response_sha256"]),
            }
        )
    return cleaned


def _parse_snapshot_input(
    snapshot: Mapping[str, Any],
    *,
    tracked_megapools: Sequence[str] | None = None,
) -> dict[str, Any]:
    if not isinstance(snapshot, Mapping):
        raise ValueError("snapshot must be a mapping")
    if _contains_float(snapshot):
        raise ValueError("snapshot must not contain float values")
    if set(snapshot) != _SNAPSHOT_REQUIRED_KEYS:
        raise ValueError(
            f"snapshot keys mismatch: expected {sorted(_SNAPSHOT_REQUIRED_KEYS)}, "
            f"got {sorted(snapshot)}"
        )

    chain_id = _parse_strict_int(
        snapshot["chain_id"], "snapshot.chain_id", min_value=1, max_value=1
    )
    block_number = _parse_strict_int(snapshot["block_number"], "snapshot.block_number", min_value=1)
    block_hash = snapshot["block_hash"]
    parent_hash = snapshot["parent_hash"]
    if not _is_lower_hash32(block_hash) or not _is_lower_hash32(parent_hash):
        raise ValueError("snapshot block_hash and parent_hash must be non-zero lowercase 32-byte")
    if block_hash == parent_hash:
        raise ValueError("snapshot block_hash cannot equal parent_hash")
    block_timestamp = _parse_strict_int(
        snapshot["block_timestamp"], "snapshot.block_timestamp", min_value=1
    )
    base_fee_wei = _parse_uint256_input(snapshot["base_fee_wei"], "snapshot.base_fee_wei")

    rs_raw = snapshot["rocket_storage"]
    if not isinstance(rs_raw, Mapping) or set(rs_raw) != _SNAPSHOT_ROCKET_STORAGE_KEYS:
        raise ValueError("snapshot.rocket_storage has invalid keys")
    rs_parsed: dict[str, str] = {}
    for key in _SNAPSHOT_ROCKET_STORAGE_KEYS:
        val = rs_raw[key]
        if not _is_lower_addr(val):
            raise ValueError(f"snapshot.rocket_storage.{key} must be a non-zero lowercase address")
        rs_parsed[key] = str(val)

    ps_raw = snapshot["protocol_settings"]
    if not isinstance(ps_raw, Mapping) or set(ps_raw) != _SNAPSHOT_PROTOCOL_SETTINGS_KEYS:
        raise ValueError("snapshot.protocol_settings has invalid keys")
    target_rate = _parse_uint256_input(
        ps_raw["target_collateral_rate_wad"],
        "snapshot.protocol_settings.target_collateral_rate_wad",
        max_value=WAD,
    )
    reth_deposit_delay = _parse_strict_int(
        ps_raw["reth_deposit_delay_blocks"],
        "snapshot.protocol_settings.reth_deposit_delay_blocks",
        min_value=0,
    )
    user_dist_delay = _parse_strict_int(
        ps_raw["user_distribute_delay_epochs"],
        "snapshot.protocol_settings.user_distribute_delay_epochs",
        min_value=0,
        max_value=MAX_DELAY_EPOCHS,
    )
    shortfall_delay = _parse_strict_int(
        ps_raw["shortfall_delay_epochs"],
        "snapshot.protocol_settings.shortfall_delay_epochs",
        min_value=0,
        max_value=MAX_DELAY_EPOCHS,
    )
    dissolve_s = _parse_strict_int(
        ps_raw["time_before_dissolve_seconds"],
        "snapshot.protocol_settings.time_before_dissolve_seconds",
        min_value=0,
        max_value=MAX_DISSOLVE_SECONDS,
    )
    deposit_enabled = ps_raw["deposit_enabled"]
    assign_enabled = ps_raw["assign_deposits_enabled"]
    if type(deposit_enabled) is not bool or type(assign_enabled) is not bool:
        raise ValueError("deposit_enabled and assign_deposits_enabled must be strict bools")
    max_dp_size = _parse_uint256_input(
        ps_raw["maximum_deposit_pool_size_wei"],
        "snapshot.protocol_settings.maximum_deposit_pool_size_wei",
    )

    cs_raw = snapshot["collateral_state"]
    if not isinstance(cs_raw, Mapping) or not (
        _SNAPSHOT_COLLATERAL_STATE_REQUIRED_KEYS
        <= set(cs_raw)
        <= _SNAPSHOT_COLLATERAL_STATE_ALLOWED_KEYS
    ):
        raise ValueError("snapshot.collateral_state has invalid keys")
    reth_supply = _parse_uint256_input(
        cs_raw["reth_total_supply_wei"], "snapshot.collateral_state.reth_total_supply_wei"
    )
    reth_supply_eth = _parse_uint256_input(
        cs_raw["reth_total_supply_eth_value_wei"],
        "snapshot.collateral_state.reth_total_supply_eth_value_wei",
    )
    reth_rate = _parse_uint256_input(
        cs_raw["reth_exchange_rate_wad"],
        "snapshot.collateral_state.reth_exchange_rate_wad",
        allow_zero=False,
    )
    reth_bal = _parse_uint256_input(
        cs_raw["reth_contract_eth_balance_wei"],
        "snapshot.collateral_state.reth_contract_eth_balance_wei",
    )
    reth_total_col = _parse_uint256_input(
        cs_raw["reth_total_collateral_wei"],
        "snapshot.collateral_state.reth_total_collateral_wei",
    )
    expected_col_rate = WAD if reth_supply_eth == 0 else (WAD * reth_bal) // reth_supply_eth
    if "reth_collateral_rate_wad" in cs_raw:
        provided_col_rate = _parse_uint256_input(
            cs_raw["reth_collateral_rate_wad"],
            "snapshot.collateral_state.reth_collateral_rate_wad",
        )
        if provided_col_rate != expected_col_rate:
            raise ValueError(
                f"snapshot.collateral_state.reth_collateral_rate_wad ({provided_col_rate}) != "
                f"expected ({expected_col_rate})"
            )

    dp_raw = snapshot["deposit_pool_state"]
    if not isinstance(dp_raw, Mapping) or not (
        _SNAPSHOT_DEPOSIT_POOL_REQUIRED_KEYS <= set(dp_raw) <= _SNAPSHOT_DEPOSIT_POOL_ALLOWED_KEYS
    ):
        raise ValueError("snapshot.deposit_pool_state has invalid keys")
    dp_bal = _parse_uint256_input(
        dp_raw["deposit_pool_balance_wei"], "snapshot.deposit_pool_state.deposit_pool_balance_wei"
    )
    dp_excess = _parse_uint256_input(
        dp_raw["deposit_pool_excess_balance_wei"],
        "snapshot.deposit_pool_state.deposit_pool_excess_balance_wei",
    )
    dp_node_raw = dp_raw.get("deposit_pool_node_balance_wei")
    dp_node: int | None = (
        None
        if dp_node_raw is None
        else _parse_uint256_input(
            dp_node_raw, "snapshot.deposit_pool_state.deposit_pool_node_balance_wei"
        )
    )
    mq_cap = _parse_uint256_input(
        dp_raw["minipool_queue_effective_capacity_wei"],
        "snapshot.deposit_pool_state.minipool_queue_effective_capacity_wei",
    )
    req_total = _parse_uint256_input(
        dp_raw["requested_total_wei"],
        "snapshot.deposit_pool_state.requested_total_wei",
    )

    mps_raw = snapshot["megapools"]
    if not isinstance(mps_raw, Mapping):
        raise ValueError("snapshot.megapools must be a mapping")
    if len(mps_raw) > MAX_TRACKED_MEGAPOOLS:
        raise ValueError(f"snapshot.megapools exceeds max {MAX_TRACKED_MEGAPOOLS}: {len(mps_raw)}")

    parsed_mps: dict[str, dict[str, int]] = {}
    for mp_addr, mp_obj in mps_raw.items():
        if not _is_lower_addr(mp_addr):
            raise ValueError(f"invalid megapool address in snapshot: {mp_addr!r}")
        if not isinstance(mp_obj, Mapping) or set(mp_obj) != _SNAPSHOT_MEGAPOOL_STATE_KEYS:
            raise ValueError(f"snapshot.megapools[{mp_addr}] has invalid keys")
        active = _parse_strict_int(
            mp_obj["active_validator_count"],
            f"snapshot.megapools[{mp_addr}].active_validator_count",
            min_value=0,
            max_value=MAX_VALIDATORS_PER_MEGAPOOL,
        )
        exiting = _parse_strict_int(
            mp_obj["exiting_validator_count"],
            f"snapshot.megapools[{mp_addr}].exiting_validator_count",
            min_value=0,
            max_value=active,
        )
        locked = _parse_strict_int(
            mp_obj["locked_validator_count"],
            f"snapshot.megapools[{mp_addr}].locked_validator_count",
            min_value=0,
            max_value=active,
        )
        parsed_mps[str(mp_addr)] = {
            "eth_balance_wei": _parse_uint256_input(
                mp_obj["eth_balance_wei"], f"snapshot.megapools[{mp_addr}].eth_balance_wei"
            ),
            "user_capital_wei": _parse_uint256_input(
                mp_obj["user_capital_wei"], f"snapshot.megapools[{mp_addr}].user_capital_wei"
            ),
            "node_bond_wei": _parse_uint256_input(
                mp_obj["node_bond_wei"], f"snapshot.megapools[{mp_addr}].node_bond_wei"
            ),
            "debt_wei": _parse_uint256_input(
                mp_obj["debt_wei"], f"snapshot.megapools[{mp_addr}].debt_wei"
            ),
            "active_validator_count": active,
            "exiting_validator_count": exiting,
            "locked_validator_count": locked,
        }

    if tracked_megapools is not None:
        selected_addrs = _normalize_sorted_megapools(tracked_megapools)
        missing = [addr for addr in selected_addrs if addr not in parsed_mps]
        if missing:
            raise ValueError(f"tracked megapools missing from snapshot: {', '.join(missing)}")
        selected_mps = {addr: parsed_mps[addr] for addr in selected_addrs}
    else:
        selected_mps = {addr: parsed_mps[addr] for addr in sorted(parsed_mps)}

    return {
        "chain_id": chain_id,
        "block_number": block_number,
        "block_hash": str(block_hash),
        "parent_hash": str(parent_hash),
        "block_timestamp": block_timestamp,
        "base_fee_wei": base_fee_wei,
        "rocket_storage": rs_parsed,
        "protocol_settings": {
            "target_collateral_rate_wad": target_rate,
            "reth_deposit_delay_blocks": reth_deposit_delay,
            "user_distribute_delay_epochs": user_dist_delay,
            "shortfall_delay_epochs": shortfall_delay,
            "time_before_dissolve_seconds": dissolve_s,
            "deposit_enabled": deposit_enabled,
            "assign_deposits_enabled": assign_enabled,
            "maximum_deposit_pool_size_wei": max_dp_size,
        },
        "collateral_state": {
            "reth_total_supply_wei": reth_supply,
            "reth_total_supply_eth_value_wei": reth_supply_eth,
            "reth_exchange_rate_wad": reth_rate,
            "reth_contract_eth_balance_wei": reth_bal,
            "reth_total_collateral_wei": reth_total_col,
            "reth_collateral_rate_wad": expected_col_rate,
        },
        "deposit_pool_state": {
            "deposit_pool_balance_wei": dp_bal,
            "deposit_pool_excess_balance_wei": dp_excess,
            "deposit_pool_node_balance_wei": dp_node,
            "minipool_queue_effective_capacity_wei": mq_cap,
            "requested_total_wei": req_total,
        },
        "megapools": selected_mps,
    }


def build_saturn_exit_settlement_forecast_report(
    *,
    snapshot: Mapping[str, Any],
    tracked_megapools: Sequence[str] | None = None,
    optional_joint_watch: Mapping[str, Any] | None = None,
    optional_unlock_calendar: Mapping[str, Any] | None = None,
    capture_mode: str = CAPTURE_MODE_OFFLINE_SNAPSHOT,
    el_requests_used: int = 0,
    rpc_url_redacted: str | None = None,
    rpc_evidence: Sequence[Mapping[str, Any]] = (),
    offline_snapshot_file_sha256: str | None = None,
    cl_source_file_sha256: str | None = None,
) -> dict[str, Any]:
    """Build and canonically seal a fail-closed Saturn-1 Exit-Settlement Forecast report."""
    if capture_mode not in CAPTURE_MODES:
        raise ValueError(f"unsupported capture_mode: {capture_mode!r}")
    if not _is_nonneg_int(el_requests_used):
        raise ValueError("el_requests_used must be a non-negative integer")
    if capture_mode == CAPTURE_MODE_OFFLINE_SNAPSHOT:
        if rpc_url_redacted is not None:
            raise ValueError("offline_snapshot mode requires rpc_url_redacted is None")
    elif not _is_valid_redacted_https_url(rpc_url_redacted):
        raise ValueError("live_el_probe mode requires a valid redacted https rpc_url_redacted")
    if not _is_opt_sha256(offline_snapshot_file_sha256):
        raise ValueError("offline_snapshot_file_sha256 must be None or lowercase 64-hex SHA-256")
    if not _is_opt_sha256(cl_source_file_sha256):
        raise ValueError("cl_source_file_sha256 must be None or lowercase 64-hex SHA-256")

    cleaned_evidence = _validate_rpc_evidence_entries(
        rpc_evidence,
        capture_mode=capture_mode,
        el_requests_used=el_requests_used,
    )

    cl_schema, cl_sha, cl_map = extract_cl_unlock_context(
        optional_joint_watch=optional_joint_watch,
        optional_unlock_calendar=optional_unlock_calendar,
    )
    if cl_schema is None and cl_source_file_sha256 is not None:
        raise ValueError("cl_source_file_sha256 requires a CL source artifact")

    parsed = _parse_snapshot_input(snapshot, tracked_megapools=tracked_megapools)

    rs = parsed["rocket_storage"]
    ps = parsed["protocol_settings"]
    cs = parsed["collateral_state"]
    dp = parsed["deposit_pool_state"]
    mps = parsed["megapools"]

    abi_version = classify_megapool_abi_version(
        rs["rocket_megapool_manager_address"],
        rs["beacon_state_verifier_address"],
    )

    # Exact Solidity collateral buffer & DepositPool queue formulas (fail-closed 0-wei).
    reth_bal = int(cs["reth_contract_eth_balance_wei"])
    reth_total_col = int(cs["reth_total_collateral_wei"])
    reth_supply_eth = int(cs["reth_total_supply_eth_value_wei"])
    target_rate = int(ps["target_collateral_rate_wad"])
    dp_bal = int(dp["deposit_pool_balance_wei"])
    dp_excess = int(dp["deposit_pool_excess_balance_wei"])
    mq_cap = int(dp["minipool_queue_effective_capacity_wei"])
    req_total = int(dp["requested_total_wei"])

    if dp_excess > dp_bal:
        raise ValueError(
            f"deposit_pool_excess_balance_wei ({dp_excess}) exceeds "
            f"deposit_pool_balance_wei ({dp_bal})"
        )

    expected_total_collateral = reth_bal + dp_excess
    if reth_total_col != expected_total_collateral:
        raise ValueError(
            f"rETH collateral conservation failed: reth_total_collateral_wei ({reth_total_col}) != "
            f"reth_contract_eth_balance_wei ({reth_bal}) + deposit_pool_excess_balance_wei "
            f"({dp_excess}) = {expected_total_collateral}"
        )

    queue_total_demand_wei = mq_cap + req_total
    expected_dp_excess = max(0, dp_bal - queue_total_demand_wei)
    if dp_excess != expected_dp_excess:
        raise ValueError(
            f"DepositPool excess identity failed: deposit_pool_excess_balance_wei ({dp_excess}) "
            f"!= max(0, deposit_pool_balance_wei ({dp_bal}) - queue_total_demand_wei "
            f"({queue_total_demand_wei})) = {expected_dp_excess}"
        )

    queue_deficit_to_excess_wei = max(0, queue_total_demand_wei - dp_bal)
    queue_locked_dp_wei = dp_bal - dp_excess

    target_collateral_eth_wei = (reth_supply_eth * target_rate) // WAD
    collateral_shortfall_eth_wei = max(0, target_collateral_eth_wei - reth_bal)
    collateral_excess_above_target_wei = max(0, reth_bal - target_collateral_eth_wei)

    user_dist_epochs = int(ps["user_distribute_delay_epochs"])
    shortfall_epochs = int(ps["shortfall_delay_epochs"])
    no_exclusive_window_s = user_dist_epochs * EPOCH_SECONDS
    shortfall_delay_s = shortfall_epochs * EPOCH_SECONDS
    dissolve_s = int(ps["time_before_dissolve_seconds"])

    # Per-Megapool exit settlement & collateral retention forecast.
    megapool_rows: list[dict[str, Any]] = []
    for addr in sorted(mps):
        st = mps[addr]
        sim = simulate_megapool_exit_settlement(
            active_validator_count=st["active_validator_count"],
            exiting_validator_count=st["exiting_validator_count"],
            node_bond_wei=st["node_bond_wei"],
            debt_wei=st["debt_wei"],
        )
        per_val_to_user = sim["per_validator_to_user_eth_wei"]
        total_to_user = sim["total_exiting_to_user_eth_wei"]
        retained = min(total_to_user, collateral_shortfall_eth_wei)
        swept = max(0, total_to_user - collateral_shortfall_eth_wei)
        bypasses = swept == 0 and total_to_user > 0
        regime_band = classify_single_exit_regime_band(per_val_to_user)

        cl_entry = cl_map.get(addr)
        megapool_rows.append(
            {
                "megapool": addr,
                "eth_balance_wei": str(st["eth_balance_wei"]),
                "user_capital_wei": str(st["user_capital_wei"]),
                "node_bond_wei": str(st["node_bond_wei"]),
                "debt_wei": str(st["debt_wei"]),
                "active_validator_count": st["active_validator_count"],
                "exiting_validator_count": st["exiting_validator_count"],
                "locked_validator_count": st["locked_validator_count"],
                "per_validator_node_share_eth_wei": str(sim["per_validator_node_share_eth_wei"]),
                "per_validator_to_user_eth_wei": str(per_val_to_user),
                "per_validator_debt_repaid_eth_wei": str(sim["per_validator_debt_repaid_eth_wei"]),
                "total_exiting_to_node_eth_wei": str(sim["total_exiting_to_node_eth_wei"]),
                "total_exiting_to_user_eth_wei": str(total_to_user),
                "total_exiting_debt_repaid_eth_wei": str(sim["total_exiting_debt_repaid_eth_wei"]),
                "remaining_debt_after_exits_wei": str(sim["remaining_debt_after_exits_wei"]),
                "cumulative_retained_burnable_eth_wei": str(retained),
                "cumulative_swept_to_deposit_pool_eth_wei": str(swept),
                "bypasses_deposit_pool_queue": bypasses,
                "single_exit_regime_band": regime_band,
                "cl_node_address": None if cl_entry is None else cl_entry["cl_node_address"],
                "cl_lifecycle_state": (
                    None if cl_entry is None else cl_entry["cl_lifecycle_state"]
                ),
                "cl_alert_level": None if cl_entry is None else cl_entry["cl_alert_level"],
                "cl_earliest_unlock_utc_timestamp_s": (
                    None if cl_entry is None else cl_entry["cl_earliest_unlock_utc_timestamp_s"]
                ),
                "cl_earliest_unlock_utc": (
                    None if cl_entry is None else cl_entry["cl_earliest_unlock_utc"]
                ),
                "cl_seconds_until_unlock": (
                    None if cl_entry is None else cl_entry["cl_seconds_until_unlock"]
                ),
                "cl_slashed_validator_count": (
                    None if cl_entry is None else cl_entry["cl_slashed_validator_count"]
                ),
            }
        )

    megapool_rows.sort(key=megapool_forecast_sort_key)

    # Aggregate summary across all tracked Megapools.
    sum_active = sum(int(r["active_validator_count"]) for r in megapool_rows)
    sum_exiting = sum(int(r["exiting_validator_count"]) for r in megapool_rows)
    sum_locked = sum(int(r["locked_validator_count"]) for r in megapool_rows)
    sum_eth_bal = sum(int(r["eth_balance_wei"], 10) for r in megapool_rows)
    sum_user_cap = sum(int(r["user_capital_wei"], 10) for r in megapool_rows)
    sum_node_bond = sum(int(r["node_bond_wei"], 10) for r in megapool_rows)
    sum_debt = sum(int(r["debt_wei"], 10) for r in megapool_rows)
    sum_to_node = sum(int(r["total_exiting_to_node_eth_wei"], 10) for r in megapool_rows)
    sum_to_user = sum(int(r["total_exiting_to_user_eth_wei"], 10) for r in megapool_rows)
    sum_debt_repaid = sum(int(r["total_exiting_debt_repaid_eth_wei"], 10) for r in megapool_rows)
    agg_retained = min(sum_to_user, collateral_shortfall_eth_wei)
    agg_swept = max(0, sum_to_user - collateral_shortfall_eth_wei)
    remaining_shortfall = max(0, collateral_shortfall_eth_wei - sum_to_user)
    agg_bypasses = agg_swept == 0 and sum_to_user > 0

    earliest_cl_row = next(
        (r for r in megapool_rows if r["cl_earliest_unlock_utc_timestamp_s"] is not None),
        None,
    )

    block_ts = int(parsed["block_timestamp"])
    binding_sha = compute_forecast_binding_sha256(
        chain_id=CHAIN_ID,
        block_number=int(parsed["block_number"]),
        block_hash=str(parsed["block_hash"]),
        parent_hash=str(parsed["parent_hash"]),
        cl_source_sha256=cl_sha,
        megapool_addresses=[str(r["megapool"]) for r in megapool_rows],
    )

    report: dict[str, Any] = {
        "schema": EXIT_SETTLEMENT_FORECAST_SCHEMA,
        "disclaimer": DISCLAIMER,
        "provenance": {
            "chain_id": CHAIN_ID,
            "rpc_cost_usd_micros": 0,
            "capture_mode": capture_mode,
            "el_requests_used": el_requests_used,
            "rpc_url_redacted": rpc_url_redacted,
            "multicall3_address": MULTICALL3_ADDRESS,
            "rocket_storage_address": ROCKET_STORAGE_ADDRESS,
            "reth_token_address": RETH_TOKEN_ADDRESS,
            "block_number": int(parsed["block_number"]),
            "block_hash": str(parsed["block_hash"]),
            "parent_hash": str(parsed["parent_hash"]),
            "block_timestamp": block_ts,
            "block_utc": format_utc_timestamp(block_ts),
            "base_fee_wei": str(parsed["base_fee_wei"]),
            "offline_snapshot_file_sha256": offline_snapshot_file_sha256,
            "cl_source_schema": cl_schema,
            "cl_source_sha256": cl_sha,
            "cl_source_file_sha256": cl_source_file_sha256,
            "evidence_count": len(cleaned_evidence),
            "evidence_digest_sha256": sha256_hex(canonical_json(cleaned_evidence)),
            "rpc_evidence": cleaned_evidence,
            "forecast_binding_sha256": binding_sha,
        },
        "rocket_storage": {
            "rocket_storage_address": ROCKET_STORAGE_ADDRESS,
            "rocket_deposit_pool_address": rs["rocket_deposit_pool_address"],
            "rocket_minipool_queue_address": rs["rocket_minipool_queue_address"],
            "rocket_megapool_manager_address": rs["rocket_megapool_manager_address"],
            "beacon_state_verifier_address": rs["beacon_state_verifier_address"],
            "rocket_dao_settings_network_address": rs["rocket_dao_settings_network_address"],
            "rocket_dao_settings_megapool_address": rs["rocket_dao_settings_megapool_address"],
            "rocket_dao_settings_deposit_address": rs["rocket_dao_settings_deposit_address"],
            "expected_v14_megapool_manager_address": V14_ROCKET_MEGAPOOL_MANAGER_ADDRESS,
            "expected_v14_beacon_state_verifier_address": V14_BEACON_STATE_VERIFIER_ADDRESS,
            "abi_version": abi_version,
            "is_v14_6arg": abi_version == ABI_VERSION_V14_6ARG,
        },
        "protocol_settings": {
            "target_collateral_rate_wad": str(target_rate),
            "reth_deposit_delay_blocks": int(ps["reth_deposit_delay_blocks"]),
            "user_distribute_delay_epochs": user_dist_epochs,
            "no_exclusive_window_epochs": user_dist_epochs,
            "no_exclusive_window_seconds": no_exclusive_window_s,
            "shortfall_delay_epochs": shortfall_epochs,
            "shortfall_delay_seconds": shortfall_delay_s,
            "time_before_dissolve_seconds": dissolve_s,
            "deposit_enabled": bool(ps["deposit_enabled"]),
            "assign_deposits_enabled": bool(ps["assign_deposits_enabled"]),
            "maximum_deposit_pool_size_wei": str(ps["maximum_deposit_pool_size_wei"]),
        },
        "collateral_buffer": {
            "reth_total_supply_wei": str(cs["reth_total_supply_wei"]),
            "reth_total_supply_eth_value_wei": str(reth_supply_eth),
            "reth_exchange_rate_wad": str(cs["reth_exchange_rate_wad"]),
            "reth_contract_eth_balance_wei": str(reth_bal),
            "deposit_pool_excess_balance_wei": str(dp_excess),
            "reth_total_collateral_wei": str(reth_total_col),
            "reth_total_collateral_conservation_verified": True,
            "reth_collateral_rate_wad": str(cs["reth_collateral_rate_wad"]),
            "target_collateral_rate_wad": str(target_rate),
            "target_collateral_eth_wei": str(target_collateral_eth_wei),
            "collateral_shortfall_eth_wei": str(collateral_shortfall_eth_wei),
            "collateral_excess_above_target_eth_wei": str(collateral_excess_above_target_wei),
            "immediately_burnable_eth_wei": str(reth_total_col),
            "buffer_accepts_direct_retention": collateral_shortfall_eth_wei > 0,
        },
        "deposit_pool_queue": {
            "deposit_pool_balance_wei": str(dp_bal),
            "deposit_pool_excess_balance_wei": str(dp_excess),
            "deposit_pool_node_balance_wei": (
                None
                if dp["deposit_pool_node_balance_wei"] is None
                else str(dp["deposit_pool_node_balance_wei"])
            ),
            "minipool_queue_effective_capacity_wei": str(mq_cap),
            "requested_total_wei": str(req_total),
            "queue_total_demand_wei": str(queue_total_demand_wei),
            "expected_dp_excess_wei": str(expected_dp_excess),
            "deposit_pool_excess_identity_verified": True,
            "queue_deficit_to_excess_wei": str(queue_deficit_to_excess_wei),
            "queue_locked_deposit_pool_wei": str(queue_locked_dp_wei),
            "deposit_pool_is_queue_locked": dp_excess == 0 and queue_total_demand_wei > 0,
        },
        "summary": {
            "abi_version": abi_version,
            "tracked_megapool_count": len(megapool_rows),
            "megapools_with_exiting_validators": sum(
                1 for r in megapool_rows if int(r["exiting_validator_count"]) > 0
            ),
            "total_active_validator_count": sum_active,
            "total_exiting_validator_count": sum_exiting,
            "total_locked_validator_count": sum_locked,
            "total_megapool_eth_balance_wei": str(sum_eth_bal),
            "total_megapool_user_capital_wei": str(sum_user_cap),
            "total_megapool_node_bond_wei": str(sum_node_bond),
            "total_megapool_debt_wei": str(sum_debt),
            "total_exiting_to_node_eth_wei": str(sum_to_node),
            "total_exiting_to_user_eth_wei": str(sum_to_user),
            "total_exiting_debt_repaid_eth_wei": str(sum_debt_repaid),
            "collateral_shortfall_eth_wei": str(collateral_shortfall_eth_wei),
            "aggregate_retained_burnable_eth_wei": str(agg_retained),
            "aggregate_swept_to_deposit_pool_eth_wei": str(agg_swept),
            "remaining_collateral_shortfall_after_exits_wei": str(remaining_shortfall),
            "aggregate_bypasses_deposit_pool_queue": agg_bypasses,
            "queue_total_demand_wei": str(queue_total_demand_wei),
            "queue_deficit_to_excess_wei": str(queue_deficit_to_excess_wei),
            "no_exclusive_window_epochs": user_dist_epochs,
            "no_exclusive_window_seconds": no_exclusive_window_s,
            "shortfall_delay_epochs": shortfall_epochs,
            "time_before_dissolve_seconds": dissolve_s,
            "dual_deep_2tx_zone_megapool_count": sum(
                1
                for r in megapool_rows
                if r["single_exit_regime_band"] == REGIME_DUAL_DEEP_2TX_ZONE
            ),
            "ekubo_direct_zone_megapool_count": sum(
                1 for r in megapool_rows if r["single_exit_regime_band"] == REGIME_EKUBO_DIRECT_ZONE
            ),
            "below_min_profitable_megapool_count": sum(
                1
                for r in megapool_rows
                if r["single_exit_regime_band"] == REGIME_BELOW_MIN_PROFITABLE
            ),
            "earliest_cl_megapool": (
                None if earliest_cl_row is None else str(earliest_cl_row["megapool"])
            ),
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
        },
        "megapools": megapool_rows,
        **_authority_flags(),
    }
    return seal_saturn_exit_settlement_forecast_report(report)


def _verify_provenance_section(
    prov: object,
    *,
    megapool_addresses: Sequence[str],
) -> tuple[bool, str | None]:
    if not isinstance(prov, Mapping) or set(prov) != _PROVENANCE_KEYS:
        return False, None
    if prov["chain_id"] != CHAIN_ID or type(prov["chain_id"]) is not int:
        return False, None
    if prov["rpc_cost_usd_micros"] != 0 or type(prov["rpc_cost_usd_micros"]) is not int:
        return False, None
    capture_mode = prov["capture_mode"]
    if capture_mode not in CAPTURE_MODES:
        return False, None
    el_reqs = prov["el_requests_used"]
    if not _is_nonneg_int(el_reqs):
        return False, None
    if capture_mode == CAPTURE_MODE_OFFLINE_SNAPSHOT:
        if el_reqs != 0 or prov["rpc_url_redacted"] is not None:
            return False, None
    else:
        if el_reqs != LIVE_FORECAST_EXPECTED_REQUESTS or not _is_valid_redacted_https_url(
            prov["rpc_url_redacted"]
        ):
            return False, None

    if (
        prov["multicall3_address"] != MULTICALL3_ADDRESS
        or prov["rocket_storage_address"] != ROCKET_STORAGE_ADDRESS
        or prov["reth_token_address"] != RETH_TOKEN_ADDRESS
    ):
        return False, None

    blk_num = prov["block_number"]
    blk_hash = prov["block_hash"]
    parent_hash = prov["parent_hash"]
    blk_ts = prov["block_timestamp"]
    if (
        not _is_pos_int(blk_num)
        or blk_num > UINT64_MAX
        or not _is_lower_hash32(blk_hash)
        or not _is_lower_hash32(parent_hash)
        or blk_hash == parent_hash
        or not _is_pos_int(blk_ts)
        or blk_ts > UINT64_MAX
    ):
        return False, None
    if prov["block_utc"] != format_utc_timestamp(blk_ts):
        return False, None
    if not _is_nonneg_dec_str(prov["base_fee_wei"]) or int(prov["base_fee_wei"], 10) > UINT256_MAX:
        return False, None
    if not _is_opt_sha256(prov["offline_snapshot_file_sha256"]):
        return False, None

    cl_schema = prov["cl_source_schema"]
    cl_sha = prov["cl_source_sha256"]
    cl_file_sha = prov["cl_source_file_sha256"]
    if cl_schema is None:
        if cl_sha is not None or cl_file_sha is not None:
            return False, None
    else:
        if cl_schema not in CL_SOURCE_SCHEMAS or not _is_sha256(cl_sha):
            return False, None
        if not _is_opt_sha256(cl_file_sha):
            return False, None

    rpc_ev = prov["rpc_evidence"]
    if not isinstance(rpc_ev, list):
        return False, None
    if type(prov["evidence_count"]) is not int or prov["evidence_count"] != len(rpc_ev):
        return False, None
    try:
        cleaned_ev = _validate_rpc_evidence_entries(
            rpc_ev,
            capture_mode=capture_mode,
            el_requests_used=el_reqs,
        )
    except ValueError:
        return False, None
    if cleaned_ev != rpc_ev:
        return False, None
    if prov["evidence_digest_sha256"] != sha256_hex(canonical_json(rpc_ev)):
        return False, None

    expected_binding = compute_forecast_binding_sha256(
        chain_id=CHAIN_ID,
        block_number=blk_num,
        block_hash=blk_hash,
        parent_hash=parent_hash,
        cl_source_sha256=cl_sha,
        megapool_addresses=megapool_addresses,
    )
    if prov["forecast_binding_sha256"] != expected_binding:
        return False, None
    return True, cl_schema


def _verify_rocket_storage_section(rs: object) -> tuple[bool, str]:
    if not isinstance(rs, Mapping) or set(rs) != _ROCKET_STORAGE_KEYS:
        return False, ""
    if rs["rocket_storage_address"] != ROCKET_STORAGE_ADDRESS:
        return False, ""
    if rs["expected_v14_megapool_manager_address"] != V14_ROCKET_MEGAPOOL_MANAGER_ADDRESS:
        return False, ""
    if rs["expected_v14_beacon_state_verifier_address"] != V14_BEACON_STATE_VERIFIER_ADDRESS:
        return False, ""
    for key in _SNAPSHOT_ROCKET_STORAGE_KEYS:
        if not _is_lower_addr(rs[key]):
            return False, ""
    expected_abi = classify_megapool_abi_version(
        rs["rocket_megapool_manager_address"],
        rs["beacon_state_verifier_address"],
    )
    if rs["abi_version"] != expected_abi or rs["abi_version"] not in ABI_VERSION_SET:
        return False, ""
    if rs["is_v14_6arg"] is not (expected_abi == ABI_VERSION_V14_6ARG):
        return False, ""
    return True, expected_abi


def _verify_protocol_settings_section(ps: object) -> tuple[bool, dict[str, int]]:
    if not isinstance(ps, Mapping) or set(ps) != _PROTOCOL_SETTINGS_KEYS:
        return False, {}
    if not _is_nonneg_dec_str(ps["target_collateral_rate_wad"]):
        return False, {}
    target_rate = int(ps["target_collateral_rate_wad"], 10)
    if target_rate > WAD:
        return False, {}
    if not _is_nonneg_int(ps["reth_deposit_delay_blocks"]) or (
        ps["reth_deposit_delay_blocks"] > UINT64_MAX
    ):
        return False, {}
    u_epochs = ps["user_distribute_delay_epochs"]
    no_ex_epochs = ps["no_exclusive_window_epochs"]
    no_ex_sec = ps["no_exclusive_window_seconds"]
    sf_epochs = ps["shortfall_delay_epochs"]
    sf_sec = ps["shortfall_delay_seconds"]
    dissolve_s = ps["time_before_dissolve_seconds"]
    if (
        not _is_nonneg_int(u_epochs)
        or u_epochs > MAX_DELAY_EPOCHS
        or type(no_ex_epochs) is not int
        or no_ex_epochs != u_epochs
        or type(no_ex_sec) is not int
        or no_ex_sec != u_epochs * EPOCH_SECONDS
        or not _is_nonneg_int(sf_epochs)
        or sf_epochs > MAX_DELAY_EPOCHS
        or type(sf_sec) is not int
        or sf_sec != sf_epochs * EPOCH_SECONDS
        or not _is_nonneg_int(dissolve_s)
        or dissolve_s > MAX_DISSOLVE_SECONDS
    ):
        return False, {}
    if type(ps["deposit_enabled"]) is not bool or type(ps["assign_deposits_enabled"]) is not bool:
        return False, {}
    if (
        not _is_nonneg_dec_str(ps["maximum_deposit_pool_size_wei"])
        or int(ps["maximum_deposit_pool_size_wei"], 10) > UINT256_MAX
    ):
        return False, {}
    return True, {
        "target_collateral_rate_wad": target_rate,
        "no_exclusive_window_epochs": no_ex_epochs,
        "no_exclusive_window_seconds": no_ex_sec,
        "shortfall_delay_epochs": sf_epochs,
        "time_before_dissolve_seconds": dissolve_s,
    }


def _verify_collateral_and_queue_sections(
    cb: object,
    dpq: object,
    *,
    expected_target_rate_wad: int,
) -> tuple[bool, dict[str, int]]:
    if not isinstance(cb, Mapping) or set(cb) != _COLLATERAL_BUFFER_KEYS:
        return False, {}
    if not isinstance(dpq, Mapping) or set(dpq) != _DEPOSIT_POOL_QUEUE_KEYS:
        return False, {}

    cb_uint_fields = (
        "reth_total_supply_wei",
        "reth_total_supply_eth_value_wei",
        "reth_contract_eth_balance_wei",
        "deposit_pool_excess_balance_wei",
        "reth_total_collateral_wei",
        "reth_collateral_rate_wad",
        "target_collateral_rate_wad",
        "target_collateral_eth_wei",
        "collateral_shortfall_eth_wei",
        "collateral_excess_above_target_eth_wei",
        "immediately_burnable_eth_wei",
    )
    for field in cb_uint_fields:
        if not _is_nonneg_dec_str(cb[field]) or int(cb[field], 10) > UINT256_MAX:
            return False, {}
    if (
        not _is_pos_dec_str(cb["reth_exchange_rate_wad"])
        or int(cb["reth_exchange_rate_wad"], 10) > UINT256_MAX
    ):
        return False, {}

    dpq_uint_fields = (
        "deposit_pool_balance_wei",
        "deposit_pool_excess_balance_wei",
        "minipool_queue_effective_capacity_wei",
        "requested_total_wei",
        "queue_total_demand_wei",
        "expected_dp_excess_wei",
        "queue_deficit_to_excess_wei",
        "queue_locked_deposit_pool_wei",
    )
    for field in dpq_uint_fields:
        if not _is_nonneg_dec_str(dpq[field]) or int(dpq[field], 10) > UINT256_MAX:
            return False, {}
    if dpq["deposit_pool_node_balance_wei"] is not None and (
        not _is_nonneg_dec_str(dpq["deposit_pool_node_balance_wei"])
        or int(dpq["deposit_pool_node_balance_wei"], 10) > UINT256_MAX
    ):
        return False, {}

    supply_eth = int(cb["reth_total_supply_eth_value_wei"], 10)
    reth_bal = int(cb["reth_contract_eth_balance_wei"], 10)
    cb_dp_excess = int(cb["deposit_pool_excess_balance_wei"], 10)
    reth_total_col = int(cb["reth_total_collateral_wei"], 10)
    col_rate = int(cb["reth_collateral_rate_wad"], 10)
    cb_target_rate = int(cb["target_collateral_rate_wad"], 10)
    target_col = int(cb["target_collateral_eth_wei"], 10)
    shortfall = int(cb["collateral_shortfall_eth_wei"], 10)
    excess_above = int(cb["collateral_excess_above_target_eth_wei"], 10)
    imm_burnable = int(cb["immediately_burnable_eth_wei"], 10)

    dp_bal = int(dpq["deposit_pool_balance_wei"], 10)
    dp_excess = int(dpq["deposit_pool_excess_balance_wei"], 10)
    mq_cap = int(dpq["minipool_queue_effective_capacity_wei"], 10)
    req_total = int(dpq["requested_total_wei"], 10)
    q_demand = int(dpq["queue_total_demand_wei"], 10)
    exp_dp_excess = int(dpq["expected_dp_excess_wei"], 10)
    q_deficit = int(dpq["queue_deficit_to_excess_wei"], 10)
    q_locked = int(dpq["queue_locked_deposit_pool_wei"], 10)

    if cb_target_rate != expected_target_rate_wad or cb_dp_excess != dp_excess:
        return False, {}
    if cb["reth_total_collateral_conservation_verified"] is not True:
        return False, {}
    if reth_total_col != reth_bal + dp_excess or imm_burnable != reth_total_col:
        return False, {}
    expected_col_rate = WAD if supply_eth == 0 else (WAD * reth_bal) // supply_eth
    if col_rate != expected_col_rate:
        return False, {}
    expected_target = (supply_eth * cb_target_rate) // WAD
    if (
        target_col != expected_target
        or shortfall != max(0, expected_target - reth_bal)
        or excess_above != max(0, reth_bal - expected_target)
        or cb["buffer_accepts_direct_retention"] is not (shortfall > 0)
    ):
        return False, {}

    if dpq["deposit_pool_excess_identity_verified"] is not True:
        return False, {}
    if dp_excess > dp_bal or q_demand != mq_cap + req_total:
        return False, {}
    calc_dp_excess = max(0, dp_bal - q_demand)
    if (
        exp_dp_excess != calc_dp_excess
        or dp_excess != calc_dp_excess
        or q_deficit != max(0, q_demand - dp_bal)
        or q_locked != dp_bal - dp_excess
        or dpq["deposit_pool_is_queue_locked"] is not (dp_excess == 0 and q_demand > 0)
    ):
        return False, {}

    return True, {
        "collateral_shortfall_eth_wei": shortfall,
        "queue_total_demand_wei": q_demand,
        "queue_deficit_to_excess_wei": q_deficit,
    }


def _verify_megapool_row(
    row: object,
    *,
    collateral_shortfall_eth_wei: int,
    cl_source_schema: str | None,
) -> bool:
    if not isinstance(row, Mapping) or set(row) != _MEGAPOOL_ROW_KEYS:
        return False
    if not _is_lower_addr(row["megapool"]):
        return False
    uint_fields = (
        "eth_balance_wei",
        "user_capital_wei",
        "node_bond_wei",
        "debt_wei",
        "per_validator_node_share_eth_wei",
        "per_validator_to_user_eth_wei",
        "per_validator_debt_repaid_eth_wei",
        "total_exiting_to_node_eth_wei",
        "total_exiting_to_user_eth_wei",
        "total_exiting_debt_repaid_eth_wei",
        "remaining_debt_after_exits_wei",
        "cumulative_retained_burnable_eth_wei",
        "cumulative_swept_to_deposit_pool_eth_wei",
    )
    for field in uint_fields:
        if not _is_nonneg_dec_str(row[field]) or int(row[field], 10) > UINT256_MAX:
            return False

    active = row["active_validator_count"]
    exiting = row["exiting_validator_count"]
    locked = row["locked_validator_count"]
    if (
        not _is_nonneg_int(active)
        or active > MAX_VALIDATORS_PER_MEGAPOOL
        or not _is_nonneg_int(exiting)
        or exiting > active
        or not _is_nonneg_int(locked)
        or locked > active
    ):
        return False

    sim = simulate_megapool_exit_settlement(
        active_validator_count=active,
        exiting_validator_count=exiting,
        node_bond_wei=int(row["node_bond_wei"], 10),
        debt_wei=int(row["debt_wei"], 10),
    )
    if (
        int(row["per_validator_node_share_eth_wei"], 10) != sim["per_validator_node_share_eth_wei"]
        or int(row["per_validator_to_user_eth_wei"], 10) != sim["per_validator_to_user_eth_wei"]
        or int(row["per_validator_debt_repaid_eth_wei"], 10)
        != sim["per_validator_debt_repaid_eth_wei"]
        or int(row["total_exiting_to_node_eth_wei"], 10) != sim["total_exiting_to_node_eth_wei"]
        or int(row["total_exiting_to_user_eth_wei"], 10) != sim["total_exiting_to_user_eth_wei"]
        or int(row["total_exiting_debt_repaid_eth_wei"], 10)
        != sim["total_exiting_debt_repaid_eth_wei"]
        or int(row["remaining_debt_after_exits_wei"], 10) != sim["remaining_debt_after_exits_wei"]
    ):
        return False

    total_to_user = sim["total_exiting_to_user_eth_wei"]
    expected_retained = min(total_to_user, collateral_shortfall_eth_wei)
    expected_swept = max(0, total_to_user - collateral_shortfall_eth_wei)
    if (
        int(row["cumulative_retained_burnable_eth_wei"], 10) != expected_retained
        or int(row["cumulative_swept_to_deposit_pool_eth_wei"], 10) != expected_swept
        or row["bypasses_deposit_pool_queue"] is not (expected_swept == 0 and total_to_user > 0)
    ):
        return False

    expected_band = classify_single_exit_regime_band(sim["per_validator_to_user_eth_wei"])
    if row["single_exit_regime_band"] != expected_band or expected_band not in REGIME_BAND_SET:
        return False

    cl_fields = (
        "cl_node_address",
        "cl_lifecycle_state",
        "cl_alert_level",
        "cl_earliest_unlock_utc_timestamp_s",
        "cl_earliest_unlock_utc",
        "cl_seconds_until_unlock",
        "cl_slashed_validator_count",
    )
    if cl_source_schema is None:
        if any(row[field] is not None for field in cl_fields):
            return False
    else:
        if row["cl_node_address"] is not None and not _is_lower_addr(row["cl_node_address"]):
            return False
        if (
            row["cl_lifecycle_state"] is not None
            and row["cl_lifecycle_state"] not in LIFECYCLE_STATE_SET
        ):
            return False
        if row["cl_alert_level"] is not None and row["cl_alert_level"] not in ALERT_LEVEL_SET:
            return False
        ts = row["cl_earliest_unlock_utc_timestamp_s"]
        if ts is None:
            if row["cl_earliest_unlock_utc"] is not None or (
                row["cl_seconds_until_unlock"] is not None
            ):
                return False
        else:
            if not _is_nonneg_int(ts) or ts > UINT64_MAX:
                return False
            if row["cl_earliest_unlock_utc"] != format_utc_timestamp(ts):
                return False
            if not _is_nonneg_int(row["cl_seconds_until_unlock"]):
                return False
        if row["cl_slashed_validator_count"] is not None and not _is_nonneg_int(
            row["cl_slashed_validator_count"]
        ):
            return False
    return True


def verify_saturn_exit_settlement_forecast_report(report: Mapping[str, Any]) -> bool:
    """Fail-closed verifier for ``oasis.reth-saturn-exit-settlement-forecast.v1`` reports."""
    if not isinstance(report, Mapping):
        return False
    if _contains_float(report) or _has_unlocked_nested_authority(report):
        return False
    if set(report) != _REPORT_KEYS:
        return False
    if (
        report["schema"] != EXIT_SETTLEMENT_FORECAST_SCHEMA
        or report["disclaimer"] != DISCLAIMER
        or type(report["rpc_cost_usd_micros"]) is not int
        or report["rpc_cost_usd_micros"] != 0
        or report["shadow_only"] is not True
        or report["observation_only"] is not True
        or report["execution_eligible"] is not False
        or report["release_permitted"] is not False
        or report["promotion_evaluated"] is not False
        or report["counts_toward_direct_5bps_gate"] is not False
    ):
        return False
    if not _is_sha256(report["report_sha256"]):
        return False
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != report["report_sha256"]:
        return False

    megapools = report["megapools"]
    if not isinstance(megapools, list) or len(megapools) > MAX_TRACKED_MEGAPOOLS:
        return False
    mp_addrs: list[str] = []
    seen_addrs: set[str] = set()
    for row in megapools:
        if not isinstance(row, Mapping) or not _is_lower_addr(row.get("megapool")):
            return False
        addr = str(row["megapool"])
        if addr in seen_addrs:
            return False
        seen_addrs.add(addr)
        mp_addrs.append(addr)

    prov_ok, cl_schema = _verify_provenance_section(
        report["provenance"], megapool_addresses=mp_addrs
    )
    if not prov_ok:
        return False

    rs_ok, abi_version = _verify_rocket_storage_section(report["rocket_storage"])
    if not rs_ok:
        return False

    ps_ok, ps_vals = _verify_protocol_settings_section(report["protocol_settings"])
    if not ps_ok:
        return False

    cb_ok, cb_vals = _verify_collateral_and_queue_sections(
        report["collateral_buffer"],
        report["deposit_pool_queue"],
        expected_target_rate_wad=ps_vals["target_collateral_rate_wad"],
    )
    if not cb_ok:
        return False

    shortfall = cb_vals["collateral_shortfall_eth_wei"]
    for row in megapools:
        if not _verify_megapool_row(
            row,
            collateral_shortfall_eth_wei=shortfall,
            cl_source_schema=cl_schema,
        ):
            return False
    if megapools != sorted(megapools, key=megapool_forecast_sort_key):
        return False

    summary = report["summary"]
    if not isinstance(summary, Mapping) or set(summary) != _SUMMARY_KEYS:
        return False

    sum_to_user = sum(int(r["total_exiting_to_user_eth_wei"], 10) for r in megapools)
    agg_retained = min(sum_to_user, shortfall)
    agg_swept = max(0, sum_to_user - shortfall)
    earliest_cl_row = next(
        (r for r in megapools if r["cl_earliest_unlock_utc_timestamp_s"] is not None),
        None,
    )
    expected_summary: dict[str, Any] = {
        "abi_version": abi_version,
        "tracked_megapool_count": len(megapools),
        "megapools_with_exiting_validators": sum(
            1 for r in megapools if int(r["exiting_validator_count"]) > 0
        ),
        "total_active_validator_count": sum(int(r["active_validator_count"]) for r in megapools),
        "total_exiting_validator_count": sum(int(r["exiting_validator_count"]) for r in megapools),
        "total_locked_validator_count": sum(int(r["locked_validator_count"]) for r in megapools),
        "total_megapool_eth_balance_wei": str(
            sum(int(r["eth_balance_wei"], 10) for r in megapools)
        ),
        "total_megapool_user_capital_wei": str(
            sum(int(r["user_capital_wei"], 10) for r in megapools)
        ),
        "total_megapool_node_bond_wei": str(sum(int(r["node_bond_wei"], 10) for r in megapools)),
        "total_megapool_debt_wei": str(sum(int(r["debt_wei"], 10) for r in megapools)),
        "total_exiting_to_node_eth_wei": str(
            sum(int(r["total_exiting_to_node_eth_wei"], 10) for r in megapools)
        ),
        "total_exiting_to_user_eth_wei": str(sum_to_user),
        "total_exiting_debt_repaid_eth_wei": str(
            sum(int(r["total_exiting_debt_repaid_eth_wei"], 10) for r in megapools)
        ),
        "collateral_shortfall_eth_wei": str(shortfall),
        "aggregate_retained_burnable_eth_wei": str(agg_retained),
        "aggregate_swept_to_deposit_pool_eth_wei": str(agg_swept),
        "remaining_collateral_shortfall_after_exits_wei": str(max(0, shortfall - sum_to_user)),
        "aggregate_bypasses_deposit_pool_queue": agg_swept == 0 and sum_to_user > 0,
        "queue_total_demand_wei": str(cb_vals["queue_total_demand_wei"]),
        "queue_deficit_to_excess_wei": str(cb_vals["queue_deficit_to_excess_wei"]),
        "no_exclusive_window_epochs": ps_vals["no_exclusive_window_epochs"],
        "no_exclusive_window_seconds": ps_vals["no_exclusive_window_seconds"],
        "shortfall_delay_epochs": ps_vals["shortfall_delay_epochs"],
        "time_before_dissolve_seconds": ps_vals["time_before_dissolve_seconds"],
        "dual_deep_2tx_zone_megapool_count": sum(
            1 for r in megapools if r["single_exit_regime_band"] == REGIME_DUAL_DEEP_2TX_ZONE
        ),
        "ekubo_direct_zone_megapool_count": sum(
            1 for r in megapools if r["single_exit_regime_band"] == REGIME_EKUBO_DIRECT_ZONE
        ),
        "below_min_profitable_megapool_count": sum(
            1 for r in megapools if r["single_exit_regime_band"] == REGIME_BELOW_MIN_PROFITABLE
        ),
        "earliest_cl_megapool": (
            None if earliest_cl_row is None else str(earliest_cl_row["megapool"])
        ),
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
    for key, expected_val in expected_summary.items():
        actual_val = summary[key]
        if type(actual_val) is not type(expected_val) or actual_val != expected_val:
            return False
    return True


# ---------------------------------------------------------------------------
# Zero-float audit-ready Markdown renderer
# ---------------------------------------------------------------------------


def _fmt_wei_eth(wei: int) -> str:
    whole, rem = divmod(wei, WAD)
    frac6 = (rem * 1_000_000) // WAD
    if wei > 0 and whole == 0 and frac6 == 0:
        return f"{wei} wei"
    return f"{whole:,}.{frac6:06d} ETH"


def _fmt_wad_pct(wad: int) -> str:
    # 1e18 WAD == 100.0000%, so percent_x10000 = (wad * 1_000_000) // WAD
    pct_x10000 = (wad * 1_000_000) // WAD
    whole, frac = divmod(pct_x10000, 10_000)
    return f"{whole}.{frac:04d}%"


def _fmt_duration_seconds(seconds: int | None) -> str:
    if seconds is None:
        return "N/A"
    if seconds == 0:
        return "0s"
    days, rem = divmod(seconds, 86_400)
    hours, rem = divmod(rem, 3_600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if secs or not parts:
        parts.append(f"{secs}s")
    return " ".join(parts)


def render_saturn_exit_settlement_forecast_markdown(report: Mapping[str, Any]) -> str:
    """Render a deterministic, zero-float audit-ready Markdown summary for a verified forecast."""
    if not verify_saturn_exit_settlement_forecast_report(report):
        raise ValueError("cannot render unverified Saturn exit-settlement forecast report")

    prov = report["provenance"]
    rs = report["rocket_storage"]
    ps = report["protocol_settings"]
    cb = report["collateral_buffer"]
    dpq = report["deposit_pool_queue"]
    summary = report["summary"]
    megapools = report["megapools"]

    dp_node_fmt = (
        "N/A"
        if dpq["deposit_pool_node_balance_wei"] is None
        else (
            f"`{_fmt_wei_eth(int(dpq['deposit_pool_node_balance_wei'], 10))}` "
            f"(`{dpq['deposit_pool_node_balance_wei']}` wei)"
        )
    )

    rem_shortfall_fmt = _fmt_wei_eth(
        int(summary["remaining_collateral_shortfall_after_exits_wei"], 10)
    )
    lines: list[str] = [
        "# Rocket Pool Saturn-1 Megapool Exit-Settlement & Collateral-Buffer Forecast",
        "",
        (
            f"> **Non-Authority Lock**: `shadow_only={report['shadow_only']}`, "
            f"`observation_only={report['observation_only']}`, "
            f"`execution_eligible={report['execution_eligible']}`, "
            f"`release_permitted={report['release_permitted']}`, "
            f"`promotion_evaluated={report['promotion_evaluated']}`, "
            f"`counts_toward_direct_5bps_gate={report['counts_toward_direct_5bps_gate']}`, "
            f"`rpc_cost_usd_micros={report['rpc_cost_usd_micros']}` (`USD 0`)."
        ),
        "",
        "## Provenance & RocketStorage ABI Classification",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Schema | `{report['schema']}` |",
        f"| Report SHA-256 | `{report['report_sha256']}` |",
        f"| Binding SHA-256 | `{prov['forecast_binding_sha256']}` |",
        f"| Capture Mode / RPC Calls | `{prov['capture_mode']}` / `{prov['el_requests_used']}` |",
        f"| Block Number / UTC | `{prov['block_number']:,}` / `{prov['block_utc']}` |",
        f"| Block Hash | `{prov['block_hash']}` |",
        f"| ABI Version | **`{rs['abi_version']}`** (`is_v14_6arg={rs['is_v14_6arg']}`) |",
        f"| RocketDepositPool | `{rs['rocket_deposit_pool_address']}` |",
        f"| RocketMinipoolQueue | `{rs['rocket_minipool_queue_address']}` |",
        f"| RocketMegapoolManager | `{rs['rocket_megapool_manager_address']}` |",
        f"| BeaconStateVerifier | `{rs['beacon_state_verifier_address']}` |",
        (
            f"| CL Source Join | `{prov['cl_source_schema'] or 'none'}` "
            f"(`{prov['cl_source_sha256'] or 'N/A'}`) |"
        ),
        "",
        "## rETH Collateral Buffer & DepositPool Queue Conservation (0-wei Verified)",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        (
            f"| rETH Total Supply ETH Value | "
            f"`{_fmt_wei_eth(int(cb['reth_total_supply_eth_value_wei'], 10))}` |"
        ),
        (
            f"| Target Collateral Rate | "
            f"`{_fmt_wad_pct(int(cb['target_collateral_rate_wad'], 10))}` "
            f"(`{cb['target_collateral_rate_wad']}` WAD) |"
        ),
        (
            f"| Target Collateral Buffer | "
            f"`{_fmt_wei_eth(int(cb['target_collateral_eth_wei'], 10))}` |"
        ),
        (
            f"| rETH Contract Direct ETH | "
            f"`{_fmt_wei_eth(int(cb['reth_contract_eth_balance_wei'], 10))}` "
            f"(`{cb['reth_contract_eth_balance_wei']}` wei) |"
        ),
        (
            f"| **Collateral Shortfall (Direct Burnable Headroom)** | "
            f"**`{_fmt_wei_eth(int(cb['collateral_shortfall_eth_wei'], 10))}`** |"
        ),
        (
            f"| rETH Total Collateral (Immediately Burnable) | "
            f"`{_fmt_wei_eth(int(cb['reth_total_collateral_wei'], 10))}` "
            f"(conservation `{cb['reth_total_collateral_conservation_verified']}`) |"
        ),
        f"| DepositPool Balance | `{_fmt_wei_eth(int(dpq['deposit_pool_balance_wei'], 10))}` |",
        f"| DepositPool Node Balance | {dp_node_fmt} |",
        (
            f"| Minipool Queue Effective Capacity | "
            f"`{_fmt_wei_eth(int(dpq['minipool_queue_effective_capacity_wei'], 10))}` |"
        ),
        (
            f"| Megapool Queue Requested Total (`deposit.pool.requested.total`) | "
            f"`{_fmt_wei_eth(int(dpq['requested_total_wei'], 10))}` |"
        ),
        (
            f"| **Total Queue Demand** | "
            f"**`{_fmt_wei_eth(int(dpq['queue_total_demand_wei'], 10))}`** |"
        ),
        (
            f"| DepositPool Excess Balance | "
            f"`{_fmt_wei_eth(int(dpq['deposit_pool_excess_balance_wei'], 10))}` "
            f"(identity `{dpq['deposit_pool_excess_identity_verified']}`) |"
        ),
        (
            f"| Queue Deficit to Excess | "
            f"`{_fmt_wei_eth(int(dpq['queue_deficit_to_excess_wei'], 10))}` "
            f"(queue-locked `{dpq['deposit_pool_is_queue_locked']}`) |"
        ),
        "",
        "## Saturn-1 Protocol Settlement Timing Windows",
        "",
        "| Parameter | Value |",
        "| --- | --- |",
        (
            f"| NO Exclusive Window (`getUserDistributeDelay`) | "
            f"`{ps['no_exclusive_window_epochs']:,}` epochs "
            f"(`{_fmt_duration_seconds(ps['no_exclusive_window_seconds'])}`, "
            f"`{ps['no_exclusive_window_seconds']:,}` s) |"
        ),
        (
            f"| Shortfall Permissionless Delay (`getUserDistributeDelayWithShortfall`) | "
            f"`{ps['shortfall_delay_epochs']:,}` epochs "
            f"(`{_fmt_duration_seconds(ps['shortfall_delay_seconds'])}`, "
            f"`{ps['shortfall_delay_seconds']:,}` s) |"
        ),
        (
            f"| Time Before Dissolve (`getTimeBeforeDissolve`) | "
            f"`{_fmt_duration_seconds(ps['time_before_dissolve_seconds'])}` "
            f"(`{ps['time_before_dissolve_seconds']:,}` s) |"
        ),
        (
            f"| Deposits / Assignments Enabled | "
            f"`{ps['deposit_enabled']}` / `{ps['assign_deposits_enabled']}` |"
        ),
        "",
        "## Aggregate Exit-Settlement Forecast",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        (
            f"| Tracked Megapools (Exiting) | "
            f"`{summary['tracked_megapool_count']}` "
            f"(`{summary['megapools_with_exiting_validators']}`) |"
        ),
        (
            f"| Active / Exiting / Locked Validators | "
            f"`{summary['total_active_validator_count']:,}` / "
            f"**`{summary['total_exiting_validator_count']:,}`** / "
            f"`{summary['total_locked_validator_count']:,}` |"
        ),
        (
            f"| **Total Exiting `toUser` Principal** | "
            f"**`{_fmt_wei_eth(int(summary['total_exiting_to_user_eth_wei'], 10))}`** |"
        ),
        (
            f"| Total Exiting `toNode` Refund | "
            f"`{_fmt_wei_eth(int(summary['total_exiting_to_node_eth_wei'], 10))}` |"
        ),
        (
            f"| **Aggregate Retained Directly in rETH (Burnable)** | "
            f"**`{_fmt_wei_eth(int(summary['aggregate_retained_burnable_eth_wei'], 10))}`** |"
        ),
        (
            f"| Aggregate Swept to DepositPool | "
            f"`{_fmt_wei_eth(int(summary['aggregate_swept_to_deposit_pool_eth_wei'], 10))}` |"
        ),
        f"| Remaining Collateral Shortfall After Exits | `{rem_shortfall_fmt}` |",
        (
            f"| **Bypasses DepositPool Queue** | "
            f"**`{summary['aggregate_bypasses_deposit_pool_queue']}`** |"
        ),
        (
            f"| Regime Bands (`dual_2tx` / `ekubo_direct` / `below_min`) | "
            f"`{summary['dual_deep_2tx_zone_megapool_count']}` / "
            f"`{summary['ekubo_direct_zone_megapool_count']}` / "
            f"`{summary['below_min_profitable_megapool_count']}` |"
        ),
        (
            f"| Earliest CL Unlock | `{summary['earliest_cl_megapool'] or 'N/A'}` at "
            f"`{summary['earliest_cl_unlock_utc'] or 'N/A'}` "
            f"(`{_fmt_duration_seconds(summary['earliest_cl_seconds_until_unlock'])}`) |"
        ),
        "",
        "## Per-Megapool Exit-Settlement Forecast",
        "",
    ]

    if megapools:
        lines.extend(
            [
                (
                    "| Megapool | Active / Exiting | Debt | Per-Exit `toUser` | Total `toUser` | "
                    "Retained Burnable | Swept to DP | Bypasses Queue | Regime Band | "
                    "CL Unlock UTC |"
                ),
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- | --- |",
            ]
        )
        lines.extend(
            f"| `{row['megapool']}` | "
            f"`{row['active_validator_count']}` / `{row['exiting_validator_count']}` | "
            f"`{_fmt_wei_eth(int(row['debt_wei'], 10))}` | "
            f"`{_fmt_wei_eth(int(row['per_validator_to_user_eth_wei'], 10))}` | "
            f"`{_fmt_wei_eth(int(row['total_exiting_to_user_eth_wei'], 10))}` | "
            f"`{_fmt_wei_eth(int(row['cumulative_retained_burnable_eth_wei'], 10))}` | "
            f"`{_fmt_wei_eth(int(row['cumulative_swept_to_deposit_pool_eth_wei'], 10))}` | "
            f"`{row['bypasses_deposit_pool_queue']}` | "
            f"`{row['single_exit_regime_band']}` | "
            f"`{row['cl_earliest_unlock_utc'] or 'N/A'}` |"
            for row in megapools
        )
    else:
        lines.append("_No tracked Saturn-1 Megapools._")

    lines.append("")
    return "\n".join(lines)


__all__ = [
    "ABI_VERSION_SET",
    "ABI_VERSION_UPGRADED_CHECK_V141_GLOAS",
    "ABI_VERSION_V14_6ARG",
    "ALLOWED_FORECAST_RPC_METHODS",
    "CAPTURE_MODES",
    "CAPTURE_MODE_LIVE_EL_PROBE",
    "CAPTURE_MODE_OFFLINE_SNAPSHOT",
    "CHAIN_ID",
    "CL_SOURCE_SCHEMAS",
    "DISCLAIMER",
    "EPOCH_SECONDS",
    "EXIT_SETTLEMENT_FORECAST_SCHEMA",
    "KEY_BEACON_STATE_VERIFIER",
    "KEY_DEPOSIT_POOL_REQUESTED_TOTAL",
    "KEY_ROCKET_DAO_SETTINGS_DEPOSIT",
    "KEY_ROCKET_DAO_SETTINGS_MEGAPOOL",
    "KEY_ROCKET_DAO_SETTINGS_NETWORK",
    "KEY_ROCKET_DEPOSIT_POOL",
    "KEY_ROCKET_MEGAPOOL_MANAGER",
    "KEY_ROCKET_MINIPOOL_QUEUE",
    "LIVE_EVIDENCE_STAGE_SEQUENCE",
    "LIVE_FORECAST_EXPECTED_REQUESTS",
    "MAX_LIVE_FORECAST_REQUESTS",
    "MIN_LIVE_FORECAST_REQUESTS",
    "MULTICALL3_ADDRESS",
    "REGIME_BAND_SET",
    "REGIME_BELOW_MIN_PROFITABLE",
    "REGIME_DUAL_DEEP_2TX_THRESHOLD_WEI",
    "REGIME_DUAL_DEEP_2TX_ZONE",
    "REGIME_EKUBO_DIRECT_THRESHOLD_WEI",
    "REGIME_EKUBO_DIRECT_ZONE",
    "RETH_TOKEN_ADDRESS",
    "ROCKET_STORAGE_ADDRESS",
    "ROCKET_STORAGE_CONTRACT_NAMES",
    "SATURN_DEFAULT_TO_USER_PER_VAL_WEI",
    "SATURN_REDUCED_NODE_BOND_WEI",
    "V14_BEACON_STATE_VERIFIER_ADDRESS",
    "V14_ROCKET_MEGAPOOL_MANAGER_ADDRESS",
    "VALIDATOR_DEPOSIT_BALANCE_WEI",
    "WAD",
    "CapitalDispersalResult",
    "ElMulticallDecodeError",
    "StrictJsonError",
    "build_exit_settlement_batch1_calls",
    "build_exit_settlement_batch2_calls",
    "build_saturn_exit_settlement_forecast_report",
    "calculate_saturn_capital_dispersal",
    "classify_megapool_abi_version",
    "classify_single_exit_regime_band",
    "compute_forecast_binding_sha256",
    "decode_exit_settlement_batch1_result",
    "decode_exit_settlement_batch2_result",
    "encode_exit_settlement_batch1_calldata",
    "encode_exit_settlement_batch2_calldata",
    "encode_reth_get_eth_value_calldata",
    "encode_rocket_storage_get_address_bytes",
    "encode_rocket_storage_get_uint_calldata",
    "extract_cl_unlock_context",
    "megapool_forecast_sort_key",
    "render_saturn_exit_settlement_forecast_markdown",
    "seal_saturn_exit_settlement_forecast_report",
    "simulate_megapool_exit_settlement",
    "strict_json_loads",
    "verify_saturn_exit_settlement_forecast_report",
]
