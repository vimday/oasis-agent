#!/usr/bin/env python3
"""End-to-end single-block read-only 2-tx dual-deep rETH burn shadow bundle CLI.

Chains same-block Ethereum Mainnet ``Multicall3`` pool snapshots (or sealed offline snapshots)
through the compiled Rust ``select_single_vs_dual_deep_2tx_plan`` kernel, bidirectional
``AntiSelfBidLedger`` disjoint-pool & strict-dominance admission accounting, and unsigned
100 B + 164 B packed calldata generation (``oasis.reth-dual-deep-2tx-shadow-bundle.v1``).

Supports TWO mutually exclusive, read-only modes:

1. **Offline 0-RPC mode**:
   ``--cl-probe-json <path> --wsteth-pools-json <path>`` (+ optional
   ``--osaka-whale-drill-json <path>``).
2. **Live same-block 8-call free ``Multicall3`` mode**:
   ``--live-block latest|<N> --ledger-path <sqlite> --evidence-dir <dir>``
   (default ``--rpc-url https://ethereum-rpc.publicnode.com``):
   pins block ``<N>`` (or resolves ``latest`` on Call 1), runs ``probe_reth_cl_tick_bitmaps``
   (4 free RPC calls) and ``probe_reth_wsteth_pools_snapshot`` (4 free RPC calls) pinned to
   that EXACT same block number with strict ``block_number`` and ``block_hash`` equality,
   zero retries, and ``USD 0`` RPC cost, then feeds both snapshots straight into
   ``build_dual_deep_2tx_shadow_bundle``.

Hard safety invariants:
- ZERO private keys, ZERO signing, ZERO raw signed transactions, ZERO broadcasts, NEVER reads
  ``.env``.
- 100% pure Python ``int`` accounting (ZERO ``float``, ZERO ``assert``).
- Symlink-safe, non-overwriting atomic writes for ``--output-json`` and optional ``--output-md``.
- Self-verifies every report via ``verify_dual_deep_2tx_shadow_bundle_report`` before writing.
- Locks ``shadow_only: true``, ``unsigned_only: true``, ``raw_signed_tx_present: false``,
  ``broadcast_attempted: false``, ``execution_eligible: false``, ``release_permitted: false``,
  ``promotion_evaluated: false``, ``counts_toward_direct_5bps_gate: false``, and
  ``rpc_cost_usd_micros: 0``.
"""

import argparse
import os
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final

# Keep the direct script entry point usable outside the repository working directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.fastpath.bridge import FastpathCallError, FastpathUnavailableError
from oasis_agent.fastpath.reth_dual_deep_shadow import (
    CAPTURE_MODE_LIVE_MULTICALL3,
    CAPTURE_MODE_OFFLINE,
    DEFAULT_DEADLINE_OFFSET_S,
    DEFAULT_SHADOW_EXECUTOR_ADDRESS,
    DEFAULT_SLIPPAGE_BPS,
    MAX_DEADLINE_OFFSET_S,
    MAX_SLIPPAGE_BPS,
    MIN_DEADLINE_OFFSET_S,
    MIN_SLIPPAGE_BPS,
    build_dual_deep_2tx_shadow_bundle,
    render_dual_deep_2tx_shadow_bundle_markdown,
    verify_dual_deep_2tx_shadow_bundle_report,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    DEFAULT_BRIBE_SHARE_BPS,
    DEFAULT_EKUBO_0D_GAS,
    DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
    DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    DEFAULT_MIN_NET_PROFIT_WEI,
    DEFAULT_SEQUENTIAL_2TX_GAS,
    DEFAULT_SPLIT_GRID_STEPS,
    DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
    DEFAULT_WSTETH_TWO_HOP_0D_GAS,
    EXTERNAL_SINGLE_TX_INCUMBENT,
    MAX_MIN_DUAL_LEG_RETH_WEI,
    MAX_PER_CROSSED_TICK_GAS,
    MAX_SPLIT_GRID_STEPS,
    MIN_SPLIT_GRID_STEPS,
    RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
    RustDualDeep2TxBridge,
    parse_decimal_scaled_int,
)
from oasis_agent.fastpath.reth_split_backtest import StrictJsonError, load_strict_json_file
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.reth_public import HttpPost, validate_rpc_url
from scripts.probe_reth_cl_tick_bitmaps import run_tick_bitmap_probe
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
    parse_block_tag,
    probe_wsteth_pools_snapshot,
    redact_rpc_url,
)

