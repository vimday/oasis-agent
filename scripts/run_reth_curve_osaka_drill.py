#!/usr/bin/env python3
"""Local Loopback Osaka Anvil Curve CryptoSwap Gas & 0-Wei Output Parity Drill CLI.

Empirically calibrates real Ethereum Mainnet EVM gas and 0-wei output parity for
``Curve 0x2570f1bd5d2735314fc102eb12fc1afe9e6e7193.exchange(0, 1, dx, 0)`` (``wstETH -> rETH``),
``wstETH.approve``, and ``RocketTokenRETH.burn`` against both ``Curve.get_dy`` and the
conservative offline ``CurveLadderOracle`` piecewise-linear lower bound
(``schema = "oasis.reth-curve-osaka-gas-drill.v1"``).

Supports TWO mutually exclusive modes:

1. **0-RPC Offline Fixture Mode** (``--offline-fixture-json <path>``):
   - Loads a regular non-symlink fixture (``oasis.reth-curve-osaka-gas-drill-fixture.v1``) or an
     already-sealed ``oasis.reth-curve-osaka-gas-drill.v1`` report without spawning Anvil or
     making any network I/O, optionally cross-checking against ``--curve-venues-json``.
2. **Live Local Loopback Osaka Anvil Fork Mode** (``--live-osaka-fork``):
   - Resolves local ``anvil`` or ``docker`` Osaka Anvil backend (``--anvil-mode auto|docker|host``),
     spawns an ephemeral loopback ``127.0.0.1`` Osaka fork pinned to ``--fork-block-number`` (or
     inherited from ``--curve-venues-json``) via ``--fork-url https://ethereum-rpc.publicnode.com``,
     verifies ``eth_chainId == 1``, ``fork_block_hash``, and Curve ``coins(0)/coins(1)`` identity,
     runs isolated ``evm_snapshot`` / ``evm_revert`` per-size drills using
     ``anvil_impersonateAccount`` + ``anvil_setBalance`` strictly on ``127.0.0.1`` loopback ONLY,
     and cleanly tears down Anvil in ``finally:``.

Hard safety invariants:
- ZERO private keys, ZERO signing, ZERO raw signed transactions, ZERO mainnet broadcasts, ZERO
  paid RPC (``rpc_cost_usd_micros: 0``), NEVER reads ``.env`` (``trust_env=False``).
- Enforces strict loopback ``http://127.0.0.1:<port>`` / ``http://localhost:<port>`` before EVERY
  Anvil RPC call; refuses any non-loopback endpoint fail-closed.
- 100% pure Python ``int`` accounting (ZERO ``float``, ZERO ``assert``, ZERO true-division ``/``).
- Exclusive atomic output writes (``O_CREAT | O_EXCL | O_NOFOLLOW`` staging + ``os.link`` publish;
  refuses symlinks, symlink ancestors, input/output aliasing, and overwrites).
- Permanently locks ``shadow_only: true``, ``observation_only: true``, ``local_fork_only: true``,
  ``rpc_cost_usd_micros: 0``, ``execution_eligible: false``, ``release_permitted: false``,
  ``promotion_evaluated: false``, and ``counts_toward_direct_5bps_gate: false``.
"""

import argparse
import os
import re
import secrets
import shutil
import socket
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final, Literal
from urllib.parse import urlsplit

import httpx

# Keep the direct script entry point usable outside the repository working directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent import commands
from oasis_agent.fastpath.reth_curve_osaka_drill import (
    ANVIL_BACKEND_OFFLINE,
    CAPTURE_MODE_LIVE_OSAKA_FORK,
    CAPTURE_MODE_OFFLINE_FIXTURE,
    CHAIN_ID,
    CURVE_COINS_RETH_INDEX,
    CURVE_COINS_WSTETH_INDEX,
    CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
    DEFAULT_DRILL_CALLER_ADDRESS,
    DEFAULT_DRILL_SIZES_ETH,
    DEFAULT_EKUBO_FIRST_HOP_OVERHEAD_GAS,
    DEFAULT_HARDFORK,
    DEFAULT_WSTETH_DONOR_ADDRESS,
    DRILL_SCHEMA,
    MAX_EKUBO_FIRST_HOP_OVERHEAD_GAS,
    MIN_EKUBO_FIRST_HOP_OVERHEAD_GAS,
    RETH_ADDRESS,
    SUPPORTED_HARDFORKS,
    WAD,
    WSTETH_ADDRESS,
    ZERO_HASH32,
    CurveSizeDrillObservation,
    build_reth_curve_osaka_drill_report,
    compute_curve_size_dx_wsteth_wei,
    decode_address_return,
    decode_uint256_return,
    encode_curve_balances_calldata,
    encode_curve_coins_calldata,
    encode_curve_exchange_calldata,
    encode_curve_get_dy_calldata,
    encode_erc20_approve_calldata,
    encode_erc20_balance_of_calldata,
    encode_erc20_transfer_calldata,
    encode_reth_burn_calldata,
    encode_reth_get_eth_value_calldata,
    encode_reth_get_exchange_rate_calldata,
    encode_steth_per_token_calldata,
    parse_drill_sizes_eth_csv,
    render_reth_curve_osaka_drill_markdown,
    validate_drill_sizes_eth,
    validate_loopback_rpc_url,
    verify_reth_curve_osaka_drill_report,
)
from oasis_agent.fastpath.reth_curve_venues import verify_reth_curve_venues_probe_report
from oasis_agent.fastpath.reth_saturn_unlock_calendar import StrictJsonError, strict_json_loads
from oasis_agent.models.common import canonical_json, sha256_hex

OFFLINE_FIXTURE_SCHEMA: Final[str] = "oasis.reth-curve-osaka-gas-drill-fixture.v1"

DEFAULT_FORK_URL: Final[str] = "https://ethereum-rpc.publicnode.com"
DEFAULT_DOCKER_IMAGE: Final[str] = "ghcr.io/foundry-rs/foundry:latest"
LIVE_OSAKA_ANVIL_MODES: Final[tuple[str, ...]] = ("auto", "docker", "host")
DEFAULT_ANVIL_MODE: Final[str] = "auto"
DEFAULT_STARTUP_TIMEOUT_S: Final[int] = 45
MIN_STARTUP_TIMEOUT_S: Final[int] = 1
MAX_STARTUP_TIMEOUT_S: Final[int] = 600
DEFAULT_RPC_TIMEOUT_S: Final[int] = 20
MIN_RPC_TIMEOUT_S: Final[int] = 1
MAX_RPC_TIMEOUT_S: Final[int] = 300
MAX_INPUT_FILE_BYTES: Final[int] = 32 * 1024 * 1024
MAX_RPC_RESPONSE_BYTES: Final[int] = 16 * 1024 * 1024
_EXCLUSIVE_STAGE_ATTEMPTS: Final[int] = 16

# Explicit transaction gas limits (all well below Osaka EIP-7825 16,777,216 tx gas cap).
_TRANSFER_GAS_LIMIT: Final[int] = 200_000
_APPROVE_GAS_LIMIT: Final[int] = 150_000
_CURVE_EXCHANGE_GAS_LIMIT: Final[int] = 1_500_000
_RETH_BURN_GAS_LIMIT: Final[int] = 500_000
_DONOR_ETH_FUNDING_WEI: Final[int] = 10 * WAD
_CALLER_ETH_FUNDING_WEI: Final[int] = 100 * WAD
_RETH_COLLATERAL_BUFFER_WEI: Final[int] = 10 * WAD
_MAX_RECEIPT_POLLS: Final[int] = 30
_MIN_MAX_FEE_WEI: Final[int] = 2_000_000_000

_HEX_QTY_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{1,64}$")
_HEX_DATA_RE: Final[re.Pattern[str]] = re.compile(r"^0x(?:[0-9a-fA-F]{2})*$")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{64}$")
_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{40}$")

type LoopbackRpcCall = Callable[[str, Sequence[Any]], Any]
type AnvilBackend = Literal["local", "docker"]


class LoopbackAnvilRpcError(RuntimeError):
    """JSON-RPC error returned by the local loopback Osaka Anvil instance."""

    def __init__(self, method: str, message: str, *, code: int | None = None) -> None:
        super().__init__(f"local Anvil RPC {method} error ({code}): {message}")
        self.method = method
        self.rpc_message = message
        self.code = code


