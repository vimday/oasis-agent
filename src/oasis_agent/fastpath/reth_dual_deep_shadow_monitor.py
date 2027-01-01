"""Multi-block live 2-tx shadow rolling-window drift monitor & Osaka Anvil EVM parity verifier.

Aggregates ``1..64`` verified ``oasis.reth-dual-deep-2tx-shadow-bundle.v1`` reports across distinct
Ethereum Mainnet blocks (strictly ascending by ``block_number`` and apples-to-apples on identical
``surge_deposit_eth_wei``) into a canonically sealed ``oasis.reth-dual-deep-2tx-shadow-monitor.v1``
report, with optional sampled unmodified-bytecode Osaka Anvil EVM parity cross-checking against
verified ``oasis.reth-dual-deep-2tx-osaka-drill.v1`` reports.

Design & safety invariants:
- 100% pure Python ``int`` math and verification (ZERO ``float``, ZERO ``assert``).
- Strict JSON parser rejecting duplicate keys, floats, ``NaN``, and ``Infinity``.
- Re-verifies EVERY input shadow bundle via ``verify_dual_deep_2tx_shadow_bundle_report`` and EVERY
  optional Osaka drill via ``verify_input_dual_deep_2tx_drill_report`` (fail-closed on any
  tampered/corrupted input or mismatched ``block_hash``).
- Separates latency telemetry for ALL samples vs ``hotpath_only_samples``
  (``python_parity_verified == False``) using deterministic exact integer nearest-rank percentiles
  (``p50``, ``p95``, ``max``) so offline parity-checked samples never pollute true hot-path latency.
- Permanently locks ``shadow_only: True``, ``unsigned_only: True``,
  ``raw_signed_tx_present: False``, ``broadcast_attempted: False``, ``rpc_cost_usd_micros: 0``,
  ``execution_eligible: False``, ``release_permitted: False``, ``promotion_evaluated: False``, and
  ``counts_toward_direct_5bps_gate: False``.
- Sealed with canonical ``report_sha256`` and accompanied by a full fail-closed verifier
  ``verify_dual_deep_2tx_shadow_monitor_report`` plus zero-float Markdown renderer.
"""

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any, Final, NoReturn

from oasis_agent.fastpath.burn_competition import MAINNET_CHAIN_ID
from oasis_agent.fastpath.pbs_bundle import (
    ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
    ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
)
from oasis_agent.fastpath.reth_dual_deep_multiblock import (
    DRILL_SCHEMA,
    MEDIAN_FORMULA,
    WIN_RATE_BPS_FORMULA,
    compute_win_rate_bps,
    format_base_fee_gwei,
    format_fixed_decimal,
    integer_median,
    verify_input_dual_deep_2tx_drill_report,
)
from oasis_agent.fastpath.reth_dual_deep_multiblock import (
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX as DRILL_STRATEGY_DUAL_2TX,
)
from oasis_agent.fastpath.reth_dual_deep_multiblock import (
    STRATEGY_EKUBO_DIRECT_1TX as DRILL_STRATEGY_EKUBO_1TX,
)
from oasis_agent.fastpath.reth_dual_deep_multiblock import (
    STRATEGY_WSTETH_TWO_HOP_1TX as DRILL_STRATEGY_WSTETH_1TX,
)
from oasis_agent.fastpath.reth_dual_deep_shadow import (
    BRIBE_POLICY_NONE,
    BRIBE_POLICY_SINGLE_TX,
    BRIBE_POLICY_TX2_FULL,
    BRIBE_POLICY_TX2_SOLVENT_SPLIT,
    CAPTURE_MODE_LIVE_MULTICALL3,
    CAPTURE_MODE_OFFLINE,
    COMPUTE_BACKEND_RUST,
    DUAL_2TX_TOTAL_CALLDATA_BYTES,
    SHADOW_BUNDLE_SCHEMA,
    VALID_BRIBE_POLICIES,
    VALID_CAPTURE_MODES,
    VALID_COMPUTE_BACKENDS,
    verify_dual_deep_2tx_shadow_bundle_report,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    MAX_MIN_DUAL_LEG_RETH_WEI,
    MAX_PER_CROSSED_TICK_GAS,
    MIN_TX_GAS,
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
    STRATEGY_EKUBO_DIRECT_ONLY,
    STRATEGY_WSTETH_TWO_HOP_ONLY,
    WAD,
    WINNER_NONE_PROFITABLE,
)
from oasis_agent.models.common import canonical_json, sha256_hex

SHADOW_MONITOR_SCHEMA: Final[str] = "oasis.reth-dual-deep-2tx-shadow-monitor.v1"

MIN_SAMPLES: Final[int] = 1
MAX_SAMPLES: Final[int] = 64
BPS_DENOM: Final[int] = 10_000
GWEI: Final[int] = 10**9

DEFAULT_MAX_ANVIL_PARITY_DRIFT_BPS: Final[int] = 5
MAX_ALLOWED_PARITY_DRIFT_BPS: Final[int] = BPS_DENOM

MONITOR_CAPTURE_MODE_OFFLINE: Final[str] = "offline_bundles"
MONITOR_CAPTURE_MODE_LIVE: Final[str] = "live_rolling_window"
MONITOR_CAPTURE_MODE_MIXED: Final[str] = "mixed_offline_and_live"
VALID_MONITOR_CAPTURE_MODES: Final[frozenset[str]] = frozenset(
    {
        MONITOR_CAPTURE_MODE_OFFLINE,
        MONITOR_CAPTURE_MODE_LIVE,
        MONITOR_CAPTURE_MODE_MIXED,
    }
)

PARITY_STATUS_NOT_EVALUATED: Final[str] = "not_evaluated"
PARITY_STATUS_VERIFIED: Final[str] = "verified_within_threshold"
PARITY_STATUS_EXCEEDED: Final[str] = "drift_threshold_exceeded"
VALID_PARITY_STATUSES: Final[frozenset[str]] = frozenset(
    {
        PARITY_STATUS_NOT_EVALUATED,
        PARITY_STATUS_VERIFIED,
        PARITY_STATUS_EXCEEDED,
    }
)

PARITY_SCOPE_DUAL_2TX: Final[str] = "dual_2tx"
PARITY_SCOPE_SELECTED_ROUTE: Final[str] = "selected_route"
DEFAULT_PARITY_SCOPE: Final[str] = PARITY_SCOPE_DUAL_2TX
VALID_PARITY_SCOPES: Final[frozenset[str]] = frozenset(
    {
        PARITY_SCOPE_DUAL_2TX,
        PARITY_SCOPE_SELECTED_ROUTE,
    }
)

_OFFLINE_TO_DRILL_STRATEGY: Final[dict[str, str]] = {
    STRATEGY_EKUBO_DIRECT_ONLY: DRILL_STRATEGY_EKUBO_1TX,
    STRATEGY_WSTETH_TWO_HOP_ONLY: DRILL_STRATEGY_WSTETH_1TX,
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX: DRILL_STRATEGY_DUAL_2TX,
}
_VALID_EVM_SELECTED_PLANS: Final[frozenset[str]] = frozenset(
    {
        STRATEGY_EKUBO_DIRECT_ONLY,
        STRATEGY_WSTETH_TWO_HOP_ONLY,
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
        WINNER_NONE_PROFITABLE,
    }
)
# Exact deterministic tie-break rank matching reth_dual_deep_whale:
# ekubo_direct_only > wsteth_two_hop_only > dual_deep_sequential_2tx.
_SELECTED_PLAN_TIE_RANK: Final[dict[str, int]] = {
    STRATEGY_EKUBO_DIRECT_ONLY: 3,
    STRATEGY_WSTETH_TWO_HOP_ONLY: 2,
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX: 1,
}

PERCENTILE_FORMULA: Final[str] = "exact_integer_nearest_rank_ceil_p_times_n_over_100"
DRIFT_BPS_FORMULA: Final[str] = (
    "exact_integer_floor_drift_range_times_10000_over_positive_median_or_max"
)
PARITY_DRIFT_BPS_FORMULA: Final[str] = "exact_integer_ceil_abs_diff_times_10000_over_reference_wei"

DISCLAIMER: Final[str] = (
    "Read-only multi-block 2-tx dual-deep rETH burn shadow rolling-window drift monitor and "
    "sampled unmodified-bytecode Osaka Anvil EVM parity cross-checker. Aggregates unsigned, "
    "zero-key, zero-broadcast shadow bundles with pure integer accounting and USD 0 RPC cost. "
    "Carries ZERO signing, broadcast, capital, deployment, promotion, or release authority."
)

_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_ZERO_HASH32: Final[str] = "0x" + "0" * 64

_AUTHORITY_FLAG_KEYS: Final[tuple[str, ...]] = (
    "execution_eligible",
    "release_permitted",
    "promotion_evaluated",
    "counts_toward_direct_5bps_gate",
)

_SHADOW_LOCK_FLAGS: Final[dict[str, bool]] = {
    "shadow_only": True,
    "unsigned_only": True,
    "raw_signed_tx_present": False,
    "broadcast_attempted": False,
    "execution_eligible": False,
    "release_permitted": False,
    "promotion_evaluated": False,
    "counts_toward_direct_5bps_gate": False,
}

_TELEMETRY_METRIC_KEYS: Final[tuple[str, ...]] = (
    "rust_plan_us",
    "ledger_admit_us",
    "calldata_encode_us",
    "total_compute_us",
)

_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "disclaimer",
        "rpc_cost_usd_micros",
        *_SHADOW_LOCK_FLAGS.keys(),
        "provenance",
        "window_summary",
        "drift_metrics",
        "latency_telemetry",
        "safety_invariants",
        "osaka_anvil_parity",
        "per_block_samples",
        "report_sha256",
    }
)

_PROVENANCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "chain_id",
        "monitor_capture_mode",
        "monitor_rpc_url_redacted",
        "source_bundle_schema",
        "source_bundle_count",
        "source_bundle_sha256s",
        "source_bundle_file_sha256s",
        "source_bundles_digest_sha256",
        "bundle_calldatas_digest_sha256",
        "source_osaka_drill_schema",
        "source_osaka_drill_count",
        "source_osaka_drill_sha256s",
        "source_osaka_drill_file_sha256s",
        "source_osaka_drills_digest_sha256",
        "surge_deposit_eth_wei",
        "median_formula",
        "percentile_formula",
        "win_rate_bps_formula",
        "drift_bps_formula",
        "parity_drift_bps_formula",
    }
)

_WINDOW_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "sample_count",
        "min_block_number",
        "max_block_number",
        "block_span",
        "surge_deposit_eth_wei",
        "bundle_capture_requests_used",
        "head_query_requests_used",
        "total_capture_requests_used",
        "rpc_cost_usd_micros",
        "dual_2tx_selected_count",
        "ekubo_only_selected_count",
        "wsteth_only_selected_count",
        "other_or_none_selected_count",
        "dual_2tx_win_rate_bps",
        *_SHADOW_LOCK_FLAGS.keys(),
    }
)

_DRIFT_METRICS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "net_profit_wei",
        "gain_vs_incumbent_wei",
        "ekubo_share_bps",
        "base_fee_wei",
        "exchange_rate_wad",
    }
)
_NET_PROFIT_DRIFT_KEYS: Final[frozenset[str]] = frozenset(
    {"min", "median", "max", "drift_range_wei", "drift_bps", "drift_bps_of_surge"}
)
_GAIN_DRIFT_KEYS: Final[frozenset[str]] = frozenset({"min", "median", "max", "drift_range_wei"})
_EKUBO_SHARE_DRIFT_KEYS: Final[frozenset[str]] = frozenset({"min", "median", "max", "drift_bps"})
_BASE_FEE_DRIFT_KEYS: Final[frozenset[str]] = frozenset({"min", "median", "max", "drift_range_wei"})
_EXCHANGE_RATE_DRIFT_KEYS: Final[frozenset[str]] = frozenset(
    {"min", "max", "drift_range_wad", "regime_count", "distinct_exchange_rates_wad"}
)

_LATENCY_TELEMETRY_KEYS: Final[frozenset[str]] = frozenset(
    {"all_samples", "hotpath_only_samples", "parity_verified_sample_count"}
)
_LATENCY_BUCKET_KEYS: Final[frozenset[str]] = frozenset({"sample_count", *_TELEMETRY_METRIC_KEYS})
_PERCENTILE_STATS_KEYS: Final[frozenset[str]] = frozenset({"min", "p50", "p95", "max"})

_SAFETY_INVARIANTS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "all_disjoint_pools_verified",
        "all_anti_self_bid_passed",
        "total_self_bid_collisions_admitted",
        "all_unsigned_only",
        "any_raw_signed_tx_present",
        "any_broadcast_attempted",
        "all_same_block_verified",
        "all_rpc_cost_zero",
        "all_safety_invariants_passed",
    }
)

_PARITY_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "supplied_drill_count",
        "matched_block_count",
        "unmatched_drill_count",
        "unmatched_drill_block_numbers",
        "max_anvil_parity_drift_bps",
        "all_matched_within_drift_threshold",
        "parity_status",
        "max_observed_abs_diff_wei",
        "max_observed_abs_diff_bps_of_surge",
        "max_observed_abs_diff_bps_of_evm_profit",
        "matched_checks",
    }
)

_PARITY_SUMMARY_KEYS_SELECTED_ROUTE: Final[frozenset[str]] = frozenset(
    {
        *_PARITY_SUMMARY_KEYS,
        "parity_scope",
        "all_matched_winner_agreed",
        "winner_agreement_count",
        "max_observed_selected_route_abs_diff_wei",
        "max_observed_selected_route_abs_diff_bps_of_surge",
        "max_observed_selected_route_abs_diff_bps_of_evm_profit",
    }
)

_PARITY_CHECK_KEYS: Final[frozenset[str]] = frozenset(
    {
        "block_number",
        "block_hash",
        "surge_deposit_eth_wei",
        "effective_base_fee_wei",
        "source_bundle_sha256",
        "source_drill_sha256",
        "source_drill_file_sha256",
        "evm_hardfork",
        "evm_anvil_backend",
        "drill_surge_id",
        "drill_exchange_rate_wad",
        "exchange_rate_matched",
        "offline_selected_plan",
        "offline_net_profit_wei",
        "offline_ekubo_share_bps",
        "offline_sequential_2tx_gas",
        "evm_dual_2tx_executed",
        "evm_gross_profit_wei",
        "evm_combined_gas_used",
        "evm_net_profit_wei",
        "evm_ekubo_share_bps",
        "evm_zero_wei_residuals",
        "evm_pool_disjointness_verified",
        "evm_same_block_verified",
        "net_profit_diff_wei",
        "abs_diff_wei",
        "abs_diff_bps_of_surge",
        "abs_diff_bps_of_evm_profit",
        "ekubo_share_diff_bps",
        "gas_diff",
        "within_drift_threshold",
    }
)

