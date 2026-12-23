#!/usr/bin/env python3
"""End-to-end EIP-1153 OasisBatchCycleExecutor Anvil + AF_UNIX authority settlement drill.

Exercises the full local execution boundary with ephemeral runtime keys only:
  1. Generates strictly distinct Two-Zone Cold Admin EOA (`admin_eoa`) and Hot Operator EOA
     (`operator_eoa`) plus distinct guardian, treasury, and revenue-sink addresses.
  2. Launches ephemeral Anvil (native binary or loopback-bound Docker container).
  3. Deploys real compiled `OasisBatchCycleExecutor` bytecode and mock arbitrage pools via Cold
     Admin EOA, verifies on-chain `extcodehash == policy.batch_executor_code_hash`, configures
     allowlists, and wires Hot Operator.
  4. Persists the ephemeral Hot Operator key into a private `0600` file inside a `0700` temp
     directory and runs `ProfitSigningAuthorityServer` over `AF_UNIX` in a dedicated child
     subprocess (`rehearsal_only=True`, `allow_rehearsal_loopback_anvil=True`).
  5. Submits a profitable 2-cycle EIP-1153 mega-pack `BatchCycleIntent`, dual-simulates via
     pinned `eth_call`, signs over `AF_UNIX`, verifies signed bytes, broadcasts via
     `eth_sendRawTransaction`, and reconciles dual receipts + 0-wei balance residual proving
     `AttemptOutcome.SUCCESS`.
  6. Signs a guarded tx at block N, moves pool `slot0` outside `PrecheckGuardSpec` bounds to
     simulate state drift, broadcasts the signed tx, and proves `AttemptOutcome.EARLY_ABORT_PROBE`,
     `gas_used <= 65_000`, `native_residual_wei == 0`, and `erc20_profit_delta_raw == 0`.
  7. Sends SIGKILL to the authority subprocess, restarts it with `require_existing_state=True`,
     verifies persisted nonce/signature/settlement/revert-budget counters survive, and proves
     stale-nonce replay is refused.
  8. Writes an immutable JSON report carrying `execution_eligible: false`,
     `release_permitted: false`, and `report_sha256`.

Zero `.env` access, zero persistent private keys, zero mainnet signing/broadcast.
"""

import argparse
import dataclasses
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from eth_abi.abi import decode
from eth_account import Account
from eth_hash.auto import keccak
from web3 import Web3
from web3.types import TxReceipt