DEFAULT_SURGE_DEPOSIT_ETH_STR: Final[str] = "72"
DEFAULT_LIVE_MAX_REQUESTS: Final[int] = 10
MIN_LIVE_MAX_REQUESTS: Final[int] = 4


class LiveCaptureFault(RuntimeError):
    """Fail-closed stop condition during live same-block 8-call Multicall3 capture."""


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


def _signed_int_arg(text: str) -> int:
    if not text or not text.isascii():
        raise argparse.ArgumentTypeError(f"expected base-10 integer, got {text!r}")
    body = text.removeprefix("-")
    if not body or not body.isdigit():
        raise argparse.ArgumentTypeError(f"expected base-10 integer, got {text!r}")
    return int(text, 10)


def _per_crossed_tick_gas_arg(text: str) -> int:
    value = _nonneg_int_arg(text)
    if value > MAX_PER_CROSSED_TICK_GAS:
        raise argparse.ArgumentTypeError(
            f"expected integer in 0..{MAX_PER_CROSSED_TICK_GAS}, got {text!r}"
        )
    return value


def _min_dual_leg_reth_wei_arg(text: str) -> int:
    value = _nonneg_int_arg(text)
    if value > MAX_MIN_DUAL_LEG_RETH_WEI:
        raise argparse.ArgumentTypeError(
            f"expected integer in 0..{MAX_MIN_DUAL_LEG_RETH_WEI}, got {text!r}"
        )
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
        dir=parent, prefix=".tmp-dual-deep-2tx-shadow-", suffix=suffix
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


