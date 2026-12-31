"""Unit, math, tamper-matrix, and 3-mode CLI tests for multiblock 2-tx Osaka replay."""

import ast
import copy
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from oasis_agent.fastpath.pbs_bundle import (
    ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
    ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
    ETHEREUM_MAINNET_CHAIN_ID,
)
from oasis_agent.fastpath.reth_dual_deep_multiblock import (
    BPS_DENOM,
    DEFAULT_COUNTERFACTUAL_1TX_GAS_ESTIMATE,
    DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI,
    DRILL_SCHEMA,
    MAX_BLOCKS,
    MEDIAN_FORMULA,
    MULTIBLOCK_REPLAY_SCHEMA,
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
    STRATEGY_EKUBO_DIRECT_1TX,
    STRATEGY_WSTETH_TWO_HOP_1TX,
    VERDICT_PRESERVE_EIP170_USE_2TX,
    VERDICT_REVIEW_1TX_ENTRYPOINT,
    WAD,
    WIN_RATE_BPS_FORMULA,
    StrictJsonError,
    aggregate_dual_deep_2tx_drills,
    compute_win_rate_bps,
    format_base_fee_gwei,
    format_fixed_decimal,
    integer_median,
    render_dual_deep_multiblock_replay_markdown,
    seal_dual_deep_multiblock_replay_report,
    strict_json_loads,
    verify_dual_deep_multiblock_replay_report,
    verify_input_dual_deep_2tx_drill_report,
)
from oasis_agent.fastpath.reth_wsteth_hop import WSTETH_AMOUNT_UNIT
from oasis_agent.models.common import canonical_json, normalize_address, sha256_hex
from scripts import run_reth_dual_deep_multiblock_replay as cli_mod
from scripts.run_pbs_bundle_fork_drill import (
    EKUBO_CORE_ADDRESS,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_WSTETH_POOL_ID,
    ROCKET_TOKEN_RETH_ADDRESS,
    UNIV4_POOL_MANAGER_ADDRESS,
    UNIV4_WSTETH_RETH_POOL_ID,
    WETH_ADDRESS,
    WSTETH_ADDRESS,
)
from scripts.run_reth_dual_deep_2tx_osaka_drill import (
    compute_drill_summary,
    compute_surge_multi_base_fee_comparison,
    verify_dual_deep_2tx_osaka_drill_report,
)
from scripts.run_reth_dual_deep_multiblock_replay import (
    RpcQueryError,
    build_arg_parser,
    execute_cli,
    fetch_latest_block_number_once,
    main,
    parse_csv_int_list,
    redact_rpc_url,
    write_exclusive_canonical_json,
    write_exclusive_markdown,
)
from scripts.run_reth_whale_exit_osaka_drill import DEFAULT_BASE_FEES_WEI

_REPO_ROOT = Path(__file__).resolve().parents[2]
_LIB_PATH = _REPO_ROOT / "src" / "oasis_agent" / "fastpath" / "reth_dual_deep_multiblock.py"
_CLI_PATH = _REPO_ROOT / "scripts" / "run_reth_dual_deep_multiblock_replay.py"

_DEFAULT_SURGES_WEI: tuple[int, ...] = (24 * WAD, 48 * WAD, 72 * WAD)
_DEFAULT_RATE_WAD: int = 1_178_845_000_000_000_000
_EXEC_ADDR: str = "0x1111111111111111111111111111111111111111"


