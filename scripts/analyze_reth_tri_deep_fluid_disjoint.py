#!/usr/bin/env python3
"""Read-only 4-strategy zero-shared-pool tri-deep (Ekubo + UniV4 + Fluid-Curve) CLI.

Supports TWO mutually exclusive, fail-closed, observation-only modes:

1. **0-RPC Offline Mode** (``rpc_cost_usd_micros: 0``, ``rpc_requests_used: 0``):
   Reads four pinned, fail-closed verified offline JSON artifacts:
   - ``--cl-probe-json`` (``oasis.reth-cl-tick-bitmap-probe.v1``)
   - ``--wsteth-pools-json`` (``oasis.reth-wsteth-pools-snapshot.v1``)
   - ``--curve-venues-json`` (``oasis.reth-curve-venues-probe.v1``)
   - ``--fluid-probe-json`` (``oasis.reth-fluid-wsteth-probe.v1``)
   Records ``same_block_all_four``, ``max_block_drift``, and all six pairwise block drifts
   transparently without ever masking cross-block drift.

2. **Same-Block Live Capture Mode** (``--live-same-block``, ``USD 0`` PublicNode):
   - Validates plain HTTPS ``--rpc-url``, prepares the original SQLite ``RpcBudget`` ledger
     (``--ledger-path``), and checks worst-case ``14``-request preflight headroom BEFORE any I/O.
   - Reserves every outgoing RPC call on ``--ledger-path`` BEFORE network I/O (including failed
     requests, never refunded; zero retries on HTTP 429, non-200 HTTP, JSON-RPC error, transport
     error, or block/hash drift).
   - Pins ONE live Ethereum block once (``eth_getBlockByNumber("latest" | hex(N), false)``) and
     invokes all four canonical capture primitives pinned to that EXACT SAME ``block_number``:
     ``run_tick_bitmap_probe`` (4 calls) + ``probe_wsteth_pools_snapshot`` (4 calls) +
     ``probe_live_curve_venues_snapshot`` (3 calls) + ``probe_live_fluid_wsteth_snapshot`` (2
     calls), saving all four verified same-block JSON snapshots exclusively in ``--evidence-dir``
     (``O_CREAT | O_EXCL | O_NOFOLLOW`` staging + ``os.link`` publish) and verifying
     ``all 4 block_number == pinned_block_number`` and ``all 4 block_hash == pinned_block_hash``
     fail-closed so ``same_block_all_four == True`` and ``max_block_drift == 0``.

Hard safety invariants:
- ZERO private keys, ZERO signing, ZERO broadcasts, ZERO paid RPC (``rpc_cost_usd_micros: 0``),
  NEVER reads ``.env``.
- 100% pure Python ``int`` accounting (ZERO ``float``, ZERO ``assert``, ZERO true-division).
- Exclusive atomic output writes (``O_CREAT | O_EXCL | O_NOFOLLOW`` staging + ``os.link``
  publish; refuses symlinks, symlink ancestors, aliasing, and overwrites).
- Self-verifies via ``verify_reth_tri_deep_fluid_disjoint_report`` before writing any output.
- Permanently locks ``shadow_only: true``, ``observation_only: true``, ``rpc_cost_usd_micros: 0``,
  ``execution_eligible: false``, ``release_permitted: false``, ``promotion_evaluated: false``,
  and ``counts_toward_direct_5bps_gate: false``.
"""

import argparse
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

import httpx

