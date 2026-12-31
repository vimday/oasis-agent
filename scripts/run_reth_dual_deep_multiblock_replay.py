#!/usr/bin/env python3
"""Multi-block real Mainnet cross-regime ``2-tx`` Osaka replay aggregator & live runner.

Produces a sealed ``oasis.reth-dual-deep-multiblock-replay.v1`` report across ``1..32`` distinct
pinned Mainnet fork blocks using three composable modes:

1. **Pure offline aggregation (0 RPC)**:
   ``--existing-drill-json <path>`` (repeatable) loads and verifies existing sealed
   ``oasis.reth-dual-deep-2tx-osaka-drill.v1`` JSON reports.
2. **Explicit pinned live Osaka Anvil blocks**:
   ``--fork-blocks <b1,b2,...>`` runs ``run_dual_deep_2tx_osaka_drill`` on each block into
   ``--per-block-dir <dir>`` (``dual_2tx_block_<N>.json``).
3. **Recent PublicNode-compatible live block offsets**:
   ``--live-sample-offsets <2,30,60>`` queries ``eth_blockNumber`` ONCE via strict HTTPS
   ``httpx`` (zero retries, ``follow_redirects=False``, redacted URL), resolves distinct
   ``latest - offset`` block numbers, and runs ``run_dual_deep_2tx_osaka_drill`` on each block
   (optionally combined with ``--existing-drill-json`` and/or ``--fork-blocks``).

Hard safety invariants:
- Refuses duplicate block numbers across ``--existing-drill-json`` + ``--fork-blocks`` +
  ``--live-sample-offsets`` BEFORE launching any Anvil container.
- Verifies grid compatibility (``surge_deposits_eth_wei``, ``base_fees_wei``,
  ``counterfactual_1tx_gas_estimate``) BEFORE launching any Anvil container.
- Never reads ``.env``, never uses persistent private keys, never prints raw signed tx hex.
- 100% pure Python ``int`` accounting (ZERO ``float``, ZERO ``assert``).
- Symlink-safe, exclusive atomic writes on ``--output-json``, optional ``--output-md``, and
  every per-block output under ``--per-block-dir``.
- Locks ``shadow_only: true``, ``real_state_only: false``, ``raw_signed_tx_redacted: true``,
  ``execution_eligible: false``, ``release_permitted: false``, ``promotion_evaluated: false``,
  and ``counts_toward_direct_5bps_gate: false``.
"""

import argparse
import os
import re
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

import httpx

# Allow direct execution as `python scripts/run_reth_dual_deep_multiblock_replay.py`.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.fastpath.reth_dual_deep_multiblock import (
    DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI,
    MAX_BLOCKS,
    StrictJsonError,
    aggregate_dual_deep_2tx_drills,
    render_dual_deep_multiblock_replay_markdown,
    strict_json_loads,
    verify_dual_deep_multiblock_replay_report,
    verify_input_dual_deep_2tx_drill_report,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.reth_public import HttpPost, bounded_post, validate_rpc_url
from scripts.run_reth_dual_deep_2tx_osaka_drill import (
    DEFAULT_COUNTERFACTUAL_1TX_GAS_ESTIMATE,
    DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    DEFAULT_SURGE_DEPOSITS_ETH_STR,
    run_dual_deep_2tx_osaka_drill,
    validate_dual_deep_2tx_params,
    verify_dual_deep_2tx_osaka_drill_report,
)
from scripts.run_reth_whale_exit_osaka_drill import (
    DEFAULT_ARTIFACTS_DIR,
    DEFAULT_BASE_FEES_GWEI_STR,
    DEFAULT_BRIBE_SHARE_BPS,
    DEFAULT_BRIBE_WEI,
    DEFAULT_DOCKER_IMAGE,
    DEFAULT_EXECUTION_BASE_FEE_WEI,
    DEFAULT_FORK_URL,
    DEFAULT_HARDFORK,
    DEFAULT_SIZING_GRID_STEPS,
    DEFAULT_STARTUP_TIMEOUT_S,
    SUPPORTED_HARDFORKS,
)

