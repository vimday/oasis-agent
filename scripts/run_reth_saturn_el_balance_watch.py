#!/usr/bin/env python3
"""Read-only 2-call (USD 0) Execution-Layer Saturn-1 Megapool Balance & DepositPool Surge Watcher.

Supports TWO clean, mutually exclusive, observation-only modes:

1. **Offline snapshot mode** (0 RPC, ``rpc_cost_usd_micros: 0``):
   ``--baseline-exit-unlocks-json <wave49.json> --current-el-snapshot-json <snap.json>
   --output-json <out.json>`` (plus optional ``--unlock-watcher-json`` OR
   ``--unlock-calendar-json``, optional ``--prior-el-watch-json``, and optional ``--output-md``).
2. **Live 2-call USD 0 Mainnet EL probe mode** (strictly 2 free PublicNode JSON-RPC calls via the
   original SQLite ``RpcBudget`` ledger, zero retries on HTTP error/429,
   ``rpc_cost_usd_micros: 0``):
   ``--live-el --baseline-exit-unlocks-json <wave49.json> --ledger-path <sqlite>
   --output-json <out.json>``:
   - Request 1: ``eth_getBlockByNumber("latest", false)`` pins ``block_number``, ``block_hash``,
     ``parent_hash``, ``block_timestamp``, and ``base_fee_wei``.
   - Request 2: single ``eth_call`` at exact ``hex(block_number)`` to canonical Ethereum Mainnet
     ``Multicall3`` (``0xca11bde05977b3631167028862be2a173976ca11``) calling ``aggregate3`` with:
     ``getChainId()``, ``getBlockNumber()``, ``getLastBlockHash()``,
     ``RocketDepositPool.getBalance()`` (``0xdd3f50f8a6cafbe9b31a427582963f465e745af8``),
     ``RocketTokenRETH.getExchangeRate()`` (``0xae78736cd615f374d3085123a210448e74fc6393``), and
     ``Multicall3.getEthBalance(megapool)`` for EVERY tracked Saturn-1 Megapool.

Hard safety invariants:
- ZERO private keys, ZERO signing, ZERO broadcasts, ZERO paid RPC, NEVER reads ``.env``.
- 100% pure Python ``int`` accounting (ZERO ``float``, ZERO ``assert``, ZERO true-division ``/``).
- Original SQLite ``RpcBudget`` ledger reserved BEFORE every network I/O and never refunded;
  zero retries on HTTP 429, non-200 HTTP, JSON-RPC error, transport error, chain-ID mismatch,
  block-number drift, or reorg/parent-hash drift.
- Exclusive atomic output writes (``O_CREAT | O_EXCL | O_NOFOLLOW`` staging + ``os.link`` atomic
  publish; refuses symlinks, symlink ancestors, input/output aliasing, and pre-existing files).
- Permanently locks ``execution_eligible: false``, ``release_permitted: false``,
  ``promotion_evaluated: false``, ``counts_toward_direct_5bps_gate: false``,
  ``shadow_only: true``, ``observation_only: true``, and ``rpc_cost_usd_micros: 0``.
"""

import argparse
import os
import re
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

import httpx

# Keep the direct script entry point usable outside the repository working directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.fastpath.reth_saturn_el_balance_watch import (
    ALLOWED_EL_RPC_METHODS,
    CAPTURE_MODE_LIVE_EL_PROBE,
    CAPTURE_MODE_OFFLINE_SNAPSHOT,
    CHAIN_ID,
    DEFAULT_CL_APPROACHING_WINDOW_S,
    DEFAULT_CREDIT_ALERT_THRESHOLD_WEI,
    DEFAULT_DEPOSIT_POOL_SURGE_THRESHOLD_WEI,
    DEFAULT_EARLY_UNLOCK_TRIGGER_THRESHOLD_WEI,
    LIVE_EL_EXPECTED_REQUESTS,
    LIVE_EL_ROCKET_STORAGE_EXPECTED_REQUESTS,
    MAX_CL_APPROACHING_WINDOW_S,
    MAX_LIVE_EL_REQUESTS,
    MAX_THRESHOLD_WEI,
    MIN_LIVE_EL_REQUESTS,
    MULTICALL3_ADDRESS,
    RETH_TOKEN_ADDRESS,
    ROCKET_DEPOSIT_POOL_ADDRESS,
    ROCKET_DEPOSIT_POOL_KEY_BYTES32,
    ROCKET_DEPOSIT_POOL_KEY_HEX,
    ROCKET_STORAGE_ADDRESS,
    ElMulticallDecodeError,
    StrictJsonError,
    build_el_watch_multicall3_calls,
    build_saturn_el_balance_watch_report,
    decode_aggregate3_return,
    decode_el_watch_multicall3_results,
    decode_live_el_watch_multicall3_with_burnable_collateral,
    decode_rocket_storage_get_address_return,
    encode_aggregate3_calldata,
    encode_live_el_watch_multicall3_with_burnable_collateral,
    encode_rocket_storage_get_address_calldata,
    render_saturn_el_balance_watch_markdown,
    strict_json_loads,
    verify_saturn_el_balance_watch_report,
)
from oasis_agent.fastpath.reth_saturn_unlock_calendar import (
    ZERO_HASH32,
    verify_saturn_exit_unlock_input,
    verify_saturn_unlock_calendar_report,
)
from oasis_agent.fastpath.reth_saturn_unlock_watcher import (
    verify_saturn_unlock_watcher_report,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc import reth_public
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget

DEFAULT_RPC_URL: Final[str] = "https://ethereum-rpc.publicnode.com"
SOURCE_ALIAS: Final[str] = "publicnode"
DEFAULT_MAX_REQUESTS: Final[int] = 4
DEFAULT_MIN_INTERVAL_MS: Final[int] = 100
MAX_MIN_INTERVAL_MS: Final[int] = 60_000
DEFAULT_HTTP_TIMEOUT_S: Final[int] = 30
MIN_HTTP_TIMEOUT_S: Final[int] = 1
MAX_HTTP_TIMEOUT_S: Final[int] = 300
MAX_RESPONSE_BYTES: Final[int] = 16 * 1024 * 1024
MAX_INPUT_FILE_BYTES: Final[int] = 32 * 1024 * 1024
_EXCLUSIVE_STAGE_ATTEMPTS: Final[int] = 16

_QTY_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{1,64}$")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{64}$")