_PARITY_CHECK_KEYS_SELECTED_ROUTE: Final[frozenset[str]] = frozenset(
    {
        *_PARITY_CHECK_KEYS,
        "evm_selected_plan",
        "winner_agreement",
        "selected_route_offline_net_profit_wei",
        "selected_route_offline_gas",
        "selected_route_offline_calldata_bytes",
        "selected_route_evm_executed",
        "selected_route_evm_gross_profit_wei",
        "selected_route_evm_gas_used",
        "selected_route_evm_net_profit_wei",
        "selected_route_net_profit_diff_wei",
        "selected_route_abs_diff_wei",
        "selected_route_abs_diff_bps_of_surge",
        "selected_route_abs_diff_bps_of_evm_profit",
        "selected_route_gas_diff",
        "selected_route_within_drift_threshold",
    }
)

_SAMPLE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "block_number",
        "block_hash",
        "block_timestamp",
        "reference_timestamp",
        "effective_base_fee_wei",
        "exchange_rate_wad",
        "surge_deposit_eth_wei",
        "source_bundle_sha256",
        "source_bundle_file_sha256",
        "cl_probe_report_sha256",
        "wsteth_pools_report_sha256",
        "plan_sha256",
        "rust_result_sha256",
        "capture_mode",
        "capture_requests_used",
        "compute_backend",
        "rust_kernel_used",
        "python_parity_verified",
        "selected_plan",
        "dual_2tx_selected",
        "tx_count",
        "selected_net_profit_wei",
        "dual_2tx_net_profit_wei",
        "incumbent_single_tx_route",
        "incumbent_single_tx_net_profit_wei",
        "dual_2tx_gain_vs_incumbent_wei",
        "ekubo_share_bps",
        "wsteth_share_bps",
        "ekubo_reth_wei",
        "wsteth_reth_wei",
        "total_reth_wei",
        "policy_max_bribe_wei",
        "total_bribe_wei",
        "bribe_allocation_policy",
        "total_estimated_gas",
        "sequential_2tx_gas",
        "total_calldata_bytes",
        "tx_calldata_sha256s",
        "bundle_calldata_sha256",
        "same_block_verified",
        "disjoint_pools_verified",
        "anti_self_bid_passed",
        "self_bid_collisions_admitted",
        "unsigned_only",
        "raw_signed_tx_present",
        "broadcast_attempted",
        "rpc_cost_usd_micros",
        "telemetry",
    }
)
_SAMPLE_KEYS_DYNAMIC_TICK_GAS: Final[frozenset[str]] = frozenset(
    {
        *_SAMPLE_KEYS,
        "ekubo_per_crossed_tick_gas",
        "wsteth_per_crossed_tick_gas",
    }
)
_SAMPLE_KEYS_MIN_DUAL_LEG: Final[frozenset[str]] = frozenset(
    {
        *_SAMPLE_KEYS,
        "min_dual_leg_reth_wei",
    }
)
_SAMPLE_KEYS_DYNAMIC_TICK_GAS_AND_MIN_DUAL_LEG: Final[frozenset[str]] = frozenset(
    {
        *_SAMPLE_KEYS_DYNAMIC_TICK_GAS,
        "min_dual_leg_reth_wei",
    }
)
_VALID_SAMPLE_KEY_SETS: Final[tuple[frozenset[str], ...]] = (
    _SAMPLE_KEYS,
    _SAMPLE_KEYS_DYNAMIC_TICK_GAS,
    _SAMPLE_KEYS_MIN_DUAL_LEG,
    _SAMPLE_KEYS_DYNAMIC_TICK_GAS_AND_MIN_DUAL_LEG,
)


class StrictJsonError(ValueError):
    """Raised when JSON input contains floats, duplicate keys, or malformed tokens."""


# ---------------------------------------------------------------------------
# Strict JSON, pure-integer math & safety helpers
# ---------------------------------------------------------------------------


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for key, value in pairs:
        if key in out:
            raise StrictJsonError(f"duplicate JSON key: {key!r}")
        out[key] = value
    return out


def _reject_float_or_constant(token: str) -> NoReturn:
    raise StrictJsonError(f"floating-point or nonstandard JSON token rejected: {token!r}")


def strict_json_loads(raw: bytes | str) -> object:
    """Parse UTF-8 JSON while rejecting duplicate keys, floats, NaN, and Infinity."""
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        return json.loads(
            text,
            object_pairs_hook=_unique_pairs,
            parse_float=_reject_float_or_constant,
            parse_constant=_reject_float_or_constant,
        )
    except StrictJsonError:
        raise
    except (UnicodeDecodeError, ValueError, TypeError) as exc:
        raise StrictJsonError(f"invalid JSON: {type(exc).__name__}") from exc


def _require_strict_int(
    value: object,
    name: str,
    *,
    low: int | None = None,
    high: int | None = None,
) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a strict int, got {type(value).__name__}")
    if low is not None and value < low:
        raise ValueError(f"{name} must be >= {low}, got {value}")
    if high is not None and value > high:
        raise ValueError(f"{name} must be <= {high}, got {value}")
    return value


def _contains_float(value: object) -> bool:
    if type(value) is float:
        return True
    if isinstance(value, Mapping):
        return any(_contains_float(k) or _contains_float(v) for k, v in value.items())
    if isinstance(value, list | tuple):
        return any(_contains_float(item) for item in value)
    return False


def _has_unlocked_nested_authority(obj: object) -> bool:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if k in _AUTHORITY_FLAG_KEYS and v is not False:
                return True
            if _has_unlocked_nested_authority(v):
                return True
        return False
    if isinstance(obj, list | tuple):
        return any(_has_unlocked_nested_authority(item) for item in obj)
    return False


def _is_nonneg_int(value: object) -> bool:
    return type(value) is int and value >= 0


def _is_pos_int(value: object) -> bool:
    return type(value) is int and value >= 1


def _is_sha256(value: object) -> bool:
    return type(value) is str and _SHA256_RE.fullmatch(value) is not None


def _is_opt_sha256(value: object) -> bool:
    return value is None or _is_sha256(value)


def _is_nonzero_hash32(value: object) -> bool:
    return type(value) is str and _HASH32_RE.fullmatch(value) is not None and value != _ZERO_HASH32


def _ceil_div(numerator: int, denominator: int) -> int:
    num = _require_strict_int(numerator, "numerator", low=0)
    den = _require_strict_int(denominator, "denominator", low=1)
    if num == 0:
        return 0
    return (num + den - 1) // den


def integer_percentile(values: Sequence[int], percentile: int) -> int:
    """Exact deterministic integer nearest-rank percentile on a non-empty strict-int sequence.

    For sorted ascending sequence ``s`` of length ``n >= 1`` and integer ``p`` in ``1..100``:
    ``rank = ceil(p * n / 100) = (p * n + 99) // 100``, returning ``s[rank - 1]``.
    """
    if not values:
        raise ValueError("integer_percentile requires a non-empty sequence")
    pct = _require_strict_int(percentile, "percentile", low=1, high=100)
    ordered = sorted(_require_strict_int(v, f"values[{i}]") for i, v in enumerate(values))
    n = len(ordered)
    rank = (pct * n + 99) // 100
    return ordered[rank - 1]


def compute_latency_stats(values: Sequence[int]) -> dict[str, int]:
    """Compute exact integer ``min / p50 / p95 / max`` latency summary in microseconds."""
    if not values:
        raise ValueError("compute_latency_stats requires a non-empty sequence")
    ordered = sorted(_require_strict_int(v, f"values[{i}]", low=0) for i, v in enumerate(values))
    return {
        "min": ordered[0],
        "p50": integer_percentile(ordered, 50),
        "p95": integer_percentile(ordered, 95),
        "max": ordered[-1],
    }


def compute_profit_drift_bps(drift_range_wei: int, median_wei: int, max_wei: int) -> int:
    """Exact integer floor drift in bps relative to positive median (or positive max fallback)."""
    rng = _require_strict_int(drift_range_wei, "drift_range_wei", low=0)
    med = _require_strict_int(median_wei, "median_wei")
    hi = _require_strict_int(max_wei, "max_wei")
    if rng == 0:
        return 0
    if med > 0:
        return (rng * BPS_DENOM) // med
    if hi > 0:
        return (rng * BPS_DENOM) // hi
    return 0


def compute_parity_drift_bps(abs_diff_wei: int, reference_wei: int) -> int:
    """Exact conservative integer ceiling drift in bps: ``ceil(abs_diff * 10_000 / reference)``."""
    diff = _require_strict_int(abs_diff_wei, "abs_diff_wei", low=0)
    ref = _require_strict_int(reference_wei, "reference_wei", low=1)
    return _ceil_div(diff * BPS_DENOM, ref)


