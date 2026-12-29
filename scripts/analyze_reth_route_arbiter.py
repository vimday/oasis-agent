"""Offline read-only CLI for unified cross-venue rETH burn route arbitration analysis.

Zero network calls, zero RPC requests, zero private keys, zero signing or broadcast authority.
Reads retained Aleph Ethereum Mainnet shadow reports:
- ``--direct-shadow <path/to/shadow_report.json>`` (``oasis.reth-burn-live-shadow.v1`` with
  ``direct_quote_capture`` / ``direct_quotes`` / ``ladder`` / optional ``split_routing_ladder``)
- ``--wsteth-shadow <path/to/shadow_report.json>`` (``oasis.reth-wsteth-forward-shadow.v1`` with
  ``ladder``)

Verifies input ``report_sha256`` and authority locks fail-closed, refuses symlinks and output
overwrites, evaluates unified cross-venue route arbitration in 100% pure Python ``int`` /
``Fraction`` arithmetic (ZERO floats), runs an exact cross-regime base-fee stress sweep, and
emits deterministic canonical JSON (``schema: "oasis.reth-route-arbiter-analysis.v1"``) sealed
with ``report_sha256``.
"""

import argparse
import json
import os
import re
import sys
import tempfile
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any, Final, NoReturn

# Keep the direct script entry point usable outside the repository working directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.fastpath.burn_competition import integer_stats
from oasis_agent.fastpath.cl_tick_probe import CANONICAL_RETH_VENUES
from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_POOL_ID
from oasis_agent.fastpath.reth_burn_arbiter import (
    BPS_DENOM,
    DEFAULT_COMPETITOR_WSTETH_MEDIAN_GAS,
    DEFAULT_DIRECT_EKUBO_GAS,
    DEFAULT_DIRECT_SPLIT_GAS,
    DEFAULT_DIRECT_UNIV4_GAS,
    DEFAULT_LIGHT_INVENTORY_GAS,
    DEFAULT_MAX_BRIBE_SHARE_BPS,
    DEFAULT_MIN_NET_PROFIT_WEI,
    DEFAULT_WSTETH_TWO_HOP_GAS,
    GWEI,
    ROUTE_FAMILIES,
    AntiSelfBidLedger,
    RethBurnRouteCandidate,
    arbitrate_reth_burn_routes,
    compute_base_fee_crossover_wei,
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

ANALYSIS_REPORT_SCHEMA: Final[str] = "oasis.reth-route-arbiter-analysis.v1"
WSTETH_SHADOW_SCHEMA: Final[str] = "oasis.reth-wsteth-forward-shadow.v1"
DIRECT_SINGLE_TICK_LADDER_SCHEMA: Final[str] = "reth_direct_ladder.v2"

CHAIN_ID: Final[int] = 1
DEFAULT_PROBE_SIZE_RETH_WEI: Final[int] = 100_000_000_000_000_000  # 0.1 rETH
DEFAULT_INVENTORY_RETH_WEI: Final[int] = 0
DEFAULT_INVENTORY_REFILL_COST_BPS: Final[int] = 5
DEFAULT_STRESS_BASE_FEES_GWEI: Final[str] = "0.05,0.3,0.6,2.0"
MAX_DOCUMENT_BYTES: Final[int] = 128 * 1024 * 1024
MAX_STRESS_POINTS: Final[int] = 32

_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{64}$")
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_NONNEG_INT_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_POS_INT_RE: Final[re.Pattern[str]] = re.compile(r"^[1-9][0-9]*$")
_GWEI_DECIMAL_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.[0-9]{1,9})?$")

_VENUE_TO_POOL_ID: Final[dict[str, str]] = {
    venue: pool_id for venue, _, _, pool_id, _ in CANONICAL_RETH_VENUES if pool_id is not None
}
_WIN_COUNT_BUCKETS: Final[tuple[str, ...]] = (*ROUTE_FAMILIES, "none")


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
    if not path.is_file():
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


