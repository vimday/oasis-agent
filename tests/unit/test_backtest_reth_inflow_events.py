"""Unit tests for offline zero-RPC Rocket Pool rETH inflow-event (0d-4+d) backtest engine."""

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.burn_competition import (
    BURN_PANEL_SCHEMA,
    ETHER_DEPOSITED_TOPIC0,
    RETH_TOKEN,
    TOKENS_BURNED_TOPIC0,
    ReceiptLog,
    ReceiptRecord,
    compute_panel_sha256,
)
from oasis_agent.fastpath.ekubo_math import EKUBO_CORE
from oasis_agent.fastpath.reth_wsteth_hop import (
    ERC20_TRANSFER_TOPIC0,
    UNIV3_SWAP_TOPIC0,
    UNIV4_POOL_MANAGER,
    UNIV4_SWAP_TOPIC0,
    WSTETH_TOKEN,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts.analyze_reth_campaign_attribution import (
    CAMPAIGN_ATTRIBUTION_SCHEMA,
    ROUTE_CLASSES,
    seal_campaign_attribution_report,
    verify_campaign_attribution_report,
)
from scripts.backtest_reth_inflow_events import (
    COMPARISON_SOURCE_PROFILES,
    DEFAULT_ADDITIONAL_MINIPOOL_GAS_INCREMENT,
    DEFAULT_EKUBO_0D_GAS,
    DEFAULT_INVENTORY_0D_GAS,
    DEFAULT_MINIPOOL_GAS_INCREMENT,
    DEFAULT_WSTETH_0D_GAS,
    ELEVATED_BASE_FEE_WEI,
    HETEROGENEOUS_GAS_COMPARISON_SCHEMA,
    INFLOW_EVENT_BACKTEST_SCHEMA,
    INFLOW_SOURCE_PROFILES,
    MINIPOOL_BUCKETS,
    PBS_DRILL_SCHEMA,
    WAVE48_SOURCE_PROFILE_GAS_DEFAULTS,
    build_inflow_event_backtest,
    classify_receipt_route,
    compute_packed_counterfactual_gas,
    count_minipool_inflows,
    heterogeneous_source_gas_comparison,
    load_verified_pbs_drill,
    main,
    minipool_bucket_name,
    render_heterogeneous_gas_comparison_markdown,
    render_inflow_event_backtest_markdown,
    seal_inflow_event_backtest_report,
    verify_heterogeneous_gas_comparison_report,
    verify_reth_inflow_backtest_report,
)

_MINIPOOL_ADDR = "0x" + "11" * 20
_MINIPOOL_DIST_TOPIC0 = "0x" + "22" * 32
_UNIV3_POOL_ADDR = "0x" + "33" * 20
_TRACKED_BURNER = "0x" + "aa" * 20
_OTHER_BURNER = "0x" + "bb" * 20


def _tx_hash(idx: int) -> str:
    return f"0x{idx:064x}"


def _assert_no_floats(value: object, path: str = "$") -> None:
    assert not isinstance(value, float), f"float found at {path}"
    if isinstance(value, dict):
        for k, v in value.items():
            assert not isinstance(k, float), f"float key found at {path}"
            _assert_no_floats(v, f"{path}.{k}")
    elif isinstance(value, list | tuple):
        for i, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{i}]")


def _make_panel_dict(
    *,
    from_block: int = 26_690_312,
    to_block: int = 26_741_031,
    burns: list[dict[str, Any]],
    receipts: list[dict[str, Any]],
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema": BURN_PANEL_SCHEMA,
        "chain_id": 1,
        "source": "drpc-public",
        "head_block": to_block,
        "head_block_hash": "0x" + "ab" * 32,
        "from_block": from_block,
        "to_block": to_block,
        "retrieved_at": "2026-12-30T05:30:00Z",
        "requests_used": 0,
        "rpc_cost_usd": "0",
        "fault": None,
        "tracked_burner": _TRACKED_BURNER,
        "burns": burns,
        "receipts": receipts,
        "trace_probe": {
            "status": "skipped",
            "tx_hash": None,
            "coinbase_transfer_wei": None,
            "detail": "offline fixture",
        },
        "evidence": [],
        "execution_eligible": False,
        "release_permitted": False,
    }
    return {**body, "panel_sha256": compute_panel_sha256(body)}


def _build_rich_panel_dict() -> dict[str, Any]:
    """Build a deterministic panel covering 0d-4d_plus, all routes, and burn clustering."""
    from_block = 26_700_000
    to_block = 26_700_999  # block_span = 1,000

    # Receipts:
    # 1) tx1 (blk 26_700_010, tx_index=0): 0d inventory, gas=180k, bf=80M, pf=0, eff=80M
    #    decoy EtherDeposited from non-rETH contract must NOT count as minipool inflow!
    # 2) tx2 (blk 26_700_020, tx_index=0): 1d inventory, gas=275k, bf=400M, pf=50M, eff=450M
    # 3) tx3 (blk 26_700_020, tx_index=2): 1d Ekubo, gas=350k, bf=500M, pf=100M, eff=600M
    #    (same block as tx2 -> multi_burn_blocks)
    # 4) tx4 (blk 26_700_030, tx_index=5): 1d UniV4, gas=200k, bf=200M, pf=0, eff=200M
    #    (our packed ekubo 1d = 192_766 + 51_481 = 244_247 > 200_000 -> does NOT beat observed!)
    # 5) tx5 (blk 26_700_040, tx_index=1): 2d wstETH 2-hop, gas=450k, bf=350M, pf=25M, eff=375M
    # 6) tx6 (blk 26_700_050, tx_index=12): 2d UniV3, gas=320k, bf=150M, pf=10M, eff=160M
    #    (has TWO TokensBurned logs in same tx -> tests summing burns per tx + multi_burn_blocks)
    # 7) tx7 (blk 26_700_060, tx_index=3): 3d inventory, gas=390k, bf=250M, pf=5M, eff=255M
    # 8) tx8 (blk 26_700_070, tx_index=15): 5d (4d_plus) inv, gas=510k, bf=None, pf=None, eff=300M
    # 9) tx9 (blk 26_700_080, tx_index=6): unsampled burn (no receipt) -> 10 burns > 8 receipts
    burns = [
        {
            "block_number": 26_700_010,
            "tx_hash": _tx_hash(1),
            "tx_index": 0,
            "log_index": 1,
            "burner": _TRACKED_BURNER,
            "reth_wei": str(10**17),
            "eth_wei": str(11 * 10**16),
            "base_fee_wei": "80000000",
        },
        {
            "block_number": 26_700_020,
            "tx_hash": _tx_hash(2),
            "tx_index": 0,
            "log_index": 2,
            "burner": _TRACKED_BURNER,
            "reth_wei": str(2 * 10**17),
            "eth_wei": str(22 * 10**16),
            "base_fee_wei": "400000000",
        },
        {
            "block_number": 26_700_020,
            "tx_hash": _tx_hash(3),
            "tx_index": 2,
            "log_index": 5,
            "burner": _OTHER_BURNER,
            "reth_wei": str(3 * 10**17),
            "eth_wei": str(33 * 10**16),
            "base_fee_wei": "500000000",
        },
        {
            "block_number": 26_700_030,
            "tx_hash": _tx_hash(4),
            "tx_index": 5,
            "log_index": 1,
            "burner": _OTHER_BURNER,
            "reth_wei": str(4 * 10**17),
            "eth_wei": str(44 * 10**16),
            "base_fee_wei": "200000000",
        },
        {
            "block_number": 26_700_040,
            "tx_hash": _tx_hash(5),
            "tx_index": 1,
            "log_index": 3,
            "burner": _OTHER_BURNER,
            "reth_wei": str(5 * 10**17),
            "eth_wei": str(55 * 10**16),
            "base_fee_wei": "350000000",
        },
        {
            "block_number": 26_700_050,
            "tx_hash": _tx_hash(6),
            "tx_index": 12,
            "log_index": 1,
            "burner": _OTHER_BURNER,
            "reth_wei": str(10**17),
            "eth_wei": str(11 * 10**16),
            "base_fee_wei": "150000000",
        },
        {
            "block_number": 26_700_050,
            "tx_hash": _tx_hash(6),
            "tx_index": 12,
            "log_index": 4,
            "burner": _OTHER_BURNER,
            "reth_wei": str(15 * 10**16),
            "eth_wei": str(16 * 10**16),
            "base_fee_wei": "150000000",
        },
        {
            "block_number": 26_700_060,
            "tx_hash": _tx_hash(7),
            "tx_index": 3,
            "log_index": 2,
            "burner": _TRACKED_BURNER,
            "reth_wei": str(6 * 10**17),
            "eth_wei": str(66 * 10**16),
            "base_fee_wei": "250000000",
        },
        {
            "block_number": 26_700_070,
            "tx_hash": _tx_hash(8),
            "tx_index": 15,
            "log_index": 2,
            "burner": _TRACKED_BURNER,
            "reth_wei": str(7 * 10**17),
            "eth_wei": str(77 * 10**16),
            "base_fee_wei": None,
        },
        {
            "block_number": 26_700_080,
            "tx_hash": _tx_hash(9),
            "tx_index": 6,
            "log_index": 0,
            "burner": _OTHER_BURNER,
            "reth_wei": str(5 * 10**16),
            "eth_wei": str(55 * 10**15),
            "base_fee_wei": "100000000",
        },
    ]

    def _inflows(n: int) -> list[dict[str, str | None]]:
        logs: list[dict[str, str | None]] = []
        for _ in range(n):
            logs.append({"address": _MINIPOOL_ADDR, "topic0": _MINIPOOL_DIST_TOPIC0})
            logs.append({"address": RETH_TOKEN, "topic0": ETHER_DEPOSITED_TOPIC0})
        return logs

    receipts = [
        {
            "tx_hash": _tx_hash(1),
            "block_number": 26_700_010,
            "status": 1,
            "from": _TRACKED_BURNER,
            "to": RETH_TOKEN,
            "gas_used": 180_000,
            "effective_gas_price_wei": "80000000",
            "base_fee_wei": "80000000",
            "priority_fee_wei": "0",
            "logs": [
                # Decoy EtherDeposited on non-rETH address must be ignored.
                {"address": _MINIPOOL_ADDR, "topic0": ETHER_DEPOSITED_TOPIC0},
                {"address": RETH_TOKEN, "topic0": TOKENS_BURNED_TOPIC0},
            ],
        },
        {
            "tx_hash": _tx_hash(2),
            "block_number": 26_700_020,
            "status": 1,
            "from": _TRACKED_BURNER,
            "to": _TRACKED_BURNER,
            "gas_used": 275_000,
            "effective_gas_price_wei": "450000000",
            "base_fee_wei": "400000000",
            "priority_fee_wei": "50000000",
            "logs": [
                *_inflows(1),
                {"address": RETH_TOKEN, "topic0": TOKENS_BURNED_TOPIC0},
            ],
        },
        {
            "tx_hash": _tx_hash(3),
            "block_number": 26_700_020,
            "status": 1,
            "from": _OTHER_BURNER,
            "to": _OTHER_BURNER,
            "gas_used": 350_000,
            "effective_gas_price_wei": "600000000",
            "base_fee_wei": "500000000",
            "priority_fee_wei": "100000000",
            "logs": [
                *_inflows(1),
                {"address": EKUBO_CORE, "topic0": None},
                {"address": RETH_TOKEN, "topic0": TOKENS_BURNED_TOPIC0},
            ],
        },
        {
            "tx_hash": _tx_hash(4),
            "block_number": 26_700_030,
            "status": 1,
            "from": _OTHER_BURNER,
            "to": _OTHER_BURNER,
            "gas_used": 200_000,
            "effective_gas_price_wei": "200000000",
            "base_fee_wei": "200000000",
            "priority_fee_wei": "0",
            "logs": [
                *_inflows(1),
                {"address": UNIV4_POOL_MANAGER, "topic0": UNIV4_SWAP_TOPIC0},
                {"address": RETH_TOKEN, "topic0": TOKENS_BURNED_TOPIC0},
            ],
        },
        {
            "tx_hash": _tx_hash(5),
            "block_number": 26_700_040,
            "status": 1,
            "from": _OTHER_BURNER,
            "to": _OTHER_BURNER,
            "gas_used": 450_000,
            "effective_gas_price_wei": "375000000",
            "base_fee_wei": "350000000",
            "priority_fee_wei": "25000000",
            "logs": [
                *_inflows(2),
                {"address": EKUBO_CORE, "topic0": None},
                {"address": WSTETH_TOKEN, "topic0": ERC20_TRANSFER_TOPIC0},
                {"address": UNIV4_POOL_MANAGER, "topic0": UNIV4_SWAP_TOPIC0},
                {"address": RETH_TOKEN, "topic0": TOKENS_BURNED_TOPIC0},
            ],
        },
        {
            "tx_hash": _tx_hash(6),
            "block_number": 26_700_050,
            "status": 1,
            "from": _OTHER_BURNER,
            "to": _OTHER_BURNER,
            "gas_used": 320_000,
            "effective_gas_price_wei": "160000000",
            "base_fee_wei": "150000000",
            "priority_fee_wei": "10000000",
            "logs": [
                *_inflows(2),
                {"address": _UNIV3_POOL_ADDR, "topic0": UNIV3_SWAP_TOPIC0},
                {"address": RETH_TOKEN, "topic0": TOKENS_BURNED_TOPIC0},
            ],
        },
        {
            "tx_hash": _tx_hash(7),
            "block_number": 26_700_060,
            "status": 1,
            "from": _TRACKED_BURNER,
            "to": _TRACKED_BURNER,
            "gas_used": 390_000,
            "effective_gas_price_wei": "255000000",
            "base_fee_wei": "250000000",
            "priority_fee_wei": "5000000",
            "logs": [
                *_inflows(3),
                {"address": RETH_TOKEN, "topic0": TOKENS_BURNED_TOPIC0},
            ],
        },
        {
            "tx_hash": _tx_hash(8),
            "block_number": 26_700_070,
            "status": 1,
            "from": _TRACKED_BURNER,
            "to": _TRACKED_BURNER,
            "gas_used": 510_000,
            "effective_gas_price_wei": "300000000",
            "base_fee_wei": None,
            "priority_fee_wei": None,
            "logs": [
                *_inflows(5),
                {"address": RETH_TOKEN, "topic0": TOKENS_BURNED_TOPIC0},
            ],
        },
    ]
    return _make_panel_dict(
        from_block=from_block,
        to_block=to_block,
        burns=burns,
        receipts=receipts,
    )


