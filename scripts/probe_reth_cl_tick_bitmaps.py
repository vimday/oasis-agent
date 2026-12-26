#!/usr/bin/env python3
"""Bounded, read-only Ethereum Mainnet CL ``tickBitmap`` exact initialized-tick depth verifier.

Replaces blind consecutive ``+-K`` adjacent-tick probes with exact Uniswap v3/v4 ``tickBitmap``
discovery on ONE pinned mainnet block using exactly 4 free JSON-RPC requests:

1. ``eth_getBlockByNumber`` pins ``block_number``, ``block_hash``, ``parent_hash``, base fee.
2. Pass 1 ``Multicall3.aggregate3``: rETH exchange rate + 5 direct rETH pool states (2 UniV3,
   2 UniV4 StateView, 1 Ekubo Core) + ``getChainId()`` + ``getLastBlockHash()`` binding.
3. Pass 2 ``Multicall3.aggregate3``: ``words_per_venue`` contiguous ``tickBitmap`` words for
   every usable UniV3/UniV4 venue in the buy-rETH direction (``256 * words`` tick spacings each).
4. Pass 3 ``Multicall3.aggregate3``: ONLY the discovered initialized ticks (``ticks(int24)`` /
   ``StateView.getTickLiquidity``) + ``ekubo_steps`` adjacent Ekubo slots in one ``sload()``.

Passes 2 and 3 are prefixed with ``getBlockNumber()`` + ``getLastBlockHash()`` guards that must
match the pinned header, so all four reads provably observe the same block.

Then compares on the exact same block: (A) single-active-tick split ladder, (B) bitmap-discovered
exact multi-tick split ladder, and optionally (C) compiled Rust single-FFI batched
``FastpathBridge.optimize_cl_split_ladder`` + ``FastpathBridge.scan_tick_bitmaps`` 0-wei / 0-tick
parity with integer latency.

Hard safety invariants:
- Observation only: zero keys, zero signing, zero broadcasts, never reads ``.env``.
- Every request is reserved BEFORE I/O on a fresh original SQLite ``RpcBudget`` ledger; the
  first HTTP non-200, 429, JSON-RPC error, transport failure, or malformed payload stops the run
  one-shot and writes a partial report with ``fault`` set (no retries).
- Raw request/response bytes are retained under the evidence directory with SHA-256 digests.
- Output carries ``schema: "oasis.reth-cl-tick-bitmap-probe.v1"``, deterministic
  ``report_sha256``, ``shadow_only: true``, ``execution_eligible: false``,
  ``release_permitted: false``.
"""

import argparse
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Protocol, runtime_checkable

import httpx
from eth_hash.auto import keccak

from oasis_agent.fastpath.bridge import (
    FastpathBridge,
    FastpathCallError,
    FastpathUnavailableError,
)
from oasis_agent.fastpath.cl_depth_quote import (
    DEFAULT_VENUE_ORIENTATIONS,
    parse_optional_univ4_protocol_fee,
    resolve_univ4_pool_swap_fee_pips,
)
from oasis_agent.fastpath.cl_multitick_router import (
    MultiVenueSplitPlan,
    TickLiquidityDelta,
    build_multivenue_split_ladder,
)
from oasis_agent.fastpath.cl_tick_bitmap import (
    DEFAULT_EKUBO_STEPS,
    DEFAULT_MAX_TICKS_PER_VENUE,
    DEFAULT_WORDS_PER_VENUE,
    MAX_EKUBO_STEPS,
    MAX_MAX_TICKS_PER_VENUE,
    MAX_WORDS_PER_VENUE,
    MIN_EKUBO_STEPS,
    MIN_MAX_TICKS_PER_VENUE,
    MIN_WORDS_PER_VENUE,
    TickBitmapPlan,
    VenueBitmapDiscovery,
    build_bitmap_word_plan,
    build_exact_tick_liquidity_plan,
    decode_exact_tick_liquidity_with_profiles,
    extract_initialized_ticks_from_bitmaps,
    extract_tick_bitmap_discovery,
    tick_deltas_to_json,
)
from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_VENUE
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts.run_reth_burn_live_shadow import (
    CHAIN_ID,
    DEFAULT_RPC_URL,
    LEDGER_NAME,
    MULTICALL3,
    SEL_GET_BLOCK_NUMBER,
    SOURCE_ALIAS,
    HttpPost,
    MalformedResponse,
    ShadowMonitorFault,
    _pool_json,
    _ShadowRpc,
    build_block_subcalls,
    decode_aggregate3_raw,
    decode_block_header,
    encode_aggregate3,
    make_http_post,
    parse_decimal_units,
    parse_multicall_state,
    validate_rpc_url,
)

REPORT_SCHEMA: Final[str] = "oasis.reth-cl-tick-bitmap-probe.v1"
REQUIRED_REQUESTS: Final[int] = 4
DEFAULT_MAX_REQUESTS: Final[int] = 10
DEFAULT_MIN_INTERVAL_MS: Final[int] = 200
DEFAULT_SPLIT_EXTRA_LEG_GAS: Final[int] = 48_500
DEFAULT_PROBE_SIZES: Final[str] = "0.1,1,2,5,10,20,50"
BLIND_ADJACENT_TICK_STEPS: Final[int] = 3
BPS: Final[int] = 10_000
MAX_RUST_LADDER_BATCH_SIZE: Final[int] = 32
RUST_LADDER_MODE_BATCHED: Final[str] = "batched_single_ffi"
RUST_LADDER_MODE_PER_SIZE: Final[str] = "per_size_ffi"

