#!/usr/bin/env python3
"""Cancun Anvil Ethereum Mainnet-Fork PBS bundle simulation drill for OasisInventoryBurnExecutor.

Rehearses end-to-end PBS bundle construction, fee-cap bid-explosion gating, zero-revert
reconciliation, and exact ``block.coinbase`` balance-diff accounting against REAL Rocket Pool
mainnet bytecode on a pinned loopback Cancun Anvil fork (`evm_snapshot` / `evm_revert`):

1. **Admitted PBS Bundle (`executeInventoryBurnExact` + optimal EIP-2930 AL + zero priority fee):**
   constructs a ``PbsBundleEnvelope``, validates it against ``PbsBundlePolicy``, produces BOTH
   canonical ``eth_callBundle`` and ``mev_simBundle`` payloads (SHA-256 hashed with all raw signed
   tx bytes redacted from the report), executes on the local fork, and verifies 0-wei
   ``block.coinbase`` residual and ``admitted: true``.
2. **Negative Control A - 10x Bid Explosion Guard:** constructs an envelope with
   ``max_fee_per_gas = 10 * next_base_fee`` and verifies pre-simulation rejection with
   ``fee_cap_exceeds_multiplier`` (zero transactions submitted to the fork).
3. **Negative Control B - Zero-Revert / Under-Margined Bundle Gate:** submits an
   ``executeInventoryBurnExact`` bundle with an impossible ``minEthOut`` floor onto the same
   restored snapshot, observes on-chain revert (`status == 0`) with ``0 wei`` paid to
   ``block.coinbase``, and verifies ``reconcile_bundle_simulation`` rejects with ``tx_reverted``.

Uses ONLY ephemeral runtime-generated local keys (`Account.create()`), never reads `.env`,
binds Anvil strictly to `127.0.0.1`, never submits bundles externally, never writes raw signed
transaction hex to logs or JSON reports, and outputs ``schema: "oasis.pbs-bundle-fork-drill.v1"``
with ``report_sha256``, ``execution_eligible: false``, and ``release_permitted: false``.
"""

import argparse
import json
import shutil
import socket
import subprocess
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from eth_abi.abi import decode
from eth_account import Account
from eth_hash.auto import keccak
from web3 import Web3
from web3.types import RPCEndpoint, TxReceipt

from oasis_agent.fastpath.pbs_bundle import (
    DEFAULT_PBS_BUILDER_CATALOG,
    ETHEREUM_MAINNET_CHAIN_ID,
    BuilderProbeMethod,
    BuilderProbeResult,
    BundleSimulationResult,
    PbsBundleEnvelope,
    PbsBundlePolicy,
    build_eth_call_bundle_payload,
    build_mev_sim_bundle_payload,
    probe_builder_endpoints,
    reconcile_bundle_simulation,
    summarize_simulation_payload_redacted,
    validate_pbs_bundle_envelope,
)
from oasis_agent.models.common import canonical_json, normalize_address, sha256_hex

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCHEMA = "oasis.pbs-bundle-fork-drill.v1"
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
_DEFAULT_EXECUTOR_RETH_WEI = 1_077_280_000_000_000_000
_DEFAULT_EXECUTOR_ETH_WEI = 652_420_000_000_000_000
_DEFAULT_STARTUP_TIMEOUT_S = 45
_DEFAULT_BUNDLE_GAS_LIMIT = 1_000_000
_ADMITTED_FEE_MULTIPLIER_BPS = 11_250  # 1.125x next baseFee (within 1.25x policy cap)
_BID_EXPLOSION_MULTIPLIER = 10  # 10x next baseFee (reproduces accidental fee-bug spike)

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
    if type(value) is not int or value < min_value:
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
            str(ETHEREUM_MAINNET_CHAIN_ID),
            "--fork-url",
            safe_url,
            "--fork-block-number",
            str(fork_block),
            "--silent",
        ]
        return cmd, None
    name = container_name or f"oasis-pbs-drill-{uuid.uuid4().hex[:12]}"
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
        str(ETHEREUM_MAINNET_CHAIN_ID),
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
            "run `cd contracts && forge build` before running drill"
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
    """Strip already-warm EIP-2930 addresses unless their storageKeys break even (> 24 keys)."""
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


def predict_next_base_fee_wei(
    parent_base_fee_wei: int,
    parent_gas_used: int,
    parent_gas_limit: int,
) -> int:
    """Compute exact EIP-1559 next-block baseFeePerGas in integer wei."""
    _require_int(parent_base_fee_wei, "parent_base_fee_wei", min_value=0)
    _require_int(parent_gas_used, "parent_gas_used", min_value=0)
    _require_int(parent_gas_limit, "parent_gas_limit", min_value=2)
    gas_target = parent_gas_limit // 2
    if parent_gas_used == gas_target:
        return parent_base_fee_wei
    if parent_gas_used > gas_target:
        gas_delta = parent_gas_used - gas_target
        fee_delta = max((parent_base_fee_wei * gas_delta) // gas_target // 8, 1)
        return parent_base_fee_wei + fee_delta
    gas_delta = gas_target - parent_gas_used
    fee_delta = (parent_base_fee_wei * gas_delta) // gas_target // 8
    return max(parent_base_fee_wei - fee_delta, 1 if parent_base_fee_wei > 0 else 0)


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


def _assert_no_raw_tx_leak(report_bytes: bytes, raw_txs: tuple[str, ...]) -> None:
    lower_bytes = report_bytes.lower()
    for tx_hex in raw_txs:
        tx_norm = tx_hex.lower().encode("ascii")
        if tx_norm in lower_bytes or tx_norm[2:] in lower_bytes:
            raise RuntimeError("redaction invariant violated: raw signed tx hex found in report")


def _assert_no_floats(value: Any, path: str = "$") -> None:
    if isinstance(value, float):
        raise RuntimeError(f"pure-integer invariant violated: float at {path}")
    if isinstance(value, dict):
        for key, item in value.items():
            _assert_no_floats(item, f"{path}.{key}")
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{idx}]")