# ---------------------------------------------------------------------------
# Pure-integer CLI parsers & symlink-safe exclusive file I/O
# ---------------------------------------------------------------------------


def _sleep_s_int(seconds: int) -> None:
    if seconds > 0:
        time.sleep(seconds)


def _nonneg_int_arg(text: str) -> int:
    if not text or not text.isdigit() or not text.isascii():
        raise argparse.ArgumentTypeError(f"expected non-negative base-10 integer, got {text!r}")
    return int(text, 10)


def _pos_int_arg(text: str) -> int:
    val = _nonneg_int_arg(text)
    if val < 1:
        raise argparse.ArgumentTypeError(f"expected positive base-10 integer, got {text!r}")
    return val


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
        candidate = parent.joinpath(f".tmp-curve-osaka-drill-{nonce}{suffix}")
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


def _check_no_output_aliasing(
    output_json: Path,
    output_md: Path | None,
    input_paths: Sequence[Path | None],
) -> None:
    out_json_abs = output_json.absolute()
    if output_md is not None and out_json_abs == output_md.absolute():
        raise ValueError("--output-json and --output-md must not reference the same path")
    for inp in input_paths:
        if inp is None:
            continue
        inp_abs = inp.absolute()
        if inp_abs == out_json_abs:
            raise ValueError(f"--output-json must not alias input path: {inp}")
        if output_md is not None and inp_abs == output_md.absolute():
            raise ValueError(f"--output-md must not alias input path: {inp}")


# ---------------------------------------------------------------------------
# Fork URL validation, redaction & Osaka Anvil backend resolution
# ---------------------------------------------------------------------------


def validate_fork_url(url: str) -> str:
    """Validate upstream fork URL, rejecting credentials, query strings, and non-HTTPS."""
    if type(url) is not str or not url.strip():
        raise ValueError("fork URL must be a non-empty string")
    cleaned = url.strip()
    is_https = cleaned.startswith("https://")
    is_loopback_http = cleaned.startswith("http://127.0.0.1:") or cleaned.startswith(
        "http://localhost:"
    )
    if not (is_https or is_loopback_http):
        raise ValueError("fork URL must use https:// (or loopback http://127.0.0.1/localhost)")
    if "@" in cleaned or "?" in cleaned or "#" in cleaned:
        raise ValueError("fork URL must not contain userinfo, query string, or fragment")
    parsed = urlsplit(cleaned)
    if not parsed.hostname:
        raise ValueError("fork URL missing hostname")
    return cleaned


def redact_fork_url(url: str) -> str:
    """Return scheme + host (+ port) with path, userinfo, query, and fragment redacted."""
    if type(url) is not str or not url.strip():
        return "<empty-url>"
    parsed = urlsplit(url.strip())
    if not parsed.scheme or not parsed.hostname:
        return "<redacted-url>"
    host = parsed.hostname
    if ":" in host:
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port is not None else ""
    redacted = f"{parsed.scheme}://{host}{port}"
    if parsed.path and parsed.path != "/":
        redacted += "/<redacted>"
    return redacted


def resolve_live_osaka_anvil_backend(
    mode: str,
    *,
    which_fn: Callable[[str], str | None] | None = None,
) -> AnvilBackend:
    """Resolve ``auto|docker|host`` into ``local|docker`` Osaka Anvil backend."""
    if mode not in LIVE_OSAKA_ANVIL_MODES:
        raise ValueError(f"--anvil-mode must be one of {LIVE_OSAKA_ANVIL_MODES}, got {mode!r}")
    resolver = shutil.which if which_fn is None else which_fn
    has_anvil = resolver("anvil") is not None
    has_docker = resolver("docker") is not None
    if mode == "host":
        if not has_anvil:
            raise RuntimeError("requested --anvil-mode host, but `anvil` is not on PATH")
        return "local"
    if mode == "docker":
        if not has_docker:
            raise RuntimeError("requested --anvil-mode docker, but `docker` is not on PATH")
        return "docker"
    if has_anvil:
        return "local"
    if has_docker:
        return "docker"
    raise RuntimeError("requested --anvil-mode auto, but neither `anvil` nor `docker` is on PATH")


def _find_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def build_osaka_anvil_command(
    *,
    backend: AnvilBackend,
    port: int,
    fork_url: str,
    fork_block_number: int,
    hardfork: str = DEFAULT_HARDFORK,
    docker_image: str = DEFAULT_DOCKER_IMAGE,
    container_name: str | None = None,
) -> tuple[list[str], str | None]:
    """Construct loopback-bound Osaka Anvil command permitted by ``oasis_agent.commands``."""
    if type(port) is not int or port < 1 or port > 65535:
        raise ValueError(f"port must be in 1..65535, got {port!r}")
    if type(fork_block_number) is not int or fork_block_number < 1:
        raise ValueError(f"fork_block_number must be >= 1, got {fork_block_number!r}")
    if hardfork not in SUPPORTED_HARDFORKS:
        raise ValueError(f"unsupported hardfork: {hardfork!r}")
    safe_url = validate_fork_url(fork_url)
    if backend == "local":
        cmd = [
            "anvil",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--hardfork",
            hardfork,
            "--chain-id",
            str(CHAIN_ID),
            "--fork-url",
            safe_url,
            "--fork-block-number",
            str(fork_block_number),
            "--silent",
        ]
        return cmd, None
    name = container_name or f"oasis-drill-{secrets.token_hex(6)}"
    cmd = commands.docker_anvil(
        name=name,
        image=docker_image,
        port=port,
        chain_id=CHAIN_ID,
        hardfork=hardfork,
        fork_url=safe_url,
        block=fork_block_number,
    )
    return cmd, name


# ---------------------------------------------------------------------------
# Strict local loopback JSON-RPC client (zero floats, zero .env, fail-closed)
# ---------------------------------------------------------------------------


def _parse_hex_int(value: object, label: str) -> int:
    if type(value) is not str or _HEX_QTY_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a 0x hex quantity, got {value!r}")
    return int(value, 16)


def _parse_hex_bytes(value: object, label: str) -> bytes:
    if type(value) is not str or _HEX_DATA_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be even-length 0x hex bytes, got {value!r}")
    return bytes.fromhex(value[2:])


def _parse_hash32(value: object, label: str) -> str:
    if type(value) is not str or _HASH32_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a 32-byte 0x hex hash, got {value!r}")
    return value.lower()


def _make_loopback_http_rpc_call(
    local_rpc_url: str,
    *,
    rpc_timeout_s: int = DEFAULT_RPC_TIMEOUT_S,
) -> tuple[LoopbackRpcCall, Callable[[], None]]:
    safe_url = validate_loopback_rpc_url(local_rpc_url)
    if type(rpc_timeout_s) is not int or not (
        MIN_RPC_TIMEOUT_S <= rpc_timeout_s <= MAX_RPC_TIMEOUT_S
    ):
        raise ValueError(
            f"rpc_timeout_s must be in {MIN_RPC_TIMEOUT_S}..{MAX_RPC_TIMEOUT_S}, "
            f"got {rpc_timeout_s!r}"
        )
    client = httpx.Client(
        trust_env=False,
        follow_redirects=False,
        timeout=rpc_timeout_s,
    )
    req_counter = 0

    def _call(method: str, params: Sequence[Any]) -> Any:
        nonlocal req_counter
        # Re-verify loopback target on every call.
        checked_url = validate_loopback_rpc_url(safe_url)
        req_counter += 1
        payload = {
            "jsonrpc": "2.0",
            "id": req_counter,
            "method": method,
            "params": list(params),
        }
        response = client.post(
            checked_url,
            content=canonical_json(payload),
            headers={"content-type": "application/json"},
        )
        if response.status_code != 200:
            raise RuntimeError(f"local Anvil RPC HTTP {response.status_code} on method {method}")
        raw_bytes = response.content
        if len(raw_bytes) > MAX_RPC_RESPONSE_BYTES:
            raise RuntimeError(f"local Anvil RPC response exceeded byte limit on {method}")
        doc = strict_json_loads(raw_bytes)
        if not isinstance(doc, Mapping):
            raise RuntimeError(f"malformed local Anvil JSON-RPC envelope on {method}")
        err = doc.get("error")
        if err is not None:
            if isinstance(err, Mapping):
                msg = str(err.get("message", "unknown rpc error"))
                code_raw = err.get("code")
                code_val = code_raw if type(code_raw) is int else None
                raise LoopbackAnvilRpcError(method, msg, code=code_val)
            raise LoopbackAnvilRpcError(method, str(err))
        if "result" not in doc:
            raise RuntimeError(f"missing result field in local Anvil RPC response on {method}")
        return doc["result"]

    return _call, client.close


