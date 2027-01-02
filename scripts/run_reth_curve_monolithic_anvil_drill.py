#!/usr/bin/env python3
"""Local Loopback Osaka Anvil Monolithic ``ekubo_wsteth_curve_2hop`` (``0xbb890557``) Drill CLI.

Deploys compiled ``OasisAtomicRethBurnExecutor`` onto an ephemeral local ``127.0.0.1`` Osaka
Anvil Ethereum Mainnet fork, configures owner allowlists strictly via loopback impersonation
(ZERO private keys), executes single-transaction ``146 B`` tight-packed ``0xbb890557`` burns
across ``(1, 5, 10, 24, 28, 40)`` ETH with strict ``evm_snapshot``/``evm_revert`` isolation,
verifies 0-wei Curve/burn/profit/bribe/zero-allowance invariants, and runs the 0-RPC calibrated
gas backfill sensitivity engine (including optional Wave 64/65
``oasis.reth-tri-deep-fluid-disjoint.v1`` cell-flip stability proof).

Supports TWO mutually exclusive modes:
1. **0-RPC Offline Fixture Mode** (``--offline-fixture-json <path>``):
   - Deterministically replays a raw ``oasis.reth-curve-monolithic-anvil-drill-fixture.v1``
     fixture or an already-sealed ``oasis.reth-curve-monolithic-anvil-drill.v1`` report with
     zero Anvil processes and zero network I/O, optionally attaching ``--curve-venues-json`` and
     ``--existing-disjoint-eval-json``.
2. **Live Local Loopback Osaka Anvil Fork Mode** (``--live-osaka-fork``):
   - Inspects ``--artifact-json`` (EIP-170 ``<= 24,576 B`` & EIP-3860 ``<= 49,152 B``), launches
     ephemeral loopback ``127.0.0.1`` Osaka Anvil via ``oasis_agent.commands`` (with
     ``commands.stop_anvil`` in ``finally:``), verifies ``chainId == 1``, block number/hash, and
     Curve ``coins(0)/coins(1)``, deploys and configures the executor using strictly loopback
     ``anvil_impersonateAccount`` + ``anvil_setBalance``, executes per-size monolithic single-tx
     drills, and writes exclusive atomic JSON + optional Markdown outputs.

Hard safety invariants:
- ZERO private keys, ZERO signing, ZERO raw signed transactions, ZERO mainnet broadcasts, ZERO
  paid RPC (``rpc_cost_usd_micros: 0``), NEVER reads ``.env`` (``trust_env=False``).
- Enforces strict loopback ``http://127.0.0.1:<port>`` / ``http://localhost:<port>`` before EVERY
  Anvil RPC call; refuses any non-loopback endpoint fail-closed.
- 100% pure Python ``int`` accounting (ZERO ``float``, ZERO ``assert``, ZERO true-division).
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
from oasis_agent.fastpath.reth_curve_adapter_spec import (
    DEFAULT_EXECUTOR_ARTIFACT_RELPATH,
    EIP170_LIMIT_BYTES,
    EIP3860_INITCODE_LIMIT_BYTES,
    EkuboWstethCurvePackedIntent,
    encode_packed_ekubo_wsteth_curve_calldata,
    measure_executor_bytecode_from_artifact,
)
from oasis_agent.fastpath.reth_curve_monolithic_anvil_drill import (
    ANVIL_BACKEND_OFFLINE,
    CAPTURE_MODE_LIVE_OSAKA_FORK,
    CAPTURE_MODE_OFFLINE_FIXTURE,
    CHAIN_ID,
    CURVE_COINS_RETH_INDEX,
    CURVE_COINS_WSTETH_INDEX,
    CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
    DEFAULT_BRIBE_MIN_GROSS_PROFIT_WEI,
    DEFAULT_DEADLINE_OFFSET_S,
    DEFAULT_DRILL_COINBASE_BRIBE_WEI,
    DEFAULT_EXECUTOR_MAX_BRIBE_WEI,
    DEFAULT_FORK_COINBASE_ADDRESS,
    DEFAULT_FORK_GUARDIAN_ADDRESS,
    DEFAULT_FORK_OPERATOR_ADDRESS,
    DEFAULT_FORK_OWNER_ADDRESS,
    DEFAULT_FORK_REVENUE_SINK_ADDRESS,
    DEFAULT_FORK_TREASURY_ADDRESS,
    DEFAULT_HARDFORK,
    DEFAULT_MONOLITHIC_DRILL_SIZES_ETH,
    DEFAULT_RETH_TOPUP_ETH_WEI,
    EKUBO_CORE_ADDRESS,
    EKUBO_ETH_WSTETH_POOL_CONFIG,
    ERR_SEL_INSUFFICIENT_BURN_PROCEEDS_HEX,
    ERR_SEL_INSUFFICIENT_NET_ETH_AFTER_BRIBE_HEX,
    MONOLITHIC_DRILL_SCHEMA,
    RETH_ADDRESS,
    REVERT_REASON_CURVE_DEPTH_EXHAUSTED,
    SUPPORTED_HARDFORKS,
    UINT128_MAX,
    UNIV4_POOL_MANAGER_ADDRESS,
    WAD,
    WSTETH_ADDRESS,
    ZERO_HASH32,
    ExecutorArtifactSnapshot,
    MonolithicSizeDrillObservation,
    build_reth_curve_monolithic_anvil_drill_report,
    compute_wsteth_input_wei,
    decode_address_return,
    decode_bool_return,
    decode_monolithic_return_tuple,
    decode_uint256_return,
    derive_ekubo_twohop_pool_id,
    encode_approved_curve_pools_calldata,
    encode_approved_ekubo_twohop_pools_calldata,
    encode_curve_balances_calldata,
    encode_curve_coins_calldata,
    encode_curve_get_dy_calldata,
    encode_erc20_allowance_calldata,
    encode_erc20_balance_of_calldata,
    encode_executor_deployment_data,
    encode_is_operator_calldata,
    encode_max_bribe_wei_calldata,
    encode_reth_get_eth_value_calldata,
    encode_reth_get_exchange_rate_calldata,
    encode_set_approved_curve_pool_calldata,
    encode_set_approved_ekubo_twohop_pool_calldata,
    encode_set_max_bribe_wei_calldata,
    encode_set_operator_calldata,
    encode_steth_per_token_calldata,
    extract_erc20_transfer_amount,
    extract_tokens_burned_events,
    parse_drill_sizes_eth_csv,
    render_reth_curve_monolithic_anvil_drill_markdown,
    validate_drill_sizes_eth,
    validate_loopback_rpc_url,
    verify_reth_curve_monolithic_anvil_drill_report,
)
from oasis_agent.fastpath.reth_curve_venues import verify_reth_curve_venues_probe_report
from oasis_agent.fastpath.reth_saturn_unlock_calendar import StrictJsonError, strict_json_loads
from oasis_agent.fastpath.reth_tri_deep_fluid_disjoint import (
    verify_reth_tri_deep_fluid_disjoint_report,
)
from oasis_agent.models.common import canonical_json, sha256_hex

OFFLINE_FIXTURE_SCHEMA: Final[str] = "oasis.reth-curve-monolithic-anvil-drill-fixture.v1"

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
_DEPLOY_GAS_LIMIT: Final[int] = 8_000_000
_SETUP_TX_GAS_LIMIT: Final[int] = 300_000
_MONOLITHIC_TX_GAS_LIMIT: Final[int] = 2_500_000
_ROLE_ETH_FUNDING_WEI: Final[int] = 100 * WAD
_COINBASE_WARM_BALANCE_WEI: Final[int] = 1 * WAD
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

    def __init__(
        self,
        method: str,
        message: str,
        *,
        code: int | None = None,
        data: str | None = None,
    ) -> None:
        super().__init__(f"local Anvil RPC {method} error ({code}): {message}")
        self.method = method
        self.rpc_message = message
        self.code = code
        self.rpc_data = data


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
        candidate = parent.joinpath(f".tmp-curve-monolithic-drill-{nonce}{suffix}")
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


def load_verified_executor_artifact(
    artifact_path: Path,
) -> tuple[dict[str, Any], bytes, str]:
    """Load compiled Foundry artifact, enforce EIP-170/EIP-3860 bounds, return metadata+initcode."""
    doc, file_sha = _load_strict_regular_json(artifact_path, "--artifact-json")
    measured = measure_executor_bytecode_from_artifact(doc)
    if measured["within_eip170_limit"] is not True:
        raise ValueError(
            f"executor runtime bytecode ({measured['runtime_bytecode_bytes']} B) exceeds "
            f"EIP-170 limit ({EIP170_LIMIT_BYTES} B)"
        )
    if measured["within_eip3860_limit"] is not True:
        raise ValueError(
            f"executor creation bytecode ({measured['creation_bytecode_bytes']} B) exceeds "
            f"EIP-3860 limit ({EIP3860_INITCODE_LIMIT_BYTES} B)"
        )
    bc_section = doc.get("bytecode")
    if not isinstance(bc_section, Mapping):
        raise ValueError("artifact missing bytecode object")
    bc_obj = bc_section.get("object")
    if type(bc_obj) is not str or not bc_obj.startswith("0x"):
        raise ValueError("artifact bytecode.object must be 0x-prefixed hex")
    creation_bytes = bytes.fromhex(bc_obj[2:])
    return measured, creation_bytes, file_sha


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
    name = container_name or f"oasis-atomic-reth-fork-{secrets.token_hex(6)}"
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


def _parse_address(value: object, label: str) -> str:
    if type(value) is not str or _ADDR_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a 20-byte 0x hex address, got {value!r}")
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
                data_raw = err.get("data")
                data_str = data_raw if type(data_raw) is str else None
                raise LoopbackAnvilRpcError(method, msg, code=code_val, data=data_str)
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
    sender: str | None = None,
    block_tag: str = "latest",
) -> bytes:
    call_obj: dict[str, str] = {"to": to, "data": "0x" + data.hex()}
    if sender is not None:
        call_obj["from"] = sender
    raw = rpc("eth_call", [call_obj, block_tag])
    return _parse_hex_bytes(raw, "eth_call result")


def _send_impersonated_tx_and_wait(
    rpc: LoopbackRpcCall,
    *,
    sender: str,
    to: str | None,
    data: bytes,
    gas_limit: int,
    max_fee_per_gas_wei: int,
    sleep_fn: Callable[[int], None] = _sleep_s_int,
) -> Mapping[str, Any]:
    tx_obj: dict[str, str] = {
        "from": sender,
        "data": "0x" + data.hex(),
        "gas": hex(gas_limit),
        "maxFeePerGas": hex(max_fee_per_gas_wei),
        "maxPriorityFeePerGas": "0x0",
    }
    if to is not None:
        tx_obj["to"] = to
    tx_hash_raw = rpc("eth_sendTransaction", [tx_obj])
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


def _classify_monolithic_revert(exc: LoopbackAnvilRpcError) -> str:
    combined = f"{exc.rpc_message} {exc.rpc_data or ''}".lower()
    if (
        ERR_SEL_INSUFFICIENT_BURN_PROCEEDS_HEX in combined
        or ERR_SEL_INSUFFICIENT_NET_ETH_AFTER_BRIBE_HEX in combined
        or "insufficientburnproceeds" in combined
        or "insufficientnetethafterbribe" in combined
    ):
        return REVERT_REASON_CURVE_DEPTH_EXHAUSTED
    cleaned = re.sub(r"[^A-Za-z0-9_.: -]+", " ", exc.rpc_message).strip()
    if len(cleaned) > 120:
        cleaned = cleaned[:120].rstrip()
    return f"monolithic_tx_reverted: {cleaned}" if cleaned else "monolithic_tx_reverted"


def _probe_diagnostic_curve_quote(
    rpc: LoopbackRpcCall,
    *,
    size_eth: int,
    steth_per_token_wad: int,
) -> tuple[int | None, int | None]:
    """Best-effort read-only Curve.get_dy + rETH.getEthValue diagnostic for failed sizes."""
    dx_est = compute_wsteth_input_wei(size_eth, steth_per_token_wad)
    try:
        dy = decode_uint256_return(
            _eth_call_bytes(
                rpc,
                to=CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
                data=encode_curve_get_dy_calldata(
                    CURVE_COINS_WSTETH_INDEX, CURVE_COINS_RETH_INDEX, dx_est
                ),
            ),
            f"diagnostic Curve.get_dy({size_eth} ETH)",
        )
        eth_val = decode_uint256_return(
            _eth_call_bytes(
                rpc,
                to=RETH_ADDRESS,
                data=encode_reth_get_eth_value_calldata(dy),
            ),
            f"diagnostic rETH.getEthValue({size_eth} ETH)",
        )
        return dy, eth_val
    except LoopbackAnvilRpcError, ValueError:
        return None, None


# ---------------------------------------------------------------------------
# Core live local loopback Osaka Anvil monolithic drill execution
# ---------------------------------------------------------------------------


def run_monolithic_drill_on_rpc(
    *,
    local_rpc_url: str,
    anvil_backend: AnvilBackend,
    fork_url_redacted: str,
    artifact_measured: Mapping[str, Any],
    creation_bytecode: bytes,
    artifact_file_sha256: str | None = None,
    hardfork: str = DEFAULT_HARDFORK,
    sizes_eth: Sequence[int] = DEFAULT_MONOLITHIC_DRILL_SIZES_ETH,
    expected_fork_block_number: int | None = None,
    expected_fork_block_hash: str | None = None,
    fork_owner_address: str = DEFAULT_FORK_OWNER_ADDRESS,
    fork_operator_address: str = DEFAULT_FORK_OPERATOR_ADDRESS,
    fork_guardian_address: str = DEFAULT_FORK_GUARDIAN_ADDRESS,
    fork_treasury_address: str = DEFAULT_FORK_TREASURY_ADDRESS,
    fork_revenue_sink_address: str = DEFAULT_FORK_REVENUE_SINK_ADDRESS,
    fork_coinbase_address: str = DEFAULT_FORK_COINBASE_ADDRESS,
    executor_max_bribe_wei: int = DEFAULT_EXECUTOR_MAX_BRIBE_WEI,
    drill_coinbase_bribe_wei: int = DEFAULT_DRILL_COINBASE_BRIBE_WEI,
    bribe_min_gross_profit_wei: int = DEFAULT_BRIBE_MIN_GROSS_PROFIT_WEI,
    reth_topup_eth_wei: int = DEFAULT_RETH_TOPUP_ETH_WEI,
    curve_venues_report: Mapping[str, Any] | None = None,
    curve_venues_file_sha256: str | None = None,
    existing_disjoint_eval_report: Mapping[str, Any] | None = None,
    existing_disjoint_eval_file_sha256: str | None = None,
    rpc_call: LoopbackRpcCall | None = None,
    rpc_timeout_s: int = DEFAULT_RPC_TIMEOUT_S,
    sleep_fn: Callable[[int], None] = _sleep_s_int,
) -> dict[str, Any]:
    """Deploy executor, configure allowlists, and run isolated single-tx monolithic drills."""
    safe_local_url = validate_loopback_rpc_url(local_rpc_url)
    validated_sizes = validate_drill_sizes_eth(sizes_eth)

    owner_lower = _parse_address(fork_owner_address, "fork_owner_address")
    operator_lower = _parse_address(fork_operator_address, "fork_operator_address")
    guardian_lower = _parse_address(fork_guardian_address, "fork_guardian_address")
    treasury_lower = _parse_address(fork_treasury_address, "fork_treasury_address")
    revenue_sink_lower = _parse_address(fork_revenue_sink_address, "fork_revenue_sink_address")
    coinbase_lower = _parse_address(fork_coinbase_address, "fork_coinbase_address")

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
    if existing_disjoint_eval_report is not None and not verify_reth_tri_deep_fluid_disjoint_report(
        existing_disjoint_eval_report
    ):
        raise ValueError(
            "existing_disjoint_eval_report failed verify_reth_tri_deep_fluid_disjoint_report"
        )

    deploy_initcode = encode_executor_deployment_data(
        creation_bytecode,
        reth_token=RETH_ADDRESS,
        ekubo_core=EKUBO_CORE_ADDRESS,
        univ4_pool_manager=UNIV4_POOL_MANAGER_ADDRESS,
        owner=owner_lower,
        guardian=guardian_lower,
        treasury=treasury_lower,
        revenue_sink=revenue_sink_lower,
    )

    close_client: Callable[[], None] | None = None
    if rpc_call is None:
        rpc, close_client = _make_loopback_http_rpc_call(
            safe_local_url, rpc_timeout_s=rpc_timeout_s
        )
    else:
        rpc = rpc_call

    try:
        # 1. Fail-closed chain ID and pinned block verification.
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
        fork_base_fee_wei = _parse_hex_int(
            block_obj.get("baseFeePerGas", "0x0"), "block.baseFeePerGas"
        )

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

        # 2. Verify Curve coins(0)=wstETH, coins(1)=rETH, reserves, rates, and clean EOA roles.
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
        reth_collateral_before_topup_wei = _parse_hex_int(
            rpc("eth_getBalance", [RETH_ADDRESS, "latest"]), "eth_getBalance(rETH)"
        )

        for label, addr in (
            ("fork_owner_address", owner_lower),
            ("fork_operator_address", operator_lower),
            ("fork_coinbase_address", coinbase_lower),
        ):
            code = _parse_hex_bytes(rpc("eth_getCode", [addr, "latest"]), f"eth_getCode({label})")
            if code:
                raise RuntimeError(
                    f"{label} {addr} must be a zero-code EOA on the fork, found {len(code)} bytes"
                )

        # 3. Local loopback fork setup: coinbase, owner/operator balances, deploy + 4 owner calls.
        tx_max_fee_wei = max(fork_base_fee_wei * 4 + 1_000_000_000, _MIN_MAX_FEE_WEI)
        rpc("anvil_setCoinbase", [coinbase_lower])
        rpc("anvil_setBalance", [coinbase_lower, hex(_COINBASE_WARM_BALANCE_WEI)])
        rpc("anvil_setBalance", [owner_lower, hex(_ROLE_ETH_FUNDING_WEI)])
        rpc("anvil_setBalance", [operator_lower, hex(_ROLE_ETH_FUNDING_WEI)])

        rpc("anvil_impersonateAccount", [owner_lower])
        try:
            deploy_receipt = _send_impersonated_tx_and_wait(
                rpc,
                sender=owner_lower,
                to=None,
                data=deploy_initcode,
                gas_limit=_DEPLOY_GAS_LIMIT,
                max_fee_per_gas_wei=tx_max_fee_wei,
                sleep_fn=sleep_fn,
            )
            if _parse_hex_int(deploy_receipt.get("status"), "deploy.status") != 1:
                raise RuntimeError("OasisAtomicRethBurnExecutor deployment reverted on local fork")
            deployed_executor = _parse_address(
                deploy_receipt.get("contractAddress"), "deploy.contractAddress"
            )
            deploy_gas_used = _parse_hex_int(deploy_receipt.get("gasUsed"), "deploy.gasUsed")
            deployed_code = _parse_hex_bytes(
                rpc("eth_getCode", [deployed_executor, "latest"]), "eth_getCode(executor)"
            )
            if not deployed_code:
                raise RuntimeError(f"deployed executor {deployed_executor} has empty runtime code")

            setup_calls: tuple[tuple[str, bytes], ...] = (
                ("setOperator", encode_set_operator_calldata(operator_lower, True)),
                ("setMaxBribeWei", encode_set_max_bribe_wei_calldata(executor_max_bribe_wei)),
                (
                    "setApprovedEkuboTwoHopPool",
                    encode_set_approved_ekubo_twohop_pool_calldata(
                        WSTETH_ADDRESS, EKUBO_ETH_WSTETH_POOL_CONFIG, True
                    ),
                ),
                (
                    "setApprovedCurvePool",
                    encode_set_approved_curve_pool_calldata(
                        CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
                        WSTETH_ADDRESS,
                        CURVE_COINS_WSTETH_INDEX,
                        CURVE_COINS_RETH_INDEX,
                    ),
                ),
            )
            for call_name, call_data in setup_calls:
                setup_receipt = _send_impersonated_tx_and_wait(
                    rpc,
                    sender=owner_lower,
                    to=deployed_executor,
                    data=call_data,
                    gas_limit=_SETUP_TX_GAS_LIMIT,
                    max_fee_per_gas_wei=tx_max_fee_wei,
                    sleep_fn=sleep_fn,
                )
                if _parse_hex_int(setup_receipt.get("status"), f"{call_name}.status") != 1:
                    raise RuntimeError(f"executor owner setup call {call_name} reverted")
        finally:
            rpc("anvil_stopImpersonatingAccount", [owner_lower])

        # Verify all 4 owner setup calls took effect on-chain.
        is_op = decode_bool_return(
            _eth_call_bytes(
                rpc, to=deployed_executor, data=encode_is_operator_calldata(operator_lower)
            ),
            "isOperator",
        )
        onchain_max_bribe = decode_uint256_return(
            _eth_call_bytes(rpc, to=deployed_executor, data=encode_max_bribe_wei_calldata()),
            "maxBribeWei",
        )
        ekubo_pool_id = derive_ekubo_twohop_pool_id(WSTETH_ADDRESS, EKUBO_ETH_WSTETH_POOL_CONFIG)
        ekubo_approved = decode_bool_return(
            _eth_call_bytes(
                rpc,
                to=deployed_executor,
                data=encode_approved_ekubo_twohop_pools_calldata(ekubo_pool_id),
            ),
            "approvedEkuboTwoHopPools",
        )
        curve_approved_token = decode_address_return(
            _eth_call_bytes(
                rpc,
                to=deployed_executor,
                data=encode_approved_curve_pools_calldata(CURVE_WSTETH_RETH_CRYPTO_ADDRESS),
            ),
            "approvedCurvePools",
        )
        if (
            not is_op
            or onchain_max_bribe != executor_max_bribe_wei
            or not ekubo_approved
            or curve_approved_token != WSTETH_ADDRESS
        ):
            raise RuntimeError(
                "executor post-setup verification failed: "
                f"is_op={is_op}, max_bribe={onchain_max_bribe}, "
                f"ekubo_approved={ekubo_approved}, curve_token={curve_approved_token}"
            )

        # Transparently top up RocketTokenRETH ETH balance on local fork for burn() execution.
        if reth_topup_eth_wei > 0:
            rpc(
                "anvil_setBalance",
                [RETH_ADDRESS, hex(reth_collateral_before_topup_wei + reth_topup_eth_wei)],
            )

        # 4. Snapshot clean post-setup state and execute each size in isolated snapshots.
        snapshot_id = rpc("evm_snapshot", [])
        if type(snapshot_id) is not str or not snapshot_id.startswith("0x"):
            raise RuntimeError(f"invalid evm_snapshot id: {snapshot_id!r}")

        deadline = fork_block_timestamp + DEFAULT_DEADLINE_OFFSET_S
        observations: list[MonolithicSizeDrillObservation] = []

        for size_eth in validated_sizes:
            reverted = rpc("evm_revert", [snapshot_id])
            if reverted is not True:
                raise RuntimeError(f"evm_revert failed before size {size_eth} ETH")
            snapshot_id = rpc("evm_snapshot", [])
            if type(snapshot_id) is not str or not snapshot_id.startswith("0x"):
                raise RuntimeError(f"invalid evm_snapshot id after revert: {snapshot_id!r}")

            eth_flash_in_wei = size_eth * WAD
            probe_intent = EkuboWstethCurvePackedIntent(
                eth_flash_in_wei=eth_flash_in_wei,
                min_wsteth_out_wei=1,
                min_reth_out_wei=1,
                reth_burn_wei=UINT128_MAX,
                coinbase_bribe_wei=0,
                deadline=deadline,
                min_profit_wei=0,
                ekubo_pool_config=EKUBO_ETH_WSTETH_POOL_CONFIG,
                curve_pool_address=CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
                i_index=CURVE_COINS_WSTETH_INDEX,
                j_index=CURVE_COINS_RETH_INDEX,
            )
            probe_calldata = encode_packed_ekubo_wsteth_curve_calldata(probe_intent)

            # 4a. Probe real block natural arb spread via read-only eth_call (zero price subsidy).
            try:
                probe_ret = _eth_call_bytes(
                    rpc,
                    to=deployed_executor,
                    data=probe_calldata,
                    sender=operator_lower,
                )
                _, probe_gross_profit = decode_monolithic_return_tuple(probe_ret)
            except LoopbackAnvilRpcError as exc:
                diag_dy, diag_eth_val = _probe_diagnostic_curve_quote(
                    rpc, size_eth=size_eth, steth_per_token_wad=steth_per_token_wad
                )
                observations.append(
                    MonolithicSizeDrillObservation(
                        size_eth=size_eth,
                        executed=False,
                        natural_spread_positive=False,
                        deadline=deadline,
                        coinbase_bribe_wei=0,
                        curve_get_dy_reth_wei=diag_dy,
                        reth_get_eth_value_wei=diag_eth_val,
                        revert_reason=_classify_monolithic_revert(exc),
                    )
                )
                continue

            chosen_bribe_wei = (
                drill_coinbase_bribe_wei
                if (
                    drill_coinbase_bribe_wei > 0
                    and probe_gross_profit > bribe_min_gross_profit_wei
                    and probe_gross_profit >= drill_coinbase_bribe_wei
                )
                else 0
            )
            exec_intent = EkuboWstethCurvePackedIntent(
                eth_flash_in_wei=eth_flash_in_wei,
                min_wsteth_out_wei=1,
                min_reth_out_wei=1,
                reth_burn_wei=UINT128_MAX,
                coinbase_bribe_wei=chosen_bribe_wei,
                deadline=deadline,
                min_profit_wei=0,
                ekubo_pool_config=EKUBO_ETH_WSTETH_POOL_CONFIG,
                curve_pool_address=CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
                i_index=CURVE_COINS_WSTETH_INDEX,
                j_index=CURVE_COINS_RETH_INDEX,
            )
            exec_calldata = encode_packed_ekubo_wsteth_curve_calldata(exec_intent)
            exec_ret = _eth_call_bytes(
                rpc,
                to=deployed_executor,
                data=exec_calldata,
                sender=operator_lower,
            )
            expected_reth_burned, expected_eth_profit = decode_monolithic_return_tuple(exec_ret)

            coinbase_eth_before = _parse_hex_int(
                rpc("eth_getBalance", [coinbase_lower, "latest"]),
                "eth_getBalance(coinbase) pre-tx",
            )
            executor_eth_before = _parse_hex_int(
                rpc("eth_getBalance", [deployed_executor, "latest"]),
                "eth_getBalance(executor) pre-tx",
            )

            # 4b. Execute REAL single-tx monolithic 0xbb890557 transaction from operator.
            rpc("anvil_impersonateAccount", [operator_lower])
            try:
                try:
                    tx_receipt = _send_impersonated_tx_and_wait(
                        rpc,
                        sender=operator_lower,
                        to=deployed_executor,
                        data=exec_calldata,
                        gas_limit=_MONOLITHIC_TX_GAS_LIMIT,
                        max_fee_per_gas_wei=tx_max_fee_wei,
                        sleep_fn=sleep_fn,
                    )
                except LoopbackAnvilRpcError as exc:
                    observations.append(
                        MonolithicSizeDrillObservation(
                            size_eth=size_eth,
                            executed=False,
                            natural_spread_positive=False,
                            deadline=deadline,
                            coinbase_bribe_wei=0,
                            revert_reason=_classify_monolithic_revert(exc),
                        )
                    )
                    continue
            finally:
                rpc("anvil_stopImpersonatingAccount", [operator_lower])

            if _parse_hex_int(tx_receipt.get("status"), "monolithic.status") != 1:
                observations.append(
                    MonolithicSizeDrillObservation(
                        size_eth=size_eth,
                        executed=False,
                        natural_spread_positive=False,
                        deadline=deadline,
                        coinbase_bribe_wei=0,
                        revert_reason="monolithic_tx_reverted_status_0",
                    )
                )
                continue

            tx_gas_used = _parse_hex_int(tx_receipt.get("gasUsed"), "monolithic.gasUsed")
            raw_logs = tx_receipt.get("logs", [])
            if not isinstance(raw_logs, list):
                raise RuntimeError("malformed logs list in monolithic tx receipt")

            actual_wsteth_out = extract_erc20_transfer_amount(
                raw_logs,
                token_address=WSTETH_ADDRESS,
                from_address=deployed_executor,
                to_address=CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
            )
            if actual_wsteth_out is None:
                actual_wsteth_out = extract_erc20_transfer_amount(
                    raw_logs,
                    token_address=WSTETH_ADDRESS,
                    from_address=EKUBO_CORE_ADDRESS,
                    to_address=deployed_executor,
                )
            if actual_wsteth_out is None or actual_wsteth_out <= 0:
                raise RuntimeError(
                    f"missing wstETH Transfer log in monolithic tx receipt for size {size_eth} ETH"
                )

            burn_events = extract_tokens_burned_events(
                raw_logs, reth_address=RETH_ADDRESS, burner_address=deployed_executor
            )
            if len(burn_events) != 1:
                raise RuntimeError(
                    f"expected exactly 1 TokensBurned event for size {size_eth} ETH, "
                    f"found {len(burn_events)}"
                )
            log_reth_burned, evm_eth_redeemed, _ = burn_events[0]
            if log_reth_burned != expected_reth_burned:
                raise RuntimeError(
                    f"TokensBurned reth amount ({log_reth_burned}) != eth_call return "
                    f"({expected_reth_burned}) for size {size_eth} ETH"
                )

            coinbase_eth_after = _parse_hex_int(
                rpc("eth_getBalance", [coinbase_lower, "latest"]),
                "eth_getBalance(coinbase) post-tx",
            )
            executor_eth_after = _parse_hex_int(
                rpc("eth_getBalance", [deployed_executor, "latest"]),
                "eth_getBalance(executor) post-tx",
            )
            coinbase_eth_delta = coinbase_eth_after - coinbase_eth_before
            executor_eth_delta = executor_eth_after - executor_eth_before

            post_allowance = decode_uint256_return(
                _eth_call_bytes(
                    rpc,
                    to=WSTETH_ADDRESS,
                    data=encode_erc20_allowance_calldata(
                        deployed_executor, CURVE_WSTETH_RETH_CRYPTO_ADDRESS
                    ),
                ),
                "wstETH.allowance(executor, curve)",
            )
            post_wsteth_bal = decode_uint256_return(
                _eth_call_bytes(
                    rpc,
                    to=WSTETH_ADDRESS,
                    data=encode_erc20_balance_of_calldata(deployed_executor),
                ),
                "wstETH.balanceOf(executor)",
            )
            post_reth_bal = decode_uint256_return(
                _eth_call_bytes(
                    rpc,
                    to=RETH_ADDRESS,
                    data=encode_erc20_balance_of_calldata(deployed_executor),
                ),
                "rETH.balanceOf(executor)",
            )

            # 4c. Revert to clean pre-tx snapshot to verify Curve.get_dy(0, 1, actual_wsteth_out)
            # and rETH.getEthValue(reth_burned) against untouched pre-tx pool reserves!
            reverted_post = rpc("evm_revert", [snapshot_id])
            if reverted_post is not True:
                raise RuntimeError(f"evm_revert failed after size {size_eth} ETH")
            snapshot_id = rpc("evm_snapshot", [])
            if type(snapshot_id) is not str or not snapshot_id.startswith("0x"):
                raise RuntimeError(f"invalid evm_snapshot id after post-tx revert: {snapshot_id!r}")

            curve_get_dy_reth_wei = decode_uint256_return(
                _eth_call_bytes(
                    rpc,
                    to=CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
                    data=encode_curve_get_dy_calldata(
                        CURVE_COINS_WSTETH_INDEX,
                        CURVE_COINS_RETH_INDEX,
                        actual_wsteth_out,
                    ),
                ),
                f"Curve.get_dy({size_eth} ETH)",
            )
            reth_get_eth_value_wei = decode_uint256_return(
                _eth_call_bytes(
                    rpc,
                    to=RETH_ADDRESS,
                    data=encode_reth_get_eth_value_calldata(log_reth_burned),
                ),
                f"rETH.getEthValue({size_eth} ETH)",
            )

            observations.append(
                MonolithicSizeDrillObservation(
                    size_eth=size_eth,
                    executed=True,
                    natural_spread_positive=True,
                    deadline=deadline,
                    coinbase_bribe_wei=chosen_bribe_wei,
                    min_profit_wei=0,
                    min_wsteth_out_wei=1,
                    min_reth_out_wei=1,
                    reth_burn_wei=UINT128_MAX,
                    monolithic_tx_gas_used=tx_gas_used,
                    actual_wsteth_out_wei=actual_wsteth_out,
                    curve_get_dy_reth_wei=curve_get_dy_reth_wei,
                    reth_burned_wei=log_reth_burned,
                    reth_get_eth_value_wei=reth_get_eth_value_wei,
                    evm_eth_redeemed_wei=evm_eth_redeemed,
                    eth_profit_wei=expected_eth_profit,
                    executor_eth_delta_wei=executor_eth_delta,
                    coinbase_eth_delta_wei=coinbase_eth_delta,
                    tokens_burned_event_count=len(burn_events),
                    post_tx_wsteth_allowance_wei=post_allowance,
                    post_tx_executor_wsteth_balance_wei=post_wsteth_bal,
                    post_tx_executor_reth_balance_wei=post_reth_bal,
                )
            )

        artifact_snapshot = ExecutorArtifactSnapshot(
            runtime_bytecode_bytes=int(artifact_measured["runtime_bytecode_bytes"]),
            creation_bytecode_bytes=int(artifact_measured["creation_bytecode_bytes"]),
            runtime_bytecode_keccak256=str(artifact_measured["runtime_bytecode_keccak256"]),
            runtime_bytecode_sha256=str(artifact_measured["runtime_bytecode_sha256"]),
            creation_bytecode_keccak256=str(artifact_measured["creation_bytecode_keccak256"]),
            creation_bytecode_sha256=str(artifact_measured["creation_bytecode_sha256"]),
            deploy_gas_used=deploy_gas_used,
            owner_setup_verified=True,
        )

        report = build_reth_curve_monolithic_anvil_drill_report(
            capture_mode=CAPTURE_MODE_LIVE_OSAKA_FORK,
            anvil_backend=anvil_backend,
            hardfork=hardfork,
            chain_id=chain_id,
            fork_block_number=fork_block_number,
            fork_block_hash=fork_block_hash,
            fork_parent_hash=fork_parent_hash,
            fork_block_timestamp=fork_block_timestamp,
            fork_base_fee_wei=fork_base_fee_wei,
            deployed_executor_address=deployed_executor,
            executor_artifact=artifact_snapshot,
            coin0_address=coin0,
            coin1_address=coin1,
            curve_wsteth_reserve_wei=curve_wsteth_reserve_wei,
            curve_reth_reserve_wei=curve_reth_reserve_wei,
            steth_per_token_wad=steth_per_token_wad,
            reth_exchange_rate_wad=reth_exchange_rate_wad,
            reth_collateral_before_topup_wei=reth_collateral_before_topup_wei,
            reth_collateral_topup_added_wei=reth_topup_eth_wei,
            observations=observations,
            fork_owner_address=owner_lower,
            fork_operator_address=operator_lower,
            fork_guardian_address=guardian_lower,
            fork_treasury_address=treasury_lower,
            fork_revenue_sink_address=revenue_sink_lower,
            fork_coinbase_address=coinbase_lower,
            executor_max_bribe_wei=executor_max_bribe_wei,
            drill_coinbase_bribe_wei=drill_coinbase_bribe_wei,
            bribe_min_gross_profit_wei=bribe_min_gross_profit_wei,
            fork_url_redacted=fork_url_redacted,
            offline_fixture_file_sha256=None,
            artifact_file_sha256=artifact_file_sha256,
            curve_venues_report=curve_venues_report,
            curve_venues_file_sha256=curve_venues_file_sha256,
            existing_disjoint_eval_report=existing_disjoint_eval_report,
            existing_disjoint_eval_file_sha256=existing_disjoint_eval_file_sha256,
        )
        if not verify_reth_curve_monolithic_anvil_drill_report(report):
            raise RuntimeError("internal self-verification failed for live monolithic Curve drill")
        return report
    finally:
        if close_client is not None:
            close_client()


def run_live_osaka_fork_drill(
    *,
    artifact_json: Path = DEFAULT_EXECUTOR_ARTIFACT_RELPATH,
    fork_url: str = DEFAULT_FORK_URL,
    fork_block_number: int | None = None,
    expected_fork_block_hash: str | None = None,
    anvil_mode: str = DEFAULT_ANVIL_MODE,
    hardfork: str = DEFAULT_HARDFORK,
    docker_image: str = DEFAULT_DOCKER_IMAGE,
    sizes_eth: Sequence[int] = DEFAULT_MONOLITHIC_DRILL_SIZES_ETH,
    drill_coinbase_bribe_wei: int = DEFAULT_DRILL_COINBASE_BRIBE_WEI,
    reth_topup_eth_wei: int = DEFAULT_RETH_TOPUP_ETH_WEI,
    startup_timeout_s: int = DEFAULT_STARTUP_TIMEOUT_S,
    rpc_timeout_s: int = DEFAULT_RPC_TIMEOUT_S,
    curve_venues_report: Mapping[str, Any] | None = None,
    curve_venues_file_sha256: str | None = None,
    existing_disjoint_eval_report: Mapping[str, Any] | None = None,
    existing_disjoint_eval_file_sha256: str | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    sleep_fn: Callable[[int], None] = _sleep_s_int,
) -> dict[str, Any]:
    """Spawn ephemeral loopback Osaka Anvil, deploy executor, run monolithic drill & tear down."""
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

    artifact_measured, creation_bytes, artifact_sha = load_verified_executor_artifact(artifact_json)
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

        return run_monolithic_drill_on_rpc(
            local_rpc_url=local_rpc_url,
            anvil_backend=backend,
            fork_url_redacted=redacted_url,
            artifact_measured=artifact_measured,
            creation_bytecode=creation_bytes,
            artifact_file_sha256=artifact_sha,
            hardfork=hardfork,
            sizes_eth=sizes_eth,
            expected_fork_block_number=pinned_block,
            expected_fork_block_hash=pinned_hash,
            drill_coinbase_bribe_wei=drill_coinbase_bribe_wei,
            reth_topup_eth_wei=reth_topup_eth_wei,
            curve_venues_report=curve_venues_report,
            curve_venues_file_sha256=curve_venues_file_sha256,
            existing_disjoint_eval_report=existing_disjoint_eval_report,
            existing_disjoint_eval_file_sha256=existing_disjoint_eval_file_sha256,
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


def _parse_observations_from_rows(raw_rows: object) -> list[MonolithicSizeDrillObservation]:
    if not isinstance(raw_rows, list) or not raw_rows:
        raise ValueError("fixture observations must be a non-empty list")
    out: list[MonolithicSizeDrillObservation] = []
    for idx, item in enumerate(raw_rows):
        if not isinstance(item, Mapping):
            raise ValueError(f"observations[{idx}] must be an object")
        size_eth = _parse_int_or_dec_str(item.get("size_eth"), f"observations[{idx}].size_eth")
        deadline = _parse_int_or_dec_str(item.get("deadline"), f"observations[{idx}].deadline")
        if size_eth is None or deadline is None:
            raise ValueError(f"observations[{idx}] missing required size_eth or deadline")
        executed = item.get("executed")
        nat_pos = item.get("natural_spread_positive")
        if type(executed) is not bool or type(nat_pos) is not bool:
            raise ValueError(
                f"observations[{idx}] executed and natural_spread_positive must be bool"
            )
        bribe_val = _parse_int_or_dec_str(
            item.get("coinbase_bribe_wei", 0), f"observations[{idx}].coinbase_bribe_wei"
        )
        min_prof_val = _parse_int_or_dec_str(
            item.get("min_profit_wei", 0), f"observations[{idx}].min_profit_wei"
        )
        min_ws_val = _parse_int_or_dec_str(
            item.get("min_wsteth_out_wei", 1), f"observations[{idx}].min_wsteth_out_wei"
        )
        min_re_val = _parse_int_or_dec_str(
            item.get("min_reth_out_wei", 1), f"observations[{idx}].min_reth_out_wei"
        )
        burn_cap_val = _parse_int_or_dec_str(
            item.get("reth_burn_wei", UINT128_MAX), f"observations[{idx}].reth_burn_wei"
        )
        if (
            bribe_val is None
            or min_prof_val is None
            or min_ws_val is None
            or min_re_val is None
            or burn_cap_val is None
        ):
            raise ValueError(f"observations[{idx}] missing packed intent bounds")

        out.append(
            MonolithicSizeDrillObservation(
                size_eth=size_eth,
                executed=executed,
                natural_spread_positive=nat_pos,
                deadline=deadline,
                coinbase_bribe_wei=bribe_val,
                min_profit_wei=min_prof_val,
                min_wsteth_out_wei=min_ws_val,
                min_reth_out_wei=min_re_val,
                reth_burn_wei=burn_cap_val,
                monolithic_tx_gas_used=_parse_int_or_dec_str(
                    item.get("monolithic_tx_gas_used"),
                    f"observations[{idx}].monolithic_tx_gas_used",
                    allow_none=True,
                ),
                actual_wsteth_out_wei=_parse_int_or_dec_str(
                    item.get("actual_wsteth_out_wei"),
                    f"observations[{idx}].actual_wsteth_out_wei",
                    allow_none=True,
                ),
                curve_get_dy_reth_wei=_parse_int_or_dec_str(
                    item.get("curve_get_dy_reth_wei"),
                    f"observations[{idx}].curve_get_dy_reth_wei",
                    allow_none=True,
                ),
                reth_burned_wei=_parse_int_or_dec_str(
                    item.get("reth_burned_wei"),
                    f"observations[{idx}].reth_burned_wei",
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
                eth_profit_wei=_parse_int_or_dec_str(
                    item.get("eth_profit_wei"),
                    f"observations[{idx}].eth_profit_wei",
                    allow_none=True,
                ),
                executor_eth_delta_wei=_parse_int_or_dec_str(
                    item.get("executor_eth_delta_wei"),
                    f"observations[{idx}].executor_eth_delta_wei",
                    allow_none=True,
                ),
                coinbase_eth_delta_wei=_parse_int_or_dec_str(
                    item.get("coinbase_eth_delta_wei"),
                    f"observations[{idx}].coinbase_eth_delta_wei",
                    allow_none=True,
                ),
                tokens_burned_event_count=_parse_int_or_dec_str(
                    item.get("tokens_burned_event_count"),
                    f"observations[{idx}].tokens_burned_event_count",
                    allow_none=True,
                ),
                post_tx_wsteth_allowance_wei=_parse_int_or_dec_str(
                    item.get("post_tx_wsteth_allowance_wei"),
                    f"observations[{idx}].post_tx_wsteth_allowance_wei",
                    allow_none=True,
                ),
                post_tx_executor_wsteth_balance_wei=_parse_int_or_dec_str(
                    item.get("post_tx_executor_wsteth_balance_wei"),
                    f"observations[{idx}].post_tx_executor_wsteth_balance_wei",
                    allow_none=True,
                ),
                post_tx_executor_reth_balance_wei=_parse_int_or_dec_str(
                    item.get("post_tx_executor_reth_balance_wei"),
                    f"observations[{idx}].post_tx_executor_reth_balance_wei",
                    allow_none=True,
                ),
                revert_reason=(
                    None if item.get("revert_reason") is None else str(item["revert_reason"])
                ),
            )
        )
    return out


def _parse_executor_artifact_snapshot(raw_art: object) -> ExecutorArtifactSnapshot:
    if not isinstance(raw_art, Mapping):
        raise ValueError("fixture must include 'executor_artifact' object")
    rt_bytes = _parse_int_or_dec_str(
        raw_art.get("runtime_bytecode_bytes"), "executor_artifact.runtime_bytecode_bytes"
    )
    cr_bytes = _parse_int_or_dec_str(
        raw_art.get("creation_bytecode_bytes"), "executor_artifact.creation_bytecode_bytes"
    )
    deploy_gas = _parse_int_or_dec_str(
        raw_art.get("deploy_gas_used"), "executor_artifact.deploy_gas_used"
    )
    if rt_bytes is None or cr_bytes is None or deploy_gas is None:
        raise ValueError("executor_artifact missing required byte counts or deploy_gas_used")
    return ExecutorArtifactSnapshot(
        runtime_bytecode_bytes=rt_bytes,
        creation_bytecode_bytes=cr_bytes,
        runtime_bytecode_keccak256=str(raw_art.get("runtime_bytecode_keccak256", "")),
        runtime_bytecode_sha256=str(raw_art.get("runtime_bytecode_sha256", "")),
        creation_bytecode_keccak256=str(raw_art.get("creation_bytecode_keccak256", "")),
        creation_bytecode_sha256=str(raw_art.get("creation_bytecode_sha256", "")),
        deploy_gas_used=deploy_gas,
        owner_setup_verified=bool(raw_art.get("owner_setup_verified", True)),
    )


def run_offline_fixture_drill(
    *,
    fixture_doc: Mapping[str, Any],
    fixture_file_sha256: str,
    curve_venues_report: Mapping[str, Any] | None = None,
    curve_venues_file_sha256: str | None = None,
    existing_disjoint_eval_report: Mapping[str, Any] | None = None,
    existing_disjoint_eval_file_sha256: str | None = None,
) -> dict[str, Any]:
    """Deterministically replay & seal ``oasis.reth-curve-monolithic-anvil-drill.v1`` offline."""
    schema = fixture_doc.get("schema")
    if schema == MONOLITHIC_DRILL_SCHEMA:
        if not verify_reth_curve_monolithic_anvil_drill_report(fixture_doc):
            raise ValueError(
                "input sealed drill report failed verify_reth_curve_monolithic_anvil_drill_report"
            )
        prov = fixture_doc["provenance"]
        state = fixture_doc["protocol_state"]
        params = fixture_doc["parameters"]
        art_snap = _parse_executor_artifact_snapshot(fixture_doc["executor_artifact"])
        observations = _parse_observations_from_rows(fixture_doc["size_drills"])
        report = build_reth_curve_monolithic_anvil_drill_report(
            capture_mode=CAPTURE_MODE_OFFLINE_FIXTURE,
            anvil_backend=ANVIL_BACKEND_OFFLINE,
            hardfork=str(prov["hardfork"]),
            chain_id=int(prov["chain_id"]),
            fork_block_number=int(prov["fork_block_number"]),
            fork_block_hash=str(prov["fork_block_hash"]),
            fork_parent_hash=str(prov["fork_parent_hash"]),
            fork_block_timestamp=int(prov["fork_block_timestamp"]),
            fork_base_fee_wei=int(prov["fork_base_fee_wei"], 10),
            deployed_executor_address=str(prov["deployed_executor_address"]),
            executor_artifact=art_snap,
            coin0_address=str(state["coin0_address"]),
            coin1_address=str(state["coin1_address"]),
            curve_wsteth_reserve_wei=int(state["curve_wsteth_reserve_wei"], 10),
            curve_reth_reserve_wei=int(state["curve_reth_reserve_wei"], 10),
            steth_per_token_wad=int(state["steth_per_token_wad"], 10),
            reth_exchange_rate_wad=int(state["reth_exchange_rate_wad"], 10),
            reth_collateral_before_topup_wei=int(state["reth_collateral_before_topup_wei"], 10),
            reth_collateral_topup_added_wei=int(state["reth_collateral_topup_added_wei"], 10),
            observations=observations,
            fork_owner_address=str(prov["fork_owner_address"]),
            fork_operator_address=str(prov["fork_operator_address"]),
            fork_guardian_address=str(prov["fork_guardian_address"]),
            fork_treasury_address=str(prov["fork_treasury_address"]),
            fork_revenue_sink_address=str(prov["fork_revenue_sink_address"]),
            fork_coinbase_address=str(prov["fork_coinbase_address"]),
            executor_max_bribe_wei=int(params["executor_max_bribe_wei"], 10),
            drill_coinbase_bribe_wei=int(params["drill_coinbase_bribe_wei"], 10),
            bribe_min_gross_profit_wei=int(params["bribe_min_gross_profit_wei"], 10),
            fork_url_redacted=None,
            offline_fixture_file_sha256=fixture_file_sha256,
            artifact_file_sha256=prov["artifact_file_sha256"],
            curve_venues_report=curve_venues_report,
            curve_venues_file_sha256=curve_venues_file_sha256,
            existing_disjoint_eval_report=existing_disjoint_eval_report,
            existing_disjoint_eval_file_sha256=existing_disjoint_eval_file_sha256,
        )
    elif schema == OFFLINE_FIXTURE_SCHEMA:
        fork = fixture_doc.get("fork")
        state = fixture_doc.get("protocol_state")
        if not isinstance(fork, Mapping) or not isinstance(state, Mapping):
            raise ValueError("offline fixture must include 'fork' and 'protocol_state' objects")
        art_snap = _parse_executor_artifact_snapshot(fixture_doc.get("executor_artifact"))
        fork_block = _parse_int_or_dec_str(fork.get("fork_block_number"), "fork.fork_block_number")
        fork_ts = _parse_int_or_dec_str(
            fork.get("fork_block_timestamp"), "fork.fork_block_timestamp"
        )
        fork_base_fee = _parse_int_or_dec_str(
            fork.get("fork_base_fee_wei"), "fork.fork_base_fee_wei"
        )
        chain_id = _parse_int_or_dec_str(fork.get("chain_id", CHAIN_ID), "fork.chain_id")
        steth_rate = _parse_int_or_dec_str(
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
        reth_before = _parse_int_or_dec_str(
            state.get("reth_collateral_before_topup_wei"),
            "protocol_state.reth_collateral_before_topup_wei",
        )
        reth_added = _parse_int_or_dec_str(
            state.get("reth_collateral_topup_added_wei"),
            "protocol_state.reth_collateral_topup_added_wei",
        )
        if (
            fork_block is None
            or fork_ts is None
            or fork_base_fee is None
            or chain_id is None
            or steth_rate is None
            or reth_rate is None
            or wsteth_res is None
            or reth_res is None
            or reth_before is None
            or reth_added is None
        ):
            raise ValueError("offline fixture missing required integer fork or protocol fields")
        observations = _parse_observations_from_rows(fixture_doc.get("observations"))
        report = build_reth_curve_monolithic_anvil_drill_report(
            capture_mode=CAPTURE_MODE_OFFLINE_FIXTURE,
            anvil_backend=ANVIL_BACKEND_OFFLINE,
            hardfork=str(fork.get("hardfork", DEFAULT_HARDFORK)),
            chain_id=chain_id,
            fork_block_number=fork_block,
            fork_block_hash=str(fork.get("fork_block_hash", "")),
            fork_parent_hash=str(fork.get("fork_parent_hash", ZERO_HASH32)),
            fork_block_timestamp=fork_ts,
            fork_base_fee_wei=fork_base_fee,
            deployed_executor_address=str(fork.get("deployed_executor_address", "")),
            executor_artifact=art_snap,
            coin0_address=str(state.get("coin0_address", WSTETH_ADDRESS)),
            coin1_address=str(state.get("coin1_address", RETH_ADDRESS)),
            curve_wsteth_reserve_wei=wsteth_res,
            curve_reth_reserve_wei=reth_res,
            steth_per_token_wad=steth_rate,
            reth_exchange_rate_wad=reth_rate,
            reth_collateral_before_topup_wei=reth_before,
            reth_collateral_topup_added_wei=reth_added,
            observations=observations,
            fork_owner_address=str(fork.get("fork_owner_address", DEFAULT_FORK_OWNER_ADDRESS)),
            fork_operator_address=str(
                fork.get("fork_operator_address", DEFAULT_FORK_OPERATOR_ADDRESS)
            ),
            fork_guardian_address=str(
                fork.get("fork_guardian_address", DEFAULT_FORK_GUARDIAN_ADDRESS)
            ),
            fork_treasury_address=str(
                fork.get("fork_treasury_address", DEFAULT_FORK_TREASURY_ADDRESS)
            ),
            fork_revenue_sink_address=str(
                fork.get("fork_revenue_sink_address", DEFAULT_FORK_REVENUE_SINK_ADDRESS)
            ),
            fork_coinbase_address=str(
                fork.get("fork_coinbase_address", DEFAULT_FORK_COINBASE_ADDRESS)
            ),
            fork_url_redacted=None,
            offline_fixture_file_sha256=fixture_file_sha256,
            artifact_file_sha256=fork.get("artifact_file_sha256"),
            curve_venues_report=curve_venues_report,
            curve_venues_file_sha256=curve_venues_file_sha256,
            existing_disjoint_eval_report=existing_disjoint_eval_report,
            existing_disjoint_eval_file_sha256=existing_disjoint_eval_file_sha256,
        )
    else:
        raise ValueError(
            f"unsupported offline fixture schema: {schema!r}; expected {OFFLINE_FIXTURE_SCHEMA!r} "
            f"or {MONOLITHIC_DRILL_SCHEMA!r}"
        )

    if not verify_reth_curve_monolithic_anvil_drill_report(report):
        raise RuntimeError("internal self-verification failed for offline monolithic Curve drill")
    return report


# ---------------------------------------------------------------------------
# CLI argument parser & main entrypoint
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Local loopback Osaka Anvil monolithic single-tx ekubo_wsteth_curve_2hop (0xbb890557) "
            "drill & 0-RPC calibrated gas backfill sensitivity engine "
            "(oasis.reth-curve-monolithic-anvil-drill.v1)."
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
        help="Launch ephemeral local loopback 127.0.0.1 Osaka Anvil fork and run live drill.",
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
        "--artifact-json",
        type=Path,
        default=DEFAULT_EXECUTOR_ARTIFACT_RELPATH,
        help=(
            "Compiled Foundry OasisAtomicRethBurnExecutor JSON artifact "
            f"(default: {DEFAULT_EXECUTOR_ARTIFACT_RELPATH})."
        ),
    )
    parser.add_argument(
        "--curve-venues-json",
        type=Path,
        default=None,
        help=(
            "Optional verified oasis.reth-curve-venues-probe.v1 JSON for default pinned fork "
            "block/hash and offline CurveLadderOracle lower-bound conservatism verification."
        ),
    )
    parser.add_argument(
        "--existing-disjoint-eval-json",
        type=Path,
        default=None,
        help=(
            "Optional verified oasis.reth-tri-deep-fluid-disjoint.v1 JSON for 0-RPC calibrated "
            "monolithic gas backfill ranking cell-flip check."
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
        default=",".join(str(s) for s in DEFAULT_MONOLITHIC_DRILL_SIZES_ETH),
        help=(
            "Comma-separated strictly increasing ETH flash sizes to drill "
            "(default: 1,5,10,24,28,40)."
        ),
    )
    parser.add_argument(
        "--coinbase-bribe-wei",
        type=_nonneg_int_arg,
        default=DEFAULT_DRILL_COINBASE_BRIBE_WEI,
        help=(
            "Builder coinbase bribe in wei when gross profit exceeds 0.002 ETH "
            f"(default: {DEFAULT_DRILL_COINBASE_BRIBE_WEI})."
        ),
    )
    parser.add_argument(
        "--reth-topup-eth-wei",
        type=_nonneg_int_arg,
        default=DEFAULT_RETH_TOPUP_ETH_WEI,
        help=(
            "Local loopback fork ETH balance added to RocketTokenRETH so burn() executes across "
            f"all sizes (default: {DEFAULT_RETH_TOPUP_ETH_WEI})."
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
        artifact_input_for_alias = args.artifact_json if args.live_osaka_fork else None
        _check_no_output_aliasing(
            args.output_json,
            args.output_md,
            (
                args.offline_fixture_json,
                artifact_input_for_alias,
                args.curve_venues_json,
                args.existing_disjoint_eval_json,
            ),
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

        disjoint_doc: Mapping[str, Any] | None = None
        disjoint_sha: str | None = None
        if args.existing_disjoint_eval_json is not None:
            disjoint_doc, disjoint_sha = _load_strict_regular_json(
                args.existing_disjoint_eval_json, "--existing-disjoint-eval-json"
            )
            if not verify_reth_tri_deep_fluid_disjoint_report(disjoint_doc):
                raise ValueError(
                    "--existing-disjoint-eval-json failed "
                    "verify_reth_tri_deep_fluid_disjoint_report"
                )

        if args.offline_fixture_json is not None:
            fixture_doc, fixture_sha = _load_strict_regular_json(
                args.offline_fixture_json, "--offline-fixture-json"
            )
            report = run_offline_fixture_drill(
                fixture_doc=fixture_doc,
                fixture_file_sha256=fixture_sha,
                curve_venues_report=curve_venues_doc,
                curve_venues_file_sha256=curve_venues_sha,
                existing_disjoint_eval_report=disjoint_doc,
                existing_disjoint_eval_file_sha256=disjoint_sha,
            )
        else:
            sizes_eth = parse_drill_sizes_eth_csv(args.sizes_eth)
            runner = run_live_osaka_fork_drill if live_runner is None else live_runner
            report = runner(
                artifact_json=args.artifact_json,
                fork_url=args.fork_url,
                fork_block_number=args.fork_block_number,
                expected_fork_block_hash=args.expected_fork_block_hash,
                anvil_mode=args.anvil_mode,
                hardfork=args.hardfork,
                docker_image=args.docker_image,
                sizes_eth=sizes_eth,
                drill_coinbase_bribe_wei=args.coinbase_bribe_wei,
                reth_topup_eth_wei=args.reth_topup_eth_wei,
                startup_timeout_s=args.startup_timeout_s,
                rpc_timeout_s=args.rpc_timeout_s,
                curve_venues_report=curve_venues_doc,
                curve_venues_file_sha256=curve_venues_sha,
                existing_disjoint_eval_report=disjoint_doc,
                existing_disjoint_eval_file_sha256=disjoint_sha,
            )

        if not verify_reth_curve_monolithic_anvil_drill_report(report):
            raise RuntimeError("self-verification failed before writing output report")
        md_text = (
            render_reth_curve_monolithic_anvil_drill_markdown(report)
            if args.output_md is not None
            else None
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

    disjoint_res = report["gas_backfill_sensitivity"]["disjoint_eval_backfill"]
    stdout_summary = {
        "schema": report["schema"],
        "output_json": str(args.output_json),
        "output_md": None if args.output_md is None else str(args.output_md),
        "report_sha256": report["report_sha256"],
        "capture_mode": report["provenance"]["capture_mode"],
        "fork_block_number": report["provenance"]["fork_block_number"],
        "gas_verdict": report["summary"]["gas_verdict"],
        "recommended_monolithic_tx_base_gas": report["summary"][
            "recommended_monolithic_tx_base_gas"
        ],
        "gas_savings_vs_standalone_495k": report["summary"]["gas_savings_vs_standalone_495k"],
        "all_sizes_executed": report["summary"]["all_sizes_executed"],
        "all_within_1bps_curve_parity": report["summary"]["all_within_1bps_curve_parity"],
        "all_zero_allowance_and_residual_verified": report["summary"][
            "all_zero_allowance_and_residual_verified"
        ],
        "disjoint_eval_zero_cells_flipped": (
            None if disjoint_res is None else disjoint_res["zero_cells_flipped"]
        ),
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
    "load_verified_executor_artifact",
    "main",
    "redact_fork_url",
    "resolve_live_osaka_anvil_backend",
    "run_live_osaka_fork_drill",
    "run_monolithic_drill_on_rpc",
    "run_offline_fixture_drill",
    "validate_fork_url",
    "write_exclusive_canonical_json",
    "write_exclusive_markdown",
]

if __name__ == "__main__":
    raise SystemExit(main())
