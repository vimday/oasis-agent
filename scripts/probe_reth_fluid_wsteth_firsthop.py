#!/usr/bin/env python3
"""Read-only 2-RPC (USD 0) Mainnet Fluid DEX Pool #1 (wstETH/ETH) & Ekubo First-Hop Probe CLI.

Supports TWO clean, mutually exclusive, observation-only modes:

1. **Offline snapshot replay mode** (0 RPC, ``rpc_cost_usd_micros: 0``):
   ``--offline-snapshot-json <snap.json> --out-json <out.json>`` (plus optional 0-RPC Ekubo
   head-to-head baseline ``--wsteth-pools-json <pools.json>``, optional
   ``--fluid-vs-ekubo-gas-delta <gas>``, and optional ``--out-md <out.md>``).
2. **Live 2-RPC USD 0 Mainnet EL probe mode** (free PublicNode JSON-RPC via the original SQLite
   ``RpcBudget`` ledger, worst-case 2-RPC preflight + pre-I/O reservation, zero retries on HTTP
   error/429, ``rpc_cost_usd_micros: 0``):
   ``--ledger-path <sqlite> --out-json <out.json>`` (optionally with ``--live-el``,
   ``--rpc-url <https://...>``, ``--block-number <N>``, ``--sizes-eth 1,5,10,24,28,56,112``,
   ``--snapshot-out <snap.json>``, ``--wsteth-pools-json <pools.json>``, ``--out-md <out.md>``):
   - Request 1: ``eth_getBlockByNumber("latest" | hex(block_number), false)`` pins
     ``block_number``, ``block_hash``, ``parent_hash``, ``block_timestamp``, and ``base_fee_wei``.
   - Request 2: ONE ``Multicall3.aggregate3`` at the pinned block verifying ``getChainId()==1``,
     ``getBlockNumber()==N``, ``getBlockHash(N-1)==parent_hash``, calling
     ``FluidDexReservesResolver2.getPoolReservesAdjusted(POOL)`` (strictly 27 words / 864 bytes),
     ``wstETH.stEthPerToken()``, and zero-value ``POOL.swapIn(false, size_eth*10**18, 0, dead)``
     (``allowFailure=True``) strictly decoding ``FluidDexSwapResult(uint256)`` (``0xb3bfda99``).

Hard safety invariants:
- ZERO private keys, ZERO signing, ZERO broadcasts, ZERO paid RPC, NEVER reads ``.env``.
- 100% pure Python ``int`` accounting (ZERO ``float``, ZERO ``assert``, ZERO true-division ``/``).
- Original SQLite ``RpcBudget`` ledger reserved BEFORE every network I/O and never refunded;
  zero retries on HTTP 429, non-200 HTTP, JSON-RPC error, transport error, chain-ID mismatch,
  block-number drift, parent-hash drift, or Fluid pool/token identity mismatch.
- Exclusive atomic output writes (``O_CREAT | O_EXCL | O_NOFOLLOW`` staging + ``os.link`` atomic
  publish; refuses symlinks, symlink ancestors, input/ledger/output aliasing, and overwrites).
- Self-verifies via ``verify_reth_fluid_wsteth_probe_report`` BEFORE writing any output file.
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

from oasis_agent.fastpath.reth_fluid_wsteth_probe import (
    ALLOWED_PROBE_RPC_METHODS,
    CAPTURE_MODE_LIVE_EL_PROBE,
    CAPTURE_MODE_OFFLINE_SNAPSHOT,
    CHAIN_ID,
    DEFAULT_FLUID_VS_EKUBO_GAS_DELTA,
    DEFAULT_SIZE_LADDER_ETH,
    LIVE_TWO_RPC_EXPECTED_REQUESTS,
    MAX_FLUID_VS_EKUBO_GAS_DELTA,
    MAX_LIVE_PROBE_REQUESTS,
    MIN_LIVE_PROBE_REQUESTS,
    MULTICALL3_ADDRESS,
    ZERO_HASH32,
    ElMulticallDecodeError,
    StrictJsonError,
    build_reth_fluid_wsteth_probe_report,
    decode_fluid_wsteth_single_batch_result,
    encode_fluid_wsteth_single_batch_calldata,
    render_reth_fluid_wsteth_probe_markdown,
    strict_json_loads,
    validate_size_ladder_eth,
    verify_reth_fluid_wsteth_probe_report,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc import reth_public
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget

DEFAULT_RPC_URL: Final[str] = "https://ethereum-rpc.publicnode.com"
SOURCE_ALIAS: Final[str] = "publicnode"
DEFAULT_MAX_REQUESTS: Final[int] = 2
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


class LiveFluidProbeFault(RuntimeError):
    """Single-shot fail-closed stop condition during live Fluid wstETH EL probe."""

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
        candidate = parent.joinpath(f".tmp-fluid-wsteth-probe-{nonce}{suffix}")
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
    _write_exclusive_bytes(out_path, encoded, label="--out-json", suffix=".json")


def write_exclusive_markdown(out_path: Path, content: str) -> None:
    """Atomically write UTF-8 Markdown (0644) to a new path; refuse symlinks and overwrites."""
    encoded = content.encode("utf-8")
    _write_exclusive_bytes(out_path, encoded, label="--out-md", suffix=".md")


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
# Strict block header decoding & original-ledger 2-RPC JSON-RPC transport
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


class _FluidProbeRpc:
    """Original-ledger bounded 2-RPC lane with zero retries and SHA-256 provenance."""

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
            raise LiveFluidProbeFault(
                stage,
                "BudgetRefused",
                f"remaining ledger quota ({remaining}) below required ({needed_rpcs})",
                requests_used=self.count,
                evidence=self.evidence,
            )

    def call(self, stage: str, method: str, params: list[object]) -> object:
        if method not in ALLOWED_PROBE_RPC_METHODS:
            raise LiveFluidProbeFault(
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
            raise LiveFluidProbeFault(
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
            raise LiveFluidProbeFault(
                stage,
                "TransportError",
                type(transport_error).__name__,
                requests_used=self.count,
                evidence=self.evidence,
            )
        if status == 429:
            raise LiveFluidProbeFault(
                stage,
                "RateLimited",
                "HTTP 429",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if status != 200:
            raise LiveFluidProbeFault(
                stage,
                "HttpStatus",
                f"HTTP {status}",
                requests_used=self.count,
                evidence=self.evidence,
            )

        try:
            envelope = strict_json_loads(raw)
        except StrictJsonError as exc:
            raise LiveFluidProbeFault(
                stage,
                "MalformedResponse",
                str(exc),
                requests_used=self.count,
                evidence=self.evidence,
            ) from exc

        if not isinstance(envelope, dict) or envelope.get("jsonrpc") != "2.0":
            raise LiveFluidProbeFault(
                stage,
                "MalformedResponse",
                "not a JSON-RPC 2.0 object",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if envelope.get("id") != call_id:
            raise LiveFluidProbeFault(
                stage,
                "MalformedResponse",
                "JSON-RPC id mismatch",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if "error" in envelope:
            err = envelope["error"]
            code = err.get("code") if isinstance(err, dict) else None
            raise LiveFluidProbeFault(
                stage,
                "JsonRpcError",
                f"code {code!r}",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if "result" not in envelope:
            raise LiveFluidProbeFault(
                stage,
                "MalformedResponse",
                "missing result",
                requests_used=self.count,
                evidence=self.evidence,
            )
        return envelope["result"]


def probe_live_fluid_wsteth_snapshot(
    *,
    ledger_path: Path,
    rpc_url: str = DEFAULT_RPC_URL,
    block_number: int | None = None,
    size_ladder_eth: Sequence[int] = DEFAULT_SIZE_LADDER_ETH,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    min_interval_ms: int = DEFAULT_MIN_INTERVAL_MS,
    http_timeout_s: int = DEFAULT_HTTP_TIMEOUT_S,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] | None = None,
    sleep_ms: Callable[[int], None] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    """Capture a pinned Mainnet Fluid DEX Pool #1 (wstETH/ETH) snapshot in exactly 2 free RPCs."""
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
        rpc = _FluidProbeRpc(
            ledger_path=ledger_path,
            url=rpc_url,
            policy=policy,
            http_post=post_fn,
            clock=effective_clock,
            sleep_ms=effective_sleep,
        )
        # Verify worst-case 2-RPC headroom on original ledger BEFORE any network I/O.
        rpc.require_headroom("preflight", LIVE_TWO_RPC_EXPECTED_REQUESTS)

        # Request 1: pin block header.
        raw_header = rpc.call("header", "eth_getBlockByNumber", [block_tag, False])
        try:
            header = decode_block_header(raw_header)
        except MalformedRpcResponse as exc:
            raise LiveFluidProbeFault(
                "header",
                "MalformedResponse",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc

        pinned_block = int(header["block_number"])
        if block_number is not None and pinned_block != block_number:
            raise LiveFluidProbeFault(
                "header",
                "BlockNumberMismatch",
                f"requested block {block_number}, provider returned {pinned_block}",
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )
        pinned_parent = str(header["parent_hash"])
        pinned_hex = hex(pinned_block)

        # Request 2: single-batch Multicall3.aggregate3 at pinned block.
        batch_cd = encode_fluid_wsteth_single_batch_calldata(
            pinned_block_number=pinned_block,
            size_ladder_eth=ladder,
        )
        raw_batch = rpc.call(
            "multicall3_single_batch_fluid_wsteth",
            "eth_call",
            [{"to": MULTICALL3_ADDRESS, "data": batch_cd}, pinned_hex],
        )
        try:
            decoded = decode_fluid_wsteth_single_batch_result(
                raw_batch,
                expected_block_number=pinned_block,
                expected_parent_hash=pinned_parent,
                size_ladder_eth=ladder,
            )
        except ElMulticallDecodeError as exc:
            raise LiveFluidProbeFault(
                "multicall3_single_batch_fluid_wsteth",
                "MulticallDecodeError",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc

        snapshot: dict[str, Any] = {
            "chain_id": CHAIN_ID,
            "block_number": pinned_block,
            "block_hash": str(header["block_hash"]),
            "parent_hash": pinned_parent,
            "block_timestamp": int(header["block_timestamp"]),
            "base_fee_wei": str(header["base_fee_wei"]),
            "steth_per_token_wad": str(decoded["steth_per_token_wad"]),
            "size_ladder_eth": list(ladder),
            "fluid_pool": decoded["fluid_pool"],
            "quotes_by_size_eth": decoded["quotes_by_size_eth"],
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
            "Read-only 2-RPC (USD 0) Ethereum Mainnet Fluid DEX Pool #1 (wstETH/ETH) "
            "First-Hop Liquidity & Ekubo Head-to-Head Probe (oasis.reth-fluid-wsteth-probe.v1)."
        ),
        allow_abbrev=False,
    )
    # Mode 1: Offline deterministic snapshot replay (0 RPC).
    parser.add_argument(
        "--offline-snapshot-json",
        type=Path,
        default=None,
        help="Offline mode (0 RPC): path to pinned Fluid wstETH snapshot JSON.",
    )
    # Mode 2: Live 2-RPC USD 0 Mainnet EL probe mode.
    parser.add_argument(
        "--live-el",
        action="store_true",
        default=False,
        help=(
            "Live 2-RPC USD 0 Mainnet EL probe mode (implied when --ledger-path is given "
            "without --offline-snapshot-json)."
        ),
    )
    parser.add_argument(
        "--block-number",
        type=_pos_int_arg,
        default=None,
        help="Live mode: optional exact Ethereum Mainnet block number to pin (default: latest).",
    )
    parser.add_argument(
        "--sizes-eth",
        "--size-ladder-eth",
        dest="sizes_eth",
        type=_size_ladder_arg,
        default=None,
        help=(
            "Live mode: optional comma-separated positive ETH ladder sizes "
            f"(default: {','.join(str(x) for x in DEFAULT_SIZE_LADDER_ETH)})."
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
        "--snapshot-out",
        "--output-snapshot-json",
        dest="snapshot_out",
        type=Path,
        default=None,
        help="Live mode: optional new output path to save the captured offline-replayable JSON.",
    )
    # Optional 0-RPC Ekubo head-to-head comparison & gas delta (valid in both offline & live).
    parser.add_argument(
        "--wsteth-pools-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed oasis.reth-wsteth-pools-snapshot.v1 JSON for 0-RPC Ekubo "
            "ETH/wstETH head-to-head comparison."
        ),
    )
    parser.add_argument(
        "--fluid-vs-ekubo-gas-delta",
        type=_nonneg_int_arg,
        default=DEFAULT_FLUID_VS_EKUBO_GAS_DELTA,
        help=(
            f"Conservative Fluid minus Ekubo gas overhead in gas units "
            f"(0..{MAX_FLUID_VS_EKUBO_GAS_DELTA}, default: {DEFAULT_FLUID_VS_EKUBO_GAS_DELTA})."
        ),
    )
    # Outputs.
    parser.add_argument(
        "--out-json",
        "--output-json",
        dest="out_json",
        type=Path,
        required=True,
        help="New output path for sealed canonical JSON probe report (refuses overwrites).",
    )
    parser.add_argument(
        "--out-md",
        "--output-md",
        dest="out_md",
        type=Path,
        default=None,
        help="Optional new output path for deterministic zero-float Markdown probe report.",
    )
    return parser


def _validate_mode_and_paths(args: argparse.Namespace) -> bool:
    """Validate mutually exclusive modes, bounds, and preflight all outputs before any I/O."""
    has_offline = args.offline_snapshot_json is not None
    explicit_live = bool(args.live_el)
    has_ledger = args.ledger_path is not None

    if has_offline and (explicit_live or has_ledger):
        raise ValueError("cannot combine --offline-snapshot-json with --live-el or --ledger-path")
    if not has_offline and not explicit_live and not has_ledger:
        raise ValueError(
            "must specify either --offline-snapshot-json (0-RPC offline) or "
            "--ledger-path / --live-el (2-RPC live)"
        )

    is_live = not has_offline
    gas_delta = int(args.fluid_vs_ekubo_gas_delta)
    if not (0 <= gas_delta <= MAX_FLUID_VS_EKUBO_GAS_DELTA):
        raise ValueError(
            f"--fluid-vs-ekubo-gas-delta must be in 0..{MAX_FLUID_VS_EKUBO_GAS_DELTA}, "
            f"got {gas_delta}"
        )

    input_paths: set[Path] = set()
    if args.wsteth_pools_json is not None:
        input_paths.add(args.wsteth_pools_json.resolve(strict=False))

    output_paths: list[tuple[Path, str]] = [(args.out_json, "--out-json")]
    if args.out_md is not None:
        output_paths.append((args.out_md, "--out-md"))

    if is_live:
        if args.ledger_path is None:
            raise ValueError("live probe mode requires --ledger-path")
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
        if args.snapshot_out is not None:
            output_paths.append((args.snapshot_out, "--snapshot-out"))
    else:
        if (
            args.snapshot_out is not None
            or args.block_number is not None
            or args.sizes_eth is not None
        ):
            raise ValueError(
                "--snapshot-out, --block-number, and --sizes-eth are only valid in live mode"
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
    """Validate inputs, run offline or live Fluid probe, self-verify fail-closed, write files."""
    is_live = _validate_mode_and_paths(args)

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
        ladder = DEFAULT_SIZE_LADDER_ETH if args.sizes_eth is None else tuple(args.sizes_eth)
        snapshot_doc, rpc_evidence, redacted_url = probe_live_fluid_wsteth_snapshot(
            ledger_path=args.ledger_path,
            rpc_url=str(args.rpc_url),
            block_number=args.block_number,
            size_ladder_eth=ladder,
            max_requests=int(args.max_requests),
            min_interval_ms=int(args.min_interval_ms),
            http_timeout_s=int(args.http_timeout_s),
            http_post=http_post,
            clock=clock,
            sleep_ms=sleep_ms,
        )
        if args.snapshot_out is not None:
            snapshot_file_sha = sha256_hex(canonical_json(snapshot_doc) + b"\n")
        capture_mode = CAPTURE_MODE_LIVE_EL_PROBE
        requests_used = len(rpc_evidence)
    else:
        snapshot_doc, snapshot_file_sha = _load_strict_regular_json(
            args.offline_snapshot_json, "--offline-snapshot-json"
        )
        capture_mode = CAPTURE_MODE_OFFLINE_SNAPSHOT
        requests_used = 0

    report = build_reth_fluid_wsteth_probe_report(
        snapshot=snapshot_doc,
        optional_wsteth_pools=wsteth_pools_doc,
        capture_mode=capture_mode,
        el_requests_used=requests_used,
        rpc_url_redacted=redacted_url,
        rpc_evidence=rpc_evidence,
        offline_snapshot_file_sha256=snapshot_file_sha,
        wsteth_pools_file_sha256=wsteth_pools_file_sha,
        fluid_vs_ekubo_gas_delta=int(args.fluid_vs_ekubo_gas_delta),
    )

    if not verify_reth_fluid_wsteth_probe_report(report):
        raise RuntimeError("internal self-verification failed for Fluid wstETH probe report")

    md_content: str | None = (
        render_reth_fluid_wsteth_probe_markdown(report) if args.out_md is not None else None
    )

    if is_live and args.snapshot_out is not None:
        _write_exclusive_bytes(
            args.snapshot_out,
            canonical_json(snapshot_doc) + b"\n",
            label="--snapshot-out",
            suffix=".json",
        )
    write_exclusive_canonical_json(args.out_json, report)
    if args.out_md is not None and md_content is not None:
        write_exclusive_markdown(args.out_md, md_content)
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
    except LiveFluidProbeFault as exc:
        print(f"fluid wsteth probe fault: {exc}", file=sys.stderr)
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
    verdict = report["first_hop_adapter_verdict"]
    stdout_summary: dict[str, Any] = {
        "schema": report["schema"],
        "out_json": str(args.out_json),
        "out_md": None if args.out_md is None else str(args.out_md),
        "capture_mode": prov["capture_mode"],
        "el_requests_used": prov["el_requests_used"],
        "block_number": prov["block_number"],
        "verdict": verdict["verdict"],
        "decision_basis": verdict["decision_basis"],
        "crossover_size_eth": verdict["crossover_size_eth"],
        "crossover_size_gross_eth": verdict["crossover_size_gross_eth"],
        "ekubo_depth_cliff_sizes_eth": verdict["ekubo_depth_cliff_sizes_eth"],
        "total_available_wsteth_wei": verdict["total_available_wsteth_wei"],
        "eip170_executor_remaining_bytes": verdict["eip170_executor_remaining_bytes"],
        "eip170_bytecode_margin_protected": verdict["eip170_bytecode_margin_protected"],
        "fluid_quotable_count": summary["fluid_quotable_count"],
        "ekubo_quotable_count": summary["ekubo_quotable_count"],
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
    "LiveFluidProbeFault",
    "MalformedRpcResponse",
    "build_arg_parser",
    "decode_block_header",
    "execute_cli",
    "main",
    "probe_live_fluid_wsteth_snapshot",
    "redact_rpc_url",
    "write_exclusive_canonical_json",
    "write_exclusive_markdown",
]


if __name__ == "__main__":
    raise SystemExit(main())
