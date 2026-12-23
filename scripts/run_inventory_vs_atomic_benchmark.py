#!/usr/bin/env python3
"""Inventory vs. atomic rETH burn regime sweep, Anvil gas benchmark, and live forensics CLI.

Compares pre-positioned rETH inventory burning (`OasisInventoryBurnExecutor`) against pure
atomic flash/swap-and-burn execution (`MockPureAtomicBurnComparator`) across:
  1. `regime_sweep`: deterministic integer base-fee sweep across `[0.05..1.00]` Gwei for
     micro-arbs (`0.00658`, `0.05268`, `0.25` rETH, `0d/1d/2d`) and oversized `20.37` rETH
     using `oasis_agent.fastpath.inventory_regime`.
  2. `anvil_gas_benchmark`: optional loopback Cancun Anvil (`--network ethereum --hardfork
     cancun --chain-id 1`) deployment of compiled `OasisInventoryBurnExecutor` and test mocks,
     warming the `1 wei` dust sentinel, measuring real `gasUsed` for `0d/1d/2d` on both
     contracts, computing `gas_saved = atomic_gas - inventory_gas`, verifying `coinbase`
     balance delta and `0 wei` accounting residual, and recording `EarlyAborted` gas.
  3. `live_eth_forensics`: optional read-only snapshot from
     `https://ethereum-rpc.publicnode.com` capped at `<= 20` free HTTP POST requests (USD 0),
     stopping immediately on HTTP 429 or RPC error.

Zero `.env` access, zero persistent private keys, zero mainnet signing/broadcast. All outputs
carry `execution_eligible: false`, `release_permitted: false`, and `report_sha256`.
"""

import argparse
import importlib
import json
import shutil
import socket
import subprocess
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, is_dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any, Literal

import httpx
from eth_abi.abi import decode
from eth_account import Account
from eth_hash.auto import keccak
from web3 import Web3
from web3.types import TxReceipt

from oasis_agent.models.common import canonical_json, normalize_address, sha256_hex

_REPO_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_DOCKER_IMAGE = "ghcr.io/foundry-rs/foundry:latest"
_DEFAULT_ARTIFACTS_DIR = Path("contracts/out")
_DEFAULT_PUBLICNODE_RPC = "https://ethereum-rpc.publicnode.com"
_ETHEREUM_CHAIN_ID = 1
_MAX_FREE_RPC_REQUESTS = 20
_LOOKBACK_BLOCKS = 500
_E18 = 10**18
_GWEI = 10**9
_SCHEMA = "oasis.inventory-vs-atomic-benchmark.v1"

# Canonical Ethereum mainnet addresses (lowercased for comparisons; checksummed when calling web3).
ROCKET_TOKEN_RETH_ADDRESS = "0xae78736cd615f374d3085123a210448e74fc6393"
UNIV3_RETH_WETH_POOL_A = "0x553e9c493678d8606d6a5ba284643db2110df823"
UNIV3_RETH_WETH_POOL_B = "0xa4e0faa58465a2d369aa21b3e42d43374c6f9613"
TRACKED_BURNER_ADDRESS = "0x000000003f645570b6f04a9db0f0623c96a2b081"

# Function selectors and event topic0 computed from canonical ABI signatures.
SELECTOR_GET_EXCHANGE_RATE = "0x" + keccak(b"getExchangeRate()")[:4].hex()
SELECTOR_BALANCE_OF = "0x" + keccak(b"balanceOf(address)")[:4].hex()
SELECTOR_SLOT0 = "0x" + keccak(b"slot0()")[:4].hex()
SELECTOR_FEE = "0x" + keccak(b"fee()")[:4].hex()
TOKENS_BURNED_TOPIC0 = "0x" + keccak(b"TokensBurned(address,uint256,uint256,uint256)").hex()

# Base-fee sweep in exact integer wei: 0.05, 0.10, 0.15, 0.20, 0.30, 0.45, 0.60, 1.00 Gwei.
BASE_FEE_SWEEP_WEI: tuple[int, ...] = (
    50_000_000,
    100_000_000,
    150_000_000,
    200_000_000,
    300_000_000,
    450_000_000,
    600_000_000,
    1_000_000_000,
)

# Exact integer rETH sizes (18 decimals): 0.00658, 0.05268, 0.25, 20.37 rETH.
MICRO_ARB_SIZES_WEI: tuple[int, ...] = (
    6_580_000_000_000_000,
    52_680_000_000_000_000,
    250_000_000_000_000_000,
)
OVERSIZED_ARB_SIZE_WEI = 20_370_000_000_000_000_000
SWEEP_MINIPOOL_COUNTS: tuple[int, ...] = (0, 1, 2)

_REQUIRED_ARTIFACTS: dict[str, str] = {
    "inventory_executor": "OasisInventoryBurnExecutor.sol/OasisInventoryBurnExecutor.json",
    "mock_reth": "OasisInventoryBurnExecutor.t.sol/MockRocketTokenRETH.json",
    "mock_minipool": "OasisInventoryBurnExecutor.t.sol/MockRocketMinipool.json",
    "mock_weth": "OasisInventoryBurnExecutor.t.sol/MockWETH.json",
    "mock_swap_pool": "OasisInventoryBurnExecutor.t.sol/MockAtomicSwapPool.json",
    "mock_flash_lender": "OasisInventoryBurnExecutor.t.sol/MockFlashLender.json",
    "atomic_comparator": "OasisInventoryBurnExecutor.t.sol/MockPureAtomicBurnComparator.json",
}


class RpcForensicsError(RuntimeError):
    """Raised when a read-only Ethereum RPC forensics call fails."""


class RpcRateLimitedError(RpcForensicsError):
    """Raised immediately on HTTP 429; never retry."""


class RpcBudgetExceededError(RpcForensicsError):
    """Raised before issuing a request that would exceed the free request cap."""


