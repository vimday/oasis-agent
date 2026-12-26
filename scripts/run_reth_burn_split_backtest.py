#!/usr/bin/env python3
"""Zero-RPC offline CLI for the frozen-orderbook rETH burn split counterfactual backtester.

Reads a retained ``oasis.reth-burn-panel.v1`` panel, a retained Wave 14
``oasis.reth-cl-tick-bitmap-probe.v1`` probe report, and an optional
``oasis.reth-burn-bribe-traces.v1`` dataset strictly (rejecting floats, ``NaN``/``Infinity``,
and duplicate keys), replays every observed mainnet burn against single-tick, bitmap
multi-tick, and light-inventory regimes, writes canonical JSON with ``report_sha256``, and
prints a compact JSON summary to stdout.

Hard safety invariants:
- Zero network, zero RPC, zero keys, zero signing, zero broadcasts, never reads ``.env``.
- Refuses to overwrite an existing ``--out`` file unless ``--overwrite`` is explicitly passed.
- Output carries ``schema: "oasis.reth-burn-split-backtest.v2"``,
  ``frozen_orderbook_counterfactual: true``, ``shadow_only: true``,
  ``execution_eligible: false``, ``release_permitted: false``, ``rpc_cost_usd: "0"``.
"""

import argparse
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from oasis_agent.fastpath.bridge import FastpathBridge, FastpathUnavailableError
from oasis_agent.fastpath.cl_multitick_router import DEFAULT_MAX_LEGS
from oasis_agent.fastpath.reth_split_backtest import (
    DEFAULT_BRIBE_QUANTILE,
    DEFAULT_EKUBO_ATOMIC_GAS,
    DEFAULT_INCREMENTAL_LEG_GAS,
    DEFAULT_INVENTORY_1D_GAS,
    DEFAULT_INVENTORY_CAP_RETH_WEI,
    DEFAULT_MAX_BASIS_STRESS_BPS,
    DEFAULT_SINGLE_ATOMIC_GAS,
    MEASURED_OSAKA_TRI_SPLIT_3LEG_GAS,
    ClSplitKernel,
    StrictJsonError,
    load_strict_json_file,
    run_split_backtest,
)
from oasis_agent.models.common import canonical_json


def _nonneg_int_arg(text: str) -> int:
    if not text.isdigit() or not text.isascii():
        raise argparse.ArgumentTypeError(f"expected non-negative base-10 integer, got {text!r}")
    return int(text)


def _signed_int_arg(text: str) -> int:
    body = text.removeprefix("-")
    if not body.isdigit() or not body.isascii():
        raise argparse.ArgumentTypeError(f"expected base-10 integer, got {text!r}")
    return int(text)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Zero-RPC counterfactual rETH burn split-routing backtester."
    )
    parser.add_argument(
        "--panel",
        type=Path,
        required=True,
        help="Path to retained oasis.reth-burn-panel.v1 panel.json",
    )
    parser.add_argument(
        "--probe",
        type=Path,
        required=True,
        help="Path to retained oasis.reth-cl-tick-bitmap-probe.v1 probe.json",
    )
    parser.add_argument(
        "--bribe-traces",
        type=Path,
        default=None,
        help="Optional path to retained oasis.reth-burn-bribe-traces.v1 bribe_traces.json",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Output path for canonical JSON backtest report",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        default=False,
        help="Allow overwriting an existing --out file",
    )
    parser.add_argument(
        "--split-extra-leg-gas",
        type=_nonneg_int_arg,
        default=DEFAULT_INCREMENTAL_LEG_GAS,
        help=f"Incremental gas per extra split leg (default: {DEFAULT_INCREMENTAL_LEG_GAS})",
    )
    parser.add_argument(
        "--single-atomic-gas",
        type=_nonneg_int_arg,
        default=DEFAULT_SINGLE_ATOMIC_GAS,
        help=f"Single-venue UniV3/UniV4 atomic gas (default: {DEFAULT_SINGLE_ATOMIC_GAS})",
    )
    parser.add_argument(
        "--ekubo-atomic-gas",
        type=_nonneg_int_arg,
        default=DEFAULT_EKUBO_ATOMIC_GAS,
        help=f"Single-venue Ekubo atomic gas (default: {DEFAULT_EKUBO_ATOMIC_GAS})",
    )
    parser.add_argument(
        "--tri-split-3leg-gas",
        type=_nonneg_int_arg,
        default=None,
        help=(
            "Total EVM gas for 3-leg routing, savings and net accounting "
            "(default: None, keeps single_atomic_gas + 2 * split_extra_leg_gas; "
            f"measured Osaka Anvil 3-leg EVM gas is {MEASURED_OSAKA_TRI_SPLIT_3LEG_GAS})"
        ),
    )
    parser.add_argument(
        "--inventory-1d-gas",
        type=_nonneg_int_arg,
        default=DEFAULT_INVENTORY_1D_GAS,
        help=f"Light-inventory 1d burn gas (default: {DEFAULT_INVENTORY_1D_GAS})",
    )
    parser.add_argument(
        "--inventory-cap-reth-wei",
        type=_nonneg_int_arg,
        default=DEFAULT_INVENTORY_CAP_RETH_WEI,
        help=f"Maximum burn size eligible for light inventory in rETH wei "
        f"(default: {DEFAULT_INVENTORY_CAP_RETH_WEI})",
    )
    parser.add_argument(
        "--max-basis-stress-bps",
        type=_signed_int_arg,
        default=DEFAULT_MAX_BASIS_STRESS_BPS,
        help=f"Maximum basis spread bps allowed for light inventory "
        f"(default: {DEFAULT_MAX_BASIS_STRESS_BPS})",
    )
    parser.add_argument(
        "--max-legs",
        type=_nonneg_int_arg,
        default=DEFAULT_MAX_LEGS,
        help=f"Maximum split legs (1..{DEFAULT_MAX_LEGS}, default: {DEFAULT_MAX_LEGS})",
    )
    parser.add_argument(
        "--bribe-quantile",
        choices=("p25", "p50", "p75", "p90"),
        default=DEFAULT_BRIBE_QUANTILE,
        help=f"Empirical builder payment quantile when --bribe-traces is given "
        f"(default: {DEFAULT_BRIBE_QUANTILE})",
    )
    parser.add_argument(
        "--bribe-share-bps",
        type=_nonneg_int_arg,
        default=None,
        help="Static builder payment bps of frozen ETH redeemed (only without --bribe-traces)",
    )
    parser.add_argument(
        "--use-rust-kernel",
        action="store_true",
        default=False,
        help=(
            "Run compiled Rust FastpathBridge.optimize_cl_split_ladder / "
            "optimize_cl_split with 0-wei parity check"
        ),
    )
    parser.add_argument(
        "--rust-parity-all",
        action="store_true",
        default=False,
        help="Verify 0-wei Rust/Python parity on every unique route key (needs --use-rust-kernel)",
    )
    parser.add_argument(
        "--compare-legacy-lp-fee",
        action="store_true",
        default=False,
        help=(
            "Also evaluate with UniV4 protocol_fee=0 (lp_fee_only) and emit "
            "protocol_fee_impact counterfactual delta attribution"
        ),
    )
    parser.add_argument(
        "--include-burn-rows",
        action="store_true",
        default=False,
        help="Include per-burn counterfactual replay rows in the output JSON",
    )
    return parser


