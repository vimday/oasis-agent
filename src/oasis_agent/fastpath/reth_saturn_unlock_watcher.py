"""Zero-float Saturn-1 Exit-Queue Unlock Watcher & Multi-Snapshot Beacon Delta Diff Verifier.

Consumes two fail-closed verified ``oasis.reth-saturn-unlock-calendar.v1`` snapshots
(``baseline_calendar`` at ``t0`` and ``current_calendar`` at ``t1``) and produces a sealed,
deterministic, observation-only diff report (``oasis.reth-saturn-unlock-watcher.v1``) covering:

1. Monotonic Beacon Chain & execution-layer progression enforcement
   (``current_head_slot >= baseline_head_slot``,
   ``current_head_timestamp_s >= baseline_head_timestamp_s``,
   ``chain_id == 1``, Mainnet genesis pinning, and no conflicting block/head roots at equal height).
2. Exact pure-integer Beacon & queue delta telemetry:
   ``head_slot_delta``, ``head_epoch_delta``, ``elapsed_wall_seconds``,
   ``expected_slot_seconds`` (``head_slot_delta * 12``), and ``slot_clock_drift_s``.
3. Per-Megapool and per-validator exit-queue diffs:
   added/removed Megapools, newly exiting validators, newly completed withdrawals, exact Beacon
   validator status & slashing transitions (``active_exiting -> exited_unslashed ->
   withdrawal_possible -> withdrawal_done``, ``active_slashed``, etc.), countdown deltas,
   ``withdrawable_epoch_changed`` detection, and signed ``eth_to_unlock_delta_wei``.
4. Deterministic horizon crossing alerts (default ``14d / 7d / 24h / 1h / 0s``) and imminent
   unlock clusters ordered ascending by ``earliest_unlock_utc_timestamp_s``.
5. Deterministic watcher status verdict with strict precedence (lowest to highest):
   ``steady_countdown`` < ``horizon_crossed`` < ``validator_state_changed`` <
   ``queue_composition_changed`` < ``imminent_unlock_window`` < ``unlocked_shadow_trigger``.

Hard safety invariants:
- Observation & shadow only: ZERO private keys, ZERO signing, ZERO broadcasts, ZERO paid RPC
  (``rpc_cost_usd_micros: 0``), ZERO ``.env`` reads.
- 100% pure Python ``int`` arithmetic and verification (ZERO ``float``, ZERO ``assert``).
- Permanently locked non-authority flags everywhere:
  ``shadow_only: True``, ``observation_only: True``, ``execution_eligible: False``,
  ``release_permitted: False``, ``promotion_evaluated: False``,
  ``counts_toward_direct_5bps_gate: False``.
"""

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final
from urllib.parse import urlsplit

from oasis_agent.fastpath.reth_saturn_unlock_calendar import (
    ALERT_INFO,
    ALERT_LEVEL_SET,
    ALERT_LEVELS_LOW_TO_HIGH,
    BEACON_VALIDATOR_STATUSES,
    CALENDAR_SCHEMA,
    CHAIN_ID,
    FAR_FUTURE_EPOCH,
    JS_MAX_SAFE_INT,
    LIFECYCLE_STATE_SET,
    LOCKED_LIFECYCLE_STATES,
    MAINNET_GENESIS_TIME,
    MAINNET_GENESIS_VALIDATORS_ROOT,
    MAX_FINITE_EPOCH,
    MAX_TRACKED_MEGAPOOLS,
    MAX_VALIDATORS_PER_MEGAPOOL,
    POLL_INTERVAL_DRAINED_S,
    SECONDS_24H,
    SECONDS_PER_SLOT,
    SLOTS_PER_EPOCH,
    STATE_BEACON_WITHDRAWABLE_AWAITING_FINAL_PROOF,
    STATE_DISTRIBUTED_OR_DRAINED,
    STATE_EXECUTION_UNLOCKED_CALLABLE,
    STATE_EXITING_SCHEDULED,
    STATE_IMMINENT_WINDOW_LT_24H,
    STATE_SLASHED_LONG_DELAY,
    STATE_UNKNOWN_FAR_FUTURE,
    UINT64_MAX,
    UNLOCKED_LIFECYCLE_STATES,
    WAD,
    ZERO_ADDRESS,
    ZERO_HASH32,
    StrictJsonError,
    determine_alert_level,
    determine_recommended_poll_interval_s,
    format_utc_timestamp,
    strict_json_loads,
    verify_saturn_unlock_calendar_report,
    verify_saturn_unlock_calendar_transition,
)
from oasis_agent.models.common import canonical_json, sha256_hex

WATCHER_SCHEMA: Final[str] = "oasis.reth-saturn-unlock-watcher.v1"

DISCLAIMER: Final[str] = (
    "Observation and shadow watch artifact only. Non-executable: zero signing, zero broadcasts, "
    "zero paid RPC, and strictly excluded from the direct-pool 5 bps release gate."
)

CAPTURE_MODE_OFFLINE_DIFF: Final[str] = "offline_diff"
CAPTURE_MODE_LIVE_BEACON_REFRESH: Final[str] = "live_beacon_refresh"
CAPTURE_MODES: Final[frozenset[str]] = frozenset(
    {CAPTURE_MODE_OFFLINE_DIFF, CAPTURE_MODE_LIVE_BEACON_REFRESH}
)

WALL_CLOCK_SOURCE_BEACON_HEAD: Final[str] = "beacon_head_timestamp"
WALL_CLOCK_SOURCE_CALLER_OBSERVED: Final[str] = "caller_observed_wall_clock"
WALL_CLOCK_SOURCES: Final[frozenset[str]] = frozenset(
    {WALL_CLOCK_SOURCE_BEACON_HEAD, WALL_CLOCK_SOURCE_CALLER_OBSERVED}
)

# Default descending horizon thresholds: 14d, 7d, 24h, 1h, 0s.
DEFAULT_HORIZON_ALERT_THRESHOLDS_S: Final[tuple[int, ...]] = (
    1_209_600,
    604_800,
    86_400,
    3_600,
    0,
)
MAX_HORIZON_THRESHOLDS: Final[int] = 16
MAX_HORIZON_THRESHOLD_S: Final[int] = 365 * SECONDS_24H
MAX_LIVE_BEACON_REQUESTS: Final[int] = 6

# Deterministic watcher status verdicts in strict lowest-to-highest precedence order.
VERDICT_STEADY_COUNTDOWN: Final[str] = "steady_countdown"
VERDICT_HORIZON_CROSSED: Final[str] = "horizon_crossed"
VERDICT_VALIDATOR_STATE_CHANGED: Final[str] = "validator_state_changed"
VERDICT_QUEUE_COMPOSITION_CHANGED: Final[str] = "queue_composition_changed"
VERDICT_IMMINENT_UNLOCK_WINDOW: Final[str] = "imminent_unlock_window"
VERDICT_UNLOCKED_SHADOW_TRIGGER: Final[str] = "unlocked_shadow_trigger"

WATCHER_VERDICTS_LOW_TO_HIGH: Final[tuple[str, ...]] = (
    VERDICT_STEADY_COUNTDOWN,
    VERDICT_HORIZON_CROSSED,
    VERDICT_VALIDATOR_STATE_CHANGED,
    VERDICT_QUEUE_COMPOSITION_CHANGED,
    VERDICT_IMMINENT_UNLOCK_WINDOW,
    VERDICT_UNLOCKED_SHADOW_TRIGGER,
)
WATCHER_VERDICT_SET: Final[frozenset[str]] = frozenset(WATCHER_VERDICTS_LOW_TO_HIGH)

DIFF_STATUS_RETAINED: Final[str] = "retained"
DIFF_STATUS_ADDED: Final[str] = "added"
DIFF_STATUS_REMOVED: Final[str] = "removed"
DIFF_STATUS_SET: Final[frozenset[str]] = frozenset(
    {DIFF_STATUS_RETAINED, DIFF_STATUS_ADDED, DIFF_STATUS_REMOVED}
)

COMPLETION_KIND_BEACON_WITHDRAWAL_DONE: Final[str] = "beacon_withdrawal_done"
COMPLETION_KIND_EXECUTION_EXIT_CLEARED: Final[str] = "execution_exit_cleared"
COMPLETION_KINDS: Final[frozenset[str]] = frozenset(
    {COMPLETION_KIND_BEACON_WITHDRAWAL_DONE, COMPLETION_KIND_EXECUTION_EXIT_CLEARED}
)

REMOVAL_REASON_MEGAPOOL_REMOVED: Final[str] = "megapool_removed"
REMOVAL_REASON_EXECUTION_EXIT_CLEARED: Final[str] = "execution_exit_cleared"
REMOVAL_REASON_UNTRACKED_OR_UNRESOLVED: Final[str] = "untracked_or_unresolved"
REMOVAL_REASONS: Final[frozenset[str]] = frozenset(
    {
        REMOVAL_REASON_MEGAPOOL_REMOVED,
        REMOVAL_REASON_EXECUTION_EXIT_CLEARED,
        REMOVAL_REASON_UNTRACKED_OR_UNRESOLVED,
    }
)

_ALERT_URGENCY_RANK: Final[dict[str, int]] = {
    level: idx for idx, level in enumerate(ALERT_LEVELS_LOW_TO_HIGH)
}

_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_LOWER_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{40}$")
_LOWER_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_LOWER_PUBKEY48_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{96}$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_SIGNED_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|-?[1-9][0-9]*)$")

_WATCHER_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "disclaimer",
        "provenance",
        "calendar_snapshots",
        "parameters",
        "beacon_delta",
        "watcher_status_verdict",
        "material_change_detected",
        "next_recommended_check_seconds",
        "next_recommended_check_timestamp_s",
        "next_recommended_check_utc",
        "summary",
        "queue_diff",
        "horizon_crossings",
        "megapool_diffs",
        "imminent_unlock_clusters",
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
        "beacon_requests_used",
        "beacon_url_redacted",
        "slots_per_epoch",
        "seconds_per_slot",
        "genesis_time",
        "genesis_validators_root",
        "baseline_calendar_schema",
        "baseline_calendar_sha256",
        "baseline_calendar_file_sha256",
        "baseline_exit_unlocks_sha256",
        "baseline_beacon_countdown_sha256",
        "current_calendar_schema",
        "current_calendar_sha256",
        "current_calendar_file_sha256",
        "current_exit_unlocks_sha256",
        "current_beacon_countdown_sha256",
        "current_calendar_links_baseline",
        "snapshot_pair_sha256",
    }
)

_CALENDAR_SNAPSHOTS_KEYS: Final[frozenset[str]] = frozenset({"baseline", "current"})

_SNAPSHOT_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "report_sha256",
        "exit_unlocks_sha256",
        "beacon_countdown_sha256",
        "beacon_head_slot",
        "beacon_head_epoch",
        "beacon_head_root",
        "beacon_head_timestamp_s",
        "beacon_head_utc",
        "exit_unlocks_block_number",
        "exit_unlocks_block_hash",
        "global_alert_level",
        "megapools_tracked",
        "total_exiting_validators",
        "total_pending_protocol_share_eth_wei",
        "total_locked_protocol_share_eth_wei",
        "total_callable_protocol_share_eth_wei",
    }
)

_PARAMETERS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "horizon_alert_thresholds_s",
        "imminent_window_threshold_s",
        "slots_per_epoch",
        "seconds_per_slot",
        "max_live_beacon_requests",
    }
)

_BEACON_DELTA_KEYS: Final[frozenset[str]] = frozenset(
    {
        "baseline_head_slot",
        "current_head_slot",
        "head_slot_delta",
        "baseline_head_epoch",
        "current_head_epoch",
        "head_epoch_delta",
        "baseline_head_timestamp_s",
        "current_head_timestamp_s",
        "baseline_head_utc",
        "current_head_utc",
        "elapsed_wall_seconds",
        "expected_slot_seconds",
        "slot_clock_drift_s",
        "wall_clock_source",
        "baseline_execution_block_number",
        "current_execution_block_number",
        "execution_block_delta",
    }
)

_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "watcher_status_verdict",
        "material_change_detected",
        "baseline_global_alert_level",
        "current_global_alert_level",
        "global_alert_level_changed",
        "baseline_megapools_tracked",
        "current_megapools_tracked",
        "added_megapool_count",
        "removed_megapool_count",
        "newly_unlocked_megapool_count",
        "newly_beacon_withdrawable_megapool_count",
        "megapool_lifecycle_transition_count",
        "newly_exiting_validator_count",
        "newly_completed_withdrawal_count",
        "removed_validator_count",
        "validator_transition_count",
        "newly_slashed_validator_count",
        "withdrawable_epoch_change_count",
        "horizon_crossing_count",
        "imminent_unlock_cluster_count",
        "total_baseline_eth_to_unlock_wei",
        "total_current_eth_to_unlock_wei",
        "total_eth_to_unlock_delta_wei",
        "total_current_locked_eth_wei",
        "total_current_callable_eth_wei",
        "earliest_cluster_megapool",
        "earliest_cluster_unlock_utc_timestamp_s",
        "earliest_cluster_unlock_utc",
        "earliest_cluster_countdown_s",
        "earliest_cluster_expected_unlock_eth_wei",
        "next_recommended_check_seconds",
        "next_recommended_check_utc",
    }
)

_QUEUE_DIFF_KEYS: Final[frozenset[str]] = frozenset(
    {
        "added_megapools",
        "removed_megapools",
        "newly_unlocked_megapools",
        "newly_beacon_withdrawable_megapools",
        "megapool_lifecycle_transitions",
        "withdrawable_epoch_changes",
        "newly_exiting_validators",
        "newly_completed_withdrawals",
        "removed_validators",
        "validator_transitions",
    }
)

_MEGAPOOL_LIFECYCLE_TRANSITION_KEYS: Final[frozenset[str]] = frozenset(
    {
        "megapool",
        "baseline_lifecycle_state",
        "current_lifecycle_state",
        "lifecycle_state_changed",
        "baseline_alert_level",
        "current_alert_level",
        "alert_level_changed",
    }
)

_WITHDRAWABLE_EPOCH_CHANGE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "megapool",
        "baseline_max_withdrawable_epoch",
        "current_max_withdrawable_epoch",
        "epoch_delta",
    }
)

_NEWLY_EXITING_VALIDATOR_KEYS: Final[frozenset[str]] = frozenset(
    {
        "megapool",
        "validator_id",
        "pubkey_hex",
        "beacon_index",
        "status",
        "slashed",
        "withdrawable_epoch",
        "ready_for_final_balance",
    }
)

_COMPLETED_WITHDRAWAL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "megapool",
        "validator_id",
        "pubkey_hex",
        "beacon_index",
        "completion_kind",
        "baseline_status",
        "current_status",
        "withdrawable_epoch",
    }
)

_REMOVED_VALIDATOR_KEYS: Final[frozenset[str]] = frozenset(
    {
        "megapool",
        "validator_id",
        "pubkey_hex",
        "beacon_index",
        "baseline_status",
        "withdrawable_epoch",
        "removal_reason",
    }
)

