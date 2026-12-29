#!/usr/bin/env python3
"""Offline read-only Ethereum Mainnet opportunity lifecycle & decay calibrator CLI.

Zero network calls, zero RPC requests, zero private keys, zero signing or broadcast authority.
Reads one or more retained Ethereum Mainnet shadow reports (each flag is repeatable to merge
multiple archives in a single invocation):
- ``--direct-shadow <path/to/shadow_report.json>`` (``oasis.reth-burn-live-shadow.v1``)
- ``--wsteth-shadow <path/to/shadow_report.json>`` (``oasis.reth-wsteth-forward-shadow.v1``)
- ``--joint-shadow <path/to/shadow_report.json>`` (``oasis.reth-joint-arbiter-shadow.v1``)

Verifies canonical ``report_sha256`` and locked zero-authority flags fail-closed on every input,
refuses symlinks, floats, duplicate JSON keys, and output overwrites, extracts per-pool
``PoolBlockObservation`` series, calibrates empirical survival/decay curves and deterministic
scheduling tiers via ``calibrate_pool_lifecycle`` (with optional ``--rust-lifecycle-mode shadow``
differential bit-for-bit ``model_sha256`` verification against compiled Rust
``FastpathBridge.calibrate_opportunity_lifecycle``), compares fast-path (``lag=1``) vs slow-path
(``lag=2``) calibrated EV via ``apply_lifecycle_to_candidate`` + ``arbitrate_reth_burn_routes``,
and writes canonical sealed JSON (``schema: "oasis.opportunity-lifecycle-report.v1"``).
"""

import argparse
import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Final, NoReturn, Protocol

# Keep the direct script entry point usable outside the repository working directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.fastpath.bridge import (
    LIB_ENV_VAR,
    FastpathBridge,
    FastpathUnavailableError,
)
from oasis_agent.fastpath.cl_tick_probe import CANONICAL_RETH_VENUES
from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_POOL_ID
from oasis_agent.fastpath.opportunity_lifecycle import (
    DEFAULT_MIN_SAMPLES,
    DEFAULT_REVERT_SHARE_OF_MISS_BPS,
    OpportunityLifecycleModel,
    PoolBlockObservation,
    apply_lifecycle_to_candidate,
    calibrate_pool_lifecycle,
    verify_lifecycle_model_seal,
)
from oasis_agent.fastpath.reth_burn_arbiter import (
    BPS_DENOM,
    DEFAULT_DIRECT_EKUBO_GAS,
    DEFAULT_DIRECT_SPLIT_GAS,
    DEFAULT_DIRECT_UNIV4_GAS,
    DEFAULT_MAX_BRIBE_SHARE_BPS,
    DEFAULT_MIN_NET_PROFIT_WEI,
    DEFAULT_WSTETH_TWO_HOP_GAS,
    WAD,
    RethBurnRouteCandidate,
    arbitrate_reth_burn_routes,
)
from oasis_agent.fastpath.reth_direct_multitick import (
    MULTITICK_LADDER_SCHEMA,
    evaluate_frozen_multitick_curve,
)
from oasis_agent.fastpath.reth_quote_ladder import curve_quote as single_tick_curve_quote
from oasis_agent.fastpath.reth_shadow_monitor import SHADOW_REPORT_SCHEMA as DIRECT_SHADOW_SCHEMA
from oasis_agent.fastpath.reth_wsteth_quoter import (
    EKUBO_ETH_WSTETH_POOL_ID,
    WSTETH_TWO_HOP_LADDER_SCHEMA,
    evaluate_frozen_two_hop_curve,
)
from oasis_agent.models.common import canonical_json, sha256_hex

LIFECYCLE_REPORT_SCHEMA: Final[str] = "oasis.opportunity-lifecycle-report.v1"
WSTETH_SHADOW_SCHEMA: Final[str] = "oasis.reth-wsteth-forward-shadow.v1"
JOINT_SHADOW_SCHEMA: Final[str] = "oasis.reth-joint-arbiter-shadow.v1"
DIRECT_SINGLE_TICK_LADDER_SCHEMA: Final[str] = "reth_direct_ladder.v2"
RUST_LIFECYCLE_MODES: Final[frozenset[str]] = frozenset({"off", "shadow"})
RUST_FASTPATH_LIB_ENV: Final[str] = "OASIS_FASTPATH_LIB"

CHAIN_ID: Final[int] = 1
DEFAULT_PROBE_SIZE_RETH_WEI: Final[int] = 100_000_000_000_000_000  # 0.1 rETH
DEFAULT_LAGS_ARG: Final[str] = "1,2,3,5"
FAST_COMPARISON_LAG_BLOCKS: Final[int] = 1
SLOW_COMPARISON_LAG_BLOCKS: Final[int] = 2
MAX_DOCUMENT_BYTES: Final[int] = 128 * 1024 * 1024
MAX_LAGS_COUNT: Final[int] = 32

_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{64}$")
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_NONNEG_INT_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_POS_INT_RE: Final[re.Pattern[str]] = re.compile(r"^[1-9][0-9]*$")

_VENUE_TO_POOL_ID: Final[dict[str, str]] = {
    venue: pool_id.lower()
    for venue, _, _, pool_id, _ in CANONICAL_RETH_VENUES
    if pool_id is not None
}
_POOL_ID_TO_VENUE: Final[dict[str, str]] = {
    pool_id: venue for venue, pool_id in _VENUE_TO_POOL_ID.items()
}


