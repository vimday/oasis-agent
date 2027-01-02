"""Pure-integer multi-block rolling same-block 4-protocol depth & EIP-170 regime monitor.

Wave 64 established on Ethereum Mainnet single block ``26,761,807`` (``14`` free RPCs,
``same_block_all_four == True``, ``max_block_drift == 0``) that Ekubo ``ETH/wstETH`` capacity was
``132.70 wstETH`` (yielding ``monolithic_curve_only_without_fluid``), whereas Wave 62 block
``26,761,117`` had ``61.69 wstETH`` (``+0.0143 ETH`` shared first-hop slippage, justifying
Companion-Tx3). A single block cannot prove which EIP-170 architecture dominates across time.

This module (``oasis.reth-tri-deep-fluid-disjoint-monitor.v1``) composes ``1..64`` fail-closed
verified ``oasis.reth-tri-deep-fluid-disjoint.v1`` reports (from 0-RPC offline artifacts, USD 0
live multi-block PublicNode sampling, or a mixed combination of both) into a canonically sealed
rolling time-series report with:

- Strict per-input verification via ``verify_reth_tri_deep_fluid_disjoint_report``, rejecting
  duplicate ``report_sha256`` values and duplicate ``(cl_probe_block_number, cl_probe_block_hash)``
  entries, ordered chronologically ascending by ``cl_probe_block_number`` (strictly increasing for
  live-sampled blocks).
- Exact pure-integer distributions (min, lower median ``s[(n - 1) // 2]``, max, and exact floor
  ``bps`` rates ``(count * 10_000) // total``) across Ekubo ``ETH/wstETH`` depth & tick-cap cliff
  frequency, Fluid Pool #1 available ``wstETH``, Curve ``rETH`` reserve, shared first-hop slippage,
  Candidate C/D gains vs Incumbent A, and Candidate D vs C net gain & win frequency.
- Out-of-sample EIP-170 verdict breakdown across all 4 architecture outcomes for both all samples
  and zero-drift ``same_block_all_four == True`` cohorts, driving the deterministic
  ``rolling_architecture_recommendation``.
- Full fail-closed verifier ``verify_reth_tri_deep_fluid_monitor_report`` and zero-float Markdown
  renderer ``render_reth_tri_deep_fluid_monitor_markdown``.

Hard safety invariants:
- Observation & shadow only: ZERO private keys, ZERO signing, ZERO broadcasts, ZERO paid RPC
  (``rpc_cost_usd_micros: 0``), ZERO ``.env`` reads.
- 100% pure Python ``int`` math and verification (ZERO ``float``, ZERO ``assert``, ZERO true
  division).
- Permanently locked non-authority flags everywhere:
  ``shadow_only: True``, ``observation_only: True``, ``rpc_cost_usd_micros: 0``,
  ``execution_eligible: False``, ``release_permitted: False``,
  ``promotion_evaluated: False``, ``counts_toward_direct_5bps_gate: False``.
"""

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final
from urllib.parse import urlsplit

from oasis_agent.fastpath.burn_competition import MAINNET_CHAIN_ID
from oasis_agent.fastpath.reth_tri_deep_fluid_disjoint import (
    ARCH_VERDICT_EVALUATE_COMPANION_TX3_FLUID_CURVE_EXECUTOR,
    ARCH_VERDICT_EVALUATE_MONOLITHIC_IF_MARGIN_EXPANDED,
    ARCH_VERDICT_KEEP_DUAL_DEEP_2TX_ONLY,
    ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID,
    CAPTURE_MODE_LIVE_SAME_BLOCK,
    CAPTURE_MODE_OFFLINE,
    CAPTURE_MODES,
    TRI_DEEP_FLUID_DISJOINT_SCHEMA,
    VALID_ARCHITECTURE_VERDICTS,
    verify_reth_tri_deep_fluid_disjoint_report,
)
from oasis_agent.models.common import canonical_json, sha256_hex

TRI_DEEP_FLUID_MONITOR_SCHEMA: Final[str] = "oasis.reth-tri-deep-fluid-disjoint-monitor.v1"
SOURCE_EVAL_SCHEMA: Final[str] = TRI_DEEP_FLUID_DISJOINT_SCHEMA

DISCLAIMER: Final[str] = (
    "Observation and shadow pure-integer multi-block rolling same-block 4-protocol depth and "
    "EIP-170 architecture-regime monitor only. Composes verified "
    "oasis.reth-tri-deep-fluid-disjoint.v1 reports with zero private keys, zero signing, "
    "zero broadcasts, zero paid RPC (rpc_cost_usd_micros: 0), and strict exclusion from the "
    "direct-pool 5 bps release gate."
)

MIN_SAMPLES: Final[int] = 1
MAX_SAMPLES: Final[int] = 64
BPS_DENOM: Final[int] = 10_000
WAD: Final[int] = 10**18
GWEI: Final[int] = 10**9
LIVE_BLOCK_CAPTURE_RPCS: Final[int] = 14
HEAD_QUERY_RPCS: Final[int] = 1

# Deterministic default rolling architecture-regime recommendation thresholds.
DEFAULT_MIN_SAMPLES_FOR_RECOMMENDATION: Final[int] = 3
DEFAULT_COMPANION_MAJORITY_THRESHOLD_BPS: Final[int] = 5_000
DEFAULT_EKUBO_TICK_CAP_CLIFF_THRESHOLD_BPS: Final[int] = 3_000
DEFAULT_MONOLITHIC_CURVE_MAJORITY_THRESHOLD_BPS: Final[int] = 5_000

# Monitor capture modes.
MONITOR_CAPTURE_MODE_OFFLINE: Final[str] = "offline_eval_reports"
MONITOR_CAPTURE_MODE_LIVE: Final[str] = "live_multi_block"
MONITOR_CAPTURE_MODE_MIXED: Final[str] = "mixed_offline_and_live"
VALID_MONITOR_CAPTURE_MODES: Final[frozenset[str]] = frozenset(
    {
        MONITOR_CAPTURE_MODE_OFFLINE,
        MONITOR_CAPTURE_MODE_LIVE,
        MONITOR_CAPTURE_MODE_MIXED,
    }
)

# Per-sample ingestion source labels.
SAMPLE_SOURCE_OFFLINE: Final[str] = "existing_eval_json"
SAMPLE_SOURCE_LIVE: Final[str] = "live_same_block_capture"
VALID_SAMPLE_SOURCES: Final[frozenset[str]] = frozenset(
    {
        SAMPLE_SOURCE_OFFLINE,
        SAMPLE_SOURCE_LIVE,
    }
)

# Deterministic rolling architecture recommendations.
REC_INSUFFICIENT_SAMPLES_CONTINUE_SHADOW: Final[str] = "insufficient_samples_continue_shadow"
REC_PRIORITIZE_COMPANION_TX3_FLUID_CURVE_EXECUTOR: Final[str] = (
    "prioritize_companion_tx3_fluid_curve_executor"
)
REC_PRIORITIZE_MONOLITHIC_CURVE_ONLY_FIRST: Final[str] = "prioritize_monolithic_curve_only_first"
REC_HOLD_DUAL_DEEP_2TX_INCUMBENT: Final[str] = "hold_dual_deep_2tx_incumbent"
VALID_ROLLING_RECOMMENDATIONS: Final[frozenset[str]] = frozenset(
    {
        REC_INSUFFICIENT_SAMPLES_CONTINUE_SHADOW,
        REC_PRIORITIZE_COMPANION_TX3_FLUID_CURVE_EXECUTOR,
        REC_PRIORITIZE_MONOLITHIC_CURVE_ONLY_FIRST,
        REC_HOLD_DUAL_DEEP_2TX_INCUMBENT,
    }
)

# Documented exact pure-integer formulas embedded in provenance.
MEDIAN_FORMULA: Final[str] = "exact_integer_lower_median_sorted_index_n_minus_1_floor_div_2"
RATE_BPS_FORMULA: Final[str] = "exact_integer_floor_count_times_10000_div_total"
RECOMMENDATION_COHORT: Final[str] = "same_block_all_four_only"

_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_LOWER_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_ZERO_HASH32: Final[str] = "0x" + "0" * 64
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_SIGNED_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|-?[1-9][0-9]*)$")

_FALSE_AUTHORITY_KEYS: Final[tuple[str, ...]] = (
    "execution_eligible",
    "release_permitted",
    "promotion_evaluated",
    "counts_toward_direct_5bps_gate",
)
_TRUE_SHADOW_KEYS: Final[tuple[str, ...]] = (
    "shadow_only",
    "observation_only",
)

# Exact schema keysets enforced fail-closed by verify_reth_tri_deep_fluid_monitor_report.
_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "disclaimer",
        "rpc_cost_usd_micros",
        *_TRUE_SHADOW_KEYS,
        *_FALSE_AUTHORITY_KEYS,
        "provenance",
        "parameters",
        "window_summary",
        "depth_and_regime_distributions",
        "verdict_breakdown",
        "rolling_architecture_decision",
        "safety_invariants",
        "per_block_samples",
        "report_sha256",
    }
)

_PROVENANCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "chain_id",
        "monitor_capture_mode",
        "monitor_rpc_url_redacted",
        "source_eval_schema",
        "source_eval_count",
        "existing_eval_count",
        "live_captured_eval_count",
        "head_query_requests_used",
        "live_capture_requests_used",
        "total_monitor_rpc_requests_used",
        "source_eval_report_sha256s",
        "source_eval_file_sha256s",
        "source_evals_digest_sha256",
        "median_formula",
        "rate_bps_formula",
        "recommendation_cohort",
        "monitor_binding_sha256",
    }
)

_PARAMETERS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "min_samples_for_recommendation",
        "companion_majority_threshold_bps",
        "ekubo_tick_cap_cliff_threshold_bps",
        "monolithic_curve_majority_threshold_bps",
        "live_sample_offsets",
        "live_head_block_number",
    }
)

_WINDOW_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "sample_count",
        "same_block_sample_count",
        "cross_block_sample_count",
        "same_block_rate_bps",
        "first_block_number",
        "last_block_number",
        "block_span",
        "strictly_increasing_blocks",
        "max_observed_block_drift",
        "rolling_architecture_recommendation",
        "rpc_cost_usd_micros",
        *_TRUE_SHADOW_KEYS,
        *_FALSE_AUTHORITY_KEYS,
    }
)

