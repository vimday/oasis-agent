"""Opportunity radar read model. GET-only; bundles are size-bounded and SHA-256 verified."""

import json
import math
import os
import re
import stat
from collections import Counter
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query

from ..models.common import sha256_hex
from .console_contract import validate_projection
from .deps import AppState, State

router = APIRouter(prefix="/api/v1/radar", tags=["radar"])

_RADAR_SCHEMAS = ("oasis-opportunity-radar-v1", "oasis-opportunity-radar-v2")
_RADAR_JSON_LIMIT = 2 * 1024 * 1024
_METADATA_KEYS = frozenset({"schema_version", "mode", "observed_at_ms", "execution_eligible"})
_UNCONFIGURED_DETAIL = "opportunity radar run not configured"
_CORRUPT_DETAIL = "opportunity radar bundle unavailable or corrupt"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CANONICAL_UINT_STR_RE = re.compile(r"^(?:0|[1-9][0-9]*)$")
_CANONICAL_POS_UINT_STR_RE = re.compile(r"^[1-9][0-9]*$")
_GWEI_DECIMAL_STR_RE = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$")
_MINIPOOL_ORACLE_SCHEMA = "oasis.reth-minipool-oracle-backtest.v1"
_WSTETH_FORWARD_SCHEMA = "oasis.reth-wsteth-forward-replay.v1"
_ROUTE_ARBITER_ANALYSIS_SCHEMA = "oasis.reth-route-arbiter-analysis.v1"
_ROUTE_ARBITER_JOINT_REPLAY_SCHEMA = "oasis.reth-joint-arbiter-replay.v1"
_ROUTE_ARBITER_SCHEMAS = frozenset(
    {_ROUTE_ARBITER_ANALYSIS_SCHEMA, _ROUTE_ARBITER_JOINT_REPLAY_SCHEMA}
)
_OPPORTUNITY_LIFECYCLE_SCHEMA = "oasis.opportunity-lifecycle-report.v1"
_LIFECYCLE_TIERS = ("fast_only", "bounded_combo", "deep_combo", "insufficient_evidence")
_LIFECYCLE_TIER_SET = frozenset(_LIFECYCLE_TIERS)
_BPS_DENOM = 10_000
_MINIPOOL_SHARE_SOURCES = frozenset(
    {"onchain_multicall_verified", "offline_protocol_formula_diagnostic", "mixed"}
)
_WAVE_RESEARCH_SECTION_KEYS = (
    "reth_minipool_oracle",
    "reth_wsteth_forward",
    "reth_route_arbiter",
    "opportunity_lifecycle",
)
_DIRECT_QUOTE_STATUSES = frozenset(
    {"within_threshold", "outside_threshold", "insufficient_evidence"}
)


def _finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("non-finite radar number")
    return value


def _radar_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Validate every object, including engine payloads returned verbatim."""
    section = dict(pairs)
    if len(section) != len(pairs):
        raise ValueError("duplicate radar field")
    for key in ("execution_eligible", "release_permitted"):
        if key in section and section[key] is not False:
            raise ValueError(f"radar {key} must be false")
    return section


def _read_bounded_json(path: Path) -> tuple[dict[str, Any], bytes]:
    """Read and parse one non-symlink regular JSON object file within ``_RADAR_JSON_LIMIT``."""
    # Check the open descriptor, so a replacement between lstat and open cannot
    # redirect the read to a symlink or block a worker on a named pipe.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > _RADAR_JSON_LIMIT:
            raise ValueError("expected a bounded regular radar artifact")
        raw = handle.read(_RADAR_JSON_LIMIT + 1)
    if len(raw) > _RADAR_JSON_LIMIT:
        raise ValueError("radar artifact exceeds bounded size limit")
    parsed = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_radar_object,
        parse_constant=_finite_float,
        parse_float=_finite_float,
    )
    if not isinstance(parsed, dict):
        raise ValueError("radar artifact must be a JSON object")
    validate_projection(parsed)
    return parsed, raw


def _extract_engines(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Extract and validate top-level engine sections from a radar report."""
    engines: dict[str, dict[str, Any]] = {}
    for key, value in report.items():
        if key in _METADATA_KEYS:
            continue
        if not isinstance(key, str) or not isinstance(value, dict):
            raise ValueError("radar engine section must be a JSON object")
        engines[key] = value
    if not engines:
        raise ValueError("radar report must include at least one engine section")
    if "eqn_intelligence_and_launchpad_gate" in engines:
        _validate_catalysts(engines["eqn_intelligence_and_launchpad_gate"])
    allocator = engines.get("stage7_portfolio_allocator")
    if allocator is not None:
        total = _opt_int(allocator, "allocated_total_usd_micros", nonneg=True)
        legacy = _opt_int(allocator, "allocated_usd_micros", nonneg=True)
        if total is not None and legacy is not None and total != legacy:
            raise ValueError("conflicting radar portfolio allocation")
    if "reth_burn_research" in engines:
        _build_reth_burn_sections(engines["reth_burn_research"])
    if "reth_minipool_oracle" in engines:
        engines["reth_minipool_oracle"] = _build_reth_minipool_oracle(
            engines["reth_minipool_oracle"]
        )
    if "reth_wsteth_forward" in engines:
        engines["reth_wsteth_forward"] = _build_reth_wsteth_forward(engines["reth_wsteth_forward"])
    if "reth_route_arbiter" in engines:
        engines["reth_route_arbiter"] = _build_reth_route_arbiter(engines["reth_route_arbiter"])
    if "opportunity_lifecycle" in engines:
        engines["opportunity_lifecycle"] = _build_opportunity_lifecycle(
            engines["opportunity_lifecycle"]
        )
    return engines


def _load_verified_radar(
    state: AppState,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], str]:
    """Load and verify ``evidence_manifest.json`` and ``radar_report.json`` fail-closed."""
    radar_run = state.config.databases.radar_run
    if radar_run is None:
        raise HTTPException(status_code=404, detail=_UNCONFIGURED_DETAIL)
    try:
        manifest, _ = _read_bounded_json(radar_run / "evidence_manifest.json")
        report, report_bytes = _read_bounded_json(radar_run / "radar_report.json")
        digest = sha256_hex(report_bytes)
        expected_digest = manifest.get("radar_report_sha256")
        if not isinstance(expected_digest, str) or digest != expected_digest:
            raise ValueError("radar report SHA-256 mismatch")
        if report.get("execution_eligible") is not False:
            raise ValueError("radar report execution_eligible must be false")
        if manifest.get("execution_eligible") is not False:
            raise ValueError("radar manifest execution_eligible must be false")
        observed = report.get("observed_at_ms")
        if (
            manifest.get("schema_version") != "oasis-opportunity-radar-manifest-v1"
            or report.get("schema_version") not in _RADAR_SCHEMAS
            or report.get("mode") not in ("synthetic", "public-shadow")
            or manifest.get("mode") != report["mode"]
            or type(observed) is not int
            or observed <= 0
            or type(manifest.get("observed_at_ms")) is not int
            or manifest["observed_at_ms"] != observed
        ):
            raise ValueError("invalid or conflicting radar metadata")
        engines = _extract_engines(report)
        _validate_manifest_reth_digests(manifest, engines)
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        # UnicodeDecodeError and json.JSONDecodeError are ValueError subclasses.
        raise HTTPException(status_code=503, detail=_CORRUPT_DETAIL) from exc
    return report, engines, digest


def _opt_int(section: dict[str, Any], key: str, *, nonneg: bool = False) -> int | None:
    if key not in section or section[key] is None:
        return None
    value = section[key]
    if type(value) is not int:
        raise ValueError(f"{key} must be a strict integer")
    if nonneg and value < 0:
        raise ValueError(f"{key} must be non-negative")
    return value


