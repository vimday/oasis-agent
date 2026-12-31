"""Zero-RPC, pure-integer Saturn-1 Beacon + Execution Unlock Calendar State Machine & Verifier.

Consumes a sealed Wave 49 ``oasis.reth-saturn-exit-unlock-probe.v1`` execution-layer probe and a
sealed Wave 50 ``oasis.reth-beacon-unlock-countdown.v1`` Beacon-layer validator countdown probe
(plus an optional earlier ``oasis.reth-saturn-unlock-calendar.v1`` snapshot) to construct a
deterministic, fail-closed unlock calendar, adaptive read-only polling schedule, and monotonic
state-transition diff across Rocket Pool Saturn-1 Megapool unlock windows.

Lifecycle states (exact pure-integer rules, ranked by operational urgency):
1. ``execution_unlocked_callable``: ``exiting_validator_count == 0`` and
   ``pending_protocol_share_eth_wei > 0`` (shadow observation trigger).
2. ``beacon_withdrawable_awaiting_final_proof``: ``exiting_validator_count > 0`` on the execution
   layer while ALL exiting validators are resolved and already have
   ``withdrawable_epoch <= head_epoch`` (``seconds_until_unlock == 0``) — the pre-unlock transient
   window before ``final_balance_distributed`` clears the ``Pending validator exit`` lock.
3. ``imminent_window_lt_24h``: ``exiting_validator_count > 0`` and
   ``0 < seconds_until_unlock <= 86_400``.
4. ``exiting_scheduled``: ``exiting_validator_count > 0``, ``slashed_validator_count == 0``, and
   ``seconds_until_unlock > 86_400``.
5. ``slashed_long_delay``: ``exiting_validator_count > 0``, ``slashed_validator_count > 0``, and
   ``seconds_until_unlock > 86_400`` (``max_withdrawable_epoch > head_epoch``).
6. ``unknown_far_future``: ``exiting_validator_count > 0`` with any ``FAR_FUTURE_EPOCH`` validator,
   zero resolved Beacon validators, or incomplete pubkey capture at ``seconds_until_unlock == 0``.
7. ``distributed_or_drained``: ``exiting_validator_count == 0`` and
   ``pending_protocol_share_eth_wei == 0``.

Hard safety invariants:
- Zero network, zero RPC (``rpc_cost_usd_micros: 0``), zero ``.env`` reads, zero private keys,
  zero signing, zero broadcasts.
- 100% pure Python ``int`` accounting and verification (ZERO ``float``, ZERO ``assert``).
- Locked non-authority flags: ``shadow_only: True``, ``execution_eligible: False``,
  ``release_permitted: False``, ``promotion_evaluated: False``,
  ``counts_toward_direct_5bps_gate: False``.
- Strict cross-artifact SHA-256 verification
  (``beacon_countdown.provenance.exit_unlocks_sha256 == exit_unlocks.report_sha256``) by default,
  relaxable only via explicit ``allow_independent_snapshots=True``.
- Monotonic transition verification (``head_slot >= prev.head_slot``) and full canonical
  ``report_sha256`` sealing & fail-closed self-verification.
"""

import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Final, NoReturn

from oasis_agent.models.common import canonical_json, sha256_hex

CALENDAR_SCHEMA: Final[str] = "oasis.reth-saturn-unlock-calendar.v1"
EXIT_UNLOCKS_SCHEMA: Final[str] = "oasis.reth-saturn-exit-unlock-probe.v1"
BEACON_COUNTDOWN_SCHEMA: Final[str] = "oasis.reth-beacon-unlock-countdown.v1"
SATURN_SCAN_SCHEMA: Final[str] = "oasis.reth-saturn-inflow-scan.v1"

CHAIN_ID: Final[int] = 1
RETH_TOKEN_ADDRESS: Final[str] = "0xae78736cd615f374d3085123a210448e74fc6393"
MULTICALL3_ADDRESS: Final[str] = "0xca11bde05977b3631167028862be2a173976ca11"
ZERO_ADDRESS: Final[str] = "0x0000000000000000000000000000000000000000"
ZERO_HASH32: Final[str] = "0x" + "0" * 64
ZERO_PUBKEY48: Final[str] = "0x" + "0" * 96

# Canonical Ethereum Mainnet Beacon Chain constants.
SLOTS_PER_EPOCH: Final[int] = 32
SECONDS_PER_SLOT: Final[int] = 12
FAR_FUTURE_EPOCH: Final[int] = (1 << 64) - 1
UINT64_MAX: Final[int] = (1 << 64) - 1
JS_MAX_SAFE_INT: Final[int] = (1 << 53) - 1
MAX_FINITE_EPOCH: Final[int] = 100_000_000_000
MAINNET_GENESIS_TIME: Final[int] = 1_606_824_023
MAINNET_GENESIS_VALIDATORS_ROOT: Final[str] = (
    "0x4b363db94e286120d76eb905340fdd4e54bfe9f06bf33ff6cf5ad27f511bfe95"
)

# Pure-integer economic & gas constants (Wave 48 empirical Megapool 1d gas).
WAD: Final[int] = 10**18
GWEI: Final[int] = 10**9
MILLIGWEI_WEI: Final[int] = 10**6  # 1 gwei_x1000 = 10**6 wei
BPS_SCALE: Final[int] = 10_000
BREAKEVEN_SPREAD_BPS: Final[int] = 100
VELOCITY_BLOCK_WINDOW: Final[int] = 1_000

EMPIRICAL_MEGAPOOL_DISTRIBUTE_GAS: Final[int] = 154_142
EMPIRICAL_INVENTORY_0D_BURN_GAS: Final[int] = 147_104
DEFAULT_MEGAPOOL_1D_GAS: Final[int] = (
    EMPIRICAL_MEGAPOOL_DISTRIBUTE_GAS + EMPIRICAL_INVENTORY_0D_BURN_GAS
)  # 301_246
MIN_MEGAPOOL_1D_GAS: Final[int] = 1
MAX_MEGAPOOL_1D_GAS: Final[int] = 5_000_000

# Cadence windows & polling intervals (pure integer seconds).
SECONDS_24H: Final[int] = 86_400
SECONDS_7D: Final[int] = 604_800
POLL_INTERVAL_TRANSIENT_OR_UNLOCKED_S: Final[int] = 12
POLL_INTERVAL_LT_24H_S: Final[int] = 300
POLL_INTERVAL_24H_TO_7D_S: Final[int] = 3_600
POLL_INTERVAL_GT_7D_S: Final[int] = 21_600
POLL_INTERVAL_DRAINED_S: Final[int] = 86_400

# Safe pure-integer accrual projection clamps.
DEFAULT_MAX_PROJECTION_HORIZON_SECONDS: Final[int] = 30 * SECONDS_24H  # 2_592_000s (30 days)
MAX_ALLOWED_PROJECTION_HORIZON_SECONDS: Final[int] = 365 * SECONDS_24H
DEFAULT_MAX_PROJECTED_ADDITIONAL_ETH_WEI: Final[int] = 10 * WAD
MAX_ALLOWED_PROJECTED_ADDITIONAL_ETH_WEI: Final[int] = 1_000 * WAD

NONE_SECONDS_SORT_SENTINEL: Final[int] = 10**18
MAX_TRACKED_MEGAPOOLS: Final[int] = 256
MAX_VALIDATORS_PER_MEGAPOOL: Final[int] = 10_000
MAX_LOOKBACK_BLOCKS: Final[int] = 20_000
MAX_MEGAPOOL_GAS_COST: Final[int] = 1_000_000
MAX_VALIDATOR_BATCH_EXIT: Final[int] = 256
MAX_PUBKEYS_PER_MEGAPOOL: Final[int] = 256
MAX_VALIDATOR_BATCH_BEACON: Final[int] = 128

# Lifecycle states in exact operational urgency order.
STATE_EXECUTION_UNLOCKED_CALLABLE: Final[str] = "execution_unlocked_callable"
STATE_BEACON_WITHDRAWABLE_AWAITING_FINAL_PROOF: Final[str] = (
    "beacon_withdrawable_awaiting_final_proof"
)
STATE_IMMINENT_WINDOW_LT_24H: Final[str] = "imminent_window_lt_24h"
STATE_EXITING_SCHEDULED: Final[str] = "exiting_scheduled"
STATE_SLASHED_LONG_DELAY: Final[str] = "slashed_long_delay"
STATE_UNKNOWN_FAR_FUTURE: Final[str] = "unknown_far_future"
STATE_DISTRIBUTED_OR_DRAINED: Final[str] = "distributed_or_drained"

LIFECYCLE_STATES_ORDERED: Final[tuple[str, ...]] = (
    STATE_EXECUTION_UNLOCKED_CALLABLE,
    STATE_BEACON_WITHDRAWABLE_AWAITING_FINAL_PROOF,
    STATE_IMMINENT_WINDOW_LT_24H,
    STATE_EXITING_SCHEDULED,
    STATE_SLASHED_LONG_DELAY,
    STATE_UNKNOWN_FAR_FUTURE,
    STATE_DISTRIBUTED_OR_DRAINED,
)
LIFECYCLE_STATE_SET: Final[frozenset[str]] = frozenset(LIFECYCLE_STATES_ORDERED)
LOCKED_LIFECYCLE_STATES: Final[frozenset[str]] = frozenset(
    {
        STATE_BEACON_WITHDRAWABLE_AWAITING_FINAL_PROOF,
        STATE_IMMINENT_WINDOW_LT_24H,
        STATE_EXITING_SCHEDULED,
        STATE_SLASHED_LONG_DELAY,
        STATE_UNKNOWN_FAR_FUTURE,
    }
)
UNLOCKED_LIFECYCLE_STATES: Final[frozenset[str]] = frozenset(
    {
        STATE_EXECUTION_UNLOCKED_CALLABLE,
        STATE_DISTRIBUTED_OR_DRAINED,
    }
)
_LIFECYCLE_URGENCY_RANK: Final[dict[str, int]] = {
    state: idx for idx, state in enumerate(LIFECYCLE_STATES_ORDERED)
}

# Alert levels from lowest to highest urgency.
ALERT_INFO: Final[str] = "info"
ALERT_WATCH: Final[str] = "watch"
ALERT_IMMINENT: Final[str] = "imminent"
ALERT_TRANSIENT_AWAITING_PROOF: Final[str] = "transient_awaiting_proof"
ALERT_UNLOCKED_SHADOW_TRIGGER: Final[str] = "unlocked_shadow_trigger"

ALERT_LEVELS_LOW_TO_HIGH: Final[tuple[str, ...]] = (
    ALERT_INFO,
    ALERT_WATCH,
    ALERT_IMMINENT,
    ALERT_TRANSIENT_AWAITING_PROOF,
    ALERT_UNLOCKED_SHADOW_TRIGGER,
)
ALERT_LEVEL_SET: Final[frozenset[str]] = frozenset(ALERT_LEVELS_LOW_TO_HIGH)
_ALERT_URGENCY_RANK: Final[dict[str, int]] = {
    level: idx for idx, level in enumerate(ALERT_LEVELS_LOW_TO_HIGH)
}

# Upstream enum allowlists (aligned 100% with Wave 49 & Wave 50 probes).
EXIT_WATCH_STATUSES: Final[frozenset[str]] = frozenset(
    {"unlocked_callable", "exit_locked", "unlocked_swept", "idle"}
)
EXIT_ALLOWED_METHODS: Final[frozenset[str]] = frozenset(
    {"eth_chainId", "eth_getBlockByNumber", "eth_call", "eth_getLogs"}
)
BEACON_STATE_IDS: Final[frozenset[str]] = frozenset({"finalized", "head"})
BEACON_VALIDATOR_STATUSES: Final[frozenset[str]] = frozenset(
    {
        "pending_initialized",
        "pending_queued",
        "active_ongoing",
        "active_exiting",
        "active_slashed",
        "exited_unslashed",
        "exited_slashed",
        "withdrawal_possible",
        "withdrawal_done",
    }
)
BEACON_READINESS_STATES: Final[frozenset[str]] = frozenset(
    {
        "already_unlocked",
        "ready_now",
        "imminent_lt_24h",
        "near_lt_7d",
        "delayed_gt_7d",
        "delayed_slashed",
        "unknown_far_future",
    }
)
_BEACON_ALLOWED_ENDPOINTS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("GET", "/eth/v1/beacon/genesis"),
        ("GET", "/eth/v1/beacon/headers/head"),
        ("POST", "/eth/v1/beacon/states/finalized/validators"),
        ("POST", "/eth/v1/beacon/states/head/validators"),
    }
)

DISCLAIMER: Final[str] = (
    "Read-only shadow unlock calendar & transition verifier: derives deterministic scheduling "
    "and alert levels strictly from sealed offline execution and Beacon snapshots with zero RPC "
    "calls. Any accrual projections are explicitly labeled projection_only and are not realized "
    "on-chain rewards. Grants zero signing, broadcast, release, or trading authority."
)

# Regex patterns for fail-closed validation.
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_LOWER_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{40}$")
_LOWER_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_LOWER_PUBKEY48_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{96}$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_SIGNED_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|-?[1-9][0-9]*)$")

# Upstream Wave 49 & Wave 50 key sets.
_EXIT_REPORT_KEYS: Final[frozenset[str]] = frozenset(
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
_EXIT_PROVENANCE_KEYS: Final[frozenset[str]] = frozenset(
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
_EXIT_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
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
_EXIT_WATCHED_KEYS: Final[frozenset[str]] = frozenset(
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
_EXIT_VALIDATOR_KEYS: Final[frozenset[str]] = frozenset(
    {
        "validator_id",
        "pubkey_hex",
        "exiting",
        "locked",
        "exit_balance",
        "withdrawable_epoch",
    }
)
_EXIT_EVENT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "block_number",
        "log_index",
        "tx_hash",
        "megapool_address",
        "eth_deposited_wei",
        "same_tx_burn_bundled",
    }
)
_EXIT_EVIDENCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "id",
        "stage",
        "method",
        "status_code",
        "request_sha256",
        "response_sha256",
    }
)

_BEACON_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "provenance",
        "summary",
        "megapools",
        "evidence",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
        "report_sha256",
    }
)
_BEACON_PROVENANCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "chain_id",
        "beacon_url_redacted",
        "state_id",
        "genesis_time",
        "genesis_validators_root",
        "slots_per_epoch",
        "seconds_per_slot",
        "head_slot",
        "head_epoch",
        "head_root",
        "head_timestamp_s",
        "exit_unlocks_schema",
        "exit_unlocks_sha256",
        "exit_unlocks_block_number",
        "exit_unlocks_block_hash",
        "validator_batch_size",
        "requests_used",
        "rpc_cost_usd_micros",
        "evidence_count",
        "evidence_digest_sha256",
    }
)
_BEACON_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "megapools_tracked",
        "validators_requested",
        "validators_resolved",
        "slashed_validators_total",
        "ready_for_final_balance_total",
        "far_future_validators_total",
        "megapools_ready_now",
        "megapools_imminent_lt_24h",
        "megapools_near_lt_7d",
        "megapools_delayed_slashed",
        "megapools_delayed_gt_7d",
        "megapools_unknown_far_future",
        "total_locked_protocol_share_eth_wei",
        "ready_now_protocol_share_eth_wei",
        "imminent_24h_protocol_share_eth_wei",
    }
)
_BEACON_MEGAPOOL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "address",
        "node_address",
        "watch_status",
        "protocol_share_eth_wei",
        "distributable_balance_wei",
        "exiting_validator_count",
        "exiting_pubkeys_captured",
        "exiting_validators_resolved",
        "all_exiting_pubkeys_resolved",
        "status_counts",
        "slashed_count",
        "ready_for_final_balance_count",
        "far_future_exit_count",
        "total_validator_balance_gwei",
        "max_withdrawable_epoch",
        "earliest_unlock_slot",
        "epochs_until_unlock",
        "seconds_until_unlock",
        "earliest_unlock_timestamp_s",
        "unlock_readiness",
        "validators",
    }
)
_BEACON_VALIDATOR_KEYS: Final[frozenset[str]] = frozenset(
    {
        "validator_id",
        "pubkey_hex",
        "beacon_index",
        "status",
        "balance_gwei",
        "effective_balance_gwei",
        "withdrawal_credentials",
        "withdrawal_credentials_verified",
        "slashed",
        "activation_epoch",
        "exit_epoch",
        "withdrawable_epoch",
        "ready_for_final_balance",
        "epochs_until_withdrawable",
        "withdrawable_slot",
        "seconds_until_withdrawable",
        "withdrawable_timestamp_s",
    }
)
_BEACON_EVIDENCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "id",
        "stage",
        "method",
        "endpoint",
        "status_code",
        "request_sha256",
        "response_sha256",
    }
)