def _capture_live_same_block_snapshots(
    *,
    live_block: str,
    rpc_url: str,
    ledger_path: Path,
    evidence_dir: Path,
    words_per_pool: int,
    max_ticks_per_pool: int,
    ekubo_steps: int,
    max_requests: int,
    min_interval_ms: int,
    http_timeout_s: int,
    http_post: HttpPost | None,
    clock: Callable[[], int] | None,
    sleep_ms: Callable[[int], None] | None,
    perf_counter_ns: Callable[[], int],
) -> tuple[Mapping[str, Any], str, Mapping[str, Any], str, int, str]:
    """Capture same-block CL probe (4 calls) + wstETH snapshot (4 calls) = 8 free RPC calls."""
    validate_rpc_url(rpc_url)
    redacted_url = redact_rpc_url(rpc_url)
    _, expected_block = parse_block_tag(live_block)
    cl_block_arg: str | int = "latest" if expected_block is None else expected_block

    if not (MIN_LIVE_MAX_REQUESTS <= max_requests <= MAX_MAX_REQUESTS):
        raise ValueError(
            f"--max-requests must be in {MIN_LIVE_MAX_REQUESTS}..{MAX_MAX_REQUESTS}, "
            f"got {max_requests}"
        )

    _reject_symlink_ancestors(ledger_path, "--ledger-path")
    _reject_symlink_ancestors(evidence_dir, "--evidence-dir")
    if evidence_dir.exists() and not evidence_dir.is_dir():
        raise ValueError(f"--evidence-dir must be a directory: {evidence_dir}")

    cl_probe_out = evidence_dir / "cl_probe.json"
    cl_probe_evidence = evidence_dir / "cl_probe.evidence"
    wsteth_pools_out = evidence_dir / "wsteth_pools.json"
    _preflight_exclusive_output(cl_probe_out, "evidence cl_probe.json")
    _preflight_exclusive_output(wsteth_pools_out, "evidence wsteth_pools.json")
    _reject_symlink_ancestors(cl_probe_evidence, "evidence cl_probe.evidence")
    if cl_probe_evidence.exists() or cl_probe_evidence.is_symlink():
        raise FileExistsError(
            f"refusing to overwrite existing evidence directory: {cl_probe_evidence}"
        )

    evidence_dir.mkdir(parents=True, exist_ok=True)
    effective_clock = _wall_ms if clock is None else clock
    effective_ws_sleep: Callable[[int], None] | None = sleep_ms
    if effective_ws_sleep is None and http_post is not None:
        effective_ws_sleep = _noop_sleep_ms

    # Phase 1 (4 free RPC calls): CL tick-bitmap probe pins block_number & block_hash.
    cl_probe_doc = run_tick_bitmap_probe(
        cl_probe_out,
        evidence_dir=cl_probe_evidence,
        rpc_url=rpc_url,
        max_requests=max_requests,
        min_interval_ms=min_interval_ms,
        words_per_venue=words_per_pool,
        max_ticks_per_venue=max_ticks_per_pool,
        ekubo_steps=ekubo_steps,
        use_rust_kernel=False,
        block=cl_block_arg,
        http_post=http_post,
        clock=effective_clock,
        perf_counter_ns=perf_counter_ns,
    )
    if cl_probe_doc.get("fault") is not None:
        raise LiveCaptureFault(f"cl_probe capture fault: {cl_probe_doc['fault']}")
    cl_block = cl_probe_doc.get("block")
    if not isinstance(cl_block, Mapping) or type(cl_block.get("block_number")) is not int:
        raise LiveCaptureFault("cl_probe report missing pinned block header")
    pinned_block_number = int(cl_block["block_number"])
    pinned_block_hash = str(cl_block["block_hash"])
    if expected_block is not None and pinned_block_number != expected_block:
        raise LiveCaptureFault(
            f"cl_probe pinned block {pinned_block_number} != requested {expected_block}"
        )
    cl_file_sha = sha256_hex(cl_probe_out.read_bytes())
    cl_requests_used = int(cl_probe_doc["rpc"]["requests_used"])

    # Phase 2 (4 free RPC calls): wstETH two-hop snapshot pinned to the EXACT same block number.
    ws_kwargs: dict[str, Any] = {
        "ledger_path": ledger_path,
        "rpc_url": rpc_url,
        "block": pinned_block_number,
        "words_per_pool": words_per_pool,
        "max_ticks_per_pool": max_ticks_per_pool,
        "ekubo_steps": ekubo_steps,
        "max_requests": max_requests,
        "min_interval_ms": min_interval_ms,
        "http_timeout_s": http_timeout_s,
        "http_post": http_post,
        "clock": effective_clock,
    }
    if effective_ws_sleep is not None:
        ws_kwargs["sleep_ms"] = effective_ws_sleep
    try:
        wsteth_pools_doc = probe_wsteth_pools_snapshot(**ws_kwargs)
    except WstethPoolsProbeFault as exc:
        raise LiveCaptureFault(
            f"wsteth_pools capture fault ({exc.stage}/{exc.error_type}): {exc.detail}"
        ) from exc

    ws_block_number = wsteth_pools_doc.get("block_number")
    ws_block_hash = wsteth_pools_doc.get("block_hash")
    if ws_block_number != pinned_block_number or ws_block_hash != pinned_block_hash:
        raise ValueError(
            f"live same-block reorg/drift detected: cl_probe=({pinned_block_number}, "
            f"{pinned_block_hash}) != wsteth_pools=({ws_block_number}, {ws_block_hash})"
        )

    write_exclusive_canonical_json(wsteth_pools_out, wsteth_pools_doc)
    ws_file_sha = sha256_hex(wsteth_pools_out.read_bytes())
    ws_requests_used = int(wsteth_pools_doc["provenance"]["requests_used"])
    total_requests = cl_requests_used + ws_requests_used
    return (
        cl_probe_doc,
        cl_file_sha,
        wsteth_pools_doc,
        ws_file_sha,
        total_requests,
        redacted_url,
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Single-block read-only 2-tx disjoint dual-deep rETH burn shadow bundle runner "
            "(oasis.reth-dual-deep-2tx-shadow-bundle.v1)."
        ),
        allow_abbrev=False,
    )
    # Mode 1: Offline 0-RPC inputs
    parser.add_argument(
        "--cl-probe-json",
        type=Path,
        default=None,
        help="Offline mode: path to sealed oasis.reth-cl-tick-bitmap-probe.v1 JSON.",
    )
    parser.add_argument(
        "--wsteth-pools-json",
        type=Path,
        default=None,
        help="Offline mode: path to sealed oasis.reth-wsteth-pools-snapshot.v1 JSON.",
    )
    # Mode 2: Live same-block 8-call free Multicall3 capture inputs
    parser.add_argument(
        "--live-block",
        type=str,
        default=None,
        help="Live 8-call mode: 'latest' or positive base-10 block number.",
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
        help="Live mode: directory where same-block captured snapshots & raw RPC evidence live.",
    )
    parser.add_argument(
        "--rpc-url",
        type=str,
        default=DEFAULT_RPC_URL,
        help=f"Live mode: plain HTTPS Mainnet JSON-RPC URL (default: {DEFAULT_RPC_URL}).",
    )
    parser.add_argument(
        "--words-per-pool",
        type=_pos_int_arg,
        default=DEFAULT_WORDS_PER_POOL,
        help=(
            f"Live mode: tickBitmap words per pool ({MIN_WORDS_PER_POOL}..{MAX_WORDS_PER_POOL}, "
            f"default: {DEFAULT_WORDS_PER_POOL})."
        ),
    )
    parser.add_argument(
        "--max-ticks-per-pool",
        type=_pos_int_arg,
        default=DEFAULT_MAX_TICKS_PER_POOL,
        help=(
            f"Live mode: max initialized ticks fetched per pool "
            f"({MIN_MAX_TICKS_PER_POOL}..{MAX_MAX_TICKS_PER_POOL}, "
            f"default: {DEFAULT_MAX_TICKS_PER_POOL})."
        ),
    )
    parser.add_argument(
        "--ekubo-steps",
        type=_pos_int_arg,
        default=DEFAULT_EKUBO_STEPS,
        help=(
            f"Live mode: contiguous Ekubo tick steps ({MIN_EKUBO_STEPS}..{MAX_EKUBO_STEPS}, "
            f"default: {DEFAULT_EKUBO_STEPS})."
        ),
    )
    parser.add_argument(
        "--max-requests",
        type=_pos_int_arg,
        default=DEFAULT_LIVE_MAX_REQUESTS,
        help=(
            f"Live mode: RPC request budget cap per probe ledger "
            f"({MIN_LIVE_MAX_REQUESTS}..{MAX_MAX_REQUESTS}, default: {DEFAULT_LIVE_MAX_REQUESTS})."
        ),
    )
    parser.add_argument(
        "--min-interval-ms",
        type=_nonneg_int_arg,
        default=DEFAULT_MIN_INTERVAL_MS,
        help=(
            f"Live mode: minimum integer ms between RPC calls "
            f"(0..{MAX_MIN_INTERVAL_MS}, default: {DEFAULT_MIN_INTERVAL_MS})."
        ),
    )
    parser.add_argument(
        "--http-timeout-s",
        type=_pos_int_arg,
        default=DEFAULT_HTTP_TIMEOUT_S,
        help=(
            f"Live mode: HTTP timeout in seconds ({MIN_HTTP_TIMEOUT_S}..{MAX_HTTP_TIMEOUT_S}, "
            f"default: {DEFAULT_HTTP_TIMEOUT_S})."
        ),
    )
    # Optional Osaka gas calibration (supported in both modes)
    parser.add_argument(
        "--osaka-whale-drill-json",
        type=Path,
        default=None,
        help="Optional path to sealed oasis.reth-whale-exit-osaka-drill.v1 for gas calibration.",
    )
    # Bundle & strategy parameters (pure integer)
    parser.add_argument(
        "--surge-deposit-eth",
        type=str,
        default=DEFAULT_SURGE_DEPOSIT_ETH_STR,
        help=(
            "Positive decimal ETH collateral surge size parsed strictly to wei "
            f"(default: {DEFAULT_SURGE_DEPOSIT_ETH_STR})."
        ),
    )
    parser.add_argument(
        "--base-fee-gwei",
        type=str,
        default=None,
        help="Optional non-negative decimal base fee in Gwei (defaults to pinned block base fee).",
    )
    parser.add_argument(
        "--exchange-rate-wad",
        type=_pos_int_arg,
        default=None,
        help="Optional positive integer rETH exchange rate override in WAD (1e18).",
    )
    parser.add_argument(
        "--executor-address",
        type=str,
        default=None,
        help=(
            "Optional non-zero 20-byte executor target address "
            f"(default shadow placeholder: {DEFAULT_SHADOW_EXECUTOR_ADDRESS})."
        ),
    )
    parser.add_argument(
        "--deadline-offset-s",
        type=_pos_int_arg,
        default=DEFAULT_DEADLINE_OFFSET_S,
        help=(
            f"Deadline offset in seconds added to block timestamp "
            f"({MIN_DEADLINE_OFFSET_S}..{MAX_DEADLINE_OFFSET_S}, "
            f"default: {DEFAULT_DEADLINE_OFFSET_S})."
        ),
    )
    parser.add_argument(
        "--slippage-bps",
        type=_nonneg_int_arg,
        default=DEFAULT_SLIPPAGE_BPS,
        help=(
            f"Slippage tolerance in bps applied to max_eth_in_wei "
            f"({MIN_SLIPPAGE_BPS}..{MAX_SLIPPAGE_BPS}, default: {DEFAULT_SLIPPAGE_BPS})."
        ),
    )
    parser.add_argument(
        "--bribe-share-bps",
        type=_nonneg_int_arg,
        default=DEFAULT_BRIBE_SHARE_BPS,
        help=(
            f"Maximum policy bribe share in bps of net profit (default: {DEFAULT_BRIBE_SHARE_BPS})."
        ),
    )
    parser.add_argument(
        "--concentrate-bribe-on-final-tx",
        action="store_true",
        default=False,
        help=(
            "Opt-in: shift as much of combined_bribe_wei as safely possible onto final tx2 "
            "(wstETH two-hop, capped at tx2 pre-bribe net profit headroom) for Titan refundIndex "
            "& Beaverbuild refundTxHashes alignment (default: False for Wave 53-61 bit-exact "
            "backward compatibility)."
        ),
    )
    parser.add_argument(
        "--include-pbs-bundle-spec",
        action="store_true",
        default=False,
        help=(
            "Opt-in: attach verified unsigned non-splitting 2-tx sequential PBS bundle spec "
            "(BuilderNet v1.3+ / Titan / Beaverbuild) inside dual_deep_sequential_2tx shadow "
            "bundles (default: False for Wave 53-61 bit-exact backward compatibility)."
        ),
    )
    parser.add_argument(
        "--split-grid-steps",
        type=_pos_int_arg,
        default=DEFAULT_SPLIT_GRID_STEPS,
        help=(
            f"Split optimizer grid steps ({MIN_SPLIT_GRID_STEPS}..{MAX_SPLIT_GRID_STEPS}, "
            f"default: {DEFAULT_SPLIT_GRID_STEPS})."
        ),
    )
    parser.add_argument(
        "--min-net-profit-wei",
        type=_pos_int_arg,
        default=DEFAULT_MIN_NET_PROFIT_WEI,
        help=f"Minimum net profit floor in wei (default: {DEFAULT_MIN_NET_PROFIT_WEI}).",
    )
    parser.add_argument(
        "--min-dual-leg-reth-wei",
        type=_min_dual_leg_reth_wei_arg,
        default=DEFAULT_MIN_DUAL_LEG_RETH_WEI,
        help=(
            "Optional minimum per-leg rETH floor in wei for dual_deep_sequential_2tx "
            f"(0..{MAX_MIN_DUAL_LEG_RETH_WEI}, default: {DEFAULT_MIN_DUAL_LEG_RETH_WEI}, "
            f"recommended Osaka: {RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI})."
        ),
    )
    parser.add_argument(
        "--ekubo-0d-gas",
        type=_pos_int_arg,
        default=None,
        help=f"Optional Ekubo Direct 0d gas override (default: drill or {DEFAULT_EKUBO_0D_GAS}).",
    )
    parser.add_argument(
        "--wsteth-0d-gas",
        type=_pos_int_arg,
        default=None,
        help=(
            f"Optional wstETH Two-Hop 0d gas override "
            f"(default: drill or {DEFAULT_WSTETH_TWO_HOP_0D_GAS})."
        ),
    )
    parser.add_argument(
        "--sequential-2tx-gas",
        type=_pos_int_arg,
        default=None,
        help=(
            f"Optional sequential 2-tx gas override (default: sum = {DEFAULT_SEQUENTIAL_2TX_GAS})."
        ),
    )
    parser.add_argument(
        "--ekubo-per-crossed-tick-gas",
        type=_per_crossed_tick_gas_arg,
        default=DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
        help=(
            "Optional dynamic gas added per crossed Ekubo tick "
            f"(0..{MAX_PER_CROSSED_TICK_GAS}, default: {DEFAULT_EKUBO_PER_CROSSED_TICK_GAS})."
        ),
    )
    parser.add_argument(
        "--wsteth-per-crossed-tick-gas",
        type=_per_crossed_tick_gas_arg,
        default=DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
        help=(
            "Optional dynamic gas added per crossed wstETH two-hop tick "
            f"(0..{MAX_PER_CROSSED_TICK_GAS}, default: {DEFAULT_WSTETH_PER_CROSSED_TICK_GAS})."
        ),
    )
    parser.add_argument(
        "--single-tx-best-net-profit-wei",
        type=_signed_int_arg,
        default=None,
        help="Optional external single-tx incumbent net profit in wei for strict dominance check.",
    )
    parser.add_argument(
        "--single-tx-incumbent-route",
        type=str,
        default=EXTERNAL_SINGLE_TX_INCUMBENT,
        help=(
            f"Route identifier for optional external single-tx incumbent "
            f"(default: {EXTERNAL_SINGLE_TX_INCUMBENT})."
        ),
    )
    parser.add_argument(
        "--verify-python-parity",
        action="store_true",
        default=False,
        help="Cross-verify 0-wei bit-exact Rust vs Python parity on the selected cell.",
    )
    parser.add_argument(
        "--allow-python-fallback",
        action="store_true",
        default=False,
        help="Explicitly allow pure-Python fallback when no compiled Rust library is provided.",
    )
    # Outputs (symlink-safe exclusive atomic writes)
    parser.add_argument(
        "--output-json",
        type=Path,
        required=True,
        help="New output path for sealed canonical JSON report (refuses overwrite & symlinks).",
    )
    parser.add_argument(
        "--output-md",
        type=Path,
        default=None,
        help="Optional new output path for deterministic zero-float Markdown summary.",
    )
    return parser