def _require_nonneg_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _parse_hex_quantity(value: Any, name: str) -> int:
    if not isinstance(value, str) or not value.startswith("0x"):
        raise RpcForensicsError(f"malformed hex quantity for {name}: {value!r}")
    raw = value[2:]
    if not raw:
        raise RpcForensicsError(f"empty hex quantity for {name}")
    try:
        return int(raw, 16)
    except ValueError as exc:
        raise RpcForensicsError(f"invalid hex quantity for {name}: {value!r}") from exc


def _hex_to_bytes(value: Any, name: str) -> bytes:
    if not isinstance(value, str) or not value.startswith("0x"):
        raise RpcForensicsError(f"malformed hex bytes for {name}")
    body = value[2:]
    if len(body) % 2 != 0:
        raise RpcForensicsError(f"odd-length hex bytes for {name}")
    try:
        return bytes.fromhex(body)
    except ValueError as exc:
        raise RpcForensicsError(f"invalid hex bytes for {name}") from exc


def _encode_balance_of_calldata(address: str) -> str:
    norm = normalize_address(address)
    return SELECTOR_BALANCE_OF + ("0" * 24) + norm[2:]


def _format_wei_gwei(wei: int) -> str:
    whole, rem = divmod(wei, _GWEI)
    return f"{whole}.{rem:09d}".rstrip("0").rstrip(".")


def _format_e18(value: int) -> str:
    neg = value < 0
    mag = -value if neg else value
    whole, rem = divmod(mag, _E18)
    frac = f"{rem:018d}".rstrip("0")
    prefix = "-" if neg else ""
    return f"{prefix}{whole}.{frac}" if frac else f"{prefix}{whole}"


def _json_safe(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        return {k: _json_safe(v) for k, v in asdict(value).items()}
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, int) and abs(value) >= 10**15:
        return str(value)
    return value


