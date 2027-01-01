#!/usr/bin/env python3
"""Read-only Unified 6-Call (USD 0) Saturn-1 CL + EL Joint Rolling Time-Series Watcher CLI.

Supports TWO clean, mutually exclusive, observation-only modes:

1. **Offline composition mode** (0 RPC, ``rpc_cost_usd_micros: 0``):
   ``--cl-watcher-json <cl.json> --el-watch-json <el.json>
   [--prior-joint-watch-json <prev.json>] --output-json <out.json> [--output-md <out.md>]``
2. **Live 6-Call USD 0 Joint Refresh mode** (strictly bounded free PublicNode Beacon + EL calls
   via separate original SQLite ``RpcBudget`` ledgers, zero retries on HTTP error/429,
   ``rpc_cost_usd_micros: 0``):
   ``--live-joint --baseline-exit-unlocks-json <wave49.json> --baseline-calendar-json <t0.json>
   --evidence-dir <dir> --beacon-ledger-path <beacon.sqlite3> --el-ledger-path <el.sqlite3>
   [--prior-joint-watch-json <prev_joint.json>] [--prior-el-watch-json <prev_el.json>]
   --output-json <out.json> [--output-md <out.md>]``:
   - Step 1: Runs the live CL unlock watcher (typically ``4`` free PublicNode Beacon calls),
     writing ``cl_evidence/beacon_countdown.json``, ``cl_evidence/current_calendar.json``, and
     ``cl_watcher.json`` exclusively inside ``--evidence-dir``.
   - Step 2: Runs the live EL balance watch (strictly ``2`` free PublicNode Mainnet EL calls:
     ``eth_getBlockByNumber`` + ``Multicall3.aggregate3`` ``eth_call``) joined to
     ``<evidence-dir>/cl_watcher.json`` (and optional ``--prior-el-watch-json``), writing
     ``el_snapshot.json`` and ``el_watch.json`` exclusively inside ``--evidence-dir``.
   - Step 3: Composes and seals ``oasis.reth-saturn-joint-watch.v1`` (including optional rolling
     ``--prior-joint-watch-json`` chain) and atomically publishes ``--output-json`` and optional
     ``--output-md`` via ``O_CREAT | O_EXCL | O_NOFOLLOW`` staging + ``os.link``.

Hard safety invariants:
- ZERO private keys, ZERO signing, ZERO broadcasts, ZERO paid RPC, NEVER reads ``.env``.
- 100% pure Python ``int`` accounting (ZERO ``float``, ZERO ``assert``, ZERO true-division ``/``).
- Separate original SQLite ``RpcBudget`` ledgers for Beacon and EL reserved BEFORE network I/O
  and never refunded; zero retries on HTTP 429, non-200 HTTP, JSON-RPC error, transport error,
  chain-ID mismatch, or reorg/parent-hash drift.
- Exclusive atomic output writes refusing symlinks, symlink ancestors, input/output aliasing,
  and pre-existing files.
- Permanently locks ``execution_eligible: false``, ``release_permitted: false``,
  ``promotion_evaluated: false``, ``counts_toward_direct_5bps_gate: false``,
  ``shadow_only: true``, ``observation_only: true``, and ``rpc_cost_usd_micros: 0``.
"""

import argparse
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final

