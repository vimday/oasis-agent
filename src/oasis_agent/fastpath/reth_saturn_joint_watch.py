"""Zero-float Unified Saturn-1 CL + EL Joint Rolling Time-Series Watcher.

Composes a fail-closed verified Consensus-Layer exit-queue unlock watcher report
(``oasis.reth-saturn-unlock-watcher.v1``), a fail-closed verified Execution-Layer Megapool
balance & DepositPool surge watch report (``oasis.reth-saturn-el-balance-watch.v1``), and an
optional prior sealed joint watch report (``oasis.reth-saturn-joint-watch.v1``) into a single
canonically sealed, deterministically verifiable rolling time-series artifact
(``oasis.reth-saturn-joint-watch.v1``).

Core guarantees:
1. Fail-closed verification of BOTH input reports (CL watcher + EL balance watch) and the
   optional prior joint watch report before composing any field.
2. Strict Ethereum Mainnet cross-layer linkage:
   - ``chain_id == 1`` across both layers (and prior joint tick when supplied).
   - ``el_balance_watch_report`` MUST explicitly join ``cl_watcher_report`` with
     ``cl_source_schema == "oasis.reth-saturn-unlock-watcher.v1"``,
     ``cl_source_sha256 == cl_watcher_report["report_sha256"]``,
     ``cl_strictly_linked_to_baseline is True``, matching ``baseline_exit_unlocks_sha256``,
     matching CL head metadata & verdict, identical tracked Megapool address set, and matching
     per-Megapool CL countdown / lifecycle fields.
3. Strict monotonic rolling time-series progression across chained ticks:
   - ``sequence_index == prior_sequence_index + 1`` (starting at ``1``).
   - ``current_head_slot >= prior_head_slot`` and ``current_head_timestamp_s >= prior_head_ts``
     with same-slot head-root consistency.
   - ``current_el_block >= prior_el_block`` and ``current_el_timestamp >= prior_el_ts`` with
     same-block hash consistency.
   - Compact immutable ``rolling_history`` (default cap ``64`` ticks) plus exact pure-integer
     per-tick deltas (``tick_*``) and origin-anchored cumulative deltas (``cumulative_*``).
4. Unified per-Megapool CL+EL status rows sorted ascending by
   ``earliest_unlock_utc_timestamp_s`` (then lowercase Megapool address), combining CL
   countdown, lifecycle state, crossed horizons, EL balance, EL deltas vs baseline & vs prior
   tick, and ``early_pre_window_activity``.
5. Deterministic 7-tier joint severity verdict (``joint_verdict``) in strict lowest-to-highest
   precedence:
   ``quiet_countdown`` < ``horizon_crossed`` < ``deposit_pool_surge_observed`` <
   ``validator_state_changed`` < ``megapool_balance_activity`` < ``imminent_unlock_window`` <
   ``unlocked_shadow_trigger``.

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

import copy
import re
from collections.abc import Mapping
from typing import Any, Final
from urllib.parse import urlsplit

from oasis_agent.fastpath.reth_saturn_el_balance_watch import (
    CAPTURE_MODE_LIVE_EL_PROBE,
    CL_APPROACHING_OR_CROSSED_STATES,
    EL_BALANCE_WATCH_SCHEMA,
    EL_WATCH_VERDICT_SET,
    LIVE_EL_EXPECTED_REQUESTS,
    LIVE_EL_ROCKET_STORAGE_EXPECTED_REQUESTS,
    MAX_LIVE_EL_REQUESTS,
    MIN_LIVE_EL_REQUESTS,
    RETH_TOKEN_ADDRESS,
    ROCKET_DEPOSIT_POOL_ADDRESS,
    ROCKET_DEPOSIT_POOL_KEY_HEX,
    ROCKET_STORAGE_ADDRESS,
    determine_el_watch_verdict,
    verify_saturn_el_balance_watch_report,
)
from oasis_agent.fastpath.reth_saturn_el_balance_watch import (
    VERDICT_DEPOSIT_POOL_SURGE_OBSERVED as EL_VERDICT_DEPOSIT_POOL_SURGE_OBSERVED,
)
from oasis_agent.fastpath.reth_saturn_el_balance_watch import (
    VERDICT_EARLY_UNLOCK_SHADOW_TRIGGER as EL_VERDICT_EARLY_UNLOCK_SHADOW_TRIGGER,
)
from oasis_agent.fastpath.reth_saturn_el_balance_watch import (
    VERDICT_MEGAPOOL_BALANCE_CREDITED as EL_VERDICT_MEGAPOOL_BALANCE_CREDITED,
)
from oasis_agent.fastpath.reth_saturn_el_balance_watch import (
    VERDICT_MEGAPOOL_BALANCE_DISTRIBUTED as EL_VERDICT_MEGAPOOL_BALANCE_DISTRIBUTED,
)
from oasis_agent.fastpath.reth_saturn_unlock_calendar import (
    ALERT_LEVEL_SET,
    CHAIN_ID,
    EXIT_UNLOCKS_SCHEMA,
    EXIT_WATCH_STATUSES,
    LIFECYCLE_STATE_SET,
    MAX_TRACKED_MEGAPOOLS,
    NONE_SECONDS_SORT_SENTINEL,
    SECONDS_24H,
    SLOTS_PER_EPOCH,
    WAD,
    ZERO_ADDRESS,
    ZERO_HASH32,
    StrictJsonError,
    format_utc_timestamp,
    strict_json_loads,
)
from oasis_agent.fastpath.reth_saturn_unlock_watcher import (
    CAPTURE_MODE_LIVE_BEACON_REFRESH,
    DIFF_STATUS_REMOVED,
    DIFF_STATUS_SET,
    MAX_LIVE_BEACON_REQUESTS,
    WATCHER_SCHEMA,
    WATCHER_VERDICT_SET,
    verify_saturn_unlock_watcher_report,
)
from oasis_agent.fastpath.reth_saturn_unlock_watcher import (
    VERDICT_HORIZON_CROSSED as CL_VERDICT_HORIZON_CROSSED,
)
from oasis_agent.fastpath.reth_saturn_unlock_watcher import (
    VERDICT_IMMINENT_UNLOCK_WINDOW as CL_VERDICT_IMMINENT_UNLOCK_WINDOW,
)
from oasis_agent.fastpath.reth_saturn_unlock_watcher import (
    VERDICT_QUEUE_COMPOSITION_CHANGED as CL_VERDICT_QUEUE_COMPOSITION_CHANGED,
)
from oasis_agent.fastpath.reth_saturn_unlock_watcher import (
    VERDICT_UNLOCKED_SHADOW_TRIGGER as CL_VERDICT_UNLOCKED_SHADOW_TRIGGER,
)
from oasis_agent.fastpath.reth_saturn_unlock_watcher import (
    VERDICT_VALIDATOR_STATE_CHANGED as CL_VERDICT_VALIDATOR_STATE_CHANGED,
)
from oasis_agent.models.common import canonical_json, sha256_hex

JOINT_WATCH_SCHEMA: Final[str] = "oasis.reth-saturn-joint-watch.v1"

DISCLAIMER: Final[str] = (
    "Observation and shadow watch artifact only. Non-executable: zero signing, zero broadcasts, "
    "zero paid RPC (rpc_cost_usd_micros: 0), and strictly excluded from the direct-pool 5 bps "
    "release gate."
)

CAPTURE_MODE_OFFLINE_COMPOSITION: Final[str] = "offline_composition"
CAPTURE_MODE_LIVE_JOINT_REFRESH: Final[str] = "live_joint_refresh"
CAPTURE_MODES: Final[frozenset[str]] = frozenset(
    {CAPTURE_MODE_OFFLINE_COMPOSITION, CAPTURE_MODE_LIVE_JOINT_REFRESH}
)

LIVE_JOINT_EXPECTED_BEACON_REQUESTS: Final[int] = 4
LIVE_JOINT_EXPECTED_EL_REQUESTS: Final[int] = LIVE_EL_EXPECTED_REQUESTS
LIVE_JOINT_EXPECTED_TOTAL_REQUESTS: Final[int] = (
    LIVE_JOINT_EXPECTED_BEACON_REQUESTS + LIVE_JOINT_EXPECTED_EL_REQUESTS
)
LIVE_JOINT_ROCKET_STORAGE_EXPECTED_EL_REQUESTS: Final[int] = (
    LIVE_EL_ROCKET_STORAGE_EXPECTED_REQUESTS
)
LIVE_JOINT_ROCKET_STORAGE_EXPECTED_TOTAL_REQUESTS: Final[int] = (
    LIVE_JOINT_EXPECTED_BEACON_REQUESTS + LIVE_JOINT_ROCKET_STORAGE_EXPECTED_EL_REQUESTS
)
MIN_LIVE_BEACON_REQUESTS: Final[int] = 1
MAX_LIVE_JOINT_TOTAL_REQUESTS: Final[int] = MAX_LIVE_BEACON_REQUESTS + MAX_LIVE_EL_REQUESTS
UINT256_MAX: Final[int] = (1 << 256) - 1

DEFAULT_MAX_HISTORY_TICKS: Final[int] = 64
MIN_HISTORY_TICKS: Final[int] = 1
MAX_HISTORY_TICKS: Final[int] = 256

# Deterministic 7-tier joint severity verdicts in strict lowest-to-highest precedence order.
VERDICT_QUIET_COUNTDOWN: Final[str] = "quiet_countdown"
VERDICT_HORIZON_CROSSED: Final[str] = "horizon_crossed"
VERDICT_DEPOSIT_POOL_SURGE_OBSERVED: Final[str] = "deposit_pool_surge_observed"
VERDICT_VALIDATOR_STATE_CHANGED: Final[str] = "validator_state_changed"
VERDICT_MEGAPOOL_BALANCE_ACTIVITY: Final[str] = "megapool_balance_activity"
VERDICT_IMMINENT_UNLOCK_WINDOW: Final[str] = "imminent_unlock_window"
VERDICT_UNLOCKED_SHADOW_TRIGGER: Final[str] = "unlocked_shadow_trigger"

JOINT_VERDICTS_LOW_TO_HIGH: Final[tuple[str, ...]] = (
    VERDICT_QUIET_COUNTDOWN,
    VERDICT_HORIZON_CROSSED,
    VERDICT_DEPOSIT_POOL_SURGE_OBSERVED,
    VERDICT_VALIDATOR_STATE_CHANGED,
    VERDICT_MEGAPOOL_BALANCE_ACTIVITY,
    VERDICT_IMMINENT_UNLOCK_WINDOW,
    VERDICT_UNLOCKED_SHADOW_TRIGGER,
)
JOINT_VERDICT_SET: Final[frozenset[str]] = frozenset(JOINT_VERDICTS_LOW_TO_HIGH)

_CL_CAPTURE_MODES: Final[frozenset[str]] = frozenset(
    {"offline_diff", CAPTURE_MODE_LIVE_BEACON_REFRESH}
)
_EL_CAPTURE_MODES: Final[frozenset[str]] = frozenset(
    {"offline_snapshot", CAPTURE_MODE_LIVE_EL_PROBE}
)

_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_LOWER_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{40}$")
_LOWER_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_POS_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^[1-9][0-9]*$")
_SIGNED_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|-?[1-9][0-9]*)$")

_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "disclaimer",
        "sequence_index",
        "provenance",
        "parameters",
        "cl_snapshot",
        "el_snapshot",
        "series_origin",
        "prior_joint",
        "rolling_deltas",
        "rolling_history",
        "joint_verdict",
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

_REPORT_KEYS_WITH_AUDIT: Final[frozenset[str]] = _REPORT_KEYS | frozenset(
    {"burnable_collateral_audit"}
)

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

_PROVENANCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "chain_id",
        "rpc_cost_usd_micros",
        "capture_mode",
        "beacon_requests_used",
        "el_requests_used",
        "total_requests_used",
        "beacon_url_redacted",
        "el_rpc_url_redacted",
        "baseline_exit_unlocks_schema",
        "baseline_exit_unlocks_sha256",
        "cl_watcher_schema",
        "cl_watcher_sha256",
        "cl_watcher_file_sha256",
        "cl_capture_mode",
        "el_watch_schema",
        "el_watch_sha256",
        "el_watch_file_sha256",
        "el_capture_mode",
        "prior_joint_watch_schema",
        "prior_joint_watch_sha256",
        "prior_joint_watch_file_sha256",
        "joint_binding_sha256",
    }
)

_PARAMETERS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "max_history_ticks",
        "max_live_beacon_requests",
        "max_live_el_requests",
        "max_live_joint_total_requests",
        "cl_horizon_alert_thresholds_s",
        "el_credit_alert_threshold_wei",
        "el_deposit_pool_surge_threshold_wei",
        "el_early_unlock_trigger_threshold_wei",
        "el_cl_approaching_window_s",
    }
)

_CL_SNAPSHOT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "report_sha256",
        "baseline_calendar_sha256",
        "current_calendar_sha256",
        "baseline_exit_unlocks_sha256",
        "current_exit_unlocks_sha256",
        "head_slot",
        "head_epoch",
        "head_root",
        "head_timestamp_s",
        "head_utc",
        "head_slot_delta_vs_baseline",
        "elapsed_wall_seconds_vs_baseline",
        "slot_clock_drift_s",
        "global_alert_level",
        "watcher_status_verdict",
        "horizon_crossing_count",
        "validator_transition_count",
        "newly_slashed_validator_count",
        "imminent_unlock_cluster_count",
        "next_recommended_check_seconds",
        "next_recommended_check_timestamp_s",
        "next_recommended_check_utc",
        "source_beacon_requests_used",
    }
)

_EL_SNAPSHOT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "report_sha256",
        "baseline_block_number",
        "baseline_block_hash",
        "block_number",
        "block_hash",
        "parent_hash",
        "block_timestamp",
        "block_utc",
        "block_delta_vs_baseline",
        "elapsed_block_timestamp_s_vs_baseline",
        "base_fee_wei",
        "deposit_pool_balance_wei",
        "deposit_pool_delta_vs_baseline_wei",
        "deposit_pool_surge_detected",
        "reth_exchange_rate_wad",
        "reth_exchange_rate_delta_vs_baseline_wad",
        "el_watch_verdict",
        "credited_megapool_count",
        "distributed_megapool_count",
        "early_unlock_credit_trigger_count",
        "early_pre_window_activity_count",
        "cl_window_approaching_or_crossed",
        "source_el_requests_used",
    }
)

_SERIES_ORIGIN_KEYS: Final[frozenset[str]] = frozenset(
    {
        "sequence_index",
        "head_slot",
        "head_epoch",
        "head_timestamp_s",
        "head_utc",
        "el_block_number",
        "el_block_hash",
        "el_block_timestamp",
        "el_block_utc",
        "deposit_pool_balance_wei",
        "total_megapool_balance_wei",
        "reth_exchange_rate_wad",
        "cl_watcher_sha256",
        "el_watch_sha256",
    }
)

_PRIOR_JOINT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "report_sha256",
        "sequence_index",
        "head_slot",
        "head_epoch",
        "head_root",
        "head_timestamp_s",
        "head_utc",
        "el_block_number",
        "el_block_hash",
        "el_block_timestamp",
        "el_block_utc",
        "deposit_pool_balance_wei",
        "total_megapool_balance_wei",
        "reth_exchange_rate_wad",
        "joint_verdict",
        "cl_watcher_sha256",
        "el_watch_sha256",
    }
)

_ROLLING_DELTAS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "tick_head_slot_delta",
        "tick_el_block_delta",
        "tick_elapsed_cl_seconds",
        "tick_elapsed_el_seconds",
        "tick_deposit_pool_delta_wei",
        "tick_megapool_balance_delta_wei",
        "tick_reth_exchange_rate_delta_wad",
        "cumulative_head_slot_delta",
        "cumulative_el_block_delta",
        "cumulative_elapsed_cl_seconds",
        "cumulative_elapsed_el_seconds",
        "cumulative_deposit_pool_delta_wei",
        "cumulative_megapool_balance_delta_wei",
        "cumulative_reth_exchange_rate_delta_wad",
    }
)

_HISTORY_TICK_KEYS: Final[frozenset[str]] = frozenset(
    {
        "sequence_index",
        "head_slot",
        "head_utc",
        "el_block_number",
        "deposit_pool_balance_wei",
        "total_megapool_balance_wei",
        "earliest_countdown_s",
        "joint_verdict",
        "cl_watcher_sha256",
        "el_watch_sha256",
    }
)

_MEGAPOOL_ROW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "megapool",
        "node_address",
        "cl_diff_status",
        "lifecycle_state",
        "lifecycle_state_changed",
        "alert_level",
        "exiting_validator_count",
        "slashed_validator_count",
        "validator_transition_count",
        "earliest_unlock_utc_timestamp_s",
        "earliest_unlock_utc",
        "seconds_until_unlock",
        "countdown_delta_s",
        "expected_unlock_eth_wei",
        "crossed_thresholds_s",
        "el_baseline_watch_status",
        "el_baseline_eth_balance_wei",
        "el_current_eth_balance_wei",
        "el_balance_delta_vs_baseline_wei",
        "el_prior_tick_eth_balance_wei",
        "el_balance_delta_vs_prior_tick_wei",
        "el_early_credit_detected",
        "el_early_distribution_detected",
        "el_early_unlock_credit_trigger",
        "early_pre_window_activity",
    }
)

_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "joint_verdict",
        "material_activity_detected",
        "sequence_index",
        "rolling_history_count",
        "tracked_megapool_count",
        "cl_watcher_verdict",
        "el_watch_verdict",
        "deposit_pool_balance_wei",
        "deposit_pool_surge_detected",
        "total_baseline_megapool_balance_wei",
        "total_current_megapool_balance_wei",
        "total_megapool_balance_delta_vs_baseline_wei",
        "tick_deposit_pool_delta_wei",
        "tick_megapool_balance_delta_wei",
        "cumulative_head_slot_delta",
        "cumulative_el_block_delta",
        "cumulative_deposit_pool_delta_wei",
        "cumulative_megapool_balance_delta_wei",
        "credited_megapool_count",
        "distributed_megapool_count",
        "early_unlock_credit_trigger_count",
        "early_pre_window_activity_count",
        "horizon_crossing_count",
        "validator_transition_count",
        "earliest_megapool",
        "earliest_unlock_utc_timestamp_s",
        "earliest_unlock_utc",
        "earliest_countdown_s",
        "next_recommended_check_seconds",
        "next_recommended_check_utc",
    }
)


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


def _is_strictly_descending_nonneg_ints(values: object) -> bool:
    if not isinstance(values, list):
        return False
    prev: int | None = None
    for item in values:
        if not _is_nonneg_int(item):
            return False
        if prev is not None and item >= prev:
            return False
        prev = item
    return True


def compute_joint_binding_sha256(
    *,
    chain_id: int,
    baseline_exit_unlocks_sha256: str,
    cl_watcher_sha256: str,
    el_watch_sha256: str,
    prior_joint_watch_sha256: str | None,
    sequence_index: int,
    burnable_collateral_audit: Mapping[str, Any] | None = None,
) -> str:
    """Compute canonical joint binding digest across chain, baseline, CL, EL, prior, sequence."""
    payload: dict[str, Any] = {
        "chain_id": chain_id,
        "baseline_exit_unlocks_sha256": baseline_exit_unlocks_sha256,
        "cl_watcher_sha256": cl_watcher_sha256,
        "el_watch_sha256": el_watch_sha256,
        "prior_joint_watch_sha256": prior_joint_watch_sha256,
        "sequence_index": sequence_index,
    }
    if burnable_collateral_audit is not None:
        payload["burnable_collateral_audit"] = burnable_collateral_audit
    return sha256_hex(canonical_json(payload))


# ---------------------------------------------------------------------------
# Deterministic sorting & 7-tier joint severity verdict
# ---------------------------------------------------------------------------


def megapool_joint_watch_sort_key(row: Mapping[str, Any]) -> tuple[int, int, str]:
    """Deterministic sort key: earliest CL unlock UTC ascending, then lowercase address."""
    ts = row["earliest_unlock_utc_timestamp_s"]
    if ts is None:
        return (1, NONE_SECONDS_SORT_SENTINEL, str(row["megapool"]))
    return (0, int(ts), str(row["megapool"]))


def determine_joint_watch_verdict(
    *,
    cl_watcher_verdict: str,
    el_watch_verdict: str,
    deposit_pool_surge_detected: bool,
    credited_megapool_count: int,
    distributed_megapool_count: int,
    horizon_crossing_count: int,
) -> str:
    """Return the deterministic 7-tier joint severity verdict in strict precedence order.

    Precedence (highest to lowest):
      7. ``unlocked_shadow_trigger``: CL ``unlocked_shadow_trigger`` OR EL
         ``early_unlock_shadow_trigger`` (remains strictly ``shadow_only=True``,
         ``execution_eligible=False``).
      6. ``imminent_unlock_window``: CL ``imminent_unlock_window``.
      5. ``megapool_balance_activity``: EL ``megapool_balance_credited`` or
         ``megapool_balance_distributed`` (or non-zero credited/distributed Megapool count).
      4. ``validator_state_changed``: CL ``validator_state_changed`` or
         ``queue_composition_changed``.
      3. ``deposit_pool_surge_observed``: ``deposit_pool_surge_detected`` OR EL
         ``deposit_pool_surge_observed``.
      2. ``horizon_crossed``: CL ``horizon_crossed`` OR ``horizon_crossing_count > 0``.
      1. ``quiet_countdown``: none of the above.
    """
    if (
        cl_watcher_verdict == CL_VERDICT_UNLOCKED_SHADOW_TRIGGER
        or el_watch_verdict == EL_VERDICT_EARLY_UNLOCK_SHADOW_TRIGGER
    ):
        return VERDICT_UNLOCKED_SHADOW_TRIGGER

    if cl_watcher_verdict == CL_VERDICT_IMMINENT_UNLOCK_WINDOW:
        return VERDICT_IMMINENT_UNLOCK_WINDOW

    if (
        el_watch_verdict
        in (EL_VERDICT_MEGAPOOL_BALANCE_CREDITED, EL_VERDICT_MEGAPOOL_BALANCE_DISTRIBUTED)
        or credited_megapool_count > 0
        or distributed_megapool_count > 0
    ):
        return VERDICT_MEGAPOOL_BALANCE_ACTIVITY

    if cl_watcher_verdict in (
        CL_VERDICT_VALIDATOR_STATE_CHANGED,
        CL_VERDICT_QUEUE_COMPOSITION_CHANGED,
    ):
        return VERDICT_VALIDATOR_STATE_CHANGED

    if deposit_pool_surge_detected or el_watch_verdict == EL_VERDICT_DEPOSIT_POOL_SURGE_OBSERVED:
        return VERDICT_DEPOSIT_POOL_SURGE_OBSERVED

    if cl_watcher_verdict == CL_VERDICT_HORIZON_CROSSED or horizon_crossing_count > 0:
        return VERDICT_HORIZON_CROSSED

    return VERDICT_QUIET_COUNTDOWN


# ---------------------------------------------------------------------------
# Sealing & builder helpers
# ---------------------------------------------------------------------------


def seal_saturn_joint_watch_report(body: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` over all fields except ``report_sha256``."""
    stripped = {k: v for k, v in body.items() if k != "report_sha256"}
    digest = sha256_hex(canonical_json(stripped))
    out = dict(stripped)
    out["report_sha256"] = digest
    return out


