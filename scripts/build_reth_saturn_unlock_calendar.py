#!/usr/bin/env python3
"""Zero-RPC offline CLI for the Saturn-1 Beacon + Execution Unlock Calendar State Machine.

Consumes:
1. ``--exit-unlocks-json``: sealed Wave 49 ``oasis.reth-saturn-exit-unlock-probe.v1`` report.
2. ``--beacon-countdown-json``: sealed Wave 50 ``oasis.reth-beacon-unlock-countdown.v1`` report.
3. Optional ``--previous-calendar-json``: earlier sealed ``oasis.reth-saturn-unlock-calendar.v1``
   report for monotonic state-transition diffing.

By default, enforces strict cross-artifact hash linkage
(``beacon_countdown.provenance.exit_unlocks_sha256 == exit_unlocks.report_sha256``). Pass
``--allow-independent-snapshots`` explicitly when pairing a fresher execution snapshot with an
earlier Beacon snapshot.

Hard safety invariants:
- Zero network, zero RPC (``rpc_cost_usd_micros: 0``), zero ``.env`` reads, zero private keys,
  zero signing, zero broadcasts.
- 100% pure Python ``int`` accounting (ZERO ``float``, ZERO ``assert``).
- Symlink-safe, exclusive atomic writes on ``--output-json`` and optional ``--output-md``
  (refuses symlinks, symlink ancestors, input aliasing, and overwrites).
- Locks ``shadow_only: true``, ``execution_eligible: false``, ``release_permitted: false``,
  ``promotion_evaluated: false``, ``counts_toward_direct_5bps_gate: false``.
"""

import argparse
import os
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

# Keep the direct script entry point usable outside the repository working directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.fastpath.reth_saturn_unlock_calendar import (
    DEFAULT_MAX_PROJECTED_ADDITIONAL_ETH_WEI,
    DEFAULT_MAX_PROJECTION_HORIZON_SECONDS,
    DEFAULT_MEGAPOOL_1D_GAS,
    MAX_ALLOWED_PROJECTED_ADDITIONAL_ETH_WEI,
    MAX_ALLOWED_PROJECTION_HORIZON_SECONDS,
    MAX_MEGAPOOL_1D_GAS,
    MIN_MEGAPOOL_1D_GAS,
    StrictJsonError,
    build_saturn_unlock_calendar,
    render_saturn_unlock_calendar_markdown,
    strict_json_loads,
    verify_saturn_unlock_calendar_report,
)
from oasis_agent.models.common import canonical_json, sha256_hex

MAX_INPUT_FILE_BYTES: Final[int] = 32 * 1024 * 1024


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
    parent = _preflight_exclusive_output(out_path, label)
    if not parent.exists():
        parent.mkdir(parents=True, exist_ok=True)
    _reject_symlink_ancestors(parent, f"{label} parent")
    if not parent.is_dir():
        raise ValueError(f"{label} parent is not a directory: {parent}")
    with tempfile.NamedTemporaryFile(
        dir=parent, prefix=".tmp-saturn-calendar-", suffix=suffix
    ) as staged:
        staged.write(encoded)
        staged.flush()
        os.fchmod(staged.fileno(), 0o644)
        os.fsync(staged.fileno())
        os.link(staged.name, out_path)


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
            "Zero-RPC pure-integer Saturn-1 Beacon + Execution Unlock Calendar State Machine & "
            "Transition Verifier (oasis.reth-saturn-unlock-calendar.v1)."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--exit-unlocks-json",
        type=Path,
        required=True,
        help="Path to sealed Wave 49 oasis.reth-saturn-exit-unlock-probe.v1 JSON report.",
    )
    parser.add_argument(
        "--beacon-countdown-json",
        type=Path,
        required=True,
        help="Path to sealed Wave 50 oasis.reth-beacon-unlock-countdown.v1 JSON report.",
    )
    parser.add_argument(
        "--previous-calendar-json",
        type=Path,
        default=None,
        help=(
            "Optional path to earlier sealed oasis.reth-saturn-unlock-calendar.v1 JSON report "
            "for monotonic state-transition diffing."
        ),
    )
    parser.add_argument(
        "--allow-independent-snapshots",
        action="store_true",
        default=False,
        help=(
            "Explicitly allow pairing a fresher execution snapshot with an earlier Beacon "
            "snapshot when beacon_countdown.provenance.exit_unlocks_sha256 != "
            "exit_unlocks.report_sha256 (default: strict match required)."
        ),
    )
    parser.add_argument(
        "--megapool-1d-gas",
        type=_pos_int_arg,
        default=DEFAULT_MEGAPOOL_1D_GAS,
        help=(
            f"Megapool 1d distribute + burn gas for breakeven base fee "
            f"({MIN_MEGAPOOL_1D_GAS}..{MAX_MEGAPOOL_1D_GAS}, default: {DEFAULT_MEGAPOOL_1D_GAS})."
        ),
    )
    parser.add_argument(
        "--disable-accrual-projection",
        action="store_true",
        default=False,
        help="Disable optional bounded accrual projection at unlock (sets additional wei to 0).",
    )
    parser.add_argument(
        "--max-projection-horizon-seconds",
        type=_nonneg_int_arg,
        default=DEFAULT_MAX_PROJECTION_HORIZON_SECONDS,
        help=(
            f"Maximum accrual projection horizon clamp in seconds "
            f"(0..{MAX_ALLOWED_PROJECTION_HORIZON_SECONDS}, "
            f"default: {DEFAULT_MAX_PROJECTION_HORIZON_SECONDS})."
        ),
    )
    parser.add_argument(
        "--max-projected-additional-eth-wei",
        type=_nonneg_int_arg,
        default=DEFAULT_MAX_PROJECTED_ADDITIONAL_ETH_WEI,
        help=(
            f"Maximum per-Megapool projected additional protocol share clamp in wei "
            f"(0..{MAX_ALLOWED_PROJECTED_ADDITIONAL_ETH_WEI}, "
            f"default: {DEFAULT_MAX_PROJECTED_ADDITIONAL_ETH_WEI})."
        ),
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        required=True,
        help="New output path for sealed canonical JSON calendar (refuses symlinks & overwrites).",
    )
    parser.add_argument(
        "--output-md",
        type=Path,
        default=None,
        help="Optional new output path for deterministic zero-float Markdown calendar report.",
    )
    return parser