# Output calendar schema key sets (strict exact-set validation).
_CALENDAR_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "disclaimer",
        "provenance",
        "parameters",
        "schedule",
        "summary",
        "megapools",
        "transitions",
        "rpc_cost_usd_micros",
        "shadow_only",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
        "report_sha256",
    }
)
_CALENDAR_PROVENANCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "chain_id",
        "rpc_cost_usd_micros",
        "exit_unlocks_schema",
        "exit_unlocks_sha256",
        "exit_unlocks_file_sha256",
        "exit_unlocks_block_number",
        "exit_unlocks_block_hash",
        "exit_unlocks_block_timestamp",
        "exit_unlocks_base_fee_per_gas_wei",
        "beacon_countdown_schema",
        "beacon_countdown_sha256",
        "beacon_countdown_file_sha256",
        "beacon_state_id",
        "beacon_genesis_time",
        "beacon_genesis_validators_root",
        "beacon_source_exit_unlocks_sha256",
        "beacon_source_exit_unlocks_block_number",
        "beacon_head_slot",
        "beacon_head_epoch",
        "beacon_head_root",
        "beacon_head_timestamp_s",
        "beacon_head_utc",
        "allow_independent_snapshots",
        "snapshots_strictly_linked",
        "previous_calendar_schema",
        "previous_calendar_sha256",
        "previous_calendar_file_sha256",
        "previous_head_slot",
        "previous_head_epoch",
        "previous_head_timestamp_s",
        "previous_exit_unlocks_block_number",
    }
)
_CALENDAR_PARAMETERS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "megapool_1d_gas",
        "breakeven_spread_bps",
        "accrual_projection_enabled",
        "max_projection_horizon_seconds",
        "max_projected_additional_eth_wei",
        "poll_interval_gt_7d_s",
        "poll_interval_24h_to_7d_s",
        "poll_interval_lt_24h_s",
        "poll_interval_transient_or_unlocked_s",
        "poll_interval_drained_s",
    }
)
_CALENDAR_SCHEDULE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "global_alert_level",
        "recommended_next_poll_seconds",
        "recommended_next_poll_timestamp_s",
        "recommended_next_poll_utc",
        "next_unlock_window",
    }
)
_NEXT_UNLOCK_WINDOW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "address",
        "lifecycle_state",
        "alert_level",
        "earliest_unlock_timestamp_s",
        "earliest_unlock_utc",
        "seconds_until_unlock",
        "max_withdrawable_epoch",
        "exiting_validator_count",
        "slashed_validator_count",
        "pending_protocol_share_eth_wei",
        "current_locked_protocol_share_eth_wei",
        "projected_protocol_share_at_unlock_wei",
        "current_breakeven_base_fee_gwei_x1000",
        "recommended_poll_interval_s",
    }
)
_CALENDAR_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "megapools_tracked",
        "active_megapools_count",
        "state_counts",
        "alert_level_counts",
        "total_exiting_validators",
        "total_resolved_validators",
        "total_slashed_validators",
        "total_validators_ready_for_final_balance",
        "total_far_future_validators",
        "total_pending_protocol_share_eth_wei",
        "total_locked_protocol_share_eth_wei",
        "total_callable_protocol_share_eth_wei",
        "total_projected_additional_protocol_share_wei",
        "total_projected_protocol_share_at_unlock_wei",
        "global_alert_level",
        "recommended_next_poll_seconds",
        "recommended_next_poll_utc",
    }
)
_CALENDAR_MEGAPOOL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "address",
        "node_address",
        "execution_watch_status",
        "beacon_unlock_readiness",
        "lifecycle_state",
        "alert_level",
        "recommended_poll_interval_s",
        "pending_protocol_share_eth_wei",
        "current_locked_protocol_share_eth_wei",
        "current_callable_protocol_share_eth_wei",
        "distributable_balance_wei",
        "eth_balance_wei",
        "protocol_share_per_1000_blocks_wei",
        "projected_additional_protocol_share_wei",
        "projected_protocol_share_at_unlock_wei",
        "accrual_projection",
        "megapool_1d_gas",
        "current_breakeven_base_fee_wei",
        "current_breakeven_base_fee_gwei_x1000",
        "exiting_validator_count",
        "locked_validator_count",
        "validator_count",
        "exiting_pubkeys_captured",
        "exiting_validators_resolved",
        "all_exiting_pubkeys_resolved",
        "slashed_validator_count",
        "validators_ready_for_final_balance",
        "far_future_validator_count",
        "max_withdrawable_epoch",
        "earliest_unlock_slot",
        "epochs_until_unlock",
        "seconds_until_unlock",
        "earliest_unlock_timestamp_s",
        "earliest_unlock_utc",
        "tracked_validator_states",
    }
)
_ACCRUAL_PROJECTION_KEYS: Final[frozenset[str]] = frozenset(
    {
        "projection_only",
        "enabled",
        "remaining_blocks_estimate",
        "effective_blocks_used",
        "clamped",
        "projected_additional_protocol_share_wei",
        "projected_protocol_share_at_unlock_wei",
    }
)
_TRACKED_VALIDATOR_STATE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "validator_id",
        "pubkey_hex",
        "beacon_index",
        "status",
        "slashed",
        "withdrawable_epoch",
        "ready_for_final_balance",
    }
)
_TRANSITIONS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "previous_calendar_sha256",
        "previous_head_slot",
        "current_head_slot",
        "elapsed_slots",
        "elapsed_seconds",
        "elapsed_execution_blocks",
        "state_changes",
        "newly_ready_for_final_balance_validators",
        "newly_unlocked_megapools",
        "newly_slashed_validators",
        "added_megapools",
        "removed_megapools",
        "total_protocol_share_delta_wei",
        "total_locked_protocol_share_delta_wei",
        "countdown_drift_detected",
        "countdown_drifts",
    }
)
_STATE_CHANGE_KEYS: Final[frozenset[str]] = frozenset({"megapool", "from_state", "to_state"})
_VALIDATOR_EVENT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "megapool",
        "validator_id",
        "pubkey_hex",
        "beacon_index",
        "status",
        "withdrawable_epoch",
    }
)
_COUNTDOWN_DRIFT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "megapool",
        "previous_max_withdrawable_epoch",
        "current_max_withdrawable_epoch",
        "epoch_delta",
    }
)


# ---------------------------------------------------------------------------
# Scalar, authority, formatting, and pure-integer math helpers
# ---------------------------------------------------------------------------


class StrictJsonError(ValueError):
    """Raised when a JSON document violates the strict integer-only, unique-key contract."""


def _unique_json_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise StrictJsonError(f"duplicate JSON field: {key!r}")
        result[key] = value
    return result


def _reject_json_number(_: str) -> NoReturn:
    raise StrictJsonError("nonstandard or floating-point JSON number")


def strict_json_loads(raw: bytes) -> object:
    """Parse UTF-8 JSON while rejecting duplicate keys, floats, and NaN/Infinity."""
    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_json_pairs,
            parse_constant=_reject_json_number,
            parse_float=_reject_json_number,
        )
    except StrictJsonError:
        raise
    except (UnicodeDecodeError, ValueError) as exc:
        raise StrictJsonError(f"invalid JSON: {type(exc).__name__}") from exc