def resolve_anvil_backend(
    requested: str,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> Literal["native", "docker", "none"]:
    """Resolve `auto|native|docker|none` backend against installed executables."""
    if requested not in ("auto", "native", "docker", "none"):
        raise ValueError(f"unsupported anvil backend: {requested!r}")
    if requested == "none":
        return "none"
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


def load_compiled_artifact(artifacts_dir: Path, rel_path: str) -> tuple[list[dict[str, Any]], str]:
    """Load ABI and 0x-prefixed deployment bytecode from a Foundry JSON artifact."""
    artifact_path = artifacts_dir / rel_path
    if not artifact_path.is_file():
        raise FileNotFoundError(
            f"Foundry artifact missing at {artifact_path}; "
            "run `cd contracts && forge build` to compile OasisInventoryBurnExecutor and mocks"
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


def _load_inventory_regime_module() -> Any | None:
    try:
        return importlib.import_module("oasis_agent.fastpath.inventory_regime")
    except ModuleNotFoundError:
        return None


def _build_default_regime_inputs(mod: Any) -> tuple[Any, Any, Any, int]:
    """Construct default policy, inventory state, gas profile, and exchange rate."""
    gas_profile = mod.calibrated_reth_gas_profile(1)
    policy = mod.InventoryRiskPolicy(max_inventory_eth_wei=5 * _E18)
    exchange_rate_wei = 1_125_000_000_000_000_000
    inventory_state = mod.InventoryState(
        reth_balance_wei=5 * _E18,
        eth_balance_wei=1 * _E18,
    )
    return gas_profile, policy, inventory_state, exchange_rate_wei


def run_regime_sweep() -> dict[str, Any]:
    """Sweep baseFee across micro-arbs (0d/1d/2d) and oversized 20.37 rETH."""
    mod = _load_inventory_regime_module()
    if mod is None:
        return {
            "status": "skipped",
            "reason": "oasis_agent.fastpath.inventory_regime is not yet available",
            "base_fees_wei": [str(x) for x in BASE_FEE_SWEEP_WEI],
            "cases": [],
        }

    gas_profile, policy, inventory_state, exchange_rate_wei = _build_default_regime_inputs(mod)
    sizes = (*MICRO_ARB_SIZES_WEI, OVERSIZED_ARB_SIZE_WEI)
    cases: list[dict[str, Any]] = []
    for size_wei in sizes:
        counts = SWEEP_MINIPOOL_COUNTS if size_wei != OVERSIZED_ARB_SIZE_WEI else (0,)
        for minipool_count in counts:
            mp_gas = mod.calibrated_reth_gas_profile(minipool_count)
            pool_rate_wei = (exchange_rate_wei * 9_990) // 10_000
            opp = mod.RethBurnOpportunity(
                chain_id=_ETHEREUM_CHAIN_ID,
                block_number=0,
                base_fee_wei=BASE_FEE_SWEEP_WEI[0],
                minipool_count=minipool_count,
                reth_burn_amount_wei=size_wei,
                protocol_exchange_rate_wad=exchange_rate_wei,
                secondary_dex_rate_wad=pool_rate_wei,
                eth_price_usd_micros=3_000_000_000,
            )
            rebal_fixed_wei = (
                mp_gas.replenish_swap_gas * policy.target_rebal_base_fee_wei
                + opp.expected_fills_per_rebalance
                - 1
            ) // opp.expected_fills_per_rebalance
            flip_wei = mod.compute_base_fee_flip_wei(
                mp_gas,
                amortized_fixed_cost_wei=rebal_fixed_wei,
                bribe_share_bps=opp.competitor_bribe_share_bps,
            )
            sweep = mod.sweep_base_fee_regimes(
                BASE_FEE_SWEEP_WEI,
                base_opp=opp,
                state=inventory_state,
                policy=policy,
            )
            cases.append(
                {
                    "reth_amount_wei": str(size_wei),
                    "reth_amount_display": _format_e18(size_wei),
                    "is_oversized": size_wei == OVERSIZED_ARB_SIZE_WEI,
                    "minipool_count": minipool_count,
                    "base_fee_flip_wei": None if flip_wei is None else str(flip_wei),
                    "decisions": _json_safe(sweep),
                }
            )
    return {
        "status": "ok",
        "base_fees_wei": [str(x) for x in BASE_FEE_SWEEP_WEI],
        "base_fees_gwei": [_format_wei_gwei(x) for x in BASE_FEE_SWEEP_WEI],
        "gas_profile": _json_safe(gas_profile),
        "cases": cases,
    }


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _start_anvil(
    *,
    backend: Literal["native", "docker"],
    port: int,
    chain_id: int,
    docker_image: str,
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
    else:
        container_name = f"oasis-inv-bench-{uuid.uuid4().hex[:12]}"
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


def _send_tx(w3: Web3, account: Any, chain_id: int, tx_dict: dict[str, Any]) -> TxReceipt:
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
    receipt = _send_tx(w3, account, chain_id, tx_data)
    if receipt["status"] != 1 or not receipt.get("contractAddress"):
        raise RuntimeError(f"contract deployment failed: status={receipt['status']}")
    return w3.eth.contract(address=receipt["contractAddress"], abi=abi)


def _call_fn(
    w3: Web3,
    account: Any,
    chain_id: int,
    contract_fn: Any,
    *,
    gas: int = 2_000_000,
    value: int = 0,
    allow_revert: bool = False,
) -> TxReceipt:
    tx_data = contract_fn.build_transaction(
        {
            "chainId": chain_id,
            "nonce": w3.eth.get_transaction_count(account.address),
            "gasPrice": w3.eth.gas_price or 1_000_000_000,
            "gas": gas,
            "value": value,
        }
    )
    receipt = _send_tx(w3, account, chain_id, tx_data)
    if not allow_revert and receipt["status"] != 1:
        raise RuntimeError(f"contract call reverted: status={receipt['status']}")
    return receipt


def _event_topic0_by_name(abi: list[dict[str, Any]], name: str) -> str | None:
    for item in abi:
        if item.get("type") == "event" and item.get("name") == name:
            types = ",".join(inp["type"] for inp in item.get("inputs", []))
            return "0x" + keccak(f"{name}({types})".encode()).hex()
    return None


def _deploy_by_abi(
    w3: Web3,
    account: Any,
    chain_id: int,
    abi: list[dict[str, Any]],
    bytecode: str,
    candidate_args: tuple[tuple[Any, ...], ...],
) -> Any:
    ctor_inputs = 0
    for item in abi:
        if item.get("type") == "constructor":
            ctor_inputs = len(item.get("inputs", []))
            break
    for args in candidate_args:
        if len(args) == ctor_inputs:
            return _deploy_contract(w3, account, chain_id, abi, bytecode, *args)
    raise RuntimeError(f"no constructor arg profile matched ABI arity {ctor_inputs}")


def _set_balance(w3: Web3, address: str, amount_wei: int) -> None:
    w3.provider.make_request("anvil_setBalance", [address, hex(amount_wei)])


def _seed_reth_balance(
    w3: Web3,
    admin: Any,
    chain_id: int,
    mock_reth: Any,
    target: str,
    amount_wei: int,
) -> None:
    fn_names = {item.get("name") for item in mock_reth.abi if item.get("type") == "function"}
    for name in ("mint", "setBalance", "seedBalance"):
        if name in fn_names:
            _call_fn(w3, admin, chain_id, getattr(mock_reth.functions, name)(target, amount_wei))
            return
    raise RuntimeError(f"MockRocketTokenRETH exposes no supported mint/seed function: {fn_names}")


def _find_comparator_burn_fn(comparator: Any, name_candidates: tuple[str, ...]) -> Any | None:
    fn_names = {item.get("name") for item in comparator.abi if item.get("type") == "function"}
    for name in name_candidates:
        if name in fn_names:
            return getattr(comparator.functions, name)
    return None


def run_anvil_gas_benchmark(
    *,
    backend: Literal["native", "docker"],
    docker_image: str = _DEFAULT_DOCKER_IMAGE,
    artifacts_dir: Path = _DEFAULT_ARTIFACTS_DIR,
) -> dict[str, Any]:
    """Deploy compiled contracts on loopback Cancun Anvil and measure real 0d/1d/2d gasUsed."""
    resolved_artifacts = (
        artifacts_dir if artifacts_dir.is_absolute() else _REPO_ROOT / artifacts_dir
    )
    missing = [
        str(resolved_artifacts / rel)
        for rel in _REQUIRED_ARTIFACTS.values()
        if not (resolved_artifacts / rel).is_file()
    ]
    if missing:
        return {
            "status": "skipped",
            "reason": "compiled OasisInventoryBurnExecutor/mock artifacts missing",
            "missing_artifacts": missing,
        }

    loaded = {
        name: load_compiled_artifact(resolved_artifacts, rel)
        for name, rel in _REQUIRED_ARTIFACTS.items()
    }
    admin = Account.create()
    operator = Account.create()
    guardian = Account.create()
    treasury = Account.create()
    revenue_sink = Account.create()
    distinct = len(
        {normalize_address(a.address) for a in (admin, operator, guardian, treasury, revenue_sink)}
    )
    if distinct != 5:
        raise RuntimeError("ephemeral benchmark accounts must be strictly distinct")

    port = _find_free_port()
    rpc_url = f"http://127.0.0.1:{port}"
    proc, container_name = _start_anvil(
        backend=backend,
        port=port,
        chain_id=_ETHEREUM_CHAIN_ID,
        docker_image=docker_image,
    )
    try:
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 5}))
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                stderr = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
                raise RuntimeError(f"anvil exited early: {stderr}")
            if w3.is_connected():
                break
            time.sleep(0.05)
        if not w3.is_connected():
            raise RuntimeError("timed out waiting for Anvil RPC")

        _set_balance(w3, admin.address, 100 * _E18)
        _set_balance(w3, operator.address, 100 * _E18)

        reth_abi, reth_bin = loaded["mock_reth"]
        minipool_abi, minipool_bin = loaded["mock_minipool"]
        weth_abi, weth_bin = loaded["mock_weth"]
        pool_abi, pool_bin = loaded["mock_swap_pool"]
        lender_abi, lender_bin = loaded["mock_flash_lender"]
        exec_abi, exec_bin = loaded["inventory_executor"]
        comp_abi, comp_bin = loaded["atomic_comparator"]

        exchange_rate_wei = 1_125_000_000_000_000_000
        swap_discount_price_wei = 1_100_000_000_000_000_000
        mock_reth = _deploy_contract(
            w3,
            admin,
            _ETHEREUM_CHAIN_ID,
            reth_abi,
            reth_bin,
            exchange_rate_wei,
        )
        _set_balance(w3, mock_reth.address, 50 * _E18)

        minipool_1 = _deploy_contract(
            w3,
            admin,
            _ETHEREUM_CHAIN_ID,
            minipool_abi,
            minipool_bin,
            mock_reth.address,
        )
        minipool_2 = _deploy_contract(
            w3,
            admin,
            _ETHEREUM_CHAIN_ID,
            minipool_abi,
            minipool_bin,
            mock_reth.address,
        )
        _set_balance(w3, minipool_1.address, 5 * _E18)
        _set_balance(w3, minipool_2.address, 5 * _E18)

        mock_weth = _deploy_contract(w3, admin, _ETHEREUM_CHAIN_ID, weth_abi, weth_bin)
        mock_swap_pool = _deploy_contract(
            w3,
            admin,
            _ETHEREUM_CHAIN_ID,
            pool_abi,
            pool_bin,
            mock_weth.address,
            mock_reth.address,
            swap_discount_price_wei,
        )
        mock_flash_lender = _deploy_contract(
            w3, admin, _ETHEREUM_CHAIN_ID, lender_abi, lender_bin, mock_weth.address
        )

        executor = _deploy_contract(
            w3,
            admin,
            _ETHEREUM_CHAIN_ID,
            exec_abi,
            exec_bin,
            mock_reth.address,
            admin.address,
            guardian.address,
            treasury.address,
            revenue_sink.address,
        )
        comparator = _deploy_contract(
            w3,
            admin,
            _ETHEREUM_CHAIN_ID,
            comp_abi,
            comp_bin,
            mock_reth.address,
            mock_weth.address,
            mock_swap_pool.address,
            mock_flash_lender.address,
        )

        _call_fn(
            w3, admin, _ETHEREUM_CHAIN_ID, executor.functions.setOperator(operator.address, True)
        )
        for mp in (minipool_1, minipool_2):
            _call_fn(
                w3,
                admin,
                _ETHEREUM_CHAIN_ID,
                executor.functions.setApprovedMinipool(mp.address, True),
            )

        # Seed steady-state liquidity and warm the 1 wei dust sentinel.
        _seed_reth_balance(
            w3, admin, _ETHEREUM_CHAIN_ID, mock_reth, executor.address, 10 * _E18 + 1
        )
        _seed_reth_balance(
            w3, admin, _ETHEREUM_CHAIN_ID, mock_reth, mock_swap_pool.address, 10 * _E18 + 1
        )
        _call_fn(
            w3,
            admin,
            _ETHEREUM_CHAIN_ID,
            mock_weth.functions.deposit(),
            value=10 * _E18,
        )
        _call_fn(
            w3,
            admin,
            _ETHEREUM_CHAIN_ID,
            mock_weth.functions.transfer(mock_flash_lender.address, 10 * _E18),
        )

        burn_amount_wei = 52_680_000_000_000_000  # 0.05268 rETH
        min_eth_out_wei = (burn_amount_wei * exchange_rate_wei) // _E18
        flash_weth_wei = (burn_amount_wei * swap_discount_price_wei) // _E18
        latest_block = w3.eth.get_block("latest")
        block_ts = int(latest_block["timestamp"])

        exec_fn_inputs = [
            inp["type"]
            for item in exec_abi
            if item.get("type") == "function" and item.get("name") == "executeInventoryBurn"
            for inp in item.get("inputs", [])
        ]
        if exec_fn_inputs != ["tuple"]:
            return {
                "status": "skipped",
                "reason": f"unexpected executeInventoryBurn ABI signature: {exec_fn_inputs}",
            }

        warm_tx = (
            1,
            block_ts + 600,
            1,
            1,
            0,
            0,
            0,
            [],
        )
        warm_rcpt = _call_fn(
            w3,
            operator,
            _ETHEREUM_CHAIN_ID,
            executor.functions.executeInventoryBurn(warm_tx),
            allow_revert=True,
        )
        if warm_rcpt["status"] != 1:
            return {
                "status": "skipped",
                "reason": (
                    "warm call reverted under tentative MockRocketTokenRETH/intent field order; "
                    "align field mapping once inventory-executor posts exact struct layout"
                ),
                "warm_tx_status": int(warm_rcpt["status"]),
                "warm_gas_used": int(warm_rcpt["gasUsed"]),
            }

        comp_fn = _find_comparator_burn_fn(
            comparator, ("executeAtomicBurn", "executePureAtomicBurn", "burnAtomic")
        )
        # Warm comparator pool/flash-lender slots so 0d vs 1d vs 2d are apples-to-apples warm.
        if comp_fn is not None:
            _call_fn(
                w3,
                operator,
                _ETHEREUM_CHAIN_ID,
                comp_fn(10**15, 0, 0, []),
                allow_revert=True,
            )
        early_abort_topic = _event_topic0_by_name(exec_abi, "EarlyAborted")
        measurements: list[dict[str, Any]] = []
        minipool_lists = ([], [minipool_1.address], [minipool_1.address, minipool_2.address])
        coinbase_total_delta_wei = 0
        accounting_residual_total_wei = 0
        bribe_wei = 500_000_000_000_000  # 0.0005 ETH

        for idx, minipools in enumerate(minipool_lists):
            for mp in (minipool_1, minipool_2):
                _call_fn(
                    w3,
                    admin,
                    _ETHEREUM_CHAIN_ID,
                    mp.functions.setRewardBalance(10**17),
                )
            latest_block = w3.eth.get_block("latest")
            coinbase_addr = Web3.to_checksum_address(latest_block["miner"])
            cb_before = int(w3.eth.get_balance(coinbase_addr))
            op_before = int(w3.eth.get_balance(operator.address))
            sink_before = int(w3.eth.get_balance(revenue_sink.address))
            exec_reth_before = int(mock_reth.functions.balanceOf(executor.address).call())

            intent = (
                100 + idx,
                int(latest_block["timestamp"]) + 600,
                burn_amount_wei,
                burn_amount_wei,
                min_eth_out_wei,
                bribe_wei,
                1,
                minipools,
            )
            inv_rcpt = _call_fn(
                w3, operator, _ETHEREUM_CHAIN_ID, executor.functions.executeInventoryBurn(intent)
            )
            inv_gas = int(inv_rcpt["gasUsed"])
            eff_price = int(inv_rcpt.get("effectiveGasPrice", 0))
            cb_after = int(w3.eth.get_balance(coinbase_addr))
            op_after = int(w3.eth.get_balance(operator.address))
            sink_after = int(w3.eth.get_balance(revenue_sink.address))
            exec_reth_after = int(mock_reth.functions.balanceOf(executor.address).call())

            expected_gas_fee = inv_gas * eff_price
            op_residual = (op_before - op_after) - expected_gas_fee
            cb_delta = cb_after - cb_before
            coinbase_total_delta_wei += cb_delta
            accounting_residual_total_wei += abs(op_residual)

            atomic_gas: int | None = None
            if comp_fn is not None:
                comp_rcpt = _call_fn(
                    w3,
                    operator,
                    _ETHEREUM_CHAIN_ID,
                    comp_fn(flash_weth_wei, min_eth_out_wei - 10**15, bribe_wei, minipools),
                    allow_revert=True,
                )
                if comp_rcpt["status"] == 1:
                    atomic_gas = int(comp_rcpt["gasUsed"])

            measurements.append(
                {
                    "minipool_count": len(minipools),
                    "inventory_gas_used": inv_gas,
                    "atomic_gas_used": atomic_gas,
                    "gas_saved": None if atomic_gas is None else atomic_gas - inv_gas,
                    "coinbase_delta_wei": str(cb_delta),
                    "operator_residual_wei": str(op_residual),
                    "revenue_sink_delta_wei": str(sink_after - sink_before),
                    "executor_reth_burned_wei": str(exec_reth_before - exec_reth_after),
                }
            )

        # Record EarlyAborted gas by draining collateral below minRethBurn requirement.
        _set_balance(w3, mock_reth.address, 0)
        abort_block = w3.eth.get_block("latest")
        abort_intent = (
            999,
            int(abort_block["timestamp"]) + 600,
            burn_amount_wei,
            burn_amount_wei,
            min_eth_out_wei,
            0,
            0,
            [],
        )
        abort_rcpt = _call_fn(
            w3,
            operator,
            _ETHEREUM_CHAIN_ID,
            executor.functions.executeInventoryBurn(abort_intent),
            allow_revert=True,
        )
        has_early_aborted = early_abort_topic is not None and any(
            log["topics"] and ("0x" + bytes(log["topics"][0]).hex()) == early_abort_topic
            for log in abort_rcpt["logs"]
        )

        return {
            "status": "ok",
            "anvil_backend": backend,
            "chain_id": _ETHEREUM_CHAIN_ID,
            "hardfork": "cancun",
            "executor_address": normalize_address(executor.address),
            "comparator_address": normalize_address(comparator.address),
            "warm_sentinel_gas_used": int(warm_rcpt["gasUsed"]),
            "measurements": measurements,
            "early_abort": {
                "tx_status": int(abort_rcpt["status"]),
                "gas_used": int(abort_rcpt["gasUsed"]),
                "early_aborted_event": has_early_aborted,
            },
            "coinbase_total_delta_wei": str(coinbase_total_delta_wei),
            "total_accounting_residual_wei": str(accounting_residual_total_wei),
            "zero_wei_residual": accounting_residual_total_wei == 0,
        }
    finally:
        _stop_anvil(proc, container_name)