SEL_GET_CHAIN_ID: Final[bytes] = keccak(b"getChainId()")[:4]
SEL_GET_LAST_BLOCK_HASH: Final[bytes] = keccak(b"getLastBlockHash()")[:4]

# Fields accepted by the Rust ``ClDepthPoolInput`` (serde ``deny_unknown_fields``-safe subset).
RUST_POOL_KEYS: Final[tuple[str, ...]] = (
    "venue",
    "usable",
    "orientation",
    "tick",
    "tick_spacing",
    "liquidity",
    "sqrt_price_x96",
    "fee_pips",
    "fixed_sqrt_ratio_x128",
    "sqrt_ratio_raw",
    "fee_u64",
    "pool_id",
)
_PLAN_WEI_KEYS: Final[tuple[str, ...]] = (
    "total_reth_out_wei",
    "total_eth_in_wei",
    "total_extra_gas_wei",
    "total_all_in_cost_wei",
    "effective_cost_wad",
    "best_single_all_in_cost_wei",
    "savings_vs_best_single_wei",
)
_LEG_WEI_KEYS: Final[tuple[str, ...]] = (
    "reth_out_wei",
    "eth_in_wei",
    "effective_cost_wad",
    "marginal_gas_wei",
)


class ClSplitKernel(Protocol):
    """Subset of :class:`FastpathBridge` used for the optional Rust parity check."""

    def optimize_cl_split(self, request: Mapping[str, Any]) -> dict[str, Any]: ...


@runtime_checkable
class _BatchedClSplitKernel(Protocol):
    """Optional single-FFI batched ladder optimizer on :class:`FastpathBridge`."""

    def optimize_cl_split_ladder(self, request: Mapping[str, Any]) -> dict[str, Any]: ...


@runtime_checkable
class _BitmapScanKernel(Protocol):
    """Optional compiled tickBitmap scanner on :class:`FastpathBridge`."""

    def scan_tick_bitmaps(self, request: Mapping[str, Any]) -> dict[str, Any]: ...


def _supports_batched_ladder(kernel: ClSplitKernel) -> bool:
    if not isinstance(kernel, _BatchedClSplitKernel):
        return False
    return not (
        isinstance(kernel, FastpathBridge)
        and getattr(kernel, "_optimize_cl_split_ladder_fn", None) is None
    )


def _supports_bitmap_scan(kernel: ClSplitKernel) -> bool:
    if not isinstance(kernel, _BitmapScanKernel):
        return False
    return not (
        isinstance(kernel, FastpathBridge)
        and getattr(kernel, "_scan_tick_bitmaps_fn", None) is None
    )


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


def _noop_sleep(_: float) -> None:
    return None


