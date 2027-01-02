#!/usr/bin/env python3
"""Zero-RPC offline CLI for Wave 64 Track 3 unsigned 3-tx sequential PBS bundle specs.

Reads a fail-closed verified ``oasis.reth-tri-deep-curve-eval.v1`` JSON report
(``--tri-deep-eval-json``) and an optional verified ``oasis.reth-fluid-wsteth-probe.v1`` JSON
report (``--fluid-probe-json``):

- With ``--fluid-probe-json``: builds a 5-pool-disjoint ``tri_deep_fluid_disjoint_3tx`` spec
  (``ekubo_eth_reth`` + ``ekubo_eth_wsteth``/``univ4_wsteth_reth`` +
  ``fluid_wsteth_eth_dex1``/``curve_wsteth_reth_crypto``) with conservative Fluid-disjoint ``tx3``
  headroom, ``unique_pool_count == 5``, ``pool_overlap_count == 0``, and
  ``self_bid_collisions_admitted == 0``.
- Without ``--fluid-probe-json``: builds a ``tri_deep_shared_ekubo_3tx`` spec with explicit
  shared-pool sequential-depletion accounting on ``ekubo_eth_wsteth``
  (``sequential_depletion_accounted == True``).

Supports both pure-integer 0-wei-conserving bribe policies (``proportional_net_profit`` and
``reverse_waterfall_final_tx``), verifies the sealed ``oasis.reth-tri-deep-3tx-shadow-bundle.v1``
report fail-closed, and writes symlink-safe exclusive atomic JSON (and optional zero-float
Markdown).

Hard safety invariants:
- ZERO network, ZERO RPC (``rpc_cost_usd_micros: 0``), ZERO ``.env`` reads, ZERO keys,
  ZERO signing, ZERO raw signed transactions, ZERO broadcasts.
- 100% pure Python ``int`` arithmetic (ZERO ``float``, ZERO ``assert``, ZERO true-division ``/``).
- Exclusive atomic output writes (``O_CREAT | O_EXCL | O_NOFOLLOW`` staging + ``os.link``
  publish; refuses symlinks, symlink ancestors, input/output aliasing, and overwrites).
- Permanently locks ``shadow_only: true``, ``observation_only: true``, ``unsigned_only: true``,
  ``raw_signed_tx_present: false``, ``broadcast_attempted: false``, ``rpc_cost_usd_micros: 0``,
  ``execution_eligible: false``, ``release_permitted: false``, ``promotion_evaluated: false``,
  and ``counts_toward_direct_5bps_gate: false``.
"""

import argparse
import os
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

# Keep the direct script entry point usable outside the repository working directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.fastpath.reth_saturn_unlock_calendar import StrictJsonError, strict_json_loads
from oasis_agent.fastpath.reth_tri_deep_3tx_pbs import (
    BRIBE_POLICY_PROPORTIONAL,
    BRIBE_POLICY_REVERSE_WATERFALL,
    CANONICAL_3TX_PBS_BUILDERS,
    DEFAULT_BRIBE_POLICY,
    build_tri_deep_3tx_shadow_bundle_from_eval,
    render_tri_deep_3tx_shadow_bundle_markdown,
    verify_tri_deep_3tx_shadow_bundle_report,
)
from oasis_agent.fastpath.reth_whale_exit_split import parse_decimal_scaled_int
from oasis_agent.models.common import canonical_json, sha256_hex

MAX_INPUT_FILE_BYTES: Final[int] = 32 * 1024 * 1024
_EXCLUSIVE_STAGE_ATTEMPTS: Final[int] = 16
DEFAULT_SURGE_ETH_STR: Final[str] = "112"
DEFAULT_BASE_FEE_GWEI_STR: Final[str] = "0.25"
DEFAULT_BUILDERS_STR: Final[str] = ",".join(CANONICAL_3TX_PBS_BUILDERS)


def _nonneg_int_arg(text: str) -> int:
    if not text or not text.isdigit() or not text.isascii():
        raise argparse.ArgumentTypeError(f"expected non-negative base-10 integer, got {text!r}")
    return int(text, 10)


def _pos_int_arg(text: str) -> int:
    value = _nonneg_int_arg(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"expected positive base-10 integer, got {text!r}")
    return value