def _default_http_post(url: str, body: bytes) -> tuple[int, bytes]:
    with httpx.Client(timeout=10.0, follow_redirects=False) as client:
        resp = client.post(
            url,
            content=body,
            headers={"content-type": "application/json"},
        )
        return resp.status_code, resp.content


class PublicNodeReadOnlyClient:
    """Bounded read-only JSON-RPC client (<= 20 free POST requests, stop on 429/error)."""

    def __init__(
        self,
        rpc_url: str = _DEFAULT_PUBLICNODE_RPC,
        *,
        max_requests: int = _MAX_FREE_RPC_REQUESTS,
        http_post: Callable[[str, bytes], tuple[int, bytes]] | None = None,
    ) -> None:
        if not rpc_url.startswith("https://"):
            raise ValueError("public forensics RPC URL must use https://")
        if "@" in rpc_url or "?" in rpc_url or "#" in rpc_url:
            raise ValueError("public forensics RPC URL must not contain userinfo, query, or hash")
        if type(max_requests) is not int or max_requests <= 0 or max_requests > 20:
            raise ValueError("max_requests must be an integer in [1, 20]")
        self.rpc_url = rpc_url
        self.max_requests = max_requests
        self._http_post = http_post or _default_http_post
        self.requests_used = 0
        self.evidence_log: list[dict[str, Any]] = []

    def call(self, method: str, params: list[Any]) -> Any:
        if self.requests_used >= self.max_requests:
            raise RpcBudgetExceededError(
                f"refusing {method}: free request budget ({self.max_requests}) exhausted"
            )
        req_id = self.requests_used + 1
        # Reserve request slot before I/O (including failed calls).
        self.requests_used += 1
        payload = canonical_json(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        )
        req_hash = sha256_hex(payload)
        status_code, raw_bytes = self._http_post(self.rpc_url, payload)
        resp_hash = sha256_hex(raw_bytes)
        self.evidence_log.append(
            {
                "id": req_id,
                "method": method,
                "status_code": status_code,
                "request_sha256": req_hash,
                "response_sha256": resp_hash,
            }
        )
        if status_code == 429:
            raise RpcRateLimitedError(f"HTTP 429 on {method}; stopping immediately")
        if status_code != 200:
            raise RpcForensicsError(f"HTTP {status_code} on {method}")
        try:
            decoded = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RpcForensicsError(f"invalid JSON response on {method}") from exc
        if not isinstance(decoded, dict):
            raise RpcForensicsError(f"non-object JSON-RPC response on {method}")
        if "error" in decoded and decoded["error"] is not None:
            raise RpcForensicsError(f"JSON-RPC error on {method}: {decoded['error']!r}")
        if "result" not in decoded:
            raise RpcForensicsError(f"missing result on {method}")
        return decoded["result"]