def _compute_latency_bucket(samples: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    count = len(samples)
    if count == 0:
        return {
            "sample_count": 0,
            "rust_plan_us": None,
            "ledger_admit_us": None,
            "calldata_encode_us": None,
            "total_compute_us": None,
        }
    return {
        "sample_count": count,
        "rust_plan_us": compute_latency_stats(
            [int(s["telemetry"]["rust_plan_us"]) for s in samples]
        ),
        "ledger_admit_us": compute_latency_stats(
            [int(s["telemetry"]["ledger_admit_us"]) for s in samples]
        ),
        "calldata_encode_us": compute_latency_stats(
            [int(s["telemetry"]["calldata_encode_us"]) for s in samples]
        ),
        "total_compute_us": compute_latency_stats(
            [int(s["telemetry"]["total_compute_us"]) for s in samples]
        ),
    }


def _extract_sample_record(
    bundle: Mapping[str, Any],
    *,
    file_sha256: str | None,
) -> dict[str, Any]:
    blk = bundle["block_binding"]
    prov = bundle["provenance"]
    params = bundle["parameters"]
    plan = bundle["plan"]
    ledger = bundle["anti_self_bid_ledger"]
    sb = bundle["shadow_bundle"]
    tel = bundle["telemetry"]

    txs = sb["transactions"]
    tx_calldata_shas = [str(tx["calldata_sha256"]) for tx in txs]
    selected_plan = str(plan["selected_plan"])
    dynamic_tick_gas = "ekubo_per_crossed_tick_gas" in params
    has_min_dual_leg = "min_dual_leg_reth_wei" in params
    effective_sequential_2tx_gas = (
        int(sb["total_estimated_gas"])
        if selected_plan == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
        else int(params["sequential_2tx_gas"])
    )

    sample: dict[str, Any] = {
        "block_number": int(blk["block_number"]),
        "block_hash": str(blk["block_hash"]),
        "block_timestamp": (
            None if blk["block_timestamp"] is None else int(blk["block_timestamp"])
        ),
        "reference_timestamp": int(blk["reference_timestamp"]),
        "effective_base_fee_wei": int(blk["effective_base_fee_wei"]),
        "exchange_rate_wad": int(blk["exchange_rate_wad"]),
        "surge_deposit_eth_wei": int(params["surge_deposit_eth_wei"]),
        "source_bundle_sha256": str(bundle["report_sha256"]),
        "source_bundle_file_sha256": file_sha256,
        "cl_probe_report_sha256": str(prov["cl_probe_report_sha256"]),
        "wsteth_pools_report_sha256": str(prov["wsteth_pools_report_sha256"]),
        "plan_sha256": str(prov["plan_sha256"]),
        "rust_result_sha256": str(prov["rust_result_sha256"]),
        "capture_mode": str(prov["capture_mode"]),
        "capture_requests_used": int(prov["capture_requests_used"]),
        "compute_backend": str(prov["compute_backend"]),
        "rust_kernel_used": bool(prov["rust_kernel_used"]),
        "python_parity_verified": bool(prov["python_parity_verified"]),
        "selected_plan": selected_plan,
        "dual_2tx_selected": selected_plan == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
        "tx_count": int(sb["tx_count"]),
        "selected_net_profit_wei": int(plan["selected_net_profit_wei"]),
        "dual_2tx_net_profit_wei": int(plan["dual_2tx_net_profit_wei"]),
        "incumbent_single_tx_route": str(plan["incumbent_single_tx_route"]),
        "incumbent_single_tx_net_profit_wei": int(plan["incumbent_single_tx_net_profit_wei"]),
        "dual_2tx_gain_vs_incumbent_wei": int(plan["dual_2tx_gain_vs_incumbent_wei"]),
        "ekubo_share_bps": int(plan["ekubo_share_bps"]),
        "wsteth_share_bps": int(plan["wsteth_share_bps"]),
        "ekubo_reth_wei": int(plan["ekubo_reth_wei"]),
        "wsteth_reth_wei": int(plan["wsteth_reth_wei"]),
        "total_reth_wei": int(plan["total_reth_wei"]),
        "policy_max_bribe_wei": int(sb["policy_max_bribe_wei"]),
        "total_bribe_wei": int(sb["total_bribe_wei"]),
        "bribe_allocation_policy": str(sb["bribe_allocation_policy"]),
        "total_estimated_gas": int(sb["total_estimated_gas"]),
        "sequential_2tx_gas": effective_sequential_2tx_gas,
        "total_calldata_bytes": int(sb["total_calldata_bytes"]),
        "tx_calldata_sha256s": tx_calldata_shas,
        "bundle_calldata_sha256": (
            None if sb["bundle_calldata_sha256"] is None else str(sb["bundle_calldata_sha256"])
        ),
        "same_block_verified": bool(blk["same_block_verified"]),
        "disjoint_pools_verified": bool(ledger["disjoint_pools_verified"]),
        "anti_self_bid_passed": bool(ledger["anti_self_bid_passed"]),
        "self_bid_collisions_admitted": int(ledger["self_bid_collisions_admitted"]),
        "unsigned_only": bool(bundle["unsigned_only"]),
        "raw_signed_tx_present": bool(bundle["raw_signed_tx_present"]),
        "broadcast_attempted": bool(bundle["broadcast_attempted"]),
        "rpc_cost_usd_micros": int(bundle["rpc_cost_usd_micros"]),
        "telemetry": {
            "rust_plan_us": int(tel["rust_plan_us"]),
            "ledger_admit_us": int(tel["ledger_admit_us"]),
            "calldata_encode_us": int(tel["calldata_encode_us"]),
            "total_compute_us": int(tel["total_compute_us"]),
        },
    }
    if dynamic_tick_gas:
        sample["ekubo_per_crossed_tick_gas"] = int(params["ekubo_per_crossed_tick_gas"])
        sample["wsteth_per_crossed_tick_gas"] = int(params["wsteth_per_crossed_tick_gas"])
    if has_min_dual_leg:
        sample["min_dual_leg_reth_wei"] = int(params["min_dual_leg_reth_wei"])
    return sample


def verify_osaka_drill_for_parity_scope(
    payload: object,
    *,
    parity_scope: str = DEFAULT_PARITY_SCOPE,
) -> bool:
    """Fail-closed Osaka drill verifier parameterized by ``parity_scope``.

    Under ``dual_2tx`` (default), requires ``all_invariants_passed=True`` (requiring an executed
    2-tx split). Under ``selected_route``, enforces cryptographic and structural verification plus
    ``all_surges_passed``, ``all_zero_wei_residuals``, and ``all_pool_disjointness_verified`` (and
    full 2-tx invariants whenever a 2-tx split executed), allowing small-size 1-tx Osaka drills
    where ``dual_deep_sequential_2tx`` was skipped as unfeasible.
    """
    if type(parity_scope) is not str or parity_scope not in VALID_PARITY_SCOPES:
        raise ValueError(
            f"parity_scope must be one of {sorted(VALID_PARITY_SCOPES)}, got {parity_scope!r}"
        )
    if parity_scope == PARITY_SCOPE_DUAL_2TX:
        return verify_input_dual_deep_2tx_drill_report(payload, require_all_invariants_passed=True)
    if not verify_input_dual_deep_2tx_drill_report(payload, require_all_invariants_passed=False):
        return False
    if not isinstance(payload, Mapping):
        return False
    summary = payload["summary"]
    if (
        payload["all_surges_passed"] is not True
        or summary["all_zero_wei_residuals"] is not True
        or summary["all_pool_disjointness_verified"] is not True
    ):
        return False
    if int(summary["dual_splits_executed_count"]) > 0:
        return bool(
            payload["all_invariants_passed"] is True
            and summary["all_same_block_verified"] is True
            and summary["all_two_tokens_burned_verified"] is True
        )
    return True


def _evaluate_osaka_strategy_at_base_fee(
    rec: Mapping[str, Any],
    *,
    is_dual_2tx: bool,
    effective_base_fee_wei: int,
) -> tuple[bool, int, int, int]:
    """Return ``(executed_and_passed, gross_wei, gas_used, net_wei)`` for one Osaka strategy."""
    executed = bool(rec["executed_on_fork"] is True and rec["passed"] is True)
    if not executed:
        return False, 0, 0, 0
    gross = int(rec["total_gross_profit_wei"], 10)
    gas_used = int(rec["combined_gas_used"]) if is_dual_2tx else int(rec["gas_used"])
    net = gross - gas_used * effective_base_fee_wei
    return True, gross, gas_used, net


def _select_evm_winner_plan(
    strategies: Mapping[str, Mapping[str, Any]],
    *,
    effective_base_fee_wei: int,
) -> tuple[str, dict[str, tuple[bool, int, int, int]]]:
    """Compute exact EVM winner across all 3 unmodified-bytecode Osaka strategies at ``bf``."""
    metrics_by_plan: dict[str, tuple[bool, int, int, int]] = {}
    profitable_plans: list[str] = []
    for offline_plan, drill_key in _OFFLINE_TO_DRILL_STRATEGY.items():
        executed, gross, gas_used, net = _evaluate_osaka_strategy_at_base_fee(
            strategies[drill_key],
            is_dual_2tx=(drill_key == DRILL_STRATEGY_DUAL_2TX),
            effective_base_fee_wei=effective_base_fee_wei,
        )
        metrics_by_plan[offline_plan] = (executed, gross, gas_used, net)
        if executed and net > 0:
            profitable_plans.append(offline_plan)

    if profitable_plans:
        evm_winner = max(
            profitable_plans,
            key=lambda name: (metrics_by_plan[name][3], _SELECTED_PLAN_TIE_RANK[name]),
        )
    else:
        evm_winner = WINNER_NONE_PROFITABLE
    return evm_winner, metrics_by_plan


def _evaluate_osaka_parity_checks(
    *,
    samples_by_block: Mapping[int, Mapping[str, Any]],
    surge_deposit_eth_wei: int,
    osaka_drills: Sequence[Mapping[str, Any]],
    drill_file_shas: Sequence[str | None],
    max_anvil_parity_drift_bps: int,
    parity_scope: str = DEFAULT_PARITY_SCOPE,
) -> tuple[dict[str, Any], list[str], list[str] | None]:
    """Cross-check verified Osaka Anvil drills against matching monitored shadow bundles."""
    if type(parity_scope) is not str or parity_scope not in VALID_PARITY_SCOPES:
        raise ValueError(
            f"parity_scope must be one of {sorted(VALID_PARITY_SCOPES)}, got {parity_scope!r}"
        )
    is_selected_route = parity_scope == PARITY_SCOPE_SELECTED_ROUTE

    seen_drill_blocks: set[int] = set()
    validated_drills: list[tuple[int, Mapping[str, Any], str | None]] = []

    for idx, (drill, fsha) in enumerate(zip(osaka_drills, drill_file_shas, strict=True)):
        if not verify_osaka_drill_for_parity_scope(drill, parity_scope=parity_scope):
            raise ValueError(f"osaka_drills[{idx}] failed fail-closed verification or invariants")
        prov = drill["fork_provenance"]
        drill_blk = int(prov["fork_block_number"])
        if drill_blk in seen_drill_blocks:
            raise ValueError(f"duplicate fork_block_number in osaka_drills: {drill_blk}")
        seen_drill_blocks.add(drill_blk)
        validated_drills.append((drill_blk, drill, fsha))

    validated_drills.sort(key=lambda item: item[0])

    matched_checks: list[dict[str, Any]] = []
    unmatched_blocks: list[int] = []
    drill_shas: list[str] = []
    sorted_drill_file_shas: list[str] = []

    for drill_blk, drill, fsha in validated_drills:
        prov = drill["fork_provenance"]
        drill_sha = str(drill["report_sha256"])
        drill_hash = str(prov["fork_block_hash"])
        drill_shas.append(drill_sha)
        if fsha is not None:
            sorted_drill_file_shas.append(fsha)

        sample = samples_by_block.get(drill_blk)
        if sample is None:
            unmatched_blocks.append(drill_blk)
            continue

        sample_hash = str(sample["block_hash"])
        if drill_hash != sample_hash:
            raise ValueError(
                f"osaka drill block_hash mismatch at block {drill_blk}: "
                f"drill={drill_hash} != shadow_bundle={sample_hash}"
            )

        matched_surge: Mapping[str, Any] | None = None
        for surge_rec in drill["per_surge_results"]:
            if int(surge_rec["synthetic_surge_deposit_eth_wei"], 10) == surge_deposit_eth_wei:
                matched_surge = surge_rec
                break
        if matched_surge is None:
            unmatched_blocks.append(drill_blk)
            continue

        du = matched_surge["strategies"][DRILL_STRATEGY_DUAL_2TX]
        effective_bf = int(sample["effective_base_fee_wei"])
        evm_executed = bool(du["executed_on_fork"] is True and du["passed"] is True)
        if evm_executed:
            evm_gross = int(du["total_gross_profit_wei"], 10)
            evm_gas = int(du["combined_gas_used"])
            evm_net = evm_gross - evm_gas * effective_bf
            evm_ek_bps = int(du["ekubo_share_bps"])
            evm_zero_res = bool(du["zero_wei_residuals"])
            evm_disjoint = bool(du["pool_disjointness_verified"])
            evm_same_blk = bool(du["same_block_verified"])
        else:
            evm_gross = 0
            evm_gas = 0
            evm_net = 0
            evm_ek_bps = 0
            evm_zero_res = False
            evm_disjoint = False
            evm_same_blk = False

        offline_selected_plan = str(sample["selected_plan"])
        offline_net = int(sample["dual_2tx_net_profit_wei"])
        offline_ek_bps = int(sample["ekubo_share_bps"])
        offline_gas = int(sample["sequential_2tx_gas"])

        net_diff = offline_net - evm_net
        abs_diff = abs(net_diff)
        abs_bps_surge = compute_parity_drift_bps(abs_diff, surge_deposit_eth_wei)
        abs_bps_evm: int | None = (
            compute_parity_drift_bps(abs_diff, evm_net) if evm_net > 0 else None
        )
        if evm_net > 0 and abs_bps_evm is not None:
            within_threshold = bool(
                abs_bps_surge <= max_anvil_parity_drift_bps
                and abs_bps_evm <= max_anvil_parity_drift_bps
            )
        else:
            within_threshold = bool(abs_diff == 0 and abs_bps_surge <= max_anvil_parity_drift_bps)

        drill_rate = int(prov["exchange_rate_wad"], 10)
        check_entry: dict[str, Any] = {
            "block_number": drill_blk,
            "block_hash": drill_hash,
            "surge_deposit_eth_wei": surge_deposit_eth_wei,
            "effective_base_fee_wei": effective_bf,
            "source_bundle_sha256": str(sample["source_bundle_sha256"]),
            "source_drill_sha256": drill_sha,
            "source_drill_file_sha256": fsha,
            "evm_hardfork": str(prov["hardfork"]),
            "evm_anvil_backend": str(prov["anvil_backend"]),
            "drill_surge_id": str(matched_surge["surge_id"]),
            "drill_exchange_rate_wad": drill_rate,
            "exchange_rate_matched": drill_rate == int(sample["exchange_rate_wad"]),
            "offline_selected_plan": offline_selected_plan,
            "offline_net_profit_wei": offline_net,
            "offline_ekubo_share_bps": offline_ek_bps,
            "offline_sequential_2tx_gas": offline_gas,
            "evm_dual_2tx_executed": evm_executed,
            "evm_gross_profit_wei": evm_gross,
            "evm_combined_gas_used": evm_gas,
            "evm_net_profit_wei": evm_net,
            "evm_ekubo_share_bps": evm_ek_bps,
            "evm_zero_wei_residuals": evm_zero_res,
            "evm_pool_disjointness_verified": evm_disjoint,
            "evm_same_block_verified": evm_same_blk,
            "net_profit_diff_wei": net_diff,
            "abs_diff_wei": abs_diff,
            "abs_diff_bps_of_surge": abs_bps_surge,
            "abs_diff_bps_of_evm_profit": abs_bps_evm,
            "ekubo_share_diff_bps": offline_ek_bps - evm_ek_bps,
            "gas_diff": offline_gas - evm_gas,
            "within_drift_threshold": within_threshold,
        }

        if is_selected_route:
            evm_selected_plan, metrics_by_plan = _select_evm_winner_plan(
                matched_surge["strategies"],
                effective_base_fee_wei=effective_bf,
            )
            winner_agreement = bool(offline_selected_plan == evm_selected_plan)
            sel_offline_net = int(sample["selected_net_profit_wei"])
            sel_offline_gas = int(sample["total_estimated_gas"])
            sel_offline_calldata = int(sample["total_calldata_bytes"])
            if offline_selected_plan in metrics_by_plan:
                sel_evm_exec, sel_evm_gross, sel_evm_gas, sel_evm_net = metrics_by_plan[
                    offline_selected_plan
                ]
            else:
                sel_evm_exec, sel_evm_gross, sel_evm_gas, sel_evm_net = False, 0, 0, 0

            sel_net_diff = sel_offline_net - sel_evm_net
            sel_abs_diff = abs(sel_net_diff)
            sel_abs_bps_surge = compute_parity_drift_bps(sel_abs_diff, surge_deposit_eth_wei)
            sel_abs_bps_evm: int | None = (
                compute_parity_drift_bps(sel_abs_diff, sel_evm_net) if sel_evm_net > 0 else None
            )
            if sel_evm_net > 0 and sel_abs_bps_evm is not None:
                sel_within_threshold = bool(
                    sel_abs_bps_surge <= max_anvil_parity_drift_bps
                    and sel_abs_bps_evm <= max_anvil_parity_drift_bps
                )
            else:
                sel_within_threshold = bool(
                    sel_abs_diff == 0 and sel_abs_bps_surge <= max_anvil_parity_drift_bps
                )

            check_entry.update(
                {
                    "evm_selected_plan": evm_selected_plan,
                    "winner_agreement": winner_agreement,
                    "selected_route_offline_net_profit_wei": sel_offline_net,
                    "selected_route_offline_gas": sel_offline_gas,
                    "selected_route_offline_calldata_bytes": sel_offline_calldata,
                    "selected_route_evm_executed": sel_evm_exec,
                    "selected_route_evm_gross_profit_wei": sel_evm_gross,
                    "selected_route_evm_gas_used": sel_evm_gas,
                    "selected_route_evm_net_profit_wei": sel_evm_net,
                    "selected_route_net_profit_diff_wei": sel_net_diff,
                    "selected_route_abs_diff_wei": sel_abs_diff,
                    "selected_route_abs_diff_bps_of_surge": sel_abs_bps_surge,
                    "selected_route_abs_diff_bps_of_evm_profit": sel_abs_bps_evm,
                    "selected_route_gas_diff": sel_offline_gas - sel_evm_gas,
                    "selected_route_within_drift_threshold": sel_within_threshold,
                }
            )

        matched_checks.append(check_entry)

    matched_count = len(matched_checks)
    if matched_count == 0:
        all_within = True
        parity_status = PARITY_STATUS_NOT_EVALUATED
        max_abs_diff_wei: int | None = None
        max_abs_bps_surge: int | None = None
        max_abs_bps_evm: int | None = None
    else:
        if is_selected_route:
            all_within = all(
                bool(c["selected_route_within_drift_threshold"]) and bool(c["winner_agreement"])
                for c in matched_checks
            )
        else:
            all_within = all(bool(c["within_drift_threshold"]) for c in matched_checks)
        parity_status = PARITY_STATUS_VERIFIED if all_within else PARITY_STATUS_EXCEEDED
        max_abs_diff_wei = max(int(c["abs_diff_wei"]) for c in matched_checks)
        max_abs_bps_surge = max(int(c["abs_diff_bps_of_surge"]) for c in matched_checks)
        evm_bps_vals = [
            int(c["abs_diff_bps_of_evm_profit"])
            for c in matched_checks
            if c["abs_diff_bps_of_evm_profit"] is not None
        ]
        max_abs_bps_evm = max(evm_bps_vals) if evm_bps_vals else None

    parity_summary: dict[str, Any] = {
        "supplied_drill_count": len(validated_drills),
        "matched_block_count": matched_count,
        "unmatched_drill_count": len(unmatched_blocks),
        "unmatched_drill_block_numbers": unmatched_blocks,
        "max_anvil_parity_drift_bps": max_anvil_parity_drift_bps,
        "all_matched_within_drift_threshold": all_within,
        "parity_status": parity_status,
        "max_observed_abs_diff_wei": max_abs_diff_wei,
        "max_observed_abs_diff_bps_of_surge": max_abs_bps_surge,
        "max_observed_abs_diff_bps_of_evm_profit": max_abs_bps_evm,
        "matched_checks": matched_checks,
    }
    if is_selected_route:
        if matched_count == 0:
            winner_agreed_count = 0
            all_winner_agreed = True
            max_sel_abs_wei: int | None = None
            max_sel_bps_surge: int | None = None
            max_sel_bps_evm: int | None = None
        else:
            winner_agreed_count = sum(1 for c in matched_checks if c["winner_agreement"] is True)
            all_winner_agreed = winner_agreed_count == matched_count
            max_sel_abs_wei = max(int(c["selected_route_abs_diff_wei"]) for c in matched_checks)
            max_sel_bps_surge = max(
                int(c["selected_route_abs_diff_bps_of_surge"]) for c in matched_checks
            )
            sel_evm_bps_vals = [
                int(c["selected_route_abs_diff_bps_of_evm_profit"])
                for c in matched_checks
                if c["selected_route_abs_diff_bps_of_evm_profit"] is not None
            ]
            max_sel_bps_evm = max(sel_evm_bps_vals) if sel_evm_bps_vals else None
        parity_summary.update(
            {
                "parity_scope": PARITY_SCOPE_SELECTED_ROUTE,
                "all_matched_winner_agreed": all_winner_agreed,
                "winner_agreement_count": winner_agreed_count,
                "max_observed_selected_route_abs_diff_wei": max_sel_abs_wei,
                "max_observed_selected_route_abs_diff_bps_of_surge": max_sel_bps_surge,
                "max_observed_selected_route_abs_diff_bps_of_evm_profit": max_sel_bps_evm,
            }
        )
    return (
        parity_summary,
        drill_shas,
        sorted_drill_file_shas or None,
    )


# ---------------------------------------------------------------------------
# Canonical sealing & rolling-window aggregator
# ---------------------------------------------------------------------------


def seal_dual_deep_2tx_shadow_monitor_report(body: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` to a shadow monitor report body (rejects floats)."""
    if not isinstance(body, Mapping):
        raise TypeError("report body must be a mapping")
    if "report_sha256" in body:
        raise ValueError("report body must not already contain report_sha256")
    if _contains_float(body):
        raise ValueError("shadow monitor report body must not contain floating-point values")
    if _has_unlocked_nested_authority(body):
        raise ValueError("shadow monitor report body contains unlocked authority flag")
    clean_body = dict(body)
    return {**clean_body, "report_sha256": sha256_hex(canonical_json(clean_body))}


def aggregate_dual_deep_2tx_shadow_bundles(
    bundles: Sequence[Mapping[str, Any]],
    *,
    osaka_drills: Sequence[Mapping[str, Any]] = (),
    max_anvil_parity_drift_bps: int = DEFAULT_MAX_ANVIL_PARITY_DRIFT_BPS,
    parity_scope: str = DEFAULT_PARITY_SCOPE,
    source_bundle_file_sha256s: Sequence[str] | None = None,
    source_osaka_drill_file_sha256s: Sequence[str] | None = None,
    monitor_capture_mode: str | None = None,
    head_query_requests_used: int = 0,
    monitor_rpc_url_redacted: str | None = None,
) -> dict[str, Any]:
    """Aggregate ``1..64`` verified distinct-block 2-tx shadow bundles + optional Osaka parity."""
    if isinstance(bundles, str | bytes | bytearray | Mapping) or not isinstance(bundles, Sequence):
        raise TypeError("bundles must be a sequence of verified shadow bundle mappings")
    if isinstance(osaka_drills, str | bytes | bytearray | Mapping) or not isinstance(
        osaka_drills, Sequence
    ):
        raise TypeError("osaka_drills must be a sequence of verified Osaka drill mappings")
    if type(parity_scope) is not str or parity_scope not in VALID_PARITY_SCOPES:
        raise ValueError(
            f"parity_scope must be one of {sorted(VALID_PARITY_SCOPES)}, got {parity_scope!r}"
        )

    n_bundles = len(bundles)
    if n_bundles < MIN_SAMPLES or n_bundles > MAX_SAMPLES:
        raise ValueError(
            f"bundles must contain between {MIN_SAMPLES} and {MAX_SAMPLES} reports, got {n_bundles}"
        )

    checked_max_drift_bps = _require_strict_int(
        max_anvil_parity_drift_bps,
        "max_anvil_parity_drift_bps",
        low=0,
        high=MAX_ALLOWED_PARITY_DRIFT_BPS,
    )
    checked_head_reqs = _require_strict_int(
        head_query_requests_used, "head_query_requests_used", low=0
    )
    if monitor_rpc_url_redacted is not None and (
        type(monitor_rpc_url_redacted) is not str or not monitor_rpc_url_redacted
    ):
        raise ValueError("monitor_rpc_url_redacted must be a non-empty string or None")

    validated_bundle_fshas: list[str | None]
    if source_bundle_file_sha256s is None:
        validated_bundle_fshas = [None] * n_bundles
    else:
        if isinstance(source_bundle_file_sha256s, str | bytes | bytearray) or not isinstance(
            source_bundle_file_sha256s, Sequence
        ):
            raise TypeError("source_bundle_file_sha256s must be a sequence of SHA-256 hex strings")
        if len(source_bundle_file_sha256s) != n_bundles:
            raise ValueError(
                f"source_bundle_file_sha256s length ({len(source_bundle_file_sha256s)}) "
                f"must match bundles length ({n_bundles})"
            )
        validated_bundle_fshas = []
        for idx, sha_val in enumerate(source_bundle_file_sha256s):
            if not _is_sha256(sha_val):
                raise ValueError(
                    f"source_bundle_file_sha256s[{idx}] must be a 64-char lowercase SHA-256"
                )
            validated_bundle_fshas.append(sha_val)

    n_drills = len(osaka_drills)
    validated_drill_fshas: list[str | None]
    if source_osaka_drill_file_sha256s is None:
        validated_drill_fshas = [None] * n_drills
    else:
        if isinstance(source_osaka_drill_file_sha256s, str | bytes | bytearray) or not isinstance(
            source_osaka_drill_file_sha256s, Sequence
        ):
            raise TypeError(
                "source_osaka_drill_file_sha256s must be a sequence of SHA-256 hex strings"
            )
        if len(source_osaka_drill_file_sha256s) != n_drills:
            raise ValueError(
                f"source_osaka_drill_file_sha256s length ({len(source_osaka_drill_file_sha256s)}) "
                f"must match osaka_drills length ({n_drills})"
            )
        validated_drill_fshas = []
        for idx, sha_val in enumerate(source_osaka_drill_file_sha256s):
            if not _is_sha256(sha_val):
                raise ValueError(
                    f"source_osaka_drill_file_sha256s[{idx}] must be a 64-char lowercase SHA-256"
                )
            validated_drill_fshas.append(sha_val)

    # 1. Fail-closed verification of EVERY input shadow bundle & cross-window consistency.
    extracted: list[dict[str, Any]] = []
    seen_blocks: set[int] = set()
    ref_surge_wei: int | None = None

    for idx, (bundle, fsha) in enumerate(zip(bundles, validated_bundle_fshas, strict=True)):
        if not verify_dual_deep_2tx_shadow_bundle_report(bundle):
            raise ValueError(f"bundles[{idx}] failed verify_dual_deep_2tx_shadow_bundle_report")

        sample = _extract_sample_record(bundle, file_sha256=fsha)
        blk_num = int(sample["block_number"])
        surge_wei = int(sample["surge_deposit_eth_wei"])

        if blk_num in seen_blocks:
            raise ValueError(f"duplicate block_number detected across shadow bundles: {blk_num}")
        seen_blocks.add(blk_num)

        if ref_surge_wei is None:
            ref_surge_wei = surge_wei
        elif surge_wei != ref_surge_wei:
            raise ValueError(
                f"mismatched surge_deposit_eth_wei at block {blk_num}: "
                f"{surge_wei} != {ref_surge_wei}"
            )
        extracted.append(sample)

    if ref_surge_wei is None:
        raise RuntimeError("unreachable empty shadow bundle state")

    # Sort deterministically strictly ascending by block_number.
    extracted.sort(key=lambda item: int(item["block_number"]))
    samples_by_block: dict[int, dict[str, Any]] = {int(s["block_number"]): s for s in extracted}

    # Resolve & validate monitor_capture_mode.
    bundle_modes = {str(s["capture_mode"]) for s in extracted}
    if bundle_modes == {CAPTURE_MODE_OFFLINE} and checked_head_reqs == 0:
        inferred_mode = MONITOR_CAPTURE_MODE_OFFLINE
    elif bundle_modes == {CAPTURE_MODE_LIVE_MULTICALL3}:
        inferred_mode = MONITOR_CAPTURE_MODE_LIVE
    else:
        inferred_mode = MONITOR_CAPTURE_MODE_MIXED

    if monitor_capture_mode is None:
        resolved_mode = inferred_mode
    else:
        if monitor_capture_mode not in VALID_MONITOR_CAPTURE_MODES:
            raise ValueError(
                f"monitor_capture_mode must be one of {sorted(VALID_MONITOR_CAPTURE_MODES)}"
            )
        if monitor_capture_mode != inferred_mode:
            raise ValueError(
                f"monitor_capture_mode {monitor_capture_mode!r} disagrees with input samples "
                f"({inferred_mode!r})"
            )
        resolved_mode = monitor_capture_mode

    if resolved_mode == MONITOR_CAPTURE_MODE_OFFLINE and checked_head_reqs != 0:
        raise ValueError("head_query_requests_used must be 0 in offline_bundles mode")

    # 2. Cross-block window & drift metrics (pure int).
    min_block = int(extracted[0]["block_number"])
    max_block = int(extracted[-1]["block_number"])
    block_span = max_block - min_block
    bundle_cap_reqs = sum(int(s["capture_requests_used"]) for s in extracted)
    total_cap_reqs = bundle_cap_reqs + checked_head_reqs

    dual_selected_cnt = sum(1 for s in extracted if s["dual_2tx_selected"] is True)
    ekubo_only_cnt = sum(1 for s in extracted if s["selected_plan"] == STRATEGY_EKUBO_DIRECT_ONLY)
    wsteth_only_cnt = sum(
        1 for s in extracted if s["selected_plan"] == STRATEGY_WSTETH_TWO_HOP_ONLY
    )
    other_or_none_cnt = n_bundles - dual_selected_cnt - ekubo_only_cnt - wsteth_only_cnt
    win_rate_bps = compute_win_rate_bps(dual_selected_cnt, n_bundles)

    net_profits = [int(s["selected_net_profit_wei"]) for s in extracted]
    np_min = min(net_profits)
    np_med = integer_median(net_profits)
    np_max = max(net_profits)
    np_drift_range = np_max - np_min
    np_drift_bps = compute_profit_drift_bps(np_drift_range, np_med, np_max)
    np_drift_bps_surge = (np_drift_range * BPS_DENOM) // ref_surge_wei

    gains = [int(s["dual_2tx_gain_vs_incumbent_wei"]) for s in extracted]
    g_min = min(gains)
    g_med = integer_median(gains)
    g_max = max(gains)

    ek_shares = [int(s["ekubo_share_bps"]) for s in extracted]
    ek_min = min(ek_shares)
    ek_med = integer_median(ek_shares)
    ek_max = max(ek_shares)

    base_fees = [int(s["effective_base_fee_wei"]) for s in extracted]
    bf_min = min(base_fees)
    bf_med = integer_median(base_fees)
    bf_max = max(base_fees)

    rates = [int(s["exchange_rate_wad"]) for s in extracted]
    distinct_rates = sorted(set(rates))

    drift_metrics: dict[str, Any] = {
        "net_profit_wei": {
            "min": np_min,
            "median": np_med,
            "max": np_max,
            "drift_range_wei": np_drift_range,
            "drift_bps": np_drift_bps,
            "drift_bps_of_surge": np_drift_bps_surge,
        },
        "gain_vs_incumbent_wei": {
            "min": g_min,
            "median": g_med,
            "max": g_max,
            "drift_range_wei": g_max - g_min,
        },
        "ekubo_share_bps": {
            "min": ek_min,
            "median": ek_med,
            "max": ek_max,
            "drift_bps": ek_max - ek_min,
        },
        "base_fee_wei": {
            "min": bf_min,
            "median": bf_med,
            "max": bf_max,
            "drift_range_wei": bf_max - bf_min,
        },
        "exchange_rate_wad": {
            "min": distinct_rates[0],
            "max": distinct_rates[-1],
            "drift_range_wad": distinct_rates[-1] - distinct_rates[0],
            "regime_count": len(distinct_rates),
            "distinct_exchange_rates_wad": distinct_rates,
        },
    }

    # 3. Latency telemetry (ALL samples vs hotpath-only samples without Python parity overhead).
    hotpath_samples = [s for s in extracted if s["python_parity_verified"] is False]
    parity_verified_count = n_bundles - len(hotpath_samples)
    latency_telemetry: dict[str, Any] = {
        "all_samples": _compute_latency_bucket(extracted),
        "hotpath_only_samples": _compute_latency_bucket(hotpath_samples),
        "parity_verified_sample_count": parity_verified_count,
    }

    # 4. Safety invariants summary.
    safety_invariants: dict[str, Any] = {
        "all_disjoint_pools_verified": all(s["disjoint_pools_verified"] is True for s in extracted),
        "all_anti_self_bid_passed": all(s["anti_self_bid_passed"] is True for s in extracted),
        "total_self_bid_collisions_admitted": sum(
            int(s["self_bid_collisions_admitted"]) for s in extracted
        ),
        "all_unsigned_only": all(s["unsigned_only"] is True for s in extracted),
        "any_raw_signed_tx_present": any(s["raw_signed_tx_present"] is True for s in extracted),
        "any_broadcast_attempted": any(s["broadcast_attempted"] is True for s in extracted),
        "all_same_block_verified": all(s["same_block_verified"] is True for s in extracted),
        "all_rpc_cost_zero": all(int(s["rpc_cost_usd_micros"]) == 0 for s in extracted),
        "all_safety_invariants_passed": True,
    }
    safety_invariants["all_safety_invariants_passed"] = bool(
        safety_invariants["all_disjoint_pools_verified"] is True
        and safety_invariants["all_anti_self_bid_passed"] is True
        and safety_invariants["total_self_bid_collisions_admitted"] == 0
        and safety_invariants["all_unsigned_only"] is True
        and safety_invariants["any_raw_signed_tx_present"] is False
        and safety_invariants["any_broadcast_attempted"] is False
        and safety_invariants["all_same_block_verified"] is True
        and safety_invariants["all_rpc_cost_zero"] is True
    )

    # 5. Optional Osaka Anvil EVM parity cross-check.
    parity_summary, sorted_drill_shas, sorted_drill_fshas = _evaluate_osaka_parity_checks(
        samples_by_block=samples_by_block,
        surge_deposit_eth_wei=ref_surge_wei,
        osaka_drills=osaka_drills,
        drill_file_shas=validated_drill_fshas,
        max_anvil_parity_drift_bps=checked_max_drift_bps,
        parity_scope=parity_scope,
    )

    # 6. Provenance, window_summary & canonical report sealing.
    sorted_bundle_shas = [str(s["source_bundle_sha256"]) for s in extracted]
    sorted_bundle_fshas: list[str] | None = (
        None
        if source_bundle_file_sha256s is None
        else [str(s["source_bundle_file_sha256"]) for s in extracted]
    )
    bundle_calldatas = [s["bundle_calldata_sha256"] for s in extracted]

    provenance: dict[str, Any] = {
        "chain_id": MAINNET_CHAIN_ID,
        "monitor_capture_mode": resolved_mode,
        "monitor_rpc_url_redacted": monitor_rpc_url_redacted,
        "source_bundle_schema": SHADOW_BUNDLE_SCHEMA,
        "source_bundle_count": n_bundles,
        "source_bundle_sha256s": sorted_bundle_shas,
        "source_bundle_file_sha256s": sorted_bundle_fshas,
        "source_bundles_digest_sha256": sha256_hex(canonical_json(sorted_bundle_shas)),
        "bundle_calldatas_digest_sha256": sha256_hex(canonical_json(bundle_calldatas)),
        "source_osaka_drill_schema": DRILL_SCHEMA if sorted_drill_shas else None,
        "source_osaka_drill_count": len(sorted_drill_shas),
        "source_osaka_drill_sha256s": sorted_drill_shas,
        "source_osaka_drill_file_sha256s": (
            None if source_osaka_drill_file_sha256s is None else (sorted_drill_fshas or [])
        ),
        "source_osaka_drills_digest_sha256": (
            sha256_hex(canonical_json(sorted_drill_shas)) if sorted_drill_shas else None
        ),
        "surge_deposit_eth_wei": ref_surge_wei,
        "median_formula": MEDIAN_FORMULA,
        "percentile_formula": PERCENTILE_FORMULA,
        "win_rate_bps_formula": WIN_RATE_BPS_FORMULA,
        "drift_bps_formula": DRIFT_BPS_FORMULA,
        "parity_drift_bps_formula": PARITY_DRIFT_BPS_FORMULA,
    }

    window_summary: dict[str, Any] = {
        "sample_count": n_bundles,
        "min_block_number": min_block,
        "max_block_number": max_block,
        "block_span": block_span,
        "surge_deposit_eth_wei": ref_surge_wei,
        "bundle_capture_requests_used": bundle_cap_reqs,
        "head_query_requests_used": checked_head_reqs,
        "total_capture_requests_used": total_cap_reqs,
        "rpc_cost_usd_micros": 0,
        "dual_2tx_selected_count": dual_selected_cnt,
        "ekubo_only_selected_count": ekubo_only_cnt,
        "wsteth_only_selected_count": wsteth_only_cnt,
        "other_or_none_selected_count": other_or_none_cnt,
        "dual_2tx_win_rate_bps": win_rate_bps,
        **_SHADOW_LOCK_FLAGS,
    }

    report = seal_dual_deep_2tx_shadow_monitor_report(
        {
            "schema": SHADOW_MONITOR_SCHEMA,
            "disclaimer": DISCLAIMER,
            "rpc_cost_usd_micros": 0,
            **_SHADOW_LOCK_FLAGS,
            "provenance": provenance,
            "window_summary": window_summary,
            "drift_metrics": drift_metrics,
            "latency_telemetry": latency_telemetry,
            "safety_invariants": safety_invariants,
            "osaka_anvil_parity": parity_summary,
            "per_block_samples": extracted,
        }
    )
    if not verify_dual_deep_2tx_shadow_monitor_report(report):
        raise RuntimeError(
            "internal self-verification failed for dual-deep 2-tx shadow monitor report"
        )
    return report


# ---------------------------------------------------------------------------
# Fail-closed verifier for oasis.reth-dual-deep-2tx-shadow-monitor.v1
# ---------------------------------------------------------------------------


def _verify_sample_record(sample: object, *, expected_surge_wei: int) -> bool:
    if not isinstance(sample, Mapping):
        return False
    sample_keys = set(sample.keys())
    if sample_keys not in _VALID_SAMPLE_KEY_SETS:
        return False
    dynamic_tick_gas = "ekubo_per_crossed_tick_gas" in sample
    has_min_dual_leg = "min_dual_leg_reth_wei" in sample
    if dynamic_tick_gas:
        ek_tick_gas = sample["ekubo_per_crossed_tick_gas"]
        ws_tick_gas = sample["wsteth_per_crossed_tick_gas"]
        if (
            type(ek_tick_gas) is not int
            or not (0 <= ek_tick_gas <= MAX_PER_CROSSED_TICK_GAS)
            or type(ws_tick_gas) is not int
            or not (0 <= ws_tick_gas <= MAX_PER_CROSSED_TICK_GAS)
            or (ek_tick_gas == 0 and ws_tick_gas == 0)
        ):
            return False
    min_dual_leg = 0
    if has_min_dual_leg:
        raw_min_leg = sample["min_dual_leg_reth_wei"]
        if type(raw_min_leg) is not int or not (1 <= raw_min_leg <= MAX_MIN_DUAL_LEG_RETH_WEI):
            return False
        min_dual_leg = raw_min_leg
    if (
        not _is_pos_int(sample["block_number"])
        or not _is_nonzero_hash32(sample["block_hash"])
        or (sample["block_timestamp"] is not None and not _is_pos_int(sample["block_timestamp"]))
        or not _is_pos_int(sample["reference_timestamp"])
        or not _is_nonneg_int(sample["effective_base_fee_wei"])
        or not _is_pos_int(sample["exchange_rate_wad"])
        or sample["surge_deposit_eth_wei"] != expected_surge_wei
        or not _is_sha256(sample["source_bundle_sha256"])
        or not _is_opt_sha256(sample["source_bundle_file_sha256"])
        or not _is_sha256(sample["cl_probe_report_sha256"])
        or not _is_sha256(sample["wsteth_pools_report_sha256"])
        or not _is_sha256(sample["plan_sha256"])
        or not _is_sha256(sample["rust_result_sha256"])
        or sample["capture_mode"] not in VALID_CAPTURE_MODES
        or not _is_nonneg_int(sample["capture_requests_used"])
        or (sample["capture_mode"] == CAPTURE_MODE_OFFLINE and sample["capture_requests_used"] != 0)
        or sample["compute_backend"] not in VALID_COMPUTE_BACKENDS
        or type(sample["rust_kernel_used"]) is not bool
        or sample["rust_kernel_used"] is not (sample["compute_backend"] == COMPUTE_BACKEND_RUST)
        or type(sample["python_parity_verified"]) is not bool
        or type(sample["selected_plan"]) is not str
        or not sample["selected_plan"]
        or type(sample["dual_2tx_selected"]) is not bool
        or sample["dual_2tx_selected"]
        is not (sample["selected_plan"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX)
        or type(sample["tx_count"]) is not int
        or not (0 <= sample["tx_count"] <= 2)
        or not _is_nonneg_int(sample["selected_net_profit_wei"])
        or not _is_nonneg_int(sample["dual_2tx_net_profit_wei"])
        or type(sample["incumbent_single_tx_route"]) is not str
        or not sample["incumbent_single_tx_route"]
        or not _is_nonneg_int(sample["incumbent_single_tx_net_profit_wei"])
        or type(sample["dual_2tx_gain_vs_incumbent_wei"]) is not int
        or sample["dual_2tx_gain_vs_incumbent_wei"]
        != sample["dual_2tx_net_profit_wei"] - sample["incumbent_single_tx_net_profit_wei"]
        or type(sample["ekubo_share_bps"]) is not int
        or not (0 <= sample["ekubo_share_bps"] <= BPS_DENOM)
        or type(sample["wsteth_share_bps"]) is not int
        or not (0 <= sample["wsteth_share_bps"] <= BPS_DENOM)
        or not _is_nonneg_int(sample["ekubo_reth_wei"])
        or not _is_nonneg_int(sample["wsteth_reth_wei"])
        or not _is_nonneg_int(sample["total_reth_wei"])
        or sample["total_reth_wei"] != sample["ekubo_reth_wei"] + sample["wsteth_reth_wei"]
        or not _is_nonneg_int(sample["policy_max_bribe_wei"])
        or not _is_nonneg_int(sample["total_bribe_wei"])
        or sample["bribe_allocation_policy"] not in VALID_BRIBE_POLICIES
        or not _is_nonneg_int(sample["total_estimated_gas"])
        or not _is_pos_int(sample["sequential_2tx_gas"])
        or sample["sequential_2tx_gas"] < 2 * MIN_TX_GAS
        or not _is_nonneg_int(sample["total_calldata_bytes"])
        or sample["same_block_verified"] is not True
        or sample["disjoint_pools_verified"] is not True
        or sample["anti_self_bid_passed"] is not True
        or type(sample["self_bid_collisions_admitted"]) is not int
        or sample["self_bid_collisions_admitted"] != 0
        or sample["unsigned_only"] is not True
        or sample["raw_signed_tx_present"] is not False
        or sample["broadcast_attempted"] is not False
        or type(sample["rpc_cost_usd_micros"]) is not int
        or sample["rpc_cost_usd_micros"] != 0
    ):
        return False

    tx_shas = sample["tx_calldata_sha256s"]
    if (
        not isinstance(tx_shas, list)
        or len(tx_shas) != sample["tx_count"]
        or not all(_is_sha256(item) for item in tx_shas)
    ):
        return False

    selected_plan = sample["selected_plan"]
    if selected_plan == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
        if (
            sample["tx_count"] != 2
            or sample["total_calldata_bytes"] != DUAL_2TX_TOTAL_CALLDATA_BYTES
            or sample["bribe_allocation_policy"]
            not in (BRIBE_POLICY_TX2_FULL, BRIBE_POLICY_TX2_SOLVENT_SPLIT)
            or sample["total_bribe_wei"] != sample["policy_max_bribe_wei"]
            or sample["total_estimated_gas"] != sample["sequential_2tx_gas"]
            or sample["selected_net_profit_wei"] != sample["dual_2tx_net_profit_wei"]
            or sample["ekubo_share_bps"] + sample["wsteth_share_bps"] != BPS_DENOM
            or (
                min_dual_leg > 0
                and (
                    sample["ekubo_reth_wei"] < min_dual_leg
                    or sample["wsteth_reth_wei"] < min_dual_leg
                )
            )
        ):
            return False
    elif selected_plan == STRATEGY_EKUBO_DIRECT_ONLY:
        if (
            sample["tx_count"] != 1
            or sample["total_calldata_bytes"] != ATOMIC_EKUBO_PACKED_CALLDATA_BYTES
            or sample["bribe_allocation_policy"] != BRIBE_POLICY_SINGLE_TX
            or sample["total_bribe_wei"] != sample["policy_max_bribe_wei"]
            or sample["total_estimated_gas"] < MIN_TX_GAS
            or sample["selected_net_profit_wei"] != sample["incumbent_single_tx_net_profit_wei"]
        ):
            return False
    elif selected_plan == STRATEGY_WSTETH_TWO_HOP_ONLY:
        if (
            sample["tx_count"] != 1
            or sample["total_calldata_bytes"] != ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES
            or sample["bribe_allocation_policy"] != BRIBE_POLICY_SINGLE_TX
            or sample["total_bribe_wei"] != sample["policy_max_bribe_wei"]
            or sample["total_estimated_gas"] < MIN_TX_GAS
            or sample["selected_net_profit_wei"] != sample["incumbent_single_tx_net_profit_wei"]
        ):
            return False
    else:
        if (
            sample["tx_count"] != 0
            or sample["total_calldata_bytes"] != 0
            or sample["bribe_allocation_policy"] != BRIBE_POLICY_NONE
            or sample["total_bribe_wei"] != 0
            or sample["total_estimated_gas"] != 0
        ):
            return False
        if selected_plan == WINNER_NONE_PROFITABLE and sample["selected_net_profit_wei"] != 0:
            return False

    if tx_shas:
        expected_bundle_cd_sha = sha256_hex(canonical_json(tx_shas))
        if sample["bundle_calldata_sha256"] != expected_bundle_cd_sha:
            return False
    elif sample["bundle_calldata_sha256"] is not None:
        return False

    tel = sample["telemetry"]
    if not isinstance(tel, Mapping) or set(tel.keys()) != set(_TELEMETRY_METRIC_KEYS):
        return False
    if any(not _is_nonneg_int(tel[k]) for k in _TELEMETRY_METRIC_KEYS):
        return False
    return bool(
        tel["total_compute_us"]
        >= tel["rust_plan_us"] + tel["ledger_admit_us"] + tel["calldata_encode_us"]
    )


def _verify_latency_bucket(
    bucket: object,
    *,
    samples: Sequence[Mapping[str, Any]],
) -> bool:
    if not isinstance(bucket, Mapping) or set(bucket.keys()) != _LATENCY_BUCKET_KEYS:
        return False
    expected = _compute_latency_bucket(samples)
    if bucket["sample_count"] != expected["sample_count"]:
        return False
    for metric in _TELEMETRY_METRIC_KEYS:
        got = bucket[metric]
        exp = expected[metric]
        if exp is None:
            if got is not None:
                return False
        else:
            if not isinstance(got, Mapping) or set(got.keys()) != _PERCENTILE_STATS_KEYS:
                return False
            if any(type(got[k]) is not int or got[k] != exp[k] for k in _PERCENTILE_STATS_KEYS):
                return False
    return True


def _verify_selected_route_check_fields(
    chk: Mapping[str, Any],
    *,
    sample: Mapping[str, Any],
    expected_surge_wei: int,
    max_drift_bps: int,
) -> bool:
    evm_plan = chk["evm_selected_plan"]
    offline_plan = chk["offline_selected_plan"]
    winner_agreement = chk["winner_agreement"]
    sel_off_net = chk["selected_route_offline_net_profit_wei"]
    sel_off_gas = chk["selected_route_offline_gas"]
    sel_off_cd = chk["selected_route_offline_calldata_bytes"]
    sel_evm_exec = chk["selected_route_evm_executed"]
    sel_evm_gross = chk["selected_route_evm_gross_profit_wei"]
    sel_evm_gas = chk["selected_route_evm_gas_used"]
    sel_evm_net = chk["selected_route_evm_net_profit_wei"]
    sel_net_diff = chk["selected_route_net_profit_diff_wei"]
    sel_abs_diff = chk["selected_route_abs_diff_wei"]
    sel_bps_surge = chk["selected_route_abs_diff_bps_of_surge"]
    sel_bps_evm = chk["selected_route_abs_diff_bps_of_evm_profit"]
    sel_gas_diff = chk["selected_route_gas_diff"]
    sel_within = chk["selected_route_within_drift_threshold"]

    if (
        type(evm_plan) is not str
        or evm_plan not in _VALID_EVM_SELECTED_PLANS
        or type(winner_agreement) is not bool
        or winner_agreement is not (offline_plan == evm_plan)
        or type(sel_off_net) is not int
        or sel_off_net != sample["selected_net_profit_wei"]
        or type(sel_off_gas) is not int
        or sel_off_gas != sample["total_estimated_gas"]
        or type(sel_off_cd) is not int
        or sel_off_cd != sample["total_calldata_bytes"]
        or type(sel_evm_exec) is not bool
        or not _is_nonneg_int(sel_evm_gross)
        or not _is_nonneg_int(sel_evm_gas)
        or type(sel_evm_net) is not int
        or type(sel_net_diff) is not int
        or not _is_nonneg_int(sel_abs_diff)
        or not _is_nonneg_int(sel_bps_surge)
        or type(sel_gas_diff) is not int
        or type(sel_within) is not bool
    ):
        return False

    if offline_plan == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
        if (
            sel_evm_exec is not chk["evm_dual_2tx_executed"]
            or sel_evm_gross != chk["evm_gross_profit_wei"]
            or sel_evm_gas != chk["evm_combined_gas_used"]
            or sel_evm_net != chk["evm_net_profit_wei"]
        ):
            return False
    elif offline_plan not in _OFFLINE_TO_DRILL_STRATEGY and sel_evm_exec is not False:
        return False

    if sel_evm_exec:
        if offline_plan in (STRATEGY_EKUBO_DIRECT_ONLY, STRATEGY_WSTETH_TWO_HOP_ONLY) and (
            sel_evm_gross <= 0 or sel_evm_gas < MIN_TX_GAS
        ):
            return False
        exp_sel_evm_net = sel_evm_gross - sel_evm_gas * chk["effective_base_fee_wei"]
    else:
        if sel_evm_gross != 0 or sel_evm_gas != 0:
            return False
        exp_sel_evm_net = 0

    if sel_evm_net != exp_sel_evm_net:
        return False

    if evm_plan == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
        if chk["evm_dual_2tx_executed"] is not True or chk["evm_net_profit_wei"] <= 0:
            return False
        if (
            offline_plan in (STRATEGY_EKUBO_DIRECT_ONLY, STRATEGY_WSTETH_TWO_HOP_ONLY)
            and sel_evm_exec
            and chk["evm_net_profit_wei"] <= exp_sel_evm_net
        ):
            return False
    elif evm_plan == WINNER_NONE_PROFITABLE:
        if chk["evm_dual_2tx_executed"] is True and chk["evm_net_profit_wei"] > 0:
            return False
        if sel_evm_exec and exp_sel_evm_net > 0:
            return False

    if winner_agreement and offline_plan in _OFFLINE_TO_DRILL_STRATEGY:
        if not sel_evm_exec or exp_sel_evm_net <= 0:
            return False
        if (
            offline_plan in (STRATEGY_EKUBO_DIRECT_ONLY, STRATEGY_WSTETH_TWO_HOP_ONLY)
            and chk["evm_dual_2tx_executed"] is True
            and exp_sel_evm_net < chk["evm_net_profit_wei"]
        ):
            return False

    exp_sel_diff = sel_off_net - exp_sel_evm_net
    exp_sel_abs = abs(exp_sel_diff)
    exp_sel_bps_surge = compute_parity_drift_bps(exp_sel_abs, expected_surge_wei)
    exp_sel_bps_evm = (
        compute_parity_drift_bps(exp_sel_abs, exp_sel_evm_net) if exp_sel_evm_net > 0 else None
    )
    if exp_sel_evm_net > 0 and exp_sel_bps_evm is not None:
        exp_sel_within = bool(
            exp_sel_bps_surge <= max_drift_bps and exp_sel_bps_evm <= max_drift_bps
        )
    else:
        exp_sel_within = bool(exp_sel_abs == 0 and exp_sel_bps_surge <= max_drift_bps)

    return bool(
        sel_net_diff == exp_sel_diff
        and sel_abs_diff == exp_sel_abs
        and sel_bps_surge == exp_sel_bps_surge
        and sel_bps_evm == exp_sel_bps_evm
        and (sel_bps_evm is None or type(sel_bps_evm) is int)
        and sel_gas_diff == sel_off_gas - sel_evm_gas
        and sel_within is exp_sel_within
    )


def _verify_parity_section(
    parity: object,
    *,
    samples_by_block: Mapping[int, Mapping[str, Any]],
    expected_surge_wei: int,
    prov: Mapping[str, Any],
) -> bool:
    if not isinstance(parity, Mapping):
        return False
    parity_keys = set(parity.keys())
    if parity_keys == _PARITY_SUMMARY_KEYS:
        is_selected_route = False
    elif parity_keys == _PARITY_SUMMARY_KEYS_SELECTED_ROUTE:
        if parity["parity_scope"] != PARITY_SCOPE_SELECTED_ROUTE:
            return False
        is_selected_route = True
    else:
        return False
    expected_check_keys = (
        _PARITY_CHECK_KEYS_SELECTED_ROUTE if is_selected_route else _PARITY_CHECK_KEYS
    )

    supplied = parity["supplied_drill_count"]
    matched_cnt = parity["matched_block_count"]
    unmatched_cnt = parity["unmatched_drill_count"]
    unmatched_blks = parity["unmatched_drill_block_numbers"]
    max_drift_bps = parity["max_anvil_parity_drift_bps"]
    all_within = parity["all_matched_within_drift_threshold"]
    status = parity["parity_status"]
    checks = parity["matched_checks"]

    if (
        not _is_nonneg_int(supplied)
        or not _is_nonneg_int(matched_cnt)
        or not _is_nonneg_int(unmatched_cnt)
        or supplied != matched_cnt + unmatched_cnt
        or supplied != prov["source_osaka_drill_count"]
        or not isinstance(unmatched_blks, list)
        or len(unmatched_blks) != unmatched_cnt
        or not all(_is_pos_int(b) for b in unmatched_blks)
        or unmatched_blks != sorted(set(unmatched_blks))
        or type(max_drift_bps) is not int
        or not (0 <= max_drift_bps <= MAX_ALLOWED_PARITY_DRIFT_BPS)
        or type(all_within) is not bool
        or status not in VALID_PARITY_STATUSES
        or not isinstance(checks, list)
        or len(checks) != matched_cnt
    ):
        return False

    seen_matched_blocks: list[int] = []
    drill_sha_set = set(prov["source_osaka_drill_sha256s"])
    for chk in checks:
        if not isinstance(chk, Mapping) or set(chk.keys()) != expected_check_keys:
            return False
        blk_num = chk["block_number"]
        if not _is_pos_int(blk_num) or blk_num not in samples_by_block:
            return False
        seen_matched_blocks.append(blk_num)
        sample = samples_by_block[blk_num]

        if (
            chk["block_hash"] != sample["block_hash"]
            or chk["surge_deposit_eth_wei"] != expected_surge_wei
            or chk["effective_base_fee_wei"] != sample["effective_base_fee_wei"]
            or chk["source_bundle_sha256"] != sample["source_bundle_sha256"]
            or not _is_sha256(chk["source_drill_sha256"])
            or chk["source_drill_sha256"] not in drill_sha_set
            or not _is_opt_sha256(chk["source_drill_file_sha256"])
            or type(chk["evm_hardfork"]) is not str
            or not chk["evm_hardfork"]
            or type(chk["evm_anvil_backend"]) is not str
            or not chk["evm_anvil_backend"]
            or type(chk["drill_surge_id"]) is not str
            or not chk["drill_surge_id"]
            or not _is_pos_int(chk["drill_exchange_rate_wad"])
            or type(chk["exchange_rate_matched"]) is not bool
            or chk["exchange_rate_matched"]
            is not (chk["drill_exchange_rate_wad"] == sample["exchange_rate_wad"])
            or chk["offline_selected_plan"] != sample["selected_plan"]
            or chk["offline_net_profit_wei"] != sample["dual_2tx_net_profit_wei"]
            or chk["offline_ekubo_share_bps"] != sample["ekubo_share_bps"]
            or chk["offline_sequential_2tx_gas"] != sample["sequential_2tx_gas"]
            or type(chk["evm_dual_2tx_executed"]) is not bool
            or not _is_nonneg_int(chk["evm_gross_profit_wei"])
            or not _is_nonneg_int(chk["evm_combined_gas_used"])
            or type(chk["evm_net_profit_wei"]) is not int
            or type(chk["evm_ekubo_share_bps"]) is not int
            or not (0 <= chk["evm_ekubo_share_bps"] <= BPS_DENOM)
            or type(chk["evm_zero_wei_residuals"]) is not bool
            or type(chk["evm_pool_disjointness_verified"]) is not bool
            or type(chk["evm_same_block_verified"]) is not bool
            or type(chk["net_profit_diff_wei"]) is not int
            or not _is_nonneg_int(chk["abs_diff_wei"])
            or not _is_nonneg_int(chk["abs_diff_bps_of_surge"])
            or type(chk["ekubo_share_diff_bps"]) is not int
            or type(chk["gas_diff"]) is not int
            or type(chk["within_drift_threshold"]) is not bool
        ):
            return False

        if chk["evm_dual_2tx_executed"]:
            exp_evm_net = (
                chk["evm_gross_profit_wei"]
                - chk["evm_combined_gas_used"] * chk["effective_base_fee_wei"]
            )
        else:
            if (
                chk["evm_gross_profit_wei"] != 0
                or chk["evm_combined_gas_used"] != 0
                or chk["evm_ekubo_share_bps"] != 0
            ):
                return False
            exp_evm_net = 0

        if chk["evm_net_profit_wei"] != exp_evm_net:
            return False
        exp_diff = chk["offline_net_profit_wei"] - exp_evm_net
        exp_abs = abs(exp_diff)
        exp_bps_surge = compute_parity_drift_bps(exp_abs, expected_surge_wei)
        exp_bps_evm = compute_parity_drift_bps(exp_abs, exp_evm_net) if exp_evm_net > 0 else None
        if exp_evm_net > 0 and exp_bps_evm is not None:
            exp_within = bool(exp_bps_surge <= max_drift_bps and exp_bps_evm <= max_drift_bps)
        else:
            exp_within = bool(exp_abs == 0 and exp_bps_surge <= max_drift_bps)

        if (
            chk["net_profit_diff_wei"] != exp_diff
            or chk["abs_diff_wei"] != exp_abs
            or chk["abs_diff_bps_of_surge"] != exp_bps_surge
            or chk["abs_diff_bps_of_evm_profit"] != exp_bps_evm
            or chk["ekubo_share_diff_bps"]
            != chk["offline_ekubo_share_bps"] - chk["evm_ekubo_share_bps"]
            or chk["gas_diff"] != chk["offline_sequential_2tx_gas"] - chk["evm_combined_gas_used"]
            or chk["within_drift_threshold"] is not exp_within
        ):
            return False

        if is_selected_route and not _verify_selected_route_check_fields(
            chk,
            sample=sample,
            expected_surge_wei=expected_surge_wei,
            max_drift_bps=max_drift_bps,
        ):
            return False

    if seen_matched_blocks != sorted(set(seen_matched_blocks)):
        return False
    if set(seen_matched_blocks).intersection(unmatched_blks):
        return False

    if matched_cnt == 0:
        base_ok = bool(
            all_within is True
            and status == PARITY_STATUS_NOT_EVALUATED
            and parity["max_observed_abs_diff_wei"] is None
            and parity["max_observed_abs_diff_bps_of_surge"] is None
            and parity["max_observed_abs_diff_bps_of_evm_profit"] is None
        )
        if not is_selected_route:
            return base_ok
        return bool(
            base_ok
            and parity["all_matched_winner_agreed"] is True
            and type(parity["winner_agreement_count"]) is int
            and parity["winner_agreement_count"] == 0
            and parity["max_observed_selected_route_abs_diff_wei"] is None
            and parity["max_observed_selected_route_abs_diff_bps_of_surge"] is None
            and parity["max_observed_selected_route_abs_diff_bps_of_evm_profit"] is None
        )

    exp_max_abs = max(c["abs_diff_wei"] for c in checks)
    exp_max_surge = max(c["abs_diff_bps_of_surge"] for c in checks)
    evm_bps_list = [
        c["abs_diff_bps_of_evm_profit"]
        for c in checks
        if c["abs_diff_bps_of_evm_profit"] is not None
    ]
    exp_max_evm = max(evm_bps_list) if evm_bps_list else None

    if not is_selected_route:
        exp_all_within = all(c["within_drift_threshold"] is True for c in checks)
        exp_status = PARITY_STATUS_VERIFIED if exp_all_within else PARITY_STATUS_EXCEEDED
        return bool(
            all_within is exp_all_within
            and status == exp_status
            and parity["max_observed_abs_diff_wei"] == exp_max_abs
            and parity["max_observed_abs_diff_bps_of_surge"] == exp_max_surge
            and parity["max_observed_abs_diff_bps_of_evm_profit"] == exp_max_evm
        )

    exp_winner_cnt = sum(1 for c in checks if c["winner_agreement"] is True)
    exp_all_winner = exp_winner_cnt == matched_cnt
    exp_all_within = all(
        c["selected_route_within_drift_threshold"] is True and c["winner_agreement"] is True
        for c in checks
    )
    exp_status = PARITY_STATUS_VERIFIED if exp_all_within else PARITY_STATUS_EXCEEDED
    exp_sel_max_abs = max(c["selected_route_abs_diff_wei"] for c in checks)
    exp_sel_max_surge = max(c["selected_route_abs_diff_bps_of_surge"] for c in checks)
    sel_evm_bps_list = [
        c["selected_route_abs_diff_bps_of_evm_profit"]
        for c in checks
        if c["selected_route_abs_diff_bps_of_evm_profit"] is not None
    ]
    exp_sel_max_evm = max(sel_evm_bps_list) if sel_evm_bps_list else None
    got_sel_max_evm = parity["max_observed_selected_route_abs_diff_bps_of_evm_profit"]
    return bool(
        all_within is exp_all_within
        and status == exp_status
        and parity["max_observed_abs_diff_wei"] == exp_max_abs
        and parity["max_observed_abs_diff_bps_of_surge"] == exp_max_surge
        and parity["max_observed_abs_diff_bps_of_evm_profit"] == exp_max_evm
        and parity["all_matched_winner_agreed"] is exp_all_winner
        and type(parity["winner_agreement_count"]) is int
        and parity["winner_agreement_count"] == exp_winner_cnt
        and type(parity["max_observed_selected_route_abs_diff_wei"]) is int
        and parity["max_observed_selected_route_abs_diff_wei"] == exp_sel_max_abs
        and type(parity["max_observed_selected_route_abs_diff_bps_of_surge"]) is int
        and parity["max_observed_selected_route_abs_diff_bps_of_surge"] == exp_sel_max_surge
        and (
            (exp_sel_max_evm is None and got_sel_max_evm is None)
            or (type(got_sel_max_evm) is int and got_sel_max_evm == exp_sel_max_evm)
        )
    )


def verify_dual_deep_2tx_shadow_monitor_report(payload: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-dual-deep-2tx-shadow-monitor.v1`` reports."""
    if not isinstance(payload, Mapping) or _contains_float(payload):
        return False
    if _has_unlocked_nested_authority(payload):
        return False
    if set(payload.keys()) != _REPORT_KEYS:
        return False

    if (
        payload["schema"] != SHADOW_MONITOR_SCHEMA
        or type(payload["disclaimer"]) is not str
        or not payload["disclaimer"]
        or type(payload["rpc_cost_usd_micros"]) is not int
        or payload["rpc_cost_usd_micros"] != 0
        or any(payload[k] is not v for k, v in _SHADOW_LOCK_FLAGS.items())
    ):
        return False

    digest = payload["report_sha256"]
    if not _is_sha256(digest):
        return False
    body = {k: v for k, v in payload.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != digest:
        return False

    # 1. per_block_samples & strict ascending unique block numbers
    samples = payload["per_block_samples"]
    if not isinstance(samples, list) or not (MIN_SAMPLES <= len(samples) <= MAX_SAMPLES):
        return False
    prov = payload["provenance"]
    if not isinstance(prov, Mapping) or set(prov.keys()) != _PROVENANCE_KEYS:
        return False
    surge_wei = prov["surge_deposit_eth_wei"]
    if not _is_pos_int(surge_wei):
        return False

    block_numbers: list[int] = []
    samples_by_block: dict[int, Mapping[str, Any]] = {}
    for sample in samples:
        if not _verify_sample_record(sample, expected_surge_wei=surge_wei):
            return False
        blk = int(sample["block_number"])
        block_numbers.append(blk)
        samples_by_block[blk] = sample

    if block_numbers != sorted(set(block_numbers)):
        return False
    n_samples = len(samples)

    # 2. window_summary
    ws = payload["window_summary"]
    if not isinstance(ws, Mapping) or set(ws.keys()) != _WINDOW_SUMMARY_KEYS:
        return False
    if any(ws[k] is not v for k, v in _SHADOW_LOCK_FLAGS.items()):
        return False

    exp_bundle_reqs = sum(int(s["capture_requests_used"]) for s in samples)
    head_reqs = ws["head_query_requests_used"]
    if not _is_nonneg_int(head_reqs):
        return False

    exp_dual_cnt = sum(1 for s in samples if s["dual_2tx_selected"] is True)
    exp_ek_cnt = sum(1 for s in samples if s["selected_plan"] == STRATEGY_EKUBO_DIRECT_ONLY)
    exp_ws_cnt = sum(1 for s in samples if s["selected_plan"] == STRATEGY_WSTETH_TWO_HOP_ONLY)
    exp_other_cnt = n_samples - exp_dual_cnt - exp_ek_cnt - exp_ws_cnt
    exp_win_bps = compute_win_rate_bps(exp_dual_cnt, n_samples)

    if (
        ws["sample_count"] != n_samples
        or ws["min_block_number"] != block_numbers[0]
        or ws["max_block_number"] != block_numbers[-1]
        or ws["block_span"] != block_numbers[-1] - block_numbers[0]
        or ws["surge_deposit_eth_wei"] != surge_wei
        or ws["bundle_capture_requests_used"] != exp_bundle_reqs
        or ws["total_capture_requests_used"] != exp_bundle_reqs + head_reqs
        or type(ws["rpc_cost_usd_micros"]) is not int
        or ws["rpc_cost_usd_micros"] != 0
        or ws["dual_2tx_selected_count"] != exp_dual_cnt
        or ws["ekubo_only_selected_count"] != exp_ek_cnt
        or ws["wsteth_only_selected_count"] != exp_ws_cnt
        or ws["other_or_none_selected_count"] != exp_other_cnt
        or ws["dual_2tx_win_rate_bps"] != exp_win_bps
    ):
        return False

    # 3. provenance
    bundle_modes = {str(s["capture_mode"]) for s in samples}
    if bundle_modes == {CAPTURE_MODE_OFFLINE} and head_reqs == 0:
        exp_mon_mode = MONITOR_CAPTURE_MODE_OFFLINE
    elif bundle_modes == {CAPTURE_MODE_LIVE_MULTICALL3}:
        exp_mon_mode = MONITOR_CAPTURE_MODE_LIVE
    else:
        exp_mon_mode = MONITOR_CAPTURE_MODE_MIXED

    exp_bundle_shas = [str(s["source_bundle_sha256"]) for s in samples]
    exp_calldata_shas = [s["bundle_calldata_sha256"] for s in samples]
    raw_bundle_fshas = prov["source_bundle_file_sha256s"]
    sample_fshas = [s["source_bundle_file_sha256"] for s in samples]
    if raw_bundle_fshas is None:
        if any(item is not None for item in sample_fshas):
            return False
    else:
        if (
            not isinstance(raw_bundle_fshas, list)
            or len(raw_bundle_fshas) != n_samples
            or not all(_is_sha256(item) for item in raw_bundle_fshas)
            or raw_bundle_fshas != sample_fshas
        ):
            return False

    drill_shas = prov["source_osaka_drill_sha256s"]
    drill_cnt = prov["source_osaka_drill_count"]
    if (
        not _is_nonneg_int(drill_cnt)
        or not isinstance(drill_shas, list)
        or len(drill_shas) != drill_cnt
        or not all(_is_sha256(item) for item in drill_shas)
    ):
        return False
    drill_fshas = prov["source_osaka_drill_file_sha256s"]
    if drill_fshas is not None and (
        not isinstance(drill_fshas, list)
        or len(drill_fshas) != drill_cnt
        or not all(_is_sha256(item) for item in drill_fshas)
    ):
        return False

    exp_drill_schema = DRILL_SCHEMA if drill_cnt > 0 else None
    exp_drills_digest = sha256_hex(canonical_json(drill_shas)) if drill_cnt > 0 else None

    if (
        prov["chain_id"] != MAINNET_CHAIN_ID
        or prov["monitor_capture_mode"] != exp_mon_mode
        or (
            prov["monitor_rpc_url_redacted"] is not None
            and (
                type(prov["monitor_rpc_url_redacted"]) is not str
                or not prov["monitor_rpc_url_redacted"]
            )
        )
        or prov["source_bundle_schema"] != SHADOW_BUNDLE_SCHEMA
        or prov["source_bundle_count"] != n_samples
        or prov["source_bundle_sha256s"] != exp_bundle_shas
        or prov["source_bundles_digest_sha256"] != sha256_hex(canonical_json(exp_bundle_shas))
        or prov["bundle_calldatas_digest_sha256"] != sha256_hex(canonical_json(exp_calldata_shas))
        or prov["source_osaka_drill_schema"] != exp_drill_schema
        or prov["source_osaka_drills_digest_sha256"] != exp_drills_digest
        or prov["median_formula"] != MEDIAN_FORMULA
        or prov["percentile_formula"] != PERCENTILE_FORMULA
        or prov["win_rate_bps_formula"] != WIN_RATE_BPS_FORMULA
        or prov["drift_bps_formula"] != DRIFT_BPS_FORMULA
        or prov["parity_drift_bps_formula"] != PARITY_DRIFT_BPS_FORMULA
    ):
        return False

    # 4. drift_metrics (exact integer recomputation from per_block_samples)
    dm = payload["drift_metrics"]
    if not isinstance(dm, Mapping) or set(dm.keys()) != _DRIFT_METRICS_KEYS:
        return False

    np_doc = dm["net_profit_wei"]
    g_doc = dm["gain_vs_incumbent_wei"]
    ek_doc = dm["ekubo_share_bps"]
    bf_doc = dm["base_fee_wei"]
    er_doc = dm["exchange_rate_wad"]
    if (
        not isinstance(np_doc, Mapping)
        or set(np_doc.keys()) != _NET_PROFIT_DRIFT_KEYS
        or not isinstance(g_doc, Mapping)
        or set(g_doc.keys()) != _GAIN_DRIFT_KEYS
        or not isinstance(ek_doc, Mapping)
        or set(ek_doc.keys()) != _EKUBO_SHARE_DRIFT_KEYS
        or not isinstance(bf_doc, Mapping)
        or set(bf_doc.keys()) != _BASE_FEE_DRIFT_KEYS
        or not isinstance(er_doc, Mapping)
        or set(er_doc.keys()) != _EXCHANGE_RATE_DRIFT_KEYS
    ):
        return False

    net_profits = [int(s["selected_net_profit_wei"]) for s in samples]
    np_min, np_med, np_max = min(net_profits), integer_median(net_profits), max(net_profits)
    np_rng = np_max - np_min
    exp_np = {
        "min": np_min,
        "median": np_med,
        "max": np_max,
        "drift_range_wei": np_rng,
        "drift_bps": compute_profit_drift_bps(np_rng, np_med, np_max),
        "drift_bps_of_surge": (np_rng * BPS_DENOM) // surge_wei,
    }
    if any(type(np_doc[k]) is not int or np_doc[k] != v for k, v in exp_np.items()):
        return False

    gains = [int(s["dual_2tx_gain_vs_incumbent_wei"]) for s in samples]
    g_min, g_med, g_max = min(gains), integer_median(gains), max(gains)
    exp_g = {"min": g_min, "median": g_med, "max": g_max, "drift_range_wei": g_max - g_min}
    if any(type(g_doc[k]) is not int or g_doc[k] != v for k, v in exp_g.items()):
        return False

    ek_shares = [int(s["ekubo_share_bps"]) for s in samples]
    ek_min, ek_med, ek_max = min(ek_shares), integer_median(ek_shares), max(ek_shares)
    exp_ek = {"min": ek_min, "median": ek_med, "max": ek_max, "drift_bps": ek_max - ek_min}
    if any(type(ek_doc[k]) is not int or ek_doc[k] != v for k, v in exp_ek.items()):
        return False

    bfs = [int(s["effective_base_fee_wei"]) for s in samples]
    bf_min, bf_med, bf_max = min(bfs), integer_median(bfs), max(bfs)
    exp_bf = {"min": bf_min, "median": bf_med, "max": bf_max, "drift_range_wei": bf_max - bf_min}
    if any(type(bf_doc[k]) is not int or bf_doc[k] != v for k, v in exp_bf.items()):
        return False

    distinct_rates = sorted({int(s["exchange_rate_wad"]) for s in samples})
    if (
        type(er_doc["min"]) is not int
        or er_doc["min"] != distinct_rates[0]
        or type(er_doc["max"]) is not int
        or er_doc["max"] != distinct_rates[-1]
        or type(er_doc["drift_range_wad"]) is not int
        or er_doc["drift_range_wad"] != distinct_rates[-1] - distinct_rates[0]
        or type(er_doc["regime_count"]) is not int
        or er_doc["regime_count"] != len(distinct_rates)
        or not isinstance(er_doc["distinct_exchange_rates_wad"], list)
        or any(type(r) is not int for r in er_doc["distinct_exchange_rates_wad"])
        or er_doc["distinct_exchange_rates_wad"] != distinct_rates
    ):
        return False

    # 5. latency_telemetry (all_samples vs hotpath_only_samples)
    lt = payload["latency_telemetry"]
    if not isinstance(lt, Mapping) or set(lt.keys()) != _LATENCY_TELEMETRY_KEYS:
        return False
    hotpath_samples = [s for s in samples if s["python_parity_verified"] is False]
    exp_parity_cnt = n_samples - len(hotpath_samples)
    if (
        type(lt["parity_verified_sample_count"]) is not int
        or lt["parity_verified_sample_count"] != exp_parity_cnt
        or not _verify_latency_bucket(lt["all_samples"], samples=samples)
        or not _verify_latency_bucket(lt["hotpath_only_samples"], samples=hotpath_samples)
    ):
        return False

    # 6. safety_invariants
    si = payload["safety_invariants"]
    if not isinstance(si, Mapping) or set(si.keys()) != _SAFETY_INVARIANTS_KEYS:
        return False
    if (
        si["all_disjoint_pools_verified"] is not True
        or si["all_anti_self_bid_passed"] is not True
        or type(si["total_self_bid_collisions_admitted"]) is not int
        or si["total_self_bid_collisions_admitted"] != 0
        or si["all_unsigned_only"] is not True
        or si["any_raw_signed_tx_present"] is not False
        or si["any_broadcast_attempted"] is not False
        or si["all_same_block_verified"] is not True
        or si["all_rpc_cost_zero"] is not True
        or si["all_safety_invariants_passed"] is not True
    ):
        return False

    # 7. osaka_anvil_parity
    return _verify_parity_section(
        payload["osaka_anvil_parity"],
        samples_by_block=samples_by_block,
        expected_surge_wei=surge_wei,
        prov=prov,
    )


# ---------------------------------------------------------------------------
# Deterministic zero-float Markdown renderer
# ---------------------------------------------------------------------------


def _fmt_eth(value_wei: int, *, frac_digits: int = 6) -> str:
    return format_fixed_decimal(value_wei, decimals=18, frac_digits=frac_digits)


def _fmt_signed_eth(value_wei: int, *, frac_digits: int = 6) -> str:
    prefix = "+" if value_wei > 0 else ""
    return f"{prefix}{format_fixed_decimal(value_wei, decimals=18, frac_digits=frac_digits)}"


def _fmt_bps_pct(bps: int) -> str:
    return f"{format_fixed_decimal(bps, decimals=2, frac_digits=2)}%"


def _fmt_us_ms(us: int) -> str:
    return f"{format_fixed_decimal(us, decimals=3, frac_digits=3)} ms ({us} us)"


def render_dual_deep_2tx_shadow_monitor_markdown(report: Mapping[str, Any]) -> str:
    """Render a verified ``oasis.reth-dual-deep-2tx-shadow-monitor.v1`` report to Markdown."""
    if not verify_dual_deep_2tx_shadow_monitor_report(report):
        raise ValueError("cannot render unverified or tampered shadow monitor report")

    prov = report["provenance"]
    ws = report["window_summary"]
    dm = report["drift_metrics"]
    lt = report["latency_telemetry"]
    si = report["safety_invariants"]
    parity = report["osaka_anvil_parity"]
    samples = report["per_block_samples"]

    np_doc = dm["net_profit_wei"]
    g_doc = dm["gain_vs_incumbent_wei"]
    ek_doc = dm["ekubo_share_bps"]
    bf_doc = dm["base_fee_wei"]
    er_doc = dm["exchange_rate_wad"]

    distinct_tick_cal = sorted(
        {
            (
                int(s.get("ekubo_per_crossed_tick_gas", 0)),
                int(s.get("wsteth_per_crossed_tick_gas", 0)),
            )
            for s in samples
        }
    )
    has_dynamic_tick_cal = any(ek > 0 or ws > 0 for ek, ws in distinct_tick_cal)
    tick_cal_line: tuple[str, ...] = (
        (
            "- Cross-Tick Gas Calibration: `"
            + ", ".join(f"Ekubo +{ek:,} / wstETH +{ws:,} gas/tick" for ek, ws in distinct_tick_cal)
            + "`",
        )
        if has_dynamic_tick_cal
        else ()
    )
    distinct_min_dual_legs = sorted({int(s.get("min_dual_leg_reth_wei", 0)) for s in samples})
    has_min_dual_leg = any(v > 0 for v in distinct_min_dual_legs)
    min_dual_leg_line: tuple[str, ...] = (
        (
            "- Min Dual-Leg Floor: `"
            + ", ".join(
                f"{_fmt_eth(v, frac_digits=4)} rETH ({v} wei)" if v > 0 else "0 rETH (disabled)"
                for v in distinct_min_dual_legs
            )
            + "`",
        )
        if has_min_dual_leg
        else ()
    )

    lines: list[str] = [
        "# Multi-Block Live 2-tx Shadow Rolling-Window Drift Monitor",
        "",
        f"- Schema: `{report['schema']}`",
        f"- Report SHA-256: `{report['report_sha256']}`",
        f"- Capture Mode: `{prov['monitor_capture_mode']}`",
        (
            f"- Rolling Window: `{ws['sample_count']}` blocks "
            f"(`{ws['min_block_number']}..{ws['max_block_number']}`, span `{ws['block_span']}`)"
        ),
        f"- Surge Size: `{_fmt_eth(ws['surge_deposit_eth_wei'], frac_digits=4)} ETH`",
        *tick_cal_line,
        *min_dual_leg_line,
        (
            f"- RPC Usage & Cost: `{ws['total_capture_requests_used']}` requests "
            f"(`{ws['bundle_capture_requests_used']}` bundle + "
            f"`{ws['head_query_requests_used']}` head), "
            f"`rpc_cost_usd_micros = {ws['rpc_cost_usd_micros']}` (`USD 0`)"
        ),
        (
            "- Authority Locks: "
            f"`shadow_only={report['shadow_only']}`, "
            f"`unsigned_only={report['unsigned_only']}`, "
            f"`raw_signed_tx_present={report['raw_signed_tx_present']}`, "
            f"`broadcast_attempted={report['broadcast_attempted']}`, "
            f"`execution_eligible={report['execution_eligible']}`, "
            f"`release_permitted={report['release_permitted']}`, "
            f"`promotion_evaluated={report['promotion_evaluated']}`, "
            f"`counts_toward_direct_5bps_gate={report['counts_toward_direct_5bps_gate']}`"
        ),
        "",
        "## Rolling-Window Drift Metrics",
        "",
        "| Metric | Min | Median | Max | Drift / Spread |",
        "| --- | ---: | ---: | ---: | ---: |",
        (
            f"| Dual 2-tx Win Rate | — | — | — | "
            f"`{ws['dual_2tx_selected_count']}/{ws['sample_count']}` "
            f"(`{_fmt_bps_pct(ws['dual_2tx_win_rate_bps'])}`) |"
        ),
        (
            f"| Selected Net Profit (ETH) | `{_fmt_eth(np_doc['min'])}` | "
            f"`{_fmt_eth(np_doc['median'])}` | `{_fmt_eth(np_doc['max'])}` | "
            f"`{_fmt_eth(np_doc['drift_range_wei'])} ETH` "
            f"(`{np_doc['drift_bps']} bps` med / `{np_doc['drift_bps_of_surge']} bps` surge) |"
        ),
        (
            f"| Gain vs Incumbent (ETH) | `{_fmt_signed_eth(g_doc['min'])}` | "
            f"`{_fmt_signed_eth(g_doc['median'])}` | `{_fmt_signed_eth(g_doc['max'])}` | "
            f"`{_fmt_eth(g_doc['drift_range_wei'])} ETH` |"
        ),
        (
            f"| Ekubo Split Share | `{_fmt_bps_pct(ek_doc['min'])}` | "
            f"`{_fmt_bps_pct(ek_doc['median'])}` | `{_fmt_bps_pct(ek_doc['max'])}` | "
            f"`{ek_doc['drift_bps']} bps` |"
        ),
        (
            f"| Base Fee (Gwei) | `{format_base_fee_gwei(bf_doc['min'])}` | "
            f"`{format_base_fee_gwei(bf_doc['median'])}` | "
            f"`{format_base_fee_gwei(bf_doc['max'])}` | "
            f"`{format_base_fee_gwei(bf_doc['drift_range_wei'])} Gwei` |"
        ),
        (
            f"| rETH Exchange Rate | `{_fmt_eth(er_doc['min'])}` | — | "
            f"`{_fmt_eth(er_doc['max'])}` | `{er_doc['regime_count']}` regime(s) |"
        ),
        "",
        "## Hot-Path Latency Telemetry",
        "",
    ]

    for title, bucket in (
        ("Hot-Path Only (`python_parity_verified = false`)", lt["hotpath_only_samples"]),
        ("All Samples (Including Parity-Checked)", lt["all_samples"]),
    ):
        lines.append(f"### {title} (`n = {bucket['sample_count']}`)")
        lines.append("")
        if bucket["sample_count"] == 0:
            lines.append("_No samples in this latency bucket._")
            lines.append("")
        else:
            lines.extend(
                [
                    "| Stage | Min | p50 | p95 | Max |",
                    "| --- | ---: | ---: | ---: | ---: |",
                ]
            )
            for metric in _TELEMETRY_METRIC_KEYS:
                st = bucket[metric]
                lines.append(
                    f"| `{metric}` | `{_fmt_us_ms(st['min'])}` | `{_fmt_us_ms(st['p50'])}` | "
                    f"`{_fmt_us_ms(st['p95'])}` | `{_fmt_us_ms(st['max'])}` |"
                )
            lines.append("")

    is_selected_route = parity.get("parity_scope") == PARITY_SCOPE_SELECTED_ROUTE
    selected_route_summary_lines: tuple[str, ...] = (
        (
            f"- Parity Scope: `{parity['parity_scope']}`",
            (
                f"- Winner Agreement: `{parity['winner_agreement_count']}/"
                f"{parity['matched_block_count']}` "
                f"(`all_matched_winner_agreed={parity['all_matched_winner_agreed']}`)"
            ),
        )
        if is_selected_route
        else ()
    )

    lines.extend(
        [
            "## Safety Invariants",
            "",
            f"- `all_disjoint_pools_verified`: `{si['all_disjoint_pools_verified']}`",
            f"- `all_anti_self_bid_passed`: `{si['all_anti_self_bid_passed']}`",
            f"- `total_self_bid_collisions_admitted`: `{si['total_self_bid_collisions_admitted']}`",
            f"- `all_unsigned_only`: `{si['all_unsigned_only']}`",
            f"- `any_raw_signed_tx_present`: `{si['any_raw_signed_tx_present']}`",
            f"- `any_broadcast_attempted`: `{si['any_broadcast_attempted']}`",
            f"- `all_same_block_verified`: `{si['all_same_block_verified']}`",
            f"- `all_rpc_cost_zero`: `{si['all_rpc_cost_zero']}`",
            f"- `all_safety_invariants_passed`: `{si['all_safety_invariants_passed']}`",
            "",
            "## Sampled Unmodified-Bytecode Osaka Anvil EVM Parity",
            "",
            f"- Status: `{parity['parity_status']}`",
            *selected_route_summary_lines,
            (
                f"- Drills Supplied / Matched / Unmatched: `{parity['supplied_drill_count']}` / "
                f"`{parity['matched_block_count']}` / `{parity['unmatched_drill_count']}`"
            ),
            f"- Max Allowed Parity Drift: `{parity['max_anvil_parity_drift_bps']} bps`",
            "",
        ]
    )

    if parity["matched_checks"]:
        if is_selected_route:
            lines.extend(
                [
                    (
                        "| Block | Offline Plan | EVM Plan | Winner Agreed | Calldata | "
                        "Selected Offline Net (ETH) | Selected EVM Net (ETH) | "
                        "Selected Diff (ETH) | Selected Drift (bps surge / EVM) | "
                        "Gas Diff | Selected Within Bound | Dual 2-tx Within Bound |"
                    ),
                    (
                        "| ---: | --- | --- | --- | ---: | ---: | ---: | "
                        "---: | ---: | ---: | --- | --- |"
                    ),
                ]
            )
            for chk in parity["matched_checks"]:
                sel_evm_bps_txt = (
                    "n/a"
                    if chk["selected_route_abs_diff_bps_of_evm_profit"] is None
                    else f"{chk['selected_route_abs_diff_bps_of_evm_profit']} bps"
                )
                gas_diff_val = int(chk["selected_route_gas_diff"])
                gas_diff_txt = f"+{gas_diff_val}" if gas_diff_val > 0 else str(gas_diff_val)
                lines.append(
                    f"| `{chk['block_number']}` | `{chk['offline_selected_plan']}` | "
                    f"`{chk['evm_selected_plan']}` | `{chk['winner_agreement']}` | "
                    f"`{chk['selected_route_offline_calldata_bytes']} B` | "
                    f"`{_fmt_eth(chk['selected_route_offline_net_profit_wei'])}` | "
                    f"`{_fmt_eth(chk['selected_route_evm_net_profit_wei'])}` | "
                    f"`{_fmt_signed_eth(chk['selected_route_net_profit_diff_wei'])}` | "
                    f"`{chk['selected_route_abs_diff_bps_of_surge']} bps / {sel_evm_bps_txt}` | "
                    f"`{gas_diff_txt}` | "
                    f"`{chk['selected_route_within_drift_threshold']}` | "
                    f"`{chk['within_drift_threshold']}` |"
                )
            lines.append("")
        else:
            lines.extend(
                [
                    (
                        "| Block | Offline Net (ETH) | EVM Net (ETH) | Diff (ETH) | "
                        "Drift (bps surge / EVM) | Within Bound |"
                    ),
                    "| ---: | ---: | ---: | ---: | ---: | --- |",
                ]
            )
            for chk in parity["matched_checks"]:
                evm_bps_txt = (
                    "n/a"
                    if chk["abs_diff_bps_of_evm_profit"] is None
                    else f"{chk['abs_diff_bps_of_evm_profit']} bps"
                )
                lines.append(
                    f"| `{chk['block_number']}` | `{_fmt_eth(chk['offline_net_profit_wei'])}` | "
                    f"`{_fmt_eth(chk['evm_net_profit_wei'])}` | "
                    f"`{_fmt_signed_eth(chk['net_profit_diff_wei'])}` | "
                    f"`{chk['abs_diff_bps_of_surge']} bps / {evm_bps_txt}` | "
                    f"`{chk['within_drift_threshold']}` |"
                )
            lines.append("")

    lines.extend(
        [
            "## Per-Block Shadow Samples",
            "",
            (
                "| Block | Base Fee (Gwei) | Selected Plan | Net Profit (ETH) | "
                "Gain vs Inc (ETH) | Ekubo Share | Compute (us) | Parity Checked |"
            ),
            "| ---: | ---: | --- | ---: | ---: | ---: | ---: | --- |",
        ]
    )
    lines.extend(
        f"| `{s['block_number']}` | `{format_base_fee_gwei(s['effective_base_fee_wei'])}` | "
        f"`{s['selected_plan']}` | `{_fmt_eth(s['selected_net_profit_wei'])}` | "
        f"`{_fmt_signed_eth(s['dual_2tx_gain_vs_incumbent_wei'])}` | "
        f"`{_fmt_bps_pct(s['ekubo_share_bps'])}` | "
        f"`{s['telemetry']['total_compute_us']}` | `{s['python_parity_verified']}` |"
        for s in samples
    )
    lines.append("")
    return "\n".join(lines)