def _authority_flags() -> dict[str, bool]:
    return {
        "shadow_only": True,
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


def _ceil_div(numerator: int, denominator: int) -> int:
    if numerator <= 0:
        return 0
    return (numerator + denominator - 1) // denominator


def format_utc_timestamp(ts_s: int) -> str:
    """Format an integer Unix timestamp (seconds) as canonical ISO-8601 UTC string."""
    if not _is_pos_int(ts_s):
        raise ValueError("timestamp must be a positive integer")
    return datetime.fromtimestamp(ts_s, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_breakeven_base_fee_wei(protocol_share_eth_wei: int, gas_cost: int) -> int:
    """Return exact integer ``(protocol_share_eth_wei * 100) // (10_000 * gas_cost)``."""
    if not _is_nonneg_int(protocol_share_eth_wei) or not _is_pos_int(gas_cost):
        raise ValueError("protocol_share_eth_wei must be >= 0 and gas_cost must be >= 1")
    return (protocol_share_eth_wei * BREAKEVEN_SPREAD_BPS) // (BPS_SCALE * gas_cost)


def compute_breakeven_base_fee_gwei_x1000(protocol_share_eth_wei: int, gas_cost: int) -> int:
    """Return exact integer breakeven base fee in milligwei (``gwei * 1000``)."""
    return compute_breakeven_base_fee_wei(protocol_share_eth_wei, gas_cost) // MILLIGWEI_WEI


def _verify_withdrawal_credentials_for_megapool(
    withdrawal_credentials: str, megapool_address: str
) -> bool:
    if not _is_lower_hash32(withdrawal_credentials) or not _is_lower_addr(megapool_address):
        return False
    addr_hex = megapool_address[2:]
    return withdrawal_credentials in (
        f"0x01{'0' * 22}{addr_hex}",
        f"0x02{'0' * 22}{addr_hex}",
    )


def _compute_validator_ready_and_countdown(
    *,
    status: str,
    withdrawable_epoch: int,
    head_slot: int,
    head_epoch: int,
    genesis_time: int,
) -> dict[str, Any]:
    ready = status in ("withdrawal_possible", "withdrawal_done") or (
        withdrawable_epoch != FAR_FUTURE_EPOCH and withdrawable_epoch <= head_epoch
    )
    if withdrawable_epoch == FAR_FUTURE_EPOCH:
        return {
            "ready_for_final_balance": ready,
            "epochs_until_withdrawable": None,
            "withdrawable_slot": None,
            "seconds_until_withdrawable": None,
            "withdrawable_timestamp_s": None,
        }
    epochs_until = max(0, withdrawable_epoch - head_epoch)
    w_slot = withdrawable_epoch * SLOTS_PER_EPOCH
    secs_until = max(0, w_slot - head_slot) * SECONDS_PER_SLOT
    w_ts = genesis_time + w_slot * SECONDS_PER_SLOT
    return {
        "ready_for_final_balance": ready,
        "epochs_until_withdrawable": epochs_until,
        "withdrawable_slot": w_slot,
        "seconds_until_withdrawable": secs_until,
        "withdrawable_timestamp_s": w_ts,
    }


# ---------------------------------------------------------------------------
# Fail-closed verifiers for Wave 49 & Wave 50 input artifacts (self-contained)
# ---------------------------------------------------------------------------


def _classify_exit_watch_status(
    *,
    current_exiting: int,
    reth_rewards_wei: int,
    baseline_exiting: int | None,
) -> str:
    if current_exiting > 0:
        return "exit_locked"
    if reth_rewards_wei > 0:
        return "unlocked_callable"
    if baseline_exiting is not None and baseline_exiting > 0:
        return "unlocked_swept"
    return "idle"


def _exit_watched_sort_key(row: Mapping[str, Any]) -> tuple[int, int, int, str]:
    status = str(row["status"])
    rank = 0 if status == "unlocked_callable" else 1 if status == "exit_locked" else 2
    return (
        rank,
        int(row["exiting_validator_count"]),
        -int(row["protocol_share_eth_wei"]),
        str(row["address"]),
    )


def _verify_exit_validator_list(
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
        if not isinstance(item, Mapping) or set(item) != _EXIT_VALIDATOR_KEYS:
            return None
        vid = item["validator_id"]
        pk = item["pubkey_hex"]
        is_exiting = item["exiting"]
        is_locked = item["locked"]
        if (
            not _is_nonneg_int(vid)
            or vid >= validator_count
            or vid <= prev_vid
            or type(is_exiting) is not bool
            or type(is_locked) is not bool
            or not (is_exiting or is_locked)
            or not _is_nonneg_dec_str(item["exit_balance"])
            or not _is_nonneg_dec_str(item["withdrawable_epoch"])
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


def verify_saturn_exit_unlock_input(payload: object) -> bool:
    """Fail-closed verifier for Wave 49 ``oasis.reth-saturn-exit-unlock-probe.v1`` inputs."""
    if not isinstance(payload, Mapping) or _contains_float(payload):
        return False
    if _has_unlocked_nested_authority(payload):
        return False
    if set(payload) != _EXIT_REPORT_KEYS or payload["schema"] != EXIT_UNLOCKS_SCHEMA:
        return False
    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        if payload[flag] is not False:
            return False
    report_sha = payload["report_sha256"]
    if not _is_sha256(report_sha):
        return False
    body = {k: v for k, v in payload.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != report_sha:
        return False

    prov = payload["provenance"]
    evidence = payload["evidence"]
    if not isinstance(prov, Mapping) or set(prov) != _EXIT_PROVENANCE_KEYS:
        return False
    rpc_url = prov["rpc_url_redacted"]
    block_number = prov["block_number"]
    block_hash = prov["block_hash"]
    block_ts = prov["block_timestamp"]
    mp_gas = prov["megapool_gas_cost"]
    val_batch = prov["validator_batch_size"]
    max_pk = prov["max_pubkeys_per_megapool"]
    requests_used = prov["requests_used"]
    ev_count = prov["evidence_count"]
    ev_digest = prov["evidence_digest_sha256"]
    if (
        type(prov["chain_id"]) is not int
        or prov["chain_id"] != CHAIN_ID
        or type(rpc_url) is not str
        or not rpc_url.startswith("https://")
        or any(ch.isspace() or ch in "?#@" for ch in rpc_url)
        or prov["reth_address"] != RETH_TOKEN_ADDRESS
        or prov["multicall3_address"] != MULTICALL3_ADDRESS
        or not _is_nonneg_int(block_number)
        or not _is_lower_hash32(block_hash)
        or block_hash == ZERO_HASH32
        or not _is_pos_int(block_ts)
        or not _is_nonneg_dec_str(prov["base_fee_per_gas_wei"])
        or type(mp_gas) is not int
        or not (1 <= mp_gas <= MAX_MEGAPOOL_GAS_COST)
        or type(val_batch) is not int
        or not (1 <= val_batch <= MAX_VALIDATOR_BATCH_EXIT)
        or type(max_pk) is not int
        or not (0 <= max_pk <= MAX_PUBKEYS_PER_MEGAPOOL)
        or not _is_pos_int(requests_used)
        or type(prov["rpc_cost_usd_micros"]) is not int
        or prov["rpc_cost_usd_micros"] != 0
        or not _is_pos_int(ev_count)
        or ev_count != requests_used
        or not _is_sha256(ev_digest)
    ):
        return False

    base_fields = (
        prov["baseline_scan_schema"],
        prov["baseline_scan_sha256"],
        prov["baseline_block_number"],
        prov["baseline_block_hash"],
    )
    if all(item is None for item in base_fields):
        baseline_block_number: int | None = None
    elif all(item is not None for item in base_fields):
        base_blk = prov["baseline_block_number"]
        base_hash = prov["baseline_block_hash"]
        if (
            prov["baseline_scan_schema"] != SATURN_SCAN_SCHEMA
            or not _is_sha256(prov["baseline_scan_sha256"])
            or not _is_nonneg_int(base_blk)
            or base_blk > block_number
            or not _is_lower_hash32(base_hash)
            or base_hash == ZERO_HASH32
            or (base_blk == block_number and base_hash != block_hash)
        ):
            return False
        baseline_block_number = base_blk
    else:
        return False

    log_from = prov["log_from_block"]
    log_to = prov["log_to_block"]
    log_span = prov["log_scan_blocks"]
    if not _is_nonneg_int(log_span) or log_span > MAX_LOOKBACK_BLOCKS:
        return False
    if log_span == 0:
        if log_from is not None or log_to is not None:
            return False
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
            return False
        checked_log_from = log_from
        checked_log_to = log_to

    if not isinstance(evidence, list) or len(evidence) != ev_count:
        return False
    for expected_id, entry in enumerate(evidence, start=1):
        if not isinstance(entry, Mapping) or set(entry) != _EXIT_EVIDENCE_KEYS:
            return False
        if (
            type(entry["id"]) is not int
            or entry["id"] != expected_id
            or type(entry["stage"]) is not str
            or not entry["stage"].strip()
            or entry["method"] not in EXIT_ALLOWED_METHODS
            or not _is_nonneg_int(entry["status_code"])
            or not _is_sha256(entry["request_sha256"])
            or not _is_sha256(entry["response_sha256"])
        ):
            return False
    if sha256_hex(canonical_json(evidence)) != ev_digest:
        return False

    summary = payload["summary"]
    watched = payload["watched_megapools"]
    unlock_events = payload["unlock_events"]
    if (
        not isinstance(summary, Mapping)
        or set(summary) != _EXIT_SUMMARY_KEYS
        or not isinstance(watched, list)
        or not isinstance(unlock_events, list)
        or len(watched) > MAX_TRACKED_MEGAPOOLS
        or (not watched and log_span != 0)
    ):
        return False

    seen_addrs: set[str] = set()
    prev_sort: tuple[int, int, int, str] | None = None
    still_locked = 0
    unlocked_callable = 0
    unlocked_swept = 0
    total_exiting = 0
    total_pubkeys = 0
    locked_dist_sum = 0
    locked_proto_sum = 0
    callable_proto_sum = 0
    total_proto_delta = 0

    for row in watched:
        if not isinstance(row, Mapping) or set(row) != _EXIT_WATCHED_KEYS:
            return False
        addr = row["address"]
        node_addr = row["node_address"]
        val_cnt = row["validator_count"]
        active_cnt = row["active_validator_count"]
        exiting_cnt = row["exiting_validator_count"]
        locked_cnt = row["locked_validator_count"]
        gas_cost = row["gas_cost"]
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
            or not _is_nonneg_dec_str(row["eth_balance_wei"])
            or not _is_nonneg_dec_str(row["distributable_balance_wei"])
            or not _is_nonneg_dec_str(row["protocol_share_eth_wei"])
            or not _is_nonneg_dec_str(row["refund_value_wei"])
            or not _is_nonneg_int(active_cnt)
            or not _is_nonneg_int(val_cnt)
            or val_cnt > MAX_VALIDATORS_PER_MEGAPOOL
            or not _is_nonneg_int(exiting_cnt)
            or not _is_nonneg_int(locked_cnt)
            or active_cnt > val_cnt
            or exiting_cnt > val_cnt
            or locked_cnt > val_cnt
            or not _is_nonneg_dec_str(row["debt_wei"])
            or type(gas_cost) is not int
            or gas_cost != mp_gas
            or not _is_nonneg_dec_str(row["breakeven_base_fee_wei"])
            or type(status) is not str
            or status not in EXIT_WATCH_STATUSES
            or type(unlocked_flag) is not bool
        ):
            return False

        eth_wei = int(row["eth_balance_wei"], 10)
        dist_wei = int(row["distributable_balance_wei"], 10)
        proto_wei = int(row["protocol_share_eth_wei"], 10)
        if not (0 <= proto_wei <= dist_wei <= eth_wei):
            return False
        if int(row["breakeven_base_fee_wei"], 10) != compute_breakeven_base_fee_wei(
            proto_wei, gas_cost
        ):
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
            if (
                baseline_block_number is None
                or not _is_pos_int(base_exit)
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
            if (
                int(pend_delta_s, 10) != exp_pend_delta
                or int(proto_delta_s, 10) != exp_proto_delta
                or exit_delta != exiting_cnt - base_exit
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

        if status != _classify_exit_watch_status(
            current_exiting=exiting_cnt,
            reth_rewards_wei=proto_wei,
            baseline_exiting=checked_base_exit,
        ):
            return False
        pk_cnt = _verify_exit_validator_list(
            row["exiting_validators"],
            validator_count=val_cnt,
            exiting_validator_count=exiting_cnt,
            locked_validator_count=locked_cnt,
            max_pubkeys_per_megapool=max_pk,
        )
        if pk_cnt is None:
            return False

        sort_key = _exit_watched_sort_key(row)
        if prev_sort is not None and not (prev_sort < sort_key):
            return False
        prev_sort = sort_key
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

    if log_span == 0 and unlock_events:
        return False
    prev_ev_key: tuple[int, int] | None = None
    bundled_burns = 0
    for ev in unlock_events:
        if not isinstance(ev, Mapping) or set(ev) != _EXIT_EVENT_KEYS:
            return False
        ev_blk = ev["block_number"]
        ev_log_idx = ev["log_index"]
        if (
            not _is_nonneg_int(ev_blk)
            or not _is_nonneg_int(ev_log_idx)
            or checked_log_from is None
            or checked_log_to is None
            or not (checked_log_from <= ev_blk <= checked_log_to)
            or not _is_lower_hash32(ev["tx_hash"])
            or ev["tx_hash"] == ZERO_HASH32
            or not _is_lower_addr(ev["megapool_address"])
            or ev["megapool_address"] not in seen_addrs
            or not _is_nonneg_dec_str(ev["eth_deposited_wei"])
            or type(ev["same_tx_burn_bundled"]) is not bool
        ):
            return False
        ev_key = (ev_blk, ev_log_idx)
        if prev_ev_key is not None and not (prev_ev_key < ev_key):
            return False
        prev_ev_key = ev_key
        if ev["same_tx_burn_bundled"]:
            bundled_burns += 1

    expected_summary: dict[str, Any] = {
        "watched_count": len(watched),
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


def _classify_beacon_readiness(
    *,
    exiting_validator_count: int,
    resolved_count: int,
    far_future_exit_count: int,
    all_exiting_pubkeys_resolved: bool,
    epochs_until_unlock: int | None,
    seconds_until_unlock: int | None,
    slashed_count: int,
) -> str:
    if exiting_validator_count == 0:
        return "already_unlocked"
    if (
        resolved_count == 0
        or far_future_exit_count > 0
        or epochs_until_unlock is None
        or seconds_until_unlock is None
    ):
        return "unknown_far_future"
    if epochs_until_unlock == 0 and all_exiting_pubkeys_resolved:
        return "ready_now"
    if seconds_until_unlock <= SECONDS_24H:
        return "imminent_lt_24h"
    if seconds_until_unlock <= SECONDS_7D:
        return "near_lt_7d"
    if slashed_count > 0:
        return "delayed_slashed"
    return "delayed_gt_7d"


def _beacon_megapool_sort_key(row: Mapping[str, Any]) -> tuple[int, int, int, str]:
    readiness = str(row["unlock_readiness"])
    rank = (
        0
        if readiness == "ready_now"
        else 1
        if readiness == "imminent_lt_24h"
        else 2
        if readiness == "near_lt_7d"
        else 3
        if readiness == "delayed_gt_7d"
        else 4
        if readiness == "delayed_slashed"
        else 5
    )
    secs = row["seconds_until_unlock"]
    secs_key = NONE_SECONDS_SORT_SENTINEL if secs is None else int(secs)
    return (rank, secs_key, -int(str(row["protocol_share_eth_wei"]), 10), str(row["address"]))


def verify_beacon_unlock_countdown_input(payload: object) -> bool:
    """Fail-closed verifier for Wave 50 ``oasis.reth-beacon-unlock-countdown.v1`` inputs."""
    if not isinstance(payload, Mapping) or _contains_float(payload):
        return False
    if _has_unlocked_nested_authority(payload):
        return False
    if set(payload) != _BEACON_REPORT_KEYS or payload["schema"] != BEACON_COUNTDOWN_SCHEMA:
        return False
    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        if payload[flag] is not False:
            return False
    report_sha = payload["report_sha256"]
    if not _is_sha256(report_sha):
        return False
    body = {k: v for k, v in payload.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != report_sha:
        return False

    prov = payload["provenance"]
    evidence = payload["evidence"]
    if not isinstance(prov, Mapping) or set(prov) != _BEACON_PROVENANCE_KEYS:
        return False
    beacon_url = prov["beacon_url_redacted"]
    state_id = prov["state_id"]
    genesis_time = prov["genesis_time"]
    head_slot = prov["head_slot"]
    head_epoch = prov["head_epoch"]
    head_ts = prov["head_timestamp_s"]
    val_batch = prov["validator_batch_size"]
    requests_used = prov["requests_used"]
    ev_count = prov["evidence_count"]
    ev_digest = prov["evidence_digest_sha256"]
    if (
        type(prov["chain_id"]) is not int
        or prov["chain_id"] != CHAIN_ID
        or type(beacon_url) is not str
        or not beacon_url.startswith("https://")
        or any(ch.isspace() or ch in "?#@" for ch in beacon_url)
        or type(state_id) is not str
        or state_id not in BEACON_STATE_IDS
        or type(genesis_time) is not int
        or genesis_time != MAINNET_GENESIS_TIME
        or prov["genesis_validators_root"] != MAINNET_GENESIS_VALIDATORS_ROOT
        or type(prov["slots_per_epoch"]) is not int
        or prov["slots_per_epoch"] != SLOTS_PER_EPOCH
        or type(prov["seconds_per_slot"]) is not int
        or prov["seconds_per_slot"] != SECONDS_PER_SLOT
        or not _is_nonneg_int(head_slot)
        or head_slot > MAX_FINITE_EPOCH * SLOTS_PER_EPOCH
        or not _is_nonneg_int(head_epoch)
        or head_epoch != head_slot // SLOTS_PER_EPOCH
        or not _is_lower_hash32(prov["head_root"])
        or prov["head_root"] == ZERO_HASH32
        or not _is_pos_int(head_ts)
        or head_ts != genesis_time + head_slot * SECONDS_PER_SLOT
        or prov["exit_unlocks_schema"] != EXIT_UNLOCKS_SCHEMA
        or not _is_sha256(prov["exit_unlocks_sha256"])
        or not _is_nonneg_int(prov["exit_unlocks_block_number"])
        or not _is_lower_hash32(prov["exit_unlocks_block_hash"])
        or prov["exit_unlocks_block_hash"] == ZERO_HASH32
        or type(val_batch) is not int
        or not (1 <= val_batch <= MAX_VALIDATOR_BATCH_BEACON)
        or type(requests_used) is not int
        or requests_used < 2
        or type(prov["rpc_cost_usd_micros"]) is not int
        or prov["rpc_cost_usd_micros"] != 0
        or type(ev_count) is not int
        or ev_count != requests_used
        or not _is_sha256(ev_digest)
    ):
        return False

    if not isinstance(evidence, list) or len(evidence) != ev_count:
        return False
    expected_val_ep = f"/eth/v1/beacon/states/{state_id}/validators"
    for expected_id, entry in enumerate(evidence, start=1):
        if not isinstance(entry, Mapping) or set(entry) != _BEACON_EVIDENCE_KEYS:
            return False
        method = entry["method"]
        endpoint = entry["endpoint"]
        if (
            type(entry["id"]) is not int
            or entry["id"] != expected_id
            or type(entry["stage"]) is not str
            or not entry["stage"].strip()
            or (method, endpoint) not in _BEACON_ALLOWED_ENDPOINTS
            or (expected_id == 1 and (method, endpoint) != ("GET", "/eth/v1/beacon/genesis"))
            or (expected_id == 2 and (method, endpoint) != ("GET", "/eth/v1/beacon/headers/head"))
            or (expected_id >= 3 and (method, endpoint) != ("POST", expected_val_ep))
            or type(entry["status_code"]) is not int
            or entry["status_code"] != 200
            or not _is_sha256(entry["request_sha256"])
            or not _is_sha256(entry["response_sha256"])
        ):
            return False
    if sha256_hex(canonical_json(evidence)) != ev_digest:
        return False

    summary = payload["summary"]
    megapools = payload["megapools"]
    if (
        not isinstance(summary, Mapping)
        or set(summary) != _BEACON_SUMMARY_KEYS
        or not isinstance(megapools, list)
        or len(megapools) > MAX_TRACKED_MEGAPOOLS
    ):
        return False

    seen_addrs: set[str] = set()
    seen_pubkeys: set[str] = set()
    prev_sort: tuple[int, int, int, str] | None = None
    validators_requested = 0
    validators_resolved = 0
    slashed_total = 0
    ready_total = 0
    far_future_total = 0
    ready_now_cnt = 0
    imminent_cnt = 0
    near_cnt = 0
    delayed_slashed_cnt = 0
    delayed_gt_7d_cnt = 0
    unknown_far_future_cnt = 0
    locked_proto_sum = 0
    ready_now_proto_sum = 0
    imminent_proto_sum = 0

    for row in megapools:
        if not isinstance(row, Mapping) or set(row) != _BEACON_MEGAPOOL_KEYS:
            return False
        addr = row["address"]
        node_addr = row["node_address"]
        watch_status = row["watch_status"]
        exiting_cnt = row["exiting_validator_count"]
        captured_cnt = row["exiting_pubkeys_captured"]
        resolved_cnt = row["exiting_validators_resolved"]
        all_resolved = row["all_exiting_pubkeys_resolved"]
        status_counts = row["status_counts"]
        slashed_cnt = row["slashed_count"]
        ready_cnt = row["ready_for_final_balance_count"]
        far_future_cnt = row["far_future_exit_count"]
        readiness = row["unlock_readiness"]
        validators = row["validators"]
        if (
            not _is_lower_addr(addr)
            or addr == ZERO_ADDRESS
            or addr in seen_addrs
            or (
                node_addr is not None
                and (not _is_lower_addr(node_addr) or node_addr == ZERO_ADDRESS)
            )
            or type(watch_status) is not str
            or watch_status not in EXIT_WATCH_STATUSES
            or not _is_nonneg_dec_str(row["protocol_share_eth_wei"])
            or not _is_nonneg_dec_str(row["distributable_balance_wei"])
            or not _is_nonneg_int(exiting_cnt)
            or exiting_cnt > MAX_VALIDATORS_PER_MEGAPOOL
            or not _is_nonneg_int(captured_cnt)
            or not _is_nonneg_int(resolved_cnt)
            or not (0 <= resolved_cnt <= captured_cnt <= exiting_cnt)
            or type(all_resolved) is not bool
            or all_resolved is not (resolved_cnt == exiting_cnt)
            or not isinstance(status_counts, Mapping)
            or not _is_nonneg_int(slashed_cnt)
            or not _is_nonneg_int(ready_cnt)
            or not _is_nonneg_int(far_future_cnt)
            or not _is_nonneg_dec_str(row["total_validator_balance_gwei"])
            or type(readiness) is not str
            or readiness not in BEACON_READINESS_STATES
            or not isinstance(validators, list)
            or len(validators) != resolved_cnt
        ):
            return False

        proto_wei = int(row["protocol_share_eth_wei"], 10)
        dist_wei = int(row["distributable_balance_wei"], 10)
        if proto_wei > dist_wei or (watch_status == "exit_locked") != (exiting_cnt > 0):
            return False

        prev_vid = -1
        exp_status_counts: dict[str, int] = {}
        exp_slashed = 0
        exp_ready = 0
        exp_far_future = 0
        exp_bal_gwei = 0
        finite_epochs: list[int] = []
        for item in validators:
            if not isinstance(item, Mapping) or set(item) != _BEACON_VALIDATOR_KEYS:
                return False
            vid = item["validator_id"]
            pk = item["pubkey_hex"]
            b_idx = item["beacon_index"]
            v_status = item["status"]
            wc = item["withdrawal_credentials"]
            slashed = item["slashed"]
            if (
                not _is_nonneg_int(vid)
                or vid >= MAX_VALIDATORS_PER_MEGAPOOL
                or vid <= prev_vid
                or not _is_lower_pubkey48(pk)
                or pk in seen_pubkeys
                or not _is_nonneg_int(b_idx)
                or b_idx > JS_MAX_SAFE_INT
                or type(v_status) is not str
                or v_status not in BEACON_VALIDATOR_STATUSES
                or not _is_nonneg_dec_str(item["balance_gwei"])
                or not _is_nonneg_dec_str(item["effective_balance_gwei"])
                or not _is_lower_hash32(wc)
                or item["withdrawal_credentials_verified"] is not True
                or not _verify_withdrawal_credentials_for_megapool(wc, addr)
                or type(slashed) is not bool
                or (v_status in ("active_slashed", "exited_slashed") and slashed is not True)
                or not _is_nonneg_dec_str(item["activation_epoch"])
                or not _is_nonneg_dec_str(item["exit_epoch"])
                or not _is_nonneg_dec_str(item["withdrawable_epoch"])
            ):
                return False
            bal_i = int(item["balance_gwei"], 10)
            eff_i = int(item["effective_balance_gwei"], 10)
            act_i = int(item["activation_epoch"], 10)
            exit_i = int(item["exit_epoch"], 10)
            w_i = int(item["withdrawable_epoch"], 10)
            if bal_i > UINT64_MAX or eff_i > UINT64_MAX:
                return False
            for ep_v in (act_i, exit_i, w_i):
                if ep_v > UINT64_MAX or (ep_v != FAR_FUTURE_EPOCH and ep_v > MAX_FINITE_EPOCH):
                    return False
            exp_cd = _compute_validator_ready_and_countdown(
                status=v_status,
                withdrawable_epoch=w_i,
                head_slot=head_slot,
                head_epoch=head_epoch,
                genesis_time=genesis_time,
            )
            for cd_k, cd_v in exp_cd.items():
                if item[cd_k] != cd_v or type(item[cd_k]) is not type(cd_v):
                    return False
            prev_vid = vid
            seen_pubkeys.add(pk)
            exp_status_counts[v_status] = exp_status_counts.get(v_status, 0) + 1
            if slashed:
                exp_slashed += 1
            if exp_cd["ready_for_final_balance"]:
                exp_ready += 1
            if w_i == FAR_FUTURE_EPOCH:
                exp_far_future += 1
            else:
                finite_epochs.append(w_i)
            exp_bal_gwei += bal_i

        ordered_counts = {k: exp_status_counts[k] for k in sorted(exp_status_counts)}
        if (
            dict(status_counts) != ordered_counts
            or list(status_counts.keys()) != sorted(ordered_counts.keys())
            or slashed_cnt != exp_slashed
            or ready_cnt != exp_ready
            or far_future_cnt != exp_far_future
            or int(row["total_validator_balance_gwei"], 10) != exp_bal_gwei
        ):
            return False

        if exiting_cnt == 0 or resolved_cnt == 0 or far_future_cnt > 0:
            exp_max_w: int | None = None
            exp_slot: int | None = None
            exp_epochs: int | None = None
            exp_secs: int | None = None
            exp_ts: int | None = None
        else:
            exp_max_w = max(finite_epochs)
            exp_slot = exp_max_w * SLOTS_PER_EPOCH
            exp_epochs = max(0, exp_max_w - head_epoch)
            exp_secs = max(0, exp_slot - head_slot) * SECONDS_PER_SLOT
            exp_ts = genesis_time + exp_slot * SECONDS_PER_SLOT

        for actual, expected in (
            (row["max_withdrawable_epoch"], exp_max_w),
            (row["earliest_unlock_slot"], exp_slot),
            (row["epochs_until_unlock"], exp_epochs),
            (row["seconds_until_unlock"], exp_secs),
            (row["earliest_unlock_timestamp_s"], exp_ts),
        ):
            if actual != expected or type(actual) is not type(expected):
                return False

        exp_readiness = _classify_beacon_readiness(
            exiting_validator_count=exiting_cnt,
            resolved_count=resolved_cnt,
            far_future_exit_count=far_future_cnt,
            all_exiting_pubkeys_resolved=all_resolved,
            epochs_until_unlock=exp_epochs,
            seconds_until_unlock=exp_secs,
            slashed_count=exp_slashed,
        )
        if readiness != exp_readiness:
            return False

        sort_key = _beacon_megapool_sort_key(row)
        if prev_sort is not None and not (prev_sort < sort_key):
            return False
        prev_sort = sort_key
        seen_addrs.add(addr)

        validators_requested += captured_cnt
        validators_resolved += resolved_cnt
        slashed_total += exp_slashed
        ready_total += exp_ready
        far_future_total += exp_far_future
        if exiting_cnt > 0:
            locked_proto_sum += proto_wei
        if readiness == "ready_now":
            ready_now_cnt += 1
            ready_now_proto_sum += proto_wei
        elif readiness == "imminent_lt_24h":
            imminent_cnt += 1
            imminent_proto_sum += proto_wei
        elif readiness == "near_lt_7d":
            near_cnt += 1
        elif readiness == "delayed_slashed":
            delayed_slashed_cnt += 1
        elif readiness == "delayed_gt_7d":
            delayed_gt_7d_cnt += 1
        elif readiness == "unknown_far_future":
            unknown_far_future_cnt += 1

    if requests_used != 2 + _ceil_div(validators_requested, val_batch):
        return False

    expected_summary: dict[str, Any] = {
        "megapools_tracked": len(megapools),
        "validators_requested": validators_requested,
        "validators_resolved": validators_resolved,
        "slashed_validators_total": slashed_total,
        "ready_for_final_balance_total": ready_total,
        "far_future_validators_total": far_future_total,
        "megapools_ready_now": ready_now_cnt,
        "megapools_imminent_lt_24h": imminent_cnt,
        "megapools_near_lt_7d": near_cnt,
        "megapools_delayed_slashed": delayed_slashed_cnt,
        "megapools_delayed_gt_7d": delayed_gt_7d_cnt,
        "megapools_unknown_far_future": unknown_far_future_cnt,
        "total_locked_protocol_share_eth_wei": str(locked_proto_sum),
        "ready_now_protocol_share_eth_wei": str(ready_now_proto_sum),
        "imminent_24h_protocol_share_eth_wei": str(imminent_proto_sum),
    }
    return dict(summary) == expected_summary


# ---------------------------------------------------------------------------
# Pure-integer lifecycle state machine, alert levels, cadence, and accrual
# ---------------------------------------------------------------------------


def classify_megapool_lifecycle_state(
    *,
    exiting_validator_count: int,
    pending_protocol_share_eth_wei: int,
    resolved_validator_count: int,
    all_exiting_pubkeys_resolved: bool,
    far_future_validator_count: int,
    slashed_validator_count: int,
    max_withdrawable_epoch: int | None,
    head_epoch: int,
    seconds_until_unlock: int | None,
) -> str:
    """Classify one Megapool into the exact 6+1 deterministic pure-integer lifecycle states."""
    if exiting_validator_count == 0:
        if pending_protocol_share_eth_wei > 0:
            return STATE_EXECUTION_UNLOCKED_CALLABLE
        return STATE_DISTRIBUTED_OR_DRAINED

    if (
        resolved_validator_count == 0
        or far_future_validator_count > 0
        or max_withdrawable_epoch is None
        or seconds_until_unlock is None
    ):
        return STATE_UNKNOWN_FAR_FUTURE

    if seconds_until_unlock == 0:
        if all_exiting_pubkeys_resolved and max_withdrawable_epoch <= head_epoch:
            return STATE_BEACON_WITHDRAWABLE_AWAITING_FINAL_PROOF
        return STATE_UNKNOWN_FAR_FUTURE

    if seconds_until_unlock <= SECONDS_24H:
        return STATE_IMMINENT_WINDOW_LT_24H

    if slashed_validator_count > 0 and max_withdrawable_epoch > head_epoch:
        return STATE_SLASHED_LONG_DELAY

    return STATE_EXITING_SCHEDULED


def determine_alert_level(
    *,
    lifecycle_state: str,
    seconds_until_unlock: int | None,
) -> str:
    """Map lifecycle state and countdown horizon to the exact 5-tier operational alert level."""
    if lifecycle_state == STATE_EXECUTION_UNLOCKED_CALLABLE:
        return ALERT_UNLOCKED_SHADOW_TRIGGER
    if lifecycle_state == STATE_BEACON_WITHDRAWABLE_AWAITING_FINAL_PROOF:
        return ALERT_TRANSIENT_AWAITING_PROOF
    if lifecycle_state == STATE_IMMINENT_WINDOW_LT_24H:
        return ALERT_IMMINENT
    if (
        lifecycle_state in (STATE_EXITING_SCHEDULED, STATE_SLASHED_LONG_DELAY)
        and seconds_until_unlock is not None
        and seconds_until_unlock <= SECONDS_7D
    ):
        return ALERT_WATCH
    return ALERT_INFO


def determine_recommended_poll_interval_s(
    *,
    lifecycle_state: str,
    seconds_until_unlock: int | None,
) -> int:
    """Map lifecycle state and countdown horizon to exact integer polling cadence (seconds)."""
    if lifecycle_state in (
        STATE_EXECUTION_UNLOCKED_CALLABLE,
        STATE_BEACON_WITHDRAWABLE_AWAITING_FINAL_PROOF,
    ):
        return POLL_INTERVAL_TRANSIENT_OR_UNLOCKED_S
    if lifecycle_state == STATE_DISTRIBUTED_OR_DRAINED:
        return POLL_INTERVAL_DRAINED_S
    if lifecycle_state == STATE_IMMINENT_WINDOW_LT_24H:
        return POLL_INTERVAL_LT_24H_S
    if (
        lifecycle_state in (STATE_EXITING_SCHEDULED, STATE_SLASHED_LONG_DELAY)
        and seconds_until_unlock is not None
    ):
        if seconds_until_unlock <= SECONDS_24H:
            return POLL_INTERVAL_LT_24H_S
        if seconds_until_unlock <= SECONDS_7D:
            return POLL_INTERVAL_24H_TO_7D_S
        return POLL_INTERVAL_GT_7D_S
    return POLL_INTERVAL_GT_7D_S


def compute_bounded_accrual_projection(
    *,
    pending_protocol_share_eth_wei: int,
    exiting_validator_count: int,
    seconds_until_unlock: int | None,
    velocity_per_1000_blocks_wei: int | None,
    accrual_projection_enabled: bool,
    max_projection_horizon_seconds: int,
    max_projected_additional_eth_wei: int,
) -> dict[str, Any]:
    """Compute bounded, pure-integer accrual projection explicitly marked projection_only."""
    if exiting_validator_count == 0 or seconds_until_unlock is None:
        remaining_blocks = 0
    else:
        remaining_blocks = seconds_until_unlock // SECONDS_PER_SLOT

    if (
        not accrual_projection_enabled
        or exiting_validator_count == 0
        or seconds_until_unlock is None
        or seconds_until_unlock == 0
        or velocity_per_1000_blocks_wei is None
        or velocity_per_1000_blocks_wei <= 0
    ):
        return {
            "projection_only": True,
            "enabled": accrual_projection_enabled,
            "remaining_blocks_estimate": remaining_blocks,
            "effective_blocks_used": 0,
            "clamped": False,
            "projected_additional_protocol_share_wei": "0",
            "projected_protocol_share_at_unlock_wei": str(pending_protocol_share_eth_wei),
        }

    max_horizon_blocks = max_projection_horizon_seconds // SECONDS_PER_SLOT
    effective_blocks = min(remaining_blocks, max_horizon_blocks)
    unclamped_additional = (
        velocity_per_1000_blocks_wei * remaining_blocks
    ) // VELOCITY_BLOCK_WINDOW
    horizon_additional = (velocity_per_1000_blocks_wei * effective_blocks) // VELOCITY_BLOCK_WINDOW
    projected_additional = min(horizon_additional, max_projected_additional_eth_wei)
    clamped = projected_additional < unclamped_additional
    projected_total = pending_protocol_share_eth_wei + projected_additional

    return {
        "projection_only": True,
        "enabled": True,
        "remaining_blocks_estimate": remaining_blocks,
        "effective_blocks_used": effective_blocks,
        "clamped": clamped,
        "projected_additional_protocol_share_wei": str(projected_additional),
        "projected_protocol_share_at_unlock_wei": str(projected_total),
    }


def megapool_calendar_sort_key(row: Mapping[str, Any]) -> tuple[int, int, int, str]:
    """Return exact operational-urgency sort key for a calendar Megapool row."""
    state = str(row["lifecycle_state"])
    urgency_rank = _LIFECYCLE_URGENCY_RANK[state]
    secs = row["seconds_until_unlock"]
    secs_key = NONE_SECONDS_SORT_SENTINEL if secs is None else int(secs)
    pending_wei = int(str(row["pending_protocol_share_eth_wei"]), 10)
    return (urgency_rank, secs_key, -pending_wei, str(row["address"]))


def _next_unlock_window_sort_key(row: Mapping[str, Any]) -> tuple[int, int, int, str]:
    state = str(row["lifecycle_state"])
    if state == STATE_EXECUTION_UNLOCKED_CALLABLE:
        tier = 0
    elif state == STATE_BEACON_WITHDRAWABLE_AWAITING_FINAL_PROOF:
        tier = 1
    elif row["seconds_until_unlock"] is not None:
        tier = 2
    else:
        tier = 3
    secs = row["seconds_until_unlock"]
    secs_key = 0 if tier in (0, 1) else (NONE_SECONDS_SORT_SENTINEL if secs is None else int(secs))
    pending_wei = int(str(row["pending_protocol_share_eth_wei"]), 10)
    return (tier, secs_key, -pending_wei, str(row["address"]))


def _build_schedule(
    *,
    megapools: Sequence[Mapping[str, Any]],
    head_timestamp_s: int,
) -> dict[str, Any]:
    if not megapools:
        global_alert = ALERT_INFO
        next_poll_s = POLL_INTERVAL_DRAINED_S
        next_window: dict[str, Any] | None = None
    else:
        global_alert = max(
            (str(m["alert_level"]) for m in megapools),
            key=lambda lvl: _ALERT_URGENCY_RANK[lvl],
        )
        active = [m for m in megapools if str(m["lifecycle_state"]) != STATE_DISTRIBUTED_OR_DRAINED]
        if active:
            next_poll_s = min(int(m["recommended_poll_interval_s"]) for m in active)
            soonest = min(active, key=_next_unlock_window_sort_key)
            next_window = {
                "address": str(soonest["address"]),
                "lifecycle_state": str(soonest["lifecycle_state"]),
                "alert_level": str(soonest["alert_level"]),
                "earliest_unlock_timestamp_s": soonest["earliest_unlock_timestamp_s"],
                "earliest_unlock_utc": soonest["earliest_unlock_utc"],
                "seconds_until_unlock": soonest["seconds_until_unlock"],
                "max_withdrawable_epoch": soonest["max_withdrawable_epoch"],
                "exiting_validator_count": int(soonest["exiting_validator_count"]),
                "slashed_validator_count": int(soonest["slashed_validator_count"]),
                "pending_protocol_share_eth_wei": str(soonest["pending_protocol_share_eth_wei"]),
                "current_locked_protocol_share_eth_wei": str(
                    soonest["current_locked_protocol_share_eth_wei"]
                ),
                "projected_protocol_share_at_unlock_wei": str(
                    soonest["projected_protocol_share_at_unlock_wei"]
                ),
                "current_breakeven_base_fee_gwei_x1000": int(
                    soonest["current_breakeven_base_fee_gwei_x1000"]
                ),
                "recommended_poll_interval_s": int(soonest["recommended_poll_interval_s"]),
            }
        else:
            next_poll_s = POLL_INTERVAL_DRAINED_S
            next_window = None

    next_poll_ts = head_timestamp_s + next_poll_s
    return {
        "global_alert_level": global_alert,
        "recommended_next_poll_seconds": next_poll_s,
        "recommended_next_poll_timestamp_s": next_poll_ts,
        "recommended_next_poll_utc": format_utc_timestamp(next_poll_ts),
        "next_unlock_window": next_window,
    }


def _build_summary(
    *,
    megapools: Sequence[Mapping[str, Any]],
    schedule: Mapping[str, Any],
) -> dict[str, Any]:
    state_counts = dict.fromkeys(LIFECYCLE_STATES_ORDERED, 0)
    alert_counts = dict.fromkeys(ALERT_LEVELS_LOW_TO_HIGH, 0)
    active_cnt = 0
    total_exiting = 0
    total_resolved = 0
    total_slashed = 0
    total_ready = 0
    total_far_future = 0
    total_pending_wei = 0
    total_locked_wei = 0
    total_callable_wei = 0
    total_proj_add_wei = 0
    total_proj_unlock_wei = 0

    for mp in megapools:
        st = str(mp["lifecycle_state"])
        al = str(mp["alert_level"])
        state_counts[st] += 1
        alert_counts[al] += 1
        if st != STATE_DISTRIBUTED_OR_DRAINED:
            active_cnt += 1
        total_exiting += int(mp["exiting_validator_count"])
        total_resolved += int(mp["exiting_validators_resolved"])
        total_slashed += int(mp["slashed_validator_count"])
        total_ready += int(mp["validators_ready_for_final_balance"])
        total_far_future += int(mp["far_future_validator_count"])
        total_pending_wei += int(str(mp["pending_protocol_share_eth_wei"]), 10)
        total_locked_wei += int(str(mp["current_locked_protocol_share_eth_wei"]), 10)
        total_callable_wei += int(str(mp["current_callable_protocol_share_eth_wei"]), 10)
        total_proj_add_wei += int(str(mp["projected_additional_protocol_share_wei"]), 10)
        total_proj_unlock_wei += int(str(mp["projected_protocol_share_at_unlock_wei"]), 10)

    return {
        "megapools_tracked": len(megapools),
        "active_megapools_count": active_cnt,
        "state_counts": state_counts,
        "alert_level_counts": alert_counts,
        "total_exiting_validators": total_exiting,
        "total_resolved_validators": total_resolved,
        "total_slashed_validators": total_slashed,
        "total_validators_ready_for_final_balance": total_ready,
        "total_far_future_validators": total_far_future,
        "total_pending_protocol_share_eth_wei": str(total_pending_wei),
        "total_locked_protocol_share_eth_wei": str(total_locked_wei),
        "total_callable_protocol_share_eth_wei": str(total_callable_wei),
        "total_projected_additional_protocol_share_wei": str(total_proj_add_wei),
        "total_projected_protocol_share_at_unlock_wei": str(total_proj_unlock_wei),
        "global_alert_level": str(schedule["global_alert_level"]),
        "recommended_next_poll_seconds": int(schedule["recommended_next_poll_seconds"]),
        "recommended_next_poll_utc": str(schedule["recommended_next_poll_utc"]),
    }


def _compute_transitions(
    *,
    previous_calendar: Mapping[str, Any],
    current_head_slot: int,
    current_head_root: str,
    current_head_timestamp_s: int,
    current_exit_block_number: int,
    current_exit_block_hash: str,
    current_megapools: Sequence[Mapping[str, Any]],
    current_summary: Mapping[str, Any],
) -> dict[str, Any]:
    prev_prov = previous_calendar["provenance"]
    prev_head_slot = int(prev_prov["beacon_head_slot"])
    prev_head_root = str(prev_prov["beacon_head_root"])
    prev_head_ts = int(prev_prov["beacon_head_timestamp_s"])
    prev_exit_blk = int(prev_prov["exit_unlocks_block_number"])
    prev_exit_hash = str(prev_prov["exit_unlocks_block_hash"])

    if current_head_slot < prev_head_slot:
        raise ValueError(
            f"non-monotonic Beacon head_slot: current {current_head_slot} < "
            f"previous {prev_head_slot}"
        )
    if current_head_slot == prev_head_slot and current_head_root != prev_head_root:
        raise ValueError(
            f"conflicting Beacon head_root at identical head_slot {current_head_slot}: "
            f"{prev_head_root} != {current_head_root}"
        )
    if current_exit_block_number < prev_exit_blk:
        raise ValueError(
            f"non-monotonic execution block_number: current {current_exit_block_number} < "
            f"previous {prev_exit_blk}"
        )
    if current_exit_block_number == prev_exit_blk and current_exit_block_hash != prev_exit_hash:
        raise ValueError(
            f"conflicting execution block_hash at identical block {current_exit_block_number}: "
            f"{prev_exit_hash} != {current_exit_block_hash}"
        )

    elapsed_slots = current_head_slot - prev_head_slot
    elapsed_seconds = current_head_timestamp_s - prev_head_ts
    elapsed_exec_blocks = current_exit_block_number - prev_exit_blk

    prev_by_addr: dict[str, Mapping[str, Any]] = {
        str(m["address"]): m for m in previous_calendar["megapools"]
    }
    curr_by_addr: dict[str, Mapping[str, Any]] = {str(m["address"]): m for m in current_megapools}

    common_addrs = sorted(set(prev_by_addr) & set(curr_by_addr))
    added_megapools = sorted(set(curr_by_addr) - set(prev_by_addr))
    removed_megapools = sorted(set(prev_by_addr) - set(curr_by_addr))

    state_changes: list[dict[str, str]] = []
    newly_unlocked: list[str] = []
    countdown_drifts: list[dict[str, Any]] = []

    for addr in common_addrs:
        prev_m = prev_by_addr[addr]
        curr_m = curr_by_addr[addr]
        from_state = str(prev_m["lifecycle_state"])
        to_state = str(curr_m["lifecycle_state"])
        if from_state != to_state:
            state_changes.append(
                {
                    "megapool": addr,
                    "from_state": from_state,
                    "to_state": to_state,
                }
            )
        if from_state in LOCKED_LIFECYCLE_STATES and to_state in UNLOCKED_LIFECYCLE_STATES:
            newly_unlocked.append(addr)

        if (
            int(prev_m["exiting_validator_count"]) > 0
            and int(curr_m["exiting_validator_count"]) > 0
        ):
            prev_ep = prev_m["max_withdrawable_epoch"]
            curr_ep = curr_m["max_withdrawable_epoch"]
            if prev_ep != curr_ep:
                ep_delta: int | None = (
                    None if prev_ep is None or curr_ep is None else int(curr_ep) - int(prev_ep)
                )
                countdown_drifts.append(
                    {
                        "megapool": addr,
                        "previous_max_withdrawable_epoch": prev_ep,
                        "current_max_withdrawable_epoch": curr_ep,
                        "epoch_delta": ep_delta,
                    }
                )

    prev_ready_keys: set[tuple[str, str]] = set()
    prev_slashed_keys: set[tuple[str, str]] = set()
    for addr, prev_m in prev_by_addr.items():
        for v in prev_m["tracked_validator_states"]:
            v_key = (addr, str(v["pubkey_hex"]))
            if v["ready_for_final_balance"] is True:
                prev_ready_keys.add(v_key)
            if v["slashed"] is True:
                prev_slashed_keys.add(v_key)

    newly_ready_vals: list[dict[str, Any]] = []
    newly_slashed_vals: list[dict[str, Any]] = []
    for addr in sorted(curr_by_addr):
        for v in curr_by_addr[addr]["tracked_validator_states"]:
            v_key = (addr, str(v["pubkey_hex"]))
            event_rec = {
                "megapool": addr,
                "validator_id": int(v["validator_id"]),
                "pubkey_hex": str(v["pubkey_hex"]),
                "beacon_index": int(v["beacon_index"]),
                "status": str(v["status"]),
                "withdrawable_epoch": str(v["withdrawable_epoch"]),
            }
            if v["ready_for_final_balance"] is True and v_key not in prev_ready_keys:
                newly_ready_vals.append(event_rec)
            if v["slashed"] is True and v_key not in prev_slashed_keys:
                newly_slashed_vals.append(event_rec)

    newly_ready_vals.sort(key=lambda e: (e["megapool"], e["validator_id"], e["pubkey_hex"]))
    newly_slashed_vals.sort(key=lambda e: (e["megapool"], e["validator_id"], e["pubkey_hex"]))

    prev_sum = previous_calendar["summary"]
    total_proto_delta = int(str(current_summary["total_pending_protocol_share_eth_wei"]), 10) - int(
        str(prev_sum["total_pending_protocol_share_eth_wei"]), 10
    )
    total_locked_delta = int(str(current_summary["total_locked_protocol_share_eth_wei"]), 10) - int(
        str(prev_sum["total_locked_protocol_share_eth_wei"]), 10
    )

    return {
        "previous_calendar_sha256": str(previous_calendar["report_sha256"]),
        "previous_head_slot": prev_head_slot,
        "current_head_slot": current_head_slot,
        "elapsed_slots": elapsed_slots,
        "elapsed_seconds": elapsed_seconds,
        "elapsed_execution_blocks": elapsed_exec_blocks,
        "state_changes": state_changes,
        "newly_ready_for_final_balance_validators": newly_ready_vals,
        "newly_unlocked_megapools": newly_unlocked,
        "newly_slashed_validators": newly_slashed_vals,
        "added_megapools": added_megapools,
        "removed_megapools": removed_megapools,
        "total_protocol_share_delta_wei": str(total_proto_delta),
        "total_locked_protocol_share_delta_wei": str(total_locked_delta),
        "countdown_drift_detected": bool(countdown_drifts),
        "countdown_drifts": countdown_drifts,
    }


# ---------------------------------------------------------------------------
# Sealing & main calendar builder
# ---------------------------------------------------------------------------


def seal_saturn_unlock_calendar_report(body: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` over all fields except ``report_sha256``."""
    stripped = {k: v for k, v in body.items() if k != "report_sha256"}
    if _contains_float(stripped):
        raise ValueError("cannot seal unlock calendar report containing floats")
    digest = sha256_hex(canonical_json(stripped))
    return {**stripped, "report_sha256": digest}


def _validate_calendar_params(
    *,
    megapool_1d_gas: int,
    accrual_projection_enabled: bool,
    max_projection_horizon_seconds: int,
    max_projected_additional_eth_wei: int,
    allow_independent_snapshots: bool,
    exit_unlocks_file_sha256: str | None,
    beacon_countdown_file_sha256: str | None,
    previous_calendar_file_sha256: str | None,
) -> None:
    if type(megapool_1d_gas) is not int or not (
        MIN_MEGAPOOL_1D_GAS <= megapool_1d_gas <= MAX_MEGAPOOL_1D_GAS
    ):
        raise ValueError(
            f"megapool_1d_gas must be an integer in {MIN_MEGAPOOL_1D_GAS}..{MAX_MEGAPOOL_1D_GAS}"
        )
    if type(accrual_projection_enabled) is not bool:
        raise TypeError("accrual_projection_enabled must be a strict bool")
    if type(allow_independent_snapshots) is not bool:
        raise TypeError("allow_independent_snapshots must be a strict bool")
    if type(max_projection_horizon_seconds) is not int or not (
        0 <= max_projection_horizon_seconds <= MAX_ALLOWED_PROJECTION_HORIZON_SECONDS
    ):
        raise ValueError(
            f"max_projection_horizon_seconds must be in 0..{MAX_ALLOWED_PROJECTION_HORIZON_SECONDS}"
        )
    if type(max_projected_additional_eth_wei) is not int or not (
        0 <= max_projected_additional_eth_wei <= MAX_ALLOWED_PROJECTED_ADDITIONAL_ETH_WEI
    ):
        raise ValueError(
            "max_projected_additional_eth_wei must be in "
            f"0..{MAX_ALLOWED_PROJECTED_ADDITIONAL_ETH_WEI}"
        )
    for label, digest in (
        ("exit_unlocks_file_sha256", exit_unlocks_file_sha256),
        ("beacon_countdown_file_sha256", beacon_countdown_file_sha256),
        ("previous_calendar_file_sha256", previous_calendar_file_sha256),
    ):
        if not _is_opt_sha256(digest):
            raise ValueError(f"{label} must be None or a 64-char lowercase hex SHA-256")


def build_saturn_unlock_calendar(
    *,
    exit_unlocks: Mapping[str, Any],
    beacon_countdown: Mapping[str, Any],
    previous_calendar: Mapping[str, Any] | None = None,
    allow_independent_snapshots: bool = False,
    megapool_1d_gas: int = DEFAULT_MEGAPOOL_1D_GAS,
    accrual_projection_enabled: bool = True,
    max_projection_horizon_seconds: int = DEFAULT_MAX_PROJECTION_HORIZON_SECONDS,
    max_projected_additional_eth_wei: int = DEFAULT_MAX_PROJECTED_ADDITIONAL_ETH_WEI,
    exit_unlocks_file_sha256: str | None = None,
    beacon_countdown_file_sha256: str | None = None,
    previous_calendar_file_sha256: str | None = None,
) -> dict[str, Any]:
    """Build and fail-closed self-verify an ``oasis.reth-saturn-unlock-calendar.v1`` report."""
    _validate_calendar_params(
        megapool_1d_gas=megapool_1d_gas,
        accrual_projection_enabled=accrual_projection_enabled,
        max_projection_horizon_seconds=max_projection_horizon_seconds,
        max_projected_additional_eth_wei=max_projected_additional_eth_wei,
        allow_independent_snapshots=allow_independent_snapshots,
        exit_unlocks_file_sha256=exit_unlocks_file_sha256,
        beacon_countdown_file_sha256=beacon_countdown_file_sha256,
        previous_calendar_file_sha256=previous_calendar_file_sha256,
    )

    if not verify_saturn_exit_unlock_input(exit_unlocks):
        raise ValueError(f"exit_unlocks failed fail-closed {EXIT_UNLOCKS_SCHEMA} verification")
    if not verify_beacon_unlock_countdown_input(beacon_countdown):
        raise ValueError(
            f"beacon_countdown failed fail-closed {BEACON_COUNTDOWN_SCHEMA} verification"
        )
    if previous_calendar is not None and not verify_saturn_unlock_calendar_report(
        previous_calendar
    ):
        raise ValueError(f"previous_calendar failed fail-closed {CALENDAR_SCHEMA} verification")
    if previous_calendar is None and previous_calendar_file_sha256 is not None:
        raise ValueError("previous_calendar_file_sha256 set without previous_calendar")

    exit_prov = exit_unlocks["provenance"]
    beacon_prov = beacon_countdown["provenance"]
    exit_sha = str(exit_unlocks["report_sha256"])
    beacon_sha = str(beacon_countdown["report_sha256"])
    beacon_src_exit_sha = str(beacon_prov["exit_unlocks_sha256"])
    exit_blk = int(exit_prov["block_number"])
    exit_blk_hash = str(exit_prov["block_hash"])
    beacon_src_exit_blk = int(beacon_prov["exit_unlocks_block_number"])
    beacon_src_exit_hash = str(beacon_prov["exit_unlocks_block_hash"])

    strictly_linked = (
        beacon_src_exit_sha == exit_sha
        and beacon_src_exit_blk == exit_blk
        and beacon_src_exit_hash == exit_blk_hash
    )
    if not strictly_linked and not allow_independent_snapshots:
        raise ValueError(
            "cross-artifact hash mismatch: "
            f"beacon_countdown.provenance.exit_unlocks_sha256 ({beacon_src_exit_sha}) != "
            f"exit_unlocks.report_sha256 ({exit_sha}); pass --allow-independent-snapshots "
            "explicitly to pair independent execution and Beacon snapshots"
        )
    if exit_blk == beacon_src_exit_blk and exit_blk_hash != beacon_src_exit_hash:
        raise ValueError(
            f"conflicting execution block_hash at block {exit_blk}: "
            f"{exit_blk_hash} != {beacon_src_exit_hash}"
        )

    beacon_by_addr: dict[str, Mapping[str, Any]] = {
        str(m["address"]): m for m in beacon_countdown["megapools"]
    }
    exit_by_addr: dict[str, Mapping[str, Any]] = {
        str(m["address"]): m for m in exit_unlocks["watched_megapools"]
    }

    if strictly_linked:
        if set(exit_by_addr) != set(beacon_by_addr):
            raise ValueError("strictly linked snapshots disagree on tracked Megapool address set")
        for addr, ex_row in exit_by_addr.items():
            bc_row = beacon_by_addr[addr]
            ex_captured = sum(
                1
                for v in ex_row["exiting_validators"]
                if v["exiting"] is True and v["pubkey_hex"] is not None
            )
            if (
                bc_row["node_address"] != ex_row["node_address"]
                or bc_row["watch_status"] != ex_row["status"]
                or bc_row["protocol_share_eth_wei"] != ex_row["protocol_share_eth_wei"]
                or bc_row["distributable_balance_wei"] != ex_row["distributable_balance_wei"]
                or int(bc_row["exiting_validator_count"]) != int(ex_row["exiting_validator_count"])
                or int(bc_row["exiting_pubkeys_captured"]) != ex_captured
            ):
                raise ValueError(
                    f"strictly linked snapshots disagree on Megapool {addr} execution fields"
                )

    genesis_time = int(beacon_prov["genesis_time"])
    head_slot = int(beacon_prov["head_slot"])
    head_epoch = int(beacon_prov["head_epoch"])
    head_root = str(beacon_prov["head_root"])
    head_timestamp_s = int(beacon_prov["head_timestamp_s"])

    raw_calendar_rows: list[dict[str, Any]] = []
    for ex_row in exit_unlocks["watched_megapools"]:
        addr = str(ex_row["address"])
        bc_row_opt = beacon_by_addr.get(addr)
        if (
            bc_row_opt is not None
            and ex_row["node_address"] is not None
            and bc_row_opt["node_address"] is not None
            and ex_row["node_address"] != bc_row_opt["node_address"]
        ):
            raise ValueError(
                f"Megapool {addr} node_address mismatch between execution and Beacon snapshots"
            )

        exiting_cnt = int(ex_row["exiting_validator_count"])
        locked_cnt = int(ex_row["locked_validator_count"])
        val_cnt = int(ex_row["validator_count"])
        pending_wei = int(str(ex_row["protocol_share_eth_wei"]), 10)
        dist_wei = int(str(ex_row["distributable_balance_wei"]), 10)
        eth_wei = int(str(ex_row["eth_balance_wei"]), 10)
        locked_proto_wei = pending_wei if exiting_cnt > 0 else 0
        callable_proto_wei = pending_wei if exiting_cnt == 0 else 0

        vel_raw = ex_row["protocol_share_per_1000_blocks_wei"]
        vel_int: int | None = None if vel_raw is None else int(str(vel_raw), 10)

        ex_exiting_entries = [v for v in ex_row["exiting_validators"] if v["exiting"] is True]
        ex_captured_map: dict[str, int] = {
            str(v["pubkey_hex"]): int(v["validator_id"])
            for v in ex_exiting_entries
            if v["pubkey_hex"] is not None
        }
        exiting_pubkeys_captured = len(ex_captured_map)

        tracked_validators: list[dict[str, Any]] = []
        slashed_cnt = 0
        ready_cnt = 0
        far_future_cnt = 0
        finite_epochs: list[int] = []

        if exiting_cnt > 0 and bc_row_opt is not None:
            bc_vals_by_pk: dict[str, Mapping[str, Any]] = {
                str(v["pubkey_hex"]): v for v in bc_row_opt["validators"]
            }
            if strictly_linked and not set(bc_vals_by_pk).issubset(set(ex_captured_map)):
                raise ValueError(
                    f"strictly linked Beacon snapshot has uncaptured validator pubkey for {addr}"
                )
            for pk, vid in sorted(ex_captured_map.items(), key=lambda pair: pair[1]):
                bv = bc_vals_by_pk.get(pk)
                if bv is None:
                    continue
                if strictly_linked and int(bv["validator_id"]) != vid:
                    raise ValueError(
                        f"strictly linked validator_id mismatch for {addr} pubkey {pk}"
                    )
                w_ep = int(str(bv["withdrawable_epoch"]), 10)
                is_slashed = bool(bv["slashed"])
                is_ready = bool(bv["ready_for_final_balance"])
                if is_slashed:
                    slashed_cnt += 1
                if is_ready:
                    ready_cnt += 1
                if w_ep == FAR_FUTURE_EPOCH:
                    far_future_cnt += 1
                else:
                    finite_epochs.append(w_ep)
                tracked_validators.append(
                    {
                        "validator_id": vid,
                        "pubkey_hex": pk,
                        "beacon_index": int(bv["beacon_index"]),
                        "status": str(bv["status"]),
                        "slashed": is_slashed,
                        "withdrawable_epoch": str(w_ep),
                        "ready_for_final_balance": is_ready,
                    }
                )

        tracked_validators.sort(key=lambda item: int(item["validator_id"]))
        resolved_cnt = len(tracked_validators)
        all_resolved = resolved_cnt == exiting_cnt

        if exiting_cnt == 0 or resolved_cnt == 0 or far_future_cnt > 0:
            max_w_epoch: int | None = None
            earliest_slot: int | None = None
            epochs_until: int | None = None
            seconds_until: int | None = None
            earliest_ts: int | None = None
            earliest_utc: str | None = None
        else:
            max_w_epoch = max(finite_epochs)
            earliest_slot = max_w_epoch * SLOTS_PER_EPOCH
            epochs_until = max(0, max_w_epoch - head_epoch)
            seconds_until = max(0, earliest_slot - head_slot) * SECONDS_PER_SLOT
            earliest_ts = genesis_time + earliest_slot * SECONDS_PER_SLOT
            earliest_utc = format_utc_timestamp(earliest_ts)

        lifecycle_state = classify_megapool_lifecycle_state(
            exiting_validator_count=exiting_cnt,
            pending_protocol_share_eth_wei=pending_wei,
            resolved_validator_count=resolved_cnt,
            all_exiting_pubkeys_resolved=all_resolved,
            far_future_validator_count=far_future_cnt,
            slashed_validator_count=slashed_cnt,
            max_withdrawable_epoch=max_w_epoch,
            head_epoch=head_epoch,
            seconds_until_unlock=seconds_until,
        )
        alert_level = determine_alert_level(
            lifecycle_state=lifecycle_state,
            seconds_until_unlock=seconds_until,
        )
        poll_interval_s = determine_recommended_poll_interval_s(
            lifecycle_state=lifecycle_state,
            seconds_until_unlock=seconds_until,
        )
        accrual = compute_bounded_accrual_projection(
            pending_protocol_share_eth_wei=pending_wei,
            exiting_validator_count=exiting_cnt,
            seconds_until_unlock=seconds_until,
            velocity_per_1000_blocks_wei=vel_int,
            accrual_projection_enabled=accrual_projection_enabled,
            max_projection_horizon_seconds=max_projection_horizon_seconds,
            max_projected_additional_eth_wei=max_projected_additional_eth_wei,
        )
        be_wei = compute_breakeven_base_fee_wei(pending_wei, megapool_1d_gas)
        be_gwei_x1000 = be_wei // MILLIGWEI_WEI

        raw_calendar_rows.append(
            {
                "address": addr,
                "node_address": (
                    ex_row["node_address"]
                    if ex_row["node_address"] is not None
                    else (None if bc_row_opt is None else bc_row_opt["node_address"])
                ),
                "execution_watch_status": str(ex_row["status"]),
                "beacon_unlock_readiness": (
                    None if bc_row_opt is None else str(bc_row_opt["unlock_readiness"])
                ),
                "lifecycle_state": lifecycle_state,
                "alert_level": alert_level,
                "recommended_poll_interval_s": poll_interval_s,
                "pending_protocol_share_eth_wei": str(pending_wei),
                "current_locked_protocol_share_eth_wei": str(locked_proto_wei),
                "current_callable_protocol_share_eth_wei": str(callable_proto_wei),
                "distributable_balance_wei": str(dist_wei),
                "eth_balance_wei": str(eth_wei),
                "protocol_share_per_1000_blocks_wei": (None if vel_raw is None else str(vel_raw)),
                "projected_additional_protocol_share_wei": accrual[
                    "projected_additional_protocol_share_wei"
                ],
                "projected_protocol_share_at_unlock_wei": accrual[
                    "projected_protocol_share_at_unlock_wei"
                ],
                "accrual_projection": accrual,
                "megapool_1d_gas": megapool_1d_gas,
                "current_breakeven_base_fee_wei": str(be_wei),
                "current_breakeven_base_fee_gwei_x1000": be_gwei_x1000,
                "exiting_validator_count": exiting_cnt,
                "locked_validator_count": locked_cnt,
                "validator_count": val_cnt,
                "exiting_pubkeys_captured": exiting_pubkeys_captured,
                "exiting_validators_resolved": resolved_cnt,
                "all_exiting_pubkeys_resolved": all_resolved,
                "slashed_validator_count": slashed_cnt,
                "validators_ready_for_final_balance": ready_cnt,
                "far_future_validator_count": far_future_cnt,
                "max_withdrawable_epoch": max_w_epoch,
                "earliest_unlock_slot": earliest_slot,
                "epochs_until_unlock": epochs_until,
                "seconds_until_unlock": seconds_until,
                "earliest_unlock_timestamp_s": earliest_ts,
                "earliest_unlock_utc": earliest_utc,
                "tracked_validator_states": tracked_validators,
            }
        )

    megapools = sorted(raw_calendar_rows, key=megapool_calendar_sort_key)
    schedule = _build_schedule(megapools=megapools, head_timestamp_s=head_timestamp_s)
    summary = _build_summary(megapools=megapools, schedule=schedule)

    transitions: dict[str, Any] | None = None
    prev_schema: str | None = None
    prev_sha: str | None = None
    prev_head_slot: int | None = None
    prev_head_epoch: int | None = None
    prev_head_ts: int | None = None
    prev_exit_blk: int | None = None
    if previous_calendar is not None:
        transitions = _compute_transitions(
            previous_calendar=previous_calendar,
            current_head_slot=head_slot,
            current_head_root=head_root,
            current_head_timestamp_s=head_timestamp_s,
            current_exit_block_number=exit_blk,
            current_exit_block_hash=exit_blk_hash,
            current_megapools=megapools,
            current_summary=summary,
        )
        prev_prov = previous_calendar["provenance"]
        prev_schema = CALENDAR_SCHEMA
        prev_sha = str(previous_calendar["report_sha256"])
        prev_head_slot = int(prev_prov["beacon_head_slot"])
        prev_head_epoch = int(prev_prov["beacon_head_epoch"])
        prev_head_ts = int(prev_prov["beacon_head_timestamp_s"])
        prev_exit_blk = int(prev_prov["exit_unlocks_block_number"])

    provenance: dict[str, Any] = {
        "chain_id": CHAIN_ID,
        "rpc_cost_usd_micros": 0,
        "exit_unlocks_schema": EXIT_UNLOCKS_SCHEMA,
        "exit_unlocks_sha256": exit_sha,
        "exit_unlocks_file_sha256": exit_unlocks_file_sha256,
        "exit_unlocks_block_number": exit_blk,
        "exit_unlocks_block_hash": exit_blk_hash,
        "exit_unlocks_block_timestamp": int(exit_prov["block_timestamp"]),
        "exit_unlocks_base_fee_per_gas_wei": str(exit_prov["base_fee_per_gas_wei"]),
        "beacon_countdown_schema": BEACON_COUNTDOWN_SCHEMA,
        "beacon_countdown_sha256": beacon_sha,
        "beacon_countdown_file_sha256": beacon_countdown_file_sha256,
        "beacon_state_id": str(beacon_prov["state_id"]),
        "beacon_genesis_time": genesis_time,
        "beacon_genesis_validators_root": MAINNET_GENESIS_VALIDATORS_ROOT,
        "beacon_source_exit_unlocks_sha256": beacon_src_exit_sha,
        "beacon_source_exit_unlocks_block_number": beacon_src_exit_blk,
        "beacon_head_slot": head_slot,
        "beacon_head_epoch": head_epoch,
        "beacon_head_root": head_root,
        "beacon_head_timestamp_s": head_timestamp_s,
        "beacon_head_utc": format_utc_timestamp(head_timestamp_s),
        "allow_independent_snapshots": allow_independent_snapshots,
        "snapshots_strictly_linked": strictly_linked,
        "previous_calendar_schema": prev_schema,
        "previous_calendar_sha256": prev_sha,
        "previous_calendar_file_sha256": previous_calendar_file_sha256,
        "previous_head_slot": prev_head_slot,
        "previous_head_epoch": prev_head_epoch,
        "previous_head_timestamp_s": prev_head_ts,
        "previous_exit_unlocks_block_number": prev_exit_blk,
    }

    parameters: dict[str, Any] = {
        "megapool_1d_gas": megapool_1d_gas,
        "breakeven_spread_bps": BREAKEVEN_SPREAD_BPS,
        "accrual_projection_enabled": accrual_projection_enabled,
        "max_projection_horizon_seconds": max_projection_horizon_seconds,
        "max_projected_additional_eth_wei": str(max_projected_additional_eth_wei),
        "poll_interval_gt_7d_s": POLL_INTERVAL_GT_7D_S,
        "poll_interval_24h_to_7d_s": POLL_INTERVAL_24H_TO_7D_S,
        "poll_interval_lt_24h_s": POLL_INTERVAL_LT_24H_S,
        "poll_interval_transient_or_unlocked_s": POLL_INTERVAL_TRANSIENT_OR_UNLOCKED_S,
        "poll_interval_drained_s": POLL_INTERVAL_DRAINED_S,
    }

    report = seal_saturn_unlock_calendar_report(
        {
            "schema": CALENDAR_SCHEMA,
            "disclaimer": DISCLAIMER,
            "provenance": provenance,
            "parameters": parameters,
            "schedule": schedule,
            "summary": summary,
            "megapools": megapools,
            "transitions": transitions,
            "rpc_cost_usd_micros": 0,
            **_authority_flags(),
        }
    )
    if not verify_saturn_unlock_calendar_report(report):
        raise RuntimeError(
            "internal self-verification failed on freshly built Saturn unlock calendar report"
        )
    return report


# ---------------------------------------------------------------------------
# Fail-closed verifier for oasis.reth-saturn-unlock-calendar.v1
# ---------------------------------------------------------------------------


def _verify_calendar_provenance(
    prov: object,
) -> tuple[int, int, int, int, int, bool, str | None, int | None, int | None, int | None] | None:
    if not isinstance(prov, Mapping) or set(prov) != _CALENDAR_PROVENANCE_KEYS:
        return None
    genesis_time = prov["beacon_genesis_time"]
    head_slot = prov["beacon_head_slot"]
    head_epoch = prov["beacon_head_epoch"]
    head_ts = prov["beacon_head_timestamp_s"]
    exit_blk = prov["exit_unlocks_block_number"]
    beacon_src_blk = prov["beacon_source_exit_unlocks_block_number"]
    allow_indep = prov["allow_independent_snapshots"]
    strictly_linked = prov["snapshots_strictly_linked"]

    if (
        type(prov["chain_id"]) is not int
        or prov["chain_id"] != CHAIN_ID
        or type(prov["rpc_cost_usd_micros"]) is not int
        or prov["rpc_cost_usd_micros"] != 0
        or prov["exit_unlocks_schema"] != EXIT_UNLOCKS_SCHEMA
        or not _is_sha256(prov["exit_unlocks_sha256"])
        or not _is_opt_sha256(prov["exit_unlocks_file_sha256"])
        or not _is_nonneg_int(exit_blk)
        or not _is_lower_hash32(prov["exit_unlocks_block_hash"])
        or prov["exit_unlocks_block_hash"] == ZERO_HASH32
        or not _is_pos_int(prov["exit_unlocks_block_timestamp"])
        or not _is_nonneg_dec_str(prov["exit_unlocks_base_fee_per_gas_wei"])
        or prov["beacon_countdown_schema"] != BEACON_COUNTDOWN_SCHEMA
        or not _is_sha256(prov["beacon_countdown_sha256"])
        or not _is_opt_sha256(prov["beacon_countdown_file_sha256"])
        or type(prov["beacon_state_id"]) is not str
        or prov["beacon_state_id"] not in BEACON_STATE_IDS
        or type(genesis_time) is not int
        or genesis_time != MAINNET_GENESIS_TIME
        or prov["beacon_genesis_validators_root"] != MAINNET_GENESIS_VALIDATORS_ROOT
        or not _is_sha256(prov["beacon_source_exit_unlocks_sha256"])
        or not _is_nonneg_int(beacon_src_blk)
        or not _is_nonneg_int(head_slot)
        or head_slot > MAX_FINITE_EPOCH * SLOTS_PER_EPOCH
        or not _is_nonneg_int(head_epoch)
        or head_epoch != head_slot // SLOTS_PER_EPOCH
        or not _is_lower_hash32(prov["beacon_head_root"])
        or prov["beacon_head_root"] == ZERO_HASH32
        or not _is_pos_int(head_ts)
        or head_ts != genesis_time + head_slot * SECONDS_PER_SLOT
        or prov["beacon_head_utc"] != format_utc_timestamp(head_ts)
        or type(allow_indep) is not bool
        or type(strictly_linked) is not bool
    ):
        return None

    if strictly_linked:
        if (
            prov["beacon_source_exit_unlocks_sha256"] != prov["exit_unlocks_sha256"]
            or beacon_src_blk != exit_blk
        ):
            return None
    elif not allow_indep:
        return None

    prev_schema = prov["previous_calendar_schema"]
    prev_sha = prov["previous_calendar_sha256"]
    prev_file_sha = prov["previous_calendar_file_sha256"]
    prev_head_slot = prov["previous_head_slot"]
    prev_head_epoch = prov["previous_head_epoch"]
    prev_head_ts = prov["previous_head_timestamp_s"]
    prev_exit_blk = prov["previous_exit_unlocks_block_number"]

    prev_core = (
        prev_schema,
        prev_sha,
        prev_head_slot,
        prev_head_epoch,
        prev_head_ts,
        prev_exit_blk,
    )
    if all(item is None for item in prev_core):
        if prev_file_sha is not None:
            return None
        checked_prev_sha: str | None = None
        checked_prev_slot: int | None = None
        checked_prev_ts: int | None = None
        checked_prev_blk: int | None = None
    elif all(item is not None for item in prev_core):
        if (
            prev_schema != CALENDAR_SCHEMA
            or not _is_sha256(prev_sha)
            or not _is_opt_sha256(prev_file_sha)
            or not _is_nonneg_int(prev_head_slot)
            or prev_head_slot > head_slot
            or not _is_nonneg_int(prev_head_epoch)
            or prev_head_epoch != prev_head_slot // SLOTS_PER_EPOCH
            or not _is_pos_int(prev_head_ts)
            or prev_head_ts != genesis_time + prev_head_slot * SECONDS_PER_SLOT
            or not _is_nonneg_int(prev_exit_blk)
            or prev_exit_blk > exit_blk
        ):
            return None
        checked_prev_sha = str(prev_sha)
        checked_prev_slot = int(prev_head_slot)
        checked_prev_ts = int(prev_head_ts)
        checked_prev_blk = int(prev_exit_blk)
    else:
        return None

    return (
        genesis_time,
        head_slot,
        head_epoch,
        head_ts,
        exit_blk,
        strictly_linked,
        checked_prev_sha,
        checked_prev_slot,
        checked_prev_ts,
        checked_prev_blk,
    )


def _verify_calendar_parameters(params: object) -> tuple[int, bool, int, int] | None:
    if not isinstance(params, Mapping) or set(params) != _CALENDAR_PARAMETERS_KEYS:
        return None
    mp_gas = params["megapool_1d_gas"]
    proj_enabled = params["accrual_projection_enabled"]
    max_horizon_s = params["max_projection_horizon_seconds"]
    max_add_s = params["max_projected_additional_eth_wei"]
    if (
        type(mp_gas) is not int
        or not (MIN_MEGAPOOL_1D_GAS <= mp_gas <= MAX_MEGAPOOL_1D_GAS)
        or type(params["breakeven_spread_bps"]) is not int
        or params["breakeven_spread_bps"] != BREAKEVEN_SPREAD_BPS
        or type(proj_enabled) is not bool
        or type(max_horizon_s) is not int
        or not (0 <= max_horizon_s <= MAX_ALLOWED_PROJECTION_HORIZON_SECONDS)
        or not _is_nonneg_dec_str(max_add_s)
        or int(max_add_s, 10) > MAX_ALLOWED_PROJECTED_ADDITIONAL_ETH_WEI
        or type(params["poll_interval_gt_7d_s"]) is not int
        or params["poll_interval_gt_7d_s"] != POLL_INTERVAL_GT_7D_S
        or type(params["poll_interval_24h_to_7d_s"]) is not int
        or params["poll_interval_24h_to_7d_s"] != POLL_INTERVAL_24H_TO_7D_S
        or type(params["poll_interval_lt_24h_s"]) is not int
        or params["poll_interval_lt_24h_s"] != POLL_INTERVAL_LT_24H_S
        or type(params["poll_interval_transient_or_unlocked_s"]) is not int
        or params["poll_interval_transient_or_unlocked_s"] != POLL_INTERVAL_TRANSIENT_OR_UNLOCKED_S
        or type(params["poll_interval_drained_s"]) is not int
        or params["poll_interval_drained_s"] != POLL_INTERVAL_DRAINED_S
    ):
        return None
    return mp_gas, proj_enabled, max_horizon_s, int(max_add_s, 10)


def _verify_tracked_validator_states(
    entries: object,
    *,
    validator_count: int,
    head_epoch: int,
    seen_pubkeys: set[str],
) -> tuple[int, int, int, list[int]] | None:
    if not isinstance(entries, list):
        return None
    prev_vid = -1
    slashed_cnt = 0
    ready_cnt = 0
    far_future_cnt = 0
    finite_epochs: list[int] = []
    for item in entries:
        if not isinstance(item, Mapping) or set(item) != _TRACKED_VALIDATOR_STATE_KEYS:
            return None
        vid = item["validator_id"]
        pk = item["pubkey_hex"]
        b_idx = item["beacon_index"]
        status = item["status"]
        slashed = item["slashed"]
        w_s = item["withdrawable_epoch"]
        ready = item["ready_for_final_balance"]
        if (
            not _is_nonneg_int(vid)
            or vid >= validator_count
            or vid <= prev_vid
            or not _is_lower_pubkey48(pk)
            or pk in seen_pubkeys
            or not _is_nonneg_int(b_idx)
            or b_idx > JS_MAX_SAFE_INT
            or type(status) is not str
            or status not in BEACON_VALIDATOR_STATUSES
            or type(slashed) is not bool
            or (status in ("active_slashed", "exited_slashed") and slashed is not True)
            or not _is_nonneg_dec_str(w_s)
            or type(ready) is not bool
        ):
            return None
        w_ep = int(w_s, 10)
        if w_ep > UINT64_MAX or (w_ep != FAR_FUTURE_EPOCH and w_ep > MAX_FINITE_EPOCH):
            return None
        exp_ready = status in ("withdrawal_possible", "withdrawal_done") or (
            w_ep != FAR_FUTURE_EPOCH and w_ep <= head_epoch
        )
        if ready is not exp_ready:
            return None
        prev_vid = vid
        seen_pubkeys.add(pk)
        if slashed:
            slashed_cnt += 1
        if ready:
            ready_cnt += 1
        if w_ep == FAR_FUTURE_EPOCH:
            far_future_cnt += 1
        else:
            finite_epochs.append(w_ep)
    return slashed_cnt, ready_cnt, far_future_cnt, finite_epochs


def _verify_calendar_transitions(
    transitions: object,
    *,
    prev_sha: str | None,
    prev_head_slot: int | None,
    prev_head_ts: int | None,
    prev_exit_blk: int | None,
    head_slot: int,
    head_ts: int,
    exit_blk: int,
    megapools_by_addr: Mapping[str, Mapping[str, Any]],
) -> bool:
    if prev_sha is None:
        return transitions is None
    if (
        prev_head_slot is None
        or prev_head_ts is None
        or prev_exit_blk is None
        or not isinstance(transitions, Mapping)
        or set(transitions) != _TRANSITIONS_KEYS
    ):
        return False

    if (
        transitions["previous_calendar_sha256"] != prev_sha
        or type(transitions["previous_head_slot"]) is not int
        or transitions["previous_head_slot"] != prev_head_slot
        or type(transitions["current_head_slot"]) is not int
        or transitions["current_head_slot"] != head_slot
        or type(transitions["elapsed_slots"]) is not int
        or transitions["elapsed_slots"] != head_slot - prev_head_slot
        or type(transitions["elapsed_seconds"]) is not int
        or transitions["elapsed_seconds"] != head_ts - prev_head_ts
        or transitions["elapsed_seconds"] != transitions["elapsed_slots"] * SECONDS_PER_SLOT
        or type(transitions["elapsed_execution_blocks"]) is not int
        or transitions["elapsed_execution_blocks"] != exit_blk - prev_exit_blk
        or not _is_signed_dec_str(transitions["total_protocol_share_delta_wei"])
        or not _is_signed_dec_str(transitions["total_locked_protocol_share_delta_wei"])
        or type(transitions["countdown_drift_detected"]) is not bool
    ):
        return False

    state_changes = transitions["state_changes"]
    newly_unlocked = transitions["newly_unlocked_megapools"]
    newly_ready = transitions["newly_ready_for_final_balance_validators"]
    newly_slashed = transitions["newly_slashed_validators"]
    added = transitions["added_megapools"]
    removed = transitions["removed_megapools"]
    drifts = transitions["countdown_drifts"]
    if not all(
        isinstance(lst, list)
        for lst in (
            state_changes,
            newly_unlocked,
            newly_ready,
            newly_slashed,
            added,
            removed,
            drifts,
        )
    ):
        return False

    # Validate state_changes strictly sorted and aligned with current Megapool states.
    prev_sc_addr: str | None = None
    expected_unlocked_from_sc: list[str] = []
    for sc in state_changes:
        if not isinstance(sc, Mapping) or set(sc) != _STATE_CHANGE_KEYS:
            return False
        mp = sc["megapool"]
        frm = sc["from_state"]
        to = sc["to_state"]
        if (
            not _is_lower_addr(mp)
            or mp not in megapools_by_addr
            or (prev_sc_addr is not None and not (prev_sc_addr < mp))
            or type(frm) is not str
            or frm not in LIFECYCLE_STATE_SET
            or type(to) is not str
            or to not in LIFECYCLE_STATE_SET
            or frm == to
            or to != megapools_by_addr[mp]["lifecycle_state"]
        ):
            return False
        if frm in LOCKED_LIFECYCLE_STATES and to in UNLOCKED_LIFECYCLE_STATES:
            expected_unlocked_from_sc.append(mp)
        prev_sc_addr = mp

    if newly_unlocked != expected_unlocked_from_sc:
        return False

    # Build lookup of current tracked validator states to validate validator transition events.
    curr_val_lookup: dict[tuple[str, str], Mapping[str, Any]] = {}
    for mp_addr, mp_row in megapools_by_addr.items():
        for v in mp_row["tracked_validator_states"]:
            curr_val_lookup[(mp_addr, str(v["pubkey_hex"]))] = v

    for ev_list, required_flag in (
        (newly_ready, "ready_for_final_balance"),
        (newly_slashed, "slashed"),
    ):
        prev_ev_sort: tuple[str, int, str] | None = None
        for ev in ev_list:
            if not isinstance(ev, Mapping) or set(ev) != _VALIDATOR_EVENT_KEYS:
                return False
            mp = ev["megapool"]
            vid = ev["validator_id"]
            pk = ev["pubkey_hex"]
            if (
                not _is_lower_addr(mp)
                or not _is_nonneg_int(vid)
                or not _is_lower_pubkey48(pk)
                or (mp, pk) not in curr_val_lookup
            ):
                return False
            cur_v = curr_val_lookup[(mp, pk)]
            if (
                cur_v[required_flag] is not True
                or int(cur_v["validator_id"]) != vid
                or ev["beacon_index"] != cur_v["beacon_index"]
                or type(ev["beacon_index"]) is not int
                or ev["status"] != cur_v["status"]
                or ev["withdrawable_epoch"] != cur_v["withdrawable_epoch"]
            ):
                return False
            ev_sort = (mp, vid, pk)
            if prev_ev_sort is not None and not (prev_ev_sort < ev_sort):
                return False
            prev_ev_sort = ev_sort

    prev_add: str | None = None
    sc_addrs = {str(sc["megapool"]) for sc in state_changes}
    for addr in added:
        if (
            not _is_lower_addr(addr)
            or addr == ZERO_ADDRESS
            or addr not in megapools_by_addr
            or addr in sc_addrs
            or (prev_add is not None and not (prev_add < addr))
        ):
            return False
        prev_add = addr
    added_set = set(added)

    prev_rem: str | None = None
    for addr in removed:
        if (
            not _is_lower_addr(addr)
            or addr == ZERO_ADDRESS
            or addr in megapools_by_addr
            or (prev_rem is not None and not (prev_rem < addr))
        ):
            return False
        prev_rem = addr

    prev_drift_addr: str | None = None
    for dr in drifts:
        if not isinstance(dr, Mapping) or set(dr) != _COUNTDOWN_DRIFT_KEYS:
            return False
        mp = dr["megapool"]
        p_ep = dr["previous_max_withdrawable_epoch"]
        c_ep = dr["current_max_withdrawable_epoch"]
        delta = dr["epoch_delta"]
        if (
            not _is_lower_addr(mp)
            or mp not in megapools_by_addr
            or mp in added_set
            or (prev_drift_addr is not None and not (prev_drift_addr < mp))
            or int(megapools_by_addr[mp]["exiting_validator_count"]) == 0
            or (p_ep is not None and (not _is_nonneg_int(p_ep) or p_ep > MAX_FINITE_EPOCH))
            or (c_ep is not None and (not _is_nonneg_int(c_ep) or c_ep > MAX_FINITE_EPOCH))
            or p_ep == c_ep
            or c_ep != megapools_by_addr[mp]["max_withdrawable_epoch"]
        ):
            return False
        exp_delta: int | None = None if p_ep is None or c_ep is None else c_ep - p_ep
        if delta != exp_delta or type(delta) is not type(exp_delta):
            return False
        prev_drift_addr = mp

    return transitions["countdown_drift_detected"] is bool(drifts)


def verify_saturn_unlock_calendar_report(payload: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-saturn-unlock-calendar.v1`` reports."""
    if not isinstance(payload, Mapping) or _contains_float(payload):
        return False
    if _has_unlocked_nested_authority(payload):
        return False
    if set(payload) != _CALENDAR_REPORT_KEYS:
        return False
    if (
        payload["schema"] != CALENDAR_SCHEMA
        or type(payload["disclaimer"]) is not str
        or not payload["disclaimer"].strip()
        or type(payload["rpc_cost_usd_micros"]) is not int
        or payload["rpc_cost_usd_micros"] != 0
    ):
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

    prov_checked = _verify_calendar_provenance(payload["provenance"])
    if prov_checked is None:
        return False
    (
        genesis_time,
        head_slot,
        head_epoch,
        head_ts,
        exit_blk,
        strictly_linked,
        prev_sha,
        prev_head_slot,
        prev_head_ts,
        prev_exit_blk,
    ) = prov_checked

    params_checked = _verify_calendar_parameters(payload["parameters"])
    if params_checked is None:
        return False
    mp_1d_gas, proj_enabled, max_horizon_s, max_add_wei = params_checked

    megapools = payload["megapools"]
    if not isinstance(megapools, list) or len(megapools) > MAX_TRACKED_MEGAPOOLS:
        return False

    seen_addrs: set[str] = set()
    seen_pubkeys: set[str] = set()
    prev_sort: tuple[int, int, int, str] | None = None
    megapools_by_addr: dict[str, Mapping[str, Any]] = {}

    for row in megapools:
        if not isinstance(row, Mapping) or set(row) != _CALENDAR_MEGAPOOL_KEYS:
            return False
        addr = row["address"]
        node_addr = row["node_address"]
        ex_status = row["execution_watch_status"]
        bc_ready = row["beacon_unlock_readiness"]
        lc_state = row["lifecycle_state"]
        alert_lvl = row["alert_level"]
        poll_s = row["recommended_poll_interval_s"]
        exiting_cnt = row["exiting_validator_count"]
        locked_cnt = row["locked_validator_count"]
        val_cnt = row["validator_count"]
        captured_cnt = row["exiting_pubkeys_captured"]
        resolved_cnt = row["exiting_validators_resolved"]
        all_resolved = row["all_exiting_pubkeys_resolved"]
        slashed_cnt = row["slashed_validator_count"]
        ready_cnt = row["validators_ready_for_final_balance"]
        far_future_cnt = row["far_future_validator_count"]
        vel_raw = row["protocol_share_per_1000_blocks_wei"]
        accrual = row["accrual_projection"]

        if (
            not _is_lower_addr(addr)
            or addr == ZERO_ADDRESS
            or addr in seen_addrs
            or (
                node_addr is not None
                and (not _is_lower_addr(node_addr) or node_addr == ZERO_ADDRESS)
            )
            or type(ex_status) is not str
            or ex_status not in EXIT_WATCH_STATUSES
            or (
                bc_ready is not None
                and (type(bc_ready) is not str or bc_ready not in BEACON_READINESS_STATES)
            )
            or (strictly_linked and bc_ready is None)
            or type(lc_state) is not str
            or lc_state not in LIFECYCLE_STATE_SET
            or type(alert_lvl) is not str
            or alert_lvl not in ALERT_LEVEL_SET
            or not _is_pos_int(poll_s)
            or not _is_nonneg_dec_str(row["pending_protocol_share_eth_wei"])
            or not _is_nonneg_dec_str(row["current_locked_protocol_share_eth_wei"])
            or not _is_nonneg_dec_str(row["current_callable_protocol_share_eth_wei"])
            or not _is_nonneg_dec_str(row["distributable_balance_wei"])
            or not _is_nonneg_dec_str(row["eth_balance_wei"])
            or (vel_raw is not None and not _is_signed_dec_str(vel_raw))
            or not _is_nonneg_dec_str(row["projected_additional_protocol_share_wei"])
            or not _is_nonneg_dec_str(row["projected_protocol_share_at_unlock_wei"])
            or not isinstance(accrual, Mapping)
            or set(accrual) != _ACCRUAL_PROJECTION_KEYS
            or type(row["megapool_1d_gas"]) is not int
            or row["megapool_1d_gas"] != mp_1d_gas
            or not _is_nonneg_dec_str(row["current_breakeven_base_fee_wei"])
            or not _is_nonneg_int(row["current_breakeven_base_fee_gwei_x1000"])
            or not _is_nonneg_int(exiting_cnt)
            or not _is_nonneg_int(locked_cnt)
            or not _is_nonneg_int(val_cnt)
            or val_cnt > MAX_VALIDATORS_PER_MEGAPOOL
            or exiting_cnt > val_cnt
            or locked_cnt > val_cnt
            or not _is_nonneg_int(captured_cnt)
            or not _is_nonneg_int(resolved_cnt)
            or not (0 <= resolved_cnt <= captured_cnt <= exiting_cnt)
            or type(all_resolved) is not bool
            or all_resolved is not (resolved_cnt == exiting_cnt)
            or not _is_nonneg_int(slashed_cnt)
            or not _is_nonneg_int(ready_cnt)
            or not _is_nonneg_int(far_future_cnt)
        ):
            return False

        pending_wei = int(row["pending_protocol_share_eth_wei"], 10)
        locked_proto_wei = int(row["current_locked_protocol_share_eth_wei"], 10)
        callable_proto_wei = int(row["current_callable_protocol_share_eth_wei"], 10)
        dist_wei = int(row["distributable_balance_wei"], 10)
        eth_wei = int(row["eth_balance_wei"], 10)
        if not (0 <= pending_wei <= dist_wei <= eth_wei):
            return False
        if locked_proto_wei + callable_proto_wei != pending_wei:
            return False
        if exiting_cnt > 0:
            if locked_proto_wei != pending_wei or callable_proto_wei != 0:
                return False
            if ex_status != "exit_locked":
                return False
        else:
            if locked_proto_wei != 0 or callable_proto_wei != pending_wei:
                return False
            if pending_wei > 0:
                if ex_status != "unlocked_callable":
                    return False
            elif ex_status not in ("unlocked_swept", "idle"):
                return False

        exp_be_wei = compute_breakeven_base_fee_wei(pending_wei, mp_1d_gas)
        exp_be_gwei_x1000 = exp_be_wei // MILLIGWEI_WEI
        if (
            int(row["current_breakeven_base_fee_wei"], 10) != exp_be_wei
            or row["current_breakeven_base_fee_gwei_x1000"] != exp_be_gwei_x1000
        ):
            return False

        tv_checked = _verify_tracked_validator_states(
            row["tracked_validator_states"],
            validator_count=val_cnt,
            head_epoch=head_epoch,
            seen_pubkeys=seen_pubkeys,
        )
        if tv_checked is None:
            return False
        exp_slashed, exp_ready, exp_far_future, finite_epochs = tv_checked
        if (
            len(row["tracked_validator_states"]) != resolved_cnt
            or slashed_cnt != exp_slashed
            or ready_cnt != exp_ready
            or far_future_cnt != exp_far_future
        ):
            return False

        if exiting_cnt == 0 or resolved_cnt == 0 or far_future_cnt > 0:
            exp_max_w: int | None = None
            exp_slot: int | None = None
            exp_epochs: int | None = None
            exp_secs: int | None = None
            exp_ts: int | None = None
            exp_utc: str | None = None
        else:
            exp_max_w = max(finite_epochs)
            exp_slot = exp_max_w * SLOTS_PER_EPOCH
            exp_epochs = max(0, exp_max_w - head_epoch)
            exp_secs = max(0, exp_slot - head_slot) * SECONDS_PER_SLOT
            exp_ts = genesis_time + exp_slot * SECONDS_PER_SLOT
            exp_utc = format_utc_timestamp(exp_ts)

        countdown_pairs: tuple[tuple[object, object], ...] = (
            (row["max_withdrawable_epoch"], exp_max_w),
            (row["earliest_unlock_slot"], exp_slot),
            (row["epochs_until_unlock"], exp_epochs),
            (row["seconds_until_unlock"], exp_secs),
            (row["earliest_unlock_timestamp_s"], exp_ts),
            (row["earliest_unlock_utc"], exp_utc),
        )
        for actual_val, expected_val in countdown_pairs:
            if actual_val != expected_val or type(actual_val) is not type(expected_val):
                return False

        exp_lc = classify_megapool_lifecycle_state(
            exiting_validator_count=exiting_cnt,
            pending_protocol_share_eth_wei=pending_wei,
            resolved_validator_count=resolved_cnt,
            all_exiting_pubkeys_resolved=all_resolved,
            far_future_validator_count=far_future_cnt,
            slashed_validator_count=slashed_cnt,
            max_withdrawable_epoch=exp_max_w,
            head_epoch=head_epoch,
            seconds_until_unlock=exp_secs,
        )
        exp_alert = determine_alert_level(
            lifecycle_state=exp_lc,
            seconds_until_unlock=exp_secs,
        )
        exp_poll = determine_recommended_poll_interval_s(
            lifecycle_state=exp_lc,
            seconds_until_unlock=exp_secs,
        )
        if lc_state != exp_lc or alert_lvl != exp_alert or poll_s != exp_poll:
            return False

        vel_int: int | None = None if vel_raw is None else int(vel_raw, 10)
        exp_accrual = compute_bounded_accrual_projection(
            pending_protocol_share_eth_wei=pending_wei,
            exiting_validator_count=exiting_cnt,
            seconds_until_unlock=exp_secs,
            velocity_per_1000_blocks_wei=vel_int,
            accrual_projection_enabled=proj_enabled,
            max_projection_horizon_seconds=max_horizon_s,
            max_projected_additional_eth_wei=max_add_wei,
        )
        if (
            dict(accrual) != exp_accrual
            or accrual["projection_only"] is not True
            or row["projected_additional_protocol_share_wei"]
            != exp_accrual["projected_additional_protocol_share_wei"]
            or row["projected_protocol_share_at_unlock_wei"]
            != exp_accrual["projected_protocol_share_at_unlock_wei"]
        ):
            return False

        sort_key = megapool_calendar_sort_key(row)
        if prev_sort is not None and not (prev_sort < sort_key):
            return False
        prev_sort = sort_key
        seen_addrs.add(addr)
        megapools_by_addr[addr] = row

    schedule = payload["schedule"]
    summary = payload["summary"]
    if (
        not isinstance(schedule, Mapping)
        or set(schedule) != _CALENDAR_SCHEDULE_KEYS
        or not isinstance(summary, Mapping)
        or set(summary) != _CALENDAR_SUMMARY_KEYS
    ):
        return False

    expected_schedule = _build_schedule(megapools=megapools, head_timestamp_s=head_ts)
    if dict(schedule) != expected_schedule:
        return False
    expected_summary = _build_summary(megapools=megapools, schedule=expected_schedule)
    if dict(summary) != expected_summary:
        return False

    return _verify_calendar_transitions(
        payload["transitions"],
        prev_sha=prev_sha,
        prev_head_slot=prev_head_slot,
        prev_head_ts=prev_head_ts,
        prev_exit_blk=prev_exit_blk,
        head_slot=head_slot,
        head_ts=head_ts,
        exit_blk=exit_blk,
        megapools_by_addr=megapools_by_addr,
    )


def verify_saturn_unlock_calendar_transition(
    previous_report: object,
    current_report: object,
) -> bool:
    """Verify both sealed calendar reports AND exact deterministic transition parity."""
    if not verify_saturn_unlock_calendar_report(
        previous_report
    ) or not verify_saturn_unlock_calendar_report(current_report):
        return False
    if not isinstance(previous_report, Mapping) or not isinstance(current_report, Mapping):
        return False
    curr_prov = current_report["provenance"]
    if curr_prov["previous_calendar_sha256"] != previous_report["report_sha256"]:
        return False
    try:
        expected_transitions = _compute_transitions(
            previous_calendar=previous_report,
            current_head_slot=int(curr_prov["beacon_head_slot"]),
            current_head_root=str(curr_prov["beacon_head_root"]),
            current_head_timestamp_s=int(curr_prov["beacon_head_timestamp_s"]),
            current_exit_block_number=int(curr_prov["exit_unlocks_block_number"]),
            current_exit_block_hash=str(curr_prov["exit_unlocks_block_hash"]),
            current_megapools=current_report["megapools"],
            current_summary=current_report["summary"],
        )
    except ValueError:
        return False
    return bool(current_report["transitions"] == expected_transitions)


# ---------------------------------------------------------------------------
# Pure-integer deterministic Markdown renderer (zero floats)
# ---------------------------------------------------------------------------


def _fmt_wei_eth(wei_str: str, *, decimals: int = 6) -> str:
    wei = int(wei_str, 10)
    scale = 10 ** (18 - decimals)
    whole, rem = divmod(wei, WAD)
    frac = rem // scale
    return f"{whole:,}.{frac:0{decimals}d}"


def _fmt_signed_wei_eth(wei_str: str, *, decimals: int = 6) -> str:
    val = int(wei_str, 10)
    sign = "-" if val < 0 else "+" if val > 0 else ""
    mag = -val if val < 0 else val
    scale = 10 ** (18 - decimals)
    whole, rem = divmod(mag, WAD)
    frac = rem // scale
    return f"{sign}{whole:,}.{frac:0{decimals}d}"


def _fmt_gwei_x1000(gwei_x1000: int) -> str:
    whole, frac = divmod(gwei_x1000, 1_000)
    return f"{whole:,}.{frac:03d}"


def _fmt_duration_seconds(secs: int | None) -> str:
    if secs is None:
        return "N/A"
    if secs == 0:
        return "0s (ready)"
    days, rem = divmod(secs, SECONDS_24H)
    hours, rem = divmod(rem, 3_600)
    minutes, seconds = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours:02d}h {minutes:02d}m"
    if hours > 0:
        return f"{hours}h {minutes:02d}m"
    if minutes > 0:
        return f"{minutes}m {seconds:02d}s"
    return f"{seconds}s"


def render_saturn_unlock_calendar_markdown(report: Mapping[str, Any]) -> str:
    """Render deterministic zero-float Markdown calendar report for a verified calendar."""
    if not verify_saturn_unlock_calendar_report(report):
        raise ValueError("cannot render Markdown for unverified Saturn unlock calendar report")

    prov = report["provenance"]
    params = report["parameters"]
    sched = report["schedule"]
    s = report["summary"]
    megapools = report["megapools"]
    transitions = report["transitions"]

    linkage_mode = (
        "strictly_linked"
        if prov["snapshots_strictly_linked"]
        else "independent_snapshots (explicit opt-in)"
    )

    lines = [
        "# Rocket Pool Saturn-1 Megapool Unlock Calendar & Alert Schedule",
        "",
        (
            "> **Shadow Read-Only Calendar**: `shadow_only=true`, `execution_eligible=false`, "
            "`release_permitted=false`, `promotion_evaluated=false`, "
            "`counts_toward_direct_5bps_gate=false`, `rpc_cost_usd_micros=0`."
        ),
        "",
        "## 1. Snapshot Provenance & Parameters",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Schema | `{report['schema']}` |",
        f"| Report SHA-256 | `{report['report_sha256']}` |",
        (
            f"| Chain ID / RPC Cost | `{prov['chain_id']}` / "
            f"`{report['rpc_cost_usd_micros']}` micros |"
        ),
        (
            f"| Execution Probe | `{prov['exit_unlocks_schema']}` @ block "
            f"`{prov['exit_unlocks_block_number']:,}` (`{prov['exit_unlocks_sha256'][:12]}...`) |"
        ),
        (
            f"| Beacon Countdown | `{prov['beacon_countdown_schema']}` "
            f"(`{prov['beacon_state_id']}`) "
            f"@ slot `{prov['beacon_head_slot']:,}` / epoch `{prov['beacon_head_epoch']:,}` "
            f"(`{prov['beacon_head_utc']}`, `{prov['beacon_countdown_sha256'][:12]}...`) |"
        ),
        f"| Snapshot Linkage | `{linkage_mode}` |",
        (
            f"| Megapool 1d Gas / Breakeven Spread | `{params['megapool_1d_gas']:,}` gas / "
            f"`{params['breakeven_spread_bps']}` bps |"
        ),
        (
            f"| Accrual Projection (`projection_only`) | "
            f"enabled=`{params['accrual_projection_enabled']}`, "
            f"horizon_cap=`{_fmt_duration_seconds(params['max_projection_horizon_seconds'])}`, "
            f"max_add=`{_fmt_wei_eth(params['max_projected_additional_eth_wei'], decimals=2)}"
            " ETH` |"
        ),
        "",
        "## 2. Global Alert & Adaptive Polling Schedule",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Global Alert Level | `{sched['global_alert_level']}` |",
        (
            "| Recommended Next Poll | "
            f"`{_fmt_duration_seconds(sched['recommended_next_poll_seconds'])}` "
            f"(`{sched['recommended_next_poll_seconds']:,}s` -> "
            f"`{sched['recommended_next_poll_utc']}`) |"
        ),
        (
            f"| Megapools Tracked / Active | `{s['megapools_tracked']:,}` / "
            f"`{s['active_megapools_count']:,}` |"
        ),
        (
            f"| Exiting / Resolved / Ready / Slashed / Far-Future Validators | "
            f"`{s['total_exiting_validators']:,}` / `{s['total_resolved_validators']:,}` / "
            f"`{s['total_validators_ready_for_final_balance']:,}` / "
            f"`{s['total_slashed_validators']:,}` / `{s['total_far_future_validators']:,}` |"
        ),
        (
            f"| On-Chain Pending / Locked / Callable Protocol Share ETH | "
            f"`{_fmt_wei_eth(s['total_pending_protocol_share_eth_wei'])} ETH` / "
            f"`{_fmt_wei_eth(s['total_locked_protocol_share_eth_wei'])} ETH` / "
            f"`{_fmt_wei_eth(s['total_callable_protocol_share_eth_wei'])} ETH` |"
        ),
        (
            f"| Projected Additional / At-Unlock Protocol Share ETH (`projection_only`) | "
            f"`+{_fmt_wei_eth(s['total_projected_additional_protocol_share_wei'])} ETH` / "
            f"`{_fmt_wei_eth(s['total_projected_protocol_share_at_unlock_wei'])} ETH` |"
        ),
    ]

    next_win = sched["next_unlock_window"]
    if next_win is not None:
        win_utc = (
            "N/A" if next_win["earliest_unlock_utc"] is None else next_win["earliest_unlock_utc"]
        )
        lines.append(
            f"| Next Unlock Window | `{next_win['address']}` (`{next_win['lifecycle_state']}`, "
            f"alert=`{next_win['alert_level']}`, countdown="
            f"`{_fmt_duration_seconds(next_win['seconds_until_unlock'])}`, UTC=`{win_utc}`, "
            f"pending=`{_fmt_wei_eth(next_win['pending_protocol_share_eth_wei'])} ETH`, "
            f"BE=`{_fmt_gwei_x1000(next_win['current_breakeven_base_fee_gwei_x1000'])} gwei`) |"
        )
    else:
        lines.append("| Next Unlock Window | `none (all drained or empty)` |")

    lines.extend(["", "## 3. Megapool Unlock Calendar (Ranked by Operational Urgency)", ""])
    if megapools:
        lines.extend(
            [
                (
                    "| Rank | Lifecycle State | Alert | Poll | Megapool | "
                    "Exit / Res / Ready / Slash | Max Epoch | Countdown | Earliest Unlock (UTC) | "
                    "Current Locked ETH | Pending ETH | Proj At-Unlock (`projection_only`) | "
                    "Current BE (gwei) |"
                ),
                (
                    "| ---: | --- | --- | ---: | --- | --- | ---: | --- | --- | "
                    "---: | ---: | ---: | ---: |"
                ),
            ]
        )
        for rank, mp in enumerate(megapools, start=1):
            max_ep = (
                "N/A"
                if mp["max_withdrawable_epoch"] is None
                else f"{mp['max_withdrawable_epoch']:,}"
            )
            unlock_utc = "N/A" if mp["earliest_unlock_utc"] is None else mp["earliest_unlock_utc"]
            clamp_tag = " [clamped]" if mp["accrual_projection"]["clamped"] else ""
            lines.append(
                f"| {rank} | `{mp['lifecycle_state']}` | `{mp['alert_level']}` | "
                f"`{mp['recommended_poll_interval_s']:,}s` | `{mp['address']}` | "
                f"`{mp['exiting_validator_count']}/{mp['exiting_validators_resolved']}/"
                f"{mp['validators_ready_for_final_balance']}/{mp['slashed_validator_count']}` | "
                f"`{max_ep}` | `{_fmt_duration_seconds(mp['seconds_until_unlock'])}` | "
                f"`{unlock_utc}` | "
                f"`{_fmt_wei_eth(mp['current_locked_protocol_share_eth_wei'])}` | "
                f"`{_fmt_wei_eth(mp['pending_protocol_share_eth_wei'])}` | "
                f"`{_fmt_wei_eth(mp['projected_protocol_share_at_unlock_wei'])}{clamp_tag}` | "
                f"`{_fmt_gwei_x1000(mp['current_breakeven_base_fee_gwei_x1000'])}` |"
            )
    else:
        lines.append("_No Megapools tracked._")

    lines.extend(["", "## 4. State-Transition Diff vs Previous Calendar", ""])
    if transitions is None:
        lines.append("_No previous calendar supplied (initial snapshot)._")
    else:
        lines.extend(
            [
                "| Metric | Value |",
                "| --- | --- |",
                f"| Previous Calendar SHA-256 | `{transitions['previous_calendar_sha256']}` |",
                (
                    f"| Elapsed Slots / Seconds / Exec Blocks | "
                    f"`{transitions['elapsed_slots']:,}` / `{transitions['elapsed_seconds']:,}s` / "
                    f"`{transitions['elapsed_execution_blocks']:,}` |"
                ),
                (
                    f"| Total Protocol Share Delta | "
                    f"`{_fmt_signed_wei_eth(transitions['total_protocol_share_delta_wei'])} ETH` |"
                ),
                (
                    "| Total Locked Protocol Share Delta | "
                    f"`{_fmt_signed_wei_eth(transitions['total_locked_protocol_share_delta_wei'])}"
                    " ETH` |"
                ),
                f"| Countdown Drift Detected | `{transitions['countdown_drift_detected']}` |",
                f"| State Changes | `{len(transitions['state_changes']):,}` |",
                (
                    "| Newly Unlocked Megapools | "
                    f"`{len(transitions['newly_unlocked_megapools']):,}` |"
                ),
                (
                    f"| Newly Ready / Newly Slashed Validators | "
                    f"`{len(transitions['newly_ready_for_final_balance_validators']):,}` / "
                    f"`{len(transitions['newly_slashed_validators']):,}` |"
                ),
            ]
        )
        if transitions["state_changes"]:
            lines.extend(["", "| Megapool | From State | To State |", "| --- | --- | --- |"])
            lines.extend(
                f"| `{sc['megapool']}` | `{sc['from_state']}` | `{sc['to_state']}` |"
                for sc in transitions["state_changes"]
            )
        if transitions["countdown_drifts"]:
            lines.extend(
                [
                    "",
                    "| Megapool | Previous Max Epoch | Current Max Epoch | Epoch Delta |",
                    "| --- | ---: | ---: | ---: |",
                ]
            )
            for dr in transitions["countdown_drifts"]:
                p_ep = (
                    "N/A"
                    if dr["previous_max_withdrawable_epoch"] is None
                    else f"{dr['previous_max_withdrawable_epoch']:,}"
                )
                c_ep = (
                    "N/A"
                    if dr["current_max_withdrawable_epoch"] is None
                    else f"{dr['current_max_withdrawable_epoch']:,}"
                )
                d_ep = "N/A" if dr["epoch_delta"] is None else f"{dr['epoch_delta']:+,}"
                lines.append(f"| `{dr['megapool']}` | `{p_ep}` | `{c_ep}` | `{d_ep}` |")

    return "\n".join(lines) + "\n"


__all__ = [
    "ALERT_IMMINENT",
    "ALERT_INFO",
    "ALERT_LEVELS_LOW_TO_HIGH",
    "ALERT_LEVEL_SET",
    "ALERT_TRANSIENT_AWAITING_PROOF",
    "ALERT_UNLOCKED_SHADOW_TRIGGER",
    "ALERT_WATCH",
    "BEACON_COUNTDOWN_SCHEMA",
    "BREAKEVEN_SPREAD_BPS",
    "CALENDAR_SCHEMA",
    "CHAIN_ID",
    "DEFAULT_MAX_PROJECTED_ADDITIONAL_ETH_WEI",
    "DEFAULT_MAX_PROJECTION_HORIZON_SECONDS",
    "DEFAULT_MEGAPOOL_1D_GAS",
    "DISCLAIMER",
    "EMPIRICAL_INVENTORY_0D_BURN_GAS",
    "EMPIRICAL_MEGAPOOL_DISTRIBUTE_GAS",
    "EXIT_UNLOCKS_SCHEMA",
    "FAR_FUTURE_EPOCH",
    "LIFECYCLE_STATES_ORDERED",
    "LIFECYCLE_STATE_SET",
    "LOCKED_LIFECYCLE_STATES",
    "MAINNET_GENESIS_TIME",
    "MAINNET_GENESIS_VALIDATORS_ROOT",
    "MAX_ALLOWED_PROJECTED_ADDITIONAL_ETH_WEI",
    "MAX_ALLOWED_PROJECTION_HORIZON_SECONDS",
    "MAX_MEGAPOOL_1D_GAS",
    "MIN_MEGAPOOL_1D_GAS",
    "POLL_INTERVAL_24H_TO_7D_S",
    "POLL_INTERVAL_DRAINED_S",
    "POLL_INTERVAL_GT_7D_S",
    "POLL_INTERVAL_LT_24H_S",
    "POLL_INTERVAL_TRANSIENT_OR_UNLOCKED_S",
    "SECONDS_7D",
    "SECONDS_24H",
    "SECONDS_PER_SLOT",
    "SLOTS_PER_EPOCH",
    "STATE_BEACON_WITHDRAWABLE_AWAITING_FINAL_PROOF",
    "STATE_DISTRIBUTED_OR_DRAINED",
    "STATE_EXECUTION_UNLOCKED_CALLABLE",
    "STATE_EXITING_SCHEDULED",
    "STATE_IMMINENT_WINDOW_LT_24H",
    "STATE_SLASHED_LONG_DELAY",
    "STATE_UNKNOWN_FAR_FUTURE",
    "UNLOCKED_LIFECYCLE_STATES",
    "StrictJsonError",
    "build_saturn_unlock_calendar",
    "classify_megapool_lifecycle_state",
    "compute_bounded_accrual_projection",
    "compute_breakeven_base_fee_gwei_x1000",
    "compute_breakeven_base_fee_wei",
    "determine_alert_level",
    "determine_recommended_poll_interval_s",
    "format_utc_timestamp",
    "megapool_calendar_sort_key",
    "render_saturn_unlock_calendar_markdown",
    "seal_saturn_unlock_calendar_report",
    "strict_json_loads",
    "verify_beacon_unlock_countdown_input",
    "verify_saturn_exit_unlock_input",
    "verify_saturn_unlock_calendar_report",
    "verify_saturn_unlock_calendar_transition",
]