# Keep the direct script entry point usable outside the repository working directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.fastpath.reth_curve_venues import (
    CAPTURE_MODE_LIVE_EL_PROBE as CURVE_CAPTURE_MODE_LIVE,
)
from oasis_agent.fastpath.reth_curve_venues import (
    DEFAULT_SIZE_LADDER_ETH as CURVE_DEFAULT_SIZE_LADDER_ETH,
)
from oasis_agent.fastpath.reth_curve_venues import (
    build_reth_curve_venues_probe_report,
    verify_reth_curve_venues_probe_report,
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
    CAPTURE_MODE_LIVE_EL_PROBE as FLUID_CAPTURE_MODE_LIVE,
)
from oasis_agent.fastpath.reth_fluid_wsteth_probe import (
    DEFAULT_SIZE_LADDER_ETH as FLUID_DEFAULT_SIZE_LADDER_ETH,
)
from oasis_agent.fastpath.reth_fluid_wsteth_probe import (
    build_reth_fluid_wsteth_probe_report,
    verify_reth_fluid_wsteth_probe_report,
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
    CAPTURE_MODE_OFFLINE,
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
    render_reth_tri_deep_fluid_disjoint_markdown,
    verify_reth_tri_deep_fluid_disjoint_report,
)
from oasis_agent.fastpath.reth_whale_exit_split import (
    parse_decimal_scaled_int,
    parse_decimal_sweep,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc import reth_public
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts.probe_reth_cl_tick_bitmaps import run_tick_bitmap_probe
from scripts.probe_reth_curve_venues import (
    LiveCurveProbeFault,
    MalformedRpcResponse,
    decode_block_header,
    probe_live_curve_venues_snapshot,
)
from scripts.probe_reth_fluid_wsteth_firsthop import (
    LiveFluidProbeFault,
    probe_live_fluid_wsteth_snapshot,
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
    WstethPoolsProbeFault,
    probe_wsteth_pools_snapshot,
)

SOURCE_ALIAS: Final[str] = "publicnode"
# Worst-case live same-block calls: 1 (pin block) + 4 (CL) + 4 (wstETH) + 3 (Curve) + 2 (Fluid).
LIVE_SAME_BLOCK_WORST_CASE_REQUESTS: Final[int] = 14
DEFAULT_LIVE_MAX_REQUESTS: Final[int] = LIVE_SAME_BLOCK_WORST_CASE_REQUESTS
MAX_RESPONSE_BYTES: Final[int] = 16 * 1024 * 1024
MAX_INPUT_FILE_BYTES: Final[int] = 32 * 1024 * 1024
_EXCLUSIVE_STAGE_ATTEMPTS: Final[int] = 16

HttpPost = reth_public.HttpPost
validate_rpc_url = reth_public.validate_rpc_url


class LiveSameBlockCaptureFault(RuntimeError):
    """Single-shot fail-closed stop condition during live same-block 4-artifact capture."""

    def __init__(
        self,
        stage: str,
        error_type: str,
        detail: str,
        *,
        requests_used: int = 0,
    ) -> None:
        super().__init__(f"{stage}: {error_type}: {detail}")
        self.stage = stage
        self.error_type = error_type
        self.detail = detail
        self.requests_used = requests_used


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


def redact_rpc_url(url: str) -> str:
    """Validate and redact an HTTPS RPC URL so path tokens cannot leak into provenance."""
    validate_rpc_url(url)
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port is not None else host
    path = parts.path if parts.path in {"", "/"} else "/<redacted>"
    return f"{parts.scheme}://{netloc}{path}"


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
        candidate = parent.joinpath(f".tmp-tri-deep-fluid-disjoint-{nonce}{suffix}")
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


def _prepare_ledger(*, ledger_path: Path, policy: BudgetPolicy) -> None:
    _reject_symlink_ancestors(ledger_path, "--ledger-path")
    if ledger_path.is_symlink():
        raise ValueError(f"refusing symlink ledger: {ledger_path}")
    if ledger_path.exists():
        if not ledger_path.is_file():
            raise ValueError(f"ledger path is not a regular file: {ledger_path}")
        with RpcBudget(ledger_path, (policy,), require_existing=True):
            pass
    else:
        parent = ledger_path.parent
        if not parent.exists():
            parent.mkdir(parents=True, exist_ok=True)
        _reject_symlink_ancestors(parent, "ledger parent")
        with RpcBudget(ledger_path, (policy,)):
            pass


class _MasterBudgetMeteredPost:
    """Authoritative original-ledger transport gate: reserves BEFORE I/O, zero retries."""

    def __init__(
        self,
        *,
        ledger_path: Path,
        policy: BudgetPolicy,
        inner_post: HttpPost,
        clock: Callable[[], int],
        sleep_ms: Callable[[int], None],
    ) -> None:
        self.ledger_path = ledger_path
        self.policies = (policy,)
        self.inner_post = inner_post
        self.clock = clock
        self.sleep_ms = sleep_ms
        self.requests_used = 0
        self.faulted = False

    def remaining_on_ledger(self) -> int:
        with RpcBudget(self.ledger_path, self.policies, read_only=True) as budget:
            used = budget.counts()[SOURCE_ALIAS]
        return self.policies[0].max_requests - used

    def require_headroom(self, needed_rpcs: int) -> None:
        remaining = self.remaining_on_ledger()
        if remaining < needed_rpcs:
            raise LiveSameBlockCaptureFault(
                "preflight",
                "BudgetRefused",
                f"remaining ledger quota ({remaining}) below worst-case required ({needed_rpcs})",
                requests_used=self.requests_used,
            )

    def __call__(self, url: str, body: bytes) -> tuple[int, bytes]:
        if self.faulted:
            raise LiveSameBlockCaptureFault(
                "transport",
                "OneShotStopActive",
                "refusing additional RPC after prior failure (zero retries)",
                requests_used=self.requests_used,
            )
        try:
            while True:
                with RpcBudget(self.ledger_path, self.policies, require_existing=True) as budget:
                    wait = budget.reserve_now(SOURCE_ALIAS, clock=self.clock)
                if not wait:
                    break
                self.sleep_ms(wait)
        except ValueError as exc:
            self.faulted = True
            raise LiveSameBlockCaptureFault(
                "ledger",
                "BudgetRefused",
                str(exc),
                requests_used=self.requests_used,
            ) from exc

        self.requests_used += 1
        try:
            status, raw = self.inner_post(url, body)
        except BaseException:
            self.faulted = True
            raise
        if status != 200:
            self.faulted = True
        return status, raw


def _pin_single_block(
    *,
    rpc_url: str,
    block_number: int | None,
    metered_post: _MasterBudgetMeteredPost,
) -> tuple[int, str, str]:
    """Pin ONE live Ethereum block via eth_getBlockByNumber (1 call on master ledger)."""
    block_tag = "latest" if block_number is None else hex(block_number)
    body = canonical_json(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "eth_getBlockByNumber",
            "params": [block_tag, False],
        }
    )
    try:
        status, raw = metered_post(rpc_url, body)
    except LiveSameBlockCaptureFault:
        raise
    except (httpx.HTTPError, OSError, MalformedRpcResponse) as exc:
        raise LiveSameBlockCaptureFault(
            "pin_block",
            "TransportError",
            type(exc).__name__,
            requests_used=metered_post.requests_used,
        ) from exc

    if status == 429:
        raise LiveSameBlockCaptureFault(
            "pin_block",
            "RateLimited",
            "HTTP 429",
            requests_used=metered_post.requests_used,
        )
    if status != 200:
        raise LiveSameBlockCaptureFault(
            "pin_block",
            "HttpStatus",
            f"HTTP {status}",
            requests_used=metered_post.requests_used,
        )

    try:
        envelope = strict_json_loads(raw)
    except StrictJsonError as exc:
        raise LiveSameBlockCaptureFault(
            "pin_block",
            "MalformedResponse",
            str(exc),
            requests_used=metered_post.requests_used,
        ) from exc

    if (
        not isinstance(envelope, dict)
        or envelope.get("jsonrpc") != "2.0"
        or envelope.get("id") != 1
    ):
        raise LiveSameBlockCaptureFault(
            "pin_block",
            "MalformedResponse",
            "invalid JSON-RPC 2.0 envelope",
            requests_used=metered_post.requests_used,
        )
    if "error" in envelope:
        err = envelope["error"]
        code = err.get("code") if isinstance(err, dict) else None
        raise LiveSameBlockCaptureFault(
            "pin_block",
            "JsonRpcError",
            f"code {code!r}",
            requests_used=metered_post.requests_used,
        )
    if "result" not in envelope:
        raise LiveSameBlockCaptureFault(
            "pin_block",
            "MalformedResponse",
            "missing result",
            requests_used=metered_post.requests_used,
        )

    try:
        header = decode_block_header(envelope["result"])
    except MalformedRpcResponse as exc:
        raise LiveSameBlockCaptureFault(
            "pin_block",
            "MalformedResponse",
            str(exc),
            requests_used=metered_post.requests_used,
        ) from exc

    pinned_num = int(header["block_number"])
    pinned_hash = str(header["block_hash"])
    pinned_parent = str(header["parent_hash"])
    if block_number is not None and pinned_num != block_number:
        raise LiveSameBlockCaptureFault(
            "pin_block",
            "BlockNumberMismatch",
            f"requested block {block_number}, provider returned {pinned_num}",
            requests_used=metered_post.requests_used,
        )
    return pinned_num, pinned_hash, pinned_parent