def _validate_cross_layer_linkage(
    cl_watcher_report: Mapping[str, Any],
    el_balance_watch_report: Mapping[str, Any],
) -> tuple[dict[str, Mapping[str, Any]], dict[str, Mapping[str, Any]]]:
    """Fail-closed cross-layer validation between verified CL watcher and EL balance watch."""
    cl_prov = cl_watcher_report["provenance"]
    el_prov = el_balance_watch_report["provenance"]
    if cl_prov["chain_id"] != CHAIN_ID or el_prov["chain_id"] != CHAIN_ID:
        raise ValueError(f"both CL and EL reports must be pinned to Ethereum Mainnet ({CHAIN_ID})")

    el_cl_ctx = el_balance_watch_report["cl_context"]
    if not isinstance(el_cl_ctx, Mapping):
        raise ValueError(
            "el_balance_watch_report must include a verified CL join (cl_context is None)"
        )

    cl_sha = str(cl_watcher_report["report_sha256"])
    if (
        el_prov["cl_source_schema"] != WATCHER_SCHEMA
        or el_cl_ctx["source_schema"] != WATCHER_SCHEMA
    ):
        raise ValueError(
            f"el_balance_watch_report must join {WATCHER_SCHEMA}, "
            f"got {el_prov['cl_source_schema']!r}"
        )
    if el_prov["cl_source_sha256"] != cl_sha or el_cl_ctx["report_sha256"] != cl_sha:
        raise ValueError(
            "cross-layer linkage mismatch: el_balance_watch_report cl_source_sha256 does not "
            "match cl_watcher_report report_sha256"
        )
    if (
        el_prov["cl_strictly_linked_to_baseline"] is not True
        or el_cl_ctx["strictly_linked_to_baseline"] is not True
    ):
        raise ValueError(
            "cross-layer linkage rejected: el_balance_watch_report CL join must be strictly "
            "linked to baseline_exit_unlocks"
        )

    cl_base_exit_sha = str(cl_prov["baseline_exit_unlocks_sha256"])
    el_base_exit_sha = str(el_prov["baseline_exit_unlocks_sha256"])
    if cl_base_exit_sha != el_base_exit_sha:
        raise ValueError(
            "cross-layer linkage mismatch: baseline_exit_unlocks_sha256 differs between CL "
            "watcher and EL balance watch"
        )

    cl_curr_snap = cl_watcher_report["calendar_snapshots"]["current"]
    if (
        int(el_cl_ctx["beacon_head_slot"]) != int(cl_curr_snap["beacon_head_slot"])
        or int(el_cl_ctx["beacon_head_epoch"]) != int(cl_curr_snap["beacon_head_epoch"])
        or int(el_cl_ctx["beacon_head_timestamp_s"]) != int(cl_curr_snap["beacon_head_timestamp_s"])
        or str(el_cl_ctx["global_alert_level"])
        != str(cl_watcher_report["summary"]["current_global_alert_level"])
        or str(el_cl_ctx["watcher_status_verdict"])
        != str(cl_watcher_report["watcher_status_verdict"])
    ):
        raise ValueError(
            "cross-layer linkage mismatch: el_balance_watch_report cl_context diverges from "
            "cl_watcher_report"
        )

    cl_active_by_mp: dict[str, Mapping[str, Any]] = {}
    for diff_row in cl_watcher_report["megapool_diffs"]:
        if diff_row["diff_status"] == DIFF_STATUS_REMOVED:
            continue
        addr = str(diff_row["megapool"])
        if addr in cl_active_by_mp:
            raise ValueError(f"duplicate active Megapool in cl_watcher_report: {addr}")
        cl_active_by_mp[addr] = diff_row

    el_by_mp: dict[str, Mapping[str, Any]] = {}
    for el_row in el_balance_watch_report["megapools"]:
        addr = str(el_row["megapool"])
        if addr in el_by_mp:
            raise ValueError(f"duplicate Megapool in el_balance_watch_report: {addr}")
        el_by_mp[addr] = el_row

    if not el_by_mp or len(el_by_mp) > MAX_TRACKED_MEGAPOOLS:
        raise ValueError(f"tracked Megapool count out of bounds: {len(el_by_mp)}")
    if set(cl_active_by_mp) != set(el_by_mp):
        raise ValueError(
            "cross-layer linkage mismatch: tracked Megapool address set differs between CL "
            "watcher and EL balance watch"
        )

    for addr, el_row in el_by_mp.items():
        cl_row = cl_active_by_mp[addr]
        if (
            el_row["cl_lifecycle_state"] != cl_row["current_lifecycle_state"]
            or el_row["cl_earliest_unlock_utc_timestamp_s"]
            != cl_row["current_earliest_unlock_utc_timestamp_s"]
            or el_row["cl_earliest_unlock_utc"] != cl_row["current_earliest_unlock_utc"]
            or el_row["cl_seconds_until_unlock"] != cl_row["current_countdown_s"]
            or el_row["cl_expected_unlock_eth_wei"] != cl_row["current_eth_to_unlock_wei"]
            or el_row["cl_alert_level"] != cl_row["current_alert_level"]
        ):
            raise ValueError(
                f"cross-layer linkage mismatch: per-Megapool CL fields diverge for {addr}"
            )

    return cl_active_by_mp, el_by_mp


