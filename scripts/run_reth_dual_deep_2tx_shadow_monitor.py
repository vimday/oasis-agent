#!/usr/bin/env python3
"""Multi-block live 2-tx shadow rolling-window drift monitor & Osaka parity CLI.

Supports composable, strictly read-only, USD 0 modes:

1. **Offline retained-bundle composition (`0 RPC`)**:
   ``--existing-shadow-bundle-json <bundle.json>`` (repeatable) plus optional
   ``--existing-osaka-drill-json <drill.json>`` (repeatable) for offline-vs-EVM parity.
2. **Live historical/recent offset sampling (`1 + 8 * K` free RPC calls)**:
   ``--live-sample-offsets 40,20,2`` queries ``eth_blockNumber`` once (strict HTTPS, zero retries,
   reserved on ``--ledger-path``) and runs same-block 8-call free ``Multicall3`` capture +
   ``build_dual_deep_2tx_shadow_bundle`` at each ``latest - offset`` block.
3. **Live sequential head polling (`<= max_polls + 8 * N` free RPC calls)**:
   ``--live-poll-blocks N --poll-interval-s S [--max-polls P]`` polls ``eth_blockNumber`` with
   strict ``max_polls`` bound and zero retries on error/429 until ``N`` distinct new live blocks
   are captured and sealed.
4. **Optional live head-block Osaka Anvil parity verification (`--live-osaka-verify-latest`)**:
   When enabled alongside live capture, runs an unmodified-bytecode Osaka Anvil ``2-tx`` drill on
   the highest live-captured block number for the exact monitored ``--surge-eth``, verifies all
   invariants and ``fork_block_hash`` fail-closed, writes ``live_osaka_drill_blk<block>.json``
   and ``live_osaka_drill_blk<block>.md`` exclusively into ``--evidence-dir``, and feeds the drill
   into ``aggregate_dual_deep_2tx_shadow_bundles`` without altering the sealed monitor schema.

Modes compose freely (e.g. retained Wave 53 bundles + live window offsets + retained Osaka drills).

Hard safety invariants:
- ZERO private keys, ZERO signing, ZERO raw signed transactions, ZERO broadcasts, NEVER reads
  wallet configs or credential files.
- 100% pure Python ``int`` accounting (ZERO ``float``, ZERO ``assert``).
- Original SQLite ``RpcBudget`` ledger (``--ledger-path``): worst-case quota preflight checked
  before the first RPC; every request reserved BEFORE I/O and never refunded.
- Zero retries on HTTP 429, non-200, transport error, JSON-RPC error, or block-hash drift.
- Symlink-safe exclusive atomic writes (``O_CREAT | O_EXCL`` staging + atomic ``os.link``).
- Self-verifies the sealed ``oasis.reth-dual-deep-2tx-shadow-monitor.v1`` report before writing.
"""

import argparse
import inspect
import os
import re
import secrets
import shutil
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final, Literal, Protocol

import httpx
from web3.exceptions import ContractLogicError, Web3Exception

# Keep the direct script entry point usable outside the repository working directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.fastpath.bridge import FastpathCallError, FastpathUnavailableError
from oasis_agent.fastpath.reth_dual_deep_shadow import (
    CAPTURE_MODE_LIVE_MULTICALL3,
    DEFAULT_DEADLINE_OFFSET_S,
    DEFAULT_SHADOW_EXECUTOR_ADDRESS,
    DEFAULT_SLIPPAGE_BPS,
    MAX_DEADLINE_OFFSET_S,
    MAX_SLIPPAGE_BPS,
    MIN_DEADLINE_OFFSET_S,
    MIN_SLIPPAGE_BPS,
    build_dual_deep_2tx_shadow_bundle,
    verify_dual_deep_2tx_shadow_bundle_report,
)
from oasis_agent.fastpath.reth_dual_deep_shadow_monitor import (
    DEFAULT_MAX_ANVIL_PARITY_DRIFT_BPS,
    DEFAULT_PARITY_SCOPE,
    MAX_ALLOWED_PARITY_DRIFT_BPS,
    MAX_SAMPLES,
    PARITY_SCOPE_DUAL_2TX,
    PARITY_SCOPE_SELECTED_ROUTE,
    VALID_PARITY_SCOPES,
    StrictJsonError,
    aggregate_dual_deep_2tx_shadow_bundles,
    render_dual_deep_2tx_shadow_monitor_markdown,
    strict_json_loads,
    verify_dual_deep_2tx_shadow_monitor_report,
    verify_osaka_drill_for_parity_scope,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    DEFAULT_BRIBE_SHARE_BPS,
    DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
    DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    DEFAULT_MIN_NET_PROFIT_WEI,
    DEFAULT_SPLIT_GRID_STEPS,
    DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
    EXTERNAL_SINGLE_TX_INCUMBENT,
    MAX_MIN_DUAL_LEG_RETH_WEI,
    MAX_PER_CROSSED_TICK_GAS,
    MAX_SPLIT_GRID_STEPS,
    MIN_SPLIT_GRID_STEPS,
    RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
    RustDualDeep2TxBridge,
    parse_decimal_scaled_int,
    parse_osaka_whale_drill,
)
from oasis_agent.fastpath.reth_whale_exit_split import parse_decimal_sweep
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from oasis_agent.rpc.reth_public import HttpPost, bounded_post, validate_rpc_url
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
    redact_rpc_url,
)
from scripts.run_reth_dual_deep_2tx_osaka_drill import (
    MAX_SURGE_DEPOSIT_ETH_WEI,
    render_dual_deep_2tx_osaka_drill_markdown,
    run_dual_deep_2tx_osaka_drill,
    verify_dual_deep_2tx_osaka_drill_report,
)
from scripts.run_reth_dual_deep_2tx_shadow import (
    LiveCaptureFault,
    _capture_live_same_block_snapshots,
)
from scripts.run_reth_whale_exit_osaka_drill import (
    DEFAULT_BASE_FEES_GWEI_STR,
    DEFAULT_DOCKER_IMAGE,
    DEFAULT_HARDFORK,
)

DEFAULT_SURGE_ETH_STR: Final[str] = "72"
DEFAULT_MONITOR_MAX_REQUESTS: Final[int] = 64
MIN_MONITOR_MAX_REQUESTS: Final[int] = 9
DEFAULT_POLL_INTERVAL_S: Final[int] = 12
MAX_POLL_INTERVAL_S: Final[int] = 300
MAX_POLLS_CAP: Final[int] = 128

LIVE_OSAKA_ANVIL_MODES: Final[tuple[str, ...]] = ("auto", "docker", "host")
PARITY_SCOPE_CHOICES: Final[tuple[str, ...]] = (
    PARITY_SCOPE_DUAL_2TX,
    PARITY_SCOPE_SELECTED_ROUTE,
)
DEFAULT_LIVE_OSAKA_ANVIL_MODE: Final[str] = "auto"
DEFAULT_LIVE_OSAKA_DOCKER_IMAGE: Final[str] = DEFAULT_DOCKER_IMAGE
DEFAULT_LIVE_OSAKA_BASE_FEES_GWEI: Final[str] = DEFAULT_BASE_FEES_GWEI_STR
DEFAULT_LIVE_OSAKA_TIMEOUT_S: Final[int] = 300
MIN_LIVE_OSAKA_TIMEOUT_S: Final[int] = 1
MAX_LIVE_OSAKA_TIMEOUT_S: Final[int] = 600
_WEI_PER_ETH: Final[int] = 10**18

CL_PROBE_CALLS_PER_BLOCK: Final[int] = 4
WSTETH_POOLS_CALLS_PER_BLOCK: Final[int] = 4
TOTAL_CALLS_PER_BLOCK: Final[int] = CL_PROBE_CALLS_PER_BLOCK + WSTETH_POOLS_CALLS_PER_BLOCK

MAX_RPC_RESPONSE_BYTES: Final[int] = 1 * 1024 * 1024
_HEX_QTY_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{1,64}$")
_MAX_PACE_SPINS: Final[int] = 64


class LiveMonitorFault(RuntimeError):
    """Fail-closed stop condition during live RPC head polling, budget check, or capture."""


class _HeadRpcSizeError(ValueError):
    """Raised when an ``eth_blockNumber`` reply exceeds the bounded byte limit."""


class _LegacyLiveOsakaDrillRunner(Protocol):
    """Legacy 9-argument injectable runner signature for Osaka Anvil 2-tx drills."""

    def __call__(
        self,
        *,
        fork_block_number: int,
        rpc_url: str,
        surges_eth_wei: tuple[int, ...],
        anvil_mode: str,
        docker_image: str,
        base_fees_gwei: str,
        timeout_s: int,
        output_json: Path,
        output_md: Path,
    ) -> Mapping[str, Any]: ...


class _ParityLiveOsakaDrillRunner(Protocol):
    """Extended injectable runner receiving shadow-bundle parity & tick-gas configuration."""

    def __call__(
        self,
        *,
        fork_block_number: int,
        rpc_url: str,
        surges_eth_wei: tuple[int, ...],
        anvil_mode: str,
        docker_image: str,
        base_fees_gwei: str,
        timeout_s: int,
        output_json: Path,
        output_md: Path,
        min_dual_leg_reth_wei: int = ...,
        split_grid_steps: int = ...,
        bribe_share_bps: int = ...,
        slippage_bps: int = ...,
        ekubo_per_crossed_tick_gas: int = ...,
        wsteth_per_crossed_tick_gas: int = ...,
    ) -> Mapping[str, Any]: ...


