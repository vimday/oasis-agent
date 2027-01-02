#!/usr/bin/env python3
"""Zero-RPC offline CLI for Wave 63 three-deep-pool Curve second-leg & EIP-170 evaluation.

Reads three pinned, fail-closed verified offline JSON artifacts:
- ``--cl-probe-json``: sealed ``oasis.reth-cl-tick-bitmap-probe.v1`` (Ekubo Direct ``ETH/rETH``)
- ``--wsteth-pools-json``: sealed ``oasis.reth-wsteth-pools-snapshot.v1`` (Ekubo ``ETH/wstETH`` +
  UniV4 ``wstETH/rETH``)
- ``--curve-venues-json``: sealed ``oasis.reth-curve-venues-probe.v1`` (``curve_wsteth_reth_crypto``
  verified quote ladder & reserve depth)

Evaluates Incumbent A (``dual_deep_sequential_2tx``), Candidate B
(``ekubo_plus_curve_wsteth_2tx``), and Candidate C (``tri_deep_sequential_3tx`` with exact
shared-pool sequential depletion on ``Ekubo ETH/wstETH``) in 100% pure Python integers, verifies
the sealed ``oasis.reth-tri-deep-curve-eval.v1`` report fail-closed, and writes atomic,
symlink-safe, non-overwriting JSON (and optional zero-float Markdown).

Hard safety invariants:
- ZERO network, ZERO RPC (``rpc_cost_usd_micros: 0``), ZERO ``.env`` reads, ZERO private keys,
  ZERO signing, ZERO broadcasts.
- 100% pure Python ``int`` accounting (ZERO ``float``, ZERO ``assert``, ZERO true-division ``/``).
- Exclusive atomic output writes (``O_CREAT | O_EXCL | O_NOFOLLOW`` staging + ``os.link``
  publish; refuses symlinks, symlink ancestors, input/output aliasing, and overwrites).
- Permanently locks ``shadow_only: true``, ``observation_only: true``, ``rpc_cost_usd_micros: 0``,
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
from oasis_agent.fastpath.reth_saturn_unlock_calendar import StrictJsonError, strict_json_loads
from oasis_agent.fastpath.reth_tri_deep_curve_eval import (
    DEFAULT_BASE_FEES_GWEI_STR,
    DEFAULT_CURVE_WSTETH_TX_BASE_GAS,
    DEFAULT_MAX_SAFE_RESERVE_UTILIZATION_BPS,
    DEFAULT_MIN_NET_GAIN_WEI_THRESHOLD,
    DEFAULT_SURGE_DEPOSITS_ETH_STR,
    DEFAULT_TARGET_CURVE_POOL_KEY,
    EIP170_EXECUTOR_REMAINING_BYTES,
    ESTIMATED_CURVE_ADAPTER_BYTECODE_BYTES,
    evaluate_reth_tri_deep_curve_eval,
    render_reth_tri_deep_curve_eval_markdown,
    verify_reth_tri_deep_curve_eval_report,
)
from oasis_agent.fastpath.reth_whale_exit_split import (
    parse_decimal_scaled_int,
    parse_decimal_sweep,
)
from oasis_agent.models.common import canonical_json, sha256_hex

MAX_INPUT_FILE_BYTES: Final[int] = 32 * 1024 * 1024
_EXCLUSIVE_STAGE_ATTEMPTS: Final[int] = 16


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
        candidate = parent.joinpath(f".tmp-tri-deep-curve-eval-{nonce}{suffix}")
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
            "Zero-RPC pure-integer three-deep-pool Curve second-leg & EIP-170 bytecode "
            "economic evaluator (oasis.reth-tri-deep-curve-eval.v1)."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--cl-probe-json",
        type=Path,
        required=True,
        help="Path to sealed oasis.reth-cl-tick-bitmap-probe.v1 JSON report",
    )
    parser.add_argument(
        "--wsteth-pools-json",
        type=Path,
        required=True,
        help="Path to sealed oasis.reth-wsteth-pools-snapshot.v1 JSON report",
    )
    parser.add_argument(
        "--curve-venues-json",
        type=Path,
        required=True,
        help="Path to sealed oasis.reth-curve-venues-probe.v1 JSON report",
    )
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
        help=(
            "Ekubo ETH/wstETH -> UniV4 wstETH/rETH 0d tx base gas "
            f"(default: {DEFAULT_WSTETH_TWO_HOP_0D_GAS})"
        ),
    )
    parser.add_argument(
        "--curve-wsteth-tx-base-gas",
        type=_pos_int_arg,
        default=DEFAULT_CURVE_WSTETH_TX_BASE_GAS,
        help=(
            "Conservative Ekubo ETH/wstETH -> Curve CryptoSwap exchange + burn tx base gas "
            f"(default: {DEFAULT_CURVE_WSTETH_TX_BASE_GAS})"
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
            "Optional gas overhead per crossed wstETH route tick (Ekubo ETH/wstETH + UniV4) "
            f"(default: {DEFAULT_WSTETH_PER_CROSSED_TICK_GAS})"
        ),
    )
    parser.add_argument(
        "--min-dual-leg-reth-wei",
        type=_nonneg_int_arg,
        default=DEFAULT_MIN_DUAL_LEG_RETH_WEI,
        help=(
            "Optional minimum per-leg rETH burn floor in wei (0 disables floor; "
            f"default: {DEFAULT_MIN_DUAL_LEG_RETH_WEI})"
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
        "--min-net-gain-wei-threshold",
        type=_pos_int_arg,
        default=DEFAULT_MIN_NET_GAIN_WEI_THRESHOLD,
        help=(
            "Minimum net profit gain in wei over Incumbent A to trigger adapter evaluation "
            f"(default: {DEFAULT_MIN_NET_GAIN_WEI_THRESHOLD})"
        ),
    )
    parser.add_argument(
        "--verdict-min-surge-eth",
        type=str,
        default="28",
        help="Minimum qualifying surge deposit in ETH for EIP-170 verdict window (default: 28)",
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
        default=ESTIMATED_CURVE_ADAPTER_BYTECODE_BYTES,
        help=(
            "Estimated bytecode footprint for Curve wstETH/rETH second-leg adapter "
            f"(default: {ESTIMATED_CURVE_ADAPTER_BYTECODE_BYTES})"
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


def execute_cli(args: argparse.Namespace) -> dict[str, Any]:
    """Validate inputs, run 0-RPC pure-integer evaluation, verify report, and write atomically."""
    _preflight_exclusive_output(args.output_json, "--output-json")
    if args.output_md is not None:
        _preflight_exclusive_output(args.output_md, "--output-md")
        if args.output_md.absolute() == args.output_json.absolute():
            raise ValueError("--output-md must differ from --output-json")

    input_paths = (
        args.cl_probe_json.absolute(),
        args.wsteth_pools_json.absolute(),
        args.curve_venues_json.absolute(),
    )
    output_paths = [args.output_json.absolute()]
    if args.output_md is not None:
        output_paths.append(args.output_md.absolute())
    for out_abs in output_paths:
        if out_abs in input_paths:
            raise ValueError(f"output path aliases an input artifact: {out_abs}")

    surge_deposits_eth_wei = parse_surge_deposits_eth(args.surge_deposits_eth)
    base_fees_wei = parse_decimal_sweep(args.base_fees_gwei, decimals=9, name="--base-fees-gwei")
    verdict_min_surge_eth_wei = parse_decimal_scaled_int(
        args.verdict_min_surge_eth, decimals=18, name="--verdict-min-surge-eth"
    )
    if verdict_min_surge_eth_wei <= 0:
        raise ValueError("--verdict-min-surge-eth must be positive")

    cl_probe_doc, cl_probe_sha = _load_strict_regular_json(args.cl_probe_json, "--cl-probe-json")
    wsteth_pools_doc, wsteth_pools_sha = _load_strict_regular_json(
        args.wsteth_pools_json, "--wsteth-pools-json"
    )
    curve_venues_doc, curve_venues_sha = _load_strict_regular_json(
        args.curve_venues_json, "--curve-venues-json"
    )

    report = evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl_probe_doc,
        wsteth_pools=wsteth_pools_doc,
        curve_venues=curve_venues_doc,
        target_curve_pool_key=args.target_curve_pool,
        exchange_rate_wad_override=args.exchange_rate_wad,
        surge_deposits_eth_wei=surge_deposits_eth_wei,
        base_fees_wei=base_fees_wei,
        ekubo_0d_gas=args.ekubo_0d_gas,
        wsteth_two_hop_0d_gas=args.wsteth_0d_gas,
        curve_wsteth_tx_base_gas=args.curve_wsteth_tx_base_gas,
        ekubo_per_crossed_tick_gas=args.ekubo_per_crossed_tick_gas,
        wsteth_per_crossed_tick_gas=args.wsteth_per_crossed_tick_gas,
        min_dual_leg_reth_wei=args.min_dual_leg_reth_wei,
        bribe_share_bps=args.bribe_share_bps,
        split_grid_steps=args.split_grid_steps,
        min_net_profit_wei=args.min_net_profit_wei,
        max_safe_reserve_utilization_bps=args.max_safe_reserve_utilization_bps,
        min_net_gain_wei_threshold=args.min_net_gain_wei_threshold,
        verdict_min_surge_eth_wei=verdict_min_surge_eth_wei,
        eip170_executor_remaining_bytes=args.eip170_remaining_bytes,
        estimated_curve_adapter_bytecode_bytes=args.estimated_curve_adapter_bytes,
        verify_input_sha256=True,
        cl_probe_file_sha256=cl_probe_sha,
        wsteth_pools_file_sha256=wsteth_pools_sha,
        curve_venues_file_sha256=curve_venues_sha,
    )

    if not verify_reth_tri_deep_curve_eval_report(report):
        raise RuntimeError("internal self-verification failed for tri-deep Curve evaluation report")

    md_content: str | None = None
    if args.output_md is not None:
        md_content = render_reth_tri_deep_curve_eval_markdown(report)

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
        "rpc_cost_usd_micros": report["rpc_cost_usd_micros"],
        "shadow_only": report["shadow_only"],
        "observation_only": report["observation_only"],
        "execution_eligible": report["execution_eligible"],
        "release_permitted": report["release_permitted"],
        "promotion_evaluated": report["promotion_evaluated"],
        "counts_toward_direct_5bps_gate": report["counts_toward_direct_5bps_gate"],
        "eip170_verdict": report["eip170_verdict"],
        "summary": report["summary"],
    }
    print(canonical_json(stdout_summary).decode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