def _authority_flags() -> dict[str, bool]:
    return {
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


# ---------------------------------------------------------------------------
# Strict JSON & safe filesystem helpers (zero floats, symlink refusal)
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


def strict_json_loads(raw: bytes) -> object:
    try:
        return json.loads(
            raw,
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_number,
            parse_float=_reject_number,
        )
    except UnicodeDecodeError as exc:
        raise ValueError(f"invalid UTF-8 JSON: {type(exc).__name__}") from exc


def _reject_floats(value: object, label: str = "$") -> None:
    if type(value) is float:
        raise ValueError(f"float leaked into {label}")
    if isinstance(value, Mapping):
        for key, item in value.items():
            if type(key) is float:
                raise ValueError(f"float key leaked into {label}")
            _reject_floats(item, f"{label}.{key}")
    elif isinstance(value, list | tuple):
        for idx, item in enumerate(value):
            _reject_floats(item, f"{label}[{idx}]")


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
    _reject_symlink_ancestors(path, label)
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{label} not found or not a regular file: {path}")
    if path.stat().st_size > limit:
        raise ValueError(f"{label} exceeds bounded byte limit ({limit} bytes)")
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{label} exceeds bounded byte limit ({limit} bytes)")
    return data


def write_exclusive_canonical_json(out_path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write canonical JSON to a brand-new path, refusing symlinks and overwrites."""
    _reject_floats(payload, "report")
    _reject_symlink_ancestors(out_path, "--out")
    if out_path.is_symlink() or out_path.exists():
        raise FileExistsError(f"refusing to overwrite existing path or symlink: {out_path}")
    parent = out_path.parent
    if not parent.exists():
        parent.mkdir(parents=True, exist_ok=True)
    _reject_symlink_ancestors(parent, "--out parent")
    if not parent.is_dir():
        raise ValueError(f"--out parent is not a directory: {parent}")

    encoded = canonical_json(payload)
    with tempfile.NamedTemporaryFile(dir=parent) as staged:
        staged.write(encoded)
        staged.flush()
        os.fsync(staged.fileno())
        os.link(staged.name, out_path)


def seal_lifecycle_report(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` over all fields except ``report_sha256``."""
    body = {k: v for k, v in fields.items() if k != "report_sha256"}
    _reject_floats(body, "report")
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


# ---------------------------------------------------------------------------
# Strict integer, hash, and parameter parsers
# ---------------------------------------------------------------------------


def _strict_int(value: object, label: str, *, low: int | None = None) -> int:
    if type(value) is not int:
        raise ValueError(f"{label} must be a strict int, got {type(value).__name__}")
    if low is not None and value < low:
        raise ValueError(f"{label} must be >= {low}, got {value}")
    return value


def _parse_int_or_decimal(value: object, label: str, *, positive: bool = False) -> int:
    if type(value) is int:
        if positive and value <= 0:
            raise ValueError(f"{label} must be > 0, got {value}")
        if not positive and value < 0:
            raise ValueError(f"{label} must be >= 0, got {value}")
        return value
    if type(value) is str:
        pattern = _POS_INT_RE if positive else _NONNEG_INT_RE
        if pattern.fullmatch(value) is None:
            raise ValueError(f"{label} must be a valid decimal integer string, got {value!r}")
        return int(value, 10)
    raise ValueError(f"{label} must be an int or decimal string, got {type(value).__name__}")


def _check_hash32(value: object, label: str) -> str:
    if type(value) is not str or _HASH32_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a 32-byte 0x-prefixed hex string")
    return value.lower()


def _check_sha256(value: object, label: str) -> str:
    if type(value) is not str or _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a 64-character lowercase hex SHA-256")
    return value


def parse_lags_arg(raw: str) -> tuple[int, ...]:
    """Parse comma-separated positive block lags strictly into a sorted unique tuple."""
    if type(raw) is not str or not raw.strip():
        raise ValueError("--lags must be a non-empty comma-separated list of positive integers")
    tokens = [part.strip() for part in raw.split(",")]
    if not tokens or len(tokens) > MAX_LAGS_COUNT:
        raise ValueError(f"--lags must contain 1..{MAX_LAGS_COUNT} entries")
    seen: set[int] = set()
    parsed: list[int] = []
    for token in tokens:
        if _POS_INT_RE.fullmatch(token) is None:
            raise ValueError(f"invalid lag {token!r}: expected positive base-10 integer")
        lag = int(token, 10)
        if lag in seen:
            raise ValueError(f"duplicate lag in --lags: {lag}")
        seen.add(lag)
        parsed.append(lag)
    return tuple(sorted(parsed))


# ---------------------------------------------------------------------------
# Retained shadow report verification & pool observation extraction
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ExtractedBlockBundle:
    """Single-block pool lifecycle observations and arbitration candidates from one report."""

    block_number: int
    block_hash: str
    base_fee_wei: int
    exchange_rate_wad: int
    observations: tuple[PoolBlockObservation, ...]
    candidates: tuple[tuple[str, RethBurnRouteCandidate], ...]  # (lifecycle_pool_id, candidate)


@dataclass(frozen=True, slots=True)
class LoadedShadowReport:
    """Verified metadata and extracted blocks from one retained shadow report."""

    kind: str
    path: str
    schema: str
    file_sha256: str
    report_sha256: str
    blocks_by_number: dict[int, ExtractedBlockBundle]
    observations_count: int


def _require_nested_non_authority(obj: object, label: str) -> None:
    if isinstance(obj, Mapping):
        for flag in _authority_flags():
            if flag in obj and obj[flag] is not False:
                raise ValueError(f"{label} nested {flag} must be false")
        for child in obj.values():
            _require_nested_non_authority(child, label)
    elif isinstance(obj, list):
        for child in obj:
            _require_nested_non_authority(child, label)


def _verify_sealed_shadow_report(
    report: object,
    *,
    expected_schema: str,
    label: str,
    require_extra_authority_flags: bool,
) -> dict[str, Any]:
    if not isinstance(report, dict):
        raise ValueError(f"{label} must be a JSON object")
    if report.get("schema") != expected_schema:
        raise ValueError(
            f"{label} schema mismatch: expected {expected_schema!r}, got {report.get('schema')!r}"
        )
    if _strict_int(report.get("chain_id"), f"{label}.chain_id", low=1) != CHAIN_ID:
        raise ValueError(f"{label} unsupported chain_id")
    if (
        report.get("execution_eligible") is not False
        or report.get("release_permitted") is not False
    ):
        raise ValueError(f"{label} must lock execution_eligible=false and release_permitted=false")
    if require_extra_authority_flags and (
        report.get("promotion_evaluated") is not False
        or report.get("counts_toward_direct_5bps_gate") is not False
    ):
        raise ValueError(
            f"{label} must lock promotion_evaluated=false and counts_toward_direct_5bps_gate=false"
        )
    _require_nested_non_authority(report, label)
    recorded_sha = _check_sha256(report.get("report_sha256"), f"{label}.report_sha256")
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != recorded_sha:
        raise ValueError(f"{label} report_sha256 verification failed")
    return report


def _verify_optional_ladder_sha256(ladder: Mapping[str, Any], label: str) -> None:
    recorded = ladder.get("ladder_sha256")
    if recorded is None:
        return
    checked = _check_sha256(recorded, f"{label}.ladder_sha256")
    body = {k: v for k, v in ladder.items() if k != "ladder_sha256"}
    if sha256_hex(canonical_json(body)) != checked:
        raise ValueError(f"{label} ladder_sha256 verification failed")


def _gas_for_direct_pool(pool_id: str, venue: str) -> int:
    if pool_id.lower() == EKUBO_ETH_RETH_POOL_ID.lower() or "ekubo" in venue.lower():
        return DEFAULT_DIRECT_EKUBO_GAS
    return DEFAULT_DIRECT_UNIV4_GAS


def _extract_observed_at_ms(block: Mapping[str, Any]) -> int | None:
    raw_qms = block.get("quoted_at_ms")
    if type(raw_qms) is int and raw_qms > 0:
        return raw_qms
    capture = block.get("direct_quote_capture")
    if isinstance(capture, Mapping):
        cap_qms = capture.get("quoted_at_ms")
        if type(cap_qms) is int and cap_qms > 0:
            return cap_qms
    raw_ts = block.get("timestamp")
    if type(raw_ts) is int and raw_ts > 0:
        return raw_ts * 1_000
    return None


def _extract_burn_observed(block: Mapping[str, Any]) -> bool:
    if block.get("burn_observed") is True:
        return True
    raw_count = block.get("observed_burns_count")
    if type(raw_count) is int and raw_count > 0:
        return True
    for list_key in ("burn_comparisons", "observed_burns"):
        raw_list = block.get(list_key)
        if isinstance(raw_list, list) and len(raw_list) > 0:
            return True
    return False


def _collect_pool_liquidity(
    pools: Sequence[object] | None,
    out_liq: dict[str, int],
    out_venue_to_pool: dict[str, str],
) -> None:
    if not isinstance(pools, Sequence) or isinstance(pools, str | bytes | bytearray):
        return
    for entry in pools:
        if not isinstance(entry, Mapping):
            continue
        raw_pid = entry.get("pool_id")
        if not isinstance(raw_pid, str) or _HASH32_RE.fullmatch(raw_pid) is None:
            continue
        pid = raw_pid.lower()
        raw_venue = entry.get("venue")
        if isinstance(raw_venue, str) and raw_venue.strip():
            out_venue_to_pool[raw_venue.strip()] = pid
        raw_liq = entry.get("liquidity")
        if raw_liq is not None:
            out_liq[pid] = _parse_int_or_decimal(raw_liq, f"pool[{pid}].liquidity", positive=False)


def _extract_direct_quotes_from_rows(
    rows: Sequence[object],
    probe_size_reth_wei: int,
    out_by_pool: dict[str, tuple[str, int]],
) -> None:
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if row.get("status") != "quoted":
            continue
        raw_out = row.get("reth_out_wei")
        raw_in = row.get("eth_in_wei")
        if raw_out is None or raw_in is None:
            continue
        reth_out = _parse_int_or_decimal(raw_out, "direct_quote.reth_out_wei", positive=True)
        if reth_out != probe_size_reth_wei:
            continue
        eth_in = _parse_int_or_decimal(raw_in, "direct_quote.eth_in_wei", positive=True)
        pool_id = _check_hash32(row.get("pool_id"), "direct_quote.pool_id")
        raw_venue = row.get("venue")
        venue = (
            raw_venue.strip()
            if isinstance(raw_venue, str) and raw_venue.strip()
            else _POOL_ID_TO_VENUE.get(pool_id, f"direct:{pool_id[:10]}")
        )
        existing = out_by_pool.get(pool_id)
        if existing is not None and existing[1] != eth_in:
            raise ValueError(
                f"conflicting direct eth_in_wei for pool {pool_id}: {existing[1]} vs {eth_in}"
            )
        out_by_pool[pool_id] = (venue, eth_in)


def _extract_direct_quotes_from_ladder(
    ladder: Mapping[str, Any],
    probe_size_reth_wei: int,
    out_by_pool: dict[str, tuple[str, int]],
    out_liq: dict[str, int],
) -> None:
    _verify_optional_ladder_sha256(ladder, "direct.ladder")
    curves = ladder.get("curves")
    if isinstance(curves, Mapping):
        for raw_pid, curve in curves.items():
            if (
                isinstance(raw_pid, str)
                and _HASH32_RE.fullmatch(raw_pid) is not None
                and isinstance(curve, Mapping)
                and curve.get("liquidity") is not None
            ):
                pid = raw_pid.lower()
                out_liq.setdefault(
                    pid,
                    _parse_int_or_decimal(
                        curve["liquidity"], f"direct.curve[{pid}].liquidity", positive=False
                    ),
                )

    levels = ladder.get("levels")
    matched_exact_level = False
    if isinstance(levels, list):
        for level in levels:
            if not isinstance(level, Mapping):
                continue
            raw_size = level.get("reth_out_wei")
            if raw_size is None:
                continue
            level_size = _parse_int_or_decimal(raw_size, "ladder.level.reth_out_wei", positive=True)
            if level_size == probe_size_reth_wei:
                matched_exact_level = True
                level_quotes = level.get("quotes")
                if isinstance(level_quotes, list):
                    _extract_direct_quotes_from_rows(level_quotes, probe_size_reth_wei, out_by_pool)
                break
    if matched_exact_level or not isinstance(curves, Mapping):
        return

    schema = ladder.get("schema")
    if schema == MULTITICK_LADDER_SCHEMA:
        for pool_id, curve in curves.items():
            if not isinstance(pool_id, str) or not isinstance(curve, Mapping):
                continue
            try:
                eth_in = evaluate_frozen_multitick_curve(pool_id, curve, probe_size_reth_wei)
            except ValueError:
                continue
            norm_pid = pool_id.lower()
            venue = _POOL_ID_TO_VENUE.get(norm_pid, f"direct:{norm_pid[:10]}")
            out_by_pool.setdefault(norm_pid, (venue, eth_in))
    elif schema == DIRECT_SINGLE_TICK_LADDER_SCHEMA:
        for pool_id in curves:
            if not isinstance(pool_id, str):
                continue
            quoted = single_tick_curve_quote(ladder, pool_id, probe_size_reth_wei)
            if quoted.get("status") == "quoted" and quoted.get("eth_in_wei") is not None:
                eth_in = _parse_int_or_decimal(
                    quoted["eth_in_wei"], "single_tick_curve.eth_in_wei", positive=True
                )
                norm_pid = pool_id.lower()
                venue = _POOL_ID_TO_VENUE.get(norm_pid, f"direct:{norm_pid[:10]}")
                out_by_pool.setdefault(norm_pid, (venue, eth_in))


def _extract_wsteth_quotes_from_ladder(
    ladder: Mapping[str, Any],
    probe_size_reth_wei: int,
    label: str,
) -> dict[str, tuple[str, int]]:
    _verify_optional_ladder_sha256(ladder, label)
    quotes_by_leg2: dict[str, tuple[str, int]] = {}
    levels = ladder.get("levels")
    matched_exact_level = False
    if isinstance(levels, list):
        for level in levels:
            if not isinstance(level, Mapping):
                continue
            raw_size = level.get("reth_out_wei")
            if raw_size is None:
                continue
            level_size = _parse_int_or_decimal(
                raw_size, f"{label}.level.reth_out_wei", positive=True
            )
            if level_size != probe_size_reth_wei:
                continue
            matched_exact_level = True
            raw_quotes = level.get("quotes")
            if isinstance(raw_quotes, list):
                for row in raw_quotes:
                    if not isinstance(row, Mapping) or row.get("status") != "quoted":
                        continue
                    raw_eth_in = row.get("eth_in_wei")
                    if raw_eth_in is None:
                        continue
                    eth_in = _parse_int_or_decimal(
                        raw_eth_in, f"{label}.quote.eth_in_wei", positive=True
                    )
                    leg1_pool_id = _check_hash32(
                        row.get("leg1_pool_id"), f"{label}.quote.leg1_pool_id"
                    )
                    leg2_pool_id = _check_hash32(
                        row.get("leg2_pool_id"), f"{label}.quote.leg2_pool_id"
                    )
                    existing = quotes_by_leg2.get(leg2_pool_id)
                    if existing is not None and existing[1] != eth_in:
                        raise ValueError(
                            f"conflicting wsteth eth_in_wei for {leg2_pool_id}: "
                            f"{existing[1]} vs {eth_in}"
                        )
                    quotes_by_leg2[leg2_pool_id] = (leg1_pool_id, eth_in)
            break

    if not matched_exact_level and ladder.get("schema") == WSTETH_TWO_HOP_LADDER_SCHEMA:
        leg1_curve = ladder.get("leg1_curve")
        leg2_curves = ladder.get("leg2_curves")
        if isinstance(leg1_curve, Mapping) and isinstance(leg2_curves, Mapping):
            for v4_pool_id, leg2_curve in leg2_curves.items():
                if not isinstance(v4_pool_id, str) or not isinstance(leg2_curve, Mapping):
                    continue
                try:
                    _, eth_in = evaluate_frozen_two_hop_curve(
                        v4_pool_id, leg1_curve, leg2_curve, probe_size_reth_wei
                    )
                except ValueError:
                    continue
                quotes_by_leg2[v4_pool_id.lower()] = (EKUBO_ETH_WSTETH_POOL_ID.lower(), eth_in)
    return quotes_by_leg2


def _effective_price_wad(eth_in_wei: int, probe_size_reth_wei: int) -> int:
    return max(1, (eth_in_wei * WAD) // probe_size_reth_wei)


def _extract_direct_observations_and_candidates(
    block: Mapping[str, Any],
    *,
    block_number: int,
    base_fee_wei: int,
    exchange_rate_wad: int,
    probe_size_reth_wei: int,
    observed_at_ms: int | None,
    burn_observed: bool,
    liq_by_pool: dict[str, int],
    venue_to_pool: dict[str, str],
) -> tuple[list[PoolBlockObservation], list[tuple[str, RethBurnRouteCandidate]]]:
    quotes_by_pool: dict[str, tuple[str, int]] = {}

    capture = block.get("direct_quote_capture")
    if isinstance(capture, Mapping):
        ladder = capture.get("ladder")
        if isinstance(ladder, Mapping):
            _extract_direct_quotes_from_ladder(
                ladder, probe_size_reth_wei, quotes_by_pool, liq_by_pool
            )
        raw_quotes = capture.get("quotes")
        if isinstance(raw_quotes, list):
            _extract_direct_quotes_from_rows(raw_quotes, probe_size_reth_wei, quotes_by_pool)

    direct_quotes = block.get("direct_quotes")
    if isinstance(direct_quotes, list):
        _extract_direct_quotes_from_rows(direct_quotes, probe_size_reth_wei, quotes_by_pool)
    elif isinstance(direct_quotes, Mapping):
        ladder = direct_quotes.get("ladder")
        if isinstance(ladder, Mapping):
            _extract_direct_quotes_from_ladder(
                ladder, probe_size_reth_wei, quotes_by_pool, liq_by_pool
            )
        raw_quotes = direct_quotes.get("quotes")
        if isinstance(raw_quotes, list):
            _extract_direct_quotes_from_rows(raw_quotes, probe_size_reth_wei, quotes_by_pool)

    top_ladder = block.get("ladder")
    if isinstance(top_ladder, Mapping):
        _extract_direct_quotes_from_ladder(
            top_ladder, probe_size_reth_wei, quotes_by_pool, liq_by_pool
        )

    eth_redeemed_wei = (probe_size_reth_wei * exchange_rate_wad) // WAD
    observations: list[PoolBlockObservation] = []
    candidates: list[tuple[str, RethBurnRouteCandidate]] = []
    seen_route_ids: set[str] = set()

    for pool_id in sorted(quotes_by_pool):
        venue, eth_in = quotes_by_pool[pool_id]
        gas_used = _gas_for_direct_pool(pool_id, venue)
        gross_spread_wei = eth_redeemed_wei - eth_in
        net_before_bribe_wei = gross_spread_wei - (gas_used * base_fee_wei)
        price_wad = _effective_price_wad(eth_in, probe_size_reth_wei)
        observations.append(
            PoolBlockObservation(
                block_number=block_number,
                pool_id=pool_id,
                venue=venue,
                route_family="direct_single",
                price_wad=price_wad,
                liquidity=liq_by_pool.get(pool_id, 0),
                gross_spread_wei=gross_spread_wei,
                net_before_bribe_wei=net_before_bribe_wei,
                observed_at_ms=observed_at_ms,
                burn_observed=burn_observed,
            )
        )
        route_id = f"direct_single:{venue}"
        if route_id in seen_route_ids:
            raise ValueError(f"duplicate direct venue {venue!r} across distinct pool_ids")
        seen_route_ids.add(route_id)
        candidates.append(
            (
                pool_id,
                RethBurnRouteCandidate(
                    route_id=route_id,
                    route_family="direct_single",
                    path_tier="fast",
                    venue=venue,
                    pool_ids=(pool_id,),
                    reth_burn_wei=probe_size_reth_wei,
                    eth_in_wei=eth_in,
                    gas_used=gas_used,
                ),
            )
        )

    split_ladder = block.get("split_routing_ladder")
    if isinstance(split_ladder, list):
        for plan in split_ladder:
            if not isinstance(plan, Mapping):
                continue
            if plan.get("feasible") is not True or plan.get("is_split") is not True:
                continue
            raw_size = plan.get("total_reth_out_wei")
            raw_eth = plan.get("total_eth_in_wei")
            if raw_size is None or raw_eth is None:
                continue
            plan_size = _parse_int_or_decimal(raw_size, "split.total_reth_out_wei", positive=True)
            if plan_size != probe_size_reth_wei:
                continue
            eth_in = _parse_int_or_decimal(raw_eth, "split.total_eth_in_wei", positive=True)
            raw_legs = plan.get("legs")
            if not isinstance(raw_legs, list) or len(raw_legs) < 2:
                continue
            leg_venues: list[str] = []
            leg_pools: list[str] = []
            seen_leg_pools: set[str] = set()
            for leg in raw_legs:
                if not isinstance(leg, Mapping):
                    continue
                leg_venue = leg.get("venue")
                if not isinstance(leg_venue, str) or not leg_venue.strip():
                    continue
                clean_venue = leg_venue.strip()
                leg_venues.append(clean_venue)
                resolved_pool = venue_to_pool.get(clean_venue, clean_venue.lower())
                if resolved_pool not in seen_leg_pools:
                    seen_leg_pools.add(resolved_pool)
                    leg_pools.append(resolved_pool)
            if leg_pools:
                sorted_pools = tuple(sorted(leg_pools))
                split_pool_id = "direct_split:" + "+".join(sorted_pools)
                split_venue = "direct_split:" + "+".join(sorted(leg_venues))
                gross_spread_wei = eth_redeemed_wei - eth_in
                net_before_bribe_wei = gross_spread_wei - (DEFAULT_DIRECT_SPLIT_GAS * base_fee_wei)
                split_liq = sum(liq_by_pool.get(pid, 0) for pid in sorted_pools)
                observations.append(
                    PoolBlockObservation(
                        block_number=block_number,
                        pool_id=split_pool_id,
                        venue=split_venue,
                        route_family="direct_split",
                        price_wad=_effective_price_wad(eth_in, probe_size_reth_wei),
                        liquidity=split_liq,
                        gross_spread_wei=gross_spread_wei,
                        net_before_bribe_wei=net_before_bribe_wei,
                        observed_at_ms=observed_at_ms,
                        burn_observed=burn_observed,
                    )
                )
                candidates.append(
                    (
                        split_pool_id,
                        RethBurnRouteCandidate(
                            route_id="direct_split:multi_venue",
                            route_family="direct_split",
                            path_tier="slow",
                            venue=split_venue,
                            pool_ids=sorted_pools,
                            reth_burn_wei=probe_size_reth_wei,
                            eth_in_wei=eth_in,
                            gas_used=DEFAULT_DIRECT_SPLIT_GAS,
                        ),
                    )
                )
            break

    return observations, candidates


def _extract_wsteth_observations_and_candidates(
    ladder: Mapping[str, Any],
    *,
    block_number: int,
    base_fee_wei: int,
    exchange_rate_wad: int,
    probe_size_reth_wei: int,
    observed_at_ms: int | None,
    burn_observed: bool,
    liq_by_pool: Mapping[str, int],
    label: str,
) -> tuple[list[PoolBlockObservation], list[tuple[str, RethBurnRouteCandidate]]]:
    quotes_by_leg2 = _extract_wsteth_quotes_from_ladder(ladder, probe_size_reth_wei, label)
    eth_redeemed_wei = (probe_size_reth_wei * exchange_rate_wad) // WAD
    observations: list[PoolBlockObservation] = []
    candidates: list[tuple[str, RethBurnRouteCandidate]] = []
    seen_route_ids: set[str] = set()

    for leg2_pool_id in sorted(quotes_by_leg2):
        leg1_pool_id, eth_in = quotes_by_leg2[leg2_pool_id]
        pool_ids = (leg1_pool_id,) if leg1_pool_id == leg2_pool_id else (leg1_pool_id, leg2_pool_id)
        venue_id = f"wsteth_two_hop:{leg2_pool_id[:10]}"
        if venue_id in seen_route_ids:
            venue_id = f"wsteth_two_hop:{leg2_pool_id}"
        seen_route_ids.add(venue_id)
        gross_spread_wei = eth_redeemed_wei - eth_in
        net_before_bribe_wei = gross_spread_wei - (DEFAULT_WSTETH_TWO_HOP_GAS * base_fee_wei)
        observations.append(
            PoolBlockObservation(
                block_number=block_number,
                pool_id=leg2_pool_id,
                venue=venue_id,
                route_family="wsteth_two_hop",
                price_wad=_effective_price_wad(eth_in, probe_size_reth_wei),
                liquidity=liq_by_pool.get(leg2_pool_id, 0),
                gross_spread_wei=gross_spread_wei,
                net_before_bribe_wei=net_before_bribe_wei,
                observed_at_ms=observed_at_ms,
                burn_observed=burn_observed,
            )
        )
        candidates.append(
            (
                leg2_pool_id,
                RethBurnRouteCandidate(
                    route_id=venue_id,
                    route_family="wsteth_two_hop",
                    path_tier="slow",
                    venue=venue_id,
                    pool_ids=pool_ids,
                    reth_burn_wei=probe_size_reth_wei,
                    eth_in_wei=eth_in,
                    gas_used=DEFAULT_WSTETH_TWO_HOP_GAS,
                ),
            )
        )
    return observations, candidates


def load_direct_shadow_report(path: Path, probe_size_reth_wei: int) -> LoadedShadowReport:
    """Load and verify a retained ``oasis.reth-burn-live-shadow.v1`` report."""
    raw = _read_bounded_file(path, "--direct-shadow")
    file_sha256 = sha256_hex(raw)
    parsed = strict_json_loads(raw)
    report = _verify_sealed_shadow_report(
        parsed,
        expected_schema=DIRECT_SHADOW_SCHEMA,
        label="--direct-shadow",
        require_extra_authority_flags=False,
    )
    raw_blocks = report.get("blocks")
    if not isinstance(raw_blocks, list):
        raise ValueError("--direct-shadow report missing blocks list")

    blocks_by_number: dict[int, ExtractedBlockBundle] = {}
    total_obs = 0
    for idx, raw_block in enumerate(raw_blocks):
        if not isinstance(raw_block, Mapping):
            raise ValueError(f"--direct-shadow blocks[{idx}] must be an object")
        blk_num = _strict_int(
            raw_block.get("block_number"), f"--direct-shadow.blocks[{idx}].block_number", low=1
        )
        if blk_num in blocks_by_number:
            raise ValueError(f"--direct-shadow duplicate block_number {blk_num}")
        blk_hash = _check_hash32(
            raw_block.get("block_hash"), f"--direct-shadow.blocks[{idx}].block_hash"
        )
        base_fee = _parse_int_or_decimal(
            raw_block.get("base_fee_wei"), f"--direct-shadow.blocks[{idx}].base_fee_wei"
        )
        exchange_rate = _parse_int_or_decimal(
            raw_block.get("exchange_rate_wad"),
            f"--direct-shadow.blocks[{idx}].exchange_rate_wad",
            positive=True,
        )
        observed_at_ms = _extract_observed_at_ms(raw_block)
        burn_observed = _extract_burn_observed(raw_block)
        liq_by_pool: dict[str, int] = {}
        venue_to_pool: dict[str, str] = dict(_VENUE_TO_POOL_ID)
        _collect_pool_liquidity(raw_block.get("pools"), liq_by_pool, venue_to_pool)

        obs, cands = _extract_direct_observations_and_candidates(
            raw_block,
            block_number=blk_num,
            base_fee_wei=base_fee,
            exchange_rate_wad=exchange_rate,
            probe_size_reth_wei=probe_size_reth_wei,
            observed_at_ms=observed_at_ms,
            burn_observed=burn_observed,
            liq_by_pool=liq_by_pool,
            venue_to_pool=venue_to_pool,
        )
        total_obs += len(obs)
        blocks_by_number[blk_num] = ExtractedBlockBundle(
            block_number=blk_num,
            block_hash=blk_hash,
            base_fee_wei=base_fee,
            exchange_rate_wad=exchange_rate,
            observations=tuple(obs),
            candidates=tuple(cands),
        )

    return LoadedShadowReport(
        kind="direct_shadow",
        path=str(path),
        schema=DIRECT_SHADOW_SCHEMA,
        file_sha256=file_sha256,
        report_sha256=str(report["report_sha256"]),
        blocks_by_number=blocks_by_number,
        observations_count=total_obs,
    )


def load_wsteth_shadow_report(path: Path, probe_size_reth_wei: int) -> LoadedShadowReport:
    """Load and verify a retained ``oasis.reth-wsteth-forward-shadow.v1`` report."""
    raw = _read_bounded_file(path, "--wsteth-shadow")
    file_sha256 = sha256_hex(raw)
    parsed = strict_json_loads(raw)
    report = _verify_sealed_shadow_report(
        parsed,
        expected_schema=WSTETH_SHADOW_SCHEMA,
        label="--wsteth-shadow",
        require_extra_authority_flags=True,
    )
    raw_blocks = report.get("blocks")
    if not isinstance(raw_blocks, list):
        raise ValueError("--wsteth-shadow report missing blocks list")

    blocks_by_number: dict[int, ExtractedBlockBundle] = {}
    total_obs = 0
    for idx, raw_block in enumerate(raw_blocks):
        if not isinstance(raw_block, Mapping):
            raise ValueError(f"--wsteth-shadow blocks[{idx}] must be an object")
        blk_num = _strict_int(
            raw_block.get("block_number"), f"--wsteth-shadow.blocks[{idx}].block_number", low=1
        )
        if blk_num in blocks_by_number:
            raise ValueError(f"--wsteth-shadow duplicate block_number {blk_num}")
        blk_hash = _check_hash32(
            raw_block.get("block_hash"), f"--wsteth-shadow.blocks[{idx}].block_hash"
        )
        base_fee = _parse_int_or_decimal(
            raw_block.get("base_fee_wei"), f"--wsteth-shadow.blocks[{idx}].base_fee_wei"
        )
        exchange_rate = _parse_int_or_decimal(
            raw_block.get("exchange_rate_wad"),
            f"--wsteth-shadow.blocks[{idx}].exchange_rate_wad",
            positive=True,
        )
        observed_at_ms = _extract_observed_at_ms(raw_block)
        burn_observed = _extract_burn_observed(raw_block)
        liq_by_pool: dict[str, int] = {}
        venue_to_pool: dict[str, str] = {}
        raw_ek = raw_block.get("ekubo_pool")
        if isinstance(raw_ek, Mapping):
            _collect_pool_liquidity([raw_ek], liq_by_pool, venue_to_pool)
        _collect_pool_liquidity(raw_block.get("v4_pools"), liq_by_pool, venue_to_pool)

        ladder = raw_block.get("ladder")
        obs: list[PoolBlockObservation] = []
        cands: list[tuple[str, RethBurnRouteCandidate]] = []
        if isinstance(ladder, Mapping):
            obs, cands = _extract_wsteth_observations_and_candidates(
                ladder,
                block_number=blk_num,
                base_fee_wei=base_fee,
                exchange_rate_wad=exchange_rate,
                probe_size_reth_wei=probe_size_reth_wei,
                observed_at_ms=observed_at_ms,
                burn_observed=burn_observed,
                liq_by_pool=liq_by_pool,
                label="wsteth.ladder",
            )
        total_obs += len(obs)
        blocks_by_number[blk_num] = ExtractedBlockBundle(
            block_number=blk_num,
            block_hash=blk_hash,
            base_fee_wei=base_fee,
            exchange_rate_wad=exchange_rate,
            observations=tuple(obs),
            candidates=tuple(cands),
        )

    return LoadedShadowReport(
        kind="wsteth_shadow",
        path=str(path),
        schema=WSTETH_SHADOW_SCHEMA,
        file_sha256=file_sha256,
        report_sha256=str(report["report_sha256"]),
        blocks_by_number=blocks_by_number,
        observations_count=total_obs,
    )


def load_joint_shadow_report(path: Path, probe_size_reth_wei: int) -> LoadedShadowReport:
    """Load and verify a retained Wave 30 ``oasis.reth-joint-arbiter-shadow.v1`` report."""
    raw = _read_bounded_file(path, "--joint-shadow")
    file_sha256 = sha256_hex(raw)
    parsed = strict_json_loads(raw)
    report = _verify_sealed_shadow_report(
        parsed,
        expected_schema=JOINT_SHADOW_SCHEMA,
        label="--joint-shadow",
        require_extra_authority_flags=True,
    )
    raw_blocks = report.get("blocks")
    if not isinstance(raw_blocks, list):
        raise ValueError("--joint-shadow report missing blocks list")

    blocks_by_number: dict[int, ExtractedBlockBundle] = {}
    total_obs = 0
    for idx, raw_block in enumerate(raw_blocks):
        if not isinstance(raw_block, Mapping):
            raise ValueError(f"--joint-shadow blocks[{idx}] must be an object")
        for flag in _authority_flags():
            if flag in raw_block and raw_block[flag] is not False:
                raise ValueError(f"--joint-shadow blocks[{idx}].{flag} must be false")
        blk_num = _strict_int(
            raw_block.get("block_number"), f"--joint-shadow.blocks[{idx}].block_number", low=1
        )
        if blk_num in blocks_by_number:
            raise ValueError(f"--joint-shadow duplicate block_number {blk_num}")
        blk_hash = _check_hash32(
            raw_block.get("block_hash"), f"--joint-shadow.blocks[{idx}].block_hash"
        )
        base_fee = _parse_int_or_decimal(
            raw_block.get("base_fee_wei"), f"--joint-shadow.blocks[{idx}].base_fee_wei"
        )
        exchange_rate = _parse_int_or_decimal(
            raw_block.get("exchange_rate_wad"),
            f"--joint-shadow.blocks[{idx}].exchange_rate_wad",
            positive=True,
        )
        observed_at_ms = _extract_observed_at_ms(raw_block)
        burn_observed = _extract_burn_observed(raw_block)

        liq_by_pool: dict[str, int] = {}
        venue_to_pool: dict[str, str] = dict(_VENUE_TO_POOL_ID)
        _collect_pool_liquidity(raw_block.get("direct_pools"), liq_by_pool, venue_to_pool)
        _collect_pool_liquidity(raw_block.get("pools"), liq_by_pool, venue_to_pool)
        raw_wek = raw_block.get("wsteth_ekubo_pool")
        if isinstance(raw_wek, Mapping):
            _collect_pool_liquidity([raw_wek], liq_by_pool, venue_to_pool)
        _collect_pool_liquidity(raw_block.get("wsteth_v4_pools"), liq_by_pool, venue_to_pool)

        direct_obs, direct_cands = _extract_direct_observations_and_candidates(
            raw_block,
            block_number=blk_num,
            base_fee_wei=base_fee,
            exchange_rate_wad=exchange_rate,
            probe_size_reth_wei=probe_size_reth_wei,
            observed_at_ms=observed_at_ms,
            burn_observed=burn_observed,
            liq_by_pool=liq_by_pool,
            venue_to_pool=venue_to_pool,
        )

        wsteth_obs: list[PoolBlockObservation] = []
        wsteth_cands: list[tuple[str, RethBurnRouteCandidate]] = []
        wsteth_ladder = raw_block.get("wsteth_ladder")
        if isinstance(wsteth_ladder, Mapping):
            wsteth_obs, wsteth_cands = _extract_wsteth_observations_and_candidates(
                wsteth_ladder,
                block_number=blk_num,
                base_fee_wei=base_fee,
                exchange_rate_wad=exchange_rate,
                probe_size_reth_wei=probe_size_reth_wei,
                observed_at_ms=observed_at_ms,
                burn_observed=burn_observed,
                liq_by_pool=liq_by_pool,
                label="joint.wsteth_ladder",
            )

        merged_obs = (*direct_obs, *wsteth_obs)
        merged_cands = (*direct_cands, *wsteth_cands)
        total_obs += len(merged_obs)
        blocks_by_number[blk_num] = ExtractedBlockBundle(
            block_number=blk_num,
            block_hash=blk_hash,
            base_fee_wei=base_fee,
            exchange_rate_wad=exchange_rate,
            observations=merged_obs,
            candidates=merged_cands,
        )

    return LoadedShadowReport(
        kind="joint_shadow",
        path=str(path),
        schema=JOINT_SHADOW_SCHEMA,
        file_sha256=file_sha256,
        report_sha256=str(report["report_sha256"]),
        blocks_by_number=blocks_by_number,
        observations_count=total_obs,
    )


# ---------------------------------------------------------------------------
# Cross-report reconciliation & fast (lag=1) vs slow (lag=2) EV comparison
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MergedBlock:
    """Reconciled single-block state across all supplied shadow reports."""

    block_number: int
    block_hash: str
    base_fee_wei: int
    exchange_rate_wad: int
    candidates: tuple[tuple[str, RethBurnRouteCandidate], ...]


def _merge_loaded_reports(
    sources: Sequence[LoadedShadowReport],
) -> tuple[tuple[PoolBlockObservation, ...], tuple[MergedBlock, ...]]:
    block_meta: dict[int, tuple[str, int, int]] = {}
    obs_by_key: dict[tuple[str, int], PoolBlockObservation] = {}
    cands_by_block: dict[int, dict[str, tuple[str, RethBurnRouteCandidate]]] = {}

    for src in sources:
        for blk_num, bundle in sorted(src.blocks_by_number.items()):
            existing_meta = block_meta.get(blk_num)
            cur_meta = (bundle.block_hash, bundle.base_fee_wei, bundle.exchange_rate_wad)
            if existing_meta is not None and existing_meta != cur_meta:
                raise ValueError(
                    f"conflicting block header/rate across sources at block {blk_num}: "
                    f"{existing_meta} vs {cur_meta}"
                )
            block_meta[blk_num] = cur_meta
            block_cands = cands_by_block.setdefault(blk_num, {})

            for obs in bundle.observations:
                key = (obs.pool_id, obs.block_number)
                prev = obs_by_key.get(key)
                if prev is None:
                    obs_by_key[key] = obs
                else:
                    if (
                        prev.venue != obs.venue
                        or prev.route_family != obs.route_family
                        or prev.price_wad != obs.price_wad
                        or prev.gross_spread_wei != obs.gross_spread_wei
                        or prev.net_before_bribe_wei != obs.net_before_bribe_wei
                    ):
                        raise ValueError(
                            f"conflicting observation for pool_id={obs.pool_id!r} at "
                            f"block {obs.block_number}"
                        )
                    if prev.liquidity > 0 and obs.liquidity > 0 and prev.liquidity != obs.liquidity:
                        raise ValueError(
                            f"conflicting liquidity for pool_id={obs.pool_id!r} at "
                            f"block {obs.block_number}: {prev.liquidity} vs {obs.liquidity}"
                        )
                    merged_liq = max(prev.liquidity, obs.liquidity)
                    merged_obs_ms = (
                        prev.observed_at_ms
                        if prev.observed_at_ms is not None
                        else obs.observed_at_ms
                    )
                    obs_by_key[key] = PoolBlockObservation(
                        block_number=prev.block_number,
                        pool_id=prev.pool_id,
                        venue=prev.venue,
                        route_family=prev.route_family,
                        price_wad=prev.price_wad,
                        liquidity=merged_liq,
                        gross_spread_wei=prev.gross_spread_wei,
                        net_before_bribe_wei=prev.net_before_bribe_wei,
                        observed_at_ms=merged_obs_ms,
                        burn_observed=prev.burn_observed or obs.burn_observed,
                    )

            for pool_id, cand in bundle.candidates:
                prev_cand_entry = block_cands.get(cand.route_id)
                if prev_cand_entry is None:
                    block_cands[cand.route_id] = (pool_id, cand)
                else:
                    _, prev_cand = prev_cand_entry
                    if (
                        prev_cand.eth_in_wei != cand.eth_in_wei
                        or prev_cand.gas_used != cand.gas_used
                        or prev_cand.route_family != cand.route_family
                    ):
                        raise ValueError(
                            f"conflicting route candidate {cand.route_id!r} at block {blk_num}"
                        )

    all_observations = tuple(
        obs_by_key[key] for key in sorted(obs_by_key, key=lambda item: (item[0], item[1]))
    )
    merged_blocks = tuple(
        MergedBlock(
            block_number=blk_num,
            block_hash=block_meta[blk_num][0],
            base_fee_wei=block_meta[blk_num][1],
            exchange_rate_wad=block_meta[blk_num][2],
            candidates=tuple(
                cands_by_block[blk_num][rid] for rid in sorted(cands_by_block[blk_num])
            ),
        )
        for blk_num in sorted(block_meta)
    )
    return all_observations, merged_blocks


def _compare_fast_vs_slow_calibrated_ev(
    merged_blocks: Sequence[MergedBlock],
    *,
    model: OpportunityLifecycleModel,
    probe_size_reth_wei: int,
    revert_share_of_miss_bps: int,
    min_net_profit_wei: int,
    max_bribe_share_bps: int,
) -> dict[str, Any]:
    if FAST_COMPARISON_LAG_BLOCKS not in model.lags or SLOW_COMPARISON_LAG_BLOCKS not in model.lags:
        return {
            "comparison_available": False,
            "unavailable_reason": "lags_missing_1_or_2",
            "fast_lag_blocks": FAST_COMPARISON_LAG_BLOCKS,
            "slow_lag_blocks": SLOW_COMPARISON_LAG_BLOCKS,
            "revert_share_of_miss_bps": revert_share_of_miss_bps,
            "blocks_evaluated": 0,
            "raw_eligible_blocks": 0,
            "calibrated_eligible_blocks": 0,
            "raw_winner_tier_counts": {"fast": 0, "slow": 0, "none": 0},
            "calibrated_winner_tier_counts": {"fast": 0, "slow": 0, "none": 0},
            "slow_to_fast_flips": 0,
            "fast_to_slow_flips": 0,
            "slow_to_none_drops": 0,
            "fast_to_none_drops": 0,
            "fast_vs_slow_head_to_head_blocks": 0,
            "head_to_head_raw_fast_wins": 0,
            "head_to_head_raw_slow_wins": 0,
            "head_to_head_calibrated_fast_wins": 0,
            "head_to_head_calibrated_slow_wins": 0,
            "total_raw_winner_ev_floor_wei": 0,
            "total_calibrated_winner_ev_floor_wei": 0,
            "block_comparisons": [],
        }

    raw_tier_counts: dict[str, int] = {"fast": 0, "slow": 0, "none": 0}
    cal_tier_counts: dict[str, int] = {"fast": 0, "slow": 0, "none": 0}
    raw_eligible_blocks = 0
    cal_eligible_blocks = 0
    slow_to_fast_flips = 0
    fast_to_slow_flips = 0
    slow_to_none_drops = 0
    fast_to_none_drops = 0
    h2h_blocks = 0
    h2h_raw_fast = 0
    h2h_raw_slow = 0
    h2h_cal_fast = 0
    h2h_cal_slow = 0
    total_raw_ev_wei = 0
    total_cal_ev_wei = 0
    block_rows: list[dict[str, Any]] = []

    for block in merged_blocks:
        if not block.candidates:
            continue
        raw_cands = tuple(cand for _, cand in block.candidates)
        calibrated_cands = tuple(
            apply_lifecycle_to_candidate(
                cand,
                model.pools[pool_id],
                (
                    FAST_COMPARISON_LAG_BLOCKS
                    if cand.path_tier == "fast"
                    else SLOW_COMPARISON_LAG_BLOCKS
                ),
                revert_share_of_miss_bps=revert_share_of_miss_bps,
                allow_uncalibrated=False,
            )
            for pool_id, cand in block.candidates
        )

        epoch_id = f"lifecycle:block:{block.block_number}:probe:{probe_size_reth_wei}"
        raw_decision = arbitrate_reth_burn_routes(
            block_number=block.block_number,
            block_hash=block.block_hash,
            collateral_epoch_id=f"{epoch_id}:raw",
            reth_burn_wei=probe_size_reth_wei,
            exchange_rate_wad=block.exchange_rate_wad,
            base_fee_wei=block.base_fee_wei,
            candidates=raw_cands,
            min_net_profit_wei=min_net_profit_wei,
            max_bribe_share_bps=max_bribe_share_bps,
        )
        cal_decision = arbitrate_reth_burn_routes(
            block_number=block.block_number,
            block_hash=block.block_hash,
            collateral_epoch_id=f"{epoch_id}:calibrated",
            reth_burn_wei=probe_size_reth_wei,
            exchange_rate_wad=block.exchange_rate_wad,
            base_fee_wei=block.base_fee_wei,
            candidates=calibrated_cands,
            min_net_profit_wei=min_net_profit_wei,
            max_bribe_share_bps=max_bribe_share_bps,
        )

        raw_tier = (
            "none" if raw_decision.selected is None else raw_decision.selected.candidate.path_tier
        )
        cal_tier = (
            "none" if cal_decision.selected is None else cal_decision.selected.candidate.path_tier
        )
        raw_tier_counts[raw_tier] += 1
        cal_tier_counts[cal_tier] += 1

        if raw_decision.selected is not None:
            raw_eligible_blocks += 1
            total_raw_ev_wei += raw_decision.selected.ev_floor_wei
        if cal_decision.selected is not None:
            cal_eligible_blocks += 1
            total_cal_ev_wei += cal_decision.selected.ev_floor_wei

        flip_kind = "unchanged"
        if raw_tier == "slow" and cal_tier == "fast":
            slow_to_fast_flips += 1
            flip_kind = "slow_to_fast"
        elif raw_tier == "fast" and cal_tier == "slow":
            fast_to_slow_flips += 1
            flip_kind = "fast_to_slow"
        elif raw_tier == "slow" and cal_tier == "none":
            slow_to_none_drops += 1
            flip_kind = "slow_to_none"
        elif raw_tier == "fast" and cal_tier == "none":
            fast_to_none_drops += 1
            flip_kind = "fast_to_none"

        has_fast = any(cand.path_tier == "fast" for cand in raw_cands)
        has_slow = any(cand.path_tier == "slow" for cand in raw_cands)
        if has_fast and has_slow:
            h2h_blocks += 1
            if raw_tier == "fast":
                h2h_raw_fast += 1
            elif raw_tier == "slow":
                h2h_raw_slow += 1
            if cal_tier == "fast":
                h2h_cal_fast += 1
            elif cal_tier == "slow":
                h2h_cal_slow += 1

        block_rows.append(
            {
                "block_number": block.block_number,
                "base_fee_wei": block.base_fee_wei,
                "candidate_count": len(raw_cands),
                "raw_winner_route_id": (
                    None
                    if raw_decision.selected is None
                    else raw_decision.selected.candidate.route_id
                ),
                "raw_winner_path_tier": raw_tier,
                "raw_winner_ev_floor_wei": (
                    None if raw_decision.selected is None else raw_decision.selected.ev_floor_wei
                ),
                "calibrated_winner_route_id": (
                    None
                    if cal_decision.selected is None
                    else cal_decision.selected.candidate.route_id
                ),
                "calibrated_winner_path_tier": cal_tier,
                "calibrated_winner_ev_floor_wei": (
                    None if cal_decision.selected is None else cal_decision.selected.ev_floor_wei
                ),
                "flip_kind": flip_kind,
                "calibrated_decision_sha256": cal_decision.decision_sha256,
            }
        )

    return {
        "comparison_available": True,
        "unavailable_reason": None,
        "fast_lag_blocks": FAST_COMPARISON_LAG_BLOCKS,
        "slow_lag_blocks": SLOW_COMPARISON_LAG_BLOCKS,
        "revert_share_of_miss_bps": revert_share_of_miss_bps,
        "blocks_evaluated": len(block_rows),
        "raw_eligible_blocks": raw_eligible_blocks,
        "calibrated_eligible_blocks": cal_eligible_blocks,
        "raw_winner_tier_counts": raw_tier_counts,
        "calibrated_winner_tier_counts": cal_tier_counts,
        "slow_to_fast_flips": slow_to_fast_flips,
        "fast_to_slow_flips": fast_to_slow_flips,
        "slow_to_none_drops": slow_to_none_drops,
        "fast_to_none_drops": fast_to_none_drops,
        "fast_vs_slow_head_to_head_blocks": h2h_blocks,
        "head_to_head_raw_fast_wins": h2h_raw_fast,
        "head_to_head_raw_slow_wins": h2h_raw_slow,
        "head_to_head_calibrated_fast_wins": h2h_cal_fast,
        "head_to_head_calibrated_slow_wins": h2h_cal_slow,
        "total_raw_winner_ev_floor_wei": total_raw_ev_wei,
        "total_calibrated_winner_ev_floor_wei": total_cal_ev_wei,
        "block_comparisons": block_rows,
    }


# ---------------------------------------------------------------------------
# Opt-in Rust FastpathBridge shadow differential parity (exact model_sha256)
# ---------------------------------------------------------------------------


class OpportunityLifecycleBridge(Protocol):
    """Minimal protocol for ``FastpathBridge.calibrate_opportunity_lifecycle`` (and test mocks)."""

    def calibrate_opportunity_lifecycle(self, request: Mapping[str, Any]) -> dict[str, Any]: ...


def _load_default_fastpath_bridge() -> FastpathBridge:
    if os.environ.get(LIB_ENV_VAR):
        return FastpathBridge()
    alt_env = os.environ.get(RUST_FASTPATH_LIB_ENV)
    if alt_env:
        return FastpathBridge(lib_path=Path(alt_env).expanduser())
    return FastpathBridge()


def _resolve_rust_lifecycle_bridge(
    rust_bridge: OpportunityLifecycleBridge | None,
) -> OpportunityLifecycleBridge:
    if rust_bridge is not None:
        if not callable(getattr(rust_bridge, "calibrate_opportunity_lifecycle", None)):
            raise FastpathUnavailableError(
                "injected rust_bridge lacks callable calibrate_opportunity_lifecycle"
            )
        if (
            isinstance(rust_bridge, FastpathBridge)
            and getattr(rust_bridge, "_calibrate_opportunity_lifecycle_fn", None) is None
        ):
            raise FastpathUnavailableError(
                f"native library {rust_bridge.lib_path} lacks "
                "oasis_calibrate_opportunity_lifecycle_json export"
            )
        return rust_bridge

    bridge = _load_default_fastpath_bridge()
    if getattr(bridge, "_calibrate_opportunity_lifecycle_fn", None) is None:
        raise FastpathUnavailableError(
            f"native library {bridge.lib_path} lacks "
            "oasis_calibrate_opportunity_lifecycle_json export"
        )
    return bridge


def _exact_json_equal(left: object, right: object) -> bool:
    """Strict structural equality over JSON values that never conflates bool with int."""
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        if len(left) != len(right):
            return False
        for key, left_val in left.items():
            if key not in right:
                return False
            if not _exact_json_equal(left_val, right[key]):
                return False
        return True
    if type(left) is not type(right):
        return False
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            return False
        return all(_exact_json_equal(a, b) for a, b in zip(left, right, strict=True))
    return left == right


def _count_json_diffs(left: object, right: object) -> int:
    """Count exact leaf/structural mismatches between two JSON trees without bool/int conflation."""
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        all_keys = set(left) | set(right)
        diffs = 0
        for key in all_keys:
            if key not in left or key not in right:
                diffs += 1
            else:
                diffs += _count_json_diffs(left[key], right[key])
        return diffs
    if type(left) is not type(right):
        return 1
    if isinstance(left, list) and isinstance(right, list):
        shared = min(len(left), len(right))
        diffs = abs(len(left) - len(right))
        for idx in range(shared):
            diffs += _count_json_diffs(left[idx], right[idx])
        return diffs
    return 0 if left == right else 1


def _evaluate_rust_lifecycle_shadow(
    bridge: OpportunityLifecycleBridge,
    *,
    observations: Sequence[PoolBlockObservation],
    lags: Sequence[int],
    min_samples: int,
    py_model_dict: Mapping[str, Any],
    python_lifecycle_us: int,
) -> dict[str, Any]:
    """Run Rust lifecycle calibration in shadow mode without mutating canonical Python output."""
    request_payload: dict[str, Any] = {
        "observations": [obs.to_dict() for obs in observations],
        "lags": list(lags),
        "min_samples": min_samples,
    }
    t_rust_start = time.perf_counter_ns()
    rust_model = bridge.calibrate_opportunity_lifecycle(request_payload)
    rust_elapsed_ns = max(0, time.perf_counter_ns() - t_rust_start)
    rust_lifecycle_us = max(1, rust_elapsed_ns // 1_000)

    if not isinstance(rust_model, Mapping):
        raise ValueError("rust calibrate_opportunity_lifecycle response must be a mapping")
    _reject_floats(rust_model, "rust_lifecycle_model")
    for flag, expected in _authority_flags().items():
        if rust_model.get(flag) is not expected:
            raise ValueError(f"rust_lifecycle_model violated fail-closed authority flag {flag!r}")
    _require_nested_non_authority(rust_model, "rust_lifecycle_model")

    py_model_sha256 = _check_sha256(
        py_model_dict.get("model_sha256"), "lifecycle_model.model_sha256"
    )
    raw_rust_sha = rust_model.get("model_sha256")
    if raw_rust_sha is not None and type(raw_rust_sha) is not str:
        raise ValueError("rust_lifecycle_model.model_sha256 must be a string or None")
    rust_model_sha256: str | None = raw_rust_sha

    rust_seal_valid = verify_lifecycle_model_seal(rust_model)
    exact_model_sha256_matched = (
        rust_seal_valid and rust_model_sha256 is not None and rust_model_sha256 == py_model_sha256
    )
    exact_dict_matched = _exact_json_equal(py_model_dict, rust_model)

    if exact_model_sha256_matched and exact_dict_matched:
        mismatches_count = 0
    else:
        py_body = {k: v for k, v in py_model_dict.items() if k != "model_sha256"}
        rust_body = {k: v for k, v in rust_model.items() if k != "model_sha256"}
        body_diffs = _count_json_diffs(py_body, rust_body)
        sha_diff = 0 if rust_model_sha256 == py_model_sha256 else 1
        seal_diff = 0 if rust_seal_valid else 1
        mismatches_count = max(1, body_diffs + sha_diff + seal_diff)

    ratio = Fraction(python_lifecycle_us, rust_lifecycle_us)
    return {
        "mode": "shadow",
        "exact_model_sha256_matched": exact_model_sha256_matched,
        "exact_dict_matched": exact_dict_matched,
        "python_model_sha256": py_model_sha256,
        "rust_model_sha256": rust_model_sha256,
        "observations_count": len(observations),
        "pool_count": _strict_int(
            py_model_dict.get("pool_count"), "lifecycle_model.pool_count", low=0
        ),
        "python_lifecycle_us": python_lifecycle_us,
        "rust_lifecycle_us": rust_lifecycle_us,
        "speedup_ratio": {
            "numerator": ratio.numerator,
            "denominator": ratio.denominator,
        },
        "mismatches_count": mismatches_count,
        **_authority_flags(),
    }


def _normalize_shadow_paths(
    raw: Path | Sequence[Path] | None,
    label: str,
) -> tuple[Path, ...]:
    if raw is None:
        return ()
    if isinstance(raw, Path):
        return (raw,)
    if isinstance(raw, str | bytes | bytearray) or not isinstance(raw, Sequence):
        raise TypeError(
            f"{label} must be a Path, sequence of Paths, or None, got {type(raw).__name__}"
        )
    paths: list[Path] = []
    for idx, entry in enumerate(raw):
        if not isinstance(entry, Path):
            raise TypeError(f"{label}[{idx}] must be a Path, got {type(entry).__name__}")
        paths.append(entry)
    return tuple(paths)


def _format_source_meta(src: LoadedShadowReport) -> dict[str, Any]:
    return {
        "path": src.path,
        "schema": src.schema,
        "file_sha256": src.file_sha256,
        "report_sha256": src.report_sha256,
        "blocks_count": len(src.blocks_by_number),
        "observations_extracted": src.observations_count,
    }


def analyze_opportunity_lifecycle(
    *,
    direct_shadow_path: Path | Sequence[Path] | None = None,
    wsteth_shadow_path: Path | Sequence[Path] | None = None,
    joint_shadow_path: Path | Sequence[Path] | None = None,
    probe_size_reth_wei: int = DEFAULT_PROBE_SIZE_RETH_WEI,
    lags: Sequence[int] = (1, 2, 3, 5),
    min_samples: int = DEFAULT_MIN_SAMPLES,
    revert_share_of_miss_bps: int = DEFAULT_REVERT_SHARE_OF_MISS_BPS,
    min_net_profit_wei: int = DEFAULT_MIN_NET_PROFIT_WEI,
    max_bribe_share_bps: int = DEFAULT_MAX_BRIBE_SHARE_BPS,
    rust_lifecycle_mode: str = "off",
    rust_bridge: OpportunityLifecycleBridge | None = None,
) -> dict[str, Any]:
    """Run offline lifecycle calibration and fast/slow EV comparison, returning sealed JSON."""
    if type(rust_lifecycle_mode) is not str or rust_lifecycle_mode not in RUST_LIFECYCLE_MODES:
        raise ValueError("rust_lifecycle_mode must be 'off' or 'shadow'")

    direct_paths = _normalize_shadow_paths(direct_shadow_path, "direct_shadow_path")
    wsteth_paths = _normalize_shadow_paths(wsteth_shadow_path, "wsteth_shadow_path")
    joint_paths = _normalize_shadow_paths(joint_shadow_path, "joint_shadow_path")
    if not direct_paths and not wsteth_paths and not joint_paths:
        raise ValueError(
            "at least one of --direct-shadow, --wsteth-shadow, or --joint-shadow is required"
        )

    probe = _strict_int(probe_size_reth_wei, "probe_size_reth_wei", low=1)
    validated_min_samples = _strict_int(min_samples, "min_samples", low=1)
    revert_share = _strict_int(revert_share_of_miss_bps, "revert_share_of_miss_bps", low=0)
    if revert_share > BPS_DENOM:
        raise ValueError(f"revert_share_of_miss_bps must be <= {BPS_DENOM}, got {revert_share}")
    min_profit = _strict_int(min_net_profit_wei, "min_net_profit_wei", low=0)
    max_bribe_bps = _strict_int(max_bribe_share_bps, "max_bribe_share_bps", low=0)
    if max_bribe_bps > BPS_DENOM:
        raise ValueError(f"max_bribe_share_bps must be <= {BPS_DENOM}, got {max_bribe_bps}")

    resolved_bridge: OpportunityLifecycleBridge | None = (
        _resolve_rust_lifecycle_bridge(rust_bridge) if rust_lifecycle_mode == "shadow" else None
    )

    direct_srcs = [load_direct_shadow_report(path, probe) for path in direct_paths]
    wsteth_srcs = [load_wsteth_shadow_report(path, probe) for path in wsteth_paths]
    joint_srcs = [load_joint_shadow_report(path, probe) for path in joint_paths]

    loaded_sources = [*direct_srcs, *wsteth_srcs, *joint_srcs]
    all_observations, merged_blocks = _merge_loaded_reports(loaded_sources)

    t_py_start = time.perf_counter_ns()
    model = calibrate_pool_lifecycle(
        all_observations,
        lags=lags,
        min_samples=validated_min_samples,
    )
    py_elapsed_ns = max(0, time.perf_counter_ns() - t_py_start)
    python_lifecycle_us = max(1, py_elapsed_ns // 1_000)

    py_model_dict = model.to_dict()

    rust_lifecycle_shadow: dict[str, Any] | None = None
    if resolved_bridge is not None:
        rust_lifecycle_shadow = _evaluate_rust_lifecycle_shadow(
            resolved_bridge,
            observations=all_observations,
            lags=model.lags,
            min_samples=validated_min_samples,
            py_model_dict=py_model_dict,
            python_lifecycle_us=python_lifecycle_us,
        )

    ev_comparison = _compare_fast_vs_slow_calibrated_ev(
        merged_blocks,
        model=model,
        probe_size_reth_wei=probe,
        revert_share_of_miss_bps=revert_share,
        min_net_profit_wei=min_profit,
        max_bribe_share_bps=max_bribe_bps,
    )

    config_payload: dict[str, Any] = {
        "probe_size_reth_wei": probe,
        "lags": list(model.lags),
        "min_samples": validated_min_samples,
        "revert_share_of_miss_bps": revert_share,
        "min_net_profit_wei": min_profit,
        "max_bribe_share_bps": max_bribe_bps,
    }
    if rust_lifecycle_mode == "shadow":
        config_payload["rust_lifecycle_mode"] = "shadow"

    sources_payload: dict[str, Any] = {
        "direct_shadow": _format_source_meta(direct_srcs[0]) if direct_srcs else None,
        "wsteth_shadow": _format_source_meta(wsteth_srcs[0]) if wsteth_srcs else None,
        "joint_shadow": _format_source_meta(joint_srcs[0]) if joint_srcs else None,
    }
    if len(direct_srcs) > 1 or len(wsteth_srcs) > 1 or len(joint_srcs) > 1:
        sources_payload["all_sources"] = [_format_source_meta(src) for src in loaded_sources]

    report_fields: dict[str, Any] = {
        "schema": LIFECYCLE_REPORT_SCHEMA,
        "chain_id": CHAIN_ID,
        "requests_used": 0,
        "config": config_payload,
        "sources": sources_payload,
        "merged_blocks_count": len(merged_blocks),
        "lifecycle_model": py_model_dict,
        "fast_vs_slow_ev_comparison": ev_comparison,
        **_authority_flags(),
    }
    if rust_lifecycle_shadow is not None:
        report_fields["rust_lifecycle_shadow"] = rust_lifecycle_shadow
    return seal_lifecycle_report(report_fields)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _pos_int_arg(text: str) -> int:
    if _POS_INT_RE.fullmatch(text) is None:
        raise argparse.ArgumentTypeError(f"expected positive base-10 integer, got {text!r}")
    return int(text, 10)


def _bps_int_arg(text: str) -> int:
    if _NONNEG_INT_RE.fullmatch(text) is None:
        raise argparse.ArgumentTypeError(f"expected non-negative base-10 integer, got {text!r}")
    value = int(text, 10)
    if value > BPS_DENOM:
        raise argparse.ArgumentTypeError(f"expected bps in 0..{BPS_DENOM}, got {value}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Offline read-only Ethereum Mainnet opportunity lifecycle & decay calibrator "
            "(pure integer, zero RPC, zero execution authority)."
        )
    )
    parser.add_argument(
        "--direct-shadow",
        action="append",
        type=Path,
        default=None,
        help=(
            "Path to retained direct shadow_report.json (oasis.reth-burn-live-shadow.v1). "
            "Repeatable to merge multiple archives."
        ),
    )
    parser.add_argument(
        "--wsteth-shadow",
        action="append",
        type=Path,
        default=None,
        help=(
            "Path to retained wstETH two-hop shadow_report.json "
            "(oasis.reth-wsteth-forward-shadow.v1). Repeatable to merge multiple archives."
        ),
    )
    parser.add_argument(
        "--joint-shadow",
        action="append",
        type=Path,
        default=None,
        help=(
            "Path to retained joint_arbiter shadow_report.json "
            "(oasis.reth-joint-arbiter-shadow.v1). Repeatable to merge multiple archives."
        ),
    )
    parser.add_argument(
        "--probe-size-reth-wei",
        type=_pos_int_arg,
        default=DEFAULT_PROBE_SIZE_RETH_WEI,
        help=f"Burn probe size in rETH wei (default: {DEFAULT_PROBE_SIZE_RETH_WEI}).",
    )
    parser.add_argument(
        "--lags",
        type=str,
        default=DEFAULT_LAGS_ARG,
        help=f"Comma-separated positive block lags (default: {DEFAULT_LAGS_ARG!r}).",
    )
    parser.add_argument(
        "--min-samples",
        type=_pos_int_arg,
        default=DEFAULT_MIN_SAMPLES,
        help=(
            "Minimum lag-1 positive-net samples for tier calibration "
            f"(default: {DEFAULT_MIN_SAMPLES})."
        ),
    )
    parser.add_argument(
        "--revert-share-of-miss-bps",
        type=_bps_int_arg,
        default=DEFAULT_REVERT_SHARE_OF_MISS_BPS,
        help=(
            "Share of decayed opportunities that revert on-chain in bps "
            f"(default: {DEFAULT_REVERT_SHARE_OF_MISS_BPS})."
        ),
    )
    parser.add_argument(
        "--rust-lifecycle-mode",
        choices=("off", "shadow"),
        default="off",
        help=(
            "Opt-in Rust FastpathBridge.calibrate_opportunity_lifecycle bit-for-bit "
            "model_sha256 shadow parity verification mode (default: off)."
        ),
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Destination path for the new canonical JSON lifecycle report (must not exist).",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    rust_bridge: OpportunityLifecycleBridge | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.direct_shadow and not args.wsteth_shadow and not args.joint_shadow:
        parser.error(
            "at least one of --direct-shadow, --wsteth-shadow, or --joint-shadow is required"
        )
    try:
        parsed_lags = parse_lags_arg(args.lags)
    except ValueError as exc:
        parser.error(str(exc))

    report = analyze_opportunity_lifecycle(
        direct_shadow_path=args.direct_shadow,
        wsteth_shadow_path=args.wsteth_shadow,
        joint_shadow_path=args.joint_shadow,
        probe_size_reth_wei=args.probe_size_reth_wei,
        lags=parsed_lags,
        min_samples=args.min_samples,
        revert_share_of_miss_bps=args.revert_share_of_miss_bps,
        rust_lifecycle_mode=args.rust_lifecycle_mode,
        rust_bridge=rust_bridge,
    )
    write_exclusive_canonical_json(args.out, report)

    stdout_summary: dict[str, Any] = {
        "schema": report["schema"],
        "out": str(args.out),
        "pool_count": report["lifecycle_model"]["pool_count"],
        "tier_counts": report["lifecycle_model"]["tier_counts"],
        "slow_to_fast_flips": report["fast_vs_slow_ev_comparison"]["slow_to_fast_flips"],
        "requests_used": report["requests_used"],
        "model_sha256": report["lifecycle_model"]["model_sha256"],
        "report_sha256": report["report_sha256"],
        **_authority_flags(),
    }
    exit_code = 0
    if args.rust_lifecycle_mode == "shadow":
        rls = report["rust_lifecycle_shadow"]
        stdout_summary["rust_lifecycle_exact_sha256_matched"] = rls["exact_model_sha256_matched"]
        stdout_summary["rust_lifecycle_us"] = rls["rust_lifecycle_us"]
        if rls["exact_model_sha256_matched"] is not True or rls["exact_dict_matched"] is not True:
            exit_code = 3
    print(json.dumps(stdout_summary, sort_keys=True, separators=(",", ":")))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