def _validate_builder_capture_and_params(
    *,
    capture_mode: str,
    beacon_requests_used: int,
    el_requests_used: int,
    beacon_url_redacted: str | None,
    el_rpc_url_redacted: str | None,
    max_history_ticks: int,
    cl_watcher_report: Mapping[str, Any],
    el_balance_watch_report: Mapping[str, Any],
    cl_watcher_file_sha256: str | None,
    el_watch_file_sha256: str | None,
    prior_joint_watch_file_sha256: str | None,
    prior_joint_watch_report: Mapping[str, Any] | None,
) -> tuple[int, int, str | None, str | None]:
    if capture_mode not in CAPTURE_MODES:
        raise ValueError(f"unsupported capture_mode: {capture_mode!r}")
    if not _is_int(max_history_ticks) or not (
        MIN_HISTORY_TICKS <= max_history_ticks <= MAX_HISTORY_TICKS
    ):
        raise ValueError(
            f"max_history_ticks must be an int in {MIN_HISTORY_TICKS}..{MAX_HISTORY_TICKS}"
        )
    if not _is_nonneg_int(beacon_requests_used):
        raise ValueError("beacon_requests_used must be a non-negative int")
    if not _is_nonneg_int(el_requests_used):
        raise ValueError("el_requests_used must be a non-negative int")
    if not _is_opt_sha256(cl_watcher_file_sha256):
        raise ValueError("cl_watcher_file_sha256 must be a lowercase 64-hex sha256 or None")
    if not _is_opt_sha256(el_watch_file_sha256):
        raise ValueError("el_watch_file_sha256 must be a lowercase 64-hex sha256 or None")
    if not _is_opt_sha256(prior_joint_watch_file_sha256):
        raise ValueError("prior_joint_watch_file_sha256 must be a lowercase 64-hex sha256 or None")
    if prior_joint_watch_report is None and prior_joint_watch_file_sha256 is not None:
        raise ValueError(
            "prior_joint_watch_file_sha256 cannot be set without prior_joint_watch_report"
        )

    cl_prov = cl_watcher_report["provenance"]
    el_prov = el_balance_watch_report["provenance"]

    if capture_mode == CAPTURE_MODE_LIVE_JOINT_REFRESH:
        if cl_prov["capture_mode"] != CAPTURE_MODE_LIVE_BEACON_REFRESH:
            raise ValueError(
                "live_joint_refresh requires cl_watcher_report captured in live_beacon_refresh"
            )
        if el_prov["capture_mode"] != CAPTURE_MODE_LIVE_EL_PROBE:
            raise ValueError(
                "live_joint_refresh requires el_balance_watch_report captured in live_el_probe"
            )
        if not (MIN_LIVE_BEACON_REQUESTS <= beacon_requests_used <= MAX_LIVE_BEACON_REQUESTS):
            raise ValueError(
                f"live_joint_refresh requires beacon_requests_used in "
                f"{MIN_LIVE_BEACON_REQUESTS}..{MAX_LIVE_BEACON_REQUESTS}"
            )
        if beacon_requests_used != int(cl_prov["beacon_requests_used"]):
            raise ValueError("live_joint_refresh beacon_requests_used must match cl_watcher_report")
        min_live_el_reqs = (
            LIVE_EL_ROCKET_STORAGE_EXPECTED_REQUESTS
            if "burnable_collateral_audit" in el_balance_watch_report
            else MIN_LIVE_EL_REQUESTS
        )
        if not (min_live_el_reqs <= el_requests_used <= MAX_LIVE_EL_REQUESTS):
            raise ValueError(
                f"live_joint_refresh requires el_requests_used in "
                f"{min_live_el_reqs}..{MAX_LIVE_EL_REQUESTS}"
            )
        if el_requests_used != int(el_prov["el_requests_used"]):
            raise ValueError(
                "live_joint_refresh el_requests_used must match el_balance_watch_report"
            )
        resolved_beacon_url = (
            str(cl_prov["beacon_url_redacted"])
            if beacon_url_redacted is None
            else beacon_url_redacted
        )
        resolved_el_url = (
            str(el_prov["rpc_url_redacted"]) if el_rpc_url_redacted is None else el_rpc_url_redacted
        )
        if not _is_valid_redacted_https_url(resolved_beacon_url):
            raise ValueError("live_joint_refresh requires a valid redacted HTTPS beacon_url")
        if not _is_valid_redacted_https_url(resolved_el_url):
            raise ValueError("live_joint_refresh requires a valid redacted HTTPS el_rpc_url")
        if resolved_beacon_url != cl_prov["beacon_url_redacted"]:
            raise ValueError("beacon_url_redacted must match cl_watcher_report")
        if resolved_el_url != el_prov["rpc_url_redacted"]:
            raise ValueError("el_rpc_url_redacted must match el_balance_watch_report")
        return beacon_requests_used, el_requests_used, resolved_beacon_url, resolved_el_url

    # offline_composition
    if beacon_requests_used != 0 or el_requests_used != 0:
        raise ValueError("offline_composition requires beacon_requests_used == 0 and el == 0")
    if beacon_url_redacted is not None and not _is_valid_redacted_https_url(beacon_url_redacted):
        raise ValueError("beacon_url_redacted must be a valid redacted HTTPS URL or None")
    if el_rpc_url_redacted is not None and not _is_valid_redacted_https_url(el_rpc_url_redacted):
        raise ValueError("el_rpc_url_redacted must be a valid redacted HTTPS URL or None")
    return 0, 0, beacon_url_redacted, el_rpc_url_redacted