def parse_slot0_and_spread(
    slot0_hex: str,
    exchange_rate_wei: int,
    *,
    fee_pips: int | None = None,
) -> dict[str, Any]:
    """Decode Uniswap V3 `slot0()` and compute integer rETH/WETH burn spread vs exchange rate."""
    _require_nonneg_int(exchange_rate_wei, "exchange_rate_wei")
    if exchange_rate_wei == 0:
        raise ValueError("exchange_rate_wei must be positive")
    raw = _hex_to_bytes(slot0_hex, "slot0")
    if len(raw) < 64:
        raise RpcForensicsError(f"slot0 response too short: {len(raw)} bytes")
    if len(raw) >= 224:
        sqrt_price_x96, tick, *_rest = decode(
            ["uint160", "int24", "uint16", "uint16", "uint16", "uint8", "bool"],
            raw[:224],
        )
    else:
        sqrt_price_x96, tick = decode(["uint160", "int24"], raw[:64])
    sqrt_price_int = int(sqrt_price_x96)
    if sqrt_price_int <= 0:
        raise RpcForensicsError("pool sqrtPriceX96 must be positive")
    # rETH (0xae78...) < WETH (0xc02a...), so token0=rETH and token1=WETH.
    pool_rate_wei = (sqrt_price_int * sqrt_price_int * _E18) >> 192
    diff_wei = exchange_rate_wei - pool_rate_wei
    spread_bps = (diff_wei * 10_000) // exchange_rate_wei
    spread_pips = (diff_wei * 1_000_000) // exchange_rate_wei
    return {
        "sqrt_price_x96": str(sqrt_price_int),
        "tick": int(tick),
        "fee_pips": fee_pips,
        "pool_rate_wei": str(pool_rate_wei),
        "pool_rate_display": _format_e18(pool_rate_wei),
        "burn_spread_bps": int(spread_bps),
        "burn_spread_pips": int(spread_pips),
    }