def _eth_call_bytes(
    rpc: LoopbackRpcCall,
    *,
    to: str,
    data: bytes,
    block_tag: str = "latest",
) -> bytes:
    raw = rpc("eth_call", [{"to": to, "data": "0x" + data.hex()}, block_tag])
    return _parse_hex_bytes(raw, "eth_call result")


def _send_impersonated_tx_and_wait(
    rpc: LoopbackRpcCall,
    *,
    sender: str,
    to: str,
    data: bytes,
    gas_limit: int,
    max_fee_per_gas_wei: int,
    sleep_fn: Callable[[int], None] = _sleep_s_int,
) -> Mapping[str, Any]:
    tx_hash_raw = rpc(
        "eth_sendTransaction",
        [
            {
                "from": sender,
                "to": to,
                "data": "0x" + data.hex(),
                "gas": hex(gas_limit),
                "maxFeePerGas": hex(max_fee_per_gas_wei),
                "maxPriorityFeePerGas": "0x0",
            }
        ],
    )
    tx_hash = _parse_hash32(tx_hash_raw, "eth_sendTransaction hash")
    for poll_idx in range(_MAX_RECEIPT_POLLS):
        receipt = rpc("eth_getTransactionReceipt", [tx_hash])
        if receipt is not None:
            if not isinstance(receipt, Mapping):
                raise RuntimeError(f"malformed transaction receipt for {tx_hash}")
            return receipt
        if poll_idx + 1 < _MAX_RECEIPT_POLLS:
            sleep_fn(1)
    raise RuntimeError(f"timed out waiting for local Anvil receipt for {tx_hash}")


def _sanitize_revert_reason(prefix: str, detail: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.: -]+", " ", detail).strip()
    if len(cleaned) > 120:
        cleaned = cleaned[:120].rstrip()
    return f"{prefix}: {cleaned}" if cleaned else prefix


# ---------------------------------------------------------------------------
# Core live local loopback Osaka Anvil drill execution
# ---------------------------------------------------------------------------


