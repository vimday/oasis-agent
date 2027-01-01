#!/usr/bin/env python3
"""Read-only Saturn-1 Burnable Collateral & Queue-Lock Regime Analyzer CLI.

Supports TWO mutually exclusive, observation-only modes
(``oasis.reth-burnable-collateral-regime.v1``):

1. **Offline 0-RPC mode**:
   ``--cl-probe-json <path> --wsteth-pools-json <path>`` (+ optional
   ``--osaka-whale-drill-json <path>``) and either ``--collateral-snapshot-json <path>`` OR
   explicit wei flags (``--resolved-deposit-pool-address``, ``--deposit-pool-balance-wei``,
   ``--deposit-pool-excess-balance-wei``, ``--reth-contract-eth-balance-wei``,
   ``--reth-total-collateral-wei``, plus optional ``--deposit-pool-node-balance-wei`` and
   ``--legacy-deposit-pool-excess-balance-wei``).
2. **Live same-block USD 0 ``Multicall3`` capture mode**:
   ``--live-capture --ledger-path <sqlite> --evidence-dir <dir>`` (+ optional
   ``--live-block latest|<N>``, default ``latest``, and optional ``--osaka-whale-drill-json``):
   captures same-block 8-call ``Multicall3`` pool snapshots via
   :func:`scripts.run_reth_dual_deep_2tx_shadow._capture_live_same_block_snapshots`, plus Call 9
   resolving ``rocketDepositPool`` via ``RocketStorage.getAddress(bytes32)`` at the pinned block,
   plus Call 10 pinned same-block ``Multicall3.aggregate3`` reading ``getChainId``,
   ``getBlockNumber``, ``getLastBlockHash``, ``resolved_dp.getBalance``,
   ``resolved_dp.getExcessBalance``, ``resolved_dp.getNodeBalance`` (``allowFailure=True``),
   ``rETH.getTotalCollateral``, ``rETH.getExchangeRate``, ``Multicall3.getEthBalance(rETH)``, and
   ``legacy_dp.getExcessBalance`` (``allowFailure=True``) = **10 free RPC calls total**, strictly
   reserved on the original SQLite ``RpcBudget`` ledger before I/O with zero retries and plain
   HTTPS only.

Hard safety invariants:
- ZERO private keys, ZERO signing, ZERO raw signed transactions, ZERO broadcasts, NEVER reads
  ``.env``, ZERO paid RPC (``rpc_cost_usd_micros: 0``).
- 100% pure Python ``int`` accounting (ZERO ``float``, ZERO ``assert``, ZERO true-division ``/``).
- Exclusive atomic writes (``O_CREAT | O_EXCL | O_NOFOLLOW`` staging + ``os.link`` publish)
  refusing symlinks, symlink ancestors, input/output aliasing, and pre-existing files.
- Self-verifies every report via :func:`verify_burnable_collateral_regime_report` before writing.
"""

import argparse
import os
import re
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final

import httpx

# Keep the direct script entry point usable outside the repository working directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.fastpath.bridge import FastpathCallError, FastpathUnavailableError
from oasis_agent.fastpath.burn_competition import MAINNET_CHAIN_ID
from oasis_agent.fastpath.reth_burnable_collateral_regime import (
    CAPTURE_MODE_LIVE_MULTICALL3,
    CAPTURE_MODE_OFFLINE,
    COLLATERAL_SNAPSHOT_SCHEMA,
    COLLATERAL_SOURCE_EXPLICIT,
    COLLATERAL_SOURCE_LIVE_MULTICALL3,
    COLLATERAL_SOURCE_SNAPSHOT_JSON,
    DEFAULT_BASE_FEES_GWEI_STR,
    DEFAULT_REFERENCE_MEGAPOOL_INFLOWS_ETH_STR,
    MAX_JSON_BYTES,
    MULTICALL3_ADDRESS,
    ROCKET_DEPOSIT_POOL_KEY_BYTES32,
    ROCKET_STORAGE_ADDRESS,
    ZERO_ADDRESS,
    CollateralAbiDecodeError,
    StrictJsonError,
    analyze_burnable_collateral_regime,
    build_collateral_state_multicall3_calls,
    decode_collateral_state_multicall3_return,
    decode_get_address_return,
    encode_aggregate3_calldata,
    encode_get_address_calldata,
    render_burnable_collateral_regime_markdown,
    seal_collateral_snapshot,
    strict_json_loads,
    verify_burnable_collateral_regime_report,
    verify_collateral_snapshot,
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
    MAX_MIN_DUAL_LEG_RETH_WEI,
    MAX_PER_CROSSED_TICK_GAS,
    MAX_SPLIT_GRID_STEPS,
    MIN_SPLIT_GRID_STEPS,
    RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
    RustDualDeep2TxBridge,
    parse_surge_deposits_eth,
)
from oasis_agent.fastpath.reth_whale_exit_split import (
    parse_decimal_scaled_int,
    parse_decimal_sweep,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc import reth_public
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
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
    SOURCE_ALIAS,
    parse_block_tag,
    redact_rpc_url,
)
from scripts.run_reth_dual_deep_2tx_shadow import (
    LiveCaptureFault as ShadowLiveCaptureFault,
)
from scripts.run_reth_dual_deep_2tx_shadow import (
    _capture_live_same_block_snapshots,
)

