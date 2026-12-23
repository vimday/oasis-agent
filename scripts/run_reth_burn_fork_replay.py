#!/usr/bin/env python3
"""Head-to-head Cancun Anvil Ethereum Mainnet-Fork replay harness for OasisInventoryBurnExecutor.

Deploys compiled `OasisInventoryBurnExecutor` onto a loopback Cancun Anvil fork pinned to a real
Ethereum mainnet block (default `26676034`, parent of competitor `0x3f64` 1d burn `0x5909c368...`
at `26676035`), funds the executor on the local fork via `anvil_impersonateAccount` from a real
mainnet rETH holder (zero storage-slot guessing), snapshots state (`evm_snapshot`), and executes
BOTH paths against REAL Rocket Pool mainnet bytecode on the exact same restored snapshot:
  - Path A: `executeInventoryBurn(BurnParams)` (full guarded path)
  - Path B: `executeInventoryBurnExact(ExactBurnParams)` (gas-golfed exact-amount hot path)

Uses ONLY ephemeral runtime-generated local test keys (`Account.create()`), never reads `.env`,
binds Anvil strictly to `127.0.0.1`, never broadcasts on any external network, verifies `1 wei`
dust-sentinel preservation and `0 wei` unaccounted native ETH residual, and writes a deterministic
JSON report (`schema: "oasis.reth-burn-fork-replay.v1"`) with `report_sha256`,
`execution_eligible: false`, and `release_permitted: false`.
"""

import argparse
import json
import shutil
import socket
import subprocess
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from eth_abi.abi import decode
from eth_account import Account
from eth_hash.auto import keccak
from web3 import Web3
from web3.types import TxReceipt

from oasis_agent.models.common import canonical_json, normalize_address, sha256_hex

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCHEMA = "oasis.reth-burn-fork-replay.v1"
_ETHEREUM_CHAIN_ID = 1
_MAX_MINIPOOLS = 8
_ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"

_DEFAULT_DOCKER_IMAGE = "ghcr.io/foundry-rs/foundry:latest"
_DEFAULT_ARTIFACTS_DIR = Path("contracts/out")
_EXECUTOR_ARTIFACT_REL = "OasisInventoryBurnExecutor.sol/OasisInventoryBurnExecutor.json"
_DEFAULT_FORK_URL = "https://eth.drpc.org"
_DEFAULT_FORK_BLOCK = 26_676_034
_DEFAULT_MINIPOOLS = "0x3c1441be074932d187f6691bc196232d11b1f764"
_DEFAULT_RETH_BURN_WEI = 6_026_358_438_978_224
_DEFAULT_BRIBE_WEI = 91_675_000_000_000
_DEFAULT_COMPETITOR_GAS = 193_686
_DEFAULT_EXECUTOR_RETH_WEI = 1_077_280_000_000_000_000
_DEFAULT_EXECUTOR_ETH_WEI = 652_420_000_000_000_000
_DEFAULT_STARTUP_TIMEOUT_S = 45

# Canonical Ethereum Mainnet Rocket Pool rETH and prioritized rETH holder donors on fork.
ROCKET_TOKEN_RETH_ADDRESS = "0xae78736cd615f374d3085123a210448e74fc6393"
COMPETITOR_RETH_HOLDER_ADDRESS = "0x000000003f645570b6f04a9db0f0623c96a2b081"
DEFAULT_RETH_DONOR_CANDIDATES: tuple[str, ...] = (
    COMPETITOR_RETH_HOLDER_ADDRESS,
    "0x553e9c493678d8606d6a5ba284643db2110df823",  # UniV3 rETH/WETH 0.01%
    "0xa4e0faa58465a2d369aa21b3e42d43374c6f9613",  # UniV3 rETH/WETH 0.05%
    "0xba12222222228d8ba445958a75a0704d566bf2c8",  # Balancer Vault
)
TOKENS_BURNED_TOPIC0 = "0x" + keccak(b"TokensBurned(address,uint256,uint256,uint256)").hex()

# Minimal ABI for interacting with real mainnet RocketTokenRETH on the local fork.
_RETH_MINIMAL_ABI: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "balanceOf",
        "stateMutability": "view",
        "inputs": [{"name": "account", "type": "address"}],
        "outputs": [{"name": "", "type": "uint256"}],
    },
    {
        "type": "function",
        "name": "transfer",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "recipient", "type": "address"},
            {"name": "amount", "type": "uint256"},
        ],
        "outputs": [{"name": "", "type": "bool"}],
    },
    {
        "type": "function",
        "name": "getEthValue",
        "stateMutability": "view",
        "inputs": [{"name": "_rethAmount", "type": "uint256"}],
        "outputs": [{"name": "", "type": "uint256"}],
    },
    {
        "type": "function",
        "name": "getTotalCollateral",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "uint256"}],
    },
]