def capture_live_same_block_four_snapshots(
    *,
    ledger_path: Path,
    evidence_dir: Path,
    rpc_url: str = DEFAULT_RPC_URL,
    block_number: int | None = None,
    words_per_pool: int = DEFAULT_WORDS_PER_POOL,
    max_ticks_per_pool: int = DEFAULT_MAX_TICKS_PER_POOL,
    ekubo_steps: int = DEFAULT_EKUBO_STEPS,
    curve_size_ladder_eth: Sequence[int] = CURVE_DEFAULT_SIZE_LADDER_ETH,
    fluid_size_ladder_eth: Sequence[int] = FLUID_DEFAULT_SIZE_LADDER_ETH,
    max_requests: int = DEFAULT_LIVE_MAX_REQUESTS,
    min_interval_ms: int = DEFAULT_MIN_INTERVAL_MS,
    http_timeout_s: int = DEFAULT_HTTP_TIMEOUT_S,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] | None = None,
    sleep_ms: Callable[[int], None] | None = None,
    perf_counter_ns: Callable[[], int] = time.perf_counter_ns,
) -> dict[str, Any]:
    """Pin ONE block & capture all 4 canonical snapshots at that exact same block/hash."""
    redacted_url = redact_rpc_url(rpc_url)
    curve_ladder = validate_curve_size_ladder_eth(curve_size_ladder_eth)
    fluid_ladder = validate_fluid_size_ladder_eth(fluid_size_ladder_eth)

    if not (LIVE_SAME_BLOCK_WORST_CASE_REQUESTS <= max_requests <= MAX_MAX_REQUESTS):
        raise ValueError(
            f"--max-requests must be in "
            f"{LIVE_SAME_BLOCK_WORST_CASE_REQUESTS}..{MAX_MAX_REQUESTS}, got {max_requests}"
        )
    if not (0 <= min_interval_ms <= MAX_MIN_INTERVAL_MS):
        raise ValueError(f"--min-interval-ms must be in 0..{MAX_MIN_INTERVAL_MS}")
    if not (MIN_HTTP_TIMEOUT_S <= http_timeout_s <= MAX_HTTP_TIMEOUT_S):
        raise ValueError(f"--http-timeout-s must be in {MIN_HTTP_TIMEOUT_S}..{MAX_HTTP_TIMEOUT_S}")
    if not (MIN_WORDS_PER_POOL <= words_per_pool <= MAX_WORDS_PER_POOL):
        raise ValueError(f"--words-per-pool must be in {MIN_WORDS_PER_POOL}..{MAX_WORDS_PER_POOL}")
    if not (MIN_MAX_TICKS_PER_POOL <= max_ticks_per_pool <= MAX_MAX_TICKS_PER_POOL):
        raise ValueError(
            f"--max-ticks-per-pool must be in {MIN_MAX_TICKS_PER_POOL}..{MAX_MAX_TICKS_PER_POOL}"
        )
    if not (MIN_EKUBO_STEPS <= ekubo_steps <= MAX_EKUBO_STEPS):
        raise ValueError(f"--ekubo-steps must be in {MIN_EKUBO_STEPS}..{MAX_EKUBO_STEPS}")
    if block_number is not None and (type(block_number) is not int or block_number < 1):
        raise ValueError("--block-number must be a positive integer")

    _reject_symlink_ancestors(ledger_path, "--ledger-path")
    _reject_symlink_ancestors(evidence_dir, "--evidence-dir")
    if evidence_dir.is_symlink():
        raise ValueError(f"refusing symlink --evidence-dir: {evidence_dir}")
    if evidence_dir.exists() and not evidence_dir.is_dir():
        raise ValueError(f"--evidence-dir must be a directory: {evidence_dir}")

    cl_out = evidence_dir.joinpath("cl_probe.json")
    ws_out = evidence_dir.joinpath("wsteth_pools.json")
    cv_out = evidence_dir.joinpath("curve_venues.json")
    fl_out = evidence_dir.joinpath("fluid_probe.json")
    cl_evidence_dir = evidence_dir.joinpath("cl_probe.evidence")
    sub_ledgers_dir = evidence_dir.joinpath(".substage_ledgers")

    for target_path, lbl in (
        (cl_out, "evidence cl_probe.json"),
        (ws_out, "evidence wsteth_pools.json"),
        (cv_out, "evidence curve_venues.json"),
        (fl_out, "evidence fluid_probe.json"),
    ):
        _preflight_exclusive_output(target_path, lbl)

    for aux_dir, lbl in (
        (cl_evidence_dir, "evidence cl_probe.evidence"),
        (sub_ledgers_dir, "evidence .substage_ledgers"),
    ):
        _reject_symlink_ancestors(aux_dir, lbl)
        if aux_dir.exists() or aux_dir.is_symlink():
            raise FileExistsError(
                f"refusing to overwrite existing evidence path ({lbl}): {aux_dir}"
            )

    # Prepare original master SQLite ledger & verify worst-case headroom BEFORE any I/O.
    policy = BudgetPolicy(
        source=SOURCE_ALIAS,
        max_requests=max_requests,
        min_interval_ms=min_interval_ms,
    )
    _prepare_ledger(ledger_path=ledger_path, policy=policy)

    effective_clock = _wall_ms if clock is None else clock
    effective_sleep = (
        sleep_ms
        if sleep_ms is not None
        else (_noop_sleep_ms if http_post is not None else _sleep_ms)
    )

    def _run_with_transport(inner_post: HttpPost) -> dict[str, Any]:
        metered = _MasterBudgetMeteredPost(
            ledger_path=ledger_path,
            policy=policy,
            inner_post=inner_post,
            clock=effective_clock,
            sleep_ms=effective_sleep,
        )
        metered.require_headroom(LIVE_SAME_BLOCK_WORST_CASE_REQUESTS)

        # Call 1: pin ONE live Ethereum block once.
        pinned_num, pinned_hash, _ = _pin_single_block(
            rpc_url=rpc_url,
            block_number=block_number,
            metered_post=metered,
        )

        evidence_dir.mkdir(parents=True, exist_ok=True)
        sub_ledgers_dir.mkdir(parents=True, exist_ok=False)

        # Stage 1 (4 calls): CL tick-bitmap probe pinned to exact block.
        cl_raw_stage = cl_evidence_dir.joinpath("cl_probe_raw.json")
        cl_probe_doc = run_tick_bitmap_probe(
            cl_raw_stage,
            evidence_dir=cl_evidence_dir,
            rpc_url=rpc_url,
            max_requests=4,
            min_interval_ms=0,
            words_per_venue=words_per_pool,
            max_ticks_per_venue=max_ticks_per_pool,
            ekubo_steps=ekubo_steps,
            use_rust_kernel=False,
            block=pinned_num,
            http_post=metered,
            clock=effective_clock,
            perf_counter_ns=perf_counter_ns,
        )
        if cl_probe_doc.get("fault") is not None:
            raise LiveSameBlockCaptureFault(
                "cl_probe",
                "SubProbeFault",
                str(cl_probe_doc["fault"]),
                requests_used=metered.requests_used,
            )
        cl_blk = cl_probe_doc.get("block")
        if (
            not isinstance(cl_blk, Mapping)
            or cl_blk.get("block_number") != pinned_num
            or cl_blk.get("block_hash") != pinned_hash
        ):
            raise LiveSameBlockCaptureFault(
                "cl_probe",
                "BlockDriftDetected",
                f"cl_probe block ({cl_blk}) != pinned ({pinned_num}, {pinned_hash})",
                requests_used=metered.requests_used,
            )
        cl_bytes = write_exclusive_canonical_json(cl_out, cl_probe_doc, label="cl_probe.json")
        cl_file_sha = sha256_hex(cl_bytes)

        # Stage 2 (4 calls): wstETH pools snapshot pinned to exact same block.
        try:
            wsteth_pools_doc = probe_wsteth_pools_snapshot(
                ledger_path=sub_ledgers_dir.joinpath("wsteth_pools.sqlite3"),
                rpc_url=rpc_url,
                block=pinned_num,
                words_per_pool=words_per_pool,
                max_ticks_per_pool=max_ticks_per_pool,
                ekubo_steps=ekubo_steps,
                max_requests=4,
                min_interval_ms=0,
                http_timeout_s=http_timeout_s,
                http_post=metered,
                clock=effective_clock,
                sleep_ms=_noop_sleep_ms,
            )
        except WstethPoolsProbeFault as exc:
            raise LiveSameBlockCaptureFault(
                "wsteth_pools",
                exc.error_type,
                exc.detail,
                requests_used=metered.requests_used,
            ) from exc
        if (
            wsteth_pools_doc.get("block_number") != pinned_num
            or wsteth_pools_doc.get("block_hash") != pinned_hash
        ):
            raise LiveSameBlockCaptureFault(
                "wsteth_pools",
                "BlockDriftDetected",
                (
                    f"wsteth_pools ({wsteth_pools_doc.get('block_number')}, "
                    f"{wsteth_pools_doc.get('block_hash')}) != pinned ({pinned_num}, {pinned_hash})"
                ),
                requests_used=metered.requests_used,
            )
        ws_bytes = write_exclusive_canonical_json(
            ws_out, wsteth_pools_doc, label="wsteth_pools.json"
        )
        ws_file_sha = sha256_hex(ws_bytes)

        # Stage 3 (3 calls): Curve 4-pool depth probe pinned to exact same block.
        try:
            curve_snap, curve_ev, curve_redacted = probe_live_curve_venues_snapshot(
                ledger_path=sub_ledgers_dir.joinpath("curve_venues.sqlite3"),
                rpc_url=rpc_url,
                block_number=pinned_num,
                size_ladder_eth=curve_ladder,
                max_requests=3,
                min_interval_ms=0,
                http_timeout_s=http_timeout_s,
                http_post=metered,
                clock=effective_clock,
                sleep_ms=_noop_sleep_ms,
            )
        except LiveCurveProbeFault as exc:
            raise LiveSameBlockCaptureFault(
                "curve_venues",
                exc.error_type,
                exc.detail,
                requests_used=metered.requests_used,
            ) from exc
        if (
            curve_snap.get("block_number") != pinned_num
            or curve_snap.get("block_hash") != pinned_hash
        ):
            raise LiveSameBlockCaptureFault(
                "curve_venues",
                "BlockDriftDetected",
                (
                    f"curve_venues ({curve_snap.get('block_number')}, "
                    f"{curve_snap.get('block_hash')}) != pinned ({pinned_num}, {pinned_hash})"
                ),
                requests_used=metered.requests_used,
            )
        curve_venues_doc = build_reth_curve_venues_probe_report(
            snapshot=curve_snap,
            optional_cl_probe=cl_probe_doc,
            optional_wsteth_pools=wsteth_pools_doc,
            capture_mode=CURVE_CAPTURE_MODE_LIVE,
            el_requests_used=len(curve_ev),
            rpc_url_redacted=curve_redacted,
            rpc_evidence=curve_ev,
            cl_probe_file_sha256=cl_file_sha,
            wsteth_pools_file_sha256=ws_file_sha,
        )
        if not verify_reth_curve_venues_probe_report(curve_venues_doc):
            raise LiveSameBlockCaptureFault(
                "curve_venues",
                "VerificationFailed",
                "captured curve_venues report failed fail-closed verification",
                requests_used=metered.requests_used,
            )
        cv_bytes = write_exclusive_canonical_json(
            cv_out, curve_venues_doc, label="curve_venues.json"
        )
        cv_file_sha = sha256_hex(cv_bytes)

        # Stage 4 (2 calls): Fluid Pool #1 probe pinned to exact same block.
        try:
            fluid_snap, fluid_ev, fluid_redacted = probe_live_fluid_wsteth_snapshot(
                ledger_path=sub_ledgers_dir.joinpath("fluid_wsteth.sqlite3"),
                rpc_url=rpc_url,
                block_number=pinned_num,
                size_ladder_eth=fluid_ladder,
                max_requests=2,
                min_interval_ms=0,
                http_timeout_s=http_timeout_s,
                http_post=metered,
                clock=effective_clock,
                sleep_ms=_noop_sleep_ms,
            )
        except LiveFluidProbeFault as exc:
            raise LiveSameBlockCaptureFault(
                "fluid_probe",
                exc.error_type,
                exc.detail,
                requests_used=metered.requests_used,
            ) from exc
        if (
            fluid_snap.get("block_number") != pinned_num
            or fluid_snap.get("block_hash") != pinned_hash
        ):
            raise LiveSameBlockCaptureFault(
                "fluid_probe",
                "BlockDriftDetected",
                (
                    f"fluid_probe ({fluid_snap.get('block_number')}, "
                    f"{fluid_snap.get('block_hash')}) != pinned ({pinned_num}, {pinned_hash})"
                ),
                requests_used=metered.requests_used,
            )
        fluid_probe_doc = build_reth_fluid_wsteth_probe_report(
            snapshot=fluid_snap,
            optional_wsteth_pools=wsteth_pools_doc,
            capture_mode=FLUID_CAPTURE_MODE_LIVE,
            el_requests_used=len(fluid_ev),
            rpc_url_redacted=fluid_redacted,
            rpc_evidence=fluid_ev,
            wsteth_pools_file_sha256=ws_file_sha,
        )
        if not verify_reth_fluid_wsteth_probe_report(fluid_probe_doc):
            raise LiveSameBlockCaptureFault(
                "fluid_probe",
                "VerificationFailed",
                "captured fluid_probe report failed fail-closed verification",
                requests_used=metered.requests_used,
            )
        fl_bytes = write_exclusive_canonical_json(fl_out, fluid_probe_doc, label="fluid_probe.json")
        fl_file_sha = sha256_hex(fl_bytes)

        return {
            "cl_probe": cl_probe_doc,
            "cl_probe_file_sha256": cl_file_sha,
            "wsteth_pools": wsteth_pools_doc,
            "wsteth_pools_file_sha256": ws_file_sha,
            "curve_venues": curve_venues_doc,
            "curve_venues_file_sha256": cv_file_sha,
            "fluid_probe": fluid_probe_doc,
            "fluid_probe_file_sha256": fl_file_sha,
            "pinned_block_number": pinned_num,
            "pinned_block_hash": pinned_hash,
            "rpc_requests_used": metered.requests_used,
            "rpc_url_redacted": redacted_url,
        }

    if http_post is not None:
        return _run_with_transport(http_post)

    with httpx.Client(timeout=http_timeout_s, follow_redirects=False) as client:
        bounded = reth_public.bounded_post(client, MAX_RESPONSE_BYTES, MalformedRpcResponse)
        return _run_with_transport(bounded)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Zero-shared-pool three-deep-pool (Ekubo Direct + UniV4 + Fluid-Curve) 4-strategy "
            "evaluator & EIP-170 Companion-Tx3 architecture verifier "
            "(oasis.reth-tri-deep-fluid-disjoint.v1)."
        ),
        allow_abbrev=False,
    )
    # Mode 1: 0-RPC Offline Mode (4 pinned artifacts).
    parser.add_argument(
        "--cl-probe-json",
        type=Path,
        default=None,
        help="Offline mode: sealed oasis.reth-cl-tick-bitmap-probe.v1 JSON path",
    )
    parser.add_argument(
        "--wsteth-pools-json",
        type=Path,
        default=None,
        help="Offline mode: sealed oasis.reth-wsteth-pools-snapshot.v1 JSON path",
    )
    parser.add_argument(
        "--curve-venues-json",
        type=Path,
        default=None,
        help="Offline mode: sealed oasis.reth-curve-venues-probe.v1 JSON path",
    )
    parser.add_argument(
        "--fluid-probe-json",
        type=Path,
        default=None,
        help="Offline mode: sealed oasis.reth-fluid-wsteth-probe.v1 JSON path",
    )
    # Mode 2: Same-Block Live Capture Mode (USD 0 PublicNode).
    parser.add_argument(
        "--live-same-block",
        action="store_true",
        default=False,
        help=(
            "Live same-block mode (USD 0): pin ONE block once and capture all 4 canonical "
            "snapshots at that exact same block_number and block_hash."
        ),
    )
    parser.add_argument(
        "--block-number",
        type=_pos_int_arg,
        default=None,
        help="Live mode: optional exact Ethereum block number to pin (default: latest)",
    )
    parser.add_argument(
        "--ledger-path",
        type=Path,
        default=None,
        help="Live mode: original SQLite RpcBudget ledger path (reserved before I/O)",
    )
    parser.add_argument(
        "--evidence-dir",
        type=Path,
        default=None,
        help="Live mode: directory to save all 4 captured same-block JSON snapshots exclusively",
    )
    parser.add_argument(
        "--rpc-url",
        type=str,
        default=DEFAULT_RPC_URL,
        help=f"Live mode: plain HTTPS Mainnet JSON-RPC URL (default: {DEFAULT_RPC_URL})",
    )
    parser.add_argument(
        "--max-requests",
        type=_pos_int_arg,
        default=DEFAULT_LIVE_MAX_REQUESTS,
        help=(
            f"Live mode: master ledger RPC request cap "
            f"({LIVE_SAME_BLOCK_WORST_CASE_REQUESTS}..{MAX_MAX_REQUESTS}, "
            f"default: {DEFAULT_LIVE_MAX_REQUESTS})"
        ),
    )
    parser.add_argument(
        "--min-interval-ms",
        type=_nonneg_int_arg,
        default=DEFAULT_MIN_INTERVAL_MS,
        help=(
            f"Live mode: minimum integer ms between RPC requests "
            f"(0..{MAX_MIN_INTERVAL_MS}, default: {DEFAULT_MIN_INTERVAL_MS})"
        ),
    )
    parser.add_argument(
        "--http-timeout-s",
        type=_pos_int_arg,
        default=DEFAULT_HTTP_TIMEOUT_S,
        help=(
            f"Live mode: HTTP timeout in seconds "
            f"({MIN_HTTP_TIMEOUT_S}..{MAX_HTTP_TIMEOUT_S}, default: {DEFAULT_HTTP_TIMEOUT_S})"
        ),
    )
    parser.add_argument(
        "--words-per-pool",
        type=_pos_int_arg,
        default=DEFAULT_WORDS_PER_POOL,
        help=(
            f"Live mode: tickBitmap words per pool ({MIN_WORDS_PER_POOL}..{MAX_WORDS_PER_POOL}, "
            f"default: {DEFAULT_WORDS_PER_POOL})"
        ),
    )
    parser.add_argument(
        "--max-ticks-per-pool",
        type=_pos_int_arg,
        default=DEFAULT_MAX_TICKS_PER_POOL,
        help=(
            f"Live mode: max initialized ticks fetched per pool "
            f"({MIN_MAX_TICKS_PER_POOL}..{MAX_MAX_TICKS_PER_POOL}, "
            f"default: {DEFAULT_MAX_TICKS_PER_POOL})"
        ),
    )
    parser.add_argument(
        "--ekubo-steps",
        type=_pos_int_arg,
        default=DEFAULT_EKUBO_STEPS,
        help=(
            f"Live mode: contiguous Ekubo tick steps ({MIN_EKUBO_STEPS}..{MAX_EKUBO_STEPS}, "
            f"default: {DEFAULT_EKUBO_STEPS})"
        ),
    )
    parser.add_argument(
        "--curve-size-ladder-eth",
        type=_curve_ladder_arg,
        default=None,
        help=(
            "Live mode: comma-separated Curve ETH ladder sizes "
            f"(default: {','.join(str(x) for x in CURVE_DEFAULT_SIZE_LADDER_ETH)})"
        ),
    )
    parser.add_argument(
        "--fluid-size-ladder-eth",
        type=_fluid_ladder_arg,
        default=None,
        help=(
            "Live mode: comma-separated Fluid ETH ladder sizes "
            f"(default: {','.join(str(x) for x in FLUID_DEFAULT_SIZE_LADDER_ETH)})"
        ),
    )
    # Shared 4-strategy evaluation parameters.
    parser.add_argument(
        "--target-curve-pool",
        type=str,
        default=DEFAULT_TARGET_CURVE_POOL_KEY,
        help=f"Target Curve second-leg pool key (default: {DEFAULT_TARGET_CURVE_POOL_KEY})",
    )
    parser.add_argument(
        "--exchange-rate-wad",
        type=_pos_int_arg,
        default=None,
        help="Optional positive integer rETH exchange rate override in WAD (1e18)",
    )
    parser.add_argument(
        "--surge-deposits-eth",
        type=str,
        default=DEFAULT_SURGE_DEPOSITS_ETH_STR,
        help=(
            "Comma-separated positive decimal ETH surge deposits parsed strictly to wei "
            f"(default: {DEFAULT_SURGE_DEPOSITS_ETH_STR})"
        ),
    )
    parser.add_argument(
        "--base-fees-gwei",
        type=str,
        default=DEFAULT_BASE_FEES_GWEI_STR,
        help=(
            "Comma-separated non-negative decimal base fees in Gwei parsed strictly to wei "
            f"(default: {DEFAULT_BASE_FEES_GWEI_STR})"
        ),
    )
    parser.add_argument(
        "--ekubo-0d-gas",
        type=_pos_int_arg,
        default=DEFAULT_EKUBO_0D_GAS,
        help=f"Ekubo Direct 0d tx base gas (default: {DEFAULT_EKUBO_0D_GAS})",
    )
    parser.add_argument(
        "--wsteth-0d-gas",
        type=_pos_int_arg,
        default=DEFAULT_WSTETH_TWO_HOP_0D_GAS,
        help=f"Ekubo ETH/wstETH -> UniV4 tx2 base gas (default: {DEFAULT_WSTETH_TWO_HOP_0D_GAS})",
    )
    parser.add_argument(
        "--curve-wsteth-tx-base-gas",
        type=_pos_int_arg,
        default=DEFAULT_CURVE_WSTETH_TX_BASE_GAS,
        help=f"Ekubo ETH/wstETH -> Curve tx base gas (default: {DEFAULT_CURVE_WSTETH_TX_BASE_GAS})",
    )
    parser.add_argument(
        "--fluid-curve-tx3-base-gas",
        type=_pos_int_arg,
        default=DEFAULT_FLUID_CURVE_TX3_BASE_GAS,
        help=(
            "Conservative Fluid Pool #1 -> Curve tx3 base gas "
            f"(default: {DEFAULT_FLUID_CURVE_TX3_BASE_GAS})"
        ),
    )
    parser.add_argument(
        "--ekubo-per-crossed-tick-gas",
        type=_nonneg_int_arg,
        default=DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
        help=(
            "Optional gas overhead per crossed Ekubo Direct tick "
            f"(default: {DEFAULT_EKUBO_PER_CROSSED_TICK_GAS})"
        ),
    )
    parser.add_argument(
        "--wsteth-per-crossed-tick-gas",
        type=_nonneg_int_arg,
        default=DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
        help=(
            "Optional gas overhead per crossed wstETH route tick "
            f"(default: {DEFAULT_WSTETH_PER_CROSSED_TICK_GAS})"
        ),
    )
    parser.add_argument(
        "--min-dual-leg-reth-wei",
        type=_nonneg_int_arg,
        default=DEFAULT_MIN_DUAL_LEG_RETH_WEI,
        help=(
            f"Optional minimum per-leg rETH floor in wei (default: {DEFAULT_MIN_DUAL_LEG_RETH_WEI})"
        ),
    )
    parser.add_argument(
        "--bribe-share-bps",
        type=_nonneg_int_arg,
        default=DEFAULT_BRIBE_SHARE_BPS,
        help=f"Policy max bribe share in bps of net profit (default: {DEFAULT_BRIBE_SHARE_BPS})",
    )
    parser.add_argument(
        "--split-grid-steps",
        type=_pos_int_arg,
        default=DEFAULT_SPLIT_GRID_STEPS,
        help=(
            f"Split optimizer grid resolution ({MIN_SPLIT_GRID_STEPS}..{MAX_SPLIT_GRID_STEPS}, "
            f"default: {DEFAULT_SPLIT_GRID_STEPS})"
        ),
    )
    parser.add_argument(
        "--min-net-profit-wei",
        type=_nonneg_int_arg,
        default=DEFAULT_MIN_NET_PROFIT_WEI,
        help=(
            "Minimum actionable net profit threshold in wei "
            f"(default: {DEFAULT_MIN_NET_PROFIT_WEI})"
        ),
    )
    parser.add_argument(
        "--max-safe-reserve-utilization-bps",
        type=_pos_int_arg,
        default=DEFAULT_MAX_SAFE_RESERVE_UTILIZATION_BPS,
        help=(
            "Maximum safe Curve rETH reserve utilization cap in bps (1..9000, "
            f"default: {DEFAULT_MAX_SAFE_RESERVE_UTILIZATION_BPS})"
        ),
    )
    parser.add_argument(
        "--max-safe-fluid-capacity-utilization-bps",
        type=_pos_int_arg,
        default=DEFAULT_MAX_SAFE_FLUID_CAPACITY_UTILIZATION_BPS,
        help=(
            "Maximum safe Fluid wstETH capacity utilization cap in bps (1..9000, "
            f"default: {DEFAULT_MAX_SAFE_FLUID_CAPACITY_UTILIZATION_BPS})"
        ),
    )
    parser.add_argument(
        "--min-net-gain-wei-threshold",
        type=_pos_int_arg,
        default=DEFAULT_MIN_NET_GAIN_WEI_THRESHOLD,
        help=(
            "Minimum net profit gain over Incumbent A to trigger architecture evaluation "
            f"(default: {DEFAULT_MIN_NET_GAIN_WEI_THRESHOLD})"
        ),
    )
    parser.add_argument(
        "--min-fluid-gain-over-c-wei",
        type=_pos_int_arg,
        default=DEFAULT_MIN_FLUID_GAIN_OVER_C_WEI,
        help=(
            "Minimum Candidate D net gain over Candidate C to justify Fluid first-hop "
            f"(default: {DEFAULT_MIN_FLUID_GAIN_OVER_C_WEI})"
        ),
    )
    parser.add_argument(
        "--verdict-min-surge-eth",
        type=str,
        default="28",
        help="Minimum qualifying surge deposit in ETH for architecture verdict (default: 28)",
    )
    parser.add_argument(
        "--eip170-remaining-bytes",
        type=_nonneg_int_arg,
        default=EIP170_EXECUTOR_REMAINING_BYTES,
        help=(
            "Remaining EIP-170 bytecode headroom on OasisAtomicRethBurnExecutor "
            f"(default: {EIP170_EXECUTOR_REMAINING_BYTES})"
        ),
    )
    parser.add_argument(
        "--estimated-curve-adapter-bytes",
        type=_pos_int_arg,
        default=ESTIMATED_CURVE_ADAPTER_BYTES,
        help=(
            "Estimated bytecode footprint for Curve second-leg adapter "
            f"(default: {ESTIMATED_CURVE_ADAPTER_BYTES})"
        ),
    )
    parser.add_argument(
        "--estimated-fluid-adapter-bytes",
        type=_pos_int_arg,
        default=ESTIMATED_FLUID_ADAPTER_BYTES,
        help=(
            "Estimated bytecode footprint for Fluid first-hop adapter "
            f"(default: {ESTIMATED_FLUID_ADAPTER_BYTES})"
        ),
    )
    parser.add_argument(
        "--monolithic-safe-margin-floor-bytes",
        type=_nonneg_int_arg,
        default=MONOLITHIC_SAFE_MARGIN_FLOOR_BYTES,
        help=(
            "Minimum safe post-adapter EIP-170 headroom floor in bytes "
            f"(default: {MONOLITHIC_SAFE_MARGIN_FLOOR_BYTES})"
        ),
    )
    parser.add_argument(
        "--companion-eip170-budget-bytes",
        type=_pos_int_arg,
        default=COMPANION_EIP170_BUDGET_BYTES,
        help=(
            "EIP-170 bytecode budget for dedicated Companion-Tx3 contract "
            f"(default: {COMPANION_EIP170_BUDGET_BYTES})"
        ),
    )
    parser.add_argument(
        "--estimated-companion-bytecode-bytes",
        type=_pos_int_arg,
        default=ESTIMATED_COMPANION_BYTECODE_BYTES,
        help=(
            "Estimated total bytecode size of dedicated Companion-Tx3 Fluid+Curve burn contract "
            f"(default: {ESTIMATED_COMPANION_BYTECODE_BYTES})"
        ),
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        required=True,
        help="New output path for sealed canonical JSON report (refuses symlinks and overwrites)",
    )
    parser.add_argument(
        "--output-md",
        type=Path,
        default=None,
        help="Optional new output path for pure-integer Markdown report",
    )
    return parser