def _validate_mode_and_outputs(args: argparse.Namespace) -> bool:
    """Validate mutually exclusive offline vs live mode and preflight output paths.

    Returns ``True`` for live mode, ``False`` for offline mode.
    """
    is_live = args.live_block is not None
    has_offline = args.cl_probe_json is not None or args.wsteth_pools_json is not None
    if is_live and has_offline:
        raise ValueError(
            "choose either offline mode (--cl-probe-json + --wsteth-pools-json) "
            "or live mode (--live-block + --ledger-path + --evidence-dir), not both"
        )
    if is_live:
        if args.ledger_path is None or args.evidence_dir is None:
            raise ValueError("live mode requires --live-block, --ledger-path, and --evidence-dir")
    else:
        if args.cl_probe_json is None or args.wsteth_pools_json is None:
            raise ValueError("offline mode requires both --cl-probe-json and --wsteth-pools-json")
        if args.ledger_path is not None or args.evidence_dir is not None:
            raise ValueError("--ledger-path and --evidence-dir are only valid with --live-block")

    _preflight_exclusive_output(args.output_json, "--output-json")
    out_resolved = args.output_json.resolve(strict=False)
    if args.output_md is not None:
        _preflight_exclusive_output(args.output_md, "--output-md")
        md_resolved = args.output_md.resolve(strict=False)
        if md_resolved == out_resolved:
            raise ValueError("--output-md must differ from --output-json")
    else:
        md_resolved = None

    if is_live:
        ledger_path: Path | None = args.ledger_path
        evidence_dir: Path | None = args.evidence_dir
        if ledger_path is None or evidence_dir is None:
            raise ValueError("live mode requires --live-block, --ledger-path, and --evidence-dir")
        _reject_symlink_ancestors(ledger_path, "--ledger-path")
        _reject_symlink_ancestors(evidence_dir, "--evidence-dir")
        ledger_resolved = ledger_path.resolve(strict=False)
        ev_resolved = evidence_dir.resolve(strict=False)
        if out_resolved in (ledger_resolved, ev_resolved):
            raise ValueError("--output-json must differ from --ledger-path and --evidence-dir")
        if md_resolved is not None and md_resolved in (ledger_resolved, ev_resolved):
            raise ValueError("--output-md must differ from --ledger-path and --evidence-dir")
    return is_live


