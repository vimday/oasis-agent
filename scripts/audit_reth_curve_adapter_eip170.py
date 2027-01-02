#!/usr/bin/env python3
"""Read-only 0-RPC pre-contract EIP-170 bytecode audit & packed calldata codec CLI.

Evaluates whether ``OasisAtomicRethBurnExecutor`` can safely host a monolithic
``curve_wsteth_reth_crypto`` (``0x2570f1bd5d2735314fc102eb12fc1afe9e6e7193``) second-leg adapter
BEFORE any Solidity contract is touched:

1. Reads an existing compiled Foundry artifact (default
   ``contracts/out/OasisAtomicRethBurnExecutor.sol/OasisAtomicRethBurnExecutor.json``) strictly
   read-only (NEVER invokes ``forge`` or mutates any contract).
2. Validates the exact ``146 B`` zero-ABI-overhead packed calldata codec
   (``ekubo_wsteth_curve_2hop``, non-colliding selector ``0xbb890557``) with round-trip decode and
   EIP-2028 / EIP-7623 calldata gas floor accounting.
3. Projects component-level EIP-170 / EIP-3860 bytecode usage against the ``1,024 B`` safe margin
   floor and optionally gates readiness on a fail-closed verified Wave 65 rolling monitor report
   (``oasis.reth-tri-deep-fluid-disjoint-monitor.v1``).
4. Self-verifies via ``verify_reth_curve_adapter_eip170_audit_report`` and writes canonical JSON
   (and optional zero-float Markdown) via symlink-safe exclusive atomic staging + ``os.link``.

Hard safety invariants:
- ZERO contract modifications (``contract_modified: False``), ZERO compilation, ZERO RPC
  (``rpc_requests_used: 0``, ``rpc_cost_usd_micros: 0``), ZERO private keys, ZERO signing, ZERO
  broadcasts, ZERO ``.env`` reads.
- 100% pure Python ``int`` accounting (ZERO ``float``, ZERO ``assert``, ZERO true-division).
- Exclusive atomic writes refuse symlinks, symlink ancestors, aliasing, and overwrites.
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

from oasis_agent.fastpath.reth_curve_adapter_spec import (
    DEFAULT_COMPILER_OPTIMIZER_CONTINGENCY_BYTES,
    DEFAULT_CURVE_APPROVE_AND_EXCHANGE_BYTES,
    DEFAULT_DISPATCH_AND_DECODE_BYTES,
    DEFAULT_EKUBO_FIRST_HOP_REUSE_BYTES,
    DEFAULT_EXECUTOR_ARTIFACT_RELPATH,
    DEFAULT_PROFIT_GUARD_AND_BRIBE_REUSE_BYTES,
    DEFAULT_RETH_DELTA_AND_BURN_REUSE_BYTES,
    DEFAULT_REVERT_ERROR_SELECTORS_BYTES,
    DEFAULT_SAMPLE_COINBASE_BRIBE_WEI,
    DEFAULT_SAMPLE_DEADLINE,
    DEFAULT_SAMPLE_ETH_FLASH_IN_WEI,
    DEFAULT_SAMPLE_MIN_PROFIT_WEI,
    DEFAULT_SAMPLE_MIN_RETH_OUT_WEI,
    DEFAULT_SAMPLE_MIN_WSTETH_OUT_WEI,
    DEFAULT_SAMPLE_RETH_BURN_WEI,
    MAX_ARTIFACT_FILE_BYTES,
    PINNED_CURVE_I_INDEX,
    PINNED_CURVE_J_INDEX,
    PINNED_CURVE_POOL_ADDRESS,
    SAFE_MARGIN_FLOOR_BYTES,
    CurveAdapterBytecodeBudget,
    EkuboWstethCurvePackedIntent,
    build_reth_curve_adapter_eip170_audit_report,
    render_reth_curve_adapter_eip170_audit_markdown,
    verify_reth_curve_adapter_eip170_audit_report,
)
from oasis_agent.fastpath.reth_saturn_unlock_calendar import StrictJsonError, strict_json_loads
from oasis_agent.fastpath.reth_tri_deep_fluid_monitor import (
    verify_reth_tri_deep_fluid_monitor_report,
)
from oasis_agent.fastpath.reth_wsteth_quoter import EKUBO_ETH_WSTETH_POOL_CONFIG
from oasis_agent.models.common import canonical_json, sha256_hex

MAX_INPUT_FILE_BYTES: Final[int] = MAX_ARTIFACT_FILE_BYTES
_EXCLUSIVE_STAGE_ATTEMPTS: Final[int] = 16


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
        candidate = parent.joinpath(f".tmp-curve-eip170-audit-{nonce}{suffix}")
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
        raise FileNotFoundError(f"{label} must be an existing regular non-symlink file: {path}")
    size = path.stat().st_size
    if size > MAX_INPUT_FILE_BYTES:
        raise ValueError(f"{label} exceeds max size ({size} > {MAX_INPUT_FILE_BYTES})")
    raw = path.read_bytes()
    doc = strict_json_loads(raw)
    if not isinstance(doc, Mapping):
        raise ValueError(f"{label} root must be a JSON object")
    return doc, sha256_hex(raw)


def _parse_nonneg_int_arg(raw: str) -> int:
    text = raw.strip()
    if not text.isdigit() or not text.isascii():
        raise argparse.ArgumentTypeError(f"must be a non-negative base-10 integer, got {raw!r}")
    return int(text, 10)


def _parse_pos_int_arg(raw: str) -> int:
    val = _parse_nonneg_int_arg(raw)
    if val <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive base-10 integer, got {raw!r}")
    return val


# ---------------------------------------------------------------------------
# Argument parser & execution
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only 0-RPC pre-contract EIP-170/EIP-3860 bytecode audit, packed calldata codec "
            "verification, and Wave 65 monitor-gated readiness proof for "
            "curve_wsteth_reth_crypto second-leg adapter (zero Solidity edits)."
        )
    )
    parser.add_argument(
        "--artifact-json",
        type=Path,
        default=DEFAULT_EXECUTOR_ARTIFACT_RELPATH,
        help=(
            "Path to compiled OasisAtomicRethBurnExecutor.json Foundry artifact "
            f"(default: {DEFAULT_EXECUTOR_ARTIFACT_RELPATH})."
        ),
    )
    parser.add_argument(
        "--monitor-json",
        type=Path,
        default=None,
        help=(
            "Optional path to a verified oasis.reth-tri-deep-fluid-disjoint-monitor.v1 JSON "
            "report gating contract_prototype_readiness."
        ),
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        required=True,
        help="Destination path for sealed audit JSON (refuses overwrites & symlinks).",
    )
    parser.add_argument(
        "--output-md",
        type=Path,
        default=None,
        help="Optional destination path for zero-float Markdown audit report.",
    )
    parser.add_argument(
        "--safe-margin-floor-bytes",
        type=_parse_nonneg_int_arg,
        default=SAFE_MARGIN_FLOOR_BYTES,
        help=(
            f"Minimum safe remaining EIP-170 margin in bytes (default: {SAFE_MARGIN_FLOOR_BYTES})."
        ),
    )
    parser.add_argument(
        "--dispatch-and-decode-bytes",
        type=_parse_pos_int_arg,
        default=DEFAULT_DISPATCH_AND_DECODE_BYTES,
        help=(
            f"Bytecode budget for dispatch & decode (default: {DEFAULT_DISPATCH_AND_DECODE_BYTES})."
        ),
    )
    parser.add_argument(
        "--ekubo-first-hop-reuse-bytes",
        type=_parse_pos_int_arg,
        default=DEFAULT_EKUBO_FIRST_HOP_REUSE_BYTES,
        help=(
            "Bytecode budget for Ekubo first-hop reuse "
            f"(default: {DEFAULT_EKUBO_FIRST_HOP_REUSE_BYTES})."
        ),
    )
    parser.add_argument(
        "--curve-approve-and-exchange-bytes",
        type=_parse_pos_int_arg,
        default=DEFAULT_CURVE_APPROVE_AND_EXCHANGE_BYTES,
        help=(
            "Bytecode budget for Curve approve, exchange & reset "
            f"(default: {DEFAULT_CURVE_APPROVE_AND_EXCHANGE_BYTES})."
        ),
    )
    parser.add_argument(
        "--reth-delta-and-burn-reuse-bytes",
        type=_parse_pos_int_arg,
        default=DEFAULT_RETH_DELTA_AND_BURN_REUSE_BYTES,
        help=(
            "Bytecode budget for rETH balance-delta & burn reuse "
            f"(default: {DEFAULT_RETH_DELTA_AND_BURN_REUSE_BYTES})."
        ),
    )
    parser.add_argument(
        "--profit-guard-and-bribe-reuse-bytes",
        type=_parse_pos_int_arg,
        default=DEFAULT_PROFIT_GUARD_AND_BRIBE_REUSE_BYTES,
        help=(
            "Bytecode budget for profit guard & coinbase bribe reuse "
            f"(default: {DEFAULT_PROFIT_GUARD_AND_BRIBE_REUSE_BYTES})."
        ),
    )
    parser.add_argument(
        "--revert-error-selectors-bytes",
        type=_parse_pos_int_arg,
        default=DEFAULT_REVERT_ERROR_SELECTORS_BYTES,
        help=(
            "Bytecode budget for custom revert error selectors "
            f"(default: {DEFAULT_REVERT_ERROR_SELECTORS_BYTES})."
        ),
    )
    parser.add_argument(
        "--compiler-optimizer-contingency-bytes",
        type=_parse_pos_int_arg,
        default=DEFAULT_COMPILER_OPTIMIZER_CONTINGENCY_BYTES,
        help=(
            "Bytecode budget for Solc optimizer contingency "
            f"(default: {DEFAULT_COMPILER_OPTIMIZER_CONTINGENCY_BYTES})."
        ),
    )
    parser.add_argument(
        "--sample-ekubo-pool-config",
        type=str,
        default=EKUBO_ETH_WSTETH_POOL_CONFIG,
        help="32-byte 0x-hex hookless Ekubo ETH/wstETH PoolConfig for packed codec sample vector.",
    )
    parser.add_argument(
        "--sample-eth-flash-in-wei",
        type=_parse_pos_int_arg,
        default=DEFAULT_SAMPLE_ETH_FLASH_IN_WEI,
        help="Sample uint128 ETH flash input in wei.",
    )
    parser.add_argument(
        "--sample-min-wsteth-out-wei",
        type=_parse_pos_int_arg,
        default=DEFAULT_SAMPLE_MIN_WSTETH_OUT_WEI,
        help="Sample uint128 minimum wstETH output in wei.",
    )
    parser.add_argument(
        "--sample-min-reth-out-wei",
        type=_parse_pos_int_arg,
        default=DEFAULT_SAMPLE_MIN_RETH_OUT_WEI,
        help="Sample uint128 minimum rETH output in wei.",
    )
    parser.add_argument(
        "--sample-reth-burn-wei",
        type=_parse_pos_int_arg,
        default=DEFAULT_SAMPLE_RETH_BURN_WEI,
        help="Sample uint128 target rETH burn amount in wei.",
    )
    parser.add_argument(
        "--sample-coinbase-bribe-wei",
        type=_parse_nonneg_int_arg,
        default=DEFAULT_SAMPLE_COINBASE_BRIBE_WEI,
        help="Sample uint64 coinbase bribe in wei.",
    )
    parser.add_argument(
        "--sample-deadline",
        type=_parse_pos_int_arg,
        default=DEFAULT_SAMPLE_DEADLINE,
        help="Sample uint64 Unix timestamp deadline.",
    )
    parser.add_argument(
        "--sample-min-profit-wei",
        type=_parse_nonneg_int_arg,
        default=DEFAULT_SAMPLE_MIN_PROFIT_WEI,
        help="Sample uint64 minimum net profit in wei.",
    )
    return parser


def execute_cli(args: argparse.Namespace) -> dict[str, Any]:
    """Run the read-only EIP-170 audit & packed codec verification workflow."""
    out_json: Path = args.output_json
    out_md: Path | None = args.output_md

    _preflight_exclusive_output(out_json, "--output-json")
    if out_md is not None:
        _preflight_exclusive_output(out_md, "--output-md")
        if out_json.resolve(strict=False) == out_md.resolve(strict=False):
            raise ValueError("--output-json and --output-md must not alias the same path")

    artifact_doc, artifact_file_sha = _load_strict_regular_json(
        args.artifact_json, "--artifact-json"
    )

    monitor_doc: Mapping[str, Any] | None = None
    monitor_file_sha: str | None = None
    if args.monitor_json is not None:
        monitor_doc, monitor_file_sha = _load_strict_regular_json(
            args.monitor_json, "--monitor-json"
        )
        if not verify_reth_tri_deep_fluid_monitor_report(monitor_doc):
            raise ValueError(f"--monitor-json failed fail-closed verification: {args.monitor_json}")

    budget = CurveAdapterBytecodeBudget(
        dispatch_and_decode_bytes=int(args.dispatch_and_decode_bytes),
        ekubo_first_hop_reuse_bytes=int(args.ekubo_first_hop_reuse_bytes),
        curve_approve_and_exchange_bytes=int(args.curve_approve_and_exchange_bytes),
        reth_delta_and_burn_reuse_bytes=int(args.reth_delta_and_burn_reuse_bytes),
        profit_guard_and_bribe_reuse_bytes=int(args.profit_guard_and_bribe_reuse_bytes),
        revert_error_selectors_bytes=int(args.revert_error_selectors_bytes),
        compiler_optimizer_contingency_bytes=int(args.compiler_optimizer_contingency_bytes),
    )

    sample_intent = EkuboWstethCurvePackedIntent(
        ekubo_pool_config=str(args.sample_ekubo_pool_config),
        curve_pool_address=PINNED_CURVE_POOL_ADDRESS,
        i_index=PINNED_CURVE_I_INDEX,
        j_index=PINNED_CURVE_J_INDEX,
        eth_flash_in_wei=int(args.sample_eth_flash_in_wei),
        min_wsteth_out_wei=int(args.sample_min_wsteth_out_wei),
        min_reth_out_wei=int(args.sample_min_reth_out_wei),
        reth_burn_wei=int(args.sample_reth_burn_wei),
        coinbase_bribe_wei=int(args.sample_coinbase_bribe_wei),
        deadline=int(args.sample_deadline),
        min_profit_wei=int(args.sample_min_profit_wei),
    )

    report = build_reth_curve_adapter_eip170_audit_report(
        artifact_doc,
        monitor_report=monitor_doc,
        budget=budget,
        sample_intent=sample_intent,
        safe_margin_floor_bytes=int(args.safe_margin_floor_bytes),
        artifact_source=str(args.artifact_json),
        artifact_file_sha256=artifact_file_sha,
        monitor_file_sha256=monitor_file_sha,
    )

    if not verify_reth_curve_adapter_eip170_audit_report(report):
        raise RuntimeError("internal self-verification failed for Curve EIP-170 codec audit report")

    md_content: str | None = None
    if out_md is not None:
        md_content = render_reth_curve_adapter_eip170_audit_markdown(report)

    write_exclusive_canonical_json(out_json, report, label="--output-json")
    if out_md is not None and md_content is not None:
        write_exclusive_markdown(out_md, md_content)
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

    bm = report["bytecode_measurement"]
    budget = report["eip170_bytecode_budget"]
    codec = report["packed_calldata_codec"]
    rd = report["readiness_decision"]
    stdout_summary: dict[str, Any] = {
        "output_json": str(args.output_json),
        "output_md": None if args.output_md is None else str(args.output_md),
        "schema": report["schema"],
        "contract_modified": report["contract_modified"],
        "rpc_requests_used": report["rpc_requests_used"],
        "rpc_cost_usd_micros": report["rpc_cost_usd_micros"],
        "shadow_only": report["shadow_only"],
        "observation_only": report["observation_only"],
        "execution_eligible": report["execution_eligible"],
        "release_permitted": report["release_permitted"],
        "promotion_evaluated": report["promotion_evaluated"],
        "counts_toward_direct_5bps_gate": report["counts_toward_direct_5bps_gate"],
        "runtime_bytecode_bytes": bm["runtime_bytecode_bytes"],
        "remaining_eip170_margin_bytes": bm["remaining_eip170_margin_bytes"],
        "creation_bytecode_bytes": bm["creation_bytecode_bytes"],
        "remaining_eip3860_margin_bytes": bm["remaining_eip3860_margin_bytes"],
        "estimated_curve_adapter_bytes": budget["estimated_curve_adapter_bytes"],
        "projected_runtime_bytes": budget["projected_runtime_bytes"],
        "projected_remaining_margin_bytes": budget["projected_remaining_margin_bytes"],
        "fits_within_eip170_safely": budget["fits_within_eip170_safely"],
        "packed_calldata_bytes": codec["packed_calldata_bytes"],
        "selector_hex": codec["selector_hex"],
        "contract_prototype_readiness": rd["contract_prototype_readiness"],
        "readiness_reason": rd["readiness_reason"],
        "report_sha256": report["report_sha256"],
    }
    print(canonical_json(stdout_summary).decode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