def parse_probe_sizes(text: str) -> tuple[int, ...]:
    """Parse a comma-separated list of decimal rETH sizes into strictly positive wei ints."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("--probe-sizes must be a non-empty comma-separated list")
    sizes = tuple(
        parse_decimal_units(part, 18, "--probe-sizes") for part in text.split(",") if part.strip()
    )
    if not sizes or any(size <= 0 for size in sizes):
        raise ValueError("--probe-sizes entries must be positive")
    if len(set(sizes)) != len(sizes):
        raise ValueError("--probe-sizes entries must be unique")
    return sizes


def parse_block_tag(text: str | int) -> str:
    """Return ``"latest"`` or a canonical hex quantity for a non-negative block number."""
    if text == "latest":
        return "latest"
    if type(text) is int:
        number = text
    elif isinstance(text, str) and text.isdigit() and text.isascii():
        number = int(text)
    else:
        raise ValueError("--block must be 'latest' or a non-negative decimal block number")
    if number < 0:
        raise ValueError("--block must be non-negative")
    return hex(number)


def _guard_subcalls() -> list[tuple[str, bool, bytes]]:
    return [
        (MULTICALL3, False, SEL_GET_BLOCK_NUMBER),
        (MULTICALL3, False, SEL_GET_LAST_BLOCK_HASH),
    ]


def _word(data: bytes, label: str) -> int:
    if len(data) != 32:
        raise MalformedResponse(f"{label} must return exactly one 32-byte word")
    return int.from_bytes(data, "big")


def _verify_guards(
    stage: str,
    results: Sequence[tuple[bool, bytes]],
    *,
    block_number: int,
    parent_hash: str,
) -> None:
    (ok_number, raw_number), (ok_hash, raw_hash) = results[0], results[1]
    if not ok_number or not ok_hash:
        raise ShadowMonitorFault(stage, "SubcallFailed", "block binding guard subcall failed")
    reported = _word(raw_number, "getBlockNumber")
    if reported != block_number:
        raise ShadowMonitorFault(
            stage, "BlockNumberMismatch", f"eth_call at {block_number} reported {reported}"
        )
    last_hash = f"0x{_word(raw_hash, 'getLastBlockHash'):064x}"
    if last_hash != parent_hash:
        raise ShadowMonitorFault(
            stage, "BlockHashMismatch", "getLastBlockHash() != pinned header parentHash"
        )


def _multicall(
    rpc: _ShadowRpc,
    stage: str,
    subcalls: Sequence[tuple[str, bool, bytes]],
    block_hex: str,
) -> list[tuple[bool, bytes]]:
    raw = rpc.call(
        stage,
        "eth_call",
        [{"to": MULTICALL3, "data": encode_aggregate3(subcalls)}, block_hex],
    )
    try:
        return decode_aggregate3_raw(raw, len(subcalls))
    except MalformedResponse as exc:
        raise ShadowMonitorFault(stage, "MalformedResponse", str(exc)) from exc


def _rust_pool(pool: Mapping[str, Any]) -> dict[str, Any]:
    projected = {key: pool[key] for key in RUST_POOL_KEYS if key in pool and pool[key] is not None}
    if projected.get("usable") is not True:
        return projected
    venue = projected.get("venue")
    if not isinstance(venue, str) or not venue:
        return projected
    is_ekubo = (
        "fixed_sqrt_ratio_x128" in projected
        or "fee_u64" in projected
        or "sqrt_ratio_raw" in projected
        or venue.startswith("ekubo")
    )
    raw_protocol = pool.get("protocol")
    if raw_protocol is not None:
        if not isinstance(raw_protocol, str) or raw_protocol not in ("ekubo", "univ4", "univ3"):
            raise ValueError(f"invalid protocol {raw_protocol!r} for venue {venue!r}")
        protocol = raw_protocol
    elif is_ekubo:
        protocol = "ekubo"
    elif venue.startswith("univ3"):
        protocol = "univ3"
    else:
        protocol = "univ4"
    protocol_fee = parse_optional_univ4_protocol_fee(
        pool.get("protocol_fee"), f"{venue}.protocol_fee"
    )
    if protocol_fee == 0:
        return projected
    if protocol != "univ4":
        raise ValueError(f"{venue}.protocol_fee is only supported for univ4 pools")
    lp_fee = projected.get("fee_pips")
    if type(lp_fee) is not int:
        return projected
    raw_orientation = projected.get("orientation", DEFAULT_VENUE_ORIENTATIONS.get(venue))
    if not isinstance(raw_orientation, str) or raw_orientation not in ("eth_reth", "reth_weth"):
        raise ValueError(f"invalid orientation {raw_orientation!r} for venue {venue!r}")
    projected["fee_pips"] = resolve_univ4_pool_swap_fee_pips(
        venue=venue,
        protocol=protocol,
        orientation=raw_orientation,
        lp_fee_pips=lp_fee,
        protocol_fee=protocol_fee,
    )
    return projected


def _as_int(value: object) -> int | None:
    if value is None:
        return None
    if type(value) is int:
        return value
    if isinstance(value, str) and value.lstrip("-").isdigit():
        return int(value)
    raise ValueError(f"expected integer-like value, got {type(value).__name__}")


def compare_rust_ladder(
    rust_ladder: Sequence[Mapping[str, Any]],
    py_ladder: Sequence[MultiVenueSplitPlan],
) -> tuple[list[str], int]:
    """Return ``(mismatches, max_abs_diff_wei)`` between Rust and Python split ladders."""
    mismatches: list[str] = []
    max_diff = 0
    if len(rust_ladder) != len(py_ladder):
        return [f"ladder length {len(rust_ladder)} != {len(py_ladder)}"], 0
    for idx, (rust_plan, py_plan) in enumerate(zip(rust_ladder, py_ladder, strict=True)):
        py_dict = py_plan.to_dict()
        for key in _PLAN_WEI_KEYS:
            r_val, p_val = _as_int(rust_plan.get(key)), _as_int(py_dict.get(key))
            if r_val != p_val:
                mismatches.append(f"ladder[{idx}].{key}")
                if r_val is not None and p_val is not None:
                    max_diff = max(max_diff, abs(r_val - p_val))
        mismatches.extend(
            f"ladder[{idx}].{key}"
            for key in ("spread_bps", "best_single_venue", "is_split", "feasible")
            if rust_plan.get(key) != py_dict.get(key)
        )
        if list(rust_plan.get("reasons", [])) != py_dict["reasons"]:
            mismatches.append(f"ladder[{idx}].reasons")
        rust_legs = rust_plan.get("legs", [])
        if len(rust_legs) != len(py_plan.legs):
            mismatches.append(f"ladder[{idx}].legs.length")
            continue
        for leg_idx, (r_leg, p_leg) in enumerate(zip(rust_legs, py_dict["legs"], strict=True)):
            mismatches.extend(
                f"ladder[{idx}].legs[{leg_idx}].{key}"
                for key in ("venue", "protocol", "ticks_crossed")
                if r_leg.get(key) != p_leg.get(key)
            )
            for key in _LEG_WEI_KEYS:
                r_val, p_val = _as_int(r_leg.get(key)), _as_int(p_leg.get(key))
                if r_val != p_val:
                    mismatches.append(f"ladder[{idx}].legs[{leg_idx}].{key}")
                    if r_val is not None and p_val is not None:
                        max_diff = max(max_diff, abs(r_val - p_val))
    return mismatches, max_diff


def build_ladder_comparison(
    sizes: Sequence[int],
    baseline: Sequence[MultiVenueSplitPlan],
    bitmap: Sequence[MultiVenueSplitPlan],
) -> list[dict[str, Any]]:
    """Side-by-side single-tick vs bitmap multi-tick split ladder rows (integer-only)."""
    rows: list[dict[str, Any]] = []
    for size, base_plan, bm_plan in zip(sizes, baseline, bitmap, strict=True):
        base_cost = base_plan.total_all_in_cost_wei
        bm_cost = bm_plan.total_all_in_cost_wei
        delta: int | None = None
        improvement_bps: int | None = None
        if base_cost is not None and bm_cost is not None:
            delta = base_cost - bm_cost
            improvement_bps = (delta * BPS) // base_cost
        rows.append(
            {
                "reth_out_wei": str(size),
                "single_tick": base_plan.to_dict(),
                "bitmap_multitick": bm_plan.to_dict(),
                "all_in_cost_saving_wei": None if delta is None else str(delta),
                "all_in_cost_saving_bps": improvement_bps,
                "feasibility_rescued": (not base_plan.feasible) and bm_plan.feasible,
                "max_ticks_crossed": max((leg.ticks_crossed for leg in bm_plan.legs), default=0),
            }
        )
    return rows


def build_rust_tick_bitmap_request(
    bitmap_plan: TickBitmapPlan,
    discovery: Mapping[str, VenueBitmapDiscovery],
    *,
    max_ticks_per_venue: int,
) -> dict[str, Any]:
    """Build a strict-int request for compiled Rust ``FastpathBridge.scan_tick_bitmaps``."""
    venues_req: list[dict[str, Any]] = []
    for spec in bitmap_plan.venue_specs:
        disc = discovery.get(spec.venue)
        if disc is None or disc.status == "invalid_bitmap_tick":
            continue
        words = [
            {"word_pos": word_pos, "word": word_val}
            for word_pos, word_val in zip(spec.word_positions, disc.bitmap_words, strict=False)
        ]
        venues_req.append(
            {
                "venue": spec.venue,
                "orientation": spec.orientation,
                "tick": spec.active_tick,
                "tick_spacing": spec.tick_spacing,
                "words": words,
            }
        )
    return {
        "max_ticks_per_venue": max_ticks_per_venue,
        "venues": venues_req,
    }


def compare_rust_tick_bitmaps(
    rust_results: Sequence[Mapping[str, Any]],
    py_ticks_by_venue: Mapping[str, tuple[int, ...]],
    discovery: Mapping[str, VenueBitmapDiscovery],
) -> list[str]:
    """Return mismatch identifiers between Rust ``scan_tick_bitmaps`` and Python discovery."""
    mismatches: list[str] = []
    rust_by_venue: dict[str, Mapping[str, Any]] = {}
    for idx, entry in enumerate(rust_results):
        if not isinstance(entry, Mapping):
            mismatches.append(f"results[{idx}].not_mapping")
            continue
        venue = entry.get("venue")
        if not isinstance(venue, str) or not venue:
            mismatches.append(f"results[{idx}].venue")
            continue
        if venue in rust_by_venue:
            mismatches.append(f"{venue}.duplicate")
            continue
        rust_by_venue[venue] = entry

    expected_venues = set(py_ticks_by_venue)
    mismatches.extend(
        f"{venue}.missing_in_rust" for venue in sorted(expected_venues - set(rust_by_venue))
    )
    mismatches.extend(
        f"{venue}.unexpected_in_rust" for venue in sorted(set(rust_by_venue) - expected_venues)
    )

    for venue in sorted(expected_venues & set(rust_by_venue)):
        r_item = rust_by_venue[venue]
        if r_item.get("execution_eligible") is not False or (
            r_item.get("release_permitted") is not False
        ):
            mismatches.append(f"{venue}.safety_flags")
        raw_ticks = r_item.get("initialized_ticks")
        if (
            not isinstance(raw_ticks, list)
            or any(type(t) is not int for t in raw_ticks)
            or tuple(raw_ticks) != py_ticks_by_venue[venue]
        ):
            mismatches.append(f"{venue}.initialized_ticks")
        disc = discovery.get(venue)
        if disc is not None:
            if (
                r_item.get("total_initialized_ticks_in_window")
                != disc.total_initialized_ticks_in_window
            ):
                mismatches.append(f"{venue}.total_initialized_ticks_in_window")
            if r_item.get("window_start_tick") != disc.window_start_tick:
                mismatches.append(f"{venue}.window_start_tick")
            if r_item.get("window_end_tick") != disc.window_end_tick:
                mismatches.append(f"{venue}.window_end_tick")
            if r_item.get("words_scanned") != disc.words_decoded:
                mismatches.append(f"{venue}.words_scanned")
    return mismatches


def _run_rust_bitmap_parity(
    kernel: ClSplitKernel,
    bitmap_plan: TickBitmapPlan,
    pass2_bitmap_results: Sequence[tuple[bool, bytes]],
    discovery: Mapping[str, VenueBitmapDiscovery],
    *,
    max_ticks_per_venue: int,
    perf_counter_ns: Callable[[], int],
) -> dict[str, Any]:
    if not _supports_bitmap_scan(kernel) or not isinstance(kernel, _BitmapScanKernel):
        return {
            "rust_bitmap_status": "unsupported",
            "rust_bitmap_parity_ok": None,
            "rust_bitmap_mismatches": 0,
            "rust_bitmap_mismatch_details": [],
            "rust_bitmap_scan_ns": None,
        }
    py_ticks_by_venue = extract_initialized_ticks_from_bitmaps(
        bitmap_plan, pass2_bitmap_results, max_ticks_per_venue=max_ticks_per_venue
    )
    bm_request = build_rust_tick_bitmap_request(
        bitmap_plan, discovery, max_ticks_per_venue=max_ticks_per_venue
    )
    started = perf_counter_ns()
    try:
        response = kernel.scan_tick_bitmaps(bm_request)
    except (FastpathCallError, FastpathUnavailableError, TypeError, ValueError) as exc:
        scan_ns = max(1, perf_counter_ns() - started)
        return {
            "rust_bitmap_status": "kernel_error",
            "rust_bitmap_error_type": type(exc).__name__,
            "rust_bitmap_parity_ok": False,
            "rust_bitmap_mismatches": 1,
            "rust_bitmap_mismatch_details": [f"kernel_error:{type(exc).__name__}"],
            "rust_bitmap_scan_ns": scan_ns,
        }
    scan_ns = max(1, perf_counter_ns() - started)
    if (
        not isinstance(response, Mapping)
        or response.get("execution_eligible") is not False
        or response.get("release_permitted") is not False
        or not isinstance(response.get("results"), list)
    ):
        return {
            "rust_bitmap_status": "malformed_response",
            "rust_bitmap_parity_ok": False,
            "rust_bitmap_mismatches": 1,
            "rust_bitmap_mismatch_details": ["malformed_response"],
            "rust_bitmap_scan_ns": scan_ns,
        }
    bm_mismatches = compare_rust_tick_bitmaps(response["results"], py_ticks_by_venue, discovery)
    return {
        "rust_bitmap_status": "ok",
        "rust_bitmap_parity_ok": not bm_mismatches,
        "rust_bitmap_mismatches": len(bm_mismatches),
        "rust_bitmap_mismatch_details": bm_mismatches,
        "rust_bitmap_scan_ns": scan_ns,
    }


def _run_rust_parity(
    kernel: ClSplitKernel,
    request: Mapping[str, Any],
    py_ladder: Sequence[MultiVenueSplitPlan],
    py_ns: int,
    perf_counter_ns: Callable[[], int],
) -> dict[str, Any]:
    use_batched = _supports_batched_ladder(kernel) and isinstance(kernel, _BatchedClSplitKernel)
    ladder_mode = RUST_LADDER_MODE_BATCHED if use_batched else RUST_LADDER_MODE_PER_SIZE
    sizes = list(request["probe_sizes_reth_wei"])
    started = perf_counter_ns()
    try:
        ladder: list[Any] = []
        for offset in range(0, len(sizes), MAX_RUST_LADDER_BATCH_SIZE):
            chunk = sizes[offset : offset + MAX_RUST_LADDER_BATCH_SIZE]
            chunk_req = (
                request if len(chunk) == len(sizes) else {**request, "probe_sizes_reth_wei": chunk}
            )
            if use_batched:
                if not isinstance(kernel, _BatchedClSplitKernel):
                    raise ValueError("batched split kernel missing")
                response = kernel.optimize_cl_split_ladder(chunk_req)
            else:
                response = kernel.optimize_cl_split(chunk_req)
            chunk_ladder = response.get("ladder") if isinstance(response, Mapping) else None
            if not isinstance(chunk_ladder, list):
                return {
                    "status": "malformed_response",
                    "rust_ladder_mode": ladder_mode,
                    "parity_ok": False,
                }
            ladder.extend(chunk_ladder)
    except (FastpathCallError, FastpathUnavailableError, TypeError, ValueError) as exc:
        return {
            "status": "kernel_error",
            "rust_ladder_mode": ladder_mode,
            "error_type": type(exc).__name__,
            "parity_ok": False,
        }
    rust_ns = max(1, perf_counter_ns() - started)
    try:
        mismatches, max_diff = compare_rust_ladder(ladder, py_ladder)
    except (TypeError, ValueError, AttributeError) as exc:
        return {
            "status": "malformed_response",
            "rust_ladder_mode": ladder_mode,
            "error_type": type(exc).__name__,
            "parity_ok": False,
        }
    return {
        "status": "ok",
        "rust_ladder_mode": ladder_mode,
        "parity_ok": not mismatches,
        "mismatches": mismatches,
        "max_abs_diff_wei": str(max_diff),
        "python_ladder_ns": py_ns,
        "rust_ladder_ns": rust_ns,
        "rust_speedup_bps": (py_ns * BPS) // rust_ns,
    }


def seal_report(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Return a sealed report with forced shadow flags and deterministic ``report_sha256``."""
    report = {key: value for key, value in fields.items() if key != "report_sha256"}
    report["schema"] = REPORT_SCHEMA
    report["shadow_only"] = True
    report["execution_eligible"] = False
    report["release_permitted"] = False
    report["report_sha256"] = sha256_hex(canonical_json(report))
    return report


