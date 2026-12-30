#!/usr/bin/env python3
"""Offline read-only 7-day rETH burn campaign closeout and executive report builder.

Zero network calls, zero RPC requests, zero private keys, zero signing or broadcast authority.
Synthesizes sealed Ethereum Mainnet research artifacts into ONE canonical ``report_sha256``-sealed
JSON report (``schema: "oasis.reth-campaign-closeout.v1"``) and an optional deterministic,
zero-float Markdown executive summary (``--markdown-out``):

- Required ``--dashboard-json``: ``oasis.reth-burn-campaign-dashboard.v1`` (non-symlink, bounded,
  zero-float, locked non-authority flags, verified ``dashboard_sha256`` when present).
- Required ``--attribution-json``: ``oasis.reth-campaign-attribution.v1`` (must pass
  ``verify_campaign_attribution_report`` fail-closed and include Wave 35
  ``true_base_fee_regime_matrix``, ``unknown_base_fee_count``, ``bidding_channel_matrix``, and
  ``gas_used_by_route_class``).
- Optional ``--pbs-drill-json``: ``oasis.reth-dynamic-pbs-drill.v1`` (verified ``report_sha256``
  and locked non-authority flags; extracts executed Osaka Anvil gas for ``atomic_ekubo``,
  ``atomic_wsteth_two_hop``, and optional ``inventory`` (`OasisInventoryBurnExecutor`) and compares
  with exact integer math against mainnet quantiles).
- Optional ``--lifecycle-json``: ``oasis.opportunity-lifecycle-report.v1`` (verified
  ``report_sha256``, ``verify_lifecycle_model_seal``, locked non-authority flags, pool churn,
  lag survival, fast-vs-slow EV flips, and optional Rust differential parity).

Every output carries locked non-authority flags:
``execution_eligible: false``, ``release_permitted: false``, ``promotion_evaluated: false``,
``counts_toward_direct_5bps_gate: false``, and
``static_three_pool_5bps_gate_status: "unchanged_not_evaluated_here"``.
"""

import argparse
import json
import math
import os
import re
import stat
import sys
import tempfile
from collections.abc import Mapping, Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any, Final, NoReturn

# Keep the direct script entry point usable outside the repository working directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.fastpath.opportunity_lifecycle import (
    LIFECYCLE_MODEL_SCHEMA,
    SCHEDULING_TIERS,
    verify_lifecycle_model_seal,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts.analyze_reth_campaign_attribution import (
    BASE_FEE_REGIME_BUCKETS,
    CAMPAIGN_ATTRIBUTION_SCHEMA,
    verify_campaign_attribution_report,
)

CLOSEOUT_SCHEMA: Final[str] = "oasis.reth-campaign-closeout.v1"
DASHBOARD_SCHEMA: Final[str] = "oasis.reth-burn-campaign-dashboard.v1"
PBS_DRILL_SCHEMA: Final[str] = "oasis.reth-dynamic-pbs-drill.v1"
LIFECYCLE_REPORT_SCHEMA: Final[str] = "oasis.opportunity-lifecycle-report.v1"

STATIC_THREE_POOL_5BPS_GATE_STATUS: Final[str] = "unchanged_not_evaluated_here"
CHAIN_ID: Final[int] = 1
BPS_SCALE: Final[int] = 10_000
USD_MICROS_SCALE: Final[int] = 1_000_000
DEFAULT_TARGET_RUNS: Final[int] = 84
SEVEN_DAY_WINDOW_SECONDS: Final[int] = 604_800
MAX_DOCUMENT_BYTES: Final[int] = 128 * 1024 * 1024

_CORE_GAS_ROUTE_CLASSES: Final[tuple[str, ...]] = (
    "inventory_only",
    "direct_eth_reth",
    "wsteth_two_hop",
)
_CORE_GAS_ROUTE_CLASS_SET: Final[frozenset[str]] = frozenset(_CORE_GAS_ROUTE_CLASSES)
_ATOMIC_MODES: Final[tuple[str, ...]] = ("atomic_ekubo", "atomic_wsteth_two_hop")
_EXECUTOR_MODES: Final[tuple[str, ...]] = (
    "atomic_ekubo",
    "atomic_wsteth_two_hop",
    "inventory",
)
_EXECUTOR_MODE_TO_MAINNET_CLASS: Final[dict[str, str]] = {
    "atomic_ekubo": "direct_eth_reth",
    "atomic_wsteth_two_hop": "wsteth_two_hop",
    "inventory": "inventory_only",
}
_SIGNED_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|-?[1-9][0-9]*)$")
_BASE_FEE_BUCKET_KEYS: Final[tuple[str, ...]] = tuple(
    name for name, _, _ in BASE_FEE_REGIME_BUCKETS
)
_BASE_FEE_BUCKET_SET: Final[frozenset[str]] = frozenset(_BASE_FEE_BUCKET_KEYS)
_WAVE35_REQUIRED_ATTRIBUTION_KEYS: Final[frozenset[str]] = frozenset(
    {
        "true_base_fee_regime_matrix",
        "unknown_base_fee_count",
        "bidding_channel_matrix",
        "gas_used_by_route_class",
    }
)
_SCHEDULING_TIER_SET: Final[frozenset[str]] = frozenset(SCHEDULING_TIERS)

_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{64}$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_POS_INT_RE: Final[re.Pattern[str]] = re.compile(r"^[1-9][0-9]*$")
_USD_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(0|[1-9][0-9]*)(?:\.([0-9]+))?$")

_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "chain_id",
        "requests_used",
        "campaign_progress",
        "empirical_regime_validation",
        "executor_gas_benchmarks",
        "lifecycle_summary",
        "input_digests",
        "safety_and_gate_status",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
        "report_sha256",
    }
)
_LEGACY_PROGRESS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "runs_completed",
        "target_runs",
        "completion_bps",
        "campaign_complete",
        "from_block",
        "to_block",
        "blocks_span",
        "zero_gap_verified",
        "unique_receipts",
        "conservation_verified_count",
        "attribution_runs_scanned",
        "attribution_raw_logs_verified_runs",
        "total_reth_burned_wei",
        "total_eth_redeemed_wei",
        "requests_used",
        "rpc_cost_usd_micros",
    }
)
_PROGRESS_KEYS: Final[frozenset[str]] = _LEGACY_PROGRESS_KEYS | frozenset(
    {
        "forward_event_span_seconds",
        "seven_day_window_satisfied",
    }
)
_REGIME_KEYS: Final[frozenset[str]] = frozenset(
    {
        "unknown_base_fee_count",
        "low_base_fee_inventory_share_bps",
        "mid_base_fee_inventory_share_bps",
        "high_base_fee_inventory_share_bps",
        "elevated_base_fee_inventory_share_bps",
        "high_base_fee_wsteth_receipts",
        "above_0_6_gwei_total_receipts",
        "inventory_share_rises_with_base_fee",
        "wsteth_eliminated_above_0_6_gwei",
        "inventory_zero_priority_share_bps",
        "direct_zero_priority_share_bps",
        "wsteth_zero_priority_share_bps",
        "burn_size_direct_whale_share_bps",
        "burn_size_whale_total_receipts",
        "burn_size_whale_direct_receipts",
        "wsteth_reth_burned_wei",
        "direct_reth_burned_wei",
        "wsteth_vs_direct_volume_ratio",
        "true_base_fee_buckets",
        "bidding_channels",
    }
)
_REGIME_BUCKET_KEYS: Final[frozenset[str]] = frozenset(
    {
        "total_receipts",
        "inventory_only_count",
        "inventory_only_share_bps",
        "direct_eth_reth_count",
        "direct_eth_reth_share_bps",
        "wsteth_two_hop_count",
        "wsteth_two_hop_share_bps",
        "total_reth_burned_wei",
    }
)
_BIDDING_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "known_priority_fee_count",
        "unknown_priority_fee_count",
        "zero_priority_fee_count",
        "positive_priority_fee_count",
        "zero_priority_share_bps",
        "priority_fee_paid_sum_wei",
        "median_priority_fee_wei",
    }
)
_GAS_BENCHMARKS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "mainnet_gas_used_by_route_class",
        "pbs_drill_summary",
        "osaka_anvil_vs_mainnet",
    }
)
_GAS_QUANTILE_KEYS: Final[frozenset[str]] = frozenset({"n", "min", "p25", "median", "p75", "max"})
_GAS_COMPARISON_KEYS: Final[frozenset[str]] = frozenset(
    {
        "executor_mode",
        "mainnet_route_class",
        "executed_gas_used",
        "executed_scenarios",
        "mainnet_sample_count",
        "mainnet_min_gas",
        "mainnet_p25_gas",
        "mainnet_median_gas",
        "delta_vs_median_gas",
        "savings_vs_median_bps",
        "delta_vs_p25_gas",
        "savings_vs_p25_bps",
        "delta_vs_min_gas",
        "savings_vs_min_bps",
        "beats_mainnet_min",
    }
)
_LEGACY_PBS_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "report_sha256",
        "hardfork",
        "fork_block_number",
        "fork_block_hash",
        "probe_size_reth_wei",
        "all_scenarios_passed",
        "all_invariants_passed",
        "self_bid_collisions_admitted",
        "self_bid_collisions_prevented",
        "dynamic_regime_switching_verified",
        "both_atomic_paths_executed_onchain",
        "both_atomic_paths_selected_naturally",
        "executed_atomic_gas_used",
        "rust_dual_engine_consensus",
        "lifecycle_calibration",
    }
)
_PBS_SUMMARY_KEYS: Final[frozenset[str]] = _LEGACY_PBS_SUMMARY_KEYS | frozenset(
    {
        "all_three_paths_executed_onchain",
        "executed_inventory_gas_used",
    }
)
_LIFECYCLE_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "report_sha256",
        "model_sha256",
        "merged_blocks_count",
        "total_observations",
        "pool_count",
        "lags",
        "tier_counts",
        "pools",
        "ev_comparison",
        "rust_parity",
    }
)
_LIFECYCLE_POOL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "venue",
        "route_family",
        "observations_count",
        "scheduling_tier",
        "sufficient_samples",
        "price_change_rate_bps",
        "liquidity_change_rate_bps",
        "burn_competition_rate_bps",
        "lag1_survival_net_rate_bps",
        "lag2_survival_net_rate_bps",
        "lag5_survival_net_rate_bps",
    }
)
_LIFECYCLE_EV_KEYS: Final[frozenset[str]] = frozenset(
    {
        "comparison_available",
        "blocks_evaluated",
        "raw_eligible_blocks",
        "calibrated_eligible_blocks",
        "slow_to_fast_flips",
        "fast_to_slow_flips",
        "slow_to_none_drops",
        "fast_to_none_drops",
    }
)
_LIFECYCLE_RUST_PARITY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "exact_model_sha256_matched",
        "exact_dict_matched",
        "python_model_sha256",
        "rust_model_sha256",
        "observations_count",
        "pool_count",
        "mismatches_count",
        "python_lifecycle_us",
        "rust_lifecycle_us",
        "speedup_ratio",
    }
)
_INPUT_DIGESTS_KEYS: Final[frozenset[str]] = frozenset(
    {"dashboard", "attribution", "pbs_drill", "lifecycle"}
)
_SAFETY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
        "static_three_pool_5bps_gate_status",
    }
)
_FRACTION_KEYS: Final[frozenset[str]] = frozenset({"numerator", "denominator"})
_BUCKET_DISPLAY_LABELS: Final[dict[str, str]] = {
    "lt_0_1_gwei": "< 0.1 Gwei",
    "0_1_to_0_3_gwei": "0.1 - 0.3 Gwei",
    "0_3_to_0_6_gwei": "0.3 - 0.6 Gwei",
    "0_6_to_1_5_gwei": "0.6 - 1.5 Gwei",
    "gte_1_5_gwei": ">= 1.5 Gwei",
}


def _authority_flags() -> dict[str, bool]:
    return {
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _safety_and_gate_status() -> dict[str, Any]:
    return {
        **_authority_flags(),
        "static_three_pool_5bps_gate_status": STATIC_THREE_POOL_5BPS_GATE_STATUS,
    }


# ---------------------------------------------------------------------------
# Strict JSON, zero-float, non-authority & safe filesystem helpers
# ---------------------------------------------------------------------------


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON field: {key!r}")
        result[key] = value
    return result


def _reject_number(_: str) -> NoReturn:
    raise ValueError("nonstandard or floating-point JSON number")


def strict_json_loads(raw: bytes, label: str) -> object:
    """Parse UTF-8 JSON while rejecting duplicate keys, floats, and NaN/Infinity."""
    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_number,
            parse_float=_reject_number,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"{label} invalid strict JSON: {exc}") from exc


def _contains_float(value: object) -> bool:
    if isinstance(value, float):
        return True
    if isinstance(value, Mapping):
        return any(_contains_float(v) for v in value.values())
    if isinstance(value, list | tuple):
        return any(_contains_float(item) for item in value)
    return False


def _reject_floats(value: object, label: str = "$") -> None:
    if isinstance(value, float):
        raise ValueError(f"floating-point value forbidden at {label}")
    if isinstance(value, Mapping):
        for key, val in value.items():
            _reject_floats(val, f"{label}.{key}")
    elif isinstance(value, list | tuple):
        for idx, item in enumerate(value):
            _reject_floats(item, f"{label}[{idx}]")


def _require_nested_non_authority(
    obj: object,
    label: str,
    *,
    require_direct_gate_false: bool = True,
) -> None:
    """Reject any nested authority-escalation flag anywhere in an artifact."""
    if isinstance(obj, Mapping):
        for flag in ("execution_eligible", "release_permitted", "promotion_evaluated"):
            if flag in obj and obj[flag] is not False:
                raise ValueError(f"{label} nested {flag} must be false")
        if (
            require_direct_gate_false
            and "counts_toward_direct_5bps_gate" in obj
            and obj["counts_toward_direct_5bps_gate"] is not False
        ):
            raise ValueError(f"{label} nested counts_toward_direct_5bps_gate must be false")
        for key, child in obj.items():
            _require_nested_non_authority(
                child,
                f"{label}.{key}",
                require_direct_gate_false=require_direct_gate_false,
            )
    elif isinstance(obj, list | tuple):
        for idx, child in enumerate(obj):
            _require_nested_non_authority(
                child,
                f"{label}[{idx}]",
                require_direct_gate_false=require_direct_gate_false,
            )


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