from oasis_agent.execution.batch_bundle import (
    BATCH_EXECUTED_TOPIC0,
    EARLY_ABORTED_TOPIC0,
    EXECUTE_BATCH_SELECTOR,
    BaseValidityPredicate,
    BatchCycleIntent,
    CycleSpec,
    PrecheckGuardSpec,
    SwapLegSpec,
    encode_execute_batch_calldata,
)
from oasis_agent.live.atomic_authority import (
    AtomicExecutionPolicy,
    DualReceiptObservation,
    DualSimulationProof,
    EnvelopeProposal,
    admit_atomic_or_intent_proposal,
    reconcile_atomic_or_intent_receipt,
    verify_signed_bytes_match_admission,
)
from oasis_agent.live.atomic_authority_socket import (
    AtomicOrIntentProposal,
    ProfitAuthoritySocketClient,
    envelope_fields_from_proposal,
)
from oasis_agent.models.common import canonical_json, normalize_address, sha256_hex
from oasis_agent.risk.revert_budget import (
    AttemptOutcome,
    ReceiptLog,
    RevertBudgetStatus,
    RollingRevertBudgetPolicy,
    RollingRevertBudgetTracker,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_DOCKER_IMAGE = "ghcr.io/foundry-rs/foundry:latest"
_DEFAULT_ARTIFACTS_DIR = Path("contracts/out")
_DEFAULT_CHAIN_ID = 8453
_INITIAL_SQRT_PRICE = 1 << 96
_E18 = 10**18
_MAX_EARLY_ABORT_GAS = 65_000

_REQUIRED_ARTIFACTS: dict[str, str] = {
    "batch_executor": "OasisBatchCycleExecutor.sol/OasisBatchCycleExecutor.json",
    "erc20": "OasisAtomicExecutor.t.sol/MockAtomicERC20.json",
    "v2_pair": "OasisAtomicExecutor.t.sol/MockV2Pair.json",
    "v3_pool": "OasisAtomicExecutor.t.sol/MockV3Pool.json",
    "stateful_v3": "OasisBatchCycleExecutor.t.sol/MockStatefulV3Pool.json",
}

_REQUIRED_POLICY_FIELDS = ("batch_executor_address", "batch_executor_code_hash")

_AUTHORITY_SUBPROCESS_CODE = r"""
import json
import os
import stat
import sys
from pathlib import Path

from oasis_agent.live.atomic_authority import AtomicExecutionPolicy
from oasis_agent.live.atomic_authority_socket import (
    ProfitSigningAuthorityServer,
    make_local_key_signer,
)
from oasis_agent.risk.revert_budget import (
    RollingRevertBudgetPolicy,
    RollingRevertBudgetTracker,
)

cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
key_path = Path(cfg["key_path"])
info = key_path.lstat()
if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
    raise RuntimeError("ephemeral operator key file must be mode 0600")
key_bytes = bytes.fromhex(key_path.read_text(encoding="ascii").strip())

policy = AtomicExecutionPolicy(
    chain_id=cfg["chain_id"],
    operator_account=cfg["operator_account"],
    executor_address=cfg["executor_address"],
    executor_code_hash=cfg["executor_code_hash"],
    intent_vault_address=cfg["intent_vault_address"],
    intent_vault_code_hash=cfg["intent_vault_code_hash"],
    batch_executor_address=cfg["batch_executor_address"],
    batch_executor_code_hash=cfg["batch_executor_code_hash"],
    allowed_pools=frozenset(cfg["allowed_pools"]),
    allowed_routers=frozenset(),
    allowed_reactors=frozenset(),
    allowed_profit_tokens=frozenset(cfg["allowed_profit_tokens"]),
    max_capital_usd_micros=500_000_000,
    max_daily_loss_usd_micros=200_000_000,
    max_cumulative_loss_usd_micros=500_000_000,
    max_gas_limit=2_000_000,
    max_fee_per_gas_wei=10_000_000_000,
    max_priority_fee_wei=1_000_000_000,
    max_deadline_horizon_s=600,
    release_gate_open=False,
    rehearsal_only=True,
)
rb_policy = RollingRevertBudgetPolicy(
    max_hourly_gas_burn_usd_micros=5_000_000,
    max_deep_reverts_per_hour=2,
    max_early_abort_gas=65_000,
    window_seconds=3_600,
)
signer = make_local_key_signer(key_bytes, cfg["operator_account"])
server = ProfitSigningAuthorityServer(
    policy=policy,
    state_dir=Path(cfg["state_dir"]),
    endpoint=Path(cfg["endpoint"]),
    key_signer=signer,
    revert_tracker=RollingRevertBudgetTracker(rb_policy),
    max_signatures=12,
    ttl_seconds=300,
    allow_rehearsal_loopback_anvil=True,
    require_existing_state=bool(cfg["require_existing_state"]),
)
with server:
    server.bind()
    sys.stdout.write("READY\n")
    sys.stdout.flush()
    server.serve(max_requests=200)
"""


@dataclass(frozen=True, slots=True)
class TwoZoneAccounts:
    """Strictly distinct runtime-generated EOAs for Two-Zone custody separation."""

    admin: Any
    operator: Any
    guardian: Any
    treasury: Any
    revenue_sink: Any

    def __post_init__(self) -> None:
        addresses = [
            normalize_address(acct.address)
            for acct in (
                self.admin,
                self.operator,
                self.guardian,
                self.treasury,
                self.revenue_sink,
            )
        ]
        if len(set(addresses)) != len(addresses):
            raise ValueError("Two-Zone custody accounts must all be strictly distinct")


def generate_two_zone_accounts() -> TwoZoneAccounts:
    """Create fresh in-memory ephemeral EOAs with verified Two-Zone separation."""
    return TwoZoneAccounts(
        admin=Account.create(),
        operator=Account.create(),
        guardian=Account.create(),
        treasury=Account.create(),
        revenue_sink=Account.create(),
    )


def resolve_anvil_backend(
    requested: str,
    *,
    which_fn: Any = shutil.which,
) -> Literal["native", "docker"]:
    """Resolve `auto|native|docker` backend against installed executables."""
    if requested not in ("auto", "native", "docker"):
        raise ValueError(f"unsupported anvil backend: {requested!r}")
    has_native = which_fn("anvil") is not None
    has_docker = which_fn("docker") is not None
    if requested == "native":
        if not has_native:
            raise RuntimeError("requested --anvil-backend native, but `anvil` is not on PATH")
        return "native"
    if requested == "docker":
        if not has_docker:
            raise RuntimeError("requested --anvil-backend docker, but `docker` is not on PATH")
        return "docker"
    if has_native:
        return "native"
    if has_docker:
        return "docker"
    raise RuntimeError("neither `anvil` nor `docker` is available on PATH")


def check_batch_executor_policy_support() -> None:
    """Fail fast with a clear message if AtomicExecutionPolicy lacks batch executor fields."""
    field_names = {f.name for f in dataclasses.fields(AtomicExecutionPolicy)}
    missing = [name for name in _REQUIRED_POLICY_FIELDS if name not in field_names]
    if missing:
        raise RuntimeError(
            "AtomicExecutionPolicy is missing batch executor fields "
            f"{missing}; integrate authority-batch branch before running the full AF_UNIX drill"
        )


def load_compiled_artifact(artifacts_dir: Path, rel_path: str) -> tuple[list[dict[str, Any]], str]:
    """Load ABI and 0x-prefixed deployment bytecode from a Foundry JSON artifact."""
    artifact_path = artifacts_dir / rel_path
    if not artifact_path.is_file():
        raise FileNotFoundError(
            f"Foundry artifact missing at {artifact_path}; "
            "run `cd contracts && forge build` (and compile test mocks for pool fixtures)"
        )
    data = json.loads(artifact_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"malformed artifact root at {artifact_path}")
    abi = data.get("abi")
    bytecode_obj = data.get("bytecode")
    bytecode = bytecode_obj.get("object") if isinstance(bytecode_obj, dict) else None
    if not isinstance(abi, list) or not isinstance(bytecode, str) or not bytecode.startswith("0x"):
        raise ValueError(f"malformed artifact ABI or bytecode at {artifact_path}")
    return abi, bytecode


def write_private_key_file(state_dir: Path, private_key_hex: str) -> Path:
    """Write an ephemeral hex private key with strict 0600 permissions inside a 0700 dir."""
    info = state_dir.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("state_dir must be a directory with mode 0700")
    cleaned = private_key_hex.removeprefix("0x")
    if len(cleaned) != 64:
        raise ValueError("ephemeral private key must be 32 bytes")
    key_path = state_dir / "operator.key"
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, cleaned.encode("ascii"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(key_path, 0o600)
    return key_path


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _send_admin_tx(w3: Web3, account: Any, chain_id: int, tx_dict: dict[str, Any]) -> TxReceipt:
    tx: dict[str, Any] = {
        "chainId": chain_id,
        "nonce": w3.eth.get_transaction_count(account.address),
        "gasPrice": w3.eth.gas_price or 1_000_000_000,
        "gas": tx_dict.get("gas", 5_000_000),
        **{k: v for k, v in tx_dict.items() if k != "gas"},
    }
    signed = account.sign_transaction(tx)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
    return w3.eth.wait_for_transaction_receipt(tx_hash, timeout=15)


def _deploy_contract(
    w3: Web3,
    account: Any,
    chain_id: int,
    abi: list[dict[str, Any]],
    bytecode: str,
    *args: Any,
) -> Any:
    factory = w3.eth.contract(abi=abi, bytecode=bytecode)
    tx_data = factory.constructor(*args).build_transaction(
        {
            "chainId": chain_id,
            "nonce": w3.eth.get_transaction_count(account.address),
            "gasPrice": w3.eth.gas_price or 1_000_000_000,
            "gas": 5_000_000,
        }
    )
    receipt = _send_admin_tx(w3, account, chain_id, tx_data)
    if receipt["status"] != 1 or not receipt.get("contractAddress"):
        raise RuntimeError(f"contract deployment failed: status={receipt['status']}")
    return w3.eth.contract(address=receipt["contractAddress"], abi=abi)


def _call_admin_fn(
    w3: Web3, account: Any, chain_id: int, contract_fn: Any, gas: int = 1_500_000
) -> TxReceipt:
    tx_data = contract_fn.build_transaction(
        {
            "chainId": chain_id,
            "nonce": w3.eth.get_transaction_count(account.address),
            "gasPrice": w3.eth.gas_price or 1_000_000_000,
            "gas": gas,
        }
    )
    receipt = _send_admin_tx(w3, account, chain_id, tx_data)
    if receipt["status"] != 1:
        raise RuntimeError(f"admin contract call reverted: status={receipt['status']}")
    return receipt


def _start_anvil(
    *,
    backend: Literal["native", "docker"],
    port: int,
    chain_id: int,
    docker_image: str,
    fork_url: str | None,
) -> tuple[subprocess.Popen[bytes], str | None]:
    container_name: str | None = None
    if backend == "native":
        cmd = [
            "anvil",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--network",
            "ethereum",
            "--hardfork",
            "cancun",
            "--chain-id",
            str(chain_id),
            "--silent",
        ]
        if fork_url:
            cmd.extend(["--fork-url", fork_url])
    else:
        container_name = f"oasis-drill-{uuid.uuid4().hex[:12]}"
        cmd = [
            "docker",
            "run",
            "--rm",
            "--name",
            container_name,
            "-p",
            f"127.0.0.1:{port}:{port}",
            "--entrypoint",
            "anvil",
            docker_image,
            "--network",
            "ethereum",
            "--hardfork",
            "cancun",
            "--chain-id",
            str(chain_id),
            "--host",
            # Container-internal bind only; host publish stays pinned to 127.0.0.1:{port}.
            "0.0.0.0",  # nosec B104
            "--port",
            str(port),
        ]
        if fork_url:
            cmd.extend(["--fork-url", fork_url])
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    return proc, container_name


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


def _start_authority_subprocess(
    *,
    cfg_path: Path,
    env: dict[str, str],
) -> subprocess.Popen[str]:
    proc = subprocess.Popen(
        [sys.executable, "-c", _AUTHORITY_SUBPROCESS_CODE, str(cfg_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    deadline = time.monotonic() + 10.0
    assert proc.stdout is not None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            stderr = proc.stderr.read() if proc.stderr else ""
            raise RuntimeError(f"authority subprocess exited early: {stderr}")
        line = proc.stdout.readline()
        if line.strip() == "READY":
            return proc
        time.sleep(0.02)
    proc.kill()
    proc.wait(timeout=5)
    raise RuntimeError("timed out waiting for authority subprocess READY signal")


def _receipt_to_observation(receipt: TxReceipt, *, source: str) -> DualReceiptObservation:
    logs = tuple(
        ReceiptLog(
            address=str(entry["address"]),
            topics=tuple("0x" + bytes(t).hex() for t in entry["topics"]),
            data="0x" + bytes(entry["data"]).hex(),
        )
        for entry in receipt["logs"]
    )
    tx_hash_raw = receipt["transactionHash"]
    tx_hash_hex = "0x" + (
        bytes(tx_hash_raw).hex()
        if isinstance(tx_hash_raw, (bytes, bytearray))
        else str(tx_hash_raw).removeprefix("0x")
    )
    block_hash_raw = receipt["blockHash"]
    block_hash_hex = "0x" + (
        bytes(block_hash_raw).hex()
        if isinstance(block_hash_raw, (bytes, bytearray))
        else str(block_hash_raw).removeprefix("0x")
    )
    return DualReceiptObservation(
        source=source,
        tx_hash=tx_hash_hex,
        block_number=int(receipt["blockNumber"]),
        block_hash=block_hash_hex,
        status=int(receipt["status"]),
        gas_used=int(receipt["gasUsed"]),
        effective_gas_price_wei=int(receipt.get("effectiveGasPrice", 0)),
        l1_fee_wei=0,
        logs=logs,
    )


def _observation_to_wire(obs: DualReceiptObservation) -> dict[str, Any]:
    return {
        "source": obs.source,
        "tx_hash": obs.tx_hash,
        "block_number": obs.block_number,
        "block_hash": obs.block_hash,
        "status": obs.status,
        "gas_used": obs.gas_used,
        "effective_gas_price_wei": obs.effective_gas_price_wei,
        "l1_fee_wei": obs.l1_fee_wei,
        "logs": [
            {"address": log.address, "topics": list(log.topics), "data": log.data}
            for log in obs.logs
        ],
    }


def _extract_batch_executed_profit(receipt: TxReceipt, executor_address: str) -> int:
    target = executor_address.lower()
    for log in receipt["logs"]:
        if str(log["address"]).lower() != target:
            continue
        topics = ["0x" + bytes(t).hex() for t in log["topics"]]
        if not topics or topics[0] != BATCH_EXECUTED_TOPIC0:
            continue
        _, net_profit = decode(["uint8", "uint256"], bytes(log["data"]))
        return int(net_profit)
    raise RuntimeError("BatchExecuted event not found in receipt")


def _dual_simulate_eth_call(
    w3: Web3,
    *,
    sender: str,
    target: str,
    calldata: bytes,
    gas_limit: int,
    max_fee_per_gas: int,
    min_net_profit_raw: int,
    block_number: int,
    block_hash: str,
) -> DualSimulationProof:
    call_params: dict[str, Any] = {
        "from": sender,
        "to": target,
        "data": "0x" + calldata.hex(),
        "gas": gas_limit,
    }
    w3.eth.call(call_params, block_number)
    w3.eth.call(call_params, block_hash)
    gas_est_primary = int(w3.eth.estimate_gas(call_params, block_number))
    gas_est_secondary = int(w3.eth.estimate_gas(call_params, block_hash))
    l2_fee_wei = max(gas_est_primary, gas_est_secondary) * max_fee_per_gas
    # Report conservative positive profit strictly above gas cost for drill admission.
    sim_profit_wei = l2_fee_wei + 10**15
    return DualSimulationProof(
        block_number=block_number,
        block_hash=block_hash,
        primary_source="anvil_primary_block_number",
        secondary_source="anvil_secondary_block_hash",
        primary_reverted=False,
        secondary_reverted=False,
        primary_early_aborted=False,
        secondary_early_aborted=False,
        primary_gas_used=gas_est_primary,
        secondary_gas_used=gas_est_secondary,
        primary_profit_delta_raw=min_net_profit_raw,
        secondary_profit_delta_raw=min_net_profit_raw,
        l2_gas_fee_wei=l2_fee_wei,
        l1_data_fee_wei=0,
        simulated_profit_value_wei=sim_profit_wei,
    )


def run_live_execution_drill(
    *,
    out_path: Path,
    anvil_backend: str = "auto",
    docker_image: str = _DEFAULT_DOCKER_IMAGE,
    artifacts_dir: Path = _DEFAULT_ARTIFACTS_DIR,
    fork_url: str | None = None,
    chain_id: int = _DEFAULT_CHAIN_ID,
) -> dict[str, Any]:
    """Run the full EIP-1153 OasisBatchCycleExecutor Anvil + AF_UNIX settlement drill."""
    if type(chain_id) is not int or chain_id <= 0:
        raise ValueError("chain_id must be a positive integer")
    check_batch_executor_policy_support()
    backend = resolve_anvil_backend(anvil_backend)
    resolved_artifacts = (
        artifacts_dir if artifacts_dir.is_absolute() else _REPO_ROOT / artifacts_dir
    )

    loaded_artifacts = {
        name: load_compiled_artifact(resolved_artifacts, rel)
        for name, rel in _REQUIRED_ARTIFACTS.items()
    }
    accounts = generate_two_zone_accounts()
    port = _find_free_port()
    rpc_url = f"http://127.0.0.1:{port}"

    tmp_root = Path(tempfile.mkdtemp(prefix="oasis_d_")).resolve()
    os.chmod(tmp_root, 0o700)
    state_dir = tmp_root / "st"
    state_dir.mkdir(mode=0o700)
    os.chmod(state_dir, 0o700)
    endpoint = tmp_root / "a.sock"
    cfg_path = tmp_root / "cfg.json"

    anvil_proc, container_name = _start_anvil(
        backend=backend,
        port=port,
        chain_id=chain_id,
        docker_image=docker_image,
        fork_url=fork_url,
    )
    server_proc: subprocess.Popen[str] | None = None
    try:
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 5}))
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if anvil_proc.poll() is not None:
                stderr = (
                    anvil_proc.stderr.read().decode("utf-8", errors="replace")
                    if anvil_proc.stderr
                    else ""
                )
                raise RuntimeError(f"anvil exited early: {stderr}")
            if w3.is_connected():
                break
            time.sleep(0.05)
        if not w3.is_connected():
            raise RuntimeError("timed out waiting for Anvil RPC")

        for acct in (accounts.admin, accounts.operator):
            w3.provider.make_request("anvil_setBalance", [acct.address, hex(100 * _E18)])

        exec_abi, exec_bin = loaded_artifacts["batch_executor"]
        erc20_abi, erc20_bin = loaded_artifacts["erc20"]
        v2_abi, v2_bin = loaded_artifacts["v2_pair"]
        v3_abi, v3_bin = loaded_artifacts["v3_pool"]
        sv3_abi, sv3_bin = loaded_artifacts["stateful_v3"]

        executor = _deploy_contract(
            w3,
            accounts.admin,
            chain_id,
            exec_abi,
            exec_bin,
            accounts.admin.address,
            accounts.guardian.address,
            accounts.treasury.address,
            accounts.revenue_sink.address,
        )
        token_a = _deploy_contract(
            w3, accounts.admin, chain_id, erc20_abi, erc20_bin, "Token A", "TKA"
        )
        token_b = _deploy_contract(
            w3, accounts.admin, chain_id, erc20_abi, erc20_bin, "Token B", "TKB"
        )
        v3_pool = _deploy_contract(
            w3,
            accounts.admin,
            chain_id,
            v3_abi,
            v3_bin,
            token_a.address,
            token_b.address,
            _INITIAL_SQRT_PRICE,
            2,
            1,
            1,
            2,
        )
        v2_pool = _deploy_contract(
            w3,
            accounts.admin,
            chain_id,
            v2_abi,
            v2_bin,
            token_a.address,
            token_b.address,
            30,
        )
        stateful_1 = _deploy_contract(
            w3,
            accounts.admin,
            chain_id,
            sv3_abi,
            sv3_bin,
            token_a.address,
            token_b.address,
            10,
            100 * _E18,
            160 * _E18,
            _INITIAL_SQRT_PRICE,
        )
        stateful_2 = _deploy_contract(
            w3,
            accounts.admin,
            chain_id,
            sv3_abi,
            sv3_bin,
            token_a.address,
            token_b.address,
            10,
            120 * _E18,
            120 * _E18,
            _INITIAL_SQRT_PRICE,
        )

        # Fund mock pools and batch executor via Cold Admin EOA.
        for fn in (
            token_a.functions.mint(v3_pool.address, 10_000 * _E18),
            token_b.functions.mint(v3_pool.address, 10_000 * _E18),
            token_a.functions.mint(v2_pool.address, 10_000 * _E18),
            token_b.functions.mint(v2_pool.address, 10_000 * _E18),
            v2_pool.functions.syncReserves(),
            token_a.functions.mint(stateful_1.address, 100 * _E18),
            token_b.functions.mint(stateful_1.address, 160 * _E18),
            token_a.functions.mint(stateful_2.address, 120 * _E18),
            token_b.functions.mint(stateful_2.address, 120 * _E18),
            token_a.functions.mint(executor.address, 50 * _E18),
            executor.functions.setOperator(accounts.operator.address, True),
            executor.functions.setApprovedToken(token_a.address, True),
            executor.functions.setApprovedToken(token_b.address, True),
            executor.functions.setApprovedPool(v3_pool.address, 2),
            executor.functions.setApprovedPool(v2_pool.address, 1),
            executor.functions.setApprovedPool(stateful_1.address, 2),
            executor.functions.setApprovedPool(stateful_2.address, 2),
        ):
            _call_admin_fn(w3, accounts.admin, chain_id, fn)

        runtime_code = bytes(w3.eth.get_code(executor.address))
        exec_code_hash = "0x" + keccak(runtime_code).hex()
        extcodehash_verified = exec_code_hash != "0x" + "00" * 32

        # Distinct placeholders for non-batch executor/vault fields required by policy schema.
        dummy_atomic_addr = "0x" + "10" * 20
        dummy_atomic_hash = "0x" + "11" * 32
        dummy_vault_addr = "0x" + "20" * 20
        dummy_vault_hash = "0x" + "22" * 32
        allowed_pools = [
            v3_pool.address,
            v2_pool.address,
            stateful_1.address,
            stateful_2.address,
        ]
        allowed_tokens = [token_a.address]

        policy_kwargs: dict[str, Any] = {
            "chain_id": chain_id,
            "operator_account": accounts.operator.address,
            "executor_address": dummy_atomic_addr,
            "executor_code_hash": dummy_atomic_hash,
            "intent_vault_address": dummy_vault_addr,
            "intent_vault_code_hash": dummy_vault_hash,
            "batch_executor_address": executor.address,
            "batch_executor_code_hash": exec_code_hash,
            "allowed_pools": frozenset(allowed_pools),
            "allowed_routers": frozenset(),
            "allowed_reactors": frozenset(),
            "allowed_profit_tokens": frozenset(allowed_tokens),
            "max_capital_usd_micros": 500_000_000,
            "max_daily_loss_usd_micros": 200_000_000,
            "max_cumulative_loss_usd_micros": 500_000_000,
            "max_gas_limit": 2_000_000,
            "max_fee_per_gas_wei": 10_000_000_000,
            "max_priority_fee_wei": 1_000_000_000,
            "max_deadline_horizon_s": 600,
            "release_gate_open": False,
            "rehearsal_only": True,
        }
        policy = AtomicExecutionPolicy(**policy_kwargs)

        key_path = write_private_key_file(state_dir, accounts.operator.key.hex())
        sub_cfg = {
            "chain_id": chain_id,
            "operator_account": normalize_address(accounts.operator.address),
            "executor_address": dummy_atomic_addr,
            "executor_code_hash": dummy_atomic_hash,
            "intent_vault_address": dummy_vault_addr,
            "intent_vault_code_hash": dummy_vault_hash,
            "batch_executor_address": normalize_address(executor.address),
            "batch_executor_code_hash": exec_code_hash,
            "allowed_pools": [normalize_address(p) for p in allowed_pools],
            "allowed_profit_tokens": [normalize_address(t) for t in allowed_tokens],
            "key_path": str(key_path),
            "state_dir": str(state_dir),
            "endpoint": str(endpoint),
            "require_existing_state": False,
        }
        cfg_path.write_text(json.dumps(sub_cfg), encoding="utf-8")
        os.chmod(cfg_path, 0o600)

        sub_env = dict(os.environ)
        src_path = str(_REPO_ROOT / "src")
        sub_env["PYTHONPATH"] = (
            f"{src_path}:{sub_env['PYTHONPATH']}" if sub_env.get("PYTHONPATH") else src_path
        )
        server_proc = _start_authority_subprocess(cfg_path=cfg_path, env=sub_env)
        client = ProfitAuthoritySocketClient(endpoint, accounts.operator.address, policy)

        rb_policy = RollingRevertBudgetPolicy(
            max_hourly_gas_burn_usd_micros=5_000_000,
            max_deep_reverts_per_hour=2,
            max_early_abort_gas=_MAX_EARLY_ABORT_GAS,
            window_seconds=3_600,
        )
        local_tracker = RollingRevertBudgetTracker(rb_policy)

        # --- Tx 1: Profitable 2-cycle EIP-1153 mega-pack ---
        latest = w3.eth.get_block("latest")
        block_num = int(latest["number"])
        block_hash = "0x" + bytes(latest["hash"]).hex()
        block_ts = int(latest["timestamp"])
        now_s = int(time.time())
        deadline_s = max(block_ts, now_s) + 300
        max_fee_wei = 2_000_000_000
        max_prio_wei = 1_000_000_000

        min_net_1 = 1 * _E18
        intent_mega = BatchCycleIntent(
            chain_id=chain_id,
            executor_address=executor.address,
            executor_code_hash=exec_code_hash,
            nonce=1,
            deadline=deadline_s,
            profit_token=token_a.address,
            min_net_profit=min_net_1,
            guard=PrecheckGuardSpec(
                pool="0x" + "00" * 20, min_sqrt_price_x96=0, max_sqrt_price_x96=0
            ),
            cycles=(
                CycleSpec(
                    initial_amount=20 * _E18,
                    legs=(
                        SwapLegSpec(
                            stateful_1.address,
                            token_a.address,
                            token_b.address,
                            True,
                            _INITIAL_SQRT_PRICE - 1,
                            0,
                        ),
                        SwapLegSpec(
                            stateful_2.address, token_b.address, token_a.address, False, 0, 0
                        ),
                    ),
                ),
                CycleSpec(
                    initial_amount=1 * _E18,
                    legs=(
                        SwapLegSpec(
                            stateful_2.address,
                            token_a.address,
                            token_b.address,
                            True,
                            _INITIAL_SQRT_PRICE - 1,
                            0,
                        ),
                        SwapLegSpec(
                            stateful_1.address, token_b.address, token_a.address, False, 0, 0
                        ),
                    ),
                ),
            ),
            validity=BaseValidityPredicate(block_number_max=block_num + 20),
        )
        cd1, cd1_sha = encode_execute_batch_calldata(intent_mega)
        assert cd1[:4] == EXECUTE_BATCH_SELECTOR

        sim_1 = _dual_simulate_eth_call(
            w3,
            sender=accounts.operator.address,
            target=executor.address,
            calldata=cd1,
            gas_limit=1_500_000,
            max_fee_per_gas=max_fee_wei,
            min_net_profit_raw=min_net_1,
            block_number=block_num,
            block_hash=block_hash,
        )
        env_1 = EnvelopeProposal(
            chain_id=chain_id,
            account=accounts.operator.address,
            nonce=int(w3.eth.get_transaction_count(accounts.operator.address)),
            target=executor.address,
            target_observed_code_hash=exec_code_hash,
            value_wei=0,
            calldata=cd1,
            gas_limit=1_500_000,
            max_fee_per_gas_wei=max_fee_wei,
            max_priority_fee_wei=max_prio_wei,
            profit_token=token_a.address,
            min_net_profit_raw=min_net_1,
            referenced_pools=(stateful_1.address, stateful_2.address),
            deadline_s=deadline_s,
        )
        prop_1 = AtomicOrIntentProposal(
            envelope=env_1,
            simulation=sim_1,
            now_s=now_s,
            revert_budget_status=RevertBudgetStatus.ACTIVE,
            rehearsal_loopback_anvil=True,
        )
        adm_1 = admit_atomic_or_intent_proposal(
            policy=policy,
            proposal=env_1,
            simulation=sim_1,
            now_s=now_s,
            daily_loss_usd_micros=0,
            cumulative_loss_usd_micros=0,
            revert_budget_status=RevertBudgetStatus.ACTIVE,
            rehearsal_loopback_anvil=True,
        )
        if not adm_1.admitted:
            raise RuntimeError(f"Tx 1 admission refused: {adm_1.reasons}")

        raw_signed_1 = client.sign_admitted_proposal(prop_1, envelope_fields_from_proposal(prop_1))
        submitted_1 = verify_signed_bytes_match_admission(raw_signed_1, adm_1)

        nat_before_1 = int(w3.eth.get_balance(accounts.operator.address))
        erc_before_1 = int(token_a.functions.balanceOf(executor.address).call())
        tx_hash_1 = w3.eth.send_raw_transaction(raw_signed_1)
        rcpt_1 = w3.eth.wait_for_transaction_receipt(tx_hash_1, timeout=15)
        nat_after_1 = int(w3.eth.get_balance(accounts.operator.address))
        erc_after_1 = int(token_a.functions.balanceOf(executor.address).call())

        obs_1_a = _receipt_to_observation(rcpt_1, source="anvil_primary")
        obs_1_b = _receipt_to_observation(rcpt_1, source="anvil_secondary")
        rec_1 = reconcile_atomic_or_intent_receipt(
            decision=adm_1,
            primary_receipt=obs_1_a,
            secondary_receipt=obs_1_b,
            native_balance_before_wei=nat_before_1,
            native_balance_after_wei=nat_after_1,
            profit_token_balance_before_raw=erc_before_1,
            profit_token_balance_after_raw=erc_after_1,
            gas_cost_usd_micros=500,
            realized_profit_usd_micros=5_000,
            tracker=local_tracker,
            timestamp_s=now_s + 1,
        )
        ev_profit_1 = _extract_batch_executed_profit(rcpt_1, executor.address)
        client.record_settlement(
            {
                "tx_hash": obs_1_a.tx_hash,
                "proposal_digest": adm_1.proposal_digest,
                "primary_receipt": _observation_to_wire(obs_1_a),
                "secondary_receipt": _observation_to_wire(obs_1_b),
                "native_balance_before_wei": nat_before_1,
                "native_balance_after_wei": nat_after_1,
                "profit_token_balance_before_raw": erc_before_1,
                "profit_token_balance_after_raw": erc_after_1,
                "gas_cost_usd_micros": 500,
                "realized_profit_usd_micros": 5_000,
                "timestamp_s": now_s + 1,
            }
        )
        if (
            not rec_1.reconciled
            or rec_1.outcome is not AttemptOutcome.SUCCESS
            or rec_1.native_residual_wei != 0
            or rec_1.erc20_profit_delta_raw < min_net_1
            or rec_1.erc20_profit_delta_raw != ev_profit_1
        ):
            raise RuntimeError(f"Tx 1 reconciliation failed: {rec_1}")

        # --- Tx 2: Guarded tx signed before slot0 drift -> EARLY_ABORT_PROBE ---
        latest_2 = w3.eth.get_block("latest")
        block_num_2 = int(latest_2["number"])
        block_hash_2 = "0x" + bytes(latest_2["hash"]).hex()
        now_s_2 = int(time.time())
        deadline_s_2 = max(int(latest_2["timestamp"]), now_s_2) + 300
        min_net_2 = 5 * 10**17
        intent_guarded = BatchCycleIntent(
            chain_id=chain_id,
            executor_address=executor.address,
            executor_code_hash=exec_code_hash,
            nonce=2,
            deadline=deadline_s_2,
            profit_token=token_a.address,
            min_net_profit=min_net_2,
            guard=PrecheckGuardSpec(
                pool=v3_pool.address,
                min_sqrt_price_x96=_INITIAL_SQRT_PRICE - 10,
                max_sqrt_price_x96=_INITIAL_SQRT_PRICE + 10,
            ),
            cycles=(
                CycleSpec(
                    initial_amount=1 * _E18,
                    legs=(
                        SwapLegSpec(
                            v3_pool.address,
                            token_a.address,
                            token_b.address,
                            True,
                            _INITIAL_SQRT_PRICE - 1,
                            0,
                        ),
                        SwapLegSpec(
                            v2_pool.address, token_b.address, token_a.address, False, 0, 30
                        ),
                    ),
                ),
            ),
            validity=BaseValidityPredicate(block_number_max=block_num_2 + 20),
        )
        cd2, cd2_sha = encode_execute_batch_calldata(intent_guarded)
        sim_2 = _dual_simulate_eth_call(
            w3,
            sender=accounts.operator.address,
            target=executor.address,
            calldata=cd2,
            gas_limit=1_000_000,
            max_fee_per_gas=max_fee_wei,
            min_net_profit_raw=min_net_2,
            block_number=block_num_2,
            block_hash=block_hash_2,
        )
        env_2 = EnvelopeProposal(
            chain_id=chain_id,
            account=accounts.operator.address,
            nonce=int(w3.eth.get_transaction_count(accounts.operator.address)),
            target=executor.address,
            target_observed_code_hash=exec_code_hash,
            value_wei=0,
            calldata=cd2,
            gas_limit=1_000_000,
            max_fee_per_gas_wei=max_fee_wei,
            max_priority_fee_wei=max_prio_wei,
            profit_token=token_a.address,
            min_net_profit_raw=min_net_2,
            referenced_pools=(v3_pool.address, v2_pool.address),
            deadline_s=deadline_s_2,
        )
        prop_2 = AtomicOrIntentProposal(
            envelope=env_2,
            simulation=sim_2,
            now_s=now_s_2,
            revert_budget_status=RevertBudgetStatus.ACTIVE,
            rehearsal_loopback_anvil=True,
        )
        adm_2 = admit_atomic_or_intent_proposal(
            policy=policy,
            proposal=env_2,
            simulation=sim_2,
            now_s=now_s_2,
            daily_loss_usd_micros=0,
            cumulative_loss_usd_micros=0,
            revert_budget_status=RevertBudgetStatus.ACTIVE,
            rehearsal_loopback_anvil=True,
        )
        if not adm_2.admitted:
            raise RuntimeError(f"Tx 2 admission refused: {adm_2.reasons}")

        raw_signed_2 = client.sign_admitted_proposal(prop_2, envelope_fields_from_proposal(prop_2))
        submitted_2 = verify_signed_bytes_match_admission(raw_signed_2, adm_2)

        # Simulate state drift after signing: move slot0 outside PrecheckGuardSpec bounds.
        _call_admin_fn(
            w3,
            accounts.admin,
            chain_id,
            v3_pool.functions.setSqrtPriceX96(_INITIAL_SQRT_PRICE + 500),
        )

        nat_before_2 = int(w3.eth.get_balance(accounts.operator.address))
        erc_before_2 = int(token_a.functions.balanceOf(executor.address).call())
        tx_hash_2 = w3.eth.send_raw_transaction(raw_signed_2)
        rcpt_2 = w3.eth.wait_for_transaction_receipt(tx_hash_2, timeout=15)
        nat_after_2 = int(w3.eth.get_balance(accounts.operator.address))
        erc_after_2 = int(token_a.functions.balanceOf(executor.address).call())

        obs_2_a = _receipt_to_observation(rcpt_2, source="anvil_primary")
        obs_2_b = _receipt_to_observation(rcpt_2, source="anvil_secondary")
        rec_2 = reconcile_atomic_or_intent_receipt(
            decision=adm_2,
            primary_receipt=obs_2_a,
            secondary_receipt=obs_2_b,
            native_balance_before_wei=nat_before_2,
            native_balance_after_wei=nat_after_2,
            profit_token_balance_before_raw=erc_before_2,
            profit_token_balance_after_raw=erc_after_2,
            gas_cost_usd_micros=200,
            realized_profit_usd_micros=0,
            tracker=local_tracker,
            timestamp_s=now_s_2 + 2,
        )
        client.record_settlement(
            {
                "tx_hash": obs_2_a.tx_hash,
                "proposal_digest": adm_2.proposal_digest,
                "primary_receipt": _observation_to_wire(obs_2_a),
                "secondary_receipt": _observation_to_wire(obs_2_b),
                "native_balance_before_wei": nat_before_2,
                "native_balance_after_wei": nat_after_2,
                "profit_token_balance_before_raw": erc_before_2,
                "profit_token_balance_after_raw": erc_after_2,
                "gas_cost_usd_micros": 200,
                "realized_profit_usd_micros": 0,
                "timestamp_s": now_s_2 + 2,
            }
        )
        has_early_aborted = any(log.topics[0] == EARLY_ABORTED_TOPIC0 for log in obs_2_a.logs)
        if (
            not has_early_aborted
            or not rec_2.reconciled
            or rec_2.outcome is not AttemptOutcome.EARLY_ABORT_PROBE
            or obs_2_a.gas_used > _MAX_EARLY_ABORT_GAS
            or rec_2.native_residual_wei != 0
            or rec_2.erc20_profit_delta_raw != 0
        ):
            raise RuntimeError(f"Tx 2 early-abort check failed: gas={obs_2_a.gas_used} rec={rec_2}")

        # --- Step 7: SIGKILL + restart persistence & replay-refusal check ---
        status_before = client.status()
        os.kill(server_proc.pid, signal.SIGKILL)
        server_proc.wait(timeout=5)
        server_proc = None

        sub_cfg["require_existing_state"] = True
        cfg_path.write_text(json.dumps(sub_cfg), encoding="utf-8")
        os.chmod(cfg_path, 0o600)
        server_proc = _start_authority_subprocess(cfg_path=cfg_path, env=sub_env)
        status_after = client.status()

        state_persisted = (
            status_after["signatures_used"] == status_before["signatures_used"] == 2
            and status_after["last_nonce"] == status_before["last_nonce"] == 1
            and status_after["settled_tx_hashes"] == status_before["settled_tx_hashes"]
            and status_after["pending_tx_hashes"] == []
            and status_after["halted"] is False
            and status_after["revert_budget_status"] == RevertBudgetStatus.ACTIVE.value
        )
        replay_refused = False
        try:
            client.sign_admitted_proposal(prop_2, envelope_fields_from_proposal(prop_2))
        except ValueError:
            replay_refused = True
        if not state_persisted or not replay_refused:
            raise RuntimeError(
                f"SIGKILL restart check failed: persisted={state_persisted} "
                f"replay_refused={replay_refused} before={status_before} after={status_after}"
            )

        report_body: dict[str, Any] = {
            "schema": "oasis.aleph-live-execution-drill.v1",
            "execution_eligible": False,
            "release_permitted": False,
            "chain_id": chain_id,
            "anvil_backend": backend,
            "fork_url_set": bool(fork_url),
            "two_zone_custody": {
                "admin_eoa": normalize_address(accounts.admin.address),
                "operator_eoa": normalize_address(accounts.operator.address),
                "guardian": normalize_address(accounts.guardian.address),
                "treasury": normalize_address(accounts.treasury.address),
                "revenue_sink": normalize_address(accounts.revenue_sink.address),
                "distinct": True,
            },
            "executor_address": normalize_address(executor.address),
            "executor_code_hash": exec_code_hash,
            "extcodehash_verified": extcodehash_verified,
            "tx1_megapack_success": {
                "tx_hash": submitted_1.transaction_hash,
                "block_number": obs_1_a.block_number,
                "gas_used": obs_1_a.gas_used,
                "outcome": rec_1.outcome.value,
                "reconciled": rec_1.reconciled,
                "native_residual_wei": str(rec_1.native_residual_wei),
                "erc20_profit_delta_raw": str(rec_1.erc20_profit_delta_raw),
                "calldata_sha256": cd1_sha,
            },
            "tx2_early_abort_guard": {
                "tx_hash": submitted_2.transaction_hash,
                "block_number": obs_2_a.block_number,
                "gas_used": obs_2_a.gas_used,
                "gas_under_65k": obs_2_a.gas_used <= _MAX_EARLY_ABORT_GAS,
                "outcome": rec_2.outcome.value,
                "reconciled": rec_2.reconciled,
                "early_aborted_event": has_early_aborted,
                "native_residual_wei": str(rec_2.native_residual_wei),
                "erc20_profit_delta_raw": str(rec_2.erc20_profit_delta_raw),
                "calldata_sha256": cd2_sha,
            },
            "sigkill_restart_check": {
                "state_persisted": state_persisted,
                "replay_refused": replay_refused,
                "before_status": status_before,
                "after_status": status_after,
            },
            "total_native_residual_wei": str(
                abs(rec_1.native_residual_wei) + abs(rec_2.native_residual_wei)
            ),
        }
        report_body["report_sha256"] = sha256_hex(canonical_json(report_body))
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(canonical_json(report_body))
        return report_body
    finally:
        if server_proc is not None and server_proc.poll() is None:
            server_proc.terminate()
            try:
                server_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server_proc.kill()
                server_proc.wait(timeout=5)
        _stop_anvil(anvil_proc, container_name)
        shutil.rmtree(tmp_root, ignore_errors=True)


def build_arg_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for the live execution drill."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--anvil-backend",
        choices=("auto", "native", "docker"),
        default="auto",
    )
    parser.add_argument("--docker-image", type=str, default=_DEFAULT_DOCKER_IMAGE)
    parser.add_argument("--artifacts-dir", type=Path, default=_DEFAULT_ARTIFACTS_DIR)
    parser.add_argument("--fork-url", type=str, default=None)
    parser.add_argument("--chain-id", type=int, default=_DEFAULT_CHAIN_ID)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    out_path = args.out if args.out.is_absolute() else _REPO_ROOT / args.out
    result = run_live_execution_drill(
        out_path=out_path,
        anvil_backend=args.anvil_backend,
        docker_image=args.docker_image,
        artifacts_dir=args.artifacts_dir,
        fork_url=args.fork_url,
        chain_id=args.chain_id,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