def parse_tokens_burned_logs(
    logs: list[dict[str, Any]],
    *,
    expected_address: str = ROCKET_TOKEN_RETH_ADDRESS,
    tracked_burner: str = TRACKED_BURNER_ADDRESS,
) -> dict[str, Any]:
    """Decode and aggregate RocketTokenRETH `TokensBurned` logs deterministically."""
    if not isinstance(logs, list):
        raise RpcForensicsError("eth_getLogs result must be a list")
    target = normalize_address(expected_address)
    tracked = normalize_address(tracked_burner)
    total_reth_wei = 0
    total_eth_wei = 0
    by_burner: dict[str, list[int]] = {}
    burn_count = 0

    for entry in logs:
        if not isinstance(entry, dict):
            raise RpcForensicsError("malformed log entry")
        addr = normalize_address(str(entry.get("address", "")))
        topics = entry.get("topics")
        if addr != target or not isinstance(topics, list) or len(topics) < 2:
            continue
        if str(topics[0]).lower() != TOKENS_BURNED_TOPIC0:
            continue
        burner_word = _hex_to_bytes(topics[1], "TokensBurned.from")
        if len(burner_word) != 32 or burner_word[:12] != b"\x00" * 12:
            raise RpcForensicsError("invalid indexed burner topic")
        burner = "0x" + burner_word[12:].hex()
        data = _hex_to_bytes(entry.get("data", ""), "TokensBurned.data")
        if len(data) != 96:
            raise RpcForensicsError(f"unexpected TokensBurned data length: {len(data)}")
        reth_amount, eth_amount, _burn_time = decode(["uint256", "uint256", "uint256"], data)
        reth_wei = int(reth_amount)
        eth_wei = int(eth_amount)
        total_reth_wei += reth_wei
        total_eth_wei += eth_wei
        burn_count += 1
        stats = by_burner.get(burner)
        if stats is None:
            by_burner[burner] = [1, reth_wei, eth_wei]
        else:
            stats[0] += 1
            stats[1] += reth_wei
            stats[2] += eth_wei

    ranked = sorted(
        by_burner.items(),
        key=lambda item: (-item[1][1], -item[1][0], item[0]),
    )
    top_burners = [
        {
            "address": addr,
            "burn_count": stats[0],
            "total_reth_wei": str(stats[1]),
            "total_eth_wei": str(stats[2]),
            "is_tracked_burner": addr == tracked,
        }
        for addr, stats in ranked[:10]
    ]
    tracked_stats = by_burner.get(tracked)
    return {
        "burn_count": burn_count,
        "total_reth_burned_wei": str(total_reth_wei),
        "total_eth_redeemed_wei": str(total_eth_wei),
        "unique_burners": len(by_burner),
        "top_burners": top_burners,
        "tracked_burner_seen": tracked_stats is not None,
        "tracked_burner_burns": 0 if tracked_stats is None else tracked_stats[0],
        "tracked_burner_reth_wei": "0" if tracked_stats is None else str(tracked_stats[1]),
    }


