#!/usr/bin/env python3
"""Offline P0-P6 MEV upgrade benchmark, differential parity check, and optional local Anvil E2E.

Zero mainnet RPC requests, zero .env / wallet key access, USD 0 spend.
Every report strictly carries `execution_eligible = False` and `release_permitted = False`.
"""

import argparse
import hashlib
import json
import socket
import subprocess
import time
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from eth_abi.abi import decode
from eth_account import Account
from eth_hash.auto import keccak
from web3 import Web3
from web3.types import TxReceipt

from oasis_agent.execution.atomic_bundle import PrecheckGuardSpec, SwapLegSpec
from oasis_agent.execution.batch_bundle import (
    BATCH_EXECUTED_TOPIC0,
    EARLY_ABORTED_TOPIC0,
    EXECUTE_BATCH_SELECTOR,
    BaseValidityPredicate,
    BatchCycleIntent,
    CycleSpec,
    encode_execute_batch_calldata,
)
from oasis_agent.fastpath.bridge import FastpathBridge
from oasis_agent.fastpath.combo_optimizer import (
    ComboBatchReport,
    ComboOptimizeOptions,
    ComboRouteInput,
    ComboRouteStep,
    optimize_combo_routes_native,
    optimize_megapack,
    simulate_route_batch_native,
    simulate_route_batch_reference,
)
from oasis_agent.fastpath.conflict_graph import analyze_retained_base_w3000_conflicts
from oasis_agent.fastpath.dual_path_engine import MarketStateSnapshot
from oasis_agent.fastpath.lifecycle_model import analyze_retained_base_w3000_lifecycle
from oasis_agent.fastpath.mev_pipeline import MevPipelineConfig, MevShadowPipeline
from oasis_agent.fastpath.numeraire import (
    BASE_CHAIN_ID,
    NumerairePriceBook,
    NumeraireRate,
    audit_w3000_numeraire_inversions,
)
from oasis_agent.fastpath.pga_bidder import (
    PgaBidPolicy,
    calibrate_pga_ladder_from_w3000,
    select_optimal_pga_bid,
)
from oasis_agent.fastpath.pool_graph import CycleCandidate, CycleHop, PoolKind, PoolNode
from oasis_agent.fastpath.resident_graph import GraphBlock, ResidentPoolGraph
from oasis_agent.risk.revert_budget import (
    AttemptOutcome,
    ReceiptClassificationInput,
    ReceiptLog,
    RollingRevertBudgetPolicy,
    RollingRevertBudgetTracker,
    classify_execution_receipt,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_PROBE = Path("reports/research/base-log-probe-w3000-20261129/summary.json")
_DEFAULT_CHILD_FILLS = Path("reports/research/base-child-fills-w3000-20261129/summary.json")
_DEFAULT_OUTPUT = Path("reports/research/mev-p0-p6-upgrade-20261223/summary.json")

_TOK_A = "0x000000000000000000000000000000000000000a"
_TOK_B = "0x000000000000000000000000000000000000000b"
_TOK_C = "0x000000000000000000000000000000000000000c"
_POOL_1 = "0x0000000000000000000000000000000000000101"
_POOL_2 = "0x0000000000000000000000000000000000000102"
_POOL_3 = "0x0000000000000000000000000000000000000103"
_POOL_4 = "0x0000000000000000000000000000000000000104"
_POOL_5 = "0x0000000000000000000000000000000000000105"
_INITIAL_SQRT_PRICE = 1 << 96
_E18 = 10**18


def _nearest_rank_us(samples_ns: Sequence[int], percentile: int) -> int:
    if not samples_ns:
        return 0
    ordered = sorted(samples_ns)
    idx = (len(ordered) * percentile + 99) // 100 - 1
    clamped = max(0, min(idx, len(ordered) - 1))
    return ordered[clamped] // 1_000


def _batch_outcomes_exact_equal(native: ComboBatchReport, ref: ComboBatchReport) -> bool:
    if (
        native.ordered_executed_count != ref.ordered_executed_count
        or native.warm_pools_reused_total != ref.warm_pools_reused_total
        or len(native.ordered_outcomes) != len(ref.ordered_outcomes)
        or len(native.independent_outcomes) != len(ref.independent_outcomes)
    ):
        return False
    for n_list, r_list in (
        (native.ordered_outcomes, ref.ordered_outcomes),
        (native.independent_outcomes, ref.independent_outcomes),
    ):
        for n_out, r_out in zip(n_list, r_list, strict=True):
            if (
                n_out.route_id != r_out.route_id
                or n_out.status != r_out.status
                or n_out.amount_in != r_out.amount_in
                or n_out.amount_out != r_out.amount_out
                or n_out.gross_profit_signed != r_out.gross_profit_signed
                or n_out.effective_cost != r_out.effective_cost
                or n_out.net_profit_signed != r_out.net_profit_signed
                or n_out.failure_hop != r_out.failure_hop
                or n_out.cold_pools_touched != r_out.cold_pools_touched
                or n_out.warm_pools_reused != r_out.warm_pools_reused
                or n_out.hops != r_out.hops
            ):
                return False
    expected_ord = sum(
        o.net_profit_signed for o in ref.ordered_outcomes if o.status in ("executed", "reverted")
    )
    expected_ind = sum(
        o.net_profit_signed
        for o in ref.independent_outcomes
        if o.status in ("executed", "reverted")
    )
    return (
        native.ordered_total_net_signed == expected_ord
        and native.independent_total_net_signed == expected_ind
    )


def _build_benchmark_fixture() -> tuple[tuple[PoolNode, ...], tuple[ComboRouteInput, ...]]:
    """Build a 6-route single-component V2 + AerodromeStable fixture for FFI benchmarking."""
    pools = (
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_POOL_1,
            kind=PoolKind.V2,
            token0=_TOK_A,
            token1=_TOK_B,
            decimals0=18,
            decimals1=18,
            fee_pips=1000,
            reserve0=100 * _E18,
            reserve1=160 * _E18,
        ),
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_POOL_2,
            kind=PoolKind.V2,
            token0=_TOK_A,
            token1=_TOK_B,
            decimals0=18,
            decimals1=18,
            fee_pips=1000,
            reserve0=120 * _E18,
            reserve1=120 * _E18,
        ),
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_POOL_3,
            kind=PoolKind.V2,
            token0=_TOK_A,
            token1=_TOK_B,
            decimals0=18,
            decimals1=18,
            fee_pips=2500,
            reserve0=95 * _E18,
            reserve1=145 * _E18,
        ),
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_POOL_4,
            kind=PoolKind.AERODROME_STABLE,
            token0=_TOK_B,
            token1=_TOK_C,
            decimals0=18,
            decimals1=6,
            fee_pips=400,
            reserve0=500_000 * _E18,
            reserve1=510_000 * 10**6,
        ),
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_POOL_5,
            kind=PoolKind.AERODROME_STABLE,
            token0=_TOK_A,
            token1=_TOK_C,
            decimals0=18,
            decimals1=6,
            fee_pips=400,
            reserve0=500_000 * _E18,
            reserve1=500_000 * 10**6,
        ),
    )
    common = {
        "anchor_token": _TOK_A,
        "gas_cost_in_anchor": 10**15,
        "failure_cost_in_anchor": 10**14,
        "min_net_in_anchor": 1,
        "warm_pool_discount_in_anchor": 2 * 10**14,
        "base_tx_amortization_in_anchor": 5 * 10**14,
        "estimated_gas_limit": 200_000,
    }
    routes = (
        ComboRouteInput(
            route_id="r1_fwd_12",
            steps=(
                ComboRouteStep(BASE_CHAIN_ID, _POOL_1, _TOK_A),
                ComboRouteStep(BASE_CHAIN_ID, _POOL_2, _TOK_B),
            ),
            amount_in=15 * _E18,
            **common,
        ),
        ComboRouteInput(
            route_id="r2_rev_21_rescue",
            steps=(
                ComboRouteStep(BASE_CHAIN_ID, _POOL_2, _TOK_A),
                ComboRouteStep(BASE_CHAIN_ID, _POOL_1, _TOK_B),
            ),
            amount_in=1 * _E18,
            **common,
        ),
        ComboRouteInput(
            route_id="r3_fwd_32",
            steps=(
                ComboRouteStep(BASE_CHAIN_ID, _POOL_3, _TOK_A),
                ComboRouteStep(BASE_CHAIN_ID, _POOL_2, _TOK_B),
            ),
            amount_in=5 * _E18,
            **common,
        ),
        ComboRouteInput(
            route_id="r4_fwd_13",
            steps=(
                ComboRouteStep(BASE_CHAIN_ID, _POOL_1, _TOK_A),
                ComboRouteStep(BASE_CHAIN_ID, _POOL_3, _TOK_B),
            ),
            amount_in=2 * _E18,
            **common,
        ),
        ComboRouteInput(
            route_id="r5_mixed_stable",
            steps=(
                ComboRouteStep(BASE_CHAIN_ID, _POOL_1, _TOK_A),
                ComboRouteStep(BASE_CHAIN_ID, _POOL_4, _TOK_B),
                ComboRouteStep(BASE_CHAIN_ID, _POOL_5, _TOK_C),
            ),
            amount_in=1 * _E18,
            **common,
        ),
        ComboRouteInput(
            route_id="r6_rev_31",
            steps=(
                ComboRouteStep(BASE_CHAIN_ID, _POOL_3, _TOK_A),
                ComboRouteStep(BASE_CHAIN_ID, _POOL_1, _TOK_B),
            ),
            amount_in=1 * _E18,
            **common,
        ),
    )
    return pools, routes