def _parse_builders_csv(raw: str) -> tuple[str, ...]:
    parts = [part.strip() for part in raw.split(",")]
    if not parts or any(not part for part in parts):
        raise ValueError(f"--builders must be a non-empty comma-separated list, got {raw!r}")
    return tuple(parts)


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
        candidate = parent.joinpath(f".tmp-tri-deep-3tx-pbs-{nonce}{suffix}")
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
            "Zero-RPC pure-integer 3-tx non-splitting sequential PBS bundle specification, "
            "5-pool disjointness ledger, and reverse-waterfall bribe concentration builder "
            "(oasis.reth-tri-deep-3tx-shadow-bundle.v1)."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--tri-deep-eval-json",
        type=Path,
        required=True,
        help="Path to verified oasis.reth-tri-deep-curve-eval.v1 JSON report",
    )
    parser.add_argument(
        "--fluid-probe-json",
        type=Path,
        default=None,
        help=(
            "Optional path to verified oasis.reth-fluid-wsteth-probe.v1 JSON report "
            "(enables 5-pool-disjoint tri_deep_fluid_disjoint_3tx mode)"
        ),
    )
    parser.add_argument(
        "--surge-eth",
        type=str,
        default=DEFAULT_SURGE_ETH_STR,
        help=(
            "Positive decimal ETH surge deposit present in --tri-deep-eval-json "
            f"(default: {DEFAULT_SURGE_ETH_STR})"
        ),
    )
    parser.add_argument(
        "--base-fee-gwei",
        type=str,
        default=DEFAULT_BASE_FEE_GWEI_STR,
        help=(
            "Non-negative decimal base fee in Gwei present in --tri-deep-eval-json "
            f"(default: {DEFAULT_BASE_FEE_GWEI_STR})"
        ),
    )
    parser.add_argument(
        "--bribe-policy",
        type=str,
        choices=(BRIBE_POLICY_PROPORTIONAL, BRIBE_POLICY_REVERSE_WATERFALL),
        default=DEFAULT_BRIBE_POLICY,
        help=(
            "Pure-integer 0-wei-conserving bribe allocation policy "
            f"(default: {DEFAULT_BRIBE_POLICY})"
        ),
    )
    parser.add_argument(
        "--bribe-share-bps",
        type=_nonneg_int_arg,
        default=None,
        help=(
            "Optional bribe share in bps (0..10000); defaults to tri-deep-eval report "
            "parameters.bribe_share_bps"
        ),
    )
    parser.add_argument(
        "--base-nonce",
        type=_nonneg_int_arg,
        default=0,
        help="Starting strict sequential EOA nonce for tx1 (tx2=base+1, tx3=base+2; default: 0)",
    )
    parser.add_argument(
        "--builders",
        type=str,
        default=DEFAULT_BUILDERS_STR,
        help=f"Comma-separated canonical PBS builders (default: {DEFAULT_BUILDERS_STR})",
    )
    parser.add_argument(
        "--timestamp",
        type=_pos_int_arg,
        default=None,
        help="Optional explicit positive Unix timestamp override for PBS bundle preview",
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
        help="Optional new output path for zero-float Markdown report",
    )
    return parser


def execute_cli(args: argparse.Namespace) -> dict[str, Any]:
    """Validate inputs, build 3-tx PBS shadow bundle spec, self-verify, and write atomically."""
    _preflight_exclusive_output(args.output_json, "--output-json")
    if args.output_md is not None:
        _preflight_exclusive_output(args.output_md, "--output-md")
        if args.output_md.absolute() == args.output_json.absolute():
            raise ValueError("--output-md must differ from --output-json")

    input_paths: list[Path] = [args.tri_deep_eval_json.absolute()]
    if args.fluid_probe_json is not None:
        input_paths.append(args.fluid_probe_json.absolute())
    output_paths: list[Path] = [args.output_json.absolute()]
    if args.output_md is not None:
        output_paths.append(args.output_md.absolute())
    for out_abs in output_paths:
        if out_abs in input_paths:
            raise ValueError(f"output path aliases an input artifact: {out_abs}")

    surge_deposit_eth_wei = parse_decimal_scaled_int(
        args.surge_eth, decimals=18, name="--surge-eth"
    )
    if surge_deposit_eth_wei <= 0:
        raise ValueError("--surge-eth must be positive")
    base_fee_wei = parse_decimal_scaled_int(args.base_fee_gwei, decimals=9, name="--base-fee-gwei")
    builder_targets = _parse_builders_csv(args.builders)

    eval_doc, eval_file_sha = _load_strict_regular_json(
        args.tri_deep_eval_json, "--tri-deep-eval-json"
    )
    fluid_doc: Mapping[str, Any] | None = None
    fluid_file_sha: str | None = None
    if args.fluid_probe_json is not None:
        fluid_doc, fluid_file_sha = _load_strict_regular_json(
            args.fluid_probe_json, "--fluid-probe-json"
        )

    report = build_tri_deep_3tx_shadow_bundle_from_eval(
        tri_deep_eval=eval_doc,
        surge_deposit_eth_wei=surge_deposit_eth_wei,
        base_fee_wei=base_fee_wei,
        fluid_probe=fluid_doc,
        bribe_policy=args.bribe_policy,
        bribe_share_bps=args.bribe_share_bps,
        base_nonce=args.base_nonce,
        builder_targets=builder_targets,
        reference_timestamp_override=args.timestamp,
        tri_deep_eval_file_sha256=eval_file_sha,
        fluid_probe_file_sha256=fluid_file_sha,
    )

    if not verify_tri_deep_3tx_shadow_bundle_report(report):
        raise RuntimeError("internal self-verification failed for tri-deep 3-tx shadow bundle")

    md_content: str | None = None
    if args.output_md is not None:
        md_content = render_tri_deep_3tx_shadow_bundle_markdown(report)

    write_exclusive_canonical_json(args.output_json, report)
    if args.output_md is not None and md_content is not None:
        write_exclusive_markdown(args.output_md, md_content)
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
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

    stdout_summary: dict[str, Any] = {
        "output_json": str(args.output_json),
        "output_md": None if args.output_md is None else str(args.output_md),
        "schema": report["schema"],
        "report_sha256": report["report_sha256"],
        "spec_sha256": report["pbs_bundle_spec"]["spec_sha256"],
        "architecture_mode": report["architecture_mode"],
        "shadow_only": report["shadow_only"],
        "observation_only": report["observation_only"],
        "unsigned_only": report["unsigned_only"],
        "raw_signed_tx_present": report["raw_signed_tx_present"],
        "broadcast_attempted": report["broadcast_attempted"],
        "rpc_cost_usd_micros": report["rpc_cost_usd_micros"],
        "execution_eligible": report["execution_eligible"],
        "release_permitted": report["release_permitted"],
        "promotion_evaluated": report["promotion_evaluated"],
        "counts_toward_direct_5bps_gate": report["counts_toward_direct_5bps_gate"],
        "summary": report["summary"],
    }
    print(canonical_json(stdout_summary).decode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