__all__ = [
    "BPS_DENOM",
    "DEFAULT_MAX_ANVIL_PARITY_DRIFT_BPS",
    "DEFAULT_PARITY_SCOPE",
    "DISCLAIMER",
    "DRIFT_BPS_FORMULA",
    "GWEI",
    "MAX_ALLOWED_PARITY_DRIFT_BPS",
    "MAX_SAMPLES",
    "MEDIAN_FORMULA",
    "MIN_SAMPLES",
    "MONITOR_CAPTURE_MODE_LIVE",
    "MONITOR_CAPTURE_MODE_MIXED",
    "MONITOR_CAPTURE_MODE_OFFLINE",
    "PARITY_DRIFT_BPS_FORMULA",
    "PARITY_SCOPE_DUAL_2TX",
    "PARITY_SCOPE_SELECTED_ROUTE",
    "PARITY_STATUS_EXCEEDED",
    "PARITY_STATUS_NOT_EVALUATED",
    "PARITY_STATUS_VERIFIED",
    "PERCENTILE_FORMULA",
    "SHADOW_MONITOR_SCHEMA",
    "VALID_MONITOR_CAPTURE_MODES",
    "VALID_PARITY_SCOPES",
    "VALID_PARITY_STATUSES",
    "WAD",
    "WIN_RATE_BPS_FORMULA",
    "StrictJsonError",
    "aggregate_dual_deep_2tx_shadow_bundles",
    "compute_latency_stats",
    "compute_parity_drift_bps",
    "compute_profit_drift_bps",
    "integer_percentile",
    "render_dual_deep_2tx_shadow_monitor_markdown",
    "seal_dual_deep_2tx_shadow_monitor_report",
    "strict_json_loads",
    "verify_dual_deep_2tx_shadow_monitor_report",
    "verify_osaka_drill_for_parity_scope",
]
