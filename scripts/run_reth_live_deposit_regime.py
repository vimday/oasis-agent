#!/usr/bin/env python3
"""Read-only Live DepositPool Exact-Size Regime & Breakeven Base-Fee Frontier CLI.

Supports TWO mutually exclusive, observation-only modes (``oasis.reth-live-deposit-regime.v1``):

1. **Offline 0-RPC mode**:
   ``--cl-probe-json <path> --wsteth-pools-json <path>`` (+ optional
   ``--osaka-whale-drill-json <path>``) and either ``--el-balance-watch-json <path>`` OR
   ``--live-deposit-pool-eth <decimal>`` (or both, verified equal).
2. **Live same-block USD 0 ``Multicall3`` capture mode**:
   ``--live-capture --ledger-path <sqlite> --evidence-dir <dir>`` (+ optional
   ``--live-block latest|<N>``, default ``latest``, and optional ``--el-balance-watch-json``):
   captures same-block 8-call ``Multicall3`` snapshots (``cl_probe`` + ``wsteth_pools``) via
   :func:`scripts.run_reth_dual_deep_2tx_shadow._capture_live_same_block_snapshots`, plus ONE
   pinned same-block ``Multicall3.aggregate3`` call reading ``RocketDepositPool.getBalance()``
   (9 free RPC calls total, or 8 when ``--el-balance-watch-json`` supplies the DepositPool
   balance) through the original SQLite ``RpcBudget`` ledger with zero retries and plain HTTPS
   only.

Hard safety invariants:
- ZERO private keys, ZERO signing, ZERO raw signed transactions, ZERO broadcasts, NEVER reads
  ``.env``, ZERO paid RPC (``rpc_cost_usd_micros: 0``).
- 100% pure Python ``int`` accounting (ZERO ``float``, ZERO ``assert``, ZERO true-division ``/``).
- Exclusive atomic writes (``O_CREAT | O_EXCL | O_NOFOLLOW`` staging + ``os.link`` publish)
  refusing symlinks, symlink ancestors, input/output aliasing, and pre-existing files.
- Self-verifies every report via :func:`verify_live_deposit_regime_report` before writing.
"""