def build_saturn_joint_watch_report(
    cl_watcher_report: Mapping[str, Any],
    el_balance_watch_report: Mapping[str, Any],
    *,
    prior_joint_watch_report: Mapping[str, Any] | None = None,
    capture_mode: str = CAPTURE_MODE_OFFLINE_COMPOSITION,
    beacon_requests_used: int = 0,
    el_requests_used: int = 0,
    beacon_url_redacted: str | None = None,
    el_rpc_url_redacted: str | None = None,
    max_history_ticks: int = DEFAULT_MAX_HISTORY_TICKS,
    cl_watcher_file_sha256: str | None = None,
    el_watch_file_sha256: str | None = None,
    prior_joint_watch_file_sha256: str | None = None,
) -> dict[str, Any]:
    """Compose and seal a fail-closed ``oasis.reth-saturn-joint-watch.v1`` rolling report."""
    if not verify_saturn_unlock_watcher_report(cl_watcher_report):
        raise ValueError(f"cl_watcher_report failed fail-closed {WATCHER_SCHEMA} verification")
    if not verify_saturn_el_balance_watch_report(el_balance_watch_report):
        raise ValueError(
            f"el_balance_watch_report failed fail-closed {EL_BALANCE_WATCH_SCHEMA} verification"
        )

    cl_active_by_mp, el_by_mp = _validate_cross_layer_linkage(
        cl_watcher_report,
        el_balance_watch_report,
    )

    resolved_b_reqs, resolved_e_reqs, resolved_b_url, resolved_e_url = (
        _validate_builder_capture_and_params(
            capture_mode=capture_mode,
            beacon_requests_used=beacon_requests_used,
            el_requests_used=el_requests_used,
            beacon_url_redacted=beacon_url_redacted,
            el_rpc_url_redacted=el_rpc_url_redacted,
            max_history_ticks=max_history_ticks,
            cl_watcher_report=cl_watcher_report,
            el_balance_watch_report=el_balance_watch_report,
            cl_watcher_file_sha256=cl_watcher_file_sha256,
            el_watch_file_sha256=el_watch_file_sha256,
            prior_joint_watch_file_sha256=prior_joint_watch_file_sha256,
            prior_joint_watch_report=prior_joint_watch_report,
        )
    )

    cl_prov = cl_watcher_report["provenance"]
    cl_curr_snap = cl_watcher_report["calendar_snapshots"]["current"]
    cl_delta = cl_watcher_report["beacon_delta"]
    cl_summary = cl_watcher_report["summary"]
    cl_params = cl_watcher_report["parameters"]

    el_prov = el_balance_watch_report["provenance"]
    el_base = el_balance_watch_report["baseline_el"]
    el_curr = el_balance_watch_report["current_el"]
    el_delta = el_balance_watch_report["el_delta"]
    el_summary = el_balance_watch_report["summary"]
    el_params = el_balance_watch_report["parameters"]

    baseline_exit_sha = str(el_prov["baseline_exit_unlocks_sha256"])
    cl_sha = str(cl_watcher_report["report_sha256"])
    el_sha = str(el_balance_watch_report["report_sha256"])

    raw_burnable_audit = el_balance_watch_report.get("burnable_collateral_audit")
    burnable_audit: dict[str, Any] | None = (
        copy.deepcopy(dict(raw_burnable_audit)) if isinstance(raw_burnable_audit, Mapping) else None
    )

    curr_head_slot = int(cl_curr_snap["beacon_head_slot"])
    curr_head_epoch = int(cl_curr_snap["beacon_head_epoch"])
    curr_head_root = str(cl_curr_snap["beacon_head_root"])
    curr_head_ts = int(cl_curr_snap["beacon_head_timestamp_s"])
    curr_head_utc = format_utc_timestamp(curr_head_ts)

    curr_el_block = int(el_curr["block_number"])
    curr_el_hash = str(el_curr["block_hash"])
    curr_el_parent_hash = el_curr["parent_hash"]
    curr_el_ts = int(el_curr["block_timestamp"])
    curr_el_utc = format_utc_timestamp(curr_el_ts)
    curr_dp_wei = int(str(el_curr["deposit_pool_balance_wei"]), 10)
    curr_rate_wad = int(str(el_curr["reth_exchange_rate_wad"]), 10)
    total_base_mp_wei = int(str(el_summary["total_baseline_megapool_balance_wei"]), 10)
    total_curr_mp_wei = int(str(el_summary["total_current_megapool_balance_wei"]), 10)
    total_delta_vs_base_wei = total_curr_mp_wei - total_base_mp_wei

    # Validate optional prior joint report & enforce strict monotonic rolling progression.
    prior_joint_summary: dict[str, Any] | None = None
    prior_mp_bal_by_addr: dict[str, int] = {}
    prior_history_entries: list[dict[str, Any]] = []

    if prior_joint_watch_report is not None:
        if not verify_saturn_joint_watch_report(prior_joint_watch_report):
            raise ValueError(
                f"prior_joint_watch_report failed fail-closed {JOINT_WATCH_SCHEMA} verification"
            )
        p_prov = prior_joint_watch_report["provenance"]
        if p_prov["chain_id"] != CHAIN_ID:
            raise ValueError("prior_joint_watch_report chain_id must equal 1")
        if p_prov["baseline_exit_unlocks_sha256"] != baseline_exit_sha:
            raise ValueError(
                "prior_joint_watch_report baseline_exit_unlocks_sha256 does not match current "
                "baseline_exit_unlocks_sha256"
            )
        if el_prov["prior_el_watch_sha256"] is not None and (
            el_prov["prior_el_watch_sha256"] != p_prov["el_watch_sha256"]
        ):
            raise ValueError(
                "el_balance_watch_report prior_el_watch_sha256 does not match "
                "prior_joint_watch_report el_watch_sha256"
            )

        prior_mp_addrs = {str(r["megapool"]) for r in prior_joint_watch_report["megapools"]}
        if prior_mp_addrs != set(el_by_mp):
            raise ValueError(
                "prior_joint_watch_report tracked Megapool address set does not match current set"
            )
        for row in prior_joint_watch_report["megapools"]:
            prior_mp_bal_by_addr[str(row["megapool"])] = int(
                str(row["el_current_eth_balance_wei"]), 10
            )

        p_cl = prior_joint_watch_report["cl_snapshot"]
        p_el = prior_joint_watch_report["el_snapshot"]
        p_seq = int(prior_joint_watch_report["sequence_index"])
        p_head_slot = int(p_cl["head_slot"])
        p_head_ts = int(p_cl["head_timestamp_s"])
        p_head_root = str(p_cl["head_root"])
        p_el_block = int(p_el["block_number"])
        p_el_ts = int(p_el["block_timestamp"])
        p_el_hash = str(p_el["block_hash"])

        if curr_head_slot < p_head_slot:
            raise ValueError(
                f"non-monotonic CL head_slot rollback: current {curr_head_slot} < "
                f"prior {p_head_slot}"
            )
        if curr_head_ts < p_head_ts:
            raise ValueError(
                f"non-monotonic CL head_timestamp_s rollback: current {curr_head_ts} < "
                f"prior {p_head_ts}"
            )
        if curr_head_slot == p_head_slot and (
            curr_head_root != p_head_root or curr_head_ts != p_head_ts
        ):
            raise ValueError(
                "same-slot CL head_root/head_timestamp_s conflict with prior_joint_watch_report"
            )

        if curr_el_block < p_el_block:
            raise ValueError(
                f"non-monotonic EL block_number rollback: current {curr_el_block} < "
                f"prior {p_el_block}"
            )
        if curr_el_ts < p_el_ts:
            raise ValueError(
                f"non-monotonic EL block_timestamp rollback: current {curr_el_ts} < prior {p_el_ts}"
            )
        if curr_el_block == p_el_block and (curr_el_hash != p_el_hash or curr_el_ts != p_el_ts):
            raise ValueError(
                "same-block EL block_hash/block_timestamp conflict with prior_joint_watch_report"
            )
        if (
            curr_el_block == p_el_block
            and burnable_audit is not None
            and isinstance(prior_joint_watch_report.get("burnable_collateral_audit"), Mapping)
        ):
            prior_audit = prior_joint_watch_report["burnable_collateral_audit"]
            for audit_field in (
                "resolved_deposit_pool_address",
                "deposit_pool_balance_wei",
                "deposit_pool_excess_balance_wei",
                "reth_contract_eth_balance_wei",
                "reth_total_collateral_wei",
            ):
                if burnable_audit[audit_field] != prior_audit[audit_field]:
                    raise ValueError(
                        f"conflicting burnable_collateral_audit.{audit_field} at identical EL "
                        f"block {curr_el_block} vs prior_joint_watch_report"
                    )

        sequence_index = p_seq + 1
        series_origin: dict[str, Any] = dict(prior_joint_watch_report["series_origin"])
        prior_history_entries = [dict(e) for e in prior_joint_watch_report["rolling_history"]]

        p_dp_wei = int(str(p_el["deposit_pool_balance_wei"]), 10)
        p_total_mp_wei = int(
            str(prior_joint_watch_report["summary"]["total_current_megapool_balance_wei"]), 10
        )
        p_rate_wad = int(str(p_el["reth_exchange_rate_wad"]), 10)

        prior_joint_summary = {
            "report_sha256": str(prior_joint_watch_report["report_sha256"]),
            "sequence_index": p_seq,
            "head_slot": p_head_slot,
            "head_epoch": int(p_cl["head_epoch"]),
            "head_root": p_head_root,
            "head_timestamp_s": p_head_ts,
            "head_utc": format_utc_timestamp(p_head_ts),
            "el_block_number": p_el_block,
            "el_block_hash": p_el_hash,
            "el_block_timestamp": p_el_ts,
            "el_block_utc": format_utc_timestamp(p_el_ts),
            "deposit_pool_balance_wei": str(p_dp_wei),
            "total_megapool_balance_wei": str(p_total_mp_wei),
            "reth_exchange_rate_wad": str(p_rate_wad),
            "joint_verdict": str(prior_joint_watch_report["joint_verdict"]),
            "cl_watcher_sha256": str(p_prov["cl_watcher_sha256"]),
            "el_watch_sha256": str(p_prov["el_watch_sha256"]),
        }

        tick_head_slot_delta: int | None = curr_head_slot - p_head_slot
        tick_el_block_delta: int | None = curr_el_block - p_el_block
        tick_elapsed_cl_s: int | None = curr_head_ts - p_head_ts
        tick_elapsed_el_s: int | None = curr_el_ts - p_el_ts
        tick_dp_delta_wei: int | None = curr_dp_wei - p_dp_wei
        tick_mp_delta_wei: int | None = total_curr_mp_wei - p_total_mp_wei
        tick_rate_delta_wad: int | None = curr_rate_wad - p_rate_wad
    else:
        sequence_index = 1
        series_origin = {
            "sequence_index": 1,
            "head_slot": curr_head_slot,
            "head_epoch": curr_head_epoch,
            "head_timestamp_s": curr_head_ts,
            "head_utc": curr_head_utc,
            "el_block_number": curr_el_block,
            "el_block_hash": curr_el_hash,
            "el_block_timestamp": curr_el_ts,
            "el_block_utc": curr_el_utc,
            "deposit_pool_balance_wei": str(curr_dp_wei),
            "total_megapool_balance_wei": str(total_curr_mp_wei),
            "reth_exchange_rate_wad": str(curr_rate_wad),
            "cl_watcher_sha256": cl_sha,
            "el_watch_sha256": el_sha,
        }
        tick_head_slot_delta = None
        tick_el_block_delta = None
        tick_elapsed_cl_s = None
        tick_elapsed_el_s = None
        tick_dp_delta_wei = None
        tick_mp_delta_wei = None
        tick_rate_delta_wad = None

    # Build unified per-Megapool CL+EL status rows sorted ascending by earliest unlock UTC.
    raw_megapools: list[dict[str, Any]] = []
    for addr in sorted(el_by_mp):
        cl_row = cl_active_by_mp[addr]
        el_row = el_by_mp[addr]
        curr_mp_bal = int(str(el_row["current_eth_balance_wei"]), 10)
        base_mp_bal = int(str(el_row["baseline_eth_balance_wei"]), 10)
        prior_mp_bal: int | None = (
            None if prior_joint_watch_report is None else prior_mp_bal_by_addr[addr]
        )
        prior_mp_delta: int | None = None if prior_mp_bal is None else curr_mp_bal - prior_mp_bal
        raw_megapools.append(
            {
                "megapool": addr,
                "node_address": el_row["node_address"],
                "cl_diff_status": str(cl_row["diff_status"]),
                "lifecycle_state": str(cl_row["current_lifecycle_state"]),
                "lifecycle_state_changed": bool(cl_row["lifecycle_state_changed"]),
                "alert_level": str(cl_row["current_alert_level"]),
                "exiting_validator_count": int(cl_row["current_exiting_validator_count"]),
                "slashed_validator_count": int(cl_row["current_slashed_validator_count"]),
                "validator_transition_count": int(cl_row["validator_transition_count"]),
                "earliest_unlock_utc_timestamp_s": cl_row[
                    "current_earliest_unlock_utc_timestamp_s"
                ],
                "earliest_unlock_utc": cl_row["current_earliest_unlock_utc"],
                "seconds_until_unlock": cl_row["current_countdown_s"],
                "countdown_delta_s": cl_row["countdown_delta_s"],
                "expected_unlock_eth_wei": str(cl_row["current_eth_to_unlock_wei"]),
                "crossed_thresholds_s": list(cl_row["crossed_thresholds_s"]),
                "el_baseline_watch_status": str(el_row["baseline_watch_status"]),
                "el_baseline_eth_balance_wei": str(base_mp_bal),
                "el_current_eth_balance_wei": str(curr_mp_bal),
                "el_balance_delta_vs_baseline_wei": str(curr_mp_bal - base_mp_bal),
                "el_prior_tick_eth_balance_wei": (
                    None if prior_mp_bal is None else str(prior_mp_bal)
                ),
                "el_balance_delta_vs_prior_tick_wei": (
                    None if prior_mp_delta is None else str(prior_mp_delta)
                ),
                "el_early_credit_detected": bool(el_row["early_credit_detected"]),
                "el_early_distribution_detected": bool(el_row["early_distribution_detected"]),
                "el_early_unlock_credit_trigger": bool(el_row["early_unlock_credit_trigger"]),
                "early_pre_window_activity": bool(el_row["early_pre_window_activity"]),
            }
        )
    megapools = sorted(raw_megapools, key=megapool_joint_watch_sort_key)

    cl_verdict = str(cl_watcher_report["watcher_status_verdict"])
    el_verdict = str(el_balance_watch_report["el_watch_verdict"])
    dp_surge = bool(el_summary["deposit_pool_surge_detected"])
    credited_cnt = int(el_summary["credited_megapool_count"])
    distributed_cnt = int(el_summary["distributed_megapool_count"])
    trigger_cnt = int(el_summary["early_unlock_credit_trigger_count"])
    pre_window_cnt = int(el_summary["early_pre_window_activity_count"])
    horizon_crossing_cnt = int(cl_summary["horizon_crossing_count"])
    validator_transition_cnt = int(cl_summary["validator_transition_count"])

    joint_verdict = determine_joint_watch_verdict(
        cl_watcher_verdict=cl_verdict,
        el_watch_verdict=el_verdict,
        deposit_pool_surge_detected=dp_surge,
        credited_megapool_count=credited_cnt,
        distributed_megapool_count=distributed_cnt,
        horizon_crossing_count=horizon_crossing_cnt,
    )
    material_activity = joint_verdict != VERDICT_QUIET_COUNTDOWN

    earliest_row = next(
        (r for r in megapools if r["earliest_unlock_utc_timestamp_s"] is not None),
        None,
    )
    earliest_megapool: str | None = None if earliest_row is None else str(earliest_row["megapool"])
    earliest_unlock_ts: int | None = (
        None if earliest_row is None else int(earliest_row["earliest_unlock_utc_timestamp_s"])
    )
    earliest_unlock_utc: str | None = (
        None if earliest_row is None else str(earliest_row["earliest_unlock_utc"])
    )
    earliest_countdown_s: int | None = (
        None
        if earliest_row is None or earliest_row["seconds_until_unlock"] is None
        else int(earliest_row["seconds_until_unlock"])
    )

    origin_head_slot = int(series_origin["head_slot"])
    origin_head_ts = int(series_origin["head_timestamp_s"])
    origin_el_block = int(series_origin["el_block_number"])
    origin_el_ts = int(series_origin["el_block_timestamp"])
    origin_dp_wei = int(str(series_origin["deposit_pool_balance_wei"]), 10)
    origin_total_mp_wei = int(str(series_origin["total_megapool_balance_wei"]), 10)
    origin_rate_wad = int(str(series_origin["reth_exchange_rate_wad"]), 10)

    cum_head_slot_delta = curr_head_slot - origin_head_slot
    cum_el_block_delta = curr_el_block - origin_el_block
    cum_elapsed_cl_s = curr_head_ts - origin_head_ts
    cum_elapsed_el_s = curr_el_ts - origin_el_ts
    cum_dp_delta_wei = curr_dp_wei - origin_dp_wei
    cum_mp_delta_wei = total_curr_mp_wei - origin_total_mp_wei
    cum_rate_delta_wad = curr_rate_wad - origin_rate_wad

    if cum_head_slot_delta < 0 or cum_el_block_delta < 0:
        raise ValueError("cumulative slot/block progression from series_origin must be >= 0")

    current_tick_entry: dict[str, Any] = {
        "sequence_index": sequence_index,
        "head_slot": curr_head_slot,
        "head_utc": curr_head_utc,
        "el_block_number": curr_el_block,
        "deposit_pool_balance_wei": str(curr_dp_wei),
        "total_megapool_balance_wei": str(total_curr_mp_wei),
        "earliest_countdown_s": earliest_countdown_s,
        "joint_verdict": joint_verdict,
        "cl_watcher_sha256": cl_sha,
        "el_watch_sha256": el_sha,
    }
    combined_history = [*prior_history_entries, current_tick_entry]
    rolling_history = combined_history[-max_history_ticks:]

    prior_sha: str | None = (
        None if prior_joint_summary is None else str(prior_joint_summary["report_sha256"])
    )

    provenance: dict[str, Any] = {
        "chain_id": CHAIN_ID,
        "rpc_cost_usd_micros": 0,
        "capture_mode": capture_mode,
        "beacon_requests_used": resolved_b_reqs,
        "el_requests_used": resolved_e_reqs,
        "total_requests_used": resolved_b_reqs + resolved_e_reqs,
        "beacon_url_redacted": resolved_b_url,
        "el_rpc_url_redacted": resolved_e_url,
        "baseline_exit_unlocks_schema": EXIT_UNLOCKS_SCHEMA,
        "baseline_exit_unlocks_sha256": baseline_exit_sha,
        "cl_watcher_schema": WATCHER_SCHEMA,
        "cl_watcher_sha256": cl_sha,
        "cl_watcher_file_sha256": cl_watcher_file_sha256,
        "cl_capture_mode": str(cl_prov["capture_mode"]),
        "el_watch_schema": EL_BALANCE_WATCH_SCHEMA,
        "el_watch_sha256": el_sha,
        "el_watch_file_sha256": el_watch_file_sha256,
        "el_capture_mode": str(el_prov["capture_mode"]),
        "prior_joint_watch_schema": None if prior_sha is None else JOINT_WATCH_SCHEMA,
        "prior_joint_watch_sha256": prior_sha,
        "prior_joint_watch_file_sha256": prior_joint_watch_file_sha256,
        "joint_binding_sha256": compute_joint_binding_sha256(
            chain_id=CHAIN_ID,
            baseline_exit_unlocks_sha256=baseline_exit_sha,
            cl_watcher_sha256=cl_sha,
            el_watch_sha256=el_sha,
            prior_joint_watch_sha256=prior_sha,
            sequence_index=sequence_index,
            burnable_collateral_audit=burnable_audit,
        ),
    }

    parameters: dict[str, Any] = {
        "max_history_ticks": max_history_ticks,
        "max_live_beacon_requests": MAX_LIVE_BEACON_REQUESTS,
        "max_live_el_requests": MAX_LIVE_EL_REQUESTS,
        "max_live_joint_total_requests": MAX_LIVE_JOINT_TOTAL_REQUESTS,
        "cl_horizon_alert_thresholds_s": list(cl_params["horizon_alert_thresholds_s"]),
        "el_credit_alert_threshold_wei": str(el_params["credit_alert_threshold_wei"]),
        "el_deposit_pool_surge_threshold_wei": str(el_params["deposit_pool_surge_threshold_wei"]),
        "el_early_unlock_trigger_threshold_wei": str(
            el_params["early_unlock_trigger_threshold_wei"]
        ),
        "el_cl_approaching_window_s": int(el_params["cl_approaching_window_s"]),
    }

    cl_snapshot: dict[str, Any] = {
        "report_sha256": cl_sha,
        "baseline_calendar_sha256": str(cl_prov["baseline_calendar_sha256"]),
        "current_calendar_sha256": str(cl_prov["current_calendar_sha256"]),
        "baseline_exit_unlocks_sha256": str(cl_prov["baseline_exit_unlocks_sha256"]),
        "current_exit_unlocks_sha256": str(cl_prov["current_exit_unlocks_sha256"]),
        "head_slot": curr_head_slot,
        "head_epoch": curr_head_epoch,
        "head_root": curr_head_root,
        "head_timestamp_s": curr_head_ts,
        "head_utc": curr_head_utc,
        "head_slot_delta_vs_baseline": int(cl_delta["head_slot_delta"]),
        "elapsed_wall_seconds_vs_baseline": int(cl_delta["elapsed_wall_seconds"]),
        "slot_clock_drift_s": int(cl_delta["slot_clock_drift_s"]),
        "global_alert_level": str(cl_summary["current_global_alert_level"]),
        "watcher_status_verdict": cl_verdict,
        "horizon_crossing_count": horizon_crossing_cnt,
        "validator_transition_count": validator_transition_cnt,
        "newly_slashed_validator_count": int(cl_summary["newly_slashed_validator_count"]),
        "imminent_unlock_cluster_count": int(cl_summary["imminent_unlock_cluster_count"]),
        "next_recommended_check_seconds": int(cl_watcher_report["next_recommended_check_seconds"]),
        "next_recommended_check_timestamp_s": int(
            cl_watcher_report["next_recommended_check_timestamp_s"]
        ),
        "next_recommended_check_utc": str(cl_watcher_report["next_recommended_check_utc"]),
        "source_beacon_requests_used": int(cl_prov["beacon_requests_used"]),
    }

    el_snapshot: dict[str, Any] = {
        "report_sha256": el_sha,
        "baseline_block_number": int(el_base["block_number"]),
        "baseline_block_hash": str(el_base["block_hash"]),
        "block_number": curr_el_block,
        "block_hash": curr_el_hash,
        "parent_hash": curr_el_parent_hash,
        "block_timestamp": curr_el_ts,
        "block_utc": curr_el_utc,
        "block_delta_vs_baseline": int(el_delta["block_delta"]),
        "elapsed_block_timestamp_s_vs_baseline": int(el_delta["elapsed_block_timestamp_s"]),
        "base_fee_wei": str(el_curr["base_fee_wei"]),
        "deposit_pool_balance_wei": str(curr_dp_wei),
        "deposit_pool_delta_vs_baseline_wei": el_delta["deposit_pool_delta_wei"],
        "deposit_pool_surge_detected": dp_surge,
        "reth_exchange_rate_wad": str(curr_rate_wad),
        "reth_exchange_rate_delta_vs_baseline_wad": el_delta["reth_exchange_rate_delta_wad"],
        "el_watch_verdict": el_verdict,
        "credited_megapool_count": credited_cnt,
        "distributed_megapool_count": distributed_cnt,
        "early_unlock_credit_trigger_count": trigger_cnt,
        "early_pre_window_activity_count": pre_window_cnt,
        "cl_window_approaching_or_crossed": bool(el_summary["cl_window_approaching_or_crossed"]),
        "source_el_requests_used": int(el_prov["el_requests_used"]),
    }

    rolling_deltas: dict[str, Any] = {
        "tick_head_slot_delta": tick_head_slot_delta,
        "tick_el_block_delta": tick_el_block_delta,
        "tick_elapsed_cl_seconds": tick_elapsed_cl_s,
        "tick_elapsed_el_seconds": tick_elapsed_el_s,
        "tick_deposit_pool_delta_wei": (
            None if tick_dp_delta_wei is None else str(tick_dp_delta_wei)
        ),
        "tick_megapool_balance_delta_wei": (
            None if tick_mp_delta_wei is None else str(tick_mp_delta_wei)
        ),
        "tick_reth_exchange_rate_delta_wad": (
            None if tick_rate_delta_wad is None else str(tick_rate_delta_wad)
        ),
        "cumulative_head_slot_delta": cum_head_slot_delta,
        "cumulative_el_block_delta": cum_el_block_delta,
        "cumulative_elapsed_cl_seconds": cum_elapsed_cl_s,
        "cumulative_elapsed_el_seconds": cum_elapsed_el_s,
        "cumulative_deposit_pool_delta_wei": str(cum_dp_delta_wei),
        "cumulative_megapool_balance_delta_wei": str(cum_mp_delta_wei),
        "cumulative_reth_exchange_rate_delta_wad": str(cum_rate_delta_wad),
    }

    summary: dict[str, Any] = {
        "joint_verdict": joint_verdict,
        "material_activity_detected": material_activity,
        "sequence_index": sequence_index,
        "rolling_history_count": len(rolling_history),
        "tracked_megapool_count": len(megapools),
        "cl_watcher_verdict": cl_verdict,
        "el_watch_verdict": el_verdict,
        "deposit_pool_balance_wei": str(curr_dp_wei),
        "deposit_pool_surge_detected": dp_surge,
        "total_baseline_megapool_balance_wei": str(total_base_mp_wei),
        "total_current_megapool_balance_wei": str(total_curr_mp_wei),
        "total_megapool_balance_delta_vs_baseline_wei": str(total_delta_vs_base_wei),
        "tick_deposit_pool_delta_wei": rolling_deltas["tick_deposit_pool_delta_wei"],
        "tick_megapool_balance_delta_wei": rolling_deltas["tick_megapool_balance_delta_wei"],
        "cumulative_head_slot_delta": cum_head_slot_delta,
        "cumulative_el_block_delta": cum_el_block_delta,
        "cumulative_deposit_pool_delta_wei": str(cum_dp_delta_wei),
        "cumulative_megapool_balance_delta_wei": str(cum_mp_delta_wei),
        "credited_megapool_count": credited_cnt,
        "distributed_megapool_count": distributed_cnt,
        "early_unlock_credit_trigger_count": trigger_cnt,
        "early_pre_window_activity_count": pre_window_cnt,
        "horizon_crossing_count": horizon_crossing_cnt,
        "validator_transition_count": validator_transition_cnt,
        "earliest_megapool": earliest_megapool,
        "earliest_unlock_utc_timestamp_s": earliest_unlock_ts,
        "earliest_unlock_utc": earliest_unlock_utc,
        "earliest_countdown_s": earliest_countdown_s,
        "next_recommended_check_seconds": int(cl_watcher_report["next_recommended_check_seconds"]),
        "next_recommended_check_utc": str(cl_watcher_report["next_recommended_check_utc"]),
    }

    report_body: dict[str, Any] = {
        "schema": JOINT_WATCH_SCHEMA,
        "disclaimer": DISCLAIMER,
        "sequence_index": sequence_index,
        "provenance": provenance,
        "parameters": parameters,
        "cl_snapshot": cl_snapshot,
        "el_snapshot": el_snapshot,
        "series_origin": series_origin,
        "prior_joint": prior_joint_summary,
        "rolling_deltas": rolling_deltas,
        "rolling_history": rolling_history,
        "joint_verdict": joint_verdict,
        "material_activity_detected": material_activity,
        "summary": summary,
        "megapools": megapools,
        **_authority_flags(),
    }
    if burnable_audit is not None:
        report_body["burnable_collateral_audit"] = burnable_audit

    report = seal_saturn_joint_watch_report(report_body)
    if not verify_saturn_joint_watch_report(report):
        raise RuntimeError(f"internal self-verification failed for {JOINT_WATCH_SCHEMA}")
    return report


