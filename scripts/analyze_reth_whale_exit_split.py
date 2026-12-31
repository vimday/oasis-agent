#!/usr/bin/env python3
"""Zero-RPC offline CLI for Wave 48 0d whale minipool full-exit split backrun analysis.

Reads a sealed ``oasis.reth-cl-tick-bitmap-probe.v1`` CL tick-depth snapshot, EITHER a sealed
``oasis.reth-inflow-taxonomy-probe.v1`` report OR explicit ``--exit-deposits-eth-wei`` wei
values, plus optional sealed ``oasis.reth-dynamic-pbs-drill.v1`` Osaka gas calibration and
optional verified ``wstETH`` two-hop quotes, evaluates all 5 ``0d`` execution strategies across
the configured ``(base_fee, inventory_cap)`` sweep in 100% pure Python integers, verifies the
sealed ``oasis.reth-whale-exit-split-analysis.v1`` report before disk write, and writes atomic,
symlink-safe, non-overwriting JSON (and optional Markdown).

Hard safety invariants:
- Zero network, zero RPC (``rpc_cost_usd_micros: 0``), zero ``.env`` reads, zero private keys,
  zero signing, zero broadcasts.
- 100% pure Python ``int`` accounting (ZERO ``float``, ZERO ``assert``).
- Refuses symlinks, symlink ancestors, and output overwrites on ``--output-json`` / ``--output-md``.
- Locks ``shadow_only: true``, ``execution_eligible: false``, ``release_permitted: false``,
  ``promotion_evaluated: false``, ``counts_toward_direct_5bps_gate: false``.
"""

import argparse
import os
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

# Keep the direct script entry point usable outside the repository working directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.fastpath.cl_multitick_router import DEFAULT_MAX_LEGS
from oasis_agent.fastpath.reth_split_backtest import StrictJsonError, load_strict_json_file
from oasis_agent.fastpath.reth_whale_exit_split import (
    DEFAULT_BASE_FEES_GWEI_STR,
    DEFAULT_BRIBE_SHARE_BPS,
    DEFAULT_DIRECT_V3V4_0D_GAS,
    DEFAULT_EKUBO_0D_GAS,
    DEFAULT_INCREMENTAL_LEG_GAS,
    DEFAULT_INVENTORY_0D_GAS,
    DEFAULT_INVENTORY_CAPS_RETH_STR,
    DEFAULT_INVENTORY_REFILL_COST_BPS,
    DEFAULT_MIN_NET_PROFIT_WEI,
    DEFAULT_WSTETH_0D_GAS,
    analyze_whale_exit_splits,
    parse_decimal_sweep,
    parse_uint_wei_list,
    render_whale_exit_split_markdown,
    verify_whale_exit_split_report,
)
from oasis_agent.models.common import canonical_json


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
        dir=parent, prefix=".tmp-whale-exit-split-", suffix=suffix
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