def run_curve_osaka_drill_on_rpc(
    *,
    local_rpc_url: str,
    anvil_backend: AnvilBackend,
    fork_url_redacted: str,
    hardfork: str = DEFAULT_HARDFORK,
    sizes_eth: Sequence[int] = DEFAULT_DRILL_SIZES_ETH,
    expected_fork_block_number: int | None = None,
    expected_fork_block_hash: str | None = None,
    wsteth_donor_address: str = DEFAULT_WSTETH_DONOR_ADDRESS,
    drill_caller_address: str = DEFAULT_DRILL_CALLER_ADDRESS,
    ekubo_first_hop_overhead_gas: int = DEFAULT_EKUBO_FIRST_HOP_OVERHEAD_GAS,
    curve_venues_report: Mapping[str, Any] | None = None,
    curve_venues_file_sha256: str | None = None,
    rpc_call: LoopbackRpcCall | None = None,
    rpc_timeout_s: int = DEFAULT_RPC_TIMEOUT_S,
    sleep_fn: Callable[[int], None] = _sleep_s_int,
) -> dict[str, Any]:
    """Execute per-size ``evm_snapshot``/``evm_revert`` Curve + rETH.burn drill on local Anvil."""
    safe_local_url = validate_loopback_rpc_url(local_rpc_url)
    validated_sizes = validate_drill_sizes_eth(sizes_eth)
    if _ADDR_RE.fullmatch(wsteth_donor_address) is None:
        raise ValueError(f"invalid wsteth_donor_address: {wsteth_donor_address!r}")
    if _ADDR_RE.fullmatch(drill_caller_address) is None:
        raise ValueError(f"invalid drill_caller_address: {drill_caller_address!r}")
    donor_lower = wsteth_donor_address.lower()
    caller_lower = drill_caller_address.lower()

    if expected_fork_block_hash is not None:
        expected_fork_block_hash = _parse_hash32(
            expected_fork_block_hash, "expected_fork_block_hash"
        )
        if expected_fork_block_hash == ZERO_HASH32:
            raise ValueError("expected_fork_block_hash must not be zero")

    if curve_venues_report is not None and not verify_reth_curve_venues_probe_report(
        curve_venues_report
    ):
        raise ValueError("curve_venues_report failed verify_reth_curve_venues_probe_report")

    close_client: Callable[[], None] | None = None
    if rpc_call is None:
        rpc, close_client = _make_loopback_http_rpc_call(
            safe_local_url, rpc_timeout_s=rpc_timeout_s
        )
    else:
        rpc = rpc_call

    try:
        # 1. Verify chain ID == 1 and pinned fork block metadata.
        chain_id = _parse_hex_int(rpc("eth_chainId", []), "eth_chainId")
        if chain_id != CHAIN_ID:
            raise RuntimeError(f"unexpected Anvil chain_id: got {chain_id}, expected {CHAIN_ID}")

        block_obj = rpc("eth_getBlockByNumber", ["latest", False])
        if not isinstance(block_obj, Mapping):
            raise RuntimeError("eth_getBlockByNumber('latest') returned non-object")
        fork_block_number = _parse_hex_int(block_obj.get("number"), "block.number")
        fork_block_hash = _parse_hash32(block_obj.get("hash"), "block.hash")
        fork_parent_hash = _parse_hash32(block_obj.get("parentHash"), "block.parentHash")
        fork_block_timestamp = _parse_hex_int(block_obj.get("timestamp"), "block.timestamp")
        raw_base_fee = block_obj.get("baseFeePerGas", "0x0")
        fork_base_fee_wei = _parse_hex_int(raw_base_fee, "block.baseFeePerGas")

        if expected_fork_block_number is not None and (
            fork_block_number != expected_fork_block_number
        ):
            raise RuntimeError(
                f"fork block number mismatch: got {fork_block_number}, "
                f"expected {expected_fork_block_number}"
            )
        if expected_fork_block_hash is not None and fork_block_hash != expected_fork_block_hash:
            raise RuntimeError(
                f"fork block hash mismatch: got {fork_block_hash}, "
                f"expected {expected_fork_block_hash}"
            )
        if curve_venues_report is not None:
            cv_prov = curve_venues_report["provenance"]
            if (
                int(cv_prov["block_number"]) == fork_block_number
                and str(cv_prov["block_hash"]) != fork_block_hash
            ):
                raise RuntimeError(
                    f"same-block hash drift vs curve_venues_report: fork={fork_block_hash}, "
                    f"probe={cv_prov['block_hash']}"
                )

        # 2. Verify Curve pool coin identity, protocol rates, clean EOA caller, & donor depth.
        coin0 = decode_address_return(
            _eth_call_bytes(
                rpc,
                to=CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
                data=encode_curve_coins_calldata(CURVE_COINS_WSTETH_INDEX),
            ),
            "Curve.coins(0)",
        )
        coin1 = decode_address_return(
            _eth_call_bytes(
                rpc,
                to=CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
                data=encode_curve_coins_calldata(CURVE_COINS_RETH_INDEX),
            ),
            "Curve.coins(1)",
        )
        if coin0 != WSTETH_ADDRESS or coin1 != RETH_ADDRESS:
            raise RuntimeError(
                f"Curve pool coin identity mismatch: got ({coin0}, {coin1}), "
                f"expected ({WSTETH_ADDRESS}, {RETH_ADDRESS})"
            )

        curve_wsteth_reserve_wei = decode_uint256_return(
            _eth_call_bytes(
                rpc,
                to=CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
                data=encode_curve_balances_calldata(CURVE_COINS_WSTETH_INDEX),
            ),
            "Curve.balances(0)",
        )
        curve_reth_reserve_wei = decode_uint256_return(
            _eth_call_bytes(
                rpc,
                to=CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
                data=encode_curve_balances_calldata(CURVE_COINS_RETH_INDEX),
            ),
            "Curve.balances(1)",
        )
        steth_per_token_wad = decode_uint256_return(
            _eth_call_bytes(rpc, to=WSTETH_ADDRESS, data=encode_steth_per_token_calldata()),
            "wstETH.stEthPerToken()",
        )
        reth_exchange_rate_wad = decode_uint256_return(
            _eth_call_bytes(rpc, to=RETH_ADDRESS, data=encode_reth_get_exchange_rate_calldata()),
            "rETH.getExchangeRate()",
        )

        caller_code = _parse_hex_bytes(
            rpc("eth_getCode", [caller_lower, "latest"]), "eth_getCode(caller)"
        )
        if caller_code:
            raise RuntimeError(
                f"drill caller {caller_lower} must be a zero-code EOA on the fork, "
                f"found {len(caller_code)} bytes"
            )
        initial_caller_reth = decode_uint256_return(
            _eth_call_bytes(
                rpc, to=RETH_ADDRESS, data=encode_erc20_balance_of_calldata(caller_lower)
            ),
            "rETH.balanceOf(caller)",
        )
        if initial_caller_reth != 0:
            raise RuntimeError(
                f"drill caller {caller_lower} must start with 0 rETH, got {initial_caller_reth}"
            )

        donor_wsteth_balance_wei = decode_uint256_return(
            _eth_call_bytes(
                rpc, to=WSTETH_ADDRESS, data=encode_erc20_balance_of_calldata(donor_lower)
            ),
            "wstETH.balanceOf(donor)",
        )
        max_dx_needed = compute_curve_size_dx_wsteth_wei(max(validated_sizes), steth_per_token_wad)
        if donor_wsteth_balance_wei < max_dx_needed:
            raise RuntimeError(
                f"wstETH donor {donor_lower} balance {donor_wsteth_balance_wei} < "
                f"max required dx {max_dx_needed}"
            )

        # 3. Take clean pre-drill snapshot and run each size in strict snapshot isolation.
        snapshot_id = rpc("evm_snapshot", [])
        if type(snapshot_id) is not str or not snapshot_id.startswith("0x"):
            raise RuntimeError(f"invalid evm_snapshot id: {snapshot_id!r}")

        tx_max_fee_wei = max(fork_base_fee_wei * 4 + 1_000_000_000, _MIN_MAX_FEE_WEI)
        observations: list[CurveSizeDrillObservation] = []

        for size_eth in validated_sizes:
            reverted = rpc("evm_revert", [snapshot_id])
            if reverted is not True:
                raise RuntimeError(f"evm_revert failed before size {size_eth} ETH")
            snapshot_id = rpc("evm_snapshot", [])
            if type(snapshot_id) is not str or not snapshot_id.startswith("0x"):
                raise RuntimeError(f"invalid evm_snapshot id after revert: {snapshot_id!r}")

            dx_wsteth_wei = compute_curve_size_dx_wsteth_wei(size_eth, steth_per_token_wad)

            # 3a. Read-only Curve.get_dy(0, 1, dx) BEFORE any state mutation.
            try:
                get_dy_reth_wei = decode_uint256_return(
                    _eth_call_bytes(
                        rpc,
                        to=CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
                        data=encode_curve_get_dy_calldata(
                            CURVE_COINS_WSTETH_INDEX, CURVE_COINS_RETH_INDEX, dx_wsteth_wei
                        ),
                    ),
                    f"Curve.get_dy({size_eth} ETH)",
                )
            except LoopbackAnvilRpcError as exc:
                observations.append(
                    CurveSizeDrillObservation(
                        size_eth=size_eth,
                        dx_wsteth_wei=dx_wsteth_wei,
                        executed=False,
                        revert_reason=_sanitize_revert_reason("get_dy_reverted", exc.rpc_message),
                    )
                )
                continue

            # 3b. Local loopback fork ONLY: transfer dx wstETH from donor to clean EOA caller.
            donor_eth_before = _parse_hex_int(
                rpc("eth_getBalance", [donor_lower, "latest"]), "eth_getBalance(donor)"
            )
            rpc(
                "anvil_setBalance",
                [donor_lower, hex(donor_eth_before + _DONOR_ETH_FUNDING_WEI)],
            )
            rpc("anvil_impersonateAccount", [donor_lower])
            try:
                transfer_receipt = _send_impersonated_tx_and_wait(
                    rpc,
                    sender=donor_lower,
                    to=WSTETH_ADDRESS,
                    data=encode_erc20_transfer_calldata(caller_lower, dx_wsteth_wei),
                    gas_limit=_TRANSFER_GAS_LIMIT,
                    max_fee_per_gas_wei=tx_max_fee_wei,
                    sleep_fn=sleep_fn,
                )
                if _parse_hex_int(transfer_receipt.get("status"), "transfer.status") != 1:
                    raise RuntimeError(
                        f"local fork wstETH.transfer from donor failed for size {size_eth} ETH"
                    )
            finally:
                rpc("anvil_stopImpersonatingAccount", [donor_lower])

            caller_wsteth = decode_uint256_return(
                _eth_call_bytes(
                    rpc, to=WSTETH_ADDRESS, data=encode_erc20_balance_of_calldata(caller_lower)
                ),
                "wstETH.balanceOf(caller)",
            )
            if caller_wsteth < dx_wsteth_wei:
                raise RuntimeError(
                    f"caller wstETH balance {caller_wsteth} < dx {dx_wsteth_wei} after transfer"
                )

            # 3c. Impersonate clean EOA caller: wstETH.approve -> Curve.exchange -> rETH.burn.
            rpc("anvil_setBalance", [caller_lower, hex(_CALLER_ETH_FUNDING_WEI)])
            rpc("anvil_impersonateAccount", [caller_lower])
            try:
                approve_receipt = _send_impersonated_tx_and_wait(
                    rpc,
                    sender=caller_lower,
                    to=WSTETH_ADDRESS,
                    data=encode_erc20_approve_calldata(
                        CURVE_WSTETH_RETH_CRYPTO_ADDRESS, dx_wsteth_wei
                    ),
                    gas_limit=_APPROVE_GAS_LIMIT,
                    max_fee_per_gas_wei=tx_max_fee_wei,
                    sleep_fn=sleep_fn,
                )
                if _parse_hex_int(approve_receipt.get("status"), "approve.status") != 1:
                    raise RuntimeError(f"wstETH.approve reverted for size {size_eth} ETH")
                approve_gas_used = _parse_hex_int(approve_receipt.get("gasUsed"), "approve.gasUsed")

                reth_bal_before = decode_uint256_return(
                    _eth_call_bytes(
                        rpc, to=RETH_ADDRESS, data=encode_erc20_balance_of_calldata(caller_lower)
                    ),
                    "rETH.balanceOf(caller) pre-exchange",
                )
                if reth_bal_before != 0:
                    raise RuntimeError(
                        f"caller pre-exchange rETH balance must be 0, got {reth_bal_before}"
                    )

                try:
                    exchange_receipt = _send_impersonated_tx_and_wait(
                        rpc,
                        sender=caller_lower,
                        to=CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
                        data=encode_curve_exchange_calldata(
                            CURVE_COINS_WSTETH_INDEX,
                            CURVE_COINS_RETH_INDEX,
                            dx_wsteth_wei,
                            0,
                        ),
                        gas_limit=_CURVE_EXCHANGE_GAS_LIMIT,
                        max_fee_per_gas_wei=tx_max_fee_wei,
                        sleep_fn=sleep_fn,
                    )
                except LoopbackAnvilRpcError as exc:
                    observations.append(
                        CurveSizeDrillObservation(
                            size_eth=size_eth,
                            dx_wsteth_wei=dx_wsteth_wei,
                            executed=False,
                            get_dy_reth_wei=get_dy_reth_wei,
                            wsteth_approve_gas_used=approve_gas_used,
                            revert_reason=_sanitize_revert_reason(
                                "curve_exchange_reverted", exc.rpc_message
                            ),
                        )
                    )
                    continue

                if _parse_hex_int(exchange_receipt.get("status"), "exchange.status") != 1:
                    observations.append(
                        CurveSizeDrillObservation(
                            size_eth=size_eth,
                            dx_wsteth_wei=dx_wsteth_wei,
                            executed=False,
                            get_dy_reth_wei=get_dy_reth_wei,
                            wsteth_approve_gas_used=approve_gas_used,
                            revert_reason="curve_exchange_reverted_status_0",
                        )
                    )
                    continue

                exchange_gas_used = _parse_hex_int(
                    exchange_receipt.get("gasUsed"), "exchange.gasUsed"
                )
                reth_bal_after = decode_uint256_return(
                    _eth_call_bytes(
                        rpc, to=RETH_ADDRESS, data=encode_erc20_balance_of_calldata(caller_lower)
                    ),
                    "rETH.balanceOf(caller) post-exchange",
                )
                evm_actual_reth_out_wei = reth_bal_after - reth_bal_before
                if evm_actual_reth_out_wei <= 0:
                    observations.append(
                        CurveSizeDrillObservation(
                            size_eth=size_eth,
                            dx_wsteth_wei=dx_wsteth_wei,
                            executed=False,
                            get_dy_reth_wei=get_dy_reth_wei,
                            wsteth_approve_gas_used=approve_gas_used,
                            revert_reason="curve_exchange_zero_reth_out",
                        )
                    )
                    continue

                # 3d. Seed RocketTokenRETH ETH balance on local fork and measure rETH.burn gas.
                reth_get_eth_value_wei = decode_uint256_return(
                    _eth_call_bytes(
                        rpc,
                        to=RETH_ADDRESS,
                        data=encode_reth_get_eth_value_calldata(evm_actual_reth_out_wei),
                    ),
                    "rETH.getEthValue(evm_actual_reth_out_wei)",
                )
                reth_contract_eth_before = _parse_hex_int(
                    rpc("eth_getBalance", [RETH_ADDRESS, "latest"]), "eth_getBalance(rETH)"
                )
                rpc(
                    "anvil_setBalance",
                    [
                        RETH_ADDRESS,
                        hex(
                            reth_contract_eth_before
                            + reth_get_eth_value_wei
                            + _RETH_COLLATERAL_BUFFER_WEI
                        ),
                    ],
                )
                caller_eth_before_burn = _parse_hex_int(
                    rpc("eth_getBalance", [caller_lower, "latest"]),
                    "eth_getBalance(caller) pre-burn",
                )

                try:
                    burn_receipt = _send_impersonated_tx_and_wait(
                        rpc,
                        sender=caller_lower,
                        to=RETH_ADDRESS,
                        data=encode_reth_burn_calldata(evm_actual_reth_out_wei),
                        gas_limit=_RETH_BURN_GAS_LIMIT,
                        max_fee_per_gas_wei=tx_max_fee_wei,
                        sleep_fn=sleep_fn,
                    )
                except LoopbackAnvilRpcError as exc:
                    observations.append(
                        CurveSizeDrillObservation(
                            size_eth=size_eth,
                            dx_wsteth_wei=dx_wsteth_wei,
                            executed=False,
                            get_dy_reth_wei=get_dy_reth_wei,
                            wsteth_approve_gas_used=approve_gas_used,
                            revert_reason=_sanitize_revert_reason(
                                "reth_burn_reverted", exc.rpc_message
                            ),
                        )
                    )
                    continue

                if _parse_hex_int(burn_receipt.get("status"), "burn.status") != 1:
                    observations.append(
                        CurveSizeDrillObservation(
                            size_eth=size_eth,
                            dx_wsteth_wei=dx_wsteth_wei,
                            executed=False,
                            get_dy_reth_wei=get_dy_reth_wei,
                            wsteth_approve_gas_used=approve_gas_used,
                            revert_reason="reth_burn_reverted_status_0",
                        )
                    )
                    continue

                burn_gas_used = _parse_hex_int(burn_receipt.get("gasUsed"), "burn.gasUsed")
                burn_eff_gas_price_wei = _parse_hex_int(
                    burn_receipt.get("effectiveGasPrice", "0x0"), "burn.effectiveGasPrice"
                )
                caller_eth_after_burn = _parse_hex_int(
                    rpc("eth_getBalance", [caller_lower, "latest"]),
                    "eth_getBalance(caller) post-burn",
                )
                caller_reth_residual = decode_uint256_return(
                    _eth_call_bytes(
                        rpc, to=RETH_ADDRESS, data=encode_erc20_balance_of_calldata(caller_lower)
                    ),
                    "rETH.balanceOf(caller) post-burn",
                )
                burn_tx_fee_wei = burn_gas_used * burn_eff_gas_price_wei
                evm_eth_redeemed_wei = (
                    caller_eth_after_burn - caller_eth_before_burn + burn_tx_fee_wei
                )

                observations.append(
                    CurveSizeDrillObservation(
                        size_eth=size_eth,
                        dx_wsteth_wei=dx_wsteth_wei,
                        executed=True,
                        get_dy_reth_wei=get_dy_reth_wei,
                        evm_actual_reth_out_wei=evm_actual_reth_out_wei,
                        wsteth_approve_gas_used=approve_gas_used,
                        curve_exchange_gas_used=exchange_gas_used,
                        reth_burn_gas_used=burn_gas_used,
                        reth_get_eth_value_wei=reth_get_eth_value_wei,
                        evm_eth_redeemed_wei=evm_eth_redeemed_wei,
                        caller_reth_residual_wei=caller_reth_residual,
                    )
                )
            finally:
                rpc("anvil_stopImpersonatingAccount", [caller_lower])

        report = build_reth_curve_osaka_drill_report(
            capture_mode=CAPTURE_MODE_LIVE_OSAKA_FORK,
            anvil_backend=anvil_backend,
            hardfork=hardfork,
            chain_id=chain_id,
            fork_block_number=fork_block_number,
            fork_block_hash=fork_block_hash,
            fork_parent_hash=fork_parent_hash,
            fork_block_timestamp=fork_block_timestamp,
            fork_base_fee_wei=fork_base_fee_wei,
            coin0_address=coin0,
            coin1_address=coin1,
            curve_wsteth_reserve_wei=curve_wsteth_reserve_wei,
            curve_reth_reserve_wei=curve_reth_reserve_wei,
            steth_per_token_wad=steth_per_token_wad,
            reth_exchange_rate_wad=reth_exchange_rate_wad,
            donor_wsteth_balance_wei=donor_wsteth_balance_wei,
            observations=observations,
            wsteth_donor_address=donor_lower,
            drill_caller_address=caller_lower,
            ekubo_first_hop_overhead_gas=ekubo_first_hop_overhead_gas,
            fork_url_redacted=fork_url_redacted,
            offline_fixture_file_sha256=None,
            curve_venues_report=curve_venues_report,
            curve_venues_file_sha256=curve_venues_file_sha256,
        )
        if not verify_reth_curve_osaka_drill_report(report):
            raise RuntimeError("internal self-verification failed for live Curve Osaka drill")
        return report
    finally:
        if close_client is not None:
            close_client()