_VALIDATOR_TRANSITION_KEYS: Final[frozenset[str]] = frozenset(
    {
        "megapool",
        "validator_id",
        "pubkey_hex",
        "beacon_index",
        "baseline_status",
        "current_status",
        "status_changed",
        "baseline_slashed",
        "current_slashed",
        "newly_slashed",
        "baseline_ready_for_final_balance",
        "current_ready_for_final_balance",
        "newly_ready_for_final_balance",
        "baseline_withdrawable_epoch",
        "current_withdrawable_epoch",
        "withdrawable_epoch_changed",
        "withdrawable_epoch_delta",
    }
)

_HORIZON_CROSSING_KEYS: Final[frozenset[str]] = frozenset(
    {
        "megapool",
        "threshold_s",
        "threshold_label",
        "baseline_countdown_s",
        "current_countdown_s",
        "current_lifecycle_state",
        "current_alert_level",
        "expected_unlock_eth_wei",
        "triggers_unlocked_shadow",
    }
)

_MEGAPOOL_DIFF_KEYS: Final[frozenset[str]] = frozenset(
    {
        "megapool",
        "node_address",
        "diff_status",
        "baseline_lifecycle_state",
        "current_lifecycle_state",
        "lifecycle_state_changed",
        "baseline_alert_level",
        "current_alert_level",
        "baseline_exiting_validator_count",
        "current_exiting_validator_count",
        "exiting_validator_count_delta",
        "baseline_slashed_validator_count",
        "current_slashed_validator_count",
        "baseline_max_withdrawable_epoch",
        "current_max_withdrawable_epoch",
        "withdrawable_epoch_changed",
        "withdrawable_epoch_delta",
        "baseline_countdown_s",
        "current_countdown_s",
        "countdown_delta_s",
        "baseline_earliest_unlock_utc_timestamp_s",
        "current_earliest_unlock_utc_timestamp_s",
        "current_earliest_unlock_utc",
        "baseline_eth_to_unlock_wei",
        "current_eth_to_unlock_wei",
        "eth_to_unlock_delta_wei",
        "current_locked_eth_wei",
        "current_callable_eth_wei",
        "current_projected_unlock_eth_wei",
        "current_breakeven_base_fee_gwei_x1000",
        "current_recommended_poll_interval_s",
        "validator_transition_count",
        "newly_exiting_validator_count",
        "newly_completed_withdrawal_count",
        "crossed_thresholds_s",
    }
)

_IMMINENT_CLUSTER_KEYS: Final[frozenset[str]] = frozenset(
    {
        "megapool",
        "node_address",
        "lifecycle_state",
        "earliest_unlock_utc_timestamp_s",
        "earliest_unlock_utc",
        "seconds_until_unlock",
        "max_withdrawable_epoch",
        "exiting_validator_count",
        "slashed_validator_count",
        "expected_unlock_eth_wei",
        "projected_unlock_eth_wei",
        "breakeven_base_fee_gwei_x1000",
        "current_alert_level",
        "recommended_poll_interval_s",
        "crossed_thresholds_s",
    }
)


# ---------------------------------------------------------------------------
# Authority, scalar, formatting, and pure-integer validation helpers
# ---------------------------------------------------------------------------