def _run_ffi_differential_and_benchmark(iterations: int) -> dict[str, Any]:
    bridge = FastpathBridge()
    caps_res = bridge.eval_json({"cmd": "graph_session_capabilities"})
    caps = list(caps_res.get("capabilities", []))
    required = {"stateful_batch_simulation", "combo_route_optimization"}
    missing = sorted(required - set(caps))
    if missing:
        raise RuntimeError(f"native oasis-core missing required capabilities: {missing}")

    pools, routes = _build_benchmark_fixture()
    options = ComboOptimizeOptions(
        max_bundle_size=3,
        beam_width=8,
        max_evals=256,
        allow_conditional_negative_standalone=True,
        min_marginal_net=1,
    )

    # Exact 0-wei per-outcome batch simulation parity check.
    native_batch = simulate_route_batch_native(bridge, pools, routes)
    ref_batch = simulate_route_batch_reference(pools, routes)
    batch_zero_wei_diff = _batch_outcomes_exact_equal(native_batch, ref_batch)
    if not batch_zero_wei_diff:
        raise RuntimeError("Rust vs Python batch simulation diverged!")
    ind_total_diff = (
        native_batch.independent_total_net_signed - ref_batch.independent_total_net_signed
    )
    ord_total_diff = native_batch.ordered_total_net_signed - ref_batch.ordered_total_net_signed

    # Exact combo optimization parity check.
    native_combo = optimize_combo_routes_native(bridge, pools, routes, options)
    ref_combo = optimize_megapack(pools, routes, options)
    combo_report_equal = _batch_outcomes_exact_equal(
        native_combo.ordered_report, ref_combo.ordered_report
    )
    combo_parity = (
        native_combo.selected_route_ids == ref_combo.selected_route_ids
        and native_combo.best_standalone_net_signed == ref_combo.best_standalone_net_signed
        and native_combo.incremental_net_over_best_standalone
        == ref_combo.incremental_net_over_best_standalone
        and combo_report_equal
    )
    if not combo_parity:
        raise RuntimeError(
            f"Rust vs Python combo mismatch: native={native_combo.selected_route_ids} "
            f"ref={ref_combo.selected_route_ids}"
        )

    # Resident zero-copy FFI parity & latency benchmark (50 iters).
    block = GraphBlock(
        chain_id=BASE_CHAIN_ID,
        block_number=63_623_165,
        block_hash="0x" + "11" * 32,
        parent_hash="0x" + "00" * 31 + "01",
    )
    resident_wall_ns: list[int] = []
    resident_inner_ns: list[int] = []
    resident_pools = tuple(replace(p, block_number=block.block_number) for p in pools)
    with ResidentPoolGraph(block, resident_pools, bridge=bridge) as rg:
        res_batch = rg.simulate_batch(block, routes)
        resident_batch_parity = _batch_outcomes_exact_equal(res_batch, native_batch)
        res_combo_check = rg.optimize_combo(block, routes, options)
        resident_combo_parity = (
            res_combo_check.selected_route_ids == native_combo.selected_route_ids
            and res_combo_check.best_standalone_net_signed
            == native_combo.best_standalone_net_signed
            and res_combo_check.incremental_net_over_best_standalone
            == native_combo.incremental_net_over_best_standalone
            and _batch_outcomes_exact_equal(
                res_combo_check.ordered_report, native_combo.ordered_report
            )
        )
        if not resident_batch_parity or not resident_combo_parity:
            raise RuntimeError("ResidentPoolGraph batch/combo diverged from stateless native FFI!")
        # Warm up once, then measure.
        for _ in range(iterations):
            t2 = time.monotonic_ns()
            res_r = rg.optimize_combo(block, routes, options)
            resident_wall_ns.append(time.monotonic_ns() - t2)
            resident_inner_ns.append(res_r.elapsed_ns)

    # Warm up once, then measure iterations.
    rust_wall_ns: list[int] = []
    rust_inner_ns: list[int] = []
    py_wall_ns: list[int] = []
    for _ in range(iterations):
        t0 = time.monotonic_ns()
        res_n = optimize_combo_routes_native(bridge, pools, routes, options)
        rust_wall_ns.append(time.monotonic_ns() - t0)
        rust_inner_ns.append(res_n.elapsed_ns)

        t1 = time.monotonic_ns()
        optimize_megapack(pools, routes, options)
        py_wall_ns.append(time.monotonic_ns() - t1)

    return {
        "capabilities_verified": sorted(required),
        "lib_path": str(bridge.lib_path.name),
        "iterations": iterations,
        "route_count": len(routes),
        "pool_count": len(pools),
        "max_bundle_size": options.max_bundle_size,
        "zero_wei_batch_diff": batch_zero_wei_diff,
        "resident_batch_exact_parity": resident_batch_parity,
        "resident_combo_exact_parity": resident_combo_parity,
        "ordered_total_net_diff_wei": str(ord_total_diff),
        "independent_total_net_diff_wei": str(ind_total_diff),
        "combo_exact_parity": combo_parity,
        "selected_route_ids": list(native_combo.selected_route_ids),
        "best_standalone_route_id": native_combo.best_standalone_route_id,
        "best_standalone_net_signed": str(native_combo.best_standalone_net_signed),
        "combo_total_net_signed": str(native_combo.ordered_report.ordered_total_net_signed),
        "incremental_net_signed": str(native_combo.incremental_net_over_best_standalone),
        "evals_used_rust": native_combo.evals_used,
        "evals_used_python": ref_combo.evals_used,
        "resident_ffi_wall_latency_us": {
            "min_us": min(resident_wall_ns) // 1_000,
            "p50_us": _nearest_rank_us(resident_wall_ns, 50),
            "p95_us": _nearest_rank_us(resident_wall_ns, 95),
            "p99_us": _nearest_rank_us(resident_wall_ns, 99),
            "max_us": max(resident_wall_ns) // 1_000,
        },
        "resident_inner_latency_us": {
            "min_us": min(resident_inner_ns) // 1_000,
            "p50_us": _nearest_rank_us(resident_inner_ns, 50),
            "p95_us": _nearest_rank_us(resident_inner_ns, 95),
            "p99_us": _nearest_rank_us(resident_inner_ns, 99),
            "max_us": max(resident_inner_ns) // 1_000,
        },
        "rust_ffi_wall_latency_us": {
            "min_us": min(rust_wall_ns) // 1_000,
            "p50_us": _nearest_rank_us(rust_wall_ns, 50),
            "p95_us": _nearest_rank_us(rust_wall_ns, 95),
            "p99_us": _nearest_rank_us(rust_wall_ns, 99),
            "max_us": max(rust_wall_ns) // 1_000,
        },
        "rust_inner_latency_us": {
            "min_us": min(rust_inner_ns) // 1_000,
            "p50_us": _nearest_rank_us(rust_inner_ns, 50),
            "p95_us": _nearest_rank_us(rust_inner_ns, 95),
            "p99_us": _nearest_rank_us(rust_inner_ns, 99),
            "max_us": max(rust_inner_ns) // 1_000,
        },
        "python_ref_latency_us": {
            "min_us": min(py_wall_ns) // 1_000,
            "p50_us": _nearest_rank_us(py_wall_ns, 50),
            "p95_us": _nearest_rank_us(py_wall_ns, 95),
            "p99_us": _nearest_rank_us(py_wall_ns, 99),
            "max_us": max(py_wall_ns) // 1_000,
        },
    }


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _load_artifact(rel_path: str) -> tuple[list[dict[str, Any]], str]:
    artifact_path = _REPO_ROOT / "contracts" / "out" / rel_path
    if not artifact_path.is_file():
        raise FileNotFoundError(
            f"Foundry artifact missing at {artifact_path}; run `cd contracts && forge build`"
        )
    data = json.loads(artifact_path.read_text(encoding="utf-8"))
    abi = data["abi"]
    bytecode = data["bytecode"]["object"]
    if not isinstance(abi, list) or not isinstance(bytecode, str) or not bytecode.startswith("0x"):
        raise ValueError(f"malformed artifact at {artifact_path}")
    return abi, bytecode