def assemble_drill_report(
    *,
    anvil_backend: Literal["local", "docker"],
    fork_url: str,
    fork_block_number: int,
    fork_block_hash: str,
    fork_block_timestamp: int,
    fork_base_fee_wei: int,
    state_block_number: int,
    target_block: int,
    next_base_fee_wei: int,
    reth_address: str,
    reth_code_sha256: str,
    reth_donor: str,
    executor_address: str,
    minipools: tuple[str, ...],
    reth_burn_wei: int,
    bribe_wei: int,
    policy: PbsBundlePolicy,
    admitted_scenario: dict[str, Any],
    negative_control_a: dict[str, Any],
    negative_control_b: dict[str, Any],
    builder_probes: tuple[BuilderProbeResult, ...] | None = None,
    redacted_raw_txs: tuple[str, ...] = (),
    retrieved_at: str | None = None,
) -> dict[str, Any]:
    """Assemble deterministic `oasis.pbs-bundle-fork-drill.v1` report with SHA-256 hash."""
    admitted_passed = bool(
        admitted_scenario["pre_sim_validation"]["admitted"] is True
        and admitted_scenario["simulation_verdict"]["admitted"] is True
        and admitted_scenario["execution"]["status"] == 1
        and admitted_scenario["execution"]["coinbase_residual_wei"] == "0"
        and admitted_scenario["execution"]["zero_wei_coinbase_residual"] is True
        and admitted_scenario["execution"]["sentinel_preserved"] is True
    )
    neg_a_blocked = bool(
        negative_control_a["validation"]["admitted"] is False
        and "fee_cap_exceeds_multiplier" in negative_control_a["validation"]["rejection_reasons"]
        and negative_control_a["executed_on_fork"] is False
        and negative_control_a["blocked_before_simulation"] is True
    )
    neg_b_rejected = bool(
        negative_control_b["execution"]["status"] == 0
        and negative_control_b["execution"]["coinbase_diff_wei"] == "0"
        and negative_control_b["simulation_verdict"]["admitted"] is False
        and "tx_reverted" in negative_control_b["simulation_verdict"]["rejection_reasons"]
        and negative_control_b["execution"]["executor_reth_unchanged"] is True
        and negative_control_b["execution"]["executor_eth_unchanged"] is True
    )
    all_passed = admitted_passed and neg_a_blocked and neg_b_rejected

    report: dict[str, Any] = {
        "schema": _SCHEMA,
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "retrieved_at": retrieved_at or datetime.now(UTC).isoformat(),
        "chain_id": ETHEREUM_MAINNET_CHAIN_ID,
        "hardfork": "cancun",
        "anvil_backend": anvil_backend,
        "fork_provenance": {
            "fork_url": fork_url,
            "fork_block_number": fork_block_number,
            "fork_block_hash": fork_block_hash.lower(),
            "fork_block_timestamp": fork_block_timestamp,
            "fork_base_fee_wei": str(fork_base_fee_wei),
            "state_block_number": state_block_number,
            "target_block": target_block,
            "next_base_fee_wei": str(next_base_fee_wei),
            "reth_address": normalize_address(reth_address),
            "reth_code_sha256": reth_code_sha256,
            "reth_donor": normalize_address(reth_donor),
            "executor_address": normalize_address(executor_address),
        },
        "drill_inputs": {
            "minipools": list(minipools),
            "minipool_count": len(minipools),
            "reth_burn_wei": str(reth_burn_wei),
            "bribe_wei": str(bribe_wei),
        },
        "policy": {
            "max_bribe_wei": str(policy.max_bribe_wei),
            "max_bribe_share_of_gross_bps": policy.max_bribe_share_of_gross_bps,
            "max_priority_fee_wei": str(policy.max_priority_fee_wei),
            "max_base_fee_multiplier_bps": policy.max_base_fee_multiplier_bps,
            "max_slot_window_s": policy.max_slot_window_s,
            "allow_reverting_txs": policy.allow_reverting_txs,
        },
        "builder_catalog": [asdict(ep) for ep in DEFAULT_PBS_BUILDER_CATALOG],
        "builder_probes": None if builder_probes is None else [asdict(p) for p in builder_probes],
        "scenarios": {
            "admitted_pbs_bundle": admitted_scenario,
            "negative_control_a_bid_explosion": negative_control_a,
            "negative_control_b_zero_revert": negative_control_b,
        },
        "summary": {
            "admitted_scenario_passed": admitted_passed,
            "negative_control_a_blocked": neg_a_blocked,
            "negative_control_b_rejected": neg_b_rejected,
            "zero_wei_coinbase_residual": admitted_scenario["execution"]["coinbase_residual_wei"]
            == "0",
            "zero_wei_revert_coinbase_paid": negative_control_b["execution"]["coinbase_diff_wei"]
            == "0",
            "raw_signed_tx_redacted": True,
            "all_invariants_passed": all_passed,
        },
    }
    _assert_no_floats(report)
    canonical_body = canonical_json(report)
    _assert_no_raw_tx_leak(canonical_body, redacted_raw_txs)
    report["report_sha256"] = sha256_hex(canonical_body)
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
    resp = w3.provider.make_request(RPCEndpoint(method), params)
    if isinstance(resp, dict) and resp.get("error") is not None:
        raise RuntimeError(f"Anvil JSON-RPC {method} failed: {resp['error']!r}")
    if not isinstance(resp, dict) or "result" not in resp:
        raise RuntimeError(f"malformed Anvil JSON-RPC response for {method}: {resp!r}")
    return resp["result"]


