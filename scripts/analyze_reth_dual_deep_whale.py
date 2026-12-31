#!/usr/bin/env python3
"""Zero-RPC offline CLI for Wave 50 disjoint dual-deep-pool whale surge split analysis.

Reads a sealed ``oasis.reth-cl-tick-bitmap-probe.v1`` CL tick-bitmap snapshot (providing exact
Mainnet Ekubo Direct ``ETH/rETH`` multi-tick depth) plus at least one verified disjoint
``wstETH`` two-hop liquidity source:

- ``--wsteth-pools-json``: sealed ``oasis.reth-wsteth-pools-snapshot.v1`` explicit multi-tick
  Ekubo ``ETH/wstETH`` + UniV4 ``wstETH/rETH`` pool snapshot; OR
- ``--wsteth-forward-json``: sealed ``oasis.reth-wsteth-forward-shadow.v1``,
  ``reth_wsteth_two_hop_ladder.v1``, ``oasis.reth-wsteth-quote-table.v1``, or
  ``oasis.reth-wsteth-forward-replay.v1``; AND/OR
- ``--osaka-whale-drill-json``: sealed ``oasis.reth-whale-exit-osaka-drill.v1`` which
  auto-calibrates exact Osaka 0d gas (``ekubo_0d_gas`` and ``wsteth_two_hop_0d_gas``) and, when
  no separate ``wstETH`` pool/forward artifact is provided, calibrates an explicit conservative
  anchored constant-product ``wstETH`` two-hop curve.

Evaluates single-venue ``Ekubo Direct``, single-venue ``wstETH Two-Hop``, deployable-today
``dual_deep_sequential_2tx``, and counterfactual ``dual_deep_atomic_1tx_counterfactual`` across
every configured ``(surge_deposit_eth, base_fee_gwei)`` cell in 100% pure Python integers,
verifies the sealed ``oasis.reth-dual-deep-whale-split.v1`` report before disk write, and writes
atomic, symlink-safe, non-overwriting JSON (and optional Markdown).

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

from oasis_agent.fastpath.reth_dual_deep_whale import (
    DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS,
    DEFAULT_BASE_FEES_GWEI_STR,
    DEFAULT_BRIBE_SHARE_BPS,
    DEFAULT_EKUBO_0D_GAS,
    DEFAULT_MIN_NET_PROFIT_WEI,
    DEFAULT_OSAKA_ANCHOR_IMPACT_BPS,
    DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI,
    DEFAULT_SEQUENTIAL_2TX_GAS,
    DEFAULT_SPLIT_GRID_STEPS,
    DEFAULT_SURGE_DEPOSITS_ETH_STR,
    DEFAULT_WSTETH_TWO_HOP_0D_GAS,
    MAX_OSAKA_ANCHOR_IMPACT_BPS,
    MAX_SPLIT_GRID_STEPS,
    MIN_OSAKA_ANCHOR_IMPACT_BPS,
    MIN_SPLIT_GRID_STEPS,
    analyze_dual_deep_whale_splits,
    parse_decimal_sweep,
    parse_surge_deposits_eth,
    render_dual_deep_whale_markdown,
    verify_dual_deep_whale_report,
)
from oasis_agent.fastpath.reth_split_backtest import StrictJsonError, load_strict_json_file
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
        dir=parent, prefix=".tmp-dual-deep-whale-", suffix=suffix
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
            "Zero-RPC pure-integer multi-exit whale surge disjoint dual-deep-pool "
            "(Ekubo Direct + wstETH Two-Hop) split analyzer "
            "(oasis.reth-dual-deep-whale-split.v1)."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--cl-probe-json",
        type=Path,
        required=True,
        help="Path to sealed oasis.reth-cl-tick-bitmap-probe.v1 JSON report",
    )
    wsteth_group = parser.add_mutually_exclusive_group(required=False)
    wsteth_group.add_argument(
        "--wsteth-forward-json",
        type=Path,
        default=None,
        help=(
            "Optional path to sealed oasis.reth-wsteth-forward-shadow.v1, "
            "reth_wsteth_two_hop_ladder.v1, oasis.reth-wsteth-quote-table.v1, or "
            "oasis.reth-wsteth-forward-replay.v1 JSON"
        ),
    )
    wsteth_group.add_argument(
        "--wsteth-pools-json",
        type=Path,
        default=None,
        help=(
            "Optional path to sealed oasis.reth-wsteth-pools-snapshot.v1 multi-tick "
            "Ekubo ETH/wstETH + UniV4 wstETH/rETH pool snapshot JSON"
        ),
    )
    parser.add_argument(
        "--osaka-whale-drill-json",
        type=Path,
        default=None,
        help=(
            "Optional path to sealed oasis.reth-whale-exit-osaka-drill.v1 JSON "
            "(auto-calibrates Osaka gas and provides anchored wstETH curve if no "
            "--wsteth-pools-json or --wsteth-forward-json is supplied)"
        ),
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
        default=None,
        help=(
            "Optional explicit Ekubo Direct 0d gas override "
            f"(default: Osaka drill or {DEFAULT_EKUBO_0D_GAS})"
        ),
    )
    parser.add_argument(
        "--wsteth-0d-gas",
        type=_pos_int_arg,
        default=None,
        help=(
            "Optional explicit wstETH Two-Hop 0d gas override "
            f"(default: Osaka drill or {DEFAULT_WSTETH_TWO_HOP_0D_GAS})"
        ),
    )
    parser.add_argument(
        "--sequential-2tx-gas",
        type=_pos_int_arg,
        default=None,
        help=(
            "Optional explicit sequential 2-tx bundle gas override "
            f"(default: ekubo_0d_gas + wsteth_0d_gas = {DEFAULT_SEQUENTIAL_2TX_GAS})"
        ),
    )
    parser.add_argument(
        "--atomic-1tx-counterfactual-gas",
        type=_pos_int_arg,
        default=DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS,
        help=(
            "Counterfactual combined 1-tx Solidity entrypoint gas schedule "
            f"(default: {DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS})"
        ),
    )
    parser.add_argument(
        "--bribe-share-bps",
        type=_nonneg_int_arg,
        default=DEFAULT_BRIBE_SHARE_BPS,
        help=f"Maximum policy bribe cap in bps of net profit (default: {DEFAULT_BRIBE_SHARE_BPS})",
    )
    parser.add_argument(
        "--split-grid-steps",
        type=_pos_int_arg,
        default=DEFAULT_SPLIT_GRID_STEPS,
        help=(
            f"Disjoint split optimizer grid resolution ({MIN_SPLIT_GRID_STEPS}.."
            f"{MAX_SPLIT_GRID_STEPS}, default: {DEFAULT_SPLIT_GRID_STEPS})"
        ),
    )
    parser.add_argument(
        "--min-net-profit-wei",
        type=_nonneg_int_arg,
        default=DEFAULT_MIN_NET_PROFIT_WEI,
        help=f"Minimum net profit threshold in wei (default: {DEFAULT_MIN_NET_PROFIT_WEI})",
    )
    parser.add_argument(
        "--osaka-anchor-impact-bps",
        type=_pos_int_arg,
        default=DEFAULT_OSAKA_ANCHOR_IMPACT_BPS,
        help=(
            "Conservative anchor price-impact bps for Osaka-drill-anchored constant-product "
            f"wstETH curve ({MIN_OSAKA_ANCHOR_IMPACT_BPS}..{MAX_OSAKA_ANCHOR_IMPACT_BPS}, "
            f"default: {DEFAULT_OSAKA_ANCHOR_IMPACT_BPS})"
        ),
    )
    parser.add_argument(
        "--recommend-1tx-savings-threshold-wei",
        type=_pos_int_arg,
        default=DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI,
        help=(
            "Minimum winning 1-tx gas savings in wei to recommend a new 1-tx entrypoint when "
            f"no winner flips occur (default: {DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI})"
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
        help="Optional new output path for pure-integer Markdown summary",
    )
    return parser


def execute_cli(args: argparse.Namespace) -> dict[str, Any]:
    """Validate inputs, run pure-integer analysis, verify report, and write outputs atomically."""
    if (
        args.wsteth_forward_json is None
        and args.wsteth_pools_json is None
        and args.osaka_whale_drill_json is None
    ):
        raise ValueError(
            "must provide at least one of --wsteth-pools-json, --wsteth-forward-json, "
            "or --osaka-whale-drill-json"
        )

    _preflight_exclusive_output(args.output_json, "--output-json")
    if args.output_md is not None:
        _preflight_exclusive_output(args.output_md, "--output-md")
        if args.output_md.absolute() == args.output_json.absolute():
            raise ValueError("--output-md must differ from --output-json")

    surge_deposits_eth_wei = parse_surge_deposits_eth(args.surge_deposits_eth)
    base_fees_wei = parse_decimal_sweep(args.base_fees_gwei, decimals=9, name="--base-fees-gwei")

    cl_probe_doc, cl_probe_sha = _load_verified_input(args.cl_probe_json, "--cl-probe-json")

    wsteth_forward_doc: Mapping[str, Any] | None = None
    wsteth_pools_doc: Mapping[str, Any] | None = None
    wsteth_file_sha: str | None = None
    if args.wsteth_pools_json is not None:
        wsteth_pools_doc, wsteth_file_sha = _load_verified_input(
            args.wsteth_pools_json, "--wsteth-pools-json"
        )
    elif args.wsteth_forward_json is not None:
        wsteth_forward_doc, wsteth_file_sha = _load_verified_input(
            args.wsteth_forward_json, "--wsteth-forward-json"
        )

    osaka_drill_doc: Mapping[str, Any] | None = None
    osaka_drill_sha: str | None = None
    if args.osaka_whale_drill_json is not None:
        osaka_drill_doc, osaka_drill_sha = _load_verified_input(
            args.osaka_whale_drill_json, "--osaka-whale-drill-json"
        )

    report = analyze_dual_deep_whale_splits(
        cl_probe=cl_probe_doc,
        wsteth_forward=wsteth_forward_doc,
        wsteth_pools=wsteth_pools_doc,
        osaka_whale_drill=osaka_drill_doc,
        exchange_rate_wad_override=args.exchange_rate_wad,
        surge_deposits_eth_wei=surge_deposits_eth_wei,
        base_fees_wei=base_fees_wei,
        ekubo_0d_gas_override=args.ekubo_0d_gas,
        wsteth_two_hop_0d_gas_override=args.wsteth_0d_gas,
        sequential_2tx_gas_override=args.sequential_2tx_gas,
        atomic_1tx_counterfactual_gas=args.atomic_1tx_counterfactual_gas,
        bribe_share_bps=args.bribe_share_bps,
        split_grid_steps=args.split_grid_steps,
        min_net_profit_wei=args.min_net_profit_wei,
        osaka_anchor_impact_bps=args.osaka_anchor_impact_bps,
        recommend_1tx_savings_threshold_wei=args.recommend_1tx_savings_threshold_wei,
        verify_input_sha256=True,
        cl_probe_file_sha256=cl_probe_sha,
        wsteth_source_file_sha256=wsteth_file_sha,
        osaka_whale_drill_file_sha256=osaka_drill_sha,
    )

    if not verify_dual_deep_whale_report(report):
        raise RuntimeError("internal self-verification failed for dual-deep whale split report")

    md_content: str | None = None
    if args.output_md is not None:
        md_content = render_dual_deep_whale_markdown(report)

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