# ---------------------------------------------------------------------------
# Fail-closed verifier
# ---------------------------------------------------------------------------


def _verify_provenance(
    prov: object,
    *,
    sequence_index: int,
    burnable_collateral_audit: Mapping[str, Any] | None = None,
) -> bool:
    if not isinstance(prov, Mapping) or set(prov.keys()) != _PROVENANCE_KEYS:
        return False
    if prov["chain_id"] != CHAIN_ID or prov["rpc_cost_usd_micros"] != 0:
        return False
    mode = prov["capture_mode"]
    if mode not in CAPTURE_MODES:
        return False
    b_reqs = prov["beacon_requests_used"]
    e_reqs = prov["el_requests_used"]
    t_reqs = prov["total_requests_used"]
    if not (_is_nonneg_int(b_reqs) and _is_nonneg_int(e_reqs) and _is_nonneg_int(t_reqs)):
        return False
    if t_reqs != b_reqs + e_reqs:
        return False

    cl_mode = prov["cl_capture_mode"]
    el_mode = prov["el_capture_mode"]
    if cl_mode not in _CL_CAPTURE_MODES or el_mode not in _EL_CAPTURE_MODES:
        return False

    b_url = prov["beacon_url_redacted"]
    e_url = prov["el_rpc_url_redacted"]
    if mode == CAPTURE_MODE_LIVE_JOINT_REFRESH:
        if cl_mode != CAPTURE_MODE_LIVE_BEACON_REFRESH or el_mode != CAPTURE_MODE_LIVE_EL_PROBE:
            return False
        if not (MIN_LIVE_BEACON_REQUESTS <= b_reqs <= MAX_LIVE_BEACON_REQUESTS):
            return False
        min_live_el_reqs = (
            LIVE_EL_ROCKET_STORAGE_EXPECTED_REQUESTS
            if burnable_collateral_audit is not None
            else MIN_LIVE_EL_REQUESTS
        )
        if not (min_live_el_reqs <= e_reqs <= MAX_LIVE_EL_REQUESTS):
            return False
        if not (_is_valid_redacted_https_url(b_url) and _is_valid_redacted_https_url(e_url)):
            return False
    else:
        if b_reqs != 0 or e_reqs != 0 or t_reqs != 0:
            return False
        if b_url is not None and not _is_valid_redacted_https_url(b_url):
            return False
        if e_url is not None and not _is_valid_redacted_https_url(e_url):
            return False

    if (
        prov["baseline_exit_unlocks_schema"] != EXIT_UNLOCKS_SCHEMA
        or not _is_sha256(prov["baseline_exit_unlocks_sha256"])
        or prov["cl_watcher_schema"] != WATCHER_SCHEMA
        or not _is_sha256(prov["cl_watcher_sha256"])
        or not _is_opt_sha256(prov["cl_watcher_file_sha256"])
        or prov["el_watch_schema"] != EL_BALANCE_WATCH_SCHEMA
        or not _is_sha256(prov["el_watch_sha256"])
        or not _is_opt_sha256(prov["el_watch_file_sha256"])
    ):
        return False

    prior_schema = prov["prior_joint_watch_schema"]
    prior_sha = prov["prior_joint_watch_sha256"]
    prior_file_sha = prov["prior_joint_watch_file_sha256"]
    if sequence_index == 1:
        if prior_schema is not None or prior_sha is not None or prior_file_sha is not None:
            return False
    else:
        if (
            prior_schema != JOINT_WATCH_SCHEMA
            or not _is_sha256(prior_sha)
            or not _is_opt_sha256(prior_file_sha)
        ):
            return False

    expected_binding = compute_joint_binding_sha256(
        chain_id=CHAIN_ID,
        baseline_exit_unlocks_sha256=str(prov["baseline_exit_unlocks_sha256"]),
        cl_watcher_sha256=str(prov["cl_watcher_sha256"]),
        el_watch_sha256=str(prov["el_watch_sha256"]),
        prior_joint_watch_sha256=None if prior_sha is None else str(prior_sha),
        sequence_index=sequence_index,
        burnable_collateral_audit=burnable_collateral_audit,
    )
    return bool(prov["joint_binding_sha256"] == expected_binding)


def _verify_parameters(params: object) -> bool:
    if not isinstance(params, Mapping) or set(params.keys()) != _PARAMETERS_KEYS:
        return False
    max_hist = params["max_history_ticks"]
    if not _is_pos_int(max_hist) or not (MIN_HISTORY_TICKS <= max_hist <= MAX_HISTORY_TICKS):
        return False
    if (
        params["max_live_beacon_requests"] != MAX_LIVE_BEACON_REQUESTS
        or params["max_live_el_requests"] != MAX_LIVE_EL_REQUESTS
        or params["max_live_joint_total_requests"] != MAX_LIVE_JOINT_TOTAL_REQUESTS
    ):
        return False
    if not _is_strictly_descending_nonneg_ints(params["cl_horizon_alert_thresholds_s"]):
        return False
    for key in (
        "el_credit_alert_threshold_wei",
        "el_deposit_pool_surge_threshold_wei",
        "el_early_unlock_trigger_threshold_wei",
    ):
        if not _is_pos_dec_str(params[key]):
            return False
    if int(str(params["el_credit_alert_threshold_wei"]), 10) > int(
        str(params["el_early_unlock_trigger_threshold_wei"]), 10
    ):
        return False
    return _is_nonneg_int(params["el_cl_approaching_window_s"])


def _verify_cl_snapshot(cl_snap: object, prov: Mapping[str, Any]) -> bool:
    if not isinstance(cl_snap, Mapping) or set(cl_snap.keys()) != _CL_SNAPSHOT_KEYS:
        return False
    if cl_snap["report_sha256"] != prov["cl_watcher_sha256"]:
        return False
    if cl_snap["baseline_exit_unlocks_sha256"] != prov["baseline_exit_unlocks_sha256"]:
        return False
    for key in (
        "baseline_calendar_sha256",
        "current_calendar_sha256",
        "current_exit_unlocks_sha256",
    ):
        if not _is_sha256(cl_snap[key]):
            return False
    if not (
        _is_nonneg_int(cl_snap["head_slot"])
        and _is_nonneg_int(cl_snap["head_epoch"])
        and cl_snap["head_epoch"] == cl_snap["head_slot"] // SLOTS_PER_EPOCH
        and _is_lower_hash32(cl_snap["head_root"])
        and _is_pos_int(cl_snap["head_timestamp_s"])
        and cl_snap["head_utc"] == format_utc_timestamp(int(cl_snap["head_timestamp_s"]))
        and _is_nonneg_int(cl_snap["head_slot_delta_vs_baseline"])
        and _is_nonneg_int(cl_snap["elapsed_wall_seconds_vs_baseline"])
        and _is_int(cl_snap["slot_clock_drift_s"])
    ):
        return False
    if (
        cl_snap["global_alert_level"] not in ALERT_LEVEL_SET
        or cl_snap["watcher_status_verdict"] not in WATCHER_VERDICT_SET
    ):
        return False
    for key in (
        "horizon_crossing_count",
        "validator_transition_count",
        "newly_slashed_validator_count",
        "imminent_unlock_cluster_count",
        "source_beacon_requests_used",
    ):
        if not _is_nonneg_int(cl_snap[key]):
            return False
    if not (
        _is_pos_int(cl_snap["next_recommended_check_seconds"])
        and _is_pos_int(cl_snap["next_recommended_check_timestamp_s"])
        and cl_snap["next_recommended_check_timestamp_s"]
        == int(cl_snap["head_timestamp_s"]) + int(cl_snap["next_recommended_check_seconds"])
        and cl_snap["next_recommended_check_utc"]
        == format_utc_timestamp(int(cl_snap["next_recommended_check_timestamp_s"]))
    ):
        return False
    return not (
        prov["capture_mode"] == CAPTURE_MODE_LIVE_JOINT_REFRESH
        and cl_snap["source_beacon_requests_used"] != prov["beacon_requests_used"]
    )


def _verify_el_snapshot(
    el_snap: object,
    prov: Mapping[str, Any],
    *,
    has_burnable_audit: bool = False,
) -> bool:
    if not isinstance(el_snap, Mapping) or set(el_snap.keys()) != _EL_SNAPSHOT_KEYS:
        return False
    if el_snap["report_sha256"] != prov["el_watch_sha256"]:
        return False
    if not (
        _is_pos_int(el_snap["baseline_block_number"])
        and _is_lower_hash32(el_snap["baseline_block_hash"])
        and _is_pos_int(el_snap["block_number"])
        and _is_lower_hash32(el_snap["block_hash"])
        and _is_pos_int(el_snap["block_timestamp"])
        and el_snap["block_utc"] == format_utc_timestamp(int(el_snap["block_timestamp"]))
        and int(el_snap["block_number"]) >= int(el_snap["baseline_block_number"])
        and _is_nonneg_int(el_snap["block_delta_vs_baseline"])
        and int(el_snap["block_delta_vs_baseline"])
        == int(el_snap["block_number"]) - int(el_snap["baseline_block_number"])
        and _is_nonneg_int(el_snap["elapsed_block_timestamp_s_vs_baseline"])
    ):
        return False
    if (
        el_snap["block_number"] == el_snap["baseline_block_number"]
        and el_snap["block_hash"] != el_snap["baseline_block_hash"]
    ):
        return False
    parent_hash = el_snap["parent_hash"]
    if prov["el_capture_mode"] == CAPTURE_MODE_LIVE_EL_PROBE:
        if not _is_lower_hash32(parent_hash):
            return False
    elif parent_hash is not None and not _is_lower_hash32(parent_hash):
        return False
    if not (
        _is_nonneg_dec_str(el_snap["base_fee_wei"])
        and _is_nonneg_dec_str(el_snap["deposit_pool_balance_wei"])
        and (
            el_snap["deposit_pool_delta_vs_baseline_wei"] is None
            or _is_signed_dec_str(el_snap["deposit_pool_delta_vs_baseline_wei"])
        )
        and isinstance(el_snap["deposit_pool_surge_detected"], bool)
        and _is_pos_dec_str(el_snap["reth_exchange_rate_wad"])
        and (
            el_snap["reth_exchange_rate_delta_vs_baseline_wad"] is None
            or _is_signed_dec_str(el_snap["reth_exchange_rate_delta_vs_baseline_wad"])
        )
        and el_snap["el_watch_verdict"] in EL_WATCH_VERDICT_SET
        and isinstance(el_snap["cl_window_approaching_or_crossed"], bool)
    ):
        return False
    for key in (
        "credited_megapool_count",
        "distributed_megapool_count",
        "early_unlock_credit_trigger_count",
        "early_pre_window_activity_count",
        "source_el_requests_used",
    ):
        if not _is_nonneg_int(el_snap[key]):
            return False
    if (
        has_burnable_audit
        and prov["el_capture_mode"] == CAPTURE_MODE_LIVE_EL_PROBE
        and int(el_snap["source_el_requests_used"]) < LIVE_EL_ROCKET_STORAGE_EXPECTED_REQUESTS
    ):
        return False
    return not (
        prov["capture_mode"] == CAPTURE_MODE_LIVE_JOINT_REFRESH
        and el_snap["source_el_requests_used"] != prov["el_requests_used"]
    )