def _opt_number(section: dict[str, Any], key: str) -> int | float | None:
    if key not in section or section[key] is None:
        return None
    value = section[key]
    if type(value) is bool or not isinstance(value, (int, float)):
        raise ValueError(f"{key} must be numeric")
    return value


def _opt_str(section: dict[str, Any], key: str) -> str | None:
    if key not in section or section[key] is None:
        return None
    value = section[key]
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    return value


def _opt_bool(section: dict[str, Any], key: str) -> bool | None:
    if key not in section or section[key] is None:
        return None
    value = section[key]
    if type(value) is not bool:
        raise ValueError(f"{key} must be a boolean")
    return value


def _opt_sha256(section: dict[str, Any], key: str) -> str | None:
    value = _opt_str(section, key)
    if value is not None and _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{key} must be a lowercase 64-hex SHA-256 digest")
    return value


def _empty_reth_campaign() -> dict[str, Any]:
    return {
        "available": False,
        "dashboard_sha256": None,
        "from_block": None,
        "to_block": None,
        "block_span": None,
        "input_slices": None,
        "burns": None,
        "receipts": None,
        "requests_used": None,
        "phase1_gates_passed": None,
        "phase1_gates_total": None,
        "gates": {},
        "promotion_evaluated": False,
    }


def _empty_reth_direct_quote() -> dict[str, Any]:
    return {
        "available": False,
        "report_sha256": None,
        "status": None,
        "plan_pin_matched": None,
        "level_matches": None,
        "curve_pairs": None,
        "paired_transactions": None,
        "known_direct_transactions": None,
        "paired_share_of_known_direct_bps": None,
        "pooled_median_abs_error_bps": None,
        "fixed_size_blockers": [],
    }


def _empty_reth_split_routing() -> dict[str, Any]:
    return {
        "available": False,
        "report_sha256": None,
        "burns_evaluated": None,
        "multitick_feasible": None,
        "single_tick_feasible": None,
        "mega_burns_rescued": None,
        "split_wins_count": None,
        "tri_split_3leg_gas": None,
        "savings_vs_best_single_wei": None,
        "rust_parity_mismatches": None,
    }


def _require_reth_subsection(raw: dict[str, Any], key: str) -> tuple[dict[str, Any] | None, bool]:
    """Validate a rETH subsection; return (active_dict_or_none, explicit_available_true)."""
    sub = raw.get(key)
    if sub is None:
        return None, False
    if not isinstance(sub, dict):
        raise ValueError(f"reth_burn_research.{key} must be a JSON object")
    if "promotion_evaluated" in sub and sub["promotion_evaluated"] is not False:
        raise ValueError(f"reth_burn_research.{key}.promotion_evaluated must be false")
    sub_available = _opt_bool(sub, "available")
    if sub_available is False:
        return None, False
    return sub, sub_available is True


def _build_reth_campaign(raw: dict[str, Any] | None) -> dict[str, Any]:
    if raw is None:
        return _empty_reth_campaign()
    dashboard_sha256 = _opt_sha256(raw, "dashboard_sha256")
    from_block = _opt_int(raw, "from_block", nonneg=True)
    to_block = _opt_int(raw, "to_block", nonneg=True)
    block_span = _opt_int(raw, "block_span", nonneg=True)
    if from_block is not None and to_block is not None:
        if to_block < from_block:
            raise ValueError("campaign to_block precedes from_block")
        if block_span is not None and block_span != to_block - from_block + 1:
            raise ValueError("campaign block_span conflicts with block range")
    input_slices = _opt_int(raw, "input_slices", nonneg=True)
    burns = _opt_int(raw, "burns", nonneg=True)
    receipts = _opt_int(raw, "receipts", nonneg=True)
    requests_used = _opt_int(raw, "requests_used", nonneg=True)
    gates_passed = _opt_int(raw, "phase1_gates_passed", nonneg=True)
    gates_total = _opt_int(raw, "phase1_gates_total", nonneg=True)
    if gates_passed is not None and gates_total is not None and gates_passed > gates_total:
        raise ValueError("campaign phase1_gates_passed exceeds total")
    raw_gates = raw.get("gates")
    gates: dict[str, dict[str, Any]] = {}
    if raw_gates is not None:
        if not isinstance(raw_gates, dict):
            raise ValueError("campaign gates must be a JSON object")
        for gate_name, gate_obj in raw_gates.items():
            if not isinstance(gate_name, str) or not gate_name.strip():
                raise ValueError("campaign gate name must be a non-empty string")
            if not isinstance(gate_obj, dict):
                raise ValueError("campaign gate entry must be a JSON object")
            passed = gate_obj.get("passed")
            if type(passed) is not bool:
                raise ValueError("campaign gate passed must be a boolean")
            detail = _opt_str(gate_obj, "detail")
            status = _opt_str(gate_obj, "status")
            val = gate_obj.get("value")
            if val is not None and type(val) is not int and not isinstance(val, str):
                raise ValueError("campaign gate value must be a strict int, string, or null")
            entry: dict[str, Any] = {"passed": passed}
            if status is not None:
                entry["status"] = status
            if detail is not None:
                entry["detail"] = detail
            if val is not None:
                entry["value"] = val
            gates[gate_name] = entry
        if gates:
            counted_total = len(gates)
            counted_passed = sum(1 for item in gates.values() if item["passed"] is True)
            if gates_total is not None and gates_total != counted_total:
                raise ValueError("campaign phase1_gates_total conflicts with gates")
            if gates_passed is not None and gates_passed != counted_passed:
                raise ValueError("campaign phase1_gates_passed conflicts with gates")
    return {
        "available": True,
        "dashboard_sha256": dashboard_sha256,
        "from_block": from_block,
        "to_block": to_block,
        "block_span": block_span,
        "input_slices": input_slices,
        "burns": burns,
        "receipts": receipts,
        "requests_used": requests_used,
        "phase1_gates_passed": gates_passed,
        "phase1_gates_total": gates_total,
        "gates": gates,
        "promotion_evaluated": False,
    }


def _build_reth_direct_quote(raw: dict[str, Any] | None) -> dict[str, Any]:
    if raw is None:
        return _empty_reth_direct_quote()
    report_sha256 = _opt_sha256(raw, "report_sha256")
    status = _opt_str(raw, "status")
    if status not in _DIRECT_QUOTE_STATUSES:
        raise ValueError("direct_quote_validation status invalid")
    plan_pin_matched = _opt_bool(raw, "plan_pin_matched")
    level_matches = _opt_int(raw, "level_matches", nonneg=True)
    curve_pairs = _opt_int(raw, "curve_pairs", nonneg=True)
    paired_transactions = _opt_int(raw, "paired_transactions", nonneg=True)
    known_direct = _opt_int(raw, "known_direct_transactions", nonneg=True)
    paired_share_bps = _opt_int(raw, "paired_share_of_known_direct_bps", nonneg=True)
    pooled_median_bps = _opt_int(raw, "pooled_median_abs_error_bps", nonneg=True)
    raw_blockers = raw.get("fixed_size_blockers")
    blockers: list[str] = []
    if raw_blockers is not None:
        if not isinstance(raw_blockers, list) or not all(
            isinstance(item, str) and item.strip() for item in raw_blockers
        ):
            raise ValueError("fixed_size_blockers must be a list of non-empty strings")
        blockers = list(raw_blockers)
    if (
        level_matches is not None
        and curve_pairs is not None
        and paired_transactions is not None
        and level_matches + curve_pairs != paired_transactions
    ):
        raise ValueError("direct_quote_validation paired_transactions mismatch")
    if (
        paired_transactions is not None
        and known_direct is not None
        and paired_transactions > known_direct
    ):
        raise ValueError("direct_quote_validation paired_transactions exceeds known direct")
    if paired_share_bps is not None and paired_share_bps > 10_000:
        raise ValueError("direct_quote_validation paired_share_of_known_direct_bps exceeds 10000")
    if status == "within_threshold" and blockers:
        raise ValueError("direct_quote_validation within_threshold cannot have blockers")
    return {
        "available": True,
        "report_sha256": report_sha256,
        "status": status,
        "plan_pin_matched": plan_pin_matched,
        "level_matches": level_matches,
        "curve_pairs": curve_pairs,
        "paired_transactions": paired_transactions,
        "known_direct_transactions": known_direct,
        "paired_share_of_known_direct_bps": paired_share_bps,
        "pooled_median_abs_error_bps": pooled_median_bps,
        "fixed_size_blockers": blockers,
    }