def seal_analysis_report(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Attach deterministic ``report_sha256`` over all fields except ``report_sha256``."""
    body = {k: v for k, v in fields.items() if k != "report_sha256"}
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


# ---------------------------------------------------------------------------
# Pure-integer parsing & exact Gwei formatting (zero floats)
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


def parse_stress_base_fees_gwei(raw: str) -> tuple[tuple[str, int], ...]:
    """Parse comma-separated Gwei values via exact ``Decimal``/``Fraction`` into integer wei."""
    if type(raw) is not str or not raw.strip():
        raise ValueError("stress_base_fees_gwei must be a non-empty comma-separated list")
    tokens = [part.strip() for part in raw.split(",")]
    if not tokens or len(tokens) > MAX_STRESS_POINTS:
        raise ValueError(f"stress_base_fees_gwei must contain 1..{MAX_STRESS_POINTS} entries")

    parsed: list[tuple[str, int]] = []
    seen_wei: set[int] = set()
    for token in tokens:
        if _GWEI_DECIMAL_RE.fullmatch(token) is None:
            raise ValueError(
                f"invalid Gwei value {token!r}: expected non-negative decimal with <= 9 decimals"
            )
        dec = Decimal(token)
        exact_wei = Fraction(dec) * GWEI
        if exact_wei.denominator != 1:
            raise ValueError(f"Gwei value {token!r} does not resolve to an exact integer wei")
        wei_val = exact_wei.numerator
        if wei_val in seen_wei:
            raise ValueError(f"duplicate stress base fee: {token!r} ({wei_val} wei)")
        seen_wei.add(wei_val)
        parsed.append((token, wei_val))
    return tuple(parsed)


def format_exact_gwei_decimal(wei_exact: Fraction, *, places: int = 9) -> str:
    """Format an exact non-negative wei ``Fraction`` as a pure-integer Gwei decimal string."""
    if wei_exact < 0:
        raise ValueError("wei_exact must be non-negative")
    scale = 10**places
    scaled = (wei_exact.numerator * scale) // (wei_exact.denominator * GWEI)
    whole, frac = divmod(scaled, scale)
    frac_text = f"{frac:0{places}d}".rstrip("0")
    return f"{whole}.{frac_text}" if frac_text else str(whole)


def _ceil_div(numerator: int, denominator: int) -> int:
    return (numerator + denominator - 1) // denominator


# ---------------------------------------------------------------------------
# Shadow report loaders & block candidate extractors
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ParsedBlockObservation:
    """Normalized single-block observation extracted from one retained shadow report."""

    block_number: int
    block_hash: str
    base_fee_wei: int
    exchange_rate_wad: int
    candidates: tuple[RethBurnRouteCandidate, ...]
    source_kind: str


@dataclass(frozen=True, slots=True)
class ParsedShadowSource:
    """Verified metadata and normalized blocks from one retained shadow report."""

    kind: str
    path: str
    schema: str
    file_sha256: str
    report_sha256: str
    blocks_by_number: dict[int, ParsedBlockObservation]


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
    recorded_sha = _check_sha256(report.get("report_sha256"), f"{label}.report_sha256")
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    computed_sha = sha256_hex(canonical_json(body))
    if computed_sha != recorded_sha:
        raise ValueError(f"{label} report_sha256 verification failed")
    return report


def _gas_for_direct_pool(pool_id: str, venue: str) -> int:
    if pool_id.lower() == EKUBO_ETH_RETH_POOL_ID.lower() or "ekubo" in venue.lower():
        return DEFAULT_DIRECT_EKUBO_GAS
    return DEFAULT_DIRECT_UNIV4_GAS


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
            else f"direct:{pool_id[:10]}"
        )
        existing = out_by_pool.get(pool_id)
        if existing is not None and existing[1] != eth_in:
            raise ValueError(
                f"conflicting direct eth_in_wei for pool {pool_id}: {existing[1]} vs {eth_in}"
            )
        out_by_pool[pool_id] = (venue, eth_in)


def _verify_optional_ladder_sha256(ladder: Mapping[str, Any], label: str) -> None:
    recorded = ladder.get("ladder_sha256")
    if recorded is None:
        return
    checked = _check_sha256(recorded, f"{label}.ladder_sha256")
    body = {k: v for k, v in ladder.items() if k != "ladder_sha256"}
    if sha256_hex(canonical_json(body)) != checked:
        raise ValueError(f"{label} ladder_sha256 verification failed")


def _extract_direct_quotes_from_ladder(
    ladder: Mapping[str, Any],
    probe_size_reth_wei: int,
    out_by_pool: dict[str, tuple[str, int]],
) -> None:
    _verify_optional_ladder_sha256(ladder, "direct.ladder")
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
    if matched_exact_level:
        return

    # Fall back to exact frozen curve evaluation when probe_size lies between ladder levels.
    schema = ladder.get("schema")
    curves = ladder.get("curves")
    if not isinstance(curves, Mapping):
        return
    venue_by_pool: dict[str, str] = {pid: venue for venue, pid in _VENUE_TO_POOL_ID.items()}
    if schema == MULTITICK_LADDER_SCHEMA:
        for pool_id, curve in curves.items():
            if not isinstance(pool_id, str) or not isinstance(curve, Mapping):
                continue
            try:
                eth_in = evaluate_frozen_multitick_curve(pool_id, curve, probe_size_reth_wei)
            except ValueError:
                continue
            norm_pid = pool_id.lower()
            venue = venue_by_pool.get(norm_pid, f"direct:{norm_pid[:10]}")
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
                venue = venue_by_pool.get(norm_pid, f"direct:{norm_pid[:10]}")
                out_by_pool.setdefault(norm_pid, (venue, eth_in))


def _extract_direct_block_candidates(
    block: Mapping[str, Any],
    probe_size_reth_wei: int,
) -> tuple[RethBurnRouteCandidate, ...]:
    quotes_by_pool: dict[str, tuple[str, int]] = {}

    capture = block.get("direct_quote_capture")
    if isinstance(capture, Mapping):
        ladder = capture.get("ladder")
        if isinstance(ladder, Mapping):
            _extract_direct_quotes_from_ladder(ladder, probe_size_reth_wei, quotes_by_pool)
        raw_quotes = capture.get("quotes")
        if isinstance(raw_quotes, list):
            _extract_direct_quotes_from_rows(raw_quotes, probe_size_reth_wei, quotes_by_pool)

    # Also support normalized direct_quotes containers when present.
    direct_quotes = block.get("direct_quotes")
    if isinstance(direct_quotes, list):
        _extract_direct_quotes_from_rows(direct_quotes, probe_size_reth_wei, quotes_by_pool)
    elif isinstance(direct_quotes, Mapping):
        ladder = direct_quotes.get("ladder")
        if isinstance(ladder, Mapping):
            _extract_direct_quotes_from_ladder(ladder, probe_size_reth_wei, quotes_by_pool)
        raw_quotes = direct_quotes.get("quotes")
        if isinstance(raw_quotes, list):
            _extract_direct_quotes_from_rows(raw_quotes, probe_size_reth_wei, quotes_by_pool)

    # Top-level block ladder fallback if provided directly on block.
    top_ladder = block.get("ladder")
    if isinstance(top_ladder, Mapping):
        _extract_direct_quotes_from_ladder(top_ladder, probe_size_reth_wei, quotes_by_pool)

    candidates: list[RethBurnRouteCandidate] = []
    seen_direct_route_ids: set[str] = set()
    for pool_id in sorted(quotes_by_pool):
        venue, eth_in = quotes_by_pool[pool_id]
        route_id = f"direct_single:{venue}"
        if route_id in seen_direct_route_ids:
            raise ValueError(f"duplicate direct venue {venue!r} across distinct pool_ids")
        seen_direct_route_ids.add(route_id)
        candidates.append(
            RethBurnRouteCandidate(
                route_id=route_id,
                route_family="direct_single",
                path_tier="fast",
                venue=venue,
                pool_ids=(pool_id,),
                reth_burn_wei=probe_size_reth_wei,
                eth_in_wei=eth_in,
                gas_used=_gas_for_direct_pool(pool_id, venue),
            )
        )

    # Optional multi-venue direct split candidate from split_routing_ladder.
    split_ladder = block.get("split_routing_ladder")
    if isinstance(split_ladder, list):
        pool_id_by_venue: dict[str, str] = dict(_VENUE_TO_POOL_ID)
        raw_pools = block.get("pools")
        if isinstance(raw_pools, list):
            for pool_entry in raw_pools:
                if isinstance(pool_entry, Mapping):
                    p_venue = pool_entry.get("venue")
                    p_id = pool_entry.get("pool_id")
                    if (
                        isinstance(p_venue, str)
                        and p_venue
                        and isinstance(p_id, str)
                        and _HASH32_RE.fullmatch(p_id) is not None
                    ):
                        pool_id_by_venue[p_venue] = p_id.lower()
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
                resolved_pool = pool_id_by_venue.get(clean_venue, clean_venue.lower())
                if resolved_pool not in seen_leg_pools:
                    seen_leg_pools.add(resolved_pool)
                    leg_pools.append(resolved_pool)
            if leg_pools:
                venue_label = "direct_split:" + "+".join(sorted(leg_venues))
                candidates.append(
                    RethBurnRouteCandidate(
                        route_id="direct_split:multi_venue",
                        route_family="direct_split",
                        path_tier="slow",
                        venue=venue_label,
                        pool_ids=tuple(sorted(leg_pools)),
                        reth_burn_wei=probe_size_reth_wei,
                        eth_in_wei=eth_in,
                        gas_used=DEFAULT_DIRECT_SPLIT_GAS,
                    )
                )
            break

    return tuple(candidates)


def load_direct_shadow_source(path: Path, probe_size_reth_wei: int) -> ParsedShadowSource:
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

    blocks_by_number: dict[int, ParsedBlockObservation] = {}
    for idx, raw_block in enumerate(raw_blocks):
        if not isinstance(raw_block, Mapping):
            raise ValueError(f"--direct-shadow blocks[{idx}] must be an object")
        blk_num = _strict_int(
            raw_block.get("block_number"), f"--direct-shadow.blocks[{idx}].block_number", low=0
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
        candidates = _extract_direct_block_candidates(raw_block, probe_size_reth_wei)
        blocks_by_number[blk_num] = ParsedBlockObservation(
            block_number=blk_num,
            block_hash=blk_hash,
            base_fee_wei=base_fee,
            exchange_rate_wad=exchange_rate,
            candidates=candidates,
            source_kind="direct_shadow",
        )

    return ParsedShadowSource(
        kind="direct_shadow",
        path=str(path),
        schema=DIRECT_SHADOW_SCHEMA,
        file_sha256=file_sha256,
        report_sha256=str(report["report_sha256"]),
        blocks_by_number=blocks_by_number,
    )


def _extract_wsteth_block_candidates(
    block: Mapping[str, Any],
    probe_size_reth_wei: int,
    *,
    wsteth_gas_used: int = DEFAULT_WSTETH_TWO_HOP_GAS,
) -> tuple[RethBurnRouteCandidate, ...]:
    ladder = block.get("ladder")
    if not isinstance(ladder, Mapping):
        return ()
    _verify_optional_ladder_sha256(ladder, "wsteth.ladder")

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
                raw_size, "wsteth.ladder.level.reth_out_wei", positive=True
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
                        raw_eth_in, "wsteth.quote.eth_in_wei", positive=True
                    )
                    leg1_pool_id = _check_hash32(
                        row.get("leg1_pool_id"), "wsteth.quote.leg1_pool_id"
                    )
                    leg2_pool_id = _check_hash32(
                        row.get("leg2_pool_id"), "wsteth.quote.leg2_pool_id"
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

    candidates: list[RethBurnRouteCandidate] = []
    seen_wsteth_ids: set[str] = set()
    for leg2_pool_id in sorted(quotes_by_leg2):
        leg1_pool_id, eth_in = quotes_by_leg2[leg2_pool_id]
        pool_ids = (leg1_pool_id,) if leg1_pool_id == leg2_pool_id else (leg1_pool_id, leg2_pool_id)
        venue_id = f"wsteth_two_hop:{leg2_pool_id[:10]}"
        if venue_id in seen_wsteth_ids:
            venue_id = f"wsteth_two_hop:{leg2_pool_id}"
        seen_wsteth_ids.add(venue_id)
        candidates.append(
            RethBurnRouteCandidate(
                route_id=venue_id,
                route_family="wsteth_two_hop",
                path_tier="slow",
                venue=venue_id,
                pool_ids=pool_ids,
                reth_burn_wei=probe_size_reth_wei,
                eth_in_wei=eth_in,
                gas_used=wsteth_gas_used,
            )
        )
    return tuple(candidates)


def load_wsteth_shadow_source(path: Path, probe_size_reth_wei: int) -> ParsedShadowSource:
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

    blocks_by_number: dict[int, ParsedBlockObservation] = {}
    for idx, raw_block in enumerate(raw_blocks):
        if not isinstance(raw_block, Mapping):
            raise ValueError(f"--wsteth-shadow blocks[{idx}] must be an object")
        blk_num = _strict_int(
            raw_block.get("block_number"), f"--wsteth-shadow.blocks[{idx}].block_number", low=0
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
        candidates = _extract_wsteth_block_candidates(raw_block, probe_size_reth_wei)
        blocks_by_number[blk_num] = ParsedBlockObservation(
            block_number=blk_num,
            block_hash=blk_hash,
            base_fee_wei=base_fee,
            exchange_rate_wad=exchange_rate,
            candidates=candidates,
            source_kind="wsteth_shadow",
        )

    return ParsedShadowSource(
        kind="wsteth_shadow",
        path=str(path),
        schema=WSTETH_SHADOW_SCHEMA,
        file_sha256=file_sha256,
        report_sha256=str(report["report_sha256"]),
        blocks_by_number=blocks_by_number,
    )


# ---------------------------------------------------------------------------
# Unified block assembly, evaluation, stress sweep & crossover aggregation
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CombinedBlockInput:
    """Merged block inputs ready for unified route arbitration."""

    block_number: int
    block_hash: str
    base_fee_wei: int
    exchange_rate_wad: int
    alignment: str
    candidates: tuple[RethBurnRouteCandidate, ...]


def _append_light_inventory_candidate(
    candidates: tuple[RethBurnRouteCandidate, ...],
    *,
    probe_size_reth_wei: int,
    inventory_reth_wei: int,
    inventory_refill_cost_bps: int,
) -> tuple[RethBurnRouteCandidate, ...]:
    if inventory_reth_wei < probe_size_reth_wei or not candidates:
        return candidates
    # Mark inventory acquisition cost at the best observed DEX replacement cost in this block.
    best_dex_eth_in_wei = min(item.eth_in_wei for item in candidates)
    refill_cost_wei = (
        0
        if inventory_refill_cost_bps == 0
        else _ceil_div(best_dex_eth_in_wei * inventory_refill_cost_bps, BPS_DENOM)
    )
    light_candidate = RethBurnRouteCandidate(
        route_id="light_inventory",
        route_family="light_inventory",
        path_tier="fast",
        venue="light_inventory",
        pool_ids=(),
        reth_burn_wei=probe_size_reth_wei,
        eth_in_wei=best_dex_eth_in_wei,
        gas_used=DEFAULT_LIGHT_INVENTORY_GAS,
        extra_cost_wei=refill_cost_wei,
        requires_inventory_reth_wei=probe_size_reth_wei,
    )
    return (*candidates, light_candidate)


def _combine_sources(
    direct_source: ParsedShadowSource | None,
    wsteth_source: ParsedShadowSource | None,
    *,
    probe_size_reth_wei: int,
    inventory_reth_wei: int,
    inventory_refill_cost_bps: int,
) -> tuple[tuple[CombinedBlockInput, ...], tuple[CombinedBlockInput, ...]]:
    direct_blocks = {} if direct_source is None else direct_source.blocks_by_number
    wsteth_blocks = {} if wsteth_source is None else wsteth_source.blocks_by_number
    all_block_numbers = sorted(set(direct_blocks) | set(wsteth_blocks))

    combined: list[CombinedBlockInput] = []
    aligned_overlap: list[CombinedBlockInput] = []

    for blk_num in all_block_numbers:
        d_blk = direct_blocks.get(blk_num)
        w_blk = wsteth_blocks.get(blk_num)
        if d_blk is not None and w_blk is not None:
            if d_blk.block_hash != w_blk.block_hash:
                raise ValueError(
                    f"conflicting block_hash at overlapping block {blk_num}: "
                    f"{d_blk.block_hash} vs {w_blk.block_hash}"
                )
            if d_blk.base_fee_wei != w_blk.base_fee_wei:
                raise ValueError(
                    f"conflicting base_fee_wei at overlapping block {blk_num}: "
                    f"{d_blk.base_fee_wei} vs {w_blk.base_fee_wei}"
                )
            if d_blk.exchange_rate_wad != w_blk.exchange_rate_wad:
                raise ValueError(
                    f"conflicting exchange_rate_wad at overlapping block {blk_num}: "
                    f"{d_blk.exchange_rate_wad} vs {w_blk.exchange_rate_wad}"
                )
            merged_cands = _append_light_inventory_candidate(
                (*d_blk.candidates, *w_blk.candidates),
                probe_size_reth_wei=probe_size_reth_wei,
                inventory_reth_wei=inventory_reth_wei,
                inventory_refill_cost_bps=inventory_refill_cost_bps,
            )
            entry = CombinedBlockInput(
                block_number=blk_num,
                block_hash=d_blk.block_hash,
                base_fee_wei=d_blk.base_fee_wei,
                exchange_rate_wad=d_blk.exchange_rate_wad,
                alignment="aligned_overlap",
                candidates=merged_cands,
            )
            combined.append(entry)
            aligned_overlap.append(entry)
        elif d_blk is not None:
            cands = _append_light_inventory_candidate(
                d_blk.candidates,
                probe_size_reth_wei=probe_size_reth_wei,
                inventory_reth_wei=inventory_reth_wei,
                inventory_refill_cost_bps=inventory_refill_cost_bps,
            )
            combined.append(
                CombinedBlockInput(
                    block_number=blk_num,
                    block_hash=d_blk.block_hash,
                    base_fee_wei=d_blk.base_fee_wei,
                    exchange_rate_wad=d_blk.exchange_rate_wad,
                    alignment="direct_only",
                    candidates=cands,
                )
            )
        elif w_blk is not None:
            cands = _append_light_inventory_candidate(
                w_blk.candidates,
                probe_size_reth_wei=probe_size_reth_wei,
                inventory_reth_wei=inventory_reth_wei,
                inventory_refill_cost_bps=inventory_refill_cost_bps,
            )
            combined.append(
                CombinedBlockInput(
                    block_number=blk_num,
                    block_hash=w_blk.block_hash,
                    base_fee_wei=w_blk.base_fee_wei,
                    exchange_rate_wad=w_blk.exchange_rate_wad,
                    alignment="wsteth_only",
                    candidates=cands,
                )
            )
    return tuple(combined), tuple(aligned_overlap)


def _empty_win_counts() -> dict[str, int]:
    return dict.fromkeys(_WIN_COUNT_BUCKETS, 0)


def _best_candidate_by_family(
    candidates: Sequence[RethBurnRouteCandidate],
) -> dict[str, RethBurnRouteCandidate]:
    best: dict[str, RethBurnRouteCandidate] = {}
    for cand in candidates:
        existing = best.get(cand.route_family)
        if existing is None or (
            cand.eth_in_wei + cand.extra_cost_wei,
            cand.gas_used,
            cand.route_id,
        ) < (
            existing.eth_in_wei + existing.extra_cost_wei,
            existing.gas_used,
            existing.route_id,
        ):
            best[cand.route_family] = cand
    return best


def _summarize_family_crossovers(blocks: Sequence[CombinedBlockInput]) -> dict[str, Any]:
    pair_dominance: dict[str, Counter[str]] = {}
    pair_crossovers_wei: dict[str, list[int]] = {}
    pair_samples: dict[str, list[dict[str, Any]]] = {}

    for block in blocks:
        by_family = _best_candidate_by_family(block.candidates)
        families = sorted(by_family)
        for i in range(len(families)):
            for j in range(i + 1, len(families)):
                fam_a = families[i]
                fam_b = families[j]
                pair_key = f"{fam_a}__vs__{fam_b}"
                result = compute_base_fee_crossover_wei(by_family[fam_a], by_family[fam_b])
                pair_dominance.setdefault(pair_key, Counter())[result["dominance"]] += 1
                pair_crossovers_wei.setdefault(pair_key, [])
                pair_samples.setdefault(pair_key, [])
                if result["crossover_base_fee_wei"] is not None:
                    c_wei = result["crossover_base_fee_wei"]
                    exact_dict = result["crossover_exact_wei"]
                    exact_frac = Fraction(exact_dict["numerator"], exact_dict["denominator"])
                    gwei_frac = exact_frac / GWEI
                    pair_crossovers_wei[pair_key].append(c_wei)
                    pair_samples[pair_key].append(
                        {
                            "block_number": block.block_number,
                            "lower_gas_route_id": result["lower_gas_route_id"],
                            "higher_gas_route_id": result["higher_gas_route_id"],
                            "crossover_base_fee_wei": c_wei,
                            "crossover_gwei_exact": {
                                "numerator": gwei_frac.numerator,
                                "denominator": gwei_frac.denominator,
                            },
                            "crossover_gwei_decimal": format_exact_gwei_decimal(exact_frac),
                        }
                    )

    summary: dict[str, Any] = {}
    for pair_key in sorted(pair_dominance):
        wei_values = pair_crossovers_wei[pair_key]
        stats = integer_stats(wei_values)
        median_wei = stats["median"]
        median_gwei_exact: dict[str, int] | None = None
        median_gwei_decimal: str | None = None
        if type(median_wei) is int:
            gwei_frac = Fraction(median_wei, GWEI)
            median_gwei_exact = {
                "numerator": gwei_frac.numerator,
                "denominator": gwei_frac.denominator,
            }
            median_gwei_decimal = format_exact_gwei_decimal(Fraction(median_wei, 1))
        summary[pair_key] = {
            "blocks_compared": sum(pair_dominance[pair_key].values()),
            "dominance_counts": dict(sorted(pair_dominance[pair_key].items())),
            "crossover_blocks": len(wei_values),
            "crossover_base_fee_wei_stats": stats,
            "median_crossover_gwei_exact": median_gwei_exact,
            "median_crossover_gwei_decimal": median_gwei_decimal,
            "samples": pair_samples[pair_key][:10],
        }
    return summary


def _evaluate_block_set(
    blocks: Sequence[CombinedBlockInput],
    *,
    probe_size_reth_wei: int,
    inventory_reth_wei: int,
    stress_base_fees: Sequence[tuple[str, int]],
    min_net_profit_wei: int,
    max_bribe_share_bps: int,
    include_block_details: bool,
) -> dict[str, Any]:
    observed_win_counts = _empty_win_counts()
    observed_winners_by_block: dict[int, tuple[str | None, str]] = {}
    observed_max_bid_caps: list[int] = []
    observed_policy_bribes: list[int] = []
    block_rows: list[dict[str, Any]] = []
    ledger = AntiSelfBidLedger()

    for block in blocks:
        epoch_id = f"block:{block.block_number}:probe:{probe_size_reth_wei}"
        decision = arbitrate_reth_burn_routes(
            block_number=block.block_number,
            block_hash=block.block_hash,
            collateral_epoch_id=epoch_id,
            reth_burn_wei=probe_size_reth_wei,
            exchange_rate_wad=block.exchange_rate_wad,
            base_fee_wei=block.base_fee_wei,
            candidates=block.candidates,
            inventory_reth_wei=inventory_reth_wei,
            min_net_profit_wei=min_net_profit_wei,
            max_bribe_share_bps=max_bribe_share_bps,
        )
        admission = ledger.try_admit(decision, mark_submitted=decision.has_eligible_route)
        winner_family: str
        winner_route_id: str | None
        if decision.selected is not None:
            winner_family = decision.selected.candidate.route_family
            winner_route_id = decision.selected.candidate.route_id
            observed_max_bid_caps.append(decision.selected.max_bid_capacity_wei)
            observed_policy_bribes.append(decision.selected.policy_max_bribe_wei)
        else:
            winner_family = "none"
            winner_route_id = None
        observed_win_counts[winner_family] += 1
        observed_winners_by_block[block.block_number] = (winner_route_id, winner_family)

        if include_block_details:
            block_rows.append(
                {
                    "block_number": block.block_number,
                    "block_hash": block.block_hash,
                    "alignment": block.alignment,
                    "base_fee_wei": block.base_fee_wei,
                    "exchange_rate_wad": block.exchange_rate_wad,
                    "candidate_count": len(block.candidates),
                    "winner_route_id": winner_route_id,
                    "winner_route_family": winner_family,
                    "winner_ev_floor_wei": (
                        None if decision.selected is None else decision.selected.ev_floor_wei
                    ),
                    "winner_max_bid_capacity_wei": (
                        None
                        if decision.selected is None
                        else decision.selected.max_bid_capacity_wei
                    ),
                    "winner_policy_max_bribe_wei": (
                        None
                        if decision.selected is None
                        else decision.selected.policy_max_bribe_wei
                    ),
                    "runner_up_crossover": decision.runner_up_crossover,
                    "decision_sha256": decision.decision_sha256,
                    "ledger_admission": admission.to_dict(),
                }
            )

    observed_bid_stats = integer_stats(observed_max_bid_caps)
    observed_policy_stats = integer_stats(observed_policy_bribes)

    sweep_rows: list[dict[str, Any]] = []
    previous_winners: dict[int, tuple[str | None, str]] | None = None
    for gwei_label, stress_wei in stress_base_fees:
        regime_win_counts = _empty_win_counts()
        regime_max_bid_caps: list[int] = []
        regime_policy_bribes: list[int] = []
        regime_winners: dict[int, tuple[str | None, str]] = {}
        shifts_vs_observed_route = 0
        shifts_vs_observed_family = 0
        shifts_vs_prev_route = 0
        shifts_vs_prev_family = 0

        for block in blocks:
            epoch_id = f"block:{block.block_number}:probe:{probe_size_reth_wei}:bf:{stress_wei}"
            decision = arbitrate_reth_burn_routes(
                block_number=block.block_number,
                block_hash=block.block_hash,
                collateral_epoch_id=epoch_id,
                reth_burn_wei=probe_size_reth_wei,
                exchange_rate_wad=block.exchange_rate_wad,
                base_fee_wei=stress_wei,
                candidates=block.candidates,
                inventory_reth_wei=inventory_reth_wei,
                min_net_profit_wei=min_net_profit_wei,
                max_bribe_share_bps=max_bribe_share_bps,
            )
            fam: str
            rid: str | None
            if decision.selected is not None:
                fam = decision.selected.candidate.route_family
                rid = decision.selected.candidate.route_id
                regime_max_bid_caps.append(decision.selected.max_bid_capacity_wei)
                regime_policy_bribes.append(decision.selected.policy_max_bribe_wei)
            else:
                fam = "none"
                rid = None
            regime_win_counts[fam] += 1
            regime_winners[block.block_number] = (rid, fam)

            obs_rid, obs_fam = observed_winners_by_block[block.block_number]
            if rid != obs_rid:
                shifts_vs_observed_route += 1
            if fam != obs_fam:
                shifts_vs_observed_family += 1
            if previous_winners is not None:
                prev_rid, prev_fam = previous_winners[block.block_number]
                if rid != prev_rid:
                    shifts_vs_prev_route += 1
                if fam != prev_fam:
                    shifts_vs_prev_family += 1

        bid_stats = integer_stats(regime_max_bid_caps)
        policy_stats = integer_stats(regime_policy_bribes)
        sweep_rows.append(
            {
                "base_fee_gwei": gwei_label,
                "base_fee_wei": stress_wei,
                "blocks_evaluated": len(blocks),
                "eligible_blocks": len(regime_max_bid_caps),
                "route_win_counts": regime_win_counts,
                "winner_shifts_vs_observed_route": shifts_vs_observed_route,
                "winner_shifts_vs_observed_family": shifts_vs_observed_family,
                "winner_shifts_vs_previous_route": (
                    None if previous_winners is None else shifts_vs_prev_route
                ),
                "winner_shifts_vs_previous_family": (
                    None if previous_winners is None else shifts_vs_prev_family
                ),
                "median_max_bid_capacity_wei": bid_stats["median"],
                "max_bid_capacity_wei_stats": bid_stats,
                "median_policy_max_bribe_wei": policy_stats["median"],
                "policy_max_bribe_wei_stats": policy_stats,
            }
        )
        previous_winners = regime_winners

    result: dict[str, Any] = {
        "blocks_evaluated": len(blocks),
        "eligible_blocks": len(observed_max_bid_caps),
        "route_win_counts": observed_win_counts,
        "median_max_bid_capacity_wei": observed_bid_stats["median"],
        "max_bid_capacity_wei_stats": observed_bid_stats,
        "median_policy_max_bribe_wei": observed_policy_stats["median"],
        "policy_max_bribe_wei_stats": observed_policy_stats,
        "base_fee_regime_sweep": sweep_rows,
        "family_crossovers": _summarize_family_crossovers(blocks),
        "anti_self_bid_ledger": ledger.summary(),
    }
    if include_block_details:
        result["observed_blocks"] = block_rows
    return result


def analyze_shadow_reports(
    *,
    direct_shadow_path: Path | None,
    wsteth_shadow_path: Path | None,
    probe_size_reth_wei: int = DEFAULT_PROBE_SIZE_RETH_WEI,
    inventory_reth_wei: int = DEFAULT_INVENTORY_RETH_WEI,
    inventory_refill_cost_bps: int = DEFAULT_INVENTORY_REFILL_COST_BPS,
    stress_base_fees_gwei: str = DEFAULT_STRESS_BASE_FEES_GWEI,
    min_net_profit_wei: int = DEFAULT_MIN_NET_PROFIT_WEI,
    max_bribe_share_bps: int = DEFAULT_MAX_BRIBE_SHARE_BPS,
) -> dict[str, Any]:
    """Run complete offline cross-venue route arbitration analysis and return sealed JSON."""
    if direct_shadow_path is None and wsteth_shadow_path is None:
        raise ValueError("at least one of --direct-shadow or --wsteth-shadow is required")

    probe = _strict_int(probe_size_reth_wei, "probe_size_reth_wei", low=1)
    inventory = _strict_int(inventory_reth_wei, "inventory_reth_wei", low=0)
    refill_bps = _strict_int(inventory_refill_cost_bps, "inventory_refill_cost_bps", low=0)
    if refill_bps > BPS_DENOM:
        raise ValueError(f"inventory_refill_cost_bps must be <= {BPS_DENOM}, got {refill_bps}")
    min_profit = _strict_int(min_net_profit_wei, "min_net_profit_wei", low=0)
    max_share_bps = _strict_int(max_bribe_share_bps, "max_bribe_share_bps", low=0)
    if max_share_bps > BPS_DENOM:
        raise ValueError(f"max_bribe_share_bps must be <= {BPS_DENOM}, got {max_share_bps}")
    stress_base_fees = parse_stress_base_fees_gwei(stress_base_fees_gwei)

    direct_source = (
        None if direct_shadow_path is None else load_direct_shadow_source(direct_shadow_path, probe)
    )
    wsteth_source = (
        None if wsteth_shadow_path is None else load_wsteth_shadow_source(wsteth_shadow_path, probe)
    )

    combined_blocks, overlap_blocks = _combine_sources(
        direct_source,
        wsteth_source,
        probe_size_reth_wei=probe,
        inventory_reth_wei=inventory,
        inventory_refill_cost_bps=refill_bps,
    )

    unified_eval = _evaluate_block_set(
        combined_blocks,
        probe_size_reth_wei=probe,
        inventory_reth_wei=inventory,
        stress_base_fees=stress_base_fees,
        min_net_profit_wei=min_profit,
        max_bribe_share_bps=max_share_bps,
        include_block_details=True,
    )

    aligned_overlap_eval = _evaluate_block_set(
        overlap_blocks,
        probe_size_reth_wei=probe,
        inventory_reth_wei=inventory,
        stress_base_fees=stress_base_fees,
        min_net_profit_wei=min_profit,
        max_bribe_share_bps=max_share_bps,
        include_block_details=False,
    )

    per_source_eval: dict[str, Any] = {}
    if direct_source is not None:
        direct_only_blocks, _ = _combine_sources(
            direct_source,
            None,
            probe_size_reth_wei=probe,
            inventory_reth_wei=inventory,
            inventory_refill_cost_bps=refill_bps,
        )
        per_source_eval["direct_shadow"] = _evaluate_block_set(
            direct_only_blocks,
            probe_size_reth_wei=probe,
            inventory_reth_wei=inventory,
            stress_base_fees=stress_base_fees,
            min_net_profit_wei=min_profit,
            max_bribe_share_bps=max_share_bps,
            include_block_details=False,
        )
    if wsteth_source is not None:
        wsteth_only_blocks, _ = _combine_sources(
            None,
            wsteth_source,
            probe_size_reth_wei=probe,
            inventory_reth_wei=inventory,
            inventory_refill_cost_bps=refill_bps,
        )
        per_source_eval["wsteth_shadow"] = _evaluate_block_set(
            wsteth_only_blocks,
            probe_size_reth_wei=probe,
            inventory_reth_wei=inventory,
            stress_base_fees=stress_base_fees,
            min_net_profit_wei=min_profit,
            max_bribe_share_bps=max_share_bps,
            include_block_details=False,
        )

    def _source_meta(src: ParsedShadowSource | None) -> dict[str, Any] | None:
        if src is None:
            return None
        return {
            "path": src.path,
            "schema": src.schema,
            "file_sha256": src.file_sha256,
            "report_sha256": src.report_sha256,
            "blocks_count": len(src.blocks_by_number),
        }

    report_fields: dict[str, Any] = {
        "schema": ANALYSIS_REPORT_SCHEMA,
        "chain_id": CHAIN_ID,
        "requests_used": 0,
        "config": {
            "probe_size_reth_wei": probe,
            "inventory_reth_wei": inventory,
            "inventory_refill_cost_bps": refill_bps,
            "light_inventory_enabled": inventory >= probe,
            "min_net_profit_wei": min_profit,
            "max_bribe_share_bps": max_share_bps,
            "stress_base_fees": [
                {"base_fee_gwei": label, "base_fee_wei": wei} for label, wei in stress_base_fees
            ],
            "gas_defaults": {
                "light_inventory": DEFAULT_LIGHT_INVENTORY_GAS,
                "direct_ekubo": DEFAULT_DIRECT_EKUBO_GAS,
                "direct_univ4": DEFAULT_DIRECT_UNIV4_GAS,
                "direct_split": DEFAULT_DIRECT_SPLIT_GAS,
                "wsteth_two_hop": DEFAULT_WSTETH_TWO_HOP_GAS,
                "competitor_wsteth_median": DEFAULT_COMPETITOR_WSTETH_MEDIAN_GAS,
            },
        },
        "sources": {
            "direct_shadow": _source_meta(direct_source),
            "wsteth_shadow": _source_meta(wsteth_source),
        },
        "overlap_blocks_count": len(overlap_blocks),
        "overlap_block_numbers": [blk.block_number for blk in overlap_blocks],
        "summary": {
            "blocks_evaluated": unified_eval["blocks_evaluated"],
            "eligible_blocks": unified_eval["eligible_blocks"],
            "route_win_counts": unified_eval["route_win_counts"],
            "median_max_bid_capacity_wei": unified_eval["median_max_bid_capacity_wei"],
            "max_bid_capacity_wei_stats": unified_eval["max_bid_capacity_wei_stats"],
            "median_policy_max_bribe_wei": unified_eval["median_policy_max_bribe_wei"],
            "policy_max_bribe_wei_stats": unified_eval["policy_max_bribe_wei_stats"],
        },
        "base_fee_regime_sweep": unified_eval["base_fee_regime_sweep"],
        "family_crossovers": unified_eval["family_crossovers"],
        "anti_self_bid_ledger": unified_eval["anti_self_bid_ledger"],
        "aligned_overlap_summary": aligned_overlap_eval,
        "per_source_summaries": per_source_eval,
        "observed_blocks": unified_eval["observed_blocks"],
        **_authority_flags(),
    }
    return seal_analysis_report(report_fields)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _pos_int_arg(text: str) -> int:
    if _POS_INT_RE.fullmatch(text) is None:
        raise argparse.ArgumentTypeError(f"expected positive base-10 integer, got {text!r}")
    return int(text, 10)


def _nonneg_int_arg(text: str) -> int:
    if _NONNEG_INT_RE.fullmatch(text) is None:
        raise argparse.ArgumentTypeError(f"expected non-negative base-10 integer, got {text!r}")
    return int(text, 10)


def _bps_int_arg(text: str) -> int:
    value = _nonneg_int_arg(text)
    if value > BPS_DENOM:
        raise argparse.ArgumentTypeError(f"expected bps in 0..{BPS_DENOM}, got {value}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Offline read-only cross-venue rETH burn route arbiter analyzer "
            "(pure integer, zero RPC, zero execution authority)."
        )
    )
    parser.add_argument(
        "--direct-shadow",
        type=Path,
        default=None,
        help="Path to retained direct shadow_report.json (oasis.reth-burn-live-shadow.v1).",
    )
    parser.add_argument(
        "--wsteth-shadow",
        type=Path,
        default=None,
        help=(
            "Path to retained wstETH two-hop shadow_report.json "
            "(oasis.reth-wsteth-forward-shadow.v1)."
        ),
    )
    parser.add_argument(
        "--probe-size-reth-wei",
        type=_pos_int_arg,
        default=DEFAULT_PROBE_SIZE_RETH_WEI,
        help=f"Burn probe size in rETH wei (default: {DEFAULT_PROBE_SIZE_RETH_WEI}).",
    )
    parser.add_argument(
        "--inventory-reth-wei",
        type=_nonneg_int_arg,
        default=DEFAULT_INVENTORY_RETH_WEI,
        help=(
            "Available pre-positioned rETH inventory in wei (default: 0; when >= probe size, "
            "also simulates light_inventory)."
        ),
    )
    parser.add_argument(
        "--inventory-refill-cost-bps",
        type=_bps_int_arg,
        default=DEFAULT_INVENTORY_REFILL_COST_BPS,
        help=(
            "Refill/rebalance/hedge cost in bps for simulated light_inventory "
            f"(default: {DEFAULT_INVENTORY_REFILL_COST_BPS})."
        ),
    )
    parser.add_argument(
        "--stress-base-fees-gwei",
        type=str,
        default=DEFAULT_STRESS_BASE_FEES_GWEI,
        help=(
            "Comma-separated base fees in Gwei parsed via exact Decimal/Fraction into wei "
            f"(default: {DEFAULT_STRESS_BASE_FEES_GWEI!r})."
        ),
    )
    parser.add_argument(
        "--min-net-profit-wei",
        type=_nonneg_int_arg,
        default=DEFAULT_MIN_NET_PROFIT_WEI,
        help=f"Minimum net profit floor in wei (default: {DEFAULT_MIN_NET_PROFIT_WEI}).",
    )
    parser.add_argument(
        "--max-bribe-share-bps",
        type=_bps_int_arg,
        default=DEFAULT_MAX_BRIBE_SHARE_BPS,
        help=f"Maximum bribe policy share in bps (default: {DEFAULT_MAX_BRIBE_SHARE_BPS}).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Destination path for the new canonical JSON analysis report (must not exist).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.direct_shadow is None and args.wsteth_shadow is None:
        parser.error("at least one of --direct-shadow or --wsteth-shadow is required")

    report = analyze_shadow_reports(
        direct_shadow_path=args.direct_shadow,
        wsteth_shadow_path=args.wsteth_shadow,
        probe_size_reth_wei=args.probe_size_reth_wei,
        inventory_reth_wei=args.inventory_reth_wei,
        inventory_refill_cost_bps=args.inventory_refill_cost_bps,
        stress_base_fees_gwei=args.stress_base_fees_gwei,
        min_net_profit_wei=args.min_net_profit_wei,
        max_bribe_share_bps=args.max_bribe_share_bps,
    )
    write_exclusive_canonical_json(args.out, report)
    print(
        json.dumps(
            {
                "schema": report["schema"],
                "out": str(args.out),
                "blocks_evaluated": report["summary"]["blocks_evaluated"],
                "overlap_blocks_count": report["overlap_blocks_count"],
                "route_win_counts": report["summary"]["route_win_counts"],
                "self_bid_collisions_admitted": report["anti_self_bid_ledger"][
                    "self_bid_collisions_admitted"
                ],
                "requests_used": report["requests_used"],
                "report_sha256": report["report_sha256"],
                **_authority_flags(),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