def _sample_attribution_doc(
    *,
    from_block: int = 26_700_000,
    to_block: int = 26_700_999,
) -> dict[str, Any]:
    zero_rc = dict.fromkeys(ROUTE_CLASSES, 0)
    zero_shares = {rc: {"numerator": 0, "denominator": 1, "share_bps": 0} for rc in ROUTE_CLASSES}
    zero_burned = dict.fromkeys(ROUTE_CLASSES, "0")
    bf_bounds = (
        ("lt_0_1_gwei", "0", "100000000"),
        ("0_1_to_0_3_gwei", "100000000", "300000000"),
        ("0_3_to_0_6_gwei", "300000000", "600000000"),
        ("0_6_to_1_5_gwei", "600000000", "1500000000"),
        ("gte_1_5_gwei", "1500000000", None),
    )
    size_bounds = (
        ("lt_0_05_reth", "0", "50000000000000000"),
        ("0_05_to_0_2_reth", "50000000000000000", "200000000000000000"),
        ("0_2_to_1_0_reth", "200000000000000000", "1000000000000000000"),
        ("gte_1_0_reth", "1000000000000000000", None),
    )
    empty_bf = {
        name: {
            "min_wei": lo,
            "max_wei_exclusive": hi,
            "total_receipts": 0,
            "route_class_counts": dict(zero_rc),
            "route_class_share_bps": dict(zero_rc),
            "total_reth_burned_wei": "0",
        }
        for name, lo, hi in bf_bounds
    }
    empty_sz = {
        name: {
            "min_wei": lo,
            "max_wei_exclusive": hi,
            "total_receipts": 0,
            "route_class_counts": dict(zero_rc),
            "route_class_share_bps": dict(zero_rc),
            "total_reth_burned_wei": "0",
        }
        for name, lo, hi in size_bounds
    }
    report = seal_campaign_attribution_report(
        {
            "schema": CAMPAIGN_ATTRIBUTION_SCHEMA,
            "chain_id": 1,
            "requests_used": 0,
            "campaign_dir": "/tmp/campaign",
            "runs_scanned": 1,
            "raw_logs_verified_runs": 1,
            "from_block": from_block,
            "to_block": to_block,
            "run_digests": [
                {
                    "run_id": "0001",
                    "panel_file_sha256": "a" * 64,
                    "panel_sha256": "b" * 64,
                    "receipts_count": 0,
                    "raw_receipt_logs_available": True,
                }
            ],
            "summary": {
                "unique_receipts": 0,
                "conservation_verified_count": 0,
                "route_class_counts": dict(zero_rc),
                "route_class_share_bps": dict(zero_rc),
                "route_class_shares": zero_shares,
                "route_class_reth_burned_wei": dict(zero_burned),
                "total_reth_burned_wei": "0",
                "total_eth_redeemed_wei": "0",
                "direct_pool_counts": {},
                "wsteth_pool_pair_counts": {},
                "base_fee_regime_matrix": empty_bf,
                "burn_size_matrix": empty_sz,
                "unknown_burn_size_count": 0,
                "top_burners": [],
            },
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        }
    )
    assert verify_campaign_attribution_report(report)
    return report