def run_live_osaka_fork_drill(
    *,
    fork_url: str = DEFAULT_FORK_URL,
    fork_block_number: int | None = None,
    expected_fork_block_hash: str | None = None,
    anvil_mode: str = DEFAULT_ANVIL_MODE,
    hardfork: str = DEFAULT_HARDFORK,
    docker_image: str = DEFAULT_DOCKER_IMAGE,
    sizes_eth: Sequence[int] = DEFAULT_DRILL_SIZES_ETH,
    wsteth_donor_address: str = DEFAULT_WSTETH_DONOR_ADDRESS,
    drill_caller_address: str = DEFAULT_DRILL_CALLER_ADDRESS,
    ekubo_first_hop_overhead_gas: int = DEFAULT_EKUBO_FIRST_HOP_OVERHEAD_GAS,
    startup_timeout_s: int = DEFAULT_STARTUP_TIMEOUT_S,
    rpc_timeout_s: int = DEFAULT_RPC_TIMEOUT_S,
    curve_venues_report: Mapping[str, Any] | None = None,
    curve_venues_file_sha256: str | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    sleep_fn: Callable[[int], None] = _sleep_s_int,
) -> dict[str, Any]:
    """Spawn ephemeral loopback Osaka Anvil, run the Curve gas & parity drill, and tear down."""
    if type(startup_timeout_s) is not int or not (
        MIN_STARTUP_TIMEOUT_S <= startup_timeout_s <= MAX_STARTUP_TIMEOUT_S
    ):
        raise ValueError(
            f"startup_timeout_s must be in {MIN_STARTUP_TIMEOUT_S}..{MAX_STARTUP_TIMEOUT_S}"
        )
    if type(rpc_timeout_s) is not int or not (
        MIN_RPC_TIMEOUT_S <= rpc_timeout_s <= MAX_RPC_TIMEOUT_S
    ):
        raise ValueError(f"rpc_timeout_s must be in {MIN_RPC_TIMEOUT_S}..{MAX_RPC_TIMEOUT_S}")
    safe_fork_url = validate_fork_url(fork_url)
    redacted_url = redact_fork_url(safe_fork_url)

    pinned_block = fork_block_number
    pinned_hash = expected_fork_block_hash
    if curve_venues_report is not None:
        if not verify_reth_curve_venues_probe_report(curve_venues_report):
            raise ValueError("curve_venues_report failed verify_reth_curve_venues_probe_report")
        if pinned_block is None:
            pinned_block = int(curve_venues_report["provenance"]["block_number"])
            if pinned_hash is None:
                pinned_hash = str(curve_venues_report["provenance"]["block_hash"])

    if pinned_block is None:
        raise ValueError(
            "--live-osaka-fork requires --fork-block-number or --curve-venues-json to pin block"
        )

    backend = resolve_live_osaka_anvil_backend(anvil_mode, which_fn=which_fn)
    port = _find_free_loopback_port()
    local_rpc_url = f"http://127.0.0.1:{port}"
    cmd, container_name = build_osaka_anvil_command(
        backend=backend,
        port=port,
        fork_url=safe_fork_url,
        fork_block_number=pinned_block,
        hardfork=hardfork,
        docker_image=docker_image,
    )

    proc = commands.Child(cmd)
    try:
        rpc_probe, close_probe = _make_loopback_http_rpc_call(
            local_rpc_url, rpc_timeout_s=min(rpc_timeout_s, 10)
        )
        try:
            deadline_ns = time.monotonic_ns() + startup_timeout_s * 1_000_000_000
            ready = False
            while time.monotonic_ns() < deadline_ns:
                if proc.poll() is not None:
                    raise RuntimeError(f"local Anvil exited early (returncode={proc.returncode})")
                try:
                    cid = _parse_hex_int(rpc_probe("eth_chainId", []), "eth_chainId")
                    if cid == CHAIN_ID:
                        ready = True
                        break
                except httpx.HTTPError, OSError, RuntimeError, ValueError:
                    sleep_fn(1)
            if not ready:
                raise RuntimeError(
                    f"timed out after {startup_timeout_s}s waiting for local Osaka Anvil RPC"
                )
        finally:
            close_probe()

        return run_curve_osaka_drill_on_rpc(
            local_rpc_url=local_rpc_url,
            anvil_backend=backend,
            fork_url_redacted=redacted_url,
            hardfork=hardfork,
            sizes_eth=sizes_eth,
            expected_fork_block_number=pinned_block,
            expected_fork_block_hash=pinned_hash,
            wsteth_donor_address=wsteth_donor_address,
            drill_caller_address=drill_caller_address,
            ekubo_first_hop_overhead_gas=ekubo_first_hop_overhead_gas,
            curve_venues_report=curve_venues_report,
            curve_venues_file_sha256=curve_venues_file_sha256,
            rpc_timeout_s=rpc_timeout_s,
            sleep_fn=sleep_fn,
        )
    finally:
        commands.stop_anvil(proc, container_name)