_DISTRIBUTIONS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "ekubo_eth_wsteth_capacity_min_wsteth_wei",
        "ekubo_eth_wsteth_capacity_median_wsteth_wei",
        "ekubo_eth_wsteth_capacity_max_wsteth_wei",
        "ekubo_hit_tick_cap_count",
        "ekubo_hit_tick_cap_rate_bps",
        "fluid_available_min_wsteth_wei",
        "fluid_available_median_wsteth_wei",
        "fluid_available_max_wsteth_wei",
        "curve_reth_reserve_min_wei",
        "curve_reth_reserve_median_wei",
        "curve_reth_reserve_max_wei",
        "shared_first_hop_slippage_min_wei",
        "shared_first_hop_slippage_median_wei",
        "shared_first_hop_slippage_max_wei",
        "candidate_c_gain_min_wei",
        "candidate_c_gain_median_wei",
        "candidate_c_gain_max_wei",
        "candidate_d_gain_min_wei",
        "candidate_d_gain_median_wei",
        "candidate_d_gain_max_wei",
        "candidate_d_vs_c_gain_min_wei",
        "candidate_d_vs_c_gain_median_wei",
        "candidate_d_vs_c_gain_max_wei",
        "samples_candidate_d_beats_c_count",
        "samples_candidate_d_beats_c_rate_bps",
    }
)

_VERDICT_BUCKET_KEYS: Final[frozenset[str]] = frozenset(
    {
        "sample_count",
        "keep_dual_deep_2tx_only_count",
        "keep_dual_deep_2tx_only_rate_bps",
        "monolithic_curve_only_without_fluid_count",
        "monolithic_curve_only_without_fluid_rate_bps",
        "evaluate_companion_tx3_fluid_curve_executor_count",
        "evaluate_companion_tx3_fluid_curve_executor_rate_bps",
        "evaluate_monolithic_if_margin_expanded_count",
        "evaluate_monolithic_if_margin_expanded_rate_bps",
        "ekubo_hit_tick_cap_count",
        "ekubo_hit_tick_cap_rate_bps",
        "samples_candidate_d_beats_c_count",
        "samples_candidate_d_beats_c_rate_bps",
    }
)

_VERDICT_BREAKDOWN_KEYS: Final[frozenset[str]] = frozenset(
    {
        "all_samples",
        "same_block_only",
    }
)

_ROLLING_DECISION_KEYS: Final[frozenset[str]] = frozenset(
    {
        "rolling_architecture_recommendation",
        "same_block_sample_count",
        "min_samples_for_recommendation",
        "companion_majority_threshold_bps",
        "ekubo_tick_cap_cliff_threshold_bps",
        "monolithic_curve_majority_threshold_bps",
        "same_block_companion_verdict_rate_bps",
        "same_block_monolithic_curve_only_rate_bps",
        "same_block_curve_plus_companion_rate_bps",
        "same_block_ekubo_hit_tick_cap_rate_bps",
        "triggered_by_companion_majority",
        "triggered_by_ekubo_tick_cap_cliff",
        "triggered_by_monolithic_curve_majority",
        "cross_block_samples_excluded_from_recommendation",
    }
)

_SAFETY_INVARIANTS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "all_inputs_verified",
        "all_candidate_d_disjoint_pools_verified",
        "all_same_block_all_four",
        "all_live_samples_zero_drift",
        "unique_report_sha256s_verified",
        "unique_block_bindings_verified",
        "chronological_order_verified",
        "strictly_increasing_live_blocks_verified",
        "zero_paid_rpc_verified",
        "all_non_authority_flags_locked",
    }
)

_SAMPLE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "block_number",
        "block_hash",
        "report_sha256",
        "file_sha256",
        "sample_source",
        "eval_capture_mode",
        "eval_rpc_requests_used",
        "same_block_all_four",
        "max_block_drift",
        "ekubo_eth_wsteth_capacity_wsteth_wei",
        "ekubo_hit_tick_cap",
        "fluid_available_wsteth_wei",
        "curve_reth_reserve_wei",
        "max_candidate_c_gain_wei",
        "max_candidate_d_gain_wei",
        "max_candidate_d_vs_c_gain_wei",
        "max_shared_first_hop_slippage_wei",
        "candidate_d_beats_c_cells",
        "total_cells",
        "candidate_d_disjoint_pools_verified",
        "eip170_architecture_verdict",
    }
)


# ---------------------------------------------------------------------------
# Strict pure-integer validation & non-authority helpers
# ---------------------------------------------------------------------------


def _locked_non_authority_fields() -> dict[str, Any]:
    return {
        "rpc_cost_usd_micros": 0,
        "shadow_only": True,
        "observation_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _contains_float(obj: object) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, Mapping):
        return any(_contains_float(k) or _contains_float(v) for k, v in obj.items())
    if isinstance(obj, list | tuple):
        return any(_contains_float(item) for item in obj)
    return False


def _has_unlocked_nested_authority(obj: object) -> bool:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if k in _FALSE_AUTHORITY_KEYS and v is not False:
                return True
            if k in _TRUE_SHADOW_KEYS and v is not True:
                return True
            if _has_unlocked_nested_authority(v):
                return True
        return False
    if isinstance(obj, list | tuple):
        return any(_has_unlocked_nested_authority(item) for item in obj)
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


def _is_nonzero_lower_hash32(value: object) -> bool:
    return (
        type(value) is str
        and _LOWER_HASH32_RE.fullmatch(value) is not None
        and value != _ZERO_HASH32
    )


def _is_nonneg_dec_str(value: object) -> bool:
    return type(value) is str and _NONNEG_DEC_RE.fullmatch(value) is not None


def _is_signed_dec_str(value: object) -> bool:
    return type(value) is str and _SIGNED_DEC_RE.fullmatch(value) is not None


def _is_valid_redacted_https_url(value: object) -> bool:
    if type(value) is not str or not value or any(ch.isspace() for ch in value):
        return False
    parts = urlsplit(value)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or bool(parts.query)
        or bool(parts.fragment)
    ):
        return False
    return parts.path in {"", "/", "/<redacted>"}


def _require_strict_int(
    value: object,
    name: str,
    *,
    low: int | None = None,
    high: int | None = None,
) -> int:
    if type(value) is not int:
        raise ValueError(f"{name} must be a strict int, got {type(value).__name__}")
    if low is not None and value < low:
        raise ValueError(f"{name} must be >= {low}, got {value}")
    if high is not None and value > high:
        raise ValueError(f"{name} must be <= {high}, got {value}")
    return value


def _require_opt_sha256(value: object, name: str) -> str | None:
    if value is None:
        return None
    if not _is_sha256(value):
        raise ValueError(f"{name} must be a 64-char lowercase hex sha256 or None")
    return str(value)


# ---------------------------------------------------------------------------
# Pure-integer distribution & decision primitives
# ---------------------------------------------------------------------------


