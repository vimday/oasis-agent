"""Unified Opportunity Radar CLI across all Oasis-Agent subsystems (v2).

Runs deterministic offline/shadow orchestration (never signs, broadcasts, or mutates
external hosts) across:
1. Rust `oasis-core` sub-ms multi-DEX cycle graph + Python differential & latency benchmark
   paired with `OasisAtomicExecutor` bundle encoding and tiered revert-budget telemetry;
2. Incremental EVM pool log state sync (`V2`/`V3`/`V4`) with reorg rollback + atomic
   flash-loan liquidation discovery (`Morpho Blue` / `Aave V3`);
3. Base Denim `BaseTime` (`0x4200...0030`) single-block predeploy verification probe;
4. Equation News (`eqn.news`) 14-channel catalyst intelligence + Base Denim
   `LaunchpadSafetyGate` & `SpotAgent` evaluator drill;
5. `UniswapX V3DutchOrderReactor` shadow filler + read-only `/v2/orders` orderbook poll;
6. `AlephTX` `ALEPHTX_SHM_V12` cross-language bridge + read-only WSL `aleph`
   lakehouse probe + `HedgeGroup` / CEX-DEX lead-lag / funding-basis evaluators;
7. Stage 7 Cross-Strategy Portfolio Capital Allocator with segregated reserves and shared
   failure-domain exposure caps.
"""

import argparse
import copy
import hashlib
import json
import math
import os
import re
import stat
import sys
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from fractions import Fraction
from pathlib import Path
from typing import Any

# Keep the direct script entry point usable outside the repository working directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent import commands
from oasis_agent.cross_venue.aleph_bridge import (
    AlephShmReader,
    SyntheticBboSlot,
    probe_remote_aleph_lakehouse,
    write_synthetic_aleph_shm_v12,
)
from oasis_agent.cross_venue.funding_basis import SessionStatus, evaluate_funding_basis
from oasis_agent.cross_venue.hedge_group import (
    AuthoritativePositionMismatch,
    FillConfirmed,
    FillLeg,
    FillRecord,
    HedgeGroup,
    HedgeGroupState,
    HedgePolicy,
    PrimaryAck,
    ReserveCapital,
    StartQuoting,
    apply_hedge_event,
)
from oasis_agent.cross_venue.lead_lag import LeadLagDirection, evaluate_cex_dex_lead_lag
from oasis_agent.errors import RpcError
from oasis_agent.evidence.base_denim import BASE_TIME
from oasis_agent.evidence.base_time_probe import verify_base_time_predeploy
from oasis_agent.execution.atomic_bundle import (
    AtomicCycleIntent,
    PrecheckGuardSpec,
    SwapLegSpec,
    encode_execute_cycle_calldata,
)
from oasis_agent.fastpath.bridge import FastpathBridge
from oasis_agent.fastpath.liquidation import (
    BorrowerPositionSnapshot,
    FlashLiquidationConfig,
    FlashLiquidationScanner,
)
from oasis_agent.fastpath.opportunity_lifecycle import (
    BPS_DENOM as _LIFECYCLE_BPS_DENOM,
)
from oasis_agent.fastpath.opportunity_lifecycle import (
    LIFECYCLE_MODEL_SCHEMA as _OPPORTUNITY_LIFECYCLE_MODEL_SCHEMA,
)
from oasis_agent.fastpath.opportunity_lifecycle import (
    SCHEDULING_TIERS as _LIFECYCLE_SCHEDULING_TIERS,
)
from oasis_agent.fastpath.opportunity_lifecycle import (
    verify_lifecycle_model_seal,
)
from oasis_agent.fastpath.pool_graph import (
    CycleCandidate,
    FastpathPoolGraph,
    PoolKind,
    PoolNode,
    TickLiquidity,
)
from oasis_agent.fastpath.reth_burnable_collateral_regime import (
    REPORT_SCHEMA as _BURNABLE_COLLATERAL_REGIME_SCHEMA,
)
from oasis_agent.fastpath.reth_burnable_collateral_regime import (
    verify_burnable_collateral_regime_report,
)
from oasis_agent.fastpath.reth_curve_adapter_spec import (
    RETH_CURVE_ADAPTER_EIP170_AUDIT_SCHEMA as _CURVE_ADAPTER_EIP170_AUDIT_SCHEMA,
)
from oasis_agent.fastpath.reth_curve_adapter_spec import (
    verify_reth_curve_adapter_eip170_audit_report,
)
from oasis_agent.fastpath.reth_curve_osaka_drill import (
    CURVE_OSAKA_DRILL_SCHEMA as _CURVE_OSAKA_DRILL_SCHEMA,
)
from oasis_agent.fastpath.reth_curve_osaka_drill import (
    verify_reth_curve_osaka_drill_report,
)
from oasis_agent.fastpath.reth_curve_venues import (
    CURVE_VENUES_PROBE_SCHEMA as _CURVE_VENUES_PROBE_SCHEMA,
)
from oasis_agent.fastpath.reth_curve_venues import (
    verify_reth_curve_venues_probe_report,
)
from oasis_agent.fastpath.reth_dual_deep_multiblock import (
    MULTIBLOCK_REPLAY_SCHEMA as _DUAL_DEEP_MULTIBLOCK_SCHEMA,
)
from oasis_agent.fastpath.reth_dual_deep_multiblock import (
    verify_dual_deep_multiblock_replay_report,
)
from oasis_agent.fastpath.reth_dual_deep_shadow import (
    SHADOW_BUNDLE_SCHEMA as _DUAL_DEEP_SHADOW_BUNDLE_SCHEMA,
)
from oasis_agent.fastpath.reth_dual_deep_shadow import (
    verify_dual_deep_2tx_shadow_bundle_report,
)
from oasis_agent.fastpath.reth_dual_deep_shadow_monitor import (
    SHADOW_MONITOR_SCHEMA as _DUAL_DEEP_SHADOW_MONITOR_SCHEMA,
)
from oasis_agent.fastpath.reth_dual_deep_shadow_monitor import (
    verify_dual_deep_2tx_shadow_monitor_report,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    REPORT_SCHEMA as _DUAL_DEEP_WHALE_SCHEMA,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX as _DUAL_DEEP_SHADOW_PLAN_2TX,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    STRATEGY_EKUBO_DIRECT_ONLY as _DUAL_DEEP_SHADOW_PLAN_EKUBO,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    STRATEGY_WSTETH_TWO_HOP_ONLY as _DUAL_DEEP_SHADOW_PLAN_WSTETH,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    WAD as _DUAL_DEEP_SHADOW_WAD,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    WINNER_NONE_PROFITABLE as _DUAL_DEEP_SHADOW_PLAN_NONE,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    verify_dual_deep_whale_report,
)
from oasis_agent.fastpath.reth_fluid_wsteth_probe import (
    FLUID_WSTETH_PROBE_SCHEMA as _FLUID_WSTETH_PROBE_SCHEMA,
)
from oasis_agent.fastpath.reth_fluid_wsteth_probe import (
    verify_reth_fluid_wsteth_probe_report,
)
from oasis_agent.fastpath.reth_live_deposit_regime import (
    REPORT_SCHEMA as _LIVE_DEPOSIT_REGIME_SCHEMA,
)
from oasis_agent.fastpath.reth_live_deposit_regime import (
    verify_live_deposit_regime_report,
)
from oasis_agent.fastpath.reth_saturn_el_balance_watch import (
    EL_BALANCE_WATCH_SCHEMA as _SATURN_EL_BALANCE_WATCH_SCHEMA,
)
from oasis_agent.fastpath.reth_saturn_el_balance_watch import (
    compute_cl_window_approaching_or_crossed,
    determine_el_watch_verdict,
    verify_saturn_el_balance_watch_report,
)
from oasis_agent.fastpath.reth_saturn_exit_settlement import (
    EXIT_SETTLEMENT_FORECAST_SCHEMA as _SATURN_EXIT_SETTLEMENT_FORECAST_SCHEMA,
)
from oasis_agent.fastpath.reth_saturn_exit_settlement import (
    verify_saturn_exit_settlement_forecast_report,
)
from oasis_agent.fastpath.reth_saturn_joint_watch import (
    JOINT_WATCH_SCHEMA as _SATURN_JOINT_WATCH_SCHEMA,
)
from oasis_agent.fastpath.reth_saturn_joint_watch import (
    VERDICT_QUIET_COUNTDOWN as _SATURN_JOINT_WATCH_VERDICT_QUIET,
)
from oasis_agent.fastpath.reth_saturn_joint_watch import (
    determine_joint_watch_verdict,
    verify_saturn_joint_watch_report,
)
from oasis_agent.fastpath.reth_saturn_unlock_calendar import (
    CALENDAR_SCHEMA as _SATURN_UNLOCK_CALENDAR_SCHEMA,
)
from oasis_agent.fastpath.reth_saturn_unlock_calendar import (
    verify_saturn_unlock_calendar_report,
)
from oasis_agent.fastpath.reth_saturn_unlock_watcher import (
    WATCHER_SCHEMA as _SATURN_UNLOCK_WATCHER_SCHEMA,
)
from oasis_agent.fastpath.reth_saturn_unlock_watcher import (
    verify_saturn_unlock_watcher_report,
)
from oasis_agent.fastpath.reth_tri_deep_3tx_pbs import (
    SHADOW_BUNDLE_3TX_SCHEMA as _TRI_DEEP_3TX_SHADOW_BUNDLE_SCHEMA,
)
from oasis_agent.fastpath.reth_tri_deep_3tx_pbs import (
    verify_tri_deep_3tx_shadow_bundle_report,
)
from oasis_agent.fastpath.reth_tri_deep_curve_eval import (
    TRI_DEEP_CURVE_EVAL_SCHEMA as _TRI_DEEP_CURVE_EVAL_SCHEMA,
)
from oasis_agent.fastpath.reth_tri_deep_curve_eval import (
    verify_reth_tri_deep_curve_eval_report,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_disjoint import (
    TRI_DEEP_FLUID_DISJOINT_SCHEMA as _TRI_DEEP_FLUID_DISJOINT_SCHEMA,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_disjoint import (
    verify_reth_tri_deep_fluid_disjoint_report,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_monitor import (
    TRI_DEEP_FLUID_MONITOR_SCHEMA as _TRI_DEEP_FLUID_MONITOR_SCHEMA,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_monitor import (
    verify_reth_tri_deep_fluid_monitor_report,
)
from oasis_agent.fastpath.reth_whale_exit_split import (
    REPORT_SCHEMA as _WHALE_EXIT_SPLIT_SCHEMA,
)
from oasis_agent.fastpath.reth_whale_exit_split import (
    verify_whale_exit_split_report,
)
from oasis_agent.fastpath.state_sync import (
    V2_SYNC_TOPIC,
    V3_SWAP_TOPIC,
    EvmPoolLogEvent,
    IncrementalPoolStateSynchronizer,
    ReorgDetectedError,
)
from oasis_agent.intelligence.catalyst_scorer import classify_catalyst
from oasis_agent.intelligence.discovery_bridge import (
    EqnDiscoveryProvider,
    VerifiedSymbolEntry,
    VerifiedSymbolRegistry,
)
from oasis_agent.intelligence.eqn_catalog import EQN_CHANNEL_KEYS, parse_news_payload
from oasis_agent.intelligence.eqn_client import EqnClient, EqnFetchError
from oasis_agent.intents.dutch_v3 import (
    BASE_CHAIN_ID,
    DEPRECATED_PRIORITY_REACTOR_BASE,
    DutchV3Curve,
    DutchV3Order,
    DutchV3Output,
    validate_dutch_v3_reactor,
)
from oasis_agent.intents.filler_shadow import evaluate_dutch_v3_fill
from oasis_agent.intents.uniswapx_client import UniswapXClientError, UniswapXOrderbookClient
from oasis_agent.launch.launchpad_safety import (
    DecisionStatus,
    LaunchpadArchetype,
    LaunchpadSafetyEvidence,
    LaunchpadSafetyPolicy,
    evaluate_launchpad_safety,
)
from oasis_agent.launch.opportunity import Market
from oasis_agent.launch.spot_agent import make_launchpad_safety_evaluator
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.portfolio.allocator import PortfolioAllocator, PortfolioAllocatorConfig
from oasis_agent.portfolio.models import (
    ExposureDomainCap,
    PortfolioReserves,
    StrategyTrackCandidate,
)
from oasis_agent.risk.revert_budget import (
    CYCLE_EXECUTED_TOPIC0,
    EARLY_ABORTED_TOPIC0,
    ReceiptClassificationInput,
    ReceiptLog,
    RollingRevertBudgetPolicy,
    RollingRevertBudgetTracker,
    classify_execution_receipt,
)
from oasis_agent.uniswap_v4 import liquidity_math
from scripts.probe_reth_wsteth_pools_snapshot import (
    SNAPSHOT_SCHEMA as _WSTETH_POOLS_SNAPSHOT_SCHEMA,
)
from scripts.probe_reth_wsteth_pools_snapshot import (
    verify_wsteth_pools_snapshot_report,
)
from scripts.run_reth_dual_deep_2tx_shadow_monitor import (
    CROSSOVER_SWEEP_SCHEMA as _DUAL_DEEP_CROSSOVER_SWEEP_SCHEMA,
)
from scripts.run_reth_dual_deep_2tx_shadow_monitor import (
    verify_dual_deep_2tx_crossover_sweep_report,
)

RADAR_SCHEMA_VERSION = "oasis-opportunity-radar-v2"
DEFAULT_BASE_RPC_URL = "https://base-rpc.publicnode.com"
_RETH_ARTIFACT_JSON_LIMIT = 32 * 1024 * 1024
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CANONICAL_UINT_STR_RE = re.compile(r"^(?:0|[1-9][0-9]*)$")
_CANONICAL_POS_UINT_STR_RE = re.compile(r"^[1-9][0-9]*$")
_CANONICAL_SIGNED_INT_STR_RE = re.compile(r"^(?:0|-?[1-9][0-9]*)$")
_PUBKEY48_RE = re.compile(r"^0x[0-9a-f]{96}$")
_ZERO_PUBKEY48 = "0x" + "0" * 96
_MINIPOOL_ORACLE_SCHEMA = "oasis.reth-minipool-oracle-backtest.v1"
_WSTETH_FORWARD_SCHEMA = "oasis.reth-wsteth-forward-replay.v1"
_ROUTE_ARBITER_ANALYSIS_SCHEMA = "oasis.reth-route-arbiter-analysis.v1"
_ROUTE_ARBITER_JOINT_REPLAY_SCHEMA = "oasis.reth-joint-arbiter-replay.v1"
_ROUTE_ARBITER_SCHEMAS = frozenset(
    {_ROUTE_ARBITER_ANALYSIS_SCHEMA, _ROUTE_ARBITER_JOINT_REPLAY_SCHEMA}
)
_OPPORTUNITY_LIFECYCLE_REPORT_SCHEMA = "oasis.opportunity-lifecycle-report.v1"
_LIFECYCLE_SCHEDULING_TIER_SET = frozenset(_LIFECYCLE_SCHEDULING_TIERS)
_CAMPAIGN_ATTRIBUTION_SCHEMA = "oasis.reth-campaign-attribution.v1"
_ATTRIBUTION_ROUTE_CLASSES = (
    "inventory_only",
    "direct_eth_reth",
    "wsteth_two_hop",
    "other_multi_venue",
    "unverified_conservation",
)
_ATTRIBUTION_ROUTE_CLASS_SET = frozenset(_ATTRIBUTION_ROUTE_CLASSES)
_ATTRIBUTION_BASE_FEE_BUCKETS = (
    "lt_0_1_gwei",
    "0_1_to_0_3_gwei",
    "0_3_to_0_6_gwei",
    "0_6_to_1_5_gwei",
    "gte_1_5_gwei",
)
_ATTRIBUTION_BASE_FEE_BUCKET_SET = frozenset(_ATTRIBUTION_BASE_FEE_BUCKETS)
_ATTRIBUTION_BASE_FEE_BOUNDS: dict[str, tuple[str, str | None]] = {
    "lt_0_1_gwei": ("0", "100000000"),
    "0_1_to_0_3_gwei": ("100000000", "300000000"),
    "0_3_to_0_6_gwei": ("300000000", "600000000"),
    "0_6_to_1_5_gwei": ("600000000", "1500000000"),
    "gte_1_5_gwei": ("1500000000", None),
}
_ATTRIBUTION_GAS_QUANTILE_KEYS = ("min", "p25", "median", "p75", "max")
_ATTRIBUTION_BURN_SIZE_BUCKETS = (
    "lt_0_05_reth",
    "0_05_to_0_2_reth",
    "0_2_to_1_0_reth",
    "gte_1_0_reth",
)
_ATTRIBUTION_BURN_SIZE_BUCKET_SET = frozenset(_ATTRIBUTION_BURN_SIZE_BUCKETS)
_MAX_ATTRIBUTION_TOP_BURNERS = 50
_CAMPAIGN_CLOSEOUT_SCHEMA = "oasis.reth-campaign-closeout.v1"
_DASHBOARD_SCHEMA = "oasis.reth-burn-campaign-dashboard.v1"
_PBS_DRILL_SCHEMA = "oasis.reth-dynamic-pbs-drill.v1"
_STATIC_THREE_POOL_5BPS_GATE_STATUS = "unchanged_not_evaluated_here"
_HASH32_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")
_CLOSEOUT_CORE_ROUTE_CLASSES = (
    "inventory_only",
    "direct_eth_reth",
    "wsteth_two_hop",
)
_CLOSEOUT_CORE_ROUTE_CLASS_SET = frozenset(_CLOSEOUT_CORE_ROUTE_CLASSES)
_CLOSEOUT_ATOMIC_MODES = ("atomic_ekubo", "atomic_wsteth_two_hop")
_CLOSEOUT_ATOMIC_MODE_SET = frozenset(_CLOSEOUT_ATOMIC_MODES)
_CLOSEOUT_EXECUTOR_MODES = ("atomic_ekubo", "atomic_wsteth_two_hop", "inventory")
_CLOSEOUT_EXECUTOR_MODE_SET = frozenset(_CLOSEOUT_EXECUTOR_MODES)
_CLOSEOUT_EXECUTOR_MODE_TO_MAINNET_CLASS: dict[str, str] = {
    "atomic_ekubo": "direct_eth_reth",
    "atomic_wsteth_two_hop": "wsteth_two_hop",
    "inventory": "inventory_only",
}
_CLOSEOUT_LEGACY_PROGRESS_KEYS = frozenset(
    {
        "runs_completed",
        "target_runs",
        "completion_bps",
        "campaign_complete",
        "from_block",
        "to_block",
        "blocks_span",
        "zero_gap_verified",
        "unique_receipts",
        "conservation_verified_count",
        "attribution_runs_scanned",
        "attribution_raw_logs_verified_runs",
        "total_reth_burned_wei",
        "total_eth_redeemed_wei",
        "requests_used",
        "rpc_cost_usd_micros",
    }
)
_CLOSEOUT_PROGRESS_KEYS = _CLOSEOUT_LEGACY_PROGRESS_KEYS | frozenset(
    {
        "forward_event_span_seconds",
        "seven_day_window_satisfied",
    }
)
_SEVEN_DAY_WINDOW_SECONDS = 604_800
_SIZE_SWEEP_OPTIMAL_ROUTE_KEYS = frozenset(
    {
        "direct_single",
        "direct_split",
        "light_inventory",
        "none",
        "wsteth_two_hop",
    }
)
_SIZE_SWEEP_CAPACITY_KEYS = frozenset(
    {
        "capacity_mode",
        "blocks_capacity_exhausted",
        "blocks_unbounded_would_revert",
        "capacity_cap_sizes_injected",
        "total_sizes_filtered_by_capacity",
    }
)
_SIZE_SWEEP_BOUNDED_CAPACITY_MODES = frozenset({"collateral", "collateral_plus_eip4895"})
_CLOSEOUT_REGIME_KEYS = frozenset(
    {
        "unknown_base_fee_count",
        "low_base_fee_inventory_share_bps",
        "mid_base_fee_inventory_share_bps",
        "high_base_fee_inventory_share_bps",
        "elevated_base_fee_inventory_share_bps",
        "high_base_fee_wsteth_receipts",
        "above_0_6_gwei_total_receipts",
        "inventory_share_rises_with_base_fee",
        "wsteth_eliminated_above_0_6_gwei",
        "inventory_zero_priority_share_bps",
        "direct_zero_priority_share_bps",
        "wsteth_zero_priority_share_bps",
        "burn_size_direct_whale_share_bps",
        "burn_size_whale_total_receipts",
        "burn_size_whale_direct_receipts",
        "wsteth_reth_burned_wei",
        "direct_reth_burned_wei",
        "wsteth_vs_direct_volume_ratio",
        "true_base_fee_buckets",
        "bidding_channels",
    }
)
_CLOSEOUT_REGIME_BUCKET_KEYS = frozenset(
    {
        "total_receipts",
        "inventory_only_count",
        "inventory_only_share_bps",
        "direct_eth_reth_count",
        "direct_eth_reth_share_bps",
        "wsteth_two_hop_count",
        "wsteth_two_hop_share_bps",
        "total_reth_burned_wei",
    }
)
_CLOSEOUT_BIDDING_KEYS = frozenset(
    {
        "known_priority_fee_count",
        "unknown_priority_fee_count",
        "zero_priority_fee_count",
        "positive_priority_fee_count",
        "zero_priority_share_bps",
        "priority_fee_paid_sum_wei",
        "median_priority_fee_wei",
    }
)
_CLOSEOUT_GAS_BENCHMARKS_KEYS = frozenset(
    {
        "mainnet_gas_used_by_route_class",
        "pbs_drill_summary",
        "osaka_anvil_vs_mainnet",
    }
)
_CLOSEOUT_GAS_QUANTILE_KEYS = frozenset({"n", "min", "p25", "median", "p75", "max"})
_CLOSEOUT_GAS_COMPARISON_KEYS = frozenset(
    {
        "executor_mode",
        "mainnet_route_class",
        "executed_gas_used",
        "executed_scenarios",
        "mainnet_sample_count",
        "mainnet_min_gas",
        "mainnet_p25_gas",
        "mainnet_median_gas",
        "delta_vs_median_gas",
        "savings_vs_median_bps",
        "delta_vs_p25_gas",
        "savings_vs_p25_bps",
        "delta_vs_min_gas",
        "savings_vs_min_bps",
        "beats_mainnet_min",
    }
)
_CLOSEOUT_LEGACY_PBS_SUMMARY_KEYS = frozenset(
    {
        "schema",
        "report_sha256",
        "hardfork",
        "fork_block_number",
        "fork_block_hash",
        "probe_size_reth_wei",
        "all_scenarios_passed",
        "all_invariants_passed",
        "self_bid_collisions_admitted",
        "self_bid_collisions_prevented",
        "dynamic_regime_switching_verified",
        "both_atomic_paths_executed_onchain",
        "both_atomic_paths_selected_naturally",
        "executed_atomic_gas_used",
        "rust_dual_engine_consensus",
        "lifecycle_calibration",
    }
)
_CLOSEOUT_PBS_SUMMARY_KEYS = _CLOSEOUT_LEGACY_PBS_SUMMARY_KEYS | frozenset(
    {
        "all_three_paths_executed_onchain",
        "executed_inventory_gas_used",
    }
)
_CLOSEOUT_SAFETY_KEYS = frozenset(
    {
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
        "static_three_pool_5bps_gate_status",
    }
)
_INFLOW_BACKTEST_SCHEMA = "oasis.reth-inflow-event-backtest.v1"
_INFLOW_BUCKETS = ("0d", "1d", "2d", "3d", "4d_plus")
_INFLOW_BUCKET_SET = frozenset(_INFLOW_BUCKETS)
_INFLOW_PACKED_BUCKETS = ("0d", "1d", "2d")
_INFLOW_PACKED_BUCKET_SET = frozenset(_INFLOW_PACKED_BUCKETS)
_INFLOW_CF_ROUTE_CLASSES = ("inventory_only", "direct_eth_reth", "wsteth_two_hop")
_INFLOW_CF_ROUTE_CLASS_SET = frozenset(_INFLOW_CF_ROUTE_CLASSES)
_INFLOW_GAS_0D_SOURCES = frozenset({"default", "pbs_drill", "cli_override"})
_INFLOW_GAS_INC_SOURCES = frozenset({"default", "pbs_drill", "cli_override"})
_INFLOW_ELEVATED_BASE_FEE_WEI = 300_000_000
_INFLOW_GAS_MODEL_KEYS = frozenset(
    {
        "inventory_0d_gas",
        "ekubo_0d_gas",
        "wsteth_0d_gas",
        "minipool_gas_increment",
        "inventory_0d_gas_source",
        "ekubo_0d_gas_source",
        "wsteth_0d_gas_source",
        "minipool_gas_increment_source",
        "elevated_base_fee_threshold_wei",
        "counterfactual_caveat",
    }
)
_INFLOW_GAS_MODEL_DUAL_TIER_KEYS = _INFLOW_GAS_MODEL_KEYS | frozenset(
    {
        "additional_minipool_gas_increment",
        "additional_minipool_gas_increment_source",
    }
)
_INFLOW_DOMINANCE_KEYS = frozenset(
    {
        "total_receipts",
        "zero_minipool_receipts",
        "zero_minipool_share_bps",
        "bundled_minipool_receipts",
        "bundled_minipool_share_bps",
        "single_minipool_receipts",
        "single_minipool_share_bps",
        "packed_0d_1d_coverage_receipts",
        "packed_0d_1d_coverage_bps",
        "packed_0d_1d_2d_coverage_receipts",
        "packed_0d_1d_2d_coverage_bps",
        "dominant_minipool_bucket",
    }
)
_INFLOW_BUCKET_KEYS = frozenset(
    {
        "receipts_count",
        "share_bps",
        "total_reth_burned_wei",
        "total_eth_redeemed_wei",
        "gas_used_stats",
        "median_base_fee_wei",
        "median_priority_fee_wei",
        "total_priority_fee_wei",
        "top_of_block_tx_index_0_count",
        "early_block_tx_index_le_3_count",
    }
)
_INFLOW_BURN_CLUSTERING_KEYS = frozenset(
    {
        "total_burns",
        "unique_burn_blocks",
        "multi_burn_blocks",
        "tx_index_0_count",
        "tx_index_1_to_3_count",
        "tx_index_4_to_10_count",
        "tx_index_gt_10_count",
        "block_span",
        "burns_per_1000_blocks_bps",
    }
)
_INFLOW_CF_KEYS = frozenset(
    {
        "is_counterfactual",
        "executable_profit_guarantee",
        "disclaimer",
        "elevated_base_fee_threshold_wei",
        "route_class_evaluated_counts",
        "by_bucket",
        "0d_to_2d_total",
    }
)
_INFLOW_CF_ENTRY_KEYS = frozenset(
    {
        "receipts_evaluated",
        "gas_beats_observed_count",
        "gas_beats_observed_share_bps",
        "median_gas_delta",
        "total_base_fee_savings_wei",
        "total_effective_fee_savings_wei",
        "elevated_base_fee_ge_0_3_gwei_savings_wei",
    }
)
_DEPOSIT_PROBE_SCHEMA = "oasis.reth-deposit-pool-inflow-probe.v1"
_DEPOSIT_PROBE_ROCKET_STORAGE = "0x1d8f8f00cfa6758d7be78336684788fb0ee0fa46"
_DEPOSIT_PROBE_RETH_ADDRESS = "0xae78736cd615f374d3085123a210448e74fc6393"
_DEPOSIT_PROBE_ZERO_ADDR = "0x0000000000000000000000000000000000000000"
_DEPOSIT_PROBE_ZERO_HASH32 = "0x" + "0" * 64
_DEPOSIT_PROBE_WAD = 10**18
_DEPOSIT_PROBE_MAX_LAG_MIN = 1
_DEPOSIT_PROBE_MAX_LAG_MAX = 500
_DEPOSIT_PROBE_ADDR_RE = re.compile(r"^0x[0-9a-f]{40}$")
_DEPOSIT_PROBE_HASH32_RE = re.compile(r"^0x[0-9a-f]{64}$")
_DEPOSIT_PROBE_PROVENANCE_KEYS = frozenset(
    {
        "chain_id",
        "rpc_url_redacted",
        "rocket_storage_address",
        "deposit_pool_address",
        "reth_address",
        "from_block",
        "to_block",
        "to_block_hash",
        "to_block_timestamp",
        "block_span",
        "requests_used",
        "rpc_cost_usd_micros",
        "evidence_count",
        "evidence_digest_sha256",
    }
)
_DEPOSIT_PROBE_CURRENT_STATE_KEYS = frozenset(
    {
        "deposit_pool_balance_wei",
        "deposit_pool_excess_balance_wei",
        "reth_total_collateral_wei",
        "exchange_rate_wad",
        "max_burnable_reth_wei",
    }
)
_DEPOSIT_PROBE_DEPOSIT_SUMMARY_KEYS = frozenset(
    {
        "total_deposits",
        "whale_deposits_ge_threshold",
        "whale_threshold_eth_wei",
        "total_deposit_eth_wei",
        "median_deposit_eth_wei",
        "max_deposit_eth_wei",
        "total_burns_in_window",
        "total_burn_eth_wei",
    }
)
_DEPOSIT_PROBE_CAPTURE_LAG_KEYS = frozenset(
    {
        "max_lag_blocks",
        "paired_deposits",
        "unpaired_beyond_horizon",
        "paired_same_block_h0",
        "paired_within_1_block",
        "paired_within_5_blocks",
        "same_block_backrun_share_bps",
        "within_1_block_capture_share_bps",
        "within_5_block_capture_share_bps",
        "whale_paired_same_block_h0",
        "whale_same_block_share_bps",
        "lag_blocks_stats",
    }
)
_MINIPOOL_SCAN_SCHEMA = "oasis.reth-active-minipool-scan.v1"
_MINIPOOL_SCAN_MULTICALL3 = "0xca11bde05977b3631167028862be2a173976ca11"
_MINIPOOL_SCAN_MODES = frozenset({"latest", "strided"})
_MINIPOOL_SCAN_SAMPLE_MIN = 1
_MINIPOOL_SCAN_SAMPLE_MAX = 512
_MINIPOOL_SCAN_MAX_TOP = 32
_MINIPOOL_SCAN_REWARDS_MAX_WEI = 8 * 10**18
_MINIPOOL_SCAN_EMPIRICAL_1ST_GAS = 51_481
_MINIPOOL_SCAN_EMPIRICAL_ADD_GAS = 44_932
_MINIPOOL_SCAN_PROVENANCE_KEYS = frozenset(
    {
        "chain_id",
        "rpc_url_redacted",
        "rocket_storage_address",
        "minipool_manager_address",
        "deposit_pool_address",
        "reth_address",
        "multicall3_address",
        "block_number",
        "block_hash",
        "block_timestamp",
        "base_fee_per_gas_wei",
        "scan_mode",
        "sample_count_requested",
        "requests_used",
        "rpc_cost_usd_micros",
        "evidence_count",
        "evidence_digest_sha256",
    }
)
_MINIPOOL_SCAN_NETWORK_STATE_KEYS = frozenset(
    {
        "total_minipools_on_chain",
        "staking_minipools_on_chain",
        "deposit_pool_balance_wei",
        "deposit_pool_excess_balance_wei",
        "reth_total_collateral_wei",
        "exchange_rate_wad",
        "existing_max_burnable_reth_wei",
    }
)
_MINIPOOL_SCAN_SUMMARY_KEYS = frozenset(
    {
        "minipools_sampled",
        "multicall_failures",
        "staking_sampled",
        "non_finalised_staking_sampled",
        "with_nonzero_eth_balance",
        "excluded_refund_only_count",
        "excluded_above_8eth_count",
        "eligible_rewards_only_count",
        "total_distributable_eth_wei",
        "total_protocol_share_eth_wei",
        "top_1_protocol_share_eth_wei",
        "top_2_protocol_share_eth_wei",
        "top_8_protocol_share_eth_wei",
        "top_8_max_additional_burnable_reth_wei",
        "empirical_first_minipool_gas",
        "empirical_additional_minipool_gas",
        "min_protocol_share_to_cover_1st_mp_gas_at_100bps_wei",
        "candidates_above_1st_mp_gas_breakeven_100bps",
    }
)
_MINIPOOL_SCAN_CANDIDATE_KEYS = frozenset(
    {
        "index",
        "address",
        "eth_balance_wei",
        "node_refund_balance_wei",
        "distributable_balance_wei",
        "protocol_share_eth_wei",
        "node_deposit_wei",
        "user_deposit_wei",
        "node_fee_wad",
    }
)
_EIP4895_PROBE_SCHEMA = "oasis.reth-eip4895-withdrawal-probe.v1"
_EIP4895_PROBE_GWEI_TO_WEI = 10**9
_EIP4895_PROBE_REWARDS_MAX_WEI = 8 * 10**18
_EIP4895_PROBE_MAX_WITHDRAWALS_PER_BLOCK = 16
_EIP4895_PROBE_BLOCK_COUNT_MIN = 1
_EIP4895_PROBE_BLOCK_COUNT_MAX = 240
_EIP4895_PROBE_MAX_LAG_MIN = 1
_EIP4895_PROBE_MAX_LAG_MAX = 240
_EIP4895_PROBE_MAX_RETAINED_EVENTS = 256
_EIP4895_PROBE_PROVENANCE_KEYS = frozenset(
    {
        "chain_id",
        "rpc_url_redacted",
        "rocket_storage_address",
        "minipool_manager_address",
        "reth_address",
        "multicall3_address",
        "from_block",
        "to_block",
        "from_block_hash",
        "to_block_hash",
        "to_block_timestamp",
        "block_count",
        "requests_used",
        "rpc_cost_usd_micros",
        "evidence_count",
        "evidence_digest_sha256",
    }
)
_EIP4895_PROBE_WITHDRAWAL_SUMMARY_KEYS = frozenset(
    {
        "total_eip4895_withdrawals",
        "unique_withdrawal_addresses",
        "rp_minipool_withdrawals",
        "rp_unique_minipools_hit",
        "rp_rewards_sweep_count",
        "rp_full_exit_ge_8eth_count",
        "rp_withdrawal_share_bps",
        "total_rp_withdrawal_eth_wei",
        "rp_rewards_sweep_eth_wei",
        "median_rp_rewards_sweep_eth_wei",
        "max_rp_rewards_sweep_eth_wei",
        "total_ether_deposited_logs",
        "total_tokens_burned_logs",
    }
)
_EIP4895_PROBE_COOCCURRENCE_KEYS = frozenset(
    {
        "blocks_with_0_rp_sweeps",
        "blocks_with_1_rp_sweep",
        "blocks_with_2_rp_sweeps",
        "blocks_with_3_rp_sweeps",
        "blocks_with_4plus_rp_sweeps",
        "max_rp_sweeps_in_single_block",
        "multi_sweep_blocks_ge_2",
    }
)
_EIP4895_PROBE_CAPTURE_LAG_KEYS = frozenset(
    {
        "max_lag_blocks",
        "paired_rewards_sweeps",
        "unpaired_rewards_sweeps",
        "same_tx_burn_paired_count",
        "paired_same_block_h0",
        "paired_within_1_block",
        "paired_within_5_blocks",
        "same_block_capture_share_bps",
        "within_1_block_capture_share_bps",
        "within_5_block_capture_share_bps",
        "lag_blocks_stats",
    }
)
_EIP4895_PROBE_EVENT_ROW_KEYS = frozenset(
    {
        "block_number",
        "block_hash",
        "withdrawal_index",
        "validator_index",
        "minipool_address",
        "amount_gwei",
        "amount_wei",
        "is_rewards_sweep",
        "paired_deposit_block",
        "paired_deposit_tx_hash",
        "paired_deposit_eth_wei",
        "same_tx_burn_paired",
        "lag_blocks",
    }
)
_INFLOW_TAXONOMY_SCHEMA = "oasis.reth-inflow-taxonomy-probe.v1"
_INFLOW_TAXONOMY_SOURCE_CLASSES = (
    "megapool",
    "node_distributor",
    "minipool_rewards_sweep",
    "minipool_full_exit",
    "deposit_pool",
    "smoothing_pool",
    "other",
)
_INFLOW_TAXONOMY_SOURCE_CLASS_SET = frozenset(_INFLOW_TAXONOMY_SOURCE_CLASSES)
_INFLOW_TAXONOMY_NON_MINIPOOL_CLASSES = (
    "megapool",
    "node_distributor",
    "deposit_pool",
    "smoothing_pool",
    "other",
)
_INFLOW_TAXONOMY_BLOCK_SPAN_MIN = 1
_INFLOW_TAXONOMY_BLOCK_SPAN_MAX = 20_000
_INFLOW_TAXONOMY_REWARDS_MAX_WEI = 8 * 10**18
_INFLOW_TAXONOMY_MAX_TOP_SENDERS = 20
_INFLOW_TAXONOMY_PROVENANCE_KEYS = frozenset(
    {
        "chain_id",
        "rpc_url_redacted",
        "rocket_storage_address",
        "minipool_manager_address",
        "deposit_pool_address",
        "smoothing_pool_address",
        "megapool_manager_address",
        "reth_address",
        "multicall3_address",
        "from_block",
        "to_block",
        "to_block_hash",
        "to_block_timestamp",
        "block_span",
        "requests_used",
        "rpc_cost_usd_micros",
        "evidence_count",
        "evidence_digest_sha256",
    }
)
_INFLOW_TAXONOMY_SUMMARY_KEYS = frozenset(
    {
        "total_ether_deposited_events",
        "total_unique_senders",
        "total_deposited_eth_wei",
        "total_tokens_burned_events",
        "total_burned_eth_wei",
        "same_tx_burn_bundled_events",
        "same_tx_burn_bundled_share_bps",
        "same_block_burn_events",
        "same_block_burn_share_bps",
        "distribute_noarg_events",
        "distribute_noarg_event_share_bps",
        "distribute_noarg_eth_wei",
        "distribute_noarg_eth_share_bps",
        "dominant_event_source",
        "dominant_eth_source",
    }
)
_INFLOW_TAXONOMY_CLASS_ROW_KEYS = frozenset(
    {
        "events_count",
        "unique_senders",
        "event_share_bps",
        "total_eth_wei",
        "eth_share_bps",
        "same_tx_burn_bundled_count",
        "same_tx_burn_share_bps",
        "same_block_burn_count",
        "max_event_eth_wei",
    }
)
_INFLOW_TAXONOMY_TOP_SENDER_KEYS = frozenset(
    {
        "address",
        "source_class",
        "events_count",
        "total_eth_wei",
        "same_tx_burn_bundled_count",
        "max_event_eth_wei",
    }
)
_SATURN_SCAN_SCHEMA = "oasis.reth-saturn-inflow-scan.v1"
_SATURN_SCAN_MODES = frozenset({"all", "latest", "strided"})
_SATURN_SCAN_SOURCE_KINDS = frozenset({"megapool", "node_distributor"})
_SATURN_SCAN_LOCK_REASON = "pending_validator_exit"
_SATURN_SCAN_MAX_NODES_CAP = 10_000
_SATURN_SCAN_MIN_GAS_COST = 1
_SATURN_SCAN_MAX_GAS_COST = 1_000_000
_SATURN_SCAN_MAX_CANDIDATES = 256
_SATURN_SCAN_PROVENANCE_KEYS = frozenset(
    {
        "chain_id",
        "rpc_url_redacted",
        "rocket_storage_address",
        "node_manager_address",
        "megapool_factory_address",
        "node_distributor_factory_address",
        "deposit_pool_address",
        "reth_address",
        "multicall3_address",
        "block_number",
        "block_hash",
        "block_timestamp",
        "base_fee_per_gas_wei",
        "scan_mode",
        "skip_node_distributors",
        "megapool_gas_cost",
        "node_distributor_gas_cost",
        "requests_used",
        "rpc_cost_usd_micros",
        "evidence_count",
        "evidence_digest_sha256",
    }
)
_SATURN_SCAN_PROTOCOL_STATE_KEYS = frozenset(
    {
        "reth_total_collateral_wei",
        "reth_exchange_rate_wad",
        "deposit_pool_balance_wei",
        "deposit_pool_excess_wei",
        "total_nodes_onchain",
        "nodes_scanned",
    }
)
_SATURN_SCAN_SUMMARY_KEYS = frozenset(
    {
        "megapools_deployed",
        "megapools_active_validators_total",
        "megapools_with_balance",
        "megapools_refund_only",
        "megapools_distributable",
        "megapool_distributable_eth_wei",
        "megapool_protocol_share_eth_wei",
        "megapools_exit_locked",
        "megapool_exit_locked_distributable_eth_wei",
        "megapool_exit_locked_protocol_share_eth_wei",
        "megapool_refund_balance_eth_wei",
        "node_distributors_initialised",
        "node_distributors_with_balance",
        "node_distributors_distributable",
        "node_distributor_distributable_eth_wei",
        "node_distributor_protocol_share_eth_wei",
        "total_distributable_candidates",
        "total_protocol_share_eth_wei",
        "candidates_exceeding_100bps_breakeven",
    }
)
_SATURN_SCAN_CANDIDATE_KEYS = frozenset(
    {
        "address",
        "node_address",
        "source_kind",
        "eth_balance_wei",
        "distributable_balance_wei",
        "protocol_share_eth_wei",
        "refund_value_wei",
        "active_validator_count",
        "exiting_validator_count",
        "debt_wei",
        "gas_cost",
        "breakeven_base_fee_wei",
        "allowlisted",
    }
)
_SATURN_SCAN_EXIT_LOCKED_KEYS = frozenset(
    {
        "address",
        "node_address",
        "source_kind",
        "eth_balance_wei",
        "distributable_balance_wei",
        "protocol_share_eth_wei",
        "refund_value_wei",
        "active_validator_count",
        "exiting_validator_count",
        "debt_wei",
        "gas_cost",
        "breakeven_base_fee_wei",
        "lock_reason",
    }
)
_WHALE_EXIT_SPLIT_EXIT_MODES = frozenset({"inflow_taxonomy_probe", "explicit_exit_deposits"})
_WHALE_EXIT_SPLIT_WINNER_STRATEGIES = frozenset(
    {
        "single_venue_direct",
        "multivenue_cl_split",
        "wsteth_two_hop_atomic",
        "light_inventory_0d",
        "hybrid_inventory_plus_split",
        "none_profitable",
    }
)
_WHALE_EXIT_SPLIT_MAX_EVENTS = 256
_SATURN_EXIT_UNLOCKS_SCHEMA = "oasis.reth-saturn-exit-unlock-probe.v1"
_SATURN_EXIT_UNLOCKS_STATUSES = frozenset(
    {"unlocked_callable", "exit_locked", "unlocked_swept", "idle"}
)
_SATURN_EXIT_UNLOCKS_MAX_LOOKBACK = 20_000
_SATURN_EXIT_UNLOCKS_MAX_WATCHED = 256
_SATURN_EXIT_UNLOCKS_MAX_VALIDATORS = 10_000
_SATURN_EXIT_UNLOCKS_MAX_VAL_BATCH = 256
_SATURN_EXIT_UNLOCKS_MAX_PUBKEYS = 256
_SATURN_EXIT_UNLOCKS_PROVENANCE_KEYS = frozenset(
    {
        "chain_id",
        "rpc_url_redacted",
        "reth_address",
        "multicall3_address",
        "block_number",
        "block_hash",
        "block_timestamp",
        "base_fee_per_gas_wei",
        "baseline_scan_schema",
        "baseline_scan_sha256",
        "baseline_block_number",
        "baseline_block_hash",
        "log_from_block",
        "log_to_block",
        "log_scan_blocks",
        "megapool_gas_cost",
        "validator_batch_size",
        "max_pubkeys_per_megapool",
        "requests_used",
        "rpc_cost_usd_micros",
        "evidence_count",
        "evidence_digest_sha256",
    }
)
_SATURN_EXIT_UNLOCKS_SUMMARY_KEYS = frozenset(
    {
        "watched_count",
        "still_exit_locked_count",
        "unlocked_callable_count",
        "unlocked_swept_count",
        "total_exiting_validators",
        "total_pubkeys_captured",
        "total_locked_distributable_eth_wei",
        "total_locked_protocol_share_eth_wei",
        "total_callable_protocol_share_eth_wei",
        "total_protocol_share_delta_wei",
        "unlock_deposit_events_observed",
        "unlock_same_tx_bundled_burns_observed",
    }
)
_SATURN_EXIT_UNLOCKS_WATCHED_RAW_KEYS = frozenset(
    {
        "address",
        "node_address",
        "eth_balance_wei",
        "distributable_balance_wei",
        "protocol_share_eth_wei",
        "refund_value_wei",
        "active_validator_count",
        "validator_count",
        "exiting_validator_count",
        "locked_validator_count",
        "debt_wei",
        "gas_cost",
        "breakeven_base_fee_wei",
        "status",
        "unlocked_since_baseline",
        "baseline_exiting_validator_count",
        "baseline_pending_rewards_wei",
        "baseline_protocol_share_eth_wei",
        "blocks_elapsed",
        "pending_rewards_delta_wei",
        "protocol_share_delta_wei",
        "exiting_validator_count_delta",
        "protocol_share_per_1000_blocks_wei",
        "exiting_validators",
    }
)
_SATURN_EXIT_UNLOCKS_VALIDATOR_KEYS = frozenset(
    {
        "validator_id",
        "pubkey_hex",
        "exiting",
        "locked",
        "exit_balance",
        "withdrawable_epoch",
    }
)
_SATURN_EXIT_UNLOCKS_EVENT_KEYS = frozenset(
    {
        "block_number",
        "log_index",
        "tx_hash",
        "megapool_address",
        "eth_deposited_wei",
        "same_tx_burn_bundled",
    }
)
_WHALE_OSAKA_DRILL_SCHEMA = "oasis.reth-whale-exit-osaka-drill.v1"
_WHALE_OSAKA_DRILL_HARDFORKS = frozenset({"osaka", "prague", "cancun"})
_WHALE_OSAKA_DRILL_BACKENDS = frozenset({"local", "docker"})
_WHALE_OSAKA_DRILL_ATOMIC_STRATEGIES = (
    "atomic_ekubo_single_0d",
    "atomic_wsteth_two_hop_0d",
    "atomic_tri_split_0d",
)
_WHALE_OSAKA_DRILL_INVENTORY_STRATEGIES = (
    "inventory_light_1_23_reth_0d",
    "inventory_full_whale_0d",
)
_WHALE_OSAKA_DRILL_STRATEGY_NAMES = (
    *_WHALE_OSAKA_DRILL_ATOMIC_STRATEGIES,
    *_WHALE_OSAKA_DRILL_INVENTORY_STRATEGIES,
)
_WHALE_OSAKA_DRILL_STRATEGY_SET = frozenset(_WHALE_OSAKA_DRILL_STRATEGY_NAMES)
_WHALE_OSAKA_DRILL_WINNERS = frozenset((*_WHALE_OSAKA_DRILL_STRATEGY_NAMES, "none_profitable"))
_WHALE_OSAKA_DRILL_ENTRYPOINT_VENUES: dict[str, list[str]] = {
    "executeAtomicBurnTriSplit": ["ekubo", "univ4", "univ3"],
    "executeAtomicBurnEkuboUniV4Split": ["ekubo", "univ4"],
    "executeAtomicBurnUniV4UniV3Split": ["univ4", "univ3"],
    "executeAtomicBurnEkubo": ["ekubo"],
    "executeAtomicBurnUniV4": ["univ4"],
}
_WHALE_OSAKA_DRILL_MIN_TX_GAS = 21_000
_WHALE_OSAKA_DRILL_MAX_SENTINEL = 1_000_000_000
_BEACON_COUNTDOWN_SCHEMA = "oasis.reth-beacon-unlock-countdown.v1"
_BEACON_COUNTDOWN_STATE_IDS = frozenset({"finalized", "head"})
_BEACON_COUNTDOWN_GENESIS_TIME = 1_606_824_023
_BEACON_COUNTDOWN_GENESIS_ROOT = (
    "0x4b363db94e286120d76eb905340fdd4e54bfe9f06bf33ff6cf5ad27f511bfe95"
)
_BEACON_COUNTDOWN_SLOTS_PER_EPOCH = 32
_BEACON_COUNTDOWN_SECONDS_PER_SLOT = 12
_BEACON_COUNTDOWN_FAR_FUTURE_EPOCH = (1 << 64) - 1
_BEACON_COUNTDOWN_UINT64_MAX = (1 << 64) - 1
_BEACON_COUNTDOWN_JS_MAX_SAFE_INT = (1 << 53) - 1
_BEACON_COUNTDOWN_MAX_FINITE_EPOCH = 100_000_000_000
_BEACON_COUNTDOWN_MAX_BATCH = 128
_BEACON_COUNTDOWN_MAX_MEGAPOOLS = 256
_BEACON_COUNTDOWN_MAX_VALIDATORS = 10_000
_BEACON_COUNTDOWN_SECONDS_24H = 86_400
_BEACON_COUNTDOWN_SECONDS_7D = 604_800
_BEACON_COUNTDOWN_NONE_SECS = 10**18
_BEACON_COUNTDOWN_VAL_STATUSES = frozenset(
    {
        "pending_initialized",
        "pending_queued",
        "active_ongoing",
        "active_exiting",
        "active_slashed",
        "exited_unslashed",
        "exited_slashed",
        "withdrawal_possible",
        "withdrawal_done",
    }
)
_BEACON_COUNTDOWN_READINESS_STATES = frozenset(
    {
        "already_unlocked",
        "ready_now",
        "imminent_lt_24h",
        "near_lt_7d",
        "delayed_gt_7d",
        "delayed_slashed",
        "unknown_far_future",
    }
)
_BEACON_COUNTDOWN_PROVENANCE_KEYS = frozenset(
    {
        "chain_id",
        "beacon_url_redacted",
        "state_id",
        "genesis_time",
        "genesis_validators_root",
        "slots_per_epoch",
        "seconds_per_slot",
        "head_slot",
        "head_epoch",
        "head_root",
        "head_timestamp_s",
        "exit_unlocks_schema",
        "exit_unlocks_sha256",
        "exit_unlocks_block_number",
        "exit_unlocks_block_hash",
        "validator_batch_size",
        "requests_used",
        "rpc_cost_usd_micros",
        "evidence_count",
        "evidence_digest_sha256",
    }
)
_BEACON_COUNTDOWN_SUMMARY_KEYS = frozenset(
    {
        "megapools_tracked",
        "validators_requested",
        "validators_resolved",
        "slashed_validators_total",
        "ready_for_final_balance_total",
        "far_future_validators_total",
        "megapools_ready_now",
        "megapools_imminent_lt_24h",
        "megapools_near_lt_7d",
        "megapools_delayed_slashed",
        "megapools_delayed_gt_7d",
        "megapools_unknown_far_future",
        "total_locked_protocol_share_eth_wei",
        "ready_now_protocol_share_eth_wei",
        "imminent_24h_protocol_share_eth_wei",
    }
)
_BEACON_COUNTDOWN_MEGAPOOL_RAW_KEYS = frozenset(
    {
        "address",
        "node_address",
        "watch_status",
        "protocol_share_eth_wei",
        "distributable_balance_wei",
        "exiting_validator_count",
        "exiting_pubkeys_captured",
        "exiting_validators_resolved",
        "all_exiting_pubkeys_resolved",
        "status_counts",
        "slashed_count",
        "ready_for_final_balance_count",
        "far_future_exit_count",
        "total_validator_balance_gwei",
        "max_withdrawable_epoch",
        "earliest_unlock_slot",
        "epochs_until_unlock",
        "seconds_until_unlock",
        "earliest_unlock_timestamp_s",
        "unlock_readiness",
        "validators",
    }
)
_BEACON_COUNTDOWN_VALIDATOR_KEYS = frozenset(
    {
        "validator_id",
        "pubkey_hex",
        "beacon_index",
        "status",
        "balance_gwei",
        "effective_balance_gwei",
        "withdrawal_credentials",
        "withdrawal_credentials_verified",
        "slashed",
        "activation_epoch",
        "exit_epoch",
        "withdrawable_epoch",
        "ready_for_final_balance",
        "epochs_until_withdrawable",
        "withdrawable_slot",
        "seconds_until_withdrawable",
        "withdrawable_timestamp_s",
    }
)
_DUAL_DEEP_2TX_DRILL_SCHEMA = "oasis.reth-dual-deep-2tx-osaka-drill.v1"
_DUAL_DEEP_2TX_SINGLE_STRATEGIES = (
    "ekubo_direct_only_1tx",
    "wsteth_two_hop_only_1tx",
)
_DUAL_DEEP_2TX_STRATEGY_NAMES = (
    "ekubo_direct_only_1tx",
    "wsteth_two_hop_only_1tx",
    "dual_deep_sequential_2tx",
)
_DUAL_DEEP_2TX_STRATEGY_SET = frozenset(_DUAL_DEEP_2TX_STRATEGY_NAMES)
_DUAL_DEEP_2TX_WINNERS = (*_DUAL_DEEP_2TX_STRATEGY_NAMES, "none_profitable")
_DUAL_DEEP_2TX_WINNER_SET = frozenset(_DUAL_DEEP_2TX_WINNERS)
_DUAL_DEEP_2TX_TIE_RANK: dict[str, int] = {
    "ekubo_direct_only_1tx": 3,
    "wsteth_two_hop_only_1tx": 2,
    "dual_deep_sequential_2tx": 1,
}
_DUAL_DEEP_2TX_EKUBO_PACKED_BYTES = 100
_DUAL_DEEP_2TX_WSTETH_PACKED_BYTES = 164
_DUAL_DEEP_2TX_MAX_SURGES = 16
_GWEI_DECIMAL_STR_RE = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$")
_MINIPOOL_SHARE_SOURCES = frozenset(
    {"onchain_multicall_verified", "offline_protocol_formula_diagnostic", "mixed"}
)
_DIRECT_QUOTE_STATUSES = frozenset(
    {"within_threshold", "outside_threshold", "insufficient_evidence"}
)
_DIRECT_BLOCKER_KEYS = frozenset(
    {
        "pools_without_level_matches",
        "burns_in_capture_gaps",
        "burns_outside_panel",
        "transactions_without_level_match",
    }
)


def _addr(byte_hex: str) -> str:
    return "0x" + byte_hex * 20


def _topic_addr(byte_hex: str) -> str:
    return "0x" + ("00" * 12) + (byte_hex * 20)


def _u256_word(value: int) -> str:
    return value.to_bytes(32, "big").hex()


def _i256_word(value: int) -> str:
    return (value & ((1 << 256) - 1)).to_bytes(32, "big").hex()


def _hash32(label: bytes) -> str:
    return "0x" + hashlib.sha256(label).hexdigest()


def _write_new(path: Path, payload: bytes) -> None:
    if path.is_symlink():
        raise ValueError(f"refusing symlink output path: {path}")
    with path.open("xb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())


def _sample_eqn_payload(now_ms: int) -> bytes:
    payload = {
        "items": [
            {
                "id": "radar-synth-oi-1",
                "no": 1,
                "path": "/monitor/1",
                "published_ts": now_ms - 15_000,
                "channels": ["oi", "binance"],
                "kind": "oi",
                "source": {"slug": "price_oi_move"},
                "i18n": {
                    "en": "[ETHUSDT] Binance Futures listing & OI +18.5%, price +7.2%",
                    "zh": "[ETHUSDT] 币安合约上新及持仓异动",
                },
                "coins": [{"symbol": "ETH"}],
                "data": {
                    "signal": "price_oi_move",
                    "symbol": "ETHUSDT",
                    "base": "ETH",
                    "exchange": "binance",
                    "market": "perp",
                    "window": 3600,
                    "price_pct": 7.2,
                    "oi_pct": 18.5,
                    "direction": "up",
                    "oi_usd": 120_000_000.0,
                    "market_cap": 300_000_000.0,
                    "oi_mc_ratio": 0.40,
                    "vol_24h_usd": 500_000_000.0,
                    "funding_rate_pct": -0.012,
                },
            },
            {
                "id": "radar-synth-sec-2",
                "no": 2,
                "path": "/main/2",
                "published_ts": now_ms - 5_000,
                "channels": ["main"],
                "kind": "news",
                "source": {"slug": "security_alert"},
                "i18n": {
                    "en": "URGENT: Protocol BadToken exploit & emergency pause freeze",
                    "zh": "紧急安全告警 BadToken 漏洞攻击并冻结",
                },
                "coins": [{"symbol": "BAD"}],
            },
        ],
        "next_cursor": None,
    }
    return canonical_json(payload)


def _run_rust_and_executor_engine(
    *,
    bench_iters: int,
    now_ms: int,
    bridge: FastpathBridge | None = None,
) -> dict[str, Any]:
    active_bridge = bridge if bridge is not None else FastpathBridge()
    weth = _addr("11")
    usdc = _addr("22")
    usdt = _addr("33")

    tick_v3 = -196_258
    tick_ss = -195_770
    sqrt_v3 = active_bridge.sqrt_price_at_tick(tick_v3)
    sqrt_ss = active_bridge.sqrt_price_at_tick(tick_ss)

    pools = [
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_addr("a1"),
            kind=PoolKind.V3,
            token0=weth,
            token1=usdc,
            decimals0=18,
            decimals1=6,
            fee_pips=500,
            sqrt_price_x96=sqrt_v3,
            tick=tick_v3,
            liquidity=20_000_000_000_000_000,
            ticks=(
                TickLiquidity(tick=-196_800, liquidity_net=10_000_000_000_000_000),
                TickLiquidity(tick=-195_800, liquidity_net=-10_000_000_000_000_000),
            ),
            block_number=57_800_000,
            timestamp_ms=now_ms,
        ),
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_addr("a2"),
            kind=PoolKind.AERODROME_STABLE,
            token0=usdc,
            token1=usdt,
            decimals0=6,
            decimals1=6,
            fee_pips=100,
            reserve0=5_000_000_000_000,
            reserve1=5_050_000_000_000,
            block_number=57_800_000,
            timestamp_ms=now_ms,
        ),
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_addr("a3"),
            kind=PoolKind.SLIPSTREAM,
            token0=weth,
            token1=usdc,
            decimals0=18,
            decimals1=6,
            fee_pips=500,
            sqrt_price_x96=sqrt_ss,
            tick=tick_ss,
            liquidity=20_000_000_000_000_000,
            ticks=(
                TickLiquidity(tick=-196_500, liquidity_net=5_000_000_000_000_000),
                TickLiquidity(tick=-195_200, liquidity_net=-5_000_000_000_000_000),
            ),
            block_number=57_800_000,
            timestamp_ms=now_ms,
        ),
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_addr("a4"),
            kind=PoolKind.V2,
            token0=weth,
            token1=usdt,
            decimals0=18,
            decimals1=6,
            fee_pips=3000,
            reserve0=100 * 10**18,
            reserve1=325_000 * 10**6,
            block_number=57_800_000,
            timestamp_ms=now_ms,
        ),
    ]

    graph = FastpathPoolGraph(bridge=active_bridge)
    for pool in pools:
        graph.upsert_pool(pool)

    gas_l2 = 2 * 10**14
    gas_l1 = 5 * 10**13
    report = graph.scan_cycles(
        [weth],
        max_hops=3,
        min_amount_in=10**16,
        max_amount_in=5 * 10**18,
        gas_cost_in_base=gas_l2,
        l1_fee_in_base=gas_l1,
        min_net_profit=10**14,
        block_number=57_800_000,
        timestamp_ns=now_ms * 1_000_000,
    )

    # Bit-exact differential check + isolated timing: Python vs Rust FFI & native binary
    sample_ticks = [-887_272, -196_258, -1, 0, 1, 195_770, 887_272]
    mismatches = 0
    for tick in sample_ticks:
        sq_py = liquidity_math.sqrt_price_at_tick(tick)
        sq_rs = active_bridge.sqrt_price_at_tick(tick)
        a0_py = liquidity_math.amount0_delta(
            sq_py, sq_py + 1_000_000_000_000, 10**18, round_up=True
        )
        a0_rs = active_bridge.amount0_delta(sq_rs, sq_rs + 1_000_000_000_000, 10**18, round_up=True)
        if sq_rs != sq_py or a0_rs != a0_py:
            mismatches += 1

    t_py0 = time.perf_counter_ns()
    for _ in range(bench_iters):
        for tick in sample_ticks:
            sq = liquidity_math.sqrt_price_at_tick(tick)
            liquidity_math.amount0_delta(sq, sq + 1_000_000_000_000, 10**18, round_up=True)
    py_ns = max(1, time.perf_counter_ns() - t_py0)

    t_rs0 = time.perf_counter_ns()
    for _ in range(bench_iters):
        for tick in sample_ticks:
            sq_rs = active_bridge.sqrt_price_at_tick(tick)
            active_bridge.amount0_delta(sq_rs, sq_rs + 1_000_000_000_000, 10**18, round_up=True)
    rs_ffi_ns = max(1, time.perf_counter_ns() - t_rs0)

    fastpath_bin = (
        Path(__file__).resolve().parents[1] / "crates" / "target" / "release" / "oasis-fastpath"
    )
    native_ns_per_scan: int | None = None
    if fastpath_bin.is_file():
        proc = commands.run(
            [str(fastpath_bin), "benchmark", "--iterations", str(bench_iters), "--hops", "3"],
            check=True,
            text=True,
            timeout=30,
        )
        bench_out = json.loads(proc.stdout)
        raw_ns = bench_out.get("ns_per_scan")
        if type(raw_ns) is int:
            native_ns_per_scan = raw_ns

    top: CycleCandidate = report.candidates[0]
    legs = tuple(
        SwapLegSpec(
            pool=hop.pool_id,
            token_in=hop.token_in,
            token_out=hop.token_out,
            zero_for_one=(hop.token_in < hop.token_out),
            sqrt_price_limit_x96=0,
            v2_fee_bps=30 if hop.kind is PoolKind.V2 else 0,
        )
        for hop in top.hops
    )
    executor_addr = _addr("e1")
    intent = AtomicCycleIntent(
        chain_id=BASE_CHAIN_ID,
        executor_address=executor_addr,
        executor_code_hash=_hash32(b"oasis-atomic-executor-v1"),
        nonce=1,
        deadline=(now_ms // 1000) + 12,
        profit_token=top.base_token,
        initial_amount=top.optimal_amount_in,
        min_net_profit=top.net_profit,
        guard=PrecheckGuardSpec(
            pool=pools[0].pool_id,
            min_sqrt_price_x96=max(1, sqrt_v3 - (sqrt_v3 // 100)),
            max_sqrt_price_x96=sqrt_v3 + (sqrt_v3 // 100),
        ),
        legs=legs,
    )
    calldata, calldata_sha256 = encode_execute_cycle_calldata(intent)

    tracker = RollingRevertBudgetTracker(
        RollingRevertBudgetPolicy(
            max_hourly_gas_burn_usd_micros=5_000_000,
            max_deep_reverts_per_hour=3,
            max_early_abort_gas=65_000,
        )
    )
    early_outcome = classify_execution_receipt(
        ReceiptClassificationInput(
            executor_address=executor_addr,
            status=1,
            gas_used=62_422,
            logs=(
                ReceiptLog(
                    address=executor_addr,
                    topics=(EARLY_ABORTED_TOPIC0,),
                    data="0x",
                ),
            ),
        ),
        tracker.policy,
    )
    success_outcome = classify_execution_receipt(
        ReceiptClassificationInput(
            executor_address=executor_addr,
            status=1,
            gas_used=138_000,
            logs=(
                ReceiptLog(
                    address=executor_addr,
                    topics=(CYCLE_EXECUTED_TOPIC0,),
                    data="0x",
                ),
            ),
        ),
        tracker.policy,
    )
    now_s = now_ms // 1000
    tracker.record(
        timestamp_s=now_s,
        outcome=early_outcome,
        gas_cost_usd_micros=15_000,
        realized_profit_usd_micros=0,
    )
    snap = tracker.record(
        timestamp_s=now_s + 1,
        outcome=success_outcome,
        gas_cost_usd_micros=35_000,
        realized_profit_usd_micros=450_000,
    )

    return {
        "cycles_evaluated": report.cycles_evaluated,
        "candidates_found": len(report.candidates),
        "rust_scan_elapsed_ns": report.elapsed_ns,
        "top_candidate": {
            "base_token": top.base_token,
            "hops": [hop.pool_id for hop in top.hops],
            "optimal_amount_in": str(top.optimal_amount_in),
            "amount_out": str(top.amount_out),
            "net_profit": str(top.net_profit),
        },
        "differential": {
            "bench_iters": bench_iters,
            "samples_checked": len(sample_ticks),
            "mismatches": mismatches,
            "bit_exact": mismatches == 0,
            "python_pure_ns": py_ns,
            "rust_ffi_ns": rs_ffi_ns,
            "rust_native_ns_per_cycle_scan": native_ns_per_scan,
        },
        "atomic_executor_bundle": {
            "intent_hash": intent.intent_hash,
            "calldata_bytes": len(calldata),
            "calldata_sha256": calldata_sha256,
            "revert_budget_status": snap.status.value,
            "early_abort_count": snap.early_abort_count,
            "net_gas_burn_usd_micros": snap.net_gas_burn_usd_micros,
        },
    }


def _run_eqn_and_launchpad_engine(
    *,
    mode: str,
    now_ms: int,
    eqn_channel: str,
    eqn_limit: int,
    eqn_client: EqnClient | None = None,
) -> tuple[dict[str, Any], bytes | None]:
    raw_bytes: bytes | None = None
    fetch_status = "synthetic_replay"
    fetch_error: str | None = None

    if mode == "public-shadow":
        try:
            if eqn_client is not None:
                batch = eqn_client.fetch_news(
                    channel=eqn_channel, limit=eqn_limit, received_ts_ms=now_ms
                )
            else:
                with EqnClient(max_requests=1, timeout_s=10.0) as client:
                    batch = client.fetch_news(
                        channel=eqn_channel, limit=eqn_limit, received_ts_ms=now_ms
                    )
            fetch_status = "ok"
            raw_bytes = canonical_json(
                {
                    "capture_id": batch.capture_id,
                    "channel": batch.channel,
                    "raw_sha256": batch.raw_sha256,
                    "item_count": len(batch.items),
                    "items": [asdict(item) for item in batch.items],
                }
            )
        except (EqnFetchError, ValueError, TypeError) as exc:
            fetch_status = "error"
            fetch_error = str(exc)
            batch = None
    else:
        raw_bytes = _sample_eqn_payload(now_ms)
        batch = parse_news_payload(
            raw_bytes,
            channel=eqn_channel,
            request_url="https://eqn.news/api/v1/news",
            received_ts_ms=now_ms,
        )

    registry = VerifiedSymbolRegistry(
        entries=(
            VerifiedSymbolEntry(
                chain_id=BASE_CHAIN_ID,
                symbol="ETH",
                token_address=_addr("11"),
                code_sha256=sha256_hex(b"verified-weth-base"),
            ),
            VerifiedSymbolEntry(
                chain_id=BASE_CHAIN_ID,
                symbol="BAD",
                token_address=_addr("ba"),
                code_sha256=sha256_hex(b"verified-bad-token"),
            ),
        )
    )

    eqn_summary: dict[str, Any]
    if batch is not None:
        signals = tuple(classify_catalyst(item) for item in batch.items)
        provider = EqnDiscoveryProvider(
            registry=registry,
            items=batch.items,
            max_age_ms=86_400_000,
            clock_ms=lambda: now_ms,
        )
        nominated = provider.nominate(BASE_CHAIN_ID)
        counts = dict(sorted(Counter(sig.kind.value for sig in signals).items()))
        top_items = [
            {
                "id": sig.item_id,
                "kind": sig.kind.value,
                "direction": sig.direction.value,
                "confidence_bps": sig.confidence_bps,
                "symbols": list(sig.symbols),
                "channels": list(sig.channels),
                "risk_freeze": sig.risk_freeze,
                "actionable": (not sig.risk_freeze and sig.confidence_bps >= 6_000),
                "reason": sig.reason,
            }
            for sig in sorted(signals, key=lambda s: (-s.confidence_bps, s.item_id))[:20]
        ]
        eqn_summary = {
            "status": fetch_status,
            "error": fetch_error,
            "catalog_channels": len(EQN_CHANNEL_KEYS),
            "channel": eqn_channel,
            "raw_sha256": batch.raw_sha256,
            "item_count": len(batch.items),
            "counts_by_kind": counts,
            "risk_freeze_count": sum(1 for sig in signals if sig.risk_freeze),
            "nominated_verified_addresses": nominated,
            "frozen_symbols": list(provider.frozen_symbols),
            "unmapped_symbols": list(provider.unmapped_symbols),
            "top_items": top_items,
        }
    else:
        eqn_summary = {
            "status": fetch_status,
            "error": fetch_error,
            "catalog_channels": len(EQN_CHANNEL_KEYS),
            "channel": eqn_channel,
            "raw_sha256": None,
            "item_count": 0,
            "counts_by_kind": {},
            "risk_freeze_count": 0,
            "nominated_verified_addresses": [],
            "frozen_symbols": [],
            "unmapped_symbols": [],
            "top_items": [],
        }

    # Base Denim LaunchpadSafetyGate triad: active decay (DEFER), safe entry (APPROVED), soft rug
    block_s = (now_ms // 1000) - 2
    genesis_ms = (block_s - 2) * 1000
    defer_evidence = LaunchpadSafetyEvidence(
        chain_id=BASE_CHAIN_ID,
        token=_addr("d1"),
        pool=_addr("d2"),
        archetype=LaunchpadArchetype.DOPPLER_MULTICURVE,
        block_number=57_800_010,
        block_hash=_hash32(b"denim-block-defer"),
        block_timestamp_s=block_s,
        block_timestamp_ms=block_s * 1000 + 400,
        observed_at_ms=block_s * 1000 + 600,
        source_count=2,
        buy_tax_bps=6_000,
        sell_tax_bps=120,
        sell_enabled=True,
        unlock_timestamp_ms=genesis_ms,
        genesis_timestamp_ms=genesis_ms,
        decay_start_fee_bps=8_000,
        decay_end_fee_bps=120,
        decay_duration_ms=10_000,
        simulated_buy_in=1_000_000,
        simulated_buy_out=395_000,
        simulated_sell_out=390_000,
        exit_liquidity_usd_micros=60_000_000_000,
        creator_same_block_buy_bps=150,
        bundled_cluster_bps=400,
        creator_prior_rug_count=0,
        raw_sha256=sha256_hex(b"doppler-defer"),
    )
    approved_evidence = LaunchpadSafetyEvidence(
        chain_id=BASE_CHAIN_ID,
        token=_addr("d1"),
        pool=_addr("d2"),
        archetype=LaunchpadArchetype.DOPPLER_MULTICURVE,
        block_number=57_800_060,
        block_hash=_hash32(b"denim-block-approved"),
        block_timestamp_s=block_s + 12,
        block_timestamp_ms=(block_s + 12) * 1000 + 200,
        observed_at_ms=(block_s + 12) * 1000 + 350,
        source_count=2,
        buy_tax_bps=120,
        sell_tax_bps=120,
        sell_enabled=True,
        unlock_timestamp_ms=genesis_ms,
        genesis_timestamp_ms=genesis_ms,
        decay_start_fee_bps=8_000,
        decay_end_fee_bps=120,
        decay_duration_ms=10_000,
        simulated_buy_in=1_000_000,
        simulated_buy_out=988_000,
        simulated_sell_out=972_000,
        exit_liquidity_usd_micros=60_000_000_000,
        creator_same_block_buy_bps=150,
        bundled_cluster_bps=400,
        creator_prior_rug_count=0,
        raw_sha256=sha256_hex(b"doppler-approved"),
    )
    rug_evidence = LaunchpadSafetyEvidence(
        chain_id=BASE_CHAIN_ID,
        token=_addr("d3"),
        pool=_addr("d4"),
        archetype=LaunchpadArchetype.CLANKER_V4,
        block_number=57_800_061,
        block_hash=_hash32(b"denim-block-rug"),
        block_timestamp_s=block_s + 12,
        block_timestamp_ms=(block_s + 12) * 1000 + 400,
        observed_at_ms=(block_s + 12) * 1000 + 500,
        source_count=2,
        buy_tax_bps=100,
        sell_tax_bps=100,
        sell_enabled=True,
        unlock_timestamp_ms=genesis_ms,
        genesis_timestamp_ms=genesis_ms,
        decay_start_fee_bps=8_000,
        decay_end_fee_bps=100,
        decay_duration_ms=10_000,
        simulated_buy_in=1_000_000,
        simulated_buy_out=985_000,
        simulated_sell_out=970_000,
        exit_liquidity_usd_micros=60_000_000_000,
        creator_same_block_buy_bps=1_200,
        bundled_cluster_bps=4_500,
        creator_prior_rug_count=1,
        raw_sha256=sha256_hex(b"clanker-soft-rug"),
    )
    policy = LaunchpadSafetyPolicy()
    d_defer = evaluate_launchpad_safety(defer_evidence, policy)
    d_ok = evaluate_launchpad_safety(approved_evidence, policy)
    d_rug = evaluate_launchpad_safety(rug_evidence, policy)

    evidence_by_token_and_block = {
        (defer_evidence.token, block_s): defer_evidence,
        (approved_evidence.token, block_s + 12): approved_evidence,
        (rug_evidence.token, block_s + 13): rug_evidence,
    }
    spot_evaluator = make_launchpad_safety_evaluator(
        policy,
        lambda market, ts: evidence_by_token_and_block.get((market.token, ts)),
        fail_closed_on_missing=True,
    )
    drill_defer = spot_evaluator(
        Market(
            token=defer_evidence.token,
            symbol="DOPL",
            observed_at=block_s,
            liquidity_usd_micros=60_000_000_000,
            market_cap_usd_micros=500_000_000_000,
            holders=300,
            top10_bps=2_200,
            unique_traders=90,
            buys=60,
            sells=30,
            first_trade_at=genesis_ms // 1000,
        ),
        block_s,
    )
    drill_ok = spot_evaluator(
        Market(
            token=approved_evidence.token,
            symbol="DOPL",
            observed_at=block_s + 12,
            liquidity_usd_micros=60_000_000_000,
            market_cap_usd_micros=500_000_000_000,
            holders=300,
            top10_bps=2_200,
            unique_traders=90,
            buys=60,
            sells=30,
            first_trade_at=genesis_ms // 1000,
        ),
        block_s + 12,
    )
    drill_rug = spot_evaluator(
        Market(
            token=rug_evidence.token,
            symbol="RUG",
            observed_at=block_s + 13,
            liquidity_usd_micros=60_000_000_000,
            market_cap_usd_micros=500_000_000_000,
            holders=300,
            top10_bps=5_500,
            unique_traders=90,
            buys=60,
            sells=30,
            first_trade_at=genesis_ms // 1000,
        ),
        block_s + 13,
    )

    return (
        {
            "eqn_news": eqn_summary,
            "launchpad_safety_gate": {
                "defer_case": {
                    "status": d_defer.status.value,
                    "earliest_safe_entry_ms": d_defer.earliest_safe_entry_ms,
                    "reasons": list(d_defer.reasons),
                },
                "approved_case": {
                    "status": d_ok.status.value,
                    "effective_buy_tax_bps": d_ok.effective_buy_tax_bps,
                    "round_trip_loss_bps": d_ok.round_trip_loss_bps,
                },
                "soft_rug_case": {
                    "status": d_rug.status.value,
                    "reasons": list(d_rug.reasons),
                },
                "spot_agent_gate_drill": {
                    "defer_status": drill_defer.status.value if drill_defer else None,
                    "approved_status": drill_ok.status.value if drill_ok else None,
                    "rug_status": drill_rug.status.value if drill_rug else None,
                    "parity_ok": (
                        drill_defer is not None
                        and drill_defer.status is DecisionStatus.DEFER_UNTIL_DECAY
                        and drill_ok is not None
                        and drill_ok.status is DecisionStatus.APPROVED
                        and drill_rug is not None
                        and drill_rug.status is DecisionStatus.REJECTED
                    ),
                },
                "all_expected_statuses_ok": (
                    d_defer.status is DecisionStatus.DEFER_UNTIL_DECAY
                    and d_ok.status is DecisionStatus.APPROVED
                    and d_rug.status is DecisionStatus.REJECTED
                ),
            },
        },
        raw_bytes,
    )


def _run_uniswapx_intent_engine(
    *,
    mode: str,
    now_ms: int,
    uniswapx_client: UniswapXOrderbookClient | None = None,
) -> dict[str, Any]:
    reactor_addr = _addr("31")
    validate_dutch_v3_reactor(reactor_addr, chain_id=BASE_CHAIN_ID)
    deprecated_rejected = False
    try:
        validate_dutch_v3_reactor(DEPRECATED_PRIORITY_REACTOR_BASE, chain_id=BASE_CHAIN_ID)
    except ValueError:
        deprecated_rejected = True

    order = DutchV3Order(
        order_hash=_hash32(b"radar-uniswapx-v3-order"),
        chain_id=BASE_CHAIN_ID,
        reactor_address=reactor_addr,
        swapper=_addr("41"),
        nonce=11,
        decay_start_block=57_800_000,
        decay_end_block=57_800_030,
        deadline_block=57_800_045,
        exclusivity_end_block=57_800_010,
        exclusive_filler=_addr("51"),
        exclusivity_override_bps=50,
        input_token=_addr("11"),
        input_start_amount=10**18,
        input_end_amount=10**18,
        outputs=(
            DutchV3Output(
                token=_addr("22"),
                start_amount=2_540_000_000,
                end_amount=2_470_000_000,
                recipient=_addr("41"),
                curve=DutchV3Curve(
                    relative_blocks=(10, 30),
                    relative_amounts=(40_000_000, 70_000_000),
                ),
            ),
        ),
    )

    decision = evaluate_dutch_v3_fill(
        order=order,
        fill_block=57_800_022,
        filler_address=_addr("61"),
        input_token_decimals=18,
        input_hedge_bid_usd_micros=2_505_000_000,
        output_token_decimals=(6,),
        output_hedge_ask_usd_micros=(1_000_000,),
        hedge_fee_bps=2,
        hedge_slippage_bps=3,
        reactor_callback_gas_usd_micros=15_000,
        quote_latency_ms=180,
        amm_baseline_fee_bps=5,
        sla_budget_ms=500,
        min_net_edge_bps=5,
    )
    if mode == "public-shadow":
        try:
            active_client = (
                uniswapx_client
                if uniswapx_client is not None
                else UniswapXOrderbookClient(max_requests=1, timeout_s=8.0)
            )
            poll = active_client.poll_open_orders(limit=20, polled_at_ms=now_ms)
            live_poll = {
                "status": "ok",
                "order_count": len(poll.orders),
                "raw_sha256": poll.raw_sha256,
                "request_url": poll.request_url,
                "error": None,
            }
        except (UniswapXClientError, OSError, ValueError) as exc:
            live_poll = {
                "status": "error",
                "order_count": 0,
                "raw_sha256": None,
                "request_url": None,
                "error": str(exc),
            }
    else:
        live_poll = {
            "status": "synthetic_skip",
            "order_count": 0,
            "raw_sha256": None,
            "request_url": None,
            "error": None,
        }

    return {
        "deprecated_priority_reactor_rejected": deprecated_rejected,
        "order_hash": decision.order_hash,
        "fill_block": decision.fill_block,
        "approved": decision.approved,
        "worst_case_net_usd_micros": decision.worst_case_net_usd_micros,
        "net_edge_bps": decision.net_edge_bps,
        "saved_amm_fee_bps": decision.saved_amm_fee_bps,
        "saved_amm_fee_usd_micros": decision.saved_amm_fee_usd_micros,
        "quote_latency_ms": decision.quote_latency_ms,
        "sla_budget_ms": decision.sla_budget_ms,
        "live_orderbook_poll": live_poll,
        "execution_eligible": decision.execution_eligible,
    }


def _run_cross_venue_and_aleph_engine(
    *,
    mode: str,
    out_dir: Path,
    now_ms: int,
    ssh_host: str,
    bridge: FastpathBridge | None = None,
) -> dict[str, Any]:
    active_bridge = bridge if bridge is not None else FastpathBridge()
    shm_path = out_dir / "aleph_shm_v12_probe.bin"
    now_ns = now_ms * 1_000_000
    slot_ts_ns = now_ns - 15_000_000  # 15 ms fresh

    write_synthetic_aleph_shm_v12(
        shm_path,
        num_symbols=16,
        slots=(
            SyntheticBboSlot(
                symbol_id=0,
                exchange_id=1,
                timestamp_ns=slot_ts_ns,
                bid_price=2_504.50,
                bid_size=12.0,
                ask_price=2_505.00,
                ask_size=10.0,
            ),
            SyntheticBboSlot(
                symbol_id=0,
                exchange_id=6,
                timestamp_ns=slot_ts_ns,
                bid_price=2_505.25,
                bid_size=25.0,
                ask_price=2_505.50,
                ask_size=20.0,
            ),
        ),
    )

    py_reader = AlephShmReader(shm_path, num_symbols=16)
    try:
        py_binance = py_reader.read_slot(0, 6, now_ns=now_ns, max_age_ns=1_000_000_000)
        py_hl = py_reader.read_slot(0, 1, now_ns=now_ns, max_age_ns=1_000_000_000)
    finally:
        py_reader.close()

    rs_binance = active_bridge.read_aleph_bbo(shm_path, num_symbols=16, symbol_id=0, exchange_id=6)
    rs_hl = active_bridge.read_aleph_bbo(shm_path, num_symbols=16, symbol_id=0, exchange_id=1)

    lead_lag = evaluate_cex_dex_lead_lag(
        instrument="ETH-USDC",
        direction=LeadLagDirection.DEX_BUY_CEX_SELL,
        qty_base=2 * 10**18,
        base_decimals=18,
        dex_quote_usd_micros=2_498_000_000,
        dex_executable_depth_base=10 * 10**18,
        dex_quote_age_ms=80,
        cex_bbo=py_binance,
        dex_pool_fee_bps=5,
        cex_taker_fee_bps=3,
        hedge_slippage_bps=2,
        base_l2_gas_usd_micros=10_000,
        base_l1_gas_usd_micros=8_000,
        latency_drift_bps=2,
        min_net_edge_bps=5,
    )

    basis = evaluate_funding_basis(
        instrument="XYZ-NVDA-PERP",
        proceeds_bid_s_usd_micros=10_050_000_000,
        cost_ask_b_usd_micros=10_000_000_000,
        expected_funding_usd_micros=8_000_000,
        fees_usd_micros=6_000_000,
        borrow_usd_micros=2_000_000,
        gas_usd_micros=500_000,
        hedge_slippage_usd_micros=2_000_000,
        gap_reserve_usd_micros=3_000_000,
        tail_charge_usd_micros=2_000_000,
        session_status=SessionStatus.REGULAR,
        liquidation_distance_bps=3_500,
        min_liquidation_distance_bps=1_500,
        min_net_edge_bps=10,
    )

    # HedgeGroup saga: duplicate fill dedup + stale-position phantom-delta HALT drill
    policy = HedgePolicy(
        max_child_order_base=5 * 10**18,
        min_hedge_notional_usd_micros=100_000_000,
        max_accumulate_wait_ms=1_000,
        max_unhedged_notional_ms=30_000 * 5_000_000_000,
        base_decimals=18,
    )
    group = HedgeGroup(
        group_id="radar-saga-1",
        instrument="ETH-USDC",
        primary_venue="base_slipstream",
        hedge_venue="hyperliquid",
        target_qty_base=2 * 10**18,
    )
    group, _ = apply_hedge_event(group, ReserveCapital(now_ms, "res-1", 6_000_000_000), policy)
    group, _ = apply_hedge_event(group, StartQuoting(now_ms + 1, "ord-p1"), policy)
    group, d_ack = apply_hedge_event(group, PrimaryAck(now_ms + 2, "ord-p1", 2 * 10**18), policy)
    fill_evt = FillConfirmed(
        now_ms + 10,
        FillRecord(
            "base_slipstream",
            "ord-p1",
            "fill-1",
            FillLeg.PRIMARY,
            10**18,
            2_500_000_000,
            now_ms + 10,
        ),
    )
    group, d_fill1 = apply_hedge_event(group, fill_evt, policy)
    group, d_dup = apply_hedge_event(group, fill_evt, policy)
    group, d_halt = apply_hedge_event(
        group,
        AuthoritativePositionMismatch(
            event_ms=now_ms + 20,
            authoritative_primary_base=3 * 10**18,
            authoritative_hedge_base=0,
            reconciliation_version=1,
        ),
        policy,
    )

    if mode == "public-shadow":
        lakehouse = probe_remote_aleph_lakehouse(ssh_host=ssh_host, timeout_s=5)
        lakehouse_dict = {
            "probed": True,
            "ssh_host": lakehouse.ssh_host,
            "reachable": lakehouse.reachable,
            "subdirectories": lakehouse.subdirectories,
            "error": lakehouse.error,
        }
    else:
        lakehouse_dict = {
            "probed": False,
            "ssh_host": ssh_host,
            "reachable": None,
            "subdirectories": {},
            "error": None,
        }

    shm_sha256 = sha256_hex(shm_path.read_bytes())

    return {
        "aleph_shm_v12": {
            "file_name": shm_path.name,
            "file_sha256": shm_sha256,
            "python_binance_bid_micros": py_binance.bid_usd_micros if py_binance else None,
            "rust_binance_bid_price": rs_binance["bid_price"],
            "python_hl_bid_micros": py_hl.bid_usd_micros if py_hl else None,
            "rust_hl_bid_price": rs_hl["bid_price"],
            "cross_language_match": (
                py_binance is not None
                and py_hl is not None
                and py_binance.bid_usd_micros == round(float(rs_binance["bid_price"]) * 1_000_000)
                and py_hl.bid_usd_micros == round(float(rs_hl["bid_price"]) * 1_000_000)
            ),
        },
        "remote_lakehouse_probe": lakehouse_dict,
        "cex_dex_lead_lag": {
            "approved": lead_lag.approved,
            "gross_spread_usd_micros": lead_lag.gross_spread_usd_micros,
            "worst_case_net_usd_micros": lead_lag.worst_case_net_usd_micros,
            "edge_bps": lead_lag.edge_bps,
        },
        "funding_basis": {
            "approved": basis.approved,
            "net_edge_usd_micros": basis.net_edge_usd_micros,
            "edge_bps": basis.edge_bps,
        },
        "hedge_group_saga": {
            "ack_generated_hedge": len(d_ack) > 0,
            "first_fill_generated_hedge": len(d_fill1) == 1,
            "duplicate_fill_was_noop": len(d_dup) == 0,
            "phantom_delta_state": group.state.value,
            "halt_directives": len(d_halt),
            "halted_cleanly": group.state is HedgeGroupState.HALTED,
        },
    }


def _run_evm_sync_and_liquidation_engine(
    *,
    now_ms: int,
    bridge: FastpathBridge | None = None,
) -> dict[str, Any]:
    active_bridge = bridge if bridge is not None else FastpathBridge()
    weth = _addr("11")
    usdc = _addr("22")
    pool_v2_id = _addr("f1")
    pool_v3_id = _addr("f2")

    head0 = 57_800_000
    hash0 = _hash32(b"radar-evm-sync-b0")
    hash1 = _hash32(b"radar-evm-sync-b1")
    hash2_fork = _hash32(b"radar-evm-sync-b2-fork")
    tick_init = -196_000
    sqrt_init = active_bridge.sqrt_price_at_tick(tick_init)

    sync = IncrementalPoolStateSynchronizer(
        initial_pools=(
            PoolNode(
                chain_id=BASE_CHAIN_ID,
                pool_id=pool_v2_id,
                kind=PoolKind.V2,
                token0=weth,
                token1=usdc,
                decimals0=18,
                decimals1=6,
                fee_pips=3000,
                reserve0=100 * 10**18,
                reserve1=320_000 * 10**6,
                block_number=head0,
                timestamp_ms=now_ms,
            ),
            PoolNode(
                chain_id=BASE_CHAIN_ID,
                pool_id=pool_v3_id,
                kind=PoolKind.V3,
                token0=weth,
                token1=usdc,
                decimals0=18,
                decimals1=6,
                fee_pips=500,
                sqrt_price_x96=sqrt_init,
                tick=tick_init,
                liquidity=10_000_000_000_000_000,
                ticks=(
                    TickLiquidity(tick=-197_000, liquidity_net=10_000_000_000_000_000),
                    TickLiquidity(tick=-195_000, liquidity_net=-10_000_000_000_000_000),
                ),
                block_number=head0,
                timestamp_ms=now_ms,
            ),
        ),
        head_block_number=head0,
        head_block_hash=hash0,
    )

    tick_post = -195_950
    sqrt_post = active_bridge.sqrt_price_at_tick(tick_post)
    events_b1 = (
        EvmPoolLogEvent(
            chain_id=BASE_CHAIN_ID,
            block_number=head0 + 1,
            block_hash=hash1,
            parent_hash=hash0,
            tx_index=0,
            log_index=0,
            pool_id=pool_v2_id,
            topic0=V2_SYNC_TOPIC,
            topics=(V2_SYNC_TOPIC,),
            data_hex="0x" + _u256_word(120 * 10**18) + _u256_word(408_000 * 10**6),
        ),
        EvmPoolLogEvent(
            chain_id=BASE_CHAIN_ID,
            block_number=head0 + 1,
            block_hash=hash1,
            parent_hash=hash0,
            tx_index=1,
            log_index=0,
            pool_id=pool_v3_id,
            topic0=V3_SWAP_TOPIC,
            topics=(V3_SWAP_TOPIC, _topic_addr("aa"), _topic_addr("bb")),
            data_hex=(
                "0x"
                + _i256_word(-(10**18))
                + _i256_word(3_400 * 10**6)
                + _u256_word(sqrt_post)
                + _u256_word(10_000_000_000_000_000)
                + _i256_word(tick_post)
            ),
        ),
    )
    applied_b1 = sync.apply_block_logs(head0 + 1, hash1, hash0, events_b1)
    sync.apply_block_logs(head0 + 2, hash2_fork, hash1, ())

    reorg_detected = False
    try:
        sync.apply_block_logs(head0 + 3, _hash32(b"radar-evm-sync-b3-conflict"), hash1, ())
    except ReorgDetectedError:
        reorg_detected = True
    sync.rollback_to_block(head0 + 1, hash1)

    synced_graph = sync.to_fastpath_graph(bridge=active_bridge)
    oracle_weth_in_usdc_wad = 3_150 * 10**6  # 1e18 WETH = 3,150e6 USDC
    positions = (
        BorrowerPositionSnapshot(
            protocol="morpho_blue",
            market_id=_hash32(b"morpho-weth-usdc-base"),
            borrower=_addr("71"),
            debt_token=usdc,
            collateral_token=weth,
            debt_amount_raw=20_000 * 10**6,
            collateral_amount_raw=8 * 10**18,
            health_factor_wad=92 * 10**16,
            close_factor_bps=5_000,
            liquidation_bonus_bps=500,
            oracle_price_collateral_in_debt_wad=oracle_weth_in_usdc_wad,
            block_number=head0 + 1,
            block_hash=hash1,
        ),
        BorrowerPositionSnapshot(
            protocol="aave_v3",
            market_id=_addr("82"),
            borrower=_addr("72"),
            debt_token=usdc,
            collateral_token=weth,
            debt_amount_raw=5_000 * 10**6,
            collateral_amount_raw=5 * 10**18,
            health_factor_wad=115 * 10**16,  # healthy -> skipped
            close_factor_bps=5_000,
            liquidation_bonus_bps=500,
            oracle_price_collateral_in_debt_wad=oracle_weth_in_usdc_wad,
            block_number=head0 + 1,
            block_hash=hash1,
        ),
    )
    liq_candidates = FlashLiquidationScanner.scan(
        positions,
        synced_graph,
        FlashLiquidationConfig(
            flash_fee_bps=0,
            gas_cost_in_debt_raw=100_000,
            min_net_profit_debt_raw=1_000_000,
            max_repay_debt_raw=15_000 * 10**6,
        ),
    )
    top_liq = liq_candidates[0] if liq_candidates else None
    return {
        "head_block_number": sync.head_block_number,
        "head_block_hash": sync.head_block_hash,
        "sync_events_applied": applied_b1,
        "reorg_detected": reorg_detected,
        "rollback_restored_head": sync.head_block_number == head0 + 1
        and sync.head_block_hash == hash1,
        "positions_evaluated": len(positions),
        "liquidation_candidates_found": len(liq_candidates),
        "top_liquidation": (
            {
                "protocol": top_liq.protocol,
                "borrower": top_liq.borrower,
                "repay_debt_raw": top_liq.repay_debt_raw,
                "seized_collateral_raw": top_liq.seized_collateral_raw,
                "swap_pool_id": top_liq.swap_pool_id,
                "swap_out_debt_raw": top_liq.swap_out_debt_raw,
                "net_profit_debt_raw": top_liq.net_profit_debt_raw,
                "execution_eligible": top_liq.execution_eligible,
            }
            if top_liq is not None
            else None
        ),
        "execution_eligible": False,
    }


def _synthetic_base_time_transport(now_ms: int) -> Callable[[str, bytes, float], bytes]:
    sec = now_ms // 1000
    millis_part = 400
    ts_ms = sec * 1000 + millis_part
    block_num = 57_800_000
    block_hash = _hash32(b"radar-basetime-synthetic-block")

    def _transport(_url: str, body: bytes, _timeout: float) -> bytes:
        decoded = json.loads(body.decode("utf-8"))
        if isinstance(decoded, dict):
            return json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": decoded["id"],
                    "result": {
                        "number": hex(block_num),
                        "hash": block_hash,
                        "timestamp": hex(sec),
                        "timestampMs": hex(ts_ms),
                    },
                }
            ).encode("utf-8")
        return json.dumps(
            [
                {"jsonrpc": "2.0", "id": 2, "result": "0x" + _u256_word(ts_ms)},
                {"jsonrpc": "2.0", "id": 3, "result": "0x" + _u256_word(millis_part)},
            ]
        ).encode("utf-8")

    return _transport


def _run_base_time_predeploy_engine(
    *,
    mode: str,
    now_ms: int,
    base_rpc_url: str,
    transport: Callable[[str, bytes, float], bytes] | None = None,
) -> dict[str, Any]:
    active_transport = (
        transport
        if transport is not None
        else (_synthetic_base_time_transport(now_ms) if mode == "synthetic" else None)
    )
    try:
        receipt = verify_base_time_predeploy(
            base_rpc_url,
            block_tag="latest",
            timeout_s=8.0,
            max_requests=4,
            transport=active_transport,
        )
        return {
            "status": "synthetic_verified" if mode == "synthetic" else "ok",
            "predeploy_address": BASE_TIME,
            "chain_id": receipt.chain_id,
            "rpc_origin": receipt.rpc_origin,
            "block_number": receipt.block_number,
            "block_hash": receipt.block_hash,
            "header_timestamp": receipt.header_timestamp,
            "header_timestamp_ms": receipt.header_timestamp_ms,
            "predeploy_timestamp_ms": receipt.predeploy_timestamp_ms,
            "predeploy_millis_part": receipt.predeploy_millis_part,
            "header_matches_predeploy": (
                receipt.header_timestamp_ms == receipt.predeploy_timestamp_ms
                if receipt.header_timestamp_ms is not None
                else None
            ),
            "requests_used": receipt.requests_used,
            "max_requests": receipt.max_requests,
            "header_request_sha256": receipt.header_request_sha256,
            "header_response_sha256": receipt.header_response_sha256,
            "batch_request_sha256": receipt.batch_request_sha256,
            "batch_response_sha256": receipt.batch_response_sha256,
            "error": None,
            "execution_eligible": False,
        }
    except (RpcError, OSError, ValueError) as exc:
        return {
            "status": "error",
            "predeploy_address": BASE_TIME,
            "chain_id": BASE_CHAIN_ID,
            "rpc_origin": base_rpc_url,
            "block_number": None,
            "block_hash": None,
            "header_timestamp": None,
            "header_timestamp_ms": None,
            "predeploy_timestamp_ms": None,
            "predeploy_millis_part": None,
            "header_matches_predeploy": None,
            "requests_used": 0,
            "max_requests": 4,
            "header_request_sha256": None,
            "header_response_sha256": None,
            "batch_request_sha256": None,
            "batch_response_sha256": None,
            "error": str(exc),
            "execution_eligible": False,
        }


def _run_stage7_portfolio_allocator_engine() -> dict[str, Any]:
    allocator = PortfolioAllocator(
        PortfolioAllocatorConfig(
            min_lcb_edge_bps=5,
            max_tail_loss_99_bps=1_500,
            max_single_strategy_share_bps=5_000,
        )
    )
    reserves = PortfolioReserves(
        lp_unwind_gas_usd_micros=25_000_000,
        perp_margin_buffer_usd_micros=50_000_000,
        incident_cash_usd_micros=50_000_000,
        ops_reserve_usd_micros=25_000_000,
    )
    domain_caps = (
        ExposureDomainCap("chain", "base", 300_000_000),
        ExposureDomainCap("sequencer", "base", 300_000_000),
        ExposureDomainCap("stablecoin", "usdc", 320_000_000),
        ExposureDomainCap("venue", "uniswapx", 175_000_000),
    )
    tracks = (
        StrategyTrackCandidate(
            strategy_id="base_dutch_v3_filler_shadow",
            stage=3,
            current_allocation_usd_micros=100_000_000,
            capacity_usd_micros=200_000_000,
            max_step_up_usd_micros=75_000_000,
            lcb_net_edge_bps=24,
            expected_drawdown_bps=120,
            tail_loss_99_bps=350,
            evidence_age_seconds=120,
            max_evidence_age_seconds=900,
            exposures=(("chain", "base"), ("sequencer", "base"), ("venue", "uniswapx")),
        ),
        StrategyTrackCandidate(
            strategy_id="base_v4_atomic_liq_shadow",
            stage=2,
            current_allocation_usd_micros=50_000_000,
            capacity_usd_micros=180_000_000,
            max_step_up_usd_micros=75_000_000,
            lcb_net_edge_bps=18,
            expected_drawdown_bps=150,
            tail_loss_99_bps=400,
            evidence_age_seconds=60,
            max_evidence_age_seconds=900,
            exposures=(("chain", "base"), ("sequencer", "base"), ("stablecoin", "usdc")),
        ),
        StrategyTrackCandidate(
            strategy_id="aleph_cross_venue_basis_shadow",
            stage=4,
            current_allocation_usd_micros=50_000_000,
            capacity_usd_micros=150_000_000,
            max_step_up_usd_micros=60_000_000,
            lcb_net_edge_bps=14,
            expected_drawdown_bps=180,
            tail_loss_99_bps=500,
            evidence_age_seconds=45,
            max_evidence_age_seconds=900,
            exposures=(("stablecoin", "usdc"), ("venue", "hyperliquid")),
        ),
        StrategyTrackCandidate(
            strategy_id="base_launchpad_unvetted_legacy",
            stage=6,
            current_allocation_usd_micros=25_000_000,
            capacity_usd_micros=100_000_000,
            max_step_up_usd_micros=10_000_000,
            lcb_net_edge_bps=-15,
            expected_drawdown_bps=600,
            tail_loss_99_bps=2_500,
            evidence_age_seconds=100,
            max_evidence_age_seconds=900,
            exposures=(("chain", "base"),),
        ),
    )
    report = allocator.allocate(
        total_nav_usd_micros=500_000_000,
        reserves=reserves,
        tracks=tracks,
        domain_caps=domain_caps,
    )
    return {
        "total_nav_usd_micros": report.total_nav_usd_micros,
        "segregated_reserves_usd_micros": report.segregated_reserves_usd_micros,
        "deployable_budget_usd_micros": report.deployable_budget_usd_micros,
        "allocated_total_usd_micros": report.allocated_total_usd_micros,
        "unallocated_cash_usd_micros": report.unallocated_cash_usd_micros,
        "reserve_deficit_usd_micros": report.reserve_deficit_usd_micros,
        "domain_utilization_usd_micros": report.domain_utilization_usd_micros,
        "report_sha256": report.report_sha256,
        "decisions": [
            {
                **asdict(d),
                "reasons": list(d.reasons),
                "binding_constraints": list(d.binding_constraints),
            }
            for d in report.decisions
        ],
        "execution_eligible": report.execution_eligible,
    }


def _strict_reth_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key in rETH research JSON")
    for key in ("execution_eligible", "release_permitted"):
        if key in obj and obj[key] is not False:
            raise ValueError(f"rETH research {key} must be false")
    return obj


def _reject_reth_float(token: str) -> Any:
    raise ValueError(f"floating-point literal forbidden in rETH research JSON: {token!r}")


def _read_verified_reth_artifact_with_file_sha256(
    path: Path, *, hash_key: str, label: str
) -> tuple[dict[str, Any], str]:
    """Read a non-symlink bounded rETH JSON artifact, returning ``(doc, raw_file_sha256)``."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > _RETH_ARTIFACT_JSON_LIMIT:
            raise ValueError(f"{label} must be a bounded regular JSON file")
        raw = handle.read(_RETH_ARTIFACT_JSON_LIMIT + 1)
    if len(raw) > _RETH_ARTIFACT_JSON_LIMIT:
        raise ValueError(f"{label} exceeds bounded size limit")
    file_sha256 = sha256_hex(raw)
    parsed = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_strict_reth_object,
        parse_constant=_reject_reth_float,
        parse_float=_reject_reth_float,
    )
    if not isinstance(parsed, dict):
        raise ValueError(f"{label} must be a JSON object")
    if parsed.get("execution_eligible") is not False:
        raise ValueError(f"{label} execution_eligible must be false")
    if parsed.get("release_permitted") is not False:
        raise ValueError(f"{label} release_permitted must be false")
    if "promotion_evaluated" in parsed and parsed["promotion_evaluated"] is not False:
        raise ValueError(f"{label} promotion_evaluated must be false")
    declared_hash = parsed.get(hash_key)
    if not isinstance(declared_hash, str) or _SHA256_RE.fullmatch(declared_hash) is None:
        raise ValueError(f"{label} missing valid {hash_key}")
    body = {k: v for k, v in parsed.items() if k != hash_key}
    expected_hash = sha256_hex(canonical_json(body))
    if declared_hash != expected_hash:
        raise ValueError(f"{label} {hash_key} mismatch")
    return parsed, file_sha256


def _read_verified_reth_artifact(path: Path, *, hash_key: str, label: str) -> dict[str, Any]:
    """Read a non-symlink bounded rETH JSON artifact and verify non-authority + self-hash."""
    parsed, _ = _read_verified_reth_artifact_with_file_sha256(path, hash_key=hash_key, label=label)
    return parsed


def _reth_opt_nonneg_int(section: dict[str, Any], key: str, label: str) -> int | None:
    if key not in section or section[key] is None:
        return None
    val = section[key]
    if type(val) is not int or val < 0:
        raise ValueError(f"{label}.{key} must be a non-negative strict integer")
    return val


def _reth_opt_nonneg_uint_or_str(section: dict[str, Any], key: str, label: str) -> int | None:
    if key not in section or section[key] is None:
        return None
    val = section[key]
    if type(val) is int:
        if val < 0:
            raise ValueError(f"{label}.{key} must be non-negative")
        return val
    if isinstance(val, str) and _CANONICAL_UINT_STR_RE.fullmatch(val) is not None:
        return int(val)
    raise ValueError(f"{label}.{key} must be a non-negative integer or canonical decimal string")


def _reth_opt_bool(section: dict[str, Any], key: str, label: str) -> bool | None:
    if key not in section or section[key] is None:
        return None
    val = section[key]
    if type(val) is not bool:
        raise ValueError(f"{label}.{key} must be a boolean")
    return val


def _reth_req_nonneg_int(section: dict[str, Any], key: str, label: str) -> int:
    val = section.get(key)
    if type(val) is not int or val < 0:
        raise ValueError(f"{label}.{key} must be a non-negative strict integer")
    return val


def _require_nested_non_authority(
    obj: Any,
    label: str,
    *,
    require_direct_gate_false: bool = False,
) -> None:
    if isinstance(obj, dict):
        for flag in ("execution_eligible", "release_permitted", "promotion_evaluated"):
            if flag in obj and obj[flag] is not False:
                raise ValueError(f"{label} nested {flag} must be false")
        if (
            require_direct_gate_false
            and "counts_toward_direct_5bps_gate" in obj
            and obj["counts_toward_direct_5bps_gate"] is not False
        ):
            raise ValueError(f"{label} nested counts_toward_direct_5bps_gate must be false")
        for child in obj.values():
            _require_nested_non_authority(
                child,
                label,
                require_direct_gate_false=require_direct_gate_false,
            )
    elif isinstance(obj, list):
        for child in obj:
            _require_nested_non_authority(
                child,
                label,
                require_direct_gate_false=require_direct_gate_false,
            )


def _parse_opt_ratio_dict(raw: Any, label: str) -> dict[str, str] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {"numerator", "denominator"}:
        raise ValueError(f"{label} must be a rational {{numerator, denominator}} object or null")
    num = raw["numerator"]
    den = raw["denominator"]
    if (
        not isinstance(num, str)
        or _CANONICAL_UINT_STR_RE.fullmatch(num) is None
        or not isinstance(den, str)
        or _CANONICAL_POS_UINT_STR_RE.fullmatch(den) is None
    ):
        raise ValueError(f"{label} carries invalid rational numerator/denominator")
    return {"numerator": num, "denominator": den}


def _empty_reth_campaign_summary() -> dict[str, Any]:
    return {
        "available": False,
        "dashboard_sha256": None,
        "from_block": None,
        "to_block": None,
        "block_span": None,
        "input_slices": None,
        "burns": None,
        "receipts": None,
        "requests_used": None,
        "phase1_gates_passed": None,
        "phase1_gates_total": None,
        "gates": {},
        "promotion_evaluated": False,
    }


def _empty_reth_direct_quote_summary() -> dict[str, Any]:
    return {
        "available": False,
        "report_sha256": None,
        "status": None,
        "plan_pin_matched": None,
        "level_matches": None,
        "curve_pairs": None,
        "paired_transactions": None,
        "known_direct_transactions": None,
        "paired_share_of_known_direct_bps": None,
        "pooled_median_abs_error_bps": None,
        "fixed_size_blockers": [],
    }


def _empty_reth_split_routing_summary() -> dict[str, Any]:
    return {
        "available": False,
        "report_sha256": None,
        "burns_evaluated": None,
        "multitick_feasible": None,
        "single_tick_feasible": None,
        "mega_burns_rescued": None,
        "split_wins_count": None,
        "tri_split_3leg_gas": None,
        "savings_vs_best_single_wei": None,
        "rust_parity_mismatches": None,
    }


def _normalize_reth_gate_entry(gate_name: str, gate_obj: Any) -> dict[str, Any]:
    if not isinstance(gate_name, str) or not gate_name.strip():
        raise ValueError("campaign gate name must be a non-empty string")
    if not isinstance(gate_obj, dict):
        raise ValueError(f"campaign gate {gate_name!r} must be a JSON object")
    passed = gate_obj.get("passed")
    if type(passed) is not bool:
        raise ValueError(f"campaign gate {gate_name!r} passed must be a boolean")
    status = gate_obj.get("status")
    if status is not None and not isinstance(status, str):
        raise ValueError(f"campaign gate {gate_name!r} status must be a string")
    detail = gate_obj.get("detail")
    if detail is not None and not isinstance(detail, str):
        raise ValueError(f"campaign gate {gate_name!r} detail must be a string")
    value: int | str | None = None
    if "value" in gate_obj and gate_obj["value"] is not None:
        raw_val = gate_obj["value"]
        if type(raw_val) is not int and not isinstance(raw_val, str):
            raise ValueError(f"campaign gate {gate_name!r} value must be int or str")
        value = raw_val
    elif "current" in gate_obj and gate_obj["current"] is not None:
        value = _reth_opt_nonneg_int(gate_obj, "current", f"campaign.gates.{gate_name}")
    elif "gap_count" in gate_obj and gate_obj["gap_count"] is not None:
        value = _reth_opt_nonneg_int(gate_obj, "gap_count", f"campaign.gates.{gate_name}")

    if detail is None:
        prefix = status or ("PASS" if passed else "FAIL")
        current = _reth_opt_nonneg_int(gate_obj, "current", f"campaign.gates.{gate_name}")
        target = _reth_opt_nonneg_int(gate_obj, "target", f"campaign.gates.{gate_name}")
        gap_count = _reth_opt_nonneg_int(gate_obj, "gap_count", f"campaign.gates.{gate_name}")
        missing_blocks = _reth_opt_nonneg_int(
            gate_obj, "missing_blocks", f"campaign.gates.{gate_name}"
        )
        if current is not None and target is not None:
            detail = f"{prefix} ({current}/{target})"
        elif gap_count is not None:
            if missing_blocks is not None:
                detail = f"{prefix} (gaps={gap_count}, missing_blocks={missing_blocks})"
            else:
                detail = f"{prefix} (gaps={gap_count})"
        else:
            detail = prefix

    entry: dict[str, Any] = {"passed": passed, "detail": detail}
    if status is not None:
        entry["status"] = status
    if value is not None:
        entry["value"] = value
    return entry


def _ingest_reth_dashboard(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(path, hash_key="dashboard_sha256", label="reth dashboard")
    panel = doc.get("panel_summary")
    phase1 = doc.get("phase1_gates")
    if not isinstance(panel, dict) or not isinstance(phase1, dict):
        raise ValueError("reth dashboard missing panel_summary or phase1_gates objects")
    if "promotion_evaluated" in phase1 and phase1["promotion_evaluated"] is not False:
        raise ValueError("reth dashboard phase1_gates.promotion_evaluated must be false")
    from_block = _reth_opt_nonneg_int(panel, "from_block", "panel_summary")
    to_block = _reth_opt_nonneg_int(panel, "to_block", "panel_summary")
    block_span = _reth_opt_nonneg_int(panel, "block_span", "panel_summary")
    if from_block is not None and to_block is not None:
        if to_block < from_block:
            raise ValueError("reth dashboard to_block precedes from_block")
        if block_span is not None and block_span != to_block - from_block + 1:
            raise ValueError("reth dashboard block_span conflicts with block range")
    raw_gates = phase1.get("gates")
    if not isinstance(raw_gates, dict):
        raise ValueError("reth dashboard phase1_gates.gates must be a JSON object")
    gates = {name: _normalize_reth_gate_entry(name, obj) for name, obj in raw_gates.items()}
    passed_count = _reth_opt_nonneg_int(phase1, "passed_count", "phase1_gates")
    total_count = _reth_opt_nonneg_int(phase1, "total_count", "phase1_gates")
    if gates:
        counted_passed = sum(1 for item in gates.values() if item["passed"] is True)
        counted_total = len(gates)
        if total_count is not None and total_count != counted_total:
            raise ValueError("reth dashboard phase1_gates.total_count conflicts with gates")
        if passed_count is not None and passed_count != counted_passed:
            raise ValueError("reth dashboard phase1_gates.passed_count conflicts with gates")
    return {
        "available": True,
        "dashboard_sha256": doc["dashboard_sha256"],
        "from_block": from_block,
        "to_block": to_block,
        "block_span": block_span,
        "input_slices": _reth_opt_nonneg_int(panel, "input_slices", "panel_summary"),
        "burns": _reth_opt_nonneg_int(panel, "burns", "panel_summary"),
        "receipts": _reth_opt_nonneg_int(panel, "receipts", "panel_summary"),
        "requests_used": _reth_opt_nonneg_int(panel, "requests_used", "panel_summary"),
        "phase1_gates_passed": passed_count,
        "phase1_gates_total": total_count,
        "gates": gates,
        "promotion_evaluated": False,
    }


def _normalize_direct_blockers(raw_blockers: Any, reason: Any) -> list[str]:
    if raw_blockers is None:
        if isinstance(reason, str) and reason.strip():
            return [reason]
        return []
    if isinstance(raw_blockers, list):
        if not all(isinstance(item, str) and item.strip() for item in raw_blockers):
            raise ValueError("direct replay fixed_size_blockers list must contain strings")
        return list(raw_blockers)
    if isinstance(raw_blockers, dict):
        unknown = set(raw_blockers) - _DIRECT_BLOCKER_KEYS
        if unknown:
            raise ValueError(f"unknown direct replay fixed_size_blockers keys: {sorted(unknown)}")
        out: list[str] = []
        pools = raw_blockers.get("pools_without_level_matches", [])
        if not isinstance(pools, list) or not all(isinstance(p, str) and p.strip() for p in pools):
            raise ValueError("pools_without_level_matches must be a list of strings")
        if pools:
            out.append(f"pools_without_level_matches:{len(pools)}")
        gaps = _reth_opt_nonneg_int(raw_blockers, "burns_in_capture_gaps", "fixed_size_blockers")
        if gaps:
            out.append(f"burns_in_capture_gaps:{gaps}")
        outside = _reth_opt_nonneg_int(raw_blockers, "burns_outside_panel", "fixed_size_blockers")
        if outside:
            out.append(f"burns_outside_panel:{outside}")
        unmatched = raw_blockers.get("transactions_without_level_match", {})
        if not isinstance(unmatched, dict):
            raise ValueError("transactions_without_level_match must be a JSON object")
        for kind, count in sorted(unmatched.items()):
            if not isinstance(kind, str) or not kind.strip():
                raise ValueError("transactions_without_level_match key must be non-empty string")
            if type(count) is not int or count < 0:
                raise ValueError("transactions_without_level_match count must be non-negative int")
            if count > 0:
                out.append(f"transactions_without_level_match:{kind}={count}")
        return out
    raise ValueError("direct replay fixed_size_blockers must be a list or object")


def _pick_consistent_int(
    primary: dict[str, Any],
    primary_key: str,
    secondary: dict[str, Any],
    secondary_key: str,
    label: str,
) -> int | None:
    a = _reth_opt_nonneg_int(primary, primary_key, label)
    b = _reth_opt_nonneg_int(secondary, secondary_key, label)
    if a is not None and b is not None and a != b:
        raise ValueError(f"conflicting {label} values for {primary_key}/{secondary_key}")
    return a if a is not None else b


def _ingest_reth_direct_replay(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(path, hash_key="report_sha256", label="reth direct replay")
    dqv = doc.get("direct_quote_validation")
    if dqv is None:
        dqv = doc
    if not isinstance(dqv, dict):
        raise ValueError("reth direct replay direct_quote_validation must be a JSON object")
    if "promotion_evaluated" in dqv and dqv["promotion_evaluated"] is not False:
        raise ValueError("reth direct replay promotion_evaluated must be false")
    status = dqv.get("status")
    if not isinstance(status, str) or status not in _DIRECT_QUOTE_STATUSES:
        raise ValueError("reth direct replay status invalid")
    coverage_raw = dqv.get("coverage")
    if coverage_raw is not None and not isinstance(coverage_raw, dict):
        raise ValueError("reth direct replay coverage must be a JSON object")
    coverage: dict[str, Any] = coverage_raw or {}
    level_matches = _pick_consistent_int(
        coverage, "level_matches", dqv, "level_matches", "direct_quote_validation"
    )
    curve_pairs = _pick_consistent_int(
        coverage, "curve_pairs", dqv, "curve_pairs", "direct_quote_validation"
    )
    paired_tx = _pick_consistent_int(
        coverage, "paired_transactions", dqv, "paired_transactions", "direct_quote_validation"
    )
    known_direct = _pick_consistent_int(
        coverage,
        "known_direct_transactions",
        dqv,
        "known_direct_transactions",
        "direct_quote_validation",
    )
    paired_share_bps = _pick_consistent_int(
        coverage,
        "paired_share_of_known_direct_bps",
        dqv,
        "paired_share_of_known_direct_bps",
        "direct_quote_validation",
    )
    pooled_median_bps = _pick_consistent_int(
        dqv,
        "pooled_median_abs_error_bps",
        dqv,
        "median_absolute_error_bps",
        "direct_quote_validation",
    )
    blockers = _normalize_direct_blockers(dqv.get("fixed_size_blockers"), dqv.get("reason"))
    if (
        level_matches is not None
        and curve_pairs is not None
        and paired_tx is not None
        and level_matches + curve_pairs != paired_tx
    ):
        raise ValueError("reth direct replay paired_transactions mismatch")
    if paired_tx is not None and known_direct is not None and paired_tx > known_direct:
        raise ValueError("reth direct replay paired_transactions exceeds known_direct_transactions")
    if paired_share_bps is not None and paired_share_bps > 10_000:
        raise ValueError("reth direct replay paired_share_of_known_direct_bps exceeds 10000")
    if status == "within_threshold" and blockers:
        raise ValueError("reth direct replay within_threshold cannot have blockers")
    return {
        "available": True,
        "report_sha256": doc["report_sha256"],
        "status": status,
        "plan_pin_matched": _reth_opt_bool(dqv, "plan_pin_matched", "direct_quote_validation"),
        "level_matches": level_matches,
        "curve_pairs": curve_pairs,
        "paired_transactions": paired_tx,
        "known_direct_transactions": known_direct,
        "paired_share_of_known_direct_bps": paired_share_bps,
        "pooled_median_abs_error_bps": pooled_median_bps,
        "fixed_size_blockers": blockers,
    }


def _ingest_reth_split_backtest(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(path, hash_key="report_sha256", label="reth split backtest")
    totals = doc.get("totals")
    if not isinstance(totals, dict):
        raise ValueError("reth split backtest totals must be a JSON object")
    parameters_raw = doc.get("parameters")
    if parameters_raw is not None and not isinstance(parameters_raw, dict):
        raise ValueError("reth split backtest parameters must be a JSON object")
    parameters: dict[str, Any] = parameters_raw or {}
    route_gas_raw = parameters.get("route_gas_units")
    if route_gas_raw is not None and not isinstance(route_gas_raw, dict):
        raise ValueError("reth split backtest route_gas_units must be a JSON object")
    route_gas: dict[str, Any] = route_gas_raw or {}
    route_engine_raw = doc.get("route_engine")
    if route_engine_raw is not None and not isinstance(route_engine_raw, dict):
        raise ValueError("reth split backtest route_engine must be a JSON object")
    route_engine: dict[str, Any] = route_engine_raw or {}
    rust_kernel_raw = route_engine.get("rust_kernel")
    if rust_kernel_raw is not None and not isinstance(rust_kernel_raw, dict):
        raise ValueError("reth split backtest rust_kernel must be a JSON object")
    rust_kernel: dict[str, Any] = rust_kernel_raw or {}

    burns_evaluated = _pick_consistent_int(
        totals, "total_burns_replayed", totals, "burns_evaluated", "split_routing"
    )
    multitick = _pick_consistent_int(
        totals, "bitmap_feasible_burns", totals, "multitick_feasible", "split_routing"
    )
    single_tick = _pick_consistent_int(
        totals, "single_tick_feasible_burns", totals, "single_tick_feasible", "split_routing"
    )
    mega_rescued = _pick_consistent_int(
        totals, "bitmap_rescued_megaburns", totals, "mega_burns_rescued", "split_routing"
    )
    split_wins = _pick_consistent_int(
        totals, "split_beats_single_burns", totals, "split_wins_count", "split_routing"
    )
    tri_gas = _pick_consistent_int(
        parameters, "tri_split_3leg_gas", route_gas, "tri", "split_routing"
    )
    savings_a = _reth_opt_nonneg_uint_or_str(
        totals, "total_split_vs_single_venue_savings_wei", "split_routing"
    )
    savings_b = _reth_opt_nonneg_uint_or_str(totals, "savings_vs_best_single_wei", "split_routing")
    if savings_a is not None and savings_b is not None and savings_a != savings_b:
        raise ValueError("conflicting split_routing savings_vs_best_single_wei values")
    savings_wei = savings_a if savings_a is not None else savings_b
    rust_mismatches = _pick_consistent_int(
        rust_kernel, "rust_parity_mismatches", totals, "rust_parity_mismatches", "split_routing"
    )

    if burns_evaluated is not None:
        for count in (multitick, single_tick, mega_rescued, split_wins):
            if count is not None and count > burns_evaluated:
                raise ValueError("reth split backtest count exceeds burns_evaluated")
    if multitick is not None:
        if mega_rescued is not None and mega_rescued > multitick:
            raise ValueError("reth split backtest mega_burns_rescued exceeds multitick_feasible")
        if split_wins is not None and split_wins > multitick:
            raise ValueError("reth split backtest split_wins_count exceeds multitick_feasible")
    if (
        burns_evaluated is not None
        and single_tick is not None
        and mega_rescued is not None
        and single_tick + mega_rescued > burns_evaluated
    ):
        raise ValueError("reth split backtest rescued + single_tick exceeds burns_evaluated")

    return {
        "available": True,
        "report_sha256": doc["report_sha256"],
        "burns_evaluated": burns_evaluated,
        "multitick_feasible": multitick,
        "single_tick_feasible": single_tick,
        "mega_burns_rescued": mega_rescued,
        "split_wins_count": split_wins,
        "tri_split_3leg_gas": tri_gas,
        "savings_vs_best_single_wei": savings_wei,
        "rust_parity_mismatches": rust_mismatches,
    }


def _ingest_reth_burn_research(
    *,
    dashboard_json: Path | None,
    direct_replay_json: Path | None,
    split_backtest_json: Path | None,
) -> dict[str, Any] | None:
    if dashboard_json is None and direct_replay_json is None and split_backtest_json is None:
        return None
    campaign = (
        _ingest_reth_dashboard(dashboard_json)
        if dashboard_json is not None
        else _empty_reth_campaign_summary()
    )
    direct_quote = (
        _ingest_reth_direct_replay(direct_replay_json)
        if direct_replay_json is not None
        else _empty_reth_direct_quote_summary()
    )
    split_routing = (
        _ingest_reth_split_backtest(split_backtest_json)
        if split_backtest_json is not None
        else _empty_reth_split_routing_summary()
    )
    return {
        "available": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "campaign": campaign,
        "direct_quote_validation": direct_quote,
        "split_routing": split_routing,
    }


def _ingest_reth_minipool_oracle(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(path, hash_key="report_sha256", label="reth minipool oracle")
    _require_nested_non_authority(doc, "reth minipool oracle", require_direct_gate_false=True)
    if doc.get("schema") != _MINIPOOL_ORACLE_SCHEMA:
        raise ValueError(f"reth minipool oracle schema must be {_MINIPOOL_ORACLE_SCHEMA!r}")
    if doc.get("counts_toward_direct_5bps_gate") is not False:
        raise ValueError("reth minipool oracle counts_toward_direct_5bps_gate must be false")
    if doc.get("promotion_evaluated") is not False:
        raise ValueError("reth minipool oracle promotion_evaluated must be false")

    share_source = doc.get("share_source")
    if not isinstance(share_source, str) or share_source not in _MINIPOOL_SHARE_SOURCES:
        raise ValueError("reth minipool oracle share_source invalid")
    strictly_causal = doc.get("strictly_causal_onchain_verified")
    if type(strictly_causal) is not bool:
        raise ValueError("reth minipool oracle strictly_causal_onchain_verified must be a boolean")
    if strictly_causal and share_source != "onchain_multicall_verified":
        raise ValueError(
            "reth minipool oracle strictly_causal_onchain_verified conflicts with share_source"
        )

    evaluation = doc.get("evaluation")
    if not isinstance(evaluation, dict):
        raise ValueError("reth minipool oracle evaluation must be a JSON object")
    if evaluation.get("counts_toward_direct_5bps_gate") is not False:
        raise ValueError(
            "reth minipool oracle evaluation.counts_toward_direct_5bps_gate must be false"
        )

    transactions = _reth_req_nonneg_int(evaluation, "transactions", "minipool_oracle.evaluation")
    floor_obj = evaluation.get("floor")
    any_cand_obj = evaluation.get("any_candidate")
    nat32_obj = evaluation.get("natural_32")
    if (
        not isinstance(floor_obj, dict)
        or not isinstance(any_cand_obj, dict)
        or not isinstance(nat32_obj, dict)
    ):
        raise ValueError(
            "reth minipool oracle evaluation missing floor, any_candidate, or natural_32 objects"
        )
    floor_exact_hits = _reth_req_nonneg_int(floor_obj, "exact_hits", "minipool_oracle.floor")
    any_candidate_exact_hits = _reth_req_nonneg_int(
        any_cand_obj, "exact_hits", "minipool_oracle.any_candidate"
    )
    natural_32_exact_hits = _reth_req_nonneg_int(
        nat32_obj, "exact_hits", "minipool_oracle.natural_32"
    )

    comp_static = evaluation.get("comparison_vs_static")
    if comp_static is not None:
        if not isinstance(comp_static, dict):
            raise ValueError("reth minipool oracle comparison_vs_static must be a JSON object")
        for static_key, expected_val in (
            ("oracle_floor_exact_hits", floor_exact_hits),
            ("oracle_any_candidate_exact_hits", any_candidate_exact_hits),
            ("natural_32_exact_hits", natural_32_exact_hits),
        ):
            if static_key in comp_static:
                checked = _reth_req_nonneg_int(
                    comp_static, static_key, "minipool_oracle.comparison_vs_static"
                )
                if checked != expected_val:
                    raise ValueError(f"reth minipool oracle {static_key} conflicts with summary")

    if floor_exact_hits > any_candidate_exact_hits or any_candidate_exact_hits > transactions:
        raise ValueError("reth minipool oracle exact hit counts exceed bounds")
    if natural_32_exact_hits > transactions:
        raise ValueError("reth minipool oracle natural_32_exact_hits exceeds transactions")

    return {
        "available": True,
        "schema": _MINIPOOL_ORACLE_SCHEMA,
        "report_sha256": doc["report_sha256"],
        "share_source": share_source,
        "strictly_causal_onchain_verified": strictly_causal,
        "transactions": transactions,
        "floor_exact_hits": floor_exact_hits,
        "any_candidate_exact_hits": any_candidate_exact_hits,
        "natural_32_exact_hits": natural_32_exact_hits,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _summarize_natural_v4_validation(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("reth wsteth forward natural_v4_swap_validation must be a JSON object")
    for flag in (
        "counts_toward_direct_5bps_gate",
        "counts_toward_two_hop_threshold",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
    ):
        if raw.get(flag) is not False:
            raise ValueError(f"natural_v4_swap_validation.{flag} must be false")

    total_natural_buys = _reth_req_nonneg_int(
        raw, "total_natural_buys", "natural_v4_swap_validation"
    )
    timely_paired_buys = _reth_req_nonneg_int(
        raw, "timely_paired_buys", "natural_v4_swap_validation"
    )
    if timely_paired_buys > total_natural_buys:
        raise ValueError("natural_v4_swap_validation timely_paired_buys exceeds total_natural_buys")
    median_err = _parse_opt_ratio_dict(
        raw.get("median_leg2_error_bps"), "natural_v4_swap_validation.median_leg2_error_bps"
    )
    max_err = _parse_opt_ratio_dict(
        raw.get("max_leg2_error_bps"), "natural_v4_swap_validation.max_leg2_error_bps"
    )
    if timely_paired_buys == 0 and (median_err is not None or max_err is not None):
        raise ValueError("natural_v4_swap_validation errors must be null when timely_paired_buys=0")
    if timely_paired_buys > 0 and (median_err is None or max_err is None):
        raise ValueError("natural_v4_swap_validation missing error metrics for paired buys")

    by_pool_summary: dict[str, dict[str, Any]] = {}
    raw_by_pool = raw.get("by_pool")
    if raw_by_pool is not None:
        if not isinstance(raw_by_pool, dict):
            raise ValueError("natural_v4_swap_validation.by_pool must be a JSON object")
        for pool_id, entry in sorted(raw_by_pool.items()):
            if not isinstance(pool_id, str) or not pool_id.strip() or not isinstance(entry, dict):
                raise ValueError("natural_v4_swap_validation.by_pool entry invalid")
            for flag in (
                "counts_toward_direct_5bps_gate",
                "counts_toward_two_hop_threshold",
                "execution_eligible",
                "release_permitted",
                "promotion_evaluated",
            ):
                if entry.get(flag) is not False:
                    raise ValueError(f"natural_v4_swap_validation.by_pool[{pool_id}].{flag} bad")
            p_total = _reth_req_nonneg_int(
                entry, "total_natural_buys", f"natural_v4_swap_validation.by_pool[{pool_id}]"
            )
            p_paired = _reth_req_nonneg_int(
                entry, "timely_paired_buys", f"natural_v4_swap_validation.by_pool[{pool_id}]"
            )
            if p_paired > p_total:
                raise ValueError(
                    f"natural_v4_swap_validation.by_pool[{pool_id}] paired exceeds total"
                )
            p_median = _parse_opt_ratio_dict(
                entry.get("median_leg2_error_bps"),
                f"natural_v4_swap_validation.by_pool[{pool_id}].median_leg2_error_bps",
            )
            p_max = _parse_opt_ratio_dict(
                entry.get("max_leg2_error_bps"),
                f"natural_v4_swap_validation.by_pool[{pool_id}].max_leg2_error_bps",
            )
            if p_paired == 0 and (p_median is not None or p_max is not None):
                raise ValueError(
                    f"natural_v4_swap_validation.by_pool[{pool_id}] errors must be null when 0"
                )
            if p_paired > 0 and (p_median is None or p_max is None):
                raise ValueError(
                    f"natural_v4_swap_validation.by_pool[{pool_id}] missing paired error metrics"
                )
            by_pool_summary[pool_id] = {
                "total_natural_buys": p_total,
                "timely_paired_buys": p_paired,
                "median_leg2_error_bps": p_median,
                "max_leg2_error_bps": p_max,
            }
        if by_pool_summary:
            if sum(item["total_natural_buys"] for item in by_pool_summary.values()) != (
                total_natural_buys
            ):
                raise ValueError(
                    "natural_v4_swap_validation.by_pool total_natural_buys disagrees with total"
                )
            if sum(item["timely_paired_buys"] for item in by_pool_summary.values()) != (
                timely_paired_buys
            ):
                raise ValueError(
                    "natural_v4_swap_validation.by_pool timely_paired_buys disagrees with total"
                )

    return {
        "total_natural_buys": total_natural_buys,
        "timely_paired_buys": timely_paired_buys,
        "median_leg2_error_bps": median_err,
        "max_leg2_error_bps": max_err,
        "by_pool": by_pool_summary,
        "counts_toward_direct_5bps_gate": False,
        "counts_toward_two_hop_threshold": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _ingest_reth_wsteth_forward(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(path, hash_key="report_sha256", label="reth wsteth forward")
    _require_nested_non_authority(doc, "reth wsteth forward", require_direct_gate_false=True)
    if doc.get("schema") != _WSTETH_FORWARD_SCHEMA:
        raise ValueError(f"reth wsteth forward schema must be {_WSTETH_FORWARD_SCHEMA!r}")
    if doc.get("counts_toward_direct_5bps_gate") is not False:
        raise ValueError("reth wsteth forward counts_toward_direct_5bps_gate must be false")
    if doc.get("promotion_evaluated") is not False:
        raise ValueError("reth wsteth forward promotion_evaluated must be false")

    blocks_verified = _reth_req_nonneg_int(doc, "blocks_verified", "wsteth_forward")
    timely_pairs = _reth_req_nonneg_int(doc, "timely_publication_confirmed_pairs", "wsteth_forward")
    if blocks_verified < 1:
        raise ValueError("reth wsteth forward blocks_verified must be >= 1")
    if timely_pairs > blocks_verified - 1:
        raise ValueError(
            "reth wsteth forward timely_publication_confirmed_pairs exceeds blocks_verified - 1"
        )

    two_hop = doc.get("two_hop_validation")
    if not isinstance(two_hop, dict):
        raise ValueError("reth wsteth forward two_hop_validation must be a JSON object")
    if two_hop.get("counts_toward_direct_5bps_gate") is not False:
        raise ValueError(
            "reth wsteth forward two_hop_validation.counts_toward_direct_5bps_gate must be false"
        )
    total_two_hop_fills = _reth_req_nonneg_int(
        two_hop, "total_two_hop_fills", "wsteth_forward.two_hop_validation"
    )
    pp_hits_obj = two_hop.get("parent_predicted_exact_hits")
    if not isinstance(pp_hits_obj, dict):
        raise ValueError(
            "reth wsteth forward two_hop_validation.parent_predicted_exact_hits must be an object"
        )
    parent_predicted_exact_hits = _reth_req_nonneg_int(
        pp_hits_obj, "count", "wsteth_forward.parent_predicted_exact_hits"
    )
    if parent_predicted_exact_hits > total_two_hop_fills:
        raise ValueError(
            "reth wsteth forward parent_predicted_exact_hits exceeds total_two_hop_fills"
        )

    natural_v4_summary = _summarize_natural_v4_validation(doc.get("natural_v4_swap_validation"))

    return {
        "available": True,
        "schema": _WSTETH_FORWARD_SCHEMA,
        "report_sha256": doc["report_sha256"],
        "blocks_verified": blocks_verified,
        "timely_publication_confirmed_pairs": timely_pairs,
        "total_two_hop_fills": total_two_hop_fills,
        "parent_predicted_exact_hits": parent_predicted_exact_hits,
        "natural_v4_swap_validation": natural_v4_summary,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _format_ratio_decimal(numerator: int, denominator: int, *, places: int = 9) -> str:
    """Format a non-negative rational numerator/denominator as a pure-integer decimal string."""
    scale = 10**places
    scaled = (numerator * scale) // denominator
    whole, frac = divmod(scaled, scale)
    frac_text = f"{frac:0{places}d}".rstrip("0")
    return f"{whole}.{frac_text}" if frac_text else str(whole)


def _parse_opt_int_ratio_pair(raw: Any, label: str) -> tuple[int, int] | None:
    """Validate an optional rational ``{numerator, denominator}`` with int or decimal str fields."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {"numerator", "denominator"}:
        raise ValueError(f"{label} must be a rational {{numerator, denominator}} object or null")
    num = _reth_opt_nonneg_uint_or_str(raw, "numerator", label)
    den = _reth_opt_nonneg_uint_or_str(raw, "denominator", label)
    if num is None or den is None or den <= 0:
        raise ValueError(f"{label} carries invalid rational numerator/denominator")
    return num, den


def _extract_crossover_medians_gwei(raw_crossovers: Any) -> dict[str, str]:
    """Validate ``family_crossovers`` and extract concise median crossover Gwei strings."""
    if not isinstance(raw_crossovers, dict):
        raise ValueError("reth route arbiter family_crossovers must be a JSON object")
    medians: dict[str, str] = {}
    for pair_key, entry in sorted(raw_crossovers.items()):
        if (
            type(pair_key) is not str
            or not pair_key
            or pair_key != pair_key.strip()
            or any(ord(ch) < 32 for ch in pair_key)
        ):
            raise ValueError("reth route arbiter family_crossovers key must be a non-empty string")
        if not isinstance(entry, dict):
            raise ValueError(
                f"reth route arbiter family_crossovers[{pair_key!r}] must be a JSON object"
            )
        pair_label = f"route_arbiter.family_crossovers[{pair_key}]"
        crossover_blocks = _reth_opt_nonneg_int(entry, "crossover_blocks", pair_label)
        exact_pair = _parse_opt_int_ratio_pair(
            entry.get("median_crossover_gwei_exact"),
            f"{pair_label}.median_crossover_gwei_exact",
        )
        median_str: str | None = None
        found_str_key = False
        for key in (
            "median_crossover_gwei_decimal",
            "median_crossover_gwei",
            "median_gwei_decimal",
            "median_gwei",
        ):
            if key in entry:
                found_str_key = True
                raw_val = entry[key]
                if raw_val is None:
                    median_str = None
                elif type(raw_val) is str and _GWEI_DECIMAL_STR_RE.fullmatch(raw_val) is not None:
                    median_str = raw_val
                else:
                    raise ValueError(
                        f"{pair_label}.{key} must be a non-negative Gwei decimal string or null"
                    )
                break
        if not found_str_key and exact_pair is not None:
            median_str = _format_ratio_decimal(exact_pair[0], exact_pair[1], places=9)
        if crossover_blocks == 0 and median_str is not None:
            raise ValueError(f"{pair_label} carries median crossover with crossover_blocks=0")
        if median_str is not None:
            medians[pair_key] = median_str
    return medians


def _ingest_reth_route_arbiter(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(path, hash_key="report_sha256", label="reth route arbiter")
    _require_nested_non_authority(doc, "reth route arbiter", require_direct_gate_false=True)
    schema = doc.get("schema")
    if type(schema) is not str or schema not in _ROUTE_ARBITER_SCHEMAS:
        raise ValueError(
            f"reth route arbiter schema must be one of {sorted(_ROUTE_ARBITER_SCHEMAS)!r}"
        )
    if doc.get("counts_toward_direct_5bps_gate") is not False:
        raise ValueError("reth route arbiter counts_toward_direct_5bps_gate must be false")
    if doc.get("promotion_evaluated") is not False:
        raise ValueError("reth route arbiter promotion_evaluated must be false")

    if schema == _ROUTE_ARBITER_ANALYSIS_SCHEMA:
        summary = doc.get("summary")
        if not isinstance(summary, dict):
            raise ValueError("reth route arbiter summary must be a JSON object")
        blocks_evaluated = _reth_req_nonneg_int(
            summary, "blocks_evaluated", "route_arbiter.summary"
        )
        raw_win_counts = summary.get("route_win_counts")
    else:
        blocks_evaluated = _reth_req_nonneg_int(doc, "blocks_verified", "route_arbiter")
        raw_win_counts = doc.get("route_win_counts")

    overlap_blocks_count = _reth_req_nonneg_int(doc, "overlap_blocks_count", "route_arbiter")
    if overlap_blocks_count > blocks_evaluated:
        raise ValueError("reth route arbiter overlap_blocks_count exceeds blocks_evaluated")

    if not isinstance(raw_win_counts, dict):
        raise ValueError("reth route arbiter route_win_counts must be a JSON object")
    route_win_counts: dict[str, int] = {}
    for family, count in sorted(raw_win_counts.items()):
        if (
            type(family) is not str
            or not family
            or family != family.strip()
            or any(ord(ch) < 32 for ch in family)
        ):
            raise ValueError("reth route arbiter route_win_counts keys must be non-empty strings")
        if type(count) is not int or count < 0:
            raise ValueError(
                f"reth route arbiter route_win_counts[{family!r}] must be a non-negative strict int"
            )
        route_win_counts[family] = count
    total_wins = sum(route_win_counts.values())
    if total_wins > blocks_evaluated:
        raise ValueError("reth route arbiter route_win_counts sum exceeds blocks_evaluated")
    if "none" in route_win_counts and total_wins != blocks_evaluated:
        raise ValueError("reth route arbiter route_win_counts sum disagrees with blocks_evaluated")

    ledger = doc.get("anti_self_bid_ledger")
    if not isinstance(ledger, dict):
        raise ValueError("reth route arbiter anti_self_bid_ledger must be a JSON object")
    self_bid_collisions_admitted = _reth_req_nonneg_int(
        ledger, "self_bid_collisions_admitted", "route_arbiter.anti_self_bid_ledger"
    )
    _reth_opt_nonneg_int(
        ledger, "self_bid_collisions_prevented", "route_arbiter.anti_self_bid_ledger"
    )

    crossover_medians_gwei = _extract_crossover_medians_gwei(doc.get("family_crossovers"))
    rust_parity = _extract_route_arbiter_rust_parity(doc, blocks_evaluated=blocks_evaluated)

    out: dict[str, Any] = {
        "available": True,
        "schema": schema,
        "report_sha256": doc["report_sha256"],
        "blocks_evaluated": blocks_evaluated,
        "overlap_blocks_count": overlap_blocks_count,
        "route_win_counts": route_win_counts,
        "self_bid_collisions_admitted": self_bid_collisions_admitted,
        "crossover_medians_gwei": crossover_medians_gwei,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    if rust_parity is not None:
        out["rust_parity"] = rust_parity
    return out


def _reth_req_bool(section: dict[str, Any], key: str, label: str) -> bool:
    val = section.get(key)
    if type(val) is not bool:
        raise ValueError(f"{label}.{key} must be a boolean")
    return val


def _reth_req_sha256(section: dict[str, Any], key: str, label: str) -> str:
    val = section.get(key)
    if type(val) is not str or _SHA256_RE.fullmatch(val) is None:
        raise ValueError(f"{label}.{key} must be a lowercase 64-hex SHA-256 digest")
    return val


def _reth_req_uint_str(section: dict[str, Any], key: str, label: str) -> str:
    val = section.get(key)
    if type(val) is not str or _CANONICAL_UINT_STR_RE.fullmatch(val) is None:
        raise ValueError(f"{label}.{key} must be a canonical non-negative decimal uint string")
    return val


def _reth_opt_uint_str(section: dict[str, Any], key: str, label: str) -> str | None:
    if key not in section or section[key] is None:
        return None
    return _reth_req_uint_str(section, key, label)


def _require_locked_non_authority(section: dict[str, Any], label: str) -> None:
    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        if section.get(flag) is not False:
            raise ValueError(f"{label}.{flag} must be false")


def _parse_opt_int_speedup_ratio(raw: Any, label: str) -> dict[str, int] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {"numerator", "denominator"}:
        raise ValueError(f"{label} must be a rational {{numerator, denominator}} object or null")
    num = raw["numerator"]
    den = raw["denominator"]
    if type(num) is not int or num < 0 or type(den) is not int or den < 1:
        raise ValueError(f"{label} must carry non-neg int numerator and pos int denominator")
    return {"numerator": num, "denominator": den}


def _parse_rust_direct_shadow(
    raw: Any,
    *,
    blocks_evaluated: int,
    label: str,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    if raw.get("mode") != "shadow":
        raise ValueError(f"{label}.mode must be 'shadow'")
    _require_locked_non_authority(raw, label)

    blocks_compared = _reth_req_nonneg_int(raw, "blocks_compared", label)
    if blocks_compared > blocks_evaluated:
        raise ValueError(f"{label}.blocks_compared exceeds blocks_evaluated")
    blocks_exact = _reth_req_nonneg_int(raw, "blocks_exact_zero_wei", label)
    if blocks_exact > blocks_compared:
        raise ValueError(f"{label}.blocks_exact_zero_wei exceeds blocks_compared")
    expected_mismatched = blocks_compared - blocks_exact
    blocks_mismatched = _reth_req_nonneg_int(raw, "blocks_mismatched", label)
    if blocks_mismatched != expected_mismatched:
        raise ValueError(f"{label}.blocks_mismatched conflicts with blocks_compared")

    total_pools_compared = _reth_req_nonneg_int(raw, "total_pools_compared", label)
    if blocks_compared == 0 and total_pools_compared != 0:
        raise ValueError(f"{label}.total_pools_compared must be 0 when blocks_compared=0")

    total_mismatches = _reth_req_nonneg_int(raw, "total_mismatches", label)
    if (blocks_mismatched > 0) != (total_mismatches > 0):
        raise ValueError(f"{label}.total_mismatches conflicts with blocks_mismatched")
    if total_mismatches < blocks_mismatched:
        raise ValueError(f"{label}.total_mismatches is below blocks_mismatched")
    if total_mismatches > total_pools_compared:
        raise ValueError(f"{label}.total_mismatches exceeds total_pools_compared")

    max_abs_diff_wei = _reth_req_uint_str(raw, "max_abs_diff_wei", label)
    if int(max_abs_diff_wei) > 0 and total_mismatches == 0:
        raise ValueError(f"{label}.max_abs_diff_wei > 0 conflicts with total_mismatches=0")

    all_zero_wei_matched = _reth_req_bool(raw, "all_zero_wei_matched", label)
    expected_all = (
        blocks_compared > 0
        and blocks_mismatched == 0
        and total_mismatches == 0
        and max_abs_diff_wei == "0"
    )
    if all_zero_wei_matched is not expected_all:
        raise ValueError(f"{label}.all_zero_wei_matched conflicts with parity counts")

    median_python_us = _reth_req_nonneg_int(raw, "median_python_us", label)
    median_rust_us = _reth_req_nonneg_int(raw, "median_rust_us", label)
    total_python_us = _reth_req_nonneg_int(raw, "total_python_us", label)
    total_rust_us = _reth_req_nonneg_int(raw, "total_rust_us", label)
    if blocks_compared == 0 and any(
        val != 0 for val in (median_python_us, median_rust_us, total_python_us, total_rust_us)
    ):
        raise ValueError(f"{label} timings must be 0 when blocks_compared=0")
    if median_python_us > total_python_us or median_rust_us > total_rust_us:
        raise ValueError(f"{label} median latency exceeds total latency")

    speedup_ratio = _parse_opt_int_speedup_ratio(raw.get("speedup_ratio"), f"{label}.speedup_ratio")
    if total_rust_us == 0:
        if speedup_ratio is not None:
            raise ValueError(f"{label}.speedup_ratio must be null when total_rust_us=0")
    else:
        if speedup_ratio is None:
            raise ValueError(f"{label}.speedup_ratio must be present when total_rust_us>0")
        if total_python_us > 0 and speedup_ratio["numerator"] < 1:
            raise ValueError(f"{label}.speedup_ratio.numerator must be >= 1 when total_python_us>0")
        if total_python_us == 0 and speedup_ratio["numerator"] != 0:
            raise ValueError(f"{label}.speedup_ratio.numerator must be 0 when total_python_us=0")

    return {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_exact_zero_wei": blocks_exact,
        "blocks_mismatched": blocks_mismatched,
        "total_pools_compared": total_pools_compared,
        "total_mismatches": total_mismatches,
        "max_abs_diff_wei": max_abs_diff_wei,
        "all_zero_wei_matched": all_zero_wei_matched,
        "median_python_us": median_python_us,
        "median_rust_us": median_rust_us,
        "total_python_us": total_python_us,
        "total_rust_us": total_rust_us,
        "speedup_ratio": speedup_ratio,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _parse_rust_two_hop_shadow(
    raw: Any,
    *,
    blocks_evaluated: int,
    label: str,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    if raw.get("mode") != "shadow":
        raise ValueError(f"{label}.mode must be 'shadow'")
    _require_locked_non_authority(raw, label)

    blocks_compared = _reth_req_nonneg_int(raw, "blocks_compared", label)
    if blocks_compared > blocks_evaluated:
        raise ValueError(f"{label}.blocks_compared exceeds blocks_evaluated")
    blocks_exact = _reth_req_nonneg_int(raw, "blocks_exact_zero_wei", label)
    if blocks_exact > blocks_compared:
        raise ValueError(f"{label}.blocks_exact_zero_wei exceeds blocks_compared")
    expected_mismatched = blocks_compared - blocks_exact
    blocks_mismatched = (
        _reth_req_nonneg_int(raw, "blocks_mismatched", label)
        if "blocks_mismatched" in raw
        else expected_mismatched
    )
    if blocks_mismatched != expected_mismatched:
        raise ValueError(f"{label}.blocks_mismatched conflicts with blocks_compared")

    total_mismatches = _reth_req_nonneg_int(raw, "total_mismatches", label)
    if (blocks_mismatched > 0) != (total_mismatches > 0):
        raise ValueError(f"{label}.total_mismatches conflicts with blocks_mismatched")

    total_rungs_compared = _reth_opt_nonneg_int(raw, "total_rungs_compared", label)
    if total_rungs_compared is not None and total_mismatches > total_rungs_compared:
        raise ValueError(f"{label}.total_mismatches exceeds total_rungs_compared")

    max_abs_diff_wei = _reth_opt_uint_str(raw, "max_abs_diff_wei", label)
    if max_abs_diff_wei is not None and int(max_abs_diff_wei) > 0 and total_mismatches == 0:
        raise ValueError(f"{label}.max_abs_diff_wei > 0 conflicts with total_mismatches=0")

    all_zero_wei_matched = _reth_req_bool(raw, "all_zero_wei_matched", label)
    expected_all = (
        blocks_compared > 0
        and blocks_mismatched == 0
        and total_mismatches == 0
        and (max_abs_diff_wei is None or max_abs_diff_wei == "0")
    )
    if all_zero_wei_matched is not expected_all:
        raise ValueError(f"{label}.all_zero_wei_matched conflicts with parity counts")

    median_python_us = _reth_req_nonneg_int(raw, "median_python_us", label)
    median_rust_us = _reth_req_nonneg_int(raw, "median_rust_us", label)
    _reth_opt_nonneg_int(raw, "total_python_us", label)
    _reth_opt_nonneg_int(raw, "total_rust_us", label)
    speedup_ratio = _parse_opt_int_speedup_ratio(raw.get("speedup_ratio"), f"{label}.speedup_ratio")

    return {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_exact_zero_wei": blocks_exact,
        "blocks_mismatched": blocks_mismatched,
        "total_rungs_compared": total_rungs_compared,
        "total_mismatches": total_mismatches,
        "max_abs_diff_wei": max_abs_diff_wei,
        "all_zero_wei_matched": all_zero_wei_matched,
        "median_python_us": median_python_us,
        "median_rust_us": median_rust_us,
        "speedup_ratio": speedup_ratio,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _parse_rust_arbiter_shadow(
    raw: Any,
    *,
    blocks_evaluated: int,
    label: str,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    if raw.get("mode") != "shadow":
        raise ValueError(f"{label}.mode must be 'shadow'")
    _require_locked_non_authority(raw, label)

    blocks_compared = _reth_req_nonneg_int(raw, "blocks_compared", label)
    if blocks_compared > blocks_evaluated:
        raise ValueError(f"{label}.blocks_compared exceeds blocks_evaluated")
    blocks_exact = _reth_req_nonneg_int(raw, "blocks_exact_sha256_matched", label)
    if blocks_exact > blocks_compared:
        raise ValueError(f"{label}.blocks_exact_sha256_matched exceeds blocks_compared")
    expected_mismatched = blocks_compared - blocks_exact
    blocks_mismatched = (
        _reth_req_nonneg_int(raw, "blocks_mismatched", label)
        if "blocks_mismatched" in raw
        else expected_mismatched
    )
    if blocks_mismatched != expected_mismatched:
        raise ValueError(f"{label}.blocks_mismatched conflicts with blocks_compared")

    total_mismatches = _reth_req_nonneg_int(raw, "total_mismatches", label)
    if (blocks_mismatched > 0) != (total_mismatches > 0):
        raise ValueError(f"{label}.total_mismatches conflicts with blocks_mismatched")

    total_stress = _reth_opt_nonneg_int(raw, "total_stress_regimes_compared", label)
    total_crossovers = _reth_opt_nonneg_int(raw, "total_crossovers_compared", label)

    all_exact_sha256_matched = _reth_req_bool(raw, "all_exact_sha256_matched", label)
    expected_all = blocks_compared > 0 and blocks_mismatched == 0 and total_mismatches == 0
    if all_exact_sha256_matched is not expected_all:
        raise ValueError(f"{label}.all_exact_sha256_matched conflicts with parity counts")

    median_python_us = _reth_req_nonneg_int(raw, "median_python_us", label)
    median_rust_us = _reth_req_nonneg_int(raw, "median_rust_us", label)
    _reth_opt_nonneg_int(raw, "total_python_us", label)
    _reth_opt_nonneg_int(raw, "total_rust_us", label)
    speedup_ratio = _parse_opt_int_speedup_ratio(raw.get("speedup_ratio"), f"{label}.speedup_ratio")

    return {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_exact_sha256_matched": blocks_exact,
        "blocks_mismatched": blocks_mismatched,
        "total_stress_regimes_compared": total_stress,
        "total_crossovers_compared": total_crossovers,
        "total_mismatches": total_mismatches,
        "all_exact_sha256_matched": all_exact_sha256_matched,
        "median_python_us": median_python_us,
        "median_rust_us": median_rust_us,
        "speedup_ratio": speedup_ratio,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _parse_rust_joint_block_shadow(
    raw: Any,
    *,
    blocks_evaluated: int,
    label: str,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    if raw.get("mode") != "shadow":
        raise ValueError(f"{label}.mode must be 'shadow'")
    _require_locked_non_authority(raw, label)

    blocks_compared = _reth_req_nonneg_int(raw, "blocks_compared", label)
    if blocks_compared > blocks_evaluated:
        raise ValueError(f"{label}.blocks_compared exceeds blocks_evaluated")
    blocks_all_exact = _reth_req_nonneg_int(raw, "blocks_all_exact", label)
    if blocks_all_exact > blocks_compared:
        raise ValueError(f"{label}.blocks_all_exact exceeds blocks_compared")
    expected_mismatched = blocks_compared - blocks_all_exact
    blocks_mismatched = _reth_req_nonneg_int(raw, "blocks_mismatched", label)
    if blocks_mismatched != expected_mismatched:
        raise ValueError(f"{label}.blocks_mismatched conflicts with blocks_compared")

    total_direct_pools_compared = _reth_req_nonneg_int(raw, "total_direct_pools_compared", label)
    total_two_hop_rungs_compared = _reth_req_nonneg_int(raw, "total_two_hop_rungs_compared", label)
    total_stress_regimes_compared = _reth_req_nonneg_int(
        raw, "total_stress_regimes_compared", label
    )
    total_crossovers_compared = _reth_req_nonneg_int(raw, "total_crossovers_compared", label)
    if blocks_compared == 0 and any(
        val != 0
        for val in (
            total_direct_pools_compared,
            total_two_hop_rungs_compared,
            total_stress_regimes_compared,
            total_crossovers_compared,
        )
    ):
        raise ValueError(f"{label} comparison counts must be 0 when blocks_compared=0")

    total_mismatches = _reth_req_nonneg_int(raw, "total_mismatches", label)
    if (blocks_mismatched > 0) != (total_mismatches > 0):
        raise ValueError(f"{label}.total_mismatches conflicts with blocks_mismatched")
    if total_mismatches < blocks_mismatched:
        raise ValueError(f"{label}.total_mismatches is below blocks_mismatched")

    all_exact_matched = _reth_req_bool(raw, "all_exact_matched", label)
    expected_all = blocks_compared > 0 and blocks_mismatched == 0 and total_mismatches == 0
    if all_exact_matched is not expected_all:
        raise ValueError(f"{label}.all_exact_matched conflicts with parity counts")

    median_python_us = _reth_req_nonneg_int(raw, "median_python_us", label)
    median_rust_us = _reth_req_nonneg_int(raw, "median_rust_us", label)
    total_python_us = _reth_req_nonneg_int(raw, "total_python_us", label)
    total_rust_us = _reth_req_nonneg_int(raw, "total_rust_us", label)
    if blocks_compared == 0 and any(
        val != 0 for val in (median_python_us, median_rust_us, total_python_us, total_rust_us)
    ):
        raise ValueError(f"{label} timings must be 0 when blocks_compared=0")
    if median_python_us > total_python_us or median_rust_us > total_rust_us:
        raise ValueError(f"{label} median latency exceeds total latency")

    speedup_ratio = _parse_opt_int_speedup_ratio(raw.get("speedup_ratio"), f"{label}.speedup_ratio")
    if total_rust_us == 0:
        if speedup_ratio is not None:
            raise ValueError(f"{label}.speedup_ratio must be null when total_rust_us=0")
    else:
        if speedup_ratio is None:
            raise ValueError(f"{label}.speedup_ratio must be present when total_rust_us>0")
        if total_python_us > 0 and speedup_ratio["numerator"] < 1:
            raise ValueError(f"{label}.speedup_ratio.numerator must be >= 1 when total_python_us>0")
        if total_python_us == 0 and speedup_ratio["numerator"] != 0:
            raise ValueError(f"{label}.speedup_ratio.numerator must be 0 when total_python_us=0")

    return {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_all_exact": blocks_all_exact,
        "blocks_mismatched": blocks_mismatched,
        "total_direct_pools_compared": total_direct_pools_compared,
        "total_two_hop_rungs_compared": total_two_hop_rungs_compared,
        "total_stress_regimes_compared": total_stress_regimes_compared,
        "total_crossovers_compared": total_crossovers_compared,
        "total_mismatches": total_mismatches,
        "all_exact_matched": all_exact_matched,
        "median_python_us": median_python_us,
        "median_rust_us": median_rust_us,
        "total_python_us": total_python_us,
        "total_rust_us": total_rust_us,
        "speedup_ratio": speedup_ratio,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _parse_rust_joint_verdict_shadow(
    raw: Any,
    *,
    blocks_evaluated: int,
    label: str,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    if raw.get("mode") != "shadow":
        raise ValueError(f"{label}.mode must be 'shadow'")
    _require_locked_non_authority(raw, label)

    blocks_compared = _reth_req_nonneg_int(raw, "blocks_compared", label)
    if blocks_compared > blocks_evaluated:
        raise ValueError(f"{label}.blocks_compared exceeds blocks_evaluated")
    blocks_all_exact = _reth_req_nonneg_int(raw, "blocks_all_exact", label)
    if blocks_all_exact > blocks_compared:
        raise ValueError(f"{label}.blocks_all_exact exceeds blocks_compared")
    expected_mismatched = blocks_compared - blocks_all_exact
    blocks_mismatched = _reth_req_nonneg_int(raw, "blocks_mismatched", label)
    if blocks_mismatched != expected_mismatched:
        raise ValueError(f"{label}.blocks_mismatched conflicts with blocks_compared")

    total_stress_verdicts_compared = _reth_req_nonneg_int(
        raw, "total_stress_verdicts_compared", label
    )
    total_crossovers_compared = _reth_req_nonneg_int(raw, "total_crossovers_compared", label)
    if blocks_compared == 0 and (
        total_stress_verdicts_compared != 0 or total_crossovers_compared != 0
    ):
        raise ValueError(f"{label} comparison counts must be 0 when blocks_compared=0")

    total_mismatches = _reth_req_nonneg_int(raw, "total_mismatches", label)
    if (blocks_mismatched > 0) != (total_mismatches > 0):
        raise ValueError(f"{label}.total_mismatches conflicts with blocks_mismatched")
    if total_mismatches < blocks_mismatched:
        raise ValueError(f"{label}.total_mismatches is below blocks_mismatched")

    all_exact_matched = _reth_req_bool(raw, "all_exact_matched", label)
    expected_all = blocks_compared > 0 and blocks_mismatched == 0 and total_mismatches == 0
    if all_exact_matched is not expected_all:
        raise ValueError(f"{label}.all_exact_matched conflicts with parity counts")

    median_python_us = _reth_req_nonneg_int(raw, "median_python_us", label)
    median_rust_us = _reth_req_nonneg_int(raw, "median_rust_us", label)
    total_python_us = _reth_req_nonneg_int(raw, "total_python_us", label)
    total_rust_us = _reth_req_nonneg_int(raw, "total_rust_us", label)
    if blocks_compared == 0 and any(
        val != 0 for val in (median_python_us, median_rust_us, total_python_us, total_rust_us)
    ):
        raise ValueError(f"{label} timings must be 0 when blocks_compared=0")
    if median_python_us > total_python_us or median_rust_us > total_rust_us:
        raise ValueError(f"{label} median latency exceeds total latency")

    speedup_ratio = _parse_opt_int_speedup_ratio(raw.get("speedup_ratio"), f"{label}.speedup_ratio")
    if total_rust_us == 0:
        if speedup_ratio is not None:
            raise ValueError(f"{label}.speedup_ratio must be null when total_rust_us=0")
    else:
        if speedup_ratio is None:
            raise ValueError(f"{label}.speedup_ratio must be present when total_rust_us>0")
        if total_python_us > 0 and speedup_ratio["numerator"] < 1:
            raise ValueError(f"{label}.speedup_ratio.numerator must be >= 1 when total_python_us>0")
        if total_python_us == 0 and speedup_ratio["numerator"] != 0:
            raise ValueError(f"{label}.speedup_ratio.numerator must be 0 when total_python_us=0")

    return {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_all_exact": blocks_all_exact,
        "blocks_mismatched": blocks_mismatched,
        "total_stress_verdicts_compared": total_stress_verdicts_compared,
        "total_crossovers_compared": total_crossovers_compared,
        "total_mismatches": total_mismatches,
        "all_exact_matched": all_exact_matched,
        "median_python_us": median_python_us,
        "median_rust_us": median_rust_us,
        "total_python_us": total_python_us,
        "total_rust_us": total_rust_us,
        "speedup_ratio": speedup_ratio,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _parse_rust_size_sweep_shadow(
    raw: Any,
    *,
    blocks_evaluated: int,
    label: str,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    if raw.get("mode") != "shadow":
        raise ValueError(f"{label}.mode must be 'shadow'")
    _require_locked_non_authority(raw, label)

    blocks_compared = _reth_req_nonneg_int(raw, "blocks_compared", label)
    if blocks_compared > blocks_evaluated:
        raise ValueError(f"{label}.blocks_compared exceeds blocks_evaluated")
    blocks_all_exact = _reth_req_nonneg_int(raw, "blocks_all_exact", label)
    if blocks_all_exact > blocks_compared:
        raise ValueError(f"{label}.blocks_all_exact exceeds blocks_compared")
    expected_mismatched = blocks_compared - blocks_all_exact
    blocks_mismatched = _reth_req_nonneg_int(raw, "blocks_mismatched", label)
    if blocks_mismatched != expected_mismatched:
        raise ValueError(f"{label}.blocks_mismatched conflicts with blocks_compared")

    total_sizes_compared = _reth_req_nonneg_int(raw, "total_sizes_compared", label)
    total_mismatches = _reth_req_nonneg_int(raw, "total_mismatches", label)
    if (blocks_mismatched > 0) != (total_mismatches > 0):
        raise ValueError(f"{label}.total_mismatches conflicts with blocks_mismatched")
    if total_mismatches < blocks_mismatched:
        raise ValueError(f"{label}.total_mismatches is below blocks_mismatched")

    all_exact_matched = _reth_req_bool(raw, "all_exact_matched", label)
    expected_all = blocks_compared > 0 and blocks_mismatched == 0 and total_mismatches == 0
    if all_exact_matched is not expected_all:
        raise ValueError(f"{label}.all_exact_matched conflicts with parity counts")

    raw_wins = raw.get("optimal_route_win_counts")
    if not isinstance(raw_wins, dict) or set(raw_wins) != _SIZE_SWEEP_OPTIMAL_ROUTE_KEYS:
        raise ValueError(
            f"{label}.optimal_route_win_counts must carry exact keys "
            f"{sorted(_SIZE_SWEEP_OPTIMAL_ROUTE_KEYS)!r}"
        )
    optimal_route_win_counts: dict[str, int] = {}
    for route_key in sorted(_SIZE_SWEEP_OPTIMAL_ROUTE_KEYS):
        optimal_route_win_counts[route_key] = _reth_req_nonneg_int(
            raw_wins, route_key, f"{label}.optimal_route_win_counts"
        )
    if sum(optimal_route_win_counts.values()) != blocks_compared:
        raise ValueError(f"{label}.optimal_route_win_counts sum disagrees with blocks_compared")

    optimal_size_beats_fixed_probe_blocks = _reth_req_nonneg_int(
        raw, "optimal_size_beats_fixed_probe_blocks", label
    )
    if optimal_size_beats_fixed_probe_blocks > blocks_compared:
        raise ValueError(f"{label}.optimal_size_beats_fixed_probe_blocks exceeds blocks_compared")
    eip4895_predicted_sizes_injected = _reth_req_nonneg_int(
        raw, "eip4895_predicted_sizes_injected", label
    )

    median_python_us = _reth_req_nonneg_int(raw, "median_python_us", label)
    median_rust_us = _reth_req_nonneg_int(raw, "median_rust_us", label)
    total_python_us = _reth_req_nonneg_int(raw, "total_python_us", label)
    total_rust_us = _reth_req_nonneg_int(raw, "total_rust_us", label)
    if blocks_compared == 0 and any(
        val != 0
        for val in (
            total_sizes_compared,
            optimal_size_beats_fixed_probe_blocks,
            eip4895_predicted_sizes_injected,
            median_python_us,
            median_rust_us,
            total_python_us,
            total_rust_us,
        )
    ):
        raise ValueError(f"{label} counts and timings must be 0 when blocks_compared=0")
    if median_python_us > total_python_us or median_rust_us > total_rust_us:
        raise ValueError(f"{label} median latency exceeds total latency")

    speedup_ratio = _parse_opt_int_speedup_ratio(raw.get("speedup_ratio"), f"{label}.speedup_ratio")
    if total_rust_us == 0:
        if speedup_ratio is not None:
            raise ValueError(f"{label}.speedup_ratio must be null when total_rust_us=0")
    else:
        if speedup_ratio is None:
            raise ValueError(f"{label}.speedup_ratio must be present when total_rust_us>0")
        expected_ratio = Fraction(total_python_us, total_rust_us)
        if (
            math.gcd(speedup_ratio["numerator"], speedup_ratio["denominator"]) != 1
            or speedup_ratio["numerator"] != expected_ratio.numerator
            or speedup_ratio["denominator"] != expected_ratio.denominator
        ):
            raise ValueError(
                f"{label}.speedup_ratio must be the exact reduced fraction "
                "total_python_us / total_rust_us"
            )

    out: dict[str, Any] = {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_all_exact": blocks_all_exact,
        "blocks_mismatched": blocks_mismatched,
        "total_sizes_compared": total_sizes_compared,
        "total_mismatches": total_mismatches,
        "all_exact_matched": all_exact_matched,
        "optimal_route_win_counts": optimal_route_win_counts,
        "optimal_size_beats_fixed_probe_blocks": optimal_size_beats_fixed_probe_blocks,
        "eip4895_predicted_sizes_injected": eip4895_predicted_sizes_injected,
        "median_rust_us": median_rust_us,
        "median_python_us": median_python_us,
        "total_rust_us": total_rust_us,
        "total_python_us": total_python_us,
        "speedup_ratio": speedup_ratio,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    present_cap_keys = _SIZE_SWEEP_CAPACITY_KEYS.intersection(raw.keys())
    if present_cap_keys:
        if present_cap_keys != _SIZE_SWEEP_CAPACITY_KEYS:
            missing_cap = sorted(_SIZE_SWEEP_CAPACITY_KEYS - present_cap_keys)
            raise ValueError(f"{label} carries partial capacity fields; missing {missing_cap!r}")
        capacity_mode = raw.get("capacity_mode")
        if (
            type(capacity_mode) is not str
            or capacity_mode not in _SIZE_SWEEP_BOUNDED_CAPACITY_MODES
        ):
            raise ValueError(
                f"{label}.capacity_mode must be in "
                f"{sorted(_SIZE_SWEEP_BOUNDED_CAPACITY_MODES)!r}, got {capacity_mode!r}"
            )
        blocks_capacity_exhausted = _reth_req_nonneg_int(raw, "blocks_capacity_exhausted", label)
        blocks_unbounded_would_revert = _reth_req_nonneg_int(
            raw, "blocks_unbounded_would_revert", label
        )
        capacity_cap_sizes_injected = _reth_req_nonneg_int(
            raw, "capacity_cap_sizes_injected", label
        )
        total_sizes_filtered_by_capacity = _reth_req_nonneg_int(
            raw, "total_sizes_filtered_by_capacity", label
        )
        if blocks_capacity_exhausted > blocks_compared:
            raise ValueError(f"{label}.blocks_capacity_exhausted exceeds blocks_compared")
        if blocks_unbounded_would_revert > blocks_compared:
            raise ValueError(f"{label}.blocks_unbounded_would_revert exceeds blocks_compared")
        if blocks_capacity_exhausted > blocks_unbounded_would_revert:
            raise ValueError(
                f"{label}.blocks_capacity_exhausted exceeds blocks_unbounded_would_revert"
            )
        if blocks_capacity_exhausted > optimal_route_win_counts["none"]:
            raise ValueError(
                f"{label}.blocks_capacity_exhausted exceeds optimal_route_win_counts['none']"
            )
        if capacity_cap_sizes_injected > blocks_compared:
            raise ValueError(f"{label}.capacity_cap_sizes_injected exceeds blocks_compared")
        if total_sizes_filtered_by_capacity > total_sizes_compared:
            raise ValueError(
                f"{label}.total_sizes_filtered_by_capacity exceeds total_sizes_compared"
            )
        if total_sizes_filtered_by_capacity < blocks_unbounded_would_revert:
            raise ValueError(
                f"{label}.total_sizes_filtered_by_capacity is below blocks_unbounded_would_revert"
            )
        out["capacity_mode"] = capacity_mode
        out["blocks_capacity_exhausted"] = blocks_capacity_exhausted
        out["blocks_unbounded_would_revert"] = blocks_unbounded_would_revert
        out["capacity_cap_sizes_injected"] = capacity_cap_sizes_injected
        out["total_sizes_filtered_by_capacity"] = total_sizes_filtered_by_capacity
    return out


def _extract_route_arbiter_rust_parity(
    doc: dict[str, Any],
    *,
    blocks_evaluated: int,
) -> dict[str, Any] | None:
    raw_direct = doc.get("rust_direct_shadow")
    raw_two_hop = doc.get("rust_two_hop_shadow")
    raw_arbiter = doc.get("rust_arbiter_shadow")
    raw_joint_block = doc.get("rust_joint_block_shadow")
    top_joint_verdict = doc.get("rust_joint_verdict_shadow")
    top_size_sweep = doc.get("rust_size_sweep_shadow")
    raw_summary = doc.get("summary")
    if raw_summary is not None and not isinstance(raw_summary, dict):
        raise ValueError("route_arbiter.summary must be a JSON object")
    summary_joint_verdict = (
        raw_summary.get("rust_joint_verdict_shadow") if isinstance(raw_summary, dict) else None
    )
    if top_joint_verdict is not None and summary_joint_verdict is not None:
        if canonical_json(top_joint_verdict) != canonical_json(summary_joint_verdict):
            raise ValueError(
                "route_arbiter.rust_joint_verdict_shadow disagrees with "
                "summary.rust_joint_verdict_shadow"
            )
        raw_joint_verdict = top_joint_verdict
    elif top_joint_verdict is not None:
        raw_joint_verdict = top_joint_verdict
    else:
        raw_joint_verdict = summary_joint_verdict
    summary_size_sweep = (
        raw_summary.get("rust_size_sweep_shadow") if isinstance(raw_summary, dict) else None
    )
    if top_size_sweep is not None and summary_size_sweep is not None:
        if canonical_json(top_size_sweep) != canonical_json(summary_size_sweep):
            raise ValueError(
                "route_arbiter.rust_size_sweep_shadow disagrees with summary.rust_size_sweep_shadow"
            )
        raw_size_sweep = top_size_sweep
    elif top_size_sweep is not None:
        raw_size_sweep = top_size_sweep
    else:
        raw_size_sweep = summary_size_sweep
    if (
        raw_direct is None
        and raw_two_hop is None
        and raw_arbiter is None
        and raw_joint_block is None
        and raw_joint_verdict is None
        and raw_size_sweep is None
    ):
        return None
    direct = (
        _parse_rust_direct_shadow(
            raw_direct,
            blocks_evaluated=blocks_evaluated,
            label="route_arbiter.rust_direct_shadow",
        )
        if raw_direct is not None
        else None
    )
    two_hop = (
        _parse_rust_two_hop_shadow(
            raw_two_hop,
            blocks_evaluated=blocks_evaluated,
            label="route_arbiter.rust_two_hop_shadow",
        )
        if raw_two_hop is not None
        else None
    )
    arbiter = (
        _parse_rust_arbiter_shadow(
            raw_arbiter,
            blocks_evaluated=blocks_evaluated,
            label="route_arbiter.rust_arbiter_shadow",
        )
        if raw_arbiter is not None
        else None
    )
    joint_block = (
        _parse_rust_joint_block_shadow(
            raw_joint_block,
            blocks_evaluated=blocks_evaluated,
            label="route_arbiter.rust_joint_block_shadow",
        )
        if raw_joint_block is not None
        else None
    )
    joint_verdict = (
        _parse_rust_joint_verdict_shadow(
            raw_joint_verdict,
            blocks_evaluated=blocks_evaluated,
            label="route_arbiter.rust_joint_verdict_shadow",
        )
        if raw_joint_verdict is not None
        else None
    )
    size_sweep = (
        _parse_rust_size_sweep_shadow(
            raw_size_sweep,
            blocks_evaluated=blocks_evaluated,
            label="route_arbiter.rust_size_sweep_shadow",
        )
        if raw_size_sweep is not None
        else None
    )
    all_matched = (
        (direct["all_zero_wei_matched"] if direct is not None else True)
        and (two_hop["all_zero_wei_matched"] if two_hop is not None else True)
        and (arbiter["all_exact_sha256_matched"] if arbiter is not None else True)
        and (joint_block["all_exact_matched"] if joint_block is not None else True)
        and (joint_verdict["all_exact_matched"] if joint_verdict is not None else True)
        and (size_sweep["all_exact_matched"] if size_sweep is not None else True)
    )
    total_mismatches = (
        (direct["total_mismatches"] if direct is not None else 0)
        + (two_hop["total_mismatches"] if two_hop is not None else 0)
        + (arbiter["total_mismatches"] if arbiter is not None else 0)
        + (joint_block["total_mismatches"] if joint_block is not None else 0)
        + (joint_verdict["total_mismatches"] if joint_verdict is not None else 0)
        + (size_sweep["total_mismatches"] if size_sweep is not None else 0)
    )
    out: dict[str, Any] = {
        "mode": "shadow",
        "two_hop": two_hop,
        "arbiter": arbiter,
        "all_matched": all_matched,
        "total_mismatches": total_mismatches,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    if direct is not None:
        out["direct"] = direct
    if joint_block is not None:
        out["joint_block"] = joint_block
    if joint_verdict is not None:
        out["joint_verdict"] = joint_verdict
    if size_sweep is not None:
        out["size_sweep"] = size_sweep
    return out


def _extract_lifecycle_rust_parity(
    raw: Any,
    *,
    model_sha256: str,
    pool_count: int,
    min_observations: int,
) -> dict[str, Any] | None:
    if raw is None:
        return None
    label = "opportunity_lifecycle.rust_lifecycle_shadow"
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    if raw.get("mode") != "shadow":
        raise ValueError(f"{label}.mode must be 'shadow'")
    _require_locked_non_authority(raw, label)

    python_model_sha256 = _reth_req_sha256(raw, "python_model_sha256", label)
    if python_model_sha256 != model_sha256:
        raise ValueError(f"{label}.python_model_sha256 conflicts with lifecycle_model.model_sha256")
    raw_rust_sha = raw.get("rust_model_sha256")
    rust_model_sha256: str | None = (
        None
        if raw_rust_sha is None
        else _validate_clean_nonempty_str(raw_rust_sha, f"{label}.rust_model_sha256")
    )

    exact_model_sha256_matched = _reth_req_bool(raw, "exact_model_sha256_matched", label)
    if exact_model_sha256_matched and (
        rust_model_sha256 is None
        or _SHA256_RE.fullmatch(rust_model_sha256) is None
        or rust_model_sha256 != python_model_sha256
    ):
        raise ValueError(f"{label}.exact_model_sha256_matched conflicts with model digests")
    exact_dict_matched = _reth_req_bool(raw, "exact_dict_matched", label)
    if exact_dict_matched and not exact_model_sha256_matched:
        raise ValueError(
            f"{label}.exact_dict_matched cannot be true when exact_model_sha256_matched is false"
        )

    observations_count = _reth_req_nonneg_int(raw, "observations_count", label)
    if observations_count < min_observations:
        raise ValueError(f"{label}.observations_count is below observed pool count sum")
    rust_pool_count = _reth_req_nonneg_int(raw, "pool_count", label)
    if rust_pool_count != pool_count:
        raise ValueError(f"{label}.pool_count conflicts with lifecycle_model.pool_count")

    python_lifecycle_us = _reth_req_nonneg_int(raw, "python_lifecycle_us", label)
    rust_lifecycle_us = _reth_req_nonneg_int(raw, "rust_lifecycle_us", label)
    speedup_ratio = _parse_opt_int_speedup_ratio(raw.get("speedup_ratio"), f"{label}.speedup_ratio")

    mismatches_count = _reth_req_nonneg_int(raw, "mismatches_count", label)
    all_matched = exact_model_sha256_matched and exact_dict_matched
    if all_matched and mismatches_count != 0:
        raise ValueError(f"{label}.mismatches_count must be 0 when parity matched")
    if not all_matched and mismatches_count == 0:
        raise ValueError(f"{label}.mismatches_count must be >= 1 when parity diverged")

    return {
        "mode": "shadow",
        "exact_model_sha256_matched": exact_model_sha256_matched,
        "exact_dict_matched": exact_dict_matched,
        "python_model_sha256": python_model_sha256,
        "rust_model_sha256": rust_model_sha256,
        "observations_count": observations_count,
        "pool_count": rust_pool_count,
        "python_lifecycle_us": python_lifecycle_us,
        "rust_lifecycle_us": rust_lifecycle_us,
        "speedup_ratio": speedup_ratio,
        "mismatches_count": mismatches_count,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _validate_clean_nonempty_str(value: Any, label: str) -> str:
    if (
        type(value) is not str
        or not value
        or value != value.strip()
        or any(ord(ch) < 32 for ch in value)
    ):
        raise ValueError(f"{label} must be a non-empty printable string")
    return value


def _reth_opt_bps_int(section: dict[str, Any], key: str, label: str) -> int | None:
    if key not in section or section[key] is None:
        return None
    val = section[key]
    if type(val) is not int or val < 0 or val > _LIFECYCLE_BPS_DENOM:
        raise ValueError(f"{label}.{key} must be a strict int in 0..{_LIFECYCLE_BPS_DENOM}")
    return val


def _reth_req_bps_int(section: dict[str, Any], key: str, label: str) -> int:
    val = section.get(key)
    if type(val) is not int or val < 0 or val > _LIFECYCLE_BPS_DENOM:
        raise ValueError(f"{label}.{key} must be a strict int in 0..{_LIFECYCLE_BPS_DENOM}")
    return val


def _ingest_opportunity_lifecycle(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(
        path, hash_key="report_sha256", label="opportunity lifecycle"
    )
    _require_nested_non_authority(doc, "opportunity lifecycle", require_direct_gate_false=True)
    if doc.get("schema") != _OPPORTUNITY_LIFECYCLE_REPORT_SCHEMA:
        raise ValueError(
            f"opportunity lifecycle schema must be {_OPPORTUNITY_LIFECYCLE_REPORT_SCHEMA!r}"
        )
    if doc.get("counts_toward_direct_5bps_gate") is not False:
        raise ValueError("opportunity lifecycle counts_toward_direct_5bps_gate must be false")
    if doc.get("promotion_evaluated") is not False:
        raise ValueError("opportunity lifecycle promotion_evaluated must be false")
    requests_used = _reth_req_nonneg_int(doc, "requests_used", "opportunity_lifecycle")
    if requests_used != 0:
        raise ValueError("opportunity lifecycle requests_used must be 0")

    merged_blocks_count = _reth_req_nonneg_int(doc, "merged_blocks_count", "opportunity_lifecycle")
    lifecycle_model = doc.get("lifecycle_model")
    if not isinstance(lifecycle_model, dict):
        raise ValueError("opportunity lifecycle lifecycle_model must be a JSON object")
    if lifecycle_model.get("schema") != _OPPORTUNITY_LIFECYCLE_MODEL_SCHEMA:
        raise ValueError(
            "opportunity lifecycle lifecycle_model.schema must be "
            f"{_OPPORTUNITY_LIFECYCLE_MODEL_SCHEMA!r}"
        )
    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        if lifecycle_model.get(flag) is not False:
            raise ValueError(f"opportunity lifecycle lifecycle_model.{flag} must be false")
    if not verify_lifecycle_model_seal(lifecycle_model):
        raise ValueError("opportunity lifecycle lifecycle_model.model_sha256 verification failed")
    model_sha256 = lifecycle_model.get("model_sha256")
    if type(model_sha256) is not str or _SHA256_RE.fullmatch(model_sha256) is None:
        raise ValueError("opportunity lifecycle lifecycle_model.model_sha256 invalid")

    pool_count = _reth_req_nonneg_int(
        lifecycle_model, "pool_count", "opportunity_lifecycle.lifecycle_model"
    )
    raw_tier_counts = lifecycle_model.get("tier_counts")
    if (
        not isinstance(raw_tier_counts, dict)
        or set(raw_tier_counts) != _LIFECYCLE_SCHEDULING_TIER_SET
    ):
        raise ValueError(
            "opportunity lifecycle lifecycle_model.tier_counts must carry exact scheduling tiers"
        )
    tier_counts: dict[str, int] = {
        tier: _reth_req_nonneg_int(
            raw_tier_counts, tier, "opportunity_lifecycle.lifecycle_model.tier_counts"
        )
        for tier in _LIFECYCLE_SCHEDULING_TIERS
    }
    if sum(tier_counts.values()) != pool_count:
        raise ValueError("opportunity lifecycle tier_counts sum disagrees with pool_count")

    raw_pools = lifecycle_model.get("pools")
    if not isinstance(raw_pools, dict):
        raise ValueError("opportunity lifecycle lifecycle_model.pools must be a JSON object")
    if len(raw_pools) != pool_count:
        raise ValueError("opportunity lifecycle pools count disagrees with pool_count")

    pools_summary: dict[str, dict[str, Any]] = {}
    counted_tiers: dict[str, int] = dict.fromkeys(_LIFECYCLE_SCHEDULING_TIERS, 0)
    for pool_id, profile in sorted(raw_pools.items()):
        clean_pool_id = _validate_clean_nonempty_str(pool_id, "opportunity_lifecycle.pools key")
        if not isinstance(profile, dict):
            raise ValueError(
                f"opportunity lifecycle lifecycle_model.pools[{clean_pool_id!r}] must be an object"
            )
        p_label = f"opportunity_lifecycle.pools[{clean_pool_id}]"
        if "pool_id" in profile and profile["pool_id"] != clean_pool_id:
            raise ValueError(f"{p_label}.pool_id mismatch")
        venue = _validate_clean_nonempty_str(profile.get("venue"), f"{p_label}.venue")
        observations_count = _reth_req_nonneg_int(profile, "observations_count", p_label)
        if observations_count < 1:
            raise ValueError(f"{p_label}.observations_count must be >= 1")
        if observations_count > merged_blocks_count:
            raise ValueError(f"{p_label}.observations_count exceeds merged_blocks_count")
        scheduling_tier = profile.get("scheduling_tier")
        if (
            type(scheduling_tier) is not str
            or scheduling_tier not in _LIFECYCLE_SCHEDULING_TIER_SET
        ):
            raise ValueError(f"{p_label}.scheduling_tier invalid")
        counted_tiers[scheduling_tier] += 1

        price_change_rate_bps = _reth_opt_bps_int(profile, "price_change_rate_bps", p_label)
        liquidity_change_rate_bps = _reth_opt_bps_int(profile, "liquidity_change_rate_bps", p_label)
        burn_competition_rate_bps = _reth_req_bps_int(profile, "burn_competition_rate_bps", p_label)
        lag1_survival_net_rate_bps = _reth_opt_bps_int(
            profile, "lag1_survival_net_rate_bps", p_label
        )

        raw_lag_metrics = profile.get("lag_metrics")
        if not isinstance(raw_lag_metrics, dict):
            raise ValueError(f"{p_label}.lag_metrics must be a JSON object")
        if "1" in raw_lag_metrics:
            lag1_entry = raw_lag_metrics["1"]
            if not isinstance(lag1_entry, dict):
                raise ValueError(f"{p_label}.lag_metrics['1'] must be a JSON object")
            lag1_metric_bps = _reth_opt_bps_int(
                lag1_entry, "survival_net_rate_bps", f"{p_label}.lag_metrics['1']"
            )
            if lag1_metric_bps != lag1_survival_net_rate_bps:
                raise ValueError(
                    f"{p_label}.lag1_survival_net_rate_bps conflicts with lag_metrics['1']"
                )

        lag5_survival_net_rate_bps: int | None = None
        if "5" in raw_lag_metrics:
            lag5_entry = raw_lag_metrics["5"]
            if not isinstance(lag5_entry, dict):
                raise ValueError(f"{p_label}.lag_metrics['5'] must be a JSON object")
            lag5_survival_net_rate_bps = _reth_opt_bps_int(
                lag5_entry, "survival_net_rate_bps", f"{p_label}.lag_metrics['5']"
            )

        pools_summary[clean_pool_id] = {
            "venue": venue,
            "observations_count": observations_count,
            "scheduling_tier": scheduling_tier,
            "price_change_rate_bps": price_change_rate_bps,
            "liquidity_change_rate_bps": liquidity_change_rate_bps,
            "burn_competition_rate_bps": burn_competition_rate_bps,
            "lag1_survival_net_rate_bps": lag1_survival_net_rate_bps,
            "lag5_survival_net_rate_bps": lag5_survival_net_rate_bps,
        }

    if counted_tiers != tier_counts:
        raise ValueError("opportunity lifecycle tier_counts disagrees with pools")

    ev_comparison = doc.get("fast_vs_slow_ev_comparison")
    if not isinstance(ev_comparison, dict):
        raise ValueError("opportunity lifecycle fast_vs_slow_ev_comparison must be a JSON object")
    slow_to_fast_flips = _reth_req_nonneg_int(
        ev_comparison, "slow_to_fast_flips", "opportunity_lifecycle.fast_vs_slow_ev_comparison"
    )
    blocks_evaluated = _reth_opt_nonneg_int(
        ev_comparison, "blocks_evaluated", "opportunity_lifecycle.fast_vs_slow_ev_comparison"
    )
    if blocks_evaluated is not None and (
        blocks_evaluated > merged_blocks_count or slow_to_fast_flips > blocks_evaluated
    ):
        raise ValueError("opportunity lifecycle fast_vs_slow_ev_comparison counts out of bounds")
    if slow_to_fast_flips > merged_blocks_count:
        raise ValueError("opportunity lifecycle slow_to_fast_flips exceeds merged_blocks_count")

    min_observations = sum(item["observations_count"] for item in pools_summary.values())
    rust_parity = _extract_lifecycle_rust_parity(
        doc.get("rust_lifecycle_shadow"),
        model_sha256=model_sha256,
        pool_count=pool_count,
        min_observations=min_observations,
    )

    out: dict[str, Any] = {
        "available": True,
        "schema": _OPPORTUNITY_LIFECYCLE_REPORT_SCHEMA,
        "report_sha256": doc["report_sha256"],
        "model_sha256": model_sha256,
        "merged_blocks_count": merged_blocks_count,
        "pool_count": pool_count,
        "tier_counts": tier_counts,
        "slow_to_fast_flips": slow_to_fast_flips,
        "pools_summary": pools_summary,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    if rust_parity is not None:
        out["rust_parity"] = rust_parity
    return out


def _validate_attribution_route_counts(
    raw: Any,
    *,
    expected_total: int,
    label: str,
) -> dict[str, int]:
    if not isinstance(raw, dict) or set(raw) != _ATTRIBUTION_ROUTE_CLASS_SET:
        raise ValueError(f"{label} must carry exact 5 route classes")
    counts = {rc: _reth_req_nonneg_int(raw, rc, label) for rc in _ATTRIBUTION_ROUTE_CLASSES}
    if sum(counts.values()) != expected_total:
        raise ValueError(f"{label} sum disagrees with total receipts ({expected_total})")
    return counts


def _validate_attribution_share_bps(
    raw: Any,
    *,
    counts: dict[str, int],
    total: int,
    label: str,
) -> dict[str, int]:
    if not isinstance(raw, dict) or set(raw) != _ATTRIBUTION_ROUTE_CLASS_SET:
        raise ValueError(f"{label} must carry exact 5 route classes")
    shares: dict[str, int] = {}
    for rc in _ATTRIBUTION_ROUTE_CLASSES:
        bps = _reth_req_bps_int(raw, rc, label)
        expected = (counts[rc] * _LIFECYCLE_BPS_DENOM) // total if total > 0 else 0
        if bps != expected:
            raise ValueError(f"{label}.{rc} ({bps}) disagrees with floor bps ({expected})")
        shares[rc] = bps
    return shares


def _validate_str_nonneg_int_map(raw: Any, label: str) -> dict[str, int]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    out: dict[str, int] = {}
    for key, count in sorted(raw.items()):
        clean_key = _validate_clean_nonempty_str(key, f"{label} key")
        if type(count) is not int or count < 0:
            raise ValueError(f"{label}[{clean_key!r}] must be a non-negative strict integer")
        out[clean_key] = count
    return out


def _validate_attribution_matrix(
    raw: Any,
    *,
    expected_keys: tuple[str, ...],
    expected_key_set: frozenset[str],
    label: str,
    expected_bounds: dict[str, tuple[str, str | None]] | None = None,
) -> tuple[dict[str, dict[str, Any]], int, dict[str, int], int]:
    if not isinstance(raw, dict) or set(raw) != expected_key_set:
        raise ValueError(f"{label} must carry exact bucket keys {list(expected_keys)!r}")
    normalized: dict[str, dict[str, Any]] = {}
    total_receipts_sum = 0
    class_sums: dict[str, int] = dict.fromkeys(_ATTRIBUTION_ROUTE_CLASSES, 0)
    burned_wei_sum = 0
    for bucket_key in expected_keys:
        bucket = raw[bucket_key]
        b_label = f"{label}[{bucket_key}]"
        if not isinstance(bucket, dict):
            raise ValueError(f"{b_label} must be a JSON object")
        min_wei: str | None
        if expected_bounds is not None:
            if "min_wei" not in bucket or "max_wei_exclusive" not in bucket:
                raise ValueError(f"{b_label} must carry min_wei and max_wei_exclusive")
            exp_min, exp_max = expected_bounds[bucket_key]
            min_wei = _reth_req_uint_str(bucket, "min_wei", b_label)
            max_wei = _reth_opt_uint_str(bucket, "max_wei_exclusive", b_label)
            if min_wei != exp_min or max_wei != exp_max:
                raise ValueError(f"{b_label} bucket bounds disagree with canonical regime")
        else:
            min_wei = _reth_opt_uint_str(bucket, "min_wei", b_label)
            max_wei = _reth_opt_uint_str(bucket, "max_wei_exclusive", b_label)
            if min_wei is not None and max_wei is not None and int(max_wei) <= int(min_wei):
                raise ValueError(f"{b_label}.max_wei_exclusive must exceed min_wei")
        total_receipts = _reth_req_nonneg_int(bucket, "total_receipts", b_label)
        rc_counts = _validate_attribution_route_counts(
            bucket.get("route_class_counts"),
            expected_total=total_receipts,
            label=f"{b_label}.route_class_counts",
        )
        rc_shares = _validate_attribution_share_bps(
            bucket.get("route_class_share_bps"),
            counts=rc_counts,
            total=total_receipts,
            label=f"{b_label}.route_class_share_bps",
        )
        burned_wei = _reth_req_uint_str(bucket, "total_reth_burned_wei", b_label)
        if total_receipts == 0 and burned_wei != "0":
            raise ValueError(f"{b_label}.total_reth_burned_wei must be '0' when total_receipts=0")
        total_receipts_sum += total_receipts
        for rc in _ATTRIBUTION_ROUTE_CLASSES:
            class_sums[rc] += rc_counts[rc]
        burned_wei_sum += int(burned_wei)
        entry: dict[str, Any] = {
            "total_receipts": total_receipts,
            "route_class_counts": rc_counts,
            "route_class_share_bps": rc_shares,
            "total_reth_burned_wei": burned_wei,
        }
        if expected_bounds is not None:
            entry = {
                "min_wei": min_wei,
                "max_wei_exclusive": max_wei,
                **entry,
            }
        normalized[bucket_key] = entry
    return normalized, total_receipts_sum, class_sums, burned_wei_sum


def _validate_bidding_channel_matrix(
    raw: Any,
    *,
    route_class_counts: dict[str, int],
    label: str,
) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict) or set(raw) != _ATTRIBUTION_ROUTE_CLASS_SET:
        raise ValueError(f"{label} must carry exact 5 route classes")
    normalized: dict[str, dict[str, Any]] = {}
    for rc in _ATTRIBUTION_ROUTE_CLASSES:
        entry = raw[rc]
        e_label = f"{label}[{rc}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{e_label} must be a JSON object")
        known = _reth_req_nonneg_int(entry, "known_priority_fee_count", e_label)
        unknown = _reth_req_nonneg_int(entry, "unknown_priority_fee_count", e_label)
        zero = _reth_req_nonneg_int(entry, "zero_priority_fee_count", e_label)
        positive = _reth_req_nonneg_int(entry, "positive_priority_fee_count", e_label)
        if known + unknown != route_class_counts[rc]:
            raise ValueError(
                f"{e_label} known+unknown ({known + unknown}) disagrees with route_class_counts"
            )
        if zero + positive != known:
            raise ValueError(f"{e_label} zero+positive ({zero + positive}) disagrees with known")
        zero_bps = _reth_req_bps_int(entry, "zero_priority_share_bps", e_label)
        expected_zero_bps = (zero * _LIFECYCLE_BPS_DENOM) // known if known > 0 else 0
        if zero_bps != expected_zero_bps:
            raise ValueError(
                f"{e_label}.zero_priority_share_bps ({zero_bps}) disagrees with floor bps "
                f"({expected_zero_bps})"
            )
        paid_sum_wei = _reth_req_uint_str(entry, "priority_fee_paid_sum_wei", e_label)
        if positive == 0 and paid_sum_wei != "0":
            raise ValueError(
                f"{e_label}.priority_fee_paid_sum_wei must be '0' when positive count is 0"
            )
        if "median_priority_fee_wei" not in entry:
            raise ValueError(f"{e_label}.median_priority_fee_wei is required")
        raw_median = entry["median_priority_fee_wei"]
        median_priority: int | None
        if known == 0:
            if raw_median is not None:
                raise ValueError(f"{e_label}.median_priority_fee_wei must be null when known=0")
            median_priority = None
        else:
            if type(raw_median) is not int or raw_median < 0:
                raise ValueError(
                    f"{e_label}.median_priority_fee_wei must be a non-negative strict integer"
                )
            median_priority = raw_median
            if positive == 0 and median_priority != 0:
                raise ValueError(
                    f"{e_label}.median_priority_fee_wei must be 0 when positive count is 0"
                )
            if zero == 0 and median_priority == 0:
                raise ValueError(
                    f"{e_label}.median_priority_fee_wei must be > 0 when zero_priority_fee_count=0"
                )
        normalized[rc] = {
            "known_priority_fee_count": known,
            "unknown_priority_fee_count": unknown,
            "zero_priority_fee_count": zero,
            "positive_priority_fee_count": positive,
            "zero_priority_share_bps": zero_bps,
            "priority_fee_paid_sum_wei": paid_sum_wei,
            "median_priority_fee_wei": median_priority,
        }
    return normalized


def _validate_gas_used_by_route_class(
    raw: Any,
    *,
    route_class_counts: dict[str, int],
    label: str,
) -> dict[str, dict[str, int | None]]:
    if not isinstance(raw, dict) or set(raw) != _ATTRIBUTION_ROUTE_CLASS_SET:
        raise ValueError(f"{label} must carry exact 5 route classes")
    normalized: dict[str, dict[str, int | None]] = {}
    for rc in _ATTRIBUTION_ROUTE_CLASSES:
        entry = raw[rc]
        e_label = f"{label}[{rc}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{e_label} must be a JSON object")
        n = _reth_req_nonneg_int(entry, "n", e_label)
        if n != route_class_counts[rc]:
            raise ValueError(f"{e_label}.n ({n}) disagrees with route_class_counts")
        for qkey in _ATTRIBUTION_GAS_QUANTILE_KEYS:
            if qkey not in entry:
                raise ValueError(f"{e_label}.{qkey} is required")
        if n == 0:
            for qkey in _ATTRIBUTION_GAS_QUANTILE_KEYS:
                if entry[qkey] is not None:
                    raise ValueError(f"{e_label}.{qkey} must be null when n=0")
            normalized[rc] = {
                "n": 0,
                "min": None,
                "p25": None,
                "median": None,
                "p75": None,
                "max": None,
            }
        else:
            q_min = _reth_req_nonneg_int(entry, "min", e_label)
            q_p25 = _reth_req_nonneg_int(entry, "p25", e_label)
            q_median = _reth_req_nonneg_int(entry, "median", e_label)
            q_p75 = _reth_req_nonneg_int(entry, "p75", e_label)
            q_max = _reth_req_nonneg_int(entry, "max", e_label)
            if not (q_min <= q_p25 <= q_median <= q_p75 <= q_max):
                raise ValueError(f"{e_label} gas quantiles must satisfy min<=p25<=median<=p75<=max")
            if n == 1 and q_min != q_max:
                raise ValueError(f"{e_label} gas quantiles must all match when n=1")
            normalized[rc] = {
                "n": n,
                "min": q_min,
                "p25": q_p25,
                "median": q_median,
                "p75": q_p75,
                "max": q_max,
            }
    return normalized


def _ingest_reth_campaign_attribution(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(
        path, hash_key="report_sha256", label="reth campaign attribution"
    )
    _require_nested_non_authority(doc, "reth campaign attribution", require_direct_gate_false=True)
    _require_locked_non_authority(doc, "reth campaign attribution")
    if doc.get("schema") != _CAMPAIGN_ATTRIBUTION_SCHEMA:
        raise ValueError(
            f"reth campaign attribution schema must be {_CAMPAIGN_ATTRIBUTION_SCHEMA!r}"
        )
    chain_id = _reth_req_nonneg_int(doc, "chain_id", "reth_campaign_attribution")
    if chain_id != 1:
        raise ValueError("reth campaign attribution chain_id must be 1")
    requests_used = _reth_req_nonneg_int(doc, "requests_used", "reth_campaign_attribution")
    if requests_used != 0:
        raise ValueError("reth campaign attribution requests_used must be 0")

    runs_scanned = _reth_req_nonneg_int(doc, "runs_scanned", "reth_campaign_attribution")
    if runs_scanned < 1:
        raise ValueError("reth campaign attribution runs_scanned must be >= 1")
    raw_logs_verified_runs = _reth_req_nonneg_int(
        doc, "raw_logs_verified_runs", "reth_campaign_attribution"
    )
    if raw_logs_verified_runs > runs_scanned:
        raise ValueError("reth campaign attribution raw_logs_verified_runs exceeds runs_scanned")

    from_block = _reth_opt_nonneg_int(doc, "from_block", "reth_campaign_attribution")
    to_block = _reth_opt_nonneg_int(doc, "to_block", "reth_campaign_attribution")
    if (from_block is None) != (to_block is None):
        raise ValueError("reth campaign attribution from_block and to_block must match nullability")
    if from_block is not None and to_block is not None and to_block < from_block:
        raise ValueError("reth campaign attribution to_block precedes from_block")

    raw_run_digests = doc.get("run_digests")
    if raw_run_digests is not None and (
        not isinstance(raw_run_digests, list)
        or len(raw_run_digests) != runs_scanned
        or not all(isinstance(item, dict) for item in raw_run_digests)
    ):
        raise ValueError("reth campaign attribution run_digests must match runs_scanned")

    summary = doc.get("summary")
    if not isinstance(summary, dict):
        raise ValueError("reth campaign attribution summary must be a JSON object")

    unique_receipts = _reth_req_nonneg_int(
        summary, "unique_receipts", "reth_campaign_attribution.summary"
    )
    conservation_verified_count = _reth_req_nonneg_int(
        summary, "conservation_verified_count", "reth_campaign_attribution.summary"
    )
    if conservation_verified_count > unique_receipts:
        raise ValueError(
            "reth campaign attribution conservation_verified_count exceeds unique_receipts"
        )

    route_class_counts = _validate_attribution_route_counts(
        summary.get("route_class_counts"),
        expected_total=unique_receipts,
        label="reth_campaign_attribution.summary.route_class_counts",
    )
    route_class_share_bps = _validate_attribution_share_bps(
        summary.get("route_class_share_bps"),
        counts=route_class_counts,
        total=unique_receipts,
        label="reth_campaign_attribution.summary.route_class_share_bps",
    )

    raw_rc_burned = summary.get("route_class_reth_burned_wei")
    if not isinstance(raw_rc_burned, dict) or set(raw_rc_burned) != _ATTRIBUTION_ROUTE_CLASS_SET:
        raise ValueError(
            "reth campaign attribution route_class_reth_burned_wei must carry exact 5 route classes"
        )
    route_class_reth_burned_wei = {
        rc: _reth_req_uint_str(
            raw_rc_burned,
            rc,
            "reth_campaign_attribution.summary.route_class_reth_burned_wei",
        )
        for rc in _ATTRIBUTION_ROUTE_CLASSES
    }
    for rc in _ATTRIBUTION_ROUTE_CLASSES:
        if route_class_counts[rc] == 0 and route_class_reth_burned_wei[rc] != "0":
            raise ValueError(
                f"reth campaign attribution route_class_reth_burned_wei.{rc} must be '0' "
                "when route_class_counts is 0"
            )
    total_reth_burned_wei = _reth_req_uint_str(
        summary, "total_reth_burned_wei", "reth_campaign_attribution.summary"
    )
    total_reth_burned_int = int(total_reth_burned_wei)
    if sum(int(v) for v in route_class_reth_burned_wei.values()) != total_reth_burned_int:
        raise ValueError(
            "reth campaign attribution route_class_reth_burned_wei sum disagrees with total"
        )
    total_eth_redeemed_wei = _reth_req_uint_str(
        summary, "total_eth_redeemed_wei", "reth_campaign_attribution.summary"
    )
    if unique_receipts == 0 and total_eth_redeemed_wei != "0":
        raise ValueError(
            "reth campaign attribution total_eth_redeemed_wei must be '0' with 0 receipts"
        )

    direct_pool_counts = _validate_str_nonneg_int_map(
        summary.get("direct_pool_counts"),
        "reth_campaign_attribution.summary.direct_pool_counts",
    )
    wsteth_pool_pair_counts = _validate_str_nonneg_int_map(
        summary.get("wsteth_pool_pair_counts"),
        "reth_campaign_attribution.summary.wsteth_pool_pair_counts",
    )

    (
        base_fee_regime_matrix,
        bf_total,
        bf_class_totals,
        bf_burned_sum,
    ) = _validate_attribution_matrix(
        summary.get("base_fee_regime_matrix"),
        expected_keys=_ATTRIBUTION_BASE_FEE_BUCKETS,
        expected_key_set=_ATTRIBUTION_BASE_FEE_BUCKET_SET,
        label="reth_campaign_attribution.summary.base_fee_regime_matrix",
    )
    if bf_total != unique_receipts:
        raise ValueError(
            "reth campaign attribution base_fee_regime_matrix total disagrees with unique_receipts"
        )
    if bf_class_totals != route_class_counts:
        raise ValueError(
            "reth campaign attribution base_fee_regime_matrix class sums disagree with summary"
        )
    if bf_burned_sum != total_reth_burned_int:
        raise ValueError(
            "reth campaign attribution base_fee_regime_matrix burned wei disagrees with total"
        )

    unknown_burn_size_count = _reth_req_nonneg_int(
        summary, "unknown_burn_size_count", "reth_campaign_attribution.summary"
    )
    if unknown_burn_size_count > unique_receipts:
        raise ValueError(
            "reth campaign attribution unknown_burn_size_count exceeds unique_receipts"
        )

    (
        burn_size_matrix,
        bs_total,
        bs_class_totals,
        bs_burned_sum,
    ) = _validate_attribution_matrix(
        summary.get("burn_size_matrix"),
        expected_keys=_ATTRIBUTION_BURN_SIZE_BUCKETS,
        expected_key_set=_ATTRIBUTION_BURN_SIZE_BUCKET_SET,
        label="reth_campaign_attribution.summary.burn_size_matrix",
    )
    if bs_total != unique_receipts - unknown_burn_size_count:
        raise ValueError(
            "reth campaign attribution burn_size_matrix total disagrees with known-size receipts"
        )
    if any(bs_class_totals[rc] > route_class_counts[rc] for rc in _ATTRIBUTION_ROUTE_CLASSES):
        raise ValueError(
            "reth campaign attribution burn_size_matrix class sum exceeds route_class_counts"
        )
    if bs_burned_sum != total_reth_burned_int:
        raise ValueError(
            "reth campaign attribution burn_size_matrix burned wei disagrees with total"
        )

    raw_top_burners = summary.get("top_burners")
    if not isinstance(raw_top_burners, list) or len(raw_top_burners) > _MAX_ATTRIBUTION_TOP_BURNERS:
        raise ValueError("reth campaign attribution top_burners must be a bounded list")
    if unique_receipts == 0 and raw_top_burners:
        raise ValueError("reth campaign attribution top_burners must be empty with 0 receipts")

    top_burners: list[dict[str, Any]] = []
    seen_burners: set[str] = set()
    burners_receipt_sum = 0
    burners_wei_sum = 0
    for idx, entry in enumerate(raw_top_burners):
        b_label = f"reth_campaign_attribution.summary.top_burners[{idx}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{b_label} must be a JSON object")
        address = _validate_clean_nonempty_str(entry.get("address"), f"{b_label}.address")
        if address in seen_burners:
            raise ValueError(f"{b_label} duplicates burner address {address!r}")
        seen_burners.add(address)
        receipt_count = _reth_req_nonneg_int(entry, "receipt_count", b_label)
        if receipt_count < 1 or receipt_count > unique_receipts:
            raise ValueError(f"{b_label}.receipt_count out of bounds")
        share_bps = _reth_req_bps_int(entry, "share_bps", b_label)
        expected_share = (receipt_count * _LIFECYCLE_BPS_DENOM) // unique_receipts
        if abs(share_bps - expected_share) > 1:
            raise ValueError(f"{b_label}.share_bps conflicts with receipt_count / unique_receipts")
        burned_wei = _reth_req_uint_str(entry, "total_reth_burned_wei", b_label)
        burned_wei_int = int(burned_wei)
        if burned_wei_int > total_reth_burned_int:
            raise ValueError(f"{b_label}.total_reth_burned_wei exceeds total_reth_burned_wei")
        raw_burner_rc = entry.get("route_class_counts")
        burner_rc = (
            _validate_attribution_route_counts(
                raw_burner_rc,
                expected_total=receipt_count,
                label=f"{b_label}.route_class_counts",
            )
            if raw_burner_rc is not None
            else {}
        )
        burners_receipt_sum += receipt_count
        burners_wei_sum += burned_wei_int
        top_burners.append(
            {
                "address": address,
                "receipt_count": receipt_count,
                "share_bps": share_bps,
                "total_reth_burned_wei": burned_wei,
                "route_class_counts": burner_rc,
            }
        )
    if burners_receipt_sum > unique_receipts:
        raise ValueError("reth campaign attribution top_burners receipt sum exceeds total")
    if burners_wei_sum > total_reth_burned_int:
        raise ValueError("reth campaign attribution top_burners burned wei sum exceeds total")

    has_true_bf = "true_base_fee_regime_matrix" in summary
    has_unknown_bf = "unknown_base_fee_count" in summary
    if has_true_bf != has_unknown_bf:
        raise ValueError(
            "reth campaign attribution true_base_fee_regime_matrix and unknown_base_fee_count "
            "must be present together"
        )
    true_base_fee_regime_matrix: dict[str, dict[str, Any]] | None = None
    unknown_base_fee_count: int | None = None
    if has_true_bf:
        unknown_base_fee_count = _reth_req_nonneg_int(
            summary, "unknown_base_fee_count", "reth_campaign_attribution.summary"
        )
        if unknown_base_fee_count > unique_receipts:
            raise ValueError(
                "reth campaign attribution unknown_base_fee_count exceeds unique_receipts"
            )
        (
            true_base_fee_regime_matrix,
            tbf_total,
            tbf_class_totals,
            tbf_burned_sum,
        ) = _validate_attribution_matrix(
            summary.get("true_base_fee_regime_matrix"),
            expected_keys=_ATTRIBUTION_BASE_FEE_BUCKETS,
            expected_key_set=_ATTRIBUTION_BASE_FEE_BUCKET_SET,
            label="reth_campaign_attribution.summary.true_base_fee_regime_matrix",
            expected_bounds=_ATTRIBUTION_BASE_FEE_BOUNDS,
        )
        if tbf_total + unknown_base_fee_count != unique_receipts:
            raise ValueError(
                "reth campaign attribution true_base_fee_regime_matrix + unknown_base_fee_count "
                "disagrees with unique_receipts"
            )
        if unknown_base_fee_count == 0:
            if tbf_class_totals != route_class_counts:
                raise ValueError(
                    "reth campaign attribution true_base_fee_regime_matrix class sums disagree "
                    "with summary"
                )
            if tbf_burned_sum != total_reth_burned_int:
                raise ValueError(
                    "reth campaign attribution true_base_fee_regime_matrix burned wei disagrees "
                    "with total"
                )
        else:
            if any(
                tbf_class_totals[rc] > route_class_counts[rc] for rc in _ATTRIBUTION_ROUTE_CLASSES
            ):
                raise ValueError(
                    "reth campaign attribution true_base_fee_regime_matrix class sum exceeds "
                    "route_class_counts"
                )
            if tbf_burned_sum > total_reth_burned_int:
                raise ValueError(
                    "reth campaign attribution true_base_fee_regime_matrix burned wei exceeds total"
                )

    bidding_channel_matrix: dict[str, dict[str, Any]] | None = None
    if "bidding_channel_matrix" in summary:
        bidding_channel_matrix = _validate_bidding_channel_matrix(
            summary.get("bidding_channel_matrix"),
            route_class_counts=route_class_counts,
            label="reth_campaign_attribution.summary.bidding_channel_matrix",
        )
        if unknown_base_fee_count is not None:
            total_unknown_priority = sum(
                bidding_channel_matrix[rc]["unknown_priority_fee_count"]
                for rc in _ATTRIBUTION_ROUTE_CLASSES
            )
            if total_unknown_priority != unknown_base_fee_count:
                raise ValueError(
                    "reth campaign attribution bidding_channel_matrix unknown_priority_fee_count "
                    "sum disagrees with unknown_base_fee_count"
                )

    gas_used_by_route_class: dict[str, dict[str, int | None]] | None = None
    if "gas_used_by_route_class" in summary:
        gas_used_by_route_class = _validate_gas_used_by_route_class(
            summary.get("gas_used_by_route_class"),
            route_class_counts=route_class_counts,
            label="reth_campaign_attribution.summary.gas_used_by_route_class",
        )

    out: dict[str, Any] = {
        "available": True,
        "schema": _CAMPAIGN_ATTRIBUTION_SCHEMA,
        "report_sha256": doc["report_sha256"],
        "chain_id": 1,
        "requests_used": 0,
        "runs_scanned": runs_scanned,
        "raw_logs_verified_runs": raw_logs_verified_runs,
        "from_block": from_block,
        "to_block": to_block,
        "unique_receipts": unique_receipts,
        "conservation_verified_count": conservation_verified_count,
        "route_class_counts": route_class_counts,
        "route_class_share_bps": route_class_share_bps,
        "route_class_reth_burned_wei": route_class_reth_burned_wei,
        "total_reth_burned_wei": total_reth_burned_wei,
        "total_eth_redeemed_wei": total_eth_redeemed_wei,
        "direct_pool_counts": direct_pool_counts,
        "wsteth_pool_pair_counts": wsteth_pool_pair_counts,
        "base_fee_regime_matrix": base_fee_regime_matrix,
        "burn_size_matrix": burn_size_matrix,
        "unknown_burn_size_count": unknown_burn_size_count,
        "top_burners": top_burners,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    if true_base_fee_regime_matrix is not None and unknown_base_fee_count is not None:
        out["true_base_fee_regime_matrix"] = true_base_fee_regime_matrix
        out["unknown_base_fee_count"] = unknown_base_fee_count
    if bidding_channel_matrix is not None:
        out["bidding_channel_matrix"] = bidding_channel_matrix
    if gas_used_by_route_class is not None:
        out["gas_used_by_route_class"] = gas_used_by_route_class
    return out


def _closeout_share_bps_or_none(count: int, total: int) -> int | None:
    if total <= 0:
        return None
    return (count * _LIFECYCLE_BPS_DENOM) // total


def _closeout_completion_bps(runs_completed: int, target_runs: int) -> int:
    return min(_LIFECYCLE_BPS_DENOM, (runs_completed * _LIFECYCLE_BPS_DENOM) // target_runs)


def _closeout_savings_bps(baseline_gas: int, executed_gas: int) -> int:
    return ((baseline_gas - executed_gas) * _LIFECYCLE_BPS_DENOM) // baseline_gas


def _validate_closeout_safety(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _CLOSEOUT_SAFETY_KEYS:
        raise ValueError(f"{label} must carry exact safety_and_gate_status keys")
    _require_locked_non_authority(raw, label)
    if raw.get("static_three_pool_5bps_gate_status") != _STATIC_THREE_POOL_5BPS_GATE_STATUS:
        raise ValueError(
            f"{label}.static_three_pool_5bps_gate_status must be "
            f"{_STATIC_THREE_POOL_5BPS_GATE_STATUS!r}"
        )
    return {
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
        "static_three_pool_5bps_gate_status": _STATIC_THREE_POOL_5BPS_GATE_STATUS,
    }


def _validate_closeout_progress(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must carry exact campaign_progress keys")
    raw_keys = set(raw)
    if raw_keys not in (_CLOSEOUT_LEGACY_PROGRESS_KEYS, _CLOSEOUT_PROGRESS_KEYS):
        raise ValueError(f"{label} must carry exact campaign_progress keys")
    runs_completed = _reth_req_nonneg_int(raw, "runs_completed", label)
    target_runs = _reth_req_nonneg_int(raw, "target_runs", label)
    if target_runs < 1:
        raise ValueError(f"{label}.target_runs must be >= 1")
    completion_bps = _reth_req_bps_int(raw, "completion_bps", label)
    expected_completion_bps = _closeout_completion_bps(runs_completed, target_runs)
    if completion_bps != expected_completion_bps:
        raise ValueError(f"{label}.completion_bps disagrees with runs_completed / target_runs")
    campaign_complete = _reth_req_bool(raw, "campaign_complete", label)
    if campaign_complete is not (runs_completed >= target_runs):
        raise ValueError(f"{label}.campaign_complete disagrees with runs_completed >= target_runs")
    from_block = _reth_req_nonneg_int(raw, "from_block", label)
    to_block = _reth_req_nonneg_int(raw, "to_block", label)
    if to_block < from_block:
        raise ValueError(f"{label}.to_block precedes from_block")
    blocks_span = _reth_req_nonneg_int(raw, "blocks_span", label)
    if blocks_span != to_block - from_block + 1:
        raise ValueError(f"{label}.blocks_span disagrees with to_block - from_block + 1")
    zero_gap_verified = _reth_req_bool(raw, "zero_gap_verified", label)
    unique_receipts = _reth_req_nonneg_int(raw, "unique_receipts", label)
    conservation_verified_count = _reth_req_nonneg_int(raw, "conservation_verified_count", label)
    if conservation_verified_count > unique_receipts:
        raise ValueError(f"{label}.conservation_verified_count exceeds unique_receipts")
    attribution_runs_scanned = _reth_req_nonneg_int(raw, "attribution_runs_scanned", label)
    if attribution_runs_scanned < 1:
        raise ValueError(f"{label}.attribution_runs_scanned must be >= 1")
    attribution_raw_logs_verified_runs = _reth_req_nonneg_int(
        raw, "attribution_raw_logs_verified_runs", label
    )
    if attribution_raw_logs_verified_runs > attribution_runs_scanned:
        raise ValueError(
            f"{label}.attribution_raw_logs_verified_runs exceeds attribution_runs_scanned"
        )
    total_reth_burned_wei = _reth_req_uint_str(raw, "total_reth_burned_wei", label)
    total_eth_redeemed_wei = _reth_req_uint_str(raw, "total_eth_redeemed_wei", label)
    requests_used = _reth_req_nonneg_int(raw, "requests_used", label)
    rpc_cost_usd_micros = _reth_req_nonneg_int(raw, "rpc_cost_usd_micros", label)
    out: dict[str, Any] = {
        "runs_completed": runs_completed,
        "target_runs": target_runs,
        "completion_bps": completion_bps,
        "campaign_complete": campaign_complete,
        "from_block": from_block,
        "to_block": to_block,
        "blocks_span": blocks_span,
        "zero_gap_verified": zero_gap_verified,
        "unique_receipts": unique_receipts,
        "conservation_verified_count": conservation_verified_count,
        "attribution_runs_scanned": attribution_runs_scanned,
        "attribution_raw_logs_verified_runs": attribution_raw_logs_verified_runs,
        "total_reth_burned_wei": total_reth_burned_wei,
        "total_eth_redeemed_wei": total_eth_redeemed_wei,
        "requests_used": requests_used,
        "rpc_cost_usd_micros": rpc_cost_usd_micros,
    }
    if raw_keys == _CLOSEOUT_PROGRESS_KEYS:
        forward_event_span_seconds = _reth_opt_nonneg_int(raw, "forward_event_span_seconds", label)
        seven_day_window_satisfied = _reth_req_bool(raw, "seven_day_window_satisfied", label)
        expected_seven_day = (
            runs_completed >= target_runs
            and zero_gap_verified is True
            and forward_event_span_seconds is not None
            and forward_event_span_seconds >= _SEVEN_DAY_WINDOW_SECONDS
        )
        if seven_day_window_satisfied is not expected_seven_day:
            raise ValueError(
                f"{label}.seven_day_window_satisfied conflicts with runs_completed, "
                "zero_gap_verified, and forward_event_span_seconds"
            )
        out["forward_event_span_seconds"] = forward_event_span_seconds
        out["seven_day_window_satisfied"] = seven_day_window_satisfied
    return out


def _validate_closeout_empirical_regime(
    raw: Any,
    *,
    unique_receipts: int,
    label: str,
) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _CLOSEOUT_REGIME_KEYS:
        raise ValueError(f"{label} must carry exact empirical_regime_validation keys")
    unknown_base_fee_count = _reth_req_nonneg_int(raw, "unknown_base_fee_count", label)
    if unknown_base_fee_count > unique_receipts:
        raise ValueError(f"{label}.unknown_base_fee_count exceeds unique_receipts")

    raw_buckets = raw.get("true_base_fee_buckets")
    if not isinstance(raw_buckets, dict) or set(raw_buckets) != _ATTRIBUTION_BASE_FEE_BUCKET_SET:
        raise ValueError(f"{label}.true_base_fee_buckets must carry exact 5 base-fee buckets")
    true_base_fee_buckets: dict[str, dict[str, Any]] = {}
    bucket_receipts_sum = 0
    for key in _ATTRIBUTION_BASE_FEE_BUCKETS:
        b_label = f"{label}.true_base_fee_buckets.{key}"
        entry = raw_buckets[key]
        if not isinstance(entry, dict) or set(entry) != _CLOSEOUT_REGIME_BUCKET_KEYS:
            raise ValueError(f"{b_label} must carry exact bucket keys")
        tot = _reth_req_nonneg_int(entry, "total_receipts", b_label)
        inv = _reth_req_nonneg_int(entry, "inventory_only_count", b_label)
        direc = _reth_req_nonneg_int(entry, "direct_eth_reth_count", b_label)
        wst = _reth_req_nonneg_int(entry, "wsteth_two_hop_count", b_label)
        if inv + direc + wst > tot:
            raise ValueError(f"{b_label} route class counts exceed total_receipts")
        inv_bps = _reth_opt_bps_int(entry, "inventory_only_share_bps", b_label)
        dir_bps = _reth_opt_bps_int(entry, "direct_eth_reth_share_bps", b_label)
        wst_bps = _reth_opt_bps_int(entry, "wsteth_two_hop_share_bps", b_label)
        if (
            inv_bps != _closeout_share_bps_or_none(inv, tot)
            or dir_bps != _closeout_share_bps_or_none(direc, tot)
            or wst_bps != _closeout_share_bps_or_none(wst, tot)
        ):
            raise ValueError(f"{b_label} share_bps conflicts with bucket counts")
        burned_wei = _reth_req_uint_str(entry, "total_reth_burned_wei", b_label)
        bucket_receipts_sum += tot
        true_base_fee_buckets[key] = {
            "total_receipts": tot,
            "inventory_only_count": inv,
            "inventory_only_share_bps": inv_bps,
            "direct_eth_reth_count": direc,
            "direct_eth_reth_share_bps": dir_bps,
            "wsteth_two_hop_count": wst,
            "wsteth_two_hop_share_bps": wst_bps,
            "total_reth_burned_wei": burned_wei,
        }
    if bucket_receipts_sum != unique_receipts - unknown_base_fee_count:
        raise ValueError(
            f"{label}.true_base_fee_buckets total disagrees with "
            "unique_receipts - unknown_base_fee_count"
        )

    low_b = true_base_fee_buckets["lt_0_1_gwei"]
    mid_b = true_base_fee_buckets["0_3_to_0_6_gwei"]
    high_b = true_base_fee_buckets["0_6_to_1_5_gwei"]
    gte_1_5_b = true_base_fee_buckets["gte_1_5_gwei"]

    low_share = _reth_opt_bps_int(raw, "low_base_fee_inventory_share_bps", label)
    mid_share = _reth_opt_bps_int(raw, "mid_base_fee_inventory_share_bps", label)
    high_share = _reth_opt_bps_int(raw, "high_base_fee_inventory_share_bps", label)
    if (
        low_share != low_b["inventory_only_share_bps"]
        or mid_share != mid_b["inventory_only_share_bps"]
        or high_share != high_b["inventory_only_share_bps"]
    ):
        raise ValueError(f"{label} inventory share bps summary conflicts with bucket shares")

    low_tot = low_b["total_receipts"]
    low_inv = low_b["inventory_only_count"]
    elev_tot = mid_b["total_receipts"] + high_b["total_receipts"] + gte_1_5_b["total_receipts"]
    elev_inv = (
        mid_b["inventory_only_count"]
        + high_b["inventory_only_count"]
        + gte_1_5_b["inventory_only_count"]
    )
    elev_share = _reth_opt_bps_int(raw, "elevated_base_fee_inventory_share_bps", label)
    if elev_share != _closeout_share_bps_or_none(elev_inv, elev_tot):
        raise ValueError(f"{label}.elevated_base_fee_inventory_share_bps conflicts with buckets")

    expected_rises = (
        None if low_tot == 0 or elev_tot == 0 else (elev_inv * low_tot > low_inv * elev_tot)
    )
    inv_rises = _reth_opt_bool(raw, "inventory_share_rises_with_base_fee", label)
    if inv_rises is not expected_rises:
        raise ValueError(f"{label}.inventory_share_rises_with_base_fee conflicts with buckets")

    above_0_6_tot = _reth_req_nonneg_int(raw, "above_0_6_gwei_total_receipts", label)
    high_wst = _reth_req_nonneg_int(raw, "high_base_fee_wsteth_receipts", label)
    if (
        above_0_6_tot != high_b["total_receipts"] + gte_1_5_b["total_receipts"]
        or high_wst != high_b["wsteth_two_hop_count"] + gte_1_5_b["wsteth_two_hop_count"]
    ):
        raise ValueError(f"{label} above_0_6_gwei counts conflict with buckets")
    expected_elim = None if above_0_6_tot == 0 else (high_wst == 0)
    wsteth_elim = _reth_opt_bool(raw, "wsteth_eliminated_above_0_6_gwei", label)
    if wsteth_elim is not expected_elim:
        raise ValueError(f"{label}.wsteth_eliminated_above_0_6_gwei conflicts with buckets")

    raw_bidding = raw.get("bidding_channels")
    if not isinstance(raw_bidding, dict) or set(raw_bidding) != _CLOSEOUT_CORE_ROUTE_CLASS_SET:
        raise ValueError(f"{label}.bidding_channels must carry exact 3 core route classes")
    bidding_channels: dict[str, dict[str, Any]] = {}
    for rc in _CLOSEOUT_CORE_ROUTE_CLASSES:
        ch_label = f"{label}.bidding_channels.{rc}"
        ch = raw_bidding[rc]
        if not isinstance(ch, dict) or set(ch) != _CLOSEOUT_BIDDING_KEYS:
            raise ValueError(f"{ch_label} must carry exact bidding channel keys")
        known = _reth_req_nonneg_int(ch, "known_priority_fee_count", ch_label)
        unknown = _reth_req_nonneg_int(ch, "unknown_priority_fee_count", ch_label)
        zero = _reth_req_nonneg_int(ch, "zero_priority_fee_count", ch_label)
        pos = _reth_req_nonneg_int(ch, "positive_priority_fee_count", ch_label)
        if zero + pos != known:
            raise ValueError(f"{ch_label} zero + positive conflicts with known_priority_fee_count")
        zero_bps = _reth_opt_bps_int(ch, "zero_priority_share_bps", ch_label)
        if zero_bps != _closeout_share_bps_or_none(zero, known):
            raise ValueError(f"{ch_label}.zero_priority_share_bps conflicts with counts")
        tip_sum = _reth_req_uint_str(ch, "priority_fee_paid_sum_wei", ch_label)
        med = _reth_opt_nonneg_int(ch, "median_priority_fee_wei", ch_label)
        if known == 0 and med is not None:
            raise ValueError(f"{ch_label}.median_priority_fee_wei must be null when known=0")
        if known > 0 and med is None:
            raise ValueError(f"{ch_label}.median_priority_fee_wei must be non-null when known>0")
        bidding_channels[rc] = {
            "known_priority_fee_count": known,
            "unknown_priority_fee_count": unknown,
            "zero_priority_fee_count": zero,
            "positive_priority_fee_count": pos,
            "zero_priority_share_bps": zero_bps,
            "priority_fee_paid_sum_wei": tip_sum,
            "median_priority_fee_wei": med,
        }

    inv_zero_bps = _reth_opt_bps_int(raw, "inventory_zero_priority_share_bps", label)
    dir_zero_bps = _reth_opt_bps_int(raw, "direct_zero_priority_share_bps", label)
    wst_zero_bps = _reth_opt_bps_int(raw, "wsteth_zero_priority_share_bps", label)
    if (
        inv_zero_bps != bidding_channels["inventory_only"]["zero_priority_share_bps"]
        or dir_zero_bps != bidding_channels["direct_eth_reth"]["zero_priority_share_bps"]
        or wst_zero_bps != bidding_channels["wsteth_two_hop"]["zero_priority_share_bps"]
    ):
        raise ValueError(
            f"{label} zero_priority_share_bps summaries conflict with bidding_channels"
        )

    whale_tot = _reth_req_nonneg_int(raw, "burn_size_whale_total_receipts", label)
    whale_dir = _reth_req_nonneg_int(raw, "burn_size_whale_direct_receipts", label)
    if whale_dir > whale_tot or whale_tot > unique_receipts:
        raise ValueError(f"{label} burn_size_whale counts out of bounds")
    whale_bps = _reth_opt_bps_int(raw, "burn_size_direct_whale_share_bps", label)
    if whale_bps != _closeout_share_bps_or_none(whale_dir, whale_tot):
        raise ValueError(f"{label}.burn_size_direct_whale_share_bps conflicts with whale counts")

    wsteth_wei_str = _reth_req_uint_str(raw, "wsteth_reth_burned_wei", label)
    direct_wei_str = _reth_req_uint_str(raw, "direct_reth_burned_wei", label)
    wst_wei = int(wsteth_wei_str, 10)
    dir_wei = int(direct_wei_str, 10)
    ratio = _parse_opt_int_speedup_ratio(
        raw.get("wsteth_vs_direct_volume_ratio"), f"{label}.wsteth_vs_direct_volume_ratio"
    )
    if dir_wei == 0:
        if ratio is not None:
            raise ValueError(
                f"{label}.wsteth_vs_direct_volume_ratio must be null when direct_reth_burned_wei=0"
            )
    else:
        if ratio is None:
            raise ValueError(
                f"{label}.wsteth_vs_direct_volume_ratio must be non-null when "
                "direct_reth_burned_wei>0"
            )
        num = ratio["numerator"]
        den = ratio["denominator"]
        expected_frac = Fraction(wst_wei, dir_wei)
        if (
            math.gcd(num, den) != 1
            or num != expected_frac.numerator
            or den != expected_frac.denominator
        ):
            raise ValueError(
                f"{label}.wsteth_vs_direct_volume_ratio disagrees with burned wei ratio"
            )

    return {
        "unknown_base_fee_count": unknown_base_fee_count,
        "low_base_fee_inventory_share_bps": low_share,
        "mid_base_fee_inventory_share_bps": mid_share,
        "high_base_fee_inventory_share_bps": high_share,
        "elevated_base_fee_inventory_share_bps": elev_share,
        "high_base_fee_wsteth_receipts": high_wst,
        "above_0_6_gwei_total_receipts": above_0_6_tot,
        "inventory_share_rises_with_base_fee": inv_rises,
        "wsteth_eliminated_above_0_6_gwei": wsteth_elim,
        "inventory_zero_priority_share_bps": inv_zero_bps,
        "direct_zero_priority_share_bps": dir_zero_bps,
        "wsteth_zero_priority_share_bps": wst_zero_bps,
        "burn_size_direct_whale_share_bps": whale_bps,
        "burn_size_whale_total_receipts": whale_tot,
        "burn_size_whale_direct_receipts": whale_dir,
        "wsteth_reth_burned_wei": wsteth_wei_str,
        "direct_reth_burned_wei": direct_wei_str,
        "wsteth_vs_direct_volume_ratio": ratio,
        "true_base_fee_buckets": true_base_fee_buckets,
        "bidding_channels": bidding_channels,
    }


def _validate_closeout_gas_quantiles(raw: Any, label: str) -> dict[str, int | None]:
    if not isinstance(raw, dict) or set(raw) != _CLOSEOUT_GAS_QUANTILE_KEYS:
        raise ValueError(f"{label} must carry exact gas quantile keys")
    n = _reth_req_nonneg_int(raw, "n", label)
    if n == 0:
        for q_key in _ATTRIBUTION_GAS_QUANTILE_KEYS:
            if raw[q_key] is not None:
                raise ValueError(f"{label}.{q_key} must be null when n=0")
        return {"n": 0, "min": None, "p25": None, "median": None, "p75": None, "max": None}
    g_min = _reth_req_nonneg_int(raw, "min", label)
    g_p25 = _reth_req_nonneg_int(raw, "p25", label)
    g_med = _reth_req_nonneg_int(raw, "median", label)
    g_p75 = _reth_req_nonneg_int(raw, "p75", label)
    g_max = _reth_req_nonneg_int(raw, "max", label)
    if not (g_min <= g_p25 <= g_med <= g_p75 <= g_max):
        raise ValueError(f"{label} gas quantiles must be monotonic non-decreasing")
    return {
        "n": n,
        "min": g_min,
        "p25": g_p25,
        "median": g_med,
        "p75": g_p75,
        "max": g_max,
    }


def _validate_closeout_pbs_rust_consensus(raw: Any, label: str) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {
        "enabled",
        "scenarios_verified",
        "all_sha256_matched",
        "median_rust_arbiter_us",
    }:
        raise ValueError(f"{label} must carry exact rust_dual_engine_consensus keys")
    return {
        "enabled": _reth_req_bool(raw, "enabled", label),
        "scenarios_verified": _reth_req_nonneg_int(raw, "scenarios_verified", label),
        "all_sha256_matched": _reth_req_bool(raw, "all_sha256_matched", label),
        "median_rust_arbiter_us": _reth_opt_nonneg_int(raw, "median_rust_arbiter_us", label),
    }


def _validate_closeout_pbs_lifecycle_calibration(raw: Any, label: str) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {
        "enabled",
        "model_sha256",
        "fast_lag_blocks",
        "slow_lag_blocks",
        "revert_share_of_miss_bps",
        "scenarios_calibrated",
        "raw_vs_calibrated_winner_flips",
    }:
        raise ValueError(f"{label} must carry exact lifecycle_calibration keys")
    enabled = _reth_req_bool(raw, "enabled", label)
    raw_sha = raw.get("model_sha256")
    model_sha256 = None if raw_sha is None else _reth_req_sha256(raw, "model_sha256", label)
    if enabled and model_sha256 is None:
        raise ValueError(f"{label}.model_sha256 required when enabled=true")
    fast_lag = _reth_opt_nonneg_int(raw, "fast_lag_blocks", label)
    if fast_lag is not None and fast_lag < 1:
        raise ValueError(f"{label}.fast_lag_blocks must be >= 1")
    slow_lag = _reth_opt_nonneg_int(raw, "slow_lag_blocks", label)
    if slow_lag is not None and slow_lag < 1:
        raise ValueError(f"{label}.slow_lag_blocks must be >= 1")
    revert_share_bps = _reth_opt_bps_int(raw, "revert_share_of_miss_bps", label)
    scenarios_calibrated = _reth_opt_nonneg_int(raw, "scenarios_calibrated", label)
    winner_flips = _reth_opt_nonneg_int(raw, "raw_vs_calibrated_winner_flips", label)
    return {
        "enabled": enabled,
        "model_sha256": model_sha256,
        "fast_lag_blocks": fast_lag,
        "slow_lag_blocks": slow_lag,
        "revert_share_of_miss_bps": revert_share_bps,
        "scenarios_calibrated": scenarios_calibrated,
        "raw_vs_calibrated_winner_flips": winner_flips,
    }


def _validate_closeout_pbs_summary(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) not in (
        _CLOSEOUT_LEGACY_PBS_SUMMARY_KEYS,
        _CLOSEOUT_PBS_SUMMARY_KEYS,
    ):
        raise ValueError(f"{label} must carry exact pbs_drill_summary keys")
    has_wave38_fields = set(raw) == _CLOSEOUT_PBS_SUMMARY_KEYS
    if raw.get("schema") != _PBS_DRILL_SCHEMA:
        raise ValueError(f"{label}.schema must be {_PBS_DRILL_SCHEMA!r}")
    report_sha256 = _reth_req_sha256(raw, "report_sha256", label)
    hardfork = _validate_clean_nonempty_str(raw.get("hardfork"), f"{label}.hardfork")
    fork_block_number = _reth_req_nonneg_int(raw, "fork_block_number", label)
    fork_block_hash = raw.get("fork_block_hash")
    if type(fork_block_hash) is not str or _HASH32_RE.fullmatch(fork_block_hash) is None:
        raise ValueError(f"{label}.fork_block_hash must be a 32-byte 0x-hex hash")
    probe_size_reth_wei = _reth_req_uint_str(raw, "probe_size_reth_wei", label)
    all_scenarios_passed = _reth_req_bool(raw, "all_scenarios_passed", label)
    all_invariants_passed = _reth_req_bool(raw, "all_invariants_passed", label)
    self_bid_collisions_admitted = _reth_req_nonneg_int(raw, "self_bid_collisions_admitted", label)
    self_bid_collisions_prevented = _reth_req_nonneg_int(
        raw, "self_bid_collisions_prevented", label
    )
    dynamic_regime_switching_verified = _reth_req_bool(
        raw, "dynamic_regime_switching_verified", label
    )
    both_executed = _reth_req_bool(raw, "both_atomic_paths_executed_onchain", label)
    both_natural = _reth_opt_bool(raw, "both_atomic_paths_selected_naturally", label)

    raw_exec_gas = raw.get("executed_atomic_gas_used")
    if not isinstance(raw_exec_gas, dict) or set(raw_exec_gas) != _CLOSEOUT_ATOMIC_MODE_SET:
        raise ValueError(f"{label}.executed_atomic_gas_used must carry exact atomic modes")
    executed_atomic_gas_used: dict[str, int | None] = {}
    for mode in _CLOSEOUT_ATOMIC_MODES:
        gas_val = _reth_opt_nonneg_int(raw_exec_gas, mode, f"{label}.executed_atomic_gas_used")
        if gas_val is not None and gas_val < 1:
            raise ValueError(f"{label}.executed_atomic_gas_used.{mode} must be >= 1")
        executed_atomic_gas_used[mode] = gas_val
    expected_both = all(executed_atomic_gas_used[m] is not None for m in _CLOSEOUT_ATOMIC_MODES)
    if both_executed is not expected_both:
        raise ValueError(
            f"{label}.both_atomic_paths_executed_onchain conflicts with executed_atomic_gas_used"
        )
    rust_consensus = _validate_closeout_pbs_rust_consensus(
        raw.get("rust_dual_engine_consensus"), f"{label}.rust_dual_engine_consensus"
    )
    lifecycle_calibration = _validate_closeout_pbs_lifecycle_calibration(
        raw.get("lifecycle_calibration"), f"{label}.lifecycle_calibration"
    )
    summary: dict[str, Any] = {
        "schema": _PBS_DRILL_SCHEMA,
        "report_sha256": report_sha256,
        "hardfork": hardfork,
        "fork_block_number": fork_block_number,
        "fork_block_hash": fork_block_hash,
        "probe_size_reth_wei": probe_size_reth_wei,
        "all_scenarios_passed": all_scenarios_passed,
        "all_invariants_passed": all_invariants_passed,
        "self_bid_collisions_admitted": self_bid_collisions_admitted,
        "self_bid_collisions_prevented": self_bid_collisions_prevented,
        "dynamic_regime_switching_verified": dynamic_regime_switching_verified,
        "both_atomic_paths_executed_onchain": both_executed,
        "both_atomic_paths_selected_naturally": both_natural,
        "executed_atomic_gas_used": executed_atomic_gas_used,
        "rust_dual_engine_consensus": rust_consensus,
        "lifecycle_calibration": lifecycle_calibration,
    }
    if has_wave38_fields:
        all_three_executed = _reth_req_bool(raw, "all_three_paths_executed_onchain", label)
        executed_inv_gas = _reth_opt_nonneg_int(raw, "executed_inventory_gas_used", label)
        if executed_inv_gas is not None and executed_inv_gas < 1:
            raise ValueError(f"{label}.executed_inventory_gas_used must be >= 1")
        expected_all_three = expected_both and (executed_inv_gas is not None)
        if all_three_executed is not expected_all_three:
            raise ValueError(
                f"{label}.all_three_paths_executed_onchain conflicts with executed gas fields"
            )
        summary["all_three_paths_executed_onchain"] = all_three_executed
        summary["executed_inventory_gas_used"] = executed_inv_gas
    return summary


def _validate_closeout_gas_comparison(
    raw: Any,
    *,
    mode: str,
    expected_gas: int,
    mainnet_quantiles: dict[str, int | None],
    label: str,
) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _CLOSEOUT_GAS_COMPARISON_KEYS:
        raise ValueError(f"{label} must carry exact gas comparison keys")
    expected_rc = _CLOSEOUT_EXECUTOR_MODE_TO_MAINNET_CLASS[mode]
    if raw.get("executor_mode") != mode or raw.get("mainnet_route_class") != expected_rc:
        raise ValueError(f"{label} executor_mode / mainnet_route_class mismatch")
    executed_gas = _reth_req_nonneg_int(raw, "executed_gas_used", label)
    if executed_gas != expected_gas:
        raise ValueError(f"{label}.executed_gas_used conflicts with pbs_drill_summary")
    raw_scenarios = raw.get("executed_scenarios")
    if not isinstance(raw_scenarios, list):
        raise ValueError(f"{label}.executed_scenarios must be a list")
    executed_scenarios = [
        _validate_clean_nonempty_str(item, f"{label}.executed_scenarios[{idx}]")
        for idx, item in enumerate(raw_scenarios)
    ]

    sample_count = mainnet_quantiles["n"]
    if type(sample_count) is not int:
        raise ValueError(f"{label} invalid mainnet_quantiles.n")
    mainnet_min = mainnet_quantiles["min"]
    mainnet_p25 = mainnet_quantiles["p25"]
    mainnet_median = mainnet_quantiles["median"]

    if sample_count == 0 or mainnet_min is None or mainnet_p25 is None or mainnet_median is None:
        expected: dict[str, Any] = {
            "executor_mode": mode,
            "mainnet_route_class": expected_rc,
            "executed_gas_used": executed_gas,
            "executed_scenarios": executed_scenarios,
            "mainnet_sample_count": sample_count,
            "mainnet_min_gas": None,
            "mainnet_p25_gas": None,
            "mainnet_median_gas": None,
            "delta_vs_median_gas": None,
            "savings_vs_median_bps": None,
            "delta_vs_p25_gas": None,
            "savings_vs_p25_bps": None,
            "delta_vs_min_gas": None,
            "savings_vs_min_bps": None,
            "beats_mainnet_min": None,
        }
    else:
        expected = {
            "executor_mode": mode,
            "mainnet_route_class": expected_rc,
            "executed_gas_used": executed_gas,
            "executed_scenarios": executed_scenarios,
            "mainnet_sample_count": sample_count,
            "mainnet_min_gas": mainnet_min,
            "mainnet_p25_gas": mainnet_p25,
            "mainnet_median_gas": mainnet_median,
            "delta_vs_median_gas": executed_gas - mainnet_median,
            "savings_vs_median_bps": (
                None if mainnet_median <= 0 else _closeout_savings_bps(mainnet_median, executed_gas)
            ),
            "delta_vs_p25_gas": executed_gas - mainnet_p25,
            "savings_vs_p25_bps": (
                None if mainnet_p25 <= 0 else _closeout_savings_bps(mainnet_p25, executed_gas)
            ),
            "delta_vs_min_gas": executed_gas - mainnet_min,
            "savings_vs_min_bps": (
                None if mainnet_min <= 0 else _closeout_savings_bps(mainnet_min, executed_gas)
            ),
            "beats_mainnet_min": executed_gas < mainnet_min,
        }

    for key, exp_val in expected.items():
        actual = raw[key]
        if type(actual) is not type(exp_val) or actual != exp_val:
            raise ValueError(f"{label}.{key} conflicts with canonical gas comparison")
    return expected


def _validate_closeout_executor_gas_benchmarks(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _CLOSEOUT_GAS_BENCHMARKS_KEYS:
        raise ValueError(f"{label} must carry exact executor_gas_benchmarks keys")
    raw_mainnet = raw.get("mainnet_gas_used_by_route_class")
    if not isinstance(raw_mainnet, dict) or set(raw_mainnet) != _CLOSEOUT_CORE_ROUTE_CLASS_SET:
        raise ValueError(
            f"{label}.mainnet_gas_used_by_route_class must carry exact 3 core route classes"
        )
    mainnet_gas: dict[str, dict[str, int | None]] = {
        rc: _validate_closeout_gas_quantiles(
            raw_mainnet[rc], f"{label}.mainnet_gas_used_by_route_class.{rc}"
        )
        for rc in _CLOSEOUT_CORE_ROUTE_CLASSES
    }
    raw_pbs = raw.get("pbs_drill_summary")
    raw_vs = raw.get("osaka_anvil_vs_mainnet")
    if raw_pbs is None:
        if raw_vs is not None:
            raise ValueError(
                f"{label}.osaka_anvil_vs_mainnet must be null when pbs_drill_summary is null"
            )
        return {
            "mainnet_gas_used_by_route_class": mainnet_gas,
            "pbs_drill_summary": None,
            "osaka_anvil_vs_mainnet": None,
        }
    pbs_summary = _validate_closeout_pbs_summary(raw_pbs, f"{label}.pbs_drill_summary")
    inv_gas = pbs_summary.get("executed_inventory_gas_used")
    inv_n = mainnet_gas["inventory_only"]["n"]
    expect_inventory_cmp = inv_gas is not None and inv_n is not None and inv_n > 0
    expected_vs_keys = (
        _CLOSEOUT_EXECUTOR_MODE_SET if expect_inventory_cmp else _CLOSEOUT_ATOMIC_MODE_SET
    )
    if not isinstance(raw_vs, dict) or set(raw_vs) != expected_vs_keys:
        raise ValueError(f"{label}.osaka_anvil_vs_mainnet must carry exact executor modes")
    exec_gas_map = pbs_summary["executed_atomic_gas_used"]
    osaka_vs_mainnet: dict[str, dict[str, Any] | None] = {}
    for mode in _CLOSEOUT_ATOMIC_MODES:
        exec_gas = exec_gas_map[mode]
        entry = raw_vs[mode]
        if exec_gas is None:
            if entry is not None:
                raise ValueError(
                    f"{label}.osaka_anvil_vs_mainnet.{mode} must be null when executed gas is null"
                )
            osaka_vs_mainnet[mode] = None
        else:
            mainnet_rc = _CLOSEOUT_EXECUTOR_MODE_TO_MAINNET_CLASS[mode]
            osaka_vs_mainnet[mode] = _validate_closeout_gas_comparison(
                entry,
                mode=mode,
                expected_gas=exec_gas,
                mainnet_quantiles=mainnet_gas[mainnet_rc],
                label=f"{label}.osaka_anvil_vs_mainnet.{mode}",
            )
    if expect_inventory_cmp and inv_gas is not None:
        osaka_vs_mainnet["inventory"] = _validate_closeout_gas_comparison(
            raw_vs["inventory"],
            mode="inventory",
            expected_gas=inv_gas,
            mainnet_quantiles=mainnet_gas["inventory_only"],
            label=f"{label}.osaka_anvil_vs_mainnet.inventory",
        )
    return {
        "mainnet_gas_used_by_route_class": mainnet_gas,
        "pbs_drill_summary": pbs_summary,
        "osaka_anvil_vs_mainnet": osaka_vs_mainnet,
    }


def _validate_closeout_input_digests(
    raw: Any,
    *,
    pbs_summary: dict[str, Any] | None,
    lifecycle_summary: Any,
    label: str,
) -> None:
    if not isinstance(raw, dict) or set(raw) != {
        "dashboard",
        "attribution",
        "pbs_drill",
        "lifecycle",
    }:
        raise ValueError(f"{label} must carry exact input_digests keys")
    dash = raw["dashboard"]
    if not isinstance(dash, dict) or set(dash) != {
        "filename",
        "schema",
        "file_sha256",
        "dashboard_sha256",
        "effective_sha256",
    }:
        raise ValueError(f"{label}.dashboard invalid")
    _validate_clean_nonempty_str(dash.get("filename"), f"{label}.dashboard.filename")
    if dash.get("schema") != _DASHBOARD_SCHEMA:
        raise ValueError(f"{label}.dashboard.schema must be {_DASHBOARD_SCHEMA!r}")
    file_sha = _reth_req_sha256(dash, "file_sha256", f"{label}.dashboard")
    raw_dash_sha = dash.get("dashboard_sha256")
    dash_sha = (
        None
        if raw_dash_sha is None
        else _reth_req_sha256(dash, "dashboard_sha256", f"{label}.dashboard")
    )
    eff_sha = _reth_req_sha256(dash, "effective_sha256", f"{label}.dashboard")
    if eff_sha != (dash_sha if dash_sha is not None else file_sha):
        raise ValueError(f"{label}.dashboard.effective_sha256 mismatch")

    attr = raw["attribution"]
    if not isinstance(attr, dict) or set(attr) != {
        "filename",
        "schema",
        "file_sha256",
        "report_sha256",
    }:
        raise ValueError(f"{label}.attribution invalid")
    _validate_clean_nonempty_str(attr.get("filename"), f"{label}.attribution.filename")
    if attr.get("schema") != _CAMPAIGN_ATTRIBUTION_SCHEMA:
        raise ValueError(f"{label}.attribution.schema must be {_CAMPAIGN_ATTRIBUTION_SCHEMA!r}")
    _reth_req_sha256(attr, "file_sha256", f"{label}.attribution")
    _reth_req_sha256(attr, "report_sha256", f"{label}.attribution")

    pbs = raw["pbs_drill"]
    if pbs is None:
        if pbs_summary is not None:
            raise ValueError(f"{label}.pbs_drill is null but pbs_drill_summary is present")
    else:
        if not isinstance(pbs, dict) or set(pbs) != {
            "filename",
            "schema",
            "file_sha256",
            "report_sha256",
        }:
            raise ValueError(f"{label}.pbs_drill invalid")
        _validate_clean_nonempty_str(pbs.get("filename"), f"{label}.pbs_drill.filename")
        if pbs.get("schema") != _PBS_DRILL_SCHEMA:
            raise ValueError(f"{label}.pbs_drill.schema must be {_PBS_DRILL_SCHEMA!r}")
        _reth_req_sha256(pbs, "file_sha256", f"{label}.pbs_drill")
        pbs_rep_sha = _reth_req_sha256(pbs, "report_sha256", f"{label}.pbs_drill")
        if pbs_summary is None or pbs_summary["report_sha256"] != pbs_rep_sha:
            raise ValueError(f"{label}.pbs_drill.report_sha256 conflicts with pbs_drill_summary")

    life = raw["lifecycle"]
    if life is None:
        if lifecycle_summary is not None:
            raise ValueError(f"{label}.lifecycle is null but lifecycle_summary is present")
    else:
        if not isinstance(life, dict) or set(life) != {
            "filename",
            "schema",
            "file_sha256",
            "report_sha256",
            "model_sha256",
        }:
            raise ValueError(f"{label}.lifecycle invalid")
        _validate_clean_nonempty_str(life.get("filename"), f"{label}.lifecycle.filename")
        if life.get("schema") != _OPPORTUNITY_LIFECYCLE_REPORT_SCHEMA:
            raise ValueError(
                f"{label}.lifecycle.schema must be {_OPPORTUNITY_LIFECYCLE_REPORT_SCHEMA!r}"
            )
        _reth_req_sha256(life, "file_sha256", f"{label}.lifecycle")
        life_rep_sha = _reth_req_sha256(life, "report_sha256", f"{label}.lifecycle")
        life_mod_sha = _reth_req_sha256(life, "model_sha256", f"{label}.lifecycle")
        if (
            not isinstance(lifecycle_summary, dict)
            or lifecycle_summary.get("schema") != _OPPORTUNITY_LIFECYCLE_REPORT_SCHEMA
            or lifecycle_summary.get("report_sha256") != life_rep_sha
            or lifecycle_summary.get("model_sha256") != life_mod_sha
        ):
            raise ValueError(f"{label}.lifecycle conflicts with lifecycle_summary")


def _ingest_reth_campaign_closeout(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(
        path, hash_key="report_sha256", label="reth campaign closeout"
    )
    _require_nested_non_authority(doc, "reth campaign closeout", require_direct_gate_false=True)
    _require_locked_non_authority(doc, "reth campaign closeout")
    if doc.get("schema") != _CAMPAIGN_CLOSEOUT_SCHEMA:
        raise ValueError(f"reth campaign closeout schema must be {_CAMPAIGN_CLOSEOUT_SCHEMA!r}")
    chain_id = _reth_req_nonneg_int(doc, "chain_id", "reth_campaign_closeout")
    if chain_id != 1:
        raise ValueError("reth campaign closeout chain_id must be 1")
    requests_used = _reth_req_nonneg_int(doc, "requests_used", "reth_campaign_closeout")
    if requests_used != 0:
        raise ValueError("reth campaign closeout requests_used must be 0")

    safety_and_gate_status = _validate_closeout_safety(
        doc.get("safety_and_gate_status"), "reth_campaign_closeout.safety_and_gate_status"
    )
    campaign_progress = _validate_closeout_progress(
        doc.get("campaign_progress"), "reth_campaign_closeout.campaign_progress"
    )
    empirical_regime_validation = _validate_closeout_empirical_regime(
        doc.get("empirical_regime_validation"),
        unique_receipts=campaign_progress["unique_receipts"],
        label="reth_campaign_closeout.empirical_regime_validation",
    )
    executor_gas_benchmarks = _validate_closeout_executor_gas_benchmarks(
        doc.get("executor_gas_benchmarks"), "reth_campaign_closeout.executor_gas_benchmarks"
    )
    if "input_digests" in doc:
        _validate_closeout_input_digests(
            doc.get("input_digests"),
            pbs_summary=executor_gas_benchmarks["pbs_drill_summary"],
            lifecycle_summary=doc.get("lifecycle_summary"),
            label="reth_campaign_closeout.input_digests",
        )

    return {
        "available": True,
        "schema": _CAMPAIGN_CLOSEOUT_SCHEMA,
        "report_sha256": doc["report_sha256"],
        "chain_id": 1,
        "requests_used": 0,
        "campaign_progress": campaign_progress,
        "empirical_regime_validation": empirical_regime_validation,
        "executor_gas_benchmarks": executor_gas_benchmarks,
        "safety_and_gate_status": safety_and_gate_status,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _inflow_share_bps(count: int, total: int) -> int:
    return 0 if total == 0 else (count * 10_000) // total


def _validate_inflow_gas_model(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be an object")
    keys = set(raw)
    if keys not in (_INFLOW_GAS_MODEL_KEYS, _INFLOW_GAS_MODEL_DUAL_TIER_KEYS):
        raise ValueError(f"{label} must carry exact legacy 10-key or Wave 45 12-key gas_model keys")
    inv_gas = _reth_req_nonneg_int(raw, "inventory_0d_gas", label)
    ekubo_gas = _reth_req_nonneg_int(raw, "ekubo_0d_gas", label)
    wsteth_gas = _reth_req_nonneg_int(raw, "wsteth_0d_gas", label)
    if inv_gas < 1 or ekubo_gas < 1 or wsteth_gas < 1:
        raise ValueError(f"{label} 0d gas values must be >= 1")
    mp_inc = _reth_req_nonneg_int(raw, "minipool_gas_increment", label)
    inv_src = _validate_clean_nonempty_str(
        raw.get("inventory_0d_gas_source"), f"{label}.inventory_0d_gas_source"
    )
    ekubo_src = _validate_clean_nonempty_str(
        raw.get("ekubo_0d_gas_source"), f"{label}.ekubo_0d_gas_source"
    )
    wsteth_src = _validate_clean_nonempty_str(
        raw.get("wsteth_0d_gas_source"), f"{label}.wsteth_0d_gas_source"
    )
    inc_src = _validate_clean_nonempty_str(
        raw.get("minipool_gas_increment_source"), f"{label}.minipool_gas_increment_source"
    )
    if (
        inv_src not in _INFLOW_GAS_0D_SOURCES
        or ekubo_src not in _INFLOW_GAS_0D_SOURCES
        or wsteth_src not in _INFLOW_GAS_0D_SOURCES
        or inc_src not in _INFLOW_GAS_INC_SOURCES
    ):
        raise ValueError(f"{label} contains invalid gas source")
    elev_thresh = _reth_req_nonneg_int(raw, "elevated_base_fee_threshold_wei", label)
    if elev_thresh != _INFLOW_ELEVATED_BASE_FEE_WEI:
        raise ValueError(
            f"{label}.elevated_base_fee_threshold_wei must be {_INFLOW_ELEVATED_BASE_FEE_WEI}"
        )
    caveat = _validate_clean_nonempty_str(
        raw.get("counterfactual_caveat"), f"{label}.counterfactual_caveat"
    )
    out: dict[str, Any] = {
        "inventory_0d_gas": inv_gas,
        "ekubo_0d_gas": ekubo_gas,
        "wsteth_0d_gas": wsteth_gas,
        "minipool_gas_increment": mp_inc,
        "inventory_0d_gas_source": inv_src,
        "ekubo_0d_gas_source": ekubo_src,
        "wsteth_0d_gas_source": wsteth_src,
        "minipool_gas_increment_source": inc_src,
        "elevated_base_fee_threshold_wei": elev_thresh,
        "counterfactual_caveat": caveat,
    }
    if keys == _INFLOW_GAS_MODEL_DUAL_TIER_KEYS:
        add_inc = _reth_req_nonneg_int(raw, "additional_minipool_gas_increment", label)
        add_src = _validate_clean_nonempty_str(
            raw.get("additional_minipool_gas_increment_source"),
            f"{label}.additional_minipool_gas_increment_source",
        )
        if add_src not in _INFLOW_GAS_INC_SOURCES:
            raise ValueError(f"{label}.additional_minipool_gas_increment_source invalid")
        out["additional_minipool_gas_increment"] = add_inc
        out["additional_minipool_gas_increment_source"] = add_src
    return out


def _validate_inflow_buckets_and_dominance(
    raw_buckets: Any,
    raw_dom: Any,
    label: str,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    if not isinstance(raw_dom, dict) or set(raw_dom) != _INFLOW_DOMINANCE_KEYS:
        raise ValueError(f"{label}.inflow_dominance must carry exact keys")
    if not isinstance(raw_buckets, dict) or set(raw_buckets) != _INFLOW_BUCKET_SET:
        raise ValueError(f"{label}.inflow_buckets must carry exact 0d-4d_plus keys")

    total_receipts = _reth_req_nonneg_int(raw_dom, "total_receipts", f"{label}.inflow_dominance")
    buckets_out: dict[str, dict[str, Any]] = {}
    counts: dict[str, int] = {}

    for b_name in _INFLOW_BUCKETS:
        b_label = f"{label}.inflow_buckets.{b_name}"
        b = raw_buckets[b_name]
        if not isinstance(b, dict) or set(b) != _INFLOW_BUCKET_KEYS:
            raise ValueError(f"{b_label} must carry exact bucket keys")
        rcount = _reth_req_nonneg_int(b, "receipts_count", b_label)
        share_bps = _reth_req_nonneg_int(b, "share_bps", b_label)
        if share_bps != _inflow_share_bps(rcount, total_receipts):
            raise ValueError(f"{b_label}.share_bps conflicts with receipts_count/total_receipts")
        reth_wei = _reth_req_uint_str(b, "total_reth_burned_wei", b_label)
        eth_wei = _reth_req_uint_str(b, "total_eth_redeemed_wei", b_label)
        prio_wei = _reth_req_uint_str(b, "total_priority_fee_wei", b_label)
        gas_stats = _validate_closeout_gas_quantiles(
            b.get("gas_used_stats"), f"{b_label}.gas_used_stats"
        )
        if gas_stats["n"] != rcount:
            raise ValueError(f"{b_label}.gas_used_stats.n conflicts with receipts_count")
        med_bf = _reth_opt_nonneg_int(b, "median_base_fee_wei", b_label)
        med_pf = _reth_opt_nonneg_int(b, "median_priority_fee_wei", b_label)
        tx0 = _reth_req_nonneg_int(b, "top_of_block_tx_index_0_count", b_label)
        tx_le3 = _reth_req_nonneg_int(b, "early_block_tx_index_le_3_count", b_label)
        if not (0 <= tx0 <= tx_le3 <= rcount):
            raise ValueError(f"{b_label} tx_index counts out of bounds")
        if rcount == 0 and (
            reth_wei != "0"
            or eth_wei != "0"
            or prio_wei != "0"
            or med_bf is not None
            or med_pf is not None
        ):
            raise ValueError(f"{b_label} empty bucket must carry zero sums and null medians")
        counts[b_name] = rcount
        buckets_out[b_name] = {
            "receipts_count": rcount,
            "share_bps": share_bps,
            "total_reth_burned_wei": reth_wei,
            "total_eth_redeemed_wei": eth_wei,
            "gas_used_stats": gas_stats,
            "median_base_fee_wei": med_bf,
            "median_priority_fee_wei": med_pf,
            "total_priority_fee_wei": prio_wei,
            "top_of_block_tx_index_0_count": tx0,
            "early_block_tx_index_le_3_count": tx_le3,
        }

    c0 = counts["0d"]
    c1 = counts["1d"]
    c2 = counts["2d"]
    c3 = counts["3d"]
    c4 = counts["4d_plus"]
    if c0 + c1 + c2 + c3 + c4 != total_receipts:
        raise ValueError(f"{label} inflow_buckets counts do not sum to total_receipts")

    dom_label = f"{label}.inflow_dominance"
    bundled = total_receipts - c0
    cov_01 = c0 + c1
    cov_012 = c0 + c1 + c2
    expected_dom = None if total_receipts == 0 else max(_INFLOW_BUCKETS, key=lambda b: counts[b])

    zero_cnt = _reth_req_nonneg_int(raw_dom, "zero_minipool_receipts", dom_label)
    zero_bps = _reth_req_nonneg_int(raw_dom, "zero_minipool_share_bps", dom_label)
    bundled_cnt = _reth_req_nonneg_int(raw_dom, "bundled_minipool_receipts", dom_label)
    bundled_bps = _reth_req_nonneg_int(raw_dom, "bundled_minipool_share_bps", dom_label)
    single_cnt = _reth_req_nonneg_int(raw_dom, "single_minipool_receipts", dom_label)
    single_bps = _reth_req_nonneg_int(raw_dom, "single_minipool_share_bps", dom_label)
    cov01_cnt = _reth_req_nonneg_int(raw_dom, "packed_0d_1d_coverage_receipts", dom_label)
    cov01_bps = _reth_req_nonneg_int(raw_dom, "packed_0d_1d_coverage_bps", dom_label)
    cov012_cnt = _reth_req_nonneg_int(raw_dom, "packed_0d_1d_2d_coverage_receipts", dom_label)
    cov012_bps = _reth_req_nonneg_int(raw_dom, "packed_0d_1d_2d_coverage_bps", dom_label)
    dom_bucket = raw_dom.get("dominant_minipool_bucket")
    if (
        zero_cnt != c0
        or zero_bps != _inflow_share_bps(c0, total_receipts)
        or bundled_cnt != bundled
        or bundled_bps != _inflow_share_bps(bundled, total_receipts)
        or single_cnt != c1
        or single_bps != _inflow_share_bps(c1, total_receipts)
        or cov01_cnt != cov_01
        or cov01_bps != _inflow_share_bps(cov_01, total_receipts)
        or cov012_cnt != cov_012
        or cov012_bps != _inflow_share_bps(cov_012, total_receipts)
        or dom_bucket != expected_dom
    ):
        raise ValueError(f"{dom_label} conflicts with inflow_buckets counts")

    dominance_out = {
        "total_receipts": total_receipts,
        "zero_minipool_receipts": zero_cnt,
        "zero_minipool_share_bps": zero_bps,
        "bundled_minipool_receipts": bundled_cnt,
        "bundled_minipool_share_bps": bundled_bps,
        "single_minipool_receipts": single_cnt,
        "single_minipool_share_bps": single_bps,
        "packed_0d_1d_coverage_receipts": cov01_cnt,
        "packed_0d_1d_coverage_bps": cov01_bps,
        "packed_0d_1d_2d_coverage_receipts": cov012_cnt,
        "packed_0d_1d_2d_coverage_bps": cov012_bps,
        "dominant_minipool_bucket": dom_bucket,
    }
    return buckets_out, dominance_out


def _validate_inflow_burn_clustering(
    raw: Any,
    *,
    expected_block_span: int,
    min_total_burns: int,
    label: str,
) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _INFLOW_BURN_CLUSTERING_KEYS:
        raise ValueError(f"{label} must carry exact burn_clustering keys")
    tb = _reth_req_nonneg_int(raw, "total_burns", label)
    ub = _reth_req_nonneg_int(raw, "unique_burn_blocks", label)
    mb = _reth_req_nonneg_int(raw, "multi_burn_blocks", label)
    ti0 = _reth_req_nonneg_int(raw, "tx_index_0_count", label)
    ti13 = _reth_req_nonneg_int(raw, "tx_index_1_to_3_count", label)
    ti410 = _reth_req_nonneg_int(raw, "tx_index_4_to_10_count", label)
    tigt10 = _reth_req_nonneg_int(raw, "tx_index_gt_10_count", label)
    span = _reth_req_nonneg_int(raw, "block_span", label)
    rate_bps = _reth_req_nonneg_int(raw, "burns_per_1000_blocks_bps", label)
    if (
        tb < min_total_burns
        or span != expected_block_span
        or ub > tb
        or ub > span
        or mb > ub
        or ub + mb > tb
        or (tb > ub) != (mb > 0)
        or ti0 + ti13 + ti410 + tigt10 != tb
        or rate_bps != (tb * 1_000 * 10_000) // span
    ):
        raise ValueError(f"{label} burn_clustering invariants violated")
    return {
        "total_burns": tb,
        "unique_burn_blocks": ub,
        "multi_burn_blocks": mb,
        "tx_index_0_count": ti0,
        "tx_index_1_to_3_count": ti13,
        "tx_index_4_to_10_count": ti410,
        "tx_index_gt_10_count": tigt10,
        "block_span": span,
        "burns_per_1000_blocks_bps": rate_bps,
    }


def _validate_inflow_counterfactual_entry(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _INFLOW_CF_ENTRY_KEYS:
        raise ValueError(f"{label} must carry exact counterfactual entry keys")
    evaluated = _reth_req_nonneg_int(raw, "receipts_evaluated", label)
    beats = _reth_req_nonneg_int(raw, "gas_beats_observed_count", label)
    share_bps = _reth_req_nonneg_int(raw, "gas_beats_observed_share_bps", label)
    if beats > evaluated or share_bps != _inflow_share_bps(beats, evaluated):
        raise ValueError(f"{label} gas_beats_observed count/share inconsistent")
    med_delta = raw.get("median_gas_delta")
    if evaluated == 0:
        if med_delta is not None:
            raise ValueError(f"{label}.median_gas_delta must be null when receipts_evaluated=0")
    elif type(med_delta) is not int:
        raise ValueError(f"{label}.median_gas_delta must be a strict int")
    bf_str = _reth_req_uint_str(raw, "total_base_fee_savings_wei", label)
    eff_str = _reth_req_uint_str(raw, "total_effective_fee_savings_wei", label)
    elev_str = _reth_req_uint_str(raw, "elevated_base_fee_ge_0_3_gwei_savings_wei", label)
    bf_val, eff_val, elev_val = int(bf_str), int(eff_str), int(elev_str)
    if not (0 <= elev_val <= bf_val <= eff_val):
        raise ValueError(f"{label} savings ordering violated")
    if beats == 0 and (bf_val != 0 or eff_val != 0 or elev_val != 0):
        raise ValueError(f"{label} non-zero savings with gas_beats_observed_count=0")
    return {
        "receipts_evaluated": evaluated,
        "gas_beats_observed_count": beats,
        "gas_beats_observed_share_bps": share_bps,
        "median_gas_delta": med_delta,
        "total_base_fee_savings_wei": bf_str,
        "total_effective_fee_savings_wei": eff_str,
        "elevated_base_fee_ge_0_3_gwei_savings_wei": elev_str,
    }


def _validate_inflow_counterfactual(
    raw: Any,
    *,
    buckets: dict[str, dict[str, Any]],
    expected_cov_012: int,
    label: str,
) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _INFLOW_CF_KEYS:
        raise ValueError(f"{label} must carry exact counterfactual_packed_gas_edge keys")
    if raw.get("is_counterfactual") is not True:
        raise ValueError(f"{label}.is_counterfactual must be true")
    if raw.get("executable_profit_guarantee") is not False:
        raise ValueError(f"{label}.executable_profit_guarantee must be false")
    disclaimer = _validate_clean_nonempty_str(raw.get("disclaimer"), f"{label}.disclaimer")
    elev_thresh = _reth_req_nonneg_int(raw, "elevated_base_fee_threshold_wei", label)
    if elev_thresh != _INFLOW_ELEVATED_BASE_FEE_WEI:
        raise ValueError(
            f"{label}.elevated_base_fee_threshold_wei must be {_INFLOW_ELEVATED_BASE_FEE_WEI}"
        )
    raw_rc = raw.get("route_class_evaluated_counts")
    if not isinstance(raw_rc, dict) or set(raw_rc) != _INFLOW_CF_ROUTE_CLASS_SET:
        raise ValueError(f"{label}.route_class_evaluated_counts must carry exact 3 route classes")
    rc_counts = {
        rc: _reth_req_nonneg_int(raw_rc, rc, f"{label}.route_class_evaluated_counts")
        for rc in _INFLOW_CF_ROUTE_CLASSES
    }
    raw_by_bucket = raw.get("by_bucket")
    if not isinstance(raw_by_bucket, dict) or set(raw_by_bucket) != _INFLOW_PACKED_BUCKET_SET:
        raise ValueError(f"{label}.by_bucket must carry exact 0d/1d/2d keys")

    by_bucket_out: dict[str, dict[str, Any]] = {}
    sum_eval = sum_beats = sum_bf = sum_eff = sum_elev = 0
    for b_name in _INFLOW_PACKED_BUCKETS:
        entry = _validate_inflow_counterfactual_entry(
            raw_by_bucket[b_name], f"{label}.by_bucket.{b_name}"
        )
        if entry["receipts_evaluated"] != buckets[b_name]["receipts_count"]:
            raise ValueError(
                f"{label}.by_bucket.{b_name}.receipts_evaluated conflicts with inflow_buckets"
            )
        by_bucket_out[b_name] = entry
        sum_eval += entry["receipts_evaluated"]
        sum_beats += entry["gas_beats_observed_count"]
        sum_bf += int(entry["total_base_fee_savings_wei"])
        sum_eff += int(entry["total_effective_fee_savings_wei"])
        sum_elev += int(entry["elevated_base_fee_ge_0_3_gwei_savings_wei"])

    total_entry = _validate_inflow_counterfactual_entry(
        raw.get("0d_to_2d_total"), f"{label}.0d_to_2d_total"
    )
    if (
        total_entry["receipts_evaluated"] != expected_cov_012
        or total_entry["receipts_evaluated"] != sum_eval
        or sum(rc_counts.values()) != expected_cov_012
        or total_entry["gas_beats_observed_count"] != sum_beats
        or int(total_entry["total_base_fee_savings_wei"]) != sum_bf
        or int(total_entry["total_effective_fee_savings_wei"]) != sum_eff
        or int(total_entry["elevated_base_fee_ge_0_3_gwei_savings_wei"]) != sum_elev
    ):
        raise ValueError(f"{label}.0d_to_2d_total conflicts with by_bucket or coverage sums")

    return {
        "is_counterfactual": True,
        "executable_profit_guarantee": False,
        "disclaimer": disclaimer,
        "elevated_base_fee_threshold_wei": elev_thresh,
        "route_class_evaluated_counts": rc_counts,
        "by_bucket": by_bucket_out,
        "0d_to_2d_total": total_entry,
    }


def _ingest_reth_inflow_backtest(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(path, hash_key="report_sha256", label="reth inflow backtest")
    _require_nested_non_authority(doc, "reth inflow backtest", require_direct_gate_false=True)
    _require_locked_non_authority(doc, "reth inflow backtest")
    label = "reth_inflow_backtest"
    if doc.get("schema") != _INFLOW_BACKTEST_SCHEMA:
        raise ValueError(f"{label}.schema must be {_INFLOW_BACKTEST_SCHEMA!r}")
    chain_id = _reth_req_nonneg_int(doc, "chain_id", label)
    if chain_id != 1:
        raise ValueError(f"{label}.chain_id must be 1")
    requests_used = _reth_req_nonneg_int(doc, "requests_used", label)
    if requests_used != 0:
        raise ValueError(f"{label}.requests_used must be 0")
    from_block = _reth_req_nonneg_int(doc, "from_block", label)
    to_block = _reth_req_nonneg_int(doc, "to_block", label)
    block_span = _reth_req_nonneg_int(doc, "block_span", label)
    if from_block > to_block or block_span != to_block - from_block + 1:
        raise ValueError(f"{label} invalid block bounds or block_span")
    panel_sha256 = _reth_req_sha256(doc, "panel_sha256", label)

    gas_model = _validate_inflow_gas_model(doc.get("gas_model"), f"{label}.gas_model")
    inflow_buckets, inflow_dominance = _validate_inflow_buckets_and_dominance(
        doc.get("inflow_buckets"), doc.get("inflow_dominance"), label
    )
    burn_clustering = _validate_inflow_burn_clustering(
        doc.get("burn_clustering"),
        expected_block_span=block_span,
        min_total_burns=inflow_dominance["total_receipts"],
        label=f"{label}.burn_clustering",
    )
    counterfactual = _validate_inflow_counterfactual(
        doc.get("counterfactual_packed_gas_edge"),
        buckets=inflow_buckets,
        expected_cov_012=inflow_dominance["packed_0d_1d_2d_coverage_receipts"],
        label=f"{label}.counterfactual_packed_gas_edge",
    )

    return {
        "available": True,
        "schema": _INFLOW_BACKTEST_SCHEMA,
        "report_sha256": doc["report_sha256"],
        "chain_id": 1,
        "requests_used": 0,
        "from_block": from_block,
        "to_block": to_block,
        "block_span": block_span,
        "panel_sha256": panel_sha256,
        "gas_model": gas_model,
        "inflow_dominance": inflow_dominance,
        "inflow_buckets": inflow_buckets,
        "burn_clustering": burn_clustering,
        "counterfactual_packed_gas_edge": counterfactual,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _validate_deposit_probe_provenance(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _DEPOSIT_PROBE_PROVENANCE_KEYS:
        raise ValueError(f"{label} must carry exact provenance keys")
    chain_id = _reth_req_nonneg_int(raw, "chain_id", label)
    if chain_id != 1:
        raise ValueError(f"{label}.chain_id must be 1")
    rpc_url = _validate_clean_nonempty_str(raw.get("rpc_url_redacted"), f"{label}.rpc_url_redacted")
    if not rpc_url.startswith("https://") or any(ch.isspace() or ch in "?#@" for ch in rpc_url):
        raise ValueError(f"{label}.rpc_url_redacted must be a redacted https URL")
    storage_addr = raw.get("rocket_storage_address")
    if storage_addr != _DEPOSIT_PROBE_ROCKET_STORAGE:
        raise ValueError(f"{label}.rocket_storage_address mismatch")
    dp_addr = raw.get("deposit_pool_address")
    if (
        type(dp_addr) is not str
        or _DEPOSIT_PROBE_ADDR_RE.fullmatch(dp_addr) is None
        or dp_addr == _DEPOSIT_PROBE_ZERO_ADDR
    ):
        raise ValueError(f"{label}.deposit_pool_address must be a non-zero lowercase hex address")
    reth_addr = raw.get("reth_address")
    if reth_addr != _DEPOSIT_PROBE_RETH_ADDRESS:
        raise ValueError(f"{label}.reth_address mismatch")
    from_block = _reth_req_nonneg_int(raw, "from_block", label)
    to_block = _reth_req_nonneg_int(raw, "to_block", label)
    block_span = _reth_req_nonneg_int(raw, "block_span", label)
    if from_block > to_block or block_span != to_block - from_block + 1:
        raise ValueError(f"{label} invalid block bounds or block_span")
    to_block_hash = raw.get("to_block_hash")
    if (
        type(to_block_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(to_block_hash) is None
        or to_block_hash == _DEPOSIT_PROBE_ZERO_HASH32
    ):
        raise ValueError(f"{label}.to_block_hash must be a non-zero lowercase 32-byte hex hash")
    to_block_ts = _reth_req_nonneg_int(raw, "to_block_timestamp", label)
    if to_block_ts < 1:
        raise ValueError(f"{label}.to_block_timestamp must be >= 1")
    requests_used = _reth_req_nonneg_int(raw, "requests_used", label)
    if requests_used < 1:
        raise ValueError(f"{label}.requests_used must be >= 1")
    rpc_cost = _reth_req_nonneg_int(raw, "rpc_cost_usd_micros", label)
    if rpc_cost != 0:
        raise ValueError(f"{label}.rpc_cost_usd_micros must be 0")
    evidence_count = _reth_req_nonneg_int(raw, "evidence_count", label)
    if not (1 <= evidence_count <= requests_used):
        raise ValueError(f"{label}.evidence_count out of bounds")
    evidence_digest = _reth_req_sha256(raw, "evidence_digest_sha256", label)
    return {
        "chain_id": 1,
        "rpc_url_redacted": rpc_url,
        "rocket_storage_address": _DEPOSIT_PROBE_ROCKET_STORAGE,
        "deposit_pool_address": dp_addr,
        "reth_address": _DEPOSIT_PROBE_RETH_ADDRESS,
        "from_block": from_block,
        "to_block": to_block,
        "to_block_hash": to_block_hash,
        "to_block_timestamp": to_block_ts,
        "block_span": block_span,
        "requests_used": requests_used,
        "rpc_cost_usd_micros": 0,
        "evidence_count": evidence_count,
        "evidence_digest_sha256": evidence_digest,
    }


def _validate_deposit_probe_current_state(raw: Any, label: str) -> dict[str, str]:
    if not isinstance(raw, dict) or set(raw) != _DEPOSIT_PROBE_CURRENT_STATE_KEYS:
        raise ValueError(f"{label} must carry exact current_state keys")
    bal = _reth_req_uint_str(raw, "deposit_pool_balance_wei", label)
    exc = _reth_req_uint_str(raw, "deposit_pool_excess_balance_wei", label)
    coll = _reth_req_uint_str(raw, "reth_total_collateral_wei", label)
    rate = _reth_req_uint_str(raw, "exchange_rate_wad", label)
    burnable = _reth_req_uint_str(raw, "max_burnable_reth_wei", label)
    rate_int = int(rate, 10)
    if rate_int < 1:
        raise ValueError(f"{label}.exchange_rate_wad must be >= 1")
    expected_burnable = str((int(coll, 10) * _DEPOSIT_PROBE_WAD) // rate_int)
    if burnable != expected_burnable:
        raise ValueError(f"{label}.max_burnable_reth_wei conflicts with collateral/exchange_rate")
    return {
        "deposit_pool_balance_wei": bal,
        "deposit_pool_excess_balance_wei": exc,
        "reth_total_collateral_wei": coll,
        "exchange_rate_wad": rate,
        "max_burnable_reth_wei": burnable,
    }


def _validate_deposit_probe_summaries(
    raw_ds: Any, raw_lag: Any, label: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    ds_label = f"{label}.deposit_summary"
    lag_label = f"{label}.capture_lag_summary"
    if not isinstance(raw_ds, dict) or set(raw_ds) != _DEPOSIT_PROBE_DEPOSIT_SUMMARY_KEYS:
        raise ValueError(f"{ds_label} must carry exact keys")
    if not isinstance(raw_lag, dict) or set(raw_lag) != _DEPOSIT_PROBE_CAPTURE_LAG_KEYS:
        raise ValueError(f"{lag_label} must carry exact keys")

    total_dep = _reth_req_nonneg_int(raw_ds, "total_deposits", ds_label)
    whale_dep = _reth_req_nonneg_int(raw_ds, "whale_deposits_ge_threshold", ds_label)
    if whale_dep > total_dep:
        raise ValueError(f"{ds_label}.whale_deposits_ge_threshold exceeds total_deposits")
    whale_thresh_str = _reth_req_uint_str(raw_ds, "whale_threshold_eth_wei", ds_label)
    whale_thresh = int(whale_thresh_str, 10)
    if whale_thresh < 1:
        raise ValueError(f"{ds_label}.whale_threshold_eth_wei must be >= 1")
    total_dep_eth_str = _reth_req_uint_str(raw_ds, "total_deposit_eth_wei", ds_label)
    total_dep_eth = int(total_dep_eth_str, 10)
    med_dep_str = _reth_opt_uint_str(raw_ds, "median_deposit_eth_wei", ds_label)
    max_dep_str = _reth_opt_uint_str(raw_ds, "max_deposit_eth_wei", ds_label)
    total_burns = _reth_req_nonneg_int(raw_ds, "total_burns_in_window", ds_label)
    total_burn_eth_str = _reth_req_uint_str(raw_ds, "total_burn_eth_wei", ds_label)

    if total_dep == 0:
        if (
            total_dep_eth != 0
            or med_dep_str is not None
            or max_dep_str is not None
            or whale_dep != 0
        ):
            raise ValueError(f"{ds_label} empty deposit summary must have zero totals and nulls")
    else:
        if med_dep_str is None or max_dep_str is None:
            raise ValueError(f"{ds_label} non-empty deposit summary requires median and max")
        med_dep = int(med_dep_str, 10)
        max_dep = int(max_dep_str, 10)
        if not (0 <= med_dep <= max_dep <= total_dep_eth):
            raise ValueError(f"{ds_label} deposit size ordering violated")
        if total_dep == 1 and not (med_dep == max_dep == total_dep_eth):
            raise ValueError(f"{ds_label} single deposit must have median == max == total")
        if whale_dep > 0 and (max_dep < whale_thresh or total_dep_eth < whale_dep * whale_thresh):
            raise ValueError(f"{ds_label} whale count conflicts with deposit amounts")
    if total_burns == 0 and total_burn_eth_str != "0":
        raise ValueError(f"{ds_label} non-zero burn ETH with zero burns")

    max_lag = _reth_req_nonneg_int(raw_lag, "max_lag_blocks", lag_label)
    if not (_DEPOSIT_PROBE_MAX_LAG_MIN <= max_lag <= _DEPOSIT_PROBE_MAX_LAG_MAX):
        raise ValueError(
            f"{lag_label}.max_lag_blocks must be in "
            f"{_DEPOSIT_PROBE_MAX_LAG_MIN}..{_DEPOSIT_PROBE_MAX_LAG_MAX}"
        )
    paired = _reth_req_nonneg_int(raw_lag, "paired_deposits", lag_label)
    unpaired = _reth_req_nonneg_int(raw_lag, "unpaired_beyond_horizon", lag_label)
    h0 = _reth_req_nonneg_int(raw_lag, "paired_same_block_h0", lag_label)
    w1 = _reth_req_nonneg_int(raw_lag, "paired_within_1_block", lag_label)
    w5 = _reth_req_nonneg_int(raw_lag, "paired_within_5_blocks", lag_label)
    h0_bps = _reth_req_bps_int(raw_lag, "same_block_backrun_share_bps", lag_label)
    w1_bps = _reth_req_bps_int(raw_lag, "within_1_block_capture_share_bps", lag_label)
    w5_bps = _reth_req_bps_int(raw_lag, "within_5_block_capture_share_bps", lag_label)
    whale_h0 = _reth_req_nonneg_int(raw_lag, "whale_paired_same_block_h0", lag_label)
    whale_h0_bps = _reth_req_bps_int(raw_lag, "whale_same_block_share_bps", lag_label)

    if (
        not (0 <= h0 <= w1 <= w5 <= paired <= total_dep)
        or paired + unpaired != total_dep
        or whale_h0 > whale_dep
        or whale_h0 > h0
        or (total_burns == 0 and paired != 0)
        or (max_lag <= 1 and w1 != paired)
        or (max_lag <= 5 and w5 != paired)
        or h0_bps != _inflow_share_bps(h0, total_dep)
        or w1_bps != _inflow_share_bps(w1, total_dep)
        or w5_bps != _inflow_share_bps(w5, total_dep)
        or whale_h0_bps != _inflow_share_bps(whale_h0, whale_dep)
    ):
        raise ValueError(f"{lag_label} count or share invariants violated")

    lag_stats = _validate_closeout_gas_quantiles(
        raw_lag.get("lag_blocks_stats"), f"{lag_label}.lag_blocks_stats"
    )
    if lag_stats["n"] != paired:
        raise ValueError(f"{lag_label}.lag_blocks_stats.n conflicts with paired_deposits")
    if paired > 0:
        s_min = lag_stats["min"]
        s_max = lag_stats["max"]
        if (
            type(s_min) is not int
            or type(s_max) is not int
            or s_max > max_lag
            or (h0 > 0) != (s_min == 0)
            or (h0 == paired) != (s_max == 0)
            or (w1 > 0) != (s_min <= 1)
            or (w1 == paired) != (s_max <= 1)
            or (w5 > 0) != (s_min <= 5)
            or (w5 == paired) != (s_max <= 5)
        ):
            raise ValueError(f"{lag_label}.lag_blocks_stats conflicts with lag counts/horizon")

    ds_out = {
        "total_deposits": total_dep,
        "whale_deposits_ge_threshold": whale_dep,
        "whale_threshold_eth_wei": whale_thresh_str,
        "total_deposit_eth_wei": total_dep_eth_str,
        "median_deposit_eth_wei": med_dep_str,
        "max_deposit_eth_wei": max_dep_str,
        "total_burns_in_window": total_burns,
        "total_burn_eth_wei": total_burn_eth_str,
    }
    lag_out = {
        "max_lag_blocks": max_lag,
        "paired_deposits": paired,
        "unpaired_beyond_horizon": unpaired,
        "paired_same_block_h0": h0,
        "paired_within_1_block": w1,
        "paired_within_5_blocks": w5,
        "same_block_backrun_share_bps": h0_bps,
        "within_1_block_capture_share_bps": w1_bps,
        "within_5_block_capture_share_bps": w5_bps,
        "whale_paired_same_block_h0": whale_h0,
        "whale_same_block_share_bps": whale_h0_bps,
        "lag_blocks_stats": lag_stats,
    }
    return ds_out, lag_out


def _ingest_reth_deposit_probe(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(path, hash_key="report_sha256", label="reth deposit probe")
    _require_nested_non_authority(doc, "reth deposit probe", require_direct_gate_false=True)
    _require_locked_non_authority(doc, "reth deposit probe")
    label = "reth_deposit_probe"
    if doc.get("schema") != _DEPOSIT_PROBE_SCHEMA:
        raise ValueError(f"{label}.schema must be {_DEPOSIT_PROBE_SCHEMA!r}")
    provenance = _validate_deposit_probe_provenance(doc.get("provenance"), f"{label}.provenance")
    if "evidence" in doc:
        raw_ev = doc["evidence"]
        if (
            not isinstance(raw_ev, list)
            or len(raw_ev) != provenance["evidence_count"]
            or sha256_hex(canonical_json(raw_ev)) != provenance["evidence_digest_sha256"]
        ):
            raise ValueError(f"{label}.evidence conflicts with provenance evidence digest/count")
    current_state = _validate_deposit_probe_current_state(
        doc.get("current_state"), f"{label}.current_state"
    )
    deposit_summary, capture_lag_summary = _validate_deposit_probe_summaries(
        doc.get("deposit_summary"), doc.get("capture_lag_summary"), label
    )
    return {
        "available": True,
        "schema": _DEPOSIT_PROBE_SCHEMA,
        "report_sha256": doc["report_sha256"],
        "provenance": provenance,
        "current_state": current_state,
        "deposit_summary": deposit_summary,
        "capture_lag_summary": capture_lag_summary,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _validate_minipool_scan_provenance(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _MINIPOOL_SCAN_PROVENANCE_KEYS:
        raise ValueError(f"{label} must carry exact provenance keys")
    chain_id = _reth_req_nonneg_int(raw, "chain_id", label)
    if chain_id != 1:
        raise ValueError(f"{label}.chain_id must be 1")
    rpc_url = _validate_clean_nonempty_str(raw.get("rpc_url_redacted"), f"{label}.rpc_url_redacted")
    if not rpc_url.startswith("https://") or any(ch.isspace() or ch in "?#@" for ch in rpc_url):
        raise ValueError(f"{label}.rpc_url_redacted must be a redacted https URL")
    if raw.get("rocket_storage_address") != _DEPOSIT_PROBE_ROCKET_STORAGE:
        raise ValueError(f"{label}.rocket_storage_address mismatch")
    mm_addr = raw.get("minipool_manager_address")
    dp_addr = raw.get("deposit_pool_address")
    if (
        type(mm_addr) is not str
        or _DEPOSIT_PROBE_ADDR_RE.fullmatch(mm_addr) is None
        or mm_addr == _DEPOSIT_PROBE_ZERO_ADDR
    ):
        raise ValueError(
            f"{label}.minipool_manager_address must be a non-zero lowercase hex address"
        )
    if (
        type(dp_addr) is not str
        or _DEPOSIT_PROBE_ADDR_RE.fullmatch(dp_addr) is None
        or dp_addr == _DEPOSIT_PROBE_ZERO_ADDR
    ):
        raise ValueError(f"{label}.deposit_pool_address must be a non-zero lowercase hex address")
    if raw.get("reth_address") != _DEPOSIT_PROBE_RETH_ADDRESS:
        raise ValueError(f"{label}.reth_address mismatch")
    if raw.get("multicall3_address") != _MINIPOOL_SCAN_MULTICALL3:
        raise ValueError(f"{label}.multicall3_address mismatch")
    block_number = _reth_req_nonneg_int(raw, "block_number", label)
    block_hash = raw.get("block_hash")
    if (
        type(block_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(block_hash) is None
        or block_hash == _DEPOSIT_PROBE_ZERO_HASH32
    ):
        raise ValueError(f"{label}.block_hash must be a non-zero lowercase 32-byte hex hash")
    block_ts = _reth_req_nonneg_int(raw, "block_timestamp", label)
    if block_ts < 1:
        raise ValueError(f"{label}.block_timestamp must be >= 1")
    base_fee_str = _reth_req_uint_str(raw, "base_fee_per_gas_wei", label)
    scan_mode = _validate_clean_nonempty_str(raw.get("scan_mode"), f"{label}.scan_mode")
    if scan_mode not in _MINIPOOL_SCAN_MODES:
        raise ValueError(f"{label}.scan_mode must be 'latest' or 'strided'")
    sample_req = _reth_req_nonneg_int(raw, "sample_count_requested", label)
    if not (_MINIPOOL_SCAN_SAMPLE_MIN <= sample_req <= _MINIPOOL_SCAN_SAMPLE_MAX):
        raise ValueError(
            f"{label}.sample_count_requested must be in "
            f"{_MINIPOOL_SCAN_SAMPLE_MIN}..{_MINIPOOL_SCAN_SAMPLE_MAX}"
        )
    requests_used = _reth_req_nonneg_int(raw, "requests_used", label)
    if requests_used < 1:
        raise ValueError(f"{label}.requests_used must be >= 1")
    rpc_cost = _reth_req_nonneg_int(raw, "rpc_cost_usd_micros", label)
    if rpc_cost != 0:
        raise ValueError(f"{label}.rpc_cost_usd_micros must be 0")
    evidence_count = _reth_req_nonneg_int(raw, "evidence_count", label)
    if not (1 <= evidence_count <= requests_used):
        raise ValueError(f"{label}.evidence_count out of bounds")
    evidence_digest = _reth_req_sha256(raw, "evidence_digest_sha256", label)
    return {
        "chain_id": 1,
        "rpc_url_redacted": rpc_url,
        "rocket_storage_address": _DEPOSIT_PROBE_ROCKET_STORAGE,
        "minipool_manager_address": mm_addr,
        "deposit_pool_address": dp_addr,
        "reth_address": _DEPOSIT_PROBE_RETH_ADDRESS,
        "multicall3_address": _MINIPOOL_SCAN_MULTICALL3,
        "block_number": block_number,
        "block_hash": block_hash,
        "block_timestamp": block_ts,
        "base_fee_per_gas_wei": base_fee_str,
        "scan_mode": scan_mode,
        "sample_count_requested": sample_req,
        "requests_used": requests_used,
        "rpc_cost_usd_micros": 0,
        "evidence_count": evidence_count,
        "evidence_digest_sha256": evidence_digest,
    }


def _validate_minipool_scan_network_state(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _MINIPOOL_SCAN_NETWORK_STATE_KEYS:
        raise ValueError(f"{label} must carry exact network_state keys")
    total_mp = _reth_req_nonneg_int(raw, "total_minipools_on_chain", label)
    staking_mp = _reth_req_nonneg_int(raw, "staking_minipools_on_chain", label)
    if staking_mp > total_mp:
        raise ValueError(f"{label}.staking_minipools_on_chain exceeds total_minipools_on_chain")
    dp_bal = _reth_req_uint_str(raw, "deposit_pool_balance_wei", label)
    dp_exc = _reth_req_uint_str(raw, "deposit_pool_excess_balance_wei", label)
    coll = _reth_req_uint_str(raw, "reth_total_collateral_wei", label)
    rate = _reth_req_uint_str(raw, "exchange_rate_wad", label)
    burnable = _reth_req_uint_str(raw, "existing_max_burnable_reth_wei", label)
    rate_int = int(rate, 10)
    if rate_int < 1:
        raise ValueError(f"{label}.exchange_rate_wad must be >= 1")
    expected_burnable = str((int(coll, 10) * _DEPOSIT_PROBE_WAD) // rate_int)
    if burnable != expected_burnable:
        raise ValueError(
            f"{label}.existing_max_burnable_reth_wei conflicts with collateral/exchange_rate"
        )
    return {
        "total_minipools_on_chain": total_mp,
        "staking_minipools_on_chain": staking_mp,
        "deposit_pool_balance_wei": dp_bal,
        "deposit_pool_excess_balance_wei": dp_exc,
        "reth_total_collateral_wei": coll,
        "exchange_rate_wad": rate,
        "existing_max_burnable_reth_wei": burnable,
    }


def _validate_minipool_scan_summary_and_candidates(
    raw_ss: Any,
    raw_top: Any,
    *,
    sample_count_requested: int,
    total_minipools_on_chain: int,
    base_fee_wei: int,
    exchange_rate_wad: int,
    label: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    ss_label = f"{label}.scan_summary"
    top_label = f"{label}.top_candidates"
    if not isinstance(raw_ss, dict) or set(raw_ss) != _MINIPOOL_SCAN_SUMMARY_KEYS:
        raise ValueError(f"{ss_label} must carry exact scan_summary keys")

    sampled = _reth_req_nonneg_int(raw_ss, "minipools_sampled", ss_label)
    failures = _reth_req_nonneg_int(raw_ss, "multicall_failures", ss_label)
    staking = _reth_req_nonneg_int(raw_ss, "staking_sampled", ss_label)
    non_fin = _reth_req_nonneg_int(raw_ss, "non_finalised_staking_sampled", ss_label)
    nonzero = _reth_req_nonneg_int(raw_ss, "with_nonzero_eth_balance", ss_label)
    excl_refund = _reth_req_nonneg_int(raw_ss, "excluded_refund_only_count", ss_label)
    excl_8eth = _reth_req_nonneg_int(raw_ss, "excluded_above_8eth_count", ss_label)
    eligible = _reth_req_nonneg_int(raw_ss, "eligible_rewards_only_count", ss_label)
    emp_1st = _reth_req_nonneg_int(raw_ss, "empirical_first_minipool_gas", ss_label)
    emp_add = _reth_req_nonneg_int(raw_ss, "empirical_additional_minipool_gas", ss_label)
    above_be = _reth_req_nonneg_int(
        raw_ss, "candidates_above_1st_mp_gas_breakeven_100bps", ss_label
    )

    if (
        sampled > sample_count_requested
        or sampled > total_minipools_on_chain
        or failures > sampled
        or staking > sampled - failures
        or non_fin > staking
        or nonzero > non_fin
        or excl_refund + excl_8eth + eligible != nonzero
        or emp_1st != _MINIPOOL_SCAN_EMPIRICAL_1ST_GAS
        or emp_add != _MINIPOOL_SCAN_EMPIRICAL_ADD_GAS
        or above_be > eligible
    ):
        raise ValueError(f"{ss_label} funnel, gas constants, or breakeven invariants violated")

    tot_dist_s = _reth_req_uint_str(raw_ss, "total_distributable_eth_wei", ss_label)
    tot_proto_s = _reth_req_uint_str(raw_ss, "total_protocol_share_eth_wei", ss_label)
    top_1_s = _reth_req_uint_str(raw_ss, "top_1_protocol_share_eth_wei", ss_label)
    top_2_s = _reth_req_uint_str(raw_ss, "top_2_protocol_share_eth_wei", ss_label)
    top_8_s = _reth_req_uint_str(raw_ss, "top_8_protocol_share_eth_wei", ss_label)
    top_8_reth_s = _reth_req_uint_str(raw_ss, "top_8_max_additional_burnable_reth_wei", ss_label)
    min_share_s = _reth_req_uint_str(
        raw_ss, "min_protocol_share_to_cover_1st_mp_gas_at_100bps_wei", ss_label
    )

    tot_dist = int(tot_dist_s, 10)
    tot_proto = int(tot_proto_s, 10)
    top_1 = int(top_1_s, 10)
    top_2 = int(top_2_s, 10)
    top_8 = int(top_8_s, 10)
    expected_min_share = _MINIPOOL_SCAN_EMPIRICAL_1ST_GAS * base_fee_wei * 100
    expected_top_8_reth = str((top_8 * _DEPOSIT_PROBE_WAD) // exchange_rate_wad)

    if (
        not (0 <= top_1 <= top_2 <= top_8 <= tot_proto <= tot_dist)
        or top_8_reth_s != expected_top_8_reth
        or min_share_s != str(expected_min_share)
    ):
        raise ValueError(f"{ss_label} protocol share ordering or derived values violated")
    if eligible == 0:
        if tot_dist != 0 or tot_proto != 0 or top_1 != 0 or top_2 != 0 or top_8 != 0:
            raise ValueError(f"{ss_label} empty eligible set must have zero totals")
    else:
        if tot_dist < eligible or tot_dist >= eligible * _MINIPOOL_SCAN_REWARDS_MAX_WEI:
            raise ValueError(f"{ss_label} total_distributable_eth_wei out of rewards-only bounds")
        if eligible == 1 and not (top_1 == top_2 == top_8 == tot_proto):
            raise ValueError(f"{ss_label} single eligible candidate must match top_1/top_2/top_8")
        if eligible <= 2 and not (top_2 == top_8 == tot_proto):
            raise ValueError(f"{ss_label} <=2 eligible candidates must match top_2/top_8")
        if eligible <= 8 and top_8 != tot_proto:
            raise ValueError(f"{ss_label} <=8 eligible candidates must match top_8")

    expected_len = min(eligible, _MINIPOOL_SCAN_MAX_TOP)
    if not isinstance(raw_top, list) or len(raw_top) != expected_len:
        raise ValueError(f"{top_label} must be a list of length {expected_len}")

    seen_indices: set[int] = set()
    seen_addrs: set[str] = set()
    prev_sort_key: tuple[int, str] | None = None
    proto_shares: list[int] = []
    dist_balances: list[int] = []
    pass_count = 0
    candidates_out: list[dict[str, Any]] = []

    for pos, row in enumerate(raw_top):
        row_label = f"{top_label}[{pos}]"
        if not isinstance(row, dict) or set(row) != _MINIPOOL_SCAN_CANDIDATE_KEYS:
            raise ValueError(f"{row_label} must carry exact candidate keys")
        idx = _reth_req_nonneg_int(row, "index", row_label)
        addr = row.get("address")
        if (
            idx >= total_minipools_on_chain
            or idx in seen_indices
            or type(addr) is not str
            or _DEPOSIT_PROBE_ADDR_RE.fullmatch(addr) is None
            or addr == _DEPOSIT_PROBE_ZERO_ADDR
            or addr in seen_addrs
        ):
            raise ValueError(f"{row_label} invalid or duplicate index/address")
        eth_s = _reth_req_uint_str(row, "eth_balance_wei", row_label)
        ref_s = _reth_req_uint_str(row, "node_refund_balance_wei", row_label)
        dist_s = _reth_req_uint_str(row, "distributable_balance_wei", row_label)
        proto_s = _reth_req_uint_str(row, "protocol_share_eth_wei", row_label)
        ndep_s = _reth_req_uint_str(row, "node_deposit_wei", row_label)
        udep_s = _reth_req_uint_str(row, "user_deposit_wei", row_label)
        fee_s = _reth_req_uint_str(row, "node_fee_wad", row_label)
        eth_bal = int(eth_s, 10)
        refund = int(ref_s, 10)
        dist = int(dist_s, 10)
        proto = int(proto_s, 10)
        if (
            eth_bal < 1
            or refund >= eth_bal
            or dist != eth_bal - refund
            or dist >= _MINIPOOL_SCAN_REWARDS_MAX_WEI
            or proto > dist
        ):
            raise ValueError(f"{row_label} distributable/protocol share invariants violated")
        sort_key = (-proto, addr)
        if prev_sort_key is not None and sort_key <= prev_sort_key:
            raise ValueError(f"{row_label} violates descending protocol_share_eth_wei ranking")
        prev_sort_key = sort_key
        seen_indices.add(idx)
        seen_addrs.add(addr)
        proto_shares.append(proto)
        dist_balances.append(dist)
        if proto > 0 and proto >= expected_min_share:
            pass_count += 1
        candidates_out.append(
            {
                "index": idx,
                "address": addr,
                "eth_balance_wei": eth_s,
                "node_refund_balance_wei": ref_s,
                "distributable_balance_wei": dist_s,
                "protocol_share_eth_wei": proto_s,
                "node_deposit_wei": ndep_s,
                "user_deposit_wei": udep_s,
                "node_fee_wad": fee_s,
            }
        )

    if (
        sum(proto_shares[:1]) != top_1
        or sum(proto_shares[:2]) != top_2
        or sum(proto_shares[:8]) != top_8
    ):
        raise ValueError(f"{top_label} top-k sums conflict with scan_summary")
    if eligible <= _MINIPOOL_SCAN_MAX_TOP:
        if (
            sum(dist_balances) != tot_dist
            or sum(proto_shares) != tot_proto
            or pass_count != above_be
        ):
            raise ValueError(f"{top_label} aggregates conflict with scan_summary")
    else:
        if sum(dist_balances) > tot_dist or sum(proto_shares) > tot_proto:
            raise ValueError(f"{top_label} sums exceed scan_summary totals")
        if pass_count < _MINIPOOL_SCAN_MAX_TOP:
            if above_be != pass_count:
                raise ValueError(f"{ss_label} breakeven count conflicts with top_candidates")
        elif not (_MINIPOOL_SCAN_MAX_TOP <= above_be <= eligible):
            raise ValueError(f"{ss_label} breakeven count out of bounds")

    summary_out = {
        "minipools_sampled": sampled,
        "multicall_failures": failures,
        "staking_sampled": staking,
        "non_finalised_staking_sampled": non_fin,
        "with_nonzero_eth_balance": nonzero,
        "excluded_refund_only_count": excl_refund,
        "excluded_above_8eth_count": excl_8eth,
        "eligible_rewards_only_count": eligible,
        "total_distributable_eth_wei": tot_dist_s,
        "total_protocol_share_eth_wei": tot_proto_s,
        "top_1_protocol_share_eth_wei": top_1_s,
        "top_2_protocol_share_eth_wei": top_2_s,
        "top_8_protocol_share_eth_wei": top_8_s,
        "top_8_max_additional_burnable_reth_wei": top_8_reth_s,
        "empirical_first_minipool_gas": emp_1st,
        "empirical_additional_minipool_gas": emp_add,
        "min_protocol_share_to_cover_1st_mp_gas_at_100bps_wei": min_share_s,
        "candidates_above_1st_mp_gas_breakeven_100bps": above_be,
    }
    return summary_out, candidates_out


def _ingest_reth_minipool_scan(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(path, hash_key="report_sha256", label="reth minipool scan")
    _require_nested_non_authority(doc, "reth minipool scan", require_direct_gate_false=True)
    _require_locked_non_authority(doc, "reth minipool scan")
    label = "reth_minipool_scan"
    if doc.get("schema") != _MINIPOOL_SCAN_SCHEMA:
        raise ValueError(f"{label}.schema must be {_MINIPOOL_SCAN_SCHEMA!r}")
    provenance = _validate_minipool_scan_provenance(doc.get("provenance"), f"{label}.provenance")
    if "evidence" in doc:
        raw_ev = doc["evidence"]
        if (
            not isinstance(raw_ev, list)
            or len(raw_ev) != provenance["evidence_count"]
            or sha256_hex(canonical_json(raw_ev)) != provenance["evidence_digest_sha256"]
        ):
            raise ValueError(f"{label}.evidence conflicts with provenance evidence digest/count")
    network_state = _validate_minipool_scan_network_state(
        doc.get("network_state"), f"{label}.network_state"
    )
    scan_summary, top_candidates = _validate_minipool_scan_summary_and_candidates(
        doc.get("scan_summary"),
        doc.get("top_candidates"),
        sample_count_requested=provenance["sample_count_requested"],
        total_minipools_on_chain=network_state["total_minipools_on_chain"],
        base_fee_wei=int(provenance["base_fee_per_gas_wei"], 10),
        exchange_rate_wad=int(network_state["exchange_rate_wad"], 10),
        label=label,
    )
    return {
        "available": True,
        "schema": _MINIPOOL_SCAN_SCHEMA,
        "report_sha256": doc["report_sha256"],
        "provenance": provenance,
        "network_state": network_state,
        "scan_summary": scan_summary,
        "top_candidates": top_candidates,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _validate_eip4895_probe_provenance(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _EIP4895_PROBE_PROVENANCE_KEYS:
        raise ValueError(f"{label} must carry exact provenance keys")
    chain_id = _reth_req_nonneg_int(raw, "chain_id", label)
    if chain_id != 1:
        raise ValueError(f"{label}.chain_id must be 1")
    rpc_url = _validate_clean_nonempty_str(raw.get("rpc_url_redacted"), f"{label}.rpc_url_redacted")
    if not rpc_url.startswith("https://") or any(ch.isspace() or ch in "?#@" for ch in rpc_url):
        raise ValueError(f"{label}.rpc_url_redacted must be a redacted https URL")
    if raw.get("rocket_storage_address") != _DEPOSIT_PROBE_ROCKET_STORAGE:
        raise ValueError(f"{label}.rocket_storage_address mismatch")
    mm_addr = raw.get("minipool_manager_address")
    if (
        type(mm_addr) is not str
        or _DEPOSIT_PROBE_ADDR_RE.fullmatch(mm_addr) is None
        or mm_addr == _DEPOSIT_PROBE_ZERO_ADDR
    ):
        raise ValueError(
            f"{label}.minipool_manager_address must be a non-zero lowercase hex address"
        )
    if raw.get("reth_address") != _DEPOSIT_PROBE_RETH_ADDRESS:
        raise ValueError(f"{label}.reth_address mismatch")
    if raw.get("multicall3_address") != _MINIPOOL_SCAN_MULTICALL3:
        raise ValueError(f"{label}.multicall3_address mismatch")
    from_block = _reth_req_nonneg_int(raw, "from_block", label)
    to_block = _reth_req_nonneg_int(raw, "to_block", label)
    if from_block > to_block:
        raise ValueError(f"{label}.from_block exceeds to_block")
    from_hash = raw.get("from_block_hash")
    to_hash = raw.get("to_block_hash")
    if (
        type(from_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(from_hash) is None
        or from_hash == _DEPOSIT_PROBE_ZERO_HASH32
    ):
        raise ValueError(f"{label}.from_block_hash must be a non-zero lowercase 32-byte hex hash")
    if (
        type(to_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(to_hash) is None
        or to_hash == _DEPOSIT_PROBE_ZERO_HASH32
    ):
        raise ValueError(f"{label}.to_block_hash must be a non-zero lowercase 32-byte hex hash")
    if from_block == to_block and from_hash != to_hash:
        raise ValueError(f"{label}.from_block_hash must equal to_block_hash for 1-block window")
    if from_block < to_block and from_hash == to_hash:
        raise ValueError(f"{label}.from_block_hash must differ from to_block_hash across blocks")
    to_ts = _reth_req_nonneg_int(raw, "to_block_timestamp", label)
    if to_ts < 1:
        raise ValueError(f"{label}.to_block_timestamp must be >= 1")
    block_count = _reth_req_nonneg_int(raw, "block_count", label)
    if (
        not (_EIP4895_PROBE_BLOCK_COUNT_MIN <= block_count <= _EIP4895_PROBE_BLOCK_COUNT_MAX)
        or block_count != to_block - from_block + 1
    ):
        raise ValueError(f"{label}.block_count invalid or conflicts with from_block..to_block")
    requests_used = _reth_req_nonneg_int(raw, "requests_used", label)
    if requests_used < 1:
        raise ValueError(f"{label}.requests_used must be >= 1")
    rpc_cost = _reth_req_nonneg_int(raw, "rpc_cost_usd_micros", label)
    if rpc_cost != 0:
        raise ValueError(f"{label}.rpc_cost_usd_micros must be 0")
    evidence_count = _reth_req_nonneg_int(raw, "evidence_count", label)
    if evidence_count != requests_used:
        raise ValueError(f"{label}.evidence_count must equal requests_used")
    evidence_digest = _reth_req_sha256(raw, "evidence_digest_sha256", label)
    return {
        "chain_id": 1,
        "rpc_url_redacted": rpc_url,
        "rocket_storage_address": _DEPOSIT_PROBE_ROCKET_STORAGE,
        "minipool_manager_address": mm_addr,
        "reth_address": _DEPOSIT_PROBE_RETH_ADDRESS,
        "multicall3_address": _MINIPOOL_SCAN_MULTICALL3,
        "from_block": from_block,
        "to_block": to_block,
        "from_block_hash": from_hash,
        "to_block_hash": to_hash,
        "to_block_timestamp": to_ts,
        "block_count": block_count,
        "requests_used": requests_used,
        "rpc_cost_usd_micros": 0,
        "evidence_count": evidence_count,
        "evidence_digest_sha256": evidence_digest,
    }


def _validate_eip4895_probe_summaries(
    raw_ws: Any,
    raw_co: Any,
    raw_lag: Any,
    *,
    block_count: int,
    label: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    ws_label = f"{label}.withdrawal_summary"
    co_label = f"{label}.cooccurrence_summary"
    lag_label = f"{label}.capture_lag_summary"
    if not isinstance(raw_ws, dict) or set(raw_ws) != _EIP4895_PROBE_WITHDRAWAL_SUMMARY_KEYS:
        raise ValueError(f"{ws_label} must carry exact withdrawal_summary keys")
    if not isinstance(raw_co, dict) or set(raw_co) != _EIP4895_PROBE_COOCCURRENCE_KEYS:
        raise ValueError(f"{co_label} must carry exact cooccurrence_summary keys")
    if not isinstance(raw_lag, dict) or set(raw_lag) != _EIP4895_PROBE_CAPTURE_LAG_KEYS:
        raise ValueError(f"{lag_label} must carry exact capture_lag_summary keys")

    total_w = _reth_req_nonneg_int(raw_ws, "total_eip4895_withdrawals", ws_label)
    uniq_addr = _reth_req_nonneg_int(raw_ws, "unique_withdrawal_addresses", ws_label)
    rp_w = _reth_req_nonneg_int(raw_ws, "rp_minipool_withdrawals", ws_label)
    rp_uniq = _reth_req_nonneg_int(raw_ws, "rp_unique_minipools_hit", ws_label)
    rp_sweeps = _reth_req_nonneg_int(raw_ws, "rp_rewards_sweep_count", ws_label)
    rp_exits = _reth_req_nonneg_int(raw_ws, "rp_full_exit_ge_8eth_count", ws_label)
    rp_share_bps = _reth_req_bps_int(raw_ws, "rp_withdrawal_share_bps", ws_label)
    tot_rp_wei_s = _reth_req_uint_str(raw_ws, "total_rp_withdrawal_eth_wei", ws_label)
    sweep_wei_s = _reth_req_uint_str(raw_ws, "rp_rewards_sweep_eth_wei", ws_label)
    med_sweep_s = _reth_opt_uint_str(raw_ws, "median_rp_rewards_sweep_eth_wei", ws_label)
    max_sweep_s = _reth_req_uint_str(raw_ws, "max_rp_rewards_sweep_eth_wei", ws_label)
    dep_logs = _reth_req_nonneg_int(raw_ws, "total_ether_deposited_logs", ws_label)
    burn_logs = _reth_req_nonneg_int(raw_ws, "total_tokens_burned_logs", ws_label)

    if (
        total_w > block_count * _EIP4895_PROBE_MAX_WITHDRAWALS_PER_BLOCK
        or uniq_addr > total_w
        or (uniq_addr == 0) != (total_w == 0)
        or rp_w > total_w
        or rp_uniq > rp_w
        or rp_uniq > uniq_addr
        or (rp_uniq == 0) != (rp_w == 0)
        or rp_sweeps + rp_exits > rp_w
        or rp_share_bps != _inflow_share_bps(rp_w, total_w)
    ):
        raise ValueError(f"{ws_label} count or share invariants violated")

    tot_rp_wei = int(tot_rp_wei_s, 10)
    sweep_wei = int(sweep_wei_s, 10)
    max_sweep_wei = int(max_sweep_s, 10)
    if (
        tot_rp_wei % _EIP4895_PROBE_GWEI_TO_WEI != 0
        or sweep_wei % _EIP4895_PROBE_GWEI_TO_WEI != 0
        or max_sweep_wei % _EIP4895_PROBE_GWEI_TO_WEI != 0
        or sweep_wei > tot_rp_wei
        or tot_rp_wei - sweep_wei < rp_exits * _EIP4895_PROBE_REWARDS_MAX_WEI
        or (rp_exits == 0 and tot_rp_wei != sweep_wei)
    ):
        raise ValueError(f"{ws_label} Gwei->Wei or sweep/exit volume invariants violated")

    if rp_sweeps == 0:
        if sweep_wei != 0 or med_sweep_s is not None or max_sweep_wei != 0:
            raise ValueError(f"{ws_label} empty rewards sweep set must have zero totals and null")
    else:
        if med_sweep_s is None or max_sweep_wei <= 0:
            raise ValueError(f"{ws_label} non-empty rewards sweep set requires median and max")
        med_sweep_wei = int(med_sweep_s, 10)
        if (
            med_sweep_wei % _EIP4895_PROBE_GWEI_TO_WEI != 0
            or not (
                _EIP4895_PROBE_GWEI_TO_WEI
                <= med_sweep_wei
                <= max_sweep_wei
                < _EIP4895_PROBE_REWARDS_MAX_WEI
            )
            or sweep_wei < rp_sweeps * _EIP4895_PROBE_GWEI_TO_WEI
            or sweep_wei < max_sweep_wei
            or sweep_wei > max_sweep_wei * rp_sweeps
        ):
            raise ValueError(f"{ws_label} rewards sweep median/max ordering violated")
        if rp_sweeps == 1 and not (med_sweep_wei == max_sweep_wei == sweep_wei):
            raise ValueError(f"{ws_label} single rewards sweep must have median == max == total")

    b0 = _reth_req_nonneg_int(raw_co, "blocks_with_0_rp_sweeps", co_label)
    b1 = _reth_req_nonneg_int(raw_co, "blocks_with_1_rp_sweep", co_label)
    b2 = _reth_req_nonneg_int(raw_co, "blocks_with_2_rp_sweeps", co_label)
    b3 = _reth_req_nonneg_int(raw_co, "blocks_with_3_rp_sweeps", co_label)
    b4 = _reth_req_nonneg_int(raw_co, "blocks_with_4plus_rp_sweeps", co_label)
    max_in_blk = _reth_req_nonneg_int(raw_co, "max_rp_sweeps_in_single_block", co_label)
    multi_ge_2 = _reth_req_nonneg_int(raw_co, "multi_sweep_blocks_ge_2", co_label)

    if (
        b0 + b1 + b2 + b3 + b4 != block_count
        or multi_ge_2 != b2 + b3 + b4
        or max_in_blk > _EIP4895_PROBE_MAX_WITHDRAWALS_PER_BLOCK
        or max_in_blk > rp_sweeps
    ):
        raise ValueError(f"{co_label} block partition or max_rp_sweeps_in_single_block violated")
    if (
        (b4 > 0 and max_in_blk < 4)
        or (b4 == 0 and b3 > 0 and max_in_blk != 3)
        or (b4 == 0 and b3 == 0 and b2 > 0 and max_in_blk != 2)
        or (b4 == 0 and b3 == 0 and b2 == 0 and b1 > 0 and max_in_blk != 1)
        or (b4 == 0 and b3 == 0 and b2 == 0 and b1 == 0 and max_in_blk != 0)
    ):
        raise ValueError(f"{co_label} max_rp_sweeps_in_single_block conflicts with buckets")
    base_sweeps = b1 + 2 * b2 + 3 * b3
    if b4 == 0:
        if rp_sweeps != base_sweeps:
            raise ValueError(f"{co_label} bucket sum conflicts with rp_rewards_sweep_count")
    else:
        if not (base_sweeps + 4 * b4 <= rp_sweeps <= base_sweeps + b4 * max_in_blk):
            raise ValueError(f"{co_label} 4+ bucket bounds conflict with rp_rewards_sweep_count")
        if b4 == 1 and rp_sweeps != base_sweeps + max_in_blk:
            raise ValueError(f"{co_label} single 4+ bucket conflicts with max_rp_sweeps")

    max_lag = _reth_req_nonneg_int(raw_lag, "max_lag_blocks", lag_label)
    if not (_EIP4895_PROBE_MAX_LAG_MIN <= max_lag <= _EIP4895_PROBE_MAX_LAG_MAX):
        raise ValueError(
            f"{lag_label}.max_lag_blocks must be in "
            f"{_EIP4895_PROBE_MAX_LAG_MIN}..{_EIP4895_PROBE_MAX_LAG_MAX}"
        )
    paired = _reth_req_nonneg_int(raw_lag, "paired_rewards_sweeps", lag_label)
    unpaired = _reth_req_nonneg_int(raw_lag, "unpaired_rewards_sweeps", lag_label)
    same_tx_burn = _reth_req_nonneg_int(raw_lag, "same_tx_burn_paired_count", lag_label)
    h0 = _reth_req_nonneg_int(raw_lag, "paired_same_block_h0", lag_label)
    w1 = _reth_req_nonneg_int(raw_lag, "paired_within_1_block", lag_label)
    w5 = _reth_req_nonneg_int(raw_lag, "paired_within_5_blocks", lag_label)
    h0_bps = _reth_req_bps_int(raw_lag, "same_block_capture_share_bps", lag_label)
    w1_bps = _reth_req_bps_int(raw_lag, "within_1_block_capture_share_bps", lag_label)
    w5_bps = _reth_req_bps_int(raw_lag, "within_5_block_capture_share_bps", lag_label)

    if (
        not (0 <= h0 <= w1 <= w5 <= paired <= rp_sweeps)
        or paired + unpaired != rp_sweeps
        or same_tx_burn > paired
        or (dep_logs == 0 and paired != 0)
        or (burn_logs == 0 and same_tx_burn != 0)
        or (max_lag <= 1 and w1 != paired)
        or (max_lag <= 5 and w5 != paired)
        or h0_bps != _inflow_share_bps(h0, rp_sweeps)
        or w1_bps != _inflow_share_bps(w1, rp_sweeps)
        or w5_bps != _inflow_share_bps(w5, rp_sweeps)
    ):
        raise ValueError(f"{lag_label} count or share invariants violated")

    lag_stats = _validate_closeout_gas_quantiles(
        raw_lag.get("lag_blocks_stats"), f"{lag_label}.lag_blocks_stats"
    )
    if lag_stats["n"] != paired:
        raise ValueError(f"{lag_label}.lag_blocks_stats.n conflicts with paired_rewards_sweeps")
    if paired > 0:
        s_min = lag_stats["min"]
        s_max = lag_stats["max"]
        if (
            type(s_min) is not int
            or type(s_max) is not int
            or s_max > max_lag
            or (h0 > 0) != (s_min == 0)
            or (h0 == paired) != (s_max == 0)
            or (w1 > 0) != (s_min <= 1)
            or (w1 == paired) != (s_max <= 1)
            or (w5 > 0) != (s_min <= 5)
            or (w5 == paired) != (s_max <= 5)
        ):
            raise ValueError(f"{lag_label}.lag_blocks_stats conflicts with lag counts/horizon")

    ws_out = {
        "total_eip4895_withdrawals": total_w,
        "unique_withdrawal_addresses": uniq_addr,
        "rp_minipool_withdrawals": rp_w,
        "rp_unique_minipools_hit": rp_uniq,
        "rp_rewards_sweep_count": rp_sweeps,
        "rp_full_exit_ge_8eth_count": rp_exits,
        "rp_withdrawal_share_bps": rp_share_bps,
        "total_rp_withdrawal_eth_wei": tot_rp_wei_s,
        "rp_rewards_sweep_eth_wei": sweep_wei_s,
        "median_rp_rewards_sweep_eth_wei": med_sweep_s,
        "max_rp_rewards_sweep_eth_wei": max_sweep_s,
        "total_ether_deposited_logs": dep_logs,
        "total_tokens_burned_logs": burn_logs,
    }
    co_out = {
        "blocks_with_0_rp_sweeps": b0,
        "blocks_with_1_rp_sweep": b1,
        "blocks_with_2_rp_sweeps": b2,
        "blocks_with_3_rp_sweeps": b3,
        "blocks_with_4plus_rp_sweeps": b4,
        "max_rp_sweeps_in_single_block": max_in_blk,
        "multi_sweep_blocks_ge_2": multi_ge_2,
    }
    lag_out = {
        "max_lag_blocks": max_lag,
        "paired_rewards_sweeps": paired,
        "unpaired_rewards_sweeps": unpaired,
        "same_tx_burn_paired_count": same_tx_burn,
        "paired_same_block_h0": h0,
        "paired_within_1_block": w1,
        "paired_within_5_blocks": w5,
        "same_block_capture_share_bps": h0_bps,
        "within_1_block_capture_share_bps": w1_bps,
        "within_5_block_capture_share_bps": w5_bps,
        "lag_blocks_stats": lag_stats,
    }
    return ws_out, co_out, lag_out


def _validate_eip4895_probe_events(
    raw_events: Any,
    *,
    provenance: dict[str, Any],
    ws: dict[str, Any],
    co: dict[str, Any],
    lag: dict[str, Any],
    label: str,
) -> None:
    expected_len = min(ws["rp_minipool_withdrawals"], _EIP4895_PROBE_MAX_RETAINED_EVENTS)
    if not isinstance(raw_events, list) or len(raw_events) != expected_len:
        raise ValueError(f"{label} must be a list of length {expected_len}")
    from_block = provenance["from_block"]
    to_block = provenance["to_block"]
    max_lag = lag["max_lag_blocks"]
    seen_hashes: dict[int, str] = {
        from_block: provenance["from_block_hash"],
        to_block: provenance["to_block_hash"],
    }
    prev_key: tuple[int, int] | None = None
    for pos, row in enumerate(raw_events):
        rlabel = f"{label}[{pos}]"
        if not isinstance(row, dict) or set(row) != _EIP4895_PROBE_EVENT_ROW_KEYS:
            raise ValueError(f"{rlabel} must carry exact withdrawal_event keys")
        blk = _reth_req_nonneg_int(row, "block_number", rlabel)
        if not (from_block <= blk <= to_block):
            raise ValueError(f"{rlabel}.block_number out of range")
        blk_hash = row.get("block_hash")
        if (
            type(blk_hash) is not str
            or _DEPOSIT_PROBE_HASH32_RE.fullmatch(blk_hash) is None
            or blk_hash == _DEPOSIT_PROBE_ZERO_HASH32
        ):
            raise ValueError(f"{rlabel}.block_hash invalid")
        known_hash = seen_hashes.get(blk)
        if known_hash is not None and known_hash != blk_hash:
            raise ValueError(f"{rlabel}.block_hash conflicts with block provenance")
        seen_hashes[blk] = blk_hash
        w_idx = _reth_req_nonneg_int(row, "withdrawal_index", rlabel)
        _ = _reth_req_nonneg_int(row, "validator_index", rlabel)
        key = (blk, w_idx)
        if prev_key is not None and key <= prev_key:
            raise ValueError(f"{rlabel} violates strict ascending (block_number, withdrawal_index)")
        prev_key = key
        mp_addr = row.get("minipool_address")
        if (
            type(mp_addr) is not str
            or _DEPOSIT_PROBE_ADDR_RE.fullmatch(mp_addr) is None
            or mp_addr == _DEPOSIT_PROBE_ZERO_ADDR
        ):
            raise ValueError(f"{rlabel}.minipool_address invalid")
        amt_gwei = int(_reth_req_uint_str(row, "amount_gwei", rlabel), 10)
        amt_wei = int(_reth_req_uint_str(row, "amount_wei", rlabel), 10)
        if amt_wei != amt_gwei * _EIP4895_PROBE_GWEI_TO_WEI:
            raise ValueError(f"{rlabel}.amount_wei != amount_gwei * 10**9")
        is_sweep = row.get("is_rewards_sweep")
        same_tx_burn = row.get("same_tx_burn_paired")
        if type(is_sweep) is not bool or type(same_tx_burn) is not bool:
            raise ValueError(f"{rlabel} boolean flags must be strict bools")
        if is_sweep is not (0 < amt_wei < _EIP4895_PROBE_REWARDS_MAX_WEI):
            raise ValueError(f"{rlabel}.is_rewards_sweep conflicts with amount_wei")
        p_blk = row.get("paired_deposit_block")
        p_tx = row.get("paired_deposit_tx_hash")
        p_eth = row.get("paired_deposit_eth_wei")
        p_lag = row.get("lag_blocks")
        if p_blk is None:
            if p_tx is not None or p_eth is not None or p_lag is not None or same_tx_burn:
                raise ValueError(f"{rlabel} unpaired row carries non-null pairing fields")
        else:
            if (
                ws["total_ether_deposited_logs"] == 0
                or type(p_blk) is not int
                or not (blk <= p_blk <= to_block)
                or type(p_tx) is not str
                or _DEPOSIT_PROBE_HASH32_RE.fullmatch(p_tx) is None
                or p_tx == _DEPOSIT_PROBE_ZERO_HASH32
                or _reth_opt_uint_str(row, "paired_deposit_eth_wei", rlabel) is None
                or type(p_lag) is not int
                or p_lag != p_blk - blk
                or p_lag > max_lag
                or (ws["total_tokens_burned_logs"] == 0 and same_tx_burn)
            ):
                raise ValueError(f"{rlabel} paired fields invalid")
    if ws["rp_minipool_withdrawals"] <= _EIP4895_PROBE_MAX_RETAINED_EVENTS:
        sweeps_per_blk: dict[int, int] = dict.fromkeys(range(from_block, to_block + 1), 0)
        tot_wei = 0
        sweep_wei = 0
        sweep_cnt = 0
        exit_cnt = 0
        paired_cnt = 0
        burn_cnt = 0
        for row in raw_events:
            amt = int(row["amount_wei"], 10)
            tot_wei += amt
            if row["is_rewards_sweep"]:
                sweep_cnt += 1
                sweep_wei += amt
                sweeps_per_blk[row["block_number"]] += 1
                if row["lag_blocks"] is not None:
                    paired_cnt += 1
                    if row["same_tx_burn_paired"]:
                        burn_cnt += 1
            elif amt >= _EIP4895_PROBE_REWARDS_MAX_WEI:
                exit_cnt += 1
        if (
            sweep_cnt != ws["rp_rewards_sweep_count"]
            or exit_cnt != ws["rp_full_exit_ge_8eth_count"]
            or str(tot_wei) != ws["total_rp_withdrawal_eth_wei"]
            or str(sweep_wei) != ws["rp_rewards_sweep_eth_wei"]
            or sum(1 for c in sweeps_per_blk.values() if c >= 2) != co["multi_sweep_blocks_ge_2"]
            or paired_cnt != lag["paired_rewards_sweeps"]
            or burn_cnt != lag["same_tx_burn_paired_count"]
        ):
            raise ValueError(f"{label} rows conflict with summaries")


def _ingest_reth_eip4895_probe(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(path, hash_key="report_sha256", label="reth eip4895 probe")
    _require_nested_non_authority(doc, "reth eip4895 probe", require_direct_gate_false=True)
    _require_locked_non_authority(doc, "reth eip4895 probe")
    label = "reth_eip4895_probe"
    if doc.get("schema") != _EIP4895_PROBE_SCHEMA:
        raise ValueError(f"{label}.schema must be {_EIP4895_PROBE_SCHEMA!r}")
    provenance = _validate_eip4895_probe_provenance(doc.get("provenance"), f"{label}.provenance")
    if "evidence" in doc:
        raw_ev = doc["evidence"]
        if (
            not isinstance(raw_ev, list)
            or len(raw_ev) != provenance["evidence_count"]
            or sha256_hex(canonical_json(raw_ev)) != provenance["evidence_digest_sha256"]
        ):
            raise ValueError(f"{label}.evidence conflicts with provenance evidence digest/count")
    withdrawal_summary, cooccurrence_summary, capture_lag_summary = (
        _validate_eip4895_probe_summaries(
            doc.get("withdrawal_summary"),
            doc.get("cooccurrence_summary"),
            doc.get("capture_lag_summary"),
            block_count=provenance["block_count"],
            label=label,
        )
    )
    if "withdrawal_events" in doc:
        _validate_eip4895_probe_events(
            doc["withdrawal_events"],
            provenance=provenance,
            ws=withdrawal_summary,
            co=cooccurrence_summary,
            lag=capture_lag_summary,
            label=f"{label}.withdrawal_events",
        )
    return {
        "available": True,
        "schema": _EIP4895_PROBE_SCHEMA,
        "report_sha256": doc["report_sha256"],
        "provenance": provenance,
        "withdrawal_summary": withdrawal_summary,
        "cooccurrence_summary": cooccurrence_summary,
        "capture_lag_summary": capture_lag_summary,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _validate_inflow_taxonomy_provenance(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _INFLOW_TAXONOMY_PROVENANCE_KEYS:
        raise ValueError(f"{label} must carry exact provenance keys")
    chain_id = _reth_req_nonneg_int(raw, "chain_id", label)
    if chain_id != 1:
        raise ValueError(f"{label}.chain_id must be 1")
    rpc_url = _validate_clean_nonempty_str(raw.get("rpc_url_redacted"), f"{label}.rpc_url_redacted")
    if not rpc_url.startswith("https://") or any(ch.isspace() or ch in "?#@" for ch in rpc_url):
        raise ValueError(f"{label}.rpc_url_redacted must be a redacted https URL")
    if raw.get("rocket_storage_address") != _DEPOSIT_PROBE_ROCKET_STORAGE:
        raise ValueError(f"{label}.rocket_storage_address mismatch")
    resolved_out: dict[str, str] = {}
    for field in (
        "minipool_manager_address",
        "deposit_pool_address",
        "smoothing_pool_address",
        "megapool_manager_address",
    ):
        addr = raw.get(field)
        if (
            type(addr) is not str
            or _DEPOSIT_PROBE_ADDR_RE.fullmatch(addr) is None
            or addr == _DEPOSIT_PROBE_ZERO_ADDR
        ):
            raise ValueError(f"{label}.{field} must be a non-zero lowercase hex address")
        resolved_out[field] = addr
    if resolved_out["deposit_pool_address"] == resolved_out["smoothing_pool_address"]:
        raise ValueError(f"{label} deposit_pool_address and smoothing_pool_address must differ")
    if raw.get("reth_address") != _DEPOSIT_PROBE_RETH_ADDRESS:
        raise ValueError(f"{label}.reth_address mismatch")
    if raw.get("multicall3_address") != _MINIPOOL_SCAN_MULTICALL3:
        raise ValueError(f"{label}.multicall3_address mismatch")
    from_block = _reth_req_nonneg_int(raw, "from_block", label)
    to_block = _reth_req_nonneg_int(raw, "to_block", label)
    if from_block > to_block:
        raise ValueError(f"{label}.from_block exceeds to_block")
    to_hash = raw.get("to_block_hash")
    if (
        type(to_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(to_hash) is None
        or to_hash == _DEPOSIT_PROBE_ZERO_HASH32
    ):
        raise ValueError(f"{label}.to_block_hash must be a non-zero lowercase 32-byte hex hash")
    to_ts = _reth_req_nonneg_int(raw, "to_block_timestamp", label)
    if to_ts < 1:
        raise ValueError(f"{label}.to_block_timestamp must be >= 1")
    block_span = _reth_req_nonneg_int(raw, "block_span", label)
    if (
        not (_INFLOW_TAXONOMY_BLOCK_SPAN_MIN <= block_span <= _INFLOW_TAXONOMY_BLOCK_SPAN_MAX)
        or block_span != to_block - from_block + 1
    ):
        raise ValueError(f"{label}.block_span invalid or conflicts with from_block..to_block")
    requests_used = _reth_req_nonneg_int(raw, "requests_used", label)
    if requests_used < 1:
        raise ValueError(f"{label}.requests_used must be >= 1")
    rpc_cost = _reth_req_nonneg_int(raw, "rpc_cost_usd_micros", label)
    if rpc_cost != 0:
        raise ValueError(f"{label}.rpc_cost_usd_micros must be 0")
    evidence_count = _reth_req_nonneg_int(raw, "evidence_count", label)
    if evidence_count != requests_used:
        raise ValueError(f"{label}.evidence_count must equal requests_used")
    evidence_digest = _reth_req_sha256(raw, "evidence_digest_sha256", label)
    return {
        "chain_id": 1,
        "rpc_url_redacted": rpc_url,
        "rocket_storage_address": _DEPOSIT_PROBE_ROCKET_STORAGE,
        "minipool_manager_address": resolved_out["minipool_manager_address"],
        "deposit_pool_address": resolved_out["deposit_pool_address"],
        "smoothing_pool_address": resolved_out["smoothing_pool_address"],
        "megapool_manager_address": resolved_out["megapool_manager_address"],
        "reth_address": _DEPOSIT_PROBE_RETH_ADDRESS,
        "multicall3_address": _MINIPOOL_SCAN_MULTICALL3,
        "from_block": from_block,
        "to_block": to_block,
        "to_block_hash": to_hash,
        "to_block_timestamp": to_ts,
        "block_span": block_span,
        "requests_used": requests_used,
        "rpc_cost_usd_micros": 0,
        "evidence_count": evidence_count,
        "evidence_digest_sha256": evidence_digest,
    }


def _inflow_taxonomy_dominant_sources(
    by_source_class: dict[str, dict[str, Any]],
) -> tuple[str | None, str | None]:
    best_event_cls: str | None = None
    best_event_cnt = 0
    best_eth_cls: str | None = None
    best_eth_wei = 0
    for cls in _INFLOW_TAXONOMY_SOURCE_CLASSES:
        row = by_source_class[cls]
        ev_cnt = row["events_count"]
        eth_wei = int(row["total_eth_wei"], 10)
        if ev_cnt > best_event_cnt:
            best_event_cnt = ev_cnt
            best_event_cls = cls
        if eth_wei > best_eth_wei:
            best_eth_wei = eth_wei
            best_eth_cls = cls
    return best_event_cls, best_eth_cls


def _validate_inflow_taxonomy_body(
    raw_summary: Any,
    raw_by_class: Any,
    raw_top_senders: Any,
    *,
    deposit_pool_address: str,
    smoothing_pool_address: str,
    label: str,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    s_label = f"{label}.summary"
    c_label = f"{label}.by_source_class"
    t_label = f"{label}.top_senders"
    if not isinstance(raw_summary, dict) or set(raw_summary) != _INFLOW_TAXONOMY_SUMMARY_KEYS:
        raise ValueError(f"{s_label} must carry exact summary keys")
    if not isinstance(raw_by_class, dict) or set(raw_by_class) != _INFLOW_TAXONOMY_SOURCE_CLASS_SET:
        raise ValueError(f"{c_label} must carry exact 7 source_class keys")
    if not isinstance(raw_top_senders, list):
        raise ValueError(f"{t_label} must be a list")

    total_events = _reth_req_nonneg_int(raw_summary, "total_ether_deposited_events", s_label)
    total_unique = _reth_req_nonneg_int(raw_summary, "total_unique_senders", s_label)
    total_dep_wei_s = _reth_req_uint_str(raw_summary, "total_deposited_eth_wei", s_label)
    total_burn_events = _reth_req_nonneg_int(raw_summary, "total_tokens_burned_events", s_label)
    total_burn_wei_s = _reth_req_uint_str(raw_summary, "total_burned_eth_wei", s_label)
    same_tx_events = _reth_req_nonneg_int(raw_summary, "same_tx_burn_bundled_events", s_label)
    same_tx_bps = _reth_req_bps_int(raw_summary, "same_tx_burn_bundled_share_bps", s_label)
    same_blk_events = _reth_req_nonneg_int(raw_summary, "same_block_burn_events", s_label)
    same_blk_bps = _reth_req_bps_int(raw_summary, "same_block_burn_share_bps", s_label)
    noarg_events = _reth_req_nonneg_int(raw_summary, "distribute_noarg_events", s_label)
    noarg_ev_bps = _reth_req_bps_int(raw_summary, "distribute_noarg_event_share_bps", s_label)
    noarg_wei_s = _reth_req_uint_str(raw_summary, "distribute_noarg_eth_wei", s_label)
    noarg_eth_bps = _reth_req_bps_int(raw_summary, "distribute_noarg_eth_share_bps", s_label)
    dom_event = raw_summary.get("dominant_event_source")
    dom_eth = raw_summary.get("dominant_eth_source")
    if dom_event is not None and (
        type(dom_event) is not str or dom_event not in _INFLOW_TAXONOMY_SOURCE_CLASS_SET
    ):
        raise ValueError(f"{s_label}.dominant_event_source invalid")
    if dom_eth is not None and (
        type(dom_eth) is not str or dom_eth not in _INFLOW_TAXONOMY_SOURCE_CLASS_SET
    ):
        raise ValueError(f"{s_label}.dominant_eth_source invalid")

    total_dep_wei = int(total_dep_wei_s, 10)
    total_burn_wei = int(total_burn_wei_s, 10)
    noarg_wei = int(noarg_wei_s, 10)
    if (
        total_unique > total_events
        or (total_unique == 0) != (total_events == 0)
        or (total_events == 0 and total_dep_wei != 0)
        or (total_burn_events == 0 and total_burn_wei != 0)
        or not (0 <= same_tx_events <= same_blk_events <= total_events)
        or (total_burn_events == 0 and (same_tx_events != 0 or same_blk_events != 0))
        or same_tx_bps != _inflow_share_bps(same_tx_events, total_events)
        or same_blk_bps != _inflow_share_bps(same_blk_events, total_events)
        or noarg_events > total_events
        or noarg_wei > total_dep_wei
        or noarg_ev_bps != _inflow_share_bps(noarg_events, total_events)
        or noarg_eth_bps != _inflow_share_bps(noarg_wei, total_dep_wei)
    ):
        raise ValueError(f"{s_label} summary invariants violated")

    by_class_out: dict[str, dict[str, Any]] = {}
    sum_events = 0
    sum_eth_wei = 0
    sum_same_tx = 0
    sum_same_blk = 0

    for cls in _INFLOW_TAXONOMY_SOURCE_CLASSES:
        row = raw_by_class[cls]
        r_label = f"{c_label}.{cls}"
        if not isinstance(row, dict) or set(row) != _INFLOW_TAXONOMY_CLASS_ROW_KEYS:
            raise ValueError(f"{r_label} must carry exact class row keys")
        ev_cnt = _reth_req_nonneg_int(row, "events_count", r_label)
        u_cnt = _reth_req_nonneg_int(row, "unique_senders", r_label)
        ev_bps = _reth_req_bps_int(row, "event_share_bps", r_label)
        eth_s = _reth_req_uint_str(row, "total_eth_wei", r_label)
        eth_bps = _reth_req_bps_int(row, "eth_share_bps", r_label)
        tx_cnt = _reth_req_nonneg_int(row, "same_tx_burn_bundled_count", r_label)
        tx_bps = _reth_req_bps_int(row, "same_tx_burn_share_bps", r_label)
        blk_cnt = _reth_req_nonneg_int(row, "same_block_burn_count", r_label)
        max_s = _reth_req_uint_str(row, "max_event_eth_wei", r_label)

        eth_val = int(eth_s, 10)
        max_val = int(max_s, 10)
        if (
            u_cnt > ev_cnt
            or (u_cnt == 0) != (ev_cnt == 0)
            or ev_bps != _inflow_share_bps(ev_cnt, total_events)
            or eth_bps != _inflow_share_bps(eth_val, total_dep_wei)
            or not (0 <= tx_cnt <= blk_cnt <= ev_cnt)
            or tx_bps != _inflow_share_bps(tx_cnt, ev_cnt)
            or (ev_cnt == 0 and (eth_val != 0 or max_val != 0))
            or (ev_cnt > 0 and not (max_val <= eth_val <= max_val * ev_cnt))
            or (ev_cnt == 1 and max_val != eth_val)
            or (cls in {"deposit_pool", "smoothing_pool"} and u_cnt > 1)
            or (cls == "minipool_rewards_sweep" and max_val >= _INFLOW_TAXONOMY_REWARDS_MAX_WEI)
            or (
                cls == "minipool_full_exit"
                and ev_cnt > 0
                and (
                    max_val < _INFLOW_TAXONOMY_REWARDS_MAX_WEI
                    or eth_val < ev_cnt * _INFLOW_TAXONOMY_REWARDS_MAX_WEI
                )
            )
        ):
            raise ValueError(f"{r_label} invariants violated")

        sum_events += ev_cnt
        sum_eth_wei += eth_val
        sum_same_tx += tx_cnt
        sum_same_blk += blk_cnt
        by_class_out[cls] = {
            "events_count": ev_cnt,
            "unique_senders": u_cnt,
            "event_share_bps": ev_bps,
            "total_eth_wei": eth_s,
            "eth_share_bps": eth_bps,
            "same_tx_burn_bundled_count": tx_cnt,
            "same_tx_burn_share_bps": tx_bps,
            "same_block_burn_count": blk_cnt,
            "max_event_eth_wei": max_s,
        }

    if (
        sum_events != total_events
        or sum_eth_wei != total_dep_wei
        or sum_same_tx != same_tx_events
        or sum_same_blk != same_blk_events
    ):
        raise ValueError(f"{c_label} totals conflict with summary")

    non_mp_unique = sum(
        by_class_out[cls]["unique_senders"] for cls in _INFLOW_TAXONOMY_NON_MINIPOOL_CLASSES
    )
    mp_sweep_u = by_class_out["minipool_rewards_sweep"]["unique_senders"]
    mp_exit_u = by_class_out["minipool_full_exit"]["unique_senders"]
    if not (
        non_mp_unique + max(mp_sweep_u, mp_exit_u)
        <= total_unique
        <= non_mp_unique + mp_sweep_u + mp_exit_u
    ):
        raise ValueError(f"{s_label}.total_unique_senders conflicts with by_source_class")

    exp_noarg_events = (
        by_class_out["megapool"]["events_count"] + by_class_out["node_distributor"]["events_count"]
    )
    exp_noarg_wei = int(by_class_out["megapool"]["total_eth_wei"], 10) + int(
        by_class_out["node_distributor"]["total_eth_wei"], 10
    )
    if noarg_events != exp_noarg_events or noarg_wei != exp_noarg_wei:
        raise ValueError(
            f"{s_label} distribute_noarg totals conflict with megapool+node_distributor"
        )

    exp_dom_event, exp_dom_eth = _inflow_taxonomy_dominant_sources(by_class_out)
    if dom_event != exp_dom_event or dom_eth != exp_dom_eth:
        raise ValueError(f"{s_label} dominant sources conflict with by_source_class")

    expected_top_len = min(total_unique, _INFLOW_TAXONOMY_MAX_TOP_SENDERS)
    if len(raw_top_senders) != expected_top_len:
        raise ValueError(f"{t_label} length {len(raw_top_senders)} != expected {expected_top_len}")

    top_out: list[dict[str, Any]] = []
    prev_key: tuple[int, int, str] | None = None
    seen_addrs: set[str] = set()
    t_sum_ev = 0
    t_sum_eth = 0
    t_sum_tx = 0
    t_cnt_cls: dict[str, int] = dict.fromkeys(_INFLOW_TAXONOMY_SOURCE_CLASSES, 0)
    t_ev_cls: dict[str, int] = dict.fromkeys(_INFLOW_TAXONOMY_SOURCE_CLASSES, 0)
    t_eth_cls: dict[str, int] = dict.fromkeys(_INFLOW_TAXONOMY_SOURCE_CLASSES, 0)
    t_tx_cls: dict[str, int] = dict.fromkeys(_INFLOW_TAXONOMY_SOURCE_CLASSES, 0)
    t_max_cls: dict[str, int] = dict.fromkeys(_INFLOW_TAXONOMY_SOURCE_CLASSES, 0)

    for idx, row in enumerate(raw_top_senders):
        r_label = f"{t_label}[{idx}]"
        if not isinstance(row, dict) or set(row) != _INFLOW_TAXONOMY_TOP_SENDER_KEYS:
            raise ValueError(f"{r_label} must carry exact top_sender keys")
        addr = row.get("address")
        src_cls = row.get("source_class")
        ev_cnt = _reth_req_nonneg_int(row, "events_count", r_label)
        eth_s = _reth_req_uint_str(row, "total_eth_wei", r_label)
        tx_cnt = _reth_req_nonneg_int(row, "same_tx_burn_bundled_count", r_label)
        max_s = _reth_req_uint_str(row, "max_event_eth_wei", r_label)
        eth_val = int(eth_s, 10)
        max_val = int(max_s, 10)
        if (
            type(addr) is not str
            or _DEPOSIT_PROBE_ADDR_RE.fullmatch(addr) is None
            or addr == _DEPOSIT_PROBE_ZERO_ADDR
            or addr in seen_addrs
            or type(src_cls) is not str
            or src_cls not in _INFLOW_TAXONOMY_SOURCE_CLASS_SET
            or ev_cnt < 1
            or tx_cnt > ev_cnt
            or (total_burn_events == 0 and tx_cnt != 0)
            or (addr == deposit_pool_address) != (src_cls == "deposit_pool")
            or (addr == smoothing_pool_address) != (src_cls == "smoothing_pool")
            or not (max_val <= eth_val <= max_val * ev_cnt)
            or (ev_cnt == 1 and max_val != eth_val)
            or (src_cls == "minipool_full_exit" and max_val < _INFLOW_TAXONOMY_REWARDS_MAX_WEI)
            or (src_cls == "minipool_rewards_sweep" and max_val >= _INFLOW_TAXONOMY_REWARDS_MAX_WEI)
        ):
            raise ValueError(f"{r_label} invariants violated")
        sort_key = (-eth_val, -ev_cnt, addr)
        if prev_key is not None and sort_key <= prev_key:
            raise ValueError(f"{t_label} must be strictly ordered by (-total_eth_wei,-events,addr)")
        prev_key = sort_key
        seen_addrs.add(addr)
        t_sum_ev += ev_cnt
        t_sum_eth += eth_val
        t_sum_tx += tx_cnt
        t_cnt_cls[src_cls] += 1
        t_ev_cls[src_cls] += ev_cnt
        t_eth_cls[src_cls] += eth_val
        t_tx_cls[src_cls] += tx_cnt
        if max_val > t_max_cls[src_cls]:
            t_max_cls[src_cls] = max_val
        top_out.append(
            {
                "address": addr,
                "source_class": src_cls,
                "events_count": ev_cnt,
                "total_eth_wei": eth_s,
                "same_tx_burn_bundled_count": tx_cnt,
                "max_event_eth_wei": max_s,
            }
        )

    mp_tot_ev = (
        by_class_out["minipool_rewards_sweep"]["events_count"]
        + by_class_out["minipool_full_exit"]["events_count"]
    )
    mp_tot_eth = int(by_class_out["minipool_rewards_sweep"]["total_eth_wei"], 10) + int(
        by_class_out["minipool_full_exit"]["total_eth_wei"], 10
    )
    mp_tot_tx = (
        by_class_out["minipool_rewards_sweep"]["same_tx_burn_bundled_count"]
        + by_class_out["minipool_full_exit"]["same_tx_burn_bundled_count"]
    )
    if total_unique <= _INFLOW_TAXONOMY_MAX_TOP_SENDERS:
        if t_sum_ev != total_events or t_sum_eth != total_dep_wei or t_sum_tx != same_tx_events:
            raise ValueError(f"{t_label} totals conflict with summary")
        for cls in _INFLOW_TAXONOMY_NON_MINIPOOL_CLASSES:
            c_row = by_class_out[cls]
            if (
                t_cnt_cls[cls] != c_row["unique_senders"]
                or t_ev_cls[cls] != c_row["events_count"]
                or t_eth_cls[cls] != int(c_row["total_eth_wei"], 10)
                or t_tx_cls[cls] != c_row["same_tx_burn_bundled_count"]
                or t_max_cls[cls] != int(c_row["max_event_eth_wei"], 10)
            ):
                raise ValueError(f"{t_label} class {cls} conflicts with by_source_class")
        if (
            t_cnt_cls["minipool_full_exit"] != by_class_out["minipool_full_exit"]["unique_senders"]
            or t_cnt_cls["minipool_rewards_sweep"]
            > by_class_out["minipool_rewards_sweep"]["unique_senders"]
            or t_ev_cls["minipool_rewards_sweep"] + t_ev_cls["minipool_full_exit"] != mp_tot_ev
            or t_eth_cls["minipool_rewards_sweep"] + t_eth_cls["minipool_full_exit"] != mp_tot_eth
            or t_tx_cls["minipool_rewards_sweep"] + t_tx_cls["minipool_full_exit"] != mp_tot_tx
        ):
            raise ValueError(f"{t_label} minipool totals conflict with by_source_class")
    else:
        if t_sum_ev > total_events or t_sum_eth > total_dep_wei or t_sum_tx > same_tx_events:
            raise ValueError(f"{t_label} sums exceed summary totals")
        for cls in _INFLOW_TAXONOMY_NON_MINIPOOL_CLASSES:
            c_row = by_class_out[cls]
            if (
                t_cnt_cls[cls] > c_row["unique_senders"]
                or t_ev_cls[cls] > c_row["events_count"]
                or t_eth_cls[cls] > int(c_row["total_eth_wei"], 10)
                or t_tx_cls[cls] > c_row["same_tx_burn_bundled_count"]
                or t_max_cls[cls] > int(c_row["max_event_eth_wei"], 10)
            ):
                raise ValueError(f"{t_label} class {cls} exceeds by_source_class")
        if (
            t_cnt_cls["minipool_full_exit"] > by_class_out["minipool_full_exit"]["unique_senders"]
            or t_cnt_cls["minipool_rewards_sweep"]
            > by_class_out["minipool_rewards_sweep"]["unique_senders"]
            or t_ev_cls["minipool_rewards_sweep"] + t_ev_cls["minipool_full_exit"] > mp_tot_ev
            or t_eth_cls["minipool_rewards_sweep"] + t_eth_cls["minipool_full_exit"] > mp_tot_eth
            or t_tx_cls["minipool_rewards_sweep"] + t_tx_cls["minipool_full_exit"] > mp_tot_tx
        ):
            raise ValueError(f"{t_label} minipool totals exceed by_source_class")

    summary_out = {
        "total_ether_deposited_events": total_events,
        "total_unique_senders": total_unique,
        "total_deposited_eth_wei": total_dep_wei_s,
        "total_tokens_burned_events": total_burn_events,
        "total_burned_eth_wei": total_burn_wei_s,
        "same_tx_burn_bundled_events": same_tx_events,
        "same_tx_burn_bundled_share_bps": same_tx_bps,
        "same_block_burn_events": same_blk_events,
        "same_block_burn_share_bps": same_blk_bps,
        "distribute_noarg_events": noarg_events,
        "distribute_noarg_event_share_bps": noarg_ev_bps,
        "distribute_noarg_eth_wei": noarg_wei_s,
        "distribute_noarg_eth_share_bps": noarg_eth_bps,
        "dominant_event_source": dom_event,
        "dominant_eth_source": dom_eth,
    }
    return summary_out, by_class_out, top_out


def _ingest_reth_inflow_taxonomy(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(path, hash_key="report_sha256", label="reth inflow taxonomy")
    _require_nested_non_authority(doc, "reth inflow taxonomy", require_direct_gate_false=True)
    _require_locked_non_authority(doc, "reth inflow taxonomy")
    label = "reth_inflow_taxonomy"
    if doc.get("schema") != _INFLOW_TAXONOMY_SCHEMA:
        raise ValueError(f"{label}.schema must be {_INFLOW_TAXONOMY_SCHEMA!r}")
    provenance = _validate_inflow_taxonomy_provenance(doc.get("provenance"), f"{label}.provenance")
    if "evidence" in doc:
        raw_ev = doc["evidence"]
        if (
            not isinstance(raw_ev, list)
            or len(raw_ev) != provenance["evidence_count"]
            or sha256_hex(canonical_json(raw_ev)) != provenance["evidence_digest_sha256"]
        ):
            raise ValueError(f"{label}.evidence conflicts with provenance evidence digest/count")
    summary, by_source_class, top_senders = _validate_inflow_taxonomy_body(
        doc.get("summary"),
        doc.get("by_source_class"),
        doc.get("top_senders"),
        deposit_pool_address=provenance["deposit_pool_address"],
        smoothing_pool_address=provenance["smoothing_pool_address"],
        label=label,
    )
    return {
        "available": True,
        "schema": _INFLOW_TAXONOMY_SCHEMA,
        "report_sha256": doc["report_sha256"],
        "provenance": provenance,
        "summary": summary,
        "by_source_class": by_source_class,
        "top_senders": top_senders,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _validate_saturn_scan_provenance(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _SATURN_SCAN_PROVENANCE_KEYS:
        raise ValueError(f"{label} must carry exact provenance keys")
    chain_id = _reth_req_nonneg_int(raw, "chain_id", label)
    if chain_id != 1:
        raise ValueError(f"{label}.chain_id must be 1")
    rpc_url = _validate_clean_nonempty_str(raw.get("rpc_url_redacted"), f"{label}.rpc_url_redacted")
    if not rpc_url.startswith("https://") or any(ch.isspace() or ch in "?#@" for ch in rpc_url):
        raise ValueError(f"{label}.rpc_url_redacted must be a redacted https URL")
    if raw.get("rocket_storage_address") != _DEPOSIT_PROBE_ROCKET_STORAGE:
        raise ValueError(f"{label}.rocket_storage_address mismatch")
    resolved_fields = (
        "node_manager_address",
        "megapool_factory_address",
        "node_distributor_factory_address",
        "deposit_pool_address",
    )
    resolved_out: dict[str, str] = {}
    for field in resolved_fields:
        addr = raw.get(field)
        if (
            type(addr) is not str
            or _DEPOSIT_PROBE_ADDR_RE.fullmatch(addr) is None
            or addr == _DEPOSIT_PROBE_ZERO_ADDR
        ):
            raise ValueError(f"{label}.{field} must be a non-zero lowercase hex address")
        resolved_out[field] = addr
    if len(set(resolved_out.values())) != len(resolved_fields):
        raise ValueError(f"{label} resolved registry addresses must be distinct")
    if raw.get("reth_address") != _DEPOSIT_PROBE_RETH_ADDRESS:
        raise ValueError(f"{label}.reth_address mismatch")
    if raw.get("multicall3_address") != _MINIPOOL_SCAN_MULTICALL3:
        raise ValueError(f"{label}.multicall3_address mismatch")
    block_number = _reth_req_nonneg_int(raw, "block_number", label)
    block_hash = raw.get("block_hash")
    if (
        type(block_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(block_hash) is None
        or block_hash == _DEPOSIT_PROBE_ZERO_HASH32
    ):
        raise ValueError(f"{label}.block_hash must be a non-zero lowercase 32-byte hex hash")
    block_ts = _reth_req_nonneg_int(raw, "block_timestamp", label)
    if block_ts < 1:
        raise ValueError(f"{label}.block_timestamp must be >= 1")
    base_fee_s = _reth_req_uint_str(raw, "base_fee_per_gas_wei", label)
    scan_mode = raw.get("scan_mode")
    if type(scan_mode) is not str or scan_mode not in _SATURN_SCAN_MODES:
        raise ValueError(f"{label}.scan_mode must be one of {sorted(_SATURN_SCAN_MODES)}")
    skip_nd = raw.get("skip_node_distributors")
    if type(skip_nd) is not bool:
        raise ValueError(f"{label}.skip_node_distributors must be a strict bool")
    mp_gas = _reth_req_nonneg_int(raw, "megapool_gas_cost", label)
    nd_gas = _reth_req_nonneg_int(raw, "node_distributor_gas_cost", label)
    if not (_SATURN_SCAN_MIN_GAS_COST <= mp_gas <= _SATURN_SCAN_MAX_GAS_COST):
        raise ValueError(f"{label}.megapool_gas_cost out of range")
    if not (_SATURN_SCAN_MIN_GAS_COST <= nd_gas <= _SATURN_SCAN_MAX_GAS_COST):
        raise ValueError(f"{label}.node_distributor_gas_cost out of range")
    requests_used = _reth_req_nonneg_int(raw, "requests_used", label)
    if requests_used < 1:
        raise ValueError(f"{label}.requests_used must be >= 1")
    rpc_cost = _reth_req_nonneg_int(raw, "rpc_cost_usd_micros", label)
    if rpc_cost != 0:
        raise ValueError(f"{label}.rpc_cost_usd_micros must be 0")
    evidence_count = _reth_req_nonneg_int(raw, "evidence_count", label)
    if evidence_count != requests_used:
        raise ValueError(f"{label}.evidence_count must equal requests_used")
    evidence_digest = _reth_req_sha256(raw, "evidence_digest_sha256", label)
    return {
        "chain_id": 1,
        "rpc_url_redacted": rpc_url,
        "rocket_storage_address": _DEPOSIT_PROBE_ROCKET_STORAGE,
        "node_manager_address": resolved_out["node_manager_address"],
        "megapool_factory_address": resolved_out["megapool_factory_address"],
        "node_distributor_factory_address": resolved_out["node_distributor_factory_address"],
        "deposit_pool_address": resolved_out["deposit_pool_address"],
        "reth_address": _DEPOSIT_PROBE_RETH_ADDRESS,
        "multicall3_address": _MINIPOOL_SCAN_MULTICALL3,
        "block_number": block_number,
        "block_hash": block_hash,
        "block_timestamp": block_ts,
        "base_fee_per_gas_wei": base_fee_s,
        "scan_mode": scan_mode,
        "skip_node_distributors": skip_nd,
        "megapool_gas_cost": mp_gas,
        "node_distributor_gas_cost": nd_gas,
        "requests_used": requests_used,
        "rpc_cost_usd_micros": 0,
        "evidence_count": evidence_count,
        "evidence_digest_sha256": evidence_digest,
    }


def _validate_saturn_scan_protocol_state(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _SATURN_SCAN_PROTOCOL_STATE_KEYS:
        raise ValueError(f"{label} must carry exact protocol_state keys")
    coll_s = _reth_req_uint_str(raw, "reth_total_collateral_wei", label)
    rate_s = _reth_req_uint_str(raw, "reth_exchange_rate_wad", label)
    if int(rate_s, 10) < 1:
        raise ValueError(f"{label}.reth_exchange_rate_wad must be positive")
    dp_bal_s = _reth_req_uint_str(raw, "deposit_pool_balance_wei", label)
    dp_exc_s = _reth_req_uint_str(raw, "deposit_pool_excess_wei", label)
    total_nodes = _reth_req_nonneg_int(raw, "total_nodes_onchain", label)
    nodes_scanned = _reth_req_nonneg_int(raw, "nodes_scanned", label)
    if nodes_scanned > total_nodes or nodes_scanned > _SATURN_SCAN_MAX_NODES_CAP:
        raise ValueError(f"{label}.nodes_scanned exceeds total_nodes_onchain or safety cap")
    return {
        "reth_total_collateral_wei": coll_s,
        "reth_exchange_rate_wad": rate_s,
        "deposit_pool_balance_wei": dp_bal_s,
        "deposit_pool_excess_wei": dp_exc_s,
        "total_nodes_onchain": total_nodes,
        "nodes_scanned": nodes_scanned,
    }


def _validate_saturn_scan_body(
    raw_summary: Any,
    raw_candidates: Any,
    raw_exit_locked: Any,
    *,
    nodes_scanned: int,
    skip_node_distributors: bool,
    base_fee_wei: int,
    megapool_gas_cost: int,
    node_distributor_gas_cost: int,
    label: str,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    s_label = f"{label}.summary"
    c_label = f"{label}.candidates"
    l_label = f"{label}.exit_locked_megapools"
    if not isinstance(raw_summary, dict) or set(raw_summary) != _SATURN_SCAN_SUMMARY_KEYS:
        raise ValueError(f"{s_label} must carry exact summary keys")
    if not isinstance(raw_candidates, list):
        raise ValueError(f"{c_label} must be a list")
    if not isinstance(raw_exit_locked, list):
        raise ValueError(f"{l_label} must be a list")

    mp_dep = _reth_req_nonneg_int(raw_summary, "megapools_deployed", s_label)
    mp_val = _reth_req_nonneg_int(raw_summary, "megapools_active_validators_total", s_label)
    mp_bal = _reth_req_nonneg_int(raw_summary, "megapools_with_balance", s_label)
    mp_ref = _reth_req_nonneg_int(raw_summary, "megapools_refund_only", s_label)
    mp_dist_cnt = _reth_req_nonneg_int(raw_summary, "megapools_distributable", s_label)
    mp_dist_s = _reth_req_uint_str(raw_summary, "megapool_distributable_eth_wei", s_label)
    mp_proto_s = _reth_req_uint_str(raw_summary, "megapool_protocol_share_eth_wei", s_label)
    mp_lock_cnt = _reth_req_nonneg_int(raw_summary, "megapools_exit_locked", s_label)
    mp_lock_dist_s = _reth_req_uint_str(
        raw_summary, "megapool_exit_locked_distributable_eth_wei", s_label
    )
    mp_lock_proto_s = _reth_req_uint_str(
        raw_summary, "megapool_exit_locked_protocol_share_eth_wei", s_label
    )
    mp_ref_s = _reth_req_uint_str(raw_summary, "megapool_refund_balance_eth_wei", s_label)
    nd_init = _reth_req_nonneg_int(raw_summary, "node_distributors_initialised", s_label)
    nd_bal = _reth_req_nonneg_int(raw_summary, "node_distributors_with_balance", s_label)
    nd_dist_cnt = _reth_req_nonneg_int(raw_summary, "node_distributors_distributable", s_label)
    nd_dist_s = _reth_req_uint_str(raw_summary, "node_distributor_distributable_eth_wei", s_label)
    nd_proto_s = _reth_req_uint_str(raw_summary, "node_distributor_protocol_share_eth_wei", s_label)
    tot_cands = _reth_req_nonneg_int(raw_summary, "total_distributable_candidates", s_label)
    tot_proto_s = _reth_req_uint_str(raw_summary, "total_protocol_share_eth_wei", s_label)
    be_cnt = _reth_req_nonneg_int(raw_summary, "candidates_exceeding_100bps_breakeven", s_label)

    mp_dist_wei = int(mp_dist_s, 10)
    mp_proto_wei = int(mp_proto_s, 10)
    mp_lock_dist_wei = int(mp_lock_dist_s, 10)
    mp_lock_proto_wei = int(mp_lock_proto_s, 10)
    mp_ref_wei = int(mp_ref_s, 10)
    nd_dist_wei = int(nd_dist_s, 10)
    nd_proto_wei = int(nd_proto_s, 10)
    tot_proto_wei = int(tot_proto_s, 10)

    if (
        mp_dep > nodes_scanned
        or mp_bal > mp_dep
        or mp_ref + mp_dist_cnt + mp_lock_cnt > mp_bal
        or (mp_dep == 0 and (mp_val != 0 or mp_ref_wei != 0))
        or mp_proto_wei > mp_dist_wei
        or (mp_dist_cnt == 0 and (mp_dist_wei != 0 or mp_proto_wei != 0))
        or (mp_dist_cnt > 0 and mp_proto_wei < mp_dist_cnt)
        or mp_lock_proto_wei > mp_lock_dist_wei
        or (mp_lock_cnt == 0 and (mp_lock_dist_wei != 0 or mp_lock_proto_wei != 0))
        or (mp_lock_cnt > 0 and mp_lock_proto_wei < mp_lock_cnt)
        or (skip_node_distributors and nd_init != 0)
        or nd_init > nodes_scanned
        or nd_bal > nd_init
        or nd_dist_cnt > nd_bal
        or nd_proto_wei > nd_dist_wei
        or (nd_dist_cnt == 0 and (nd_dist_wei != 0 or nd_proto_wei != 0))
        or (nd_dist_cnt > 0 and nd_proto_wei < nd_dist_cnt)
        or tot_cands != mp_dist_cnt + nd_dist_cnt
        or tot_proto_wei != mp_proto_wei + nd_proto_wei
        or be_cnt > tot_cands
    ):
        raise ValueError(f"{s_label} summary invariants violated")

    expected_len = min(tot_cands, _SATURN_SCAN_MAX_CANDIDATES)
    if len(raw_candidates) != expected_len:
        raise ValueError(f"{c_label} length {len(raw_candidates)} != expected {expected_len}")
    if len(raw_exit_locked) != mp_lock_cnt:
        raise ValueError(f"{l_label} length {len(raw_exit_locked)} != expected {mp_lock_cnt}")

    seen_addrs: set[str] = set()
    prev_tuple: tuple[int, int, str] | None = None
    mp_seen = 0
    mp_dist_sum = 0
    mp_proto_sum = 0
    mp_ref_sum = 0
    mp_val_sum = 0
    nd_seen = 0
    nd_dist_sum = 0
    nd_proto_sum = 0
    pass_count = 0
    candidates_out: list[dict[str, Any]] = []

    for idx, row in enumerate(raw_candidates):
        r_label = f"{c_label}[{idx}]"
        if not isinstance(row, dict) or set(row) != _SATURN_SCAN_CANDIDATE_KEYS:
            raise ValueError(f"{r_label} must carry exact candidate keys")
        addr = row.get("address")
        node_addr = row.get("node_address")
        kind = row.get("source_kind")
        if (
            type(addr) is not str
            or _DEPOSIT_PROBE_ADDR_RE.fullmatch(addr) is None
            or addr == _DEPOSIT_PROBE_ZERO_ADDR
            or addr in seen_addrs
            or type(node_addr) is not str
            or _DEPOSIT_PROBE_ADDR_RE.fullmatch(node_addr) is None
            or node_addr == _DEPOSIT_PROBE_ZERO_ADDR
            or type(kind) is not str
            or kind not in _SATURN_SCAN_SOURCE_KINDS
            or row.get("allowlisted") is not True
        ):
            raise ValueError(f"{r_label} invalid address/source_kind/allowlisted")

        eth_s = _reth_req_uint_str(row, "eth_balance_wei", r_label)
        dist_s = _reth_req_uint_str(row, "distributable_balance_wei", r_label)
        proto_s = _reth_req_uint_str(row, "protocol_share_eth_wei", r_label)
        ref_s = _reth_req_uint_str(row, "refund_value_wei", r_label)
        active_val = _reth_req_nonneg_int(row, "active_validator_count", r_label)
        exiting_val = _reth_req_nonneg_int(row, "exiting_validator_count", r_label)
        debt_s = _reth_req_uint_str(row, "debt_wei", r_label)
        gas_cost = _reth_req_nonneg_int(row, "gas_cost", r_label)
        be_s = _reth_req_uint_str(row, "breakeven_base_fee_wei", r_label)

        if exiting_val != 0:
            raise ValueError(f"{r_label}.exiting_validator_count must be 0 for callable candidates")

        eth_wei = int(eth_s, 10)
        dist_wei = int(dist_s, 10)
        proto_wei = int(proto_s, 10)
        ref_wei = int(ref_s, 10)
        be_wei = int(be_s, 10)
        if gas_cost < 1 or not (1 <= proto_wei <= dist_wei <= eth_wei):
            raise ValueError(f"{r_label} invalid balance/gas bounds")

        if kind == "megapool":
            if gas_cost != megapool_gas_cost:
                raise ValueError(f"{r_label}.gas_cost conflicts with provenance.megapool_gas_cost")
            mp_seen += 1
            mp_dist_sum += dist_wei
            mp_proto_sum += proto_wei
            mp_ref_sum += ref_wei
            mp_val_sum += active_val
        else:
            if (
                skip_node_distributors
                or gas_cost != node_distributor_gas_cost
                or dist_wei != eth_wei
                or ref_wei != 0
                or active_val != 0
                or debt_s != "0"
            ):
                raise ValueError(f"{r_label} invalid node_distributor fields")
            nd_seen += 1
            nd_dist_sum += dist_wei
            nd_proto_sum += proto_wei

        expected_be = (proto_wei * 100) // (10_000 * gas_cost)
        if be_wei != expected_be:
            raise ValueError(f"{r_label}.breakeven_base_fee_wei mismatch")

        if prev_tuple is not None:
            p_proto, p_gas, p_addr = prev_tuple
            lhs = p_proto * gas_cost
            rhs = proto_wei * p_gas
            ordered = (
                lhs > rhs
                or (lhs == rhs and p_proto > proto_wei)
                or (lhs == rhs and p_proto == proto_wei and p_addr < addr)
            )
            if not ordered:
                raise ValueError(f"{c_label} is not strictly sorted by protocol_share / gas_cost")
        prev_tuple = (proto_wei, gas_cost, addr)
        seen_addrs.add(addr)
        if be_wei >= base_fee_wei:
            pass_count += 1
        candidates_out.append(
            {
                "address": addr,
                "node_address": node_addr,
                "source_kind": kind,
                "eth_balance_wei": eth_s,
                "distributable_balance_wei": dist_s,
                "protocol_share_eth_wei": proto_s,
                "refund_value_wei": ref_s,
                "active_validator_count": active_val,
                "exiting_validator_count": 0,
                "debt_wei": debt_s,
                "gas_cost": gas_cost,
                "breakeven_base_fee_wei": be_s,
                "allowlisted": True,
            }
        )

    prev_lock: tuple[int, str] | None = None
    lock_dist_sum = 0
    lock_proto_sum = 0
    lock_ref_sum = 0
    lock_val_sum = 0
    exit_locked_out: list[dict[str, Any]] = []

    for idx, row in enumerate(raw_exit_locked):
        r_label = f"{l_label}[{idx}]"
        if not isinstance(row, dict) or set(row) != _SATURN_SCAN_EXIT_LOCKED_KEYS:
            raise ValueError(f"{r_label} must carry exact exit_locked_megapools keys")
        addr = row.get("address")
        node_addr = row.get("node_address")
        if (
            type(addr) is not str
            or _DEPOSIT_PROBE_ADDR_RE.fullmatch(addr) is None
            or addr == _DEPOSIT_PROBE_ZERO_ADDR
            or addr in seen_addrs
            or type(node_addr) is not str
            or _DEPOSIT_PROBE_ADDR_RE.fullmatch(node_addr) is None
            or node_addr == _DEPOSIT_PROBE_ZERO_ADDR
            or row.get("source_kind") != "megapool"
            or row.get("lock_reason") != _SATURN_SCAN_LOCK_REASON
        ):
            raise ValueError(f"{r_label} invalid address/source_kind/lock_reason")

        eth_s = _reth_req_uint_str(row, "eth_balance_wei", r_label)
        dist_s = _reth_req_uint_str(row, "distributable_balance_wei", r_label)
        proto_s = _reth_req_uint_str(row, "protocol_share_eth_wei", r_label)
        ref_s = _reth_req_uint_str(row, "refund_value_wei", r_label)
        active_val = _reth_req_nonneg_int(row, "active_validator_count", r_label)
        exiting_val = _reth_req_nonneg_int(row, "exiting_validator_count", r_label)
        debt_s = _reth_req_uint_str(row, "debt_wei", r_label)
        gas_cost = _reth_req_nonneg_int(row, "gas_cost", r_label)
        be_s = _reth_req_uint_str(row, "breakeven_base_fee_wei", r_label)

        eth_wei = int(eth_s, 10)
        dist_wei = int(dist_s, 10)
        proto_wei = int(proto_s, 10)
        ref_wei = int(ref_s, 10)
        be_wei = int(be_s, 10)
        if (
            exiting_val < 1
            or gas_cost != megapool_gas_cost
            or not (1 <= proto_wei <= dist_wei <= eth_wei)
        ):
            raise ValueError(f"{r_label} invalid exiting_validator_count/gas/balance bounds")
        expected_be = (proto_wei * 100) // (10_000 * gas_cost)
        if be_wei != expected_be:
            raise ValueError(f"{r_label}.breakeven_base_fee_wei mismatch")

        if prev_lock is not None:
            p_proto, p_addr = prev_lock
            if not (p_proto > proto_wei or (p_proto == proto_wei and p_addr < addr)):
                raise ValueError(
                    f"{l_label} is not strictly sorted by protocol_share_eth_wei desc, address asc"
                )
        prev_lock = (proto_wei, addr)
        seen_addrs.add(addr)
        lock_dist_sum += dist_wei
        lock_proto_sum += proto_wei
        lock_ref_sum += ref_wei
        lock_val_sum += active_val
        exit_locked_out.append(
            {
                "address": addr,
                "node_address": node_addr,
                "source_kind": "megapool",
                "eth_balance_wei": eth_s,
                "distributable_balance_wei": dist_s,
                "protocol_share_eth_wei": proto_s,
                "refund_value_wei": ref_s,
                "active_validator_count": active_val,
                "exiting_validator_count": exiting_val,
                "debt_wei": debt_s,
                "gas_cost": gas_cost,
                "breakeven_base_fee_wei": be_s,
                "lock_reason": _SATURN_SCAN_LOCK_REASON,
            }
        )

    if lock_dist_sum != mp_lock_dist_wei or lock_proto_sum != mp_lock_proto_wei:
        raise ValueError(f"{l_label} totals conflict with summary")
    if mp_val_sum + lock_val_sum > mp_val or mp_ref_sum + lock_ref_sum + mp_ref > mp_ref_wei:
        raise ValueError(f"{c_label} validator/refund sums exceed summary")
    if tot_cands <= _SATURN_SCAN_MAX_CANDIDATES:
        if (
            mp_seen != mp_dist_cnt
            or mp_dist_sum != mp_dist_wei
            or mp_proto_sum != mp_proto_wei
            or nd_seen != nd_dist_cnt
            or nd_dist_sum != nd_dist_wei
            or nd_proto_sum != nd_proto_wei
            or pass_count != be_cnt
        ):
            raise ValueError(f"{c_label} totals conflict with summary")
    else:
        if (
            mp_seen > mp_dist_cnt
            or mp_dist_sum > mp_dist_wei
            or mp_proto_sum > mp_proto_wei
            or nd_seen > nd_dist_cnt
            or nd_dist_sum > nd_dist_wei
            or nd_proto_sum > nd_proto_wei
        ):
            raise ValueError(f"{c_label} totals exceed summary")
        if pass_count < _SATURN_SCAN_MAX_CANDIDATES:
            if be_cnt != pass_count:
                raise ValueError(f"{s_label} breakeven count conflicts with candidates")
        elif not (_SATURN_SCAN_MAX_CANDIDATES <= be_cnt <= tot_cands):
            raise ValueError(f"{s_label} breakeven count out of bounds")

    summary_out = {
        "megapools_deployed": mp_dep,
        "megapools_active_validators_total": mp_val,
        "megapools_with_balance": mp_bal,
        "megapools_refund_only": mp_ref,
        "megapools_distributable": mp_dist_cnt,
        "megapool_distributable_eth_wei": mp_dist_s,
        "megapool_protocol_share_eth_wei": mp_proto_s,
        "megapools_exit_locked": mp_lock_cnt,
        "megapool_exit_locked_distributable_eth_wei": mp_lock_dist_s,
        "megapool_exit_locked_protocol_share_eth_wei": mp_lock_proto_s,
        "megapool_refund_balance_eth_wei": mp_ref_s,
        "node_distributors_initialised": nd_init,
        "node_distributors_with_balance": nd_bal,
        "node_distributors_distributable": nd_dist_cnt,
        "node_distributor_distributable_eth_wei": nd_dist_s,
        "node_distributor_protocol_share_eth_wei": nd_proto_s,
        "total_distributable_candidates": tot_cands,
        "total_protocol_share_eth_wei": tot_proto_s,
        "candidates_exceeding_100bps_breakeven": be_cnt,
    }
    return summary_out, candidates_out, exit_locked_out


def _ingest_reth_saturn_scan(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(path, hash_key="report_sha256", label="reth saturn scan")
    _require_nested_non_authority(doc, "reth saturn scan", require_direct_gate_false=True)
    _require_locked_non_authority(doc, "reth saturn scan")
    label = "reth_saturn_scan"
    if doc.get("schema") != _SATURN_SCAN_SCHEMA:
        raise ValueError(f"{label}.schema must be {_SATURN_SCAN_SCHEMA!r}")
    provenance = _validate_saturn_scan_provenance(doc.get("provenance"), f"{label}.provenance")
    if "evidence" in doc:
        raw_ev = doc["evidence"]
        if (
            not isinstance(raw_ev, list)
            or len(raw_ev) != provenance["evidence_count"]
            or sha256_hex(canonical_json(raw_ev)) != provenance["evidence_digest_sha256"]
        ):
            raise ValueError(f"{label}.evidence conflicts with provenance evidence digest/count")
    protocol_state = _validate_saturn_scan_protocol_state(
        doc.get("protocol_state"), f"{label}.protocol_state"
    )
    summary, candidates, exit_locked_megapools = _validate_saturn_scan_body(
        doc.get("summary"),
        doc.get("candidates"),
        doc.get("exit_locked_megapools"),
        nodes_scanned=protocol_state["nodes_scanned"],
        skip_node_distributors=provenance["skip_node_distributors"],
        base_fee_wei=int(provenance["base_fee_per_gas_wei"], 10),
        megapool_gas_cost=provenance["megapool_gas_cost"],
        node_distributor_gas_cost=provenance["node_distributor_gas_cost"],
        label=label,
    )
    return {
        "available": True,
        "schema": _SATURN_SCAN_SCHEMA,
        "report_sha256": doc["report_sha256"],
        "provenance": provenance,
        "protocol_state": protocol_state,
        "summary": summary,
        "candidates": candidates,
        "exit_locked_megapools": exit_locked_megapools,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _reth_req_signed_int_str(section: dict[str, Any], key: str, label: str) -> str:
    value = section.get(key)
    if type(value) is not str or _CANONICAL_SIGNED_INT_STR_RE.fullmatch(value) is None:
        raise ValueError(f"{label}.{key} must be a canonical signed decimal integer string")
    return value


def _ingest_reth_whale_exit_split(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(
        path, hash_key="report_sha256", label="reth whale exit split"
    )
    _require_nested_non_authority(doc, "reth whale exit split", require_direct_gate_false=True)
    _require_locked_non_authority(doc, "reth whale exit split")
    label = "reth_whale_exit_split"
    if not verify_whale_exit_split_report(doc):
        raise ValueError(f"{label} failed fail-closed {_WHALE_EXIT_SPLIT_SCHEMA} verification")

    prov = doc["provenance"]
    summary = doc["summary"]
    inflection = summary["optimal_inventory_cap_inflection_point"]
    dom_rows = summary["dominant_strategy_by_base_fee"]

    normalized_dom: list[dict[str, Any]] = []
    max_split_gain: int | None = None
    max_hybrid_gain: int | None = None
    for row in dom_rows:
        sp_s = str(row["max_multivenue_split_gain_vs_single_wei"])
        hy_s = str(row["max_hybrid_gain_vs_inventory_only_wei"])
        sp_v = int(sp_s, 10)
        hy_v = int(hy_s, 10)
        max_split_gain = sp_v if max_split_gain is None else max(max_split_gain, sp_v)
        max_hybrid_gain = hy_v if max_hybrid_gain is None else max(max_hybrid_gain, hy_v)
        normalized_dom.append(
            {
                "base_fee_wei": str(row["base_fee_wei"]),
                "dominant_strategy": str(row["dominant_strategy"]),
                "best_cell_inventory_cap_reth_wei": str(row["best_cell_inventory_cap_reth_wei"]),
                "best_cell_total_net_profit_wei": str(row["best_cell_total_net_profit_wei"]),
                "max_multivenue_split_gain_vs_single_wei": sp_s,
                "max_hybrid_gain_vs_inventory_only_wei": hy_s,
            }
        )
    if max_split_gain is None or max_hybrid_gain is None:
        raise ValueError(f"{label}.dominant_strategy_by_base_fee must be non-empty")

    return {
        "available": True,
        "schema": _WHALE_EXIT_SPLIT_SCHEMA,
        "report_sha256": doc["report_sha256"],
        "provenance": {
            "chain_id": 1,
            "cl_probe_block_number": prov["cl_probe_block_number"],
            "cl_probe_block_hash": prov["cl_probe_block_hash"],
            "cl_probe_report_sha256": prov["cl_probe_report_sha256"],
            "effective_exchange_rate_wad": prov["effective_exchange_rate_wad"],
            "exit_input_mode": prov["exit_input_mode"],
            "inflow_taxonomy_report_sha256": prov["inflow_taxonomy_report_sha256"],
            "wsteth_source_sha256": prov["wsteth_source_sha256"],
            "pbs_drill_report_sha256": prov["pbs_drill_report_sha256"],
            "rpc_cost_usd_micros": 0,
        },
        "summary": {
            "events_modeled": summary["events_modeled"],
            "total_eth_collateral_modeled_wei": summary["total_eth_collateral_modeled_wei"],
            "total_max_burnable_reth_wei": summary["total_max_burnable_reth_wei"],
            "multivenue_split_beats_single_cells": inflection[
                "multivenue_split_beats_single_cells"
            ],
            "total_regime_cells": inflection["total_regime_cells"],
            "inventory_dominates_cells": inflection["inventory_dominates_cells"],
            "hybrid_beats_inventory_only_cells": inflection["hybrid_beats_inventory_only_cells"],
            "hybrid_beats_all_single_tx_cells": inflection["hybrid_beats_all_single_tx_cells"],
            "optimal_winner_inventory_cap_reth_wei": inflection[
                "optimal_winner_inventory_cap_reth_wei"
            ],
            "optimal_winner_aggregate_net_profit_wei": inflection[
                "optimal_winner_aggregate_net_profit_wei"
            ],
            "max_multivenue_split_gain_vs_single_wei": str(max_split_gain),
            "max_hybrid_gain_vs_inventory_only_wei": str(max_hybrid_gain),
            "average_optimal_burn_utilization_bps": summary["average_optimal_burn_utilization_bps"],
            "wsteth_two_hop_enabled": summary["wsteth_two_hop_enabled"],
        },
        "dominant_strategy_by_base_fee": normalized_dom,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _validate_saturn_exit_unlocks_provenance(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _SATURN_EXIT_UNLOCKS_PROVENANCE_KEYS:
        raise ValueError(f"{label} must carry exact provenance keys")
    if _reth_req_nonneg_int(raw, "chain_id", label) != 1:
        raise ValueError(f"{label}.chain_id must be 1")
    rpc_url = _validate_clean_nonempty_str(raw.get("rpc_url_redacted"), f"{label}.rpc_url_redacted")
    if not rpc_url.startswith("https://") or any(ch.isspace() or ch in "?#@" for ch in rpc_url):
        raise ValueError(f"{label}.rpc_url_redacted must be a redacted https URL")
    if raw.get("reth_address") != _DEPOSIT_PROBE_RETH_ADDRESS:
        raise ValueError(f"{label}.reth_address mismatch")
    if raw.get("multicall3_address") != _MINIPOOL_SCAN_MULTICALL3:
        raise ValueError(f"{label}.multicall3_address mismatch")

    block_number = _reth_req_nonneg_int(raw, "block_number", label)
    block_hash = raw.get("block_hash")
    if (
        type(block_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(block_hash) is None
        or block_hash == _DEPOSIT_PROBE_ZERO_HASH32
    ):
        raise ValueError(f"{label}.block_hash must be a non-zero lowercase 32-byte hex string")
    block_timestamp = _reth_req_nonneg_int(raw, "block_timestamp", label)
    if block_timestamp < 1:
        raise ValueError(f"{label}.block_timestamp must be >= 1")
    base_fee_str = _reth_req_uint_str(raw, "base_fee_per_gas_wei", label)

    mp_gas = _reth_req_nonneg_int(raw, "megapool_gas_cost", label)
    if not (_SATURN_SCAN_MIN_GAS_COST <= mp_gas <= _SATURN_SCAN_MAX_GAS_COST):
        raise ValueError(f"{label}.megapool_gas_cost out of range")
    val_batch = _reth_req_nonneg_int(raw, "validator_batch_size", label)
    if not (1 <= val_batch <= _SATURN_EXIT_UNLOCKS_MAX_VAL_BATCH):
        raise ValueError(f"{label}.validator_batch_size out of range")
    max_pk = _reth_req_nonneg_int(raw, "max_pubkeys_per_megapool", label)
    if max_pk > _SATURN_EXIT_UNLOCKS_MAX_PUBKEYS:
        raise ValueError(f"{label}.max_pubkeys_per_megapool out of range")

    requests_used = _reth_req_nonneg_int(raw, "requests_used", label)
    if requests_used < 1:
        raise ValueError(f"{label}.requests_used must be >= 1")
    if _reth_req_nonneg_int(raw, "rpc_cost_usd_micros", label) != 0:
        raise ValueError(f"{label}.rpc_cost_usd_micros must be 0")
    evidence_count = _reth_req_nonneg_int(raw, "evidence_count", label)
    if evidence_count != requests_used:
        raise ValueError(f"{label}.evidence_count must equal requests_used")
    evidence_digest = _reth_req_sha256(raw, "evidence_digest_sha256", label)

    base_schema = raw.get("baseline_scan_schema")
    base_sha = raw.get("baseline_scan_sha256")
    base_blk = raw.get("baseline_block_number")
    base_hash = raw.get("baseline_block_hash")
    base_tuple = (base_schema, base_sha, base_blk, base_hash)
    if all(item is None for item in base_tuple):
        checked_base_schema: str | None = None
        checked_base_sha: str | None = None
        checked_base_blk: int | None = None
        checked_base_hash: str | None = None
    elif all(item is not None for item in base_tuple):
        if base_schema != _SATURN_SCAN_SCHEMA:
            raise ValueError(f"{label}.baseline_scan_schema mismatch")
        checked_base_sha = _reth_req_sha256(raw, "baseline_scan_sha256", label)
        checked_base_blk = _reth_req_nonneg_int(raw, "baseline_block_number", label)
        if checked_base_blk > block_number:
            raise ValueError(f"{label}.baseline_block_number exceeds block_number")
        if (
            type(base_hash) is not str
            or _DEPOSIT_PROBE_HASH32_RE.fullmatch(base_hash) is None
            or base_hash == _DEPOSIT_PROBE_ZERO_HASH32
        ):
            raise ValueError(f"{label}.baseline_block_hash must be non-zero 32-byte hex")
        if checked_base_blk == block_number and base_hash != block_hash:
            raise ValueError(f"{label}.baseline_block_hash disagrees with block_hash")
        checked_base_schema = _SATURN_SCAN_SCHEMA
        checked_base_hash = base_hash
    else:
        raise ValueError(f"{label} baseline fields must be all present or all null")

    log_from = raw.get("log_from_block")
    log_to = raw.get("log_to_block")
    log_span = _reth_req_nonneg_int(raw, "log_scan_blocks", label)
    if log_span > _SATURN_EXIT_UNLOCKS_MAX_LOOKBACK:
        raise ValueError(f"{label}.log_scan_blocks exceeds limit")
    if log_span == 0:
        if log_from is not None or log_to is not None:
            raise ValueError(f"{label} log_from_block/log_to_block must be null when span == 0")
        checked_log_from: int | None = None
        checked_log_to: int | None = None
    else:
        checked_log_from = _reth_req_nonneg_int(raw, "log_from_block", label)
        checked_log_to = _reth_req_nonneg_int(raw, "log_to_block", label)
        if (
            checked_log_from > checked_log_to
            or checked_log_to > block_number
            or checked_log_to - checked_log_from + 1 != log_span
        ):
            raise ValueError(f"{label} invalid log block range")

    return {
        "chain_id": 1,
        "rpc_url_redacted": rpc_url,
        "reth_address": _DEPOSIT_PROBE_RETH_ADDRESS,
        "multicall3_address": _MINIPOOL_SCAN_MULTICALL3,
        "block_number": block_number,
        "block_hash": block_hash,
        "block_timestamp": block_timestamp,
        "base_fee_per_gas_wei": base_fee_str,
        "baseline_scan_schema": checked_base_schema,
        "baseline_scan_sha256": checked_base_sha,
        "baseline_block_number": checked_base_blk,
        "baseline_block_hash": checked_base_hash,
        "log_from_block": checked_log_from,
        "log_to_block": checked_log_to,
        "log_scan_blocks": log_span,
        "megapool_gas_cost": mp_gas,
        "validator_batch_size": val_batch,
        "max_pubkeys_per_megapool": max_pk,
        "requests_used": requests_used,
        "rpc_cost_usd_micros": 0,
        "evidence_count": evidence_count,
        "evidence_digest_sha256": evidence_digest,
    }


def _validate_saturn_exit_unlocks_validators(
    raw_entries: Any,
    *,
    validator_count: int,
    exiting_count: int,
    locked_count: int,
    max_pubkeys: int,
    label: str,
) -> int:
    if not isinstance(raw_entries, list):
        raise ValueError(f"{label} must be a list")
    if exiting_count == 0 and locked_count == 0:
        if raw_entries:
            raise ValueError(f"{label} must be empty when exiting and locked counts are 0")
        return 0
    prev_vid = -1
    exiting_seen = 0
    locked_seen = 0
    pubkeys_captured = 0
    expected_pk = min(len(raw_entries), max_pubkeys)
    for idx, item in enumerate(raw_entries):
        ilabel = f"{label}[{idx}]"
        if not isinstance(item, dict) or set(item) != _SATURN_EXIT_UNLOCKS_VALIDATOR_KEYS:
            raise ValueError(f"{ilabel} must carry exact validator keys")
        vid = _reth_req_nonneg_int(item, "validator_id", ilabel)
        if vid >= validator_count or vid <= prev_vid:
            raise ValueError(f"{ilabel}.validator_id invalid or unsorted")
        is_exiting = _reth_req_bool(item, "exiting", ilabel)
        is_locked = _reth_req_bool(item, "locked", ilabel)
        if not (is_exiting or is_locked):
            raise ValueError(f"{ilabel} must be exiting or locked")
        _reth_req_uint_str(item, "exit_balance", ilabel)
        _reth_req_uint_str(item, "withdrawable_epoch", ilabel)
        pk = item.get("pubkey_hex")
        if idx < expected_pk:
            if type(pk) is not str or _PUBKEY48_RE.fullmatch(pk) is None or pk == _ZERO_PUBKEY48:
                raise ValueError(f"{ilabel}.pubkey_hex must be non-zero 48-byte lowercase hex")
            pubkeys_captured += 1
        elif pk is not None:
            raise ValueError(f"{ilabel}.pubkey_hex must be null beyond max_pubkeys_per_megapool")
        if is_exiting:
            exiting_seen += 1
        if is_locked:
            locked_seen += 1
        prev_vid = vid
    if exiting_seen != exiting_count or locked_seen != locked_count:
        raise ValueError(f"{label} exiting/locked counts disagree with megapool state")
    return pubkeys_captured


def _ingest_reth_saturn_exit_unlocks(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(
        path, hash_key="report_sha256", label="reth saturn exit unlocks"
    )
    _require_nested_non_authority(doc, "reth saturn exit unlocks", require_direct_gate_false=True)
    _require_locked_non_authority(doc, "reth saturn exit unlocks")
    label = "reth_saturn_exit_unlocks"
    if doc.get("schema") != _SATURN_EXIT_UNLOCKS_SCHEMA:
        raise ValueError(f"{label}.schema must be {_SATURN_EXIT_UNLOCKS_SCHEMA!r}")

    prov = _validate_saturn_exit_unlocks_provenance(doc.get("provenance"), f"{label}.provenance")
    if "evidence" in doc:
        raw_ev = doc["evidence"]
        if (
            not isinstance(raw_ev, list)
            or len(raw_ev) != prov["evidence_count"]
            or sha256_hex(canonical_json(raw_ev)) != prov["evidence_digest_sha256"]
        ):
            raise ValueError(f"{label}.evidence conflicts with provenance evidence digest/count")

    raw_summary = doc.get("summary")
    raw_watched = doc.get("watched_megapools")
    raw_events = doc.get("unlock_events")
    if not isinstance(raw_summary, dict) or set(raw_summary) != _SATURN_EXIT_UNLOCKS_SUMMARY_KEYS:
        raise ValueError(f"{label}.summary must carry exact summary keys")
    if not isinstance(raw_watched, list) or len(raw_watched) > _SATURN_EXIT_UNLOCKS_MAX_WATCHED:
        raise ValueError(f"{label}.watched_megapools invalid")
    if not isinstance(raw_events, list):
        raise ValueError(f"{label}.unlock_events must be a list")
    if not raw_watched and prov["log_scan_blocks"] != 0:
        raise ValueError(f"{label} log_scan_blocks must be 0 when watched_megapools is empty")

    block_number = prov["block_number"]
    baseline_block = prov["baseline_block_number"]
    mp_gas = prov["megapool_gas_cost"]
    max_pk = prov["max_pubkeys_per_megapool"]

    seen_addrs: set[str] = set()
    prev_sort: tuple[int, int, int, str] | None = None
    watched_out: list[dict[str, Any]] = []
    still_locked = 0
    unlocked_callable = 0
    unlocked_swept = 0
    total_exiting = 0
    total_pubkeys = 0
    locked_dist_sum = 0
    locked_proto_sum = 0
    callable_proto_sum = 0
    total_proto_delta = 0

    for idx, row in enumerate(raw_watched):
        rlabel = f"{label}.watched_megapools[{idx}]"
        if not isinstance(row, dict) or set(row) != _SATURN_EXIT_UNLOCKS_WATCHED_RAW_KEYS:
            raise ValueError(f"{rlabel} must carry exact watched megapool keys")
        addr = row.get("address")
        if (
            type(addr) is not str
            or _DEPOSIT_PROBE_ADDR_RE.fullmatch(addr) is None
            or addr == _DEPOSIT_PROBE_ZERO_ADDR
            or addr in seen_addrs
        ):
            raise ValueError(f"{rlabel}.address invalid or duplicate")
        node_addr = row.get("node_address")
        if node_addr is not None and (
            type(node_addr) is not str
            or _DEPOSIT_PROBE_ADDR_RE.fullmatch(node_addr) is None
            or node_addr == _DEPOSIT_PROBE_ZERO_ADDR
        ):
            raise ValueError(f"{rlabel}.node_address invalid")

        eth_s = _reth_req_uint_str(row, "eth_balance_wei", rlabel)
        dist_s = _reth_req_uint_str(row, "distributable_balance_wei", rlabel)
        proto_s = _reth_req_uint_str(row, "protocol_share_eth_wei", rlabel)
        ref_s = _reth_req_uint_str(row, "refund_value_wei", rlabel)
        debt_s = _reth_req_uint_str(row, "debt_wei", rlabel)
        be_s = _reth_req_uint_str(row, "breakeven_base_fee_wei", rlabel)
        active_cnt = _reth_req_nonneg_int(row, "active_validator_count", rlabel)
        val_cnt = _reth_req_nonneg_int(row, "validator_count", rlabel)
        exiting_cnt = _reth_req_nonneg_int(row, "exiting_validator_count", rlabel)
        locked_cnt = _reth_req_nonneg_int(row, "locked_validator_count", rlabel)
        gas_cost = _reth_req_nonneg_int(row, "gas_cost", rlabel)
        status = row.get("status")
        unlocked_flag = _reth_req_bool(row, "unlocked_since_baseline", rlabel)

        eth_wei = int(eth_s, 10)
        dist_wei = int(dist_s, 10)
        proto_wei = int(proto_s, 10)
        if not (0 <= proto_wei <= dist_wei <= eth_wei):
            raise ValueError(f"{rlabel} invalid reward hierarchy")
        if (
            val_cnt > _SATURN_EXIT_UNLOCKS_MAX_VALIDATORS
            or active_cnt > val_cnt
            or exiting_cnt > val_cnt
            or locked_cnt > val_cnt
        ):
            raise ValueError(f"{rlabel} validator count out of bounds")
        if gas_cost != mp_gas:
            raise ValueError(f"{rlabel}.gas_cost must equal provenance.megapool_gas_cost")
        if int(be_s, 10) != (proto_wei * 100) // (10_000 * gas_cost):
            raise ValueError(f"{rlabel}.breakeven_base_fee_wei mismatch")
        if type(status) is not str or status not in _SATURN_EXIT_UNLOCKS_STATUSES:
            raise ValueError(f"{rlabel}.status invalid")

        base_exit = row.get("baseline_exiting_validator_count")
        base_pend = row.get("baseline_pending_rewards_wei")
        base_proto = row.get("baseline_protocol_share_eth_wei")
        blk_elapsed = row.get("blocks_elapsed")
        pend_delta = row.get("pending_rewards_delta_wei")
        proto_delta = row.get("protocol_share_delta_wei")
        exit_delta = row.get("exiting_validator_count_delta")
        vel_s = row.get("protocol_share_per_1000_blocks_wei")
        base_bundle = (
            base_exit,
            base_pend,
            base_proto,
            blk_elapsed,
            pend_delta,
            proto_delta,
            exit_delta,
        )
        if all(x is None for x in base_bundle):
            if vel_s is not None or unlocked_flag is not False:
                raise ValueError(f"{rlabel} conflicting null baseline fields")
            checked_base_exit: int | None = None
            checked_base_pend: str | None = None
            checked_base_proto: str | None = None
            checked_elapsed: int | None = None
            checked_pend_delta: str | None = None
            checked_proto_delta: str | None = None
            checked_exit_delta: int | None = None
            checked_vel: str | None = None
        elif all(x is not None for x in base_bundle):
            if baseline_block is None:
                raise ValueError(f"{rlabel} has baseline fields without provenance baseline_block")
            checked_base_exit = _reth_req_nonneg_int(
                row, "baseline_exiting_validator_count", rlabel
            )
            if checked_base_exit < 1:
                raise ValueError(f"{rlabel}.baseline_exiting_validator_count must be >= 1")
            checked_base_pend = _reth_req_uint_str(row, "baseline_pending_rewards_wei", rlabel)
            checked_base_proto = _reth_req_uint_str(row, "baseline_protocol_share_eth_wei", rlabel)
            checked_elapsed = _reth_req_nonneg_int(row, "blocks_elapsed", rlabel)
            if checked_elapsed != block_number - baseline_block:
                raise ValueError(f"{rlabel}.blocks_elapsed mismatch")
            checked_pend_delta = _reth_req_signed_int_str(row, "pending_rewards_delta_wei", rlabel)
            checked_proto_delta = _reth_req_signed_int_str(row, "protocol_share_delta_wei", rlabel)
            if type(exit_delta) is not int:
                raise ValueError(f"{rlabel}.exiting_validator_count_delta must be strict int")
            checked_exit_delta = exit_delta
            exp_pd = dist_wei - int(checked_base_pend, 10)
            exp_prd = proto_wei - int(checked_base_proto, 10)
            if (
                int(checked_pend_delta, 10) != exp_pd
                or int(checked_proto_delta, 10) != exp_prd
                or checked_exit_delta != exiting_cnt - checked_base_exit
                or unlocked_flag is not (exiting_cnt == 0)
            ):
                raise ValueError(f"{rlabel} baseline deltas mismatch")
            if checked_elapsed == 0:
                if vel_s is not None:
                    raise ValueError(f"{rlabel}.protocol_share_per_1000_blocks_wei must be null")
                checked_vel = None
            else:
                checked_vel = _reth_req_signed_int_str(
                    row, "protocol_share_per_1000_blocks_wei", rlabel
                )
                if int(checked_vel, 10) != (exp_prd * 1_000) // checked_elapsed:
                    raise ValueError(f"{rlabel}.protocol_share_per_1000_blocks_wei mismatch")
            total_proto_delta += exp_prd
        else:
            raise ValueError(f"{rlabel} partial baseline fields")

        exp_status = (
            "exit_locked"
            if exiting_cnt > 0
            else "unlocked_callable"
            if proto_wei > 0
            else "unlocked_swept"
            if (checked_base_exit is not None and checked_base_exit > 0)
            else "idle"
        )
        if status != exp_status:
            raise ValueError(f"{rlabel}.status expected {exp_status!r}, got {status!r}")

        pk_cnt = _validate_saturn_exit_unlocks_validators(
            row.get("exiting_validators"),
            validator_count=val_cnt,
            exiting_count=exiting_cnt,
            locked_count=locked_cnt,
            max_pubkeys=max_pk,
            label=f"{rlabel}.exiting_validators",
        )

        rank = 0 if status == "unlocked_callable" else 1 if status == "exit_locked" else 2
        sort_key = (rank, exiting_cnt, -proto_wei, addr)
        if prev_sort is not None and not (prev_sort < sort_key):
            raise ValueError(f"{rlabel} watched_megapools not sorted by unlock imminence")
        prev_sort = sort_key
        seen_addrs.add(addr)

        if status == "exit_locked":
            still_locked += 1
            locked_dist_sum += dist_wei
            locked_proto_sum += proto_wei
        elif status == "unlocked_callable":
            unlocked_callable += 1
            callable_proto_sum += proto_wei
        elif status == "unlocked_swept":
            unlocked_swept += 1
        total_exiting += exiting_cnt
        total_pubkeys += pk_cnt

        watched_out.append(
            {
                "address": addr,
                "node_address": node_addr,
                "eth_balance_wei": eth_s,
                "distributable_balance_wei": dist_s,
                "protocol_share_eth_wei": proto_s,
                "refund_value_wei": ref_s,
                "active_validator_count": active_cnt,
                "validator_count": val_cnt,
                "exiting_validator_count": exiting_cnt,
                "locked_validator_count": locked_cnt,
                "debt_wei": debt_s,
                "gas_cost": gas_cost,
                "breakeven_base_fee_wei": be_s,
                "status": status,
                "unlocked_since_baseline": unlocked_flag,
                "baseline_exiting_validator_count": checked_base_exit,
                "baseline_pending_rewards_wei": checked_base_pend,
                "baseline_protocol_share_eth_wei": checked_base_proto,
                "blocks_elapsed": checked_elapsed,
                "pending_rewards_delta_wei": checked_pend_delta,
                "protocol_share_delta_wei": checked_proto_delta,
                "exiting_validator_count_delta": checked_exit_delta,
                "protocol_share_per_1000_blocks_wei": checked_vel,
                "pubkeys_captured_count": pk_cnt,
            }
        )

    if prov["log_scan_blocks"] == 0 and raw_events:
        raise ValueError(f"{label}.unlock_events must be empty when log_scan_blocks == 0")

    events_out: list[dict[str, Any]] = []
    prev_ev: tuple[int, int] | None = None
    bundled_burns = 0
    for idx, ev in enumerate(raw_events):
        elabel = f"{label}.unlock_events[{idx}]"
        if not isinstance(ev, dict) or set(ev) != _SATURN_EXIT_UNLOCKS_EVENT_KEYS:
            raise ValueError(f"{elabel} must carry exact unlock event keys")
        ev_blk = _reth_req_nonneg_int(ev, "block_number", elabel)
        ev_log_idx = _reth_req_nonneg_int(ev, "log_index", elabel)
        if (
            prov["log_from_block"] is None
            or prov["log_to_block"] is None
            or not (prov["log_from_block"] <= ev_blk <= prov["log_to_block"])
        ):
            raise ValueError(f"{elabel}.block_number outside log scan window")
        ev_tx = ev.get("tx_hash")
        if (
            type(ev_tx) is not str
            or _DEPOSIT_PROBE_HASH32_RE.fullmatch(ev_tx) is None
            or ev_tx == _DEPOSIT_PROBE_ZERO_HASH32
        ):
            raise ValueError(f"{elabel}.tx_hash invalid")
        ev_mp = ev.get("megapool_address")
        if type(ev_mp) is not str or ev_mp not in seen_addrs:
            raise ValueError(f"{elabel}.megapool_address not in watched_megapools")
        ev_eth = _reth_req_uint_str(ev, "eth_deposited_wei", elabel)
        ev_bundled = _reth_req_bool(ev, "same_tx_burn_bundled", elabel)
        ev_key = (ev_blk, ev_log_idx)
        if prev_ev is not None and not (prev_ev < ev_key):
            raise ValueError(f"{elabel} unlock_events not sorted ascending")
        prev_ev = ev_key
        if ev_bundled:
            bundled_burns += 1
        events_out.append(
            {
                "block_number": ev_blk,
                "log_index": ev_log_idx,
                "tx_hash": ev_tx,
                "megapool_address": ev_mp,
                "eth_deposited_wei": ev_eth,
                "same_tx_burn_bundled": ev_bundled,
            }
        )

    expected_summary = {
        "watched_count": len(watched_out),
        "still_exit_locked_count": still_locked,
        "unlocked_callable_count": unlocked_callable,
        "unlocked_swept_count": unlocked_swept,
        "total_exiting_validators": total_exiting,
        "total_pubkeys_captured": total_pubkeys,
        "total_locked_distributable_eth_wei": str(locked_dist_sum),
        "total_locked_protocol_share_eth_wei": str(locked_proto_sum),
        "total_callable_protocol_share_eth_wei": str(callable_proto_sum),
        "total_protocol_share_delta_wei": str(total_proto_delta),
        "unlock_deposit_events_observed": len(events_out),
        "unlock_same_tx_bundled_burns_observed": bundled_burns,
    }
    if raw_summary != expected_summary:
        raise ValueError(f"{label}.summary conflicts with watched_megapools/unlock_events")

    top0 = watched_out[0] if watched_out else None
    top_imminent: dict[str, Any] | None = (
        None
        if top0 is None
        else {
            "address": top0["address"],
            "node_address": top0["node_address"],
            "exiting_validator_count": top0["exiting_validator_count"],
            "locked_validator_count": top0["locked_validator_count"],
            "distributable_balance_wei": top0["distributable_balance_wei"],
            "protocol_share_eth_wei": top0["protocol_share_eth_wei"],
            "breakeven_base_fee_wei": top0["breakeven_base_fee_wei"],
            "status": top0["status"],
            "unlocked_since_baseline": top0["unlocked_since_baseline"],
            "protocol_share_delta_wei": top0["protocol_share_delta_wei"],
            "protocol_share_per_1000_blocks_wei": top0["protocol_share_per_1000_blocks_wei"],
            "pubkeys_captured_count": top0["pubkeys_captured_count"],
        }
    )

    return {
        "available": True,
        "schema": _SATURN_EXIT_UNLOCKS_SCHEMA,
        "report_sha256": doc["report_sha256"],
        "provenance": prov,
        "summary": expected_summary,
        "top_imminent_unlock": top_imminent,
        "watched_megapools": watched_out,
        "unlock_events": events_out,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _reth_req_pos_uint_str(section: dict[str, Any], key: str, label: str) -> str:
    value = section.get(key)
    if type(value) is not str or _CANONICAL_POS_UINT_STR_RE.fullmatch(value) is None:
        raise ValueError(f"{label}.{key} must be a canonical positive decimal uint string")
    return value


def _ingest_reth_whale_osaka_drill(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(
        path, hash_key="report_sha256", label="reth whale osaka drill"
    )
    _require_nested_non_authority(doc, "reth whale osaka drill", require_direct_gate_false=True)
    _require_locked_non_authority(doc, "reth whale osaka drill")
    label = "reth_whale_osaka_drill"
    if doc.get("schema") != _WHALE_OSAKA_DRILL_SCHEMA:
        raise ValueError(f"{label}.schema must be {_WHALE_OSAKA_DRILL_SCHEMA!r}")
    if doc.get("shadow_only") is not True:
        raise ValueError(f"{label}.shadow_only must be true")
    if doc.get("real_state_only") is not False:
        raise ValueError(f"{label}.real_state_only must be false")
    if doc.get("raw_signed_tx_redacted") is not True:
        raise ValueError(f"{label}.raw_signed_tx_redacted must be true")

    top_dep_s = _reth_req_pos_uint_str(doc, "synthetic_whale_exit_deposit_wei", label)
    top_dep = int(top_dep_s, 10)

    prov = doc.get("fork_provenance")
    plabel = f"{label}.fork_provenance"
    if not isinstance(prov, dict):
        raise ValueError(f"{plabel} must be an object")
    if _reth_req_nonneg_int(prov, "chain_id", plabel) != 1:
        raise ValueError(f"{plabel}.chain_id must be 1")
    hardfork = prov.get("hardfork")
    if type(hardfork) is not str or hardfork not in _WHALE_OSAKA_DRILL_HARDFORKS:
        raise ValueError(f"{plabel}.hardfork invalid")
    anvil_backend = prov.get("anvil_backend")
    if type(anvil_backend) is not str or anvil_backend not in _WHALE_OSAKA_DRILL_BACKENDS:
        raise ValueError(f"{plabel}.anvil_backend invalid")
    fork_block = _reth_req_nonneg_int(prov, "fork_block_number", plabel)
    state_block = _reth_req_nonneg_int(prov, "state_block_number", plabel)
    if fork_block < 1 or state_block < 1:
        raise ValueError(f"{plabel} block numbers must be >= 1")
    fork_hash = prov.get("fork_block_hash")
    state_hash = prov.get("state_block_hash")
    for hname, hval in (("fork_block_hash", fork_hash), ("state_block_hash", state_hash)):
        if (
            type(hval) is not str
            or _DEPOSIT_PROBE_HASH32_RE.fullmatch(hval) is None
            or hval == _DEPOSIT_PROBE_ZERO_HASH32
        ):
            raise ValueError(f"{plabel}.{hname} must be non-zero lowercase 32-byte hex")
    if _reth_req_pos_uint_str(prov, "synthetic_whale_exit_deposit_wei", plabel) != top_dep_s:
        raise ValueError(f"{plabel}.synthetic_whale_exit_deposit_wei conflicts with top-level")
    before_s = _reth_req_uint_str(prov, "reth_eth_balance_before_injection_wei", plabel)
    after_s = _reth_req_uint_str(prov, "reth_eth_balance_after_injection_wei", plabel)
    if int(after_s, 10) != int(before_s, 10) + top_dep:
        raise ValueError(f"{plabel} rETH balance after injection conflicts with synthetic deposit")
    rate_s = _reth_req_pos_uint_str(prov, "exchange_rate_wad", plabel)
    max_burn_s = _reth_req_pos_uint_str(prov, "max_burnable_reth_wei", plabel)
    exec_bf_s = _reth_req_pos_uint_str(prov, "execution_base_fee_wei", plabel)
    if int(max_burn_s, 10) > (int(after_s, 10) * _DEPOSIT_PROBE_WAD) // int(rate_s, 10):
        raise ValueError(f"{plabel}.max_burnable_reth_wei exceeds collateral / exchange_rate")
    _reth_req_uint_str(prov, "light_inventory_cap_reth_wei", plabel)
    _reth_req_uint_str(prov, "full_inventory_cap_reth_wei", plabel)
    _reth_req_uint_str(prov, "inventory_funding_reth_wei", plabel)
    sentinel_val = _reth_req_nonneg_int(prov, "inventory_min_dust_sentinel_wei", plabel)
    if sentinel_val > _WHALE_OSAKA_DRILL_MAX_SENTINEL:
        raise ValueError(f"{plabel}.inventory_min_dust_sentinel_wei out of range")
    refill_bps = _reth_req_bps_int(prov, "inventory_refill_cost_bps", plabel)
    bribe_share_bps = _reth_req_bps_int(prov, "bribe_share_bps", plabel)

    for sha_k in (
        "reth_code_sha256",
        "ekubo_code_sha256",
        "univ4_code_sha256",
        "univ3_code_sha256",
        "weth_code_sha256",
        "wsteth_code_sha256",
    ):
        _reth_req_sha256(prov, sha_k, plabel)
    for addr_k in (
        "reth_address",
        "ekubo_core_address",
        "univ4_pool_manager_address",
        "univ3_pool_address",
        "weth_address",
        "wsteth_address",
        "atomic_executor_address",
        "inventory_executor_address",
        "inventory_reth_donor_address",
    ):
        aval = prov.get(addr_k)
        if type(aval) is not str or _DEPOSIT_PROBE_ADDR_RE.fullmatch(aval) is None:
            raise ValueError(f"{plabel}.{addr_k} must be a lowercase 20-byte hex address")

    raw_bfs = prov.get("base_fees_wei")
    if not isinstance(raw_bfs, list) or not raw_bfs:
        raise ValueError(f"{plabel}.base_fees_wei must be a non-empty list")
    bf_ints: list[int] = []
    for idx, bf_item in enumerate(raw_bfs):
        if type(bf_item) is not str or _CANONICAL_POS_UINT_STR_RE.fullmatch(bf_item) is None:
            raise ValueError(f"{plabel}.base_fees_wei[{idx}] invalid")
        bf_ints.append(int(bf_item, 10))
    if bf_ints != sorted(set(bf_ints)):
        raise ValueError(f"{plabel}.base_fees_wei must be strictly ascending")

    sizing_quotes = doc.get("sizing_quotes")
    expected_q_keys = {
        *_WHALE_OSAKA_DRILL_ATOMIC_STRATEGIES,
        "inventory_light_replacement",
        "inventory_full_whale_replacement",
    }
    if not isinstance(sizing_quotes, dict) or set(sizing_quotes) != expected_q_keys:
        raise ValueError(f"{label}.sizing_quotes keys mismatch")

    strategies = doc.get("strategies")
    if not isinstance(strategies, dict) or set(strategies) != _WHALE_OSAKA_DRILL_STRATEGY_SET:
        raise ValueError(f"{label}.strategies must carry exact 5 strategy keys")

    max_burn_int = int(max_burn_s, 10)
    gas_by_s: dict[str, int] = {}
    cd_by_s: dict[str, int] = {}
    burn_by_s: dict[str, str] = {}
    cap_by_s: dict[str, str] = {}
    executed_cnt = 0
    passed_cnt = 0
    all_zero_res = True
    all_single_burn = True

    for name in _WHALE_OSAKA_DRILL_STRATEGY_NAMES:
        rec = strategies[name]
        slabel = f"{label}.strategies.{name}"
        if not isinstance(rec, dict) or rec.get("strategy") != name:
            raise ValueError(f"{slabel} invalid strategy entry")
        is_atomic = name in _WHALE_OSAKA_DRILL_ATOMIC_STRATEGIES
        if rec.get("kind") != ("atomic" if is_atomic else "inventory"):
            raise ValueError(f"{slabel}.kind mismatch")
        executed = _reth_req_bool(rec, "executed_on_fork", slabel)
        passed = _reth_req_bool(rec, "passed", slabel)
        zero_res = _reth_req_bool(rec, "zero_wei_residuals", slabel)
        single_burn = _reth_req_bool(rec, "single_burn_verified", slabel)
        cap_s = _reth_req_uint_str(rec, "capital_deployed_reth_wei", slabel)
        burn_s = _reth_req_uint_str(rec, "reth_burned_wei", slabel)
        eth_red_s = _reth_req_uint_str(rec, "eth_redeemed_wei", slabel)
        tx_fee_s = _reth_req_uint_str(rec, "tx_gas_fee_wei", slabel)
        gas_u = _reth_req_nonneg_int(rec, "gas_used", slabel)
        cd_b = _reth_req_nonneg_int(rec, "calldata_bytes", slabel)
        _reth_req_nonneg_int(rec, "access_list_entries", slabel)

        if executed:
            tx_h = rec.get("tx_hash")
            if type(tx_h) is not str or _DEPOSIT_PROBE_HASH32_RE.fullmatch(tx_h) is None:
                raise ValueError(f"{slabel}.tx_hash invalid")
            tx_st = rec.get("status")
            if type(tx_st) is not int or tx_st not in (0, 1):
                raise ValueError(f"{slabel}.status invalid")
            if gas_u < _WHALE_OSAKA_DRILL_MIN_TX_GAS or cd_b < 4:
                raise ValueError(f"{slabel} gas_used/calldata_bytes below minimum")
            burn_i = int(burn_s, 10)
            eth_red_i = int(eth_red_s, 10)
            tx_fee_i = int(tx_fee_s, 10)
            if burn_i > max_burn_int:
                raise ValueError(f"{slabel}.reth_burned_wei exceeds max_burnable_reth_wei")
            if passed:
                if tx_st != 1 or not zero_res or not single_burn:
                    raise ValueError(f"{slabel} passed=True conflicts with execution invariants")
                if rec.get("tokens_burned_event_count") != 1:
                    raise ValueError(f"{slabel}.tokens_burned_event_count must be 1")
                res_map = rec.get("residuals_wei")
                if not isinstance(res_map, dict) or not res_map:
                    raise ValueError(f"{slabel}.residuals_wei must be non-empty")
                if any(v != "0" for v in res_map.values()):
                    raise ValueError(f"{slabel}.residuals_wei contains non-zero residual")
            if is_atomic:
                if cap_s != "0":
                    raise ValueError(f"{slabel} atomic strategy must have 0 capital deployed")
                owed_i = int(_reth_req_uint_str(rec, "eth_owed_wei", slabel), 10)
                gross_i = int(_reth_req_signed_int_str(rec, "gross_profit_wei", slabel), 10)
                net_i = int(
                    _reth_req_signed_int_str(rec, "net_profit_at_execution_wei", slabel), 10
                )
                if passed and (gross_i != eth_red_i - owed_i or net_i != gross_i - tx_fee_i):
                    raise ValueError(f"{slabel} atomic profit accounting mismatch")
            else:
                if int(cap_s, 10) != burn_i:
                    raise ValueError(f"{slabel} inventory capital must equal reth_burned_wei")
                repl_i = int(
                    _reth_req_uint_str(rec, "best_atomic_replacement_eth_cost_wei", slabel), 10
                )
                surcharge = 0 if refill_bps == 0 else (repl_i * refill_bps + 9_999) // 10_000
                raw_net = int(
                    _reth_req_signed_int_str(rec, "raw_net_profit_at_execution_wei", slabel), 10
                )
                repl_gross = int(
                    _reth_req_signed_int_str(rec, "replacement_gross_spread_wei", slabel), 10
                )
                ref_sur = int(_reth_req_uint_str(rec, "refill_surcharge_wei", slabel), 10)
                adj0 = int(
                    _reth_req_signed_int_str(
                        rec, "replacement_adjusted_net_profit_0bps_at_execution_wei", slabel
                    ),
                    10,
                )
                adj = int(
                    _reth_req_signed_int_str(
                        rec, "replacement_adjusted_net_profit_at_execution_wei", slabel
                    ),
                    10,
                )
                if (
                    raw_net != eth_red_i - tx_fee_i
                    or repl_gross != eth_red_i - repl_i
                    or ref_sur != surcharge
                    or adj0 != (eth_red_i - repl_i) - tx_fee_i
                    or adj != (eth_red_i - repl_i) - surcharge - tx_fee_i
                ):
                    raise ValueError(f"{slabel} inventory replacement profit accounting mismatch")
        elif passed:
            raise ValueError(f"{slabel} cannot pass without executed_on_fork=True")

        if executed:
            executed_cnt += 1
        if passed:
            passed_cnt += 1
        all_zero_res = all_zero_res and zero_res
        all_single_burn = all_single_burn and single_burn
        gas_by_s[name] = gas_u
        cd_by_s[name] = cd_b
        burn_by_s[name] = burn_s
        cap_by_s[name] = cap_s

    all_passed = passed_cnt == len(_WHALE_OSAKA_DRILL_STRATEGY_NAMES)
    all_inv = bool(all_passed and all_zero_res and all_single_burn)

    table = doc.get("multi_base_fee_comparison")
    if not isinstance(table, list) or len(table) != len(bf_ints):
        raise ValueError(f"{label}.multi_base_fee_comparison length mismatch")
    winners_from_table: dict[str, str] = {}
    tri_beats_ek_all = True
    tri_beats_light_all = True
    for row, exp_bf in zip(table, bf_ints, strict=True):
        if not isinstance(row, dict):
            raise ValueError(f"{label}.multi_base_fee_comparison row must be an object")
        bf_s = _reth_req_pos_uint_str(row, "base_fee_wei", f"{label}.multi_base_fee_comparison")
        if int(bf_s, 10) != exp_bf:
            raise ValueError(f"{label}.multi_base_fee_comparison base_fee_wei mismatch")
        winner = row.get("winner_strategy")
        if type(winner) is not str or winner not in _WHALE_OSAKA_DRILL_WINNERS:
            raise ValueError(f"{label}.multi_base_fee_comparison invalid winner_strategy")
        winners_from_table[bf_s] = winner
        tri_ek_d = int(
            _reth_req_signed_int_str(
                row,
                "tri_split_vs_ekubo_single_net_delta_wei",
                f"{label}.multi_base_fee_comparison",
            ),
            10,
        )
        tri_lt_d = int(
            _reth_req_signed_int_str(
                row,
                "tri_split_vs_inventory_light_net_delta_wei",
                f"{label}.multi_base_fee_comparison",
            ),
            10,
        )
        tri_beats_ek_all = tri_beats_ek_all and (tri_ek_d > 0)
        tri_beats_light_all = tri_beats_light_all and (tri_lt_d > 0)

    raw_summary = doc.get("summary")
    sum_label = f"{label}.summary"
    if not isinstance(raw_summary, dict):
        raise ValueError(f"{sum_label} must be an object")
    if raw_summary.get("shadow_only") is not True:
        raise ValueError(f"{sum_label}.shadow_only must be true")
    _require_locked_non_authority(raw_summary, sum_label)
    if (
        doc.get("all_strategies_passed") is not all_passed
        or doc.get("all_invariants_passed") is not all_inv
        or raw_summary.get("all_strategies_passed") is not all_passed
        or raw_summary.get("all_invariants_passed") is not all_inv
        or raw_summary.get("strategies_executed_count") != executed_cnt
        or raw_summary.get("strategies_passed_count") != passed_cnt
        or raw_summary.get("all_zero_wei_residuals") is not all_zero_res
        or raw_summary.get("all_single_tokens_burned_verified") is not all_single_burn
        or raw_summary.get("gas_used_by_strategy") != gas_by_s
        or raw_summary.get("calldata_bytes_by_strategy") != cd_by_s
        or raw_summary.get("reth_burned_wei_by_strategy") != burn_by_s
        or raw_summary.get("capital_deployed_reth_wei_by_strategy") != cap_by_s
        or raw_summary.get("winners_by_base_fee_wei") != winners_from_table
        or raw_summary.get("tri_split_beats_ekubo_single_all_base_fees") is not tri_beats_ek_all
        or raw_summary.get("tri_split_beats_inventory_light_all_base_fees")
        is not tri_beats_light_all
    ):
        raise ValueError(f"{sum_label} conflicts with strategies or multi_base_fee_comparison")

    tri_ep = raw_summary.get("tri_split_active_entrypoint")
    if type(tri_ep) is not str or tri_ep not in _WHALE_OSAKA_DRILL_ENTRYPOINT_VENUES:
        raise ValueError(f"{sum_label}.tri_split_active_entrypoint invalid")
    tri_venues = raw_summary.get("tri_split_active_venues")
    if tri_venues != _WHALE_OSAKA_DRILL_ENTRYPOINT_VENUES[tri_ep]:
        raise ValueError(f"{sum_label}.tri_split_active_venues conflicts with entrypoint")

    return {
        "available": True,
        "schema": _WHALE_OSAKA_DRILL_SCHEMA,
        "report_sha256": doc["report_sha256"],
        "real_state_only": False,
        "shadow_only": True,
        "raw_signed_tx_redacted": True,
        "provenance": {
            "chain_id": 1,
            "hardfork": hardfork,
            "anvil_backend": anvil_backend,
            "fork_block_number": fork_block,
            "fork_block_hash": fork_hash,
            "state_block_number": state_block,
            "state_block_hash": state_hash,
            "execution_base_fee_wei": exec_bf_s,
            "synthetic_whale_deposit_eth_wei": top_dep_s,
            "exchange_rate_wad": rate_s,
            "max_burnable_reth_wei": max_burn_s,
            "inventory_refill_cost_bps": refill_bps,
            "bribe_share_bps": bribe_share_bps,
        },
        "summary": {
            "all_strategies_passed": all_passed,
            "all_invariants_passed": all_inv,
            "strategies_executed_count": executed_cnt,
            "strategies_passed_count": passed_cnt,
            "all_zero_wei_residuals": all_zero_res,
            "all_single_tokens_burned_verified": all_single_burn,
            "tri_split_active_entrypoint": tri_ep,
            "tri_split_active_venues": list(tri_venues),
            "tri_split_beats_ekubo_single_all_base_fees": tri_beats_ek_all,
            "tri_split_beats_inventory_light_all_base_fees": tri_beats_light_all,
            "gas_used_by_strategy": gas_by_s,
            "calldata_bytes_by_strategy": cd_by_s,
            "reth_burned_wei_by_strategy": burn_by_s,
            "capital_deployed_reth_wei_by_strategy": cap_by_s,
            "winners_by_base_fee_wei": winners_from_table,
        },
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _validate_beacon_countdown_provenance(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _BEACON_COUNTDOWN_PROVENANCE_KEYS:
        raise ValueError(f"{label} must carry exact provenance keys")
    if _reth_req_nonneg_int(raw, "chain_id", label) != 1:
        raise ValueError(f"{label}.chain_id must be 1")
    beacon_url = _validate_clean_nonempty_str(
        raw.get("beacon_url_redacted"), f"{label}.beacon_url_redacted"
    )
    if not beacon_url.startswith("https://") or any(
        ch.isspace() or ch in "?#@" for ch in beacon_url
    ):
        raise ValueError(f"{label}.beacon_url_redacted must be a redacted https URL")
    state_id = raw.get("state_id")
    if type(state_id) is not str or state_id not in _BEACON_COUNTDOWN_STATE_IDS:
        raise ValueError(f"{label}.state_id invalid")
    if _reth_req_nonneg_int(raw, "genesis_time", label) != _BEACON_COUNTDOWN_GENESIS_TIME:
        raise ValueError(f"{label}.genesis_time mismatch")
    if raw.get("genesis_validators_root") != _BEACON_COUNTDOWN_GENESIS_ROOT:
        raise ValueError(f"{label}.genesis_validators_root mismatch")
    if _reth_req_nonneg_int(raw, "slots_per_epoch", label) != _BEACON_COUNTDOWN_SLOTS_PER_EPOCH:
        raise ValueError(f"{label}.slots_per_epoch mismatch")
    if _reth_req_nonneg_int(raw, "seconds_per_slot", label) != _BEACON_COUNTDOWN_SECONDS_PER_SLOT:
        raise ValueError(f"{label}.seconds_per_slot mismatch")

    head_slot = _reth_req_nonneg_int(raw, "head_slot", label)
    if head_slot > _BEACON_COUNTDOWN_MAX_FINITE_EPOCH * _BEACON_COUNTDOWN_SLOTS_PER_EPOCH:
        raise ValueError(f"{label}.head_slot out of range")
    head_epoch = _reth_req_nonneg_int(raw, "head_epoch", label)
    if head_epoch != head_slot // _BEACON_COUNTDOWN_SLOTS_PER_EPOCH:
        raise ValueError(f"{label}.head_epoch mismatch")
    head_root = raw.get("head_root")
    if (
        type(head_root) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(head_root) is None
        or head_root == _DEPOSIT_PROBE_ZERO_HASH32
    ):
        raise ValueError(f"{label}.head_root must be non-zero lowercase 32-byte hex")
    head_ts = _reth_req_nonneg_int(raw, "head_timestamp_s", label)
    if head_ts != _BEACON_COUNTDOWN_GENESIS_TIME + head_slot * _BEACON_COUNTDOWN_SECONDS_PER_SLOT:
        raise ValueError(f"{label}.head_timestamp_s mismatch")

    if raw.get("exit_unlocks_schema") != _SATURN_EXIT_UNLOCKS_SCHEMA:
        raise ValueError(f"{label}.exit_unlocks_schema mismatch")
    ex_sha = _reth_req_sha256(raw, "exit_unlocks_sha256", label)
    ex_blk = _reth_req_nonneg_int(raw, "exit_unlocks_block_number", label)
    ex_hash = raw.get("exit_unlocks_block_hash")
    if (
        type(ex_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(ex_hash) is None
        or ex_hash == _DEPOSIT_PROBE_ZERO_HASH32
    ):
        raise ValueError(f"{label}.exit_unlocks_block_hash must be non-zero lowercase 32-byte hex")

    val_batch = _reth_req_nonneg_int(raw, "validator_batch_size", label)
    if not (1 <= val_batch <= _BEACON_COUNTDOWN_MAX_BATCH):
        raise ValueError(f"{label}.validator_batch_size out of range")
    reqs_used = _reth_req_nonneg_int(raw, "requests_used", label)
    if reqs_used < 2:
        raise ValueError(f"{label}.requests_used must be >= 2")
    if _reth_req_nonneg_int(raw, "rpc_cost_usd_micros", label) != 0:
        raise ValueError(f"{label}.rpc_cost_usd_micros must be 0")
    ev_cnt = _reth_req_nonneg_int(raw, "evidence_count", label)
    if ev_cnt != reqs_used:
        raise ValueError(f"{label}.evidence_count must equal requests_used")
    ev_digest = _reth_req_sha256(raw, "evidence_digest_sha256", label)

    return {
        "chain_id": 1,
        "beacon_url_redacted": beacon_url,
        "state_id": state_id,
        "genesis_time": _BEACON_COUNTDOWN_GENESIS_TIME,
        "genesis_validators_root": _BEACON_COUNTDOWN_GENESIS_ROOT,
        "slots_per_epoch": _BEACON_COUNTDOWN_SLOTS_PER_EPOCH,
        "seconds_per_slot": _BEACON_COUNTDOWN_SECONDS_PER_SLOT,
        "head_slot": head_slot,
        "head_epoch": head_epoch,
        "head_root": head_root,
        "head_timestamp_s": head_ts,
        "exit_unlocks_schema": _SATURN_EXIT_UNLOCKS_SCHEMA,
        "exit_unlocks_sha256": ex_sha,
        "exit_unlocks_block_number": ex_blk,
        "exit_unlocks_block_hash": ex_hash,
        "validator_batch_size": val_batch,
        "requests_used": reqs_used,
        "rpc_cost_usd_micros": 0,
        "evidence_count": ev_cnt,
        "evidence_digest_sha256": ev_digest,
    }


def _validate_beacon_countdown_validators(
    raw_vals: Any,
    *,
    megapool_addr: str,
    head_slot: int,
    head_epoch: int,
    seen_pubkeys: set[str],
    label: str,
) -> tuple[dict[str, int], int, int, int, int, list[int]]:
    if not isinstance(raw_vals, list):
        raise ValueError(f"{label} must be a list")
    expected_creds = (
        f"0x01{'0' * 22}{megapool_addr[2:]}",
        f"0x02{'0' * 22}{megapool_addr[2:]}",
    )
    prev_vid = -1
    status_counts: dict[str, int] = {}
    slashed_cnt = 0
    ready_cnt = 0
    far_future_cnt = 0
    bal_sum = 0
    finite_epochs: list[int] = []

    for idx, item in enumerate(raw_vals):
        vlabel = f"{label}[{idx}]"
        if not isinstance(item, dict) or set(item) != _BEACON_COUNTDOWN_VALIDATOR_KEYS:
            raise ValueError(f"{vlabel} must carry exact validator keys")
        vid = _reth_req_nonneg_int(item, "validator_id", vlabel)
        if vid >= _BEACON_COUNTDOWN_MAX_VALIDATORS or vid <= prev_vid:
            raise ValueError(f"{vlabel}.validator_id invalid or unsorted")
        pk = item.get("pubkey_hex")
        if (
            type(pk) is not str
            or _PUBKEY48_RE.fullmatch(pk) is None
            or pk == _ZERO_PUBKEY48
            or pk in seen_pubkeys
        ):
            raise ValueError(f"{vlabel}.pubkey_hex invalid or duplicate")
        b_idx = _reth_req_nonneg_int(item, "beacon_index", vlabel)
        if b_idx > _BEACON_COUNTDOWN_JS_MAX_SAFE_INT:
            raise ValueError(f"{vlabel}.beacon_index out of JS safe range")
        status = item.get("status")
        if type(status) is not str or status not in _BEACON_COUNTDOWN_VAL_STATUSES:
            raise ValueError(f"{vlabel}.status invalid")
        bal_i = int(_reth_req_uint_str(item, "balance_gwei", vlabel), 10)
        eff_i = int(_reth_req_uint_str(item, "effective_balance_gwei", vlabel), 10)
        if bal_i > _BEACON_COUNTDOWN_UINT64_MAX or eff_i > _BEACON_COUNTDOWN_UINT64_MAX:
            raise ValueError(f"{vlabel} Gwei balance exceeds uint64")
        wc = item.get("withdrawal_credentials")
        if (
            type(wc) is not str
            or wc not in expected_creds
            or item.get("withdrawal_credentials_verified") is not True
        ):
            raise ValueError(f"{vlabel}.withdrawal_credentials mismatch against Megapool")
        slashed = _reth_req_bool(item, "slashed", vlabel)
        if status in ("active_slashed", "exited_slashed") and not slashed:
            raise ValueError(f"{vlabel} slashed status conflicts with slashed=False")

        act_i = int(_reth_req_uint_str(item, "activation_epoch", vlabel), 10)
        exit_i = int(_reth_req_uint_str(item, "exit_epoch", vlabel), 10)
        w_i = int(_reth_req_uint_str(item, "withdrawable_epoch", vlabel), 10)
        for ep_v in (act_i, exit_i, w_i):
            if ep_v > _BEACON_COUNTDOWN_UINT64_MAX or (
                ep_v != _BEACON_COUNTDOWN_FAR_FUTURE_EPOCH
                and ep_v > _BEACON_COUNTDOWN_MAX_FINITE_EPOCH
            ):
                raise ValueError(f"{vlabel} epoch out of range")

        exp_ready = status in ("withdrawal_possible", "withdrawal_done") or (
            w_i != _BEACON_COUNTDOWN_FAR_FUTURE_EPOCH and w_i <= head_epoch
        )
        if _reth_req_bool(item, "ready_for_final_balance", vlabel) is not exp_ready:
            raise ValueError(f"{vlabel}.ready_for_final_balance mismatch")
        if w_i == _BEACON_COUNTDOWN_FAR_FUTURE_EPOCH:
            exp_ep_u: int | None = None
            exp_slot: int | None = None
            exp_secs: int | None = None
            exp_ts: int | None = None
            far_future_cnt += 1
        else:
            exp_ep_u = max(0, w_i - head_epoch)
            exp_slot = w_i * _BEACON_COUNTDOWN_SLOTS_PER_EPOCH
            exp_secs = max(0, exp_slot - head_slot) * _BEACON_COUNTDOWN_SECONDS_PER_SLOT
            exp_ts = _BEACON_COUNTDOWN_GENESIS_TIME + exp_slot * _BEACON_COUNTDOWN_SECONDS_PER_SLOT
            finite_epochs.append(w_i)
        for k_name, exp_v in (
            ("epochs_until_withdrawable", exp_ep_u),
            ("withdrawable_slot", exp_slot),
            ("seconds_until_withdrawable", exp_secs),
            ("withdrawable_timestamp_s", exp_ts),
        ):
            act_v = item.get(k_name)
            if act_v != exp_v or type(act_v) is not type(exp_v):
                raise ValueError(f"{vlabel}.{k_name} mismatch")

        prev_vid = vid
        seen_pubkeys.add(pk)
        status_counts[status] = status_counts.get(status, 0) + 1
        if slashed:
            slashed_cnt += 1
        if exp_ready:
            ready_cnt += 1
        bal_sum += bal_i

    return (
        {k: status_counts[k] for k in sorted(status_counts)},
        slashed_cnt,
        ready_cnt,
        far_future_cnt,
        bal_sum,
        finite_epochs,
    )


def _ingest_reth_beacon_countdown(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(
        path, hash_key="report_sha256", label="reth beacon countdown"
    )
    _require_nested_non_authority(doc, "reth beacon countdown", require_direct_gate_false=True)
    _require_locked_non_authority(doc, "reth beacon countdown")
    label = "reth_beacon_countdown"
    if doc.get("schema") != _BEACON_COUNTDOWN_SCHEMA:
        raise ValueError(f"{label}.schema must be {_BEACON_COUNTDOWN_SCHEMA!r}")

    prov = _validate_beacon_countdown_provenance(doc.get("provenance"), f"{label}.provenance")
    raw_ev = doc.get("evidence")
    if (
        not isinstance(raw_ev, list)
        or len(raw_ev) != prov["evidence_count"]
        or sha256_hex(canonical_json(raw_ev)) != prov["evidence_digest_sha256"]
    ):
        raise ValueError(f"{label}.evidence conflicts with provenance evidence digest/count")

    raw_summary = doc.get("summary")
    raw_mps = doc.get("megapools")
    if not isinstance(raw_summary, dict) or set(raw_summary) != _BEACON_COUNTDOWN_SUMMARY_KEYS:
        raise ValueError(f"{label}.summary must carry exact summary keys")
    if not isinstance(raw_mps, list) or len(raw_mps) > _BEACON_COUNTDOWN_MAX_MEGAPOOLS:
        raise ValueError(f"{label}.megapools invalid")

    head_slot = prov["head_slot"]
    head_epoch = prov["head_epoch"]
    seen_addrs: set[str] = set()
    seen_pubkeys: set[str] = set()
    prev_sort: tuple[int, int, int, str] | None = None
    mps_out: list[dict[str, Any]] = []

    vals_req = 0
    vals_res = 0
    slashed_tot = 0
    ready_tot = 0
    far_tot = 0
    ready_now_c = 0
    imm_c = 0
    near_c = 0
    del_sl_c = 0
    del_gt7d_c = 0
    unk_far_c = 0
    locked_proto = 0
    ready_proto = 0
    imm_proto = 0

    for idx, row in enumerate(raw_mps):
        rlabel = f"{label}.megapools[{idx}]"
        if not isinstance(row, dict) or set(row) != _BEACON_COUNTDOWN_MEGAPOOL_RAW_KEYS:
            raise ValueError(f"{rlabel} must carry exact megapool keys")
        addr = row.get("address")
        if (
            type(addr) is not str
            or _DEPOSIT_PROBE_ADDR_RE.fullmatch(addr) is None
            or addr == _DEPOSIT_PROBE_ZERO_ADDR
            or addr in seen_addrs
        ):
            raise ValueError(f"{rlabel}.address invalid or duplicate")
        node_addr = row.get("node_address")
        if node_addr is not None and (
            type(node_addr) is not str
            or _DEPOSIT_PROBE_ADDR_RE.fullmatch(node_addr) is None
            or node_addr == _DEPOSIT_PROBE_ZERO_ADDR
        ):
            raise ValueError(f"{rlabel}.node_address invalid")
        watch_status = row.get("watch_status")
        if type(watch_status) is not str or watch_status not in _SATURN_EXIT_UNLOCKS_STATUSES:
            raise ValueError(f"{rlabel}.watch_status invalid")
        proto_s = _reth_req_uint_str(row, "protocol_share_eth_wei", rlabel)
        dist_s = _reth_req_uint_str(row, "distributable_balance_wei", rlabel)
        proto_wei = int(proto_s, 10)
        if proto_wei > int(dist_s, 10):
            raise ValueError(f"{rlabel}.protocol_share_eth_wei exceeds distributable")
        ex_cnt = _reth_req_nonneg_int(row, "exiting_validator_count", rlabel)
        cap_cnt = _reth_req_nonneg_int(row, "exiting_pubkeys_captured", rlabel)
        res_cnt = _reth_req_nonneg_int(row, "exiting_validators_resolved", rlabel)
        if (
            ex_cnt > _BEACON_COUNTDOWN_MAX_VALIDATORS
            or not (0 <= res_cnt <= cap_cnt <= ex_cnt)
            or (watch_status == "exit_locked") != (ex_cnt > 0)
        ):
            raise ValueError(f"{rlabel} validator counts or watch_status inconsistent")
        all_res = _reth_req_bool(row, "all_exiting_pubkeys_resolved", rlabel)
        if all_res is not (res_cnt == ex_cnt):
            raise ValueError(f"{rlabel}.all_exiting_pubkeys_resolved mismatch")

        (
            exp_sc,
            exp_sl,
            exp_rd,
            exp_ff,
            exp_bal,
            finite_epochs,
        ) = _validate_beacon_countdown_validators(
            row.get("validators"),
            megapool_addr=addr,
            head_slot=head_slot,
            head_epoch=head_epoch,
            seen_pubkeys=seen_pubkeys,
            label=f"{rlabel}.validators",
        )
        sc = row.get("status_counts")
        if (
            len(row["validators"]) != res_cnt
            or not isinstance(sc, dict)
            or sc != exp_sc
            or list(sc.keys()) != sorted(exp_sc.keys())
            or _reth_req_nonneg_int(row, "slashed_count", rlabel) != exp_sl
            or _reth_req_nonneg_int(row, "ready_for_final_balance_count", rlabel) != exp_rd
            or _reth_req_nonneg_int(row, "far_future_exit_count", rlabel) != exp_ff
            or int(_reth_req_uint_str(row, "total_validator_balance_gwei", rlabel), 10) != exp_bal
        ):
            raise ValueError(f"{rlabel} validator aggregates conflict with validators list")

        if ex_cnt == 0 or res_cnt == 0 or exp_ff > 0:
            exp_max_w: int | None = None
            exp_slot: int | None = None
            exp_ep_u: int | None = None
            exp_secs: int | None = None
            exp_ts: int | None = None
        else:
            exp_max_w = max(finite_epochs)
            exp_slot = exp_max_w * _BEACON_COUNTDOWN_SLOTS_PER_EPOCH
            exp_ep_u = max(0, exp_max_w - head_epoch)
            exp_secs = max(0, exp_slot - head_slot) * _BEACON_COUNTDOWN_SECONDS_PER_SLOT
            exp_ts = _BEACON_COUNTDOWN_GENESIS_TIME + exp_slot * _BEACON_COUNTDOWN_SECONDS_PER_SLOT

        for k_name, exp_v in (
            ("max_withdrawable_epoch", exp_max_w),
            ("earliest_unlock_slot", exp_slot),
            ("epochs_until_unlock", exp_ep_u),
            ("seconds_until_unlock", exp_secs),
            ("earliest_unlock_timestamp_s", exp_ts),
        ):
            act_v = row.get(k_name)
            if act_v != exp_v or type(act_v) is not type(exp_v):
                raise ValueError(f"{rlabel}.{k_name} mismatch")

        if ex_cnt == 0:
            exp_readiness = "already_unlocked"
        elif res_cnt == 0 or exp_ff > 0 or exp_ep_u is None or exp_secs is None:
            exp_readiness = "unknown_far_future"
        elif exp_ep_u == 0 and all_res:
            exp_readiness = "ready_now"
        elif exp_secs <= _BEACON_COUNTDOWN_SECONDS_24H:
            exp_readiness = "imminent_lt_24h"
        elif exp_secs <= _BEACON_COUNTDOWN_SECONDS_7D:
            exp_readiness = "near_lt_7d"
        elif exp_sl > 0:
            exp_readiness = "delayed_slashed"
        else:
            exp_readiness = "delayed_gt_7d"

        if row.get("unlock_readiness") != exp_readiness:
            raise ValueError(f"{rlabel}.unlock_readiness expected {exp_readiness!r}")

        rank = (
            0
            if exp_readiness == "ready_now"
            else 1
            if exp_readiness == "imminent_lt_24h"
            else 2
            if exp_readiness == "near_lt_7d"
            else 3
            if exp_readiness == "delayed_gt_7d"
            else 4
            if exp_readiness == "delayed_slashed"
            else 5
        )
        sort_key = (
            rank,
            _BEACON_COUNTDOWN_NONE_SECS if exp_secs is None else exp_secs,
            -proto_wei,
            addr,
        )
        if prev_sort is not None and not (prev_sort < sort_key):
            raise ValueError(f"{rlabel} megapools not sorted by soonest unlock")
        prev_sort = sort_key
        seen_addrs.add(addr)

        vals_req += cap_cnt
        vals_res += res_cnt
        slashed_tot += exp_sl
        ready_tot += exp_rd
        far_tot += exp_ff
        if ex_cnt > 0:
            locked_proto += proto_wei
        if exp_readiness == "ready_now":
            ready_now_c += 1
            ready_proto += proto_wei
        elif exp_readiness == "imminent_lt_24h":
            imm_c += 1
            imm_proto += proto_wei
        elif exp_readiness == "near_lt_7d":
            near_c += 1
        elif exp_readiness == "delayed_slashed":
            del_sl_c += 1
        elif exp_readiness == "delayed_gt_7d":
            del_gt7d_c += 1
        elif exp_readiness == "unknown_far_future":
            unk_far_c += 1

        mps_out.append(
            {
                "address": addr,
                "node_address": node_addr,
                "watch_status": watch_status,
                "protocol_share_eth_wei": proto_s,
                "distributable_balance_wei": dist_s,
                "exiting_validator_count": ex_cnt,
                "exiting_pubkeys_captured": cap_cnt,
                "exiting_validators_resolved": res_cnt,
                "all_exiting_pubkeys_resolved": all_res,
                "status_counts": exp_sc,
                "slashed_count": exp_sl,
                "ready_for_final_balance_count": exp_rd,
                "far_future_exit_count": exp_ff,
                "total_validator_balance_gwei": str(exp_bal),
                "max_withdrawable_epoch": exp_max_w,
                "earliest_unlock_slot": exp_slot,
                "epochs_until_unlock": exp_ep_u,
                "seconds_until_unlock": exp_secs,
                "earliest_unlock_timestamp_s": exp_ts,
                "unlock_readiness": exp_readiness,
            }
        )

    val_batch = prov["validator_batch_size"]
    exp_reqs = 2 + ((vals_req + val_batch - 1) // val_batch if vals_req > 0 else 0)
    if prov["requests_used"] != exp_reqs:
        raise ValueError(f"{label}.provenance.requests_used conflicts with validator batching")

    expected_summary = {
        "megapools_tracked": len(mps_out),
        "validators_requested": vals_req,
        "validators_resolved": vals_res,
        "slashed_validators_total": slashed_tot,
        "ready_for_final_balance_total": ready_tot,
        "far_future_validators_total": far_tot,
        "megapools_ready_now": ready_now_c,
        "megapools_imminent_lt_24h": imm_c,
        "megapools_near_lt_7d": near_c,
        "megapools_delayed_slashed": del_sl_c,
        "megapools_delayed_gt_7d": del_gt7d_c,
        "megapools_unknown_far_future": unk_far_c,
        "total_locked_protocol_share_eth_wei": str(locked_proto),
        "ready_now_protocol_share_eth_wei": str(ready_proto),
        "imminent_24h_protocol_share_eth_wei": str(imm_proto),
    }
    if raw_summary != expected_summary:
        raise ValueError(f"{label}.summary conflicts with megapools")

    mp0 = mps_out[0] if mps_out else None
    next_unlock: dict[str, Any] | None = (
        None
        if mp0 is None
        else {
            "address": mp0["address"],
            "unlock_readiness": mp0["unlock_readiness"],
            "epochs_until_unlock": mp0["epochs_until_unlock"],
            "seconds_until_unlock": mp0["seconds_until_unlock"],
            "max_withdrawable_epoch": mp0["max_withdrawable_epoch"],
            "slashed_count": mp0["slashed_count"],
            "protocol_share_eth_wei": mp0["protocol_share_eth_wei"],
        }
    )

    return {
        "available": True,
        "schema": _BEACON_COUNTDOWN_SCHEMA,
        "report_sha256": doc["report_sha256"],
        "provenance": prov,
        "summary": expected_summary,
        "next_unlock": next_unlock,
        "megapools": mps_out,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _ingest_reth_dual_deep_whale(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(path, hash_key="report_sha256", label="reth dual deep whale")
    _require_nested_non_authority(doc, "reth dual deep whale", require_direct_gate_false=True)
    _require_locked_non_authority(doc, "reth dual deep whale")
    label = "reth_dual_deep_whale"
    if doc.get("schema") != _DUAL_DEEP_WHALE_SCHEMA:
        raise ValueError(f"{label}.schema must be {_DUAL_DEEP_WHALE_SCHEMA!r}")
    if not verify_dual_deep_whale_report(doc):
        raise ValueError(f"{label} failed fail-closed dual-deep whale split verification")

    prov = doc["provenance"]
    params = doc["parameters"]
    cap = doc["capacity_diagnostics"]
    summary = doc["summary"]

    return {
        "available": True,
        "schema": _DUAL_DEEP_WHALE_SCHEMA,
        "report_sha256": doc["report_sha256"],
        "shadow_only": True,
        "rpc_cost_usd_micros": 0,
        "provenance": {
            "chain_id": prov["chain_id"],
            "cl_probe_block_number": prov["cl_probe_block_number"],
            "cl_probe_block_hash": prov["cl_probe_block_hash"],
            "cl_probe_report_sha256": prov["cl_probe_report_sha256"],
            "effective_exchange_rate_wad": prov["effective_exchange_rate_wad"],
            "ekubo_direct_pool_id": prov["ekubo_direct_pool_id"],
            "wsteth_curve_source": prov["wsteth_curve_source"],
            "wsteth_source_schema": prov["wsteth_source_schema"],
            "wsteth_source_sha256": prov["wsteth_source_sha256"],
            "osaka_whale_drill_report_sha256": prov["osaka_whale_drill_report_sha256"],
        },
        "parameters": {
            "surge_deposits_eth_wei": list(params["surge_deposits_eth_wei"]),
            "base_fees_wei": list(params["base_fees_wei"]),
            "ekubo_0d_gas": params["ekubo_0d_gas"],
            "wsteth_two_hop_0d_gas": params["wsteth_two_hop_0d_gas"],
            "sequential_2tx_gas": params["sequential_2tx_gas"],
            "atomic_1tx_counterfactual_gas": params["atomic_1tx_counterfactual_gas"],
            "bribe_share_bps": params["bribe_share_bps"],
            "split_grid_steps": params["split_grid_steps"],
        },
        "capacity_diagnostics": {
            "max_surge_deposit_eth_wei": cap["max_surge_deposit_eth_wei"],
            "max_surge_burnable_reth_wei": cap["max_surge_burnable_reth_wei"],
            "ekubo_direct_max_fillable_reth_wei": cap["ekubo_direct_max_fillable_reth_wei"],
            "wsteth_two_hop_max_fillable_reth_wei": cap["wsteth_two_hop_max_fillable_reth_wei"],
            "combined_disjoint_max_fillable_reth_wei": cap[
                "combined_disjoint_max_fillable_reth_wei"
            ],
        },
        "summary": {
            "wsteth_curve_source": summary["wsteth_curve_source"],
            "surge_count": summary["surge_count"],
            "base_fee_count": summary["base_fee_count"],
            "total_cells": summary["total_cells"],
            "winner_deployable_today_counts": dict(summary["winner_deployable_today_counts"]),
            "winner_with_counterfactual_1tx_counts": dict(
                summary["winner_with_counterfactual_1tx_counts"]
            ),
            "first_crossover_surge_eth_wei_by_base_fee": dict(
                summary["first_crossover_surge_eth_wei_by_base_fee"]
            ),
            "first_counterfactual_1tx_crossover_surge_eth_wei_by_base_fee": dict(
                summary["first_counterfactual_1tx_crossover_surge_eth_wei_by_base_fee"]
            ),
            "dual_2tx_wins_count": summary["dual_2tx_wins_count"],
            "dual_1tx_wins_count": summary["dual_1tx_wins_count"],
            "counterfactual_1tx_winner_flip_count": summary["counterfactual_1tx_winner_flip_count"],
            "max_dual_2tx_gain_vs_single_wei": summary["max_dual_2tx_gain_vs_single_wei"],
            "max_dual_1tx_gain_vs_single_wei": summary["max_dual_1tx_gain_vs_single_wei"],
            "max_atomic_1tx_gas_savings_wei": summary["max_atomic_1tx_gas_savings_wei"],
            "max_feasible_1tx_gas_savings_wei": summary["max_feasible_1tx_gas_savings_wei"],
            "recommend_1tx_savings_threshold_wei": summary["recommend_1tx_savings_threshold_wei"],
            "recommend_new_1tx_contract_entrypoint": summary[
                "recommend_new_1tx_contract_entrypoint"
            ],
            "recommendation_rationale": summary["recommendation_rationale"],
        },
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _validate_dual_2tx_drill_single_rec(
    rec: Any,
    *,
    expected_name: str,
    expected_path: str,
    expected_cd_bytes: int,
    expected_ekubo_pid: str,
    expected_univ4_pid: str | None,
    max_burn: int,
    label: str,
) -> tuple[bool, bool, bool, int, int]:
    if (
        not isinstance(rec, dict)
        or rec.get("strategy") != expected_name
        or rec.get("tx_count") != 1
        or rec.get("path") != expected_path
    ):
        raise ValueError(f"{label} invalid single-tx strategy header")
    executed = _reth_req_bool(rec, "executed_on_fork", label)
    passed = _reth_req_bool(rec, "passed", label)
    zero_res = _reth_req_bool(rec, "zero_wei_residuals", label)
    gas_u = _reth_req_nonneg_int(rec, "gas_used", label)
    cd_b = _reth_req_nonneg_int(rec, "calldata_bytes", label)
    _reth_req_nonneg_int(rec, "access_list_entries", label)
    reth_b = int(_reth_req_uint_str(rec, "total_reth_burned_wei", label), 10)
    eth_owed = int(_reth_req_uint_str(rec, "total_eth_owed_wei", label), 10)
    eth_red = int(_reth_req_uint_str(rec, "total_eth_redeemed_wei", label), 10)
    tx_fee = int(_reth_req_uint_str(rec, "tx_gas_fee_wei", label), 10)
    _reth_req_uint_str(rec, "total_bribe_paid_wei", label)
    gross_p = int(_reth_req_signed_int_str(rec, "total_gross_profit_wei", label), 10)
    net_p = int(_reth_req_signed_int_str(rec, "net_profit_at_execution_wei", label), 10)

    if not executed:
        if passed or gas_u != 0 or cd_b != 0 or reth_b != 0 or gross_p != 0:
            raise ValueError(f"{label} unexecuted strategy carries non-zero fields")
        return False, False, False, 0, 0

    tx_h = rec.get("tx_hash")
    if (
        type(tx_h) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(tx_h) is None
        or tx_h == _DEPOSIT_PROBE_ZERO_HASH32
    ):
        raise ValueError(f"{label}.tx_hash invalid")
    st = rec.get("status")
    if type(st) is not int or st not in (0, 1):
        raise ValueError(f"{label}.status invalid")
    if gas_u < _WHALE_OSAKA_DRILL_MIN_TX_GAS or cd_b != expected_cd_bytes or reth_b > max_burn:
        raise ValueError(f"{label} gas/calldata/burn bounds failed")
    if passed:
        res_map = rec.get("residuals_wei")
        if (
            st != 1
            or not zero_res
            or rec.get("single_burn_verified") is not True
            or rec.get("tokens_burned_event_count") != 1
            or rec.get("zero_inventory_start") is not True
            or rec.get("executor_reth_after_wei") != "0"
            or rec.get("executor_weth_after_wei") != "0"
            or rec.get("executor_wsteth_after_wei") != "0"
            or not isinstance(res_map, dict)
            or not res_map
            or any(v != "0" for v in res_map.values())
            or rec.get("ekubo_pool_id") != expected_ekubo_pid
            or gross_p <= 0
            or gross_p != eth_red - eth_owed
            or net_p != gross_p - tx_fee
        ):
            raise ValueError(f"{label} passed single-tx invariants failed")
        if expected_univ4_pid is not None:
            thc = rec.get("two_hop_conservation")
            if (
                rec.get("univ4_pool_id") != expected_univ4_pid
                or not isinstance(thc, dict)
                or thc.get("wsteth_conservation_verified") is not True
            ):
                raise ValueError(f"{label} wstETH two-hop conservation invariants failed")
    return executed, passed, zero_res, gas_u, gross_p


def _validate_dual_2tx_drill_dual_rec(
    rec: Any,
    *,
    p_ek_direct: str,
    p_ws_leg1: str,
    p_ws_leg2: str,
    max_burn: int,
    cf_1tx_gas: int,
    label: str,
) -> dict[str, Any]:
    if (
        not isinstance(rec, dict)
        or rec.get("strategy") != "dual_deep_sequential_2tx"
        or rec.get("tx_count") != 2
        or rec.get("paths")
        != ["executeAtomicBurnEkuboPacked", "executeAtomicBurnWstethTwoHopPacked"]
    ):
        raise ValueError(f"{label} invalid dual 2-tx header")
    executed = _reth_req_bool(rec, "executed_on_fork", label)
    dual_exec = _reth_req_bool(rec, "dual_split_executed", label)
    if executed is not dual_exec:
        raise ValueError(f"{label}.dual_split_executed disagrees with executed_on_fork")
    passed = _reth_req_bool(rec, "passed", label)
    zero_res = _reth_req_bool(rec, "zero_wei_residuals", label)
    same_blk = _reth_req_bool(rec, "same_block_verified", label)
    consec_nonce = _reth_req_bool(rec, "consecutive_nonces_verified", label)
    disjoint = _reth_req_bool(rec, "pool_disjointness_verified", label)
    two_burns = _reth_req_bool(rec, "two_tokens_burned_verified", label)

    g1 = _reth_req_nonneg_int(rec, "tx1_gas_used", label)
    g2 = _reth_req_nonneg_int(rec, "tx2_gas_used", label)
    comb_g = _reth_req_nonneg_int(rec, "combined_gas_used", label)
    if comb_g != g1 + g2:
        raise ValueError(f"{label}.combined_gas_used mismatch")
    cd1 = _reth_req_nonneg_int(rec, "tx1_calldata_bytes", label)
    cd2 = _reth_req_nonneg_int(rec, "tx2_calldata_bytes", label)
    comb_cd = _reth_req_nonneg_int(rec, "combined_calldata_bytes", label)
    if comb_cd != cd1 + cd2:
        raise ValueError(f"{label}.combined_calldata_bytes mismatch")
    ek_bps = _reth_req_bps_int(rec, "ekubo_share_bps", label)
    ws_bps = _reth_req_bps_int(rec, "wsteth_share_bps", label)
    burns_cnt = _reth_req_nonneg_int(rec, "tokens_burned_event_count", label)

    cf_bound = rec.get("counterfactual_1tx_gas_bound")
    exp_saved = comb_g - cf_1tx_gas if executed else 0
    if (
        not isinstance(cf_bound, dict)
        or cf_bound.get("counterfactual_only") is not True
        or cf_bound.get("counterfactual_1tx_gas_estimate") != cf_1tx_gas
        or cf_bound.get("combined_2tx_gas_used") != comb_g
        or type(cf_bound.get("gas_savings_vs_2tx")) is not int
        or cf_bound["gas_savings_vs_2tx"] != exp_saved
    ):
        raise ValueError(f"{label}.counterfactual_1tx_gas_bound mismatch")

    q1 = int(_reth_req_uint_str(rec, "tx1_reth_burned_wei", label), 10)
    q2 = int(_reth_req_uint_str(rec, "tx2_reth_burned_wei", label), 10)
    q_tot = int(_reth_req_uint_str(rec, "total_reth_burned_wei", label), 10)
    tot_owed = int(_reth_req_uint_str(rec, "total_eth_owed_wei", label), 10)
    tot_red = int(_reth_req_uint_str(rec, "total_eth_redeemed_wei", label), 10)
    _reth_req_uint_str(rec, "total_bribe_paid_wei", label)
    tot_fee = int(_reth_req_uint_str(rec, "total_tx_gas_fee_wei", label), 10)
    tot_gross = int(_reth_req_signed_int_str(rec, "total_gross_profit_wei", label), 10)
    net_p = int(_reth_req_signed_int_str(rec, "net_profit_at_execution_wei", label), 10)

    if not executed:
        skip_r = rec.get("skip_reason")
        if (
            passed
            or type(skip_r) is not str
            or not skip_r
            or comb_g != 0
            or comb_cd != 0
            or q_tot != 0
            or tot_gross != 0
            or rec.get("tx1") is not None
            or rec.get("tx2") is not None
        ):
            raise ValueError(f"{label} skipped dual 2-tx record invalid")
        return {
            "executed": False,
            "passed": False,
            "zero_res": False,
            "disjoint": False,
            "same_blk": False,
            "two_burns": False,
            "g1": 0,
            "g2": 0,
            "comb_g": 0,
            "gross": 0,
        }

    if rec.get("skip_reason") is not None:
        raise ValueError(f"{label} executed dual 2-tx must have null skip_reason")
    if (
        g1 < _WHALE_OSAKA_DRILL_MIN_TX_GAS
        or g2 < _WHALE_OSAKA_DRILL_MIN_TX_GAS
        or cd1 != _DUAL_DEEP_2TX_EKUBO_PACKED_BYTES
        or cd2 != _DUAL_DEEP_2TX_WSTETH_PACKED_BYTES
        or q_tot != q1 + q2
        or q_tot > max_burn
    ):
        raise ValueError(f"{label} dual 2-tx gas/calldata/burn bounds failed")

    tx1 = rec.get("tx1")
    tx2 = rec.get("tx2")
    if not isinstance(tx1, dict) or not isinstance(tx2, dict):
        raise ValueError(f"{label} tx1/tx2 must be objects")
    h1 = tx1.get("tx_hash")
    h2 = tx2.get("tx_hash")
    if (
        type(h1) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(h1) is None
        or h1 in (_DEPOSIT_PROBE_ZERO_HASH32, h2)
        or type(h2) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(h2) is None
        or h2 == _DEPOSIT_PROBE_ZERO_HASH32
        or tx1.get("gas_used") != g1
        or tx2.get("gas_used") != g2
        or tx1.get("calldata_bytes") != _DUAL_DEEP_2TX_EKUBO_PACKED_BYTES
        or tx2.get("calldata_bytes") != _DUAL_DEEP_2TX_WSTETH_PACKED_BYTES
    ):
        raise ValueError(f"{label} tx1/tx2 metadata mismatch")

    if passed:
        if q1 <= 0 or q2 <= 0:
            raise ValueError(f"{label} passed dual 2-tx requires strictly positive legs")
        exp_ek_bps = (q1 * 10_000) // q_tot
        if ek_bps != exp_ek_bps or ws_bps != 10_000 - exp_ek_bps:
            raise ValueError(f"{label} share bps mismatch")
        res_map = rec.get("residuals_wei")
        thc = tx2.get("two_hop_conservation")
        if (
            tx1.get("status") != 1
            or tx2.get("status") != 1
            or type(tx1.get("block_number")) is not int
            or type(tx2.get("block_number")) is not int
            or tx1["block_number"] != tx2["block_number"]
            or type(tx1.get("transaction_index")) is not int
            or type(tx2.get("transaction_index")) is not int
            or tx1["transaction_index"] >= tx2["transaction_index"]
            or type(tx1.get("nonce")) is not int
            or type(tx2.get("nonce")) is not int
            or tx2["nonce"] != tx1["nonce"] + 1
            or not same_blk
            or not consec_nonce
            or not disjoint
            or not two_burns
            or not zero_res
            or burns_cnt != 2
            or rec.get("tx1_ekubo_pool_id") != p_ek_direct
            or rec.get("tx2_ekubo_pool_id") != p_ws_leg1
            or rec.get("tx2_univ4_pool_id") != p_ws_leg2
            or rec.get("zero_inventory_start") is not True
            or rec.get("executor_reth_after_wei") != "0"
            or rec.get("executor_weth_after_wei") != "0"
            or rec.get("executor_wsteth_after_wei") != "0"
            or not isinstance(res_map, dict)
            or not res_map
            or any(v != "0" for v in res_map.values())
            or not isinstance(thc, dict)
            or thc.get("wsteth_conservation_verified") is not True
            or tot_gross <= 0
            or tot_gross != tot_red - tot_owed
            or net_p != tot_gross - tot_fee
        ):
            raise ValueError(f"{label} passed dual 2-tx invariants failed")

    return {
        "executed": True,
        "passed": passed,
        "zero_res": zero_res,
        "disjoint": disjoint,
        "same_blk": same_blk,
        "two_burns": two_burns,
        "g1": g1,
        "g2": g2,
        "comb_g": comb_g,
        "gross": tot_gross,
    }


def _ingest_reth_dual_deep_2tx_drill(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(
        path, hash_key="report_sha256", label="reth dual deep 2tx drill"
    )
    _require_nested_non_authority(doc, "reth dual deep 2tx drill", require_direct_gate_false=True)
    _require_locked_non_authority(doc, "reth dual deep 2tx drill")
    label = "reth_dual_deep_2tx_drill"
    if doc.get("schema") != _DUAL_DEEP_2TX_DRILL_SCHEMA:
        raise ValueError(f"{label}.schema must be {_DUAL_DEEP_2TX_DRILL_SCHEMA!r}")
    if doc.get("shadow_only") is not True:
        raise ValueError(f"{label}.shadow_only must be true")
    if doc.get("real_state_only") is not False:
        raise ValueError(f"{label}.real_state_only must be false")
    if doc.get("raw_signed_tx_redacted") is not True:
        raise ValueError(f"{label}.raw_signed_tx_redacted must be true")

    prov = doc.get("fork_provenance")
    plabel = f"{label}.fork_provenance"
    if not isinstance(prov, dict):
        raise ValueError(f"{plabel} must be an object")
    if _reth_req_nonneg_int(prov, "chain_id", plabel) != 1:
        raise ValueError(f"{plabel}.chain_id must be 1")
    hardfork = prov.get("hardfork")
    if type(hardfork) is not str or hardfork not in _WHALE_OSAKA_DRILL_HARDFORKS:
        raise ValueError(f"{plabel}.hardfork invalid")
    anvil_backend = prov.get("anvil_backend")
    if type(anvil_backend) is not str or anvil_backend not in _WHALE_OSAKA_DRILL_BACKENDS:
        raise ValueError(f"{plabel}.anvil_backend invalid")
    fork_block = _reth_req_nonneg_int(prov, "fork_block_number", plabel)
    state_block = _reth_req_nonneg_int(prov, "state_block_number", plabel)
    if fork_block < 1 or state_block < 1:
        raise ValueError(f"{plabel} block numbers must be >= 1")
    for h_k in (
        "fork_block_hash",
        "state_block_hash",
        "ekubo_direct_pool_id",
        "wsteth_leg1_pool_id",
        "wsteth_leg2_pool_id",
    ):
        hv = prov.get(h_k)
        if (
            type(hv) is not str
            or _DEPOSIT_PROBE_HASH32_RE.fullmatch(hv) is None
            or hv == _DEPOSIT_PROBE_ZERO_HASH32
        ):
            raise ValueError(f"{plabel}.{h_k} must be non-zero lowercase 32-byte hex")
    p_ek_direct = str(prov["ekubo_direct_pool_id"])
    p_ws_leg1 = str(prov["wsteth_leg1_pool_id"])
    p_ws_leg2 = str(prov["wsteth_leg2_pool_id"])
    if (
        prov.get("pool_disjointness_verified") is not True
        or len({p_ek_direct, p_ws_leg1, p_ws_leg2}) != 3
    ):
        raise ValueError(f"{plabel} pool disjointness proof invalid")
    for sha_k in (
        "reth_code_sha256",
        "ekubo_code_sha256",
        "univ4_code_sha256",
        "weth_code_sha256",
        "wsteth_code_sha256",
    ):
        _reth_req_sha256(prov, sha_k, plabel)
    for addr_k in (
        "reth_address",
        "ekubo_core_address",
        "univ4_pool_manager_address",
        "weth_address",
        "wsteth_address",
        "atomic_executor_address",
    ):
        aval = prov.get(addr_k)
        if type(aval) is not str or _DEPOSIT_PROBE_ADDR_RE.fullmatch(aval) is None:
            raise ValueError(f"{plabel}.{addr_k} must be a lowercase 20-byte hex address")

    bal_before = int(_reth_req_uint_str(prov, "reth_eth_balance_before_injection_wei", plabel), 10)
    rate_s = _reth_req_pos_uint_str(prov, "exchange_rate_wad", plabel)
    rate_i = int(rate_s, 10)
    exec_bf_s = _reth_req_pos_uint_str(prov, "execution_base_fee_wei", plabel)
    _reth_req_pos_uint_str(prov, "min_dual_leg_reth_wei", plabel)
    _reth_req_uint_str(prov, "bribe_wei", plabel)
    bribe_share_bps = _reth_req_bps_int(prov, "bribe_share_bps", plabel)
    cf_1tx_gas = _reth_req_nonneg_int(prov, "counterfactual_1tx_gas_estimate", plabel)
    if cf_1tx_gas < _WHALE_OSAKA_DRILL_MIN_TX_GAS or prov.get("counterfactual_only") is not True:
        raise ValueError(f"{plabel} counterfactual 1-tx gas settings invalid")

    raw_surges = prov.get("surge_deposits_eth_wei")
    raw_bfs = prov.get("base_fees_wei")
    if (
        not isinstance(raw_surges, list)
        or not raw_surges
        or len(raw_surges) > _DUAL_DEEP_2TX_MAX_SURGES
        or not all(
            type(x) is str and _CANONICAL_POS_UINT_STR_RE.fullmatch(x) is not None
            for x in raw_surges
        )
    ):
        raise ValueError(f"{plabel}.surge_deposits_eth_wei invalid")
    if (
        not isinstance(raw_bfs, list)
        or not raw_bfs
        or not all(
            type(x) is str and _CANONICAL_POS_UINT_STR_RE.fullmatch(x) is not None for x in raw_bfs
        )
    ):
        raise ValueError(f"{plabel}.base_fees_wei invalid")
    surges_ints = [int(x, 10) for x in raw_surges]
    bfs_ints = [int(x, 10) for x in raw_bfs]
    if surges_ints != sorted(set(surges_ints)) or bfs_ints != sorted(set(bfs_ints)):
        raise ValueError(f"{plabel} surges/base_fees must be strictly ascending")

    per_surges = doc.get("per_surge_results")
    if not isinstance(per_surges, list) or len(per_surges) != len(surges_ints):
        raise ValueError(f"{label}.per_surge_results length mismatch")

    winner_counts: dict[str, int] = dict.fromkeys(_DUAL_DEEP_2TX_WINNERS, 0)
    first_crossover: dict[str, str | None] = dict.fromkeys(raw_bfs)
    surges_passed = 0
    dual_exec_cnt = 0
    dual_pass_cnt = 0
    all_zero_res = True
    all_disjoint = True
    all_same_blk = True
    all_two_burns = True
    dual_wins = 0
    max_dual_gain = 0
    max_cf_savings = 0
    measured_gas_by_surge: list[dict[str, Any]] = []

    for idx, (surge, exp_dep) in enumerate(zip(per_surges, surges_ints, strict=True), 1):
        slabel = f"{label}.per_surge_results[{idx - 1}]"
        if not isinstance(surge, dict) or surge.get("surge_id") != f"surge_{idx:02d}":
            raise ValueError(f"{slabel} invalid surge_id")
        dep_s = _reth_req_pos_uint_str(surge, "synthetic_surge_deposit_eth_wei", slabel)
        after_s = _reth_req_pos_uint_str(surge, "reth_eth_balance_after_injection_wei", slabel)
        max_b_s = _reth_req_pos_uint_str(surge, "max_burnable_reth_wei", slabel)
        if int(dep_s, 10) != exp_dep or int(after_s, 10) != bal_before + exp_dep:
            raise ValueError(f"{slabel} surge deposit/balance mismatch")
        max_burn = int(max_b_s, 10)
        if max_burn > (int(after_s, 10) * _DEPOSIT_PROBE_WAD) // rate_i:
            raise ValueError(f"{slabel}.max_burnable_reth_wei exceeds collateral / exchange_rate")

        strats = surge.get("strategies")
        if not isinstance(strats, dict) or set(strats) != _DUAL_DEEP_2TX_STRATEGY_SET:
            raise ValueError(f"{slabel}.strategies keys mismatch")

        ek_exec, ek_pass, ek_zres, ek_gas, ek_gross = _validate_dual_2tx_drill_single_rec(
            strats["ekubo_direct_only_1tx"],
            expected_name="ekubo_direct_only_1tx",
            expected_path="executeAtomicBurnEkuboPacked",
            expected_cd_bytes=_DUAL_DEEP_2TX_EKUBO_PACKED_BYTES,
            expected_ekubo_pid=p_ek_direct,
            expected_univ4_pid=None,
            max_burn=max_burn,
            label=f"{slabel}.strategies.ekubo_direct_only_1tx",
        )
        ws_exec, ws_pass, ws_zres, ws_gas, ws_gross = _validate_dual_2tx_drill_single_rec(
            strats["wsteth_two_hop_only_1tx"],
            expected_name="wsteth_two_hop_only_1tx",
            expected_path="executeAtomicBurnWstethTwoHopPacked",
            expected_cd_bytes=_DUAL_DEEP_2TX_WSTETH_PACKED_BYTES,
            expected_ekubo_pid=p_ws_leg1,
            expected_univ4_pid=p_ws_leg2,
            max_burn=max_burn,
            label=f"{slabel}.strategies.wsteth_two_hop_only_1tx",
        )
        du = _validate_dual_2tx_drill_dual_rec(
            strats["dual_deep_sequential_2tx"],
            p_ek_direct=p_ek_direct,
            p_ws_leg1=p_ws_leg1,
            p_ws_leg2=p_ws_leg2,
            max_burn=max_burn,
            cf_1tx_gas=cf_1tx_gas,
            label=f"{slabel}.strategies.dual_deep_sequential_2tx",
        )

        exec_flags = (
            (ek_exec, ek_pass),
            (ws_exec, ws_pass),
            (du["executed"], du["passed"]),
        )
        exp_surge_passed = bool(
            any(ex for ex, _ in exec_flags) and all(pa for ex, pa in exec_flags if ex)
        )
        if _reth_req_bool(surge, "surge_passed", slabel) is not exp_surge_passed:
            raise ValueError(f"{slabel}.surge_passed conflicts with executed strategies")

        if exp_surge_passed:
            surges_passed += 1
        if ek_exec:
            all_zero_res = all_zero_res and ek_zres
        if ws_exec:
            all_zero_res = all_zero_res and ws_zres
        if du["executed"]:
            dual_exec_cnt += 1
            if du["passed"]:
                dual_pass_cnt += 1
            all_zero_res = all_zero_res and du["zero_res"]
            all_disjoint = all_disjoint and du["disjoint"]
            all_same_blk = all_same_blk and du["same_blk"]
            all_two_burns = all_two_burns and du["two_burns"]

        measured_gas_by_surge.append(
            {
                "surge_id": f"surge_{idx:02d}",
                "synthetic_surge_deposit_eth_wei": dep_s,
                "ekubo_1tx_gas_used": ek_gas,
                "wsteth_1tx_gas_used": ws_gas,
                "dual_2tx_tx1_gas_used": du["g1"],
                "dual_2tx_tx2_gas_used": du["g2"],
                "dual_2tx_combined_gas_used": du["comb_g"],
                "dual_split_executed": du["executed"],
            }
        )

        table = surge.get("multi_base_fee_comparison")
        if not isinstance(table, list) or len(table) != len(bfs_ints):
            raise ValueError(f"{slabel}.multi_base_fee_comparison length mismatch")

        usable_map = {
            "ekubo_direct_only_1tx": (ek_exec and ek_pass, ek_gas, ek_gross),
            "wsteth_two_hop_only_1tx": (ws_exec and ws_pass, ws_gas, ws_gross),
            "dual_deep_sequential_2tx": (
                du["executed"] and du["passed"],
                du["comb_g"],
                du["gross"],
            ),
        }
        for row, exp_bf in zip(table, bfs_ints, strict=True):
            rlabel = f"{slabel}.multi_base_fee_comparison"
            if not isinstance(row, dict):
                raise ValueError(f"{rlabel} row must be an object")
            bf_s = _reth_req_pos_uint_str(row, "base_fee_wei", rlabel)
            if int(bf_s, 10) != exp_bf:
                raise ValueError(f"{rlabel}.base_fee_wei mismatch")
            nets: dict[str, int] = {}
            profs: dict[str, bool] = {}
            row_strats = row.get("strategies")
            if not isinstance(row_strats, dict) or set(row_strats) != _DUAL_DEEP_2TX_STRATEGY_SET:
                raise ValueError(f"{rlabel}.strategies keys mismatch")
            for sn in _DUAL_DEEP_2TX_STRATEGY_NAMES:
                usable, g_u, gross_v = usable_map[sn]
                g_cost = g_u * exp_bf if usable else 0
                net_v = gross_v - g_cost if usable else 0
                prof_v = bool(usable and net_v > 0)
                bribe_v = (net_v * bribe_share_bps) // 10_000 if prof_v else 0
                sc = row_strats[sn]
                if (
                    not isinstance(sc, dict)
                    or sc.get("gas_used") != (g_u if usable else 0)
                    or sc.get("gas_cost_wei") != str(g_cost)
                    or sc.get("gross_profit_wei") != str(gross_v if usable else 0)
                    or sc.get("net_profit_wei") != str(net_v)
                    or sc.get("profitable") is not prof_v
                    or sc.get("policy_max_bribe_wei") != str(bribe_v)
                ):
                    raise ValueError(f"{rlabel}.strategies.{sn} accounting mismatch")
                nets[sn] = net_v
                profs[sn] = prof_v

            prof_s = [n for n in _DUAL_DEEP_2TX_SINGLE_STRATEGIES if profs[n]]
            exp_bs = (
                max(prof_s, key=lambda n: (nets[n], _DUAL_DEEP_2TX_TIE_RANK[n]))
                if prof_s
                else "none_profitable"
            )
            exp_bs_net = nets[exp_bs] if exp_bs != "none_profitable" else 0
            prof_a = [n for n in _DUAL_DEEP_2TX_STRATEGY_NAMES if profs[n]]
            exp_w = (
                max(prof_a, key=lambda n: (nets[n], _DUAL_DEEP_2TX_TIE_RANK[n]))
                if prof_a
                else "none_profitable"
            )
            exp_w_net = nets[exp_w] if exp_w != "none_profitable" else 0
            exp_gain = (
                nets["dual_deep_sequential_2tx"] if profs["dual_deep_sequential_2tx"] else 0
            ) - exp_bs_net
            exp_gsaved = du["comb_g"] - cf_1tx_gas if du["executed"] else 0
            exp_gsav_wei = exp_gsaved * exp_bf

            cf_obj = row.get("counterfactual_1tx_gas_savings")
            if (
                row.get("winner_strategy") != exp_w
                or row.get("best_single_strategy") != exp_bs
                or row.get("best_single_net_profit_wei") != str(exp_bs_net)
                or row.get("winner_net_profit_wei") != str(exp_w_net)
                or row.get("dual_2tx_gain_vs_best_single_wei") != str(exp_gain)
                or not isinstance(cf_obj, dict)
                or cf_obj.get("counterfactual_only") is not True
                or cf_obj.get("gas_saved_bound") != exp_gsaved
                or cf_obj.get("gas_savings_wei") != str(exp_gsav_wei)
            ):
                raise ValueError(f"{rlabel} winner/gain/counterfactual mismatch")

            winner_counts[exp_w] += 1
            if exp_gain > max_dual_gain:
                max_dual_gain = exp_gain
            if exp_gsav_wei > max_cf_savings:
                max_cf_savings = exp_gsav_wei
            if exp_w == "dual_deep_sequential_2tx":
                dual_wins += 1
                if first_crossover[bf_s] is None:
                    first_crossover[bf_s] = dep_s

    all_surges_passed = surges_passed == len(surges_ints)
    if dual_exec_cnt == 0:
        all_same_blk = False
        all_two_burns = False
    all_inv = bool(
        all_surges_passed and all_zero_res and all_disjoint and all_same_blk and all_two_burns
    )
    expected_summary_core = {
        "all_surges_passed": all_surges_passed,
        "all_invariants_passed": all_inv,
        "surge_count": len(surges_ints),
        "base_fee_count": len(bfs_ints),
        "total_cells": len(surges_ints) * len(bfs_ints),
        "surges_passed_count": surges_passed,
        "dual_splits_executed_count": dual_exec_cnt,
        "dual_splits_passed_count": dual_pass_cnt,
        "all_zero_wei_residuals": all_zero_res,
        "all_pool_disjointness_verified": all_disjoint,
        "all_same_block_verified": all_same_blk,
        "all_two_tokens_burned_verified": all_two_burns,
        "dual_2tx_wins_count": dual_wins,
        "winner_counts_by_strategy": winner_counts,
        "first_2tx_crossover_surge_eth_wei_by_base_fee": first_crossover,
        "max_dual_2tx_gain_vs_best_single_wei": str(max_dual_gain),
        "counterfactual_1tx_gas_estimate": cf_1tx_gas,
        "counterfactual_only": True,
        "max_counterfactual_1tx_gas_savings_wei": str(max_cf_savings),
        "measured_gas_by_surge": measured_gas_by_surge,
    }
    raw_summary = doc.get("summary")
    sum_label = f"{label}.summary"
    if not isinstance(raw_summary, dict):
        raise ValueError(f"{sum_label} must be an object")
    if raw_summary.get("shadow_only") is not True:
        raise ValueError(f"{sum_label}.shadow_only must be true")
    _require_locked_non_authority(raw_summary, sum_label)
    expected_full_summary = {
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
        **expected_summary_core,
    }
    if (
        doc.get("all_surges_passed") is not all_surges_passed
        or doc.get("all_invariants_passed") is not all_inv
        or raw_summary != expected_full_summary
    ):
        raise ValueError(f"{sum_label} conflicts with per_surge_results")

    return {
        "available": True,
        "schema": _DUAL_DEEP_2TX_DRILL_SCHEMA,
        "report_sha256": doc["report_sha256"],
        "real_state_only": False,
        "shadow_only": True,
        "raw_signed_tx_redacted": True,
        "provenance": {
            "chain_id": 1,
            "hardfork": hardfork,
            "anvil_backend": anvil_backend,
            "fork_block_number": fork_block,
            "fork_block_hash": str(prov["fork_block_hash"]),
            "state_block_number": state_block,
            "state_block_hash": str(prov["state_block_hash"]),
            "execution_base_fee_wei": exec_bf_s,
            "exchange_rate_wad": rate_s,
            "ekubo_direct_pool_id": p_ek_direct,
            "wsteth_leg1_pool_id": p_ws_leg1,
            "wsteth_leg2_pool_id": p_ws_leg2,
            "pool_disjointness_verified": True,
            "surge_deposits_eth_wei": list(raw_surges),
            "base_fees_wei": list(raw_bfs),
            "bribe_share_bps": bribe_share_bps,
            "counterfactual_1tx_gas_estimate": cf_1tx_gas,
            "counterfactual_only": True,
        },
        "summary": expected_summary_core,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _ingest_reth_wsteth_pools_snapshot(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(
        path, hash_key="report_sha256", label="reth wsteth pools snapshot"
    )
    _require_nested_non_authority(doc, "reth wsteth pools snapshot", require_direct_gate_false=True)
    _require_locked_non_authority(doc, "reth wsteth pools snapshot")
    label = "reth_wsteth_pools_snapshot"
    if doc.get("schema") != _WSTETH_POOLS_SNAPSHOT_SCHEMA:
        raise ValueError(f"{label}.schema must be {_WSTETH_POOLS_SNAPSHOT_SCHEMA!r}")
    if not verify_wsteth_pools_snapshot_report(doc):
        raise ValueError(f"{label} failed fail-closed wstETH pools snapshot verification")

    prov = doc["provenance"]
    summary = doc["summary"]
    return {
        "available": True,
        "schema": _WSTETH_POOLS_SNAPSHOT_SCHEMA,
        "report_sha256": doc["report_sha256"],
        "chain_id": 1,
        "shadow_only": True,
        "block_number": doc["block_number"],
        "block_hash": doc["block_hash"],
        "max_ticks_per_pool": doc["max_ticks_per_pool"],
        "provenance": {
            "chain_id": prov["chain_id"],
            "rpc_url_redacted": prov["rpc_url_redacted"],
            "block_tag_requested": prov["block_tag_requested"],
            "block_number": prov["block_number"],
            "block_hash": prov["block_hash"],
            "parent_hash": prov["parent_hash"],
            "block_timestamp": prov["block_timestamp"],
            "base_fee_per_gas_wei": prov["base_fee_per_gas_wei"],
            "exchange_rate_wad": prov["exchange_rate_wad"],
            "words_per_pool": prov["words_per_pool"],
            "requested_max_ticks_per_pool": prov["requested_max_ticks_per_pool"],
            "ekubo_steps": prov["ekubo_steps"],
            "subcall_counts": {
                "pass1_state": prov["subcall_counts"]["pass1_state"],
                "pass2_bitmap": prov["subcall_counts"]["pass2_bitmap"],
                "pass3_ticks": prov["subcall_counts"]["pass3_ticks"],
            },
            "requests_used": prov["requests_used"],
            "max_requests": prov["max_requests"],
            "rpc_cost_usd_micros": prov["rpc_cost_usd_micros"],
            "evidence_count": prov["evidence_count"],
            "evidence_digest_sha256": prov["evidence_digest_sha256"],
        },
        "summary": {
            "ekubo_pool_usable": summary["ekubo_pool_usable"],
            "ekubo_active_tick": summary["ekubo_active_tick"],
            "ekubo_active_liquidity": summary["ekubo_active_liquidity"],
            "ekubo_ticks_probed": summary["ekubo_ticks_probed"],
            "ekubo_initialized_ticks_found": summary["ekubo_initialized_ticks_found"],
            "univ4_usable_pool_count": summary["univ4_usable_pool_count"],
            "univ4_bitmap_summary": {
                pid: {
                    "venue": bm["venue"],
                    "usable": bm["usable"],
                    "tick_spacing": bm["tick_spacing"],
                    "active_tick": bm["active_tick"],
                    "active_liquidity": bm["active_liquidity"],
                    "words_scanned": bm["words_scanned"],
                    "total_initialized_ticks_in_window": bm["total_initialized_ticks_in_window"],
                    "ticks_fetched": bm["ticks_fetched"],
                    "window_start_tick": bm["window_start_tick"],
                    "window_end_tick": bm["window_end_tick"],
                }
                for pid, bm in sorted(summary["univ4_bitmap_summary"].items())
            },
            "total_univ4_initialized_ticks_discovered": summary[
                "total_univ4_initialized_ticks_discovered"
            ],
            "total_univ4_ticks_fetched": summary["total_univ4_ticks_fetched"],
            "sample_quote_sizes_reth_wei": list(summary["sample_quote_sizes_reth_wei"]),
            "sample_quote_ladder": [
                {
                    "reth_out_wei": row["reth_out_wei"],
                    "status": row["status"],
                    "selected_v4_pool_id": row["selected_v4_pool_id"],
                    "selected_v4_venue": row["selected_v4_venue"],
                    "eth_in_wei": row["eth_in_wei"],
                    "wsteth_intermediate_wei": row["wsteth_intermediate_wei"],
                    "effective_eth_per_reth_wad": row["effective_eth_per_reth_wad"],
                    "eth_redeemed_wei": row["eth_redeemed_wei"],
                    "gross_spread_wei": row["gross_spread_wei"],
                    "gross_spread_bps": row["gross_spread_bps"],
                    "leg1_ticks_crossed": row["leg1_ticks_crossed"],
                    "leg2_ticks_crossed": row["leg2_ticks_crossed"],
                    "total_ticks_crossed": row["total_ticks_crossed"],
                }
                for row in summary["sample_quote_ladder"]
            ],
            "sample_ladder_quoted_count": summary["sample_ladder_quoted_count"],
            "max_sample_quoted_reth_wei": summary["max_sample_quoted_reth_wei"],
        },
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _ingest_reth_saturn_unlock_calendar(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(
        path, hash_key="report_sha256", label="reth saturn unlock calendar"
    )
    _require_nested_non_authority(
        doc, "reth saturn unlock calendar", require_direct_gate_false=True
    )
    _require_locked_non_authority(doc, "reth saturn unlock calendar")
    label = "reth_saturn_unlock_calendar"
    if doc.get("schema") != _SATURN_UNLOCK_CALENDAR_SCHEMA:
        raise ValueError(f"{label}.schema must be {_SATURN_UNLOCK_CALENDAR_SCHEMA!r}")
    if not verify_saturn_unlock_calendar_report(doc):
        raise ValueError(f"{label} failed fail-closed Saturn unlock calendar verification")

    prov = doc["provenance"]
    params = doc["parameters"]
    sched = doc["schedule"]
    summary = doc["summary"]
    raw_transitions = doc["transitions"]
    transitions_out: dict[str, Any] | None = (
        None
        if raw_transitions is None
        else {
            "previous_calendar_sha256": raw_transitions["previous_calendar_sha256"],
            "previous_head_slot": raw_transitions["previous_head_slot"],
            "current_head_slot": raw_transitions["current_head_slot"],
            "elapsed_slots": raw_transitions["elapsed_slots"],
            "elapsed_seconds": raw_transitions["elapsed_seconds"],
            "elapsed_execution_blocks": raw_transitions["elapsed_execution_blocks"],
            "state_changes": [dict(sc) for sc in raw_transitions["state_changes"]],
            "newly_ready_for_final_balance_validators": [
                dict(ev) for ev in raw_transitions["newly_ready_for_final_balance_validators"]
            ],
            "newly_unlocked_megapools": list(raw_transitions["newly_unlocked_megapools"]),
            "newly_slashed_validators": [
                dict(ev) for ev in raw_transitions["newly_slashed_validators"]
            ],
            "added_megapools": list(raw_transitions["added_megapools"]),
            "removed_megapools": list(raw_transitions["removed_megapools"]),
            "total_protocol_share_delta_wei": raw_transitions["total_protocol_share_delta_wei"],
            "total_locked_protocol_share_delta_wei": raw_transitions[
                "total_locked_protocol_share_delta_wei"
            ],
            "countdown_drift_detected": raw_transitions["countdown_drift_detected"],
            "countdown_drifts": [dict(dr) for dr in raw_transitions["countdown_drifts"]],
        }
    )

    return {
        "available": True,
        "schema": _SATURN_UNLOCK_CALENDAR_SCHEMA,
        "report_sha256": doc["report_sha256"],
        "chain_id": 1,
        "shadow_only": True,
        "rpc_cost_usd_micros": 0,
        "provenance": {
            "chain_id": prov["chain_id"],
            "rpc_cost_usd_micros": prov["rpc_cost_usd_micros"],
            "exit_unlocks_schema": prov["exit_unlocks_schema"],
            "exit_unlocks_sha256": prov["exit_unlocks_sha256"],
            "exit_unlocks_block_number": prov["exit_unlocks_block_number"],
            "exit_unlocks_block_hash": prov["exit_unlocks_block_hash"],
            "exit_unlocks_block_timestamp": prov["exit_unlocks_block_timestamp"],
            "exit_unlocks_base_fee_per_gas_wei": prov["exit_unlocks_base_fee_per_gas_wei"],
            "beacon_countdown_schema": prov["beacon_countdown_schema"],
            "beacon_countdown_sha256": prov["beacon_countdown_sha256"],
            "beacon_state_id": prov["beacon_state_id"],
            "beacon_genesis_time": prov["beacon_genesis_time"],
            "beacon_genesis_validators_root": prov["beacon_genesis_validators_root"],
            "beacon_source_exit_unlocks_sha256": prov["beacon_source_exit_unlocks_sha256"],
            "beacon_source_exit_unlocks_block_number": prov[
                "beacon_source_exit_unlocks_block_number"
            ],
            "beacon_head_slot": prov["beacon_head_slot"],
            "beacon_head_epoch": prov["beacon_head_epoch"],
            "beacon_head_root": prov["beacon_head_root"],
            "beacon_head_timestamp_s": prov["beacon_head_timestamp_s"],
            "beacon_head_utc": prov["beacon_head_utc"],
            "allow_independent_snapshots": prov["allow_independent_snapshots"],
            "snapshots_strictly_linked": prov["snapshots_strictly_linked"],
            "previous_calendar_schema": prov["previous_calendar_schema"],
            "previous_calendar_sha256": prov["previous_calendar_sha256"],
            "previous_head_slot": prov["previous_head_slot"],
            "previous_head_epoch": prov["previous_head_epoch"],
            "previous_head_timestamp_s": prov["previous_head_timestamp_s"],
            "previous_exit_unlocks_block_number": prov["previous_exit_unlocks_block_number"],
        },
        "parameters": {
            "megapool_1d_gas": params["megapool_1d_gas"],
            "breakeven_spread_bps": params["breakeven_spread_bps"],
            "accrual_projection_enabled": params["accrual_projection_enabled"],
            "max_projection_horizon_seconds": params["max_projection_horizon_seconds"],
            "max_projected_additional_eth_wei": params["max_projected_additional_eth_wei"],
        },
        "schedule": {
            "global_alert_level": sched["global_alert_level"],
            "recommended_next_poll_seconds": sched["recommended_next_poll_seconds"],
            "recommended_next_poll_timestamp_s": sched["recommended_next_poll_timestamp_s"],
            "recommended_next_poll_utc": sched["recommended_next_poll_utc"],
            "next_unlock_window": (
                None if sched["next_unlock_window"] is None else dict(sched["next_unlock_window"])
            ),
        },
        "summary": {
            "megapools_tracked": summary["megapools_tracked"],
            "active_megapools_count": summary["active_megapools_count"],
            "state_counts": dict(summary["state_counts"]),
            "alert_level_counts": dict(summary["alert_level_counts"]),
            "total_exiting_validators": summary["total_exiting_validators"],
            "total_resolved_validators": summary["total_resolved_validators"],
            "total_slashed_validators": summary["total_slashed_validators"],
            "total_validators_ready_for_final_balance": summary[
                "total_validators_ready_for_final_balance"
            ],
            "total_far_future_validators": summary["total_far_future_validators"],
            "total_pending_protocol_share_eth_wei": summary["total_pending_protocol_share_eth_wei"],
            "total_locked_protocol_share_eth_wei": summary["total_locked_protocol_share_eth_wei"],
            "total_callable_protocol_share_eth_wei": summary[
                "total_callable_protocol_share_eth_wei"
            ],
            "total_projected_additional_protocol_share_wei": summary[
                "total_projected_additional_protocol_share_wei"
            ],
            "total_projected_protocol_share_at_unlock_wei": summary[
                "total_projected_protocol_share_at_unlock_wei"
            ],
            "global_alert_level": summary["global_alert_level"],
            "recommended_next_poll_seconds": summary["recommended_next_poll_seconds"],
            "recommended_next_poll_utc": summary["recommended_next_poll_utc"],
        },
        "megapools": [
            {
                "address": mp["address"],
                "node_address": mp["node_address"],
                "execution_watch_status": mp["execution_watch_status"],
                "beacon_unlock_readiness": mp["beacon_unlock_readiness"],
                "lifecycle_state": mp["lifecycle_state"],
                "alert_level": mp["alert_level"],
                "recommended_poll_interval_s": mp["recommended_poll_interval_s"],
                "pending_protocol_share_eth_wei": mp["pending_protocol_share_eth_wei"],
                "current_locked_protocol_share_eth_wei": mp[
                    "current_locked_protocol_share_eth_wei"
                ],
                "current_callable_protocol_share_eth_wei": mp[
                    "current_callable_protocol_share_eth_wei"
                ],
                "distributable_balance_wei": mp["distributable_balance_wei"],
                "eth_balance_wei": mp["eth_balance_wei"],
                "protocol_share_per_1000_blocks_wei": mp["protocol_share_per_1000_blocks_wei"],
                "projected_additional_protocol_share_wei": mp[
                    "projected_additional_protocol_share_wei"
                ],
                "projected_protocol_share_at_unlock_wei": mp[
                    "projected_protocol_share_at_unlock_wei"
                ],
                "accrual_projection": dict(mp["accrual_projection"]),
                "megapool_1d_gas": mp["megapool_1d_gas"],
                "current_breakeven_base_fee_wei": mp["current_breakeven_base_fee_wei"],
                "current_breakeven_base_fee_gwei_x1000": mp[
                    "current_breakeven_base_fee_gwei_x1000"
                ],
                "exiting_validator_count": mp["exiting_validator_count"],
                "locked_validator_count": mp["locked_validator_count"],
                "validator_count": mp["validator_count"],
                "exiting_pubkeys_captured": mp["exiting_pubkeys_captured"],
                "exiting_validators_resolved": mp["exiting_validators_resolved"],
                "all_exiting_pubkeys_resolved": mp["all_exiting_pubkeys_resolved"],
                "slashed_validator_count": mp["slashed_validator_count"],
                "validators_ready_for_final_balance": mp["validators_ready_for_final_balance"],
                "far_future_validator_count": mp["far_future_validator_count"],
                "max_withdrawable_epoch": mp["max_withdrawable_epoch"],
                "earliest_unlock_slot": mp["earliest_unlock_slot"],
                "epochs_until_unlock": mp["epochs_until_unlock"],
                "seconds_until_unlock": mp["seconds_until_unlock"],
                "earliest_unlock_timestamp_s": mp["earliest_unlock_timestamp_s"],
                "earliest_unlock_utc": mp["earliest_unlock_utc"],
            }
            for mp in doc["megapools"]
        ],
        "transitions": transitions_out,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _ingest_reth_dual_deep_multiblock(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(
        path, hash_key="report_sha256", label="reth dual deep multiblock"
    )
    _require_nested_non_authority(doc, "reth dual deep multiblock", require_direct_gate_false=True)
    _require_locked_non_authority(doc, "reth dual deep multiblock")
    label = "reth_dual_deep_multiblock"
    if doc.get("schema") != _DUAL_DEEP_MULTIBLOCK_SCHEMA:
        raise ValueError(f"{label}.schema must be {_DUAL_DEEP_MULTIBLOCK_SCHEMA!r}")
    if not verify_dual_deep_multiblock_replay_report(doc):
        raise ValueError(f"{label} failed fail-closed multiblock replay verification")

    prov = doc["provenance"]
    summary = doc["summary"]
    file_shas = prov["source_drill_file_sha256s"]
    return {
        "available": True,
        "schema": _DUAL_DEEP_MULTIBLOCK_SCHEMA,
        "report_sha256": doc["report_sha256"],
        "real_state_only": False,
        "shadow_only": True,
        "raw_signed_tx_redacted": True,
        "provenance": {
            "chain_id": prov["chain_id"],
            "source_drill_schema": prov["source_drill_schema"],
            "source_drill_count": prov["source_drill_count"],
            "source_drill_sha256s": list(prov["source_drill_sha256s"]),
            "source_drill_file_sha256s": None if file_shas is None else list(file_shas),
            "source_drills_digest_sha256": prov["source_drills_digest_sha256"],
            "surge_deposits_eth_wei": list(prov["surge_deposits_eth_wei"]),
            "base_fees_wei": list(prov["base_fees_wei"]),
            "counterfactual_1tx_gas_estimate": prov["counterfactual_1tx_gas_estimate"],
            "counterfactual_only": True,
            "median_formula": prov["median_formula"],
            "win_rate_bps_formula": prov["win_rate_bps_formula"],
        },
        "per_block_summaries": [
            {
                "fork_block_number": blk["fork_block_number"],
                "fork_block_hash": blk["fork_block_hash"],
                "source_drill_sha256": blk["source_drill_sha256"],
                "source_drill_file_sha256": blk["source_drill_file_sha256"],
                "hardfork": blk["hardfork"],
                "anvil_backend": blk["anvil_backend"],
                "exchange_rate_wad": blk["exchange_rate_wad"],
                "surges_passed_count": blk["surges_passed_count"],
                "dual_splits_executed_count": blk["dual_splits_executed_count"],
                "dual_2tx_wins_count": blk["dual_2tx_wins_count"],
                "ekubo_1tx_wins_count": blk["ekubo_1tx_wins_count"],
                "wsteth_1tx_wins_count": blk["wsteth_1tx_wins_count"],
                "none_profitable_count": blk["none_profitable_count"],
                "total_cells_count": blk["total_cells_count"],
                "dual_2tx_win_rate_bps": blk["dual_2tx_win_rate_bps"],
                "max_dual_2tx_gain_vs_best_single_wei": blk["max_dual_2tx_gain_vs_best_single_wei"],
                "min_dual_2tx_gain_vs_best_single_wei": blk["min_dual_2tx_gain_vs_best_single_wei"],
                "max_counterfactual_1tx_gas_savings_wei": blk[
                    "max_counterfactual_1tx_gas_savings_wei"
                ],
                "combined_gas_min": blk["combined_gas_min"],
                "combined_gas_max": blk["combined_gas_max"],
            }
            for blk in doc["per_block_summaries"]
        ],
        "summary": {
            "blocks_evaluated_count": summary["blocks_evaluated_count"],
            "block_number_min": summary["block_number_min"],
            "block_number_max": summary["block_number_max"],
            "block_span": summary["block_span"],
            "surge_count": summary["surge_count"],
            "base_fee_count": summary["base_fee_count"],
            "total_cells_evaluated": summary["total_cells_evaluated"],
            "dual_2tx_wins_total": summary["dual_2tx_wins_total"],
            "dual_2tx_win_rate_bps": summary["dual_2tx_win_rate_bps"],
            "ekubo_1tx_wins_total": summary["ekubo_1tx_wins_total"],
            "wsteth_1tx_wins_total": summary["wsteth_1tx_wins_total"],
            "none_profitable_total": summary["none_profitable_total"],
            "all_blocks_invariants_passed": summary["all_blocks_invariants_passed"],
            "combined_gas_min": summary["combined_gas_min"],
            "combined_gas_median": summary["combined_gas_median"],
            "combined_gas_max": summary["combined_gas_max"],
            "worst_case_dual_2tx_gain_wei": summary["worst_case_dual_2tx_gain_wei"],
            "best_case_dual_2tx_gain_wei": summary["best_case_dual_2tx_gain_wei"],
            "counterfactual_only": True,
            "counterfactual_1tx_gas_estimate": summary["counterfactual_1tx_gas_estimate"],
            "max_counterfactual_1tx_gas_savings_wei": summary[
                "max_counterfactual_1tx_gas_savings_wei"
            ],
            "recommend_1tx_savings_threshold_wei": summary["recommend_1tx_savings_threshold_wei"],
            "recommend_new_1tx_contract_entrypoint": summary[
                "recommend_new_1tx_contract_entrypoint"
            ],
            "architectural_verdict": summary["architectural_verdict"],
            "architectural_verdict_rationale": summary["architectural_verdict_rationale"],
        },
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


_DUAL_DEEP_SHADOW_PLAN_KEYS: frozenset[str] = frozenset(
    {
        "schema",
        "shadow_only",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
        "surge_deposit_eth_wei",
        "base_fee_wei",
        "max_burnable_reth_wei",
        "selected_plan",
        "tx_count",
        "selected_net_profit_wei",
        "policy_max_bribe_wei",
        "ekubo_reth_wei",
        "wsteth_reth_wei",
        "total_reth_wei",
        "ekubo_share_bps",
        "wsteth_share_bps",
        "incumbent_single_tx_route",
        "incumbent_single_tx_net_profit_wei",
        "dual_2tx_feasible",
        "dual_2tx_profitable",
        "dual_2tx_net_profit_wei",
        "dual_2tx_ekubo_reth_wei",
        "dual_2tx_wsteth_reth_wei",
        "dual_2tx_gain_vs_incumbent_wei",
        "anti_self_bid_passed",
        "anti_self_bid_reason",
        "rust_result_sha256",
        "plan_sha256",
    }
)


def _verify_dual_deep_shadow_plan_semantics(doc: Mapping[str, Any], label: str) -> None:
    """Enforce plan & bundle economic conservation even against resealed plan_sha256 tampers."""
    plan = doc["plan"]
    params = doc["parameters"]
    blk = doc["block_binding"]
    bundle = doc["shadow_bundle"]
    if not isinstance(plan, dict) or set(plan) != _DUAL_DEEP_SHADOW_PLAN_KEYS:
        raise ValueError(f"{label}.plan must carry exact canonical keys")

    nonneg_keys = (
        "max_burnable_reth_wei",
        "tx_count",
        "selected_net_profit_wei",
        "policy_max_bribe_wei",
        "ekubo_reth_wei",
        "wsteth_reth_wei",
        "total_reth_wei",
        "ekubo_share_bps",
        "wsteth_share_bps",
        "incumbent_single_tx_net_profit_wei",
        "dual_2tx_net_profit_wei",
        "dual_2tx_ekubo_reth_wei",
        "dual_2tx_wsteth_reth_wei",
    )
    for key in nonneg_keys:
        val = plan[key]
        if type(val) is not int or val < 0:
            raise ValueError(f"{label}.plan.{key} must be a non-negative strict integer")
    if type(plan["dual_2tx_gain_vs_incumbent_wei"]) is not int:
        raise ValueError(f"{label}.plan.dual_2tx_gain_vs_incumbent_wei must be a strict integer")
    if type(plan["dual_2tx_feasible"]) is not bool or type(plan["dual_2tx_profitable"]) is not bool:
        raise ValueError(f"{label}.plan feasibility/profitability flags must be booleans")
    for key in ("selected_plan", "incumbent_single_tx_route", "anti_self_bid_reason"):
        sval = plan[key]
        if type(sval) is not str or not sval:
            raise ValueError(f"{label}.plan.{key} must be a non-empty string")

    exp_max_burn = (params["surge_deposit_eth_wei"] * _DUAL_DEEP_SHADOW_WAD) // blk[
        "exchange_rate_wad"
    ]
    if plan["max_burnable_reth_wei"] != exp_max_burn:
        raise ValueError(f"{label}.plan.max_burnable_reth_wei mismatch")

    ek_reth: int = plan["ekubo_reth_wei"]
    ws_reth: int = plan["wsteth_reth_wei"]
    tot_reth: int = plan["total_reth_wei"]
    if ek_reth + ws_reth != tot_reth:
        raise ValueError(f"{label}.plan rETH split sum mismatch")
    if tot_reth == 0:
        exp_ek_bps, exp_ws_bps = 0, 0
    elif ws_reth == 0:
        exp_ek_bps, exp_ws_bps = 10_000, 0
    elif ek_reth == 0:
        exp_ek_bps, exp_ws_bps = 0, 10_000
    else:
        exp_ek_bps = (ek_reth * 10_000) // tot_reth
        exp_ws_bps = 10_000 - exp_ek_bps
    if plan["ekubo_share_bps"] != exp_ek_bps or plan["wsteth_share_bps"] != exp_ws_bps:
        raise ValueError(f"{label}.plan split share bps mismatch")

    selected: str = plan["selected_plan"]
    inc_route: str = plan["incumbent_single_tx_route"]
    inc_net: int = plan["incumbent_single_tx_net_profit_wei"]
    dual_feasible: bool = plan["dual_2tx_feasible"]
    dual_profitable: bool = plan["dual_2tx_profitable"]
    dual_net: int = plan["dual_2tx_net_profit_wei"]
    selected_net: int = plan["selected_net_profit_wei"]
    min_profit: int = params["min_net_profit_wei"]
    bribe_bps: int = params["bribe_share_bps"]
    inc_profitable = inc_route != _DUAL_DEEP_SHADOW_PLAN_NONE

    if not inc_profitable and inc_net != 0:
        raise ValueError(f"{label}.plan non-profitable incumbent must have 0 net profit")
    if dual_profitable and (not dual_feasible or dual_net < min_profit):
        raise ValueError(f"{label}.plan dual_2tx_profitable conflicts with feasibility/min_profit")
    if not dual_profitable and dual_net != 0:
        raise ValueError(f"{label}.plan unprofitable dual_2tx must report 0 net profit")
    exp_gain = dual_net - (inc_net if inc_profitable else 0)
    if plan["dual_2tx_gain_vs_incumbent_wei"] != exp_gain:
        raise ValueError(f"{label}.plan.dual_2tx_gain_vs_incumbent_wei mismatch")

    exp_bribe = min(max(0, selected_net - min_profit), (selected_net * bribe_bps) // 10_000)
    gas_cost: int = bundle["total_estimated_gas"] * params["base_fee_wei"]
    if selected == _DUAL_DEEP_SHADOW_PLAN_2TX:
        joint_redeemed = (bundle["total_reth_amount_wei"] * blk["exchange_rate_wad"]) // (
            _DUAL_DEEP_SHADOW_WAD
        )
        exp_net = joint_redeemed - bundle["total_quoted_eth_in_wei"] - gas_cost
        if (
            plan["tx_count"] != 2
            or not dual_profitable
            or (inc_profitable and dual_net <= inc_net)
            or selected_net != dual_net
            or selected_net != exp_net
            or plan["policy_max_bribe_wei"] != exp_bribe
            or ek_reth <= 0
            or ws_reth <= 0
            or ek_reth != plan["dual_2tx_ekubo_reth_wei"]
            or ws_reth != plan["dual_2tx_wsteth_reth_wei"]
            or tot_reth != bundle["total_reth_amount_wei"]
            or plan["anti_self_bid_reason"] != "dual_2tx_strictly_dominates_incumbent"
        ):
            raise ValueError(f"{label}.plan dual_2tx semantic invariants failed")
    elif selected in (_DUAL_DEEP_SHADOW_PLAN_EKUBO, _DUAL_DEEP_SHADOW_PLAN_WSTETH):
        exp_net = bundle["total_eth_redeemed_wei"] - bundle["total_quoted_eth_in_wei"] - gas_cost
        exp_reason = (
            "single_tx_incumbent_tie_preserved"
            if (dual_profitable and dual_net == inc_net)
            else "single_tx_incumbent_dominates_dual_2tx"
        )
        ek_ok = (
            (ek_reth == bundle["total_reth_amount_wei"] and ek_reth > 0 and ws_reth == 0)
            if (selected == _DUAL_DEEP_SHADOW_PLAN_EKUBO)
            else (ws_reth == bundle["total_reth_amount_wei"] and ws_reth > 0 and ek_reth == 0)
        )
        if (
            plan["tx_count"] != 1
            or inc_route != selected
            or selected_net != inc_net
            or selected_net < min_profit
            or selected_net != exp_net
            or plan["policy_max_bribe_wei"] != exp_bribe
            or (dual_profitable and dual_net > inc_net)
            or not ek_ok
            or plan["anti_self_bid_reason"] != exp_reason
        ):
            raise ValueError(f"{label}.plan single-tx semantic invariants failed")
    elif selected == _DUAL_DEEP_SHADOW_PLAN_NONE:
        if (
            plan["tx_count"] != 0
            or inc_profitable
            or dual_profitable
            or selected_net != 0
            or plan["policy_max_bribe_wei"] != 0
            or tot_reth != 0
            or plan["anti_self_bid_reason"] != "no_profitable_plan"
        ):
            raise ValueError(f"{label}.plan none_profitable semantic invariants failed")
    else:
        ext_net = params["single_tx_best_net_profit_wei"]
        exp_reason = (
            "single_tx_incumbent_tie_preserved"
            if (dual_profitable and dual_net == inc_net)
            else "single_tx_incumbent_dominates_dual_2tx"
        )
        if (
            plan["tx_count"] != 1
            or selected != inc_route
            or selected != params["single_tx_incumbent_route"]
            or ext_net is None
            or selected_net != inc_net
            or selected_net != ext_net
            or selected_net < min_profit
            or (dual_profitable and dual_net > inc_net)
            or tot_reth != 0
            or bundle["skip_reason"] != f"external_incumbent_preserved:{selected}"
            or plan["anti_self_bid_reason"] != exp_reason
        ):
            raise ValueError(f"{label}.plan external incumbent semantic invariants failed")


def _build_dual_deep_shadow_summary(doc: Mapping[str, Any]) -> dict[str, Any]:
    blk = doc["block_binding"]
    prov = doc["provenance"]
    params = doc["parameters"]
    plan = doc["plan"]
    bundle = doc["shadow_bundle"]
    tel = doc["telemetry"]
    return {
        "chain_id": blk["chain_id"],
        "block_number": blk["block_number"],
        "block_hash": blk["block_hash"],
        "same_block_verified": True,
        "effective_base_fee_wei": str(blk["effective_base_fee_wei"]),
        "exchange_rate_wad": str(blk["exchange_rate_wad"]),
        "deadline": blk["deadline"],
        "capture_mode": prov["capture_mode"],
        "capture_requests_used": prov["capture_requests_used"],
        "rpc_cost_usd_micros": 0,
        "compute_backend": prov["compute_backend"],
        "rust_kernel_used": prov["rust_kernel_used"],
        "python_parity_verified": prov["python_parity_verified"],
        "surge_deposit_eth_wei": str(params["surge_deposit_eth_wei"]),
        "selected_plan": plan["selected_plan"],
        "tx_count": bundle["tx_count"],
        "selected_net_profit_wei": str(plan["selected_net_profit_wei"]),
        "dual_2tx_gain_vs_incumbent_wei": str(plan["dual_2tx_gain_vs_incumbent_wei"]),
        "incumbent_single_tx_route": plan["incumbent_single_tx_route"],
        "ekubo_share_bps": plan["ekubo_share_bps"],
        "wsteth_share_bps": plan["wsteth_share_bps"],
        "policy_max_bribe_wei": str(plan["policy_max_bribe_wei"]),
        "bribe_allocation_policy": bundle["bribe_allocation_policy"],
        "total_bribe_wei": str(bundle["total_bribe_wei"]),
        "disjoint_pools_verified": True,
        "pool_intersection_count": 0,
        "anti_self_bid_passed": True,
        "self_bid_collisions_admitted": 0,
        "total_estimated_gas": bundle["total_estimated_gas"],
        "total_calldata_bytes": bundle["total_calldata_bytes"],
        "bundle_calldata_sha256": bundle["bundle_calldata_sha256"],
        "skip_reason": bundle["skip_reason"],
        "unsigned_only": True,
        "raw_signed_tx_present": False,
        "broadcast_attempted": False,
        "rust_plan_us": tel["rust_plan_us"],
        "ledger_admit_us": tel["ledger_admit_us"],
        "calldata_encode_us": tel["calldata_encode_us"],
        "total_compute_us": tel["total_compute_us"],
    }


def _ingest_reth_dual_deep_shadow_bundle(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(
        path, hash_key="report_sha256", label="reth dual deep shadow bundle"
    )
    _require_nested_non_authority(
        doc, "reth dual deep shadow bundle", require_direct_gate_false=True
    )
    _require_locked_non_authority(doc, "reth dual deep shadow bundle")
    label = "reth_dual_deep_shadow_bundle"
    if doc.get("schema") != _DUAL_DEEP_SHADOW_BUNDLE_SCHEMA:
        raise ValueError(f"{label}.schema must be {_DUAL_DEEP_SHADOW_BUNDLE_SCHEMA!r}")
    if (
        doc.get("shadow_only") is not True
        or doc.get("unsigned_only") is not True
        or doc.get("raw_signed_tx_present") is not False
        or doc.get("broadcast_attempted") is not False
        or type(doc.get("rpc_cost_usd_micros")) is not int
        or doc.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock unsigned/shadow/zero-broadcast/USD-0")
    if not verify_dual_deep_2tx_shadow_bundle_report(doc):
        raise ValueError(f"{label} failed fail-closed 2-tx shadow bundle verification")
    _verify_dual_deep_shadow_plan_semantics(doc, label)

    return {
        "available": True,
        **copy.deepcopy(doc),
        "summary": _build_dual_deep_shadow_summary(doc),
    }


def _verify_dual_deep_shadow_monitor_strict_types(doc: Mapping[str, Any], label: str) -> None:
    """Enforce strict Python ``int`` (never ``bool``) on window/parity counters."""
    ws = doc["window_summary"]
    ws_int_keys = (
        "sample_count",
        "min_block_number",
        "max_block_number",
        "block_span",
        "surge_deposit_eth_wei",
        "bundle_capture_requests_used",
        "head_query_requests_used",
        "total_capture_requests_used",
        "rpc_cost_usd_micros",
        "dual_2tx_selected_count",
        "ekubo_only_selected_count",
        "wsteth_only_selected_count",
        "other_or_none_selected_count",
        "dual_2tx_win_rate_bps",
    )
    if any(type(ws[key]) is not int for key in ws_int_keys):
        raise ValueError(f"{label}.window_summary counters must be strict ints")
    prov = doc["provenance"]
    if (
        type(prov["chain_id"]) is not int
        or type(prov["source_bundle_count"]) is not int
        or type(prov["source_osaka_drill_count"]) is not int
    ):
        raise ValueError(f"{label}.provenance counters must be strict ints")
    parity = doc["osaka_anvil_parity"]
    for key in (
        "supplied_drill_count",
        "matched_block_count",
        "unmatched_drill_count",
        "max_anvil_parity_drift_bps",
    ):
        if type(parity[key]) is not int:
            raise ValueError(f"{label}.osaka_anvil_parity.{key} must be a strict int")
    for opt_key in (
        "max_observed_abs_diff_wei",
        "max_observed_abs_diff_bps_of_surge",
        "max_observed_abs_diff_bps_of_evm_profit",
    ):
        val = parity[opt_key]
        if val is not None and type(val) is not int:
            raise ValueError(f"{label}.osaka_anvil_parity.{opt_key} must be strict int or null")
    lt = doc["latency_telemetry"]
    for bucket_key in ("all_samples", "hotpath_only_samples"):
        if type(lt[bucket_key]["sample_count"]) is not int:
            raise ValueError(f"{label}.latency_telemetry.{bucket_key}.sample_count must be int")


def _build_dual_deep_shadow_monitor_summary(doc: Mapping[str, Any]) -> dict[str, Any]:
    prov = doc["provenance"]
    ws = doc["window_summary"]
    dm = doc["drift_metrics"]
    lt = doc["latency_telemetry"]
    parity = doc["osaka_anvil_parity"]
    all_lat = lt["all_samples"]
    hp_lat = lt["hotpath_only_samples"]
    hp_rust = hp_lat["rust_plan_us"]
    hp_tot = hp_lat["total_compute_us"]
    all_rust = all_lat["rust_plan_us"]
    all_tot = all_lat["total_compute_us"]
    return {
        "chain_id": prov["chain_id"],
        "monitor_capture_mode": prov["monitor_capture_mode"],
        "sample_count": ws["sample_count"],
        "min_block_number": ws["min_block_number"],
        "max_block_number": ws["max_block_number"],
        "block_span": ws["block_span"],
        "surge_deposit_eth_wei": str(ws["surge_deposit_eth_wei"]),
        "bundle_capture_requests_used": ws["bundle_capture_requests_used"],
        "head_query_requests_used": ws["head_query_requests_used"],
        "total_capture_requests_used": ws["total_capture_requests_used"],
        "rpc_cost_usd_micros": 0,
        "dual_2tx_selected_count": ws["dual_2tx_selected_count"],
        "ekubo_only_selected_count": ws["ekubo_only_selected_count"],
        "wsteth_only_selected_count": ws["wsteth_only_selected_count"],
        "other_or_none_selected_count": ws["other_or_none_selected_count"],
        "dual_2tx_win_rate_bps": ws["dual_2tx_win_rate_bps"],
        "net_profit_min_wei": str(dm["net_profit_wei"]["min"]),
        "net_profit_median_wei": str(dm["net_profit_wei"]["median"]),
        "net_profit_max_wei": str(dm["net_profit_wei"]["max"]),
        "net_profit_drift_range_wei": str(dm["net_profit_wei"]["drift_range_wei"]),
        "net_profit_drift_bps": dm["net_profit_wei"]["drift_bps"],
        "gain_vs_incumbent_min_wei": str(dm["gain_vs_incumbent_wei"]["min"]),
        "gain_vs_incumbent_median_wei": str(dm["gain_vs_incumbent_wei"]["median"]),
        "gain_vs_incumbent_max_wei": str(dm["gain_vs_incumbent_wei"]["max"]),
        "ekubo_share_min_bps": dm["ekubo_share_bps"]["min"],
        "ekubo_share_median_bps": dm["ekubo_share_bps"]["median"],
        "ekubo_share_max_bps": dm["ekubo_share_bps"]["max"],
        "ekubo_share_drift_bps": dm["ekubo_share_bps"]["drift_bps"],
        "base_fee_min_wei": str(dm["base_fee_wei"]["min"]),
        "base_fee_median_wei": str(dm["base_fee_wei"]["median"]),
        "base_fee_max_wei": str(dm["base_fee_wei"]["max"]),
        "exchange_rate_regime_count": dm["exchange_rate_wad"]["regime_count"],
        "parity_verified_sample_count": lt["parity_verified_sample_count"],
        "hotpath_sample_count": hp_lat["sample_count"],
        "hotpath_rust_plan_p50_us": None if hp_rust is None else hp_rust["p50"],
        "hotpath_rust_plan_p95_us": None if hp_rust is None else hp_rust["p95"],
        "hotpath_total_compute_p50_us": None if hp_tot is None else hp_tot["p50"],
        "hotpath_total_compute_p95_us": None if hp_tot is None else hp_tot["p95"],
        "all_samples_rust_plan_p50_us": all_rust["p50"],
        "all_samples_rust_plan_p95_us": all_rust["p95"],
        "all_samples_total_compute_p50_us": all_tot["p50"],
        "all_samples_total_compute_p95_us": all_tot["p95"],
        "osaka_supplied_drill_count": parity["supplied_drill_count"],
        "osaka_matched_block_count": parity["matched_block_count"],
        "osaka_max_anvil_parity_drift_bps": parity["max_anvil_parity_drift_bps"],
        "osaka_parity_status": parity["parity_status"],
        "osaka_all_matched_within_threshold": parity["all_matched_within_drift_threshold"],
        "osaka_max_abs_diff_wei": (
            None
            if parity["max_observed_abs_diff_wei"] is None
            else str(parity["max_observed_abs_diff_wei"])
        ),
        "osaka_max_abs_diff_bps_of_surge": parity["max_observed_abs_diff_bps_of_surge"],
        "osaka_max_abs_diff_bps_of_evm_profit": parity["max_observed_abs_diff_bps_of_evm_profit"],
        "all_disjoint_pools_verified": True,
        "all_anti_self_bid_passed": True,
        "total_self_bid_collisions_admitted": 0,
        "all_unsigned_only": True,
        "any_raw_signed_tx_present": False,
        "any_broadcast_attempted": False,
        "all_same_block_verified": True,
        "all_rpc_cost_zero": True,
        "all_safety_invariants_passed": True,
    }


def _ingest_reth_dual_deep_shadow_monitor(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(
        path, hash_key="report_sha256", label="reth dual deep shadow monitor"
    )
    _require_nested_non_authority(
        doc, "reth dual deep shadow monitor", require_direct_gate_false=True
    )
    _require_locked_non_authority(doc, "reth dual deep shadow monitor")
    label = "reth_dual_deep_shadow_monitor"
    if doc.get("schema") != _DUAL_DEEP_SHADOW_MONITOR_SCHEMA:
        raise ValueError(f"{label}.schema must be {_DUAL_DEEP_SHADOW_MONITOR_SCHEMA!r}")
    if (
        doc.get("shadow_only") is not True
        or doc.get("unsigned_only") is not True
        or doc.get("raw_signed_tx_present") is not False
        or doc.get("broadcast_attempted") is not False
        or type(doc.get("rpc_cost_usd_micros")) is not int
        or doc.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock unsigned/shadow/zero-broadcast/USD-0")
    if not verify_dual_deep_2tx_shadow_monitor_report(doc):
        raise ValueError(f"{label} failed fail-closed 2-tx shadow monitor verification")
    _verify_dual_deep_shadow_monitor_strict_types(doc, label)

    return {
        "available": True,
        **copy.deepcopy(doc),
        "summary": _build_dual_deep_shadow_monitor_summary(doc),
    }


def _build_saturn_unlock_watcher_expected_summary(doc: Mapping[str, Any]) -> dict[str, Any]:
    base_snap = doc["calendar_snapshots"]["baseline"]
    curr_snap = doc["calendar_snapshots"]["current"]
    qdiff = doc["queue_diff"]
    crossings = doc["horizon_crossings"]
    clusters = doc["imminent_unlock_clusters"]
    base_alert = str(base_snap["global_alert_level"])
    curr_alert = str(curr_snap["global_alert_level"])
    base_eth_wei = int(str(base_snap["total_pending_protocol_share_eth_wei"]), 10)
    curr_eth_wei = int(str(curr_snap["total_pending_protocol_share_eth_wei"]), 10)
    newly_slashed = sum(1 for tr in qdiff["validator_transitions"] if tr["newly_slashed"] is True)
    earliest = clusters[0] if clusters else None
    return {
        "watcher_status_verdict": str(doc["watcher_status_verdict"]),
        "material_change_detected": bool(doc["material_change_detected"]),
        "baseline_global_alert_level": base_alert,
        "current_global_alert_level": curr_alert,
        "global_alert_level_changed": base_alert != curr_alert,
        "baseline_megapools_tracked": int(base_snap["megapools_tracked"]),
        "current_megapools_tracked": int(curr_snap["megapools_tracked"]),
        "added_megapool_count": len(qdiff["added_megapools"]),
        "removed_megapool_count": len(qdiff["removed_megapools"]),
        "newly_unlocked_megapool_count": len(qdiff["newly_unlocked_megapools"]),
        "newly_beacon_withdrawable_megapool_count": len(
            qdiff["newly_beacon_withdrawable_megapools"]
        ),
        "megapool_lifecycle_transition_count": len(qdiff["megapool_lifecycle_transitions"]),
        "newly_exiting_validator_count": len(qdiff["newly_exiting_validators"]),
        "newly_completed_withdrawal_count": len(qdiff["newly_completed_withdrawals"]),
        "removed_validator_count": len(qdiff["removed_validators"]),
        "validator_transition_count": len(qdiff["validator_transitions"]),
        "newly_slashed_validator_count": newly_slashed,
        "withdrawable_epoch_change_count": len(qdiff["withdrawable_epoch_changes"]),
        "horizon_crossing_count": len(crossings),
        "imminent_unlock_cluster_count": len(clusters),
        "total_baseline_eth_to_unlock_wei": str(base_eth_wei),
        "total_current_eth_to_unlock_wei": str(curr_eth_wei),
        "total_eth_to_unlock_delta_wei": str(curr_eth_wei - base_eth_wei),
        "total_current_locked_eth_wei": str(curr_snap["total_locked_protocol_share_eth_wei"]),
        "total_current_callable_eth_wei": str(curr_snap["total_callable_protocol_share_eth_wei"]),
        "earliest_cluster_megapool": None if earliest is None else str(earliest["megapool"]),
        "earliest_cluster_unlock_utc_timestamp_s": (
            None if earliest is None else int(earliest["earliest_unlock_utc_timestamp_s"])
        ),
        "earliest_cluster_unlock_utc": (
            None if earliest is None else str(earliest["earliest_unlock_utc"])
        ),
        "earliest_cluster_countdown_s": (
            None if earliest is None else int(earliest["seconds_until_unlock"])
        ),
        "earliest_cluster_expected_unlock_eth_wei": (
            None if earliest is None else str(earliest["expected_unlock_eth_wei"])
        ),
        "next_recommended_check_seconds": int(doc["next_recommended_check_seconds"]),
        "next_recommended_check_utc": str(doc["next_recommended_check_utc"]),
    }


def _verify_saturn_unlock_watcher_summary_strict(doc: Mapping[str, Any], label: str) -> None:
    raw_summary = doc.get("summary")
    expected = _build_saturn_unlock_watcher_expected_summary(doc)
    if (
        not isinstance(raw_summary, Mapping)
        or set(raw_summary) != set(expected)
        or any(
            type(raw_summary[k]) is not type(exp_v) or raw_summary[k] != exp_v
            for k, exp_v in expected.items()
        )
    ):
        raise ValueError(f"{label}.summary conflicts with verified unlock watcher payload")


def _ingest_reth_saturn_unlock_watcher(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(
        path, hash_key="report_sha256", label="reth saturn unlock watcher"
    )
    _require_nested_non_authority(doc, "reth saturn unlock watcher", require_direct_gate_false=True)
    _require_locked_non_authority(doc, "reth saturn unlock watcher")
    label = "reth_saturn_unlock_watcher"
    if doc.get("schema") != _SATURN_UNLOCK_WATCHER_SCHEMA:
        raise ValueError(f"{label}.schema must be {_SATURN_UNLOCK_WATCHER_SCHEMA!r}")
    if (
        doc.get("shadow_only") is not True
        or doc.get("observation_only") is not True
        or type(doc.get("rpc_cost_usd_micros")) is not int
        or doc.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock shadow/observation-only/USD-0")
    if not verify_saturn_unlock_watcher_report(doc):
        raise ValueError(f"{label} failed fail-closed Saturn unlock watcher verification")
    _verify_saturn_unlock_watcher_summary_strict(doc, label)

    return {
        "available": True,
        **copy.deepcopy(doc),
    }


def _build_saturn_el_balance_watch_expected_summary(doc: Mapping[str, Any]) -> dict[str, Any]:
    params = doc["parameters"]
    curr_el = doc["current_el"]
    prior_el = doc["prior_el"]
    cl_context = doc["cl_context"]
    el_delta = doc["el_delta"]
    megapools = doc["megapools"]

    total_base = sum(int(str(r["baseline_eth_balance_wei"]), 10) for r in megapools)
    total_curr = sum(int(str(r["current_eth_balance_wei"]), 10) for r in megapools)
    total_delta = total_curr - total_base
    total_prior_delta: int | None = (
        None
        if prior_el is None
        else sum(int(str(r["prior_balance_delta_wei"]), 10) for r in megapools)
    )
    credited_cnt = sum(1 for r in megapools if r["early_credit_detected"] is True)
    distributed_cnt = sum(1 for r in megapools if r["early_distribution_detected"] is True)
    trigger_cnt = sum(1 for r in megapools if r["early_unlock_credit_trigger"] is True)
    pre_window_cnt = sum(1 for r in megapools if r["early_pre_window_activity"] is True)

    curr_dp_wei = int(str(curr_el["deposit_pool_balance_wei"]), 10)
    dp_delta_raw = el_delta["deposit_pool_delta_wei"]
    dp_delta_wei = None if dp_delta_raw is None else int(str(dp_delta_raw), 10)
    prior_dp_delta_raw = el_delta["prior_deposit_pool_delta_wei"]
    prior_dp_delta_wei = None if prior_dp_delta_raw is None else int(str(prior_dp_delta_raw), 10)
    curr_rate_wad = int(str(curr_el["reth_exchange_rate_wad"]), 10)
    rate_delta_raw = el_delta["reth_exchange_rate_delta_wad"]
    rate_delta_wad = None if rate_delta_raw is None else int(str(rate_delta_raw), 10)

    cl_approaching = compute_cl_window_approaching_or_crossed(
        megapools,
        cl_approaching_window_s=int(params["cl_approaching_window_s"]),
    )
    expected_verdict, expected_surge = determine_el_watch_verdict(
        deposit_pool_balance_wei=curr_dp_wei,
        deposit_pool_delta_wei=dp_delta_wei,
        deposit_pool_surge_threshold_wei=int(str(params["deposit_pool_surge_threshold_wei"]), 10),
        early_unlock_trigger_threshold_wei=int(
            str(params["early_unlock_trigger_threshold_wei"]), 10
        ),
        credited_megapool_count=credited_cnt,
        distributed_megapool_count=distributed_cnt,
        early_unlock_credit_trigger_count=trigger_cnt,
        cl_window_approaching_or_crossed=cl_approaching,
    )
    earliest_cl = next(
        (r for r in megapools if r["cl_earliest_unlock_utc_timestamp_s"] is not None),
        None,
    )
    return {
        "el_watch_verdict": expected_verdict,
        "material_activity_detected": expected_verdict != "quiet_locked",
        "tracked_megapool_count": len(megapools),
        "total_baseline_megapool_balance_wei": str(total_base),
        "total_current_megapool_balance_wei": str(total_curr),
        "total_megapool_balance_delta_wei": str(total_delta),
        "total_prior_megapool_balance_delta_wei": (
            None if total_prior_delta is None else str(total_prior_delta)
        ),
        "credited_megapool_count": credited_cnt,
        "distributed_megapool_count": distributed_cnt,
        "early_unlock_credit_trigger_count": trigger_cnt,
        "early_pre_window_activity_count": pre_window_cnt,
        "deposit_pool_balance_wei": str(curr_dp_wei),
        "deposit_pool_delta_wei": None if dp_delta_wei is None else str(dp_delta_wei),
        "prior_deposit_pool_delta_wei": (
            None if prior_dp_delta_wei is None else str(prior_dp_delta_wei)
        ),
        "deposit_pool_surge_detected": expected_surge,
        "reth_exchange_rate_wad": str(curr_rate_wad),
        "reth_exchange_rate_delta_wad": None if rate_delta_wad is None else str(rate_delta_wad),
        "cl_joined": cl_context is not None,
        "cl_window_approaching_or_crossed": cl_approaching,
        "earliest_cl_megapool": None if earliest_cl is None else str(earliest_cl["megapool"]),
        "earliest_cl_unlock_utc_timestamp_s": (
            None if earliest_cl is None else int(earliest_cl["cl_earliest_unlock_utc_timestamp_s"])
        ),
        "earliest_cl_unlock_utc": (
            None if earliest_cl is None else str(earliest_cl["cl_earliest_unlock_utc"])
        ),
        "earliest_cl_seconds_until_unlock": (
            None
            if earliest_cl is None or earliest_cl["cl_seconds_until_unlock"] is None
            else int(earliest_cl["cl_seconds_until_unlock"])
        ),
    }


def _verify_saturn_el_balance_watch_summary_strict(doc: Mapping[str, Any], label: str) -> None:
    raw_summary = doc.get("summary")
    expected = _build_saturn_el_balance_watch_expected_summary(doc)
    if (
        not isinstance(raw_summary, Mapping)
        or set(raw_summary) != set(expected)
        or any(
            type(raw_summary[k]) is not type(exp_v) or raw_summary[k] != exp_v
            for k, exp_v in expected.items()
        )
    ):
        raise ValueError(f"{label}.summary conflicts with verified EL balance watch payload")


def _ingest_reth_saturn_el_balance_watch(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(
        path, hash_key="report_sha256", label="reth saturn el balance watch"
    )
    _require_nested_non_authority(
        doc, "reth saturn el balance watch", require_direct_gate_false=True
    )
    _require_locked_non_authority(doc, "reth saturn el balance watch")
    label = "reth_saturn_el_balance_watch"
    if doc.get("schema") != _SATURN_EL_BALANCE_WATCH_SCHEMA:
        raise ValueError(f"{label}.schema must be {_SATURN_EL_BALANCE_WATCH_SCHEMA!r}")
    if (
        doc.get("shadow_only") is not True
        or doc.get("observation_only") is not True
        or type(doc.get("rpc_cost_usd_micros")) is not int
        or doc.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock shadow/observation-only/USD-0")
    if not verify_saturn_el_balance_watch_report(doc):
        raise ValueError(f"{label} failed fail-closed Saturn EL balance watch verification")
    _verify_saturn_el_balance_watch_summary_strict(doc, label)

    return {
        "available": True,
        **copy.deepcopy(doc),
    }


def _build_saturn_joint_watch_expected_summary(doc: Mapping[str, Any]) -> dict[str, Any]:
    cl_snap = doc["cl_snapshot"]
    el_snap = doc["el_snapshot"]
    deltas = doc["rolling_deltas"]
    history = doc["rolling_history"]
    megapools = doc["megapools"]

    total_base = sum(int(str(r["el_baseline_eth_balance_wei"]), 10) for r in megapools)
    total_curr = sum(int(str(r["el_current_eth_balance_wei"]), 10) for r in megapools)
    credited_cnt = sum(1 for r in megapools if r["el_early_credit_detected"] is True)
    distributed_cnt = sum(1 for r in megapools if r["el_early_distribution_detected"] is True)
    trigger_cnt = sum(1 for r in megapools if r["el_early_unlock_credit_trigger"] is True)
    pre_window_cnt = sum(1 for r in megapools if r["early_pre_window_activity"] is True)

    expected_verdict = determine_joint_watch_verdict(
        cl_watcher_verdict=str(cl_snap["watcher_status_verdict"]),
        el_watch_verdict=str(el_snap["el_watch_verdict"]),
        deposit_pool_surge_detected=bool(el_snap["deposit_pool_surge_detected"]),
        credited_megapool_count=credited_cnt,
        distributed_megapool_count=distributed_cnt,
        horizon_crossing_count=int(cl_snap["horizon_crossing_count"]),
    )
    earliest_row = next(
        (r for r in megapools if r["earliest_unlock_utc_timestamp_s"] is not None),
        None,
    )
    return {
        "joint_verdict": expected_verdict,
        "material_activity_detected": expected_verdict != _SATURN_JOINT_WATCH_VERDICT_QUIET,
        "sequence_index": int(doc["sequence_index"]),
        "rolling_history_count": len(history),
        "tracked_megapool_count": len(megapools),
        "cl_watcher_verdict": str(cl_snap["watcher_status_verdict"]),
        "el_watch_verdict": str(el_snap["el_watch_verdict"]),
        "deposit_pool_balance_wei": str(el_snap["deposit_pool_balance_wei"]),
        "deposit_pool_surge_detected": bool(el_snap["deposit_pool_surge_detected"]),
        "total_baseline_megapool_balance_wei": str(total_base),
        "total_current_megapool_balance_wei": str(total_curr),
        "total_megapool_balance_delta_vs_baseline_wei": str(total_curr - total_base),
        "tick_deposit_pool_delta_wei": deltas["tick_deposit_pool_delta_wei"],
        "tick_megapool_balance_delta_wei": deltas["tick_megapool_balance_delta_wei"],
        "cumulative_head_slot_delta": int(deltas["cumulative_head_slot_delta"]),
        "cumulative_el_block_delta": int(deltas["cumulative_el_block_delta"]),
        "cumulative_deposit_pool_delta_wei": str(deltas["cumulative_deposit_pool_delta_wei"]),
        "cumulative_megapool_balance_delta_wei": str(
            deltas["cumulative_megapool_balance_delta_wei"]
        ),
        "credited_megapool_count": credited_cnt,
        "distributed_megapool_count": distributed_cnt,
        "early_unlock_credit_trigger_count": trigger_cnt,
        "early_pre_window_activity_count": pre_window_cnt,
        "horizon_crossing_count": int(cl_snap["horizon_crossing_count"]),
        "validator_transition_count": int(cl_snap["validator_transition_count"]),
        "earliest_megapool": None if earliest_row is None else str(earliest_row["megapool"]),
        "earliest_unlock_utc_timestamp_s": (
            None if earliest_row is None else int(earliest_row["earliest_unlock_utc_timestamp_s"])
        ),
        "earliest_unlock_utc": (
            None if earliest_row is None else str(earliest_row["earliest_unlock_utc"])
        ),
        "earliest_countdown_s": (
            None
            if earliest_row is None or earliest_row["seconds_until_unlock"] is None
            else int(earliest_row["seconds_until_unlock"])
        ),
        "next_recommended_check_seconds": int(cl_snap["next_recommended_check_seconds"]),
        "next_recommended_check_utc": str(cl_snap["next_recommended_check_utc"]),
    }


def _verify_saturn_joint_watch_summary_strict(doc: Mapping[str, Any], label: str) -> None:
    prov = doc.get("provenance")
    origin = doc.get("series_origin")
    if (
        not isinstance(prov, Mapping)
        or type(prov.get("chain_id")) is not int
        or prov.get("chain_id") != 1
        or not isinstance(origin, Mapping)
        or type(origin.get("sequence_index")) is not int
        or origin.get("sequence_index") != 1
    ):
        raise ValueError(f"{label} strict integer provenance/origin guard failed")
    raw_summary = doc.get("summary")
    expected = _build_saturn_joint_watch_expected_summary(doc)
    if (
        not isinstance(raw_summary, Mapping)
        or set(raw_summary) != set(expected)
        or any(
            type(raw_summary[k]) is not type(exp_v) or raw_summary[k] != exp_v
            for k, exp_v in expected.items()
        )
    ):
        raise ValueError(f"{label}.summary conflicts with verified Saturn joint watch payload")


def _ingest_reth_saturn_joint_watch(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(
        path, hash_key="report_sha256", label="reth saturn joint watch"
    )
    _require_nested_non_authority(doc, "reth saturn joint watch", require_direct_gate_false=True)
    _require_locked_non_authority(doc, "reth saturn joint watch")
    label = "reth_saturn_joint_watch"
    if doc.get("schema") != _SATURN_JOINT_WATCH_SCHEMA:
        raise ValueError(f"{label}.schema must be {_SATURN_JOINT_WATCH_SCHEMA!r}")
    if (
        doc.get("shadow_only") is not True
        or doc.get("observation_only") is not True
        or type(doc.get("rpc_cost_usd_micros")) is not int
        or doc.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock shadow/observation-only/USD-0")
    if not verify_saturn_joint_watch_report(doc):
        raise ValueError(f"{label} failed fail-closed Saturn joint watch verification")
    _verify_saturn_joint_watch_summary_strict(doc, label)

    return {
        "available": True,
        **copy.deepcopy(doc),
    }


def _ingest_reth_live_deposit_regime(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(
        path, hash_key="report_sha256", label="reth live deposit regime"
    )
    _require_nested_non_authority(doc, "reth live deposit regime", require_direct_gate_false=True)
    _require_locked_non_authority(doc, "reth live deposit regime")
    label = "reth_live_deposit_regime"
    if doc.get("schema") != _LIVE_DEPOSIT_REGIME_SCHEMA:
        raise ValueError(f"{label}.schema must be {_LIVE_DEPOSIT_REGIME_SCHEMA!r}")
    if (
        doc.get("shadow_only") is not True
        or doc.get("observation_only") is not True
        or type(doc.get("rpc_cost_usd_micros")) is not int
        or doc.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock shadow/observation-only/USD-0")
    if not verify_live_deposit_regime_report(doc):
        raise ValueError(f"{label} failed fail-closed live deposit regime verification")

    prov = doc["provenance"]
    blk = doc["block_binding"]
    params = doc["parameters"]
    gas = doc["gas_model"]
    assess = doc["live_deposit_pool_assessment"]
    summary = doc["summary"]
    tel = doc["telemetry"]

    section: dict[str, Any] = {
        "available": True,
        "schema": _LIVE_DEPOSIT_REGIME_SCHEMA,
        "report_sha256": str(doc["report_sha256"]),
        "capture_mode": str(prov["capture_mode"]),
        "compute_backend": str(prov["compute_backend"]),
        "python_parity_verified": bool(prov["python_parity_verified"]),
        "deposit_pool_source": str(prov["deposit_pool_source"]),
        "deposit_pool_address": str(prov["deposit_pool_address"]),
        "capture_requests_used": int(prov["capture_requests_used"]),
        "rpc_cost_usd_micros": 0,
        "block_number": int(blk["block_number"]),
        "block_hash": str(blk["block_hash"]),
        "block_timestamp": (
            None if blk["block_timestamp"] is None else int(blk["block_timestamp"])
        ),
        "effective_base_fee_wei": str(blk["effective_base_fee_wei"]),
        "pinned_base_fee_wei": (
            None if blk["pinned_base_fee_wei"] is None else str(blk["pinned_base_fee_wei"])
        ),
        "exchange_rate_wad": str(blk["exchange_rate_wad"]),
        "same_block_verified": bool(blk["same_block_verified"]),
        "dynamic_tick_gas_enabled": bool(params["dynamic_tick_gas_enabled"]),
        "ekubo_per_crossed_tick_gas": int(gas["ekubo_per_crossed_tick_gas"]),
        "wsteth_per_crossed_tick_gas": int(gas["wsteth_per_crossed_tick_gas"]),
        "ekubo_0d_gas": int(gas["ekubo_0d_gas"]),
        "wsteth_two_hop_0d_gas": int(gas["wsteth_two_hop_0d_gas"]),
        "sequential_2tx_gas": int(gas["sequential_2tx_gas"]),
        "live_deposit_pool_wei": str(assess["live_deposit_pool_wei"]),
        "max_burnable_reth_wei": str(assess["max_burnable_reth_wei"]),
        "live_actionability": str(assess["live_actionability"]),
        "live_winner": str(assess["live_winner"]),
        "live_net_profit_wei": str(assess["live_net_profit_wei"]),
        "best_single_tx_route": str(assess["best_single_tx_route"]),
        "best_single_tx_net_profit_wei": str(assess["best_single_tx_net_profit_wei"]),
        "dual_2tx_net_profit_wei": str(assess["dual_2tx_net_profit_wei"]),
        "dual_2tx_gain_vs_best_single_wei": str(assess["dual_2tx_gain_vs_best_single_wei"]),
        "ekubo_breakeven_base_fee_wei": str(assess["ekubo_breakeven_base_fee_wei"]),
        "wsteth_breakeven_base_fee_wei": str(assess["wsteth_breakeven_base_fee_wei"]),
        "dual_2tx_breakeven_base_fee_wei": str(assess["dual_2tx_breakeven_base_fee_wei"]),
        "breakeven_base_fee_wei": str(assess["breakeven_base_fee_wei"]),
        "crossover_reference_single_route": (
            None
            if assess["crossover_reference_single_route"] is None
            else str(assess["crossover_reference_single_route"])
        ),
        "dual_vs_single_crossover_base_fee_wei": (
            None
            if assess["dual_vs_single_crossover_base_fee_wei"] is None
            else str(assess["dual_vs_single_crossover_base_fee_wei"])
        ),
        "smallest_profitable_reference_deposit_wei": (
            None
            if assess["smallest_profitable_reference_deposit_wei"] is None
            else str(assess["smallest_profitable_reference_deposit_wei"])
        ),
        "smallest_dual_2tx_winning_reference_deposit_wei": (
            None
            if assess["smallest_dual_2tx_winning_reference_deposit_wei"] is None
            else str(assess["smallest_dual_2tx_winning_reference_deposit_wei"])
        ),
        "deposit_size_count": int(summary["deposit_size_count"]),
        "reference_deposit_count": int(summary["reference_deposit_count"]),
        "base_fee_count": int(summary["base_fee_count"]),
        "frontier_cell_count": int(summary["frontier_cell_count"]),
        "dual_2tx_winning_frontier_cell_count": int(
            summary["dual_2tx_winning_frontier_cell_count"]
        ),
        "ekubo_winning_frontier_cell_count": int(summary["ekubo_winning_frontier_cell_count"]),
        "wsteth_winning_frontier_cell_count": int(summary["wsteth_winning_frontier_cell_count"]),
        "unprofitable_frontier_cell_count": int(summary["unprofitable_frontier_cell_count"]),
        "rust_eval_elapsed_us": int(tel["rust_eval_elapsed_us"]),
        "shadow_only": True,
        "observation_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    if "min_dual_leg_reth_wei" in params:
        section["min_dual_leg_reth_wei"] = str(params["min_dual_leg_reth_wei"])
    return section


def _ingest_reth_burnable_collateral_regime(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(
        path, hash_key="report_sha256", label="reth burnable collateral regime"
    )
    _require_nested_non_authority(
        doc, "reth burnable collateral regime", require_direct_gate_false=True
    )
    _require_locked_non_authority(doc, "reth burnable collateral regime")
    label = "reth_burnable_collateral_regime"
    if doc.get("schema") != _BURNABLE_COLLATERAL_REGIME_SCHEMA:
        raise ValueError(f"{label}.schema must be {_BURNABLE_COLLATERAL_REGIME_SCHEMA!r}")
    if (
        doc.get("shadow_only") is not True
        or doc.get("observation_only") is not True
        or type(doc.get("rpc_cost_usd_micros")) is not int
        or doc.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock shadow/observation-only/USD-0")
    if not verify_burnable_collateral_regime_report(doc):
        raise ValueError(f"{label} failed fail-closed burnable collateral regime verification")

    prov = doc["provenance"]
    blk = doc["block_binding"]
    coll = doc["collateral_state"]
    params = doc["parameters"]
    gas = doc["gas_model"]
    assess = doc["immediate_burnable_assessment"]
    phantom = doc["phantom_deposit_pool_comparison"]
    summary = doc["summary"]
    tel = doc["telemetry"]

    section: dict[str, Any] = {
        "available": True,
        "schema": _BURNABLE_COLLATERAL_REGIME_SCHEMA,
        "report_sha256": str(doc["report_sha256"]),
        "capture_mode": str(prov["capture_mode"]),
        "compute_backend": str(prov["compute_backend"]),
        "python_parity_verified": bool(prov["python_parity_verified"]),
        "collateral_source": str(prov["collateral_source"]),
        "capture_requests_used": int(prov["capture_requests_used"]),
        "rpc_cost_usd_micros": 0,
        "block_number": int(blk["block_number"]),
        "block_hash": str(blk["block_hash"]),
        "block_timestamp": (
            None if blk["block_timestamp"] is None else int(blk["block_timestamp"])
        ),
        "effective_base_fee_wei": str(blk["effective_base_fee_wei"]),
        "pinned_base_fee_wei": (
            None if blk["pinned_base_fee_wei"] is None else str(blk["pinned_base_fee_wei"])
        ),
        "exchange_rate_wad": str(blk["exchange_rate_wad"]),
        "same_block_verified": bool(blk["same_block_verified"]),
        "dynamic_tick_gas_enabled": bool(params["dynamic_tick_gas_enabled"]),
        "ekubo_per_crossed_tick_gas": int(gas["ekubo_per_crossed_tick_gas"]),
        "wsteth_per_crossed_tick_gas": int(gas["wsteth_per_crossed_tick_gas"]),
        "ekubo_0d_gas": int(gas["ekubo_0d_gas"]),
        "wsteth_two_hop_0d_gas": int(gas["wsteth_two_hop_0d_gas"]),
        "sequential_2tx_gas": int(gas["sequential_2tx_gas"]),
        "rocket_storage_address": str(coll["rocket_storage_address"]),
        "resolved_deposit_pool_address": str(coll["resolved_deposit_pool_address"]),
        "legacy_deposit_pool_address": str(coll["legacy_deposit_pool_address"]),
        "deposit_pool_upgraded_from_legacy": bool(coll["deposit_pool_upgraded_from_legacy"]),
        "reth_token_address": str(coll["reth_token_address"]),
        "reth_contract_eth_balance_wei": str(coll["reth_contract_eth_balance_wei"]),
        "deposit_pool_balance_wei": str(coll["deposit_pool_balance_wei"]),
        "deposit_pool_excess_balance_wei": str(coll["deposit_pool_excess_balance_wei"]),
        "deposit_pool_node_balance_wei": (
            None
            if coll["deposit_pool_node_balance_wei"] is None
            else str(coll["deposit_pool_node_balance_wei"])
        ),
        "reth_total_collateral_wei": str(coll["reth_total_collateral_wei"]),
        "conservation_verified": bool(coll["conservation_verified"]),
        "queue_locked_deposit_pool_wei": str(coll["queue_locked_deposit_pool_wei"]),
        "immediately_burnable_eth_wei": str(coll["immediately_burnable_eth_wei"]),
        "legacy_deposit_pool_excess_balance_wei": (
            None
            if coll["legacy_deposit_pool_excess_balance_wei"] is None
            else str(coll["legacy_deposit_pool_excess_balance_wei"])
        ),
        "legacy_excess_phantom_wei": (
            None
            if coll["legacy_excess_phantom_wei"] is None
            else str(coll["legacy_excess_phantom_wei"])
        ),
        "max_burnable_reth_wei": str(assess["max_burnable_reth_wei"]),
        "immediate_actionability": str(assess["immediate_actionability"]),
        "live_winner": str(assess["live_winner"]),
        "live_net_profit_wei": str(assess["live_net_profit_wei"]),
        "best_single_tx_route": str(assess["best_single_tx_route"]),
        "best_single_tx_net_profit_wei": str(assess["best_single_tx_net_profit_wei"]),
        "dual_2tx_net_profit_wei": str(assess["dual_2tx_net_profit_wei"]),
        "dual_2tx_gain_vs_best_single_wei": str(assess["dual_2tx_gain_vs_best_single_wei"]),
        "ekubo_breakeven_base_fee_wei": str(assess["ekubo_breakeven_base_fee_wei"]),
        "wsteth_breakeven_base_fee_wei": str(assess["wsteth_breakeven_base_fee_wei"]),
        "dual_2tx_breakeven_base_fee_wei": str(assess["dual_2tx_breakeven_base_fee_wei"]),
        "breakeven_base_fee_wei": str(assess["breakeven_base_fee_wei"]),
        "crossover_reference_single_route": (
            None
            if assess["crossover_reference_single_route"] is None
            else str(assess["crossover_reference_single_route"])
        ),
        "dual_vs_single_crossover_base_fee_wei": (
            None
            if assess["dual_vs_single_crossover_base_fee_wei"] is None
            else str(assess["dual_vs_single_crossover_base_fee_wei"])
        ),
        "smallest_profitable_megapool_inflow_wei": (
            None
            if assess["smallest_profitable_megapool_inflow_wei"] is None
            else str(assess["smallest_profitable_megapool_inflow_wei"])
        ),
        "smallest_dual_2tx_winning_megapool_inflow_wei": (
            None
            if assess["smallest_dual_2tx_winning_megapool_inflow_wei"] is None
            else str(assess["smallest_dual_2tx_winning_megapool_inflow_wei"])
        ),
        "phantom_liquidity_trap_detected": bool(phantom["phantom_liquidity_trap_detected"]),
        "phantom_profit_overstatement_wei": str(phantom["phantom_profit_overstatement_wei"]),
        "legacy_stale_address_phantom_detected": bool(
            phantom["legacy_stale_address_phantom_detected"]
        ),
        "naive_deposit_pool_winner": str(phantom["naive_deposit_pool_winner"]),
        "naive_deposit_pool_net_profit_wei": str(phantom["naive_deposit_pool_net_profit_wei"]),
        "naive_deposit_pool_breakeven_base_fee_wei": str(
            phantom["naive_deposit_pool_breakeven_base_fee_wei"]
        ),
        "naive_deposit_pool_dual_vs_single_crossover_base_fee_wei": (
            None
            if phantom["naive_deposit_pool_dual_vs_single_crossover_base_fee_wei"] is None
            else str(phantom["naive_deposit_pool_dual_vs_single_crossover_base_fee_wei"])
        ),
        "size_count": int(summary["size_sweep_count"]),
        "reference_megapool_inflow_count": int(summary["reference_megapool_inflow_count"]),
        "base_fee_count": int(summary["base_fee_count"]),
        "frontier_cell_count": int(summary["frontier_cell_count"]),
        "dual_2tx_winning_frontier_cell_count": int(
            summary["dual_2tx_winning_frontier_cell_count"]
        ),
        "ekubo_winning_frontier_cell_count": int(summary["ekubo_winning_frontier_cell_count"]),
        "wsteth_winning_frontier_cell_count": int(summary["wsteth_winning_frontier_cell_count"]),
        "unprofitable_frontier_cell_count": int(summary["unprofitable_frontier_cell_count"]),
        "rust_eval_elapsed_us": int(tel["rust_eval_elapsed_us"]),
        "shadow_only": True,
        "observation_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    if "min_dual_leg_reth_wei" in params:
        section["min_dual_leg_reth_wei"] = str(params["min_dual_leg_reth_wei"])
    return section


def _ingest_reth_saturn_exit_settlement_forecast(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(
        path, hash_key="report_sha256", label="reth saturn exit settlement forecast"
    )
    _require_nested_non_authority(
        doc, "reth saturn exit settlement forecast", require_direct_gate_false=True
    )
    _require_locked_non_authority(doc, "reth saturn exit settlement forecast")
    label = "reth_saturn_exit_settlement_forecast"
    if doc.get("schema") != _SATURN_EXIT_SETTLEMENT_FORECAST_SCHEMA:
        raise ValueError(f"{label}.schema must be {_SATURN_EXIT_SETTLEMENT_FORECAST_SCHEMA!r}")
    if (
        doc.get("shadow_only") is not True
        or doc.get("observation_only") is not True
        or type(doc.get("rpc_cost_usd_micros")) is not int
        or doc.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock shadow/observation-only/USD-0")
    if not verify_saturn_exit_settlement_forecast_report(doc):
        raise ValueError(f"{label} failed fail-closed saturn exit settlement forecast verification")

    prov = doc["provenance"]
    rs = doc["rocket_storage"]
    cb = doc["collateral_buffer"]
    dpq = doc["deposit_pool_queue"]
    summary = doc["summary"]

    return {
        "available": True,
        "schema": _SATURN_EXIT_SETTLEMENT_FORECAST_SCHEMA,
        "report_sha256": str(doc["report_sha256"]),
        "forecast_binding_sha256": str(prov["forecast_binding_sha256"]),
        "capture_mode": str(prov["capture_mode"]),
        "block_number": int(prov["block_number"]),
        "block_hash": str(prov["block_hash"]),
        "abi_version": str(rs["abi_version"]),
        "el_requests_used": int(prov["el_requests_used"]),
        "rpc_cost_usd_micros": 0,
        "target_collateral_rate_wad": str(cb["target_collateral_rate_wad"]),
        "target_collateral_eth_wei": str(cb["target_collateral_eth_wei"]),
        "reth_contract_eth_balance_wei": str(cb["reth_contract_eth_balance_wei"]),
        "deposit_pool_excess_balance_wei": str(cb["deposit_pool_excess_balance_wei"]),
        "immediately_burnable_eth_wei": str(cb["immediately_burnable_eth_wei"]),
        "collateral_shortfall_eth_wei": str(cb["collateral_shortfall_eth_wei"]),
        "reth_total_collateral_conservation_verified": bool(
            cb["reth_total_collateral_conservation_verified"]
        ),
        "buffer_accepts_direct_retention": bool(cb["buffer_accepts_direct_retention"]),
        "deposit_pool_balance_wei": str(dpq["deposit_pool_balance_wei"]),
        "deposit_pool_node_balance_wei": (
            None
            if dpq["deposit_pool_node_balance_wei"] is None
            else str(dpq["deposit_pool_node_balance_wei"])
        ),
        "minipool_queue_effective_capacity_wei": str(dpq["minipool_queue_effective_capacity_wei"]),
        "requested_total_wei": str(dpq["requested_total_wei"]),
        "queue_total_demand_wei": str(dpq["queue_total_demand_wei"]),
        "queue_deficit_to_excess_wei": str(dpq["queue_deficit_to_excess_wei"]),
        "deposit_pool_excess_identity_verified": bool(dpq["deposit_pool_excess_identity_verified"]),
        "deposit_pool_is_queue_locked": bool(dpq["deposit_pool_is_queue_locked"]),
        "tracked_megapool_count": int(summary["tracked_megapool_count"]),
        "megapools_with_exiting_validators": int(summary["megapools_with_exiting_validators"]),
        "total_active_validator_count": int(summary["total_active_validator_count"]),
        "total_exiting_validator_count": int(summary["total_exiting_validator_count"]),
        "total_locked_validator_count": int(summary["total_locked_validator_count"]),
        "total_exiting_to_user_eth_wei": str(summary["total_exiting_to_user_eth_wei"]),
        "total_exiting_to_node_eth_wei": str(summary["total_exiting_to_node_eth_wei"]),
        "total_exiting_debt_repaid_eth_wei": str(summary["total_exiting_debt_repaid_eth_wei"]),
        "aggregate_retained_burnable_eth_wei": str(summary["aggregate_retained_burnable_eth_wei"]),
        "aggregate_swept_to_deposit_pool_eth_wei": str(
            summary["aggregate_swept_to_deposit_pool_eth_wei"]
        ),
        "remaining_collateral_shortfall_after_exits_wei": str(
            summary["remaining_collateral_shortfall_after_exits_wei"]
        ),
        "aggregate_bypasses_deposit_pool_queue": bool(
            summary["aggregate_bypasses_deposit_pool_queue"]
        ),
        "dual_deep_2tx_zone_megapool_count": int(summary["dual_deep_2tx_zone_megapool_count"]),
        "ekubo_direct_zone_megapool_count": int(summary["ekubo_direct_zone_megapool_count"]),
        "below_min_profitable_megapool_count": int(summary["below_min_profitable_megapool_count"]),
        "no_exclusive_window_epochs": int(summary["no_exclusive_window_epochs"]),
        "no_exclusive_window_seconds": int(summary["no_exclusive_window_seconds"]),
        "shortfall_delay_epochs": int(summary["shortfall_delay_epochs"]),
        "time_before_dissolve_seconds": int(summary["time_before_dissolve_seconds"]),
        "earliest_cl_megapool": (
            None
            if summary["earliest_cl_megapool"] is None
            else str(summary["earliest_cl_megapool"])
        ),
        "earliest_cl_unlock_utc": (
            None
            if summary["earliest_cl_unlock_utc"] is None
            else str(summary["earliest_cl_unlock_utc"])
        ),
        "earliest_cl_seconds_until_unlock": (
            None
            if summary["earliest_cl_seconds_until_unlock"] is None
            else int(summary["earliest_cl_seconds_until_unlock"])
        ),
        "shadow_only": True,
        "observation_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _ingest_reth_curve_venues_probe(path: Path) -> dict[str, Any]:
    doc, source_file_sha256 = _read_verified_reth_artifact_with_file_sha256(
        path, hash_key="report_sha256", label="reth curve venues probe"
    )
    _require_nested_non_authority(doc, "reth curve venues probe", require_direct_gate_false=True)
    _require_locked_non_authority(doc, "reth curve venues probe")
    label = "reth_curve_venues_probe"
    if doc.get("schema") != _CURVE_VENUES_PROBE_SCHEMA:
        raise ValueError(f"{label}.schema must be {_CURVE_VENUES_PROBE_SCHEMA!r}")
    if (
        doc.get("shadow_only") is not True
        or doc.get("observation_only") is not True
        or type(doc.get("rpc_cost_usd_micros")) is not int
        or doc.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock shadow/observation-only/USD-0")
    if not verify_reth_curve_venues_probe_report(doc):
        raise ValueError(f"{label} failed fail-closed Curve venues probe verification")

    prov = doc["provenance"]
    params = doc["parameters"]
    decision = doc["adapter_decision"]
    summary = doc["summary"]
    pools = doc["pools"]

    verified_pool_count = sum(1 for p in pools if p["coin_identity_verified"] is True)
    qualifying_pool_keys = [
        *(str(k) for k in decision["qualifying_direct_pools"]),
        *(str(k) for k in decision["qualifying_wsteth_second_leg_pools"]),
    ]

    return {
        "available": True,
        "status": "verified",
        "schema": _CURVE_VENUES_PROBE_SCHEMA,
        "report_sha256": str(doc["report_sha256"]),
        "source_file_sha256": source_file_sha256,
        "block_number": int(prov["block_number"]),
        "block_hash": str(prov["block_hash"]),
        "probe_mode": str(prov["capture_mode"]),
        "rpc_requests_used": int(prov["el_requests_used"]),
        "pool_count": int(summary["pool_count"]),
        "verified_pool_count": verified_pool_count,
        "total_reth_reserve_wei": str(summary["total_curve_reth_reserve_wei"]),
        "total_tvl_eth_wei": (
            None
            if summary["total_curve_tvl_eth_wei"] is None
            else str(summary["total_curve_tvl_eth_wei"])
        ),
        "adapter_verdict": str(decision["adapter_verdict"]),
        "best_direct_pool_key": (
            None
            if summary["best_direct_ref_pool"] is None
            else str(summary["best_direct_ref_pool"])
        ),
        "best_direct_edge_bps": (
            None
            if summary["best_direct_ref_gross_edge_bps"] is None
            else int(summary["best_direct_ref_gross_edge_bps"])
        ),
        "best_wsteth_pool_key": (
            None
            if summary["best_wsteth_second_leg_ref_pool"] is None
            else str(summary["best_wsteth_second_leg_ref_pool"])
        ),
        "best_wsteth_edge_bps": (
            None
            if summary["best_wsteth_second_leg_ref_gross_edge_bps"] is None
            else int(summary["best_wsteth_second_leg_ref_gross_edge_bps"])
        ),
        "qualifying_pool_keys": qualifying_pool_keys,
        "eip170_remaining_bytes": int(params["executor_eip170_bytecode_margin_bytes"]),
        "rpc_cost_usd_micros": 0,
        "shadow_only": True,
        "observation_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _ingest_reth_dual_deep_crossover_sweep(path: Path) -> dict[str, Any]:
    doc, source_file_sha256 = _read_verified_reth_artifact_with_file_sha256(
        path, hash_key="report_sha256", label="reth dual deep crossover sweep"
    )
    _require_nested_non_authority(
        doc, "reth dual deep crossover sweep", require_direct_gate_false=True
    )
    _require_locked_non_authority(doc, "reth dual deep crossover sweep")
    label = "reth_dual_deep_crossover_sweep"
    if doc.get("schema") != _DUAL_DEEP_CROSSOVER_SWEEP_SCHEMA:
        raise ValueError(f"{label}.schema must be {_DUAL_DEEP_CROSSOVER_SWEEP_SCHEMA!r}")
    if (
        doc.get("shadow_only") is not True
        or doc.get("unsigned_only") is not True
        or doc.get("raw_signed_tx_present") is not False
        or doc.get("broadcast_attempted") is not False
        or type(doc.get("rpc_cost_usd_micros")) is not int
        or doc.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock unsigned/shadow/zero-broadcast/USD-0")
    if not verify_dual_deep_2tx_crossover_sweep_report(doc):
        raise ValueError(f"{label} failed fail-closed dual-deep 2-tx crossover sweep verification")

    blk = doc["block_binding"]
    prov = doc["provenance"]
    params = doc["parameters"]
    rows = doc["per_surge_results"]
    summary = doc["crossover_summary"]
    safety = doc["safety_invariants"]
    surges = params["surge_sweep_eth_wei"]

    max_dual_2tx_gain_wei = max(int(row["dual_2tx_gain_vs_incumbent_wei"]) for row in rows)
    max_final_tx_bribe_share_bps = max(int(row["final_tx_bribe_share_bps"]) for row in rows)

    return {
        "available": True,
        "status": "verified",
        "schema": _DUAL_DEEP_CROSSOVER_SWEEP_SCHEMA,
        "report_sha256": str(doc["report_sha256"]),
        "source_file_sha256": source_file_sha256,
        "block_number": int(blk["block_number"]),
        "block_hash": str(blk["block_hash"]),
        "sweep_capture_mode": str(prov["sweep_capture_mode"]),
        "total_rpc_requests_used": int(prov["total_rpc_requests_used"]),
        "osaka_drill_invocations": int(prov["osaka_drill_invocations"]),
        "surge_count": int(params["surge_count"]),
        "min_surge_eth_wei": str(int(surges[0])),
        "max_surge_eth_wei": str(int(surges[-1])),
        "effective_base_fee_wei": str(int(blk["effective_base_fee_wei"])),
        "concentrate_bribe_on_final_tx": bool(params["concentrate_bribe_on_final_tx"]),
        "crossover_detected": bool(summary["crossover_detected"]),
        "highest_single_tx_surge_eth_wei": (
            None
            if summary["largest_single_tx_eth_wei"] is None
            else str(int(summary["largest_single_tx_eth_wei"]))
        ),
        "lowest_dual_2tx_surge_eth_wei": (
            None
            if summary["smallest_dual_2tx_eth_wei"] is None
            else str(int(summary["smallest_dual_2tx_eth_wei"]))
        ),
        "monotonic_crossover": bool(summary["monotonic_crossover"]),
        "max_dual_2tx_gain_wei": str(max_dual_2tx_gain_wei),
        "max_final_tx_bribe_share_bps": max_final_tx_bribe_share_bps,
        "osaka_parity_evaluated": bool(summary["osaka_parity_evaluated"]),
        "all_osaka_winner_agreed": (
            None
            if summary["all_surges_winner_agreed"] is None
            else bool(summary["all_surges_winner_agreed"])
        ),
        "max_osaka_drift_bps": (
            None
            if summary["max_observed_abs_diff_bps"] is None
            else int(summary["max_observed_abs_diff_bps"])
        ),
        "all_safety_invariants_passed": bool(safety["all_safety_invariants_passed"]),
        "rpc_cost_usd_micros": 0,
        "shadow_only": True,
        "unsigned_only": True,
        "raw_signed_tx_present": False,
        "broadcast_attempted": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _ingest_reth_tri_deep_curve_eval(path: Path) -> dict[str, Any]:
    doc, source_file_sha256 = _read_verified_reth_artifact_with_file_sha256(
        path, hash_key="report_sha256", label="reth tri deep curve eval"
    )
    _require_nested_non_authority(doc, "reth tri deep curve eval", require_direct_gate_false=True)
    _require_locked_non_authority(doc, "reth tri deep curve eval")
    label = "reth_tri_deep_curve_eval"
    if doc.get("schema") != _TRI_DEEP_CURVE_EVAL_SCHEMA:
        raise ValueError(f"{label}.schema must be {_TRI_DEEP_CURVE_EVAL_SCHEMA!r}")
    if (
        doc.get("shadow_only") is not True
        or doc.get("observation_only") is not True
        or type(doc.get("rpc_cost_usd_micros")) is not int
        or doc.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock shadow/observation-only/USD-0")
    if not verify_reth_tri_deep_curve_eval_report(doc):
        raise ValueError(f"{label} failed fail-closed tri-deep Curve eval verification")

    prov = doc["provenance"]
    verdict = doc["eip170_verdict"]
    summary = doc["summary"]

    return {
        "available": True,
        "status": "verified",
        "schema": _TRI_DEEP_CURVE_EVAL_SCHEMA,
        "report_sha256": str(doc["report_sha256"]),
        "eval_binding_sha256": str(prov["eval_binding_sha256"]),
        "source_file_sha256": source_file_sha256,
        "cl_probe_block_number": int(prov["cl_probe_block_number"]),
        "wsteth_pools_block_number": int(prov["wsteth_pools_block_number"]),
        "curve_venues_block_number": int(prov["curve_venues_block_number"]),
        "same_block_all_three": bool(prov["same_block_all_three"]),
        "block_drift_curve_vs_cl": int(prov["block_drift_curve_vs_cl"]),
        "target_curve_pool_key": str(prov["target_curve_pool_key"]),
        "total_cells": int(summary["total_cells"]),
        "incumbent_win_count": int(summary["incumbent_win_count"]),
        "candidate_b_win_count": int(summary["candidate_b_win_count"]),
        "candidate_c_win_count": int(summary["candidate_c_win_count"]),
        "none_profitable_count": int(summary["none_profitable_count"]),
        "cells_any_curve_beats_incumbent": int(summary["cells_any_curve_beats_incumbent"]),
        "max_best_curve_gain_vs_incumbent_wei": str(
            summary["max_best_curve_gain_vs_incumbent_wei"]
        ),
        "max_best_curve_gain_bps_of_incumbent": (
            None
            if summary["max_best_curve_gain_bps_of_incumbent"] is None
            else int(summary["max_best_curve_gain_bps_of_incumbent"])
        ),
        "max_shared_first_hop_marginal_slippage_wei": str(
            summary["max_shared_first_hop_marginal_slippage_wei"]
        ),
        "qualifying_max_c_unshared_potential_wei": str(
            verdict["qualifying_max_c_unshared_potential_wei"]
        ),
        "curve_adapter_contract_verdict": str(verdict["curve_adapter_contract_verdict"]),
        "eip170_executor_remaining_bytes": int(verdict["eip170_executor_remaining_bytes"]),
        "projected_post_adapter_margin_bytes": int(verdict["projected_post_adapter_margin_bytes"]),
        "rpc_cost_usd_micros": 0,
        "shadow_only": True,
        "observation_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _ingest_reth_fluid_wsteth_probe(path: Path) -> dict[str, Any]:
    doc, source_file_sha256 = _read_verified_reth_artifact_with_file_sha256(
        path, hash_key="report_sha256", label="reth fluid wsteth probe"
    )
    _require_nested_non_authority(doc, "reth fluid wsteth probe", require_direct_gate_false=True)
    _require_locked_non_authority(doc, "reth fluid wsteth probe")
    label = "reth_fluid_wsteth_probe"
    if doc.get("schema") != _FLUID_WSTETH_PROBE_SCHEMA:
        raise ValueError(f"{label}.schema must be {_FLUID_WSTETH_PROBE_SCHEMA!r}")
    if (
        doc.get("shadow_only") is not True
        or doc.get("observation_only") is not True
        or type(doc.get("rpc_cost_usd_micros")) is not int
        or doc.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock shadow/observation-only/USD-0")
    if not verify_reth_fluid_wsteth_probe_report(doc):
        raise ValueError(f"{label} failed fail-closed Fluid wstETH probe verification")

    prov = doc["provenance"]
    pool = doc["fluid_pool"]
    verdict = doc["first_hop_adapter_verdict"]
    summary = doc["summary"]

    return {
        "available": True,
        "status": "verified",
        "schema": _FLUID_WSTETH_PROBE_SCHEMA,
        "report_sha256": str(doc["report_sha256"]),
        "probe_binding_sha256": str(prov["probe_binding_sha256"]),
        "source_file_sha256": source_file_sha256,
        "block_number": int(prov["block_number"]),
        "block_hash": str(prov["block_hash"]),
        "capture_mode": str(prov["capture_mode"]),
        "el_requests_used": int(prov["el_requests_used"]),
        "pool_key": str(pool["pool_key"]),
        "pool_address": str(pool["address"]),
        "fee_pips": int(pool["fee_pips"]),
        "total_available_wsteth_wei": str(pool["total_available_wsteth_wei"]),
        "total_available_eth_wei": str(pool["total_available_eth_wei"]),
        "ladder_count": int(summary["ladder_count"]),
        "fluid_quotable_count": int(summary["fluid_quotable_count"]),
        "ekubo_baseline_available": bool(verdict["ekubo_baseline_available"]),
        "crossover_size_eth": (
            None if verdict["crossover_size_eth"] is None else int(verdict["crossover_size_eth"])
        ),
        "crossover_size_gross_eth": (
            None
            if verdict["crossover_size_gross_eth"] is None
            else int(verdict["crossover_size_gross_eth"])
        ),
        "ekubo_depth_cliff_sizes_eth": [int(s) for s in verdict["ekubo_depth_cliff_sizes_eth"]],
        "max_size_fluid_price_impact_vs_1eth_millibps": (
            None
            if summary["max_size_fluid_price_impact_vs_1eth_millibps"] is None
            else int(summary["max_size_fluid_price_impact_vs_1eth_millibps"])
        ),
        "first_hop_adapter_verdict": str(verdict["verdict"]),
        "eip170_executor_remaining_bytes": int(verdict["eip170_executor_remaining_bytes"]),
        "rpc_cost_usd_micros": 0,
        "shadow_only": True,
        "observation_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _ingest_reth_tri_deep_fluid_disjoint(path: Path) -> dict[str, Any]:
    doc, source_file_sha256 = _read_verified_reth_artifact_with_file_sha256(
        path, hash_key="report_sha256", label="reth tri deep fluid disjoint"
    )
    _require_nested_non_authority(
        doc, "reth tri deep fluid disjoint", require_direct_gate_false=True
    )
    _require_locked_non_authority(doc, "reth tri deep fluid disjoint")
    label = "reth_tri_deep_fluid_disjoint"
    if doc.get("schema") != _TRI_DEEP_FLUID_DISJOINT_SCHEMA:
        raise ValueError(f"{label}.schema must be {_TRI_DEEP_FLUID_DISJOINT_SCHEMA!r}")
    if (
        doc.get("shadow_only") is not True
        or doc.get("observation_only") is not True
        or type(doc.get("rpc_cost_usd_micros")) is not int
        or doc.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock shadow/observation-only/USD-0")
    if not verify_reth_tri_deep_fluid_disjoint_report(doc):
        raise ValueError(f"{label} failed fail-closed tri-deep Fluid disjoint verification")

    prov = doc["provenance"]
    arch_verdict = doc["eip170_architecture_verdict"]
    mono = arch_verdict["monolithic_executor"]
    comp = arch_verdict["companion_tx3_executor"]
    summary = doc["summary"]

    return {
        "available": True,
        "status": "verified",
        "schema": _TRI_DEEP_FLUID_DISJOINT_SCHEMA,
        "report_sha256": str(doc["report_sha256"]),
        "eval_binding_sha256": str(prov["eval_binding_sha256"]),
        "source_file_sha256": source_file_sha256,
        "capture_mode": str(prov["capture_mode"]),
        "rpc_requests_used": int(prov["rpc_requests_used"]),
        "cl_probe_block_number": int(prov["cl_probe_block_number"]),
        "same_block_all_four": bool(prov["same_block_all_four"]),
        "max_block_drift": int(prov["max_block_drift"]),
        "candidate_d_disjoint_pools_verified": bool(summary["candidate_d_disjoint_pools_verified"]),
        "candidate_d_unique_pool_count": int(summary["candidate_d_unique_pool_count"]),
        "candidate_d_shared_pool_count": int(summary["candidate_d_shared_pool_count"]),
        "total_cells": int(summary["total_cells"]),
        "incumbent_win_count": int(summary["incumbent_win_count"]),
        "candidate_b_win_count": int(summary["candidate_b_win_count"]),
        "candidate_c_win_count": int(summary["candidate_c_win_count"]),
        "candidate_d_win_count": int(summary["candidate_d_win_count"]),
        "none_profitable_count": int(summary["none_profitable_count"]),
        "cells_candidate_d_beats_incumbent": int(summary["cells_candidate_d_beats_incumbent"]),
        "cells_candidate_d_beats_candidate_c": int(summary["cells_candidate_d_beats_candidate_c"]),
        "max_candidate_d_gain_vs_incumbent_wei": str(
            summary["max_candidate_d_gain_vs_incumbent_wei"]
        ),
        "max_candidate_d_gain_vs_incumbent_bps": (
            None
            if summary["max_candidate_d_gain_vs_incumbent_bps"] is None
            else int(summary["max_candidate_d_gain_vs_incumbent_bps"])
        ),
        "max_candidate_d_gain_vs_candidate_c_wei": str(
            summary["max_candidate_d_gain_vs_candidate_c_wei"]
        ),
        "max_shared_first_hop_slippage_wei": str(summary["max_shared_first_hop_slippage_wei"]),
        "eip170_architecture_verdict": str(summary["eip170_architecture_verdict"]),
        "monolithic_post_margin_bytes": int(mono["monolithic_post_margin_bytes"]),
        "companion_post_margin_bytes": int(comp["companion_post_margin_bytes"]),
        "rpc_cost_usd_micros": 0,
        "shadow_only": True,
        "observation_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _ingest_reth_tri_deep_3tx_shadow_bundle(path: Path) -> dict[str, Any]:
    doc, source_file_sha256 = _read_verified_reth_artifact_with_file_sha256(
        path, hash_key="report_sha256", label="reth tri deep 3tx shadow bundle"
    )
    _require_nested_non_authority(
        doc, "reth tri deep 3tx shadow bundle", require_direct_gate_false=True
    )
    _require_locked_non_authority(doc, "reth tri deep 3tx shadow bundle")
    label = "reth_tri_deep_3tx_shadow_bundle"
    if doc.get("schema") != _TRI_DEEP_3TX_SHADOW_BUNDLE_SCHEMA:
        raise ValueError(f"{label}.schema must be {_TRI_DEEP_3TX_SHADOW_BUNDLE_SCHEMA!r}")
    if (
        doc.get("shadow_only") is not True
        or doc.get("observation_only") is not True
        or doc.get("unsigned_only") is not True
        or doc.get("raw_signed_tx_present") is not False
        or doc.get("broadcast_attempted") is not False
        or type(doc.get("rpc_cost_usd_micros")) is not int
        or doc.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(
            f"{label} safety flags must lock shadow/observation/unsigned-only/no-broadcast/USD-0"
        )
    if not verify_tri_deep_3tx_shadow_bundle_report(doc):
        raise ValueError(f"{label} failed fail-closed 3-tx PBS shadow bundle verification")

    spec = doc["pbs_bundle_spec"]
    summary = doc["summary"]
    fluid_gain = summary["fluid_disjoint_net_gain_vs_shared_wei"]

    return {
        "available": True,
        "status": "verified",
        "schema": _TRI_DEEP_3TX_SHADOW_BUNDLE_SCHEMA,
        "report_sha256": str(doc["report_sha256"]),
        "spec_sha256": str(spec["spec_sha256"]),
        "source_file_sha256": source_file_sha256,
        "architecture_mode": str(summary["architecture_mode"]),
        "bribe_policy": str(summary["bribe_policy"]),
        "builder_count": int(summary["builder_count"]),
        "tx_count": int(summary["tx_count"]),
        "all_legs_pool_disjoint": bool(summary["all_legs_pool_disjoint"]),
        "unique_pool_count": int(summary["unique_pool_count"]),
        "pool_overlap_count": int(summary["pool_overlap_count"]),
        "self_bid_collisions_admitted": int(summary["self_bid_collisions_admitted"]),
        "sequential_depletion_accounted": bool(summary["sequential_depletion_accounted"]),
        "combined_net_before_bribe_wei": str(summary["combined_net_before_bribe_wei"]),
        "total_policy_bribe_wei": str(summary["total_policy_bribe_wei"]),
        "combined_net_profit_after_bribe_wei": str(summary["combined_net_profit_after_bribe_wei"]),
        "final_tx3_bribe_share_bps": int(summary["final_tx3_bribe_share_bps"]),
        "bribe_concentration_lift_bps": int(summary["bribe_concentration_lift_bps"]),
        "fluid_disjoint_net_gain_vs_shared_wei": (None if fluid_gain is None else str(fluid_gain)),
        "total_gas_used": int(summary["total_gas_used"]),
        "rpc_cost_usd_micros": 0,
        "shadow_only": True,
        "observation_only": True,
        "unsigned_only": True,
        "raw_signed_tx_present": False,
        "broadcast_attempted": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _ingest_reth_tri_deep_fluid_monitor(path: Path) -> dict[str, Any]:
    doc, source_file_sha256 = _read_verified_reth_artifact_with_file_sha256(
        path, hash_key="report_sha256", label="reth tri deep fluid monitor"
    )
    _require_nested_non_authority(
        doc, "reth tri deep fluid monitor", require_direct_gate_false=True
    )
    _require_locked_non_authority(doc, "reth tri deep fluid monitor")
    label = "reth_tri_deep_fluid_monitor"
    if doc.get("schema") != _TRI_DEEP_FLUID_MONITOR_SCHEMA:
        raise ValueError(f"{label}.schema must be {_TRI_DEEP_FLUID_MONITOR_SCHEMA!r}")
    if (
        doc.get("shadow_only") is not True
        or doc.get("observation_only") is not True
        or type(doc.get("rpc_cost_usd_micros")) is not int
        or doc.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock shadow/observation-only/USD-0")
    if not verify_reth_tri_deep_fluid_monitor_report(doc):
        raise ValueError(f"{label} failed fail-closed tri-deep Fluid monitor verification")

    prov = doc["provenance"]
    win = doc["window_summary"]
    dist = doc["depth_and_regime_distributions"]
    vb_sb = doc["verdict_breakdown"]["same_block_only"]
    safety = doc["safety_invariants"]

    return {
        "available": True,
        "status": "verified",
        "schema": _TRI_DEEP_FLUID_MONITOR_SCHEMA,
        "report_sha256": str(doc["report_sha256"]),
        "monitor_binding_sha256": str(prov["monitor_binding_sha256"]),
        "source_file_sha256": source_file_sha256,
        "monitor_capture_mode": str(prov["monitor_capture_mode"]),
        "total_monitor_rpc_requests_used": int(prov["total_monitor_rpc_requests_used"]),
        "sample_count": int(win["sample_count"]),
        "same_block_sample_count": int(win["same_block_sample_count"]),
        "cross_block_sample_count": int(win["cross_block_sample_count"]),
        "first_block_number": int(win["first_block_number"]),
        "last_block_number": int(win["last_block_number"]),
        "block_span": int(win["block_span"]),
        "max_observed_block_drift": int(win["max_observed_block_drift"]),
        "rolling_architecture_recommendation": str(win["rolling_architecture_recommendation"]),
        "monolithic_curve_only_same_block_count": int(
            vb_sb["monolithic_curve_only_without_fluid_count"]
        ),
        "monolithic_curve_only_same_block_rate_bps": int(
            vb_sb["monolithic_curve_only_without_fluid_rate_bps"]
        ),
        "companion_tx3_same_block_count": int(
            vb_sb["evaluate_companion_tx3_fluid_curve_executor_count"]
        ),
        "companion_tx3_same_block_rate_bps": int(
            vb_sb["evaluate_companion_tx3_fluid_curve_executor_rate_bps"]
        ),
        "ekubo_hit_tick_cap_same_block_count": int(vb_sb["ekubo_hit_tick_cap_count"]),
        "ekubo_hit_tick_cap_same_block_rate_bps": int(vb_sb["ekubo_hit_tick_cap_rate_bps"]),
        "samples_candidate_d_beats_c_count": int(dist["samples_candidate_d_beats_c_count"]),
        "samples_candidate_d_beats_c_rate_bps": int(dist["samples_candidate_d_beats_c_rate_bps"]),
        "ekubo_capacity_median_wsteth_wei": str(
            dist["ekubo_eth_wsteth_capacity_median_wsteth_wei"]
        ),
        "fluid_available_median_wsteth_wei": str(dist["fluid_available_median_wsteth_wei"]),
        "curve_reth_reserve_median_wei": str(dist["curve_reth_reserve_median_wei"]),
        "candidate_c_gain_median_wei": str(dist["candidate_c_gain_median_wei"]),
        "candidate_d_gain_median_wei": str(dist["candidate_d_gain_median_wei"]),
        "candidate_d_vs_c_gain_median_wei": str(dist["candidate_d_vs_c_gain_median_wei"]),
        "all_same_block_all_four": bool(safety["all_same_block_all_four"]),
        "rpc_cost_usd_micros": 0,
        "shadow_only": True,
        "observation_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _ingest_reth_curve_osaka_gas_drill(path: Path) -> dict[str, Any]:
    doc, source_file_sha256 = _read_verified_reth_artifact_with_file_sha256(
        path, hash_key="report_sha256", label="reth curve osaka gas drill"
    )
    _require_nested_non_authority(doc, "reth curve osaka gas drill", require_direct_gate_false=True)
    _require_locked_non_authority(doc, "reth curve osaka gas drill")
    label = "reth_curve_osaka_gas_drill"
    if doc.get("schema") != _CURVE_OSAKA_DRILL_SCHEMA:
        raise ValueError(f"{label}.schema must be {_CURVE_OSAKA_DRILL_SCHEMA!r}")
    if (
        doc.get("shadow_only") is not True
        or doc.get("observation_only") is not True
        or doc.get("local_fork_only") is not True
        or type(doc.get("rpc_cost_usd_micros")) is not int
        or doc.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock shadow/observation/local-fork-only/USD-0")
    if not verify_reth_curve_osaka_drill_report(doc):
        raise ValueError(f"{label} failed fail-closed Curve Osaka gas drill verification")

    prov = doc["provenance"]
    params = doc["parameters"]
    summary = doc["summary"]

    return {
        "available": True,
        "status": "verified",
        "schema": _CURVE_OSAKA_DRILL_SCHEMA,
        "report_sha256": str(doc["report_sha256"]),
        "source_file_sha256": source_file_sha256,
        "capture_mode": str(prov["capture_mode"]),
        "fork_block_number": int(prov["fork_block_number"]),
        "fork_block_hash": str(prov["fork_block_hash"]),
        "hardfork": str(prov["hardfork"]),
        "size_count": int(summary["total_size_count"]),
        "executed_size_count": int(summary["executed_size_count"]),
        "failed_size_count": int(summary["failed_size_count"]),
        "all_sizes_executed": bool(summary["all_sizes_executed"]),
        "all_exact_0wei_parity": bool(summary["all_exact_0wei_parity"]),
        "all_within_1bps_parity": bool(summary["all_within_1bps_parity"]),
        "all_burn_eth_parity_0wei": bool(summary["all_burn_eth_parity_0wei"]),
        "all_probe_get_dy_match_0wei": (
            None
            if summary["all_probe_get_dy_match_0wei"] is None
            else bool(summary["all_probe_get_dy_match_0wei"])
        ),
        "all_offline_lower_bound_conservative": (
            None
            if summary["all_offline_lower_bound_conservative"] is None
            else bool(summary["all_offline_lower_bound_conservative"])
        ),
        "max_abs_evm_vs_get_dy_drift_wei": str(summary["max_abs_evm_vs_get_dy_drift_wei"]),
        "max_evm_vs_get_dy_drift_bps": int(summary["max_evm_vs_get_dy_drift_bps"]),
        "median_curve_exchange_gas": int(summary["median_curve_exchange_gas"]),
        "max_curve_exchange_gas": int(summary["max_curve_exchange_gas"]),
        "median_reth_burn_gas": int(summary["median_reth_burn_gas"]),
        "ekubo_first_hop_overhead_gas": int(params["ekubo_first_hop_overhead_gas"]),
        "median_calibrated_curve_tx_total_gas": int(
            summary["median_calibrated_curve_tx_total_gas"]
        ),
        "max_calibrated_curve_tx_total_gas": int(summary["max_calibrated_curve_tx_total_gas"]),
        "conservative_baseline_gas": int(params["conservative_curve_wsteth_tx_base_gas"]),
        "recommended_calibrated_curve_tx_base_gas": int(
            summary["recommended_calibrated_curve_tx_base_gas"]
        ),
        "gas_calibration_verdict": str(summary["gas_calibration_verdict"]),
        "delta_vs_470k_gas": int(summary["recommended_gas_delta_vs_470k"]),
        "rpc_cost_usd_micros": 0,
        "shadow_only": True,
        "observation_only": True,
        "local_fork_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _ingest_reth_curve_adapter_eip170_audit(path: Path) -> dict[str, Any]:
    doc, source_file_sha256 = _read_verified_reth_artifact_with_file_sha256(
        path, hash_key="report_sha256", label="reth curve adapter eip170 audit"
    )
    _require_nested_non_authority(
        doc, "reth curve adapter eip170 audit", require_direct_gate_false=True
    )
    _require_locked_non_authority(doc, "reth curve adapter eip170 audit")
    label = "reth_curve_adapter_eip170_audit"
    if doc.get("schema") != _CURVE_ADAPTER_EIP170_AUDIT_SCHEMA:
        raise ValueError(f"{label}.schema must be {_CURVE_ADAPTER_EIP170_AUDIT_SCHEMA!r}")
    if (
        doc.get("shadow_only") is not True
        or doc.get("observation_only") is not True
        or doc.get("contract_modified") is not False
        or type(doc.get("rpc_requests_used")) is not int
        or doc.get("rpc_requests_used") != 0
        or type(doc.get("rpc_cost_usd_micros")) is not int
        or doc.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(
            f"{label} safety flags must lock shadow/observation-only/contract_modified=false/0-RPC"
        )
    if not verify_reth_curve_adapter_eip170_audit_report(doc):
        raise ValueError(f"{label} failed fail-closed Curve EIP-170 audit verification")

    bm = doc["bytecode_measurement"]
    budget = doc["eip170_bytecode_budget"]
    codec = doc["packed_calldata_codec"]
    sv = codec["sample_vector"]
    mg = doc["monitor_gate"]
    rd = doc["readiness_decision"]
    safety = doc["safety_invariants"]

    return {
        "available": True,
        "status": "verified",
        "schema": _CURVE_ADAPTER_EIP170_AUDIT_SCHEMA,
        "report_sha256": str(doc["report_sha256"]),
        "source_file_sha256": source_file_sha256,
        "runtime_bytecode_bytes": int(bm["runtime_bytecode_bytes"]),
        "eip170_limit_bytes": int(bm["eip170_limit_bytes"]),
        "remaining_eip170_margin_bytes": int(bm["remaining_eip170_margin_bytes"]),
        "within_eip170_limit": bool(bm["within_eip170_limit"]),
        "creation_bytecode_bytes": int(bm["creation_bytecode_bytes"]),
        "eip3860_initcode_limit_bytes": int(bm["eip3860_initcode_limit_bytes"]),
        "remaining_eip3860_margin_bytes": int(bm["remaining_eip3860_margin_bytes"]),
        "within_eip3860_limit": bool(bm["within_eip3860_limit"]),
        "runtime_bytecode_keccak256": str(bm["runtime_bytecode_keccak256"]),
        "estimated_curve_adapter_bytes": int(budget["estimated_curve_adapter_bytes"]),
        "safe_margin_floor_bytes": int(budget["safe_margin_floor_bytes"]),
        "projected_runtime_bytes": int(budget["projected_runtime_bytes"]),
        "projected_remaining_margin_bytes": int(budget["projected_remaining_margin_bytes"]),
        "fits_within_eip170_safely": bool(budget["fits_within_eip170_safely"]),
        "selector_hex": str(codec["selector_hex"]),
        "packed_calldata_bytes": int(codec["packed_calldata_bytes"]),
        "calldata_bytes_saved_vs_standard_abi": int(codec["calldata_bytes_saved_vs_standard_abi"]),
        "selector_non_collision_verified": bool(codec["selector_non_collision_verified"]),
        "eip2028_calldata_gas": int(sv["eip2028_calldata_gas"]),
        "eip7623_calldata_floor_gas": int(sv["eip7623_calldata_floor_gas"]),
        "monitor_provided": bool(mg["monitor_provided"]),
        "monitor_verified": bool(mg["monitor_verified"]),
        "monitor_report_sha256": (
            None if mg["monitor_report_sha256"] is None else str(mg["monitor_report_sha256"])
        ),
        "contract_prototype_readiness": str(rd["contract_prototype_readiness"]),
        "readiness_reason": str(rd["readiness_reason"]),
        "safety_invariants_all_passed": all(val is True for val in safety.values()),
        "contract_modified": False,
        "rpc_requests_used": 0,
        "rpc_cost_usd_micros": 0,
        "shadow_only": True,
        "observation_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def run_radar(
    *,
    mode: str,
    out_dir: Path,
    ssh_host: str = "aleph",
    eqn_channel: str = "all",
    eqn_limit: int = 20,
    now_ms: int | None = None,
    bench_iters: int = 50,
    base_rpc_url: str = DEFAULT_BASE_RPC_URL,
    bridge: FastpathBridge | None = None,
    eqn_client: EqnClient | None = None,
    base_time_transport: Callable[[str, bytes, float], bytes] | None = None,
    uniswapx_client: UniswapXOrderbookClient | None = None,
    reth_dashboard_json: Path | None = None,
    reth_direct_replay_json: Path | None = None,
    reth_split_backtest_json: Path | None = None,
    reth_minipool_oracle_json: Path | None = None,
    reth_wsteth_forward_json: Path | None = None,
    reth_route_arbiter_json: Path | None = None,
    opportunity_lifecycle_json: Path | None = None,
    reth_campaign_attribution_json: Path | None = None,
    reth_campaign_closeout_json: Path | None = None,
    reth_inflow_backtest_json: Path | None = None,
    reth_deposit_probe_json: Path | None = None,
    reth_minipool_scan_json: Path | None = None,
    reth_eip4895_probe_json: Path | None = None,
    reth_inflow_taxonomy_json: Path | None = None,
    reth_saturn_scan_json: Path | None = None,
    reth_whale_exit_split_json: Path | None = None,
    reth_saturn_exit_unlocks_json: Path | None = None,
    reth_whale_osaka_drill_json: Path | None = None,
    reth_beacon_countdown_json: Path | None = None,
    reth_dual_deep_whale_json: Path | None = None,
    reth_dual_deep_2tx_drill_json: Path | None = None,
    reth_wsteth_pools_snapshot_json: Path | None = None,
    reth_saturn_unlock_calendar_json: Path | None = None,
    reth_dual_deep_multiblock_json: Path | None = None,
    reth_dual_deep_shadow_bundle_json: Path | None = None,
    reth_dual_deep_shadow_monitor_json: Path | None = None,
    reth_saturn_unlock_watcher_json: Path | None = None,
    reth_saturn_el_balance_watch_json: Path | None = None,
    reth_saturn_joint_watch_json: Path | None = None,
    reth_live_deposit_regime_json: Path | None = None,
    reth_burnable_collateral_regime_json: Path | None = None,
    reth_saturn_exit_settlement_forecast_json: Path | None = None,
    reth_curve_venues_probe_json: Path | None = None,
    reth_dual_deep_crossover_sweep_json: Path | None = None,
    reth_tri_deep_curve_eval_json: Path | None = None,
    reth_fluid_wsteth_probe_json: Path | None = None,
    reth_tri_deep_fluid_disjoint_json: Path | None = None,
    reth_tri_deep_3tx_shadow_bundle_json: Path | None = None,
    reth_tri_deep_fluid_monitor_json: Path | None = None,
    reth_curve_osaka_gas_drill_json: Path | None = None,
    reth_curve_adapter_eip170_audit_json: Path | None = None,
) -> dict[str, Any]:
    """Run all Oasis-Agent subsystems into an immutable read-only/shadow directory."""
    if mode not in {"synthetic", "public-shadow"}:
        raise ValueError(f"unsupported mode: {mode!r}")
    if out_dir.is_symlink():
        raise ValueError(f"refusing symlink output directory: {out_dir}")
    out_dir.mkdir(parents=True, exist_ok=True)
    for fname in ("radar_report.json", "evidence_manifest.json", "aleph_shm_v12_probe.bin"):
        if (out_dir / fname).exists():
            raise FileExistsError(f"refusing to overwrite existing output file: {fname}")

    obs_ms = int(time.time() * 1000) if now_ms is None else now_ms
    if type(obs_ms) is not int or obs_ms <= 0:
        raise ValueError("now_ms must be a positive integer")

    # Verify optional offline rETH research artifacts fail-closed before running engines.
    reth_burn_report = _ingest_reth_burn_research(
        dashboard_json=reth_dashboard_json,
        direct_replay_json=reth_direct_replay_json,
        split_backtest_json=reth_split_backtest_json,
    )
    reth_minipool_oracle_report = (
        _ingest_reth_minipool_oracle(reth_minipool_oracle_json)
        if reth_minipool_oracle_json is not None
        else None
    )
    reth_wsteth_forward_report = (
        _ingest_reth_wsteth_forward(reth_wsteth_forward_json)
        if reth_wsteth_forward_json is not None
        else None
    )
    reth_route_arbiter_report = (
        _ingest_reth_route_arbiter(reth_route_arbiter_json)
        if reth_route_arbiter_json is not None
        else None
    )
    opportunity_lifecycle_report = (
        _ingest_opportunity_lifecycle(opportunity_lifecycle_json)
        if opportunity_lifecycle_json is not None
        else None
    )
    reth_campaign_attribution_report = (
        _ingest_reth_campaign_attribution(reth_campaign_attribution_json)
        if reth_campaign_attribution_json is not None
        else None
    )
    reth_campaign_closeout_report = (
        _ingest_reth_campaign_closeout(reth_campaign_closeout_json)
        if reth_campaign_closeout_json is not None
        else None
    )
    reth_inflow_backtest_report = (
        _ingest_reth_inflow_backtest(reth_inflow_backtest_json)
        if reth_inflow_backtest_json is not None
        else None
    )
    reth_deposit_probe_report = (
        _ingest_reth_deposit_probe(reth_deposit_probe_json)
        if reth_deposit_probe_json is not None
        else None
    )
    reth_minipool_scan_report = (
        _ingest_reth_minipool_scan(reth_minipool_scan_json)
        if reth_minipool_scan_json is not None
        else None
    )
    reth_eip4895_probe_report = (
        _ingest_reth_eip4895_probe(reth_eip4895_probe_json)
        if reth_eip4895_probe_json is not None
        else None
    )
    reth_inflow_taxonomy_report = (
        _ingest_reth_inflow_taxonomy(reth_inflow_taxonomy_json)
        if reth_inflow_taxonomy_json is not None
        else None
    )
    reth_saturn_scan_report = (
        _ingest_reth_saturn_scan(reth_saturn_scan_json)
        if reth_saturn_scan_json is not None
        else None
    )
    reth_whale_exit_split_report = (
        _ingest_reth_whale_exit_split(reth_whale_exit_split_json)
        if reth_whale_exit_split_json is not None
        else None
    )
    reth_saturn_exit_unlocks_report = (
        _ingest_reth_saturn_exit_unlocks(reth_saturn_exit_unlocks_json)
        if reth_saturn_exit_unlocks_json is not None
        else None
    )
    reth_whale_osaka_drill_report = (
        _ingest_reth_whale_osaka_drill(reth_whale_osaka_drill_json)
        if reth_whale_osaka_drill_json is not None
        else None
    )
    reth_beacon_countdown_report = (
        _ingest_reth_beacon_countdown(reth_beacon_countdown_json)
        if reth_beacon_countdown_json is not None
        else None
    )
    reth_dual_deep_whale_report = (
        _ingest_reth_dual_deep_whale(reth_dual_deep_whale_json)
        if reth_dual_deep_whale_json is not None
        else None
    )
    reth_dual_deep_2tx_drill_report = (
        _ingest_reth_dual_deep_2tx_drill(reth_dual_deep_2tx_drill_json)
        if reth_dual_deep_2tx_drill_json is not None
        else None
    )
    reth_wsteth_pools_snapshot_report = (
        _ingest_reth_wsteth_pools_snapshot(reth_wsteth_pools_snapshot_json)
        if reth_wsteth_pools_snapshot_json is not None
        else None
    )
    reth_saturn_unlock_calendar_report = (
        _ingest_reth_saturn_unlock_calendar(reth_saturn_unlock_calendar_json)
        if reth_saturn_unlock_calendar_json is not None
        else None
    )
    reth_dual_deep_multiblock_report = (
        _ingest_reth_dual_deep_multiblock(reth_dual_deep_multiblock_json)
        if reth_dual_deep_multiblock_json is not None
        else None
    )
    reth_dual_deep_shadow_bundle_report = (
        _ingest_reth_dual_deep_shadow_bundle(reth_dual_deep_shadow_bundle_json)
        if reth_dual_deep_shadow_bundle_json is not None
        else None
    )
    reth_dual_deep_shadow_monitor_report = (
        _ingest_reth_dual_deep_shadow_monitor(reth_dual_deep_shadow_monitor_json)
        if reth_dual_deep_shadow_monitor_json is not None
        else None
    )
    reth_saturn_unlock_watcher_report = (
        _ingest_reth_saturn_unlock_watcher(reth_saturn_unlock_watcher_json)
        if reth_saturn_unlock_watcher_json is not None
        else None
    )
    reth_saturn_el_balance_watch_report = (
        _ingest_reth_saturn_el_balance_watch(reth_saturn_el_balance_watch_json)
        if reth_saturn_el_balance_watch_json is not None
        else None
    )
    reth_saturn_joint_watch_report = (
        _ingest_reth_saturn_joint_watch(reth_saturn_joint_watch_json)
        if reth_saturn_joint_watch_json is not None
        else None
    )
    reth_live_deposit_regime_report = (
        _ingest_reth_live_deposit_regime(reth_live_deposit_regime_json)
        if reth_live_deposit_regime_json is not None
        else None
    )
    reth_burnable_collateral_regime_report = (
        _ingest_reth_burnable_collateral_regime(reth_burnable_collateral_regime_json)
        if reth_burnable_collateral_regime_json is not None
        else None
    )
    reth_saturn_exit_settlement_forecast_report = (
        _ingest_reth_saturn_exit_settlement_forecast(reth_saturn_exit_settlement_forecast_json)
        if reth_saturn_exit_settlement_forecast_json is not None
        else None
    )
    reth_curve_venues_probe_report = (
        _ingest_reth_curve_venues_probe(reth_curve_venues_probe_json)
        if reth_curve_venues_probe_json is not None
        else None
    )
    reth_dual_deep_crossover_sweep_report = (
        _ingest_reth_dual_deep_crossover_sweep(reth_dual_deep_crossover_sweep_json)
        if reth_dual_deep_crossover_sweep_json is not None
        else None
    )
    reth_tri_deep_curve_eval_report = (
        _ingest_reth_tri_deep_curve_eval(reth_tri_deep_curve_eval_json)
        if reth_tri_deep_curve_eval_json is not None
        else None
    )
    reth_fluid_wsteth_probe_report = (
        _ingest_reth_fluid_wsteth_probe(reth_fluid_wsteth_probe_json)
        if reth_fluid_wsteth_probe_json is not None
        else None
    )
    reth_tri_deep_fluid_disjoint_report = (
        _ingest_reth_tri_deep_fluid_disjoint(reth_tri_deep_fluid_disjoint_json)
        if reth_tri_deep_fluid_disjoint_json is not None
        else None
    )
    reth_tri_deep_3tx_shadow_bundle_report = (
        _ingest_reth_tri_deep_3tx_shadow_bundle(reth_tri_deep_3tx_shadow_bundle_json)
        if reth_tri_deep_3tx_shadow_bundle_json is not None
        else None
    )
    reth_tri_deep_fluid_monitor_report = (
        _ingest_reth_tri_deep_fluid_monitor(reth_tri_deep_fluid_monitor_json)
        if reth_tri_deep_fluid_monitor_json is not None
        else None
    )
    reth_curve_osaka_gas_drill_report = (
        _ingest_reth_curve_osaka_gas_drill(reth_curve_osaka_gas_drill_json)
        if reth_curve_osaka_gas_drill_json is not None
        else None
    )
    reth_curve_adapter_eip170_audit_report = (
        _ingest_reth_curve_adapter_eip170_audit(reth_curve_adapter_eip170_audit_json)
        if reth_curve_adapter_eip170_audit_json is not None
        else None
    )

    rust_report = _run_rust_and_executor_engine(
        bench_iters=bench_iters, now_ms=obs_ms, bridge=bridge
    )
    evm_sync_liq_report = _run_evm_sync_and_liquidation_engine(now_ms=obs_ms, bridge=bridge)
    base_time_report = _run_base_time_predeploy_engine(
        mode=mode,
        now_ms=obs_ms,
        base_rpc_url=base_rpc_url,
        transport=base_time_transport,
    )
    eqn_report, eqn_raw_bytes = _run_eqn_and_launchpad_engine(
        mode=mode,
        now_ms=obs_ms,
        eqn_channel=eqn_channel,
        eqn_limit=eqn_limit,
        eqn_client=eqn_client,
    )
    intent_report = _run_uniswapx_intent_engine(
        mode=mode,
        now_ms=obs_ms,
        uniswapx_client=uniswapx_client,
    )
    cross_venue_report = _run_cross_venue_and_aleph_engine(
        mode=mode,
        out_dir=out_dir,
        now_ms=obs_ms,
        ssh_host=ssh_host,
        bridge=bridge,
    )
    portfolio_report = _run_stage7_portfolio_allocator_engine()

    if eqn_raw_bytes is not None and not (out_dir / "eqn_snapshot.json").exists():
        _write_new(out_dir / "eqn_snapshot.json", eqn_raw_bytes)

    report: dict[str, Any] = {
        "schema_version": RADAR_SCHEMA_VERSION,
        "mode": mode,
        "observed_at_ms": obs_ms,
        "execution_eligible": False,
        "rust_fastpath_and_atomic_executor": rust_report,
        "evm_log_state_sync_and_liquidation": evm_sync_liq_report,
        "base_time_predeploy_verification": base_time_report,
        "eqn_intelligence_and_launchpad_gate": eqn_report,
        "uniswapx_dutch_v3_intent_shadow": intent_report,
        "aleph_cross_venue_and_saga": cross_venue_report,
        "stage7_portfolio_allocator": portfolio_report,
    }
    if reth_burn_report is not None:
        report["reth_burn_research"] = reth_burn_report
    if reth_minipool_oracle_report is not None:
        report["reth_minipool_oracle"] = reth_minipool_oracle_report
    if reth_wsteth_forward_report is not None:
        report["reth_wsteth_forward"] = reth_wsteth_forward_report
    if reth_route_arbiter_report is not None:
        report["reth_route_arbiter"] = reth_route_arbiter_report
    if opportunity_lifecycle_report is not None:
        report["opportunity_lifecycle"] = opportunity_lifecycle_report
    if reth_campaign_attribution_report is not None:
        report["reth_campaign_attribution"] = reth_campaign_attribution_report
    if reth_campaign_closeout_report is not None:
        report["reth_campaign_closeout"] = reth_campaign_closeout_report
    if reth_inflow_backtest_report is not None:
        report["reth_inflow_backtest"] = reth_inflow_backtest_report
    if reth_deposit_probe_report is not None:
        report["reth_deposit_probe"] = reth_deposit_probe_report
    if reth_minipool_scan_report is not None:
        report["reth_minipool_scan"] = reth_minipool_scan_report
    if reth_eip4895_probe_report is not None:
        report["reth_eip4895_probe"] = reth_eip4895_probe_report
    if reth_inflow_taxonomy_report is not None:
        report["reth_inflow_taxonomy"] = reth_inflow_taxonomy_report
    if reth_saturn_scan_report is not None:
        report["reth_saturn_scan"] = reth_saturn_scan_report
    if reth_whale_exit_split_report is not None:
        report["reth_whale_exit_split"] = reth_whale_exit_split_report
    if reth_saturn_exit_unlocks_report is not None:
        report["reth_saturn_exit_unlocks"] = reth_saturn_exit_unlocks_report
    if reth_whale_osaka_drill_report is not None:
        report["reth_whale_osaka_drill"] = reth_whale_osaka_drill_report
    if reth_beacon_countdown_report is not None:
        report["reth_beacon_countdown"] = reth_beacon_countdown_report
    if reth_dual_deep_whale_report is not None:
        report["reth_dual_deep_whale"] = reth_dual_deep_whale_report
    if reth_dual_deep_2tx_drill_report is not None:
        report["reth_dual_deep_2tx_drill"] = reth_dual_deep_2tx_drill_report
    if reth_wsteth_pools_snapshot_report is not None:
        report["reth_wsteth_pools_snapshot"] = reth_wsteth_pools_snapshot_report
    if reth_saturn_unlock_calendar_report is not None:
        report["reth_saturn_unlock_calendar"] = reth_saturn_unlock_calendar_report
    if reth_dual_deep_multiblock_report is not None:
        report["reth_dual_deep_multiblock"] = reth_dual_deep_multiblock_report
    if reth_dual_deep_shadow_bundle_report is not None:
        report["reth_dual_deep_shadow_bundle"] = reth_dual_deep_shadow_bundle_report
    if reth_dual_deep_shadow_monitor_report is not None:
        report["reth_dual_deep_shadow_monitor"] = reth_dual_deep_shadow_monitor_report
    if reth_saturn_unlock_watcher_report is not None:
        report["reth_saturn_unlock_watcher"] = reth_saturn_unlock_watcher_report
    if reth_saturn_el_balance_watch_report is not None:
        report["reth_saturn_el_balance_watch"] = reth_saturn_el_balance_watch_report
    if reth_saturn_joint_watch_report is not None:
        report["reth_saturn_joint_watch"] = reth_saturn_joint_watch_report
    if reth_live_deposit_regime_report is not None:
        report["reth_live_deposit_regime"] = reth_live_deposit_regime_report
    if reth_burnable_collateral_regime_report is not None:
        report["reth_burnable_collateral_regime"] = reth_burnable_collateral_regime_report
    if reth_saturn_exit_settlement_forecast_report is not None:
        report["reth_saturn_exit_settlement_forecast"] = reth_saturn_exit_settlement_forecast_report
    if reth_curve_venues_probe_report is not None:
        report["reth_curve_venues_probe"] = reth_curve_venues_probe_report
    if reth_dual_deep_crossover_sweep_report is not None:
        report["reth_dual_deep_crossover_sweep"] = reth_dual_deep_crossover_sweep_report
    if reth_tri_deep_curve_eval_report is not None:
        report["reth_tri_deep_curve_eval"] = reth_tri_deep_curve_eval_report
    if reth_fluid_wsteth_probe_report is not None:
        report["reth_fluid_wsteth_probe"] = reth_fluid_wsteth_probe_report
    if reth_tri_deep_fluid_disjoint_report is not None:
        report["reth_tri_deep_fluid_disjoint"] = reth_tri_deep_fluid_disjoint_report
    if reth_tri_deep_3tx_shadow_bundle_report is not None:
        report["reth_tri_deep_3tx_shadow_bundle"] = reth_tri_deep_3tx_shadow_bundle_report
    if reth_tri_deep_fluid_monitor_report is not None:
        report["reth_tri_deep_fluid_monitor"] = reth_tri_deep_fluid_monitor_report
    if reth_curve_osaka_gas_drill_report is not None:
        report["reth_curve_osaka_gas_drill"] = reth_curve_osaka_gas_drill_report
    if reth_curve_adapter_eip170_audit_report is not None:
        report["reth_curve_adapter_eip170_audit"] = reth_curve_adapter_eip170_audit_report
    report_bytes = canonical_json(report) + b"\n"
    report_sha256 = sha256_hex(report_bytes)
    _write_new(out_dir / "radar_report.json", report_bytes)

    manifest: dict[str, Any] = {
        "schema_version": "oasis-opportunity-radar-manifest-v1",
        "mode": mode,
        "observed_at_ms": obs_ms,
        "execution_eligible": False,
        "radar_report_sha256": report_sha256,
        "aleph_shm_probe_sha256": cross_venue_report["aleph_shm_v12"]["file_sha256"],
        "eqn_raw_sha256": eqn_report["eqn_news"]["raw_sha256"],
        "base_time_batch_response_sha256": base_time_report["batch_response_sha256"],
        "portfolio_allocation_sha256": portfolio_report["report_sha256"],
    }
    if reth_burn_report is not None:
        if reth_burn_report["campaign"]["available"]:
            manifest["reth_dashboard_sha256"] = reth_burn_report["campaign"]["dashboard_sha256"]
        if reth_burn_report["direct_quote_validation"]["available"]:
            manifest["reth_direct_replay_sha256"] = reth_burn_report["direct_quote_validation"][
                "report_sha256"
            ]
        if reth_burn_report["split_routing"]["available"]:
            manifest["reth_split_backtest_sha256"] = reth_burn_report["split_routing"][
                "report_sha256"
            ]
    if reth_minipool_oracle_report is not None:
        manifest["reth_minipool_oracle_sha256"] = reth_minipool_oracle_report["report_sha256"]
    if reth_wsteth_forward_report is not None:
        manifest["reth_wsteth_forward_sha256"] = reth_wsteth_forward_report["report_sha256"]
    if reth_route_arbiter_report is not None:
        manifest["reth_route_arbiter_sha256"] = reth_route_arbiter_report["report_sha256"]
    if opportunity_lifecycle_report is not None:
        manifest["opportunity_lifecycle_sha256"] = opportunity_lifecycle_report["report_sha256"]
    if reth_campaign_attribution_report is not None:
        manifest["reth_campaign_attribution_sha256"] = reth_campaign_attribution_report[
            "report_sha256"
        ]
    if reth_campaign_closeout_report is not None:
        manifest["reth_campaign_closeout_sha256"] = reth_campaign_closeout_report["report_sha256"]
    if reth_inflow_backtest_report is not None:
        manifest["reth_inflow_backtest_sha256"] = reth_inflow_backtest_report["report_sha256"]
    if reth_deposit_probe_report is not None:
        manifest["reth_deposit_probe_sha256"] = reth_deposit_probe_report["report_sha256"]
    if reth_minipool_scan_report is not None:
        manifest["reth_minipool_scan_sha256"] = reth_minipool_scan_report["report_sha256"]
    if reth_eip4895_probe_report is not None:
        manifest["reth_eip4895_probe_sha256"] = reth_eip4895_probe_report["report_sha256"]
    if reth_inflow_taxonomy_report is not None:
        manifest["reth_inflow_taxonomy_sha256"] = reth_inflow_taxonomy_report["report_sha256"]
    if reth_saturn_scan_report is not None:
        manifest["reth_saturn_scan_sha256"] = reth_saturn_scan_report["report_sha256"]
    if reth_whale_exit_split_report is not None:
        manifest["reth_whale_exit_split_sha256"] = reth_whale_exit_split_report["report_sha256"]
    if reth_saturn_exit_unlocks_report is not None:
        manifest["reth_saturn_exit_unlocks_sha256"] = reth_saturn_exit_unlocks_report[
            "report_sha256"
        ]
    if reth_whale_osaka_drill_report is not None:
        manifest["reth_whale_osaka_drill_sha256"] = reth_whale_osaka_drill_report["report_sha256"]
    if reth_beacon_countdown_report is not None:
        manifest["reth_beacon_countdown_sha256"] = reth_beacon_countdown_report["report_sha256"]
    if reth_dual_deep_whale_report is not None:
        manifest["reth_dual_deep_whale_sha256"] = reth_dual_deep_whale_report["report_sha256"]
    if reth_dual_deep_2tx_drill_report is not None:
        manifest["reth_dual_deep_2tx_drill_sha256"] = reth_dual_deep_2tx_drill_report[
            "report_sha256"
        ]
    if reth_wsteth_pools_snapshot_report is not None:
        manifest["reth_wsteth_pools_snapshot_sha256"] = reth_wsteth_pools_snapshot_report[
            "report_sha256"
        ]
    if reth_saturn_unlock_calendar_report is not None:
        manifest["reth_saturn_unlock_calendar_sha256"] = reth_saturn_unlock_calendar_report[
            "report_sha256"
        ]
    if reth_dual_deep_multiblock_report is not None:
        manifest["reth_dual_deep_multiblock_sha256"] = reth_dual_deep_multiblock_report[
            "report_sha256"
        ]
    if reth_dual_deep_shadow_bundle_report is not None:
        manifest["reth_dual_deep_shadow_bundle_sha256"] = reth_dual_deep_shadow_bundle_report[
            "report_sha256"
        ]
    if reth_dual_deep_shadow_monitor_report is not None:
        manifest["reth_dual_deep_shadow_monitor_sha256"] = reth_dual_deep_shadow_monitor_report[
            "report_sha256"
        ]
    if reth_saturn_unlock_watcher_report is not None:
        manifest["reth_saturn_unlock_watcher_sha256"] = reth_saturn_unlock_watcher_report[
            "report_sha256"
        ]
    if reth_saturn_el_balance_watch_report is not None:
        manifest["reth_saturn_el_balance_watch_sha256"] = reth_saturn_el_balance_watch_report[
            "report_sha256"
        ]
    if reth_saturn_joint_watch_report is not None:
        manifest["reth_saturn_joint_watch_sha256"] = reth_saturn_joint_watch_report["report_sha256"]
    if reth_live_deposit_regime_report is not None:
        manifest["reth_live_deposit_regime_sha256"] = reth_live_deposit_regime_report[
            "report_sha256"
        ]
    if reth_burnable_collateral_regime_report is not None:
        manifest["reth_burnable_collateral_regime_sha256"] = reth_burnable_collateral_regime_report[
            "report_sha256"
        ]
    if reth_saturn_exit_settlement_forecast_report is not None:
        manifest["reth_saturn_exit_settlement_forecast_sha256"] = (
            reth_saturn_exit_settlement_forecast_report["report_sha256"]
        )
    if reth_curve_venues_probe_report is not None:
        manifest["reth_curve_venues_probe_sha256"] = reth_curve_venues_probe_report["report_sha256"]
    if reth_dual_deep_crossover_sweep_report is not None:
        manifest["reth_dual_deep_crossover_sweep_sha256"] = reth_dual_deep_crossover_sweep_report[
            "report_sha256"
        ]
    if reth_tri_deep_curve_eval_report is not None:
        manifest["reth_tri_deep_curve_eval_sha256"] = reth_tri_deep_curve_eval_report[
            "report_sha256"
        ]
    if reth_fluid_wsteth_probe_report is not None:
        manifest["reth_fluid_wsteth_probe_sha256"] = reth_fluid_wsteth_probe_report["report_sha256"]
    if reth_tri_deep_fluid_disjoint_report is not None:
        manifest["reth_tri_deep_fluid_disjoint_sha256"] = reth_tri_deep_fluid_disjoint_report[
            "report_sha256"
        ]
    if reth_tri_deep_3tx_shadow_bundle_report is not None:
        manifest["reth_tri_deep_3tx_shadow_bundle_sha256"] = reth_tri_deep_3tx_shadow_bundle_report[
            "report_sha256"
        ]
    if reth_tri_deep_fluid_monitor_report is not None:
        manifest["reth_tri_deep_fluid_monitor_sha256"] = reth_tri_deep_fluid_monitor_report[
            "report_sha256"
        ]
    if reth_curve_osaka_gas_drill_report is not None:
        manifest["reth_curve_osaka_gas_drill_sha256"] = reth_curve_osaka_gas_drill_report[
            "report_sha256"
        ]
    if reth_curve_adapter_eip170_audit_report is not None:
        manifest["reth_curve_adapter_eip170_audit_sha256"] = reth_curve_adapter_eip170_audit_report[
            "report_sha256"
        ]
    _write_new(out_dir / "evidence_manifest.json", canonical_json(manifest) + b"\n")
    return manifest


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mode",
        choices=("synthetic", "public-shadow"),
        default="synthetic",
        help="Offline synthetic mode or bounded read-only public-shadow mode.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Output directory for immutable radar_report.json and evidence_manifest.json.",
    )
    parser.add_argument("--ssh-host", default="aleph", help="Read-only AlephTX WSL host alias.")
    parser.add_argument("--eqn-channel", default="all", help="Equation News channel or 'all'.")
    parser.add_argument("--eqn-limit", type=int, default=20, help="EQN items limit (1..100).")
    parser.add_argument("--now-ms", type=int, default=None, help="Explicit ms timestamp.")
    parser.add_argument("--bench-iters", type=int, default=50, help="Differential bench iters.")
    parser.add_argument(
        "--base-rpc-url",
        default=DEFAULT_BASE_RPC_URL,
        help="Read-only Base HTTPS JSON-RPC URL for bounded BaseTime predeploy verification.",
    )
    parser.add_argument(
        "--reth-dashboard-json",
        type=Path,
        default=None,
        help="Optional offline rETH burn campaign dashboard JSON (self-hash verified).",
    )
    parser.add_argument(
        "--reth-direct-replay-json",
        type=Path,
        default=None,
        help="Optional offline rETH direct-quote replay JSON (self-hash verified).",
    )
    parser.add_argument(
        "--reth-split-backtest-json",
        type=Path,
        default=None,
        help="Optional offline rETH split-routing backtest JSON (self-hash verified).",
    )
    parser.add_argument(
        "--reth-minipool-oracle-json",
        type=Path,
        default=None,
        help="Optional offline rETH minipool parent-oracle backtest JSON (self-hash verified).",
    )
    parser.add_argument(
        "--reth-wsteth-forward-json",
        type=Path,
        default=None,
        help="Optional offline rETH wstETH two-hop forward replay JSON (self-hash verified).",
    )
    parser.add_argument(
        "--reth-route-arbiter-json",
        type=Path,
        default=None,
        help=(
            "Optional offline rETH cross-venue route arbiter analysis or joint replay JSON "
            "(self-hash verified)."
        ),
    )
    parser.add_argument(
        "--opportunity-lifecycle-json",
        type=Path,
        default=None,
        help=(
            "Optional offline opportunity lifecycle calibration report JSON "
            "(report_sha256 and lifecycle_model.model_sha256 verified)."
        ),
    )
    parser.add_argument(
        "--reth-campaign-attribution-json",
        type=Path,
        default=None,
        help=(
            "Optional offline rETH multi-run campaign attribution report JSON "
            "(oasis.reth-campaign-attribution.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-campaign-closeout-json",
        type=Path,
        default=None,
        help=(
            "Optional offline 7-day rETH campaign closeout report JSON "
            "(oasis.reth-campaign-closeout.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-inflow-backtest-json",
        type=Path,
        default=None,
        help=(
            "Optional offline rETH inflow-event (0d-4+d) backtest report JSON "
            "(oasis.reth-inflow-event-backtest.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-deposit-probe-json",
        type=Path,
        default=None,
        help=(
            "Optional read-only RocketDepositPool 0d DepositReceived shadow probe report JSON "
            "(oasis.reth-deposit-pool-inflow-probe.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-minipool-scan-json",
        type=Path,
        default=None,
        help=(
            "Optional read-only Rocket Pool active minipool Multicall3 scan report JSON "
            "(oasis.reth-active-minipool-scan.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-eip4895-probe-json",
        type=Path,
        default=None,
        help=(
            "Optional read-only Ethereum Mainnet EIP-4895 Rocket Pool minipool withdrawal "
            "probe report JSON (oasis.reth-eip4895-withdrawal-probe.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-inflow-taxonomy-json",
        type=Path,
        default=None,
        help=(
            "Optional read-only Ethereum Mainnet rETH EtherDeposited multi-source inflow "
            "taxonomy probe report JSON (oasis.reth-inflow-taxonomy-probe.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-saturn-scan-json",
        type=Path,
        default=None,
        help=(
            "Optional read-only Ethereum Mainnet Saturn-1 Megapool & RocketNodeDistributor "
            "Multicall3 pending-rewards scan report JSON "
            "(oasis.reth-saturn-inflow-scan.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-whale-exit-split-json",
        type=Path,
        default=None,
        help=(
            "Optional offline 0d whale minipool full-exit split backrun & capital-efficiency "
            "analysis report JSON (oasis.reth-whale-exit-split-analysis.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-saturn-exit-unlocks-json",
        type=Path,
        default=None,
        help=(
            "Optional read-only Ethereum Mainnet Saturn-1 Pending validator exit unlock & "
            "validator-pubkey monitor report JSON "
            "(oasis.reth-saturn-exit-unlock-probe.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-whale-osaka-drill-json",
        type=Path,
        default=None,
        help=(
            "Optional shadow synthetic 24 ETH whale full-exit head-to-head Osaka Anvil drill "
            "report JSON (oasis.reth-whale-exit-osaka-drill.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-beacon-countdown-json",
        type=Path,
        default=None,
        help=(
            "Optional read-only Ethereum Mainnet Beacon Chain validator exit-epoch & UTC unlock "
            "countdown probe report JSON "
            "(oasis.reth-beacon-unlock-countdown.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-dual-deep-whale-json",
        type=Path,
        default=None,
        help=(
            "Optional zero-RPC pure-integer disjoint dual-deep-pool whale surge split analysis "
            "report JSON (oasis.reth-dual-deep-whale-split.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-dual-deep-2tx-drill-json",
        type=Path,
        default=None,
        help=(
            "Optional shadow synthetic Mainnet Osaka Anvil 2-tx sequential dual-deep whale "
            "execution drill report JSON "
            "(oasis.reth-dual-deep-2tx-osaka-drill.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-wsteth-pools-snapshot-json",
        type=Path,
        default=None,
        help=(
            "Optional read-only Ethereum Mainnet 4-call Multicall3 wstETH two-hop multi-tick "
            "pool snapshot report JSON "
            "(oasis.reth-wsteth-pools-snapshot.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-saturn-unlock-calendar-json",
        type=Path,
        default=None,
        help=(
            "Optional zero-RPC pure-integer Rocket Pool Saturn-1 Megapool unlock calendar & "
            "alert schedule report JSON "
            "(oasis.reth-saturn-unlock-calendar.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-dual-deep-multiblock-json",
        type=Path,
        default=None,
        help=(
            "Optional pure-integer multi-block cross-regime 2-tx Osaka replay aggregation "
            "report JSON (oasis.reth-dual-deep-multiblock-replay.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-dual-deep-shadow-bundle-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed read-only single-block disjoint dual-deep 2-tx unsigned shadow "
            "bundle report JSON (oasis.reth-dual-deep-2tx-shadow-bundle.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-dual-deep-shadow-monitor-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed read-only multi-block 2-tx shadow rolling-window drift monitor & "
            "Osaka Anvil EVM parity report JSON "
            "(oasis.reth-dual-deep-2tx-shadow-monitor.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-saturn-unlock-watcher-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed observation-only Rocket Pool Saturn-1 exit-queue unlock watcher & "
            "multi-snapshot Beacon delta diff report JSON "
            "(oasis.reth-saturn-unlock-watcher.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-saturn-el-balance-watch-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed observation-only Rocket Pool Saturn-1 Execution-Layer Megapool "
            "balance & RocketDepositPool surge watch report JSON "
            "(oasis.reth-saturn-el-balance-watch.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-saturn-joint-watch-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed observation-only Rocket Pool Saturn-1 unified CL + EL joint rolling "
            "time-series watch report JSON "
            "(oasis.reth-saturn-joint-watch.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-live-deposit-regime-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed observation-only Rocket Pool Live DepositPool exact-size regime & "
            "breakeven base-fee frontier report JSON "
            "(oasis.reth-live-deposit-regime.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-burnable-collateral-regime-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed observation-only Rocket Pool Saturn-1 Burnable Collateral & "
            "Queue-Lock Phantom Liquidity Regime report JSON "
            "(oasis.reth-burnable-collateral-regime.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-saturn-exit-settlement-forecast-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed observation-only Rocket Pool Saturn-1 Megapool Exit-Settlement & "
            "Collateral-Buffer Forecast report JSON "
            "(oasis.reth-saturn-exit-settlement-forecast.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-curve-venues-probe-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed observation-only Ethereum Mainnet Curve 4-pool rETH & wstETH/rETH "
            "depth & EIP-170 adapter verdict probe report JSON "
            "(oasis.reth-curve-venues-probe.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-dual-deep-crossover-sweep-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed shadow-only single-capture / single-fork multi-surge dual-deep "
            "2-tx crossover sweep & final-tx bribe report JSON "
            "(oasis.reth-dual-deep-2tx-crossover-sweep.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-tri-deep-curve-eval-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed observation-only 0-RPC three-deep-pool Curve second-leg & EIP-170 "
            "bytecode economic evaluation report JSON "
            "(oasis.reth-tri-deep-curve-eval.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-fluid-wsteth-probe-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed observation-only 2-RPC Fluid DEX Pool #1 wstETH/ETH first-hop & "
            "Ekubo head-to-head probe report JSON "
            "(oasis.reth-fluid-wsteth-probe.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-tri-deep-fluid-disjoint-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed observation-only same-block zero-shared-pool 4-strategy Fluid+Curve "
            "disjoint evaluator & EIP-170 verdict report JSON "
            "(oasis.reth-tri-deep-fluid-disjoint.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-tri-deep-3tx-shadow-bundle-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed observation-only 0-RPC unsigned non-splitting 3-tx sequential PBS "
            "shadow bundle specification & reverse-waterfall bribe report JSON "
            "(oasis.reth-tri-deep-3tx-shadow-bundle.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-tri-deep-fluid-monitor-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed observation-only multi-block rolling same-block 4-protocol "
            "Fluid+Curve depth & EIP-170 regime monitor report JSON "
            "(oasis.reth-tri-deep-fluid-disjoint-monitor.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-curve-osaka-gas-drill-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed local-fork-only Curve CryptoSwap (wstETH->rETH) + rETH.burn "
            "Osaka Anvil gas calibration & 0-wei EVM parity drill report JSON "
            "(oasis.reth-curve-osaka-gas-drill.v1, self-hash verified)."
        ),
    )
    parser.add_argument(
        "--reth-curve-adapter-eip170-audit-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed read-only pre-contract Curve second-leg adapter EIP-170/EIP-3860 "
            "bytecode audit, 146 B packed codec & monitor-gated readiness report JSON "
            "(oasis.reth-curve-adapter-eip170-audit.v1, self-hash verified)."
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        manifest = run_radar(
            mode=args.mode,
            out_dir=args.out,
            ssh_host=args.ssh_host,
            eqn_channel=args.eqn_channel,
            eqn_limit=args.eqn_limit,
            now_ms=args.now_ms,
            bench_iters=args.bench_iters,
            base_rpc_url=args.base_rpc_url,
            reth_dashboard_json=args.reth_dashboard_json,
            reth_direct_replay_json=args.reth_direct_replay_json,
            reth_split_backtest_json=args.reth_split_backtest_json,
            reth_minipool_oracle_json=args.reth_minipool_oracle_json,
            reth_wsteth_forward_json=args.reth_wsteth_forward_json,
            reth_route_arbiter_json=args.reth_route_arbiter_json,
            opportunity_lifecycle_json=args.opportunity_lifecycle_json,
            reth_campaign_attribution_json=args.reth_campaign_attribution_json,
            reth_campaign_closeout_json=args.reth_campaign_closeout_json,
            reth_inflow_backtest_json=args.reth_inflow_backtest_json,
            reth_deposit_probe_json=args.reth_deposit_probe_json,
            reth_minipool_scan_json=args.reth_minipool_scan_json,
            reth_eip4895_probe_json=args.reth_eip4895_probe_json,
            reth_inflow_taxonomy_json=args.reth_inflow_taxonomy_json,
            reth_saturn_scan_json=args.reth_saturn_scan_json,
            reth_whale_exit_split_json=args.reth_whale_exit_split_json,
            reth_saturn_exit_unlocks_json=args.reth_saturn_exit_unlocks_json,
            reth_whale_osaka_drill_json=args.reth_whale_osaka_drill_json,
            reth_beacon_countdown_json=args.reth_beacon_countdown_json,
            reth_dual_deep_whale_json=args.reth_dual_deep_whale_json,
            reth_dual_deep_2tx_drill_json=args.reth_dual_deep_2tx_drill_json,
            reth_wsteth_pools_snapshot_json=args.reth_wsteth_pools_snapshot_json,
            reth_saturn_unlock_calendar_json=args.reth_saturn_unlock_calendar_json,
            reth_dual_deep_multiblock_json=args.reth_dual_deep_multiblock_json,
            reth_dual_deep_shadow_bundle_json=args.reth_dual_deep_shadow_bundle_json,
            reth_dual_deep_shadow_monitor_json=args.reth_dual_deep_shadow_monitor_json,
            reth_saturn_unlock_watcher_json=args.reth_saturn_unlock_watcher_json,
            reth_saturn_el_balance_watch_json=args.reth_saturn_el_balance_watch_json,
            reth_saturn_joint_watch_json=args.reth_saturn_joint_watch_json,
            reth_live_deposit_regime_json=args.reth_live_deposit_regime_json,
            reth_burnable_collateral_regime_json=args.reth_burnable_collateral_regime_json,
            reth_saturn_exit_settlement_forecast_json=(
                args.reth_saturn_exit_settlement_forecast_json
            ),
            reth_curve_venues_probe_json=args.reth_curve_venues_probe_json,
            reth_dual_deep_crossover_sweep_json=args.reth_dual_deep_crossover_sweep_json,
            reth_tri_deep_curve_eval_json=args.reth_tri_deep_curve_eval_json,
            reth_fluid_wsteth_probe_json=args.reth_fluid_wsteth_probe_json,
            reth_tri_deep_fluid_disjoint_json=args.reth_tri_deep_fluid_disjoint_json,
            reth_tri_deep_3tx_shadow_bundle_json=args.reth_tri_deep_3tx_shadow_bundle_json,
            reth_tri_deep_fluid_monitor_json=args.reth_tri_deep_fluid_monitor_json,
            reth_curve_osaka_gas_drill_json=args.reth_curve_osaka_gas_drill_json,
            reth_curve_adapter_eip170_audit_json=args.reth_curve_adapter_eip170_audit_json,
        )
    except (OSError, ValueError, TypeError, json.JSONDecodeError, EqnFetchError) as exc:
        print(f"opportunity radar failed: {exc}", file=sys.stderr)
        return 2
    print(
        f"opportunity-radar mode={manifest['mode']} "
        f"report_sha256={manifest['radar_report_sha256']} execution_eligible=false"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