# ---------------------------------------------------------------------------
# 0-RPC Offline fixture loader & deterministic replay builder
# ---------------------------------------------------------------------------


def _parse_int_or_dec_str(value: object, label: str, *, allow_none: bool = False) -> int | None:
    if value is None:
        if allow_none:
            return None
        raise ValueError(f"{label} must not be None")
    if type(value) is int:
        return value
    if type(value) is str and value and value.isascii() and value.isdigit():
        return int(value, 10)
    raise ValueError(f"{label} must be an integer or base-10 integer string, got {value!r}")


def _parse_observations_from_rows(
    raw_rows: object,
    *,
    steth_per_token_wad: int,
) -> list[CurveSizeDrillObservation]:
    if not isinstance(raw_rows, list) or not raw_rows:
        raise ValueError("fixture observations must be a non-empty list")
    out: list[CurveSizeDrillObservation] = []
    for idx, item in enumerate(raw_rows):
        if not isinstance(item, Mapping):
            raise ValueError(f"observations[{idx}] must be an object")
        size_eth = _parse_int_or_dec_str(item.get("size_eth"), f"observations[{idx}].size_eth")
        if size_eth is None:
            raise ValueError(f"observations[{idx}].size_eth missing")
        dx_raw = item.get("dx_wsteth_wei")
        dx_val = (
            compute_curve_size_dx_wsteth_wei(size_eth, steth_per_token_wad)
            if dx_raw is None
            else _parse_int_or_dec_str(dx_raw, f"observations[{idx}].dx_wsteth_wei")
        )
        if dx_val is None:
            raise ValueError(f"observations[{idx}].dx_wsteth_wei invalid")
        executed = item.get("executed")
        if type(executed) is not bool:
            raise ValueError(f"observations[{idx}].executed must be bool")
        out.append(
            CurveSizeDrillObservation(
                size_eth=size_eth,
                dx_wsteth_wei=dx_val,
                executed=executed,
                get_dy_reth_wei=_parse_int_or_dec_str(
                    item.get("get_dy_reth_wei"),
                    f"observations[{idx}].get_dy_reth_wei",
                    allow_none=True,
                ),
                evm_actual_reth_out_wei=_parse_int_or_dec_str(
                    item.get("evm_actual_reth_out_wei"),
                    f"observations[{idx}].evm_actual_reth_out_wei",
                    allow_none=True,
                ),
                wsteth_approve_gas_used=_parse_int_or_dec_str(
                    item.get("wsteth_approve_gas_used"),
                    f"observations[{idx}].wsteth_approve_gas_used",
                    allow_none=True,
                ),
                curve_exchange_gas_used=_parse_int_or_dec_str(
                    item.get("curve_exchange_gas_used"),
                    f"observations[{idx}].curve_exchange_gas_used",
                    allow_none=True,
                ),
                reth_burn_gas_used=_parse_int_or_dec_str(
                    item.get("reth_burn_gas_used"),
                    f"observations[{idx}].reth_burn_gas_used",
                    allow_none=True,
                ),
                reth_get_eth_value_wei=_parse_int_or_dec_str(
                    item.get("reth_get_eth_value_wei"),
                    f"observations[{idx}].reth_get_eth_value_wei",
                    allow_none=True,
                ),
                evm_eth_redeemed_wei=_parse_int_or_dec_str(
                    item.get("evm_eth_redeemed_wei"),
                    f"observations[{idx}].evm_eth_redeemed_wei",
                    allow_none=True,
                ),
                caller_reth_residual_wei=_parse_int_or_dec_str(
                    item.get("caller_reth_residual_wei"),
                    f"observations[{idx}].caller_reth_residual_wei",
                    allow_none=True,
                ),
                revert_reason=(
                    None if item.get("revert_reason") is None else str(item["revert_reason"])
                ),
            )
        )
    return out