def _sign_eip1559_tx(
    account: Any,
    *,
    chain_id: int,
    nonce: int,
    to_address: str | None,
    data: str,
    gas_limit: int,
    max_fee_per_gas_wei: int,
    max_priority_fee_per_gas_wei: int,
    access_list: list[dict[str, Any]] | None = None,
) -> tuple[bytes, str]:
    tx: dict[str, Any] = {
        "type": 2,
        "chainId": chain_id,
        "nonce": nonce,
        "data": data,
        "gas": gas_limit,
        "maxFeePerGas": max_fee_per_gas_wei,
        "maxPriorityFeePerGas": max_priority_fee_per_gas_wei,
    }
    if to_address is not None:
        tx["to"] = to_address
    if access_list:
        tx["accessList"] = access_list
    signed = account.sign_transaction(tx)
    raw_bytes = bytes(signed.raw_transaction)
    return raw_bytes, "0x" + raw_bytes.hex()


def _send_setup_tx(w3: Web3, account: Any, tx_dict: dict[str, Any]) -> TxReceipt:
    latest_block = w3.eth.get_block("latest")
    base_fee = int(latest_block.get("baseFeePerGas", 0))
    max_fee = max(base_fee * 2 + 1_000_000_000, 2_000_000_000)
    raw_bytes, _ = _sign_eip1559_tx(
        account,
        chain_id=ETHEREUM_MAINNET_CHAIN_ID,
        nonce=w3.eth.get_transaction_count(account.address),
        to_address=tx_dict.get("to"),
        data=tx_dict["data"],
        gas_limit=int(tx_dict.get("gas", 5_000_000)),
        max_fee_per_gas_wei=max_fee,
        max_priority_fee_per_gas_wei=0,
    )
    tx_hash = w3.eth.send_raw_transaction(raw_bytes)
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
            "chainId": ETHEREUM_MAINNET_CHAIN_ID,
            "nonce": w3.eth.get_transaction_count(owner.address),
            "gas": 5_000_000,
        }
    )
    receipt = _send_setup_tx(w3, owner, tx_data)
    if receipt["status"] != 1 or not receipt.get("contractAddress"):
        raise RuntimeError(f"OasisInventoryBurnExecutor deployment failed: {receipt['status']}")
    return w3.eth.contract(address=receipt["contractAddress"], abi=abi)


def _call_setup_fn(w3: Web3, account: Any, contract_fn: Any, *, gas: int = 2_000_000) -> TxReceipt:
    tx_data = contract_fn.build_transaction(
        {
            "chainId": ETHEREUM_MAINNET_CHAIN_ID,
            "nonce": w3.eth.get_transaction_count(account.address),
            "gas": gas,
        }
    )
    receipt = _send_setup_tx(w3, account, tx_data)
    if receipt["status"] != 1:
        raise RuntimeError(f"setup transaction reverted: tx={receipt['transactionHash'].hex()}")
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
    calldata: str,
    coinbase_cs: str,
) -> list[dict[str, Any]]:
    res = _rpc_request(
        w3,
        "eth_createAccessList",
        [{"from": sender_cs, "to": target_cs, "data": calldata}],
    )
    raw_list = res.get("accessList") if isinstance(res, dict) else []
    if not isinstance(raw_list, list):
        return []
    return filter_optimal_access_list(
        raw_list,
        warm_addresses={sender_cs, target_cs, coinbase_cs},
    )


def _encode_calldata(contract_fn: Any) -> str:
    encoded = contract_fn._encode_transaction_data()
    if isinstance(encoded, bytes):
        return "0x" + encoded.hex()
    return str(encoded)


def _receipt_tx_hash_hex(receipt: TxReceipt) -> str:
    raw = receipt["transactionHash"]
    return raw.lower() if isinstance(raw, str) else ("0x" + bytes(raw).hex())