DEFAULT_LIVE_MAX_REQUESTS: Final[int] = 10
MIN_LIVE_MAX_REQUESTS: Final[int] = 6
NEEDED_LEDGER_CALLS_LIVE: Final[int] = 6
MAX_RESPONSE_BYTES: Final[int] = 16 * 1024 * 1024
_EXCLUSIVE_STAGE_ATTEMPTS: Final[int] = 16
_HEX_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{40}$")

HttpPost = reth_public.HttpPost
validate_rpc_url = reth_public.validate_rpc_url


class MalformedRpcResponse(ValueError):
    """Raised when a JSON-RPC response violates strict structural validation."""


class LiveCollateralCaptureFault(RuntimeError):
    """Single-shot fail-closed stop condition during live same-block collateral capture."""

    def __init__(self, stage: str, error_type: str, detail: str) -> None:
        super().__init__(f"{stage}: {error_type}: {detail}")
        self.stage = stage
        self.error_type = error_type
        self.detail = detail


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


def _sleep_ms(wait_ms: int) -> None:
    if wait_ms <= 0:
        return
    deadline = time.monotonic_ns() + wait_ms * 1_000_000
    while time.monotonic_ns() < deadline:
        remaining_ms = (deadline - time.monotonic_ns()) // 1_000_000
        if remaining_ms >= 1000:
            time.sleep(1)
        elif remaining_ms > 0:
            time.sleep(0)
        else:
            break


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


def _tick_gas_arg(text: str) -> int:
    value = _nonneg_int_arg(text)
    if value > MAX_PER_CROSSED_TICK_GAS:
        raise argparse.ArgumentTypeError(
            f"per-crossed-tick gas must be in 0..={MAX_PER_CROSSED_TICK_GAS}, got {value}"
        )
    return value


def _min_dual_leg_reth_wei_arg(text: str) -> int:
    value = _nonneg_int_arg(text)
    if value > MAX_MIN_DUAL_LEG_RETH_WEI:
        raise argparse.ArgumentTypeError(
            f"expected integer in 0..={MAX_MIN_DUAL_LEG_RETH_WEI}, got {text!r}"
        )
    return value


def _nonzero_addr_arg(text: str) -> str:
    if _HEX_ADDR_RE.fullmatch(text) is None:
        raise argparse.ArgumentTypeError(f"expected 0x-prefixed 20-byte hex address, got {text!r}")
    lowered = text.lower()
    if lowered == ZERO_ADDRESS:
        raise argparse.ArgumentTypeError("address must be non-zero")
    return lowered


# ---------------------------------------------------------------------------
# Symlink-safe strict input loading & exclusive atomic output writes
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
        candidate = parent.joinpath(f".tmp-burnable-collateral-regime-{nonce}{suffix}")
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


def _load_strict_input_json(path: Path, label: str) -> tuple[Mapping[str, Any], str]:
    _reject_symlink_ancestors(path, label)
    if path.is_symlink() or not path.exists() or not path.is_file():
        raise ValueError(f"{label} must be an existing regular non-symlink file: {path}")
    size = path.stat().st_size
    if size > MAX_JSON_BYTES:
        raise ValueError(f"{label} exceeds max size ({size} > {MAX_JSON_BYTES})")
    raw = path.read_bytes()
    doc = strict_json_loads(raw)
    if not isinstance(doc, Mapping):
        raise ValueError(f"{label} root must be a JSON object")
    return doc, sha256_hex(raw)


# ---------------------------------------------------------------------------
# Live same-block RocketStorage + Multicall3.aggregate3 2-call collateral probe
# ---------------------------------------------------------------------------


def _prepare_ledger_and_check_headroom(
    *,
    ledger_path: Path,
    policy: BudgetPolicy,
    needed_calls: int,
) -> None:
    _reject_symlink_ancestors(ledger_path, "--ledger-path")
    if ledger_path.is_symlink():
        raise ValueError(f"refusing symlink ledger: {ledger_path}")
    if ledger_path.exists():
        if not ledger_path.is_file():
            raise ValueError(f"ledger path is not a regular file: {ledger_path}")
        with RpcBudget(ledger_path, (policy,), require_existing=True, read_only=True) as budget:
            used = budget.counts()[SOURCE_ALIAS]
    else:
        parent = ledger_path.parent
        if not parent.exists():
            parent.mkdir(parents=True, exist_ok=True)
        _reject_symlink_ancestors(parent, "ledger parent")
        with RpcBudget(ledger_path, (policy,)) as budget:
            used = budget.counts()[SOURCE_ALIAS]
    remaining = policy.max_requests - used
    if remaining < needed_calls:
        raise LiveCollateralCaptureFault(
            "preflight",
            "BudgetRefused",
            f"remaining ledger quota ({remaining}) below required ({needed_calls})",
        )