def _build_reth_split_routing(raw: dict[str, Any] | None) -> dict[str, Any]:
    if raw is None:
        return _empty_reth_split_routing()
    report_sha256 = _opt_sha256(raw, "report_sha256")
    burns_evaluated = _opt_int(raw, "burns_evaluated", nonneg=True)
    multitick_feasible = _opt_int(raw, "multitick_feasible", nonneg=True)
    single_tick_feasible = _opt_int(raw, "single_tick_feasible", nonneg=True)
    mega_burns_rescued = _opt_int(raw, "mega_burns_rescued", nonneg=True)
    split_wins_count = _opt_int(raw, "split_wins_count", nonneg=True)
    tri_split_3leg_gas = _opt_int(raw, "tri_split_3leg_gas", nonneg=True)
    savings_wei = _opt_int(raw, "savings_vs_best_single_wei", nonneg=True)
    rust_parity_mismatches = _opt_int(raw, "rust_parity_mismatches", nonneg=True)
    if burns_evaluated is not None:
        for count in (
            multitick_feasible,
            single_tick_feasible,
            mega_burns_rescued,
            split_wins_count,
        ):
            if count is not None and count > burns_evaluated:
                raise ValueError("split_routing count exceeds burns_evaluated")
    if multitick_feasible is not None:
        if mega_burns_rescued is not None and mega_burns_rescued > multitick_feasible:
            raise ValueError("split_routing mega_burns_rescued exceeds multitick_feasible")
        if split_wins_count is not None and split_wins_count > multitick_feasible:
            raise ValueError("split_routing split_wins_count exceeds multitick_feasible")
    if (
        burns_evaluated is not None
        and single_tick_feasible is not None
        and mega_burns_rescued is not None
        and single_tick_feasible + mega_burns_rescued > burns_evaluated
    ):
        raise ValueError(
            "split_routing single_tick_feasible + mega_burns_rescued exceeds burns_evaluated"
        )
    return {
        "available": True,
        "report_sha256": report_sha256,
        "burns_evaluated": burns_evaluated,
        "multitick_feasible": multitick_feasible,
        "single_tick_feasible": single_tick_feasible,
        "mega_burns_rescued": mega_burns_rescued,
        "split_wins_count": split_wins_count,
        "tri_split_3leg_gas": tri_split_3leg_gas,
        "savings_vs_best_single_wei": savings_wei,
        "rust_parity_mismatches": rust_parity_mismatches,
    }