def _require_int(value: Any, name: str, *, min_value: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < min_value:
        raise ValueError(f"{name} must be an integer >= {min_value}")
    return value


def validate_fork_url(url: str) -> str:
    """Validate fork RPC URL, rejecting credentials, query strings, fragments, and non-HTTPS."""
    if not isinstance(url, str) or not url.strip():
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
    return cleaned


def parse_minipools_arg(raw: str) -> tuple[str, ...]:
    """Parse and validate a comma-separated list of Rocket Pool minipool addresses."""
    if not isinstance(raw, str):
        raise ValueError("minipools must be a string")
    stripped = raw.strip()
    if not stripped:
        return ()
    parts = [item.strip() for item in stripped.split(",")]
    if any(not item for item in parts):
        raise ValueError("minipools list contains an empty address entry")
    if len(parts) > _MAX_MINIPOOLS:
        raise ValueError(f"minipools count {len(parts)} exceeds maximum {_MAX_MINIPOOLS}")
    normalized: list[str] = []
    for item in parts:
        addr = normalize_address(item)
        if addr == _ZERO_ADDRESS:
            raise ValueError("minipools list must not contain the zero address")
        normalized.append(addr)
    return tuple(normalized)


def resolve_anvil_backend(
    requested: str,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> Literal["local", "docker"]:
    """Resolve `local|docker` backend against installed executables."""
    if requested not in ("local", "docker"):
        raise ValueError(f"unsupported anvil backend: {requested!r}; expected 'local' or 'docker'")
    if requested == "local":
        if which_fn("anvil") is None:
            raise RuntimeError("requested --anvil-backend local, but `anvil` is not on PATH")
        return "local"
    if which_fn("docker") is None:
        raise RuntimeError("requested --anvil-backend docker, but `docker` is not on PATH")
    return "docker"


def build_anvil_command(
    *,
    backend: Literal["local", "docker"],
    port: int,
    fork_url: str,
    fork_block: int,
    docker_image: str = _DEFAULT_DOCKER_IMAGE,
    container_name: str | None = None,
) -> tuple[list[str], str | None]:
    """Construct loopback-bound Cancun Anvil mainnet-fork command for local or docker backend."""
    _require_int(port, "port", min_value=1)
    _require_int(fork_block, "fork_block", min_value=1)
    safe_url = validate_fork_url(fork_url)
    if backend == "local":
        cmd = [
            "anvil",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--hardfork",
            "cancun",
            "--chain-id",
            str(_ETHEREUM_CHAIN_ID),
            "--fork-url",
            safe_url,
            "--fork-block-number",
            str(fork_block),
            "--silent",
        ]
        return cmd, None
    name = container_name or f"oasis-reth-fork-{uuid.uuid4().hex[:12]}"
    cmd = [
        "docker",
        "run",
        "--rm",
        "--name",
        name,
        "-p",
        f"127.0.0.1:{port}:{port}",
        "--entrypoint",
        "anvil",
        docker_image,
        "--hardfork",
        "cancun",
        "--chain-id",
        str(_ETHEREUM_CHAIN_ID),
        "--fork-url",
        safe_url,
        "--fork-block-number",
        str(fork_block),
        "--host",
        # Container-internal bind only; host publish stays pinned to 127.0.0.1:{port}.
        "0.0.0.0",  # nosec B104
        "--port",
        str(port),
    ]
    return cmd, name


def load_executor_artifact(artifacts_dir: Path) -> tuple[list[dict[str, Any]], str]:
    """Load ABI and 0x-prefixed deployment bytecode for `OasisInventoryBurnExecutor`."""
    artifact_path = artifacts_dir / _EXECUTOR_ARTIFACT_REL
    if not artifact_path.is_file():
        raise FileNotFoundError(
            f"Foundry artifact missing at {artifact_path}; "
            "run `cd contracts && forge build` before replaying"
        )
    data = json.loads(artifact_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"malformed artifact root at {artifact_path}")
    abi = data.get("abi")
    bytecode_obj = data.get("bytecode")
    bytecode = bytecode_obj.get("object") if isinstance(bytecode_obj, dict) else None
    if not isinstance(abi, list) or not isinstance(bytecode, str) or not bytecode.startswith("0x"):
        raise ValueError(f"malformed artifact ABI or bytecode at {artifact_path}")
    fn_names = {item.get("name") for item in abi if item.get("type") == "function"}
    required_fns = {"executeInventoryBurn", "executeInventoryBurnExact"}
    missing_fns = sorted(required_fns - fn_names)
    if missing_fns:
        raise ValueError(f"artifact missing required functions {missing_fns}; rebuild contracts")
    return abi, bytecode


def filter_optimal_access_list(
    raw_access_list: list[dict[str, Any]],
    *,
    warm_addresses: set[str],
) -> list[dict[str, Any]]:
    """Strip already-warm EIP-2930 addresses unless their storageKeys break even (> 24 keys).

    In Cancun EVM, `from`, `to`, and `block.coinbase` (EIP-3651) start warm. Including an
    already-warm address in an EIP-2930 accessList pays a 2,400-gas address surcharge while
    saving only 100 gas per storage key (break-even strictly > 24 keys). Cold external contracts
    save 100 gas on the address (2,400 + 100 vs 2,600) plus 100 gas per storage key.
    """
    warm_norm = {normalize_address(addr) for addr in warm_addresses}
    filtered: list[dict[str, Any]] = []
    for entry in raw_access_list:
        addr_norm = normalize_address(str(entry["address"]))
        keys = list(entry.get("storageKeys") or [])
        if addr_norm in warm_norm and len(keys) <= 24:
            continue
        filtered.append(
            {
                "address": Web3.to_checksum_address(addr_norm),
                "storageKeys": keys,
            }
        )
    return filtered


def extract_tokens_burned_event(
    logs: list[Any],
    *,
    expected_reth_address: str,
    expected_burner: str,
) -> dict[str, int] | None:
    """Decode canonical Rocket Pool `TokensBurned(from, amount, ethAmount, time)` log if present."""
    target_reth = normalize_address(expected_reth_address)
    target_burner = normalize_address(expected_burner)
    for entry in logs:
        addr = normalize_address(str(entry["address"]))
        topics = entry.get("topics") or []
        if addr != target_reth or len(topics) < 2:
            continue
        topic0 = topics[0]
        topic0_hex = topic0.lower() if isinstance(topic0, str) else ("0x" + bytes(topic0).hex())
        if topic0_hex != TOKENS_BURNED_TOPIC0:
            continue
        topic1 = topics[1]
        burner_bytes = (
            bytes.fromhex(topic1.removeprefix("0x")) if isinstance(topic1, str) else bytes(topic1)
        )
        if len(burner_bytes) != 32 or burner_bytes[:12] != b"\x00" * 12:
            raise ValueError("malformed indexed burner topic in TokensBurned log")
        burner = "0x" + burner_bytes[12:].hex()
        if burner != target_burner:
            continue
        raw_data = entry.get("data", b"")
        data_bytes = (
            bytes.fromhex(raw_data.removeprefix("0x"))
            if isinstance(raw_data, str)
            else bytes(raw_data)
        )
        if len(data_bytes) != 96:
            raise ValueError(f"unexpected TokensBurned data length: {len(data_bytes)}")
        reth_amount, eth_amount, burn_time = decode(["uint256", "uint256", "uint256"], data_bytes)
        return {
            "reth_amount_wei": int(reth_amount),
            "eth_amount_wei": int(eth_amount),
            "burn_timestamp": int(burn_time),
        }
    return None


def compute_path_accounting(
    *,
    path_name: str,
    tx_hash: str,
    gas_used: int,
    effective_gas_price_wei: int,
    block_base_fee_wei: int,
    competitor_gas: int,
    expected_reth_burn_wei: int,
    bribe_wei: int,
    min_dust_sentinel_wei: int,
    executor_reth_before_wei: int,
    executor_reth_after_wei: int,
    executor_eth_before_wei: int,
    executor_eth_after_wei: int,
    operator_eth_before_wei: int,
    operator_eth_after_wei: int,
    coinbase_eth_before_wei: int,
    coinbase_eth_after_wei: int,
    last_nonce_before: int,
    last_nonce_after: int,
    tokens_burned_event: dict[str, int] | None = None,
    access_list_entries: int = 0,
    access_list_storage_keys: int = 0,
) -> dict[str, Any]:
    """Compute strict integer accounting, dust-sentinel, and gas deltas for one replay path."""
    _require_int(gas_used, "gas_used", min_value=1)
    _require_int(effective_gas_price_wei, "effective_gas_price_wei", min_value=0)
    _require_int(block_base_fee_wei, "block_base_fee_wei", min_value=0)
    _require_int(competitor_gas, "competitor_gas", min_value=1)
    _require_int(expected_reth_burn_wei, "expected_reth_burn_wei", min_value=1)
    _require_int(bribe_wei, "bribe_wei", min_value=0)
    _require_int(min_dust_sentinel_wei, "min_dust_sentinel_wei", min_value=0)

    reth_burned_wei = executor_reth_before_wei - executor_reth_after_wei
    executor_eth_delta_wei = executor_eth_after_wei - executor_eth_before_wei
    eth_received_wei = executor_eth_delta_wei + bribe_wei
    net_eth_after_bribe_wei = executor_eth_delta_wei

    tx_gas_fee_wei = gas_used * effective_gas_price_wei
    operator_residual_wei = (operator_eth_before_wei - operator_eth_after_wei) - tx_gas_fee_wei

    priority_tip_per_gas_wei = max(0, effective_gas_price_wei - block_base_fee_wei)
    expected_coinbase_delta_wei = bribe_wei + gas_used * priority_tip_per_gas_wei
    coinbase_delta_wei = coinbase_eth_after_wei - coinbase_eth_before_wei
    coinbase_residual_wei = coinbase_delta_wei - expected_coinbase_delta_wei

    log_eth_residual_wei = 0
    log_reth_residual_wei = 0
    if tokens_burned_event is not None:
        log_eth_residual_wei = eth_received_wei - tokens_burned_event["eth_amount_wei"]
        log_reth_residual_wei = reth_burned_wei - tokens_burned_event["reth_amount_wei"]

    reth_burn_residual_wei = reth_burned_wei - expected_reth_burn_wei
    native_residual_wei = (
        abs(operator_residual_wei) + abs(coinbase_residual_wei) + abs(log_eth_residual_wei)
    )
    sentinel_preserved = executor_reth_after_wei >= min_dust_sentinel_wei and reth_burned_wei == (
        expected_reth_burn_wei
    )

    return {
        "path": path_name,
        "tx_hash": tx_hash.lower(),
        "gas_used": gas_used,
        "competitor_gas": competitor_gas,
        "delta_vs_competitor_gas": gas_used - competitor_gas,
        "effective_gas_price_wei": str(effective_gas_price_wei),
        "block_base_fee_wei": str(block_base_fee_wei),
        "tx_gas_fee_wei": str(tx_gas_fee_wei),
        "reth_burned_wei": str(reth_burned_wei),
        "eth_received_wei": str(eth_received_wei),
        "bribe_paid_wei": str(bribe_wei),
        "net_eth_after_bribe_wei": str(net_eth_after_bribe_wei),
        "executor_reth_before_wei": str(executor_reth_before_wei),
        "executor_reth_after_wei": str(executor_reth_after_wei),
        "executor_eth_before_wei": str(executor_eth_before_wei),
        "executor_eth_after_wei": str(executor_eth_after_wei),
        "coinbase_delta_wei": str(coinbase_delta_wei),
        "operator_residual_wei": str(operator_residual_wei),
        "coinbase_residual_wei": str(coinbase_residual_wei),
        "log_eth_residual_wei": str(log_eth_residual_wei),
        "log_reth_residual_wei": str(log_reth_residual_wei),
        "reth_burn_residual_wei": str(reth_burn_residual_wei),
        "native_residual_wei": str(native_residual_wei),
        "zero_wei_residual": (
            native_residual_wei == 0 and log_reth_residual_wei == 0 and reth_burn_residual_wei == 0
        ),
        "min_dust_sentinel_wei": str(min_dust_sentinel_wei),
        "sentinel_preserved": sentinel_preserved,
        "last_nonce_before": last_nonce_before,
        "last_nonce_after": last_nonce_after,
        "tokens_burned_event_verified": tokens_burned_event is not None,
        "access_list_entries": access_list_entries,
        "access_list_storage_keys": access_list_storage_keys,
    }


def assemble_replay_report(
    *,
    anvil_backend: Literal["local", "docker"],
    fork_url: str,
    fork_block_number: int,
    fork_block_hash: str,
    fork_block_timestamp: int,
    fork_base_fee_wei: int,
    reth_address: str,
    reth_code_sha256: str,
    reth_donor: str,
    executor_address: str,
    minipools: tuple[str, ...],
    reth_burn_wei: int,
    bribe_wei: int,
    competitor_gas: int,
    executor_reth_funding_wei: int,
    executor_eth_funding_wei: int,
    path_a: dict[str, Any],
    path_b: dict[str, Any],
    retrieved_at: str | None = None,
) -> dict[str, Any]:
    """Assemble deterministic `oasis.reth-burn-fork-replay.v1` report with SHA-256 hash."""
    savings_vs_guarded_gas = int(path_a["gas_used"]) - int(path_b["gas_used"])
    path_b_with_savings = {
        **path_b,
        "savings_vs_guarded_gas": savings_vs_guarded_gas,
    }
    invariants_ok = bool(
        path_a["zero_wei_residual"]
        and path_b["zero_wei_residual"]
        and path_a["sentinel_preserved"]
        and path_b["sentinel_preserved"]
        and path_b["last_nonce_before"] == path_b["last_nonce_after"]
    )
    report: dict[str, Any] = {
        "schema": _SCHEMA,
        "execution_eligible": False,
        "release_permitted": False,
        "retrieved_at": retrieved_at or datetime.now(UTC).isoformat(),
        "chain_id": _ETHEREUM_CHAIN_ID,
        "hardfork": "cancun",
        "anvil_backend": anvil_backend,
        "fork_provenance": {
            "fork_url": fork_url,
            "fork_block_number": fork_block_number,
            "fork_block_hash": fork_block_hash.lower(),
            "fork_block_timestamp": fork_block_timestamp,
            "fork_base_fee_wei": str(fork_base_fee_wei),
            "reth_address": normalize_address(reth_address),
            "reth_code_sha256": reth_code_sha256,
            "reth_donor": normalize_address(reth_donor),
            "executor_address": normalize_address(executor_address),
        },
        "replay_inputs": {
            "minipools": list(minipools),
            "minipool_count": len(minipools),
            "reth_burn_wei": str(reth_burn_wei),
            "bribe_wei": str(bribe_wei),
            "competitor_gas": competitor_gas,
            "executor_reth_funding_wei": str(executor_reth_funding_wei),
            "executor_eth_funding_wei": str(executor_eth_funding_wei),
        },
        "path_a_guarded": path_a,
        "path_b_exact": path_b_with_savings,
        "comparison": {
            "competitor_gas": competitor_gas,
            "guarded_gas_used": int(path_a["gas_used"]),
            "exact_gas_used": int(path_b["gas_used"]),
            "savings_vs_guarded_gas": savings_vs_guarded_gas,
            "guarded_delta_vs_competitor_gas": int(path_a["delta_vs_competitor_gas"]),
            "exact_delta_vs_competitor_gas": int(path_b["delta_vs_competitor_gas"]),
            "exact_matches_or_beats_competitor": int(path_b["gas_used"]) <= competitor_gas,
            "invariants_passed": invariants_ok,
        },
    }
    report["report_sha256"] = sha256_hex(canonical_json(report))
    return report


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _stop_anvil(proc: subprocess.Popen[bytes], container_name: str | None) -> None:
    if container_name is not None:
        subprocess.run(
            ["docker", "rm", "-f", container_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def _rpc_request(w3: Web3, method: str, params: list[Any]) -> Any:
    resp = w3.provider.make_request(method, params)
    if isinstance(resp, dict) and resp.get("error") is not None:
        raise RuntimeError(f"Anvil JSON-RPC {method} failed: {resp['error']!r}")
    if not isinstance(resp, dict) or "result" not in resp:
        raise RuntimeError(f"malformed Anvil JSON-RPC response for {method}: {resp!r}")
    return resp["result"]


def _send_signed_tx(
    w3: Web3,
    account: Any,
    chain_id: int,
    tx_dict: dict[str, Any],
    *,
    access_list: list[dict[str, Any]] | None = None,
) -> TxReceipt:
    latest_block = w3.eth.get_block("latest")
    base_fee = int(latest_block.get("baseFeePerGas", 0))
    max_fee = max(base_fee * 2 + 1_000_000_000, 2_000_000_000)
    excluded = ("gas", "gasPrice", "maxFeePerGas", "maxPriorityFeePerGas", "accessList")
    tx: dict[str, Any] = {
        "type": 2,
        "chainId": chain_id,
        "nonce": w3.eth.get_transaction_count(account.address),
        "maxFeePerGas": max_fee,
        "maxPriorityFeePerGas": 0,
        "gas": tx_dict.get("gas", 5_000_000),
        **{k: v for k, v in tx_dict.items() if k not in excluded},
    }
    if access_list:
        tx["accessList"] = access_list
    signed = account.sign_transaction(tx)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
    return w3.eth.wait_for_transaction_receipt(tx_hash, timeout=30)


def _deploy_executor(
    w3: Web3,
    owner: Any,
    abi: list[dict[str, Any]],
    bytecode: str,
    *,
    reth_address: str,
    guardian_address: str,
    treasury_address: str,
    revenue_sink_address: str,
) -> Any:
    factory = w3.eth.contract(abi=abi, bytecode=bytecode)
    tx_data = factory.constructor(
        Web3.to_checksum_address(reth_address),
        Web3.to_checksum_address(owner.address),
        Web3.to_checksum_address(guardian_address),
        Web3.to_checksum_address(treasury_address),
        Web3.to_checksum_address(revenue_sink_address),
    ).build_transaction(
        {
            "chainId": _ETHEREUM_CHAIN_ID,
            "nonce": w3.eth.get_transaction_count(owner.address),
            "gas": 5_000_000,
        }
    )
    receipt = _send_signed_tx(w3, owner, _ETHEREUM_CHAIN_ID, tx_data)
    if receipt["status"] != 1 or not receipt.get("contractAddress"):
        raise RuntimeError(f"OasisInventoryBurnExecutor deployment failed: {receipt['status']}")
    return w3.eth.contract(address=receipt["contractAddress"], abi=abi)


def _call_executor_fn(
    w3: Web3,
    account: Any,
    contract_fn: Any,
    *,
    gas: int = 2_000_000,
    access_list: list[dict[str, Any]] | None = None,
) -> TxReceipt:
    tx_data = contract_fn.build_transaction(
        {
            "chainId": _ETHEREUM_CHAIN_ID,
            "nonce": w3.eth.get_transaction_count(account.address),
            "gas": gas,
        }
    )
    receipt = _send_signed_tx(w3, account, _ETHEREUM_CHAIN_ID, tx_data, access_list=access_list)
    if receipt["status"] != 1:
        raise RuntimeError(f"executor transaction reverted: tx={receipt['transactionHash'].hex()}")
    return receipt


def _select_reth_donor(
    reth_contract: Any,
    *,
    explicit_donor: str | None,
    amount_wei: int,
) -> str:
    candidates = (explicit_donor,) if explicit_donor is not None else DEFAULT_RETH_DONOR_CANDIDATES
    checked: list[str] = []
    for candidate in candidates:
        donor_cs = Web3.to_checksum_address(normalize_address(candidate))
        bal = int(reth_contract.functions.balanceOf(donor_cs).call())
        checked.append(f"{donor_cs}={bal}")
        if bal >= amount_wei:
            return donor_cs
    raise RuntimeError(
        f"no rETH donor holds >= {amount_wei} wei on fork (checked: {', '.join(checked)})"
    )


def _fund_executor_reth_via_impersonation(
    w3: Web3,
    *,
    reth_contract: Any,
    donor_address: str | None,
    executor_address: str,
    amount_wei: int,
) -> str:
    donor_cs = _select_reth_donor(
        reth_contract,
        explicit_donor=donor_address,
        amount_wei=amount_wei,
    )
    executor_cs = Web3.to_checksum_address(executor_address)
    _rpc_request(w3, "anvil_setBalance", [donor_cs, hex(10 * 10**18)])
    _rpc_request(w3, "anvil_impersonateAccount", [donor_cs])
    try:
        latest_block = w3.eth.get_block("latest")
        base_fee = int(latest_block.get("baseFeePerGas", 0))
        tx = reth_contract.functions.transfer(executor_cs, amount_wei).build_transaction(
            {
                "from": donor_cs,
                "gas": 250_000,
                "maxFeePerGas": max(base_fee * 2 + 1_000_000_000, 2_000_000_000),
                "maxPriorityFeePerGas": 0,
            }
        )
        tx_hash = w3.eth.send_transaction(tx)
        receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=30)
        if receipt["status"] != 1:
            raise RuntimeError("impersonated rETH funding transfer reverted")
    finally:
        _rpc_request(w3, "anvil_stopImpersonatingAccount", [donor_cs])
    return donor_cs


def _build_optimal_access_list(
    w3: Web3,
    *,
    sender_cs: str,
    target_cs: str,
    contract_fn: Any,
    coinbase_cs: str,
) -> list[dict[str, Any]]:
    tx_preview = contract_fn.build_transaction(
        {
            "from": sender_cs,
            "chainId": _ETHEREUM_CHAIN_ID,
            "nonce": w3.eth.get_transaction_count(sender_cs),
            "gas": 2_000_000,
        }
    )
    res = _rpc_request(
        w3,
        "eth_createAccessList",
        [{"from": sender_cs, "to": target_cs, "data": tx_preview["data"]}],
    )
    raw_list = res.get("accessList") if isinstance(res, dict) else []
    if not isinstance(raw_list, list):
        return []
    return filter_optimal_access_list(
        raw_list,
        warm_addresses={sender_cs, target_cs, coinbase_cs},
    )


def _execute_and_measure_path(
    w3: Web3,
    *,
    path_name: str,
    executor: Any,
    reth_contract: Any,
    operator: Any,
    coinbase_cs: str,
    contract_fn: Any,
    reth_burn_wei: int,
    bribe_wei: int,
    competitor_gas: int,
    min_dust_sentinel_wei: int,
    use_access_list: bool = False,
) -> dict[str, Any]:
    access_list: list[dict[str, Any]] = []
    if use_access_list:
        access_list = _build_optimal_access_list(
            w3,
            sender_cs=Web3.to_checksum_address(operator.address),
            target_cs=Web3.to_checksum_address(executor.address),
            contract_fn=contract_fn,
            coinbase_cs=coinbase_cs,
        )

    exec_reth_before = int(reth_contract.functions.balanceOf(executor.address).call())
    exec_eth_before = int(w3.eth.get_balance(executor.address))
    op_eth_before = int(w3.eth.get_balance(operator.address))
    cb_eth_before = int(w3.eth.get_balance(coinbase_cs))
    nonce_before = int(executor.functions.lastNonce().call())

    receipt = _call_executor_fn(
        w3,
        operator,
        contract_fn,
        access_list=access_list or None,
    )
    tx_block = w3.eth.get_block(receipt["blockNumber"])
    tx_base_fee = int(tx_block.get("baseFeePerGas", 0))

    exec_reth_after = int(reth_contract.functions.balanceOf(executor.address).call())
    exec_eth_after = int(w3.eth.get_balance(executor.address))
    op_eth_after = int(w3.eth.get_balance(operator.address))
    cb_eth_after = int(w3.eth.get_balance(coinbase_cs))
    nonce_after = int(executor.functions.lastNonce().call())

    tokens_burned_evt = extract_tokens_burned_event(
        list(receipt["logs"]),
        expected_reth_address=reth_contract.address,
        expected_burner=executor.address,
    )
    tx_hash_raw = receipt["transactionHash"]
    tx_hash_hex = tx_hash_raw if isinstance(tx_hash_raw, str) else ("0x" + bytes(tx_hash_raw).hex())
    return compute_path_accounting(
        path_name=path_name,
        tx_hash=tx_hash_hex,
        gas_used=int(receipt["gasUsed"]),
        effective_gas_price_wei=int(receipt.get("effectiveGasPrice", 0)),
        block_base_fee_wei=tx_base_fee,
        competitor_gas=competitor_gas,
        expected_reth_burn_wei=reth_burn_wei,
        bribe_wei=bribe_wei,
        min_dust_sentinel_wei=min_dust_sentinel_wei,
        executor_reth_before_wei=exec_reth_before,
        executor_reth_after_wei=exec_reth_after,
        executor_eth_before_wei=exec_eth_before,
        executor_eth_after_wei=exec_eth_after,
        operator_eth_before_wei=op_eth_before,
        operator_eth_after_wei=op_eth_after,
        coinbase_eth_before_wei=cb_eth_before,
        coinbase_eth_after_wei=cb_eth_after,
        last_nonce_before=nonce_before,
        last_nonce_after=nonce_after,
        tokens_burned_event=tokens_burned_evt,
        access_list_entries=len(access_list),
        access_list_storage_keys=sum(len(e["storageKeys"]) for e in access_list),
    )


def run_fork_replay_on_w3(
    w3: Web3,
    *,
    anvil_backend: Literal["local", "docker"],
    fork_url: str,
    artifacts_dir: Path = _DEFAULT_ARTIFACTS_DIR,
    reth_address: str = ROCKET_TOKEN_RETH_ADDRESS,
    reth_donor: str | None = None,
    minipools: tuple[str, ...] = (_DEFAULT_MINIPOOLS,),
    reth_burn_wei: int = _DEFAULT_RETH_BURN_WEI,
    bribe_wei: int = _DEFAULT_BRIBE_WEI,
    competitor_gas: int = _DEFAULT_COMPETITOR_GAS,
    executor_reth_funding_wei: int = _DEFAULT_EXECUTOR_RETH_WEI,
    executor_eth_funding_wei: int = _DEFAULT_EXECUTOR_ETH_WEI,
    use_access_list_on_exact: bool = True,
) -> dict[str, Any]:
    """Run head-to-head Path A vs Path B replay against an already-running Cancun Anvil fork."""
    _require_int(reth_burn_wei, "reth_burn_wei", min_value=1)
    _require_int(bribe_wei, "bribe_wei", min_value=0)
    _require_int(competitor_gas, "competitor_gas", min_value=1)
    _require_int(executor_reth_funding_wei, "executor_reth_funding_wei", min_value=2)
    _require_int(executor_eth_funding_wei, "executor_eth_funding_wei", min_value=0)
    if executor_reth_funding_wei <= reth_burn_wei:
        raise ValueError("executor_reth_funding_wei must strictly exceed reth_burn_wei (sentinel)")

    chain_id = int(w3.eth.chain_id)
    if chain_id != _ETHEREUM_CHAIN_ID:
        raise RuntimeError(f"expected Ethereum mainnet chain_id=1 on fork, got {chain_id}")

    fork_block = w3.eth.get_block("latest")
    fork_block_number = int(fork_block["number"])
    fork_block_hash_raw = fork_block["hash"]
    fork_block_hash = (
        fork_block_hash_raw
        if isinstance(fork_block_hash_raw, str)
        else ("0x" + bytes(fork_block_hash_raw).hex())
    )
    fork_block_timestamp = int(fork_block["timestamp"])
    fork_base_fee_wei = int(fork_block.get("baseFeePerGas", 0))

    reth_cs = Web3.to_checksum_address(normalize_address(reth_address))
    reth_code = bytes(w3.eth.get_code(reth_cs))
    if not reth_code:
        raise RuntimeError(f"rETH target {reth_cs} has empty runtime bytecode on fork")
    reth_code_sha256 = sha256_hex(reth_code)

    resolved_artifacts = (
        artifacts_dir if artifacts_dir.is_absolute() else _REPO_ROOT / artifacts_dir
    )
    exec_abi, exec_bin = load_executor_artifact(resolved_artifacts)

    owner = Account.create()
    operator = Account.create()
    guardian = Account.create()
    treasury = Account.create()
    revenue_sink = Account.create()
    coinbase_acct = Account.create()
    distinct = len(
        {
            normalize_address(a.address)
            for a in (owner, operator, guardian, treasury, revenue_sink, coinbase_acct)
        }
    )
    if distinct != 6:
        raise RuntimeError("ephemeral fork replay accounts must be strictly distinct")

    _rpc_request(w3, "anvil_setBalance", [owner.address, hex(100 * 10**18)])
    _rpc_request(w3, "anvil_setBalance", [operator.address, hex(100 * 10**18)])
    # Pin a funded builder coinbase so coinbase.call{value: bribeWei} matches warm mainnet state.
    coinbase_cs = Web3.to_checksum_address(coinbase_acct.address)
    _rpc_request(w3, "anvil_setCoinbase", [coinbase_cs])
    _rpc_request(w3, "anvil_setBalance", [coinbase_cs, hex(10 * 10**18)])

    executor = _deploy_executor(
        w3,
        owner,
        exec_abi,
        exec_bin,
        reth_address=reth_cs,
        guardian_address=guardian.address,
        treasury_address=treasury.address,
        revenue_sink_address=revenue_sink.address,
    )
    _call_executor_fn(w3, owner, executor.functions.setOperator(operator.address, True))
    checksum_minipools = [Web3.to_checksum_address(mp) for mp in minipools]
    for mp in checksum_minipools:
        _call_executor_fn(w3, owner, executor.functions.setApprovedMinipool(mp, True))

    default_max_bribe = int(executor.functions.maxBribeWei().call())
    if bribe_wei > default_max_bribe:
        _call_executor_fn(w3, owner, executor.functions.setMaxBribeWei(bribe_wei))

    reth_contract = w3.eth.contract(address=reth_cs, abi=_RETH_MINIMAL_ABI)
    chosen_donor = _fund_executor_reth_via_impersonation(
        w3,
        reth_contract=reth_contract,
        donor_address=reth_donor,
        executor_address=executor.address,
        amount_wei=executor_reth_funding_wei,
    )
    _rpc_request(w3, "anvil_setBalance", [executor.address, hex(executor_eth_funding_wei)])

    min_dust_sentinel_wei = int(executor.functions.minDustSentinelWei().call())
    expected_eth_out_wei = int(reth_contract.functions.getEthValue(reth_burn_wei).call())
    if expected_eth_out_wei < bribe_wei:
        raise RuntimeError(
            f"expected ETH out ({expected_eth_out_wei} wei) is less than bribe ({bribe_wei} wei)"
        )
    min_net_eth_after_bribe_wei = expected_eth_out_wei - bribe_wei

    snapshot_id = _rpc_request(w3, "evm_snapshot", [])
    latest_ts = int(w3.eth.get_block("latest")["timestamp"])
    deadline = latest_ts + 600

    guarded_params = (
        1,
        deadline,
        reth_burn_wei,
        reth_burn_wei,
        expected_eth_out_wei,
        bribe_wei,
        min_net_eth_after_bribe_wei,
        checksum_minipools,
    )
    path_a = _execute_and_measure_path(
        w3,
        path_name="executeInventoryBurn",
        executor=executor,
        reth_contract=reth_contract,
        operator=operator,
        coinbase_cs=coinbase_cs,
        contract_fn=executor.functions.executeInventoryBurn(guarded_params),
        reth_burn_wei=reth_burn_wei,
        bribe_wei=bribe_wei,
        competitor_gas=competitor_gas,
        min_dust_sentinel_wei=min_dust_sentinel_wei,
    )

    reverted = _rpc_request(w3, "evm_revert", [snapshot_id])
    if reverted is not True:
        raise RuntimeError(f"evm_revert({snapshot_id}) failed: {reverted!r}")

    exact_params = (
        deadline,
        reth_burn_wei,
        expected_eth_out_wei,
        bribe_wei,
        min_net_eth_after_bribe_wei,
        checksum_minipools,
    )
    path_b = _execute_and_measure_path(
        w3,
        path_name="executeInventoryBurnExact",
        executor=executor,
        reth_contract=reth_contract,
        operator=operator,
        coinbase_cs=coinbase_cs,
        contract_fn=executor.functions.executeInventoryBurnExact(exact_params),
        reth_burn_wei=reth_burn_wei,
        bribe_wei=bribe_wei,
        competitor_gas=competitor_gas,
        min_dust_sentinel_wei=min_dust_sentinel_wei,
        use_access_list=use_access_list_on_exact,
    )

    return assemble_replay_report(
        anvil_backend=anvil_backend,
        fork_url=fork_url,
        fork_block_number=fork_block_number,
        fork_block_hash=fork_block_hash,
        fork_block_timestamp=fork_block_timestamp,
        fork_base_fee_wei=fork_base_fee_wei,
        reth_address=reth_cs,
        reth_code_sha256=reth_code_sha256,
        reth_donor=chosen_donor,
        executor_address=executor.address,
        minipools=minipools,
        reth_burn_wei=reth_burn_wei,
        bribe_wei=bribe_wei,
        competitor_gas=competitor_gas,
        executor_reth_funding_wei=executor_reth_funding_wei,
        executor_eth_funding_wei=executor_eth_funding_wei,
        path_a=path_a,
        path_b=path_b,
    )


def run_fork_replay(
    *,
    out_path: Path,
    anvil_backend: str = "local",
    docker_image: str = _DEFAULT_DOCKER_IMAGE,
    fork_url: str = _DEFAULT_FORK_URL,
    fork_block: int = _DEFAULT_FORK_BLOCK,
    minipools: tuple[str, ...] = (_DEFAULT_MINIPOOLS,),
    reth_burn_wei: int = _DEFAULT_RETH_BURN_WEI,
    bribe_wei: int = _DEFAULT_BRIBE_WEI,
    competitor_gas: int = _DEFAULT_COMPETITOR_GAS,
    artifacts_dir: Path = _DEFAULT_ARTIFACTS_DIR,
    reth_donor: str | None = None,
    executor_reth_funding_wei: int = _DEFAULT_EXECUTOR_RETH_WEI,
    executor_eth_funding_wei: int = _DEFAULT_EXECUTOR_ETH_WEI,
    startup_timeout_s: int = _DEFAULT_STARTUP_TIMEOUT_S,
    use_access_list_on_exact: bool = True,
) -> dict[str, Any]:
    """Launch loopback Cancun Anvil fork, run head-to-head replay, and write JSON report."""
    backend = resolve_anvil_backend(anvil_backend)
    safe_fork_url = validate_fork_url(fork_url)
    _require_int(fork_block, "fork_block", min_value=1)
    _require_int(startup_timeout_s, "startup_timeout_s", min_value=1)

    port = _find_free_port()
    rpc_url = f"http://127.0.0.1:{port}"
    cmd, container_name = build_anvil_command(
        backend=backend,
        port=port,
        fork_url=safe_fork_url,
        fork_block=fork_block,
        docker_image=docker_image,
    )
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 15}))
        deadline = time.monotonic() + startup_timeout_s
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                stderr = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
                raise RuntimeError(f"anvil exited early ({proc.returncode}): {stderr.strip()}")
            if w3.is_connected():
                break
            time.sleep(0.1)
        if not w3.is_connected():
            raise RuntimeError(f"timed out waiting {startup_timeout_s}s for Anvil fork RPC")

        report = run_fork_replay_on_w3(
            w3,
            anvil_backend=backend,
            fork_url=safe_fork_url,
            artifacts_dir=artifacts_dir,
            reth_donor=reth_donor,
            minipools=minipools,
            reth_burn_wei=reth_burn_wei,
            bribe_wei=bribe_wei,
            competitor_gas=competitor_gas,
            executor_reth_funding_wei=executor_reth_funding_wei,
            executor_eth_funding_wei=executor_eth_funding_wei,
            use_access_list_on_exact=use_access_list_on_exact,
        )
    finally:
        _stop_anvil(proc, container_name)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(canonical_json(report))
    return report