def _execute_budgeted_eth_call(
    *,
    stage: str,
    to_address: str,
    calldata: str,
    pinned_block_number: int,
    rpc_url: str,
    ledger_path: Path,
    policy: BudgetPolicy,
    post_fn: HttpPost,
    clock: Callable[[], int],
    sleep_ms: Callable[[int], None],
) -> tuple[object, dict[str, Any]]:
    """Reserve 1 call on original RpcBudget ledger BEFORE I/O and run single-shot eth_call."""
    try:
        while True:
            with RpcBudget(ledger_path, (policy,), require_existing=True) as budget:
                wait = budget.reserve_now(SOURCE_ALIAS, clock=clock)
            if not wait:
                break
            sleep_ms(wait)
    except ValueError as exc:
        raise LiveCollateralCaptureFault(stage, "BudgetRefused", str(exc)) from exc

    body = canonical_json(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "eth_call",
            "params": [{"to": to_address, "data": calldata}, hex(pinned_block_number)],
        }
    )
    status = 0
    raw = b""
    transport_err: Exception | None = None
    try:
        status, raw = post_fn(rpc_url, body)
    except (httpx.HTTPError, OSError, MalformedRpcResponse) as exc:
        transport_err = exc

    evidence_rec: dict[str, Any] = {
        "stage": stage,
        "method": "eth_call",
        "to": to_address,
        "block_number": pinned_block_number,
        "status_code": status,
        "request_sha256": sha256_hex(body),
        "response_sha256": sha256_hex(raw),
    }
    if transport_err is not None:
        raise LiveCollateralCaptureFault(stage, "TransportError", type(transport_err).__name__)
    if status == 429:
        raise LiveCollateralCaptureFault(stage, "RateLimited", "HTTP 429")
    if status != 200:
        raise LiveCollateralCaptureFault(stage, "HttpStatus", f"HTTP {status}")

    try:
        envelope = strict_json_loads(raw)
    except StrictJsonError as exc:
        raise LiveCollateralCaptureFault(stage, "MalformedResponse", str(exc)) from exc

    if not isinstance(envelope, dict) or envelope.get("jsonrpc") != "2.0":
        raise LiveCollateralCaptureFault(stage, "MalformedResponse", "not a JSON-RPC 2.0 object")
    if envelope.get("id") != 1:
        raise LiveCollateralCaptureFault(stage, "MalformedResponse", "JSON-RPC id mismatch")
    if "error" in envelope:
        err = envelope["error"]
        code = err.get("code") if isinstance(err, dict) else None
        raise LiveCollateralCaptureFault(stage, "JsonRpcError", f"code {code!r}")
    if "result" not in envelope:
        raise LiveCollateralCaptureFault(stage, "MalformedResponse", "missing result")
    return envelope["result"], evidence_rec


def _probe_pinned_saturn1_collateral_state(
    *,
    pinned_block_number: int,
    pinned_block_hash: str,
    pinned_parent_hash: str,
    pinned_exchange_rate_wad: int,
    rpc_url: str,
    ledger_path: Path,
    policy: BudgetPolicy,
    http_timeout_s: int,
    http_post: HttpPost | None,
    clock: Callable[[], int],
    sleep_ms: Callable[[int], None],
) -> dict[str, Any]:
    """Capture RocketStorage resolution (Call 9) + 10-subcall Multicall3 state (Call 10)."""

    def _run_two_calls(post_fn: HttpPost) -> dict[str, Any]:
        # Call 9: Resolve active rocketDepositPool via RocketStorage.getAddress(bytes32).
        resolve_calldata = encode_get_address_calldata(ROCKET_DEPOSIT_POOL_KEY_BYTES32)
        resolve_res, resolve_ev = _execute_budgeted_eth_call(
            stage="rocket_storage_get_address",
            to_address=ROCKET_STORAGE_ADDRESS,
            calldata=resolve_calldata,
            pinned_block_number=pinned_block_number,
            rpc_url=rpc_url,
            ledger_path=ledger_path,
            policy=policy,
            post_fn=post_fn,
            clock=clock,
            sleep_ms=sleep_ms,
        )
        try:
            resolved_dp = decode_get_address_return(
                resolve_res, "RocketStorage.getAddress(rocketDepositPool)"
            )
        except CollateralAbiDecodeError as exc:
            raise LiveCollateralCaptureFault(
                "rocket_storage_get_address", "AbiDecodeError", str(exc)
            ) from exc

        # Call 10: Pinned same-block 10-subcall Multicall3.aggregate3 collateral state batch.
        subcalls = build_collateral_state_multicall3_calls(resolved_dp)
        mc_calldata = encode_aggregate3_calldata(subcalls)
        mc_res, mc_ev = _execute_budgeted_eth_call(
            stage="collateral_state_multicall3",
            to_address=MULTICALL3_ADDRESS,
            calldata=mc_calldata,
            pinned_block_number=pinned_block_number,
            rpc_url=rpc_url,
            ledger_path=ledger_path,
            policy=policy,
            post_fn=post_fn,
            clock=clock,
            sleep_ms=sleep_ms,
        )
        try:
            decoded = decode_collateral_state_multicall3_return(
                mc_res, resolved_deposit_pool_address=resolved_dp
            )
        except CollateralAbiDecodeError as exc:
            raise LiveCollateralCaptureFault(
                "collateral_state_multicall3", "MulticallDecodeError", str(exc)
            ) from exc
        except ValueError as exc:
            raise LiveCollateralCaptureFault(
                "collateral_state_multicall3", "ConservationViolation", str(exc)
            ) from exc

        chain_id = int(decoded["chain_id"])
        block_num = int(decoded["block_number"])
        last_hash = str(decoded["last_block_hash"])
        exchange_rate_wad = int(decoded["exchange_rate_wad"])

        if chain_id != MAINNET_CHAIN_ID:
            raise LiveCollateralCaptureFault(
                "collateral_state_multicall3",
                "ChainIdMismatch",
                f"expected {MAINNET_CHAIN_ID}, got {chain_id}",
            )
        if block_num != pinned_block_number:
            raise LiveCollateralCaptureFault(
                "collateral_state_multicall3",
                "BlockNumberMismatch",
                f"expected {pinned_block_number}, got {block_num}",
            )
        if last_hash != pinned_parent_hash:
            raise LiveCollateralCaptureFault(
                "collateral_state_multicall3",
                "ParentHashReorgDrift",
                f"expected {pinned_parent_hash}, got {last_hash}",
            )
        if exchange_rate_wad != pinned_exchange_rate_wad:
            raise LiveCollateralCaptureFault(
                "collateral_state_multicall3",
                "ExchangeRateDrift",
                f"expected {pinned_exchange_rate_wad}, got {exchange_rate_wad}",
            )

        snapshot_doc = seal_collateral_snapshot(
            {
                "schema": COLLATERAL_SNAPSHOT_SCHEMA,
                "chain_id": MAINNET_CHAIN_ID,
                "block_number": pinned_block_number,
                "block_hash": pinned_block_hash,
                "parent_hash": pinned_parent_hash,
                "exchange_rate_wad": str(exchange_rate_wad),
                "collateral_state": decoded["collateral_state"],
                "rpc_evidence": [resolve_ev, mc_ev],
                "shadow_only": True,
                "observation_only": True,
                "execution_eligible": False,
                "release_permitted": False,
                "promotion_evaluated": False,
                "counts_toward_direct_5bps_gate": False,
                "rpc_cost_usd_micros": 0,
            }
        )
        if not verify_collateral_snapshot(snapshot_doc):
            raise LiveCollateralCaptureFault(
                "collateral_state_multicall3",
                "SnapshotVerificationFailed",
                "internal collateral snapshot verification failed",
            )
        return snapshot_doc

    if http_post is not None:
        return _run_two_calls(http_post)

    with httpx.Client(timeout=http_timeout_s) as client:
        bounded = reth_public.bounded_post(client, MAX_RESPONSE_BYTES, MalformedRpcResponse)
        return _run_two_calls(bounded)