def run_offline_fixture_drill(
    *,
    fixture_doc: Mapping[str, Any],
    fixture_file_sha256: str,
    ekubo_first_hop_overhead_gas: int | None = None,
    curve_venues_report: Mapping[str, Any] | None = None,
    curve_venues_file_sha256: str | None = None,
) -> dict[str, Any]:
    """Deterministically build & verify an ``oasis.reth-curve-osaka-gas-drill.v1`` offline."""
    schema = fixture_doc.get("schema")
    if schema == DRILL_SCHEMA:
        if not verify_reth_curve_osaka_drill_report(fixture_doc):
            raise ValueError(
                "input sealed drill report failed verify_reth_curve_osaka_drill_report"
            )
        prov = fixture_doc["provenance"]
        state = fixture_doc["protocol_state"]
        params = fixture_doc["parameters"]
        steth_rate = int(state["steth_per_token_wad"], 10)
        observations = _parse_observations_from_rows(
            fixture_doc["size_drills"], steth_per_token_wad=steth_rate
        )
        overhead = (
            int(params["ekubo_first_hop_overhead_gas"])
            if ekubo_first_hop_overhead_gas is None
            else ekubo_first_hop_overhead_gas
        )
        report = build_reth_curve_osaka_drill_report(
            capture_mode=CAPTURE_MODE_OFFLINE_FIXTURE,
            anvil_backend=ANVIL_BACKEND_OFFLINE,
            hardfork=str(prov["hardfork"]),
            chain_id=int(prov["chain_id"]),
            fork_block_number=int(prov["fork_block_number"]),
            fork_block_hash=str(prov["fork_block_hash"]),
            fork_parent_hash=str(prov["fork_parent_hash"]),
            fork_block_timestamp=int(prov["fork_block_timestamp"]),
            fork_base_fee_wei=int(prov["fork_base_fee_wei"], 10),
            coin0_address=str(state["coin0_address"]),
            coin1_address=str(state["coin1_address"]),
            curve_wsteth_reserve_wei=int(state["curve_wsteth_reserve_wei"], 10),
            curve_reth_reserve_wei=int(state["curve_reth_reserve_wei"], 10),
            steth_per_token_wad=steth_rate,
            reth_exchange_rate_wad=int(state["reth_exchange_rate_wad"], 10),
            donor_wsteth_balance_wei=int(state["donor_wsteth_balance_wei"], 10),
            observations=observations,
            wsteth_donor_address=str(prov["wsteth_donor_address"]),
            drill_caller_address=str(prov["drill_caller_address"]),
            ekubo_first_hop_overhead_gas=overhead,
            fork_url_redacted=None,
            offline_fixture_file_sha256=fixture_file_sha256,
            curve_venues_report=curve_venues_report,
            curve_venues_file_sha256=curve_venues_file_sha256,
        )
    elif schema == OFFLINE_FIXTURE_SCHEMA:
        fork = fixture_doc.get("fork")
        state = fixture_doc.get("protocol_state")
        if not isinstance(fork, Mapping) or not isinstance(state, Mapping):
            raise ValueError("offline fixture must include 'fork' and 'protocol_state' objects")
        steth_rate_opt = _parse_int_or_dec_str(
            state.get("steth_per_token_wad"), "protocol_state.steth_per_token_wad"
        )
        reth_rate = _parse_int_or_dec_str(
            state.get("reth_exchange_rate_wad"), "protocol_state.reth_exchange_rate_wad"
        )
        wsteth_res = _parse_int_or_dec_str(
            state.get("curve_wsteth_reserve_wei"), "protocol_state.curve_wsteth_reserve_wei"
        )
        reth_res = _parse_int_or_dec_str(
            state.get("curve_reth_reserve_wei"), "protocol_state.curve_reth_reserve_wei"
        )
        donor_bal = _parse_int_or_dec_str(
            state.get("donor_wsteth_balance_wei"), "protocol_state.donor_wsteth_balance_wei"
        )
        fork_block = _parse_int_or_dec_str(fork.get("fork_block_number"), "fork.fork_block_number")
        fork_ts = _parse_int_or_dec_str(
            fork.get("fork_block_timestamp"), "fork.fork_block_timestamp"
        )
        fork_base_fee = _parse_int_or_dec_str(
            fork.get("fork_base_fee_wei"), "fork.fork_base_fee_wei"
        )
        chain_id = _parse_int_or_dec_str(fork.get("chain_id", CHAIN_ID), "fork.chain_id")
        if (
            steth_rate_opt is None
            or reth_rate is None
            or wsteth_res is None
            or reth_res is None
            or donor_bal is None
            or fork_block is None
            or fork_ts is None
            or fork_base_fee is None
            or chain_id is None
        ):
            raise ValueError("offline fixture missing required integer protocol or fork fields")
        observations = _parse_observations_from_rows(
            fixture_doc.get("observations"), steth_per_token_wad=steth_rate_opt
        )
        overhead = (
            DEFAULT_EKUBO_FIRST_HOP_OVERHEAD_GAS
            if ekubo_first_hop_overhead_gas is None
            else ekubo_first_hop_overhead_gas
        )
        report = build_reth_curve_osaka_drill_report(
            capture_mode=CAPTURE_MODE_OFFLINE_FIXTURE,
            anvil_backend=ANVIL_BACKEND_OFFLINE,
            hardfork=str(fork.get("hardfork", DEFAULT_HARDFORK)),
            chain_id=chain_id,
            fork_block_number=fork_block,
            fork_block_hash=str(fork.get("fork_block_hash", "")),
            fork_parent_hash=str(fork.get("fork_parent_hash", ZERO_HASH32)),
            fork_block_timestamp=fork_ts,
            fork_base_fee_wei=fork_base_fee,
            coin0_address=str(state.get("coin0_address", WSTETH_ADDRESS)),
            coin1_address=str(state.get("coin1_address", RETH_ADDRESS)),
            curve_wsteth_reserve_wei=wsteth_res,
            curve_reth_reserve_wei=reth_res,
            steth_per_token_wad=steth_rate_opt,
            reth_exchange_rate_wad=reth_rate,
            donor_wsteth_balance_wei=donor_bal,
            observations=observations,
            wsteth_donor_address=str(
                fork.get("wsteth_donor_address", DEFAULT_WSTETH_DONOR_ADDRESS)
            ),
            drill_caller_address=str(
                fork.get("drill_caller_address", DEFAULT_DRILL_CALLER_ADDRESS)
            ),
            ekubo_first_hop_overhead_gas=overhead,
            fork_url_redacted=None,
            offline_fixture_file_sha256=fixture_file_sha256,
            curve_venues_report=curve_venues_report,
            curve_venues_file_sha256=curve_venues_file_sha256,
        )
    else:
        raise ValueError(
            f"unsupported offline fixture schema: {schema!r}; expected {OFFLINE_FIXTURE_SCHEMA!r} "
            f"or {DRILL_SCHEMA!r}"
        )

    if not verify_reth_curve_osaka_drill_report(report):
        raise RuntimeError("internal self-verification failed for offline Curve Osaka drill")
    return report


