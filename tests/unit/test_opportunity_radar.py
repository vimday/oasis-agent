import copy
import json
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from oasis_agent.fastpath.opportunity_lifecycle import (
    PoolBlockObservation,
    calibrate_pool_lifecycle,
)
from oasis_agent.fastpath.reth_burnable_collateral_regime import (
    ACTIONABILITY_PROFITABLE_DUAL_DEEP_2TX as BURNABLE_COLLATERAL_ACT_DUAL_2TX,
)
from oasis_agent.fastpath.reth_burnable_collateral_regime import (
    ACTIONABILITY_PROFITABLE_SINGLE_TX_EKUBO as BURNABLE_COLLATERAL_ACT_SINGLE_EKUBO,
)
from oasis_agent.fastpath.reth_burnable_collateral_regime import (
    ACTIONABILITY_UNPROFITABLE_AT_LIVE_BASE_FEE as BURNABLE_COLLATERAL_ACT_UNPROFITABLE,
)
from oasis_agent.fastpath.reth_burnable_collateral_regime import (
    ACTIONABILITY_ZERO_BURNABLE_COLLATERAL as BURNABLE_COLLATERAL_ACT_ZERO,
)
from oasis_agent.fastpath.reth_burnable_collateral_regime import (
    CAPTURE_MODE_LIVE_MULTICALL3 as BURNABLE_COLLATERAL_CAPTURE_LIVE,
)
from oasis_agent.fastpath.reth_burnable_collateral_regime import (
    CAPTURE_MODE_OFFLINE as BURNABLE_COLLATERAL_CAPTURE_OFFLINE,
)
from oasis_agent.fastpath.reth_burnable_collateral_regime import (
    COLLATERAL_SOURCE_LIVE_MULTICALL3 as BURNABLE_COLLATERAL_SRC_LIVE,
)
from oasis_agent.fastpath.reth_burnable_collateral_regime import (
    LEGACY_ROCKET_DEPOSIT_POOL_ADDRESS as BURNABLE_COLLATERAL_LEGACY_DP,
)
from oasis_agent.fastpath.reth_burnable_collateral_regime import (
    REPORT_SCHEMA as BURNABLE_COLLATERAL_REGIME_SCHEMA,
)
from oasis_agent.fastpath.reth_burnable_collateral_regime import (
    RETH_TOKEN_ADDRESS as BURNABLE_COLLATERAL_RETH_TOKEN,
)
from oasis_agent.fastpath.reth_burnable_collateral_regime import (
    ROCKET_STORAGE_ADDRESS as BURNABLE_COLLATERAL_ROCKET_STORAGE,
)
from oasis_agent.fastpath.reth_burnable_collateral_regime import (
    analyze_burnable_collateral_regime,
    verify_burnable_collateral_regime_report,
)
from oasis_agent.fastpath.reth_curve_adapter_spec import (
    ATOMIC_EKUBO_WSTETH_CURVE_PACKED_CALLDATA_BYTES as CURVE_ADAPTER_PACKED_BYTES,
)
from oasis_agent.fastpath.reth_curve_adapter_spec import (
    ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR_HEX as CURVE_ADAPTER_SELECTOR_HEX,
)
from oasis_agent.fastpath.reth_curve_adapter_spec import (
    CALLDATA_BYTES_SAVED_VS_STANDARD_ABI as CURVE_ADAPTER_BYTES_SAVED,
)
from oasis_agent.fastpath.reth_curve_adapter_spec import (
    EIP170_LIMIT_BYTES as CURVE_ADAPTER_EIP170_LIMIT,
)
from oasis_agent.fastpath.reth_curve_adapter_spec import (
    EIP3860_INITCODE_LIMIT_BYTES as CURVE_ADAPTER_EIP3860_LIMIT,
)
from oasis_agent.fastpath.reth_curve_adapter_spec import (
    EXISTING_EXECUTOR_AND_PBS_SELECTORS as CURVE_ADAPTER_EXISTING_SELECTORS,
)
from oasis_agent.fastpath.reth_curve_adapter_spec import (
    READINESS_DEFER_TO_COMPANION_TX3_DESIGN as CURVE_ADAPTER_READINESS_DEFER,
)
from oasis_agent.fastpath.reth_curve_adapter_spec import (
    READINESS_HOLD_PENDING_MULTIBLOCK_EVIDENCE as CURVE_ADAPTER_READINESS_HOLD,
)
from oasis_agent.fastpath.reth_curve_adapter_spec import (
    READINESS_READY_FOR_ISOLATED_ANVIL_PROTOTYPE as CURVE_ADAPTER_READINESS_READY,
)
from oasis_agent.fastpath.reth_curve_adapter_spec import (
    REASON_DEFER_EIP170_MARGIN_BREACHED as CURVE_ADAPTER_REASON_EIP170_BREACHED,
)
from oasis_agent.fastpath.reth_curve_adapter_spec import (
    REASON_DEFER_MONITOR_RECOMMENDS_COMPANION_TX3 as CURVE_ADAPTER_REASON_COMPANION,
)
from oasis_agent.fastpath.reth_curve_adapter_spec import (
    REASON_HOLD_MONITOR_ABSENT as CURVE_ADAPTER_REASON_MONITOR_ABSENT,
)
from oasis_agent.fastpath.reth_curve_adapter_spec import (
    REASON_HOLD_MONITOR_KEEP_INCUMBENT as CURVE_ADAPTER_REASON_KEEP_INCUMBENT,
)
from oasis_agent.fastpath.reth_curve_adapter_spec import (
    REASON_READY_EIP170_AND_MONOLITHIC_CONSENSUS as CURVE_ADAPTER_REASON_READY,
)
from oasis_agent.fastpath.reth_curve_adapter_spec import (
    RETH_CURVE_ADAPTER_EIP170_AUDIT_SCHEMA as CURVE_ADAPTER_EIP170_AUDIT_SCHEMA,
)
from oasis_agent.fastpath.reth_curve_adapter_spec import (
    build_reth_curve_adapter_eip170_audit_report,
    seal_reth_curve_adapter_eip170_audit_report,
    verify_reth_curve_adapter_eip170_audit_report,
)
from oasis_agent.fastpath.reth_curve_osaka_drill import (
    ANVIL_BACKEND_LOCAL as CURVE_OSAKA_BACKEND_LOCAL,
)
from oasis_agent.fastpath.reth_curve_osaka_drill import (
    ANVIL_BACKEND_OFFLINE as CURVE_OSAKA_BACKEND_OFFLINE,
)
from oasis_agent.fastpath.reth_curve_osaka_drill import (
    CAPTURE_MODE_LIVE_OSAKA_FORK as CURVE_OSAKA_CAPTURE_LIVE,
)
from oasis_agent.fastpath.reth_curve_osaka_drill import (
    CAPTURE_MODE_OFFLINE_FIXTURE as CURVE_OSAKA_CAPTURE_OFFLINE,
)
from oasis_agent.fastpath.reth_curve_osaka_drill import (
    CONSERVATIVE_CURVE_WSTETH_TX_BASE_GAS as CURVE_OSAKA_BASELINE_GAS,
)
from oasis_agent.fastpath.reth_curve_osaka_drill import (
    CURVE_OSAKA_DRILL_SCHEMA,
    DEFAULT_DRILL_SIZES_ETH,
    DEFAULT_HARDFORK,
    CurveSizeDrillObservation,
    build_reth_curve_osaka_drill_report,
    compute_curve_size_dx_wsteth_wei,
    verify_reth_curve_osaka_drill_report,
)
from oasis_agent.fastpath.reth_curve_osaka_drill import (
    VERDICT_CONSERVATIVE_470K_CALIBRATED_EXACT as CURVE_OSAKA_VERDICT_EXACT,
)
from oasis_agent.fastpath.reth_curve_osaka_drill import (
    VERDICT_CONSERVATIVE_470K_HAS_HEADROOM as CURVE_OSAKA_VERDICT_HEADROOM,
)
from oasis_agent.fastpath.reth_curve_osaka_drill import (
    VERDICT_RAISE_GAS_ASSUMPTION_ABOVE_470K as CURVE_OSAKA_VERDICT_RAISE,
)
from oasis_agent.fastpath.reth_curve_venues import (
    CANONICAL_CURVE_POOLS as CURVE_VENUES_CANONICAL_POOLS,
)
from oasis_agent.fastpath.reth_curve_venues import (
    CAPTURE_MODE_LIVE_EL_PROBE as CURVE_VENUES_CAPTURE_LIVE,
)
from oasis_agent.fastpath.reth_curve_venues import (
    CAPTURE_MODE_OFFLINE_SNAPSHOT as CURVE_VENUES_CAPTURE_OFFLINE,
)
from oasis_agent.fastpath.reth_curve_venues import (
    CHAIN_ID as CURVE_VENUES_CHAIN_ID,
)
from oasis_agent.fastpath.reth_curve_venues import (
    CURVE_VENUES_PROBE_SCHEMA,
    EXECUTOR_EIP170_BYTECODE_MARGIN_BYTES,
    build_reth_curve_venues_probe_report,
    compute_wsteth_input_wei,
    seal_reth_curve_venues_probe_report,
    verify_reth_curve_venues_probe_report,
)
from oasis_agent.fastpath.reth_curve_venues import (
    DEFAULT_SIZE_LADDER_ETH as CURVE_VENUES_DEFAULT_LADDER,
)
from oasis_agent.fastpath.reth_curve_venues import (
    QUOTE_UNAVAILABLE_REVERTED as CURVE_VENUES_QUOTE_REVERTED,
)
from oasis_agent.fastpath.reth_curve_venues import (
    RETH_ADDRESS as CURVE_RETH_ADDRESS,
)
from oasis_agent.fastpath.reth_curve_venues import (
    ROLE_DIRECT_WETH_RETH as CURVE_VENUES_ROLE_DIRECT,
)
from oasis_agent.fastpath.reth_curve_venues import (
    VERDICT_EVALUATE_BOTH_CURVE as CURVE_VERDICT_BOTH,
)
from oasis_agent.fastpath.reth_curve_venues import (
    VERDICT_EVALUATE_CURVE_WSTETH_SECOND_LEG as CURVE_VERDICT_WSTETH,
)
from oasis_agent.fastpath.reth_curve_venues import (
    VERDICT_KEEP_EKUBO_UNIV4_ONLY as CURVE_VERDICT_KEEP,
)
from oasis_agent.fastpath.reth_curve_venues import (
    WSTETH_ADDRESS as CURVE_WSTETH_ADDRESS,
)
from oasis_agent.fastpath.reth_dual_deep_multiblock import (
    MULTIBLOCK_REPLAY_SCHEMA as DUAL_DEEP_MULTIBLOCK_SCHEMA,
)
from oasis_agent.fastpath.reth_dual_deep_multiblock import (
    aggregate_dual_deep_2tx_drills,
    verify_dual_deep_multiblock_replay_report,
)
from oasis_agent.fastpath.reth_dual_deep_shadow import (
    CAPTURE_MODE_LIVE_MULTICALL3 as DUAL_DEEP_SHADOW_CAPTURE_LIVE,
)
from oasis_agent.fastpath.reth_dual_deep_shadow import (
    CAPTURE_MODE_OFFLINE as DUAL_DEEP_SHADOW_CAPTURE_OFFLINE,
)
from oasis_agent.fastpath.reth_dual_deep_shadow import (
    SHADOW_BUNDLE_SCHEMA as DUAL_DEEP_SHADOW_BUNDLE_SCHEMA,
)
from oasis_agent.fastpath.reth_dual_deep_shadow import (
    build_dual_deep_2tx_shadow_bundle,
    verify_dual_deep_2tx_shadow_bundle_report,
)
from oasis_agent.fastpath.reth_dual_deep_shadow_monitor import (
    PARITY_STATUS_EXCEEDED as DUAL_DEEP_SHADOW_MONITOR_PARITY_EXCEEDED,
)
from oasis_agent.fastpath.reth_dual_deep_shadow_monitor import (
    PARITY_STATUS_NOT_EVALUATED as DUAL_DEEP_SHADOW_MONITOR_PARITY_NONE,
)
from oasis_agent.fastpath.reth_dual_deep_shadow_monitor import (
    PARITY_STATUS_VERIFIED as DUAL_DEEP_SHADOW_MONITOR_PARITY_OK,
)
from oasis_agent.fastpath.reth_dual_deep_shadow_monitor import (
    SHADOW_MONITOR_SCHEMA as DUAL_DEEP_SHADOW_MONITOR_SCHEMA,
)
from oasis_agent.fastpath.reth_dual_deep_shadow_monitor import (
    aggregate_dual_deep_2tx_shadow_bundles,
    verify_dual_deep_2tx_shadow_monitor_report,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    MAX_MIN_DUAL_LEG_RETH_WEI,
    analyze_dual_deep_whale_splits,
    verify_dual_deep_whale_report,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    REPORT_SCHEMA as DUAL_DEEP_WHALE_SCHEMA,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX as DUAL_DEEP_SHADOW_PLAN_2TX,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    STRATEGY_EKUBO_DIRECT_ONLY as DUAL_DEEP_SHADOW_PLAN_EKUBO,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    STRATEGY_WSTETH_TWO_HOP_ONLY as DUAL_DEEP_SHADOW_PLAN_WSTETH,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    WINNER_NONE_PROFITABLE as DUAL_DEEP_SHADOW_PLAN_NONE,
)
from oasis_agent.fastpath.reth_fluid_wsteth_probe import (
    CAPTURE_MODE_LIVE_EL_PROBE as FLUID_WSTETH_CAPTURE_LIVE,
)
from oasis_agent.fastpath.reth_fluid_wsteth_probe import (
    CAPTURE_MODE_OFFLINE_SNAPSHOT as FLUID_WSTETH_CAPTURE_OFFLINE,
)
from oasis_agent.fastpath.reth_fluid_wsteth_probe import (
    DEFAULT_SIZE_LADDER_ETH as FLUID_WSTETH_DEFAULT_LADDER,
)
from oasis_agent.fastpath.reth_fluid_wsteth_probe import (
    EIP170_EXECUTOR_REMAINING_BYTES as FLUID_WSTETH_EIP170_MARGIN_BYTES,
)
from oasis_agent.fastpath.reth_fluid_wsteth_probe import (
    FLUID_WSTETH_ETH_POOL_ADDRESS,
    FLUID_WSTETH_ETH_POOL_KEY,
    FLUID_WSTETH_PROBE_SCHEMA,
    build_reth_fluid_wsteth_probe_report,
    seal_reth_fluid_wsteth_probe_report,
    verify_reth_fluid_wsteth_probe_report,
)
from oasis_agent.fastpath.reth_fluid_wsteth_probe import (
    QUOTE_UNAVAILABLE_EMPTY_REVERT as FLUID_WSTETH_EMPTY_REVERT,
)
from oasis_agent.fastpath.reth_fluid_wsteth_probe import (
    VERDICT_EVALUATE_FLUID_FOR_MULTI_EXIT_SURGES as FLUID_VERDICT_MULTI_EXIT,
)
from oasis_agent.fastpath.reth_fluid_wsteth_probe import (
    VERDICT_EVALUATE_FLUID_IMMEDIATELY as FLUID_VERDICT_IMMEDIATE,
)
from oasis_agent.fastpath.reth_fluid_wsteth_probe import (
    VERDICT_KEEP_EKUBO_FIRST_HOP_ONLY as FLUID_VERDICT_KEEP,
)
from oasis_agent.fastpath.reth_live_deposit_regime import (
    ACTIONABILITY_PROFITABLE_DUAL_DEEP_2TX as LIVE_DEPOSIT_REGIME_ACT_DUAL_2TX,
)
from oasis_agent.fastpath.reth_live_deposit_regime import (
    ACTIONABILITY_PROFITABLE_SINGLE_TX_EKUBO as LIVE_DEPOSIT_REGIME_ACT_SINGLE_EKUBO,
)
from oasis_agent.fastpath.reth_live_deposit_regime import (
    ACTIONABILITY_UNPROFITABLE_AT_LIVE_BASE_FEE as LIVE_DEPOSIT_REGIME_ACT_UNPROFITABLE,
)
from oasis_agent.fastpath.reth_live_deposit_regime import (
    ACTIONABILITY_ZERO_DEPOSIT_POOL as LIVE_DEPOSIT_REGIME_ACT_ZERO_DP,
)
from oasis_agent.fastpath.reth_live_deposit_regime import (
    CAPTURE_MODE_LIVE_MULTICALL3 as LIVE_DEPOSIT_REGIME_CAPTURE_LIVE,
)
from oasis_agent.fastpath.reth_live_deposit_regime import (
    CAPTURE_MODE_OFFLINE as LIVE_DEPOSIT_REGIME_CAPTURE_OFFLINE,
)
from oasis_agent.fastpath.reth_live_deposit_regime import (
    DEPOSIT_POOL_SOURCE_LIVE_MULTICALL3 as LIVE_DEPOSIT_REGIME_DP_SRC_LIVE,
)
from oasis_agent.fastpath.reth_live_deposit_regime import (
    GWEI as LIVE_DEPOSIT_REGIME_GWEI,
)
from oasis_agent.fastpath.reth_live_deposit_regime import (
    REPORT_SCHEMA as LIVE_DEPOSIT_REGIME_SCHEMA,
)
from oasis_agent.fastpath.reth_live_deposit_regime import (
    WAD as LIVE_DEPOSIT_REGIME_WAD,
)
from oasis_agent.fastpath.reth_live_deposit_regime import (
    analyze_live_deposit_regime,
    verify_live_deposit_regime_report,
)
from oasis_agent.fastpath.reth_saturn_el_balance_watch import (
    CAPTURE_MODE_LIVE_EL_PROBE as SATURN_EL_WATCH_CAPTURE_LIVE,
)
from oasis_agent.fastpath.reth_saturn_el_balance_watch import (
    CAPTURE_MODE_OFFLINE_SNAPSHOT as SATURN_EL_WATCH_CAPTURE_OFFLINE,
)
from oasis_agent.fastpath.reth_saturn_el_balance_watch import (
    EL_BALANCE_WATCH_SCHEMA as SATURN_EL_BALANCE_WATCH_SCHEMA,
)
from oasis_agent.fastpath.reth_saturn_el_balance_watch import (
    VERDICT_DEPOSIT_POOL_SURGE_OBSERVED as SATURN_EL_WATCH_VERDICT_DP_SURGE,
)
from oasis_agent.fastpath.reth_saturn_el_balance_watch import (
    VERDICT_MEGAPOOL_BALANCE_CREDITED as SATURN_EL_WATCH_VERDICT_CREDITED,
)
from oasis_agent.fastpath.reth_saturn_el_balance_watch import (
    VERDICT_QUIET_LOCKED as SATURN_EL_WATCH_VERDICT_QUIET,
)
from oasis_agent.fastpath.reth_saturn_el_balance_watch import (
    build_saturn_el_balance_watch_report,
    verify_saturn_el_balance_watch_report,
)
from oasis_agent.fastpath.reth_saturn_exit_settlement import (
    ABI_VERSION_UPGRADED_CHECK_V141_GLOAS as SATURN_EXIT_FORECAST_ABI_UPGRADED,
)
from oasis_agent.fastpath.reth_saturn_exit_settlement import (
    ABI_VERSION_V14_6ARG as SATURN_EXIT_FORECAST_ABI_V14,
)
from oasis_agent.fastpath.reth_saturn_exit_settlement import (
    CAPTURE_MODE_LIVE_EL_PROBE as SATURN_EXIT_FORECAST_CAPTURE_LIVE,
)
from oasis_agent.fastpath.reth_saturn_exit_settlement import (
    CAPTURE_MODE_OFFLINE_SNAPSHOT as SATURN_EXIT_FORECAST_CAPTURE_OFFLINE,
)
from oasis_agent.fastpath.reth_saturn_exit_settlement import (
    EXIT_SETTLEMENT_FORECAST_SCHEMA as SATURN_EXIT_SETTLEMENT_FORECAST_SCHEMA,
)
from oasis_agent.fastpath.reth_saturn_exit_settlement import (
    build_saturn_exit_settlement_forecast_report,
    seal_saturn_exit_settlement_forecast_report,
    verify_saturn_exit_settlement_forecast_report,
)
from oasis_agent.fastpath.reth_saturn_joint_watch import (
    CAPTURE_MODE_LIVE_JOINT_REFRESH as SATURN_JOINT_WATCH_CAPTURE_LIVE,
)
from oasis_agent.fastpath.reth_saturn_joint_watch import (
    CAPTURE_MODE_OFFLINE_COMPOSITION as SATURN_JOINT_WATCH_CAPTURE_OFFLINE,
)
from oasis_agent.fastpath.reth_saturn_joint_watch import (
    JOINT_WATCH_SCHEMA as SATURN_JOINT_WATCH_SCHEMA,
)
from oasis_agent.fastpath.reth_saturn_joint_watch import (
    VERDICT_DEPOSIT_POOL_SURGE_OBSERVED as SATURN_JOINT_WATCH_VERDICT_DP_SURGE,
)
from oasis_agent.fastpath.reth_saturn_joint_watch import (
    VERDICT_MEGAPOOL_BALANCE_ACTIVITY as SATURN_JOINT_WATCH_VERDICT_MP_ACTIVITY,
)
from oasis_agent.fastpath.reth_saturn_joint_watch import (
    VERDICT_QUIET_COUNTDOWN as SATURN_JOINT_WATCH_VERDICT_QUIET,
)
from oasis_agent.fastpath.reth_saturn_joint_watch import (
    build_saturn_joint_watch_report,
    verify_saturn_joint_watch_report,
)
from oasis_agent.fastpath.reth_saturn_unlock_calendar import (
    CALENDAR_SCHEMA as SATURN_UNLOCK_CALENDAR_SCHEMA,
)
from oasis_agent.fastpath.reth_saturn_unlock_calendar import (
    build_saturn_unlock_calendar,
    verify_saturn_unlock_calendar_report,
)
from oasis_agent.fastpath.reth_saturn_unlock_watcher import (
    CAPTURE_MODE_LIVE_BEACON_REFRESH as SATURN_WATCHER_CAPTURE_LIVE,
)
from oasis_agent.fastpath.reth_saturn_unlock_watcher import (
    VERDICT_HORIZON_CROSSED as SATURN_WATCHER_VERDICT_HORIZON_CROSSED,
)
from oasis_agent.fastpath.reth_saturn_unlock_watcher import (
    VERDICT_STEADY_COUNTDOWN as SATURN_WATCHER_VERDICT_STEADY,
)
from oasis_agent.fastpath.reth_saturn_unlock_watcher import (
    WATCHER_SCHEMA as SATURN_UNLOCK_WATCHER_SCHEMA,
)
from oasis_agent.fastpath.reth_saturn_unlock_watcher import (
    build_saturn_unlock_watcher_report,
    verify_saturn_unlock_watcher_report,
)
from oasis_agent.fastpath.reth_split_backtest import (
    PROBE_SCHEMA as CL_PROBE_SCHEMA,
)
from oasis_agent.fastpath.reth_split_backtest import (
    compute_probe_report_sha256,
)
from oasis_agent.fastpath.reth_tri_deep_3tx_pbs import (
    BRIBE_POLICY_PROPORTIONAL as TRI_DEEP_3TX_BRIBE_PROPORTIONAL,
)
from oasis_agent.fastpath.reth_tri_deep_3tx_pbs import (
    BRIBE_POLICY_REVERSE_WATERFALL as TRI_DEEP_3TX_BRIBE_REVERSE_WATERFALL,
)
from oasis_agent.fastpath.reth_tri_deep_3tx_pbs import (
    MODE_TRI_DEEP_FLUID_DISJOINT_3TX as TRI_DEEP_3TX_MODE_FLUID_DISJOINT,
)
from oasis_agent.fastpath.reth_tri_deep_3tx_pbs import (
    MODE_TRI_DEEP_SHARED_EKUBO_3TX as TRI_DEEP_3TX_MODE_SHARED_EKUBO,
)
from oasis_agent.fastpath.reth_tri_deep_3tx_pbs import (
    SHADOW_BUNDLE_3TX_SCHEMA as TRI_DEEP_3TX_SHADOW_BUNDLE_SCHEMA,
)
from oasis_agent.fastpath.reth_tri_deep_3tx_pbs import (
    build_tri_deep_3tx_shadow_bundle_from_eval,
    verify_tri_deep_3tx_shadow_bundle_report,
)
from oasis_agent.fastpath.reth_tri_deep_curve_eval import (
    EIP170_EXECUTOR_REMAINING_BYTES as TRI_DEEP_CURVE_EIP170_MARGIN_BYTES,
)
from oasis_agent.fastpath.reth_tri_deep_curve_eval import (
    PROJECTED_POST_ADAPTER_MARGIN_BYTES as TRI_DEEP_CURVE_PROJECTED_MARGIN_BYTES,
)
from oasis_agent.fastpath.reth_tri_deep_curve_eval import (
    TRI_DEEP_CURVE_EVAL_SCHEMA,
    evaluate_reth_tri_deep_curve_eval,
    seal_reth_tri_deep_curve_eval_report,
    verify_reth_tri_deep_curve_eval_report,
)
from oasis_agent.fastpath.reth_tri_deep_curve_eval import (
    VERDICT_CONSIDER_CURVE_3TX_ADAPTER_AFTER_FLUID_FIRSTHOP as TRI_DEEP_VERDICT_AFTER_FLUID,
)
from oasis_agent.fastpath.reth_tri_deep_curve_eval import (
    VERDICT_EVALUATE_CURVE_ADAPTER_BYTECODE_BUDGET as TRI_DEEP_VERDICT_EVAL_BYTECODE,
)
from oasis_agent.fastpath.reth_tri_deep_curve_eval import (
    VERDICT_KEEP_EKUBO_UNIV4_2TX_ONLY as TRI_DEEP_VERDICT_KEEP,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_disjoint import (
    ARCH_VERDICT_EVALUATE_COMPANION_TX3_FLUID_CURVE_EXECUTOR as TRI_DISJOINT_VERDICT_COMPANION,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_disjoint import (
    ARCH_VERDICT_EVALUATE_MONOLITHIC_IF_MARGIN_EXPANDED as TRI_DISJOINT_VERDICT_MONOLITHIC,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_disjoint import (
    ARCH_VERDICT_KEEP_DUAL_DEEP_2TX_ONLY as TRI_DISJOINT_VERDICT_KEEP,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_disjoint import (
    CAPTURE_MODE_LIVE_SAME_BLOCK as TRI_DISJOINT_CAPTURE_LIVE,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_disjoint import (
    CAPTURE_MODE_OFFLINE as TRI_DISJOINT_CAPTURE_OFFLINE,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_disjoint import (
    TRI_DEEP_FLUID_DISJOINT_SCHEMA,
    evaluate_reth_tri_deep_fluid_disjoint,
    seal_reth_tri_deep_fluid_disjoint_report,
    verify_reth_tri_deep_fluid_disjoint_report,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_monitor import (
    MONITOR_CAPTURE_MODE_LIVE as TRI_MONITOR_CAPTURE_LIVE,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_monitor import (
    MONITOR_CAPTURE_MODE_MIXED as TRI_MONITOR_CAPTURE_MIXED,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_monitor import (
    MONITOR_CAPTURE_MODE_OFFLINE as TRI_MONITOR_CAPTURE_OFFLINE,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_monitor import (
    REC_HOLD_DUAL_DEEP_2TX_INCUMBENT as TRI_MONITOR_REC_HOLD,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_monitor import (
    REC_INSUFFICIENT_SAMPLES_CONTINUE_SHADOW as TRI_MONITOR_REC_INSUFFICIENT,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_monitor import (
    REC_PRIORITIZE_COMPANION_TX3_FLUID_CURVE_EXECUTOR as TRI_MONITOR_REC_COMPANION,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_monitor import (
    REC_PRIORITIZE_MONOLITHIC_CURVE_ONLY_FIRST as TRI_MONITOR_REC_MONOLITHIC,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_monitor import (
    SAMPLE_SOURCE_LIVE as TRI_MONITOR_SOURCE_LIVE,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_monitor import (
    SAMPLE_SOURCE_OFFLINE as TRI_MONITOR_SOURCE_OFFLINE,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_monitor import (
    TRI_DEEP_FLUID_MONITOR_SCHEMA,
    aggregate_reth_tri_deep_fluid_disjoint_reports,
    seal_reth_tri_deep_fluid_monitor_report,
    verify_reth_tri_deep_fluid_monitor_report,
)
from oasis_agent.fastpath.reth_whale_exit_split import (
    REPORT_SCHEMA as WHALE_EXIT_SPLIT_SCHEMA,
)
from oasis_agent.fastpath.reth_whale_exit_split import (
    analyze_whale_exit_splits,
    verify_whale_exit_split_report,
)
from oasis_agent.intelligence.eqn_client import EqnClient
from oasis_agent.intents.uniswapx_client import UniswapXOrderbookClient
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.server.app import create_app
from oasis_agent.server.config import load_server_config
from scripts import run_opportunity_radar as radar_mod
from scripts.backtest_reth_inflow_events import (
    COUNTERFACTUAL_CAVEAT,
    INFLOW_EVENT_BACKTEST_SCHEMA,
    verify_reth_inflow_backtest_report,
)
from scripts.build_reth_campaign_closeout import verify_campaign_closeout_report
from scripts.probe_reth_beacon_unlock_countdown import (
    MAINNET_GENESIS_TIME as BEACON_MAINNET_GENESIS_TIME,
)
from scripts.probe_reth_beacon_unlock_countdown import (
    MAINNET_GENESIS_VALIDATORS_ROOT as BEACON_MAINNET_GENESIS_ROOT,
)
from scripts.probe_reth_beacon_unlock_countdown import (
    PROBE_SCHEMA as BEACON_COUNTDOWN_SCHEMA,
)
from scripts.probe_reth_beacon_unlock_countdown import (
    probe_beacon_unlock_countdown,
    verify_beacon_unlock_countdown_report,
)
from scripts.probe_reth_deposit_pool_inflows import (
    PROBE_SCHEMA as DEPOSIT_PROBE_SCHEMA,
)
from scripts.probe_reth_deposit_pool_inflows import (
    RETH_TOKEN_ADDRESS,
    ROCKET_STORAGE_ADDRESS,
    ZERO_ADDRESS,
    compute_max_burnable_reth_wei,
    verify_reth_deposit_pool_probe_report,
)
from scripts.probe_reth_eip4895_withdrawals import (
    PROBE_SCHEMA as EIP4895_PROBE_SCHEMA,
)
from scripts.probe_reth_eip4895_withdrawals import (
    verify_eip4895_withdrawal_probe_report,
)
from scripts.probe_reth_inflow_taxonomy import (
    PROBE_SCHEMA as INFLOW_TAXONOMY_SCHEMA,
)
from scripts.probe_reth_inflow_taxonomy import (
    verify_inflow_taxonomy_probe_report,
)
from scripts.probe_reth_saturn_exit_unlocks import (
    PROBE_SCHEMA as SATURN_EXIT_UNLOCKS_SCHEMA,
)
from scripts.probe_reth_saturn_exit_unlocks import (
    verify_saturn_exit_unlock_report,
)
from scripts.probe_reth_wsteth_pools_snapshot import (
    SNAPSHOT_SCHEMA as WSTETH_POOLS_SNAPSHOT_SCHEMA,
)
from scripts.probe_reth_wsteth_pools_snapshot import (
    probe_wsteth_pools_snapshot,
    verify_wsteth_pools_snapshot_report,
)
from scripts.run_opportunity_radar import main as radar_main
from scripts.run_opportunity_radar import run_radar
from scripts.run_reth_dual_deep_2tx_osaka_drill import (
    DRILL_SCHEMA as DUAL_DEEP_2TX_DRILL_SCHEMA,
)
from scripts.run_reth_dual_deep_2tx_osaka_drill import (
    compute_drill_summary as compute_dual_2tx_drill_summary,
)
from scripts.run_reth_dual_deep_2tx_osaka_drill import (
    compute_surge_multi_base_fee_comparison as compute_dual_2tx_multi_bf,
)
from scripts.run_reth_dual_deep_2tx_osaka_drill import (
    verify_dual_deep_2tx_osaka_drill_report,
)
from scripts.run_reth_dual_deep_2tx_shadow_monitor import (
    CROSSOVER_SWEEP_SCHEMA as DUAL_DEEP_CROSSOVER_SWEEP_SCHEMA,
)
from scripts.run_reth_dual_deep_2tx_shadow_monitor import (
    build_dual_deep_2tx_crossover_sweep_report,
    verify_dual_deep_2tx_crossover_sweep_report,
)
from scripts.run_reth_whale_exit_osaka_drill import (
    DRILL_SCHEMA as WHALE_OSAKA_DRILL_SCHEMA,
)
from scripts.run_reth_whale_exit_osaka_drill import (
    compute_inventory_replacement_metrics,
    compute_multi_base_fee_comparison,
    verify_whale_exit_osaka_drill_report,
)
from scripts.scan_reth_active_minipools import (
    MULTICALL3_ADDRESS,
    verify_active_minipool_scan_report,
)
from scripts.scan_reth_active_minipools import (
    SCAN_SCHEMA as MINIPOOL_SCAN_SCHEMA,
)
from scripts.scan_reth_saturn_inflows import (
    DEFAULT_MEGAPOOL_GAS_COST as SATURN_DEFAULT_MP_GAS,
)
from scripts.scan_reth_saturn_inflows import (
    DEFAULT_NODE_DISTRIBUTOR_GAS_COST as SATURN_DEFAULT_ND_GAS,
)
from scripts.scan_reth_saturn_inflows import (
    SCAN_SCHEMA as SATURN_SCAN_SCHEMA,
)
from scripts.scan_reth_saturn_inflows import (
    verify_saturn_inflow_scan_report,
)

from .test_probe_reth_wsteth_pools_snapshot import (
    _make_tick_clock as _make_wsteth_tick_clock,
)
from .test_probe_reth_wsteth_pools_snapshot import (
    _MockMainnetRpc as _MockWstethMainnetRpc,
)
from .test_reth_burnable_collateral_regime import (
    BLOCK_26758015 as _W59_BURNABLE_BLOCK,
)
from .test_reth_burnable_collateral_regime import (
    BLOCK_26758015_DP_BALANCE_WEI as _W59_BURNABLE_DP_BAL_WEI,
)
from .test_reth_burnable_collateral_regime import (
    BLOCK_26758015_DP_NODE_BALANCE_WEI as _W59_BURNABLE_DP_NODE_WEI,
)
from .test_reth_burnable_collateral_regime import (
    BLOCK_26758015_LEGACY_EXCESS_WEI as _W59_BURNABLE_LEGACY_EXCESS_WEI,
)
from .test_reth_burnable_collateral_regime import (
    BLOCK_26758015_RETH_ETH_WEI as _W59_BURNABLE_RETH_ETH_WEI,
)
from .test_reth_burnable_collateral_regime import (
    CALIBRATED_TICK_GAS as _W59_BURNABLE_CALIBRATED_TICK_GAS,
)
from .test_reth_burnable_collateral_regime import (
    SATURN1_RESOLVED_DP as _W59_BURNABLE_SATURN1_DP,
)
from .test_reth_burnable_collateral_regime import (
    _make_cl_probe as _make_w59_burnable_cl_probe,
)
from .test_reth_burnable_collateral_regime import (
    _make_osaka_whale_drill as _make_w59_burnable_osaka_drill,
)
from .test_reth_burnable_collateral_regime import (
    _make_sealed_collateral_snapshot as _make_w59_burnable_snapshot,
)
from .test_reth_burnable_collateral_regime import (
    _make_wsteth_pools_snapshot as _make_w59_burnable_wsteth_pools,
)
from .test_reth_curve_venues import (
    _make_block_26761003_snapshot as _make_w63_curve_snapshot,
)
from .test_reth_curve_venues import (
    _make_cl_probe as _make_w63_curve_cl_probe,
)
from .test_reth_curve_venues import (
    _make_wsteth_pools_snapshot as _make_w63_curve_wsteth_pools,
)
from .test_reth_dual_deep_multiblock import (
    _build_verified_drill_report as _build_w53_verified_drill,
)
from .test_reth_dual_deep_shadow import (
    PINNED_BASE_FEE_WEI as _W54_PINNED_BASE_FEE_WEI,
)
from .test_reth_dual_deep_shadow import (
    PINNED_BLOCK as _W54_PINNED_BLOCK,
)
from .test_reth_dual_deep_shadow import (
    PINNED_BLOCK_HASH as _W54_PINNED_BLOCK_HASH,
)
from .test_reth_dual_deep_shadow import (
    _make_cl_probe as _make_w54_cl_probe,
)
from .test_reth_dual_deep_shadow import (
    _make_osaka_whale_drill as _make_w54_osaka_drill,
)
from .test_reth_dual_deep_shadow import (
    _make_perf_clock as _make_w54_perf_clock,
)
from .test_reth_dual_deep_shadow import (
    _make_wsteth_pools_snapshot as _make_w54_wsteth_pools,
)
from .test_reth_dual_deep_shadow_monitor import (
    BASE_BLOCK as _W55_MON_BASE_BLOCK,
)
from .test_reth_dual_deep_shadow_monitor import (
    RATE_REGIME_1 as _W55_MON_RATE_1,
)
from .test_reth_dual_deep_shadow_monitor import (
    _build_baseline_monitor_report_with_parity as _build_w55_monitor_with_parity,
)
from .test_reth_dual_deep_shadow_monitor import (
    _make_cl_probe as _make_w63_sweep_cl_probe,
)
from .test_reth_dual_deep_shadow_monitor import (
    _make_osaka_whale_drill as _make_w63_sweep_osaka_whale_drill,
)
from .test_reth_dual_deep_shadow_monitor import (
    _make_shadow_bundle as _make_w55_monitor_shadow_bundle,
)
from .test_reth_dual_deep_shadow_monitor import (
    _make_wsteth_pools as _make_w63_sweep_wsteth_pools,
)
from .test_reth_fluid_wsteth_probe import (
    _make_block_26761339_snapshot as _make_w64_fluid_snapshot,
)
from .test_reth_fluid_wsteth_probe import (
    _make_calibrated_surge_ekubo_and_fluid_snapshot as _make_w64_fluid_calibrated_pair,
)
from .test_reth_live_deposit_regime import (
    CALIBRATED_TICK_GAS as _W58_REGIME_CALIBRATED_TICK_GAS,
)
from .test_reth_live_deposit_regime import (
    PINNED_BLOCK as _W58_REGIME_PINNED_BLOCK,
)
from .test_reth_live_deposit_regime import (
    WAVE55_LIVE_DEPOSIT_POOL_WEI as _W58_REGIME_WAVE55_DP_WEI,
)
from .test_reth_live_deposit_regime import (
    _make_cl_probe as _make_w58_regime_cl_probe,
)
from .test_reth_live_deposit_regime import (
    _make_el_balance_watch_report as _make_w58_regime_el_watch,
)
from .test_reth_live_deposit_regime import (
    _make_osaka_whale_drill as _make_w58_regime_osaka_drill,
)
from .test_reth_live_deposit_regime import (
    _make_wsteth_pools_snapshot as _make_w58_regime_wsteth_pools,
)
from .test_reth_saturn_el_balance_watch import (
    BASE_RATE_WAD as _W56_EL_BASE_RATE_WAD,
)
from .test_reth_saturn_el_balance_watch import (
    ETH as _W56_EL_ETH,
)
from .test_reth_saturn_el_balance_watch import (
    MP_JAN12 as _W56_EL_MP_JAN12,
)
from .test_reth_saturn_el_balance_watch import (
    _build_baseline_and_cl_artifacts as _build_w56_el_baseline_and_cl,
)
from .test_reth_saturn_el_balance_watch import (
    _make_el_snapshot as _make_w56_el_snapshot,
)
from .test_reth_saturn_exit_settlement import (
    MP_0010 as _W62_EXIT_MP_0010,
)
from .test_reth_saturn_exit_settlement import (
    MP_3FE4 as _W62_EXIT_MP_3FE4,
)
from .test_reth_saturn_exit_settlement import (
    MP_39C3 as _W62_EXIT_MP_39C3,
)
from .test_reth_saturn_exit_settlement import (
    MP_5061 as _W62_EXIT_MP_5061,
)
from .test_reth_saturn_exit_settlement import (
    _build_verified_cl_artifacts as _build_w62_exit_cl_artifacts,
)
from .test_reth_saturn_exit_settlement import (
    _make_block_26759050_snapshot as _make_w62_base_snapshot,
)
from .test_reth_saturn_joint_watch import (
    BASE_RATE_WAD as _W57_JOINT_BASE_RATE_WAD,
)
from .test_reth_saturn_joint_watch import (
    ETH as _W57_JOINT_ETH,
)
from .test_reth_saturn_joint_watch import (
    HEAD_SLOT_T0 as _W57_JOINT_HEAD_SLOT_T0,
)
from .test_reth_saturn_joint_watch import (
    HEAD_SLOT_T1 as _W57_JOINT_HEAD_SLOT_T1,
)
from .test_reth_saturn_joint_watch import (
    HEAD_SLOT_T2 as _W57_JOINT_HEAD_SLOT_T2,
)
from .test_reth_saturn_joint_watch import (
    MP_JAN12 as _W57_JOINT_MP_JAN12,
)
from .test_reth_saturn_joint_watch import (
    _default_4mp_beacon_vals as _w57_joint_4mp_beacon_vals,
)
from .test_reth_saturn_joint_watch import (
    _default_4mp_specs as _w57_joint_4mp_specs,
)
from .test_reth_saturn_joint_watch import (
    _FakeClock as _W57JointFakeClock,
)
from .test_reth_saturn_joint_watch import (
    _make_el_snapshot as _make_w57_joint_el_snapshot,
)
from .test_reth_saturn_joint_watch import (
    _make_exit_unlocks_report as _make_w57_joint_exit_unlocks,
)
from .test_reth_saturn_joint_watch import (
    _make_mock_beacon_http as _make_w57_joint_beacon_http,
)
from .test_reth_saturn_unlock_calendar import (
    MAINNET_HEAD_SLOT as _CAL_HEAD_SLOT,
)
from .test_reth_saturn_unlock_calendar import (
    _addr as _cal_addr,
)
from .test_reth_saturn_unlock_calendar import (
    _beacon_val as _cal_beacon_val,
)
from .test_reth_saturn_unlock_calendar import (
    _cred_01 as _cal_cred_01,
)
from .test_reth_saturn_unlock_calendar import (
    _exit_val as _cal_exit_val,
)
from .test_reth_saturn_unlock_calendar import (
    _make_beacon_countdown_report as _make_cal_beacon_report,
)
from .test_reth_saturn_unlock_calendar import (
    _make_exit_unlocks_report as _make_cal_exit_report,
)
from .test_reth_saturn_unlock_calendar import (
    _pubkey as _cal_pubkey,
)
from .test_reth_saturn_unlock_watcher import (
    MAINNET_HEAD_SLOT_T0 as _W55_SAT_SLOT_T0,
)
from .test_reth_saturn_unlock_watcher import (
    MAINNET_HEAD_SLOT_T1 as _W55_SAT_SLOT_T1,
)
from .test_reth_saturn_unlock_watcher import (
    MP_JAN12 as _W55_SAT_MP_JAN12,
)
from .test_reth_saturn_unlock_watcher import (
    MP_JAN14 as _W55_SAT_MP_JAN14,
)
from .test_reth_saturn_unlock_watcher import (
    _build_saturn_three_cluster_pair as _build_w55_saturn_three_cluster_pair,
)
from .test_reth_tri_deep_3tx_pbs import (
    _make_fluid_probe_report as _make_w65_3tx_fluid_probe,
)
from .test_reth_tri_deep_3tx_pbs import (
    _make_tri_deep_eval_report as _make_w65_3tx_tri_eval,
)
from .test_reth_tri_deep_3tx_pbs import (
    _reseal_report as _reseal_w65_3tx_report,
)
from .test_reth_tri_deep_curve_eval import (
    BLOCK_SWEEP as _W64_TRI_BLOCK_SWEEP,
)
from .test_reth_tri_deep_curve_eval import (
    BLOCK_SWEEP_HASH as _W64_TRI_BLOCK_SWEEP_HASH,
)
from .test_reth_tri_deep_curve_eval import (
    _make_baseline_bundle as _make_w64_tri_baseline_bundle,
)
from .test_reth_tri_deep_curve_eval import (
    _make_cl_probe as _make_w64_tri_cl_probe,
)
from .test_reth_tri_deep_curve_eval import (
    _make_curve_venues_report as _make_w64_tri_curve_venues,
)
from .test_reth_tri_deep_curve_eval import (
    _make_wsteth_pools_snapshot as _make_w64_tri_wsteth_pools,
)
from .test_reth_tri_deep_fluid_disjoint import (
    _make_baseline_four_bundle as _make_w65_disjoint_four_bundle,
)
from .test_reth_tri_deep_fluid_monitor import (
    _make_companion_eval as _make_w66_monitor_companion_eval,
)
from .test_reth_tri_deep_fluid_monitor import (
    _make_keep_incumbent_eval as _make_w66_monitor_keep_eval,
)
from .test_reth_tri_deep_fluid_monitor import (
    _make_monolithic_curve_eval as _make_w66_monitor_mono_eval,
)
from .test_run_reth_dual_deep_2tx_shadow_monitor import (
    _build_matching_multi_surge_osaka_drill as _build_w63_matching_osaka_drill,
)
from .test_run_reth_dual_deep_2tx_shadow_monitor import (
    _reseal_sweep_report as _reseal_w63_sweep_report,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_opportunity_radar_synthetic_end_to_end_and_console_api(tmp_path: Path) -> None:
    out_dir = tmp_path / "radar-synth"
    now_ms = 1_795_000_000_000
    exit_code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            str(now_ms),
            "--bench-iters",
            "10",
        ]
    )
    assert exit_code == 0

    report_bytes = (out_dir / "radar_report.json").read_bytes()
    manifest_bytes = (out_dir / "evidence_manifest.json").read_bytes()
    report = json.loads(report_bytes)
    manifest = json.loads(manifest_bytes)

    assert report["schema_version"] == "oasis-opportunity-radar-v2"
    assert report["execution_eligible"] is False
    assert manifest["execution_eligible"] is False
    assert manifest["radar_report_sha256"] == sha256_hex(report_bytes)

    rust_sec = report["rust_fastpath_and_atomic_executor"]
    assert rust_sec["cycles_evaluated"] == 6
    assert rust_sec["candidates_found"] >= 1
    assert int(rust_sec["top_candidate"]["net_profit"]) > 0
    assert rust_sec["differential"]["bit_exact"] is True
    assert rust_sec["differential"]["mismatches"] == 0
    assert rust_sec["atomic_executor_bundle"]["calldata_bytes"] > 4
    assert rust_sec["atomic_executor_bundle"]["revert_budget_status"] == "active"

    evm_liq_sec = report["evm_log_state_sync_and_liquidation"]
    assert evm_liq_sec["sync_events_applied"] == 2
    assert evm_liq_sec["reorg_detected"] is True
    assert evm_liq_sec["rollback_restored_head"] is True
    assert evm_liq_sec["liquidation_candidates_found"] >= 1
    assert evm_liq_sec["top_liquidation"]["net_profit_debt_raw"] > 0
    assert evm_liq_sec["execution_eligible"] is False

    base_time_sec = report["base_time_predeploy_verification"]
    assert base_time_sec["status"] == "synthetic_verified"
    assert base_time_sec["header_matches_predeploy"] is True
    assert base_time_sec["requests_used"] == 3
    assert base_time_sec["execution_eligible"] is False

    eqn_sec = report["eqn_intelligence_and_launchpad_gate"]
    assert eqn_sec["eqn_news"]["status"] == "synthetic_replay"
    assert eqn_sec["eqn_news"]["catalog_channels"] == 14
    assert eqn_sec["eqn_news"]["risk_freeze_count"] == 1
    assert eqn_sec["eqn_news"]["frozen_symbols"] == ["BAD"]
    assert len(eqn_sec["eqn_news"]["nominated_verified_addresses"]) == 1
    assert len(eqn_sec["eqn_news"]["top_items"]) == 2
    assert eqn_sec["launchpad_safety_gate"]["all_expected_statuses_ok"] is True
    assert eqn_sec["launchpad_safety_gate"]["spot_agent_gate_drill"]["parity_ok"] is True

    intent_sec = report["uniswapx_dutch_v3_intent_shadow"]
    assert intent_sec["deprecated_priority_reactor_rejected"] is True
    assert intent_sec["approved"] is True
    assert intent_sec["worst_case_net_usd_micros"] > 0
    assert intent_sec["live_orderbook_poll"]["status"] == "synthetic_skip"
    assert intent_sec["execution_eligible"] is False

    cross_sec = report["aleph_cross_venue_and_saga"]
    assert cross_sec["aleph_shm_v12"]["cross_language_match"] is True
    assert cross_sec["cex_dex_lead_lag"]["approved"] is True
    assert cross_sec["funding_basis"]["approved"] is True
    assert cross_sec["hedge_group_saga"]["ack_generated_hedge"] is False
    assert cross_sec["hedge_group_saga"]["first_fill_generated_hedge"] is True
    assert cross_sec["hedge_group_saga"]["duplicate_fill_was_noop"] is True
    assert cross_sec["hedge_group_saga"]["halted_cleanly"] is True

    port_sec = report["stage7_portfolio_allocator"]
    assert port_sec["execution_eligible"] is False
    assert port_sec["segregated_reserves_usd_micros"] == 150_000_000
    assert port_sec["deployable_budget_usd_micros"] == 350_000_000
    decisions = {d["strategy_id"]: d for d in port_sec["decisions"]}
    assert decisions["base_launchpad_unvetted_legacy"]["action"] == "scale_to_zero"
    assert decisions["base_launchpad_unvetted_legacy"]["target_usd_micros"] == 0

    # End-to-end compatibility check against the FastAPI /api/v1/radar/* read model
    cfg_path = tmp_path / "server.toml"
    ops_db = tmp_path / "ops.db"
    cfg_path.write_text(
        f'ops_token_required = false\n[databases]\nops = "{ops_db}"\nradar_run = "{out_dir}"\n',
        encoding="utf-8",
    )
    cfg = load_server_config(cfg_path)
    app = create_app(replace(cfg, databases=replace(cfg.databases, radar_run=out_dir)))
    with TestClient(app) as client:
        r_sum = client.get("/api/v1/radar/summary")
        assert r_sum.status_code == 200
        assert r_sum.json()["engine_count"] == 7
        assert r_sum.json()["portfolio_available"] is True

        r_cat = client.get("/api/v1/radar/catalysts", params={"actionable_only": "true"})
        assert r_cat.status_code == 200
        assert len(r_cat.json()["items"]) == 1
        assert r_cat.json()["items"][0]["id"] == "radar-synth-oi-1"

        r_eng = client.get("/api/v1/radar/engines")
        assert r_eng.status_code == 200
        assert "base_time_predeploy_verification" in r_eng.json()["engines"]

        r_port = client.get("/api/v1/radar/portfolio")
        assert r_port.status_code == 200
        assert r_port.json()["available"] is True
        assert r_port.json()["portfolio"]["report_sha256"] == port_sec["report_sha256"]

    # Exclusive file guard: rerunning into same out_dir refuses overwrite
    rerun_code = radar_main(["--mode", "synthetic", "--out", str(out_dir), "--now-ms", str(now_ms)])
    assert rerun_code == 2


def test_opportunity_radar_public_shadow_handles_mock_upstreams_and_unreachable_ssh(
    tmp_path: Path,
) -> None:
    now_ms = 1_795_000_000_000

    def _eqn_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="upstream unavailable")

    def _ux_transport(_url: str, _timeout: float) -> bytes:
        return b'{"orders": []}'

    def _rpc_fail(_url: str, _body: bytes, _timeout: float) -> bytes:
        raise OSError("rpc unreachable in unit test")

    with EqnClient(
        max_requests=1,
        timeout_s=2.0,
        transport=httpx.MockTransport(_eqn_handler),
    ) as client:
        ux_client = UniswapXOrderbookClient(max_requests=1, transport=_ux_transport)
        out_dir = tmp_path / "radar-shadow-degraded"
        manifest = run_radar(
            mode="public-shadow",
            out_dir=out_dir,
            ssh_host="nonexistent-aleph-alias-for-test",
            now_ms=now_ms,
            bench_iters=5,
            eqn_client=client,
            base_time_transport=_rpc_fail,
            uniswapx_client=ux_client,
        )

    assert manifest["execution_eligible"] is False
    report = json.loads((out_dir / "radar_report.json").read_text())
    assert report["eqn_intelligence_and_launchpad_gate"]["eqn_news"]["status"] == "error"
    assert report["base_time_predeploy_verification"]["status"] == "error"
    assert report["uniswapx_dutch_v3_intent_shadow"]["live_orderbook_poll"]["status"] == "ok"
    assert report["uniswapx_dutch_v3_intent_shadow"]["live_orderbook_poll"]["order_count"] == 0
    assert report["aleph_cross_venue_and_saga"]["remote_lakehouse_probe"]["probed"] is True
    assert report["aleph_cross_venue_and_saga"]["remote_lakehouse_probe"]["reachable"] is False


def test_opportunity_radar_cli_subprocess(tmp_path: Path) -> None:
    out_dir = tmp_path / "cli-out"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.run_opportunity_radar",
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795000000000",
            "--bench-iters",
            "5",
        ],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "execution_eligible=false" in proc.stdout
    assert (out_dir / "radar_report.json").is_file()


def _seal_report(body: dict[str, Any]) -> bytes:
    sealed = {**body, "report_sha256": sha256_hex(canonical_json(body))}
    return canonical_json(sealed) + b"\n"


def _sample_minipool_oracle_body() -> dict[str, Any]:
    return {
        "schema": "oasis.reth-minipool-oracle-backtest.v1",
        "chain_id": 1,
        "shadow_report_sha256": sha256_hex(b"shadow-minipool"),
        "shadow_file_sha256": sha256_hex(b"shadow-minipool-file"),
        "session_status": "complete",
        "blocks_observed": 120,
        "blocks_with_withdrawals": 118,
        "total_parent_withdrawals": 1_820,
        "share_source": "onchain_multicall_verified",
        "share_source_counts": {"onchain_multicall_verified": 14},
        "strictly_causal_onchain_verified": True,
        "evaluation": {
            "scope": "parent_block_minipool_withdrawal_burn_quantity_oracle",
            "transactions": 14,
            "compared_parent_transactions": 14,
            "missing_parent_transactions": 0,
            "shared_balance_transactions": 0,
            "floor": {"observations": 14, "exact_hits": 11},
            "any_candidate": {"observations": 14, "exact_hits": 13},
            "natural_32": {"observations": 14, "exact_hits": 2},
            "comparison_vs_static": {
                "oracle_floor_exact_hits": 11,
                "oracle_any_candidate_exact_hits": 13,
                "natural_32_exact_hits": 2,
            },
            "counts_toward_direct_5bps_gate": False,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
        },
        "requests_used": 0,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _sample_wsteth_forward_body(*, include_natural_v4: bool = True) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema": "oasis.reth-wsteth-forward-replay.v1",
        "chain_id": 1,
        "requests_used": 0,
        "expected_plan_sha256": sha256_hex(b"wsteth-plan"),
        "plan_pin_matched": True,
        "blocks_verified": 60,
        "parent_child_pairs": 59,
        "timely_publication_confirmed_pairs": 58,
        "late_quote_pairs": 0,
        "publication_unconfirmed_pairs": 1,
        "two_hop_validation": {
            "threshold_bps": 5,
            "total_two_hop_fills": 2,
            "timely_two_hop_fills": 2,
            "parent_predicted_exact_hits": {
                "count": 1,
                "counts_toward_two_hop_threshold": True,
                "counts_toward_direct_5bps_gate": False,
                "execution_eligible": False,
                "release_permitted": False,
                "promotion_evaluated": False,
            },
            "counts_toward_direct_5bps_gate": False,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
        },
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    if include_natural_v4:
        body["natural_v4_swap_validation"] = {
            "threshold_bps": 5,
            "total_natural_buys": 3,
            "timely_paired_buys": 3,
            "median_leg2_error_bps": {"numerator": "0", "denominator": "1"},
            "max_leg2_error_bps": {"numerator": "2", "denominator": "1"},
            "by_pool": {
                "0x" + "5a" * 32: {
                    "total_natural_buys": 1,
                    "timely_paired_buys": 1,
                    "median_leg2_error_bps": {"numerator": "0", "denominator": "1"},
                    "max_leg2_error_bps": {"numerator": "0", "denominator": "1"},
                    "counts_toward_direct_5bps_gate": False,
                    "counts_toward_two_hop_threshold": False,
                    "execution_eligible": False,
                    "release_permitted": False,
                    "promotion_evaluated": False,
                },
                "0x" + "f2" * 32: {
                    "total_natural_buys": 2,
                    "timely_paired_buys": 2,
                    "median_leg2_error_bps": {"numerator": "1", "denominator": "1"},
                    "max_leg2_error_bps": {"numerator": "2", "denominator": "1"},
                    "counts_toward_direct_5bps_gate": False,
                    "counts_toward_two_hop_threshold": False,
                    "execution_eligible": False,
                    "release_permitted": False,
                    "promotion_evaluated": False,
                },
            },
            "counts_toward_direct_5bps_gate": False,
            "counts_toward_two_hop_threshold": False,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
        }
    return body


def test_opportunity_radar_ingests_minipool_oracle_and_wsteth_forward_reports(
    tmp_path: Path,
) -> None:
    minipool_body = _sample_minipool_oracle_body()
    wsteth_body = _sample_wsteth_forward_body(include_natural_v4=True)
    minipool_path = tmp_path / "minipool_oracle.json"
    wsteth_path = tmp_path / "wsteth_forward.json"
    minipool_path.write_bytes(_seal_report(minipool_body))
    wsteth_path.write_bytes(_seal_report(wsteth_body))

    expected_minipool_sha = sha256_hex(canonical_json(minipool_body))
    expected_wsteth_sha = sha256_hex(canonical_json(wsteth_body))

    out_dir = tmp_path / "radar-wave28"
    now_ms = 1_795_000_000_000
    exit_code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            str(now_ms),
            "--bench-iters",
            "5",
            "--reth-minipool-oracle-json",
            str(minipool_path),
            "--reth-wsteth-forward-json",
            str(wsteth_path),
        ]
    )
    assert exit_code == 0

    report = json.loads((out_dir / "radar_report.json").read_bytes())
    manifest = json.loads((out_dir / "evidence_manifest.json").read_bytes())
    assert manifest["reth_minipool_oracle_sha256"] == expected_minipool_sha
    assert manifest["reth_wsteth_forward_sha256"] == expected_wsteth_sha
    assert report["execution_eligible"] is False

    mp = report["reth_minipool_oracle"]
    assert mp["available"] is True
    assert mp["schema"] == "oasis.reth-minipool-oracle-backtest.v1"
    assert mp["report_sha256"] == expected_minipool_sha
    assert mp["share_source"] == "onchain_multicall_verified"
    assert mp["strictly_causal_onchain_verified"] is True
    assert mp["transactions"] == 14
    assert mp["floor_exact_hits"] == 11
    assert mp["any_candidate_exact_hits"] == 13
    assert mp["natural_32_exact_hits"] == 2
    assert mp["counts_toward_direct_5bps_gate"] is False
    assert mp["execution_eligible"] is False
    assert mp["release_permitted"] is False
    assert mp["promotion_evaluated"] is False

    wf = report["reth_wsteth_forward"]
    assert wf["available"] is True
    assert wf["schema"] == "oasis.reth-wsteth-forward-replay.v1"
    assert wf["report_sha256"] == expected_wsteth_sha
    assert wf["blocks_verified"] == 60
    assert wf["timely_publication_confirmed_pairs"] == 58
    assert wf["total_two_hop_fills"] == 2
    assert wf["parent_predicted_exact_hits"] == 1
    assert wf["counts_toward_direct_5bps_gate"] is False
    assert wf["execution_eligible"] is False
    assert wf["release_permitted"] is False
    assert wf["promotion_evaluated"] is False

    nat = wf["natural_v4_swap_validation"]
    assert nat is not None
    assert nat["total_natural_buys"] == 3
    assert nat["timely_paired_buys"] == 3
    assert nat["median_leg2_error_bps"] == {"numerator": "0", "denominator": "1"}
    assert nat["max_leg2_error_bps"] == {"numerator": "2", "denominator": "1"}
    assert nat["counts_toward_direct_5bps_gate"] is False
    assert nat["counts_toward_two_hop_threshold"] is False
    assert nat["execution_eligible"] is False
    assert nat["release_permitted"] is False
    assert nat["promotion_evaluated"] is False

    # Verify full compatibility with FastAPI /api/v1/radar/* read model without legacy flags.
    cfg_path = tmp_path / "server.toml"
    ops_db = tmp_path / "ops.db"
    cfg_path.write_text(
        f'ops_token_required = false\n[databases]\nops = "{ops_db}"\nradar_run = "{out_dir}"\n',
        encoding="utf-8",
    )
    cfg = load_server_config(cfg_path)
    app = create_app(replace(cfg, databases=replace(cfg.databases, radar_run=out_dir)))
    with TestClient(app) as client:
        r_sum = client.get("/api/v1/radar/summary")
        assert r_sum.status_code == 200
        assert r_sum.json()["engine_count"] == 9
        assert "reth_minipool_oracle" in r_sum.json()["engine_names"]
        assert "reth_wsteth_forward" in r_sum.json()["engine_names"]

        r_mp = client.get("/api/v1/radar/engines", params={"name": "reth_minipool_oracle"})
        assert r_mp.status_code == 200
        assert r_mp.json()["engines"]["reth_minipool_oracle"]["floor_exact_hits"] == 11

        r_wf = client.get("/api/v1/radar/engines", params={"name": "reth_wsteth_forward"})
        assert r_wf.status_code == 200
        assert (
            r_wf.json()["engines"]["reth_wsteth_forward"]["natural_v4_swap_validation"][
                "timely_paired_buys"
            ]
            == 3
        )

        r_reth = client.get("/api/v1/radar/reth-burn")
        assert r_reth.status_code == 200
        assert r_reth.json()["available"] is False

    # Verify wstETH forward without natural_v4_swap_validation ingests cleanly with None.
    wsteth_plain_body = _sample_wsteth_forward_body(include_natural_v4=False)
    wsteth_plain_path = tmp_path / "wsteth_plain.json"
    wsteth_plain_path.write_bytes(_seal_report(wsteth_plain_body))
    out_plain = tmp_path / "radar-wave27-plain"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_plain),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-wsteth-forward-json",
                str(wsteth_plain_path),
            ]
        )
        == 0
    )
    plain_report = json.loads((out_plain / "radar_report.json").read_bytes())
    assert "reth_minipool_oracle" not in plain_report
    assert plain_report["reth_wsteth_forward"]["natural_v4_swap_validation"] is None


@pytest.mark.parametrize(
    "tamper_case",
    [
        "minipool_tampered_sha256",
        "wsteth_tampered_sha256",
        "minipool_wrong_schema",
        "wsteth_wrong_schema",
        "minipool_execution_eligible_true",
        "wsteth_release_permitted_true",
        "minipool_direct_gate_true",
        "wsteth_direct_gate_true",
        "wsteth_natural_two_hop_threshold_true",
        "wsteth_promotion_evaluated_true",
        "minipool_symlink",
        "wsteth_float_literal",
    ],
)
def test_opportunity_radar_refuses_tampered_wrong_schema_or_authorizing_wave27_28_reports(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    mp_body = copy.deepcopy(_sample_minipool_oracle_body())
    wf_body = copy.deepcopy(_sample_wsteth_forward_body(include_natural_v4=True))
    mp_path = tmp_path / f"mp_{tamper_case}.json"
    wf_path = tmp_path / f"wf_{tamper_case}.json"
    mp_path.write_bytes(_seal_report(mp_body))
    wf_path.write_bytes(_seal_report(wf_body))

    if tamper_case == "minipool_tampered_sha256":
        raw = json.loads(mp_path.read_bytes())
        raw["evaluation"]["transactions"] = 999
        mp_path.write_bytes(canonical_json(raw))
    elif tamper_case == "wsteth_tampered_sha256":
        raw = json.loads(wf_path.read_bytes())
        raw["blocks_verified"] = 999
        wf_path.write_bytes(canonical_json(raw))
    elif tamper_case == "minipool_wrong_schema":
        mp_body["schema"] = "oasis.reth-wrong.v1"
        mp_path.write_bytes(_seal_report(mp_body))
    elif tamper_case == "wsteth_wrong_schema":
        wf_body["schema"] = "oasis.reth-wrong.v1"
        wf_path.write_bytes(_seal_report(wf_body))
    elif tamper_case == "minipool_execution_eligible_true":
        mp_body["execution_eligible"] = True
        mp_path.write_bytes(_seal_report(mp_body))
    elif tamper_case == "wsteth_release_permitted_true":
        wf_body["release_permitted"] = True
        wf_path.write_bytes(_seal_report(wf_body))
    elif tamper_case == "minipool_direct_gate_true":
        mp_body["counts_toward_direct_5bps_gate"] = True
        mp_path.write_bytes(_seal_report(mp_body))
    elif tamper_case == "wsteth_direct_gate_true":
        wf_body["counts_toward_direct_5bps_gate"] = True
        wf_path.write_bytes(_seal_report(wf_body))
    elif tamper_case == "wsteth_natural_two_hop_threshold_true":
        wf_body["natural_v4_swap_validation"]["counts_toward_two_hop_threshold"] = True
        wf_path.write_bytes(_seal_report(wf_body))
    elif tamper_case == "wsteth_promotion_evaluated_true":
        wf_body["promotion_evaluated"] = True
        wf_path.write_bytes(_seal_report(wf_body))
    elif tamper_case == "minipool_symlink":
        real = tmp_path / f"mp_real_{tamper_case}.json"
        mp_path.replace(real)
        mp_path.symlink_to(real)
    elif tamper_case == "wsteth_float_literal":
        wf_path.write_bytes(
            b'{"schema":"oasis.reth-wsteth-forward-replay.v1",'
            b'"execution_eligible":false,"release_permitted":false,"x":1.5}'
        )

    out_dir = tmp_path / f"refused-{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795000000000",
            "--bench-iters",
            "5",
            "--reth-minipool-oracle-json",
            str(mp_path),
            "--reth-wsteth-forward-json",
            str(wf_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _assert_no_floats(value: object) -> None:
    assert type(value) is not float
    if isinstance(value, dict):
        for child in value.values():
            _assert_no_floats(child)
    elif isinstance(value, list):
        for child in value:
            _assert_no_floats(child)


def _sample_route_arbiter_analysis_body() -> dict[str, Any]:
    return {
        "schema": "oasis.reth-route-arbiter-analysis.v1",
        "chain_id": 1,
        "requests_used": 0,
        "overlap_blocks_count": 12,
        "overlap_block_numbers": list(range(26_733_300, 26_733_312)),
        "summary": {
            "blocks_evaluated": 180,
            "eligible_blocks": 176,
            "route_win_counts": {
                "direct_single": 54,
                "direct_split": 0,
                "light_inventory": 40,
                "none": 4,
                "wsteth_two_hop": 82,
            },
            "median_max_bid_capacity_wei": 120_000_000_000_000,
            "median_policy_max_bribe_wei": 114_000_000_000_000,
        },
        "family_crossovers": {
            "direct_single__vs__light_inventory": {
                "blocks_compared": 12,
                "crossover_blocks": 12,
                "median_crossover_gwei_exact": {
                    "numerator": 1_543_374,
                    "denominator": 1_000_000,
                },
                "median_crossover_gwei_decimal": "1.543374",
            },
            "direct_single__vs__wsteth_two_hop": {
                "blocks_compared": 12,
                "crossover_blocks": 10,
                "median_crossover_gwei_exact": {
                    "numerator": 334_616_025,
                    "denominator": 1_000_000_000,
                },
                "median_crossover_gwei_decimal": "0.334616025",
            },
            "direct_split__vs__light_inventory": {
                "blocks_compared": 12,
                "crossover_blocks": 0,
                "median_crossover_gwei_exact": None,
                "median_crossover_gwei_decimal": None,
            },
            "light_inventory__vs__wsteth_two_hop": {
                "blocks_compared": 12,
                "crossover_blocks": 12,
                "median_crossover_gwei_exact": {
                    "numerator": 454_371,
                    "denominator": 1_000_000,
                },
                "median_crossover_gwei_decimal": "0.454371",
            },
        },
        "anti_self_bid_ledger": {
            "admitted_count": 176,
            "replaced_count": 0,
            "locked_count": 176,
            "released_count": 0,
            "active_reservations": 176,
            "active_pool_locks": 176,
            "rejected_counts": {"no_eligible_route": 4},
            "self_bid_collisions_prevented": 0,
            "self_bid_collisions_admitted": 0,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        },
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _sample_joint_arbiter_replay_body() -> dict[str, Any]:
    return {
        "schema": "oasis.reth-joint-arbiter-replay.v1",
        "chain_id": 1,
        "requests_used": 0,
        "blocks_verified": 45,
        "overlap_blocks_count": 45,
        "route_win_counts": {
            "direct_single": 14,
            "direct_split": 0,
            "light_inventory": 0,
            "none": 1,
            "wsteth_two_hop": 30,
        },
        "family_crossovers": {
            "direct_single__vs__wsteth_two_hop": {
                "blocks_compared": 45,
                "crossover_blocks": 41,
                "median_crossover_gwei_exact": {
                    "numerator": 389_125_000,
                    "denominator": 1_000_000_000,
                },
                "median_crossover_gwei_decimal": "0.389125",
            },
        },
        "anti_self_bid_ledger": {
            "admitted_count": 44,
            "replaced_count": 2,
            "self_bid_collisions_prevented": 3,
            "self_bid_collisions_admitted": 0,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        },
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def test_opportunity_radar_ingests_route_arbiter_both_schemas_and_omission_compat(
    tmp_path: Path,
) -> None:
    now_ms = 1_795_000_000_000

    # 1. Omission backward-compatibility: omitting --reth-route-arbiter-json omits section/hash.
    out_plain = tmp_path / "radar-no-arbiter"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_plain),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
            ]
        )
        == 0
    )
    plain_report = json.loads((out_plain / "radar_report.json").read_bytes())
    plain_manifest = json.loads((out_plain / "evidence_manifest.json").read_bytes())
    assert "reth_route_arbiter" not in plain_report
    assert "reth_route_arbiter_sha256" not in plain_manifest

    # 2. Ingest oasis.reth-route-arbiter-analysis.v1 + verify FastAPI /api/v1/radar/*.
    analysis_body = _sample_route_arbiter_analysis_body()
    analysis_path = tmp_path / "arbiter_analysis.json"
    analysis_path.write_bytes(_seal_report(analysis_body))
    expected_analysis_sha = sha256_hex(canonical_json(analysis_body))

    out_analysis = tmp_path / "radar-arbiter-analysis"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_analysis),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-route-arbiter-json",
                str(analysis_path),
            ]
        )
        == 0
    )
    rep_a = json.loads((out_analysis / "radar_report.json").read_bytes())
    man_a = json.loads((out_analysis / "evidence_manifest.json").read_bytes())
    assert man_a["reth_route_arbiter_sha256"] == expected_analysis_sha
    assert rep_a["execution_eligible"] is False

    arb_a = rep_a["reth_route_arbiter"]
    _assert_no_floats(arb_a)
    assert arb_a == {
        "available": True,
        "schema": "oasis.reth-route-arbiter-analysis.v1",
        "report_sha256": expected_analysis_sha,
        "blocks_evaluated": 180,
        "overlap_blocks_count": 12,
        "route_win_counts": {
            "direct_single": 54,
            "direct_split": 0,
            "light_inventory": 40,
            "none": 4,
            "wsteth_two_hop": 82,
        },
        "self_bid_collisions_admitted": 0,
        "crossover_medians_gwei": {
            "direct_single__vs__light_inventory": "1.543374",
            "direct_single__vs__wsteth_two_hop": "0.334616025",
            "light_inventory__vs__wsteth_two_hop": "0.454371",
        },
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }

    cfg_path = tmp_path / "server_analysis.toml"
    ops_db = tmp_path / "ops_analysis.db"
    cfg_path.write_text(
        f'ops_token_required = false\n[databases]\nops = "{ops_db}"\n'
        f'radar_run = "{out_analysis}"\n',
        encoding="utf-8",
    )
    cfg = load_server_config(cfg_path)
    app = create_app(replace(cfg, databases=replace(cfg.databases, radar_run=out_analysis)))
    with TestClient(app) as client:
        r_sum = client.get("/api/v1/radar/summary")
        assert r_sum.status_code == 200
        assert r_sum.json()["engine_count"] == 8
        assert "reth_route_arbiter" in r_sum.json()["engine_names"]

        r_eng = client.get("/api/v1/radar/engines", params={"name": "reth_route_arbiter"})
        assert r_eng.status_code == 200
        assert r_eng.json()["engines"]["reth_route_arbiter"]["blocks_evaluated"] == 180
        assert (
            r_eng.json()["engines"]["reth_route_arbiter"]["crossover_medians_gwei"][
                "direct_single__vs__wsteth_two_hop"
            ]
            == "0.334616025"
        )

    # 3. Ingest oasis.reth-joint-arbiter-replay.v1 alongside minipool oracle & wsteth forward!
    joint_body = _sample_joint_arbiter_replay_body()
    joint_path = tmp_path / "joint_arbiter_replay.json"
    joint_path.write_bytes(_seal_report(joint_body))
    expected_joint_sha = sha256_hex(canonical_json(joint_body))

    mp_path = tmp_path / "mp_joint.json"
    wf_path = tmp_path / "wf_joint.json"
    mp_path.write_bytes(_seal_report(_sample_minipool_oracle_body()))
    wf_path.write_bytes(_seal_report(_sample_wsteth_forward_body(include_natural_v4=True)))

    out_joint = tmp_path / "radar-joint-arbiter"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_joint),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-minipool-oracle-json",
                str(mp_path),
                "--reth-wsteth-forward-json",
                str(wf_path),
                "--reth-route-arbiter-json",
                str(joint_path),
            ]
        )
        == 0
    )
    rep_j = json.loads((out_joint / "radar_report.json").read_bytes())
    man_j = json.loads((out_joint / "evidence_manifest.json").read_bytes())
    assert man_j["reth_route_arbiter_sha256"] == expected_joint_sha

    arb_j = rep_j["reth_route_arbiter"]
    _assert_no_floats(arb_j)
    assert arb_j["available"] is True
    assert arb_j["schema"] == "oasis.reth-joint-arbiter-replay.v1"
    assert arb_j["report_sha256"] == expected_joint_sha
    assert arb_j["blocks_evaluated"] == 45
    assert arb_j["overlap_blocks_count"] == 45
    assert arb_j["route_win_counts"]["wsteth_two_hop"] == 30
    assert arb_j["self_bid_collisions_admitted"] == 0
    assert arb_j["crossover_medians_gwei"] == {"direct_single__vs__wsteth_two_hop": "0.389125"}
    assert arb_j["counts_toward_direct_5bps_gate"] is False
    assert arb_j["execution_eligible"] is False
    assert arb_j["release_permitted"] is False
    assert arb_j["promotion_evaluated"] is False

    app_j = create_app(replace(cfg, databases=replace(cfg.databases, radar_run=out_joint)))
    with TestClient(app_j) as client:
        r_sum_j = client.get("/api/v1/radar/summary")
        assert r_sum_j.status_code == 200
        assert r_sum_j.json()["engine_count"] == 10
        assert "reth_route_arbiter" in r_sum_j.json()["engine_names"]


@pytest.mark.parametrize(
    "tamper_case",
    [
        "analysis_tampered_sha256",
        "joint_tampered_sha256",
        "wrong_schema",
        "execution_eligible_true",
        "release_permitted_true",
        "promotion_evaluated_true",
        "direct_gate_true",
        "nested_ledger_execution_eligible_true",
        "float_literal",
        "symlink",
        "missing_file",
        "malformed_json",
        "overlap_exceeds_blocks",
        "negative_route_win_count",
        "bool_route_win_count",
        "win_counts_exceed_blocks",
        "negative_collisions",
        "bool_collisions",
        "bad_crossover_gwei_string",
        "crossover_median_with_zero_blocks",
    ],
)
def test_opportunity_radar_refuses_tampered_or_invalid_route_arbiter_reports(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    arb_path = tmp_path / f"arb_{tamper_case}.json"
    body = (
        copy.deepcopy(_sample_joint_arbiter_replay_body())
        if tamper_case == "joint_tampered_sha256"
        else copy.deepcopy(_sample_route_arbiter_analysis_body())
    )

    if tamper_case == "analysis_tampered_sha256":
        sealed = json.loads(_seal_report(body))
        sealed["overlap_blocks_count"] = 99
        arb_path.write_bytes(canonical_json(sealed))
    elif tamper_case == "joint_tampered_sha256":
        sealed = json.loads(_seal_report(body))
        sealed["blocks_verified"] = 99
        arb_path.write_bytes(canonical_json(sealed))
    elif tamper_case == "wrong_schema":
        body["schema"] = "oasis.reth-arbiter-unknown.v1"
        arb_path.write_bytes(_seal_report(body))
    elif tamper_case == "execution_eligible_true":
        body["execution_eligible"] = True
        arb_path.write_bytes(_seal_report(body))
    elif tamper_case == "release_permitted_true":
        body["release_permitted"] = True
        arb_path.write_bytes(_seal_report(body))
    elif tamper_case == "promotion_evaluated_true":
        body["promotion_evaluated"] = True
        arb_path.write_bytes(_seal_report(body))
    elif tamper_case == "direct_gate_true":
        body["counts_toward_direct_5bps_gate"] = True
        arb_path.write_bytes(_seal_report(body))
    elif tamper_case == "nested_ledger_execution_eligible_true":
        body["anti_self_bid_ledger"]["execution_eligible"] = True
        arb_path.write_bytes(_seal_report(body))
    elif tamper_case == "float_literal":
        arb_path.write_bytes(
            b'{"schema":"oasis.reth-joint-arbiter-replay.v1",'
            b'"execution_eligible":false,"release_permitted":false,'
            b'"promotion_evaluated":false,"counts_toward_direct_5bps_gate":false,'
            b'"median_gwei":0.45}'
        )
    elif tamper_case == "symlink":
        real = tmp_path / f"arb_real_{tamper_case}.json"
        real.write_bytes(_seal_report(body))
        arb_path.symlink_to(real)
    elif tamper_case == "missing_file":
        pass  # Do not create arb_path.
    elif tamper_case == "malformed_json":
        arb_path.write_bytes(b"{not valid json")
    elif tamper_case == "overlap_exceeds_blocks":
        body["overlap_blocks_count"] = 181
        arb_path.write_bytes(_seal_report(body))
    elif tamper_case == "negative_route_win_count":
        body["summary"]["route_win_counts"]["direct_single"] = -1
        arb_path.write_bytes(_seal_report(body))
    elif tamper_case == "bool_route_win_count":
        body["summary"]["route_win_counts"]["direct_single"] = True
        arb_path.write_bytes(_seal_report(body))
    elif tamper_case == "win_counts_exceed_blocks":
        body["summary"]["route_win_counts"]["direct_single"] = 181
        arb_path.write_bytes(_seal_report(body))
    elif tamper_case == "negative_collisions":
        body["anti_self_bid_ledger"]["self_bid_collisions_admitted"] = -1
        arb_path.write_bytes(_seal_report(body))
    elif tamper_case == "bool_collisions":
        body["anti_self_bid_ledger"]["self_bid_collisions_admitted"] = False
        arb_path.write_bytes(_seal_report(body))
    elif tamper_case == "bad_crossover_gwei_string":
        body["family_crossovers"]["direct_single__vs__wsteth_two_hop"][
            "median_crossover_gwei_decimal"
        ] = "-0.5"
        arb_path.write_bytes(_seal_report(body))
    elif tamper_case == "crossover_median_with_zero_blocks":
        body["family_crossovers"]["direct_split__vs__light_inventory"][
            "median_crossover_gwei_decimal"
        ] = "1.25"
        arb_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused-arb-{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795000000000",
            "--bench-iters",
            "5",
            "--reth-route-arbiter-json",
            str(arb_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _sample_opportunity_lifecycle_body(
    *,
    lags: tuple[int, ...] = (1, 2, 3, 5),
    slow_to_fast_flips: int = 2,
) -> dict[str, Any]:
    # Pool 1: deep_combo (15 contiguous blocks, low churn, 100% lag1/lag5 net survival).
    pool_deep = "0x" + "96" * 32
    observations: list[PoolBlockObservation] = [
        PoolBlockObservation(
            block_number=26_733_000 + offset,
            pool_id=pool_deep,
            venue="ekubo_eth_reth",
            route_family="direct_single",
            price_wad=1_130_000_000_000_000_000 + (1_000_000_000_000 if offset == 7 else 0),
            liquidity=10_000_000_000_000_000_000,
            gross_spread_wei=500_000_000_000_000,
            net_before_bribe_wei=350_000_000_000_000,
            observed_at_ms=1_795_000_000_000 + offset * 12_000,
            burn_observed=(offset % 5 == 0),
        )
        for offset in range(15)
    ]
    # Pool 2: fast_only (15 contiguous blocks, high price churn, alternating net survival).
    pool_fast = "0x" + "f2" * 32
    observations.extend(
        PoolBlockObservation(
            block_number=26_733_000 + offset,
            pool_id=pool_fast,
            venue="wsteth_two_hop",
            route_family="wsteth_two_hop",
            price_wad=1_130_000_000_000_000_000 + (offset * 5_000_000_000_000),
            liquidity=5_000_000_000_000_000_000 + (offset % 2) * 1_000_000_000_000_000,
            gross_spread_wei=400_000_000_000_000,
            net_before_bribe_wei=250_000_000_000_000 if offset % 2 == 0 else -10_000_000_000,
            observed_at_ms=1_795_000_000_000 + offset * 12_000,
            burn_observed=(offset == 0),
        )
        for offset in range(15)
    )
    # Pool 3: insufficient_evidence (single observation => null churn/survival rates).
    pool_insuff = "0x" + "5a" * 32
    observations.append(
        PoolBlockObservation(
            block_number=26_733_000,
            pool_id=pool_insuff,
            venue="univ4_eth_reth",
            route_family="direct_single",
            price_wad=1_129_000_000_000_000_000,
            liquidity=2_000_000_000_000_000_000,
            gross_spread_wei=200_000_000_000_000,
            net_before_bribe_wei=120_000_000_000_000,
            observed_at_ms=1_795_000_000_000,
            burn_observed=False,
        )
    )
    model = calibrate_pool_lifecycle(observations, lags=lags, min_samples=5)
    return {
        "schema": "oasis.opportunity-lifecycle-report.v1",
        "chain_id": 1,
        "requests_used": 0,
        "config": {
            "probe_size_reth_wei": 100_000_000_000_000_000,
            "lags": list(model.lags),
            "min_samples": 5,
            "revert_share_of_miss_bps": 2_500,
            "min_net_profit_wei": 1,
            "max_bribe_share_bps": 9_500,
        },
        "sources": {
            "direct_shadow": None,
            "wsteth_shadow": None,
            "joint_shadow": None,
        },
        "merged_blocks_count": 15,
        "lifecycle_model": model.to_dict(),
        "fast_vs_slow_ev_comparison": {
            "comparison_available": True,
            "unavailable_reason": None,
            "fast_lag_blocks": 1,
            "slow_lag_blocks": 2,
            "revert_share_of_miss_bps": 2_500,
            "blocks_evaluated": 15,
            "raw_eligible_blocks": 15,
            "calibrated_eligible_blocks": 15,
            "raw_winner_tier_counts": {"fast": 5, "slow": 10, "none": 0},
            "calibrated_winner_tier_counts": {"fast": 7, "slow": 8, "none": 0},
            "slow_to_fast_flips": slow_to_fast_flips,
            "fast_to_slow_flips": 0,
            "slow_to_none_drops": 0,
            "fast_to_none_drops": 0,
            "fast_vs_slow_head_to_head_blocks": 15,
            "head_to_head_raw_fast_wins": 5,
            "head_to_head_raw_slow_wins": 10,
            "head_to_head_calibrated_fast_wins": 7,
            "head_to_head_calibrated_slow_wins": 8,
            "total_raw_winner_ev_floor_wei": 1_000_000_000_000_000,
            "total_calibrated_winner_ev_floor_wei": 950_000_000_000_000,
            "block_comparisons": [],
        },
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def test_opportunity_radar_ingests_opportunity_lifecycle_and_omission_compat(
    tmp_path: Path,
) -> None:
    now_ms = 1_795_000_000_000

    # 1. Omission backward-compatibility: omitting --opportunity-lifecycle-json omits section/hash.
    out_plain = tmp_path / "radar-no-lifecycle"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_plain),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
            ]
        )
        == 0
    )
    plain_report = json.loads((out_plain / "radar_report.json").read_bytes())
    plain_manifest = json.loads((out_plain / "evidence_manifest.json").read_bytes())
    assert "opportunity_lifecycle" not in plain_report
    assert "opportunity_lifecycle_sha256" not in plain_manifest

    # 2. Ingest sealed oasis.opportunity-lifecycle-report.v1 via CLI and verify FastAPI routes.
    lc_body = _sample_opportunity_lifecycle_body(lags=(1, 2, 3, 5), slow_to_fast_flips=2)
    lc_path = tmp_path / "opportunity_lifecycle.json"
    lc_path.write_bytes(_seal_report(lc_body))
    expected_report_sha = sha256_hex(canonical_json(lc_body))
    expected_model_sha = lc_body["lifecycle_model"]["model_sha256"]

    out_lc = tmp_path / "radar-with-lifecycle"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_lc),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--opportunity-lifecycle-json",
                str(lc_path),
            ]
        )
        == 0
    )
    rep = json.loads((out_lc / "radar_report.json").read_bytes())
    man = json.loads((out_lc / "evidence_manifest.json").read_bytes())
    assert man["opportunity_lifecycle_sha256"] == expected_report_sha
    assert rep["execution_eligible"] is False

    ol = rep["opportunity_lifecycle"]
    _assert_no_floats(ol)
    assert ol["available"] is True
    assert ol["schema"] == "oasis.opportunity-lifecycle-report.v1"
    assert ol["report_sha256"] == expected_report_sha
    assert ol["model_sha256"] == expected_model_sha
    assert ol["merged_blocks_count"] == 15
    assert ol["pool_count"] == 3
    assert ol["tier_counts"] == {
        "fast_only": 1,
        "bounded_combo": 0,
        "deep_combo": 1,
        "insufficient_evidence": 1,
    }
    assert ol["slow_to_fast_flips"] == 2
    assert ol["counts_toward_direct_5bps_gate"] is False
    assert ol["execution_eligible"] is False
    assert ol["release_permitted"] is False
    assert ol["promotion_evaluated"] is False

    pool_deep = "0x" + "96" * 32
    pool_fast = "0x" + "f2" * 32
    pool_insuff = "0x" + "5a" * 32
    assert ol["pools_summary"][pool_deep] == {
        "venue": "ekubo_eth_reth",
        "observations_count": 15,
        "scheduling_tier": "deep_combo",
        "price_change_rate_bps": (2 * 10_000) // 14,
        "liquidity_change_rate_bps": 0,
        "burn_competition_rate_bps": (3 * 10_000) // 15,
        "lag1_survival_net_rate_bps": 10_000,
        "lag5_survival_net_rate_bps": 10_000,
    }
    assert ol["pools_summary"][pool_fast]["scheduling_tier"] == "fast_only"
    assert ol["pools_summary"][pool_fast]["price_change_rate_bps"] == 10_000
    assert ol["pools_summary"][pool_fast]["lag1_survival_net_rate_bps"] == 0
    assert ol["pools_summary"][pool_insuff] == {
        "venue": "univ4_eth_reth",
        "observations_count": 1,
        "scheduling_tier": "insufficient_evidence",
        "price_change_rate_bps": None,
        "liquidity_change_rate_bps": None,
        "burn_competition_rate_bps": 0,
        "lag1_survival_net_rate_bps": None,
        "lag5_survival_net_rate_bps": None,
    }

    cfg_path = tmp_path / "server_lc.toml"
    ops_db = tmp_path / "ops_lc.db"
    cfg_path.write_text(
        f'ops_token_required = false\n[databases]\nops = "{ops_db}"\nradar_run = "{out_lc}"\n',
        encoding="utf-8",
    )
    cfg = load_server_config(cfg_path)
    app = create_app(replace(cfg, databases=replace(cfg.databases, radar_run=out_lc)))
    with TestClient(app) as client:
        r_sum = client.get("/api/v1/radar/summary")
        assert r_sum.status_code == 200
        assert r_sum.json()["engine_count"] == 8
        assert "opportunity_lifecycle" in r_sum.json()["engine_names"]
        assert r_sum.json()["opportunity_lifecycle"] == ol

        r_eng = client.get("/api/v1/radar/engines", params={"name": "opportunity_lifecycle"})
        assert r_eng.status_code == 200
        assert r_eng.json()["engines"]["opportunity_lifecycle"] == ol

        r_reth = client.get("/api/v1/radar/reth-burn")
        assert r_reth.status_code == 200
        assert r_reth.json()["opportunity_lifecycle"] == ol

    # 3. Direct run_radar(..., opportunity_lifecycle_json=...) with lags=(1, 2, 3) (no lag 5).
    lc_no5_body = _sample_opportunity_lifecycle_body(lags=(1, 2, 3), slow_to_fast_flips=0)
    lc_no5_path = tmp_path / "opportunity_lifecycle_no5.json"
    lc_no5_path.write_bytes(_seal_report(lc_no5_body))
    out_no5 = tmp_path / "radar-lc-no5"
    manifest_no5 = run_radar(
        mode="synthetic",
        out_dir=out_no5,
        now_ms=now_ms,
        bench_iters=5,
        opportunity_lifecycle_json=lc_no5_path,
    )
    assert manifest_no5["opportunity_lifecycle_sha256"] == sha256_hex(canonical_json(lc_no5_body))
    rep_no5 = json.loads((out_no5 / "radar_report.json").read_bytes())
    assert (
        rep_no5["opportunity_lifecycle"]["pools_summary"][pool_deep]["lag5_survival_net_rate_bps"]
        is None
    )


@pytest.mark.parametrize(
    "tamper_case",
    [
        "tampered_report_sha256",
        "tampered_model_sha256_with_valid_report_sha256",
        "wrong_report_schema",
        "wrong_model_schema",
        "requests_used_nonzero",
        "requests_used_bool",
        "execution_eligible_true",
        "release_permitted_true",
        "promotion_evaluated_true",
        "direct_gate_true",
        "model_execution_eligible_true",
        "model_direct_gate_true",
        "float_literal",
        "symlink",
        "missing_file",
        "malformed_json",
        "duplicate_key",
        "slow_to_fast_flips_exceeds_blocks",
        "pool_obs_exceeds_merged_blocks",
        "tier_counts_mismatch_pool_count",
        "lag1_conflicts_with_lag_metrics",
        "bps_over_10000",
    ],
)
def test_opportunity_radar_refuses_tampered_or_invalid_opportunity_lifecycle_reports(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    lc_path = tmp_path / f"lc_{tamper_case}.json"
    body = copy.deepcopy(_sample_opportunity_lifecycle_body())

    def _reseal_model(payload: dict[str, Any]) -> None:
        lm = payload["lifecycle_model"]
        unsigned = {k: v for k, v in lm.items() if k != "model_sha256"}
        lm["model_sha256"] = sha256_hex(canonical_json(unsigned))

    if tamper_case == "tampered_report_sha256":
        sealed = json.loads(_seal_report(body))
        sealed["merged_blocks_count"] = 999
        lc_path.write_bytes(canonical_json(sealed))
    elif tamper_case == "tampered_model_sha256_with_valid_report_sha256":
        # Mutate lifecycle_model without updating model_sha256, then validly re-seal report_sha256.
        body["lifecycle_model"]["pool_count"] = 99
        lc_path.write_bytes(_seal_report(body))
    elif tamper_case == "wrong_report_schema":
        body["schema"] = "oasis.opportunity-lifecycle-report.v99"
        lc_path.write_bytes(_seal_report(body))
    elif tamper_case == "wrong_model_schema":
        body["lifecycle_model"]["schema"] = "oasis.opportunity-lifecycle-model.v99"
        _reseal_model(body)
        lc_path.write_bytes(_seal_report(body))
    elif tamper_case == "requests_used_nonzero":
        body["requests_used"] = 1
        lc_path.write_bytes(_seal_report(body))
    elif tamper_case == "requests_used_bool":
        body["requests_used"] = False
        lc_path.write_bytes(_seal_report(body))
    elif tamper_case == "execution_eligible_true":
        body["execution_eligible"] = True
        lc_path.write_bytes(_seal_report(body))
    elif tamper_case == "release_permitted_true":
        body["release_permitted"] = True
        lc_path.write_bytes(_seal_report(body))
    elif tamper_case == "promotion_evaluated_true":
        body["promotion_evaluated"] = True
        lc_path.write_bytes(_seal_report(body))
    elif tamper_case == "direct_gate_true":
        body["counts_toward_direct_5bps_gate"] = True
        lc_path.write_bytes(_seal_report(body))
    elif tamper_case == "model_execution_eligible_true":
        body["lifecycle_model"]["execution_eligible"] = True
        _reseal_model(body)
        lc_path.write_bytes(_seal_report(body))
    elif tamper_case == "model_direct_gate_true":
        body["lifecycle_model"]["counts_toward_direct_5bps_gate"] = True
        _reseal_model(body)
        lc_path.write_bytes(_seal_report(body))
    elif tamper_case == "float_literal":
        lc_path.write_bytes(
            b'{"schema":"oasis.opportunity-lifecycle-report.v1","requests_used":0,'
            b'"execution_eligible":false,"release_permitted":false,'
            b'"promotion_evaluated":false,"counts_toward_direct_5bps_gate":false,'
            b'"rate":0.5}'
        )
    elif tamper_case == "symlink":
        real = tmp_path / f"lc_real_{tamper_case}.json"
        real.write_bytes(_seal_report(body))
        lc_path.symlink_to(real)
    elif tamper_case == "missing_file":
        pass
    elif tamper_case == "malformed_json":
        lc_path.write_bytes(b"{not valid json")
    elif tamper_case == "duplicate_key":
        lc_path.write_bytes(
            b'{"schema":"oasis.opportunity-lifecycle-report.v1","requests_used":0,'
            b'"requests_used":0,"execution_eligible":false,"release_permitted":false}'
        )
    elif tamper_case == "slow_to_fast_flips_exceeds_blocks":
        body["fast_vs_slow_ev_comparison"]["slow_to_fast_flips"] = 16
        lc_path.write_bytes(_seal_report(body))
    elif tamper_case == "pool_obs_exceeds_merged_blocks":
        body["merged_blocks_count"] = 5
        lc_path.write_bytes(_seal_report(body))
    elif tamper_case == "tier_counts_mismatch_pool_count":
        body["lifecycle_model"]["tier_counts"]["deep_combo"] = 2
        _reseal_model(body)
        lc_path.write_bytes(_seal_report(body))
    elif tamper_case == "lag1_conflicts_with_lag_metrics":
        pool_deep = "0x" + "96" * 32
        body["lifecycle_model"]["pools"][pool_deep]["lag1_survival_net_rate_bps"] = 5_000
        _reseal_model(body)
        lc_path.write_bytes(_seal_report(body))
    elif tamper_case == "bps_over_10000":
        pool_deep = "0x" + "96" * 32
        body["lifecycle_model"]["pools"][pool_deep]["burn_competition_rate_bps"] = 10_001
        _reseal_model(body)
        lc_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused-lc-{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795000000000",
            "--bench-iters",
            "5",
            "--opportunity-lifecycle-json",
            str(lc_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def test_opportunity_radar_refuses_oversized_opportunity_lifecycle_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lc_path = tmp_path / "oversized_lc.json"
    lc_path.write_bytes(_seal_report(_sample_opportunity_lifecycle_body()))
    monkeypatch.setattr(radar_mod, "_RETH_ARTIFACT_JSON_LIMIT", 64)

    out_dir = tmp_path / "refused-lc-oversized"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795000000000",
            "--bench-iters",
            "5",
            "--opportunity-lifecycle-json",
            str(lc_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _mk_attr_bucket(
    counts: dict[str, int],
    burned_wei: int,
    *,
    min_wei: str | None = None,
    max_wei_exclusive: str | None = None,
) -> dict[str, Any]:
    total = sum(counts.values())
    bucket: dict[str, Any] = {
        "total_receipts": total,
        "route_class_counts": dict(counts),
        "route_class_share_bps": {
            rc: ((c * 10_000) // total if total > 0 else 0) for rc, c in counts.items()
        },
        "total_reth_burned_wei": str(burned_wei),
    }
    if min_wei is not None:
        bucket["min_wei"] = min_wei
        bucket["max_wei_exclusive"] = max_wei_exclusive
    return bucket


def _sample_campaign_attribution_body(*, zero_receipts: bool = False) -> dict[str, Any]:
    zero_rc = {
        "inventory_only": 0,
        "direct_eth_reth": 0,
        "wsteth_two_hop": 0,
        "other_multi_venue": 0,
        "unverified_conservation": 0,
    }
    if zero_receipts:
        bf_matrix = {
            k: _mk_attr_bucket(zero_rc, 0, min_wei=mn, max_wei_exclusive=mx)
            for k, mn, mx in (
                ("lt_0_1_gwei", "0", "100000000"),
                ("0_1_to_0_3_gwei", "100000000", "300000000"),
                ("0_3_to_0_6_gwei", "300000000", "600000000"),
                ("0_6_to_1_5_gwei", "600000000", "1500000000"),
                ("gte_1_5_gwei", "1500000000", None),
            )
        }
        bs_matrix = {
            k: _mk_attr_bucket(zero_rc, 0, min_wei=mn, max_wei_exclusive=mx)
            for k, mn, mx in (
                ("lt_0_05_reth", "0", "50000000000000000"),
                ("0_05_to_0_2_reth", "50000000000000000", "200000000000000000"),
                ("0_2_to_1_0_reth", "200000000000000000", "1000000000000000000"),
                ("gte_1_0_reth", "1000000000000000000", None),
            )
        }
        return {
            "schema": "oasis.reth-campaign-attribution.v1",
            "chain_id": 1,
            "requests_used": 0,
            "runs_scanned": 2,
            "raw_logs_verified_runs": 2,
            "from_block": None,
            "to_block": None,
            "summary": {
                "unique_receipts": 0,
                "conservation_verified_count": 0,
                "route_class_counts": dict(zero_rc),
                "route_class_share_bps": dict(zero_rc),
                "route_class_reth_burned_wei": dict.fromkeys(zero_rc, "0"),
                "total_reth_burned_wei": "0",
                "total_eth_redeemed_wei": "0",
                "direct_pool_counts": {},
                "wsteth_pool_pair_counts": {},
                "base_fee_regime_matrix": bf_matrix,
                "burn_size_matrix": bs_matrix,
                "unknown_burn_size_count": 0,
                "top_burners": [],
            },
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        }

    # 10 receipts total: 9 known-size + 1 unknown-size unverified_conservation
    rc_counts = {
        "inventory_only": 3,
        "direct_eth_reth": 3,
        "wsteth_two_hop": 2,
        "other_multi_venue": 1,
        "unverified_conservation": 1,
    }
    rc_wei = {
        "inventory_only": "1500000000000000000",
        "direct_eth_reth": "400000000000000000",
        "wsteth_two_hop": "800000000000000000",
        "other_multi_venue": "100000000000000000",
        "unverified_conservation": "0",
    }
    total_burned = 2_800_000_000_000_000_000
    total_redeemed = 3_164_000_000_000_000_000

    bf_matrix = {
        "lt_0_1_gwei": _mk_attr_bucket(
            {
                "inventory_only": 1,
                "direct_eth_reth": 2,
                "wsteth_two_hop": 0,
                "other_multi_venue": 0,
                "unverified_conservation": 0,
            },
            450_000_000_000_000_000,
            min_wei="0",
            max_wei_exclusive="100000000",
        ),
        "0_1_to_0_3_gwei": _mk_attr_bucket(
            {
                "inventory_only": 1,
                "direct_eth_reth": 1,
                "wsteth_two_hop": 1,
                "other_multi_venue": 0,
                "unverified_conservation": 0,
            },
            750_000_000_000_000_000,
            min_wei="100000000",
            max_wei_exclusive="300000000",
        ),
        "0_3_to_0_6_gwei": _mk_attr_bucket(
            {
                "inventory_only": 0,
                "direct_eth_reth": 0,
                "wsteth_two_hop": 1,
                "other_multi_venue": 1,
                "unverified_conservation": 0,
            },
            500_000_000_000_000_000,
            min_wei="300000000",
            max_wei_exclusive="600000000",
        ),
        "0_6_to_1_5_gwei": _mk_attr_bucket(
            {
                "inventory_only": 1,
                "direct_eth_reth": 0,
                "wsteth_two_hop": 0,
                "other_multi_venue": 0,
                "unverified_conservation": 1,
            },
            1_100_000_000_000_000_000,
            min_wei="600000000",
            max_wei_exclusive="1500000000",
        ),
        "gte_1_5_gwei": _mk_attr_bucket(
            zero_rc,
            0,
            min_wei="1500000000",
            max_wei_exclusive=None,
        ),
    }

    bs_matrix = {
        "lt_0_05_reth": _mk_attr_bucket(
            {
                "inventory_only": 0,
                "direct_eth_reth": 1,
                "wsteth_two_hop": 0,
                "other_multi_venue": 0,
                "unverified_conservation": 0,
            },
            40_000_000_000_000_000,
            min_wei="0",
            max_wei_exclusive="50000000000000000",
        ),
        "0_05_to_0_2_reth": _mk_attr_bucket(
            {
                "inventory_only": 1,
                "direct_eth_reth": 2,
                "wsteth_two_hop": 0,
                "other_multi_venue": 1,
                "unverified_conservation": 0,
            },
            560_000_000_000_000_000,
            min_wei="50000000000000000",
            max_wei_exclusive="200000000000000000",
        ),
        "0_2_to_1_0_reth": _mk_attr_bucket(
            {
                "inventory_only": 1,
                "direct_eth_reth": 0,
                "wsteth_two_hop": 2,
                "other_multi_venue": 0,
                "unverified_conservation": 0,
            },
            1_100_000_000_000_000_000,
            min_wei="200000000000000000",
            max_wei_exclusive="1000000000000000000",
        ),
        "gte_1_0_reth": _mk_attr_bucket(
            {
                "inventory_only": 1,
                "direct_eth_reth": 0,
                "wsteth_two_hop": 0,
                "other_multi_venue": 0,
                "unverified_conservation": 0,
            },
            1_100_000_000_000_000_000,
            min_wei="1000000000000000000",
            max_wei_exclusive=None,
        ),
    }

    return {
        "schema": "oasis.reth-campaign-attribution.v1",
        "chain_id": 1,
        "requests_used": 0,
        "campaign_dir": "/tmp/reth-campaign-synthetic",
        "runs_scanned": 74,
        "raw_logs_verified_runs": 72,
        "from_block": 26_700_000,
        "to_block": 26_735_500,
        "summary": {
            "unique_receipts": 10,
            "conservation_verified_count": 9,
            "route_class_counts": rc_counts,
            "route_class_share_bps": {rc: (c * 10_000) // 10 for rc, c in rc_counts.items()},
            "route_class_reth_burned_wei": rc_wei,
            "total_reth_burned_wei": str(total_burned),
            "total_eth_redeemed_wei": str(total_redeemed),
            "direct_pool_counts": {"ekubo_eth_reth": 2, "univ4_eth_reth": 1},
            "wsteth_pool_pair_counts": {"0xb89fdd4f->0xf24af07c": 2},
            "base_fee_regime_matrix": bf_matrix,
            "burn_size_matrix": bs_matrix,
            "unknown_burn_size_count": 1,
            "top_burners": [
                {
                    "address": "0x1111111111111111111111111111111111111111",
                    "receipt_count": 5,
                    "share_bps": 5_000,
                    "total_reth_burned_wei": "1800000000000000000",
                    "route_class_counts": {
                        "inventory_only": 2,
                        "direct_eth_reth": 2,
                        "wsteth_two_hop": 1,
                        "other_multi_venue": 0,
                        "unverified_conservation": 0,
                    },
                },
                {
                    "address": "0x2222222222222222222222222222222222222222",
                    "receipt_count": 3,
                    "share_bps": 3_000,
                    "total_reth_burned_wei": "900000000000000000",
                    "route_class_counts": {
                        "inventory_only": 1,
                        "direct_eth_reth": 1,
                        "wsteth_two_hop": 1,
                        "other_multi_venue": 0,
                        "unverified_conservation": 0,
                    },
                },
            ],
        },
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _sample_rust_two_hop_shadow(
    *,
    blocks_compared: int = 45,
    blocks_mismatched: int = 0,
    total_mismatches: int = 0,
    max_abs_diff_wei: str = "0",
) -> dict[str, Any]:
    blocks_exact = blocks_compared - blocks_mismatched
    all_matched = (
        blocks_compared > 0
        and blocks_mismatched == 0
        and total_mismatches == 0
        and max_abs_diff_wei == "0"
    )
    return {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_exact_zero_wei": blocks_exact,
        "blocks_mismatched": blocks_mismatched,
        "total_rungs_compared": blocks_compared * 12,
        "total_mismatches": total_mismatches,
        "max_abs_diff_wei": max_abs_diff_wei,
        "median_python_us": 620,
        "median_rust_us": 44,
        "total_python_us": 620 * blocks_compared,
        "total_rust_us": 44 * blocks_compared,
        "speedup_ratio": {"numerator": 155, "denominator": 11},
        "all_zero_wei_matched": all_matched,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _sample_rust_arbiter_shadow(
    *,
    blocks_compared: int = 45,
    blocks_mismatched: int = 0,
    total_mismatches: int = 0,
) -> dict[str, Any]:
    blocks_exact = blocks_compared - blocks_mismatched
    all_matched = blocks_compared > 0 and blocks_mismatched == 0 and total_mismatches == 0
    return {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_exact_sha256_matched": blocks_exact,
        "blocks_mismatched": blocks_mismatched,
        "total_stress_regimes_compared": blocks_compared * 7,
        "total_crossovers_compared": blocks_compared * 3,
        "total_mismatches": total_mismatches,
        "all_exact_sha256_matched": all_matched,
        "median_python_us": 1_820,
        "median_rust_us": 156,
        "total_python_us": 1_820 * blocks_compared,
        "total_rust_us": 156 * blocks_compared,
        "speedup_ratio": {"numerator": 35, "denominator": 3},
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _sample_rust_lifecycle_shadow(
    *,
    model_sha256: str,
    pool_count: int = 3,
    observations_count: int = 31,
    divergent: bool = False,
) -> dict[str, Any]:
    rust_sha = sha256_hex(b"divergent-rust-lifecycle") if divergent else model_sha256
    return {
        "mode": "shadow",
        "exact_model_sha256_matched": not divergent,
        "exact_dict_matched": not divergent,
        "python_model_sha256": model_sha256,
        "rust_model_sha256": rust_sha,
        "observations_count": observations_count,
        "pool_count": pool_count,
        "python_lifecycle_us": 5_600,
        "rust_lifecycle_us": 360,
        "speedup_ratio": {"numerator": 140, "denominator": 9},
        "mismatches_count": 1 if divergent else 0,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def test_opportunity_radar_ingests_campaign_attribution_and_omission_compat(
    tmp_path: Path,
) -> None:
    now_ms = 1_795_000_000_000

    # 1. Omission backward-compatibility.
    out_plain = tmp_path / "radar-no-attribution"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_plain),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
            ]
        )
        == 0
    )
    plain_report = json.loads((out_plain / "radar_report.json").read_bytes())
    plain_manifest = json.loads((out_plain / "evidence_manifest.json").read_bytes())
    assert "reth_campaign_attribution" not in plain_report
    assert "reth_campaign_attribution_sha256" not in plain_manifest

    # 2. Ingest sealed oasis.reth-campaign-attribution.v1 via CLI and verify FastAPI routes.
    attr_body = _sample_campaign_attribution_body()
    attr_path = tmp_path / "campaign_attribution.json"
    attr_path.write_bytes(_seal_report(attr_body))
    expected_sha = sha256_hex(canonical_json(attr_body))

    out_attr = tmp_path / "radar-with-attribution"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_attr),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-campaign-attribution-json",
                str(attr_path),
            ]
        )
        == 0
    )
    rep = json.loads((out_attr / "radar_report.json").read_bytes())
    man = json.loads((out_attr / "evidence_manifest.json").read_bytes())
    assert man["reth_campaign_attribution_sha256"] == expected_sha
    assert rep["execution_eligible"] is False

    ca = rep["reth_campaign_attribution"]
    _assert_no_floats(ca)
    assert ca["available"] is True
    assert ca["schema"] == "oasis.reth-campaign-attribution.v1"
    assert ca["report_sha256"] == expected_sha
    assert ca["chain_id"] == 1
    assert ca["requests_used"] == 0
    assert ca["runs_scanned"] == 74
    assert ca["raw_logs_verified_runs"] == 72
    assert ca["from_block"] == 26_700_000
    assert ca["to_block"] == 26_735_500
    assert ca["unique_receipts"] == 10
    assert ca["conservation_verified_count"] == 9
    assert ca["unknown_burn_size_count"] == 1
    assert ca["total_reth_burned_wei"] == "2800000000000000000"
    assert ca["total_eth_redeemed_wei"] == "3164000000000000000"
    assert ca["route_class_counts"]["wsteth_two_hop"] == 2
    assert ca["route_class_share_bps"]["direct_eth_reth"] == 3_000
    assert ca["direct_pool_counts"] == {"ekubo_eth_reth": 2, "univ4_eth_reth": 1}
    assert ca["wsteth_pool_pair_counts"] == {"0xb89fdd4f->0xf24af07c": 2}
    assert len(ca["top_burners"]) == 2
    assert ca["counts_toward_direct_5bps_gate"] is False
    assert ca["execution_eligible"] is False
    assert ca["release_permitted"] is False
    assert ca["promotion_evaluated"] is False

    cfg_path = tmp_path / "server_attr.toml"
    ops_db = tmp_path / "ops_attr.db"
    cfg_path.write_text(
        f'ops_token_required = false\n[databases]\nops = "{ops_db}"\nradar_run = "{out_attr}"\n',
        encoding="utf-8",
    )
    cfg = load_server_config(cfg_path)
    app = create_app(replace(cfg, databases=replace(cfg.databases, radar_run=out_attr)))
    with TestClient(app) as client:
        r_sum = client.get("/api/v1/radar/summary")
        assert r_sum.status_code == 200
        assert r_sum.json()["engine_count"] == 8
        assert "reth_campaign_attribution" in r_sum.json()["engine_names"]
        assert r_sum.json()["reth_campaign_attribution"] == ca

        r_eng = client.get("/api/v1/radar/engines", params={"name": "reth_campaign_attribution"})
        assert r_eng.status_code == 200
        assert r_eng.json()["engines"]["reth_campaign_attribution"] == ca

        r_reth = client.get("/api/v1/radar/reth-burn")
        assert r_reth.status_code == 200
        assert r_reth.json()["reth_campaign_attribution"] == ca

    # 3. Direct run_radar with zero-receipt attribution report (null block bounds).
    zero_body = _sample_campaign_attribution_body(zero_receipts=True)
    zero_path = tmp_path / "campaign_attribution_zero.json"
    zero_path.write_bytes(_seal_report(zero_body))
    out_zero = tmp_path / "radar-attr-zero"
    manifest_zero = run_radar(
        mode="synthetic",
        out_dir=out_zero,
        now_ms=now_ms,
        bench_iters=5,
        reth_campaign_attribution_json=zero_path,
    )
    assert manifest_zero["reth_campaign_attribution_sha256"] == sha256_hex(
        canonical_json(zero_body)
    )
    rep_zero = json.loads((out_zero / "radar_report.json").read_bytes())
    assert rep_zero["reth_campaign_attribution"]["unique_receipts"] == 0
    assert rep_zero["reth_campaign_attribution"]["from_block"] is None
    assert rep_zero["reth_campaign_attribution"]["to_block"] is None


@pytest.mark.parametrize(
    "tamper_case",
    [
        "tampered_report_sha256",
        "wrong_schema",
        "chain_id_not_1",
        "requests_used_nonzero",
        "runs_scanned_zero",
        "raw_logs_exceeds_runs",
        "to_block_precedes_from_block",
        "from_block_only_null",
        "execution_eligible_true",
        "release_permitted_true",
        "promotion_evaluated_true",
        "direct_gate_true",
        "nested_flag_true",
        "float_literal",
        "symlink",
        "missing_file",
        "malformed_json",
        "duplicate_key",
        "conservation_exceeds_receipts",
        "route_class_sum_mismatch",
        "route_class_share_bps_mismatch",
        "route_class_burned_wei_sum_mismatch",
        "base_fee_matrix_total_mismatch",
        "burn_size_matrix_total_mismatch",
        "top_burner_duplicate_address",
        "top_burner_share_mismatch",
        "zero_receipts_nonzero_eth",
    ],
)
def test_opportunity_radar_refuses_tampered_or_invalid_campaign_attribution_reports(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    attr_path = tmp_path / f"attr_{tamper_case}.json"
    body = (
        copy.deepcopy(_sample_campaign_attribution_body(zero_receipts=True))
        if tamper_case == "zero_receipts_nonzero_eth"
        else copy.deepcopy(_sample_campaign_attribution_body())
    )

    if tamper_case == "tampered_report_sha256":
        sealed = json.loads(_seal_report(body))
        sealed["runs_scanned"] = 999
        attr_path.write_bytes(canonical_json(sealed))
    elif tamper_case == "wrong_schema":
        body["schema"] = "oasis.reth-campaign-attribution.v99"
        attr_path.write_bytes(_seal_report(body))
    elif tamper_case == "chain_id_not_1":
        body["chain_id"] = 8453
        attr_path.write_bytes(_seal_report(body))
    elif tamper_case == "requests_used_nonzero":
        body["requests_used"] = 1
        attr_path.write_bytes(_seal_report(body))
    elif tamper_case == "runs_scanned_zero":
        body["runs_scanned"] = 0
        body["raw_logs_verified_runs"] = 0
        attr_path.write_bytes(_seal_report(body))
    elif tamper_case == "raw_logs_exceeds_runs":
        body["raw_logs_verified_runs"] = 75
        attr_path.write_bytes(_seal_report(body))
    elif tamper_case == "to_block_precedes_from_block":
        body["to_block"] = body["from_block"] - 1
        attr_path.write_bytes(_seal_report(body))
    elif tamper_case == "from_block_only_null":
        body["from_block"] = None
        attr_path.write_bytes(_seal_report(body))
    elif tamper_case == "execution_eligible_true":
        body["execution_eligible"] = True
        attr_path.write_bytes(_seal_report(body))
    elif tamper_case == "release_permitted_true":
        body["release_permitted"] = True
        attr_path.write_bytes(_seal_report(body))
    elif tamper_case == "promotion_evaluated_true":
        body["promotion_evaluated"] = True
        attr_path.write_bytes(_seal_report(body))
    elif tamper_case == "direct_gate_true":
        body["counts_toward_direct_5bps_gate"] = True
        attr_path.write_bytes(_seal_report(body))
    elif tamper_case == "nested_flag_true":
        body["summary"]["execution_eligible"] = True
        attr_path.write_bytes(_seal_report(body))
    elif tamper_case == "float_literal":
        attr_path.write_bytes(
            b'{"schema":"oasis.reth-campaign-attribution.v1","chain_id":1,"requests_used":0,'
            b'"execution_eligible":false,"release_permitted":false,"share":0.5}'
        )
    elif tamper_case == "symlink":
        real = tmp_path / f"attr_real_{tamper_case}.json"
        real.write_bytes(_seal_report(body))
        attr_path.symlink_to(real)
    elif tamper_case == "missing_file":
        pass
    elif tamper_case == "malformed_json":
        attr_path.write_bytes(b"{bad json")
    elif tamper_case == "duplicate_key":
        attr_path.write_bytes(
            b'{"schema":"oasis.reth-campaign-attribution.v1","chain_id":1,"chain_id":1,'
            b'"execution_eligible":false,"release_permitted":false}'
        )
    elif tamper_case == "conservation_exceeds_receipts":
        body["summary"]["conservation_verified_count"] = 11
        attr_path.write_bytes(_seal_report(body))
    elif tamper_case == "route_class_sum_mismatch":
        body["summary"]["route_class_counts"]["direct_eth_reth"] = 4
        attr_path.write_bytes(_seal_report(body))
    elif tamper_case == "route_class_share_bps_mismatch":
        body["summary"]["route_class_share_bps"]["direct_eth_reth"] = 9_999
        attr_path.write_bytes(_seal_report(body))
    elif tamper_case == "route_class_burned_wei_sum_mismatch":
        body["summary"]["route_class_reth_burned_wei"]["direct_eth_reth"] = "400000000000000001"
        attr_path.write_bytes(_seal_report(body))
    elif tamper_case == "base_fee_matrix_total_mismatch":
        body["summary"]["base_fee_regime_matrix"]["gte_1_5_gwei"]["total_receipts"] = 1
        body["summary"]["base_fee_regime_matrix"]["gte_1_5_gwei"]["route_class_counts"][
            "inventory_only"
        ] = 1
        body["summary"]["base_fee_regime_matrix"]["gte_1_5_gwei"]["route_class_share_bps"][
            "inventory_only"
        ] = 10_000
        attr_path.write_bytes(_seal_report(body))
    elif tamper_case == "burn_size_matrix_total_mismatch":
        body["summary"]["unknown_burn_size_count"] = 2
        attr_path.write_bytes(_seal_report(body))
    elif tamper_case == "top_burner_duplicate_address":
        body["summary"]["top_burners"][1]["address"] = body["summary"]["top_burners"][0]["address"]
        attr_path.write_bytes(_seal_report(body))
    elif tamper_case == "top_burner_share_mismatch":
        body["summary"]["top_burners"][0]["share_bps"] = 9_000
        attr_path.write_bytes(_seal_report(body))
    elif tamper_case == "zero_receipts_nonzero_eth":
        body["summary"]["total_eth_redeemed_wei"] = "1"
        attr_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused-attr-{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795000000000",
            "--bench-iters",
            "5",
            "--reth-campaign-attribution-json",
            str(attr_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def test_opportunity_radar_ingests_dual_rust_parity_on_arbiter_and_lifecycle(
    tmp_path: Path,
) -> None:
    now_ms = 1_795_000_000_000

    # 1. Both dual-Rust shadows on joint arbiter + Rust lifecycle shadow on lifecycle report.
    joint_body = copy.deepcopy(_sample_joint_arbiter_replay_body())
    joint_body["rust_two_hop_shadow"] = _sample_rust_two_hop_shadow()
    joint_body["rust_arbiter_shadow"] = _sample_rust_arbiter_shadow()
    joint_path = tmp_path / "joint_dual_rust.json"
    joint_path.write_bytes(_seal_report(joint_body))

    lc_body = copy.deepcopy(_sample_opportunity_lifecycle_body())
    model_sha = lc_body["lifecycle_model"]["model_sha256"]
    lc_body["rust_lifecycle_shadow"] = _sample_rust_lifecycle_shadow(
        model_sha256=model_sha, pool_count=3, observations_count=31, divergent=False
    )
    lc_path = tmp_path / "lifecycle_rust.json"
    lc_path.write_bytes(_seal_report(lc_body))

    out_dir = tmp_path / "radar-dual-rust"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_dir),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-route-arbiter-json",
                str(joint_path),
                "--opportunity-lifecycle-json",
                str(lc_path),
            ]
        )
        == 0
    )
    rep = json.loads((out_dir / "radar_report.json").read_bytes())
    ra_rp = rep["reth_route_arbiter"]["rust_parity"]
    _assert_no_floats(ra_rp)
    assert ra_rp["mode"] == "shadow"
    assert ra_rp["all_matched"] is True
    assert ra_rp["total_mismatches"] == 0
    assert ra_rp["two_hop"]["blocks_exact_zero_wei"] == 45
    assert ra_rp["two_hop"]["median_rust_us"] == 44
    assert ra_rp["arbiter"]["blocks_exact_sha256_matched"] == 45
    assert ra_rp["arbiter"]["median_rust_us"] == 156
    assert ra_rp["execution_eligible"] is False
    assert ra_rp["counts_toward_direct_5bps_gate"] is False

    lc_rp = rep["opportunity_lifecycle"]["rust_parity"]
    _assert_no_floats(lc_rp)
    assert lc_rp["mode"] == "shadow"
    assert lc_rp["exact_model_sha256_matched"] is True
    assert lc_rp["exact_dict_matched"] is True
    assert lc_rp["python_model_sha256"] == model_sha
    assert lc_rp["rust_model_sha256"] == model_sha
    assert lc_rp["mismatches_count"] == 0
    assert lc_rp["rust_lifecycle_us"] == 360
    assert lc_rp["speedup_ratio"] == {"numerator": 140, "denominator": 9}
    assert lc_rp["execution_eligible"] is False

    cfg_path = tmp_path / "server_dual.toml"
    ops_db = tmp_path / "ops_dual.db"
    cfg_path.write_text(
        f'ops_token_required = false\n[databases]\nops = "{ops_db}"\nradar_run = "{out_dir}"\n',
        encoding="utf-8",
    )
    cfg = load_server_config(cfg_path)
    app = create_app(replace(cfg, databases=replace(cfg.databases, radar_run=out_dir)))
    with TestClient(app) as client:
        for endpoint in ("/api/v1/radar/summary", "/api/v1/radar/reth-burn"):
            data = client.get(endpoint).json()
            assert data["reth_route_arbiter"]["rust_parity"] == ra_rp
            assert data["opportunity_lifecycle"]["rust_parity"] == lc_rp
        eng = client.get("/api/v1/radar/engines").json()["engines"]
        assert eng["reth_route_arbiter"]["rust_parity"] == ra_rp
        assert eng["opportunity_lifecycle"]["rust_parity"] == lc_rp

    # 2. Honest divergent parity + single-engine arbiter parity are faithfully recorded.
    div_joint = copy.deepcopy(_sample_joint_arbiter_replay_body())
    div_joint["rust_two_hop_shadow"] = _sample_rust_two_hop_shadow(
        blocks_compared=45, blocks_mismatched=1, total_mismatches=2, max_abs_diff_wei="500"
    )
    div_joint_path = tmp_path / "joint_div.json"
    div_joint_path.write_bytes(_seal_report(div_joint))

    div_lc = copy.deepcopy(_sample_opportunity_lifecycle_body())
    div_lc["rust_lifecycle_shadow"] = _sample_rust_lifecycle_shadow(
        model_sha256=div_lc["lifecycle_model"]["model_sha256"],
        pool_count=3,
        observations_count=31,
        divergent=True,
    )
    div_lc_path = tmp_path / "lc_div.json"
    div_lc_path.write_bytes(_seal_report(div_lc))

    out_div = tmp_path / "radar-div-rust"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_div),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-route-arbiter-json",
                str(div_joint_path),
                "--opportunity-lifecycle-json",
                str(div_lc_path),
            ]
        )
        == 0
    )
    rep_div = json.loads((out_div / "radar_report.json").read_bytes())
    assert rep_div["reth_route_arbiter"]["rust_parity"]["all_matched"] is False
    assert rep_div["reth_route_arbiter"]["rust_parity"]["arbiter"] is None
    assert rep_div["reth_route_arbiter"]["rust_parity"]["total_mismatches"] == 2
    assert rep_div["opportunity_lifecycle"]["rust_parity"]["exact_model_sha256_matched"] is False
    assert rep_div["opportunity_lifecycle"]["rust_parity"]["mismatches_count"] == 1

    # 3. Track 1 broken-seal / missing rust_model_sha256 honest divergence is accepted cleanly.
    null_sha_lc = copy.deepcopy(_sample_opportunity_lifecycle_body())
    null_sha_shadow = _sample_rust_lifecycle_shadow(
        model_sha256=null_sha_lc["lifecycle_model"]["model_sha256"],
        pool_count=3,
        observations_count=31,
        divergent=True,
    )
    null_sha_shadow["rust_model_sha256"] = None
    null_sha_lc["rust_lifecycle_shadow"] = null_sha_shadow
    null_sha_path = tmp_path / "lc_null_rust_sha.json"
    null_sha_path.write_bytes(_seal_report(null_sha_lc))
    out_null_sha = tmp_path / "radar-null-rust-sha"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_null_sha),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--opportunity-lifecycle-json",
                str(null_sha_path),
            ]
        )
        == 0
    )
    rep_null_sha = json.loads((out_null_sha / "radar_report.json").read_bytes())
    assert rep_null_sha["opportunity_lifecycle"]["rust_parity"]["rust_model_sha256"] is None
    assert rep_null_sha["opportunity_lifecycle"]["rust_parity"]["mismatches_count"] == 1


@pytest.mark.parametrize(
    ("target", "tamper_case"),
    [
        ("arbiter", "two_hop_bad_mode"),
        ("arbiter", "two_hop_execution_eligible_true"),
        ("arbiter", "two_hop_direct_gate_true"),
        ("arbiter", "two_hop_all_matched_lies"),
        ("arbiter", "two_hop_blocks_exceed_evaluated"),
        ("arbiter", "two_hop_nonzero_diff_with_zero_mismatches"),
        ("arbiter", "arbiter_bad_mode"),
        ("arbiter", "arbiter_mismatches_conflict"),
        ("arbiter", "arbiter_speedup_zero_den"),
        ("lifecycle", "lifecycle_bad_mode"),
        ("lifecycle", "lifecycle_python_sha_mismatch"),
        ("lifecycle", "lifecycle_exact_sha_lies"),
        ("lifecycle", "lifecycle_exact_dict_without_sha"),
        ("lifecycle", "lifecycle_zero_mismatches_on_divergence"),
        ("lifecycle", "lifecycle_nonzero_mismatches_on_match"),
        ("lifecycle", "lifecycle_pool_count_mismatch"),
        ("lifecycle", "lifecycle_obs_below_sum"),
        ("lifecycle", "lifecycle_direct_gate_true"),
    ],
)
def test_opportunity_radar_refuses_tampered_dual_rust_parity(
    tmp_path: Path,
    target: str,
    tamper_case: str,
) -> None:
    flag = "--reth-route-arbiter-json" if target == "arbiter" else "--opportunity-lifecycle-json"
    artifact_path = tmp_path / f"bad_parity_{tamper_case}.json"

    if target == "arbiter":
        body = copy.deepcopy(_sample_joint_arbiter_replay_body())
        body["rust_two_hop_shadow"] = _sample_rust_two_hop_shadow()
        body["rust_arbiter_shadow"] = _sample_rust_arbiter_shadow()
        if tamper_case == "two_hop_bad_mode":
            body["rust_two_hop_shadow"]["mode"] = "live"
        elif tamper_case == "two_hop_execution_eligible_true":
            body["rust_two_hop_shadow"]["execution_eligible"] = True
        elif tamper_case == "two_hop_direct_gate_true":
            body["rust_two_hop_shadow"]["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "two_hop_all_matched_lies":
            body["rust_two_hop_shadow"]["blocks_exact_zero_wei"] = 44
            body["rust_two_hop_shadow"]["blocks_mismatched"] = 1
            body["rust_two_hop_shadow"]["total_mismatches"] = 1
            body["rust_two_hop_shadow"]["all_zero_wei_matched"] = True
        elif tamper_case == "two_hop_blocks_exceed_evaluated":
            body["rust_two_hop_shadow"]["blocks_compared"] = 46
            body["rust_two_hop_shadow"]["blocks_exact_zero_wei"] = 46
        elif tamper_case == "two_hop_nonzero_diff_with_zero_mismatches":
            body["rust_two_hop_shadow"]["max_abs_diff_wei"] = "1"
        elif tamper_case == "arbiter_bad_mode":
            body["rust_arbiter_shadow"]["mode"] = "off"
        elif tamper_case == "arbiter_mismatches_conflict":
            body["rust_arbiter_shadow"]["total_mismatches"] = 3
        elif tamper_case == "arbiter_speedup_zero_den":
            body["rust_arbiter_shadow"]["speedup_ratio"] = {"numerator": 10, "denominator": 0}
        artifact_path.write_bytes(_seal_report(body))
    else:
        body = copy.deepcopy(_sample_opportunity_lifecycle_body())
        model_sha = body["lifecycle_model"]["model_sha256"]
        body["rust_lifecycle_shadow"] = _sample_rust_lifecycle_shadow(
            model_sha256=model_sha, pool_count=3, observations_count=31, divergent=False
        )
        if tamper_case == "lifecycle_bad_mode":
            body["rust_lifecycle_shadow"]["mode"] = "live"
        elif tamper_case == "lifecycle_python_sha_mismatch":
            body["rust_lifecycle_shadow"]["python_model_sha256"] = "0" * 64
            body["rust_lifecycle_shadow"]["rust_model_sha256"] = "0" * 64
        elif tamper_case == "lifecycle_exact_sha_lies":
            body["rust_lifecycle_shadow"]["rust_model_sha256"] = "1" * 64
            body["rust_lifecycle_shadow"]["exact_model_sha256_matched"] = True
        elif tamper_case == "lifecycle_exact_dict_without_sha":
            body["rust_lifecycle_shadow"]["rust_model_sha256"] = "1" * 64
            body["rust_lifecycle_shadow"]["exact_model_sha256_matched"] = False
            body["rust_lifecycle_shadow"]["exact_dict_matched"] = True
            body["rust_lifecycle_shadow"]["mismatches_count"] = 1
        elif tamper_case == "lifecycle_zero_mismatches_on_divergence":
            body["rust_lifecycle_shadow"]["rust_model_sha256"] = "1" * 64
            body["rust_lifecycle_shadow"]["exact_model_sha256_matched"] = False
            body["rust_lifecycle_shadow"]["exact_dict_matched"] = False
            body["rust_lifecycle_shadow"]["mismatches_count"] = 0
        elif tamper_case == "lifecycle_nonzero_mismatches_on_match":
            body["rust_lifecycle_shadow"]["mismatches_count"] = 1
        elif tamper_case == "lifecycle_pool_count_mismatch":
            body["rust_lifecycle_shadow"]["pool_count"] = 2
        elif tamper_case == "lifecycle_obs_below_sum":
            body["rust_lifecycle_shadow"]["observations_count"] = 30
        elif tamper_case == "lifecycle_direct_gate_true":
            body["rust_lifecycle_shadow"]["counts_toward_direct_5bps_gate"] = True
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused-parity-{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795000000000",
            "--bench-iters",
            "5",
            flag,
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _sample_wave35_campaign_deep_telemetry(
    *,
    unknown_base_fee_count: int = 0,
) -> dict[str, Any]:
    zero_rc = {
        "inventory_only": 0,
        "direct_eth_reth": 0,
        "wsteth_two_hop": 0,
        "other_multi_venue": 0,
        "unverified_conservation": 0,
    }
    if unknown_base_fee_count == 0:
        true_bf = {
            "lt_0_1_gwei": _mk_attr_bucket(
                {**zero_rc, "inventory_only": 2, "direct_eth_reth": 2},
                950_000_000_000_000_000,
                min_wei="0",
                max_wei_exclusive="100000000",
            ),
            "0_1_to_0_3_gwei": _mk_attr_bucket(
                {**zero_rc, "inventory_only": 1, "direct_eth_reth": 1, "wsteth_two_hop": 1},
                1_250_000_000_000_000_000,
                min_wei="100000000",
                max_wei_exclusive="300000000",
            ),
            "0_3_to_0_6_gwei": _mk_attr_bucket(
                {**zero_rc, "wsteth_two_hop": 1, "other_multi_venue": 1},
                600_000_000_000_000_000,
                min_wei="300000000",
                max_wei_exclusive="600000000",
            ),
            "0_6_to_1_5_gwei": _mk_attr_bucket(
                {**zero_rc, "unverified_conservation": 1},
                0,
                min_wei="600000000",
                max_wei_exclusive="1500000000",
            ),
            "gte_1_5_gwei": _mk_attr_bucket(
                zero_rc,
                0,
                min_wei="1500000000",
                max_wei_exclusive=None,
            ),
        }
        bidding = {
            "inventory_only": {
                "known_priority_fee_count": 3,
                "unknown_priority_fee_count": 0,
                "zero_priority_fee_count": 2,
                "positive_priority_fee_count": 1,
                "zero_priority_share_bps": 6_666,
                "priority_fee_paid_sum_wei": "120000000000000",
                "median_priority_fee_wei": 0,
            },
            "direct_eth_reth": {
                "known_priority_fee_count": 3,
                "unknown_priority_fee_count": 0,
                "zero_priority_fee_count": 3,
                "positive_priority_fee_count": 0,
                "zero_priority_share_bps": 10_000,
                "priority_fee_paid_sum_wei": "0",
                "median_priority_fee_wei": 0,
            },
            "wsteth_two_hop": {
                "known_priority_fee_count": 2,
                "unknown_priority_fee_count": 0,
                "zero_priority_fee_count": 0,
                "positive_priority_fee_count": 2,
                "zero_priority_share_bps": 0,
                "priority_fee_paid_sum_wei": "480000000000000",
                "median_priority_fee_wei": 500_000_000,
            },
            "other_multi_venue": {
                "known_priority_fee_count": 1,
                "unknown_priority_fee_count": 0,
                "zero_priority_fee_count": 1,
                "positive_priority_fee_count": 0,
                "zero_priority_share_bps": 10_000,
                "priority_fee_paid_sum_wei": "0",
                "median_priority_fee_wei": 0,
            },
            "unverified_conservation": {
                "known_priority_fee_count": 1,
                "unknown_priority_fee_count": 0,
                "zero_priority_fee_count": 0,
                "positive_priority_fee_count": 1,
                "zero_priority_share_bps": 0,
                "priority_fee_paid_sum_wei": "90000000000000",
                "median_priority_fee_wei": 300_000_000,
            },
        }
    else:
        # 2 receipts have unknown base_fee_wei (1 inventory_only + 1 unverified_conservation).
        true_bf = {
            "lt_0_1_gwei": _mk_attr_bucket(
                {**zero_rc, "inventory_only": 1, "direct_eth_reth": 2},
                450_000_000_000_000_000,
                min_wei="0",
                max_wei_exclusive="100000000",
            ),
            "0_1_to_0_3_gwei": _mk_attr_bucket(
                {**zero_rc, "inventory_only": 1, "direct_eth_reth": 1, "wsteth_two_hop": 1},
                750_000_000_000_000_000,
                min_wei="100000000",
                max_wei_exclusive="300000000",
            ),
            "0_3_to_0_6_gwei": _mk_attr_bucket(
                {**zero_rc, "wsteth_two_hop": 1, "other_multi_venue": 1},
                500_000_000_000_000_000,
                min_wei="300000000",
                max_wei_exclusive="600000000",
            ),
            "0_6_to_1_5_gwei": _mk_attr_bucket(
                zero_rc,
                0,
                min_wei="600000000",
                max_wei_exclusive="1500000000",
            ),
            "gte_1_5_gwei": _mk_attr_bucket(
                zero_rc,
                0,
                min_wei="1500000000",
                max_wei_exclusive=None,
            ),
        }
        bidding = {
            "inventory_only": {
                "known_priority_fee_count": 2,
                "unknown_priority_fee_count": 1,
                "zero_priority_fee_count": 1,
                "positive_priority_fee_count": 1,
                "zero_priority_share_bps": 5_000,
                "priority_fee_paid_sum_wei": "120000000000000",
                "median_priority_fee_wei": 0,
            },
            "direct_eth_reth": {
                "known_priority_fee_count": 3,
                "unknown_priority_fee_count": 0,
                "zero_priority_fee_count": 3,
                "positive_priority_fee_count": 0,
                "zero_priority_share_bps": 10_000,
                "priority_fee_paid_sum_wei": "0",
                "median_priority_fee_wei": 0,
            },
            "wsteth_two_hop": {
                "known_priority_fee_count": 2,
                "unknown_priority_fee_count": 0,
                "zero_priority_fee_count": 1,
                "positive_priority_fee_count": 1,
                "zero_priority_share_bps": 5_000,
                "priority_fee_paid_sum_wei": "240000000000000",
                "median_priority_fee_wei": 0,
            },
            "other_multi_venue": {
                "known_priority_fee_count": 1,
                "unknown_priority_fee_count": 0,
                "zero_priority_fee_count": 1,
                "positive_priority_fee_count": 0,
                "zero_priority_share_bps": 10_000,
                "priority_fee_paid_sum_wei": "0",
                "median_priority_fee_wei": 0,
            },
            "unverified_conservation": {
                "known_priority_fee_count": 0,
                "unknown_priority_fee_count": 1,
                "zero_priority_fee_count": 0,
                "positive_priority_fee_count": 0,
                "zero_priority_share_bps": 0,
                "priority_fee_paid_sum_wei": "0",
                "median_priority_fee_wei": None,
            },
        }
    gas_used = {
        "inventory_only": {
            "n": 3,
            "min": 140_000,
            "p25": 140_000,
            "median": 155_000,
            "p75": 170_000,
            "max": 170_000,
        },
        "direct_eth_reth": {
            "n": 3,
            "min": 210_000,
            "p25": 210_000,
            "median": 235_000,
            "p75": 260_000,
            "max": 260_000,
        },
        "wsteth_two_hop": {
            "n": 2,
            "min": 280_000,
            "p25": 280_000,
            "median": 280_000,
            "p75": 310_000,
            "max": 310_000,
        },
        "other_multi_venue": {
            "n": 1,
            "min": 395_000,
            "p25": 395_000,
            "median": 395_000,
            "p75": 395_000,
            "max": 395_000,
        },
        "unverified_conservation": {
            "n": 1,
            "min": 190_000,
            "p25": 190_000,
            "median": 190_000,
            "p75": 190_000,
            "max": 190_000,
        },
    }
    return {
        "true_base_fee_regime_matrix": true_bf,
        "unknown_base_fee_count": unknown_base_fee_count,
        "bidding_channel_matrix": bidding,
        "gas_used_by_route_class": gas_used,
    }


def _sample_rust_direct_shadow(
    *,
    blocks_compared: int = 45,
    blocks_mismatched: int = 0,
    total_mismatches: int = 0,
    max_abs_diff_wei: str = "0",
    total_rust_us: int | None = None,
) -> dict[str, Any]:
    blocks_exact = blocks_compared - blocks_mismatched
    all_matched = (
        blocks_compared > 0
        and blocks_mismatched == 0
        and total_mismatches == 0
        and max_abs_diff_wei == "0"
    )
    py_total = 250 * blocks_compared
    rust_total = (90 * blocks_compared) if total_rust_us is None else total_rust_us
    rust_med = 0 if rust_total == 0 else min(90, rust_total)
    py_med = 0 if py_total == 0 else min(250, py_total)
    speedup: dict[str, int] | None = None
    if rust_total > 0:
        ratio = Fraction(py_total, rust_total)
        speedup = {"numerator": ratio.numerator, "denominator": ratio.denominator}
    return {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_exact_zero_wei": blocks_exact,
        "blocks_mismatched": blocks_mismatched,
        "total_pools_compared": blocks_compared * 3,
        "total_mismatches": total_mismatches,
        "max_abs_diff_wei": max_abs_diff_wei,
        "all_zero_wei_matched": all_matched,
        "median_python_us": py_med,
        "median_rust_us": rust_med,
        "total_python_us": py_total,
        "total_rust_us": rust_total,
        "speedup_ratio": speedup,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def test_opportunity_radar_ingests_wave35_campaign_deep_telemetry_and_compat(
    tmp_path: Path,
) -> None:
    now_ms = 1_795_000_000_000

    # 1. Wave 35 full deep campaign telemetry (unknown_base_fee_count=0).
    attr_w35 = copy.deepcopy(_sample_campaign_attribution_body())
    attr_w35["summary"].update(_sample_wave35_campaign_deep_telemetry(unknown_base_fee_count=0))
    w35_path = tmp_path / "campaign_attribution_w35.json"
    w35_path.write_bytes(_seal_report(attr_w35))
    expected_sha = sha256_hex(canonical_json(attr_w35))

    out_w35 = tmp_path / "radar-w35-attr"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_w35),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-campaign-attribution-json",
                str(w35_path),
            ]
        )
        == 0
    )
    rep = json.loads((out_w35 / "radar_report.json").read_bytes())
    man = json.loads((out_w35 / "evidence_manifest.json").read_bytes())
    assert man["reth_campaign_attribution_sha256"] == expected_sha
    ca = rep["reth_campaign_attribution"]
    _assert_no_floats(ca)
    assert ca["unknown_base_fee_count"] == 0
    assert ca["true_base_fee_regime_matrix"]["lt_0_1_gwei"]["min_wei"] == "0"
    assert ca["true_base_fee_regime_matrix"]["lt_0_1_gwei"]["max_wei_exclusive"] == "100000000"
    assert ca["true_base_fee_regime_matrix"]["lt_0_1_gwei"]["total_receipts"] == 4
    assert ca["true_base_fee_regime_matrix"]["gte_1_5_gwei"]["max_wei_exclusive"] is None
    assert ca["bidding_channel_matrix"]["direct_eth_reth"]["zero_priority_share_bps"] == 10_000
    assert ca["bidding_channel_matrix"]["wsteth_two_hop"]["median_priority_fee_wei"] == 500_000_000
    assert ca["gas_used_by_route_class"]["direct_eth_reth"]["median"] == 235_000

    cfg_path = tmp_path / "server_w35_attr.toml"
    ops_db = tmp_path / "ops_w35_attr.db"
    cfg_path.write_text(
        f'ops_token_required = false\n[databases]\nops = "{ops_db}"\nradar_run = "{out_w35}"\n',
        encoding="utf-8",
    )
    cfg = load_server_config(cfg_path)
    app = create_app(replace(cfg, databases=replace(cfg.databases, radar_run=out_w35)))
    with TestClient(app) as client:
        for route in ("/api/v1/radar/summary", "/api/v1/radar/reth-burn"):
            resp = client.get(route)
            assert resp.status_code == 200
            assert resp.json()["reth_campaign_attribution"] == ca
        eng = client.get("/api/v1/radar/engines", params={"name": "reth_campaign_attribution"})
        assert eng.status_code == 200
        assert eng.json()["engines"]["reth_campaign_attribution"] == ca

    # 2. Wave 35 with unknown_base_fee_count=2 and known_priority_fee_count=0 (null median).
    attr_unk = copy.deepcopy(_sample_campaign_attribution_body())
    attr_unk["summary"].update(_sample_wave35_campaign_deep_telemetry(unknown_base_fee_count=2))
    unk_path = tmp_path / "campaign_attribution_w35_unk.json"
    unk_path.write_bytes(_seal_report(attr_unk))
    out_unk = tmp_path / "radar-w35-attr-unk"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_unk),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-campaign-attribution-json",
                str(unk_path),
            ]
        )
        == 0
    )
    ca_unk = json.loads((out_unk / "radar_report.json").read_bytes())["reth_campaign_attribution"]
    assert ca_unk["unknown_base_fee_count"] == 2
    assert (
        ca_unk["bidding_channel_matrix"]["unverified_conservation"]["median_priority_fee_wei"]
        is None
    )

    # 3. Zero-receipt Wave 35 report with all-null gas_used quantiles.
    attr_zero = copy.deepcopy(_sample_campaign_attribution_body(zero_receipts=True))
    zero_rc = {
        "inventory_only": 0,
        "direct_eth_reth": 0,
        "wsteth_two_hop": 0,
        "other_multi_venue": 0,
        "unverified_conservation": 0,
    }
    attr_zero["summary"]["true_base_fee_regime_matrix"] = copy.deepcopy(
        attr_zero["summary"]["base_fee_regime_matrix"]
    )
    attr_zero["summary"]["unknown_base_fee_count"] = 0
    attr_zero["summary"]["bidding_channel_matrix"] = {
        rc: {
            "known_priority_fee_count": 0,
            "unknown_priority_fee_count": 0,
            "zero_priority_fee_count": 0,
            "positive_priority_fee_count": 0,
            "zero_priority_share_bps": 0,
            "priority_fee_paid_sum_wei": "0",
            "median_priority_fee_wei": None,
        }
        for rc in zero_rc
    }
    attr_zero["summary"]["gas_used_by_route_class"] = {
        rc: {"n": 0, "min": None, "p25": None, "median": None, "p75": None, "max": None}
        for rc in zero_rc
    }
    zero_path = tmp_path / "campaign_attribution_w35_zero.json"
    zero_path.write_bytes(_seal_report(attr_zero))
    out_zero = tmp_path / "radar-w35-attr-zero"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_zero),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-campaign-attribution-json",
                str(zero_path),
            ]
        )
        == 0
    )
    ca_zero = json.loads((out_zero / "radar_report.json").read_bytes())["reth_campaign_attribution"]
    assert ca_zero["gas_used_by_route_class"]["direct_eth_reth"]["median"] is None

    # 4. Wave 34 backward compatibility: absent optional keys stay omitted.
    w34_path = tmp_path / "campaign_attribution_w34_compat.json"
    w34_path.write_bytes(_seal_report(_sample_campaign_attribution_body()))
    out_w34 = tmp_path / "radar-w34-compat"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_w34),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-campaign-attribution-json",
                str(w34_path),
            ]
        )
        == 0
    )
    ca_w34 = json.loads((out_w34 / "radar_report.json").read_bytes())["reth_campaign_attribution"]
    for key in (
        "true_base_fee_regime_matrix",
        "unknown_base_fee_count",
        "bidding_channel_matrix",
        "gas_used_by_route_class",
    ):
        assert key not in ca_w34


@pytest.mark.parametrize(
    "tamper_case",
    [
        "true_bf_without_unknown_count",
        "unknown_count_without_true_bf",
        "true_bf_bad_bounds",
        "true_bf_missing_bounds",
        "true_bf_sum_mismatch",
        "true_bf_class_mismatch_zero_unknown",
        "true_bf_burned_mismatch_zero_unknown",
        "true_bf_bool_unknown_count",
        "bidding_missing_route_class",
        "bidding_known_unknown_mismatch",
        "bidding_zero_positive_mismatch",
        "bidding_share_bps_mismatch",
        "bidding_nonzero_tip_sum_zero_positive",
        "bidding_nonnull_median_zero_known",
        "bidding_null_median_when_known",
        "bidding_zero_median_all_positive",
        "bidding_unknown_sum_disagrees_with_unknown_base_fee",
        "gas_n_mismatch",
        "gas_out_of_order_p25_gt_median",
        "gas_out_of_order_p75_gt_max",
        "gas_nonnull_when_n_zero",
        "gas_null_when_n_positive",
        "gas_n1_mismatch",
        "gas_float_quantile",
    ],
)
def test_opportunity_radar_refuses_tampered_wave35_campaign_deep_telemetry(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    attr_path = tmp_path / f"bad_w35_attr_{tamper_case}.json"
    if tamper_case == "gas_nonnull_when_n_zero":
        body = copy.deepcopy(_sample_campaign_attribution_body(zero_receipts=True))
        body["summary"]["gas_used_by_route_class"] = {
            rc: {"n": 0, "min": None, "p25": None, "median": None, "p75": None, "max": None}
            for rc in body["summary"]["route_class_counts"]
        }
        body["summary"]["gas_used_by_route_class"]["direct_eth_reth"]["median"] = 100
        attr_path.write_bytes(_seal_report(body))
    elif tamper_case == "bidding_nonnull_median_zero_known":
        body = copy.deepcopy(_sample_campaign_attribution_body())
        body["summary"].update(_sample_wave35_campaign_deep_telemetry(unknown_base_fee_count=2))
        body["summary"]["bidding_channel_matrix"]["unverified_conservation"][
            "median_priority_fee_wei"
        ] = 0
        attr_path.write_bytes(_seal_report(body))
    else:
        body = copy.deepcopy(_sample_campaign_attribution_body())
        body["summary"].update(_sample_wave35_campaign_deep_telemetry(unknown_base_fee_count=0))
        if tamper_case == "true_bf_without_unknown_count":
            del body["summary"]["unknown_base_fee_count"]
        elif tamper_case == "unknown_count_without_true_bf":
            del body["summary"]["true_base_fee_regime_matrix"]
        elif tamper_case == "true_bf_bad_bounds":
            body["summary"]["true_base_fee_regime_matrix"]["lt_0_1_gwei"]["max_wei_exclusive"] = (
                "100000001"
            )
        elif tamper_case == "true_bf_missing_bounds":
            del body["summary"]["true_base_fee_regime_matrix"]["lt_0_1_gwei"]["min_wei"]
        elif tamper_case == "true_bf_sum_mismatch":
            body["summary"]["unknown_base_fee_count"] = 1
        elif tamper_case == "true_bf_class_mismatch_zero_unknown":
            b0 = body["summary"]["true_base_fee_regime_matrix"]["lt_0_1_gwei"]
            b0["route_class_counts"]["inventory_only"] = 1
            b0["route_class_counts"]["direct_eth_reth"] = 3
            b0["route_class_share_bps"]["inventory_only"] = 2_500
            b0["route_class_share_bps"]["direct_eth_reth"] = 7_500
        elif tamper_case == "true_bf_burned_mismatch_zero_unknown":
            body["summary"]["true_base_fee_regime_matrix"]["lt_0_1_gwei"][
                "total_reth_burned_wei"
            ] = "950000000000000001"
        elif tamper_case == "true_bf_bool_unknown_count":
            body["summary"]["unknown_base_fee_count"] = False
        elif tamper_case == "bidding_missing_route_class":
            del body["summary"]["bidding_channel_matrix"]["unverified_conservation"]
        elif tamper_case == "bidding_known_unknown_mismatch":
            body["summary"]["bidding_channel_matrix"]["direct_eth_reth"][
                "unknown_priority_fee_count"
            ] = 1
        elif tamper_case == "bidding_zero_positive_mismatch":
            body["summary"]["bidding_channel_matrix"]["direct_eth_reth"][
                "positive_priority_fee_count"
            ] = 1
        elif tamper_case == "bidding_share_bps_mismatch":
            body["summary"]["bidding_channel_matrix"]["inventory_only"][
                "zero_priority_share_bps"
            ] = 6_667
        elif tamper_case == "bidding_nonzero_tip_sum_zero_positive":
            body["summary"]["bidding_channel_matrix"]["direct_eth_reth"][
                "priority_fee_paid_sum_wei"
            ] = "1"
        elif tamper_case == "bidding_null_median_when_known":
            body["summary"]["bidding_channel_matrix"]["direct_eth_reth"][
                "median_priority_fee_wei"
            ] = None
        elif tamper_case == "bidding_zero_median_all_positive":
            body["summary"]["bidding_channel_matrix"]["wsteth_two_hop"][
                "median_priority_fee_wei"
            ] = 0
        elif tamper_case == "bidding_unknown_sum_disagrees_with_unknown_base_fee":
            body["summary"]["bidding_channel_matrix"]["direct_eth_reth"] = {
                "known_priority_fee_count": 2,
                "unknown_priority_fee_count": 1,
                "zero_priority_fee_count": 2,
                "positive_priority_fee_count": 0,
                "zero_priority_share_bps": 10_000,
                "priority_fee_paid_sum_wei": "0",
                "median_priority_fee_wei": 0,
            }
        elif tamper_case == "gas_n_mismatch":
            body["summary"]["gas_used_by_route_class"]["direct_eth_reth"]["n"] = 2
        elif tamper_case == "gas_out_of_order_p25_gt_median":
            body["summary"]["gas_used_by_route_class"]["direct_eth_reth"]["p25"] = 240_000
        elif tamper_case == "gas_out_of_order_p75_gt_max":
            body["summary"]["gas_used_by_route_class"]["direct_eth_reth"]["p75"] = 270_000
        elif tamper_case == "gas_null_when_n_positive":
            body["summary"]["gas_used_by_route_class"]["direct_eth_reth"]["median"] = None
        elif tamper_case == "gas_n1_mismatch":
            body["summary"]["gas_used_by_route_class"]["other_multi_venue"]["max"] = 400_000
        elif tamper_case == "gas_float_quantile":
            raw_bytes = _seal_report(body)
            attr_path.write_bytes(raw_bytes.replace(b"235000", b"235000.5"))
            out_dir = tmp_path / f"refused-w35-attr-{tamper_case}"
            code = radar_main(
                [
                    "--mode",
                    "synthetic",
                    "--out",
                    str(out_dir),
                    "--now-ms",
                    "1795000000000",
                    "--bench-iters",
                    "5",
                    "--reth-campaign-attribution-json",
                    str(attr_path),
                ]
            )
            assert code == 2
            assert not (out_dir / "radar_report.json").exists()
            return
        attr_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused-w35-attr-{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795000000000",
            "--bench-iters",
            "5",
            "--reth-campaign-attribution-json",
            str(attr_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def test_opportunity_radar_ingests_wave35_tri_rust_parity_and_direct_only(
    tmp_path: Path,
) -> None:
    now_ms = 1_795_000_000_000

    # 1. Full Tri-Rust parity (direct + two_hop + arbiter) all matched.
    tri_body = copy.deepcopy(_sample_joint_arbiter_replay_body())
    tri_body["rust_direct_shadow"] = _sample_rust_direct_shadow(blocks_compared=45)
    tri_body["rust_two_hop_shadow"] = _sample_rust_two_hop_shadow(blocks_compared=45)
    tri_body["rust_arbiter_shadow"] = _sample_rust_arbiter_shadow(blocks_compared=45)
    tri_path = tmp_path / "joint_tri_rust.json"
    tri_path.write_bytes(_seal_report(tri_body))

    out_tri = tmp_path / "radar-tri-rust"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_tri),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-route-arbiter-json",
                str(tri_path),
            ]
        )
        == 0
    )
    rep_tri = json.loads((out_tri / "radar_report.json").read_bytes())
    ra_rp = rep_tri["reth_route_arbiter"]["rust_parity"]
    _assert_no_floats(ra_rp)
    assert ra_rp["mode"] == "shadow"
    assert ra_rp["all_matched"] is True
    assert ra_rp["total_mismatches"] == 0
    assert ra_rp["direct"]["blocks_compared"] == 45
    assert ra_rp["direct"]["blocks_exact_zero_wei"] == 45
    assert ra_rp["direct"]["total_pools_compared"] == 135
    assert ra_rp["direct"]["max_abs_diff_wei"] == "0"
    assert ra_rp["direct"]["median_python_us"] == 250
    assert ra_rp["direct"]["median_rust_us"] == 90
    assert ra_rp["direct"]["total_python_us"] == 11_250
    assert ra_rp["direct"]["total_rust_us"] == 4_050
    assert ra_rp["direct"]["speedup_ratio"] == {"numerator": 25, "denominator": 9}
    assert ra_rp["direct"]["execution_eligible"] is False
    assert ra_rp["direct"]["counts_toward_direct_5bps_gate"] is False

    cfg_path = tmp_path / "server_tri.toml"
    ops_db = tmp_path / "ops_tri.db"
    cfg_path.write_text(
        f'ops_token_required = false\n[databases]\nops = "{ops_db}"\nradar_run = "{out_tri}"\n',
        encoding="utf-8",
    )
    cfg = load_server_config(cfg_path)
    app = create_app(replace(cfg, databases=replace(cfg.databases, radar_run=out_tri)))
    with TestClient(app) as client:
        for route in ("/api/v1/radar/summary", "/api/v1/radar/reth-burn"):
            assert client.get(route).json()["reth_route_arbiter"]["rust_parity"] == ra_rp
        assert (
            client.get("/api/v1/radar/engines").json()["engines"]["reth_route_arbiter"][
                "rust_parity"
            ]
            == ra_rp
        )

    # 2. Honest direct divergence folds into rust_parity.total_mismatches & all_matched=False.
    div_body = copy.deepcopy(_sample_joint_arbiter_replay_body())
    div_body["rust_direct_shadow"] = _sample_rust_direct_shadow(
        blocks_compared=45, blocks_mismatched=1, total_mismatches=2, max_abs_diff_wei="1"
    )
    div_body["rust_two_hop_shadow"] = _sample_rust_two_hop_shadow(blocks_compared=45)
    div_body["rust_arbiter_shadow"] = _sample_rust_arbiter_shadow(blocks_compared=45)
    div_path = tmp_path / "joint_tri_rust_div.json"
    div_path.write_bytes(_seal_report(div_body))
    out_div = tmp_path / "radar-tri-rust-div"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_div),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-route-arbiter-json",
                str(div_path),
            ]
        )
        == 0
    )
    div_rp = json.loads((out_div / "radar_report.json").read_bytes())["reth_route_arbiter"][
        "rust_parity"
    ]
    assert div_rp["all_matched"] is False
    assert div_rp["total_mismatches"] == 2
    assert div_rp["direct"]["all_zero_wei_matched"] is False
    assert div_rp["two_hop"]["all_zero_wei_matched"] is True
    assert div_rp["arbiter"]["all_exact_sha256_matched"] is True

    # 3. Direct-only shadow (with zero total_rust_us -> null speedup_ratio).
    direct_only = copy.deepcopy(_sample_joint_arbiter_replay_body())
    direct_only["rust_direct_shadow"] = _sample_rust_direct_shadow(
        blocks_compared=45, total_rust_us=0
    )
    direct_only_path = tmp_path / "joint_direct_only.json"
    direct_only_path.write_bytes(_seal_report(direct_only))
    out_do = tmp_path / "radar-direct-only"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_do),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-route-arbiter-json",
                str(direct_only_path),
            ]
        )
        == 0
    )
    do_rp = json.loads((out_do / "radar_report.json").read_bytes())["reth_route_arbiter"][
        "rust_parity"
    ]
    assert do_rp["all_matched"] is True
    assert do_rp["two_hop"] is None
    assert do_rp["arbiter"] is None
    assert do_rp["direct"]["speedup_ratio"] is None

    # 4. Wave 34 Dual-Rust compatibility: "direct" key omitted when rust_direct_shadow absent.
    w34_joint = copy.deepcopy(_sample_joint_arbiter_replay_body())
    w34_joint["rust_two_hop_shadow"] = _sample_rust_two_hop_shadow(blocks_compared=45)
    w34_joint["rust_arbiter_shadow"] = _sample_rust_arbiter_shadow(blocks_compared=45)
    w34_path = tmp_path / "joint_w34_dual.json"
    w34_path.write_bytes(_seal_report(w34_joint))
    out_w34 = tmp_path / "radar-w34-dual"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_w34),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-route-arbiter-json",
                str(w34_path),
            ]
        )
        == 0
    )
    w34_rp = json.loads((out_w34 / "radar_report.json").read_bytes())["reth_route_arbiter"][
        "rust_parity"
    ]
    assert "direct" not in w34_rp


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_mode",
        "execution_eligible_true",
        "release_permitted_true",
        "promotion_evaluated_true",
        "direct_gate_true",
        "blocks_exceed_evaluated",
        "blocks_mismatched_conflict",
        "total_mismatches_exceeds_pools",
        "total_mismatches_below_blocks_mismatched",
        "nonzero_diff_with_zero_mismatches",
        "all_zero_wei_matched_lies",
        "median_exceeds_total_us",
        "speedup_null_with_pos_rust_us",
        "speedup_nonnull_with_zero_rust_us",
        "speedup_zero_num_with_pos_py_us",
        "speedup_zero_den",
        "bool_blocks_compared",
    ],
)
def test_opportunity_radar_refuses_tampered_rust_direct_shadow(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    body = copy.deepcopy(_sample_joint_arbiter_replay_body())
    body["rust_direct_shadow"] = _sample_rust_direct_shadow(blocks_compared=45)
    ds = body["rust_direct_shadow"]
    if tamper_case == "bad_mode":
        ds["mode"] = "live"
    elif tamper_case == "execution_eligible_true":
        ds["execution_eligible"] = True
    elif tamper_case == "release_permitted_true":
        ds["release_permitted"] = True
    elif tamper_case == "promotion_evaluated_true":
        ds["promotion_evaluated"] = True
    elif tamper_case == "direct_gate_true":
        ds["counts_toward_direct_5bps_gate"] = True
    elif tamper_case == "blocks_exceed_evaluated":
        ds["blocks_compared"] = 46
        ds["blocks_exact_zero_wei"] = 46
    elif tamper_case == "blocks_mismatched_conflict":
        ds["blocks_mismatched"] = 1
    elif tamper_case == "total_mismatches_exceeds_pools":
        ds["blocks_exact_zero_wei"] = 44
        ds["blocks_mismatched"] = 1
        ds["total_mismatches"] = 136
        ds["all_zero_wei_matched"] = False
    elif tamper_case == "total_mismatches_below_blocks_mismatched":
        ds["blocks_exact_zero_wei"] = 43
        ds["blocks_mismatched"] = 2
        ds["total_mismatches"] = 1
        ds["all_zero_wei_matched"] = False
    elif tamper_case == "nonzero_diff_with_zero_mismatches":
        ds["max_abs_diff_wei"] = "1"
    elif tamper_case == "all_zero_wei_matched_lies":
        ds["blocks_exact_zero_wei"] = 44
        ds["blocks_mismatched"] = 1
        ds["total_mismatches"] = 1
        ds["all_zero_wei_matched"] = True
    elif tamper_case == "median_exceeds_total_us":
        ds["median_rust_us"] = ds["total_rust_us"] + 1
    elif tamper_case == "speedup_null_with_pos_rust_us":
        ds["speedup_ratio"] = None
    elif tamper_case == "speedup_nonnull_with_zero_rust_us":
        ds["median_rust_us"] = 0
        ds["total_rust_us"] = 0
    elif tamper_case == "speedup_zero_num_with_pos_py_us":
        ds["speedup_ratio"] = {"numerator": 0, "denominator": 9}
    elif tamper_case == "speedup_zero_den":
        ds["speedup_ratio"] = {"numerator": 25, "denominator": 0}
    elif tamper_case == "bool_blocks_compared":
        ds["blocks_compared"] = True

    artifact_path = tmp_path / f"bad_direct_parity_{tamper_case}.json"
    artifact_path.write_bytes(_seal_report(body))
    out_dir = tmp_path / f"refused-direct-{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795000000000",
            "--bench-iters",
            "5",
            "--reth-route-arbiter-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _sample_campaign_closeout_body(
    *,
    runs_completed: int = 76,
    target_runs: int = 84,
    include_pbs_drill: bool = True,
    include_input_digests: bool = True,
    hardfork: str = "osaka",
    include_wave38_inventory: bool = False,
    inventory_gas: int | None = 105_432,
    inventory_mainnet_empty: bool = False,
    include_wave41_window: bool = False,
    forward_event_span_seconds: int | None = 604_800,
    zero_gap_verified: bool = True,
) -> dict[str, Any]:
    completion_bps = min(10_000, (runs_completed * 10_000) // target_runs)
    campaign_complete = runs_completed >= target_runs
    from_block = 26_690_312
    to_block = 26_736_330
    blocks_span = to_block - from_block + 1
    mainnet_gas: dict[str, dict[str, int | None]] = {
        "inventory_only": (
            {"n": 0, "min": None, "p25": None, "median": None, "p75": None, "max": None}
            if inventory_mainnet_empty
            else {
                "n": 14,
                "min": 137_149,
                "p25": 180_000,
                "median": 245_000,
                "p75": 290_000,
                "max": 350_000,
            }
        ),
        "direct_eth_reth": {
            "n": 3,
            "min": 204_416,
            "p25": 204_416,
            "median": 352_800,
            "p75": 410_000,
            "max": 410_000,
        },
        "wsteth_two_hop": {
            "n": 3,
            "min": 285_391,
            "p25": 285_391,
            "median": 419_655,
            "p75": 480_000,
            "max": 480_000,
        },
    }

    def _gas_cmp(mode: str, rc: str, executed: int, scenarios: list[str]) -> dict[str, Any]:
        q = mainnet_gas[rc]
        g_min = q["min"]
        g_p25 = q["p25"]
        g_med = q["median"]
        assert g_min is not None and g_p25 is not None and g_med is not None
        return {
            "executor_mode": mode,
            "mainnet_route_class": rc,
            "executed_gas_used": executed,
            "executed_scenarios": scenarios,
            "mainnet_sample_count": q["n"],
            "mainnet_min_gas": g_min,
            "mainnet_p25_gas": g_p25,
            "mainnet_median_gas": g_med,
            "delta_vs_median_gas": executed - g_med,
            "savings_vs_median_bps": ((g_med - executed) * 10_000) // g_med,
            "delta_vs_p25_gas": executed - g_p25,
            "savings_vs_p25_bps": ((g_p25 - executed) * 10_000) // g_p25,
            "delta_vs_min_gas": executed - g_min,
            "savings_vs_min_bps": ((g_min - executed) * 10_000) // g_min,
            "beats_mainnet_min": executed < g_min,
        }

    pbs_report_sha = sha256_hex(b"sample-pbs-drill-report-w37")
    pbs_summary: dict[str, Any] | None = None
    osaka_vs_mainnet: dict[str, dict[str, Any] | None] | None = None
    if include_pbs_drill:
        pbs_summary = {
            "schema": "oasis.reth-dynamic-pbs-drill.v1",
            "report_sha256": pbs_report_sha,
            "hardfork": hardfork,
            "fork_block_number": 26_736_330,
            "fork_block_hash": "0x" + "ab" * 32,
            "probe_size_reth_wei": "250000000000000000",
            "all_scenarios_passed": True,
            "all_invariants_passed": True,
            "self_bid_collisions_admitted": 0,
            "self_bid_collisions_prevented": 3,
            "dynamic_regime_switching_verified": True,
            "both_atomic_paths_executed_onchain": True,
            "both_atomic_paths_selected_naturally": True,
            "executed_atomic_gas_used": {
                "atomic_ekubo": 195_111,
                "atomic_wsteth_two_hop": 272_391,
            },
            "rust_dual_engine_consensus": {
                "enabled": True,
                "scenarios_verified": 3,
                "all_sha256_matched": True,
                "median_rust_arbiter_us": 134,
            },
            "lifecycle_calibration": {
                "enabled": True,
                "model_sha256": sha256_hex(b"sample-lifecycle-model-w37"),
                "fast_lag_blocks": 1,
                "slow_lag_blocks": 2,
                "revert_share_of_miss_bps": 2_500,
                "scenarios_calibrated": 3,
                "raw_vs_calibrated_winner_flips": 1,
            },
        }
        osaka_vs_mainnet = {
            "atomic_ekubo": _gas_cmp(
                "atomic_ekubo", "direct_eth_reth", 195_111, ["mid_base_fee_direct"]
            ),
            "atomic_wsteth_two_hop": _gas_cmp(
                "atomic_wsteth_two_hop", "wsteth_two_hop", 272_391, ["low_base_fee_two_hop"]
            ),
        }
        if include_wave38_inventory:
            pbs_summary["all_three_paths_executed_onchain"] = inventory_gas is not None
            pbs_summary["executed_inventory_gas_used"] = inventory_gas
            if inventory_gas is not None and not inventory_mainnet_empty:
                osaka_vs_mainnet["inventory"] = _gas_cmp(
                    "inventory",
                    "inventory_only",
                    inventory_gas,
                    ["regime_high_base_fee_inventory"],
                )

    wst_wei = "1000000000000000000"
    dir_wei = "2500000000000000000"
    vol_frac = Fraction(int(wst_wei), int(dir_wei))

    campaign_progress: dict[str, Any] = {
        "runs_completed": runs_completed,
        "target_runs": target_runs,
        "completion_bps": completion_bps,
        "campaign_complete": campaign_complete,
        "from_block": from_block,
        "to_block": to_block,
        "blocks_span": blocks_span,
        "zero_gap_verified": zero_gap_verified,
        "unique_receipts": 20,
        "conservation_verified_count": 20,
        "attribution_runs_scanned": max(runs_completed, 1),
        "attribution_raw_logs_verified_runs": max(runs_completed, 1),
        "total_reth_burned_wei": "5900000000000000000",
        "total_eth_redeemed_wei": "6608000000000000000",
        "requests_used": 936,
        "rpc_cost_usd_micros": 0,
    }
    if include_wave41_window:
        campaign_progress["forward_event_span_seconds"] = forward_event_span_seconds
        campaign_progress["seven_day_window_satisfied"] = (
            runs_completed >= target_runs
            and zero_gap_verified is True
            and forward_event_span_seconds is not None
            and forward_event_span_seconds >= 604_800
        )

    body: dict[str, Any] = {
        "schema": "oasis.reth-campaign-closeout.v1",
        "chain_id": 1,
        "requests_used": 0,
        "campaign_progress": campaign_progress,
        "empirical_regime_validation": {
            "unknown_base_fee_count": 0,
            "low_base_fee_inventory_share_bps": 6_000,
            "mid_base_fee_inventory_share_bps": 7_500,
            "high_base_fee_inventory_share_bps": 10_000,
            "elevated_base_fee_inventory_share_bps": 8_750,
            "high_base_fee_wsteth_receipts": 0,
            "above_0_6_gwei_total_receipts": 4,
            "inventory_share_rises_with_base_fee": True,
            "wsteth_eliminated_above_0_6_gwei": True,
            "inventory_zero_priority_share_bps": 5_000,
            "direct_zero_priority_share_bps": 6_666,
            "wsteth_zero_priority_share_bps": 0,
            "burn_size_direct_whale_share_bps": 10_000,
            "burn_size_whale_total_receipts": 2,
            "burn_size_whale_direct_receipts": 2,
            "wsteth_reth_burned_wei": wst_wei,
            "direct_reth_burned_wei": dir_wei,
            "wsteth_vs_direct_volume_ratio": {
                "numerator": vol_frac.numerator,
                "denominator": vol_frac.denominator,
            },
            "true_base_fee_buckets": {
                "lt_0_1_gwei": {
                    "total_receipts": 10,
                    "inventory_only_count": 6,
                    "inventory_only_share_bps": 6_000,
                    "direct_eth_reth_count": 2,
                    "direct_eth_reth_share_bps": 2_000,
                    "wsteth_two_hop_count": 2,
                    "wsteth_two_hop_share_bps": 2_000,
                    "total_reth_burned_wei": "3200000000000000000",
                },
                "0_1_to_0_3_gwei": {
                    "total_receipts": 2,
                    "inventory_only_count": 1,
                    "inventory_only_share_bps": 5_000,
                    "direct_eth_reth_count": 0,
                    "direct_eth_reth_share_bps": 0,
                    "wsteth_two_hop_count": 1,
                    "wsteth_two_hop_share_bps": 5_000,
                    "total_reth_burned_wei": "500000000000000000",
                },
                "0_3_to_0_6_gwei": {
                    "total_receipts": 4,
                    "inventory_only_count": 3,
                    "inventory_only_share_bps": 7_500,
                    "direct_eth_reth_count": 1,
                    "direct_eth_reth_share_bps": 2_500,
                    "wsteth_two_hop_count": 0,
                    "wsteth_two_hop_share_bps": 0,
                    "total_reth_burned_wei": "1400000000000000000",
                },
                "0_6_to_1_5_gwei": {
                    "total_receipts": 3,
                    "inventory_only_count": 3,
                    "inventory_only_share_bps": 10_000,
                    "direct_eth_reth_count": 0,
                    "direct_eth_reth_share_bps": 0,
                    "wsteth_two_hop_count": 0,
                    "wsteth_two_hop_share_bps": 0,
                    "total_reth_burned_wei": "600000000000000000",
                },
                "gte_1_5_gwei": {
                    "total_receipts": 1,
                    "inventory_only_count": 1,
                    "inventory_only_share_bps": 10_000,
                    "direct_eth_reth_count": 0,
                    "direct_eth_reth_share_bps": 0,
                    "wsteth_two_hop_count": 0,
                    "wsteth_two_hop_share_bps": 0,
                    "total_reth_burned_wei": "200000000000000000",
                },
            },
            "bidding_channels": {
                "inventory_only": {
                    "known_priority_fee_count": 14,
                    "unknown_priority_fee_count": 0,
                    "zero_priority_fee_count": 7,
                    "positive_priority_fee_count": 7,
                    "zero_priority_share_bps": 5_000,
                    "priority_fee_paid_sum_wei": "21000000000000",
                    "median_priority_fee_wei": 0,
                },
                "direct_eth_reth": {
                    "known_priority_fee_count": 3,
                    "unknown_priority_fee_count": 0,
                    "zero_priority_fee_count": 2,
                    "positive_priority_fee_count": 1,
                    "zero_priority_share_bps": 6_666,
                    "priority_fee_paid_sum_wei": "40000000000000",
                    "median_priority_fee_wei": 0,
                },
                "wsteth_two_hop": {
                    "known_priority_fee_count": 3,
                    "unknown_priority_fee_count": 0,
                    "zero_priority_fee_count": 0,
                    "positive_priority_fee_count": 3,
                    "zero_priority_share_bps": 0,
                    "priority_fee_paid_sum_wei": "90000000000000",
                    "median_priority_fee_wei": 300_000_000,
                },
            },
        },
        "executor_gas_benchmarks": {
            "mainnet_gas_used_by_route_class": mainnet_gas,
            "pbs_drill_summary": pbs_summary,
            "osaka_anvil_vs_mainnet": osaka_vs_mainnet,
        },
        "lifecycle_summary": None,
        "safety_and_gate_status": {
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
            "static_three_pool_5bps_gate_status": "unchanged_not_evaluated_here",
        },
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    if include_input_digests:
        dash_sha = sha256_hex(b"sample-dashboard-w37")
        body["input_digests"] = {
            "dashboard": {
                "filename": "dashboard.json",
                "schema": "oasis.reth-burn-campaign-dashboard.v1",
                "file_sha256": sha256_hex(b"sample-dashboard-file-w37"),
                "dashboard_sha256": dash_sha,
                "effective_sha256": dash_sha,
            },
            "attribution": {
                "filename": "attribution.json",
                "schema": "oasis.reth-campaign-attribution.v1",
                "file_sha256": sha256_hex(b"sample-attr-file-w37"),
                "report_sha256": sha256_hex(b"sample-attr-report-w37"),
            },
            "pbs_drill": (
                {
                    "filename": "pbs_drill.json",
                    "schema": "oasis.reth-dynamic-pbs-drill.v1",
                    "file_sha256": sha256_hex(b"sample-pbs-file-w37"),
                    "report_sha256": pbs_report_sha,
                }
                if include_pbs_drill
                else None
            ),
            "lifecycle": None,
        }
    return body


def _sample_rust_joint_block_shadow(
    *,
    blocks_compared: int = 45,
    blocks_mismatched: int = 0,
    total_mismatches: int = 0,
    total_rust_us: int | None = None,
) -> dict[str, Any]:
    blocks_all_exact = blocks_compared - blocks_mismatched
    median_py = 7_150 if blocks_compared > 0 else 0
    total_py = median_py * blocks_compared
    if total_rust_us is None:
        median_rust = 420 if blocks_compared > 0 else 0
        total_rust = median_rust * blocks_compared
    else:
        total_rust = total_rust_us
        median_rust = (
            0 if total_rust == 0 or blocks_compared == 0 else total_rust // blocks_compared
        )
    speedup: dict[str, int] | None = None
    if total_rust > 0:
        frac = Fraction(total_py, total_rust)
        speedup = {"numerator": frac.numerator, "denominator": frac.denominator}
    return {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_all_exact": blocks_all_exact,
        "blocks_mismatched": blocks_mismatched,
        "total_direct_pools_compared": blocks_compared * 3,
        "total_two_hop_rungs_compared": blocks_compared * 19,
        "total_stress_regimes_compared": blocks_compared * 4,
        "total_crossovers_compared": blocks_compared * 3,
        "total_mismatches": total_mismatches,
        "all_exact_matched": blocks_compared > 0
        and blocks_mismatched == 0
        and total_mismatches == 0,
        "median_python_us": median_py,
        "median_rust_us": median_rust,
        "total_python_us": total_py,
        "total_rust_us": total_rust,
        "speedup_ratio": speedup,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def test_opportunity_radar_ingests_campaign_closeout_and_omission_compat(
    tmp_path: Path,
) -> None:
    now_ms = 1_795_000_000_000

    # 1. Full sealed closeout JSON (passes canonical build_reth_campaign_closeout verifier!).
    closeout_bytes = _seal_report(_sample_campaign_closeout_body())
    closeout_doc = json.loads(closeout_bytes)
    assert verify_campaign_closeout_report(closeout_doc) is True
    closeout_path = tmp_path / "campaign_closeout.json"
    closeout_path.write_bytes(closeout_bytes)

    out_dir = tmp_path / "radar-closeout"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_dir),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-campaign-closeout-json",
                str(closeout_path),
            ]
        )
        == 0
    )
    report = json.loads((out_dir / "radar_report.json").read_bytes())
    manifest = json.loads((out_dir / "evidence_manifest.json").read_bytes())
    cc = report["reth_campaign_closeout"]
    _assert_no_floats(cc)
    assert manifest["reth_campaign_closeout_sha256"] == closeout_doc["report_sha256"]
    assert cc["available"] is True
    assert cc["schema"] == "oasis.reth-campaign-closeout.v1"
    assert cc["report_sha256"] == closeout_doc["report_sha256"]
    assert cc["chain_id"] == 1
    assert cc["requests_used"] == 0
    assert cc["campaign_progress"]["runs_completed"] == 76
    assert cc["campaign_progress"]["target_runs"] == 84
    assert cc["campaign_progress"]["completion_bps"] == 9_047
    assert cc["campaign_progress"]["campaign_complete"] is False
    assert cc["empirical_regime_validation"]["inventory_share_rises_with_base_fee"] is True
    assert cc["empirical_regime_validation"]["wsteth_eliminated_above_0_6_gwei"] is True
    osaka = cc["executor_gas_benchmarks"]["osaka_anvil_vs_mainnet"]
    assert osaka["atomic_ekubo"]["beats_mainnet_min"] is True
    assert osaka["atomic_ekubo"]["savings_vs_min_bps"] == 455
    assert osaka["atomic_wsteth_two_hop"]["beats_mainnet_min"] is True
    assert cc["safety_and_gate_status"]["static_three_pool_5bps_gate_status"] == (
        "unchanged_not_evaluated_here"
    )
    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        assert cc[flag] is False
        assert cc["safety_and_gate_status"][flag] is False

    cfg_path = tmp_path / "server_closeout.toml"
    ops_db = tmp_path / "ops_closeout.db"
    cfg_path.write_text(
        f'ops_token_required = false\n[databases]\nops = "{ops_db}"\nradar_run = "{out_dir}"\n',
        encoding="utf-8",
    )
    cfg = load_server_config(cfg_path)
    app = create_app(replace(cfg, databases=replace(cfg.databases, radar_run=out_dir)))
    with TestClient(app) as client:
        for route in ("/api/v1/radar/summary", "/api/v1/radar/reth-burn"):
            resp = client.get(route)
            assert resp.status_code == 200
            assert resp.json()["reth_campaign_closeout"] == cc
        eng = client.get("/api/v1/radar/engines", params={"name": "reth_campaign_closeout"})
        assert eng.status_code == 200
        assert eng.json()["engines"]["reth_campaign_closeout"] == cc

    # 2. Complete campaign without PBS drill + runs > target clamps completion_bps to 10_000.
    nopbs_bytes = _seal_report(
        _sample_campaign_closeout_body(runs_completed=90, target_runs=84, include_pbs_drill=False)
    )
    assert verify_campaign_closeout_report(json.loads(nopbs_bytes)) is True
    nopbs_path = tmp_path / "campaign_closeout_nopbs.json"
    nopbs_path.write_bytes(nopbs_bytes)
    out_nopbs = tmp_path / "radar-closeout-nopbs"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_nopbs),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-campaign-closeout-json",
                str(nopbs_path),
            ]
        )
        == 0
    )
    cc_nopbs = json.loads((out_nopbs / "radar_report.json").read_bytes())["reth_campaign_closeout"]
    assert cc_nopbs["campaign_progress"]["completion_bps"] == 10_000
    assert cc_nopbs["campaign_progress"]["campaign_complete"] is True
    assert cc_nopbs["executor_gas_benchmarks"]["pbs_drill_summary"] is None
    assert cc_nopbs["executor_gas_benchmarks"]["osaka_anvil_vs_mainnet"] is None

    # 3. Omission backward compatibility: absent flag emits neither section nor manifest key.
    out_omit = tmp_path / "radar-closeout-omit"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_omit),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
            ]
        )
        == 0
    )
    rep_omit = json.loads((out_omit / "radar_report.json").read_bytes())
    man_omit = json.loads((out_omit / "evidence_manifest.json").read_bytes())
    assert "reth_campaign_closeout" not in rep_omit
    assert "reth_campaign_closeout_sha256" not in man_omit


@pytest.mark.parametrize(
    "tamper_case",
    [
        "symlink_artifact",
        "bad_schema",
        "bad_sha256",
        "bad_chain_id",
        "nonzero_requests_used",
        "execution_eligible_true",
        "safety_direct_gate_true",
        "bad_static_gate_status",
        "target_runs_zero",
        "completion_bps_mismatch",
        "campaign_complete_lies",
        "blocks_span_mismatch",
        "conservation_exceeds_receipts",
        "bucket_sum_mismatch",
        "inventory_rises_lies",
        "wsteth_eliminated_lies",
        "volume_ratio_unreduced",
        "gas_quantiles_out_of_order",
        "osaka_nonnull_without_pbs",
        "osaka_beats_mainnet_min_lies",
        "osaka_savings_bps_mismatch",
        "float_in_closeout",
        "duplicate_key",
        "input_digests_pbs_sha_mismatch",
    ],
)
def test_opportunity_radar_refuses_tampered_campaign_closeout(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    artifact_path = tmp_path / f"bad_closeout_{tamper_case}.json"
    body = _sample_campaign_closeout_body()

    if tamper_case == "symlink_artifact":
        target = tmp_path / "real_closeout.json"
        target.write_bytes(_seal_report(body))
        artifact_path.symlink_to(target)
    elif tamper_case == "bad_sha256":
        sealed = json.loads(_seal_report(body))
        sealed["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(sealed))
    elif tamper_case == "float_in_closeout":
        raw = _seal_report(body)
        artifact_path.write_bytes(raw.replace(b'"completion_bps":9047', b'"completion_bps":9047.5'))
    elif tamper_case == "duplicate_key":
        raw = _seal_report(body)
        artifact_path.write_bytes(raw.replace(b'"chain_id":1,', b'"chain_id":1,"chain_id":1,', 1))
    else:
        if tamper_case == "bad_schema":
            body["schema"] = "oasis.reth-campaign-closeout.v2"
        elif tamper_case == "bad_chain_id":
            body["chain_id"] = 8453
        elif tamper_case == "nonzero_requests_used":
            body["requests_used"] = 1
        elif tamper_case == "execution_eligible_true":
            body["execution_eligible"] = True
        elif tamper_case == "safety_direct_gate_true":
            body["safety_and_gate_status"]["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "bad_static_gate_status":
            body["safety_and_gate_status"]["static_three_pool_5bps_gate_status"] = "passed"
        elif tamper_case == "target_runs_zero":
            body["campaign_progress"]["target_runs"] = 0
        elif tamper_case == "completion_bps_mismatch":
            body["campaign_progress"]["completion_bps"] = 9_048
        elif tamper_case == "campaign_complete_lies":
            body["campaign_progress"]["campaign_complete"] = True
        elif tamper_case == "blocks_span_mismatch":
            body["campaign_progress"]["blocks_span"] += 1
        elif tamper_case == "conservation_exceeds_receipts":
            body["campaign_progress"]["conservation_verified_count"] = 21
        elif tamper_case == "bucket_sum_mismatch":
            body["empirical_regime_validation"]["unknown_base_fee_count"] = 1
        elif tamper_case == "inventory_rises_lies":
            body["empirical_regime_validation"]["inventory_share_rises_with_base_fee"] = False
        elif tamper_case == "wsteth_eliminated_lies":
            body["empirical_regime_validation"]["wsteth_eliminated_above_0_6_gwei"] = False
        elif tamper_case == "volume_ratio_unreduced":
            body["empirical_regime_validation"]["wsteth_vs_direct_volume_ratio"] = {
                "numerator": 4,
                "denominator": 10,
            }
        elif tamper_case == "gas_quantiles_out_of_order":
            body["executor_gas_benchmarks"]["mainnet_gas_used_by_route_class"]["inventory_only"][
                "p25"
            ] = 260_000
        elif tamper_case == "osaka_nonnull_without_pbs":
            body["executor_gas_benchmarks"]["pbs_drill_summary"] = None
            body["input_digests"]["pbs_drill"] = None
        elif tamper_case == "osaka_beats_mainnet_min_lies":
            body["executor_gas_benchmarks"]["osaka_anvil_vs_mainnet"]["atomic_ekubo"][
                "beats_mainnet_min"
            ] = False
        elif tamper_case == "osaka_savings_bps_mismatch":
            body["executor_gas_benchmarks"]["osaka_anvil_vs_mainnet"]["atomic_ekubo"][
                "savings_vs_min_bps"
            ] = 456
        elif tamper_case == "input_digests_pbs_sha_mismatch":
            body["input_digests"]["pbs_drill"]["report_sha256"] = sha256_hex(b"other-pbs")
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused-closeout-{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795000000000",
            "--bench-iters",
            "5",
            "--reth-campaign-closeout-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def test_opportunity_radar_ingests_wave37_single_ffi_joint_block_parity_solo_and_combined(
    tmp_path: Path,
) -> None:
    now_ms = 1_795_000_000_000

    # 1. Combined Tri-Rust + Single-FFI joint_block parity all matched.
    quad_body = copy.deepcopy(_sample_joint_arbiter_replay_body())
    quad_body["rust_direct_shadow"] = _sample_rust_direct_shadow(blocks_compared=45)
    quad_body["rust_two_hop_shadow"] = _sample_rust_two_hop_shadow(blocks_compared=45)
    quad_body["rust_arbiter_shadow"] = _sample_rust_arbiter_shadow(blocks_compared=45)
    quad_body["rust_joint_block_shadow"] = _sample_rust_joint_block_shadow(blocks_compared=45)
    quad_path = tmp_path / "joint_quad_rust.json"
    quad_path.write_bytes(_seal_report(quad_body))

    out_quad = tmp_path / "radar-quad-rust"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_quad),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-route-arbiter-json",
                str(quad_path),
            ]
        )
        == 0
    )
    rep_quad = json.loads((out_quad / "radar_report.json").read_bytes())
    ra_rp = rep_quad["reth_route_arbiter"]["rust_parity"]
    _assert_no_floats(ra_rp)
    assert ra_rp["all_matched"] is True
    assert ra_rp["total_mismatches"] == 0
    jb = ra_rp["joint_block"]
    assert jb["mode"] == "shadow"
    assert jb["blocks_compared"] == 45
    assert jb["blocks_all_exact"] == 45
    assert jb["blocks_mismatched"] == 0
    assert jb["total_direct_pools_compared"] == 135
    assert jb["total_two_hop_rungs_compared"] == 855
    assert jb["total_stress_regimes_compared"] == 180
    assert jb["total_crossovers_compared"] == 135
    assert jb["all_exact_matched"] is True
    assert jb["median_rust_us"] == 420
    assert jb["speedup_ratio"] == {"numerator": 715, "denominator": 42}
    assert jb["execution_eligible"] is False
    assert jb["counts_toward_direct_5bps_gate"] is False

    cfg_path = tmp_path / "server_quad_rust.toml"
    ops_db = tmp_path / "ops_quad_rust.db"
    cfg_path.write_text(
        f'ops_token_required = false\n[databases]\nops = "{ops_db}"\nradar_run = "{out_quad}"\n',
        encoding="utf-8",
    )
    cfg = load_server_config(cfg_path)
    app = create_app(replace(cfg, databases=replace(cfg.databases, radar_run=out_quad)))
    with TestClient(app) as client:
        for route in ("/api/v1/radar/summary", "/api/v1/radar/reth-burn"):
            resp = client.get(route)
            assert resp.status_code == 200
            assert resp.json()["reth_route_arbiter"]["rust_parity"] == ra_rp
        assert (
            client.get("/api/v1/radar/engines").json()["engines"]["reth_route_arbiter"][
                "rust_parity"
            ]
            == ra_rp
        )

    # 2. Single-FFI-only (no direct/two_hop/arbiter) with zero rust_us -> null speedup_ratio.
    solo_body = copy.deepcopy(_sample_joint_arbiter_replay_body())
    solo_body["rust_joint_block_shadow"] = _sample_rust_joint_block_shadow(
        blocks_compared=45, total_rust_us=0
    )
    solo_path = tmp_path / "joint_single_ffi_only.json"
    solo_path.write_bytes(_seal_report(solo_body))
    out_solo = tmp_path / "radar-single-ffi-only"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_solo),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-route-arbiter-json",
                str(solo_path),
            ]
        )
        == 0
    )
    solo_rp = json.loads((out_solo / "radar_report.json").read_bytes())["reth_route_arbiter"][
        "rust_parity"
    ]
    assert solo_rp["all_matched"] is True
    assert solo_rp["total_mismatches"] == 0
    assert "direct" not in solo_rp
    assert solo_rp["two_hop"] is None
    assert solo_rp["arbiter"] is None
    assert solo_rp["joint_block"]["speedup_ratio"] is None

    # 3. Honest Single-FFI divergence folds into rust_parity.all_matched & total_mismatches.
    div_body = copy.deepcopy(_sample_joint_arbiter_replay_body())
    div_body["rust_direct_shadow"] = _sample_rust_direct_shadow(blocks_compared=45)
    div_body["rust_two_hop_shadow"] = _sample_rust_two_hop_shadow(blocks_compared=45)
    div_body["rust_arbiter_shadow"] = _sample_rust_arbiter_shadow(blocks_compared=45)
    div_body["rust_joint_block_shadow"] = _sample_rust_joint_block_shadow(
        blocks_compared=45, blocks_mismatched=1, total_mismatches=3
    )
    div_path = tmp_path / "joint_single_ffi_div.json"
    div_path.write_bytes(_seal_report(div_body))
    out_div = tmp_path / "radar-single-ffi-div"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_div),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-route-arbiter-json",
                str(div_path),
            ]
        )
        == 0
    )
    div_rp = json.loads((out_div / "radar_report.json").read_bytes())["reth_route_arbiter"][
        "rust_parity"
    ]
    assert div_rp["all_matched"] is False
    assert div_rp["total_mismatches"] == 3
    assert div_rp["joint_block"]["all_exact_matched"] is False
    assert div_rp["direct"]["all_zero_wei_matched"] is True

    # 4. Wave 35 compatibility: joint_block key omitted when rust_joint_block_shadow absent.
    w35_body = copy.deepcopy(_sample_joint_arbiter_replay_body())
    w35_body["rust_direct_shadow"] = _sample_rust_direct_shadow(blocks_compared=45)
    w35_body["rust_two_hop_shadow"] = _sample_rust_two_hop_shadow(blocks_compared=45)
    w35_body["rust_arbiter_shadow"] = _sample_rust_arbiter_shadow(blocks_compared=45)
    w35_path = tmp_path / "joint_w35_compat.json"
    w35_path.write_bytes(_seal_report(w35_body))
    out_w35 = tmp_path / "radar-w35-compat"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_w35),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-route-arbiter-json",
                str(w35_path),
            ]
        )
        == 0
    )
    w35_rp = json.loads((out_w35 / "radar_report.json").read_bytes())["reth_route_arbiter"][
        "rust_parity"
    ]
    assert "joint_block" not in w35_rp


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_mode",
        "execution_eligible_true",
        "release_permitted_true",
        "promotion_evaluated_true",
        "direct_gate_true",
        "blocks_exceed_evaluated",
        "blocks_mismatched_conflict",
        "zero_blocks_nonzero_pools",
        "total_mismatches_below_blocks_mismatched",
        "zero_mismatches_with_blocks_mismatched",
        "all_exact_matched_lies",
        "median_exceeds_total_us",
        "speedup_null_with_pos_rust_us",
        "speedup_nonnull_with_zero_rust_us",
        "speedup_zero_num_with_pos_py_us",
        "speedup_zero_den",
        "bool_blocks_all_exact",
        "float_median_rust_us",
    ],
)
def test_opportunity_radar_refuses_tampered_rust_joint_block_shadow(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    body = copy.deepcopy(_sample_joint_arbiter_replay_body())
    body["rust_joint_block_shadow"] = _sample_rust_joint_block_shadow(blocks_compared=45)
    jb = body["rust_joint_block_shadow"]
    artifact_path = tmp_path / f"bad_jb_parity_{tamper_case}.json"

    if tamper_case == "float_median_rust_us":
        raw = _seal_report(body)
        artifact_path.write_bytes(raw.replace(b'"median_rust_us":420', b'"median_rust_us":420.5'))
    else:
        if tamper_case == "bad_mode":
            jb["mode"] = "live"
        elif tamper_case == "execution_eligible_true":
            jb["execution_eligible"] = True
        elif tamper_case == "release_permitted_true":
            jb["release_permitted"] = True
        elif tamper_case == "promotion_evaluated_true":
            jb["promotion_evaluated"] = True
        elif tamper_case == "direct_gate_true":
            jb["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "blocks_exceed_evaluated":
            jb["blocks_compared"] = 46
            jb["blocks_all_exact"] = 46
        elif tamper_case == "blocks_mismatched_conflict":
            jb["blocks_mismatched"] = 1
        elif tamper_case == "zero_blocks_nonzero_pools":
            jb["blocks_compared"] = 0
            jb["blocks_all_exact"] = 0
            jb["blocks_mismatched"] = 0
            jb["all_exact_matched"] = False
            jb["median_python_us"] = 0
            jb["median_rust_us"] = 0
            jb["total_python_us"] = 0
            jb["total_rust_us"] = 0
            jb["speedup_ratio"] = None
            jb["total_direct_pools_compared"] = 1
        elif tamper_case == "total_mismatches_below_blocks_mismatched":
            jb["blocks_all_exact"] = 43
            jb["blocks_mismatched"] = 2
            jb["total_mismatches"] = 1
            jb["all_exact_matched"] = False
        elif tamper_case == "zero_mismatches_with_blocks_mismatched":
            jb["blocks_all_exact"] = 44
            jb["blocks_mismatched"] = 1
            jb["total_mismatches"] = 0
            jb["all_exact_matched"] = False
        elif tamper_case == "all_exact_matched_lies":
            jb["blocks_all_exact"] = 44
            jb["blocks_mismatched"] = 1
            jb["total_mismatches"] = 1
            jb["all_exact_matched"] = True
        elif tamper_case == "median_exceeds_total_us":
            jb["median_rust_us"] = jb["total_rust_us"] + 1
        elif tamper_case == "speedup_null_with_pos_rust_us":
            jb["speedup_ratio"] = None
        elif tamper_case == "speedup_nonnull_with_zero_rust_us":
            jb["median_rust_us"] = 0
            jb["total_rust_us"] = 0
        elif tamper_case == "speedup_zero_num_with_pos_py_us":
            jb["speedup_ratio"] = {"numerator": 0, "denominator": 42}
        elif tamper_case == "speedup_zero_den":
            jb["speedup_ratio"] = {"numerator": 715, "denominator": 0}
        elif tamper_case == "bool_blocks_all_exact":
            jb["blocks_all_exact"] = True
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused-jb-{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795000000000",
            "--bench-iters",
            "5",
            "--reth-route-arbiter-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def test_opportunity_radar_ingests_wave38_three_path_closeout_and_compat(
    tmp_path: Path,
) -> None:
    now_ms = 1_795_000_000_000

    # 1. Full Wave 38 3-path closeout (all 3 modes executed on Osaka Anvil).
    closeout_bytes = _seal_report(
        _sample_campaign_closeout_body(include_wave38_inventory=True, inventory_gas=105_432)
    )
    closeout_doc = json.loads(closeout_bytes)
    assert verify_campaign_closeout_report(closeout_doc) is True
    closeout_path = tmp_path / "campaign_closeout_w38.json"
    closeout_path.write_bytes(closeout_bytes)

    out_dir = tmp_path / "radar-closeout-w38"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_dir),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-campaign-closeout-json",
                str(closeout_path),
            ]
        )
        == 0
    )
    report = json.loads((out_dir / "radar_report.json").read_bytes())
    manifest = json.loads((out_dir / "evidence_manifest.json").read_bytes())
    cc = report["reth_campaign_closeout"]
    _assert_no_floats(cc)
    assert manifest["reth_campaign_closeout_sha256"] == closeout_doc["report_sha256"]
    pbs_sum = cc["executor_gas_benchmarks"]["pbs_drill_summary"]
    assert pbs_sum["all_three_paths_executed_onchain"] is True
    assert pbs_sum["executed_inventory_gas_used"] == 105_432
    osaka = cc["executor_gas_benchmarks"]["osaka_anvil_vs_mainnet"]
    assert set(osaka) == {"atomic_ekubo", "atomic_wsteth_two_hop", "inventory"}
    assert osaka["inventory"]["mainnet_route_class"] == "inventory_only"
    assert osaka["inventory"]["executed_gas_used"] == 105_432
    assert osaka["inventory"]["savings_vs_median_bps"] == 5_696
    assert osaka["inventory"]["savings_vs_min_bps"] == 2_312
    assert osaka["inventory"]["beats_mainnet_min"] is True

    cfg_path = tmp_path / "server_closeout_w38.toml"
    ops_db = tmp_path / "ops_closeout_w38.db"
    cfg_path.write_text(
        f'ops_token_required = false\n[databases]\nops = "{ops_db}"\nradar_run = "{out_dir}"\n',
        encoding="utf-8",
    )
    cfg = load_server_config(cfg_path)
    app = create_app(replace(cfg, databases=replace(cfg.databases, radar_run=out_dir)))
    with TestClient(app) as client:
        for route in ("/api/v1/radar/summary", "/api/v1/radar/reth-burn"):
            resp = client.get(route)
            assert resp.status_code == 200
            assert resp.json()["reth_campaign_closeout"] == cc
        eng = client.get("/api/v1/radar/engines", params={"name": "reth_campaign_closeout"})
        assert eng.status_code == 200
        assert eng.json()["engines"]["reth_campaign_closeout"] == cc

    # 2. Wave 38 closeout with executed_inventory_gas_used=None (2 keys in osaka_anvil_vs_mainnet).
    no_inv_bytes = _seal_report(
        _sample_campaign_closeout_body(include_wave38_inventory=True, inventory_gas=None)
    )
    assert verify_campaign_closeout_report(json.loads(no_inv_bytes)) is True
    no_inv_path = tmp_path / "campaign_closeout_w38_nullinv.json"
    no_inv_path.write_bytes(no_inv_bytes)
    out_null = tmp_path / "radar-closeout-w38-null"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_null),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-campaign-closeout-json",
                str(no_inv_path),
            ]
        )
        == 0
    )
    cc_null = json.loads((out_null / "radar_report.json").read_bytes())["reth_campaign_closeout"]
    assert (
        cc_null["executor_gas_benchmarks"]["pbs_drill_summary"]["all_three_paths_executed_onchain"]
        is False
    )
    assert (
        cc_null["executor_gas_benchmarks"]["pbs_drill_summary"]["executed_inventory_gas_used"]
        is None
    )
    assert set(cc_null["executor_gas_benchmarks"]["osaka_anvil_vs_mainnet"]) == {
        "atomic_ekubo",
        "atomic_wsteth_two_hop",
    }

    # 3. Wave 38 closeout with inventory gas present but inventory_only.n == 0 omits inventory row.
    empty_mainnet_bytes = _seal_report(
        _sample_campaign_closeout_body(
            include_wave38_inventory=True,
            inventory_gas=105_432,
            inventory_mainnet_empty=True,
        )
    )
    assert verify_campaign_closeout_report(json.loads(empty_mainnet_bytes)) is True
    empty_path = tmp_path / "campaign_closeout_w38_empty_inv_mainnet.json"
    empty_path.write_bytes(empty_mainnet_bytes)
    out_empty = tmp_path / "radar-closeout-w38-empty-inv"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_empty),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-campaign-closeout-json",
                str(empty_path),
            ]
        )
        == 0
    )
    cc_empty = json.loads((out_empty / "radar_report.json").read_bytes())["reth_campaign_closeout"]
    assert (
        cc_empty["executor_gas_benchmarks"]["pbs_drill_summary"]["executed_inventory_gas_used"]
        == 105_432
    )
    assert set(cc_empty["executor_gas_benchmarks"]["osaka_anvil_vs_mainnet"]) == {
        "atomic_ekubo",
        "atomic_wsteth_two_hop",
    }


@pytest.mark.parametrize(
    "tamper_case",
    [
        "inv_beats_mainnet_min_lies",
        "inv_savings_bps_mismatch",
        "inv_missing_when_expected",
        "inv_present_when_null_gas",
        "inv_present_on_legacy_pbs",
        "all_three_lies_false",
        "all_three_lies_true",
        "half_migrated_pbs_keys",
        "inv_gas_zero",
        "inv_gas_bool",
    ],
)
def test_opportunity_radar_refuses_tampered_wave38_three_path_closeout(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    body = _sample_campaign_closeout_body(include_wave38_inventory=True, inventory_gas=105_432)
    gb = body["executor_gas_benchmarks"]
    if tamper_case == "inv_beats_mainnet_min_lies":
        gb["osaka_anvil_vs_mainnet"]["inventory"]["beats_mainnet_min"] = False
    elif tamper_case == "inv_savings_bps_mismatch":
        gb["osaka_anvil_vs_mainnet"]["inventory"]["savings_vs_min_bps"] = 2_313
    elif tamper_case == "inv_missing_when_expected":
        gb["osaka_anvil_vs_mainnet"].pop("inventory")
    elif tamper_case == "inv_present_when_null_gas":
        gb["pbs_drill_summary"]["executed_inventory_gas_used"] = None
        gb["pbs_drill_summary"]["all_three_paths_executed_onchain"] = False
    elif tamper_case == "inv_present_on_legacy_pbs":
        gb["pbs_drill_summary"].pop("all_three_paths_executed_onchain")
        gb["pbs_drill_summary"].pop("executed_inventory_gas_used")
    elif tamper_case == "all_three_lies_false":
        gb["pbs_drill_summary"]["all_three_paths_executed_onchain"] = False
    elif tamper_case == "all_three_lies_true":
        gb["pbs_drill_summary"]["executed_inventory_gas_used"] = None
        gb["pbs_drill_summary"]["all_three_paths_executed_onchain"] = True
        gb["osaka_anvil_vs_mainnet"].pop("inventory")
    elif tamper_case == "half_migrated_pbs_keys":
        gb["pbs_drill_summary"].pop("all_three_paths_executed_onchain")
    elif tamper_case == "inv_gas_zero":
        gb["pbs_drill_summary"]["executed_inventory_gas_used"] = 0
    elif tamper_case == "inv_gas_bool":
        gb["pbs_drill_summary"]["executed_inventory_gas_used"] = True

    artifact_path = tmp_path / f"bad_w38_closeout_{tamper_case}.json"
    artifact_path.write_bytes(_seal_report(body))
    out_dir = tmp_path / f"refused-w38-{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795000000000",
            "--bench-iters",
            "5",
            "--reth-campaign-closeout-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _sample_rust_joint_verdict_shadow(
    *,
    blocks_compared: int = 45,
    blocks_mismatched: int = 0,
    total_mismatches: int = 0,
    total_rust_us: int | None = None,
    median_rust_us: int = 92,
) -> dict[str, Any]:
    blocks_all_exact = blocks_compared - blocks_mismatched
    median_py = 7_150 if blocks_compared > 0 else 0
    total_py = median_py * blocks_compared
    if total_rust_us is None:
        med_rust = median_rust_us if blocks_compared > 0 else 0
        total_rust = med_rust * blocks_compared
    else:
        total_rust = total_rust_us
        med_rust = 0 if total_rust == 0 or blocks_compared == 0 else total_rust // blocks_compared
    speedup: dict[str, int] | None = None
    if total_rust > 0:
        frac = Fraction(total_py, total_rust)
        speedup = {"numerator": frac.numerator, "denominator": frac.denominator}
    return {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_all_exact": blocks_all_exact,
        "blocks_mismatched": blocks_mismatched,
        "total_stress_verdicts_compared": blocks_compared * 4,
        "total_crossovers_compared": blocks_compared * 3,
        "total_mismatches": total_mismatches,
        "all_exact_matched": blocks_compared > 0
        and blocks_mismatched == 0
        and total_mismatches == 0,
        "median_python_us": median_py,
        "median_rust_us": med_rust,
        "total_python_us": total_py,
        "total_rust_us": total_rust,
        "speedup_ratio": speedup,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def test_opportunity_radar_ingests_wave39_six_kernel_penta_rust_joint_verdict_and_compat(
    tmp_path: Path,
) -> None:
    now_ms = 1_795_000_000_000

    # 1. Full 5-kernel Route Arbiter Penta-Rust + 6th Lifecycle Rust kernel (6/6 Rust Parity).
    penta_body = copy.deepcopy(_sample_joint_arbiter_replay_body())
    penta_body["rust_direct_shadow"] = _sample_rust_direct_shadow(blocks_compared=45)
    penta_body["rust_two_hop_shadow"] = _sample_rust_two_hop_shadow(blocks_compared=45)
    penta_body["rust_arbiter_shadow"] = _sample_rust_arbiter_shadow(blocks_compared=45)
    penta_body["rust_joint_block_shadow"] = _sample_rust_joint_block_shadow(blocks_compared=45)
    penta_body["rust_joint_verdict_shadow"] = _sample_rust_joint_verdict_shadow(blocks_compared=45)
    penta_path = tmp_path / "joint_penta_rust.json"
    penta_path.write_bytes(_seal_report(penta_body))

    lc_body = copy.deepcopy(_sample_opportunity_lifecycle_body())
    lc_body["rust_lifecycle_shadow"] = _sample_rust_lifecycle_shadow(
        model_sha256=lc_body["lifecycle_model"]["model_sha256"],
        pool_count=3,
        observations_count=31,
        divergent=False,
    )
    lc_path = tmp_path / "lifecycle_rust.json"
    lc_path.write_bytes(_seal_report(lc_body))

    out_penta = tmp_path / "radar-penta-rust"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_penta),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-route-arbiter-json",
                str(penta_path),
                "--opportunity-lifecycle-json",
                str(lc_path),
            ]
        )
        == 0
    )
    rep_penta = json.loads((out_penta / "radar_report.json").read_bytes())
    ra_rp = rep_penta["reth_route_arbiter"]["rust_parity"]
    _assert_no_floats(ra_rp)
    assert ra_rp["all_matched"] is True
    assert ra_rp["total_mismatches"] == 0
    jv = ra_rp["joint_verdict"]
    assert jv["mode"] == "shadow"
    assert jv["blocks_compared"] == 45
    assert jv["blocks_all_exact"] == 45
    assert jv["blocks_mismatched"] == 0
    assert jv["total_stress_verdicts_compared"] == 180
    assert jv["total_crossovers_compared"] == 135
    assert jv["total_mismatches"] == 0
    assert jv["all_exact_matched"] is True
    assert jv["median_rust_us"] == 92
    assert jv["median_python_us"] == 7_150
    assert jv["speedup_ratio"] == {"numerator": 3_575, "denominator": 46}
    assert jv["execution_eligible"] is False
    assert jv["release_permitted"] is False
    assert jv["promotion_evaluated"] is False
    assert jv["counts_toward_direct_5bps_gate"] is False
    assert rep_penta["opportunity_lifecycle"]["rust_parity"]["exact_model_sha256_matched"] is True

    cfg_path = tmp_path / "server_penta_rust.toml"
    ops_db = tmp_path / "ops_penta_rust.db"
    cfg_path.write_text(
        f'ops_token_required = false\n[databases]\nops = "{ops_db}"\nradar_run = "{out_penta}"\n',
        encoding="utf-8",
    )
    cfg = load_server_config(cfg_path)
    app = create_app(replace(cfg, databases=replace(cfg.databases, radar_run=out_penta)))
    with TestClient(app) as client:
        for route in ("/api/v1/radar/summary", "/api/v1/radar/reth-burn"):
            resp = client.get(route)
            assert resp.status_code == 200
            assert resp.json()["reth_route_arbiter"]["rust_parity"] == ra_rp
        assert (
            client.get("/api/v1/radar/engines").json()["engines"]["reth_route_arbiter"][
                "rust_parity"
            ]
            == ra_rp
        )

    # 2. Nested summary["rust_joint_verdict_shadow"] placement is also ingested & validated cleanly.
    sum_body = copy.deepcopy(_sample_joint_arbiter_replay_body())
    sum_body["summary"] = {
        "rust_joint_verdict_shadow": _sample_rust_joint_verdict_shadow(blocks_compared=45)
    }
    sum_path = tmp_path / "joint_verdict_in_summary.json"
    sum_path.write_bytes(_seal_report(sum_body))
    out_sum = tmp_path / "radar-jv-summary"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_sum),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-route-arbiter-json",
                str(sum_path),
            ]
        )
        == 0
    )
    sum_rp = json.loads((out_sum / "radar_report.json").read_bytes())["reth_route_arbiter"][
        "rust_parity"
    ]
    assert sum_rp["all_matched"] is True
    assert sum_rp["total_mismatches"] == 0
    assert sum_rp["joint_verdict"] == jv
    assert "direct" not in sum_rp
    assert "joint_block" not in sum_rp
    assert sum_rp["two_hop"] is None
    assert sum_rp["arbiter"] is None

    # 3. Solo joint_verdict with zero rust_us -> null speedup_ratio.
    solo_body = copy.deepcopy(_sample_joint_arbiter_replay_body())
    solo_body["rust_joint_verdict_shadow"] = _sample_rust_joint_verdict_shadow(
        blocks_compared=45, total_rust_us=0
    )
    solo_path = tmp_path / "joint_verdict_solo.json"
    solo_path.write_bytes(_seal_report(solo_body))
    out_solo = tmp_path / "radar-jv-solo"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_solo),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-route-arbiter-json",
                str(solo_path),
            ]
        )
        == 0
    )
    solo_rp = json.loads((out_solo / "radar_report.json").read_bytes())["reth_route_arbiter"][
        "rust_parity"
    ]
    assert solo_rp["all_matched"] is True
    assert solo_rp["joint_verdict"]["speedup_ratio"] is None

    # 4. Honest joint_verdict divergence folds into rust_parity.all_matched & total_mismatches.
    div_body = copy.deepcopy(_sample_joint_arbiter_replay_body())
    div_body["rust_direct_shadow"] = _sample_rust_direct_shadow(blocks_compared=45)
    div_body["rust_two_hop_shadow"] = _sample_rust_two_hop_shadow(blocks_compared=45)
    div_body["rust_arbiter_shadow"] = _sample_rust_arbiter_shadow(blocks_compared=45)
    div_body["rust_joint_block_shadow"] = _sample_rust_joint_block_shadow(blocks_compared=45)
    div_body["rust_joint_verdict_shadow"] = _sample_rust_joint_verdict_shadow(
        blocks_compared=45, blocks_mismatched=1, total_mismatches=4
    )
    div_path = tmp_path / "joint_verdict_div.json"
    div_path.write_bytes(_seal_report(div_body))
    out_div = tmp_path / "radar-jv-div"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_div),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-route-arbiter-json",
                str(div_path),
            ]
        )
        == 0
    )
    div_rp = json.loads((out_div / "radar_report.json").read_bytes())["reth_route_arbiter"][
        "rust_parity"
    ]
    assert div_rp["all_matched"] is False
    assert div_rp["total_mismatches"] == 4
    assert div_rp["joint_verdict"]["all_exact_matched"] is False
    assert div_rp["joint_block"]["all_exact_matched"] is True

    # 5. Wave 37/38 backward compatibility: joint_verdict omitted when absent.
    w37_body = copy.deepcopy(_sample_joint_arbiter_replay_body())
    w37_body["rust_direct_shadow"] = _sample_rust_direct_shadow(blocks_compared=45)
    w37_body["rust_two_hop_shadow"] = _sample_rust_two_hop_shadow(blocks_compared=45)
    w37_body["rust_arbiter_shadow"] = _sample_rust_arbiter_shadow(blocks_compared=45)
    w37_body["rust_joint_block_shadow"] = _sample_rust_joint_block_shadow(blocks_compared=45)
    w37_path = tmp_path / "joint_w37_compat.json"
    w37_path.write_bytes(_seal_report(w37_body))
    out_w37 = tmp_path / "radar-w37-compat"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_w37),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-route-arbiter-json",
                str(w37_path),
            ]
        )
        == 0
    )
    w37_rp = json.loads((out_w37 / "radar_report.json").read_bytes())["reth_route_arbiter"][
        "rust_parity"
    ]
    assert "joint_verdict" not in w37_rp


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_mode",
        "execution_eligible_true",
        "release_permitted_true",
        "promotion_evaluated_true",
        "direct_gate_true",
        "blocks_exceed_evaluated",
        "blocks_mismatched_conflict",
        "zero_blocks_nonzero_stress_verdicts",
        "zero_blocks_nonzero_crossovers",
        "total_mismatches_below_blocks_mismatched",
        "zero_mismatches_with_blocks_mismatched",
        "all_exact_matched_lies",
        "median_exceeds_total_us",
        "speedup_null_with_pos_rust_us",
        "speedup_nonnull_with_zero_rust_us",
        "speedup_zero_num_with_pos_py_us",
        "speedup_zero_den",
        "bool_blocks_all_exact",
        "float_median_rust_us",
        "top_vs_summary_disagreement",
    ],
)
def test_opportunity_radar_refuses_tampered_rust_joint_verdict_shadow(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    body = copy.deepcopy(_sample_joint_arbiter_replay_body())
    body["rust_joint_verdict_shadow"] = _sample_rust_joint_verdict_shadow(blocks_compared=45)
    jv = body["rust_joint_verdict_shadow"]
    artifact_path = tmp_path / f"bad_jv_parity_{tamper_case}.json"

    if tamper_case == "float_median_rust_us":
        raw = _seal_report(body)
        artifact_path.write_bytes(raw.replace(b'"median_rust_us":92', b'"median_rust_us":92.5'))
    else:
        if tamper_case == "bad_mode":
            jv["mode"] = "live"
        elif tamper_case == "execution_eligible_true":
            jv["execution_eligible"] = True
        elif tamper_case == "release_permitted_true":
            jv["release_permitted"] = True
        elif tamper_case == "promotion_evaluated_true":
            jv["promotion_evaluated"] = True
        elif tamper_case == "direct_gate_true":
            jv["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "blocks_exceed_evaluated":
            jv["blocks_compared"] = 46
            jv["blocks_all_exact"] = 46
        elif tamper_case == "blocks_mismatched_conflict":
            jv["blocks_mismatched"] = 1
        elif tamper_case == "zero_blocks_nonzero_stress_verdicts":
            jv["blocks_compared"] = 0
            jv["blocks_all_exact"] = 0
            jv["blocks_mismatched"] = 0
            jv["all_exact_matched"] = False
            jv["median_python_us"] = 0
            jv["median_rust_us"] = 0
            jv["total_python_us"] = 0
            jv["total_rust_us"] = 0
            jv["speedup_ratio"] = None
            jv["total_stress_verdicts_compared"] = 1
            jv["total_crossovers_compared"] = 0
        elif tamper_case == "zero_blocks_nonzero_crossovers":
            jv["blocks_compared"] = 0
            jv["blocks_all_exact"] = 0
            jv["blocks_mismatched"] = 0
            jv["all_exact_matched"] = False
            jv["median_python_us"] = 0
            jv["median_rust_us"] = 0
            jv["total_python_us"] = 0
            jv["total_rust_us"] = 0
            jv["speedup_ratio"] = None
            jv["total_stress_verdicts_compared"] = 0
            jv["total_crossovers_compared"] = 1
        elif tamper_case == "total_mismatches_below_blocks_mismatched":
            jv["blocks_all_exact"] = 43
            jv["blocks_mismatched"] = 2
            jv["total_mismatches"] = 1
            jv["all_exact_matched"] = False
        elif tamper_case == "zero_mismatches_with_blocks_mismatched":
            jv["blocks_all_exact"] = 44
            jv["blocks_mismatched"] = 1
            jv["total_mismatches"] = 0
            jv["all_exact_matched"] = False
        elif tamper_case == "all_exact_matched_lies":
            jv["blocks_all_exact"] = 44
            jv["blocks_mismatched"] = 1
            jv["total_mismatches"] = 1
            jv["all_exact_matched"] = True
        elif tamper_case == "median_exceeds_total_us":
            jv["median_rust_us"] = jv["total_rust_us"] + 1
        elif tamper_case == "speedup_null_with_pos_rust_us":
            jv["speedup_ratio"] = None
        elif tamper_case == "speedup_nonnull_with_zero_rust_us":
            jv["median_rust_us"] = 0
            jv["total_rust_us"] = 0
        elif tamper_case == "speedup_zero_num_with_pos_py_us":
            jv["speedup_ratio"] = {"numerator": 0, "denominator": 46}
        elif tamper_case == "speedup_zero_den":
            jv["speedup_ratio"] = {"numerator": 3_575, "denominator": 0}
        elif tamper_case == "bool_blocks_all_exact":
            jv["blocks_all_exact"] = True
        elif tamper_case == "top_vs_summary_disagreement":
            alt = copy.deepcopy(jv)
            alt["median_rust_us"] = 91
            body["summary"] = {"rust_joint_verdict_shadow": alt}
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused-jv-{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795000000000",
            "--bench-iters",
            "5",
            "--reth-route-arbiter-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _sample_rust_size_sweep_shadow(
    *,
    blocks_compared: int = 45,
    blocks_mismatched: int = 0,
    total_mismatches: int = 0,
    total_rust_us: int | None = None,
    median_rust_us: int = 138,
    sizes_per_block: int = 7,
    beats_fixed: int | None = None,
    eip4895_injected: int | None = None,
) -> dict[str, Any]:
    blocks_all_exact = blocks_compared - blocks_mismatched
    median_py = 9_660 if blocks_compared > 0 else 0
    total_py = median_py * blocks_compared
    if total_rust_us is None:
        med_rust = median_rust_us if blocks_compared > 0 else 0
        total_rust = med_rust * blocks_compared
    else:
        total_rust = total_rust_us
        med_rust = 0 if total_rust == 0 or blocks_compared == 0 else total_rust // blocks_compared
    speedup: dict[str, int] | None = None
    if total_rust > 0:
        frac = Fraction(total_py, total_rust)
        speedup = {"numerator": frac.numerator, "denominator": frac.denominator}
    if blocks_compared == 0:
        win_counts = {
            "direct_single": 0,
            "direct_split": 0,
            "light_inventory": 0,
            "none": 0,
            "wsteth_two_hop": 0,
        }
        beats = 0
        injected = 0
    else:
        inv_wins = blocks_compared // 3
        dir_wins = blocks_compared // 3
        wst_wins = blocks_compared - inv_wins - dir_wins
        win_counts = {
            "direct_single": dir_wins,
            "direct_split": 0,
            "light_inventory": inv_wins,
            "none": 0,
            "wsteth_two_hop": wst_wins,
        }
        beats = min(blocks_compared, 19) if beats_fixed is None else beats_fixed
        injected = 5 if eip4895_injected is None else eip4895_injected
    return {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_all_exact": blocks_all_exact,
        "blocks_mismatched": blocks_mismatched,
        "total_sizes_compared": blocks_compared * sizes_per_block,
        "total_mismatches": total_mismatches,
        "all_exact_matched": (
            blocks_compared > 0 and blocks_mismatched == 0 and total_mismatches == 0
        ),
        "optimal_route_win_counts": win_counts,
        "optimal_size_beats_fixed_probe_blocks": beats,
        "eip4895_predicted_sizes_injected": injected,
        "median_rust_us": med_rust,
        "median_python_us": median_py,
        "total_rust_us": total_rust,
        "total_python_us": total_py,
        "speedup_ratio": speedup,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def test_opportunity_radar_ingests_wave41_seven_kernel_hexa_rust_size_sweep_and_7d_closeout(
    tmp_path: Path,
) -> None:
    now_ms = 1_795_000_000_000

    # 1. Full 6-kernel Route Arbiter Hexa-Rust + 7th Lifecycle Rust kernel (7/7 Rust Parity)
    #    + Wave 41 7.00-Day Window Certified closeout (84/84, 604,800s, 0 gaps).
    hexa_body = copy.deepcopy(_sample_joint_arbiter_replay_body())
    hexa_body["rust_direct_shadow"] = _sample_rust_direct_shadow(blocks_compared=45)
    hexa_body["rust_two_hop_shadow"] = _sample_rust_two_hop_shadow(blocks_compared=45)
    hexa_body["rust_arbiter_shadow"] = _sample_rust_arbiter_shadow(blocks_compared=45)
    hexa_body["rust_joint_block_shadow"] = _sample_rust_joint_block_shadow(blocks_compared=45)
    hexa_body["rust_joint_verdict_shadow"] = _sample_rust_joint_verdict_shadow(blocks_compared=45)
    hexa_body["rust_size_sweep_shadow"] = _sample_rust_size_sweep_shadow(blocks_compared=45)
    hexa_path = tmp_path / "joint_hexa_rust.json"
    hexa_path.write_bytes(_seal_report(hexa_body))

    lc_body = copy.deepcopy(_sample_opportunity_lifecycle_body())
    lc_body["rust_lifecycle_shadow"] = _sample_rust_lifecycle_shadow(
        model_sha256=lc_body["lifecycle_model"]["model_sha256"],
        pool_count=3,
        observations_count=31,
        divergent=False,
    )
    lc_path = tmp_path / "lifecycle_rust_w41.json"
    lc_path.write_bytes(_seal_report(lc_body))

    cc_cert_body = _sample_campaign_closeout_body(
        runs_completed=84,
        target_runs=84,
        include_wave38_inventory=True,
        include_wave41_window=True,
        forward_event_span_seconds=604_800,
    )
    cc_cert_path = tmp_path / "closeout_w41_cert.json"
    cc_cert_path.write_bytes(_seal_report(cc_cert_body))

    out_hexa = tmp_path / "radar-hexa-rust-w41"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_hexa),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-route-arbiter-json",
                str(hexa_path),
                "--opportunity-lifecycle-json",
                str(lc_path),
                "--reth-campaign-closeout-json",
                str(cc_cert_path),
            ]
        )
        == 0
    )
    rep_hexa = json.loads((out_hexa / "radar_report.json").read_bytes())
    ra_rp = rep_hexa["reth_route_arbiter"]["rust_parity"]
    _assert_no_floats(ra_rp)
    assert ra_rp["all_matched"] is True
    assert ra_rp["total_mismatches"] == 0
    ss = ra_rp["size_sweep"]
    assert ss["mode"] == "shadow"
    assert ss["blocks_compared"] == 45
    assert ss["blocks_all_exact"] == 45
    assert ss["blocks_mismatched"] == 0
    assert ss["total_sizes_compared"] == 315
    assert ss["total_mismatches"] == 0
    assert ss["all_exact_matched"] is True
    assert sum(ss["optimal_route_win_counts"].values()) == 45
    assert ss["optimal_size_beats_fixed_probe_blocks"] == 19
    assert ss["eip4895_predicted_sizes_injected"] == 5
    assert ss["median_rust_us"] == 138
    assert ss["median_python_us"] == 9_660
    assert ss["speedup_ratio"] == {"numerator": 70, "denominator": 1}
    assert ss["execution_eligible"] is False
    assert ss["release_permitted"] is False
    assert ss["promotion_evaluated"] is False
    assert ss["counts_toward_direct_5bps_gate"] is False

    cc_prog = rep_hexa["reth_campaign_closeout"]["campaign_progress"]
    assert cc_prog["forward_event_span_seconds"] == 604_800
    assert cc_prog["seven_day_window_satisfied"] is True

    cfg_path = tmp_path / "server_hexa_rust.toml"
    ops_db = tmp_path / "ops_hexa_rust.db"
    cfg_path.write_text(
        f'ops_token_required = false\n[databases]\nops = "{ops_db}"\nradar_run = "{out_hexa}"\n',
        encoding="utf-8",
    )
    cfg = load_server_config(cfg_path)
    app = create_app(replace(cfg, databases=replace(cfg.databases, radar_run=out_hexa)))
    with TestClient(app) as client:
        for route in ("/api/v1/radar/summary", "/api/v1/radar/reth-burn"):
            resp = client.get(route)
            assert resp.status_code == 200
            body = resp.json()
            assert body["reth_route_arbiter"]["rust_parity"] == ra_rp
            assert body["reth_campaign_closeout"]["campaign_progress"] == cc_prog
        eng = client.get("/api/v1/radar/engines").json()["engines"]
        assert eng["reth_route_arbiter"]["rust_parity"] == ra_rp
        assert eng["reth_campaign_closeout"]["campaign_progress"] == cc_prog

    # 2. Nested summary["rust_size_sweep_shadow"] placement + IN_PROGRESS 7d closeout accepted.
    sum_body = copy.deepcopy(_sample_joint_arbiter_replay_body())
    sum_body["summary"] = {
        "rust_size_sweep_shadow": _sample_rust_size_sweep_shadow(blocks_compared=45)
    }
    sum_path = tmp_path / "size_sweep_in_summary.json"
    sum_path.write_bytes(_seal_report(sum_body))
    cc_prog_body = _sample_campaign_closeout_body(
        runs_completed=83,
        target_runs=84,
        include_wave38_inventory=True,
        include_wave41_window=True,
        forward_event_span_seconds=603_900,
    )
    cc_prog_path = tmp_path / "closeout_w41_in_progress.json"
    cc_prog_path.write_bytes(_seal_report(cc_prog_body))
    out_sum = tmp_path / "radar-ss-summary"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_sum),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-route-arbiter-json",
                str(sum_path),
                "--reth-campaign-closeout-json",
                str(cc_prog_path),
            ]
        )
        == 0
    )
    rep_sum = json.loads((out_sum / "radar_report.json").read_bytes())
    sum_rp = rep_sum["reth_route_arbiter"]["rust_parity"]
    assert sum_rp["all_matched"] is True
    assert sum_rp["total_mismatches"] == 0
    assert sum_rp["size_sweep"] == ss
    assert "joint_verdict" not in sum_rp
    assert rep_sum["reth_campaign_closeout"]["campaign_progress"]["forward_event_span_seconds"] == (
        603_900
    )
    assert rep_sum["reth_campaign_closeout"]["campaign_progress"]["seven_day_window_satisfied"] is (
        False
    )

    # 3. Solo size_sweep with zero rust_us -> null speedup_ratio.
    solo_body = copy.deepcopy(_sample_joint_arbiter_replay_body())
    solo_body["rust_size_sweep_shadow"] = _sample_rust_size_sweep_shadow(
        blocks_compared=45, total_rust_us=0
    )
    solo_path = tmp_path / "size_sweep_solo.json"
    solo_path.write_bytes(_seal_report(solo_body))
    out_solo = tmp_path / "radar-ss-solo"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_solo),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-route-arbiter-json",
                str(solo_path),
            ]
        )
        == 0
    )
    solo_rp = json.loads((out_solo / "radar_report.json").read_bytes())["reth_route_arbiter"][
        "rust_parity"
    ]
    assert solo_rp["all_matched"] is True
    assert solo_rp["size_sweep"]["speedup_ratio"] is None

    # 4. Honest size_sweep divergence folds into rust_parity.all_matched & total_mismatches.
    div_body = copy.deepcopy(hexa_body)
    div_body["rust_size_sweep_shadow"] = _sample_rust_size_sweep_shadow(
        blocks_compared=45, blocks_mismatched=1, total_mismatches=3
    )
    div_path = tmp_path / "size_sweep_div.json"
    div_path.write_bytes(_seal_report(div_body))
    out_div = tmp_path / "radar-ss-div"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_div),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-route-arbiter-json",
                str(div_path),
            ]
        )
        == 0
    )
    div_rp = json.loads((out_div / "radar_report.json").read_bytes())["reth_route_arbiter"][
        "rust_parity"
    ]
    assert div_rp["all_matched"] is False
    assert div_rp["total_mismatches"] == 3
    assert div_rp["size_sweep"]["all_exact_matched"] is False
    assert div_rp["joint_verdict"]["all_exact_matched"] is True

    # 5. Wave 39/40 backward compatibility: size_sweep & Wave 41 window keys omitted when absent.
    w39_body = copy.deepcopy(hexa_body)
    del w39_body["rust_size_sweep_shadow"]
    w39_path = tmp_path / "joint_w39_compat.json"
    w39_path.write_bytes(_seal_report(w39_body))
    cc_legacy = _sample_campaign_closeout_body(
        runs_completed=83,
        target_runs=84,
        include_wave38_inventory=True,
        include_wave41_window=False,
    )
    cc_legacy_path = tmp_path / "closeout_w39_compat.json"
    cc_legacy_path.write_bytes(_seal_report(cc_legacy))
    out_w39 = tmp_path / "radar-w39-compat"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_w39),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
                "--reth-route-arbiter-json",
                str(w39_path),
                "--reth-campaign-closeout-json",
                str(cc_legacy_path),
            ]
        )
        == 0
    )
    rep_w39 = json.loads((out_w39 / "radar_report.json").read_bytes())
    assert "size_sweep" not in rep_w39["reth_route_arbiter"]["rust_parity"]
    w39_cp = rep_w39["reth_campaign_closeout"]["campaign_progress"]
    assert "forward_event_span_seconds" not in w39_cp
    assert "seven_day_window_satisfied" not in w39_cp


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_mode",
        "execution_eligible_true",
        "release_permitted_true",
        "promotion_evaluated_true",
        "direct_gate_true",
        "blocks_exceed_evaluated",
        "blocks_mismatched_conflict",
        "zero_blocks_nonzero_sizes",
        "zero_blocks_nonzero_eip4895",
        "win_counts_sum_mismatch",
        "win_counts_missing_key",
        "win_counts_extra_key",
        "win_counts_bool_value",
        "beats_fixed_exceeds_blocks",
        "total_mismatches_below_blocks_mismatched",
        "zero_mismatches_with_blocks_mismatched",
        "all_exact_matched_lies",
        "median_exceeds_total_us",
        "speedup_null_with_pos_rust_us",
        "speedup_nonnull_with_zero_rust_us",
        "speedup_unreduced_fraction",
        "speedup_wrong_fraction",
        "speedup_zero_den",
        "bool_total_sizes_compared",
        "float_median_rust_us",
        "top_vs_summary_disagreement",
    ],
)
def test_opportunity_radar_refuses_tampered_rust_size_sweep_shadow(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    body = copy.deepcopy(_sample_joint_arbiter_replay_body())
    body["rust_size_sweep_shadow"] = _sample_rust_size_sweep_shadow(blocks_compared=45)
    ss = body["rust_size_sweep_shadow"]
    artifact_path = tmp_path / f"bad_ss_parity_{tamper_case}.json"

    if tamper_case == "float_median_rust_us":
        raw = _seal_report(body)
        artifact_path.write_bytes(raw.replace(b'"median_rust_us":138', b'"median_rust_us":138.5'))
    else:
        if tamper_case == "bad_mode":
            ss["mode"] = "live"
        elif tamper_case == "execution_eligible_true":
            ss["execution_eligible"] = True
        elif tamper_case == "release_permitted_true":
            ss["release_permitted"] = True
        elif tamper_case == "promotion_evaluated_true":
            ss["promotion_evaluated"] = True
        elif tamper_case == "direct_gate_true":
            ss["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "blocks_exceed_evaluated":
            ss["blocks_compared"] = 46
            ss["blocks_all_exact"] = 46
            ss["optimal_route_win_counts"]["direct_single"] += 1
        elif tamper_case == "blocks_mismatched_conflict":
            ss["blocks_mismatched"] = 1
        elif tamper_case == "zero_blocks_nonzero_sizes":
            body["rust_size_sweep_shadow"] = _sample_rust_size_sweep_shadow(blocks_compared=0)
            body["rust_size_sweep_shadow"]["total_sizes_compared"] = 7
        elif tamper_case == "zero_blocks_nonzero_eip4895":
            body["rust_size_sweep_shadow"] = _sample_rust_size_sweep_shadow(blocks_compared=0)
            body["rust_size_sweep_shadow"]["eip4895_predicted_sizes_injected"] = 1
        elif tamper_case == "win_counts_sum_mismatch":
            ss["optimal_route_win_counts"]["none"] += 1
        elif tamper_case == "win_counts_missing_key":
            del ss["optimal_route_win_counts"]["direct_split"]
        elif tamper_case == "win_counts_extra_key":
            ss["optimal_route_win_counts"]["unknown_route"] = 0
        elif tamper_case == "win_counts_bool_value":
            ss["optimal_route_win_counts"]["direct_split"] = False
        elif tamper_case == "beats_fixed_exceeds_blocks":
            ss["optimal_size_beats_fixed_probe_blocks"] = 46
        elif tamper_case == "total_mismatches_below_blocks_mismatched":
            ss["blocks_all_exact"] = 43
            ss["blocks_mismatched"] = 2
            ss["total_mismatches"] = 1
            ss["all_exact_matched"] = False
        elif tamper_case == "zero_mismatches_with_blocks_mismatched":
            ss["blocks_all_exact"] = 44
            ss["blocks_mismatched"] = 1
            ss["total_mismatches"] = 0
            ss["all_exact_matched"] = False
        elif tamper_case == "all_exact_matched_lies":
            ss["blocks_all_exact"] = 44
            ss["blocks_mismatched"] = 1
            ss["total_mismatches"] = 1
            ss["all_exact_matched"] = True
        elif tamper_case == "median_exceeds_total_us":
            ss["median_rust_us"] = ss["total_rust_us"] + 1
        elif tamper_case == "speedup_null_with_pos_rust_us":
            ss["speedup_ratio"] = None
        elif tamper_case == "speedup_nonnull_with_zero_rust_us":
            ss["median_rust_us"] = 0
            ss["total_rust_us"] = 0
        elif tamper_case == "speedup_unreduced_fraction":
            ss["speedup_ratio"] = {"numerator": 140, "denominator": 2}
        elif tamper_case == "speedup_wrong_fraction":
            ss["speedup_ratio"] = {"numerator": 71, "denominator": 1}
        elif tamper_case == "speedup_zero_den":
            ss["speedup_ratio"] = {"numerator": 70, "denominator": 0}
        elif tamper_case == "bool_total_sizes_compared":
            ss["total_sizes_compared"] = True
        elif tamper_case == "top_vs_summary_disagreement":
            alt = copy.deepcopy(ss)
            alt["eip4895_predicted_sizes_injected"] = 6
            body["summary"] = {"rust_size_sweep_shadow": alt}
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused-ss-{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795000000000",
            "--bench-iters",
            "5",
            "--reth-route-arbiter-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


@pytest.mark.parametrize(
    "tamper_case",
    [
        "half_migrated_missing_satisfied",
        "half_migrated_missing_span",
        "satisfied_lies_false",
        "satisfied_lies_true_under_7d",
        "satisfied_lies_true_null_span",
        "satisfied_lies_true_with_gap",
        "bool_span",
        "negative_span",
        "float_span",
    ],
)
def test_opportunity_radar_refuses_tampered_wave41_closeout_window(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    body = _sample_campaign_closeout_body(
        runs_completed=84,
        target_runs=84,
        include_wave38_inventory=True,
        include_wave41_window=True,
        forward_event_span_seconds=604_800,
    )
    cp = body["campaign_progress"]
    artifact_path = tmp_path / f"bad_w41_cc_{tamper_case}.json"
    if tamper_case == "float_span":
        raw = _seal_report(body)
        artifact_path.write_bytes(
            raw.replace(
                b'"forward_event_span_seconds":604800', b'"forward_event_span_seconds":604800.5'
            )
        )
    else:
        if tamper_case == "half_migrated_missing_satisfied":
            del cp["seven_day_window_satisfied"]
        elif tamper_case == "half_migrated_missing_span":
            del cp["forward_event_span_seconds"]
        elif tamper_case == "satisfied_lies_false":
            cp["seven_day_window_satisfied"] = False
        elif tamper_case == "satisfied_lies_true_under_7d":
            cp["forward_event_span_seconds"] = 604_799
        elif tamper_case == "satisfied_lies_true_null_span":
            cp["forward_event_span_seconds"] = None
        elif tamper_case == "satisfied_lies_true_with_gap":
            cp["zero_gap_verified"] = False
        elif tamper_case == "bool_span":
            cp["forward_event_span_seconds"] = True
        elif tamper_case == "negative_span":
            cp["forward_event_span_seconds"] = -1
            cp["seven_day_window_satisfied"] = False
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused-w41-cc-{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795000000000",
            "--bench-iters",
            "5",
            "--reth-campaign-closeout-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _sample_wave42_capacity_size_sweep_shadow(
    *,
    capacity_mode: str = "collateral",
    blocks_compared: int = 45,
    blocks_capacity_exhausted: int = 30,
    blocks_unbounded_would_revert: int = 42,
    capacity_cap_sizes_injected: int = 12,
    total_sizes_filtered_by_capacity: int = 234,
) -> dict[str, Any]:
    ss = _sample_rust_size_sweep_shadow(blocks_compared=blocks_compared)
    active = blocks_compared - blocks_capacity_exhausted
    dir_wins = active // 2
    wst_wins = active - dir_wins
    ss["optimal_route_win_counts"] = {
        "direct_single": dir_wins,
        "direct_split": 0,
        "light_inventory": 0,
        "none": blocks_capacity_exhausted,
        "wsteth_two_hop": wst_wins,
    }
    ss["capacity_mode"] = capacity_mode
    ss["blocks_capacity_exhausted"] = blocks_capacity_exhausted
    ss["blocks_unbounded_would_revert"] = blocks_unbounded_would_revert
    ss["capacity_cap_sizes_injected"] = capacity_cap_sizes_injected
    ss["total_sizes_filtered_by_capacity"] = total_sizes_filtered_by_capacity
    return ss


@pytest.mark.parametrize("capacity_mode", ["collateral", "collateral_plus_eip4895"])
def test_opportunity_radar_ingests_wave42_capacity_bounded_size_sweep(
    tmp_path: Path,
    capacity_mode: str,
) -> None:
    now_ms = 1_795_000_000_000
    body = copy.deepcopy(_sample_joint_arbiter_replay_body())
    body["rust_size_sweep_shadow"] = _sample_wave42_capacity_size_sweep_shadow(
        capacity_mode=capacity_mode
    )
    artifact_path = tmp_path / f"ra_w42_{capacity_mode}.json"
    artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"radar_w42_{capacity_mode}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            str(now_ms),
            "--bench-iters",
            "5",
            "--reth-route-arbiter-json",
            str(artifact_path),
        ]
    )
    assert code == 0
    report = json.loads((out_dir / "radar_report.json").read_bytes())
    _assert_no_floats(report["reth_route_arbiter"])
    ss = report["reth_route_arbiter"]["rust_parity"]["size_sweep"]
    assert ss["capacity_mode"] == capacity_mode
    assert ss["blocks_capacity_exhausted"] == 30
    assert ss["blocks_unbounded_would_revert"] == 42
    assert ss["capacity_cap_sizes_injected"] == 12
    assert ss["total_sizes_filtered_by_capacity"] == 234
    assert ss["execution_eligible"] is False
    assert ss["release_permitted"] is False
    assert ss["promotion_evaluated"] is False
    assert ss["counts_toward_direct_5bps_gate"] is False


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_capacity_mode_unbounded",
        "bad_capacity_mode_live",
        "partial_missing_capacity_mode",
        "partial_missing_filtered",
        "exhausted_exceeds_blocks",
        "exhausted_exceeds_reverts",
        "exhausted_exceeds_none_wins",
        "reverts_exceeds_blocks",
        "qcap_injected_exceeds_blocks",
        "filtered_exceeds_total_sizes",
        "filtered_below_reverts",
        "float_filtered",
        "bool_exhausted",
        "neg_reverts",
    ],
)
def test_opportunity_radar_refuses_tampered_wave42_size_sweep_capacity(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    body = copy.deepcopy(_sample_joint_arbiter_replay_body())
    body["rust_size_sweep_shadow"] = _sample_wave42_capacity_size_sweep_shadow()
    ss = body["rust_size_sweep_shadow"]
    artifact_path = tmp_path / f"bad_w42_cap_{tamper_case}.json"

    if tamper_case == "float_filtered":
        raw = _seal_report(body)
        artifact_path.write_bytes(
            raw.replace(
                b'"total_sizes_filtered_by_capacity":234',
                b'"total_sizes_filtered_by_capacity":234.5',
            )
        )
    else:
        if tamper_case == "bad_capacity_mode_unbounded":
            ss["capacity_mode"] = "unbounded"
        elif tamper_case == "bad_capacity_mode_live":
            ss["capacity_mode"] = "live"
        elif tamper_case == "partial_missing_capacity_mode":
            del ss["capacity_mode"]
        elif tamper_case == "partial_missing_filtered":
            del ss["total_sizes_filtered_by_capacity"]
        elif tamper_case == "exhausted_exceeds_blocks":
            ss["blocks_capacity_exhausted"] = 46
        elif tamper_case == "exhausted_exceeds_reverts":
            ss["blocks_unbounded_would_revert"] = 29
        elif tamper_case == "exhausted_exceeds_none_wins":
            ss["optimal_route_win_counts"]["none"] = 29
            ss["optimal_route_win_counts"]["direct_single"] += 1
        elif tamper_case == "reverts_exceeds_blocks":
            ss["blocks_unbounded_would_revert"] = 46
        elif tamper_case == "qcap_injected_exceeds_blocks":
            ss["capacity_cap_sizes_injected"] = 46
        elif tamper_case == "filtered_exceeds_total_sizes":
            ss["total_sizes_filtered_by_capacity"] = ss["total_sizes_compared"] + 1
        elif tamper_case == "filtered_below_reverts":
            ss["total_sizes_filtered_by_capacity"] = 41
        elif tamper_case == "bool_exhausted":
            ss["blocks_capacity_exhausted"] = True
        elif tamper_case == "neg_reverts":
            ss["blocks_unbounded_would_revert"] = -1
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused_w42_cap_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795000000000",
            "--bench-iters",
            "5",
            "--reth-route-arbiter-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _sample_wave43_inflow_backtest_body() -> dict[str, Any]:
    """Construct a valid, pure-integer Wave 43 inflow-event backtest body (unsealed)."""
    panel_sha = "1" * 64
    return {
        "schema": INFLOW_EVENT_BACKTEST_SCHEMA,
        "chain_id": 1,
        "requests_used": 0,
        "from_block": 26_690_312,
        "to_block": 26_741_031,
        "block_span": 50_720,
        "panel_sha256": panel_sha,
        "input_digests": {
            "panel": {
                "filename": "panel.json",
                "schema": "oasis.reth-burn-panel.v1",
                "file_sha256": "2" * 64,
                "panel_sha256": panel_sha,
            },
            "attribution": None,
            "pbs_drill": None,
        },
        "gas_model": {
            "inventory_0d_gas": 147_395,
            "ekubo_0d_gas": 192_672,
            "wsteth_0d_gas": 264_170,
            "minipool_gas_increment": 18_500,
            "inventory_0d_gas_source": "default",
            "ekubo_0d_gas_source": "default",
            "wsteth_0d_gas_source": "default",
            "minipool_gas_increment_source": "default",
            "elevated_base_fee_threshold_wei": 300_000_000,
            "counterfactual_caveat": COUNTERFACTUAL_CAVEAT,
        },
        "inflow_dominance": {
            "total_receipts": 100,
            "zero_minipool_receipts": 15,
            "zero_minipool_share_bps": 1_500,
            "bundled_minipool_receipts": 85,
            "bundled_minipool_share_bps": 8_500,
            "single_minipool_receipts": 55,
            "single_minipool_share_bps": 5_500,
            "packed_0d_1d_coverage_receipts": 70,
            "packed_0d_1d_coverage_bps": 7_000,
            "packed_0d_1d_2d_coverage_receipts": 90,
            "packed_0d_1d_2d_coverage_bps": 9_000,
            "dominant_minipool_bucket": "1d",
        },
        "inflow_buckets": {
            "0d": {
                "receipts_count": 15,
                "share_bps": 1_500,
                "total_reth_burned_wei": str(15 * 10**17),
                "total_eth_redeemed_wei": str(17 * 10**17),
                "gas_used_stats": {
                    "n": 15,
                    "min": 140_000,
                    "p25": 175_000,
                    "median": 210_000,
                    "p75": 260_000,
                    "max": 320_000,
                },
                "median_base_fee_wei": 90_000_000,
                "median_priority_fee_wei": 10_000_000,
                "total_priority_fee_wei": "31500000000000",
                "top_of_block_tx_index_0_count": 3,
                "early_block_tx_index_le_3_count": 7,
            },
            "1d": {
                "receipts_count": 55,
                "share_bps": 5_500,
                "total_reth_burned_wei": str(110 * 10**17),
                "total_eth_redeemed_wei": str(130 * 10**17),
                "gas_used_stats": {
                    "n": 55,
                    "min": 180_000,
                    "p25": 250_000,
                    "median": 295_000,
                    "p75": 350_000,
                    "max": 480_000,
                },
                "median_base_fee_wei": 350_000_000,
                "median_priority_fee_wei": 20_000_000,
                "total_priority_fee_wei": "324500000000000",
                "top_of_block_tx_index_0_count": 12,
                "early_block_tx_index_le_3_count": 30,
            },
            "2d": {
                "receipts_count": 20,
                "share_bps": 2_000,
                "total_reth_burned_wei": str(60 * 10**17),
                "total_eth_redeemed_wei": str(70 * 10**17),
                "gas_used_stats": {
                    "n": 20,
                    "min": 210_000,
                    "p25": 300_000,
                    "median": 360_000,
                    "p75": 420_000,
                    "max": 540_000,
                },
                "median_base_fee_wei": 310_000_000,
                "median_priority_fee_wei": 15_000_000,
                "total_priority_fee_wei": "108000000000000",
                "top_of_block_tx_index_0_count": 4,
                "early_block_tx_index_le_3_count": 11,
            },
            "3d": {
                "receipts_count": 6,
                "share_bps": 600,
                "total_reth_burned_wei": str(24 * 10**17),
                "total_eth_redeemed_wei": str(28 * 10**17),
                "gas_used_stats": {
                    "n": 6,
                    "min": 310_000,
                    "p25": 340_000,
                    "median": 390_000,
                    "p75": 450_000,
                    "max": 510_000,
                },
                "median_base_fee_wei": 200_000_000,
                "median_priority_fee_wei": 10_000_000,
                "total_priority_fee_wei": "23400000000000",
                "top_of_block_tx_index_0_count": 1,
                "early_block_tx_index_le_3_count": 3,
            },
            "4d_plus": {
                "receipts_count": 4,
                "share_bps": 400,
                "total_reth_burned_wei": str(20 * 10**17),
                "total_eth_redeemed_wei": str(23 * 10**17),
                "gas_used_stats": {
                    "n": 4,
                    "min": 400_000,
                    "p25": 420_000,
                    "median": 460_000,
                    "p75": 520_000,
                    "max": 600_000,
                },
                "median_base_fee_wei": 180_000_000,
                "median_priority_fee_wei": 5_000_000,
                "total_priority_fee_wei": "9200000000000",
                "top_of_block_tx_index_0_count": 0,
                "early_block_tx_index_le_3_count": 1,
            },
        },
        "burn_clustering": {
            "total_burns": 350,
            "unique_burn_blocks": 280,
            "multi_burn_blocks": 50,
            "tx_index_0_count": 60,
            "tx_index_1_to_3_count": 90,
            "tx_index_4_to_10_count": 100,
            "tx_index_gt_10_count": 100,
            "block_span": 50_720,
            "burns_per_1000_blocks_bps": (350 * 1_000 * 10_000) // 50_720,
        },
        "counterfactual_packed_gas_edge": {
            "is_counterfactual": True,
            "executable_profit_guarantee": False,
            "disclaimer": COUNTERFACTUAL_CAVEAT,
            "elevated_base_fee_threshold_wei": 300_000_000,
            "route_class_evaluated_counts": {
                "inventory_only": 60,
                "direct_eth_reth": 20,
                "wsteth_two_hop": 10,
            },
            "by_bucket": {
                "0d": {
                    "receipts_evaluated": 15,
                    "gas_beats_observed_count": 12,
                    "gas_beats_observed_share_bps": 8_000,
                    "median_gas_delta": -45_000,
                    "total_base_fee_savings_wei": "100000000000000",
                    "total_effective_fee_savings_wei": "120000000000000",
                    "elevated_base_fee_ge_0_3_gwei_savings_wei": "40000000000000",
                },
                "1d": {
                    "receipts_evaluated": 55,
                    "gas_beats_observed_count": 50,
                    "gas_beats_observed_share_bps": 9_090,
                    "median_gas_delta": -110_000,
                    "total_base_fee_savings_wei": "1500000000000000",
                    "total_effective_fee_savings_wei": "1800000000000000",
                    "elevated_base_fee_ge_0_3_gwei_savings_wei": "900000000000000",
                },
                "2d": {
                    "receipts_evaluated": 20,
                    "gas_beats_observed_count": 18,
                    "gas_beats_observed_share_bps": 9_000,
                    "median_gas_delta": -125_000,
                    "total_base_fee_savings_wei": "600000000000000",
                    "total_effective_fee_savings_wei": "700000000000000",
                    "elevated_base_fee_ge_0_3_gwei_savings_wei": "350000000000000",
                },
            },
            "0d_to_2d_total": {
                "receipts_evaluated": 90,
                "gas_beats_observed_count": 80,
                "gas_beats_observed_share_bps": 8_888,
                "median_gas_delta": -105_000,
                "total_base_fee_savings_wei": "2200000000000000",
                "total_effective_fee_savings_wei": "2620000000000000",
                "elevated_base_fee_ge_0_3_gwei_savings_wei": "1290000000000000",
            },
        },
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def test_opportunity_radar_ingests_wave43_inflow_backtest_and_omission_compat(
    tmp_path: Path,
) -> None:
    now_ms = 1_795_000_000_000
    body = _sample_wave43_inflow_backtest_body()
    sealed_bytes = _seal_report(body)
    sealed_doc = json.loads(sealed_bytes)
    assert verify_reth_inflow_backtest_report(sealed_doc) is True

    artifact_path = tmp_path / "inflow_backtest.json"
    artifact_path.write_bytes(sealed_bytes)

    out_with = tmp_path / "radar_with_inflow"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_with),
            "--now-ms",
            str(now_ms),
            "--bench-iters",
            "5",
            "--reth-inflow-backtest-json",
            str(artifact_path),
        ]
    )
    assert code == 0
    report = json.loads((out_with / "radar_report.json").read_bytes())
    manifest = json.loads((out_with / "evidence_manifest.json").read_bytes())
    _assert_no_floats(report["reth_inflow_backtest"])
    ib = report["reth_inflow_backtest"]
    assert ib["available"] is True
    assert ib["schema"] == INFLOW_EVENT_BACKTEST_SCHEMA
    assert ib["report_sha256"] == sealed_doc["report_sha256"]
    assert manifest["reth_inflow_backtest_sha256"] == sealed_doc["report_sha256"]
    assert ib["inflow_dominance"]["bundled_minipool_share_bps"] == 8_500
    assert ib["inflow_dominance"]["packed_0d_1d_2d_coverage_bps"] == 9_000
    assert ib["inflow_dominance"]["dominant_minipool_bucket"] == "1d"
    assert ib["counterfactual_packed_gas_edge"]["0d_to_2d_total"]["gas_beats_observed_count"] == 80
    assert ib["execution_eligible"] is False
    assert ib["release_permitted"] is False
    assert ib["promotion_evaluated"] is False
    assert ib["counts_toward_direct_5bps_gate"] is False

    # Omission backward compatibility: no reth_inflow_backtest key in report or manifest.
    out_without = tmp_path / "radar_without_inflow"
    code_omitted = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_without),
            "--now-ms",
            str(now_ms),
            "--bench-iters",
            "5",
        ]
    )
    assert code_omitted == 0
    rep_omitted = json.loads((out_without / "radar_report.json").read_bytes())
    man_omitted = json.loads((out_without / "evidence_manifest.json").read_bytes())
    assert "reth_inflow_backtest" not in rep_omitted
    assert "reth_inflow_backtest_sha256" not in man_omitted


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_direct_gate",
        "float_gas_delta",
        "bool_count",
        "bad_bucket_sum",
        "bad_bundled_share_bps",
        "bad_cov_012",
        "bad_dominant_bucket",
        "bad_burn_clustering_rate",
        "cf_not_counterfactual",
        "cf_profit_guarantee",
        "cf_elevated_exceeds_base_fee",
        "cf_total_mismatch",
    ],
)
def test_opportunity_radar_refuses_tampered_wave43_inflow_backtest(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    body = copy.deepcopy(_sample_wave43_inflow_backtest_body())
    artifact_path = tmp_path / f"bad_w43_inflow_{tamper_case}.json"

    if tamper_case == "float_gas_delta":
        raw = _seal_report(body)
        artifact_path.write_bytes(
            raw.replace(b'"median_gas_delta":-105000', b'"median_gas_delta":-105000.5')
        )
    elif tamper_case == "bad_sha256":
        sealed = json.loads(_seal_report(body))
        sealed["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(sealed))
    else:
        if tamper_case == "bad_schema":
            body["schema"] = "oasis.reth-inflow-event-backtest.v99"
        elif tamper_case == "unlock_execution_eligible":
            body["execution_eligible"] = True
        elif tamper_case == "unlock_direct_gate":
            body["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "bool_count":
            body["inflow_buckets"]["0d"]["receipts_count"] = True
        elif tamper_case == "bad_bucket_sum":
            body["inflow_dominance"]["total_receipts"] = 101
        elif tamper_case == "bad_bundled_share_bps":
            body["inflow_dominance"]["bundled_minipool_share_bps"] = 8_501
        elif tamper_case == "bad_cov_012":
            body["inflow_dominance"]["packed_0d_1d_2d_coverage_receipts"] = 89
        elif tamper_case == "bad_dominant_bucket":
            body["inflow_dominance"]["dominant_minipool_bucket"] = "0d"
        elif tamper_case == "bad_burn_clustering_rate":
            body["burn_clustering"]["burns_per_1000_blocks_bps"] += 1
        elif tamper_case == "cf_not_counterfactual":
            body["counterfactual_packed_gas_edge"]["is_counterfactual"] = False
        elif tamper_case == "cf_profit_guarantee":
            body["counterfactual_packed_gas_edge"]["executable_profit_guarantee"] = True
        elif tamper_case == "cf_elevated_exceeds_base_fee":
            body["counterfactual_packed_gas_edge"]["by_bucket"]["0d"][
                "elevated_base_fee_ge_0_3_gwei_savings_wei"
            ] = "100000000000001"
        elif tamper_case == "cf_total_mismatch":
            body["counterfactual_packed_gas_edge"]["0d_to_2d_total"][
                "total_base_fee_savings_wei"
            ] = "0"
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused_w43_inflow_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795000000000",
            "--bench-iters",
            "5",
            "--reth-inflow-backtest-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _sample_wave44_deposit_probe_body() -> dict[str, Any]:
    """Construct a valid, pure-integer Wave 44 0d deposit pool probe body (unsealed)."""
    wad = 10**18
    coll = 12 * wad
    rate = 1_125_000_000_000_000_000
    burnable = compute_max_burnable_reth_wei(coll, rate)
    dp_addr = "0xce15294273cfb9d9b628f4d61636623decdf4fdc"
    evidence = [
        {
            "id": i,
            "stage": "probe",
            "method": "eth_call",
            "status_code": 200,
            "request_sha256": sha256_hex(f"req-{i}".encode()),
            "response_sha256": sha256_hex(f"resp-{i}".encode()),
        }
        for i in range(1, 11)
    ]
    b_hash = "0x" + sha256_hex(b"blk-22001000")
    dep_rows = [
        {
            "block_number": 22_000_910,
            "block_hash": "0x" + sha256_hex(b"blk-22000910"),
            "tx_hash": "0x" + sha256_hex(b"tx-d1"),
            "tx_index": 2,
            "log_index": 1,
            "from_address": "0x" + "11" * 20,
            "amount_eth_wei": str(2 * wad),
            "event_time": 1_795_000_100,
            "is_whale": True,
            "paired": True,
            "lag_blocks": 0,
            "paired_burn_block": 22_000_910,
            "paired_burn_tx_hash": "0x" + sha256_hex(b"tx-b1"),
            "paired_burn_tx_index": 5,
            "paired_burn_log_index": 0,
            "paired_burn_eth_wei": str(2 * wad),
            "paired_burn_reth_wei": str(17 * 10**17),
            "paired_burner": "0x" + "22" * 20,
        },
        {
            "block_number": 22_000_930,
            "block_hash": "0x" + sha256_hex(b"blk-22000930"),
            "tx_hash": "0x" + sha256_hex(b"tx-d2"),
            "tx_index": 1,
            "log_index": 0,
            "from_address": "0x" + "11" * 20,
            "amount_eth_wei": str(5 * 10**17),
            "event_time": 1_795_000_340,
            "is_whale": False,
            "paired": True,
            "lag_blocks": 1,
            "paired_burn_block": 22_000_931,
            "paired_burn_tx_hash": "0x" + sha256_hex(b"tx-b2"),
            "paired_burn_tx_index": 0,
            "paired_burn_log_index": 0,
            "paired_burn_eth_wei": str(5 * 10**17),
            "paired_burn_reth_wei": str(4 * 10**17),
            "paired_burner": "0x" + "22" * 20,
        },
        {
            "block_number": 22_000_950,
            "block_hash": "0x" + sha256_hex(b"blk-22000950"),
            "tx_hash": "0x" + sha256_hex(b"tx-d3"),
            "tx_index": 0,
            "log_index": 0,
            "from_address": "0x" + "11" * 20,
            "amount_eth_wei": str(3 * wad),
            "event_time": 1_795_000_580,
            "is_whale": True,
            "paired": True,
            "lag_blocks": 5,
            "paired_burn_block": 22_000_955,
            "paired_burn_tx_hash": "0x" + sha256_hex(b"tx-b3"),
            "paired_burn_tx_index": 1,
            "paired_burn_log_index": 0,
            "paired_burn_eth_wei": str(3 * wad),
            "paired_burn_reth_wei": str(26 * 10**17),
            "paired_burner": "0x" + "22" * 20,
        },
        {
            "block_number": 22_000_990,
            "block_hash": "0x" + sha256_hex(b"blk-22000990"),
            "tx_hash": "0x" + sha256_hex(b"tx-d4"),
            "tx_index": 3,
            "log_index": 0,
            "from_address": "0x" + "11" * 20,
            "amount_eth_wei": str(4 * wad),
            "event_time": 1_795_001_060,
            "is_whale": True,
            "paired": False,
            "lag_blocks": None,
            "paired_burn_block": None,
            "paired_burn_tx_hash": None,
            "paired_burn_tx_index": None,
            "paired_burn_log_index": None,
            "paired_burn_eth_wei": None,
            "paired_burn_reth_wei": None,
            "paired_burner": None,
        },
    ]
    return {
        "schema": DEPOSIT_PROBE_SCHEMA,
        "provenance": {
            "chain_id": 1,
            "rpc_url_redacted": "https://ethereum-rpc.publicnode.com",
            "rocket_storage_address": ROCKET_STORAGE_ADDRESS,
            "deposit_pool_address": dp_addr,
            "reth_address": RETH_TOKEN_ADDRESS,
            "from_block": 22_000_901,
            "to_block": 22_001_000,
            "to_block_hash": b_hash,
            "to_block_timestamp": 1_795_001_200,
            "block_span": 100,
            "requests_used": 10,
            "rpc_cost_usd_micros": 0,
            "evidence_count": 10,
            "evidence_digest_sha256": sha256_hex(canonical_json(evidence)),
        },
        "current_state": {
            "deposit_pool_balance_wei": str(25 * wad),
            "deposit_pool_excess_balance_wei": str(5 * wad),
            "reth_total_collateral_wei": str(coll),
            "exchange_rate_wad": str(rate),
            "max_burnable_reth_wei": str(burnable),
        },
        "deposit_summary": {
            "total_deposits": 4,
            "whale_deposits_ge_threshold": 3,
            "whale_threshold_eth_wei": str(wad),
            "total_deposit_eth_wei": str(95 * 10**17),
            "median_deposit_eth_wei": str(2 * wad),
            "max_deposit_eth_wei": str(4 * wad),
            "total_burns_in_window": 3,
            "total_burn_eth_wei": str(55 * 10**17),
        },
        "capture_lag_summary": {
            "max_lag_blocks": 50,
            "paired_deposits": 3,
            "unpaired_beyond_horizon": 1,
            "paired_same_block_h0": 1,
            "paired_within_1_block": 2,
            "paired_within_5_blocks": 3,
            "same_block_backrun_share_bps": 2_500,
            "within_1_block_capture_share_bps": 5_000,
            "within_5_block_capture_share_bps": 7_500,
            "whale_paired_same_block_h0": 1,
            "whale_same_block_share_bps": 3_333,
            "lag_blocks_stats": {
                "n": 3,
                "min": 0,
                "p25": 0,
                "median": 1,
                "p75": 5,
                "max": 5,
            },
        },
        "deposits": dep_rows,
        "evidence": evidence,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def test_opportunity_radar_wave44_deposit_probe_ingests_and_is_optional(
    tmp_path: Path,
) -> None:
    now_ms = 1_795_000_000_000
    body = _sample_wave44_deposit_probe_body()
    sealed_bytes = _seal_report(body)
    sealed_doc = json.loads(sealed_bytes)
    assert verify_reth_deposit_pool_probe_report(sealed_doc) is True

    artifact_path = tmp_path / "reth_deposit_probe.json"
    artifact_path.write_bytes(sealed_bytes)

    out_with = tmp_path / "radar_with_deposit_probe"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_with),
            "--now-ms",
            str(now_ms),
            "--bench-iters",
            "5",
            "--reth-deposit-probe-json",
            str(artifact_path),
        ]
    )
    assert code == 0
    report = json.loads((out_with / "radar_report.json").read_bytes())
    manifest = json.loads((out_with / "evidence_manifest.json").read_bytes())
    _assert_no_floats(report["reth_deposit_probe"])
    dp = report["reth_deposit_probe"]
    assert dp["available"] is True
    assert dp["schema"] == DEPOSIT_PROBE_SCHEMA
    assert dp["report_sha256"] == sealed_doc["report_sha256"]
    assert manifest["reth_deposit_probe_sha256"] == sealed_doc["report_sha256"]
    assert dp["provenance"]["deposit_pool_address"] == "0xce15294273cfb9d9b628f4d61636623decdf4fdc"
    assert dp["deposit_summary"]["total_deposits"] == 4
    assert dp["deposit_summary"]["whale_deposits_ge_threshold"] == 3
    assert dp["capture_lag_summary"]["same_block_backrun_share_bps"] == 2_500
    assert dp["capture_lag_summary"]["within_1_block_capture_share_bps"] == 5_000
    assert dp["execution_eligible"] is False
    assert dp["release_permitted"] is False
    assert dp["promotion_evaluated"] is False
    assert dp["counts_toward_direct_5bps_gate"] is False

    # Omission backward compatibility: no reth_deposit_probe key in report or manifest.
    out_without = tmp_path / "radar_without_deposit_probe"
    code_omitted = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_without),
            "--now-ms",
            str(now_ms),
            "--bench-iters",
            "5",
        ]
    )
    assert code_omitted == 0
    rep_omitted = json.loads((out_without / "radar_report.json").read_bytes())
    man_omitted = json.loads((out_without / "evidence_manifest.json").read_bytes())
    assert "reth_deposit_probe" not in rep_omitted
    assert "reth_deposit_probe_sha256" not in man_omitted


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_direct_gate",
        "float_requests",
        "zero_deposit_pool",
        "nonzero_rpc_cost",
        "bad_max_burnable",
        "bad_h0_gt_w1",
        "bad_w1_gt_w5",
        "bad_w5_gt_paired",
        "bad_paired_plus_unpaired",
        "bad_whale_gt_total",
        "bad_share_bps",
        "bad_lag_stats_n",
        "bad_evidence_digest",
    ],
)
def test_opportunity_radar_refuses_tampered_wave44_deposit_probe(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    body = copy.deepcopy(_sample_wave44_deposit_probe_body())
    artifact_path = tmp_path / f"bad_w44_dp_{tamper_case}.json"

    if tamper_case == "float_requests":
        raw = _seal_report(body)
        artifact_path.write_bytes(raw.replace(b'"requests_used":10', b'"requests_used":10.5'))
    elif tamper_case == "bad_sha256":
        sealed = json.loads(_seal_report(body))
        sealed["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(sealed))
    else:
        if tamper_case == "bad_schema":
            body["schema"] = "oasis.reth-deposit-pool-inflow-probe.v99"
        elif tamper_case == "unlock_execution_eligible":
            body["execution_eligible"] = True
        elif tamper_case == "unlock_direct_gate":
            body["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "zero_deposit_pool":
            body["provenance"]["deposit_pool_address"] = ZERO_ADDRESS
        elif tamper_case == "nonzero_rpc_cost":
            body["provenance"]["rpc_cost_usd_micros"] = 1
        elif tamper_case == "bad_max_burnable":
            body["current_state"]["max_burnable_reth_wei"] = "0"
        elif tamper_case == "bad_h0_gt_w1":
            body["capture_lag_summary"]["paired_same_block_h0"] = 3
        elif tamper_case == "bad_w1_gt_w5":
            body["capture_lag_summary"]["paired_within_1_block"] = 4
        elif tamper_case == "bad_w5_gt_paired":
            body["capture_lag_summary"]["paired_within_5_blocks"] = 4
        elif tamper_case == "bad_paired_plus_unpaired":
            body["capture_lag_summary"]["unpaired_beyond_horizon"] = 2
        elif tamper_case == "bad_whale_gt_total":
            body["deposit_summary"]["whale_deposits_ge_threshold"] = 5
        elif tamper_case == "bad_share_bps":
            body["capture_lag_summary"]["same_block_backrun_share_bps"] = 2_501
        elif tamper_case == "bad_lag_stats_n":
            body["capture_lag_summary"]["lag_blocks_stats"]["n"] = 2
        elif tamper_case == "bad_evidence_digest":
            body["provenance"]["evidence_digest_sha256"] = "f" * 64
        elif tamper_case == "candidate_nonzero_exiting":
            body["candidates"][0]["exiting_validator_count"] = 1
        elif tamper_case == "exit_locked_count_mismatch":
            body["summary"]["megapools_exit_locked"] = 1
        elif tamper_case == "exit_locked_zero_exiting":
            body["exit_locked_megapools"][0]["exiting_validator_count"] = 0
        elif tamper_case == "exit_locked_bad_lock_reason":
            body["exit_locked_megapools"][0]["lock_reason"] = "other"
        elif tamper_case == "exit_locked_proto_sum_mismatch":
            body["summary"]["megapool_exit_locked_protocol_share_eth_wei"] = "1"
        elif tamper_case == "exit_locked_sort_order":
            body["exit_locked_megapools"].reverse()
        elif tamper_case == "exit_locked_addr_collision":
            body["exit_locked_megapools"][0]["address"] = body["candidates"][0]["address"]
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused_w44_dp_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795000000000",
            "--bench-iters",
            "5",
            "--reth-deposit-probe-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _sample_wave45_minipool_scan_body() -> dict[str, Any]:
    """Build an unsealed Wave 45 oasis.reth-active-minipool-scan.v1 report body."""
    wad = 10**18
    coll = 12 * wad
    rate = 1_125_000_000_000_000_000
    existing_burnable = compute_max_burnable_reth_wei(coll, rate)
    base_fee = 200_000_000
    mm_addr = "0x6293b8abc1f36afb22406be5f96d893072a8cf3a"
    dp_addr = "0xce15294273cfb9d9b628f4d61636623decdf4fdc"
    evidence = [
        {
            "id": i,
            "stage": "scan",
            "method": "eth_call",
            "status_code": 200,
            "request_sha256": sha256_hex(f"w45-mp-req-{i}".encode()),
            "response_sha256": sha256_hex(f"w45-mp-resp-{i}".encode()),
        }
        for i in range(1, 9)
    ]
    c0_dist = 3 * wad
    c0_proto = 1_935_000_000_000_000_000
    c1_dist = 500_000_000_000_000_000
    c1_proto = 300_000_000_000_000_000
    c2_dist = 500_000_000_000_000
    c2_proto = 322_500_000_000_000
    tot_dist = c0_dist + c1_dist + c2_dist
    tot_proto = c0_proto + c1_proto + c2_proto
    top8_reth = compute_max_burnable_reth_wei(tot_proto, rate)
    min_share = 51_481 * base_fee * 100
    return {
        "schema": MINIPOOL_SCAN_SCHEMA,
        "provenance": {
            "chain_id": 1,
            "rpc_url_redacted": "https://ethereum-rpc.publicnode.com",
            "rocket_storage_address": ROCKET_STORAGE_ADDRESS,
            "minipool_manager_address": mm_addr,
            "deposit_pool_address": dp_addr,
            "reth_address": RETH_TOKEN_ADDRESS,
            "multicall3_address": MULTICALL3_ADDRESS,
            "block_number": 26_742_100,
            "block_hash": "0x" + sha256_hex(b"w45-blk-26742100"),
            "block_timestamp": 1_795_001_200,
            "base_fee_per_gas_wei": str(base_fee),
            "scan_mode": "latest",
            "sample_count_requested": 128,
            "requests_used": 8,
            "rpc_cost_usd_micros": 0,
            "evidence_count": 8,
            "evidence_digest_sha256": sha256_hex(canonical_json(evidence)),
        },
        "network_state": {
            "total_minipools_on_chain": 32_000,
            "staking_minipools_on_chain": 24_500,
            "deposit_pool_balance_wei": str(25 * wad),
            "deposit_pool_excess_balance_wei": "0",
            "reth_total_collateral_wei": str(coll),
            "exchange_rate_wad": str(rate),
            "existing_max_burnable_reth_wei": str(existing_burnable),
        },
        "scan_summary": {
            "minipools_sampled": 128,
            "multicall_failures": 2,
            "staking_sampled": 110,
            "non_finalised_staking_sampled": 100,
            "with_nonzero_eth_balance": 10,
            "excluded_refund_only_count": 6,
            "excluded_above_8eth_count": 1,
            "eligible_rewards_only_count": 3,
            "total_distributable_eth_wei": str(tot_dist),
            "total_protocol_share_eth_wei": str(tot_proto),
            "top_1_protocol_share_eth_wei": str(c0_proto),
            "top_2_protocol_share_eth_wei": str(c0_proto + c1_proto),
            "top_8_protocol_share_eth_wei": str(tot_proto),
            "top_8_max_additional_burnable_reth_wei": str(top8_reth),
            "empirical_first_minipool_gas": 51_481,
            "empirical_additional_minipool_gas": 44_932,
            "min_protocol_share_to_cover_1st_mp_gas_at_100bps_wei": str(min_share),
            "candidates_above_1st_mp_gas_breakeven_100bps": 2,
        },
        "top_candidates": [
            {
                "index": 31_990,
                "address": "0x" + "11" * 20,
                "eth_balance_wei": str(10 * wad),
                "node_refund_balance_wei": str(7 * wad),
                "distributable_balance_wei": str(c0_dist),
                "protocol_share_eth_wei": str(c0_proto),
                "node_deposit_wei": str(8 * wad),
                "user_deposit_wei": str(24 * wad),
                "node_fee_wad": "140000000000000000",
            },
            {
                "index": 31_991,
                "address": "0x" + "22" * 20,
                "eth_balance_wei": str(c1_dist),
                "node_refund_balance_wei": "0",
                "distributable_balance_wei": str(c1_dist),
                "protocol_share_eth_wei": str(c1_proto),
                "node_deposit_wei": str(8 * wad),
                "user_deposit_wei": str(24 * wad),
                "node_fee_wad": "140000000000000000",
            },
            {
                "index": 31_992,
                "address": "0x" + "33" * 20,
                "eth_balance_wei": str(c2_dist),
                "node_refund_balance_wei": "0",
                "distributable_balance_wei": str(c2_dist),
                "protocol_share_eth_wei": str(c2_proto),
                "node_deposit_wei": str(8 * wad),
                "user_deposit_wei": str(24 * wad),
                "node_fee_wad": "140000000000000000",
            },
        ],
        "evidence": evidence,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def test_opportunity_radar_wave45_dual_tier_inflow_gas_model_and_half_key_rejection(
    tmp_path: Path,
) -> None:
    now_ms = 1_795_000_000_000
    body = copy.deepcopy(_sample_wave43_inflow_backtest_body())
    body["gas_model"]["minipool_gas_increment"] = 51_481
    body["gas_model"]["minipool_gas_increment_source"] = "pbs_drill"
    body["gas_model"]["additional_minipool_gas_increment"] = 44_932
    body["gas_model"]["additional_minipool_gas_increment_source"] = "pbs_drill"

    dual_path = tmp_path / "w45_dual_tier_inflow.json"
    dual_bytes = _seal_report(body)
    dual_sha = json.loads(dual_bytes)["report_sha256"]
    dual_path.write_bytes(dual_bytes)

    out_ok = tmp_path / "radar_w45_dual_inflow"
    rc = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_ok),
            "--now-ms",
            str(now_ms),
            "--bench-iters",
            "5",
            "--reth-inflow-backtest-json",
            str(dual_path),
        ]
    )
    assert rc == 0
    rep = json.loads((out_ok / "radar_report.json").read_bytes())
    man = json.loads((out_ok / "evidence_manifest.json").read_bytes())
    gm = rep["reth_inflow_backtest"]["gas_model"]
    assert man["reth_inflow_backtest_sha256"] == dual_sha
    assert gm["minipool_gas_increment"] == 51_481
    assert gm["minipool_gas_increment_source"] == "pbs_drill"
    assert gm["additional_minipool_gas_increment"] == 44_932
    assert gm["additional_minipool_gas_increment_source"] == "pbs_drill"

    # Fail closed if only ONE dual-tier key is present or source is invalid.
    mutators: tuple[tuple[str, Callable[[dict[str, Any]], Any]], ...] = (
        ("only_increment", lambda g: g.pop("additional_minipool_gas_increment_source")),
        ("only_source", lambda g: g.pop("additional_minipool_gas_increment")),
        ("bad_add_source", lambda g: g.update({"additional_minipool_gas_increment_source": "foo"})),
        ("neg_add_inc", lambda g: g.update({"additional_minipool_gas_increment": -1})),
        ("bool_add_inc", lambda g: g.update({"additional_minipool_gas_increment": True})),
    )
    for bad_name, mutator in mutators:
        bad_body = copy.deepcopy(body)
        mutator(bad_body["gas_model"])
        bad_path = tmp_path / f"bad_dual_{bad_name}.json"
        bad_path.write_bytes(_seal_report(bad_body))
        bad_out = tmp_path / f"out_bad_dual_{bad_name}"
        assert (
            radar_main(
                [
                    "--mode",
                    "synthetic",
                    "--out",
                    str(bad_out),
                    "--now-ms",
                    str(now_ms),
                    "--bench-iters",
                    "5",
                    "--reth-inflow-backtest-json",
                    str(bad_path),
                ]
            )
            == 2
        )
        assert not (bad_out / "radar_report.json").exists()


def test_opportunity_radar_wave45_minipool_scan_ingests_and_is_optional(tmp_path: Path) -> None:
    now_ms = 1_795_000_000_000
    body = _sample_wave45_minipool_scan_body()
    sealed_bytes = _seal_report(body)
    sealed_doc = json.loads(sealed_bytes)
    assert verify_active_minipool_scan_report(sealed_doc) is True

    artifact_path = tmp_path / "reth_minipool_scan.json"
    artifact_path.write_bytes(sealed_bytes)

    out_with = tmp_path / "radar_with_minipool_scan"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_with),
            "--now-ms",
            str(now_ms),
            "--bench-iters",
            "5",
            "--reth-minipool-scan-json",
            str(artifact_path),
        ]
    )
    assert code == 0
    report = json.loads((out_with / "radar_report.json").read_bytes())
    manifest = json.loads((out_with / "evidence_manifest.json").read_bytes())
    _assert_no_floats(report["reth_minipool_scan"])
    ms = report["reth_minipool_scan"]
    assert ms["available"] is True
    assert ms["schema"] == MINIPOOL_SCAN_SCHEMA
    assert ms["report_sha256"] == sealed_doc["report_sha256"]
    assert manifest["reth_minipool_scan_sha256"] == sealed_doc["report_sha256"]
    assert ms["scan_summary"]["minipools_sampled"] == 128
    assert ms["scan_summary"]["eligible_rewards_only_count"] == 3
    assert ms["scan_summary"]["excluded_refund_only_count"] == 6
    assert ms["scan_summary"]["empirical_first_minipool_gas"] == 51_481
    assert ms["scan_summary"]["empirical_additional_minipool_gas"] == 44_932
    assert len(ms["top_candidates"]) == 3
    assert ms["execution_eligible"] is False
    assert ms["release_permitted"] is False
    assert ms["promotion_evaluated"] is False
    assert ms["counts_toward_direct_5bps_gate"] is False

    # Omission backward compatibility: no reth_minipool_scan key in report or manifest.
    out_without = tmp_path / "radar_without_minipool_scan"
    code_omitted = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_without),
            "--now-ms",
            str(now_ms),
            "--bench-iters",
            "5",
        ]
    )
    assert code_omitted == 0
    rep_omitted = json.loads((out_without / "radar_report.json").read_bytes())
    man_omitted = json.loads((out_without / "evidence_manifest.json").read_bytes())
    assert "reth_minipool_scan" not in rep_omitted
    assert "reth_minipool_scan_sha256" not in man_omitted


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_direct_gate",
        "float_requests",
        "zero_manager_addr",
        "zero_deposit_pool",
        "nonzero_rpc_cost",
        "bad_existing_burnable",
        "bad_partition_sum",
        "bad_top8_burnable",
        "wrong_empirical_gas",
        "wrong_breakeven",
        "misordered_candidates",
        "bad_candidate_distributable",
        "bad_evidence_digest",
    ],
)
def test_opportunity_radar_refuses_tampered_wave45_minipool_scan(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    body = copy.deepcopy(_sample_wave45_minipool_scan_body())
    artifact_path = tmp_path / f"bad_w45_ms_{tamper_case}.json"

    if tamper_case == "float_requests":
        raw = _seal_report(body)
        artifact_path.write_bytes(raw.replace(b'"requests_used":8', b'"requests_used":8.5'))
    elif tamper_case == "bad_sha256":
        sealed = json.loads(_seal_report(body))
        sealed["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(sealed))
    else:
        if tamper_case == "bad_schema":
            body["schema"] = "oasis.reth-active-minipool-scan.v99"
        elif tamper_case == "unlock_execution_eligible":
            body["execution_eligible"] = True
        elif tamper_case == "unlock_direct_gate":
            body["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "zero_manager_addr":
            body["provenance"]["minipool_manager_address"] = ZERO_ADDRESS
        elif tamper_case == "zero_deposit_pool":
            body["provenance"]["deposit_pool_address"] = ZERO_ADDRESS
        elif tamper_case == "nonzero_rpc_cost":
            body["provenance"]["rpc_cost_usd_micros"] = 1
        elif tamper_case == "bad_existing_burnable":
            body["network_state"]["existing_max_burnable_reth_wei"] = "0"
        elif tamper_case == "bad_partition_sum":
            body["scan_summary"]["excluded_refund_only_count"] = 5
        elif tamper_case == "bad_top8_burnable":
            body["scan_summary"]["top_8_max_additional_burnable_reth_wei"] = "0"
        elif tamper_case == "wrong_empirical_gas":
            body["scan_summary"]["empirical_first_minipool_gas"] = 18_500
        elif tamper_case == "wrong_breakeven":
            body["scan_summary"]["min_protocol_share_to_cover_1st_mp_gas_at_100bps_wei"] = "0"
        elif tamper_case == "misordered_candidates":
            body["top_candidates"][0], body["top_candidates"][1] = (
                body["top_candidates"][1],
                body["top_candidates"][0],
            )
        elif tamper_case == "bad_candidate_distributable":
            body["top_candidates"][0]["distributable_balance_wei"] = str(2 * 10**18)
        elif tamper_case == "bad_evidence_digest":
            body["provenance"]["evidence_digest_sha256"] = "f" * 64
        elif tamper_case == "candidate_nonzero_exiting":
            body["candidates"][0]["exiting_validator_count"] = 1
        elif tamper_case == "exit_locked_count_mismatch":
            body["summary"]["megapools_exit_locked"] = 1
        elif tamper_case == "exit_locked_zero_exiting":
            body["exit_locked_megapools"][0]["exiting_validator_count"] = 0
        elif tamper_case == "exit_locked_bad_lock_reason":
            body["exit_locked_megapools"][0]["lock_reason"] = "other"
        elif tamper_case == "exit_locked_proto_sum_mismatch":
            body["summary"]["megapool_exit_locked_protocol_share_eth_wei"] = "1"
        elif tamper_case == "exit_locked_sort_order":
            body["exit_locked_megapools"].reverse()
        elif tamper_case == "exit_locked_addr_collision":
            body["exit_locked_megapools"][0]["address"] = body["candidates"][0]["address"]
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused_w45_ms_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795000000000",
            "--bench-iters",
            "5",
            "--reth-minipool-scan-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _sample_wave46_eip4895_probe_body() -> dict[str, Any]:
    """Build an unsealed Wave 46 oasis.reth-eip4895-withdrawal-probe.v1 report body."""
    gwei = 10**9
    eth = 10**18
    mm_addr = "0xe54b8c6437f78979d4b587966f0c11b08e333c9e"
    from_blk = 26_743_825
    to_blk = 26_743_834
    from_hash = "0x" + sha256_hex(b"w46-blk-26743825")
    mid_hash = "0x" + sha256_hex(b"w46-blk-26743827")
    to_hash = "0x" + sha256_hex(b"w46-blk-26743834")
    evidence = [
        {
            "id": i,
            "stage": "probe",
            "method": "eth_getBlockByNumber" if i <= 12 else "eth_call",
            "status_code": 200,
            "request_sha256": sha256_hex(f"w46-eip-req-{i}".encode()),
            "response_sha256": sha256_hex(f"w46-eip-resp-{i}".encode()),
        }
        for i in range(1, 17)
    ]
    w1_gwei = 50_000_000  # 0.05 ETH
    w2_gwei = 120_000_000  # 0.12 ETH
    w3_gwei = 250_000_000  # 0.25 ETH
    w4_gwei = 8_000_000_000  # 8.0 ETH full exit
    sweep_wei = (w1_gwei + w2_gwei + w3_gwei) * gwei
    total_wei = sweep_wei + w4_gwei * gwei
    return {
        "schema": EIP4895_PROBE_SCHEMA,
        "provenance": {
            "chain_id": 1,
            "rpc_url_redacted": "https://ethereum-rpc.publicnode.com",
            "rocket_storage_address": ROCKET_STORAGE_ADDRESS,
            "minipool_manager_address": mm_addr,
            "reth_address": RETH_TOKEN_ADDRESS,
            "multicall3_address": MULTICALL3_ADDRESS,
            "from_block": from_blk,
            "to_block": to_blk,
            "from_block_hash": from_hash,
            "to_block_hash": to_hash,
            "to_block_timestamp": 1_795_100_120,
            "block_count": 10,
            "requests_used": 16,
            "rpc_cost_usd_micros": 0,
            "evidence_count": 16,
            "evidence_digest_sha256": sha256_hex(canonical_json(evidence)),
        },
        "withdrawal_summary": {
            "total_eip4895_withdrawals": 160,
            "unique_withdrawal_addresses": 158,
            "rp_minipool_withdrawals": 4,
            "rp_unique_minipools_hit": 4,
            "rp_rewards_sweep_count": 3,
            "rp_full_exit_ge_8eth_count": 1,
            "rp_withdrawal_share_bps": (4 * 10_000) // 160,
            "total_rp_withdrawal_eth_wei": str(total_wei),
            "rp_rewards_sweep_eth_wei": str(sweep_wei),
            "median_rp_rewards_sweep_eth_wei": str(w2_gwei * gwei),
            "max_rp_rewards_sweep_eth_wei": str(w3_gwei * gwei),
            "total_ether_deposited_logs": 5,
            "total_tokens_burned_logs": 3,
        },
        "cooccurrence_summary": {
            "blocks_with_0_rp_sweeps": 8,
            "blocks_with_1_rp_sweep": 1,
            "blocks_with_2_rp_sweeps": 1,
            "blocks_with_3_rp_sweeps": 0,
            "blocks_with_4plus_rp_sweeps": 0,
            "max_rp_sweeps_in_single_block": 2,
            "multi_sweep_blocks_ge_2": 1,
        },
        "capture_lag_summary": {
            "max_lag_blocks": 20,
            "paired_rewards_sweeps": 2,
            "unpaired_rewards_sweeps": 1,
            "same_tx_burn_paired_count": 2,
            "paired_same_block_h0": 1,
            "paired_within_1_block": 2,
            "paired_within_5_blocks": 2,
            "same_block_capture_share_bps": (1 * 10_000) // 3,
            "within_1_block_capture_share_bps": (2 * 10_000) // 3,
            "within_5_block_capture_share_bps": (2 * 10_000) // 3,
            "lag_blocks_stats": {
                "n": 2,
                "min": 0,
                "p25": 0,
                "median": 0,
                "p75": 1,
                "max": 1,
            },
        },
        "withdrawal_events": [
            {
                "block_number": from_blk,
                "block_hash": from_hash,
                "withdrawal_index": 1001,
                "validator_index": 50001,
                "minipool_address": "0x" + "11" * 20,
                "amount_gwei": str(w1_gwei),
                "amount_wei": str(w1_gwei * gwei),
                "is_rewards_sweep": True,
                "paired_deposit_block": from_blk,
                "paired_deposit_tx_hash": "0x" + sha256_hex(b"w46-tx-1"),
                "paired_deposit_eth_wei": str(32_250_000 * gwei),
                "same_tx_burn_paired": True,
                "lag_blocks": 0,
            },
            {
                "block_number": 26_743_827,
                "block_hash": mid_hash,
                "withdrawal_index": 1033,
                "validator_index": 50002,
                "minipool_address": "0x" + "22" * 20,
                "amount_gwei": str(w2_gwei),
                "amount_wei": str(w2_gwei * gwei),
                "is_rewards_sweep": True,
                "paired_deposit_block": 26_743_828,
                "paired_deposit_tx_hash": "0x" + sha256_hex(b"w46-tx-2"),
                "paired_deposit_eth_wei": str(77_400_000 * gwei),
                "same_tx_burn_paired": True,
                "lag_blocks": 1,
            },
            {
                "block_number": 26_743_827,
                "block_hash": mid_hash,
                "withdrawal_index": 1034,
                "validator_index": 50003,
                "minipool_address": "0x" + "33" * 20,
                "amount_gwei": str(w3_gwei),
                "amount_wei": str(w3_gwei * gwei),
                "is_rewards_sweep": True,
                "paired_deposit_block": None,
                "paired_deposit_tx_hash": None,
                "paired_deposit_eth_wei": None,
                "same_tx_burn_paired": False,
                "lag_blocks": None,
            },
            {
                "block_number": to_blk,
                "block_hash": to_hash,
                "withdrawal_index": 1140,
                "validator_index": 50004,
                "minipool_address": "0x" + "44" * 20,
                "amount_gwei": str(w4_gwei),
                "amount_wei": str(8 * eth),
                "is_rewards_sweep": False,
                "paired_deposit_block": None,
                "paired_deposit_tx_hash": None,
                "paired_deposit_eth_wei": None,
                "same_tx_burn_paired": False,
                "lag_blocks": None,
            },
        ],
        "evidence": evidence,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def test_opportunity_radar_wave46_eip4895_probe_ingests_and_is_optional(tmp_path: Path) -> None:
    now_ms = 1_795_100_000_000
    body = _sample_wave46_eip4895_probe_body()
    sealed_bytes = _seal_report(body)
    sealed_doc = json.loads(sealed_bytes)
    assert verify_eip4895_withdrawal_probe_report(sealed_doc) is True

    artifact_path = tmp_path / "reth_eip4895_probe.json"
    artifact_path.write_bytes(sealed_bytes)

    out_with = tmp_path / "radar_with_eip4895_probe"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_with),
            "--now-ms",
            str(now_ms),
            "--bench-iters",
            "5",
            "--reth-eip4895-probe-json",
            str(artifact_path),
        ]
    )
    assert code == 0
    report = json.loads((out_with / "radar_report.json").read_bytes())
    manifest = json.loads((out_with / "evidence_manifest.json").read_bytes())
    _assert_no_floats(report["reth_eip4895_probe"])
    ep = report["reth_eip4895_probe"]
    assert ep["available"] is True
    assert ep["schema"] == EIP4895_PROBE_SCHEMA
    assert ep["report_sha256"] == sealed_doc["report_sha256"]
    assert manifest["reth_eip4895_probe_sha256"] == sealed_doc["report_sha256"]
    assert ep["provenance"]["block_count"] == 10
    assert ep["withdrawal_summary"]["rp_rewards_sweep_count"] == 3
    assert ep["withdrawal_summary"]["rp_full_exit_ge_8eth_count"] == 1
    assert ep["cooccurrence_summary"]["multi_sweep_blocks_ge_2"] == 1
    assert ep["capture_lag_summary"]["paired_same_block_h0"] == 1
    assert ep["capture_lag_summary"]["paired_within_1_block"] == 2
    assert ep["capture_lag_summary"]["same_tx_burn_paired_count"] == 2
    assert ep["execution_eligible"] is False
    assert ep["release_permitted"] is False
    assert ep["promotion_evaluated"] is False
    assert ep["counts_toward_direct_5bps_gate"] is False

    # Omission backward compatibility: no reth_eip4895_probe key in report or manifest.
    out_without = tmp_path / "radar_without_eip4895_probe"
    code_omitted = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_without),
            "--now-ms",
            str(now_ms),
            "--bench-iters",
            "5",
        ]
    )
    assert code_omitted == 0
    rep_omitted = json.loads((out_without / "radar_report.json").read_bytes())
    man_omitted = json.loads((out_without / "evidence_manifest.json").read_bytes())
    assert "reth_eip4895_probe" not in rep_omitted
    assert "reth_eip4895_probe_sha256" not in man_omitted


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_direct_gate",
        "float_requests",
        "zero_manager_addr",
        "nonzero_rpc_cost",
        "bad_gwei_wei_modulus",
        "bad_cooccurrence_sum",
        "bad_multi_sweep_ge_2",
        "bad_capture_share_bps",
        "bad_lag_quantiles",
        "bad_evidence_digest",
        "bad_event_gwei_math",
    ],
)
def test_opportunity_radar_refuses_tampered_wave46_eip4895_probe(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    body = copy.deepcopy(_sample_wave46_eip4895_probe_body())
    artifact_path = tmp_path / f"bad_w46_ep_{tamper_case}.json"

    if tamper_case == "float_requests":
        raw = _seal_report(body)
        artifact_path.write_bytes(raw.replace(b'"requests_used":16', b'"requests_used":16.5'))
    elif tamper_case == "bad_sha256":
        sealed = json.loads(_seal_report(body))
        sealed["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(sealed))
    else:
        if tamper_case == "bad_schema":
            body["schema"] = "oasis.reth-eip4895-withdrawal-probe.v99"
        elif tamper_case == "unlock_execution_eligible":
            body["execution_eligible"] = True
        elif tamper_case == "unlock_direct_gate":
            body["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "zero_manager_addr":
            body["provenance"]["minipool_manager_address"] = ZERO_ADDRESS
        elif tamper_case == "nonzero_rpc_cost":
            body["provenance"]["rpc_cost_usd_micros"] = 1
        elif tamper_case == "bad_gwei_wei_modulus":
            body["withdrawal_summary"]["rp_rewards_sweep_eth_wei"] = str(
                int(body["withdrawal_summary"]["rp_rewards_sweep_eth_wei"], 10) + 1
            )
        elif tamper_case == "bad_cooccurrence_sum":
            body["cooccurrence_summary"]["blocks_with_0_rp_sweeps"] = 99
        elif tamper_case == "bad_multi_sweep_ge_2":
            body["cooccurrence_summary"]["multi_sweep_blocks_ge_2"] = 0
        elif tamper_case == "bad_capture_share_bps":
            body["capture_lag_summary"]["same_block_capture_share_bps"] = 9_999
        elif tamper_case == "bad_lag_quantiles":
            body["capture_lag_summary"]["lag_blocks_stats"]["max"] = 5
        elif tamper_case == "bad_evidence_digest":
            body["provenance"]["evidence_digest_sha256"] = "f" * 64
        elif tamper_case == "bad_event_gwei_math":
            body["withdrawal_events"][0]["amount_wei"] = "50000000"
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused_w46_ep_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795100000000",
            "--bench-iters",
            "5",
            "--reth-eip4895-probe-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _sample_wave47_inflow_taxonomy_body() -> dict[str, Any]:
    """Build an unsealed Wave 47 oasis.reth-inflow-taxonomy-probe.v1 report body."""
    eth = 10**18
    mm_addr = "0xe54b8c6437f78979d4b587966f0c11b08e333c9e"
    dp_addr = "0xdd3f50f8a6cafbe9b31a427582963f465e745af8"
    sp_addr = "0xd4e96ef8eee8678dbff4d535e033ed1a4f7605b7"
    mp_mgr = "0x7777777777777777777777777777777777777777"
    from_blk = 26_742_001
    to_blk = 26_744_000
    to_hash = "0x" + sha256_hex(b"w47-blk-26744000")
    evidence = [
        {
            "id": i,
            "stage": "probe",
            "method": "eth_call" if i in {4, 9} else "eth_getLogs",
            "status_code": 200,
            "request_sha256": sha256_hex(f"w47-tax-req-{i}".encode()),
            "response_sha256": sha256_hex(f"w47-tax-resp-{i}".encode()),
        }
        for i in range(1, 10)
    ]
    tot_eth = 11 * eth
    mega_eth = 12 * eth // 10
    nd_eth = 3 * eth // 10
    sw_eth = 2 * eth // 10
    ex_eth = 8 * eth
    dp_eth = 13 * eth // 10
    noarg_eth = mega_eth + nd_eth

    def _bps(n: int, d: int) -> int:
        return 0 if d == 0 else (n * 10_000) // d

    return {
        "schema": INFLOW_TAXONOMY_SCHEMA,
        "provenance": {
            "chain_id": 1,
            "rpc_url_redacted": "https://ethereum-rpc.publicnode.com",
            "rocket_storage_address": ROCKET_STORAGE_ADDRESS,
            "minipool_manager_address": mm_addr,
            "deposit_pool_address": dp_addr,
            "smoothing_pool_address": sp_addr,
            "megapool_manager_address": mp_mgr,
            "reth_address": RETH_TOKEN_ADDRESS,
            "multicall3_address": MULTICALL3_ADDRESS,
            "from_block": from_blk,
            "to_block": to_blk,
            "to_block_hash": to_hash,
            "to_block_timestamp": 1_795_200_000,
            "block_span": 2_000,
            "requests_used": 9,
            "rpc_cost_usd_micros": 0,
            "evidence_count": 9,
            "evidence_digest_sha256": sha256_hex(canonical_json(evidence)),
        },
        "summary": {
            "total_ether_deposited_events": 10,
            "total_unique_senders": 6,
            "total_deposited_eth_wei": str(tot_eth),
            "total_tokens_burned_events": 8,
            "total_burned_eth_wei": str(95 * eth // 10),
            "same_tx_burn_bundled_events": 6,
            "same_tx_burn_bundled_share_bps": _bps(6, 10),
            "same_block_burn_events": 7,
            "same_block_burn_share_bps": _bps(7, 10),
            "distribute_noarg_events": 7,
            "distribute_noarg_event_share_bps": _bps(7, 10),
            "distribute_noarg_eth_wei": str(noarg_eth),
            "distribute_noarg_eth_share_bps": _bps(noarg_eth, tot_eth),
            "dominant_event_source": "megapool",
            "dominant_eth_source": "minipool_full_exit",
        },
        "by_source_class": {
            "megapool": {
                "events_count": 6,
                "unique_senders": 2,
                "event_share_bps": _bps(6, 10),
                "total_eth_wei": str(mega_eth),
                "eth_share_bps": _bps(mega_eth, tot_eth),
                "same_tx_burn_bundled_count": 4,
                "same_tx_burn_share_bps": _bps(4, 6),
                "same_block_burn_count": 4,
                "max_event_eth_wei": str(25 * eth // 100),
            },
            "node_distributor": {
                "events_count": 1,
                "unique_senders": 1,
                "event_share_bps": _bps(1, 10),
                "total_eth_wei": str(nd_eth),
                "eth_share_bps": _bps(nd_eth, tot_eth),
                "same_tx_burn_bundled_count": 1,
                "same_tx_burn_share_bps": _bps(1, 1),
                "same_block_burn_count": 1,
                "max_event_eth_wei": str(nd_eth),
            },
            "minipool_rewards_sweep": {
                "events_count": 1,
                "unique_senders": 1,
                "event_share_bps": _bps(1, 10),
                "total_eth_wei": str(sw_eth),
                "eth_share_bps": _bps(sw_eth, tot_eth),
                "same_tx_burn_bundled_count": 0,
                "same_tx_burn_share_bps": 0,
                "same_block_burn_count": 0,
                "max_event_eth_wei": str(sw_eth),
            },
            "minipool_full_exit": {
                "events_count": 1,
                "unique_senders": 1,
                "event_share_bps": _bps(1, 10),
                "total_eth_wei": str(ex_eth),
                "eth_share_bps": _bps(ex_eth, tot_eth),
                "same_tx_burn_bundled_count": 1,
                "same_tx_burn_share_bps": _bps(1, 1),
                "same_block_burn_count": 1,
                "max_event_eth_wei": str(ex_eth),
            },
            "deposit_pool": {
                "events_count": 1,
                "unique_senders": 1,
                "event_share_bps": _bps(1, 10),
                "total_eth_wei": str(dp_eth),
                "eth_share_bps": _bps(dp_eth, tot_eth),
                "same_tx_burn_bundled_count": 0,
                "same_tx_burn_share_bps": 0,
                "same_block_burn_count": 1,
                "max_event_eth_wei": str(dp_eth),
            },
            "smoothing_pool": {
                "events_count": 0,
                "unique_senders": 0,
                "event_share_bps": 0,
                "total_eth_wei": "0",
                "eth_share_bps": 0,
                "same_tx_burn_bundled_count": 0,
                "same_tx_burn_share_bps": 0,
                "same_block_burn_count": 0,
                "max_event_eth_wei": "0",
            },
            "other": {
                "events_count": 0,
                "unique_senders": 0,
                "event_share_bps": 0,
                "total_eth_wei": "0",
                "eth_share_bps": 0,
                "same_tx_burn_bundled_count": 0,
                "same_tx_burn_share_bps": 0,
                "same_block_burn_count": 0,
                "max_event_eth_wei": "0",
            },
        },
        "top_senders": [
            {
                "address": "0x" + "44" * 20,
                "source_class": "minipool_full_exit",
                "events_count": 1,
                "total_eth_wei": str(ex_eth),
                "same_tx_burn_bundled_count": 1,
                "max_event_eth_wei": str(ex_eth),
            },
            {
                "address": dp_addr,
                "source_class": "deposit_pool",
                "events_count": 1,
                "total_eth_wei": str(dp_eth),
                "same_tx_burn_bundled_count": 0,
                "max_event_eth_wei": str(dp_eth),
            },
            {
                "address": "0x" + "11" * 20,
                "source_class": "megapool",
                "events_count": 4,
                "total_eth_wei": str(8 * eth // 10),
                "same_tx_burn_bundled_count": 3,
                "max_event_eth_wei": str(25 * eth // 100),
            },
            {
                "address": "0x" + "12" * 20,
                "source_class": "megapool",
                "events_count": 2,
                "total_eth_wei": str(4 * eth // 10),
                "same_tx_burn_bundled_count": 1,
                "max_event_eth_wei": str(2 * eth // 10),
            },
            {
                "address": "0x" + "22" * 20,
                "source_class": "node_distributor",
                "events_count": 1,
                "total_eth_wei": str(nd_eth),
                "same_tx_burn_bundled_count": 1,
                "max_event_eth_wei": str(nd_eth),
            },
            {
                "address": "0x" + "33" * 20,
                "source_class": "minipool_rewards_sweep",
                "events_count": 1,
                "total_eth_wei": str(sw_eth),
                "same_tx_burn_bundled_count": 0,
                "max_event_eth_wei": str(sw_eth),
            },
        ],
        "evidence": evidence,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def test_opportunity_radar_ingests_wave47_inflow_taxonomy_and_preserves_legacy_omission(
    tmp_path: Path,
) -> None:
    """Wave 47 14th optional sealed inflow taxonomy artifact embeds cleanly & stays optional."""
    body = _sample_wave47_inflow_taxonomy_body()
    raw_bytes = _seal_report(body)
    sealed = json.loads(raw_bytes)
    assert verify_inflow_taxonomy_probe_report(sealed)

    artifact_path = tmp_path / "inflow_taxonomy.json"
    artifact_path.write_bytes(raw_bytes)

    now_ms = 1_795_200_000_000
    out_with = tmp_path / "radar_with_inflow_taxonomy"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_with),
            "--now-ms",
            str(now_ms),
            "--bench-iters",
            "5",
            "--reth-inflow-taxonomy-json",
            str(artifact_path),
        ]
    )
    assert code == 0

    report = json.loads((out_with / "radar_report.json").read_bytes())
    manifest = json.loads((out_with / "evidence_manifest.json").read_bytes())
    assert manifest["reth_inflow_taxonomy_sha256"] == sealed["report_sha256"]
    it = report["reth_inflow_taxonomy"]
    assert it["available"] is True
    assert it["schema"] == INFLOW_TAXONOMY_SCHEMA
    assert it["report_sha256"] == sealed["report_sha256"]
    assert it["summary"]["total_ether_deposited_events"] == 10
    assert it["summary"]["distribute_noarg_events"] == 7
    assert it["summary"]["dominant_event_source"] == "megapool"
    assert it["summary"]["dominant_eth_source"] == "minipool_full_exit"
    assert it["execution_eligible"] is False
    assert it["release_permitted"] is False
    assert it["promotion_evaluated"] is False
    assert it["counts_toward_direct_5bps_gate"] is False

    # Omission backward compatibility: no reth_inflow_taxonomy key in report or manifest.
    out_without = tmp_path / "radar_without_inflow_taxonomy"
    code_omitted = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_without),
            "--now-ms",
            str(now_ms),
            "--bench-iters",
            "5",
        ]
    )
    assert code_omitted == 0
    rep_omitted = json.loads((out_without / "radar_report.json").read_bytes())
    man_omitted = json.loads((out_without / "evidence_manifest.json").read_bytes())
    assert "reth_inflow_taxonomy" not in rep_omitted
    assert "reth_inflow_taxonomy_sha256" not in man_omitted


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_direct_gate",
        "float_requests",
        "zero_megapool_mgr",
        "equal_dp_sp",
        "nonzero_rpc_cost",
        "bad_noarg_events",
        "bad_noarg_eth_share",
        "bad_dominant_event",
        "bad_dominant_eth",
        "bad_class_event_share",
        "bad_top_sender_order",
        "bad_evidence_digest",
    ],
)
def test_opportunity_radar_refuses_tampered_wave47_inflow_taxonomy(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    body = copy.deepcopy(_sample_wave47_inflow_taxonomy_body())
    artifact_path = tmp_path / f"bad_w47_it_{tamper_case}.json"

    if tamper_case == "float_requests":
        raw = _seal_report(body)
        artifact_path.write_bytes(raw.replace(b'"requests_used":9', b'"requests_used":9.5'))
    elif tamper_case == "bad_sha256":
        sealed = json.loads(_seal_report(body))
        sealed["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(sealed))
    else:
        if tamper_case == "bad_schema":
            body["schema"] = "oasis.reth-inflow-taxonomy-probe.v99"
        elif tamper_case == "unlock_execution_eligible":
            body["execution_eligible"] = True
        elif tamper_case == "unlock_direct_gate":
            body["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "zero_megapool_mgr":
            body["provenance"]["megapool_manager_address"] = ZERO_ADDRESS
        elif tamper_case == "equal_dp_sp":
            body["provenance"]["smoothing_pool_address"] = body["provenance"][
                "deposit_pool_address"
            ]
        elif tamper_case == "nonzero_rpc_cost":
            body["provenance"]["rpc_cost_usd_micros"] = 1
        elif tamper_case == "bad_noarg_events":
            body["summary"]["distribute_noarg_events"] = 5
        elif tamper_case == "bad_noarg_eth_share":
            body["summary"]["distribute_noarg_eth_share_bps"] = 9_999
        elif tamper_case == "bad_dominant_event":
            body["summary"]["dominant_event_source"] = "other"
        elif tamper_case == "bad_dominant_eth":
            body["summary"]["dominant_eth_source"] = "megapool"
        elif tamper_case == "bad_class_event_share":
            body["by_source_class"]["megapool"]["event_share_bps"] = 9_999
        elif tamper_case == "bad_top_sender_order":
            body["top_senders"][0], body["top_senders"][1] = (
                body["top_senders"][1],
                body["top_senders"][0],
            )
        elif tamper_case == "bad_evidence_digest":
            body["provenance"]["evidence_digest_sha256"] = "f" * 64
        elif tamper_case == "candidate_nonzero_exiting":
            body["candidates"][0]["exiting_validator_count"] = 1
        elif tamper_case == "exit_locked_count_mismatch":
            body["summary"]["megapools_exit_locked"] = 1
        elif tamper_case == "exit_locked_zero_exiting":
            body["exit_locked_megapools"][0]["exiting_validator_count"] = 0
        elif tamper_case == "exit_locked_bad_lock_reason":
            body["exit_locked_megapools"][0]["lock_reason"] = "other"
        elif tamper_case == "exit_locked_proto_sum_mismatch":
            body["summary"]["megapool_exit_locked_protocol_share_eth_wei"] = "1"
        elif tamper_case == "exit_locked_sort_order":
            body["exit_locked_megapools"].reverse()
        elif tamper_case == "exit_locked_addr_collision":
            body["exit_locked_megapools"][0]["address"] = body["candidates"][0]["address"]
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused_w47_it_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795200000000",
            "--bench-iters",
            "5",
            "--reth-inflow-taxonomy-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _sample_wave48_saturn_scan_body() -> dict[str, Any]:
    """Build an unsealed Wave 48 oasis.reth-saturn-inflow-scan.v1 report body."""
    eth = 10**18
    nm_addr = "0xcf2d76a7499d3acb5a22ce83c027651e8d76e250"
    mpf_addr = "0xd5bffeaa9f373b9c367132772faa0b88e3f0e38b"
    ndf_addr = "0xe228017f77b3e0785e794e4c0a8a6b935bb4037c"
    dp_addr = "0xce15294273cfb9d9b628f4d61636623decdf4fdc"
    block_hash = "0x" + sha256_hex(b"w48-saturn-blk-26744300")
    evidence = [
        {
            "id": i,
            "stage": "scan",
            "method": "eth_call" if i >= 4 else "eth_getBlockByNumber",
            "status_code": 200,
            "request_sha256": sha256_hex(f"w48-sat-req-{i}".encode()),
            "response_sha256": sha256_hex(f"w48-sat-resp-{i}".encode()),
        }
        for i in range(1, 11)
    ]
    mp1_proto = 500_000_000_000_000_000
    mp2_proto = 300_000_000_000_000_000
    nd1_proto = 310_000_000_000_000_000
    mp3_proto = 800_000_000_000_000
    lock1_proto = 6_000_000_000_000_000_000
    lock2_proto = 2_000_000_000_000_000_000

    def _be(proto: int, gas: int) -> str:
        return str((proto * 100) // (10_000 * gas))

    return {
        "schema": SATURN_SCAN_SCHEMA,
        "provenance": {
            "chain_id": 1,
            "rpc_url_redacted": "https://ethereum-rpc.publicnode.com",
            "rocket_storage_address": ROCKET_STORAGE_ADDRESS,
            "node_manager_address": nm_addr,
            "megapool_factory_address": mpf_addr,
            "node_distributor_factory_address": ndf_addr,
            "deposit_pool_address": dp_addr,
            "reth_address": RETH_TOKEN_ADDRESS,
            "multicall3_address": MULTICALL3_ADDRESS,
            "block_number": 26_744_300,
            "block_hash": block_hash,
            "block_timestamp": 1_795_300_000,
            "base_fee_per_gas_wei": "100000000",
            "scan_mode": "all",
            "skip_node_distributors": False,
            "megapool_gas_cost": SATURN_DEFAULT_MP_GAS,
            "node_distributor_gas_cost": SATURN_DEFAULT_ND_GAS,
            "requests_used": 10,
            "rpc_cost_usd_micros": 0,
            "evidence_count": 10,
            "evidence_digest_sha256": sha256_hex(canonical_json(evidence)),
        },
        "protocol_state": {
            "reth_total_collateral_wei": str(15 * eth),
            "reth_exchange_rate_wad": str(1_130_000_000_000_000_000),
            "deposit_pool_balance_wei": str(20 * eth),
            "deposit_pool_excess_wei": "0",
            "total_nodes_onchain": 4_177,
            "nodes_scanned": 4_177,
        },
        "summary": {
            "megapools_deployed": 120,
            "megapools_active_validators_total": 420,
            "megapools_with_balance": 10,
            "megapools_refund_only": 2,
            "megapools_distributable": 3,
            "megapool_distributable_eth_wei": str(1_201_000_000_000_000_000),
            "megapool_protocol_share_eth_wei": str(mp1_proto + mp2_proto + mp3_proto),
            "megapools_exit_locked": 2,
            "megapool_exit_locked_distributable_eth_wei": str(10_500_000_000_000_000_000),
            "megapool_exit_locked_protocol_share_eth_wei": str(lock1_proto + lock2_proto),
            "megapool_refund_balance_eth_wei": str(3_200_000_000_000_000_000),
            "node_distributors_initialised": 2_500,
            "node_distributors_with_balance": 5,
            "node_distributors_distributable": 1,
            "node_distributor_distributable_eth_wei": str(400_000_000_000_000_000),
            "node_distributor_protocol_share_eth_wei": str(nd1_proto),
            "total_distributable_candidates": 4,
            "total_protocol_share_eth_wei": str(mp1_proto + mp2_proto + mp3_proto + nd1_proto),
            "candidates_exceeding_100bps_breakeven": 3,
        },
        "candidates": [
            {
                "address": "0x0000000000000000000000000000000000002001",
                "node_address": "0x0000000000000000000000000000000000001001",
                "source_kind": "megapool",
                "eth_balance_wei": str(1_500_000_000_000_000_000),
                "distributable_balance_wei": str(800_000_000_000_000_000),
                "protocol_share_eth_wei": str(mp1_proto),
                "refund_value_wei": str(700_000_000_000_000_000),
                "active_validator_count": 185,
                "exiting_validator_count": 0,
                "debt_wei": str(10_000_000_000_000_000),
                "gas_cost": SATURN_DEFAULT_MP_GAS,
                "breakeven_base_fee_wei": _be(mp1_proto, SATURN_DEFAULT_MP_GAS),
                "allowlisted": True,
            },
            {
                "address": "0x0000000000000000000000000000000000002003",
                "node_address": "0x0000000000000000000000000000000000001003",
                "source_kind": "megapool",
                "eth_balance_wei": str(400_000_000_000_000_000),
                "distributable_balance_wei": str(400_000_000_000_000_000),
                "protocol_share_eth_wei": str(mp2_proto),
                "refund_value_wei": "0",
                "active_validator_count": 12,
                "exiting_validator_count": 0,
                "debt_wei": "0",
                "gas_cost": SATURN_DEFAULT_MP_GAS,
                "breakeven_base_fee_wei": _be(mp2_proto, SATURN_DEFAULT_MP_GAS),
                "allowlisted": True,
            },
            {
                "address": "0x0000000000000000000000000000000000003002",
                "node_address": "0x0000000000000000000000000000000000001002",
                "source_kind": "node_distributor",
                "eth_balance_wei": str(400_000_000_000_000_000),
                "distributable_balance_wei": str(400_000_000_000_000_000),
                "protocol_share_eth_wei": str(nd1_proto),
                "refund_value_wei": "0",
                "active_validator_count": 0,
                "exiting_validator_count": 0,
                "debt_wei": "0",
                "gas_cost": SATURN_DEFAULT_ND_GAS,
                "breakeven_base_fee_wei": _be(nd1_proto, SATURN_DEFAULT_ND_GAS),
                "allowlisted": True,
            },
            {
                "address": "0x0000000000000000000000000000000000002002",
                "node_address": "0x0000000000000000000000000000000000001002",
                "source_kind": "megapool",
                "eth_balance_wei": str(1_000_000_000_000_000),
                "distributable_balance_wei": str(1_000_000_000_000_000),
                "protocol_share_eth_wei": str(mp3_proto),
                "refund_value_wei": "0",
                "active_validator_count": 2,
                "exiting_validator_count": 0,
                "debt_wei": "0",
                "gas_cost": SATURN_DEFAULT_MP_GAS,
                "breakeven_base_fee_wei": _be(mp3_proto, SATURN_DEFAULT_MP_GAS),
                "allowlisted": True,
            },
        ],
        "exit_locked_megapools": [
            {
                "address": "0x000000000000000000000000000000000000200a",
                "node_address": "0x000000000000000000000000000000000000100a",
                "source_kind": "megapool",
                "eth_balance_wei": str(8_500_000_000_000_000_000),
                "distributable_balance_wei": str(8_000_000_000_000_000_000),
                "protocol_share_eth_wei": str(lock1_proto),
                "refund_value_wei": str(500_000_000_000_000_000),
                "active_validator_count": 120,
                "exiting_validator_count": 50,
                "debt_wei": str(20_000_000_000_000_000),
                "gas_cost": SATURN_DEFAULT_MP_GAS,
                "breakeven_base_fee_wei": _be(lock1_proto, SATURN_DEFAULT_MP_GAS),
                "lock_reason": "pending_validator_exit",
            },
            {
                "address": "0x0000000000000000000000000000000000002009",
                "node_address": "0x0000000000000000000000000000000000001009",
                "source_kind": "megapool",
                "eth_balance_wei": str(2_500_000_000_000_000_000),
                "distributable_balance_wei": str(2_500_000_000_000_000_000),
                "protocol_share_eth_wei": str(lock2_proto),
                "refund_value_wei": "0",
                "active_validator_count": 0,
                "exiting_validator_count": 8,
                "debt_wei": "0",
                "gas_cost": SATURN_DEFAULT_MP_GAS,
                "breakeven_base_fee_wei": _be(lock2_proto, SATURN_DEFAULT_MP_GAS),
                "lock_reason": "pending_validator_exit",
            },
        ],
        "evidence": evidence,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def test_opportunity_radar_ingests_wave48_saturn_scan_and_preserves_legacy_omission(
    tmp_path: Path,
) -> None:
    """Wave 48 15th optional sealed Saturn-1 scan artifact embeds cleanly & stays optional."""
    body = _sample_wave48_saturn_scan_body()
    raw_bytes = _seal_report(body)
    sealed = json.loads(raw_bytes)
    assert verify_saturn_inflow_scan_report(sealed)

    artifact_path = tmp_path / "saturn_scan.json"
    artifact_path.write_bytes(raw_bytes)

    now_ms = 1_795_300_000_000
    out_with = tmp_path / "radar_with_saturn_scan"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_with),
            "--now-ms",
            str(now_ms),
            "--bench-iters",
            "5",
            "--reth-saturn-scan-json",
            str(artifact_path),
        ]
    )
    assert code == 0

    report = json.loads((out_with / "radar_report.json").read_bytes())
    manifest = json.loads((out_with / "evidence_manifest.json").read_bytes())
    assert manifest["reth_saturn_scan_sha256"] == sealed["report_sha256"]
    sat = report["reth_saturn_scan"]
    assert sat["available"] is True
    assert sat["schema"] == SATURN_SCAN_SCHEMA
    assert sat["report_sha256"] == sealed["report_sha256"]
    assert sat["protocol_state"]["nodes_scanned"] == 4_177
    assert sat["summary"]["megapools_distributable"] == 3
    assert sat["summary"]["megapools_exit_locked"] == 2
    assert sat["summary"]["megapool_exit_locked_protocol_share_eth_wei"] == str(
        8_000_000_000_000_000_000
    )
    assert len(sat["exit_locked_megapools"]) == 2
    assert sat["exit_locked_megapools"][0]["exiting_validator_count"] == 50
    assert sat["summary"]["node_distributors_distributable"] == 1
    assert sat["summary"]["total_distributable_candidates"] == 4
    assert sat["summary"]["candidates_exceeding_100bps_breakeven"] == 3
    assert sat["execution_eligible"] is False
    assert sat["release_permitted"] is False
    assert sat["promotion_evaluated"] is False
    assert sat["counts_toward_direct_5bps_gate"] is False

    # Legacy omission compatibility: no reth_saturn_scan key in report or manifest.
    out_without = tmp_path / "radar_without_saturn_scan"
    code_omitted = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_without),
            "--now-ms",
            str(now_ms),
            "--bench-iters",
            "5",
        ]
    )
    assert code_omitted == 0
    rep_omitted = json.loads((out_without / "radar_report.json").read_bytes())
    man_omitted = json.loads((out_without / "evidence_manifest.json").read_bytes())
    assert "reth_saturn_scan" not in rep_omitted
    assert "reth_saturn_scan_sha256" not in man_omitted


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_direct_gate",
        "float_requests",
        "zero_megapool_factory",
        "colliding_registry_addrs",
        "nonzero_rpc_cost",
        "nodes_scanned_gt_total",
        "bad_total_candidates",
        "bad_total_protocol_share",
        "bad_breakeven_count",
        "bad_candidate_breakeven",
        "bad_candidate_gas_cost",
        "bad_candidate_sort_order",
        "nd_nonzero_refund",
        "bad_evidence_digest",
        "candidate_nonzero_exiting",
        "exit_locked_count_mismatch",
        "exit_locked_zero_exiting",
        "exit_locked_bad_lock_reason",
        "exit_locked_proto_sum_mismatch",
        "exit_locked_sort_order",
        "exit_locked_addr_collision",
    ],
)
def test_opportunity_radar_refuses_tampered_wave48_saturn_scan(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    body = copy.deepcopy(_sample_wave48_saturn_scan_body())
    artifact_path = tmp_path / f"bad_w48_sat_{tamper_case}.json"

    if tamper_case == "float_requests":
        raw = _seal_report(body)
        artifact_path.write_bytes(raw.replace(b'"requests_used":10', b'"requests_used":10.5'))
    elif tamper_case == "bad_sha256":
        sealed = json.loads(_seal_report(body))
        sealed["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(sealed))
    else:
        if tamper_case == "bad_schema":
            body["schema"] = "oasis.reth-saturn-inflow-scan.v99"
        elif tamper_case == "unlock_execution_eligible":
            body["execution_eligible"] = True
        elif tamper_case == "unlock_direct_gate":
            body["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "zero_megapool_factory":
            body["provenance"]["megapool_factory_address"] = ZERO_ADDRESS
        elif tamper_case == "colliding_registry_addrs":
            body["provenance"]["deposit_pool_address"] = body["provenance"]["node_manager_address"]
        elif tamper_case == "nonzero_rpc_cost":
            body["provenance"]["rpc_cost_usd_micros"] = 1
        elif tamper_case == "nodes_scanned_gt_total":
            body["protocol_state"]["nodes_scanned"] = 4_178
        elif tamper_case == "bad_total_candidates":
            body["summary"]["total_distributable_candidates"] = 5
        elif tamper_case == "bad_total_protocol_share":
            body["summary"]["total_protocol_share_eth_wei"] = "1"
        elif tamper_case == "bad_breakeven_count":
            body["summary"]["candidates_exceeding_100bps_breakeven"] = 4
        elif tamper_case == "bad_candidate_breakeven":
            body["candidates"][0]["breakeven_base_fee_wei"] = "1"
        elif tamper_case == "bad_candidate_gas_cost":
            body["candidates"][0]["gas_cost"] = 55_000
        elif tamper_case == "bad_candidate_sort_order":
            body["candidates"][0], body["candidates"][1] = (
                body["candidates"][1],
                body["candidates"][0],
            )
        elif tamper_case == "nd_nonzero_refund":
            body["candidates"][2]["refund_value_wei"] = "1"
        elif tamper_case == "bad_evidence_digest":
            body["provenance"]["evidence_digest_sha256"] = "f" * 64
        elif tamper_case == "candidate_nonzero_exiting":
            body["candidates"][0]["exiting_validator_count"] = 1
        elif tamper_case == "exit_locked_count_mismatch":
            body["summary"]["megapools_exit_locked"] = 1
        elif tamper_case == "exit_locked_zero_exiting":
            body["exit_locked_megapools"][0]["exiting_validator_count"] = 0
        elif tamper_case == "exit_locked_bad_lock_reason":
            body["exit_locked_megapools"][0]["lock_reason"] = "other"
        elif tamper_case == "exit_locked_proto_sum_mismatch":
            body["summary"]["megapool_exit_locked_protocol_share_eth_wei"] = "1"
        elif tamper_case == "exit_locked_sort_order":
            body["exit_locked_megapools"].reverse()
        elif tamper_case == "exit_locked_addr_collision":
            body["exit_locked_megapools"][0]["address"] = body["candidates"][0]["address"]
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused_w48_sat_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795300000000",
            "--bench-iters",
            "5",
            "--reth-saturn-scan-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _sample_wave49_whale_exit_split_report() -> dict[str, Any]:
    """Build a real verified Wave 48 oasis.reth-whale-exit-split-analysis.v1 report."""
    cl_probe: dict[str, Any] = {
        "schema": CL_PROBE_SCHEMA,
        "chain_id": 1,
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "fault": None,
        "block": {
            "block_number": 26_744_162,
            "block_hash": "0x" + "14" * 32,
            "parent_hash": "0x" + "cd" * 32,
            "base_fee_wei": "180903106",
            "timestamp": 1_798_133_015,
        },
        "exchange_rate_wad": "1178845000000000000",
        "pools": [
            {
                "address": "0x553e9c493678d8606d6a5ba284643db2110df823",
                "effective_cost_wad": "1170225758251795544",
                "fee_pips": 100,
                "liquidity": "207231076146990996711",
                "orientation": "reth_weth",
                "spot_rate_wad": "1170108735675970363",
                "sqrt_price_x96": "85702342881059841580779280873",
                "status": "ok",
                "tick": 1571,
                "tick_spacing": 1,
                "usable": True,
                "venue": "univ3_100",
            },
            {
                "address": "0x00000000000014aa86c5d3c41765bb24e11bd701",
                "effective_cost_wad": "1171956018363864356",
                "fee_u64": "9223372036854775",
                "fixed_sqrt_ratio_x128": "314407131969620132676481290300135833600",
                "liquidity": "2998579885061731080014",
                "orientation": "eth_reth",
                "pool_id": "0x964a1828ae0e55c939c302b3647a65d77f93f950f14723c0ddbc9e7479758116",
                "spot_rate_wad": "1171370040354682423",
                "sqrt_ratio_raw": "38107944355029531064202071734",
                "status": "ok",
                "tick": -158175,
                "tick_spacing": 1000,
                "usable": True,
                "venue": "ekubo_eth_reth_964a1828",
            },
        ],
        "tick_deltas_by_venue": {
            "ekubo_eth_reth_964a1828": [
                {"tick": -165000, "liquidity_net": "663471091074101103983"},
                {"tick": -164000, "liquidity_net": "1231518171624183143352"},
                {"tick": -162000, "liquidity_net": "107122770778636906343"},
            ],
            "univ3_100": [
                {"tick": 1572, "liquidity_net": "-207230842049758324360"},
                {"tick": 1604, "liquidity_net": "467414764884382081086822"},
                {"tick": 1609, "liquidity_net": "-467414764884382081086822"},
            ],
        },
    }
    cl_probe["report_sha256"] = compute_probe_report_sha256(cl_probe)
    report = analyze_whale_exit_splits(
        cl_probe=cl_probe,
        exit_deposits_eth_wei=[24_004_459_000_000_000_000, 24_000_000_000_000_000_000],
        base_fees_wei=(50_000_000, 500_000_000),
        inventory_caps_reth_wei=(1_230_000_000_000_000_000, 25 * 10**18),
    )
    assert verify_whale_exit_split_report(report)
    return report


def _sample_wave49_saturn_exit_unlocks_body() -> dict[str, Any]:
    """Build an unsealed Wave 49 oasis.reth-saturn-exit-unlock-probe.v1 report body."""
    eth = 10**18
    mp_gas = SATURN_DEFAULT_MP_GAS
    blk = 26_748_000
    base_blk = 26_747_000
    blk_hash = "0x" + sha256_hex(b"w49-unlock-blk-26748000")
    base_hash = "0x" + sha256_hex(b"w49-base-blk-26747000")
    base_sha = sha256_hex(b"w49-base-saturn-scan")
    evidence = [
        {
            "id": i,
            "stage": "probe",
            "method": "eth_call" if i >= 4 else "eth_getBlockByNumber",
            "status_code": 200,
            "request_sha256": sha256_hex(f"w49-unlk-req-{i}".encode()),
            "response_sha256": sha256_hex(f"w49-unlk-resp-{i}".encode()),
        }
        for i in range(1, 7)
    ]
    pk1 = "0x" + "ab" * 48
    pk2 = "0x" + "cd" * 48
    mp_call = "0x0000000000000000000000000000000000002003"
    mp_lock = "0x0000000000000000000000000000000000002001"
    mp_swept = "0x0000000000000000000000000000000000002004"

    def _be(proto: int) -> str:
        return str((proto * 100) // (10_000 * mp_gas))

    return {
        "schema": SATURN_EXIT_UNLOCKS_SCHEMA,
        "provenance": {
            "chain_id": 1,
            "rpc_url_redacted": "https://ethereum-rpc.publicnode.com",
            "reth_address": RETH_TOKEN_ADDRESS,
            "multicall3_address": MULTICALL3_ADDRESS,
            "block_number": blk,
            "block_hash": blk_hash,
            "block_timestamp": 1_795_400_000,
            "base_fee_per_gas_wei": "100000000",
            "baseline_scan_schema": SATURN_SCAN_SCHEMA,
            "baseline_scan_sha256": base_sha,
            "baseline_block_number": base_blk,
            "baseline_block_hash": base_hash,
            "log_from_block": base_blk + 1,
            "log_to_block": blk,
            "log_scan_blocks": 1_000,
            "megapool_gas_cost": mp_gas,
            "validator_batch_size": 128,
            "max_pubkeys_per_megapool": 64,
            "requests_used": 6,
            "rpc_cost_usd_micros": 0,
            "evidence_count": 6,
            "evidence_digest_sha256": sha256_hex(canonical_json(evidence)),
        },
        "summary": {
            "watched_count": 3,
            "still_exit_locked_count": 1,
            "unlocked_callable_count": 1,
            "unlocked_swept_count": 1,
            "total_exiting_validators": 2,
            "total_pubkeys_captured": 2,
            "total_locked_distributable_eth_wei": str(7 * eth),
            "total_locked_protocol_share_eth_wei": str(6 * eth),
            "total_callable_protocol_share_eth_wei": str(43 * eth // 10),
            "total_protocol_share_delta_wei": str(-17 * eth // 10),
            "unlock_deposit_events_observed": 1,
            "unlock_same_tx_bundled_burns_observed": 1,
        },
        "watched_megapools": [
            {
                "address": mp_call,
                "node_address": "0x0000000000000000000000000000000000001003",
                "eth_balance_wei": str(55 * eth // 10),
                "distributable_balance_wei": str(55 * eth // 10),
                "protocol_share_eth_wei": str(43 * eth // 10),
                "refund_value_wei": "0",
                "active_validator_count": 3,
                "validator_count": 3,
                "exiting_validator_count": 0,
                "locked_validator_count": 0,
                "debt_wei": "0",
                "gas_cost": mp_gas,
                "breakeven_base_fee_wei": _be(43 * eth // 10),
                "status": "unlocked_callable",
                "unlocked_since_baseline": True,
                "baseline_exiting_validator_count": 2,
                "baseline_pending_rewards_wei": str(5 * eth),
                "baseline_protocol_share_eth_wei": str(4 * eth),
                "blocks_elapsed": 1_000,
                "pending_rewards_delta_wei": str(5 * eth // 10),
                "protocol_share_delta_wei": str(3 * eth // 10),
                "exiting_validator_count_delta": -2,
                "protocol_share_per_1000_blocks_wei": str(3 * eth // 10),
                "exiting_validators": [],
            },
            {
                "address": mp_lock,
                "node_address": "0x0000000000000000000000000000000000001001",
                "eth_balance_wei": str(8 * eth),
                "distributable_balance_wei": str(7 * eth),
                "protocol_share_eth_wei": str(6 * eth),
                "refund_value_wei": str(1 * eth),
                "active_validator_count": 2,
                "validator_count": 4,
                "exiting_validator_count": 2,
                "locked_validator_count": 0,
                "debt_wei": "0",
                "gas_cost": mp_gas,
                "breakeven_base_fee_wei": _be(6 * eth),
                "status": "exit_locked",
                "unlocked_since_baseline": False,
                "baseline_exiting_validator_count": 3,
                "baseline_pending_rewards_wei": str(6 * eth),
                "baseline_protocol_share_eth_wei": str(5 * eth),
                "blocks_elapsed": 1_000,
                "pending_rewards_delta_wei": str(1 * eth),
                "protocol_share_delta_wei": str(1 * eth),
                "exiting_validator_count_delta": -1,
                "protocol_share_per_1000_blocks_wei": str(1 * eth),
                "exiting_validators": [
                    {
                        "validator_id": 1,
                        "pubkey_hex": pk1,
                        "exiting": True,
                        "locked": False,
                        "exit_balance": "32000000000",
                        "withdrawable_epoch": "410000",
                    },
                    {
                        "validator_id": 3,
                        "pubkey_hex": pk2,
                        "exiting": True,
                        "locked": False,
                        "exit_balance": "32000000000",
                        "withdrawable_epoch": "410050",
                    },
                ],
            },
            {
                "address": mp_swept,
                "node_address": "0x0000000000000000000000000000000000001004",
                "eth_balance_wei": "0",
                "distributable_balance_wei": "0",
                "protocol_share_eth_wei": "0",
                "refund_value_wei": "0",
                "active_validator_count": 2,
                "validator_count": 2,
                "exiting_validator_count": 0,
                "locked_validator_count": 0,
                "debt_wei": "0",
                "gas_cost": mp_gas,
                "breakeven_base_fee_wei": "0",
                "status": "unlocked_swept",
                "unlocked_since_baseline": True,
                "baseline_exiting_validator_count": 1,
                "baseline_pending_rewards_wei": str(4 * eth),
                "baseline_protocol_share_eth_wei": str(3 * eth),
                "blocks_elapsed": 1_000,
                "pending_rewards_delta_wei": str(-4 * eth),
                "protocol_share_delta_wei": str(-3 * eth),
                "exiting_validator_count_delta": -1,
                "protocol_share_per_1000_blocks_wei": str(-3 * eth),
                "exiting_validators": [],
            },
        ],
        "unlock_events": [
            {
                "block_number": base_blk + 500,
                "log_index": 7,
                "tx_hash": "0x" + "77" * 32,
                "megapool_address": mp_swept,
                "eth_deposited_wei": str(3 * eth),
                "same_tx_burn_bundled": True,
            }
        ],
        "evidence": evidence,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def test_opportunity_radar_ingests_wave49_16th_and_17th_artifacts_and_preserves_legacy_omission(
    tmp_path: Path,
) -> None:
    """Wave 49 16th (whale split) & 17th (exit unlocks) sealed artifacts embed cleanly."""
    wes_sealed = _sample_wave49_whale_exit_split_report()
    wes_path = tmp_path / "whale_exit_split.json"
    wes_path.write_bytes(canonical_json(wes_sealed) + b"\n")

    seu_raw = _seal_report(_sample_wave49_saturn_exit_unlocks_body())
    seu_sealed = json.loads(seu_raw)
    assert verify_saturn_exit_unlock_report(seu_sealed)
    seu_path = tmp_path / "saturn_exit_unlocks.json"
    seu_path.write_bytes(seu_raw)

    now_ms = 1_795_400_000_000
    out_with = tmp_path / "radar_with_w49"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_with),
            "--now-ms",
            str(now_ms),
            "--bench-iters",
            "5",
            "--reth-whale-exit-split-json",
            str(wes_path),
            "--reth-saturn-exit-unlocks-json",
            str(seu_path),
        ]
    )
    assert code == 0

    report = json.loads((out_with / "radar_report.json").read_bytes())
    manifest = json.loads((out_with / "evidence_manifest.json").read_bytes())
    assert manifest["reth_whale_exit_split_sha256"] == wes_sealed["report_sha256"]
    assert manifest["reth_saturn_exit_unlocks_sha256"] == seu_sealed["report_sha256"]

    wes = report["reth_whale_exit_split"]
    assert wes["available"] is True
    assert wes["schema"] == WHALE_EXIT_SPLIT_SCHEMA
    assert wes["report_sha256"] == wes_sealed["report_sha256"]
    assert wes["summary"]["events_modeled"] == 2
    assert wes["summary"]["total_regime_cells"] == 4
    assert wes["summary"]["wsteth_two_hop_enabled"] is False
    assert wes["execution_eligible"] is False
    assert wes["release_permitted"] is False
    assert wes["promotion_evaluated"] is False
    assert wes["counts_toward_direct_5bps_gate"] is False

    seu = report["reth_saturn_exit_unlocks"]
    assert seu["available"] is True
    assert seu["schema"] == SATURN_EXIT_UNLOCKS_SCHEMA
    assert seu["report_sha256"] == seu_sealed["report_sha256"]
    assert seu["summary"]["watched_count"] == 3
    assert seu["summary"]["still_exit_locked_count"] == 1
    assert seu["summary"]["unlocked_callable_count"] == 1
    assert seu["summary"]["unlocked_swept_count"] == 1
    assert seu["summary"]["total_exiting_validators"] == 2
    assert seu["summary"]["total_pubkeys_captured"] == 2
    assert seu["summary"]["unlock_deposit_events_observed"] == 1
    assert seu["top_imminent_unlock"]["status"] == "unlocked_callable"
    assert seu["top_imminent_unlock"]["address"] == "0x0000000000000000000000000000000000002003"
    assert seu["execution_eligible"] is False
    assert seu["release_permitted"] is False
    assert seu["promotion_evaluated"] is False
    assert seu["counts_toward_direct_5bps_gate"] is False

    # Omission backward compatibility.
    out_without = tmp_path / "radar_without_w49"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_without),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
            ]
        )
        == 0
    )
    rep_omitted = json.loads((out_without / "radar_report.json").read_bytes())
    man_omitted = json.loads((out_without / "evidence_manifest.json").read_bytes())
    assert "reth_whale_exit_split" not in rep_omitted
    assert "reth_whale_exit_split_sha256" not in man_omitted
    assert "reth_saturn_exit_unlocks" not in rep_omitted
    assert "reth_saturn_exit_unlocks_sha256" not in man_omitted


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_direct_gate",
        "nonzero_rpc_cost",
        "float_events",
        "bad_events_modeled",
        "bad_split_beats_cells",
    ],
)
def test_opportunity_radar_refuses_tampered_wave49_whale_exit_split(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    sealed = copy.deepcopy(_sample_wave49_whale_exit_split_report())
    artifact_path = tmp_path / f"bad_w49_wes_{tamper_case}.json"
    if tamper_case == "float_events":
        raw = canonical_json(sealed)
        artifact_path.write_bytes(raw.replace(b'"events_modeled":2', b'"events_modeled":2.5'))
    elif tamper_case == "bad_sha256":
        sealed["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(sealed))
    else:
        body = {k: v for k, v in sealed.items() if k != "report_sha256"}
        if tamper_case == "bad_schema":
            body["schema"] = "oasis.reth-whale-exit-split-analysis.v99"
        elif tamper_case == "unlock_execution_eligible":
            body["execution_eligible"] = True
        elif tamper_case == "unlock_direct_gate":
            body["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "nonzero_rpc_cost":
            body["rpc_cost_usd_micros"] = 1
        elif tamper_case == "bad_events_modeled":
            body["summary"]["events_modeled"] = 3
        elif tamper_case == "bad_split_beats_cells":
            body["summary"]["optimal_inventory_cap_inflection_point"][
                "multivenue_split_beats_single_cells"
            ] = 99
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused_w49_wes_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795400000000",
            "--bench-iters",
            "5",
            "--reth-whale-exit-split-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_direct_gate",
        "float_requests",
        "nonzero_rpc_cost",
        "bad_evidence_digest",
        "bad_sort_order",
        "bad_velocity",
        "bad_pubkey",
        "bad_summary_delta",
        "bad_unlock_event_mp",
    ],
)
def test_opportunity_radar_refuses_tampered_wave49_saturn_exit_unlocks(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    body = copy.deepcopy(_sample_wave49_saturn_exit_unlocks_body())
    artifact_path = tmp_path / f"bad_w49_seu_{tamper_case}.json"
    if tamper_case == "float_requests":
        raw = _seal_report(body)
        artifact_path.write_bytes(raw.replace(b'"requests_used":6', b'"requests_used":6.5'))
    elif tamper_case == "bad_sha256":
        sealed = json.loads(_seal_report(body))
        sealed["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(sealed))
    else:
        if tamper_case == "bad_schema":
            body["schema"] = "oasis.reth-saturn-exit-unlock-probe.v99"
        elif tamper_case == "unlock_execution_eligible":
            body["execution_eligible"] = True
        elif tamper_case == "unlock_direct_gate":
            body["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "nonzero_rpc_cost":
            body["provenance"]["rpc_cost_usd_micros"] = 1
        elif tamper_case == "bad_evidence_digest":
            body["provenance"]["evidence_digest_sha256"] = "f" * 64
        elif tamper_case == "bad_sort_order":
            body["watched_megapools"].reverse()
        elif tamper_case == "bad_velocity":
            body["watched_megapools"][0]["protocol_share_per_1000_blocks_wei"] = "1"
        elif tamper_case == "bad_pubkey":
            body["watched_megapools"][1]["exiting_validators"][0]["pubkey_hex"] = "0x" + "0" * 96
        elif tamper_case == "bad_summary_delta":
            body["summary"]["total_protocol_share_delta_wei"] = "0"
        elif tamper_case == "bad_unlock_event_mp":
            body["unlock_events"][0]["megapool_address"] = (
                "0x0000000000000000000000000000000000009999"
            )
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused_w49_seu_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795400000000",
            "--bench-iters",
            "5",
            "--reth-saturn-exit-unlocks-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _sample_wave50_whale_osaka_drill_body() -> dict[str, Any]:
    """Build an unsealed Wave 49/50 oasis.reth-whale-exit-osaka-drill.v1 report body."""
    eth = 10**18
    wad = 10**18
    rate = 1_178_845_000_000_000_000
    before = 5 * eth // 10
    whale_dep = 24_004_459_450_665_000_000
    after = before + whale_dep
    max_burn = (after * wad) // rate
    exec_bf = 200_000_000
    base_fees = [50_000_000, 200_000_000, 1_000_000_000]
    refill_bps = 5
    bribe_share_bps = 9_000

    def _atomic_rec(
        name: str,
        path_name: str,
        gas: int,
        cd: int,
        burn_w: int,
        owed_w: int,
        idx: int,
    ) -> dict[str, Any]:
        red_w = (burn_w * rate) // wad
        gross_w = red_w - owed_w
        tx_fee = gas * exec_bf
        return {
            "strategy": name,
            "kind": "atomic",
            "path": path_name,
            "executed_on_fork": True,
            "passed": True,
            "status": 1,
            "tx_hash": "0x" + sha256_hex(f"w50-osaka-tx-{idx}".encode()),
            "gas_used": gas,
            "calldata_bytes": cd,
            "access_list_entries": 4,
            "tx_gas_fee_wei": str(tx_fee),
            "capital_deployed_reth_wei": "0",
            "reth_burned_wei": str(burn_w),
            "eth_redeemed_wei": str(red_w),
            "eth_owed_wei": str(owed_w),
            "gross_profit_wei": str(gross_w),
            "net_profit_at_execution_wei": str(gross_w - tx_fee),
            "zero_wei_residuals": True,
            "single_burn_verified": True,
            "tokens_burned_event_count": 1,
            "residuals_wei": {"reth": "0", "weth": "0", "wsteth": "0"},
            "zero_inventory_start": True,
            "executor_reth_after_wei": "0",
            "executor_weth_after_wei": "0",
            "executor_wsteth_after_wei": "0",
        }

    def _inv_rec(
        name: str,
        gas: int,
        burn_w: int,
        repl_cost_w: int,
        idx: int,
    ) -> dict[str, Any]:
        red_w = (burn_w * rate) // wad
        tx_fee = gas * exec_bf
        metrics = compute_inventory_replacement_metrics(
            eth_redeemed_wei=red_w,
            best_atomic_replacement_eth_cost_wei=repl_cost_w,
            refill_cost_bps=refill_bps,
            gas_cost_wei=tx_fee,
        )
        return {
            "strategy": name,
            "kind": "inventory",
            "path": "raw_fallback",
            "executed_on_fork": True,
            "passed": True,
            "status": 1,
            "tx_hash": "0x" + sha256_hex(f"w50-osaka-tx-{idx}".encode()),
            "gas_used": gas,
            "calldata_bytes": 33,
            "access_list_entries": 2,
            "tx_gas_fee_wei": str(tx_fee),
            "capital_deployed_reth_wei": str(burn_w),
            "reth_burned_wei": str(burn_w),
            "eth_redeemed_wei": str(red_w),
            "best_atomic_replacement_eth_cost_wei": str(repl_cost_w),
            "raw_net_profit_at_execution_wei": str(metrics["raw_net_profit_wei"]),
            "replacement_gross_spread_wei": str(metrics["replacement_gross_spread_wei"]),
            "refill_surcharge_wei": str(metrics["refill_surcharge_wei"]),
            "replacement_adjusted_net_profit_0bps_at_execution_wei": str(
                metrics["replacement_adjusted_net_profit_0bps_wei"]
            ),
            "replacement_adjusted_net_profit_at_execution_wei": str(
                metrics["replacement_adjusted_net_profit_wei"]
            ),
            "zero_wei_residuals": True,
            "single_burn_verified": True,
            "tokens_burned_event_count": 1,
            "residuals_wei": {"reth": "0", "weth": "0"},
            "dust_sentinel_preserved": True,
        }

    ek_burn = 8 * eth
    th_burn = 6 * eth
    tri_burn = 18 * eth
    light_burn = 1_230_000_000_000_000_000
    full_burn = max_burn

    strategies: dict[str, dict[str, Any]] = {
        "atomic_ekubo_single_0d": _atomic_rec(
            "atomic_ekubo_single_0d",
            "executeAtomicBurnEkuboPacked",
            175_000,
            100,
            ek_burn,
            (ek_burn * rate) // wad - 30 * 10**15,
            1,
        ),
        "atomic_wsteth_two_hop_0d": _atomic_rec(
            "atomic_wsteth_two_hop_0d",
            "executeAtomicBurnWstethTwoHopPacked",
            260_000,
            164,
            th_burn,
            (th_burn * rate) // wad - 25 * 10**15,
            2,
        ),
        "atomic_tri_split_0d": _atomic_rec(
            "atomic_tri_split_0d",
            "executeAtomicBurnTriSplit",
            345_000,
            516,
            tri_burn,
            (tri_burn * rate) // wad - 85 * 10**15,
            3,
        ),
        "inventory_light_1_23_reth_0d": _inv_rec(
            "inventory_light_1_23_reth_0d",
            98_000,
            light_burn,
            (light_burn * rate) // wad - 9 * 10**15,
            4,
        ),
        "inventory_full_whale_0d": _inv_rec(
            "inventory_full_whale_0d",
            98_500,
            full_burn,
            (full_burn * rate) // wad - 75 * 10**15,
            5,
        ),
    }
    table = compute_multi_base_fee_comparison(
        strategies=strategies,
        base_fees_wei=base_fees,
        bribe_share_bps=bribe_share_bps,
        inventory_refill_cost_bps=refill_bps,
    )
    tri_beats_ek = all(int(row["tri_split_vs_ekubo_single_net_delta_wei"]) > 0 for row in table)
    tri_beats_lt = all(int(row["tri_split_vs_inventory_light_net_delta_wei"]) > 0 for row in table)

    return {
        "schema": WHALE_OSAKA_DRILL_SCHEMA,
        "generated_at_utc": "2026-12-31T03:00:00Z",
        "disclaimer": "Synthetic loopback Osaka Anvil drill (shadow-only, zero authority).",
        "real_state_only": False,
        "synthetic_whale_exit_deposit_wei": str(whale_dep),
        "raw_signed_tx_redacted": True,
        "all_strategies_passed": True,
        "all_invariants_passed": True,
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
        "fork_provenance": {
            "anvil_backend": "local",
            "hardfork": "osaka",
            "fork_url_redacted": "https://eth.drpc.org",
            "chain_id": 1,
            "fork_block_number": 26_715_160,
            "fork_block_hash": "0x" + sha256_hex(b"w50-fork-blk"),
            "fork_block_timestamp": 1_795_400_000,
            "fork_base_fee_wei": str(exec_bf),
            "state_block_number": 26_715_161,
            "state_block_hash": "0x" + sha256_hex(b"w50-state-blk"),
            "state_timestamp": 1_795_400_012,
            "execution_base_fee_wei": str(exec_bf),
            "reth_address": RETH_TOKEN_ADDRESS,
            "reth_code_sha256": sha256_hex(b"code-reth"),
            "ekubo_core_address": "0x00000000000014aa86c5d3c41765bb24e11bd701",
            "ekubo_code_sha256": sha256_hex(b"code-ekubo"),
            "univ4_pool_manager_address": "0x000000000004444c5dc75cb358380d2e3de08a90",
            "univ4_code_sha256": sha256_hex(b"code-univ4"),
            "univ3_pool_address": "0x553e9c493678d8606d6a5ba284643db2110df823",
            "univ3_code_sha256": sha256_hex(b"code-univ3"),
            "weth_address": "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",
            "weth_code_sha256": sha256_hex(b"code-weth"),
            "wsteth_address": "0x7f39c581f595b53c5cb19bd0b3f8da6c935e2ca0",
            "wsteth_code_sha256": sha256_hex(b"code-wsteth"),
            "atomic_executor_address": "0x000000000000000000000000000000000000a001",
            "inventory_executor_address": "0x000000000000000000000000000000000000a002",
            "inventory_reth_donor_address": "0x000000000000000000000000000000000000a003",
            "inventory_funding_reth_wei": str(full_burn),
            "inventory_min_dust_sentinel_wei": 1,
            "reth_eth_balance_before_injection_wei": str(before),
            "synthetic_whale_exit_deposit_wei": str(whale_dep),
            "reth_eth_balance_after_injection_wei": str(after),
            "exchange_rate_wad": str(rate),
            "exchange_rate_source": "reth_getExchangeRate",
            "max_burnable_reth_wei": str(max_burn),
            "light_inventory_cap_reth_wei": str(light_burn),
            "full_inventory_cap_reth_wei": str(25 * eth),
            "inventory_refill_cost_bps": refill_bps,
            "bribe_wei": "100000000000000",
            "bribe_share_bps": bribe_share_bps,
            "base_fees_wei": [str(bf) for bf in base_fees],
            "tri_split_shares_bps_override": None,
            "sizing_grid_steps": 20,
        },
        "sizing_quotes": {
            "atomic_ekubo_single_0d": {"feasible": True},
            "atomic_wsteth_two_hop_0d": {"feasible": True},
            "atomic_tri_split_0d": {"feasible": True},
            "inventory_light_replacement": {"feasible": True},
            "inventory_full_whale_replacement": {"feasible": True},
        },
        "strategies": strategies,
        "multi_base_fee_comparison": table,
        "summary": {
            "all_strategies_passed": True,
            "all_invariants_passed": True,
            "strategies_executed_count": 5,
            "strategies_passed_count": 5,
            "all_zero_wei_residuals": True,
            "all_single_tokens_burned_verified": True,
            "tri_split_active_entrypoint": "executeAtomicBurnTriSplit",
            "tri_split_active_venues": ["ekubo", "univ4", "univ3"],
            "tri_split_beats_ekubo_single_all_base_fees": tri_beats_ek,
            "tri_split_beats_inventory_light_all_base_fees": tri_beats_lt,
            "gas_used_by_strategy": {k: int(v["gas_used"]) for k, v in strategies.items()},
            "calldata_bytes_by_strategy": {
                k: int(v["calldata_bytes"]) for k, v in strategies.items()
            },
            "reth_burned_wei_by_strategy": {
                k: str(v["reth_burned_wei"]) for k, v in strategies.items()
            },
            "capital_deployed_reth_wei_by_strategy": {
                k: str(v["capital_deployed_reth_wei"]) for k, v in strategies.items()
            },
            "winners_by_base_fee_wei": {
                str(r["base_fee_wei"]): str(r["winner_strategy"]) for r in table
            },
            "shadow_only": True,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        },
    }


def _sample_wave50_beacon_countdown_body() -> dict[str, Any]:
    """Build an unsealed Wave 50 oasis.reth-beacon-unlock-countdown.v1 report body."""
    eth = 10**18
    gwei = 10**9
    head_epoch = 410_000
    head_slot = head_epoch * 32 + 10
    head_ts = BEACON_MAINNET_GENESIS_TIME + head_slot * 12
    mp_ready = "0x0000000000000000000000000000000000003001"
    mp_imm = "0x0000000000000000000000000000000000003002"
    pk1 = "0x" + "11" * 48
    pk2 = "0x" + "22" * 48
    evidence = [
        {
            "id": 1,
            "stage": "genesis",
            "method": "GET",
            "endpoint": "/eth/v1/beacon/genesis",
            "status_code": 200,
            "request_sha256": sha256_hex(b"w50-bc-req-1"),
            "response_sha256": sha256_hex(b"w50-bc-resp-1"),
        },
        {
            "id": 2,
            "stage": "head_header",
            "method": "GET",
            "endpoint": "/eth/v1/beacon/headers/head",
            "status_code": 200,
            "request_sha256": sha256_hex(b"w50-bc-req-2"),
            "response_sha256": sha256_hex(b"w50-bc-resp-2"),
        },
        {
            "id": 3,
            "stage": "validators",
            "method": "POST",
            "endpoint": "/eth/v1/beacon/states/finalized/validators",
            "status_code": 200,
            "request_sha256": sha256_hex(b"w50-bc-req-3"),
            "response_sha256": sha256_hex(b"w50-bc-resp-3"),
        },
    ]
    imm_epoch = head_epoch + 50
    imm_slot = imm_epoch * 32
    imm_secs = (imm_slot - head_slot) * 12
    imm_ts = BEACON_MAINNET_GENESIS_TIME + imm_slot * 12
    ready_slot = head_epoch * 32
    ready_ts = BEACON_MAINNET_GENESIS_TIME + ready_slot * 12

    return {
        "schema": BEACON_COUNTDOWN_SCHEMA,
        "provenance": {
            "chain_id": 1,
            "beacon_url_redacted": "https://ethereum-beacon-api.publicnode.com",
            "state_id": "finalized",
            "genesis_time": BEACON_MAINNET_GENESIS_TIME,
            "genesis_validators_root": BEACON_MAINNET_GENESIS_ROOT,
            "slots_per_epoch": 32,
            "seconds_per_slot": 12,
            "head_slot": head_slot,
            "head_epoch": head_epoch,
            "head_root": "0x" + sha256_hex(b"w50-beacon-head-root"),
            "head_timestamp_s": head_ts,
            "exit_unlocks_schema": SATURN_EXIT_UNLOCKS_SCHEMA,
            "exit_unlocks_sha256": sha256_hex(b"w50-exit-unlocks-src"),
            "exit_unlocks_block_number": 26_748_500,
            "exit_unlocks_block_hash": "0x" + sha256_hex(b"w50-exit-unlocks-blk"),
            "validator_batch_size": 64,
            "requests_used": 3,
            "rpc_cost_usd_micros": 0,
            "evidence_count": 3,
            "evidence_digest_sha256": sha256_hex(canonical_json(evidence)),
        },
        "summary": {
            "megapools_tracked": 2,
            "validators_requested": 2,
            "validators_resolved": 2,
            "slashed_validators_total": 0,
            "ready_for_final_balance_total": 1,
            "far_future_validators_total": 0,
            "megapools_ready_now": 1,
            "megapools_imminent_lt_24h": 1,
            "megapools_near_lt_7d": 0,
            "megapools_delayed_slashed": 0,
            "megapools_delayed_gt_7d": 0,
            "megapools_unknown_far_future": 0,
            "total_locked_protocol_share_eth_wei": str(11 * eth),
            "ready_now_protocol_share_eth_wei": str(6 * eth),
            "imminent_24h_protocol_share_eth_wei": str(5 * eth),
        },
        "megapools": [
            {
                "address": mp_ready,
                "node_address": "0x0000000000000000000000000000000000009001",
                "watch_status": "exit_locked",
                "protocol_share_eth_wei": str(6 * eth),
                "distributable_balance_wei": str(7 * eth),
                "exiting_validator_count": 1,
                "exiting_pubkeys_captured": 1,
                "exiting_validators_resolved": 1,
                "all_exiting_pubkeys_resolved": True,
                "status_counts": {"withdrawal_possible": 1},
                "slashed_count": 0,
                "ready_for_final_balance_count": 1,
                "far_future_exit_count": 0,
                "total_validator_balance_gwei": str(32 * gwei),
                "max_withdrawable_epoch": head_epoch,
                "earliest_unlock_slot": ready_slot,
                "epochs_until_unlock": 0,
                "seconds_until_unlock": 0,
                "earliest_unlock_timestamp_s": ready_ts,
                "unlock_readiness": "ready_now",
                "validators": [
                    {
                        "validator_id": 0,
                        "pubkey_hex": pk1,
                        "beacon_index": 5001,
                        "status": "withdrawal_possible",
                        "balance_gwei": str(32 * gwei),
                        "effective_balance_gwei": str(32 * gwei),
                        "withdrawal_credentials": f"0x01{'0' * 22}{mp_ready[2:]}",
                        "withdrawal_credentials_verified": True,
                        "slashed": False,
                        "activation_epoch": "200000",
                        "exit_epoch": str(head_epoch - 256),
                        "withdrawable_epoch": str(head_epoch),
                        "ready_for_final_balance": True,
                        "epochs_until_withdrawable": 0,
                        "withdrawable_slot": ready_slot,
                        "seconds_until_withdrawable": 0,
                        "withdrawable_timestamp_s": ready_ts,
                    }
                ],
            },
            {
                "address": mp_imm,
                "node_address": "0x0000000000000000000000000000000000009002",
                "watch_status": "exit_locked",
                "protocol_share_eth_wei": str(5 * eth),
                "distributable_balance_wei": str(6 * eth),
                "exiting_validator_count": 1,
                "exiting_pubkeys_captured": 1,
                "exiting_validators_resolved": 1,
                "all_exiting_pubkeys_resolved": True,
                "status_counts": {"active_exiting": 1},
                "slashed_count": 0,
                "ready_for_final_balance_count": 0,
                "far_future_exit_count": 0,
                "total_validator_balance_gwei": str(64 * gwei),
                "max_withdrawable_epoch": imm_epoch,
                "earliest_unlock_slot": imm_slot,
                "epochs_until_unlock": 50,
                "seconds_until_unlock": imm_secs,
                "earliest_unlock_timestamp_s": imm_ts,
                "unlock_readiness": "imminent_lt_24h",
                "validators": [
                    {
                        "validator_id": 1,
                        "pubkey_hex": pk2,
                        "beacon_index": 5002,
                        "status": "active_exiting",
                        "balance_gwei": str(64 * gwei),
                        "effective_balance_gwei": str(64 * gwei),
                        "withdrawal_credentials": f"0x02{'0' * 22}{mp_imm[2:]}",
                        "withdrawal_credentials_verified": True,
                        "slashed": False,
                        "activation_epoch": "210000",
                        "exit_epoch": str(imm_epoch - 256),
                        "withdrawable_epoch": str(imm_epoch),
                        "ready_for_final_balance": False,
                        "epochs_until_withdrawable": 50,
                        "withdrawable_slot": imm_slot,
                        "seconds_until_withdrawable": imm_secs,
                        "withdrawable_timestamp_s": imm_ts,
                    }
                ],
            },
        ],
        "evidence": evidence,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def test_opportunity_radar_ingests_wave50_18th_and_19th_artifacts_and_preserves_legacy_omission(
    tmp_path: Path,
) -> None:
    """Wave 50 18th (Osaka drill) & 19th (Beacon countdown) sealed artifacts embed cleanly."""
    wod_raw = _seal_report(_sample_wave50_whale_osaka_drill_body())
    wod_sealed = json.loads(wod_raw)
    assert verify_whale_exit_osaka_drill_report(wod_sealed)
    wod_path = tmp_path / "whale_osaka_drill.json"
    wod_path.write_bytes(wod_raw)

    bcd_raw = _seal_report(_sample_wave50_beacon_countdown_body())
    bcd_sealed = json.loads(bcd_raw)
    assert verify_beacon_unlock_countdown_report(bcd_sealed)
    bcd_path = tmp_path / "beacon_countdown.json"
    bcd_path.write_bytes(bcd_raw)

    now_ms = 1_795_500_000_000
    out_with = tmp_path / "radar_with_w50"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_with),
            "--now-ms",
            str(now_ms),
            "--bench-iters",
            "5",
            "--reth-whale-osaka-drill-json",
            str(wod_path),
            "--reth-beacon-countdown-json",
            str(bcd_path),
        ]
    )
    assert code == 0

    report = json.loads((out_with / "radar_report.json").read_bytes())
    manifest = json.loads((out_with / "evidence_manifest.json").read_bytes())
    assert manifest["reth_whale_osaka_drill_sha256"] == wod_sealed["report_sha256"]
    assert manifest["reth_beacon_countdown_sha256"] == bcd_sealed["report_sha256"]

    wod = report["reth_whale_osaka_drill"]
    assert wod["available"] is True
    assert wod["schema"] == WHALE_OSAKA_DRILL_SCHEMA
    assert wod["report_sha256"] == wod_sealed["report_sha256"]
    assert wod["real_state_only"] is False
    assert wod["provenance"]["fork_block_number"] == 26_715_160
    assert wod["provenance"]["synthetic_whale_deposit_eth_wei"] == "24004459450665000000"
    assert wod["summary"]["strategies_executed_count"] == 5
    assert wod["summary"]["strategies_passed_count"] == 5
    assert wod["summary"]["all_zero_wei_residuals"] is True
    assert wod["summary"]["tri_split_active_entrypoint"] == "executeAtomicBurnTriSplit"
    assert wod["summary"]["tri_split_beats_inventory_light_all_base_fees"] is True
    assert wod["execution_eligible"] is False
    assert wod["release_permitted"] is False
    assert wod["promotion_evaluated"] is False
    assert wod["counts_toward_direct_5bps_gate"] is False

    bcd = report["reth_beacon_countdown"]
    assert bcd["available"] is True
    assert bcd["schema"] == BEACON_COUNTDOWN_SCHEMA
    assert bcd["report_sha256"] == bcd_sealed["report_sha256"]
    assert bcd["provenance"]["head_epoch"] == 410_000
    assert bcd["summary"]["megapools_tracked"] == 2
    assert bcd["summary"]["validators_resolved"] == 2
    assert bcd["summary"]["megapools_ready_now"] == 1
    assert bcd["summary"]["megapools_imminent_lt_24h"] == 1
    assert bcd["next_unlock"]["address"] == "0x0000000000000000000000000000000000003001"
    assert bcd["next_unlock"]["unlock_readiness"] == "ready_now"
    assert bcd["next_unlock"]["epochs_until_unlock"] == 0
    assert bcd["next_unlock"]["seconds_until_unlock"] == 0
    assert bcd["execution_eligible"] is False
    assert bcd["release_permitted"] is False
    assert bcd["promotion_evaluated"] is False
    assert bcd["counts_toward_direct_5bps_gate"] is False

    # Legacy omission backward compatibility.
    out_without = tmp_path / "radar_without_w50"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_without),
                "--now-ms",
                str(now_ms),
                "--bench-iters",
                "5",
            ]
        )
        == 0
    )
    rep_omitted = json.loads((out_without / "radar_report.json").read_bytes())
    man_omitted = json.loads((out_without / "evidence_manifest.json").read_bytes())
    assert "reth_whale_osaka_drill" not in rep_omitted
    assert "reth_whale_osaka_drill_sha256" not in man_omitted
    assert "reth_beacon_countdown" not in rep_omitted
    assert "reth_beacon_countdown_sha256" not in man_omitted


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_direct_gate",
        "real_state_true",
        "shadow_only_false",
        "float_gas",
        "atomic_nonzero_capital",
        "bad_entrypoint_venues",
        "bad_winner",
        "bad_passed_count",
    ],
)
def test_opportunity_radar_refuses_tampered_wave50_whale_osaka_drill(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    body = copy.deepcopy(_sample_wave50_whale_osaka_drill_body())
    artifact_path = tmp_path / f"bad_w50_wod_{tamper_case}.json"
    if tamper_case == "float_gas":
        raw = _seal_report(body)
        artifact_path.write_bytes(raw.replace(b'"gas_used":175000', b'"gas_used":175000.5'))
    elif tamper_case == "bad_sha256":
        sealed = json.loads(_seal_report(body))
        sealed["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(sealed))
    else:
        if tamper_case == "bad_schema":
            body["schema"] = "oasis.reth-whale-exit-osaka-drill.v99"
        elif tamper_case == "unlock_execution_eligible":
            body["execution_eligible"] = True
        elif tamper_case == "unlock_direct_gate":
            body["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "real_state_true":
            body["real_state_only"] = True
        elif tamper_case == "shadow_only_false":
            body["shadow_only"] = False
        elif tamper_case == "atomic_nonzero_capital":
            body["strategies"]["atomic_ekubo_single_0d"]["capital_deployed_reth_wei"] = "1"
            body["summary"]["capital_deployed_reth_wei_by_strategy"]["atomic_ekubo_single_0d"] = "1"
        elif tamper_case == "bad_entrypoint_venues":
            body["summary"]["tri_split_active_venues"] = ["ekubo"]
        elif tamper_case == "bad_winner":
            body["summary"]["winners_by_base_fee_wei"]["50000000"] = "bogus_strategy"
        elif tamper_case == "bad_passed_count":
            body["summary"]["strategies_passed_count"] = 4
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused_w50_wod_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795500000000",
            "--bench-iters",
            "5",
            "--reth-whale-osaka-drill-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_direct_gate",
        "float_head_slot",
        "nonzero_rpc_cost",
        "bad_head_epoch",
        "bad_evidence_digest",
        "bad_sort_order",
        "bad_withdrawal_creds",
        "bad_readiness",
        "bad_summary_locked",
    ],
)
def test_opportunity_radar_refuses_tampered_wave50_beacon_countdown(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    body = copy.deepcopy(_sample_wave50_beacon_countdown_body())
    artifact_path = tmp_path / f"bad_w50_bcd_{tamper_case}.json"
    if tamper_case == "float_head_slot":
        raw = _seal_report(body)
        artifact_path.write_bytes(raw.replace(b'"head_slot":13120010', b'"head_slot":13120010.5'))
    elif tamper_case == "bad_sha256":
        sealed = json.loads(_seal_report(body))
        sealed["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(sealed))
    else:
        if tamper_case == "bad_schema":
            body["schema"] = "oasis.reth-beacon-unlock-countdown.v99"
        elif tamper_case == "unlock_execution_eligible":
            body["execution_eligible"] = True
        elif tamper_case == "unlock_direct_gate":
            body["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "nonzero_rpc_cost":
            body["provenance"]["rpc_cost_usd_micros"] = 1
        elif tamper_case == "bad_head_epoch":
            body["provenance"]["head_epoch"] = 410_001
        elif tamper_case == "bad_evidence_digest":
            body["provenance"]["evidence_digest_sha256"] = "f" * 64
        elif tamper_case == "bad_sort_order":
            body["megapools"].reverse()
        elif tamper_case == "bad_withdrawal_creds":
            body["megapools"][0]["validators"][0]["withdrawal_credentials"] = (
                "0x01" + "0" * 22 + "000000000000000000000000000000000000dead"
            )
        elif tamper_case == "bad_readiness":
            body["megapools"][1]["unlock_readiness"] = "ready_now"
        elif tamper_case == "bad_summary_locked":
            body["summary"]["total_locked_protocol_share_eth_wei"] = "0"
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused_w50_bcd_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795500000000",
            "--bench-iters",
            "5",
            "--reth-beacon-countdown-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _sample_wave51_dual_deep_whale_report() -> dict[str, Any]:
    """Build a real verified Wave 50 oasis.reth-dual-deep-whale-split.v1 report."""
    cl_probe: dict[str, Any] = {
        "schema": CL_PROBE_SCHEMA,
        "chain_id": 1,
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "fault": None,
        "block": {
            "block_number": 26_747_144,
            "block_hash": "0x" + "ce" * 32,
            "parent_hash": "0x" + "cd" * 32,
            "base_fee_wei": "180903106",
            "timestamp": 1_798_133_015,
        },
        "exchange_rate_wad": "1178845000000000000",
        "pools": [
            {
                "address": "0x553e9c493678d8606d6a5ba284643db2110df823",
                "effective_cost_wad": "1170225758251795544",
                "fee_pips": 100,
                "liquidity": "207231076146990996711",
                "orientation": "reth_weth",
                "spot_rate_wad": "1170108735675970363",
                "sqrt_price_x96": "85702342881059841580779280873",
                "status": "ok",
                "tick": 1571,
                "tick_spacing": 1,
                "usable": True,
                "venue": "univ3_100",
            },
            {
                "address": "0x00000000000014aa86c5d3c41765bb24e11bd701",
                "effective_cost_wad": "1171956018363864356",
                "fee_u64": "9223372036854775",
                "fixed_sqrt_ratio_x128": "314407131969620132676481290300135833600",
                "liquidity": "2998579885061731080014",
                "orientation": "eth_reth",
                "pool_id": "0x964a1828ae0e55c939c302b3647a65d77f93f950f14723c0ddbc9e7479758116",
                "spot_rate_wad": "1171370040354682423",
                "sqrt_ratio_raw": "38107944355029531064202071734",
                "status": "ok",
                "tick": -158175,
                "tick_spacing": 1000,
                "usable": True,
                "venue": "ekubo_eth_reth_964a1828",
            },
        ],
        "tick_deltas_by_venue": {
            "ekubo_eth_reth_964a1828": [
                {"tick": -165000, "liquidity_net": "663471091074101103983"},
                {"tick": -164000, "liquidity_net": "1231518171624183143352"},
                {"tick": -162000, "liquidity_net": "107122770778636906343"},
            ],
            "univ3_100": [
                {"tick": 1572, "liquidity_net": "-207230842049758324360"},
            ],
        },
    }
    cl_probe["report_sha256"] = compute_probe_report_sha256(cl_probe)
    osaka_body = _sample_wave50_whale_osaka_drill_body()
    osaka_sealed = json.loads(_seal_report(osaka_body))
    eth = 10**18
    report = analyze_dual_deep_whale_splits(
        cl_probe=cl_probe,
        osaka_whale_drill=osaka_sealed,
        surge_deposits_eth_wei=(24 * eth, 48 * eth, 72 * eth),
        base_fees_wei=(50_000_000, 200_000_000, 1_000_000_000),
        split_grid_steps=10,
    )
    assert verify_dual_deep_whale_report(report)
    return report


def _sample_wave51_dual_deep_2tx_drill_body() -> dict[str, Any]:
    """Build an unsealed Wave 51 oasis.reth-dual-deep-2tx-osaka-drill.v1 report body."""
    eth = 10**18
    wad = 10**18
    rate = 1_178_845_000_000_000_000
    bal_before = 2 * eth // 10
    exec_bf = 200_000_000
    base_fees = (50_000_000, 200_000_000, 1_000_000_000)
    surges = (24 * eth, 48 * eth, 72 * eth)
    bribe_share_bps = 9_000
    cf_1tx_gas = 395_000
    p_ek = "0x964a1828ae0e55c939c302b3647a65d77f93f950f14723c0ddbc9e7479758116"
    p_ws1 = "0x" + "aa" * 32
    p_ws2 = "0x" + "bb" * 32
    exec_addr = "0x000000000000000000000000000000000000a001"
    zero_res = {
        "executor_eth": "0",
        "executor_reth": "0",
        "executor_weth": "0",
        "executor_wsteth": "0",
        "coinbase": "0",
        "operator": "0",
        "log_eth": "0",
        "log_reth": "0",
    }

    per_surges: list[dict[str, Any]] = []
    surge_specs = [
        (24 * eth, 20 * eth, 18 * eth, 18 * eth, 2 * eth, 260 * 10**15, 210 * 10**15, 240 * 10**15),
        (
            48 * eth,
            26 * eth,
            24 * eth,
            22 * eth,
            18 * eth,
            300 * 10**15,
            260 * 10**15,
            480 * 10**15,
        ),
        (
            72 * eth,
            26 * eth,
            28 * eth,
            26 * eth,
            28 * eth,
            300 * 10**15,
            280 * 10**15,
            560 * 10**15,
        ),
    ]
    for idx, (dep, q_ek, q_ws, d_ek, d_ws, g_ek, g_ws, g_du) in enumerate(surge_specs, 1):
        after = bal_before + dep
        max_burn = (after * wad) // rate
        red_ek = (q_ek * rate) // wad
        red_ws = (q_ws * rate) // wad
        red_d1 = (d_ek * rate) // wad
        red_d2 = (d_ws * rate) // wad
        g_d1 = (g_du * 55) // 100
        g_d2 = g_du - g_d1
        ek_gas = 225_950
        ws_gas = 334_495
        comb_gas = ek_gas + ws_gas
        ek_bps = (d_ek * 10_000) // (d_ek + d_ws)
        ws_bps = 10_000 - ek_bps

        strats: dict[str, dict[str, Any]] = {
            "ekubo_direct_only_1tx": {
                "strategy": "ekubo_direct_only_1tx",
                "tx_count": 1,
                "path": "executeAtomicBurnEkuboPacked",
                "executed_on_fork": True,
                "execution_skipped_reason": None,
                "passed": True,
                "executor_address": exec_addr,
                "tx_hash": "0x" + sha256_hex(f"w51-ek-{idx}".encode()),
                "block_number": 26_747_150 + idx,
                "nonce": 1,
                "status": 1,
                "gas_used": ek_gas,
                "calldata_bytes": 100,
                "access_list_entries": 2,
                "access_list_storage_keys": 2,
                "effective_gas_price_wei": str(exec_bf),
                "block_base_fee_wei": str(exec_bf),
                "tx_gas_fee_wei": str(ek_gas * exec_bf),
                "expected_reth_burn_wei": str(q_ek),
                "total_reth_burned_wei": str(q_ek),
                "total_eth_owed_wei": str(red_ek - g_ek),
                "total_eth_redeemed_wei": str(red_ek),
                "total_gross_profit_wei": str(g_ek),
                "total_bribe_paid_wei": "100000000000000",
                "net_profit_at_execution_wei": str(g_ek - ek_gas * exec_bf),
                "ekubo_pool_id": p_ek,
                "univ4_pool_id": None,
                "tokens_burned_event_count": 1,
                "single_burn_verified": True,
                "zero_inventory_start": True,
                "zero_wei_residuals": True,
                "executor_reth_after_wei": "0",
                "executor_weth_after_wei": "0",
                "executor_wsteth_after_wei": "0",
                "residuals_wei": dict(zero_res),
            },
            "wsteth_two_hop_only_1tx": {
                "strategy": "wsteth_two_hop_only_1tx",
                "tx_count": 1,
                "path": "executeAtomicBurnWstethTwoHopPacked",
                "executed_on_fork": True,
                "execution_skipped_reason": None,
                "passed": True,
                "executor_address": exec_addr,
                "tx_hash": "0x" + sha256_hex(f"w51-ws-{idx}".encode()),
                "block_number": 26_747_150 + idx,
                "nonce": 1,
                "status": 1,
                "gas_used": ws_gas,
                "calldata_bytes": 164,
                "access_list_entries": 3,
                "access_list_storage_keys": 3,
                "effective_gas_price_wei": str(exec_bf),
                "block_base_fee_wei": str(exec_bf),
                "tx_gas_fee_wei": str(ws_gas * exec_bf),
                "expected_reth_burn_wei": str(q_ws),
                "total_reth_burned_wei": str(q_ws),
                "total_eth_owed_wei": str(red_ws - g_ws),
                "total_eth_redeemed_wei": str(red_ws),
                "total_gross_profit_wei": str(g_ws),
                "total_bribe_paid_wei": "100000000000000",
                "net_profit_at_execution_wei": str(g_ws - ws_gas * exec_bf),
                "ekubo_pool_id": p_ws1,
                "univ4_pool_id": p_ws2,
                "tokens_burned_event_count": 1,
                "single_burn_verified": True,
                "zero_inventory_start": True,
                "zero_wei_residuals": True,
                "executor_reth_after_wei": "0",
                "executor_weth_after_wei": "0",
                "executor_wsteth_after_wei": "0",
                "residuals_wei": dict(zero_res),
                "two_hop_conservation": {
                    "wsteth_amount_unit": "wstETH_wei",
                    "ekubo_wsteth_out_wei": str(q_ws),
                    "wsteth_transfer_wei": str(q_ws),
                    "univ4_wsteth_in_wei": str(q_ws),
                    "wsteth_transfer_verified": True,
                    "wsteth_conservation_verified": True,
                },
            },
            "dual_deep_sequential_2tx": {
                "strategy": "dual_deep_sequential_2tx",
                "tx_count": 2,
                "paths": [
                    "executeAtomicBurnEkuboPacked",
                    "executeAtomicBurnWstethTwoHopPacked",
                ],
                "executed_on_fork": True,
                "dual_split_executed": True,
                "skip_reason": None,
                "passed": True,
                "executor_address": exec_addr,
                "same_block_verified": True,
                "consecutive_nonces_verified": True,
                "pool_disjointness_verified": True,
                "tx1_ekubo_pool_id": p_ek,
                "tx2_ekubo_pool_id": p_ws1,
                "tx2_univ4_pool_id": p_ws2,
                "tx1_gas_used": ek_gas,
                "tx2_gas_used": ws_gas,
                "combined_gas_used": comb_gas,
                "tx1_calldata_bytes": 100,
                "tx2_calldata_bytes": 164,
                "combined_calldata_bytes": 264,
                "tx1_reth_burned_wei": str(d_ek),
                "tx2_reth_burned_wei": str(d_ws),
                "total_reth_burned_wei": str(d_ek + d_ws),
                "ekubo_share_bps": ek_bps,
                "wsteth_share_bps": ws_bps,
                "total_eth_owed_wei": str((red_d1 - g_d1) + (red_d2 - g_d2)),
                "total_eth_redeemed_wei": str(red_d1 + red_d2),
                "total_gross_profit_wei": str(g_du),
                "total_bribe_paid_wei": "200000000000000",
                "total_tx_gas_fee_wei": str(comb_gas * exec_bf),
                "net_profit_at_execution_wei": str(g_du - comb_gas * exec_bf),
                "tokens_burned_event_count": 2,
                "two_tokens_burned_verified": True,
                "zero_inventory_start": True,
                "zero_wei_residuals": True,
                "executor_reth_after_wei": "0",
                "executor_weth_after_wei": "0",
                "executor_wsteth_after_wei": "0",
                "residuals_wei": dict(zero_res),
                "counterfactual_1tx_gas_bound": {
                    "counterfactual_only": True,
                    "counterfactual_1tx_gas_estimate": cf_1tx_gas,
                    "combined_2tx_gas_used": comb_gas,
                    "gas_savings_vs_2tx": comb_gas - cf_1tx_gas,
                },
                "tx1": {
                    "path": "executeAtomicBurnEkuboPacked",
                    "tx_hash": "0x" + sha256_hex(f"w51-d1-{idx}".encode()),
                    "block_number": 26_747_160 + idx,
                    "transaction_index": 0,
                    "nonce": 1,
                    "status": 1,
                    "gas_used": ek_gas,
                    "calldata_bytes": 100,
                    "access_list_entries": 2,
                    "effective_gas_price_wei": str(exec_bf),
                    "block_base_fee_wei": str(exec_bf),
                    "tx_gas_fee_wei": str(ek_gas * exec_bf),
                    "expected_reth_burn_wei": str(d_ek),
                    "reth_burned_wei": str(d_ek),
                    "eth_owed_wei": str(red_d1 - g_d1),
                    "eth_redeemed_wei": str(red_d1),
                    "gross_profit_wei": str(g_d1),
                    "bribe_paid_wei": "100000000000000",
                    "tokens_burned_event_count": 1,
                    "single_burn_verified": True,
                    "ekubo_pool_id": p_ek,
                    "ekubo_swap_verified": True,
                },
                "tx2": {
                    "path": "executeAtomicBurnWstethTwoHopPacked",
                    "tx_hash": "0x" + sha256_hex(f"w51-d2-{idx}".encode()),
                    "block_number": 26_747_160 + idx,
                    "transaction_index": 1,
                    "nonce": 2,
                    "status": 1,
                    "gas_used": ws_gas,
                    "calldata_bytes": 164,
                    "access_list_entries": 3,
                    "effective_gas_price_wei": str(exec_bf),
                    "block_base_fee_wei": str(exec_bf),
                    "tx_gas_fee_wei": str(ws_gas * exec_bf),
                    "expected_reth_burn_wei": str(d_ws),
                    "reth_burned_wei": str(d_ws),
                    "eth_owed_wei": str(red_d2 - g_d2),
                    "eth_redeemed_wei": str(red_d2),
                    "gross_profit_wei": str(g_d2),
                    "bribe_paid_wei": "100000000000000",
                    "tokens_burned_event_count": 1,
                    "single_burn_verified": True,
                    "ekubo_pool_id": p_ws1,
                    "ekubo_swap_verified": True,
                    "univ4_pool_id": p_ws2,
                    "univ4_swap_verified": True,
                    "two_hop_conservation": {
                        "wsteth_amount_unit": "wstETH_wei",
                        "ekubo_wsteth_out_wei": str(d_ws),
                        "wsteth_transfer_wei": str(d_ws),
                        "univ4_wsteth_in_wei": str(d_ws),
                        "wsteth_transfer_verified": True,
                        "wsteth_conservation_verified": True,
                    },
                },
            },
        }
        multi_bf = compute_dual_2tx_multi_bf(
            strategies=strats,
            base_fees_wei=base_fees,
            bribe_share_bps=bribe_share_bps,
            counterfactual_1tx_gas_estimate=cf_1tx_gas,
        )
        per_surges.append(
            {
                "surge_id": f"surge_{idx:02d}",
                "synthetic_surge_deposit_eth_wei": str(dep),
                "reth_eth_balance_after_injection_wei": str(after),
                "max_burnable_reth_wei": str(max_burn),
                "sizing_quotes": {
                    "ekubo_direct_only_1tx": {"feasible": True},
                    "wsteth_two_hop_only_1tx": {"feasible": True},
                    "dual_deep_sequential_2tx": {"feasible": True},
                },
                "strategies": strats,
                "multi_base_fee_comparison": multi_bf,
                "surge_passed": True,
            }
        )

    summary = compute_dual_2tx_drill_summary(
        per_surge_results=per_surges,
        base_fees_wei=base_fees,
        counterfactual_1tx_gas_estimate=cf_1tx_gas,
    )
    body: dict[str, Any] = {
        "schema": DUAL_DEEP_2TX_DRILL_SCHEMA,
        "generated_at_utc": "2026-12-31T05:30:00Z",
        "disclaimer": "Synthetic loopback Osaka Anvil 2-tx drill (shadow-only, zero authority).",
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
            "anvil_backend": "docker",
            "hardfork": "osaka",
            "fork_url_redacted": "https://eth.drpc.org",
            "chain_id": 1,
            "fork_block_number": 26_747_144,
            "fork_block_hash": "0x" + sha256_hex(b"w51-fork-blk"),
            "fork_block_timestamp": 1_798_133_015,
            "fork_base_fee_wei": str(exec_bf),
            "state_block_number": 26_747_145,
            "state_block_hash": "0x" + sha256_hex(b"w51-state-blk"),
            "state_timestamp": 1_798_133_027,
            "execution_base_fee_wei": str(exec_bf),
            "reth_address": RETH_TOKEN_ADDRESS,
            "reth_code_sha256": sha256_hex(b"w51-code-reth"),
            "ekubo_core_address": "0x00000000000014aa86c5d3c41765bb24e11bd701",
            "ekubo_code_sha256": sha256_hex(b"w51-code-ekubo"),
            "univ4_pool_manager_address": "0x000000000004444c5dc75cb358380d2e3de08a90",
            "univ4_code_sha256": sha256_hex(b"w51-code-univ4"),
            "weth_address": "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",
            "weth_code_sha256": sha256_hex(b"w51-code-weth"),
            "wsteth_address": "0x7f39c581f595b53c5cb19bd0b3f8da6c935e2ca0",
            "wsteth_code_sha256": sha256_hex(b"w51-code-wsteth"),
            "atomic_executor_address": exec_addr,
            "ekubo_direct_pool_id": p_ek,
            "wsteth_leg1_pool_id": p_ws1,
            "wsteth_leg2_pool_id": p_ws2,
            "pool_disjointness_verified": True,
            "reth_eth_balance_before_injection_wei": str(bal_before),
            "exchange_rate_wad": str(rate),
            "exchange_rate_source": "reth_getExchangeRate",
            "surge_deposits_eth_wei": [str(s) for s in surges],
            "base_fees_wei": [str(b) for b in base_fees],
            "bribe_wei": "100000000000000",
            "bribe_share_bps": bribe_share_bps,
            "sizing_grid_steps": 20,
            "min_dual_leg_reth_wei": str(10**17),
            "counterfactual_1tx_gas_estimate": cf_1tx_gas,
            "counterfactual_only": True,
        },
        "per_surge_results": per_surges,
        "summary": summary,
    }
    sealed_check = json.loads(_seal_report(body))
    assert verify_dual_deep_2tx_osaka_drill_report(sealed_check)
    return body


def test_opportunity_radar_ingests_wave51_20th_and_21st_artifacts(tmp_path: Path) -> None:
    whale_report = _sample_wave51_dual_deep_whale_report()
    whale_path = tmp_path / "dual_deep_whale.json"
    whale_path.write_bytes(canonical_json(whale_report))

    drill_body = _sample_wave51_dual_deep_2tx_drill_body()
    drill_bytes = _seal_report(drill_body)
    drill_sha = json.loads(drill_bytes)["report_sha256"]
    drill_path = tmp_path / "dual_deep_2tx_drill.json"
    drill_path.write_bytes(drill_bytes)

    out_dir = tmp_path / "radar-w51-both"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795600000000",
            "--bench-iters",
            "5",
            "--reth-dual-deep-whale-json",
            str(whale_path),
            "--reth-dual-deep-2tx-drill-json",
            str(drill_path),
        ]
    )
    assert code == 0

    manifest = json.loads((out_dir / "evidence_manifest.json").read_bytes())
    report = json.loads((out_dir / "radar_report.json").read_bytes())
    assert manifest["reth_dual_deep_whale_sha256"] == whale_report["report_sha256"]
    assert manifest["reth_dual_deep_2tx_drill_sha256"] == drill_sha
    assert report["reth_dual_deep_whale"]["schema"] == DUAL_DEEP_WHALE_SCHEMA
    assert report["reth_dual_deep_whale"]["execution_eligible"] is False
    assert report["reth_dual_deep_whale"]["counts_toward_direct_5bps_gate"] is False
    assert report["reth_dual_deep_2tx_drill"]["schema"] == DUAL_DEEP_2TX_DRILL_SCHEMA
    assert report["reth_dual_deep_2tx_drill"]["real_state_only"] is False
    assert report["reth_dual_deep_2tx_drill"]["summary"]["dual_2tx_wins_count"] == 6
    assert report["reth_dual_deep_2tx_drill"]["summary"]["counterfactual_only"] is True
    assert report["reth_dual_deep_2tx_drill"]["execution_eligible"] is False
    assert report["reth_dual_deep_2tx_drill"]["counts_toward_direct_5bps_gate"] is False

    # Legacy omission: omitting both flags leaves both keys absent from report & manifest.
    out_legacy = tmp_path / "radar-w51-legacy-omitted"
    code_legacy = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_legacy),
            "--now-ms",
            "1795600000000",
            "--bench-iters",
            "5",
        ]
    )
    assert code_legacy == 0
    legacy_manifest = json.loads((out_legacy / "evidence_manifest.json").read_bytes())
    legacy_report = json.loads((out_legacy / "radar_report.json").read_bytes())
    assert "reth_dual_deep_whale_sha256" not in legacy_manifest
    assert "reth_dual_deep_2tx_drill_sha256" not in legacy_manifest
    assert "reth_dual_deep_whale" not in legacy_report
    assert "reth_dual_deep_2tx_drill" not in legacy_report


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_direct_gate",
        "float_gas",
        "nonzero_rpc_cost",
        "bad_capacity_sum",
        "bad_win_count",
        "bad_recommend_1tx",
    ],
)
def test_opportunity_radar_refuses_tampered_wave51_dual_deep_whale(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    report = copy.deepcopy(_sample_wave51_dual_deep_whale_report())
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    artifact_path = tmp_path / f"bad_w51_ddw_{tamper_case}.json"
    if tamper_case == "bad_sha256":
        report["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(report))
    elif tamper_case == "float_gas":
        raw = canonical_json(report)
        artifact_path.write_bytes(raw.replace(b'"ekubo_0d_gas":175000', b'"ekubo_0d_gas":175000.5'))
    else:
        if tamper_case == "bad_schema":
            body["schema"] = "oasis.reth-dual-deep-whale-split.v99"
        elif tamper_case == "unlock_execution_eligible":
            body["execution_eligible"] = True
        elif tamper_case == "unlock_direct_gate":
            body["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "nonzero_rpc_cost":
            body["rpc_cost_usd_micros"] = 1
        elif tamper_case == "bad_capacity_sum":
            body["capacity_diagnostics"]["combined_disjoint_max_fillable_reth_wei"] = "0"
        elif tamper_case == "bad_win_count":
            body["summary"]["dual_2tx_wins_count"] = 999
        elif tamper_case == "bad_recommend_1tx":
            body["summary"]["recommend_new_1tx_contract_entrypoint"] = not body["summary"][
                "recommend_new_1tx_contract_entrypoint"
            ]
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused_w51_ddw_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795600000000",
            "--bench-iters",
            "5",
            "--reth-dual-deep-whale-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_direct_gate",
        "real_state_true",
        "float_gas",
        "bad_pool_disjoint",
        "cf_only_false",
        "tx_block_mismatch",
        "bad_burns_count",
        "non_zero_residual",
        "bad_summary_wins",
    ],
)
def test_opportunity_radar_refuses_tampered_wave51_dual_deep_2tx_drill(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    body = copy.deepcopy(_sample_wave51_dual_deep_2tx_drill_body())
    artifact_path = tmp_path / f"bad_w51_dd2_{tamper_case}.json"
    if tamper_case == "bad_sha256":
        sealed = json.loads(_seal_report(body))
        sealed["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(sealed))
    elif tamper_case == "float_gas":
        raw = _seal_report(body)
        artifact_path.write_bytes(raw.replace(b'"tx1_gas_used":225950', b'"tx1_gas_used":225950.5'))
    else:
        if tamper_case == "bad_schema":
            body["schema"] = "oasis.reth-dual-deep-2tx-osaka-drill.v99"
        elif tamper_case == "unlock_execution_eligible":
            body["execution_eligible"] = True
        elif tamper_case == "unlock_direct_gate":
            body["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "real_state_true":
            body["real_state_only"] = True
        elif tamper_case == "bad_pool_disjoint":
            body["fork_provenance"]["wsteth_leg1_pool_id"] = body["fork_provenance"][
                "ekubo_direct_pool_id"
            ]
        elif tamper_case == "cf_only_false":
            body["fork_provenance"]["counterfactual_only"] = False
        elif tamper_case == "tx_block_mismatch":
            body["per_surge_results"][0]["strategies"]["dual_deep_sequential_2tx"]["tx2"][
                "block_number"
            ] = 99_999_999
        elif tamper_case == "bad_burns_count":
            body["per_surge_results"][0]["strategies"]["dual_deep_sequential_2tx"][
                "tokens_burned_event_count"
            ] = 1
        elif tamper_case == "non_zero_residual":
            body["per_surge_results"][0]["strategies"]["dual_deep_sequential_2tx"]["residuals_wei"][
                "executor_eth"
            ] = "1"
        elif tamper_case == "bad_summary_wins":
            body["summary"]["dual_2tx_wins_count"] = 0
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused_w51_dd2_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795600000000",
            "--bench-iters",
            "5",
            "--reth-dual-deep-2tx-drill-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _sample_wave52_wsteth_pools_snapshot_report(tmp_path: Path) -> dict[str, Any]:
    """Build a real verified Wave 51 oasis.reth-wsteth-pools-snapshot.v1 report."""
    rpc = _MockWstethMainnetRpc()
    ledger = tmp_path / "w52_wsteth_ledger.sqlite3"
    report = probe_wsteth_pools_snapshot(
        ledger_path=ledger,
        http_post=rpc,
        clock=_make_wsteth_tick_clock(),
        sleep_ms=lambda _ms: None,
    )
    assert verify_wsteth_pools_snapshot_report(report)
    return report


def _sample_wave52_saturn_unlock_calendar_reports(
    tmp_path: Path,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build real verified Wave 51 initial and transitioned Saturn-1 unlock calendars."""
    eth = 10**18
    head_slot_0 = _CAL_HEAD_SLOT
    head_epoch_0 = head_slot_0 // 32
    mp_imm = _cal_addr(0x5201)
    mp_sched = _cal_addr(0x5202)
    pk_imm = _cal_pubkey(5201)
    pk_sched = _cal_pubkey(5202)

    exit_0 = _make_cal_exit_report(
        [
            {
                "address": mp_imm,
                "node_address": _cal_addr(0x9501),
                "protocol_share_eth_wei": 6 * eth,
                "baseline_exiting_validator_count": 1,
                "baseline_pending_rewards_wei": 5 * eth,
                "baseline_protocol_share_eth_wei": 5 * eth,
                "exiting_validators": [_cal_exit_val(0, pk_imm)],
            },
            {
                "address": mp_sched,
                "node_address": _cal_addr(0x9502),
                "protocol_share_eth_wei": 4 * eth,
                "baseline_exiting_validator_count": 1,
                "baseline_pending_rewards_wei": 3 * eth,
                "baseline_protocol_share_eth_wei": 3 * eth,
                "exiting_validators": [_cal_exit_val(0, pk_sched)],
            },
        ],
        block_number=26_747_144,
        baseline_block_number=26_746_144,
    )
    beacon_0 = _make_cal_beacon_report(
        tmp_path,
        exit_0,
        {
            pk_imm: _cal_beacon_val(
                index=52_001,
                pubkey=pk_imm,
                withdrawal_credentials=_cal_cred_01(mp_imm),
                status="active_exiting",
                withdrawable_epoch=head_epoch_0 + 20,
            ),
            pk_sched: _cal_beacon_val(
                index=52_002,
                pubkey=pk_sched,
                withdrawal_credentials=_cal_cred_01(mp_sched),
                status="active_exiting",
                withdrawable_epoch=head_epoch_0 + 500,
            ),
        },
        head_slot=head_slot_0,
        tag="w52_cal0",
    )
    cal_initial = build_saturn_unlock_calendar(
        exit_unlocks=exit_0,
        beacon_countdown=beacon_0,
    )
    assert verify_saturn_unlock_calendar_report(cal_initial)

    head_slot_1 = head_slot_0 + 640
    exit_1 = _make_cal_exit_report(
        [
            {
                "address": mp_imm,
                "node_address": _cal_addr(0x9501),
                "protocol_share_eth_wei": 6 * eth,
                "baseline_exiting_validator_count": 1,
                "baseline_pending_rewards_wei": 5 * eth,
                "baseline_protocol_share_eth_wei": 5 * eth,
                "exiting_validators": [],
            },
            {
                "address": mp_sched,
                "node_address": _cal_addr(0x9502),
                "protocol_share_eth_wei": 4 * eth + 2 * 10**17,
                "baseline_exiting_validator_count": 1,
                "baseline_pending_rewards_wei": 3 * eth,
                "baseline_protocol_share_eth_wei": 3 * eth,
                "exiting_validators": [_cal_exit_val(0, pk_sched)],
            },
        ],
        block_number=26_747_784,
        baseline_block_number=26_746_144,
    )
    beacon_1 = _make_cal_beacon_report(
        tmp_path,
        exit_1,
        {
            pk_sched: _cal_beacon_val(
                index=52_002,
                pubkey=pk_sched,
                withdrawal_credentials=_cal_cred_01(mp_sched),
                status="active_exiting",
                withdrawable_epoch=head_epoch_0 + 500,
            ),
        },
        head_slot=head_slot_1,
        tag="w52_cal1",
    )
    cal_transitioned = build_saturn_unlock_calendar(
        exit_unlocks=exit_1,
        beacon_countdown=beacon_1,
        previous_calendar=cal_initial,
    )
    assert verify_saturn_unlock_calendar_report(cal_transitioned)
    assert cal_transitioned["transitions"] is not None
    assert cal_transitioned["transitions"]["newly_unlocked_megapools"] == [mp_imm]
    return cal_initial, cal_transitioned


def test_opportunity_radar_ingests_wave52_22nd_and_23rd_artifacts(tmp_path: Path) -> None:
    snap_report = _sample_wave52_wsteth_pools_snapshot_report(tmp_path)
    snap_path = tmp_path / "wsteth_pools_snapshot.json"
    snap_path.write_bytes(canonical_json(snap_report))

    cal_initial, cal_transitioned = _sample_wave52_saturn_unlock_calendar_reports(tmp_path)
    cal_init_path = tmp_path / "saturn_unlock_calendar_initial.json"
    cal_init_path.write_bytes(canonical_json(cal_initial))
    cal_tr_path = tmp_path / "saturn_unlock_calendar_transitioned.json"
    cal_tr_path.write_bytes(canonical_json(cal_transitioned))

    # 1. Both 22nd & 23rd (with transitions) ingested and manifest-bound.
    out_dir = tmp_path / "radar-w52-both"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795600000000",
            "--bench-iters",
            "5",
            "--reth-wsteth-pools-snapshot-json",
            str(snap_path),
            "--reth-saturn-unlock-calendar-json",
            str(cal_tr_path),
        ]
    )
    assert code == 0

    manifest = json.loads((out_dir / "evidence_manifest.json").read_bytes())
    report = json.loads((out_dir / "radar_report.json").read_bytes())
    assert manifest["reth_wsteth_pools_snapshot_sha256"] == snap_report["report_sha256"]
    assert manifest["reth_saturn_unlock_calendar_sha256"] == cal_transitioned["report_sha256"]

    sec_snap = report["reth_wsteth_pools_snapshot"]
    assert sec_snap["schema"] == WSTETH_POOLS_SNAPSHOT_SCHEMA
    assert sec_snap["chain_id"] == 1
    assert sec_snap["shadow_only"] is True
    assert sec_snap["block_number"] == snap_report["block_number"]
    assert sec_snap["provenance"]["requests_used"] == 4
    assert sec_snap["provenance"]["rpc_cost_usd_micros"] == 0
    assert (
        sec_snap["summary"]["total_univ4_ticks_fetched"]
        == (snap_report["summary"]["total_univ4_ticks_fetched"])
    )
    assert sec_snap["execution_eligible"] is False
    assert sec_snap["release_permitted"] is False
    assert sec_snap["promotion_evaluated"] is False
    assert sec_snap["counts_toward_direct_5bps_gate"] is False

    sec_cal = report["reth_saturn_unlock_calendar"]
    assert sec_cal["schema"] == SATURN_UNLOCK_CALENDAR_SCHEMA
    assert sec_cal["chain_id"] == 1
    assert sec_cal["shadow_only"] is True
    assert sec_cal["rpc_cost_usd_micros"] == 0
    assert sec_cal["schedule"]["global_alert_level"] == "unlocked_shadow_trigger"
    assert sec_cal["summary"]["megapools_tracked"] == 2
    assert sec_cal["transitions"] is not None
    assert len(sec_cal["transitions"]["newly_unlocked_megapools"]) == 1
    assert sec_cal["execution_eligible"] is False
    assert sec_cal["release_permitted"] is False
    assert sec_cal["promotion_evaluated"] is False
    assert sec_cal["counts_toward_direct_5bps_gate"] is False

    # 2. Initial calendar (transitions=None) also ingests cleanly.
    out_init = tmp_path / "radar-w52-cal-initial"
    code_init = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_init),
            "--now-ms",
            "1795600000000",
            "--bench-iters",
            "5",
            "--reth-saturn-unlock-calendar-json",
            str(cal_init_path),
        ]
    )
    assert code_init == 0
    init_report = json.loads((out_init / "radar_report.json").read_bytes())
    assert init_report["reth_saturn_unlock_calendar"]["transitions"] is None
    assert "reth_wsteth_pools_snapshot" not in init_report

    # 3. Legacy omission: omitting both flags leaves both keys absent from report & manifest.
    out_legacy = tmp_path / "radar-w52-legacy-omitted"
    code_legacy = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_legacy),
            "--now-ms",
            "1795600000000",
            "--bench-iters",
            "5",
        ]
    )
    assert code_legacy == 0
    legacy_manifest = json.loads((out_legacy / "evidence_manifest.json").read_bytes())
    legacy_report = json.loads((out_legacy / "radar_report.json").read_bytes())
    assert "reth_wsteth_pools_snapshot_sha256" not in legacy_manifest
    assert "reth_saturn_unlock_calendar_sha256" not in legacy_manifest
    assert "reth_wsteth_pools_snapshot" not in legacy_report
    assert "reth_saturn_unlock_calendar" not in legacy_report


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_direct_gate",
        "shadow_false",
        "bad_chain_id",
        "nonzero_rpc_cost",
        "float_ticks",
        "bad_univ4_ticks_fetched",
        "bad_ekubo_init_ticks",
        "bad_max_quoted",
        "bad_subcall_pass3",
    ],
)
def test_opportunity_radar_refuses_tampered_wave52_wsteth_pools_snapshot(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    report = copy.deepcopy(_sample_wave52_wsteth_pools_snapshot_report(tmp_path))
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    artifact_path = tmp_path / f"bad_w52_snap_{tamper_case}.json"
    if tamper_case == "bad_sha256":
        report["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(report))
    elif tamper_case == "float_ticks":
        raw = canonical_json(report)
        artifact_path.write_bytes(
            raw.replace(b'"ekubo_ticks_probed":32', b'"ekubo_ticks_probed":32.5')
        )
    else:
        if tamper_case == "bad_schema":
            body["schema"] = "oasis.reth-wsteth-pools-snapshot.v99"
        elif tamper_case == "unlock_execution_eligible":
            body["execution_eligible"] = True
        elif tamper_case == "unlock_direct_gate":
            body["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "shadow_false":
            body["shadow_only"] = False
        elif tamper_case == "bad_chain_id":
            body["chain_id"] = 8453
        elif tamper_case == "nonzero_rpc_cost":
            body["provenance"]["rpc_cost_usd_micros"] = 1
        elif tamper_case == "bad_univ4_ticks_fetched":
            body["summary"]["total_univ4_ticks_fetched"] = 999
        elif tamper_case == "bad_ekubo_init_ticks":
            body["summary"]["ekubo_initialized_ticks_found"] = 999
        elif tamper_case == "bad_max_quoted":
            body["summary"]["max_sample_quoted_reth_wei"] = "999999999999999999999"
        elif tamper_case == "bad_subcall_pass3":
            body["provenance"]["subcall_counts"]["pass3_ticks"] = 999
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused_w52_snap_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795600000000",
            "--bench-iters",
            "5",
            "--reth-wsteth-pools-snapshot-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_direct_gate",
        "shadow_false",
        "nonzero_rpc_cost",
        "float_poll",
        "bad_global_alert_level",
        "bad_megapools_tracked",
        "bad_locked_total",
        "bad_projection_only_false",
        "bad_transitions_elapsed_slots",
    ],
)
def test_opportunity_radar_refuses_tampered_wave52_saturn_unlock_calendar(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    _, report = _sample_wave52_saturn_unlock_calendar_reports(tmp_path)
    report = copy.deepcopy(report)
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    artifact_path = tmp_path / f"bad_w52_cal_{tamper_case}.json"
    if tamper_case == "bad_sha256":
        report["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(report))
    elif tamper_case == "float_poll":
        raw = canonical_json(report)
        artifact_path.write_bytes(
            raw.replace(
                b'"recommended_next_poll_seconds":12',
                b'"recommended_next_poll_seconds":12.5',
            )
        )
    else:
        if tamper_case == "bad_schema":
            body["schema"] = "oasis.reth-saturn-unlock-calendar.v99"
        elif tamper_case == "unlock_execution_eligible":
            body["execution_eligible"] = True
        elif tamper_case == "unlock_direct_gate":
            body["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "shadow_false":
            body["shadow_only"] = False
        elif tamper_case == "nonzero_rpc_cost":
            body["rpc_cost_usd_micros"] = 1
        elif tamper_case == "bad_global_alert_level":
            body["schedule"]["global_alert_level"] = "info"
        elif tamper_case == "bad_megapools_tracked":
            body["summary"]["megapools_tracked"] = 99
        elif tamper_case == "bad_locked_total":
            body["summary"]["total_locked_protocol_share_eth_wei"] = "0"
        elif tamper_case == "bad_projection_only_false":
            body["megapools"][0]["accrual_projection"]["projection_only"] = False
        elif tamper_case == "bad_transitions_elapsed_slots":
            body["transitions"]["elapsed_slots"] = 999_999
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused_w52_cal_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795600000000",
            "--bench-iters",
            "5",
            "--reth-saturn-unlock-calendar-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _sample_wave53_dual_deep_multiblock_reports() -> tuple[dict[str, Any], dict[str, Any]]:
    """Build two genuine sealed Wave 52 multiblock replay reports (preserve & review verdicts)."""
    eth = 10**18
    drills_preserve = [
        _build_w53_verified_drill(
            fork_block_number=blk,
            per_surge_specs=[
                {
                    "ek_gross": (450 + b_idx * 5) * 10**15 + s_idx * 350 * 10**15,
                    "ws_gross": (420 + b_idx * 4) * 10**15 + s_idx * 360 * 10**15,
                    "du_gross": (485 + b_idx * 8) * 10**15 + s_idx * 425 * 10**15,
                    "ek_gas": 210_328,
                    "ws_gas": 301_124 + s_idx * 15_000,
                    "tx1_gas": 210_328,
                    "tx2_gas": 301_124 + s_idx * 15_000 + b_idx * 1_000,
                    "ek_share_num": 45 - s_idx * 7,
                    "du_executed": True,
                }
                for s_idx in range(3)
            ],
        )
        for b_idx, blk in enumerate((24_700_000, 24_700_010, 24_700_025, 24_700_040))
    ]
    file_shas = [sha256_hex(canonical_json(d)) for d in drills_preserve]
    mb_preserve = aggregate_dual_deep_2tx_drills(
        drills_preserve,
        source_file_sha256s=file_shas,
        recommend_1tx_savings_threshold_wei=eth // 1_000,
    )
    assert verify_dual_deep_multiblock_replay_report(mb_preserve)
    assert mb_preserve["summary"]["architectural_verdict"] == "preserve_eip170_use_2tx"

    mb_review = aggregate_dual_deep_2tx_drills(
        drills_preserve[:2],
        source_file_sha256s=None,
        recommend_1tx_savings_threshold_wei=1,
    )
    assert verify_dual_deep_multiblock_replay_report(mb_review)
    assert mb_review["summary"]["architectural_verdict"] == "review_1tx_entrypoint"
    return mb_preserve, mb_review


def test_opportunity_radar_ingests_wave53_24th_dual_deep_multiblock_artifact(
    tmp_path: Path,
) -> None:
    mb_preserve, mb_review = _sample_wave53_dual_deep_multiblock_reports()
    preserve_path = tmp_path / "dual_deep_multiblock_preserve.json"
    preserve_path.write_bytes(canonical_json(mb_preserve))
    review_path = tmp_path / "dual_deep_multiblock_review.json"
    review_path.write_bytes(canonical_json(mb_review))

    # 1. Ingest 24th artifact (preserve_eip170_use_2tx, 4 blocks, file sha256s populated).
    out_dir = tmp_path / "radar-w53-preserve"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795700000000",
            "--bench-iters",
            "5",
            "--reth-dual-deep-multiblock-json",
            str(preserve_path),
        ]
    )
    assert code == 0

    manifest = json.loads((out_dir / "evidence_manifest.json").read_bytes())
    report = json.loads((out_dir / "radar_report.json").read_bytes())
    assert manifest["reth_dual_deep_multiblock_sha256"] == mb_preserve["report_sha256"]

    sec = report["reth_dual_deep_multiblock"]
    assert sec["available"] is True
    assert sec["schema"] == DUAL_DEEP_MULTIBLOCK_SCHEMA
    assert sec["report_sha256"] == mb_preserve["report_sha256"]
    assert sec["shadow_only"] is True
    assert sec["real_state_only"] is False
    assert sec["raw_signed_tx_redacted"] is True
    assert sec["execution_eligible"] is False
    assert sec["release_permitted"] is False
    assert sec["promotion_evaluated"] is False
    assert sec["counts_toward_direct_5bps_gate"] is False
    assert sec["provenance"]["source_drill_count"] == 4
    assert len(sec["per_block_summaries"]) == 4
    assert sec["summary"]["blocks_evaluated_count"] == 4
    assert sec["summary"]["block_span"] == 40
    assert sec["summary"]["total_cells_evaluated"] == 60
    assert sec["summary"]["all_blocks_invariants_passed"] is True
    assert sec["summary"]["counterfactual_only"] is True
    assert sec["summary"]["recommend_new_1tx_contract_entrypoint"] is False
    assert sec["summary"]["architectural_verdict"] == "preserve_eip170_use_2tx"

    # 2. Ingest review_1tx_entrypoint variant (2 blocks, source_drill_file_sha256s=None).
    out_review = tmp_path / "radar-w53-review"
    code_rev = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_review),
            "--now-ms",
            "1795700000000",
            "--bench-iters",
            "5",
            "--reth-dual-deep-multiblock-json",
            str(review_path),
        ]
    )
    assert code_rev == 0
    rev_report = json.loads((out_review / "radar_report.json").read_bytes())
    assert (
        rev_report["reth_dual_deep_multiblock"]["provenance"]["source_drill_file_sha256s"] is None
    )
    assert rev_report["reth_dual_deep_multiblock"]["summary"]["architectural_verdict"] == (
        "review_1tx_entrypoint"
    )

    # 3. Legacy omission: omitting 24th flag leaves keys absent from report & manifest.
    out_legacy = tmp_path / "radar-w53-legacy-omitted"
    code_legacy = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_legacy),
            "--now-ms",
            "1795700000000",
            "--bench-iters",
            "5",
        ]
    )
    assert code_legacy == 0
    legacy_manifest = json.loads((out_legacy / "evidence_manifest.json").read_bytes())
    legacy_report = json.loads((out_legacy / "radar_report.json").read_bytes())
    assert "reth_dual_deep_multiblock_sha256" not in legacy_manifest
    assert "reth_dual_deep_multiblock" not in legacy_report


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_release_permitted",
        "unlock_promotion_evaluated",
        "unlock_direct_gate",
        "shadow_false",
        "real_state_true",
        "raw_tx_unredacted",
        "float_combined_gas_median",
        "bad_dual_2tx_wins_total",
        "bad_architectural_verdict",
        "bad_worst_case_gain",
        "bad_combined_gas_median",
        "bad_all_blocks_invariants_false",
        "bad_counterfactual_only_false",
    ],
)
def test_opportunity_radar_refuses_tampered_wave53_dual_deep_multiblock(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    mb_preserve, _ = _sample_wave53_dual_deep_multiblock_reports()
    report = copy.deepcopy(mb_preserve)
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    artifact_path = tmp_path / f"bad_w53_mb_{tamper_case}.json"
    if tamper_case == "bad_sha256":
        report["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(report))
    elif tamper_case == "float_combined_gas_median":
        raw = canonical_json(report)
        med = report["summary"]["combined_gas_median"]
        artifact_path.write_bytes(
            raw.replace(
                f'"combined_gas_median":{med}'.encode(),
                f'"combined_gas_median":{med}.5'.encode(),
                1,
            )
        )
    else:
        if tamper_case == "bad_schema":
            body["schema"] = "oasis.reth-dual-deep-multiblock-replay.v99"
        elif tamper_case == "unlock_execution_eligible":
            body["execution_eligible"] = True
        elif tamper_case == "unlock_release_permitted":
            body["release_permitted"] = True
        elif tamper_case == "unlock_promotion_evaluated":
            body["promotion_evaluated"] = True
        elif tamper_case == "unlock_direct_gate":
            body["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "shadow_false":
            body["shadow_only"] = False
        elif tamper_case == "real_state_true":
            body["real_state_only"] = True
        elif tamper_case == "raw_tx_unredacted":
            body["raw_signed_tx_redacted"] = False
        elif tamper_case == "bad_dual_2tx_wins_total":
            body["summary"]["dual_2tx_wins_total"] = 0
        elif tamper_case == "bad_architectural_verdict":
            body["summary"]["architectural_verdict"] = "review_1tx_entrypoint"
        elif tamper_case == "bad_worst_case_gain":
            body["summary"]["worst_case_dual_2tx_gain_wei"] = "999999999999999999999"
        elif tamper_case == "bad_combined_gas_median":
            body["summary"]["combined_gas_median"] = 999_999_999
        elif tamper_case == "bad_all_blocks_invariants_false":
            body["summary"]["all_blocks_invariants_passed"] = False
        elif tamper_case == "bad_counterfactual_only_false":
            body["summary"]["counterfactual_only"] = False
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused_w53_mb_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795700000000",
            "--bench-iters",
            "5",
            "--reth-dual-deep-multiblock-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _sample_wave54_dual_deep_shadow_bundle_reports() -> dict[str, dict[str, Any]]:
    """Build genuine sealed Wave 54 25th shadow bundle reports across all plan modes."""
    eth = 10**18
    gwei = 10**9
    ek_tick = -145_500
    active_lower = (ek_tick // 1_000) * 1_000
    deltas = [
        {"tick": active_lower - 2_000, "liquidity_net": str(10_000 * eth)},
        {"tick": active_lower - 1_000, "liquidity_net": str(10_000 * eth)},
        {"tick": active_lower, "liquidity_net": str(40_000 * eth)},
    ]
    probe = _make_w54_cl_probe(
        ekubo_liquidity=60_000 * eth,
        ekubo_tick=ek_tick,
        ekubo_tick_deltas=deltas,
    )
    pools = _make_w54_wsteth_pools(multi_v4=True)
    drill = _make_w54_osaka_drill(ekubo_0d_gas=221_400, wsteth_0d_gas=331_800)

    dual_live = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        osaka_whale_drill=drill,
        bridge=None,
        allow_python_fallback=True,
        surge_deposit_eth_wei=109 * eth,
        deadline_offset_s=36,
        slippage_bps=25,
        bribe_share_bps=9_000,
        capture_mode=DUAL_DEEP_SHADOW_CAPTURE_LIVE,
        capture_requests_used=8,
        capture_rpc_url_redacted="https://ethereum-rpc.publicnode.com",
        perf_counter_ns=_make_w54_perf_clock(),
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(dual_live)
    assert dual_live["plan"]["selected_plan"] == DUAL_DEEP_SHADOW_PLAN_2TX
    assert dual_live["shadow_bundle"]["total_calldata_bytes"] == 264

    ekubo_1tx = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        bridge=None,
        allow_python_fallback=True,
        surge_deposit_eth_wei=5 * eth,
        base_fee_wei=20 * gwei,
        capture_mode=DUAL_DEEP_SHADOW_CAPTURE_OFFLINE,
        capture_requests_used=0,
        perf_counter_ns=_make_w54_perf_clock(),
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(ekubo_1tx)
    assert ekubo_1tx["plan"]["selected_plan"] == DUAL_DEEP_SHADOW_PLAN_EKUBO
    assert ekubo_1tx["shadow_bundle"]["total_calldata_bytes"] == 100

    probe_exp_ek = _make_w54_cl_probe(ekubo_tick=-168_000, ekubo_liquidity=5_000 * eth)
    wsteth_1tx = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe_exp_ek,
        wsteth_pools=pools,
        bridge=None,
        allow_python_fallback=True,
        surge_deposit_eth_wei=10 * eth,
        base_fee_wei=_W54_PINNED_BASE_FEE_WEI,
        perf_counter_ns=_make_w54_perf_clock(),
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(wsteth_1tx)
    assert wsteth_1tx["plan"]["selected_plan"] == DUAL_DEEP_SHADOW_PLAN_WSTETH
    assert wsteth_1tx["shadow_bundle"]["total_calldata_bytes"] == 164

    dual_net = dual_live["plan"]["dual_2tx_net_profit_wei"]
    ext_tie = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        osaka_whale_drill=drill,
        bridge=None,
        allow_python_fallback=True,
        surge_deposit_eth_wei=109 * eth,
        single_tx_best_net_profit_wei=dual_net,
        single_tx_incumbent_route="light_inventory",
        perf_counter_ns=_make_w54_perf_clock(),
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(ext_tie)
    assert ext_tie["plan"]["selected_plan"] == "light_inventory"
    assert ext_tie["shadow_bundle"]["tx_count"] == 0

    none_prof = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        bridge=None,
        allow_python_fallback=True,
        surge_deposit_eth_wei=24 * eth,
        base_fee_wei=50_000 * gwei,
        perf_counter_ns=_make_w54_perf_clock(),
    )
    assert verify_dual_deep_2tx_shadow_bundle_report(none_prof)
    assert none_prof["plan"]["selected_plan"] == DUAL_DEEP_SHADOW_PLAN_NONE
    assert none_prof["shadow_bundle"]["tx_count"] == 0

    return {
        "dual_live": dual_live,
        "ekubo_1tx": ekubo_1tx,
        "wsteth_1tx": wsteth_1tx,
        "ext_tie": ext_tie,
        "none_prof": none_prof,
    }


def test_opportunity_radar_ingests_wave54_25th_dual_deep_shadow_bundle_artifact(
    tmp_path: Path,
) -> None:
    samples = _sample_wave54_dual_deep_shadow_bundle_reports()
    mb_preserve, _ = _sample_wave53_dual_deep_multiblock_reports()
    mb_path = tmp_path / "dual_deep_multiblock.json"
    mb_path.write_bytes(canonical_json(mb_preserve))

    # 1. Verify parser exposes all Wave 54+ optional artifact flags.
    parser_flags = [
        opt
        for action in radar_mod.build_parser()._actions
        for opt in action.option_strings
        if opt.endswith("-json")
    ]
    assert len(parser_flags) >= 25
    assert "--reth-dual-deep-shadow-bundle-json" in parser_flags

    # 2. Ingest 25th artifact (live_same_block_multicall3, 8 RPCs, dual_deep_sequential_2tx, 264 B)
    #    alongside 24th multiblock artifact and verify manifest expands cleanly by +1 key.
    live_path = tmp_path / "shadow_bundle_live.json"
    live_path.write_bytes(canonical_json(samples["dual_live"]))

    out_24 = tmp_path / "radar-w54-with-24th-only"
    code_24 = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_24),
            "--now-ms",
            "1795700000000",
            "--bench-iters",
            "5",
            "--reth-dual-deep-multiblock-json",
            str(mb_path),
        ]
    )
    assert code_24 == 0
    manifest_24 = json.loads((out_24 / "evidence_manifest.json").read_bytes())

    out_25 = tmp_path / "radar-w54-with-24th-and-25th"
    code_25 = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_25),
            "--now-ms",
            "1795700000000",
            "--bench-iters",
            "5",
            "--reth-dual-deep-multiblock-json",
            str(mb_path),
            "--reth-dual-deep-shadow-bundle-json",
            str(live_path),
        ]
    )
    assert code_25 == 0
    manifest_25 = json.loads((out_25 / "evidence_manifest.json").read_bytes())
    report_25 = json.loads((out_25 / "radar_report.json").read_bytes())
    assert len(manifest_25) == len(manifest_24) + 1
    assert (
        manifest_25["reth_dual_deep_shadow_bundle_sha256"] == samples["dual_live"]["report_sha256"]
    )

    sec = report_25["reth_dual_deep_shadow_bundle"]
    assert sec["available"] is True
    assert sec["schema"] == DUAL_DEEP_SHADOW_BUNDLE_SCHEMA
    assert sec["report_sha256"] == samples["dual_live"]["report_sha256"]
    assert sec["shadow_only"] is True
    assert sec["unsigned_only"] is True
    assert sec["raw_signed_tx_present"] is False
    assert sec["broadcast_attempted"] is False
    assert sec["rpc_cost_usd_micros"] == 0
    assert sec["execution_eligible"] is False
    assert sec["release_permitted"] is False
    assert sec["promotion_evaluated"] is False
    assert sec["counts_toward_direct_5bps_gate"] is False
    underlying = {k: v for k, v in sec.items() if k not in ("available", "summary")}
    assert verify_dual_deep_2tx_shadow_bundle_report(underlying) is True

    summary = sec["summary"]
    assert summary["block_number"] == _W54_PINNED_BLOCK
    assert summary["block_hash"] == _W54_PINNED_BLOCK_HASH
    assert summary["capture_mode"] == DUAL_DEEP_SHADOW_CAPTURE_LIVE
    assert summary["capture_requests_used"] == 8
    assert summary["rpc_cost_usd_micros"] == 0
    assert summary["selected_plan"] == DUAL_DEEP_SHADOW_PLAN_2TX
    assert summary["tx_count"] == 2
    assert summary["total_calldata_bytes"] == 264
    assert summary["disjoint_pools_verified"] is True
    assert summary["self_bid_collisions_admitted"] == 0
    assert summary["unsigned_only"] is True
    assert summary["raw_signed_tx_present"] is False
    assert summary["broadcast_attempted"] is False
    assert summary["total_compute_us"] >= (
        summary["rust_plan_us"] + summary["ledger_admit_us"] + summary["calldata_encode_us"]
    )

    # 3. Single-tx (100 B / 164 B), external incumbent tie, and none_profitable all ingest cleanly.
    for variant_name, expected_bytes in (
        ("ekubo_1tx", 100),
        ("wsteth_1tx", 164),
        ("ext_tie", 0),
        ("none_prof", 0),
    ):
        var_path = tmp_path / f"shadow_{variant_name}.json"
        var_path.write_bytes(canonical_json(samples[variant_name]))
        out_var = tmp_path / f"radar-w54-{variant_name}"
        code_var = radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_var),
                "--now-ms",
                "1795700000000",
                "--bench-iters",
                "5",
                "--reth-dual-deep-shadow-bundle-json",
                str(var_path),
            ]
        )
        assert code_var == 0, variant_name
        rep_var = json.loads((out_var / "radar_report.json").read_bytes())
        assert (
            rep_var["reth_dual_deep_shadow_bundle"]["summary"]["total_calldata_bytes"]
            == expected_bytes
        )

    # 4. Legacy omission: omitting 25th flag leaves keys absent from report & manifest.
    out_legacy = tmp_path / "radar-w54-legacy-omitted"
    code_legacy = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_legacy),
            "--now-ms",
            "1795700000000",
            "--bench-iters",
            "5",
        ]
    )
    assert code_legacy == 0
    legacy_manifest = json.loads((out_legacy / "evidence_manifest.json").read_bytes())
    legacy_report = json.loads((out_legacy / "radar_report.json").read_bytes())
    assert "reth_dual_deep_shadow_bundle_sha256" not in legacy_manifest
    assert "reth_dual_deep_shadow_bundle" not in legacy_report


@pytest.mark.parametrize(
    "tamper_case",
    [
        "missing_file",
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_release_permitted",
        "unlock_promotion_evaluated",
        "unlock_direct_gate",
        "unlock_nested_bundle_exec_eligible",
        "shadow_false",
        "unsigned_false",
        "raw_signed_tx_true",
        "broadcast_attempted_true",
        "nonzero_rpc_cost",
        "float_total_compute_us",
        "resealed_selected_net_profit_wei",
        "resealed_disjoint_pools_false",
        "resealed_self_bid_collision_admitted",
        "resealed_total_calldata_bytes",
        "resealed_total_compute_us_underflow",
        "resealed_tx1_calldata_byte_flip",
    ],
)
def test_opportunity_radar_refuses_tampered_wave54_dual_deep_shadow_bundle(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    samples = _sample_wave54_dual_deep_shadow_bundle_reports()
    report = copy.deepcopy(samples["dual_live"])
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    artifact_path = tmp_path / f"bad_w54_sb_{tamper_case}.json"

    if tamper_case == "missing_file":
        pass
    elif tamper_case == "bad_sha256":
        report["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(report))
    elif tamper_case == "float_total_compute_us":
        raw = canonical_json(report)
        tot_us = report["telemetry"]["total_compute_us"]
        artifact_path.write_bytes(
            raw.replace(
                f'"total_compute_us":{tot_us}'.encode(),
                f'"total_compute_us":{tot_us}.5'.encode(),
                1,
            )
        )
    else:
        if tamper_case == "bad_schema":
            body["schema"] = "oasis.reth-dual-deep-2tx-shadow-bundle.v99"
        elif tamper_case == "unlock_execution_eligible":
            body["execution_eligible"] = True
        elif tamper_case == "unlock_release_permitted":
            body["release_permitted"] = True
        elif tamper_case == "unlock_promotion_evaluated":
            body["promotion_evaluated"] = True
        elif tamper_case == "unlock_direct_gate":
            body["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "unlock_nested_bundle_exec_eligible":
            body["shadow_bundle"]["execution_eligible"] = True
        elif tamper_case == "shadow_false":
            body["shadow_only"] = False
        elif tamper_case == "unsigned_false":
            body["unsigned_only"] = False
        elif tamper_case == "raw_signed_tx_true":
            body["raw_signed_tx_present"] = True
        elif tamper_case == "broadcast_attempted_true":
            body["broadcast_attempted"] = True
        elif tamper_case == "nonzero_rpc_cost":
            body["rpc_cost_usd_micros"] = 1
        elif tamper_case == "resealed_selected_net_profit_wei":
            plan = body["plan"]
            plan["selected_net_profit_wei"] += 1
            plan["dual_2tx_net_profit_wei"] += 1
            plan["dual_2tx_gain_vs_incumbent_wei"] += 1
            body["anti_self_bid_ledger"]["incumbent_dominance_check"][
                "challenger_net_profit_wei"
            ] += 1
            plan_body = {k: v for k, v in plan.items() if k != "plan_sha256"}
            new_plan_sha = sha256_hex(canonical_json(plan_body))
            plan["plan_sha256"] = new_plan_sha
            body["provenance"]["plan_sha256"] = new_plan_sha
        elif tamper_case == "resealed_disjoint_pools_false":
            body["anti_self_bid_ledger"]["disjoint_pools_verified"] = False
        elif tamper_case == "resealed_self_bid_collision_admitted":
            body["anti_self_bid_ledger"]["self_bid_collisions_admitted"] = 1
        elif tamper_case == "resealed_total_calldata_bytes":
            body["shadow_bundle"]["total_calldata_bytes"] = 260
        elif tamper_case == "resealed_total_compute_us_underflow":
            body["telemetry"]["rust_plan_us"] = body["telemetry"]["total_compute_us"] + 1
        elif tamper_case == "resealed_tx1_calldata_byte_flip":
            raw1 = bytearray.fromhex(body["shadow_bundle"]["transactions"][0]["calldata_hex"][2:])
            raw1[-1] ^= 0x01
            body["shadow_bundle"]["transactions"][0]["calldata_hex"] = "0x" + raw1.hex()
            body["shadow_bundle"]["transactions"][0]["calldata_sha256"] = sha256_hex(bytes(raw1))
            body["shadow_bundle"]["bundle_calldata_sha256"] = sha256_hex(
                canonical_json(
                    [tx["calldata_sha256"] for tx in body["shadow_bundle"]["transactions"]]
                )
            )
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused_w54_sb_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795700000000",
            "--bench-iters",
            "5",
            "--reth-dual-deep-shadow-bundle-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _sample_wave55_dual_deep_shadow_monitor_reports() -> dict[str, dict[str, Any]]:
    """Build genuine sealed Wave 55 26th shadow drift monitor reports across modes."""
    with_parity = _build_w55_monitor_with_parity()
    assert verify_dual_deep_2tx_shadow_monitor_report(with_parity) is True

    b1 = _make_w55_monitor_shadow_bundle(
        block_number=_W55_MON_BASE_BLOCK + 100,
        base_fee_wei=90_000_000,
        exchange_rate_wad=_W55_MON_RATE_1,
        verify_python_parity=False,
        perf_step_ns=1_000_000,
    )
    b2 = _make_w55_monitor_shadow_bundle(
        block_number=_W55_MON_BASE_BLOCK + 115,
        base_fee_wei=140_000_000,
        exchange_rate_wad=_W55_MON_RATE_1,
        verify_python_parity=False,
        perf_step_ns=1_200_000,
    )
    no_parity = aggregate_dual_deep_2tx_shadow_bundles([b1, b2])
    assert verify_dual_deep_2tx_shadow_monitor_report(no_parity) is True
    assert no_parity["osaka_anvil_parity"]["parity_status"] == DUAL_DEEP_SHADOW_MONITOR_PARITY_NONE

    p1 = _make_w55_monitor_shadow_bundle(
        block_number=_W55_MON_BASE_BLOCK + 200,
        base_fee_wei=100_000_000,
        exchange_rate_wad=_W55_MON_RATE_1,
        verify_python_parity=True,
        perf_step_ns=12_000_000,
    )
    all_parity_checked = aggregate_dual_deep_2tx_shadow_bundles([p1])
    assert verify_dual_deep_2tx_shadow_monitor_report(all_parity_checked) is True
    assert all_parity_checked["latency_telemetry"]["hotpath_only_samples"]["sample_count"] == 0

    return {
        "with_parity": with_parity,
        "no_parity": no_parity,
        "all_parity_checked": all_parity_checked,
    }


def _sample_wave55_saturn_unlock_watcher_reports(tmp_path: Path) -> dict[str, dict[str, Any]]:
    """Build genuine sealed Wave 55 27th Saturn-1 unlock watcher reports."""
    cal_t1, cal_t2, _, _ = _build_w55_saturn_three_cluster_pair(
        tmp_path,
        slot_t0=_W55_SAT_SLOT_T1,
        slot_t1=15_991_812,
        tag="w55_horizon",
    )
    horizon_crossed = build_saturn_unlock_watcher_report(
        baseline_calendar=cal_t1,
        current_calendar=cal_t2,
    )
    assert verify_saturn_unlock_watcher_report(horizon_crossed) is True
    assert horizon_crossed["watcher_status_verdict"] == SATURN_WATCHER_VERDICT_HORIZON_CROSSED
    assert horizon_crossed["material_change_detected"] is True
    assert horizon_crossed["summary"]["horizon_crossing_count"] == 1
    assert horizon_crossed["horizon_crossings"][0]["megapool"] == _W55_SAT_MP_JAN14
    assert horizon_crossed["horizon_crossings"][0]["threshold_label"] == "le_14d"

    cal_s0, cal_s1, _, _ = _build_w55_saturn_three_cluster_pair(
        tmp_path,
        slot_t0=_W55_SAT_SLOT_T0,
        slot_t1=_W55_SAT_SLOT_T1,
        tag="w55_steady",
    )
    steady = build_saturn_unlock_watcher_report(
        baseline_calendar=cal_s0,
        current_calendar=cal_s1,
    )
    assert verify_saturn_unlock_watcher_report(steady) is True
    assert steady["watcher_status_verdict"] == SATURN_WATCHER_VERDICT_STEADY
    assert steady["material_change_detected"] is False
    assert steady["summary"]["horizon_crossing_count"] == 0

    return {
        "horizon_crossed": horizon_crossed,
        "steady_countdown": steady,
    }


def test_opportunity_radar_ingests_wave55_26th_and_27th_artifacts(tmp_path: Path) -> None:
    """Wave 55 expands parser flags 25 -> 27 & manifest keys 34 -> 36 with full verification."""
    mon_samples = _sample_wave55_dual_deep_shadow_monitor_reports()
    watch_samples = _sample_wave55_saturn_unlock_watcher_reports(tmp_path)
    sb_samples = _sample_wave54_dual_deep_shadow_bundle_reports()

    # 1. Verify parser exposes all 27 optional artifact flags (9 base + 27 = 36 manifest keys max).
    parser_flags = [
        opt
        for action in radar_mod.build_parser()._actions
        for opt in action.option_strings
        if opt.endswith("-json")
    ]
    assert len(parser_flags) >= 27
    assert "--reth-dual-deep-shadow-monitor-json" in parser_flags
    assert "--reth-saturn-unlock-watcher-json" in parser_flags

    # 2. Ingest 26th + 27th alongside 25th and verify manifest expands cleanly by +2 keys.
    sb_path = tmp_path / "shadow_bundle_25.json"
    sb_path.write_bytes(canonical_json(sb_samples["dual_live"]))
    mon_path = tmp_path / "shadow_monitor_26.json"
    mon_path.write_bytes(canonical_json(mon_samples["with_parity"]))
    watch_path = tmp_path / "saturn_watcher_27.json"
    watch_path.write_bytes(canonical_json(watch_samples["horizon_crossed"]))

    out_25 = tmp_path / "radar-w55-with-25th-only"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_25),
                "--now-ms",
                "1795700000000",
                "--bench-iters",
                "5",
                "--reth-dual-deep-shadow-bundle-json",
                str(sb_path),
            ]
        )
        == 0
    )
    manifest_25 = json.loads((out_25 / "evidence_manifest.json").read_bytes())

    out_27 = tmp_path / "radar-w55-with-25th-26th-27th"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_27),
                "--now-ms",
                "1795700000000",
                "--bench-iters",
                "5",
                "--reth-dual-deep-shadow-bundle-json",
                str(sb_path),
                "--reth-dual-deep-shadow-monitor-json",
                str(mon_path),
                "--reth-saturn-unlock-watcher-json",
                str(watch_path),
            ]
        )
        == 0
    )
    manifest_27 = json.loads((out_27 / "evidence_manifest.json").read_bytes())
    report_27 = json.loads((out_27 / "radar_report.json").read_bytes())
    assert len(manifest_27) == len(manifest_25) + 2
    assert (
        manifest_27["reth_dual_deep_shadow_monitor_sha256"]
        == mon_samples["with_parity"]["report_sha256"]
    )
    assert (
        manifest_27["reth_saturn_unlock_watcher_sha256"]
        == watch_samples["horizon_crossed"]["report_sha256"]
    )

    # Verify 26th section payload, verifier round-trip, locked flags & canonical summary.
    mon_sec = report_27["reth_dual_deep_shadow_monitor"]
    assert mon_sec["available"] is True
    assert mon_sec["schema"] == DUAL_DEEP_SHADOW_MONITOR_SCHEMA
    assert mon_sec["report_sha256"] == mon_samples["with_parity"]["report_sha256"]
    assert mon_sec["shadow_only"] is True
    assert mon_sec["unsigned_only"] is True
    assert mon_sec["raw_signed_tx_present"] is False
    assert mon_sec["broadcast_attempted"] is False
    assert mon_sec["rpc_cost_usd_micros"] == 0
    assert mon_sec["execution_eligible"] is False
    assert mon_sec["release_permitted"] is False
    assert mon_sec["promotion_evaluated"] is False
    assert mon_sec["counts_toward_direct_5bps_gate"] is False
    mon_underlying = {k: v for k, v in mon_sec.items() if k not in ("available", "summary")}
    assert verify_dual_deep_2tx_shadow_monitor_report(mon_underlying) is True
    ms = mon_sec["summary"]
    assert ms["sample_count"] == 3
    assert ms["block_span"] == 25
    assert ms["dual_2tx_selected_count"] == 3
    assert ms["dual_2tx_win_rate_bps"] == 10_000
    assert ms["hotpath_sample_count"] == 2
    assert ms["hotpath_total_compute_p50_us"] is not None
    assert ms["osaka_parity_status"] == DUAL_DEEP_SHADOW_MONITOR_PARITY_OK
    assert ms["osaka_matched_block_count"] == 1
    assert ms["total_self_bid_collisions_admitted"] == 0
    assert ms["all_unsigned_only"] is True

    # Verify 27th section payload, verifier round-trip, locked flags & canonical summary.
    watch_sec = report_27["reth_saturn_unlock_watcher"]
    assert watch_sec["available"] is True
    assert watch_sec["schema"] == SATURN_UNLOCK_WATCHER_SCHEMA
    assert watch_sec["report_sha256"] == watch_samples["horizon_crossed"]["report_sha256"]
    assert watch_sec["shadow_only"] is True
    assert watch_sec["observation_only"] is True
    assert watch_sec["rpc_cost_usd_micros"] == 0
    assert watch_sec["execution_eligible"] is False
    assert watch_sec["release_permitted"] is False
    assert watch_sec["promotion_evaluated"] is False
    assert watch_sec["counts_toward_direct_5bps_gate"] is False
    watch_underlying = {k: v for k, v in watch_sec.items() if k != "available"}
    assert verify_saturn_unlock_watcher_report(watch_underlying) is True
    assert watch_sec["beacon_delta"]["head_slot_delta"] == 2_436
    assert watch_sec["beacon_delta"]["elapsed_wall_seconds"] == 29_232
    assert watch_sec["beacon_delta"]["slot_clock_drift_s"] == 0
    assert watch_sec["watcher_status_verdict"] == SATURN_WATCHER_VERDICT_HORIZON_CROSSED
    assert watch_sec["material_change_detected"] is True
    assert watch_sec["summary"]["horizon_crossing_count"] == 1
    assert watch_sec["summary"]["earliest_cluster_megapool"] == _W55_SAT_MP_JAN12

    # 3. Alternate variants (no_parity, all_parity_checked, steady_countdown) all ingest cleanly.
    for variant_name, mon_key, watch_key in (
        ("no_parity_steady", "no_parity", "steady_countdown"),
        ("all_parity_checked_steady", "all_parity_checked", "steady_countdown"),
    ):
        mp = tmp_path / f"mon_{variant_name}.json"
        mp.write_bytes(canonical_json(mon_samples[mon_key]))
        wp = tmp_path / f"watch_{variant_name}.json"
        wp.write_bytes(canonical_json(watch_samples[watch_key]))
        out_var = tmp_path / f"radar-w55-{variant_name}"
        assert (
            radar_main(
                [
                    "--mode",
                    "synthetic",
                    "--out",
                    str(out_var),
                    "--now-ms",
                    "1795700000000",
                    "--bench-iters",
                    "5",
                    "--reth-dual-deep-shadow-monitor-json",
                    str(mp),
                    "--reth-saturn-unlock-watcher-json",
                    str(wp),
                ]
            )
            == 0
        )
        rep_var = json.loads((out_var / "radar_report.json").read_bytes())
        assert (
            rep_var["reth_dual_deep_shadow_monitor"]["summary"]["osaka_parity_status"]
            == DUAL_DEEP_SHADOW_MONITOR_PARITY_NONE
        )
        if mon_key == "all_parity_checked":
            assert (
                rep_var["reth_dual_deep_shadow_monitor"]["summary"]["hotpath_total_compute_p50_us"]
                is None
            )
        assert (
            rep_var["reth_saturn_unlock_watcher"]["watcher_status_verdict"]
            == SATURN_WATCHER_VERDICT_STEADY
        )

    # 4. Legacy omission: omitting 26th & 27th flags keeps keys cleanly absent.
    out_legacy = tmp_path / "radar-w55-legacy-omitted"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_legacy),
                "--now-ms",
                "1795700000000",
                "--bench-iters",
                "5",
            ]
        )
        == 0
    )
    legacy_manifest = json.loads((out_legacy / "evidence_manifest.json").read_bytes())
    legacy_report = json.loads((out_legacy / "radar_report.json").read_bytes())
    assert "reth_dual_deep_shadow_monitor_sha256" not in legacy_manifest
    assert "reth_saturn_unlock_watcher_sha256" not in legacy_manifest
    assert "reth_dual_deep_shadow_monitor" not in legacy_report
    assert "reth_saturn_unlock_watcher" not in legacy_report


@pytest.mark.parametrize(
    "tamper_case",
    [
        "missing_file",
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_release_permitted",
        "unlock_promotion_evaluated",
        "unlock_direct_gate",
        "shadow_false",
        "unsigned_false",
        "raw_signed_tx_true",
        "broadcast_attempted_true",
        "nonzero_rpc_cost",
        "float_block_span",
        "resealed_dual_2tx_win_rate_bps",
        "resealed_ekubo_share_drift_bps",
        "resealed_hotpath_total_compute_p50_us",
        "resealed_osaka_parity_status",
        "resealed_self_bid_collision_admitted",
    ],
)
def test_opportunity_radar_refuses_tampered_wave55_dual_deep_shadow_monitor(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    report = copy.deepcopy(_sample_wave55_dual_deep_shadow_monitor_reports()["with_parity"])
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    artifact_path = tmp_path / f"bad_w55_mon_{tamper_case}.json"

    if tamper_case == "missing_file":
        pass
    elif tamper_case == "bad_sha256":
        report["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(report))
    elif tamper_case == "float_block_span":
        raw = canonical_json(report)
        span = report["window_summary"]["block_span"]
        artifact_path.write_bytes(
            raw.replace(
                f'"block_span":{span}'.encode(),
                f'"block_span":{span}.5'.encode(),
                1,
            )
        )
    else:
        if tamper_case == "bad_schema":
            body["schema"] = "oasis.reth-dual-deep-2tx-shadow-monitor.v99"
        elif tamper_case == "unlock_execution_eligible":
            body["execution_eligible"] = True
        elif tamper_case == "unlock_release_permitted":
            body["release_permitted"] = True
        elif tamper_case == "unlock_promotion_evaluated":
            body["promotion_evaluated"] = True
        elif tamper_case == "unlock_direct_gate":
            body["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "shadow_false":
            body["shadow_only"] = False
        elif tamper_case == "unsigned_false":
            body["unsigned_only"] = False
        elif tamper_case == "raw_signed_tx_true":
            body["raw_signed_tx_present"] = True
        elif tamper_case == "broadcast_attempted_true":
            body["broadcast_attempted"] = True
        elif tamper_case == "nonzero_rpc_cost":
            body["rpc_cost_usd_micros"] = 1
        elif tamper_case == "resealed_dual_2tx_win_rate_bps":
            body["window_summary"]["dual_2tx_win_rate_bps"] = 5_000
        elif tamper_case == "resealed_ekubo_share_drift_bps":
            body["drift_metrics"]["ekubo_share_bps"]["drift_bps"] += 1
        elif tamper_case == "resealed_hotpath_total_compute_p50_us":
            body["latency_telemetry"]["hotpath_only_samples"]["total_compute_us"]["p50"] += 1
        elif tamper_case == "resealed_osaka_parity_status":
            body["osaka_anvil_parity"]["parity_status"] = DUAL_DEEP_SHADOW_MONITOR_PARITY_EXCEEDED
        elif tamper_case == "resealed_self_bid_collision_admitted":
            body["safety_invariants"]["total_self_bid_collisions_admitted"] = 1
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused_w55_mon_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795700000000",
            "--bench-iters",
            "5",
            "--reth-dual-deep-shadow-monitor-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


@pytest.mark.parametrize(
    "tamper_case",
    [
        "missing_file",
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_release_permitted",
        "unlock_promotion_evaluated",
        "unlock_direct_gate",
        "shadow_false",
        "observation_only_false",
        "nonzero_rpc_cost",
        "float_head_slot_delta",
        "resealed_watcher_status_verdict",
        "resealed_head_slot_delta",
        "resealed_horizon_crossing_count",
        "resealed_material_change_detected",
        "resealed_summary_bool_for_int_crossings",
    ],
)
def test_opportunity_radar_refuses_tampered_wave55_saturn_unlock_watcher(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    report = copy.deepcopy(
        _sample_wave55_saturn_unlock_watcher_reports(tmp_path)["horizon_crossed"]
    )
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    artifact_path = tmp_path / f"bad_w55_watch_{tamper_case}.json"

    if tamper_case == "missing_file":
        pass
    elif tamper_case == "bad_sha256":
        report["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(report))
    elif tamper_case == "float_head_slot_delta":
        raw = canonical_json(report)
        delta = report["beacon_delta"]["head_slot_delta"]
        artifact_path.write_bytes(
            raw.replace(
                f'"head_slot_delta":{delta}'.encode(),
                f'"head_slot_delta":{delta}.5'.encode(),
                1,
            )
        )
    else:
        if tamper_case == "bad_schema":
            body["schema"] = "oasis.reth-saturn-unlock-watcher.v99"
        elif tamper_case == "unlock_execution_eligible":
            body["execution_eligible"] = True
        elif tamper_case == "unlock_release_permitted":
            body["release_permitted"] = True
        elif tamper_case == "unlock_promotion_evaluated":
            body["promotion_evaluated"] = True
        elif tamper_case == "unlock_direct_gate":
            body["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "shadow_false":
            body["shadow_only"] = False
        elif tamper_case == "observation_only_false":
            body["observation_only"] = False
        elif tamper_case == "nonzero_rpc_cost":
            body["rpc_cost_usd_micros"] = 1
        elif tamper_case == "resealed_watcher_status_verdict":
            body["watcher_status_verdict"] = SATURN_WATCHER_VERDICT_STEADY
            body["summary"]["watcher_status_verdict"] = SATURN_WATCHER_VERDICT_STEADY
        elif tamper_case == "resealed_head_slot_delta":
            body["beacon_delta"]["head_slot_delta"] += 1
        elif tamper_case == "resealed_horizon_crossing_count":
            body["summary"]["horizon_crossing_count"] = 0
        elif tamper_case == "resealed_material_change_detected":
            body["material_change_detected"] = False
            body["summary"]["material_change_detected"] = False
        elif tamper_case == "resealed_summary_bool_for_int_crossings":
            body["summary"]["horizon_crossing_count"] = True
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused_w55_watch_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795700000000",
            "--bench-iters",
            "5",
            "--reth-saturn-unlock-watcher-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _sample_wave56_saturn_el_balance_watch_reports(
    tmp_path: Path,
) -> dict[str, dict[str, Any]]:
    """Build genuine sealed Wave 56 28th Saturn-1 EL balance & DepositPool watch reports."""
    exit_report, _, watcher_t1 = _build_w56_el_baseline_and_cl(tmp_path, tag="w56_el")
    snap_t1 = _make_w56_el_snapshot(
        exit_report,
        block_offset=50,
        ts_offset=600,
        deposit_pool_balance_wei=1 * _W56_EL_ETH,
        reth_exchange_rate_wad=_W56_EL_BASE_RATE_WAD + 5 * 10**11,
        include_parent_hash=True,
    )
    prior_watch = build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=snap_t1,
        optional_unlock_watcher=watcher_t1,
        baseline_deposit_pool_balance_wei=5 * 10**17,
        baseline_reth_exchange_rate_wad=_W56_EL_BASE_RATE_WAD,
    )
    live_evidence = [
        {
            "id": 1,
            "stage": "header",
            "method": "eth_getBlockByNumber",
            "status_code": 200,
            "request_sha256": sha256_hex(b"w56-el-req-1"),
            "response_sha256": sha256_hex(b"w56-el-resp-1"),
        },
        {
            "id": 2,
            "stage": "multicall3_el_state",
            "method": "eth_call",
            "status_code": 200,
            "request_sha256": sha256_hex(b"w56-el-req-2"),
            "response_sha256": sha256_hex(b"w56-el-resp-2"),
        },
    ]

    snap_surge = _make_w56_el_snapshot(
        exit_report,
        block_offset=120,
        ts_offset=1_440,
        deposit_pool_balance_wei=6 * _W56_EL_ETH,
        reth_exchange_rate_wad=_W56_EL_BASE_RATE_WAD + 2 * 10**12,
        include_parent_hash=True,
    )
    dp_surge_live = build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=snap_surge,
        optional_unlock_watcher=watcher_t1,
        optional_prior_el_watch=prior_watch,
        capture_mode=SATURN_EL_WATCH_CAPTURE_LIVE,
        el_requests_used=2,
        rpc_url_redacted="https://ethereum-rpc.publicnode.com",
        rpc_evidence=live_evidence,
    )
    assert verify_saturn_el_balance_watch_report(dp_surge_live) is True
    assert dp_surge_live["el_watch_verdict"] == SATURN_EL_WATCH_VERDICT_DP_SURGE
    assert dp_surge_live["summary"]["deposit_pool_surge_detected"] is True
    assert dp_surge_live["summary"]["credited_megapool_count"] == 0
    assert dp_surge_live["provenance"]["el_requests_used"] == 2

    snap_credited = _make_w56_el_snapshot(
        exit_report,
        block_offset=120,
        ts_offset=1_440,
        deposit_pool_balance_wei=6 * _W56_EL_ETH,
        reth_exchange_rate_wad=_W56_EL_BASE_RATE_WAD + 2 * 10**12,
        balance_deltas_wei={_W56_EL_MP_JAN12: 2 * 10**17},
        include_parent_hash=True,
    )
    credited_pre_window = build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=snap_credited,
        optional_unlock_watcher=watcher_t1,
        optional_prior_el_watch=prior_watch,
        capture_mode=SATURN_EL_WATCH_CAPTURE_LIVE,
        el_requests_used=2,
        rpc_url_redacted="https://ethereum-rpc.publicnode.com",
        rpc_evidence=live_evidence,
    )
    assert verify_saturn_el_balance_watch_report(credited_pre_window) is True
    assert credited_pre_window["el_watch_verdict"] == SATURN_EL_WATCH_VERDICT_CREDITED
    assert credited_pre_window["summary"]["credited_megapool_count"] == 1
    assert credited_pre_window["summary"]["early_pre_window_activity_count"] == 1

    snap_quiet = _make_w56_el_snapshot(
        exit_report,
        block_offset=60,
        ts_offset=720,
        deposit_pool_balance_wei=5 * 10**17,
        reth_exchange_rate_wad=_W56_EL_BASE_RATE_WAD + 5 * 10**11,
        include_parent_hash=False,
    )
    quiet_locked_offline = build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=snap_quiet,
        capture_mode=SATURN_EL_WATCH_CAPTURE_OFFLINE,
        el_requests_used=0,
    )
    assert verify_saturn_el_balance_watch_report(quiet_locked_offline) is True
    assert quiet_locked_offline["el_watch_verdict"] == SATURN_EL_WATCH_VERDICT_QUIET
    assert quiet_locked_offline["material_activity_detected"] is False
    assert quiet_locked_offline["summary"]["cl_joined"] is False

    return {
        "dp_surge_live": dp_surge_live,
        "credited_pre_window": credited_pre_window,
        "quiet_locked_offline": quiet_locked_offline,
    }


def test_opportunity_radar_ingests_wave56_28th_saturn_el_balance_watch(tmp_path: Path) -> None:
    """Wave 56 expands parser flags 27 -> 28 & manifest keys 36 -> 37 with full verification."""
    el_samples = _sample_wave56_saturn_el_balance_watch_reports(tmp_path)
    watch_samples = _sample_wave55_saturn_unlock_watcher_reports(tmp_path)

    # 1. Verify parser exposes all 28 optional artifact flags (9 base + 28 = 37 manifest keys max).
    parser_flags = [
        opt
        for action in radar_mod.build_parser()._actions
        for opt in action.option_strings
        if opt.endswith("-json")
    ]
    assert len(parser_flags) >= 28
    assert "--reth-saturn-el-balance-watch-json" in parser_flags

    # 2. Ingest 28th alongside 27th and verify manifest expands cleanly by +1 key.
    watch_path = tmp_path / "saturn_watcher_27.json"
    watch_path.write_bytes(canonical_json(watch_samples["horizon_crossed"]))
    el_path = tmp_path / "saturn_el_balance_watch_28.json"
    el_path.write_bytes(canonical_json(el_samples["dp_surge_live"]))

    out_27 = tmp_path / "radar-w56-with-27th-only"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_27),
                "--now-ms",
                "1795700000000",
                "--bench-iters",
                "5",
                "--reth-saturn-unlock-watcher-json",
                str(watch_path),
            ]
        )
        == 0
    )
    manifest_27 = json.loads((out_27 / "evidence_manifest.json").read_bytes())

    out_28 = tmp_path / "radar-w56-with-27th-and-28th"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_28),
                "--now-ms",
                "1795700000000",
                "--bench-iters",
                "5",
                "--reth-saturn-unlock-watcher-json",
                str(watch_path),
                "--reth-saturn-el-balance-watch-json",
                str(el_path),
            ]
        )
        == 0
    )
    manifest_28 = json.loads((out_28 / "evidence_manifest.json").read_bytes())
    report_28 = json.loads((out_28 / "radar_report.json").read_bytes())
    assert len(manifest_28) == len(manifest_27) + 1
    assert (
        manifest_28["reth_saturn_el_balance_watch_sha256"]
        == el_samples["dp_surge_live"]["report_sha256"]
    )

    # Verify 28th section payload, verifier round-trip, locked flags & canonical decimal summary.
    el_sec = report_28["reth_saturn_el_balance_watch"]
    assert el_sec["available"] is True
    assert el_sec["schema"] == SATURN_EL_BALANCE_WATCH_SCHEMA
    assert el_sec["report_sha256"] == el_samples["dp_surge_live"]["report_sha256"]
    assert el_sec["shadow_only"] is True
    assert el_sec["observation_only"] is True
    assert el_sec["rpc_cost_usd_micros"] == 0
    assert el_sec["execution_eligible"] is False
    assert el_sec["release_permitted"] is False
    assert el_sec["promotion_evaluated"] is False
    assert el_sec["counts_toward_direct_5bps_gate"] is False
    el_underlying = {k: v for k, v in el_sec.items() if k != "available"}
    assert verify_saturn_el_balance_watch_report(el_underlying) is True
    assert el_sec["el_watch_verdict"] == SATURN_EL_WATCH_VERDICT_DP_SURGE
    assert el_sec["material_activity_detected"] is True
    assert el_sec["el_delta"]["block_delta"] == 120
    assert el_sec["provenance"]["el_requests_used"] == 2
    assert el_sec["summary"]["deposit_pool_balance_wei"] == str(6 * _W56_EL_ETH)
    assert el_sec["summary"]["deposit_pool_surge_detected"] is True
    assert el_sec["summary"]["total_megapool_balance_delta_wei"] == "0"
    assert el_sec["summary"]["cl_joined"] is True
    assert el_sec["summary"]["earliest_cl_megapool"] == _W56_EL_MP_JAN12

    # 3. Alternate variants (credited_pre_window, quiet_locked_offline) ingest cleanly.
    for variant_name, expected_verdict in (
        ("credited_pre_window", SATURN_EL_WATCH_VERDICT_CREDITED),
        ("quiet_locked_offline", SATURN_EL_WATCH_VERDICT_QUIET),
    ):
        ep = tmp_path / f"el_watch_{variant_name}.json"
        ep.write_bytes(canonical_json(el_samples[variant_name]))
        out_var = tmp_path / f"radar-w56-{variant_name}"
        assert (
            radar_main(
                [
                    "--mode",
                    "synthetic",
                    "--out",
                    str(out_var),
                    "--now-ms",
                    "1795700000000",
                    "--bench-iters",
                    "5",
                    "--reth-saturn-el-balance-watch-json",
                    str(ep),
                ]
            )
            == 0
        )
        rep_var = json.loads((out_var / "radar_report.json").read_bytes())
        assert rep_var["reth_saturn_el_balance_watch"]["el_watch_verdict"] == expected_verdict

    # 4. Legacy Wave 55 omission: omitting 28th flag keeps keys cleanly absent.
    assert "reth_saturn_el_balance_watch_sha256" not in manifest_27
    report_27 = json.loads((out_27 / "radar_report.json").read_bytes())
    assert "reth_saturn_el_balance_watch" not in report_27


@pytest.mark.parametrize(
    "tamper_case",
    [
        "missing_file",
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_release_permitted",
        "unlock_promotion_evaluated",
        "unlock_direct_gate",
        "shadow_false",
        "observation_only_false",
        "nonzero_rpc_cost",
        "float_block_delta",
        "resealed_el_watch_verdict",
        "resealed_deposit_pool_balance_wei",
        "resealed_deposit_pool_surge_detected",
        "resealed_total_megapool_balance_delta_wei",
        "resealed_early_pre_window_activity_count",
        "resealed_current_block_number",
        "resealed_summary_bool_for_int_credited",
    ],
)
def test_opportunity_radar_refuses_tampered_wave56_saturn_el_balance_watch(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    report = copy.deepcopy(
        _sample_wave56_saturn_el_balance_watch_reports(tmp_path)["credited_pre_window"]
    )
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    artifact_path = tmp_path / f"bad_w56_el_{tamper_case}.json"

    if tamper_case == "missing_file":
        pass
    elif tamper_case == "bad_sha256":
        report["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(report))
    elif tamper_case == "float_block_delta":
        raw = canonical_json(report)
        delta = report["el_delta"]["block_delta"]
        artifact_path.write_bytes(
            raw.replace(
                f'"block_delta":{delta}'.encode(),
                f'"block_delta":{delta}.5'.encode(),
                1,
            )
        )
    else:
        if tamper_case == "bad_schema":
            body["schema"] = "oasis.reth-saturn-el-balance-watch.v99"
        elif tamper_case == "unlock_execution_eligible":
            body["execution_eligible"] = True
        elif tamper_case == "unlock_release_permitted":
            body["release_permitted"] = True
        elif tamper_case == "unlock_promotion_evaluated":
            body["promotion_evaluated"] = True
        elif tamper_case == "unlock_direct_gate":
            body["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "shadow_false":
            body["shadow_only"] = False
        elif tamper_case == "observation_only_false":
            body["observation_only"] = False
        elif tamper_case == "nonzero_rpc_cost":
            body["rpc_cost_usd_micros"] = 1
        elif tamper_case == "resealed_el_watch_verdict":
            body["el_watch_verdict"] = SATURN_EL_WATCH_VERDICT_QUIET
            body["summary"]["el_watch_verdict"] = SATURN_EL_WATCH_VERDICT_QUIET
        elif tamper_case == "resealed_deposit_pool_balance_wei":
            body["summary"]["deposit_pool_balance_wei"] = str(7 * _W56_EL_ETH)
        elif tamper_case == "resealed_deposit_pool_surge_detected":
            body["summary"]["deposit_pool_surge_detected"] = False
        elif tamper_case == "resealed_total_megapool_balance_delta_wei":
            body["summary"]["total_megapool_balance_delta_wei"] = "0"
        elif tamper_case == "resealed_early_pre_window_activity_count":
            body["summary"]["early_pre_window_activity_count"] = 0
        elif tamper_case == "resealed_current_block_number":
            body["current_el"]["block_number"] += 1
        elif tamper_case == "resealed_summary_bool_for_int_credited":
            body["summary"]["credited_megapool_count"] = True
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused_w56_el_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795700000000",
            "--bench-iters",
            "5",
            "--reth-saturn-el-balance-watch-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _sample_wave57_saturn_joint_watch_reports(
    tmp_path: Path,
) -> dict[str, dict[str, Any]]:
    """Build genuine sealed Wave 57 29th Saturn-1 CL+EL joint rolling watch reports."""
    specs, pks = _w57_joint_4mp_specs()
    exit_report = _make_w57_joint_exit_unlocks(specs)
    exit_path = tmp_path / "w57_joint_exit_unlocks.json"
    exit_path.write_bytes(canonical_json(exit_report) + b"\n")

    vals = _w57_joint_4mp_beacon_vals(pks)
    clock = _W57JointFakeClock()
    b0 = probe_beacon_unlock_countdown(
        exit_unlocks_json=exit_path,
        ledger_path=tmp_path / "w57_b0.sqlite3",
        http_request=_make_w57_joint_beacon_http(vals, head_slot=_W57_JOINT_HEAD_SLOT_T0),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    cal_t0 = build_saturn_unlock_calendar(exit_unlocks=exit_report, beacon_countdown=b0)

    b1 = probe_beacon_unlock_countdown(
        exit_unlocks_json=exit_path,
        ledger_path=tmp_path / "w57_b1.sqlite3",
        http_request=_make_w57_joint_beacon_http(vals, head_slot=_W57_JOINT_HEAD_SLOT_T1),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    cal_t1 = build_saturn_unlock_calendar(
        exit_unlocks=exit_report, beacon_countdown=b1, previous_calendar=cal_t0
    )
    b2 = probe_beacon_unlock_countdown(
        exit_unlocks_json=exit_path,
        ledger_path=tmp_path / "w57_b2.sqlite3",
        http_request=_make_w57_joint_beacon_http(vals, head_slot=_W57_JOINT_HEAD_SLOT_T2),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    cal_t2 = build_saturn_unlock_calendar(
        exit_unlocks=exit_report, beacon_countdown=b2, previous_calendar=cal_t1
    )

    beacon_url = "https://ethereum-beacon-api.publicnode.com"
    el_url = "https://ethereum-rpc.publicnode.com"
    el_ev_t1 = [
        {
            "id": 1,
            "stage": "header",
            "method": "eth_getBlockByNumber",
            "status_code": 200,
            "request_sha256": sha256_hex(b"w57-joint-t1-req-1"),
            "response_sha256": sha256_hex(b"w57-joint-t1-resp-1"),
        },
        {
            "id": 2,
            "stage": "multicall3_el_state",
            "method": "eth_call",
            "status_code": 200,
            "request_sha256": sha256_hex(b"w57-joint-t1-req-2"),
            "response_sha256": sha256_hex(b"w57-joint-t1-resp-2"),
        },
    ]
    el_ev_t2 = [
        {
            "id": 1,
            "stage": "header",
            "method": "eth_getBlockByNumber",
            "status_code": 200,
            "request_sha256": sha256_hex(b"w57-joint-t2-req-1"),
            "response_sha256": sha256_hex(b"w57-joint-t2-resp-1"),
        },
        {
            "id": 2,
            "stage": "multicall3_el_state",
            "method": "eth_call",
            "status_code": 200,
            "request_sha256": sha256_hex(b"w57-joint-t2-req-2"),
            "response_sha256": sha256_hex(b"w57-joint-t2-resp-2"),
        },
    ]

    # Offline Tick #1 (quiet_countdown, 0 calls).
    cl_off_t1 = build_saturn_unlock_watcher_report(cal_t0, cal_t1)
    el_off_snap_t1 = _make_w57_joint_el_snapshot(
        exit_report,
        block_offset=50,
        ts_offset=600,
        deposit_pool_balance_wei=5 * 10**17,
        reth_exchange_rate_wad=_W57_JOINT_BASE_RATE_WAD + 5 * 10**11,
        include_parent_hash=False,
    )
    el_off_t1 = build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=el_off_snap_t1,
        optional_unlock_watcher=cl_off_t1,
        capture_mode=SATURN_EL_WATCH_CAPTURE_OFFLINE,
        el_requests_used=0,
    )
    quiet_offline_t1 = build_saturn_joint_watch_report(
        cl_off_t1,
        el_off_t1,
        capture_mode=SATURN_JOINT_WATCH_CAPTURE_OFFLINE,
    )
    assert verify_saturn_joint_watch_report(quiet_offline_t1) is True
    assert quiet_offline_t1["joint_verdict"] == SATURN_JOINT_WATCH_VERDICT_QUIET
    assert quiet_offline_t1["sequence_index"] == 1
    assert quiet_offline_t1["provenance"]["total_requests_used"] == 0

    # Live 6-call Tick #1 (4 CL + 2 EL) -> foundation for chained Tick #2.
    cl_live_t1 = build_saturn_unlock_watcher_report(
        cal_t0,
        cal_t1,
        capture_mode=SATURN_WATCHER_CAPTURE_LIVE,
        beacon_requests_used=4,
        beacon_url_redacted=beacon_url,
    )
    el_live_snap_t1 = _make_w57_joint_el_snapshot(
        exit_report,
        block_offset=50,
        ts_offset=600,
        deposit_pool_balance_wei=1 * _W57_JOINT_ETH,
        reth_exchange_rate_wad=_W57_JOINT_BASE_RATE_WAD + 5 * 10**11,
        include_parent_hash=True,
    )
    el_live_t1 = build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=el_live_snap_t1,
        optional_unlock_watcher=cl_live_t1,
        baseline_deposit_pool_balance_wei=5 * 10**17,
        baseline_reth_exchange_rate_wad=_W57_JOINT_BASE_RATE_WAD,
        capture_mode=SATURN_EL_WATCH_CAPTURE_LIVE,
        el_requests_used=2,
        rpc_url_redacted=el_url,
        rpc_evidence=el_ev_t1,
    )
    joint_live_t1 = build_saturn_joint_watch_report(
        cl_live_t1,
        el_live_t1,
        capture_mode=SATURN_JOINT_WATCH_CAPTURE_LIVE,
        beacon_requests_used=4,
        el_requests_used=2,
        beacon_url_redacted=beacon_url,
        el_rpc_url_redacted=el_url,
    )
    assert verify_saturn_joint_watch_report(joint_live_t1) is True

    # Live 6-call Tick #2 (chained): DepositPool surge + 4-MP credited activity.
    cl_live_t2 = build_saturn_unlock_watcher_report(
        cal_t0,
        cal_t2,
        capture_mode=SATURN_WATCHER_CAPTURE_LIVE,
        beacon_requests_used=4,
        beacon_url_redacted=beacon_url,
    )
    el_live_snap_surge = _make_w57_joint_el_snapshot(
        exit_report,
        block_offset=170,
        ts_offset=2_040,
        deposit_pool_balance_wei=6 * _W57_JOINT_ETH,
        reth_exchange_rate_wad=_W57_JOINT_BASE_RATE_WAD + 2 * 10**12,
        include_parent_hash=True,
    )
    el_live_surge_t2 = build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=el_live_snap_surge,
        optional_unlock_watcher=cl_live_t2,
        optional_prior_el_watch=el_live_t1,
        capture_mode=SATURN_EL_WATCH_CAPTURE_LIVE,
        el_requests_used=2,
        rpc_url_redacted=el_url,
        rpc_evidence=el_ev_t2,
    )
    live_dp_surge_t2 = build_saturn_joint_watch_report(
        cl_live_t2,
        el_live_surge_t2,
        prior_joint_watch_report=joint_live_t1,
        capture_mode=SATURN_JOINT_WATCH_CAPTURE_LIVE,
        beacon_requests_used=4,
        el_requests_used=2,
        beacon_url_redacted=beacon_url,
        el_rpc_url_redacted=el_url,
    )
    assert verify_saturn_joint_watch_report(live_dp_surge_t2) is True
    assert live_dp_surge_t2["joint_verdict"] == SATURN_JOINT_WATCH_VERDICT_DP_SURGE
    assert live_dp_surge_t2["sequence_index"] == 2
    assert live_dp_surge_t2["provenance"]["total_requests_used"] == 6

    el_live_snap_activity = _make_w57_joint_el_snapshot(
        exit_report,
        block_offset=170,
        ts_offset=2_040,
        deposit_pool_balance_wei=6 * _W57_JOINT_ETH,
        reth_exchange_rate_wad=_W57_JOINT_BASE_RATE_WAD + 2 * 10**12,
        balance_deltas_wei={_W57_JOINT_MP_JAN12: 2 * 10**17},
        include_parent_hash=True,
    )
    el_live_activity_t2 = build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=el_live_snap_activity,
        optional_unlock_watcher=cl_live_t2,
        optional_prior_el_watch=el_live_t1,
        capture_mode=SATURN_EL_WATCH_CAPTURE_LIVE,
        el_requests_used=2,
        rpc_url_redacted=el_url,
        rpc_evidence=el_ev_t2,
    )
    live_activity_t2 = build_saturn_joint_watch_report(
        cl_live_t2,
        el_live_activity_t2,
        prior_joint_watch_report=joint_live_t1,
        capture_mode=SATURN_JOINT_WATCH_CAPTURE_LIVE,
        beacon_requests_used=4,
        el_requests_used=2,
        beacon_url_redacted=beacon_url,
        el_rpc_url_redacted=el_url,
    )
    assert verify_saturn_joint_watch_report(live_activity_t2) is True
    assert live_activity_t2["joint_verdict"] == SATURN_JOINT_WATCH_VERDICT_MP_ACTIVITY
    assert live_activity_t2["sequence_index"] == 2
    assert live_activity_t2["summary"]["rolling_history_count"] == 2
    assert live_activity_t2["summary"]["cumulative_head_slot_delta"] == 640
    assert live_activity_t2["summary"]["cumulative_el_block_delta"] == 120
    assert live_activity_t2["provenance"]["total_requests_used"] == 6

    return {
        "live_activity_t2": live_activity_t2,
        "live_dp_surge_t2": live_dp_surge_t2,
        "quiet_offline_t1": quiet_offline_t1,
    }


def test_opportunity_radar_ingests_wave57_29th_saturn_joint_watch(tmp_path: Path) -> None:
    """Wave 57 expands parser flags 28 -> 29 & manifest keys 37 -> 38 with full verification."""
    joint_samples = _sample_wave57_saturn_joint_watch_reports(tmp_path)
    el_samples = _sample_wave56_saturn_el_balance_watch_reports(tmp_path)

    # 1. Verify parser exposes all 29 optional artifact flags (9 base + 29 = 38 manifest keys max).
    parser_flags = [
        opt
        for action in radar_mod.build_parser()._actions
        for opt in action.option_strings
        if opt.endswith("-json")
    ]
    assert len(parser_flags) >= 29
    assert "--reth-saturn-joint-watch-json" in parser_flags

    # 2. Ingest 29th alongside 28th and verify manifest expands cleanly by +1 key (37 -> 38 max).
    el_path = tmp_path / "saturn_el_balance_watch_28.json"
    el_path.write_bytes(canonical_json(el_samples["dp_surge_live"]))
    joint_path = tmp_path / "saturn_joint_watch_29.json"
    joint_path.write_bytes(canonical_json(joint_samples["live_activity_t2"]))

    out_28 = tmp_path / "radar-w57-with-28th-only"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_28),
                "--now-ms",
                "1795700000000",
                "--bench-iters",
                "5",
                "--reth-saturn-el-balance-watch-json",
                str(el_path),
            ]
        )
        == 0
    )
    manifest_28 = json.loads((out_28 / "evidence_manifest.json").read_bytes())

    out_29 = tmp_path / "radar-w57-with-28th-and-29th"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_29),
                "--now-ms",
                "1795700000000",
                "--bench-iters",
                "5",
                "--reth-saturn-el-balance-watch-json",
                str(el_path),
                "--reth-saturn-joint-watch-json",
                str(joint_path),
            ]
        )
        == 0
    )
    manifest_29 = json.loads((out_29 / "evidence_manifest.json").read_bytes())
    report_29 = json.loads((out_29 / "radar_report.json").read_bytes())
    assert len(manifest_29) == len(manifest_28) + 1
    assert (
        manifest_29["reth_saturn_joint_watch_sha256"]
        == joint_samples["live_activity_t2"]["report_sha256"]
    )

    # Verify 29th section payload, verifier round-trip, locked flags & canonical decimal summary.
    jw_sec = report_29["reth_saturn_joint_watch"]
    assert jw_sec["available"] is True
    assert jw_sec["schema"] == SATURN_JOINT_WATCH_SCHEMA
    assert jw_sec["report_sha256"] == joint_samples["live_activity_t2"]["report_sha256"]
    assert jw_sec["shadow_only"] is True
    assert jw_sec["observation_only"] is True
    assert jw_sec["rpc_cost_usd_micros"] == 0
    assert jw_sec["execution_eligible"] is False
    assert jw_sec["release_permitted"] is False
    assert jw_sec["promotion_evaluated"] is False
    assert jw_sec["counts_toward_direct_5bps_gate"] is False
    jw_underlying = {k: v for k, v in jw_sec.items() if k != "available"}
    assert verify_saturn_joint_watch_report(jw_underlying) is True
    assert jw_sec["joint_verdict"] == SATURN_JOINT_WATCH_VERDICT_MP_ACTIVITY
    assert jw_sec["material_activity_detected"] is True
    assert jw_sec["sequence_index"] == 2
    assert jw_sec["summary"]["rolling_history_count"] == 2
    assert jw_sec["summary"]["tracked_megapool_count"] == 4
    assert jw_sec["summary"]["cumulative_head_slot_delta"] == 640
    assert jw_sec["summary"]["cumulative_el_block_delta"] == 120
    assert jw_sec["summary"]["deposit_pool_balance_wei"] == str(6 * _W57_JOINT_ETH)
    assert jw_sec["summary"]["tick_deposit_pool_delta_wei"] == str(5 * _W57_JOINT_ETH)
    assert jw_sec["summary"]["cumulative_deposit_pool_delta_wei"] == str(5 * _W57_JOINT_ETH)
    assert jw_sec["summary"]["total_megapool_balance_delta_vs_baseline_wei"] == str(2 * 10**17)
    assert jw_sec["summary"]["earliest_megapool"] == _W57_JOINT_MP_JAN12
    assert jw_sec["provenance"]["total_requests_used"] == 6

    # 3. Alternate variants (live_dp_surge_t2, quiet_offline_t1) ingest cleanly.
    for variant_name, expected_verdict in (
        ("live_dp_surge_t2", SATURN_JOINT_WATCH_VERDICT_DP_SURGE),
        ("quiet_offline_t1", SATURN_JOINT_WATCH_VERDICT_QUIET),
    ):
        jp = tmp_path / f"joint_watch_{variant_name}.json"
        jp.write_bytes(canonical_json(joint_samples[variant_name]))
        out_var = tmp_path / f"radar-w57-{variant_name}"
        assert (
            radar_main(
                [
                    "--mode",
                    "synthetic",
                    "--out",
                    str(out_var),
                    "--now-ms",
                    "1795700000000",
                    "--bench-iters",
                    "5",
                    "--reth-saturn-joint-watch-json",
                    str(jp),
                ]
            )
            == 0
        )
        rep_var = json.loads((out_var / "radar_report.json").read_bytes())
        assert rep_var["reth_saturn_joint_watch"]["joint_verdict"] == expected_verdict

    # 4. Legacy Wave 56 omission: omitting 29th flag keeps keys cleanly absent.
    assert "reth_saturn_joint_watch_sha256" not in manifest_28
    report_28 = json.loads((out_28 / "radar_report.json").read_bytes())
    assert "reth_saturn_joint_watch" not in report_28


@pytest.mark.parametrize(
    "tamper_case",
    [
        "missing_file",
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_release_permitted",
        "unlock_promotion_evaluated",
        "unlock_direct_gate",
        "shadow_false",
        "observation_only_false",
        "nonzero_rpc_cost",
        "float_cumulative_el_block_delta",
        "resealed_joint_verdict",
        "resealed_sequence_index",
        "resealed_rolling_history_count",
        "resealed_cumulative_head_slot_delta",
        "resealed_cumulative_el_block_delta",
        "resealed_deposit_pool_balance_wei",
        "resealed_earliest_countdown_s",
        "resealed_summary_bool_for_int_credited",
        "resealed_summary_bool_for_int_seq_t1",
        "resealed_origin_bool_for_int_seq",
        "resealed_prov_bool_for_int_chain_id",
    ],
)
def test_opportunity_radar_refuses_tampered_wave57_saturn_joint_watch(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    samples = _sample_wave57_saturn_joint_watch_reports(tmp_path)
    base_key = (
        "quiet_offline_t1"
        if tamper_case == "resealed_summary_bool_for_int_seq_t1"
        else "live_activity_t2"
    )
    report = copy.deepcopy(samples[base_key])
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    artifact_path = tmp_path / f"bad_w57_joint_{tamper_case}.json"

    if tamper_case == "missing_file":
        pass
    elif tamper_case == "bad_sha256":
        report["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(report))
    elif tamper_case == "float_cumulative_el_block_delta":
        raw = canonical_json(report)
        delta = report["rolling_deltas"]["cumulative_el_block_delta"]
        artifact_path.write_bytes(
            raw.replace(
                f'"cumulative_el_block_delta":{delta}'.encode(),
                f'"cumulative_el_block_delta":{delta}.5'.encode(),
                1,
            )
        )
    else:
        if tamper_case == "bad_schema":
            body["schema"] = "oasis.reth-saturn-joint-watch.v99"
        elif tamper_case == "unlock_execution_eligible":
            body["execution_eligible"] = True
        elif tamper_case == "unlock_release_permitted":
            body["release_permitted"] = True
        elif tamper_case == "unlock_promotion_evaluated":
            body["promotion_evaluated"] = True
        elif tamper_case == "unlock_direct_gate":
            body["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "shadow_false":
            body["shadow_only"] = False
        elif tamper_case == "observation_only_false":
            body["observation_only"] = False
        elif tamper_case == "nonzero_rpc_cost":
            body["rpc_cost_usd_micros"] = 1
        elif tamper_case == "resealed_joint_verdict":
            body["joint_verdict"] = SATURN_JOINT_WATCH_VERDICT_QUIET
            body["summary"]["joint_verdict"] = SATURN_JOINT_WATCH_VERDICT_QUIET
        elif tamper_case == "resealed_sequence_index":
            body["sequence_index"] = 3
            body["summary"]["sequence_index"] = 3
        elif tamper_case == "resealed_rolling_history_count":
            body["summary"]["rolling_history_count"] = 1
        elif tamper_case == "resealed_cumulative_head_slot_delta":
            body["summary"]["cumulative_head_slot_delta"] += 1
        elif tamper_case == "resealed_cumulative_el_block_delta":
            body["summary"]["cumulative_el_block_delta"] += 1
        elif tamper_case == "resealed_deposit_pool_balance_wei":
            body["summary"]["deposit_pool_balance_wei"] = str(7 * _W57_JOINT_ETH)
        elif tamper_case == "resealed_earliest_countdown_s":
            body["summary"]["earliest_countdown_s"] = 0
        elif tamper_case == "resealed_summary_bool_for_int_credited":
            body["summary"]["credited_megapool_count"] = True
        elif tamper_case == "resealed_summary_bool_for_int_seq_t1":
            body["summary"]["sequence_index"] = True
        elif tamper_case == "resealed_origin_bool_for_int_seq":
            body["series_origin"]["sequence_index"] = True
        elif tamper_case == "resealed_prov_bool_for_int_chain_id":
            body["provenance"]["chain_id"] = True
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused_w57_joint_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795700000000",
            "--bench-iters",
            "5",
            "--reth-saturn-joint-watch-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _w58_fixed_perf_counter(elapsed_us: int) -> Callable[[], int]:
    ticks = iter((1_000_000, 1_000_000 + elapsed_us * 1_000))
    return lambda: next(ticks)


def _sample_wave58_live_deposit_regime_reports() -> dict[str, dict[str, Any]]:
    """Build genuine sealed Wave 58 30th Live DepositPool exact-size regime reports."""
    base_probe = _make_w58_regime_cl_probe()
    split_probe = _make_w58_regime_cl_probe(ekubo_liquidity=6_000 * LIVE_DEPOSIT_REGIME_WAD)
    base_pools = _make_w58_regime_wsteth_pools(multi_v4=True)
    drill = _make_w58_regime_osaka_drill()
    el_watch_16 = _make_w58_regime_el_watch(deposit_pool_balance_wei=_W58_REGIME_WAVE55_DP_WEI)

    dual_2tx_live_calibrated = analyze_live_deposit_regime(
        split_probe,
        base_pools,
        live_deposit_pool_wei=72 * LIVE_DEPOSIT_REGIME_WAD,
        osaka_whale_drill=drill,
        ekubo_per_crossed_tick_gas=_W58_REGIME_CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=_W58_REGIME_CALIBRATED_TICK_GAS,
        allow_python_fallback=True,
        capture_mode=LIVE_DEPOSIT_REGIME_CAPTURE_LIVE,
        capture_requests_used=4,
        capture_rpc_url_redacted="https://ethereum-rpc.publicnode.com",
        deposit_pool_source_override=LIVE_DEPOSIT_REGIME_DP_SRC_LIVE,
        perf_counter_ns=_w58_fixed_perf_counter(125),
    )
    assert verify_live_deposit_regime_report(dual_2tx_live_calibrated) is True
    assert (
        dual_2tx_live_calibrated["live_deposit_pool_assessment"]["live_actionability"]
        == LIVE_DEPOSIT_REGIME_ACT_DUAL_2TX
    )

    ekubo_single_live = analyze_live_deposit_regime(
        base_probe,
        base_pools,
        el_balance_watch=el_watch_16,
        osaka_whale_drill=drill,
        ekubo_per_crossed_tick_gas=_W58_REGIME_CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=_W58_REGIME_CALIBRATED_TICK_GAS,
        allow_python_fallback=True,
        capture_mode=LIVE_DEPOSIT_REGIME_CAPTURE_OFFLINE,
        capture_requests_used=0,
        perf_counter_ns=_w58_fixed_perf_counter(98),
    )
    assert verify_live_deposit_regime_report(ekubo_single_live) is True
    assert (
        ekubo_single_live["live_deposit_pool_assessment"]["live_actionability"]
        == LIVE_DEPOSIT_REGIME_ACT_SINGLE_EKUBO
    )

    high_bf = (
        int(ekubo_single_live["live_deposit_pool_assessment"]["breakeven_base_fee_wei"], 10)
        + 10_000 * LIVE_DEPOSIT_REGIME_GWEI
    )
    unprofitable_high_bf = analyze_live_deposit_regime(
        base_probe,
        base_pools,
        live_deposit_pool_wei=_W58_REGIME_WAVE55_DP_WEI,
        base_fee_wei_override=high_bf,
        ekubo_per_crossed_tick_gas=_W58_REGIME_CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=_W58_REGIME_CALIBRATED_TICK_GAS,
        allow_python_fallback=True,
        perf_counter_ns=_w58_fixed_perf_counter(110),
    )
    assert verify_live_deposit_regime_report(unprofitable_high_bf) is True
    assert (
        unprofitable_high_bf["live_deposit_pool_assessment"]["live_actionability"]
        == LIVE_DEPOSIT_REGIME_ACT_UNPROFITABLE
    )

    zero_deposit_pool = analyze_live_deposit_regime(
        base_probe,
        base_pools,
        live_deposit_pool_wei=0,
        ekubo_per_crossed_tick_gas=0,
        wsteth_per_crossed_tick_gas=0,
        allow_python_fallback=True,
        perf_counter_ns=_w58_fixed_perf_counter(75),
    )
    assert verify_live_deposit_regime_report(zero_deposit_pool) is True
    assert (
        zero_deposit_pool["live_deposit_pool_assessment"]["live_actionability"]
        == LIVE_DEPOSIT_REGIME_ACT_ZERO_DP
    )

    return {
        "dual_2tx_live_calibrated": dual_2tx_live_calibrated,
        "ekubo_single_live": ekubo_single_live,
        "unprofitable_high_bf": unprofitable_high_bf,
        "zero_deposit_pool": zero_deposit_pool,
    }


def test_opportunity_radar_ingests_wave58_30th_live_deposit_regime(tmp_path: Path) -> None:
    """Wave 58 expands parser flags 29 -> 30 & manifest keys 38 -> 39 with full verification."""
    regime_samples = _sample_wave58_live_deposit_regime_reports()
    joint_samples = _sample_wave57_saturn_joint_watch_reports(tmp_path)

    # 1. Verify parser exposes all 30 optional artifact flags (9 base + 30 = 39 manifest keys max).
    parser_flags = [
        opt
        for action in radar_mod.build_parser()._actions
        for opt in action.option_strings
        if opt.endswith("-json")
    ]
    assert len(parser_flags) >= 30
    assert "--reth-live-deposit-regime-json" in parser_flags

    # 2. Ingest 30th alongside 29th and verify manifest expands cleanly by +1 key (38 -> 39 max).
    joint_path = tmp_path / "saturn_joint_watch_29.json"
    joint_path.write_bytes(canonical_json(joint_samples["live_activity_t2"]))
    regime_path = tmp_path / "live_deposit_regime_30.json"
    regime_path.write_bytes(canonical_json(regime_samples["dual_2tx_live_calibrated"]))

    out_29 = tmp_path / "radar-w58-with-29th-only"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_29),
                "--now-ms",
                "1795800000000",
                "--bench-iters",
                "5",
                "--reth-saturn-joint-watch-json",
                str(joint_path),
            ]
        )
        == 0
    )
    manifest_29 = json.loads((out_29 / "evidence_manifest.json").read_bytes())

    out_30 = tmp_path / "radar-w58-with-29th-and-30th"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_30),
                "--now-ms",
                "1795800000000",
                "--bench-iters",
                "5",
                "--reth-saturn-joint-watch-json",
                str(joint_path),
                "--reth-live-deposit-regime-json",
                str(regime_path),
            ]
        )
        == 0
    )
    manifest_30 = json.loads((out_30 / "evidence_manifest.json").read_bytes())
    report_30 = json.loads((out_30 / "radar_report.json").read_bytes())
    assert len(manifest_30) == len(manifest_29) + 1
    assert (
        manifest_30["reth_live_deposit_regime_sha256"]
        == regime_samples["dual_2tx_live_calibrated"]["report_sha256"]
    )

    # Verify all 55 fields in the extracted 30th summary section, zero floats, locked flags.
    sec = report_30["reth_live_deposit_regime"]
    src = regime_samples["dual_2tx_live_calibrated"]
    assert sec["available"] is True
    assert sec["schema"] == LIVE_DEPOSIT_REGIME_SCHEMA
    assert sec["report_sha256"] == src["report_sha256"]
    assert sec["capture_mode"] == LIVE_DEPOSIT_REGIME_CAPTURE_LIVE
    assert sec["compute_backend"] == src["provenance"]["compute_backend"]
    assert sec["python_parity_verified"] is False
    assert sec["deposit_pool_source"] == LIVE_DEPOSIT_REGIME_DP_SRC_LIVE
    assert sec["deposit_pool_address"] == src["provenance"]["deposit_pool_address"]
    assert sec["capture_requests_used"] == 4
    assert sec["rpc_cost_usd_micros"] == 0
    assert sec["block_number"] == _W58_REGIME_PINNED_BLOCK
    assert sec["same_block_verified"] is True
    assert sec["dynamic_tick_gas_enabled"] is True
    assert sec["ekubo_per_crossed_tick_gas"] == _W58_REGIME_CALIBRATED_TICK_GAS
    assert sec["wsteth_per_crossed_tick_gas"] == _W58_REGIME_CALIBRATED_TICK_GAS
    assert sec["ekubo_0d_gas"] == src["gas_model"]["ekubo_0d_gas"]
    assert sec["wsteth_two_hop_0d_gas"] == src["gas_model"]["wsteth_two_hop_0d_gas"]
    assert sec["sequential_2tx_gas"] == src["gas_model"]["sequential_2tx_gas"]
    assert sec["live_deposit_pool_wei"] == str(72 * LIVE_DEPOSIT_REGIME_WAD)
    assert sec["live_actionability"] == LIVE_DEPOSIT_REGIME_ACT_DUAL_2TX
    assert sec["live_winner"] == "dual_deep_sequential_2tx"
    assert int(sec["live_net_profit_wei"], 10) > 0
    assert int(sec["dual_2tx_gain_vs_best_single_wei"], 10) > 0
    assert int(sec["dual_2tx_gain_vs_best_single_wei"], 10) == int(
        sec["dual_2tx_net_profit_wei"], 10
    ) - int(sec["best_single_tx_net_profit_wei"], 10)
    assert sec["dual_vs_single_crossover_base_fee_wei"] is not None
    assert sec["smallest_profitable_reference_deposit_wei"] is not None
    assert sec["smallest_dual_2tx_winning_reference_deposit_wei"] is not None
    assert sec["frontier_cell_count"] == sec["deposit_size_count"] * sec["base_fee_count"]
    assert (
        sec["dual_2tx_winning_frontier_cell_count"]
        + sec["ekubo_winning_frontier_cell_count"]
        + sec["wsteth_winning_frontier_cell_count"]
        + sec["unprofitable_frontier_cell_count"]
        == sec["frontier_cell_count"]
    )
    assert sec["rust_eval_elapsed_us"] == 125
    assert sec["shadow_only"] is True
    assert sec["observation_only"] is True
    assert sec["execution_eligible"] is False
    assert sec["release_permitted"] is False
    assert sec["promotion_evaluated"] is False
    assert sec["counts_toward_direct_5bps_gate"] is False
    assert all(type(v) is not float for v in sec.values())

    # 3. Alternate variants (ekubo_single_live, unprofitable_high_bf, zero_deposit_pool) ingest.
    for variant_name, expected_act in (
        ("ekubo_single_live", LIVE_DEPOSIT_REGIME_ACT_SINGLE_EKUBO),
        ("unprofitable_high_bf", LIVE_DEPOSIT_REGIME_ACT_UNPROFITABLE),
        ("zero_deposit_pool", LIVE_DEPOSIT_REGIME_ACT_ZERO_DP),
    ):
        rp = tmp_path / f"live_deposit_regime_{variant_name}.json"
        rp.write_bytes(canonical_json(regime_samples[variant_name]))
        out_var = tmp_path / f"radar-w58-{variant_name}"
        assert (
            radar_main(
                [
                    "--mode",
                    "synthetic",
                    "--out",
                    str(out_var),
                    "--now-ms",
                    "1795800000000",
                    "--bench-iters",
                    "5",
                    "--reth-live-deposit-regime-json",
                    str(rp),
                ]
            )
            == 0
        )
        rep_var = json.loads((out_var / "radar_report.json").read_bytes())
        assert rep_var["reth_live_deposit_regime"]["live_actionability"] == expected_act

    # 4. Legacy Wave 57 omission: omitting 30th flag keeps keys cleanly absent.
    assert "reth_live_deposit_regime_sha256" not in manifest_29
    report_29 = json.loads((out_29 / "radar_report.json").read_bytes())
    assert "reth_live_deposit_regime" not in report_29


@pytest.mark.parametrize(
    "tamper_case",
    [
        "missing_file",
        "bad_sha256",
        "missing_report_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_release_permitted",
        "unlock_promotion_evaluated",
        "unlock_direct_gate",
        "shadow_false",
        "observation_only_false",
        "nonzero_rpc_cost",
        "float_rust_eval_elapsed_us",
        "float_ekubo_0d_gas",
        "resealed_live_actionability_mismatch",
        "resealed_frontier_cell_count_mismatch",
        "resealed_dynamic_tick_gas_flag_mismatch",
        "resealed_dual_gain_arithmetic",
        "resealed_breakeven_mismatch",
    ],
)
def test_opportunity_radar_refuses_tampered_wave58_live_deposit_regime(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    samples = _sample_wave58_live_deposit_regime_reports()
    report = copy.deepcopy(samples["dual_2tx_live_calibrated"])
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    artifact_path = tmp_path / f"bad_w58_regime_{tamper_case}.json"

    if tamper_case == "missing_file":
        pass
    elif tamper_case == "bad_sha256":
        report["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(report))
    elif tamper_case == "missing_report_sha256":
        artifact_path.write_bytes(canonical_json(body))
    elif tamper_case == "float_rust_eval_elapsed_us":
        raw = canonical_json(report)
        artifact_path.write_bytes(
            raw.replace(b'"rust_eval_elapsed_us":125', b'"rust_eval_elapsed_us":125.5', 1)
        )
    elif tamper_case == "float_ekubo_0d_gas":
        raw = canonical_json(report)
        ek_gas = report["gas_model"]["ekubo_0d_gas"]
        artifact_path.write_bytes(
            raw.replace(
                f'"ekubo_0d_gas":{ek_gas}'.encode(),
                f'"ekubo_0d_gas":{ek_gas}.5'.encode(),
                1,
            )
        )
    else:
        if tamper_case == "bad_schema":
            body["schema"] = "oasis.reth-live-deposit-regime.v99"
        elif tamper_case == "unlock_execution_eligible":
            body["execution_eligible"] = True
        elif tamper_case == "unlock_release_permitted":
            body["release_permitted"] = True
        elif tamper_case == "unlock_promotion_evaluated":
            body["promotion_evaluated"] = True
        elif tamper_case == "unlock_direct_gate":
            body["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "shadow_false":
            body["shadow_only"] = False
        elif tamper_case == "observation_only_false":
            body["observation_only"] = False
        elif tamper_case == "nonzero_rpc_cost":
            body["rpc_cost_usd_micros"] = 1
        elif tamper_case == "resealed_live_actionability_mismatch":
            body["live_deposit_pool_assessment"]["live_actionability"] = (
                LIVE_DEPOSIT_REGIME_ACT_SINGLE_EKUBO
            )
            body["summary"]["live_actionability"] = LIVE_DEPOSIT_REGIME_ACT_SINGLE_EKUBO
        elif tamper_case == "resealed_frontier_cell_count_mismatch":
            body["summary"]["frontier_cell_count"] += 1
        elif tamper_case == "resealed_dynamic_tick_gas_flag_mismatch":
            body["parameters"]["dynamic_tick_gas_enabled"] = False
        elif tamper_case == "resealed_dual_gain_arithmetic":
            body["live_deposit_pool_assessment"]["dual_2tx_gain_vs_best_single_wei"] = str(
                int(body["live_deposit_pool_assessment"]["dual_2tx_gain_vs_best_single_wei"], 10)
                + 1
            )
        elif tamper_case == "resealed_breakeven_mismatch":
            body["live_deposit_pool_assessment"]["breakeven_base_fee_wei"] = str(
                int(body["live_deposit_pool_assessment"]["breakeven_base_fee_wei"], 10) + 1
            )
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused_w58_regime_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795800000000",
            "--bench-iters",
            "5",
            "--reth-live-deposit-regime-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _w59_fixed_perf_counter(elapsed_us: int) -> Callable[[], int]:
    ticks = iter((2_000_000, 2_000_000 + elapsed_us * 1_000))
    return lambda: next(ticks)


def _sample_wave59_burnable_collateral_regime_reports() -> dict[str, dict[str, Any]]:
    """Build genuine sealed Wave 59 31st Saturn-1 burnable collateral regime reports."""
    split_probe = _make_w59_burnable_cl_probe(ekubo_liquidity=6_000 * LIVE_DEPOSIT_REGIME_WAD)
    deep_probe = _make_w59_burnable_cl_probe(ekubo_liquidity=60_000 * LIVE_DEPOSIT_REGIME_WAD)
    base_pools = _make_w59_burnable_wsteth_pools(multi_v4=True)
    drill = _make_w59_burnable_osaka_drill()

    saturn1_snap = _make_w59_burnable_snapshot()
    saturn1_phantom_trap_live = analyze_burnable_collateral_regime(
        split_probe,
        base_pools,
        collateral_snapshot=saturn1_snap,
        osaka_whale_drill=drill,
        ekubo_per_crossed_tick_gas=_W59_BURNABLE_CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=_W59_BURNABLE_CALIBRATED_TICK_GAS,
        allow_python_fallback=True,
        capture_mode=BURNABLE_COLLATERAL_CAPTURE_LIVE,
        capture_requests_used=10,
        capture_rpc_url_redacted="https://ethereum-rpc.publicnode.com",
        collateral_source_override=BURNABLE_COLLATERAL_SRC_LIVE,
        perf_counter_ns=_w59_fixed_perf_counter(142),
    )
    assert verify_burnable_collateral_regime_report(saturn1_phantom_trap_live) is True
    assert (
        saturn1_phantom_trap_live["immediate_burnable_assessment"]["immediate_actionability"]
        == BURNABLE_COLLATERAL_ACT_UNPROFITABLE
    )
    assert (
        saturn1_phantom_trap_live["phantom_deposit_pool_comparison"][
            "phantom_liquidity_trap_detected"
        ]
        is True
    )
    assert (
        saturn1_phantom_trap_live["phantom_deposit_pool_comparison"][
            "legacy_stale_address_phantom_detected"
        ]
        is True
    )

    dual_2tx_snap = _make_w59_burnable_snapshot(
        resolved_dp=_W59_BURNABLE_SATURN1_DP,
        reth_eth_wei=2 * LIVE_DEPOSIT_REGIME_WAD,
        dp_balance_wei=70 * LIVE_DEPOSIT_REGIME_WAD,
        dp_excess_wei=70 * LIVE_DEPOSIT_REGIME_WAD,
        dp_node_balance_wei=0,
        legacy_excess_wei=None,
    )
    dual_2tx_excess_unlocked = analyze_burnable_collateral_regime(
        split_probe,
        base_pools,
        collateral_snapshot=dual_2tx_snap,
        osaka_whale_drill=drill,
        ekubo_per_crossed_tick_gas=_W59_BURNABLE_CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=_W59_BURNABLE_CALIBRATED_TICK_GAS,
        allow_python_fallback=True,
        capture_mode=BURNABLE_COLLATERAL_CAPTURE_OFFLINE,
        capture_requests_used=0,
        perf_counter_ns=_w59_fixed_perf_counter(118),
    )
    assert verify_burnable_collateral_regime_report(dual_2tx_excess_unlocked) is True
    assert (
        dual_2tx_excess_unlocked["immediate_burnable_assessment"]["immediate_actionability"]
        == BURNABLE_COLLATERAL_ACT_DUAL_2TX
    )
    assert (
        dual_2tx_excess_unlocked["phantom_deposit_pool_comparison"][
            "phantom_liquidity_trap_detected"
        ]
        is False
    )

    ekubo_single_legacy_not_upgraded = analyze_burnable_collateral_regime(
        deep_probe,
        base_pools,
        resolved_deposit_pool_address=BURNABLE_COLLATERAL_LEGACY_DP,
        reth_contract_eth_balance_wei=1 * LIVE_DEPOSIT_REGIME_WAD,
        deposit_pool_balance_wei=15 * LIVE_DEPOSIT_REGIME_WAD,
        deposit_pool_excess_balance_wei=15 * LIVE_DEPOSIT_REGIME_WAD,
        reth_total_collateral_wei=16 * LIVE_DEPOSIT_REGIME_WAD,
        deposit_pool_node_balance_wei=None,
        legacy_deposit_pool_excess_balance_wei=15 * LIVE_DEPOSIT_REGIME_WAD,
        osaka_whale_drill=drill,
        ekubo_per_crossed_tick_gas=_W59_BURNABLE_CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=_W59_BURNABLE_CALIBRATED_TICK_GAS,
        allow_python_fallback=True,
        perf_counter_ns=_w59_fixed_perf_counter(95),
    )
    assert verify_burnable_collateral_regime_report(ekubo_single_legacy_not_upgraded) is True
    assert (
        ekubo_single_legacy_not_upgraded["immediate_burnable_assessment"]["immediate_actionability"]
        == BURNABLE_COLLATERAL_ACT_SINGLE_EKUBO
    )
    assert (
        ekubo_single_legacy_not_upgraded["collateral_state"]["deposit_pool_upgraded_from_legacy"]
        is False
    )

    zero_burnable_static_tick_gas = analyze_burnable_collateral_regime(
        split_probe,
        base_pools,
        resolved_deposit_pool_address=_W59_BURNABLE_SATURN1_DP,
        reth_contract_eth_balance_wei=0,
        deposit_pool_balance_wei=_W59_BURNABLE_DP_BAL_WEI,
        deposit_pool_excess_balance_wei=0,
        reth_total_collateral_wei=0,
        deposit_pool_node_balance_wei=_W59_BURNABLE_DP_NODE_WEI,
        legacy_deposit_pool_excess_balance_wei=_W59_BURNABLE_LEGACY_EXCESS_WEI,
        ekubo_per_crossed_tick_gas=0,
        wsteth_per_crossed_tick_gas=0,
        allow_python_fallback=True,
        perf_counter_ns=_w59_fixed_perf_counter(81),
    )
    assert verify_burnable_collateral_regime_report(zero_burnable_static_tick_gas) is True
    assert (
        zero_burnable_static_tick_gas["immediate_burnable_assessment"]["immediate_actionability"]
        == BURNABLE_COLLATERAL_ACT_ZERO
    )

    return {
        "saturn1_phantom_trap_live": saturn1_phantom_trap_live,
        "dual_2tx_excess_unlocked": dual_2tx_excess_unlocked,
        "ekubo_single_legacy_not_upgraded": ekubo_single_legacy_not_upgraded,
        "zero_burnable_static_tick_gas": zero_burnable_static_tick_gas,
    }


def test_opportunity_radar_ingests_wave59_31st_burnable_collateral_regime(
    tmp_path: Path,
) -> None:
    """Wave 59 expands parser flags 30 -> 31 & manifest keys 39 -> 40 with full verification."""
    burnable_samples = _sample_wave59_burnable_collateral_regime_reports()
    regime_samples = _sample_wave58_live_deposit_regime_reports()

    # 1. Verify parser exposes all 31 optional artifact flags (9 base + 31 = 40 manifest keys max).
    parser_flags = [
        opt
        for action in radar_mod.build_parser()._actions
        for opt in action.option_strings
        if opt.endswith("-json")
    ]
    assert len(parser_flags) >= 31
    assert "--reth-burnable-collateral-regime-json" in parser_flags

    # 2. Ingest 31st alongside 30th and verify manifest expands cleanly by +1 key (39 -> 40 max).
    regime_path = tmp_path / "live_deposit_regime_30.json"
    regime_path.write_bytes(canonical_json(regime_samples["dual_2tx_live_calibrated"]))
    burnable_path = tmp_path / "burnable_collateral_regime_31.json"
    burnable_path.write_bytes(canonical_json(burnable_samples["saturn1_phantom_trap_live"]))

    out_30 = tmp_path / "radar-w59-with-30th-only"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_30),
                "--now-ms",
                "1795900000000",
                "--bench-iters",
                "5",
                "--reth-live-deposit-regime-json",
                str(regime_path),
            ]
        )
        == 0
    )
    manifest_30 = json.loads((out_30 / "evidence_manifest.json").read_bytes())

    out_31 = tmp_path / "radar-w59-with-30th-and-31st"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_31),
                "--now-ms",
                "1795900000000",
                "--bench-iters",
                "5",
                "--reth-live-deposit-regime-json",
                str(regime_path),
                "--reth-burnable-collateral-regime-json",
                str(burnable_path),
            ]
        )
        == 0
    )
    manifest_31 = json.loads((out_31 / "evidence_manifest.json").read_bytes())
    report_31 = json.loads((out_31 / "radar_report.json").read_bytes())
    assert len(manifest_31) == len(manifest_30) + 1
    assert (
        manifest_31["reth_burnable_collateral_regime_sha256"]
        == burnable_samples["saturn1_phantom_trap_live"]["report_sha256"]
    )

    # Verify all 75 fields in the extracted 31st summary section, zero floats, locked flags.
    sec = report_31["reth_burnable_collateral_regime"]
    src = burnable_samples["saturn1_phantom_trap_live"]
    assert len(sec) == 75
    assert sec["available"] is True
    assert sec["schema"] == BURNABLE_COLLATERAL_REGIME_SCHEMA
    assert sec["report_sha256"] == src["report_sha256"]
    assert sec["capture_mode"] == BURNABLE_COLLATERAL_CAPTURE_LIVE
    assert sec["compute_backend"] == src["provenance"]["compute_backend"]
    assert sec["python_parity_verified"] is False
    assert sec["collateral_source"] == BURNABLE_COLLATERAL_SRC_LIVE
    assert sec["capture_requests_used"] == 10
    assert sec["rpc_cost_usd_micros"] == 0
    assert sec["block_number"] == _W59_BURNABLE_BLOCK
    assert sec["same_block_verified"] is True
    assert sec["dynamic_tick_gas_enabled"] is True
    assert sec["ekubo_per_crossed_tick_gas"] == _W59_BURNABLE_CALIBRATED_TICK_GAS
    assert sec["wsteth_per_crossed_tick_gas"] == _W59_BURNABLE_CALIBRATED_TICK_GAS
    assert sec["ekubo_0d_gas"] == src["gas_model"]["ekubo_0d_gas"]
    assert sec["wsteth_two_hop_0d_gas"] == src["gas_model"]["wsteth_two_hop_0d_gas"]
    assert sec["sequential_2tx_gas"] == src["gas_model"]["sequential_2tx_gas"]
    assert sec["rocket_storage_address"] == BURNABLE_COLLATERAL_ROCKET_STORAGE
    assert sec["resolved_deposit_pool_address"] == _W59_BURNABLE_SATURN1_DP
    assert sec["legacy_deposit_pool_address"] == BURNABLE_COLLATERAL_LEGACY_DP
    assert sec["deposit_pool_upgraded_from_legacy"] is True
    assert sec["reth_token_address"] == BURNABLE_COLLATERAL_RETH_TOKEN
    assert sec["reth_contract_eth_balance_wei"] == str(_W59_BURNABLE_RETH_ETH_WEI)
    assert sec["deposit_pool_balance_wei"] == str(_W59_BURNABLE_DP_BAL_WEI)
    assert sec["deposit_pool_excess_balance_wei"] == "0"
    assert sec["deposit_pool_node_balance_wei"] == str(_W59_BURNABLE_DP_NODE_WEI)
    assert sec["reth_total_collateral_wei"] == str(_W59_BURNABLE_RETH_ETH_WEI)
    assert sec["conservation_verified"] is True
    assert sec["queue_locked_deposit_pool_wei"] == str(_W59_BURNABLE_DP_BAL_WEI)
    assert sec["immediately_burnable_eth_wei"] == str(_W59_BURNABLE_RETH_ETH_WEI)
    assert sec["legacy_deposit_pool_excess_balance_wei"] == str(_W59_BURNABLE_LEGACY_EXCESS_WEI)
    assert sec["legacy_excess_phantom_wei"] == str(_W59_BURNABLE_LEGACY_EXCESS_WEI)
    assert sec["immediate_actionability"] == BURNABLE_COLLATERAL_ACT_UNPROFITABLE
    assert sec["live_winner"] == "none_profitable"
    assert sec["live_net_profit_wei"] == "0"
    assert sec["phantom_liquidity_trap_detected"] is True
    assert int(sec["phantom_profit_overstatement_wei"], 10) > 0
    assert sec["phantom_profit_overstatement_wei"] == sec["naive_deposit_pool_net_profit_wei"]
    assert sec["legacy_stale_address_phantom_detected"] is True
    assert sec["naive_deposit_pool_winner"] != "none_profitable"
    assert sec["smallest_profitable_megapool_inflow_wei"] is not None
    assert sec["smallest_dual_2tx_winning_megapool_inflow_wei"] is not None
    assert sec["frontier_cell_count"] == sec["size_count"] * sec["base_fee_count"]
    assert (
        sec["dual_2tx_winning_frontier_cell_count"]
        + sec["ekubo_winning_frontier_cell_count"]
        + sec["wsteth_winning_frontier_cell_count"]
        + sec["unprofitable_frontier_cell_count"]
        == sec["frontier_cell_count"]
    )
    assert sec["rust_eval_elapsed_us"] == 142
    assert sec["shadow_only"] is True
    assert sec["observation_only"] is True
    assert sec["execution_eligible"] is False
    assert sec["release_permitted"] is False
    assert sec["promotion_evaluated"] is False
    assert sec["counts_toward_direct_5bps_gate"] is False
    assert all(type(v) is not float for v in sec.values())

    # 3. Alternate variants ingest cleanly.
    for variant_name, expected_act in (
        ("dual_2tx_excess_unlocked", BURNABLE_COLLATERAL_ACT_DUAL_2TX),
        ("ekubo_single_legacy_not_upgraded", BURNABLE_COLLATERAL_ACT_SINGLE_EKUBO),
        ("zero_burnable_static_tick_gas", BURNABLE_COLLATERAL_ACT_ZERO),
    ):
        bp = tmp_path / f"burnable_collateral_regime_{variant_name}.json"
        bp.write_bytes(canonical_json(burnable_samples[variant_name]))
        out_var = tmp_path / f"radar-w59-{variant_name}"
        assert (
            radar_main(
                [
                    "--mode",
                    "synthetic",
                    "--out",
                    str(out_var),
                    "--now-ms",
                    "1795900000000",
                    "--bench-iters",
                    "5",
                    "--reth-burnable-collateral-regime-json",
                    str(bp),
                ]
            )
            == 0
        )
        rep_var = json.loads((out_var / "radar_report.json").read_bytes())
        assert rep_var["reth_burnable_collateral_regime"]["immediate_actionability"] == expected_act

    # 4. Legacy Wave 58 omission: omitting 31st flag keeps keys cleanly absent.
    assert "reth_burnable_collateral_regime_sha256" not in manifest_30
    report_30 = json.loads((out_30 / "radar_report.json").read_bytes())
    assert "reth_burnable_collateral_regime" not in report_30


@pytest.mark.parametrize(
    "tamper_case",
    [
        "missing_file",
        "bad_sha256",
        "missing_report_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_release_permitted",
        "unlock_promotion_evaluated",
        "unlock_direct_gate",
        "shadow_false",
        "observation_only_false",
        "nonzero_rpc_cost",
        "float_rust_eval_elapsed_us",
        "float_ekubo_0d_gas",
        "resealed_conservation_total_mismatch",
        "resealed_queue_lock_mismatch",
        "resealed_phantom_overstatement_mismatch",
        "resealed_phantom_trap_flag_mismatch",
        "resealed_legacy_stale_flag_mismatch",
        "resealed_upgraded_flag_mismatch",
        "resealed_immediate_actionability_mismatch",
        "resealed_frontier_cell_count_mismatch",
        "resealed_dynamic_tick_gas_flag_mismatch",
    ],
)
def test_opportunity_radar_refuses_tampered_wave59_burnable_collateral_regime(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    samples = _sample_wave59_burnable_collateral_regime_reports()
    report = copy.deepcopy(samples["saturn1_phantom_trap_live"])
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    artifact_path = tmp_path / f"bad_w59_burnable_{tamper_case}.json"

    if tamper_case == "missing_file":
        pass
    elif tamper_case == "bad_sha256":
        report["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(report))
    elif tamper_case == "missing_report_sha256":
        artifact_path.write_bytes(canonical_json(body))
    elif tamper_case == "float_rust_eval_elapsed_us":
        raw = canonical_json(report)
        artifact_path.write_bytes(
            raw.replace(b'"rust_eval_elapsed_us":142', b'"rust_eval_elapsed_us":142.5', 1)
        )
    elif tamper_case == "float_ekubo_0d_gas":
        raw = canonical_json(report)
        ek_gas = report["gas_model"]["ekubo_0d_gas"]
        artifact_path.write_bytes(
            raw.replace(
                f'"ekubo_0d_gas":{ek_gas}'.encode(),
                f'"ekubo_0d_gas":{ek_gas}.5'.encode(),
                1,
            )
        )
    else:
        if tamper_case == "bad_schema":
            body["schema"] = "oasis.reth-burnable-collateral-regime.v99"
        elif tamper_case == "unlock_execution_eligible":
            body["execution_eligible"] = True
        elif tamper_case == "unlock_release_permitted":
            body["release_permitted"] = True
        elif tamper_case == "unlock_promotion_evaluated":
            body["promotion_evaluated"] = True
        elif tamper_case == "unlock_direct_gate":
            body["counts_toward_direct_5bps_gate"] = True
        elif tamper_case == "shadow_false":
            body["shadow_only"] = False
        elif tamper_case == "observation_only_false":
            body["observation_only"] = False
        elif tamper_case == "nonzero_rpc_cost":
            body["rpc_cost_usd_micros"] = 1
        elif tamper_case == "resealed_conservation_total_mismatch":
            body["collateral_state"]["reth_total_collateral_wei"] = str(
                int(body["collateral_state"]["reth_total_collateral_wei"], 10) + 1
            )
        elif tamper_case == "resealed_queue_lock_mismatch":
            body["collateral_state"]["queue_locked_deposit_pool_wei"] = str(
                int(body["collateral_state"]["queue_locked_deposit_pool_wei"], 10) - 1
            )
        elif tamper_case == "resealed_phantom_overstatement_mismatch":
            body["phantom_deposit_pool_comparison"]["phantom_profit_overstatement_wei"] = str(
                int(
                    body["phantom_deposit_pool_comparison"]["phantom_profit_overstatement_wei"],
                    10,
                )
                + 1
            )
        elif tamper_case == "resealed_phantom_trap_flag_mismatch":
            body["phantom_deposit_pool_comparison"]["phantom_liquidity_trap_detected"] = False
            body["summary"]["phantom_liquidity_trap_detected"] = False
        elif tamper_case == "resealed_legacy_stale_flag_mismatch":
            body["phantom_deposit_pool_comparison"]["legacy_stale_address_phantom_detected"] = False
            body["summary"]["legacy_stale_address_phantom_detected"] = False
        elif tamper_case == "resealed_upgraded_flag_mismatch":
            body["collateral_state"]["deposit_pool_upgraded_from_legacy"] = False
            body["summary"]["deposit_pool_upgraded_from_legacy"] = False
        elif tamper_case == "resealed_immediate_actionability_mismatch":
            body["immediate_burnable_assessment"]["immediate_actionability"] = (
                BURNABLE_COLLATERAL_ACT_SINGLE_EKUBO
            )
            body["summary"]["immediate_actionability"] = BURNABLE_COLLATERAL_ACT_SINGLE_EKUBO
        elif tamper_case == "resealed_frontier_cell_count_mismatch":
            body["summary"]["frontier_cell_count"] += 1
        elif tamper_case == "resealed_dynamic_tick_gas_flag_mismatch":
            body["parameters"]["dynamic_tick_gas_enabled"] = False
        artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused_w59_burnable_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1795900000000",
            "--bench-iters",
            "5",
            "--reth-burnable-collateral-regime-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def test_wave61_30th_and_31st_optional_min_dual_leg_reth_wei_ingestion_and_byte_parity(
    tmp_path: Path,
) -> None:
    """Wave 61 ingests optional min_dual_leg_reth_wei on 30th & 31st while keeping legacy exact."""
    split_probe_30 = _make_w58_regime_cl_probe(ekubo_liquidity=6_000 * LIVE_DEPOSIT_REGIME_WAD)
    pools_30 = _make_w58_regime_wsteth_pools(multi_v4=True)
    drill_30 = _make_w58_regime_osaka_drill()

    split_probe_31 = _make_w59_burnable_cl_probe(ekubo_liquidity=6_000 * LIVE_DEPOSIT_REGIME_WAD)
    pools_31 = _make_w59_burnable_wsteth_pools(multi_v4=True)
    drill_31 = _make_w59_burnable_osaka_drill()
    dual_snap_31 = _make_w59_burnable_snapshot(
        resolved_dp=_W59_BURNABLE_SATURN1_DP,
        reth_eth_wei=2 * LIVE_DEPOSIT_REGIME_WAD,
        dp_balance_wei=70 * LIVE_DEPOSIT_REGIME_WAD,
        dp_excess_wei=70 * LIVE_DEPOSIT_REGIME_WAD,
        dp_node_balance_wei=0,
        legacy_excess_wei=None,
    )

    floor_01_reth = 100_000_000_000_000_000  # 0.1 rETH
    floor_sub_micro = 500

    # 1. Legacy (floor == 0 / omitted): key completely absent and radar_report.json is byte-stable.
    legacy_30 = analyze_live_deposit_regime(
        split_probe_30,
        pools_30,
        live_deposit_pool_wei=72 * LIVE_DEPOSIT_REGIME_WAD,
        osaka_whale_drill=drill_30,
        ekubo_per_crossed_tick_gas=_W58_REGIME_CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=_W58_REGIME_CALIBRATED_TICK_GAS,
        allow_python_fallback=True,
        capture_mode=LIVE_DEPOSIT_REGIME_CAPTURE_LIVE,
        capture_requests_used=4,
        capture_rpc_url_redacted="https://ethereum-rpc.publicnode.com",
        deposit_pool_source_override=LIVE_DEPOSIT_REGIME_DP_SRC_LIVE,
        perf_counter_ns=_w58_fixed_perf_counter(125),
    )
    legacy_31 = analyze_burnable_collateral_regime(
        split_probe_31,
        pools_31,
        collateral_snapshot=dual_snap_31,
        osaka_whale_drill=drill_31,
        ekubo_per_crossed_tick_gas=_W59_BURNABLE_CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=_W59_BURNABLE_CALIBRATED_TICK_GAS,
        allow_python_fallback=True,
        capture_mode=BURNABLE_COLLATERAL_CAPTURE_OFFLINE,
        capture_requests_used=0,
        perf_counter_ns=_w59_fixed_perf_counter(118),
    )
    assert "min_dual_leg_reth_wei" not in legacy_30["parameters"]
    assert "min_dual_leg_reth_wei" not in legacy_31["parameters"]

    leg_30_path = tmp_path / "w61_legacy_30.json"
    leg_31_path = tmp_path / "w61_legacy_31.json"
    leg_30_path.write_bytes(canonical_json(legacy_30))
    leg_31_path.write_bytes(canonical_json(legacy_31))

    out_legacy_a = tmp_path / "radar-w61-legacy-a"
    out_legacy_b = tmp_path / "radar-w61-legacy-b"
    for out_dir in (out_legacy_a, out_legacy_b):
        assert (
            radar_main(
                [
                    "--mode",
                    "synthetic",
                    "--out",
                    str(out_dir),
                    "--now-ms",
                    "1796100000000",
                    "--bench-iters",
                    "5",
                    "--reth-live-deposit-regime-json",
                    str(leg_30_path),
                    "--reth-burnable-collateral-regime-json",
                    str(leg_31_path),
                ]
            )
            == 0
        )
    raw_a = (out_legacy_a / "radar_report.json").read_bytes()
    raw_b = (out_legacy_b / "radar_report.json").read_bytes()
    legacy_report = json.loads(raw_a)
    legacy_report_b = json.loads(raw_b)
    assert canonical_json(legacy_report["reth_live_deposit_regime"]) == canonical_json(
        legacy_report_b["reth_live_deposit_regime"]
    )
    assert canonical_json(legacy_report["reth_burnable_collateral_regime"]) == canonical_json(
        legacy_report_b["reth_burnable_collateral_regime"]
    )
    assert "min_dual_leg_reth_wei" not in legacy_report["reth_live_deposit_regime"]
    assert "min_dual_leg_reth_wei" not in legacy_report["reth_burnable_collateral_regime"]
    assert len(legacy_report["reth_live_deposit_regime"]) == 55
    assert len(legacy_report["reth_burnable_collateral_regime"]) == 75

    # 2. Valid 0.1 rETH floor on BOTH 30th and 31st emits exact string key with zero floats.
    floored_30 = analyze_live_deposit_regime(
        split_probe_30,
        pools_30,
        live_deposit_pool_wei=72 * LIVE_DEPOSIT_REGIME_WAD,
        osaka_whale_drill=drill_30,
        ekubo_per_crossed_tick_gas=_W58_REGIME_CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=_W58_REGIME_CALIBRATED_TICK_GAS,
        min_dual_leg_reth_wei=floor_01_reth,
        allow_python_fallback=True,
        capture_mode=LIVE_DEPOSIT_REGIME_CAPTURE_LIVE,
        capture_requests_used=4,
        capture_rpc_url_redacted="https://ethereum-rpc.publicnode.com",
        deposit_pool_source_override=LIVE_DEPOSIT_REGIME_DP_SRC_LIVE,
        perf_counter_ns=_w58_fixed_perf_counter(125),
    )
    floored_31 = analyze_burnable_collateral_regime(
        split_probe_31,
        pools_31,
        collateral_snapshot=dual_snap_31,
        osaka_whale_drill=drill_31,
        ekubo_per_crossed_tick_gas=_W59_BURNABLE_CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=_W59_BURNABLE_CALIBRATED_TICK_GAS,
        min_dual_leg_reth_wei=floor_01_reth,
        allow_python_fallback=True,
        capture_mode=BURNABLE_COLLATERAL_CAPTURE_OFFLINE,
        capture_requests_used=0,
        perf_counter_ns=_w59_fixed_perf_counter(118),
    )
    assert verify_live_deposit_regime_report(floored_30) is True
    assert verify_burnable_collateral_regime_report(floored_31) is True
    assert floored_30["parameters"]["min_dual_leg_reth_wei"] == str(floor_01_reth)
    assert floored_31["parameters"]["min_dual_leg_reth_wei"] == str(floor_01_reth)

    f30_path = tmp_path / "w61_floor_01_30.json"
    f31_path = tmp_path / "w61_floor_01_31.json"
    f30_path.write_bytes(canonical_json(floored_30))
    f31_path.write_bytes(canonical_json(floored_31))

    out_floor = tmp_path / "radar-w61-floor-01"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_floor),
                "--now-ms",
                "1796100000000",
                "--bench-iters",
                "5",
                "--reth-live-deposit-regime-json",
                str(f30_path),
                "--reth-burnable-collateral-regime-json",
                str(f31_path),
            ]
        )
        == 0
    )
    floor_report = json.loads((out_floor / "radar_report.json").read_bytes())
    sec_30 = floor_report["reth_live_deposit_regime"]
    sec_31 = floor_report["reth_burnable_collateral_regime"]
    assert len(sec_30) == 56
    assert len(sec_31) == 76
    assert sec_30["min_dual_leg_reth_wei"] == "100000000000000000"
    assert sec_31["min_dual_leg_reth_wei"] == "100000000000000000"
    for sec in (sec_30, sec_31):
        assert sec["execution_eligible"] is False
        assert sec["release_permitted"] is False
        assert sec["promotion_evaluated"] is False
        assert sec["counts_toward_direct_5bps_gate"] is False
        assert all(type(v) is not float for v in sec.values())

    # 3. Sub-10**12 wei floor (500 wei) ingests cleanly on both 30th & 31st.
    sub_30 = analyze_live_deposit_regime(
        split_probe_30,
        pools_30,
        live_deposit_pool_wei=72 * LIVE_DEPOSIT_REGIME_WAD,
        osaka_whale_drill=drill_30,
        ekubo_per_crossed_tick_gas=_W58_REGIME_CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=_W58_REGIME_CALIBRATED_TICK_GAS,
        min_dual_leg_reth_wei=floor_sub_micro,
        allow_python_fallback=True,
        perf_counter_ns=_w58_fixed_perf_counter(101),
    )
    sub_31 = analyze_burnable_collateral_regime(
        split_probe_31,
        pools_31,
        collateral_snapshot=dual_snap_31,
        osaka_whale_drill=drill_31,
        ekubo_per_crossed_tick_gas=_W59_BURNABLE_CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=_W59_BURNABLE_CALIBRATED_TICK_GAS,
        min_dual_leg_reth_wei=floor_sub_micro,
        allow_python_fallback=True,
        perf_counter_ns=_w59_fixed_perf_counter(102),
    )
    s30_path = tmp_path / "w61_floor_500_30.json"
    s31_path = tmp_path / "w61_floor_500_31.json"
    s30_path.write_bytes(canonical_json(sub_30))
    s31_path.write_bytes(canonical_json(sub_31))
    assert radar_mod._ingest_reth_live_deposit_regime(s30_path)["min_dual_leg_reth_wei"] == "500"
    assert (
        radar_mod._ingest_reth_burnable_collateral_regime(s31_path)["min_dual_leg_reth_wei"]
        == "500"
    )


@pytest.mark.parametrize("section_kind", ["30th_live_deposit", "31st_burnable_collateral"])
@pytest.mark.parametrize(
    "bad_floor",
    [
        "0",
        "-1",
        "0100000000000000000",
        100_000_000_000_000_000,
        str(MAX_MIN_DUAL_LEG_RETH_WEI + 1),
        str(50 * LIVE_DEPOSIT_REGIME_WAD),  # resealed floor > max_burn/2 conflicts with dual_2tx
    ],
)
def test_wave61_opportunity_radar_refuses_tampered_min_dual_leg_reth_wei(
    tmp_path: Path,
    section_kind: str,
    bad_floor: Any,
) -> None:
    """Tampered min_dual_leg_reth_wei in 30th or 31st upstream artifacts fails closed (exit 2)."""
    if section_kind == "30th_live_deposit":
        src = copy.deepcopy(
            _sample_wave58_live_deposit_regime_reports()["dual_2tx_live_calibrated"]
        )
        cli_flag = "--reth-live-deposit-regime-json"
    else:
        src = copy.deepcopy(
            _sample_wave59_burnable_collateral_regime_reports()["dual_2tx_excess_unlocked"]
        )
        cli_flag = "--reth-burnable-collateral-regime-json"

    body = {k: v for k, v in src.items() if k != "report_sha256"}
    body["parameters"]["min_dual_leg_reth_wei"] = bad_floor
    artifact_path = tmp_path / f"bad_w61_{section_kind}.json"
    artifact_path.write_bytes(_seal_report(body))

    out_dir = tmp_path / f"refused_w61_{section_kind}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1796100000000",
            "--bench-iters",
            "5",
            cli_flag,
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _sample_wave62_saturn_exit_settlement_forecast_reports(
    tmp_path: Path,
) -> dict[str, dict[str, Any]]:
    """Build deterministic verified Wave 62 32nd-artifact reports grounded in block 26,759,161."""
    eth = 10**18
    cl_dir = tmp_path / "_w62_cl_artifacts"
    cl_dir.mkdir(parents=True, exist_ok=True)
    cal_rep, _ = _build_w62_exit_cl_artifacts(cl_dir)

    snap_26759161 = copy.deepcopy(_make_w62_base_snapshot())
    assert set(snap_26759161["megapools"]) == {
        _W62_EXIT_MP_0010,
        _W62_EXIT_MP_39C3,
        _W62_EXIT_MP_3FE4,
        _W62_EXIT_MP_5061,
    }
    snap_26759161["block_number"] = 26_759_161
    snap_26759161["block_hash"] = "0x" + sha256_hex(b"mainnet-block-26759161-hash")
    snap_26759161["parent_hash"] = "0x" + sha256_hex(b"mainnet-block-26759160-parent")
    snap_26759161["block_timestamp"] = 1_798_827_719
    snap_26759161["base_fee_wei"] = "248900000"
    snap_26759161["collateral_state"]["reth_total_supply_eth_value_wei"] = (
        "342077668259063753772000"
    )
    snap_26759161["collateral_state"]["reth_contract_eth_balance_wei"] = "59063753772"
    snap_26759161["collateral_state"]["reth_total_collateral_wei"] = "59063753772"
    snap_26759161["collateral_state"]["reth_collateral_rate_wad"] = str(
        (eth * 59_063_753_772) // 342_077_668_259_063_753_772_000
    )

    live_rpc_evidence = [
        {
            "id": 1,
            "stage": "header",
            "method": "eth_getBlockByNumber",
            "status_code": 200,
            "request_sha256": sha256_hex(b"w62-26759161-req-1"),
            "response_sha256": sha256_hex(b"w62-26759161-resp-1"),
        },
        {
            "id": 2,
            "stage": "multicall3_batch1_storage_and_megapools",
            "method": "eth_call",
            "status_code": 200,
            "request_sha256": sha256_hex(b"w62-26759161-req-2"),
            "response_sha256": sha256_hex(b"w62-26759161-resp-2"),
        },
        {
            "id": 3,
            "stage": "multicall3_batch2_resolved_settings",
            "method": "eth_call",
            "status_code": 200,
            "request_sha256": sha256_hex(b"w62-26759161-req-3"),
            "response_sha256": sha256_hex(b"w62-26759161-resp-3"),
        },
    ]
    block_26759161_live = build_saturn_exit_settlement_forecast_report(
        snapshot=snap_26759161,
        capture_mode=SATURN_EXIT_FORECAST_CAPTURE_LIVE,
        el_requests_used=3,
        rpc_url_redacted="https://ethereum-rpc.publicnode.com",
        rpc_evidence=live_rpc_evidence,
        optional_unlock_calendar=cal_rep,
    )
    assert verify_saturn_exit_settlement_forecast_report(block_26759161_live) is True

    snap_upgraded = copy.deepcopy(snap_26759161)
    snap_upgraded["rocket_storage"]["rocket_megapool_manager_address"] = (
        "0x1111111111111111111111111111111111111411"
    )
    snap_upgraded["collateral_state"]["reth_total_supply_eth_value_wei"] = str(50_000 * eth)
    snap_upgraded["collateral_state"]["reth_contract_eth_balance_wei"] = str(10 * eth)
    snap_upgraded["collateral_state"]["reth_total_collateral_wei"] = str(160 * eth)
    snap_upgraded["collateral_state"]["reth_collateral_rate_wad"] = str(
        (eth * 10 * eth) // (50_000 * eth)
    )
    snap_upgraded["deposit_pool_state"]["deposit_pool_balance_wei"] = str(300 * eth)
    snap_upgraded["deposit_pool_state"]["deposit_pool_excess_balance_wei"] = str(150 * eth)
    snap_upgraded["deposit_pool_state"]["deposit_pool_node_balance_wei"] = None
    snap_upgraded["deposit_pool_state"]["minipool_queue_effective_capacity_wei"] = str(100 * eth)
    snap_upgraded["deposit_pool_state"]["requested_total_wei"] = str(50 * eth)
    upgraded_partial = build_saturn_exit_settlement_forecast_report(snapshot=snap_upgraded)
    assert verify_saturn_exit_settlement_forecast_report(upgraded_partial) is True

    snap_zero_target = copy.deepcopy(snap_26759161)
    snap_zero_target["protocol_settings"]["target_collateral_rate_wad"] = "0"
    rpip71_full_sweep = build_saturn_exit_settlement_forecast_report(snapshot=snap_zero_target)
    assert verify_saturn_exit_settlement_forecast_report(rpip71_full_sweep) is True

    snap_mixed_zero_exit = copy.deepcopy(snap_26759161)
    snap_mixed_zero_exit["megapools"] = {
        _W62_EXIT_MP_3FE4: snap_26759161["megapools"][_W62_EXIT_MP_3FE4],
        _W62_EXIT_MP_5061: {
            **snap_26759161["megapools"][_W62_EXIT_MP_5061],
            "exiting_validator_count": 0,
        },
    }
    mixed_zero_exit = build_saturn_exit_settlement_forecast_report(snapshot=snap_mixed_zero_exit)
    assert verify_saturn_exit_settlement_forecast_report(mixed_zero_exit) is True

    return {
        "block_26759161_live_queue_bypassed": block_26759161_live,
        "upgraded_v141_gloas_partial_sweep": upgraded_partial,
        "rpip71_zero_target_full_sweep": rpip71_full_sweep,
        "mixed_zero_exiting_megapool": mixed_zero_exit,
    }


def test_opportunity_radar_ingests_wave62_32nd_saturn_exit_settlement_forecast(
    tmp_path: Path,
) -> None:
    """Wave 62 expands parser flags 31 -> 32 & manifest keys 40 -> 41 with full verification."""
    eth = 10**18
    forecast_samples = _sample_wave62_saturn_exit_settlement_forecast_reports(tmp_path)
    burnable_samples = _sample_wave59_burnable_collateral_regime_reports()

    # 1. Parser exposes all 32 optional artifact flags (9 base + 32 = 41 manifest keys max).
    parser_flags = [
        opt
        for action in radar_mod.build_parser()._actions
        for opt in action.option_strings
        if opt.endswith("-json")
    ]
    assert len(parser_flags) >= 32
    assert "--reth-saturn-exit-settlement-forecast-json" in parser_flags

    # 2. Ingest 32nd alongside 31st and verify manifest expands cleanly by +1 key (40 -> 41 max).
    burnable_path = tmp_path / "burnable_collateral_regime_31.json"
    burnable_path.write_bytes(canonical_json(burnable_samples["saturn1_phantom_trap_live"]))
    forecast_path = tmp_path / "saturn_exit_settlement_forecast_32.json"
    forecast_path.write_bytes(
        canonical_json(forecast_samples["block_26759161_live_queue_bypassed"])
    )

    out_31 = tmp_path / "radar-w62-with-31st-only"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_31),
                "--now-ms",
                "1796200000000",
                "--bench-iters",
                "5",
                "--reth-burnable-collateral-regime-json",
                str(burnable_path),
            ]
        )
        == 0
    )
    manifest_31 = json.loads((out_31 / "evidence_manifest.json").read_bytes())

    out_32 = tmp_path / "radar-w62-with-31st-and-32nd"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_32),
                "--now-ms",
                "1796200000000",
                "--bench-iters",
                "5",
                "--reth-burnable-collateral-regime-json",
                str(burnable_path),
                "--reth-saturn-exit-settlement-forecast-json",
                str(forecast_path),
            ]
        )
        == 0
    )
    manifest_32 = json.loads((out_32 / "evidence_manifest.json").read_bytes())
    report_32 = json.loads((out_32 / "radar_report.json").read_bytes())
    assert len(manifest_32) == len(manifest_31) + 1
    assert (
        manifest_32["reth_saturn_exit_settlement_forecast_sha256"]
        == forecast_samples["block_26759161_live_queue_bypassed"]["report_sha256"]
    )

    # Verify all 54 extracted fields, real block 26,759,161 identities, zero floats, locked flags.
    sec = report_32["reth_saturn_exit_settlement_forecast"]
    src = forecast_samples["block_26759161_live_queue_bypassed"]
    assert len(sec) == 54
    assert sec["available"] is True
    assert sec["schema"] == SATURN_EXIT_SETTLEMENT_FORECAST_SCHEMA
    assert sec["report_sha256"] == src["report_sha256"]
    assert sec["forecast_binding_sha256"] == src["provenance"]["forecast_binding_sha256"]
    assert sec["capture_mode"] == SATURN_EXIT_FORECAST_CAPTURE_LIVE
    assert sec["block_number"] == 26_759_161
    assert sec["block_hash"] == src["provenance"]["block_hash"]
    assert sec["abi_version"] == SATURN_EXIT_FORECAST_ABI_V14
    assert sec["el_requests_used"] == 3
    assert sec["rpc_cost_usd_micros"] == 0
    assert sec["target_collateral_rate_wad"] == str(10**16)
    assert sec["target_collateral_eth_wei"] == "3420776682590637537720"
    assert sec["reth_contract_eth_balance_wei"] == "59063753772"
    assert sec["deposit_pool_excess_balance_wei"] == "0"
    assert sec["immediately_burnable_eth_wei"] == "59063753772"
    assert sec["collateral_shortfall_eth_wei"] == "3420776682531573783948"
    assert sec["reth_total_collateral_conservation_verified"] is True
    assert sec["buffer_accepts_direct_retention"] is True
    assert sec["deposit_pool_balance_wei"] == "24336320333442741935"
    assert sec["deposit_pool_node_balance_wei"] == str(2_808 * eth)
    assert sec["minipool_queue_effective_capacity_wei"] == "0"
    assert sec["requested_total_wei"] == str(22_464 * eth)
    assert sec["queue_total_demand_wei"] == str(22_464 * eth)
    assert sec["deposit_pool_excess_identity_verified"] is True
    assert sec["deposit_pool_is_queue_locked"] is True
    assert sec["tracked_megapool_count"] == 4
    assert sec["megapools_with_exiting_validators"] == 4
    assert sec["total_active_validator_count"] == 44 + 698 + 167 + 64
    assert sec["total_exiting_validator_count"] == 69
    assert sec["total_locked_validator_count"] == 0
    assert sec["total_exiting_to_user_eth_wei"] == str(1_932 * eth)
    assert sec["total_exiting_to_node_eth_wei"] == str(276 * eth)
    assert sec["total_exiting_debt_repaid_eth_wei"] == "0"
    assert sec["aggregate_retained_burnable_eth_wei"] == str(1_932 * eth)
    assert sec["aggregate_swept_to_deposit_pool_eth_wei"] == "0"
    assert sec["remaining_collateral_shortfall_after_exits_wei"] == "1488776682531573783948"
    assert sec["aggregate_bypasses_deposit_pool_queue"] is True
    assert sec["dual_deep_2tx_zone_megapool_count"] == 4
    assert sec["ekubo_direct_zone_megapool_count"] == 0
    assert sec["below_min_profitable_megapool_count"] == 0
    assert sec["no_exclusive_window_epochs"] == 1_575
    assert sec["no_exclusive_window_seconds"] == 604_800
    assert sec["shortfall_delay_epochs"] == 6_750
    assert sec["time_before_dissolve_seconds"] == 31_536_000
    assert sec["earliest_cl_megapool"] == _W62_EXIT_MP_3FE4
    assert sec["earliest_cl_unlock_utc"] is not None
    assert sec["earliest_cl_seconds_until_unlock"] > 0
    assert sec["shadow_only"] is True
    assert sec["observation_only"] is True
    assert sec["execution_eligible"] is False
    assert sec["release_permitted"] is False
    assert sec["promotion_evaluated"] is False
    assert sec["counts_toward_direct_5bps_gate"] is False
    assert all(type(v) is not float for v in sec.values())

    # 3. Alternate variants ingest cleanly (upgraded v1.4.1 ABI, RPIP-71 zero-target, mixed 0-exit).
    for variant_name, expected_abi, expected_bypass in (
        ("upgraded_v141_gloas_partial_sweep", SATURN_EXIT_FORECAST_ABI_UPGRADED, False),
        ("rpip71_zero_target_full_sweep", SATURN_EXIT_FORECAST_ABI_V14, False),
        ("mixed_zero_exiting_megapool", SATURN_EXIT_FORECAST_ABI_V14, True),
    ):
        fp = tmp_path / f"saturn_exit_settlement_forecast_{variant_name}.json"
        fp.write_bytes(canonical_json(forecast_samples[variant_name]))
        out_var = tmp_path / f"radar-w62-{variant_name}"
        assert (
            radar_main(
                [
                    "--mode",
                    "synthetic",
                    "--out",
                    str(out_var),
                    "--now-ms",
                    "1796200000000",
                    "--bench-iters",
                    "5",
                    "--reth-saturn-exit-settlement-forecast-json",
                    str(fp),
                ]
            )
            == 0
        )
        rep_var = json.loads((out_var / "radar_report.json").read_bytes())
        vsec = rep_var["reth_saturn_exit_settlement_forecast"]
        assert vsec["abi_version"] == expected_abi
        assert vsec["aggregate_bypasses_deposit_pool_queue"] is expected_bypass
        assert vsec["capture_mode"] == SATURN_EXIT_FORECAST_CAPTURE_OFFLINE
        assert vsec["el_requests_used"] == 0

    # 4. Legacy 40-key omission: omitting 32nd flag leaves keys cleanly absent.
    assert "reth_saturn_exit_settlement_forecast_sha256" not in manifest_31
    report_31 = json.loads((out_31 / "radar_report.json").read_bytes())
    assert "reth_saturn_exit_settlement_forecast" not in report_31


@pytest.mark.parametrize(
    "tamper_case",
    [
        "missing_file",
        "bad_sha256",
        "missing_report_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_release_permitted",
        "unlock_promotion_evaluated",
        "unlock_direct_gate",
        "shadow_false",
        "observation_only_false",
        "nonzero_rpc_cost",
        "float_block_number",
        "resealed_conservation_mismatch",
        "resealed_dp_excess_identity_mismatch",
        "resealed_shortfall_mismatch",
        "resealed_retained_swept_mismatch",
        "resealed_no_exclusive_seconds_mismatch",
        "resealed_abi_version_mismatch",
    ],
)
def test_opportunity_radar_refuses_tampered_wave62_saturn_exit_settlement_forecast(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    """Any tampered, malformed, or unlocked 32nd artifact fails closed (exit 2, no outputs)."""
    samples = _sample_wave62_saturn_exit_settlement_forecast_reports(tmp_path)
    doc = copy.deepcopy(samples["block_26759161_live_queue_bypassed"])
    artifact_path = tmp_path / f"bad_w62_{tamper_case}.json"

    if tamper_case == "missing_file":
        pass
    elif tamper_case == "bad_sha256":
        doc["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(doc))
    elif tamper_case == "missing_report_sha256":
        doc.pop("report_sha256")
        artifact_path.write_bytes(canonical_json(doc))
    elif tamper_case == "bad_schema":
        doc["schema"] = "oasis.reth-saturn-exit-settlement-forecast.v999"
        artifact_path.write_bytes(canonical_json(seal_saturn_exit_settlement_forecast_report(doc)))
    elif tamper_case == "unlock_execution_eligible":
        doc["execution_eligible"] = True
        artifact_path.write_bytes(canonical_json(seal_saturn_exit_settlement_forecast_report(doc)))
    elif tamper_case == "unlock_release_permitted":
        doc["release_permitted"] = True
        artifact_path.write_bytes(canonical_json(seal_saturn_exit_settlement_forecast_report(doc)))
    elif tamper_case == "unlock_promotion_evaluated":
        doc["promotion_evaluated"] = True
        artifact_path.write_bytes(canonical_json(seal_saturn_exit_settlement_forecast_report(doc)))
    elif tamper_case == "unlock_direct_gate":
        doc["counts_toward_direct_5bps_gate"] = True
        artifact_path.write_bytes(canonical_json(seal_saturn_exit_settlement_forecast_report(doc)))
    elif tamper_case == "shadow_false":
        doc["shadow_only"] = False
        artifact_path.write_bytes(canonical_json(seal_saturn_exit_settlement_forecast_report(doc)))
    elif tamper_case == "observation_only_false":
        doc["observation_only"] = False
        artifact_path.write_bytes(canonical_json(seal_saturn_exit_settlement_forecast_report(doc)))
    elif tamper_case == "nonzero_rpc_cost":
        doc["rpc_cost_usd_micros"] = 1
        artifact_path.write_bytes(canonical_json(seal_saturn_exit_settlement_forecast_report(doc)))
    elif tamper_case == "float_block_number":
        doc["provenance"]["block_number"] = 26_759_161.0
        body = {k: v for k, v in doc.items() if k != "report_sha256"}
        artifact_path.write_bytes(json.dumps({**body, "report_sha256": "a" * 64}).encode("utf-8"))
    elif tamper_case == "resealed_conservation_mismatch":
        doc["collateral_buffer"]["immediately_burnable_eth_wei"] = "59063753773"
        artifact_path.write_bytes(canonical_json(seal_saturn_exit_settlement_forecast_report(doc)))
    elif tamper_case == "resealed_dp_excess_identity_mismatch":
        doc["deposit_pool_queue"]["queue_total_demand_wei"] = "1"
        artifact_path.write_bytes(canonical_json(seal_saturn_exit_settlement_forecast_report(doc)))
    elif tamper_case == "resealed_shortfall_mismatch":
        doc["collateral_buffer"]["collateral_shortfall_eth_wei"] = "1"
        artifact_path.write_bytes(canonical_json(seal_saturn_exit_settlement_forecast_report(doc)))
    elif tamper_case == "resealed_retained_swept_mismatch":
        doc["summary"]["aggregate_swept_to_deposit_pool_eth_wei"] = "1"
        artifact_path.write_bytes(canonical_json(seal_saturn_exit_settlement_forecast_report(doc)))
    elif tamper_case == "resealed_no_exclusive_seconds_mismatch":
        doc["protocol_settings"]["no_exclusive_window_seconds"] = 604_801
        artifact_path.write_bytes(canonical_json(seal_saturn_exit_settlement_forecast_report(doc)))
    elif tamper_case == "resealed_abi_version_mismatch":
        doc["rocket_storage"]["abi_version"] = SATURN_EXIT_FORECAST_ABI_UPGRADED
        artifact_path.write_bytes(canonical_json(seal_saturn_exit_settlement_forecast_report(doc)))
    else:
        raise AssertionError(f"unhandled tamper case: {tamper_case}")

    out_dir = tmp_path / f"refused_w62_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1796200000000",
            "--bench-iters",
            "5",
            "--reth-saturn-exit-settlement-forecast-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


# ---------------------------------------------------------------------------
# Wave 63 Track 2: 33rd (`reth_curve_venues_probe`) & 34th (`reth_dual_deep_crossover_sweep`)
# ---------------------------------------------------------------------------


def _make_w63_curve_live_evidence(*, three_rpc: bool) -> list[dict[str, Any]]:
    stages = (
        [
            ("header", "eth_getBlockByNumber"),
            ("multicall3_batch1_rates_and_pools", "eth_call"),
            ("multicall3_batch2_get_dy_ladder", "eth_call"),
        ]
        if three_rpc
        else [
            ("header", "eth_getBlockByNumber"),
            ("multicall3_single_batch_curve_venues", "eth_call"),
        ]
    )
    return [
        {
            "id": idx,
            "stage": stage,
            "method": method,
            "status_code": 200,
            "request_sha256": f"{idx:064x}",
            "response_sha256": f"{idx + 100:064x}",
        }
        for idx, (stage, method) in enumerate(stages, start=1)
    ]


def _sample_wave63_curve_venues_probe_reports() -> dict[str, dict[str, Any]]:
    """Build genuine sealed Wave 63 33rd Curve 4-pool depth & EIP-170 verdict probe reports."""
    eth = 10**18
    cl_probe = _make_w63_curve_cl_probe()
    ws_pools = _make_w63_curve_wsteth_pools()

    snap_ws_win = _make_w63_curve_snapshot(
        pool_overrides={
            "curve_wsteth_reth_crypto": {
                "balance0_wei": 60 * eth,
                "balance1_wei": 100 * eth,
                "quotes": {24: 21_500_000_000_000_000_000},
            }
        }
    )
    live_3rpc_wsteth_win = build_reth_curve_venues_probe_report(
        snapshot=snap_ws_win,
        optional_cl_probe=cl_probe,
        optional_wsteth_pools=ws_pools,
        capture_mode=CURVE_VENUES_CAPTURE_LIVE,
        el_requests_used=3,
        rpc_url_redacted="https://ethereum-rpc.publicnode.com",
        rpc_evidence=_make_w63_curve_live_evidence(three_rpc=True),
    )
    assert verify_reth_curve_venues_probe_report(live_3rpc_wsteth_win) is True
    assert live_3rpc_wsteth_win["adapter_decision"]["adapter_verdict"] == CURVE_VERDICT_WSTETH
    assert live_3rpc_wsteth_win["adapter_decision"]["qualifying_wsteth_second_leg_pools"] == [
        "curve_wsteth_reth_crypto"
    ]

    snap_keep = _make_w63_curve_snapshot()
    offline_keep_ekubo_only = build_reth_curve_venues_probe_report(
        snapshot=snap_keep,
        optional_cl_probe=cl_probe,
        optional_wsteth_pools=ws_pools,
        capture_mode=CURVE_VENUES_CAPTURE_OFFLINE,
        el_requests_used=0,
    )
    assert verify_reth_curve_venues_probe_report(offline_keep_ekubo_only) is True
    assert offline_keep_ekubo_only["adapter_decision"]["adapter_verdict"] == CURVE_VERDICT_KEEP

    snap_no_steth = _make_w63_curve_snapshot(steth_per_token_wad=None)
    offline_null_tvl = build_reth_curve_venues_probe_report(
        snapshot=snap_no_steth,
        capture_mode=CURVE_VENUES_CAPTURE_OFFLINE,
        el_requests_used=0,
    )
    assert verify_reth_curve_venues_probe_report(offline_null_tvl) is True
    assert offline_null_tvl["summary"]["total_curve_tvl_eth_wei"] is None
    assert offline_null_tvl["summary"]["best_wsteth_second_leg_ref_pool"] is None

    snap_both = _make_w63_curve_snapshot(
        pool_overrides={
            "curve_weth_reth_crypto": {
                "balance0_wei": 100 * eth,
                "balance1_wei": 100 * eth,
                "quotes": {24: 22_000_000_000_000_000_000},
            },
            "curve_reth_wsteth_stable": {
                "balance0_wei": 100 * eth,
                "balance1_wei": 100 * eth,
                "quotes": {24: 21_500_000_000_000_000_000},
            },
        }
    )
    live_2rpc_both = build_reth_curve_venues_probe_report(
        snapshot=snap_both,
        optional_cl_probe=cl_probe,
        optional_wsteth_pools=ws_pools,
        capture_mode=CURVE_VENUES_CAPTURE_LIVE,
        el_requests_used=2,
        rpc_url_redacted="https://ethereum-rpc.publicnode.com",
        rpc_evidence=_make_w63_curve_live_evidence(three_rpc=False),
    )
    assert verify_reth_curve_venues_probe_report(live_2rpc_both) is True
    assert live_2rpc_both["adapter_decision"]["adapter_verdict"] == CURVE_VERDICT_BOTH

    return {
        "live_3rpc_wsteth_win": live_3rpc_wsteth_win,
        "offline_keep_ekubo_only": offline_keep_ekubo_only,
        "offline_null_tvl": offline_null_tvl,
        "live_2rpc_both": live_2rpc_both,
    }


def _sample_wave63_dual_deep_crossover_sweep_reports() -> dict[str, dict[str, Any]]:
    """Build genuine sealed Wave 63 34th multi-surge crossover sweep & final-tx bribe reports."""
    eth = 10**18
    bf = 200_000_000
    blk_num = _W55_MON_BASE_BLOCK + 1600
    blk_hash = "0x" + f"{blk_num:064x}"
    probe_cross = _make_w63_sweep_cl_probe(
        block_number=blk_num,
        block_hash=blk_hash,
        base_fee_wei=bf,
        ekubo_liquidity=20_000 * eth,
    )
    pools_cross = _make_w63_sweep_wsteth_pools(
        block_number=blk_num,
        block_hash=blk_hash,
        v4_liq=40_000 * eth,
    )
    whale_drill = _make_w63_sweep_osaka_whale_drill()
    ex_rate = int(probe_cross["exchange_rate_wad"], 10)

    surges_5 = (16 * eth, 20 * eth, 24 * eth, 28 * eth, 56 * eth)
    bundles_conc = [
        build_dual_deep_2tx_shadow_bundle(
            cl_probe=probe_cross,
            wsteth_pools=pools_cross,
            osaka_whale_drill=whale_drill,
            bridge=None,
            allow_python_fallback=True,
            surge_deposit_eth_wei=s,
            bribe_share_bps=9_000,
            include_pbs_bundle_spec=True,
            concentrate_bribe_on_final_tx=True,
            capture_mode=DUAL_DEEP_SHADOW_CAPTURE_LIVE,
            capture_requests_used=8,
            capture_rpc_url_redacted="https://ethereum-rpc.publicnode.com",
            perf_counter_ns=_make_w54_perf_clock(),
        )
        for s in surges_5
    ]
    osaka_agreed_drill = _build_w63_matching_osaka_drill(
        block_number=blk_num,
        block_hash=blk_hash,
        exchange_rate_wad=ex_rate,
        base_fee_wei=bf,
        surges_wei=surges_5,
        bundles=bundles_conc,
    )
    live_agreed = build_dual_deep_2tx_crossover_sweep_report(
        surges_eth_wei=surges_5,
        bundles_by_surge=bundles_conc,
        osaka_drill=osaka_agreed_drill,
        sweep_capture_mode=DUAL_DEEP_SHADOW_CAPTURE_LIVE,
        capture_requests_used=8,
        head_query_requests_used=1,
        capture_rpc_url_redacted="https://ethereum-rpc.publicnode.com",
        include_pbs_bundle_spec=True,
        concentrate_bribe_on_final_tx=True,
    )
    assert verify_dual_deep_2tx_crossover_sweep_report(live_agreed) is True
    assert live_agreed["crossover_summary"]["crossover_detected"] is True
    assert live_agreed["crossover_summary"]["monotonic_crossover"] is True
    assert live_agreed["crossover_summary"]["largest_single_tx_eth_wei"] == 20 * eth
    assert live_agreed["crossover_summary"]["smallest_dual_2tx_eth_wei"] == 24 * eth
    assert live_agreed["crossover_summary"]["all_surges_winner_agreed"] is True

    bundles_std = [
        build_dual_deep_2tx_shadow_bundle(
            cl_probe=probe_cross,
            wsteth_pools=pools_cross,
            osaka_whale_drill=whale_drill,
            bridge=None,
            allow_python_fallback=True,
            surge_deposit_eth_wei=s,
            bribe_share_bps=9_000,
            include_pbs_bundle_spec=False,
            concentrate_bribe_on_final_tx=False,
            capture_mode=DUAL_DEEP_SHADOW_CAPTURE_OFFLINE,
            capture_requests_used=0,
            perf_counter_ns=_make_w54_perf_clock(),
        )
        for s in (16 * eth, 28 * eth, 56 * eth)
    ]
    offline_no_osaka = build_dual_deep_2tx_crossover_sweep_report(
        surges_eth_wei=(16 * eth, 28 * eth, 56 * eth),
        bundles_by_surge=bundles_std,
        osaka_drill=None,
        sweep_capture_mode=DUAL_DEEP_SHADOW_CAPTURE_OFFLINE,
        capture_requests_used=0,
        head_query_requests_used=0,
        include_pbs_bundle_spec=False,
        concentrate_bribe_on_final_tx=False,
    )
    assert verify_dual_deep_2tx_crossover_sweep_report(offline_no_osaka) is True
    assert offline_no_osaka["crossover_summary"]["osaka_parity_evaluated"] is False

    osaka_disagreed_drill = _build_w63_matching_osaka_drill(
        block_number=blk_num,
        block_hash=blk_hash,
        exchange_rate_wad=ex_rate,
        base_fee_wei=bf,
        surges_wei=(16 * eth, 28 * eth, 56 * eth),
        bundles=bundles_std,
        override_winner_at_index=2,
    )
    offline_disagreed = build_dual_deep_2tx_crossover_sweep_report(
        surges_eth_wei=(16 * eth, 28 * eth, 56 * eth),
        bundles_by_surge=bundles_std,
        osaka_drill=osaka_disagreed_drill,
        sweep_capture_mode=DUAL_DEEP_SHADOW_CAPTURE_OFFLINE,
        capture_requests_used=0,
        head_query_requests_used=0,
        include_pbs_bundle_spec=False,
        concentrate_bribe_on_final_tx=False,
    )
    assert verify_dual_deep_2tx_crossover_sweep_report(offline_disagreed) is True
    assert offline_disagreed["crossover_summary"]["all_surges_winner_agreed"] is False

    probe_deep = _make_w63_sweep_cl_probe(
        block_number=blk_num,
        block_hash=blk_hash,
        base_fee_wei=bf,
        ekubo_liquidity=120_000 * eth,
    )
    bundles_single = [
        build_dual_deep_2tx_shadow_bundle(
            cl_probe=probe_deep,
            wsteth_pools=pools_cross,
            osaka_whale_drill=whale_drill,
            bridge=None,
            allow_python_fallback=True,
            surge_deposit_eth_wei=s,
            bribe_share_bps=9_000,
            capture_mode=DUAL_DEEP_SHADOW_CAPTURE_OFFLINE,
            capture_requests_used=0,
            perf_counter_ns=_make_w54_perf_clock(),
        )
        for s in (16 * eth, 20 * eth)
    ]
    offline_no_crossover = build_dual_deep_2tx_crossover_sweep_report(
        surges_eth_wei=(16 * eth, 20 * eth),
        bundles_by_surge=bundles_single,
        osaka_drill=None,
        sweep_capture_mode=DUAL_DEEP_SHADOW_CAPTURE_OFFLINE,
        capture_requests_used=0,
        head_query_requests_used=0,
    )
    assert verify_dual_deep_2tx_crossover_sweep_report(offline_no_crossover) is True
    assert offline_no_crossover["crossover_summary"]["crossover_detected"] is False
    assert offline_no_crossover["crossover_summary"]["smallest_dual_2tx_eth_wei"] is None

    return {
        "live_16_to_56_eth_osaka_agreed": live_agreed,
        "offline_no_osaka_standard_bribe": offline_no_osaka,
        "offline_osaka_winner_disagreed": offline_disagreed,
        "offline_no_crossover_all_single": offline_no_crossover,
    }


def test_opportunity_radar_wave63_33rd_34th_curve_probe_and_crossover_sweep_43key_manifest(
    tmp_path: Path,
) -> None:
    """Wave 63 expands parser flags 32 -> 34 & manifest keys 41 -> 43 with exact verification."""
    forecast_samples = _sample_wave62_saturn_exit_settlement_forecast_reports(tmp_path)
    curve_samples = _sample_wave63_curve_venues_probe_reports()
    sweep_samples = _sample_wave63_dual_deep_crossover_sweep_reports()

    parser_flags = [
        opt
        for action in radar_mod.build_parser()._actions
        for opt in action.option_strings
        if opt.endswith("-json")
    ]
    assert len(parser_flags) >= 34
    assert "--reth-curve-venues-probe-json" in parser_flags
    assert "--reth-dual-deep-crossover-sweep-json" in parser_flags

    forecast_path = tmp_path / "saturn_exit_forecast_32.json"
    forecast_path.write_bytes(
        canonical_json(forecast_samples["block_26759161_live_queue_bypassed"])
    )
    curve_path = tmp_path / "curve_venues_probe_33.json"
    curve_bytes = canonical_json(curve_samples["live_3rpc_wsteth_win"])
    curve_path.write_bytes(curve_bytes)
    sweep_path = tmp_path / "crossover_sweep_34.json"
    sweep_bytes = canonical_json(sweep_samples["live_16_to_56_eth_osaka_agreed"])
    sweep_path.write_bytes(sweep_bytes)

    out_32 = tmp_path / "radar-w63-32-only"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_32),
                "--now-ms",
                "1796300000000",
                "--bench-iters",
                "5",
                "--reth-saturn-exit-settlement-forecast-json",
                str(forecast_path),
            ]
        )
        == 0
    )
    manifest_32 = json.loads((out_32 / "evidence_manifest.json").read_bytes())

    out_34 = tmp_path / "radar-w63-32-33-34"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_34),
                "--now-ms",
                "1796300000000",
                "--bench-iters",
                "5",
                "--reth-saturn-exit-settlement-forecast-json",
                str(forecast_path),
                "--reth-curve-venues-probe-json",
                str(curve_path),
                "--reth-dual-deep-crossover-sweep-json",
                str(sweep_path),
            ]
        )
        == 0
    )
    manifest_34 = json.loads((out_34 / "evidence_manifest.json").read_bytes())
    report_34 = json.loads((out_34 / "radar_report.json").read_bytes())
    assert len(manifest_34) == len(manifest_32) + 2
    assert (
        manifest_34["reth_curve_venues_probe_sha256"]
        == curve_samples["live_3rpc_wsteth_win"]["report_sha256"]
    )
    assert (
        manifest_34["reth_dual_deep_crossover_sweep_sha256"]
        == sweep_samples["live_16_to_56_eth_osaka_agreed"]["report_sha256"]
    )

    csec = report_34["reth_curve_venues_probe"]
    csrc = curve_samples["live_3rpc_wsteth_win"]
    assert len(csec) == 27
    assert csec["available"] is True
    assert csec["status"] == "verified"
    assert csec["schema"] == CURVE_VENUES_PROBE_SCHEMA
    assert csec["report_sha256"] == csrc["report_sha256"]
    assert csec["source_file_sha256"] == sha256_hex(curve_bytes)
    assert csec["block_number"] == csrc["provenance"]["block_number"]
    assert csec["block_hash"] == csrc["provenance"]["block_hash"]
    assert csec["probe_mode"] == CURVE_VENUES_CAPTURE_LIVE
    assert csec["rpc_requests_used"] == 3
    assert csec["pool_count"] == 4
    assert csec["verified_pool_count"] == 4
    assert csec["total_reth_reserve_wei"] == csrc["summary"]["total_curve_reth_reserve_wei"]
    assert csec["total_tvl_eth_wei"] == csrc["summary"]["total_curve_tvl_eth_wei"]
    assert csec["adapter_verdict"] == CURVE_VERDICT_WSTETH
    assert csec["best_direct_pool_key"] == csrc["summary"]["best_direct_ref_pool"]
    assert csec["best_direct_edge_bps"] == csrc["summary"]["best_direct_ref_gross_edge_bps"]
    assert csec["best_wsteth_pool_key"] == "curve_wsteth_reth_crypto"
    assert (
        csec["best_wsteth_edge_bps"] == csrc["summary"]["best_wsteth_second_leg_ref_gross_edge_bps"]
    )
    assert csec["qualifying_pool_keys"] == ["curve_wsteth_reth_crypto"]
    assert csec["eip170_remaining_bytes"] == EXECUTOR_EIP170_BYTECODE_MARGIN_BYTES
    assert csec["rpc_cost_usd_micros"] == 0
    assert csec["shadow_only"] is True
    assert csec["observation_only"] is True
    assert csec["execution_eligible"] is False
    assert csec["release_permitted"] is False
    assert csec["promotion_evaluated"] is False
    assert csec["counts_toward_direct_5bps_gate"] is False
    assert all(type(v) is not float for v in csec.values())

    ssec = report_34["reth_dual_deep_crossover_sweep"]
    ssrc = sweep_samples["live_16_to_56_eth_osaka_agreed"]
    assert len(ssec) == 34
    assert ssec["available"] is True
    assert ssec["status"] == "verified"
    assert ssec["schema"] == DUAL_DEEP_CROSSOVER_SWEEP_SCHEMA
    assert ssec["report_sha256"] == ssrc["report_sha256"]
    assert ssec["source_file_sha256"] == sha256_hex(sweep_bytes)
    assert ssec["block_number"] == ssrc["block_binding"]["block_number"]
    assert ssec["block_hash"] == ssrc["block_binding"]["block_hash"]
    assert ssec["sweep_capture_mode"] == DUAL_DEEP_SHADOW_CAPTURE_LIVE
    assert ssec["total_rpc_requests_used"] == 9
    assert ssec["osaka_drill_invocations"] == 1
    assert ssec["surge_count"] == 5
    assert ssec["min_surge_eth_wei"] == str(16 * 10**18)
    assert ssec["max_surge_eth_wei"] == str(56 * 10**18)
    assert ssec["effective_base_fee_wei"] == "200000000"
    assert ssec["concentrate_bribe_on_final_tx"] is True
    assert ssec["crossover_detected"] is True
    assert ssec["highest_single_tx_surge_eth_wei"] is not None
    assert ssec["lowest_dual_2tx_surge_eth_wei"] is not None
    assert int(ssec["highest_single_tx_surge_eth_wei"]) < int(ssec["lowest_dual_2tx_surge_eth_wei"])
    assert ssec["monotonic_crossover"] is True
    assert int(ssec["max_dual_2tx_gain_wei"]) > 0
    assert ssec["max_final_tx_bribe_share_bps"] == 10_000
    assert ssec["osaka_parity_evaluated"] is True
    assert ssec["all_osaka_winner_agreed"] is True
    assert type(ssec["max_osaka_drift_bps"]) is int
    assert ssec["max_osaka_drift_bps"] >= 0
    assert ssec["all_safety_invariants_passed"] is True
    assert ssec["rpc_cost_usd_micros"] == 0
    assert ssec["shadow_only"] is True
    assert ssec["unsigned_only"] is True
    assert ssec["raw_signed_tx_present"] is False
    assert ssec["broadcast_attempted"] is False
    assert ssec["execution_eligible"] is False
    assert ssec["release_permitted"] is False
    assert ssec["promotion_evaluated"] is False
    assert ssec["counts_toward_direct_5bps_gate"] is False
    assert all(type(v) is not float for v in ssec.values())

    for variant_name, expected_verdict, expected_reqs in (
        ("offline_keep_ekubo_only", CURVE_VERDICT_KEEP, 0),
        ("offline_null_tvl", CURVE_VERDICT_KEEP, 0),
        ("live_2rpc_both", CURVE_VERDICT_BOTH, 2),
    ):
        cp = tmp_path / f"curve_var_{variant_name}.json"
        cp.write_bytes(canonical_json(curve_samples[variant_name]))
        out_var = tmp_path / f"radar-w63-curve-{variant_name}"
        assert (
            radar_main(
                [
                    "--mode",
                    "synthetic",
                    "--out",
                    str(out_var),
                    "--now-ms",
                    "1796300000000",
                    "--bench-iters",
                    "5",
                    "--reth-curve-venues-probe-json",
                    str(cp),
                ]
            )
            == 0
        )
        rep_v = json.loads((out_var / "radar_report.json").read_bytes())
        vsec = rep_v["reth_curve_venues_probe"]
        assert vsec["adapter_verdict"] == expected_verdict
        assert vsec["rpc_requests_used"] == expected_reqs

    for variant_name, expected_parity, expected_cross in (
        ("offline_no_osaka_standard_bribe", False, True),
        ("offline_osaka_winner_disagreed", True, True),
        ("offline_no_crossover_all_single", False, False),
    ):
        sp = tmp_path / f"sweep_var_{variant_name}.json"
        sp.write_bytes(canonical_json(sweep_samples[variant_name]))
        out_var = tmp_path / f"radar-w63-sweep-{variant_name}"
        assert (
            radar_main(
                [
                    "--mode",
                    "synthetic",
                    "--out",
                    str(out_var),
                    "--now-ms",
                    "1796300000000",
                    "--bench-iters",
                    "5",
                    "--reth-dual-deep-crossover-sweep-json",
                    str(sp),
                ]
            )
            == 0
        )
        rep_v = json.loads((out_var / "radar_report.json").read_bytes())
        vsec = rep_v["reth_dual_deep_crossover_sweep"]
        assert vsec["osaka_parity_evaluated"] is expected_parity
        assert vsec["crossover_detected"] is expected_cross

    assert "reth_curve_venues_probe_sha256" not in manifest_32
    assert "reth_dual_deep_crossover_sweep_sha256" not in manifest_32
    report_32 = json.loads((out_32 / "radar_report.json").read_bytes())
    assert "reth_curve_venues_probe" not in report_32
    assert "reth_dual_deep_crossover_sweep" not in report_32


@pytest.mark.parametrize(
    "tamper_case",
    [
        "missing_file",
        "symlink_artifact",
        "bad_sha256",
        "missing_report_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_release_permitted",
        "unlock_promotion_evaluated",
        "unlock_direct_gate",
        "shadow_false",
        "observation_only_false",
        "nonzero_rpc_cost",
        "float_block_number",
        "resealed_verdict_mismatch",
        "resealed_eip170_margin_tamper",
        "resealed_pool_count_tamper",
        "resealed_offline_nonzero_requests",
    ],
)
def test_opportunity_radar_refuses_tampered_wave63_curve_venues_probe(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    """Any tampered, symlinked, float-tainted, or unlocked 33rd artifact fails closed (exit 2)."""
    samples = _sample_wave63_curve_venues_probe_reports()
    doc = copy.deepcopy(samples["live_3rpc_wsteth_win"])
    artifact_path = tmp_path / f"bad_w63_curve_{tamper_case}.json"

    if tamper_case == "missing_file":
        pass
    elif tamper_case == "symlink_artifact":
        real_path = tmp_path / "real_curve.json"
        real_path.write_bytes(canonical_json(doc))
        artifact_path.symlink_to(real_path)
    elif tamper_case == "bad_sha256":
        doc["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(doc))
    elif tamper_case == "missing_report_sha256":
        doc.pop("report_sha256")
        artifact_path.write_bytes(canonical_json(doc))
    elif tamper_case == "bad_schema":
        doc["schema"] = "oasis.reth-curve-venues-probe.v999"
        artifact_path.write_bytes(canonical_json(seal_reth_curve_venues_probe_report(doc)))
    elif tamper_case == "unlock_execution_eligible":
        doc["execution_eligible"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_curve_venues_probe_report(doc)))
    elif tamper_case == "unlock_release_permitted":
        doc["release_permitted"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_curve_venues_probe_report(doc)))
    elif tamper_case == "unlock_promotion_evaluated":
        doc["promotion_evaluated"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_curve_venues_probe_report(doc)))
    elif tamper_case == "unlock_direct_gate":
        doc["counts_toward_direct_5bps_gate"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_curve_venues_probe_report(doc)))
    elif tamper_case == "shadow_false":
        doc["shadow_only"] = False
        artifact_path.write_bytes(canonical_json(seal_reth_curve_venues_probe_report(doc)))
    elif tamper_case == "observation_only_false":
        doc["observation_only"] = False
        artifact_path.write_bytes(canonical_json(seal_reth_curve_venues_probe_report(doc)))
    elif tamper_case == "nonzero_rpc_cost":
        doc["rpc_cost_usd_micros"] = 1
        artifact_path.write_bytes(canonical_json(seal_reth_curve_venues_probe_report(doc)))
    elif tamper_case == "float_block_number":
        doc["provenance"]["block_number"] = 26_761_003.0
        body = {k: v for k, v in doc.items() if k != "report_sha256"}
        artifact_path.write_bytes(json.dumps({**body, "report_sha256": "a" * 64}).encode("utf-8"))
    elif tamper_case == "resealed_verdict_mismatch":
        doc["adapter_decision"]["adapter_verdict"] = CURVE_VERDICT_KEEP
        doc["summary"]["adapter_verdict"] = CURVE_VERDICT_KEEP
        artifact_path.write_bytes(canonical_json(seal_reth_curve_venues_probe_report(doc)))
    elif tamper_case == "resealed_eip170_margin_tamper":
        doc["parameters"]["executor_eip170_bytecode_margin_bytes"] = 2_428
        artifact_path.write_bytes(canonical_json(seal_reth_curve_venues_probe_report(doc)))
    elif tamper_case == "resealed_pool_count_tamper":
        doc["summary"]["pool_count"] = 3
        artifact_path.write_bytes(canonical_json(seal_reth_curve_venues_probe_report(doc)))
    elif tamper_case == "resealed_offline_nonzero_requests":
        doc = copy.deepcopy(samples["offline_keep_ekubo_only"])
        doc["provenance"]["el_requests_used"] = 3
        artifact_path.write_bytes(canonical_json(seal_reth_curve_venues_probe_report(doc)))
    else:
        raise AssertionError(f"unhandled tamper case: {tamper_case}")

    out_dir = tmp_path / f"refused_w63_curve_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1796300000000",
            "--bench-iters",
            "5",
            "--reth-curve-venues-probe-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


@pytest.mark.parametrize(
    "tamper_case",
    [
        "missing_file",
        "symlink_artifact",
        "bad_sha256",
        "missing_report_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_release_permitted",
        "unlock_promotion_evaluated",
        "unlock_direct_gate",
        "shadow_false",
        "unsigned_false",
        "raw_signed_tx_true",
        "broadcast_attempted_true",
        "nonzero_rpc_cost",
        "float_effective_base_fee",
        "resealed_two_osaka_invocations",
        "resealed_offline_nonzero_rpcs",
        "resealed_safety_invariants_false",
        "resealed_crossover_summary_mismatch",
    ],
)
def test_opportunity_radar_refuses_tampered_wave63_dual_deep_crossover_sweep(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    """Any tampered, symlinked, float-tainted, or unlocked 34th artifact fails closed (exit 2)."""
    samples = _sample_wave63_dual_deep_crossover_sweep_reports()
    doc = copy.deepcopy(samples["live_16_to_56_eth_osaka_agreed"])
    artifact_path = tmp_path / f"bad_w63_sweep_{tamper_case}.json"

    if tamper_case == "missing_file":
        pass
    elif tamper_case == "symlink_artifact":
        real_path = tmp_path / "real_sweep.json"
        real_path.write_bytes(canonical_json(doc))
        artifact_path.symlink_to(real_path)
    elif tamper_case == "bad_sha256":
        doc["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(doc))
    elif tamper_case == "missing_report_sha256":
        doc.pop("report_sha256")
        artifact_path.write_bytes(canonical_json(doc))
    elif tamper_case == "bad_schema":
        doc["schema"] = "oasis.reth-dual-deep-2tx-crossover-sweep.v999"
        artifact_path.write_bytes(canonical_json(_reseal_w63_sweep_report(doc)))
    elif tamper_case == "unlock_execution_eligible":
        doc["execution_eligible"] = True
        artifact_path.write_bytes(canonical_json(_reseal_w63_sweep_report(doc)))
    elif tamper_case == "unlock_release_permitted":
        doc["release_permitted"] = True
        artifact_path.write_bytes(canonical_json(_reseal_w63_sweep_report(doc)))
    elif tamper_case == "unlock_promotion_evaluated":
        doc["promotion_evaluated"] = True
        artifact_path.write_bytes(canonical_json(_reseal_w63_sweep_report(doc)))
    elif tamper_case == "unlock_direct_gate":
        doc["counts_toward_direct_5bps_gate"] = True
        artifact_path.write_bytes(canonical_json(_reseal_w63_sweep_report(doc)))
    elif tamper_case == "shadow_false":
        doc["shadow_only"] = False
        artifact_path.write_bytes(canonical_json(_reseal_w63_sweep_report(doc)))
    elif tamper_case == "unsigned_false":
        doc["unsigned_only"] = False
        artifact_path.write_bytes(canonical_json(_reseal_w63_sweep_report(doc)))
    elif tamper_case == "raw_signed_tx_true":
        doc["raw_signed_tx_present"] = True
        artifact_path.write_bytes(canonical_json(_reseal_w63_sweep_report(doc)))
    elif tamper_case == "broadcast_attempted_true":
        doc["broadcast_attempted"] = True
        artifact_path.write_bytes(canonical_json(_reseal_w63_sweep_report(doc)))
    elif tamper_case == "nonzero_rpc_cost":
        doc["rpc_cost_usd_micros"] = 1
        artifact_path.write_bytes(canonical_json(_reseal_w63_sweep_report(doc)))
    elif tamper_case == "float_effective_base_fee":
        doc["block_binding"]["effective_base_fee_wei"] = 200_000_000.5
        body = {k: v for k, v in doc.items() if k != "report_sha256"}
        artifact_path.write_bytes(json.dumps({**body, "report_sha256": "a" * 64}).encode("utf-8"))
    elif tamper_case == "resealed_two_osaka_invocations":
        doc["provenance"]["osaka_drill_invocations"] = 2
        artifact_path.write_bytes(canonical_json(_reseal_w63_sweep_report(doc)))
    elif tamper_case == "resealed_offline_nonzero_rpcs":
        doc = copy.deepcopy(samples["offline_no_osaka_standard_bribe"])
        doc["provenance"]["capture_requests_used"] = 8
        doc["provenance"]["total_rpc_requests_used"] = 8
        artifact_path.write_bytes(canonical_json(_reseal_w63_sweep_report(doc)))
    elif tamper_case == "resealed_safety_invariants_false":
        doc["safety_invariants"]["all_safety_invariants_passed"] = False
        artifact_path.write_bytes(canonical_json(_reseal_w63_sweep_report(doc)))
    elif tamper_case == "resealed_crossover_summary_mismatch":
        doc["crossover_summary"]["crossover_detected"] = False
        artifact_path.write_bytes(canonical_json(_reseal_w63_sweep_report(doc)))
    else:
        raise AssertionError(f"unhandled tamper case: {tamper_case}")

    out_dir = tmp_path / f"refused_w63_sweep_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1796300000000",
            "--bench-iters",
            "5",
            "--reth-dual-deep-crossover-sweep-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


# ---------------------------------------------------------------------------
# Wave 64 Track 2: 35th (`reth_tri_deep_curve_eval`) & 36th (`reth_fluid_wsteth_probe`)
# ---------------------------------------------------------------------------


def _make_w64_fluid_live_evidence() -> list[dict[str, Any]]:
    return [
        {
            "id": 1,
            "stage": "header",
            "method": "eth_getBlockByNumber",
            "status_code": 200,
            "request_sha256": "1" * 64,
            "response_sha256": "2" * 64,
        },
        {
            "id": 2,
            "stage": "multicall3_single_batch_fluid_wsteth",
            "method": "eth_call",
            "status_code": 200,
            "request_sha256": "3" * 64,
            "response_sha256": "4" * 64,
        },
    ]


def _sample_wave64_tri_deep_curve_eval_reports() -> dict[str, dict[str, Any]]:
    """Build genuine sealed Wave 64 35th tri-deep Curve second-leg & EIP-170 eval reports."""
    eth = 10**18
    cl, ws, cv = _make_w64_tri_baseline_bundle()
    cross_block_eval = evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws,
        curve_venues=cv,
        surge_deposits_eth_wei=(28 * eth, 56 * eth, 112 * eth),
        base_fees_wei=(100_000_000, 250_000_000),
    )
    assert verify_reth_tri_deep_curve_eval_report(cross_block_eval) is True
    assert (
        cross_block_eval["eip170_verdict"]["curve_adapter_contract_verdict"]
        == TRI_DEEP_VERDICT_EVAL_BYTECODE
    )

    ws_shallow = _make_w64_tri_wsteth_pools(ek_liq=20_000 * eth, ek_lower_tick_spans=2)
    cv_shallow = _make_w64_tri_curve_venues(cl_probe=cl, wsteth_pools=ws_shallow)
    bottleneck_after_fluid = evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl,
        wsteth_pools=ws_shallow,
        curve_venues=cv_shallow,
        surge_deposits_eth_wei=(28 * eth, 56 * eth, 112 * eth),
        base_fees_wei=(250_000_000,),
    )
    assert verify_reth_tri_deep_curve_eval_report(bottleneck_after_fluid) is True
    assert (
        bottleneck_after_fluid["eip170_verdict"]["curve_adapter_contract_verdict"]
        == TRI_DEEP_VERDICT_AFTER_FLUID
    )

    cl_same = _make_w64_tri_cl_probe(
        block_number=_W64_TRI_BLOCK_SWEEP,
        block_hash=_W64_TRI_BLOCK_SWEEP_HASH,
    )
    ws_same = _make_w64_tri_wsteth_pools(
        block_number=_W64_TRI_BLOCK_SWEEP,
        block_hash=_W64_TRI_BLOCK_SWEEP_HASH,
    )
    cv_same = _make_w64_tri_curve_venues(
        block_number=_W64_TRI_BLOCK_SWEEP,
        block_hash=_W64_TRI_BLOCK_SWEEP_HASH,
        cl_probe=cl_same,
        wsteth_pools=ws_same,
    )
    same_block_tight_keep = evaluate_reth_tri_deep_curve_eval(
        cl_probe=cl_same,
        wsteth_pools=ws_same,
        curve_venues=cv_same,
        surge_deposits_eth_wei=(28 * eth,),
        base_fees_wei=(250_000_000,),
        eip170_executor_remaining_bytes=800,
        estimated_curve_adapter_bytecode_bytes=1_200,
    )
    assert verify_reth_tri_deep_curve_eval_report(same_block_tight_keep) is True
    assert same_block_tight_keep["provenance"]["same_block_all_three"] is True
    assert same_block_tight_keep["eip170_verdict"]["projected_post_adapter_margin_bytes"] == -400
    assert (
        same_block_tight_keep["eip170_verdict"]["curve_adapter_contract_verdict"]
        == TRI_DEEP_VERDICT_KEEP
    )

    return {
        "cross_block_drift_plus3_eval_bytecode": cross_block_eval,
        "bottleneck_after_fluid_firsthop": bottleneck_after_fluid,
        "same_block_tight_eip170_keep": same_block_tight_keep,
    }


def _sample_wave64_fluid_wsteth_probe_reports() -> dict[str, dict[str, Any]]:
    """Build genuine sealed Wave 64 36th Fluid Pool #1 wstETH/ETH first-hop probe reports."""
    eth = 10**18
    snap, ws_ek = _make_w64_fluid_calibrated_pair()
    live_ev = _make_w64_fluid_live_evidence()

    live_2rpc_multi_exit = build_reth_fluid_wsteth_probe_report(
        snapshot=snap,
        optional_wsteth_pools=ws_ek,
        capture_mode=FLUID_WSTETH_CAPTURE_LIVE,
        el_requests_used=2,
        rpc_url_redacted="https://ethereum-rpc.publicnode.com",
        rpc_evidence=live_ev,
    )
    assert verify_reth_fluid_wsteth_probe_report(live_2rpc_multi_exit) is True
    assert live_2rpc_multi_exit["first_hop_adapter_verdict"]["verdict"] == FLUID_VERDICT_MULTI_EXIT
    assert live_2rpc_multi_exit["first_hop_adapter_verdict"]["crossover_size_eth"] == 56
    assert live_2rpc_multi_exit["first_hop_adapter_verdict"]["ekubo_depth_cliff_sizes_eth"] == [112]

    live_2rpc_immediate = build_reth_fluid_wsteth_probe_report(
        snapshot=snap,
        optional_wsteth_pools=ws_ek,
        capture_mode=FLUID_WSTETH_CAPTURE_LIVE,
        el_requests_used=2,
        rpc_url_redacted="https://ethereum-rpc.publicnode.com",
        rpc_evidence=live_ev,
        single_exit_max_size_eth=56,
    )
    assert verify_reth_fluid_wsteth_probe_report(live_2rpc_immediate) is True
    assert live_2rpc_immediate["first_hop_adapter_verdict"]["verdict"] == FLUID_VERDICT_IMMEDIATE

    offline_standalone = build_reth_fluid_wsteth_probe_report(
        snapshot=snap,
        optional_wsteth_pools=None,
        capture_mode=FLUID_WSTETH_CAPTURE_OFFLINE,
        el_requests_used=0,
    )
    assert verify_reth_fluid_wsteth_probe_report(offline_standalone) is True
    assert offline_standalone["first_hop_adapter_verdict"]["verdict"] == FLUID_VERDICT_KEEP
    assert offline_standalone["first_hop_adapter_verdict"]["ekubo_baseline_available"] is False

    zero_quotes = {
        s: {
            "input_amount_wei": str(s * eth),
            "quotable": False,
            "fluid_wsteth_out_wei": None,
            "quote_unavailable_reason": FLUID_WSTETH_EMPTY_REVERT,
            "revert_selector": None,
        }
        for s in FLUID_WSTETH_DEFAULT_LADDER
    }
    offline_zero_quotable = build_reth_fluid_wsteth_probe_report(
        snapshot=_make_w64_fluid_snapshot(quote_overrides=zero_quotes),
        optional_wsteth_pools=None,
        capture_mode=FLUID_WSTETH_CAPTURE_OFFLINE,
        el_requests_used=0,
    )
    assert verify_reth_fluid_wsteth_probe_report(offline_zero_quotable) is True
    assert offline_zero_quotable["summary"]["fluid_quotable_count"] == 0
    assert offline_zero_quotable["summary"]["max_size_fluid_price_impact_vs_1eth_millibps"] is None

    return {
        "live_2rpc_ekubo_56eth_crossover_112eth_cliff": live_2rpc_multi_exit,
        "live_2rpc_immediate_crossover": live_2rpc_immediate,
        "offline_standalone_no_ekubo": offline_standalone,
        "offline_zero_quotable": offline_zero_quotable,
    }


def test_opportunity_radar_wave64_35th_36th_tri_deep_curve_and_fluid_probe_45key_manifest(
    tmp_path: Path,
) -> None:
    """Wave 64 expands parser flags 34 -> 36 & manifest keys 43 -> 45 with exact verification."""
    curve_samples = _sample_wave63_curve_venues_probe_reports()
    sweep_samples = _sample_wave63_dual_deep_crossover_sweep_reports()
    tri_samples = _sample_wave64_tri_deep_curve_eval_reports()
    fluid_samples = _sample_wave64_fluid_wsteth_probe_reports()

    parser_flags = [
        opt
        for action in radar_mod.build_parser()._actions
        for opt in action.option_strings
        if opt.endswith("-json")
    ]
    assert len(parser_flags) >= 36
    assert "--reth-tri-deep-curve-eval-json" in parser_flags
    assert "--reth-fluid-wsteth-probe-json" in parser_flags

    curve_path = tmp_path / "curve_venues_probe_33.json"
    curve_path.write_bytes(canonical_json(curve_samples["live_3rpc_wsteth_win"]))
    sweep_path = tmp_path / "crossover_sweep_34.json"
    sweep_path.write_bytes(canonical_json(sweep_samples["live_16_to_56_eth_osaka_agreed"]))
    tri_path = tmp_path / "tri_deep_curve_eval_35.json"
    tri_bytes = canonical_json(tri_samples["cross_block_drift_plus3_eval_bytecode"])
    tri_path.write_bytes(tri_bytes)
    fluid_path = tmp_path / "fluid_wsteth_probe_36.json"
    fluid_bytes = canonical_json(fluid_samples["live_2rpc_ekubo_56eth_crossover_112eth_cliff"])
    fluid_path.write_bytes(fluid_bytes)

    out_34 = tmp_path / "radar-w64-33-34-only"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_34),
                "--now-ms",
                "1796300000000",
                "--bench-iters",
                "5",
                "--reth-curve-venues-probe-json",
                str(curve_path),
                "--reth-dual-deep-crossover-sweep-json",
                str(sweep_path),
            ]
        )
        == 0
    )
    manifest_34 = json.loads((out_34 / "evidence_manifest.json").read_bytes())

    out_36 = tmp_path / "radar-w64-33-34-35-36"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_36),
                "--now-ms",
                "1796300000000",
                "--bench-iters",
                "5",
                "--reth-curve-venues-probe-json",
                str(curve_path),
                "--reth-dual-deep-crossover-sweep-json",
                str(sweep_path),
                "--reth-tri-deep-curve-eval-json",
                str(tri_path),
                "--reth-fluid-wsteth-probe-json",
                str(fluid_path),
            ]
        )
        == 0
    )
    manifest_36 = json.loads((out_36 / "evidence_manifest.json").read_bytes())
    report_36 = json.loads((out_36 / "radar_report.json").read_bytes())
    assert len(manifest_36) == len(manifest_34) + 2
    assert (
        manifest_36["reth_tri_deep_curve_eval_sha256"]
        == tri_samples["cross_block_drift_plus3_eval_bytecode"]["report_sha256"]
    )
    assert (
        manifest_36["reth_fluid_wsteth_probe_sha256"]
        == fluid_samples["live_2rpc_ekubo_56eth_crossover_112eth_cliff"]["report_sha256"]
    )

    tsec = report_36["reth_tri_deep_curve_eval"]
    tsrc = tri_samples["cross_block_drift_plus3_eval_bytecode"]
    assert len(tsec) == 32
    assert tsec["available"] is True
    assert tsec["status"] == "verified"
    assert tsec["schema"] == TRI_DEEP_CURVE_EVAL_SCHEMA
    assert tsec["report_sha256"] == tsrc["report_sha256"]
    assert tsec["eval_binding_sha256"] == tsrc["provenance"]["eval_binding_sha256"]
    assert tsec["source_file_sha256"] == sha256_hex(tri_bytes)
    assert tsec["cl_probe_block_number"] == tsrc["provenance"]["cl_probe_block_number"]
    assert tsec["wsteth_pools_block_number"] == tsrc["provenance"]["wsteth_pools_block_number"]
    assert tsec["curve_venues_block_number"] == tsrc["provenance"]["curve_venues_block_number"]
    assert tsec["same_block_all_three"] is False
    assert tsec["block_drift_curve_vs_cl"] == 3
    assert tsec["target_curve_pool_key"] == "curve_wsteth_reth_crypto"
    assert tsec["total_cells"] == 6
    assert (
        tsec["incumbent_win_count"]
        + tsec["candidate_b_win_count"]
        + tsec["candidate_c_win_count"]
        + tsec["none_profitable_count"]
        == tsec["total_cells"]
    )
    assert tsec["cells_any_curve_beats_incumbent"] == 6
    assert (
        tsec["max_best_curve_gain_vs_incumbent_wei"]
        == (tsrc["summary"]["max_best_curve_gain_vs_incumbent_wei"])
    )
    assert (
        tsec["max_best_curve_gain_bps_of_incumbent"]
        == (tsrc["summary"]["max_best_curve_gain_bps_of_incumbent"])
    )
    assert (
        tsec["max_shared_first_hop_marginal_slippage_wei"]
        == (tsrc["summary"]["max_shared_first_hop_marginal_slippage_wei"])
    )
    assert (
        tsec["qualifying_max_c_unshared_potential_wei"]
        == (tsrc["eip170_verdict"]["qualifying_max_c_unshared_potential_wei"])
    )
    assert tsec["curve_adapter_contract_verdict"] == TRI_DEEP_VERDICT_EVAL_BYTECODE
    assert tsec["eip170_executor_remaining_bytes"] == TRI_DEEP_CURVE_EIP170_MARGIN_BYTES
    assert tsec["projected_post_adapter_margin_bytes"] == TRI_DEEP_CURVE_PROJECTED_MARGIN_BYTES
    assert tsec["rpc_cost_usd_micros"] == 0
    assert tsec["shadow_only"] is True
    assert tsec["observation_only"] is True
    assert tsec["execution_eligible"] is False
    assert tsec["release_permitted"] is False
    assert tsec["promotion_evaluated"] is False
    assert tsec["counts_toward_direct_5bps_gate"] is False
    assert all(type(v) is not float for v in tsec.values())

    fsec = report_36["reth_fluid_wsteth_probe"]
    fsrc = fluid_samples["live_2rpc_ekubo_56eth_crossover_112eth_cliff"]
    assert len(fsec) == 31
    assert fsec["available"] is True
    assert fsec["status"] == "verified"
    assert fsec["schema"] == FLUID_WSTETH_PROBE_SCHEMA
    assert fsec["report_sha256"] == fsrc["report_sha256"]
    assert fsec["probe_binding_sha256"] == fsrc["provenance"]["probe_binding_sha256"]
    assert fsec["source_file_sha256"] == sha256_hex(fluid_bytes)
    assert fsec["block_number"] == fsrc["provenance"]["block_number"]
    assert fsec["block_hash"] == fsrc["provenance"]["block_hash"]
    assert fsec["capture_mode"] == FLUID_WSTETH_CAPTURE_LIVE
    assert fsec["el_requests_used"] == 2
    assert fsec["pool_key"] == FLUID_WSTETH_ETH_POOL_KEY
    assert fsec["pool_address"] == FLUID_WSTETH_ETH_POOL_ADDRESS
    assert fsec["fee_pips"] == 100
    assert fsec["total_available_wsteth_wei"] == fsrc["fluid_pool"]["total_available_wsteth_wei"]
    assert fsec["total_available_eth_wei"] == fsrc["fluid_pool"]["total_available_eth_wei"]
    assert fsec["ladder_count"] == 7
    assert fsec["fluid_quotable_count"] == 7
    assert fsec["ekubo_baseline_available"] is True
    assert fsec["crossover_size_eth"] == 56
    assert fsec["crossover_size_gross_eth"] == 56
    assert fsec["ekubo_depth_cliff_sizes_eth"] == [112]
    assert fsec["max_size_fluid_price_impact_vs_1eth_millibps"] == 23
    assert fsec["first_hop_adapter_verdict"] == FLUID_VERDICT_MULTI_EXIT
    assert fsec["eip170_executor_remaining_bytes"] == FLUID_WSTETH_EIP170_MARGIN_BYTES
    assert fsec["rpc_cost_usd_micros"] == 0
    assert fsec["shadow_only"] is True
    assert fsec["observation_only"] is True
    assert fsec["execution_eligible"] is False
    assert fsec["release_permitted"] is False
    assert fsec["promotion_evaluated"] is False
    assert fsec["counts_toward_direct_5bps_gate"] is False
    assert all(type(v) is not float for v in fsec.values())

    for variant_name, expected_verdict, expected_same_block in (
        ("bottleneck_after_fluid_firsthop", TRI_DEEP_VERDICT_AFTER_FLUID, False),
        ("same_block_tight_eip170_keep", TRI_DEEP_VERDICT_KEEP, True),
    ):
        tp = tmp_path / f"tri_var_{variant_name}.json"
        tp.write_bytes(canonical_json(tri_samples[variant_name]))
        out_var = tmp_path / f"radar-w64-tri-{variant_name}"
        assert (
            radar_main(
                [
                    "--mode",
                    "synthetic",
                    "--out",
                    str(out_var),
                    "--now-ms",
                    "1796300000000",
                    "--bench-iters",
                    "5",
                    "--reth-tri-deep-curve-eval-json",
                    str(tp),
                ]
            )
            == 0
        )
        rep_v = json.loads((out_var / "radar_report.json").read_bytes())
        vsec = rep_v["reth_tri_deep_curve_eval"]
        assert vsec["curve_adapter_contract_verdict"] == expected_verdict
        assert vsec["same_block_all_three"] is expected_same_block

    for variant_name, expected_verdict, expected_reqs in (
        ("live_2rpc_immediate_crossover", FLUID_VERDICT_IMMEDIATE, 2),
        ("offline_standalone_no_ekubo", FLUID_VERDICT_KEEP, 0),
        ("offline_zero_quotable", FLUID_VERDICT_KEEP, 0),
    ):
        fp = tmp_path / f"fluid_var_{variant_name}.json"
        fp.write_bytes(canonical_json(fluid_samples[variant_name]))
        out_var = tmp_path / f"radar-w64-fluid-{variant_name}"
        assert (
            radar_main(
                [
                    "--mode",
                    "synthetic",
                    "--out",
                    str(out_var),
                    "--now-ms",
                    "1796300000000",
                    "--bench-iters",
                    "5",
                    "--reth-fluid-wsteth-probe-json",
                    str(fp),
                ]
            )
            == 0
        )
        rep_v = json.loads((out_var / "radar_report.json").read_bytes())
        vsec = rep_v["reth_fluid_wsteth_probe"]
        assert vsec["first_hop_adapter_verdict"] == expected_verdict
        assert vsec["el_requests_used"] == expected_reqs

    assert "reth_tri_deep_curve_eval_sha256" not in manifest_34
    assert "reth_fluid_wsteth_probe_sha256" not in manifest_34
    report_34 = json.loads((out_34 / "radar_report.json").read_bytes())
    assert "reth_tri_deep_curve_eval" not in report_34
    assert "reth_fluid_wsteth_probe" not in report_34


@pytest.mark.parametrize(
    "tamper_case",
    [
        "missing_file",
        "symlink_artifact",
        "bad_sha256",
        "missing_report_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_release_permitted",
        "unlock_promotion_evaluated",
        "unlock_direct_gate",
        "shadow_false",
        "observation_only_false",
        "nonzero_rpc_cost",
        "float_block_number",
        "resealed_verdict_mismatch",
        "resealed_winner_count_tamper",
        "resealed_eip170_projected_margin_tamper",
        "resealed_eval_binding_tamper",
        "resealed_block_drift_tamper",
    ],
)
def test_opportunity_radar_refuses_tampered_wave64_tri_deep_curve_eval(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    """Any tampered, symlinked, float-tainted, or unlocked 35th artifact fails closed (exit 2)."""
    samples = _sample_wave64_tri_deep_curve_eval_reports()
    doc = copy.deepcopy(samples["cross_block_drift_plus3_eval_bytecode"])
    artifact_path = tmp_path / f"bad_w64_tri_{tamper_case}.json"

    if tamper_case == "missing_file":
        pass
    elif tamper_case == "symlink_artifact":
        real_path = tmp_path / "real_tri.json"
        real_path.write_bytes(canonical_json(doc))
        artifact_path.symlink_to(real_path)
    elif tamper_case == "bad_sha256":
        doc["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(doc))
    elif tamper_case == "missing_report_sha256":
        doc.pop("report_sha256")
        artifact_path.write_bytes(canonical_json(doc))
    elif tamper_case == "bad_schema":
        doc["schema"] = "oasis.reth-tri-deep-curve-eval.v999"
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_curve_eval_report(doc)))
    elif tamper_case == "unlock_execution_eligible":
        doc["execution_eligible"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_curve_eval_report(doc)))
    elif tamper_case == "unlock_release_permitted":
        doc["release_permitted"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_curve_eval_report(doc)))
    elif tamper_case == "unlock_promotion_evaluated":
        doc["promotion_evaluated"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_curve_eval_report(doc)))
    elif tamper_case == "unlock_direct_gate":
        doc["counts_toward_direct_5bps_gate"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_curve_eval_report(doc)))
    elif tamper_case == "shadow_false":
        doc["shadow_only"] = False
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_curve_eval_report(doc)))
    elif tamper_case == "observation_only_false":
        doc["observation_only"] = False
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_curve_eval_report(doc)))
    elif tamper_case == "nonzero_rpc_cost":
        doc["rpc_cost_usd_micros"] = 1
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_curve_eval_report(doc)))
    elif tamper_case == "float_block_number":
        doc["provenance"]["cl_probe_block_number"] = 26_761_117.0
        body = {k: v for k, v in doc.items() if k != "report_sha256"}
        artifact_path.write_bytes(json.dumps({**body, "report_sha256": "a" * 64}).encode("utf-8"))
    elif tamper_case == "resealed_verdict_mismatch":
        doc["eip170_verdict"]["curve_adapter_contract_verdict"] = TRI_DEEP_VERDICT_KEEP
        doc["summary"]["curve_adapter_contract_verdict"] = TRI_DEEP_VERDICT_KEEP
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_curve_eval_report(doc)))
    elif tamper_case == "resealed_winner_count_tamper":
        doc["summary"]["incumbent_win_count"] = 1
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_curve_eval_report(doc)))
    elif tamper_case == "resealed_eip170_projected_margin_tamper":
        doc["parameters"]["projected_post_adapter_margin_bytes"] = 2_500
        doc["eip170_verdict"]["projected_post_adapter_margin_bytes"] = 2_500
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_curve_eval_report(doc)))
    elif tamper_case == "resealed_eval_binding_tamper":
        doc["provenance"]["eval_binding_sha256"] = "e" * 64
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_curve_eval_report(doc)))
    elif tamper_case == "resealed_block_drift_tamper":
        doc["provenance"]["block_drift_curve_vs_cl"] = 0
        doc["summary"]["block_drift_curve_vs_cl"] = 0
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_curve_eval_report(doc)))
    else:
        raise AssertionError(f"unhandled tamper case: {tamper_case}")

    out_dir = tmp_path / f"refused_w64_tri_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1796300000000",
            "--bench-iters",
            "5",
            "--reth-tri-deep-curve-eval-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


@pytest.mark.parametrize(
    "tamper_case",
    [
        "missing_file",
        "symlink_artifact",
        "bad_sha256",
        "missing_report_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_release_permitted",
        "unlock_promotion_evaluated",
        "unlock_direct_gate",
        "shadow_false",
        "observation_only_false",
        "nonzero_rpc_cost",
        "float_fee_pips",
        "resealed_verdict_mismatch",
        "resealed_eip170_margin_tamper",
        "resealed_offline_nonzero_requests",
        "resealed_live_three_requests",
        "resealed_probe_binding_tamper",
    ],
)
def test_opportunity_radar_refuses_tampered_wave64_fluid_wsteth_probe(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    """Any tampered, symlinked, float-tainted, or unlocked 36th artifact fails closed (exit 2)."""
    samples = _sample_wave64_fluid_wsteth_probe_reports()
    doc = copy.deepcopy(samples["live_2rpc_ekubo_56eth_crossover_112eth_cliff"])
    artifact_path = tmp_path / f"bad_w64_fluid_{tamper_case}.json"

    if tamper_case == "missing_file":
        pass
    elif tamper_case == "symlink_artifact":
        real_path = tmp_path / "real_fluid.json"
        real_path.write_bytes(canonical_json(doc))
        artifact_path.symlink_to(real_path)
    elif tamper_case == "bad_sha256":
        doc["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(doc))
    elif tamper_case == "missing_report_sha256":
        doc.pop("report_sha256")
        artifact_path.write_bytes(canonical_json(doc))
    elif tamper_case == "bad_schema":
        doc["schema"] = "oasis.reth-fluid-wsteth-probe.v999"
        artifact_path.write_bytes(canonical_json(seal_reth_fluid_wsteth_probe_report(doc)))
    elif tamper_case == "unlock_execution_eligible":
        doc["execution_eligible"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_fluid_wsteth_probe_report(doc)))
    elif tamper_case == "unlock_release_permitted":
        doc["release_permitted"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_fluid_wsteth_probe_report(doc)))
    elif tamper_case == "unlock_promotion_evaluated":
        doc["promotion_evaluated"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_fluid_wsteth_probe_report(doc)))
    elif tamper_case == "unlock_direct_gate":
        doc["counts_toward_direct_5bps_gate"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_fluid_wsteth_probe_report(doc)))
    elif tamper_case == "shadow_false":
        doc["shadow_only"] = False
        artifact_path.write_bytes(canonical_json(seal_reth_fluid_wsteth_probe_report(doc)))
    elif tamper_case == "observation_only_false":
        doc["observation_only"] = False
        artifact_path.write_bytes(canonical_json(seal_reth_fluid_wsteth_probe_report(doc)))
    elif tamper_case == "nonzero_rpc_cost":
        doc["rpc_cost_usd_micros"] = 1
        artifact_path.write_bytes(canonical_json(seal_reth_fluid_wsteth_probe_report(doc)))
    elif tamper_case == "float_fee_pips":
        doc["fluid_pool"]["fee_pips"] = 100.5
        body = {k: v for k, v in doc.items() if k != "report_sha256"}
        artifact_path.write_bytes(json.dumps({**body, "report_sha256": "a" * 64}).encode("utf-8"))
    elif tamper_case == "resealed_verdict_mismatch":
        doc["first_hop_adapter_verdict"]["verdict"] = FLUID_VERDICT_KEEP
        doc["summary"]["verdict"] = FLUID_VERDICT_KEEP
        artifact_path.write_bytes(canonical_json(seal_reth_fluid_wsteth_probe_report(doc)))
    elif tamper_case == "resealed_eip170_margin_tamper":
        doc["parameters"]["eip170_executor_remaining_bytes"] = 2_428
        doc["first_hop_adapter_verdict"]["eip170_executor_remaining_bytes"] = 2_428
        artifact_path.write_bytes(canonical_json(seal_reth_fluid_wsteth_probe_report(doc)))
    elif tamper_case == "resealed_offline_nonzero_requests":
        doc = copy.deepcopy(samples["offline_standalone_no_ekubo"])
        doc["provenance"]["el_requests_used"] = 2
        artifact_path.write_bytes(canonical_json(seal_reth_fluid_wsteth_probe_report(doc)))
    elif tamper_case == "resealed_live_three_requests":
        doc["provenance"]["el_requests_used"] = 3
        artifact_path.write_bytes(canonical_json(seal_reth_fluid_wsteth_probe_report(doc)))
    elif tamper_case == "resealed_probe_binding_tamper":
        doc["provenance"]["probe_binding_sha256"] = "d" * 64
        artifact_path.write_bytes(canonical_json(seal_reth_fluid_wsteth_probe_report(doc)))
    else:
        raise AssertionError(f"unhandled tamper case: {tamper_case}")

    out_dir = tmp_path / f"refused_w64_fluid_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1796300000000",
            "--bench-iters",
            "5",
            "--reth-fluid-wsteth-probe-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


# ---------------------------------------------------------------------------
# Wave 65 Track 2: 37th (`reth_tri_deep_fluid_disjoint`) & 38th (`reth_tri_deep_3tx_shadow_bundle`)
# ---------------------------------------------------------------------------


def _sample_wave65_tri_deep_fluid_disjoint_reports() -> dict[str, dict[str, Any]]:
    """Build genuine sealed Wave 65 37th 4-strategy Fluid+Curve disjoint evaluator reports."""
    eth = 10**18
    cl_same, ws_same, cv_same, fl_same = _make_w65_disjoint_four_bundle(
        same_block=True,
        ek_liq=45_000 * eth,
        ek_lower_tick_spans=4,
    )
    live_companion = evaluate_reth_tri_deep_fluid_disjoint(
        cl_probe=cl_same,
        wsteth_pools=ws_same,
        curve_venues=cv_same,
        fluid_probe=fl_same,
        capture_mode=TRI_DISJOINT_CAPTURE_LIVE,
        rpc_requests_used=14,
        rpc_url_redacted="https://ethereum-rpc.publicnode.com",
        pinned_block_number=cl_same["block"]["block_number"],
        pinned_block_hash=cl_same["block"]["block_hash"],
        surge_deposits_eth_wei=(28 * eth, 56 * eth, 112 * eth),
        base_fees_wei=(250_000_000, 500_000_000),
    )
    assert verify_reth_tri_deep_fluid_disjoint_report(live_companion) is True
    assert live_companion["provenance"]["same_block_all_four"] is True
    assert live_companion["provenance"]["max_block_drift"] == 0
    assert (
        live_companion["summary"]["eip170_architecture_verdict"] == TRI_DISJOINT_VERDICT_COMPANION
    )

    cl_cb, ws_cb, cv_cb, fl_cb = _make_w65_disjoint_four_bundle(
        same_block=False,
        ek_liq=45_000 * eth,
        ek_lower_tick_spans=4,
    )
    offline_monolithic = evaluate_reth_tri_deep_fluid_disjoint(
        cl_probe=cl_cb,
        wsteth_pools=ws_cb,
        curve_venues=cv_cb,
        fluid_probe=fl_cb,
        capture_mode=TRI_DISJOINT_CAPTURE_OFFLINE,
        rpc_requests_used=0,
        surge_deposits_eth_wei=(56 * eth, 112 * eth),
        base_fees_wei=(250_000_000,),
        eip170_executor_remaining_bytes=4_000,
    )
    assert verify_reth_tri_deep_fluid_disjoint_report(offline_monolithic) is True
    assert offline_monolithic["provenance"]["same_block_all_four"] is False
    assert offline_monolithic["provenance"]["max_block_drift"] > 0
    assert (
        offline_monolithic["summary"]["eip170_architecture_verdict"]
        == TRI_DISJOINT_VERDICT_MONOLITHIC
    )

    offline_keep = evaluate_reth_tri_deep_fluid_disjoint(
        cl_probe=cl_same,
        wsteth_pools=ws_same,
        curve_venues=cv_same,
        fluid_probe=fl_same,
        capture_mode=TRI_DISJOINT_CAPTURE_OFFLINE,
        rpc_requests_used=0,
        surge_deposits_eth_wei=(28 * eth,),
        base_fees_wei=(250_000_000,),
        eip170_executor_remaining_bytes=800,
        companion_eip170_budget_bytes=5_000,
        estimated_companion_bytecode_bytes=6_500,
    )
    assert verify_reth_tri_deep_fluid_disjoint_report(offline_keep) is True
    assert offline_keep["summary"]["eip170_architecture_verdict"] == TRI_DISJOINT_VERDICT_KEEP
    assert (
        offline_keep["eip170_architecture_verdict"]["monolithic_executor"][
            "monolithic_post_margin_bytes"
        ]
        < 0
    )
    assert (
        offline_keep["eip170_architecture_verdict"]["companion_tx3_executor"][
            "companion_post_margin_bytes"
        ]
        < 0
    )

    return {
        "live_same_block_companion_verdict": live_companion,
        "offline_cross_block_monolithic_expanded": offline_monolithic,
        "offline_keep_2tx_only": offline_keep,
    }


def _sample_wave65_tri_deep_3tx_shadow_bundle_reports() -> dict[str, dict[str, Any]]:
    """Build genuine sealed Wave 65 38th 3-tx sequential PBS shadow bundle spec reports."""
    eth = 10**18
    tri_eval = _make_w65_3tx_tri_eval(
        surge_deposits_eth=(56, 84, 112),
        base_fees_wei=(250_000_000, 500_000_000),
    )
    fluid_probe = _make_w65_3tx_fluid_probe()

    fluid_rw = build_tri_deep_3tx_shadow_bundle_from_eval(
        tri_deep_eval=tri_eval,
        fluid_probe=fluid_probe,
        architecture_mode=TRI_DEEP_3TX_MODE_FLUID_DISJOINT,
        surge_deposit_eth_wei=112 * eth,
        base_fee_wei=250_000_000,
        bribe_policy=TRI_DEEP_3TX_BRIBE_REVERSE_WATERFALL,
        bribe_share_bps=9_000,
        base_nonce=42,
    )
    assert verify_tri_deep_3tx_shadow_bundle_report(fluid_rw) is True
    assert fluid_rw["summary"]["all_legs_pool_disjoint"] is True
    assert fluid_rw["summary"]["unique_pool_count"] == 5
    assert fluid_rw["summary"]["pool_overlap_count"] == 0
    assert fluid_rw["summary"]["builder_count"] == 4

    fluid_prop = build_tri_deep_3tx_shadow_bundle_from_eval(
        tri_deep_eval=tri_eval,
        fluid_probe=fluid_probe,
        architecture_mode=TRI_DEEP_3TX_MODE_FLUID_DISJOINT,
        surge_deposit_eth_wei=112 * eth,
        base_fee_wei=250_000_000,
        bribe_policy=TRI_DEEP_3TX_BRIBE_PROPORTIONAL,
        bribe_share_bps=9_000,
        base_nonce=42,
    )
    assert verify_tri_deep_3tx_shadow_bundle_report(fluid_prop) is True

    shared_rw = build_tri_deep_3tx_shadow_bundle_from_eval(
        tri_deep_eval=tri_eval,
        fluid_probe=None,
        architecture_mode=TRI_DEEP_3TX_MODE_SHARED_EKUBO,
        surge_deposit_eth_wei=112 * eth,
        base_fee_wei=250_000_000,
        bribe_policy=TRI_DEEP_3TX_BRIBE_REVERSE_WATERFALL,
        bribe_share_bps=9_000,
        base_nonce=7,
        builder_targets=("titan", "beaverbuild"),
    )
    assert verify_tri_deep_3tx_shadow_bundle_report(shared_rw) is True
    assert shared_rw["summary"]["all_legs_pool_disjoint"] is False
    assert shared_rw["summary"]["unique_pool_count"] == 4
    assert shared_rw["summary"]["pool_overlap_count"] == 1
    assert shared_rw["summary"]["fluid_disjoint_net_gain_vs_shared_wei"] is None
    assert shared_rw["summary"]["builder_count"] == 2

    zero_bribe = build_tri_deep_3tx_shadow_bundle_from_eval(
        tri_deep_eval=tri_eval,
        fluid_probe=fluid_probe,
        architecture_mode=TRI_DEEP_3TX_MODE_FLUID_DISJOINT,
        surge_deposit_eth_wei=56 * eth,
        base_fee_wei=250_000_000,
        bribe_policy=TRI_DEEP_3TX_BRIBE_REVERSE_WATERFALL,
        bribe_share_bps=0,
        base_nonce=1,
    )
    assert verify_tri_deep_3tx_shadow_bundle_report(zero_bribe) is True
    assert zero_bribe["summary"]["total_policy_bribe_wei"] == 0
    assert zero_bribe["summary"]["final_tx3_bribe_share_bps"] == 0
    assert zero_bribe["summary"]["bribe_concentration_lift_bps"] == 0

    return {
        "fluid_disjoint_reverse_waterfall": fluid_rw,
        "fluid_disjoint_proportional": fluid_prop,
        "shared_ekubo_reverse_waterfall": shared_rw,
        "zero_bribe_fluid_disjoint": zero_bribe,
    }


def test_opportunity_radar_wave65_37th_38th_disjoint_and_3tx_pbs_47key_manifest(
    tmp_path: Path,
) -> None:
    """Wave 65 expands parser flags 36 -> 38 & manifest keys 45 -> 47 with exact verification."""
    tri_samples = _sample_wave64_tri_deep_curve_eval_reports()
    fluid_samples = _sample_wave64_fluid_wsteth_probe_reports()
    disjoint_samples = _sample_wave65_tri_deep_fluid_disjoint_reports()
    pbs3_samples = _sample_wave65_tri_deep_3tx_shadow_bundle_reports()

    parser_flags = [
        opt
        for action in radar_mod.build_parser()._actions
        for opt in action.option_strings
        if opt.endswith("-json")
    ]
    assert len(parser_flags) >= 38
    assert "--reth-tri-deep-fluid-disjoint-json" in parser_flags
    assert "--reth-tri-deep-3tx-shadow-bundle-json" in parser_flags

    tri_path = tmp_path / "tri_deep_curve_eval_35.json"
    tri_path.write_bytes(canonical_json(tri_samples["cross_block_drift_plus3_eval_bytecode"]))
    fluid_path = tmp_path / "fluid_wsteth_probe_36.json"
    fluid_path.write_bytes(
        canonical_json(fluid_samples["live_2rpc_ekubo_56eth_crossover_112eth_cliff"])
    )
    disjoint_path = tmp_path / "tri_deep_fluid_disjoint_37.json"
    disjoint_bytes = canonical_json(disjoint_samples["live_same_block_companion_verdict"])
    disjoint_path.write_bytes(disjoint_bytes)
    pbs3_path = tmp_path / "tri_deep_3tx_shadow_bundle_38.json"
    pbs3_bytes = canonical_json(pbs3_samples["fluid_disjoint_reverse_waterfall"])
    pbs3_path.write_bytes(pbs3_bytes)

    out_36 = tmp_path / "radar-w65-35-36-only"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_36),
                "--now-ms",
                "1796400000000",
                "--bench-iters",
                "5",
                "--reth-tri-deep-curve-eval-json",
                str(tri_path),
                "--reth-fluid-wsteth-probe-json",
                str(fluid_path),
            ]
        )
        == 0
    )
    manifest_36 = json.loads((out_36 / "evidence_manifest.json").read_bytes())

    out_38 = tmp_path / "radar-w65-35-36-37-38"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_38),
                "--now-ms",
                "1796400000000",
                "--bench-iters",
                "5",
                "--reth-tri-deep-curve-eval-json",
                str(tri_path),
                "--reth-fluid-wsteth-probe-json",
                str(fluid_path),
                "--reth-tri-deep-fluid-disjoint-json",
                str(disjoint_path),
                "--reth-tri-deep-3tx-shadow-bundle-json",
                str(pbs3_path),
            ]
        )
        == 0
    )
    manifest_38 = json.loads((out_38 / "evidence_manifest.json").read_bytes())
    report_38 = json.loads((out_38 / "radar_report.json").read_bytes())
    assert len(manifest_38) == len(manifest_36) + 2
    assert (
        manifest_38["reth_tri_deep_fluid_disjoint_sha256"]
        == disjoint_samples["live_same_block_companion_verdict"]["report_sha256"]
    )
    assert (
        manifest_38["reth_tri_deep_3tx_shadow_bundle_sha256"]
        == pbs3_samples["fluid_disjoint_reverse_waterfall"]["report_sha256"]
    )

    dsec = report_38["reth_tri_deep_fluid_disjoint"]
    dsrc = disjoint_samples["live_same_block_companion_verdict"]
    assert len(dsec) == 36
    assert dsec["available"] is True
    assert dsec["status"] == "verified"
    assert dsec["schema"] == TRI_DEEP_FLUID_DISJOINT_SCHEMA
    assert dsec["report_sha256"] == dsrc["report_sha256"]
    assert dsec["eval_binding_sha256"] == dsrc["provenance"]["eval_binding_sha256"]
    assert dsec["source_file_sha256"] == sha256_hex(disjoint_bytes)
    assert dsec["capture_mode"] == TRI_DISJOINT_CAPTURE_LIVE
    assert dsec["rpc_requests_used"] == 14
    assert dsec["cl_probe_block_number"] == dsrc["provenance"]["cl_probe_block_number"]
    assert dsec["same_block_all_four"] is True
    assert dsec["max_block_drift"] == 0
    assert dsec["candidate_d_disjoint_pools_verified"] is True
    assert dsec["candidate_d_unique_pool_count"] == 5
    assert dsec["candidate_d_shared_pool_count"] == 0
    assert (
        dsec["incumbent_win_count"]
        + dsec["candidate_b_win_count"]
        + dsec["candidate_c_win_count"]
        + dsec["candidate_d_win_count"]
        + dsec["none_profitable_count"]
        == dsec["total_cells"]
    )
    assert (
        dsec["cells_candidate_d_beats_incumbent"]
        == (dsrc["summary"]["cells_candidate_d_beats_incumbent"])
    )
    assert (
        dsec["cells_candidate_d_beats_candidate_c"]
        == (dsrc["summary"]["cells_candidate_d_beats_candidate_c"])
    )
    assert (
        dsec["max_candidate_d_gain_vs_incumbent_wei"]
        == (dsrc["summary"]["max_candidate_d_gain_vs_incumbent_wei"])
    )
    assert (
        dsec["max_candidate_d_gain_vs_incumbent_bps"]
        == (dsrc["summary"]["max_candidate_d_gain_vs_incumbent_bps"])
    )
    assert (
        dsec["max_candidate_d_gain_vs_candidate_c_wei"]
        == (dsrc["summary"]["max_candidate_d_gain_vs_candidate_c_wei"])
    )
    assert (
        dsec["max_shared_first_hop_slippage_wei"]
        == (dsrc["summary"]["max_shared_first_hop_slippage_wei"])
    )
    assert dsec["eip170_architecture_verdict"] == TRI_DISJOINT_VERDICT_COMPANION
    assert (
        dsec["monolithic_post_margin_bytes"]
        == (
            dsrc["eip170_architecture_verdict"]["monolithic_executor"][
                "monolithic_post_margin_bytes"
            ]
        )
    )
    assert (
        dsec["companion_post_margin_bytes"]
        == (
            dsrc["eip170_architecture_verdict"]["companion_tx3_executor"][
                "companion_post_margin_bytes"
            ]
        )
    )
    assert dsec["rpc_cost_usd_micros"] == 0
    assert dsec["shadow_only"] is True
    assert dsec["observation_only"] is True
    assert dsec["execution_eligible"] is False
    assert dsec["release_permitted"] is False
    assert dsec["promotion_evaluated"] is False
    assert dsec["counts_toward_direct_5bps_gate"] is False
    _assert_no_floats(dsec)

    bsec = report_38["reth_tri_deep_3tx_shadow_bundle"]
    bsrc = pbs3_samples["fluid_disjoint_reverse_waterfall"]
    assert len(bsec) == 32
    assert bsec["available"] is True
    assert bsec["status"] == "verified"
    assert bsec["schema"] == TRI_DEEP_3TX_SHADOW_BUNDLE_SCHEMA
    assert bsec["report_sha256"] == bsrc["report_sha256"]
    assert bsec["spec_sha256"] == bsrc["pbs_bundle_spec"]["spec_sha256"]
    assert bsec["source_file_sha256"] == sha256_hex(pbs3_bytes)
    assert bsec["architecture_mode"] == TRI_DEEP_3TX_MODE_FLUID_DISJOINT
    assert bsec["bribe_policy"] == TRI_DEEP_3TX_BRIBE_REVERSE_WATERFALL
    assert bsec["builder_count"] == 4
    assert bsec["tx_count"] == 3
    assert bsec["all_legs_pool_disjoint"] is True
    assert bsec["unique_pool_count"] == 5
    assert bsec["pool_overlap_count"] == 0
    assert bsec["self_bid_collisions_admitted"] == 0
    assert bsec["sequential_depletion_accounted"] is True
    assert int(bsec["combined_net_before_bribe_wei"], 10) == (
        int(bsec["total_policy_bribe_wei"], 10)
        + int(bsec["combined_net_profit_after_bribe_wei"], 10)
    )
    assert bsec["final_tx3_bribe_share_bps"] == bsrc["summary"]["final_tx3_bribe_share_bps"]
    assert bsec["bribe_concentration_lift_bps"] == bsrc["summary"]["bribe_concentration_lift_bps"]
    assert bsec["fluid_disjoint_net_gain_vs_shared_wei"] == str(
        bsrc["summary"]["fluid_disjoint_net_gain_vs_shared_wei"]
    )
    assert bsec["total_gas_used"] == bsrc["summary"]["total_gas_used"]
    assert bsec["rpc_cost_usd_micros"] == 0
    assert bsec["shadow_only"] is True
    assert bsec["observation_only"] is True
    assert bsec["unsigned_only"] is True
    assert bsec["raw_signed_tx_present"] is False
    assert bsec["broadcast_attempted"] is False
    assert bsec["execution_eligible"] is False
    assert bsec["release_permitted"] is False
    assert bsec["promotion_evaluated"] is False
    assert bsec["counts_toward_direct_5bps_gate"] is False
    _assert_no_floats(bsec)

    # Alternate variants for both 37th and 38th ingest cleanly.
    for variant_name, doc in disjoint_samples.items():
        if variant_name == "live_same_block_companion_verdict":
            continue
        vp = tmp_path / f"disjoint_{variant_name}.json"
        vp.write_bytes(canonical_json(doc))
        out_v = tmp_path / f"radar-w65-disjoint-{variant_name}"
        assert (
            radar_main(
                [
                    "--mode",
                    "synthetic",
                    "--out",
                    str(out_v),
                    "--now-ms",
                    "1796400000000",
                    "--bench-iters",
                    "5",
                    "--reth-tri-deep-fluid-disjoint-json",
                    str(vp),
                ]
            )
            == 0
        )

    for variant_name, doc in pbs3_samples.items():
        if variant_name == "fluid_disjoint_reverse_waterfall":
            continue
        vp = tmp_path / f"pbs3_{variant_name}.json"
        vp.write_bytes(canonical_json(doc))
        out_v = tmp_path / f"radar-w65-pbs3-{variant_name}"
        assert (
            radar_main(
                [
                    "--mode",
                    "synthetic",
                    "--out",
                    str(out_v),
                    "--now-ms",
                    "1796400000000",
                    "--bench-iters",
                    "5",
                    "--reth-tri-deep-3tx-shadow-bundle-json",
                    str(vp),
                ]
            )
            == 0
        )


@pytest.mark.parametrize(
    "tamper_case",
    [
        "missing_file",
        "symlink_artifact",
        "bad_sha256",
        "missing_report_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_release_permitted",
        "unlock_promotion_evaluated",
        "unlock_direct_gate",
        "shadow_false",
        "observation_only_false",
        "nonzero_rpc_cost",
        "float_block_number",
        "resealed_disjoint_shared_pool",
        "resealed_winner_count_tamper",
        "resealed_verdict_mismatch",
        "resealed_eval_binding_tamper",
        "resealed_live_drift_tamper",
    ],
)
def test_opportunity_radar_refuses_tampered_wave65_tri_deep_fluid_disjoint(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    """Any tampered, symlinked, float-tainted, or unlocked 37th artifact fails closed (exit 2)."""
    samples = _sample_wave65_tri_deep_fluid_disjoint_reports()
    doc = copy.deepcopy(samples["live_same_block_companion_verdict"])
    artifact_path = tmp_path / f"bad_w65_disjoint_{tamper_case}.json"

    if tamper_case == "missing_file":
        pass
    elif tamper_case == "symlink_artifact":
        real_path = tmp_path / "real_disjoint.json"
        real_path.write_bytes(canonical_json(doc))
        artifact_path.symlink_to(real_path)
    elif tamper_case == "bad_sha256":
        doc["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(doc))
    elif tamper_case == "missing_report_sha256":
        doc.pop("report_sha256")
        artifact_path.write_bytes(canonical_json(doc))
    elif tamper_case == "bad_schema":
        doc["schema"] = "oasis.reth-tri-deep-fluid-disjoint.v999"
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_disjoint_report(doc)))
    elif tamper_case == "unlock_execution_eligible":
        doc["execution_eligible"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_disjoint_report(doc)))
    elif tamper_case == "unlock_release_permitted":
        doc["release_permitted"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_disjoint_report(doc)))
    elif tamper_case == "unlock_promotion_evaluated":
        doc["promotion_evaluated"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_disjoint_report(doc)))
    elif tamper_case == "unlock_direct_gate":
        doc["counts_toward_direct_5bps_gate"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_disjoint_report(doc)))
    elif tamper_case == "shadow_false":
        doc["shadow_only"] = False
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_disjoint_report(doc)))
    elif tamper_case == "observation_only_false":
        doc["observation_only"] = False
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_disjoint_report(doc)))
    elif tamper_case == "nonzero_rpc_cost":
        doc["rpc_cost_usd_micros"] = 1
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_disjoint_report(doc)))
    elif tamper_case == "float_block_number":
        doc["provenance"]["cl_probe_block_number"] = 26_762_000.0
        body = {k: v for k, v in doc.items() if k != "report_sha256"}
        artifact_path.write_bytes(json.dumps({**body, "report_sha256": "a" * 64}).encode("utf-8"))
    elif tamper_case == "resealed_disjoint_shared_pool":
        doc["pool_disjointness_proof"]["candidate_d_shared_pool_count"] = 1
        doc["summary"]["candidate_d_shared_pool_count"] = 1
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_disjoint_report(doc)))
    elif tamper_case == "resealed_winner_count_tamper":
        doc["summary"]["candidate_d_win_count"] = doc["summary"]["candidate_d_win_count"] + 1
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_disjoint_report(doc)))
    elif tamper_case == "resealed_verdict_mismatch":
        doc["eip170_architecture_verdict"]["verdict"] = TRI_DISJOINT_VERDICT_KEEP
        doc["summary"]["eip170_architecture_verdict"] = TRI_DISJOINT_VERDICT_KEEP
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_disjoint_report(doc)))
    elif tamper_case == "resealed_eval_binding_tamper":
        doc["provenance"]["eval_binding_sha256"] = "e" * 64
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_disjoint_report(doc)))
    elif tamper_case == "resealed_live_drift_tamper":
        doc["provenance"]["max_block_drift"] = 1
        doc["provenance"]["same_block_all_four"] = False
        doc["summary"]["max_block_drift"] = 1
        doc["summary"]["same_block_all_four"] = False
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_disjoint_report(doc)))
    else:
        raise AssertionError(f"unhandled tamper case: {tamper_case}")

    out_dir = tmp_path / f"refused_w65_disjoint_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1796400000000",
            "--bench-iters",
            "5",
            "--reth-tri-deep-fluid-disjoint-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


@pytest.mark.parametrize(
    "tamper_case",
    [
        "missing_file",
        "symlink_artifact",
        "bad_sha256",
        "missing_report_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_release_permitted",
        "unlock_promotion_evaluated",
        "unlock_direct_gate",
        "shadow_false",
        "observation_only_false",
        "unsigned_only_false",
        "raw_signed_tx_present_true",
        "broadcast_attempted_true",
        "nonzero_rpc_cost",
        "float_total_gas",
        "resealed_pool_overlap_tamper",
        "resealed_self_bid_collision_tamper",
        "resealed_bribe_conservation_drift",
        "resealed_can_revert_tamper",
        "resealed_spec_sha256_tamper",
    ],
)
def test_opportunity_radar_refuses_tampered_wave65_tri_deep_3tx_shadow_bundle(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    """Any tampered, symlinked, float-tainted, or unlocked 38th artifact fails closed (exit 2)."""
    samples = _sample_wave65_tri_deep_3tx_shadow_bundle_reports()
    doc = copy.deepcopy(samples["fluid_disjoint_reverse_waterfall"])
    artifact_path = tmp_path / f"bad_w65_pbs3_{tamper_case}.json"

    if tamper_case == "missing_file":
        pass
    elif tamper_case == "symlink_artifact":
        real_path = tmp_path / "real_pbs3.json"
        real_path.write_bytes(canonical_json(doc))
        artifact_path.symlink_to(real_path)
    elif tamper_case == "bad_sha256":
        doc["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(doc))
    elif tamper_case == "missing_report_sha256":
        doc.pop("report_sha256")
        artifact_path.write_bytes(canonical_json(doc))
    elif tamper_case == "bad_schema":
        doc["schema"] = "oasis.reth-tri-deep-3tx-shadow-bundle.v999"
        artifact_path.write_bytes(canonical_json(_reseal_w65_3tx_report(doc)))
    elif tamper_case == "unlock_execution_eligible":
        doc["execution_eligible"] = True
        artifact_path.write_bytes(canonical_json(_reseal_w65_3tx_report(doc)))
    elif tamper_case == "unlock_release_permitted":
        doc["release_permitted"] = True
        artifact_path.write_bytes(canonical_json(_reseal_w65_3tx_report(doc)))
    elif tamper_case == "unlock_promotion_evaluated":
        doc["promotion_evaluated"] = True
        artifact_path.write_bytes(canonical_json(_reseal_w65_3tx_report(doc)))
    elif tamper_case == "unlock_direct_gate":
        doc["counts_toward_direct_5bps_gate"] = True
        artifact_path.write_bytes(canonical_json(_reseal_w65_3tx_report(doc)))
    elif tamper_case == "shadow_false":
        doc["shadow_only"] = False
        artifact_path.write_bytes(canonical_json(_reseal_w65_3tx_report(doc)))
    elif tamper_case == "observation_only_false":
        doc["observation_only"] = False
        artifact_path.write_bytes(canonical_json(_reseal_w65_3tx_report(doc)))
    elif tamper_case == "unsigned_only_false":
        doc["unsigned_only"] = False
        artifact_path.write_bytes(canonical_json(_reseal_w65_3tx_report(doc)))
    elif tamper_case == "raw_signed_tx_present_true":
        doc["raw_signed_tx_present"] = True
        artifact_path.write_bytes(canonical_json(_reseal_w65_3tx_report(doc)))
    elif tamper_case == "broadcast_attempted_true":
        doc["broadcast_attempted"] = True
        artifact_path.write_bytes(canonical_json(_reseal_w65_3tx_report(doc)))
    elif tamper_case == "nonzero_rpc_cost":
        doc["rpc_cost_usd_micros"] = 1
        artifact_path.write_bytes(canonical_json(_reseal_w65_3tx_report(doc)))
    elif tamper_case == "float_total_gas":
        doc["summary"]["total_gas_used"] = 968_455.5
        body = {k: v for k, v in doc.items() if k != "report_sha256"}
        artifact_path.write_bytes(json.dumps({**body, "report_sha256": "a" * 64}).encode("utf-8"))
    elif tamper_case == "resealed_pool_overlap_tamper":
        doc["disjointness_ledger"]["pool_overlap_count"] = 1
        doc["summary"]["pool_overlap_count"] = 1
        artifact_path.write_bytes(canonical_json(_reseal_w65_3tx_report(doc)))
    elif tamper_case == "resealed_self_bid_collision_tamper":
        doc["disjointness_ledger"]["self_bid_collisions_admitted"] = 1
        doc["summary"]["self_bid_collisions_admitted"] = 1
        artifact_path.write_bytes(canonical_json(_reseal_w65_3tx_report(doc)))
    elif tamper_case == "resealed_bribe_conservation_drift":
        doc["bribe_allocation"]["total_policy_bribe_wei"] += 1
        doc["summary"]["total_policy_bribe_wei"] += 1
        artifact_path.write_bytes(canonical_json(_reseal_w65_3tx_report(doc)))
    elif tamper_case == "resealed_can_revert_tamper":
        doc["pbs_bundle_spec"]["canRevert"] = [False, False, True]
        artifact_path.write_bytes(canonical_json(_reseal_w65_3tx_report(doc)))
    elif tamper_case == "resealed_spec_sha256_tamper":
        doc["pbs_bundle_spec"]["spec_sha256"] = "b" * 64
        body = {k: v for k, v in doc.items() if k != "report_sha256"}
        artifact_path.write_bytes(
            canonical_json({**body, "report_sha256": sha256_hex(canonical_json(body))})
        )
    else:
        raise AssertionError(f"unhandled tamper case: {tamper_case}")

    out_dir = tmp_path / f"refused_w65_pbs3_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1796400000000",
            "--bench-iters",
            "5",
            "--reth-tri-deep-3tx-shadow-bundle-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


# ---------------------------------------------------------------------------
# Wave 66 Track 2: 39th (`reth_tri_deep_fluid_monitor`) 48-key manifest wiring
# ---------------------------------------------------------------------------


_W66_MONITOR_REPORTS_CACHE: dict[str, dict[str, Any]] = {}


def _sample_wave66_tri_deep_fluid_monitor_reports() -> dict[str, dict[str, Any]]:
    """Build genuine sealed Wave 66 39th multi-block Fluid+Curve monitor reports."""
    if _W66_MONITOR_REPORTS_CACHE:
        return copy.deepcopy(_W66_MONITOR_REPORTS_CACHE)
    live_mono = aggregate_reth_tri_deep_fluid_disjoint_reports(
        [
            _make_w66_monitor_mono_eval(
                26_762_000,
                same_block=True,
                capture_mode=TRI_DISJOINT_CAPTURE_LIVE,
            ),
            _make_w66_monitor_mono_eval(
                26_762_010,
                same_block=True,
                capture_mode=TRI_DISJOINT_CAPTURE_LIVE,
            ),
            _make_w66_monitor_mono_eval(
                26_762_020,
                same_block=True,
                capture_mode=TRI_DISJOINT_CAPTURE_LIVE,
            ),
        ],
        sample_sources=[TRI_MONITOR_SOURCE_LIVE] * 3,
        monitor_capture_mode=TRI_MONITOR_CAPTURE_LIVE,
        monitor_rpc_url_redacted="https://ethereum-rpc.publicnode.com",
        head_query_requests_used=1,
        live_sample_offsets=(20, 10, 0),
        live_head_block_number=26_762_020,
    )
    assert verify_reth_tri_deep_fluid_monitor_report(live_mono) is True
    assert (
        live_mono["window_summary"]["rolling_architecture_recommendation"]
        == TRI_MONITOR_REC_MONOLITHIC
    )
    assert live_mono["safety_invariants"]["all_same_block_all_four"] is True

    mixed_comp = aggregate_reth_tri_deep_fluid_disjoint_reports(
        [
            _make_w66_monitor_mono_eval(
                26_761_900,
                same_block=False,
                capture_mode=TRI_DISJOINT_CAPTURE_OFFLINE,
            ),
            _make_w66_monitor_companion_eval(
                26_761_950,
                same_block=True,
                capture_mode=TRI_DISJOINT_CAPTURE_OFFLINE,
            ),
            _make_w66_monitor_companion_eval(
                26_762_000,
                same_block=True,
                capture_mode=TRI_DISJOINT_CAPTURE_LIVE,
            ),
            _make_w66_monitor_mono_eval(
                26_762_015,
                same_block=True,
                capture_mode=TRI_DISJOINT_CAPTURE_LIVE,
            ),
        ],
        sample_sources=[
            TRI_MONITOR_SOURCE_OFFLINE,
            TRI_MONITOR_SOURCE_OFFLINE,
            TRI_MONITOR_SOURCE_LIVE,
            TRI_MONITOR_SOURCE_LIVE,
        ],
        monitor_capture_mode=TRI_MONITOR_CAPTURE_MIXED,
        monitor_rpc_url_redacted="https://ethereum-rpc.publicnode.com",
        head_query_requests_used=1,
        live_sample_offsets=(15, 0),
        live_head_block_number=26_762_015,
    )
    assert verify_reth_tri_deep_fluid_monitor_report(mixed_comp) is True
    assert (
        mixed_comp["window_summary"]["rolling_architecture_recommendation"]
        == TRI_MONITOR_REC_COMPANION
    )
    assert mixed_comp["safety_invariants"]["all_same_block_all_four"] is False

    offline_hold = aggregate_reth_tri_deep_fluid_disjoint_reports(
        [
            _make_w66_monitor_keep_eval(26_761_800, same_block=True),
            _make_w66_monitor_keep_eval(26_761_810, same_block=True),
            _make_w66_monitor_keep_eval(26_761_820, same_block=True),
        ],
        monitor_capture_mode=TRI_MONITOR_CAPTURE_OFFLINE,
    )
    assert verify_reth_tri_deep_fluid_monitor_report(offline_hold) is True
    assert (
        offline_hold["window_summary"]["rolling_architecture_recommendation"]
        == TRI_MONITOR_REC_HOLD
    )

    offline_insuff = aggregate_reth_tri_deep_fluid_disjoint_reports(
        [
            _make_w66_monitor_mono_eval(26_761_700, same_block=False),
            _make_w66_monitor_mono_eval(26_761_710, same_block=True),
        ],
        monitor_capture_mode=TRI_MONITOR_CAPTURE_OFFLINE,
    )
    assert verify_reth_tri_deep_fluid_monitor_report(offline_insuff) is True
    assert (
        offline_insuff["window_summary"]["rolling_architecture_recommendation"]
        == TRI_MONITOR_REC_INSUFFICIENT
    )

    _W66_MONITOR_REPORTS_CACHE.update(
        {
            "live_3block_monolithic_first": live_mono,
            "mixed_4block_companion_tx3": mixed_comp,
            "offline_3block_hold_incumbent": offline_hold,
            "offline_2block_insufficient": offline_insuff,
        }
    )
    return copy.deepcopy(_W66_MONITOR_REPORTS_CACHE)


def test_opportunity_radar_wave66_39th_tri_deep_fluid_monitor_48key_e2e(
    tmp_path: Path,
) -> None:
    """Wave 66 39th multi-block monitor expands manifest 47->48 keys with 0 floats."""
    disjoint_samples = _sample_wave65_tri_deep_fluid_disjoint_reports()
    pbs3_samples = _sample_wave65_tri_deep_3tx_shadow_bundle_reports()
    monitor_samples = _sample_wave66_tri_deep_fluid_monitor_reports()

    parser_flags = [
        opt
        for action in radar_mod.build_parser()._actions
        for opt in action.option_strings
        if opt.endswith("-json")
    ]
    assert len(parser_flags) >= 39
    assert "--reth-tri-deep-fluid-monitor-json" in parser_flags

    disjoint_path = tmp_path / "tri_deep_fluid_disjoint_37.json"
    disjoint_path.write_bytes(canonical_json(disjoint_samples["live_same_block_companion_verdict"]))
    pbs3_path = tmp_path / "tri_deep_3tx_shadow_bundle_38.json"
    pbs3_path.write_bytes(canonical_json(pbs3_samples["fluid_disjoint_reverse_waterfall"]))
    monitor_path = tmp_path / "tri_deep_fluid_monitor_39.json"
    monitor_bytes = canonical_json(monitor_samples["live_3block_monolithic_first"])
    monitor_path.write_bytes(monitor_bytes)

    out_38 = tmp_path / "radar-w66-37-38-only"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_38),
                "--now-ms",
                "1796400000000",
                "--bench-iters",
                "5",
                "--reth-tri-deep-fluid-disjoint-json",
                str(disjoint_path),
                "--reth-tri-deep-3tx-shadow-bundle-json",
                str(pbs3_path),
            ]
        )
        == 0
    )
    manifest_38 = json.loads((out_38 / "evidence_manifest.json").read_bytes())

    out_39 = tmp_path / "radar-w66-37-38-39"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_39),
                "--now-ms",
                "1796400000000",
                "--bench-iters",
                "5",
                "--reth-tri-deep-fluid-disjoint-json",
                str(disjoint_path),
                "--reth-tri-deep-3tx-shadow-bundle-json",
                str(pbs3_path),
                "--reth-tri-deep-fluid-monitor-json",
                str(monitor_path),
            ]
        )
        == 0
    )
    manifest_39 = json.loads((out_39 / "evidence_manifest.json").read_bytes())
    report_39 = json.loads((out_39 / "radar_report.json").read_bytes())
    assert len(manifest_39) == len(manifest_38) + 1
    assert (
        manifest_39["reth_tri_deep_fluid_monitor_sha256"]
        == monitor_samples["live_3block_monolithic_first"]["report_sha256"]
    )

    msec = report_39["reth_tri_deep_fluid_monitor"]
    msrc = monitor_samples["live_3block_monolithic_first"]
    assert len(msec) == 38
    assert msec["available"] is True
    assert msec["status"] == "verified"
    assert msec["schema"] == TRI_DEEP_FLUID_MONITOR_SCHEMA
    assert msec["report_sha256"] == msrc["report_sha256"]
    assert msec["monitor_binding_sha256"] == msrc["provenance"]["monitor_binding_sha256"]
    assert msec["source_file_sha256"] == sha256_hex(monitor_bytes)
    assert msec["monitor_capture_mode"] == TRI_MONITOR_CAPTURE_LIVE
    assert msec["total_monitor_rpc_requests_used"] == 43
    assert msec["sample_count"] == 3
    assert msec["same_block_sample_count"] == 3
    assert msec["cross_block_sample_count"] == 0
    assert msec["first_block_number"] == 26_762_000
    assert msec["last_block_number"] == 26_762_020
    assert msec["block_span"] == 20
    assert msec["max_observed_block_drift"] == 0
    assert msec["rolling_architecture_recommendation"] == TRI_MONITOR_REC_MONOLITHIC
    assert msec["monolithic_curve_only_same_block_count"] == 3
    assert msec["monolithic_curve_only_same_block_rate_bps"] == 10_000
    assert msec["companion_tx3_same_block_count"] == 0
    assert msec["companion_tx3_same_block_rate_bps"] == 0
    assert msec["ekubo_hit_tick_cap_same_block_count"] == 0
    assert msec["ekubo_hit_tick_cap_same_block_rate_bps"] == 0
    assert (
        msec["samples_candidate_d_beats_c_count"]
        == msrc["depth_and_regime_distributions"]["samples_candidate_d_beats_c_count"]
    )
    assert (
        msec["samples_candidate_d_beats_c_rate_bps"]
        == msrc["depth_and_regime_distributions"]["samples_candidate_d_beats_c_rate_bps"]
    )
    assert (
        msec["ekubo_capacity_median_wsteth_wei"]
        == msrc["depth_and_regime_distributions"]["ekubo_eth_wsteth_capacity_median_wsteth_wei"]
    )
    assert (
        msec["fluid_available_median_wsteth_wei"]
        == msrc["depth_and_regime_distributions"]["fluid_available_median_wsteth_wei"]
    )
    assert (
        msec["curve_reth_reserve_median_wei"]
        == msrc["depth_and_regime_distributions"]["curve_reth_reserve_median_wei"]
    )
    assert (
        msec["candidate_c_gain_median_wei"]
        == msrc["depth_and_regime_distributions"]["candidate_c_gain_median_wei"]
    )
    assert (
        msec["candidate_d_gain_median_wei"]
        == msrc["depth_and_regime_distributions"]["candidate_d_gain_median_wei"]
    )
    assert (
        msec["candidate_d_vs_c_gain_median_wei"]
        == msrc["depth_and_regime_distributions"]["candidate_d_vs_c_gain_median_wei"]
    )
    assert msec["all_same_block_all_four"] is True
    assert msec["rpc_cost_usd_micros"] == 0
    assert msec["shadow_only"] is True
    assert msec["observation_only"] is True
    assert msec["execution_eligible"] is False
    assert msec["release_permitted"] is False
    assert msec["promotion_evaluated"] is False
    assert msec["counts_toward_direct_5bps_gate"] is False
    assert all(type(v) is not float for v in msec.values())

    for variant_name in (
        "mixed_4block_companion_tx3",
        "offline_3block_hold_incumbent",
        "offline_2block_insufficient",
    ):
        v_path = tmp_path / f"monitor_{variant_name}.json"
        v_path.write_bytes(canonical_json(monitor_samples[variant_name]))
        v_out = tmp_path / f"radar-w66-{variant_name}"
        assert (
            radar_main(
                [
                    "--mode",
                    "synthetic",
                    "--out",
                    str(v_out),
                    "--now-ms",
                    "1796400000000",
                    "--bench-iters",
                    "5",
                    "--reth-tri-deep-fluid-monitor-json",
                    str(v_path),
                ]
            )
            == 0
        )
        v_rep = json.loads((v_out / "radar_report.json").read_bytes())
        v_sec = v_rep["reth_tri_deep_fluid_monitor"]
        assert v_sec["available"] is True
        assert (
            v_sec["rolling_architecture_recommendation"]
            == monitor_samples[variant_name]["window_summary"][
                "rolling_architecture_recommendation"
            ]
        )
        assert v_sec["counts_toward_direct_5bps_gate"] is False
        assert all(type(v) is not float for v in v_sec.values())


@pytest.mark.parametrize(
    "tamper_case",
    [
        "missing_file",
        "symlink_artifact",
        "bad_sha256",
        "missing_report_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_release_permitted",
        "unlock_promotion_evaluated",
        "unlock_direct_gate",
        "shadow_false",
        "observation_only_false",
        "nonzero_rpc_cost",
        "float_block_span",
        "resealed_sample_count_mismatch",
        "resealed_block_span_tamper",
        "resealed_rate_bps_tamper",
        "resealed_recommendation_tamper",
        "resealed_binding_sha256_tamper",
        "resealed_all_same_block_tamper",
        "resealed_median_wei_tamper",
        "resealed_rpc_requests_tamper",
    ],
)
def test_opportunity_radar_refuses_tampered_wave66_tri_deep_fluid_monitor(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    """Any tampered, symlinked, float-tainted, or unlocked 39th artifact fails closed (exit 2)."""
    samples = _sample_wave66_tri_deep_fluid_monitor_reports()
    doc = copy.deepcopy(samples["live_3block_monolithic_first"])
    artifact_path = tmp_path / f"bad_w66_monitor_{tamper_case}.json"

    if tamper_case == "missing_file":
        pass
    elif tamper_case == "symlink_artifact":
        real_path = tmp_path / "real_monitor.json"
        real_path.write_bytes(canonical_json(doc))
        artifact_path.symlink_to(real_path)
    elif tamper_case == "bad_sha256":
        doc["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(doc))
    elif tamper_case == "missing_report_sha256":
        doc.pop("report_sha256")
        artifact_path.write_bytes(canonical_json(doc))
    elif tamper_case == "bad_schema":
        doc["schema"] = "oasis.reth-tri-deep-fluid-disjoint-monitor.v999"
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_monitor_report(doc)))
    elif tamper_case == "unlock_execution_eligible":
        doc["execution_eligible"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_monitor_report(doc)))
    elif tamper_case == "unlock_release_permitted":
        doc["release_permitted"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_monitor_report(doc)))
    elif tamper_case == "unlock_promotion_evaluated":
        doc["promotion_evaluated"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_monitor_report(doc)))
    elif tamper_case == "unlock_direct_gate":
        doc["counts_toward_direct_5bps_gate"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_monitor_report(doc)))
    elif tamper_case == "shadow_false":
        doc["shadow_only"] = False
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_monitor_report(doc)))
    elif tamper_case == "observation_only_false":
        doc["observation_only"] = False
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_monitor_report(doc)))
    elif tamper_case == "nonzero_rpc_cost":
        doc["rpc_cost_usd_micros"] = 1
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_monitor_report(doc)))
    elif tamper_case == "float_block_span":
        doc["window_summary"]["block_span"] = 20.0
        body = {k: v for k, v in doc.items() if k != "report_sha256"}
        artifact_path.write_bytes(json.dumps({**body, "report_sha256": "a" * 64}).encode("utf-8"))
    elif tamper_case == "resealed_sample_count_mismatch":
        doc["window_summary"]["same_block_sample_count"] = 2
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_monitor_report(doc)))
    elif tamper_case == "resealed_block_span_tamper":
        doc["window_summary"]["block_span"] = 21
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_monitor_report(doc)))
    elif tamper_case == "resealed_rate_bps_tamper":
        doc["verdict_breakdown"]["same_block_only"][
            "monolithic_curve_only_without_fluid_rate_bps"
        ] = 9_999
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_monitor_report(doc)))
    elif tamper_case == "resealed_recommendation_tamper":
        doc["window_summary"]["rolling_architecture_recommendation"] = TRI_MONITOR_REC_HOLD
        doc["rolling_architecture_decision"]["rolling_architecture_recommendation"] = (
            TRI_MONITOR_REC_HOLD
        )
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_monitor_report(doc)))
    elif tamper_case == "resealed_binding_sha256_tamper":
        doc["provenance"]["monitor_binding_sha256"] = "c" * 64
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_monitor_report(doc)))
    elif tamper_case == "resealed_all_same_block_tamper":
        doc["safety_invariants"]["all_same_block_all_four"] = False
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_monitor_report(doc)))
    elif tamper_case == "resealed_median_wei_tamper":
        doc["depth_and_regime_distributions"]["ekubo_eth_wsteth_capacity_median_wsteth_wei"] = "1"
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_monitor_report(doc)))
    elif tamper_case == "resealed_rpc_requests_tamper":
        doc["provenance"]["total_monitor_rpc_requests_used"] = 999
        artifact_path.write_bytes(canonical_json(seal_reth_tri_deep_fluid_monitor_report(doc)))
    else:
        raise AssertionError(f"unhandled tamper case: {tamper_case}")

    out_dir = tmp_path / f"refused_w66_monitor_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1796400000000",
            "--bench-iters",
            "5",
            "--reth-tri-deep-fluid-monitor-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


# ---------------------------------------------------------------------------
# Wave 67 Finale Track 3: 40th (`reth_curve_osaka_gas_drill`) & 41st
# (`reth_curve_adapter_eip170_audit`) — FINAL MILESTONE 50-KEY MANIFEST
# ---------------------------------------------------------------------------


_W67_DRILL_CACHE: dict[str, dict[str, Any]] = {}
_W67_AUDIT_CACHE: dict[str, dict[str, Any]] = {}

_W67_FORK_BLOCK = 26_762_000
_W67_FORK_HASH = "0x" + "11" * 32
_W67_FORK_PARENT = "0x" + "22" * 32
_W67_FORK_TS = 1_798_900_000
_W67_FORK_BASE_FEE = 250_000_000
_W67_STETH_RATE_WAD = 1_228_500_000_000_000_000
_W67_RETH_RATE_WAD = 1_179_000_000_000_000_000
_W67_CURVE_WSTETH_RES = 24_820_000_000_000_000_000
_W67_CURVE_RETH_RES = 47_340_000_000_000_000_000
_W67_DONOR_BAL = 1_250_000 * 10**18
_W67_CURVE_RETH_OUT: dict[int, int] = {
    1: 847_200_000_000_000_000,
    5: 4_224_000_000_000_000_000,
    10: 8_405_000_000_000_000_000,
    24: 19_920_000_000_000_000_000,
    28: 23_120_000_000_000_000_000,
    56: 43_800_000_000_000_000_000,
}


def _w67_seal_drill(doc: dict[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in doc.items() if k != "report_sha256"}
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


def _w67_make_curve_venues_ref() -> dict[str, Any]:
    defaults: dict[str, tuple[int, int, int, dict[int, int]]] = {
        "curve_weth_reth_ng": (
            940_000_000_000_000_000,
            4_520_000_000_000_000_000,
            1_000_000,
            {1: 847_900_000_000_000_000, 5: 4_200_000_000_000_000_000},
        ),
        "curve_weth_reth_crypto": (
            12_510_000_000_000_000_000,
            13_790_000_000_000_000_000,
            4_870_000,
            {1: 847_500_000_000_000_000, 5: 4_215_000_000_000_000_000},
        ),
        "curve_reth_wsteth_stable": (
            53_550_000_000_000_000_000,
            10_040_000_000_000_000_000,
            4_000_000,
            {1: 847_600_000_000_000_000, 5: 4_232_000_000_000_000_000},
        ),
        "curve_wsteth_reth_crypto": (
            _W67_CURVE_WSTETH_RES,
            _W67_CURVE_RETH_RES,
            6_890_000,
            _W67_CURVE_RETH_OUT,
        ),
    }
    pools: dict[str, dict[str, Any]] = {}
    for spec in CURVE_VENUES_CANONICAL_POOLS:
        bal0, bal1, fee_raw, qmap = defaults[spec.pool_key]
        quotes_dict: dict[str, dict[str, Any]] = {}
        for size_eth in CURVE_VENUES_DEFAULT_LADDER:
            in_wei = (
                size_eth * 10**18
                if spec.leg_role == CURVE_VENUES_ROLE_DIRECT
                else compute_wsteth_input_wei(size_eth, _W67_STETH_RATE_WAD)
            )
            out_wei = qmap.get(size_eth)
            if out_wei is None:
                quotes_dict[str(size_eth)] = {
                    "input_amount_wei": str(in_wei),
                    "quotable": False,
                    "reth_out_wei": None,
                    "quote_unavailable_reason": CURVE_VENUES_QUOTE_REVERTED,
                }
            else:
                quotes_dict[str(size_eth)] = {
                    "input_amount_wei": str(in_wei),
                    "quotable": True,
                    "reth_out_wei": str(out_wei),
                    "quote_unavailable_reason": None,
                }
        pools[spec.pool_key] = {
            "address": spec.address,
            "coin0_address": spec.expected_coins[0],
            "coin1_address": spec.expected_coins[1],
            "balance0_wei": str(bal0),
            "balance1_wei": str(bal1),
            "fee_raw": str(fee_raw),
            "quotes_by_size_eth": quotes_dict,
        }
    snapshot = {
        "chain_id": CURVE_VENUES_CHAIN_ID,
        "block_number": _W67_FORK_BLOCK,
        "block_hash": _W67_FORK_HASH,
        "parent_hash": _W67_FORK_PARENT,
        "block_timestamp": _W67_FORK_TS,
        "base_fee_wei": str(_W67_FORK_BASE_FEE),
        "reth_exchange_rate_wad": str(_W67_RETH_RATE_WAD),
        "steth_per_token_wad": str(_W67_STETH_RATE_WAD),
        "size_ladder_eth": list(CURVE_VENUES_DEFAULT_LADDER),
        "pools": pools,
    }
    ref = build_reth_curve_venues_probe_report(snapshot=snapshot)
    assert verify_reth_curve_venues_probe_report(ref) is True
    return ref


def _w67_make_drill_observations(
    *,
    exchange_gas_base: int = 192_000,
    exchange_gas_step: int = 1_500,
    burn_gas: int = 74_500,
    drift_wei_by_size: dict[int, int] | None = None,
    failed_sizes: dict[int, str] | None = None,
) -> list[CurveSizeDrillObservation]:
    out: list[CurveSizeDrillObservation] = []
    for idx, size_eth in enumerate(DEFAULT_DRILL_SIZES_ETH):
        dx = compute_curve_size_dx_wsteth_wei(size_eth, _W67_STETH_RATE_WAD)
        if failed_sizes and size_eth in failed_sizes:
            out.append(
                CurveSizeDrillObservation(
                    size_eth=size_eth,
                    dx_wsteth_wei=dx,
                    executed=False,
                    get_dy_reth_wei=_W67_CURVE_RETH_OUT[size_eth],
                    wsteth_approve_gas_used=46_200,
                    revert_reason=failed_sizes[size_eth],
                )
            )
            continue
        get_dy = _W67_CURVE_RETH_OUT[size_eth]
        drift = 0 if not drift_wei_by_size else drift_wei_by_size.get(size_eth, 0)
        evm_out = get_dy + drift
        eth_val = (evm_out * _W67_RETH_RATE_WAD) // 10**18
        out.append(
            CurveSizeDrillObservation(
                size_eth=size_eth,
                dx_wsteth_wei=dx,
                executed=True,
                get_dy_reth_wei=get_dy,
                evm_actual_reth_out_wei=evm_out,
                wsteth_approve_gas_used=46_200,
                curve_exchange_gas_used=exchange_gas_base + idx * exchange_gas_step,
                reth_burn_gas_used=burn_gas,
                reth_get_eth_value_wei=eth_val,
                evm_eth_redeemed_wei=eth_val,
                caller_reth_residual_wei=0,
            )
        )
    return out


def _sample_wave67_curve_osaka_gas_drill_reports() -> dict[str, dict[str, Any]]:
    if _W67_DRILL_CACHE:
        return copy.deepcopy(_W67_DRILL_CACHE)
    curve_ref = _w67_make_curve_venues_ref()
    live_headroom = build_reth_curve_osaka_drill_report(
        capture_mode=CURVE_OSAKA_CAPTURE_LIVE,
        anvil_backend=CURVE_OSAKA_BACKEND_LOCAL,
        hardfork=DEFAULT_HARDFORK,
        chain_id=CURVE_VENUES_CHAIN_ID,
        fork_block_number=_W67_FORK_BLOCK,
        fork_block_hash=_W67_FORK_HASH,
        fork_parent_hash=_W67_FORK_PARENT,
        fork_block_timestamp=_W67_FORK_TS,
        fork_base_fee_wei=_W67_FORK_BASE_FEE,
        coin0_address=CURVE_WSTETH_ADDRESS,
        coin1_address=CURVE_RETH_ADDRESS,
        curve_wsteth_reserve_wei=_W67_CURVE_WSTETH_RES,
        curve_reth_reserve_wei=_W67_CURVE_RETH_RES,
        steth_per_token_wad=_W67_STETH_RATE_WAD,
        reth_exchange_rate_wad=_W67_RETH_RATE_WAD,
        donor_wsteth_balance_wei=_W67_DONOR_BAL,
        observations=_w67_make_drill_observations(),
        fork_url_redacted="https://ethereum-rpc.publicnode.com",
        curve_venues_report=curve_ref,
        curve_venues_file_sha256=sha256_hex(canonical_json(curve_ref)),
    )
    assert verify_reth_curve_osaka_drill_report(live_headroom) is True
    assert live_headroom["summary"]["gas_calibration_verdict"] == CURVE_OSAKA_VERDICT_HEADROOM

    offline_exact = build_reth_curve_osaka_drill_report(
        capture_mode=CURVE_OSAKA_CAPTURE_OFFLINE,
        anvil_backend=CURVE_OSAKA_BACKEND_OFFLINE,
        hardfork=DEFAULT_HARDFORK,
        chain_id=CURVE_VENUES_CHAIN_ID,
        fork_block_number=_W67_FORK_BLOCK,
        fork_block_hash=_W67_FORK_HASH,
        fork_parent_hash=_W67_FORK_PARENT,
        fork_block_timestamp=_W67_FORK_TS,
        fork_base_fee_wei=_W67_FORK_BASE_FEE,
        coin0_address=CURVE_WSTETH_ADDRESS,
        coin1_address=CURVE_RETH_ADDRESS,
        curve_wsteth_reserve_wei=_W67_CURVE_WSTETH_RES,
        curve_reth_reserve_wei=_W67_CURVE_RETH_RES,
        steth_per_token_wad=_W67_STETH_RATE_WAD,
        reth_exchange_rate_wad=_W67_RETH_RATE_WAD,
        donor_wsteth_balance_wei=_W67_DONOR_BAL,
        observations=_w67_make_drill_observations(
            exchange_gas_base=258_000,
            exchange_gas_step=500,
        ),
        offline_fixture_file_sha256="aa" * 32,
    )
    assert verify_reth_curve_osaka_drill_report(offline_exact) is True
    assert offline_exact["summary"]["gas_calibration_verdict"] == CURVE_OSAKA_VERDICT_EXACT

    offline_raise = build_reth_curve_osaka_drill_report(
        capture_mode=CURVE_OSAKA_CAPTURE_OFFLINE,
        anvil_backend=CURVE_OSAKA_BACKEND_OFFLINE,
        hardfork="prague",
        chain_id=CURVE_VENUES_CHAIN_ID,
        fork_block_number=_W67_FORK_BLOCK,
        fork_block_hash=_W67_FORK_HASH,
        fork_parent_hash=_W67_FORK_PARENT,
        fork_block_timestamp=_W67_FORK_TS,
        fork_base_fee_wei=_W67_FORK_BASE_FEE,
        coin0_address=CURVE_WSTETH_ADDRESS,
        coin1_address=CURVE_RETH_ADDRESS,
        curve_wsteth_reserve_wei=_W67_CURVE_WSTETH_RES,
        curve_reth_reserve_wei=_W67_CURVE_RETH_RES,
        steth_per_token_wad=_W67_STETH_RATE_WAD,
        reth_exchange_rate_wad=_W67_RETH_RATE_WAD,
        donor_wsteth_balance_wei=_W67_DONOR_BAL,
        observations=_w67_make_drill_observations(
            exchange_gas_base=270_000,
            exchange_gas_step=1_000,
            drift_wei_by_size={28: 1},
            failed_sizes={56: "curve_pool_slippage_revert"},
        ),
        offline_fixture_file_sha256="bb" * 32,
    )
    assert verify_reth_curve_osaka_drill_report(offline_raise) is True
    assert offline_raise["summary"]["gas_calibration_verdict"] == CURVE_OSAKA_VERDICT_RAISE

    _W67_DRILL_CACHE.update(
        {
            "live_osaka_headroom_with_probe": live_headroom,
            "offline_exact_470k_no_probe": offline_exact,
            "offline_raise_above_470k_partial_drift": offline_raise,
        }
    )
    return copy.deepcopy(_W67_DRILL_CACHE)


def _w67_make_executor_artifact(
    *,
    runtime_size: int = 22_147,
    creation_size: int = 22_980,
) -> dict[str, Any]:
    return {
        "bytecode": {"object": "0x" + ("61" * creation_size), "linkReferences": {}},
        "deployedBytecode": {"object": "0x" + ("60" * runtime_size), "linkReferences": {}},
        "methodIdentifiers": {
            sig: sel[2:] for sel, sig in CURVE_ADAPTER_EXISTING_SELECTORS.items()
        },
    }


def _sample_wave67_curve_adapter_eip170_audit_reports() -> dict[str, dict[str, Any]]:
    if _W67_AUDIT_CACHE:
        return copy.deepcopy(_W67_AUDIT_CACHE)
    mon_samples = _sample_wave66_tri_deep_fluid_monitor_reports()
    ready = build_reth_curve_adapter_eip170_audit_report(
        _w67_make_executor_artifact(),
        monitor_report=mon_samples["live_3block_monolithic_first"],
        artifact_source="contracts/out/OasisAtomicRethBurnExecutor.sol/OasisAtomicRethBurnExecutor.json",
    )
    assert verify_reth_curve_adapter_eip170_audit_report(ready) is True
    assert (
        ready["readiness_decision"]["contract_prototype_readiness"] == CURVE_ADAPTER_READINESS_READY
    )

    hold_absent = build_reth_curve_adapter_eip170_audit_report(
        _w67_make_executor_artifact(),
        monitor_report=None,
    )
    assert verify_reth_curve_adapter_eip170_audit_report(hold_absent) is True
    assert (
        hold_absent["readiness_decision"]["contract_prototype_readiness"]
        == CURVE_ADAPTER_READINESS_HOLD
    )
    assert (
        hold_absent["readiness_decision"]["readiness_reason"] == CURVE_ADAPTER_REASON_MONITOR_ABSENT
    )

    defer_comp = build_reth_curve_adapter_eip170_audit_report(
        _w67_make_executor_artifact(),
        monitor_report=mon_samples["mixed_4block_companion_tx3"],
    )
    assert verify_reth_curve_adapter_eip170_audit_report(defer_comp) is True
    assert (
        defer_comp["readiness_decision"]["contract_prototype_readiness"]
        == CURVE_ADAPTER_READINESS_DEFER
    )
    assert defer_comp["readiness_decision"]["readiness_reason"] == CURVE_ADAPTER_REASON_COMPANION

    defer_breached = build_reth_curve_adapter_eip170_audit_report(
        _w67_make_executor_artifact(runtime_size=22_800, creation_size=23_500),
        monitor_report=mon_samples["live_3block_monolithic_first"],
    )
    assert verify_reth_curve_adapter_eip170_audit_report(defer_breached) is True
    assert (
        defer_breached["readiness_decision"]["contract_prototype_readiness"]
        == CURVE_ADAPTER_READINESS_DEFER
    )
    assert (
        defer_breached["readiness_decision"]["readiness_reason"]
        == CURVE_ADAPTER_REASON_EIP170_BREACHED
    )

    hold_incumbent = build_reth_curve_adapter_eip170_audit_report(
        _w67_make_executor_artifact(),
        monitor_report=mon_samples["offline_3block_hold_incumbent"],
    )
    assert verify_reth_curve_adapter_eip170_audit_report(hold_incumbent) is True
    assert (
        hold_incumbent["readiness_decision"]["readiness_reason"]
        == CURVE_ADAPTER_REASON_KEEP_INCUMBENT
    )

    _W67_AUDIT_CACHE.update(
        {
            "ready_monolithic_with_monitor": ready,
            "hold_monitor_absent": hold_absent,
            "defer_companion_tx3_monitor": defer_comp,
            "defer_eip170_margin_breached": defer_breached,
            "hold_keep_incumbent_monitor": hold_incumbent,
        }
    )
    return copy.deepcopy(_W67_AUDIT_CACHE)


def test_opportunity_radar_wave67_40th_and_41st_50key_finale_e2e(tmp_path: Path) -> None:
    """Wave 67 40th & 41st artifacts expand manifest 48->49->50 keys with 0 floats."""
    monitor_samples = _sample_wave66_tri_deep_fluid_monitor_reports()
    drill_samples = _sample_wave67_curve_osaka_gas_drill_reports()
    audit_samples = _sample_wave67_curve_adapter_eip170_audit_reports()

    parser_flags = [
        opt
        for action in radar_mod.build_parser()._actions
        for opt in action.option_strings
        if opt.endswith("-json")
    ]
    assert len(parser_flags) == 41
    assert "--reth-curve-osaka-gas-drill-json" in parser_flags
    assert "--reth-curve-adapter-eip170-audit-json" in parser_flags

    monitor_path = tmp_path / "monitor_39.json"
    monitor_path.write_bytes(canonical_json(monitor_samples["live_3block_monolithic_first"]))
    drill_path = tmp_path / "curve_osaka_drill_40.json"
    drill_bytes = canonical_json(drill_samples["live_osaka_headroom_with_probe"])
    drill_path.write_bytes(drill_bytes)
    audit_path = tmp_path / "curve_adapter_eip170_41.json"
    audit_bytes = canonical_json(audit_samples["ready_monolithic_with_monitor"])
    audit_path.write_bytes(audit_bytes)

    out_39 = tmp_path / "radar-w67-39-only"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_39),
                "--now-ms",
                "1796400000000",
                "--bench-iters",
                "5",
                "--reth-tri-deep-fluid-monitor-json",
                str(monitor_path),
            ]
        )
        == 0
    )
    manifest_39 = json.loads((out_39 / "evidence_manifest.json").read_bytes())

    out_40 = tmp_path / "radar-w67-40"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_40),
                "--now-ms",
                "1796400000000",
                "--bench-iters",
                "5",
                "--reth-tri-deep-fluid-monitor-json",
                str(monitor_path),
                "--reth-curve-osaka-gas-drill-json",
                str(drill_path),
            ]
        )
        == 0
    )
    manifest_40 = json.loads((out_40 / "evidence_manifest.json").read_bytes())
    assert len(manifest_40) == len(manifest_39) + 1
    assert (
        manifest_40["reth_curve_osaka_gas_drill_sha256"]
        == drill_samples["live_osaka_headroom_with_probe"]["report_sha256"]
    )

    out_41 = tmp_path / "radar-w67-40-41-50key"
    assert (
        radar_main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_41),
                "--now-ms",
                "1796400000000",
                "--bench-iters",
                "5",
                "--reth-tri-deep-fluid-monitor-json",
                str(monitor_path),
                "--reth-curve-osaka-gas-drill-json",
                str(drill_path),
                "--reth-curve-adapter-eip170-audit-json",
                str(audit_path),
            ]
        )
        == 0
    )
    manifest_41 = json.loads((out_41 / "evidence_manifest.json").read_bytes())
    report_41 = json.loads((out_41 / "radar_report.json").read_bytes())
    assert len(manifest_41) == len(manifest_39) + 2
    assert (
        manifest_41["reth_curve_osaka_gas_drill_sha256"]
        == drill_samples["live_osaka_headroom_with_probe"]["report_sha256"]
    )
    assert (
        manifest_41["reth_curve_adapter_eip170_audit_sha256"]
        == audit_samples["ready_monolithic_with_monitor"]["report_sha256"]
    )

    dsec = report_41["reth_curve_osaka_gas_drill"]
    dsrc = drill_samples["live_osaka_headroom_with_probe"]
    assert len(dsec) == 38
    assert dsec["available"] is True
    assert dsec["status"] == "verified"
    assert dsec["schema"] == CURVE_OSAKA_DRILL_SCHEMA
    assert dsec["report_sha256"] == dsrc["report_sha256"]
    assert dsec["source_file_sha256"] == sha256_hex(drill_bytes)
    assert dsec["capture_mode"] == CURVE_OSAKA_CAPTURE_LIVE
    assert dsec["fork_block_number"] == _W67_FORK_BLOCK
    assert dsec["fork_block_hash"] == _W67_FORK_HASH
    assert dsec["hardfork"] == DEFAULT_HARDFORK
    assert dsec["size_count"] == 6
    assert dsec["executed_size_count"] == 6
    assert dsec["failed_size_count"] == 0
    assert dsec["all_sizes_executed"] is True
    assert dsec["all_exact_0wei_parity"] is True
    assert dsec["all_within_1bps_parity"] is True
    assert dsec["all_burn_eth_parity_0wei"] is True
    assert dsec["all_probe_get_dy_match_0wei"] is True
    assert dsec["all_offline_lower_bound_conservative"] is True
    assert dsec["max_abs_evm_vs_get_dy_drift_wei"] == "0"
    assert dsec["max_evm_vs_get_dy_drift_bps"] == 0
    assert dsec["conservative_baseline_gas"] == CURVE_OSAKA_BASELINE_GAS
    assert dsec["recommended_calibrated_curve_tx_base_gas"] == 410_000
    assert dsec["delta_vs_470k_gas"] == -60_000
    assert dsec["gas_calibration_verdict"] == CURVE_OSAKA_VERDICT_HEADROOM
    assert dsec["rpc_cost_usd_micros"] == 0
    assert dsec["shadow_only"] is True
    assert dsec["observation_only"] is True
    assert dsec["local_fork_only"] is True
    assert dsec["execution_eligible"] is False
    assert dsec["release_permitted"] is False
    assert dsec["promotion_evaluated"] is False
    assert dsec["counts_toward_direct_5bps_gate"] is False
    assert all(type(v) is not float for v in dsec.values())

    asec = report_41["reth_curve_adapter_eip170_audit"]
    asrc = audit_samples["ready_monolithic_with_monitor"]
    assert len(asec) == 40
    assert asec["available"] is True
    assert asec["status"] == "verified"
    assert asec["schema"] == CURVE_ADAPTER_EIP170_AUDIT_SCHEMA
    assert asec["report_sha256"] == asrc["report_sha256"]
    assert asec["source_file_sha256"] == sha256_hex(audit_bytes)
    assert asec["runtime_bytecode_bytes"] == 22_147
    assert asec["eip170_limit_bytes"] == CURVE_ADAPTER_EIP170_LIMIT
    assert asec["remaining_eip170_margin_bytes"] == 2_429
    assert asec["within_eip170_limit"] is True
    assert asec["creation_bytecode_bytes"] == 22_980
    assert asec["eip3860_initcode_limit_bytes"] == CURVE_ADAPTER_EIP3860_LIMIT
    assert asec["remaining_eip3860_margin_bytes"] == 26_172
    assert asec["within_eip3860_limit"] is True
    assert asec["estimated_curve_adapter_bytes"] == 1_200
    assert asec["safe_margin_floor_bytes"] == 1_024
    assert asec["projected_runtime_bytes"] == 23_347
    assert asec["projected_remaining_margin_bytes"] == 1_229
    assert asec["fits_within_eip170_safely"] is True
    assert asec["selector_hex"] == CURVE_ADAPTER_SELECTOR_HEX
    assert asec["packed_calldata_bytes"] == CURVE_ADAPTER_PACKED_BYTES
    assert asec["calldata_bytes_saved_vs_standard_abi"] == CURVE_ADAPTER_BYTES_SAVED
    assert asec["selector_non_collision_verified"] is True
    assert asec["monitor_provided"] is True
    assert asec["monitor_verified"] is True
    assert (
        asec["monitor_report_sha256"]
        == monitor_samples["live_3block_monolithic_first"]["report_sha256"]
    )
    assert asec["contract_prototype_readiness"] == CURVE_ADAPTER_READINESS_READY
    assert asec["readiness_reason"] == CURVE_ADAPTER_REASON_READY
    assert asec["safety_invariants_all_passed"] is True
    assert asec["contract_modified"] is False
    assert asec["rpc_requests_used"] == 0
    assert asec["rpc_cost_usd_micros"] == 0
    assert asec["shadow_only"] is True
    assert asec["observation_only"] is True
    assert asec["execution_eligible"] is False
    assert asec["release_permitted"] is False
    assert asec["promotion_evaluated"] is False
    assert asec["counts_toward_direct_5bps_gate"] is False
    assert all(type(v) is not float for v in asec.values())

    for vname in ("offline_exact_470k_no_probe", "offline_raise_above_470k_partial_drift"):
        vp = tmp_path / f"drill_{vname}.json"
        vp.write_bytes(canonical_json(drill_samples[vname]))
        vo = tmp_path / f"radar-w67-drill-{vname}"
        assert (
            radar_main(
                [
                    "--mode",
                    "synthetic",
                    "--out",
                    str(vo),
                    "--now-ms",
                    "1796400000000",
                    "--bench-iters",
                    "5",
                    "--reth-curve-osaka-gas-drill-json",
                    str(vp),
                ]
            )
            == 0
        )
        vs = json.loads((vo / "radar_report.json").read_bytes())["reth_curve_osaka_gas_drill"]
        assert (
            vs["gas_calibration_verdict"]
            == drill_samples[vname]["summary"]["gas_calibration_verdict"]
        )
        assert all(type(v) is not float for v in vs.values())

    for vname in (
        "hold_monitor_absent",
        "defer_companion_tx3_monitor",
        "defer_eip170_margin_breached",
        "hold_keep_incumbent_monitor",
    ):
        vp = tmp_path / f"audit_{vname}.json"
        vp.write_bytes(canonical_json(audit_samples[vname]))
        vo = tmp_path / f"radar-w67-audit-{vname}"
        assert (
            radar_main(
                [
                    "--mode",
                    "synthetic",
                    "--out",
                    str(vo),
                    "--now-ms",
                    "1796400000000",
                    "--bench-iters",
                    "5",
                    "--reth-curve-adapter-eip170-audit-json",
                    str(vp),
                ]
            )
            == 0
        )
        vs = json.loads((vo / "radar_report.json").read_bytes())["reth_curve_adapter_eip170_audit"]
        assert (
            vs["contract_prototype_readiness"]
            == audit_samples[vname]["readiness_decision"]["contract_prototype_readiness"]
        )
        assert vs["contract_modified"] is False
        assert all(type(v) is not float for v in vs.values())


@pytest.mark.parametrize(
    "tamper_case",
    [
        "missing_file",
        "symlink_artifact",
        "bad_sha256",
        "missing_report_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_release_permitted",
        "unlock_promotion_evaluated",
        "unlock_direct_gate",
        "shadow_false",
        "observation_only_false",
        "local_fork_only_false",
        "nonzero_rpc_cost",
        "float_recommended_gas",
        "resealed_executed_count_mismatch",
        "resealed_verdict_tamper",
        "resealed_recommended_gas_tamper",
        "resealed_parity_flag_tamper",
        "resealed_binding_tamper",
        "resealed_baseline_gas_tamper",
    ],
)
def test_opportunity_radar_refuses_tampered_wave67_curve_osaka_gas_drill(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    """Any tampered, symlinked, float-tainted, or unlocked 40th artifact fails closed (exit 2)."""
    doc = _sample_wave67_curve_osaka_gas_drill_reports()["live_osaka_headroom_with_probe"]
    artifact_path = tmp_path / f"bad_w67_drill_{tamper_case}.json"

    if tamper_case == "missing_file":
        pass
    elif tamper_case == "symlink_artifact":
        real_path = tmp_path / "real_drill.json"
        real_path.write_bytes(canonical_json(doc))
        artifact_path.symlink_to(real_path)
    elif tamper_case == "bad_sha256":
        doc["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(doc))
    elif tamper_case == "missing_report_sha256":
        doc.pop("report_sha256")
        artifact_path.write_bytes(canonical_json(doc))
    elif tamper_case == "bad_schema":
        doc["schema"] = "oasis.reth-curve-osaka-gas-drill.v999"
        artifact_path.write_bytes(canonical_json(_w67_seal_drill(doc)))
    elif tamper_case == "unlock_execution_eligible":
        doc["execution_eligible"] = True
        artifact_path.write_bytes(canonical_json(_w67_seal_drill(doc)))
    elif tamper_case == "unlock_release_permitted":
        doc["release_permitted"] = True
        artifact_path.write_bytes(canonical_json(_w67_seal_drill(doc)))
    elif tamper_case == "unlock_promotion_evaluated":
        doc["promotion_evaluated"] = True
        artifact_path.write_bytes(canonical_json(_w67_seal_drill(doc)))
    elif tamper_case == "unlock_direct_gate":
        doc["counts_toward_direct_5bps_gate"] = True
        artifact_path.write_bytes(canonical_json(_w67_seal_drill(doc)))
    elif tamper_case == "shadow_false":
        doc["shadow_only"] = False
        artifact_path.write_bytes(canonical_json(_w67_seal_drill(doc)))
    elif tamper_case == "observation_only_false":
        doc["observation_only"] = False
        artifact_path.write_bytes(canonical_json(_w67_seal_drill(doc)))
    elif tamper_case == "local_fork_only_false":
        doc["local_fork_only"] = False
        artifact_path.write_bytes(canonical_json(_w67_seal_drill(doc)))
    elif tamper_case == "nonzero_rpc_cost":
        doc["rpc_cost_usd_micros"] = 1
        artifact_path.write_bytes(canonical_json(_w67_seal_drill(doc)))
    elif tamper_case == "float_recommended_gas":
        doc["summary"]["recommended_calibrated_curve_tx_base_gas"] = 410_000.0
        body = {k: v for k, v in doc.items() if k != "report_sha256"}
        artifact_path.write_bytes(json.dumps({**body, "report_sha256": "a" * 64}).encode("utf-8"))
    elif tamper_case == "resealed_executed_count_mismatch":
        doc["summary"]["executed_size_count"] = 5
        artifact_path.write_bytes(canonical_json(_w67_seal_drill(doc)))
    elif tamper_case == "resealed_verdict_tamper":
        doc["summary"]["gas_calibration_verdict"] = CURVE_OSAKA_VERDICT_RAISE
        artifact_path.write_bytes(canonical_json(_w67_seal_drill(doc)))
    elif tamper_case == "resealed_recommended_gas_tamper":
        doc["summary"]["recommended_calibrated_curve_tx_base_gas"] = 415_000
        artifact_path.write_bytes(canonical_json(_w67_seal_drill(doc)))
    elif tamper_case == "resealed_parity_flag_tamper":
        doc["summary"]["all_exact_0wei_parity"] = False
        artifact_path.write_bytes(canonical_json(_w67_seal_drill(doc)))
    elif tamper_case == "resealed_binding_tamper":
        doc["provenance"]["drill_binding_sha256"] = "d" * 64
        artifact_path.write_bytes(canonical_json(_w67_seal_drill(doc)))
    elif tamper_case == "resealed_baseline_gas_tamper":
        doc["parameters"]["conservative_curve_wsteth_tx_base_gas"] = 450_000
        artifact_path.write_bytes(canonical_json(_w67_seal_drill(doc)))
    else:
        raise AssertionError(f"unhandled tamper case: {tamper_case}")

    out_dir = tmp_path / f"refused_w67_drill_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1796400000000",
            "--bench-iters",
            "5",
            "--reth-curve-osaka-gas-drill-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


@pytest.mark.parametrize(
    "tamper_case",
    [
        "missing_file",
        "symlink_artifact",
        "bad_sha256",
        "missing_report_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_release_permitted",
        "unlock_promotion_evaluated",
        "unlock_direct_gate",
        "shadow_false",
        "observation_only_false",
        "contract_modified_true",
        "nonzero_rpc_requests",
        "nonzero_rpc_cost",
        "float_runtime_bytes",
        "resealed_margin_mismatch",
        "resealed_selector_tamper",
        "resealed_packed_bytes_tamper",
        "resealed_readiness_tamper",
        "resealed_safety_invariant_false",
        "resealed_monitor_flag_mismatch",
        "resealed_binding_tamper",
    ],
)
def test_opportunity_radar_refuses_tampered_wave67_curve_adapter_eip170_audit(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    """Any tampered, symlinked, float-tainted, or unlocked 41st artifact fails closed (exit 2)."""
    doc = _sample_wave67_curve_adapter_eip170_audit_reports()["ready_monolithic_with_monitor"]
    artifact_path = tmp_path / f"bad_w67_audit_{tamper_case}.json"

    if tamper_case == "missing_file":
        pass
    elif tamper_case == "symlink_artifact":
        real_path = tmp_path / "real_audit.json"
        real_path.write_bytes(canonical_json(doc))
        artifact_path.symlink_to(real_path)
    elif tamper_case == "bad_sha256":
        doc["report_sha256"] = "0" * 64
        artifact_path.write_bytes(canonical_json(doc))
    elif tamper_case == "missing_report_sha256":
        doc.pop("report_sha256")
        artifact_path.write_bytes(canonical_json(doc))
    elif tamper_case == "bad_schema":
        doc["schema"] = "oasis.reth-curve-adapter-eip170-audit.v999"
        artifact_path.write_bytes(canonical_json(seal_reth_curve_adapter_eip170_audit_report(doc)))
    elif tamper_case == "unlock_execution_eligible":
        doc["execution_eligible"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_curve_adapter_eip170_audit_report(doc)))
    elif tamper_case == "unlock_release_permitted":
        doc["release_permitted"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_curve_adapter_eip170_audit_report(doc)))
    elif tamper_case == "unlock_promotion_evaluated":
        doc["promotion_evaluated"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_curve_adapter_eip170_audit_report(doc)))
    elif tamper_case == "unlock_direct_gate":
        doc["counts_toward_direct_5bps_gate"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_curve_adapter_eip170_audit_report(doc)))
    elif tamper_case == "shadow_false":
        doc["shadow_only"] = False
        artifact_path.write_bytes(canonical_json(seal_reth_curve_adapter_eip170_audit_report(doc)))
    elif tamper_case == "observation_only_false":
        doc["observation_only"] = False
        artifact_path.write_bytes(canonical_json(seal_reth_curve_adapter_eip170_audit_report(doc)))
    elif tamper_case == "contract_modified_true":
        doc["contract_modified"] = True
        artifact_path.write_bytes(canonical_json(seal_reth_curve_adapter_eip170_audit_report(doc)))
    elif tamper_case == "nonzero_rpc_requests":
        doc["rpc_requests_used"] = 1
        artifact_path.write_bytes(canonical_json(seal_reth_curve_adapter_eip170_audit_report(doc)))
    elif tamper_case == "nonzero_rpc_cost":
        doc["rpc_cost_usd_micros"] = 1
        artifact_path.write_bytes(canonical_json(seal_reth_curve_adapter_eip170_audit_report(doc)))
    elif tamper_case == "float_runtime_bytes":
        doc["bytecode_measurement"]["runtime_bytecode_bytes"] = 22_147.0
        body = {k: v for k, v in doc.items() if k != "report_sha256"}
        artifact_path.write_bytes(json.dumps({**body, "report_sha256": "a" * 64}).encode("utf-8"))
    elif tamper_case == "resealed_margin_mismatch":
        doc["bytecode_measurement"]["remaining_eip170_margin_bytes"] = 2_430
        artifact_path.write_bytes(canonical_json(seal_reth_curve_adapter_eip170_audit_report(doc)))
    elif tamper_case == "resealed_selector_tamper":
        doc["packed_calldata_codec"]["selector_hex"] = "0xdeadbeef"
        artifact_path.write_bytes(canonical_json(seal_reth_curve_adapter_eip170_audit_report(doc)))
    elif tamper_case == "resealed_packed_bytes_tamper":
        doc["packed_calldata_codec"]["packed_calldata_bytes"] = 164
        artifact_path.write_bytes(canonical_json(seal_reth_curve_adapter_eip170_audit_report(doc)))
    elif tamper_case == "resealed_readiness_tamper":
        doc["readiness_decision"]["contract_prototype_readiness"] = CURVE_ADAPTER_READINESS_HOLD
        artifact_path.write_bytes(canonical_json(seal_reth_curve_adapter_eip170_audit_report(doc)))
    elif tamper_case == "resealed_safety_invariant_false":
        doc["safety_invariants"]["no_delegatecall"] = False
        artifact_path.write_bytes(canonical_json(seal_reth_curve_adapter_eip170_audit_report(doc)))
    elif tamper_case == "resealed_monitor_flag_mismatch":
        doc["monitor_gate"]["monitor_verified"] = False
        artifact_path.write_bytes(canonical_json(seal_reth_curve_adapter_eip170_audit_report(doc)))
    elif tamper_case == "resealed_binding_tamper":
        doc["provenance"]["audit_binding_sha256"] = "e" * 64
        artifact_path.write_bytes(canonical_json(seal_reth_curve_adapter_eip170_audit_report(doc)))
    else:
        raise AssertionError(f"unhandled tamper case: {tamper_case}")

    out_dir = tmp_path / f"refused_w67_audit_{tamper_case}"
    code = radar_main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            "1796400000000",
            "--bench-iters",
            "5",
            "--reth-curve-adapter-eip170-audit-json",
            str(artifact_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()