LiveOsakaDrillRunner = (
    _LegacyLiveOsakaDrillRunner | _ParityLiveOsakaDrillRunner | Callable[..., Mapping[str, Any]]
)


def _invoke_custom_live_osaka_drill_runner(
    runner: LiveOsakaDrillRunner,
    *,
    base_kwargs: Mapping[str, Any],
    optional_kwargs: Mapping[str, Any],
) -> Mapping[str, Any]:
    """Invoke a custom ``LiveOsakaDrillRunner`` forwarding every parity kwarg it accepts."""
    sig = inspect.signature(runner)
    params = sig.parameters
    accepts_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    call_kwargs: dict[str, Any] = dict(base_kwargs)
    if accepts_var_kw:
        call_kwargs.update(optional_kwargs)
    else:
        for key, value in optional_kwargs.items():
            param = params.get(key)
            if param is not None and param.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            ):
                call_kwargs[key] = value
    return runner(**call_kwargs)


def _format_wei_as_decimal_eth(wei: int) -> str:
    """Format a strictly positive wei integer as an exact canonical decimal ETH string."""
    if type(wei) is not int or wei <= 0:
        raise ValueError(f"wei must be a positive strict int, got {wei!r}")
    whole, frac = divmod(wei, _WEI_PER_ETH)
    if frac == 0:
        return str(whole)
    frac_str = f"{frac:018d}".rstrip("0")
    return f"{whole}.{frac_str}"


def resolve_live_osaka_anvil_backend(
    mode: str,
    *,
    which_fn: Callable[[str], str | None] | None = None,
) -> Literal["local", "docker"]:
    """Resolve ``auto|docker|host`` into ``run_dual_deep_2tx_osaka_drill``'s ``local|docker``."""
    if mode not in LIVE_OSAKA_ANVIL_MODES:
        raise ValueError(
            f"--live-osaka-anvil-mode must be one of {LIVE_OSAKA_ANVIL_MODES}, got {mode!r}"
        )
    resolver = shutil.which if which_fn is None else which_fn
    has_anvil = resolver("anvil") is not None
    has_docker = resolver("docker") is not None
    if mode == "host":
        if not has_anvil:
            raise RuntimeError("requested --live-osaka-anvil-mode host, but `anvil` is not on PATH")
        return "local"
    if mode == "docker":
        if not has_docker:
            raise RuntimeError(
                "requested --live-osaka-anvil-mode docker, but `docker` is not on PATH"
            )
        return "docker"
    if has_anvil:
        return "local"
    if has_docker:
        return "docker"
    raise RuntimeError(
        "requested --live-osaka-anvil-mode auto, but neither `anvil` nor `docker` is on PATH"
    )


def _default_live_osaka_drill_runner(
    *,
    fork_block_number: int,
    rpc_url: str,
    surges_eth_wei: tuple[int, ...],
    anvil_mode: str,
    docker_image: str,
    base_fees_gwei: str,
    timeout_s: int,
    output_json: Path,
    output_md: Path,
    min_dual_leg_reth_wei: int = DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    split_grid_steps: int = DEFAULT_SPLIT_GRID_STEPS,
    bribe_share_bps: int = DEFAULT_BRIBE_SHARE_BPS,
    slippage_bps: int = DEFAULT_SLIPPAGE_BPS,
    ekubo_per_crossed_tick_gas: int = DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
    wsteth_per_crossed_tick_gas: int = DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
) -> Mapping[str, Any]:
    """Execute unmodified-bytecode Osaka Anvil 2-tx drill via ``run_dual_deep_2tx_osaka_drill``."""
    if not surges_eth_wei:
        raise ValueError("surges_eth_wei must be non-empty")
    surge_deposits_eth = ",".join(_format_wei_as_decimal_eth(wei) for wei in surges_eth_wei)
    anvil_backend = resolve_live_osaka_anvil_backend(anvil_mode)
    try:
        return run_dual_deep_2tx_osaka_drill(
            out_path=output_json,
            markdown_out_path=output_md,
            anvil_backend=anvil_backend,
            hardfork=DEFAULT_HARDFORK,
            docker_image=docker_image,
            fork_url=rpc_url,
            fork_block=fork_block_number,
            surge_deposits_eth=surge_deposits_eth,
            base_fees_gwei=base_fees_gwei,
            startup_timeout_s=timeout_s,
            min_dual_leg_reth_wei=min_dual_leg_reth_wei,
            sizing_grid_steps=split_grid_steps,
            bribe_share_bps=bribe_share_bps,
            slippage_bps=slippage_bps,
            ekubo_per_crossed_tick_gas=ekubo_per_crossed_tick_gas,
            wsteth_per_crossed_tick_gas=wsteth_per_crossed_tick_gas,
        )
    except (ContractLogicError, Web3Exception) as exc:
        raise RuntimeError(
            f"live Osaka drill web3 failure at block {fork_block_number}: {exc}"
        ) from exc


# ---------------------------------------------------------------------------
# Pure-integer CLI parsers, symlink-safe exclusive I/O & strict JSON loading
# ---------------------------------------------------------------------------


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