def _send_signed_tx(w3: Web3, account: Any, tx_dict: dict[str, Any]) -> TxReceipt:
    nonce = w3.eth.get_transaction_count(account.address)
    tx: dict[str, Any] = {
        "chainId": BASE_CHAIN_ID,
        "nonce": nonce,
        "gasPrice": w3.eth.gas_price or 1_000_000_000,
        "gas": tx_dict.get("gas", 4_000_000),
        **{k: v for k, v in tx_dict.items() if k != "gas"},
    }
    signed = account.sign_transaction(tx)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=10)
    return receipt


def _deploy_contract(
    w3: Web3,
    account: Any,
    abi: list[dict[str, Any]],
    bytecode: str,
    *args: Any,
) -> Any:
    factory = w3.eth.contract(abi=abi, bytecode=bytecode)
    tx_data = factory.constructor(*args).build_transaction(
        {
            "chainId": BASE_CHAIN_ID,
            "nonce": w3.eth.get_transaction_count(account.address),
            "gasPrice": w3.eth.gas_price or 1_000_000_000,
            "gas": 5_000_000,
        }
    )
    receipt = _send_signed_tx(w3, account, tx_data)
    if receipt["status"] != 1 or not receipt.get("contractAddress"):
        raise RuntimeError(f"contract deployment failed: status={receipt['status']}")
    return w3.eth.contract(address=receipt["contractAddress"], abi=abi)