def _build_reth_burn_sections(
    raw: dict[str, Any] | None,
) -> tuple[bool, dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Validate and normalize ``reth_burn_research`` fail-closed."""
    if raw is None:
        return (
            False,
            _empty_reth_campaign(),
            _empty_reth_direct_quote(),
            _empty_reth_split_routing(),
        )
    if raw.get("execution_eligible") is not False:
        raise ValueError("reth_burn_research execution_eligible must be false")
    if raw.get("release_permitted") is not False:
        raise ValueError("reth_burn_research release_permitted must be false")
    if "promotion_evaluated" in raw and raw["promotion_evaluated"] is not False:
        raise ValueError("reth_burn_research promotion_evaluated must be false")
    raw_available = _opt_bool(raw, "available")
    campaign_raw, campaign_explicit = _require_reth_subsection(raw, "campaign")
    direct_raw, direct_explicit = _require_reth_subsection(raw, "direct_quote_validation")
    split_raw, split_explicit = _require_reth_subsection(raw, "split_routing")
    if raw_available is False:
        if campaign_explicit or direct_explicit or split_explicit:
            raise ValueError("conflicting reth_burn_research availability")
        return (
            False,
            _empty_reth_campaign(),
            _empty_reth_direct_quote(),
            _empty_reth_split_routing(),
        )
    campaign = _build_reth_campaign(campaign_raw)
    direct_quote = _build_reth_direct_quote(direct_raw)
    split_routing = _build_reth_split_routing(split_raw)
    any_available = campaign["available"] or direct_quote["available"] or split_routing["available"]
    if raw_available is True and not any_available:
        raise ValueError("reth_burn_research marked available without any available subsection")
    return any_available, campaign, direct_quote, split_routing


def _reject_floats_and_authority(
    obj: Any,
    label: str,
    *,
    require_direct_gate_false: bool = True,
) -> None:
    """Recursively reject any Python float or authorizing/gate-bypass flag."""
    if type(obj) is float:
        raise ValueError(f"{label} forbids floating-point values")
    if isinstance(obj, dict):
        for flag in ("execution_eligible", "release_permitted", "promotion_evaluated"):
            if flag in obj and obj[flag] is not False:
                raise ValueError(f"{label}.{flag} must be false")
        if (
            require_direct_gate_false
            and "counts_toward_direct_5bps_gate" in obj
            and obj["counts_toward_direct_5bps_gate"] is not False
        ):
            raise ValueError(f"{label}.counts_toward_direct_5bps_gate must be false")
        for key, child in obj.items():
            if not isinstance(key, str):
                raise ValueError(f"{label} keys must be strings")
            _reject_floats_and_authority(
                child,
                f"{label}.{key}",
                require_direct_gate_false=require_direct_gate_false,
            )
    elif isinstance(obj, list):
        for idx, child in enumerate(obj):
            _reject_floats_and_authority(
                child,
                f"{label}[{idx}]",
                require_direct_gate_false=require_direct_gate_false,
            )


def _req_nonneg_int(section: dict[str, Any], key: str, label: str) -> int:
    value = section.get(key)
    if type(value) is not int or value < 0:
        raise ValueError(f"{label}.{key} must be a non-negative strict integer")
    return value


def _opt_bps_int(section: dict[str, Any], key: str, label: str) -> int | None:
    if key not in section or section[key] is None:
        return None
    value = section[key]
    if type(value) is not int or value < 0 or value > _BPS_DENOM:
        raise ValueError(f"{label}.{key} must be a strict integer in 0..{_BPS_DENOM}")
    return value


def _req_bps_int(section: dict[str, Any], key: str, label: str) -> int:
    value = section.get(key)
    if type(value) is not int or value < 0 or value > _BPS_DENOM:
        raise ValueError(f"{label}.{key} must be a strict integer in 0..{_BPS_DENOM}")
    return value


def _req_bool(section: dict[str, Any], key: str, label: str) -> bool:
    value = section.get(key)
    if type(value) is not bool:
        raise ValueError(f"{label}.{key} must be a boolean")
    return value


def _req_sha256(section: dict[str, Any], key: str, label: str) -> str:
    value = section.get(key)
    if type(value) is not str or _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{label}.{key} must be a lowercase 64-hex SHA-256 digest")
    return value


def _validate_clean_key(key: Any, label: str) -> str:
    if type(key) is not str or not key or key != key.strip() or any(ord(ch) < 32 for ch in key):
        raise ValueError(f"{label} keys must be non-empty printable strings")
    return key


def _parse_opt_ratio_dict(raw: Any, label: str) -> dict[str, str] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {"numerator", "denominator"}:
        raise ValueError(f"{label} must be a rational {{numerator, denominator}} object or null")
    num = raw["numerator"]
    den = raw["denominator"]
    if (
        type(num) is not str
        or _CANONICAL_UINT_STR_RE.fullmatch(num) is None
        or type(den) is not str
        or _CANONICAL_POS_UINT_STR_RE.fullmatch(den) is None
    ):
        raise ValueError(f"{label} carries invalid rational numerator/denominator")
    return {"numerator": num, "denominator": den}


def _require_wave_non_authority(raw: dict[str, Any], label: str) -> None:
    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        if raw.get(flag) is not False:
            raise ValueError(f"{label}.{flag} must be false")


def _empty_reth_minipool_oracle() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "report_sha256": None,
        "share_source": None,
        "strictly_causal_onchain_verified": None,
        "transactions": None,
        "floor_exact_hits": None,
        "any_candidate_exact_hits": None,
        "natural_32_exact_hits": None,
        "within_1_bps_hits": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_wsteth_forward() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "report_sha256": None,
        "blocks_verified": None,
        "timely_publication_confirmed_pairs": None,
        "total_two_hop_fills": None,
        "parent_predicted_exact_hits": None,
        "natural_v4_swap_validation": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_route_arbiter() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "report_sha256": None,
        "blocks_evaluated": None,
        "overlap_blocks_count": None,
        "route_win_counts": {},
        "self_bid_collisions_admitted": None,
        "crossover_medians_gwei": {},
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_opportunity_lifecycle() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "report_sha256": None,
        "model_sha256": None,
        "merged_blocks_count": None,
        "pool_count": None,
        "tier_counts": {},
        "slow_to_fast_flips": None,
        "pools_summary": {},
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _build_reth_minipool_oracle(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_minipool_oracle`` fail-closed."""
    _reject_floats_and_authority(raw, "reth_minipool_oracle", require_direct_gate_false=True)
    _require_wave_non_authority(raw, "reth_minipool_oracle")
    available = _opt_bool(raw, "available")
    if available is False:
        if any(
            raw.get(field) is not None
            for field in (
                "schema",
                "report_sha256",
                "share_source",
                "strictly_causal_onchain_verified",
                "transactions",
                "floor_exact_hits",
                "any_candidate_exact_hits",
                "natural_32_exact_hits",
                "within_1_bps_hits",
                "any_candidate_within_1_bps_hits",
            )
        ):
            raise ValueError("conflicting reth_minipool_oracle availability")
        return _empty_reth_minipool_oracle()

    if raw.get("schema") != _MINIPOOL_ORACLE_SCHEMA:
        raise ValueError(f"reth_minipool_oracle.schema must be {_MINIPOOL_ORACLE_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", "reth_minipool_oracle")
    share_source = raw.get("share_source")
    if type(share_source) is not str or share_source not in _MINIPOOL_SHARE_SOURCES:
        raise ValueError("reth_minipool_oracle.share_source invalid")
    strictly_causal = _req_bool(raw, "strictly_causal_onchain_verified", "reth_minipool_oracle")
    if strictly_causal and share_source != "onchain_multicall_verified":
        raise ValueError(
            "reth_minipool_oracle.strictly_causal_onchain_verified conflicts with share_source"
        )
    transactions = _req_nonneg_int(raw, "transactions", "reth_minipool_oracle")
    floor_exact_hits = _req_nonneg_int(raw, "floor_exact_hits", "reth_minipool_oracle")
    any_candidate_exact_hits = _req_nonneg_int(
        raw, "any_candidate_exact_hits", "reth_minipool_oracle"
    )
    natural_32_exact_hits = _req_nonneg_int(raw, "natural_32_exact_hits", "reth_minipool_oracle")
    within_1_bps_primary = _opt_int(raw, "within_1_bps_hits", nonneg=True)
    within_1_bps_alias = _opt_int(raw, "any_candidate_within_1_bps_hits", nonneg=True)
    if (
        within_1_bps_primary is not None
        and within_1_bps_alias is not None
        and within_1_bps_primary != within_1_bps_alias
    ):
        raise ValueError("reth_minipool_oracle conflicting within_1_bps_hits")
    within_1_bps_hits = (
        within_1_bps_primary if within_1_bps_primary is not None else within_1_bps_alias
    )
    if floor_exact_hits > any_candidate_exact_hits or any_candidate_exact_hits > transactions:
        raise ValueError("reth_minipool_oracle exact hit counts exceed bounds")
    if natural_32_exact_hits > transactions:
        raise ValueError("reth_minipool_oracle natural_32_exact_hits exceeds transactions")
    if within_1_bps_hits is not None and (
        within_1_bps_hits < any_candidate_exact_hits or within_1_bps_hits > transactions
    ):
        raise ValueError("reth_minipool_oracle within_1_bps_hits out of bounds")
    return {
        "available": True,
        "schema": _MINIPOOL_ORACLE_SCHEMA,
        "report_sha256": report_sha256,
        "share_source": share_source,
        "strictly_causal_onchain_verified": strictly_causal,
        "transactions": transactions,
        "floor_exact_hits": floor_exact_hits,
        "any_candidate_exact_hits": any_candidate_exact_hits,
        "natural_32_exact_hits": natural_32_exact_hits,
        "within_1_bps_hits": within_1_bps_hits,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _build_natural_v4_validation(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("reth_wsteth_forward.natural_v4_swap_validation must be a JSON object")
    for flag in (
        "counts_toward_direct_5bps_gate",
        "counts_toward_two_hop_threshold",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
    ):
        if raw.get(flag) is not False:
            raise ValueError(f"reth_wsteth_forward.natural_v4_swap_validation.{flag} must be false")
    total_natural_buys = _req_nonneg_int(
        raw, "total_natural_buys", "reth_wsteth_forward.natural_v4_swap_validation"
    )
    timely_paired_buys = _req_nonneg_int(
        raw, "timely_paired_buys", "reth_wsteth_forward.natural_v4_swap_validation"
    )
    if timely_paired_buys > total_natural_buys:
        raise ValueError(
            "reth_wsteth_forward.natural_v4_swap_validation timely_paired_buys exceeds total"
        )
    median_err = _parse_opt_ratio_dict(
        raw.get("median_leg2_error_bps"),
        "reth_wsteth_forward.natural_v4_swap_validation.median_leg2_error_bps",
    )
    max_err = _parse_opt_ratio_dict(
        raw.get("max_leg2_error_bps"),
        "reth_wsteth_forward.natural_v4_swap_validation.max_leg2_error_bps",
    )
    if timely_paired_buys == 0 and (median_err is not None or max_err is not None):
        raise ValueError(
            "reth_wsteth_forward.natural_v4_swap_validation errors must be null when 0"
        )
    if timely_paired_buys > 0 and (median_err is None or max_err is None):
        raise ValueError(
            "reth_wsteth_forward.natural_v4_swap_validation missing error metrics for paired buys"
        )

    by_pool: dict[str, dict[str, Any]] = {}
    raw_by_pool = raw.get("by_pool")
    if raw_by_pool is not None:
        if not isinstance(raw_by_pool, dict):
            raise ValueError(
                "reth_wsteth_forward.natural_v4_swap_validation.by_pool must be a JSON object"
            )
        for pool_id, entry in sorted(raw_by_pool.items()):
            clean_pool = _validate_clean_key(
                pool_id, "reth_wsteth_forward.natural_v4_swap_validation.by_pool"
            )
            if not isinstance(entry, dict):
                raise ValueError(
                    f"reth_wsteth_forward.natural_v4_swap_validation.by_pool[{clean_pool!r}] bad"
                )
            for flag in (
                "counts_toward_direct_5bps_gate",
                "counts_toward_two_hop_threshold",
                "execution_eligible",
                "release_permitted",
                "promotion_evaluated",
            ):
                if flag in entry and entry[flag] is not False:
                    raise ValueError(
                        f"reth_wsteth_forward.natural_v4_swap_validation.by_pool.{flag} bad"
                    )
            p_label = f"reth_wsteth_forward.natural_v4_swap_validation.by_pool[{clean_pool}]"
            p_total = _req_nonneg_int(entry, "total_natural_buys", p_label)
            p_paired = _req_nonneg_int(entry, "timely_paired_buys", p_label)
            if p_paired > p_total:
                raise ValueError(f"{p_label} timely_paired_buys exceeds total_natural_buys")
            p_median = _parse_opt_ratio_dict(
                entry.get("median_leg2_error_bps"), f"{p_label}.median_leg2_error_bps"
            )
            p_max = _parse_opt_ratio_dict(
                entry.get("max_leg2_error_bps"), f"{p_label}.max_leg2_error_bps"
            )
            if p_paired == 0 and (p_median is not None or p_max is not None):
                raise ValueError(f"{p_label} errors must be null when timely_paired_buys=0")
            if p_paired > 0 and (p_median is None or p_max is None):
                raise ValueError(f"{p_label} missing error metrics for paired buys")
            by_pool[clean_pool] = {
                "total_natural_buys": p_total,
                "timely_paired_buys": p_paired,
                "median_leg2_error_bps": p_median,
                "max_leg2_error_bps": p_max,
            }
        if by_pool:
            if sum(item["total_natural_buys"] for item in by_pool.values()) != total_natural_buys:
                raise ValueError(
                    "reth_wsteth_forward.natural_v4_swap_validation.by_pool total mismatch"
                )
            if sum(item["timely_paired_buys"] for item in by_pool.values()) != timely_paired_buys:
                raise ValueError(
                    "reth_wsteth_forward.natural_v4_swap_validation.by_pool paired mismatch"
                )

    return {
        "total_natural_buys": total_natural_buys,
        "timely_paired_buys": timely_paired_buys,
        "median_leg2_error_bps": median_err,
        "max_leg2_error_bps": max_err,
        "by_pool": by_pool,
        "counts_toward_direct_5bps_gate": False,
        "counts_toward_two_hop_threshold": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _build_reth_wsteth_forward(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_wsteth_forward`` fail-closed."""
    _reject_floats_and_authority(raw, "reth_wsteth_forward", require_direct_gate_false=True)
    _require_wave_non_authority(raw, "reth_wsteth_forward")
    available = _opt_bool(raw, "available")
    if available is False:
        if any(
            raw.get(field) is not None
            for field in (
                "schema",
                "report_sha256",
                "blocks_verified",
                "timely_publication_confirmed_pairs",
                "total_two_hop_fills",
                "parent_predicted_exact_hits",
                "natural_v4_swap_validation",
            )
        ):
            raise ValueError("conflicting reth_wsteth_forward availability")
        return _empty_reth_wsteth_forward()

    if raw.get("schema") != _WSTETH_FORWARD_SCHEMA:
        raise ValueError(f"reth_wsteth_forward.schema must be {_WSTETH_FORWARD_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", "reth_wsteth_forward")
    blocks_verified = _req_nonneg_int(raw, "blocks_verified", "reth_wsteth_forward")
    if blocks_verified < 1:
        raise ValueError("reth_wsteth_forward.blocks_verified must be >= 1")
    timely_pairs = _req_nonneg_int(raw, "timely_publication_confirmed_pairs", "reth_wsteth_forward")
    if timely_pairs > blocks_verified - 1:
        raise ValueError(
            "reth_wsteth_forward.timely_publication_confirmed_pairs exceeds blocks_verified - 1"
        )
    total_two_hop_fills = _req_nonneg_int(raw, "total_two_hop_fills", "reth_wsteth_forward")
    parent_predicted_exact_hits = _req_nonneg_int(
        raw, "parent_predicted_exact_hits", "reth_wsteth_forward"
    )
    if parent_predicted_exact_hits > total_two_hop_fills:
        raise ValueError(
            "reth_wsteth_forward.parent_predicted_exact_hits exceeds total_two_hop_fills"
        )
    natural_v4_summary = _build_natural_v4_validation(raw.get("natural_v4_swap_validation"))
    return {
        "available": True,
        "schema": _WSTETH_FORWARD_SCHEMA,
        "report_sha256": report_sha256,
        "blocks_verified": blocks_verified,
        "timely_publication_confirmed_pairs": timely_pairs,
        "total_two_hop_fills": total_two_hop_fills,
        "parent_predicted_exact_hits": parent_predicted_exact_hits,
        "natural_v4_swap_validation": natural_v4_summary,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _build_reth_route_arbiter(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_route_arbiter`` fail-closed."""
    _reject_floats_and_authority(raw, "reth_route_arbiter", require_direct_gate_false=True)
    _require_wave_non_authority(raw, "reth_route_arbiter")
    available = _opt_bool(raw, "available")
    if available is False:
        if (
            any(
                raw.get(field) is not None
                for field in (
                    "schema",
                    "report_sha256",
                    "blocks_evaluated",
                    "overlap_blocks_count",
                    "self_bid_collisions_admitted",
                )
            )
            or raw.get("route_win_counts") not in (None, {})
            or raw.get("crossover_medians_gwei") not in (None, {})
        ):
            raise ValueError("conflicting reth_route_arbiter availability")
        return _empty_reth_route_arbiter()

    schema = raw.get("schema")
    if type(schema) is not str or schema not in _ROUTE_ARBITER_SCHEMAS:
        raise ValueError("reth_route_arbiter.schema invalid")
    report_sha256 = _req_sha256(raw, "report_sha256", "reth_route_arbiter")
    blocks_evaluated = _req_nonneg_int(raw, "blocks_evaluated", "reth_route_arbiter")
    overlap_blocks_count = _req_nonneg_int(raw, "overlap_blocks_count", "reth_route_arbiter")
    if overlap_blocks_count > blocks_evaluated:
        raise ValueError("reth_route_arbiter.overlap_blocks_count exceeds blocks_evaluated")

    raw_win_counts = raw.get("route_win_counts")
    if not isinstance(raw_win_counts, dict):
        raise ValueError("reth_route_arbiter.route_win_counts must be a JSON object")
    route_win_counts: dict[str, int] = {}
    for family, count in sorted(raw_win_counts.items()):
        clean_family = _validate_clean_key(family, "reth_route_arbiter.route_win_counts")
        if type(count) is not int or count < 0:
            raise ValueError(
                f"reth_route_arbiter.route_win_counts[{clean_family!r}] must be non-negative int"
            )
        route_win_counts[clean_family] = count
    total_wins = sum(route_win_counts.values())
    if total_wins > blocks_evaluated:
        raise ValueError("reth_route_arbiter.route_win_counts sum exceeds blocks_evaluated")
    if "none" in route_win_counts and total_wins != blocks_evaluated:
        raise ValueError("reth_route_arbiter.route_win_counts sum disagrees with blocks_evaluated")

    self_bid_collisions_admitted = _req_nonneg_int(
        raw, "self_bid_collisions_admitted", "reth_route_arbiter"
    )
    raw_crossovers = raw.get("crossover_medians_gwei")
    if not isinstance(raw_crossovers, dict):
        raise ValueError("reth_route_arbiter.crossover_medians_gwei must be a JSON object")
    crossover_medians_gwei: dict[str, str] = {}
    for pair_key, gwei_str in sorted(raw_crossovers.items()):
        clean_pair = _validate_clean_key(pair_key, "reth_route_arbiter.crossover_medians_gwei")
        if type(gwei_str) is not str or _GWEI_DECIMAL_STR_RE.fullmatch(gwei_str) is None:
            raise ValueError(
                f"reth_route_arbiter.crossover_medians_gwei[{clean_pair!r}] must be Gwei decimal"
            )
        crossover_medians_gwei[clean_pair] = gwei_str

    return {
        "available": True,
        "schema": schema,
        "report_sha256": report_sha256,
        "blocks_evaluated": blocks_evaluated,
        "overlap_blocks_count": overlap_blocks_count,
        "route_win_counts": route_win_counts,
        "self_bid_collisions_admitted": self_bid_collisions_admitted,
        "crossover_medians_gwei": crossover_medians_gwei,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _build_opportunity_lifecycle(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``opportunity_lifecycle`` fail-closed."""
    _reject_floats_and_authority(raw, "opportunity_lifecycle", require_direct_gate_false=True)
    _require_wave_non_authority(raw, "opportunity_lifecycle")
    if "requests_used" in raw and (
        type(raw["requests_used"]) is not int or raw["requests_used"] != 0
    ):
        raise ValueError("opportunity_lifecycle.requests_used must be 0")
    available = _opt_bool(raw, "available")
    if available is False:
        if (
            any(
                raw.get(field) is not None
                for field in (
                    "schema",
                    "report_sha256",
                    "model_sha256",
                    "merged_blocks_count",
                    "pool_count",
                    "slow_to_fast_flips",
                )
            )
            or raw.get("tier_counts") not in (None, {})
            or raw.get("pools_summary") not in (None, {})
        ):
            raise ValueError("conflicting opportunity_lifecycle availability")
        return _empty_opportunity_lifecycle()

    if raw.get("schema") != _OPPORTUNITY_LIFECYCLE_SCHEMA:
        raise ValueError(f"opportunity_lifecycle.schema must be {_OPPORTUNITY_LIFECYCLE_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", "opportunity_lifecycle")
    model_sha256 = _req_sha256(raw, "model_sha256", "opportunity_lifecycle")
    merged_blocks_count = _req_nonneg_int(raw, "merged_blocks_count", "opportunity_lifecycle")
    pool_count = _req_nonneg_int(raw, "pool_count", "opportunity_lifecycle")
    slow_to_fast_flips = _req_nonneg_int(raw, "slow_to_fast_flips", "opportunity_lifecycle")
    if slow_to_fast_flips > merged_blocks_count:
        raise ValueError("opportunity_lifecycle.slow_to_fast_flips exceeds merged_blocks_count")

    raw_tier_counts = raw.get("tier_counts")
    if not isinstance(raw_tier_counts, dict) or set(raw_tier_counts) != _LIFECYCLE_TIER_SET:
        raise ValueError("opportunity_lifecycle.tier_counts must carry exact scheduling tiers")
    tier_counts: dict[str, int] = {
        tier: _req_nonneg_int(raw_tier_counts, tier, "opportunity_lifecycle.tier_counts")
        for tier in _LIFECYCLE_TIERS
    }
    if sum(tier_counts.values()) != pool_count:
        raise ValueError("opportunity_lifecycle.tier_counts sum disagrees with pool_count")

    raw_pools = raw.get("pools_summary")
    if not isinstance(raw_pools, dict):
        raise ValueError("opportunity_lifecycle.pools_summary must be a JSON object")
    if len(raw_pools) != pool_count:
        raise ValueError("opportunity_lifecycle.pools_summary length disagrees with pool_count")

    pools_summary: dict[str, dict[str, Any]] = {}
    counted_tiers: dict[str, int] = dict.fromkeys(_LIFECYCLE_TIERS, 0)
    for pool_id, entry in sorted(raw_pools.items()):
        clean_pool = _validate_clean_key(pool_id, "opportunity_lifecycle.pools_summary")
        if not isinstance(entry, dict):
            raise ValueError(
                f"opportunity_lifecycle.pools_summary[{clean_pool!r}] must be a JSON object"
            )
        p_label = f"opportunity_lifecycle.pools_summary[{clean_pool}]"
        venue = _validate_clean_key(entry.get("venue"), f"{p_label}.venue")
        observations_count = _req_nonneg_int(entry, "observations_count", p_label)
        if observations_count < 1:
            raise ValueError(f"{p_label}.observations_count must be >= 1")
        if observations_count > merged_blocks_count:
            raise ValueError(f"{p_label}.observations_count exceeds merged_blocks_count")
        scheduling_tier = entry.get("scheduling_tier")
        if type(scheduling_tier) is not str or scheduling_tier not in _LIFECYCLE_TIER_SET:
            raise ValueError(f"{p_label}.scheduling_tier invalid")
        counted_tiers[scheduling_tier] += 1
        pools_summary[clean_pool] = {
            "venue": venue,
            "observations_count": observations_count,
            "scheduling_tier": scheduling_tier,
            "price_change_rate_bps": _opt_bps_int(entry, "price_change_rate_bps", p_label),
            "liquidity_change_rate_bps": _opt_bps_int(entry, "liquidity_change_rate_bps", p_label),
            "burn_competition_rate_bps": _req_bps_int(entry, "burn_competition_rate_bps", p_label),
            "lag1_survival_net_rate_bps": _opt_bps_int(
                entry, "lag1_survival_net_rate_bps", p_label
            ),
            "lag5_survival_net_rate_bps": _opt_bps_int(
                entry, "lag5_survival_net_rate_bps", p_label
            ),
        }

    if counted_tiers != tier_counts:
        raise ValueError("opportunity_lifecycle.tier_counts disagrees with pools_summary")

    return {
        "available": True,
        "schema": _OPPORTUNITY_LIFECYCLE_SCHEMA,
        "report_sha256": report_sha256,
        "model_sha256": model_sha256,
        "merged_blocks_count": merged_blocks_count,
        "pool_count": pool_count,
        "tier_counts": tier_counts,
        "slow_to_fast_flips": slow_to_fast_flips,
        "pools_summary": pools_summary,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _validate_manifest_reth_digests(
    manifest: dict[str, Any],
    engines: dict[str, dict[str, Any]],
) -> None:
    """Cross-check optional rETH artifact SHA-256 digests in ``evidence_manifest.json``."""
    reth_burn_raw = engines.get("reth_burn_research")
    if reth_burn_raw is not None:
        _, campaign, direct_quote, split_routing = _build_reth_burn_sections(reth_burn_raw)
    else:
        campaign = _empty_reth_campaign()
        direct_quote = _empty_reth_direct_quote()
        split_routing = _empty_reth_split_routing()

    burn_digest_checks: tuple[tuple[str, dict[str, Any], str], ...] = (
        ("reth_dashboard_sha256", campaign, "dashboard_sha256"),
        ("reth_direct_replay_sha256", direct_quote, "report_sha256"),
        ("reth_split_backtest_sha256", split_routing, "report_sha256"),
    )
    for manifest_key, section, section_hash_key in burn_digest_checks:
        if manifest_key not in manifest:
            continue
        expected = _req_sha256(manifest, manifest_key, "evidence_manifest")
        if not section["available"] or section.get(section_hash_key) != expected:
            raise ValueError(f"manifest {manifest_key} conflicts with radar_report.json")

    wave_digest_checks: tuple[tuple[str, str], ...] = (
        ("reth_minipool_oracle_sha256", "reth_minipool_oracle"),
        ("reth_wsteth_forward_sha256", "reth_wsteth_forward"),
        ("reth_route_arbiter_sha256", "reth_route_arbiter"),
        ("opportunity_lifecycle_sha256", "opportunity_lifecycle"),
    )
    for manifest_key, section_key in wave_digest_checks:
        if manifest_key not in manifest:
            continue
        expected = _req_sha256(manifest, manifest_key, "evidence_manifest")
        wave_section = engines.get(section_key)
        if (
            wave_section is None
            or wave_section.get("available") is not True
            or wave_section.get("report_sha256") != expected
        ):
            raise ValueError(f"manifest {manifest_key} conflicts with radar_report.json")


def _extract_reth_burn_payload(
    report: dict[str, Any],
    engine_sections: dict[str, dict[str, Any]],
    digest: str,
) -> dict[str, Any]:
    available, campaign, direct_quote, split_routing = _build_reth_burn_sections(
        engine_sections.get("reth_burn_research")
    )
    payload: dict[str, Any] = {
        "available": available,
        "schema_version": report.get("schema_version"),
        "mode": report.get("mode"),
        "observed_at_ms": report.get("observed_at_ms"),
        "radar_report_sha256": digest,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "campaign": campaign,
        "direct_quote_validation": direct_quote,
        "split_routing": split_routing,
    }
    for section_key in _WAVE_RESEARCH_SECTION_KEYS:
        if section_key in engine_sections:
            payload[section_key] = engine_sections[section_key]
    return payload


def _validate_catalysts(engine: dict[str, Any]) -> None:
    """Check full-source counts against the retained subset before API filters or limits."""
    news = engine.get("eqn_news", {})
    if not isinstance(news, dict) or not isinstance(engine.get("launchpad_safety_gate", {}), dict):
        raise ValueError("invalid radar news or launchpad gate")
    items = news.get("top_items", [])
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ValueError("invalid radar news items")
    count = _opt_int(news, "item_count", nonneg=True)
    if count is not None and len(items) > count:
        raise ValueError("retained items exceed source count")
    if "counts_by_kind" in news:
        counts = news["counts_by_kind"]
        if not isinstance(counts, dict) or any(
            type(n) is not int or n < 0 for n in counts.values()
        ):
            raise ValueError("invalid radar news counts")
        retained = Counter(_opt_str(item, "kind") for item in items)
        if (count is not None and sum(counts.values()) != count) or any(
            n > counts.get(kind, 0) for kind, n in retained.items()
        ):
            raise ValueError("inconsistent radar news counts")

    freezes = _opt_int(news, "risk_freeze_count", nonneg=True)
    frozen = unfrozen = 0
    for item in items:
        confidence = _opt_int(item, "confidence_bps", nonneg=True)
        if confidence is not None and confidence > 10_000:
            raise ValueError("invalid confidence")
        flag = _opt_bool(item, "risk_freeze")
        frozen += flag is True
        unfrozen += flag is False
    if freezes is not None and (
        frozen > freezes or (count is not None and unfrozen + freezes > count)
    ):
        raise ValueError("inconsistent radar freeze counts")


def _find_section(
    sources: tuple[dict[str, Any] | None, ...],
    keys: tuple[str, ...],
) -> object | None:
    for src in sources:
        if src is None:
            continue
        for key in keys:
            if key in src and src[key] is not None:
                val: object = src[key]
                return val
    return None


def _require_dict_section(raw: object, label: str) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    return None if _opt_bool(raw, "available") is False else raw


def _build_capital_policy(raw_policy: dict[str, Any] | None) -> dict[str, Any]:
    available = raw_policy is not None
    raw_policy = raw_policy or {}
    return {
        "available": available,
        "schema_version": _opt_str(raw_policy, "schema_version"),
        "total_capital_usd_micros": _opt_int(raw_policy, "total_capital_usd_micros", nonneg=True),
        "max_daily_loss_usd_micros": _opt_int(raw_policy, "max_daily_loss_usd_micros", nonneg=True),
        "max_cumulative_loss_usd_micros": _opt_int(
            raw_policy, "max_cumulative_loss_usd_micros", nonneg=True
        ),
        "reserve_buffer_bps": _opt_int(raw_policy, "reserve_buffer_bps", nonneg=True),
        "max_single_clip_share_bps": _opt_int(raw_policy, "max_single_clip_share_bps", nonneg=True),
        "min_clip_usd_micros": _opt_int(raw_policy, "min_clip_usd_micros", nonneg=True),
        "assumed_tail_stress_bps": _opt_int(raw_policy, "assumed_tail_stress_bps", nonneg=True),
        "max_feed_age_seconds": _opt_int(raw_policy, "max_feed_age_seconds", nonneg=True),
        "config_sha256": _opt_str(raw_policy, "config_sha256"),
    }


def _build_headroom(raw_headroom: dict[str, Any] | None) -> dict[str, Any]:
    available = raw_headroom is not None
    raw_headroom = raw_headroom or {}
    deployable_capital = _opt_int(raw_headroom, "deployable_capital_usd_micros", nonneg=True)
    # A historical peak clip and a capital balance do not establish notional
    # headroom for this snapshot. Keep absent measurements unknown.
    max_clip = _opt_int(raw_headroom, "max_clip_usd_micros", nonneg=True)
    deployable_notional = _opt_int(raw_headroom, "deployable_notional_usd_micros", nonneg=True)

    remaining_daily = _opt_int(raw_headroom, "remaining_daily_loss_usd_micros", nonneg=True)
    if remaining_daily is None:
        remaining_daily = _opt_int(
            raw_headroom, "final_remaining_daily_loss_usd_micros", nonneg=True
        )
    remaining_cum = _opt_int(raw_headroom, "remaining_cumulative_loss_usd_micros", nonneg=True)
    if remaining_cum is None:
        remaining_cum = _opt_int(
            raw_headroom, "final_remaining_cumulative_loss_usd_micros", nonneg=True
        )
    can_deploy = _opt_bool(raw_headroom, "can_deploy")
    blocked_reason = _opt_str(raw_headroom, "blocked_reason")
    if blocked_reason is None:
        blocked_reason = _opt_str(raw_headroom, "block_reason")
    return {
        "available": available,
        "deployable_capital_usd_micros": deployable_capital,
        "deployable_notional_usd_micros": deployable_notional,
        "max_clip_usd_micros": max_clip,
        "min_clip_usd_micros": _opt_int(raw_headroom, "min_clip_usd_micros", nonneg=True),
        "reserve_floor_usd_micros": _opt_int(raw_headroom, "reserve_floor_usd_micros", nonneg=True),
        "remaining_daily_loss_usd_micros": remaining_daily,
        "remaining_cumulative_loss_usd_micros": remaining_cum,
        "locked_inventory_usd_micros": _opt_int(
            raw_headroom, "locked_inventory_usd_micros", nonneg=True
        ),
        "pending_commitments_usd_micros": _opt_int(
            raw_headroom, "pending_commitments_usd_micros", nonneg=True
        ),
        "can_deploy": False if can_deploy is None else can_deploy,
        "blocked_reason": blocked_reason if available else "headroom_unavailable",
    }


def _build_oos_telemetry(raw_oos: dict[str, Any] | None) -> dict[str, Any]:
    available = raw_oos is not None
    raw_oos = raw_oos or {}
    return {
        "available": available,
        "oos_trades_count": _opt_int(raw_oos, "oos_trades_count", nonneg=True),
        "oos_positive_trades_count": _opt_int(raw_oos, "oos_positive_trades_count", nonneg=True),
        "oos_lcb_net_edge_bps": _opt_number(raw_oos, "oos_lcb_net_edge_bps"),
        "oos_mean_net_edge_bps": _opt_number(raw_oos, "oos_mean_net_edge_bps"),
        "oos_total_net_profit_usd": _opt_number(raw_oos, "oos_total_net_profit_usd"),
        "oos_total_net_profit_usd_micros": _opt_int(raw_oos, "oos_total_net_profit_usd_micros"),
        "oos_max_drawdown_usd": _opt_number(raw_oos, "oos_max_drawdown_usd"),
        "ticks_completed": _opt_int(raw_oos, "ticks_completed", nonneg=True),
        "window_label": _opt_str(raw_oos, "window_label"),
    }


def _build_pair_capacities(raw_pairs: object | None) -> dict[str, Any]:
    if raw_pairs is None or (
        isinstance(raw_pairs, dict) and _opt_bool(raw_pairs, "available") is False
    ):
        return {"available": False, "pair_count": 0, "items": []}
    items: list[dict[str, Any]] = []
    if isinstance(raw_pairs, dict) and "items" in raw_pairs:
        raw_pairs = raw_pairs["items"]
        if not isinstance(raw_pairs, list):
            raise ValueError("pair_capacities.items must be a list")
    if isinstance(raw_pairs, list):
        for idx, entry in enumerate(raw_pairs):
            if not isinstance(entry, dict):
                raise ValueError(f"pair_capacities[{idx}] must be a JSON object")
            items.append(dict(entry))
    elif isinstance(raw_pairs, dict):
        skip_keys = frozenset({"available", "execution_eligible", "release_permitted"})
        for pair_name, entry in sorted(raw_pairs.items()):
            if pair_name in skip_keys:
                continue
            if not isinstance(entry, dict) or entry.get("pair", pair_name) != pair_name:
                raise ValueError("invalid or conflicting pair capacity")
            items.append({"pair": pair_name, **entry})
    else:
        raise ValueError("pair_capacities must be a JSON object or list")

    return {
        "available": True,
        "pair_count": len(items),
        "items": items,
    }


def _extract_capacity_payload(
    report: dict[str, Any],
    engine_sections: dict[str, dict[str, Any]],
    digest: str,
) -> dict[str, Any]:
    capacity_container = _require_dict_section(
        _find_section(
            (engine_sections,),
            ("capacity_and_readiness", "profit_capacity", "profit_engine_capacity"),
        ),
        "capacity_and_readiness",
    )
    shadow_container = _require_dict_section(
        _find_section(
            (engine_sections,),
            ("multicall_shadow_campaign", "shadow_campaign", "shadow_summary"),
        ),
        "shadow_campaign",
    )
    cross_venue_container = _require_dict_section(
        engine_sections.get("aleph_cross_venue_and_saga"),
        "aleph_cross_venue_and_saga",
    )
    sources = (capacity_container, shadow_container, engine_sections, cross_venue_container)

    raw_policy = _require_dict_section(
        _find_section(sources, ("capital_policy", "risk_policy")),
        "capital_policy",
    )
    raw_headroom = _require_dict_section(
        _find_section(sources, ("headroom", "headroom_summary")),
        "headroom",
    )
    raw_oos = _require_dict_section(
        _find_section(sources, ("oos_telemetry", "oos_execution")),
        "oos_telemetry",
    )
    raw_pairs = _find_section(sources, ("pair_capacities",))
    raw_freshness = _require_dict_section(
        _find_section(sources, ("freshness",)),
        "freshness",
    )

    capital_policy = _build_capital_policy(raw_policy)
    headroom = _build_headroom(raw_headroom)
    oos_telemetry = _build_oos_telemetry(raw_oos)
    pair_capacities = _build_pair_capacities(raw_pairs)

    stale_flag = False
    freshness_status = "verified_snapshot"
    max_age_seconds = capital_policy["max_feed_age_seconds"]
    if raw_freshness is not None:
        parsed_stale = _opt_bool(raw_freshness, "stale")
        if parsed_stale is not None:
            stale_flag = parsed_stale
        parsed_status = _opt_str(raw_freshness, "status")
        if parsed_status is not None:
            freshness_status = parsed_status
        parsed_max_age = _opt_int(raw_freshness, "max_age_seconds", nonneg=True)
        if parsed_max_age is not None:
            max_age_seconds = parsed_max_age

    return {
        "schema_version": report.get("schema_version"),
        "mode": report.get("mode"),
        "observed_at_ms": report.get("observed_at_ms"),
        "radar_report_sha256": digest,
        "execution_eligible": False,
        "release_permitted": False,
        "integrity": {
            "status": "verified",
            "manifest_verified": True,
            "radar_report_sha256": digest,
        },
        "freshness": {
            "status": freshness_status,
            "observed_at_ms": report.get("observed_at_ms"),
            "max_age_seconds": max_age_seconds,
            "stale": stale_flag,
        },
        "capital_policy": capital_policy,
        "headroom": headroom,
        "oos_telemetry": oos_telemetry,
        "pair_capacities": pair_capacities,
    }


@router.get("/summary")
def summary(state: State) -> dict[str, Any]:
    """Return verified radar report metadata, engine inventory, and availability flags."""
    report, engine_sections, digest = _load_verified_radar(state)
    eqn_block = engine_sections.get("eqn_intelligence_and_launchpad_gate")
    eqn_news_raw = eqn_block.get("eqn_news") if isinstance(eqn_block, dict) else None
    eqn_news_summary = eqn_news_raw if isinstance(eqn_news_raw, dict) else None
    payload: dict[str, Any] = {
        "schema_version": report.get("schema_version"),
        "mode": report.get("mode"),
        "observed_at_ms": report.get("observed_at_ms"),
        "radar_report_sha256": digest,
        "execution_eligible": False,
        "engine_count": len(engine_sections),
        "engine_names": sorted(engine_sections.keys()),
        "eqn_news_summary": eqn_news_summary,
        "portfolio_available": "stage7_portfolio_allocator" in engine_sections,
    }
    for section_key in _WAVE_RESEARCH_SECTION_KEYS:
        if section_key in engine_sections:
            payload[section_key] = engine_sections[section_key]
    return payload


@router.get("/catalysts")
def catalysts(
    state: State,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    actionable_only: bool = False,
) -> dict[str, Any]:
    """Return bounded EQN catalyst items and LaunchpadSafetyGate decisions."""
    _, engine_sections, digest = _load_verified_radar(state)
    eqn_block = engine_sections.get("eqn_intelligence_and_launchpad_gate", {})
    eqn_news = eqn_block.get("eqn_news", {})
    gate = eqn_block.get("launchpad_safety_gate", {})
    raw_items = eqn_news.get("top_items", [])
    filtered = (
        [item for item in raw_items if item.get("actionable") is True]
        if actionable_only
        else list(raw_items)
    )
    items = filtered[:limit]
    return {
        "execution_eligible": False,
        "radar_report_sha256": digest,
        "status": eqn_news.get("status"),
        "item_count": eqn_news.get("item_count"),
        "counts_by_kind": eqn_news.get("counts_by_kind", {}),
        "risk_freeze_count": eqn_news.get("risk_freeze_count"),
        "nominated_verified_addresses": eqn_news.get("nominated_verified_addresses", []),
        "frozen_symbols": eqn_news.get("frozen_symbols", []),
        "matching_count": len(filtered),
        "truncated": len(filtered) > len(items),
        "items": items,
        "launchpad_safety_gate": gate,
    }


@router.get("/engines")
def engines(state: State, name: str | None = None) -> dict[str, Any]:
    """Return all verified radar engine sections or a single named engine."""
    report, engine_sections, digest = _load_verified_radar(state)
    if name is not None:
        if name not in engine_sections:
            raise HTTPException(status_code=404, detail="radar engine not found")
        selected: dict[str, dict[str, Any]] = {name: engine_sections[name]}
    else:
        selected = engine_sections
    return {
        "execution_eligible": False,
        "radar_report_sha256": digest,
        "schema_version": report.get("schema_version"),
        "engines": selected,
    }


@router.get("/portfolio")
def portfolio(state: State) -> dict[str, Any]:
    """Return Stage 7 portfolio allocator details when present in the verified radar bundle."""
    _, engine_sections, digest = _load_verified_radar(state)
    allocator = engine_sections.get("stage7_portfolio_allocator")
    return {
        "available": allocator is not None,
        "execution_eligible": False,
        "radar_report_sha256": digest,
        "portfolio": allocator,
    }


@router.get("/capacity")
def capacity(state: State) -> dict[str, Any]:
    """Return verified capital policy, headroom, OOS telemetry, and pair capacity metrics."""
    report, engine_sections, digest = _load_verified_radar(state)
    try:
        return _extract_capacity_payload(report, engine_sections, digest)
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(status_code=503, detail=_CORRUPT_DETAIL) from exc


@router.get("/reth-burn")
def reth_burn(state: State) -> dict[str, Any]:
    """Return verified read-only rETH burn campaign, direct-quote, and split-routing telemetry."""
    report, engine_sections, digest = _load_verified_radar(state)
    try:
        return _extract_reth_burn_payload(report, engine_sections, digest)
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(status_code=503, detail=_CORRUPT_DETAIL) from exc