def _verify_burnable_collateral_audit(
    audit: object,
    *,
    el_snap: Mapping[str, Any],
    params: Mapping[str, Any],
) -> bool:
    """Fail-closed verifier for top-level 19-key ``burnable_collateral_audit``."""
    if not isinstance(audit, Mapping) or set(audit.keys()) != _BURNABLE_COLLATERAL_AUDIT_KEYS:
        return False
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
        return False

    resolved_dp = str(audit["resolved_deposit_pool_address"])
    upgraded = resolved_dp != ROCKET_DEPOSIT_POOL_ADDRESS
    if audit["deposit_pool_upgraded_from_legacy"] is not upgraded:
        return False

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
        return False

    if audit["deposit_pool_node_balance_wei"] is not None and (
        int(audit["deposit_pool_node_balance_wei"], 10) > UINT256_MAX
    ):
        return False

    if audit["deposit_pool_balance_wei"] != el_snap["deposit_pool_balance_wei"]:
        return False
    if dp_excess > dp_bal:
        return False
    if queue_locked != dp_bal - dp_excess:
        return False
    if total_coll != reth_eth + dp_excess:
        return False
    if imm_burn != total_coll:
        return False

    raw_legacy_excess = audit["legacy_deposit_pool_excess_balance_wei"]
    raw_legacy_phantom = audit["legacy_excess_phantom_wei"]
    if raw_legacy_excess is None:
        if raw_legacy_phantom is not None:
            return False
        if audit["legacy_stale_address_phantom_detected"] is not False:
            return False
    else:
        if raw_legacy_phantom is None:
            return False
        legacy_excess = int(raw_legacy_excess, 10)
        legacy_phantom = int(raw_legacy_phantom, 10)
        if legacy_excess > UINT256_MAX or legacy_phantom > UINT256_MAX:
            return False
        if not upgraded and legacy_excess != dp_excess:
            return False
        expected_phantom = max(0, legacy_excess - dp_excess)
        if legacy_phantom != expected_phantom:
            return False
        expected_stale_phantom = upgraded and expected_phantom > 0
        if audit["legacy_stale_address_phantom_detected"] is not expected_stale_phantom:
            return False

    surge_thresh = int(str(params["el_deposit_pool_surge_threshold_wei"]), 10)
    expected_queue_locked_surge = (
        el_snap["deposit_pool_surge_detected"] is True
        and imm_burn < surge_thresh
        and queue_locked > 0
    )
    expected_imm_surge = imm_burn >= surge_thresh
    return not (
        audit["deposit_pool_surge_is_queue_locked"] is not expected_queue_locked_surge
        or audit["immediate_burnable_surge_detected"] is not expected_imm_surge
    )


def _verify_series_origin_and_prior(
    *,
    sequence_index: int,
    origin: object,
    prior_joint: object,
    deltas: object,
    cl_snap: Mapping[str, Any],
    el_snap: Mapping[str, Any],
    prov: Mapping[str, Any],
    total_curr_mp_wei: int,
) -> bool:
    if not isinstance(origin, Mapping) or set(origin.keys()) != _SERIES_ORIGIN_KEYS:
        return False
    if not isinstance(deltas, Mapping) or set(deltas.keys()) != _ROLLING_DELTAS_KEYS:
        return False
    if origin["sequence_index"] != 1:
        return False
    if not (
        _is_nonneg_int(origin["head_slot"])
        and _is_nonneg_int(origin["head_epoch"])
        and origin["head_epoch"] == origin["head_slot"] // SLOTS_PER_EPOCH
        and _is_pos_int(origin["head_timestamp_s"])
        and origin["head_utc"] == format_utc_timestamp(int(origin["head_timestamp_s"]))
        and _is_pos_int(origin["el_block_number"])
        and _is_lower_hash32(origin["el_block_hash"])
        and _is_pos_int(origin["el_block_timestamp"])
        and origin["el_block_utc"] == format_utc_timestamp(int(origin["el_block_timestamp"]))
        and _is_nonneg_dec_str(origin["deposit_pool_balance_wei"])
        and _is_nonneg_dec_str(origin["total_megapool_balance_wei"])
        and _is_pos_dec_str(origin["reth_exchange_rate_wad"])
        and _is_sha256(origin["cl_watcher_sha256"])
        and _is_sha256(origin["el_watch_sha256"])
    ):
        return False

    curr_slot = int(cl_snap["head_slot"])
    curr_cl_ts = int(cl_snap["head_timestamp_s"])
    curr_blk = int(el_snap["block_number"])
    curr_el_ts = int(el_snap["block_timestamp"])
    curr_dp = int(str(el_snap["deposit_pool_balance_wei"]), 10)
    curr_rate = int(str(el_snap["reth_exchange_rate_wad"]), 10)

    if (
        curr_slot < int(origin["head_slot"])
        or curr_cl_ts < int(origin["head_timestamp_s"])
        or curr_blk < int(origin["el_block_number"])
        or curr_el_ts < int(origin["el_block_timestamp"])
    ):
        return False

    if (
        not _is_nonneg_int(deltas["cumulative_head_slot_delta"])
        or deltas["cumulative_head_slot_delta"] != curr_slot - int(origin["head_slot"])
        or not _is_nonneg_int(deltas["cumulative_el_block_delta"])
        or deltas["cumulative_el_block_delta"] != curr_blk - int(origin["el_block_number"])
        or not _is_nonneg_int(deltas["cumulative_elapsed_cl_seconds"])
        or deltas["cumulative_elapsed_cl_seconds"] != curr_cl_ts - int(origin["head_timestamp_s"])
        or not _is_nonneg_int(deltas["cumulative_elapsed_el_seconds"])
        or deltas["cumulative_elapsed_el_seconds"] != curr_el_ts - int(origin["el_block_timestamp"])
        or not _is_signed_dec_str(deltas["cumulative_deposit_pool_delta_wei"])
        or int(str(deltas["cumulative_deposit_pool_delta_wei"]), 10)
        != curr_dp - int(str(origin["deposit_pool_balance_wei"]), 10)
        or not _is_signed_dec_str(deltas["cumulative_megapool_balance_delta_wei"])
        or int(str(deltas["cumulative_megapool_balance_delta_wei"]), 10)
        != total_curr_mp_wei - int(str(origin["total_megapool_balance_wei"]), 10)
        or not _is_signed_dec_str(deltas["cumulative_reth_exchange_rate_delta_wad"])
        or int(str(deltas["cumulative_reth_exchange_rate_delta_wad"]), 10)
        != curr_rate - int(str(origin["reth_exchange_rate_wad"]), 10)
    ):
        return False

    if sequence_index == 1:
        if prior_joint is not None:
            return False
        if (
            origin["head_slot"] != curr_slot
            or origin["head_timestamp_s"] != curr_cl_ts
            or origin["el_block_number"] != curr_blk
            or origin["el_block_hash"] != el_snap["block_hash"]
            or origin["el_block_timestamp"] != curr_el_ts
            or origin["deposit_pool_balance_wei"] != el_snap["deposit_pool_balance_wei"]
            or origin["total_megapool_balance_wei"] != str(total_curr_mp_wei)
            or origin["reth_exchange_rate_wad"] != el_snap["reth_exchange_rate_wad"]
            or origin["cl_watcher_sha256"] != prov["cl_watcher_sha256"]
            or origin["el_watch_sha256"] != prov["el_watch_sha256"]
        ):
            return False
        for key in (
            "tick_head_slot_delta",
            "tick_el_block_delta",
            "tick_elapsed_cl_seconds",
            "tick_elapsed_el_seconds",
            "tick_deposit_pool_delta_wei",
            "tick_megapool_balance_delta_wei",
            "tick_reth_exchange_rate_delta_wad",
        ):
            if deltas[key] is not None:
                return False
        return True

    # sequence_index > 1
    if not isinstance(prior_joint, Mapping) or set(prior_joint.keys()) != _PRIOR_JOINT_KEYS:
        return False
    if (
        prior_joint["report_sha256"] != prov["prior_joint_watch_sha256"]
        or not _is_pos_int(prior_joint["sequence_index"])
        or prior_joint["sequence_index"] != sequence_index - 1
        or not _is_nonneg_int(prior_joint["head_slot"])
        or not _is_nonneg_int(prior_joint["head_epoch"])
        or prior_joint["head_epoch"] != prior_joint["head_slot"] // SLOTS_PER_EPOCH
        or not _is_lower_hash32(prior_joint["head_root"])
        or not _is_pos_int(prior_joint["head_timestamp_s"])
        or prior_joint["head_utc"] != format_utc_timestamp(int(prior_joint["head_timestamp_s"]))
        or not _is_pos_int(prior_joint["el_block_number"])
        or not _is_lower_hash32(prior_joint["el_block_hash"])
        or not _is_pos_int(prior_joint["el_block_timestamp"])
        or prior_joint["el_block_utc"]
        != format_utc_timestamp(int(prior_joint["el_block_timestamp"]))
        or not _is_nonneg_dec_str(prior_joint["deposit_pool_balance_wei"])
        or not _is_nonneg_dec_str(prior_joint["total_megapool_balance_wei"])
        or not _is_pos_dec_str(prior_joint["reth_exchange_rate_wad"])
        or prior_joint["joint_verdict"] not in JOINT_VERDICT_SET
        or not _is_sha256(prior_joint["cl_watcher_sha256"])
        or not _is_sha256(prior_joint["el_watch_sha256"])
    ):
        return False

    p_slot = int(prior_joint["head_slot"])
    p_cl_ts = int(prior_joint["head_timestamp_s"])
    p_blk = int(prior_joint["el_block_number"])
    p_el_ts = int(prior_joint["el_block_timestamp"])
    if (
        curr_slot < p_slot
        or curr_cl_ts < p_cl_ts
        or curr_blk < p_blk
        or curr_el_ts < p_el_ts
        or p_slot < int(origin["head_slot"])
        or p_blk < int(origin["el_block_number"])
    ):
        return False
    if curr_slot == p_slot and (
        cl_snap["head_root"] != prior_joint["head_root"] or curr_cl_ts != p_cl_ts
    ):
        return False
    if curr_blk == p_blk and (
        el_snap["block_hash"] != prior_joint["el_block_hash"] or curr_el_ts != p_el_ts
    ):
        return False

    return not (
        not _is_nonneg_int(deltas["tick_head_slot_delta"])
        or deltas["tick_head_slot_delta"] != curr_slot - p_slot
        or not _is_nonneg_int(deltas["tick_el_block_delta"])
        or deltas["tick_el_block_delta"] != curr_blk - p_blk
        or not _is_nonneg_int(deltas["tick_elapsed_cl_seconds"])
        or deltas["tick_elapsed_cl_seconds"] != curr_cl_ts - p_cl_ts
        or not _is_nonneg_int(deltas["tick_elapsed_el_seconds"])
        or deltas["tick_elapsed_el_seconds"] != curr_el_ts - p_el_ts
        or not _is_signed_dec_str(deltas["tick_deposit_pool_delta_wei"])
        or int(str(deltas["tick_deposit_pool_delta_wei"]), 10)
        != curr_dp - int(str(prior_joint["deposit_pool_balance_wei"]), 10)
        or not _is_signed_dec_str(deltas["tick_megapool_balance_delta_wei"])
        or int(str(deltas["tick_megapool_balance_delta_wei"]), 10)
        != total_curr_mp_wei - int(str(prior_joint["total_megapool_balance_wei"]), 10)
        or not _is_signed_dec_str(deltas["tick_reth_exchange_rate_delta_wad"])
        or int(str(deltas["tick_reth_exchange_rate_delta_wad"]), 10)
        != curr_rate - int(str(prior_joint["reth_exchange_rate_wad"]), 10)
    )


def _verify_rolling_history(
    *,
    history: object,
    sequence_index: int,
    max_history_ticks: int,
    origin: Mapping[str, Any],
    prior_joint: Mapping[str, Any] | None,
    cl_snap: Mapping[str, Any],
    el_snap: Mapping[str, Any],
    prov: Mapping[str, Any],
    joint_verdict: str,
    total_curr_mp_wei: int,
    earliest_countdown_s: int | None,
) -> bool:
    if not isinstance(history, list) or not history:
        return False
    expected_len = min(sequence_index, max_history_ticks)
    if len(history) != expected_len:
        return False

    expected_start_seq = sequence_index - expected_len + 1
    prev_slot: int | None = None
    prev_blk: int | None = None
    for offset, entry in enumerate(history):
        if not isinstance(entry, Mapping) or set(entry.keys()) != _HISTORY_TICK_KEYS:
            return False
        seq = entry["sequence_index"]
        if not _is_pos_int(seq) or seq != expected_start_seq + offset:
            return False
        slot = entry["head_slot"]
        blk = entry["el_block_number"]
        if not (
            _is_nonneg_int(slot)
            and type(entry["head_utc"]) is str
            and len(entry["head_utc"]) == 20
            and entry["head_utc"].endswith("Z")
            and _is_pos_int(blk)
            and _is_nonneg_dec_str(entry["deposit_pool_balance_wei"])
            and _is_nonneg_dec_str(entry["total_megapool_balance_wei"])
            and (
                entry["earliest_countdown_s"] is None
                or _is_nonneg_int(entry["earliest_countdown_s"])
            )
            and entry["joint_verdict"] in JOINT_VERDICT_SET
            and _is_sha256(entry["cl_watcher_sha256"])
            and _is_sha256(entry["el_watch_sha256"])
        ):
            return False
        if prev_slot is not None and slot < prev_slot:
            return False
        if prev_blk is not None and blk < prev_blk:
            return False
        prev_slot = slot
        prev_blk = blk

    last = history[-1]
    if (
        last["sequence_index"] != sequence_index
        or last["head_slot"] != cl_snap["head_slot"]
        or last["head_utc"] != cl_snap["head_utc"]
        or last["el_block_number"] != el_snap["block_number"]
        or last["deposit_pool_balance_wei"] != el_snap["deposit_pool_balance_wei"]
        or last["total_megapool_balance_wei"] != str(total_curr_mp_wei)
        or last["earliest_countdown_s"] != earliest_countdown_s
        or last["joint_verdict"] != joint_verdict
        or last["cl_watcher_sha256"] != prov["cl_watcher_sha256"]
        or last["el_watch_sha256"] != prov["el_watch_sha256"]
    ):
        return False

    if prior_joint is not None and len(history) >= 2:
        prev_entry = history[-2]
        if (
            prev_entry["sequence_index"] != prior_joint["sequence_index"]
            or prev_entry["head_slot"] != prior_joint["head_slot"]
            or prev_entry["head_utc"] != prior_joint["head_utc"]
            or prev_entry["el_block_number"] != prior_joint["el_block_number"]
            or prev_entry["deposit_pool_balance_wei"] != prior_joint["deposit_pool_balance_wei"]
            or prev_entry["total_megapool_balance_wei"] != prior_joint["total_megapool_balance_wei"]
            or prev_entry["joint_verdict"] != prior_joint["joint_verdict"]
            or prev_entry["cl_watcher_sha256"] != prior_joint["cl_watcher_sha256"]
            or prev_entry["el_watch_sha256"] != prior_joint["el_watch_sha256"]
        ):
            return False

    if expected_start_seq == 1:
        first = history[0]
        if (
            first["sequence_index"] != 1
            or first["head_slot"] != origin["head_slot"]
            or first["head_utc"] != origin["head_utc"]
            or first["el_block_number"] != origin["el_block_number"]
            or first["deposit_pool_balance_wei"] != origin["deposit_pool_balance_wei"]
            or first["total_megapool_balance_wei"] != origin["total_megapool_balance_wei"]
            or first["cl_watcher_sha256"] != origin["cl_watcher_sha256"]
            or first["el_watch_sha256"] != origin["el_watch_sha256"]
        ):
            return False

    return True