def run_pbs_bundle_drill_on_w3(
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
    executor_reth_funding_wei: int = _DEFAULT_EXECUTOR_RETH_WEI,
    executor_eth_funding_wei: int = _DEFAULT_EXECUTOR_ETH_WEI,
    policy: PbsBundlePolicy | None = None,
    use_access_list: bool = True,
    builder_probes: tuple[BuilderProbeResult, ...] | None = None,
) -> dict[str, Any]:
    """Rehearse all 3 PBS bundle scenarios against an already-running Cancun Anvil fork."""
    _require_int(reth_burn_wei, "reth_burn_wei", min_value=1)
    _require_int(bribe_wei, "bribe_wei", min_value=0)
    _require_int(executor_reth_funding_wei, "executor_reth_funding_wei", min_value=2)
    _require_int(executor_eth_funding_wei, "executor_eth_funding_wei", min_value=0)
    if executor_reth_funding_wei <= reth_burn_wei:
        raise ValueError("executor_reth_funding_wei must strictly exceed reth_burn_wei (sentinel)")
    active_policy = policy or PbsBundlePolicy()

    chain_id = int(w3.eth.chain_id)
    if chain_id != ETHEREUM_MAINNET_CHAIN_ID:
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
    if (
        len(
            {
                normalize_address(a.address)
                for a in (owner, operator, guardian, treasury, revenue_sink, coinbase_acct)
            }
        )
        != 6
    ):
        raise RuntimeError("ephemeral drill accounts must be strictly distinct")

    _rpc_request(w3, "anvil_setBalance", [owner.address, hex(100 * 10**18)])
    _rpc_request(w3, "anvil_setBalance", [operator.address, hex(100 * 10**18)])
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
    _call_setup_fn(w3, owner, executor.functions.setOperator(operator.address, True))
    checksum_minipools = [Web3.to_checksum_address(mp) for mp in minipools]
    for mp in checksum_minipools:
        _call_setup_fn(w3, owner, executor.functions.setApprovedMinipool(mp, True))

    default_max_bribe = int(executor.functions.maxBribeWei().call())
    if bribe_wei > default_max_bribe:
        _call_setup_fn(w3, owner, executor.functions.setMaxBribeWei(bribe_wei))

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
    if expected_eth_out_wei <= bribe_wei:
        raise RuntimeError(
            f"expected ETH out ({expected_eth_out_wei} wei) must exceed bribe ({bribe_wei} wei)"
        )
    min_net_eth_after_bribe_wei = expected_eth_out_wei - bribe_wei

    # Capture canonical parent snapshot shared by all 3 drill scenarios.
    snapshot_1 = _rpc_request(w3, "evm_snapshot", [])
    state_block = w3.eth.get_block("latest")
    state_block_number = int(state_block["number"])
    target_block = state_block_number + 1
    state_timestamp = int(state_block["timestamp"])
    next_base_fee_wei = predict_next_base_fee_wei(
        int(state_block.get("baseFeePerGas", 0)),
        int(state_block["gasUsed"]),
        int(state_block["gasLimit"]),
    )
    if next_base_fee_wei <= 0:
        raise RuntimeError("fork next_base_fee_wei must be positive under EIP-1559")

    admitted_max_fee_wei = max(
        next_base_fee_wei,
        (next_base_fee_wei * _ADMITTED_FEE_MULTIPLIER_BPS) // 10_000,
    )
    builder_targets = tuple(ep.name for ep in DEFAULT_PBS_BUILDER_CATALOG)
    operator_nonce = w3.eth.get_transaction_count(operator.address)
    operator_cs = Web3.to_checksum_address(operator.address)
    executor_cs = Web3.to_checksum_address(executor.address)
    deadline = state_timestamp + 600
    all_raw_txs: list[str] = []

    # ------------------------------------------------------------------
    # Scenario 1: Admitted PBS Bundle (executeInventoryBurnExact + AL)
    # ------------------------------------------------------------------
    exact_params = (
        deadline,
        reth_burn_wei,
        expected_eth_out_wei,
        bribe_wei,
        min_net_eth_after_bribe_wei,
        checksum_minipools,
    )
    exact_calldata = _encode_calldata(executor.functions.executeInventoryBurnExact(exact_params))
    access_list: list[dict[str, Any]] = []
    if use_access_list:
        access_list = _build_optimal_access_list(
            w3,
            sender_cs=operator_cs,
            target_cs=executor_cs,
            calldata=exact_calldata,
            coinbase_cs=coinbase_cs,
        )

    admitted_raw_bytes, admitted_raw_hex = _sign_eip1559_tx(
        operator,
        chain_id=ETHEREUM_MAINNET_CHAIN_ID,
        nonce=operator_nonce,
        to_address=executor_cs,
        data=exact_calldata,
        gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
        max_fee_per_gas_wei=admitted_max_fee_wei,
        max_priority_fee_per_gas_wei=0,
        access_list=access_list or None,
    )
    all_raw_txs.append(admitted_raw_hex)

    admitted_envelope = PbsBundleEnvelope(
        chain_id=ETHEREUM_MAINNET_CHAIN_ID,
        target_block=target_block,
        state_block_number=state_block_number,
        min_timestamp=state_timestamp,
        max_timestamp=state_timestamp + active_policy.max_slot_window_s,
        raw_txs=(admitted_raw_hex,),
        reverting_tx_hashes=(),
        expected_bribe_wei=bribe_wei,
        expected_gross_wei=expected_eth_out_wei,
        max_fee_per_gas_wei=admitted_max_fee_wei,
        max_priority_fee_per_gas_wei=0,
        gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
        builder_targets=builder_targets,
        shadow_only=True,
        execution_eligible=False,
        release_permitted=False,
    )
    admitted_validation = validate_pbs_bundle_envelope(
        admitted_envelope, next_base_fee_wei, active_policy
    )
    if not admitted_validation.admitted:
        raise RuntimeError(
            f"admitted scenario unexpectedly rejected pre-sim: "
            f"{admitted_validation.rejection_reasons}"
        )

    call_bundle_summary = summarize_simulation_payload_redacted(
        build_eth_call_bundle_payload(admitted_envelope, request_id=1)
    )
    sim_bundle_summary = summarize_simulation_payload_redacted(
        build_mev_sim_bundle_payload(admitted_envelope, request_id=2)
    )

    exec_reth_before = int(reth_contract.functions.balanceOf(executor_cs).call())
    exec_eth_before = int(w3.eth.get_balance(executor_cs))
    op_eth_before = int(w3.eth.get_balance(operator_cs))
    cb_eth_before = int(w3.eth.get_balance(coinbase_cs))

    admitted_tx_hash = w3.eth.send_raw_transaction(admitted_raw_bytes)
    admitted_receipt = w3.eth.wait_for_transaction_receipt(admitted_tx_hash, timeout=30)
    admitted_block = w3.eth.get_block(admitted_receipt["blockNumber"])

    exec_reth_after = int(reth_contract.functions.balanceOf(executor_cs).call())
    exec_eth_after = int(w3.eth.get_balance(executor_cs))
    op_eth_after = int(w3.eth.get_balance(operator_cs))
    cb_eth_after = int(w3.eth.get_balance(coinbase_cs))

    admitted_status = int(admitted_receipt["status"])
    admitted_gas_used = int(admitted_receipt["gasUsed"])
    admitted_eff_gas_price = int(admitted_receipt.get("effectiveGasPrice", 0))
    admitted_block_base_fee = int(admitted_block.get("baseFeePerGas", 0))
    admitted_tx_gas_fee = admitted_gas_used * admitted_eff_gas_price
    admitted_coinbase_diff = cb_eth_after - cb_eth_before
    admitted_reth_burned = exec_reth_before - exec_reth_after
    admitted_bribe_paid = bribe_wei if admitted_status == 1 else 0
    admitted_eth_received = (
        (exec_eth_after - exec_eth_before) + admitted_bribe_paid if admitted_status == 1 else 0
    )
    admitted_op_residual = (op_eth_before - op_eth_after) - admitted_tx_gas_fee

    burned_event = extract_tokens_burned_event(
        list(admitted_receipt["logs"]),
        expected_reth_address=reth_cs,
        expected_burner=executor_cs,
    )
    log_eth_residual = (
        admitted_eth_received - burned_event["eth_amount_wei"] if burned_event is not None else 0
    )
    sentinel_preserved = (
        exec_reth_after >= min_dust_sentinel_wei and admitted_reth_burned == reth_burn_wei
    )

    admitted_sim_result = BundleSimulationResult(
        status=admitted_status,
        reverting=admitted_status != 1,
        coinbase_diff_wei=admitted_coinbase_diff,
        gas_used=admitted_gas_used,
        eth_received_wei=admitted_eth_received,
        bribe_wei=admitted_bribe_paid,
        tx_gas_fee_wei=admitted_tx_gas_fee,
        tx_hash=_receipt_tx_hash_hex(admitted_receipt),
    )
    admitted_sim_verdict = reconcile_bundle_simulation(admitted_envelope, admitted_sim_result)

    admitted_scenario: dict[str, Any] = {
        "scenario": "admitted_pbs_bundle",
        "path": "executeInventoryBurnExact",
        "pre_sim_validation": {
            "admitted": admitted_validation.admitted,
            "rejection_reasons": list(admitted_validation.rejection_reasons),
            "max_allowed_fee_per_gas_wei": str(admitted_validation.max_allowed_fee_per_gas_wei),
            "max_allowed_bribe_wei": str(admitted_validation.max_allowed_bribe_wei),
        },
        "simulation_payloads": {
            "eth_callBundle": call_bundle_summary,
            "mev_simBundle": sim_bundle_summary,
        },
        "execution": {
            "tx_hash": _receipt_tx_hash_hex(admitted_receipt),
            "block_number": int(admitted_receipt["blockNumber"]),
            "status": int(admitted_receipt["status"]),
            "gas_used": admitted_gas_used,
            "max_fee_per_gas_wei": str(admitted_max_fee_wei),
            "max_priority_fee_per_gas_wei": "0",
            "effective_gas_price_wei": str(admitted_eff_gas_price),
            "block_base_fee_wei": str(admitted_block_base_fee),
            "tx_gas_fee_wei": str(admitted_tx_gas_fee),
            "reth_burned_wei": str(admitted_reth_burned),
            "eth_received_wei": str(admitted_eth_received),
            "bribe_paid_wei": str(bribe_wei),
            "coinbase_diff_wei": str(admitted_coinbase_diff),
            "coinbase_residual_wei": str(admitted_sim_verdict.coinbase_residual_wei),
            "operator_residual_wei": str(admitted_op_residual),
            "log_eth_residual_wei": str(log_eth_residual),
            "zero_wei_coinbase_residual": admitted_sim_verdict.coinbase_residual_wei == 0,
            "sentinel_preserved": sentinel_preserved,
            "tokens_burned_event_verified": burned_event is not None,
            "access_list_entries": len(access_list),
            "access_list_storage_keys": sum(len(entry["storageKeys"]) for entry in access_list),
        },
        "simulation_verdict": {
            "admitted": admitted_sim_verdict.admitted,
            "rejection_reasons": list(admitted_sim_verdict.rejection_reasons),
            "coinbase_residual_wei": str(admitted_sim_verdict.coinbase_residual_wei),
            "net_profit_wei": str(admitted_sim_verdict.net_profit_wei),
            "execution_eligible": admitted_sim_verdict.execution_eligible,
            "release_permitted": admitted_sim_verdict.release_permitted,
        },
    }

    # ------------------------------------------------------------------
    # Restore pinned snapshot for Negative Controls A & B
    # ------------------------------------------------------------------
    reverted = _rpc_request(w3, "evm_revert", [snapshot_1])
    if reverted is not True:
        raise RuntimeError(f"evm_revert({snapshot_1}) failed: {reverted!r}")
    snapshot_2 = _rpc_request(w3, "evm_snapshot", [])

    # ------------------------------------------------------------------
    # Scenario 2: Negative Control A - 10x Bid Explosion Guard
    # ------------------------------------------------------------------
    exploded_max_fee_wei = _BID_EXPLOSION_MULTIPLIER * next_base_fee_wei
    _, exploded_raw_hex = _sign_eip1559_tx(
        operator,
        chain_id=ETHEREUM_MAINNET_CHAIN_ID,
        nonce=operator_nonce,
        to_address=executor_cs,
        data=exact_calldata,
        gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
        max_fee_per_gas_wei=exploded_max_fee_wei,
        max_priority_fee_per_gas_wei=0,
    )
    all_raw_txs.append(exploded_raw_hex)

    exploded_envelope = PbsBundleEnvelope(
        chain_id=ETHEREUM_MAINNET_CHAIN_ID,
        target_block=target_block,
        state_block_number=state_block_number,
        min_timestamp=state_timestamp,
        max_timestamp=state_timestamp + active_policy.max_slot_window_s,
        raw_txs=(exploded_raw_hex,),
        reverting_tx_hashes=(),
        expected_bribe_wei=bribe_wei,
        expected_gross_wei=expected_eth_out_wei,
        max_fee_per_gas_wei=exploded_max_fee_wei,
        max_priority_fee_per_gas_wei=0,
        gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
        builder_targets=builder_targets,
        shadow_only=True,
        execution_eligible=False,
        release_permitted=False,
    )
    exploded_validation = validate_pbs_bundle_envelope(
        exploded_envelope, next_base_fee_wei, active_policy
    )
    block_after_neg_a = int(w3.eth.get_block("latest")["number"])

    negative_control_a: dict[str, Any] = {
        "scenario": "negative_control_a_bid_explosion",
        "bid_multiplier_x": _BID_EXPLOSION_MULTIPLIER,
        "next_base_fee_wei": str(next_base_fee_wei),
        "attempted_max_fee_per_gas_wei": str(exploded_max_fee_wei),
        "max_allowed_fee_per_gas_wei": str(exploded_validation.max_allowed_fee_per_gas_wei),
        "validation": {
            "admitted": exploded_validation.admitted,
            "rejection_reasons": list(exploded_validation.rejection_reasons),
            "execution_eligible": exploded_validation.execution_eligible,
            "release_permitted": exploded_validation.release_permitted,
        },
        "executed_on_fork": False,
        "blocked_before_simulation": not exploded_validation.admitted,
        "state_block_unchanged": block_after_neg_a == state_block_number,
    }

    # Ensure pristine snapshot state before Negative Control B.
    reverted_2 = _rpc_request(w3, "evm_revert", [snapshot_2])
    if reverted_2 is not True:
        raise RuntimeError(f"evm_revert({snapshot_2}) failed: {reverted_2!r}")

    # ------------------------------------------------------------------
    # Scenario 3: Negative Control B - Zero-Revert / Under-Margined Gate
    # ------------------------------------------------------------------
    impossible_min_eth_out_wei = expected_eth_out_wei + 10**18
    reverting_params = (
        deadline,
        reth_burn_wei,
        impossible_min_eth_out_wei,
        bribe_wei,
        min_net_eth_after_bribe_wei,
        checksum_minipools,
    )
    reverting_calldata = _encode_calldata(
        executor.functions.executeInventoryBurnExact(reverting_params)
    )
    neg_b_raw_bytes, neg_b_raw_hex = _sign_eip1559_tx(
        operator,
        chain_id=ETHEREUM_MAINNET_CHAIN_ID,
        nonce=operator_nonce,
        to_address=executor_cs,
        data=reverting_calldata,
        gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
        max_fee_per_gas_wei=admitted_max_fee_wei,
        max_priority_fee_per_gas_wei=0,
    )
    all_raw_txs.append(neg_b_raw_hex)

    neg_b_envelope = PbsBundleEnvelope(
        chain_id=ETHEREUM_MAINNET_CHAIN_ID,
        target_block=target_block,
        state_block_number=state_block_number,
        min_timestamp=state_timestamp,
        max_timestamp=state_timestamp + active_policy.max_slot_window_s,
        raw_txs=(neg_b_raw_hex,),
        reverting_tx_hashes=(),
        expected_bribe_wei=bribe_wei,
        expected_gross_wei=expected_eth_out_wei,
        max_fee_per_gas_wei=admitted_max_fee_wei,
        max_priority_fee_per_gas_wei=0,
        gas_limit=_DEFAULT_BUNDLE_GAS_LIMIT,
        builder_targets=builder_targets,
        shadow_only=True,
        execution_eligible=False,
        release_permitted=False,
    )
    neg_b_validation = validate_pbs_bundle_envelope(
        neg_b_envelope, next_base_fee_wei, active_policy
    )
    neg_b_call_summary = summarize_simulation_payload_redacted(
        build_eth_call_bundle_payload(neg_b_envelope, request_id=3)
    )
    neg_b_sim_summary = summarize_simulation_payload_redacted(
        build_mev_sim_bundle_payload(neg_b_envelope, request_id=4)
    )

    neg_b_exec_reth_before = int(reth_contract.functions.balanceOf(executor_cs).call())
    neg_b_exec_eth_before = int(w3.eth.get_balance(executor_cs))
    neg_b_cb_eth_before = int(w3.eth.get_balance(coinbase_cs))

    neg_b_tx_hash = w3.eth.send_raw_transaction(neg_b_raw_bytes)
    neg_b_receipt = w3.eth.wait_for_transaction_receipt(neg_b_tx_hash, timeout=30)

    neg_b_exec_reth_after = int(reth_contract.functions.balanceOf(executor_cs).call())
    neg_b_exec_eth_after = int(w3.eth.get_balance(executor_cs))
    neg_b_cb_eth_after = int(w3.eth.get_balance(coinbase_cs))

    neg_b_status = int(neg_b_receipt["status"])
    neg_b_gas_used = int(neg_b_receipt["gasUsed"])
    neg_b_eff_gas_price = int(neg_b_receipt.get("effectiveGasPrice", 0))
    neg_b_tx_gas_fee = neg_b_gas_used * neg_b_eff_gas_price
    neg_b_coinbase_diff = neg_b_cb_eth_after - neg_b_cb_eth_before

    neg_b_sim_result = BundleSimulationResult(
        status=neg_b_status,
        reverting=neg_b_status != 1,
        coinbase_diff_wei=neg_b_coinbase_diff,
        gas_used=neg_b_gas_used,
        eth_received_wei=0,
        bribe_wei=0,
        tx_gas_fee_wei=neg_b_tx_gas_fee,
        tx_hash=_receipt_tx_hash_hex(neg_b_receipt),
        revert_reason="InsufficientEthOut" if neg_b_status == 0 else "",
    )
    neg_b_verdict = reconcile_bundle_simulation(neg_b_envelope, neg_b_sim_result)

    negative_control_b: dict[str, Any] = {
        "scenario": "negative_control_b_zero_revert",
        "fault_injected": "impossible_min_eth_out",
        "impossible_min_eth_out_wei": str(impossible_min_eth_out_wei),
        "pre_sim_validation": {
            "admitted": neg_b_validation.admitted,
            "rejection_reasons": list(neg_b_validation.rejection_reasons),
        },
        "simulation_payloads": {
            "eth_callBundle": neg_b_call_summary,
            "mev_simBundle": neg_b_sim_summary,
        },
        "execution": {
            "tx_hash": _receipt_tx_hash_hex(neg_b_receipt),
            "block_number": int(neg_b_receipt["blockNumber"]),
            "status": neg_b_status,
            "gas_used": neg_b_gas_used,
            "effective_gas_price_wei": str(neg_b_eff_gas_price),
            "tx_gas_fee_wei": str(neg_b_tx_gas_fee),
            "coinbase_diff_wei": str(neg_b_coinbase_diff),
            "executor_reth_unchanged": neg_b_exec_reth_after == neg_b_exec_reth_before,
            "executor_eth_unchanged": neg_b_exec_eth_after == neg_b_exec_eth_before,
        },
        "simulation_verdict": {
            "admitted": neg_b_verdict.admitted,
            "rejection_reasons": list(neg_b_verdict.rejection_reasons),
            "coinbase_residual_wei": str(neg_b_verdict.coinbase_residual_wei),
            "net_profit_wei": str(neg_b_verdict.net_profit_wei),
            "execution_eligible": neg_b_verdict.execution_eligible,
            "release_permitted": neg_b_verdict.release_permitted,
        },
    }

    return assemble_drill_report(
        anvil_backend=anvil_backend,
        fork_url=fork_url,
        fork_block_number=fork_block_number,
        fork_block_hash=fork_block_hash,
        fork_block_timestamp=fork_block_timestamp,
        fork_base_fee_wei=fork_base_fee_wei,
        state_block_number=state_block_number,
        target_block=target_block,
        next_base_fee_wei=next_base_fee_wei,
        reth_address=reth_cs,
        reth_code_sha256=reth_code_sha256,
        reth_donor=chosen_donor,
        executor_address=executor_cs,
        minipools=minipools,
        reth_burn_wei=reth_burn_wei,
        bribe_wei=bribe_wei,
        policy=active_policy,
        admitted_scenario=admitted_scenario,
        negative_control_a=negative_control_a,
        negative_control_b=negative_control_b,
        builder_probes=builder_probes,
        redacted_raw_txs=tuple(all_raw_txs),
    )