HttpPost = reth_public.HttpPost
validate_rpc_url = reth_public.validate_rpc_url


class MalformedRpcResponse(ValueError):
    """A JSON-RPC provider response failed structural or semantic validation."""


class LiveElWatchFault(RuntimeError):
    """Single-shot fail-closed stop condition during live 2-call Mainnet EL watch probe."""

    def __init__(
        self,
        stage: str,
        error_type: str,
        detail: str,
        *,
        requests_used: int = 0,
        evidence: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        super().__init__(f"{stage}: {error_type}: {detail}")
        self.stage = stage
        self.error_type = error_type
        self.detail = detail
        self.requests_used = requests_used
        self.evidence = [dict(item) for item in evidence]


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


def redact_rpc_url(url: str) -> str:
    """Validate and redact an HTTPS RPC URL so path tokens cannot leak into provenance."""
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
    """Atomically write bytes using O_CREAT | O_EXCL | O_NOFOLLOW staging + os.link publish."""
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
        candidate = parent.joinpath(f".tmp-saturn-el-watch-{nonce}{suffix}")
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


# ---------------------------------------------------------------------------
# Strict header parsing & original-ledger 2-call JSON-RPC transport
# ---------------------------------------------------------------------------


def _parse_hex_qty(value: object, label: str) -> int:
    if type(value) is not str or _QTY_RE.fullmatch(value) is None:
        raise MalformedRpcResponse(f"{label} must be a hex quantity")
    return int(value, 16)


def _parse_hash32(value: object, label: str) -> str:
    if type(value) is not str or _HASH32_RE.fullmatch(value) is None:
        raise MalformedRpcResponse(f"{label} must be a 32-byte hex string")
    return value.lower()


def decode_block_header(raw: object) -> dict[str, Any]:
    """Strictly decode an ``eth_getBlockByNumber("latest", false)`` response object."""
    if not isinstance(raw, dict):
        raise MalformedRpcResponse("block header must be a JSON object")
    number = _parse_hex_qty(raw.get("number"), "block.number")
    if number < 1:
        raise MalformedRpcResponse("block.number must be >= 1")
    block_hash = _parse_hash32(raw.get("hash"), "block.hash")
    parent_hash = _parse_hash32(raw.get("parentHash"), "block.parentHash")
    if block_hash == ZERO_HASH32 or parent_hash == ZERO_HASH32:
        raise MalformedRpcResponse("block.hash and block.parentHash must be non-zero")
    timestamp = _parse_hex_qty(raw.get("timestamp"), "block.timestamp")
    if timestamp < 1:
        raise MalformedRpcResponse("block.timestamp must be >= 1")
    base_fee_wei = _parse_hex_qty(raw.get("baseFeePerGas"), "block.baseFeePerGas")
    return {
        "block_number": number,
        "block_hash": block_hash,
        "parent_hash": parent_hash,
        "block_timestamp": timestamp,
        "base_fee_wei": base_fee_wei,
    }


def _prepare_ledger(*, ledger_path: Path, policy: BudgetPolicy) -> None:
    _reject_symlink_ancestors(ledger_path, "--ledger-path")
    if ledger_path.is_symlink():
        raise ValueError(f"refusing symlink ledger: {ledger_path}")
    if ledger_path.exists():
        if not ledger_path.is_file():
            raise ValueError(f"ledger path is not a regular file: {ledger_path}")
        with RpcBudget(ledger_path, (policy,), require_existing=True):
            pass
    else:
        parent = ledger_path.parent
        if not parent.exists():
            parent.mkdir(parents=True, exist_ok=True)
        _reject_symlink_ancestors(parent, "ledger parent")
        with RpcBudget(ledger_path, (policy,)):
            pass


class _ElWatchRpc:
    """Original-ledger bounded JSON-RPC lane with zero retries and SHA-256 provenance."""

    def __init__(
        self,
        ledger_path: Path,
        url: str,
        policy: BudgetPolicy,
        http_post: HttpPost,
        clock: Callable[[], int],
        sleep_ms: Callable[[int], None],
    ) -> None:
        self.ledger_path = ledger_path
        self.url = url
        self.policies = (policy,)
        self.http_post = http_post
        self.clock = clock
        self.sleep_ms = sleep_ms
        self.count = 0
        self.evidence: list[dict[str, Any]] = []

    def remaining_on_ledger(self) -> int:
        with RpcBudget(self.ledger_path, self.policies, read_only=True) as budget:
            used = budget.counts()[SOURCE_ALIAS]
        return self.policies[0].max_requests - used

    def require_headroom(self, stage: str, needed_rpcs: int) -> None:
        remaining = self.remaining_on_ledger()
        if remaining < needed_rpcs:
            raise LiveElWatchFault(
                stage,
                "BudgetRefused",
                f"remaining ledger quota ({remaining}) below required ({needed_rpcs})",
                requests_used=self.count,
                evidence=self.evidence,
            )

    def call(self, stage: str, method: str, params: list[object]) -> object:
        if method not in ALLOWED_EL_RPC_METHODS:
            raise LiveElWatchFault(
                stage,
                "MethodNotAllowed",
                method,
                requests_used=self.count,
                evidence=self.evidence,
            )
        try:
            while True:
                with RpcBudget(self.ledger_path, self.policies, require_existing=True) as budget:
                    wait = budget.reserve_now(SOURCE_ALIAS, clock=self.clock)
                if not wait:
                    break
                self.sleep_ms(wait)
        except ValueError as exc:
            raise LiveElWatchFault(
                stage,
                "BudgetRefused",
                str(exc),
                requests_used=self.count,
                evidence=self.evidence,
            ) from exc

        self.count += 1
        call_id = self.count
        body = canonical_json({"jsonrpc": "2.0", "id": call_id, "method": method, "params": params})
        status = 0
        raw = b""
        transport_error: Exception | None = None
        try:
            status, raw = self.http_post(self.url, body)
        except (httpx.HTTPError, OSError, MalformedRpcResponse) as exc:
            transport_error = exc

        self.evidence.append(
            {
                "id": call_id,
                "stage": stage,
                "method": method,
                "status_code": status,
                "request_sha256": sha256_hex(body),
                "response_sha256": sha256_hex(raw),
            }
        )

        if transport_error is not None:
            raise LiveElWatchFault(
                stage,
                "TransportError",
                type(transport_error).__name__,
                requests_used=self.count,
                evidence=self.evidence,
            )
        if status == 429:
            raise LiveElWatchFault(
                stage,
                "RateLimited",
                "HTTP 429",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if status != 200:
            raise LiveElWatchFault(
                stage,
                "HttpStatus",
                f"HTTP {status}",
                requests_used=self.count,
                evidence=self.evidence,
            )

        try:
            envelope = strict_json_loads(raw)
        except StrictJsonError as exc:
            raise LiveElWatchFault(
                stage,
                "MalformedResponse",
                str(exc),
                requests_used=self.count,
                evidence=self.evidence,
            ) from exc

        if not isinstance(envelope, dict) or envelope.get("jsonrpc") != "2.0":
            raise LiveElWatchFault(
                stage,
                "MalformedResponse",
                "not a JSON-RPC 2.0 object",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if envelope.get("id") != call_id:
            raise LiveElWatchFault(
                stage,
                "MalformedResponse",
                "JSON-RPC id mismatch",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if "error" in envelope:
            err = envelope["error"]
            code = err.get("code") if isinstance(err, dict) else None
            raise LiveElWatchFault(
                stage,
                "JsonRpcError",
                f"code {code!r}",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if "result" not in envelope:
            raise LiveElWatchFault(
                stage,
                "MalformedResponse",
                "missing result",
                requests_used=self.count,
                evidence=self.evidence,
            )
        return envelope["result"]


def probe_live_el_snapshot(
    *,
    megapool_addresses: Sequence[str],
    ledger_path: Path,
    rpc_url: str = DEFAULT_RPC_URL,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    min_interval_ms: int = DEFAULT_MIN_INTERVAL_MS,
    http_timeout_s: int = DEFAULT_HTTP_TIMEOUT_S,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] | None = None,
    sleep_ms: Callable[[int], None] | None = None,
    resolve_rocket_storage: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    """Capture a pinned Mainnet EL snapshot in 2 calls (legacy) or 3 calls (RocketStorage)."""
    if type(resolve_rocket_storage) is not bool:
        raise TypeError("resolve_rocket_storage must be a strict bool")
    redacted_url = redact_rpc_url(rpc_url)
    if not (MIN_LIVE_EL_REQUESTS <= max_requests <= MAX_LIVE_EL_REQUESTS):
        raise ValueError(
            f"max_requests must be in {MIN_LIVE_EL_REQUESTS}..{MAX_LIVE_EL_REQUESTS}, "
            f"got {max_requests}"
        )
    if not (0 <= min_interval_ms <= MAX_MIN_INTERVAL_MS):
        raise ValueError(f"min_interval_ms must be in 0..{MAX_MIN_INTERVAL_MS}")
    if not (MIN_HTTP_TIMEOUT_S <= http_timeout_s <= MAX_HTTP_TIMEOUT_S):
        raise ValueError(f"http_timeout_s must be in {MIN_HTTP_TIMEOUT_S}..{MAX_HTTP_TIMEOUT_S}")

    sorted_addrs, subcalls = build_el_watch_multicall3_calls(megapool_addresses)
    needed_requests = (
        LIVE_EL_ROCKET_STORAGE_EXPECTED_REQUESTS
        if resolve_rocket_storage
        else LIVE_EL_EXPECTED_REQUESTS
    )
    policy = BudgetPolicy(
        source=SOURCE_ALIAS,
        max_requests=max_requests,
        min_interval_ms=min_interval_ms,
    )
    _prepare_ledger(ledger_path=ledger_path, policy=policy)

    effective_clock = _wall_ms if clock is None else clock
    effective_sleep = (
        sleep_ms
        if sleep_ms is not None
        else (_noop_sleep_ms if http_post is not None else _sleep_ms)
    )

    def _execute(post_fn: HttpPost) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
        rpc = _ElWatchRpc(
            ledger_path=ledger_path,
            url=rpc_url,
            policy=policy,
            http_post=post_fn,
            clock=effective_clock,
            sleep_ms=effective_sleep,
        )
        # Preflight check before any network I/O: require headroom for all calls.
        rpc.require_headroom("preflight", needed_requests)

        # Request 1: pin latest block header.
        raw_header = rpc.call("header", "eth_getBlockByNumber", ["latest", False])
        try:
            header = decode_block_header(raw_header)
        except MalformedRpcResponse as exc:
            raise LiveElWatchFault(
                "header",
                "MalformedResponse",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc

        block_number = int(header["block_number"])
        block_hex = hex(block_number)

        if resolve_rocket_storage:
            # Request 2: resolve active rocketDepositPool via RocketStorage at exact block_hex.
            rs_calldata = encode_rocket_storage_get_address_calldata(
                ROCKET_DEPOSIT_POOL_KEY_BYTES32
            )
            raw_dp_addr = rpc.call(
                "rocket_storage_deposit_pool",
                "eth_call",
                [{"to": ROCKET_STORAGE_ADDRESS, "data": rs_calldata}, block_hex],
            )
            try:
                resolved_dp = decode_rocket_storage_get_address_return(
                    raw_dp_addr, "RocketStorage.getAddress(rocketDepositPool)"
                )
            except ElMulticallDecodeError as exc:
                raise LiveElWatchFault(
                    "rocket_storage_deposit_pool",
                    "RocketStorageDecodeError",
                    str(exc),
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                ) from exc

            # Request 3: single pinned Multicall3.aggregate3 call with burnable collateral audit.
            mc_calldata = encode_live_el_watch_multicall3_with_burnable_collateral(
                sorted_addrs,
                resolved_deposit_pool_address=resolved_dp,
            )
            raw_mc = rpc.call(
                "multicall3_el_state",
                "eth_call",
                [{"to": MULTICALL3_ADDRESS, "data": mc_calldata}, block_hex],
            )
            try:
                decoded_audit = decode_live_el_watch_multicall3_with_burnable_collateral(
                    raw_mc,
                    megapool_addresses=sorted_addrs,
                    resolved_deposit_pool_address=resolved_dp,
                    expected_block_number=block_number,
                    expected_parent_hash=str(header["parent_hash"]),
                )
            except ElMulticallDecodeError as exc:
                raise LiveElWatchFault(
                    "multicall3_el_state",
                    "MulticallDecodeError",
                    str(exc),
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                ) from exc

            audit_node_bal = decoded_audit["deposit_pool_node_balance_wei"]
            audit_legacy_exc = decoded_audit["legacy_deposit_pool_excess_balance_wei"]
            snapshot_enriched: dict[str, Any] = {
                "chain_id": CHAIN_ID,
                "block_number": block_number,
                "block_hash": str(header["block_hash"]),
                "parent_hash": str(header["parent_hash"]),
                "block_timestamp": int(header["block_timestamp"]),
                "base_fee_wei": str(header["base_fee_wei"]),
                "deposit_pool_address": resolved_dp,
                "reth_token_address": RETH_TOKEN_ADDRESS,
                "multicall3_address": MULTICALL3_ADDRESS,
                "deposit_pool_balance_wei": str(decoded_audit["deposit_pool_balance_wei"]),
                "deposit_pool_excess_wei": str(decoded_audit["deposit_pool_excess_balance_wei"]),
                "reth_exchange_rate_wad": str(decoded_audit["reth_exchange_rate_wad"]),
                "megapool_balances_wei": {
                    addr: str(bal) for addr, bal in decoded_audit["megapool_balances_wei"].items()
                },
                "burnable_collateral_audit": {
                    "rocket_storage_address": ROCKET_STORAGE_ADDRESS,
                    "rocket_deposit_pool_key_bytes32": ROCKET_DEPOSIT_POOL_KEY_HEX,
                    "resolved_deposit_pool_address": resolved_dp,
                    "legacy_deposit_pool_address": ROCKET_DEPOSIT_POOL_ADDRESS,
                    "reth_token_address": RETH_TOKEN_ADDRESS,
                    "deposit_pool_balance_wei": str(decoded_audit["deposit_pool_balance_wei"]),
                    "deposit_pool_excess_balance_wei": str(
                        decoded_audit["deposit_pool_excess_balance_wei"]
                    ),
                    "deposit_pool_node_balance_wei": (
                        None if audit_node_bal is None else str(audit_node_bal)
                    ),
                    "reth_contract_eth_balance_wei": str(
                        decoded_audit["reth_contract_eth_balance_wei"]
                    ),
                    "reth_total_collateral_wei": str(decoded_audit["reth_total_collateral_wei"]),
                    "legacy_deposit_pool_excess_balance_wei": (
                        None if audit_legacy_exc is None else str(audit_legacy_exc)
                    ),
                },
            }
            return snapshot_enriched, rpc.evidence, redacted_url

        calldata = encode_aggregate3_calldata(subcalls)

        # Request 2 (legacy default): single pinned Multicall3.aggregate3 call at hex(block_number).
        raw_mc = rpc.call(
            "multicall3_el_state",
            "eth_call",
            [{"to": MULTICALL3_ADDRESS, "data": calldata}, block_hex],
        )
        try:
            mc_items = decode_aggregate3_return(raw_mc, len(subcalls))
            decoded = decode_el_watch_multicall3_results(
                mc_items,
                megapool_addresses=sorted_addrs,
                expected_block_number=block_number,
                expected_parent_hash=str(header["parent_hash"]),
            )
        except ElMulticallDecodeError as exc:
            raise LiveElWatchFault(
                "multicall3_el_state",
                "MulticallDecodeError",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc

        snapshot: dict[str, Any] = {
            "chain_id": CHAIN_ID,
            "block_number": block_number,
            "block_hash": str(header["block_hash"]),
            "parent_hash": str(header["parent_hash"]),
            "block_timestamp": int(header["block_timestamp"]),
            "base_fee_wei": str(header["base_fee_wei"]),
            "deposit_pool_address": ROCKET_DEPOSIT_POOL_ADDRESS,
            "reth_token_address": RETH_TOKEN_ADDRESS,
            "multicall3_address": MULTICALL3_ADDRESS,
            "deposit_pool_balance_wei": str(decoded["deposit_pool_balance_wei"]),
            "reth_exchange_rate_wad": str(decoded["reth_exchange_rate_wad"]),
            "megapool_balances_wei": {
                addr: str(bal) for addr, bal in decoded["megapool_balances_wei"].items()
            },
        }
        return snapshot, rpc.evidence, redacted_url

    if http_post is not None:
        return _execute(http_post)

    with httpx.Client(timeout=http_timeout_s) as client:
        bounded = reth_public.bounded_post(client, MAX_RESPONSE_BYTES, MalformedRpcResponse)
        return _execute(bounded)


# ---------------------------------------------------------------------------
# CLI argument parsing & execution
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only Execution-Layer Saturn-1 Megapool Balance & DepositPool Surge Joint "
            "Watcher (oasis.reth-saturn-el-balance-watch.v1)."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--baseline-exit-unlocks-json",
        type=Path,
        required=True,
        help="Path to sealed Wave 49 oasis.reth-saturn-exit-unlock-probe.v1 JSON report.",
    )
    # Mode 1: Offline snapshot mode (0 RPC).
    parser.add_argument(
        "--current-el-snapshot-json",
        type=Path,
        default=None,
        help="Offline mode: path to pinned Execution-Layer balance snapshot JSON.",
    )
    # Mode 2: Live 2-call USD 0 Mainnet EL probe mode.
    parser.add_argument(
        "--live-el",
        action="store_true",
        default=False,
        help=(
            "Live 2-call USD 0 Mainnet EL probe mode: eth_getBlockByNumber('latest', false) + "
            "single pinned Multicall3.aggregate3 call via original SQLite RpcBudget ledger."
        ),
    )
    parser.add_argument(
        "--resolve-rocket-storage",
        action="store_true",
        default=False,
        help=(
            "Live mode opt-in (3 free RPC calls): dynamically resolve active rocketDepositPool "
            "via RocketStorage and include burnable_collateral_audit in the snapshot & report."
        ),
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
        default=DEFAULT_MAX_REQUESTS,
        help=(
            f"Live mode: strict RPC request cap ({MIN_LIVE_EL_REQUESTS}..{MAX_LIVE_EL_REQUESTS}, "
            f"default: {DEFAULT_MAX_REQUESTS})."
        ),
    )
    parser.add_argument(
        "--min-interval-ms",
        type=_nonneg_int_arg,
        default=DEFAULT_MIN_INTERVAL_MS,
        help=(
            f"Live mode: minimum integer ms between requests "
            f"(0..{MAX_MIN_INTERVAL_MS}, default: {DEFAULT_MIN_INTERVAL_MS})."
        ),
    )
    parser.add_argument(
        "--http-timeout-s",
        type=_pos_int_arg,
        default=DEFAULT_HTTP_TIMEOUT_S,
        help=(
            f"Live mode: HTTP timeout in seconds "
            f"({MIN_HTTP_TIMEOUT_S}..{MAX_HTTP_TIMEOUT_S}, default: {DEFAULT_HTTP_TIMEOUT_S})."
        ),
    )
    parser.add_argument(
        "--output-snapshot-json",
        type=Path,
        default=None,
        help="Live mode: optional new output path to save the captured pinned EL snapshot JSON.",
    )
    # Optional CL join & multi-tick prior EL watch.
    parser.add_argument(
        "--unlock-watcher-json",
        type=Path,
        default=None,
        help="Optional sealed Wave 54 oasis.reth-saturn-unlock-watcher.v1 JSON for CL join.",
    )
    parser.add_argument(
        "--unlock-calendar-json",
        type=Path,
        default=None,
        help="Optional sealed Wave 51 oasis.reth-saturn-unlock-calendar.v1 JSON for CL join.",
    )
    parser.add_argument(
        "--allow-independent-cl-snapshot",
        action="store_true",
        default=False,
        help="Allow joining a CL watcher/calendar not linked to the exact baseline_exit_unlocks.",
    )
    parser.add_argument(
        "--prior-el-watch-json",
        type=Path,
        default=None,
        help="Optional prior sealed oasis.reth-saturn-el-balance-watch.v1 JSON for tick deltas.",
    )
    # Optional baseline scalars & threshold overrides (pure integer).
    parser.add_argument(
        "--baseline-deposit-pool-balance-wei",
        type=_nonneg_int_arg,
        default=None,
        help="Optional baseline RocketDepositPool balance in wei for baseline-to-current delta.",
    )
    parser.add_argument(
        "--baseline-deposit-pool-excess-wei",
        type=_nonneg_int_arg,
        default=None,
        help="Optional baseline RocketDepositPool excess balance in wei.",
    )
    parser.add_argument(
        "--baseline-reth-exchange-rate-wad",
        type=_pos_int_arg,
        default=None,
        help="Optional baseline rETH exchange rate in WAD (1e18) for rate delta tracking.",
    )
    parser.add_argument(
        "--credit-alert-threshold-wei",
        type=_pos_int_arg,
        default=DEFAULT_CREDIT_ALERT_THRESHOLD_WEI,
        help=(
            "Per-Megapool credit/distribution threshold in wei "
            f"(default: {DEFAULT_CREDIT_ALERT_THRESHOLD_WEI})."
        ),
    )
    parser.add_argument(
        "--deposit-pool-surge-threshold-wei",
        type=_pos_int_arg,
        default=DEFAULT_DEPOSIT_POOL_SURGE_THRESHOLD_WEI,
        help=(
            f"RocketDepositPool surge threshold in wei "
            f"(default: {DEFAULT_DEPOSIT_POOL_SURGE_THRESHOLD_WEI})."
        ),
    )
    parser.add_argument(
        "--early-unlock-trigger-threshold-wei",
        type=_pos_int_arg,
        default=DEFAULT_EARLY_UNLOCK_TRIGGER_THRESHOLD_WEI,
        help=(
            f"Early unlock shadow trigger threshold in wei "
            f"(default: {DEFAULT_EARLY_UNLOCK_TRIGGER_THRESHOLD_WEI})."
        ),
    )
    parser.add_argument(
        "--cl-approaching-window-s",
        type=_nonneg_int_arg,
        default=DEFAULT_CL_APPROACHING_WINDOW_S,
        help=(
            f"CL approaching window threshold in seconds "
            f"(0..{MAX_CL_APPROACHING_WINDOW_S}, default: {DEFAULT_CL_APPROACHING_WINDOW_S})."
        ),
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        required=True,
        help="New output path for sealed canonical JSON EL watch report (refuses overwrites).",
    )
    parser.add_argument(
        "--output-md",
        type=Path,
        default=None,
        help="Optional new output path for deterministic zero-float Markdown watch report.",
    )
    return parser


def _validate_mode_and_paths(args: argparse.Namespace) -> bool:
    """Validate mutually exclusive modes, bounds, and preflight all outputs before any I/O."""
    is_live = bool(args.live_el)
    has_snapshot = args.current_el_snapshot_json is not None

    if is_live and has_snapshot:
        raise ValueError("cannot combine --live-el with --current-el-snapshot-json")
    if not is_live and not has_snapshot:
        raise ValueError(
            "must specify either --current-el-snapshot-json (offline) or --live-el (live 2-call)"
        )
    if args.unlock_watcher_json is not None and args.unlock_calendar_json is not None:
        raise ValueError("cannot combine --unlock-watcher-json with --unlock-calendar-json")

    for label, val in (
        ("--credit-alert-threshold-wei", int(args.credit_alert_threshold_wei)),
        ("--deposit-pool-surge-threshold-wei", int(args.deposit_pool_surge_threshold_wei)),
        ("--early-unlock-trigger-threshold-wei", int(args.early_unlock_trigger_threshold_wei)),
    ):
        if not (1 <= val <= MAX_THRESHOLD_WEI):
            raise ValueError(f"{label} must be in 1..{MAX_THRESHOLD_WEI}, got {val}")
    if int(args.credit_alert_threshold_wei) > int(args.early_unlock_trigger_threshold_wei):
        raise ValueError(
            "--credit-alert-threshold-wei cannot exceed --early-unlock-trigger-threshold-wei"
        )
    if not (0 <= int(args.cl_approaching_window_s) <= MAX_CL_APPROACHING_WINDOW_S):
        raise ValueError(f"--cl-approaching-window-s must be in 0..{MAX_CL_APPROACHING_WINDOW_S}")

    input_paths: set[Path] = {args.baseline_exit_unlocks_json.resolve(strict=False)}
    if args.unlock_watcher_json is not None:
        input_paths.add(args.unlock_watcher_json.resolve(strict=False))
    if args.unlock_calendar_json is not None:
        input_paths.add(args.unlock_calendar_json.resolve(strict=False))
    if args.prior_el_watch_json is not None:
        input_paths.add(args.prior_el_watch_json.resolve(strict=False))

    output_paths: list[tuple[Path, str]] = [(args.output_json, "--output-json")]
    if args.output_md is not None:
        output_paths.append((args.output_md, "--output-md"))

    if is_live:
        if args.ledger_path is None:
            raise ValueError("--live-el requires --ledger-path")
        if not (MIN_LIVE_EL_REQUESTS <= int(args.max_requests) <= MAX_LIVE_EL_REQUESTS):
            raise ValueError(
                f"--max-requests must be in {MIN_LIVE_EL_REQUESTS}..{MAX_LIVE_EL_REQUESTS}, "
                f"got {args.max_requests}"
            )
        if not (0 <= int(args.min_interval_ms) <= MAX_MIN_INTERVAL_MS):
            raise ValueError(f"--min-interval-ms must be in 0..{MAX_MIN_INTERVAL_MS}")
        if not (MIN_HTTP_TIMEOUT_S <= int(args.http_timeout_s) <= MAX_HTTP_TIMEOUT_S):
            raise ValueError(
                f"--http-timeout-s must be in {MIN_HTTP_TIMEOUT_S}..{MAX_HTTP_TIMEOUT_S}"
            )
        redact_rpc_url(str(args.rpc_url))
        _reject_symlink_ancestors(args.ledger_path, "--ledger-path")
        input_paths.add(args.ledger_path.resolve(strict=False))
        if args.output_snapshot_json is not None:
            output_paths.append((args.output_snapshot_json, "--output-snapshot-json"))
    else:
        if (
            args.ledger_path is not None
            or args.output_snapshot_json is not None
            or bool(args.resolve_rocket_storage)
        ):
            raise ValueError(
                "--ledger-path, --output-snapshot-json, and --resolve-rocket-storage are only "
                "valid with --live-el"
            )
        input_paths.add(args.current_el_snapshot_json.resolve(strict=False))

    seen_outputs: set[Path] = set()
    for out_path, label in output_paths:
        _preflight_exclusive_output(out_path, label)
        resolved = out_path.resolve(strict=False)
        if resolved in input_paths:
            raise ValueError(f"{label} must differ from all input and ledger paths")
        if resolved in seen_outputs:
            raise ValueError(f"{label} collides with another output path: {out_path}")
        seen_outputs.add(resolved)

    return is_live


def execute_cli(
    args: argparse.Namespace,
    *,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] | None = None,
    sleep_ms: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    """Validate inputs, run offline or live 2-call Mainnet EL probe, verify, and write outputs."""
    is_live = _validate_mode_and_paths(args)

    baseline_doc, baseline_file_sha = _load_strict_regular_json(
        args.baseline_exit_unlocks_json, "--baseline-exit-unlocks-json"
    )
    if not verify_saturn_exit_unlock_input(baseline_doc):
        raise ValueError("--baseline-exit-unlocks-json failed fail-closed exit-unlock verification")

    watcher_doc: Mapping[str, Any] | None = None
    calendar_doc: Mapping[str, Any] | None = None
    cl_file_sha: str | None = None
    if args.unlock_watcher_json is not None:
        watcher_doc, cl_file_sha = _load_strict_regular_json(
            args.unlock_watcher_json, "--unlock-watcher-json"
        )
        if not verify_saturn_unlock_watcher_report(watcher_doc):
            raise ValueError("--unlock-watcher-json failed fail-closed watcher verification")
    elif args.unlock_calendar_json is not None:
        calendar_doc, cl_file_sha = _load_strict_regular_json(
            args.unlock_calendar_json, "--unlock-calendar-json"
        )
        if not verify_saturn_unlock_calendar_report(calendar_doc):
            raise ValueError("--unlock-calendar-json failed fail-closed calendar verification")

    prior_doc: Mapping[str, Any] | None = None
    prior_file_sha: str | None = None
    if args.prior_el_watch_json is not None:
        prior_doc, prior_file_sha = _load_strict_regular_json(
            args.prior_el_watch_json, "--prior-el-watch-json"
        )
        if not verify_saturn_el_balance_watch_report(prior_doc):
            raise ValueError("--prior-el-watch-json failed fail-closed EL watch verification")

    snapshot_file_sha: str | None = None
    snapshot_doc: Mapping[str, Any]
    rpc_evidence: list[dict[str, Any]] = []
    redacted_url: str | None = None

    if is_live:
        tracked_addrs = [str(row["address"]) for row in baseline_doc["watched_megapools"]]
        snapshot_doc, rpc_evidence, redacted_url = probe_live_el_snapshot(
            megapool_addresses=tracked_addrs,
            ledger_path=args.ledger_path,
            rpc_url=str(args.rpc_url),
            max_requests=int(args.max_requests),
            min_interval_ms=int(args.min_interval_ms),
            http_timeout_s=int(args.http_timeout_s),
            http_post=http_post,
            clock=clock,
            sleep_ms=sleep_ms,
            resolve_rocket_storage=bool(args.resolve_rocket_storage),
        )
        if args.output_snapshot_json is not None:
            snap_bytes = canonical_json(snapshot_doc) + b"\n"
            snapshot_file_sha = sha256_hex(snap_bytes)
        capture_mode = CAPTURE_MODE_LIVE_EL_PROBE
        requests_used = len(rpc_evidence)
    else:
        snapshot_doc, snapshot_file_sha = _load_strict_regular_json(
            args.current_el_snapshot_json, "--current-el-snapshot-json"
        )
        capture_mode = CAPTURE_MODE_OFFLINE_SNAPSHOT
        requests_used = 0

    report = build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=baseline_doc,
        current_el_snapshot=snapshot_doc,
        optional_unlock_watcher=watcher_doc,
        optional_unlock_calendar=calendar_doc,
        optional_prior_el_watch=prior_doc,
        baseline_deposit_pool_balance_wei=args.baseline_deposit_pool_balance_wei,
        baseline_deposit_pool_excess_wei=args.baseline_deposit_pool_excess_wei,
        baseline_reth_exchange_rate_wad=args.baseline_reth_exchange_rate_wad,
        credit_alert_threshold_wei=int(args.credit_alert_threshold_wei),
        deposit_pool_surge_threshold_wei=int(args.deposit_pool_surge_threshold_wei),
        early_unlock_trigger_threshold_wei=int(args.early_unlock_trigger_threshold_wei),
        cl_approaching_window_s=int(args.cl_approaching_window_s),
        allow_independent_cl_snapshot=bool(args.allow_independent_cl_snapshot),
        capture_mode=capture_mode,
        el_requests_used=requests_used,
        rpc_url_redacted=redacted_url,
        rpc_evidence=rpc_evidence,
        baseline_exit_unlocks_file_sha256=baseline_file_sha,
        current_el_snapshot_file_sha256=snapshot_file_sha,
        cl_source_file_sha256=cl_file_sha,
        prior_el_watch_file_sha256=prior_file_sha,
    )

    if not verify_saturn_el_balance_watch_report(report):
        raise RuntimeError("internal self-verification failed for Saturn EL balance watch report")

    md_content: str | None = (
        render_saturn_el_balance_watch_markdown(report) if args.output_md is not None else None
    )

    if is_live and args.output_snapshot_json is not None:
        _write_exclusive_bytes(
            args.output_snapshot_json,
            canonical_json(snapshot_doc) + b"\n",
            label="--output-snapshot-json",
            suffix=".json",
        )
    write_exclusive_canonical_json(args.output_json, report)
    if args.output_md is not None and md_content is not None:
        write_exclusive_markdown(args.output_md, md_content)
    return report


def main(
    argv: Sequence[str] | None = None,
    *,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] | None = None,
    sleep_ms: Callable[[int], None] | None = None,
) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        report = execute_cli(
            args,
            http_post=http_post,
            clock=clock,
            sleep_ms=sleep_ms,
        )
    except LiveElWatchFault as exc:
        print(f"el watch probe fault: {exc}", file=sys.stderr)
        return 1
    except (
        FileExistsError,
        FileNotFoundError,
        IsADirectoryError,
        OSError,
        StrictJsonError,
        ElMulticallDecodeError,
        ValueError,
        TypeError,
        RuntimeError,
    ) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    prov = report["provenance"]
    curr_el = report["current_el"]
    delta = report["el_delta"]
    summary = report["summary"]
    stdout_summary: dict[str, Any] = {
        "schema": report["schema"],
        "output_json": str(args.output_json),
        "output_md": None if args.output_md is None else str(args.output_md),
        "capture_mode": prov["capture_mode"],
        "el_requests_used": prov["el_requests_used"],
        "current_block_number": curr_el["block_number"],
        "block_delta": delta["block_delta"],
        "deposit_pool_balance_wei": summary["deposit_pool_balance_wei"],
        "deposit_pool_surge_detected": summary["deposit_pool_surge_detected"],
        "tracked_megapool_count": summary["tracked_megapool_count"],
        "credited_megapool_count": summary["credited_megapool_count"],
        "distributed_megapool_count": summary["distributed_megapool_count"],
        "early_pre_window_activity_count": summary["early_pre_window_activity_count"],
        "el_watch_verdict": report["el_watch_verdict"],
        "material_activity_detected": report["material_activity_detected"],
        "report_sha256": report["report_sha256"],
        "watch_binding_sha256": prov["watch_binding_sha256"],
        "rpc_cost_usd_micros": report["rpc_cost_usd_micros"],
        "shadow_only": report["shadow_only"],
        "observation_only": report["observation_only"],
        "execution_eligible": report["execution_eligible"],
        "release_permitted": report["release_permitted"],
        "promotion_evaluated": report["promotion_evaluated"],
        "counts_toward_direct_5bps_gate": report["counts_toward_direct_5bps_gate"],
    }
    if "burnable_collateral_audit" in report:
        audit = report["burnable_collateral_audit"]
        stdout_summary.update(
            {
                "resolved_deposit_pool_address": audit["resolved_deposit_pool_address"],
                "immediately_burnable_eth_wei": audit["immediately_burnable_eth_wei"],
                "deposit_pool_surge_is_queue_locked": audit["deposit_pool_surge_is_queue_locked"],
                "immediate_burnable_surge_detected": audit["immediate_burnable_surge_detected"],
                "legacy_stale_address_phantom_detected": (
                    audit["legacy_stale_address_phantom_detected"]
                ),
            }
        )
    print(canonical_json(stdout_summary).decode("utf-8"))
    return 0


__all__ = [
    "DEFAULT_HTTP_TIMEOUT_S",
    "DEFAULT_MAX_REQUESTS",
    "DEFAULT_MIN_INTERVAL_MS",
    "DEFAULT_RPC_URL",
    "MAX_HTTP_TIMEOUT_S",
    "MAX_INPUT_FILE_BYTES",
    "MAX_MIN_INTERVAL_MS",
    "MAX_RESPONSE_BYTES",
    "MIN_HTTP_TIMEOUT_S",
    "SOURCE_ALIAS",
    "LiveElWatchFault",
    "MalformedRpcResponse",
    "build_arg_parser",
    "decode_block_header",
    "execute_cli",
    "main",
    "probe_live_el_snapshot",
    "redact_rpc_url",
    "write_exclusive_canonical_json",
    "write_exclusive_markdown",
]


if __name__ == "__main__":
    raise SystemExit(main())