def integer_lower_median(values: Sequence[int]) -> int:
    """Return exact integer lower median ``sorted(values)[(n - 1) // 2]``."""
    if not values:
        raise ValueError("integer_lower_median requires a non-empty sequence")
    ordered = sorted(_require_strict_int(v, f"values[{i}]") for i, v in enumerate(values))
    return ordered[(len(ordered) - 1) // 2]


def compute_int_min_median_max(values: Sequence[int]) -> tuple[int, int, int]:
    """Return exact integer ``(min, lower_median, max)`` for a non-empty sequence."""
    if not values:
        raise ValueError("compute_int_min_median_max requires a non-empty sequence")
    ordered = sorted(_require_strict_int(v, f"values[{i}]") for i, v in enumerate(values))
    return ordered[0], ordered[(len(ordered) - 1) // 2], ordered[-1]


def compute_rate_bps(count: int, total: int) -> int:
    """Return exact integer floor basis-point rate ``(count * 10_000) // total``."""
    checked_total = _require_strict_int(total, "total", low=1)
    checked_count = _require_strict_int(count, "count", low=0, high=checked_total)
    return (checked_count * BPS_DENOM) // checked_total


def compute_rolling_architecture_recommendation(
    *,
    same_block_sample_count: int,
    same_block_companion_verdict_rate_bps: int,
    same_block_monolithic_curve_only_rate_bps: int,
    same_block_ekubo_hit_tick_cap_rate_bps: int,
    min_samples_for_recommendation: int = DEFAULT_MIN_SAMPLES_FOR_RECOMMENDATION,
    companion_majority_threshold_bps: int = DEFAULT_COMPANION_MAJORITY_THRESHOLD_BPS,
    ekubo_tick_cap_cliff_threshold_bps: int = DEFAULT_EKUBO_TICK_CAP_CLIFF_THRESHOLD_BPS,
    monolithic_curve_majority_threshold_bps: int = DEFAULT_MONOLITHIC_CURVE_MAJORITY_THRESHOLD_BPS,
) -> str:
    """Compute deterministic multi-block EIP-170 rolling architecture recommendation."""
    sb_count = _require_strict_int(same_block_sample_count, "same_block_sample_count", low=0)
    comp_bps = _require_strict_int(
        same_block_companion_verdict_rate_bps,
        "same_block_companion_verdict_rate_bps",
        low=0,
        high=BPS_DENOM,
    )
    mono_curve_bps = _require_strict_int(
        same_block_monolithic_curve_only_rate_bps,
        "same_block_monolithic_curve_only_rate_bps",
        low=0,
        high=BPS_DENOM,
    )
    tick_cap_bps = _require_strict_int(
        same_block_ekubo_hit_tick_cap_rate_bps,
        "same_block_ekubo_hit_tick_cap_rate_bps",
        low=0,
        high=BPS_DENOM,
    )
    min_samples = _require_strict_int(
        min_samples_for_recommendation,
        "min_samples_for_recommendation",
        low=MIN_SAMPLES,
        high=MAX_SAMPLES,
    )
    comp_thresh = _require_strict_int(
        companion_majority_threshold_bps,
        "companion_majority_threshold_bps",
        low=1,
        high=BPS_DENOM,
    )
    cliff_thresh = _require_strict_int(
        ekubo_tick_cap_cliff_threshold_bps,
        "ekubo_tick_cap_cliff_threshold_bps",
        low=1,
        high=BPS_DENOM,
    )
    mono_thresh = _require_strict_int(
        monolithic_curve_majority_threshold_bps,
        "monolithic_curve_majority_threshold_bps",
        low=1,
        high=BPS_DENOM,
    )

    if sb_count < min_samples:
        return REC_INSUFFICIENT_SAMPLES_CONTINUE_SHADOW
    if comp_bps >= comp_thresh or tick_cap_bps >= cliff_thresh:
        return REC_PRIORITIZE_COMPANION_TX3_FLUID_CURVE_EXECUTOR
    if mono_curve_bps + comp_bps >= mono_thresh:
        return REC_PRIORITIZE_MONOLITHIC_CURVE_ONLY_FIRST
    return REC_HOLD_DUAL_DEEP_2TX_INCUMBENT


def compute_monitor_binding_sha256(
    *,
    chain_id: int,
    monitor_capture_mode: str,
    source_eval_report_sha256s: Sequence[str],
    block_numbers: Sequence[int],
    block_hashes: Sequence[str],
    sample_sources: Sequence[str],
    min_samples_for_recommendation: int,
    companion_majority_threshold_bps: int,
    ekubo_tick_cap_cliff_threshold_bps: int,
    monolithic_curve_majority_threshold_bps: int,
    live_sample_offsets: Sequence[int] | None,
    live_head_block_number: int | None,
) -> str:
    """Compute canonical SHA-256 binding all ordered sample identities & regime thresholds."""
    payload = {
        "schema": TRI_DEEP_FLUID_MONITOR_SCHEMA,
        "chain_id": chain_id,
        "monitor_capture_mode": monitor_capture_mode,
        "source_eval_report_sha256s": list(source_eval_report_sha256s),
        "block_numbers": list(block_numbers),
        "block_hashes": list(block_hashes),
        "sample_sources": list(sample_sources),
        "min_samples_for_recommendation": min_samples_for_recommendation,
        "companion_majority_threshold_bps": companion_majority_threshold_bps,
        "ekubo_tick_cap_cliff_threshold_bps": ekubo_tick_cap_cliff_threshold_bps,
        "monolithic_curve_majority_threshold_bps": monolithic_curve_majority_threshold_bps,
        "live_sample_offsets": (None if live_sample_offsets is None else list(live_sample_offsets)),
        "live_head_block_number": live_head_block_number,
    }
    return sha256_hex(canonical_json(payload))


def seal_reth_tri_deep_fluid_monitor_report(body: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` to a tri-deep Fluid monitor report body."""
    if _contains_float(body):
        raise ValueError("cannot seal report containing floats")
    clean_body = {k: v for k, v in body.items() if k != "report_sha256"}
    return {**clean_body, "report_sha256": sha256_hex(canonical_json(clean_body))}


# ---------------------------------------------------------------------------
# Sample extraction & aggregation
# ---------------------------------------------------------------------------


def _extract_verified_sample_row(
    report: Mapping[str, Any],
    *,
    file_sha256: str | None,
    sample_source: str,
) -> dict[str, Any]:
    prov = report["provenance"]
    cap = report["capacity_diagnostics"]
    fluid = report["fluid_ladder_model"]
    curve = report["curve_ladder_model"]
    summary = report["summary"]

    return {
        "block_number": int(prov["cl_probe_block_number"]),
        "block_hash": str(prov["cl_probe_block_hash"]),
        "report_sha256": str(report["report_sha256"]),
        "file_sha256": file_sha256,
        "sample_source": sample_source,
        "eval_capture_mode": str(prov["capture_mode"]),
        "eval_rpc_requests_used": int(prov["rpc_requests_used"]),
        "same_block_all_four": bool(prov["same_block_all_four"]),
        "max_block_drift": int(prov["max_block_drift"]),
        "ekubo_eth_wsteth_capacity_wsteth_wei": str(
            cap["ekubo_eth_wsteth_max_fillable_wsteth_wei"]
        ),
        "ekubo_hit_tick_cap": bool(cap["ekubo_eth_wsteth_hit_tick_cap"]),
        "fluid_available_wsteth_wei": str(fluid["total_available_wsteth_wei"]),
        "curve_reth_reserve_wei": str(curve["reth_reserve_wei"]),
        "max_candidate_c_gain_wei": str(summary["max_candidate_c_gain_vs_incumbent_wei"]),
        "max_candidate_d_gain_wei": str(summary["max_candidate_d_gain_vs_incumbent_wei"]),
        "max_candidate_d_vs_c_gain_wei": str(summary["max_candidate_d_gain_vs_candidate_c_wei"]),
        "max_shared_first_hop_slippage_wei": str(summary["max_shared_first_hop_slippage_wei"]),
        "candidate_d_beats_c_cells": int(summary["cells_candidate_d_beats_candidate_c"]),
        "total_cells": int(summary["total_cells"]),
        "candidate_d_disjoint_pools_verified": bool(summary["candidate_d_disjoint_pools_verified"]),
        "eip170_architecture_verdict": str(summary["eip170_architecture_verdict"]),
    }


def _compute_verdict_bucket(samples: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    total = len(samples)
    if total == 0:
        return {
            "sample_count": 0,
            "keep_dual_deep_2tx_only_count": 0,
            "keep_dual_deep_2tx_only_rate_bps": 0,
            "monolithic_curve_only_without_fluid_count": 0,
            "monolithic_curve_only_without_fluid_rate_bps": 0,
            "evaluate_companion_tx3_fluid_curve_executor_count": 0,
            "evaluate_companion_tx3_fluid_curve_executor_rate_bps": 0,
            "evaluate_monolithic_if_margin_expanded_count": 0,
            "evaluate_monolithic_if_margin_expanded_rate_bps": 0,
            "ekubo_hit_tick_cap_count": 0,
            "ekubo_hit_tick_cap_rate_bps": 0,
            "samples_candidate_d_beats_c_count": 0,
            "samples_candidate_d_beats_c_rate_bps": 0,
        }

    keep_cnt = sum(
        1
        for s in samples
        if s["eip170_architecture_verdict"] == ARCH_VERDICT_KEEP_DUAL_DEEP_2TX_ONLY
    )
    mono_curve_cnt = sum(
        1
        for s in samples
        if s["eip170_architecture_verdict"] == ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID
    )
    companion_cnt = sum(
        1
        for s in samples
        if s["eip170_architecture_verdict"]
        == ARCH_VERDICT_EVALUATE_COMPANION_TX3_FLUID_CURVE_EXECUTOR
    )
    mono_exp_cnt = sum(
        1
        for s in samples
        if s["eip170_architecture_verdict"] == ARCH_VERDICT_EVALUATE_MONOLITHIC_IF_MARGIN_EXPANDED
    )
    tick_cap_cnt = sum(1 for s in samples if s["ekubo_hit_tick_cap"] is True)
    d_beats_c_cnt = sum(1 for s in samples if int(s["candidate_d_beats_c_cells"]) > 0)

    return {
        "sample_count": total,
        "keep_dual_deep_2tx_only_count": keep_cnt,
        "keep_dual_deep_2tx_only_rate_bps": compute_rate_bps(keep_cnt, total),
        "monolithic_curve_only_without_fluid_count": mono_curve_cnt,
        "monolithic_curve_only_without_fluid_rate_bps": compute_rate_bps(mono_curve_cnt, total),
        "evaluate_companion_tx3_fluid_curve_executor_count": companion_cnt,
        "evaluate_companion_tx3_fluid_curve_executor_rate_bps": compute_rate_bps(
            companion_cnt, total
        ),
        "evaluate_monolithic_if_margin_expanded_count": mono_exp_cnt,
        "evaluate_monolithic_if_margin_expanded_rate_bps": compute_rate_bps(mono_exp_cnt, total),
        "ekubo_hit_tick_cap_count": tick_cap_cnt,
        "ekubo_hit_tick_cap_rate_bps": compute_rate_bps(tick_cap_cnt, total),
        "samples_candidate_d_beats_c_count": d_beats_c_cnt,
        "samples_candidate_d_beats_c_rate_bps": compute_rate_bps(d_beats_c_cnt, total),
    }


def _compute_distributions(samples: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    total = len(samples)
    ek_min, ek_med, ek_max = compute_int_min_median_max(
        [int(str(s["ekubo_eth_wsteth_capacity_wsteth_wei"]), 10) for s in samples]
    )
    ek_cap_cnt = sum(1 for s in samples if s["ekubo_hit_tick_cap"] is True)

    fl_min, fl_med, fl_max = compute_int_min_median_max(
        [int(str(s["fluid_available_wsteth_wei"]), 10) for s in samples]
    )
    cv_min, cv_med, cv_max = compute_int_min_median_max(
        [int(str(s["curve_reth_reserve_wei"]), 10) for s in samples]
    )
    slip_min, slip_med, slip_max = compute_int_min_median_max(
        [int(str(s["max_shared_first_hop_slippage_wei"]), 10) for s in samples]
    )
    c_min, c_med, c_max = compute_int_min_median_max(
        [int(str(s["max_candidate_c_gain_wei"]), 10) for s in samples]
    )
    d_min, d_med, d_max = compute_int_min_median_max(
        [int(str(s["max_candidate_d_gain_wei"]), 10) for s in samples]
    )
    dvc_min, dvc_med, dvc_max = compute_int_min_median_max(
        [int(str(s["max_candidate_d_vs_c_gain_wei"]), 10) for s in samples]
    )
    beats_c_cnt = sum(1 for s in samples if int(s["candidate_d_beats_c_cells"]) > 0)

    return {
        "ekubo_eth_wsteth_capacity_min_wsteth_wei": str(ek_min),
        "ekubo_eth_wsteth_capacity_median_wsteth_wei": str(ek_med),
        "ekubo_eth_wsteth_capacity_max_wsteth_wei": str(ek_max),
        "ekubo_hit_tick_cap_count": ek_cap_cnt,
        "ekubo_hit_tick_cap_rate_bps": compute_rate_bps(ek_cap_cnt, total),
        "fluid_available_min_wsteth_wei": str(fl_min),
        "fluid_available_median_wsteth_wei": str(fl_med),
        "fluid_available_max_wsteth_wei": str(fl_max),
        "curve_reth_reserve_min_wei": str(cv_min),
        "curve_reth_reserve_median_wei": str(cv_med),
        "curve_reth_reserve_max_wei": str(cv_max),
        "shared_first_hop_slippage_min_wei": str(slip_min),
        "shared_first_hop_slippage_median_wei": str(slip_med),
        "shared_first_hop_slippage_max_wei": str(slip_max),
        "candidate_c_gain_min_wei": str(c_min),
        "candidate_c_gain_median_wei": str(c_med),
        "candidate_c_gain_max_wei": str(c_max),
        "candidate_d_gain_min_wei": str(d_min),
        "candidate_d_gain_median_wei": str(d_med),
        "candidate_d_gain_max_wei": str(d_max),
        "candidate_d_vs_c_gain_min_wei": str(dvc_min),
        "candidate_d_vs_c_gain_median_wei": str(dvc_med),
        "candidate_d_vs_c_gain_max_wei": str(dvc_max),
        "samples_candidate_d_beats_c_count": beats_c_cnt,
        "samples_candidate_d_beats_c_rate_bps": compute_rate_bps(beats_c_cnt, total),
    }


def _compute_rolling_decision_section(
    *,
    same_block_bucket: Mapping[str, int],
    cross_block_sample_count: int,
    min_samples_for_recommendation: int,
    companion_majority_threshold_bps: int,
    ekubo_tick_cap_cliff_threshold_bps: int,
    monolithic_curve_majority_threshold_bps: int,
) -> dict[str, Any]:
    sb_count = int(same_block_bucket["sample_count"])
    comp_bps = int(same_block_bucket["evaluate_companion_tx3_fluid_curve_executor_rate_bps"])
    mono_curve_bps = int(same_block_bucket["monolithic_curve_only_without_fluid_rate_bps"])
    tick_cap_bps = int(same_block_bucket["ekubo_hit_tick_cap_rate_bps"])
    combined_curve_bps = mono_curve_bps + comp_bps

    rec = compute_rolling_architecture_recommendation(
        same_block_sample_count=sb_count,
        same_block_companion_verdict_rate_bps=comp_bps,
        same_block_monolithic_curve_only_rate_bps=mono_curve_bps,
        same_block_ekubo_hit_tick_cap_rate_bps=tick_cap_bps,
        min_samples_for_recommendation=min_samples_for_recommendation,
        companion_majority_threshold_bps=companion_majority_threshold_bps,
        ekubo_tick_cap_cliff_threshold_bps=ekubo_tick_cap_cliff_threshold_bps,
        monolithic_curve_majority_threshold_bps=monolithic_curve_majority_threshold_bps,
    )

    enough_samples = sb_count >= min_samples_for_recommendation
    trig_comp_maj = enough_samples and comp_bps >= companion_majority_threshold_bps
    trig_tick_cliff = enough_samples and tick_cap_bps >= ekubo_tick_cap_cliff_threshold_bps
    trig_mono_curve = (
        enough_samples
        and not (trig_comp_maj or trig_tick_cliff)
        and combined_curve_bps >= monolithic_curve_majority_threshold_bps
    )

    return {
        "rolling_architecture_recommendation": rec,
        "same_block_sample_count": sb_count,
        "min_samples_for_recommendation": min_samples_for_recommendation,
        "companion_majority_threshold_bps": companion_majority_threshold_bps,
        "ekubo_tick_cap_cliff_threshold_bps": ekubo_tick_cap_cliff_threshold_bps,
        "monolithic_curve_majority_threshold_bps": monolithic_curve_majority_threshold_bps,
        "same_block_companion_verdict_rate_bps": comp_bps,
        "same_block_monolithic_curve_only_rate_bps": mono_curve_bps,
        "same_block_curve_plus_companion_rate_bps": combined_curve_bps,
        "same_block_ekubo_hit_tick_cap_rate_bps": tick_cap_bps,
        "triggered_by_companion_majority": trig_comp_maj,
        "triggered_by_ekubo_tick_cap_cliff": trig_tick_cliff,
        "triggered_by_monolithic_curve_majority": trig_mono_curve,
        "cross_block_samples_excluded_from_recommendation": cross_block_sample_count,
    }


def _normalize_live_offsets(
    offsets: Sequence[int] | None,
) -> list[int] | None:
    if offsets is None:
        return None
    if not offsets:
        raise ValueError("live_sample_offsets must be non-empty when provided")
    if len(offsets) > MAX_SAMPLES:
        raise ValueError(f"live_sample_offsets length exceeds maximum ({MAX_SAMPLES})")
    seen: set[int] = set()
    validated: list[int] = []
    for idx, val in enumerate(offsets):
        checked = _require_strict_int(val, f"live_sample_offsets[{idx}]", low=0)
        if checked in seen:
            raise ValueError(f"duplicate offset ({checked}) in live_sample_offsets")
        seen.add(checked)
        validated.append(checked)
    # Sort descending so head - offset maps strictly ascending in chronological block order.
    return sorted(validated, reverse=True)


def aggregate_reth_tri_deep_fluid_disjoint_reports(
    eval_reports: Sequence[Mapping[str, Any]],
    *,
    eval_file_sha256s: Sequence[str | None] | None = None,
    sample_sources: Sequence[str] | None = None,
    monitor_capture_mode: str | None = None,
    monitor_rpc_url_redacted: str | None = None,
    head_query_requests_used: int = 0,
    live_sample_offsets: Sequence[int] | None = None,
    live_head_block_number: int | None = None,
    min_samples_for_recommendation: int = DEFAULT_MIN_SAMPLES_FOR_RECOMMENDATION,
    companion_majority_threshold_bps: int = DEFAULT_COMPANION_MAJORITY_THRESHOLD_BPS,
    ekubo_tick_cap_cliff_threshold_bps: int = DEFAULT_EKUBO_TICK_CAP_CLIFF_THRESHOLD_BPS,
    monolithic_curve_majority_threshold_bps: int = DEFAULT_MONOLITHIC_CURVE_MAJORITY_THRESHOLD_BPS,
) -> dict[str, Any]:
    """Compose ``1..64`` verified ``oasis.reth-tri-deep-fluid-disjoint.v1`` reports into a monitor.

    Fail-closed on any unverified/tampered report, float, unlocked authority flag, duplicate
    ``report_sha256``, duplicate ``(cl_probe_block_number, cl_probe_block_hash)``, cross-block
    drift in live-captured samples, or non-strictly-increasing live block heights.
    """
    n_reports = len(eval_reports)
    if not (MIN_SAMPLES <= n_reports <= MAX_SAMPLES):
        raise ValueError(
            f"eval_reports count must be in {MIN_SAMPLES}..{MAX_SAMPLES}, got {n_reports}"
        )

    checked_min_samples = _require_strict_int(
        min_samples_for_recommendation,
        "min_samples_for_recommendation",
        low=MIN_SAMPLES,
        high=MAX_SAMPLES,
    )
    checked_comp_thresh = _require_strict_int(
        companion_majority_threshold_bps,
        "companion_majority_threshold_bps",
        low=1,
        high=BPS_DENOM,
    )
    checked_cliff_thresh = _require_strict_int(
        ekubo_tick_cap_cliff_threshold_bps,
        "ekubo_tick_cap_cliff_threshold_bps",
        low=1,
        high=BPS_DENOM,
    )
    checked_mono_thresh = _require_strict_int(
        monolithic_curve_majority_threshold_bps,
        "monolithic_curve_majority_threshold_bps",
        low=1,
        high=BPS_DENOM,
    )
    checked_head_reqs = _require_strict_int(
        head_query_requests_used,
        "head_query_requests_used",
        low=0,
    )
    normalized_offsets = _normalize_live_offsets(live_sample_offsets)
    checked_head_block: int | None = None
    if live_head_block_number is not None:
        checked_head_block = _require_strict_int(
            live_head_block_number, "live_head_block_number", low=1
        )

    if (normalized_offsets is None) != (checked_head_block is None):
        raise ValueError(
            "live_sample_offsets and live_head_block_number must both be provided or both be None"
        )

    if eval_file_sha256s is not None:
        if len(eval_file_sha256s) != n_reports:
            raise ValueError(
                f"eval_file_sha256s length ({len(eval_file_sha256s)}) != eval_reports ({n_reports})"
            )
        validated_fshas: list[str | None] = [
            _require_opt_sha256(val, f"eval_file_sha256s[{idx}]")
            for idx, val in enumerate(eval_file_sha256s)
        ]
    else:
        validated_fshas = [None] * n_reports

    if monitor_capture_mode is not None and (
        type(monitor_capture_mode) is not str
        or monitor_capture_mode not in VALID_MONITOR_CAPTURE_MODES
    ):
        raise ValueError(
            f"monitor_capture_mode must be one of {sorted(VALID_MONITOR_CAPTURE_MODES)}, "
            f"got {monitor_capture_mode!r}"
        )

    resolved_sources: list[str]
    if sample_sources is not None:
        if len(sample_sources) != n_reports:
            raise ValueError(
                f"sample_sources length ({len(sample_sources)}) != eval_reports ({n_reports})"
            )
        resolved_sources = []
        for idx, src in enumerate(sample_sources):
            if type(src) is not str or src not in VALID_SAMPLE_SOURCES:
                raise ValueError(
                    f"sample_sources[{idx}] must be one of {sorted(VALID_SAMPLE_SOURCES)}, "
                    f"got {src!r}"
                )
            resolved_sources.append(src)
    elif monitor_capture_mode == MONITOR_CAPTURE_MODE_LIVE:
        resolved_sources = [SAMPLE_SOURCE_LIVE] * n_reports
    elif monitor_capture_mode == MONITOR_CAPTURE_MODE_MIXED:
        raise ValueError("sample_sources is required when monitor_capture_mode is mixed")
    else:
        resolved_sources = [SAMPLE_SOURCE_OFFLINE] * n_reports

    existing_count = sum(1 for src in resolved_sources if src == SAMPLE_SOURCE_OFFLINE)
    live_count = n_reports - existing_count

    inferred_mode: str
    if live_count == 0:
        inferred_mode = MONITOR_CAPTURE_MODE_OFFLINE
    elif existing_count == 0:
        inferred_mode = MONITOR_CAPTURE_MODE_LIVE
    else:
        inferred_mode = MONITOR_CAPTURE_MODE_MIXED

    resolved_mode = inferred_mode if monitor_capture_mode is None else monitor_capture_mode
    if resolved_mode != inferred_mode:
        raise ValueError(
            f"monitor_capture_mode ({resolved_mode!r}) disagrees with sample sources "
            f"(existing={existing_count}, live={live_count} -> {inferred_mode!r})"
        )

    if resolved_mode == MONITOR_CAPTURE_MODE_OFFLINE:
        if monitor_rpc_url_redacted is not None:
            raise ValueError("monitor_rpc_url_redacted must be None in offline_eval_reports mode")
        if checked_head_reqs != 0:
            raise ValueError("head_query_requests_used must be 0 in offline_eval_reports mode")
        if normalized_offsets is not None or checked_head_block is not None:
            raise ValueError(
                "live_sample_offsets and live_head_block_number must be None in offline mode"
            )
    else:
        if not _is_valid_redacted_https_url(monitor_rpc_url_redacted):
            raise ValueError(
                "monitor_rpc_url_redacted must be a valid redacted plain HTTPS URL in live/mixed"
            )
        if normalized_offsets is not None:
            if len(normalized_offsets) != live_count:
                raise ValueError(
                    f"live_sample_offsets length ({len(normalized_offsets)}) != "
                    f"live_captured_eval_count ({live_count})"
                )
            if checked_head_reqs != HEAD_QUERY_RPCS:
                raise ValueError(
                    f"head_query_requests_used must be {HEAD_QUERY_RPCS} when "
                    f"live_sample_offsets is set, got {checked_head_reqs}"
                )

    # Verify every input report fail-closed and enforce uniqueness before sorting.
    extracted: list[dict[str, Any]] = []
    seen_report_shas: set[str] = set()
    seen_block_bindings: set[tuple[int, str]] = set()
    seen_live_block_numbers: set[int] = set()

    for idx, (doc, fsha, src) in enumerate(
        zip(eval_reports, validated_fshas, resolved_sources, strict=True)
    ):
        if not verify_reth_tri_deep_fluid_disjoint_report(doc):
            raise ValueError(
                f"eval_reports[{idx}] failed fail-closed verification against {SOURCE_EVAL_SCHEMA}"
            )
        row = _extract_verified_sample_row(doc, file_sha256=fsha, sample_source=src)
        rep_sha = str(row["report_sha256"])
        blk_num = int(row["block_number"])
        blk_hash = str(row["block_hash"])

        if rep_sha in seen_report_shas:
            raise ValueError(f"duplicate report_sha256 detected in eval_reports[{idx}]: {rep_sha}")
        if (blk_num, blk_hash) in seen_block_bindings:
            raise ValueError(
                f"duplicate (cl_probe_block_number, cl_probe_block_hash) detected in "
                f"eval_reports[{idx}]: ({blk_num}, {blk_hash})"
            )

        if src == SAMPLE_SOURCE_LIVE:
            if row["eval_capture_mode"] != CAPTURE_MODE_LIVE_SAME_BLOCK:
                raise ValueError(
                    f"live-captured eval_reports[{idx}] must have capture_mode="
                    f"{CAPTURE_MODE_LIVE_SAME_BLOCK!r}"
                )
            if row["same_block_all_four"] is not True or int(row["max_block_drift"]) != 0:
                raise ValueError(
                    f"live-captured eval_reports[{idx}] must enforce same_block_all_four=True "
                    f"and max_block_drift=0"
                )
            if blk_num in seen_live_block_numbers:
                raise ValueError(
                    f"duplicate live-sampled block_number ({blk_num}) in eval_reports[{idx}]"
                )
            seen_live_block_numbers.add(blk_num)

        seen_report_shas.add(rep_sha)
        seen_block_bindings.add((blk_num, blk_hash))
        extracted.append(row)

    # Order chronologically ascending by (block_number, block_hash, report_sha256).
    extracted.sort(
        key=lambda r: (int(r["block_number"]), str(r["block_hash"]), str(r["report_sha256"]))
    )

    if normalized_offsets is not None and checked_head_block is not None:
        expected_live_blocks = sorted(checked_head_block - off for off in normalized_offsets)
        if expected_live_blocks[0] < 1:
            raise ValueError("live_sample_offsets produce a non-positive block number")
        actual_live_blocks = [
            int(r["block_number"]) for r in extracted if r["sample_source"] == SAMPLE_SOURCE_LIVE
        ]
        if actual_live_blocks != expected_live_blocks:
            raise ValueError(
                f"live-captured block numbers {actual_live_blocks} != expected from "
                f"live_head_block_number - live_sample_offsets ({expected_live_blocks})"
            )

    strictly_increasing_blocks = all(
        int(extracted[i]["block_number"]) < int(extracted[i + 1]["block_number"])
        for i in range(n_reports - 1)
    )
    if resolved_mode == MONITOR_CAPTURE_MODE_LIVE and not strictly_increasing_blocks:
        raise ValueError("live_multi_block mode requires strictly increasing block numbers")

    same_block_rows = [r for r in extracted if r["same_block_all_four"] is True]
    same_block_count = len(same_block_rows)
    cross_block_count = n_reports - same_block_count

    first_blk = int(extracted[0]["block_number"])
    last_blk = int(extracted[-1]["block_number"])
    block_span = last_blk - first_blk
    max_observed_drift = max(int(r["max_block_drift"]) for r in extracted)

    live_capture_reqs = sum(
        int(r["eval_rpc_requests_used"])
        for r in extracted
        if r["sample_source"] == SAMPLE_SOURCE_LIVE
    )
    total_monitor_reqs = checked_head_reqs + live_capture_reqs

    distributions = _compute_distributions(extracted)
    all_bucket = _compute_verdict_bucket(extracted)
    same_block_bucket = _compute_verdict_bucket(same_block_rows)
    verdict_breakdown: dict[str, Any] = {
        "all_samples": all_bucket,
        "same_block_only": same_block_bucket,
    }
    rolling_decision = _compute_rolling_decision_section(
        same_block_bucket=same_block_bucket,
        cross_block_sample_count=cross_block_count,
        min_samples_for_recommendation=checked_min_samples,
        companion_majority_threshold_bps=checked_comp_thresh,
        ekubo_tick_cap_cliff_threshold_bps=checked_cliff_thresh,
        monolithic_curve_majority_threshold_bps=checked_mono_thresh,
    )

    sorted_report_shas = [str(r["report_sha256"]) for r in extracted]
    sorted_file_shas: list[str | None] | None = (
        None if eval_file_sha256s is None else [r["file_sha256"] for r in extracted]
    )
    sorted_block_nums = [int(r["block_number"]) for r in extracted]
    sorted_block_hashes = [str(r["block_hash"]) for r in extracted]
    sorted_sample_sources = [str(r["sample_source"]) for r in extracted]

    binding_sha = compute_monitor_binding_sha256(
        chain_id=MAINNET_CHAIN_ID,
        monitor_capture_mode=resolved_mode,
        source_eval_report_sha256s=sorted_report_shas,
        block_numbers=sorted_block_nums,
        block_hashes=sorted_block_hashes,
        sample_sources=sorted_sample_sources,
        min_samples_for_recommendation=checked_min_samples,
        companion_majority_threshold_bps=checked_comp_thresh,
        ekubo_tick_cap_cliff_threshold_bps=checked_cliff_thresh,
        monolithic_curve_majority_threshold_bps=checked_mono_thresh,
        live_sample_offsets=normalized_offsets,
        live_head_block_number=checked_head_block,
    )

    provenance: dict[str, Any] = {
        "chain_id": MAINNET_CHAIN_ID,
        "monitor_capture_mode": resolved_mode,
        "monitor_rpc_url_redacted": monitor_rpc_url_redacted,
        "source_eval_schema": SOURCE_EVAL_SCHEMA,
        "source_eval_count": n_reports,
        "existing_eval_count": existing_count,
        "live_captured_eval_count": live_count,
        "head_query_requests_used": checked_head_reqs,
        "live_capture_requests_used": live_capture_reqs,
        "total_monitor_rpc_requests_used": total_monitor_reqs,
        "source_eval_report_sha256s": sorted_report_shas,
        "source_eval_file_sha256s": sorted_file_shas,
        "source_evals_digest_sha256": sha256_hex(canonical_json(sorted_report_shas)),
        "median_formula": MEDIAN_FORMULA,
        "rate_bps_formula": RATE_BPS_FORMULA,
        "recommendation_cohort": RECOMMENDATION_COHORT,
        "monitor_binding_sha256": binding_sha,
    }

    parameters: dict[str, Any] = {
        "min_samples_for_recommendation": checked_min_samples,
        "companion_majority_threshold_bps": checked_comp_thresh,
        "ekubo_tick_cap_cliff_threshold_bps": checked_cliff_thresh,
        "monolithic_curve_majority_threshold_bps": checked_mono_thresh,
        "live_sample_offsets": normalized_offsets,
        "live_head_block_number": checked_head_block,
    }

    window_summary: dict[str, Any] = {
        "sample_count": n_reports,
        "same_block_sample_count": same_block_count,
        "cross_block_sample_count": cross_block_count,
        "same_block_rate_bps": compute_rate_bps(same_block_count, n_reports),
        "first_block_number": first_blk,
        "last_block_number": last_blk,
        "block_span": block_span,
        "strictly_increasing_blocks": strictly_increasing_blocks,
        "max_observed_block_drift": max_observed_drift,
        "rolling_architecture_recommendation": str(
            rolling_decision["rolling_architecture_recommendation"]
        ),
        **_locked_non_authority_fields(),
    }

    live_rows = [r for r in extracted if r["sample_source"] == SAMPLE_SOURCE_LIVE]
    safety_invariants: dict[str, bool] = {
        "all_inputs_verified": True,
        "all_candidate_d_disjoint_pools_verified": all(
            r["candidate_d_disjoint_pools_verified"] is True for r in extracted
        ),
        "all_same_block_all_four": cross_block_count == 0,
        "all_live_samples_zero_drift": all(
            r["same_block_all_four"] is True and int(r["max_block_drift"]) == 0 for r in live_rows
        ),
        "unique_report_sha256s_verified": True,
        "unique_block_bindings_verified": True,
        "chronological_order_verified": True,
        "strictly_increasing_live_blocks_verified": all(
            int(live_rows[i]["block_number"]) < int(live_rows[i + 1]["block_number"])
            for i in range(len(live_rows) - 1)
        ),
        "zero_paid_rpc_verified": True,
        "all_non_authority_flags_locked": True,
    }

    body: dict[str, Any] = {
        "schema": TRI_DEEP_FLUID_MONITOR_SCHEMA,
        "disclaimer": DISCLAIMER,
        **_locked_non_authority_fields(),
        "provenance": provenance,
        "parameters": parameters,
        "window_summary": window_summary,
        "depth_and_regime_distributions": distributions,
        "verdict_breakdown": verdict_breakdown,
        "rolling_architecture_decision": rolling_decision,
        "safety_invariants": safety_invariants,
        "per_block_samples": extracted,
    }
    report = seal_reth_tri_deep_fluid_monitor_report(body)
    if not verify_reth_tri_deep_fluid_monitor_report(report):
        raise RuntimeError(
            "internal self-verification failed for tri-deep Fluid multi-block monitor report"
        )
    return report


# ---------------------------------------------------------------------------
# Fail-closed verifier (survives report_sha256 re-sealing)
# ---------------------------------------------------------------------------


def _verify_sample_row(row: object) -> bool:
    if not isinstance(row, Mapping) or set(row) != _SAMPLE_KEYS:
        return False
    if (
        not _is_pos_int(row["block_number"])
        or not _is_nonzero_lower_hash32(row["block_hash"])
        or not _is_sha256(row["report_sha256"])
        or not _is_opt_sha256(row["file_sha256"])
        or type(row["sample_source"]) is not str
        or row["sample_source"] not in VALID_SAMPLE_SOURCES
        or type(row["eval_capture_mode"]) is not str
        or row["eval_capture_mode"] not in CAPTURE_MODES
        or not _is_nonneg_int(row["eval_rpc_requests_used"])
        or type(row["same_block_all_four"]) is not bool
        or not _is_nonneg_int(row["max_block_drift"])
        or not _is_nonneg_dec_str(row["ekubo_eth_wsteth_capacity_wsteth_wei"])
        or type(row["ekubo_hit_tick_cap"]) is not bool
        or not _is_nonneg_dec_str(row["fluid_available_wsteth_wei"])
        or not _is_nonneg_dec_str(row["curve_reth_reserve_wei"])
        or not _is_signed_dec_str(row["max_candidate_c_gain_wei"])
        or not _is_signed_dec_str(row["max_candidate_d_gain_wei"])
        or not _is_signed_dec_str(row["max_candidate_d_vs_c_gain_wei"])
        or not _is_signed_dec_str(row["max_shared_first_hop_slippage_wei"])
        or not _is_nonneg_int(row["candidate_d_beats_c_cells"])
        or not _is_pos_int(row["total_cells"])
        or type(row["candidate_d_disjoint_pools_verified"]) is not bool
        or type(row["eip170_architecture_verdict"]) is not str
        or row["eip170_architecture_verdict"] not in VALID_ARCHITECTURE_VERDICTS
    ):
        return False

    if row["same_block_all_four"] is True and int(row["max_block_drift"]) != 0:
        return False

    if row["eval_capture_mode"] == CAPTURE_MODE_OFFLINE:
        if int(row["eval_rpc_requests_used"]) != 0:
            return False
    else:
        if (
            int(row["eval_rpc_requests_used"]) < 1
            or row["same_block_all_four"] is not True
            or int(row["max_block_drift"]) != 0
        ):
            return False

    if row["sample_source"] == SAMPLE_SOURCE_LIVE and (
        row["eval_capture_mode"] != CAPTURE_MODE_LIVE_SAME_BLOCK
        or row["same_block_all_four"] is not True
        or int(row["max_block_drift"]) != 0
    ):
        return False

    beats_c_cells = int(row["candidate_d_beats_c_cells"])
    total_cells = int(row["total_cells"])
    if beats_c_cells > total_cells:
        return False

    max_d_vs_c = int(str(row["max_candidate_d_vs_c_gain_wei"]), 10)
    return (beats_c_cells > 0) == (max_d_vs_c > 0)


def _verify_parameters_section(params: object) -> dict[str, Any] | None:
    if not isinstance(params, Mapping) or set(params) != _PARAMETERS_KEYS:
        return None
    min_samples = params["min_samples_for_recommendation"]
    comp_thresh = params["companion_majority_threshold_bps"]
    cliff_thresh = params["ekubo_tick_cap_cliff_threshold_bps"]
    mono_thresh = params["monolithic_curve_majority_threshold_bps"]
    live_offsets = params["live_sample_offsets"]
    live_head = params["live_head_block_number"]

    if (
        not _is_pos_int(min_samples)
        or not (MIN_SAMPLES <= min_samples <= MAX_SAMPLES)
        or not _is_pos_int(comp_thresh)
        or comp_thresh > BPS_DENOM
        or not _is_pos_int(cliff_thresh)
        or cliff_thresh > BPS_DENOM
        or not _is_pos_int(mono_thresh)
        or mono_thresh > BPS_DENOM
    ):
        return None

    if (live_offsets is None) != (live_head is None):
        return None

    parsed_offsets: list[int] | None = None
    if live_offsets is not None:
        if (
            not isinstance(live_offsets, list)
            or not (MIN_SAMPLES <= len(live_offsets) <= MAX_SAMPLES)
            or not _is_pos_int(live_head)
        ):
            return None
        parsed_offsets = []
        prev: int | None = None
        for val in live_offsets:
            if not _is_nonneg_int(val):
                return None
            # Must be strictly descending so head - offset is strictly ascending.
            if prev is not None and val >= prev:
                return None
            if int(live_head) - val < 1:
                return None
            parsed_offsets.append(val)
            prev = val

    return {
        "min_samples": int(min_samples),
        "comp_thresh": int(comp_thresh),
        "cliff_thresh": int(cliff_thresh),
        "mono_thresh": int(mono_thresh),
        "live_offsets": parsed_offsets,
        "live_head": None if live_head is None else int(live_head),
    }


def _verify_verdict_bucket(bucket: object, expected: Mapping[str, int]) -> bool:
    if not isinstance(bucket, Mapping) or set(bucket) != _VERDICT_BUCKET_KEYS:
        return False
    for k, exp_val in expected.items():
        val = bucket[k]
        if type(val) is not int or val != exp_val:
            return False
    count_sum = (
        int(bucket["keep_dual_deep_2tx_only_count"])
        + int(bucket["monolithic_curve_only_without_fluid_count"])
        + int(bucket["evaluate_companion_tx3_fluid_curve_executor_count"])
        + int(bucket["evaluate_monolithic_if_margin_expanded_count"])
    )
    return count_sum == int(bucket["sample_count"])


def verify_reth_tri_deep_fluid_monitor_report(report: object) -> bool:
    """Fail-closed pure-integer verification of a tri-deep Fluid monitor report."""
    if not isinstance(report, Mapping):
        return False
    if _contains_float(report) or _has_unlocked_nested_authority(report):
        return False
    if set(report) != _REPORT_KEYS:
        return False
    if (
        report["schema"] != TRI_DEEP_FLUID_MONITOR_SCHEMA
        or report["disclaimer"] != DISCLAIMER
        or type(report["rpc_cost_usd_micros"]) is not int
        or report["rpc_cost_usd_micros"] != 0
        or any(report[k] is not True for k in _TRUE_SHADOW_KEYS)
        or any(report[k] is not False for k in _FALSE_AUTHORITY_KEYS)
        or not _is_sha256(report["report_sha256"])
    ):
        return False

    body_no_sha = {k: v for k, v in report.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body_no_sha)) != report["report_sha256"]:
        return False

    params_meta = _verify_parameters_section(report["parameters"])
    if params_meta is None:
        return False

    samples = report["per_block_samples"]
    if not isinstance(samples, list) or not (MIN_SAMPLES <= len(samples) <= MAX_SAMPLES):
        return False

    seen_shas: set[str] = set()
    seen_bindings: set[tuple[int, str]] = set()
    prev_sort_key: tuple[int, str, str] | None = None
    live_rows: list[Mapping[str, Any]] = []

    for row in samples:
        if not _verify_sample_row(row):
            return False
        blk_num = int(row["block_number"])
        blk_hash = str(row["block_hash"])
        rep_sha = str(row["report_sha256"])
        if rep_sha in seen_shas or (blk_num, blk_hash) in seen_bindings:
            return False
        sort_key = (blk_num, blk_hash, rep_sha)
        if prev_sort_key is not None and sort_key <= prev_sort_key:
            return False
        seen_shas.add(rep_sha)
        seen_bindings.add((blk_num, blk_hash))
        prev_sort_key = sort_key
        if row["sample_source"] == SAMPLE_SOURCE_LIVE:
            live_rows.append(row)

    n_samples = len(samples)
    live_count = len(live_rows)
    existing_count = n_samples - live_count

    strictly_increasing_all = all(
        int(samples[i]["block_number"]) < int(samples[i + 1]["block_number"])
        for i in range(n_samples - 1)
    )
    strictly_increasing_live = all(
        int(live_rows[i]["block_number"]) < int(live_rows[i + 1]["block_number"])
        for i in range(live_count - 1)
    )
    if not strictly_increasing_live:
        return False

    if live_count == 0:
        expected_mode = MONITOR_CAPTURE_MODE_OFFLINE
    elif existing_count == 0:
        expected_mode = MONITOR_CAPTURE_MODE_LIVE
    else:
        expected_mode = MONITOR_CAPTURE_MODE_MIXED

    if expected_mode == MONITOR_CAPTURE_MODE_LIVE and not strictly_increasing_all:
        return False

    # Verify provenance section against exact sample rows & parameters.
    prov = report["provenance"]
    if not isinstance(prov, Mapping) or set(prov) != _PROVENANCE_KEYS:
        return False
    if (
        prov["chain_id"] != MAINNET_CHAIN_ID
        or type(prov["chain_id"]) is not int
        or prov["monitor_capture_mode"] != expected_mode
        or prov["source_eval_schema"] != SOURCE_EVAL_SCHEMA
        or type(prov["source_eval_count"]) is not int
        or prov["source_eval_count"] != n_samples
        or type(prov["existing_eval_count"]) is not int
        or prov["existing_eval_count"] != existing_count
        or type(prov["live_captured_eval_count"]) is not int
        or prov["live_captured_eval_count"] != live_count
        or not _is_nonneg_int(prov["head_query_requests_used"])
        or not _is_nonneg_int(prov["live_capture_requests_used"])
        or not _is_nonneg_int(prov["total_monitor_rpc_requests_used"])
        or prov["median_formula"] != MEDIAN_FORMULA
        or prov["rate_bps_formula"] != RATE_BPS_FORMULA
        or prov["recommendation_cohort"] != RECOMMENDATION_COHORT
    ):
        return False

    head_reqs = int(prov["head_query_requests_used"])
    expected_live_reqs = sum(int(r["eval_rpc_requests_used"]) for r in live_rows)
    if (
        int(prov["live_capture_requests_used"]) != expected_live_reqs
        or int(prov["total_monitor_rpc_requests_used"]) != head_reqs + expected_live_reqs
    ):
        return False

    live_offsets: list[int] | None = params_meta["live_offsets"]
    live_head: int | None = params_meta["live_head"]
    if expected_mode == MONITOR_CAPTURE_MODE_OFFLINE:
        if (
            prov["monitor_rpc_url_redacted"] is not None
            or head_reqs != 0
            or live_offsets is not None
            or live_head is not None
        ):
            return False
    else:
        if not _is_valid_redacted_https_url(prov["monitor_rpc_url_redacted"]):
            return False
        if live_offsets is not None and live_head is not None:
            if len(live_offsets) != live_count or head_reqs != HEAD_QUERY_RPCS:
                return False
            exp_live_blocks = [live_head - off for off in live_offsets]
            actual_live_blocks = [int(r["block_number"]) for r in live_rows]
            if actual_live_blocks != exp_live_blocks:
                return False

    sorted_shas = [str(r["report_sha256"]) for r in samples]
    if prov["source_eval_report_sha256s"] != sorted_shas or prov[
        "source_evals_digest_sha256"
    ] != sha256_hex(canonical_json(sorted_shas)):
        return False

    row_fshas = [r["file_sha256"] for r in samples]
    prov_fshas = prov["source_eval_file_sha256s"]
    if prov_fshas is None:
        if any(f is not None for f in row_fshas):
            return False
    else:
        if not isinstance(prov_fshas, list) or prov_fshas != row_fshas:
            return False

    expected_binding_sha = compute_monitor_binding_sha256(
        chain_id=MAINNET_CHAIN_ID,
        monitor_capture_mode=expected_mode,
        source_eval_report_sha256s=sorted_shas,
        block_numbers=[int(r["block_number"]) for r in samples],
        block_hashes=[str(r["block_hash"]) for r in samples],
        sample_sources=[str(r["sample_source"]) for r in samples],
        min_samples_for_recommendation=int(params_meta["min_samples"]),
        companion_majority_threshold_bps=int(params_meta["comp_thresh"]),
        ekubo_tick_cap_cliff_threshold_bps=int(params_meta["cliff_thresh"]),
        monolithic_curve_majority_threshold_bps=int(params_meta["mono_thresh"]),
        live_sample_offsets=live_offsets,
        live_head_block_number=live_head,
    )
    if prov["monitor_binding_sha256"] != expected_binding_sha:
        return False

    # Recompute exact distributions, verdict buckets, decision, window summary, safety invariants.
    expected_dists = _compute_distributions(samples)
    dists = report["depth_and_regime_distributions"]
    if (
        not isinstance(dists, Mapping)
        or set(dists) != _DISTRIBUTIONS_KEYS
        or dict(dists) != expected_dists
    ):
        return False
    # Strict type check on integer rate/count fields inside distributions (no bools!).
    for int_key in (
        "ekubo_hit_tick_cap_count",
        "ekubo_hit_tick_cap_rate_bps",
        "samples_candidate_d_beats_c_count",
        "samples_candidate_d_beats_c_rate_bps",
    ):
        if type(dists[int_key]) is not int:
            return False

    same_block_rows = [r for r in samples if r["same_block_all_four"] is True]
    same_block_count = len(same_block_rows)
    cross_block_count = n_samples - same_block_count

    expected_all_bucket = _compute_verdict_bucket(samples)
    expected_sb_bucket = _compute_verdict_bucket(same_block_rows)
    vb = report["verdict_breakdown"]
    if (
        not isinstance(vb, Mapping)
        or set(vb) != _VERDICT_BREAKDOWN_KEYS
        or not _verify_verdict_bucket(vb["all_samples"], expected_all_bucket)
        or not _verify_verdict_bucket(vb["same_block_only"], expected_sb_bucket)
    ):
        return False

    expected_decision = _compute_rolling_decision_section(
        same_block_bucket=expected_sb_bucket,
        cross_block_sample_count=cross_block_count,
        min_samples_for_recommendation=int(params_meta["min_samples"]),
        companion_majority_threshold_bps=int(params_meta["comp_thresh"]),
        ekubo_tick_cap_cliff_threshold_bps=int(params_meta["cliff_thresh"]),
        monolithic_curve_majority_threshold_bps=int(params_meta["mono_thresh"]),
    )
    decision = report["rolling_architecture_decision"]
    if (
        not isinstance(decision, Mapping)
        or set(decision) != _ROLLING_DECISION_KEYS
        or dict(decision) != expected_decision
        or decision["rolling_architecture_recommendation"] not in VALID_ROLLING_RECOMMENDATIONS
    ):
        return False
    for bool_key in (
        "triggered_by_companion_majority",
        "triggered_by_ekubo_tick_cap_cliff",
        "triggered_by_monolithic_curve_majority",
    ):
        if type(decision[bool_key]) is not bool:
            return False
    for int_key in (
        "same_block_sample_count",
        "min_samples_for_recommendation",
        "companion_majority_threshold_bps",
        "ekubo_tick_cap_cliff_threshold_bps",
        "monolithic_curve_majority_threshold_bps",
        "same_block_companion_verdict_rate_bps",
        "same_block_monolithic_curve_only_rate_bps",
        "same_block_curve_plus_companion_rate_bps",
        "same_block_ekubo_hit_tick_cap_rate_bps",
        "cross_block_samples_excluded_from_recommendation",
    ):
        if type(decision[int_key]) is not int:
            return False

    expected_window: dict[str, Any] = {
        "sample_count": n_samples,
        "same_block_sample_count": same_block_count,
        "cross_block_sample_count": cross_block_count,
        "same_block_rate_bps": compute_rate_bps(same_block_count, n_samples),
        "first_block_number": int(samples[0]["block_number"]),
        "last_block_number": int(samples[-1]["block_number"]),
        "block_span": int(samples[-1]["block_number"]) - int(samples[0]["block_number"]),
        "strictly_increasing_blocks": strictly_increasing_all,
        "max_observed_block_drift": max(int(r["max_block_drift"]) for r in samples),
        "rolling_architecture_recommendation": str(
            expected_decision["rolling_architecture_recommendation"]
        ),
        **_locked_non_authority_fields(),
    }
    window = report["window_summary"]
    if (
        not isinstance(window, Mapping)
        or set(window) != _WINDOW_SUMMARY_KEYS
        or dict(window) != expected_window
        or type(window["strictly_increasing_blocks"]) is not bool
        or type(window["rpc_cost_usd_micros"]) is not int
    ):
        return False
    for int_key in (
        "sample_count",
        "same_block_sample_count",
        "cross_block_sample_count",
        "same_block_rate_bps",
        "first_block_number",
        "last_block_number",
        "block_span",
        "max_observed_block_drift",
    ):
        if type(window[int_key]) is not int:
            return False

    expected_safety: dict[str, bool] = {
        "all_inputs_verified": True,
        "all_candidate_d_disjoint_pools_verified": all(
            r["candidate_d_disjoint_pools_verified"] is True for r in samples
        ),
        "all_same_block_all_four": cross_block_count == 0,
        "all_live_samples_zero_drift": all(
            r["same_block_all_four"] is True and int(r["max_block_drift"]) == 0 for r in live_rows
        ),
        "unique_report_sha256s_verified": True,
        "unique_block_bindings_verified": True,
        "chronological_order_verified": True,
        "strictly_increasing_live_blocks_verified": strictly_increasing_live,
        "zero_paid_rpc_verified": True,
        "all_non_authority_flags_locked": True,
    }
    safety = report["safety_invariants"]
    if not isinstance(safety, Mapping) or set(safety) != _SAFETY_INVARIANTS_KEYS:
        return False
    for k, exp_bool in expected_safety.items():
        if type(safety[k]) is not bool or safety[k] is not exp_bool:
            return False

    return True


# ---------------------------------------------------------------------------
# Zero-float pure-integer Markdown renderer
# ---------------------------------------------------------------------------


def _fmt_scaled_int(value: int, decimals: int, frac_digits: int, *, signed: bool = False) -> str:
    sign = ""
    mag = value
    if value < 0:
        sign = "-"
        mag = -value
    elif signed:
        sign = "+"
    scale = 10**decimals
    whole = mag // scale
    rem = mag % scale
    if frac_digits == 0:
        return f"{sign}{whole:,}"
    drop = decimals - frac_digits
    frac = rem // (10**drop) if drop >= 0 else rem * (10 ** (-drop))
    return f"{sign}{whole:,}.{frac:0{frac_digits}d}"


def _fmt_eth(wei: int, *, signed: bool = False) -> str:
    return f"{_fmt_scaled_int(wei, 18, 6, signed=signed)} ETH"


def _fmt_token(wei: int, symbol: str, frac_digits: int = 2) -> str:
    return f"{_fmt_scaled_int(wei, 18, frac_digits)} {symbol}"


def _fmt_pct_bps(bps: int) -> str:
    return f"{_fmt_scaled_int(bps, 2, 2)}% ({bps} bps)"


def render_reth_tri_deep_fluid_monitor_markdown(report: Mapping[str, Any]) -> str:
    """Render a verified ``oasis.reth-tri-deep-fluid-disjoint-monitor.v1`` report as Markdown."""
    if not verify_reth_tri_deep_fluid_monitor_report(report):
        raise ValueError(
            "cannot render Markdown for unverified tri-deep Fluid multi-block monitor report"
        )

    prov = report["provenance"]
    params = report["parameters"]
    win = report["window_summary"]
    dist = report["depth_and_regime_distributions"]
    vb_all = report["verdict_breakdown"]["all_samples"]
    vb_sb = report["verdict_breakdown"]["same_block_only"]
    dec = report["rolling_architecture_decision"]
    safety = report["safety_invariants"]
    samples: Sequence[Mapping[str, Any]] = report["per_block_samples"]

    comp_all_bps = _fmt_pct_bps(int(vb_all["evaluate_companion_tx3_fluid_curve_executor_rate_bps"]))
    comp_sb_bps = _fmt_pct_bps(int(vb_sb["evaluate_companion_tx3_fluid_curve_executor_rate_bps"]))
    ek_min_txt = _fmt_token(int(dist["ekubo_eth_wsteth_capacity_min_wsteth_wei"], 10), "wstETH")
    ek_med_txt = _fmt_token(int(dist["ekubo_eth_wsteth_capacity_median_wsteth_wei"], 10), "wstETH")
    ek_max_txt = _fmt_token(int(dist["ekubo_eth_wsteth_capacity_max_wsteth_wei"], 10), "wstETH")

    lines: list[str] = [
        "# Multi-Block Rolling Same-Block 4-Protocol Depth & EIP-170 Regime Monitor",
        "",
        f"> **Non-Authority Notice**: {report['disclaimer']}",
        "",
        "## 1. Window Summary & Provenance",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Schema | `{report['schema']}` |",
        f"| Source Eval Schema | `{prov['source_eval_schema']}` |",
        f"| Monitor Capture Mode | `{prov['monitor_capture_mode']}` |",
        (
            f"| Samples (Total / Same-Block / Cross-Block) | "
            f"`{win['sample_count']}` / `{win['same_block_sample_count']}` / "
            f"`{win['cross_block_sample_count']}` "
            f"({_fmt_pct_bps(int(win['same_block_rate_bps']))} same-block) |"
        ),
        (
            f"| Sources (Existing Offline / Live Captured) | "
            f"`{prov['existing_eval_count']}` / `{prov['live_captured_eval_count']}` |"
        ),
        (
            f"| Block Range & Span | `{win['first_block_number']:,}` .. "
            f"`{win['last_block_number']:,}` "
            f"(span `{win['block_span']:,}`, strictly increasing: "
            f"`{win['strictly_increasing_blocks']}`) |"
        ),
        f"| Max Observed Cross-Protocol Block Drift | `{win['max_observed_block_drift']}` |",
        (
            f"| Monitor RPC Requests Used (Head + Live Captures) | "
            f"`{prov['total_monitor_rpc_requests_used']}` "
            f"(`{prov['head_query_requests_used']}` + `{prov['live_capture_requests_used']}`) |"
        ),
        f"| RPC Cost (`USD micros`) | `{report['rpc_cost_usd_micros']}` |",
        (
            f"| Locked Non-Authority Flags | "
            f"`shadow_only={report['shadow_only']}`, "
            f"`observation_only={report['observation_only']}`, "
            f"`execution_eligible={report['execution_eligible']}`, "
            f"`release_permitted={report['release_permitted']}`, "
            f"`promotion_evaluated={report['promotion_evaluated']}`, "
            f"`counts_toward_direct_5bps_gate={report['counts_toward_direct_5bps_gate']}` |"
        ),
        f"| Report SHA-256 | `{report['report_sha256']}` |",
        f"| Monitor Binding SHA-256 | `{prov['monitor_binding_sha256']}` |",
        "",
        "## 2. Rolling EIP-170 Architecture Recommendation",
        "",
        f"- **Recommendation**: `{dec['rolling_architecture_recommendation']}`",
        (
            f"- **Same-Block Cohort**: `{dec['same_block_sample_count']}` samples "
            f"(minimum required: `{dec['min_samples_for_recommendation']}`, "
            f"cross-block excluded: `{dec['cross_block_samples_excluded_from_recommendation']}`)"
        ),
        (
            f"- **Companion-Tx3 Verdict Rate (Same-Block)**: "
            f"{_fmt_pct_bps(int(dec['same_block_companion_verdict_rate_bps']))} "
            f"(threshold `>= {dec['companion_majority_threshold_bps']} bps`, "
            f"triggered: `{dec['triggered_by_companion_majority']}`)"
        ),
        (
            f"- **Ekubo Tick-Cap Cliff Rate (Same-Block)**: "
            f"{_fmt_pct_bps(int(dec['same_block_ekubo_hit_tick_cap_rate_bps']))} "
            f"(threshold `>= {dec['ekubo_tick_cap_cliff_threshold_bps']} bps`, "
            f"triggered: `{dec['triggered_by_ekubo_tick_cap_cliff']}`)"
        ),
        (
            f"- **Monolithic Curve-Only + Companion Combined Rate (Same-Block)**: "
            f"{_fmt_pct_bps(int(dec['same_block_curve_plus_companion_rate_bps']))} "
            f"(threshold `>= {dec['monolithic_curve_majority_threshold_bps']} bps`, "
            f"triggered: `{dec['triggered_by_monolithic_curve_majority']}`)"
        ),
        "",
        "## 3. Out-of-Sample EIP-170 Verdict Breakdown",
        "",
        (
            "| EIP-170 Architecture Verdict | All Samples Count | All Samples Share | "
            "Same-Block Count | Same-Block Share |"
        ),
        "| --- | ---: | ---: | ---: | ---: |",
        (
            f"| `{ARCH_VERDICT_KEEP_DUAL_DEEP_2TX_ONLY}` | "
            f"{vb_all['keep_dual_deep_2tx_only_count']} | "
            f"{_fmt_pct_bps(int(vb_all['keep_dual_deep_2tx_only_rate_bps']))} | "
            f"{vb_sb['keep_dual_deep_2tx_only_count']} | "
            f"{_fmt_pct_bps(int(vb_sb['keep_dual_deep_2tx_only_rate_bps']))} |"
        ),
        (
            f"| `{ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID}` | "
            f"{vb_all['monolithic_curve_only_without_fluid_count']} | "
            f"{_fmt_pct_bps(int(vb_all['monolithic_curve_only_without_fluid_rate_bps']))} | "
            f"{vb_sb['monolithic_curve_only_without_fluid_count']} | "
            f"{_fmt_pct_bps(int(vb_sb['monolithic_curve_only_without_fluid_rate_bps']))} |"
        ),
        (
            f"| `{ARCH_VERDICT_EVALUATE_COMPANION_TX3_FLUID_CURVE_EXECUTOR}` | "
            f"{vb_all['evaluate_companion_tx3_fluid_curve_executor_count']} | "
            f"{comp_all_bps} | "
            f"{vb_sb['evaluate_companion_tx3_fluid_curve_executor_count']} | "
            f"{comp_sb_bps} |"
        ),
        (
            f"| `{ARCH_VERDICT_EVALUATE_MONOLITHIC_IF_MARGIN_EXPANDED}` | "
            f"{vb_all['evaluate_monolithic_if_margin_expanded_count']} | "
            f"{_fmt_pct_bps(int(vb_all['evaluate_monolithic_if_margin_expanded_rate_bps']))} | "
            f"{vb_sb['evaluate_monolithic_if_margin_expanded_count']} | "
            f"{_fmt_pct_bps(int(vb_sb['evaluate_monolithic_if_margin_expanded_rate_bps']))} |"
        ),
        "",
        "## 4. Pure-Integer Multi-Block Depth & Regime Distributions",
        "",
        "| Metric | Min | Lower Median | Max |",
        "| --- | ---: | ---: | ---: |",
        f"| Ekubo ETH/wstETH Capacity | {ek_min_txt} | {ek_med_txt} | {ek_max_txt} |",
        (
            f"| Fluid Pool #1 Available wstETH | "
            f"{_fmt_token(int(dist['fluid_available_min_wsteth_wei'], 10), 'wstETH')} | "
            f"{_fmt_token(int(dist['fluid_available_median_wsteth_wei'], 10), 'wstETH')} | "
            f"{_fmt_token(int(dist['fluid_available_max_wsteth_wei'], 10), 'wstETH')} |"
        ),
        (
            f"| Curve wstETH/rETH Reserve | "
            f"{_fmt_token(int(dist['curve_reth_reserve_min_wei'], 10), 'rETH')} | "
            f"{_fmt_token(int(dist['curve_reth_reserve_median_wei'], 10), 'rETH')} | "
            f"{_fmt_token(int(dist['curve_reth_reserve_max_wei'], 10), 'rETH')} |"
        ),
        (
            f"| Max Shared First-Hop Slippage | "
            f"{_fmt_eth(int(dist['shared_first_hop_slippage_min_wei'], 10), signed=True)} | "
            f"{_fmt_eth(int(dist['shared_first_hop_slippage_median_wei'], 10), signed=True)} | "
            f"{_fmt_eth(int(dist['shared_first_hop_slippage_max_wei'], 10), signed=True)} |"
        ),
        (
            f"| Max Candidate C Gain vs Incumbent A | "
            f"{_fmt_eth(int(dist['candidate_c_gain_min_wei'], 10), signed=True)} | "
            f"{_fmt_eth(int(dist['candidate_c_gain_median_wei'], 10), signed=True)} | "
            f"{_fmt_eth(int(dist['candidate_c_gain_max_wei'], 10), signed=True)} |"
        ),
        (
            f"| Max Candidate D Gain vs Incumbent A | "
            f"{_fmt_eth(int(dist['candidate_d_gain_min_wei'], 10), signed=True)} | "
            f"{_fmt_eth(int(dist['candidate_d_gain_median_wei'], 10), signed=True)} | "
            f"{_fmt_eth(int(dist['candidate_d_gain_max_wei'], 10), signed=True)} |"
        ),
        (
            f"| Max Candidate D Gain vs Candidate C | "
            f"{_fmt_eth(int(dist['candidate_d_vs_c_gain_min_wei'], 10), signed=True)} | "
            f"{_fmt_eth(int(dist['candidate_d_vs_c_gain_median_wei'], 10), signed=True)} | "
            f"{_fmt_eth(int(dist['candidate_d_vs_c_gain_max_wei'], 10), signed=True)} |"
        ),
        "",
        (
            f"- **Ekubo Tick-Cap Hit Frequency (All Samples)**: "
            f"`{dist['ekubo_hit_tick_cap_count']}/{win['sample_count']}` "
            f"({_fmt_pct_bps(int(dist['ekubo_hit_tick_cap_rate_bps']))})"
        ),
        (
            f"- **Samples Where Candidate D Beats C (All Samples)**: "
            f"`{dist['samples_candidate_d_beats_c_count']}/{win['sample_count']}` "
            f"({_fmt_pct_bps(int(dist['samples_candidate_d_beats_c_rate_bps']))})"
        ),
        (
            f"- **Safety Invariants**: "
            f"`all_inputs_verified={safety['all_inputs_verified']}`, "
            f"`all_candidate_d_disjoint_pools_verified="
            f"{safety['all_candidate_d_disjoint_pools_verified']}`, "
            f"`all_same_block_all_four={safety['all_same_block_all_four']}`, "
            f"`all_live_samples_zero_drift={safety['all_live_samples_zero_drift']}`"
        ),
        "",
        "## 5. Chronological Per-Block Telemetry",
        "",
        (
            "| Block | Hash | Source | Same-Block (Drift) | Ekubo Cap (Tick Cap) | "
            "Fluid Avail | Curve rETH | Max D vs C | Max Slippage | D>C Cells | EIP-170 Verdict |"
        ),
        "| ---: | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]

    for row in samples:
        blk = int(row["block_number"])
        h_short = str(row["block_hash"])[:10]
        src = str(row["sample_source"])
        sb_txt = f"{row['same_block_all_four']} ({row['max_block_drift']})"
        ek_txt = (
            f"{_fmt_token(int(str(row['ekubo_eth_wsteth_capacity_wsteth_wei']), 10), 'wstETH')} "
            f"({'CAP' if row['ekubo_hit_tick_cap'] else 'ok'})"
        )
        fl_txt = _fmt_token(int(str(row["fluid_available_wsteth_wei"]), 10), "wstETH")
        cv_txt = _fmt_token(int(str(row["curve_reth_reserve_wei"]), 10), "rETH")
        dvc_txt = _fmt_eth(int(str(row["max_candidate_d_vs_c_gain_wei"]), 10), signed=True)
        slip_txt = _fmt_eth(int(str(row["max_shared_first_hop_slippage_wei"]), 10), signed=True)
        cells_txt = f"{row['candidate_d_beats_c_cells']}/{row['total_cells']}"
        verdict_txt = str(row["eip170_architecture_verdict"])
        lines.append(
            f"| `{blk:,}` | `{h_short}` | `{src}` | `{sb_txt}` | {ek_txt} | "
            f"{fl_txt} | {cv_txt} | {dvc_txt} | {slip_txt} | `{cells_txt}` | `{verdict_txt}` |"
        )

    if params["live_sample_offsets"] is not None:
        lines.extend(
            [
                "",
                "## 6. Live Sampling Metadata",
                "",
                f"- **Live Head Block**: `{params['live_head_block_number']:,}`",
                f"- **Live Sample Offsets**: `{params['live_sample_offsets']}`",
                f"- **Redacted RPC URL**: `{prov['monitor_rpc_url_redacted']}`",
            ]
        )

    return "\n".join(lines) + "\n"