def _verify_megapools(
    *,
    megapools: object,
    has_prior: bool,
    params: Mapping[str, Any],
) -> tuple[bool, int, int, int, int, int, int, int | None]:
    if not isinstance(megapools, list) or not megapools or len(megapools) > MAX_TRACKED_MEGAPOOLS:
        return False, 0, 0, 0, 0, 0, 0, None

    credit_thresh = int(str(params["el_credit_alert_threshold_wei"]), 10)
    trigger_thresh = int(str(params["el_early_unlock_trigger_threshold_wei"]), 10)

    seen: set[str] = set()
    prev_sort_key: tuple[int, int, str] | None = None
    total_base = 0
    total_curr = 0
    total_prior_delta = 0
    credited_cnt = 0
    distributed_cnt = 0
    trigger_cnt = 0
    pre_window_cnt = 0

    for row in megapools:
        if not isinstance(row, Mapping) or set(row.keys()) != _MEGAPOOL_ROW_KEYS:
            return False, 0, 0, 0, 0, 0, 0, None
        addr = row["megapool"]
        if not _is_lower_addr(addr) or addr in seen:
            return False, 0, 0, 0, 0, 0, 0, None
        seen.add(addr)

        if row["node_address"] is not None and not _is_lower_addr(row["node_address"]):
            return False, 0, 0, 0, 0, 0, 0, None
        if (
            row["cl_diff_status"] not in DIFF_STATUS_SET
            or row["cl_diff_status"] == DIFF_STATUS_REMOVED
            or row["lifecycle_state"] not in LIFECYCLE_STATE_SET
            or not isinstance(row["lifecycle_state_changed"], bool)
            or row["alert_level"] not in ALERT_LEVEL_SET
            or not _is_nonneg_int(row["exiting_validator_count"])
            or not _is_nonneg_int(row["slashed_validator_count"])
            or not _is_nonneg_int(row["validator_transition_count"])
            or not _is_nonneg_dec_str(row["expected_unlock_eth_wei"])
            or not _is_strictly_descending_nonneg_ints(row["crossed_thresholds_s"])
            or row["el_baseline_watch_status"] not in EXIT_WATCH_STATUSES
        ):
            return False, 0, 0, 0, 0, 0, 0, None

        ts = row["earliest_unlock_utc_timestamp_s"]
        utc = row["earliest_unlock_utc"]
        secs = row["seconds_until_unlock"]
        cd_delta = row["countdown_delta_s"]
        if ts is None:
            if utc is not None or secs is not None:
                return False, 0, 0, 0, 0, 0, 0, None
        else:
            if not _is_pos_int(ts) or utc != format_utc_timestamp(ts) or not _is_nonneg_int(secs):
                return False, 0, 0, 0, 0, 0, 0, None
        if cd_delta is not None and not _is_int(cd_delta):
            return False, 0, 0, 0, 0, 0, 0, None

        sort_key = megapool_joint_watch_sort_key(row)
        if prev_sort_key is not None and sort_key < prev_sort_key:
            return False, 0, 0, 0, 0, 0, 0, None
        prev_sort_key = sort_key

        if not (
            _is_nonneg_dec_str(row["el_baseline_eth_balance_wei"])
            and _is_nonneg_dec_str(row["el_current_eth_balance_wei"])
            and _is_signed_dec_str(row["el_balance_delta_vs_baseline_wei"])
        ):
            return False, 0, 0, 0, 0, 0, 0, None
        base_bal = int(str(row["el_baseline_eth_balance_wei"]), 10)
        curr_bal = int(str(row["el_current_eth_balance_wei"]), 10)
        delta_base = int(str(row["el_balance_delta_vs_baseline_wei"]), 10)
        if delta_base != curr_bal - base_bal:
            return False, 0, 0, 0, 0, 0, 0, None

        p_bal_str = row["el_prior_tick_eth_balance_wei"]
        p_delta_str = row["el_balance_delta_vs_prior_tick_wei"]
        if has_prior:
            if not (_is_nonneg_dec_str(p_bal_str) and _is_signed_dec_str(p_delta_str)):
                return False, 0, 0, 0, 0, 0, 0, None
            p_bal = int(str(p_bal_str), 10)
            p_delta = int(str(p_delta_str), 10)
            if p_delta != curr_bal - p_bal:
                return False, 0, 0, 0, 0, 0, 0, None
            total_prior_delta += p_delta
        else:
            if p_bal_str is not None or p_delta_str is not None:
                return False, 0, 0, 0, 0, 0, 0, None

        for bkey in (
            "el_early_credit_detected",
            "el_early_distribution_detected",
            "el_early_unlock_credit_trigger",
            "early_pre_window_activity",
        ):
            if not isinstance(row[bkey], bool):
                return False, 0, 0, 0, 0, 0, 0, None

        expected_credit = delta_base >= credit_thresh
        expected_dist = delta_base <= -credit_thresh
        expected_trigger = delta_base >= trigger_thresh
        expected_pre_window = (
            (expected_credit or expected_dist) and secs is not None and int(secs) > 0
        )
        if (
            row["el_early_credit_detected"] is not expected_credit
            or row["el_early_distribution_detected"] is not expected_dist
            or row["el_early_unlock_credit_trigger"] is not expected_trigger
            or row["early_pre_window_activity"] is not expected_pre_window
        ):
            return False, 0, 0, 0, 0, 0, 0, None

        total_base += base_bal
        total_curr += curr_bal
        if expected_credit:
            credited_cnt += 1
        if expected_dist:
            distributed_cnt += 1
        if expected_trigger:
            trigger_cnt += 1
        if expected_pre_window:
            pre_window_cnt += 1

    return (
        True,
        total_base,
        total_curr,
        credited_cnt,
        distributed_cnt,
        trigger_cnt,
        pre_window_cnt,
        total_prior_delta if has_prior else None,
    )