def _write_canonical_json(out_path: Path, report: dict[str, Any], *, overwrite: bool) -> None:
    payload = canonical_json(report) + b"\n"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if overwrite:
        tmp_path = out_path.with_name(f".{out_path.name}.tmp")
        try:
            tmp_path.write_bytes(payload)
            tmp_path.replace(out_path)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink()
            raise
    else:
        with out_path.open("xb") as handle:
            handle.write(payload)


def execute_backtest_cli(
    args: argparse.Namespace,
    *,
    bridge_factory: Callable[[], ClSplitKernel] = FastpathBridge,
) -> dict[str, Any]:
    """Run the offline backtest from parsed CLI arguments and write ``args.out``."""
    out_path: Path = args.out
    if out_path.exists() and not args.overwrite:
        raise FileExistsError(
            f"refusing to overwrite existing output {out_path}; pass --overwrite to replace it"
        )
    if args.rust_parity_all and not args.use_rust_kernel:
        raise ValueError("--rust-parity-all requires --use-rust-kernel")

    panel_doc, panel_file_sha = load_strict_json_file(args.panel)
    probe_doc, probe_file_sha = load_strict_json_file(args.probe)
    bribe_doc: Any = None
    bribe_file_sha: str | None = None
    if args.bribe_traces is not None:
        bribe_doc, bribe_file_sha = load_strict_json_file(args.bribe_traces)

    bridge: ClSplitKernel | None = None
    if args.use_rust_kernel:
        bridge = bridge_factory()

    report = run_split_backtest(
        panel_doc,
        probe_doc,
        bribe_doc,
        bribe_share_bps=args.bribe_share_bps,
        bribe_quantile=args.bribe_quantile,
        incremental_leg_gas=args.split_extra_leg_gas,
        single_atomic_gas=args.single_atomic_gas,
        ekubo_atomic_gas=args.ekubo_atomic_gas,
        tri_split_3leg_gas=args.tri_split_3leg_gas,
        inventory_1d_gas=args.inventory_1d_gas,
        inventory_cap_reth_wei=args.inventory_cap_reth_wei,
        max_basis_stress_bps=args.max_basis_stress_bps,
        max_legs=args.max_legs,
        bridge=bridge,
        rust_parity_all=args.rust_parity_all,
        compare_legacy_lp_fee=args.compare_legacy_lp_fee,
        include_burn_rows=args.include_burn_rows,
        panel_file_sha256=panel_file_sha,
        probe_file_sha256=probe_file_sha,
        bribe_file_sha256=bribe_file_sha,
    )
    _write_canonical_json(out_path, report, overwrite=args.overwrite)
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        report = execute_backtest_cli(args)
    except (
        FileExistsError,
        FileNotFoundError,
        IsADirectoryError,
        StrictJsonError,
        FastpathUnavailableError,
        ValueError,
        TypeError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    summary: dict[str, Any] = {
        "out": str(args.out),
        "schema": report["schema"],
        "report_sha256": report["report_sha256"],
        "frozen_orderbook_counterfactual": report["frozen_orderbook_counterfactual"],
        "shadow_only": report["shadow_only"],
        "out_of_sample_eligible": report["out_of_sample_eligible"],
        "evaluation_scope": report["evaluation_scope"],
        "execution_eligible": report["execution_eligible"],
        "release_permitted": report["release_permitted"],
        "rpc_cost_usd": report["rpc_cost_usd"],
        "probe_block_number": report["provenance"]["probe_block_number"],
        "totals": report["totals"],
        "route_engine": report["route_engine"],
    }
    if "protocol_fee_impact" in report:
        summary["protocol_fee_impact"] = report["protocol_fee_impact"]
    print(canonical_json(summary).decode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