def _validate_mode_and_paths(args: argparse.Namespace) -> bool:
    """Validate mutually exclusive offline vs live-same-block modes & preflight all outputs."""
    is_live = bool(args.live_same_block)
    offline_args = (
        args.cl_probe_json,
        args.wsteth_pools_json,
        args.curve_venues_json,
        args.fluid_probe_json,
    )
    has_any_offline = any(p is not None for p in offline_args)
    has_all_offline = all(p is not None for p in offline_args)

    if is_live and has_any_offline:
        raise ValueError("cannot combine --live-same-block with offline --*-json artifact flags")
    if not is_live and not has_all_offline:
        raise ValueError(
            "offline mode requires all four of --cl-probe-json, --wsteth-pools-json, "
            "--curve-venues-json, and --fluid-probe-json (or pass --live-same-block)"
        )

    output_entries: list[tuple[Path, str]] = [(args.output_json, "--output-json")]
    if args.output_md is not None:
        output_entries.append((args.output_md, "--output-md"))

    protected_inputs: set[Path] = set()
    if is_live:
        if args.ledger_path is None or args.evidence_dir is None:
            raise ValueError("--live-same-block requires both --ledger-path and --evidence-dir")
        redact_rpc_url(str(args.rpc_url))
        _reject_symlink_ancestors(args.ledger_path, "--ledger-path")
        _reject_symlink_ancestors(args.evidence_dir, "--evidence-dir")
        protected_inputs.add(args.ledger_path.resolve(strict=False))
        output_entries.extend(
            (args.evidence_dir.joinpath(snap_name), f"evidence {snap_name}")
            for snap_name in (
                "cl_probe.json",
                "wsteth_pools.json",
                "curve_venues.json",
                "fluid_probe.json",
            )
        )
    else:
        if (
            args.ledger_path is not None
            or args.evidence_dir is not None
            or args.block_number is not None
            or args.curve_size_ladder_eth is not None
            or args.fluid_size_ladder_eth is not None
        ):
            raise ValueError(
                "--ledger-path, --evidence-dir, --block-number, --curve-size-ladder-eth, and "
                "--fluid-size-ladder-eth are only valid with --live-same-block"
            )
        for path in offline_args:
            if path is not None:
                protected_inputs.add(path.resolve(strict=False))

    seen_outputs: set[Path] = set()
    for out_path, label in output_entries:
        _preflight_exclusive_output(out_path, label)
        resolved = out_path.resolve(strict=False)
        if resolved in protected_inputs:
            raise ValueError(f"{label} aliases an input or ledger path: {out_path}")
        if resolved in seen_outputs:
            raise ValueError(f"{label} collides with another output path: {out_path}")
        seen_outputs.add(resolved)

    return is_live