def _sleep_ms_int(wait_ms: int) -> None:
    if wait_ms <= 0:
        return
    time.sleep((wait_ms + 999) // 1_000)


def _sleep_s_int(seconds: int) -> None:
    if seconds <= 0:
        return
    time.sleep(seconds)


def _noop_sleep_ms(_: int) -> None:
    return None


def _noop_sleep_s(_: int) -> None:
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


def parse_csv_nonneg_int_list(raw: str, *, name: str) -> tuple[int, ...]:
    """Parse a non-empty comma-separated list of unique non-negative base-10 integers."""
    if type(raw) is not str or not raw.strip():
        raise ValueError(f"{name} must be a non-empty comma-separated integer list")
    parsed: list[int] = []
    seen: set[int] = set()
    for part in raw.split(","):
        token = part.strip()
        if not token or not token.isascii() or not token.isdigit():
            raise ValueError(f"{name} contains invalid non-negative integer token: {token!r}")
        val = int(token, 10)
        if val in seen:
            raise ValueError(f"{name} contains duplicate integer value: {val}")
        seen.add(val)
        parsed.append(val)
    return tuple(parsed)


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


def _preflight_directory(dir_path: Path, label: str) -> None:
    _reject_symlink_ancestors(dir_path, label)
    if dir_path.is_symlink():
        raise ValueError(f"refusing symlink directory ({label}): {dir_path}")
    if dir_path.exists() and not dir_path.is_dir():
        raise ValueError(f"{label} exists and is not a directory: {dir_path}")


def _write_exclusive_bytes(out_path: Path, encoded: bytes, *, label: str, suffix: str) -> None:
    """Atomically write bytes via O_CREAT|O_EXCL staging + fsync + atomic os.link."""
    parent = _preflight_exclusive_output(out_path, label)
    if not parent.exists():
        parent.mkdir(parents=True, exist_ok=True)
    _reject_symlink_ancestors(parent, f"{label} parent")
    if not parent.is_dir():
        raise ValueError(f"{label} parent is not a directory: {parent}")

    stage_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    tmp_path = parent.joinpath(f".tmp-shadow-monitor-{secrets.token_hex(8)}{suffix}")
    fd = os.open(tmp_path, stage_flags, 0o644)
    try:
        try:
            view = memoryview(encoded)
            written = 0
            while written < len(encoded):
                written += os.write(fd, view[written:])
            os.fchmod(fd, 0o644)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.link(tmp_path, out_path)
    finally:
        if tmp_path.exists() or tmp_path.is_symlink():
            tmp_path.unlink()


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
    if path.is_symlink():
        raise ValueError(f"refusing symlink input ({label}): {path}")
    if not path.is_file():
        raise FileNotFoundError(f"input file does not exist or is not regular ({label}): {path}")
    raw = path.read_bytes()
    doc = strict_json_loads(raw)
    if not isinstance(doc, Mapping):
        raise ValueError(f"{label} root must be a JSON object: {path}")
    return doc, sha256_hex(raw)


# ---------------------------------------------------------------------------
# Original-ledger RpcBudget preflight, reservation & single-shot head query
# ---------------------------------------------------------------------------


def _prepare_ledger(*, ledger_path: Path, policy: BudgetPolicy) -> int:
    """Prepare or validate original SQLite RpcBudget ledger; return remaining quota."""
    _reject_symlink_ancestors(ledger_path, "--ledger-path")
    if ledger_path.is_symlink():
        raise ValueError(f"refusing symlink ledger: {ledger_path}")
    if ledger_path.exists():
        if not ledger_path.is_file():
            raise ValueError(f"ledger path is not a regular file: {ledger_path}")
        with RpcBudget(ledger_path, (policy,), require_existing=True) as budget:
            used = budget.counts()[SOURCE_ALIAS]
    else:
        parent = ledger_path.parent
        if not parent.exists():
            parent.mkdir(parents=True, exist_ok=True)
        _reject_symlink_ancestors(parent, "ledger parent")
        with RpcBudget(ledger_path, (policy,)) as budget:
            used = budget.counts()[SOURCE_ALIAS]
    return policy.max_requests - used


def _remaining_on_ledger(*, ledger_path: Path, policy: BudgetPolicy) -> int:
    with RpcBudget(ledger_path, (policy,), read_only=True) as budget:
        return policy.max_requests - budget.counts()[SOURCE_ALIAS]


def _reserve_slots_on_ledger(
    *,
    ledger_path: Path,
    policy: BudgetPolicy,
    count: int,
    clock: Callable[[], int],
    sleep_ms: Callable[[int], None],
) -> None:
    """Reserve ``count`` requests BEFORE I/O on the original SQLite ledger (never refunded)."""
    for _ in range(count):
        spins = 0
        while True:
            try:
                with RpcBudget(ledger_path, (policy,), require_existing=True) as budget:
                    wait = budget.reserve_now(SOURCE_ALIAS, clock=clock)
            except ValueError as exc:
                raise LiveMonitorFault(f"budget refused: {exc}") from exc
            if not wait:
                break
            spins += 1
            if spins > _MAX_PACE_SPINS:
                raise LiveMonitorFault("budget pacing clock failed to advance")
            sleep_ms(wait)


def fetch_latest_block_number_budgeted(
    *,
    rpc_url: str,
    ledger_path: Path,
    policy: BudgetPolicy,
    timeout_s: int = DEFAULT_HTTP_TIMEOUT_S,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep_ms: Callable[[int], None] = _sleep_ms_int,
) -> int:
    """Reserve 1 slot BEFORE I/O on ``ledger_path`` and run single-shot ``eth_blockNumber``."""
    safe_url = validate_rpc_url(rpc_url)
    redacted = redact_rpc_url(safe_url)
    if type(timeout_s) is not int or not (MIN_HTTP_TIMEOUT_S <= timeout_s <= MAX_HTTP_TIMEOUT_S):
        raise ValueError(
            f"http_timeout_s must be an integer in {MIN_HTTP_TIMEOUT_S}..{MAX_HTTP_TIMEOUT_S}"
        )

    _reserve_slots_on_ledger(
        ledger_path=ledger_path,
        policy=policy,
        count=1,
        clock=clock,
        sleep_ms=sleep_ms,
    )

    req_body = canonical_json(
        {"id": 1, "jsonrpc": "2.0", "method": "eth_blockNumber", "params": []}
    )
    if http_post is not None:
        try:
            status_code, raw_resp = http_post(safe_url, req_body)
        except LiveMonitorFault:
            raise
        except (httpx.HTTPError, OSError, ValueError, RuntimeError) as exc:
            raise LiveMonitorFault(
                f"eth_blockNumber transport failed for {redacted}: {type(exc).__name__}"
            ) from exc
    else:
        transport = httpx.HTTPTransport(retries=0)
        with httpx.Client(
            timeout=httpx.Timeout(timeout_s),
            transport=transport,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            post_fn = bounded_post(client, MAX_RPC_RESPONSE_BYTES, _HeadRpcSizeError)
            try:
                status_code, raw_resp = post_fn(safe_url, req_body)
            except _HeadRpcSizeError as exc:
                raise LiveMonitorFault(f"eth_blockNumber size cap exceeded: {exc}") from exc
            except httpx.HTTPError as exc:
                raise LiveMonitorFault(
                    f"eth_blockNumber request failed for {redacted}: {type(exc).__name__}"
                ) from exc

    if status_code == 429:
        raise LiveMonitorFault(
            f"eth_blockNumber rate-limited (HTTP 429) from {redacted}; stopping without retry"
        )
    if status_code != 200:
        raise LiveMonitorFault(f"eth_blockNumber returned HTTP {status_code} from {redacted}")
    if len(raw_resp) > MAX_RPC_RESPONSE_BYTES:
        raise LiveMonitorFault(f"eth_blockNumber response exceeds byte cap from {redacted}")

    try:
        parsed = strict_json_loads(raw_resp)
    except StrictJsonError as exc:
        raise LiveMonitorFault(
            f"eth_blockNumber returned invalid JSON from {redacted}: {exc}"
        ) from exc

    if not isinstance(parsed, Mapping):
        raise LiveMonitorFault(f"eth_blockNumber response must be a JSON object from {redacted}")
    if parsed.get("jsonrpc") != "2.0" or parsed.get("id") != 1:
        raise LiveMonitorFault(f"eth_blockNumber jsonrpc/id mismatch from {redacted}")
    if "error" in parsed:
        raise LiveMonitorFault(f"eth_blockNumber returned JSON-RPC error from {redacted}")

    result = parsed.get("result")
    if type(result) is not str or _HEX_QTY_RE.fullmatch(result) is None:
        raise LiveMonitorFault(f"eth_blockNumber result must be hex quantity from {redacted}")
    block_num = int(result, 16)
    if block_num < 1:
        raise LiveMonitorFault(
            f"eth_blockNumber returned non-positive block {block_num} from {redacted}"
        )
    return block_num


# ---------------------------------------------------------------------------
# CLI argument parser & composable execution orchestrator
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Multi-block live 2-tx dual-deep rETH shadow rolling-window drift monitor & "
            "sampled Osaka Anvil EVM parity verifier (oasis.reth-dual-deep-2tx-shadow-monitor.v1)."
        ),
        allow_abbrev=False,
    )
    # Composable input sources
    parser.add_argument(
        "--existing-shadow-bundle-json",
        type=Path,
        action="append",
        default=[],
        help=(
            "Path to a retained sealed oasis.reth-dual-deep-2tx-shadow-bundle.v1 JSON "
            "(repeatable; 0 RPC)."
        ),
    )
    parser.add_argument(
        "--live-sample-offsets",
        type=str,
        default=None,
        help=(
            "Optional comma-separated non-negative block offsets behind head (e.g. '40,20,2'); "
            "queries eth_blockNumber once and captures 8-call free Multicall3 per offset."
        ),
    )
    parser.add_argument(
        "--live-poll-blocks",
        type=_pos_int_arg,
        default=None,
        help=(
            "Optional number of distinct sequential live blocks to capture by polling "
            "eth_blockNumber with strict --max-polls bound and zero retries."
        ),
    )
    parser.add_argument(
        "--poll-interval-s",
        type=_nonneg_int_arg,
        default=DEFAULT_POLL_INTERVAL_S,
        help=(
            f"Integer sleep seconds between sequential head polls when --live-poll-blocks is set "
            f"(0..{MAX_POLL_INTERVAL_S}, default: {DEFAULT_POLL_INTERVAL_S})."
        ),
    )
    parser.add_argument(
        "--max-polls",
        type=_pos_int_arg,
        default=None,
        help=(
            "Optional strict ceiling on eth_blockNumber polls for --live-poll-blocks "
            f"(default: min({MAX_POLLS_CAP}, max(4*N, N+4)), max: {MAX_POLLS_CAP})."
        ),
    )
    parser.add_argument(
        "--existing-osaka-drill-json",
        type=Path,
        action="append",
        default=[],
        help=(
            "Optional retained sealed oasis.reth-dual-deep-2tx-osaka-drill.v1 JSON for "
            "sampled offline-vs-EVM parity cross-checking (repeatable; 0 RPC)."
        ),
    )
    parser.add_argument(
        "--osaka-whale-drill-json",
        type=Path,
        default=None,
        help=(
            "Sealed oasis.reth-whale-exit-osaka-drill.v1 JSON supplying calibrated Osaka gas "
            "constants (required when live capture is enabled)."
        ),
    )
    # Automated live head-block unmodified-bytecode Osaka Anvil parity verification
    parser.add_argument(
        "--live-osaka-verify-latest",
        action="store_true",
        default=False,
        help=(
            "Live mode only: automatically run an unmodified-bytecode Osaka Anvil 2-tx drill on "
            "the highest live-captured block number matching --surge-eth and cross-check parity."
        ),
    )
    parser.add_argument(
        "--live-osaka-anvil-mode",
        choices=LIVE_OSAKA_ANVIL_MODES,
        default=DEFAULT_LIVE_OSAKA_ANVIL_MODE,
        help=(
            "Osaka Anvil execution backend for --live-osaka-verify-latest "
            f"(default: {DEFAULT_LIVE_OSAKA_ANVIL_MODE})."
        ),
    )
    parser.add_argument(
        "--live-osaka-docker-image",
        type=str,
        default=DEFAULT_LIVE_OSAKA_DOCKER_IMAGE,
        help=(
            "Pinned Foundry/Osaka Docker image for --live-osaka-verify-latest "
            f"(default: {DEFAULT_LIVE_OSAKA_DOCKER_IMAGE})."
        ),
    )
    parser.add_argument(
        "--live-osaka-base-fees-gwei",
        type=str,
        default=DEFAULT_LIVE_OSAKA_BASE_FEES_GWEI,
        help=(
            "Comma-separated positive decimal base fees in Gwei for --live-osaka-verify-latest "
            f"(default: {DEFAULT_LIVE_OSAKA_BASE_FEES_GWEI})."
        ),
    )
    parser.add_argument(
        "--live-osaka-timeout-s",
        type=_pos_int_arg,
        default=DEFAULT_LIVE_OSAKA_TIMEOUT_S,
        help=(
            "Positive integer Anvil startup timeout in seconds for --live-osaka-verify-latest "
            f"({MIN_LIVE_OSAKA_TIMEOUT_S}..{MAX_LIVE_OSAKA_TIMEOUT_S}, "
            f"default: {DEFAULT_LIVE_OSAKA_TIMEOUT_S})."
        ),
    )
    # Strategy & parity parameters (pure integer)
    parser.add_argument(
        "--surge-eth",
        type=str,
        default=DEFAULT_SURGE_ETH_STR,
        help=(
            "Positive decimal ETH collateral surge size parsed strictly to wei "
            f"(default: {DEFAULT_SURGE_ETH_STR})."
        ),
    )
    parser.add_argument(
        "--max-anvil-parity-drift-bps",
        type=_nonneg_int_arg,
        default=DEFAULT_MAX_ANVIL_PARITY_DRIFT_BPS,
        help=(
            "Maximum allowed offline-vs-Osaka-EVM drift in bps "
            f"(0..{MAX_ALLOWED_PARITY_DRIFT_BPS}, default: {DEFAULT_MAX_ANVIL_PARITY_DRIFT_BPS})."
        ),
    )
    parser.add_argument(
        "--parity-scope",
        choices=PARITY_SCOPE_CHOICES,
        default=DEFAULT_PARITY_SCOPE,
        help=(
            "Osaka Anvil parity evaluation scope: 'dual_2tx' (default, Wave 54-57 bit-exact "
            "dual-2tx check) or 'selected_route' (evaluates winner agreement plus offline-vs-EVM "
            "parity on the selected 1-tx or 2-tx route)."
        ),
    )
    parser.add_argument(
        "--verify-python-parity",
        action="store_true",
        default=False,
        help=(
            "Cross-verify Rust vs Python parity on live captured blocks (default: False so live "
            "runs measure true hot-path compute latency without Python parity overhead)."
        ),
    )
    parser.add_argument(
        "--allow-python-fallback",
        action="store_true",
        default=False,
        help="Explicitly allow pure-Python fallback when no compiled Rust library is provided.",
    )
    # Live RPC, evidence & budget parameters
    parser.add_argument(
        "--evidence-dir",
        type=Path,
        default=None,
        help="Live mode: directory storing per-block Multicall3 snapshots & sealed bundles.",
    )
    parser.add_argument(
        "--rpc-url",
        type=str,
        default=DEFAULT_RPC_URL,
        help=f"Live mode: plain HTTPS Mainnet JSON-RPC URL (default: {DEFAULT_RPC_URL}).",
    )
    parser.add_argument(
        "--ledger-path",
        type=Path,
        default=None,
        help="Live mode: original SQLite RpcBudget ledger path (reserved before I/O).",
    )
    parser.add_argument(
        "--max-requests",
        type=_pos_int_arg,
        default=DEFAULT_MONITOR_MAX_REQUESTS,
        help=(
            f"Live mode: cumulative RpcBudget cap ({MIN_MONITOR_MAX_REQUESTS}..{MAX_MAX_REQUESTS}, "
            f"default: {DEFAULT_MONITOR_MAX_REQUESTS})."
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
    # Bundle parameters forwarded to build_dual_deep_2tx_shadow_bundle in live mode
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
            f"Deadline offset seconds ({MIN_DEADLINE_OFFSET_S}..{MAX_DEADLINE_OFFSET_S}, "
            f"default: {DEFAULT_DEADLINE_OFFSET_S})."
        ),
    )
    parser.add_argument(
        "--slippage-bps",
        type=_nonneg_int_arg,
        default=DEFAULT_SLIPPAGE_BPS,
        help=(
            f"Slippage tolerance bps ({MIN_SLIPPAGE_BPS}..{MAX_SLIPPAGE_BPS}, "
            f"default: {DEFAULT_SLIPPAGE_BPS})."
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
            f"Split grid steps ({MIN_SPLIT_GRID_STEPS}..{MAX_SPLIT_GRID_STEPS}, "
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
            "Optional minimum per-leg rETH floor in wei for live dual_deep_sequential_2tx "
            f"shadow bundles (0..{MAX_MIN_DUAL_LEG_RETH_WEI}, "
            f"default: {DEFAULT_MIN_DUAL_LEG_RETH_WEI}, "
            f"recommended Osaka: {RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI})."
        ),
    )
    parser.add_argument(
        "--ekubo-per-crossed-tick-gas",
        type=_per_crossed_tick_gas_arg,
        default=DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
        help=(
            "Optional dynamic gas added per crossed Ekubo tick for live shadow bundles "
            f"(0..{MAX_PER_CROSSED_TICK_GAS}, default: {DEFAULT_EKUBO_PER_CROSSED_TICK_GAS})."
        ),
    )
    parser.add_argument(
        "--wsteth-per-crossed-tick-gas",
        type=_per_crossed_tick_gas_arg,
        default=DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
        help=(
            "Optional dynamic gas added per crossed wstETH two-hop tick for live shadow bundles "
            f"(0..{MAX_PER_CROSSED_TICK_GAS}, default: {DEFAULT_WSTETH_PER_CROSSED_TICK_GAS})."
        ),
    )
    parser.add_argument(
        "--single-tx-best-net-profit-wei",
        type=_signed_int_arg,
        default=None,
        help="Optional external single-tx incumbent net profit in wei.",
    )
    parser.add_argument(
        "--single-tx-incumbent-route",
        type=str,
        default=EXTERNAL_SINGLE_TX_INCUMBENT,
        help=f"External single-tx incumbent route name (default: {EXTERNAL_SINGLE_TX_INCUMBENT}).",
    )
    parser.add_argument(
        "--include-pbs-bundle-spec",
        action="store_true",
        default=False,
        help=(
            "Opt-in: attach verified unsigned non-splitting 2-tx sequential PBS bundle spec "
            "(BuilderNet v1.3+ / Titan / Beaverbuild) inside live dual_deep_sequential_2tx "
            "shadow bundles (default: False for Wave 53-60 bit-exact backward compatibility)."
        ),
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


def _capture_and_build_live_bundle(
    *,
    block_number: int,
    args: argparse.Namespace,
    ledger_path: Path,
    evidence_dir: Path,
    policy: BudgetPolicy,
    surge_deposit_eth_wei: int,
    osaka_whale_drill_doc: Mapping[str, Any],
    osaka_whale_drill_file_sha: str,
    bridge: RustDualDeep2TxBridge | None,
    http_post: HttpPost | None,
    clock: Callable[[], int],
    sleep_ms: Callable[[int], None],
    perf_counter_ns: Callable[[], int],
) -> tuple[dict[str, Any], str]:
    """Reserve budget, capture 8-call same-block snapshots, build & persist sealed shadow bundle."""
    remaining = _remaining_on_ledger(ledger_path=ledger_path, policy=policy)
    if remaining < TOTAL_CALLS_PER_BLOCK:
        raise LiveMonitorFault(
            f"remaining ledger quota ({remaining}) below required ({TOTAL_CALLS_PER_BLOCK}) "
            f"before capturing block {block_number}"
        )

    block_ev_dir = evidence_dir.joinpath(f"block_{block_number}")
    bundle_out_path = evidence_dir.joinpath(f"shadow_bundle_block_{block_number}.json")
    _reject_symlink_ancestors(block_ev_dir, f"block {block_number} evidence dir")
    if block_ev_dir.exists() or block_ev_dir.is_symlink():
        raise FileExistsError(f"refusing to reuse existing block evidence dir: {block_ev_dir}")
    _preflight_exclusive_output(bundle_out_path, f"block {block_number} shadow bundle output")

    # Reserve the 4 cl_probe calls on the original monitor ledger BEFORE any I/O.
    # The remaining 4 wsteth_pools calls are reserved directly on ledger_path inside
    # probe_wsteth_pools_snapshot before their I/O, keeping total ledger usage exact (8/block).
    _reserve_slots_on_ledger(
        ledger_path=ledger_path,
        policy=policy,
        count=CL_PROBE_CALLS_PER_BLOCK,
        clock=clock,
        sleep_ms=sleep_ms,
    )

    try:
        (
            cl_probe_doc,
            cl_probe_file_sha,
            wsteth_pools_doc,
            wsteth_pools_file_sha,
            capture_requests_used,
            capture_rpc_url_redacted,
        ) = _capture_live_same_block_snapshots(
            live_block=str(block_number),
            rpc_url=args.rpc_url,
            ledger_path=ledger_path,
            evidence_dir=block_ev_dir,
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
    except LiveCaptureFault as exc:
        raise LiveMonitorFault(f"block {block_number} capture failed: {exc}") from exc

    bundle = build_dual_deep_2tx_shadow_bundle(
        cl_probe=cl_probe_doc,
        wsteth_pools=wsteth_pools_doc,
        surge_deposit_eth_wei=surge_deposit_eth_wei,
        osaka_whale_drill=osaka_whale_drill_doc,
        bridge=bridge,
        allow_python_fallback=args.allow_python_fallback,
        executor_address=args.executor_address,
        deadline_offset_s=args.deadline_offset_s,
        slippage_bps=args.slippage_bps,
        bribe_share_bps=args.bribe_share_bps,
        single_tx_best_net_profit_wei=args.single_tx_best_net_profit_wei,
        single_tx_incumbent_route=args.single_tx_incumbent_route,
        ekubo_per_crossed_tick_gas=getattr(
            args, "ekubo_per_crossed_tick_gas", DEFAULT_EKUBO_PER_CROSSED_TICK_GAS
        ),
        wsteth_per_crossed_tick_gas=getattr(
            args, "wsteth_per_crossed_tick_gas", DEFAULT_WSTETH_PER_CROSSED_TICK_GAS
        ),
        split_grid_steps=args.split_grid_steps,
        min_net_profit_wei=args.min_net_profit_wei,
        min_dual_leg_reth_wei=getattr(args, "min_dual_leg_reth_wei", DEFAULT_MIN_DUAL_LEG_RETH_WEI),
        verify_input_sha256=True,
        verify_python_parity=args.verify_python_parity,
        cl_probe_file_sha256=cl_probe_file_sha,
        wsteth_pools_file_sha256=wsteth_pools_file_sha,
        osaka_whale_drill_file_sha256=osaka_whale_drill_file_sha,
        capture_mode=CAPTURE_MODE_LIVE_MULTICALL3,
        capture_requests_used=capture_requests_used,
        capture_rpc_url_redacted=capture_rpc_url_redacted,
        include_pbs_bundle_spec=bool(getattr(args, "include_pbs_bundle_spec", False)),
        perf_counter_ns=perf_counter_ns,
    )
    if not verify_dual_deep_2tx_shadow_bundle_report(bundle):
        raise RuntimeError(f"internal verification failed for live bundle at block {block_number}")

    write_exclusive_canonical_json(bundle_out_path, bundle)
    bundle_file_sha = sha256_hex(bundle_out_path.read_bytes())
    return bundle, bundle_file_sha


def _preflight_live_osaka_outputs(
    *,
    evidence_dir: Path,
    block_number: int,
    out_resolved: Path,
    md_resolved: Path | None,
    ledger_res: Path,
    input_resolved: set[Path],
) -> tuple[Path, Path]:
    """Preflight exclusive live Osaka drill JSON & Markdown output paths inside evidence_dir."""
    live_drill_json = evidence_dir.joinpath(f"live_osaka_drill_blk{block_number}.json")
    live_drill_md = evidence_dir.joinpath(f"live_osaka_drill_blk{block_number}.md")
    _preflight_exclusive_output(live_drill_json, "live Osaka drill JSON output")
    _preflight_exclusive_output(live_drill_md, "live Osaka drill Markdown output")
    json_res = live_drill_json.resolve(strict=False)
    md_res = live_drill_md.resolve(strict=False)
    protected = {out_resolved, ledger_res, *input_resolved}
    if md_resolved is not None:
        protected.add(md_resolved)
    if json_res in protected or md_res in protected or json_res == md_res:
        raise ValueError(
            f"live Osaka drill output paths for block {block_number} collide with protected paths"
        )
    return live_drill_json, live_drill_md


def _run_and_verify_live_osaka_drill(
    *,
    latest_live_block: int,
    latest_live_bundle: Mapping[str, Any],
    seen_drill_blocks: set[int],
    surge_deposit_eth_wei: int,
    rpc_url: str,
    anvil_mode: str,
    docker_image: str,
    base_fees_gwei: str,
    timeout_s: int,
    evidence_dir: Path,
    out_resolved: Path,
    md_resolved: Path | None,
    ledger_res: Path,
    input_resolved: set[Path],
    osaka_drill_runner: LiveOsakaDrillRunner | None,
    parity_scope: str = DEFAULT_PARITY_SCOPE,
    min_dual_leg_reth_wei: int = DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    split_grid_steps: int = DEFAULT_SPLIT_GRID_STEPS,
    bribe_share_bps: int = DEFAULT_BRIBE_SHARE_BPS,
    slippage_bps: int = DEFAULT_SLIPPAGE_BPS,
    ekubo_per_crossed_tick_gas: int = DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
    wsteth_per_crossed_tick_gas: int = DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
) -> tuple[Mapping[str, Any], str, Path]:
    """Run, exclusively store, and fail-closed verify live Osaka Anvil drill on head block."""
    if latest_live_block in seen_drill_blocks:
        raise ValueError(
            f"duplicate fork_block_number ({latest_live_block}): "
            "--existing-osaka-drill-json already covers the latest live-captured block"
        )

    live_drill_json_path, live_drill_md_path = _preflight_live_osaka_outputs(
        evidence_dir=evidence_dir,
        block_number=latest_live_block,
        out_resolved=out_resolved,
        md_resolved=md_resolved,
        ledger_res=ledger_res,
        input_resolved=input_resolved,
    )

    if osaka_drill_runner is None:
        live_drill_raw = _default_live_osaka_drill_runner(
            fork_block_number=latest_live_block,
            rpc_url=rpc_url,
            surges_eth_wei=(surge_deposit_eth_wei,),
            anvil_mode=anvil_mode,
            docker_image=docker_image,
            base_fees_gwei=base_fees_gwei,
            timeout_s=timeout_s,
            output_json=live_drill_json_path,
            output_md=live_drill_md_path,
            min_dual_leg_reth_wei=min_dual_leg_reth_wei,
            split_grid_steps=split_grid_steps,
            bribe_share_bps=bribe_share_bps,
            slippage_bps=slippage_bps,
            ekubo_per_crossed_tick_gas=ekubo_per_crossed_tick_gas,
            wsteth_per_crossed_tick_gas=wsteth_per_crossed_tick_gas,
        )
    else:
        live_drill_raw = _invoke_custom_live_osaka_drill_runner(
            osaka_drill_runner,
            base_kwargs={
                "fork_block_number": latest_live_block,
                "rpc_url": rpc_url,
                "surges_eth_wei": (surge_deposit_eth_wei,),
                "anvil_mode": anvil_mode,
                "docker_image": docker_image,
                "base_fees_gwei": base_fees_gwei,
                "timeout_s": timeout_s,
                "output_json": live_drill_json_path,
                "output_md": live_drill_md_path,
            },
            optional_kwargs={
                "min_dual_leg_reth_wei": min_dual_leg_reth_wei,
                "split_grid_steps": split_grid_steps,
                "bribe_share_bps": bribe_share_bps,
                "slippage_bps": slippage_bps,
                "ekubo_per_crossed_tick_gas": ekubo_per_crossed_tick_gas,
                "wsteth_per_crossed_tick_gas": wsteth_per_crossed_tick_gas,
            },
        )
    if not isinstance(live_drill_raw, Mapping):
        raise RuntimeError(
            f"live Osaka drill runner at block {latest_live_block} did not return a JSON object"
        )

    if not verify_osaka_drill_for_parity_scope(live_drill_raw, parity_scope=parity_scope):
        raise RuntimeError(
            f"live Osaka drill at block {latest_live_block} failed fail-closed verification "
            "or invariants"
        )

    prov = live_drill_raw["fork_provenance"]
    actual_drill_blk = int(prov["fork_block_number"])
    if actual_drill_blk != latest_live_block:
        raise RuntimeError(
            f"live Osaka drill fork_block_number mismatch: expected {latest_live_block}, "
            f"got {actual_drill_blk}"
        )

    expected_live_hash = str(latest_live_bundle["block_binding"]["block_hash"])
    actual_drill_hash = str(prov["fork_block_hash"])
    if actual_drill_hash != expected_live_hash:
        raise RuntimeError(
            f"live Osaka drill fork_block_hash mismatch at block {latest_live_block}: "
            f"drill={actual_drill_hash} != shadow_bundle={expected_live_hash}"
        )

    matched_surge = any(
        int(rec["synthetic_surge_deposit_eth_wei"], 10) == surge_deposit_eth_wei
        for rec in live_drill_raw["per_surge_results"]
    )
    if not matched_surge:
        raise RuntimeError(
            f"live Osaka drill at block {latest_live_block} is missing required surge "
            f"{surge_deposit_eth_wei} wei"
        )

    _reject_symlink_ancestors(live_drill_md_path, "live Osaka drill Markdown output")
    if live_drill_md_path.is_symlink():
        raise ValueError(f"refusing symlink live Osaka drill Markdown output: {live_drill_md_path}")
    _reject_symlink_ancestors(live_drill_json_path, "live Osaka drill JSON output")
    if live_drill_json_path.is_symlink():
        raise ValueError(f"refusing symlink live Osaka drill JSON output: {live_drill_json_path}")

    verified_drill: Mapping[str, Any]
    if live_drill_json_path.exists():
        disk_drill, live_drill_file_sha = _load_strict_regular_json(
            live_drill_json_path, "live Osaka drill JSON output"
        )
        if not verify_osaka_drill_for_parity_scope(disk_drill, parity_scope=parity_scope):
            raise RuntimeError(
                f"on-disk live Osaka drill failed verification: {live_drill_json_path}"
            )
        if str(disk_drill["report_sha256"]) != str(live_drill_raw["report_sha256"]):
            raise RuntimeError(
                f"on-disk live Osaka drill report_sha256 disagrees with returned drill: "
                f"{live_drill_json_path}"
            )
        verified_drill = disk_drill
    else:
        _write_exclusive_bytes(
            live_drill_json_path,
            canonical_json(live_drill_raw) + b"\n",
            label="live Osaka drill JSON output",
            suffix=".json",
        )
        live_drill_file_sha = sha256_hex(live_drill_json_path.read_bytes())
        verified_drill = live_drill_raw

    if not live_drill_md_path.exists() and verify_dual_deep_2tx_osaka_drill_report(verified_drill):
        md_text = render_dual_deep_2tx_osaka_drill_markdown(verified_drill)
        _write_exclusive_bytes(
            live_drill_md_path,
            md_text.encode("utf-8"),
            label="live Osaka drill Markdown output",
            suffix=".md",
        )

    return verified_drill, live_drill_file_sha, live_drill_json_path


def _execute_cli_with_metadata(
    args: argparse.Namespace,
    *,
    bridge: RustDualDeep2TxBridge | None = None,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] | None = None,
    sleep_ms: Callable[[int], None] | None = None,
    sleep_s: Callable[[int], None] | None = None,
    perf_counter_ns: Callable[[], int] = time.perf_counter_ns,
    osaka_drill_runner: LiveOsakaDrillRunner | None = None,
) -> tuple[dict[str, Any], int | None, Path | None]:
    """Validate inputs & budget BEFORE I/O, gather shadow bundles, verify parity, and write."""
    existing_bundle_paths: list[Path] = list(args.existing_shadow_bundle_json or ())
    existing_drill_paths: list[Path] = list(args.existing_osaka_drill_json or ())
    live_offsets = (
        parse_csv_nonneg_int_list(args.live_sample_offsets, name="--live-sample-offsets")
        if args.live_sample_offsets is not None
        else ()
    )
    live_poll_blocks: int | None = args.live_poll_blocks

    if not existing_bundle_paths and not live_offsets and live_poll_blocks is None:
        raise ValueError(
            "must supply at least one source: --existing-shadow-bundle-json, "
            "--live-sample-offsets, or --live-poll-blocks"
        )

    planned_samples = len(existing_bundle_paths) + len(live_offsets) + (live_poll_blocks or 0)
    if planned_samples > MAX_SAMPLES:
        raise ValueError(
            f"total planned samples ({planned_samples}) exceeds maximum ({MAX_SAMPLES})"
        )

    if not (0 <= args.max_anvil_parity_drift_bps <= MAX_ALLOWED_PARITY_DRIFT_BPS):
        raise ValueError(
            f"--max-anvil-parity-drift-bps must be in 0..{MAX_ALLOWED_PARITY_DRIFT_BPS}"
        )
    parity_scope = getattr(args, "parity_scope", DEFAULT_PARITY_SCOPE)
    if type(parity_scope) is not str or parity_scope not in VALID_PARITY_SCOPES:
        raise ValueError(
            f"--parity-scope must be one of {sorted(VALID_PARITY_SCOPES)}, got {parity_scope!r}"
        )
    if not (0 <= args.poll_interval_s <= MAX_POLL_INTERVAL_S):
        raise ValueError(f"--poll-interval-s must be in 0..{MAX_POLL_INTERVAL_S}")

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
    include_pbs_bundle_spec = getattr(args, "include_pbs_bundle_spec", False)
    if type(include_pbs_bundle_spec) is not bool:
        raise TypeError(
            f"--include-pbs-bundle-spec must be a strict bool, "
            f"got {type(include_pbs_bundle_spec).__name__}"
        )

    surge_deposit_eth_wei = parse_decimal_scaled_int(
        args.surge_eth, decimals=18, name="--surge-eth"
    )
    if surge_deposit_eth_wei <= 0:
        raise ValueError("--surge-eth must be > 0")

    effective_max_polls = 0
    if live_poll_blocks is not None:
        if args.max_polls is None:
            effective_max_polls = min(
                MAX_POLLS_CAP, max(live_poll_blocks * 4, live_poll_blocks + 4)
            )
        else:
            effective_max_polls = int(args.max_polls)
        if effective_max_polls < live_poll_blocks or effective_max_polls > MAX_POLLS_CAP:
            raise ValueError(
                f"--max-polls ({effective_max_polls}) must be in "
                f"{live_poll_blocks}..{MAX_POLLS_CAP}"
            )

    # Preflight exclusive outputs & non-aliasing BEFORE any I/O.
    _preflight_exclusive_output(args.output_json, "--output-json")
    out_resolved = args.output_json.resolve(strict=False)
    input_resolved = {
        p.resolve(strict=False) for p in (*existing_bundle_paths, *existing_drill_paths)
    }
    if args.osaka_whale_drill_json is not None:
        input_resolved.add(args.osaka_whale_drill_json.resolve(strict=False))
    if out_resolved in input_resolved:
        raise ValueError("--output-json must differ from all input JSON paths")

    md_resolved: Path | None = None
    if args.output_md is not None:
        _preflight_exclusive_output(args.output_md, "--output-md")
        md_resolved = args.output_md.resolve(strict=False)
        if md_resolved == out_resolved or md_resolved in input_resolved:
            raise ValueError("--output-md must differ from --output-json and all input paths")

    needs_live = bool(live_offsets or live_poll_blocks is not None)
    live_osaka_verify_latest = bool(getattr(args, "live_osaka_verify_latest", False))
    live_osaka_anvil_mode = str(
        getattr(args, "live_osaka_anvil_mode", DEFAULT_LIVE_OSAKA_ANVIL_MODE)
    )
    live_osaka_docker_image = str(
        getattr(args, "live_osaka_docker_image", DEFAULT_LIVE_OSAKA_DOCKER_IMAGE)
    )
    live_osaka_base_fees_gwei = str(
        getattr(args, "live_osaka_base_fees_gwei", DEFAULT_LIVE_OSAKA_BASE_FEES_GWEI)
    )
    live_osaka_timeout_s = getattr(args, "live_osaka_timeout_s", DEFAULT_LIVE_OSAKA_TIMEOUT_S)

    if live_osaka_anvil_mode not in LIVE_OSAKA_ANVIL_MODES:
        raise ValueError(
            f"--live-osaka-anvil-mode must be one of {LIVE_OSAKA_ANVIL_MODES}, "
            f"got {live_osaka_anvil_mode!r}"
        )
    if not live_osaka_docker_image.strip() or any(ch.isspace() for ch in live_osaka_docker_image):
        raise ValueError("--live-osaka-docker-image must be a non-empty image reference")
    parsed_live_osaka_bfs = parse_decimal_sweep(
        live_osaka_base_fees_gwei, decimals=9, name="--live-osaka-base-fees-gwei"
    )
    if any(bf <= 0 for bf in parsed_live_osaka_bfs):
        raise ValueError("--live-osaka-base-fees-gwei must contain strictly positive values")
    if type(live_osaka_timeout_s) is not int or not (
        MIN_LIVE_OSAKA_TIMEOUT_S <= live_osaka_timeout_s <= MAX_LIVE_OSAKA_TIMEOUT_S
    ):
        raise ValueError(
            f"--live-osaka-timeout-s must be an integer in "
            f"{MIN_LIVE_OSAKA_TIMEOUT_S}..{MAX_LIVE_OSAKA_TIMEOUT_S}, got {live_osaka_timeout_s!r}"
        )

    if live_osaka_verify_latest and not needs_live:
        raise ValueError(
            "--live-osaka-verify-latest requires live capture "
            "(--live-sample-offsets or --live-poll-blocks) plus --evidence-dir and --rpc-url"
        )
    if live_osaka_verify_latest and surge_deposit_eth_wei > MAX_SURGE_DEPOSIT_ETH_WEI:
        raise ValueError(
            f"--surge-eth ({surge_deposit_eth_wei} wei) exceeds Osaka drill limit "
            f"({MAX_SURGE_DEPOSIT_ETH_WEI} wei)"
        )
    if not needs_live and (args.ledger_path is not None or args.evidence_dir is not None):
        raise ValueError(
            "--ledger-path and --evidence-dir are only valid with "
            "--live-sample-offsets or --live-poll-blocks"
        )

    # Load & verify every retained shadow bundle BEFORE any network call.
    all_bundles: list[Mapping[str, Any]] = []
    all_bundle_fshas: list[str] = []
    seen_blocks: set[int] = set()
    existing_block_hashes: dict[int, str] = {}
    ref_existing_surge: int | None = None

    for idx, path in enumerate(existing_bundle_paths):
        label = f"--existing-shadow-bundle-json[{idx}]"
        doc, fsha = _load_strict_regular_json(path, label)
        if not verify_dual_deep_2tx_shadow_bundle_report(doc):
            raise ValueError(f"{label} failed shadow bundle verification: {path}")
        blk_num = int(doc["block_binding"]["block_number"])
        blk_hash = str(doc["block_binding"]["block_hash"])
        bundle_surge = int(doc["parameters"]["surge_deposit_eth_wei"])
        if blk_num in seen_blocks:
            raise ValueError(f"duplicate block_number ({blk_num}) in --existing-shadow-bundle-json")
        if ref_existing_surge is None:
            ref_existing_surge = bundle_surge
        elif bundle_surge != ref_existing_surge:
            raise ValueError(
                f"mismatched surge_deposit_eth_wei in {label} (block {blk_num}): "
                f"{bundle_surge} != {ref_existing_surge}"
            )
        seen_blocks.add(blk_num)
        existing_block_hashes[blk_num] = blk_hash
        all_bundles.append(doc)
        all_bundle_fshas.append(fsha)

    if (
        needs_live
        and ref_existing_surge is not None
        and ref_existing_surge != surge_deposit_eth_wei
    ):
        raise ValueError(
            f"--surge-eth ({surge_deposit_eth_wei} wei) disagrees with existing shadow bundles "
            f"({ref_existing_surge} wei)"
        )

    # Load & verify every optional retained Osaka drill BEFORE any network call.
    osaka_drills: list[Mapping[str, Any]] = []
    osaka_drill_fshas: list[str] = []
    seen_drill_blocks: set[int] = set()
    for idx, path in enumerate(existing_drill_paths):
        label = f"--existing-osaka-drill-json[{idx}]"
        doc, fsha = _load_strict_regular_json(path, label)
        if not verify_osaka_drill_for_parity_scope(doc, parity_scope=parity_scope):
            raise ValueError(f"{label} failed Osaka drill verification or invariants: {path}")
        drill_blk = int(doc["fork_provenance"]["fork_block_number"])
        drill_hash = str(doc["fork_provenance"]["fork_block_hash"])
        if drill_blk in seen_drill_blocks:
            raise ValueError(
                f"duplicate fork_block_number ({drill_blk}) in --existing-osaka-drill-json"
            )
        if drill_blk in existing_block_hashes and existing_block_hashes[drill_blk] != drill_hash:
            raise ValueError(
                f"{label} block_hash mismatch at block {drill_blk}: "
                f"{drill_hash} != {existing_block_hashes[drill_blk]}"
            )
        seen_drill_blocks.add(drill_blk)
        osaka_drills.append(doc)
        osaka_drill_fshas.append(fsha)

    head_query_requests_used = 0
    monitor_rpc_url_redacted: str | None = None
    live_osaka_verified_block: int | None = None
    live_osaka_drill_json_path: Path | None = None

    if needs_live:
        ledger_path: Path | None = args.ledger_path
        evidence_dir: Path | None = args.evidence_dir
        whale_drill_path: Path | None = args.osaka_whale_drill_json
        if ledger_path is None or evidence_dir is None:
            raise ValueError("live capture requires --ledger-path and --evidence-dir")
        if whale_drill_path is None:
            raise ValueError(
                "live capture requires --osaka-whale-drill-json for calibrated Osaka gas constants"
            )

        validate_rpc_url(args.rpc_url)
        monitor_rpc_url_redacted = redact_rpc_url(args.rpc_url)

        if live_osaka_verify_latest and osaka_drill_runner is None:
            resolve_live_osaka_anvil_backend(live_osaka_anvil_mode)

        if not (MIN_MONITOR_MAX_REQUESTS <= args.max_requests <= MAX_MAX_REQUESTS):
            raise ValueError(
                f"--max-requests must be in {MIN_MONITOR_MAX_REQUESTS}..{MAX_MAX_REQUESTS}, "
                f"got {args.max_requests}"
            )
        if not (0 <= args.min_interval_ms <= MAX_MIN_INTERVAL_MS):
            raise ValueError(f"--min-interval-ms must be in 0..{MAX_MIN_INTERVAL_MS}")
        if not (MIN_HTTP_TIMEOUT_S <= args.http_timeout_s <= MAX_HTTP_TIMEOUT_S):
            raise ValueError(
                f"--http-timeout-s must be in {MIN_HTTP_TIMEOUT_S}..{MAX_HTTP_TIMEOUT_S}"
            )

        _preflight_directory(evidence_dir, "--evidence-dir")
        _reject_symlink_ancestors(ledger_path, "--ledger-path")
        ledger_res = ledger_path.resolve(strict=False)
        ev_res = evidence_dir.resolve(strict=False)
        if out_resolved in (ledger_res, ev_res):
            raise ValueError("--output-json must differ from --ledger-path and --evidence-dir")
        if md_resolved is not None and md_resolved in (ledger_res, ev_res):
            raise ValueError("--output-md must differ from --ledger-path and --evidence-dir")

        whale_drill_doc, whale_drill_fsha = _load_strict_regular_json(
            whale_drill_path, "--osaka-whale-drill-json"
        )
        # Validate calibrated Osaka whale drill upfront before spending any RPC quota.
        parse_osaka_whale_drill(whale_drill_doc, verify_report_sha256=True)

        policy = BudgetPolicy(SOURCE_ALIAS, args.max_requests, args.min_interval_ms)
        remaining_quota = _prepare_ledger(ledger_path=ledger_path, policy=policy)

        # Strict worst-case RPC preflight BEFORE the very first network call.
        worst_head_queries = (1 if live_offsets else 0) + effective_max_polls
        planned_live_blocks = len(live_offsets) + (live_poll_blocks or 0)
        worst_case_total_rpcs = worst_head_queries + planned_live_blocks * TOTAL_CALLS_PER_BLOCK
        if remaining_quota < worst_case_total_rpcs:
            raise LiveMonitorFault(
                f"insufficient RpcBudget quota before I/O: remaining={remaining_quota} < "
                f"worst_case_required={worst_case_total_rpcs} "
                f"(head_queries<={worst_head_queries} + "
                f"{planned_live_blocks} blocks * {TOTAL_CALLS_PER_BLOCK} calls)"
            )

        effective_clock = _wall_ms if clock is None else clock
        effective_sleep_ms: Callable[[int], None]
        if sleep_ms is not None:
            effective_sleep_ms = sleep_ms
        elif http_post is not None:
            effective_sleep_ms = _noop_sleep_ms
        else:
            effective_sleep_ms = _sleep_ms_int

        effective_sleep_s: Callable[[int], None]
        if sleep_s is not None:
            effective_sleep_s = sleep_s
        elif http_post is not None:
            effective_sleep_s = _noop_sleep_s
        else:
            effective_sleep_s = _sleep_s_int

        evidence_dir.mkdir(parents=True, exist_ok=True)
        live_captured_by_block: dict[int, Mapping[str, Any]] = {}

        # Live Mode A: --live-sample-offsets (single eth_blockNumber + 8 calls per offset).
        if live_offsets:
            latest_head = fetch_latest_block_number_budgeted(
                rpc_url=args.rpc_url,
                ledger_path=ledger_path,
                policy=policy,
                timeout_s=args.http_timeout_s,
                http_post=http_post,
                clock=effective_clock,
                sleep_ms=effective_sleep_ms,
            )
            head_query_requests_used += 1

            offset_targets: list[int] = []
            for off in live_offsets:
                target_blk = latest_head - off
                if target_blk < 1:
                    raise ValueError(f"live sample offset {off} exceeds latest block {latest_head}")
                if target_blk in seen_blocks:
                    raise ValueError(
                        f"duplicate block number ({target_blk}) resolved from "
                        "--live-sample-offsets against existing shadow bundles"
                    )
                offset_targets.append(target_blk)

            if live_osaka_verify_latest and live_poll_blocks is None:
                planned_latest_live_blk = max(offset_targets)
                if planned_latest_live_blk in seen_drill_blocks:
                    raise ValueError(
                        f"duplicate fork_block_number ({planned_latest_live_blk}): "
                        "--existing-osaka-drill-json already covers the latest live-captured block"
                    )
                _preflight_live_osaka_outputs(
                    evidence_dir=evidence_dir,
                    block_number=planned_latest_live_blk,
                    out_resolved=out_resolved,
                    md_resolved=md_resolved,
                    ledger_res=ledger_res,
                    input_resolved=input_resolved,
                )

            for target_blk in sorted(offset_targets):
                seen_blocks.add(target_blk)
                bundle, bundle_fsha = _capture_and_build_live_bundle(
                    block_number=target_blk,
                    args=args,
                    ledger_path=ledger_path,
                    evidence_dir=evidence_dir,
                    policy=policy,
                    surge_deposit_eth_wei=surge_deposit_eth_wei,
                    osaka_whale_drill_doc=whale_drill_doc,
                    osaka_whale_drill_file_sha=whale_drill_fsha,
                    bridge=bridge,
                    http_post=http_post,
                    clock=effective_clock,
                    sleep_ms=effective_sleep_ms,
                    perf_counter_ns=perf_counter_ns,
                )
                all_bundles.append(bundle)
                all_bundle_fshas.append(bundle_fsha)
                live_captured_by_block[target_blk] = bundle

        # Live Mode B: --live-poll-blocks N (bounded sequential head polling, zero retries).
        if live_poll_blocks is not None:
            polled_captured = 0
            polls_used = 0
            last_polled_head: int | None = None

            while polled_captured < live_poll_blocks:
                if polls_used >= effective_max_polls:
                    raise LiveMonitorFault(
                        f"max_polls ({effective_max_polls}) exhausted after capturing "
                        f"{polled_captured}/{live_poll_blocks} distinct live blocks"
                    )
                if polls_used > 0 and args.poll_interval_s > 0:
                    effective_sleep_s(args.poll_interval_s)

                polls_used += 1
                head = fetch_latest_block_number_budgeted(
                    rpc_url=args.rpc_url,
                    ledger_path=ledger_path,
                    policy=policy,
                    timeout_s=args.http_timeout_s,
                    http_post=http_post,
                    clock=effective_clock,
                    sleep_ms=effective_sleep_ms,
                )
                head_query_requests_used += 1

                if last_polled_head is not None and head < last_polled_head:
                    raise LiveMonitorFault(f"live head regressed from {last_polled_head} to {head}")
                last_polled_head = head

                if head in seen_blocks:
                    continue

                seen_blocks.add(head)
                bundle, bundle_fsha = _capture_and_build_live_bundle(
                    block_number=head,
                    args=args,
                    ledger_path=ledger_path,
                    evidence_dir=evidence_dir,
                    policy=policy,
                    surge_deposit_eth_wei=surge_deposit_eth_wei,
                    osaka_whale_drill_doc=whale_drill_doc,
                    osaka_whale_drill_file_sha=whale_drill_fsha,
                    bridge=bridge,
                    http_post=http_post,
                    clock=effective_clock,
                    sleep_ms=effective_sleep_ms,
                    perf_counter_ns=perf_counter_ns,
                )
                all_bundles.append(bundle)
                all_bundle_fshas.append(bundle_fsha)
                live_captured_by_block[head] = bundle
                polled_captured += 1

        if live_osaka_verify_latest:
            if not live_captured_by_block:
                raise RuntimeError(
                    "--live-osaka-verify-latest enabled, but no live blocks were captured"
                )
            latest_live_block = max(live_captured_by_block)
            latest_live_bundle = live_captured_by_block[latest_live_block]
            live_drill, live_drill_fsha, live_osaka_drill_json_path = (
                _run_and_verify_live_osaka_drill(
                    latest_live_block=latest_live_block,
                    latest_live_bundle=latest_live_bundle,
                    seen_drill_blocks=seen_drill_blocks,
                    surge_deposit_eth_wei=surge_deposit_eth_wei,
                    rpc_url=args.rpc_url,
                    anvil_mode=live_osaka_anvil_mode,
                    docker_image=live_osaka_docker_image,
                    base_fees_gwei=live_osaka_base_fees_gwei,
                    timeout_s=live_osaka_timeout_s,
                    evidence_dir=evidence_dir,
                    out_resolved=out_resolved,
                    md_resolved=md_resolved,
                    ledger_res=ledger_res,
                    input_resolved=input_resolved,
                    osaka_drill_runner=osaka_drill_runner,
                    parity_scope=parity_scope,
                    min_dual_leg_reth_wei=min_dual_leg_reth_wei,
                    split_grid_steps=args.split_grid_steps,
                    bribe_share_bps=args.bribe_share_bps,
                    slippage_bps=args.slippage_bps,
                    ekubo_per_crossed_tick_gas=ekubo_per_crossed_tick_gas,
                    wsteth_per_crossed_tick_gas=wsteth_per_crossed_tick_gas,
                )
            )
            seen_drill_blocks.add(latest_live_block)
            osaka_drills.append(live_drill)
            osaka_drill_fshas.append(live_drill_fsha)
            live_osaka_verified_block = latest_live_block

    report = aggregate_dual_deep_2tx_shadow_bundles(
        all_bundles,
        osaka_drills=osaka_drills,
        max_anvil_parity_drift_bps=args.max_anvil_parity_drift_bps,
        parity_scope=parity_scope,
        source_bundle_file_sha256s=all_bundle_fshas,
        source_osaka_drill_file_sha256s=osaka_drill_fshas if osaka_drills else None,
        head_query_requests_used=head_query_requests_used,
        monitor_rpc_url_redacted=monitor_rpc_url_redacted,
    )
    if not verify_dual_deep_2tx_shadow_monitor_report(report):
        raise RuntimeError("internal self-verification failed for shadow monitor report")

    md_content: str | None = (
        render_dual_deep_2tx_shadow_monitor_markdown(report) if args.output_md is not None else None
    )
    write_exclusive_canonical_json(args.output_json, report)
    if args.output_md is not None and md_content is not None:
        write_exclusive_markdown(args.output_md, md_content)
    return report, live_osaka_verified_block, live_osaka_drill_json_path


def execute_cli(
    args: argparse.Namespace,
    *,
    bridge: RustDualDeep2TxBridge | None = None,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] | None = None,
    sleep_ms: Callable[[int], None] | None = None,
    sleep_s: Callable[[int], None] | None = None,
    perf_counter_ns: Callable[[], int] = time.perf_counter_ns,
    osaka_drill_runner: LiveOsakaDrillRunner | None = None,
) -> dict[str, Any]:
    """Validate inputs & budget BEFORE I/O, gather shadow bundles, verify parity, and write."""
    report, _, _ = _execute_cli_with_metadata(
        args,
        bridge=bridge,
        http_post=http_post,
        clock=clock,
        sleep_ms=sleep_ms,
        sleep_s=sleep_s,
        perf_counter_ns=perf_counter_ns,
        osaka_drill_runner=osaka_drill_runner,
    )
    return report