def _evaluate_live_regime(
    *,
    base_fee_wei: int,
    exchange_rate_wei: int,
    pool_rate_wei: int,
    fee_pips: int,
    tracked_reth_wei: int,
    tracked_eth_wei: int,
) -> dict[str, Any]:
    mod = _load_inventory_regime_module()
    if mod is None:
        return {
            "status": "skipped",
            "reason": "oasis_agent.fastpath.inventory_regime is not yet available",
        }
    gas_profile, policy, _default_inv, _rate = _build_default_regime_inputs(mod)
    opp = mod.RethBurnOpportunity(
        chain_id=_ETHEREUM_CHAIN_ID,
        block_number=0,
        base_fee_wei=base_fee_wei,
        minipool_count=0,
        reth_burn_amount_wei=52_680_000_000_000_000,
        protocol_exchange_rate_wad=exchange_rate_wei,
        secondary_dex_rate_wad=pool_rate_wei,
        eth_price_usd_micros=3_000_000_000,
    )
    live_inv = mod.InventoryState(
        reth_balance_wei=tracked_reth_wei,
        eth_balance_wei=tracked_eth_wei,
    )
    decision = mod.evaluate_inventory_vs_atomic_regime(
        opp,
        live_inv,
        policy,
        gas_profile=gas_profile,
    )
    return {"status": "ok", "decision": _json_safe(decision)}


def parse_live_forensics_payloads(
    *,
    block: dict[str, Any],
    exchange_rate_hex: str,
    reth_contract_eth_hex: str,
    pool_a_slot0_hex: str,
    pool_a_fee_hex: str,
    pool_b_slot0_hex: str,
    pool_b_fee_hex: str,
    logs: list[dict[str, Any]],
    tracked_reth_hex: str,
    tracked_eth_hex: str,
    source: str,
    requests_used: int,
    evidence_log: list[dict[str, Any]],
) -> dict[str, Any]:
    """Parse raw Ethereum mainnet JSON-RPC payloads into a structured forensics snapshot."""
    if not isinstance(block, dict):
        raise RpcForensicsError("eth_getBlockByNumber result must be an object")
    block_number = _parse_hex_quantity(block.get("number"), "block.number")
    block_hash = str(block.get("hash", "")).lower()
    if len(block_hash) != 66 or not block_hash.startswith("0x"):
        raise RpcForensicsError(f"invalid block.hash: {block_hash!r}")
    block_timestamp = _parse_hex_quantity(block.get("timestamp"), "block.timestamp")
    base_fee_wei = _parse_hex_quantity(block.get("baseFeePerGas"), "block.baseFeePerGas")

    exchange_rate_wei = _parse_hex_quantity(exchange_rate_hex, "getExchangeRate")
    reth_contract_eth_wei = _parse_hex_quantity(reth_contract_eth_hex, "reth.eth_balance")
    fee_a_pips = _parse_hex_quantity(pool_a_fee_hex, "pool_a.fee")
    fee_b_pips = _parse_hex_quantity(pool_b_fee_hex, "pool_b.fee")
    pool_a = parse_slot0_and_spread(pool_a_slot0_hex, exchange_rate_wei, fee_pips=fee_a_pips)
    pool_b = parse_slot0_and_spread(pool_b_slot0_hex, exchange_rate_wei, fee_pips=fee_b_pips)

    burns = parse_tokens_burned_logs(logs)
    tracked_reth_wei = _parse_hex_quantity(tracked_reth_hex, "tracked_burner.reth")
    tracked_eth_wei = _parse_hex_quantity(tracked_eth_hex, "tracked_burner.eth")

    best_pool = max(
        (pool_a, pool_b),
        key=lambda p: p["burn_spread_pips"] - (p["fee_pips"] or 0),
    )
    regime_eval = _evaluate_live_regime(
        base_fee_wei=base_fee_wei,
        exchange_rate_wei=exchange_rate_wei,
        pool_rate_wei=int(best_pool["pool_rate_wei"]),
        fee_pips=int(best_pool["fee_pips"] or 0),
        tracked_reth_wei=tracked_reth_wei,
        tracked_eth_wei=tracked_eth_wei,
    )

    return {
        "status": "ok",
        "source": source,
        "chain_id": _ETHEREUM_CHAIN_ID,
        "retrieved_at": datetime.now(UTC).isoformat(),
        "rpc_cost_usd": "0",
        "requests_used": requests_used,
        "block_number": block_number,
        "block_hash": block_hash,
        "block_timestamp": block_timestamp,
        "base_fee_wei": str(base_fee_wei),
        "base_fee_gwei": _format_wei_gwei(base_fee_wei),
        "lookback_blocks": _LOOKBACK_BLOCKS,
        "from_block": max(0, block_number - _LOOKBACK_BLOCKS + 1),
        "rocket_token_reth": {
            "address": ROCKET_TOKEN_RETH_ADDRESS,
            "exchange_rate_wei": str(exchange_rate_wei),
            "exchange_rate_display": _format_e18(exchange_rate_wei),
            "eth_balance_wei": str(reth_contract_eth_wei),
            "eth_balance_display": _format_e18(reth_contract_eth_wei),
        },
        "pools": {
            UNIV3_RETH_WETH_POOL_A: pool_a,
            UNIV3_RETH_WETH_POOL_B: pool_b,
        },
        "tokens_burned": burns,
        "tracked_burner": {
            "address": TRACKED_BURNER_ADDRESS,
            "reth_balance_wei": str(tracked_reth_wei),
            "reth_balance_display": _format_e18(tracked_reth_wei),
            "eth_balance_wei": str(tracked_eth_wei),
            "eth_balance_display": _format_e18(tracked_eth_wei),
        },
        "regime_evaluation": regime_eval,
        "evidence": evidence_log,
    }