def execute_cli(
    args: argparse.Namespace,
    *,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] | None = None,
    sleep_ms: Callable[[int], None] | None = None,
    perf_counter_ns: Callable[[], int] = time.perf_counter_ns,
) -> dict[str, Any]:
    """Validate inputs, run offline or live-same-block 4-strategy evaluation, self-verify, write."""
    is_live = _validate_mode_and_paths(args)

    surge_deposits_eth_wei = parse_surge_deposits_eth(args.surge_deposits_eth)
    base_fees_wei = parse_decimal_sweep(args.base_fees_gwei, decimals=9, name="--base-fees-gwei")
    verdict_min_surge_eth_wei = parse_decimal_scaled_int(
        args.verdict_min_surge_eth, decimals=18, name="--verdict-min-surge-eth"
    )
    if verdict_min_surge_eth_wei <= 0:
        raise ValueError("--verdict-min-surge-eth must be positive")

    if is_live:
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
        captured = capture_live_same_block_four_snapshots(
            ledger_path=args.ledger_path,
            evidence_dir=args.evidence_dir,
            rpc_url=str(args.rpc_url),
            block_number=args.block_number,
            words_per_pool=int(args.words_per_pool),
            max_ticks_per_pool=int(args.max_ticks_per_pool),
            ekubo_steps=int(args.ekubo_steps),
            curve_size_ladder_eth=curve_ladder,
            fluid_size_ladder_eth=fluid_ladder,
            max_requests=int(args.max_requests),
            min_interval_ms=int(args.min_interval_ms),
            http_timeout_s=int(args.http_timeout_s),
            http_post=http_post,
            clock=clock,
            sleep_ms=sleep_ms,
            perf_counter_ns=perf_counter_ns,
        )
        cl_probe_doc = captured["cl_probe"]
        cl_probe_sha = captured["cl_probe_file_sha256"]
        wsteth_pools_doc = captured["wsteth_pools"]
        wsteth_pools_sha = captured["wsteth_pools_file_sha256"]
        curve_venues_doc = captured["curve_venues"]
        curve_venues_sha = captured["curve_venues_file_sha256"]
        fluid_probe_doc = captured["fluid_probe"]
        fluid_probe_sha = captured["fluid_probe_file_sha256"]
        capture_mode = CAPTURE_MODE_LIVE_SAME_BLOCK
        rpc_requests_used = int(captured["rpc_requests_used"])
        rpc_url_redacted: str | None = str(captured["rpc_url_redacted"])
        pinned_block_number: int | None = int(captured["pinned_block_number"])
        pinned_block_hash: str | None = str(captured["pinned_block_hash"])
    else:
        cl_probe_doc, cl_probe_sha = _load_strict_regular_json(
            args.cl_probe_json, "--cl-probe-json"
        )
        wsteth_pools_doc, wsteth_pools_sha = _load_strict_regular_json(
            args.wsteth_pools_json, "--wsteth-pools-json"
        )
        curve_venues_doc, curve_venues_sha = _load_strict_regular_json(
            args.curve_venues_json, "--curve-venues-json"
        )
        fluid_probe_doc, fluid_probe_sha = _load_strict_regular_json(
            args.fluid_probe_json, "--fluid-probe-json"
        )
        capture_mode = CAPTURE_MODE_OFFLINE
        rpc_requests_used = 0
        rpc_url_redacted = None
        pinned_block_number = None
        pinned_block_hash = None

    report = evaluate_reth_tri_deep_fluid_disjoint(
        cl_probe=cl_probe_doc,
        wsteth_pools=wsteth_pools_doc,
        curve_venues=curve_venues_doc,
        fluid_probe=fluid_probe_doc,
        capture_mode=capture_mode,
        rpc_requests_used=rpc_requests_used,
        rpc_url_redacted=rpc_url_redacted,
        pinned_block_number=pinned_block_number,
        pinned_block_hash=pinned_block_hash,
        target_curve_pool_key=args.target_curve_pool,
        exchange_rate_wad_override=args.exchange_rate_wad,
        surge_deposits_eth_wei=surge_deposits_eth_wei,
        base_fees_wei=base_fees_wei,
        ekubo_0d_gas=args.ekubo_0d_gas,
        wsteth_two_hop_0d_gas=args.wsteth_0d_gas,
        curve_wsteth_tx_base_gas=args.curve_wsteth_tx_base_gas,
        fluid_curve_tx3_base_gas=args.fluid_curve_tx3_base_gas,
        ekubo_per_crossed_tick_gas=args.ekubo_per_crossed_tick_gas,
        wsteth_per_crossed_tick_gas=args.wsteth_per_crossed_tick_gas,
        min_dual_leg_reth_wei=args.min_dual_leg_reth_wei,
        bribe_share_bps=args.bribe_share_bps,
        split_grid_steps=args.split_grid_steps,
        min_net_profit_wei=args.min_net_profit_wei,
        max_safe_reserve_utilization_bps=args.max_safe_reserve_utilization_bps,
        max_safe_fluid_capacity_utilization_bps=args.max_safe_fluid_capacity_utilization_bps,
        min_net_gain_wei_threshold=args.min_net_gain_wei_threshold,
        min_fluid_gain_over_c_wei=args.min_fluid_gain_over_c_wei,
        verdict_min_surge_eth_wei=verdict_min_surge_eth_wei,
        eip170_executor_remaining_bytes=args.eip170_remaining_bytes,
        estimated_curve_adapter_bytes=args.estimated_curve_adapter_bytes,
        estimated_fluid_adapter_bytes=args.estimated_fluid_adapter_bytes,
        monolithic_safe_margin_floor_bytes=args.monolithic_safe_margin_floor_bytes,
        companion_eip170_budget_bytes=args.companion_eip170_budget_bytes,
        estimated_companion_bytecode_bytes=args.estimated_companion_bytecode_bytes,
        verify_input_sha256=True,
        cl_probe_file_sha256=cl_probe_sha,
        wsteth_pools_file_sha256=wsteth_pools_sha,
        curve_venues_file_sha256=curve_venues_sha,
        fluid_probe_file_sha256=fluid_probe_sha,
    )

    if not verify_reth_tri_deep_fluid_disjoint_report(report):
        raise RuntimeError(
            "internal self-verification failed for tri-deep Fluid-disjoint evaluation report"
        )

    md_content: str | None = None
    if args.output_md is not None:
        md_content = render_reth_tri_deep_fluid_disjoint_markdown(report)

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
    except LiveSameBlockCaptureFault as exc:
        print(f"live same-block capture fault: {exc}", file=sys.stderr)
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
        "capture_mode": report["provenance"]["capture_mode"],
        "rpc_requests_used": report["provenance"]["rpc_requests_used"],
        "report_sha256": report["report_sha256"],
        "rpc_cost_usd_micros": report["rpc_cost_usd_micros"],
        "shadow_only": report["shadow_only"],
        "observation_only": report["observation_only"],
        "execution_eligible": report["execution_eligible"],
        "release_permitted": report["release_permitted"],
        "promotion_evaluated": report["promotion_evaluated"],
        "counts_toward_direct_5bps_gate": report["counts_toward_direct_5bps_gate"],
        "same_block_all_four": report["provenance"]["same_block_all_four"],
        "max_block_drift": report["provenance"]["max_block_drift"],
        "pool_disjointness_proof": {
            "candidate_d_disjoint_pools_verified": report["pool_disjointness_proof"][
                "candidate_d_disjoint_pools_verified"
            ],
            "candidate_d_unique_pool_count": report["pool_disjointness_proof"][
                "candidate_d_unique_pool_count"
            ],
            "candidate_d_shared_pool_count": report["pool_disjointness_proof"][
                "candidate_d_shared_pool_count"
            ],
        },
        "eip170_architecture_verdict": report["eip170_architecture_verdict"],
        "summary": report["summary"],
    }
    print(canonical_json(stdout_summary).decode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