def _venue_summary(
    discovery: Mapping[str, Any],
    profiles: Mapping[str, Any],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for venue in sorted(set(discovery) | set(profiles)):
        disc = discovery.get(venue)
        prof = profiles.get(venue)
        rows.append(
            {
                "venue": venue,
                "blind_adjacent_tick_spacings": BLIND_ADJACENT_TICK_STEPS,
                "bitmap_tick_spacings_scanned": (
                    None if disc is None else disc["window_tick_spacings_scanned"]
                ),
                "total_initialized_ticks_in_window": (
                    None if disc is None else disc["total_initialized_ticks_in_window"]
                ),
                "exact_ticks_verified": None if prof is None else prof["ticks_verified"],
                "liquidity_cliff_tick": None if prof is None else prof["liquidity_cliff_tick"],
                "single_tick_capacity_reth_wei": (
                    None if prof is None else prof["single_tick_capacity_reth_wei"]
                ),
                "capacity_reth_wei": None if prof is None else prof["capacity_reth_wei"],
                "status": None if prof is None else prof["status"],
            }
        )
    return rows


def run_tick_bitmap_probe(
    out_path: Path,
    *,
    evidence_dir: Path | None = None,
    rpc_url: str = DEFAULT_RPC_URL,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    min_interval_ms: int = DEFAULT_MIN_INTERVAL_MS,
    words_per_venue: int = DEFAULT_WORDS_PER_VENUE,
    max_ticks_per_venue: int = DEFAULT_MAX_TICKS_PER_VENUE,
    ekubo_steps: int = DEFAULT_EKUBO_STEPS,
    split_extra_leg_gas: int = DEFAULT_SPLIT_EXTRA_LEG_GAS,
    probe_sizes_reth_wei: Sequence[int] | None = None,
    use_rust_kernel: bool = False,
    rust_kernel: ClSplitKernel | None = None,
    block: str | int = "latest",
    http_post: HttpPost | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep: Callable[[float], None] | None = None,
    now: Callable[[], datetime] = _utc_now,
    perf_counter_ns: Callable[[], int] = time.perf_counter_ns,
) -> dict[str, Any]:
    """Run the 4-request read-only bitmap discovery verifier and write the sealed report."""
    validate_rpc_url(rpc_url)
    if type(max_requests) is not int or not REQUIRED_REQUESTS <= max_requests <= 1_000:
        raise ValueError(f"max_requests must be an integer in {REQUIRED_REQUESTS}..1000")
    if type(min_interval_ms) is not int or not 0 <= min_interval_ms <= 60_000:
        raise ValueError("min_interval_ms must be an integer in 0..60000")
    for name, value, low, high in (
        ("words_per_venue", words_per_venue, MIN_WORDS_PER_VENUE, MAX_WORDS_PER_VENUE),
        (
            "max_ticks_per_venue",
            max_ticks_per_venue,
            MIN_MAX_TICKS_PER_VENUE,
            MAX_MAX_TICKS_PER_VENUE,
        ),
        ("ekubo_steps", ekubo_steps, MIN_EKUBO_STEPS, MAX_EKUBO_STEPS),
        ("split_extra_leg_gas", split_extra_leg_gas, 0, 10_000_000),
    ):
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{name} must be an integer in {low}..{high}")
    sizes = (
        parse_probe_sizes(DEFAULT_PROBE_SIZES)
        if probe_sizes_reth_wei is None
        else tuple(probe_sizes_reth_wei)
    )
    if not sizes or any(type(size) is not int or size <= 0 for size in sizes):
        raise ValueError("probe_sizes_reth_wei must be non-empty positive integers")
    if not isinstance(use_rust_kernel, bool):
        raise TypeError("use_rust_kernel must be a bool")
    block_tag = parse_block_tag(block)

    if out_path.exists() or out_path.is_symlink():
        raise FileExistsError(f"refusing to overwrite existing report: {out_path}")
    evidence = (
        out_path.parent / f"{out_path.stem}.evidence" if evidence_dir is None else evidence_dir
    )
    if evidence.is_symlink():
        raise ValueError(f"refusing symlink evidence directory: {evidence}")
    if evidence.exists() and (not evidence.is_dir() or any(evidence.iterdir())):
        raise FileExistsError(f"evidence directory must be new or empty: {evidence}")
    (evidence / "rpc").mkdir(parents=True, exist_ok=True)
    ledger_path = evidence / LEDGER_NAME
    policy = BudgetPolicy(SOURCE_ALIAS, max_requests, min_interval_ms)
    with RpcBudget(ledger_path, (policy,)):
        pass

    effective_sleep: Callable[[float], None]
    if sleep is not None:
        effective_sleep = sleep
    elif http_post is not None:
        effective_sleep = _noop_sleep
    else:
        effective_sleep = time.sleep

    started_at = now()
    fields: dict[str, Any] = {
        "chain_id": CHAIN_ID,
        "source": rpc_url,
        "source_alias": SOURCE_ALIAS,
        "multicall3": MULTICALL3,
        "parameters": {
            "block": block_tag,
            "words_per_venue": words_per_venue,
            "max_ticks_per_venue": max_ticks_per_venue,
            "ekubo_steps": ekubo_steps,
            "split_extra_leg_gas": split_extra_leg_gas,
            "probe_sizes_reth_wei": [str(size) for size in sizes],
            "use_rust_kernel": use_rust_kernel,
            "max_requests": max_requests,
        },
        "started_at": started_at.isoformat(),
        "fault": None,
    }

    def _finish(rpc: _ShadowRpc | None) -> dict[str, Any]:
        fields["finished_at"] = now().isoformat()
        fields["rpc"] = {
            "requests_used": 0 if rpc is None else rpc.used(),
            "max_requests": max_requests,
            "rpc_cost_usd": "0",
            "evidence": [] if rpc is None else rpc.evidence,
        }
        report = seal_report(fields)
        tmp = out_path.with_name(out_path.name + ".tmp")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(canonical_json(report))
        tmp.replace(out_path)
        return report

    client: httpx.Client | None = None
    transport = http_post
    if transport is None:
        client = httpx.Client(timeout=httpx.Timeout(20.0), follow_redirects=False)
        transport = make_http_post(client)
    rpc = _ShadowRpc(evidence, rpc_url, policy, transport, clock, effective_sleep)
    try:
        header_raw = rpc.call("header", "eth_getBlockByNumber", [block_tag, False])
        try:
            header = decode_block_header(header_raw)
        except MalformedResponse as exc:
            raise ShadowMonitorFault("header", "MalformedResponse", str(exc)) from exc
        block_number: int = header["block_number"]
        block_hex = hex(block_number)
        fields["block"] = {
            "block_number": block_number,
            "block_hash": header["block_hash"],
            "parent_hash": header["parent_hash"],
            "timestamp": header["timestamp"],
            "base_fee_wei": str(header["base_fee_wei"]),
        }

        # Pass 1: rETH rate + 5 pool states + chain/parent-hash binding.
        state_calls = build_block_subcalls()
        pass1_calls = [
            *state_calls,
            (MULTICALL3, False, SEL_GET_CHAIN_ID),
            (MULTICALL3, False, SEL_GET_LAST_BLOCK_HASH),
        ]
        pass1 = _multicall(rpc, "pass1_state", pass1_calls, block_hex)
        try:
            state = parse_multicall_state(block_number, pass1[: len(state_calls)])
            (ok_chain, raw_chain), (ok_hash, raw_hash) = pass1[len(state_calls) :]
            if not ok_chain or not ok_hash:
                raise ShadowMonitorFault("pass1_state", "SubcallFailed", "binding subcall failed")
            chain_id = _word(raw_chain, "getChainId")
            if chain_id != CHAIN_ID:
                raise ShadowMonitorFault("pass1_state", "ChainIdMismatch", f"chain {chain_id}")
            if f"0x{_word(raw_hash, 'getLastBlockHash'):064x}" != header["parent_hash"]:
                raise ShadowMonitorFault(
                    "pass1_state", "BlockHashMismatch", "getLastBlockHash() != parentHash"
                )
        except ShadowMonitorFault as exc:
            raise ShadowMonitorFault("pass1_state", exc.error_type, exc.detail) from exc
        except (MalformedResponse, ValueError, TypeError) as exc:
            raise ShadowMonitorFault("pass1_state", "MalformedResponse", str(exc)) from exc
        pools: list[dict[str, Any]] = list(state["pools"])
        exchange_rate_wad: int = state["exchange_rate_wad"]
        fields["exchange_rate_wad"] = str(exchange_rate_wad)
        fields["pools"] = [_pool_json(pool) for pool in pools]
        live_pools = {pool["venue"]: pool for pool in pools}

        # Pass 2: tickBitmap words for every usable UniV3/UniV4 venue.
        try:
            bitmap_plan = build_bitmap_word_plan(live_pools, words_per_venue=words_per_venue)
        except (ValueError, TypeError) as exc:
            raise ShadowMonitorFault("pass2_bitmap", "MalformedState", str(exc)) from exc
        pass2 = _multicall(
            rpc, "pass2_bitmap", [*_guard_subcalls(), *bitmap_plan.subcalls], block_hex
        )
        _verify_guards(
            "pass2_bitmap", pass2, block_number=block_number, parent_hash=header["parent_hash"]
        )
        discovery = extract_tick_bitmap_discovery(
            bitmap_plan, pass2[2:], max_ticks_per_venue=max_ticks_per_venue
        )
        fields["bitmap_discovery"] = {v: d.to_dict() for v, d in sorted(discovery.items())}

        # Pass 3: exact discovered ticks + Ekubo adjacent multi-slot sload.
        ekubo_pool = live_pools.get(EKUBO_ETH_RETH_VENUE)
        ekubo_tick = (
            ekubo_pool["tick"]
            if ekubo_pool is not None
            and ekubo_pool.get("usable") is True
            and type(ekubo_pool.get("tick")) is int
            else None
        )
        try:
            exact_plan = build_exact_tick_liquidity_plan(
                {
                    venue: item.initialized_ticks
                    for venue, item in discovery.items()
                    if item.status in ("ok", "bitmap_subcall_failed", "malformed_bitmap_word")
                },
                ekubo_tick=ekubo_tick,
                ekubo_steps=ekubo_steps,
                anchor_ticks_by_venue={v: d.active_tick for v, d in discovery.items()},
            )
        except (ValueError, TypeError) as exc:
            raise ShadowMonitorFault("pass3_ticks", "MalformedState", str(exc)) from exc
        pass3 = _multicall(
            rpc, "pass3_ticks", [*_guard_subcalls(), *exact_plan.subcalls], block_hex
        )
        _verify_guards(
            "pass3_ticks", pass3, block_number=block_number, parent_hash=header["parent_hash"]
        )
        decoded = decode_exact_tick_liquidity_with_profiles(
            exact_plan, pass3[2:], live_pools=live_pools
        )
        deltas: dict[str, tuple[TickLiquidityDelta, ...]] = decoded.tick_deltas_by_venue
        fields["depth_profiles"] = {
            v: p.to_dict() for v, p in sorted(decoded.depth_profiles.items())
        }
        fields["tick_deltas_by_venue"] = tick_deltas_to_json(deltas)
        fields["venue_summary"] = _venue_summary(
            fields["bitmap_discovery"], fields["depth_profiles"]
        )
        fields["subcall_counts"] = {
            "pass1_state": len(pass1_calls),
            "pass2_bitmap": len(bitmap_plan.subcalls) + 2,
            "pass3_ticks": len(exact_plan.subcalls) + 2,
        }

        # (A) single-tick baseline vs (B) bitmap multi-tick ladder on the same block.
        usable = [pool for pool in pools if pool.get("usable") is True]
        base_fee: int = header["base_fee_wei"]
        baseline = build_multivenue_split_ladder(
            usable,
            exchange_rate_wad,
            base_fee,
            probe_sizes_reth_wei=sizes,
            incremental_leg_gas=split_extra_leg_gas,
            tick_deltas_by_venue=None,
        )
        py_started = perf_counter_ns()
        bitmap_ladder = build_multivenue_split_ladder(
            usable,
            exchange_rate_wad,
            base_fee,
            probe_sizes_reth_wei=sizes,
            incremental_leg_gas=split_extra_leg_gas,
            tick_deltas_by_venue=deltas,
        )
        py_ns = max(1, perf_counter_ns() - py_started)
        fields["ladder_comparison"] = build_ladder_comparison(sizes, baseline, bitmap_ladder)

        # (C) optional Rust parity on the exact same request.
        if use_rust_kernel:
            kernel: ClSplitKernel | None = rust_kernel
            if kernel is None:
                try:
                    kernel = FastpathBridge()
                except FastpathUnavailableError as exc:
                    fields["rust_kernel"] = {
                        "status": "unavailable",
                        "error_type": type(exc).__name__,
                        "parity_ok": False,
                    }
            if kernel is not None:
                request = {
                    "exchange_rate_wad": exchange_rate_wad,
                    "base_fee_wei": base_fee,
                    "pools": [_rust_pool(pool) for pool in usable],
                    "probe_sizes_reth_wei": list(sizes),
                    "incremental_leg_gas": split_extra_leg_gas,
                    "tick_deltas_by_venue": tick_deltas_to_json(deltas),
                }
                ladder_res = _run_rust_parity(
                    kernel, request, bitmap_ladder, py_ns, perf_counter_ns
                )
                bitmap_res = _run_rust_bitmap_parity(
                    kernel,
                    bitmap_plan,
                    pass2[2:],
                    discovery,
                    max_ticks_per_venue=max_ticks_per_venue,
                    perf_counter_ns=perf_counter_ns,
                )
                combined_rust = {**ladder_res, **bitmap_res}
                if bitmap_res["rust_bitmap_parity_ok"] is False:
                    combined_rust["parity_ok"] = False
                fields["rust_kernel"] = combined_rust
        else:
            fields["rust_kernel"] = {"status": "not_requested"}
    except ShadowMonitorFault as exc:
        fields["fault"] = exc.as_dict()
    finally:
        if client is not None:
            client.close()
    return _finish(rpc)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0] if __doc__ else None)
    parser.add_argument("--rpc-url", default=DEFAULT_RPC_URL)
    parser.add_argument("--max-requests", type=int, default=DEFAULT_MAX_REQUESTS)
    parser.add_argument("--min-interval-ms", type=int, default=DEFAULT_MIN_INTERVAL_MS)
    parser.add_argument("--words-per-venue", type=int, default=DEFAULT_WORDS_PER_VENUE)
    parser.add_argument("--max-ticks-per-venue", type=int, default=DEFAULT_MAX_TICKS_PER_VENUE)
    parser.add_argument("--ekubo-steps", type=int, default=DEFAULT_EKUBO_STEPS)
    parser.add_argument("--split-extra-leg-gas", type=int, default=DEFAULT_SPLIT_EXTRA_LEG_GAS)
    parser.add_argument(
        "--probe-sizes",
        default=DEFAULT_PROBE_SIZES,
        help="comma-separated rETH sizes (decimal, 18 dp max)",
    )
    parser.add_argument("--use-rust-kernel", action="store_true")
    parser.add_argument("--block", default="latest", help="'latest' or a decimal block number")
    parser.add_argument("--out", type=Path, required=True, help="report JSON path (must be new)")
    parser.add_argument(
        "--evidence-dir",
        type=Path,
        default=None,
        help="raw RPC evidence + ledger dir (default: <out stem>.evidence next to --out)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    try:
        report = run_tick_bitmap_probe(
            args.out,
            evidence_dir=args.evidence_dir,
            rpc_url=args.rpc_url,
            max_requests=args.max_requests,
            min_interval_ms=args.min_interval_ms,
            words_per_venue=args.words_per_venue,
            max_ticks_per_venue=args.max_ticks_per_venue,
            ekubo_steps=args.ekubo_steps,
            split_extra_leg_gas=args.split_extra_leg_gas,
            probe_sizes_reth_wei=parse_probe_sizes(args.probe_sizes),
            use_rust_kernel=args.use_rust_kernel,
            block=args.block,
        )
    except (ValueError, TypeError, FileExistsError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    summary = {
        "report": str(args.out),
        "report_sha256": report["report_sha256"],
        "block": report.get("block"),
        "requests_used": report["rpc"]["requests_used"],
        "fault": report["fault"],
        "venue_summary": report.get("venue_summary"),
        "rust_kernel": report.get("rust_kernel"),
    }
    print(canonical_json(summary).decode())
    return 0 if report["fault"] is None else 1


if __name__ == "__main__":
    raise SystemExit(main())