def run_live_eth_forensics(
    *,
    rpc_url: str = _DEFAULT_PUBLICNODE_RPC,
    http_post: Callable[[str, bytes], tuple[int, bytes]] | None = None,
) -> dict[str, Any]:
    """Fetch bounded read-only Ethereum mainnet forensics snapshot (<= 20 free POSTs, USD 0)."""
    client = PublicNodeReadOnlyClient(
        rpc_url=rpc_url,
        max_requests=_MAX_FREE_RPC_REQUESTS,
        http_post=http_post,
    )
    try:
        block = client.call("eth_getBlockByNumber", ["latest", False])
        if not isinstance(block, dict):
            raise RpcForensicsError("eth_getBlockByNumber returned non-object")
        block_number = _parse_hex_quantity(block.get("number"), "block.number")
        block_tag = hex(block_number)
        from_tag = hex(max(0, block_number - _LOOKBACK_BLOCKS + 1))

        exchange_rate_hex = client.call(
            "eth_call",
            [{"to": ROCKET_TOKEN_RETH_ADDRESS, "data": SELECTOR_GET_EXCHANGE_RATE}, block_tag],
        )
        reth_eth_hex = client.call("eth_getBalance", [ROCKET_TOKEN_RETH_ADDRESS, block_tag])
        pool_a_slot0 = client.call(
            "eth_call",
            [{"to": UNIV3_RETH_WETH_POOL_A, "data": SELECTOR_SLOT0}, block_tag],
        )
        pool_a_fee = client.call(
            "eth_call",
            [{"to": UNIV3_RETH_WETH_POOL_A, "data": SELECTOR_FEE}, block_tag],
        )
        pool_b_slot0 = client.call(
            "eth_call",
            [{"to": UNIV3_RETH_WETH_POOL_B, "data": SELECTOR_SLOT0}, block_tag],
        )
        pool_b_fee = client.call(
            "eth_call",
            [{"to": UNIV3_RETH_WETH_POOL_B, "data": SELECTOR_FEE}, block_tag],
        )
        logs = client.call(
            "eth_getLogs",
            [
                {
                    "address": ROCKET_TOKEN_RETH_ADDRESS,
                    "topics": [TOKENS_BURNED_TOPIC0],
                    "fromBlock": from_tag,
                    "toBlock": block_tag,
                }
            ],
        )
        tracked_reth_hex = client.call(
            "eth_call",
            [
                {
                    "to": ROCKET_TOKEN_RETH_ADDRESS,
                    "data": _encode_balance_of_calldata(TRACKED_BURNER_ADDRESS),
                },
                block_tag,
            ],
        )
        tracked_eth_hex = client.call("eth_getBalance", [TRACKED_BURNER_ADDRESS, block_tag])

        return parse_live_forensics_payloads(
            block=block,
            exchange_rate_hex=str(exchange_rate_hex),
            reth_contract_eth_hex=str(reth_eth_hex),
            pool_a_slot0_hex=str(pool_a_slot0),
            pool_a_fee_hex=str(pool_a_fee),
            pool_b_slot0_hex=str(pool_b_slot0),
            pool_b_fee_hex=str(pool_b_fee),
            logs=logs,
            tracked_reth_hex=str(tracked_reth_hex),
            tracked_eth_hex=str(tracked_eth_hex),
            source=rpc_url,
            requests_used=client.requests_used,
            evidence_log=client.evidence_log,
        )
    except (RpcForensicsError, httpx.HTTPError, ValueError) as exc:
        return {
            "status": "error",
            "source": rpc_url,
            "chain_id": _ETHEREUM_CHAIN_ID,
            "rpc_cost_usd": "0",
            "requests_used": client.requests_used,
            "error_type": type(exc).__name__,
            "error": str(exc),
            "evidence": client.evidence_log,
        }


def run_benchmark(
    *,
    out_path: Path,
    anvil_backend: str = "auto",
    docker_image: str = _DEFAULT_DOCKER_IMAGE,
    artifacts_dir: Path = _DEFAULT_ARTIFACTS_DIR,
    live_eth_forensics: bool = False,
) -> dict[str, Any]:
    """Run requested benchmark sections and write deterministic JSON report."""
    backend = resolve_anvil_backend(anvil_backend)
    regime_sweep = run_regime_sweep()
    anvil_result: dict[str, Any]
    if backend == "none":
        anvil_result = {"status": "skipped", "reason": "disabled via --anvil-backend none"}
    else:
        anvil_result = run_anvil_gas_benchmark(
            backend=backend,
            docker_image=docker_image,
            artifacts_dir=artifacts_dir,
        )
    forensics_result: dict[str, Any]
    if live_eth_forensics:
        forensics_result = run_live_eth_forensics()
    else:
        forensics_result = {"status": "skipped", "reason": "not requested (--live-eth-forensics)"}

    report_body: dict[str, Any] = {
        "schema": _SCHEMA,
        "execution_eligible": False,
        "release_permitted": False,
        "chain_id": _ETHEREUM_CHAIN_ID,
        "anvil_backend": backend,
        "regime_sweep": regime_sweep,
        "anvil_gas_benchmark": anvil_result,
        "live_eth_forensics": forensics_result,
    }
    report_body["report_sha256"] = sha256_hex(canonical_json(report_body))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(canonical_json(report_body))
    return report_body


def build_arg_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for the inventory vs. atomic benchmark."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--anvil-backend",
        choices=("auto", "native", "docker", "none"),
        default="auto",
    )
    parser.add_argument("--docker-image", type=str, default=_DEFAULT_DOCKER_IMAGE)
    parser.add_argument("--artifacts-dir", type=Path, default=_DEFAULT_ARTIFACTS_DIR)
    parser.add_argument("--live-eth-forensics", action="store_true", default=False)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    out_path = args.out if args.out.is_absolute() else _REPO_ROOT / args.out
    report = run_benchmark(
        out_path=out_path,
        anvil_backend=args.anvil_backend,
        docker_image=args.docker_image,
        artifacts_dir=args.artifacts_dir,
        live_eth_forensics=args.live_eth_forensics,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