def _sample_pbs_drill_doc(
    *,
    inventory_gas: int | None = 145_000,
    ekubo_gas: int | None = 190_000,
    wsteth_gas: int | None = 260_000,
    minipool_gas_benchmark: dict[str, Any] | None = None,
) -> dict[str, Any]:
    inv_exec: dict[str, Any] = (
        {
            "executed_on_fork": True,
            "status": 1,
            "gas_used": inventory_gas,
            "zero_wei_residuals": True,
            "dust_sentinel_preserved": True,
        }
        if inventory_gas is not None
        else {"executed_on_fork": False}
    )
    ekubo_exec: dict[str, Any] = (
        {
            "executed_on_fork": True,
            "status": 1,
            "gas_used": ekubo_gas,
            "zero_wei_residuals": True,
        }
        if ekubo_gas is not None
        else {"executed_on_fork": False}
    )
    wsteth_exec: dict[str, Any] = (
        {
            "executed_on_fork": True,
            "status": 1,
            "gas_used": wsteth_gas,
            "zero_wei_residuals": True,
        }
        if wsteth_gas is not None
        else {"executed_on_fork": False}
    )
    summary: dict[str, Any] = {
        "all_scenarios_passed": True,
        "all_invariants_passed": True,
        "self_bid_collisions_admitted": 0,
        "self_bid_collisions_prevented": 6,
        "executed_atomic_gas_used": {
            "atomic_ekubo": ekubo_gas,
            "atomic_wsteth_two_hop": wsteth_gas,
        },
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    if inventory_gas is not None:
        summary["executed_inventory_gas_used"] = inventory_gas
        summary["all_three_paths_executed_onchain"] = (
            ekubo_gas is not None and wsteth_gas is not None
        )

    body: dict[str, Any] = {
        "schema": PBS_DRILL_SCHEMA,
        "all_scenarios_passed": True,
        "all_invariants_passed": True,
        "self_bid_collisions_admitted": 0,
        "self_bid_collisions_prevented": 6,
        "raw_signed_tx_redacted": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
        "fork_provenance": {
            "hardfork": "osaka",
            "chain_id": 1,
            "fork_block_number": 26_742_094,
            "fork_block_hash": "0x" + "cd" * 32,
        },
        "scenarios": {
            "regime_low_base_fee": {
                "passed": True,
                "pbs_selection": {"executor_mode": "atomic_wsteth_two_hop"},
                "execution": wsteth_exec,
            },
            "regime_normal_base_fee": {
                "passed": True,
                "pbs_selection": {"executor_mode": "atomic_ekubo"},
                "execution": ekubo_exec,
            },
            "regime_high_base_fee_inventory": {
                "passed": True,
                "pbs_selection": {"executor_mode": "inventory"},
                "execution": inv_exec,
            },
        },
        "summary": summary,
    }
    if minipool_gas_benchmark is not None:
        body["minipool_gas_benchmark"] = minipool_gas_benchmark
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


def _sample_minipool_gas_benchmark(
    *,
    inv_0d: int = 147_475,
    inv_1d: int = 198_956,
    inv_2d: int | None = 243_888,
    ekubo_0d: int | None = 192_766,
    ekubo_1d: int | None = 244_312,
    ekubo_skipped: bool = False,
    wsteth_0d: int | None = 264_310,
    wsteth_1d: int | None = 315_868,
) -> dict[str, Any]:
    mp0 = "0x" + "11" * 20
    mp1 = "0x" + "22" * 20
    minipools = [mp0, mp1] if inv_2d is not None else [mp0]
    emp_1d = inv_1d - inv_0d
    emp_2d = None if inv_2d is None else (inv_2d - inv_0d)
    avg_2d = None if emp_2d is None else (emp_2d // 2)
    marg_2d = None if inv_2d is None else (inv_2d - inv_1d)

    def _inv_step(path_name: str, mps: list[str], gas_used: int) -> dict[str, Any]:
        return {
            "path": path_name,
            "calldata_bytes": 68 + 32 * len(mps),
            "minipools": mps,
            "tx_hash": _tx_hash(100 + len(mps)),
            "status": 1,
            "gas_used": gas_used,
            "reth_collateral_before_wei": 10**18,
            "reth_collateral_after_wei": 10**18,
            "reth_collateral_delta_wei": 0 if not mps else 356_250_000_000_000_000 * len(mps),
            "zero_wei_residuals": True,
            "dust_sentinel_preserved": True,
            "access_list_entries": 2,
            "simulation_admitted": True,
        }

    inv_section: dict[str, Any] = {
        "benchmarked": True,
        "passed": True,
        "base_fee_wei": 10_000_000,
        "zero_d_gas": inv_0d,
        "one_d_gas": inv_1d,
        "two_d_gas": inv_2d,
        "empirical_1d_increment_gas": emp_1d,
        "empirical_2d_increment_gas": emp_2d,
        "per_minipool_avg_2d_gas": avg_2d,
        "marginal_2nd_minipool_gas": marg_2d,
        "zero_d": _inv_step("executeInventoryBurnPacked", [], inv_0d),
        "one_d": _inv_step("executeInventoryBurnPacked1", [mp0], inv_1d),
        "two_d": (
            None if inv_2d is None else _inv_step("executeInventoryBurnPacked2", [mp0, mp1], inv_2d)
        ),
    }

    ekubo_section: dict[str, Any] | None
    if ekubo_skipped:
        ekubo_section = {
            "benchmarked": False,
            "passed": False,
            "skipped_reason": "live_quote_not_profitable",
            "live_quote_executable_positive_spread": False,
        }
    elif ekubo_0d is not None and ekubo_1d is not None:
        ekubo_section = {
            "benchmarked": True,
            "passed": True,
            "base_fee_wei": 10_000_000,
            "zero_d_gas": ekubo_0d,
            "one_d_gas": ekubo_1d,
            "empirical_1d_increment_gas": ekubo_1d - ekubo_0d,
            "zero_d": {
                "path": "executeAtomicBurnEkuboPacked",
                "calldata_bytes": 100,
                "minipools": [],
                "tx_hash": _tx_hash(200),
                "status": 1,
                "gas_used": ekubo_0d,
                "zero_wei_residuals": True,
                "simulation_admitted": True,
            },
            "one_d": {
                "path": "executeAtomicBurnEkuboPacked1",
                "calldata_bytes": 132,
                "minipools": [mp0],
                "tx_hash": _tx_hash(201),
                "status": 1,
                "gas_used": ekubo_1d,
                "zero_wei_residuals": True,
                "simulation_admitted": True,
            },
        }
    else:
        ekubo_section = None

    wsteth_section: dict[str, Any] | None
    if wsteth_0d is not None and wsteth_1d is not None:
        wsteth_section = {
            "benchmarked": True,
            "passed": True,
            "base_fee_wei": 10_000_000,
            "zero_d_gas": wsteth_0d,
            "one_d_gas": wsteth_1d,
            "empirical_1d_increment_gas": wsteth_1d - wsteth_0d,
            "zero_d": {
                "path": "executeAtomicBurnWstEthTwoHopPacked",
                "calldata_bytes": 164,
                "minipools": [],
                "tx_hash": _tx_hash(300),
                "status": 1,
                "gas_used": wsteth_0d,
                "zero_wei_residuals": True,
                "simulation_admitted": True,
                "wsteth_conservation_verified": True,
            },
            "one_d": {
                "path": "executeAtomicBurnWstEthTwoHopPacked1",
                "calldata_bytes": 196,
                "minipools": [mp0],
                "tx_hash": _tx_hash(301),
                "status": 1,
                "gas_used": wsteth_1d,
                "zero_wei_residuals": True,
                "simulation_admitted": True,
                "wsteth_conservation_verified": True,
            },
        }
    else:
        wsteth_section = None

    return {
        "enabled": True,
        "passed": True,
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
        "snapshot_block_number": 26_742_106,
        "snapshot_block_hash": "0x" + "ef" * 32,
        "minipools": minipools,
        "minipool_count": len(minipools),
        "fund_minipools_wei": 500_000_000_000_000_000,
        "use_access_list": True,
        "inventory": inv_section,
        "atomic_ekubo": ekubo_section,
        "atomic_wsteth_two_hop": wsteth_section,
    }


def _write_json(path: Path, doc: dict[str, Any]) -> Path:
    path.write_bytes(canonical_json(doc) + b"\n")
    return path


# ---------------------------------------------------------------------------
# Classification & bucketing unit tests
# ---------------------------------------------------------------------------


def test_minipool_counting_bucketing_and_route_classification() -> None:
    def _rec(logs: list[ReceiptLog]) -> ReceiptRecord:
        return ReceiptRecord(
            tx_hash=_tx_hash(99),
            block_number=26_700_000,
            status=1,
            from_address=_TRACKED_BURNER,
            to_address=RETH_TOKEN,
            gas_used=200_000,
            effective_gas_price_wei=100_000_000,
            base_fee_wei=100_000_000,
            priority_fee_wei=0,
            logs=tuple(logs),
        )

    assert minipool_bucket_name(0) == "0d"
    assert minipool_bucket_name(1) == "1d"
    assert minipool_bucket_name(2) == "2d"
    assert minipool_bucket_name(3) == "3d"
    assert minipool_bucket_name(4) == "4d_plus"
    assert minipool_bucket_name(19) == "4d_plus"
    with pytest.raises(ValueError):
        minipool_bucket_name(-1)

    inv = _rec(
        [
            ReceiptLog(address=_MINIPOOL_ADDR, topic0=_MINIPOOL_DIST_TOPIC0),
            ReceiptLog(address=_MINIPOOL_ADDR, topic0=ETHER_DEPOSITED_TOPIC0),  # decoy
            ReceiptLog(address=RETH_TOKEN, topic0=ETHER_DEPOSITED_TOPIC0),
            ReceiptLog(address=RETH_TOKEN, topic0=TOKENS_BURNED_TOPIC0),
        ]
    )
    assert count_minipool_inflows(inv) == 1
    assert classify_receipt_route(inv) == "inventory_only"

    ekubo = _rec(
        [
            ReceiptLog(address=EKUBO_CORE, topic0=None),
            ReceiptLog(address=RETH_TOKEN, topic0=TOKENS_BURNED_TOPIC0),
        ]
    )
    assert count_minipool_inflows(ekubo) == 0
    assert classify_receipt_route(ekubo) == "direct_eth_reth"

    v4 = _rec(
        [
            ReceiptLog(address=UNIV4_POOL_MANAGER, topic0=UNIV4_SWAP_TOPIC0),
            ReceiptLog(address=RETH_TOKEN, topic0=TOKENS_BURNED_TOPIC0),
        ]
    )
    assert classify_receipt_route(v4) == "direct_eth_reth"

    v3 = _rec(
        [
            ReceiptLog(address=_UNIV3_POOL_ADDR, topic0=UNIV3_SWAP_TOPIC0),
            ReceiptLog(address=RETH_TOKEN, topic0=TOKENS_BURNED_TOPIC0),
        ]
    )
    assert classify_receipt_route(v3) == "direct_eth_reth"

    two_hop = _rec(
        [
            ReceiptLog(address=EKUBO_CORE, topic0=None),
            ReceiptLog(address=WSTETH_TOKEN, topic0=ERC20_TRANSFER_TOPIC0),
            ReceiptLog(address=UNIV4_POOL_MANAGER, topic0=UNIV4_SWAP_TOPIC0),
            ReceiptLog(address=RETH_TOKEN, topic0=TOKENS_BURNED_TOPIC0),
        ]
    )
    assert classify_receipt_route(two_hop) == "wsteth_two_hop"


# ---------------------------------------------------------------------------
# Exact pure-integer stratification, clustering & counterfactual savings tests
# ---------------------------------------------------------------------------


def test_build_inflow_event_backtest_exact_metrics(tmp_path: Path) -> None:
    panel_path = _write_json(tmp_path / "panel.json", _build_rich_panel_dict())
    report = build_inflow_event_backtest(panel_json=panel_path)

    _assert_no_floats(report)
    assert verify_reth_inflow_backtest_report(report) is True
    assert report["schema"] == INFLOW_EVENT_BACKTEST_SCHEMA
    assert report["chain_id"] == 1
    assert report["requests_used"] == 0
    assert report["from_block"] == 26_700_000
    assert report["to_block"] == 26_700_999
    assert report["block_span"] == 1_000
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False

    # Gas model defaults (Wave 44/45 empirical Osaka block 26,742,094 dual-tier model)
    assert DEFAULT_INVENTORY_0D_GAS == 147_475
    assert DEFAULT_EKUBO_0D_GAS == 192_766
    assert DEFAULT_WSTETH_0D_GAS == 264_310
    assert DEFAULT_MINIPOOL_GAS_INCREMENT == 51_481
    assert DEFAULT_ADDITIONAL_MINIPOOL_GAS_INCREMENT == 44_932

    gm = report["gas_model"]
    assert gm["inventory_0d_gas"] == 147_475
    assert gm["ekubo_0d_gas"] == 192_766
    assert gm["wsteth_0d_gas"] == 264_310
    assert gm["minipool_gas_increment"] == 51_481
    assert gm["additional_minipool_gas_increment"] == 44_932
    assert gm["inventory_0d_gas_source"] == "default"
    assert gm["ekubo_0d_gas_source"] == "default"
    assert gm["wsteth_0d_gas_source"] == "default"
    assert gm["minipool_gas_increment_source"] == "default"
    assert gm["additional_minipool_gas_increment_source"] == "default"
    assert gm["elevated_base_fee_threshold_wei"] == ELEVATED_BASE_FEE_WEI

    # Headline dominance across 8 receipts: 0d=1, 1d=3, 2d=2, 3d=1, 4d_plus=1
    dom = report["inflow_dominance"]
    assert dom == {
        "total_receipts": 8,
        "zero_minipool_receipts": 1,
        "zero_minipool_share_bps": 1_250,
        "bundled_minipool_receipts": 7,
        "bundled_minipool_share_bps": 8_750,
        "single_minipool_receipts": 3,
        "single_minipool_share_bps": 3_750,
        "packed_0d_1d_coverage_receipts": 4,
        "packed_0d_1d_coverage_bps": 5_000,
        "packed_0d_1d_2d_coverage_receipts": 6,
        "packed_0d_1d_2d_coverage_bps": 7_500,
        "dominant_minipool_bucket": "1d",
    }

    # Per-bucket verification
    buckets = report["inflow_buckets"]
    assert tuple(buckets.keys()) == MINIPOOL_BUCKETS
    assert buckets["0d"]["receipts_count"] == 1
    assert buckets["0d"]["share_bps"] == 1_250
    assert buckets["0d"]["gas_used_stats"] == {
        "n": 1,
        "min": 180_000,
        "p25": 180_000,
        "median": 180_000,
        "p75": 180_000,
        "max": 180_000,
    }
    assert buckets["0d"]["median_base_fee_wei"] == 80_000_000
    assert buckets["0d"]["median_priority_fee_wei"] == 0
    assert buckets["0d"]["total_priority_fee_wei"] == "0"
    assert buckets["0d"]["top_of_block_tx_index_0_count"] == 1
    assert buckets["0d"]["early_block_tx_index_le_3_count"] == 1

    # 1d: gas [200_000, 275_000, 350_000], bf [200M, 400M, 500M], pf [0, 50M, 100M]
    # total priority paid = 275_000*50M + 350_000*100M + 200_000*0 = 48_750_000_000_000
    assert buckets["1d"]["receipts_count"] == 3
    assert buckets["1d"]["gas_used_stats"] == {
        "n": 3,
        "min": 200_000,
        "p25": 200_000,
        "median": 275_000,
        "p75": 350_000,
        "max": 350_000,
    }
    assert buckets["1d"]["median_base_fee_wei"] == 400_000_000
    assert buckets["1d"]["median_priority_fee_wei"] == 50_000_000
    assert buckets["1d"]["total_priority_fee_wei"] == str(
        275_000 * 50_000_000 + 350_000 * 100_000_000
    )
    assert buckets["1d"]["top_of_block_tx_index_0_count"] == 1
    assert buckets["1d"]["early_block_tx_index_le_3_count"] == 2

    # 2d: tx5 (0.5 rETH) + tx6 (0.1 + 0.15 = 0.25 rETH) = 0.75 rETH
    assert buckets["2d"]["receipts_count"] == 2
    assert buckets["2d"]["total_reth_burned_wei"] == str(75 * 10**16)
    assert buckets["2d"]["total_eth_redeemed_wei"] == str(82 * 10**16)
    assert buckets["4d_plus"]["receipts_count"] == 1
    assert buckets["4d_plus"]["median_base_fee_wei"] is None
    assert buckets["4d_plus"]["median_priority_fee_wei"] is None
    assert buckets["4d_plus"]["total_priority_fee_wei"] == "0"

    # Burn clustering: 10 burns in 8 unique blocks (blocks 26_700_020 and 26_700_050 have 2 each).
    cl = report["burn_clustering"]
    assert cl == {
        "total_burns": 10,
        "unique_burn_blocks": 8,
        "multi_burn_blocks": 2,
        "tx_index_0_count": 2,
        "tx_index_1_to_3_count": 3,
        "tx_index_4_to_10_count": 2,
        "tx_index_gt_10_count": 3,
        "block_span": 1_000,
        "burns_per_1000_blocks_bps": 100_000,
    }

    # Counterfactual packed gas edge (0d / 1d / 2d = 6 receipts) under dual-tier defaults:
    #   0d = base_0d, 1d = base_0d + 51_481, 2d = base_0d + 51_481 + 44_932 (= base_0d + 96_413)
    # tx1 (0d inv): our=147_475 vs obs=180_000 -> delta=-32_525, saved=32_525
    #   bf_sav=32_525*80M, eff_sav=32_525*80M, elev=0
    # tx2 (1d inv): our=198_956 vs obs=275_000 -> delta=-76_044, saved=76_044
    #   bf_sav=76_044*400M, eff_sav=76_044*450M, elev=76_044*400M
    # tx3 (1d ekubo): our=244_247 vs obs=350_000 -> delta=-105_753, saved=105_753
    #   bf_sav=105_753*500M, eff_sav=105_753*600M, elev=105_753*500M
    # tx4 (1d univ4->ekubo): our=244_247 vs obs=200_000 -> delta=+44_247, saved=0
    # tx5 (2d wsteth): our=264_310+51_481+44_932=360_723 vs obs=450_000 -> delta=-89_277
    #   bf_sav=89_277*350M, eff_sav=89_277*375M, elev=89_277*350M
    # tx6 (2d univ3->ekubo): our=192_766+51_481+44_932=289_179 vs obs=320_000 -> delta=-30_821
    #   bf_sav=30_821*150M, eff_sav=30_821*160M, elev=0
    cf = report["counterfactual_packed_gas_edge"]
    assert cf["is_counterfactual"] is True
    assert cf["executable_profit_guarantee"] is False
    assert cf["route_class_evaluated_counts"] == {
        "inventory_only": 2,
        "direct_eth_reth": 3,
        "wsteth_two_hop": 1,
    }

    b0 = cf["by_bucket"]["0d"]
    assert b0["receipts_evaluated"] == 1
    assert b0["gas_beats_observed_count"] == 1
    assert b0["gas_beats_observed_share_bps"] == 10_000
    assert b0["median_gas_delta"] == -32_525
    assert b0["total_base_fee_savings_wei"] == str(32_525 * 80_000_000)
    assert b0["total_effective_fee_savings_wei"] == str(32_525 * 80_000_000)
    assert b0["elevated_base_fee_ge_0_3_gwei_savings_wei"] == "0"

    b1 = cf["by_bucket"]["1d"]
    assert b1["receipts_evaluated"] == 3
    assert b1["gas_beats_observed_count"] == 2
    assert b1["gas_beats_observed_share_bps"] == 6_666
    assert b1["median_gas_delta"] == -76_044
    exp_1d_bf = 76_044 * 400_000_000 + 105_753 * 500_000_000
    exp_1d_eff = 76_044 * 450_000_000 + 105_753 * 600_000_000
    assert b1["total_base_fee_savings_wei"] == str(exp_1d_bf)
    assert b1["total_effective_fee_savings_wei"] == str(exp_1d_eff)
    assert b1["elevated_base_fee_ge_0_3_gwei_savings_wei"] == str(exp_1d_bf)

    b2 = cf["by_bucket"]["2d"]
    assert b2["receipts_evaluated"] == 2
    assert b2["gas_beats_observed_count"] == 2
    assert b2["gas_beats_observed_share_bps"] == 10_000
    # Lower median of [-89_277, -30_821] is -89_277
    assert b2["median_gas_delta"] == -89_277
    exp_2d_bf = 89_277 * 350_000_000 + 30_821 * 150_000_000
    exp_2d_eff = 89_277 * 375_000_000 + 30_821 * 160_000_000
    exp_2d_elev = 89_277 * 350_000_000
    assert b2["total_base_fee_savings_wei"] == str(exp_2d_bf)
    assert b2["total_effective_fee_savings_wei"] == str(exp_2d_eff)
    assert b2["elevated_base_fee_ge_0_3_gwei_savings_wei"] == str(exp_2d_elev)

    tot = cf["0d_to_2d_total"]
    assert tot["receipts_evaluated"] == 6
    assert tot["gas_beats_observed_count"] == 5
    assert tot["gas_beats_observed_share_bps"] == 8_333
    # Sorted deltas: [-105_753, -89_277, -76_044, -32_525, -30_821, +44_247] -> rank 3 = -76_044
    assert tot["median_gas_delta"] == -76_044
    assert tot["total_base_fee_savings_wei"] == str(32_525 * 80_000_000 + exp_1d_bf + exp_2d_bf)
    assert tot["total_effective_fee_savings_wei"] == str(
        32_525 * 80_000_000 + exp_1d_eff + exp_2d_eff
    )
    assert tot["elevated_base_fee_ge_0_3_gwei_savings_wei"] == str(exp_1d_bf + exp_2d_elev)


def test_compute_packed_counterfactual_gas_dual_tier_exact() -> None:
    assert (
        compute_packed_counterfactual_gas(
            147_475,
            0,
            minipool_gas_increment=51_481,
            additional_minipool_gas_increment=44_932,
        )
        == 147_475
    )
    assert (
        compute_packed_counterfactual_gas(
            147_475,
            1,
            minipool_gas_increment=51_481,
            additional_minipool_gas_increment=44_932,
        )
        == 198_956
    )
    assert (
        compute_packed_counterfactual_gas(
            147_475,
            2,
            minipool_gas_increment=51_481,
            additional_minipool_gas_increment=44_932,
        )
        == 243_888
    )
    assert (
        compute_packed_counterfactual_gas(
            147_475,
            3,
            minipool_gas_increment=51_481,
            additional_minipool_gas_increment=44_932,
        )
        == 147_475 + 51_481 + 2 * 44_932
    )
    assert (
        compute_packed_counterfactual_gas(
            147_475,
            2,
            minipool_gas_increment=0,
            additional_minipool_gas_increment=0,
        )
        == 147_475
    )
    with pytest.raises(ValueError):
        compute_packed_counterfactual_gas(
            147_475,
            -1,
            minipool_gas_increment=51_481,
            additional_minipool_gas_increment=44_932,
        )
    with pytest.raises(ValueError):
        compute_packed_counterfactual_gas(
            147_475,
            2,
            minipool_gas_increment=51_481,
            additional_minipool_gas_increment=-1,
        )
    with pytest.raises(ValueError):
        compute_packed_counterfactual_gas(
            147_475,
            2,
            minipool_gas_increment=True,  # type: ignore[arg-type]
            additional_minipool_gas_increment=44_932,
        )


def test_empty_panel_and_markdown_determinism(tmp_path: Path) -> None:
    empty_panel = _make_panel_dict(
        from_block=26_700_000, to_block=26_700_099, burns=[], receipts=[]
    )
    panel_path = _write_json(tmp_path / "empty_panel.json", empty_panel)
    report = build_inflow_event_backtest(panel_json=panel_path)

    _assert_no_floats(report)
    assert verify_reth_inflow_backtest_report(report) is True
    assert report["inflow_dominance"]["total_receipts"] == 0
    assert report["inflow_dominance"]["dominant_minipool_bucket"] is None
    assert report["counterfactual_packed_gas_edge"]["0d_to_2d_total"]["median_gas_delta"] is None
    assert report["burn_clustering"]["total_burns"] == 0

    md1 = render_inflow_event_backtest_markdown(report)
    md2 = render_inflow_event_backtest_markdown(report)
    assert md1 == md2
    assert "execution_eligible=false" in md1
    assert "Counterfactual Disclaimer" in md1
    assert "minipool_gas_increment=51,481" in md1
    assert "additional_minipool_gas_increment=44,932" in md1


# ---------------------------------------------------------------------------
# Optional attribution + PBS drill loading & gas override precedence
# ---------------------------------------------------------------------------


def test_attribution_and_pbs_drill_override_precedence(tmp_path: Path) -> None:
    panel_path = _write_json(tmp_path / "panel.json", _build_rich_panel_dict())
    attr_path = _write_json(tmp_path / "attr.json", _sample_attribution_doc())
    pbs_path = _write_json(
        tmp_path / "pbs.json",
        _sample_pbs_drill_doc(inventory_gas=145_000, ekubo_gas=190_000, wsteth_gas=260_000),
    )

    # 1) Legacy PBS drill (no minipool_gas_benchmark) overrides 0d defaults; increments default.
    rep_pbs = build_inflow_event_backtest(
        panel_json=panel_path,
        attribution_json=attr_path,
        pbs_drill_json=pbs_path,
    )
    assert verify_reth_inflow_backtest_report(rep_pbs) is True
    gm = rep_pbs["gas_model"]
    assert gm["inventory_0d_gas"] == 145_000
    assert gm["inventory_0d_gas_source"] == "pbs_drill"
    assert gm["ekubo_0d_gas"] == 190_000
    assert gm["ekubo_0d_gas_source"] == "pbs_drill"
    assert gm["wsteth_0d_gas"] == 260_000
    assert gm["wsteth_0d_gas_source"] == "pbs_drill"
    assert gm["minipool_gas_increment"] == DEFAULT_MINIPOOL_GAS_INCREMENT
    assert gm["minipool_gas_increment_source"] == "default"
    assert gm["additional_minipool_gas_increment"] == DEFAULT_ADDITIONAL_MINIPOOL_GAS_INCREMENT
    assert gm["additional_minipool_gas_increment_source"] == "default"
    assert rep_pbs["input_digests"]["attribution"]["exact_block_range_match"] is True
    assert rep_pbs["input_digests"]["pbs_drill"]["hardfork"] == "osaka"

    # 2) Flat CLI minipool override (--minipool-gas-increment only) reuses value for 2nd+ too.
    rep_cli = build_inflow_event_backtest(
        panel_json=panel_path,
        attribution_json=attr_path,
        pbs_drill_json=pbs_path,
        inventory_0d_gas=140_000,
        minipool_gas_increment=17_000,
    )
    assert verify_reth_inflow_backtest_report(rep_cli) is True
    gm_cli = rep_cli["gas_model"]
    assert gm_cli["inventory_0d_gas"] == 140_000
    assert gm_cli["inventory_0d_gas_source"] == "cli_override"
    assert gm_cli["ekubo_0d_gas"] == 190_000
    assert gm_cli["ekubo_0d_gas_source"] == "pbs_drill"
    assert gm_cli["minipool_gas_increment"] == 17_000
    assert gm_cli["minipool_gas_increment_source"] == "cli_override"
    assert gm_cli["additional_minipool_gas_increment"] == 17_000
    assert gm_cli["additional_minipool_gas_increment_source"] == "cli_override"
    # Verify 2d wsteth uses flat 260_000 + 17_000 + 17_000 = 294_000 -> delta = 294_000 - 450_000
    assert (
        rep_cli["counterfactual_packed_gas_edge"]["by_bucket"]["2d"]["median_gas_delta"]
        == 294_000 - 450_000
    )

    # 3) Dual-tier CLI overrides set 1st and 2nd+ independently.
    rep_dual = build_inflow_event_backtest(
        panel_json=panel_path,
        pbs_drill_json=pbs_path,
        minipool_gas_increment=50_000,
        additional_minipool_gas_increment=40_000,
    )
    assert verify_reth_inflow_backtest_report(rep_dual) is True
    gm_dual = rep_dual["gas_model"]
    assert gm_dual["minipool_gas_increment"] == 50_000
    assert gm_dual["minipool_gas_increment_source"] == "cli_override"
    assert gm_dual["additional_minipool_gas_increment"] == 40_000
    assert gm_dual["additional_minipool_gas_increment_source"] == "cli_override"
    # 2d wsteth = 260_000 + 50_000 + 40_000 = 350_000 -> delta = -100_000
    # 2d ekubo  = 190_000 + 50_000 + 40_000 = 280_000 -> delta = -40_000
    assert rep_dual["counterfactual_packed_gas_edge"]["by_bucket"]["2d"]["median_gas_delta"] == (
        -100_000
    )

    # 4) Overriding ONLY additional_minipool_gas_increment leaves 1st increment untouched.
    rep_add_only = build_inflow_event_backtest(
        panel_json=panel_path,
        additional_minipool_gas_increment=41_000,
    )
    assert rep_add_only["gas_model"]["minipool_gas_increment"] == DEFAULT_MINIPOOL_GAS_INCREMENT
    assert rep_add_only["gas_model"]["minipool_gas_increment_source"] == "default"
    assert rep_add_only["gas_model"]["additional_minipool_gas_increment"] == 41_000
    assert rep_add_only["gas_model"]["additional_minipool_gas_increment_source"] == "cli_override"

    # 5) Legacy PBS drill without on-chain inventory execution falls back to default for inventory.
    pbs_legacy = _write_json(
        tmp_path / "pbs_legacy.json",
        _sample_pbs_drill_doc(inventory_gas=None, ekubo_gas=191_000, wsteth_gas=261_000),
    )
    rep_leg = build_inflow_event_backtest(panel_json=panel_path, pbs_drill_json=pbs_legacy)
    assert rep_leg["gas_model"]["inventory_0d_gas"] == DEFAULT_INVENTORY_0D_GAS
    assert rep_leg["gas_model"]["inventory_0d_gas_source"] == "default"
    assert rep_leg["gas_model"]["ekubo_0d_gas"] == 191_000
    assert rep_leg["gas_model"]["ekubo_0d_gas_source"] == "pbs_drill"


def test_wave44_minipool_gas_benchmark_auto_ingestion_and_override_precedence(
    tmp_path: Path,
) -> None:
    panel_path = _write_json(tmp_path / "panel.json", _build_rich_panel_dict())

    # 1) Full Wave 44 2d benchmark where scenarios executed 1d/2d gas (243_888 / 244_312 / 315_868),
    #    while minipool_gas_benchmark records exact same-snapshot 0d/1d/2d values.
    bench_2d = _sample_minipool_gas_benchmark(
        inv_0d=147_500,
        inv_1d=199_100,  # +51_600
        inv_2d=244_200,  # +45_100 marginal, +96_700 total 2d
        ekubo_0d=192_800,
        ekubo_1d=244_400,
        wsteth_0d=264_400,
        wsteth_1d=316_000,
    )
    pbs_2d_path = _write_json(
        tmp_path / "pbs_w44_2d.json",
        _sample_pbs_drill_doc(
            inventory_gas=244_200,
            ekubo_gas=244_400,
            wsteth_gas=316_000,
            minipool_gas_benchmark=bench_2d,
        ),
    )
    extracted, _ = load_verified_pbs_drill(pbs_2d_path)
    assert extracted == {
        "inventory": 147_500,
        "atomic_ekubo": 192_800,
        "atomic_wsteth_two_hop": 264_400,
        "minipool_gas_increment": 51_600,
        "additional_minipool_gas_increment": 45_100,
    }

    rep_w44 = build_inflow_event_backtest(panel_json=panel_path, pbs_drill_json=pbs_2d_path)
    _assert_no_floats(rep_w44)
    assert verify_reth_inflow_backtest_report(rep_w44) is True
    gm = rep_w44["gas_model"]
    assert gm["inventory_0d_gas"] == 147_500
    assert gm["inventory_0d_gas_source"] == "pbs_drill"
    assert gm["ekubo_0d_gas"] == 192_800
    assert gm["ekubo_0d_gas_source"] == "pbs_drill"
    assert gm["wsteth_0d_gas"] == 264_400
    assert gm["wsteth_0d_gas_source"] == "pbs_drill"
    assert gm["minipool_gas_increment"] == 51_600
    assert gm["minipool_gas_increment_source"] == "pbs_drill"
    assert gm["additional_minipool_gas_increment"] == 45_100
    assert gm["additional_minipool_gas_increment_source"] == "pbs_drill"

    # 2d wsteth: 264_400 + 51_600 + 45_100 = 361_100 vs obs 450_000 -> delta = -88_900
    assert rep_w44["counterfactual_packed_gas_edge"]["by_bucket"]["2d"]["median_gas_delta"] == (
        -88_900
    )
    md = render_inflow_event_backtest_markdown(rep_w44)
    assert "`minipool_gas_increment=51,600` (1st, `pbs_drill`)" in md
    assert "`additional_minipool_gas_increment=45,100` (2nd+, `pbs_drill`)" in md

    # 2) Flat CLI override (--minipool-gas-increment only) overrides BOTH benchmark increments.
    rep_flat = build_inflow_event_backtest(
        panel_json=panel_path,
        pbs_drill_json=pbs_2d_path,
        minipool_gas_increment=48_000,
    )
    assert rep_flat["gas_model"]["minipool_gas_increment"] == 48_000
    assert rep_flat["gas_model"]["minipool_gas_increment_source"] == "cli_override"
    assert rep_flat["gas_model"]["additional_minipool_gas_increment"] == 48_000
    assert rep_flat["gas_model"]["additional_minipool_gas_increment_source"] == "cli_override"

    # 3) Partial CLI override (--additional-minipool-gas-increment only) keeps 1st from pbs_drill.
    rep_part = build_inflow_event_backtest(
        panel_json=panel_path,
        pbs_drill_json=pbs_2d_path,
        additional_minipool_gas_increment=42_000,
    )
    assert rep_part["gas_model"]["minipool_gas_increment"] == 51_600
    assert rep_part["gas_model"]["minipool_gas_increment_source"] == "pbs_drill"
    assert rep_part["gas_model"]["additional_minipool_gas_increment"] == 42_000
    assert rep_part["gas_model"]["additional_minipool_gas_increment_source"] == "cli_override"

    # 4) 1d-only benchmark (two_d_gas is None) falls back additional_minipool_gas_increment -> 1d.
    bench_1d = _sample_minipool_gas_benchmark(
        inv_0d=147_475,
        inv_1d=198_956,
        inv_2d=None,
        ekubo_skipped=True,
        wsteth_0d=264_310,
        wsteth_1d=315_868,
    )
    pbs_1d_path = _write_json(
        tmp_path / "pbs_w44_1d.json",
        _sample_pbs_drill_doc(
            inventory_gas=None,
            ekubo_gas=None,
            wsteth_gas=315_868,
            minipool_gas_benchmark=bench_1d,
        ),
    )
    rep_1d = build_inflow_event_backtest(panel_json=panel_path, pbs_drill_json=pbs_1d_path)
    gm_1d = rep_1d["gas_model"]
    assert gm_1d["inventory_0d_gas"] == 147_475
    assert gm_1d["inventory_0d_gas_source"] == "pbs_drill"
    assert gm_1d["ekubo_0d_gas"] == DEFAULT_EKUBO_0D_GAS
    assert gm_1d["ekubo_0d_gas_source"] == "default"
    assert gm_1d["wsteth_0d_gas"] == 264_310
    assert gm_1d["wsteth_0d_gas_source"] == "pbs_drill"
    assert gm_1d["minipool_gas_increment"] == 51_481
    assert gm_1d["minipool_gas_increment_source"] == "pbs_drill"
    assert gm_1d["additional_minipool_gas_increment"] == 51_481
    assert gm_1d["additional_minipool_gas_increment_source"] == "pbs_drill"


@pytest.mark.parametrize(
    "tamper_case",
    [
        "benchmark_is_null",
        "benchmark_not_enabled",
        "benchmark_not_passed",
        "benchmark_unlocked_execution_eligible",
        "benchmark_missing_authority_flag",
        "benchmark_shadow_only_false",
        "inv_missing",
        "inv_not_benchmarked",
        "inv_not_passed",
        "inv_zero_d_gas_zero",
        "inv_one_d_lt_zero_d",
        "inv_emp_1d_mismatch",
        "inv_two_d_lt_one_d",
        "inv_emp_2d_mismatch",
        "inv_marginal_2d_mismatch",
        "inv_avg_2d_mismatch",
        "inv_null_two_d_with_nonnull_marginal",
        "inv_step_gas_mismatch",
        "inv_step_status_reverted",
        "inv_step_dust_not_preserved",
        "inv_step_minipools_len_mismatch",
        "atomic_benchmarked_failed",
        "atomic_skipped_but_passed",
        "atomic_emp_1d_mismatch",
        "atomic_wsteth_conservation_false",
        "minipool_count_mismatch",
    ],
)
def test_load_verified_pbs_drill_refuses_tampered_minipool_gas_benchmark(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    bench: Any = _sample_minipool_gas_benchmark()
    if tamper_case == "benchmark_is_null":
        bench = None
    elif tamper_case == "benchmark_not_enabled":
        bench["enabled"] = False
    elif tamper_case == "benchmark_not_passed":
        bench["passed"] = False
    elif tamper_case == "benchmark_unlocked_execution_eligible":
        bench["execution_eligible"] = True
    elif tamper_case == "benchmark_missing_authority_flag":
        del bench["release_permitted"]
    elif tamper_case == "benchmark_shadow_only_false":
        bench["shadow_only"] = False
    elif tamper_case == "inv_missing":
        bench["inventory"] = None
    elif tamper_case == "inv_not_benchmarked":
        bench["inventory"]["benchmarked"] = False
    elif tamper_case == "inv_not_passed":
        bench["inventory"]["passed"] = False
    elif tamper_case == "inv_zero_d_gas_zero":
        bench["inventory"]["zero_d_gas"] = 0
        bench["inventory"]["empirical_1d_increment_gas"] = bench["inventory"]["one_d_gas"]
    elif tamper_case == "inv_one_d_lt_zero_d":
        bench["inventory"]["one_d_gas"] = bench["inventory"]["zero_d_gas"] - 1
    elif tamper_case == "inv_emp_1d_mismatch":
        bench["inventory"]["empirical_1d_increment_gas"] += 1
    elif tamper_case == "inv_two_d_lt_one_d":
        bench["inventory"]["two_d_gas"] = bench["inventory"]["one_d_gas"] - 1
    elif tamper_case == "inv_emp_2d_mismatch":
        bench["inventory"]["empirical_2d_increment_gas"] += 1
    elif tamper_case == "inv_marginal_2d_mismatch":
        bench["inventory"]["marginal_2nd_minipool_gas"] += 1
    elif tamper_case == "inv_avg_2d_mismatch":
        bench["inventory"]["per_minipool_avg_2d_gas"] += 1
    elif tamper_case == "inv_null_two_d_with_nonnull_marginal":
        bench["inventory"]["two_d_gas"] = None
        bench["inventory"]["empirical_2d_increment_gas"] = None
        bench["inventory"]["per_minipool_avg_2d_gas"] = None
        bench["inventory"]["two_d"] = None
        bench["inventory"]["marginal_2nd_minipool_gas"] = 44_932
    elif tamper_case == "inv_step_gas_mismatch":
        bench["inventory"]["one_d"]["gas_used"] += 1
    elif tamper_case == "inv_step_status_reverted":
        bench["inventory"]["two_d"]["status"] = 0
    elif tamper_case == "inv_step_dust_not_preserved":
        bench["inventory"]["one_d"]["dust_sentinel_preserved"] = False
    elif tamper_case == "inv_step_minipools_len_mismatch":
        bench["inventory"]["two_d"]["minipools"] = ["0x" + "11" * 20]
    elif tamper_case == "atomic_benchmarked_failed":
        bench["atomic_ekubo"]["passed"] = False
    elif tamper_case == "atomic_skipped_but_passed":
        bench["atomic_ekubo"] = {"benchmarked": False, "passed": True}
    elif tamper_case == "atomic_emp_1d_mismatch":
        bench["atomic_wsteth_two_hop"]["empirical_1d_increment_gas"] -= 1
    elif tamper_case == "atomic_wsteth_conservation_false":
        bench["atomic_wsteth_two_hop"]["one_d"]["wsteth_conservation_verified"] = False
    elif tamper_case == "minipool_count_mismatch":
        bench["minipool_count"] = 1

    doc = _sample_pbs_drill_doc()
    body = {k: v for k, v in doc.items() if k != "report_sha256"}
    body["minipool_gas_benchmark"] = bench
    sealed = {**body, "report_sha256": sha256_hex(canonical_json(body))}
    bad_path = _write_json(tmp_path / f"pbs_bad_{tamper_case}.json", sealed)
    with pytest.raises(ValueError):
        load_verified_pbs_drill(bad_path)


def test_refuses_mismatched_or_tampered_inputs(tmp_path: Path) -> None:
    panel_path = _write_json(tmp_path / "panel.json", _build_rich_panel_dict())

    # Attribution out of panel block range
    bad_range_attr = _write_json(
        tmp_path / "attr_bad_range.json",
        _sample_attribution_doc(from_block=26_699_000, to_block=26_700_999),
    )
    with pytest.raises(ValueError, match="block range"):
        build_inflow_event_backtest(panel_json=panel_path, attribution_json=bad_range_attr)

    # Tampered attribution report_sha256
    tampered_attr = _sample_attribution_doc()
    tampered_attr["runs_scanned"] = 2
    bad_sha_attr = _write_json(tmp_path / "attr_bad_sha.json", tampered_attr)
    with pytest.raises(ValueError, match="verify_campaign_attribution_report"):
        build_inflow_event_backtest(panel_json=panel_path, attribution_json=bad_sha_attr)

    # Tampered PBS drill report_sha256
    bad_pbs = _sample_pbs_drill_doc()
    bad_pbs["self_bid_collisions_prevented"] = 99
    bad_pbs_path = _write_json(tmp_path / "pbs_bad_sha.json", bad_pbs)
    with pytest.raises(ValueError, match="report_sha256 mismatch"):
        build_inflow_event_backtest(panel_json=panel_path, pbs_drill_json=bad_pbs_path)

    # PBS drill with failed scenario
    failed_pbs = _sample_pbs_drill_doc()
    failed_pbs["all_scenarios_passed"] = False
    failed_pbs["summary"]["all_scenarios_passed"] = False
    failed_pbs["report_sha256"] = sha256_hex(
        canonical_json({k: v for k, v in failed_pbs.items() if k != "report_sha256"})
    )
    failed_pbs_path = _write_json(tmp_path / "pbs_failed.json", failed_pbs)
    with pytest.raises(ValueError, match="pass all scenarios"):
        build_inflow_event_backtest(panel_json=panel_path, pbs_drill_json=failed_pbs_path)

    # Tampered panel_sha256
    bad_panel = _build_rich_panel_dict()
    bad_panel["requests_used"] = 5
    bad_panel_path = _write_json(tmp_path / "bad_panel.json", bad_panel)
    with pytest.raises(ValueError, match="panel_sha256 mismatch"):
        build_inflow_event_backtest(panel_json=bad_panel_path)


# ---------------------------------------------------------------------------
# Fail-closed verifier tamper matrix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_sha256",
        "bad_schema",
        "bad_chain_id",
        "nonzero_requests",
        "unlock_execution_eligible",
        "unlock_release_permitted",
        "unlock_promotion_evaluated",
        "unlock_direct_gate",
        "float_in_gas_model",
        "bool_as_int_count",
        "bad_block_span",
        "bad_bucket_share_bps",
        "bad_bucket_sum",
        "bad_bundled_count",
        "bad_cov_012",
        "bad_dominant_bucket",
        "non_monotonic_quantiles",
        "tx0_exceeds_tx_le3",
        "bad_burn_clustering_rate",
        "bad_burn_clustering_pigeonhole",
        "bad_tx_index_partition",
        "cf_not_counterfactual",
        "cf_profit_guarantee",
        "cf_route_counts_mismatch",
        "cf_bucket_eval_mismatch",
        "cf_elevated_exceeds_base_fee",
        "cf_base_fee_exceeds_effective",
        "cf_total_savings_mismatch",
        "extra_top_level_key",
        "half_key_only_additional_inc",
        "half_key_only_additional_src",
        "negative_additional_inc",
        "bool_additional_inc",
        "invalid_additional_inc_source",
        "invalid_mp_inc_source",
        "extra_gas_model_key",
    ],
)
def test_verify_reth_inflow_backtest_report_refuses_tampering(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    panel_path = _write_json(tmp_path / "panel.json", _build_rich_panel_dict())
    base = build_inflow_event_backtest(panel_json=panel_path)
    doc = copy.deepcopy(base)

    reseal = True
    if tamper_case == "bad_sha256":
        doc["report_sha256"] = "0" * 64
        reseal = False
    elif tamper_case == "bad_schema":
        doc["schema"] = "oasis.reth-inflow-event-backtest.v999"
    elif tamper_case == "bad_chain_id":
        doc["chain_id"] = 8453
    elif tamper_case == "nonzero_requests":
        doc["requests_used"] = 1
    elif tamper_case == "unlock_execution_eligible":
        doc["execution_eligible"] = True
    elif tamper_case == "unlock_release_permitted":
        doc["release_permitted"] = True
    elif tamper_case == "unlock_promotion_evaluated":
        doc["promotion_evaluated"] = True
    elif tamper_case == "unlock_direct_gate":
        doc["counts_toward_direct_5bps_gate"] = True
    elif tamper_case == "float_in_gas_model":
        doc["gas_model"]["inventory_0d_gas"] = 147395.5
        reseal = False
    elif tamper_case == "bool_as_int_count":
        doc["inflow_buckets"]["0d"]["receipts_count"] = True
    elif tamper_case == "bad_block_span":
        doc["block_span"] += 1
    elif tamper_case == "bad_bucket_share_bps":
        doc["inflow_buckets"]["1d"]["share_bps"] += 1
    elif tamper_case == "bad_bucket_sum":
        doc["inflow_dominance"]["total_receipts"] += 1
    elif tamper_case == "bad_bundled_count":
        doc["inflow_dominance"]["bundled_minipool_receipts"] -= 1
    elif tamper_case == "bad_cov_012":
        doc["inflow_dominance"]["packed_0d_1d_2d_coverage_receipts"] -= 1
    elif tamper_case == "bad_dominant_bucket":
        doc["inflow_dominance"]["dominant_minipool_bucket"] = "0d"
    elif tamper_case == "non_monotonic_quantiles":
        doc["inflow_buckets"]["1d"]["gas_used_stats"]["min"] = 999_999
    elif tamper_case == "tx0_exceeds_tx_le3":
        doc["inflow_buckets"]["1d"]["top_of_block_tx_index_0_count"] = 3
    elif tamper_case == "bad_burn_clustering_rate":
        doc["burn_clustering"]["burns_per_1000_blocks_bps"] += 1
    elif tamper_case == "bad_burn_clustering_pigeonhole":
        doc["burn_clustering"]["multi_burn_blocks"] = 0
    elif tamper_case == "bad_tx_index_partition":
        doc["burn_clustering"]["tx_index_gt_10_count"] += 1
    elif tamper_case == "cf_not_counterfactual":
        doc["counterfactual_packed_gas_edge"]["is_counterfactual"] = False
    elif tamper_case == "cf_profit_guarantee":
        doc["counterfactual_packed_gas_edge"]["executable_profit_guarantee"] = True
    elif tamper_case == "cf_route_counts_mismatch":
        doc["counterfactual_packed_gas_edge"]["route_class_evaluated_counts"]["inventory_only"] += 1
    elif tamper_case == "cf_bucket_eval_mismatch":
        doc["counterfactual_packed_gas_edge"]["by_bucket"]["0d"]["receipts_evaluated"] = 2
    elif tamper_case == "cf_elevated_exceeds_base_fee":
        doc["counterfactual_packed_gas_edge"]["by_bucket"]["0d"][
            "elevated_base_fee_ge_0_3_gwei_savings_wei"
        ] = str(
            int(
                doc["counterfactual_packed_gas_edge"]["by_bucket"]["0d"][
                    "total_base_fee_savings_wei"
                ]
            )
            + 1
        )
    elif tamper_case == "cf_base_fee_exceeds_effective":
        doc["counterfactual_packed_gas_edge"]["by_bucket"]["0d"]["total_base_fee_savings_wei"] = (
            str(
                int(
                    doc["counterfactual_packed_gas_edge"]["by_bucket"]["0d"][
                        "total_effective_fee_savings_wei"
                    ]
                )
                + 1
            )
        )
    elif tamper_case == "cf_total_savings_mismatch":
        doc["counterfactual_packed_gas_edge"]["0d_to_2d_total"]["total_base_fee_savings_wei"] = "0"
    elif tamper_case == "extra_top_level_key":
        doc["unexpected_field"] = 1
    elif tamper_case == "half_key_only_additional_inc":
        del doc["gas_model"]["additional_minipool_gas_increment_source"]
    elif tamper_case == "half_key_only_additional_src":
        del doc["gas_model"]["additional_minipool_gas_increment"]
    elif tamper_case == "negative_additional_inc":
        doc["gas_model"]["additional_minipool_gas_increment"] = -1
    elif tamper_case == "bool_additional_inc":
        doc["gas_model"]["additional_minipool_gas_increment"] = True
    elif tamper_case == "invalid_additional_inc_source":
        doc["gas_model"]["additional_minipool_gas_increment_source"] = "unknown"
    elif tamper_case == "invalid_mp_inc_source":
        doc["gas_model"]["minipool_gas_increment_source"] = "unknown"
    elif tamper_case == "extra_gas_model_key":
        doc["gas_model"]["extra_gas_key"] = 1

    if reseal:
        doc = seal_inflow_event_backtest_report(doc)
    assert verify_reth_inflow_backtest_report(doc) is False
    with pytest.raises(ValueError, match="unverified"):
        render_inflow_event_backtest_markdown(doc)


def test_verify_and_render_legacy_wave43_10key_gas_model_report(tmp_path: Path) -> None:
    panel_path = _write_json(tmp_path / "panel.json", _build_rich_panel_dict())
    base = build_inflow_event_backtest(panel_json=panel_path)
    legacy = copy.deepcopy(base)
    del legacy["gas_model"]["additional_minipool_gas_increment"]
    del legacy["gas_model"]["additional_minipool_gas_increment_source"]
    assert len(legacy["gas_model"]) == 10
    legacy = seal_inflow_event_backtest_report(legacy)

    assert verify_reth_inflow_backtest_report(legacy) is True
    md = render_inflow_event_backtest_markdown(legacy)
    assert "minipool_gas_increment=51,481" in md
    assert "additional_minipool_gas_increment" not in md


# ---------------------------------------------------------------------------
# CLI end-to-end, overwrite refusal & symlink refusal
# ---------------------------------------------------------------------------


def test_cli_end_to_end_and_exclusive_write_safety(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    panel_path = _write_json(tmp_path / "panel.json", _build_rich_panel_dict())
    attr_path = _write_json(tmp_path / "attr.json", _sample_attribution_doc())
    pbs_path = _write_json(tmp_path / "pbs.json", _sample_pbs_drill_doc())
    out_json = tmp_path / "out" / "inflow_backtest.json"
    out_md = tmp_path / "out" / "inflow_backtest.md"

    rc = main(
        [
            "--panel-json",
            str(panel_path),
            "--attribution-json",
            str(attr_path),
            "--pbs-drill-json",
            str(pbs_path),
            "--out",
            str(out_json),
            "--markdown-out",
            str(out_md),
        ]
    )
    assert rc == 0
    stdout_doc = json.loads(capsys.readouterr().out)
    assert stdout_doc["schema"] == INFLOW_EVENT_BACKTEST_SCHEMA
    assert stdout_doc["requests_used"] == 0
    assert stdout_doc["execution_eligible"] is False
    assert stdout_doc["dominant_minipool_bucket"] == "1d"

    written = json.loads(out_json.read_bytes())
    assert verify_reth_inflow_backtest_report(written) is True
    assert out_md.read_text(encoding="utf-8") == render_inflow_event_backtest_markdown(written)

    # Refuse overwrite of existing --out
    rc_dup = main(["--panel-json", str(panel_path), "--out", str(out_json)])
    assert rc_dup == 2

    # Refuse overwrite of existing --markdown-out without leaving partial --out
    new_json = tmp_path / "out" / "should_not_be_created.json"
    rc_md_dup = main(
        [
            "--panel-json",
            str(panel_path),
            "--out",
            str(new_json),
            "--markdown-out",
            str(out_md),
        ]
    )
    assert rc_md_dup == 2
    assert not new_json.exists()

    # Refuse symlink input & symlink ancestor output
    sym_panel = tmp_path / "sym_panel.json"
    sym_panel.symlink_to(panel_path)
    assert main(["--panel-json", str(sym_panel), "--out", str(tmp_path / "a.json")]) == 2

    sym_dir = tmp_path / "sym_out_dir"
    sym_dir.symlink_to(tmp_path / "out")
    assert main(["--panel-json", str(panel_path), "--out", str(sym_dir / "b.json")]) == 2


def test_cli_dual_tier_flags_and_wave44_pbs_benchmark(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    panel_path = _write_json(tmp_path / "panel.json", _build_rich_panel_dict())
    pbs_bench_path = _write_json(
        tmp_path / "pbs_w44.json",
        _sample_pbs_drill_doc(
            inventory_gas=243_888,
            ekubo_gas=244_312,
            wsteth_gas=315_868,
            minipool_gas_benchmark=_sample_minipool_gas_benchmark(),
        ),
    )

    # 1) Auto-ingest Wave 44 minipool_gas_benchmark via CLI.
    out_auto = tmp_path / "auto.json"
    out_auto_md = tmp_path / "auto.md"
    rc_auto = main(
        [
            "--panel-json",
            str(panel_path),
            "--pbs-drill-json",
            str(pbs_bench_path),
            "--out",
            str(out_auto),
            "--markdown-out",
            str(out_auto_md),
        ]
    )
    assert rc_auto == 0
    _ = capsys.readouterr()
    auto_doc = json.loads(out_auto.read_bytes())
    assert verify_reth_inflow_backtest_report(auto_doc) is True
    assert auto_doc["gas_model"]["minipool_gas_increment"] == 51_481
    assert auto_doc["gas_model"]["minipool_gas_increment_source"] == "pbs_drill"
    assert auto_doc["gas_model"]["additional_minipool_gas_increment"] == 44_932
    assert auto_doc["gas_model"]["additional_minipool_gas_increment_source"] == "pbs_drill"
    auto_md = out_auto_md.read_text(encoding="utf-8")
    assert "`minipool_gas_increment=51,481` (1st, `pbs_drill`)" in auto_md
    assert "`additional_minipool_gas_increment=44,932` (2nd+, `pbs_drill`)" in auto_md

    # 2) Explicit dual-tier CLI flags override PBS benchmark cleanly.
    out_cli = tmp_path / "dual_cli.json"
    rc_cli = main(
        [
            "--panel-json",
            str(panel_path),
            "--pbs-drill-json",
            str(pbs_bench_path),
            "--minipool-gas-increment",
            "50000",
            "--additional-minipool-gas-increment",
            "40000",
            "--out",
            str(out_cli),
        ]
    )
    assert rc_cli == 0
    _ = capsys.readouterr()
    cli_doc = json.loads(out_cli.read_bytes())
    assert verify_reth_inflow_backtest_report(cli_doc) is True
    assert cli_doc["gas_model"]["minipool_gas_increment"] == 50_000
    assert cli_doc["gas_model"]["minipool_gas_increment_source"] == "cli_override"
    assert cli_doc["gas_model"]["additional_minipool_gas_increment"] == 40_000
    assert cli_doc["gas_model"]["additional_minipool_gas_increment_source"] == "cli_override"

    # 3) Negative --additional-minipool-gas-increment refused cleanly with exit code 2.
    rc_neg = main(
        [
            "--panel-json",
            str(panel_path),
            "--additional-minipool-gas-increment",
            "-1",
            "--out",
            str(tmp_path / "neg.json"),
        ]
    )
    assert rc_neg == 2
    assert not (tmp_path / "neg.json").exists()


# ---------------------------------------------------------------------------
# Wave 48 3-Class Source Profiles & Heterogeneous Gas Comparison Engine
# ---------------------------------------------------------------------------


def _sample_class_pbs_drill_doc(
    *,
    canonical_inflow_kind: str,
    inv_0d: int,
    inv_1d: int,
    inv_2d: int | None,
    ekubo_0d: int = 192_718,
    wsteth_0d: int = 264_322,
) -> dict[str, Any]:
    emp_1d = inv_1d - inv_0d
    bench = _sample_minipool_gas_benchmark(
        inv_0d=inv_0d,
        inv_1d=inv_1d,
        inv_2d=inv_2d,
        ekubo_0d=ekubo_0d,
        ekubo_1d=ekubo_0d + emp_1d,
        wsteth_0d=wsteth_0d,
        wsteth_1d=wsteth_0d + emp_1d,
    )
    doc = _sample_pbs_drill_doc(
        inventory_gas=inv_1d if inv_2d is None else inv_2d,
        ekubo_gas=ekubo_0d + emp_1d,
        wsteth_gas=wsteth_0d + emp_1d,
        minipool_gas_benchmark=bench,
    )
    body = {k: v for k, v in doc.items() if k != "report_sha256"}
    prov = dict(body["fork_provenance"])
    mp_entries: list[dict[str, Any]] = [
        {
            "address": "0x" + "11" * 20,
            "canonical_inflow_kind": canonical_inflow_kind,
            "is_canonical_rocket_inflow": True,
            "uses_distribute_noarg": canonical_inflow_kind in ("megapool", "node_distributor"),
        }
    ]
    if inv_2d is not None:
        mp_entries.append(
            {
                "address": "0x" + "22" * 20,
                "canonical_inflow_kind": canonical_inflow_kind,
                "is_canonical_rocket_inflow": True,
                "uses_distribute_noarg": canonical_inflow_kind in ("megapool", "node_distributor"),
            }
        )
    prov["minipools_provenance"] = mp_entries
    body["fork_provenance"] = prov
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


def test_wave48_inflow_source_profiles_and_drill_selection(tmp_path: Path) -> None:
    """Verify Wave 48 source profiles preserve 100% Wave 46 schema compatibility and fail closed
    on drill/profile provenance mismatches."""
    assert INFLOW_SOURCE_PROFILES == (
        "auto_from_drill",
        "minipool_v3",
        "megapool",
        "node_distributor",
    )
    assert COMPARISON_SOURCE_PROFILES == ("minipool_v3", "megapool", "node_distributor")
    assert WAVE48_SOURCE_PROFILE_GAS_DEFAULTS["minipool_v3"] == (
        147_104,
        192_718,
        264_322,
        49_607,
        42_731,
    )
    assert WAVE48_SOURCE_PROFILE_GAS_DEFAULTS["megapool"] == (
        147_104,
        192_718,
        264_322,
        154_142,
        99_254,
    )
    assert WAVE48_SOURCE_PROFILE_GAS_DEFAULTS["node_distributor"] == (
        147_104,
        192_718,
        264_322,
        170_405,
        118_817,
    )

    panel_path = _write_json(tmp_path / "panel.json", _build_rich_panel_dict())
    v3_drill = _write_json(
        tmp_path / "v3_drill.json",
        _sample_class_pbs_drill_doc(
            canonical_inflow_kind="minipool_v3",
            inv_0d=147_104,
            inv_1d=196_711,
            inv_2d=239_442,
        ),
    )
    mp_drill = _write_json(
        tmp_path / "mp_drill.json",
        _sample_class_pbs_drill_doc(
            canonical_inflow_kind="megapool",
            inv_0d=147_873,
            inv_1d=302_015,
            inv_2d=401_269,
        ),
    )
    nd_drill = _write_json(
        tmp_path / "nd_drill.json",
        _sample_class_pbs_drill_doc(
            canonical_inflow_kind="node_distributor",
            inv_0d=147_873,
            inv_1d=318_278,
            inv_2d=437_095,
        ),
    )

    # 1) auto_from_drill with --pbs-drill-json alone is bit-for-bit identical to Wave 46!
    rep_default = build_inflow_event_backtest(panel_json=panel_path, pbs_drill_json=v3_drill)
    rep_auto = build_inflow_event_backtest(
        panel_json=panel_path,
        pbs_drill_json=v3_drill,
        inflow_source_profile="auto_from_drill",
    )
    assert rep_default == rep_auto
    assert verify_reth_inflow_backtest_report(rep_auto) is True

    # 2) Explicit profile defaults without drills keep exact oasis.reth-inflow-event-backtest.v1
    for prof_name, expected_tuple in WAVE48_SOURCE_PROFILE_GAS_DEFAULTS.items():
        rep_prof = build_inflow_event_backtest(
            panel_json=panel_path, inflow_source_profile=prof_name
        )
        _assert_no_floats(rep_prof)
        assert verify_reth_inflow_backtest_report(rep_prof) is True
        gm = rep_prof["gas_model"]
        assert (
            gm["inventory_0d_gas"],
            gm["ekubo_0d_gas"],
            gm["wsteth_0d_gas"],
            gm["minipool_gas_increment"],
            gm["additional_minipool_gas_increment"],
        ) == expected_tuple
        assert gm["minipool_gas_increment_source"] == "default"
        assert gm["additional_minipool_gas_increment_source"] == "default"

    # 3) Explicit megapool & node_distributor drills calibrate exact increments
    rep_mp = build_inflow_event_backtest(
        panel_json=panel_path,
        pbs_drill_json=v3_drill,
        megapool_drill_json=mp_drill,
        node_distributor_drill_json=nd_drill,
        inflow_source_profile="megapool",
    )
    assert verify_reth_inflow_backtest_report(rep_mp) is True
    assert rep_mp["gas_model"]["inventory_0d_gas"] == 147_873
    assert rep_mp["gas_model"]["minipool_gas_increment"] == 154_142
    assert rep_mp["gas_model"]["additional_minipool_gas_increment"] == 99_254
    assert rep_mp["gas_model"]["minipool_gas_increment_source"] == "pbs_drill"
    assert rep_mp["input_digests"]["pbs_drill"]["filename"] == "mp_drill.json"

    rep_nd = build_inflow_event_backtest(
        panel_json=panel_path,
        node_distributor_drill_json=nd_drill,
        inflow_source_profile="node_distributor",
    )
    assert verify_reth_inflow_backtest_report(rep_nd) is True
    assert rep_nd["gas_model"]["minipool_gas_increment"] == 170_405
    assert rep_nd["gas_model"]["additional_minipool_gas_increment"] == 118_817
    assert rep_nd["gas_model"]["minipool_gas_increment_source"] == "pbs_drill"

    # 4) Fail-closed rejections: wrong drill kind or invalid profile
    with pytest.raises(ValueError, match="canonical_inflow_kind"):
        build_inflow_event_backtest(panel_json=panel_path, megapool_drill_json=v3_drill)
    with pytest.raises(ValueError, match="canonical_inflow_kind"):
        build_inflow_event_backtest(panel_json=panel_path, node_distributor_drill_json=mp_drill)
    with pytest.raises(ValueError, match="conflicts with --inflow-source-profile 'megapool'"):
        build_inflow_event_backtest(
            panel_json=panel_path,
            pbs_drill_json=v3_drill,
            inflow_source_profile="megapool",
        )
    with pytest.raises(ValueError, match="--inflow-source-profile"):
        build_inflow_event_backtest(panel_json=panel_path, inflow_source_profile="unknown")

    # Drill without minipool_gas_benchmark rejected for --megapool-drill-json
    no_bench_mp = _sample_pbs_drill_doc()
    body = {k: v for k, v in no_bench_mp.items() if k != "report_sha256"}
    body["fork_provenance"]["minipools_provenance"] = [
        {"address": "0x" + "11" * 20, "canonical_inflow_kind": "megapool"}
    ]
    no_bench_path = _write_json(
        tmp_path / "no_bench_mp.json",
        {**body, "report_sha256": sha256_hex(canonical_json(body))},
    )
    with pytest.raises(ValueError, match="minipool_gas_benchmark"):
        build_inflow_event_backtest(panel_json=panel_path, megapool_drill_json=no_bench_path)


def test_heterogeneous_source_gas_comparison_exact_metrics_drills_and_tampers(
    tmp_path: Path,
) -> None:
    """Verify exact 3-class comparison metrics, win-rate degradation across higher inflow gas,
    drill calibration, Markdown determinism, and fail-closed tamper matrix."""
    panel_path = _write_json(tmp_path / "panel.json", _build_rich_panel_dict())

    # 1) Canonical Wave 48 default comparison (zero drills)
    cmp_def = heterogeneous_source_gas_comparison(panel_json=panel_path)
    _assert_no_floats(cmp_def)
    assert verify_heterogeneous_gas_comparison_report(cmp_def) is True
    assert cmp_def["schema"] == HETEROGENEOUS_GAS_COMPARISON_SCHEMA
    assert cmp_def["requests_used"] == 0
    assert cmp_def["execution_eligible"] is False
    assert cmp_def["release_permitted"] is False
    assert cmp_def["promotion_evaluated"] is False
    assert cmp_def["counts_toward_direct_5bps_gate"] is False
    assert cmp_def["total_panel_receipts"] == 8
    assert cmp_def["packed_0d_to_2d_receipts_evaluated"] == 6

    p_v3 = cmp_def["profiles"]["minipool_v3"]
    p_mp = cmp_def["profiles"]["megapool"]
    p_nd = cmp_def["profiles"]["node_distributor"]

    assert p_v3["calibration_source"] == "wave48_canonical_default"
    assert p_v3["first_inflow_gas_increment"] == 49_607
    assert p_v3["additional_inflow_gas_increment"] == 42_731
    assert p_v3["cold_first_overhead_gas"] == 6_876
    assert p_mp["first_inflow_gas_increment"] == 154_142
    assert p_mp["additional_inflow_gas_increment"] == 99_254
    assert p_mp["cold_first_overhead_gas"] == 54_888
    assert p_nd["first_inflow_gas_increment"] == 170_405
    assert p_nd["additional_inflow_gas_increment"] == 118_817
    assert p_nd["cold_first_overhead_gas"] == 51_588

    # Check exact win counts on the rich fixture panel:
    # - minipool_v3: beats 5/6 (tx1 0d inv, tx2 1d inv, tx3 1d ekubo, tx5 2d wsteth, tx6 2d v3)
    # - megapool (1d +154,142, 2d +253,396):
    #     tx1 0d inv (147_104 < 180_000 -> WIN)
    #     tx2 1d inv (147_104+154_142=301_246 > 275_000 -> LOSS)
    #     tx3 1d ekubo (192_718+154_142=346_860 < 350_000 -> WIN)
    #     tx4 1d v4 (346_860 > 200_000 -> LOSS)
    #     tx5 2d wsteth (264_322+253_396=517_718 > 450_000 -> LOSS)
    #     tx6 2d v3 (192_718+253_396=446_114 > 320_000 -> LOSS)
    #   -> 2/6 wins!
    # - node_distributor (1d +170,405, 2d +289,222): only tx1 0d inv wins -> 1/6 wins!
    assert p_v3["0d_to_2d_total"]["gas_beats_observed_count"] == 5
    assert p_mp["0d_to_2d_total"]["gas_beats_observed_count"] == 2
    assert p_nd["0d_to_2d_total"]["gas_beats_observed_count"] == 1

    d_mp = cmp_def["cross_profile_deltas_vs_minipool_v3"]["megapool"]
    assert d_mp["first_inflow_gas_gap"] == 154_142 - 49_607 == 104_535
    assert d_mp["additional_inflow_gas_gap"] == 99_254 - 42_731 == 56_523
    assert d_mp["two_inflow_cumulative_gas_gap"] == 161_058
    assert d_mp["win_count_delta_0d_to_2d"] == -3
    assert d_mp["win_count_delta_1d"] == -1
    assert d_mp["win_count_delta_2d"] == -2

    d_nd = cmp_def["cross_profile_deltas_vs_minipool_v3"]["node_distributor"]
    assert d_nd["first_inflow_gas_gap"] == 170_405 - 49_607 == 120_798
    assert d_nd["additional_inflow_gas_gap"] == 118_817 - 42_731 == 76_086
    assert d_nd["two_inflow_cumulative_gas_gap"] == 196_884
    assert d_nd["win_count_delta_0d_to_2d"] == -4

    # Deterministic zero-float Markdown rendering
    md1 = render_heterogeneous_gas_comparison_markdown(cmp_def)
    md2 = render_heterogeneous_gas_comparison_markdown(cmp_def)
    assert md1 == md2
    assert "`minipool_v3`" in md1
    assert "`megapool`" in md1
    assert "`node_distributor`" in md1
    assert "execution_eligible=false" in md1

    # 2) Calibrated from all 3 sealed Osaka drills
    v3_drill = _write_json(
        tmp_path / "v3_drill.json",
        _sample_class_pbs_drill_doc(
            canonical_inflow_kind="minipool_v3",
            inv_0d=147_104,
            inv_1d=196_711,
            inv_2d=239_442,
        ),
    )
    mp_drill = _write_json(
        tmp_path / "mp_drill.json",
        _sample_class_pbs_drill_doc(
            canonical_inflow_kind="megapool",
            inv_0d=147_873,
            inv_1d=302_015,
            inv_2d=401_269,
        ),
    )
    nd_drill = _write_json(
        tmp_path / "nd_drill.json",
        _sample_class_pbs_drill_doc(
            canonical_inflow_kind="node_distributor",
            inv_0d=147_873,
            inv_1d=318_278,
            inv_2d=437_095,
        ),
    )
    cmp_cal = heterogeneous_source_gas_comparison(
        panel_json=panel_path,
        pbs_drill_json=v3_drill,
        megapool_drill_json=mp_drill,
        node_distributor_drill_json=nd_drill,
    )
    assert verify_heterogeneous_gas_comparison_report(cmp_cal) is True
    for k in COMPARISON_SOURCE_PROFILES:
        assert cmp_cal["profiles"][k]["calibration_source"] == "pbs_drill"
    assert cmp_cal["input_digests"]["minipool_drill"]["filename"] == "v3_drill.json"
    assert cmp_cal["input_digests"]["megapool_drill"]["filename"] == "mp_drill.json"
    assert cmp_cal["input_digests"]["node_distributor_drill"]["filename"] == "nd_drill.json"

    # Duplicate megapool drill via both --pbs-drill-json and --megapool-drill-json refused
    with pytest.raises(ValueError, match="duplicates --megapool-drill-json"):
        heterogeneous_source_gas_comparison(
            panel_json=panel_path,
            pbs_drill_json=mp_drill,
            megapool_drill_json=mp_drill,
        )

    # Empty panel comparison works cleanly with None median gaps
    empty_path = _write_json(
        tmp_path / "empty.json",
        _make_panel_dict(from_block=26_700_000, to_block=26_700_099, burns=[], receipts=[]),
    )
    cmp_empty = heterogeneous_source_gas_comparison(panel_json=empty_path)
    assert verify_heterogeneous_gas_comparison_report(cmp_empty) is True
    assert (
        cmp_empty["cross_profile_deltas_vs_minipool_v3"]["megapool"]["median_gas_delta_gap_1d"]
        is None
    )

    # 3) Fail-closed tamper matrix on verify_heterogeneous_gas_comparison_report
    for case in (
        "bad_sha256",
        "bad_schema",
        "unlock_exec",
        "float_val",
        "bool_gas",
        "bad_cold",
        "bad_first_gap",
        "bad_win_delta",
        "bad_bf_delta",
        "extra_key",
    ):
        doc = copy.deepcopy(cmp_def)
        reseal = True
        if case == "bad_sha256":
            doc["report_sha256"] = "0" * 64
            reseal = False
        elif case == "bad_schema":
            doc["schema"] = "oasis.reth-heterogeneous-gas-comparison.v99"
        elif case == "unlock_exec":
            doc["execution_eligible"] = True
        elif case == "float_val":
            doc["profiles"]["megapool"]["inventory_0d_gas"] = 147104.0
            reseal = False
        elif case == "bool_gas":
            doc["profiles"]["megapool"]["first_inflow_gas_increment"] = True
        elif case == "bad_cold":
            doc["profiles"]["megapool"]["cold_first_overhead_gas"] += 1
        elif case == "bad_first_gap":
            doc["cross_profile_deltas_vs_minipool_v3"]["megapool"]["first_inflow_gas_gap"] += 1
        elif case == "bad_win_delta":
            doc["cross_profile_deltas_vs_minipool_v3"]["megapool"]["win_count_delta_0d_to_2d"] += 1
        elif case == "bad_bf_delta":
            doc["cross_profile_deltas_vs_minipool_v3"]["megapool"][
                "base_fee_savings_delta_wei_0d_to_2d"
            ] = "0"
        elif case == "extra_key":
            doc["unexpected"] = 1
        if reseal:
            doc = seal_inflow_event_backtest_report(doc)
        assert verify_heterogeneous_gas_comparison_report(doc) is False
        with pytest.raises(ValueError, match="unverified"):
            render_heterogeneous_gas_comparison_markdown(doc)


def test_cli_wave48_source_profile_and_compare_out(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify Wave 48 CLI flags emit sealed backtest + separate 3-class comparison reports
    with exclusive-write and path-collision safety."""
    panel_path = _write_json(tmp_path / "panel.json", _build_rich_panel_dict())
    v3_drill = _write_json(
        tmp_path / "v3.json",
        _sample_class_pbs_drill_doc(
            canonical_inflow_kind="minipool_v3",
            inv_0d=147_104,
            inv_1d=196_711,
            inv_2d=239_442,
        ),
    )
    mp_drill = _write_json(
        tmp_path / "mp.json",
        _sample_class_pbs_drill_doc(
            canonical_inflow_kind="megapool",
            inv_0d=147_873,
            inv_1d=302_015,
            inv_2d=401_269,
        ),
    )
    nd_drill = _write_json(
        tmp_path / "nd.json",
        _sample_class_pbs_drill_doc(
            canonical_inflow_kind="node_distributor",
            inv_0d=147_873,
            inv_1d=318_278,
            inv_2d=437_095,
        ),
    )
    out_main = tmp_path / "out" / "backtest.json"
    out_cmp = tmp_path / "out" / "compare.json"

    rc = main(
        [
            "--panel-json",
            str(panel_path),
            "--pbs-drill-json",
            str(v3_drill),
            "--megapool-drill-json",
            str(mp_drill),
            "--node-distributor-drill-json",
            str(nd_drill),
            "--inflow-source-profile",
            "minipool_v3",
            "--out",
            str(out_main),
            "--compare-source-profiles-out",
            str(out_cmp),
        ]
    )
    assert rc == 0
    stdout_doc = json.loads(capsys.readouterr().out)
    assert stdout_doc["schema"] == INFLOW_EVENT_BACKTEST_SCHEMA
    assert stdout_doc["compare_source_profiles_out"] == str(out_cmp)

    main_doc = json.loads(out_main.read_bytes())
    cmp_doc = json.loads(out_cmp.read_bytes())
    assert verify_reth_inflow_backtest_report(main_doc) is True
    assert verify_heterogeneous_gas_comparison_report(cmp_doc) is True
    assert stdout_doc["compare_report_sha256"] == cmp_doc["report_sha256"]

    # Refuse colliding --compare-source-profiles-out == --out without leaving partial files
    rc_col = main(
        [
            "--panel-json",
            str(panel_path),
            "--out",
            str(tmp_path / "col.json"),
            "--compare-source-profiles-out",
            str(tmp_path / "col.json"),
        ]
    )
    assert rc_col == 2
    assert not (tmp_path / "col.json").exists()

    # Refuse overwriting existing --compare-source-profiles-out without creating --out
    rc_ow = main(
        [
            "--panel-json",
            str(panel_path),
            "--out",
            str(tmp_path / "new_main.json"),
            "--compare-source-profiles-out",
            str(out_cmp),
        ]
    )
    assert rc_ow == 2
    assert not (tmp_path / "new_main.json").exists()