def run_pbs_bundle_fork_drill(
    *,
    out_path: Path,
    anvil_backend: str = "local",
    docker_image: str = _DEFAULT_DOCKER_IMAGE,
    fork_url: str = _DEFAULT_FORK_URL,
    fork_block: int = _DEFAULT_FORK_BLOCK,
    minipools: tuple[str, ...] = (_DEFAULT_MINIPOOLS,),
    reth_burn_wei: int = _DEFAULT_RETH_BURN_WEI,
    bribe_wei: int = _DEFAULT_BRIBE_WEI,
    artifacts_dir: Path = _DEFAULT_ARTIFACTS_DIR,
    reth_donor: str | None = None,
    executor_reth_funding_wei: int = _DEFAULT_EXECUTOR_RETH_WEI,
    executor_eth_funding_wei: int = _DEFAULT_EXECUTOR_ETH_WEI,
    startup_timeout_s: int = _DEFAULT_STARTUP_TIMEOUT_S,
    use_access_list: bool = True,
    probe_builders: bool = False,
    probe_method: BuilderProbeMethod = "HEAD",
    rpc_budget_db: Path | None = None,
) -> dict[str, Any]:
    """Launch loopback Cancun Anvil fork, execute all 3 PBS bundle scenarios, and write report."""
    safe_fork_url = validate_fork_url(fork_url)
    _require_int(fork_block, "fork_block", min_value=1)
    _require_int(startup_timeout_s, "startup_timeout_s", min_value=1)
    if probe_builders and rpc_budget_db is None:
        raise ValueError("--probe-builders requires --rpc-budget-db pointing to RpcBudget DB")
    backend = resolve_anvil_backend(anvil_backend)

    builder_probes: tuple[BuilderProbeResult, ...] | None = None
    if probe_builders:
        assert rpc_budget_db is not None
        builder_probes = probe_builder_endpoints(
            DEFAULT_PBS_BUILDER_CATALOG,
            budget_path=rpc_budget_db,
            probe_method=probe_method,
        )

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

        report = run_pbs_bundle_drill_on_w3(
            w3,
            anvil_backend=backend,
            fork_url=safe_fork_url,
            artifacts_dir=artifacts_dir,
            reth_donor=reth_donor,
            minipools=minipools,
            reth_burn_wei=reth_burn_wei,
            bribe_wei=bribe_wei,
            executor_reth_funding_wei=executor_reth_funding_wei,
            executor_eth_funding_wei=executor_eth_funding_wei,
            use_access_list=use_access_list,
            builder_probes=builder_probes,
        )
    finally:
        _stop_anvil(proc, container_name)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(canonical_json(report))
    return report