def _read_bounded_file(path: Path, label: str, limit: int = MAX_DOCUMENT_BYTES) -> bytes:
    """Read a non-symlink regular file up to ``limit`` bytes with ``O_NOFOLLOW``."""
    _reject_symlink_ancestors(path, label)
    if path.is_symlink():
        raise ValueError(f"refusing symlink {label}: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ValueError(f"{label} cannot be opened as a non-symlink regular file: {path}") from exc
    with os.fdopen(fd, "rb") as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{label} is not a regular file: {path}")
        if st.st_size > limit:
            raise ValueError(f"{label} exceeds bounded byte limit ({limit} bytes)")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{label} exceeds bounded byte limit ({limit} bytes)")
    return data


def _validate_new_output_path(out_path: Path, label: str) -> None:
    """Fail closed before any writes if an output path is a symlink or already exists."""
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


def _write_exclusive_atomic_bytes(
    out_path: Path,
    encoded: bytes,
    *,
    label: str,
    prefix: str,
    suffix: str,
) -> None:
    """Atomically write ``0644`` bytes to a brand-new path; refuse symlinks and overwrites."""
    _validate_new_output_path(out_path, label)
    parent = out_path.parent
    if not parent.exists():
        parent.mkdir(parents=True, exist_ok=True)
    _reject_symlink_ancestors(parent, f"{label} parent")
    if not parent.is_dir():
        raise ValueError(f"{label} parent is not a directory: {parent}")

    with tempfile.NamedTemporaryFile(dir=parent, prefix=prefix, suffix=suffix) as staged:
        staged.write(encoded)
        staged.flush()
        os.fchmod(staged.fileno(), 0o644)
        os.fsync(staged.fileno())
        os.link(staged.name, out_path)


def write_exclusive_canonical_json(out_path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write canonical JSON (``0644``) to a new path; refuse symlinks and overwrites."""
    _reject_floats(payload, "report")
    _write_exclusive_atomic_bytes(
        out_path,
        canonical_json(payload),
        label="--out",
        prefix=".tmp-campaign-closeout-",
        suffix=".json",
    )


def write_exclusive_markdown(out_path: Path, content: str) -> None:
    """Atomically write UTF-8 Markdown (``0644``) to a new path; refuse symlinks and overwrites."""
    _write_exclusive_atomic_bytes(
        out_path,
        content.encode("utf-8"),
        label="--markdown-out",
        prefix=".tmp-campaign-closeout-",
        suffix=".md",
    )


# ---------------------------------------------------------------------------
# Strict typed parsers & pure-integer math helpers
# ---------------------------------------------------------------------------


def _require_strict_int(
    value: object,
    label: str,
    *,
    low: int | None = None,
    high: int | None = None,
) -> int:
    if type(value) is not int:
        raise ValueError(f"{label} must be a strict int, got {type(value).__name__}")
    if low is not None and value < low:
        raise ValueError(f"{label} must be >= {low}, got {value}")
    if high is not None and value > high:
        raise ValueError(f"{label} must be <= {high}, got {value}")
    return value


def _require_opt_strict_int(
    value: object,
    label: str,
    *,
    low: int | None = None,
    high: int | None = None,
) -> int | None:
    if value is None:
        return None
    return _require_strict_int(value, label, low=low, high=high)


def _require_bool(value: object, label: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{label} must be a strict bool, got {type(value).__name__}")
    return value


def _require_opt_bool(value: object, label: str) -> bool | None:
    if value is None:
        return None
    return _require_bool(value, label)


def _require_nonempty_str(value: object, label: str) -> str:
    if (
        type(value) is not str
        or not value
        or value != value.strip()
        or any(ord(ch) < 32 for ch in value)
    ):
        raise ValueError(f"{label} must be a non-empty printable string")
    return value


def _require_sha256(value: object, label: str) -> str:
    if type(value) is not str or _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a 64-char lowercase hex sha256")
    return value


def _require_hash32(value: object, label: str) -> str:
    if type(value) is not str or _HASH32_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a 0x-prefixed 32-byte hex hash")
    return value.lower()


def _require_nonneg_decimal_str(value: object, label: str) -> str:
    if type(value) is not str or _NONNEG_DEC_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a canonical non-negative base-10 decimal string")
    return value


def _parse_nonneg_int_or_decimal_str(value: object, label: str) -> int:
    if type(value) is int:
        if value < 0:
            raise ValueError(f"{label} must be non-negative")
        return value
    if type(value) is str and _NONNEG_DEC_RE.fullmatch(value) is not None:
        return int(value, 10)
    raise ValueError(f"{label} must be a non-negative strict int or canonical decimal string")


def _parse_usd_to_micros(value: object, label: str) -> int:
    """Convert non-negative exact USD int or decimal string into integer micro-USD (10^-6)."""
    if type(value) is int:
        if value < 0:
            raise ValueError(f"{label} must be non-negative")
        return value * USD_MICROS_SCALE
    if type(value) is str:
        match = _USD_DEC_RE.fullmatch(value)
        if match is None:
            raise ValueError(f"{label} must be a non-negative decimal USD string, got {value!r}")
        whole = int(match.group(1), 10)
        frac_str = match.group(2) or ""
        if len(frac_str) > 6:
            if any(ch != "0" for ch in frac_str[6:]):
                raise ValueError(f"{label} has sub-micro USD precision that cannot be truncated")
            frac_str = frac_str[:6]
        frac_micros = int(frac_str.ljust(6, "0"), 10) if frac_str else 0
        return whole * USD_MICROS_SCALE + frac_micros
    raise ValueError(
        f"{label} must be a non-negative strict int or decimal string, got {type(value).__name__}"
    )


def _share_bps_or_none(count: int, total: int) -> int | None:
    if total <= 0:
        return None
    return (count * BPS_SCALE) // total


def _completion_bps(runs_completed: int, target_runs: int) -> int:
    return min(BPS_SCALE, (runs_completed * BPS_SCALE) // target_runs)


def _seven_day_window_satisfied(
    *,
    runs_completed: int,
    target_runs: int,
    zero_gap_verified: bool,
    forward_event_span_seconds: int | None,
) -> bool:
    return (
        runs_completed >= target_runs
        and zero_gap_verified is True
        and forward_event_span_seconds is not None
        and forward_event_span_seconds >= SEVEN_DAY_WINDOW_SECONDS
    )


def _lower_median(values: Sequence[int]) -> int:
    ordered = sorted(values)
    return ordered[(len(ordered) - 1) // 2]


def _savings_bps(baseline_gas: int, executed_gas: int) -> int:
    """Floor integer savings in bps; positive when ``executed_gas < baseline_gas``."""
    return ((baseline_gas - executed_gas) * BPS_SCALE) // baseline_gas


# ---------------------------------------------------------------------------
# Artifact loaders & fail-closed validators
# ---------------------------------------------------------------------------


def _load_json_object(path: Path, label: str) -> tuple[dict[str, Any], str]:
    raw = _read_bounded_file(path, label)
    file_sha = sha256_hex(raw)
    parsed = strict_json_loads(raw, label)
    if not isinstance(parsed, dict):
        raise ValueError(f"{label} root must be a JSON object")
    _reject_floats(parsed, label)
    return parsed, file_sha


def _verify_self_hash(doc: Mapping[str, Any], *, hash_key: str, label: str) -> str:
    declared = _require_sha256(doc.get(hash_key), f"{label}.{hash_key}")
    body = {k: v for k, v in doc.items() if k != hash_key}
    expected = sha256_hex(canonical_json(body))
    if declared != expected:
        raise ValueError(f"{label} {hash_key} verification failed")
    return declared


def load_verified_dashboard(path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load and validate ``dashboard.json`` (``oasis.reth-burn-campaign-dashboard.v1``)."""
    doc, file_sha = _load_json_object(path, "--dashboard-json")
    if doc.get("schema") != DASHBOARD_SCHEMA:
        raise ValueError(
            f"--dashboard-json schema must be {DASHBOARD_SCHEMA!r}, got {doc.get('schema')!r}"
        )
    if doc.get("execution_eligible") is not False:
        raise ValueError("--dashboard-json execution_eligible must be false")
    if doc.get("release_permitted") is not False:
        raise ValueError("--dashboard-json release_permitted must be false")
    _require_nested_non_authority(doc, "--dashboard-json", require_direct_gate_false=True)

    declared_sha: str | None = None
    if "dashboard_sha256" in doc:
        declared_sha = _verify_self_hash(doc, hash_key="dashboard_sha256", label="--dashboard-json")

    panel = doc.get("panel_summary")
    if not isinstance(panel, Mapping):
        raise ValueError("--dashboard-json panel_summary must be a JSON object")
    if "chain_id" in panel and panel["chain_id"] is not None:
        chain_id = _require_strict_int(panel["chain_id"], "dashboard.panel_summary.chain_id")
        if chain_id != CHAIN_ID:
            raise ValueError(f"dashboard.panel_summary.chain_id must be {CHAIN_ID}, got {chain_id}")
    from_block = _require_strict_int(
        panel.get("from_block"), "dashboard.panel_summary.from_block", low=0
    )
    to_block = _require_strict_int(panel.get("to_block"), "dashboard.panel_summary.to_block", low=0)
    if to_block < from_block:
        raise ValueError("dashboard.panel_summary.to_block precedes from_block")
    expected_span = to_block - from_block + 1
    if "block_span" in panel and panel["block_span"] is not None:
        block_span = _require_strict_int(
            panel["block_span"], "dashboard.panel_summary.block_span", low=1
        )
        if block_span != expected_span:
            raise ValueError(
                f"dashboard.panel_summary.block_span ({block_span}) disagrees with "
                f"to_block - from_block + 1 ({expected_span})"
            )
    requests_used = _require_strict_int(
        panel.get("requests_used"), "dashboard.panel_summary.requests_used", low=0
    )
    if "rpc_cost_usd" not in panel:
        raise ValueError("dashboard.panel_summary.rpc_cost_usd is required")
    rpc_cost_usd_micros = _parse_usd_to_micros(
        panel["rpc_cost_usd"], "dashboard.panel_summary.rpc_cost_usd"
    )

    panel_gaps = panel.get("gaps")
    if panel_gaps is not None and not isinstance(panel_gaps, list):
        raise ValueError("dashboard.panel_summary.gaps must be a list when present")

    phase1 = doc.get("phase1_gates")
    if not isinstance(phase1, Mapping):
        raise ValueError("--dashboard-json phase1_gates must be a JSON object")
    if "promotion_evaluated" in phase1 and phase1["promotion_evaluated"] is not False:
        raise ValueError("dashboard.phase1_gates.promotion_evaluated must be false")
    gates = phase1.get("gates")
    if not isinstance(gates, Mapping):
        raise ValueError("dashboard.phase1_gates.gates must be a JSON object")

    zero_gaps_gate = gates.get("zero_gaps")
    if not isinstance(zero_gaps_gate, Mapping):
        raise ValueError("dashboard.phase1_gates.gates.zero_gaps must be a JSON object")
    zero_gap_verified = _require_bool(
        zero_gaps_gate.get("passed"), "dashboard.phase1_gates.gates.zero_gaps.passed"
    )
    if "gap_count" in zero_gaps_gate and zero_gaps_gate["gap_count"] is not None:
        gap_count = _require_strict_int(
            zero_gaps_gate["gap_count"], "dashboard.phase1_gates.gates.zero_gaps.gap_count", low=0
        )
        if zero_gap_verified and gap_count != 0:
            raise ValueError("dashboard zero_gaps.passed=true contradicts non-zero gap_count")
        if panel_gaps is not None and len(panel_gaps) != gap_count:
            raise ValueError(
                "dashboard panel_summary.gaps length disagrees with zero_gaps.gap_count"
            )
    if "missing_blocks" in zero_gaps_gate and zero_gaps_gate["missing_blocks"] is not None:
        missing_blocks = _require_strict_int(
            zero_gaps_gate["missing_blocks"],
            "dashboard.phase1_gates.gates.zero_gaps.missing_blocks",
            low=0,
        )
        if zero_gap_verified and missing_blocks != 0:
            raise ValueError("dashboard zero_gaps.passed=true contradicts non-zero missing_blocks")
    if (
        "evidence_sha256_verified" in zero_gaps_gate
        and zero_gaps_gate["evidence_sha256_verified"] is not None
    ):
        ev_ok = _require_bool(
            zero_gaps_gate["evidence_sha256_verified"],
            "dashboard.phase1_gates.gates.zero_gaps.evidence_sha256_verified",
        )
        if zero_gap_verified and not ev_ok:
            raise ValueError("dashboard zero_gaps.passed=true contradicts evidence_sha256_verified")
    if zero_gap_verified and panel_gaps is not None and len(panel_gaps) > 0:
        raise ValueError("dashboard zero_gaps.passed=true contradicts non-empty panel_summary.gaps")

    runs_gate = gates.get("campaign_runs_completed")
    if not isinstance(runs_gate, Mapping):
        raise ValueError(
            "dashboard.phase1_gates.gates.campaign_runs_completed must be a JSON object"
        )
    runs_completed = _require_strict_int(
        runs_gate.get("current"),
        "dashboard.phase1_gates.gates.campaign_runs_completed.current",
        low=0,
    )
    if "ok_runs" in runs_gate and runs_gate["ok_runs"] is not None:
        ok_runs = _require_strict_int(
            runs_gate["ok_runs"],
            "dashboard.phase1_gates.gates.campaign_runs_completed.ok_runs",
            low=0,
        )
        if ok_runs != runs_completed:
            raise ValueError("dashboard campaign_runs_completed.current disagrees with ok_runs")

    span_candidates: list[tuple[str, int | None]] = []
    for section_obj, section_label in (
        (runs_gate, "dashboard.phase1_gates.gates.campaign_runs_completed"),
        (phase1, "dashboard.phase1_gates"),
        (panel, "dashboard.panel_summary"),
        (doc, "dashboard"),
    ):
        if "forward_event_span_seconds" in section_obj:
            parsed_span = _require_opt_strict_int(
                section_obj["forward_event_span_seconds"],
                f"{section_label}.forward_event_span_seconds",
                low=0,
            )
            span_candidates.append((section_label, parsed_span))
    forward_event_span_seconds: int | None = None
    if span_candidates:
        first_label, first_val = span_candidates[0]
        for other_label, other_val in span_candidates[1:]:
            if other_val != first_val:
                raise ValueError(
                    f"{first_label}.forward_event_span_seconds ({first_val!r}) disagrees with "
                    f"{other_label}.forward_event_span_seconds ({other_val!r})"
                )
        forward_event_span_seconds = first_val

    parsed_dashboard = {
        "runs_completed": runs_completed,
        "from_block": from_block,
        "to_block": to_block,
        "blocks_span": expected_span,
        "zero_gap_verified": zero_gap_verified,
        "forward_event_span_seconds": forward_event_span_seconds,
        "requests_used": requests_used,
        "rpc_cost_usd_micros": rpc_cost_usd_micros,
    }
    digest_entry = {
        "filename": path.name,
        "schema": DASHBOARD_SCHEMA,
        "file_sha256": file_sha,
        "dashboard_sha256": declared_sha,
        "effective_sha256": declared_sha if declared_sha is not None else file_sha,
    }
    return parsed_dashboard, digest_entry


def load_verified_attribution(path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load and fail-closed verify Wave 35 ``oasis.reth-campaign-attribution.v1``."""
    doc, file_sha = _load_json_object(path, "--attribution-json")
    if not verify_campaign_attribution_report(doc):
        raise ValueError(
            "--attribution-json failed verify_campaign_attribution_report fail-closed check"
        )
    _require_nested_non_authority(doc, "--attribution-json", require_direct_gate_false=True)
    summary = doc["summary"]
    missing_wave35 = sorted(_WAVE35_REQUIRED_ATTRIBUTION_KEYS - set(summary))
    if missing_wave35:
        raise ValueError(
            "--attribution-json missing required Wave 35 attribution matrices: "
            + ", ".join(missing_wave35)
        )
    digest_entry = {
        "filename": path.name,
        "schema": CAMPAIGN_ATTRIBUTION_SCHEMA,
        "file_sha256": file_sha,
        "report_sha256": doc["report_sha256"],
    }
    return doc, digest_entry


def _parse_optional_pbs_rust_consensus(raw: object) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError("--pbs-drill-json summary.rust_dual_engine_consensus must be an object")
    enabled = _require_bool(raw.get("enabled"), "pbs_drill.rust_dual_engine_consensus.enabled")
    scenarios_verified = _require_strict_int(
        raw.get("scenarios_verified"),
        "pbs_drill.rust_dual_engine_consensus.scenarios_verified",
        low=0,
    )
    all_matched = _require_bool(
        raw.get("all_sha256_matched"),
        "pbs_drill.rust_dual_engine_consensus.all_sha256_matched",
    )
    median_us = _require_opt_strict_int(
        raw.get("median_rust_arbiter_us"),
        "pbs_drill.rust_dual_engine_consensus.median_rust_arbiter_us",
        low=0,
    )
    return {
        "enabled": enabled,
        "scenarios_verified": scenarios_verified,
        "all_sha256_matched": all_matched,
        "median_rust_arbiter_us": median_us,
    }


def _parse_optional_pbs_lifecycle_calibration(raw: object) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError("--pbs-drill-json summary.lifecycle_calibration must be an object")
    _require_nested_non_authority(
        raw, "pbs_drill.lifecycle_calibration", require_direct_gate_false=True
    )
    enabled = _require_bool(raw.get("enabled"), "pbs_drill.lifecycle_calibration.enabled")
    raw_sha = raw.get("model_sha256")
    model_sha256 = (
        None
        if raw_sha is None
        else _require_sha256(raw_sha, "pbs_drill.lifecycle_calibration.model_sha256")
    )
    if enabled and model_sha256 is None:
        raise ValueError("pbs_drill.lifecycle_calibration.model_sha256 required when enabled=true")
    fast_lag = _require_opt_strict_int(
        raw.get("fast_lag_blocks"), "pbs_drill.lifecycle_calibration.fast_lag_blocks", low=1
    )
    slow_lag = _require_opt_strict_int(
        raw.get("slow_lag_blocks"), "pbs_drill.lifecycle_calibration.slow_lag_blocks", low=1
    )
    revert_share_bps = _require_opt_strict_int(
        raw.get("revert_share_of_miss_bps"),
        "pbs_drill.lifecycle_calibration.revert_share_of_miss_bps",
        low=0,
        high=BPS_SCALE,
    )
    scenarios_calibrated = _require_opt_strict_int(
        raw.get("scenarios_calibrated"),
        "pbs_drill.lifecycle_calibration.scenarios_calibrated",
        low=0,
    )
    winner_flips = _require_opt_strict_int(
        raw.get("raw_vs_calibrated_winner_flips"),
        "pbs_drill.lifecycle_calibration.raw_vs_calibrated_winner_flips",
        low=0,
    )
    return {
        "enabled": enabled,
        "model_sha256": model_sha256,
        "fast_lag_blocks": fast_lag,
        "slow_lag_blocks": slow_lag,
        "revert_share_of_miss_bps": revert_share_bps,
        "scenarios_calibrated": scenarios_calibrated,
        "raw_vs_calibrated_winner_flips": winner_flips,
    }


def load_verified_pbs_drill(
    path: Path,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, list[str]]]:
    """Load and fail-closed verify ``oasis.reth-dynamic-pbs-drill.v1``."""
    doc, file_sha = _load_json_object(path, "--pbs-drill-json")
    if doc.get("schema") != PBS_DRILL_SCHEMA:
        raise ValueError(
            f"--pbs-drill-json schema must be {PBS_DRILL_SCHEMA!r}, got {doc.get('schema')!r}"
        )
    report_sha = _verify_self_hash(doc, hash_key="report_sha256", label="--pbs-drill-json")

    if doc.get("shadow_only") is not True:
        raise ValueError("--pbs-drill-json shadow_only must be true")
    if doc.get("raw_signed_tx_redacted") is not True:
        raise ValueError("--pbs-drill-json raw_signed_tx_redacted must be true")
    for flag, expected in _authority_flags().items():
        if doc.get(flag) is not expected:
            raise ValueError(f"--pbs-drill-json {flag} must be {expected!r}")
    _require_nested_non_authority(doc, "--pbs-drill-json", require_direct_gate_false=True)

    summary = doc.get("summary")
    if not isinstance(summary, Mapping):
        raise ValueError("--pbs-drill-json summary must be a JSON object")
    if summary.get("shadow_only") is not True:
        raise ValueError("--pbs-drill-json summary.shadow_only must be true")
    if summary.get("raw_signed_tx_redacted") is not True:
        raise ValueError("--pbs-drill-json summary.raw_signed_tx_redacted must be true")
    for flag, expected in _authority_flags().items():
        if summary.get(flag) is not expected:
            raise ValueError(f"--pbs-drill-json summary.{flag} must be {expected!r}")

    provenance = doc.get("fork_provenance")
    if not isinstance(provenance, Mapping):
        raise ValueError("--pbs-drill-json fork_provenance must be a JSON object")
    chain_id = _require_strict_int(provenance.get("chain_id"), "pbs_drill.fork_provenance.chain_id")
    if chain_id != CHAIN_ID:
        raise ValueError(f"pbs_drill.fork_provenance.chain_id must be {CHAIN_ID}, got {chain_id}")
    hardfork = _require_nonempty_str(
        provenance.get("hardfork"), "pbs_drill.fork_provenance.hardfork"
    )
    fork_block_number = _require_strict_int(
        provenance.get("fork_block_number"), "pbs_drill.fork_provenance.fork_block_number", low=0
    )
    fork_block_hash = _require_hash32(
        provenance.get("fork_block_hash"), "pbs_drill.fork_provenance.fork_block_hash"
    )
    probe_size_wei = _parse_nonneg_int_or_decimal_str(
        provenance.get("probe_size_reth_wei"), "pbs_drill.fork_provenance.probe_size_reth_wei"
    )

    all_scenarios_passed = _require_bool(
        doc.get("all_scenarios_passed"), "pbs_drill.all_scenarios_passed"
    )
    all_invariants_passed = _require_bool(
        doc.get("all_invariants_passed"), "pbs_drill.all_invariants_passed"
    )
    collisions_admitted = _require_strict_int(
        doc.get("self_bid_collisions_admitted"), "pbs_drill.self_bid_collisions_admitted", low=0
    )
    collisions_prevented = _require_strict_int(
        doc.get("self_bid_collisions_prevented"), "pbs_drill.self_bid_collisions_prevented", low=0
    )
    if summary.get("all_scenarios_passed") is not all_scenarios_passed:
        raise ValueError("--pbs-drill-json summary.all_scenarios_passed mismatches top-level")
    if summary.get("all_invariants_passed") is not all_invariants_passed:
        raise ValueError("--pbs-drill-json summary.all_invariants_passed mismatches top-level")
    if summary.get("self_bid_collisions_admitted") != collisions_admitted:
        raise ValueError(
            "--pbs-drill-json summary.self_bid_collisions_admitted mismatches top-level"
        )
    if summary.get("self_bid_collisions_prevented") != collisions_prevented:
        raise ValueError(
            "--pbs-drill-json summary.self_bid_collisions_prevented mismatches top-level"
        )

    dynamic_switching = _require_bool(
        summary.get("dynamic_regime_switching_verified"),
        "pbs_drill.summary.dynamic_regime_switching_verified",
    )
    both_executed = _require_bool(
        summary.get("both_atomic_paths_executed_onchain"),
        "pbs_drill.summary.both_atomic_paths_executed_onchain",
    )
    both_natural = _require_opt_bool(
        summary.get("both_atomic_paths_selected_naturally"),
        "pbs_drill.summary.both_atomic_paths_selected_naturally",
    )

    scenarios = doc.get("scenarios")
    if not isinstance(scenarios, Mapping) or not scenarios:
        raise ValueError("--pbs-drill-json scenarios must be a non-empty JSON object")

    verified_gas_samples: dict[str, list[int]] = {mode: [] for mode in _EXECUTOR_MODES}
    verified_scenarios: dict[str, list[str]] = {mode: [] for mode in _EXECUTOR_MODES}
    inventory_scenario_gas_used: int | None = None
    all_scen_passed_observed = True

    for scen_name, scen in sorted(scenarios.items()):
        clean_name = _require_nonempty_str(scen_name, "pbs_drill.scenarios key")
        if not isinstance(scen, Mapping):
            raise ValueError(f"pbs_drill.scenarios[{clean_name!r}] must be a JSON object")
        selection = scen.get("pbs_selection")
        execution = scen.get("execution")
        if not isinstance(selection, Mapping) or not isinstance(execution, Mapping):
            raise ValueError(
                f"pbs_drill.scenarios[{clean_name!r}] missing pbs_selection or execution object"
            )
        scen_passed = _require_bool(
            scen.get("passed"), f"pbs_drill.scenarios[{clean_name!r}].passed"
        )
        if not scen_passed:
            all_scen_passed_observed = False
        raw_mode = selection.get("executor_mode")
        if raw_mode is not None and type(raw_mode) is not str:
            raise ValueError(
                f"pbs_drill.scenarios[{clean_name!r}].pbs_selection.executor_mode invalid"
            )
        scen_exec_executed = (
            _require_bool(
                scen["execution_executed"],
                f"pbs_drill.scenarios[{clean_name!r}].execution_executed",
            )
            if "execution_executed" in scen
            else None
        )
        exec_on_fork = (
            _require_bool(
                execution["executed_on_fork"],
                f"pbs_drill.scenarios[{clean_name!r}].execution.executed_on_fork",
            )
            if "executed_on_fork" in execution
            else None
        )
        if (
            scen_exec_executed is not None
            and exec_on_fork is not None
            and scen_exec_executed is not exec_on_fork
        ):
            raise ValueError(
                f"pbs_drill.scenarios[{clean_name!r}] execution_executed conflicts with "
                "execution.executed_on_fork"
            )
        if raw_mode == "inventory":
            if exec_on_fork is None and scen_exec_executed is None:
                raise ValueError(
                    f"pbs_drill.scenarios[{clean_name!r}] missing execution.executed_on_fork "
                    "or execution_executed"
                )
            executed_on_fork = (
                exec_on_fork if exec_on_fork is not None else bool(scen_exec_executed)
            )
        else:
            executed_on_fork = _require_bool(
                execution.get("executed_on_fork"),
                f"pbs_drill.scenarios[{clean_name!r}].execution.executed_on_fork",
            )

        if executed_on_fork:
            if "path" in execution and execution["path"] is not None:
                _require_nonempty_str(
                    execution["path"],
                    f"pbs_drill.scenarios[{clean_name!r}].execution.path",
                )
            if "calldata_bytes" in execution and execution["calldata_bytes"] is not None:
                _require_strict_int(
                    execution["calldata_bytes"],
                    f"pbs_drill.scenarios[{clean_name!r}].execution.calldata_bytes",
                    low=4,
                )
            status = _require_strict_int(
                execution.get("status"),
                f"pbs_drill.scenarios[{clean_name!r}].execution.status",
                low=0,
            )
            gas_used = _require_strict_int(
                execution.get("gas_used"),
                f"pbs_drill.scenarios[{clean_name!r}].execution.gas_used",
                low=1,
            )
            if raw_mode == "inventory":
                raw_zero_res = (
                    _require_bool(
                        execution["zero_wei_residuals"],
                        f"pbs_drill.scenarios[{clean_name!r}].execution.zero_wei_residuals",
                    )
                    if "zero_wei_residuals" in execution
                    else None
                )
                map_all_zero: bool | None = None
                if "residuals_wei" in execution:
                    raw_res_map = execution["residuals_wei"]
                    if not isinstance(raw_res_map, Mapping) or not raw_res_map:
                        raise ValueError(
                            f"pbs_drill.scenarios[{clean_name!r}].execution.residuals_wei must "
                            "be a non-empty JSON object"
                        )
                    parsed_res_vals: list[int] = []
                    for r_key, r_val in raw_res_map.items():
                        _require_nonempty_str(
                            r_key,
                            f"pbs_drill.scenarios[{clean_name!r}].execution.residuals_wei key",
                        )
                        if type(r_val) is int:
                            parsed_res_vals.append(r_val)
                        elif type(r_val) is str and _SIGNED_DEC_RE.fullmatch(r_val) is not None:
                            parsed_res_vals.append(int(r_val, 10))
                        else:
                            raise ValueError(
                                f"pbs_drill.scenarios[{clean_name!r}].execution.residuals_wei"
                                f"[{r_key!r}] must be a strict integer"
                            )
                    map_all_zero = all(val == 0 for val in parsed_res_vals)
                if (
                    raw_zero_res is not None
                    and map_all_zero is not None
                    and raw_zero_res is not map_all_zero
                ):
                    raise ValueError(
                        f"pbs_drill.scenarios[{clean_name!r}].execution.zero_wei_residuals "
                        "conflicts with residuals_wei"
                    )
                if raw_zero_res is None and map_all_zero is None:
                    raise ValueError(
                        f"pbs_drill.scenarios[{clean_name!r}].execution missing "
                        "zero_wei_residuals or residuals_wei"
                    )
                zero_residuals = raw_zero_res if raw_zero_res is not None else bool(map_all_zero)
                dust_sentinel_ok = (
                    _require_bool(
                        execution["dust_sentinel_preserved"],
                        f"pbs_drill.scenarios[{clean_name!r}].execution.dust_sentinel_preserved",
                    )
                    if "dust_sentinel_preserved" in execution
                    else True
                )
                if status == 1 and zero_residuals and dust_sentinel_ok:
                    verified_gas_samples["inventory"].append(gas_used)
                    verified_scenarios["inventory"].append(clean_name)
                    if clean_name == "regime_high_base_fee_inventory":
                        inventory_scenario_gas_used = gas_used
            else:
                zero_residuals = _require_bool(
                    execution.get("zero_wei_residuals"),
                    f"pbs_drill.scenarios[{clean_name!r}].execution.zero_wei_residuals",
                )
                if raw_mode in _ATOMIC_MODES and status == 1 and zero_residuals:
                    verified_gas_samples[raw_mode].append(gas_used)
                    verified_scenarios[raw_mode].append(clean_name)
        elif execution.get("gas_used") is not None:
            raise ValueError(
                f"pbs_drill.scenarios[{clean_name!r}].execution.gas_used must not be set "
                "when not executed on fork"
            )

    if all_scenarios_passed is not all_scen_passed_observed:
        raise ValueError(
            f"pbs_drill.all_scenarios_passed ({all_scenarios_passed}) conflicts with scenarios"
        )

    executed_atomic_gas_used: dict[str, int | None] = {}
    declared_gas_map = summary.get("executed_atomic_gas_used")
    if declared_gas_map is not None:
        if not isinstance(declared_gas_map, Mapping) or set(declared_gas_map) != set(_ATOMIC_MODES):
            raise ValueError(
                "pbs_drill.summary.executed_atomic_gas_used must carry exact keys "
                f"{list(_ATOMIC_MODES)!r}"
            )
        for mode in _ATOMIC_MODES:
            declared_val = _require_opt_strict_int(
                declared_gas_map[mode],
                f"pbs_drill.summary.executed_atomic_gas_used.{mode}",
                low=1,
            )
            observed = verified_gas_samples[mode]
            if declared_val is None:
                if observed:
                    raise ValueError(
                        f"pbs_drill.summary.executed_atomic_gas_used.{mode} is null despite "
                        "verified on-chain execution in scenarios"
                    )
            elif declared_val not in observed:
                raise ValueError(
                    f"pbs_drill.summary.executed_atomic_gas_used.{mode} ({declared_val}) does "
                    "not match any verified scenario execution"
                )
            executed_atomic_gas_used[mode] = declared_val
    else:
        for mode in _ATOMIC_MODES:
            observed = verified_gas_samples[mode]
            executed_atomic_gas_used[mode] = _lower_median(observed) if observed else None

    expected_both_executed = all(
        executed_atomic_gas_used[mode] is not None for mode in _ATOMIC_MODES
    )
    if both_executed is not expected_both_executed:
        raise ValueError(
            f"pbs_drill.summary.both_atomic_paths_executed_onchain ({both_executed}) conflicts "
            f"with verified scenario executions ({expected_both_executed})"
        )

    observed_inv = verified_gas_samples["inventory"]
    executed_inventory_gas_used: int | None
    if "executed_inventory_gas_used" in summary:
        declared_inv = _require_opt_strict_int(
            summary["executed_inventory_gas_used"],
            "pbs_drill.summary.executed_inventory_gas_used",
            low=1,
        )
        if declared_inv is None:
            if observed_inv:
                raise ValueError(
                    "pbs_drill.summary.executed_inventory_gas_used is null despite verified "
                    "on-chain inventory execution in scenarios"
                )
            executed_inventory_gas_used = None
        else:
            if not observed_inv or declared_inv not in observed_inv:
                raise ValueError(
                    f"pbs_drill.summary.executed_inventory_gas_used ({declared_inv}) does not "
                    "match any verified inventory scenario execution"
                )
            if (
                inventory_scenario_gas_used is not None
                and declared_inv != inventory_scenario_gas_used
            ):
                raise ValueError(
                    f"pbs_drill.summary.executed_inventory_gas_used ({declared_inv}) mismatches "
                    "scenarios['regime_high_base_fee_inventory'].execution.gas_used "
                    f"({inventory_scenario_gas_used})"
                )
            executed_inventory_gas_used = declared_inv
    elif inventory_scenario_gas_used is not None:
        executed_inventory_gas_used = inventory_scenario_gas_used
    else:
        executed_inventory_gas_used = _lower_median(observed_inv) if observed_inv else None

    expected_all_three = expected_both_executed and (executed_inventory_gas_used is not None)
    if "all_three_paths_executed_onchain" in summary:
        all_three_executed = _require_bool(
            summary["all_three_paths_executed_onchain"],
            "pbs_drill.summary.all_three_paths_executed_onchain",
        )
        if all_three_executed is not expected_all_three:
            raise ValueError(
                f"pbs_drill.summary.all_three_paths_executed_onchain ({all_three_executed}) "
                f"conflicts with verified scenario executions ({expected_all_three})"
            )
    else:
        all_three_executed = expected_all_three

    rust_consensus = _parse_optional_pbs_rust_consensus(summary.get("rust_dual_engine_consensus"))
    lifecycle_cal = _parse_optional_pbs_lifecycle_calibration(summary.get("lifecycle_calibration"))

    pbs_summary = {
        "schema": PBS_DRILL_SCHEMA,
        "report_sha256": report_sha,
        "hardfork": hardfork,
        "fork_block_number": fork_block_number,
        "fork_block_hash": fork_block_hash,
        "probe_size_reth_wei": str(probe_size_wei),
        "all_scenarios_passed": all_scenarios_passed,
        "all_invariants_passed": all_invariants_passed,
        "self_bid_collisions_admitted": collisions_admitted,
        "self_bid_collisions_prevented": collisions_prevented,
        "dynamic_regime_switching_verified": dynamic_switching,
        "both_atomic_paths_executed_onchain": both_executed,
        "both_atomic_paths_selected_naturally": both_natural,
        "all_three_paths_executed_onchain": all_three_executed,
        "executed_atomic_gas_used": executed_atomic_gas_used,
        "executed_inventory_gas_used": executed_inventory_gas_used,
        "rust_dual_engine_consensus": rust_consensus,
        "lifecycle_calibration": lifecycle_cal,
    }
    digest_entry = {
        "filename": path.name,
        "schema": PBS_DRILL_SCHEMA,
        "file_sha256": file_sha,
        "report_sha256": report_sha,
    }
    return pbs_summary, digest_entry, verified_scenarios


def _parse_lifecycle_rust_parity(
    raw: object,
    *,
    model_sha256: str,
    pool_count: int,
    min_observations: int,
) -> dict[str, Any] | None:
    if raw is None:
        return None
    label = "lifecycle.rust_lifecycle_shadow"
    if not isinstance(raw, Mapping):
        raise ValueError(f"{label} must be a JSON object")
    if raw.get("mode") != "shadow":
        raise ValueError(f"{label}.mode must be 'shadow'")
    for flag, expected in _authority_flags().items():
        if raw.get(flag) is not expected:
            raise ValueError(f"{label}.{flag} must be {expected!r}")

    py_sha = _require_sha256(raw.get("python_model_sha256"), f"{label}.python_model_sha256")
    if py_sha != model_sha256:
        raise ValueError(f"{label}.python_model_sha256 conflicts with lifecycle_model.model_sha256")
    raw_rust_sha = raw.get("rust_model_sha256")
    rust_sha: str | None = (
        None
        if raw_rust_sha is None
        else _require_nonempty_str(raw_rust_sha, f"{label}.rust_model_sha256")
    )
    sha_matched = _require_bool(
        raw.get("exact_model_sha256_matched"), f"{label}.exact_model_sha256_matched"
    )
    dict_matched = _require_bool(raw.get("exact_dict_matched"), f"{label}.exact_dict_matched")
    if sha_matched and (
        rust_sha is None or _SHA256_RE.fullmatch(rust_sha) is None or rust_sha != py_sha
    ):
        raise ValueError(f"{label}.exact_model_sha256_matched conflicts with digests")
    if dict_matched and not sha_matched:
        raise ValueError(f"{label}.exact_dict_matched cannot be true without sha256 match")

    obs_count = _require_strict_int(
        raw.get("observations_count"), f"{label}.observations_count", low=0
    )
    if obs_count < min_observations:
        raise ValueError(f"{label}.observations_count below sum of per-pool observations")
    rust_pool_count = _require_strict_int(raw.get("pool_count"), f"{label}.pool_count", low=0)
    if rust_pool_count != pool_count:
        raise ValueError(f"{label}.pool_count conflicts with lifecycle_model.pool_count")
    mismatches = _require_strict_int(
        raw.get("mismatches_count"), f"{label}.mismatches_count", low=0
    )
    all_matched = sha_matched and dict_matched
    if all_matched and mismatches != 0:
        raise ValueError(f"{label}.mismatches_count must be 0 when parity matched")
    if not all_matched and mismatches == 0:
        raise ValueError(f"{label}.mismatches_count must be >= 1 when parity diverged")

    py_us = _require_strict_int(
        raw.get("python_lifecycle_us"), f"{label}.python_lifecycle_us", low=1
    )
    rust_us = _require_strict_int(raw.get("rust_lifecycle_us"), f"{label}.rust_lifecycle_us", low=1)
    raw_ratio = raw.get("speedup_ratio")
    if not isinstance(raw_ratio, Mapping) or set(raw_ratio) != _FRACTION_KEYS:
        raise ValueError(f"{label}.speedup_ratio must be {{numerator, denominator}}")
    ratio_num = _require_strict_int(
        raw_ratio["numerator"], f"{label}.speedup_ratio.numerator", low=1
    )
    ratio_den = _require_strict_int(
        raw_ratio["denominator"], f"{label}.speedup_ratio.denominator", low=1
    )
    expected_ratio = Fraction(py_us, rust_us)
    if ratio_num != expected_ratio.numerator or ratio_den != expected_ratio.denominator:
        raise ValueError(
            f"{label}.speedup_ratio conflicts with python_lifecycle_us/rust_lifecycle_us"
        )

    return {
        "exact_model_sha256_matched": sha_matched,
        "exact_dict_matched": dict_matched,
        "python_model_sha256": py_sha,
        "rust_model_sha256": rust_sha,
        "observations_count": obs_count,
        "pool_count": rust_pool_count,
        "mismatches_count": mismatches,
        "python_lifecycle_us": py_us,
        "rust_lifecycle_us": rust_us,
        "speedup_ratio": {"numerator": ratio_num, "denominator": ratio_den},
    }


def load_verified_lifecycle(path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load and fail-closed verify ``oasis.opportunity-lifecycle-report.v1``."""
    doc, file_sha = _load_json_object(path, "--lifecycle-json")
    if doc.get("schema") != LIFECYCLE_REPORT_SCHEMA:
        raise ValueError(
            f"--lifecycle-json schema must be {LIFECYCLE_REPORT_SCHEMA!r}, "
            f"got {doc.get('schema')!r}"
        )
    report_sha = _verify_self_hash(doc, hash_key="report_sha256", label="--lifecycle-json")
    if _require_strict_int(doc.get("chain_id"), "lifecycle.chain_id") != CHAIN_ID:
        raise ValueError(f"--lifecycle-json chain_id must be {CHAIN_ID}")
    if _require_strict_int(doc.get("requests_used"), "lifecycle.requests_used", low=0) != 0:
        raise ValueError("--lifecycle-json requests_used must be 0")
    for flag, expected in _authority_flags().items():
        if doc.get(flag) is not expected:
            raise ValueError(f"--lifecycle-json {flag} must be {expected!r}")
    _require_nested_non_authority(doc, "--lifecycle-json", require_direct_gate_false=True)

    merged_blocks = _require_strict_int(
        doc.get("merged_blocks_count"), "lifecycle.merged_blocks_count", low=0
    )
    model = doc.get("lifecycle_model")
    if not isinstance(model, Mapping):
        raise ValueError("--lifecycle-json lifecycle_model must be a JSON object")
    if model.get("schema") != LIFECYCLE_MODEL_SCHEMA:
        raise ValueError(
            f"--lifecycle-json lifecycle_model.schema must be {LIFECYCLE_MODEL_SCHEMA!r}"
        )
    if not verify_lifecycle_model_seal(model):
        raise ValueError("--lifecycle-json lifecycle_model failed verify_lifecycle_model_seal")
    model_sha = _require_sha256(model.get("model_sha256"), "lifecycle.lifecycle_model.model_sha256")

    raw_lags = model.get("lags")
    if not isinstance(raw_lags, list) or not raw_lags:
        raise ValueError("lifecycle.lifecycle_model.lags must be a non-empty list of ints")
    lags = [
        _require_strict_int(item, "lifecycle.lifecycle_model.lags[]", low=1) for item in raw_lags
    ]
    if lags != sorted(set(lags)):
        raise ValueError("lifecycle.lifecycle_model.lags must be strictly ascending and unique")

    total_observations = _require_strict_int(
        model.get("total_observations"), "lifecycle.lifecycle_model.total_observations", low=0
    )
    pool_count = _require_strict_int(
        model.get("pool_count"), "lifecycle.lifecycle_model.pool_count", low=0
    )
    raw_tier_counts = model.get("tier_counts")
    if not isinstance(raw_tier_counts, Mapping) or set(raw_tier_counts) != _SCHEDULING_TIER_SET:
        raise ValueError("lifecycle.lifecycle_model.tier_counts must carry exact scheduling tiers")
    tier_counts = {
        tier: _require_strict_int(
            raw_tier_counts[tier], f"lifecycle.lifecycle_model.tier_counts.{tier}", low=0
        )
        for tier in SCHEDULING_TIERS
    }
    if sum(tier_counts.values()) != pool_count:
        raise ValueError("lifecycle tier_counts sum disagrees with pool_count")

    raw_pools = model.get("pools")
    if not isinstance(raw_pools, Mapping) or len(raw_pools) != pool_count:
        raise ValueError("lifecycle.lifecycle_model.pools must match pool_count")

    pools_summary: dict[str, dict[str, Any]] = {}
    counted_tiers: dict[str, int] = dict.fromkeys(SCHEDULING_TIERS, 0)
    obs_sum = 0
    for pool_id, profile in sorted(raw_pools.items()):
        clean_pool_id = _require_nonempty_str(pool_id, "lifecycle.pools key")
        if not isinstance(profile, Mapping):
            raise ValueError(f"lifecycle.pools[{clean_pool_id!r}] must be a JSON object")
        p_label = f"lifecycle.pools[{clean_pool_id}]"
        if "pool_id" in profile and profile["pool_id"] != clean_pool_id:
            raise ValueError(f"{p_label}.pool_id mismatch")
        venue = _require_nonempty_str(profile.get("venue"), f"{p_label}.venue")
        route_family = _require_nonempty_str(profile.get("route_family"), f"{p_label}.route_family")
        obs_count = _require_strict_int(
            profile.get("observations_count"), f"{p_label}.observations_count", low=1
        )
        if obs_count > merged_blocks:
            raise ValueError(f"{p_label}.observations_count exceeds merged_blocks_count")
        obs_sum += obs_count
        tier = profile.get("scheduling_tier")
        if type(tier) is not str or tier not in _SCHEDULING_TIER_SET:
            raise ValueError(f"{p_label}.scheduling_tier invalid")
        counted_tiers[tier] += 1
        sufficient = _require_bool(
            profile.get("sufficient_samples"), f"{p_label}.sufficient_samples"
        )
        price_churn_bps = _require_opt_strict_int(
            profile.get("price_change_rate_bps"),
            f"{p_label}.price_change_rate_bps",
            low=0,
            high=BPS_SCALE,
        )
        liq_churn_bps = _require_opt_strict_int(
            profile.get("liquidity_change_rate_bps"),
            f"{p_label}.liquidity_change_rate_bps",
            low=0,
            high=BPS_SCALE,
        )
        burn_comp_bps = _require_strict_int(
            profile.get("burn_competition_rate_bps"),
            f"{p_label}.burn_competition_rate_bps",
            low=0,
            high=BPS_SCALE,
        )
        lag1_bps = _require_opt_strict_int(
            profile.get("lag1_survival_net_rate_bps"),
            f"{p_label}.lag1_survival_net_rate_bps",
            low=0,
            high=BPS_SCALE,
        )
        raw_lag_metrics = profile.get("lag_metrics")
        if not isinstance(raw_lag_metrics, Mapping):
            raise ValueError(f"{p_label}.lag_metrics must be a JSON object")

        lag2_bps: int | None = None
        lag5_bps: int | None = None
        if "1" in raw_lag_metrics:
            l1 = raw_lag_metrics["1"]
            if not isinstance(l1, Mapping):
                raise ValueError(f"{p_label}.lag_metrics['1'] must be a JSON object")
            l1_bps = _require_opt_strict_int(
                l1.get("survival_net_rate_bps"),
                f"{p_label}.lag_metrics['1'].survival_net_rate_bps",
                low=0,
                high=BPS_SCALE,
            )
            if l1_bps != lag1_bps:
                raise ValueError(f"{p_label}.lag1_survival_net_rate_bps conflicts with lag_metrics")
        if "2" in raw_lag_metrics:
            l2 = raw_lag_metrics["2"]
            if not isinstance(l2, Mapping):
                raise ValueError(f"{p_label}.lag_metrics['2'] must be a JSON object")
            lag2_bps = _require_opt_strict_int(
                l2.get("survival_net_rate_bps"),
                f"{p_label}.lag_metrics['2'].survival_net_rate_bps",
                low=0,
                high=BPS_SCALE,
            )
        if "5" in raw_lag_metrics:
            l5 = raw_lag_metrics["5"]
            if not isinstance(l5, Mapping):
                raise ValueError(f"{p_label}.lag_metrics['5'] must be a JSON object")
            lag5_bps = _require_opt_strict_int(
                l5.get("survival_net_rate_bps"),
                f"{p_label}.lag_metrics['5'].survival_net_rate_bps",
                low=0,
                high=BPS_SCALE,
            )

        pools_summary[clean_pool_id] = {
            "venue": venue,
            "route_family": route_family,
            "observations_count": obs_count,
            "scheduling_tier": tier,
            "sufficient_samples": sufficient,
            "price_change_rate_bps": price_churn_bps,
            "liquidity_change_rate_bps": liq_churn_bps,
            "burn_competition_rate_bps": burn_comp_bps,
            "lag1_survival_net_rate_bps": lag1_bps,
            "lag2_survival_net_rate_bps": lag2_bps,
            "lag5_survival_net_rate_bps": lag5_bps,
        }

    if counted_tiers != tier_counts:
        raise ValueError("lifecycle tier_counts disagrees with pool profiles")
    if obs_sum != total_observations:
        raise ValueError("lifecycle total_observations disagrees with sum of pool observations")

    ev_raw = doc.get("fast_vs_slow_ev_comparison")
    if not isinstance(ev_raw, Mapping):
        raise ValueError("--lifecycle-json fast_vs_slow_ev_comparison must be a JSON object")
    ev_avail = _require_bool(
        ev_raw.get("comparison_available"),
        "lifecycle.fast_vs_slow_ev_comparison.comparison_available",
    )
    blocks_eval = _require_strict_int(
        ev_raw.get("blocks_evaluated"),
        "lifecycle.fast_vs_slow_ev_comparison.blocks_evaluated",
        low=0,
    )
    raw_elig = _require_strict_int(
        ev_raw.get("raw_eligible_blocks"),
        "lifecycle.fast_vs_slow_ev_comparison.raw_eligible_blocks",
        low=0,
    )
    cal_elig = _require_strict_int(
        ev_raw.get("calibrated_eligible_blocks"),
        "lifecycle.fast_vs_slow_ev_comparison.calibrated_eligible_blocks",
        low=0,
    )
    slow_to_fast = _require_strict_int(
        ev_raw.get("slow_to_fast_flips"),
        "lifecycle.fast_vs_slow_ev_comparison.slow_to_fast_flips",
        low=0,
    )
    fast_to_slow = _require_strict_int(
        ev_raw.get("fast_to_slow_flips"),
        "lifecycle.fast_vs_slow_ev_comparison.fast_to_slow_flips",
        low=0,
    )
    slow_to_none = _require_strict_int(
        ev_raw.get("slow_to_none_drops"),
        "lifecycle.fast_vs_slow_ev_comparison.slow_to_none_drops",
        low=0,
    )
    fast_to_none = _require_strict_int(
        ev_raw.get("fast_to_none_drops"),
        "lifecycle.fast_vs_slow_ev_comparison.fast_to_none_drops",
        low=0,
    )
    if (
        blocks_eval > merged_blocks
        or raw_elig > blocks_eval
        or cal_elig > blocks_eval
        or slow_to_fast + fast_to_slow + slow_to_none + fast_to_none > blocks_eval
    ):
        raise ValueError("lifecycle fast_vs_slow_ev_comparison counts exceed evaluated bounds")

    rust_parity = _parse_lifecycle_rust_parity(
        doc.get("rust_lifecycle_shadow"),
        model_sha256=model_sha,
        pool_count=pool_count,
        min_observations=obs_sum,
    )

    summary = {
        "schema": LIFECYCLE_REPORT_SCHEMA,
        "report_sha256": report_sha,
        "model_sha256": model_sha,
        "merged_blocks_count": merged_blocks,
        "total_observations": total_observations,
        "pool_count": pool_count,
        "lags": lags,
        "tier_counts": tier_counts,
        "pools": pools_summary,
        "ev_comparison": {
            "comparison_available": ev_avail,
            "blocks_evaluated": blocks_eval,
            "raw_eligible_blocks": raw_elig,
            "calibrated_eligible_blocks": cal_elig,
            "slow_to_fast_flips": slow_to_fast,
            "fast_to_slow_flips": fast_to_slow,
            "slow_to_none_drops": slow_to_none,
            "fast_to_none_drops": fast_to_none,
        },
        "rust_parity": rust_parity,
    }
    digest_entry = {
        "filename": path.name,
        "schema": LIFECYCLE_REPORT_SCHEMA,
        "file_sha256": file_sha,
        "report_sha256": report_sha,
        "model_sha256": model_sha,
    }
    return summary, digest_entry


# ---------------------------------------------------------------------------
# Pure-integer closeout synthesizer
# ---------------------------------------------------------------------------


def _build_empirical_regime_validation(summary: Mapping[str, Any]) -> dict[str, Any]:
    tbf = summary["true_base_fee_regime_matrix"]
    bidding = summary["bidding_channel_matrix"]
    burn_size = summary["burn_size_matrix"]
    rc_burned = summary["route_class_reth_burned_wei"]

    true_base_fee_buckets: dict[str, dict[str, Any]] = {}
    for key in _BASE_FEE_BUCKET_KEYS:
        bucket = tbf[key]
        total = bucket["total_receipts"]
        rc_counts = bucket["route_class_counts"]
        inv_cnt = rc_counts["inventory_only"]
        dir_cnt = rc_counts["direct_eth_reth"]
        wst_cnt = rc_counts["wsteth_two_hop"]
        true_base_fee_buckets[key] = {
            "total_receipts": total,
            "inventory_only_count": inv_cnt,
            "inventory_only_share_bps": _share_bps_or_none(inv_cnt, total),
            "direct_eth_reth_count": dir_cnt,
            "direct_eth_reth_share_bps": _share_bps_or_none(dir_cnt, total),
            "wsteth_two_hop_count": wst_cnt,
            "wsteth_two_hop_share_bps": _share_bps_or_none(wst_cnt, total),
            "total_reth_burned_wei": bucket["total_reth_burned_wei"],
        }

    low_b = true_base_fee_buckets["lt_0_1_gwei"]
    mid_b = true_base_fee_buckets["0_3_to_0_6_gwei"]
    high_b = true_base_fee_buckets["0_6_to_1_5_gwei"]
    gte_1_5_b = true_base_fee_buckets["gte_1_5_gwei"]

    low_tot = low_b["total_receipts"]
    low_inv = low_b["inventory_only_count"]
    elevated_tot = mid_b["total_receipts"] + high_b["total_receipts"] + gte_1_5_b["total_receipts"]
    elevated_inv = (
        mid_b["inventory_only_count"]
        + high_b["inventory_only_count"]
        + gte_1_5_b["inventory_only_count"]
    )
    elevated_share_bps = _share_bps_or_none(elevated_inv, elevated_tot)
    inventory_share_rises: bool | None = (
        None
        if low_tot == 0 or elevated_tot == 0
        else (elevated_inv * low_tot > low_inv * elevated_tot)
    )

    above_0_6_tot = high_b["total_receipts"] + gte_1_5_b["total_receipts"]
    high_wsteth = high_b["wsteth_two_hop_count"] + gte_1_5_b["wsteth_two_hop_count"]
    wsteth_eliminated: bool | None = None if above_0_6_tot == 0 else (high_wsteth == 0)

    bidding_channels: dict[str, dict[str, Any]] = {}
    for rc in _CORE_GAS_ROUTE_CLASSES:
        entry = bidding[rc]
        known = entry["known_priority_fee_count"]
        bidding_channels[rc] = {
            "known_priority_fee_count": known,
            "unknown_priority_fee_count": entry["unknown_priority_fee_count"],
            "zero_priority_fee_count": entry["zero_priority_fee_count"],
            "positive_priority_fee_count": entry["positive_priority_fee_count"],
            "zero_priority_share_bps": (None if known == 0 else entry["zero_priority_share_bps"]),
            "priority_fee_paid_sum_wei": entry["priority_fee_paid_sum_wei"],
            "median_priority_fee_wei": entry["median_priority_fee_wei"],
        }

    whale_bucket = burn_size["gte_1_0_reth"]
    whale_total = whale_bucket["total_receipts"]
    whale_direct = whale_bucket["route_class_counts"]["direct_eth_reth"]
    whale_direct_bps = _share_bps_or_none(whale_direct, whale_total)

    wsteth_burned_str = rc_burned["wsteth_two_hop"]
    direct_burned_str = rc_burned["direct_eth_reth"]
    wsteth_burned_int = int(wsteth_burned_str, 10)
    direct_burned_int = int(direct_burned_str, 10)
    volume_ratio: dict[str, int] | None = None
    if direct_burned_int > 0:
        frac = Fraction(wsteth_burned_int, direct_burned_int)
        volume_ratio = {"numerator": frac.numerator, "denominator": frac.denominator}

    return {
        "unknown_base_fee_count": summary["unknown_base_fee_count"],
        "low_base_fee_inventory_share_bps": low_b["inventory_only_share_bps"],
        "mid_base_fee_inventory_share_bps": mid_b["inventory_only_share_bps"],
        "high_base_fee_inventory_share_bps": high_b["inventory_only_share_bps"],
        "elevated_base_fee_inventory_share_bps": elevated_share_bps,
        "high_base_fee_wsteth_receipts": high_wsteth,
        "above_0_6_gwei_total_receipts": above_0_6_tot,
        "inventory_share_rises_with_base_fee": inventory_share_rises,
        "wsteth_eliminated_above_0_6_gwei": wsteth_eliminated,
        "inventory_zero_priority_share_bps": bidding_channels["inventory_only"][
            "zero_priority_share_bps"
        ],
        "direct_zero_priority_share_bps": bidding_channels["direct_eth_reth"][
            "zero_priority_share_bps"
        ],
        "wsteth_zero_priority_share_bps": bidding_channels["wsteth_two_hop"][
            "zero_priority_share_bps"
        ],
        "burn_size_direct_whale_share_bps": whale_direct_bps,
        "burn_size_whale_total_receipts": whale_total,
        "burn_size_whale_direct_receipts": whale_direct,
        "wsteth_reth_burned_wei": wsteth_burned_str,
        "direct_reth_burned_wei": direct_burned_str,
        "wsteth_vs_direct_volume_ratio": volume_ratio,
        "true_base_fee_buckets": true_base_fee_buckets,
        "bidding_channels": bidding_channels,
    }


def _build_gas_comparison(
    *,
    executor_mode: str,
    mainnet_route_class: str,
    executed_gas: int,
    executed_scenarios: Sequence[str],
    mainnet_quantiles: Mapping[str, int | None],
) -> dict[str, Any]:
    sample_count = _require_strict_int(mainnet_quantiles["n"], "mainnet_quantiles.n", low=0)
    mainnet_min = mainnet_quantiles["min"]
    mainnet_p25 = mainnet_quantiles["p25"]
    mainnet_median = mainnet_quantiles["median"]

    if sample_count == 0 or mainnet_min is None or mainnet_p25 is None or mainnet_median is None:
        return {
            "executor_mode": executor_mode,
            "mainnet_route_class": mainnet_route_class,
            "executed_gas_used": executed_gas,
            "executed_scenarios": list(executed_scenarios),
            "mainnet_sample_count": sample_count,
            "mainnet_min_gas": None,
            "mainnet_p25_gas": None,
            "mainnet_median_gas": None,
            "delta_vs_median_gas": None,
            "savings_vs_median_bps": None,
            "delta_vs_p25_gas": None,
            "savings_vs_p25_bps": None,
            "delta_vs_min_gas": None,
            "savings_vs_min_bps": None,
            "beats_mainnet_min": None,
        }

    return {
        "executor_mode": executor_mode,
        "mainnet_route_class": mainnet_route_class,
        "executed_gas_used": executed_gas,
        "executed_scenarios": list(executed_scenarios),
        "mainnet_sample_count": sample_count,
        "mainnet_min_gas": mainnet_min,
        "mainnet_p25_gas": mainnet_p25,
        "mainnet_median_gas": mainnet_median,
        "delta_vs_median_gas": executed_gas - mainnet_median,
        "savings_vs_median_bps": (
            None if mainnet_median <= 0 else _savings_bps(mainnet_median, executed_gas)
        ),
        "delta_vs_p25_gas": executed_gas - mainnet_p25,
        "savings_vs_p25_bps": (
            None if mainnet_p25 <= 0 else _savings_bps(mainnet_p25, executed_gas)
        ),
        "delta_vs_min_gas": executed_gas - mainnet_min,
        "savings_vs_min_bps": (
            None if mainnet_min <= 0 else _savings_bps(mainnet_min, executed_gas)
        ),
        "beats_mainnet_min": executed_gas < mainnet_min,
    }


def _build_executor_gas_benchmarks(
    attribution_summary: Mapping[str, Any],
    pbs_summary: Mapping[str, Any] | None,
    pbs_scenarios: Mapping[str, list[str]] | None,
) -> dict[str, Any]:
    raw_gas = attribution_summary["gas_used_by_route_class"]
    mainnet_gas: dict[str, dict[str, int | None]] = {
        rc: {
            "n": raw_gas[rc]["n"],
            "min": raw_gas[rc]["min"],
            "p25": raw_gas[rc]["p25"],
            "median": raw_gas[rc]["median"],
            "p75": raw_gas[rc]["p75"],
            "max": raw_gas[rc]["max"],
        }
        for rc in _CORE_GAS_ROUTE_CLASSES
    }

    if pbs_summary is None:
        return {
            "mainnet_gas_used_by_route_class": mainnet_gas,
            "pbs_drill_summary": None,
            "osaka_anvil_vs_mainnet": None,
        }

    executed_map = pbs_summary["executed_atomic_gas_used"]
    comparisons: dict[str, dict[str, Any] | None] = {}
    for mode in _ATOMIC_MODES:
        executed_gas = executed_map[mode]
        if executed_gas is None:
            comparisons[mode] = None
        else:
            mainnet_rc = _EXECUTOR_MODE_TO_MAINNET_CLASS[mode]
            comparisons[mode] = _build_gas_comparison(
                executor_mode=mode,
                mainnet_route_class=mainnet_rc,
                executed_gas=executed_gas,
                executed_scenarios=[] if pbs_scenarios is None else pbs_scenarios[mode],
                mainnet_quantiles=mainnet_gas[mainnet_rc],
            )

    executed_inv_gas = pbs_summary.get("executed_inventory_gas_used")
    inv_quantiles = mainnet_gas["inventory_only"]
    inv_n = inv_quantiles["n"]
    if executed_inv_gas is not None and inv_n is not None and inv_n > 0:
        comparisons["inventory"] = _build_gas_comparison(
            executor_mode="inventory",
            mainnet_route_class="inventory_only",
            executed_gas=executed_inv_gas,
            executed_scenarios=[] if pbs_scenarios is None else pbs_scenarios["inventory"],
            mainnet_quantiles=inv_quantiles,
        )

    return {
        "mainnet_gas_used_by_route_class": mainnet_gas,
        "pbs_drill_summary": dict(pbs_summary),
        "osaka_anvil_vs_mainnet": comparisons,
    }


def seal_campaign_closeout_report(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` over all fields except ``report_sha256``."""
    body = {k: v for k, v in fields.items() if k != "report_sha256"}
    _reject_floats(body, "report")
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


def build_campaign_closeout(
    *,
    dashboard_json: Path,
    attribution_json: Path,
    pbs_drill_json: Path | None = None,
    lifecycle_json: Path | None = None,
    target_runs: int = DEFAULT_TARGET_RUNS,
) -> dict[str, Any]:
    """Load, verify, and synthesize sealed closeout JSON (zero RPC, zero floats)."""
    checked_target = _require_strict_int(target_runs, "--target-runs", low=1)
    dashboard_data, dashboard_digest = load_verified_dashboard(dashboard_json)
    attribution_doc, attribution_digest = load_verified_attribution(attribution_json)

    pbs_summary: dict[str, Any] | None = None
    pbs_digest: dict[str, Any] | None = None
    pbs_scenarios: dict[str, list[str]] | None = None
    if pbs_drill_json is not None:
        pbs_summary, pbs_digest, pbs_scenarios = load_verified_pbs_drill(pbs_drill_json)

    lifecycle_summary: dict[str, Any] | None = None
    lifecycle_digest: dict[str, Any] | None = None
    if lifecycle_json is not None:
        lifecycle_summary, lifecycle_digest = load_verified_lifecycle(lifecycle_json)

    attr_summary = attribution_doc["summary"]
    runs_completed = dashboard_data["runs_completed"]
    forward_event_span_seconds = dashboard_data["forward_event_span_seconds"]
    zero_gap_verified = dashboard_data["zero_gap_verified"]
    seven_day_window_satisfied = _seven_day_window_satisfied(
        runs_completed=runs_completed,
        target_runs=checked_target,
        zero_gap_verified=zero_gap_verified,
        forward_event_span_seconds=forward_event_span_seconds,
    )
    campaign_progress = {
        "runs_completed": runs_completed,
        "target_runs": checked_target,
        "completion_bps": _completion_bps(runs_completed, checked_target),
        "campaign_complete": runs_completed >= checked_target,
        "from_block": dashboard_data["from_block"],
        "to_block": dashboard_data["to_block"],
        "blocks_span": dashboard_data["blocks_span"],
        "zero_gap_verified": zero_gap_verified,
        "forward_event_span_seconds": forward_event_span_seconds,
        "seven_day_window_satisfied": seven_day_window_satisfied,
        "unique_receipts": attr_summary["unique_receipts"],
        "conservation_verified_count": attr_summary["conservation_verified_count"],
        "attribution_runs_scanned": attribution_doc["runs_scanned"],
        "attribution_raw_logs_verified_runs": attribution_doc["raw_logs_verified_runs"],
        "total_reth_burned_wei": attr_summary["total_reth_burned_wei"],
        "total_eth_redeemed_wei": attr_summary["total_eth_redeemed_wei"],
        "requests_used": dashboard_data["requests_used"],
        "rpc_cost_usd_micros": dashboard_data["rpc_cost_usd_micros"],
    }

    report = seal_campaign_closeout_report(
        {
            "schema": CLOSEOUT_SCHEMA,
            "chain_id": CHAIN_ID,
            "requests_used": 0,
            "campaign_progress": campaign_progress,
            "empirical_regime_validation": _build_empirical_regime_validation(attr_summary),
            "executor_gas_benchmarks": _build_executor_gas_benchmarks(
                attr_summary, pbs_summary, pbs_scenarios
            ),
            "lifecycle_summary": lifecycle_summary,
            "input_digests": {
                "dashboard": dashboard_digest,
                "attribution": attribution_digest,
                "pbs_drill": pbs_digest,
                "lifecycle": lifecycle_digest,
            },
            "safety_and_gate_status": _safety_and_gate_status(),
            **_authority_flags(),
        }
    )
    if not verify_campaign_closeout_report(report):
        raise ValueError("internal error: generated closeout report failed self-verification")
    return report


# ---------------------------------------------------------------------------
# Fail-closed verifier for ``oasis.reth-campaign-closeout.v1``
# ---------------------------------------------------------------------------


def _is_sha256(value: object) -> bool:
    return type(value) is str and _SHA256_RE.fullmatch(value) is not None


def _is_nonneg_int(value: object) -> bool:
    return type(value) is int and value >= 0


def _is_pos_int(value: object) -> bool:
    return type(value) is int and value >= 1


def _is_bps_or_none(value: object) -> bool:
    return value is None or (type(value) is int and 0 <= value <= BPS_SCALE)


def _is_nonneg_dec_str(value: object) -> bool:
    return type(value) is str and _NONNEG_DEC_RE.fullmatch(value) is not None


def _verify_progress(progress: object) -> bool:
    if not isinstance(progress, Mapping):
        return False
    prog_keys = set(progress)
    if prog_keys not in (_LEGACY_PROGRESS_KEYS, _PROGRESS_KEYS):
        return False
    runs = progress["runs_completed"]
    target = progress["target_runs"]
    comp_bps = progress["completion_bps"]
    complete = progress["campaign_complete"]
    from_blk = progress["from_block"]
    to_blk = progress["to_block"]
    span = progress["blocks_span"]
    zero_gap = progress["zero_gap_verified"]
    receipts = progress["unique_receipts"]
    cons = progress["conservation_verified_count"]
    attr_runs = progress["attribution_runs_scanned"]
    attr_raw = progress["attribution_raw_logs_verified_runs"]
    reqs = progress["requests_used"]
    cost = progress["rpc_cost_usd_micros"]
    base_ok = (
        _is_nonneg_int(runs)
        and _is_pos_int(target)
        and type(comp_bps) is int
        and comp_bps == _completion_bps(runs, target)
        and type(complete) is bool
        and complete is (runs >= target)
        and _is_nonneg_int(from_blk)
        and _is_nonneg_int(to_blk)
        and to_blk >= from_blk
        and type(span) is int
        and span == to_blk - from_blk + 1
        and type(zero_gap) is bool
        and _is_nonneg_int(receipts)
        and _is_nonneg_int(cons)
        and cons <= receipts
        and _is_pos_int(attr_runs)
        and _is_nonneg_int(attr_raw)
        and attr_raw <= attr_runs
        and _is_nonneg_dec_str(progress["total_reth_burned_wei"])
        and _is_nonneg_dec_str(progress["total_eth_redeemed_wei"])
        and _is_nonneg_int(reqs)
        and _is_nonneg_int(cost)
    )
    if not base_ok:
        return False
    if prog_keys == _PROGRESS_KEYS:
        span_sec = progress["forward_event_span_seconds"]
        seven_day = progress["seven_day_window_satisfied"]
        if span_sec is not None and not _is_nonneg_int(span_sec):
            return False
        if type(seven_day) is not bool:
            return False
        expected_seven_day = _seven_day_window_satisfied(
            runs_completed=runs,
            target_runs=target,
            zero_gap_verified=zero_gap,
            forward_event_span_seconds=span_sec,
        )
        if seven_day is not expected_seven_day:
            return False
    return True


def _verify_empirical_regime(regime: object, *, unique_receipts: int) -> bool:
    if not isinstance(regime, Mapping) or set(regime) != _REGIME_KEYS:
        return False
    unknown_bf = regime["unknown_base_fee_count"]
    if not _is_nonneg_int(unknown_bf) or unknown_bf > unique_receipts:
        return False

    buckets = regime["true_base_fee_buckets"]
    if not isinstance(buckets, Mapping) or set(buckets) != _BASE_FEE_BUCKET_SET:
        return False
    bucket_receipts_sum = 0
    for key in _BASE_FEE_BUCKET_KEYS:
        entry = buckets[key]
        if not isinstance(entry, Mapping) or set(entry) != _REGIME_BUCKET_KEYS:
            return False
        tot = entry["total_receipts"]
        inv = entry["inventory_only_count"]
        direc = entry["direct_eth_reth_count"]
        wst = entry["wsteth_two_hop_count"]
        if not (
            _is_nonneg_int(tot)
            and _is_nonneg_int(inv)
            and _is_nonneg_int(direc)
            and _is_nonneg_int(wst)
            and inv + direc + wst <= tot
            and _is_nonneg_dec_str(entry["total_reth_burned_wei"])
        ):
            return False
        if (
            entry["inventory_only_share_bps"] != _share_bps_or_none(inv, tot)
            or entry["direct_eth_reth_share_bps"] != _share_bps_or_none(direc, tot)
            or entry["wsteth_two_hop_share_bps"] != _share_bps_or_none(wst, tot)
        ):
            return False
        bucket_receipts_sum += tot
    if bucket_receipts_sum != unique_receipts - unknown_bf:
        return False

    low_b = buckets["lt_0_1_gwei"]
    mid_b = buckets["0_3_to_0_6_gwei"]
    high_b = buckets["0_6_to_1_5_gwei"]
    gte_1_5_b = buckets["gte_1_5_gwei"]
    if (
        regime["low_base_fee_inventory_share_bps"] != low_b["inventory_only_share_bps"]
        or regime["mid_base_fee_inventory_share_bps"] != mid_b["inventory_only_share_bps"]
        or regime["high_base_fee_inventory_share_bps"] != high_b["inventory_only_share_bps"]
    ):
        return False

    low_tot = low_b["total_receipts"]
    low_inv = low_b["inventory_only_count"]
    elev_tot = mid_b["total_receipts"] + high_b["total_receipts"] + gte_1_5_b["total_receipts"]
    elev_inv = (
        mid_b["inventory_only_count"]
        + high_b["inventory_only_count"]
        + gte_1_5_b["inventory_only_count"]
    )
    if regime["elevated_base_fee_inventory_share_bps"] != _share_bps_or_none(elev_inv, elev_tot):
        return False
    expected_rises = (
        None if low_tot == 0 or elev_tot == 0 else (elev_inv * low_tot > low_inv * elev_tot)
    )
    if regime["inventory_share_rises_with_base_fee"] is not expected_rises:
        return False

    above_0_6_tot = high_b["total_receipts"] + gte_1_5_b["total_receipts"]
    high_wst = high_b["wsteth_two_hop_count"] + gte_1_5_b["wsteth_two_hop_count"]
    if (
        type(regime["above_0_6_gwei_total_receipts"]) is not int
        or regime["above_0_6_gwei_total_receipts"] != above_0_6_tot
        or type(regime["high_base_fee_wsteth_receipts"]) is not int
        or regime["high_base_fee_wsteth_receipts"] != high_wst
    ):
        return False
    expected_elim = None if above_0_6_tot == 0 else (high_wst == 0)
    if regime["wsteth_eliminated_above_0_6_gwei"] is not expected_elim:
        return False

    bidding = regime["bidding_channels"]
    if not isinstance(bidding, Mapping) or set(bidding) != _CORE_GAS_ROUTE_CLASS_SET:
        return False
    for rc in _CORE_GAS_ROUTE_CLASSES:
        ch = bidding[rc]
        if not isinstance(ch, Mapping) or set(ch) != _BIDDING_SUMMARY_KEYS:
            return False
        known = ch["known_priority_fee_count"]
        unknown = ch["unknown_priority_fee_count"]
        zero = ch["zero_priority_fee_count"]
        pos = ch["positive_priority_fee_count"]
        med = ch["median_priority_fee_wei"]
        if not (
            _is_nonneg_int(known)
            and _is_nonneg_int(unknown)
            and _is_nonneg_int(zero)
            and _is_nonneg_int(pos)
            and zero + pos == known
            and ch["zero_priority_share_bps"] == _share_bps_or_none(zero, known)
            and _is_nonneg_dec_str(ch["priority_fee_paid_sum_wei"])
        ):
            return False
        if known == 0 and med is not None:
            return False
        if known > 0 and not _is_nonneg_int(med):
            return False
    if (
        regime["inventory_zero_priority_share_bps"]
        != bidding["inventory_only"]["zero_priority_share_bps"]
        or regime["direct_zero_priority_share_bps"]
        != bidding["direct_eth_reth"]["zero_priority_share_bps"]
        or regime["wsteth_zero_priority_share_bps"]
        != bidding["wsteth_two_hop"]["zero_priority_share_bps"]
    ):
        return False

    whale_tot = regime["burn_size_whale_total_receipts"]
    whale_dir = regime["burn_size_whale_direct_receipts"]
    if not (
        _is_nonneg_int(whale_tot)
        and _is_nonneg_int(whale_dir)
        and whale_dir <= whale_tot
        and whale_tot <= unique_receipts
        and regime["burn_size_direct_whale_share_bps"] == _share_bps_or_none(whale_dir, whale_tot)
    ):
        return False

    if not (
        _is_nonneg_dec_str(regime["wsteth_reth_burned_wei"])
        and _is_nonneg_dec_str(regime["direct_reth_burned_wei"])
    ):
        return False
    wst_wei = int(regime["wsteth_reth_burned_wei"], 10)
    dir_wei = int(regime["direct_reth_burned_wei"], 10)
    ratio = regime["wsteth_vs_direct_volume_ratio"]
    if dir_wei == 0:
        if ratio is not None:
            return False
    else:
        if not isinstance(ratio, Mapping) or set(ratio) != _FRACTION_KEYS:
            return False
        num = ratio["numerator"]
        den = ratio["denominator"]
        if not (_is_nonneg_int(num) and _is_pos_int(den) and math.gcd(num, den) == 1):
            return False
        expected_frac = Fraction(wst_wei, dir_wei)
        if num != expected_frac.numerator or den != expected_frac.denominator:
            return False
    return True


def _verify_gas_quantiles(entry: object) -> bool:
    if not isinstance(entry, Mapping) or set(entry) != _GAS_QUANTILE_KEYS:
        return False
    n = entry["n"]
    if not _is_nonneg_int(n):
        return False
    vals = [entry[k] for k in ("min", "p25", "median", "p75", "max")]
    if n == 0:
        return all(v is None for v in vals)
    if not all(_is_nonneg_int(v) for v in vals):
        return False
    g_min, g_p25, g_med, g_p75, g_max = vals
    return (
        g_min is not None
        and g_p25 is not None
        and g_med is not None
        and g_p75 is not None
        and g_max is not None
        and g_min <= g_p25 <= g_med <= g_p75 <= g_max
    )


def _verify_gas_comparison_entry(
    entry: object,
    *,
    mode: str,
    expected_gas: int,
    mainnet_quantiles: Mapping[str, int | None],
) -> bool:
    if not isinstance(entry, Mapping) or set(entry) != _GAS_COMPARISON_KEYS:
        return False
    expected_rc = _EXECUTOR_MODE_TO_MAINNET_CLASS[mode]
    if (
        entry["executor_mode"] != mode
        or entry["mainnet_route_class"] != expected_rc
        or type(entry["executed_gas_used"]) is not int
        or entry["executed_gas_used"] != expected_gas
    ):
        return False
    scens = entry["executed_scenarios"]
    if not isinstance(scens, list) or not all(type(s) is str and bool(s) for s in scens):
        return False
    rebuilt = _build_gas_comparison(
        executor_mode=mode,
        mainnet_route_class=expected_rc,
        executed_gas=expected_gas,
        executed_scenarios=scens,
        mainnet_quantiles=mainnet_quantiles,
    )
    return dict(entry) == rebuilt


def _verify_executor_gas_benchmarks(
    gas_bench: object,
    *,
    pbs_digest: Mapping[str, Any] | None,
) -> bool:
    if not isinstance(gas_bench, Mapping) or set(gas_bench) != _GAS_BENCHMARKS_KEYS:
        return False
    mainnet = gas_bench["mainnet_gas_used_by_route_class"]
    if not isinstance(mainnet, Mapping) or set(mainnet) != _CORE_GAS_ROUTE_CLASS_SET:
        return False
    if not all(_verify_gas_quantiles(mainnet[rc]) for rc in _CORE_GAS_ROUTE_CLASSES):
        return False

    pbs_summary = gas_bench["pbs_drill_summary"]
    vs_mainnet = gas_bench["osaka_anvil_vs_mainnet"]
    if pbs_digest is None:
        return pbs_summary is None and vs_mainnet is None
    if not isinstance(pbs_summary, Mapping) or not isinstance(vs_mainnet, Mapping):
        return False
    pbs_keys = set(pbs_summary)
    if pbs_keys not in (_LEGACY_PBS_SUMMARY_KEYS, _PBS_SUMMARY_KEYS):
        return False
    has_wave38_pbs = pbs_keys == _PBS_SUMMARY_KEYS
    if (
        pbs_summary["schema"] != PBS_DRILL_SCHEMA
        or pbs_summary["report_sha256"] != pbs_digest["report_sha256"]
        or type(pbs_summary["hardfork"]) is not str
        or not pbs_summary["hardfork"]
        or not _is_nonneg_int(pbs_summary["fork_block_number"])
        or type(pbs_summary["fork_block_hash"]) is not str
        or _HASH32_RE.fullmatch(pbs_summary["fork_block_hash"]) is None
        or not _is_nonneg_dec_str(pbs_summary["probe_size_reth_wei"])
        or type(pbs_summary["all_scenarios_passed"]) is not bool
        or type(pbs_summary["all_invariants_passed"]) is not bool
        or not _is_nonneg_int(pbs_summary["self_bid_collisions_admitted"])
        or not _is_nonneg_int(pbs_summary["self_bid_collisions_prevented"])
        or type(pbs_summary["dynamic_regime_switching_verified"]) is not bool
        or type(pbs_summary["both_atomic_paths_executed_onchain"]) is not bool
        or (
            pbs_summary["both_atomic_paths_selected_naturally"] is not None
            and type(pbs_summary["both_atomic_paths_selected_naturally"]) is not bool
        )
    ):
        return False

    exec_gas_map = pbs_summary["executed_atomic_gas_used"]
    if not isinstance(exec_gas_map, Mapping) or set(exec_gas_map) != set(_ATOMIC_MODES):
        return False
    expected_both = all(exec_gas_map[m] is not None for m in _ATOMIC_MODES)
    if pbs_summary["both_atomic_paths_executed_onchain"] is not expected_both:
        return False

    inv_gas: int | None = None
    if has_wave38_pbs:
        raw_all_three = pbs_summary["all_three_paths_executed_onchain"]
        raw_inv_gas = pbs_summary["executed_inventory_gas_used"]
        if type(raw_all_three) is not bool:
            return False
        if raw_inv_gas is not None:
            if not _is_pos_int(raw_inv_gas):
                return False
            inv_gas = raw_inv_gas
        if raw_all_three is not (expected_both and inv_gas is not None):
            return False

    inv_n = mainnet["inventory_only"]["n"]
    expect_inventory_cmp = inv_gas is not None and inv_n is not None and inv_n > 0
    expected_vs_keys = set(_EXECUTOR_MODES) if expect_inventory_cmp else set(_ATOMIC_MODES)
    if set(vs_mainnet) != expected_vs_keys:
        return False

    for mode in _ATOMIC_MODES:
        val = exec_gas_map[mode]
        if val is None:
            if vs_mainnet[mode] is not None:
                return False
        else:
            if not _is_pos_int(val):
                return False
            mainnet_rc = _EXECUTOR_MODE_TO_MAINNET_CLASS[mode]
            if not _verify_gas_comparison_entry(
                vs_mainnet[mode],
                mode=mode,
                expected_gas=val,
                mainnet_quantiles=mainnet[mainnet_rc],
            ):
                return False
    if expect_inventory_cmp and (
        inv_gas is None
        or not _verify_gas_comparison_entry(
            vs_mainnet["inventory"],
            mode="inventory",
            expected_gas=inv_gas,
            mainnet_quantiles=mainnet["inventory_only"],
        )
    ):
        return False
    try:
        parsed_rust = _parse_optional_pbs_rust_consensus(pbs_summary["rust_dual_engine_consensus"])
        parsed_cal = _parse_optional_pbs_lifecycle_calibration(pbs_summary["lifecycle_calibration"])
    except ValueError:
        return False
    if pbs_summary["rust_dual_engine_consensus"] is not None and (
        not isinstance(pbs_summary["rust_dual_engine_consensus"], Mapping)
        or dict(pbs_summary["rust_dual_engine_consensus"]) != parsed_rust
    ):
        return False
    return not (
        pbs_summary["lifecycle_calibration"] is not None
        and (
            not isinstance(pbs_summary["lifecycle_calibration"], Mapping)
            or dict(pbs_summary["lifecycle_calibration"]) != parsed_cal
        )
    )


def _verify_lifecycle_summary(
    lifecycle: object,
    *,
    lifecycle_digest: Mapping[str, Any] | None,
) -> bool:
    if lifecycle_digest is None:
        return lifecycle is None
    if not isinstance(lifecycle, Mapping) or set(lifecycle) != _LIFECYCLE_SUMMARY_KEYS:
        return False
    if (
        lifecycle["schema"] != LIFECYCLE_REPORT_SCHEMA
        or lifecycle["report_sha256"] != lifecycle_digest["report_sha256"]
        or lifecycle["model_sha256"] != lifecycle_digest["model_sha256"]
        or not _is_nonneg_int(lifecycle["merged_blocks_count"])
        or not _is_nonneg_int(lifecycle["total_observations"])
        or not _is_nonneg_int(lifecycle["pool_count"])
    ):
        return False
    lags = lifecycle["lags"]
    if (
        not isinstance(lags, list)
        or not lags
        or not all(_is_pos_int(x) for x in lags)
        or lags != sorted(set(lags))
    ):
        return False
    tier_counts = lifecycle["tier_counts"]
    if (
        not isinstance(tier_counts, Mapping)
        or set(tier_counts) != _SCHEDULING_TIER_SET
        or not all(_is_nonneg_int(tier_counts[t]) for t in SCHEDULING_TIERS)
        or sum(tier_counts.values()) != lifecycle["pool_count"]
    ):
        return False
    pools = lifecycle["pools"]
    if not isinstance(pools, Mapping) or len(pools) != lifecycle["pool_count"]:
        return False
    counted_tiers: dict[str, int] = dict.fromkeys(SCHEDULING_TIERS, 0)
    obs_sum = 0
    for pool_id, entry in pools.items():
        if (
            type(pool_id) is not str
            or not pool_id
            or not isinstance(entry, Mapping)
            or set(entry) != _LIFECYCLE_POOL_KEYS
        ):
            return False
        if (
            type(entry["venue"]) is not str
            or not entry["venue"]
            or type(entry["route_family"]) is not str
            or not entry["route_family"]
            or not _is_pos_int(entry["observations_count"])
            or entry["observations_count"] > lifecycle["merged_blocks_count"]
            or entry["scheduling_tier"] not in _SCHEDULING_TIER_SET
            or type(entry["sufficient_samples"]) is not bool
            or not _is_bps_or_none(entry["price_change_rate_bps"])
            or not _is_bps_or_none(entry["liquidity_change_rate_bps"])
            or not (
                type(entry["burn_competition_rate_bps"]) is int
                and 0 <= entry["burn_competition_rate_bps"] <= BPS_SCALE
            )
            or not _is_bps_or_none(entry["lag1_survival_net_rate_bps"])
            or not _is_bps_or_none(entry["lag2_survival_net_rate_bps"])
            or not _is_bps_or_none(entry["lag5_survival_net_rate_bps"])
        ):
            return False
        counted_tiers[entry["scheduling_tier"]] += 1
        obs_sum += entry["observations_count"]
    if counted_tiers != dict(tier_counts) or obs_sum != lifecycle["total_observations"]:
        return False

    ev = lifecycle["ev_comparison"]
    if not isinstance(ev, Mapping) or set(ev) != _LIFECYCLE_EV_KEYS:
        return False
    if (
        type(ev["comparison_available"]) is not bool
        or not _is_nonneg_int(ev["blocks_evaluated"])
        or not _is_nonneg_int(ev["raw_eligible_blocks"])
        or not _is_nonneg_int(ev["calibrated_eligible_blocks"])
        or not _is_nonneg_int(ev["slow_to_fast_flips"])
        or not _is_nonneg_int(ev["fast_to_slow_flips"])
        or not _is_nonneg_int(ev["slow_to_none_drops"])
        or not _is_nonneg_int(ev["fast_to_none_drops"])
        or ev["blocks_evaluated"] > lifecycle["merged_blocks_count"]
        or ev["raw_eligible_blocks"] > ev["blocks_evaluated"]
        or ev["calibrated_eligible_blocks"] > ev["blocks_evaluated"]
        or (
            ev["slow_to_fast_flips"]
            + ev["fast_to_slow_flips"]
            + ev["slow_to_none_drops"]
            + ev["fast_to_none_drops"]
            > ev["blocks_evaluated"]
        )
    ):
        return False

    rp = lifecycle["rust_parity"]
    if rp is not None:
        if not isinstance(rp, Mapping) or set(rp) != _LIFECYCLE_RUST_PARITY_KEYS:
            return False
        if (
            type(rp["exact_model_sha256_matched"]) is not bool
            or type(rp["exact_dict_matched"]) is not bool
            or not _is_sha256(rp["python_model_sha256"])
            or rp["python_model_sha256"] != lifecycle["model_sha256"]
            or (rp["rust_model_sha256"] is not None and type(rp["rust_model_sha256"]) is not str)
            or not _is_nonneg_int(rp["observations_count"])
            or rp["observations_count"] < obs_sum
            or not _is_nonneg_int(rp["pool_count"])
            or rp["pool_count"] != lifecycle["pool_count"]
            or not _is_nonneg_int(rp["mismatches_count"])
            or not _is_pos_int(rp["python_lifecycle_us"])
            or not _is_pos_int(rp["rust_lifecycle_us"])
        ):
            return False
        ratio = rp["speedup_ratio"]
        if not isinstance(ratio, Mapping) or set(ratio) != _FRACTION_KEYS:
            return False
        expected_ratio = Fraction(rp["python_lifecycle_us"], rp["rust_lifecycle_us"])
        if (
            ratio["numerator"] != expected_ratio.numerator
            or ratio["denominator"] != expected_ratio.denominator
        ):
            return False
        all_matched = rp["exact_model_sha256_matched"] and rp["exact_dict_matched"]
        if rp["exact_dict_matched"] and not rp["exact_model_sha256_matched"]:
            return False
        if rp["exact_model_sha256_matched"] and (
            not _is_sha256(rp["rust_model_sha256"])
            or rp["rust_model_sha256"] != rp["python_model_sha256"]
        ):
            return False
        if all_matched and rp["mismatches_count"] != 0:
            return False
        if not all_matched and rp["mismatches_count"] == 0:
            return False
    return True


def _verify_input_digests(digests: object) -> bool:
    if not isinstance(digests, Mapping) or set(digests) != _INPUT_DIGESTS_KEYS:
        return False

    dash = digests["dashboard"]
    if not isinstance(dash, Mapping) or set(dash) != {
        "filename",
        "schema",
        "file_sha256",
        "dashboard_sha256",
        "effective_sha256",
    }:
        return False
    if (
        type(dash["filename"]) is not str
        or not dash["filename"]
        or dash["schema"] != DASHBOARD_SCHEMA
        or not _is_sha256(dash["file_sha256"])
        or (dash["dashboard_sha256"] is not None and not _is_sha256(dash["dashboard_sha256"]))
        or not _is_sha256(dash["effective_sha256"])
    ):
        return False
    expected_eff = (
        dash["dashboard_sha256"] if dash["dashboard_sha256"] is not None else dash["file_sha256"]
    )
    if dash["effective_sha256"] != expected_eff:
        return False

    attr = digests["attribution"]
    if not isinstance(attr, Mapping) or set(attr) != {
        "filename",
        "schema",
        "file_sha256",
        "report_sha256",
    }:
        return False
    if (
        type(attr["filename"]) is not str
        or not attr["filename"]
        or attr["schema"] != CAMPAIGN_ATTRIBUTION_SCHEMA
        or not _is_sha256(attr["file_sha256"])
        or not _is_sha256(attr["report_sha256"])
    ):
        return False

    pbs = digests["pbs_drill"]
    if pbs is not None:
        if not isinstance(pbs, Mapping) or set(pbs) != {
            "filename",
            "schema",
            "file_sha256",
            "report_sha256",
        }:
            return False
        if (
            type(pbs["filename"]) is not str
            or not pbs["filename"]
            or pbs["schema"] != PBS_DRILL_SCHEMA
            or not _is_sha256(pbs["file_sha256"])
            or not _is_sha256(pbs["report_sha256"])
        ):
            return False

    life = digests["lifecycle"]
    if life is not None:
        if not isinstance(life, Mapping) or set(life) != {
            "filename",
            "schema",
            "file_sha256",
            "report_sha256",
            "model_sha256",
        }:
            return False
        if (
            type(life["filename"]) is not str
            or not life["filename"]
            or life["schema"] != LIFECYCLE_REPORT_SCHEMA
            or not _is_sha256(life["file_sha256"])
            or not _is_sha256(life["report_sha256"])
            or not _is_sha256(life["model_sha256"])
        ):
            return False
    return True


def verify_campaign_closeout_report(report: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-campaign-closeout.v1`` invariants and seal."""
    if not isinstance(report, Mapping) or _contains_float(report):
        return False
    if set(report) != _REPORT_KEYS:
        return False
    if report["schema"] != CLOSEOUT_SCHEMA:
        return False
    if type(report["chain_id"]) is not int or report["chain_id"] != CHAIN_ID:
        return False
    if type(report["requests_used"]) is not int or report["requests_used"] != 0:
        return False
    for flag, expected in _authority_flags().items():
        if report[flag] is not expected:
            return False

    safety = report["safety_and_gate_status"]
    if not isinstance(safety, Mapping) or set(safety) != _SAFETY_KEYS:
        return False
    for flag, expected in _authority_flags().items():
        if safety[flag] is not expected:
            return False
    if safety["static_three_pool_5bps_gate_status"] != STATIC_THREE_POOL_5BPS_GATE_STATUS:
        return False

    try:
        _require_nested_non_authority(report, "report", require_direct_gate_false=True)
    except ValueError:
        return False

    if not _verify_input_digests(report["input_digests"]):
        return False
    if not _verify_progress(report["campaign_progress"]):
        return False
    if not _verify_empirical_regime(
        report["empirical_regime_validation"],
        unique_receipts=report["campaign_progress"]["unique_receipts"],
    ):
        return False
    if not _verify_executor_gas_benchmarks(
        report["executor_gas_benchmarks"],
        pbs_digest=report["input_digests"]["pbs_drill"],
    ):
        return False
    if not _verify_lifecycle_summary(
        report["lifecycle_summary"],
        lifecycle_digest=report["input_digests"]["lifecycle"],
    ):
        return False

    declared_sha = report["report_sha256"]
    if type(declared_sha) is not str or _SHA256_RE.fullmatch(declared_sha) is None:
        return False
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    return sha256_hex(canonical_json(body)) == declared_sha


# ---------------------------------------------------------------------------
# Deterministic, pure-integer, zero-float Markdown executive summary renderer
# ---------------------------------------------------------------------------


def _fmt_bps_pct(bps: int | None) -> str:
    if bps is None:
        return "N/A"
    sign = "-" if bps < 0 else ""
    whole, frac = divmod(abs(bps), 100)
    return f"{sign}{whole}.{frac:02d}%"


def _fmt_wei_eth(wei_str: str, *, display_decimals: int = 4) -> str:
    wei = int(wei_str, 10)
    scale = 10 ** (18 - display_decimals)
    scaled = wei // scale
    whole, frac = divmod(scaled, 10**display_decimals)
    return f"{whole:,}.{frac:0{display_decimals}d}"


def _fmt_usd_micros(micros: int) -> str:
    whole, frac = divmod(micros, USD_MICROS_SCALE)
    if frac == 0:
        return f"${whole:,}.00"
    return f"${whole:,}.{frac:06d}"


def _fmt_gwei_or_wei(wei: int | None) -> str:
    if wei is None:
        return "N/A"
    if wei == 0:
        return "0 wei"
    if wei < 1_000_000:
        return f"{wei:,} wei"
    whole, rem = divmod(wei, 1_000_000_000)
    milli_gwei = rem // 1_000_000
    return f"{whole:,}.{milli_gwei:03d} Gwei"


def _fmt_int_or_na(value: int | None) -> str:
    return "N/A" if value is None else f"{value:,}"


def _fmt_signed_int_or_na(value: int | None) -> str:
    if value is None:
        return "N/A"
    return f"+{value:,}" if value > 0 else f"{value:,}"


def _fmt_bool_or_na(value: bool | None) -> str:
    if value is None:
        return "N/A"
    return "true" if value else "false"


def _fmt_ratio(ratio: Mapping[str, int] | None) -> str:
    if ratio is None:
        return "N/A"
    num = ratio["numerator"]
    den = ratio["denominator"]
    scaled = (num * BPS_SCALE) // den
    whole, frac = divmod(scaled, BPS_SCALE)
    return f"{whole}.{frac:04d}x ({num}/{den})"


def _fmt_duration_days_hours(seconds: int | None) -> str:
    """Format non-negative integer seconds as exact days/hours/minutes (zero floats)."""
    if seconds is None:
        return "N/A"
    days, rem = divmod(seconds, 86_400)
    hours, rem = divmod(rem, 3_600)
    minutes, secs = divmod(rem, 60)
    centi_days = (seconds * 100) // 86_400
    d_whole, d_frac = divmod(centi_days, 100)
    if secs == 0:
        return f"{days}d {hours}h {minutes}m ({d_whole}.{d_frac:02d} days, {seconds:,} s)"
    return f"{days}d {hours}h {minutes}m {secs}s ({d_whole}.{d_frac:02d} days, {seconds:,} s)"


def render_campaign_closeout_markdown(report: Mapping[str, Any]) -> str:
    """Render a deterministic, zero-float Markdown executive summary from a verified report."""
    if not verify_campaign_closeout_report(report):
        raise ValueError("cannot render Markdown for unverified or invalid closeout report")

    prog = report["campaign_progress"]
    reg = report["empirical_regime_validation"]
    gas = report["executor_gas_benchmarks"]
    life = report["lifecycle_summary"]
    digests = report["input_digests"]
    safety = report["safety_and_gate_status"]

    span_sec = prog.get("forward_event_span_seconds")
    seven_day = prog.get("seven_day_window_satisfied")
    span_display = _fmt_duration_days_hours(span_sec)
    if seven_day is True:
        window_cert_display = (
            f"YES (604,800+ s, {prog['runs_completed']}/{prog['target_runs']} runs, 0 gaps)"
        )
    else:
        window_cert_display = (
            f"IN_PROGRESS ({prog['runs_completed']}/{prog['target_runs']} runs, "
            f"span {span_display}, zero_gap={_fmt_bool_or_na(prog['zero_gap_verified'])})"
        )

    lines: list[str] = [
        "# Rocket Pool rETH Burn 7-Day Campaign Closeout Executive Report",
        "",
        f"- Schema: `{report['schema']}`",
        f"- Chain ID: `{report['chain_id']}` (Ethereum Mainnet)",
        f"- Closeout Report SHA-256: `{report['report_sha256']}`",
        f"- Closeout Builder RPC Requests Used: `{report['requests_used']}` (offline synthesis)",
        f"- 7.00-Day Window Certified: {window_cert_display}",
        "",
        "## 1. Campaign Progress",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        (
            f"| Runs Completed | {prog['runs_completed']} / {prog['target_runs']} "
            f"({_fmt_bps_pct(prog['completion_bps'])}, `{prog['completion_bps']}` bps) |"
        ),
        f"| Campaign Complete | `{_fmt_bool_or_na(prog['campaign_complete'])}` |",
        f"| Forward Event Span | {span_display} |",
        f"| 7.00-Day Window Certified | {window_cert_display} |",
        (
            f"| Mainnet Block Range | `{prog['from_block']:,}` .. `{prog['to_block']:,}` "
            f"({prog['blocks_span']:,} blocks) |"
        ),
        f"| Zero-Gap Verified | `{_fmt_bool_or_na(prog['zero_gap_verified'])}` |",
        (
            f"| Unique Receipts (Conservation Verified) | `{prog['unique_receipts']:,}` "
            f"(`{prog['conservation_verified_count']:,}`) |"
        ),
        (
            "| Attribution Runs Scanned (Raw Logs Verified) | "
            f"`{prog['attribution_runs_scanned']}` "
            f"(`{prog['attribution_raw_logs_verified_runs']}`) |"
        ),
        (
            f"| Total rETH Burned | {_fmt_wei_eth(prog['total_reth_burned_wei'])} rETH "
            f"(`{prog['total_reth_burned_wei']}` wei) |"
        ),
        (
            f"| Total ETH Redeemed | {_fmt_wei_eth(prog['total_eth_redeemed_wei'])} ETH "
            f"(`{prog['total_eth_redeemed_wei']}` wei) |"
        ),
        f"| Campaign RPC Requests Used | `{prog['requests_used']:,}` |",
        (
            f"| Campaign RPC Cost | {_fmt_usd_micros(prog['rpc_cost_usd_micros'])} "
            f"(`{prog['rpc_cost_usd_micros']}` micro-USD) |"
        ),
        "",
        "## 2. True BaseFee Regime Validation (`true_base_fee_regime_matrix`)",
        "",
        (
            "| True Block BaseFee Bucket | Receipts | `inventory_only` | `direct_eth_reth` | "
            "`wsteth_two_hop` | Total rETH Burned |"
        ),
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]

    for key in _BASE_FEE_BUCKET_KEYS:
        b = reg["true_base_fee_buckets"][key]
        lines.append(
            f"| {_BUCKET_DISPLAY_LABELS[key]} | {b['total_receipts']:,} | "
            f"{_fmt_bps_pct(b['inventory_only_share_bps'])} ({b['inventory_only_count']:,}) | "
            f"{_fmt_bps_pct(b['direct_eth_reth_share_bps'])} ({b['direct_eth_reth_count']:,}) | "
            f"{_fmt_bps_pct(b['wsteth_two_hop_share_bps'])} ({b['wsteth_two_hop_count']:,}) | "
            f"{_fmt_wei_eth(b['total_reth_burned_wei'])} rETH |"
        )

    lines.extend(
        [
            "",
            "| Regime Hypothesis Check | Result |",
            "| --- | --- |",
            f"| Unknown BaseFee Receipts | `{reg['unknown_base_fee_count']:,}` |",
            (
                f"| Low BaseFee (`< 0.1 Gwei`) Inventory Share | "
                f"{_fmt_bps_pct(reg['low_base_fee_inventory_share_bps'])} |"
            ),
            (
                f"| Mid BaseFee (`0.3 - 0.6 Gwei`) Inventory Share | "
                f"{_fmt_bps_pct(reg['mid_base_fee_inventory_share_bps'])} |"
            ),
            (
                f"| High BaseFee (`0.6 - 1.5 Gwei`) Inventory Share | "
                f"{_fmt_bps_pct(reg['high_base_fee_inventory_share_bps'])} |"
            ),
            (
                f"| Elevated (`>= 0.3 Gwei`) Inventory Share | "
                f"{_fmt_bps_pct(reg['elevated_base_fee_inventory_share_bps'])} |"
            ),
            (
                f"| Inventory Share Rises With BaseFee (Exact Rational) | "
                f"`{_fmt_bool_or_na(reg['inventory_share_rises_with_base_fee'])}` |"
            ),
            (
                f"| `wsteth_two_hop` Receipts Above 0.6 Gwei | "
                f"`{reg['high_base_fee_wsteth_receipts']:,}` / "
                f"`{reg['above_0_6_gwei_total_receipts']:,}` |"
            ),
            (
                f"| `wsteth_two_hop` Eliminated Above 0.6 Gwei | "
                f"`{_fmt_bool_or_na(reg['wsteth_eliminated_above_0_6_gwei'])}` |"
            ),
            (
                f"| Whale Burn (`>= 1.0 rETH`) Direct Share | "
                f"{_fmt_bps_pct(reg['burn_size_direct_whale_share_bps'])} "
                f"(`{reg['burn_size_whale_direct_receipts']:,}` / "
                f"`{reg['burn_size_whale_total_receipts']:,}`) |"
            ),
            (
                f"| `wsteth_two_hop` vs `direct_eth_reth` Volume Ratio | "
                f"{_fmt_ratio(reg['wsteth_vs_direct_volume_ratio'])} |"
            ),
            "",
            "## 3. Bidding Channels (`bidding_channel_matrix`)",
            "",
            (
                "| Route Class | Known | Zero Priority | Positive Priority | "
                "Zero-Priority Share | Median Priority Fee | Priority Fee Paid (ETH) |"
            ),
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )

    for rc in _CORE_GAS_ROUTE_CLASSES:
        ch = reg["bidding_channels"][rc]
        lines.append(
            f"| `{rc}` | {ch['known_priority_fee_count']:,} | "
            f"{ch['zero_priority_fee_count']:,} | {ch['positive_priority_fee_count']:,} | "
            f"{_fmt_bps_pct(ch['zero_priority_share_bps'])} | "
            f"{_fmt_gwei_or_wei(ch['median_priority_fee_wei'])} | "
            f"{_fmt_wei_eth(ch['priority_fee_paid_sum_wei'], display_decimals=6)} |"
        )

    lines.extend(
        [
            "",
            "## 4. Executor Gas Benchmarks vs Mainnet",
            "",
            "### 4.1 Mainnet Empirical `gas_used_by_route_class`",
            "",
            "| Route Class | n | Min | p25 | Median | p75 | Max |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )

    for rc in _CORE_GAS_ROUTE_CLASSES:
        q = gas["mainnet_gas_used_by_route_class"][rc]
        lines.append(
            f"| `{rc}` | {q['n']:,} | {_fmt_int_or_na(q['min'])} | {_fmt_int_or_na(q['p25'])} | "
            f"{_fmt_int_or_na(q['median'])} | {_fmt_int_or_na(q['p75'])} | "
            f"{_fmt_int_or_na(q['max'])} |"
        )

    lines.extend(["", "### 4.2 Osaka Anvil Executed Gas vs Mainnet", ""])
    pbs_summary = gas["pbs_drill_summary"]
    vs_mainnet = gas["osaka_anvil_vs_mainnet"]
    if pbs_summary is None or vs_mainnet is None:
        lines.append("PBS drill artifact was not provided (`--pbs-drill-json` omitted).")
    else:
        all_three_exec = pbs_summary.get("all_three_paths_executed_onchain", False)
        inv_gas = pbs_summary.get("executed_inventory_gas_used")
        lines.extend(
            [
                (
                    f"- PBS Drill Fork: `{pbs_summary['hardfork']}` at block "
                    f"`{pbs_summary['fork_block_number']:,}` (`{pbs_summary['fork_block_hash']}`)"
                ),
                (
                    "- Invariants Passed: "
                    f"`{_fmt_bool_or_na(pbs_summary['all_invariants_passed'])}` "
                    "| Self-Bid Collisions Admitted: "
                    f"`{pbs_summary['self_bid_collisions_admitted']}` "
                    f"| Prevented: `{pbs_summary['self_bid_collisions_prevented']}`"
                ),
                (
                    f"- Both Atomic Paths Executed On-Chain: "
                    f"`{_fmt_bool_or_na(pbs_summary['both_atomic_paths_executed_onchain'])}` "
                    f"| Both Selected Naturally: "
                    f"`{_fmt_bool_or_na(pbs_summary['both_atomic_paths_selected_naturally'])}`"
                ),
                (
                    f"- All Three Paths Executed On-Chain: "
                    f"`{_fmt_bool_or_na(all_three_exec)}` "
                    f"| `inventory` (`OasisInventoryBurnExecutor`) Executed Gas: "
                    f"`{_fmt_int_or_na(inv_gas)}`"
                ),
                "",
                (
                    "| Executor Mode | Mainnet Route | Executed Gas | Mainnet Median | "
                    "Delta vs Median | Savings vs Median | Delta vs p25 | Mainnet Min | "
                    "Delta vs Min | Beats Mainnet Min |"
                ),
                "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
            ]
        )
        modes_to_render = _EXECUTOR_MODES if "inventory" in vs_mainnet else _ATOMIC_MODES
        for mode in modes_to_render:
            comp = vs_mainnet[mode]
            mainnet_rc = _EXECUTOR_MODE_TO_MAINNET_CLASS[mode]
            mode_label = (
                "`inventory` (`OasisInventoryBurnExecutor`)" if mode == "inventory" else f"`{mode}`"
            )
            if comp is None:
                lines.append(
                    f"| {mode_label} | `{mainnet_rc}` | N/A | N/A | N/A | N/A | N/A | N/A | "
                    "N/A | N/A |"
                )
            else:
                lines.append(
                    f"| {mode_label} | `{mainnet_rc}` | {comp['executed_gas_used']:,} | "
                    f"{_fmt_int_or_na(comp['mainnet_median_gas'])} | "
                    f"{_fmt_signed_int_or_na(comp['delta_vs_median_gas'])} | "
                    f"{_fmt_bps_pct(comp['savings_vs_median_bps'])} | "
                    f"{_fmt_signed_int_or_na(comp['delta_vs_p25_gas'])} | "
                    f"{_fmt_int_or_na(comp['mainnet_min_gas'])} | "
                    f"{_fmt_signed_int_or_na(comp['delta_vs_min_gas'])} | "
                    f"`{_fmt_bool_or_na(comp['beats_mainnet_min'])}` |"
                )

    lines.extend(["", "## 5. Opportunity Lifecycle & Decay Summary", ""])
    if life is None:
        lines.append(
            "Lifecycle calibration artifact was not provided (`--lifecycle-json` omitted)."
        )
    else:
        ev = life["ev_comparison"]
        lines.extend(
            [
                (
                    f"- Model SHA-256: `{life['model_sha256']}` | Merged Blocks: "
                    f"`{life['merged_blocks_count']:,}` | Observations: "
                    f"`{life['total_observations']:,}` | Pools: `{life['pool_count']}`"
                ),
                (
                    f"- Fast vs Slow Calibrated EV: blocks evaluated `{ev['blocks_evaluated']:,}`, "
                    f"slow->fast flips `{ev['slow_to_fast_flips']:,}`, "
                    f"fast->slow flips `{ev['fast_to_slow_flips']:,}`"
                ),
            ]
        )
        rp = life["rust_parity"]
        if rp is not None:
            lines.append(
                f"- Rust Lifecycle Parity: exact_model_sha256_matched="
                f"`{_fmt_bool_or_na(rp['exact_model_sha256_matched'])}`, "
                f"exact_dict_matched=`{_fmt_bool_or_na(rp['exact_dict_matched'])}`, "
                f"mismatches=`{rp['mismatches_count']}`, "
                f"speedup={_fmt_ratio(rp['speedup_ratio'])}"
            )
        lines.extend(
            [
                "",
                (
                    "| Pool ID | Venue | Tier | Obs | Price Churn | Liq Churn | "
                    "Lag-1 Survival | Lag-5 Survival |"
                ),
                "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for pool_id, p in sorted(life["pools"].items()):
            lines.append(
                f"| `{pool_id}` | `{p['venue']}` | `{p['scheduling_tier']}` | "
                f"{p['observations_count']:,} | {_fmt_bps_pct(p['price_change_rate_bps'])} | "
                f"{_fmt_bps_pct(p['liquidity_change_rate_bps'])} | "
                f"{_fmt_bps_pct(p['lag1_survival_net_rate_bps'])} | "
                f"{_fmt_bps_pct(p['lag5_survival_net_rate_bps'])} |"
            )

    lines.extend(
        [
            "",
            "## 6. Sealed Input Artifact Digests",
            "",
            "| Artifact | Schema | File SHA-256 | Declared Seal SHA-256 |",
            "| --- | --- | --- | --- |",
            (
                f"| `dashboard` ({digests['dashboard']['filename']}) | "
                f"`{digests['dashboard']['schema']}` | "
                f"`{digests['dashboard']['file_sha256']}` | "
                f"`{digests['dashboard']['effective_sha256']}` |"
            ),
            (
                f"| `attribution` ({digests['attribution']['filename']}) | "
                f"`{digests['attribution']['schema']}` | "
                f"`{digests['attribution']['file_sha256']}` | "
                f"`{digests['attribution']['report_sha256']}` |"
            ),
        ]
    )
    if digests["pbs_drill"] is not None:
        p_dig = digests["pbs_drill"]
        lines.append(
            f"| `pbs_drill` ({p_dig['filename']}) | `{p_dig['schema']}` | "
            f"`{p_dig['file_sha256']}` | `{p_dig['report_sha256']}` |"
        )
    if digests["lifecycle"] is not None:
        l_dig = digests["lifecycle"]
        lines.append(
            f"| `lifecycle` ({l_dig['filename']}) | `{l_dig['schema']}` | "
            f"`{l_dig['file_sha256']}` | `{l_dig['report_sha256']}` |"
        )

    lines.extend(
        [
            "",
            "## 7. Explicit Non-Authority & Gate Boundary",
            "",
            "| Safety / Gate Invariant | Locked Value |",
            "| --- | --- |",
            f"| `execution_eligible` | `{_fmt_bool_or_na(safety['execution_eligible'])}` |",
            f"| `release_permitted` | `{_fmt_bool_or_na(safety['release_permitted'])}` |",
            f"| `promotion_evaluated` | `{_fmt_bool_or_na(safety['promotion_evaluated'])}` |",
            (
                f"| `counts_toward_direct_5bps_gate` | "
                f"`{_fmt_bool_or_na(safety['counts_toward_direct_5bps_gate'])}` |"
            ),
            (
                f"| `static_three_pool_5bps_gate_status` | "
                f"`{safety['static_three_pool_5bps_gate_status']}` |"
            ),
            "",
            (
                "This offline closeout report summarizes retained shadow/observation artifacts "
                "only. It grants zero signing, broadcast, deployment, or capital authority."
            ),
            "",
        ]
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _pos_int_arg(text: str) -> int:
    if _POS_INT_RE.fullmatch(text) is None:
        raise argparse.ArgumentTypeError(f"expected positive base-10 integer, got {text!r}")
    return int(text, 10)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Offline zero-RPC builder for sealed 7-day rETH burn campaign closeout JSON "
            "(oasis.reth-campaign-closeout.v1) and optional deterministic Markdown summary."
        )
    )
    parser.add_argument(
        "--dashboard-json",
        type=Path,
        required=True,
        help="Path to sealed dashboard.json (oasis.reth-burn-campaign-dashboard.v1).",
    )
    parser.add_argument(
        "--attribution-json",
        type=Path,
        required=True,
        help="Path to verified Wave 35 attribution JSON (oasis.reth-campaign-attribution.v1).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Destination path for sealed closeout JSON (must not exist or be a symlink).",
    )
    parser.add_argument(
        "--pbs-drill-json",
        type=Path,
        default=None,
        help="Optional path to sealed Osaka Anvil PBS drill JSON "
        "(oasis.reth-dynamic-pbs-drill.v1).",
    )
    parser.add_argument(
        "--lifecycle-json",
        type=Path,
        default=None,
        help="Optional path to sealed lifecycle report JSON "
        "(oasis.opportunity-lifecycle-report.v1).",
    )
    parser.add_argument(
        "--target-runs",
        type=_pos_int_arg,
        default=DEFAULT_TARGET_RUNS,
        help=(
            f"Target campaign run count (positive base-10 integer, default: {DEFAULT_TARGET_RUNS})."
        ),
    )
    parser.add_argument(
        "--markdown-out",
        type=Path,
        default=None,
        help="Optional destination path for deterministic Markdown executive summary "
        "(must not exist or be a symlink).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        _validate_new_output_path(args.out, "--out")
        if args.markdown_out is not None:
            _validate_new_output_path(args.markdown_out, "--markdown-out")
            if args.out.resolve() == args.markdown_out.resolve():
                raise ValueError("--out and --markdown-out must refer to distinct paths")

        report = build_campaign_closeout(
            dashboard_json=args.dashboard_json,
            attribution_json=args.attribution_json,
            pbs_drill_json=args.pbs_drill_json,
            lifecycle_json=args.lifecycle_json,
            target_runs=args.target_runs,
        )
        markdown_text: str | None = None
        if args.markdown_out is not None:
            markdown_text = render_campaign_closeout_markdown(report)

        write_exclusive_canonical_json(args.out, report)
        if args.markdown_out is not None and markdown_text is not None:
            write_exclusive_markdown(args.markdown_out, markdown_text)
    except (ValueError, TypeError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    prog = report["campaign_progress"]
    summary_out = {
        "schema": report["schema"],
        "report_sha256": report["report_sha256"],
        "out": str(args.out),
        "markdown_out": None if args.markdown_out is None else str(args.markdown_out),
        "runs_completed": prog["runs_completed"],
        "target_runs": prog["target_runs"],
        "completion_bps": prog["completion_bps"],
        "campaign_complete": prog["campaign_complete"],
        "forward_event_span_seconds": prog["forward_event_span_seconds"],
        "seven_day_window_satisfied": prog["seven_day_window_satisfied"],
        "unique_receipts": prog["unique_receipts"],
        **_authority_flags(),
    }
    print(canonical_json(summary_out).decode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