def execute_cli(
    args: argparse.Namespace,
    *,
    bridge: RustDualDeep2TxBridge | None = None,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] | None = None,
    sleep_ms: Callable[[int], None] | None = None,
    perf_counter_ns: Callable[[], int] = time.perf_counter_ns,
) -> dict[str, Any]:
    """Validate CLI inputs, gather same-block snapshots, build & verify shadow bundle, and write."""
    is_live = _validate_mode_and_outputs(args)

    surge_deposit_eth_wei = parse_decimal_scaled_int(
        args.surge_deposit_eth, decimals=18, name="--surge-deposit-eth"
    )
    if surge_deposit_eth_wei <= 0:
        raise ValueError("--surge-deposit-eth must be > 0")

    base_fee_wei: int | None = None
    if args.base_fee_gwei is not None:
        base_fee_wei = parse_decimal_scaled_int(
            args.base_fee_gwei, decimals=9, name="--base-fee-gwei"
        )

    ekubo_per_crossed_tick_gas = getattr(
        args, "ekubo_per_crossed_tick_gas", DEFAULT_EKUBO_PER_CROSSED_TICK_GAS
    )
    wsteth_per_crossed_tick_gas = getattr(
        args, "wsteth_per_crossed_tick_gas", DEFAULT_WSTETH_PER_CROSSED_TICK_GAS
    )
    if type(ekubo_per_crossed_tick_gas) is not int or not (
        0 <= ekubo_per_crossed_tick_gas <= MAX_PER_CROSSED_TICK_GAS
    ):
        raise ValueError(
            f"--ekubo-per-crossed-tick-gas must be an integer in "
            f"0..{MAX_PER_CROSSED_TICK_GAS}, got {ekubo_per_crossed_tick_gas!r}"
        )
    if type(wsteth_per_crossed_tick_gas) is not int or not (
        0 <= wsteth_per_crossed_tick_gas <= MAX_PER_CROSSED_TICK_GAS
    ):
        raise ValueError(
            f"--wsteth-per-crossed-tick-gas must be an integer in "
            f"0..{MAX_PER_CROSSED_TICK_GAS}, got {wsteth_per_crossed_tick_gas!r}"
        )
    min_dual_leg_reth_wei = getattr(args, "min_dual_leg_reth_wei", DEFAULT_MIN_DUAL_LEG_RETH_WEI)
    if type(min_dual_leg_reth_wei) is not int or not (
        0 <= min_dual_leg_reth_wei <= MAX_MIN_DUAL_LEG_RETH_WEI
    ):
        raise ValueError(
            f"--min-dual-leg-reth-wei must be an integer in "
            f"0..{MAX_MIN_DUAL_LEG_RETH_WEI}, got {min_dual_leg_reth_wei!r}"
        )
    concentrate_bribe_on_final_tx = getattr(args, "concentrate_bribe_on_final_tx", False)
    if type(concentrate_bribe_on_final_tx) is not bool:
        raise TypeError(
            f"--concentrate-bribe-on-final-tx must be a strict bool, "
            f"got {type(concentrate_bribe_on_final_tx).__name__}"
        )
    include_pbs_bundle_spec = getattr(args, "include_pbs_bundle_spec", False)
    if type(include_pbs_bundle_spec) is not bool:
        raise TypeError(
            f"--include-pbs-bundle-spec must be a strict bool, "
            f"got {type(include_pbs_bundle_spec).__name__}"
        )

    osaka_drill_doc: Mapping[str, Any] | None = None
    osaka_drill_file_sha: str | None = None
    if args.osaka_whale_drill_json is not None:
        osaka_drill_doc, osaka_drill_file_sha = _load_verified_input(
            args.osaka_whale_drill_json, "--osaka-whale-drill-json"
        )

    if is_live:
        (
            cl_probe_doc,
            cl_probe_file_sha,
            wsteth_pools_doc,
            wsteth_pools_file_sha,
            capture_requests_used,
            capture_rpc_url_redacted,
        ) = _capture_live_same_block_snapshots(
            live_block=args.live_block,
            rpc_url=args.rpc_url,
            ledger_path=args.ledger_path,
            evidence_dir=args.evidence_dir,
            words_per_pool=args.words_per_pool,
            max_ticks_per_pool=args.max_ticks_per_pool,
            ekubo_steps=args.ekubo_steps,
            max_requests=args.max_requests,
            min_interval_ms=args.min_interval_ms,
            http_timeout_s=args.http_timeout_s,
            http_post=http_post,
            clock=clock,
            sleep_ms=sleep_ms,
            perf_counter_ns=perf_counter_ns,
        )
        capture_mode = CAPTURE_MODE_LIVE_MULTICALL3
    else:
        cl_probe_doc, cl_probe_file_sha = _load_verified_input(
            args.cl_probe_json, "--cl-probe-json"
        )
        wsteth_pools_doc, wsteth_pools_file_sha = _load_verified_input(
            args.wsteth_pools_json, "--wsteth-pools-json"
        )
        capture_mode = CAPTURE_MODE_OFFLINE
        capture_requests_used = 0
        capture_rpc_url_redacted = None

    report = build_dual_deep_2tx_shadow_bundle(
        cl_probe=cl_probe_doc,
        wsteth_pools=wsteth_pools_doc,
        surge_deposit_eth_wei=surge_deposit_eth_wei,
        base_fee_wei=base_fee_wei,
        osaka_whale_drill=osaka_drill_doc,
        bridge=bridge,
        allow_python_fallback=args.allow_python_fallback,
        executor_address=args.executor_address,
        deadline_offset_s=args.deadline_offset_s,
        slippage_bps=args.slippage_bps,
        bribe_share_bps=args.bribe_share_bps,
        single_tx_best_net_profit_wei=args.single_tx_best_net_profit_wei,
        single_tx_incumbent_route=args.single_tx_incumbent_route,
        exchange_rate_wad_override=args.exchange_rate_wad,
        ekubo_0d_gas_override=args.ekubo_0d_gas,
        wsteth_two_hop_0d_gas_override=args.wsteth_0d_gas,
        sequential_2tx_gas_override=args.sequential_2tx_gas,
        ekubo_per_crossed_tick_gas=ekubo_per_crossed_tick_gas,
        wsteth_per_crossed_tick_gas=wsteth_per_crossed_tick_gas,
        split_grid_steps=args.split_grid_steps,
        min_net_profit_wei=args.min_net_profit_wei,
        min_dual_leg_reth_wei=min_dual_leg_reth_wei,
        verify_input_sha256=True,
        verify_python_parity=args.verify_python_parity,
        cl_probe_file_sha256=cl_probe_file_sha,
        wsteth_pools_file_sha256=wsteth_pools_file_sha,
        osaka_whale_drill_file_sha256=osaka_drill_file_sha,
        capture_mode=capture_mode,
        capture_requests_used=capture_requests_used,
        capture_rpc_url_redacted=capture_rpc_url_redacted,
        include_pbs_bundle_spec=include_pbs_bundle_spec,
        concentrate_bribe_on_final_tx=concentrate_bribe_on_final_tx,
        perf_counter_ns=perf_counter_ns,
    )

    if not verify_dual_deep_2tx_shadow_bundle_report(report):
        raise RuntimeError("internal self-verification failed for dual-deep 2-tx shadow bundle")

    md_content: str | None = (
        render_dual_deep_2tx_shadow_bundle_markdown(report) if args.output_md is not None else None
    )
    write_exclusive_canonical_json(args.output_json, report)
    if args.output_md is not None and md_content is not None:
        write_exclusive_markdown(args.output_md, md_content)
    return report