MAX_INPUT_FILE_BYTES: Final[int] = 32 * 1024 * 1024
MAX_RPC_RESPONSE_BYTES: Final[int] = 65_536
DEFAULT_RPC_TIMEOUT_S: Final[int] = 15
MAX_RPC_TIMEOUT_S: Final[int] = 120
_HEX_QTY_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{1,64}$")


class RpcQueryError(ValueError):
    """Raised when the single-shot ``eth_blockNumber`` HTTPS JSON-RPC call fails."""


# ---------------------------------------------------------------------------
# Strict CLI parsing, URL redaction, and symlink-safe atomic filesystem I/O
# ---------------------------------------------------------------------------


def _nonneg_int_arg(text: str) -> int:
    if not text or not text.isdigit() or not text.isascii():
        raise argparse.ArgumentTypeError(f"expected non-negative base-10 integer, got {text!r}")
    return int(text, 10)


def _pos_int_arg(text: str) -> int:
    value = _nonneg_int_arg(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"expected positive base-10 integer, got {text!r}")
    return value


def parse_csv_int_list(text: str, *, name: str, min_value: int) -> tuple[int, ...]:
    """Parse a comma-separated list of distinct base-10 integers >= ``min_value``."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError(f"{name} must be a non-empty comma-separated list of integers")
    parts = [part.strip() for part in text.split(",")]
    if any(not part for part in parts):
        raise ValueError(f"{name} contains an empty item: {text!r}")

    values: list[int] = []
    seen: set[int] = set()
    for part in parts:
        if not part.isdigit() or not part.isascii():
            raise ValueError(f"{name} item must be a non-negative base-10 integer, got {part!r}")
        iv = int(part, 10)
        if iv < min_value:
            raise ValueError(f"{name} item must be >= {min_value}, got {iv}")
        if iv in seen:
            raise ValueError(f"{name} contains duplicate value: {iv}")
        seen.add(iv)
        values.append(iv)
    return tuple(values)


def redact_rpc_url(url: str) -> str:
    """Validate and redact an HTTPS RPC URL so path tokens cannot leak into logs or errors."""
    validate_rpc_url(url)
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port is not None else host
    path = parts.path if parts.path in {"", "/"} else "/<redacted>"
    return f"{parts.scheme}://{netloc}{path}"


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


def _preflight_directory(dir_path: Path, label: str) -> None:
    _reject_symlink_ancestors(dir_path, label)
    if dir_path.is_symlink():
        raise ValueError(f"refusing symlink directory ({label}): {dir_path}")
    if dir_path.exists() and not dir_path.is_dir():
        raise ValueError(f"{label} exists and is not a directory: {dir_path}")


def _write_exclusive_bytes(out_path: Path, encoded: bytes, *, label: str, suffix: str) -> None:
    parent = _preflight_exclusive_output(out_path, label)
    if not parent.exists():
        parent.mkdir(parents=True, exist_ok=True)
    _reject_symlink_ancestors(parent, f"{label} parent")
    if not parent.is_dir():
        raise ValueError(f"{label} parent is not a directory: {parent}")
    with tempfile.NamedTemporaryFile(
        dir=parent, prefix=".tmp-dual-deep-multiblock-", suffix=suffix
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


# ---------------------------------------------------------------------------
# Single-shot strict HTTPS eth_blockNumber helper (zero retries, redacted URL)
# ---------------------------------------------------------------------------


def fetch_latest_block_number_once(
    fork_url: str,
    *,
    timeout_s: int = DEFAULT_RPC_TIMEOUT_S,
    http_post: HttpPost | None = None,
) -> int:
    """Query ``eth_blockNumber`` once via strict HTTPS ``httpx`` with zero retries."""
    if type(timeout_s) is not int or not (1 <= timeout_s <= MAX_RPC_TIMEOUT_S):
        raise ValueError(f"rpc timeout_s must be an int in 1..{MAX_RPC_TIMEOUT_S}, got {timeout_s}")
    safe_url = validate_rpc_url(fork_url)
    redacted = redact_rpc_url(safe_url)
    req_body = canonical_json(
        {"id": 1, "jsonrpc": "2.0", "method": "eth_blockNumber", "params": []}
    )

    if http_post is not None:
        try:
            status_code, raw_resp = http_post(safe_url, req_body)
        except RpcQueryError:
            raise
        except (httpx.HTTPError, OSError, ValueError, RuntimeError) as exc:
            raise RpcQueryError(
                f"eth_blockNumber transport failed for {redacted}: {type(exc).__name__}"
            ) from exc
    else:
        transport = httpx.HTTPTransport(retries=0)
        with httpx.Client(
            timeout=httpx.Timeout(timeout_s),
            transport=transport,
            follow_redirects=False,
        ) as client:
            post_fn = bounded_post(client, MAX_RPC_RESPONSE_BYTES, RpcQueryError)
            try:
                status_code, raw_resp = post_fn(safe_url, req_body)
            except RpcQueryError:
                raise
            except httpx.HTTPError as exc:
                raise RpcQueryError(
                    f"eth_blockNumber request failed for {redacted}: {type(exc).__name__}"
                ) from exc

    if status_code != 200:
        raise RpcQueryError(f"eth_blockNumber returned HTTP {status_code} from {redacted}")
    if len(raw_resp) > MAX_RPC_RESPONSE_BYTES:
        raise RpcQueryError(f"eth_blockNumber response exceeds cap from {redacted}")

    try:
        parsed = strict_json_loads(raw_resp)
    except StrictJsonError as exc:
        raise RpcQueryError(f"eth_blockNumber returned invalid JSON from {redacted}: {exc}") from (
            exc
        )

    if not isinstance(parsed, Mapping):
        raise RpcQueryError(f"eth_blockNumber response must be a JSON object from {redacted}")
    if parsed.get("jsonrpc") != "2.0" or parsed.get("id") != 1:
        raise RpcQueryError(f"eth_blockNumber jsonrpc/id mismatch from {redacted}")
    if "error" in parsed:
        raise RpcQueryError(f"eth_blockNumber returned JSON-RPC error from {redacted}")

    result = parsed.get("result")
    if type(result) is not str or _HEX_QTY_RE.fullmatch(result) is None:
        raise RpcQueryError(f"eth_blockNumber result must be hex quantity from {redacted}")
    block_num = int(result, 16)
    if block_num < 1:
        raise RpcQueryError(
            f"eth_blockNumber returned non-positive block {block_num} from {redacted}"
        )
    return block_num


# ---------------------------------------------------------------------------
# CLI argument parser & composable execution orchestrator
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Multi-block real Mainnet cross-regime 2-tx Osaka replay aggregator & live runner "
            "(oasis.reth-dual-deep-multiblock-replay.v1, shadow-only, zero authority)."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--existing-drill-json",
        type=Path,
        action="append",
        default=[],
        help=(
            "Path to an existing sealed oasis.reth-dual-deep-2tx-osaka-drill.v1 JSON report "
            "(repeatable; pure offline mode uses 0 RPC)."
        ),
    )
    parser.add_argument(
        "--fork-blocks",
        type=str,
        default=None,
        help="Optional comma-separated explicit Mainnet fork block numbers to execute live.",
    )
    parser.add_argument(
        "--live-sample-offsets",
        type=str,
        default=None,
        help=(
            "Optional comma-separated non-negative block offsets (e.g. '2,30,60'); queries "
            "eth_blockNumber once via strict HTTPS httpx and resolves latest - offset blocks."
        ),
    )
    parser.add_argument(
        "--per-block-dir",
        type=Path,
        default=None,
        help=(
            "Directory where live per-block dual_2tx_block_<N>.json reports are written "
            "(required when --fork-blocks or --live-sample-offsets is set)."
        ),
    )
    parser.add_argument("--anvil-backend", choices=("local", "docker"), default="local")
    parser.add_argument("--hardfork", choices=SUPPORTED_HARDFORKS, default=DEFAULT_HARDFORK)
    parser.add_argument("--docker-image", default=DEFAULT_DOCKER_IMAGE)
    parser.add_argument("--fork-url", default=DEFAULT_FORK_URL)
    parser.add_argument("--artifacts-dir", type=Path, default=DEFAULT_ARTIFACTS_DIR)
    parser.add_argument(
        "--surge-deposits-eth",
        type=str,
        default=DEFAULT_SURGE_DEPOSITS_ETH_STR,
        help=(
            "Comma-separated synthetic ETH whale surge deposits for live drills "
            f"(default: {DEFAULT_SURGE_DEPOSITS_ETH_STR})."
        ),
    )
    parser.add_argument(
        "--base-fees-gwei",
        type=str,
        default=DEFAULT_BASE_FEES_GWEI_STR,
        help=(
            "Comma-separated positive decimal base fees in Gwei for live drills "
            f"(default: {DEFAULT_BASE_FEES_GWEI_STR})."
        ),
    )
    parser.add_argument("--bribe-wei", type=_nonneg_int_arg, default=DEFAULT_BRIBE_WEI)
    parser.add_argument("--bribe-share-bps", type=_nonneg_int_arg, default=DEFAULT_BRIBE_SHARE_BPS)
    parser.add_argument(
        "--execution-base-fee-wei",
        type=_pos_int_arg,
        default=DEFAULT_EXECUTION_BASE_FEE_WEI,
    )
    parser.add_argument(
        "--sizing-grid-steps",
        type=_pos_int_arg,
        default=DEFAULT_SIZING_GRID_STEPS,
    )
    parser.add_argument(
        "--min-dual-leg-reth-wei",
        type=_pos_int_arg,
        default=DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    )
    parser.add_argument(
        "--counterfactual-1tx-gas",
        type=_pos_int_arg,
        default=DEFAULT_COUNTERFACTUAL_1TX_GAS_ESTIMATE,
    )
    parser.add_argument(
        "--startup-timeout-s",
        type=_pos_int_arg,
        default=DEFAULT_STARTUP_TIMEOUT_S,
    )
    parser.add_argument(
        "--rpc-timeout-s",
        type=_pos_int_arg,
        default=DEFAULT_RPC_TIMEOUT_S,
        help=(
            "HTTP timeout in seconds for single-shot eth_blockNumber query when "
            f"--live-sample-offsets is set (1..{MAX_RPC_TIMEOUT_S}, "
            f"default: {DEFAULT_RPC_TIMEOUT_S})."
        ),
    )
    parser.add_argument("--no-access-list", action="store_true", default=False)
    parser.add_argument(
        "--recommend-1tx-savings-threshold-wei",
        type=_pos_int_arg,
        default=DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI,
        help=(
            "Wei threshold for recommending 1-tx contract entrypoint review "
            f"(default: {DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI} = 0.001 ETH)."
        ),
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        required=True,
        help="New output path for sealed canonical JSON report (refuses symlinks & overwrites).",
    )
    parser.add_argument(
        "--output-md",
        type=Path,
        default=None,
        help="Optional new output path for deterministic zero-float Markdown summary.",
    )
    return parser


def execute_cli(
    args: argparse.Namespace,
    *,
    http_post: HttpPost | None = None,
) -> dict[str, Any]:
    """Validate all inputs/blocks BEFORE launching Anvil, run live blocks, aggregate & write."""
    existing_paths: list[Path] = list(args.existing_drill_json or ())
    fork_blocks = (
        parse_csv_int_list(args.fork_blocks, name="--fork-blocks", min_value=1)
        if args.fork_blocks is not None
        else ()
    )
    live_offsets = (
        parse_csv_int_list(args.live_sample_offsets, name="--live-sample-offsets", min_value=0)
        if args.live_sample_offsets is not None
        else ()
    )

    if not existing_paths and not fork_blocks and not live_offsets:
        raise ValueError(
            "must supply at least one source: --existing-drill-json, --fork-blocks, "
            "or --live-sample-offsets"
        )

    planned_count = len(existing_paths) + len(fork_blocks) + len(live_offsets)
    if planned_count > MAX_BLOCKS:
        raise ValueError(
            f"total requested blocks ({planned_count}) exceeds maximum supported ({MAX_BLOCKS})"
        )

    # Preflight exclusive output paths & input non-aliasing before any I/O.
    _preflight_exclusive_output(args.output_json, "--output-json")
    out_resolved = args.output_json.resolve(strict=False)
    existing_resolved = {p.resolve(strict=False) for p in existing_paths}
    if out_resolved in existing_resolved:
        raise ValueError("--output-json must differ from all --existing-drill-json paths")

    md_resolved: Path | None = None
    if args.output_md is not None:
        _preflight_exclusive_output(args.output_md, "--output-md")
        md_resolved = args.output_md.resolve(strict=False)
        if md_resolved == out_resolved or md_resolved in existing_resolved:
            raise ValueError("--output-md must differ from --output-json and all input file paths")

    needs_live = bool(fork_blocks or live_offsets)
    live_validated: dict[str, Any] | None = None
    per_block_dir: Path | None = args.per_block_dir
    if needs_live:
        if per_block_dir is None:
            raise ValueError(
                "--per-block-dir is required when --fork-blocks or --live-sample-offsets is set"
            )
        _preflight_directory(per_block_dir, "--per-block-dir")
        validate_rpc_url(args.fork_url)
        live_validated = validate_dual_deep_2tx_params(
            anvil_backend=args.anvil_backend,
            hardfork=args.hardfork,
            fork_url=args.fork_url,
            fork_block=1,
            surge_deposits_eth=args.surge_deposits_eth,
            base_fees_gwei=args.base_fees_gwei,
            bribe_wei=args.bribe_wei,
            bribe_share_bps=args.bribe_share_bps,
            execution_base_fee_wei=args.execution_base_fee_wei,
            sizing_grid_steps=args.sizing_grid_steps,
            min_dual_leg_reth_wei=args.min_dual_leg_reth_wei,
            counterfactual_1tx_gas_estimate=args.counterfactual_1tx_gas,
            startup_timeout_s=args.startup_timeout_s,
        )

    # Load and strictly verify every existing drill JSON before any network call or Anvil startup.
    existing_drills: list[Mapping[str, Any]] = []
    existing_file_shas: list[str] = []
    existing_blocks: set[int] = set()
    ref_surges: list[str] | None = None
    ref_bfs: list[str] | None = None
    ref_cf_gas: int | None = None

    for idx, path in enumerate(existing_paths):
        label = f"--existing-drill-json[{idx}]"
        doc, fsha = _load_strict_regular_json(path, label)
        if not verify_dual_deep_2tx_osaka_drill_report(
            doc
        ) or not verify_input_dual_deep_2tx_drill_report(doc, require_all_invariants_passed=True):
            raise ValueError(f"{label} failed drill verification or invariants: {path}")
        prov = doc["fork_provenance"]
        blk = int(prov["fork_block_number"])
        if blk in existing_blocks:
            raise ValueError(f"duplicate fork_block_number ({blk}) in --existing-drill-json")
        existing_blocks.add(blk)

        surges = list(prov["surge_deposits_eth_wei"])
        bfs = list(prov["base_fees_wei"])
        cf_gas = int(prov["counterfactual_1tx_gas_estimate"])
        if ref_surges is None:
            ref_surges = surges
            ref_bfs = bfs
            ref_cf_gas = cf_gas
        else:
            if surges != ref_surges:
                raise ValueError(
                    f"mismatched surge_deposits_eth_wei in {label} (block {blk}): "
                    f"{surges} != {ref_surges}"
                )
            if bfs != ref_bfs:
                raise ValueError(
                    f"mismatched base_fees_wei in {label} (block {blk}): {bfs} != {ref_bfs}"
                )
            if cf_gas != ref_cf_gas:
                raise ValueError(
                    f"mismatched counterfactual_1tx_gas_estimate in {label} (block {blk}): "
                    f"{cf_gas} != {ref_cf_gas}"
                )

        existing_drills.append(doc)
        existing_file_shas.append(fsha)

    # Check live parameter grid compatibility & explicit fork-block duplicates BEFORE any RPC/Anvil.
    if needs_live and live_validated is not None and ref_surges is not None:
        live_surges = [str(x) for x in live_validated["surge_deposits_eth_wei"]]
        live_bfs = [str(x) for x in live_validated["base_fees_wei"]]
        live_cf = int(live_validated["counterfactual_1tx_gas_estimate"])
        if live_surges != ref_surges:
            raise ValueError(
                f"live --surge-deposits-eth ({live_surges}) does not match existing drills "
                f"({ref_surges})"
            )
        if live_bfs != ref_bfs:
            raise ValueError(
                f"live --base-fees-gwei ({live_bfs}) does not match existing drills ({ref_bfs})"
            )
        if live_cf != ref_cf_gas:
            raise ValueError(
                f"live --counterfactual-1tx-gas ({live_cf}) does not match existing drills "
                f"({ref_cf_gas})"
            )

    overlap_explicit = existing_blocks.intersection(fork_blocks)
    if overlap_explicit:
        raise ValueError(
            "duplicate block numbers across --existing-drill-json and --fork-blocks: "
            f"{sorted(overlap_explicit)}"
        )

    # Resolve --live-sample-offsets via a single strict HTTPS eth_blockNumber call (zero retries).
    resolved_offset_blocks: list[int] = []
    if live_offsets:
        latest_block = fetch_latest_block_number_once(
            args.fork_url,
            timeout_s=args.rpc_timeout_s,
            http_post=http_post,
        )
        for off in live_offsets:
            target_blk = latest_block - off
            if target_blk < 1:
                raise ValueError(
                    f"live sample offset {off} exceeds latest block {latest_block} "
                    f"(resolved {target_blk} < 1)"
                )
            resolved_offset_blocks.append(target_blk)

    # Final duplicate-block check across ALL three sources BEFORE launching ANY Anvil container.
    seen_all: set[int] = set(existing_blocks)
    for blk in fork_blocks:
        if blk in seen_all:
            raise ValueError(f"duplicate block number across sources: {blk}")
        seen_all.add(blk)
    for blk in resolved_offset_blocks:
        if blk in seen_all:
            raise ValueError(
                f"duplicate block number ({blk}) resolved from --live-sample-offsets against "
                "--existing-drill-json or --fork-blocks"
            )
        seen_all.add(blk)

    live_blocks = sorted((*fork_blocks, *resolved_offset_blocks))

    # Preflight EVERY per-block output path before launching any Anvil container.
    per_block_paths: list[tuple[int, Path]] = []
    if live_blocks:
        if per_block_dir is None:
            raise ValueError("--per-block-dir is required for live execution")
        for blk in live_blocks:
            blk_path = per_block_dir / f"dual_2tx_block_{blk}.json"
            _preflight_exclusive_output(blk_path, f"per-block output (block {blk})")
            blk_res = blk_path.resolve(strict=False)
            if blk_res == out_resolved or (md_resolved is not None and blk_res == md_resolved):
                raise ValueError(
                    f"per-block output path {blk_path} collides with --output-json or --output-md"
                )
            if blk_res in existing_resolved:
                raise ValueError(
                    f"per-block output path {blk_path} collides with --existing-drill-json"
                )
            per_block_paths.append((blk, blk_path))

    # Execute live pinned Osaka Anvil drills sequentially.
    live_drills: list[Mapping[str, Any]] = []
    live_file_shas: list[str] = []
    for blk, blk_path in per_block_paths:
        drill_report = run_dual_deep_2tx_osaka_drill(
            out_path=blk_path,
            markdown_out_path=None,
            anvil_backend=args.anvil_backend,
            hardfork=args.hardfork,
            docker_image=args.docker_image,
            fork_url=args.fork_url,
            fork_block=blk,
            artifacts_dir=args.artifacts_dir,
            surge_deposits_eth=args.surge_deposits_eth,
            base_fees_gwei=args.base_fees_gwei,
            bribe_wei=args.bribe_wei,
            bribe_share_bps=args.bribe_share_bps,
            execution_base_fee_wei=args.execution_base_fee_wei,
            sizing_grid_steps=args.sizing_grid_steps,
            min_dual_leg_reth_wei=args.min_dual_leg_reth_wei,
            counterfactual_1tx_gas_estimate=args.counterfactual_1tx_gas,
            startup_timeout_s=args.startup_timeout_s,
            use_access_list=not args.no_access_list,
        )
        actual_blk = int(drill_report["fork_provenance"]["fork_block_number"])
        if actual_blk != blk:
            raise RuntimeError(
                f"live drill forked block mismatch: requested {blk}, got {actual_blk}"
            )
        if not verify_input_dual_deep_2tx_drill_report(
            drill_report, require_all_invariants_passed=True
        ):
            raise RuntimeError(f"live drill at block {blk} failed invariants or verification")
        live_file_sha = (
            sha256_hex(blk_path.read_bytes())
            if blk_path.is_file()
            else sha256_hex(canonical_json(drill_report) + b"\n")
        )
        live_drills.append(drill_report)
        live_file_shas.append(live_file_sha)

    all_drills = [*existing_drills, *live_drills]
    all_file_shas = [*existing_file_shas, *live_file_shas]

    report = aggregate_dual_deep_2tx_drills(
        all_drills,
        recommend_1tx_savings_threshold_wei=args.recommend_1tx_savings_threshold_wei,
        source_file_sha256s=all_file_shas,
    )
    if not verify_dual_deep_multiblock_replay_report(report):
        raise RuntimeError(
            "internal self-verification failed for dual-deep multiblock replay report"
        )

    md_content = (
        render_dual_deep_multiblock_replay_markdown(report) if args.output_md is not None else None
    )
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
        RpcQueryError,
        ValueError,
        TypeError,
        RuntimeError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    stdout_summary = {
        "schema": report["schema"],
        "output_json": str(args.output_json),
        "output_md": None if args.output_md is None else str(args.output_md),
        "report_sha256": report["report_sha256"],
        "shadow_only": report["shadow_only"],
        "real_state_only": report["real_state_only"],
        "raw_signed_tx_redacted": report["raw_signed_tx_redacted"],
        "execution_eligible": report["execution_eligible"],
        "release_permitted": report["release_permitted"],
        "promotion_evaluated": report["promotion_evaluated"],
        "counts_toward_direct_5bps_gate": report["counts_toward_direct_5bps_gate"],
        "summary": report["summary"],
    }
    print(canonical_json(stdout_summary).decode("utf-8"))
    return 0


__all__ = [
    "DEFAULT_RPC_TIMEOUT_S",
    "MAX_INPUT_FILE_BYTES",
    "MAX_RPC_RESPONSE_BYTES",
    "MAX_RPC_TIMEOUT_S",
    "RpcQueryError",
    "build_arg_parser",
    "execute_cli",
    "fetch_latest_block_number_once",
    "main",
    "parse_csv_int_list",
    "redact_rpc_url",
    "write_exclusive_canonical_json",
    "write_exclusive_markdown",
]

if __name__ == "__main__":
    raise SystemExit(main())