def _capture_live_10call_snapshots_and_collateral(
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
) -> tuple[Mapping[str, Any], str, Mapping[str, Any], str, dict[str, Any], str, int, str]:
    """Capture same-block 8-call pool snapshots + 2-call Saturn-1 collateral state (10 RPCs)."""
    validate_rpc_url(rpc_url)
    redacted_url = redact_rpc_url(rpc_url)
    parse_block_tag(live_block)

    if not (MIN_LIVE_MAX_REQUESTS <= max_requests <= MAX_MAX_REQUESTS):
        raise ValueError(
            f"--max-requests must be in {MIN_LIVE_MAX_REQUESTS}..{MAX_MAX_REQUESTS}, "
            f"got {max_requests}"
        )
    if not (0 <= min_interval_ms <= MAX_MIN_INTERVAL_MS):
        raise ValueError(f"--min-interval-ms must be in 0..{MAX_MIN_INTERVAL_MS}")
    if not (MIN_HTTP_TIMEOUT_S <= http_timeout_s <= MAX_HTTP_TIMEOUT_S):
        raise ValueError(f"--http-timeout-s must be in {MIN_HTTP_TIMEOUT_S}..{MAX_HTTP_TIMEOUT_S}")

    collateral_snap_out = evidence_dir.joinpath("collateral_snapshot.json")
    _preflight_exclusive_output(collateral_snap_out, "evidence collateral_snapshot.json")

    policy = BudgetPolicy(
        source=SOURCE_ALIAS,
        max_requests=max_requests,
        min_interval_ms=min_interval_ms,
    )
    _prepare_ledger_and_check_headroom(
        ledger_path=ledger_path,
        policy=policy,
        needed_calls=NEEDED_LEDGER_CALLS_LIVE,
    )

    effective_clock = _wall_ms if clock is None else clock
    effective_sleep = (
        sleep_ms
        if sleep_ms is not None
        else (_noop_sleep_ms if http_post is not None else _sleep_ms)
    )

    try:
        (
            cl_probe_doc,
            cl_file_sha,
            wsteth_pools_doc,
            ws_file_sha,
            total_requests,
            redacted_from_shadow,
        ) = _capture_live_same_block_snapshots(
            live_block=live_block,
            rpc_url=rpc_url,
            ledger_path=ledger_path,
            evidence_dir=evidence_dir,
            words_per_pool=words_per_pool,
            max_ticks_per_pool=max_ticks_per_pool,
            ekubo_steps=ekubo_steps,
            max_requests=max_requests,
            min_interval_ms=min_interval_ms,
            http_timeout_s=http_timeout_s,
            http_post=http_post,
            clock=effective_clock,
            sleep_ms=effective_sleep,
            perf_counter_ns=perf_counter_ns,
        )
    except ShadowLiveCaptureFault as exc:
        raise LiveCollateralCaptureFault("same_block_snapshots", "CaptureFault", str(exc)) from exc

    pinned_block_number = int(cl_probe_doc["block"]["block_number"])
    pinned_block_hash = str(cl_probe_doc["block"]["block_hash"])
    ws_prov = wsteth_pools_doc.get("provenance")
    if not isinstance(ws_prov, Mapping) or type(ws_prov.get("parent_hash")) is not str:
        raise LiveCollateralCaptureFault(
            "collateral_state_multicall3",
            "MissingParentHash",
            "wsteth_pools provenance missing parent_hash",
        )
    pinned_parent_hash = str(ws_prov["parent_hash"])
    pinned_exchange_rate_wad = int(cl_probe_doc["exchange_rate_wad"], 10)

    collateral_snapshot_doc = _probe_pinned_saturn1_collateral_state(
        pinned_block_number=pinned_block_number,
        pinned_block_hash=pinned_block_hash,
        pinned_parent_hash=pinned_parent_hash,
        pinned_exchange_rate_wad=pinned_exchange_rate_wad,
        rpc_url=rpc_url,
        ledger_path=ledger_path,
        policy=policy,
        http_timeout_s=http_timeout_s,
        http_post=http_post,
        clock=effective_clock,
        sleep_ms=effective_sleep,
    )
    write_exclusive_canonical_json(collateral_snap_out, collateral_snapshot_doc)
    coll_file_sha = sha256_hex(collateral_snap_out.read_bytes())
    return (
        cl_probe_doc,
        cl_file_sha,
        wsteth_pools_doc,
        ws_file_sha,
        collateral_snapshot_doc,
        coll_file_sha,
        total_requests + 2,
        redacted_from_shadow or redacted_url,
    )


