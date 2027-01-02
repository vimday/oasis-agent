#!/usr/bin/env python3
"""Read-only 2/3-call (USD 0) Mainnet Curve rETH & wstETH/rETH Liquidity Depth Probe CLI.

Supports TWO clean, mutually exclusive, observation-only modes:

1. **Offline snapshot replay mode** (0 RPC, ``rpc_cost_usd_micros: 0``):
   ``--offline-snapshot-json <snap.json> --output-json <out.json>`` (plus optional 0-RPC
   head-to-head baselines ``--cl-probe-json`` and/or ``--wsteth-pools-json``, and optional
   ``--output-md``).
2. **Live 3-call (or 2-call) USD 0 Mainnet EL probe mode** (free PublicNode JSON-RPC via the
   original SQLite ``RpcBudget`` ledger, zero retries on HTTP error/429,
   ``rpc_cost_usd_micros: 0``):
   ``--live-el --ledger-path <sqlite> --output-json <out.json>``:
   - Request 1: ``eth_getBlockByNumber("latest" | hex(block_number), false)`` pins
     ``block_number``, ``block_hash``, ``parent_hash``, ``block_timestamp``, and ``base_fee_wei``.
   - Request 2 (Batch 1 ``Multicall3.aggregate3`` at pinned block): verifies ``getChainId()``,
     ``getBlockNumber()``, ``getBlockHash(N - 1) == parent_hash``, reads
     ``RocketTokenRETH.getExchangeRate()``, ``wstETH.stEthPerToken()`` (``allowFailure=True``),
     and for all 4 Curve pools reads ``coins(0)``, ``coins(1)``, ``balances(0)``, ``balances(1)``,
     and ``fee()`` with fail-closed dynamic coin-identity verification.
   - Request 3 (Batch 2 ``Multicall3.aggregate3`` at exact same pinned block): re-verifies guards
     and quotes ``get_dy`` (exact ``int128`` ``0x5e0d443f`` vs ``uint256`` ``0x556d6e9f``
     selector per pool, ``allowFailure=True``) across the canonical ETH input ladder
     ``(1, 5, 10, 24, 28, 56)`` ETH using exact ``dx_weth`` for direct pools and exact
     ``dx_wsteth = (size_eth * 10**18 * 10**18) // steth_per_token_wad`` for second-leg pools.
   - Optional 2-RPC single-batch mode: pass ``--single-batch-steth-rate-wad <wad>`` to execute
     all reads and quotes in a single pinned ``Multicall3.aggregate3`` call (fail-closed if live
     ``wstETH.stEthPerToken()`` differs from the provided rate).

Hard safety invariants:
- ZERO private keys, ZERO signing, ZERO broadcasts, ZERO paid RPC, NEVER reads ``.env``.
- 100% pure Python ``int`` accounting (ZERO ``float``, ZERO ``assert``, ZERO true-division ``/``).
- Original SQLite ``RpcBudget`` ledger reserved BEFORE every network I/O and never refunded;
  zero retries on HTTP 429, non-200 HTTP, JSON-RPC error, transport error, chain-ID mismatch,
  block-number drift, parent-hash drift, or Curve coin-identity mismatch.
- Exclusive atomic output writes (``O_CREAT | O_EXCL | O_NOFOLLOW`` staging + ``os.link`` atomic
  publish; refuses symlinks, symlink ancestors, input/ledger/output aliasing, and overwrites).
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

from oasis_agent.fastpath.reth_curve_venues import (
    ALLOWED_PROBE_RPC_METHODS,
    CANONICAL_CURVE_POOLS,
    CAPTURE_MODE_LIVE_EL_PROBE,
    CAPTURE_MODE_OFFLINE_SNAPSHOT,
    CHAIN_ID,
    DEFAULT_SIZE_LADDER_ETH,
    LIVE_THREE_RPC_EXPECTED_REQUESTS,
    LIVE_TWO_RPC_EXPECTED_REQUESTS,
    MAX_LIVE_PROBE_REQUESTS,
    MIN_LIVE_PROBE_REQUESTS,
    MULTICALL3_ADDRESS,
    ZERO_HASH32,
    ElMulticallDecodeError,
    StrictJsonError,
    build_reth_curve_venues_probe_report,
    decode_curve_venues_batch1_result,
    decode_curve_venues_batch2_result,
    decode_curve_venues_single_batch_result,
    encode_curve_venues_batch1_calldata,
    encode_curve_venues_batch2_calldata,
    encode_curve_venues_single_batch_calldata,
    render_reth_curve_venues_probe_markdown,
    strict_json_loads,
    validate_size_ladder_eth,
    verify_reth_curve_venues_probe_report,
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


class LiveCurveProbeFault(RuntimeError):
    """Single-shot fail-closed stop condition during live Curve venues EL probe."""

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


def _size_ladder_arg(text: str) -> tuple[int, ...]:
    parts = [chunk.strip() for chunk in text.split(",")]
    if not parts or any(not p for p in parts):
        raise argparse.ArgumentTypeError(
            f"expected comma-separated positive integers, got {text!r}"
        )
    parsed = [_pos_int_arg(part) for part in parts]
    try:
        return validate_size_ladder_eth(parsed)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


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
        candidate = parent.joinpath(f".tmp-curve-venues-probe-{nonce}{suffix}")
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
# Strict block header decoding & original-ledger 2/3-call JSON-RPC transport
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


class _CurveProbeRpc:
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
            raise LiveCurveProbeFault(
                stage,
                "BudgetRefused",
                f"remaining ledger quota ({remaining}) below required ({needed_rpcs})",
                requests_used=self.count,
                evidence=self.evidence,
            )

    def call(self, stage: str, method: str, params: list[object]) -> object:
        if method not in ALLOWED_PROBE_RPC_METHODS:
            raise LiveCurveProbeFault(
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
            raise LiveCurveProbeFault(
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
            raise LiveCurveProbeFault(
                stage,
                "TransportError",
                type(transport_error).__name__,
                requests_used=self.count,
                evidence=self.evidence,
            )
        if status == 429:
            raise LiveCurveProbeFault(
                stage,
                "RateLimited",
                "HTTP 429",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if status != 200:
            raise LiveCurveProbeFault(
                stage,
                "HttpStatus",
                f"HTTP {status}",
                requests_used=self.count,
                evidence=self.evidence,
            )

        try:
            envelope = strict_json_loads(raw)
        except StrictJsonError as exc:
            raise LiveCurveProbeFault(
                stage,
                "MalformedResponse",
                str(exc),
                requests_used=self.count,
                evidence=self.evidence,
            ) from exc

        if not isinstance(envelope, dict) or envelope.get("jsonrpc") != "2.0":
            raise LiveCurveProbeFault(
                stage,
                "MalformedResponse",
                "not a JSON-RPC 2.0 object",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if envelope.get("id") != call_id:
            raise LiveCurveProbeFault(
                stage,
                "MalformedResponse",
                "JSON-RPC id mismatch",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if "error" in envelope:
            err = envelope["error"]
            code = err.get("code") if isinstance(err, dict) else None
            raise LiveCurveProbeFault(
                stage,
                "JsonRpcError",
                f"code {code!r}",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if "result" not in envelope:
            raise LiveCurveProbeFault(
                stage,
                "MalformedResponse",
                "missing result",
                requests_used=self.count,
                evidence=self.evidence,
            )
        return envelope["result"]


def probe_live_curve_venues_snapshot(
    *,
    ledger_path: Path,
    rpc_url: str = DEFAULT_RPC_URL,
    block_number: int | None = None,
    size_ladder_eth: Sequence[int] = DEFAULT_SIZE_LADDER_ETH,
    single_batch_steth_rate_wad: int | None = None,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    min_interval_ms: int = DEFAULT_MIN_INTERVAL_MS,
    http_timeout_s: int = DEFAULT_HTTP_TIMEOUT_S,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] | None = None,
    sleep_ms: Callable[[int], None] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    """Capture a pinned Mainnet 4-pool Curve rETH snapshot in 3 (or 2) free RPC calls."""
    redacted_url = redact_rpc_url(rpc_url)
    ladder = validate_size_ladder_eth(size_ladder_eth)
    if not (MIN_LIVE_PROBE_REQUESTS <= max_requests <= MAX_LIVE_PROBE_REQUESTS):
        raise ValueError(
            f"max_requests must be in {MIN_LIVE_PROBE_REQUESTS}..{MAX_LIVE_PROBE_REQUESTS}, "
            f"got {max_requests}"
        )
    if not (0 <= min_interval_ms <= MAX_MIN_INTERVAL_MS):
        raise ValueError(f"min_interval_ms must be in 0..{MAX_MIN_INTERVAL_MS}")
    if not (MIN_HTTP_TIMEOUT_S <= http_timeout_s <= MAX_HTTP_TIMEOUT_S):
        raise ValueError(f"http_timeout_s must be in {MIN_HTTP_TIMEOUT_S}..{MAX_HTTP_TIMEOUT_S}")
    if block_number is not None and (type(block_number) is not int or block_number < 1):
        raise ValueError("block_number must be a positive integer when supplied")
    if single_batch_steth_rate_wad is not None and (
        type(single_batch_steth_rate_wad) is not int or single_batch_steth_rate_wad < 1
    ):
        raise ValueError("single_batch_steth_rate_wad must be a positive integer when supplied")

    needed_rpcs = (
        LIVE_TWO_RPC_EXPECTED_REQUESTS
        if single_batch_steth_rate_wad is not None
        else LIVE_THREE_RPC_EXPECTED_REQUESTS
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
    block_tag = "latest" if block_number is None else hex(block_number)

    def _execute(post_fn: HttpPost) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
        rpc = _CurveProbeRpc(
            ledger_path=ledger_path,
            url=rpc_url,
            policy=policy,
            http_post=post_fn,
            clock=effective_clock,
            sleep_ms=effective_sleep,
        )
        rpc.require_headroom("preflight", needed_rpcs)

        # Request 1: pin block header.
        raw_header = rpc.call("header", "eth_getBlockByNumber", [block_tag, False])
        try:
            header = decode_block_header(raw_header)
        except MalformedRpcResponse as exc:
            raise LiveCurveProbeFault(
                "header",
                "MalformedResponse",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc

        pinned_block = int(header["block_number"])
        if block_number is not None and pinned_block != block_number:
            raise LiveCurveProbeFault(
                "header",
                "BlockNumberMismatch",
                f"requested block {block_number}, provider returned {pinned_block}",
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )
        pinned_parent = str(header["parent_hash"])
        pinned_hex = hex(pinned_block)

        if single_batch_steth_rate_wad is not None:
            # 2-RPC single-batch path.
            single_cd = encode_curve_venues_single_batch_calldata(
                pinned_block_number=pinned_block,
                size_ladder_eth=ladder,
                wsteth_input_rate_wad=single_batch_steth_rate_wad,
            )
            raw_single = rpc.call(
                "multicall3_single_batch_curve_venues",
                "eth_call",
                [{"to": MULTICALL3_ADDRESS, "data": single_cd}, pinned_hex],
            )
            try:
                decoded_single = decode_curve_venues_single_batch_result(
                    raw_single,
                    expected_block_number=pinned_block,
                    expected_parent_hash=pinned_parent,
                    size_ladder_eth=ladder,
                    wsteth_input_rate_wad=single_batch_steth_rate_wad,
                )
            except ElMulticallDecodeError as exc:
                raise LiveCurveProbeFault(
                    "multicall3_single_batch_curve_venues",
                    "MulticallDecodeError",
                    str(exc),
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                ) from exc

            reth_rate = decoded_single["reth_exchange_rate_wad"]
            steth_rate = decoded_single["steth_per_token_wad"]
            pools_payload = {
                spec.pool_key: {
                    "address": decoded_single["pools"][spec.pool_key]["address"],
                    "coin0_address": decoded_single["pools"][spec.pool_key]["coin0_address"],
                    "coin1_address": decoded_single["pools"][spec.pool_key]["coin1_address"],
                    "balance0_wei": str(decoded_single["pools"][spec.pool_key]["balance0_wei"]),
                    "balance1_wei": str(decoded_single["pools"][spec.pool_key]["balance1_wei"]),
                    "fee_raw": str(decoded_single["pools"][spec.pool_key]["fee_raw"]),
                    "quotes_by_size_eth": decoded_single["pools"][spec.pool_key][
                        "quotes_by_size_eth"
                    ],
                }
                for spec in CANONICAL_CURVE_POOLS
            }
        else:
            # 3-RPC exact live path: Batch 1 rates & coins/balances/fee -> Batch 2 get_dy ladder.
            b1_cd = encode_curve_venues_batch1_calldata(pinned_block_number=pinned_block)
            raw_b1 = rpc.call(
                "multicall3_batch1_rates_and_pools",
                "eth_call",
                [{"to": MULTICALL3_ADDRESS, "data": b1_cd}, pinned_hex],
            )
            try:
                b1 = decode_curve_venues_batch1_result(
                    raw_b1,
                    expected_block_number=pinned_block,
                    expected_parent_hash=pinned_parent,
                )
            except ElMulticallDecodeError as exc:
                raise LiveCurveProbeFault(
                    "multicall3_batch1_rates_and_pools",
                    "MulticallDecodeError",
                    str(exc),
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                ) from exc

            reth_rate = b1["reth_exchange_rate_wad"]
            steth_rate = b1["steth_per_token_wad"]
            b2_cd = encode_curve_venues_batch2_calldata(
                pinned_block_number=pinned_block,
                size_ladder_eth=ladder,
                steth_per_token_wad=steth_rate,
            )
            raw_b2 = rpc.call(
                "multicall3_batch2_get_dy_ladder",
                "eth_call",
                [{"to": MULTICALL3_ADDRESS, "data": b2_cd}, pinned_hex],
            )
            try:
                b2_quotes = decode_curve_venues_batch2_result(
                    raw_b2,
                    expected_block_number=pinned_block,
                    expected_parent_hash=pinned_parent,
                    size_ladder_eth=ladder,
                    steth_per_token_wad=steth_rate,
                )
            except ElMulticallDecodeError as exc:
                raise LiveCurveProbeFault(
                    "multicall3_batch2_get_dy_ladder",
                    "MulticallDecodeError",
                    str(exc),
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                ) from exc

            pools_payload = {
                spec.pool_key: {
                    "address": b1["pools"][spec.pool_key]["address"],
                    "coin0_address": b1["pools"][spec.pool_key]["coin0_address"],
                    "coin1_address": b1["pools"][spec.pool_key]["coin1_address"],
                    "balance0_wei": str(b1["pools"][spec.pool_key]["balance0_wei"]),
                    "balance1_wei": str(b1["pools"][spec.pool_key]["balance1_wei"]),
                    "fee_raw": str(b1["pools"][spec.pool_key]["fee_raw"]),
                    "quotes_by_size_eth": b2_quotes[spec.pool_key],
                }
                for spec in CANONICAL_CURVE_POOLS
            }

        snapshot: dict[str, Any] = {
            "chain_id": CHAIN_ID,
            "block_number": pinned_block,
            "block_hash": str(header["block_hash"]),
            "parent_hash": pinned_parent,
            "block_timestamp": int(header["block_timestamp"]),
            "base_fee_wei": str(header["base_fee_wei"]),
            "reth_exchange_rate_wad": str(reth_rate),
            "steth_per_token_wad": None if steth_rate is None else str(steth_rate),
            "size_ladder_eth": list(ladder),
            "pools": pools_payload,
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
            "Read-only Ethereum Mainnet Curve rETH & wstETH/rETH Liquidity Depth & Adapter "
            "Verdict Probe (oasis.reth-curve-venues-probe.v1)."
        ),
        allow_abbrev=False,
    )
    # Mode 1: Offline deterministic snapshot replay (0 RPC).
    parser.add_argument(
        "--offline-snapshot-json",
        type=Path,
        default=None,
        help="Offline mode (0 RPC): path to pinned Curve venues snapshot JSON.",
    )
    # Mode 2: Live USD 0 Mainnet EL probe mode.
    parser.add_argument(
        "--live-el",
        action="store_true",
        default=False,
        help=(
            "Live USD 0 Mainnet EL probe mode: eth_getBlockByNumber + Multicall3.aggregate3 "
            "via original SQLite RpcBudget ledger."
        ),
    )
    parser.add_argument(
        "--block-number",
        type=_pos_int_arg,
        default=None,
        help="Live mode: optional exact Ethereum Mainnet block number to pin (default: latest).",
    )
    parser.add_argument(
        "--size-ladder-eth",
        type=_size_ladder_arg,
        default=None,
        help=(
            "Live mode: optional comma-separated positive ETH ladder sizes "
            f"(default: {','.join(str(x) for x in DEFAULT_SIZE_LADDER_ETH)})."
        ),
    )
    parser.add_argument(
        "--single-batch-steth-rate-wad",
        type=_pos_int_arg,
        default=None,
        help=(
            "Live mode: optional exact wstETH.stEthPerToken() wad to run in 2-RPC single-batch "
            "mode (fail-closed if live rate differs)."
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
            f"Live mode: strict RPC request cap "
            f"({MIN_LIVE_PROBE_REQUESTS}..{MAX_LIVE_PROBE_REQUESTS}, "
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
    # Optional 0-RPC head-to-head baselines (valid in both offline and live modes).
    parser.add_argument(
        "--cl-probe-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed oasis.reth-cl-tick-bitmap-probe.v1 JSON for 0-RPC Ekubo/UniV4 "
            "direct ETH -> rETH baseline comparison."
        ),
    )
    parser.add_argument(
        "--wsteth-pools-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed oasis.reth-wsteth-pools-snapshot.v1 JSON for 0-RPC UniV4 "
            "wstETH -> rETH second-leg baseline comparison."
        ),
    )
    # Outputs.
    parser.add_argument(
        "--output-json",
        type=Path,
        required=True,
        help="New output path for sealed canonical JSON probe report (refuses overwrites).",
    )
    parser.add_argument(
        "--output-md",
        type=Path,
        default=None,
        help="Optional new output path for deterministic zero-float Markdown probe report.",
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
            "must specify either --offline-snapshot-json (offline) or --live-el (live 2/3-call)"
        )

    input_paths: set[Path] = set()
    if args.cl_probe_json is not None:
        input_paths.add(args.cl_probe_json.resolve(strict=False))
    if args.wsteth_pools_json is not None:
        input_paths.add(args.wsteth_pools_json.resolve(strict=False))

    output_paths: list[tuple[Path, str]] = [(args.output_json, "--output-json")]
    if args.output_md is not None:
        output_paths.append((args.output_md, "--output-md"))

    if is_live:
        if args.ledger_path is None:
            raise ValueError("--live-el requires --ledger-path")
        if not (MIN_LIVE_PROBE_REQUESTS <= int(args.max_requests) <= MAX_LIVE_PROBE_REQUESTS):
            raise ValueError(
                f"--max-requests must be in "
                f"{MIN_LIVE_PROBE_REQUESTS}..{MAX_LIVE_PROBE_REQUESTS}, got {args.max_requests}"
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
            or args.size_ladder_eth is not None
            or args.single_batch_steth_rate_wad is not None
        ):
            raise ValueError(
                "--ledger-path, --output-snapshot-json, --block-number, --size-ladder-eth, "
                "and --single-batch-steth-rate-wad are only valid with --live-el"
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
    """Validate inputs, run offline or live Curve venues probe, verify fail-closed, write files."""
    is_live = _validate_mode_and_paths(args)

    cl_probe_doc: Mapping[str, Any] | None = None
    cl_probe_file_sha: str | None = None
    if args.cl_probe_json is not None:
        cl_probe_doc, cl_probe_file_sha = _load_strict_regular_json(
            args.cl_probe_json, "--cl-probe-json"
        )

    wsteth_pools_doc: Mapping[str, Any] | None = None
    wsteth_pools_file_sha: str | None = None
    if args.wsteth_pools_json is not None:
        wsteth_pools_doc, wsteth_pools_file_sha = _load_strict_regular_json(
            args.wsteth_pools_json, "--wsteth-pools-json"
        )

    snapshot_file_sha: str | None = None
    snapshot_doc: Mapping[str, Any]
    rpc_evidence: list[dict[str, Any]] = []
    redacted_url: str | None = None

    if is_live:
        ladder = (
            DEFAULT_SIZE_LADDER_ETH if args.size_ladder_eth is None else tuple(args.size_ladder_eth)
        )
        snapshot_doc, rpc_evidence, redacted_url = probe_live_curve_venues_snapshot(
            ledger_path=args.ledger_path,
            rpc_url=str(args.rpc_url),
            block_number=args.block_number,
            size_ladder_eth=ladder,
            single_batch_steth_rate_wad=args.single_batch_steth_rate_wad,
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

    report = build_reth_curve_venues_probe_report(
        snapshot=snapshot_doc,
        optional_cl_probe=cl_probe_doc,
        optional_wsteth_pools=wsteth_pools_doc,
        capture_mode=capture_mode,
        el_requests_used=requests_used,
        rpc_url_redacted=redacted_url,
        rpc_evidence=rpc_evidence,
        offline_snapshot_file_sha256=snapshot_file_sha,
        cl_probe_file_sha256=cl_probe_file_sha,
        wsteth_pools_file_sha256=wsteth_pools_file_sha,
    )

    if not verify_reth_curve_venues_probe_report(report):
        raise RuntimeError("internal self-verification failed for Curve rETH venues probe report")

    md_content: str | None = (
        render_reth_curve_venues_probe_markdown(report) if args.output_md is not None else None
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
    except LiveCurveProbeFault as exc:
        print(f"curve venues probe fault: {exc}", file=sys.stderr)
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
    decision = report["adapter_decision"]
    stdout_summary: dict[str, Any] = {
        "schema": report["schema"],
        "output_json": str(args.output_json),
        "output_md": None if args.output_md is None else str(args.output_md),
        "capture_mode": prov["capture_mode"],
        "el_requests_used": prov["el_requests_used"],
        "block_number": prov["block_number"],
        "adapter_verdict": decision["adapter_verdict"],
        "decision_basis": decision["decision_basis"],
        "eip170_bytecode_margin_protected": decision["eip170_bytecode_margin_protected"],
        "pools_meeting_min_reth_reserve_count": summary["pools_meeting_min_reth_reserve_count"],
        "total_curve_reth_reserve_wei": summary["total_curve_reth_reserve_wei"],
        "best_direct_ref_pool": summary["best_direct_ref_pool"],
        "best_direct_ref_gross_edge_bps": summary["best_direct_ref_gross_edge_bps"],
        "best_direct_ref_vs_baseline_delta_bps": summary["best_direct_ref_vs_baseline_delta_bps"],
        "best_wsteth_second_leg_ref_pool": summary["best_wsteth_second_leg_ref_pool"],
        "best_wsteth_second_leg_ref_gross_edge_bps": (
            summary["best_wsteth_second_leg_ref_gross_edge_bps"]
        ),
        "best_wsteth_second_leg_ref_vs_baseline_delta_bps": (
            summary["best_wsteth_second_leg_ref_vs_baseline_delta_bps"]
        ),
        "report_sha256": report["report_sha256"],
        "probe_binding_sha256": prov["probe_binding_sha256"],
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
    "LiveCurveProbeFault",
    "MalformedRpcResponse",
    "build_arg_parser",
    "decode_block_header",
    "execute_cli",
    "main",
    "probe_live_curve_venues_snapshot",
    "redact_rpc_url",
    "write_exclusive_canonical_json",
    "write_exclusive_markdown",
]


if __name__ == "__main__":
    raise SystemExit(main())
