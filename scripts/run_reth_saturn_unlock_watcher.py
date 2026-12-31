#!/usr/bin/env python3
"""Read-only Saturn-1 Exit-Queue Unlock Watcher & Multi-Snapshot Beacon Delta Diff CLI.

Supports TWO clean, mutually exclusive, observation-only modes:

1. **Offline diff mode** (0 RPC, ``rpc_cost_usd_micros: 0``):
   ``--baseline-calendar-json <t0.json> --current-calendar-json <t1.json> --output-json <out.json>``
   (plus optional ``--output-md <out.md>``).
2. **Live USD 0 Beacon refresh mode** (``<= 6`` free PublicNode Beacon API requests via the
   original SQLite ``RpcBudget`` ledger, zero retries on HTTP error/429,
   ``rpc_cost_usd_micros: 0``):
   ``--baseline-calendar-json <t0.json> --exit-unlocks-json <wave49_exit_unlocks.json>
   --live-beacon --ledger-path <sqlite> --evidence-dir <dir> --output-json <out.json>``:
   fetches a fresh Ethereum Mainnet Beacon Chain countdown via
   ``scripts.probe_reth_beacon_unlock_countdown`` (default
   ``https://ethereum-beacon-api.publicnode.com``), builds the fresh ``current_calendar`` via
   ``build_saturn_unlock_calendar(..., previous_calendar=baseline_calendar)``, writes
   ``beacon_countdown.json`` and ``current_calendar.json`` exclusively into ``--evidence-dir``,
   and immediately runs ``build_saturn_unlock_watcher_report(baseline_calendar, current_calendar)``.

Hard safety invariants:
- ZERO private keys, ZERO signing, ZERO broadcasts, ZERO paid RPC, NEVER reads ``.env``.
- 100% pure Python ``int`` accounting (ZERO ``float``, ZERO ``assert``).
- Exclusive atomic output writes (``O_CREAT | O_EXCL`` staging + ``os.link`` atomic publish;
  refuses symlinks, symlink ancestors, input/output aliasing, and pre-existing files).
- Permanently locks ``shadow_only: true``, ``observation_only: true``,
  ``execution_eligible: false``, ``release_permitted: false``, ``promotion_evaluated: false``,
  ``counts_toward_direct_5bps_gate: false``, and ``rpc_cost_usd_micros: 0``.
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

from oasis_agent.fastpath.reth_saturn_unlock_calendar import (
    StrictJsonError,
    build_saturn_unlock_calendar,
    strict_json_loads,
    verify_saturn_exit_unlock_input,
    verify_saturn_unlock_calendar_report,
)
from oasis_agent.fastpath.reth_saturn_unlock_watcher import (
    CAPTURE_MODE_LIVE_BEACON_REFRESH,
    CAPTURE_MODE_OFFLINE_DIFF,
    DEFAULT_HORIZON_ALERT_THRESHOLDS_S,
    MAX_HORIZON_THRESHOLD_S,
    MAX_HORIZON_THRESHOLDS,
    MAX_LIVE_BEACON_REQUESTS,
    build_saturn_unlock_watcher_report,
    render_saturn_unlock_watcher_markdown,
    verify_saturn_unlock_watcher_against_calendars,
    verify_saturn_unlock_watcher_report,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts.probe_reth_beacon_unlock_countdown import (
    DEFAULT_BEACON_URL,
    DEFAULT_HTTP_TIMEOUT_S,
    DEFAULT_MIN_INTERVAL_MS,
    DEFAULT_STATE_ID,
    DEFAULT_VALIDATOR_BATCH_SIZE,
    MAX_HTTP_TIMEOUT_S,
    MAX_MIN_INTERVAL_MS,
    MAX_VALIDATOR_BATCH_SIZE,
    MIN_HTTP_TIMEOUT_S,
    MIN_VALIDATOR_BATCH_SIZE,
    BeaconCountdownFault,
    HttpRequest,
    probe_beacon_unlock_countdown,
    redact_beacon_url,
    verify_beacon_unlock_countdown_report,
)

MAX_INPUT_FILE_BYTES: Final[int] = 32 * 1024 * 1024
DEFAULT_LIVE_MAX_REQUESTS: Final[int] = MAX_LIVE_BEACON_REQUESTS
MIN_LIVE_MAX_REQUESTS: Final[int] = 1
DEFAULT_HORIZON_THRESHOLDS_CSV: Final[str] = ",".join(
    str(t) for t in DEFAULT_HORIZON_ALERT_THRESHOLDS_S
)
_EXCLUSIVE_STAGE_ATTEMPTS: Final[int] = 16


class LiveBeaconRefreshFault(RuntimeError):
    """Fail-closed single-shot stop fault during live USD 0 Beacon Chain refresh."""


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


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


def parse_horizon_thresholds_csv(raw: str) -> tuple[int, ...]:
    """Parse strictly descending base-10 integer horizon thresholds (seconds)."""
    parts = [part.strip() for part in raw.split(",")]
    if not parts or any(not p for p in parts):
        raise ValueError(f"--horizon-thresholds-s contains an empty element: {raw!r}")
    if len(parts) > MAX_HORIZON_THRESHOLDS:
        raise ValueError(
            f"--horizon-thresholds-s exceeds max length {MAX_HORIZON_THRESHOLDS}: {len(parts)}"
        )
    values: list[int] = []
    for part in parts:
        if not part.isdigit() or not part.isascii():
            raise ValueError(f"invalid base-10 integer in --horizon-thresholds-s: {part!r}")
        val = int(part, 10)
        if val > MAX_HORIZON_THRESHOLD_S:
            raise ValueError(
                f"threshold {val} in --horizon-thresholds-s exceeds max {MAX_HORIZON_THRESHOLD_S}"
            )
        if values and val >= values[-1]:
            raise ValueError("--horizon-thresholds-s must be strictly descending")
        values.append(val)
    return tuple(values)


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
    """Atomically write bytes using O_CREAT | O_EXCL staging + os.link exclusive publish."""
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
        candidate = parent / f".tmp-saturn-watcher-{nonce}{suffix}"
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


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only Saturn-1 Exit-Queue Unlock Watcher & Multi-Snapshot Beacon Delta Diff "
            "Verifier (oasis.reth-saturn-unlock-watcher.v1)."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--baseline-calendar-json",
        type=Path,
        required=True,
        help="Path to earlier sealed oasis.reth-saturn-unlock-calendar.v1 JSON report (t0).",
    )
    # Mode 1: Offline diff mode (0 RPC).
    parser.add_argument(
        "--current-calendar-json",
        type=Path,
        default=None,
        help="Offline mode: path to later sealed oasis.reth-saturn-unlock-calendar.v1 JSON (t1).",
    )
    # Mode 2: Live USD 0 Beacon refresh mode (<= 6 free requests, zero retries).
    parser.add_argument(
        "--live-beacon",
        action="store_true",
        default=False,
        help=(
            "Live USD 0 Beacon refresh mode: probe PublicNode Beacon API (<= 6 free requests, "
            "zero retries), build current_calendar, write evidence into --evidence-dir, and diff."
        ),
    )
    parser.add_argument(
        "--exit-unlocks-json",
        type=Path,
        default=None,
        help="Live mode: path to sealed Wave 49 oasis.reth-saturn-exit-unlock-probe.v1 JSON.",
    )
    parser.add_argument(
        "--ledger-path",
        type=Path,
        default=None,
        help="Live mode: original SQLite RpcBudget ledger path (reserved before I/O).",
    )
    parser.add_argument(
        "--evidence-dir",
        type=Path,
        default=None,
        help=(
            "Live mode: directory where fresh beacon_countdown.json and current_calendar.json "
            "evidence artifacts are written exclusively."
        ),
    )
    parser.add_argument(
        "--beacon-url",
        type=str,
        default=DEFAULT_BEACON_URL,
        help=f"Live mode: plain HTTPS Mainnet Beacon REST API URL (default: {DEFAULT_BEACON_URL}).",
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
        "--max-requests",
        type=_pos_int_arg,
        default=DEFAULT_LIVE_MAX_REQUESTS,
        help=(
            f"Live mode: strict free Beacon API request cap "
            f"({MIN_LIVE_MAX_REQUESTS}..{MAX_LIVE_BEACON_REQUESTS}, "
            f"default: {DEFAULT_LIVE_MAX_REQUESTS})."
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
    # Shared watcher parameters & outputs.
    parser.add_argument(
        "--horizon-thresholds-s",
        type=str,
        default=DEFAULT_HORIZON_THRESHOLDS_CSV,
        help=(
            "Comma-separated strictly descending non-negative integer countdown horizon "
            f"thresholds in seconds (default: {DEFAULT_HORIZON_THRESHOLDS_CSV})."
        ),
    )
    parser.add_argument(
        "--observed-wall-elapsed-s",
        type=_nonneg_int_arg,
        default=None,
        help=(
            "Optional observed wall-clock elapsed seconds between snapshots for explicit "
            "slot_clock_drift_s measurement (default: derived from Beacon head timestamps)."
        ),
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        required=True,
        help="New output path for sealed canonical JSON watcher report (refuses overwrites).",
    )
    parser.add_argument(
        "--output-md",
        type=Path,
        default=None,
        help="Optional new output path for deterministic zero-float Markdown watcher report.",
    )
    return parser


def _validate_mode_and_paths(args: argparse.Namespace) -> bool:
    """Validate mutually exclusive mode arguments and preflight all outputs before any I/O."""
    is_live = bool(args.live_beacon)
    has_current = args.current_calendar_json is not None

    if is_live and has_current:
        raise ValueError("cannot combine --live-beacon with --current-calendar-json")
    if not is_live and not has_current:
        raise ValueError("must specify either --current-calendar-json (offline) or --live-beacon")

    input_paths: set[Path] = {args.baseline_calendar_json.resolve(strict=False)}
    output_paths: list[tuple[Path, str]] = [(args.output_json, "--output-json")]
    if args.output_md is not None:
        output_paths.append((args.output_md, "--output-md"))

    if is_live:
        if args.exit_unlocks_json is None:
            raise ValueError("--live-beacon requires --exit-unlocks-json")
        if args.ledger_path is None:
            raise ValueError("--live-beacon requires --ledger-path")
        if args.evidence_dir is None:
            raise ValueError("--live-beacon requires --evidence-dir")
        if not (MIN_LIVE_MAX_REQUESTS <= int(args.max_requests) <= MAX_LIVE_BEACON_REQUESTS):
            raise ValueError(
                f"--max-requests must be in {MIN_LIVE_MAX_REQUESTS}..{MAX_LIVE_BEACON_REQUESTS}, "
                f"got {args.max_requests}"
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
        redact_beacon_url(str(args.beacon_url))
        _reject_symlink_ancestors(args.ledger_path, "--ledger-path")
        _reject_symlink_ancestors(args.evidence_dir, "--evidence-dir")
        if args.evidence_dir.exists() and not args.evidence_dir.is_dir():
            raise ValueError(f"--evidence-dir must be a directory: {args.evidence_dir}")

        input_paths.add(args.exit_unlocks_json.resolve(strict=False))
        input_paths.add(args.ledger_path.resolve(strict=False))
        output_paths.append(
            (args.evidence_dir / "beacon_countdown.json", "evidence beacon_countdown.json")
        )
        output_paths.append(
            (args.evidence_dir / "current_calendar.json", "evidence current_calendar.json")
        )
    else:
        if (
            args.exit_unlocks_json is not None
            or args.ledger_path is not None
            or args.evidence_dir is not None
        ):
            raise ValueError(
                "--exit-unlocks-json, --ledger-path, and --evidence-dir are only valid with "
                "--live-beacon"
            )
        input_paths.add(args.current_calendar_json.resolve(strict=False))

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


def _run_live_beacon_refresh(
    *,
    args: argparse.Namespace,
    baseline_doc: Mapping[str, Any],
    baseline_file_sha: str,
    http_request: HttpRequest | None,
    clock: Callable[[], int] | None,
    sleep_ms: Callable[[int], None] | None,
) -> tuple[Mapping[str, Any], str, int, str]:
    """Fetch fresh USD 0 Beacon countdown, build current_calendar, and write evidence artifacts."""
    exit_doc, exit_file_sha = _load_strict_regular_json(
        args.exit_unlocks_json, "--exit-unlocks-json"
    )
    if not verify_saturn_exit_unlock_input(exit_doc):
        raise ValueError("--exit-unlocks-json failed fail-closed exit-unlock verification")

    effective_clock = _wall_ms if clock is None else clock
    probe_kwargs: dict[str, Any] = {
        "exit_unlocks_json": args.exit_unlocks_json,
        "ledger_path": args.ledger_path,
        "beacon_url": str(args.beacon_url),
        "state_id": str(args.state_id),
        "validator_batch_size": int(args.validator_batch_size),
        "max_requests": int(args.max_requests),
        "min_interval_ms": int(args.min_interval_ms),
        "http_timeout_s": int(args.http_timeout_s),
        "http_request": http_request,
        "clock": effective_clock,
    }
    if sleep_ms is not None:
        probe_kwargs["sleep_ms"] = sleep_ms
    elif http_request is not None:
        probe_kwargs["sleep_ms"] = _noop_sleep_ms

    try:
        beacon_doc = probe_beacon_unlock_countdown(**probe_kwargs)
    except BeaconCountdownFault as exc:
        raise LiveBeaconRefreshFault(
            f"live Beacon refresh fault ({exc.stage}/{exc.error_type}): {exc.detail}"
        ) from exc

    if not verify_beacon_unlock_countdown_report(beacon_doc):
        raise LiveBeaconRefreshFault("freshly fetched Beacon countdown report failed verification")

    requests_used = int(beacon_doc["provenance"]["requests_used"])
    if not (1 <= requests_used <= MAX_LIVE_BEACON_REQUESTS):
        raise LiveBeaconRefreshFault(
            f"live Beacon refresh used {requests_used} requests "
            f"(allowed 1..{MAX_LIVE_BEACON_REQUESTS})"
        )
    redacted_url = str(beacon_doc["provenance"]["beacon_url_redacted"])

    beacon_out = args.evidence_dir / "beacon_countdown.json"
    current_cal_out = args.evidence_dir / "current_calendar.json"
    beacon_encoded = canonical_json(beacon_doc) + b"\n"
    _write_exclusive_bytes(
        beacon_out, beacon_encoded, label="evidence beacon_countdown.json", suffix=".json"
    )
    beacon_file_sha = sha256_hex(beacon_encoded)

    base_params = baseline_doc["parameters"]
    current_calendar = build_saturn_unlock_calendar(
        exit_unlocks=exit_doc,
        beacon_countdown=beacon_doc,
        previous_calendar=baseline_doc,
        allow_independent_snapshots=False,
        megapool_1d_gas=int(base_params["megapool_1d_gas"]),
        accrual_projection_enabled=bool(base_params["accrual_projection_enabled"]),
        max_projection_horizon_seconds=int(base_params["max_projection_horizon_seconds"]),
        max_projected_additional_eth_wei=int(
            str(base_params["max_projected_additional_eth_wei"]), 10
        ),
        exit_unlocks_file_sha256=exit_file_sha,
        beacon_countdown_file_sha256=beacon_file_sha,
        previous_calendar_file_sha256=baseline_file_sha,
    )
    if not verify_saturn_unlock_calendar_report(current_calendar):
        raise RuntimeError("freshly built current_calendar failed fail-closed verification")

    cal_encoded = canonical_json(current_calendar) + b"\n"
    _write_exclusive_bytes(
        current_cal_out, cal_encoded, label="evidence current_calendar.json", suffix=".json"
    )
    current_cal_file_sha = sha256_hex(cal_encoded)
    return current_calendar, current_cal_file_sha, requests_used, redacted_url


def execute_cli(
    args: argparse.Namespace,
    *,
    http_request: HttpRequest | None = None,
    clock: Callable[[], int] | None = None,
    sleep_ms: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    """Validate inputs, run offline diff or live USD 0 Beacon refresh, verify, and write."""
    is_live = _validate_mode_and_paths(args)
    thresholds = parse_horizon_thresholds_csv(str(args.horizon_thresholds_s))

    baseline_doc, baseline_file_sha = _load_strict_regular_json(
        args.baseline_calendar_json, "--baseline-calendar-json"
    )
    if not verify_saturn_unlock_calendar_report(baseline_doc):
        raise ValueError("--baseline-calendar-json failed fail-closed calendar verification")

    if is_live:
        current_doc, current_file_sha, requests_used, redacted_url = _run_live_beacon_refresh(
            args=args,
            baseline_doc=baseline_doc,
            baseline_file_sha=baseline_file_sha,
            http_request=http_request,
            clock=clock,
            sleep_ms=sleep_ms,
        )
        capture_mode = CAPTURE_MODE_LIVE_BEACON_REFRESH
    else:
        current_doc, current_file_sha = _load_strict_regular_json(
            args.current_calendar_json, "--current-calendar-json"
        )
        capture_mode = CAPTURE_MODE_OFFLINE_DIFF
        requests_used = 0
        redacted_url = None

    report = build_saturn_unlock_watcher_report(
        baseline_doc,
        current_doc,
        horizon_alert_thresholds_s=thresholds,
        capture_mode=capture_mode,
        beacon_requests_used=requests_used,
        beacon_url_redacted=redacted_url,
        baseline_calendar_file_sha256=baseline_file_sha,
        current_calendar_file_sha256=current_file_sha,
        observed_wall_elapsed_s=args.observed_wall_elapsed_s,
    )

    if not verify_saturn_unlock_watcher_report(
        report
    ) or not verify_saturn_unlock_watcher_against_calendars(report, baseline_doc, current_doc):
        raise RuntimeError("internal self-verification failed for Saturn unlock watcher report")

    md_content: str | None = (
        render_saturn_unlock_watcher_markdown(report) if args.output_md is not None else None
    )

    write_exclusive_canonical_json(args.output_json, report)
    if args.output_md is not None and md_content is not None:
        write_exclusive_markdown(args.output_md, md_content)
    return report


def main(
    argv: Sequence[str] | None = None,
    *,
    http_request: HttpRequest | None = None,
    clock: Callable[[], int] | None = None,
    sleep_ms: Callable[[int], None] | None = None,
) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        report = execute_cli(
            args,
            http_request=http_request,
            clock=clock,
            sleep_ms=sleep_ms,
        )
    except LiveBeaconRefreshFault as exc:
        print(f"beacon refresh fault: {exc}", file=sys.stderr)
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
    delta = report["beacon_delta"]
    stdout_summary: dict[str, Any] = {
        "schema": report["schema"],
        "output_json": str(args.output_json),
        "output_md": None if args.output_md is None else str(args.output_md),
        "capture_mode": prov["capture_mode"],
        "beacon_requests_used": prov["beacon_requests_used"],
        "head_slot_delta": delta["head_slot_delta"],
        "elapsed_wall_seconds": delta["elapsed_wall_seconds"],
        "slot_clock_drift_s": delta["slot_clock_drift_s"],
        "watcher_status_verdict": report["watcher_status_verdict"],
        "material_change_detected": report["material_change_detected"],
        "next_recommended_check_seconds": report["next_recommended_check_seconds"],
        "next_recommended_check_utc": report["next_recommended_check_utc"],
        "report_sha256": report["report_sha256"],
        "snapshot_pair_sha256": prov["snapshot_pair_sha256"],
        "rpc_cost_usd_micros": report["rpc_cost_usd_micros"],
        "shadow_only": report["shadow_only"],
        "observation_only": report["observation_only"],
        "execution_eligible": report["execution_eligible"],
        "release_permitted": report["release_permitted"],
        "promotion_evaluated": report["promotion_evaluated"],
        "counts_toward_direct_5bps_gate": report["counts_toward_direct_5bps_gate"],
    }
    print(canonical_json(stdout_summary).decode("utf-8"))
    return 0


__all__ = [
    "DEFAULT_HORIZON_THRESHOLDS_CSV",
    "DEFAULT_LIVE_MAX_REQUESTS",
    "MAX_INPUT_FILE_BYTES",
    "MIN_LIVE_MAX_REQUESTS",
    "LiveBeaconRefreshFault",
    "build_arg_parser",
    "execute_cli",
    "main",
    "parse_horizon_thresholds_csv",
    "write_exclusive_canonical_json",
    "write_exclusive_markdown",
]


if __name__ == "__main__":
    raise SystemExit(main())