def _authority_flags() -> dict[str, bool]:
    return {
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
        for false_flag in (
            "execution_eligible",
            "release_permitted",
            "promotion_evaluated",
            "counts_toward_direct_5bps_gate",
        ):
            if false_flag in obj and obj[false_flag] is not False:
                return True
        for true_flag in ("shadow_only", "observation_only"):
            if true_flag in obj and obj[true_flag] is not True:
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
    return type(value) is str and _LOWER_ADDR_RE.fullmatch(value) is not None


def _is_lower_hash32(value: object) -> bool:
    return type(value) is str and _LOWER_HASH32_RE.fullmatch(value) is not None


def _is_lower_pubkey48(value: object) -> bool:
    return type(value) is str and _LOWER_PUBKEY48_RE.fullmatch(value) is not None


def _is_nonneg_dec_str(value: object) -> bool:
    return type(value) is str and _NONNEG_DEC_RE.fullmatch(value) is not None


def _is_signed_dec_str(value: object) -> bool:
    return type(value) is str and _SIGNED_DEC_RE.fullmatch(value) is not None


def _is_valid_redacted_https_url(value: object) -> bool:
    if type(value) is not str or not value or any(ch.isspace() for ch in value):
        return False
    parts = urlsplit(value)
    return (
        parts.scheme == "https"
        and bool(parts.hostname)
        and parts.username is None
        and parts.password is None
        and not parts.query
        and not parts.fragment
    )


def format_horizon_threshold_label(threshold_s: int) -> str:
    """Format a non-negative integer horizon threshold (seconds) into a canonical label."""
    if type(threshold_s) is not int or threshold_s < 0:
        raise ValueError(f"threshold_s must be a non-negative integer, got {threshold_s!r}")
    if threshold_s == 0:
        return "le_0s"
    if threshold_s >= 2 * SECONDS_24H and threshold_s % SECONDS_24H == 0:
        return f"le_{threshold_s // SECONDS_24H}d"
    if threshold_s % 3_600 == 0:
        return f"le_{threshold_s // 3_600}h"
    if threshold_s % 60 == 0:
        return f"le_{threshold_s // 60}m"
    return f"le_{threshold_s}s"


def _validate_horizon_thresholds(thresholds: Sequence[int]) -> list[int]:
    if isinstance(thresholds, str | bytes | bytearray) or not isinstance(thresholds, Sequence):
        raise ValueError("horizon_alert_thresholds_s must be a sequence of non-negative integers")
    if not (1 <= len(thresholds) <= MAX_HORIZON_THRESHOLDS):
        raise ValueError(
            f"horizon_alert_thresholds_s length must be in 1..{MAX_HORIZON_THRESHOLDS}"
        )
    out: list[int] = []
    for idx, raw in enumerate(thresholds):
        if type(raw) is not int or not (0 <= raw <= MAX_HORIZON_THRESHOLD_S):
            raise ValueError(
                f"horizon_alert_thresholds_s[{idx}] must be an int in 0..{MAX_HORIZON_THRESHOLD_S}"
            )
        if out and raw >= out[-1]:
            raise ValueError("horizon_alert_thresholds_s must be strictly descending")
        out.append(raw)
    return out


def compute_snapshot_pair_sha256(
    *,
    baseline_calendar_sha256: str,
    current_calendar_sha256: str,
    baseline_exit_unlocks_sha256: str,
    current_exit_unlocks_sha256: str,
    baseline_beacon_countdown_sha256: str,
    current_beacon_countdown_sha256: str,
    baseline_head_slot: int,
    current_head_slot: int,
    baseline_head_root: str,
    current_head_root: str,
) -> str:
    """Compute canonical SHA-256 binding both input calendar snapshots and their Beacon heads."""
    return sha256_hex(
        canonical_json(
            {
                "baseline_calendar_sha256": baseline_calendar_sha256,
                "current_calendar_sha256": current_calendar_sha256,
                "baseline_exit_unlocks_sha256": baseline_exit_unlocks_sha256,
                "current_exit_unlocks_sha256": current_exit_unlocks_sha256,
                "baseline_beacon_countdown_sha256": baseline_beacon_countdown_sha256,
                "current_beacon_countdown_sha256": current_beacon_countdown_sha256,
                "baseline_head_slot": baseline_head_slot,
                "current_head_slot": current_head_slot,
                "baseline_head_root": baseline_head_root,
                "current_head_root": current_head_root,
            }
        )
    )


def _effective_countdown_s(
    *,
    lifecycle_state: str | None,
    seconds_until_unlock: int | None,
) -> int | None:
    if lifecycle_state == STATE_EXECUTION_UNLOCKED_CALLABLE:
        return 0
    return seconds_until_unlock


def _compute_crossed_thresholds_for_row(
    *,
    diff_status: str,
    baseline_lifecycle_state: str | None,
    baseline_countdown_s: int | None,
    current_lifecycle_state: str | None,
    current_countdown_s: int | None,
    thresholds_s: Sequence[int],
) -> list[int]:
    if diff_status != DIFF_STATUS_RETAINED:
        return []
    base_eff = _effective_countdown_s(
        lifecycle_state=baseline_lifecycle_state,
        seconds_until_unlock=baseline_countdown_s,
    )
    curr_eff = _effective_countdown_s(
        lifecycle_state=current_lifecycle_state,
        seconds_until_unlock=current_countdown_s,
    )
    if base_eff is None or curr_eff is None:
        return []
    return [t for t in thresholds_s if base_eff > t >= curr_eff]


def _extract_snapshot_summary(calendar: Mapping[str, Any]) -> dict[str, Any]:
    prov = calendar["provenance"]
    summary = calendar["summary"]
    return {
        "report_sha256": str(calendar["report_sha256"]),
        "exit_unlocks_sha256": str(prov["exit_unlocks_sha256"]),
        "beacon_countdown_sha256": str(prov["beacon_countdown_sha256"]),
        "beacon_head_slot": int(prov["beacon_head_slot"]),
        "beacon_head_epoch": int(prov["beacon_head_epoch"]),
        "beacon_head_root": str(prov["beacon_head_root"]),
        "beacon_head_timestamp_s": int(prov["beacon_head_timestamp_s"]),
        "beacon_head_utc": str(prov["beacon_head_utc"]),
        "exit_unlocks_block_number": int(prov["exit_unlocks_block_number"]),
        "exit_unlocks_block_hash": str(prov["exit_unlocks_block_hash"]),
        "global_alert_level": str(summary["global_alert_level"]),
        "megapools_tracked": int(summary["megapools_tracked"]),
        "total_exiting_validators": int(summary["total_exiting_validators"]),
        "total_pending_protocol_share_eth_wei": str(
            summary["total_pending_protocol_share_eth_wei"]
        ),
        "total_locked_protocol_share_eth_wei": str(summary["total_locked_protocol_share_eth_wei"]),
        "total_callable_protocol_share_eth_wei": str(
            summary["total_callable_protocol_share_eth_wei"]
        ),
    }


def _build_horizon_crossings_from_diffs(
    *,
    megapool_diffs: Sequence[Mapping[str, Any]],
    thresholds_s: Sequence[int],
) -> list[dict[str, Any]]:
    crossings: list[dict[str, Any]] = []
    for row in megapool_diffs:
        crossed = _compute_crossed_thresholds_for_row(
            diff_status=str(row["diff_status"]),
            baseline_lifecycle_state=(
                None
                if row["baseline_lifecycle_state"] is None
                else str(row["baseline_lifecycle_state"])
            ),
            baseline_countdown_s=(
                None if row["baseline_countdown_s"] is None else int(row["baseline_countdown_s"])
            ),
            current_lifecycle_state=(
                None
                if row["current_lifecycle_state"] is None
                else str(row["current_lifecycle_state"])
            ),
            current_countdown_s=(
                None if row["current_countdown_s"] is None else int(row["current_countdown_s"])
            ),
            thresholds_s=thresholds_s,
        )
        if not crossed:
            continue
        base_eff = _effective_countdown_s(
            lifecycle_state=(
                None
                if row["baseline_lifecycle_state"] is None
                else str(row["baseline_lifecycle_state"])
            ),
            seconds_until_unlock=(
                None if row["baseline_countdown_s"] is None else int(row["baseline_countdown_s"])
            ),
        )
        curr_eff = _effective_countdown_s(
            lifecycle_state=(
                None
                if row["current_lifecycle_state"] is None
                else str(row["current_lifecycle_state"])
            ),
            seconds_until_unlock=(
                None if row["current_countdown_s"] is None else int(row["current_countdown_s"])
            ),
        )
        if base_eff is None or curr_eff is None:
            continue
        crossings.extend(
            {
                "megapool": str(row["megapool"]),
                "threshold_s": threshold_s,
                "threshold_label": format_horizon_threshold_label(threshold_s),
                "baseline_countdown_s": base_eff,
                "current_countdown_s": curr_eff,
                "current_lifecycle_state": str(row["current_lifecycle_state"]),
                "current_alert_level": str(row["current_alert_level"]),
                "expected_unlock_eth_wei": str(row["current_eth_to_unlock_wei"]),
                "triggers_unlocked_shadow": threshold_s == 0,
            }
            for threshold_s in crossed
        )
    crossings.sort(key=lambda item: (int(item["threshold_s"]), str(item["megapool"])))
    return crossings


def _build_imminent_clusters_from_diffs(
    *,
    megapool_diffs: Sequence[Mapping[str, Any]],
    current_head_timestamp_s: int,
    current_head_utc: str,
) -> list[dict[str, Any]]:
    clusters: list[dict[str, Any]] = []
    for row in megapool_diffs:
        if row["diff_status"] == DIFF_STATUS_REMOVED:
            continue
        lc = str(row["current_lifecycle_state"])
        if lc in (STATE_DISTRIBUTED_OR_DRAINED, STATE_UNKNOWN_FAR_FUTURE):
            continue
        if lc == STATE_EXECUTION_UNLOCKED_CALLABLE:
            unlock_ts = current_head_timestamp_s
            unlock_utc = current_head_utc
            secs_until = 0
            max_w_epoch: int | None = None
        else:
            raw_ts = row["current_earliest_unlock_utc_timestamp_s"]
            raw_utc = row["current_earliest_unlock_utc"]
            raw_secs = row["current_countdown_s"]
            if raw_ts is None or raw_utc is None or raw_secs is None:
                continue
            unlock_ts = int(raw_ts)
            unlock_utc = str(raw_utc)
            secs_until = int(raw_secs)
            max_w_epoch = (
                None
                if row["current_max_withdrawable_epoch"] is None
                else int(row["current_max_withdrawable_epoch"])
            )
        clusters.append(
            {
                "megapool": str(row["megapool"]),
                "node_address": row["node_address"],
                "lifecycle_state": lc,
                "earliest_unlock_utc_timestamp_s": unlock_ts,
                "earliest_unlock_utc": unlock_utc,
                "seconds_until_unlock": secs_until,
                "max_withdrawable_epoch": max_w_epoch,
                "exiting_validator_count": int(row["current_exiting_validator_count"]),
                "slashed_validator_count": int(row["current_slashed_validator_count"]),
                "expected_unlock_eth_wei": str(row["current_eth_to_unlock_wei"]),
                "projected_unlock_eth_wei": str(row["current_projected_unlock_eth_wei"]),
                "breakeven_base_fee_gwei_x1000": int(row["current_breakeven_base_fee_gwei_x1000"]),
                "current_alert_level": str(row["current_alert_level"]),
                "recommended_poll_interval_s": int(row["current_recommended_poll_interval_s"]),
                "crossed_thresholds_s": list(row["crossed_thresholds_s"]),
            }
        )
    clusters.sort(
        key=lambda item: (
            int(item["earliest_unlock_utc_timestamp_s"]),
            -int(str(item["expected_unlock_eth_wei"]), 10),
            str(item["megapool"]),
        )
    )
    return clusters


def determine_watcher_status_verdict(
    *,
    megapool_diffs: Sequence[Mapping[str, Any]],
    queue_diff: Mapping[str, Any],
    horizon_crossings: Sequence[Mapping[str, Any]],
) -> str:
    """Return the deterministic watcher status verdict using strict operational precedence.

    Precedence (highest to lowest):
    1. ``unlocked_shadow_trigger``: any current Megapool is ``execution_unlocked_callable`` or
       ``beacon_withdrawable_awaiting_final_proof``, or any horizon crossing reached ``<= 0s``.
    2. ``imminent_unlock_window``: any current Megapool is in ``imminent_window_lt_24h``
       (``0 < seconds_until_unlock <= 86_400``).
    3. ``queue_composition_changed``: Megapools or exiting validators were added/removed, or any
       retained Megapool changed ``exiting_validator_count``.
    4. ``validator_state_changed``: any existing validator changed Beacon status, slashing,
       readiness, or ``withdrawable_epoch``, or any Megapool changed lifecycle state or
       ``max_withdrawable_epoch``.
    5. ``horizon_crossed``: at least one Megapool crossed a configured countdown horizon threshold.
    6. ``steady_countdown``: monotonic countdown progression with no material transition.
    """
    current_rows = [row for row in megapool_diffs if row["diff_status"] != DIFF_STATUS_REMOVED]
    if any(
        row["current_lifecycle_state"]
        in (
            STATE_EXECUTION_UNLOCKED_CALLABLE,
            STATE_BEACON_WITHDRAWABLE_AWAITING_FINAL_PROOF,
        )
        for row in current_rows
    ) or any(bool(c["triggers_unlocked_shadow"]) for c in horizon_crossings):
        return VERDICT_UNLOCKED_SHADOW_TRIGGER

    if any(row["current_lifecycle_state"] == STATE_IMMINENT_WINDOW_LT_24H for row in current_rows):
        return VERDICT_IMMINENT_UNLOCK_WINDOW

    queue_changed = (
        bool(queue_diff["added_megapools"])
        or bool(queue_diff["removed_megapools"])
        or bool(queue_diff["newly_exiting_validators"])
        or bool(queue_diff["removed_validators"])
        or any(
            row["diff_status"] == DIFF_STATUS_RETAINED
            and int(row["exiting_validator_count_delta"]) != 0
            for row in megapool_diffs
        )
    )
    if queue_changed:
        return VERDICT_QUEUE_COMPOSITION_CHANGED

    validator_or_state_changed = (
        bool(queue_diff["validator_transitions"])
        or bool(queue_diff["newly_completed_withdrawals"])
        or bool(queue_diff["withdrawable_epoch_changes"])
        or any(
            bool(tr["lifecycle_state_changed"])
            for tr in queue_diff["megapool_lifecycle_transitions"]
        )
    )
    if validator_or_state_changed:
        return VERDICT_VALIDATOR_STATE_CHANGED

    if horizon_crossings:
        return VERDICT_HORIZON_CROSSED

    return VERDICT_STEADY_COUNTDOWN


def _compute_material_change_detected(
    *,
    queue_diff: Mapping[str, Any],
    horizon_crossings: Sequence[Mapping[str, Any]],
    global_alert_level_changed: bool,
    megapool_diffs: Sequence[Mapping[str, Any]],
) -> bool:
    return (
        bool(queue_diff["added_megapools"])
        or bool(queue_diff["removed_megapools"])
        or bool(queue_diff["newly_unlocked_megapools"])
        or bool(queue_diff["newly_beacon_withdrawable_megapools"])
        or bool(queue_diff["megapool_lifecycle_transitions"])
        or bool(queue_diff["withdrawable_epoch_changes"])
        or bool(queue_diff["newly_exiting_validators"])
        or bool(queue_diff["newly_completed_withdrawals"])
        or bool(queue_diff["removed_validators"])
        or bool(queue_diff["validator_transitions"])
        or bool(horizon_crossings)
        or global_alert_level_changed
        or any(
            row["diff_status"] == DIFF_STATUS_RETAINED
            and int(row["exiting_validator_count_delta"]) != 0
            for row in megapool_diffs
        )
    )


def _compute_next_check_cadence(
    *,
    megapool_diffs: Sequence[Mapping[str, Any]],
    current_head_timestamp_s: int,
) -> tuple[int, int, str]:
    active_polls = [
        int(row["current_recommended_poll_interval_s"])
        for row in megapool_diffs
        if row["diff_status"] != DIFF_STATUS_REMOVED
        and row["current_lifecycle_state"] != STATE_DISTRIBUTED_OR_DRAINED
    ]
    next_s = min(active_polls) if active_polls else POLL_INTERVAL_DRAINED_S
    next_ts = current_head_timestamp_s + next_s
    return next_s, next_ts, format_utc_timestamp(next_ts)


def _build_summary(
    *,
    watcher_status_verdict: str,
    material_change_detected: bool,
    baseline_snapshot: Mapping[str, Any],
    current_snapshot: Mapping[str, Any],
    queue_diff: Mapping[str, Any],
    horizon_crossings: Sequence[Mapping[str, Any]],
    imminent_unlock_clusters: Sequence[Mapping[str, Any]],
    next_recommended_check_seconds: int,
    next_recommended_check_utc: str,
) -> dict[str, Any]:
    base_alert = str(baseline_snapshot["global_alert_level"])
    curr_alert = str(current_snapshot["global_alert_level"])
    base_eth_wei = int(str(baseline_snapshot["total_pending_protocol_share_eth_wei"]), 10)
    curr_eth_wei = int(str(current_snapshot["total_pending_protocol_share_eth_wei"]), 10)
    newly_slashed_count = sum(
        1 for tr in queue_diff["validator_transitions"] if tr["newly_slashed"] is True
    )
    earliest = imminent_unlock_clusters[0] if imminent_unlock_clusters else None
    return {
        "watcher_status_verdict": watcher_status_verdict,
        "material_change_detected": material_change_detected,
        "baseline_global_alert_level": base_alert,
        "current_global_alert_level": curr_alert,
        "global_alert_level_changed": base_alert != curr_alert,
        "baseline_megapools_tracked": int(baseline_snapshot["megapools_tracked"]),
        "current_megapools_tracked": int(current_snapshot["megapools_tracked"]),
        "added_megapool_count": len(queue_diff["added_megapools"]),
        "removed_megapool_count": len(queue_diff["removed_megapools"]),
        "newly_unlocked_megapool_count": len(queue_diff["newly_unlocked_megapools"]),
        "newly_beacon_withdrawable_megapool_count": len(
            queue_diff["newly_beacon_withdrawable_megapools"]
        ),
        "megapool_lifecycle_transition_count": len(queue_diff["megapool_lifecycle_transitions"]),
        "newly_exiting_validator_count": len(queue_diff["newly_exiting_validators"]),
        "newly_completed_withdrawal_count": len(queue_diff["newly_completed_withdrawals"]),
        "removed_validator_count": len(queue_diff["removed_validators"]),
        "validator_transition_count": len(queue_diff["validator_transitions"]),
        "newly_slashed_validator_count": newly_slashed_count,
        "withdrawable_epoch_change_count": len(queue_diff["withdrawable_epoch_changes"]),
        "horizon_crossing_count": len(horizon_crossings),
        "imminent_unlock_cluster_count": len(imminent_unlock_clusters),
        "total_baseline_eth_to_unlock_wei": str(base_eth_wei),
        "total_current_eth_to_unlock_wei": str(curr_eth_wei),
        "total_eth_to_unlock_delta_wei": str(curr_eth_wei - base_eth_wei),
        "total_current_locked_eth_wei": str(
            current_snapshot["total_locked_protocol_share_eth_wei"]
        ),
        "total_current_callable_eth_wei": str(
            current_snapshot["total_callable_protocol_share_eth_wei"]
        ),
        "earliest_cluster_megapool": None if earliest is None else str(earliest["megapool"]),
        "earliest_cluster_unlock_utc_timestamp_s": (
            None if earliest is None else int(earliest["earliest_unlock_utc_timestamp_s"])
        ),
        "earliest_cluster_unlock_utc": (
            None if earliest is None else str(earliest["earliest_unlock_utc"])
        ),
        "earliest_cluster_countdown_s": (
            None if earliest is None else int(earliest["seconds_until_unlock"])
        ),
        "earliest_cluster_expected_unlock_eth_wei": (
            None if earliest is None else str(earliest["expected_unlock_eth_wei"])
        ),
        "next_recommended_check_seconds": next_recommended_check_seconds,
        "next_recommended_check_utc": next_recommended_check_utc,
    }


# ---------------------------------------------------------------------------
# Sealing & main watcher builder
# ---------------------------------------------------------------------------


def seal_saturn_unlock_watcher_report(body: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` over all fields except ``report_sha256``."""
    stripped = {k: v for k, v in body.items() if k != "report_sha256"}
    if _contains_float(stripped):
        raise ValueError("cannot seal unlock watcher report containing floats")
    digest = sha256_hex(canonical_json(stripped))
    return {**stripped, "report_sha256": digest}


def _validate_builder_params(
    *,
    horizon_alert_thresholds_s: Sequence[int],
    capture_mode: str,
    beacon_requests_used: int,
    beacon_url_redacted: str | None,
    baseline_calendar_file_sha256: str | None,
    current_calendar_file_sha256: str | None,
    observed_wall_elapsed_s: int | None,
) -> list[int]:
    thresholds = _validate_horizon_thresholds(horizon_alert_thresholds_s)
    if type(capture_mode) is not str or capture_mode not in CAPTURE_MODES:
        raise ValueError(f"capture_mode must be one of {sorted(CAPTURE_MODES)}")
    if not _is_nonneg_int(beacon_requests_used):
        raise ValueError("beacon_requests_used must be a non-negative integer")
    if capture_mode == CAPTURE_MODE_OFFLINE_DIFF:
        if beacon_requests_used != 0:
            raise ValueError("offline_diff mode requires beacon_requests_used == 0")
        if beacon_url_redacted is not None:
            raise ValueError("offline_diff mode requires beacon_url_redacted is None")
    else:
        if not (1 <= beacon_requests_used <= MAX_LIVE_BEACON_REQUESTS):
            raise ValueError(
                f"live_beacon_refresh mode requires beacon_requests_used in "
                f"1..{MAX_LIVE_BEACON_REQUESTS}"
            )
        if not _is_valid_redacted_https_url(beacon_url_redacted):
            raise ValueError(
                "live_beacon_refresh mode requires a valid redacted HTTPS beacon_url_redacted"
            )
    if not _is_opt_sha256(baseline_calendar_file_sha256):
        raise ValueError("baseline_calendar_file_sha256 must be None or a 64-hex sha256")
    if not _is_opt_sha256(current_calendar_file_sha256):
        raise ValueError("current_calendar_file_sha256 must be None or a 64-hex sha256")
    if observed_wall_elapsed_s is not None and not _is_nonneg_int(observed_wall_elapsed_s):
        raise ValueError("observed_wall_elapsed_s must be None or a non-negative integer")
    return thresholds


def build_saturn_unlock_watcher_report(
    baseline_calendar: Mapping[str, Any],
    current_calendar: Mapping[str, Any],
    *,
    horizon_alert_thresholds_s: Sequence[int] = DEFAULT_HORIZON_ALERT_THRESHOLDS_S,
    capture_mode: str = CAPTURE_MODE_OFFLINE_DIFF,
    beacon_requests_used: int = 0,
    beacon_url_redacted: str | None = None,
    baseline_calendar_file_sha256: str | None = None,
    current_calendar_file_sha256: str | None = None,
    observed_wall_elapsed_s: int | None = None,
) -> dict[str, Any]:
    """Build and fail-closed self-verify an ``oasis.reth-saturn-unlock-watcher.v1`` report."""
    thresholds = _validate_builder_params(
        horizon_alert_thresholds_s=horizon_alert_thresholds_s,
        capture_mode=capture_mode,
        beacon_requests_used=beacon_requests_used,
        beacon_url_redacted=beacon_url_redacted,
        baseline_calendar_file_sha256=baseline_calendar_file_sha256,
        current_calendar_file_sha256=current_calendar_file_sha256,
        observed_wall_elapsed_s=observed_wall_elapsed_s,
    )

    if not verify_saturn_unlock_calendar_report(baseline_calendar):
        raise ValueError(f"baseline_calendar failed fail-closed {CALENDAR_SCHEMA} verification")
    if not verify_saturn_unlock_calendar_report(current_calendar):
        raise ValueError(f"current_calendar failed fail-closed {CALENDAR_SCHEMA} verification")

    base_prov = baseline_calendar["provenance"]
    curr_prov = current_calendar["provenance"]

    if int(base_prov["chain_id"]) != CHAIN_ID or int(curr_prov["chain_id"]) != CHAIN_ID:
        raise ValueError("chain_id mismatch: both calendars must be Ethereum Mainnet (chain_id=1)")
    if (
        int(base_prov["beacon_genesis_time"]) != MAINNET_GENESIS_TIME
        or int(curr_prov["beacon_genesis_time"]) != MAINNET_GENESIS_TIME
        or str(base_prov["beacon_genesis_validators_root"]) != MAINNET_GENESIS_VALIDATORS_ROOT
        or str(curr_prov["beacon_genesis_validators_root"]) != MAINNET_GENESIS_VALIDATORS_ROOT
    ):
        raise ValueError("Beacon genesis mismatch between baseline and current calendars")

    base_slot = int(base_prov["beacon_head_slot"])
    curr_slot = int(curr_prov["beacon_head_slot"])
    base_epoch = int(base_prov["beacon_head_epoch"])
    curr_epoch = int(curr_prov["beacon_head_epoch"])
    base_root = str(base_prov["beacon_head_root"])
    curr_root = str(curr_prov["beacon_head_root"])
    base_ts = int(base_prov["beacon_head_timestamp_s"])
    curr_ts = int(curr_prov["beacon_head_timestamp_s"])
    base_blk = int(base_prov["exit_unlocks_block_number"])
    curr_blk = int(curr_prov["exit_unlocks_block_number"])
    base_blk_hash = str(base_prov["exit_unlocks_block_hash"])
    curr_blk_hash = str(curr_prov["exit_unlocks_block_hash"])

    if curr_slot < base_slot:
        raise ValueError(
            f"non-monotonic Beacon head_slot rollback: current {curr_slot} < baseline {base_slot}"
        )
    if curr_ts < base_ts:
        raise ValueError(
            f"non-monotonic Beacon head_timestamp_s rollback: current {curr_ts} < "
            f"baseline {base_ts}"
        )
    if curr_slot == base_slot and curr_root != base_root:
        raise ValueError(
            f"conflicting Beacon head_root at identical slot {curr_slot}: "
            f"{base_root} != {curr_root}"
        )
    if curr_blk < base_blk:
        raise ValueError(
            f"non-monotonic execution block rollback: current {curr_blk} < baseline {base_blk}"
        )
    if curr_blk == base_blk and curr_blk_hash != base_blk_hash:
        raise ValueError(
            f"conflicting execution block_hash at identical block {curr_blk}: "
            f"{base_blk_hash} != {curr_blk_hash}"
        )

    current_links_baseline = (
        curr_prov["previous_calendar_sha256"] == baseline_calendar["report_sha256"]
    )
    if current_links_baseline and not verify_saturn_unlock_calendar_transition(
        baseline_calendar, current_calendar
    ):
        raise ValueError(
            "current_calendar declares previous_calendar_sha256 == baseline_calendar.report_sha256 "
            "but failed fail-closed calendar transition parity verification"
        )

    head_slot_delta = curr_slot - base_slot
    head_epoch_delta = curr_epoch - base_epoch
    expected_slot_seconds = head_slot_delta * SECONDS_PER_SLOT
    if observed_wall_elapsed_s is None:
        elapsed_wall_seconds = curr_ts - base_ts
        wall_clock_source = WALL_CLOCK_SOURCE_BEACON_HEAD
    else:
        elapsed_wall_seconds = observed_wall_elapsed_s
        wall_clock_source = WALL_CLOCK_SOURCE_CALLER_OBSERVED
    slot_clock_drift_s = elapsed_wall_seconds - expected_slot_seconds

    beacon_delta: dict[str, Any] = {
        "baseline_head_slot": base_slot,
        "current_head_slot": curr_slot,
        "head_slot_delta": head_slot_delta,
        "baseline_head_epoch": base_epoch,
        "current_head_epoch": curr_epoch,
        "head_epoch_delta": head_epoch_delta,
        "baseline_head_timestamp_s": base_ts,
        "current_head_timestamp_s": curr_ts,
        "baseline_head_utc": format_utc_timestamp(base_ts),
        "current_head_utc": format_utc_timestamp(curr_ts),
        "elapsed_wall_seconds": elapsed_wall_seconds,
        "expected_slot_seconds": expected_slot_seconds,
        "slot_clock_drift_s": slot_clock_drift_s,
        "wall_clock_source": wall_clock_source,
        "baseline_execution_block_number": base_blk,
        "current_execution_block_number": curr_blk,
        "execution_block_delta": curr_blk - base_blk,
    }

    base_by_addr: dict[str, Mapping[str, Any]] = {
        str(m["address"]): m for m in baseline_calendar["megapools"]
    }
    curr_by_addr: dict[str, Mapping[str, Any]] = {
        str(m["address"]): m for m in current_calendar["megapools"]
    }
    all_addrs = sorted(set(base_by_addr) | set(curr_by_addr))

    added_megapools: list[str] = []
    removed_megapools: list[str] = []
    newly_unlocked_megapools: list[str] = []
    newly_beacon_withdrawable_megapools: list[str] = []
    megapool_lifecycle_transitions: list[dict[str, Any]] = []
    withdrawable_epoch_changes: list[dict[str, Any]] = []
    newly_exiting_validators: list[dict[str, Any]] = []
    newly_completed_withdrawals: list[dict[str, Any]] = []
    removed_validators: list[dict[str, Any]] = []
    validator_transitions: list[dict[str, Any]] = []
    megapool_diffs: list[dict[str, Any]] = []

    for addr in all_addrs:
        base_m = base_by_addr.get(addr)
        curr_m = curr_by_addr.get(addr)
        mp_val_transitions = 0
        mp_new_exiting = 0
        mp_completed_withdrawals = 0

        if base_m is None and curr_m is not None:
            diff_status = DIFF_STATUS_ADDED
            added_megapools.append(addr)
            for v in curr_m["tracked_validator_states"]:
                newly_exiting_validators.append(
                    {
                        "megapool": addr,
                        "validator_id": int(v["validator_id"]),
                        "pubkey_hex": str(v["pubkey_hex"]),
                        "beacon_index": int(v["beacon_index"]),
                        "status": str(v["status"]),
                        "slashed": bool(v["slashed"]),
                        "withdrawable_epoch": str(v["withdrawable_epoch"]),
                        "ready_for_final_balance": bool(v["ready_for_final_balance"]),
                    }
                )
                mp_new_exiting += 1
        elif base_m is not None and curr_m is None:
            diff_status = DIFF_STATUS_REMOVED
            removed_megapools.append(addr)
            removed_validators.extend(
                {
                    "megapool": addr,
                    "validator_id": int(v["validator_id"]),
                    "pubkey_hex": str(v["pubkey_hex"]),
                    "beacon_index": int(v["beacon_index"]),
                    "baseline_status": str(v["status"]),
                    "withdrawable_epoch": str(v["withdrawable_epoch"]),
                    "removal_reason": REMOVAL_REASON_MEGAPOOL_REMOVED,
                }
                for v in base_m["tracked_validator_states"]
            )
        elif base_m is not None and curr_m is not None:
            diff_status = DIFF_STATUS_RETAINED
            base_lc = str(base_m["lifecycle_state"])
            curr_lc = str(curr_m["lifecycle_state"])
            base_al = str(base_m["alert_level"])
            curr_al = str(curr_m["alert_level"])
            if base_lc != curr_lc or base_al != curr_al:
                megapool_lifecycle_transitions.append(
                    {
                        "megapool": addr,
                        "baseline_lifecycle_state": base_lc,
                        "current_lifecycle_state": curr_lc,
                        "lifecycle_state_changed": base_lc != curr_lc,
                        "baseline_alert_level": base_al,
                        "current_alert_level": curr_al,
                        "alert_level_changed": base_al != curr_al,
                    }
                )
            if base_lc in LOCKED_LIFECYCLE_STATES and curr_lc in UNLOCKED_LIFECYCLE_STATES:
                newly_unlocked_megapools.append(addr)
            if (
                base_lc != STATE_BEACON_WITHDRAWABLE_AWAITING_FINAL_PROOF
                and curr_lc == STATE_BEACON_WITHDRAWABLE_AWAITING_FINAL_PROOF
            ):
                newly_beacon_withdrawable_megapools.append(addr)

            base_exiting = int(base_m["exiting_validator_count"])
            curr_exiting = int(curr_m["exiting_validator_count"])
            if base_exiting > 0 and curr_exiting > 0:
                base_mw = base_m["max_withdrawable_epoch"]
                curr_mw = curr_m["max_withdrawable_epoch"]
                if base_mw != curr_mw:
                    ep_delta = (
                        None if base_mw is None or curr_mw is None else int(curr_mw) - int(base_mw)
                    )
                    withdrawable_epoch_changes.append(
                        {
                            "megapool": addr,
                            "baseline_max_withdrawable_epoch": base_mw,
                            "current_max_withdrawable_epoch": curr_mw,
                            "epoch_delta": ep_delta,
                        }
                    )

            base_vals: dict[str, Mapping[str, Any]] = {
                str(v["pubkey_hex"]): v for v in base_m["tracked_validator_states"]
            }
            curr_vals: dict[str, Mapping[str, Any]] = {
                str(v["pubkey_hex"]): v for v in curr_m["tracked_validator_states"]
            }
            for pk, cv in sorted(
                curr_vals.items(), key=lambda pair: (int(pair[1]["validator_id"]), pair[0])
            ):
                bv = base_vals.get(pk)
                if bv is None:
                    newly_exiting_validators.append(
                        {
                            "megapool": addr,
                            "validator_id": int(cv["validator_id"]),
                            "pubkey_hex": pk,
                            "beacon_index": int(cv["beacon_index"]),
                            "status": str(cv["status"]),
                            "slashed": bool(cv["slashed"]),
                            "withdrawable_epoch": str(cv["withdrawable_epoch"]),
                            "ready_for_final_balance": bool(cv["ready_for_final_balance"]),
                        }
                    )
                    mp_new_exiting += 1
                    continue

                b_status = str(bv["status"])
                c_status = str(cv["status"])
                b_slashed = bool(bv["slashed"])
                c_slashed = bool(cv["slashed"])
                b_ready = bool(bv["ready_for_final_balance"])
                c_ready = bool(cv["ready_for_final_balance"])
                b_wep_s = str(bv["withdrawable_epoch"])
                c_wep_s = str(cv["withdrawable_epoch"])
                b_wep = int(b_wep_s, 10)
                c_wep = int(c_wep_s, 10)

                status_changed = b_status != c_status
                slashed_changed = b_slashed != c_slashed
                ready_changed = b_ready != c_ready
                wep_changed = b_wep != c_wep
                wep_delta = (
                    None
                    if (b_wep == FAR_FUTURE_EPOCH or c_wep == FAR_FUTURE_EPOCH)
                    else (c_wep - b_wep)
                )

                if status_changed or slashed_changed or ready_changed or wep_changed:
                    validator_transitions.append(
                        {
                            "megapool": addr,
                            "validator_id": int(cv["validator_id"]),
                            "pubkey_hex": pk,
                            "beacon_index": int(cv["beacon_index"]),
                            "baseline_status": b_status,
                            "current_status": c_status,
                            "status_changed": status_changed,
                            "baseline_slashed": b_slashed,
                            "current_slashed": c_slashed,
                            "newly_slashed": (not b_slashed) and c_slashed,
                            "baseline_ready_for_final_balance": b_ready,
                            "current_ready_for_final_balance": c_ready,
                            "newly_ready_for_final_balance": (not b_ready) and c_ready,
                            "baseline_withdrawable_epoch": b_wep_s,
                            "current_withdrawable_epoch": c_wep_s,
                            "withdrawable_epoch_changed": wep_changed,
                            "withdrawable_epoch_delta": wep_delta,
                        }
                    )
                    mp_val_transitions += 1

                if b_status != "withdrawal_done" and c_status == "withdrawal_done":
                    newly_completed_withdrawals.append(
                        {
                            "megapool": addr,
                            "validator_id": int(cv["validator_id"]),
                            "pubkey_hex": pk,
                            "beacon_index": int(cv["beacon_index"]),
                            "completion_kind": COMPLETION_KIND_BEACON_WITHDRAWAL_DONE,
                            "baseline_status": b_status,
                            "current_status": c_status,
                            "withdrawable_epoch": c_wep_s,
                        }
                    )
                    mp_completed_withdrawals += 1

            for pk, bv in sorted(
                base_vals.items(), key=lambda pair: (int(pair[1]["validator_id"]), pair[0])
            ):
                if pk in curr_vals:
                    continue
                if curr_exiting < base_exiting:
                    removal_reason = REMOVAL_REASON_EXECUTION_EXIT_CLEARED
                    newly_completed_withdrawals.append(
                        {
                            "megapool": addr,
                            "validator_id": int(bv["validator_id"]),
                            "pubkey_hex": pk,
                            "beacon_index": int(bv["beacon_index"]),
                            "completion_kind": COMPLETION_KIND_EXECUTION_EXIT_CLEARED,
                            "baseline_status": str(bv["status"]),
                            "current_status": None,
                            "withdrawable_epoch": str(bv["withdrawable_epoch"]),
                        }
                    )
                    mp_completed_withdrawals += 1
                else:
                    removal_reason = REMOVAL_REASON_UNTRACKED_OR_UNRESOLVED
                removed_validators.append(
                    {
                        "megapool": addr,
                        "validator_id": int(bv["validator_id"]),
                        "pubkey_hex": pk,
                        "beacon_index": int(bv["beacon_index"]),
                        "baseline_status": str(bv["status"]),
                        "withdrawable_epoch": str(bv["withdrawable_epoch"]),
                        "removal_reason": removal_reason,
                    }
                )
        else:
            continue

        node_addr = (
            curr_m["node_address"]
            if (curr_m is not None and curr_m["node_address"] is not None)
            else (None if base_m is None else base_m["node_address"])
        )
        base_lc_opt = None if base_m is None else str(base_m["lifecycle_state"])
        curr_lc_opt = None if curr_m is None else str(curr_m["lifecycle_state"])
        base_al_opt = None if base_m is None else str(base_m["alert_level"])
        curr_al_opt = None if curr_m is None else str(curr_m["alert_level"])
        base_ex_opt = None if base_m is None else int(base_m["exiting_validator_count"])
        curr_ex_opt = None if curr_m is None else int(curr_m["exiting_validator_count"])
        base_sl_opt = None if base_m is None else int(base_m["slashed_validator_count"])
        curr_sl_opt = None if curr_m is None else int(curr_m["slashed_validator_count"])
        base_mw_opt = (
            None
            if (base_m is None or base_m["max_withdrawable_epoch"] is None)
            else int(base_m["max_withdrawable_epoch"])
        )
        curr_mw_opt = (
            None
            if (curr_m is None or curr_m["max_withdrawable_epoch"] is None)
            else int(curr_m["max_withdrawable_epoch"])
        )
        base_cd_opt = (
            None
            if (base_m is None or base_m["seconds_until_unlock"] is None)
            else int(base_m["seconds_until_unlock"])
        )
        curr_cd_opt = (
            None
            if (curr_m is None or curr_m["seconds_until_unlock"] is None)
            else int(curr_m["seconds_until_unlock"])
        )
        base_ts_opt = (
            None
            if (base_m is None or base_m["earliest_unlock_timestamp_s"] is None)
            else int(base_m["earliest_unlock_timestamp_s"])
        )
        curr_ts_opt = (
            None
            if (curr_m is None or curr_m["earliest_unlock_timestamp_s"] is None)
            else int(curr_m["earliest_unlock_timestamp_s"])
        )
        curr_utc_opt = (
            None
            if (curr_m is None or curr_m["earliest_unlock_utc"] is None)
            else str(curr_m["earliest_unlock_utc"])
        )
        base_eth_wei = (
            0 if base_m is None else int(str(base_m["pending_protocol_share_eth_wei"]), 10)
        )
        curr_eth_wei = (
            0 if curr_m is None else int(str(curr_m["pending_protocol_share_eth_wei"]), 10)
        )
        curr_locked_wei = (
            0 if curr_m is None else int(str(curr_m["current_locked_protocol_share_eth_wei"]), 10)
        )
        curr_callable_wei = (
            0 if curr_m is None else int(str(curr_m["current_callable_protocol_share_eth_wei"]), 10)
        )
        curr_proj_wei = (
            0 if curr_m is None else int(str(curr_m["projected_protocol_share_at_unlock_wei"]), 10)
        )
        curr_be_opt = (
            None if curr_m is None else int(curr_m["current_breakeven_base_fee_gwei_x1000"])
        )
        curr_poll_opt = None if curr_m is None else int(curr_m["recommended_poll_interval_s"])

        mp_wep_changed = (
            diff_status == DIFF_STATUS_RETAINED
            and (base_ex_opt is not None and base_ex_opt > 0)
            and (curr_ex_opt is not None and curr_ex_opt > 0)
            and base_mw_opt != curr_mw_opt
        )
        mp_wep_delta = (
            None if (base_mw_opt is None or curr_mw_opt is None) else (curr_mw_opt - base_mw_opt)
        )
        cd_delta = (
            None if (base_cd_opt is None or curr_cd_opt is None) else (curr_cd_opt - base_cd_opt)
        )
        crossed = _compute_crossed_thresholds_for_row(
            diff_status=diff_status,
            baseline_lifecycle_state=base_lc_opt,
            baseline_countdown_s=base_cd_opt,
            current_lifecycle_state=curr_lc_opt,
            current_countdown_s=curr_cd_opt,
            thresholds_s=thresholds,
        )

        megapool_diffs.append(
            {
                "megapool": addr,
                "node_address": node_addr,
                "diff_status": diff_status,
                "baseline_lifecycle_state": base_lc_opt,
                "current_lifecycle_state": curr_lc_opt,
                "lifecycle_state_changed": (
                    diff_status == DIFF_STATUS_RETAINED and base_lc_opt != curr_lc_opt
                ),
                "baseline_alert_level": base_al_opt,
                "current_alert_level": curr_al_opt,
                "baseline_exiting_validator_count": base_ex_opt,
                "current_exiting_validator_count": curr_ex_opt,
                "exiting_validator_count_delta": (curr_ex_opt or 0) - (base_ex_opt or 0),
                "baseline_slashed_validator_count": base_sl_opt,
                "current_slashed_validator_count": curr_sl_opt,
                "baseline_max_withdrawable_epoch": base_mw_opt,
                "current_max_withdrawable_epoch": curr_mw_opt,
                "withdrawable_epoch_changed": mp_wep_changed,
                "withdrawable_epoch_delta": mp_wep_delta,
                "baseline_countdown_s": base_cd_opt,
                "current_countdown_s": curr_cd_opt,
                "countdown_delta_s": cd_delta,
                "baseline_earliest_unlock_utc_timestamp_s": base_ts_opt,
                "current_earliest_unlock_utc_timestamp_s": curr_ts_opt,
                "current_earliest_unlock_utc": curr_utc_opt,
                "baseline_eth_to_unlock_wei": str(base_eth_wei),
                "current_eth_to_unlock_wei": str(curr_eth_wei),
                "eth_to_unlock_delta_wei": str(curr_eth_wei - base_eth_wei),
                "current_locked_eth_wei": str(curr_locked_wei),
                "current_callable_eth_wei": str(curr_callable_wei),
                "current_projected_unlock_eth_wei": str(curr_proj_wei),
                "current_breakeven_base_fee_gwei_x1000": curr_be_opt,
                "current_recommended_poll_interval_s": curr_poll_opt,
                "validator_transition_count": mp_val_transitions,
                "newly_exiting_validator_count": mp_new_exiting,
                "newly_completed_withdrawal_count": mp_completed_withdrawals,
                "crossed_thresholds_s": crossed,
            }
        )

    newly_exiting_validators.sort(
        key=lambda e: (str(e["megapool"]), int(e["validator_id"]), str(e["pubkey_hex"]))
    )
    newly_completed_withdrawals.sort(
        key=lambda e: (str(e["megapool"]), int(e["validator_id"]), str(e["pubkey_hex"]))
    )
    removed_validators.sort(
        key=lambda e: (str(e["megapool"]), int(e["validator_id"]), str(e["pubkey_hex"]))
    )
    validator_transitions.sort(
        key=lambda e: (str(e["megapool"]), int(e["validator_id"]), str(e["pubkey_hex"]))
    )

    queue_diff: dict[str, Any] = {
        "added_megapools": added_megapools,
        "removed_megapools": removed_megapools,
        "newly_unlocked_megapools": newly_unlocked_megapools,
        "newly_beacon_withdrawable_megapools": newly_beacon_withdrawable_megapools,
        "megapool_lifecycle_transitions": megapool_lifecycle_transitions,
        "withdrawable_epoch_changes": withdrawable_epoch_changes,
        "newly_exiting_validators": newly_exiting_validators,
        "newly_completed_withdrawals": newly_completed_withdrawals,
        "removed_validators": removed_validators,
        "validator_transitions": validator_transitions,
    }

    horizon_crossings = _build_horizon_crossings_from_diffs(
        megapool_diffs=megapool_diffs,
        thresholds_s=thresholds,
    )
    imminent_unlock_clusters = _build_imminent_clusters_from_diffs(
        megapool_diffs=megapool_diffs,
        current_head_timestamp_s=curr_ts,
        current_head_utc=format_utc_timestamp(curr_ts),
    )

    baseline_snapshot = _extract_snapshot_summary(baseline_calendar)
    current_snapshot = _extract_snapshot_summary(current_calendar)
    global_alert_changed = (
        baseline_snapshot["global_alert_level"] != current_snapshot["global_alert_level"]
    )

    verdict = determine_watcher_status_verdict(
        megapool_diffs=megapool_diffs,
        queue_diff=queue_diff,
        horizon_crossings=horizon_crossings,
    )
    material_change_detected = _compute_material_change_detected(
        queue_diff=queue_diff,
        horizon_crossings=horizon_crossings,
        global_alert_level_changed=global_alert_changed,
        megapool_diffs=megapool_diffs,
    )
    next_check_s, next_check_ts, next_check_utc = _compute_next_check_cadence(
        megapool_diffs=megapool_diffs,
        current_head_timestamp_s=curr_ts,
    )

    summary = _build_summary(
        watcher_status_verdict=verdict,
        material_change_detected=material_change_detected,
        baseline_snapshot=baseline_snapshot,
        current_snapshot=current_snapshot,
        queue_diff=queue_diff,
        horizon_crossings=horizon_crossings,
        imminent_unlock_clusters=imminent_unlock_clusters,
        next_recommended_check_seconds=next_check_s,
        next_recommended_check_utc=next_check_utc,
    )

    snapshot_pair_sha256 = compute_snapshot_pair_sha256(
        baseline_calendar_sha256=baseline_snapshot["report_sha256"],
        current_calendar_sha256=current_snapshot["report_sha256"],
        baseline_exit_unlocks_sha256=baseline_snapshot["exit_unlocks_sha256"],
        current_exit_unlocks_sha256=current_snapshot["exit_unlocks_sha256"],
        baseline_beacon_countdown_sha256=baseline_snapshot["beacon_countdown_sha256"],
        current_beacon_countdown_sha256=current_snapshot["beacon_countdown_sha256"],
        baseline_head_slot=base_slot,
        current_head_slot=curr_slot,
        baseline_head_root=base_root,
        current_head_root=curr_root,
    )

    provenance: dict[str, Any] = {
        "chain_id": CHAIN_ID,
        "rpc_cost_usd_micros": 0,
        "capture_mode": capture_mode,
        "beacon_requests_used": beacon_requests_used,
        "beacon_url_redacted": beacon_url_redacted,
        "slots_per_epoch": SLOTS_PER_EPOCH,
        "seconds_per_slot": SECONDS_PER_SLOT,
        "genesis_time": MAINNET_GENESIS_TIME,
        "genesis_validators_root": MAINNET_GENESIS_VALIDATORS_ROOT,
        "baseline_calendar_schema": CALENDAR_SCHEMA,
        "baseline_calendar_sha256": baseline_snapshot["report_sha256"],
        "baseline_calendar_file_sha256": baseline_calendar_file_sha256,
        "baseline_exit_unlocks_sha256": baseline_snapshot["exit_unlocks_sha256"],
        "baseline_beacon_countdown_sha256": baseline_snapshot["beacon_countdown_sha256"],
        "current_calendar_schema": CALENDAR_SCHEMA,
        "current_calendar_sha256": current_snapshot["report_sha256"],
        "current_calendar_file_sha256": current_calendar_file_sha256,
        "current_exit_unlocks_sha256": current_snapshot["exit_unlocks_sha256"],
        "current_beacon_countdown_sha256": current_snapshot["beacon_countdown_sha256"],
        "current_calendar_links_baseline": current_links_baseline,
        "snapshot_pair_sha256": snapshot_pair_sha256,
    }

    parameters: dict[str, Any] = {
        "horizon_alert_thresholds_s": thresholds,
        "imminent_window_threshold_s": SECONDS_24H,
        "slots_per_epoch": SLOTS_PER_EPOCH,
        "seconds_per_slot": SECONDS_PER_SLOT,
        "max_live_beacon_requests": MAX_LIVE_BEACON_REQUESTS,
    }

    report = seal_saturn_unlock_watcher_report(
        {
            "schema": WATCHER_SCHEMA,
            "disclaimer": DISCLAIMER,
            "provenance": provenance,
            "calendar_snapshots": {
                "baseline": baseline_snapshot,
                "current": current_snapshot,
            },
            "parameters": parameters,
            "beacon_delta": beacon_delta,
            "watcher_status_verdict": verdict,
            "material_change_detected": material_change_detected,
            "next_recommended_check_seconds": next_check_s,
            "next_recommended_check_timestamp_s": next_check_ts,
            "next_recommended_check_utc": next_check_utc,
            "summary": summary,
            "queue_diff": queue_diff,
            "horizon_crossings": horizon_crossings,
            "megapool_diffs": megapool_diffs,
            "imminent_unlock_clusters": imminent_unlock_clusters,
            "rpc_cost_usd_micros": 0,
            **_authority_flags(),
        }
    )
    if not verify_saturn_unlock_watcher_report(report):
        raise RuntimeError(
            "internal self-verification failed on freshly built Saturn unlock watcher report"
        )
    return report


# ---------------------------------------------------------------------------
# Fail-closed verifier for oasis.reth-saturn-unlock-watcher.v1
# ---------------------------------------------------------------------------


def _verify_snapshot_summary(snap: object) -> bool:
    if not isinstance(snap, Mapping) or set(snap) != _SNAPSHOT_SUMMARY_KEYS:
        return False
    slot = snap["beacon_head_slot"]
    epoch = snap["beacon_head_epoch"]
    ts = snap["beacon_head_timestamp_s"]
    blk = snap["exit_unlocks_block_number"]
    mp_cnt = snap["megapools_tracked"]
    ex_cnt = snap["total_exiting_validators"]
    if (
        not _is_sha256(snap["report_sha256"])
        or not _is_sha256(snap["exit_unlocks_sha256"])
        or not _is_sha256(snap["beacon_countdown_sha256"])
        or not _is_nonneg_int(slot)
        or slot > MAX_FINITE_EPOCH * SLOTS_PER_EPOCH
        or not _is_nonneg_int(epoch)
        or epoch != slot // SLOTS_PER_EPOCH
        or not _is_lower_hash32(snap["beacon_head_root"])
        or snap["beacon_head_root"] == ZERO_HASH32
        or not _is_pos_int(ts)
        or ts != MAINNET_GENESIS_TIME + slot * SECONDS_PER_SLOT
        or snap["beacon_head_utc"] != format_utc_timestamp(ts)
        or not _is_nonneg_int(blk)
        or not _is_lower_hash32(snap["exit_unlocks_block_hash"])
        or snap["exit_unlocks_block_hash"] == ZERO_HASH32
        or type(snap["global_alert_level"]) is not str
        or snap["global_alert_level"] not in ALERT_LEVEL_SET
        or not _is_nonneg_int(mp_cnt)
        or mp_cnt > MAX_TRACKED_MEGAPOOLS
        or not _is_nonneg_int(ex_cnt)
        or not _is_nonneg_dec_str(snap["total_pending_protocol_share_eth_wei"])
        or not _is_nonneg_dec_str(snap["total_locked_protocol_share_eth_wei"])
        or not _is_nonneg_dec_str(snap["total_callable_protocol_share_eth_wei"])
    ):
        return False
    pending = int(snap["total_pending_protocol_share_eth_wei"], 10)
    locked = int(snap["total_locked_protocol_share_eth_wei"], 10)
    callable_wei = int(snap["total_callable_protocol_share_eth_wei"], 10)
    return locked + callable_wei == pending


def _verify_provenance_and_snapshots(
    prov: object,
    snapshots: object,
) -> tuple[Mapping[str, Any], Mapping[str, Any]] | None:
    if not isinstance(prov, Mapping) or set(prov) != _PROVENANCE_KEYS:
        return None
    if not isinstance(snapshots, Mapping) or set(snapshots) != _CALENDAR_SNAPSHOTS_KEYS:
        return None
    base_snap = snapshots["baseline"]
    curr_snap = snapshots["current"]
    if not _verify_snapshot_summary(base_snap) or not _verify_snapshot_summary(curr_snap):
        return None

    mode = prov["capture_mode"]
    req_used = prov["beacon_requests_used"]
    url_redacted = prov["beacon_url_redacted"]
    if (
        type(prov["chain_id"]) is not int
        or prov["chain_id"] != CHAIN_ID
        or type(prov["rpc_cost_usd_micros"]) is not int
        or prov["rpc_cost_usd_micros"] != 0
        or type(mode) is not str
        or mode not in CAPTURE_MODES
        or not _is_nonneg_int(req_used)
        or type(prov["slots_per_epoch"]) is not int
        or prov["slots_per_epoch"] != SLOTS_PER_EPOCH
        or type(prov["seconds_per_slot"]) is not int
        or prov["seconds_per_slot"] != SECONDS_PER_SLOT
        or type(prov["genesis_time"]) is not int
        or prov["genesis_time"] != MAINNET_GENESIS_TIME
        or prov["genesis_validators_root"] != MAINNET_GENESIS_VALIDATORS_ROOT
        or prov["baseline_calendar_schema"] != CALENDAR_SCHEMA
        or prov["current_calendar_schema"] != CALENDAR_SCHEMA
        or prov["baseline_calendar_sha256"] != base_snap["report_sha256"]
        or prov["current_calendar_sha256"] != curr_snap["report_sha256"]
        or prov["baseline_exit_unlocks_sha256"] != base_snap["exit_unlocks_sha256"]
        or prov["current_exit_unlocks_sha256"] != curr_snap["exit_unlocks_sha256"]
        or prov["baseline_beacon_countdown_sha256"] != base_snap["beacon_countdown_sha256"]
        or prov["current_beacon_countdown_sha256"] != curr_snap["beacon_countdown_sha256"]
        or not _is_opt_sha256(prov["baseline_calendar_file_sha256"])
        or not _is_opt_sha256(prov["current_calendar_file_sha256"])
        or type(prov["current_calendar_links_baseline"]) is not bool
        or not _is_sha256(prov["snapshot_pair_sha256"])
    ):
        return None

    if mode == CAPTURE_MODE_OFFLINE_DIFF:
        if req_used != 0 or url_redacted is not None:
            return None
    elif not (1 <= req_used <= MAX_LIVE_BEACON_REQUESTS) or not _is_valid_redacted_https_url(
        url_redacted
    ):
        return None

    exp_pair_sha = compute_snapshot_pair_sha256(
        baseline_calendar_sha256=str(base_snap["report_sha256"]),
        current_calendar_sha256=str(curr_snap["report_sha256"]),
        baseline_exit_unlocks_sha256=str(base_snap["exit_unlocks_sha256"]),
        current_exit_unlocks_sha256=str(curr_snap["exit_unlocks_sha256"]),
        baseline_beacon_countdown_sha256=str(base_snap["beacon_countdown_sha256"]),
        current_beacon_countdown_sha256=str(curr_snap["beacon_countdown_sha256"]),
        baseline_head_slot=int(base_snap["beacon_head_slot"]),
        current_head_slot=int(curr_snap["beacon_head_slot"]),
        baseline_head_root=str(base_snap["beacon_head_root"]),
        current_head_root=str(curr_snap["beacon_head_root"]),
    )
    if prov["snapshot_pair_sha256"] != exp_pair_sha:
        return None
    return base_snap, curr_snap


def _verify_parameters(params: object) -> list[int] | None:
    if not isinstance(params, Mapping) or set(params) != _PARAMETERS_KEYS:
        return None
    raw_thresholds = params["horizon_alert_thresholds_s"]
    if not isinstance(raw_thresholds, list):
        return None
    try:
        thresholds = _validate_horizon_thresholds(raw_thresholds)
    except ValueError:
        return None
    if (
        type(params["imminent_window_threshold_s"]) is not int
        or params["imminent_window_threshold_s"] != SECONDS_24H
        or type(params["slots_per_epoch"]) is not int
        or params["slots_per_epoch"] != SLOTS_PER_EPOCH
        or type(params["seconds_per_slot"]) is not int
        or params["seconds_per_slot"] != SECONDS_PER_SLOT
        or type(params["max_live_beacon_requests"]) is not int
        or params["max_live_beacon_requests"] != MAX_LIVE_BEACON_REQUESTS
    ):
        return None
    return thresholds


def _verify_beacon_delta(
    delta: object,
    *,
    base_snap: Mapping[str, Any],
    curr_snap: Mapping[str, Any],
) -> bool:
    if not isinstance(delta, Mapping) or set(delta) != _BEACON_DELTA_KEYS:
        return False
    base_slot = int(base_snap["beacon_head_slot"])
    curr_slot = int(curr_snap["beacon_head_slot"])
    base_epoch = int(base_snap["beacon_head_epoch"])
    curr_epoch = int(curr_snap["beacon_head_epoch"])
    base_ts = int(base_snap["beacon_head_timestamp_s"])
    curr_ts = int(curr_snap["beacon_head_timestamp_s"])
    base_blk = int(base_snap["exit_unlocks_block_number"])
    curr_blk = int(curr_snap["exit_unlocks_block_number"])

    if curr_slot < base_slot or curr_ts < base_ts or curr_blk < base_blk:
        return False
    if curr_slot == base_slot and base_snap["beacon_head_root"] != curr_snap["beacon_head_root"]:
        return False
    if (
        curr_blk == base_blk
        and base_snap["exit_unlocks_block_hash"] != curr_snap["exit_unlocks_block_hash"]
    ):
        return False

    slot_delta = curr_slot - base_slot
    epoch_delta = curr_epoch - base_epoch
    exp_slot_s = slot_delta * SECONDS_PER_SLOT
    blk_delta = curr_blk - base_blk
    wall_src = delta["wall_clock_source"]
    wall_s = delta["elapsed_wall_seconds"]
    drift_s = delta["slot_clock_drift_s"]

    if (
        type(delta["baseline_head_slot"]) is not int
        or delta["baseline_head_slot"] != base_slot
        or type(delta["current_head_slot"]) is not int
        or delta["current_head_slot"] != curr_slot
        or type(delta["head_slot_delta"]) is not int
        or delta["head_slot_delta"] != slot_delta
        or type(delta["baseline_head_epoch"]) is not int
        or delta["baseline_head_epoch"] != base_epoch
        or type(delta["current_head_epoch"]) is not int
        or delta["current_head_epoch"] != curr_epoch
        or type(delta["head_epoch_delta"]) is not int
        or delta["head_epoch_delta"] != epoch_delta
        or type(delta["baseline_head_timestamp_s"]) is not int
        or delta["baseline_head_timestamp_s"] != base_ts
        or type(delta["current_head_timestamp_s"]) is not int
        or delta["current_head_timestamp_s"] != curr_ts
        or delta["baseline_head_utc"] != base_snap["beacon_head_utc"]
        or delta["current_head_utc"] != curr_snap["beacon_head_utc"]
        or type(delta["expected_slot_seconds"]) is not int
        or delta["expected_slot_seconds"] != exp_slot_s
        or type(delta["baseline_execution_block_number"]) is not int
        or delta["baseline_execution_block_number"] != base_blk
        or type(delta["current_execution_block_number"]) is not int
        or delta["current_execution_block_number"] != curr_blk
        or type(delta["execution_block_delta"]) is not int
        or delta["execution_block_delta"] != blk_delta
        or type(wall_src) is not str
        or wall_src not in WALL_CLOCK_SOURCES
        or not _is_nonneg_int(wall_s)
        or not _is_int(drift_s)
    ):
        return False

    if wall_src == WALL_CLOCK_SOURCE_BEACON_HEAD and int(wall_s) != curr_ts - base_ts:
        return False
    return int(drift_s) == int(wall_s) - exp_slot_s


def _verify_epoch_countdown_binding(
    *,
    lifecycle_state: str,
    exiting_count: int,
    slashed_count: int,
    pending_eth_wei: int,
    max_w_epoch: object,
    countdown_s: object,
    unlock_ts_s: object,
    unlock_utc: object | None,
    check_utc: bool,
    head_slot: int,
) -> bool:
    if lifecycle_state == STATE_EXECUTION_UNLOCKED_CALLABLE:
        if exiting_count != 0 or pending_eth_wei <= 0:
            return False
        if max_w_epoch is not None or countdown_s is not None or unlock_ts_s is not None:
            return False
        return not (check_utc and unlock_utc is not None)
    if lifecycle_state == STATE_DISTRIBUTED_OR_DRAINED:
        if exiting_count != 0 or pending_eth_wei != 0:
            return False
        if max_w_epoch is not None or countdown_s is not None or unlock_ts_s is not None:
            return False
        return not (check_utc and unlock_utc is not None)

    if exiting_count < 1:
        return False

    if max_w_epoch is None:
        if lifecycle_state != STATE_UNKNOWN_FAR_FUTURE:
            return False
        if countdown_s is not None or unlock_ts_s is not None:
            return False
        return not (check_utc and unlock_utc is not None)

    if type(max_w_epoch) is not int or max_w_epoch < 0 or max_w_epoch > MAX_FINITE_EPOCH:
        return False
    exp_slot = max_w_epoch * SLOTS_PER_EPOCH
    exp_cd = max(0, exp_slot - head_slot) * SECONDS_PER_SLOT
    exp_ts = MAINNET_GENESIS_TIME + exp_slot * SECONDS_PER_SLOT
    if (
        type(countdown_s) is not int
        or countdown_s != exp_cd
        or type(unlock_ts_s) is not int
        or unlock_ts_s != exp_ts
    ):
        return False
    if check_utc and unlock_utc != format_utc_timestamp(exp_ts):
        return False
    if lifecycle_state == STATE_BEACON_WITHDRAWABLE_AWAITING_FINAL_PROOF:
        return exp_cd == 0
    if lifecycle_state == STATE_IMMINENT_WINDOW_LT_24H:
        return 0 < exp_cd <= SECONDS_24H
    if lifecycle_state == STATE_EXITING_SCHEDULED:
        return exp_cd > SECONDS_24H and slashed_count == 0
    if lifecycle_state == STATE_SLASHED_LONG_DELAY:
        return exp_cd > SECONDS_24H and slashed_count > 0
    return lifecycle_state == STATE_UNKNOWN_FAR_FUTURE and exp_cd == 0


def _verify_megapool_diffs(
    diffs: object,
    *,
    base_snap: Mapping[str, Any],
    curr_snap: Mapping[str, Any],
    thresholds_s: Sequence[int],
) -> dict[str, Mapping[str, Any]] | None:
    if not isinstance(diffs, list) or len(diffs) > 2 * MAX_TRACKED_MEGAPOOLS:
        return None

    base_slot = int(base_snap["beacon_head_slot"])
    curr_slot = int(curr_snap["beacon_head_slot"])
    prev_addr: str | None = None
    diffs_by_addr: dict[str, Mapping[str, Any]] = {}

    base_mp_cnt = 0
    curr_mp_cnt = 0
    base_ex_total = 0
    curr_ex_total = 0
    base_pending_total = 0
    curr_pending_total = 0
    curr_locked_total = 0
    curr_callable_total = 0
    base_alerts: list[str] = []
    curr_alerts: list[str] = []

    for row in diffs:
        if not isinstance(row, Mapping) or set(row) != _MEGAPOOL_DIFF_KEYS:
            return None
        addr = row["megapool"]
        node_addr = row["node_address"]
        status = row["diff_status"]
        if (
            not _is_lower_addr(addr)
            or addr == ZERO_ADDRESS
            or (prev_addr is not None and not (prev_addr < addr))
            or (
                node_addr is not None
                and (not _is_lower_addr(node_addr) or node_addr == ZERO_ADDRESS)
            )
            or type(status) is not str
            or status not in DIFF_STATUS_SET
            or type(row["lifecycle_state_changed"]) is not bool
            or not _is_int(row["exiting_validator_count_delta"])
            or type(row["withdrawable_epoch_changed"]) is not bool
            or not _is_nonneg_dec_str(row["baseline_eth_to_unlock_wei"])
            or not _is_nonneg_dec_str(row["current_eth_to_unlock_wei"])
            or not _is_signed_dec_str(row["eth_to_unlock_delta_wei"])
            or not _is_nonneg_dec_str(row["current_locked_eth_wei"])
            or not _is_nonneg_dec_str(row["current_callable_eth_wei"])
            or not _is_nonneg_dec_str(row["current_projected_unlock_eth_wei"])
            or not _is_nonneg_int(row["validator_transition_count"])
            or not _is_nonneg_int(row["newly_exiting_validator_count"])
            or not _is_nonneg_int(row["newly_completed_withdrawal_count"])
            or not isinstance(row["crossed_thresholds_s"], list)
        ):
            return None

        base_eth = int(row["baseline_eth_to_unlock_wei"], 10)
        curr_eth = int(row["current_eth_to_unlock_wei"], 10)
        curr_locked = int(row["current_locked_eth_wei"], 10)
        curr_callable = int(row["current_callable_eth_wei"], 10)
        curr_proj = int(row["current_projected_unlock_eth_wei"], 10)
        if int(row["eth_to_unlock_delta_wei"], 10) != curr_eth - base_eth:
            return None

        has_base = status in (DIFF_STATUS_RETAINED, DIFF_STATUS_REMOVED)
        has_curr = status in (DIFF_STATUS_RETAINED, DIFF_STATUS_ADDED)

        base_lc = row["baseline_lifecycle_state"]
        curr_lc = row["current_lifecycle_state"]
        base_al = row["baseline_alert_level"]
        curr_al = row["current_alert_level"]
        base_ex = row["baseline_exiting_validator_count"]
        curr_ex = row["current_exiting_validator_count"]
        base_sl = row["baseline_slashed_validator_count"]
        curr_sl = row["current_slashed_validator_count"]
        base_mw = row["baseline_max_withdrawable_epoch"]
        curr_mw = row["current_max_withdrawable_epoch"]
        base_cd = row["baseline_countdown_s"]
        curr_cd = row["current_countdown_s"]
        base_ts = row["baseline_earliest_unlock_utc_timestamp_s"]
        curr_ts = row["current_earliest_unlock_utc_timestamp_s"]
        curr_utc = row["current_earliest_unlock_utc"]

        if has_base:
            if (
                type(base_lc) is not str
                or base_lc not in LIFECYCLE_STATE_SET
                or type(base_al) is not str
                or base_al not in ALERT_LEVEL_SET
                or not _is_nonneg_int(base_ex)
                or base_ex > MAX_VALIDATORS_PER_MEGAPOOL
                or not _is_nonneg_int(base_sl)
                or base_sl > base_ex
                or not _verify_epoch_countdown_binding(
                    lifecycle_state=base_lc,
                    exiting_count=base_ex,
                    slashed_count=base_sl,
                    pending_eth_wei=base_eth,
                    max_w_epoch=base_mw,
                    countdown_s=base_cd,
                    unlock_ts_s=base_ts,
                    unlock_utc=None,
                    check_utc=False,
                    head_slot=base_slot,
                )
            ):
                return None
            if base_al != determine_alert_level(
                lifecycle_state=base_lc,
                seconds_until_unlock=base_cd,
            ):
                return None
            base_mp_cnt += 1
            base_ex_total += base_ex
            base_pending_total += base_eth
            base_alerts.append(base_al)
        else:
            if (
                base_lc is not None
                or base_al is not None
                or base_ex is not None
                or base_sl is not None
                or base_mw is not None
                or base_cd is not None
                or base_ts is not None
                or base_eth != 0
            ):
                return None

        if has_curr:
            if (
                type(curr_lc) is not str
                or curr_lc not in LIFECYCLE_STATE_SET
                or type(curr_al) is not str
                or curr_al not in ALERT_LEVEL_SET
                or not _is_nonneg_int(curr_ex)
                or curr_ex > MAX_VALIDATORS_PER_MEGAPOOL
                or not _is_nonneg_int(curr_sl)
                or curr_sl > curr_ex
                or not _is_nonneg_int(row["current_breakeven_base_fee_gwei_x1000"])
                or not _is_pos_int(row["current_recommended_poll_interval_s"])
                or curr_locked + curr_callable != curr_eth
                or curr_proj < curr_eth
                or not _verify_epoch_countdown_binding(
                    lifecycle_state=curr_lc,
                    exiting_count=curr_ex,
                    slashed_count=curr_sl,
                    pending_eth_wei=curr_eth,
                    max_w_epoch=curr_mw,
                    countdown_s=curr_cd,
                    unlock_ts_s=curr_ts,
                    unlock_utc=curr_utc,
                    check_utc=True,
                    head_slot=curr_slot,
                )
            ):
                return None
            if curr_ex > 0 and (curr_locked != curr_eth or curr_callable != 0):
                return None
            if curr_ex == 0 and (curr_locked != 0 or curr_callable != curr_eth):
                return None
            if curr_al != determine_alert_level(
                lifecycle_state=curr_lc,
                seconds_until_unlock=curr_cd,
            ):
                return None
            if row["current_recommended_poll_interval_s"] != determine_recommended_poll_interval_s(
                lifecycle_state=curr_lc,
                seconds_until_unlock=curr_cd,
            ):
                return None
            curr_mp_cnt += 1
            curr_ex_total += curr_ex
            curr_pending_total += curr_eth
            curr_locked_total += curr_locked
            curr_callable_total += curr_callable
            curr_alerts.append(curr_al)
        else:
            if (
                curr_lc is not None
                or curr_al is not None
                or curr_ex is not None
                or curr_sl is not None
                or curr_mw is not None
                or curr_cd is not None
                or curr_ts is not None
                or curr_utc is not None
                or curr_eth != 0
                or curr_locked != 0
                or curr_callable != 0
                or curr_proj != 0
                or row["current_breakeven_base_fee_gwei_x1000"] is not None
                or row["current_recommended_poll_interval_s"] is not None
            ):
                return None

        exp_lc_changed = status == DIFF_STATUS_RETAINED and base_lc != curr_lc
        if row["lifecycle_state_changed"] is not exp_lc_changed:
            return None
        if row["exiting_validator_count_delta"] != (curr_ex or 0) - (base_ex or 0):
            return None

        exp_wep_changed = (
            status == DIFF_STATUS_RETAINED
            and (base_ex is not None and base_ex > 0)
            and (curr_ex is not None and curr_ex > 0)
            and base_mw != curr_mw
        )
        if row["withdrawable_epoch_changed"] is not exp_wep_changed:
            return None
        exp_wep_delta = None if (base_mw is None or curr_mw is None) else (curr_mw - base_mw)
        if row["withdrawable_epoch_delta"] != exp_wep_delta or type(
            row["withdrawable_epoch_delta"]
        ) is not type(exp_wep_delta):
            return None

        exp_cd_delta = None if (base_cd is None or curr_cd is None) else (curr_cd - base_cd)
        if row["countdown_delta_s"] != exp_cd_delta or type(row["countdown_delta_s"]) is not type(
            exp_cd_delta
        ):
            return None

        exp_crossed = _compute_crossed_thresholds_for_row(
            diff_status=status,
            baseline_lifecycle_state=base_lc,
            baseline_countdown_s=base_cd,
            current_lifecycle_state=curr_lc,
            current_countdown_s=curr_cd,
            thresholds_s=thresholds_s,
        )
        if row["crossed_thresholds_s"] != exp_crossed:
            return None

        prev_addr = addr
        diffs_by_addr[addr] = row

    exp_base_alert = (
        ALERT_INFO if not base_alerts else max(base_alerts, key=_ALERT_URGENCY_RANK.__getitem__)
    )
    exp_curr_alert = (
        ALERT_INFO if not curr_alerts else max(curr_alerts, key=_ALERT_URGENCY_RANK.__getitem__)
    )
    if (
        base_mp_cnt != int(base_snap["megapools_tracked"])
        or curr_mp_cnt != int(curr_snap["megapools_tracked"])
        or base_ex_total != int(base_snap["total_exiting_validators"])
        or curr_ex_total != int(curr_snap["total_exiting_validators"])
        or base_pending_total != int(str(base_snap["total_pending_protocol_share_eth_wei"]), 10)
        or curr_pending_total != int(str(curr_snap["total_pending_protocol_share_eth_wei"]), 10)
        or curr_locked_total != int(str(curr_snap["total_locked_protocol_share_eth_wei"]), 10)
        or curr_callable_total != int(str(curr_snap["total_callable_protocol_share_eth_wei"]), 10)
        or exp_base_alert != base_snap["global_alert_level"]
        or exp_curr_alert != curr_snap["global_alert_level"]
    ):
        return None

    return diffs_by_addr


def _verify_epoch_dec_str(raw: object) -> int | None:
    if not _is_nonneg_dec_str(raw):
        return None
    val = int(str(raw), 10)
    if val > UINT64_MAX or (val != FAR_FUTURE_EPOCH and val > MAX_FINITE_EPOCH):
        return None
    return val


def _verify_queue_diff(
    qdiff: object,
    *,
    megapool_diffs: Sequence[Mapping[str, Any]],
    diffs_by_addr: Mapping[str, Mapping[str, Any]],
    curr_head_epoch: int,
) -> bool:
    if not isinstance(qdiff, Mapping) or set(qdiff) != _QUEUE_DIFF_KEYS:
        return False

    exp_added = [
        str(r["megapool"]) for r in megapool_diffs if r["diff_status"] == DIFF_STATUS_ADDED
    ]
    exp_removed = [
        str(r["megapool"]) for r in megapool_diffs if r["diff_status"] == DIFF_STATUS_REMOVED
    ]
    exp_newly_unlocked = [
        str(r["megapool"])
        for r in megapool_diffs
        if r["diff_status"] == DIFF_STATUS_RETAINED
        and r["baseline_lifecycle_state"] in LOCKED_LIFECYCLE_STATES
        and r["current_lifecycle_state"] in UNLOCKED_LIFECYCLE_STATES
    ]
    exp_newly_beacon_w = [
        str(r["megapool"])
        for r in megapool_diffs
        if r["diff_status"] == DIFF_STATUS_RETAINED
        and r["baseline_lifecycle_state"] != STATE_BEACON_WITHDRAWABLE_AWAITING_FINAL_PROOF
        and r["current_lifecycle_state"] == STATE_BEACON_WITHDRAWABLE_AWAITING_FINAL_PROOF
    ]
    exp_lc_trans = [
        {
            "megapool": str(r["megapool"]),
            "baseline_lifecycle_state": str(r["baseline_lifecycle_state"]),
            "current_lifecycle_state": str(r["current_lifecycle_state"]),
            "lifecycle_state_changed": r["baseline_lifecycle_state"]
            != r["current_lifecycle_state"],
            "baseline_alert_level": str(r["baseline_alert_level"]),
            "current_alert_level": str(r["current_alert_level"]),
            "alert_level_changed": r["baseline_alert_level"] != r["current_alert_level"],
        }
        for r in megapool_diffs
        if r["diff_status"] == DIFF_STATUS_RETAINED
        and (
            r["baseline_lifecycle_state"] != r["current_lifecycle_state"]
            or r["baseline_alert_level"] != r["current_alert_level"]
        )
    ]
    exp_wep_changes = [
        {
            "megapool": str(r["megapool"]),
            "baseline_max_withdrawable_epoch": r["baseline_max_withdrawable_epoch"],
            "current_max_withdrawable_epoch": r["current_max_withdrawable_epoch"],
            "epoch_delta": r["withdrawable_epoch_delta"],
        }
        for r in megapool_diffs
        if r["withdrawable_epoch_changed"] is True
    ]

    if (
        qdiff["added_megapools"] != exp_added
        or qdiff["removed_megapools"] != exp_removed
        or qdiff["newly_unlocked_megapools"] != exp_newly_unlocked
        or qdiff["newly_beacon_withdrawable_megapools"] != exp_newly_beacon_w
        or qdiff["megapool_lifecycle_transitions"] != exp_lc_trans
        or qdiff["withdrawable_epoch_changes"] != exp_wep_changes
    ):
        return False

    new_ex_counts: dict[str, int] = dict.fromkeys(diffs_by_addr, 0)
    comp_counts: dict[str, int] = dict.fromkeys(diffs_by_addr, 0)
    tr_counts: dict[str, int] = dict.fromkeys(diffs_by_addr, 0)

    # 1. newly_exiting_validators
    new_ex = qdiff["newly_exiting_validators"]
    if not isinstance(new_ex, list):
        return False
    prev_key: tuple[str, int, str] | None = None
    seen_new_pks: set[str] = set()
    for item in new_ex:
        if not isinstance(item, Mapping) or set(item) != _NEWLY_EXITING_VALIDATOR_KEYS:
            return False
        mp = item["megapool"]
        vid = item["validator_id"]
        pk = item["pubkey_hex"]
        b_idx = item["beacon_index"]
        st = item["status"]
        sl = item["slashed"]
        ready = item["ready_for_final_balance"]
        wep = _verify_epoch_dec_str(item["withdrawable_epoch"])
        if (
            not _is_lower_addr(mp)
            or mp not in diffs_by_addr
            or diffs_by_addr[mp]["diff_status"] == DIFF_STATUS_REMOVED
            or not _is_nonneg_int(vid)
            or not _is_lower_pubkey48(pk)
            or pk in seen_new_pks
            or not _is_nonneg_int(b_idx)
            or b_idx > JS_MAX_SAFE_INT
            or type(st) is not str
            or st not in BEACON_VALIDATOR_STATUSES
            or type(sl) is not bool
            or (st in ("active_slashed", "exited_slashed") and sl is not True)
            or type(ready) is not bool
            or wep is None
        ):
            return False
        exp_ready = st in ("withdrawal_possible", "withdrawal_done") or (
            wep != FAR_FUTURE_EPOCH and wep <= curr_head_epoch
        )
        if ready is not exp_ready:
            return False
        key = (mp, vid, pk)
        if prev_key is not None and not (prev_key < key):
            return False
        prev_key = key
        seen_new_pks.add(pk)
        new_ex_counts[mp] += 1

    # 2. validator_transitions
    v_trans = qdiff["validator_transitions"]
    if not isinstance(v_trans, list):
        return False
    prev_key = None
    seen_tr_pks: set[str] = set()
    beacon_done_from_tr: dict[tuple[str, str], Mapping[str, Any]] = {}
    for item in v_trans:
        if not isinstance(item, Mapping) or set(item) != _VALIDATOR_TRANSITION_KEYS:
            return False
        mp = item["megapool"]
        vid = item["validator_id"]
        pk = item["pubkey_hex"]
        b_idx = item["beacon_index"]
        b_st = item["baseline_status"]
        c_st = item["current_status"]
        b_sl = item["baseline_slashed"]
        c_sl = item["current_slashed"]
        b_rd = item["baseline_ready_for_final_balance"]
        c_rd = item["current_ready_for_final_balance"]
        b_wep = _verify_epoch_dec_str(item["baseline_withdrawable_epoch"])
        c_wep = _verify_epoch_dec_str(item["current_withdrawable_epoch"])
        if (
            not _is_lower_addr(mp)
            or mp not in diffs_by_addr
            or diffs_by_addr[mp]["diff_status"] != DIFF_STATUS_RETAINED
            or not _is_nonneg_int(vid)
            or not _is_lower_pubkey48(pk)
            or pk in seen_tr_pks
            or pk in seen_new_pks
            or not _is_nonneg_int(b_idx)
            or b_idx > JS_MAX_SAFE_INT
            or type(b_st) is not str
            or b_st not in BEACON_VALIDATOR_STATUSES
            or type(c_st) is not str
            or c_st not in BEACON_VALIDATOR_STATUSES
            or type(b_sl) is not bool
            or type(c_sl) is not bool
            or (b_st in ("active_slashed", "exited_slashed") and b_sl is not True)
            or (c_st in ("active_slashed", "exited_slashed") and c_sl is not True)
            or type(b_rd) is not bool
            or type(c_rd) is not bool
            or b_wep is None
            or c_wep is None
        ):
            return False
        exp_c_rd = c_st in ("withdrawal_possible", "withdrawal_done") or (
            c_wep != FAR_FUTURE_EPOCH and c_wep <= curr_head_epoch
        )
        if c_rd is not exp_c_rd:
            return False
        exp_st_chg = b_st != c_st
        exp_new_sl = (not b_sl) and c_sl
        exp_new_rd = (not b_rd) and c_rd
        exp_wep_chg = b_wep != c_wep
        exp_wep_delta = (
            None if (b_wep == FAR_FUTURE_EPOCH or c_wep == FAR_FUTURE_EPOCH) else (c_wep - b_wep)
        )
        if (
            item["status_changed"] is not exp_st_chg
            or item["newly_slashed"] is not exp_new_sl
            or item["newly_ready_for_final_balance"] is not exp_new_rd
            or item["withdrawable_epoch_changed"] is not exp_wep_chg
            or item["withdrawable_epoch_delta"] != exp_wep_delta
            or type(item["withdrawable_epoch_delta"]) is not type(exp_wep_delta)
        ):
            return False
        if not (exp_st_chg or b_sl != c_sl or b_rd != c_rd or exp_wep_chg):
            return False
        key = (mp, vid, pk)
        if prev_key is not None and not (prev_key < key):
            return False
        prev_key = key
        seen_tr_pks.add(pk)
        tr_counts[mp] += 1
        if b_st != "withdrawal_done" and c_st == "withdrawal_done":
            beacon_done_from_tr[(mp, pk)] = item

    # 3. removed_validators
    rem_vals = qdiff["removed_validators"]
    if not isinstance(rem_vals, list):
        return False
    prev_key = None
    seen_rem_pks: set[str] = set()
    cleared_from_rem: dict[tuple[str, str], Mapping[str, Any]] = {}
    for item in rem_vals:
        if not isinstance(item, Mapping) or set(item) != _REMOVED_VALIDATOR_KEYS:
            return False
        mp = item["megapool"]
        vid = item["validator_id"]
        pk = item["pubkey_hex"]
        b_idx = item["beacon_index"]
        b_st = item["baseline_status"]
        wep = _verify_epoch_dec_str(item["withdrawable_epoch"])
        reason = item["removal_reason"]
        if (
            not _is_lower_addr(mp)
            or mp not in diffs_by_addr
            or not _is_nonneg_int(vid)
            or not _is_lower_pubkey48(pk)
            or pk in seen_rem_pks
            or pk in seen_new_pks
            or pk in seen_tr_pks
            or not _is_nonneg_int(b_idx)
            or b_idx > JS_MAX_SAFE_INT
            or type(b_st) is not str
            or b_st not in BEACON_VALIDATOR_STATUSES
            or wep is None
            or type(reason) is not str
            or reason not in REMOVAL_REASONS
        ):
            return False
        mp_row = diffs_by_addr[mp]
        if mp_row["diff_status"] == DIFF_STATUS_ADDED:
            return False
        if mp_row["diff_status"] == DIFF_STATUS_REMOVED:
            if reason != REMOVAL_REASON_MEGAPOOL_REMOVED:
                return False
        elif int(mp_row["exiting_validator_count_delta"]) < 0:
            if reason != REMOVAL_REASON_EXECUTION_EXIT_CLEARED:
                return False
            cleared_from_rem[(mp, pk)] = item
        elif reason != REMOVAL_REASON_UNTRACKED_OR_UNRESOLVED:
            return False
        key = (mp, vid, pk)
        if prev_key is not None and not (prev_key < key):
            return False
        prev_key = key
        seen_rem_pks.add(pk)

    # 4. newly_completed_withdrawals (exact union of beacon_done_from_tr & cleared_from_rem)
    comp = qdiff["newly_completed_withdrawals"]
    if not isinstance(comp, list):
        return False
    exp_comp: list[dict[str, Any]] = []
    for (mp, pk), tr in beacon_done_from_tr.items():
        exp_comp.append(
            {
                "megapool": mp,
                "validator_id": int(tr["validator_id"]),
                "pubkey_hex": pk,
                "beacon_index": int(tr["beacon_index"]),
                "completion_kind": COMPLETION_KIND_BEACON_WITHDRAWAL_DONE,
                "baseline_status": str(tr["baseline_status"]),
                "current_status": "withdrawal_done",
                "withdrawable_epoch": str(tr["current_withdrawable_epoch"]),
            }
        )
    for (mp, pk), rv in cleared_from_rem.items():
        exp_comp.append(
            {
                "megapool": mp,
                "validator_id": int(rv["validator_id"]),
                "pubkey_hex": pk,
                "beacon_index": int(rv["beacon_index"]),
                "completion_kind": COMPLETION_KIND_EXECUTION_EXIT_CLEARED,
                "baseline_status": str(rv["baseline_status"]),
                "current_status": None,
                "withdrawable_epoch": str(rv["withdrawable_epoch"]),
            }
        )
    exp_comp.sort(key=lambda e: (str(e["megapool"]), int(e["validator_id"]), str(e["pubkey_hex"])))
    if comp != exp_comp:
        return False
    for item in comp:
        comp_counts[str(item["megapool"])] += 1

    # 5. Per-megapool validator event count parity
    for addr, row in diffs_by_addr.items():
        if (
            int(row["validator_transition_count"]) != tr_counts[addr]
            or int(row["newly_exiting_validator_count"]) != new_ex_counts[addr]
            or int(row["newly_completed_withdrawal_count"]) != comp_counts[addr]
        ):
            return False
    return True


def verify_saturn_unlock_watcher_report(report: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-saturn-unlock-watcher.v1`` reports."""
    if not isinstance(report, Mapping) or _contains_float(report):
        return False
    if _has_unlocked_nested_authority(report):
        return False
    if set(report) != _WATCHER_REPORT_KEYS:
        return False
    if (
        report["schema"] != WATCHER_SCHEMA
        or type(report["disclaimer"]) is not str
        or not report["disclaimer"].strip()
        or type(report["rpc_cost_usd_micros"]) is not int
        or report["rpc_cost_usd_micros"] != 0
    ):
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

    checked_snaps = _verify_provenance_and_snapshots(
        report["provenance"], report["calendar_snapshots"]
    )
    if checked_snaps is None:
        return False
    base_snap, curr_snap = checked_snaps

    thresholds = _verify_parameters(report["parameters"])
    if thresholds is None:
        return False

    if not _verify_beacon_delta(report["beacon_delta"], base_snap=base_snap, curr_snap=curr_snap):
        return False

    megapool_diffs = report["megapool_diffs"]
    diffs_by_addr = _verify_megapool_diffs(
        megapool_diffs,
        base_snap=base_snap,
        curr_snap=curr_snap,
        thresholds_s=thresholds,
    )
    if diffs_by_addr is None or not isinstance(megapool_diffs, list):
        return False

    if not _verify_queue_diff(
        report["queue_diff"],
        megapool_diffs=megapool_diffs,
        diffs_by_addr=diffs_by_addr,
        curr_head_epoch=int(curr_snap["beacon_head_epoch"]),
    ):
        return False

    exp_crossings = _build_horizon_crossings_from_diffs(
        megapool_diffs=megapool_diffs,
        thresholds_s=thresholds,
    )
    if report["horizon_crossings"] != exp_crossings:
        return False

    curr_ts = int(curr_snap["beacon_head_timestamp_s"])
    curr_utc = str(curr_snap["beacon_head_utc"])
    exp_clusters = _build_imminent_clusters_from_diffs(
        megapool_diffs=megapool_diffs,
        current_head_timestamp_s=curr_ts,
        current_head_utc=curr_utc,
    )
    if report["imminent_unlock_clusters"] != exp_clusters:
        return False

    exp_verdict = determine_watcher_status_verdict(
        megapool_diffs=megapool_diffs,
        queue_diff=report["queue_diff"],
        horizon_crossings=exp_crossings,
    )
    global_alert_changed = base_snap["global_alert_level"] != curr_snap["global_alert_level"]
    exp_material = _compute_material_change_detected(
        queue_diff=report["queue_diff"],
        horizon_crossings=exp_crossings,
        global_alert_level_changed=global_alert_changed,
        megapool_diffs=megapool_diffs,
    )
    exp_next_s, exp_next_ts, exp_next_utc = _compute_next_check_cadence(
        megapool_diffs=megapool_diffs,
        current_head_timestamp_s=curr_ts,
    )

    if (
        type(report["watcher_status_verdict"]) is not str
        or report["watcher_status_verdict"] not in WATCHER_VERDICT_SET
        or report["watcher_status_verdict"] != exp_verdict
        or type(report["material_change_detected"]) is not bool
        or report["material_change_detected"] is not exp_material
        or type(report["next_recommended_check_seconds"]) is not int
        or report["next_recommended_check_seconds"] != exp_next_s
        or type(report["next_recommended_check_timestamp_s"]) is not int
        or report["next_recommended_check_timestamp_s"] != exp_next_ts
        or report["next_recommended_check_utc"] != exp_next_utc
    ):
        return False

    summary = report["summary"]
    if not isinstance(summary, Mapping) or set(summary) != _SUMMARY_KEYS:
        return False
    exp_summary = _build_summary(
        watcher_status_verdict=exp_verdict,
        material_change_detected=exp_material,
        baseline_snapshot=base_snap,
        current_snapshot=curr_snap,
        queue_diff=report["queue_diff"],
        horizon_crossings=exp_crossings,
        imminent_unlock_clusters=exp_clusters,
        next_recommended_check_seconds=exp_next_s,
        next_recommended_check_utc=exp_next_utc,
    )
    return dict(summary) == exp_summary


def verify_saturn_unlock_watcher_against_calendars(
    report: object,
    baseline_calendar: object,
    current_calendar: object,
) -> bool:
    """Re-verify both sealed calendars AND exact deterministic parity with the watcher report."""
    if not verify_saturn_unlock_watcher_report(report):
        return False
    if not verify_saturn_unlock_calendar_report(
        baseline_calendar
    ) or not verify_saturn_unlock_calendar_report(current_calendar):
        return False
    if (
        not isinstance(report, Mapping)
        or not isinstance(baseline_calendar, Mapping)
        or not isinstance(current_calendar, Mapping)
    ):
        return False

    prov = report["provenance"]
    params = report["parameters"]
    delta = report["beacon_delta"]
    observed_wall: int | None = (
        int(delta["elapsed_wall_seconds"])
        if delta["wall_clock_source"] == WALL_CLOCK_SOURCE_CALLER_OBSERVED
        else None
    )
    try:
        rebuilt = build_saturn_unlock_watcher_report(
            baseline_calendar,
            current_calendar,
            horizon_alert_thresholds_s=params["horizon_alert_thresholds_s"],
            capture_mode=str(prov["capture_mode"]),
            beacon_requests_used=int(prov["beacon_requests_used"]),
            beacon_url_redacted=prov["beacon_url_redacted"],
            baseline_calendar_file_sha256=prov["baseline_calendar_file_sha256"],
            current_calendar_file_sha256=prov["current_calendar_file_sha256"],
            observed_wall_elapsed_s=observed_wall,
        )
    except ValueError, RuntimeError:
        return False
    return bool(rebuilt == dict(report))


# ---------------------------------------------------------------------------
# Pure-integer Markdown renderer (ZERO float)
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


def _fmt_gwei_x1000(gwei_x1000: int) -> str:
    return f"{gwei_x1000 // 1000:,}.{gwei_x1000 % 1000:03d} Gwei"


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


def render_saturn_unlock_watcher_markdown(report: Mapping[str, Any]) -> str:
    """Render a deterministic, zero-float Markdown report for a verified watcher artifact."""
    if not verify_saturn_unlock_watcher_report(report):
        raise ValueError(f"cannot render unverified {WATCHER_SCHEMA} report")

    prov = report["provenance"]
    delta = report["beacon_delta"]
    summary = report["summary"]
    qdiff = report["queue_diff"]
    crossings = report["horizon_crossings"]
    clusters = report["imminent_unlock_clusters"]
    mp_diffs = report["megapool_diffs"]

    next_check_fmt = _fmt_duration_seconds(report["next_recommended_check_seconds"])
    lines: list[str] = [
        "# Saturn-1 Exit-Queue Unlock Watcher & Beacon Delta Diff",
        "",
        f"> **Disclaimer**: {report['disclaimer']}",
        "",
        "## Watcher Verdict & Authority Boundary",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Schema | `{report['schema']}` |",
        f"| Report SHA-256 | `{report['report_sha256']}` |",
        f"| Snapshot Pair SHA-256 | `{prov['snapshot_pair_sha256']}` |",
        f"| Capture Mode | `{prov['capture_mode']}` |",
        (
            f"| Beacon Requests Used / RPC Cost | `{prov['beacon_requests_used']}` / "
            f"`{report['rpc_cost_usd_micros']} USD micros` |"
        ),
        f"| Watcher Status Verdict | **`{report['watcher_status_verdict']}`** |",
        f"| Material Change Detected | `{report['material_change_detected']}` |",
        (
            f"| Global Alert Level | `{summary['baseline_global_alert_level']}` -> "
            f"`{summary['current_global_alert_level']}` |"
        ),
        (
            f"| Next Recommended Check | `{next_check_fmt}` "
            f"(`{report['next_recommended_check_utc']}`) |"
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
        "## Beacon & Execution Progression Delta",
        "",
        "| Metric | Baseline (`t0`) | Current (`t1`) | Delta |",
        "| --- | ---: | ---: | ---: |",
        (
            f"| Beacon Head Slot | `{delta['baseline_head_slot']:,}` | "
            f"`{delta['current_head_slot']:,}` | `+{delta['head_slot_delta']:,}` |"
        ),
        (
            f"| Beacon Head Epoch | `{delta['baseline_head_epoch']:,}` | "
            f"`{delta['current_head_epoch']:,}` | `+{delta['head_epoch_delta']:,}` |"
        ),
        (
            f"| Beacon Head UTC | `{delta['baseline_head_utc']}` | "
            f"`{delta['current_head_utc']}` | "
            f"`{_fmt_duration_seconds(delta['elapsed_wall_seconds'])}` |"
        ),
        (
            f"| Expected Slot Time / Clock Drift | `{delta['expected_slot_seconds']:,}s` | "
            f"`{delta['elapsed_wall_seconds']:,}s` (`{delta['wall_clock_source']}`) | "
            f"`{delta['slot_clock_drift_s']:+,}s` |"
        ),
        (
            f"| Execution Block | `{delta['baseline_execution_block_number']:,}` | "
            f"`{delta['current_execution_block_number']:,}` | "
            f"`+{delta['execution_block_delta']:,}` |"
        ),
        (
            "| Total Pending Protocol Share | "
            f"`{_fmt_wei_eth(int(summary['total_baseline_eth_to_unlock_wei'], 10))}` | "
            f"`{_fmt_wei_eth(int(summary['total_current_eth_to_unlock_wei'], 10))}` | "
            f"`{_fmt_signed_wei_eth(int(summary['total_eth_to_unlock_delta_wei'], 10))}` |"
        ),
        "",
        "## Imminent Unlock Clusters (Ascending UTC)",
        "",
    ]

    if clusters:
        lines.extend(
            [
                (
                    "| # | Megapool | State | Alert | Countdown | Earliest Unlock UTC | "
                    "Expected Unlock | Breakeven BaseFee | Poll |"
                ),
                "| ---: | --- | --- | --- | ---: | --- | ---: | ---: | ---: |",
            ]
        )
        lines.extend(
            f"| {idx} | `{cl['megapool']}` | `{cl['lifecycle_state']}` | "
            f"`{cl['current_alert_level']}` | "
            f"`{_fmt_duration_seconds(cl['seconds_until_unlock'])}` | "
            f"`{cl['earliest_unlock_utc']}` | "
            f"`{_fmt_wei_eth(int(cl['expected_unlock_eth_wei'], 10))}` | "
            f"`{_fmt_gwei_x1000(int(cl['breakeven_base_fee_gwei_x1000']))}` | "
            f"`{_fmt_duration_seconds(cl['recommended_poll_interval_s'])}` |"
            for idx, cl in enumerate(clusters, start=1)
        )
    else:
        lines.append("_No active scheduled or callable unlock clusters._")

    lines.extend(["", "## Horizon Crossings", ""])
    if crossings:
        lines.extend(
            [
                (
                    "| Megapool | Threshold | Baseline Countdown | Current Countdown | "
                    "State | Expected Unlock | Unlocked Trigger |"
                ),
                "| --- | --- | ---: | ---: | --- | ---: | --- |",
            ]
        )
        lines.extend(
            f"| `{cr['megapool']}` | `{cr['threshold_label']}` (`{cr['threshold_s']:,}s`) | "
            f"`{_fmt_duration_seconds(cr['baseline_countdown_s'])}` | "
            f"`{_fmt_duration_seconds(cr['current_countdown_s'])}` | "
            f"`{cr['current_lifecycle_state']}` | "
            f"`{_fmt_wei_eth(int(cr['expected_unlock_eth_wei'], 10))}` | "
            f"`{cr['triggers_unlocked_shadow']}` |"
            for cr in crossings
        )
    else:
        lines.append("_No horizon thresholds crossed between baseline and current snapshots._")

    lines.extend(
        [
            "",
            "## Queue & Validator Diff Summary",
            "",
            "| Counter | Value |",
            "| --- | ---: |",
            (
                f"| Added / Removed Megapools | `{summary['added_megapool_count']:,}` / "
                f"`{summary['removed_megapool_count']:,}` |"
            ),
            (
                "| Newly Unlocked / Newly Beacon Withdrawable Megapools | "
                f"`{summary['newly_unlocked_megapool_count']:,}` / "
                f"`{summary['newly_beacon_withdrawable_megapool_count']:,}` |"
            ),
            (
                "| Newly Exiting / Completed / Removed Validators | "
                f"`{summary['newly_exiting_validator_count']:,}` / "
                f"`{summary['newly_completed_withdrawal_count']:,}` / "
                f"`{summary['removed_validator_count']:,}` |"
            ),
            (
                "| Validator State Transitions (Newly Slashed) | "
                f"`{summary['validator_transition_count']:,}` "
                f"(`{summary['newly_slashed_validator_count']:,}`) |"
            ),
            (
                "| Megapool Withdrawable Epoch Changes | "
                f"`{summary['withdrawable_epoch_change_count']:,}` |"
            ),
        ]
    )

    if qdiff["validator_transitions"]:
        lines.extend(
            [
                "",
                "### Validator Transitions",
                "",
                "| Megapool | Val ID | Beacon Idx | Status | Slashed | Withdrawable Epoch |",
                "| --- | ---: | ---: | --- | --- | --- |",
            ]
        )
        lines.extend(
            f"| `{tr['megapool']}` | `{tr['validator_id']}` | `{tr['beacon_index']}` | "
            f"`{tr['baseline_status']}` -> `{tr['current_status']}` | "
            f"`{tr['baseline_slashed']}` -> `{tr['current_slashed']}` | "
            f"`{tr['baseline_withdrawable_epoch']}` -> `{tr['current_withdrawable_epoch']}` |"
            for tr in qdiff["validator_transitions"]
        )

    lines.extend(["", "## Per-Megapool Diff", ""])
    if mp_diffs:
        lines.extend(
            [
                "| Megapool | Diff | Lifecycle | Countdown Delta | Epoch Changed | ETH Delta |",
                "| --- | --- | --- | ---: | --- | ---: |",
            ]
        )
        for row in mp_diffs:
            lc_desc = f"{row['baseline_lifecycle_state']} -> {row['current_lifecycle_state']}"
            lines.append(
                f"| `{row['megapool']}` | `{row['diff_status']}` | `{lc_desc}` | "
                f"`{_fmt_duration_seconds(row['countdown_delta_s'])}` | "
                f"`{row['withdrawable_epoch_changed']}` | "
                f"`{_fmt_signed_wei_eth(int(row['eth_to_unlock_delta_wei'], 10))}` |"
            )
    else:
        lines.append("_No Megapools present in baseline or current calendars._")

    return "\n".join(lines) + "\n"


__all__ = [
    "CAPTURE_MODES",
    "CAPTURE_MODE_LIVE_BEACON_REFRESH",
    "CAPTURE_MODE_OFFLINE_DIFF",
    "COMPLETION_KINDS",
    "COMPLETION_KIND_BEACON_WITHDRAWAL_DONE",
    "COMPLETION_KIND_EXECUTION_EXIT_CLEARED",
    "DEFAULT_HORIZON_ALERT_THRESHOLDS_S",
    "DIFF_STATUS_ADDED",
    "DIFF_STATUS_REMOVED",
    "DIFF_STATUS_RETAINED",
    "DIFF_STATUS_SET",
    "DISCLAIMER",
    "MAX_HORIZON_THRESHOLDS",
    "MAX_HORIZON_THRESHOLD_S",
    "MAX_LIVE_BEACON_REQUESTS",
    "REMOVAL_REASONS",
    "REMOVAL_REASON_EXECUTION_EXIT_CLEARED",
    "REMOVAL_REASON_MEGAPOOL_REMOVED",
    "REMOVAL_REASON_UNTRACKED_OR_UNRESOLVED",
    "VERDICT_HORIZON_CROSSED",
    "VERDICT_IMMINENT_UNLOCK_WINDOW",
    "VERDICT_QUEUE_COMPOSITION_CHANGED",
    "VERDICT_STEADY_COUNTDOWN",
    "VERDICT_UNLOCKED_SHADOW_TRIGGER",
    "VERDICT_VALIDATOR_STATE_CHANGED",
    "WALL_CLOCK_SOURCES",
    "WALL_CLOCK_SOURCE_BEACON_HEAD",
    "WALL_CLOCK_SOURCE_CALLER_OBSERVED",
    "WATCHER_SCHEMA",
    "WATCHER_VERDICTS_LOW_TO_HIGH",
    "WATCHER_VERDICT_SET",
    "StrictJsonError",
    "build_saturn_unlock_watcher_report",
    "compute_snapshot_pair_sha256",
    "determine_watcher_status_verdict",
    "format_horizon_threshold_label",
    "render_saturn_unlock_watcher_markdown",
    "seal_saturn_unlock_watcher_report",
    "strict_json_loads",
    "verify_saturn_unlock_watcher_against_calendars",
    "verify_saturn_unlock_watcher_report",
]