def _load_verified_input(path: Path, label: str) -> tuple[Mapping[str, Any], str]:
    _reject_symlink_ancestors(path, label)
    doc, file_sha = load_strict_json_file(path)
    if not isinstance(doc, Mapping):
        raise ValueError(f"{label} root must be a JSON object")
    return doc, file_sha


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Zero-RPC pure-integer 0d whale minipool full-exit split backrun & "
            "capital-efficiency analyzer (oasis.reth-whale-exit-split-analysis.v1)."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--cl-probe-json",
        type=Path,
        required=True,
        help="Path to sealed oasis.reth-cl-tick-bitmap-probe.v1 JSON report",
    )
    exit_group = parser.add_mutually_exclusive_group(required=True)
    exit_group.add_argument(
        "--inflow-taxonomy-json",
        type=Path,
        default=None,
        help="Path to sealed oasis.reth-inflow-taxonomy-probe.v1 JSON report",
    )
    exit_group.add_argument(
        "--exit-deposits-eth-wei",
        type=str,
        default=None,
        help="Comma-separated positive integer exit deposit amounts in ETH wei",
    )
    parser.add_argument(
        "--wsteth-forward-json",
        type=Path,
        default=None,
        help=(
            "Optional path to sealed oasis.reth-wsteth-forward-shadow.v1, "
            "reth_wsteth_two_hop_ladder.v1, or oasis.reth-wsteth-quote-table.v1 JSON"
        ),
    )
    parser.add_argument(
        "--pbs-drill-json",
        type=Path,
        default=None,
        help=(
            "Optional path to sealed oasis.reth-dynamic-pbs-drill.v1 JSON to auto-calibrate "
            "0d inventory/Ekubo/wstETH Osaka gas"
        ),
    )
    parser.add_argument(
        "--exchange-rate-wad",
        type=_pos_int_arg,
        default=None,
        help="Optional positive integer rETH exchange rate override in WAD (1e18)",
    )
    parser.add_argument(
        "--base-fees-gwei",
        type=str,
        default=DEFAULT_BASE_FEES_GWEI_STR,
        help=(
            "Comma-separated base fees in decimal Gwei parsed strictly to integer wei "
            f"(default: {DEFAULT_BASE_FEES_GWEI_STR})"
        ),
    )
    parser.add_argument(
        "--inventory-caps-reth",
        type=str,
        default=DEFAULT_INVENTORY_CAPS_RETH_STR,
        help=(
            "Comma-separated inventory caps in decimal rETH parsed strictly to integer wei "
            f"(default: {DEFAULT_INVENTORY_CAPS_RETH_STR})"
        ),
    )
    parser.add_argument(
        "--bribe-share-bps",
        type=_nonneg_int_arg,
        default=DEFAULT_BRIBE_SHARE_BPS,
        help=f"Maximum policy bribe cap in bps of net profit (default: {DEFAULT_BRIBE_SHARE_BPS})",
    )
    parser.add_argument(
        "--min-net-profit-wei",
        type=_nonneg_int_arg,
        default=DEFAULT_MIN_NET_PROFIT_WEI,
        help=f"Minimum net profit threshold in wei (default: {DEFAULT_MIN_NET_PROFIT_WEI})",
    )
    parser.add_argument(
        "--inventory-refill-cost-bps",
        type=_nonneg_int_arg,
        default=DEFAULT_INVENTORY_REFILL_COST_BPS,
        help=(
            "Optional refill surcharge bps on top of multi-venue CL refill quote "
            f"(default: {DEFAULT_INVENTORY_REFILL_COST_BPS})"
        ),
    )
    parser.add_argument(
        "--max-legs",
        type=_pos_int_arg,
        default=DEFAULT_MAX_LEGS,
        help=(
            f"Maximum multi-venue CL split legs (1..{DEFAULT_MAX_LEGS}, "
            f"default: {DEFAULT_MAX_LEGS})"
        ),
    )
    parser.add_argument(
        "--inventory-0d-gas",
        type=_pos_int_arg,
        default=None,
        help=(
            f"Explicit 0d inventory gas override (default: PBS drill or {DEFAULT_INVENTORY_0D_GAS})"
        ),
    )
    parser.add_argument(
        "--ekubo-0d-gas",
        type=_pos_int_arg,
        default=None,
        help=(
            f"Explicit 0d Ekubo single gas override (default: PBS drill or {DEFAULT_EKUBO_0D_GAS})"
        ),
    )
    parser.add_argument(
        "--direct-v3v4-0d-gas",
        type=_pos_int_arg,
        default=None,
        help=f"Explicit 0d UniV3/UniV4 single gas override (default: {DEFAULT_DIRECT_V3V4_0D_GAS})",
    )
    parser.add_argument(
        "--incremental-leg-gas",
        type=_nonneg_int_arg,
        default=None,
        help=(
            f"Explicit incremental split leg gas override (default: {DEFAULT_INCREMENTAL_LEG_GAS})"
        ),
    )
    parser.add_argument(
        "--wsteth-0d-gas",
        type=_pos_int_arg,
        default=None,
        help=(
            "Explicit 0d wstETH two-hop gas override "
            f"(default: PBS drill or {DEFAULT_WSTETH_0D_GAS})"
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
        help="Optional new output path for human-readable Markdown summary",
    )
    return parser


def execute_cli(args: argparse.Namespace) -> dict[str, Any]:
    """Validate inputs, run pure-integer analysis, verify report, and write outputs atomically."""
    _preflight_exclusive_output(args.output_json, "--output-json")
    if args.output_md is not None:
        _preflight_exclusive_output(args.output_md, "--output-md")
        if args.output_md.absolute() == args.output_json.absolute():
            raise ValueError("--output-md must differ from --output-json")

    base_fees_wei = parse_decimal_sweep(args.base_fees_gwei, decimals=9, name="--base-fees-gwei")
    inventory_caps_reth_wei = parse_decimal_sweep(
        args.inventory_caps_reth, decimals=18, name="--inventory-caps-reth"
    )

    cl_probe_doc, cl_probe_sha = _load_verified_input(args.cl_probe_json, "--cl-probe-json")

    taxonomy_doc: Mapping[str, Any] | None = None
    taxonomy_file_sha: str | None = None
    exit_deposits: tuple[int, ...] | None = None
    if args.inflow_taxonomy_json is not None:
        taxonomy_doc, taxonomy_file_sha = _load_verified_input(
            args.inflow_taxonomy_json, "--inflow-taxonomy-json"
        )
    elif args.exit_deposits_eth_wei is not None:
        exit_deposits = parse_uint_wei_list(
            args.exit_deposits_eth_wei, name="--exit-deposits-eth-wei"
        )
    else:
        raise ValueError("one of --inflow-taxonomy-json or --exit-deposits-eth-wei is required")

    wsteth_doc: Mapping[str, Any] | None = None
    wsteth_file_sha: str | None = None
    if args.wsteth_forward_json is not None:
        wsteth_doc, wsteth_file_sha = _load_verified_input(
            args.wsteth_forward_json, "--wsteth-forward-json"
        )

    pbs_doc: Mapping[str, Any] | None = None
    pbs_file_sha: str | None = None
    if args.pbs_drill_json is not None:
        pbs_doc, pbs_file_sha = _load_verified_input(args.pbs_drill_json, "--pbs-drill-json")

    report = analyze_whale_exit_splits(
        cl_probe=cl_probe_doc,
        inflow_taxonomy=taxonomy_doc,
        exit_deposits_eth_wei=exit_deposits,
        wsteth_quotes=wsteth_doc,
        pbs_drill=pbs_doc,
        exchange_rate_wad_override=args.exchange_rate_wad,
        base_fees_wei=base_fees_wei,
        inventory_caps_reth_wei=inventory_caps_reth_wei,
        bribe_share_bps=args.bribe_share_bps,
        min_net_profit_wei=args.min_net_profit_wei,
        inventory_refill_cost_bps=args.inventory_refill_cost_bps,
        max_legs=args.max_legs,
        inventory_0d_gas_override=args.inventory_0d_gas,
        ekubo_0d_gas_override=args.ekubo_0d_gas,
        direct_v3v4_0d_gas_override=args.direct_v3v4_0d_gas,
        incremental_leg_gas_override=args.incremental_leg_gas,
        wsteth_0d_gas_override=args.wsteth_0d_gas,
        verify_input_sha256=True,
        cl_probe_file_sha256=cl_probe_sha,
        inflow_taxonomy_file_sha256=taxonomy_file_sha,
        wsteth_file_sha256=wsteth_file_sha,
        pbs_drill_file_sha256=pbs_file_sha,
    )

    if not verify_whale_exit_split_report(report):
        raise RuntimeError("internal self-verification failed for whale exit split report")

    md_content: str | None = None
    if args.output_md is not None:
        md_content = render_whale_exit_split_markdown(report)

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
        "shadow_only": report["shadow_only"],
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