def build_arg_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for the Cancun Anvil PBS bundle fork drill."""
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
    parser.add_argument("--artifacts-dir", type=Path, default=_DEFAULT_ARTIFACTS_DIR)
    parser.add_argument("--reth-donor", type=str, default=None)
    parser.add_argument("--executor-reth-wei", type=int, default=_DEFAULT_EXECUTOR_RETH_WEI)
    parser.add_argument("--executor-eth-wei", type=int, default=_DEFAULT_EXECUTOR_ETH_WEI)
    parser.add_argument("--startup-timeout-s", type=int, default=_DEFAULT_STARTUP_TIMEOUT_S)
    parser.add_argument("--no-access-list", action="store_true", default=False)
    parser.add_argument("--probe-builders", action="store_true", default=False)
    parser.add_argument(
        "--probe-method",
        choices=("HEAD", "eth_chainId"),
        default="HEAD",
    )
    parser.add_argument("--rpc-budget-db", type=Path, default=None)
    parser.add_argument("--out", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    minipools = parse_minipools_arg(args.minipools)
    out_path = args.out if args.out.is_absolute() else _REPO_ROOT / args.out
    budget_path = (
        None
        if args.rpc_budget_db is None
        else (
            args.rpc_budget_db
            if args.rpc_budget_db.is_absolute()
            else _REPO_ROOT / args.rpc_budget_db
        )
    )
    report = run_pbs_bundle_fork_drill(
        out_path=out_path,
        anvil_backend=args.anvil_backend,
        docker_image=args.docker_image,
        fork_url=args.fork_url,
        fork_block=args.fork_block,
        minipools=minipools,
        reth_burn_wei=args.reth_burn_wei,
        bribe_wei=args.bribe_wei,
        artifacts_dir=args.artifacts_dir,
        reth_donor=args.reth_donor,
        executor_reth_funding_wei=args.executor_reth_wei,
        executor_eth_funding_wei=args.executor_eth_wei,
        startup_timeout_s=args.startup_timeout_s,
        use_access_list=not args.no_access_list,
        probe_builders=args.probe_builders,
        probe_method=args.probe_method,
        rpc_budget_db=budget_path,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