def _reseal_doc(doc: Mapping[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in doc.items() if k != "report_sha256"}
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


def _h32(label: str) -> str:
    return "0x" + sha256_hex(label.encode("utf-8"))


def _build_verified_drill_report(
    *,
    fork_block_number: int,
    exchange_rate_wad: int = _DEFAULT_RATE_WAD,
    surges_wei: Sequence[int] = _DEFAULT_SURGES_WEI,
    base_fees_wei: Sequence[int] = DEFAULT_BASE_FEES_WEI,
    counterfactual_1tx_gas: int = DEFAULT_COUNTERFACTUAL_1TX_GAS_ESTIMATE,
    bribe_share_bps: int = 9_000,
    execution_base_fee_wei: int = 200_000_000,
    per_surge_specs: Sequence[Mapping[str, Any]] | None = None,
    hardfork: str = "osaka",
    anvil_backend: str = "docker",
) -> dict[str, Any]:
    """Build a 100% genuine, verifier-passing ``oasis.reth-dual-deep-2tx-osaka-drill.v1`` report."""
    bal_before = 200_000_000_000_000_000  # 0.2 ETH
    surges_list = list(surges_wei)
    bfs_list = list(base_fees_wei)

    if per_surge_specs is None:
        per_surge_specs = [
            {
                "ek_gross": 450 * 10**15 + idx * 350 * 10**15,
                "ws_gross": 420 * 10**15 + idx * 360 * 10**15,
                "du_gross": 485 * 10**15 + idx * 425 * 10**15,
                "ek_gas": 210_328,
                "ws_gas": 301_124 + idx * 15_000,
                "tx1_gas": 210_328,
                "tx2_gas": 301_124 + idx * 15_000,
                "ek_share_num": 45 - idx * 7,
                "du_executed": True,
            }
            for idx in range(len(surges_list))
        ]

    per_surge_results: list[dict[str, Any]] = []
    for idx, (dep_wei, spec) in enumerate(zip(surges_list, per_surge_specs, strict=True), 1):
        bal_after = bal_before + dep_wei
        max_burn = (bal_after * WAD) // exchange_rate_wad
        q_single = (max_burn * 9) // 10
        eth_red_single = (q_single * exchange_rate_wad) // WAD

        ek_gas = int(spec["ek_gas"])
        ek_gross = int(spec["ek_gross"])
        ek_owed = eth_red_single - ek_gross
        ek_fee = ek_gas * execution_base_fee_wei
        ek_rec: dict[str, Any] = {
            "strategy": STRATEGY_EKUBO_DIRECT_1TX,
            "tx_count": 1,
            "path": "executeAtomicBurnEkuboPacked",
            "executed_on_fork": True,
            "execution_skipped_reason": None,
            "passed": True,
            "executor_address": _EXEC_ADDR,
            "tx_hash": _h32(f"blk:{fork_block_number}:s{idx}:ek"),
            "block_number": fork_block_number + idx * 10,
            "nonce": idx * 10,
            "status": 1,
            "gas_used": ek_gas,
            "calldata_bytes": ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
            "access_list_entries": 1,
            "access_list_storage_keys": 1,
            "effective_gas_price_wei": str(execution_base_fee_wei),
            "block_base_fee_wei": str(execution_base_fee_wei),
            "tx_gas_fee_wei": str(ek_fee),
            "expected_reth_burn_wei": str(q_single),
            "total_reth_burned_wei": str(q_single),
            "total_eth_owed_wei": str(ek_owed),
            "total_eth_redeemed_wei": str(eth_red_single),
            "total_gross_profit_wei": str(ek_gross),
            "total_bribe_paid_wei": "0",
            "net_profit_at_execution_wei": str(ek_gross - ek_fee),
            "ekubo_pool_id": EKUBO_ETH_RETH_POOL_ID,
            "univ4_pool_id": None,
            "tokens_burned_event_count": 1,
            "single_burn_verified": True,
            "zero_inventory_start": True,
            "zero_wei_residuals": True,
            "executor_reth_after_wei": "0",
            "executor_weth_after_wei": "0",
            "executor_wsteth_after_wei": "0",
            "residuals_wei": {
                "executor_eth": "0",
                "executor_reth": "0",
                "executor_weth": "0",
                "executor_wsteth": "0",
                "coinbase": "0",
                "operator": "0",
                "log_eth": "0",
                "log_reth": "0",
            },
        }

        ws_gas = int(spec["ws_gas"])
        ws_gross = int(spec["ws_gross"])
        ws_owed = eth_red_single - ws_gross
        ws_fee = ws_gas * execution_base_fee_wei
        ws_rec: dict[str, Any] = {
            "strategy": STRATEGY_WSTETH_TWO_HOP_1TX,
            "tx_count": 1,
            "path": "executeAtomicBurnWstethTwoHopPacked",
            "executed_on_fork": True,
            "execution_skipped_reason": None,
            "passed": True,
            "executor_address": _EXEC_ADDR,
            "tx_hash": _h32(f"blk:{fork_block_number}:s{idx}:ws"),
            "block_number": fork_block_number + idx * 10 + 1,
            "nonce": idx * 10 + 1,
            "status": 1,
            "gas_used": ws_gas,
            "calldata_bytes": ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
            "access_list_entries": 1,
            "access_list_storage_keys": 1,
            "effective_gas_price_wei": str(execution_base_fee_wei),
            "block_base_fee_wei": str(execution_base_fee_wei),
            "tx_gas_fee_wei": str(ws_fee),
            "expected_reth_burn_wei": str(q_single),
            "total_reth_burned_wei": str(q_single),
            "total_eth_owed_wei": str(ws_owed),
            "total_eth_redeemed_wei": str(eth_red_single),
            "total_gross_profit_wei": str(ws_gross),
            "total_bribe_paid_wei": "0",
            "net_profit_at_execution_wei": str(ws_gross - ws_fee),
            "ekubo_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
            "univ4_pool_id": UNIV4_WSTETH_RETH_POOL_ID,
            "tokens_burned_event_count": 1,
            "single_burn_verified": True,
            "zero_inventory_start": True,
            "zero_wei_residuals": True,
            "executor_reth_after_wei": "0",
            "executor_weth_after_wei": "0",
            "executor_wsteth_after_wei": "0",
            "residuals_wei": {
                "executor_eth": "0",
                "executor_reth": "0",
                "executor_weth": "0",
                "executor_wsteth": "0",
                "coinbase": "0",
                "operator": "0",
                "log_eth": "0",
                "log_reth": "0",
            },
            "two_hop_conservation": {
                "wsteth_amount_unit": WSTETH_AMOUNT_UNIT,
                "ekubo_wsteth_out_wei": str(q_single),
                "wsteth_transfer_wei": str(q_single),
                "univ4_wsteth_in_wei": str(q_single),
                "wsteth_transfer_verified": True,
                "wsteth_conservation_verified": True,
            },
        }

        du_executed = bool(spec.get("du_executed", True))
        if du_executed:
            tx1_gas = int(spec["tx1_gas"])
            tx2_gas = int(spec["tx2_gas"])
            comb_gas = tx1_gas + tx2_gas
            du_gross = int(spec["du_gross"])
            ek_pct = int(spec.get("ek_share_num", 40))
            q1 = (q_single * ek_pct) // 100
            q2 = q_single - q1
            ek_bps = (q1 * BPS_DENOM) // (q1 + q2)
            ws_bps = BPS_DENOM - ek_bps
            eth_red_du = (q_single * exchange_rate_wad) // WAD
            du_owed = eth_red_du - du_gross
            du_fee = comb_gas * execution_base_fee_wei
            tx1_blk = fork_block_number + idx * 10 + 2
            du_rec: dict[str, Any] = {
                "strategy": STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
                "tx_count": 2,
                "paths": ["executeAtomicBurnEkuboPacked", "executeAtomicBurnWstethTwoHopPacked"],
                "executed_on_fork": True,
                "dual_split_executed": True,
                "skip_reason": None,
                "passed": True,
                "executor_address": _EXEC_ADDR,
                "same_block_verified": True,
                "consecutive_nonces_verified": True,
                "pool_disjointness_verified": True,
                "tx1_ekubo_pool_id": EKUBO_ETH_RETH_POOL_ID,
                "tx2_ekubo_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
                "tx2_univ4_pool_id": UNIV4_WSTETH_RETH_POOL_ID,
                "tx1_gas_used": tx1_gas,
                "tx2_gas_used": tx2_gas,
                "combined_gas_used": comb_gas,
                "tx1_calldata_bytes": ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
                "tx2_calldata_bytes": ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
                "combined_calldata_bytes": (
                    ATOMIC_EKUBO_PACKED_CALLDATA_BYTES + ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES
                ),
                "tx1_reth_burned_wei": str(q1),
                "tx2_reth_burned_wei": str(q2),
                "total_reth_burned_wei": str(q1 + q2),
                "ekubo_share_bps": ek_bps,
                "wsteth_share_bps": ws_bps,
                "total_eth_owed_wei": str(du_owed),
                "total_eth_redeemed_wei": str(eth_red_du),
                "total_gross_profit_wei": str(du_gross),
                "total_bribe_paid_wei": "0",
                "total_tx_gas_fee_wei": str(du_fee),
                "net_profit_at_execution_wei": str(du_gross - du_fee),
                "tokens_burned_event_count": 2,
                "two_tokens_burned_verified": True,
                "zero_inventory_start": True,
                "zero_wei_residuals": True,
                "executor_reth_after_wei": "0",
                "executor_weth_after_wei": "0",
                "executor_wsteth_after_wei": "0",
                "residuals_wei": {
                    "executor_eth": "0",
                    "executor_reth": "0",
                    "executor_weth": "0",
                    "executor_wsteth": "0",
                    "coinbase": "0",
                    "operator": "0",
                    "log_eth": "0",
                    "log_reth": "0",
                },
                "counterfactual_1tx_gas_bound": {
                    "counterfactual_only": True,
                    "counterfactual_1tx_gas_estimate": counterfactual_1tx_gas,
                    "combined_2tx_gas_used": comb_gas,
                    "gas_savings_vs_2tx": comb_gas - counterfactual_1tx_gas,
                },
                "tx1": {
                    "path": "executeAtomicBurnEkuboPacked",
                    "tx_hash": _h32(f"blk:{fork_block_number}:s{idx}:du1"),
                    "block_number": tx1_blk,
                    "transaction_index": 0,
                    "nonce": idx * 10 + 2,
                    "status": 1,
                    "gas_used": tx1_gas,
                    "calldata_bytes": ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
                    "access_list_entries": 1,
                    "effective_gas_price_wei": str(execution_base_fee_wei),
                    "block_base_fee_wei": str(execution_base_fee_wei),
                    "tx_gas_fee_wei": str(tx1_gas * execution_base_fee_wei),
                    "expected_reth_burn_wei": str(q1),
                    "reth_burned_wei": str(q1),
                    "eth_owed_wei": str(du_owed // 2),
                    "eth_redeemed_wei": str(eth_red_du // 2),
                    "gross_profit_wei": str(du_gross // 2),
                    "bribe_paid_wei": "0",
                    "tokens_burned_event_count": 1,
                    "single_burn_verified": True,
                    "ekubo_pool_id": EKUBO_ETH_RETH_POOL_ID,
                    "ekubo_swap_verified": True,
                },
                "tx2": {
                    "path": "executeAtomicBurnWstethTwoHopPacked",
                    "tx_hash": _h32(f"blk:{fork_block_number}:s{idx}:du2"),
                    "block_number": tx1_blk,
                    "transaction_index": 1,
                    "nonce": idx * 10 + 3,
                    "status": 1,
                    "gas_used": tx2_gas,
                    "calldata_bytes": ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
                    "access_list_entries": 1,
                    "effective_gas_price_wei": str(execution_base_fee_wei),
                    "block_base_fee_wei": str(execution_base_fee_wei),
                    "tx_gas_fee_wei": str(tx2_gas * execution_base_fee_wei),
                    "expected_reth_burn_wei": str(q2),
                    "reth_burned_wei": str(q2),
                    "eth_owed_wei": str(du_owed - du_owed // 2),
                    "eth_redeemed_wei": str(eth_red_du - eth_red_du // 2),
                    "gross_profit_wei": str(du_gross - du_gross // 2),
                    "bribe_paid_wei": "0",
                    "tokens_burned_event_count": 1,
                    "single_burn_verified": True,
                    "ekubo_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
                    "ekubo_swap_verified": True,
                    "univ4_pool_id": UNIV4_WSTETH_RETH_POOL_ID,
                    "univ4_swap_verified": True,
                    "two_hop_conservation": {
                        "wsteth_amount_unit": WSTETH_AMOUNT_UNIT,
                        "ekubo_wsteth_out_wei": str(q2),
                        "wsteth_transfer_wei": str(q2),
                        "univ4_wsteth_in_wei": str(q2),
                        "wsteth_transfer_verified": True,
                        "wsteth_conservation_verified": True,
                    },
                },
            }
        else:
            du_rec = {
                "strategy": STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
                "tx_count": 2,
                "paths": ["executeAtomicBurnEkuboPacked", "executeAtomicBurnWstethTwoHopPacked"],
                "executed_on_fork": False,
                "dual_split_executed": False,
                "skip_reason": "single_venue_saturated_full_surge",
                "passed": False,
                "executor_address": _EXEC_ADDR,
                "same_block_verified": False,
                "consecutive_nonces_verified": False,
                "pool_disjointness_verified": False,
                "tx1_ekubo_pool_id": None,
                "tx2_ekubo_pool_id": None,
                "tx2_univ4_pool_id": None,
                "tx1_gas_used": 0,
                "tx2_gas_used": 0,
                "combined_gas_used": 0,
                "tx1_calldata_bytes": 0,
                "tx2_calldata_bytes": 0,
                "combined_calldata_bytes": 0,
                "tx1_reth_burned_wei": "0",
                "tx2_reth_burned_wei": "0",
                "total_reth_burned_wei": "0",
                "ekubo_share_bps": 0,
                "wsteth_share_bps": 0,
                "total_eth_owed_wei": "0",
                "total_eth_redeemed_wei": "0",
                "total_gross_profit_wei": "0",
                "total_bribe_paid_wei": "0",
                "total_tx_gas_fee_wei": "0",
                "net_profit_at_execution_wei": "0",
                "tokens_burned_event_count": 0,
                "two_tokens_burned_verified": False,
                "zero_inventory_start": True,
                "zero_wei_residuals": False,
                "executor_reth_after_wei": "0",
                "executor_weth_after_wei": "0",
                "executor_wsteth_after_wei": "0",
                "residuals_wei": {
                    "executor_eth": "0",
                    "executor_reth": "0",
                    "executor_weth": "0",
                    "executor_wsteth": "0",
                    "coinbase": "0",
                    "operator": "0",
                    "log_eth": "0",
                    "log_reth": "0",
                },
                "counterfactual_1tx_gas_bound": {
                    "counterfactual_only": True,
                    "counterfactual_1tx_gas_estimate": counterfactual_1tx_gas,
                    "combined_2tx_gas_used": 0,
                    "gas_savings_vs_2tx": 0,
                },
                "tx1": None,
                "tx2": None,
            }

        strategies = {
            STRATEGY_EKUBO_DIRECT_1TX: ek_rec,
            STRATEGY_WSTETH_TWO_HOP_1TX: ws_rec,
            STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX: du_rec,
        }
        multi_bf = compute_surge_multi_base_fee_comparison(
            strategies=strategies,
            base_fees_wei=bfs_list,
            bribe_share_bps=bribe_share_bps,
            counterfactual_1tx_gas_estimate=counterfactual_1tx_gas,
        )
        per_surge_results.append(
            {
                "surge_id": f"surge_{idx:02d}",
                "synthetic_surge_deposit_eth_wei": str(dep_wei),
                "reth_eth_balance_after_injection_wei": str(bal_after),
                "max_burnable_reth_wei": str(max_burn),
                "sizing_quotes": {},
                "strategies": strategies,
                "multi_base_fee_comparison": multi_bf,
                "surge_passed": True,
            }
        )

    summary = compute_drill_summary(
        per_surge_results=per_surge_results,
        base_fees_wei=bfs_list,
        counterfactual_1tx_gas_estimate=counterfactual_1tx_gas,
    )
    doc: dict[str, Any] = {
        "schema": DRILL_SCHEMA,
        "generated_at_utc": "2026-12-31T08:00:00Z",
        "disclaimer": "synthetic test fixture",
        "real_state_only": False,
        "raw_signed_tx_redacted": True,
        "all_surges_passed": summary["all_surges_passed"],
        "all_invariants_passed": summary["all_invariants_passed"],
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
        "fork_provenance": {
            "anvil_backend": anvil_backend,
            "hardfork": hardfork,
            "fork_url_redacted": "https://ethereum-rpc.publicnode.com",
            "chain_id": ETHEREUM_MAINNET_CHAIN_ID,
            "fork_block_number": fork_block_number,
            "fork_block_hash": _h32(f"fork_hash:{fork_block_number}"),
            "fork_block_timestamp": 1_767_000_000 + fork_block_number,
            "fork_base_fee_wei": str(execution_base_fee_wei),
            "state_block_number": fork_block_number + 1,
            "state_block_hash": _h32(f"state_hash:{fork_block_number}"),
            "state_timestamp": 1_767_000_012 + fork_block_number,
            "execution_base_fee_wei": str(execution_base_fee_wei),
            "reth_address": normalize_address(ROCKET_TOKEN_RETH_ADDRESS),
            "reth_code_sha256": sha256_hex(b"reth"),
            "ekubo_core_address": normalize_address(EKUBO_CORE_ADDRESS),
            "ekubo_code_sha256": sha256_hex(b"ekubo"),
            "univ4_pool_manager_address": normalize_address(UNIV4_POOL_MANAGER_ADDRESS),
            "univ4_code_sha256": sha256_hex(b"univ4"),
            "weth_address": normalize_address(WETH_ADDRESS),
            "weth_code_sha256": sha256_hex(b"weth"),
            "wsteth_address": normalize_address(WSTETH_ADDRESS),
            "wsteth_code_sha256": sha256_hex(b"wsteth"),
            "atomic_executor_address": _EXEC_ADDR,
            "ekubo_direct_pool_id": EKUBO_ETH_RETH_POOL_ID,
            "wsteth_leg1_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
            "wsteth_leg2_pool_id": UNIV4_WSTETH_RETH_POOL_ID,
            "pool_disjointness_verified": True,
            "reth_eth_balance_before_injection_wei": str(bal_before),
            "exchange_rate_wad": str(exchange_rate_wad),
            "exchange_rate_source": "getExchangeRate",
            "surge_deposits_eth_wei": [str(d) for d in surges_list],
            "base_fees_wei": [str(bf) for bf in bfs_list],
            "bribe_wei": "0",
            "bribe_share_bps": bribe_share_bps,
            "sizing_grid_steps": 20,
            "min_dual_leg_reth_wei": str(10**17),
            "counterfactual_1tx_gas_estimate": counterfactual_1tx_gas,
            "counterfactual_only": True,
        },
        "per_surge_results": per_surge_results,
        "summary": summary,
    }
    sealed = _reseal_doc(doc)
    assert verify_dual_deep_2tx_osaka_drill_report(sealed) is True
    assert (
        verify_input_dual_deep_2tx_drill_report(
            sealed, require_all_invariants_passed=bool(sealed["all_invariants_passed"])
        )
        is True
    )
    return sealed


# ---------------------------------------------------------------------------
# 1. Pure-Integer Helpers, Exact Median / Win-Rate Math & Code-Standard Static Checks
# ---------------------------------------------------------------------------


def test_integer_median_win_rate_and_strict_json_helpers() -> None:
    # Odd lengths: s[n // 2]
    assert integer_median([42]) == 42
    assert integer_median([30, 10, 20]) == 20
    assert integer_median([-100, 50, -3, 10, 0]) == 0

    # Even lengths: exact floor average (s[n // 2 - 1] + s[n // 2]) // 2
    assert integer_median([10, 20]) == 15
    assert integer_median([10, 11]) == 10
    assert integer_median([100, 1, 50, 2]) == (2 + 50) // 2 == 26
    assert integer_median([-5, -2]) == (-5 + -2) // 2 == -4
    assert integer_median([-1, 0]) == -1
    assert integer_median([-10, -3, 5, 20]) == (-3 + 5) // 2 == 1

    with pytest.raises(ValueError, match="non-empty"):
        integer_median([])
    with pytest.raises(TypeError, match="strict int"):
        integer_median([1, True])
    with pytest.raises(TypeError, match="strict int"):
        integer_median([1, 2.5])  # type: ignore[list-item]

    assert compute_win_rate_bps(0, 15) == 0
    assert compute_win_rate_bps(1, 3) == 3333
    assert compute_win_rate_bps(2, 3) == 6666
    assert compute_win_rate_bps(2, 4) == 5000
    assert compute_win_rate_bps(15, 15) == 10_000
    with pytest.raises(ValueError, match="cannot exceed"):
        compute_win_rate_bps(4, 3)
    with pytest.raises(ValueError, match=">= 1"):
        compute_win_rate_bps(0, 0)
    with pytest.raises(TypeError, match="strict int"):
        compute_win_rate_bps(True, 5)

    assert format_fixed_decimal(-123_456_789_000_000_000, decimals=18, frac_digits=6) == "-0.123456"
    assert format_base_fee_gwei(50_000_000) == "0.05"
    assert format_base_fee_gwei(2_000_000_000) == "2.0"

    assert strict_json_loads(b'{"a": 1, "b": -2}') == {"a": 1, "b": -2}
    for bad_raw in (
        b'{"a": 1.5}',
        b'{"a": 1e3}',
        b'{"a": NaN}',
        b'{"a": Infinity}',
        b'{"a": 1, "a": 2}',
        b"\xff\xfe",
    ):
        with pytest.raises(StrictJsonError):
            strict_json_loads(bad_raw)


def test_source_files_have_zero_floats_zero_asserts_and_no_future_imports() -> None:
    """AST-verify zero floats, zero asserts, zero .env string refs, and zero future imports."""
    for path in (_LIB_PATH, _CLI_PATH):
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        docstring_nodes: set[int] = set()
        for node in ast.walk(tree):
            if (
                isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                and node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                docstring_nodes.add(id(node.body[0].value))

        for node in ast.walk(tree):
            assert not isinstance(node, ast.Assert), f"assert banned in {path}:{node.lineno}"
            if isinstance(node, ast.ImportFrom):
                assert node.module != "__future__", f"future import banned in {path}:{node.lineno}"
            if isinstance(node, ast.Constant):
                assert type(node.value) is not float, f"float literal banned in {path}"
                if isinstance(node.value, str) and id(node) not in docstring_nodes:
                    assert ".env" not in node.value, f"unexpected .env literal in {path}"
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                assert path == _CLI_PATH, f"float division '/' banned in {path}"
                # In CLI, '/' is permitted strictly for pathlib.Path joins (string RHS).
                is_path_join = isinstance(node.right, ast.JoinedStr) or (
                    isinstance(node.right, ast.Attribute) and node.right.attr == "name"
                )
                assert is_path_join, f"unexpected '/' operator in {path}:{node.lineno}"
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "float", f"float() call banned in {path}"


# ---------------------------------------------------------------------------
# 2. Multi-Block Aggregation (1, 2, 3, and 4 Blocks + Tail Losses + Verdict Math)
# ---------------------------------------------------------------------------


def test_aggregate_2_blocks_mixed_winners_tail_loss_and_exact_even_median() -> None:
    surges = (24 * WAD, 48 * WAD)
    bfs = (50_000_000, 2_000_000_000)  # 0.05 Gwei, 2.0 Gwei

    # Block 100:
    # - surge 24 ETH: Ekubo beats dual 2-tx (TAIL LOSS for dual 2-tx!)
    # - surge 48 ETH: dual 2-tx beats both singles (POSITIVE GAIN)
    blk_100 = _build_verified_drill_report(
        fork_block_number=26_748_100,
        surges_wei=surges,
        base_fees_wei=bfs,
        per_surge_specs=[
            {
                "ek_gross": 500 * 10**15,
                "ws_gross": 410 * 10**15,
                "du_gross": 460 * 10**15,
                "ek_gas": 210_000,
                "ws_gas": 300_000,
                "tx1_gas": 210_000,
                "tx2_gas": 300_000,
                "ek_share_num": 50,
            },
            {
                "ek_gross": 800 * 10**15,
                "ws_gross": 780 * 10**15,
                "du_gross": 920 * 10**15,
                "ek_gas": 210_000,
                "ws_gas": 310_000,
                "tx1_gas": 210_000,
                "tx2_gas": 310_000,
                "ek_share_num": 36,
            },
        ],
    )

    # Block 250:
    # - surge 24 ETH: wstETH beats dual 2-tx (TAIL LOSS for dual 2-tx!)
    # - surge 48 ETH: dual 2-tx wins strongly
    blk_250 = _build_verified_drill_report(
        fork_block_number=26_748_250,
        surges_wei=surges,
        base_fees_wei=bfs,
        per_surge_specs=[
            {
                "ek_gross": 430 * 10**15,
                "ws_gross": 490 * 10**15,
                "du_gross": 470 * 10**15,
                "ek_gas": 212_000,
                "ws_gas": 304_000,
                "tx1_gas": 212_000,
                "tx2_gas": 304_000,
                "ek_share_num": 44,
            },
            {
                "ek_gross": 810 * 10**15,
                "ws_gross": 790 * 10**15,
                "du_gross": 960 * 10**15,
                "ek_gas": 212_000,
                "ws_gas": 328_000,
                "tx1_gas": 212_000,
                "tx2_gas": 328_000,
                "ek_share_num": 30,
            },
        ],
    )

    # Pass unsorted order [blk_250, blk_100] to prove canonical ascending block sort.
    fsha_250 = sha256_hex(b"file-250")
    fsha_100 = sha256_hex(b"file-100")
    report = aggregate_dual_deep_2tx_drills(
        [blk_250, blk_100],
        source_file_sha256s=[fsha_250, fsha_100],
    )
    assert verify_dual_deep_multiblock_replay_report(report) is True
    assert report["schema"] == MULTIBLOCK_REPLAY_SCHEMA
    assert report["shadow_only"] is True
    assert report["real_state_only"] is False
    assert report["raw_signed_tx_redacted"] is True
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False

    # Check ascending block order & aligned file hashes!
    prov = report["provenance"]
    assert prov["source_drill_sha256s"] == [blk_100["report_sha256"], blk_250["report_sha256"]]
    assert prov["source_drill_file_sha256s"] == [fsha_100, fsha_250]
    assert prov["median_formula"] == MEDIAN_FORMULA
    assert prov["win_rate_bps_formula"] == WIN_RATE_BPS_FORMULA

    blocks = report["per_block_summaries"]
    assert [b["fork_block_number"] for b in blocks] == [26_748_100, 26_748_250]
    assert blocks[0]["source_drill_file_sha256"] == fsha_100
    assert blocks[1]["source_drill_file_sha256"] == fsha_250

    summary = report["summary"]
    assert summary["blocks_evaluated_count"] == 2
    assert summary["block_number_min"] == 26_748_100
    assert summary["block_number_max"] == 26_748_250
    assert summary["block_span"] == 150
    assert summary["total_cells_evaluated"] == 2 * 2 * 2 == 8
    assert summary["dual_2tx_wins_total"] == 4
    assert summary["ekubo_1tx_wins_total"] == 2
    assert summary["wsteth_1tx_wins_total"] == 2
    assert summary["none_profitable_total"] == 0
    assert summary["dual_2tx_win_rate_bps"] == 5_000

    # Worst-case gain MUST be strictly negative (tracks tail loss at 24 ETH!)
    worst_gain = int(summary["worst_case_dual_2tx_gain_wei"], 10)
    best_gain = int(summary["best_case_dual_2tx_gain_wei"], 10)
    assert worst_gain < 0
    assert best_gain > 0

    # Check exact counterfactual gas savings bound: max combined gas = 540_000 at 2.0 Gwei
    # (540_000 - 395_000) * 2_000_000_000 = 145_000 * 2e9 = 290_000_000_000_000 wei = 0.00029 ETH
    assert int(summary["max_counterfactual_1tx_gas_savings_wei"], 10) == (
        (540_000 - 395_000) * 2_000_000_000
    )
    assert summary["counterfactual_only"] is True
    assert int(summary["recommend_1tx_savings_threshold_wei"], 10) == (
        DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI
    )
    assert summary["recommend_new_1tx_contract_entrypoint"] is False
    assert summary["architectural_verdict"] == VERDICT_PRESERVE_EIP170_USE_2TX

    # Verify exact even-n floor median on surge 24 ETH @ 0.05 Gwei
    d0 = report["per_surge_distributions"][0]
    c0_lo = d0["per_base_fee"][0]
    assert d0["lowest_base_fee_headline"] == c0_lo
    assert d0["highest_base_fee_headline"] == d0["per_base_fee"][-1]
    assert c0_lo["dual_2tx_wins_count"] == 0
    assert c0_lo["ekubo_1tx_wins_count"] == 1
    assert c0_lo["wsteth_1tx_wins_count"] == 1
    g_lo = int(c0_lo["dual_2tx_gain_min_wei"], 10)
    g_hi = int(c0_lo["dual_2tx_gain_max_wei"], 10)
    g_med = int(c0_lo["dual_2tx_gain_median_wei"], 10)
    assert g_lo < 0 and g_hi < 0
    assert g_med == (g_lo + g_hi) // 2

    # Gas median on surge 0: (510_000 + 516_000) // 2 = 513_000
    assert d0["combined_gas_min"] == 510_000
    assert d0["combined_gas_median"] == 513_000
    assert d0["combined_gas_max"] == 516_000


def test_aggregate_3_blocks_odd_median_and_exact_determinism() -> None:
    drills = [
        _build_verified_drill_report(
            fork_block_number=26_748_300,
            per_surge_specs=[
                {
                    "ek_gross": 450 * 10**15,
                    "ws_gross": 430 * 10**15,
                    "du_gross": 510 * 10**15,
                    "ek_gas": 210_000,
                    "ws_gas": 300_000,
                    "tx1_gas": 210_000,
                    "tx2_gas": 300_000,
                    "ek_share_num": 46,
                },
                {
                    "ek_gross": 850 * 10**15,
                    "ws_gross": 820 * 10**15,
                    "du_gross": 960 * 10**15,
                    "ek_gas": 210_000,
                    "ws_gas": 315_000,
                    "tx1_gas": 210_000,
                    "tx2_gas": 315_000,
                    "ek_share_num": 35,
                },
                {
                    "ek_gross": 1_200 * 10**15,
                    "ws_gross": 1_180 * 10**15,
                    "du_gross": 1_360 * 10**15,
                    "ek_gas": 210_000,
                    "ws_gas": 335_000,
                    "tx1_gas": 210_000,
                    "tx2_gas": 335_000,
                    "ek_share_num": 29,
                },
            ],
        ),
        _build_verified_drill_report(
            fork_block_number=26_748_100,
            per_surge_specs=[
                {
                    "ek_gross": 450 * 10**15,
                    "ws_gross": 430 * 10**15,
                    "du_gross": 480 * 10**15,
                    "ek_gas": 210_000,
                    "ws_gas": 298_000,
                    "tx1_gas": 210_000,
                    "tx2_gas": 298_000,
                    "ek_share_num": 44,
                },
                {
                    "ek_gross": 850 * 10**15,
                    "ws_gross": 820 * 10**15,
                    "du_gross": 910 * 10**15,
                    "ek_gas": 210_000,
                    "ws_gas": 310_000,
                    "tx1_gas": 210_000,
                    "tx2_gas": 310_000,
                    "ek_share_num": 33,
                },
                {
                    "ek_gross": 1_200 * 10**15,
                    "ws_gross": 1_180 * 10**15,
                    "du_gross": 1_290 * 10**15,
                    "ek_gas": 210_000,
                    "ws_gas": 330_000,
                    "tx1_gas": 210_000,
                    "tx2_gas": 330_000,
                    "ek_share_num": 28,
                },
            ],
        ),
        _build_verified_drill_report(
            fork_block_number=26_748_200,
            per_surge_specs=[
                {
                    "ek_gross": 450 * 10**15,
                    "ws_gross": 430 * 10**15,
                    "du_gross": 495 * 10**15,
                    "ek_gas": 210_000,
                    "ws_gas": 302_000,
                    "tx1_gas": 210_000,
                    "tx2_gas": 302_000,
                    "ek_share_num": 48,
                },
                {
                    "ek_gross": 850 * 10**15,
                    "ws_gross": 820 * 10**15,
                    "du_gross": 935 * 10**15,
                    "ek_gas": 210_000,
                    "ws_gas": 320_000,
                    "tx1_gas": 210_000,
                    "tx2_gas": 320_000,
                    "ek_share_num": 37,
                },
                {
                    "ek_gross": 1_200 * 10**15,
                    "ws_gross": 1_180 * 10**15,
                    "du_gross": 1_325 * 10**15,
                    "ek_gas": 210_000,
                    "ws_gas": 340_000,
                    "tx1_gas": 210_000,
                    "tx2_gas": 340_000,
                    "ek_share_num": 31,
                },
            ],
        ),
    ]

    rep_a = aggregate_dual_deep_2tx_drills(drills)
    rep_b = aggregate_dual_deep_2tx_drills(list(reversed(drills)))
    # Order-invariant determinism!
    assert rep_a == rep_b
    assert rep_a["report_sha256"] == rep_b["report_sha256"]
    assert verify_dual_deep_multiblock_replay_report(rep_a) is True

    summary = rep_a["summary"]
    assert summary["blocks_evaluated_count"] == 3
    assert summary["block_number_min"] == 26_748_100
    assert summary["block_number_max"] == 26_748_300
    assert summary["block_span"] == 200
    assert summary["total_cells_evaluated"] == 3 * 3 * 5 == 45
    assert summary["dual_2tx_wins_total"] == 45
    assert summary["dual_2tx_win_rate_bps"] == 10_000

    # Surge 0 combined gases: 508_000, 510_000, 512_000 -> odd median = 510_000
    d0 = rep_a["per_surge_distributions"][0]
    assert d0["combined_gas_min"] == 508_000
    assert d0["combined_gas_median"] == 510_000
    assert d0["combined_gas_max"] == 512_000

    # Pure-integer Markdown rendering
    md = render_dual_deep_multiblock_replay_markdown(rep_a)
    assert MULTIBLOCK_REPLAY_SCHEMA in md
    assert rep_a["report_sha256"] in md
    assert VERDICT_PRESERVE_EIP170_USE_2TX in md
    assert "counterfactual_only" in md
    assert "26748100" in md and "26748200" in md and "26748300" in md


def test_aggregate_4_blocks_tail_loss_none_profitable_partial_skip_and_verdict_threshold() -> None:
    # Include extreme high base fee so none_profitable_total > 0!
    surges = (24 * WAD, 48 * WAD)
    bfs = (50_000_000, 1_000_000_000, 5_000_000_000_000)  # 0.05, 1.0, 5000 Gwei

    b1 = _build_verified_drill_report(
        fork_block_number=26_748_001,
        surges_wei=surges,
        base_fees_wei=bfs,
        per_surge_specs=[
            # Surge 0 skipped dual split (all_invariants_passed still True via Surge 1!)
            {
                "ek_gross": 400 * 10**15,
                "ws_gross": 380 * 10**15,
                "du_gross": 0,
                "ek_gas": 210_000,
                "ws_gas": 300_000,
                "tx1_gas": 0,
                "tx2_gas": 0,
                "du_executed": False,
            },
            {
                "ek_gross": 800 * 10**15,
                "ws_gross": 780 * 10**15,
                "du_gross": 900 * 10**15,
                "ek_gas": 210_000,
                "ws_gas": 310_000,
                "tx1_gas": 210_000,
                "tx2_gas": 310_000,
                "ek_share_num": 36,
            },
        ],
    )
    b2 = _build_verified_drill_report(
        fork_block_number=26_748_010,
        surges_wei=surges,
        base_fees_wei=bfs,
        per_surge_specs=[
            {
                "ek_gross": 420 * 10**15,
                "ws_gross": 400 * 10**15,
                "du_gross": 460 * 10**15,
                "ek_gas": 210_000,
                "ws_gas": 305_000,
                "tx1_gas": 210_000,
                "tx2_gas": 305_000,
                "ek_share_num": 46,
            },
            {
                "ek_gross": 810 * 10**15,
                "ws_gross": 790 * 10**15,
                "du_gross": 930 * 10**15,
                "ek_gas": 210_000,
                "ws_gas": 320_000,
                "tx1_gas": 210_000,
                "tx2_gas": 320_000,
                "ek_share_num": 34,
            },
        ],
    )
    b3 = _build_verified_drill_report(
        fork_block_number=26_748_050,
        surges_wei=surges,
        base_fees_wei=bfs,
        per_surge_specs=[
            {
                "ek_gross": 410 * 10**15,
                "ws_gross": 450 * 10**15,
                "du_gross": 430 * 10**15,  # loses to wstETH (tail loss)
                "ek_gas": 210_000,
                "ws_gas": 301_000,
                "tx1_gas": 210_000,
                "tx2_gas": 301_000,
                "ek_share_num": 42,
            },
            {
                "ek_gross": 820 * 10**15,
                "ws_gross": 800 * 10**15,
                "du_gross": 950 * 10**15,
                "ek_gas": 210_000,
                "ws_gas": 330_000,
                "tx1_gas": 210_000,
                "tx2_gas": 330_000,
                "ek_share_num": 32,
            },
        ],
    )
    b4 = _build_verified_drill_report(
        fork_block_number=26_748_100,
        surges_wei=surges,
        base_fees_wei=bfs,
        per_surge_specs=[
            {
                "ek_gross": 400 * 10**15,
                "ws_gross": 390 * 10**15,
                "du_gross": 470 * 10**15,
                "ek_gas": 210_000,
                "ws_gas": 310_000,
                "tx1_gas": 210_000,
                "tx2_gas": 310_000,
                "ek_share_num": 48,
            },
            {
                "ek_gross": 830 * 10**15,
                "ws_gross": 810 * 10**15,
                "du_gross": 980 * 10**15,
                "ek_gas": 210_000,
                "ws_gas": 340_000,
                "tx1_gas": 210_000,
                "tx2_gas": 340_000,
                "ek_share_num": 30,
            },
        ],
    )

    report = aggregate_dual_deep_2tx_drills([b1, b2, b3, b4])
    assert verify_dual_deep_multiblock_replay_report(report) is True

    summary = report["summary"]
    assert summary["blocks_evaluated_count"] == 4
    assert summary["block_span"] == 99
    assert summary["total_cells_evaluated"] == 4 * 2 * 3 == 24
    # At 5000 Gwei: gas cost >= 210k * 5e12 = 1.05 ETH > all gross profits -> 8 none_profitable!
    assert summary["none_profitable_total"] == 8
    assert summary["ekubo_1tx_wins_total"] == 2
    assert summary["wsteth_1tx_wins_total"] == 2
    assert summary["dual_2tx_wins_total"] == 12
    assert summary["dual_2tx_win_rate_bps"] == 5_000
    assert int(summary["worst_case_dual_2tx_gain_wei"], 10) < 0
    assert int(summary["best_case_dual_2tx_gain_wei"], 10) > 0

    # Surge 0 had 3/4 executed dual splits (b1 skipped): gas stats over executed [511k, 515k, 520k]
    d0 = report["per_surge_distributions"][0]
    assert d0["dual_splits_executed_count"] == 3
    assert d0["combined_gas_min"] == 511_000
    assert d0["combined_gas_median"] == 515_000
    assert d0["combined_gas_max"] == 520_000

    # High 5000 Gwei base fee makes counterfactual 1-tx savings huge -> review_1tx_entrypoint!
    max_cf = int(summary["max_counterfactual_1tx_gas_savings_wei"], 10)
    assert max_cf == (550_000 - 395_000) * 5_000_000_000_000
    assert summary["recommend_new_1tx_contract_entrypoint"] is True
    assert summary["architectural_verdict"] == VERDICT_REVIEW_1TX_ENTRYPOINT

    # Exact threshold boundary check: max_cf == threshold -> True; threshold = max_cf + 1 -> False
    rep_at = aggregate_dual_deep_2tx_drills(
        [b1, b2, b3, b4], recommend_1tx_savings_threshold_wei=max_cf
    )
    assert rep_at["summary"]["recommend_new_1tx_contract_entrypoint"] is True
    assert rep_at["summary"]["architectural_verdict"] == VERDICT_REVIEW_1TX_ENTRYPOINT
    assert verify_dual_deep_multiblock_replay_report(rep_at) is True

    rep_below = aggregate_dual_deep_2tx_drills(
        [b1, b2, b3, b4], recommend_1tx_savings_threshold_wei=max_cf + 1
    )
    assert rep_below["summary"]["recommend_new_1tx_contract_entrypoint"] is False
    assert rep_below["summary"]["architectural_verdict"] == VERDICT_PRESERVE_EIP170_USE_2TX
    assert verify_dual_deep_multiblock_replay_report(rep_below) is True


def test_aggregate_1_block_and_32_blocks_capacity_bounds() -> None:
    single = _build_verified_drill_report(fork_block_number=26_748_313)
    rep1 = aggregate_dual_deep_2tx_drills([single])
    assert verify_dual_deep_multiblock_replay_report(rep1) is True
    assert rep1["summary"]["blocks_evaluated_count"] == 1
    assert rep1["summary"]["block_span"] == 0

    drills_32 = [
        _build_verified_drill_report(
            fork_block_number=26_748_000 + i,
            surges_wei=(24 * WAD,),
            base_fees_wei=(200_000_000,),
        )
        for i in range(MAX_BLOCKS)
    ]
    rep32 = aggregate_dual_deep_2tx_drills(drills_32)
    assert verify_dual_deep_multiblock_replay_report(rep32) is True
    assert rep32["summary"]["blocks_evaluated_count"] == MAX_BLOCKS
    assert rep32["summary"]["block_span"] == MAX_BLOCKS - 1


# ---------------------------------------------------------------------------
# 3. Input Rejection Tests (Duplicates, Grid Mismatches, Bad Hashes, Flags, Floats)
# ---------------------------------------------------------------------------


def test_aggregate_rejects_duplicates_grid_mismatches_invariants_and_bad_inputs() -> None:
    d1 = _build_verified_drill_report(fork_block_number=26_748_100)
    d2 = _build_verified_drill_report(fork_block_number=26_748_200)

    # Empty & > 32 & non-sequence
    with pytest.raises(ValueError, match="between 1 and 32"):
        aggregate_dual_deep_2tx_drills([])
    with pytest.raises(ValueError, match="between 1 and 32"):
        aggregate_dual_deep_2tx_drills([d1] * (MAX_BLOCKS + 1))
    with pytest.raises(TypeError, match="sequence"):
        aggregate_dual_deep_2tx_drills(d1)  # type: ignore[arg-type]

    # Duplicate fork_block_number
    d1_dup = _build_verified_drill_report(
        fork_block_number=26_748_100, exchange_rate_wad=_DEFAULT_RATE_WAD + 1
    )
    with pytest.raises(ValueError, match="duplicate fork_block_number"):
        aggregate_dual_deep_2tx_drills([d1, d1_dup])

    # Mismatched surge grid
    d_bad_surge = _build_verified_drill_report(
        fork_block_number=26_748_300, surges_wei=(24 * WAD, 48 * WAD)
    )
    with pytest.raises(ValueError, match="mismatched surge_deposits_eth_wei"):
        aggregate_dual_deep_2tx_drills([d1, d_bad_surge])

    # Mismatched base_fee grid
    d_bad_bf = _build_verified_drill_report(
        fork_block_number=26_748_301, base_fees_wei=(50_000_000, 200_000_000)
    )
    with pytest.raises(ValueError, match="mismatched base_fees_wei"):
        aggregate_dual_deep_2tx_drills([d1, d_bad_bf])

    # Mismatched counterfactual_1tx_gas_estimate
    d_bad_cf = _build_verified_drill_report(
        fork_block_number=26_748_302, counterfactual_1tx_gas=380_000
    )
    with pytest.raises(ValueError, match="mismatched counterfactual_1tx_gas_estimate"):
        aggregate_dual_deep_2tx_drills([d1, d_bad_cf])

    # Tampered report_sha256
    d_bad_sha = copy.deepcopy(d2)
    d_bad_sha["report_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="report_sha256 mismatch"):
        aggregate_dual_deep_2tx_drills([d1, d_bad_sha])

    # Unlocked authority flag (resealed!)
    d_unlocked = copy.deepcopy(d2)
    d_unlocked["execution_eligible"] = True
    with pytest.raises(ValueError, match="unlocked authority"):
        aggregate_dual_deep_2tx_drills([d1, _reseal_doc(d_unlocked)])

    # real_state_only flipped to True (resealed!)
    d_real = copy.deepcopy(d2)
    d_real["real_state_only"] = True
    with pytest.raises(ValueError, match="redaction locks"):
        aggregate_dual_deep_2tx_drills([d1, _reseal_doc(d_real)])

    # Float injected (resealed!)
    d_float = copy.deepcopy(d2)
    d_float["fork_provenance"]["bribe_share_bps"] = 9000.5
    with pytest.raises(ValueError, match="floating-point"):
        aggregate_dual_deep_2tx_drills([d1, _reseal_doc(d_float)])

    # Failed invariants (0 dual splits executed -> all_invariants_passed is False)
    d_failed_inv = _build_verified_drill_report(
        fork_block_number=26_748_400,
        surges_wei=(24 * WAD,),
        per_surge_specs=[
            {
                "ek_gross": 400 * 10**15,
                "ws_gross": 380 * 10**15,
                "du_gross": 0,
                "ek_gas": 210_000,
                "ws_gas": 300_000,
                "tx1_gas": 0,
                "tx2_gas": 0,
                "du_executed": False,
            }
        ],
    )
    assert d_failed_inv["all_invariants_passed"] is False
    with pytest.raises(ValueError, match="failed invariants"):
        aggregate_dual_deep_2tx_drills([d_failed_inv])

    # Invalid threshold & source_file_sha256s
    with pytest.raises(ValueError, match=">= 1"):
        aggregate_dual_deep_2tx_drills([d1], recommend_1tx_savings_threshold_wei=0)
    with pytest.raises(TypeError, match="strict int"):
        aggregate_dual_deep_2tx_drills([d1], recommend_1tx_savings_threshold_wei=True)
    with pytest.raises(ValueError, match="length"):
        aggregate_dual_deep_2tx_drills([d1, d2], source_file_sha256s=[sha256_hex(b"one")])
    with pytest.raises(ValueError, match="64-char lowercase"):
        aggregate_dual_deep_2tx_drills([d1], source_file_sha256s=["not-a-sha"])


# ---------------------------------------------------------------------------
# 4. 20+ Raw & Resealed Tamper Matrix on verify_dual_deep_multiblock_replay_report
# ---------------------------------------------------------------------------


def test_verify_multiblock_report_raw_and_resealed_tamper_matrix() -> None:
    d1 = _build_verified_drill_report(fork_block_number=26_748_100)
    d2 = _build_verified_drill_report(fork_block_number=26_748_200)
    d3 = _build_verified_drill_report(fork_block_number=26_748_300)
    baseline = aggregate_dual_deep_2tx_drills(
        [d1, d2, d3],
        source_file_sha256s=[sha256_hex(b"1"), sha256_hex(b"2"), sha256_hex(b"3")],
    )
    assert verify_dual_deep_multiblock_replay_report(baseline) is True

    # Non-mapping / raw digest mismatch
    assert verify_dual_deep_multiblock_replay_report("not-a-mapping") is False
    bad_hash = copy.deepcopy(baseline)
    bad_hash["report_sha256"] = "0" * 64
    assert verify_dual_deep_multiblock_replay_report(bad_hash) is False

    # seal_dual_deep_multiblock_replay_report rejects floats & unlocked authority directly
    with pytest.raises(ValueError, match="floats"):
        seal_dual_deep_multiblock_replay_report({"x": 1.25})
    with pytest.raises(ValueError, match="unlocked authority"):
        seal_dual_deep_multiblock_replay_report({"nested": {"release_permitted": True}})

    def _mutate(fn: Any) -> dict[str, Any]:
        doc = copy.deepcopy(baseline)
        fn(doc)
        return _reseal_doc(doc)

    # 25+ resealed semantic & structural tamper cases — EVERY ONE must fail closed!
    tamper_cases: list[tuple[str, dict[str, Any]]] = [
        ("schema", _mutate(lambda d: d.update({"schema": "oasis.reth-dual-deep.v99"}))),
        ("extra_key", _mutate(lambda d: d.update({"extra_field": 1}))),
        ("missing_key", _mutate(lambda d: d.pop("disclaimer"))),
        ("shadow_only_false", _mutate(lambda d: d.update({"shadow_only": False}))),
        ("real_state_only_true", _mutate(lambda d: d.update({"real_state_only": True}))),
        ("raw_tx_unredacted", _mutate(lambda d: d.update({"raw_signed_tx_redacted": False}))),
        ("exec_eligible", _mutate(lambda d: d.update({"execution_eligible": True}))),
        ("release_permitted", _mutate(lambda d: d.update({"release_permitted": True}))),
        ("promotion_evaluated", _mutate(lambda d: d.update({"promotion_evaluated": True}))),
        (
            "counts_toward_5bps",
            _mutate(lambda d: d.update({"counts_toward_direct_5bps_gate": True})),
        ),
        (
            "nested_authority",
            _mutate(lambda d: d["summary"].update({"execution_eligible": True})),
        ),
        ("float_in_summary", _mutate(lambda d: d["summary"].update({"block_span": 200.0}))),
        (
            "prov_chain_id",
            _mutate(lambda d: d["provenance"].update({"chain_id": 8453})),
        ),
        (
            "prov_digest_mismatch",
            _mutate(lambda d: d["provenance"].update({"source_drills_digest_sha256": "a" * 64})),
        ),
        (
            "prov_dup_drill_sha",
            _mutate(
                lambda d: (
                    d["provenance"].update(
                        {
                            "source_drill_sha256s": [
                                d["provenance"]["source_drill_sha256s"][0],
                                d["provenance"]["source_drill_sha256s"][0],
                                d["provenance"]["source_drill_sha256s"][2],
                            ]
                        }
                    ),
                    d["provenance"].update(
                        {
                            "source_drills_digest_sha256": sha256_hex(
                                canonical_json(d["provenance"]["source_drill_sha256s"])
                            )
                        }
                    ),
                    d["per_block_summaries"][1].update(
                        {"source_drill_sha256": d["provenance"]["source_drill_sha256s"][0]}
                    ),
                )
            ),
        ),
        (
            "prov_cf_only_false",
            _mutate(lambda d: d["provenance"].update({"counterfactual_only": False})),
        ),
        (
            "prov_median_formula",
            _mutate(lambda d: d["provenance"].update({"median_formula": "wrong"})),
        ),
        (
            "blocks_unsorted",
            _mutate(
                lambda d: d["per_block_summaries"][1].update(
                    {"fork_block_number": d["per_block_summaries"][0]["fork_block_number"]}
                )
            ),
        ),
        (
            "block_bad_win_rate",
            _mutate(lambda d: d["per_block_summaries"][0].update({"dual_2tx_win_rate_bps": 9999})),
        ),
        (
            "block_bad_cf_savings",
            _mutate(
                lambda d: d["per_block_summaries"][0].update(
                    {"max_counterfactual_1tx_gas_savings_wei": "12345"}
                )
            ),
        ),
        (
            "surge_bad_headline_lo",
            _mutate(
                lambda d: d["per_surge_distributions"][0]["lowest_base_fee_headline"].update(
                    {"dual_2tx_wins_count": 0}
                )
            ),
        ),
        (
            "surge_bad_headline_hi",
            _mutate(
                lambda d: d["per_surge_distributions"][0]["highest_base_fee_headline"].update(
                    {"counterfactual_only": False}
                )
            ),
        ),
        (
            "cell_median_out_of_order",
            _mutate(
                lambda d: d["per_surge_distributions"][0]["per_base_fee"][0].update(
                    {"dual_2tx_gain_median_wei": "999999999999999999999999"}
                )
            ),
        ),
        (
            "summary_block_span",
            _mutate(lambda d: d["summary"].update({"block_span": 999})),
        ),
        (
            "summary_wins_mismatch",
            _mutate(lambda d: d["summary"].update({"dual_2tx_wins_total": 1})),
        ),
        (
            "summary_verdict_flipped",
            _mutate(
                lambda d: d["summary"].update(
                    {
                        "recommend_new_1tx_contract_entrypoint": True,
                        "architectural_verdict": VERDICT_REVIEW_1TX_ENTRYPOINT,
                    }
                )
            ),
        ),
        (
            "summary_rationale_tampered",
            _mutate(
                lambda d: d["summary"].update(
                    {"architectural_verdict_rationale": "tampered rationale"}
                )
            ),
        ),
    ]

    assert len(tamper_cases) >= 25
    for name, case in tamper_cases:
        assert verify_dual_deep_multiblock_replay_report(case) is False, (
            f"tamper case {name!r} unexpectedly passed verification"
        )
        with pytest.raises(ValueError, match="unverified"):
            render_dual_deep_multiblock_replay_markdown(case)


# ---------------------------------------------------------------------------
# 5. CLI Parsing, Single-Shot HTTPS eth_blockNumber, 3 Composable Modes & Safety
# ---------------------------------------------------------------------------


def test_parse_csv_int_list_and_url_redaction() -> None:
    assert parse_csv_int_list("2,30,60", name="--live-sample-offsets", min_value=0) == (2, 30, 60)
    assert parse_csv_int_list("0, 10", name="--live-sample-offsets", min_value=0) == (0, 10)
    for bad in ("", "2,,3", "2,2", "-1,2", "2.5", "abc"):
        with pytest.raises(ValueError):
            parse_csv_int_list(bad, name="--live-sample-offsets", min_value=0)

    assert redact_rpc_url("https://ethereum-rpc.publicnode.com") == (
        "https://ethereum-rpc.publicnode.com"
    )
    assert redact_rpc_url("https://rpc.example.com/v2/private-path-segment") == (
        "https://rpc.example.com/<redacted>"
    )
    with pytest.raises(ValueError, match="https"):
        redact_rpc_url("http://rpc.example.com")
    with pytest.raises(ValueError, match="userinfo"):
        redact_rpc_url("https://user@rpc.example.com")


def test_fetch_latest_block_number_once_success_and_fail_closed_zero_retries() -> None:
    seen_calls: list[tuple[str, bytes]] = []

    def _ok_post(url: str, body: bytes) -> tuple[int, bytes]:
        seen_calls.append((url, body))
        return 200, b'{"jsonrpc":"2.0","id":1,"result":"0x1982379"}'

    blk = fetch_latest_block_number_once(
        "https://rpc.example.com/private-route-abc",
        http_post=_ok_post,
    )
    assert blk == 0x1982379 == 26_747_769
    assert len(seen_calls) == 1
    assert json.loads(seen_calls[0][1]) == {
        "id": 1,
        "jsonrpc": "2.0",
        "method": "eth_blockNumber",
        "params": [],
    }

    # Zero retries on HTTP 429, RPC error, float JSON, bad hex, transport error, and redacts path!
    path_segment = "private-route-xyz-999"
    redacted_test_url = f"https://rpc.example.com/{path_segment}"

    for bad_post in (
        lambda _u, _b: (429, b'{"error":"rate limited"}'),
        lambda _u, _b: (503, b"unavailable"),
        lambda _u, _b: (200, b'{"jsonrpc":"2.0","id":1,"error":{"code":-32000,"message":"fail"}}'),
        lambda _u, _b: (200, b'{"jsonrpc":"2.0","id":2,"result":"0x10"}'),
        lambda _u, _b: (200, b'{"jsonrpc":"2.0","id":1,"result":1.5}'),
        lambda _u, _b: (200, b'{"jsonrpc":"2.0","id":1,"result":"0x0"}'),
        lambda _u, _b: (200, b'{"jsonrpc":"2.0","id":1,"result":"not-hex"}'),
    ):
        call_count = 0

        def _counting_post(u: str, b: bytes, fn: Any = bad_post) -> tuple[int, bytes]:
            nonlocal call_count
            call_count += 1
            return fn(u, b)

        with pytest.raises(RpcQueryError) as exc_info:
            fetch_latest_block_number_once(redacted_test_url, http_post=_counting_post)
        assert call_count == 1  # strictly zero retries!
        assert path_segment not in str(exc_info.value)
        assert "<redacted>" in str(exc_info.value)

    def _boom_post(_u: str, _b: bytes) -> tuple[int, bytes]:
        raise httpx.ConnectError("connection refused")

    with pytest.raises(RpcQueryError) as boom_info:
        fetch_latest_block_number_once(redacted_test_url, http_post=_boom_post)
    assert path_segment not in str(boom_info.value)


def test_cli_mode1_pure_offline_zero_rpc_and_refuses_overwrite_and_symlinks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _forbid_live(**_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("live Anvil runner must not be called in offline mode")

    def _forbid_rpc(*_args: Any, **_kwargs: Any) -> int:
        raise AssertionError("RPC query must not be called in offline mode")

    monkeypatch.setattr(cli_mod, "run_dual_deep_2tx_osaka_drill", _forbid_live)
    monkeypatch.setattr(cli_mod, "fetch_latest_block_number_once", _forbid_rpc)

    d1 = _build_verified_drill_report(fork_block_number=26_748_100)
    d2 = _build_verified_drill_report(fork_block_number=26_748_200)
    p1 = tmp_path / "drill_100.json"
    p2 = tmp_path / "drill_200.json"
    p1.write_bytes(canonical_json(d1) + b"\n")
    p2.write_bytes(canonical_json(d2) + b"\n")

    out_json = tmp_path / "multiblock.json"
    out_md = tmp_path / "multiblock.md"
    rc = main(
        [
            "--existing-drill-json",
            str(p2),
            "--existing-drill-json",
            str(p1),
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ]
    )
    assert rc == 0
    stdout_doc = json.loads(capsys.readouterr().out)
    assert stdout_doc["schema"] == MULTIBLOCK_REPLAY_SCHEMA
    assert stdout_doc["shadow_only"] is True
    assert stdout_doc["real_state_only"] is False
    assert stdout_doc["raw_signed_tx_redacted"] is True
    assert stdout_doc["execution_eligible"] is False
    assert stdout_doc["summary"]["blocks_evaluated_count"] == 2

    loaded = json.loads(out_json.read_text(encoding="utf-8"))
    assert verify_dual_deep_multiblock_replay_report(loaded) is True
    assert loaded["report_sha256"] == stdout_doc["report_sha256"]
    assert MULTIBLOCK_REPLAY_SCHEMA in out_md.read_text(encoding="utf-8")

    # Overwrite refusal (exit code 2)
    rc_dup = main(["--existing-drill-json", str(p1), "--output-json", str(out_json)])
    assert rc_dup == 2
    assert "error:" in capsys.readouterr().err

    # Symlink output & symlink ancestor & symlink input refusal
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    sym_dir = tmp_path / "symdir"
    sym_dir.symlink_to(real_dir)
    rc_sym_out = main(
        ["--existing-drill-json", str(p1), "--output-json", str(sym_dir / "out.json")]
    )
    assert rc_sym_out == 2
    assert "symlink" in capsys.readouterr().err

    sym_in = tmp_path / "sym_in.json"
    sym_in.symlink_to(p1)
    rc_sym_in = main(
        ["--existing-drill-json", str(sym_in), "--output-json", str(tmp_path / "out2.json")]
    )
    assert rc_sym_in == 2
    assert "symlink" in capsys.readouterr().err

    # Exclusive helper direct check
    direct_json = tmp_path / "direct.json"
    write_exclusive_canonical_json(direct_json, {"ok": 1})
    with pytest.raises(FileExistsError):
        write_exclusive_canonical_json(direct_json, {"ok": 2})
    direct_md = tmp_path / "direct.md"
    write_exclusive_markdown(direct_md, "# ok\n")
    with pytest.raises(FileExistsError):
        write_exclusive_markdown(direct_md, "# dup\n")


def test_cli_mode2_explicit_fork_blocks_mocked_live_runner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    recorded_calls: list[dict[str, Any]] = []

    def _fake_live_drill(**kwargs: Any) -> dict[str, Any]:
        recorded_calls.append(dict(kwargs))
        blk = int(kwargs["fork_block"])
        doc = _build_verified_drill_report(
            fork_block_number=blk,
            surges_wei=(24 * WAD, 48 * WAD),
            base_fees_wei=(50_000_000, 2_000_000_000),
            hardfork=str(kwargs["hardfork"]),
            anvil_backend=str(kwargs["anvil_backend"]),
        )
        out_p: Path = kwargs["out_path"]
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_bytes(canonical_json(doc) + b"\n")
        return doc

    monkeypatch.setattr(cli_mod, "run_dual_deep_2tx_osaka_drill", _fake_live_drill)

    per_block_dir = tmp_path / "per_block"
    out_json = tmp_path / "live_2blk.json"
    out_md = tmp_path / "live_2blk.md"

    rc = main(
        [
            "--fork-blocks",
            "26748313,26747144",
            "--per-block-dir",
            str(per_block_dir),
            "--anvil-backend",
            "docker",
            "--hardfork",
            "osaka",
            "--fork-url",
            "https://ethereum-rpc.publicnode.com",
            "--surge-deposits-eth",
            "24,48",
            "--base-fees-gwei",
            "0.05,2.0",
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ]
    )
    assert rc == 0
    _ = json.loads(capsys.readouterr().out)
    assert [c["fork_block"] for c in recorded_calls] == [26_747_144, 26_748_313]
    assert all(c["anvil_backend"] == "docker" and c["hardfork"] == "osaka" for c in recorded_calls)
    assert (per_block_dir / "dual_2tx_block_26747144.json").is_file()
    assert (per_block_dir / "dual_2tx_block_26748313.json").is_file()

    loaded = json.loads(out_json.read_text(encoding="utf-8"))
    assert verify_dual_deep_multiblock_replay_report(loaded) is True
    assert loaded["summary"]["blocks_evaluated_count"] == 2
    assert loaded["summary"]["block_number_min"] == 26_747_144
    assert loaded["summary"]["block_number_max"] == 26_748_313
    assert loaded["summary"]["block_span"] == 26_748_313 - 26_747_144
    assert out_md.is_file()


def test_cli_mode3_live_sample_offsets_composed_with_existing_drill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Existing drill from an earlier hour/day
    existing_blk = 26_747_000
    d_old = _build_verified_drill_report(fork_block_number=existing_blk)
    old_path = tmp_path / "old_drill.json"
    old_path.write_bytes(canonical_json(d_old) + b"\n")

    # Mock single-shot eth_blockNumber returning 26_749_000
    latest_blk = 26_749_000
    rpc_calls = 0

    def _fake_http_post(_url: str, _body: bytes) -> tuple[int, bytes]:
        nonlocal rpc_calls
        rpc_calls += 1
        return 200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": hex(latest_blk)}).encode()

    live_calls: list[int] = []

    def _fake_live_drill(**kwargs: Any) -> dict[str, Any]:
        blk = int(kwargs["fork_block"])
        live_calls.append(blk)
        doc = _build_verified_drill_report(fork_block_number=blk)
        out_p: Path = kwargs["out_path"]
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_bytes(canonical_json(doc) + b"\n")
        return doc

    monkeypatch.setattr(cli_mod, "run_dual_deep_2tx_osaka_drill", _fake_live_drill)

    parser = build_arg_parser()
    args = parser.parse_args(
        [
            "--existing-drill-json",
            str(old_path),
            "--live-sample-offsets",
            "2,30,60",
            "--per-block-dir",
            str(tmp_path / "per_block"),
            "--fork-url",
            "https://ethereum-rpc.publicnode.com",
            "--output-json",
            str(tmp_path / "composed.json"),
            "--output-md",
            str(tmp_path / "composed.md"),
        ]
    )
    report = execute_cli(args, http_post=_fake_http_post)
    assert rpc_calls == 1
    assert live_calls == [26_748_940, 26_748_970, 26_748_998]
    assert verify_dual_deep_multiblock_replay_report(report) is True
    assert report["summary"]["blocks_evaluated_count"] == 4
    assert [b["fork_block_number"] for b in report["per_block_summaries"]] == [
        26_747_000,
        26_748_940,
        26_748_970,
        26_748_998,
    ]


def test_cli_refuses_duplicate_blocks_and_grid_mismatch_before_launching_anvil(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    anvil_launched = 0

    def _forbid_anvil(**_kwargs: Any) -> dict[str, Any]:
        nonlocal anvil_launched
        anvil_launched += 1
        raise AssertionError("Anvil must NEVER launch on duplicate blocks or grid mismatch")

    monkeypatch.setattr(cli_mod, "run_dual_deep_2tx_osaka_drill", _forbid_anvil)

    d_100 = _build_verified_drill_report(fork_block_number=26_748_100)
    p_100 = tmp_path / "d100.json"
    p_100.write_bytes(canonical_json(d_100) + b"\n")
    per_dir = tmp_path / "per_block"
    parser = build_arg_parser()

    # 1. Overlap between --existing-drill-json and --fork-blocks
    args1 = parser.parse_args(
        [
            "--existing-drill-json",
            str(p_100),
            "--fork-blocks",
            "26748100,26748200",
            "--per-block-dir",
            str(per_dir),
            "--output-json",
            str(tmp_path / "out1.json"),
        ]
    )
    with pytest.raises(ValueError, match="duplicate block numbers"):
        execute_cli(args1)
    assert anvil_launched == 0

    # 2. Overlap between --existing-drill-json and --live-sample-offsets
    args2 = parser.parse_args(
        [
            "--existing-drill-json",
            str(p_100),
            "--live-sample-offsets",
            "10,20",
            "--per-block-dir",
            str(per_dir),
            "--output-json",
            str(tmp_path / "out2.json"),
        ]
    )
    with pytest.raises(ValueError, match="duplicate block number"):
        execute_cli(
            args2,
            http_post=lambda _u, _b: (
                200,
                json.dumps({"jsonrpc": "2.0", "id": 1, "result": hex(26_748_110)}).encode(),
            ),
        )
    assert anvil_launched == 0

    # 3. Overlap between --fork-blocks and --live-sample-offsets
    args3 = parser.parse_args(
        [
            "--fork-blocks",
            "26748500",
            "--live-sample-offsets",
            "5,10",
            "--per-block-dir",
            str(per_dir),
            "--output-json",
            str(tmp_path / "out3.json"),
        ]
    )
    with pytest.raises(ValueError, match="duplicate block number"):
        execute_cli(
            args3,
            http_post=lambda _u, _b: (
                200,
                json.dumps({"jsonrpc": "2.0", "id": 1, "result": hex(26_748_505)}).encode(),
            ),
        )
    assert anvil_launched == 0

    # 4. Grid mismatch: existing drills (24,48,72) vs live --surge-deposits-eth (24,48)
    args4 = parser.parse_args(
        [
            "--existing-drill-json",
            str(p_100),
            "--fork-blocks",
            "26748999",
            "--per-block-dir",
            str(per_dir),
            "--surge-deposits-eth",
            "24,48",
            "--output-json",
            str(tmp_path / "out4.json"),
        ]
    )
    with pytest.raises(ValueError, match="does not match existing drills"):
        execute_cli(args4)
    assert anvil_launched == 0

    # 5. Missing --per-block-dir when live blocks requested
    args5 = parser.parse_args(
        [
            "--fork-blocks",
            "26748999",
            "--output-json",
            str(tmp_path / "out5.json"),
        ]
    )
    with pytest.raises(ValueError, match="--per-block-dir is required"):
        execute_cli(args5)
    assert anvil_launched == 0

    # 6. Pre-existing per-block file refuses overwrite BEFORE launching Anvil!
    per_dir.mkdir(parents=True, exist_ok=True)
    (per_dir / "dual_2tx_block_26748999.json").write_text("{}", encoding="utf-8")
    args6 = parser.parse_args(
        [
            "--fork-blocks",
            "26748999",
            "--per-block-dir",
            str(per_dir),
            "--output-json",
            str(tmp_path / "out6.json"),
        ]
    )
    with pytest.raises(FileExistsError, match="refusing to overwrite"):
        execute_cli(args6)
    assert anvil_launched == 0