def _call_fn(w3: Web3, account: Any, contract_fn: Any, gas: int = 1_500_000) -> TxReceipt:
    tx_data = contract_fn.build_transaction(
        {
            "chainId": BASE_CHAIN_ID,
            "nonce": w3.eth.get_transaction_count(account.address),
            "gasPrice": w3.eth.gas_price or 1_000_000_000,
            "gas": gas,
        }
    )
    receipt = _send_signed_tx(w3, account, tx_data)
    if receipt["status"] != 1:
        raise RuntimeError(f"contract call reverted: status={receipt['status']}")
    return receipt


def _run_anvil_e2e() -> dict[str, Any]:
    port = _find_free_port()
    rpc_url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [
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
            str(BASE_CHAIN_ID),
            "--silent",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 5}))
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                stderr = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
                raise RuntimeError(f"anvil exited early: {stderr}")
            if w3.is_connected():
                break
            time.sleep(0.05)
        if not w3.is_connected():
            raise RuntimeError("timed out waiting for local ephemeral anvil")

        # Ephemeral runtime accounts (in memory only; never persisted or logged).
        owner = Account.create()
        operator = Account.create()
        guardian = Account.create()
        treasury = Account.create()
        revenue_sink = Account.create()

        for acct in (owner, operator):
            w3.provider.make_request("anvil_setBalance", [acct.address, hex(100 * _E18)])

        exec_abi, exec_bin = _load_artifact(
            "OasisBatchCycleExecutor.sol/OasisBatchCycleExecutor.json"
        )
        erc20_abi, erc20_bin = _load_artifact("OasisAtomicExecutor.t.sol/MockAtomicERC20.json")
        v2_abi, v2_bin = _load_artifact("OasisAtomicExecutor.t.sol/MockV2Pair.json")
        v3_abi, v3_bin = _load_artifact("OasisAtomicExecutor.t.sol/MockV3Pool.json")
        sv3_abi, sv3_bin = _load_artifact("OasisBatchCycleExecutor.t.sol/MockStatefulV3Pool.json")

        executor = _deploy_contract(
            w3,
            owner,
            exec_abi,
            exec_bin,
            owner.address,
            guardian.address,
            treasury.address,
            revenue_sink.address,
        )
        token_a = _deploy_contract(w3, owner, erc20_abi, erc20_bin, "Token A", "TKA")
        token_b = _deploy_contract(w3, owner, erc20_abi, erc20_bin, "Token B", "TKB")
        v3_pool = _deploy_contract(
            w3,
            owner,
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
        v2_pool = _deploy_contract(w3, owner, v2_abi, v2_bin, token_a.address, token_b.address, 30)
        stateful_1 = _deploy_contract(
            w3,
            owner,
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
            owner,
            sv3_abi,
            sv3_bin,
            token_a.address,
            token_b.address,
            10,
            120 * _E18,
            120 * _E18,
            _INITIAL_SQRT_PRICE,
        )

        # Fund pools and executor.
        _call_fn(w3, owner, token_a.functions.mint(v3_pool.address, 10_000 * _E18))
        _call_fn(w3, owner, token_b.functions.mint(v3_pool.address, 10_000 * _E18))
        _call_fn(w3, owner, token_a.functions.mint(v2_pool.address, 10_000 * _E18))
        _call_fn(w3, owner, token_b.functions.mint(v2_pool.address, 10_000 * _E18))
        _call_fn(w3, owner, v2_pool.functions.syncReserves())
        _call_fn(w3, owner, token_a.functions.mint(stateful_1.address, 100 * _E18))
        _call_fn(w3, owner, token_b.functions.mint(stateful_1.address, 160 * _E18))
        _call_fn(w3, owner, token_a.functions.mint(stateful_2.address, 120 * _E18))
        _call_fn(w3, owner, token_b.functions.mint(stateful_2.address, 120 * _E18))
        _call_fn(w3, owner, token_a.functions.mint(executor.address, 50 * _E18))

        # Configure allowlists and operator (PoolKind: UNISWAP_V2=1, UNISWAP_V3=2).
        _call_fn(w3, owner, executor.functions.setOperator(operator.address, True))
        _call_fn(w3, owner, executor.functions.setApprovedToken(token_a.address, True))
        _call_fn(w3, owner, executor.functions.setApprovedToken(token_b.address, True))
        _call_fn(w3, owner, executor.functions.setApprovedPool(v3_pool.address, 2))
        _call_fn(w3, owner, executor.functions.setApprovedPool(v2_pool.address, 1))
        _call_fn(w3, owner, executor.functions.setApprovedPool(stateful_1.address, 2))
        _call_fn(w3, owner, executor.functions.setApprovedPool(stateful_2.address, 2))

        runtime_code = bytes(w3.eth.get_code(executor.address))
        exec_code_hash = "0x" + keccak(runtime_code).hex()
        latest = w3.eth.get_block("latest")
        block_ts = int(latest["timestamp"])
        block_num = int(latest["number"])

        # --- Tx 1: Fast-path 1-cycle V3 -> V2 batch ---
        intent_fast = BatchCycleIntent(
            chain_id=BASE_CHAIN_ID,
            executor_address=executor.address,
            executor_code_hash=exec_code_hash,
            nonce=1,
            deadline=block_ts + 300,
            profit_token=token_a.address,
            min_net_profit=5 * 10**17,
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
            validity=BaseValidityPredicate(block_number_max=block_num + 20),
        )
        cd1, cd1_sha = encode_execute_batch_calldata(intent_fast)
        assert cd1[:4] == EXECUTE_BATCH_SELECTOR
        bal_before_1 = int(token_a.functions.balanceOf(executor.address).call())
        rcpt1 = _send_signed_tx(
            w3, operator, {"to": executor.address, "data": cd1, "gas": 1_000_000}
        )
        bal_after_1 = int(token_a.functions.balanceOf(executor.address).call())
        ev1 = _extract_batch_executed(rcpt1, executor.address)
        residual_1 = (bal_after_1 - bal_before_1) - ev1["net_profit"]
        if rcpt1["status"] != 1 or ev1["cycle_count"] != 1 or residual_1 != 0:
            raise RuntimeError(f"Tx 1 fast-path check failed: ev={ev1} residual={residual_1}")

        # --- Tx 2: Slow-path 2-cycle mega-pack (conditional-positive rescue) ---
        intent_mega = BatchCycleIntent(
            chain_id=BASE_CHAIN_ID,
            executor_address=executor.address,
            executor_code_hash=exec_code_hash,
            nonce=2,
            deadline=block_ts + 300,
            profit_token=token_a.address,
            min_net_profit=1 * _E18,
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
        cd2, cd2_sha = encode_execute_batch_calldata(intent_mega)
        bal_before_2 = int(token_a.functions.balanceOf(executor.address).call())
        rcpt2 = _send_signed_tx(
            w3, operator, {"to": executor.address, "data": cd2, "gas": 1_500_000}
        )
        bal_after_2 = int(token_a.functions.balanceOf(executor.address).call())
        ev2 = _extract_batch_executed(rcpt2, executor.address)
        residual_2 = (bal_after_2 - bal_before_2) - ev2["net_profit"]
        if rcpt2["status"] != 1 or ev2["cycle_count"] != 2 or residual_2 != 0:
            raise RuntimeError(f"Tx 2 mega-pack check failed: ev={ev2} residual={residual_2}")

        # --- Tx 3: EarlyAborted precheck guard hit ---
        _call_fn(w3, owner, v3_pool.functions.setSqrtPriceX96(_INITIAL_SQRT_PRICE + 500))
        intent_abort = BatchCycleIntent(
            chain_id=BASE_CHAIN_ID,
            executor_address=executor.address,
            executor_code_hash=exec_code_hash,
            nonce=3,
            deadline=block_ts + 300,
            profit_token=token_a.address,
            min_net_profit=0,
            guard=PrecheckGuardSpec(
                pool=v3_pool.address,
                min_sqrt_price_x96=_INITIAL_SQRT_PRICE - 10,
                max_sqrt_price_x96=_INITIAL_SQRT_PRICE + 10,
            ),
            cycles=intent_fast.cycles,
        )
        cd3, cd3_sha = encode_execute_batch_calldata(intent_abort)
        bal_before_3 = int(token_a.functions.balanceOf(executor.address).call())
        rcpt3 = _send_signed_tx(w3, operator, {"to": executor.address, "data": cd3, "gas": 500_000})
        bal_after_3 = int(token_a.functions.balanceOf(executor.address).call())
        residual_3 = bal_after_3 - bal_before_3

        # Classify Tx 3 using RollingRevertBudgetTracker + classify_execution_receipt.
        policy = RollingRevertBudgetPolicy(
            max_hourly_gas_burn_usd_micros=5_000_000,
            max_deep_reverts_per_hour=2,
            max_early_abort_gas=65_000,
        )
        receipt_logs_3 = tuple(
            ReceiptLog(
                address=str(log["address"]),
                topics=tuple("0x" + bytes(t).hex() for t in log["topics"]),
                data="0x" + bytes(log["data"]).hex(),
            )
            for log in rcpt3["logs"]
        )
        outcome_3 = classify_execution_receipt(
            ReceiptClassificationInput(
                executor_address=executor.address,
                status=int(rcpt3["status"]),
                gas_used=int(rcpt3["gasUsed"]),
                logs=receipt_logs_3,
            ),
            policy,
        )
        tracker = RollingRevertBudgetTracker(policy)
        snap_3 = tracker.record(
            timestamp_s=block_ts + 1,
            outcome=outcome_3,
            gas_cost_usd_micros=1_000,
            realized_profit_usd_micros=0,
        )
        has_early_aborted = any(log.topics[0] == EARLY_ABORTED_TOPIC0 for log in receipt_logs_3)
        last_nonce = int(executor.functions.lastNonce().call())
        if (
            not has_early_aborted
            or outcome_3 != AttemptOutcome.EARLY_ABORT_PROBE
            or not snap_3.is_active
            or residual_3 != 0
            or last_nonce != 3
        ):
            raise RuntimeError(
                f"Tx 3 EarlyAborted check failed: outcome={outcome_3} "
                f"early_aborted={has_early_aborted} residual={residual_3} last_nonce={last_nonce}"
            )

        return {
            "status": "passed",
            "chain_id": BASE_CHAIN_ID,
            "hardfork": "cancun",
            "executor_code_hash": exec_code_hash,
            "last_nonce": last_nonce,
            "tx1_fast_1cycle": {
                "status": int(rcpt1["status"]),
                "gas_used": int(rcpt1["gasUsed"]),
                "calldata_sha256": cd1_sha,
                "cycle_count": ev1["cycle_count"],
                "net_profit_wei": str(ev1["net_profit"]),
                "accounting_residual_wei": str(residual_1),
            },
            "tx2_slow_2cycle_megapack": {
                "status": int(rcpt2["status"]),
                "gas_used": int(rcpt2["gasUsed"]),
                "calldata_sha256": cd2_sha,
                "cycle_count": ev2["cycle_count"],
                "net_profit_wei": str(ev2["net_profit"]),
                "accounting_residual_wei": str(residual_2),
            },
            "tx3_early_aborted_guard": {
                "status": int(rcpt3["status"]),
                "gas_used": int(rcpt3["gasUsed"]),
                "calldata_sha256": cd3_sha,
                "early_aborted_event": has_early_aborted,
                "revert_budget_outcome": outcome_3.value,
                "tracker_status": snap_3.status.value,
                "accounting_residual_wei": str(residual_3),
            },
            "total_accounting_residual_wei": str(
                abs(residual_1) + abs(residual_2) + abs(residual_3)
            ),
        }
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def _extract_batch_executed(receipt: TxReceipt, executor_address: str) -> dict[str, int]:
    target = executor_address.lower()
    for log in receipt["logs"]:
        if str(log["address"]).lower() != target:
            continue
        topics = ["0x" + bytes(t).hex() for t in log["topics"]]
        if not topics or topics[0] != BATCH_EXECUTED_TOPIC0:
            continue
        cycle_count, net_profit = decode(["uint8", "uint256"], bytes(log["data"]))
        return {
            "nonce": int(topics[1], 16),
            "cycle_count": int(cycle_count),
            "net_profit": int(net_profit),
        }
    raise RuntimeError("BatchExecuted event not found in receipt")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe-summary", type=Path, default=_DEFAULT_PROBE)
    parser.add_argument("--child-fills", type=Path, default=_DEFAULT_CHILD_FILLS)
    parser.add_argument("--output", type=Path, default=_DEFAULT_OUTPUT)
    parser.add_argument("--benchmark-iters", type=int, default=50)
    parser.add_argument("--anvil-e2e", action="store_true")
    return parser.parse_args()


def _run_pga_bidder_calibration(fills_path: Path) -> dict[str, Any]:
    ladder = calibrate_pga_ladder_from_w3000(fills_path)
    policy = PgaBidPolicy(
        max_bid_share_ppm=500_000,
        max_priority_fee_wei=50_000_000,
        min_priority_fee_wei=1_000_000,
        min_ev_usd_micros=1,
        early_abort_gas=63_111,
        deep_revert_gas=374_448,
        early_abort_guard_enabled=True,
    )
    quote = select_optimal_pga_bid(
        gross_edge_usd_micros=120_000,
        base_fee_per_gas_wei=5_000_000,
        l1_fee_wei=100_000_000_000,
        win_gas=249_363,
        eth_price_micro_usdc=1_640_179_363,
        survival_ppm=850_000,
        ladder=ladder,
        policy=policy,
    )
    return {
        "ladder_points": len(ladder),
        "ladder_min_wei": ladder[0].priority_fee_wei if ladder else 0,
        "ladder_max_wei": ladder[-1].priority_fee_wei if ladder else 0,
        "sample_quote": {
            "should_bid": quote.should_bid,
            "optimal_priority_fee_wei": quote.optimal_priority_fee_wei,
            "expected_ev_usd_micros": quote.expected_ev_usd_micros,
            "win_prob_ppm": quote.win_prob_ppm,
            "revert_prob_ppm": quote.revert_prob_ppm,
            "win_net_usd_micros": quote.win_net_usd_micros,
            "revert_cost_usd_micros": quote.revert_cost_usd_micros,
            "bid_share_of_edge_ppm": quote.bid_share_of_edge_ppm,
            "capped_by": quote.capped_by,
            "guarded_ev_gain_usd_micros": quote.guarded_ev_gain_usd_micros,
            "execution_eligible": quote.execution_eligible,
        },
    }


def _run_shadow_pipeline_replay() -> dict[str, Any]:
    pools, routes = _build_benchmark_fixture()
    ts_ms = 1_700_000_000_000
    price_book = NumerairePriceBook(
        (
            NumeraireRate(
                chain_id=BASE_CHAIN_ID,
                token=_TOK_A,
                decimals=18,
                rate_numerator=2_000_000_000,
                rate_denominator=_E18,
                source="offline_fixture",
                block_number=63_623_165,
                timestamp_ms=ts_ms,
                max_staleness_ms=60_000,
            ),
        )
    )
    bridge = FastpathBridge()
    config = MevPipelineConfig(
        chain_id=BASE_CHAIN_ID,
        executor_address="0x" + "aa" * 20,
        executor_code_hash="0x" + "bb" * 32,
        fast_account="0x" + "11" * 20,
        slow_account="0x" + "22" * 20,
    )
    # Realistic USD 200 principal under the default USD 500 arbiter cap ($2,000/token).
    amt_in = _E18 // 10
    amt_out = amt_in + 5 * 10**15  # +0.005 token ($10 gross)
    fast_cand = CycleCandidate(
        chain_id=BASE_CHAIN_ID,
        base_token=_TOK_A,
        hops=(
            CycleHop(_POOL_1, PoolKind.V2, _TOK_A, _TOK_B, amt_in, 140_000_000_000_000_000),
            CycleHop(_POOL_2, PoolKind.V2, _TOK_B, _TOK_A, 140_000_000_000_000_000, amt_out),
        ),
        optimal_amount_in=amt_in,
        amount_out=amt_out,
        gas_cost_in_base=10**15,
        l1_fee_in_base=10**14,
        net_profit=5 * 10**15 - 10**15 - 10**14,
    )
    small_routes = tuple(
        ComboRouteInput(
            route_id=r.route_id,
            anchor_token=r.anchor_token,
            steps=r.steps,
            amount_in=amt_in,
            gas_cost_in_anchor=10**14,
            failure_cost_in_anchor=10**13,
            min_net_in_anchor=1,
            warm_pool_discount_in_anchor=2 * 10**13,
            base_tx_amortization_in_anchor=5 * 10**13,
        )
        for r in routes[:3]
    )
    # Build snapshot and confirm fast execution + background slow lane under USD 500 cap.
    with MevShadowPipeline(config, bridge=bridge) as pipe:
        snap1 = MarketStateSnapshot(
            chain_id=BASE_CHAIN_ID,
            block_number=63_623_165,
            block_hash="0x" + "11" * 32,
            parent_hash="0x" + "00" * 31 + "01",
            timestamp_ms=ts_ms,
            observed_ns=1_000_000,
            epoch_id=1,
            pools=pools,
            changed_pools=(_POOL_1,),
            base_fee_per_gas=5_000_000,
            l1_fee_wei=100_000_000_000,
        )
        s1 = pipe.process_snapshot(
            snap1,
            price_book=price_book,
            fast_candidates=(fast_cand,),
            slow_routes=small_routes,
            survival_ppm=850_000,
            revert_cost_usd_micros=50_000,
        )
        # Allow background slow lane to complete before shutting down.
        time.sleep(0.05)
        tel = pipe.telemetry()
        arb = pipe.arbiter_metrics()
        intents = pipe.accepted_intents()
    return {
        "fast_publish_dropped_deadline": s1.fast_publish_result.fast_dropped_deadline,
        "fast_p50_us": tel.fast_p50_ns // 1_000,
        "fast_p99_us": tel.fast_p99_ns // 1_000,
        "slow_completed": tel.slow_completed,
        "slow_promoted_over_fast": tel.slow_promoted_over_fast,
        "duplicate_bids_prevented": arb.duplicate_bids_prevented,
        "accepted_intent_count": len(intents),
        "all_execution_eligible_false": all(not i.execution_eligible for i in intents),
        "intent_lanes": [i.lane.value for i in intents],
    }


def main() -> int:
    args = _parse_args()
    if args.benchmark_iters <= 0:
        raise ValueError("--benchmark-iters must be positive")

    probe_path = (
        args.probe_summary if args.probe_summary.is_absolute() else _REPO_ROOT / args.probe_summary
    )
    fills_path = (
        args.child_fills if args.child_fills.is_absolute() else _REPO_ROOT / args.child_fills
    )
    out_path = args.output if args.output.is_absolute() else _REPO_ROOT / args.output

    p0_report = audit_w3000_numeraire_inversions(probe_path)
    p1_report = analyze_retained_base_w3000_lifecycle(probe_path, fills_path)
    p2_report = analyze_retained_base_w3000_conflicts(probe_path)
    ffi_bench = _run_ffi_differential_and_benchmark(args.benchmark_iters)
    pga_report = _run_pga_bidder_calibration(fills_path)
    pipeline_report = _run_shadow_pipeline_replay()

    anvil_report: dict[str, Any] | None = None
    if args.anvil_e2e:
        anvil_report = _run_anvil_e2e()

    summary: dict[str, Any] = {
        "schema": "oasis.mev-p0-p6-upgrade-benchmark.v1",
        "execution_eligible": False,
        "release_permitted": False,
        "mainnet_rpc_requests": 0,
        "rpc_spend_usd": 0,
        "data_label": (
            "offline_retained_replay_plus_local_anvil_simulation"
            if args.anvil_e2e
            else "offline_retained_replay"
        ),
        "inputs": {
            "probe_summary": str(args.probe_summary),
            "probe_summary_sha256": hashlib.sha256(probe_path.read_bytes()).hexdigest(),
            "child_fills": str(args.child_fills),
            "child_fills_sha256": hashlib.sha256(fills_path.read_bytes()).hexdigest(),
        },
        "p0_numeraire_audit": {
            "positive_height_count": p0_report["positive_height_count"],
            "multi_anchor_height_count": p0_report["multi_anchor_height_count"],
            "winner_inversion_count": p0_report["winner_inversion_count"],
            "total_pairwise_inversions": p0_report["total_pairwise_inversions"],
        },
        "p1_lifecycle_analysis": {
            "blocks_observed": p1_report["blocks_observed"],
            "paired_probe_count": p1_report["paired_probe_count"],
            "hop_survival": p1_report["hop_survival"],
            "median_scan_to_child_margin_ms": p1_report["median_scan_to_child_margin_ms"],
            "tracked_pool_count": p1_report["tracked_pool_count"],
            "class_distribution": p1_report["class_distribution"],
            "tier_distribution": p1_report["tier_distribution"],
            "winner_priority_fee_stats": p1_report["winner_priority_fee_stats"],
        },
        "p2_conflict_graph_analysis": {
            "positive_height_count": p2_report["positive_height_count"],
            "total_raw_candidates": p2_report["total_raw_candidates"],
            "total_distinct_pool_combos": p2_report["total_distinct_pool_combos"],
            "total_components": p2_report["total_components"],
            "total_independent_mwis": p2_report["total_independent_mwis"],
            "single_component_heights": p2_report["single_component_heights"],
            "heights_with_universal_pool": p2_report["heights_with_universal_pool"],
            "highlights": p2_report["highlights"],
        },
        "ffi_differential_and_benchmark": ffi_bench,
        "pga_bidder_calibration": pga_report,
        "shadow_pipeline_replay": pipeline_report,
        "anvil_e2e": anvil_report,
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