# ---------------------------------------------------------------------------
# CLI argument parser & main entrypoint
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Local loopback Osaka Anvil Curve CryptoSwap (wstETH -> rETH) + rETH.burn gas "
            "calibration and 0-wei EVM output parity drill (oasis.reth-curve-osaka-gas-drill.v1)."
        ),
        allow_abbrev=False,
    )
    mode_group = parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument(
        "--offline-fixture-json",
        type=Path,
        default=None,
        help="0-RPC offline fixture or sealed drill JSON to replay and verify deterministically.",
    )
    mode_group.add_argument(
        "--live-osaka-fork",
        action="store_true",
        default=False,
        help="Launch ephemeral local loopback 127.0.0.1 Osaka Anvil fork and run live EVM drill.",
    )
    parser.add_argument(
        "--output-json",
        "--out",
        dest="output_json",
        type=Path,
        required=True,
        help="Exclusive output path for sealed canonical JSON report (must not exist).",
    )
    parser.add_argument(
        "--output-md",
        "--markdown-out",
        dest="output_md",
        type=Path,
        default=None,
        help="Optional exclusive output path for zero-float Markdown report (must not exist).",
    )
    parser.add_argument(
        "--curve-venues-json",
        type=Path,
        default=None,
        help=(
            "Optional verified oasis.reth-curve-venues-probe.v1 JSON for same-block 0-wei get_dy "
            "verification, offline lower-bound conservatism check, and default fork block pinning."
        ),
    )
    parser.add_argument(
        "--fork-url",
        type=str,
        default=DEFAULT_FORK_URL,
        help=(
            f"Upstream Ethereum Mainnet RPC URL for local Anvil fork (default: {DEFAULT_FORK_URL})."
        ),
    )
    parser.add_argument(
        "--fork-block-number",
        type=_pos_int_arg,
        default=None,
        help="Pinned Ethereum Mainnet fork block number (defaults to --curve-venues-json block).",
    )
    parser.add_argument(
        "--expected-fork-block-hash",
        type=str,
        default=None,
        help="Optional 0x 32-byte block hash to pin fail-closed on fork startup.",
    )
    parser.add_argument(
        "--anvil-mode",
        choices=LIVE_OSAKA_ANVIL_MODES,
        default=DEFAULT_ANVIL_MODE,
        help=f"Local Osaka Anvil backend resolution mode (default: {DEFAULT_ANVIL_MODE}).",
    )
    parser.add_argument(
        "--hardfork",
        choices=sorted(SUPPORTED_HARDFORKS),
        default=DEFAULT_HARDFORK,
        help=f"Anvil EVM hardfork (default: {DEFAULT_HARDFORK}).",
    )
    parser.add_argument(
        "--docker-image",
        type=str,
        default=DEFAULT_DOCKER_IMAGE,
        help=f"Docker image when using Docker Anvil backend (default: {DEFAULT_DOCKER_IMAGE}).",
    )
    parser.add_argument(
        "--sizes-eth",
        type=str,
        default=",".join(str(s) for s in DEFAULT_DRILL_SIZES_ETH),
        help="Comma-separated strictly increasing ETH sizes to drill (default: 1,5,10,24,28,56).",
    )
    parser.add_argument(
        "--wsteth-donor-address",
        type=str,
        default=DEFAULT_WSTETH_DONOR_ADDRESS,
        help=(
            "Mainnet wstETH holder address impersonated strictly on local loopback Anvil fork "
            f"(default: {DEFAULT_WSTETH_DONOR_ADDRESS})."
        ),
    )
    parser.add_argument(
        "--drill-caller-address",
        type=str,
        default=DEFAULT_DRILL_CALLER_ADDRESS,
        help=(
            "Zero-code EOA caller address impersonated strictly on local loopback Anvil fork "
            f"(default: {DEFAULT_DRILL_CALLER_ADDRESS})."
        ),
    )
    parser.add_argument(
        "--ekubo-first-hop-overhead-gas",
        type=_nonneg_int_arg,
        default=None,
        help=(
            "Composed estimate for Ekubo ETH/wstETH first-hop + executor dispatch gas "
            f"(default: {DEFAULT_EKUBO_FIRST_HOP_OVERHEAD_GAS}, "
            f"range {MIN_EKUBO_FIRST_HOP_OVERHEAD_GAS}..{MAX_EKUBO_FIRST_HOP_OVERHEAD_GAS})."
        ),
    )
    parser.add_argument(
        "--startup-timeout-s",
        type=_pos_int_arg,
        default=DEFAULT_STARTUP_TIMEOUT_S,
        help=(
            f"Startup timeout in seconds for local Anvil fork "
            f"(default: {DEFAULT_STARTUP_TIMEOUT_S})."
        ),
    )
    parser.add_argument(
        "--rpc-timeout-s",
        type=_pos_int_arg,
        default=DEFAULT_RPC_TIMEOUT_S,
        help=(
            f"Per-request timeout in seconds for local loopback RPC "
            f"(default: {DEFAULT_RPC_TIMEOUT_S})."
        ),
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    live_runner: Callable[..., dict[str, Any]] | None = None,
) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        _check_no_output_aliasing(
            args.output_json,
            args.output_md,
            (args.offline_fixture_json, args.curve_venues_json),
        )
        _preflight_exclusive_output(args.output_json, "--output-json")
        if args.output_md is not None:
            _preflight_exclusive_output(args.output_md, "--output-md")

        curve_venues_doc: Mapping[str, Any] | None = None
        curve_venues_sha: str | None = None
        if args.curve_venues_json is not None:
            curve_venues_doc, curve_venues_sha = _load_strict_regular_json(
                args.curve_venues_json, "--curve-venues-json"
            )
            if not verify_reth_curve_venues_probe_report(curve_venues_doc):
                raise ValueError("--curve-venues-json failed verify_reth_curve_venues_probe_report")

        if args.offline_fixture_json is not None:
            fixture_doc, fixture_sha = _load_strict_regular_json(
                args.offline_fixture_json, "--offline-fixture-json"
            )
            report = run_offline_fixture_drill(
                fixture_doc=fixture_doc,
                fixture_file_sha256=fixture_sha,
                ekubo_first_hop_overhead_gas=args.ekubo_first_hop_overhead_gas,
                curve_venues_report=curve_venues_doc,
                curve_venues_file_sha256=curve_venues_sha,
            )
        else:
            sizes_eth = parse_drill_sizes_eth_csv(args.sizes_eth)
            overhead_gas = (
                DEFAULT_EKUBO_FIRST_HOP_OVERHEAD_GAS
                if args.ekubo_first_hop_overhead_gas is None
                else args.ekubo_first_hop_overhead_gas
            )
            runner = run_live_osaka_fork_drill if live_runner is None else live_runner
            report = runner(
                fork_url=args.fork_url,
                fork_block_number=args.fork_block_number,
                expected_fork_block_hash=args.expected_fork_block_hash,
                anvil_mode=args.anvil_mode,
                hardfork=args.hardfork,
                docker_image=args.docker_image,
                sizes_eth=sizes_eth,
                wsteth_donor_address=args.wsteth_donor_address,
                drill_caller_address=args.drill_caller_address,
                ekubo_first_hop_overhead_gas=overhead_gas,
                startup_timeout_s=args.startup_timeout_s,
                rpc_timeout_s=args.rpc_timeout_s,
                curve_venues_report=curve_venues_doc,
                curve_venues_file_sha256=curve_venues_sha,
            )

        if not verify_reth_curve_osaka_drill_report(report):
            raise RuntimeError("self-verification failed before writing output report")
        md_text = (
            render_reth_curve_osaka_drill_markdown(report) if args.output_md is not None else None
        )
        write_exclusive_canonical_json(args.output_json, report)
        if args.output_md is not None and md_text is not None:
            write_exclusive_markdown(args.output_md, md_text)
    except (
        FileExistsError,
        FileNotFoundError,
        IsADirectoryError,
        OSError,
        StrictJsonError,
        ValueError,
        TypeError,
        RuntimeError,
        httpx.HTTPError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    stdout_summary = {
        "schema": report["schema"],
        "output_json": str(args.output_json),
        "output_md": None if args.output_md is None else str(args.output_md),
        "report_sha256": report["report_sha256"],
        "capture_mode": report["provenance"]["capture_mode"],
        "fork_block_number": report["provenance"]["fork_block_number"],
        "gas_calibration_verdict": report["summary"]["gas_calibration_verdict"],
        "recommended_calibrated_curve_tx_base_gas": report["summary"][
            "recommended_calibrated_curve_tx_base_gas"
        ],
        "all_sizes_executed": report["summary"]["all_sizes_executed"],
        "all_within_1bps_parity": report["summary"]["all_within_1bps_parity"],
        "shadow_only": report["shadow_only"],
        "observation_only": report["observation_only"],
        "local_fork_only": report["local_fork_only"],
        "rpc_cost_usd_micros": report["rpc_cost_usd_micros"],
        "execution_eligible": report["execution_eligible"],
        "release_permitted": report["release_permitted"],
        "promotion_evaluated": report["promotion_evaluated"],
        "counts_toward_direct_5bps_gate": report["counts_toward_direct_5bps_gate"],
    }
    print(canonical_json(stdout_summary).decode("utf-8"))
    return 0


__all__ = [
    "DEFAULT_ANVIL_MODE",
    "DEFAULT_DOCKER_IMAGE",
    "DEFAULT_FORK_URL",
    "DEFAULT_RPC_TIMEOUT_S",
    "DEFAULT_STARTUP_TIMEOUT_S",
    "LIVE_OSAKA_ANVIL_MODES",
    "OFFLINE_FIXTURE_SCHEMA",
    "LoopbackAnvilRpcError",
    "build_arg_parser",
    "build_osaka_anvil_command",
    "main",
    "redact_fork_url",
    "resolve_live_osaka_anvil_backend",
    "run_curve_osaka_drill_on_rpc",
    "run_live_osaka_fork_drill",
    "run_offline_fixture_drill",
    "validate_fork_url",
    "write_exclusive_canonical_json",
    "write_exclusive_markdown",
]

if __name__ == "__main__":
    raise SystemExit(main())