def verify_saturn_joint_watch_report(report: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-saturn-joint-watch.v1`` artifacts."""
    if not isinstance(report, Mapping):
        return False
    if _contains_float(report) or _has_unlocked_nested_authority(report):
        return False
    if set(report.keys()) not in (_REPORT_KEYS, _REPORT_KEYS_WITH_AUDIT):
        return False
    has_burnable_audit = "burnable_collateral_audit" in report
    if report["schema"] != JOINT_WATCH_SCHEMA:
        return False
    if type(report["disclaimer"]) is not str or not report["disclaimer"].strip():
        return False
    if (
        report["rpc_cost_usd_micros"] != 0
        or report["shadow_only"] is not True
        or report["observation_only"] is not True
        or report["execution_eligible"] is not False
        or report["release_permitted"] is not False
        or report["promotion_evaluated"] is not False
        or report["counts_toward_direct_5bps_gate"] is not False
    ):
        return False

    digest = report["report_sha256"]
    if not _is_sha256(digest):
        return False
    stripped = {k: v for k, v in report.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(stripped)) != digest:
        return False

    seq = report["sequence_index"]
    if not _is_pos_int(seq):
        return False

    prov = report["provenance"]
    params = report["parameters"]
    cl_snap = report["cl_snapshot"]
    el_snap = report["el_snapshot"]
    origin = report["series_origin"]
    prior_joint = report["prior_joint"]
    deltas = report["rolling_deltas"]
    history = report["rolling_history"]
    summary = report["summary"]
    megapools = report["megapools"]

    burnable_audit: Mapping[str, Any] | None = None
    if has_burnable_audit:
        raw_audit = report["burnable_collateral_audit"]
        if not isinstance(raw_audit, Mapping):
            return False
        burnable_audit = raw_audit

    if not _verify_provenance(
        prov,
        sequence_index=seq,
        burnable_collateral_audit=burnable_audit,
    ):
        return False
    if not _verify_parameters(params):
        return False
    if not _verify_cl_snapshot(cl_snap, prov):
        return False
    if not _verify_el_snapshot(el_snap, prov, has_burnable_audit=has_burnable_audit):
        return False

    has_prior = seq > 1
    (
        mp_ok,
        total_base_mp,
        total_curr_mp,
        credited_cnt,
        distributed_cnt,
        trigger_cnt,
        pre_window_cnt,
        total_prior_mp_delta,
    ) = _verify_megapools(megapools=megapools, has_prior=has_prior, params=params)
    if not mp_ok:
        return False

    if (
        el_snap["credited_megapool_count"] != credited_cnt
        or el_snap["distributed_megapool_count"] != distributed_cnt
        or el_snap["early_unlock_credit_trigger_count"] != trigger_cnt
        or el_snap["early_pre_window_activity_count"] != pre_window_cnt
    ):
        return False

    cl_window_s = int(params["el_cl_approaching_window_s"])
    expected_cl_approaching = any(
        row["lifecycle_state"] in CL_APPROACHING_OR_CROSSED_STATES
        or (
            row["seconds_until_unlock"] is not None
            and int(row["seconds_until_unlock"]) <= cl_window_s
        )
        for row in megapools
    )
    if el_snap["cl_window_approaching_or_crossed"] is not expected_cl_approaching:
        return False

    dp_delta_opt: int | None = (
        None
        if el_snap["deposit_pool_delta_vs_baseline_wei"] is None
        else int(str(el_snap["deposit_pool_delta_vs_baseline_wei"]), 10)
    )
    expected_el_verdict, expected_dp_surge = determine_el_watch_verdict(
        deposit_pool_balance_wei=int(str(el_snap["deposit_pool_balance_wei"]), 10),
        deposit_pool_delta_wei=dp_delta_opt,
        deposit_pool_surge_threshold_wei=int(
            str(params["el_deposit_pool_surge_threshold_wei"]), 10
        ),
        early_unlock_trigger_threshold_wei=int(
            str(params["el_early_unlock_trigger_threshold_wei"]), 10
        ),
        credited_megapool_count=credited_cnt,
        distributed_megapool_count=distributed_cnt,
        early_unlock_credit_trigger_count=trigger_cnt,
        cl_window_approaching_or_crossed=expected_cl_approaching,
    )
    if (
        el_snap["deposit_pool_surge_detected"] is not expected_dp_surge
        or el_snap["el_watch_verdict"] != expected_el_verdict
    ):
        return False

    if has_burnable_audit and not _verify_burnable_collateral_audit(
        burnable_audit,
        el_snap=el_snap,
        params=params,
    ):
        return False

    if not _verify_series_origin_and_prior(
        sequence_index=seq,
        origin=origin,
        prior_joint=prior_joint,
        deltas=deltas,
        cl_snap=cl_snap,
        el_snap=el_snap,
        prov=prov,
        total_curr_mp_wei=total_curr_mp,
    ):
        return False

    if has_prior and (
        total_prior_mp_delta is None
        or deltas["tick_megapool_balance_delta_wei"] != str(total_prior_mp_delta)
    ):
        return False

    expected_verdict = determine_joint_watch_verdict(
        cl_watcher_verdict=str(cl_snap["watcher_status_verdict"]),
        el_watch_verdict=str(el_snap["el_watch_verdict"]),
        deposit_pool_surge_detected=bool(el_snap["deposit_pool_surge_detected"]),
        credited_megapool_count=credited_cnt,
        distributed_megapool_count=distributed_cnt,
        horizon_crossing_count=int(cl_snap["horizon_crossing_count"]),
    )
    if report["joint_verdict"] != expected_verdict:
        return False
    expected_material = expected_verdict != VERDICT_QUIET_COUNTDOWN
    if report["material_activity_detected"] is not expected_material:
        return False

    earliest_row = next(
        (r for r in megapools if r["earliest_unlock_utc_timestamp_s"] is not None),
        None,
    )
    earliest_mp = None if earliest_row is None else earliest_row["megapool"]
    earliest_ts = None if earliest_row is None else earliest_row["earliest_unlock_utc_timestamp_s"]
    earliest_utc = None if earliest_row is None else earliest_row["earliest_unlock_utc"]
    earliest_cd = None if earliest_row is None else earliest_row["seconds_until_unlock"]

    if not _verify_rolling_history(
        history=history,
        sequence_index=seq,
        max_history_ticks=int(params["max_history_ticks"]),
        origin=origin,
        prior_joint=prior_joint,
        cl_snap=cl_snap,
        el_snap=el_snap,
        prov=prov,
        joint_verdict=expected_verdict,
        total_curr_mp_wei=total_curr_mp,
        earliest_countdown_s=earliest_cd,
    ):
        return False

    if not isinstance(summary, Mapping) or set(summary.keys()) != _SUMMARY_KEYS:
        return False
    expected_summary: dict[str, Any] = {
        "joint_verdict": expected_verdict,
        "material_activity_detected": expected_material,
        "sequence_index": seq,
        "rolling_history_count": len(history),
        "tracked_megapool_count": len(megapools),
        "cl_watcher_verdict": cl_snap["watcher_status_verdict"],
        "el_watch_verdict": el_snap["el_watch_verdict"],
        "deposit_pool_balance_wei": el_snap["deposit_pool_balance_wei"],
        "deposit_pool_surge_detected": el_snap["deposit_pool_surge_detected"],
        "total_baseline_megapool_balance_wei": str(total_base_mp),
        "total_current_megapool_balance_wei": str(total_curr_mp),
        "total_megapool_balance_delta_vs_baseline_wei": str(total_curr_mp - total_base_mp),
        "tick_deposit_pool_delta_wei": deltas["tick_deposit_pool_delta_wei"],
        "tick_megapool_balance_delta_wei": deltas["tick_megapool_balance_delta_wei"],
        "cumulative_head_slot_delta": deltas["cumulative_head_slot_delta"],
        "cumulative_el_block_delta": deltas["cumulative_el_block_delta"],
        "cumulative_deposit_pool_delta_wei": deltas["cumulative_deposit_pool_delta_wei"],
        "cumulative_megapool_balance_delta_wei": deltas["cumulative_megapool_balance_delta_wei"],
        "credited_megapool_count": credited_cnt,
        "distributed_megapool_count": distributed_cnt,
        "early_unlock_credit_trigger_count": trigger_cnt,
        "early_pre_window_activity_count": pre_window_cnt,
        "horizon_crossing_count": cl_snap["horizon_crossing_count"],
        "validator_transition_count": cl_snap["validator_transition_count"],
        "earliest_megapool": earliest_mp,
        "earliest_unlock_utc_timestamp_s": earliest_ts,
        "earliest_unlock_utc": earliest_utc,
        "earliest_countdown_s": earliest_cd,
        "next_recommended_check_seconds": cl_snap["next_recommended_check_seconds"],
        "next_recommended_check_utc": cl_snap["next_recommended_check_utc"],
    }
    return dict(summary) == expected_summary


def verify_saturn_joint_watch_against_inputs(
    report: Mapping[str, Any],
    cl_watcher_report: Mapping[str, Any],
    el_balance_watch_report: Mapping[str, Any],
    *,
    prior_joint_watch_report: Mapping[str, Any] | None = None,
) -> bool:
    """Re-verify ``report`` and prove canonical equality with rebuilt output from exact inputs."""
    if not verify_saturn_joint_watch_report(report):
        return False
    prov = report["provenance"]
    params = report["parameters"]
    try:
        rebuilt = build_saturn_joint_watch_report(
            cl_watcher_report,
            el_balance_watch_report,
            prior_joint_watch_report=prior_joint_watch_report,
            capture_mode=str(prov["capture_mode"]),
            beacon_requests_used=int(prov["beacon_requests_used"]),
            el_requests_used=int(prov["el_requests_used"]),
            beacon_url_redacted=prov["beacon_url_redacted"],
            el_rpc_url_redacted=prov["el_rpc_url_redacted"],
            max_history_ticks=int(params["max_history_ticks"]),
            cl_watcher_file_sha256=prov["cl_watcher_file_sha256"],
            el_watch_file_sha256=prov["el_watch_file_sha256"],
            prior_joint_watch_file_sha256=prov["prior_joint_watch_file_sha256"],
        )
    except ValueError, RuntimeError:
        return False
    return canonical_json(rebuilt) == canonical_json(report)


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


def render_saturn_joint_watch_markdown(report: Mapping[str, Any]) -> str:
    """Render a deterministic, zero-float Markdown report for a verified joint watch artifact."""
    if not verify_saturn_joint_watch_report(report):
        raise ValueError(f"cannot render unverified {JOINT_WATCH_SCHEMA} report")

    prov = report["provenance"]
    cl_snap = report["cl_snapshot"]
    el_snap = report["el_snapshot"]
    origin = report["series_origin"]
    prior = report["prior_joint"]
    deltas = report["rolling_deltas"]
    history = report["rolling_history"]
    summary = report["summary"]
    megapools = report["megapools"]

    tick_slot_fmt = (
        "N/A" if deltas["tick_head_slot_delta"] is None else f"+{deltas['tick_head_slot_delta']:,}"
    )
    tick_blk_fmt = (
        "N/A" if deltas["tick_el_block_delta"] is None else f"+{deltas['tick_el_block_delta']:,}"
    )
    tick_dp_fmt = (
        "N/A"
        if deltas["tick_deposit_pool_delta_wei"] is None
        else _fmt_signed_wei_eth(int(deltas["tick_deposit_pool_delta_wei"], 10))
    )
    tick_mp_fmt = (
        "N/A"
        if deltas["tick_megapool_balance_delta_wei"] is None
        else _fmt_signed_wei_eth(int(deltas["tick_megapool_balance_delta_wei"], 10))
    )
    tick_rate_fmt = (
        "N/A"
        if deltas["tick_reth_exchange_rate_delta_wad"] is None
        else _fmt_signed_wad_rate(int(deltas["tick_reth_exchange_rate_delta_wad"], 10))
    )

    lines: list[str] = [
        "# Saturn-1 CL + EL Joint Rolling Time-Series Watcher",
        "",
        f"> **Disclaimer**: {report['disclaimer']}",
        "",
        "## Joint Severity Verdict & Authority Boundary",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Schema | `{report['schema']}` |",
        f"| Sequence Index | `{report['sequence_index']}` (history ticks: `{len(history)}`) |",
        f"| Report SHA-256 | `{report['report_sha256']}` |",
        f"| Joint Binding SHA-256 | `{prov['joint_binding_sha256']}` |",
        f"| Capture Mode | `{prov['capture_mode']}` |",
        (
            f"| Requests Used (CL + EL = Total) | `{prov['beacon_requests_used']}` + "
            f"`{prov['el_requests_used']}` = `{prov['total_requests_used']}` "
            f"(`{report['rpc_cost_usd_micros']} USD micros`) |"
        ),
        f"| Joint Verdict | **`{report['joint_verdict']}`** |",
        f"| Material Activity Detected | `{report['material_activity_detected']}` |",
        (
            f"| Layer Verdicts (CL / EL) | `{cl_snap['watcher_status_verdict']}` / "
            f"`{el_snap['el_watch_verdict']}` |"
        ),
        (
            f"| Earliest Unlock | `{summary['earliest_megapool'] or 'N/A'}` at "
            f"`{summary['earliest_unlock_utc'] or 'N/A'}` "
            f"(`{_fmt_duration_seconds(summary['earliest_countdown_s'])}`) |"
        ),
        (
            f"| Next Recommended Check | `{summary['next_recommended_check_utc']}` "
            f"(in `{_fmt_duration_seconds(summary['next_recommended_check_seconds'])}`) |"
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
        "## Cross-Layer Telemetry & Rolling Deltas",
        "",
        "| Metric | Origin (Tick 1) | Current | Tick Delta | Cumulative Delta |",
        "| --- | ---: | ---: | ---: | ---: |",
        (
            f"| Beacon Head Slot | `{origin['head_slot']:,}` | "
            f"`{cl_snap['head_slot']:,}` | `{tick_slot_fmt}` | "
            f"`+{deltas['cumulative_head_slot_delta']:,}` |"
        ),
        (
            f"| EL Block Number | `{origin['el_block_number']:,}` | "
            f"`{el_snap['block_number']:,}` | `{tick_blk_fmt}` | "
            f"`+{deltas['cumulative_el_block_delta']:,}` |"
        ),
        (
            f"| RocketDepositPool | "
            f"`{_fmt_wei_eth(int(origin['deposit_pool_balance_wei'], 10))}` | "
            f"`{_fmt_wei_eth(int(el_snap['deposit_pool_balance_wei'], 10))}` | "
            f"`{tick_dp_fmt}` | "
            f"`{_fmt_signed_wei_eth(int(deltas['cumulative_deposit_pool_delta_wei'], 10))}` |"
        ),
        (
            f"| Total Megapool ETH | "
            f"`{_fmt_wei_eth(int(origin['total_megapool_balance_wei'], 10))}` | "
            f"`{_fmt_wei_eth(int(summary['total_current_megapool_balance_wei'], 10))}` | "
            f"`{tick_mp_fmt}` | "
            f"`{_fmt_signed_wei_eth(int(deltas['cumulative_megapool_balance_delta_wei'], 10))}` |"
        ),
        (
            f"| rETH Exchange Rate | "
            f"`{_fmt_wad_rate(int(origin['reth_exchange_rate_wad'], 10))}` | "
            f"`{_fmt_wad_rate(int(el_snap['reth_exchange_rate_wad'], 10))}` | "
            f"`{tick_rate_fmt}` | "
            f"`{_fmt_signed_wad_rate(int(deltas['cumulative_reth_exchange_rate_delta_wad'], 10))}`"
            " |"
        ),
        "",
        (
            f"- CL Head UTC: `{cl_snap['head_utc']}` (epoch `{cl_snap['head_epoch']:,}`, "
            f"global alert `{cl_snap['global_alert_level']}`, "
            f"horizon crossings `{cl_snap['horizon_crossing_count']}`, "
            f"validator transitions `{cl_snap['validator_transition_count']}`)"
        ),
        (
            f"- EL Block UTC: `{el_snap['block_utc']}` (base fee "
            f"`{_fmt_wei_gwei(int(el_snap['base_fee_wei'], 10))}`, "
            f"DepositPool surge `{el_snap['deposit_pool_surge_detected']}`)"
        ),
    ]

    if prior is not None:
        lines.append(
            f"- Prior Joint Tick: seq `{prior['sequence_index']}` "
            f"(`{prior['report_sha256'][:16]}...`, verdict `{prior['joint_verdict']}`)"
        )

    if "burnable_collateral_audit" in report:
        audit = report["burnable_collateral_audit"]
        node_bal_fmt = (
            "N/A"
            if audit["deposit_pool_node_balance_wei"] is None
            else (
                f"`{_fmt_wei_eth(int(audit['deposit_pool_node_balance_wei'], 10))}` "
                f"(`{audit['deposit_pool_node_balance_wei']}` wei)"
            )
        )
        legacy_exc_fmt = (
            "N/A"
            if audit["legacy_deposit_pool_excess_balance_wei"] is None
            else (
                f"`{_fmt_wei_eth(int(audit['legacy_deposit_pool_excess_balance_wei'], 10))}` "
                f"(`{audit['legacy_deposit_pool_excess_balance_wei']}` wei)"
            )
        )
        legacy_phantom_fmt = (
            "N/A"
            if audit["legacy_excess_phantom_wei"] is None
            else (
                f"`{_fmt_wei_eth(int(audit['legacy_excess_phantom_wei'], 10))}` "
                f"(`{audit['legacy_excess_phantom_wei']}` wei)"
            )
        )
        lines.extend(
            [
                "",
                "## Burnable Collateral & Queue-Lock Audit (RocketStorage)",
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
            ]
        )

    lines.extend(
        [
            "",
            "## Unified Per-Megapool CL + EL Status",
            "",
            (
                "| Megapool | Lifecycle State | Earliest Unlock UTC | Countdown | "
                "Crossed Horizons | EL Balance | vs Baseline | vs Prior Tick | "
                "Pre-Window Activity |"
            ),
            "| --- | --- | --- | ---: | --- | ---: | ---: | ---: | --- |",
        ]
    )

    for row in megapools:
        crossed_list = row["crossed_thresholds_s"]
        crossed_fmt = (
            ", ".join(_fmt_duration_seconds(int(t)) for t in crossed_list)
            if crossed_list
            else "none"
        )
        prior_delta_fmt = (
            "N/A"
            if row["el_balance_delta_vs_prior_tick_wei"] is None
            else _fmt_signed_wei_eth(int(row["el_balance_delta_vs_prior_tick_wei"], 10))
        )
        lines.append(
            f"| `{row['megapool']}` | `{row['lifecycle_state']}` | "
            f"`{row['earliest_unlock_utc'] or 'N/A'}` | "
            f"`{_fmt_duration_seconds(row['seconds_until_unlock'])}` | "
            f"`{crossed_fmt}` | "
            f"`{_fmt_wei_eth(int(row['el_current_eth_balance_wei'], 10))}` | "
            f"`{_fmt_signed_wei_eth(int(row['el_balance_delta_vs_baseline_wei'], 10))}` | "
            f"`{prior_delta_fmt}` | "
            f"`{row['early_pre_window_activity']}` |"
        )

    lines.extend(
        [
            "",
            "## Rolling Time-Series History",
            "",
            (
                "| Seq | Head Slot | Head UTC | EL Block | DepositPool | "
                "Total Megapool ETH | Earliest Countdown | Joint Verdict |"
            ),
            "| ---: | ---: | --- | ---: | ---: | ---: | ---: | --- |",
        ]
    )

    lines.extend(
        f"| `{tick['sequence_index']}` | `{tick['head_slot']:,}` | `{tick['head_utc']}` | "
        f"`{tick['el_block_number']:,}` | "
        f"`{_fmt_wei_eth(int(tick['deposit_pool_balance_wei'], 10))}` | "
        f"`{_fmt_wei_eth(int(tick['total_megapool_balance_wei'], 10))}` | "
        f"`{_fmt_duration_seconds(tick['earliest_countdown_s'])}` | "
        f"`{tick['joint_verdict']}` |"
        for tick in history
    )

    lines.extend(
        [
            "",
            "## Provenance Digests",
            "",
            f"- `baseline_exit_unlocks_sha256`: `{prov['baseline_exit_unlocks_sha256']}`",
            f"- `cl_watcher_sha256`: `{prov['cl_watcher_sha256']}`",
            f"- `el_watch_sha256`: `{prov['el_watch_sha256']}`",
            f"- `prior_joint_watch_sha256`: `{prov['prior_joint_watch_sha256']}`",
            "",
        ]
    )
    return "\n".join(lines)


__all__ = [
    "CAPTURE_MODES",
    "CAPTURE_MODE_LIVE_JOINT_REFRESH",
    "CAPTURE_MODE_OFFLINE_COMPOSITION",
    "CHAIN_ID",
    "DEFAULT_MAX_HISTORY_TICKS",
    "DISCLAIMER",
    "JOINT_VERDICTS_LOW_TO_HIGH",
    "JOINT_VERDICT_SET",
    "JOINT_WATCH_SCHEMA",
    "LIVE_JOINT_EXPECTED_BEACON_REQUESTS",
    "LIVE_JOINT_EXPECTED_EL_REQUESTS",
    "LIVE_JOINT_EXPECTED_TOTAL_REQUESTS",
    "LIVE_JOINT_ROCKET_STORAGE_EXPECTED_EL_REQUESTS",
    "LIVE_JOINT_ROCKET_STORAGE_EXPECTED_TOTAL_REQUESTS",
    "MAX_HISTORY_TICKS",
    "MAX_LIVE_BEACON_REQUESTS",
    "MAX_LIVE_EL_REQUESTS",
    "MAX_LIVE_JOINT_TOTAL_REQUESTS",
    "MIN_HISTORY_TICKS",
    "MIN_LIVE_BEACON_REQUESTS",
    "MIN_LIVE_EL_REQUESTS",
    "VERDICT_DEPOSIT_POOL_SURGE_OBSERVED",
    "VERDICT_HORIZON_CROSSED",
    "VERDICT_IMMINENT_UNLOCK_WINDOW",
    "VERDICT_MEGAPOOL_BALANCE_ACTIVITY",
    "VERDICT_QUIET_COUNTDOWN",
    "VERDICT_UNLOCKED_SHADOW_TRIGGER",
    "VERDICT_VALIDATOR_STATE_CHANGED",
    "StrictJsonError",
    "build_saturn_joint_watch_report",
    "compute_joint_binding_sha256",
    "determine_joint_watch_verdict",
    "megapool_joint_watch_sort_key",
    "render_saturn_joint_watch_markdown",
    "seal_saturn_joint_watch_report",
    "strict_json_loads",
    "verify_saturn_joint_watch_against_inputs",
    "verify_saturn_joint_watch_report",
]