def main(
    argv: Sequence[str] | None = None,
    *,
    bridge: RustDualDeep2TxBridge | None = None,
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
            bridge=bridge,
            http_post=http_post,
            clock=clock,
            sleep_ms=sleep_ms,
            perf_counter_ns=perf_counter_ns,
        )
    except LiveCaptureFault as exc:
        print(f"capture fault: {exc}", file=sys.stderr)
        return 1
    except (
        FileExistsError,
        FileNotFoundError,
        IsADirectoryError,
        OSError,
        StrictJsonError,
        FastpathCallError,
        FastpathUnavailableError,
        ValueError,
        TypeError,
        RuntimeError,
    ) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    blk = report["block_binding"]
    prov = report["provenance"]
    bundle = report["shadow_bundle"]
    ledger = report["anti_self_bid_ledger"]
    tel = report["telemetry"]
    print(
        canonical_json(
            {
                "schema": report["schema"],
                "output_json": str(args.output_json),
                "output_md": None if args.output_md is None else str(args.output_md),
                "block_number": blk["block_number"],
                "block_hash": blk["block_hash"],
                "capture_mode": prov["capture_mode"],
                "capture_requests_used": prov["capture_requests_used"],
                "compute_backend": prov["compute_backend"],
                "selected_plan": bundle["selected_plan"],
                "tx_count": bundle["tx_count"],
                "total_calldata_bytes": bundle["total_calldata_bytes"],
                "bundle_calldata_sha256": bundle["bundle_calldata_sha256"],
                "disjoint_pools_verified": ledger["disjoint_pools_verified"],
                "self_bid_collisions_admitted": ledger["self_bid_collisions_admitted"],
                "telemetry": tel,
                "report_sha256": report["report_sha256"],
                "shadow_only": report["shadow_only"],
                "unsigned_only": report["unsigned_only"],
                "raw_signed_tx_present": report["raw_signed_tx_present"],
                "broadcast_attempted": report["broadcast_attempted"],
                "rpc_cost_usd_micros": report["rpc_cost_usd_micros"],
                "execution_eligible": report["execution_eligible"],
                "release_permitted": report["release_permitted"],
                "promotion_evaluated": report["promotion_evaluated"],
                "counts_toward_direct_5bps_gate": report["counts_toward_direct_5bps_gate"],
            }
        ).decode("utf-8")
    )
    return 0


__all__ = [
    "DEFAULT_LIVE_MAX_REQUESTS",
    "DEFAULT_SURGE_DEPOSIT_ETH_STR",
    "MIN_LIVE_MAX_REQUESTS",
    "LiveCaptureFault",
    "build_arg_parser",
    "execute_cli",
    "main",
    "write_exclusive_canonical_json",
    "write_exclusive_markdown",
]


if __name__ == "__main__":
    raise SystemExit(main())