# Keep the direct script entry point usable outside the repository working directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.fastpath.reth_saturn_el_balance_watch import (
    DEFAULT_CL_APPROACHING_WINDOW_S,
    DEFAULT_CREDIT_ALERT_THRESHOLD_WEI,
    DEFAULT_DEPOSIT_POOL_SURGE_THRESHOLD_WEI,
    DEFAULT_EARLY_UNLOCK_TRIGGER_THRESHOLD_WEI,
    LIVE_EL_EXPECTED_REQUESTS,
    LIVE_EL_ROCKET_STORAGE_EXPECTED_REQUESTS,
    MAX_CL_APPROACHING_WINDOW_S,
    MAX_LIVE_EL_REQUESTS,
    MAX_THRESHOLD_WEI,
    MIN_LIVE_EL_REQUESTS,
    verify_saturn_el_balance_watch_report,
)
from oasis_agent.fastpath.reth_saturn_joint_watch import (
    CAPTURE_MODE_LIVE_JOINT_REFRESH,
    CAPTURE_MODE_OFFLINE_COMPOSITION,
    DEFAULT_MAX_HISTORY_TICKS,
    MAX_HISTORY_TICKS,
    MAX_LIVE_BEACON_REQUESTS,
    MIN_HISTORY_TICKS,
    MIN_LIVE_BEACON_REQUESTS,
    StrictJsonError,
    build_saturn_joint_watch_report,
    render_saturn_joint_watch_markdown,
    strict_json_loads,
    verify_saturn_joint_watch_against_inputs,
    verify_saturn_joint_watch_report,
)
from oasis_agent.fastpath.reth_saturn_unlock_calendar import (
    verify_saturn_exit_unlock_input,
    verify_saturn_unlock_calendar_report,
)
from oasis_agent.fastpath.reth_saturn_unlock_watcher import (
    verify_saturn_unlock_watcher_report,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts import probe_reth_beacon_unlock_countdown as beacon_probe
from scripts import run_reth_saturn_el_balance_watch as el_watch_cli
from scripts import run_reth_saturn_unlock_watcher as cl_watcher_cli

DEFAULT_BEACON_URL: Final[str] = beacon_probe.DEFAULT_BEACON_URL
DEFAULT_EL_RPC_URL: Final[str] = el_watch_cli.DEFAULT_RPC_URL
DEFAULT_MAX_BEACON_REQUESTS: Final[int] = MAX_LIVE_BEACON_REQUESTS
DEFAULT_MAX_EL_REQUESTS: Final[int] = el_watch_cli.DEFAULT_MAX_REQUESTS
DEFAULT_MIN_INTERVAL_MS: Final[int] = beacon_probe.DEFAULT_MIN_INTERVAL_MS
MAX_MIN_INTERVAL_MS: Final[int] = beacon_probe.MAX_MIN_INTERVAL_MS
DEFAULT_HTTP_TIMEOUT_S: Final[int] = beacon_probe.DEFAULT_HTTP_TIMEOUT_S
MIN_HTTP_TIMEOUT_S: Final[int] = beacon_probe.MIN_HTTP_TIMEOUT_S
MAX_HTTP_TIMEOUT_S: Final[int] = beacon_probe.MAX_HTTP_TIMEOUT_S
DEFAULT_STATE_ID: Final[str] = beacon_probe.DEFAULT_STATE_ID
DEFAULT_VALIDATOR_BATCH_SIZE: Final[int] = beacon_probe.DEFAULT_VALIDATOR_BATCH_SIZE
MIN_VALIDATOR_BATCH_SIZE: Final[int] = beacon_probe.MIN_VALIDATOR_BATCH_SIZE
MAX_VALIDATOR_BATCH_SIZE: Final[int] = beacon_probe.MAX_VALIDATOR_BATCH_SIZE
DEFAULT_HORIZON_THRESHOLDS_CSV: Final[str] = cl_watcher_cli.DEFAULT_HORIZON_THRESHOLDS_CSV
MAX_INPUT_FILE_BYTES: Final[int] = 32 * 1024 * 1024
_EXCLUSIVE_STAGE_ATTEMPTS: Final[int] = 16

HttpRequest = beacon_probe.HttpRequest
HttpPost = el_watch_cli.HttpPost


class LiveJointRefreshFault(RuntimeError):
    """Fail-closed single-shot stop fault during live 6-call USD 0 joint refresh."""

    def __init__(self, stage: str, error_type: str, detail: str) -> None:
        super().__init__(f"{stage}: {error_type}: {detail}")
        self.stage = stage
        self.error_type = error_type
        self.detail = detail


def _nonneg_int_arg(text: str) -> int:
    if not text or not text.isdigit() or not text.isascii():
        raise argparse.ArgumentTypeError(f"expected non-negative base-10 integer, got {text!r}")
    return int(text, 10)


def _pos_int_arg(text: str) -> int:
    value = _nonneg_int_arg(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"expected positive base-10 integer, got {text!r}")
    return value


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
    """Atomically write bytes using O_CREAT | O_EXCL | O_NOFOLLOW staging + os.link publish."""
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
        candidate = parent.joinpath(f".tmp-saturn-joint-{nonce}{suffix}")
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


def write_exclusive_canonical_json(out_path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write canonical JSON (0644) to a new path; refuse symlinks and overwrites."""
    encoded = canonical_json(payload) + b"\n"
    _write_exclusive_bytes(out_path, encoded, label="--output-json", suffix=".json")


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


def _preflight_existing_ledgers(
    *,
    beacon_ledger_path: Path,
    max_beacon_requests: int,
    el_ledger_path: Path,
    max_el_requests: int,
    min_interval_ms: int,
    expected_beacon_requests: int,
    expected_el_requests: int = LIVE_EL_EXPECTED_REQUESTS,
) -> None:
    """Check existing SQLite ledgers read-only BEFORE any network I/O so partial runs fail fast."""
    if beacon_ledger_path.exists():
        if beacon_ledger_path.is_symlink() or not beacon_ledger_path.is_file():
            raise ValueError(f"--beacon-ledger-path must be a regular file: {beacon_ledger_path}")
        b_policy = BudgetPolicy(
            source=beacon_probe.SOURCE_ALIAS,
            max_requests=max_beacon_requests,
            min_interval_ms=min_interval_ms,
        )
        with RpcBudget(beacon_ledger_path, (b_policy,), read_only=True) as budget:
            used = budget.counts()[beacon_probe.SOURCE_ALIAS]
        remaining = max_beacon_requests - used
        if remaining < expected_beacon_requests:
            raise LiveJointRefreshFault(
                "preflight_beacon_budget",
                "BudgetRefused",
                f"remaining Beacon ledger quota ({remaining}) below required "
                f"({expected_beacon_requests})",
            )

    if el_ledger_path.exists():
        if el_ledger_path.is_symlink() or not el_ledger_path.is_file():
            raise ValueError(f"--el-ledger-path must be a regular file: {el_ledger_path}")
        e_policy = BudgetPolicy(
            source=el_watch_cli.SOURCE_ALIAS,
            max_requests=max_el_requests,
            min_interval_ms=min_interval_ms,
        )
        with RpcBudget(el_ledger_path, (e_policy,), read_only=True) as budget:
            used = budget.counts()[el_watch_cli.SOURCE_ALIAS]
        remaining = max_el_requests - used
        if remaining < expected_el_requests:
            raise LiveJointRefreshFault(
                "preflight_el_budget",
                "BudgetRefused",
                f"remaining EL ledger quota ({remaining}) below required ({expected_el_requests})",
            )


def _compute_expected_beacon_requests(
    exit_doc: Mapping[str, Any],
    *,
    validator_batch_size: int,
) -> int:
    """Compute exact Beacon API requests needed: genesis + header + ceil(pubkeys / batch_size)."""
    pubkeys: set[str] = set()
    for row in exit_doc["watched_megapools"]:
        for val in row["exiting_validators"]:
            pk = val.get("pubkey_hex")
            if isinstance(pk, str):
                pubkeys.add(pk)
    if not pubkeys:
        return 2
    batches = (len(pubkeys) + validator_batch_size - 1) // validator_batch_size
    return 2 + batches


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only Unified 6-Call (USD 0) Saturn-1 CL + EL Joint Rolling Time-Series Watcher "
            "(oasis.reth-saturn-joint-watch.v1)."
        ),
        allow_abbrev=False,
    )
    # Mode 1: Offline composition mode (0 RPC).
    parser.add_argument(
        "--cl-watcher-json",
        type=Path,
        default=None,
        help="Offline mode: path to verified oasis.reth-saturn-unlock-watcher.v1 JSON.",
    )
    parser.add_argument(
        "--el-watch-json",
        type=Path,
        default=None,
        help="Offline mode: path to verified oasis.reth-saturn-el-balance-watch.v1 JSON.",
    )
    # Mode 2: Live 6-Call (or 7-Call with --resolve-rocket-storage) USD 0 Joint Refresh mode.
    parser.add_argument(
        "--live-joint",
        action="store_true",
        default=False,
        help=(
            "Live 6-call USD 0 joint refresh mode (7-call with --resolve-rocket-storage): "
            "Step 1 live CL watcher (4 Beacon calls) -> Step 2 live EL balance watch "
            "(2 Multicall3 EL calls, or 3 with RocketStorage) -> Step 3 sealed joint report."
        ),
    )
    parser.add_argument(
        "--resolve-rocket-storage",
        action="store_true",
        default=False,
        help=(
            "Live mode opt-in (7 free calls total: 4 Beacon + 3 EL, USD 0): dynamically resolve "
            "active rocketDepositPool via RocketStorage in Step 2 and propagate "
            "burnable_collateral_audit into the sealed joint watch report."
        ),
    )
    parser.add_argument(
        "--baseline-exit-unlocks-json",
        type=Path,
        default=None,
        help="Live mode: path to sealed Wave 49 oasis.reth-saturn-exit-unlock-probe.v1 JSON.",
    )
    parser.add_argument(
        "--baseline-calendar-json",
        type=Path,
        default=None,
        help="Live mode: path to earlier sealed oasis.reth-saturn-unlock-calendar.v1 JSON (t0).",
    )
    parser.add_argument(
        "--prior-el-watch-json",
        type=Path,
        default=None,
        help=(
            "Live mode: optional prior sealed oasis.reth-saturn-el-balance-watch.v1 JSON "
            "forwarded to Step 2 EL balance watch."
        ),
    )
    parser.add_argument(
        "--evidence-dir",
        type=Path,
        default=None,
        help=(
            "Live mode: directory where cl_evidence/, cl_watcher.json, el_snapshot.json, and "
            "el_watch.json are written exclusively."
        ),
    )
    parser.add_argument(
        "--beacon-ledger-path",
        type=Path,
        default=None,
        help="Live mode: original SQLite RpcBudget ledger path for Beacon API calls.",
    )
    parser.add_argument(
        "--el-ledger-path",
        type=Path,
        default=None,
        help="Live mode: original SQLite RpcBudget ledger path for EL JSON-RPC calls.",
    )
    parser.add_argument(
        "--beacon-url",
        type=str,
        default=DEFAULT_BEACON_URL,
        help=f"Live mode: plain HTTPS Mainnet Beacon REST API URL (default: {DEFAULT_BEACON_URL}).",
    )
    parser.add_argument(
        "--el-rpc-url",
        type=str,
        default=DEFAULT_EL_RPC_URL,
        help=f"Live mode: plain HTTPS Mainnet EL JSON-RPC URL (default: {DEFAULT_EL_RPC_URL}).",
    )
    parser.add_argument(
        "--state-id",
        choices=("finalized", "head"),
        default=DEFAULT_STATE_ID,
        help=f"Live mode: Beacon state identifier (default: {DEFAULT_STATE_ID}).",
    )
    parser.add_argument(
        "--validator-batch-size",
        type=_pos_int_arg,
        default=DEFAULT_VALIDATOR_BATCH_SIZE,
        help=(
            f"Live mode: validator pubkeys per Beacon POST batch "
            f"({MIN_VALIDATOR_BATCH_SIZE}..{MAX_VALIDATOR_BATCH_SIZE}, "
            f"default: {DEFAULT_VALIDATOR_BATCH_SIZE})."
        ),
    )
    parser.add_argument(
        "--max-beacon-requests",
        type=_pos_int_arg,
        default=DEFAULT_MAX_BEACON_REQUESTS,
        help=(
            f"Live mode: strict free Beacon API request cap "
            f"({MIN_LIVE_BEACON_REQUESTS}..{MAX_LIVE_BEACON_REQUESTS}, "
            f"default: {DEFAULT_MAX_BEACON_REQUESTS})."
        ),
    )
    parser.add_argument(
        "--max-el-requests",
        type=_pos_int_arg,
        default=DEFAULT_MAX_EL_REQUESTS,
        help=(
            f"Live mode: strict free EL JSON-RPC request cap "
            f"({MIN_LIVE_EL_REQUESTS}..{MAX_LIVE_EL_REQUESTS}, "
            f"default: {DEFAULT_MAX_EL_REQUESTS})."
        ),
    )
    parser.add_argument(
        "--min-interval-ms",
        type=_nonneg_int_arg,
        default=DEFAULT_MIN_INTERVAL_MS,
        help=(
            f"Live mode: minimum integer ms between requests "
            f"(0..{MAX_MIN_INTERVAL_MS}, default: {DEFAULT_MIN_INTERVAL_MS})."
        ),
    )
    parser.add_argument(
        "--http-timeout-s",
        type=_pos_int_arg,
        default=DEFAULT_HTTP_TIMEOUT_S,
        help=(
            f"Live mode: HTTP timeout in seconds "
            f"({MIN_HTTP_TIMEOUT_S}..{MAX_HTTP_TIMEOUT_S}, default: {DEFAULT_HTTP_TIMEOUT_S})."
        ),
    )
    parser.add_argument(
        "--horizon-thresholds-s",
        type=str,
        default=DEFAULT_HORIZON_THRESHOLDS_CSV,
        help=(
            "Live mode: comma-separated strictly descending countdown horizon thresholds in "
            f"seconds (default: {DEFAULT_HORIZON_THRESHOLDS_CSV})."
        ),
    )
    parser.add_argument(
        "--observed-wall-elapsed-s",
        type=_nonneg_int_arg,
        default=None,
        help="Live mode: optional observed wall-clock elapsed seconds for CL watcher.",
    )
    # Optional EL baseline scalars & thresholds for live mode.
    parser.add_argument(
        "--baseline-deposit-pool-balance-wei",
        type=_nonneg_int_arg,
        default=None,
        help="Live mode: optional baseline RocketDepositPool balance in wei.",
    )
    parser.add_argument(
        "--baseline-deposit-pool-excess-wei",
        type=_nonneg_int_arg,
        default=None,
        help="Live mode: optional baseline RocketDepositPool excess balance in wei.",
    )
    parser.add_argument(
        "--baseline-reth-exchange-rate-wad",
        type=_pos_int_arg,
        default=None,
        help="Live mode: optional baseline rETH exchange rate in WAD (1e18).",
    )
    parser.add_argument(
        "--credit-alert-threshold-wei",
        type=_pos_int_arg,
        default=DEFAULT_CREDIT_ALERT_THRESHOLD_WEI,
        help=(
            "Live mode: per-Megapool credit/distribution threshold in wei "
            f"(default: {DEFAULT_CREDIT_ALERT_THRESHOLD_WEI})."
        ),
    )
    parser.add_argument(
        "--deposit-pool-surge-threshold-wei",
        type=_pos_int_arg,
        default=DEFAULT_DEPOSIT_POOL_SURGE_THRESHOLD_WEI,
        help=(
            "Live mode: RocketDepositPool surge threshold in wei "
            f"(default: {DEFAULT_DEPOSIT_POOL_SURGE_THRESHOLD_WEI})."
        ),
    )
    parser.add_argument(
        "--early-unlock-trigger-threshold-wei",
        type=_pos_int_arg,
        default=DEFAULT_EARLY_UNLOCK_TRIGGER_THRESHOLD_WEI,
        help=(
            "Live mode: early unlock shadow trigger threshold in wei "
            f"(default: {DEFAULT_EARLY_UNLOCK_TRIGGER_THRESHOLD_WEI})."
        ),
    )
    parser.add_argument(
        "--cl-approaching-window-s",
        type=_nonneg_int_arg,
        default=DEFAULT_CL_APPROACHING_WINDOW_S,
        help=(
            f"Live mode: CL approaching window threshold in seconds "
            f"(0..{MAX_CL_APPROACHING_WINDOW_S}, default: {DEFAULT_CL_APPROACHING_WINDOW_S})."
        ),
    )
    # Shared rolling chain, parameters, and outputs.
    parser.add_argument(
        "--prior-joint-watch-json",
        type=Path,
        default=None,
        help=(
            "Optional prior sealed oasis.reth-saturn-joint-watch.v1 JSON for monotonic "
            "multi-tick rolling history & cumulative delta tracking."
        ),
    )
    parser.add_argument(
        "--max-history-ticks",
        type=_pos_int_arg,
        default=DEFAULT_MAX_HISTORY_TICKS,
        help=(
            f"Maximum retained entries in rolling_history "
            f"({MIN_HISTORY_TICKS}..{MAX_HISTORY_TICKS}, default: {DEFAULT_MAX_HISTORY_TICKS})."
        ),
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        required=True,
        help="New output path for sealed canonical JSON joint report (refuses overwrites).",
    )
    parser.add_argument(
        "--output-md",
        type=Path,
        default=None,
        help="Optional new output path for deterministic zero-float Markdown joint report.",
    )
    return parser


def _validate_mode_and_paths(args: argparse.Namespace) -> bool:
    """Validate mutually exclusive modes, bounds, and preflight ALL outputs before any I/O."""
    is_live = bool(args.live_joint)
    has_offline = args.cl_watcher_json is not None or args.el_watch_json is not None

    if is_live and has_offline:
        raise ValueError("cannot combine --live-joint with --cl-watcher-json or --el-watch-json")
    if not is_live and (args.cl_watcher_json is None or args.el_watch_json is None):
        raise ValueError(
            "must specify either (--cl-watcher-json and --el-watch-json) for offline mode, "
            "or --live-joint for live 6-call refresh mode"
        )

    if not (MIN_HISTORY_TICKS <= int(args.max_history_ticks) <= MAX_HISTORY_TICKS):
        raise ValueError(
            f"--max-history-ticks must be in {MIN_HISTORY_TICKS}..{MAX_HISTORY_TICKS}, "
            f"got {args.max_history_ticks}"
        )

    input_paths: set[Path] = set()
    if args.prior_joint_watch_json is not None:
        input_paths.add(args.prior_joint_watch_json.resolve(strict=False))

    output_paths: list[tuple[Path, str]] = [(args.output_json, "--output-json")]
    if args.output_md is not None:
        output_paths.append((args.output_md, "--output-md"))

    if is_live:
        if args.baseline_exit_unlocks_json is None:
            raise ValueError("--live-joint requires --baseline-exit-unlocks-json")
        if args.baseline_calendar_json is None:
            raise ValueError("--live-joint requires --baseline-calendar-json")
        if args.evidence_dir is None:
            raise ValueError("--live-joint requires --evidence-dir")
        if args.beacon_ledger_path is None:
            raise ValueError("--live-joint requires --beacon-ledger-path")
        if args.el_ledger_path is None:
            raise ValueError("--live-joint requires --el-ledger-path")

        if args.beacon_ledger_path.resolve(strict=False) == args.el_ledger_path.resolve(
            strict=False
        ):
            raise ValueError("--beacon-ledger-path and --el-ledger-path must be distinct files")

        if not (
            MIN_LIVE_BEACON_REQUESTS <= int(args.max_beacon_requests) <= MAX_LIVE_BEACON_REQUESTS
        ):
            raise ValueError(
                f"--max-beacon-requests must be in "
                f"{MIN_LIVE_BEACON_REQUESTS}..{MAX_LIVE_BEACON_REQUESTS}, "
                f"got {args.max_beacon_requests}"
            )
        if not (MIN_LIVE_EL_REQUESTS <= int(args.max_el_requests) <= MAX_LIVE_EL_REQUESTS):
            raise ValueError(
                f"--max-el-requests must be in "
                f"{MIN_LIVE_EL_REQUESTS}..{MAX_LIVE_EL_REQUESTS}, "
                f"got {args.max_el_requests}"
            )
        if not (
            MIN_VALIDATOR_BATCH_SIZE <= int(args.validator_batch_size) <= MAX_VALIDATOR_BATCH_SIZE
        ):
            raise ValueError(
                f"--validator-batch-size must be in "
                f"{MIN_VALIDATOR_BATCH_SIZE}..{MAX_VALIDATOR_BATCH_SIZE}"
            )
        if not (0 <= int(args.min_interval_ms) <= MAX_MIN_INTERVAL_MS):
            raise ValueError(f"--min-interval-ms must be in 0..{MAX_MIN_INTERVAL_MS}")
        if not (MIN_HTTP_TIMEOUT_S <= int(args.http_timeout_s) <= MAX_HTTP_TIMEOUT_S):
            raise ValueError(
                f"--http-timeout-s must be in {MIN_HTTP_TIMEOUT_S}..{MAX_HTTP_TIMEOUT_S}"
            )
        cl_watcher_cli.parse_horizon_thresholds_csv(str(args.horizon_thresholds_s))
        for label, val in (
            ("--credit-alert-threshold-wei", int(args.credit_alert_threshold_wei)),
            ("--deposit-pool-surge-threshold-wei", int(args.deposit_pool_surge_threshold_wei)),
            ("--early-unlock-trigger-threshold-wei", int(args.early_unlock_trigger_threshold_wei)),
        ):
            if not (1 <= val <= MAX_THRESHOLD_WEI):
                raise ValueError(f"{label} must be in 1..{MAX_THRESHOLD_WEI}, got {val}")
        if int(args.credit_alert_threshold_wei) > int(args.early_unlock_trigger_threshold_wei):
            raise ValueError(
                "--credit-alert-threshold-wei cannot exceed --early-unlock-trigger-threshold-wei"
            )
        if not (0 <= int(args.cl_approaching_window_s) <= MAX_CL_APPROACHING_WINDOW_S):
            raise ValueError(
                f"--cl-approaching-window-s must be in 0..{MAX_CL_APPROACHING_WINDOW_S}"
            )

        beacon_probe.redact_beacon_url(str(args.beacon_url))
        el_watch_cli.redact_rpc_url(str(args.el_rpc_url))

        _reject_symlink_ancestors(args.beacon_ledger_path, "--beacon-ledger-path")
        _reject_symlink_ancestors(args.el_ledger_path, "--el-ledger-path")
        _reject_symlink_ancestors(args.evidence_dir, "--evidence-dir")
        if args.evidence_dir.exists() and not args.evidence_dir.is_dir():
            raise ValueError(f"--evidence-dir must be a directory: {args.evidence_dir}")

        input_paths.add(args.baseline_exit_unlocks_json.resolve(strict=False))
        input_paths.add(args.baseline_calendar_json.resolve(strict=False))
        input_paths.add(args.beacon_ledger_path.resolve(strict=False))
        input_paths.add(args.el_ledger_path.resolve(strict=False))
        if args.prior_el_watch_json is not None:
            input_paths.add(args.prior_el_watch_json.resolve(strict=False))

        cl_ev_dir = args.evidence_dir.joinpath("cl_evidence")
        _reject_symlink_ancestors(cl_ev_dir, "evidence cl_evidence")
        if cl_ev_dir.exists() and not cl_ev_dir.is_dir():
            raise ValueError(f"evidence cl_evidence path is not a directory: {cl_ev_dir}")

        output_paths.extend(
            [
                (
                    cl_ev_dir.joinpath("beacon_countdown.json"),
                    "evidence cl_evidence/beacon_countdown.json",
                ),
                (
                    cl_ev_dir.joinpath("current_calendar.json"),
                    "evidence cl_evidence/current_calendar.json",
                ),
                (args.evidence_dir.joinpath("cl_watcher.json"), "evidence cl_watcher.json"),
                (args.evidence_dir.joinpath("el_snapshot.json"), "evidence el_snapshot.json"),
                (args.evidence_dir.joinpath("el_watch.json"), "evidence el_watch.json"),
            ]
        )
    else:
        if (
            args.baseline_exit_unlocks_json is not None
            or args.baseline_calendar_json is not None
            or args.prior_el_watch_json is not None
            or args.evidence_dir is not None
            or args.beacon_ledger_path is not None
            or args.el_ledger_path is not None
            or bool(args.resolve_rocket_storage)
        ):
            raise ValueError(
                "--baseline-exit-unlocks-json, --baseline-calendar-json, --prior-el-watch-json, "
                "--evidence-dir, --beacon-ledger-path, --el-ledger-path, and "
                "--resolve-rocket-storage are only valid with --live-joint"
            )
        input_paths.add(args.cl_watcher_json.resolve(strict=False))
        input_paths.add(args.el_watch_json.resolve(strict=False))

    seen_outputs: set[Path] = set()
    for out_path, label in output_paths:
        _preflight_exclusive_output(out_path, label)
        resolved = out_path.resolve(strict=False)
        if resolved in input_paths:
            raise ValueError(f"{label} must differ from all input and ledger paths")
        if resolved in seen_outputs:
            raise ValueError(f"{label} collides with another output path: {out_path}")
        seen_outputs.add(resolved)

    return is_live


def _run_live_joint_refresh(
    *,
    args: argparse.Namespace,
    prior_joint_doc: Mapping[str, Any] | None,
    beacon_http_request: HttpRequest | None,
    el_http_post: HttpPost | None,
    clock: Callable[[], int] | None,
    sleep_ms: Callable[[int], None] | None,
) -> tuple[Mapping[str, Any], str, Mapping[str, Any], str]:
    """Execute 4-call Beacon CL refresh -> 2-call Multicall3 EL watch with strict ledgers."""
    exit_doc, _ = _load_strict_regular_json(
        args.baseline_exit_unlocks_json, "--baseline-exit-unlocks-json"
    )
    if not verify_saturn_exit_unlock_input(exit_doc):
        raise ValueError("--baseline-exit-unlocks-json failed fail-closed exit-unlock verification")

    base_cal_doc, _ = _load_strict_regular_json(
        args.baseline_calendar_json, "--baseline-calendar-json"
    )
    if not verify_saturn_unlock_calendar_report(base_cal_doc):
        raise ValueError("--baseline-calendar-json failed fail-closed calendar verification")

    exit_sha = str(exit_doc["report_sha256"])
    if base_cal_doc["provenance"]["exit_unlocks_sha256"] != exit_sha:
        raise ValueError(
            "--baseline-calendar-json exit_unlocks_sha256 does not match "
            "--baseline-exit-unlocks-json"
        )
    if (
        prior_joint_doc is not None
        and prior_joint_doc["provenance"]["baseline_exit_unlocks_sha256"] != exit_sha
    ):
        raise ValueError(
            "--prior-joint-watch-json baseline_exit_unlocks_sha256 does not match "
            "--baseline-exit-unlocks-json"
        )

    if args.prior_el_watch_json is not None:
        prior_el_doc, _ = _load_strict_regular_json(
            args.prior_el_watch_json, "--prior-el-watch-json"
        )
        if not verify_saturn_el_balance_watch_report(prior_el_doc):
            raise ValueError("--prior-el-watch-json failed fail-closed EL watch verification")
        if prior_el_doc["provenance"]["baseline_exit_unlocks_sha256"] != exit_sha:
            raise ValueError(
                "--prior-el-watch-json baseline_exit_unlocks_sha256 does not match "
                "--baseline-exit-unlocks-json"
            )
        if (
            prior_joint_doc is not None
            and prior_el_doc["report_sha256"] != prior_joint_doc["provenance"]["el_watch_sha256"]
        ):
            raise ValueError(
                "--prior-el-watch-json report_sha256 does not match --prior-joint-watch-json "
                "el_watch_sha256"
            )

    expected_beacon_reqs = _compute_expected_beacon_requests(
        exit_doc, validator_batch_size=int(args.validator_batch_size)
    )
    if expected_beacon_reqs > int(args.max_beacon_requests):
        raise LiveJointRefreshFault(
            "preflight_beacon_budget",
            "BudgetRefused",
            f"expected Beacon requests ({expected_beacon_reqs}) exceeds --max-beacon-requests "
            f"({args.max_beacon_requests})",
        )
    resolve_rocket_storage = bool(args.resolve_rocket_storage)
    expected_el_reqs = (
        LIVE_EL_ROCKET_STORAGE_EXPECTED_REQUESTS
        if resolve_rocket_storage
        else LIVE_EL_EXPECTED_REQUESTS
    )
    if expected_el_reqs > int(args.max_el_requests):
        raise LiveJointRefreshFault(
            "preflight_el_budget",
            "BudgetRefused",
            f"expected EL requests ({expected_el_reqs}) exceeds --max-el-requests "
            f"({args.max_el_requests})",
        )
    _preflight_existing_ledgers(
        beacon_ledger_path=args.beacon_ledger_path,
        max_beacon_requests=int(args.max_beacon_requests),
        el_ledger_path=args.el_ledger_path,
        max_el_requests=int(args.max_el_requests),
        min_interval_ms=int(args.min_interval_ms),
        expected_beacon_requests=expected_beacon_reqs,
        expected_el_requests=expected_el_reqs,
    )

    cl_ev_dir = args.evidence_dir.joinpath("cl_evidence")
    cl_watcher_out = args.evidence_dir.joinpath("cl_watcher.json")
    el_snapshot_out = args.evidence_dir.joinpath("el_snapshot.json")
    el_watch_out = args.evidence_dir.joinpath("el_watch.json")

    # Step 1: Live CL watcher (4 free Beacon calls on mainnet Saturn-1 queue).
    cl_argv: list[str] = [
        "--baseline-calendar-json",
        str(args.baseline_calendar_json),
        "--live-beacon",
        "--exit-unlocks-json",
        str(args.baseline_exit_unlocks_json),
        "--ledger-path",
        str(args.beacon_ledger_path),
        "--evidence-dir",
        str(cl_ev_dir),
        "--beacon-url",
        str(args.beacon_url),
        "--state-id",
        str(args.state_id),
        "--validator-batch-size",
        str(int(args.validator_batch_size)),
        "--max-requests",
        str(int(args.max_beacon_requests)),
        "--min-interval-ms",
        str(int(args.min_interval_ms)),
        "--http-timeout-s",
        str(int(args.http_timeout_s)),
        "--horizon-thresholds-s",
        str(args.horizon_thresholds_s),
        "--output-json",
        str(cl_watcher_out),
    ]
    if args.observed_wall_elapsed_s is not None:
        cl_argv.extend(["--observed-wall-elapsed-s", str(int(args.observed_wall_elapsed_s))])
    cl_args = cl_watcher_cli.build_arg_parser().parse_args(cl_argv)
    try:
        cl_watcher_doc = cl_watcher_cli.execute_cli(
            cl_args,
            http_request=beacon_http_request,
            clock=clock,
            sleep_ms=sleep_ms,
        )
    except cl_watcher_cli.LiveBeaconRefreshFault as exc:
        raise LiveJointRefreshFault("cl_watcher", "BeaconRefreshFault", str(exc)) from exc
    cl_watcher_file_sha = sha256_hex(cl_watcher_out.read_bytes())

    # Step 2: Live EL balance watch (2 legacy or 3 RocketStorage EL calls) linked to CL watcher.
    el_argv: list[str] = [
        "--baseline-exit-unlocks-json",
        str(args.baseline_exit_unlocks_json),
        "--live-el",
        "--rpc-url",
        str(args.el_rpc_url),
        "--ledger-path",
        str(args.el_ledger_path),
        "--max-requests",
        str(int(args.max_el_requests)),
        "--min-interval-ms",
        str(int(args.min_interval_ms)),
        "--http-timeout-s",
        str(int(args.http_timeout_s)),
        "--output-snapshot-json",
        str(el_snapshot_out),
        "--unlock-watcher-json",
        str(cl_watcher_out),
        "--credit-alert-threshold-wei",
        str(int(args.credit_alert_threshold_wei)),
        "--deposit-pool-surge-threshold-wei",
        str(int(args.deposit_pool_surge_threshold_wei)),
        "--early-unlock-trigger-threshold-wei",
        str(int(args.early_unlock_trigger_threshold_wei)),
        "--cl-approaching-window-s",
        str(int(args.cl_approaching_window_s)),
        "--output-json",
        str(el_watch_out),
    ]
    if resolve_rocket_storage:
        el_argv.append("--resolve-rocket-storage")
    if args.prior_el_watch_json is not None:
        el_argv.extend(["--prior-el-watch-json", str(args.prior_el_watch_json)])
    if args.baseline_deposit_pool_balance_wei is not None:
        el_argv.extend(
            [
                "--baseline-deposit-pool-balance-wei",
                str(int(args.baseline_deposit_pool_balance_wei)),
            ]
        )
    if args.baseline_deposit_pool_excess_wei is not None:
        el_argv.extend(
            [
                "--baseline-deposit-pool-excess-wei",
                str(int(args.baseline_deposit_pool_excess_wei)),
            ]
        )
    if args.baseline_reth_exchange_rate_wad is not None:
        el_argv.extend(
            [
                "--baseline-reth-exchange-rate-wad",
                str(int(args.baseline_reth_exchange_rate_wad)),
            ]
        )
    el_args = el_watch_cli.build_arg_parser().parse_args(el_argv)
    try:
        el_watch_doc = el_watch_cli.execute_cli(
            el_args,
            http_post=el_http_post,
            clock=clock,
            sleep_ms=sleep_ms,
        )
    except el_watch_cli.LiveElWatchFault as exc:
        raise LiveJointRefreshFault(f"el_watch/{exc.stage}", exc.error_type, exc.detail) from exc
    el_watch_file_sha = sha256_hex(el_watch_out.read_bytes())

    return cl_watcher_doc, cl_watcher_file_sha, el_watch_doc, el_watch_file_sha


def execute_cli(
    args: argparse.Namespace,
    *,
    beacon_http_request: HttpRequest | None = None,
    el_http_post: HttpPost | None = None,
    clock: Callable[[], int] | None = None,
    sleep_ms: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    """Validate inputs, run offline composition or live 6-call joint refresh, verify, and write."""
    is_live = _validate_mode_and_paths(args)

    prior_joint_doc: Mapping[str, Any] | None = None
    prior_joint_file_sha: str | None = None
    if args.prior_joint_watch_json is not None:
        prior_joint_doc, prior_joint_file_sha = _load_strict_regular_json(
            args.prior_joint_watch_json, "--prior-joint-watch-json"
        )
        if not verify_saturn_joint_watch_report(prior_joint_doc):
            raise ValueError("--prior-joint-watch-json failed fail-closed joint watch verification")

    if is_live:
        cl_watcher_doc, cl_file_sha, el_watch_doc, el_file_sha = _run_live_joint_refresh(
            args=args,
            prior_joint_doc=prior_joint_doc,
            beacon_http_request=beacon_http_request,
            el_http_post=el_http_post,
            clock=clock,
            sleep_ms=sleep_ms,
        )
        capture_mode = CAPTURE_MODE_LIVE_JOINT_REFRESH
        beacon_requests_used = int(cl_watcher_doc["provenance"]["beacon_requests_used"])
        el_requests_used = int(el_watch_doc["provenance"]["el_requests_used"])
        beacon_url_redacted: str | None = str(cl_watcher_doc["provenance"]["beacon_url_redacted"])
        el_rpc_url_redacted: str | None = str(el_watch_doc["provenance"]["rpc_url_redacted"])
    else:
        cl_watcher_doc, cl_file_sha = _load_strict_regular_json(
            args.cl_watcher_json, "--cl-watcher-json"
        )
        if not verify_saturn_unlock_watcher_report(cl_watcher_doc):
            raise ValueError("--cl-watcher-json failed fail-closed CL watcher verification")
        el_watch_doc, el_file_sha = _load_strict_regular_json(args.el_watch_json, "--el-watch-json")
        if not verify_saturn_el_balance_watch_report(el_watch_doc):
            raise ValueError("--el-watch-json failed fail-closed EL watch verification")
        capture_mode = CAPTURE_MODE_OFFLINE_COMPOSITION
        beacon_requests_used = 0
        el_requests_used = 0
        beacon_url_redacted = None
        el_rpc_url_redacted = None

    report = build_saturn_joint_watch_report(
        cl_watcher_doc,
        el_watch_doc,
        prior_joint_watch_report=prior_joint_doc,
        capture_mode=capture_mode,
        beacon_requests_used=beacon_requests_used,
        el_requests_used=el_requests_used,
        beacon_url_redacted=beacon_url_redacted,
        el_rpc_url_redacted=el_rpc_url_redacted,
        max_history_ticks=int(args.max_history_ticks),
        cl_watcher_file_sha256=cl_file_sha,
        el_watch_file_sha256=el_file_sha,
        prior_joint_watch_file_sha256=prior_joint_file_sha,
    )

    if not verify_saturn_joint_watch_report(report) or not verify_saturn_joint_watch_against_inputs(
        report,
        cl_watcher_doc,
        el_watch_doc,
        prior_joint_watch_report=prior_joint_doc,
    ):
        raise RuntimeError("internal self-verification failed for Saturn joint watch report")

    md_content: str | None = (
        render_saturn_joint_watch_markdown(report) if args.output_md is not None else None
    )

    write_exclusive_canonical_json(args.output_json, report)
    if args.output_md is not None and md_content is not None:
        write_exclusive_markdown(args.output_md, md_content)
    return report


def main(
    argv: Sequence[str] | None = None,
    *,
    beacon_http_request: HttpRequest | None = None,
    el_http_post: HttpPost | None = None,
    clock: Callable[[], int] | None = None,
    sleep_ms: Callable[[int], None] | None = None,
) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        report = execute_cli(
            args,
            beacon_http_request=beacon_http_request,
            el_http_post=el_http_post,
            clock=clock,
            sleep_ms=sleep_ms,
        )
    except LiveJointRefreshFault as exc:
        print(f"joint refresh fault: {exc}", file=sys.stderr)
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
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    prov = report["provenance"]
    cl_snap = report["cl_snapshot"]
    el_snap = report["el_snapshot"]
    deltas = report["rolling_deltas"]
    summary = report["summary"]
    stdout_summary: dict[str, Any] = {
        "schema": report["schema"],
        "output_json": str(args.output_json),
        "output_md": None if args.output_md is None else str(args.output_md),
        "sequence_index": report["sequence_index"],
        "rolling_history_count": summary["rolling_history_count"],
        "capture_mode": prov["capture_mode"],
        "beacon_requests_used": prov["beacon_requests_used"],
        "el_requests_used": prov["el_requests_used"],
        "total_requests_used": prov["total_requests_used"],
        "head_slot": cl_snap["head_slot"],
        "el_block_number": el_snap["block_number"],
        "cumulative_head_slot_delta": deltas["cumulative_head_slot_delta"],
        "cumulative_el_block_delta": deltas["cumulative_el_block_delta"],
        "deposit_pool_balance_wei": summary["deposit_pool_balance_wei"],
        "total_current_megapool_balance_wei": summary["total_current_megapool_balance_wei"],
        "joint_verdict": report["joint_verdict"],
        "material_activity_detected": report["material_activity_detected"],
        "report_sha256": report["report_sha256"],
        "joint_binding_sha256": prov["joint_binding_sha256"],
        "rpc_cost_usd_micros": report["rpc_cost_usd_micros"],
        "shadow_only": report["shadow_only"],
        "observation_only": report["observation_only"],
        "execution_eligible": report["execution_eligible"],
        "release_permitted": report["release_permitted"],
        "promotion_evaluated": report["promotion_evaluated"],
        "counts_toward_direct_5bps_gate": report["counts_toward_direct_5bps_gate"],
    }
    if "burnable_collateral_audit" in report:
        audit = report["burnable_collateral_audit"]
        stdout_summary.update(
            {
                "resolved_deposit_pool_address": audit["resolved_deposit_pool_address"],
                "immediately_burnable_eth_wei": audit["immediately_burnable_eth_wei"],
                "deposit_pool_surge_is_queue_locked": audit["deposit_pool_surge_is_queue_locked"],
                "immediate_burnable_surge_detected": audit["immediate_burnable_surge_detected"],
                "legacy_stale_address_phantom_detected": (
                    audit["legacy_stale_address_phantom_detected"]
                ),
            }
        )
    print(canonical_json(stdout_summary).decode("utf-8"))
    return 0


__all__ = [
    "DEFAULT_BEACON_URL",
    "DEFAULT_EL_RPC_URL",
    "DEFAULT_HORIZON_THRESHOLDS_CSV",
    "DEFAULT_HTTP_TIMEOUT_S",
    "DEFAULT_MAX_BEACON_REQUESTS",
    "DEFAULT_MAX_EL_REQUESTS",
    "DEFAULT_MIN_INTERVAL_MS",
    "DEFAULT_STATE_ID",
    "DEFAULT_VALIDATOR_BATCH_SIZE",
    "MAX_HTTP_TIMEOUT_S",
    "MAX_INPUT_FILE_BYTES",
    "MAX_MIN_INTERVAL_MS",
    "MAX_VALIDATOR_BATCH_SIZE",
    "MIN_HTTP_TIMEOUT_S",
    "MIN_VALIDATOR_BATCH_SIZE",
    "LiveJointRefreshFault",
    "build_arg_parser",
    "execute_cli",
    "main",
    "write_exclusive_canonical_json",
    "write_exclusive_markdown",
]


if __name__ == "__main__":
    raise SystemExit(main())