import argparse
import os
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
from oasis_agent.fastpath.reth_live_deposit_regime import (
    CAPTURE_MODE_LIVE_MULTICALL3,
    CAPTURE_MODE_OFFLINE,
    DEFAULT_BASE_FEES_GWEI_STR,
    DEFAULT_REFERENCE_SURGES_ETH_STR,
    DEPOSIT_POOL_SOURCE_EL_BALANCE_WATCH,
    DEPOSIT_POOL_SOURCE_EXPLICIT,
    DEPOSIT_POOL_SOURCE_LIVE_MULTICALL3,
    MAX_JSON_BYTES,
    StrictJsonError,
    analyze_live_deposit_regime,
    render_live_deposit_regime_markdown,
    strict_json_loads,
    verify_live_deposit_regime_report,
)
from oasis_agent.fastpath.reth_saturn_el_balance_watch import (
    MULTICALL3_ADDRESS,
    RETH_TOKEN_ADDRESS,
    ROCKET_DEPOSIT_POOL_ADDRESS,
    SEL_GET_BALANCE,
    SEL_GET_BLOCK_NUMBER,
    SEL_GET_CHAIN_ID,
    SEL_GET_EXCHANGE_RATE,
    SEL_GET_LAST_BLOCK_HASH,
    ElMulticallDecodeError,
    decode_aggregate3_return,
    encode_aggregate3_calldata,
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
MIN_LIVE_MAX_REQUESTS: Final[int] = 4
MIN_LIVE_MAX_REQUESTS_WITH_DEPOSIT_CALL: Final[int] = 5
MAX_RESPONSE_BYTES: Final[int] = 16 * 1024 * 1024
_EXCLUSIVE_STAGE_ATTEMPTS: Final[int] = 16

HttpPost = reth_public.HttpPost
validate_rpc_url = reth_public.validate_rpc_url


class MalformedRpcResponse(ValueError):
    """Raised when a JSON-RPC response violates strict structural validation."""


class LiveRegimeCaptureFault(RuntimeError):
    """Single-shot fail-closed stop condition during live same-block capture."""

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
        candidate = parent.joinpath(f".tmp-live-deposit-regime-{nonce}{suffix}")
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
# Live same-block RocketDepositPool.getBalance() 1-call Multicall3 probe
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
        raise LiveRegimeCaptureFault(
            "preflight",
            "BudgetRefused",
            f"remaining ledger quota ({remaining}) below required ({needed_calls})",
        )


def _decode_uint256_word(data: bytes, label: str) -> int:
    if len(data) != 32:
        raise ElMulticallDecodeError(f"{label} must return 32 bytes, got {len(data)}")
    return int.from_bytes(data, "big", signed=False)


def _decode_hash32_word(data: bytes, label: str) -> str:
    if len(data) != 32:
        raise ElMulticallDecodeError(f"{label} must return 32 bytes, got {len(data)}")
    return "0x" + data.hex()


def _probe_pinned_deposit_pool_balance(
    *,
    pinned_block_number: int,
    pinned_parent_hash: str,
    pinned_exchange_rate_wad: int,
    rpc_url: str,
    ledger_path: Path,
    policy: BudgetPolicy,
    http_timeout_s: int,
    http_post: HttpPost | None,
    clock: Callable[[], int],
    sleep_ms: Callable[[int], None],
) -> tuple[int, dict[str, Any]]:
    """Capture RocketDepositPool.getBalance() at exact pinned block in 1 free Multicall3 call."""
    subcalls: tuple[tuple[str, bool, bytes], ...] = (
        (MULTICALL3_ADDRESS, False, SEL_GET_CHAIN_ID),
        (MULTICALL3_ADDRESS, False, SEL_GET_BLOCK_NUMBER),
        (MULTICALL3_ADDRESS, False, SEL_GET_LAST_BLOCK_HASH),
        (ROCKET_DEPOSIT_POOL_ADDRESS, False, SEL_GET_BALANCE),
        (RETH_TOKEN_ADDRESS, False, SEL_GET_EXCHANGE_RATE),
    )
    calldata = encode_aggregate3_calldata(subcalls)

    def _run_call(post_fn: HttpPost) -> tuple[int, dict[str, Any]]:
        try:
            while True:
                with RpcBudget(ledger_path, (policy,), require_existing=True) as budget:
                    wait = budget.reserve_now(SOURCE_ALIAS, clock=clock)
                if not wait:
                    break
                sleep_ms(wait)
        except ValueError as exc:
            raise LiveRegimeCaptureFault("deposit_pool", "BudgetRefused", str(exc)) from exc

        body = canonical_json(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "eth_call",
                "params": [{"to": MULTICALL3_ADDRESS, "data": calldata}, hex(pinned_block_number)],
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
            "stage": "deposit_pool_multicall3",
            "method": "eth_call",
            "block_number": pinned_block_number,
            "status_code": status,
            "request_sha256": sha256_hex(body),
            "response_sha256": sha256_hex(raw),
        }
        if transport_err is not None:
            raise LiveRegimeCaptureFault(
                "deposit_pool", "TransportError", type(transport_err).__name__
            )
        if status == 429:
            raise LiveRegimeCaptureFault("deposit_pool", "RateLimited", "HTTP 429")
        if status != 200:
            raise LiveRegimeCaptureFault("deposit_pool", "HttpStatus", f"HTTP {status}")

        try:
            envelope = strict_json_loads(raw)
        except StrictJsonError as exc:
            raise LiveRegimeCaptureFault("deposit_pool", "MalformedResponse", str(exc)) from exc

        if not isinstance(envelope, dict) or envelope.get("jsonrpc") != "2.0":
            raise LiveRegimeCaptureFault(
                "deposit_pool", "MalformedResponse", "not a JSON-RPC 2.0 object"
            )
        if envelope.get("id") != 1:
            raise LiveRegimeCaptureFault(
                "deposit_pool", "MalformedResponse", "JSON-RPC id mismatch"
            )
        if "error" in envelope:
            err = envelope["error"]
            code = err.get("code") if isinstance(err, dict) else None
            raise LiveRegimeCaptureFault("deposit_pool", "JsonRpcError", f"code {code!r}")
        if "result" not in envelope:
            raise LiveRegimeCaptureFault("deposit_pool", "MalformedResponse", "missing result")

        try:
            items = decode_aggregate3_return(envelope["result"], len(subcalls))
            for idx, (ok, _) in enumerate(items):
                if not ok:
                    raise ElMulticallDecodeError(f"subcall[{idx}] returned success=false")
            chain_id = _decode_uint256_word(items[0][1], "getChainId")
            block_num = _decode_uint256_word(items[1][1], "getBlockNumber")
            last_hash = _decode_hash32_word(items[2][1], "getLastBlockHash")
            deposit_pool_wei = _decode_uint256_word(items[3][1], "RocketDepositPool.getBalance")
            exchange_rate_wad = _decode_uint256_word(items[4][1], "RocketTokenRETH.getExchangeRate")
        except ElMulticallDecodeError as exc:
            raise LiveRegimeCaptureFault("deposit_pool", "MulticallDecodeError", str(exc)) from exc

        if chain_id != MAINNET_CHAIN_ID:
            raise LiveRegimeCaptureFault(
                "deposit_pool", "ChainIdMismatch", f"expected {MAINNET_CHAIN_ID}, got {chain_id}"
            )
        if block_num != pinned_block_number:
            raise LiveRegimeCaptureFault(
                "deposit_pool",
                "BlockNumberMismatch",
                f"expected {pinned_block_number}, got {block_num}",
            )
        if last_hash != pinned_parent_hash:
            raise LiveRegimeCaptureFault(
                "deposit_pool",
                "ParentHashReorgDrift",
                f"expected {pinned_parent_hash}, got {last_hash}",
            )
        if exchange_rate_wad != pinned_exchange_rate_wad:
            raise LiveRegimeCaptureFault(
                "deposit_pool",
                "ExchangeRateDrift",
                f"expected {pinned_exchange_rate_wad}, got {exchange_rate_wad}",
            )

        probe_doc_body: dict[str, Any] = {
            "chain_id": MAINNET_CHAIN_ID,
            "block_number": pinned_block_number,
            "parent_hash": pinned_parent_hash,
            "deposit_pool_address": ROCKET_DEPOSIT_POOL_ADDRESS,
            "deposit_pool_balance_wei": str(deposit_pool_wei),
            "exchange_rate_wad": str(exchange_rate_wad),
            "rpc_evidence": evidence_rec,
            "shadow_only": True,
            "observation_only": True,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
            "rpc_cost_usd_micros": 0,
        }
        probe_doc = {
            **probe_doc_body,
            "report_sha256": sha256_hex(canonical_json(probe_doc_body)),
        }
        return deposit_pool_wei, probe_doc

    if http_post is not None:
        return _run_call(http_post)

    with httpx.Client(timeout=http_timeout_s) as client:
        bounded = reth_public.bounded_post(client, MAX_RESPONSE_BYTES, MalformedRpcResponse)
        return _run_call(bounded)


def _capture_live_snapshots_and_deposit_pool(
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
    capture_deposit_pool: bool,
    http_post: HttpPost | None,
    clock: Callable[[], int] | None,
    sleep_ms: Callable[[int], None] | None,
    perf_counter_ns: Callable[[], int],
) -> tuple[Mapping[str, Any], str, Mapping[str, Any], str, int | None, int, str]:
    """Capture same-block cl_probe + wsteth_pools (+ optional live DepositPool.getBalance())."""
    validate_rpc_url(rpc_url)
    redacted_url = redact_rpc_url(rpc_url)
    parse_block_tag(live_block)

    min_req = (
        MIN_LIVE_MAX_REQUESTS_WITH_DEPOSIT_CALL if capture_deposit_pool else MIN_LIVE_MAX_REQUESTS
    )
    if not (min_req <= max_requests <= MAX_MAX_REQUESTS):
        raise ValueError(
            f"--max-requests must be in {min_req}..{MAX_MAX_REQUESTS}, got {max_requests}"
        )
    if not (0 <= min_interval_ms <= MAX_MIN_INTERVAL_MS):
        raise ValueError(f"--min-interval-ms must be in 0..{MAX_MIN_INTERVAL_MS}")
    if not (MIN_HTTP_TIMEOUT_S <= http_timeout_s <= MAX_HTTP_TIMEOUT_S):
        raise ValueError(f"--http-timeout-s must be in {MIN_HTTP_TIMEOUT_S}..{MAX_HTTP_TIMEOUT_S}")

    deposit_probe_out = evidence_dir.joinpath("deposit_pool_probe.json")
    if capture_deposit_pool:
        _preflight_exclusive_output(deposit_probe_out, "evidence deposit_pool_probe.json")

    policy = BudgetPolicy(
        source=SOURCE_ALIAS,
        max_requests=max_requests,
        min_interval_ms=min_interval_ms,
    )
    needed_ledger_calls = 5 if capture_deposit_pool else 4
    _prepare_ledger_and_check_headroom(
        ledger_path=ledger_path,
        policy=policy,
        needed_calls=needed_ledger_calls,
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
        raise LiveRegimeCaptureFault("same_block_snapshots", "CaptureFault", str(exc)) from exc

    if not capture_deposit_pool:
        return (
            cl_probe_doc,
            cl_file_sha,
            wsteth_pools_doc,
            ws_file_sha,
            None,
            total_requests,
            redacted_from_shadow or redacted_url,
        )

    pinned_block_number = int(cl_probe_doc["block"]["block_number"])
    ws_prov = wsteth_pools_doc.get("provenance")
    if not isinstance(ws_prov, Mapping) or type(ws_prov.get("parent_hash")) is not str:
        raise LiveRegimeCaptureFault(
            "deposit_pool", "MissingParentHash", "wsteth_pools provenance missing parent_hash"
        )
    pinned_parent_hash = str(ws_prov["parent_hash"])
    pinned_exchange_rate_wad = int(cl_probe_doc["exchange_rate_wad"], 10)

    live_dep_wei, dep_probe_doc = _probe_pinned_deposit_pool_balance(
        pinned_block_number=pinned_block_number,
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
    write_exclusive_canonical_json(deposit_probe_out, dep_probe_doc)
    return (
        cl_probe_doc,
        cl_file_sha,
        wsteth_pools_doc,
        ws_file_sha,
        live_dep_wei,
        total_requests + 1,
        redacted_from_shadow or redacted_url,
    )


# ---------------------------------------------------------------------------
# Argument parser, validation, and CLI execution
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only Live DepositPool Exact-Size Regime & Breakeven Base-Fee Frontier "
            "Analyzer (oasis.reth-live-deposit-regime.v1)."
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
        "--live-deposit-pool-eth",
        type=str,
        default=None,
        help=(
            "Offline mode: non-negative decimal ETH RocketDepositPool balance parsed strictly "
            "to wei (e.g. '16.336320333442741935' or '0')."
        ),
    )
    # Shared optional linkage inputs
    parser.add_argument(
        "--el-balance-watch-json",
        type=Path,
        default=None,
        help=(
            "Optional path to sealed oasis.reth-saturn-el-balance-watch.v1 JSON supplying "
            "live RocketDepositPool balance."
        ),
    )
    parser.add_argument(
        "--osaka-whale-drill-json",
        type=Path,
        default=None,
        help="Optional path to sealed oasis.reth-whale-exit-osaka-drill.v1 for gas calibration.",
    )
    # Mode 2: Live USD 0 same-block Multicall3 capture inputs
    parser.add_argument(
        "--live-capture",
        action="store_true",
        default=False,
        help=(
            "Live mode (USD 0): capture same-block 8-call Multicall3 snapshots + pinned "
            "RocketDepositPool.getBalance() via original SQLite RpcBudget ledger."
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
        "--reference-surges-eth",
        type=str,
        default=DEFAULT_REFERENCE_SURGES_ETH_STR,
        help=(
            "Comma-separated positive decimal ETH reference deposit sweep "
            f"(default: {DEFAULT_REFERENCE_SURGES_ETH_STR})."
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


def _validate_mode_and_paths(args: argparse.Namespace) -> bool:
    is_live = bool(args.live_capture)
    has_offline_pools = args.cl_probe_json is not None or args.wsteth_pools_json is not None
    if is_live and has_offline_pools:
        raise ValueError(
            "choose either offline mode (--cl-probe-json + --wsteth-pools-json) "
            "or live mode (--live-capture + --ledger-path + --evidence-dir), not both"
        )
    if is_live:
        if args.ledger_path is None or args.evidence_dir is None:
            raise ValueError("live mode requires --live-capture, --ledger-path, and --evidence-dir")
        if args.live_deposit_pool_eth is not None:
            raise ValueError(
                "--live-deposit-pool-eth cannot be combined with --live-capture; "
                "live capture reads RocketDepositPool.getBalance() on-chain or uses "
                "--el-balance-watch-json"
            )
    else:
        if args.cl_probe_json is None or args.wsteth_pools_json is None:
            raise ValueError("offline mode requires both --cl-probe-json and --wsteth-pools-json")
        if args.el_balance_watch_json is None and args.live_deposit_pool_eth is None:
            raise ValueError(
                "offline mode requires --el-balance-watch-json or --live-deposit-pool-eth"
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
            args.osaka_whale_drill_json,
            args.el_balance_watch_json,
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

    ref_surges_wei = parse_surge_deposits_eth(args.reference_surges_eth)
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

    el_watch_doc: Mapping[str, Any] | None = None
    el_watch_file_sha: str | None = None
    if args.el_balance_watch_json is not None:
        el_watch_doc, el_watch_file_sha = _load_strict_input_json(
            args.el_balance_watch_json, "--el-balance-watch-json"
        )

    live_dep_wei: int | None = None
    if is_live:
        live_block_tag = "latest" if args.live_block is None else str(args.live_block)
        capture_deposit_pool = el_watch_doc is None
        (
            cl_probe_doc,
            cl_probe_file_sha,
            wsteth_pools_doc,
            wsteth_pools_file_sha,
            captured_dep_wei,
            capture_requests_used,
            capture_rpc_url_redacted,
        ) = _capture_live_snapshots_and_deposit_pool(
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
            capture_deposit_pool=capture_deposit_pool,
            http_post=http_post,
            clock=clock,
            sleep_ms=sleep_ms,
            perf_counter_ns=perf_counter_ns,
        )
        capture_mode = CAPTURE_MODE_LIVE_MULTICALL3
        if capture_deposit_pool:
            live_dep_wei = captured_dep_wei
            deposit_pool_source_override: str | None = DEPOSIT_POOL_SOURCE_LIVE_MULTICALL3
        else:
            deposit_pool_source_override = DEPOSIT_POOL_SOURCE_EL_BALANCE_WATCH
    else:
        cl_probe_doc, cl_probe_file_sha = _load_strict_input_json(
            args.cl_probe_json, "--cl-probe-json"
        )
        wsteth_pools_doc, wsteth_pools_file_sha = _load_strict_input_json(
            args.wsteth_pools_json, "--wsteth-pools-json"
        )
        if args.live_deposit_pool_eth is not None:
            live_dep_wei = parse_decimal_scaled_int(
                args.live_deposit_pool_eth, decimals=18, name="--live-deposit-pool-eth"
            )
        capture_mode = CAPTURE_MODE_OFFLINE
        capture_requests_used = 0
        capture_rpc_url_redacted = None
        deposit_pool_source_override = (
            DEPOSIT_POOL_SOURCE_EL_BALANCE_WATCH
            if el_watch_doc is not None
            else DEPOSIT_POOL_SOURCE_EXPLICIT
        )

    report = analyze_live_deposit_regime(
        cl_probe_doc,
        wsteth_pools_doc,
        live_deposit_pool_wei=live_dep_wei,
        osaka_whale_drill=osaka_drill_doc,
        el_balance_watch=el_watch_doc,
        reference_surges_eth_wei=ref_surges_wei,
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
        el_balance_watch_file_sha256=el_watch_file_sha,
        capture_mode=capture_mode,
        capture_requests_used=capture_requests_used,
        capture_rpc_url_redacted=capture_rpc_url_redacted,
        deposit_pool_source_override=deposit_pool_source_override,
        perf_counter_ns=perf_counter_ns,
    )

    if not verify_live_deposit_regime_report(report):
        raise RuntimeError("internal self-verification failed for live deposit regime report")

    md_content: str | None = (
        render_live_deposit_regime_markdown(report) if args.output_md is not None else None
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
    except LiveRegimeCaptureFault as exc:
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
    assess = report["live_deposit_pool_assessment"]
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
                "live_deposit_pool_wei": assess["live_deposit_pool_wei"],
                "live_actionability": assess["live_actionability"],
                "live_winner": assess["live_winner"],
                "live_net_profit_wei": assess["live_net_profit_wei"],
                "breakeven_base_fee_wei": assess["breakeven_base_fee_wei"],
                "dual_vs_single_crossover_base_fee_wei": assess[
                    "dual_vs_single_crossover_base_fee_wei"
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
    "MIN_LIVE_MAX_REQUESTS_WITH_DEPOSIT_CALL",
    "LiveRegimeCaptureFault",
    "MalformedRpcResponse",
    "build_arg_parser",
    "execute_cli",
    "main",
    "write_exclusive_canonical_json",
    "write_exclusive_markdown",
]


if __name__ == "__main__":
    raise SystemExit(main())