def build_arg_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for the mainnet-fork rETH burn replay harness."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--anvil-backend",
        choices=("local", "docker"),
        default="local",
    )
    parser.add_argument("--docker-image", type=str, default=_DEFAULT_DOCKER_IMAGE)
    parser.add_argument("--fork-url", type=str, default=_DEFAULT_FORK_URL)
    parser.add_argument("--fork-block", type=int, default=_DEFAULT_FORK_BLOCK)
    parser.add_argument("--minipools", type=str, default=_DEFAULT_MINIPOOLS)
    parser.add_argument("--reth-burn-wei", type=int, default=_DEFAULT_RETH_BURN_WEI)
    parser.add_argument("--bribe-wei", type=int, default=_DEFAULT_BRIBE_WEI)
    parser.add_argument("--competitor-gas", type=int, default=_DEFAULT_COMPETITOR_GAS)
    parser.add_argument("--artifacts-dir", type=Path, default=_DEFAULT_ARTIFACTS_DIR)
    parser.add_argument("--reth-donor", type=str, default=None)
    parser.add_argument("--executor-reth-wei", type=int, default=_DEFAULT_EXECUTOR_RETH_WEI)
    parser.add_argument("--executor-eth-wei", type=int, default=_DEFAULT_EXECUTOR_ETH_WEI)
    parser.add_argument("--startup-timeout-s", type=int, default=_DEFAULT_STARTUP_TIMEOUT_S)
    parser.add_argument("--no-access-list", action="store_true", default=False)
    parser.add_argument("--out", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    minipools = parse_minipools_arg(args.minipools)
    out_path = args.out if args.out.is_absolute() else _REPO_ROOT / args.out
    report = run_fork_replay(
        out_path=out_path,
        anvil_backend=args.anvil_backend,
        docker_image=args.docker_image,
        fork_url=args.fork_url,
        fork_block=args.fork_block,
        minipools=minipools,
        reth_burn_wei=args.reth_burn_wei,
        bribe_wei=args.bribe_wei,
        competitor_gas=args.competitor_gas,
        artifacts_dir=args.artifacts_dir,
        reth_donor=args.reth_donor,
        executor_reth_funding_wei=args.executor_reth_wei,
        executor_eth_funding_wei=args.executor_eth_wei,
        startup_timeout_s=args.startup_timeout_s,
        use_access_list_on_exact=not args.no_access_list,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