def main(
    argv: Sequence[str] | None = None,
    *,
    bridge: RustDualDeep2TxBridge | None = None,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] | None = None,
    sleep_ms: Callable[[int], None] | None = None,
    sleep_s: Callable[[int], None] | None = None,
    perf_counter_ns: Callable[[], int] = time.perf_counter_ns,
    osaka_drill_runner: LiveOsakaDrillRunner | None = None,
) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        report, live_osaka_verified_block, live_osaka_drill_json_path = _execute_cli_with_metadata(
            args,
            bridge=bridge,
            http_post=http_post,
            clock=clock,
            sleep_ms=sleep_ms,
            sleep_s=sleep_s,
            perf_counter_ns=perf_counter_ns,
            osaka_drill_runner=osaka_drill_runner,
        )
    except LiveMonitorFault as exc:
        print(f"live monitor fault: {exc}", file=sys.stderr)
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

    ws = report["window_summary"]
    dm = report["drift_metrics"]
    lt = report["latency_telemetry"]
    si = report["safety_invariants"]
    parity = report["osaka_anvil_parity"]
    stdout_payload: dict[str, Any] = {
        "schema": report["schema"],
        "output_json": str(args.output_json),
        "output_md": None if args.output_md is None else str(args.output_md),
        "monitor_capture_mode": report["provenance"]["monitor_capture_mode"],
        "sample_count": ws["sample_count"],
        "min_block_number": ws["min_block_number"],
        "max_block_number": ws["max_block_number"],
        "block_span": ws["block_span"],
        "total_capture_requests_used": ws["total_capture_requests_used"],
        "dual_2tx_selected_count": ws["dual_2tx_selected_count"],
        "dual_2tx_win_rate_bps": ws["dual_2tx_win_rate_bps"],
        "net_profit_drift_bps": dm["net_profit_wei"]["drift_bps"],
        "ekubo_share_drift_bps": dm["ekubo_share_bps"]["drift_bps"],
        "exchange_rate_regime_count": dm["exchange_rate_wad"]["regime_count"],
        "hotpath_only_sample_count": lt["hotpath_only_samples"]["sample_count"],
        "hotpath_total_compute_p50_us": (
            None
            if lt["hotpath_only_samples"]["total_compute_us"] is None
            else lt["hotpath_only_samples"]["total_compute_us"]["p50"]
        ),
        "all_safety_invariants_passed": si["all_safety_invariants_passed"],
        "osaka_parity_status": parity["parity_status"],
        "osaka_matched_blocks": parity["matched_block_count"],
        "live_osaka_verified_block": live_osaka_verified_block,
        "live_osaka_drill_json": (
            None if live_osaka_drill_json_path is None else str(live_osaka_drill_json_path)
        ),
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
    if parity.get("parity_scope") == PARITY_SCOPE_SELECTED_ROUTE:
        stdout_payload["osaka_parity_scope"] = PARITY_SCOPE_SELECTED_ROUTE
        stdout_payload["osaka_all_matched_winner_agreed"] = parity["all_matched_winner_agreed"]
        stdout_payload["osaka_winner_agreement_count"] = parity["winner_agreement_count"]
    print(canonical_json(stdout_payload).decode("utf-8"))
    return 0


__all__ = [
    "CL_PROBE_CALLS_PER_BLOCK",
    "DEFAULT_LIVE_OSAKA_ANVIL_MODE",
    "DEFAULT_LIVE_OSAKA_BASE_FEES_GWEI",
    "DEFAULT_LIVE_OSAKA_DOCKER_IMAGE",
    "DEFAULT_LIVE_OSAKA_TIMEOUT_S",
    "DEFAULT_MONITOR_MAX_REQUESTS",
    "DEFAULT_POLL_INTERVAL_S",
    "DEFAULT_SURGE_ETH_STR",
    "LIVE_OSAKA_ANVIL_MODES",
    "MAX_LIVE_OSAKA_TIMEOUT_S",
    "MAX_POLLS_CAP",
    "MAX_POLL_INTERVAL_S",
    "MIN_LIVE_OSAKA_TIMEOUT_S",
    "MIN_MONITOR_MAX_REQUESTS",
    "PARITY_SCOPE_CHOICES",
    "TOTAL_CALLS_PER_BLOCK",
    "WSTETH_POOLS_CALLS_PER_BLOCK",
    "LiveMonitorFault",
    "LiveOsakaDrillRunner",
    "build_arg_parser",
    "execute_cli",
    "fetch_latest_block_number_budgeted",
    "main",
    "parse_csv_nonneg_int_list",
    "resolve_live_osaka_anvil_backend",
    "write_exclusive_canonical_json",
    "write_exclusive_markdown",
]


if __name__ == "__main__":
    raise SystemExit(main())
