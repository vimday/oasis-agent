#!/usr/bin/env python3
"""Read-only composable multi-block tri-deep Fluid-Curve rolling depth & regime monitor CLI.

Composes verified ``oasis.reth-tri-deep-fluid-disjoint.v1`` reports into a canonically sealed
``oasis.reth-tri-deep-fluid-disjoint-monitor.v1`` report across TWO composable, observation-only
sources (either alone or combined together):

1. **0-RPC Offline Composition** (``--existing-eval-json``, repeatable, ``1..64`` total samples):
   - Loads each regular non-symlink JSON strictly (rejecting floats, ``NaN``, ``Infinity``, and
     duplicate keys), verifies every report fail-closed via
     ``verify_reth_tri_deep_fluid_disjoint_report``, and rejects duplicate ``report_sha256`` or
     duplicate ``(cl_probe_block_number, cl_probe_block_hash)`` entries BEFORE any network I/O.
2. **USD 0 Live Multi-Block Sampling** (``--live-sample-offsets``, e.g. ``20,0``,
   worst-case ``1 + 14 * K`` free PublicNode RPCs):
   - Validates plain HTTPS ``--rpc-url``, prepares the original SQLite ``RpcBudget`` ledger
     (``--ledger-path``), and enforces worst-case ``1 + 14 * K`` headroom BEFORE any I/O.
   - Queries ``eth_blockNumber`` ONCE (reserved BEFORE I/O on ``--ledger-path``, zero retries),
     then captures each ``head - offset`` block in ascending chronological order using the
     canonical 14-RPC same-block 4-protocol capture primitive
     (``capture_live_same_block_four_snapshots``), saving each sealed per-block JSON and 4-snapshot
     evidence exclusively into ``--evidence-dir`` (``O_CREAT | O_EXCL | O_NOFOLLOW`` + ``os.link``)
     and verifying ``same_block_all_four == True`` and ``max_block_drift == 0`` fail-closed!
   - Zero retries on HTTP 429, non-200 HTTP, JSON-RPC error, transport error, or reorg drift.

Hard safety invariants:
- ZERO private keys, ZERO signing, ZERO broadcasts, ZERO paid RPC (``rpc_cost_usd_micros: 0``),
  NEVER reads ``.env`` (``trust_env=False``).
- 100% pure Python ``int`` accounting (ZERO ``float``, ZERO ``assert``, ZERO true-division).
- Exclusive atomic output writes (``O_CREAT | O_EXCL | O_NOFOLLOW`` staging + ``os.link`` publish;
  refuses symlinks, symlink ancestors, aliasing, and overwrites).
- Self-verifies via ``verify_reth_tri_deep_fluid_monitor_report`` before writing any output.
- Permanently locks ``shadow_only: true``, ``observation_only: true``, ``rpc_cost_usd_micros: 0``,
  ``execution_eligible: false``, ``release_permitted: false``, ``promotion_evaluated: false``,
  and ``counts_toward_direct_5bps_gate: false``.
"""

import argparse
import os
import re
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final

import httpx