def execute_cli(args: argparse.Namespace) -> dict[str, Any]:
    """Validate inputs, build & self-verify calendar report, and atomically write outputs."""
    _preflight_exclusive_output(args.output_json, "--output-json")
    out_resolved = args.output_json.resolve(strict=False)
    input_resolved = {
        args.exit_unlocks_json.resolve(strict=False),
        args.beacon_countdown_json.resolve(strict=False),
    }
    if args.previous_calendar_json is not None:
        input_resolved.add(args.previous_calendar_json.resolve(strict=False))

    if out_resolved in input_resolved:
        raise ValueError("--output-json must differ from all input file paths")

    if args.output_md is not None:
        _preflight_exclusive_output(args.output_md, "--output-md")
        md_resolved = args.output_md.resolve(strict=False)
        if md_resolved == out_resolved or md_resolved in input_resolved:
            raise ValueError("--output-md must differ from --output-json and all input file paths")

    exit_doc, exit_file_sha = _load_strict_regular_json(
        args.exit_unlocks_json, "--exit-unlocks-json"
    )
    beacon_doc, beacon_file_sha = _load_strict_regular_json(
        args.beacon_countdown_json, "--beacon-countdown-json"
    )
    prev_doc: Mapping[str, Any] | None = None
    prev_file_sha: str | None = None
    if args.previous_calendar_json is not None:
        prev_doc, prev_file_sha = _load_strict_regular_json(
            args.previous_calendar_json, "--previous-calendar-json"
        )

    report = build_saturn_unlock_calendar(
        exit_unlocks=exit_doc,
        beacon_countdown=beacon_doc,
        previous_calendar=prev_doc,
        allow_independent_snapshots=bool(args.allow_independent_snapshots),
        megapool_1d_gas=int(args.megapool_1d_gas),
        accrual_projection_enabled=not bool(args.disable_accrual_projection),
        max_projection_horizon_seconds=int(args.max_projection_horizon_seconds),
        max_projected_additional_eth_wei=int(args.max_projected_additional_eth_wei),
        exit_unlocks_file_sha256=exit_file_sha,
        beacon_countdown_file_sha256=beacon_file_sha,
        previous_calendar_file_sha256=prev_file_sha,
    )

    if not verify_saturn_unlock_calendar_report(report):
        raise RuntimeError("internal self-verification failed for Saturn unlock calendar report")

    md_content: str | None = None
    if args.output_md is not None:
        md_content = render_saturn_unlock_calendar_markdown(report)

    write_exclusive_canonical_json(args.output_json, report)
    if args.output_md is not None and md_content is not None:
        write_exclusive_markdown(args.output_md, md_content)
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        report = execute_cli(args)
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

    sched = report["schedule"]
    stdout_summary: dict[str, Any] = {
        "schema": report["schema"],
        "output_json": str(args.output_json),
        "output_md": None if args.output_md is None else str(args.output_md),
        "report_sha256": report["report_sha256"],
        "rpc_cost_usd_micros": report["rpc_cost_usd_micros"],
        "shadow_only": report["shadow_only"],
        "execution_eligible": report["execution_eligible"],
        "release_permitted": report["release_permitted"],
        "promotion_evaluated": report["promotion_evaluated"],
        "counts_toward_direct_5bps_gate": report["counts_toward_direct_5bps_gate"],
        "global_alert_level": sched["global_alert_level"],
        "recommended_next_poll_seconds": sched["recommended_next_poll_seconds"],
        "recommended_next_poll_utc": sched["recommended_next_poll_utc"],
        "summary": report["summary"],
        "has_transitions": report["transitions"] is not None,
    }
    print(canonical_json(stdout_summary).decode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
