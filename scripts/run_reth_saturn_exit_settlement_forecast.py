#!/usr/bin/env python3
"""Read-only 3-call (USD 0) Saturn-1 Megapool Exit-Settlement & Collateral-Buffer Forecaster CLI.

Supports TWO clean, mutually exclusive, observation-only modes:

1. **Offline snapshot replay mode** (0 RPC, ``rpc_cost_usd_micros: 0``):
   ``--offline-snapshot-json <snap.json> --output-json <out.json>`` (plus optional
   ``--from-joint-watch-json`` OR ``--from-unlock-calendar-json``, repeatable ``--megapool``,
   and optional ``--output-md``).
2. **Live 3-call USD 0 Mainnet EL probe mode** (strictly 3 free PublicNode JSON-RPC calls via the
   original SQLite ``RpcBudget`` ledger, zero retries on HTTP error/429,
   ``rpc_cost_usd_micros: 0``):
   ``--live-el --ledger-path <sqlite> --output-json <out.json>`` (with at least one Megapool source
   from ``--from-joint-watch-json``, ``--from-unlock-calendar-json``, or ``--megapool``):
   - Request 1: ``eth_getBlockByNumber("latest" | hex(block_number), false)`` pins
     ``block_number``, ``block_hash``, ``parent_hash``, ``block_timestamp``, and ``base_fee_wei``.
   - Request 2: pinned ``Multicall3.aggregate3`` Batch 1 resolving all 7 ``RocketStorage``
     contracts, ``deposit.pool.requested.total``, ``RocketTokenRETH`` supply/rate/collateral,
     and 7 on-chain fields for every tracked Saturn-1 Megapool.
   - Request 3: pinned ``Multicall3.aggregate3`` Batch 2 querying the dynamically resolved
     ``RocketDepositPool``, ``RocketMinipoolQueue``, ``RocketDAOProtocolSettingsNetwork``,
     ``RocketDAOProtocolSettingsMegapool``, ``RocketDAOProtocolSettingsDeposit``, and
     ``RocketTokenRETH.getEthValue(totalSupply)``, enforcing 0-wei collateral conservation and
     0-wei DepositPool excess identity fail-closed.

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

from oasis_agent.fastpath.reth_saturn_exit_settlement import (
    ALLOWED_FORECAST_RPC_METHODS,
    CAPTURE_MODE_LIVE_EL_PROBE,
    CAPTURE_MODE_OFFLINE_SNAPSHOT,
    CHAIN_ID,
    LIVE_FORECAST_EXPECTED_REQUESTS,
    MAX_LIVE_FORECAST_REQUESTS,
    MIN_LIVE_FORECAST_REQUESTS,
    MULTICALL3_ADDRESS,
    ElMulticallDecodeError,
    StrictJsonError,
    build_saturn_exit_settlement_forecast_report,
    decode_exit_settlement_batch1_result,
    decode_exit_settlement_batch2_result,
    encode_exit_settlement_batch1_calldata,
    encode_exit_settlement_batch2_calldata,
    render_saturn_exit_settlement_forecast_markdown,
    strict_json_loads,
    verify_saturn_exit_settlement_forecast_report,
)
from oasis_agent.fastpath.reth_saturn_joint_watch import verify_saturn_joint_watch_report
from oasis_agent.fastpath.reth_saturn_unlock_calendar import (
    MAX_TRACKED_MEGAPOOLS,
    ZERO_ADDRESS,
    ZERO_HASH32,
    verify_saturn_unlock_calendar_report,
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
_HEX_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{40}$")

HttpPost = reth_public.HttpPost
validate_rpc_url = reth_public.validate_rpc_url


class MalformedRpcResponse(ValueError):
    """A JSON-RPC provider response failed structural or semantic validation."""


class LiveForecastFault(RuntimeError):
    """Single-shot fail-closed stop condition during live 3-call exit-settlement probe."""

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


def _megapool_addr_arg(text: str) -> str:
    if _HEX_ADDR_RE.fullmatch(text) is None:
        raise argparse.ArgumentTypeError(f"expected 20-byte 0x hex address, got {text!r}")
    lowered = text.lower()
    if lowered == ZERO_ADDRESS:
        raise argparse.ArgumentTypeError("megapool address cannot be the zero address")
    return lowered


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
        candidate = parent.joinpath(f".tmp-saturn-exit-forecast-{nonce}{suffix}")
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
# Strict block header decoding & original-ledger 3-call JSON-RPC transport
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
    """Strictly decode an ``eth_getBlockByNumber`` response object."""
    if not isinstance(raw, dict):
        raise MalformedRpcResponse("block header must be a JSON object")
    number = _parse_hex_qty(raw.get("number"), "block.number")
    if number < 1:
        raise MalformedRpcResponse("block.number must be >= 1")
    block_hash = _parse_hash32(raw.get("hash"), "block.hash")
    parent_hash = _parse_hash32(raw.get("parentHash"), "block.parentHash")
    if block_hash == ZERO_HASH32 or parent_hash == ZERO_HASH32:
        raise MalformedRpcResponse("block.hash and block.parentHash must be non-zero")
    if block_hash == parent_hash:
        raise MalformedRpcResponse("block.hash cannot equal block.parentHash")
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


class _ForecastRpc:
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
            raise LiveForecastFault(
                stage,
                "BudgetRefused",
                f"remaining ledger quota ({remaining}) below required ({needed_rpcs})",
                requests_used=self.count,
                evidence=self.evidence,
            )

    def call(self, stage: str, method: str, params: list[object]) -> object:
        if method not in ALLOWED_FORECAST_RPC_METHODS:
            raise LiveForecastFault(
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
            raise LiveForecastFault(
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
            raise LiveForecastFault(
                stage,
                "TransportError",
                type(transport_error).__name__,
                requests_used=self.count,
                evidence=self.evidence,
            )
        if status == 429:
            raise LiveForecastFault(
                stage,
                "RateLimited",
                "HTTP 429",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if status != 200:
            raise LiveForecastFault(
                stage,
                "HttpStatus",
                f"HTTP {status}",
                requests_used=self.count,
                evidence=self.evidence,
            )

        try:
            envelope = strict_json_loads(raw)
        except StrictJsonError as exc:
            raise LiveForecastFault(
                stage,
                "MalformedResponse",
                str(exc),
                requests_used=self.count,
                evidence=self.evidence,
            ) from exc

        if not isinstance(envelope, dict) or envelope.get("jsonrpc") != "2.0":
            raise LiveForecastFault(
                stage,
                "MalformedResponse",
                "not a JSON-RPC 2.0 object",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if envelope.get("id") != call_id:
            raise LiveForecastFault(
                stage,
                "MalformedResponse",
                "JSON-RPC id mismatch",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if "error" in envelope:
            err = envelope["error"]
            code = err.get("code") if isinstance(err, dict) else None
            raise LiveForecastFault(
                stage,
                "JsonRpcError",
                f"code {code!r}",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if "result" not in envelope:
            raise LiveForecastFault(
                stage,
                "MalformedResponse",
                "missing result",
                requests_used=self.count,
                evidence=self.evidence,
            )
        return envelope["result"]


def probe_live_exit_settlement_snapshot(
    *,
    megapool_addresses: Sequence[str],
    ledger_path: Path,
    rpc_url: str = DEFAULT_RPC_URL,
    block_number: int | None = None,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    min_interval_ms: int = DEFAULT_MIN_INTERVAL_MS,
    http_timeout_s: int = DEFAULT_HTTP_TIMEOUT_S,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] | None = None,
    sleep_ms: Callable[[int], None] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    """Capture a pinned Mainnet Saturn-1 Exit-Settlement snapshot in strictly 3 free RPC calls."""
    redacted_url = redact_rpc_url(rpc_url)
    if not (MIN_LIVE_FORECAST_REQUESTS <= max_requests <= MAX_LIVE_FORECAST_REQUESTS):
        raise ValueError(
            f"max_requests must be in {MIN_LIVE_FORECAST_REQUESTS}..{MAX_LIVE_FORECAST_REQUESTS}, "
            f"got {max_requests}"
        )
    if not (0 <= min_interval_ms <= MAX_MIN_INTERVAL_MS):
        raise ValueError(f"min_interval_ms must be in 0..{MAX_MIN_INTERVAL_MS}")
    if not (MIN_HTTP_TIMEOUT_S <= http_timeout_s <= MAX_HTTP_TIMEOUT_S):
        raise ValueError(f"http_timeout_s must be in {MIN_HTTP_TIMEOUT_S}..{MAX_HTTP_TIMEOUT_S}")
    if block_number is not None and (type(block_number) is not int or block_number < 1):
        raise ValueError("block_number must be a positive integer when supplied")

    batch1_calldata = encode_exit_settlement_batch1_calldata(megapool_addresses)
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
    block_tag = "latest" if block_number is None else hex(block_number)

    def _execute(post_fn: HttpPost) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
        rpc = _ForecastRpc(
            ledger_path=ledger_path,
            url=rpc_url,
            policy=policy,
            http_post=post_fn,
            clock=effective_clock,
            sleep_ms=effective_sleep,
        )
        rpc.require_headroom("preflight", LIVE_FORECAST_EXPECTED_REQUESTS)

        # Request 1: pin block header.
        raw_header = rpc.call("header", "eth_getBlockByNumber", [block_tag, False])
        try:
            header = decode_block_header(raw_header)
        except MalformedRpcResponse as exc:
            raise LiveForecastFault(
                "header",
                "MalformedResponse",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc

        pinned_block = int(header["block_number"])
        if block_number is not None and pinned_block != block_number:
            raise LiveForecastFault(
                "header",
                "BlockNumberMismatch",
                f"requested block {block_number}, provider returned {pinned_block}",
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )
        pinned_parent = str(header["parent_hash"])
        pinned_hex = hex(pinned_block)

        # Request 2: Multicall3 Batch 1 (RocketStorage + rETH + per-Megapool state).
        raw_b1 = rpc.call(
            "multicall3_batch1_storage_and_megapools",
            "eth_call",
            [{"to": MULTICALL3_ADDRESS, "data": batch1_calldata}, pinned_hex],
        )
        try:
            b1 = decode_exit_settlement_batch1_result(
                raw_b1,
                megapool_addresses=megapool_addresses,
                expected_block_number=pinned_block,
                expected_parent_hash=pinned_parent,
            )
        except ElMulticallDecodeError as exc:
            raise LiveForecastFault(
                "multicall3_batch1_storage_and_megapools",
                "MulticallDecodeError",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc

        rs = b1["rocket_storage"]
        batch2_calldata = encode_exit_settlement_batch2_calldata(
            rocket_deposit_pool_address=rs["rocket_deposit_pool_address"],
            rocket_minipool_queue_address=rs["rocket_minipool_queue_address"],
            rocket_dao_settings_network_address=rs["rocket_dao_settings_network_address"],
            rocket_dao_settings_megapool_address=rs["rocket_dao_settings_megapool_address"],
            rocket_dao_settings_deposit_address=rs["rocket_dao_settings_deposit_address"],
            reth_total_supply_wei=int(b1["reth_total_supply_wei"]),
        )

        # Request 3: Multicall3 Batch 2 (resolved contracts + rETH.getEthValue(totalSupply)).
        raw_b2 = rpc.call(
            "multicall3_batch2_resolved_settings",
            "eth_call",
            [{"to": MULTICALL3_ADDRESS, "data": batch2_calldata}, pinned_hex],
        )
        try:
            b2 = decode_exit_settlement_batch2_result(
                raw_b2,
                expected_block_number=pinned_block,
                expected_parent_hash=pinned_parent,
                batch1=b1,
            )
        except ElMulticallDecodeError as exc:
            raise LiveForecastFault(
                "multicall3_batch2_resolved_settings",
                "MulticallDecodeError",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc

        dp_node_bal = b2["deposit_pool_node_balance_wei"]
        snapshot: dict[str, Any] = {
            "chain_id": CHAIN_ID,
            "block_number": pinned_block,
            "block_hash": str(header["block_hash"]),
            "parent_hash": pinned_parent,
            "block_timestamp": int(header["block_timestamp"]),
            "base_fee_wei": str(header["base_fee_wei"]),
            "rocket_storage": dict(rs),
            "protocol_settings": {
                "target_collateral_rate_wad": str(b2["target_collateral_rate_wad"]),
                "reth_deposit_delay_blocks": int(b2["reth_deposit_delay_blocks"]),
                "user_distribute_delay_epochs": int(b2["user_distribute_delay_epochs"]),
                "shortfall_delay_epochs": int(b2["shortfall_delay_epochs"]),
                "time_before_dissolve_seconds": int(b2["time_before_dissolve_seconds"]),
                "deposit_enabled": bool(b2["deposit_enabled"]),
                "assign_deposits_enabled": bool(b2["assign_deposits_enabled"]),
                "maximum_deposit_pool_size_wei": str(b2["maximum_deposit_pool_size_wei"]),
            },
            "collateral_state": {
                "reth_total_supply_wei": str(b1["reth_total_supply_wei"]),
                "reth_total_supply_eth_value_wei": str(b2["reth_total_supply_eth_value_wei"]),
                "reth_exchange_rate_wad": str(b1["reth_exchange_rate_wad"]),
                "reth_contract_eth_balance_wei": str(b1["reth_contract_eth_balance_wei"]),
                "reth_total_collateral_wei": str(b1["reth_total_collateral_wei"]),
                "reth_collateral_rate_wad": str(b1["reth_collateral_rate_wad"]),
            },
            "deposit_pool_state": {
                "deposit_pool_balance_wei": str(b2["deposit_pool_balance_wei"]),
                "deposit_pool_excess_balance_wei": str(b2["deposit_pool_excess_balance_wei"]),
                "deposit_pool_node_balance_wei": (
                    None if dp_node_bal is None else str(dp_node_bal)
                ),
                "minipool_queue_effective_capacity_wei": str(
                    b2["minipool_queue_effective_capacity_wei"]
                ),
                "requested_total_wei": str(b1["requested_total_wei"]),
            },
            "megapools": {
                addr: {
                    "eth_balance_wei": str(st["eth_balance_wei"]),
                    "user_capital_wei": str(st["user_capital_wei"]),
                    "node_bond_wei": str(st["node_bond_wei"]),
                    "debt_wei": str(st["debt_wei"]),
                    "active_validator_count": int(st["active_validator_count"]),
                    "exiting_validator_count": int(st["exiting_validator_count"]),
                    "locked_validator_count": int(st["locked_validator_count"]),
                }
                for addr, st in b1["megapools"].items()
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
            "Read-only Saturn-1 Megapool Exit-Settlement & Collateral-Buffer Forecaster "
            "(oasis.reth-saturn-exit-settlement-forecast.v1)."
        ),
        allow_abbrev=False,
    )
    # Mode 1: Offline deterministic snapshot replay (0 RPC).
    parser.add_argument(
        "--offline-snapshot-json",
        type=Path,
        default=None,
        help="Offline mode (0 RPC): path to pinned exit-settlement snapshot JSON.",
    )
    # Mode 2: Live 3-call USD 0 Mainnet EL probe mode.
    parser.add_argument(
        "--live-el",
        action="store_true",
        default=False,
        help=(
            "Live 3-call USD 0 Mainnet EL probe mode: eth_getBlockByNumber + Multicall3 Batch 1 "
            "+ Multicall3 Batch 2 via original SQLite RpcBudget ledger."
        ),
    )
    parser.add_argument(
        "--block-number",
        type=_pos_int_arg,
        default=None,
        help="Live mode: optional exact Ethereum Mainnet block number to pin (default: latest).",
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
            f"Live mode: strict RPC request cap "
            f"({MIN_LIVE_FORECAST_REQUESTS}..{MAX_LIVE_FORECAST_REQUESTS}, "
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
        help="Live mode: optional new output path to save the captured offline-replayable JSON.",
    )
    # Tracked Megapool sources (CL artifacts and/or explicit repeatable --megapool).
    parser.add_argument(
        "--from-joint-watch-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed oasis.reth-saturn-joint-watch.v1 JSON supplying tracked Megapool "
            "addresses and CL unlock countdowns."
        ),
    )
    parser.add_argument(
        "--from-unlock-calendar-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed oasis.reth-saturn-unlock-calendar.v1 JSON supplying tracked Megapool "
            "addresses and CL unlock countdowns."
        ),
    )
    parser.add_argument(
        "--megapool",
        action="append",
        type=_megapool_addr_arg,
        default=[],
        help="Explicit Saturn-1 Megapool address to track (repeatable).",
    )
    # Outputs.
    parser.add_argument(
        "--output-json",
        type=Path,
        required=True,
        help="New output path for sealed canonical JSON forecast report (refuses overwrites).",
    )
    parser.add_argument(
        "--output-md",
        type=Path,
        default=None,
        help="Optional new output path for deterministic zero-float Markdown forecast report.",
    )
    return parser


def _validate_mode_and_paths(args: argparse.Namespace) -> bool:
    """Validate mutually exclusive modes, bounds, and preflight all outputs before any I/O."""
    is_live = bool(args.live_el)
    has_offline = args.offline_snapshot_json is not None

    if is_live and has_offline:
        raise ValueError("cannot combine --live-el with --offline-snapshot-json")
    if not is_live and not has_offline:
        raise ValueError(
            "must specify either --offline-snapshot-json (offline) or --live-el (live 3-call)"
        )
    if args.from_joint_watch_json is not None and args.from_unlock_calendar_json is not None:
        raise ValueError("cannot combine --from-joint-watch-json with --from-unlock-calendar-json")

    explicit_mps = list(args.megapool or [])
    if len(explicit_mps) != len(set(explicit_mps)):
        raise ValueError("duplicate --megapool addresses supplied")
    if len(explicit_mps) > MAX_TRACKED_MEGAPOOLS:
        raise ValueError(f"too many --megapool addresses (max {MAX_TRACKED_MEGAPOOLS})")

    input_paths: set[Path] = set()
    if args.from_joint_watch_json is not None:
        input_paths.add(args.from_joint_watch_json.resolve(strict=False))
    if args.from_unlock_calendar_json is not None:
        input_paths.add(args.from_unlock_calendar_json.resolve(strict=False))

    output_paths: list[tuple[Path, str]] = [(args.output_json, "--output-json")]
    if args.output_md is not None:
        output_paths.append((args.output_md, "--output-md"))

    if is_live:
        if args.ledger_path is None:
            raise ValueError("--live-el requires --ledger-path")
        if (
            args.from_joint_watch_json is None
            and args.from_unlock_calendar_json is None
            and not explicit_mps
        ):
            raise ValueError(
                "--live-el requires at least one Megapool source: --from-joint-watch-json, "
                "--from-unlock-calendar-json, or --megapool"
            )
        if not (MIN_LIVE_FORECAST_REQUESTS <= int(args.max_requests) <= MAX_LIVE_FORECAST_REQUESTS):
            raise ValueError(
                f"--max-requests must be in "
                f"{MIN_LIVE_FORECAST_REQUESTS}..{MAX_LIVE_FORECAST_REQUESTS}, "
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
            or args.block_number is not None
        ):
            raise ValueError(
                "--ledger-path, --output-snapshot-json, and --block-number are only valid "
                "with --live-el"
            )
        input_paths.add(args.offline_snapshot_json.resolve(strict=False))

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
    """Validate inputs, run offline or live 3-call forecast, verify fail-closed, write outputs."""
    is_live = _validate_mode_and_paths(args)

    joint_doc: Mapping[str, Any] | None = None
    calendar_doc: Mapping[str, Any] | None = None
    cl_file_sha: str | None = None
    cl_addrs: list[str] = []

    if args.from_joint_watch_json is not None:
        joint_doc, cl_file_sha = _load_strict_regular_json(
            args.from_joint_watch_json, "--from-joint-watch-json"
        )
        if not verify_saturn_joint_watch_report(joint_doc):
            raise ValueError("--from-joint-watch-json failed fail-closed joint-watch verification")
        cl_addrs = [str(row["megapool"]) for row in joint_doc["megapools"]]
    elif args.from_unlock_calendar_json is not None:
        calendar_doc, cl_file_sha = _load_strict_regular_json(
            args.from_unlock_calendar_json, "--from-unlock-calendar-json"
        )
        if not verify_saturn_unlock_calendar_report(calendar_doc):
            raise ValueError(
                "--from-unlock-calendar-json failed fail-closed unlock-calendar verification"
            )
        cl_addrs = [str(row["address"]) for row in calendar_doc["megapools"]]

    explicit_mps = list(args.megapool or [])
    merged_addrs: list[str] | None
    if cl_addrs or explicit_mps or joint_doc is not None or calendar_doc is not None:
        merged_addrs = sorted(set(cl_addrs) | set(explicit_mps))
    else:
        merged_addrs = None

    snapshot_file_sha: str | None = None
    snapshot_doc: Mapping[str, Any]
    rpc_evidence: list[dict[str, Any]] = []
    redacted_url: str | None = None

    if is_live:
        live_addrs = [] if merged_addrs is None else merged_addrs
        snapshot_doc, rpc_evidence, redacted_url = probe_live_exit_settlement_snapshot(
            megapool_addresses=live_addrs,
            ledger_path=args.ledger_path,
            rpc_url=str(args.rpc_url),
            block_number=args.block_number,
            max_requests=int(args.max_requests),
            min_interval_ms=int(args.min_interval_ms),
            http_timeout_s=int(args.http_timeout_s),
            http_post=http_post,
            clock=clock,
            sleep_ms=sleep_ms,
        )
        if args.output_snapshot_json is not None:
            snapshot_file_sha = sha256_hex(canonical_json(snapshot_doc) + b"\n")
        capture_mode = CAPTURE_MODE_LIVE_EL_PROBE
        requests_used = len(rpc_evidence)
    else:
        snapshot_doc, snapshot_file_sha = _load_strict_regular_json(
            args.offline_snapshot_json, "--offline-snapshot-json"
        )
        capture_mode = CAPTURE_MODE_OFFLINE_SNAPSHOT
        requests_used = 0

    report = build_saturn_exit_settlement_forecast_report(
        snapshot=snapshot_doc,
        tracked_megapools=merged_addrs,
        optional_joint_watch=joint_doc,
        optional_unlock_calendar=calendar_doc,
        capture_mode=capture_mode,
        el_requests_used=requests_used,
        rpc_url_redacted=redacted_url,
        rpc_evidence=rpc_evidence,
        offline_snapshot_file_sha256=snapshot_file_sha,
        cl_source_file_sha256=cl_file_sha,
    )

    if not verify_saturn_exit_settlement_forecast_report(report):
        raise RuntimeError(
            "internal self-verification failed for Saturn exit-settlement forecast report"
        )

    md_content: str | None = (
        render_saturn_exit_settlement_forecast_markdown(report)
        if args.output_md is not None
        else None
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
    except LiveForecastFault as exc:
        print(f"exit settlement forecast fault: {exc}", file=sys.stderr)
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
    summary = report["summary"]
    stdout_summary: dict[str, Any] = {
        "schema": report["schema"],
        "output_json": str(args.output_json),
        "output_md": None if args.output_md is None else str(args.output_md),
        "capture_mode": prov["capture_mode"],
        "el_requests_used": prov["el_requests_used"],
        "block_number": prov["block_number"],
        "abi_version": summary["abi_version"],
        "tracked_megapool_count": summary["tracked_megapool_count"],
        "total_exiting_validator_count": summary["total_exiting_validator_count"],
        "total_exiting_to_user_eth_wei": summary["total_exiting_to_user_eth_wei"],
        "collateral_shortfall_eth_wei": summary["collateral_shortfall_eth_wei"],
        "aggregate_retained_burnable_eth_wei": summary["aggregate_retained_burnable_eth_wei"],
        "aggregate_swept_to_deposit_pool_eth_wei": (
            summary["aggregate_swept_to_deposit_pool_eth_wei"]
        ),
        "aggregate_bypasses_deposit_pool_queue": summary["aggregate_bypasses_deposit_pool_queue"],
        "queue_total_demand_wei": summary["queue_total_demand_wei"],
        "queue_deficit_to_excess_wei": summary["queue_deficit_to_excess_wei"],
        "report_sha256": report["report_sha256"],
        "forecast_binding_sha256": prov["forecast_binding_sha256"],
        "rpc_cost_usd_micros": report["rpc_cost_usd_micros"],
        "shadow_only": report["shadow_only"],
        "observation_only": report["observation_only"],
        "execution_eligible": report["execution_eligible"],
        "release_permitted": report["release_permitted"],
        "promotion_evaluated": report["promotion_evaluated"],
        "counts_toward_direct_5bps_gate": report["counts_toward_direct_5bps_gate"],
    }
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
    "LiveForecastFault",
    "MalformedRpcResponse",
    "build_arg_parser",
    "decode_block_header",
    "execute_cli",
    "main",
    "probe_live_exit_settlement_snapshot",
    "redact_rpc_url",
    "write_exclusive_canonical_json",
    "write_exclusive_markdown",
]


if __name__ == "__main__":
    raise SystemExit(main())