# ---------------------------------------------------------------------------
# Argument parser, validation, and CLI execution
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only Saturn-1 Burnable Collateral & Queue-Lock Regime Analyzer "
            "(oasis.reth-burnable-collateral-regime.v1)."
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
    parser.add_argument(
        "--collateral-snapshot-json",
        type=Path,
        default=None,
        help=(
            "Offline mode: path to sealed oasis.reth-burnable-collateral-snapshot.v1 JSON "
            "(or strict unsealed collateral snapshot JSON)."
        ),
    )
    parser.add_argument(
        "--resolved-deposit-pool-address",
        type=_nonzero_addr_arg,
        default=None,
        help="Offline explicit mode: non-zero 20-byte hex address resolved from RocketStorage.",
    )
    parser.add_argument(
        "--deposit-pool-balance-wei",
        type=_nonneg_int_arg,
        default=None,
        help="Offline explicit mode: resolved RocketDepositPool.getBalance() in wei.",
    )
    parser.add_argument(
        "--deposit-pool-excess-balance-wei",
        type=_nonneg_int_arg,
        default=None,
        help="Offline explicit mode: resolved RocketDepositPool.getExcessBalance() in wei.",
    )
    parser.add_argument(
        "--reth-contract-eth-balance-wei",
        type=_nonneg_int_arg,
        default=None,
        help="Offline explicit mode: RocketTokenRETH direct ETH balance in wei.",
    )
    parser.add_argument(
        "--reth-total-collateral-wei",
        type=_nonneg_int_arg,
        default=None,
        help="Offline explicit mode: RocketTokenRETH.getTotalCollateral() in wei.",
    )
    parser.add_argument(
        "--deposit-pool-node-balance-wei",
        type=_nonneg_int_arg,
        default=None,
        help="Offline explicit mode (optional): resolved RocketDepositPool.getNodeBalance() wei.",
    )
    parser.add_argument(
        "--legacy-deposit-pool-excess-balance-wei",
        type=_nonneg_int_arg,
        default=None,
        help="Offline explicit mode (optional): legacy DepositPool.getExcessBalance() wei.",
    )
    # Shared optional Osaka drill calibration
    parser.add_argument(
        "--osaka-whale-drill-json",
        type=Path,
        default=None,
        help="Optional path to sealed oasis.reth-whale-exit-osaka-drill.v1 for gas calibration.",
    )
    # Mode 2: Live USD 0 same-block 10-call Multicall3 capture inputs
    parser.add_argument(
        "--live-capture",
        action="store_true",
        default=False,
        help=(
            "Live mode (USD 0): capture 8-call same-block pool snapshots + RocketStorage "
            "resolution (Call 9) + 10-subcall Multicall3 collateral state (Call 10) = 10 RPCs."
        ),
    )
    parser.add_argument(
        "--live-block",
        type=str,
        default=None,
        help="Live mode: 'latest' (default with --live-capture) or positive base-10 block number.",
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
        help="Live mode: directory for same-block captured snapshots and raw RPC evidence.",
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
            f"Live mode: max initialized ticks per pool "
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
            f"Live mode: RPC request budget cap per ledger "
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
    # Sweep, gas, and parity parameters (pure integer)
    parser.add_argument(
        "--reference-megapool-inflows-eth",
        type=str,
        default=DEFAULT_REFERENCE_MEGAPOOL_INFLOWS_ETH_STR,
        help=(
            "Comma-separated positive decimal ETH reference direct Megapool inflow sweep "
            f"(default: {DEFAULT_REFERENCE_MEGAPOOL_INFLOWS_ETH_STR})."
        ),
    )
    parser.add_argument(
        "--base-fees-gwei",
        type=str,
        default=DEFAULT_BASE_FEES_GWEI_STR,
        help=(
            "Comma-separated non-negative decimal Gwei base-fee frontier ladder "
            f"(default: {DEFAULT_BASE_FEES_GWEI_STR})."
        ),
    )
    parser.add_argument(
        "--base-fee-gwei",
        type=str,
        default=None,
        help="Optional non-negative decimal Gwei override for the block's effective base fee.",
    )
    parser.add_argument(
        "--exchange-rate-wad",
        type=_pos_int_arg,
        default=None,
        help="Optional positive integer rETH exchange rate override in WAD (1e18).",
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
        type=_tick_gas_arg,
        default=DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
        help=(
            f"Dynamic gas surcharge per crossed Ekubo tick "
            f"(0..={MAX_PER_CROSSED_TICK_GAS}, default: {DEFAULT_EKUBO_PER_CROSSED_TICK_GAS})."
        ),
    )
    parser.add_argument(
        "--wsteth-per-crossed-tick-gas",
        type=_tick_gas_arg,
        default=DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
        help=(
            f"Dynamic gas surcharge per crossed wstETH tick "
            f"(0..={MAX_PER_CROSSED_TICK_GAS}, default: {DEFAULT_WSTETH_PER_CROSSED_TICK_GAS})."
        ),
    )
    parser.add_argument(
        "--bribe-share-bps",
        type=_nonneg_int_arg,
        default=DEFAULT_BRIBE_SHARE_BPS,
        help=f"Maximum policy bribe share in bps (default: {DEFAULT_BRIBE_SHARE_BPS}).",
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
        type=_nonneg_int_arg,
        default=DEFAULT_MIN_NET_PROFIT_WEI,
        help=f"Minimum net profit floor in wei (default: {DEFAULT_MIN_NET_PROFIT_WEI}).",
    )
    parser.add_argument(
        "--min-dual-leg-reth-wei",
        type=_min_dual_leg_reth_wei_arg,
        default=DEFAULT_MIN_DUAL_LEG_RETH_WEI,
        help=(
            "Optional minimum per-leg rETH floor in wei for dual_deep_sequential_2tx "
            f"(0..={MAX_MIN_DUAL_LEG_RETH_WEI}, default: {DEFAULT_MIN_DUAL_LEG_RETH_WEI}, "
            f"recommended Osaka: {RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI})."
        ),
    )
    parser.add_argument(
        "--verify-python-parity",
        action="store_true",
        default=False,
        help="Cross-verify 0-wei bit-exact Rust vs Python parity across the full frontier matrix.",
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


def _has_any_explicit_collateral_flag(args: argparse.Namespace) -> bool:
    return any(
        val is not None
        for val in (
            args.resolved_deposit_pool_address,
            args.deposit_pool_balance_wei,
            args.deposit_pool_excess_balance_wei,
            args.reth_contract_eth_balance_wei,
            args.reth_total_collateral_wei,
            args.deposit_pool_node_balance_wei,
            args.legacy_deposit_pool_excess_balance_wei,
        )
    )


def _validate_mode_and_paths(args: argparse.Namespace) -> bool:
    is_live = bool(args.live_capture)
    has_offline_pools = args.cl_probe_json is not None or args.wsteth_pools_json is not None
    has_explicit_coll = _has_any_explicit_collateral_flag(args)
    has_coll_snap = args.collateral_snapshot_json is not None

    if is_live and (has_offline_pools or has_coll_snap or has_explicit_coll):
        raise ValueError(
            "choose either offline mode (--cl-probe-json + --wsteth-pools-json + collateral) "
            "or live mode (--live-capture + --ledger-path + --evidence-dir), not both"
        )
    if is_live:
        if args.ledger_path is None or args.evidence_dir is None:
            raise ValueError("live mode requires --live-capture, --ledger-path, and --evidence-dir")
    else:
        if args.cl_probe_json is None or args.wsteth_pools_json is None:
            raise ValueError("offline mode requires both --cl-probe-json and --wsteth-pools-json")
        if has_coll_snap and has_explicit_coll:
            raise ValueError(
                "offline mode: provide either --collateral-snapshot-json or explicit collateral "
                "wei flags, not both"
            )
        if not has_coll_snap and not has_explicit_coll:
            raise ValueError(
                "offline mode requires --collateral-snapshot-json or explicit collateral wei flags"
            )
        if has_explicit_coll and any(
            val is None
            for val in (
                args.resolved_deposit_pool_address,
                args.deposit_pool_balance_wei,
                args.deposit_pool_excess_balance_wei,
                args.reth_contract_eth_balance_wei,
                args.reth_total_collateral_wei,
            )
        ):
            raise ValueError(
                "explicit collateral mode requires --resolved-deposit-pool-address, "
                "--deposit-pool-balance-wei, --deposit-pool-excess-balance-wei, "
                "--reth-contract-eth-balance-wei, and --reth-total-collateral-wei"
            )
        if (
            args.ledger_path is not None
            or args.evidence_dir is not None
            or args.live_block is not None
        ):
            raise ValueError(
                "--ledger-path, --evidence-dir, and --live-block are only valid with --live-capture"
            )

    _preflight_exclusive_output(args.output_json, "--output-json")
    out_resolved = args.output_json.resolve(strict=False)
    md_resolved: Path | None = None
    if args.output_md is not None:
        _preflight_exclusive_output(args.output_md, "--output-md")
        md_resolved = args.output_md.resolve(strict=False)
        if md_resolved == out_resolved:
            raise ValueError("--output-md must differ from --output-json")

    input_paths: list[Path] = [
        candidate.resolve(strict=False)
        for candidate in (
            args.cl_probe_json,
            args.wsteth_pools_json,
            args.collateral_snapshot_json,
            args.osaka_whale_drill_json,
        )
        if candidate is not None
    ]

    if out_resolved in input_paths:
        raise ValueError("--output-json must not alias any input file")
    if md_resolved is not None and md_resolved in input_paths:
        raise ValueError("--output-md must not alias any input file")

    if is_live:
        ledger_path: Path | None = args.ledger_path
        evidence_dir: Path | None = args.evidence_dir
        if ledger_path is None or evidence_dir is None:
            raise ValueError("live mode requires --live-capture, --ledger-path, and --evidence-dir")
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
    """Validate CLI inputs, gather same-block snapshots, run analyzer, self-verify, and write."""
    is_live = _validate_mode_and_paths(args)

    min_dual_leg_reth_wei = getattr(args, "min_dual_leg_reth_wei", DEFAULT_MIN_DUAL_LEG_RETH_WEI)
    if type(min_dual_leg_reth_wei) is not int or not (
        0 <= min_dual_leg_reth_wei <= MAX_MIN_DUAL_LEG_RETH_WEI
    ):
        raise ValueError(
            f"--min-dual-leg-reth-wei must be an integer in "
            f"0..={MAX_MIN_DUAL_LEG_RETH_WEI}, got {min_dual_leg_reth_wei!r}"
        )

    ref_inflows_wei = parse_surge_deposits_eth(args.reference_megapool_inflows_eth)
    base_fees_wei = parse_decimal_sweep(args.base_fees_gwei, decimals=9, name="--base-fees-gwei")

    base_fee_override_wei: int | None = None
    if args.base_fee_gwei is not None:
        base_fee_override_wei = parse_decimal_scaled_int(
            args.base_fee_gwei, decimals=9, name="--base-fee-gwei"
        )

    osaka_drill_doc: Mapping[str, Any] | None = None
    osaka_drill_file_sha: str | None = None
    if args.osaka_whale_drill_json is not None:
        osaka_drill_doc, osaka_drill_file_sha = _load_strict_input_json(
            args.osaka_whale_drill_json, "--osaka-whale-drill-json"
        )

    collateral_snapshot_doc: Mapping[str, Any] | None = None
    collateral_snapshot_file_sha: str | None = None

    if is_live:
        live_block_tag = "latest" if args.live_block is None else str(args.live_block)
        (
            cl_probe_doc,
            cl_probe_file_sha,
            wsteth_pools_doc,
            wsteth_pools_file_sha,
            collateral_snapshot_doc,
            collateral_snapshot_file_sha,
            capture_requests_used,
            capture_rpc_url_redacted,
        ) = _capture_live_10call_snapshots_and_collateral(
            live_block=live_block_tag,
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
        collateral_source_override = COLLATERAL_SOURCE_LIVE_MULTICALL3
    else:
        cl_probe_doc, cl_probe_file_sha = _load_strict_input_json(
            args.cl_probe_json, "--cl-probe-json"
        )
        wsteth_pools_doc, wsteth_pools_file_sha = _load_strict_input_json(
            args.wsteth_pools_json, "--wsteth-pools-json"
        )
        if args.collateral_snapshot_json is not None:
            collateral_snapshot_doc, collateral_snapshot_file_sha = _load_strict_input_json(
                args.collateral_snapshot_json, "--collateral-snapshot-json"
            )
            collateral_source_override = COLLATERAL_SOURCE_SNAPSHOT_JSON
        else:
            collateral_source_override = COLLATERAL_SOURCE_EXPLICIT
        capture_mode = CAPTURE_MODE_OFFLINE
        capture_requests_used = 0
        capture_rpc_url_redacted = None

    report = analyze_burnable_collateral_regime(
        cl_probe_doc,
        wsteth_pools_doc,
        collateral_snapshot=collateral_snapshot_doc,
        resolved_deposit_pool_address=args.resolved_deposit_pool_address,
        reth_contract_eth_balance_wei=args.reth_contract_eth_balance_wei,
        deposit_pool_balance_wei=args.deposit_pool_balance_wei,
        deposit_pool_excess_balance_wei=args.deposit_pool_excess_balance_wei,
        reth_total_collateral_wei=args.reth_total_collateral_wei,
        deposit_pool_node_balance_wei=args.deposit_pool_node_balance_wei,
        legacy_deposit_pool_excess_balance_wei=args.legacy_deposit_pool_excess_balance_wei,
        osaka_whale_drill=osaka_drill_doc,
        reference_megapool_inflows_eth_wei=ref_inflows_wei,
        base_fees_wei=base_fees_wei,
        base_fee_wei_override=base_fee_override_wei,
        exchange_rate_wad_override=args.exchange_rate_wad,
        ekubo_0d_gas_override=args.ekubo_0d_gas,
        wsteth_two_hop_0d_gas_override=args.wsteth_0d_gas,
        sequential_2tx_gas_override=args.sequential_2tx_gas,
        ekubo_per_crossed_tick_gas=args.ekubo_per_crossed_tick_gas,
        wsteth_per_crossed_tick_gas=args.wsteth_per_crossed_tick_gas,
        bribe_share_bps=args.bribe_share_bps,
        split_grid_steps=args.split_grid_steps,
        min_net_profit_wei=args.min_net_profit_wei,
        min_dual_leg_reth_wei=min_dual_leg_reth_wei,
        bridge=bridge,
        allow_python_fallback=args.allow_python_fallback,
        verify_input_sha256=True,
        verify_python_parity=args.verify_python_parity,
        cl_probe_file_sha256=cl_probe_file_sha,
        wsteth_pools_file_sha256=wsteth_pools_file_sha,
        osaka_whale_drill_file_sha256=osaka_drill_file_sha,
        collateral_snapshot_file_sha256=collateral_snapshot_file_sha,
        capture_mode=capture_mode,
        capture_requests_used=capture_requests_used,
        capture_rpc_url_redacted=capture_rpc_url_redacted,
        collateral_source_override=collateral_source_override,
        perf_counter_ns=perf_counter_ns,
    )

    if not verify_burnable_collateral_regime_report(report):
        raise RuntimeError(
            "internal self-verification failed for burnable collateral regime report"
        )

    md_content: str | None = (
        render_burnable_collateral_regime_markdown(report) if args.output_md is not None else None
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
    except LiveCollateralCaptureFault as exc:
        print(f"capture fault: {exc}", file=sys.stderr)
        return 1
    except (
        FileExistsError,
        FileNotFoundError,
        IsADirectoryError,
        OSError,
        StrictJsonError,
        CollateralAbiDecodeError,
        FastpathCallError,
        FastpathUnavailableError,
        ValueError,
        TypeError,
        RuntimeError,
    ) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    blk = report["block_binding"]
    coll = report["collateral_state"]
    prov = report["provenance"]
    assess = report["immediate_burnable_assessment"]
    phantom = report["phantom_deposit_pool_comparison"]
    tel = report["telemetry"]
    print(
        canonical_json(
            {
                "schema": report["schema"],
                "output_json": str(args.output_json),
                "output_md": None if args.output_md is None else str(args.output_md),
                "block_number": blk["block_number"],
                "block_hash": blk["block_hash"],
                "effective_base_fee_wei": blk["effective_base_fee_wei"],
                "capture_mode": prov["capture_mode"],
                "capture_requests_used": prov["capture_requests_used"],
                "compute_backend": prov["compute_backend"],
                "python_parity_verified": prov["python_parity_verified"],
                "resolved_deposit_pool_address": coll["resolved_deposit_pool_address"],
                "deposit_pool_upgraded_from_legacy": coll["deposit_pool_upgraded_from_legacy"],
                "immediately_burnable_eth_wei": assess["immediately_burnable_eth_wei"],
                "deposit_pool_balance_wei": coll["deposit_pool_balance_wei"],
                "queue_locked_deposit_pool_wei": coll["queue_locked_deposit_pool_wei"],
                "immediate_actionability": assess["immediate_actionability"],
                "live_winner": assess["live_winner"],
                "live_net_profit_wei": assess["live_net_profit_wei"],
                "phantom_liquidity_trap_detected": phantom["phantom_liquidity_trap_detected"],
                "phantom_profit_overstatement_wei": phantom["phantom_profit_overstatement_wei"],
                "legacy_stale_address_phantom_detected": phantom[
                    "legacy_stale_address_phantom_detected"
                ],
                "telemetry": tel,
                "report_sha256": report["report_sha256"],
                "shadow_only": report["shadow_only"],
                "observation_only": report["observation_only"],
                "execution_eligible": report["execution_eligible"],
                "release_permitted": report["release_permitted"],
                "promotion_evaluated": report["promotion_evaluated"],
                "counts_toward_direct_5bps_gate": report["counts_toward_direct_5bps_gate"],
                "rpc_cost_usd_micros": report["rpc_cost_usd_micros"],
            }
        ).decode("utf-8")
    )
    return 0


__all__ = [
    "DEFAULT_LIVE_MAX_REQUESTS",
    "MIN_LIVE_MAX_REQUESTS",
    "NEEDED_LEDGER_CALLS_LIVE",
    "LiveCollateralCaptureFault",
    "MalformedRpcResponse",
    "build_arg_parser",
    "execute_cli",
    "main",
    "write_exclusive_canonical_json",
    "write_exclusive_markdown",
]


if __name__ == "__main__":
    raise SystemExit(main())