# Keep the direct script entry point usable outside the repository working directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.fastpath.reth_curve_venues import (
    DEFAULT_SIZE_LADDER_ETH as CURVE_DEFAULT_SIZE_LADDER_ETH,
)
from oasis_agent.fastpath.reth_curve_venues import (
    validate_size_ladder_eth as validate_curve_size_ladder_eth,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    DEFAULT_BRIBE_SHARE_BPS,
    DEFAULT_EKUBO_0D_GAS,
    DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
    DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    DEFAULT_MIN_NET_PROFIT_WEI,
    DEFAULT_SPLIT_GRID_STEPS,
    DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
    DEFAULT_WSTETH_TWO_HOP_0D_GAS,
    MAX_SPLIT_GRID_STEPS,
    MIN_SPLIT_GRID_STEPS,
    parse_surge_deposits_eth,
)
from oasis_agent.fastpath.reth_fluid_wsteth_probe import (
    DEFAULT_SIZE_LADDER_ETH as FLUID_DEFAULT_SIZE_LADDER_ETH,
)
from oasis_agent.fastpath.reth_fluid_wsteth_probe import (
    validate_size_ladder_eth as validate_fluid_size_ladder_eth,
)
from oasis_agent.fastpath.reth_saturn_unlock_calendar import StrictJsonError, strict_json_loads
from oasis_agent.fastpath.reth_tri_deep_curve_eval import (
    DEFAULT_BASE_FEES_GWEI_STR,
    DEFAULT_CURVE_WSTETH_TX_BASE_GAS,
    DEFAULT_MAX_SAFE_RESERVE_UTILIZATION_BPS,
    DEFAULT_MIN_NET_GAIN_WEI_THRESHOLD,
    DEFAULT_SURGE_DEPOSITS_ETH_STR,
    DEFAULT_TARGET_CURVE_POOL_KEY,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_disjoint import (
    CAPTURE_MODE_LIVE_SAME_BLOCK,
    COMPANION_EIP170_BUDGET_BYTES,
    DEFAULT_FLUID_CURVE_TX3_BASE_GAS,
    DEFAULT_MAX_SAFE_FLUID_CAPACITY_UTILIZATION_BPS,
    DEFAULT_MIN_FLUID_GAIN_OVER_C_WEI,
    EIP170_EXECUTOR_REMAINING_BYTES,
    ESTIMATED_COMPANION_BYTECODE_BYTES,
    ESTIMATED_CURVE_ADAPTER_BYTES,
    ESTIMATED_FLUID_ADAPTER_BYTES,
    MONOLITHIC_SAFE_MARGIN_FLOOR_BYTES,
    evaluate_reth_tri_deep_fluid_disjoint,
    verify_reth_tri_deep_fluid_disjoint_report,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_monitor import (
    BPS_DENOM,
    DEFAULT_COMPANION_MAJORITY_THRESHOLD_BPS,
    DEFAULT_EKUBO_TICK_CAP_CLIFF_THRESHOLD_BPS,
    DEFAULT_MIN_SAMPLES_FOR_RECOMMENDATION,
    DEFAULT_MONOLITHIC_CURVE_MAJORITY_THRESHOLD_BPS,
    HEAD_QUERY_RPCS,
    LIVE_BLOCK_CAPTURE_RPCS,
    MAX_SAMPLES,
    MIN_SAMPLES,
    MONITOR_CAPTURE_MODE_LIVE,
    MONITOR_CAPTURE_MODE_MIXED,
    MONITOR_CAPTURE_MODE_OFFLINE,
    SAMPLE_SOURCE_LIVE,
    SAMPLE_SOURCE_OFFLINE,
    aggregate_reth_tri_deep_fluid_disjoint_reports,
    render_reth_tri_deep_fluid_monitor_markdown,
    verify_reth_tri_deep_fluid_monitor_report,
)
from oasis_agent.fastpath.reth_whale_exit_split import (
    parse_decimal_scaled_int,
    parse_decimal_sweep,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc import reth_public
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts.analyze_reth_tri_deep_fluid_disjoint import (
    LIVE_SAME_BLOCK_WORST_CASE_REQUESTS,
    SOURCE_ALIAS,
    LiveSameBlockCaptureFault,
    capture_live_same_block_four_snapshots,
    redact_rpc_url,
    validate_rpc_url,
)
from scripts.probe_reth_wsteth_pools_snapshot import (
    DEFAULT_EKUBO_STEPS,
    DEFAULT_HTTP_TIMEOUT_S,
    DEFAULT_MAX_TICKS_PER_POOL,
    DEFAULT_MIN_INTERVAL_MS,
    DEFAULT_RPC_URL,
    DEFAULT_WORDS_PER_POOL,
    MAX_EKUBO_STEPS,
    MAX_HTTP_TIMEOUT_S,
    MAX_MAX_REQUESTS,
    MAX_MAX_TICKS_PER_POOL,
    MAX_MIN_INTERVAL_MS,
    MAX_WORDS_PER_POOL,
    MIN_EKUBO_STEPS,
    MIN_HTTP_TIMEOUT_S,
    MIN_MAX_TICKS_PER_POOL,
    MIN_WORDS_PER_POOL,
)

MAX_RESPONSE_BYTES: Final[int] = 16 * 1024 * 1024
MAX_INPUT_FILE_BYTES: Final[int] = 32 * 1024 * 1024
_EXCLUSIVE_STAGE_ATTEMPTS: Final[int] = 16
_MAX_PACE_SPINS: Final[int] = 1_000
_HEX_QTY_RE: Final[re.Pattern[str]] = re.compile(r"^0x(?:0|[1-9a-fA-F][0-9a-fA-F]*)$")

HttpPost = reth_public.HttpPost


class LiveMultiBlockMonitorFault(RuntimeError):
    """Single-shot fail-closed stop condition during live multi-block monitor sampling."""

    def __init__(
        self,
        stage: str,
        error_type: str,
        detail: str,
    ) -> None:
        super().__init__(f"{stage}: {error_type}: {detail}")
        self.stage = stage
        self.error_type = error_type
        self.detail = detail


class _HeadRpcSizeError(ValueError):
    """Raised when ``eth_blockNumber`` response exceeds ``MAX_RESPONSE_BYTES``."""


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


def _sleep_ms(wait_ms: int) -> None:
    if wait_ms <= 0:
        return
    deadline = time.monotonic_ns() + wait_ms * 1_000_000
    while time.monotonic_ns() < deadline:
        remaining_ms = (deadline - time.monotonic_ns()) // 1_000_000
        if remaining_ms >= 1000:
            time.sleep(1)
        elif remaining_ms > 0:
            time.sleep(0)
        else:
            break


def _noop_sleep_ms(_: int) -> None:
    return None


def _nonneg_int_arg(text: str) -> int:
    if not text or not text.isdigit() or not text.isascii():
        raise argparse.ArgumentTypeError(f"expected non-negative base-10 integer, got {text!r}")
    return int(text, 10)


def _pos_int_arg(text: str) -> int:
    value = _nonneg_int_arg(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"expected positive base-10 integer, got {text!r}")
    return value


def _curve_ladder_arg(text: str) -> tuple[int, ...]:
    parts = [chunk.strip() for chunk in text.split(",")]
    if not parts or any(not p for p in parts):
        raise argparse.ArgumentTypeError(
            f"expected comma-separated positive integers, got {text!r}"
        )
    parsed = [_pos_int_arg(part) for part in parts]
    try:
        return validate_curve_size_ladder_eth(parsed)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _fluid_ladder_arg(text: str) -> tuple[int, ...]:
    parts = [chunk.strip() for chunk in text.split(",")]
    if not parts or any(not p for p in parts):
        raise argparse.ArgumentTypeError(
            f"expected comma-separated positive integers, got {text!r}"
        )
    parsed = [_pos_int_arg(part) for part in parts]
    try:
        return validate_fluid_size_ladder_eth(parsed)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def parse_live_sample_offsets(raw: str) -> tuple[int, ...]:
    """Parse distinct non-negative CSV offsets (e.g. ``'20,0'``) sorted descending."""
    if type(raw) is not str or not raw.strip():
        raise ValueError("--live-sample-offsets must be a non-empty comma-separated integer list")
    parts = [chunk.strip() for chunk in raw.split(",")]
    if any(not p for p in parts):
        raise ValueError(f"--live-sample-offsets contains an empty entry: {raw!r}")
    offsets: list[int] = []
    seen: set[int] = set()
    for part in parts:
        if not part.isdigit() or not part.isascii():
            raise ValueError(
                f"--live-sample-offsets entries must be non-negative base-10 integers, got {part!r}"
            )
        val = int(part, 10)
        if val in seen:
            raise ValueError(f"duplicate offset ({val}) in --live-sample-offsets")
        seen.add(val)
        offsets.append(val)
    if len(offsets) > MAX_SAMPLES:
        raise ValueError(
            f"--live-sample-offsets length ({len(offsets)}) exceeds maximum ({MAX_SAMPLES})"
        )
    return tuple(sorted(offsets, reverse=True))


# ---------------------------------------------------------------------------
# Symlink-safe exclusive atomic I/O helpers
# ---------------------------------------------------------------------------


def _is_macos_system_alias(part: Path) -> bool:
    return (
        sys.platform == "darwin"
        and part.parent == Path("/")
        and part.name in {"var", "tmp"}
        and part.resolve() == Path("/private").joinpath(part.name)
    )


def _reject_symlink_ancestors(path: Path, label: str) -> None:
    for part in (path, *path.absolute().parents):
        if part.is_symlink() and not _is_macos_system_alias(part):
            raise ValueError(f"refusing symlink component in {label}: {part}")


def _preflight_exclusive_output(out_path: Path, label: str) -> Path:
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
    return parent


def _preflight_directory(dir_path: Path, label: str) -> None:
    _reject_symlink_ancestors(dir_path, label)
    if dir_path.is_symlink():
        raise ValueError(f"refusing symlink directory ({label}): {dir_path}")
    if dir_path.exists() and not dir_path.is_dir():
        raise ValueError(f"{label} exists and is not a directory: {dir_path}")


def _write_exclusive_bytes(out_path: Path, encoded: bytes, *, label: str, suffix: str) -> None:
    """Atomically write bytes via O_CREAT | O_EXCL | O_NOFOLLOW staging + os.link publish."""
    parent = _preflight_exclusive_output(out_path, label)
    if not parent.exists():
        parent.mkdir(parents=True, exist_ok=True)
    _reject_symlink_ancestors(parent, f"{label} parent")
    if not parent.is_dir():
        raise ValueError(f"{label} parent is not a directory: {parent}")

    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    stage_path: Path | None = None
    fd = -1
    pid = os.getpid()
    for attempt in range(_EXCLUSIVE_STAGE_ATTEMPTS):
        nonce = f"{pid}-{time.monotonic_ns()}-{attempt}"
        candidate = parent.joinpath(f".tmp-tri-deep-fluid-monitor-{nonce}{suffix}")
        try:
            fd = os.open(candidate, open_flags, 0o644)
        except FileExistsError:
            continue
        stage_path = candidate
        break

    if stage_path is None or fd < 0:
        raise FileExistsError(f"failed to allocate exclusive staging file for {label}: {out_path}")

    try:
        try:
            view = memoryview(encoded)
            written = 0
            while written < len(view):
                step = os.write(fd, view[written:])
                if step <= 0:
                    raise OSError(f"short write while staging {label}: {out_path}")
                written += step
            os.fchmod(fd, 0o644)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.link(stage_path, out_path)
    finally:
        if stage_path.exists() or stage_path.is_symlink():
            os.unlink(stage_path)


def write_exclusive_canonical_json(
    out_path: Path,
    payload: Mapping[str, Any],
    *,
    label: str = "--output-json",
) -> bytes:
    """Atomically write canonical JSON (0644) to a new path and return exact written bytes."""
    encoded = canonical_json(payload) + b"\n"
    _write_exclusive_bytes(out_path, encoded, label=label, suffix=".json")
    return encoded


def write_exclusive_markdown(out_path: Path, content: str) -> None:
    """Atomically write UTF-8 Markdown (0644) to a new path; refuse symlinks and overwrites."""
    encoded = content.encode("utf-8")
    _write_exclusive_bytes(out_path, encoded, label="--output-md", suffix=".md")


def _load_strict_regular_json(path: Path, label: str) -> tuple[Mapping[str, Any], str]:
    _reject_symlink_ancestors(path, label)
    if path.is_symlink() or not path.exists() or not path.is_file():
        raise ValueError(f"{label} must be an existing regular non-symlink file: {path}")
    size = path.stat().st_size
    if size > MAX_INPUT_FILE_BYTES:
        raise ValueError(f"{label} exceeds max size ({size} > {MAX_INPUT_FILE_BYTES})")
    raw = path.read_bytes()
    doc = strict_json_loads(raw)
    if not isinstance(doc, Mapping):
        raise ValueError(f"{label} root must be a JSON object")
    return doc, sha256_hex(raw)


# ---------------------------------------------------------------------------
# Original SQLite RpcBudget & single-shot eth_blockNumber helper
# ---------------------------------------------------------------------------


def _prepare_ledger(*, ledger_path: Path, policy: BudgetPolicy) -> int:
    """Prepare or validate original SQLite RpcBudget ledger; return remaining quota."""
    _reject_symlink_ancestors(ledger_path, "--ledger-path")
    if ledger_path.is_symlink():
        raise ValueError(f"refusing symlink ledger: {ledger_path}")
    if ledger_path.exists():
        if not ledger_path.is_file():
            raise ValueError(f"ledger path is not a regular file: {ledger_path}")
        with RpcBudget(ledger_path, (policy,), require_existing=True) as budget:
            used = budget.counts()[SOURCE_ALIAS]
    else:
        parent = ledger_path.parent
        if not parent.exists():
            parent.mkdir(parents=True, exist_ok=True)
        _reject_symlink_ancestors(parent, "ledger parent")
        with RpcBudget(ledger_path, (policy,)) as budget:
            used = budget.counts()[SOURCE_ALIAS]
    return policy.max_requests - used


def _reserve_one_slot_on_ledger(
    *,
    ledger_path: Path,
    policy: BudgetPolicy,
    clock: Callable[[], int],
    sleep_ms: Callable[[int], None],
) -> None:
    spins = 0
    while True:
        try:
            with RpcBudget(ledger_path, (policy,), require_existing=True) as budget:
                wait = budget.reserve_now(SOURCE_ALIAS, clock=clock)
        except ValueError as exc:
            raise LiveMultiBlockMonitorFault("ledger", "BudgetRefused", str(exc)) from exc
        if not wait:
            return
        spins += 1
        if spins > _MAX_PACE_SPINS:
            raise LiveMultiBlockMonitorFault(
                "ledger", "PacingClockStalled", "budget pacing clock failed to advance"
            )
        sleep_ms(wait)


def fetch_latest_block_number_budgeted(
    *,
    rpc_url: str,
    ledger_path: Path,
    policy: BudgetPolicy,
    timeout_s: int = DEFAULT_HTTP_TIMEOUT_S,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep_ms: Callable[[int], None] = _sleep_ms,
) -> int:
    """Reserve 1 slot BEFORE I/O on ``ledger_path`` and execute single-shot ``eth_blockNumber``."""
    safe_url = validate_rpc_url(rpc_url)
    redacted = redact_rpc_url(safe_url)
    if type(timeout_s) is not int or not (MIN_HTTP_TIMEOUT_S <= timeout_s <= MAX_HTTP_TIMEOUT_S):
        raise ValueError(
            f"--http-timeout-s must be an integer in {MIN_HTTP_TIMEOUT_S}..{MAX_HTTP_TIMEOUT_S}"
        )

    _reserve_one_slot_on_ledger(
        ledger_path=ledger_path,
        policy=policy,
        clock=clock,
        sleep_ms=sleep_ms,
    )

    req_body = canonical_json(
        {"id": 1, "jsonrpc": "2.0", "method": "eth_blockNumber", "params": []}
    )
    if http_post is not None:
        try:
            status_code, raw_resp = http_post(safe_url, req_body)
        except LiveMultiBlockMonitorFault:
            raise
        except (httpx.HTTPError, OSError, ValueError, RuntimeError) as exc:
            raise LiveMultiBlockMonitorFault(
                "head_query",
                "TransportError",
                f"eth_blockNumber failed for {redacted}: {type(exc).__name__}",
            ) from exc
    else:
        transport = httpx.HTTPTransport(retries=0)
        with httpx.Client(
            timeout=httpx.Timeout(timeout_s),
            transport=transport,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            post_fn = reth_public.bounded_post(client, MAX_RESPONSE_BYTES, _HeadRpcSizeError)
            try:
                status_code, raw_resp = post_fn(safe_url, req_body)
            except _HeadRpcSizeError as exc:
                raise LiveMultiBlockMonitorFault(
                    "head_query", "ResponseTooLarge", str(exc)
                ) from exc
            except httpx.HTTPError as exc:
                raise LiveMultiBlockMonitorFault(
                    "head_query",
                    "TransportError",
                    f"eth_blockNumber failed for {redacted}: {type(exc).__name__}",
                ) from exc

    if status_code == 429:
        raise LiveMultiBlockMonitorFault(
            "head_query",
            "RateLimited",
            f"HTTP 429 from {redacted}; stopping one-shot without retry",
        )
    if status_code != 200:
        raise LiveMultiBlockMonitorFault(
            "head_query", "HttpStatus", f"HTTP {status_code} from {redacted}"
        )
    if len(raw_resp) > MAX_RESPONSE_BYTES:
        raise LiveMultiBlockMonitorFault(
            "head_query", "ResponseTooLarge", f"response exceeded {MAX_RESPONSE_BYTES} bytes"
        )

    try:
        parsed = strict_json_loads(raw_resp)
    except StrictJsonError as exc:
        raise LiveMultiBlockMonitorFault("head_query", "MalformedResponse", str(exc)) from exc

    if not isinstance(parsed, Mapping) or parsed.get("jsonrpc") != "2.0" or parsed.get("id") != 1:
        raise LiveMultiBlockMonitorFault(
            "head_query", "MalformedResponse", "invalid JSON-RPC 2.0 envelope"
        )
    if "error" in parsed:
        err = parsed["error"]
        code = err.get("code") if isinstance(err, dict) else None
        raise LiveMultiBlockMonitorFault("head_query", "JsonRpcError", f"code {code!r}")

    result = parsed.get("result")
    if type(result) is not str or _HEX_QTY_RE.fullmatch(result) is None:
        raise LiveMultiBlockMonitorFault(
            "head_query", "MalformedResponse", "eth_blockNumber result must be hex quantity"
        )
    head_block = int(result, 16)
    if head_block < 1:
        raise LiveMultiBlockMonitorFault(
            "head_query",
            "MalformedResponse",
            f"eth_blockNumber returned non-positive block {head_block}",
        )
    return head_block


# ---------------------------------------------------------------------------
# Argument parser & composable CLI executor
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only pure-integer multi-block rolling same-block 4-protocol depth & "
            "EIP-170 architecture-regime monitor (oasis.reth-tri-deep-fluid-disjoint-monitor.v1)."
        )
    )

    # Composable sample sources (offline, live, or both).
    parser.add_argument(
        "--existing-eval-json",
        action="append",
        type=Path,
        default=None,
        help=(
            "Path to a verified oasis.reth-tri-deep-fluid-disjoint.v1 JSON report "
            "(repeatable, 0 RPC)."
        ),
    )
    parser.add_argument(
        "--live-sample-offsets",
        type=str,
        default=None,
        help=(
            "Comma-separated distinct non-negative block offsets behind head (e.g. '20,0'). "
            "Queries eth_blockNumber once + 14-RPC same-block capture per offset (1 + 14*K RPCs)."
        ),
    )

    # Required / optional outputs.
    parser.add_argument(
        "--output-json",
        required=True,
        type=Path,
        help="Exclusive output path for sealed monitor JSON (refuses overwrites & symlinks).",
    )
    parser.add_argument(
        "--output-md",
        type=Path,
        default=None,
        help="Optional exclusive output path for zero-float Markdown summary.",
    )

    # Rolling architecture-regime recommendation thresholds.
    parser.add_argument(
        "--min-samples-for-recommendation",
        type=_pos_int_arg,
        default=DEFAULT_MIN_SAMPLES_FOR_RECOMMENDATION,
        help=(
            f"Minimum same-block samples before issuing a non-shadow recommendation "
            f"(default: {DEFAULT_MIN_SAMPLES_FOR_RECOMMENDATION})."
        ),
    )
    parser.add_argument(
        "--companion-majority-threshold-bps",
        type=_pos_int_arg,
        default=DEFAULT_COMPANION_MAJORITY_THRESHOLD_BPS,
        help=(
            f"Same-block Companion-Tx3 verdict rate threshold in bps "
            f"(default: {DEFAULT_COMPANION_MAJORITY_THRESHOLD_BPS})."
        ),
    )
    parser.add_argument(
        "--ekubo-tick-cap-cliff-threshold-bps",
        type=_pos_int_arg,
        default=DEFAULT_EKUBO_TICK_CAP_CLIFF_THRESHOLD_BPS,
        help=(
            f"Same-block Ekubo tick-cap cliff rate threshold in bps "
            f"(default: {DEFAULT_EKUBO_TICK_CAP_CLIFF_THRESHOLD_BPS})."
        ),
    )
    parser.add_argument(
        "--monolithic-curve-majority-threshold-bps",
        type=_pos_int_arg,
        default=DEFAULT_MONOLITHIC_CURVE_MAJORITY_THRESHOLD_BPS,
        help=(
            f"Same-block monolithic-curve + companion combined rate threshold in bps "
            f"(default: {DEFAULT_MONOLITHIC_CURVE_MAJORITY_THRESHOLD_BPS})."
        ),
    )

    # Live multi-block PublicNode capture options (only valid with --live-sample-offsets).
    parser.add_argument(
        "--rpc-url",
        type=str,
        default=DEFAULT_RPC_URL,
        help=f"Strict plain HTTPS Ethereum EL RPC endpoint (default: {DEFAULT_RPC_URL}).",
    )
    parser.add_argument(
        "--ledger-path",
        type=Path,
        default=None,
        help="Original SQLite RpcBudget ledger path (required with --live-sample-offsets).",
    )
    parser.add_argument(
        "--evidence-dir",
        type=Path,
        default=None,
        help=(
            "Exclusive evidence directory for live per-block snapshots & eval JSONs "
            "(required with --live-sample-offsets)."
        ),
    )
    parser.add_argument(
        "--max-requests",
        type=_pos_int_arg,
        default=None,
        help=(
            "Original SQLite RpcBudget max request cap (default: exact worst-case 1 + 14*K; "
            f"cap {MAX_MAX_REQUESTS})."
        ),
    )
    parser.add_argument(
        "--min-interval-ms",
        type=_nonneg_int_arg,
        default=DEFAULT_MIN_INTERVAL_MS,
        help=f"Minimum inter-request pacing ms (default: {DEFAULT_MIN_INTERVAL_MS}).",
    )
    parser.add_argument(
        "--http-timeout-s",
        type=_pos_int_arg,
        default=DEFAULT_HTTP_TIMEOUT_S,
        help=f"HTTP timeout in seconds (default: {DEFAULT_HTTP_TIMEOUT_S}).",
    )
    parser.add_argument(
        "--words-per-pool",
        type=_pos_int_arg,
        default=DEFAULT_WORDS_PER_POOL,
        help=f"CL/wstETH tick bitmap words per pool (default: {DEFAULT_WORDS_PER_POOL}).",
    )
    parser.add_argument(
        "--max-ticks-per-pool",
        type=_pos_int_arg,
        default=DEFAULT_MAX_TICKS_PER_POOL,
        help=f"Max ticks per pool (default: {DEFAULT_MAX_TICKS_PER_POOL}).",
    )
    parser.add_argument(
        "--ekubo-steps",
        type=_pos_int_arg,
        default=DEFAULT_EKUBO_STEPS,
        help=f"Ekubo contiguous tick steps (default: {DEFAULT_EKUBO_STEPS}).",
    )
    parser.add_argument(
        "--curve-size-ladder-eth",
        type=_curve_ladder_arg,
        default=None,
        help="Optional comma-separated Curve quote size ladder in ETH for live capture.",
    )
    parser.add_argument(
        "--fluid-size-ladder-eth",
        type=_fluid_ladder_arg,
        default=None,
        help="Optional comma-separated Fluid quote size ladder in ETH for live capture.",
    )

    # Live per-block evaluation grid & EIP-170 parameters (identical defaults to Wave 64).
    parser.add_argument(
        "--target-curve-pool",
        type=str,
        default=DEFAULT_TARGET_CURVE_POOL_KEY,
        help=f"Target Curve pool key for live blocks (default: {DEFAULT_TARGET_CURVE_POOL_KEY}).",
    )
    parser.add_argument(
        "--surge-deposits-eth",
        type=str,
        default=DEFAULT_SURGE_DEPOSITS_ETH_STR,
        help=f"Comma-separated surge sizes in ETH (default: {DEFAULT_SURGE_DEPOSITS_ETH_STR}).",
    )
    parser.add_argument(
        "--base-fees-gwei",
        type=str,
        default=DEFAULT_BASE_FEES_GWEI_STR,
        help=f"Comma-separated base fees in Gwei (default: {DEFAULT_BASE_FEES_GWEI_STR}).",
    )
    parser.add_argument(
        "--ekubo-0d-gas",
        type=_pos_int_arg,
        default=DEFAULT_EKUBO_0D_GAS,
    )
    parser.add_argument(
        "--wsteth-0d-gas",
        type=_pos_int_arg,
        default=DEFAULT_WSTETH_TWO_HOP_0D_GAS,
    )
    parser.add_argument(
        "--curve-wsteth-tx-base-gas",
        type=_pos_int_arg,
        default=DEFAULT_CURVE_WSTETH_TX_BASE_GAS,
    )
    parser.add_argument(
        "--fluid-curve-tx3-base-gas",
        type=_pos_int_arg,
        default=DEFAULT_FLUID_CURVE_TX3_BASE_GAS,
    )
    parser.add_argument(
        "--ekubo-per-crossed-tick-gas",
        type=_nonneg_int_arg,
        default=DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
    )
    parser.add_argument(
        "--wsteth-per-crossed-tick-gas",
        type=_nonneg_int_arg,
        default=DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
    )
    parser.add_argument(
        "--min-dual-leg-reth-wei",
        type=_nonneg_int_arg,
        default=DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    )
    parser.add_argument(
        "--bribe-share-bps",
        type=_nonneg_int_arg,
        default=DEFAULT_BRIBE_SHARE_BPS,
    )
    parser.add_argument(
        "--split-grid-steps",
        type=_pos_int_arg,
        default=DEFAULT_SPLIT_GRID_STEPS,
        help=f"Split grid steps ({MIN_SPLIT_GRID_STEPS}..{MAX_SPLIT_GRID_STEPS}).",
    )
    parser.add_argument(
        "--min-net-profit-wei",
        type=_nonneg_int_arg,
        default=DEFAULT_MIN_NET_PROFIT_WEI,
    )
    parser.add_argument(
        "--max-safe-reserve-utilization-bps",
        type=_pos_int_arg,
        default=DEFAULT_MAX_SAFE_RESERVE_UTILIZATION_BPS,
    )
    parser.add_argument(
        "--max-safe-fluid-capacity-utilization-bps",
        type=_pos_int_arg,
        default=DEFAULT_MAX_SAFE_FLUID_CAPACITY_UTILIZATION_BPS,
    )
    parser.add_argument(
        "--min-net-gain-wei-threshold",
        type=_pos_int_arg,
        default=DEFAULT_MIN_NET_GAIN_WEI_THRESHOLD,
    )
    parser.add_argument(
        "--min-fluid-gain-over-c-wei",
        type=_pos_int_arg,
        default=DEFAULT_MIN_FLUID_GAIN_OVER_C_WEI,
    )
    parser.add_argument(
        "--verdict-min-surge-eth",
        type=str,
        default="56",
    )
    parser.add_argument(
        "--eip170-remaining-bytes",
        type=_nonneg_int_arg,
        default=EIP170_EXECUTOR_REMAINING_BYTES,
    )
    parser.add_argument(
        "--estimated-curve-adapter-bytes",
        type=_pos_int_arg,
        default=ESTIMATED_CURVE_ADAPTER_BYTES,
    )
    parser.add_argument(
        "--estimated-fluid-adapter-bytes",
        type=_pos_int_arg,
        default=ESTIMATED_FLUID_ADAPTER_BYTES,
    )
    parser.add_argument(
        "--monolithic-safe-margin-floor-bytes",
        type=_nonneg_int_arg,
        default=MONOLITHIC_SAFE_MARGIN_FLOOR_BYTES,
    )
    parser.add_argument(
        "--companion-eip170-budget-bytes",
        type=_pos_int_arg,
        default=COMPANION_EIP170_BUDGET_BYTES,
    )
    parser.add_argument(
        "--estimated-companion-bytecode-bytes",
        type=_pos_int_arg,
        default=ESTIMATED_COMPANION_BYTECODE_BYTES,
    )
    return parser


def _validate_thresholds(args: argparse.Namespace) -> None:
    if not (MIN_SAMPLES <= args.min_samples_for_recommendation <= MAX_SAMPLES):
        raise ValueError(
            f"--min-samples-for-recommendation must be in {MIN_SAMPLES}..{MAX_SAMPLES}"
        )
    for flag, val in (
        ("--companion-majority-threshold-bps", args.companion_majority_threshold_bps),
        ("--ekubo-tick-cap-cliff-threshold-bps", args.ekubo_tick_cap_cliff_threshold_bps),
        ("--monolithic-curve-majority-threshold-bps", args.monolithic_curve_majority_threshold_bps),
    ):
        if not (1 <= val <= BPS_DENOM):
            raise ValueError(f"{flag} must be in 1..{BPS_DENOM}, got {val}")


def _validate_live_tuning_bounds(args: argparse.Namespace) -> None:
    if not (0 <= args.min_interval_ms <= MAX_MIN_INTERVAL_MS):
        raise ValueError(f"--min-interval-ms must be in 0..{MAX_MIN_INTERVAL_MS}")
    if not (MIN_HTTP_TIMEOUT_S <= args.http_timeout_s <= MAX_HTTP_TIMEOUT_S):
        raise ValueError(f"--http-timeout-s must be in {MIN_HTTP_TIMEOUT_S}..{MAX_HTTP_TIMEOUT_S}")
    if not (MIN_WORDS_PER_POOL <= args.words_per_pool <= MAX_WORDS_PER_POOL):
        raise ValueError(f"--words-per-pool must be in {MIN_WORDS_PER_POOL}..{MAX_WORDS_PER_POOL}")
    if not (MIN_MAX_TICKS_PER_POOL <= args.max_ticks_per_pool <= MAX_MAX_TICKS_PER_POOL):
        raise ValueError(
            f"--max-ticks-per-pool must be in {MIN_MAX_TICKS_PER_POOL}..{MAX_MAX_TICKS_PER_POOL}"
        )
    if not (MIN_EKUBO_STEPS <= args.ekubo_steps <= MAX_EKUBO_STEPS):
        raise ValueError(f"--ekubo-steps must be in {MIN_EKUBO_STEPS}..{MAX_EKUBO_STEPS}")


def execute_cli(
    args: argparse.Namespace,
    *,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] | None = None,
    sleep_ms: Callable[[int], None] | None = None,
    perf_counter_ns: Callable[[], int] = time.perf_counter_ns,
) -> dict[str, Any]:
    """Validate inputs & budget BEFORE I/O, compose offline + live blocks, self-verify, write."""
    _validate_thresholds(args)

    existing_paths: list[Path] = list(args.existing_eval_json or ())
    live_offsets: tuple[int, ...] = (
        parse_live_sample_offsets(args.live_sample_offsets)
        if args.live_sample_offsets is not None
        else ()
    )

    if not existing_paths and not live_offsets:
        raise ValueError(
            "must supply at least one source: --existing-eval-json and/or --live-sample-offsets"
        )

    planned_samples = len(existing_paths) + len(live_offsets)
    if planned_samples > MAX_SAMPLES:
        raise ValueError(
            f"total planned samples ({planned_samples}) exceeds maximum ({MAX_SAMPLES})"
        )

    needs_live = bool(live_offsets)
    if not needs_live and (
        args.ledger_path is not None
        or args.evidence_dir is not None
        or args.max_requests is not None
        or args.curve_size_ladder_eth is not None
        or args.fluid_size_ladder_eth is not None
    ):
        raise ValueError(
            "--ledger-path, --evidence-dir, --max-requests, --curve-size-ladder-eth, and "
            "--fluid-size-ladder-eth are only valid with --live-sample-offsets"
        )

    # Preflight exclusive outputs & non-aliasing BEFORE any file reads or network I/O.
    _preflight_exclusive_output(args.output_json, "--output-json")
    out_resolved = args.output_json.resolve(strict=False)
    input_resolved = {p.resolve(strict=False) for p in existing_paths}
    if out_resolved in input_resolved:
        raise ValueError("--output-json aliases an --existing-eval-json input path")

    md_resolved: Path | None = None
    if args.output_md is not None:
        _preflight_exclusive_output(args.output_md, "--output-md")
        md_resolved = args.output_md.resolve(strict=False)
        if md_resolved == out_resolved or md_resolved in input_resolved:
            raise ValueError("--output-md aliases --output-json or an input path")

    # Load and fail-closed verify EVERY offline eval report BEFORE any network I/O.
    all_reports: list[Mapping[str, Any]] = []
    all_fshas: list[str | None] = []
    all_sources: list[str] = []
    seen_report_shas: set[str] = set()
    seen_block_bindings: set[tuple[int, str]] = set()
    seen_existing_blocks: set[int] = set()

    for idx, path in enumerate(existing_paths):
        label = f"--existing-eval-json[{idx}]"
        doc, fsha = _load_strict_regular_json(path, label)
        if not verify_reth_tri_deep_fluid_disjoint_report(doc):
            raise ValueError(f"{label} failed tri-deep Fluid eval verification: {path}")
        rep_sha = str(doc["report_sha256"])
        blk_num = int(doc["provenance"]["cl_probe_block_number"])
        blk_hash = str(doc["provenance"]["cl_probe_block_hash"])
        if rep_sha in seen_report_shas:
            raise ValueError(f"duplicate report_sha256 in {label}: {rep_sha}")
        if (blk_num, blk_hash) in seen_block_bindings:
            raise ValueError(
                f"duplicate (cl_probe_block_number, cl_probe_block_hash) in {label}: "
                f"({blk_num}, {blk_hash})"
            )
        seen_report_shas.add(rep_sha)
        seen_block_bindings.add((blk_num, blk_hash))
        seen_existing_blocks.add(blk_num)
        all_reports.append(doc)
        all_fshas.append(fsha)
        all_sources.append(SAMPLE_SOURCE_OFFLINE)

    head_query_requests_used = 0
    monitor_rpc_url_redacted: str | None = None
    live_head_block_number: int | None = None

    if needs_live:
        ledger_path: Path | None = args.ledger_path
        evidence_dir: Path | None = args.evidence_dir
        if ledger_path is None or evidence_dir is None:
            raise ValueError("--live-sample-offsets requires both --ledger-path and --evidence-dir")

        _validate_live_tuning_bounds(args)
        monitor_rpc_url_redacted = redact_rpc_url(str(args.rpc_url))

        surge_deposits_eth_wei = parse_surge_deposits_eth(args.surge_deposits_eth)
        base_fees_wei = parse_decimal_sweep(
            args.base_fees_gwei, decimals=9, name="--base-fees-gwei"
        )
        verdict_min_surge_eth_wei = parse_decimal_scaled_int(
            args.verdict_min_surge_eth, decimals=18, name="--verdict-min-surge-eth"
        )
        if verdict_min_surge_eth_wei <= 0:
            raise ValueError("--verdict-min-surge-eth must be positive")

        curve_ladder = (
            CURVE_DEFAULT_SIZE_LADDER_ETH
            if args.curve_size_ladder_eth is None
            else tuple(args.curve_size_ladder_eth)
        )
        fluid_ladder = (
            FLUID_DEFAULT_SIZE_LADDER_ETH
            if args.fluid_size_ladder_eth is None
            else tuple(args.fluid_size_ladder_eth)
        )

        _preflight_directory(evidence_dir, "--evidence-dir")
        _reject_symlink_ancestors(ledger_path, "--ledger-path")
        ledger_res = ledger_path.resolve(strict=False)
        ev_res = evidence_dir.resolve(strict=False)
        if out_resolved in (ledger_res, ev_res):
            raise ValueError("--output-json aliases --ledger-path or --evidence-dir")
        if md_resolved is not None and md_resolved in (ledger_res, ev_res):
            raise ValueError("--output-md aliases --ledger-path or --evidence-dir")

        worst_case_rpcs = HEAD_QUERY_RPCS + LIVE_BLOCK_CAPTURE_RPCS * len(live_offsets)
        if LIVE_BLOCK_CAPTURE_RPCS != LIVE_SAME_BLOCK_WORST_CASE_REQUESTS:
            raise RuntimeError("live block RPC constant mismatch")
        effective_max_requests = (
            worst_case_rpcs if args.max_requests is None else int(args.max_requests)
        )
        if not (worst_case_rpcs <= effective_max_requests <= MAX_MAX_REQUESTS):
            raise ValueError(
                f"--max-requests ({effective_max_requests}) must be in "
                f"{worst_case_rpcs}..{MAX_MAX_REQUESTS} for {len(live_offsets)} live offsets"
            )

        policy = BudgetPolicy(SOURCE_ALIAS, effective_max_requests, int(args.min_interval_ms))
        remaining_quota = _prepare_ledger(ledger_path=ledger_path, policy=policy)
        if remaining_quota < worst_case_rpcs:
            raise LiveMultiBlockMonitorFault(
                "preflight",
                "BudgetRefused",
                (
                    f"remaining RpcBudget quota ({remaining_quota}) below worst-case required "
                    f"({worst_case_rpcs} = 1 head + {len(live_offsets)} * 14 calls)"
                ),
            )

        effective_clock = _wall_ms if clock is None else clock
        effective_sleep = (
            sleep_ms
            if sleep_ms is not None
            else (_noop_sleep_ms if http_post is not None else _sleep_ms)
        )

        # Call 1 (reserved BEFORE I/O on original ledger): query head block number ONCE.
        live_head_block_number = fetch_latest_block_number_budgeted(
            rpc_url=str(args.rpc_url),
            ledger_path=ledger_path,
            policy=policy,
            timeout_s=int(args.http_timeout_s),
            http_post=http_post,
            clock=effective_clock,
            sleep_ms=effective_sleep,
        )
        head_query_requests_used = HEAD_QUERY_RPCS

        # Resolve target blocks in strictly ascending chronological order.
        target_blocks: list[int] = []
        for off in live_offsets:
            target_blk = live_head_block_number - off
            if target_blk < 1:
                raise ValueError(
                    f"live sample offset {off} exceeds live head block {live_head_block_number}"
                )
            if target_blk in seen_existing_blocks:
                raise ValueError(
                    f"duplicate block number ({target_blk}) resolved from --live-sample-offsets "
                    "against --existing-eval-json"
                )
            target_blocks.append(target_blk)
        target_blocks.sort()

        # Preflight every per-block evidence subdir & sealed eval JSON BEFORE 14-RPC captures.
        protected_paths = {out_resolved, ledger_res, *input_resolved}
        if md_resolved is not None:
            protected_paths.add(md_resolved)

        per_block_paths: list[tuple[int, Path, Path]] = []
        for target_blk in target_blocks:
            blk_dir = evidence_dir.joinpath(f"block_{target_blk}")
            blk_eval_json = evidence_dir.joinpath(f"block_{target_blk}_eval.json")
            _reject_symlink_ancestors(blk_dir, f"evidence block_{target_blk}")
            if blk_dir.exists() or blk_dir.is_symlink():
                raise FileExistsError(
                    f"refusing to overwrite existing per-block evidence directory: {blk_dir}"
                )
            _preflight_exclusive_output(blk_eval_json, f"evidence block_{target_blk}_eval.json")
            if blk_eval_json.resolve(strict=False) in protected_paths:
                raise ValueError(f"per-block evidence path aliases another path: {blk_eval_json}")
            per_block_paths.append((target_blk, blk_dir, blk_eval_json))

        evidence_dir.mkdir(parents=True, exist_ok=True)

        # Capture each block via canonical 14-RPC same-block primitive (zero retries).
        for target_blk, blk_dir, blk_eval_json in per_block_paths:
            try:
                captured = capture_live_same_block_four_snapshots(
                    ledger_path=ledger_path,
                    evidence_dir=blk_dir,
                    rpc_url=str(args.rpc_url),
                    block_number=target_blk,
                    words_per_pool=int(args.words_per_pool),
                    max_ticks_per_pool=int(args.max_ticks_per_pool),
                    ekubo_steps=int(args.ekubo_steps),
                    curve_size_ladder_eth=curve_ladder,
                    fluid_size_ladder_eth=fluid_ladder,
                    max_requests=effective_max_requests,
                    min_interval_ms=int(args.min_interval_ms),
                    http_timeout_s=int(args.http_timeout_s),
                    http_post=http_post,
                    clock=effective_clock,
                    sleep_ms=effective_sleep,
                    perf_counter_ns=perf_counter_ns,
                )
            except LiveSameBlockCaptureFault as exc:
                raise LiveMultiBlockMonitorFault(
                    f"block_{target_blk}:{exc.stage}",
                    exc.error_type,
                    exc.detail,
                ) from exc

            if int(captured["pinned_block_number"]) != target_blk:
                raise LiveMultiBlockMonitorFault(
                    f"block_{target_blk}:verify",
                    "BlockNumberMismatch",
                    f"captured pinned_block_number {captured['pinned_block_number']} != "
                    f"requested {target_blk}",
                )

            eval_report = evaluate_reth_tri_deep_fluid_disjoint(
                cl_probe=captured["cl_probe"],
                wsteth_pools=captured["wsteth_pools"],
                curve_venues=captured["curve_venues"],
                fluid_probe=captured["fluid_probe"],
                capture_mode=CAPTURE_MODE_LIVE_SAME_BLOCK,
                rpc_requests_used=int(captured["rpc_requests_used"]),
                rpc_url_redacted=str(captured["rpc_url_redacted"]),
                pinned_block_number=int(captured["pinned_block_number"]),
                pinned_block_hash=str(captured["pinned_block_hash"]),
                target_curve_pool_key=str(args.target_curve_pool),
                surge_deposits_eth_wei=surge_deposits_eth_wei,
                base_fees_wei=base_fees_wei,
                ekubo_0d_gas=int(args.ekubo_0d_gas),
                wsteth_two_hop_0d_gas=int(args.wsteth_0d_gas),
                curve_wsteth_tx_base_gas=int(args.curve_wsteth_tx_base_gas),
                fluid_curve_tx3_base_gas=int(args.fluid_curve_tx3_base_gas),
                ekubo_per_crossed_tick_gas=int(args.ekubo_per_crossed_tick_gas),
                wsteth_per_crossed_tick_gas=int(args.wsteth_per_crossed_tick_gas),
                min_dual_leg_reth_wei=int(args.min_dual_leg_reth_wei),
                bribe_share_bps=int(args.bribe_share_bps),
                split_grid_steps=int(args.split_grid_steps),
                min_net_profit_wei=int(args.min_net_profit_wei),
                max_safe_reserve_utilization_bps=int(args.max_safe_reserve_utilization_bps),
                max_safe_fluid_capacity_utilization_bps=int(
                    args.max_safe_fluid_capacity_utilization_bps
                ),
                min_net_gain_wei_threshold=int(args.min_net_gain_wei_threshold),
                min_fluid_gain_over_c_wei=int(args.min_fluid_gain_over_c_wei),
                verdict_min_surge_eth_wei=verdict_min_surge_eth_wei,
                eip170_executor_remaining_bytes=int(args.eip170_remaining_bytes),
                estimated_curve_adapter_bytes=int(args.estimated_curve_adapter_bytes),
                estimated_fluid_adapter_bytes=int(args.estimated_fluid_adapter_bytes),
                monolithic_safe_margin_floor_bytes=int(args.monolithic_safe_margin_floor_bytes),
                companion_eip170_budget_bytes=int(args.companion_eip170_budget_bytes),
                estimated_companion_bytecode_bytes=int(args.estimated_companion_bytecode_bytes),
                verify_input_sha256=True,
                cl_probe_file_sha256=str(captured["cl_probe_file_sha256"]),
                wsteth_pools_file_sha256=str(captured["wsteth_pools_file_sha256"]),
                curve_venues_file_sha256=str(captured["curve_venues_file_sha256"]),
                fluid_probe_file_sha256=str(captured["fluid_probe_file_sha256"]),
            )
            if not verify_reth_tri_deep_fluid_disjoint_report(eval_report):
                raise LiveMultiBlockMonitorFault(
                    f"block_{target_blk}:verify",
                    "VerificationFailed",
                    "live per-block eval report failed fail-closed verification",
                )
            ev_prov = eval_report["provenance"]
            if (
                ev_prov["same_block_all_four"] is not True
                or int(ev_prov["max_block_drift"]) != 0
                or int(ev_prov["cl_probe_block_number"]) != target_blk
            ):
                raise LiveMultiBlockMonitorFault(
                    f"block_{target_blk}:verify",
                    "BlockDriftDetected",
                    (
                        f"live sample failed same_block_all_four==True / max_block_drift==0 "
                        f"invariant: same_block={ev_prov['same_block_all_four']}, "
                        f"drift={ev_prov['max_block_drift']}"
                    ),
                )

            written_bytes = write_exclusive_canonical_json(
                blk_eval_json,
                eval_report,
                label=f"evidence block_{target_blk}_eval.json",
            )
            all_reports.append(eval_report)
            all_fshas.append(sha256_hex(written_bytes))
            all_sources.append(SAMPLE_SOURCE_LIVE)

    if not existing_paths:
        monitor_mode = MONITOR_CAPTURE_MODE_LIVE
    elif not live_offsets:
        monitor_mode = MONITOR_CAPTURE_MODE_OFFLINE
    else:
        monitor_mode = MONITOR_CAPTURE_MODE_MIXED

    report = aggregate_reth_tri_deep_fluid_disjoint_reports(
        all_reports,
        eval_file_sha256s=all_fshas,
        sample_sources=all_sources,
        monitor_capture_mode=monitor_mode,
        monitor_rpc_url_redacted=monitor_rpc_url_redacted,
        head_query_requests_used=head_query_requests_used,
        live_sample_offsets=(list(live_offsets) if live_offsets else None),
        live_head_block_number=live_head_block_number,
        min_samples_for_recommendation=int(args.min_samples_for_recommendation),
        companion_majority_threshold_bps=int(args.companion_majority_threshold_bps),
        ekubo_tick_cap_cliff_threshold_bps=int(args.ekubo_tick_cap_cliff_threshold_bps),
        monolithic_curve_majority_threshold_bps=int(args.monolithic_curve_majority_threshold_bps),
    )

    if not verify_reth_tri_deep_fluid_monitor_report(report):
        raise RuntimeError(
            "internal self-verification failed for tri-deep Fluid multi-block monitor report"
        )

    md_content: str | None = None
    if args.output_md is not None:
        md_content = render_reth_tri_deep_fluid_monitor_markdown(report)

    write_exclusive_canonical_json(args.output_json, report, label="--output-json")
    if args.output_md is not None and md_content is not None:
        write_exclusive_markdown(args.output_md, md_content)
    return report


def main(
    argv: Sequence[str] | None = None,
    *,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] | None = None,
    sleep_ms: Callable[[int], None] | None = None,
    perf_counter_ns: Callable[[], int] = time.perf_counter_ns,
) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        report = execute_cli(
            args,
            http_post=http_post,
            clock=clock,
            sleep_ms=sleep_ms,
            perf_counter_ns=perf_counter_ns,
        )
    except LiveMultiBlockMonitorFault as exc:
        print(f"live multi-block monitor fault: {exc}", file=sys.stderr)
        return 1
    except (
        FileExistsError,
        FileNotFoundError,
        IsADirectoryError,
        OSError,
        StrictJsonError,
        ValueError,
        TypeError,
        RuntimeError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    stdout_summary: dict[str, Any] = {
        "output_json": str(args.output_json),
        "output_md": None if args.output_md is None else str(args.output_md),
        "schema": report["schema"],
        "monitor_capture_mode": report["provenance"]["monitor_capture_mode"],
        "total_monitor_rpc_requests_used": report["provenance"]["total_monitor_rpc_requests_used"],
        "report_sha256": report["report_sha256"],
        "rpc_cost_usd_micros": report["rpc_cost_usd_micros"],
        "shadow_only": report["shadow_only"],
        "observation_only": report["observation_only"],
        "execution_eligible": report["execution_eligible"],
        "release_permitted": report["release_permitted"],
        "promotion_evaluated": report["promotion_evaluated"],
        "counts_toward_direct_5bps_gate": report["counts_toward_direct_5bps_gate"],
        "window_summary": {
            "sample_count": report["window_summary"]["sample_count"],
            "same_block_sample_count": report["window_summary"]["same_block_sample_count"],
            "cross_block_sample_count": report["window_summary"]["cross_block_sample_count"],
            "first_block_number": report["window_summary"]["first_block_number"],
            "last_block_number": report["window_summary"]["last_block_number"],
            "block_span": report["window_summary"]["block_span"],
        },
        "rolling_architecture_recommendation": report["rolling_architecture_decision"][
            "rolling_architecture_recommendation"
        ],
        "verdict_breakdown": report["verdict_breakdown"],
    }
    print(canonical_json(stdout_summary).decode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
