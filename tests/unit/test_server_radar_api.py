"""Tests for the read-only opportunity radar API (/api/v1/radar/*)."""

import copy
import json
import tempfile
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from oasis_agent.errors import ConfigurationError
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
    ZERO_ADDRESS as BURNABLE_COLLATERAL_ZERO_ADDRESS,
)
from oasis_agent.fastpath.reth_burnable_collateral_regime import (
    analyze_burnable_collateral_regime,
)
from oasis_agent.fastpath.reth_curve_adapter_spec import (
    EXISTING_EXECUTOR_AND_PBS_SELECTORS as CURVE_ADAPTER_EXISTING_SELECTORS,
)
from oasis_agent.fastpath.reth_curve_adapter_spec import (
    READINESS_DEFER_TO_COMPANION_TX3_DESIGN as CURVE_ADAPTER_READINESS_DEFER,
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
    VERDICT_EVALUATE_CURVE_WSTETH_SECOND_LEG as CURVE_VERDICT_WSTETH,
)
from oasis_agent.fastpath.reth_curve_venues import (
    VERDICT_KEEP_EKUBO_UNIV4_ONLY as CURVE_VERDICT_KEEP,
)
from oasis_agent.fastpath.reth_curve_venues import (
    WSTETH_ADDRESS as CURVE_WSTETH_ADDRESS,
)
from oasis_agent.fastpath.reth_dual_deep_multiblock import aggregate_dual_deep_2tx_drills
from oasis_agent.fastpath.reth_dual_deep_shadow import (
    CAPTURE_MODE_LIVE_MULTICALL3 as DUAL_DEEP_SHADOW_CAPTURE_LIVE,
)
from oasis_agent.fastpath.reth_dual_deep_shadow import (
    CAPTURE_MODE_OFFLINE as DUAL_DEEP_SHADOW_CAPTURE_OFFLINE,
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
    aggregate_dual_deep_2tx_shadow_bundles,
    verify_dual_deep_2tx_shadow_monitor_report,
)
from oasis_agent.fastpath.reth_dual_deep_whale import analyze_dual_deep_whale_splits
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
    verify_reth_fluid_wsteth_probe_report,
)
from oasis_agent.fastpath.reth_fluid_wsteth_probe import (
    QUOTE_UNAVAILABLE_EMPTY_REVERT as FLUID_WSTETH_EMPTY_REVERT,
)
from oasis_agent.fastpath.reth_fluid_wsteth_probe import (
    VERDICT_EVALUATE_FLUID_FOR_MULTI_EXIT_SURGES as FLUID_VERDICT_MULTI_EXIT,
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
)
from oasis_agent.fastpath.reth_saturn_el_balance_watch import (
    CAPTURE_MODE_LIVE_EL_PROBE as SATURN_EL_WATCH_CAPTURE_LIVE,
)
from oasis_agent.fastpath.reth_saturn_el_balance_watch import (
    CAPTURE_MODE_OFFLINE_SNAPSHOT as SATURN_EL_WATCH_CAPTURE_OFFLINE,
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
    build_burnable_collateral_audit,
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
)
from oasis_agent.fastpath.reth_saturn_joint_watch import (
    CAPTURE_MODE_LIVE_JOINT_REFRESH as SATURN_JOINT_WATCH_CAPTURE_LIVE,
)
from oasis_agent.fastpath.reth_saturn_joint_watch import (
    CAPTURE_MODE_OFFLINE_COMPOSITION as SATURN_JOINT_WATCH_CAPTURE_OFFLINE,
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
from oasis_agent.fastpath.reth_saturn_unlock_calendar import build_saturn_unlock_calendar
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
    verify_reth_tri_deep_curve_eval_report,
)
from oasis_agent.fastpath.reth_tri_deep_curve_eval import (
    VERDICT_EVALUATE_CURVE_ADAPTER_BYTECODE_BUDGET as TRI_DEEP_VERDICT_EVAL_BYTECODE,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_disjoint import (
    ARCH_VERDICT_EVALUATE_COMPANION_TX3_FLUID_CURVE_EXECUTOR as TRI_DISJOINT_VERDICT_COMPANION,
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
    verify_reth_tri_deep_fluid_monitor_report,
)
from oasis_agent.fastpath.reth_whale_exit_split import analyze_whale_exit_splits
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.server import routers_radar
from oasis_agent.server.app import create_app
from oasis_agent.server.config import load_server_config
from oasis_agent.server.console_contract import CONSOLE_VIEWS
from oasis_agent.server.routers_radar import (
    _BURNABLE_COLLATERAL_REGIME_SECTION_KEYS,
    _BURNABLE_COLLATERAL_REGIME_SECTION_KEYS_WITH_MIN_DUAL_LEG,
    _CURVE_ADAPTER_EIP170_AUDIT_SECTION_KEYS,
    _CURVE_OSAKA_GAS_DRILL_SECTION_KEYS,
    _CURVE_VENUES_PROBE_SECTION_KEYS,
    _DUAL_DEEP_CROSSOVER_SWEEP_SECTION_KEYS,
    _FLUID_WSTETH_PROBE_SECTION_KEYS,
    _LIVE_DEPOSIT_REGIME_SECTION_KEYS,
    _LIVE_DEPOSIT_REGIME_SECTION_KEYS_WITH_MIN_DUAL_LEG,
    _RADAR_JSON_LIMIT,
    _SATURN_EXIT_SETTLEMENT_FORECAST_SECTION_KEYS,
    _SATURN_JOINT_WATCH_SECTION_KEYS,
    _SATURN_JOINT_WATCH_SECTION_KEYS_WITH_AUDIT,
    _TRI_DEEP_3TX_SHADOW_BUNDLE_SECTION_KEYS,
    _TRI_DEEP_CURVE_EVAL_SECTION_KEYS,
    _TRI_DEEP_FLUID_DISJOINT_SECTION_KEYS,
    _TRI_DEEP_FLUID_MONITOR_SECTION_KEYS,
    MAX_MIN_DUAL_LEG_RETH_WEI,
    _build_reth_burnable_collateral_regime,
    _build_reth_curve_adapter_eip170_audit,
    _build_reth_curve_osaka_gas_drill,
    _build_reth_curve_venues_probe,
    _build_reth_dual_deep_crossover_sweep,
    _build_reth_fluid_wsteth_probe,
    _build_reth_live_deposit_regime,
    _build_reth_saturn_el_balance_watch,
    _build_reth_saturn_exit_settlement_forecast,
    _build_reth_saturn_joint_watch,
    _build_reth_tri_deep_3tx_shadow_bundle,
    _build_reth_tri_deep_curve_eval,
    _build_reth_tri_deep_fluid_disjoint,
    _build_reth_tri_deep_fluid_monitor,
    _validate_burnable_collateral_audit_dict,
)
from scripts import run_opportunity_radar as radar_cli
from scripts.probe_reth_beacon_unlock_countdown import probe_beacon_unlock_countdown
from scripts.probe_reth_wsteth_pools_snapshot import probe_wsteth_pools_snapshot
from scripts.run_reth_dual_deep_2tx_osaka_drill import (
    compute_drill_summary as compute_dual_2tx_drill_summary,
)
from scripts.run_reth_dual_deep_2tx_osaka_drill import (
    compute_surge_multi_base_fee_comparison as compute_dual_2tx_multi_bf,
)
from scripts.run_reth_dual_deep_2tx_shadow_monitor import (
    CROSSOVER_SWEEP_SCHEMA as DUAL_DEEP_CROSSOVER_SWEEP_SCHEMA,
)
from scripts.run_reth_dual_deep_2tx_shadow_monitor import (
    build_dual_deep_2tx_crossover_sweep_report,
    verify_dual_deep_2tx_crossover_sweep_report,
)
from scripts.run_reth_whale_exit_osaka_drill import (
    compute_inventory_replacement_metrics,
    compute_multi_base_fee_comparison,
)

from .server_helpers import make_server_config
from .test_probe_reth_wsteth_pools_snapshot import (
    _make_tick_clock as _make_wsteth_tick_clock,
)
from .test_probe_reth_wsteth_pools_snapshot import (
    _MockMainnetRpc as _MockWstethMainnetRpc,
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
    MP_3FE4 as _W62_EXIT_MP_3FE4,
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

RADAR_ROUTES = (
    "/api/v1/radar/summary",
    "/api/v1/radar/catalysts",
    "/api/v1/radar/engines",
    "/api/v1/radar/portfolio",
    "/api/v1/radar/capacity",
    "/api/v1/radar/reth-burn",
)
NOW_MS = 1_795_000_000_000


def _v1_report(*, now_ms: int = NOW_MS) -> dict[str, Any]:
    """Build a Wave 2 v1-shaped opportunity radar report without top_items or Stage 7."""
    return {
        "schema_version": "oasis-opportunity-radar-v1",
        "mode": "synthetic",
        "observed_at_ms": now_ms,
        "execution_eligible": False,
        "rust_fastpath_and_atomic_executor": {
            "cycles_evaluated": 6,
            "candidates_found": 1,
            "differential": {"bit_exact": True, "mismatches": 0},
        },
        "eqn_intelligence_and_launchpad_gate": {
            "eqn_news": {
                "status": "synthetic_replay",
                "error": None,
                "catalog_channels": 14,
                "channel": "all",
                "raw_sha256": sha256_hex(b"eqn-raw-v1"),
                "item_count": 2,
                "counts_by_kind": {
                    "oi_funding_crowding": 1,
                    "protocol_incident_freeze": 1,
                },
                "risk_freeze_count": 1,
                "nominated_verified_addresses": ["0x" + "11" * 20],
                "frozen_symbols": ["BAD"],
                "unmapped_symbols": [],
            },
            "launchpad_safety_gate": {
                "defer_case": {"status": "defer_until_decay", "earliest_safe_entry_ms": now_ms + 8},
                "approved_case": {"status": "approved", "effective_buy_tax_bps": 120},
                "soft_rug_case": {"status": "rejected", "reasons": ["creator_prior_rug"]},
                "all_expected_statuses_ok": True,
            },
        },
        "uniswapx_dutch_v3_intent_shadow": {
            "approved": True,
            "net_edge_bps": 86,
            "execution_eligible": False,
        },
        "aleph_cross_venue_and_saga": {
            "aleph_shm_v12": {"cross_language_match": True},
            "hedge_group_saga": {"halted_cleanly": True},
        },
    }


def _v2_report(*, now_ms: int = NOW_MS) -> dict[str, Any]:
    """Build a Wave 4 v2-shaped radar report with top_items and Stage 7 portfolio allocator."""
    report = _v1_report(now_ms=now_ms)
    report["schema_version"] = "oasis-opportunity-radar-v2"
    news = report["eqn_intelligence_and_launchpad_gate"]["eqn_news"]
    items = [
        {
            "id": "cat-1",
            "symbols": ["ETH"],
            "kind": "oi_funding_crowding",
            "risk_freeze": False,
            "actionable": True,
            "confidence_bps": 9500,
        },
        {
            "id": "cat-2",
            "symbols": ["BAD"],
            "kind": "protocol_incident_freeze",
            "risk_freeze": True,
            "actionable": False,
            "confidence_bps": 8500,
        },
        {
            "id": "cat-3",
            "symbols": ["AERO"],
            "kind": "tier1_listing",
            "risk_freeze": False,
            "actionable": True,
            "confidence_bps": 7800,
        },
        {
            "id": "cat-4",
            "symbols": ["VIRTUAL"],
            "kind": "fast_price_shock",
            "risk_freeze": False,
            "actionable": False,
            "confidence_bps": 5000,
        },
    ]
    news["top_items"] = items
    news["item_count"] = len(items)
    news["counts_by_kind"] = dict(Counter(item["kind"] for item in items))
    news["risk_freeze_count"] = sum(item["risk_freeze"] is True for item in items)
    report["evm_log_state_sync_and_liquidation"] = {
        "chain_id": 8453,
        "synced_pools": 12,
        "liquidation_candidates": 1,
    }
    report["base_time_predeploy_verification"] = {
        "chain_id": 8453,
        "block_timestamp_verified": True,
    }
    report["stage7_portfolio_allocator"] = {
        "execution_eligible": False,
        "total_capital_usd_micros": 500_000_000,
        "allocated_usd_micros": 125_000_000,
        "selected_sleeve_count": 2,
    }
    return report


def _write_radar_bundle(
    run_dir: Path,
    report: dict[str, Any],
    *,
    manifest_overrides: dict[str, Any] | None = None,
) -> tuple[Path, str]:
    run_dir.mkdir(parents=True, exist_ok=True)
    report_bytes = canonical_json(report) + b"\n"
    digest = sha256_hex(report_bytes)
    (run_dir / "radar_report.json").write_bytes(report_bytes)
    manifest: dict[str, Any] = {
        "schema_version": "oasis-opportunity-radar-manifest-v1",
        "mode": report.get("mode", "synthetic"),
        "observed_at_ms": report.get("observed_at_ms", NOW_MS),
        "execution_eligible": False,
        "radar_report_sha256": digest,
        "aleph_shm_probe_sha256": sha256_hex(b"aleph-shm-probe"),
        "eqn_raw_sha256": sha256_hex(b"eqn-raw"),
    }
    if manifest_overrides is not None:
        manifest.update(manifest_overrides)
    (run_dir / "evidence_manifest.json").write_bytes(canonical_json(manifest) + b"\n")
    return run_dir, digest


def _radar_client(tmp_path: Path, radar_run: Path | None) -> TestClient:
    root = tmp_path / "server"
    root.mkdir(exist_ok=True)
    config = make_server_config(root)
    object.__setattr__(config, "databases", replace(config.databases, radar_run=radar_run))
    return TestClient(create_app(config, environ={"OASIS_SERVER_OPS_TOKEN": "ops-token-alpha"}))


def test_server_config_parses_radar_run_strictly_without_startup_existence_check(
    tmp_path: Path,
) -> None:
    empty_cfg = tmp_path / "empty.toml"
    empty_cfg.write_text("", encoding="utf-8")
    assert load_server_config(empty_cfg).databases.radar_run is None

    configured_cfg = tmp_path / "radar.toml"
    configured_cfg.write_text(
        '[databases]\nradar_run = "data/radar/nonexistent-at-startup"\n',
        encoding="utf-8",
    )
    parsed = load_server_config(configured_cfg)
    assert parsed.databases.radar_run == Path("data/radar/nonexistent-at-startup")

    bad_cfg = tmp_path / "bad.toml"
    bad_cfg.write_text('[databases]\nradar_run = ""\n', encoding="utf-8")
    with pytest.raises(ConfigurationError, match=r"databases\.radar_run"):
        load_server_config(bad_cfg)


def test_unconfigured_radar_run_returns_404_and_rejects_mutations(tmp_path: Path) -> None:
    with _radar_client(tmp_path, None) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 404
            assert resp.json()["detail"] == "opportunity radar run not configured"
            assert client.post(route).status_code == 405


def test_v1_bundle_serves_all_radar_endpoints_and_etag_304(tmp_path: Path) -> None:
    run_dir, digest = _write_radar_bundle(tmp_path / "radar-v1", _v1_report())
    with _radar_client(tmp_path, run_dir) as client:
        summary_resp = client.get("/api/v1/radar/summary")
        assert summary_resp.status_code == 200
        summary = summary_resp.json()
        assert summary["schema_version"] == "oasis-opportunity-radar-v1"
        assert summary["mode"] == "synthetic"
        assert summary["observed_at_ms"] == NOW_MS
        assert summary["radar_report_sha256"] == digest
        assert summary["execution_eligible"] is False
        assert summary["engine_count"] == 4
        assert summary["engine_names"] == [
            "aleph_cross_venue_and_saga",
            "eqn_intelligence_and_launchpad_gate",
            "rust_fastpath_and_atomic_executor",
            "uniswapx_dutch_v3_intent_shadow",
        ]
        assert summary["eqn_news_summary"]["item_count"] == 2
        assert summary["portfolio_available"] is False

        # ETag conditional GET -> 304
        etag = summary_resp.headers["etag"]
        assert etag.startswith('"')
        cached = client.get("/api/v1/radar/summary", headers={"If-None-Match": etag})
        assert cached.status_code == 304
        assert cached.content == b""

        catalysts = client.get("/api/v1/radar/catalysts").json()
        assert catalysts["execution_eligible"] is False
        assert catalysts["radar_report_sha256"] == digest
        assert catalysts["status"] == "synthetic_replay"
        assert catalysts["item_count"] == 2
        assert catalysts["risk_freeze_count"] == 1
        assert catalysts["items"] == []
        assert catalysts["launchpad_safety_gate"]["all_expected_statuses_ok"] is True

        engines_all = client.get("/api/v1/radar/engines").json()
        assert engines_all["execution_eligible"] is False
        assert engines_all["radar_report_sha256"] == digest
        assert engines_all["schema_version"] == "oasis-opportunity-radar-v1"
        assert set(engines_all["engines"]) == set(summary["engine_names"])

        engine_one = client.get(
            "/api/v1/radar/engines",
            params={"name": "uniswapx_dutch_v3_intent_shadow"},
        ).json()
        assert list(engine_one["engines"]) == ["uniswapx_dutch_v3_intent_shadow"]
        assert engine_one["engines"]["uniswapx_dutch_v3_intent_shadow"]["net_edge_bps"] == 86

        missing_engine = client.get("/api/v1/radar/engines", params={"name": "no_such_engine"})
        assert missing_engine.status_code == 404
        assert missing_engine.json()["detail"] == "radar engine not found"

        portfolio_resp = client.get("/api/v1/radar/portfolio")
        assert portfolio_resp.status_code == 200
        assert portfolio_resp.json() == {
            "available": False,
            "execution_eligible": False,
            "radar_report_sha256": digest,
            "portfolio": None,
        }

        capacity_resp = client.get("/api/v1/radar/capacity")
        assert capacity_resp.status_code == 200
        capacity_body = capacity_resp.json()
        assert capacity_body["radar_report_sha256"] == digest
        assert capacity_body["execution_eligible"] is False
        assert capacity_body["release_permitted"] is False
        assert capacity_body["integrity"] == {
            "status": "verified",
            "manifest_verified": True,
            "radar_report_sha256": digest,
        }
        assert capacity_body["freshness"]["status"] == "verified_snapshot"
        assert capacity_body["freshness"]["observed_at_ms"] == NOW_MS
        assert capacity_body["capital_policy"]["available"] is False
        assert capacity_body["capital_policy"]["total_capital_usd_micros"] is None
        assert capacity_body["headroom"]["available"] is False
        assert capacity_body["headroom"]["can_deploy"] is False
        assert capacity_body["headroom"]["blocked_reason"] == "headroom_unavailable"
        assert capacity_body["oos_telemetry"]["available"] is False
        assert capacity_body["oos_telemetry"]["oos_trades_count"] is None
        assert capacity_body["pair_capacities"] == {
            "available": False,
            "pair_count": 0,
            "items": [],
        }
        cap_etag = capacity_resp.headers["etag"]
        assert (
            client.get("/api/v1/radar/capacity", headers={"If-None-Match": cap_etag}).status_code
            == 304
        )

        reth_resp = client.get("/api/v1/radar/reth-burn")
        assert reth_resp.status_code == 200
        reth_body = reth_resp.json()
        assert reth_body == {
            "available": False,
            "schema_version": "oasis-opportunity-radar-v1",
            "mode": "synthetic",
            "observed_at_ms": NOW_MS,
            "radar_report_sha256": digest,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "campaign": {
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
            },
            "direct_quote_validation": {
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
            },
            "split_routing": {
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
            },
        }
        reth_etag = reth_resp.headers["etag"]
        assert (
            client.get("/api/v1/radar/reth-burn", headers={"If-None-Match": reth_etag}).status_code
            == 304
        )


def test_v2_bundle_filters_catalysts_and_serves_stage7_portfolio(tmp_path: Path) -> None:
    report = _v2_report()
    # Non-bool truthy values must not pass the strict actionable filter.
    report["eqn_intelligence_and_launchpad_gate"]["eqn_news"]["top_items"][-1]["actionable"] = "yes"
    run_dir, digest = _write_radar_bundle(tmp_path / "radar-v2", report)
    with _radar_client(tmp_path, run_dir) as client:
        summary = client.get("/api/v1/radar/summary").json()
        assert summary["schema_version"] == "oasis-opportunity-radar-v2"
        assert summary["engine_count"] == 7
        assert summary["portfolio_available"] is True
        assert summary["execution_eligible"] is False

        all_items = client.get("/api/v1/radar/catalysts").json()
        assert all_items["item_count"] == all_items["matching_count"] == 4
        assert sum(all_items["counts_by_kind"].values()) == 4
        assert [item["id"] for item in all_items["items"]] == ["cat-1", "cat-2", "cat-3", "cat-4"]

        actionable = client.get(
            "/api/v1/radar/catalysts",
            params={"actionable_only": True},
        ).json()["items"]
        assert [item["id"] for item in actionable] == ["cat-1", "cat-3"]

        bounded = client.get(
            "/api/v1/radar/catalysts",
            params={"actionable_only": True, "limit": 1},
        ).json()
        assert [item["id"] for item in bounded["items"]] == ["cat-1"]
        assert bounded["item_count"] == 4
        assert bounded["matching_count"] == 2
        assert bounded["truncated"] is True

        assert client.get("/api/v1/radar/catalysts", params={"limit": 0}).status_code == 422
        assert client.get("/api/v1/radar/catalysts", params={"limit": 201}).status_code == 422

        portfolio = client.get("/api/v1/radar/portfolio").json()
        assert portfolio["available"] is True
        assert portfolio["execution_eligible"] is False
        assert portfolio["radar_report_sha256"] == digest
        assert portfolio["portfolio"]["selected_sleeve_count"] == 2
        assert portfolio["portfolio"]["allocated_usd_micros"] == 125_000_000

        reth_legacy_v2 = client.get("/api/v1/radar/reth-burn").json()
        assert reth_legacy_v2["available"] is False
        assert reth_legacy_v2["execution_eligible"] is False
        assert reth_legacy_v2["release_permitted"] is False
        assert reth_legacy_v2["radar_report_sha256"] == digest
        assert reth_legacy_v2["campaign"]["available"] is False
        assert reth_legacy_v2["campaign"]["burns"] is None
        assert reth_legacy_v2["direct_quote_validation"]["available"] is False
        assert reth_legacy_v2["direct_quote_validation"]["level_matches"] is None
        assert reth_legacy_v2["split_routing"]["available"] is False
        assert reth_legacy_v2["split_routing"]["burns_evaluated"] is None


@pytest.mark.parametrize(
    "mutation",
    [
        {"item_count": 2, "counts_by_kind": {"oi_funding_crowding": 1, "tier1_listing": 1}},
        {"counts_by_kind": {"oi_funding_crowding": 4}},
        {"counts_by_kind": {"oi_funding_crowding": 1}},
        {"risk_freeze_count": 0},
        {"risk_freeze_count": 2},
    ],
)
def test_radar_rejects_conflicting_counts_before_filtering(
    tmp_path: Path, mutation: dict[str, Any]
) -> None:
    report = _v2_report()
    report["eqn_intelligence_and_launchpad_gate"]["eqn_news"].update(mutation)
    run, _ = _write_radar_bundle(tmp_path / "radar", report)
    with _radar_client(tmp_path, run) as client:
        for path in (*RADAR_ROUTES, "/api/v1/radar/catalysts?limit=1&actionable_only=true"):
            assert client.get(path).status_code == 503


def _damage_missing_dir(run_dir: Path) -> None:
    for item in run_dir.iterdir():
        item.unlink()
    run_dir.rmdir()


def _damage_unlink(name: str) -> Any:
    return lambda run_dir: (run_dir / name).unlink()


def _damage_symlink(name: str) -> Any:
    def _apply(run_dir: Path) -> None:
        target = run_dir / f"{name}.real"
        (run_dir / name).replace(target)
        (run_dir / name).symlink_to(target)

    return _apply


def _damage_directory(name: str) -> Any:
    def _apply(run_dir: Path) -> None:
        (run_dir / name).unlink()
        (run_dir / name).mkdir()

    return _apply


def _damage_write_bytes(name: str, payload: bytes) -> Any:
    return lambda run_dir: (run_dir / name).write_bytes(payload)


def _damage_tamper_byte(run_dir: Path) -> None:
    raw = bytearray((run_dir / "radar_report.json").read_bytes())
    raw[-2] = ord(" ")
    (run_dir / "radar_report.json").write_bytes(bytes(raw))


def _damage_rehash_report(mutation: dict[str, Any]) -> Any:
    def _apply(run_dir: Path) -> None:
        report = json.loads((run_dir / "radar_report.json").read_text(encoding="utf-8"))
        report.update(mutation)
        _write_radar_bundle(run_dir, report)

    return _apply


def _damage_drop_all_engines(run_dir: Path) -> None:
    report = {
        "schema_version": "oasis-opportunity-radar-v1",
        "mode": "synthetic",
        "observed_at_ms": NOW_MS,
        "execution_eligible": False,
    }
    _write_radar_bundle(run_dir, report)


def _damage_oversized_report(run_dir: Path) -> None:
    report = _v1_report()
    base = canonical_json(report)
    padding_needed = (_RADAR_JSON_LIMIT + 1) - len(base)
    (run_dir / "radar_report.json").write_bytes(b" " * padding_needed + base)


def _damage_oversized_manifest(run_dir: Path) -> None:
    raw = (run_dir / "evidence_manifest.json").read_bytes()
    padding_needed = (_RADAR_JSON_LIMIT + 1) - len(raw)
    (run_dir / "evidence_manifest.json").write_bytes(b" " * padding_needed + raw)


FAIL_CLOSED_CASES = {
    "missing_run_dir": _damage_missing_dir,
    "missing_manifest": _damage_unlink("evidence_manifest.json"),
    "missing_report": _damage_unlink("radar_report.json"),
    "symlink_manifest": _damage_symlink("evidence_manifest.json"),
    "symlink_report": _damage_symlink("radar_report.json"),
    "directory_report": _damage_directory("radar_report.json"),
    "invalid_utf8_report": _damage_write_bytes("radar_report.json", b"\xff\xfe"),
    "invalid_json_manifest": _damage_write_bytes("evidence_manifest.json", b"{"),
    "nan_json_report": _damage_write_bytes("radar_report.json", b'{"execution_eligible":NaN}'),
    "non_dict_report": _damage_write_bytes("radar_report.json", b"[]"),
    "non_dict_manifest": _damage_write_bytes("evidence_manifest.json", b"[]"),
    "hash_mismatch_tampered_byte": _damage_tamper_byte,
    "report_execution_eligible_true_rehashed": _damage_rehash_report({"execution_eligible": True}),
    "report_execution_eligible_zero_rehashed": _damage_rehash_report({"execution_eligible": 0}),
    "manifest_execution_eligible_true": lambda d: _write_radar_bundle(
        d, _v1_report(), manifest_overrides={"execution_eligible": True}
    ),
    "observed_at_ms_bool_rehashed": _damage_rehash_report({"observed_at_ms": True}),
    "observed_at_ms_str_rehashed": _damage_rehash_report({"observed_at_ms": "1795000000000"}),
    "no_engine_sections": _damage_drop_all_engines,
    "non_dict_engine_section": _damage_rehash_report({"bad_engine": ["not-an-object"]}),
    "engine_execution_eligible_true": _damage_rehash_report(
        {"uniswapx_dutch_v3_intent_shadow": {"execution_eligible": True}}
    ),
    "oversized_report": _damage_oversized_report,
    "oversized_manifest": _damage_oversized_manifest,
}


@pytest.mark.parametrize("case", sorted(FAIL_CLOSED_CASES))
def test_corrupt_or_unauthorized_radar_bundle_fails_closed_503(tmp_path: Path, case: str) -> None:
    run_dir, _ = _write_radar_bundle(tmp_path / "radar-bad", _v1_report())
    FAIL_CLOSED_CASES[case](run_dir)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}
            assert str(tmp_path) not in resp.text


@pytest.mark.parametrize(
    "eqn_mutation",
    [
        {"eqn_news": ["not-a-dict"]},
        {"launchpad_safety_gate": "not-a-dict"},
        {"eqn_news": {"status": "ok", "top_items": "not-a-list"}},
        {"eqn_news": {"status": "ok", "top_items": [123]}},
    ],
)
def test_catalysts_fails_closed_on_malformed_eqn_sections(
    tmp_path: Path, eqn_mutation: dict[str, Any]
) -> None:
    report = _v1_report()
    report["eqn_intelligence_and_launchpad_gate"].update(eqn_mutation)
    run_dir, _ = _write_radar_bundle(tmp_path / "radar-bad-eqn", report)
    with _radar_client(tmp_path, run_dir) as client:
        resp = client.get("/api/v1/radar/catalysts")
        assert resp.status_code == 503
        assert resp.json()["detail"] == "opportunity radar bundle unavailable or corrupt"


def test_openapi_routes_match_console_views_and_meta_for_radar(tmp_path: Path) -> None:
    with _radar_client(tmp_path, None) as client:
        openapi_paths = client.get("/openapi.json").json()["paths"]
        api_paths = {path for path in openapi_paths if path.startswith("/api/v1")}
        for route in RADAR_ROUTES:
            assert route in api_paths
            assert set(openapi_paths[route].keys()) == {"get"}
            assert CONSOLE_VIEWS.get(route) == "research"
        assert api_paths <= set(CONSOLE_VIEWS)
        assert len(CONSOLE_VIEWS) == 56

        meta_endpoints = {ep["path"]: ep for ep in client.get("/api/v1/meta").json()["endpoints"]}
        assert len(meta_endpoints) == 56
        for route in RADAR_ROUTES:
            assert meta_endpoints[route]["methods"] == ["GET"]
            assert meta_endpoints[route]["console_view"] == "research"


def test_capacity_endpoint_serves_policy_headroom_oos_and_pair_capacities(
    tmp_path: Path,
) -> None:
    report = _v2_report()
    report["capacity_and_readiness"] = {
        "execution_eligible": False,
        "release_permitted": False,
        "capital_policy": {
            "schema_version": "oasis.capital-risk-policy.v1",
            "total_capital_usd_micros": 500_000_000,
            "max_daily_loss_usd_micros": 200_000_000,
            "max_cumulative_loss_usd_micros": 500_000_000,
            "reserve_buffer_bps": 1000,
            "max_single_clip_share_bps": 5000,
            "min_clip_usd_micros": 10_000_000,
            "assumed_tail_stress_bps": 250,
            "max_feed_age_seconds": 1800,
            "config_sha256": sha256_hex(b"risk-policy"),
        },
        "headroom": {
            "deployable_capital_usd_micros": 450_000_000,
            "deployable_notional_usd_micros": 225_000_000,
            "max_clip_usd_micros": 225_000_000,
            "min_clip_usd_micros": 10_000_000,
            "reserve_floor_usd_micros": 50_000_000,
            "remaining_daily_loss_usd_micros": 199_689_941,
            "remaining_cumulative_loss_usd_micros": 499_689_941,
            "locked_inventory_usd_micros": 0,
            "pending_commitments_usd_micros": 0,
            "can_deploy": True,
            "block_reason": None,
        },
        "oos_telemetry": {
            "oos_trades_count": 42,
            "oos_positive_trades_count": 14,
            "oos_lcb_net_edge_bps": -3,
            "oos_mean_net_edge_bps": -1.81,
            "oos_total_net_profit_usd": -0.177,
            "oos_total_net_profit_usd_micros": -177_000,
            "oos_max_drawdown_usd": 0.45,
            "ticks_completed": 100,
            "window_label": "wave12_100tick",
        },
        "pair_capacities": {
            "ETH-USD": {
                "coinbase_book_capacity_usdc": 225_000_000,
                "optimal_notional_usdc": 120_000_000,
            },
            "WELL-USD": {
                "coinbase_book_capacity_usdc": 19_000_000,
                "optimal_notional_usdc": 15_000_000,
            },
        },
        "freshness": {
            "status": "fresh",
            "max_age_seconds": 1800,
            "stale": False,
        },
    }
    run_dir, digest = _write_radar_bundle(tmp_path / "radar-cap", report)
    with _radar_client(tmp_path, run_dir) as client:
        resp = client.get("/api/v1/radar/capacity")
        assert resp.status_code == 200
        body = resp.json()
        assert body["radar_report_sha256"] == digest
        assert body["execution_eligible"] is False
        assert body["release_permitted"] is False
        assert body["integrity"]["status"] == "verified"
        assert body["integrity"]["manifest_verified"] is True
        assert body["freshness"]["status"] == "fresh"
        assert body["freshness"]["stale"] is False
        assert body["freshness"]["max_age_seconds"] == 1800
        assert body["capital_policy"]["available"] is True
        assert body["capital_policy"]["total_capital_usd_micros"] == 500_000_000
        assert body["capital_policy"]["max_daily_loss_usd_micros"] == 200_000_000
        assert body["headroom"]["available"] is True
        assert body["headroom"]["deployable_notional_usd_micros"] == 225_000_000
        assert body["headroom"]["remaining_daily_loss_usd_micros"] == 199_689_941
        assert body["headroom"]["can_deploy"] is True
        assert body["headroom"]["blocked_reason"] is None
        assert body["oos_telemetry"]["available"] is True
        assert body["oos_telemetry"]["oos_trades_count"] == 42
        assert body["oos_telemetry"]["oos_lcb_net_edge_bps"] == -3
        assert body["oos_telemetry"]["oos_total_net_profit_usd"] == -0.177
        assert body["pair_capacities"]["available"] is True
        assert body["pair_capacities"]["pair_count"] == 2
        assert [item["pair"] for item in body["pair_capacities"]["items"]] == [
            "ETH-USD",
            "WELL-USD",
        ]

        etag = resp.headers["etag"]
        assert (
            client.get("/api/v1/radar/capacity", headers={"If-None-Match": etag}).status_code == 304
        )


@pytest.mark.parametrize(
    "bad_section",
    [
        {"capital_policy": ["not-an-object"]},
        {"headroom": {"execution_eligible": True}},
        {"headroom": {"release_permitted": True}},
        {"oos_telemetry": {"oos_trades_count": True}},
        {"oos_telemetry": {"oos_trades_count": -1}},
        {"pair_capacities": "invalid"},
        {"pair_capacities": ["not-an-object"]},
        {"freshness": {"stale": "yes"}},
    ],
)
def test_capacity_endpoint_fails_closed_on_malformed_or_authorizing_sections(
    tmp_path: Path,
    bad_section: dict[str, Any],
) -> None:
    report = _v2_report()
    report["capacity_and_readiness"] = bad_section
    run_dir, _ = _write_radar_bundle(tmp_path / "radar-bad-cap", report)
    with _radar_client(tmp_path, run_dir) as client:
        resp = client.get("/api/v1/radar/capacity")
        assert resp.status_code == 503
        assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _valid_reth_burn_research() -> dict[str, Any]:
    return {
        "available": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "campaign": {
            "available": True,
            "dashboard_sha256": sha256_hex(b"reth-dashboard"),
            "from_block": 21_500_000,
            "to_block": 21_549_999,
            "block_span": 50_000,
            "input_slices": 14,
            "burns": 1581,
            "receipts": 1581,
            "requests_used": 412,
            "phase1_gates_passed": 3,
            "phase1_gates_total": 4,
            "gates": {
                "zero_gaps": {"passed": True, "detail": "PASS (gaps=0)", "value": 0},
                "target_burns_1500": {
                    "passed": True,
                    "detail": "PASS (1581/1500)",
                    "value": 1581,
                },
                "high_base_fee_traces_30": {
                    "passed": False,
                    "detail": "IN_PROGRESS (12/30)",
                    "value": 12,
                },
                "campaign_runs_completed": {
                    "passed": True,
                    "detail": "PASS (14/14)",
                    "value": 14,
                },
            },
            "promotion_evaluated": False,
        },
        "direct_quote_validation": {
            "available": True,
            "report_sha256": sha256_hex(b"reth-direct-replay"),
            "status": "insufficient_evidence",
            "plan_pin_matched": True,
            "level_matches": 11,
            "curve_pairs": 7,
            "paired_transactions": 18,
            "known_direct_transactions": 20,
            "paired_share_of_known_direct_bps": 9000,
            "pooled_median_abs_error_bps": 2,
            "fixed_size_blockers": ["burns_in_capture_gaps:2"],
        },
        "split_routing": {
            "available": True,
            "report_sha256": sha256_hex(b"reth-split-backtest"),
            "burns_evaluated": 1581,
            "multitick_feasible": 1520,
            "single_tick_feasible": 1390,
            "mega_burns_rescued": 130,
            "split_wins_count": 412,
            "tri_split_3leg_gas": 385_000,
            "savings_vs_best_single_wei": 18_446_744_073_709_551_617,
            "rust_parity_mismatches": 0,
        },
    }


def test_reth_burn_endpoint_serves_verified_telemetry_and_partial_sections(
    tmp_path: Path,
) -> None:
    report = _v2_report()
    report["reth_burn_research"] = _valid_reth_burn_research()
    run_dir, digest = _write_radar_bundle(tmp_path / "radar-reth", report)
    with _radar_client(tmp_path, run_dir) as client:
        resp = client.get("/api/v1/radar/reth-burn")
        assert resp.status_code == 200
        body = resp.json()
        assert body["available"] is True
        assert body["radar_report_sha256"] == digest
        assert body["execution_eligible"] is False
        assert body["release_permitted"] is False
        assert body["promotion_evaluated"] is False
        assert body["campaign"]["available"] is True
        assert body["campaign"]["burns"] == 1581
        assert body["campaign"]["phase1_gates_passed"] == 3
        assert body["campaign"]["phase1_gates_total"] == 4
        assert body["campaign"]["promotion_evaluated"] is False
        assert body["direct_quote_validation"]["available"] is True
        assert body["direct_quote_validation"]["status"] == "insufficient_evidence"
        assert body["direct_quote_validation"]["paired_transactions"] == 18
        assert body["direct_quote_validation"]["fixed_size_blockers"] == ["burns_in_capture_gaps:2"]
        assert body["split_routing"]["available"] is True
        assert body["split_routing"]["savings_vs_best_single_wei"] == 18_446_744_073_709_551_617
        assert body["split_routing"]["rust_parity_mismatches"] == 0

        etag = resp.headers["etag"]
        assert (
            client.get("/api/v1/radar/reth-burn", headers={"If-None-Match": etag}).status_code
            == 304
        )

    # Partial bundle (split_routing only) keeps missing subsections unavailable with null counts.
    partial_report = _v2_report()
    partial_report["reth_burn_research"] = {
        "execution_eligible": False,
        "release_permitted": False,
        "split_routing": {
            "report_sha256": sha256_hex(b"partial-split"),
            "burns_evaluated": 10,
            "multitick_feasible": 8,
            "single_tick_feasible": 6,
            "mega_burns_rescued": 2,
            "split_wins_count": 3,
            "tri_split_3leg_gas": 385_000,
            "savings_vs_best_single_wei": 500_000,
            "rust_parity_mismatches": None,
        },
    }
    partial_dir, _ = _write_radar_bundle(tmp_path / "radar-reth-partial", partial_report)
    with _radar_client(tmp_path, partial_dir) as client:
        partial_body = client.get("/api/v1/radar/reth-burn").json()
        assert partial_body["available"] is True
        assert partial_body["campaign"]["available"] is False
        assert partial_body["campaign"]["burns"] is None
        assert partial_body["direct_quote_validation"]["available"] is False
        assert partial_body["direct_quote_validation"]["status"] is None
        assert partial_body["split_routing"]["available"] is True
        assert partial_body["split_routing"]["rust_parity_mismatches"] is None

    # Explicit available=false section returns available=false and null counters.
    disabled_report = _v2_report()
    disabled_report["reth_burn_research"] = {
        "available": False,
        "execution_eligible": False,
        "release_permitted": False,
    }
    disabled_dir, _ = _write_radar_bundle(tmp_path / "radar-reth-disabled", disabled_report)
    with _radar_client(tmp_path, disabled_dir) as client:
        disabled_body = client.get("/api/v1/radar/reth-burn").json()
        assert disabled_body["available"] is False
        assert disabled_body["campaign"]["available"] is False
        assert disabled_body["direct_quote_validation"]["available"] is False
        assert disabled_body["split_routing"]["available"] is False


def _mutated_reth(patch: dict[str, Any]) -> dict[str, Any]:
    base = _valid_reth_burn_research()
    for key, val in patch.items():
        if isinstance(val, dict) and isinstance(base.get(key), dict):
            base[key] = {**base[key], **val}
        else:
            base[key] = val
    return base


RETH_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "missing_execution_eligible": {
        "release_permitted": False,
        "campaign": _valid_reth_burn_research()["campaign"],
    },
    "missing_release_permitted": {
        "execution_eligible": False,
        "campaign": _valid_reth_burn_research()["campaign"],
    },
    "execution_eligible_true": _mutated_reth({"execution_eligible": True}),
    "release_permitted_true": _mutated_reth({"release_permitted": True}),
    "top_promotion_evaluated_true": _mutated_reth({"promotion_evaluated": True}),
    "campaign_promotion_evaluated_true": _mutated_reth({"campaign": {"promotion_evaluated": True}}),
    "direct_promotion_evaluated_true": _mutated_reth(
        {"direct_quote_validation": {"promotion_evaluated": True}}
    ),
    "available_string": _mutated_reth({"available": "yes"}),
    "available_true_no_subsections": {
        "available": True,
        "execution_eligible": False,
        "release_permitted": False,
    },
    "available_false_conflict": _mutated_reth({"available": False}),
    "campaign_not_dict": _mutated_reth({"campaign": []}),
    "campaign_bad_sha256": _mutated_reth({"campaign": {"dashboard_sha256": "ABCD" * 16}}),
    "campaign_burns_bool": _mutated_reth({"campaign": {"burns": True}}),
    "campaign_burns_float": _mutated_reth({"campaign": {"burns": 15.5}}),
    "campaign_burns_negative": _mutated_reth({"campaign": {"burns": -1}}),
    "campaign_inverted_blocks": _mutated_reth(
        {"campaign": {"from_block": 200, "to_block": 100, "block_span": 1}}
    ),
    "campaign_block_span_mismatch": _mutated_reth({"campaign": {"block_span": 49_999}}),
    "campaign_gates_passed_exceeds_total": _mutated_reth({"campaign": {"phase1_gates_passed": 5}}),
    "campaign_gates_conflict_with_dict": _mutated_reth({"campaign": {"phase1_gates_passed": 2}}),
    "campaign_gate_passed_non_bool": _mutated_reth(
        {"campaign": {"gates": {"zero_gaps": {"passed": 1}}}}
    ),
    "campaign_gate_value_bool": _mutated_reth(
        {"campaign": {"gates": {"zero_gaps": {"passed": True, "value": True}}}}
    ),
    "campaign_gate_value_float": _mutated_reth(
        {"campaign": {"gates": {"zero_gaps": {"passed": True, "value": 1.25}}}}
    ),
    "direct_bad_status": _mutated_reth({"direct_quote_validation": {"status": "pass"}}),
    "direct_plan_pin_non_bool": _mutated_reth(
        {"direct_quote_validation": {"plan_pin_matched": "yes"}}
    ),
    "direct_level_matches_bool": _mutated_reth(
        {"direct_quote_validation": {"level_matches": True}}
    ),
    "direct_curve_pairs_negative": _mutated_reth({"direct_quote_validation": {"curve_pairs": -1}}),
    "direct_median_float": _mutated_reth(
        {"direct_quote_validation": {"pooled_median_abs_error_bps": 1.5}}
    ),
    "direct_paired_sum_mismatch": _mutated_reth(
        {"direct_quote_validation": {"paired_transactions": 19}}
    ),
    "direct_paired_exceeds_known": _mutated_reth(
        {"direct_quote_validation": {"known_direct_transactions": 10}}
    ),
    "direct_share_exceeds_10000": _mutated_reth(
        {"direct_quote_validation": {"paired_share_of_known_direct_bps": 10_001}}
    ),
    "direct_blockers_not_list": _mutated_reth(
        {"direct_quote_validation": {"fixed_size_blockers": "gap"}}
    ),
    "direct_blockers_non_str_item": _mutated_reth(
        {"direct_quote_validation": {"fixed_size_blockers": [123]}}
    ),
    "direct_within_threshold_with_blockers": _mutated_reth(
        {
            "direct_quote_validation": {
                "status": "within_threshold",
                "fixed_size_blockers": ["still_blocked"],
            }
        }
    ),
    "split_bad_sha256": _mutated_reth({"split_routing": {"report_sha256": "deadbeef"}}),
    "split_savings_str": _mutated_reth({"split_routing": {"savings_vs_best_single_wei": "12345"}}),
    "split_savings_negative": _mutated_reth({"split_routing": {"savings_vs_best_single_wei": -5}}),
    "split_savings_bool": _mutated_reth({"split_routing": {"savings_vs_best_single_wei": False}}),
    "split_rust_mismatch_float": _mutated_reth({"split_routing": {"rust_parity_mismatches": 0.5}}),
    "split_multitick_exceeds_evaluated": _mutated_reth(
        {"split_routing": {"multitick_feasible": 1582}}
    ),
    "split_rescued_exceeds_multitick": _mutated_reth(
        {"split_routing": {"mega_burns_rescued": 1521}}
    ),
    "split_wins_exceeds_multitick": _mutated_reth({"split_routing": {"split_wins_count": 1521}}),
    "split_single_plus_rescued_exceeds_evaluated": _mutated_reth(
        {"split_routing": {"single_tick_feasible": 1500, "mega_burns_rescued": 100}}
    ),
}


@pytest.mark.parametrize("case", sorted(RETH_CORRUPT_CASES))
def test_reth_burn_endpoint_fails_closed_across_all_radar_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_burn_research"] = RETH_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-reth-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _seal_artifact(body: dict[str, Any], *, hash_key: str) -> bytes:
    sealed = {**body, hash_key: sha256_hex(canonical_json(body))}
    return canonical_json(sealed) + b"\n"


def _sample_reth_artifacts() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    dashboard_body = {
        "schema": "oasis.reth-burn-campaign-dashboard.v1",
        "panel_summary": {
            "from_block": 21_500_000,
            "to_block": 21_549_999,
            "block_span": 50_000,
            "input_slices": 14,
            "burns": 1581,
            "receipts": 1581,
            "requests_used": 412,
            "rpc_cost_usd": "0",
        },
        "phase1_gates": {
            "scope": "collection_only",
            "promotion_evaluated": False,
            "overall_status": "PHASE1_IN_PROGRESS",
            "all_passed": False,
            "passed_count": 3,
            "total_count": 4,
            "gates": {
                "zero_gaps": {
                    "passed": True,
                    "status": "PASS",
                    "gap_count": 0,
                    "missing_blocks": 0,
                },
                "target_burns_1500": {
                    "passed": True,
                    "status": "PASS",
                    "current": 1581,
                    "target": 1500,
                },
                "high_base_fee_traces_30": {
                    "passed": False,
                    "status": "IN_PROGRESS",
                    "current": 12,
                    "target": 30,
                },
                "campaign_runs_completed": {
                    "passed": True,
                    "status": "PASS",
                    "current": 14,
                    "target": 14,
                },
            },
        },
        "execution_eligible": False,
        "release_permitted": False,
    }
    direct_body = {
        "schema": "oasis.reth-burn-executable-quotes.v1",
        "direct_quote_validation": {
            "status": "insufficient_evidence",
            "plan_pin_matched": True,
            "median_absolute_error_bps": 2,
            "promotion_evaluated": False,
            "coverage": {
                "level_matches": 11,
                "curve_pairs": 7,
                "paired_transactions": 18,
                "known_direct_transactions": 20,
                "paired_share_of_known_direct_bps": 9000,
            },
            "fixed_size_blockers": {
                "pools_without_level_matches": [],
                "burns_in_capture_gaps": 2,
                "burns_outside_panel": 0,
                "transactions_without_level_match": {"unpriced": 1},
            },
        },
        "execution_eligible": False,
        "release_permitted": False,
    }
    split_body = {
        "schema": "oasis.reth-burn-split-backtest.v1",
        "parameters": {
            "tri_split_3leg_gas": None,
            "route_gas_units": {"single": 210_000, "dual": 295_000, "tri": 385_000},
        },
        "route_engine": {
            "primary": "rust",
            "rust_kernel": {
                "status": "ok",
                "rust_parity_mismatches": 0,
            },
        },
        "totals": {
            "total_burns_replayed": 1581,
            "bitmap_feasible_burns": 1520,
            "single_tick_feasible_burns": 1390,
            "bitmap_rescued_megaburns": 130,
            "split_beats_single_burns": 412,
            "total_split_vs_single_venue_savings_wei": "18446744073709551617",
        },
        "execution_eligible": False,
        "release_permitted": False,
    }
    return dashboard_body, direct_body, split_body


def test_opportunity_radar_cli_ingests_verified_reth_artifacts_and_serves_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dash_body, direct_body, split_body = _sample_reth_artifacts()
    dash_path = tmp_path / "campaign_dashboard.json"
    direct_path = tmp_path / "executable_quotes_report.json"
    split_path = tmp_path / "split_backtest_report.json"
    dash_path.write_bytes(_seal_artifact(dash_body, hash_key="dashboard_sha256"))
    direct_path.write_bytes(_seal_artifact(direct_body, hash_key="report_sha256"))
    split_path.write_bytes(_seal_artifact(split_body, hash_key="report_sha256"))

    # Keep the CLI integration test independent of whether native liboasis_core is built.
    monkeypatch.setattr(
        radar_cli,
        "_run_rust_and_executor_engine",
        lambda **_kw: {"cycles_evaluated": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_evm_sync_and_liquidation_engine",
        lambda **_kw: {"sync_events_applied": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_cross_venue_and_aleph_engine",
        lambda **_kw: {
            "aleph_shm_v12": {"file_sha256": sha256_hex(b"stub-shm")},
            "execution_eligible": False,
        },
    )

    out_dir = tmp_path / "radar-with-reth"
    code = radar_cli.main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            str(NOW_MS),
            "--reth-dashboard-json",
            str(dash_path),
            "--reth-direct-replay-json",
            str(direct_path),
            "--reth-split-backtest-json",
            str(split_path),
        ]
    )
    assert code == 0

    manifest = json.loads((out_dir / "evidence_manifest.json").read_text(encoding="utf-8"))
    expected_dash_sha = sha256_hex(canonical_json(dash_body))
    expected_direct_sha = sha256_hex(canonical_json(direct_body))
    expected_split_sha = sha256_hex(canonical_json(split_body))
    assert manifest["reth_dashboard_sha256"] == expected_dash_sha
    assert manifest["reth_direct_replay_sha256"] == expected_direct_sha
    assert manifest["reth_split_backtest_sha256"] == expected_split_sha

    with _radar_client(tmp_path, out_dir) as client:
        resp = client.get("/api/v1/radar/reth-burn")
        assert resp.status_code == 200
        body = resp.json()
        assert body["available"] is True
        assert body["execution_eligible"] is False
        assert body["release_permitted"] is False
        assert body["promotion_evaluated"] is False
        assert body["campaign"]["dashboard_sha256"] == expected_dash_sha
        assert body["campaign"]["burns"] == 1581
        assert body["campaign"]["phase1_gates_passed"] == 3
        assert body["campaign"]["phase1_gates_total"] == 4
        assert body["campaign"]["gates"]["zero_gaps"]["passed"] is True
        assert body["campaign"]["gates"]["high_base_fee_traces_30"]["passed"] is False
        assert body["direct_quote_validation"]["report_sha256"] == expected_direct_sha
        assert body["direct_quote_validation"]["status"] == "insufficient_evidence"
        assert body["direct_quote_validation"]["paired_transactions"] == 18
        assert body["direct_quote_validation"]["pooled_median_abs_error_bps"] == 2
        assert body["direct_quote_validation"]["fixed_size_blockers"] == [
            "burns_in_capture_gaps:2",
            "transactions_without_level_match:unpriced=1",
        ]
        assert body["split_routing"]["report_sha256"] == expected_split_sha
        assert body["split_routing"]["burns_evaluated"] == 1581
        assert body["split_routing"]["tri_split_3leg_gas"] == 385_000
        assert body["split_routing"]["savings_vs_best_single_wei"] == 18_446_744_073_709_551_617
        assert body["split_routing"]["rust_parity_mismatches"] == 0


@pytest.mark.parametrize(
    "tamper_kind",
    [
        "tampered_dashboard_hash",
        "tampered_direct_hash",
        "tampered_split_hash",
        "dashboard_execution_eligible_true",
        "direct_release_permitted_true",
        "split_promotion_evaluated_true",
        "symlink_dashboard",
        "float_in_split",
        "duplicate_key_in_direct",
    ],
)
def test_opportunity_radar_cli_refuses_tampered_or_authorizing_reth_artifacts(
    tmp_path: Path,
    tamper_kind: str,
) -> None:
    dash_body, direct_body, split_body = _sample_reth_artifacts()
    dash_path = tmp_path / "dash.json"
    direct_path = tmp_path / "direct.json"
    split_path = tmp_path / "split.json"
    dash_path.write_bytes(_seal_artifact(dash_body, hash_key="dashboard_sha256"))
    direct_path.write_bytes(_seal_artifact(direct_body, hash_key="report_sha256"))
    split_path.write_bytes(_seal_artifact(split_body, hash_key="report_sha256"))

    if tamper_kind == "tampered_dashboard_hash":
        tampered = {**dash_body, "dashboard_sha256": "0" * 64}
        dash_path.write_bytes(canonical_json(tampered))
    elif tamper_kind == "tampered_direct_hash":
        raw = json.loads(direct_path.read_text(encoding="utf-8"))
        raw["direct_quote_validation"]["median_absolute_error_bps"] = 99
        direct_path.write_bytes(canonical_json(raw))
    elif tamper_kind == "tampered_split_hash":
        raw = json.loads(split_path.read_text(encoding="utf-8"))
        raw["totals"]["total_burns_replayed"] = 9999
        split_path.write_bytes(canonical_json(raw))
    elif tamper_kind == "dashboard_execution_eligible_true":
        dash_body["execution_eligible"] = True
        dash_path.write_bytes(_seal_artifact(dash_body, hash_key="dashboard_sha256"))
    elif tamper_kind == "direct_release_permitted_true":
        direct_body["release_permitted"] = True
        direct_path.write_bytes(_seal_artifact(direct_body, hash_key="report_sha256"))
    elif tamper_kind == "split_promotion_evaluated_true":
        split_body["promotion_evaluated"] = True
        split_path.write_bytes(_seal_artifact(split_body, hash_key="report_sha256"))
    elif tamper_kind == "symlink_dashboard":
        real = tmp_path / "dash.real.json"
        dash_path.replace(real)
        dash_path.symlink_to(real)
    elif tamper_kind == "float_in_split":
        split_path.write_bytes(b'{"execution_eligible":false,"release_permitted":false,"x":1.5}')
    elif tamper_kind == "duplicate_key_in_direct":
        direct_path.write_bytes(
            b'{"execution_eligible":false,"execution_eligible":false,"release_permitted":false}'
        )

    out_dir = tmp_path / f"refused-{tamper_kind}"
    code = radar_cli.main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            str(NOW_MS),
            "--reth-dashboard-json",
            str(dash_path),
            "--reth-direct-replay-json",
            str(direct_path),
            "--reth-split-backtest-json",
            str(split_path),
        ]
    )
    assert code == 2
    assert not (out_dir / "radar_report.json").exists()
    assert not (out_dir / "evidence_manifest.json").exists()


def _valid_reth_minipool_oracle(*, within_1_bps_hits: int | None = None) -> dict[str, Any]:
    section: dict[str, Any] = {
        "available": True,
        "schema": "oasis.reth-minipool-oracle-backtest.v1",
        "report_sha256": sha256_hex(b"wave27-minipool-oracle"),
        "share_source": "onchain_multicall_verified",
        "strictly_causal_onchain_verified": True,
        "transactions": 14,
        "floor_exact_hits": 11,
        "any_candidate_exact_hits": 13,
        "natural_32_exact_hits": 2,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    if within_1_bps_hits is not None:
        section["within_1_bps_hits"] = within_1_bps_hits
    return section


def _valid_reth_wsteth_forward(*, include_natural_v4: bool = True) -> dict[str, Any]:
    nat: dict[str, Any] | None = None
    if include_natural_v4:
        nat = {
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
                },
                "0x" + "f2" * 32: {
                    "total_natural_buys": 2,
                    "timely_paired_buys": 2,
                    "median_leg2_error_bps": {"numerator": "1", "denominator": "1"},
                    "max_leg2_error_bps": {"numerator": "2", "denominator": "1"},
                },
            },
            "counts_toward_direct_5bps_gate": False,
            "counts_toward_two_hop_threshold": False,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
        }
    return {
        "available": True,
        "schema": "oasis.reth-wsteth-forward-replay.v1",
        "report_sha256": sha256_hex(b"wave28-wsteth-forward"),
        "blocks_verified": 60,
        "timely_publication_confirmed_pairs": 58,
        "total_two_hop_fills": 2,
        "parent_predicted_exact_hits": 1,
        "natural_v4_swap_validation": nat,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _valid_reth_route_arbiter(*, joint: bool = False) -> dict[str, Any]:
    if joint:
        return {
            "available": True,
            "schema": "oasis.reth-joint-arbiter-replay.v1",
            "report_sha256": sha256_hex(b"wave30-joint-arbiter"),
            "blocks_evaluated": 45,
            "overlap_blocks_count": 45,
            "route_win_counts": {
                "direct_single": 14,
                "direct_split": 0,
                "light_inventory": 0,
                "none": 1,
                "wsteth_two_hop": 30,
            },
            "self_bid_collisions_admitted": 0,
            "crossover_medians_gwei": {"direct_single__vs__wsteth_two_hop": "0.389125"},
            "counts_toward_direct_5bps_gate": False,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
        }
    return {
        "available": True,
        "schema": "oasis.reth-route-arbiter-analysis.v1",
        "report_sha256": sha256_hex(b"wave29-route-arbiter"),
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


def _sample_wave27_30_cli_artifacts() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    minipool_body = {
        "schema": "oasis.reth-minipool-oracle-backtest.v1",
        "chain_id": 1,
        "share_source": "onchain_multicall_verified",
        "strictly_causal_onchain_verified": True,
        "evaluation": {
            "transactions": 14,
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
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    wsteth_body = {
        "schema": "oasis.reth-wsteth-forward-replay.v1",
        "chain_id": 1,
        "blocks_verified": 60,
        "timely_publication_confirmed_pairs": 58,
        "two_hop_validation": {
            "total_two_hop_fills": 2,
            "parent_predicted_exact_hits": {
                "count": 1,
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
        "natural_v4_swap_validation": {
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
        },
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    arbiter_body = {
        "schema": "oasis.reth-route-arbiter-analysis.v1",
        "chain_id": 1,
        "overlap_blocks_count": 12,
        "summary": {
            "blocks_evaluated": 180,
            "route_win_counts": {
                "direct_single": 54,
                "direct_split": 0,
                "light_inventory": 40,
                "none": 4,
                "wsteth_two_hop": 82,
            },
        },
        "family_crossovers": {
            "direct_single__vs__light_inventory": {
                "blocks_compared": 12,
                "crossover_blocks": 12,
                "median_crossover_gwei_decimal": "1.543374",
            },
            "direct_single__vs__wsteth_two_hop": {
                "blocks_compared": 12,
                "crossover_blocks": 10,
                "median_crossover_gwei_decimal": "0.334616025",
            },
            "light_inventory__vs__wsteth_two_hop": {
                "blocks_compared": 12,
                "crossover_blocks": 12,
                "median_crossover_gwei_decimal": "0.454371",
            },
        },
        "anti_self_bid_ledger": {
            "self_bid_collisions_prevented": 2,
            "self_bid_collisions_admitted": 0,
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
    return minipool_body, wsteth_body, arbiter_body


def test_wave27_30_cli_report_surfaces_across_radar_summary_engines_and_reth_burn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mp_body, wf_body, ra_body = _sample_wave27_30_cli_artifacts()
    mp_path = tmp_path / "minipool_oracle.json"
    wf_path = tmp_path / "wsteth_forward.json"
    ra_path = tmp_path / "route_arbiter.json"
    mp_path.write_bytes(_seal_artifact(mp_body, hash_key="report_sha256"))
    wf_path.write_bytes(_seal_artifact(wf_body, hash_key="report_sha256"))
    ra_path.write_bytes(_seal_artifact(ra_body, hash_key="report_sha256"))

    expected_mp_sha = sha256_hex(canonical_json(mp_body))
    expected_wf_sha = sha256_hex(canonical_json(wf_body))
    expected_ra_sha = sha256_hex(canonical_json(ra_body))

    monkeypatch.setattr(
        radar_cli,
        "_run_rust_and_executor_engine",
        lambda **_kw: {"cycles_evaluated": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_evm_sync_and_liquidation_engine",
        lambda **_kw: {"sync_events_applied": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_cross_venue_and_aleph_engine",
        lambda **_kw: {
            "aleph_shm_v12": {"file_sha256": sha256_hex(b"stub-shm")},
            "execution_eligible": False,
        },
    )

    out_dir = tmp_path / "radar-wave27-30"
    code = radar_cli.main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            str(NOW_MS),
            "--reth-minipool-oracle-json",
            str(mp_path),
            "--reth-wsteth-forward-json",
            str(wf_path),
            "--reth-route-arbiter-json",
            str(ra_path),
        ]
    )
    assert code == 0

    manifest = json.loads((out_dir / "evidence_manifest.json").read_text(encoding="utf-8"))
    assert manifest["reth_minipool_oracle_sha256"] == expected_mp_sha
    assert manifest["reth_wsteth_forward_sha256"] == expected_wf_sha
    assert manifest["reth_route_arbiter_sha256"] == expected_ra_sha

    with _radar_client(tmp_path, out_dir) as client:
        summary_resp = client.get("/api/v1/radar/summary")
        assert summary_resp.status_code == 200
        summary = summary_resp.json()
        assert summary["execution_eligible"] is False
        assert summary["engine_count"] == 10
        assert {
            "reth_minipool_oracle",
            "reth_wsteth_forward",
            "reth_route_arbiter",
        } <= set(summary["engine_names"])

        engines_resp = client.get("/api/v1/radar/engines")
        assert engines_resp.status_code == 200
        engines_body = engines_resp.json()
        assert engines_body["execution_eligible"] is False

        reth_resp = client.get("/api/v1/radar/reth-burn")
        assert reth_resp.status_code == 200
        reth_body = reth_resp.json()
        assert reth_body["available"] is False
        assert reth_body["execution_eligible"] is False
        assert reth_body["release_permitted"] is False
        assert reth_body["promotion_evaluated"] is False

        for container in (summary, engines_body["engines"], reth_body):
            mp = container["reth_minipool_oracle"]
            assert mp["available"] is True
            assert mp["schema"] == "oasis.reth-minipool-oracle-backtest.v1"
            assert mp["report_sha256"] == expected_mp_sha
            assert mp["share_source"] == "onchain_multicall_verified"
            assert mp["strictly_causal_onchain_verified"] is True
            assert mp["transactions"] == 14
            assert mp["floor_exact_hits"] == 11
            assert mp["any_candidate_exact_hits"] == 13
            assert mp["natural_32_exact_hits"] == 2
            assert mp["within_1_bps_hits"] is None
            assert mp["counts_toward_direct_5bps_gate"] is False
            assert mp["execution_eligible"] is False
            assert mp["release_permitted"] is False
            assert mp["promotion_evaluated"] is False

            wf = container["reth_wsteth_forward"]
            assert wf["available"] is True
            assert wf["schema"] == "oasis.reth-wsteth-forward-replay.v1"
            assert wf["report_sha256"] == expected_wf_sha
            assert wf["blocks_verified"] == 60
            assert wf["timely_publication_confirmed_pairs"] == 58
            assert wf["total_two_hop_fills"] == 2
            assert wf["parent_predicted_exact_hits"] == 1
            assert wf["natural_v4_swap_validation"]["timely_paired_buys"] == 3
            assert wf["natural_v4_swap_validation"]["median_leg2_error_bps"] == {
                "numerator": "0",
                "denominator": "1",
            }
            assert wf["counts_toward_direct_5bps_gate"] is False
            assert wf["execution_eligible"] is False
            assert wf["release_permitted"] is False
            assert wf["promotion_evaluated"] is False

            ra = container["reth_route_arbiter"]
            assert ra["available"] is True
            assert ra["schema"] == "oasis.reth-route-arbiter-analysis.v1"
            assert ra["report_sha256"] == expected_ra_sha
            assert ra["blocks_evaluated"] == 180
            assert ra["overlap_blocks_count"] == 12
            assert ra["route_win_counts"]["wsteth_two_hop"] == 82
            assert ra["self_bid_collisions_admitted"] == 0
            assert ra["crossover_medians_gwei"] == {
                "direct_single__vs__light_inventory": "1.543374",
                "direct_single__vs__wsteth_two_hop": "0.334616025",
                "light_inventory__vs__wsteth_two_hop": "0.454371",
            }
            assert ra["counts_toward_direct_5bps_gate"] is False
            assert ra["execution_eligible"] is False
            assert ra["release_permitted"] is False
            assert ra["promotion_evaluated"] is False

        # Single-engine query returns the normalized section cleanly.
        for key in ("reth_minipool_oracle", "reth_wsteth_forward", "reth_route_arbiter"):
            single = client.get("/api/v1/radar/engines", params={"name": key})
            assert single.status_code == 200
            assert single.json()["engines"][key] == summary[key]

        etag = reth_resp.headers["etag"]
        assert (
            client.get("/api/v1/radar/reth-burn", headers={"If-None-Match": etag}).status_code
            == 304
        )


def test_wave27_30_omission_backward_compat_and_optional_variants(tmp_path: Path) -> None:
    # 1. Legacy v2 bundle omitting all 3 sections preserves exact legacy keys.
    legacy_dir, _ = _write_radar_bundle(tmp_path / "radar-legacy-v2", _v2_report())
    with _radar_client(tmp_path, legacy_dir) as client:
        legacy_summary = client.get("/api/v1/radar/summary").json()
        legacy_engines = client.get("/api/v1/radar/engines").json()["engines"]
        legacy_reth = client.get("/api/v1/radar/reth-burn").json()
        for key in ("reth_minipool_oracle", "reth_wsteth_forward", "reth_route_arbiter"):
            assert key not in legacy_summary
            assert key not in legacy_engines
            assert key not in legacy_reth

    # 2. Optional within_1_bps_hits alias, null natural_v4, and joint arbiter schema work cleanly.
    report = _v2_report()
    mp = _valid_reth_minipool_oracle()
    mp["any_candidate_within_1_bps_hits"] = 14
    report["reth_minipool_oracle"] = mp
    report["reth_wsteth_forward"] = _valid_reth_wsteth_forward(include_natural_v4=False)
    report["reth_route_arbiter"] = _valid_reth_route_arbiter(joint=True)
    run_dir, _ = _write_radar_bundle(
        tmp_path / "radar-wave-variants",
        report,
        manifest_overrides={
            "reth_minipool_oracle_sha256": report["reth_minipool_oracle"]["report_sha256"],
            "reth_wsteth_forward_sha256": report["reth_wsteth_forward"]["report_sha256"],
            "reth_route_arbiter_sha256": report["reth_route_arbiter"]["report_sha256"],
        },
    )
    with _radar_client(tmp_path, run_dir) as client:
        summary = client.get("/api/v1/radar/summary").json()
        assert summary["reth_minipool_oracle"]["within_1_bps_hits"] == 14
        assert summary["reth_wsteth_forward"]["natural_v4_swap_validation"] is None
        assert summary["reth_route_arbiter"]["schema"] == "oasis.reth-joint-arbiter-replay.v1"
        assert summary["reth_route_arbiter"]["blocks_evaluated"] == 45

    # 3. Explicit available=False sections return unavailable skeletons when manifest omits hashes.
    disabled = _v2_report()
    disabled_flags = {
        "available": False,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    disabled["reth_minipool_oracle"] = dict(disabled_flags)
    disabled["reth_wsteth_forward"] = dict(disabled_flags)
    disabled["reth_route_arbiter"] = dict(disabled_flags)
    disabled_dir, _ = _write_radar_bundle(tmp_path / "radar-wave-disabled", disabled)
    with _radar_client(tmp_path, disabled_dir) as client:
        body = client.get("/api/v1/radar/reth-burn").json()
        assert body["reth_minipool_oracle"]["available"] is False
        assert body["reth_minipool_oracle"]["report_sha256"] is None
        assert body["reth_wsteth_forward"]["available"] is False
        assert body["reth_wsteth_forward"]["blocks_verified"] is None
        assert body["reth_route_arbiter"]["available"] is False
        assert body["reth_route_arbiter"]["blocks_evaluated"] is None


def _patch_wave_section(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, val in patch.items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = _patch_wave_section(out[key], val)
        else:
            out[key] = val
    return out


WAVE27_30_CORRUPT_CASES: dict[str, tuple[str, dict[str, Any]]] = {
    # Minipool oracle
    "mp_execution_eligible_true": (
        "reth_minipool_oracle",
        _patch_wave_section(_valid_reth_minipool_oracle(), {"execution_eligible": True}),
    ),
    "mp_release_permitted_true": (
        "reth_minipool_oracle",
        _patch_wave_section(_valid_reth_minipool_oracle(), {"release_permitted": True}),
    ),
    "mp_promotion_evaluated_true": (
        "reth_minipool_oracle",
        _patch_wave_section(_valid_reth_minipool_oracle(), {"promotion_evaluated": True}),
    ),
    "mp_direct_gate_true": (
        "reth_minipool_oracle",
        _patch_wave_section(
            _valid_reth_minipool_oracle(), {"counts_toward_direct_5bps_gate": True}
        ),
    ),
    "mp_missing_direct_gate": (
        "reth_minipool_oracle",
        {
            k: v
            for k, v in _valid_reth_minipool_oracle().items()
            if k != "counts_toward_direct_5bps_gate"
        },
    ),
    "mp_bad_schema": (
        "reth_minipool_oracle",
        _patch_wave_section(_valid_reth_minipool_oracle(), {"schema": "oasis.unknown.v1"}),
    ),
    "mp_bad_sha256": (
        "reth_minipool_oracle",
        _patch_wave_section(_valid_reth_minipool_oracle(), {"report_sha256": "ABCD" * 16}),
    ),
    "mp_bad_share_source": (
        "reth_minipool_oracle",
        _patch_wave_section(_valid_reth_minipool_oracle(), {"share_source": "guessed"}),
    ),
    "mp_causal_conflicts_source": (
        "reth_minipool_oracle",
        _patch_wave_section(
            _valid_reth_minipool_oracle(),
            {
                "share_source": "offline_protocol_formula_diagnostic",
                "strictly_causal_onchain_verified": True,
            },
        ),
    ),
    "mp_bool_transactions": (
        "reth_minipool_oracle",
        _patch_wave_section(_valid_reth_minipool_oracle(), {"transactions": True}),
    ),
    "mp_float_transactions": (
        "reth_minipool_oracle",
        _patch_wave_section(_valid_reth_minipool_oracle(), {"transactions": 14.0}),
    ),
    "mp_nested_float": (
        "reth_minipool_oracle",
        _patch_wave_section(_valid_reth_minipool_oracle(), {"extra": {"ratio": 0.5}}),
    ),
    "mp_floor_exceeds_any": (
        "reth_minipool_oracle",
        _patch_wave_section(_valid_reth_minipool_oracle(), {"floor_exact_hits": 14}),
    ),
    "mp_within1_below_exact": (
        "reth_minipool_oracle",
        _valid_reth_minipool_oracle(within_1_bps_hits=12),
    ),
    "mp_within1_conflict_alias": (
        "reth_minipool_oracle",
        _patch_wave_section(
            _valid_reth_minipool_oracle(within_1_bps_hits=14),
            {"any_candidate_within_1_bps_hits": 13},
        ),
    ),
    "mp_available_false_with_sha": (
        "reth_minipool_oracle",
        {
            "available": False,
            "report_sha256": sha256_hex(b"conflict"),
            "counts_toward_direct_5bps_gate": False,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
        },
    ),
    # wstETH 2-hop forward
    "wf_execution_eligible_true": (
        "reth_wsteth_forward",
        _patch_wave_section(_valid_reth_wsteth_forward(), {"execution_eligible": True}),
    ),
    "wf_direct_gate_true": (
        "reth_wsteth_forward",
        _patch_wave_section(_valid_reth_wsteth_forward(), {"counts_toward_direct_5bps_gate": True}),
    ),
    "wf_bad_schema": (
        "reth_wsteth_forward",
        _patch_wave_section(_valid_reth_wsteth_forward(), {"schema": "oasis.wrong.v1"}),
    ),
    "wf_zero_blocks": (
        "reth_wsteth_forward",
        _patch_wave_section(
            _valid_reth_wsteth_forward(),
            {"blocks_verified": 0, "timely_publication_confirmed_pairs": 0},
        ),
    ),
    "wf_timely_exceeds_pairs": (
        "reth_wsteth_forward",
        _patch_wave_section(
            _valid_reth_wsteth_forward(), {"timely_publication_confirmed_pairs": 60}
        ),
    ),
    "wf_parent_hits_exceeds_fills": (
        "reth_wsteth_forward",
        _patch_wave_section(_valid_reth_wsteth_forward(), {"parent_predicted_exact_hits": 3}),
    ),
    "wf_bool_blocks": (
        "reth_wsteth_forward",
        _patch_wave_section(_valid_reth_wsteth_forward(), {"blocks_verified": True}),
    ),
    "wf_float_extra": (
        "reth_wsteth_forward",
        _patch_wave_section(_valid_reth_wsteth_forward(), {"median_bps": 1.25}),
    ),
    "wf_nat_two_hop_threshold_true": (
        "reth_wsteth_forward",
        _patch_wave_section(
            _valid_reth_wsteth_forward(),
            {"natural_v4_swap_validation": {"counts_toward_two_hop_threshold": True}},
        ),
    ),
    "wf_nat_zero_paired_with_error": (
        "reth_wsteth_forward",
        _patch_wave_section(
            _valid_reth_wsteth_forward(),
            {
                "natural_v4_swap_validation": {
                    "timely_paired_buys": 0,
                    "by_pool": {},
                }
            },
        ),
    ),
    "wf_nat_paired_missing_error": (
        "reth_wsteth_forward",
        _patch_wave_section(
            _valid_reth_wsteth_forward(),
            {"natural_v4_swap_validation": {"median_leg2_error_bps": None}},
        ),
    ),
    "wf_nat_zero_denominator": (
        "reth_wsteth_forward",
        _patch_wave_section(
            _valid_reth_wsteth_forward(),
            {
                "natural_v4_swap_validation": {
                    "median_leg2_error_bps": {"numerator": "1", "denominator": "0"}
                }
            },
        ),
    ),
    "wf_nat_by_pool_sum_mismatch": (
        "reth_wsteth_forward",
        _patch_wave_section(
            _valid_reth_wsteth_forward(),
            {"natural_v4_swap_validation": {"total_natural_buys": 5}},
        ),
    ),
    # Route arbiter
    "ra_execution_eligible_true": (
        "reth_route_arbiter",
        _patch_wave_section(_valid_reth_route_arbiter(), {"execution_eligible": True}),
    ),
    "ra_promotion_evaluated_true": (
        "reth_route_arbiter",
        _patch_wave_section(_valid_reth_route_arbiter(), {"promotion_evaluated": True}),
    ),
    "ra_direct_gate_true": (
        "reth_route_arbiter",
        _patch_wave_section(_valid_reth_route_arbiter(), {"counts_toward_direct_5bps_gate": True}),
    ),
    "ra_bad_schema": (
        "reth_route_arbiter",
        _patch_wave_section(_valid_reth_route_arbiter(), {"schema": "oasis.arbiter.v99"}),
    ),
    "ra_overlap_exceeds_blocks": (
        "reth_route_arbiter",
        _patch_wave_section(_valid_reth_route_arbiter(), {"overlap_blocks_count": 181}),
    ),
    "ra_win_count_bool": (
        "reth_route_arbiter",
        _patch_wave_section(
            _valid_reth_route_arbiter(), {"route_win_counts": {"direct_single": True}}
        ),
    ),
    "ra_win_count_sum_disagrees": (
        "reth_route_arbiter",
        _patch_wave_section(
            _valid_reth_route_arbiter(), {"route_win_counts": {"direct_single": 53}}
        ),
    ),
    "ra_collisions_negative": (
        "reth_route_arbiter",
        _patch_wave_section(_valid_reth_route_arbiter(), {"self_bid_collisions_admitted": -1}),
    ),
    "ra_crossover_float": (
        "reth_route_arbiter",
        _patch_wave_section(
            _valid_reth_route_arbiter(),
            {"crossover_medians_gwei": {"direct_single__vs__wsteth_two_hop": 0.33}},
        ),
    ),
    "ra_crossover_negative_str": (
        "reth_route_arbiter",
        _patch_wave_section(
            _valid_reth_route_arbiter(),
            {"crossover_medians_gwei": {"direct_single__vs__wsteth_two_hop": "-0.33"}},
        ),
    ),
    "ra_available_false_with_list": (
        "reth_route_arbiter",
        {
            "available": False,
            "route_win_counts": [],
            "counts_toward_direct_5bps_gate": False,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
        },
    ),
}


@pytest.mark.parametrize("case", sorted(WAVE27_30_CORRUPT_CASES))
def test_wave27_30_corrupt_sections_fail_closed_across_all_radar_routes(
    tmp_path: Path,
    case: str,
) -> None:
    section_key, bad_section = WAVE27_30_CORRUPT_CASES[case]
    report = _v2_report()
    report[section_key] = bad_section
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


@pytest.mark.parametrize(
    "manifest_case",
    [
        "minipool_digest_mismatch",
        "wsteth_digest_mismatch",
        "arbiter_digest_mismatch",
        "minipool_manifest_without_section",
        "wsteth_manifest_without_section",
        "arbiter_manifest_without_section",
        "minipool_manifest_with_available_false",
        "minipool_manifest_bad_hex",
        "minipool_manifest_null",
        "direct_replay_digest_mismatch",
        "direct_replay_manifest_without_section",
    ],
)
def test_wave27_30_manifest_digest_inconsistencies_fail_closed_across_all_routes(
    tmp_path: Path,
    manifest_case: str,
) -> None:
    report = _v2_report()
    overrides: dict[str, Any] = {}
    wrong_sha = "f" * 64

    if manifest_case == "minipool_digest_mismatch":
        report["reth_minipool_oracle"] = _valid_reth_minipool_oracle()
        overrides["reth_minipool_oracle_sha256"] = wrong_sha
    elif manifest_case == "wsteth_digest_mismatch":
        report["reth_wsteth_forward"] = _valid_reth_wsteth_forward()
        overrides["reth_wsteth_forward_sha256"] = wrong_sha
    elif manifest_case == "arbiter_digest_mismatch":
        report["reth_route_arbiter"] = _valid_reth_route_arbiter()
        overrides["reth_route_arbiter_sha256"] = wrong_sha
    elif manifest_case == "minipool_manifest_without_section":
        overrides["reth_minipool_oracle_sha256"] = sha256_hex(b"orphan-mp")
    elif manifest_case == "wsteth_manifest_without_section":
        overrides["reth_wsteth_forward_sha256"] = sha256_hex(b"orphan-wf")
    elif manifest_case == "arbiter_manifest_without_section":
        overrides["reth_route_arbiter_sha256"] = sha256_hex(b"orphan-ra")
    elif manifest_case == "minipool_manifest_with_available_false":
        report["reth_minipool_oracle"] = {
            "available": False,
            "counts_toward_direct_5bps_gate": False,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
        }
        overrides["reth_minipool_oracle_sha256"] = sha256_hex(b"disabled-mp")
    elif manifest_case == "minipool_manifest_bad_hex":
        report["reth_minipool_oracle"] = _valid_reth_minipool_oracle()
        overrides["reth_minipool_oracle_sha256"] = "not-a-sha256"
    elif manifest_case == "minipool_manifest_null":
        report["reth_minipool_oracle"] = _valid_reth_minipool_oracle()
        overrides["reth_minipool_oracle_sha256"] = None
    elif manifest_case == "direct_replay_digest_mismatch":
        report["reth_burn_research"] = _valid_reth_burn_research()
        overrides["reth_direct_replay_sha256"] = wrong_sha
    elif manifest_case == "direct_replay_manifest_without_section":
        overrides["reth_direct_replay_sha256"] = sha256_hex(b"orphan-direct")

    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-manifest-{manifest_case}",
        report,
        manifest_overrides=overrides,
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _valid_opportunity_lifecycle(*, include_null_pool: bool = True) -> dict[str, Any]:
    pools: dict[str, dict[str, Any]] = {
        "0x" + "96" * 32: {
            "venue": "ekubo_eth_reth",
            "observations_count": 165,
            "scheduling_tier": "deep_combo",
            "price_change_rate_bps": 61,
            "liquidity_change_rate_bps": 61,
            "burn_competition_rate_bps": 181,
            "lag1_survival_net_rate_bps": 10_000,
            "lag5_survival_net_rate_bps": 10_000,
        },
        "0x" + "f2" * 32: {
            "venue": "wsteth_two_hop",
            "observations_count": 85,
            "scheduling_tier": "fast_only",
            "price_change_rate_bps": 5_500,
            "liquidity_change_rate_bps": 0,
            "burn_competition_rate_bps": 235,
            "lag1_survival_net_rate_bps": 4_200,
            "lag5_survival_net_rate_bps": 1_800,
        },
    }
    tier_counts = {
        "fast_only": 1,
        "bounded_combo": 0,
        "deep_combo": 1,
        "insufficient_evidence": 0,
    }
    if include_null_pool:
        pools["0x" + "5a" * 32] = {
            "venue": "univ4_eth_reth",
            "observations_count": 1,
            "scheduling_tier": "insufficient_evidence",
            "price_change_rate_bps": None,
            "liquidity_change_rate_bps": None,
            "burn_competition_rate_bps": 0,
            "lag1_survival_net_rate_bps": None,
            "lag5_survival_net_rate_bps": None,
        }
        tier_counts["insufficient_evidence"] = 1
    return {
        "available": True,
        "schema": "oasis.opportunity-lifecycle-report.v1",
        "report_sha256": sha256_hex(b"wave32-opportunity-lifecycle-report"),
        "model_sha256": sha256_hex(b"wave32-opportunity-lifecycle-model"),
        "merged_blocks_count": 205,
        "pool_count": len(pools),
        "tier_counts": tier_counts,
        "slow_to_fast_flips": 3,
        "pools_summary": pools,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _sample_opportunity_lifecycle_cli_artifact() -> dict[str, Any]:
    pool_deep = "0x" + "96" * 32
    observations: list[PoolBlockObservation] = [
        PoolBlockObservation(
            block_number=26_734_000 + offset,
            pool_id=pool_deep,
            venue="ekubo_eth_reth",
            route_family="direct_single",
            price_wad=1_130_000_000_000_000_000,
            liquidity=10_000_000_000_000_000_000,
            gross_spread_wei=500_000_000_000_000,
            net_before_bribe_wei=350_000_000_000_000,
            observed_at_ms=NOW_MS + offset * 12_000,
            burn_observed=(offset % 4 == 0),
        )
        for offset in range(12)
    ]
    pool_fast = "0x" + "f2" * 32
    observations.extend(
        PoolBlockObservation(
            block_number=26_734_000 + offset,
            pool_id=pool_fast,
            venue="wsteth_two_hop",
            route_family="wsteth_two_hop",
            price_wad=1_130_000_000_000_000_000 + offset * 4_000_000_000_000,
            liquidity=4_000_000_000_000_000_000,
            gross_spread_wei=300_000_000_000_000,
            net_before_bribe_wei=200_000_000_000_000 if offset % 2 == 0 else -5_000_000_000,
            observed_at_ms=NOW_MS + offset * 12_000,
            burn_observed=False,
        )
        for offset in range(12)
    )
    model = calibrate_pool_lifecycle(observations, lags=(1, 2, 3, 5), min_samples=5)
    return {
        "schema": "oasis.opportunity-lifecycle-report.v1",
        "chain_id": 1,
        "requests_used": 0,
        "merged_blocks_count": 12,
        "lifecycle_model": model.to_dict(),
        "fast_vs_slow_ev_comparison": {
            "comparison_available": True,
            "blocks_evaluated": 12,
            "slow_to_fast_flips": 2,
        },
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def test_wave32_all_six_artifacts_cli_to_api_e2e(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert len(CONSOLE_VIEWS) == 56

    dash_body, direct_body, split_body = _sample_reth_artifacts()
    mp_body, wf_body, ra_body = _sample_wave27_30_cli_artifacts()
    lc_body = _sample_opportunity_lifecycle_cli_artifact()

    dash_path = tmp_path / "campaign_dashboard.json"
    direct_path = tmp_path / "direct_replay.json"
    split_path = tmp_path / "split_backtest.json"
    mp_path = tmp_path / "minipool_oracle.json"
    wf_path = tmp_path / "wsteth_forward.json"
    ra_path = tmp_path / "route_arbiter.json"
    lc_path = tmp_path / "opportunity_lifecycle.json"

    dash_path.write_bytes(_seal_artifact(dash_body, hash_key="dashboard_sha256"))
    direct_path.write_bytes(_seal_artifact(direct_body, hash_key="report_sha256"))
    split_path.write_bytes(_seal_artifact(split_body, hash_key="report_sha256"))
    mp_path.write_bytes(_seal_artifact(mp_body, hash_key="report_sha256"))
    wf_path.write_bytes(_seal_artifact(wf_body, hash_key="report_sha256"))
    ra_path.write_bytes(_seal_artifact(ra_body, hash_key="report_sha256"))
    lc_path.write_bytes(_seal_artifact(lc_body, hash_key="report_sha256"))

    expected_lc_sha = sha256_hex(canonical_json(lc_body))
    expected_model_sha = lc_body["lifecycle_model"]["model_sha256"]

    monkeypatch.setattr(
        radar_cli,
        "_run_rust_and_executor_engine",
        lambda **_kw: {"cycles_evaluated": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_evm_sync_and_liquidation_engine",
        lambda **_kw: {"sync_events_applied": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_cross_venue_and_aleph_engine",
        lambda **_kw: {
            "aleph_shm_v12": {"file_sha256": sha256_hex(b"stub-shm")},
            "execution_eligible": False,
        },
    )

    out_dir = tmp_path / "radar-wave32-all6"
    code = radar_cli.main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            str(NOW_MS),
            "--reth-dashboard-json",
            str(dash_path),
            "--reth-direct-replay-json",
            str(direct_path),
            "--reth-split-backtest-json",
            str(split_path),
            "--reth-minipool-oracle-json",
            str(mp_path),
            "--reth-wsteth-forward-json",
            str(wf_path),
            "--reth-route-arbiter-json",
            str(ra_path),
            "--opportunity-lifecycle-json",
            str(lc_path),
        ]
    )
    assert code == 0

    manifest = json.loads((out_dir / "evidence_manifest.json").read_text(encoding="utf-8"))
    assert manifest["opportunity_lifecycle_sha256"] == expected_lc_sha
    assert manifest["reth_route_arbiter_sha256"] == sha256_hex(canonical_json(ra_body))
    assert manifest["reth_wsteth_forward_sha256"] == sha256_hex(canonical_json(wf_body))
    assert manifest["reth_minipool_oracle_sha256"] == sha256_hex(canonical_json(mp_body))

    with _radar_client(tmp_path, out_dir) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200
        summary = client.get("/api/v1/radar/summary").json()
        engines_body = client.get("/api/v1/radar/engines").json()
        reth_resp = client.get("/api/v1/radar/reth-burn")
        reth_body = reth_resp.json()

        assert summary["engine_count"] == 12
        assert {
            "reth_burn_research",
            "reth_minipool_oracle",
            "reth_wsteth_forward",
            "reth_route_arbiter",
            "opportunity_lifecycle",
        } <= set(summary["engine_names"])
        assert reth_body["available"] is True

        for container in (summary, engines_body["engines"], reth_body):
            ol = container["opportunity_lifecycle"]
            assert ol["available"] is True
            assert ol["schema"] == "oasis.opportunity-lifecycle-report.v1"
            assert ol["report_sha256"] == expected_lc_sha
            assert ol["model_sha256"] == expected_model_sha
            assert ol["merged_blocks_count"] == 12
            assert ol["pool_count"] == 2
            assert ol["tier_counts"] == {
                "fast_only": 1,
                "bounded_combo": 0,
                "deep_combo": 1,
                "insufficient_evidence": 0,
            }
            assert ol["slow_to_fast_flips"] == 2
            assert ol["pools_summary"]["0x" + "96" * 32]["venue"] == "ekubo_eth_reth"
            assert ol["pools_summary"]["0x" + "96" * 32]["lag1_survival_net_rate_bps"] == 10_000
            assert ol["pools_summary"]["0x" + "96" * 32]["lag5_survival_net_rate_bps"] == 10_000
            assert ol["counts_toward_direct_5bps_gate"] is False
            assert ol["execution_eligible"] is False
            assert ol["release_permitted"] is False
            assert ol["promotion_evaluated"] is False

        single = client.get("/api/v1/radar/engines", params={"name": "opportunity_lifecycle"})
        assert single.status_code == 200
        assert single.json()["engines"]["opportunity_lifecycle"] == summary["opportunity_lifecycle"]

        etag = reth_resp.headers["etag"]
        assert (
            client.get("/api/v1/radar/reth-burn", headers={"If-None-Match": etag}).status_code
            == 304
        )


def test_opportunity_lifecycle_omission_and_disabled_skeleton(tmp_path: Path) -> None:
    legacy_dir, _ = _write_radar_bundle(tmp_path / "radar-no-lc", _v2_report())
    with _radar_client(tmp_path, legacy_dir) as client:
        assert "opportunity_lifecycle" not in client.get("/api/v1/radar/summary").json()
        assert "opportunity_lifecycle" not in client.get("/api/v1/radar/engines").json()["engines"]
        assert "opportunity_lifecycle" not in client.get("/api/v1/radar/reth-burn").json()

    disabled = _v2_report()
    disabled["opportunity_lifecycle"] = {
        "available": False,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    disabled_dir, _ = _write_radar_bundle(tmp_path / "radar-lc-disabled", disabled)
    with _radar_client(tmp_path, disabled_dir) as client:
        ol = client.get("/api/v1/radar/reth-burn").json()["opportunity_lifecycle"]
        assert ol["available"] is False
        assert ol["report_sha256"] is None
        assert ol["model_sha256"] is None
        assert ol["tier_counts"] == {}
        assert ol["pools_summary"] == {}


OPPORTUNITY_LIFECYCLE_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "execution_eligible_true": _patch_wave_section(
        _valid_opportunity_lifecycle(), {"execution_eligible": True}
    ),
    "release_permitted_true": _patch_wave_section(
        _valid_opportunity_lifecycle(), {"release_permitted": True}
    ),
    "promotion_evaluated_true": _patch_wave_section(
        _valid_opportunity_lifecycle(), {"promotion_evaluated": True}
    ),
    "direct_gate_true": _patch_wave_section(
        _valid_opportunity_lifecycle(), {"counts_toward_direct_5bps_gate": True}
    ),
    "missing_direct_gate": {
        k: v
        for k, v in _valid_opportunity_lifecycle().items()
        if k != "counts_toward_direct_5bps_gate"
    },
    "requests_used_nonzero": _patch_wave_section(
        _valid_opportunity_lifecycle(), {"requests_used": 1}
    ),
    "bad_schema": _patch_wave_section(
        _valid_opportunity_lifecycle(), {"schema": "oasis.lifecycle.v99"}
    ),
    "bad_report_sha256": _patch_wave_section(
        _valid_opportunity_lifecycle(), {"report_sha256": "ABCD" * 16}
    ),
    "bad_model_sha256": _patch_wave_section(
        _valid_opportunity_lifecycle(), {"model_sha256": "not-a-sha"}
    ),
    "bool_merged_blocks": _patch_wave_section(
        _valid_opportunity_lifecycle(), {"merged_blocks_count": True}
    ),
    "float_merged_blocks": _patch_wave_section(
        _valid_opportunity_lifecycle(), {"merged_blocks_count": 205.0}
    ),
    "nested_float": _patch_wave_section(_valid_opportunity_lifecycle(), {"extra": {"decay": 0.25}}),
    "slow_to_fast_flips_exceeds_blocks": _patch_wave_section(
        _valid_opportunity_lifecycle(), {"slow_to_fast_flips": 206}
    ),
    "tier_counts_missing_key": {
        **_valid_opportunity_lifecycle(),
        "tier_counts": {"fast_only": 1, "deep_combo": 1, "insufficient_evidence": 1},
    },
    "tier_counts_extra_key": _patch_wave_section(
        _valid_opportunity_lifecycle(),
        {"tier_counts": {"unexpected": 0}},
    ),
    "tier_counts_sum_mismatch": _patch_wave_section(
        _valid_opportunity_lifecycle(),
        {"tier_counts": {"deep_combo": 2}},
    ),
    "tier_counts_pools_mismatch": _patch_wave_section(
        _valid_opportunity_lifecycle(),
        {"tier_counts": {"fast_only": 2, "deep_combo": 0}},
    ),
    "pool_count_mismatch": _patch_wave_section(_valid_opportunity_lifecycle(), {"pool_count": 2}),
    "pool_zero_obs": _patch_wave_section(
        _valid_opportunity_lifecycle(),
        {"pools_summary": {"0x" + "96" * 32: {"observations_count": 0}}},
    ),
    "pool_obs_exceeds_blocks": _patch_wave_section(
        _valid_opportunity_lifecycle(),
        {"pools_summary": {"0x" + "96" * 32: {"observations_count": 206}}},
    ),
    "pool_bad_tier": _patch_wave_section(
        _valid_opportunity_lifecycle(),
        {"pools_summary": {"0x" + "96" * 32: {"scheduling_tier": "turbo_combo"}}},
    ),
    "pool_bps_over_10000": _patch_wave_section(
        _valid_opportunity_lifecycle(),
        {"pools_summary": {"0x" + "96" * 32: {"lag1_survival_net_rate_bps": 10_001}}},
    ),
    "pool_bps_bool": _patch_wave_section(
        _valid_opportunity_lifecycle(),
        {"pools_summary": {"0x" + "96" * 32: {"burn_competition_rate_bps": False}}},
    ),
    "pool_bps_float": _patch_wave_section(
        _valid_opportunity_lifecycle(),
        {"pools_summary": {"0x" + "96" * 32: {"price_change_rate_bps": 61.5}}},
    ),
    "pool_bad_venue": _patch_wave_section(
        _valid_opportunity_lifecycle(),
        {"pools_summary": {"0x" + "96" * 32: {"venue": "   "}}},
    ),
    "available_false_with_sha": {
        "available": False,
        "report_sha256": sha256_hex(b"conflict"),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    },
    "available_false_with_pools": {
        "available": False,
        "pools_summary": {"0x1": {}},
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    },
}


@pytest.mark.parametrize("case", sorted(OPPORTUNITY_LIFECYCLE_CORRUPT_CASES))
def test_opportunity_lifecycle_corrupt_sections_fail_closed_across_all_radar_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["opportunity_lifecycle"] = OPPORTUNITY_LIFECYCLE_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-lc-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


@pytest.mark.parametrize(
    "manifest_case",
    [
        "lifecycle_digest_mismatch",
        "lifecycle_manifest_without_section",
        "lifecycle_manifest_with_available_false",
        "lifecycle_manifest_bad_hex",
        "lifecycle_manifest_null",
    ],
)
def test_opportunity_lifecycle_manifest_digest_inconsistencies_fail_closed_across_all_routes(
    tmp_path: Path,
    manifest_case: str,
) -> None:
    report = _v2_report()
    overrides: dict[str, Any] = {}
    if manifest_case == "lifecycle_digest_mismatch":
        report["opportunity_lifecycle"] = _valid_opportunity_lifecycle()
        overrides["opportunity_lifecycle_sha256"] = "e" * 64
    elif manifest_case == "lifecycle_manifest_without_section":
        overrides["opportunity_lifecycle_sha256"] = sha256_hex(b"orphan-lc")
    elif manifest_case == "lifecycle_manifest_with_available_false":
        report["opportunity_lifecycle"] = {
            "available": False,
            "counts_toward_direct_5bps_gate": False,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
        }
        overrides["opportunity_lifecycle_sha256"] = sha256_hex(b"disabled-lc")
    elif manifest_case == "lifecycle_manifest_bad_hex":
        report["opportunity_lifecycle"] = _valid_opportunity_lifecycle()
        overrides["opportunity_lifecycle_sha256"] = "not-a-sha256"
    elif manifest_case == "lifecycle_manifest_null":
        report["opportunity_lifecycle"] = _valid_opportunity_lifecycle()
        overrides["opportunity_lifecycle_sha256"] = None

    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-lc-manifest-{manifest_case}",
        report,
        manifest_overrides=overrides,
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _mk_api_attr_bucket(counts: dict[str, int], burned_wei: int) -> dict[str, Any]:
    total = sum(counts.values())
    return {
        "total_receipts": total,
        "route_class_counts": dict(counts),
        "route_class_share_bps": {
            rc: ((c * 10_000) // total if total > 0 else 0) for rc, c in counts.items()
        },
        "total_reth_burned_wei": str(burned_wei),
    }


def _valid_reth_campaign_attribution() -> dict[str, Any]:
    zero_rc = {
        "inventory_only": 0,
        "direct_eth_reth": 0,
        "wsteth_two_hop": 0,
        "other_multi_venue": 0,
        "unverified_conservation": 0,
    }
    rc_counts = {
        "inventory_only": 3,
        "direct_eth_reth": 3,
        "wsteth_two_hop": 2,
        "other_multi_venue": 1,
        "unverified_conservation": 1,
    }
    return {
        "available": True,
        "schema": "oasis.reth-campaign-attribution.v1",
        "report_sha256": sha256_hex(b"wave34-campaign-attribution-report"),
        "chain_id": 1,
        "requests_used": 0,
        "runs_scanned": 74,
        "raw_logs_verified_runs": 72,
        "from_block": 26_700_000,
        "to_block": 26_735_500,
        "unique_receipts": 10,
        "conservation_verified_count": 9,
        "route_class_counts": rc_counts,
        "route_class_share_bps": {rc: (c * 10_000) // 10 for rc, c in rc_counts.items()},
        "route_class_reth_burned_wei": {
            "inventory_only": "1500000000000000000",
            "direct_eth_reth": "400000000000000000",
            "wsteth_two_hop": "800000000000000000",
            "other_multi_venue": "100000000000000000",
            "unverified_conservation": "0",
        },
        "total_reth_burned_wei": "2800000000000000000",
        "total_eth_redeemed_wei": "3164000000000000000",
        "direct_pool_counts": {"ekubo_eth_reth": 2, "univ4_eth_reth": 1},
        "wsteth_pool_pair_counts": {"0xb89fdd4f->0xf24af07c": 2},
        "base_fee_regime_matrix": {
            "lt_0_1_gwei": _mk_api_attr_bucket(
                {**zero_rc, "inventory_only": 1, "direct_eth_reth": 2}, 450_000_000_000_000_000
            ),
            "0_1_to_0_3_gwei": _mk_api_attr_bucket(
                {**zero_rc, "inventory_only": 1, "direct_eth_reth": 1, "wsteth_two_hop": 1},
                750_000_000_000_000_000,
            ),
            "0_3_to_0_6_gwei": _mk_api_attr_bucket(
                {**zero_rc, "wsteth_two_hop": 1, "other_multi_venue": 1}, 500_000_000_000_000_000
            ),
            "0_6_to_1_5_gwei": _mk_api_attr_bucket(
                {**zero_rc, "inventory_only": 1, "unverified_conservation": 1},
                1_100_000_000_000_000_000,
            ),
            "gte_1_5_gwei": _mk_api_attr_bucket(zero_rc, 0),
        },
        "burn_size_matrix": {
            "lt_0_05_reth": _mk_api_attr_bucket(
                {**zero_rc, "direct_eth_reth": 1}, 40_000_000_000_000_000
            ),
            "0_05_to_0_2_reth": _mk_api_attr_bucket(
                {**zero_rc, "inventory_only": 1, "direct_eth_reth": 2, "other_multi_venue": 1},
                560_000_000_000_000_000,
            ),
            "0_2_to_1_0_reth": _mk_api_attr_bucket(
                {**zero_rc, "inventory_only": 1, "wsteth_two_hop": 2}, 1_100_000_000_000_000_000
            ),
            "gte_1_0_reth": _mk_api_attr_bucket(
                {**zero_rc, "inventory_only": 1}, 1_100_000_000_000_000_000
            ),
        },
        "unknown_burn_size_count": 1,
        "top_burners": [
            {
                "address": "0x1111111111111111111111111111111111111111",
                "receipt_count": 5,
                "share_bps": 5_000,
                "total_reth_burned_wei": "1800000000000000000",
                "route_class_counts": {
                    **zero_rc,
                    "inventory_only": 2,
                    "direct_eth_reth": 2,
                    "wsteth_two_hop": 1,
                },
            },
            {
                "address": "0x2222222222222222222222222222222222222222",
                "receipt_count": 3,
                "share_bps": 3_000,
                "total_reth_burned_wei": "900000000000000000",
                "route_class_counts": {
                    **zero_rc,
                    "inventory_only": 1,
                    "direct_eth_reth": 1,
                    "wsteth_two_hop": 1,
                },
            },
        ],
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _sample_campaign_attribution_cli_artifact() -> dict[str, Any]:
    sec = _valid_reth_campaign_attribution()
    return {
        "schema": sec["schema"],
        "chain_id": sec["chain_id"],
        "requests_used": sec["requests_used"],
        "runs_scanned": sec["runs_scanned"],
        "raw_logs_verified_runs": sec["raw_logs_verified_runs"],
        "from_block": sec["from_block"],
        "to_block": sec["to_block"],
        "summary": {
            "unique_receipts": sec["unique_receipts"],
            "conservation_verified_count": sec["conservation_verified_count"],
            "route_class_counts": sec["route_class_counts"],
            "route_class_share_bps": sec["route_class_share_bps"],
            "route_class_reth_burned_wei": sec["route_class_reth_burned_wei"],
            "total_reth_burned_wei": sec["total_reth_burned_wei"],
            "total_eth_redeemed_wei": sec["total_eth_redeemed_wei"],
            "direct_pool_counts": sec["direct_pool_counts"],
            "wsteth_pool_pair_counts": sec["wsteth_pool_pair_counts"],
            "base_fee_regime_matrix": sec["base_fee_regime_matrix"],
            "burn_size_matrix": sec["burn_size_matrix"],
            "unknown_burn_size_count": sec["unknown_burn_size_count"],
            "top_burners": sec["top_burners"],
        },
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _valid_route_arbiter_rust_parity(
    *,
    blocks: int = 45,
    divergent: bool = False,
) -> dict[str, Any]:
    mismatched = 1 if divergent else 0
    total_mm = 2 if divergent else 0
    two_hop = {
        "mode": "shadow",
        "blocks_compared": blocks,
        "blocks_exact_zero_wei": blocks - mismatched,
        "blocks_mismatched": mismatched,
        "total_rungs_compared": blocks * 12,
        "total_mismatches": total_mm,
        "max_abs_diff_wei": "250" if divergent else "0",
        "all_zero_wei_matched": not divergent,
        "median_python_us": 620,
        "median_rust_us": 44,
        "speedup_ratio": {"numerator": 155, "denominator": 11},
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    arbiter = {
        "mode": "shadow",
        "blocks_compared": blocks,
        "blocks_exact_sha256_matched": blocks,
        "blocks_mismatched": 0,
        "total_stress_regimes_compared": blocks * 7,
        "total_crossovers_compared": blocks * 3,
        "total_mismatches": 0,
        "all_exact_sha256_matched": True,
        "median_python_us": 1_820,
        "median_rust_us": 156,
        "speedup_ratio": {"numerator": 35, "denominator": 3},
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    return {
        "mode": "shadow",
        "two_hop": two_hop,
        "arbiter": arbiter,
        "all_matched": not divergent,
        "total_mismatches": total_mm,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _valid_lifecycle_rust_parity(
    *,
    model_sha256: str,
    pool_count: int = 3,
    observations_count: int = 251,
    divergent: bool = False,
) -> dict[str, Any]:
    return {
        "mode": "shadow",
        "exact_model_sha256_matched": not divergent,
        "exact_dict_matched": not divergent,
        "python_model_sha256": model_sha256,
        "rust_model_sha256": sha256_hex(b"divergent-rust") if divergent else model_sha256,
        "observations_count": observations_count,
        "pool_count": pool_count,
        "python_lifecycle_us": 5_600,
        "rust_lifecycle_us": 360,
        "speedup_ratio": {"numerator": 140, "denominator": 9},
        "mismatches_count": 1 if divergent else 0,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _sample_wave34_dual_rust_cli_artifacts() -> tuple[dict[str, Any], dict[str, Any]]:
    rp = _valid_route_arbiter_rust_parity(blocks=25, divergent=False)
    ra_joint = {
        "schema": "oasis.reth-joint-arbiter-replay.v1",
        "blocks_verified": 25,
        "overlap_blocks_count": 25,
        "route_win_counts": {
            "direct_single": 8,
            "direct_split": 0,
            "light_inventory": 5,
            "none": 1,
            "wsteth_two_hop": 11,
        },
        "anti_self_bid_ledger": {
            "self_bid_collisions_admitted": 0,
            "self_bid_collisions_prevented": 25,
        },
        "family_crossovers": {
            "direct_single__vs__wsteth_two_hop": {
                "crossover_blocks": 19,
                "median_crossover_gwei_decimal": "0.334616025",
            }
        },
        "rust_two_hop_shadow": rp["two_hop"],
        "rust_arbiter_shadow": rp["arbiter"],
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    lc_body = _sample_opportunity_lifecycle_cli_artifact()
    lc_body["rust_lifecycle_shadow"] = _valid_lifecycle_rust_parity(
        model_sha256=lc_body["lifecycle_model"]["model_sha256"],
        pool_count=2,
        observations_count=24,
        divergent=False,
    )
    return ra_joint, lc_body


def test_wave34_all_seven_artifacts_and_dual_rust_parity_cli_to_api_e2e(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert len(CONSOLE_VIEWS) == 56

    dash_body, direct_body, split_body = _sample_reth_artifacts()
    mp_body, wf_body, _ = _sample_wave27_30_cli_artifacts()
    ra_body, lc_body = _sample_wave34_dual_rust_cli_artifacts()
    ca_body = _sample_campaign_attribution_cli_artifact()

    paths = {
        "dash": tmp_path / "w34_dash.json",
        "direct": tmp_path / "w34_direct.json",
        "split": tmp_path / "w34_split.json",
        "mp": tmp_path / "w34_mp.json",
        "wf": tmp_path / "w34_wf.json",
        "ra": tmp_path / "w34_ra.json",
        "lc": tmp_path / "w34_lc.json",
        "ca": tmp_path / "w34_ca.json",
    }
    paths["dash"].write_bytes(_seal_artifact(dash_body, hash_key="dashboard_sha256"))
    paths["direct"].write_bytes(_seal_artifact(direct_body, hash_key="report_sha256"))
    paths["split"].write_bytes(_seal_artifact(split_body, hash_key="report_sha256"))
    paths["mp"].write_bytes(_seal_artifact(mp_body, hash_key="report_sha256"))
    paths["wf"].write_bytes(_seal_artifact(wf_body, hash_key="report_sha256"))
    paths["ra"].write_bytes(_seal_artifact(ra_body, hash_key="report_sha256"))
    paths["lc"].write_bytes(_seal_artifact(lc_body, hash_key="report_sha256"))
    paths["ca"].write_bytes(_seal_artifact(ca_body, hash_key="report_sha256"))

    expected_ca_sha = sha256_hex(canonical_json(ca_body))
    expected_lc_model_sha = lc_body["lifecycle_model"]["model_sha256"]

    monkeypatch.setattr(
        radar_cli,
        "_run_rust_and_executor_engine",
        lambda **_kw: {"cycles_evaluated": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_evm_sync_and_liquidation_engine",
        lambda **_kw: {"sync_events_applied": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_cross_venue_and_aleph_engine",
        lambda **_kw: {
            "aleph_shm_v12": {"file_sha256": sha256_hex(b"stub-shm")},
            "execution_eligible": False,
        },
    )

    out_dir = tmp_path / "radar-wave34-all7"
    code = radar_cli.main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            str(NOW_MS),
            "--reth-dashboard-json",
            str(paths["dash"]),
            "--reth-direct-replay-json",
            str(paths["direct"]),
            "--reth-split-backtest-json",
            str(paths["split"]),
            "--reth-minipool-oracle-json",
            str(paths["mp"]),
            "--reth-wsteth-forward-json",
            str(paths["wf"]),
            "--reth-route-arbiter-json",
            str(paths["ra"]),
            "--opportunity-lifecycle-json",
            str(paths["lc"]),
            "--reth-campaign-attribution-json",
            str(paths["ca"]),
        ]
    )
    assert code == 0

    manifest = json.loads((out_dir / "evidence_manifest.json").read_text(encoding="utf-8"))
    assert manifest["reth_campaign_attribution_sha256"] == expected_ca_sha
    assert manifest["opportunity_lifecycle_sha256"] == sha256_hex(canonical_json(lc_body))
    assert manifest["reth_route_arbiter_sha256"] == sha256_hex(canonical_json(ra_body))

    with _radar_client(tmp_path, out_dir) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200
        summary = client.get("/api/v1/radar/summary").json()
        engines_body = client.get("/api/v1/radar/engines").json()
        reth_resp = client.get("/api/v1/radar/reth-burn")
        reth_body = reth_resp.json()

        assert summary["engine_count"] == 13
        assert {
            "reth_burn_research",
            "reth_minipool_oracle",
            "reth_wsteth_forward",
            "reth_route_arbiter",
            "opportunity_lifecycle",
            "reth_campaign_attribution",
        } <= set(summary["engine_names"])

        for container in (summary, engines_body["engines"], reth_body):
            ca = container["reth_campaign_attribution"]
            assert ca["available"] is True
            assert ca["schema"] == "oasis.reth-campaign-attribution.v1"
            assert ca["report_sha256"] == expected_ca_sha
            assert ca["runs_scanned"] == 74
            assert ca["unique_receipts"] == 10
            assert ca["counts_toward_direct_5bps_gate"] is False
            assert ca["execution_eligible"] is False

            ra_rp = container["reth_route_arbiter"]["rust_parity"]
            assert ra_rp["mode"] == "shadow"
            assert ra_rp["all_matched"] is True
            assert ra_rp["total_mismatches"] == 0
            assert ra_rp["two_hop"]["median_rust_us"] == 44
            assert ra_rp["arbiter"]["median_rust_us"] == 156

            lc_rp = container["opportunity_lifecycle"]["rust_parity"]
            assert lc_rp["mode"] == "shadow"
            assert lc_rp["exact_model_sha256_matched"] is True
            assert lc_rp["exact_dict_matched"] is True
            assert lc_rp["python_model_sha256"] == expected_lc_model_sha
            assert lc_rp["rust_lifecycle_us"] == 360

        single = client.get("/api/v1/radar/engines", params={"name": "reth_campaign_attribution"})
        assert single.status_code == 200
        assert (
            single.json()["engines"]["reth_campaign_attribution"]
            == summary["reth_campaign_attribution"]
        )

        etag = reth_resp.headers["etag"]
        assert (
            client.get("/api/v1/radar/reth-burn", headers={"If-None-Match": etag}).status_code
            == 304
        )


def test_wave34_omission_and_disabled_skeleton_backward_compat(tmp_path: Path) -> None:
    legacy_dir, _ = _write_radar_bundle(tmp_path / "radar-no-ca", _v2_report())
    with _radar_client(tmp_path, legacy_dir) as client:
        assert "reth_campaign_attribution" not in client.get("/api/v1/radar/summary").json()
        assert (
            "reth_campaign_attribution" not in client.get("/api/v1/radar/engines").json()["engines"]
        )
        assert "reth_campaign_attribution" not in client.get("/api/v1/radar/reth-burn").json()

    disabled = _v2_report()
    disabled["reth_campaign_attribution"] = {
        "available": False,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    disabled_dir, _ = _write_radar_bundle(tmp_path / "radar-ca-disabled", disabled)
    with _radar_client(tmp_path, disabled_dir) as client:
        ca = client.get("/api/v1/radar/reth-burn").json()["reth_campaign_attribution"]
        assert ca["available"] is False
        assert ca["report_sha256"] is None
        assert ca["unique_receipts"] is None
        assert ca["top_burners"] == []


CAMPAIGN_ATTRIBUTION_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "execution_eligible_true": _patch_wave_section(
        _valid_reth_campaign_attribution(), {"execution_eligible": True}
    ),
    "release_permitted_true": _patch_wave_section(
        _valid_reth_campaign_attribution(), {"release_permitted": True}
    ),
    "promotion_evaluated_true": _patch_wave_section(
        _valid_reth_campaign_attribution(), {"promotion_evaluated": True}
    ),
    "direct_gate_true": _patch_wave_section(
        _valid_reth_campaign_attribution(), {"counts_toward_direct_5bps_gate": True}
    ),
    "missing_direct_gate": {
        k: v
        for k, v in _valid_reth_campaign_attribution().items()
        if k != "counts_toward_direct_5bps_gate"
    },
    "bad_schema": _patch_wave_section(
        _valid_reth_campaign_attribution(), {"schema": "oasis.attr.v99"}
    ),
    "bad_chain_id": _patch_wave_section(_valid_reth_campaign_attribution(), {"chain_id": 8453}),
    "requests_used_nonzero": _patch_wave_section(
        _valid_reth_campaign_attribution(), {"requests_used": 1}
    ),
    "runs_scanned_zero": _patch_wave_section(
        _valid_reth_campaign_attribution(), {"runs_scanned": 0, "raw_logs_verified_runs": 0}
    ),
    "raw_logs_exceeds_runs": _patch_wave_section(
        _valid_reth_campaign_attribution(), {"raw_logs_verified_runs": 75}
    ),
    "to_block_precedes_from_block": _patch_wave_section(
        _valid_reth_campaign_attribution(), {"to_block": 26_699_999}
    ),
    "float_field": _patch_wave_section(
        _valid_reth_campaign_attribution(), {"extra": {"ratio": 0.25}}
    ),
    "bool_unique_receipts": _patch_wave_section(
        _valid_reth_campaign_attribution(), {"unique_receipts": True}
    ),
    "conservation_exceeds_receipts": _patch_wave_section(
        _valid_reth_campaign_attribution(), {"conservation_verified_count": 11}
    ),
    "route_class_sum_mismatch": _patch_wave_section(
        _valid_reth_campaign_attribution(), {"route_class_counts": {"direct_eth_reth": 4}}
    ),
    "route_class_share_bps_mismatch": _patch_wave_section(
        _valid_reth_campaign_attribution(), {"route_class_share_bps": {"direct_eth_reth": 4_000}}
    ),
    "route_class_wei_sum_mismatch": _patch_wave_section(
        _valid_reth_campaign_attribution(), {"total_reth_burned_wei": "2800000000000000001"}
    ),
    "base_fee_missing_bucket": {
        **_valid_reth_campaign_attribution(),
        "base_fee_regime_matrix": {
            k: v
            for k, v in _valid_reth_campaign_attribution()["base_fee_regime_matrix"].items()
            if k != "gte_1_5_gwei"
        },
    },
    "burn_size_unknown_mismatch": _patch_wave_section(
        _valid_reth_campaign_attribution(), {"unknown_burn_size_count": 2}
    ),
    "top_burners_bad_type": _patch_wave_section(
        _valid_reth_campaign_attribution(), {"top_burners": "not-a-list"}
    ),
    "available_false_with_sha": {
        "available": False,
        "report_sha256": sha256_hex(b"conflict"),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    },
    "available_false_with_burners": {
        "available": False,
        "top_burners": [{"address": "0x1"}],
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    },
}


@pytest.mark.parametrize("case", sorted(CAMPAIGN_ATTRIBUTION_CORRUPT_CASES))
def test_reth_campaign_attribution_corrupt_sections_fail_closed_across_all_radar_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_campaign_attribution"] = CAMPAIGN_ATTRIBUTION_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-ca-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


@pytest.mark.parametrize(
    "manifest_case",
    [
        "ca_digest_mismatch",
        "ca_manifest_without_section",
        "ca_manifest_with_available_false",
        "ca_manifest_bad_hex",
        "ca_manifest_null",
    ],
)
def test_reth_campaign_attribution_manifest_inconsistencies_fail_closed_across_all_routes(
    tmp_path: Path,
    manifest_case: str,
) -> None:
    report = _v2_report()
    overrides: dict[str, Any] = {}
    if manifest_case == "ca_digest_mismatch":
        report["reth_campaign_attribution"] = _valid_reth_campaign_attribution()
        overrides["reth_campaign_attribution_sha256"] = "d" * 64
    elif manifest_case == "ca_manifest_without_section":
        overrides["reth_campaign_attribution_sha256"] = sha256_hex(b"orphan-ca")
    elif manifest_case == "ca_manifest_with_available_false":
        report["reth_campaign_attribution"] = {
            "available": False,
            "counts_toward_direct_5bps_gate": False,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
        }
        overrides["reth_campaign_attribution_sha256"] = sha256_hex(b"disabled-ca")
    elif manifest_case == "ca_manifest_bad_hex":
        report["reth_campaign_attribution"] = _valid_reth_campaign_attribution()
        overrides["reth_campaign_attribution_sha256"] = "not-a-sha256"
    elif manifest_case == "ca_manifest_null":
        report["reth_campaign_attribution"] = _valid_reth_campaign_attribution()
        overrides["reth_campaign_attribution_sha256"] = None

    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-ca-manifest-{manifest_case}",
        report,
        manifest_overrides=overrides,
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _corrupt_rust_parity_cases() -> dict[str, tuple[str, dict[str, Any]]]:
    ra_base = {
        **_valid_reth_route_arbiter(joint=True),
        "rust_parity": _valid_route_arbiter_rust_parity(blocks=45, divergent=False),
    }
    lc_orig = _valid_opportunity_lifecycle()
    lc_base = {
        **lc_orig,
        "rust_parity": _valid_lifecycle_rust_parity(
            model_sha256=lc_orig["model_sha256"],
            pool_count=lc_orig["pool_count"],
            observations_count=251,
            divergent=False,
        ),
    }
    return {
        "ra_rp_bad_mode": (
            "reth_route_arbiter",
            _patch_wave_section(ra_base, {"rust_parity": {"mode": "live"}}),
        ),
        "ra_rp_both_engines_null": (
            "reth_route_arbiter",
            _patch_wave_section(ra_base, {"rust_parity": {"two_hop": None, "arbiter": None}}),
        ),
        "ra_rp_execution_eligible_true": (
            "reth_route_arbiter",
            _patch_wave_section(ra_base, {"rust_parity": {"execution_eligible": True}}),
        ),
        "ra_rp_direct_gate_true": (
            "reth_route_arbiter",
            _patch_wave_section(
                ra_base, {"rust_parity": {"two_hop": {"counts_toward_direct_5bps_gate": True}}}
            ),
        ),
        "ra_rp_float_latency": (
            "reth_route_arbiter",
            _patch_wave_section(ra_base, {"rust_parity": {"two_hop": {"median_rust_us": 44.5}}}),
        ),
        "ra_rp_bool_mismatches": (
            "reth_route_arbiter",
            _patch_wave_section(ra_base, {"rust_parity": {"total_mismatches": False}}),
        ),
        "ra_rp_aggregate_mismatch_lies": (
            "reth_route_arbiter",
            _patch_wave_section(ra_base, {"rust_parity": {"total_mismatches": 1}}),
        ),
        "ra_rp_all_matched_lies": (
            "reth_route_arbiter",
            _patch_wave_section(ra_base, {"rust_parity": {"all_matched": False}}),
        ),
        "ra_rp_blocks_exceed_evaluated": (
            "reth_route_arbiter",
            _patch_wave_section(
                ra_base,
                {
                    "rust_parity": {
                        "arbiter": {"blocks_compared": 46, "blocks_exact_sha256_matched": 46}
                    }
                },
            ),
        ),
        "ra_available_false_with_rp": (
            "reth_route_arbiter",
            {
                "available": False,
                "rust_parity": _valid_route_arbiter_rust_parity(blocks=1),
                "counts_toward_direct_5bps_gate": False,
                "execution_eligible": False,
                "release_permitted": False,
                "promotion_evaluated": False,
            },
        ),
        "lc_rp_bad_mode": (
            "opportunity_lifecycle",
            _patch_wave_section(lc_base, {"rust_parity": {"mode": "live"}}),
        ),
        "lc_rp_python_sha_mismatch": (
            "opportunity_lifecycle",
            _patch_wave_section(
                lc_base,
                {"rust_parity": {"python_model_sha256": "0" * 64, "rust_model_sha256": "0" * 64}},
            ),
        ),
        "lc_rp_exact_sha_lies": (
            "opportunity_lifecycle",
            _patch_wave_section(
                lc_base,
                {
                    "rust_parity": {
                        "rust_model_sha256": "1" * 64,
                        "exact_model_sha256_matched": True,
                    }
                },
            ),
        ),
        "lc_rp_mismatches_zero_on_divergence": (
            "opportunity_lifecycle",
            _patch_wave_section(
                lc_base,
                {
                    "rust_parity": {
                        "rust_model_sha256": "1" * 64,
                        "exact_model_sha256_matched": False,
                        "exact_dict_matched": False,
                        "mismatches_count": 0,
                    }
                },
            ),
        ),
        "lc_rp_float_us": (
            "opportunity_lifecycle",
            _patch_wave_section(lc_base, {"rust_parity": {"rust_lifecycle_us": 360.5}}),
        ),
        "lc_rp_pool_count_mismatch": (
            "opportunity_lifecycle",
            _patch_wave_section(lc_base, {"rust_parity": {"pool_count": 2}}),
        ),
        "lc_rp_obs_below_sum": (
            "opportunity_lifecycle",
            _patch_wave_section(lc_base, {"rust_parity": {"observations_count": 100}}),
        ),
        "lc_available_false_with_rp": (
            "opportunity_lifecycle",
            {
                "available": False,
                "rust_parity": _valid_lifecycle_rust_parity(
                    model_sha256=lc_orig["model_sha256"], pool_count=3, observations_count=251
                ),
                "counts_toward_direct_5bps_gate": False,
                "execution_eligible": False,
                "release_permitted": False,
                "promotion_evaluated": False,
            },
        ),
    }


DUAL_RUST_PARITY_CORRUPT_CASES = _corrupt_rust_parity_cases()


@pytest.mark.parametrize("case", sorted(DUAL_RUST_PARITY_CORRUPT_CASES))
def test_dual_rust_parity_corrupt_sections_fail_closed_across_all_radar_routes(
    tmp_path: Path,
    case: str,
) -> None:
    section_key, bad_section = DUAL_RUST_PARITY_CORRUPT_CASES[case]
    report = _v2_report()
    report[section_key] = bad_section
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-rp-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _mk_api_bounded_attr_bucket(
    counts: dict[str, int],
    burned_wei: int,
    *,
    min_wei: str,
    max_wei_exclusive: str | None,
) -> dict[str, Any]:
    return {
        "min_wei": min_wei,
        "max_wei_exclusive": max_wei_exclusive,
        **_mk_api_attr_bucket(counts, burned_wei),
    }


def _valid_wave35_reth_campaign_attribution(
    *,
    unknown_base_fee_count: int = 0,
) -> dict[str, Any]:
    base = _valid_reth_campaign_attribution()
    zero_rc = {
        "inventory_only": 0,
        "direct_eth_reth": 0,
        "wsteth_two_hop": 0,
        "other_multi_venue": 0,
        "unverified_conservation": 0,
    }
    if unknown_base_fee_count == 0:
        true_bf = {
            "lt_0_1_gwei": _mk_api_bounded_attr_bucket(
                {**zero_rc, "inventory_only": 2, "direct_eth_reth": 2},
                950_000_000_000_000_000,
                min_wei="0",
                max_wei_exclusive="100000000",
            ),
            "0_1_to_0_3_gwei": _mk_api_bounded_attr_bucket(
                {**zero_rc, "inventory_only": 1, "direct_eth_reth": 1, "wsteth_two_hop": 1},
                1_250_000_000_000_000_000,
                min_wei="100000000",
                max_wei_exclusive="300000000",
            ),
            "0_3_to_0_6_gwei": _mk_api_bounded_attr_bucket(
                {**zero_rc, "wsteth_two_hop": 1, "other_multi_venue": 1},
                600_000_000_000_000_000,
                min_wei="300000000",
                max_wei_exclusive="600000000",
            ),
            "0_6_to_1_5_gwei": _mk_api_bounded_attr_bucket(
                {**zero_rc, "unverified_conservation": 1},
                0,
                min_wei="600000000",
                max_wei_exclusive="1500000000",
            ),
            "gte_1_5_gwei": _mk_api_bounded_attr_bucket(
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
        true_bf = {
            "lt_0_1_gwei": _mk_api_bounded_attr_bucket(
                {**zero_rc, "inventory_only": 1, "direct_eth_reth": 2},
                450_000_000_000_000_000,
                min_wei="0",
                max_wei_exclusive="100000000",
            ),
            "0_1_to_0_3_gwei": _mk_api_bounded_attr_bucket(
                {**zero_rc, "inventory_only": 1, "direct_eth_reth": 1, "wsteth_two_hop": 1},
                750_000_000_000_000_000,
                min_wei="100000000",
                max_wei_exclusive="300000000",
            ),
            "0_3_to_0_6_gwei": _mk_api_bounded_attr_bucket(
                {**zero_rc, "wsteth_two_hop": 1, "other_multi_venue": 1},
                500_000_000_000_000_000,
                min_wei="300000000",
                max_wei_exclusive="600000000",
            ),
            "0_6_to_1_5_gwei": _mk_api_bounded_attr_bucket(
                zero_rc,
                0,
                min_wei="600000000",
                max_wei_exclusive="1500000000",
            ),
            "gte_1_5_gwei": _mk_api_bounded_attr_bucket(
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
        **base,
        "true_base_fee_regime_matrix": true_bf,
        "unknown_base_fee_count": unknown_base_fee_count,
        "bidding_channel_matrix": bidding,
        "gas_used_by_route_class": gas_used,
    }


def _sample_wave35_campaign_attribution_cli_artifact() -> dict[str, Any]:
    sec = _valid_wave35_reth_campaign_attribution()
    art = _sample_campaign_attribution_cli_artifact()
    art["summary"]["true_base_fee_regime_matrix"] = sec["true_base_fee_regime_matrix"]
    art["summary"]["unknown_base_fee_count"] = sec["unknown_base_fee_count"]
    art["summary"]["bidding_channel_matrix"] = sec["bidding_channel_matrix"]
    art["summary"]["gas_used_by_route_class"] = sec["gas_used_by_route_class"]
    return art


def _valid_direct_rust_parity(
    *,
    blocks: int = 45,
    divergent: bool = False,
) -> dict[str, Any]:
    mismatched = 1 if divergent else 0
    total_mm = 2 if divergent else 0
    return {
        "mode": "shadow",
        "blocks_compared": blocks,
        "blocks_exact_zero_wei": blocks - mismatched,
        "blocks_mismatched": mismatched,
        "total_pools_compared": blocks * 3,
        "total_mismatches": total_mm,
        "max_abs_diff_wei": "1" if divergent else "0",
        "all_zero_wei_matched": not divergent,
        "median_python_us": 250,
        "median_rust_us": 90,
        "total_python_us": 250 * blocks,
        "total_rust_us": 90 * blocks,
        "speedup_ratio": {"numerator": 25, "denominator": 9},
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _valid_tri_rust_parity(
    *,
    blocks: int = 45,
    direct_divergent: bool = False,
    two_hop_divergent: bool = False,
) -> dict[str, Any]:
    dual = _valid_route_arbiter_rust_parity(blocks=blocks, divergent=two_hop_divergent)
    direct = _valid_direct_rust_parity(blocks=blocks, divergent=direct_divergent)
    return {
        **dual,
        "direct": direct,
        "all_matched": dual["all_matched"] and direct["all_zero_wei_matched"],
        "total_mismatches": dual["total_mismatches"] + direct["total_mismatches"],
    }


def _sample_wave35_tri_rust_cli_artifacts() -> tuple[dict[str, Any], dict[str, Any]]:
    ra_joint, lc_body = _sample_wave34_dual_rust_cli_artifacts()
    ra_joint["rust_direct_shadow"] = _valid_direct_rust_parity(blocks=25, divergent=False)
    return ra_joint, lc_body


def test_wave35_all_seven_artifacts_tri_rust_and_deep_campaign_telemetry_cli_to_api_e2e(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert len(CONSOLE_VIEWS) == 56

    dash_body, direct_body, split_body = _sample_reth_artifacts()
    mp_body, wf_body, _ = _sample_wave27_30_cli_artifacts()
    ra_body, lc_body = _sample_wave35_tri_rust_cli_artifacts()
    ca_body = _sample_wave35_campaign_attribution_cli_artifact()

    paths = {
        "dash": tmp_path / "w35_dash.json",
        "direct": tmp_path / "w35_direct.json",
        "split": tmp_path / "w35_split.json",
        "mp": tmp_path / "w35_mp.json",
        "wf": tmp_path / "w35_wf.json",
        "ra": tmp_path / "w35_ra.json",
        "lc": tmp_path / "w35_lc.json",
        "ca": tmp_path / "w35_ca.json",
    }
    paths["dash"].write_bytes(_seal_artifact(dash_body, hash_key="dashboard_sha256"))
    paths["direct"].write_bytes(_seal_artifact(direct_body, hash_key="report_sha256"))
    paths["split"].write_bytes(_seal_artifact(split_body, hash_key="report_sha256"))
    paths["mp"].write_bytes(_seal_artifact(mp_body, hash_key="report_sha256"))
    paths["wf"].write_bytes(_seal_artifact(wf_body, hash_key="report_sha256"))
    paths["ra"].write_bytes(_seal_artifact(ra_body, hash_key="report_sha256"))
    paths["lc"].write_bytes(_seal_artifact(lc_body, hash_key="report_sha256"))
    paths["ca"].write_bytes(_seal_artifact(ca_body, hash_key="report_sha256"))

    monkeypatch.setattr(
        radar_cli,
        "_run_rust_and_executor_engine",
        lambda **_kw: {"cycles_evaluated": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_evm_sync_and_liquidation_engine",
        lambda **_kw: {"sync_events_applied": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_cross_venue_and_aleph_engine",
        lambda **_kw: {
            "aleph_shm_v12": {"file_sha256": sha256_hex(b"stub-shm")},
            "execution_eligible": False,
        },
    )

    out_dir = tmp_path / "radar-wave35-all7"
    code = radar_cli.main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            str(NOW_MS),
            "--reth-dashboard-json",
            str(paths["dash"]),
            "--reth-direct-replay-json",
            str(paths["direct"]),
            "--reth-split-backtest-json",
            str(paths["split"]),
            "--reth-minipool-oracle-json",
            str(paths["mp"]),
            "--reth-wsteth-forward-json",
            str(paths["wf"]),
            "--reth-route-arbiter-json",
            str(paths["ra"]),
            "--opportunity-lifecycle-json",
            str(paths["lc"]),
            "--reth-campaign-attribution-json",
            str(paths["ca"]),
        ]
    )
    assert code == 0

    with _radar_client(tmp_path, out_dir) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200
        summary = client.get("/api/v1/radar/summary").json()
        engines_body = client.get("/api/v1/radar/engines").json()
        reth_resp = client.get("/api/v1/radar/reth-burn")
        reth_body = reth_resp.json()

        for container in (summary, engines_body["engines"], reth_body):
            ca = container["reth_campaign_attribution"]
            assert ca["unknown_base_fee_count"] == 0
            assert ca["true_base_fee_regime_matrix"]["lt_0_1_gwei"]["min_wei"] == "0"
            assert ca["true_base_fee_regime_matrix"]["lt_0_1_gwei"]["total_receipts"] == 4
            assert ca["bidding_channel_matrix"]["direct_eth_reth"]["zero_priority_share_bps"] == (
                10_000
            )
            assert ca["gas_used_by_route_class"]["wsteth_two_hop"]["median"] == 280_000

            ra_rp = container["reth_route_arbiter"]["rust_parity"]
            assert ra_rp["all_matched"] is True
            assert ra_rp["total_mismatches"] == 0
            assert ra_rp["direct"]["blocks_exact_zero_wei"] == 25
            assert ra_rp["direct"]["total_pools_compared"] == 75
            assert ra_rp["direct"]["median_rust_us"] == 90
            assert ra_rp["two_hop"]["median_rust_us"] == 44
            assert ra_rp["arbiter"]["median_rust_us"] == 156

        etag = reth_resp.headers["etag"]
        assert (
            client.get("/api/v1/radar/reth-burn", headers={"If-None-Match": etag}).status_code
            == 304
        )


def test_wave35_direct_only_and_wave34_omission_backward_compat(tmp_path: Path) -> None:
    # 1. Direct-only rust_parity (two_hop & arbiter null) serves HTTP 200 across all 6 routes.
    direct_report = _v2_report()
    direct_only = _valid_direct_rust_parity(blocks=45, divergent=False)
    direct_report["reth_route_arbiter"] = {
        **_valid_reth_route_arbiter(joint=True),
        "rust_parity": {
            "mode": "shadow",
            "direct": direct_only,
            "two_hop": None,
            "arbiter": None,
            "all_matched": True,
            "total_mismatches": 0,
            "counts_toward_direct_5bps_gate": False,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
        },
    }
    direct_dir, _ = _write_radar_bundle(tmp_path / "radar-direct-only-api", direct_report)
    with _radar_client(tmp_path, direct_dir) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200
        rp = client.get("/api/v1/radar/reth-burn").json()["reth_route_arbiter"]["rust_parity"]
        assert rp["direct"] == direct_only
        assert rp["two_hop"] is None
        assert rp["arbiter"] is None

    # 2. Wave 34 bundle omits all 4 deep campaign keys and omits rust_parity.direct.
    w34_report = _v2_report()
    w34_report["reth_campaign_attribution"] = _valid_reth_campaign_attribution()
    w34_report["reth_route_arbiter"] = {
        **_valid_reth_route_arbiter(joint=True),
        "rust_parity": _valid_route_arbiter_rust_parity(blocks=45, divergent=False),
    }
    w34_dir, _ = _write_radar_bundle(tmp_path / "radar-w34-compat-api", w34_report)
    with _radar_client(tmp_path, w34_dir) as client:
        rb = client.get("/api/v1/radar/reth-burn").json()
        for key in (
            "true_base_fee_regime_matrix",
            "unknown_base_fee_count",
            "bidding_channel_matrix",
            "gas_used_by_route_class",
        ):
            assert key not in rb["reth_campaign_attribution"]
        assert "direct" not in rb["reth_route_arbiter"]["rust_parity"]


def _corrupt_wave35_campaign_deep_cases() -> dict[str, dict[str, Any]]:
    base = _valid_wave35_reth_campaign_attribution(unknown_base_fee_count=0)
    unk = _valid_wave35_reth_campaign_attribution(unknown_base_fee_count=2)
    return {
        "true_bf_missing_unknown_count": {
            k: v for k, v in base.items() if k != "unknown_base_fee_count"
        },
        "unknown_count_missing_true_bf": {
            k: v for k, v in base.items() if k != "true_base_fee_regime_matrix"
        },
        "true_bf_bad_bounds": _patch_wave_section(
            base,
            {"true_base_fee_regime_matrix": {"lt_0_1_gwei": {"max_wei_exclusive": "99999999"}}},
        ),
        "true_bf_sum_mismatch": _patch_wave_section(base, {"unknown_base_fee_count": 1}),
        "true_bf_burned_mismatch_zero_unk": _patch_wave_section(
            base,
            {
                "true_base_fee_regime_matrix": {
                    "lt_0_1_gwei": {"total_reth_burned_wei": "950000000000000001"}
                }
            },
        ),
        "true_bf_bool_unknown": _patch_wave_section(base, {"unknown_base_fee_count": False}),
        "bidding_missing_rc": {
            **base,
            "bidding_channel_matrix": {
                k: v
                for k, v in base["bidding_channel_matrix"].items()
                if k != "unverified_conservation"
            },
        },
        "bidding_known_unknown_mismatch": _patch_wave_section(
            base,
            {"bidding_channel_matrix": {"direct_eth_reth": {"unknown_priority_fee_count": 1}}},
        ),
        "bidding_zero_positive_mismatch": _patch_wave_section(
            base,
            {"bidding_channel_matrix": {"direct_eth_reth": {"positive_priority_fee_count": 1}}},
        ),
        "bidding_share_bps_mismatch": _patch_wave_section(
            base,
            {"bidding_channel_matrix": {"inventory_only": {"zero_priority_share_bps": 6_667}}},
        ),
        "bidding_nonzero_tip_sum_zero_pos": _patch_wave_section(
            base,
            {"bidding_channel_matrix": {"direct_eth_reth": {"priority_fee_paid_sum_wei": "1"}}},
        ),
        "bidding_nonnull_median_zero_known": _patch_wave_section(
            unk,
            {"bidding_channel_matrix": {"unverified_conservation": {"median_priority_fee_wei": 0}}},
        ),
        "bidding_float_median": _patch_wave_section(
            base,
            {"bidding_channel_matrix": {"wsteth_two_hop": {"median_priority_fee_wei": 500.5}}},
        ),
        "bidding_nested_authority_true": _patch_wave_section(
            base,
            {"bidding_channel_matrix": {"direct_eth_reth": {"execution_eligible": True}}},
        ),
        "bidding_unknown_sum_disagrees_with_unknown_bf": _patch_wave_section(
            base,
            {
                "bidding_channel_matrix": {
                    "direct_eth_reth": {
                        "known_priority_fee_count": 2,
                        "unknown_priority_fee_count": 1,
                        "zero_priority_fee_count": 2,
                        "positive_priority_fee_count": 0,
                        "zero_priority_share_bps": 10_000,
                        "priority_fee_paid_sum_wei": "0",
                        "median_priority_fee_wei": 0,
                    }
                }
            },
        ),
        "gas_n_mismatch": _patch_wave_section(
            base,
            {"gas_used_by_route_class": {"direct_eth_reth": {"n": 2}}},
        ),
        "gas_out_of_order": _patch_wave_section(
            base,
            {"gas_used_by_route_class": {"direct_eth_reth": {"p25": 250_000}}},
        ),
        "gas_n1_mismatch": _patch_wave_section(
            base,
            {"gas_used_by_route_class": {"other_multi_venue": {"max": 400_000}}},
        ),
        "gas_null_when_positive": _patch_wave_section(
            base,
            {"gas_used_by_route_class": {"direct_eth_reth": {"median": None}}},
        ),
        "gas_float_value": _patch_wave_section(
            base,
            {"gas_used_by_route_class": {"direct_eth_reth": {"median": 235_000.5}}},
        ),
        "available_false_with_unknown_bf": {
            "available": False,
            "unknown_base_fee_count": 0,
            "counts_toward_direct_5bps_gate": False,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
        },
        "available_false_with_gas_used": {
            "available": False,
            "gas_used_by_route_class": base["gas_used_by_route_class"],
            "counts_toward_direct_5bps_gate": False,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
        },
    }


WAVE35_CAMPAIGN_DEEP_CORRUPT_CASES = _corrupt_wave35_campaign_deep_cases()


@pytest.mark.parametrize("case", sorted(WAVE35_CAMPAIGN_DEEP_CORRUPT_CASES))
def test_wave35_campaign_deep_telemetry_corrupt_sections_fail_closed_across_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_campaign_attribution"] = WAVE35_CAMPAIGN_DEEP_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-w35-ca-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _corrupt_tri_rust_parity_cases() -> dict[str, dict[str, Any]]:
    ra_base = {
        **_valid_reth_route_arbiter(joint=True),
        "rust_parity": _valid_tri_rust_parity(blocks=45, direct_divergent=False),
    }
    ra_div = {
        **_valid_reth_route_arbiter(joint=True),
        "rust_parity": _valid_tri_rust_parity(blocks=45, direct_divergent=True),
    }
    return {
        "direct_bad_mode": _patch_wave_section(
            ra_base, {"rust_parity": {"direct": {"mode": "on"}}}
        ),
        "direct_execution_eligible_true": _patch_wave_section(
            ra_base, {"rust_parity": {"direct": {"execution_eligible": True}}}
        ),
        "direct_gate_true": _patch_wave_section(
            ra_base, {"rust_parity": {"direct": {"counts_toward_direct_5bps_gate": True}}}
        ),
        "direct_float_us": _patch_wave_section(
            ra_base, {"rust_parity": {"direct": {"median_rust_us": 90.5}}}
        ),
        "direct_bool_pools": _patch_wave_section(
            ra_base, {"rust_parity": {"direct": {"total_pools_compared": True}}}
        ),
        "direct_blocks_exceed_evaluated": _patch_wave_section(
            ra_base,
            {"rust_parity": {"direct": {"blocks_compared": 46, "blocks_exact_zero_wei": 46}}},
        ),
        "direct_mismatches_exceed_pools": _patch_wave_section(
            ra_div, {"rust_parity": {"direct": {"total_mismatches": 136}, "total_mismatches": 136}}
        ),
        "direct_nonzero_diff_zero_mm": _patch_wave_section(
            ra_base, {"rust_parity": {"direct": {"max_abs_diff_wei": "1"}}}
        ),
        "direct_all_matched_lies": _patch_wave_section(
            ra_div, {"rust_parity": {"direct": {"all_zero_wei_matched": True}}}
        ),
        "direct_median_gt_total_us": _patch_wave_section(
            ra_base, {"rust_parity": {"direct": {"median_rust_us": 5_000}}}
        ),
        "direct_speedup_zero_den": _patch_wave_section(
            ra_base,
            {"rust_parity": {"direct": {"speedup_ratio": {"numerator": 25, "denominator": 0}}}},
        ),
        "direct_speedup_null_with_pos_rust_us": _patch_wave_section(
            ra_base, {"rust_parity": {"direct": {"speedup_ratio": None}}}
        ),
        "aggregate_ignores_direct_mismatch": _patch_wave_section(
            ra_div, {"rust_parity": {"total_mismatches": 0}}
        ),
        "aggregate_ignores_direct_all_matched": _patch_wave_section(
            ra_div, {"rust_parity": {"all_matched": True}}
        ),
        "all_three_engines_null": _patch_wave_section(
            ra_base, {"rust_parity": {"direct": None, "two_hop": None, "arbiter": None}}
        ),
    }


TRI_RUST_PARITY_CORRUPT_CASES = _corrupt_tri_rust_parity_cases()


@pytest.mark.parametrize("case", sorted(TRI_RUST_PARITY_CORRUPT_CASES))
def test_wave35_tri_rust_parity_corrupt_sections_fail_closed_across_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_route_arbiter"] = TRI_RUST_PARITY_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-tri-rp-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _valid_reth_campaign_closeout(
    *,
    runs_completed: int = 76,
    target_runs: int = 84,
    include_pbs_drill: bool = True,
    hardfork: str = "osaka",
    executed_scenarios_ekubo: list[str] | None = None,
    executed_scenarios_wsteth: list[str] | None = None,
    executed_scenarios_inventory: list[str] | None = None,
    include_wave38_inventory: bool = False,
    inventory_gas: int | None = 105_432,
    large_volume_ratio: bool = False,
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
        "inventory_only": {
            "n": 14,
            "min": 137_149,
            "p25": 180_000,
            "median": 245_000,
            "p75": 290_000,
            "max": 350_000,
        },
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

    pbs_summary: dict[str, Any] | None = None
    osaka_vs_mainnet: dict[str, dict[str, Any] | None] | None = None
    if include_pbs_drill:
        pbs_summary = {
            "schema": "oasis.reth-dynamic-pbs-drill.v1",
            "report_sha256": sha256_hex(b"valid-pbs-drill-w37"),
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
                "model_sha256": sha256_hex(b"valid-lifecycle-model-w37"),
                "fast_lag_blocks": 1,
                "slow_lag_blocks": 2,
                "revert_share_of_miss_bps": 2_500,
                "scenarios_calibrated": 3,
                "raw_vs_calibrated_winner_flips": 1,
            },
        }
        osaka_vs_mainnet = {
            "atomic_ekubo": _gas_cmp(
                "atomic_ekubo",
                "direct_eth_reth",
                195_111,
                executed_scenarios_ekubo or ["mid_base_fee_direct"],
            ),
            "atomic_wsteth_two_hop": _gas_cmp(
                "atomic_wsteth_two_hop",
                "wsteth_two_hop",
                272_391,
                executed_scenarios_wsteth or ["low_base_fee_two_hop"],
            ),
        }
        if include_wave38_inventory:
            pbs_summary["all_three_paths_executed_onchain"] = inventory_gas is not None
            pbs_summary["executed_inventory_gas_used"] = inventory_gas
            if inventory_gas is not None:
                osaka_vs_mainnet["inventory"] = _gas_cmp(
                    "inventory",
                    "inventory_only",
                    inventory_gas,
                    executed_scenarios_inventory or ["regime_high_base_fee_inventory"],
                )

    # Optional large coprime wei values exceeding JS MAX_SAFE_INTEGER (2^53 - 1).
    if large_volume_ratio:
        wst_wei = "18446744073709551621"
        dir_wei = "18446744073709551619"
        vol_ratio = {
            "numerator": 18_446_744_073_709_551_621,
            "denominator": 18_446_744_073_709_551_619,
        }
    else:
        wst_wei = "1000000000000000000"
        dir_wei = "2500000000000000000"
        vol_ratio = {"numerator": 2, "denominator": 5}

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

    return {
        "available": True,
        "schema": "oasis.reth-campaign-closeout.v1",
        "report_sha256": sha256_hex(b"valid-reth-campaign-closeout-w37"),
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
            "wsteth_vs_direct_volume_ratio": vol_ratio,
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
        "safety_and_gate_status": {
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
            "static_three_pool_5bps_gate_status": "unchanged_not_evaluated_here",
        },
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _sample_campaign_closeout_cli_artifact(
    *,
    runs_completed: int = 76,
    target_runs: int = 84,
    include_pbs_drill: bool = True,
    hardfork: str = "osaka",
    executed_scenarios_ekubo: list[str] | None = None,
    executed_scenarios_wsteth: list[str] | None = None,
    executed_scenarios_inventory: list[str] | None = None,
    include_wave38_inventory: bool = False,
    inventory_gas: int | None = 105_432,
    large_volume_ratio: bool = False,
    include_wave41_window: bool = False,
    forward_event_span_seconds: int | None = 604_800,
    zero_gap_verified: bool = True,
) -> dict[str, Any]:
    sec = _valid_reth_campaign_closeout(
        runs_completed=runs_completed,
        target_runs=target_runs,
        include_pbs_drill=include_pbs_drill,
        hardfork=hardfork,
        executed_scenarios_ekubo=executed_scenarios_ekubo,
        executed_scenarios_wsteth=executed_scenarios_wsteth,
        executed_scenarios_inventory=executed_scenarios_inventory,
        include_wave38_inventory=include_wave38_inventory,
        inventory_gas=inventory_gas,
        large_volume_ratio=large_volume_ratio,
        include_wave41_window=include_wave41_window,
        forward_event_span_seconds=forward_event_span_seconds,
        zero_gap_verified=zero_gap_verified,
    )
    dash_sha = sha256_hex(b"cli-closeout-dash-w37")
    pbs_summary = sec["executor_gas_benchmarks"]["pbs_drill_summary"]
    body = {k: v for k, v in sec.items() if k not in {"available", "report_sha256"}}
    body["lifecycle_summary"] = None
    body["input_digests"] = {
        "dashboard": {
            "filename": "dashboard.json",
            "schema": "oasis.reth-burn-campaign-dashboard.v1",
            "file_sha256": sha256_hex(b"cli-closeout-dash-file-w37"),
            "dashboard_sha256": dash_sha,
            "effective_sha256": dash_sha,
        },
        "attribution": {
            "filename": "attribution.json",
            "schema": "oasis.reth-campaign-attribution.v1",
            "file_sha256": sha256_hex(b"cli-closeout-attr-file-w37"),
            "report_sha256": sha256_hex(b"cli-closeout-attr-report-w37"),
        },
        "pbs_drill": (
            {
                "filename": "pbs_drill.json",
                "schema": "oasis.reth-dynamic-pbs-drill.v1",
                "file_sha256": sha256_hex(b"cli-closeout-pbs-file-w37"),
                "report_sha256": pbs_summary["report_sha256"],
            }
            if pbs_summary is not None
            else None
        ),
        "lifecycle": None,
    }
    return body


def _valid_joint_block_rust_parity(
    *,
    blocks: int = 45,
    divergent: bool = False,
) -> dict[str, Any]:
    mismatched = 1 if divergent else 0
    total_mm = 2 if divergent else 0
    return {
        "mode": "shadow",
        "blocks_compared": blocks,
        "blocks_all_exact": blocks - mismatched,
        "blocks_mismatched": mismatched,
        "total_direct_pools_compared": blocks * 3,
        "total_two_hop_rungs_compared": blocks * 19,
        "total_stress_regimes_compared": blocks * 4,
        "total_crossovers_compared": blocks * 3,
        "total_mismatches": total_mm,
        "all_exact_matched": not divergent,
        "median_python_us": 7_150,
        "median_rust_us": 420,
        "total_python_us": 7_150 * blocks,
        "total_rust_us": 420 * blocks,
        "speedup_ratio": {"numerator": 715, "denominator": 42},
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _valid_quad_rust_parity(
    *,
    blocks: int = 45,
    joint_block_divergent: bool = False,
) -> dict[str, Any]:
    tri = _valid_tri_rust_parity(blocks=blocks, direct_divergent=False)
    jb = _valid_joint_block_rust_parity(blocks=blocks, divergent=joint_block_divergent)
    return {
        **tri,
        "joint_block": jb,
        "all_matched": tri["all_matched"] and jb["all_exact_matched"],
        "total_mismatches": tri["total_mismatches"] + jb["total_mismatches"],
    }


def _sample_wave37_single_ffi_cli_artifacts(
    *,
    solo: bool = False,
    divergent: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    ra_joint, lc_body = _sample_wave35_tri_rust_cli_artifacts()
    if solo:
        ra_joint.pop("rust_direct_shadow", None)
        ra_joint.pop("rust_two_hop_shadow", None)
        ra_joint.pop("rust_arbiter_shadow", None)
    ra_joint["rust_joint_block_shadow"] = _valid_joint_block_rust_parity(
        blocks=25, divergent=divergent
    )
    return ra_joint, lc_body


def test_wave37_all_eight_artifacts_closeout_and_single_ffi_cli_to_api_e2e(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert len(CONSOLE_VIEWS) == 56

    dash_body, direct_body, split_body = _sample_reth_artifacts()
    mp_body, wf_body, _ = _sample_wave27_30_cli_artifacts()
    ra_body, lc_body = _sample_wave37_single_ffi_cli_artifacts(solo=False)
    ca_body = _sample_wave35_campaign_attribution_cli_artifact()
    cc_body = _sample_campaign_closeout_cli_artifact(large_volume_ratio=True)

    paths = {
        "dash": tmp_path / "w37_dash.json",
        "direct": tmp_path / "w37_direct.json",
        "split": tmp_path / "w37_split.json",
        "mp": tmp_path / "w37_mp.json",
        "wf": tmp_path / "w37_wf.json",
        "ra": tmp_path / "w37_ra.json",
        "lc": tmp_path / "w37_lc.json",
        "ca": tmp_path / "w37_ca.json",
        "cc": tmp_path / "w37_cc.json",
    }
    paths["dash"].write_bytes(_seal_artifact(dash_body, hash_key="dashboard_sha256"))
    paths["direct"].write_bytes(_seal_artifact(direct_body, hash_key="report_sha256"))
    paths["split"].write_bytes(_seal_artifact(split_body, hash_key="report_sha256"))
    paths["mp"].write_bytes(_seal_artifact(mp_body, hash_key="report_sha256"))
    paths["wf"].write_bytes(_seal_artifact(wf_body, hash_key="report_sha256"))
    paths["ra"].write_bytes(_seal_artifact(ra_body, hash_key="report_sha256"))
    paths["lc"].write_bytes(_seal_artifact(lc_body, hash_key="report_sha256"))
    paths["ca"].write_bytes(_seal_artifact(ca_body, hash_key="report_sha256"))
    cc_bytes = _seal_artifact(cc_body, hash_key="report_sha256")
    paths["cc"].write_bytes(cc_bytes)
    cc_sha = json.loads(cc_bytes)["report_sha256"]

    monkeypatch.setattr(
        radar_cli,
        "_run_rust_and_executor_engine",
        lambda **_kw: {"cycles_evaluated": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_evm_sync_and_liquidation_engine",
        lambda **_kw: {"sync_events_applied": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_cross_venue_and_aleph_engine",
        lambda **_kw: {
            "aleph_shm_v12": {"file_sha256": sha256_hex(b"stub-shm")},
            "execution_eligible": False,
        },
    )

    out_dir = tmp_path / "radar-wave37-all8"
    code = radar_cli.main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(out_dir),
            "--now-ms",
            str(NOW_MS),
            "--reth-dashboard-json",
            str(paths["dash"]),
            "--reth-direct-replay-json",
            str(paths["direct"]),
            "--reth-split-backtest-json",
            str(paths["split"]),
            "--reth-minipool-oracle-json",
            str(paths["mp"]),
            "--reth-wsteth-forward-json",
            str(paths["wf"]),
            "--reth-route-arbiter-json",
            str(paths["ra"]),
            "--opportunity-lifecycle-json",
            str(paths["lc"]),
            "--reth-campaign-attribution-json",
            str(paths["ca"]),
            "--reth-campaign-closeout-json",
            str(paths["cc"]),
        ]
    )
    assert code == 0
    manifest = json.loads((out_dir / "evidence_manifest.json").read_bytes())
    assert manifest["reth_campaign_closeout_sha256"] == cc_sha

    with _radar_client(tmp_path, out_dir) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200
        summary = client.get("/api/v1/radar/summary").json()
        engines_body = client.get("/api/v1/radar/engines").json()
        reth_resp = client.get("/api/v1/radar/reth-burn")
        reth_body = reth_resp.json()

        for container in (summary, engines_body["engines"], reth_body):
            cc = container["reth_campaign_closeout"]
            assert cc["available"] is True
            assert cc["schema"] == "oasis.reth-campaign-closeout.v1"
            assert cc["report_sha256"] == cc_sha
            assert cc["campaign_progress"]["runs_completed"] == 76
            assert cc["campaign_progress"]["completion_bps"] == 9_047
            assert cc["empirical_regime_validation"]["inventory_share_rises_with_base_fee"] is True
            assert cc["empirical_regime_validation"]["wsteth_eliminated_above_0_6_gwei"] is True
            assert (
                cc["executor_gas_benchmarks"]["osaka_anvil_vs_mainnet"]["atomic_ekubo"][
                    "beats_mainnet_min"
                ]
                is True
            )

            ra_rp = container["reth_route_arbiter"]["rust_parity"]
            assert ra_rp["all_matched"] is True
            assert ra_rp["total_mismatches"] == 0
            assert ra_rp["direct"]["median_rust_us"] == 90
            assert ra_rp["two_hop"]["median_rust_us"] == 44
            assert ra_rp["arbiter"]["median_rust_us"] == 156
            assert ra_rp["joint_block"]["blocks_all_exact"] == 25
            assert ra_rp["joint_block"]["median_rust_us"] == 420
            assert ra_rp["joint_block"]["all_exact_matched"] is True

        etag = reth_resp.headers["etag"]
        assert (
            client.get("/api/v1/radar/reth-burn", headers={"If-None-Match": etag}).status_code
            == 304
        )


def test_wave37_single_ffi_only_empty_closeout_and_wave35_backward_compat(tmp_path: Path) -> None:
    # 1. Single-FFI-only rust_parity + empty closeout serve HTTP 200 across all 6 routes.
    solo_report = _v2_report()
    jb_only = _valid_joint_block_rust_parity(blocks=45, divergent=False)
    solo_report["reth_route_arbiter"] = {
        **_valid_reth_route_arbiter(joint=True),
        "rust_parity": {
            "mode": "shadow",
            "two_hop": None,
            "arbiter": None,
            "joint_block": jb_only,
            "all_matched": True,
            "total_mismatches": 0,
            "counts_toward_direct_5bps_gate": False,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
        },
    }
    solo_report["reth_campaign_closeout"] = {
        "available": False,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    solo_dir, _ = _write_radar_bundle(tmp_path / "radar-single-ffi-only-api", solo_report)
    with _radar_client(tmp_path, solo_dir) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200
        rb = client.get("/api/v1/radar/reth-burn").json()
        rp = rb["reth_route_arbiter"]["rust_parity"]
        assert rp["joint_block"] == jb_only
        assert "direct" not in rp
        assert rp["two_hop"] is None
        assert rp["arbiter"] is None
        assert rb["reth_campaign_closeout"]["available"] is False
        assert rb["reth_campaign_closeout"]["campaign_progress"] is None

    # 2. Wave 35 bundle omits reth_campaign_closeout and rust_parity.joint_block cleanly.
    w35_report = _v2_report()
    w35_report["reth_campaign_attribution"] = _valid_wave35_reth_campaign_attribution()
    w35_report["reth_route_arbiter"] = {
        **_valid_reth_route_arbiter(joint=True),
        "rust_parity": _valid_tri_rust_parity(blocks=45, direct_divergent=False),
    }
    w35_dir, _ = _write_radar_bundle(tmp_path / "radar-w35-compat-api", w35_report)
    with _radar_client(tmp_path, w35_dir) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200
        rb35 = client.get("/api/v1/radar/reth-burn").json()
        assert "reth_campaign_closeout" not in rb35
        assert "joint_block" not in rb35["reth_route_arbiter"]["rust_parity"]


@pytest.mark.parametrize("case", ["mismatch", "orphan_manifest_digest", "bad_hex"])
def test_wave37_campaign_closeout_manifest_digest_mismatch_fails_closed_across_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    if case != "orphan_manifest_digest":
        report["reth_campaign_closeout"] = _valid_reth_campaign_closeout()
    bad_digest = "not-a-sha256" if case == "bad_hex" else sha256_hex(b"wrong-closeout-digest")
    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-cc-manifest-{case}",
        report,
        manifest_overrides={"reth_campaign_closeout_sha256": bad_digest},
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _corrupt_wave37_campaign_closeout_cases() -> dict[str, dict[str, Any]]:
    base = _valid_reth_campaign_closeout()
    return {
        "bad_schema": _patch_wave_section(base, {"schema": "oasis.reth-campaign-closeout.v2"}),
        "bad_sha256": _patch_wave_section(base, {"report_sha256": "deadbeef"}),
        "bad_chain_id": _patch_wave_section(base, {"chain_id": 8453}),
        "nonzero_requests_used": _patch_wave_section(base, {"requests_used": 1}),
        "execution_eligible_true": _patch_wave_section(base, {"execution_eligible": True}),
        "direct_gate_true": _patch_wave_section(base, {"counts_toward_direct_5bps_gate": True}),
        "safety_flag_true": _patch_wave_section(
            base, {"safety_and_gate_status": {"release_permitted": True}}
        ),
        "safety_bad_gate_status": _patch_wave_section(
            base, {"safety_and_gate_status": {"static_three_pool_5bps_gate_status": "evaluated"}}
        ),
        "progress_float_runs": _patch_wave_section(
            base, {"campaign_progress": {"runs_completed": 76.5}}
        ),
        "progress_bool_target": _patch_wave_section(
            base, {"campaign_progress": {"target_runs": True}}
        ),
        "progress_completion_bps_mismatch": _patch_wave_section(
            base, {"campaign_progress": {"completion_bps": 9_048}}
        ),
        "progress_campaign_complete_lies": _patch_wave_section(
            base, {"campaign_progress": {"campaign_complete": True}}
        ),
        "progress_blocks_span_mismatch": _patch_wave_section(
            base, {"campaign_progress": {"blocks_span": 100}}
        ),
        "regime_unknown_bf_mismatch": _patch_wave_section(
            base, {"empirical_regime_validation": {"unknown_base_fee_count": 1}}
        ),
        "regime_inv_rises_lies": _patch_wave_section(
            base, {"empirical_regime_validation": {"inventory_share_rises_with_base_fee": False}}
        ),
        "regime_wsteth_elim_lies": _patch_wave_section(
            base, {"empirical_regime_validation": {"wsteth_eliminated_above_0_6_gwei": False}}
        ),
        "regime_unreduced_ratio": _patch_wave_section(
            base,
            {
                "empirical_regime_validation": {
                    "wsteth_vs_direct_volume_ratio": {"numerator": 4, "denominator": 10}
                }
            },
        ),
        "gas_quantiles_out_of_order": _patch_wave_section(
            base,
            {
                "executor_gas_benchmarks": {
                    "mainnet_gas_used_by_route_class": {"inventory_only": {"p25": 260_000}}
                }
            },
        ),
        "osaka_nonnull_when_pbs_null": _patch_wave_section(
            base, {"executor_gas_benchmarks": {"pbs_drill_summary": None}}
        ),
        "osaka_beats_min_lies": _patch_wave_section(
            base,
            {
                "executor_gas_benchmarks": {
                    "osaka_anvil_vs_mainnet": {"atomic_ekubo": {"beats_mainnet_min": False}}
                }
            },
        ),
        "osaka_savings_mismatch": _patch_wave_section(
            base,
            {
                "executor_gas_benchmarks": {
                    "osaka_anvil_vs_mainnet": {"atomic_ekubo": {"savings_vs_min_bps": 454}}
                }
            },
        ),
        "available_false_with_progress": {
            "available": False,
            "campaign_progress": base["campaign_progress"],
            "counts_toward_direct_5bps_gate": False,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
        },
    }


WAVE37_CAMPAIGN_CLOSEOUT_CORRUPT_CASES = _corrupt_wave37_campaign_closeout_cases()


@pytest.mark.parametrize("case", sorted(WAVE37_CAMPAIGN_CLOSEOUT_CORRUPT_CASES))
def test_wave37_campaign_closeout_corrupt_sections_fail_closed_across_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_campaign_closeout"] = WAVE37_CAMPAIGN_CLOSEOUT_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-cc-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _corrupt_single_ffi_joint_block_cases() -> dict[str, dict[str, Any]]:
    ra_base = {
        **_valid_reth_route_arbiter(joint=True),
        "rust_parity": _valid_quad_rust_parity(blocks=45, joint_block_divergent=False),
    }
    ra_div = {
        **_valid_reth_route_arbiter(joint=True),
        "rust_parity": _valid_quad_rust_parity(blocks=45, joint_block_divergent=True),
    }
    return {
        "jb_bad_mode": _patch_wave_section(
            ra_base, {"rust_parity": {"joint_block": {"mode": "live"}}}
        ),
        "jb_execution_eligible_true": _patch_wave_section(
            ra_base, {"rust_parity": {"joint_block": {"execution_eligible": True}}}
        ),
        "jb_gate_true": _patch_wave_section(
            ra_base, {"rust_parity": {"joint_block": {"counts_toward_direct_5bps_gate": True}}}
        ),
        "jb_float_us": _patch_wave_section(
            ra_base, {"rust_parity": {"joint_block": {"median_rust_us": 420.5}}}
        ),
        "jb_bool_rungs": _patch_wave_section(
            ra_base, {"rust_parity": {"joint_block": {"total_two_hop_rungs_compared": True}}}
        ),
        "jb_blocks_exceed_evaluated": _patch_wave_section(
            ra_base,
            {"rust_parity": {"joint_block": {"blocks_compared": 46, "blocks_all_exact": 46}}},
        ),
        "jb_blocks_mismatched_conflict": _patch_wave_section(
            ra_base, {"rust_parity": {"joint_block": {"blocks_mismatched": 1}}}
        ),
        "jb_mismatches_below_blocks_mismatched": _patch_wave_section(
            ra_div,
            {
                "rust_parity": {
                    "joint_block": {
                        "blocks_all_exact": 43,
                        "blocks_mismatched": 2,
                        "total_mismatches": 1,
                    },
                    "total_mismatches": 1,
                }
            },
        ),
        "jb_all_exact_matched_lies": _patch_wave_section(
            ra_div, {"rust_parity": {"joint_block": {"all_exact_matched": True}}}
        ),
        "jb_median_gt_total_us": _patch_wave_section(
            ra_base, {"rust_parity": {"joint_block": {"median_rust_us": 50_000}}}
        ),
        "jb_speedup_zero_den": _patch_wave_section(
            ra_base,
            {
                "rust_parity": {
                    "joint_block": {"speedup_ratio": {"numerator": 715, "denominator": 0}}
                }
            },
        ),
        "jb_speedup_null_with_pos_rust_us": _patch_wave_section(
            ra_base, {"rust_parity": {"joint_block": {"speedup_ratio": None}}}
        ),
        "aggregate_ignores_jb_mismatch": _patch_wave_section(
            ra_div, {"rust_parity": {"total_mismatches": 0}}
        ),
        "aggregate_ignores_jb_all_matched": _patch_wave_section(
            ra_div, {"rust_parity": {"all_matched": True}}
        ),
        "all_four_engines_null": _patch_wave_section(
            ra_base,
            {
                "rust_parity": {
                    "direct": None,
                    "two_hop": None,
                    "arbiter": None,
                    "joint_block": None,
                }
            },
        ),
    }


SINGLE_FFI_JOINT_BLOCK_CORRUPT_CASES = _corrupt_single_ffi_joint_block_cases()


@pytest.mark.parametrize("case", sorted(SINGLE_FFI_JOINT_BLOCK_CORRUPT_CASES))
def test_wave37_single_ffi_joint_block_corrupt_sections_fail_closed_across_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_route_arbiter"] = SINGLE_FFI_JOINT_BLOCK_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-jb-rp-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def test_wave38_three_path_closeout_cli_to_api_and_manifest_tamper_e2e(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dash_body, direct_body, split_body = _sample_reth_artifacts()
    mp_body, wf_body, _ = _sample_wave27_30_cli_artifacts()
    ra_body, lc_body = _sample_wave37_single_ffi_cli_artifacts(solo=False)
    ca_body = _sample_wave35_campaign_attribution_cli_artifact()
    cc_body = _sample_campaign_closeout_cli_artifact(
        runs_completed=84,
        target_runs=84,
        include_wave38_inventory=True,
        inventory_gas=105_432,
        large_volume_ratio=True,
    )

    paths = {
        "dash": tmp_path / "w38_dash.json",
        "direct": tmp_path / "w38_direct.json",
        "split": tmp_path / "w38_split.json",
        "mp": tmp_path / "w38_mp.json",
        "wf": tmp_path / "w38_wf.json",
        "ra": tmp_path / "w38_ra.json",
        "lc": tmp_path / "w38_lc.json",
        "ca": tmp_path / "w38_ca.json",
        "cc": tmp_path / "w38_cc.json",
    }
    paths["dash"].write_bytes(_seal_artifact(dash_body, hash_key="dashboard_sha256"))
    paths["direct"].write_bytes(_seal_artifact(direct_body, hash_key="report_sha256"))
    paths["split"].write_bytes(_seal_artifact(split_body, hash_key="report_sha256"))
    paths["mp"].write_bytes(_seal_artifact(mp_body, hash_key="report_sha256"))
    paths["wf"].write_bytes(_seal_artifact(wf_body, hash_key="report_sha256"))
    paths["ra"].write_bytes(_seal_artifact(ra_body, hash_key="report_sha256"))
    paths["lc"].write_bytes(_seal_artifact(lc_body, hash_key="report_sha256"))
    paths["ca"].write_bytes(_seal_artifact(ca_body, hash_key="report_sha256"))
    cc_bytes = _seal_artifact(cc_body, hash_key="report_sha256")
    paths["cc"].write_bytes(cc_bytes)
    cc_sha = json.loads(cc_bytes)["report_sha256"]

    monkeypatch.setattr(
        radar_cli,
        "_run_rust_and_executor_engine",
        lambda **_kw: {"cycles_evaluated": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_evm_sync_and_liquidation_engine",
        lambda **_kw: {"sync_events_applied": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_cross_venue_and_aleph_engine",
        lambda **_kw: {
            "aleph_shm_v12": {"file_sha256": sha256_hex(b"stub-shm")},
            "execution_eligible": False,
        },
    )

    out_dir = tmp_path / "radar-wave38-all8-3path"
    assert (
        radar_cli.main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_dir),
                "--now-ms",
                str(NOW_MS),
                "--reth-dashboard-json",
                str(paths["dash"]),
                "--reth-direct-replay-json",
                str(paths["direct"]),
                "--reth-split-backtest-json",
                str(paths["split"]),
                "--reth-minipool-oracle-json",
                str(paths["mp"]),
                "--reth-wsteth-forward-json",
                str(paths["wf"]),
                "--reth-route-arbiter-json",
                str(paths["ra"]),
                "--opportunity-lifecycle-json",
                str(paths["lc"]),
                "--reth-campaign-attribution-json",
                str(paths["ca"]),
                "--reth-campaign-closeout-json",
                str(paths["cc"]),
            ]
        )
        == 0
    )

    with _radar_client(tmp_path, out_dir) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200
        summary = client.get("/api/v1/radar/summary").json()
        engines_body = client.get("/api/v1/radar/engines").json()
        reth_resp = client.get("/api/v1/radar/reth-burn")
        reth_body = reth_resp.json()

        for container in (summary, engines_body["engines"], reth_body):
            cc = container["reth_campaign_closeout"]
            assert cc["report_sha256"] == cc_sha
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

        etag = reth_resp.headers["etag"]
        assert (
            client.get("/api/v1/radar/reth-burn", headers={"If-None-Match": etag}).status_code
            == 304
        )

    # Tampering manifest digest on Wave 38 3-path bundle returns HTTP 503 on all 6 routes.
    manifest_path = out_dir / "evidence_manifest.json"
    tampered_manifest = json.loads(manifest_path.read_bytes())
    tampered_manifest["reth_campaign_closeout_sha256"] = sha256_hex(b"wrong-w38-digest")
    manifest_path.write_bytes(canonical_json(tampered_manifest))
    with _radar_client(tmp_path, out_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _corrupt_wave38_three_path_closeout_cases() -> dict[str, dict[str, Any]]:
    base = _valid_reth_campaign_closeout(include_wave38_inventory=True, inventory_gas=105_432)
    missing_inv = copy.deepcopy(base)
    missing_inv["executor_gas_benchmarks"]["osaka_anvil_vs_mainnet"].pop("inventory")

    half_pbs = copy.deepcopy(base)
    half_pbs["executor_gas_benchmarks"]["pbs_drill_summary"].pop("all_three_paths_executed_onchain")

    legacy_with_inv = copy.deepcopy(base)
    legacy_with_inv["executor_gas_benchmarks"]["pbs_drill_summary"].pop(
        "all_three_paths_executed_onchain"
    )
    legacy_with_inv["executor_gas_benchmarks"]["pbs_drill_summary"].pop(
        "executed_inventory_gas_used"
    )

    null_gas_with_inv = copy.deepcopy(base)
    null_gas_with_inv["executor_gas_benchmarks"]["pbs_drill_summary"][
        "executed_inventory_gas_used"
    ] = None
    null_gas_with_inv["executor_gas_benchmarks"]["pbs_drill_summary"][
        "all_three_paths_executed_onchain"
    ] = False

    return {
        "inv_beats_min_lies": _patch_wave_section(
            base,
            {
                "executor_gas_benchmarks": {
                    "osaka_anvil_vs_mainnet": {"inventory": {"beats_mainnet_min": False}}
                }
            },
        ),
        "inv_savings_mismatch": _patch_wave_section(
            base,
            {
                "executor_gas_benchmarks": {
                    "osaka_anvil_vs_mainnet": {"inventory": {"savings_vs_min_bps": 2_311}}
                }
            },
        ),
        "inv_gas_mismatch": _patch_wave_section(
            base,
            {
                "executor_gas_benchmarks": {
                    "osaka_anvil_vs_mainnet": {"inventory": {"executed_gas_used": 105_000}}
                }
            },
        ),
        "all_three_lies_false": _patch_wave_section(
            base,
            {
                "executor_gas_benchmarks": {
                    "pbs_drill_summary": {"all_three_paths_executed_onchain": False}
                }
            },
        ),
        "inv_gas_zero": _patch_wave_section(
            base,
            {"executor_gas_benchmarks": {"pbs_drill_summary": {"executed_inventory_gas_used": 0}}},
        ),
        "inv_gas_bool": _patch_wave_section(
            base,
            {
                "executor_gas_benchmarks": {
                    "pbs_drill_summary": {"executed_inventory_gas_used": True}
                }
            },
        ),
        "inv_gas_float": _patch_wave_section(
            base,
            {
                "executor_gas_benchmarks": {
                    "pbs_drill_summary": {"executed_inventory_gas_used": 105_432.5}
                }
            },
        ),
        "inv_missing_when_expected": missing_inv,
        "half_migrated_pbs": half_pbs,
        "legacy_pbs_with_spurious_inv": legacy_with_inv,
        "null_inv_gas_with_spurious_inv": null_gas_with_inv,
    }


WAVE38_THREE_PATH_CLOSEOUT_CORRUPT_CASES = _corrupt_wave38_three_path_closeout_cases()


@pytest.mark.parametrize("case", sorted(WAVE38_THREE_PATH_CLOSEOUT_CORRUPT_CASES))
def test_wave38_three_path_closeout_corrupt_sections_fail_closed_across_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_campaign_closeout"] = WAVE38_THREE_PATH_CLOSEOUT_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-w38-cc-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _valid_joint_verdict_rust_parity(
    *,
    blocks: int = 45,
    divergent: bool = False,
    median_rust_us: int = 92,
) -> dict[str, Any]:
    mismatched = 1 if divergent else 0
    total_mm = 2 if divergent else 0
    total_py = 7_150 * blocks
    total_rust = median_rust_us * blocks
    return {
        "mode": "shadow",
        "blocks_compared": blocks,
        "blocks_all_exact": blocks - mismatched,
        "blocks_mismatched": mismatched,
        "total_stress_verdicts_compared": blocks * 4,
        "total_crossovers_compared": blocks * 3,
        "total_mismatches": total_mm,
        "all_exact_matched": not divergent,
        "median_python_us": 7_150,
        "median_rust_us": median_rust_us,
        "total_python_us": total_py,
        "total_rust_us": total_rust,
        "speedup_ratio": {"numerator": 3_575, "denominator": 46},
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _valid_penta_rust_parity(
    *,
    blocks: int = 45,
    joint_verdict_divergent: bool = False,
    median_rust_us: int = 92,
) -> dict[str, Any]:
    quad = _valid_quad_rust_parity(blocks=blocks, joint_block_divergent=False)
    jv = _valid_joint_verdict_rust_parity(
        blocks=blocks, divergent=joint_verdict_divergent, median_rust_us=median_rust_us
    )
    return {
        **quad,
        "joint_verdict": jv,
        "all_matched": quad["all_matched"] and jv["all_exact_matched"],
        "total_mismatches": quad["total_mismatches"] + jv["total_mismatches"],
    }


def _sample_wave39_penta_rust_cli_artifacts(
    *,
    solo: bool = False,
    divergent: bool = False,
    in_summary: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    ra_joint, lc_body = _sample_wave37_single_ffi_cli_artifacts(solo=False, divergent=False)
    if solo:
        ra_joint.pop("rust_direct_shadow", None)
        ra_joint.pop("rust_two_hop_shadow", None)
        ra_joint.pop("rust_arbiter_shadow", None)
        ra_joint.pop("rust_joint_block_shadow", None)
    jv = _valid_joint_verdict_rust_parity(blocks=25, divergent=divergent)
    if in_summary:
        ra_joint["summary"] = {"rust_joint_verdict_shadow": jv}
    else:
        ra_joint["rust_joint_verdict_shadow"] = jv
    return ra_joint, lc_body


def test_wave39_six_kernel_penta_rust_joint_verdict_cli_to_api_e2e(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dash_body, direct_body, split_body = _sample_reth_artifacts()
    mp_body, wf_body, _ = _sample_wave27_30_cli_artifacts()
    ra_body, lc_body = _sample_wave39_penta_rust_cli_artifacts(solo=False)
    ca_body = _sample_wave35_campaign_attribution_cli_artifact()
    cc_body = _sample_campaign_closeout_cli_artifact(
        runs_completed=84,
        target_runs=84,
        include_wave38_inventory=True,
        inventory_gas=142_888,
        large_volume_ratio=True,
    )

    paths = {
        "dash": tmp_path / "w39_dash.json",
        "direct": tmp_path / "w39_direct.json",
        "split": tmp_path / "w39_split.json",
        "mp": tmp_path / "w39_mp.json",
        "wf": tmp_path / "w39_wf.json",
        "ra": tmp_path / "w39_ra.json",
        "lc": tmp_path / "w39_lc.json",
        "ca": tmp_path / "w39_ca.json",
        "cc": tmp_path / "w39_cc.json",
    }
    paths["dash"].write_bytes(_seal_artifact(dash_body, hash_key="dashboard_sha256"))
    paths["direct"].write_bytes(_seal_artifact(direct_body, hash_key="report_sha256"))
    paths["split"].write_bytes(_seal_artifact(split_body, hash_key="report_sha256"))
    paths["mp"].write_bytes(_seal_artifact(mp_body, hash_key="report_sha256"))
    paths["wf"].write_bytes(_seal_artifact(wf_body, hash_key="report_sha256"))
    paths["ra"].write_bytes(_seal_artifact(ra_body, hash_key="report_sha256"))
    paths["lc"].write_bytes(_seal_artifact(lc_body, hash_key="report_sha256"))
    paths["ca"].write_bytes(_seal_artifact(ca_body, hash_key="report_sha256"))
    paths["cc"].write_bytes(_seal_artifact(cc_body, hash_key="report_sha256"))

    monkeypatch.setattr(
        radar_cli,
        "_run_rust_and_executor_engine",
        lambda **_kw: {"cycles_evaluated": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_evm_sync_and_liquidation_engine",
        lambda **_kw: {"sync_events_applied": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_cross_venue_and_aleph_engine",
        lambda **_kw: {
            "aleph_shm_v12": {"file_sha256": sha256_hex(b"stub-shm")},
            "execution_eligible": False,
        },
    )

    out_dir = tmp_path / "radar-wave39-6kernel"
    assert (
        radar_cli.main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_dir),
                "--now-ms",
                str(NOW_MS),
                "--reth-dashboard-json",
                str(paths["dash"]),
                "--reth-direct-replay-json",
                str(paths["direct"]),
                "--reth-split-backtest-json",
                str(paths["split"]),
                "--reth-minipool-oracle-json",
                str(paths["mp"]),
                "--reth-wsteth-forward-json",
                str(paths["wf"]),
                "--reth-route-arbiter-json",
                str(paths["ra"]),
                "--opportunity-lifecycle-json",
                str(paths["lc"]),
                "--reth-campaign-attribution-json",
                str(paths["ca"]),
                "--reth-campaign-closeout-json",
                str(paths["cc"]),
            ]
        )
        == 0
    )

    with _radar_client(tmp_path, out_dir) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200
        summary = client.get("/api/v1/radar/summary").json()
        engines_body = client.get("/api/v1/radar/engines").json()
        reth_resp = client.get("/api/v1/radar/reth-burn")
        reth_body = reth_resp.json()

        for container in (summary, engines_body["engines"], reth_body):
            rp = container["reth_route_arbiter"]["rust_parity"]
            assert rp["all_matched"] is True
            assert rp["total_mismatches"] == 0
            assert {"direct", "two_hop", "arbiter", "joint_block", "joint_verdict"}.issubset(rp)
            jv = rp["joint_verdict"]
            assert jv["mode"] == "shadow"
            assert jv["blocks_compared"] == 25
            assert jv["blocks_all_exact"] == 25
            assert jv["total_stress_verdicts_compared"] == 100
            assert jv["total_crossovers_compared"] == 75
            assert jv["median_rust_us"] == 92
            assert jv["all_exact_matched"] is True
            assert jv["execution_eligible"] is False
            assert jv["release_permitted"] is False
            assert jv["promotion_evaluated"] is False
            assert jv["counts_toward_direct_5bps_gate"] is False
            assert (
                container["opportunity_lifecycle"]["rust_parity"]["exact_model_sha256_matched"]
                is True
            )

        etag = reth_resp.headers["etag"]
        assert (
            client.get("/api/v1/radar/reth-burn", headers={"If-None-Match": etag}).status_code
            == 304
        )


def _corrupt_wave39_joint_verdict_cases() -> dict[str, dict[str, Any]]:
    ra_base = {
        **_valid_reth_route_arbiter(joint=True),
        "rust_parity": _valid_penta_rust_parity(blocks=45, joint_verdict_divergent=False),
    }
    ra_div = {
        **_valid_reth_route_arbiter(joint=True),
        "rust_parity": _valid_penta_rust_parity(blocks=45, joint_verdict_divergent=True),
    }
    return {
        "jv_bad_mode": _patch_wave_section(
            ra_base, {"rust_parity": {"joint_verdict": {"mode": "live"}}}
        ),
        "jv_execution_eligible_true": _patch_wave_section(
            ra_base, {"rust_parity": {"joint_verdict": {"execution_eligible": True}}}
        ),
        "jv_release_permitted_true": _patch_wave_section(
            ra_base, {"rust_parity": {"joint_verdict": {"release_permitted": True}}}
        ),
        "jv_gate_true": _patch_wave_section(
            ra_base, {"rust_parity": {"joint_verdict": {"counts_toward_direct_5bps_gate": True}}}
        ),
        "jv_float_us": _patch_wave_section(
            ra_base, {"rust_parity": {"joint_verdict": {"median_rust_us": 92.5}}}
        ),
        "jv_bool_stress_verdicts": _patch_wave_section(
            ra_base,
            {"rust_parity": {"joint_verdict": {"total_stress_verdicts_compared": True}}},
        ),
        "jv_blocks_exceed_evaluated": _patch_wave_section(
            ra_base,
            {"rust_parity": {"joint_verdict": {"blocks_compared": 46, "blocks_all_exact": 46}}},
        ),
        "jv_blocks_mismatched_conflict": _patch_wave_section(
            ra_base, {"rust_parity": {"joint_verdict": {"blocks_mismatched": 1}}}
        ),
        "jv_mismatches_below_blocks_mismatched": _patch_wave_section(
            ra_div,
            {
                "rust_parity": {
                    "joint_verdict": {
                        "blocks_all_exact": 43,
                        "blocks_mismatched": 2,
                        "total_mismatches": 1,
                    },
                    "total_mismatches": 1,
                }
            },
        ),
        "jv_all_exact_matched_lies": _patch_wave_section(
            ra_div, {"rust_parity": {"joint_verdict": {"all_exact_matched": True}}}
        ),
        "jv_median_gt_total_us": _patch_wave_section(
            ra_base, {"rust_parity": {"joint_verdict": {"median_rust_us": 50_000}}}
        ),
        "jv_speedup_zero_den": _patch_wave_section(
            ra_base,
            {
                "rust_parity": {
                    "joint_verdict": {"speedup_ratio": {"numerator": 3_575, "denominator": 0}}
                }
            },
        ),
        "jv_speedup_null_with_pos_rust_us": _patch_wave_section(
            ra_base, {"rust_parity": {"joint_verdict": {"speedup_ratio": None}}}
        ),
        "aggregate_ignores_jv_mismatch": _patch_wave_section(
            ra_div, {"rust_parity": {"total_mismatches": 0}}
        ),
        "aggregate_ignores_jv_all_matched": _patch_wave_section(
            ra_div, {"rust_parity": {"all_matched": True}}
        ),
        "all_five_engines_null": _patch_wave_section(
            ra_base,
            {
                "rust_parity": {
                    "direct": None,
                    "two_hop": None,
                    "arbiter": None,
                    "joint_block": None,
                    "joint_verdict": None,
                }
            },
        ),
    }


WAVE39_JOINT_VERDICT_CORRUPT_CASES = _corrupt_wave39_joint_verdict_cases()


@pytest.mark.parametrize("case", sorted(WAVE39_JOINT_VERDICT_CORRUPT_CASES))
def test_wave39_joint_verdict_corrupt_sections_fail_closed_across_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_route_arbiter"] = WAVE39_JOINT_VERDICT_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-jv-rp-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _valid_size_sweep_rust_parity(
    *,
    blocks: int = 45,
    divergent: bool = False,
    median_rust_us: int = 138,
    sizes_per_block: int = 7,
) -> dict[str, Any]:
    mismatched = 1 if divergent else 0
    total_mm = 2 if divergent else 0
    median_py = 9_660
    total_py = median_py * blocks
    total_rust = median_rust_us * blocks
    inv_wins = blocks // 3
    dir_wins = blocks // 3
    wst_wins = blocks - inv_wins - dir_wins
    frac = Fraction(total_py, total_rust)
    return {
        "mode": "shadow",
        "blocks_compared": blocks,
        "blocks_all_exact": blocks - mismatched,
        "blocks_mismatched": mismatched,
        "total_sizes_compared": blocks * sizes_per_block,
        "total_mismatches": total_mm,
        "all_exact_matched": not divergent,
        "optimal_route_win_counts": {
            "direct_single": dir_wins,
            "direct_split": 0,
            "light_inventory": inv_wins,
            "none": 0,
            "wsteth_two_hop": wst_wins,
        },
        "optimal_size_beats_fixed_probe_blocks": min(blocks, 11),
        "eip4895_predicted_sizes_injected": 4,
        "median_rust_us": median_rust_us,
        "median_python_us": median_py,
        "total_rust_us": total_rust,
        "total_python_us": total_py,
        "speedup_ratio": {"numerator": frac.numerator, "denominator": frac.denominator},
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _valid_hexa_rust_parity(
    *,
    blocks: int = 45,
    size_sweep_divergent: bool = False,
    median_rust_us: int = 138,
) -> dict[str, Any]:
    penta = _valid_penta_rust_parity(blocks=blocks, joint_verdict_divergent=False)
    ss = _valid_size_sweep_rust_parity(
        blocks=blocks, divergent=size_sweep_divergent, median_rust_us=median_rust_us
    )
    return {
        **penta,
        "size_sweep": ss,
        "all_matched": penta["all_matched"] and ss["all_exact_matched"],
        "total_mismatches": penta["total_mismatches"] + ss["total_mismatches"],
    }


def _sample_wave41_hexa_rust_cli_artifacts(
    *,
    solo: bool = False,
    divergent: bool = False,
    in_summary: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    ra_joint, lc_body = _sample_wave39_penta_rust_cli_artifacts(solo=False, divergent=False)
    if solo:
        ra_joint.pop("rust_direct_shadow", None)
        ra_joint.pop("rust_two_hop_shadow", None)
        ra_joint.pop("rust_arbiter_shadow", None)
        ra_joint.pop("rust_joint_block_shadow", None)
        ra_joint.pop("rust_joint_verdict_shadow", None)
    ss = _valid_size_sweep_rust_parity(blocks=25, divergent=divergent)
    if in_summary:
        ra_joint["summary"] = {"rust_size_sweep_shadow": ss}
    else:
        ra_joint["rust_size_sweep_shadow"] = ss
    return ra_joint, lc_body


def test_wave41_seven_kernel_hexa_rust_size_sweep_and_7d_closeout_cli_to_api_e2e(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dash_body, direct_body, split_body = _sample_reth_artifacts()
    mp_body, wf_body, _ = _sample_wave27_30_cli_artifacts()
    ra_body, lc_body = _sample_wave41_hexa_rust_cli_artifacts(solo=False)
    ca_body = _sample_wave35_campaign_attribution_cli_artifact()
    cc_body = _sample_campaign_closeout_cli_artifact(
        runs_completed=84,
        target_runs=84,
        include_wave38_inventory=True,
        inventory_gas=146_900,
        large_volume_ratio=True,
        include_wave41_window=True,
        forward_event_span_seconds=604_800,
    )

    paths = {
        "dash": tmp_path / "w41_dash.json",
        "direct": tmp_path / "w41_direct.json",
        "split": tmp_path / "w41_split.json",
        "mp": tmp_path / "w41_mp.json",
        "wf": tmp_path / "w41_wf.json",
        "ra": tmp_path / "w41_ra.json",
        "lc": tmp_path / "w41_lc.json",
        "ca": tmp_path / "w41_ca.json",
        "cc": tmp_path / "w41_cc.json",
    }
    paths["dash"].write_bytes(_seal_artifact(dash_body, hash_key="dashboard_sha256"))
    paths["direct"].write_bytes(_seal_artifact(direct_body, hash_key="report_sha256"))
    paths["split"].write_bytes(_seal_artifact(split_body, hash_key="report_sha256"))
    paths["mp"].write_bytes(_seal_artifact(mp_body, hash_key="report_sha256"))
    paths["wf"].write_bytes(_seal_artifact(wf_body, hash_key="report_sha256"))
    paths["ra"].write_bytes(_seal_artifact(ra_body, hash_key="report_sha256"))
    paths["lc"].write_bytes(_seal_artifact(lc_body, hash_key="report_sha256"))
    paths["ca"].write_bytes(_seal_artifact(ca_body, hash_key="report_sha256"))
    paths["cc"].write_bytes(_seal_artifact(cc_body, hash_key="report_sha256"))

    monkeypatch.setattr(
        radar_cli,
        "_run_rust_and_executor_engine",
        lambda **_kw: {"cycles_evaluated": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_evm_sync_and_liquidation_engine",
        lambda **_kw: {"sync_events_applied": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_cross_venue_and_aleph_engine",
        lambda **_kw: {
            "aleph_shm_v12": {"file_sha256": sha256_hex(b"stub-shm")},
            "execution_eligible": False,
        },
    )

    out_dir = tmp_path / "radar-wave41-7kernel"
    assert (
        radar_cli.main(
            [
                "--mode",
                "synthetic",
                "--out",
                str(out_dir),
                "--now-ms",
                str(NOW_MS),
                "--reth-dashboard-json",
                str(paths["dash"]),
                "--reth-direct-replay-json",
                str(paths["direct"]),
                "--reth-split-backtest-json",
                str(paths["split"]),
                "--reth-minipool-oracle-json",
                str(paths["mp"]),
                "--reth-wsteth-forward-json",
                str(paths["wf"]),
                "--reth-route-arbiter-json",
                str(paths["ra"]),
                "--opportunity-lifecycle-json",
                str(paths["lc"]),
                "--reth-campaign-attribution-json",
                str(paths["ca"]),
                "--reth-campaign-closeout-json",
                str(paths["cc"]),
            ]
        )
        == 0
    )

    with _radar_client(tmp_path, out_dir) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200
        summary = client.get("/api/v1/radar/summary").json()
        engines_body = client.get("/api/v1/radar/engines").json()
        reth_resp = client.get("/api/v1/radar/reth-burn")
        reth_body = reth_resp.json()

        for container in (summary, engines_body["engines"], reth_body):
            rp = container["reth_route_arbiter"]["rust_parity"]
            assert rp["all_matched"] is True
            assert rp["total_mismatches"] == 0
            assert {
                "direct",
                "two_hop",
                "arbiter",
                "joint_block",
                "joint_verdict",
                "size_sweep",
            }.issubset(rp)
            ss = rp["size_sweep"]
            assert ss["mode"] == "shadow"
            assert ss["blocks_compared"] == 25
            assert ss["blocks_all_exact"] == 25
            assert ss["total_sizes_compared"] == 175
            assert sum(ss["optimal_route_win_counts"].values()) == 25
            assert ss["optimal_size_beats_fixed_probe_blocks"] == 11
            assert ss["eip4895_predicted_sizes_injected"] == 4
            assert ss["median_rust_us"] == 138
            assert ss["all_exact_matched"] is True
            assert ss["speedup_ratio"] == {"numerator": 70, "denominator": 1}
            assert ss["execution_eligible"] is False
            assert ss["release_permitted"] is False
            assert ss["promotion_evaluated"] is False
            assert ss["counts_toward_direct_5bps_gate"] is False
            assert (
                container["opportunity_lifecycle"]["rust_parity"]["exact_model_sha256_matched"]
                is True
            )
            cp = container["reth_campaign_closeout"]["campaign_progress"]
            assert cp["forward_event_span_seconds"] == 604_800
            assert cp["seven_day_window_satisfied"] is True

        etag = reth_resp.headers["etag"]
        assert (
            client.get("/api/v1/radar/reth-burn", headers={"If-None-Match": etag}).status_code
            == 304
        )


def _corrupt_wave41_size_sweep_cases() -> dict[str, dict[str, Any]]:
    ra_base = {
        **_valid_reth_route_arbiter(joint=True),
        "rust_parity": _valid_hexa_rust_parity(blocks=45, size_sweep_divergent=False),
    }
    ra_div = {
        **_valid_reth_route_arbiter(joint=True),
        "rust_parity": _valid_hexa_rust_parity(blocks=45, size_sweep_divergent=True),
    }
    missing_win_key = copy.deepcopy(ra_base)
    del missing_win_key["rust_parity"]["size_sweep"]["optimal_route_win_counts"]["none"]
    return {
        "ss_bad_mode": _patch_wave_section(
            ra_base, {"rust_parity": {"size_sweep": {"mode": "live"}}}
        ),
        "ss_execution_eligible_true": _patch_wave_section(
            ra_base, {"rust_parity": {"size_sweep": {"execution_eligible": True}}}
        ),
        "ss_release_permitted_true": _patch_wave_section(
            ra_base, {"rust_parity": {"size_sweep": {"release_permitted": True}}}
        ),
        "ss_gate_true": _patch_wave_section(
            ra_base, {"rust_parity": {"size_sweep": {"counts_toward_direct_5bps_gate": True}}}
        ),
        "ss_float_us": _patch_wave_section(
            ra_base, {"rust_parity": {"size_sweep": {"median_rust_us": 138.5}}}
        ),
        "ss_bool_sizes": _patch_wave_section(
            ra_base, {"rust_parity": {"size_sweep": {"total_sizes_compared": True}}}
        ),
        "ss_blocks_exceed_evaluated": _patch_wave_section(
            ra_base,
            {"rust_parity": {"size_sweep": {"blocks_compared": 46, "blocks_all_exact": 46}}},
        ),
        "ss_blocks_mismatched_conflict": _patch_wave_section(
            ra_base, {"rust_parity": {"size_sweep": {"blocks_mismatched": 1}}}
        ),
        "ss_win_counts_sum_mismatch": _patch_wave_section(
            ra_base,
            {"rust_parity": {"size_sweep": {"optimal_route_win_counts": {"none": 1}}}},
        ),
        "ss_win_counts_missing_key": missing_win_key,
        "ss_beats_fixed_exceeds_blocks": _patch_wave_section(
            ra_base,
            {"rust_parity": {"size_sweep": {"optimal_size_beats_fixed_probe_blocks": 46}}},
        ),
        "ss_all_exact_matched_lies": _patch_wave_section(
            ra_div, {"rust_parity": {"size_sweep": {"all_exact_matched": True}}}
        ),
        "ss_speedup_unreduced": _patch_wave_section(
            ra_base,
            {
                "rust_parity": {
                    "size_sweep": {"speedup_ratio": {"numerator": 140, "denominator": 2}}
                }
            },
        ),
        "ss_speedup_wrong_fraction": _patch_wave_section(
            ra_base,
            {"rust_parity": {"size_sweep": {"speedup_ratio": {"numerator": 71, "denominator": 1}}}},
        ),
        "ss_speedup_null_with_pos_rust_us": _patch_wave_section(
            ra_base, {"rust_parity": {"size_sweep": {"speedup_ratio": None}}}
        ),
        "aggregate_ignores_ss_mismatch": _patch_wave_section(
            ra_div, {"rust_parity": {"total_mismatches": 0}}
        ),
        "aggregate_ignores_ss_all_matched": _patch_wave_section(
            ra_div, {"rust_parity": {"all_matched": True}}
        ),
        "all_six_engines_null": _patch_wave_section(
            ra_base,
            {
                "rust_parity": {
                    "direct": None,
                    "two_hop": None,
                    "arbiter": None,
                    "joint_block": None,
                    "joint_verdict": None,
                    "size_sweep": None,
                }
            },
        ),
    }


def _corrupt_wave41_closeout_window_cases() -> dict[str, dict[str, Any]]:
    base = _valid_reth_campaign_closeout(
        runs_completed=84,
        target_runs=84,
        include_wave38_inventory=True,
        include_wave41_window=True,
        forward_event_span_seconds=604_800,
    )
    half_missing_sat = copy.deepcopy(base)
    del half_missing_sat["campaign_progress"]["seven_day_window_satisfied"]
    half_missing_span = copy.deepcopy(base)
    del half_missing_span["campaign_progress"]["forward_event_span_seconds"]
    return {
        "cc_satisfied_lies_false": _patch_wave_section(
            base, {"campaign_progress": {"seven_day_window_satisfied": False}}
        ),
        "cc_satisfied_lies_true_under_7d": _patch_wave_section(
            base, {"campaign_progress": {"forward_event_span_seconds": 604_799}}
        ),
        "cc_satisfied_lies_true_null_span": _patch_wave_section(
            base, {"campaign_progress": {"forward_event_span_seconds": None}}
        ),
        "cc_satisfied_lies_true_with_gap": _patch_wave_section(
            base, {"campaign_progress": {"zero_gap_verified": False}}
        ),
        "cc_float_span": _patch_wave_section(
            base, {"campaign_progress": {"forward_event_span_seconds": 604_800.5}}
        ),
        "cc_bool_span": _patch_wave_section(
            base, {"campaign_progress": {"forward_event_span_seconds": True}}
        ),
        "cc_neg_span": _patch_wave_section(
            base,
            {
                "campaign_progress": {
                    "forward_event_span_seconds": -5,
                    "seven_day_window_satisfied": False,
                }
            },
        ),
        "cc_half_migrated_missing_sat": half_missing_sat,
        "cc_half_migrated_missing_span": half_missing_span,
    }


WAVE41_SIZE_SWEEP_CORRUPT_CASES = _corrupt_wave41_size_sweep_cases()
WAVE41_CLOSEOUT_WINDOW_CORRUPT_CASES = _corrupt_wave41_closeout_window_cases()


@pytest.mark.parametrize("case", sorted(WAVE41_SIZE_SWEEP_CORRUPT_CASES))
def test_wave41_size_sweep_corrupt_sections_fail_closed_across_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_route_arbiter"] = WAVE41_SIZE_SWEEP_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-ss-rp-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


@pytest.mark.parametrize("case", sorted(WAVE41_CLOSEOUT_WINDOW_CORRUPT_CASES))
def test_wave41_closeout_window_corrupt_sections_fail_closed_across_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_campaign_closeout"] = WAVE41_CLOSEOUT_WINDOW_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-w41-cc-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _valid_wave42_capacity_size_sweep_rust_parity(
    *,
    blocks: int = 45,
    capacity_mode: str = "collateral",
    blocks_capacity_exhausted: int = 30,
    blocks_unbounded_would_revert: int = 42,
    capacity_cap_sizes_injected: int = 12,
    total_sizes_filtered_by_capacity: int = 234,
) -> dict[str, Any]:
    ss = _valid_size_sweep_rust_parity(blocks=blocks, divergent=False)
    active = blocks - blocks_capacity_exhausted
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
def test_wave42_capacity_bounded_size_sweep_cli_to_api_all_six_routes_200(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capacity_mode: str,
) -> None:
    dash_body, direct_body, split_body = _sample_reth_artifacts()
    ra_body, lc_body = _sample_wave41_hexa_rust_cli_artifacts(solo=False)
    ra_body["rust_size_sweep_shadow"] = _valid_wave42_capacity_size_sweep_rust_parity(
        blocks=25,
        capacity_mode=capacity_mode,
        blocks_capacity_exhausted=15,
        blocks_unbounded_would_revert=22,
        capacity_cap_sizes_injected=7,
        total_sizes_filtered_by_capacity=120,
    )

    monkeypatch.setattr(
        radar_cli,
        "_run_rust_and_executor_engine",
        lambda **_kw: {"cycles_evaluated": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_evm_sync_and_liquidation_engine",
        lambda **_kw: {"sync_events_applied": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_cross_venue_and_aleph_engine",
        lambda **_kw: {
            "aleph_shm_v12": {"file_sha256": sha256_hex(b"stub-shm")},
            "execution_eligible": False,
        },
    )

    dash_p = tmp_path / f"w42_{capacity_mode}_dash.json"
    direct_p = tmp_path / f"w42_{capacity_mode}_direct.json"
    split_p = tmp_path / f"w42_{capacity_mode}_split.json"
    ra_p = tmp_path / f"w42_{capacity_mode}_ra.json"
    lc_p = tmp_path / f"w42_{capacity_mode}_lc.json"
    dash_p.write_bytes(_seal_artifact(dash_body, hash_key="dashboard_sha256"))
    direct_p.write_bytes(_seal_artifact(direct_body, hash_key="report_sha256"))
    split_p.write_bytes(_seal_artifact(split_body, hash_key="report_sha256"))
    ra_p.write_bytes(_seal_artifact(ra_body, hash_key="report_sha256"))
    lc_p.write_bytes(_seal_artifact(lc_body, hash_key="report_sha256"))

    run_dir = tmp_path / f"radar_w42_api_{capacity_mode}"
    rc = radar_cli.main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(run_dir),
            "--now-ms",
            str(NOW_MS),
            "--reth-dashboard-json",
            str(dash_p),
            "--reth-direct-replay-json",
            str(direct_p),
            "--reth-split-backtest-json",
            str(split_p),
            "--reth-route-arbiter-json",
            str(ra_p),
            "--opportunity-lifecycle-json",
            str(lc_p),
        ]
    )
    assert rc == 0

    with _radar_client(tmp_path, run_dir) as client:
        responses = {route: client.get(route) for route in RADAR_ROUTES}
        for route, resp in responses.items():
            assert resp.status_code == 200, f"{route} failed: {resp.text}"
        summary_data = responses["/api/v1/radar/summary"].json()
        engines_data = responses["/api/v1/radar/engines"].json()
        reth_data = responses["/api/v1/radar/reth-burn"].json()
        for container in (summary_data, engines_data["engines"], reth_data):
            ss = container["reth_route_arbiter"]["rust_parity"]["size_sweep"]
            assert ss["capacity_mode"] == capacity_mode
            assert ss["blocks_capacity_exhausted"] == 15
            assert ss["blocks_unbounded_would_revert"] == 22
            assert ss["capacity_cap_sizes_injected"] == 7
            assert ss["total_sizes_filtered_by_capacity"] == 120
            assert ss["execution_eligible"] is False
            assert ss["release_permitted"] is False
            assert ss["promotion_evaluated"] is False
            assert ss["counts_toward_direct_5bps_gate"] is False
        etag = responses["/api/v1/radar/reth-burn"].headers["etag"]
        assert (
            client.get("/api/v1/radar/reth-burn", headers={"If-None-Match": etag}).status_code
            == 304
        )


def _corrupt_wave42_capacity_size_sweep_cases() -> dict[str, dict[str, Any]]:
    ss_base = _valid_wave42_capacity_size_sweep_rust_parity(blocks=45)
    penta = _valid_penta_rust_parity(blocks=45, joint_verdict_divergent=False)
    ra_base = {
        **_valid_reth_route_arbiter(joint=True),
        "rust_parity": {
            **penta,
            "size_sweep": ss_base,
            "all_matched": True,
            "total_mismatches": 0,
        },
    }
    missing_mode = copy.deepcopy(ra_base)
    del missing_mode["rust_parity"]["size_sweep"]["capacity_mode"]
    missing_filtered = copy.deepcopy(ra_base)
    del missing_filtered["rust_parity"]["size_sweep"]["total_sizes_filtered_by_capacity"]
    return {
        "cap_bad_mode_unbounded": _patch_wave_section(
            ra_base, {"rust_parity": {"size_sweep": {"capacity_mode": "unbounded"}}}
        ),
        "cap_bad_mode_live": _patch_wave_section(
            ra_base, {"rust_parity": {"size_sweep": {"capacity_mode": "live"}}}
        ),
        "cap_partial_missing_mode": missing_mode,
        "cap_partial_missing_filtered": missing_filtered,
        "cap_float_filtered": _patch_wave_section(
            ra_base, {"rust_parity": {"size_sweep": {"total_sizes_filtered_by_capacity": 234.5}}}
        ),
        "cap_bool_exhausted": _patch_wave_section(
            ra_base, {"rust_parity": {"size_sweep": {"blocks_capacity_exhausted": True}}}
        ),
        "cap_exhausted_exceeds_blocks": _patch_wave_section(
            ra_base, {"rust_parity": {"size_sweep": {"blocks_capacity_exhausted": 46}}}
        ),
        "cap_exhausted_exceeds_reverts": _patch_wave_section(
            ra_base, {"rust_parity": {"size_sweep": {"blocks_unbounded_would_revert": 29}}}
        ),
        "cap_exhausted_exceeds_none": _patch_wave_section(
            ra_base,
            {
                "rust_parity": {
                    "size_sweep": {
                        "optimal_route_win_counts": {
                            "direct_single": 8,
                            "direct_split": 0,
                            "light_inventory": 0,
                            "none": 29,
                            "wsteth_two_hop": 8,
                        }
                    }
                }
            },
        ),
        "cap_reverts_exceeds_blocks": _patch_wave_section(
            ra_base, {"rust_parity": {"size_sweep": {"blocks_unbounded_would_revert": 46}}}
        ),
        "cap_qcap_exceeds_blocks": _patch_wave_section(
            ra_base, {"rust_parity": {"size_sweep": {"capacity_cap_sizes_injected": 46}}}
        ),
        "cap_filtered_exceeds_sizes": _patch_wave_section(
            ra_base, {"rust_parity": {"size_sweep": {"total_sizes_filtered_by_capacity": 316}}}
        ),
        "cap_filtered_below_reverts": _patch_wave_section(
            ra_base, {"rust_parity": {"size_sweep": {"total_sizes_filtered_by_capacity": 41}}}
        ),
    }


WAVE42_CAPACITY_SIZE_SWEEP_CORRUPT_CASES = _corrupt_wave42_capacity_size_sweep_cases()


@pytest.mark.parametrize("case", sorted(WAVE42_CAPACITY_SIZE_SWEEP_CORRUPT_CASES))
def test_wave42_capacity_size_sweep_corrupt_sections_fail_closed_across_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_route_arbiter"] = WAVE42_CAPACITY_SIZE_SWEEP_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-w42-cap-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _sample_wave43_inflow_backtest_cli_artifact() -> dict[str, Any]:
    """Build an unsealed Wave 43 oasis.reth-inflow-event-backtest.v1 CLI payload."""
    caveat = (
        "Counterfactual gas-cost comparison assuming identical route, swap execution, and "
        "bundled minipool inflow state; not an executable profit guarantee and confers zero "
        "trading authority."
    )
    panel_sha = "1" * 64
    return {
        "schema": "oasis.reth-inflow-event-backtest.v1",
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
            "counterfactual_caveat": caveat,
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
            "disclaimer": caveat,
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


def _valid_reth_inflow_backtest() -> dict[str, Any]:
    raw = _sample_wave43_inflow_backtest_cli_artifact()
    sealed = json.loads(_seal_artifact(raw, hash_key="report_sha256"))
    return {
        "available": True,
        "schema": sealed["schema"],
        "report_sha256": sealed["report_sha256"],
        "chain_id": sealed["chain_id"],
        "requests_used": sealed["requests_used"],
        "from_block": sealed["from_block"],
        "to_block": sealed["to_block"],
        "block_span": sealed["block_span"],
        "panel_sha256": sealed["panel_sha256"],
        "gas_model": sealed["gas_model"],
        "inflow_dominance": sealed["inflow_dominance"],
        "inflow_buckets": sealed["inflow_buckets"],
        "burn_clustering": sealed["burn_clustering"],
        "counterfactual_packed_gas_edge": sealed["counterfactual_packed_gas_edge"],
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def test_wave43_inflow_backtest_cli_to_api_all_six_routes_200(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ib_body = _sample_wave43_inflow_backtest_cli_artifact()
    ib_bytes = _seal_artifact(ib_body, hash_key="report_sha256")
    ib_sha = json.loads(ib_bytes)["report_sha256"]

    monkeypatch.setattr(
        radar_cli,
        "_run_rust_and_executor_engine",
        lambda **_kw: {"cycles_evaluated": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_evm_sync_and_liquidation_engine",
        lambda **_kw: {"sync_events_applied": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_cross_venue_and_aleph_engine",
        lambda **_kw: {
            "aleph_shm_v12": {"file_sha256": sha256_hex(b"stub-shm")},
            "execution_eligible": False,
        },
    )

    ib_p = tmp_path / "w43_inflow_backtest.json"
    ib_p.write_bytes(ib_bytes)

    run_dir = tmp_path / "radar_w43_inflow_api"
    rc = radar_cli.main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(run_dir),
            "--now-ms",
            str(NOW_MS),
            "--reth-inflow-backtest-json",
            str(ib_p),
        ]
    )
    assert rc == 0

    manifest = json.loads((run_dir / "evidence_manifest.json").read_bytes())
    assert manifest["reth_inflow_backtest_sha256"] == ib_sha

    with _radar_client(tmp_path, run_dir) as client:
        responses = {route: client.get(route) for route in RADAR_ROUTES}
        for route, resp in responses.items():
            assert resp.status_code == 200, f"{route} failed: {resp.text}"
        summary_data = responses["/api/v1/radar/summary"].json()
        engines_data = responses["/api/v1/radar/engines"].json()
        reth_data = responses["/api/v1/radar/reth-burn"].json()
        for container in (summary_data, engines_data["engines"], reth_data):
            ib = container["reth_inflow_backtest"]
            assert ib["available"] is True
            assert ib["report_sha256"] == ib_sha
            assert ib["inflow_dominance"]["bundled_minipool_share_bps"] == 8_500
            assert ib["inflow_dominance"]["packed_0d_1d_2d_coverage_bps"] == 9_000
            assert ib["inflow_dominance"]["dominant_minipool_bucket"] == "1d"
            assert (
                ib["counterfactual_packed_gas_edge"]["0d_to_2d_total"]["gas_beats_observed_count"]
                == 80
            )
            assert ib["execution_eligible"] is False
            assert ib["release_permitted"] is False
            assert ib["promotion_evaluated"] is False
            assert ib["counts_toward_direct_5bps_gate"] is False
        etag = responses["/api/v1/radar/reth-burn"].headers["etag"]
        assert (
            client.get("/api/v1/radar/reth-burn", headers={"If-None-Match": etag}).status_code
            == 304
        )


def _corrupt_wave43_inflow_backtest_cases() -> dict[str, dict[str, Any]]:
    base = _valid_reth_inflow_backtest()
    cases: dict[str, dict[str, Any]] = {}

    def _mut(name: str, fn: Any) -> None:
        c = copy.deepcopy(base)
        fn(c)
        cases[name] = c

    _mut("bad_schema", lambda c: c.update({"schema": "oasis.reth-inflow-event-backtest.v99"}))
    _mut("unlock_execution_eligible", lambda c: c.update({"execution_eligible": True}))
    _mut("unlock_direct_gate", lambda c: c.update({"counts_toward_direct_5bps_gate": True}))
    _mut("float_gas", lambda c: c["gas_model"].update({"inventory_0d_gas": 147395.5}))
    _mut("bool_count", lambda c: c["inflow_buckets"]["0d"].update({"receipts_count": True}))
    _mut("bad_bucket_sum", lambda c: c["inflow_dominance"].update({"total_receipts": 101}))
    _mut(
        "bad_bundled_share",
        lambda c: c["inflow_dominance"].update({"bundled_minipool_share_bps": 8_501}),
    )
    _mut(
        "bad_cov_012",
        lambda c: c["inflow_dominance"].update({"packed_0d_1d_2d_coverage_receipts": 89}),
    )
    _mut(
        "bad_dominant_bucket",
        lambda c: c["inflow_dominance"].update({"dominant_minipool_bucket": "0d"}),
    )
    _mut(
        "bad_clustering_rate",
        lambda c: c["burn_clustering"].update({"burns_per_1000_blocks_bps": 1}),
    )
    _mut(
        "cf_not_counterfactual",
        lambda c: c["counterfactual_packed_gas_edge"].update({"is_counterfactual": False}),
    )
    _mut(
        "cf_profit_guarantee",
        lambda c: c["counterfactual_packed_gas_edge"].update({"executable_profit_guarantee": True}),
    )
    _mut(
        "cf_elevated_exceeds_bf",
        lambda c: c["counterfactual_packed_gas_edge"]["by_bucket"]["0d"].update(
            {"elevated_base_fee_ge_0_3_gwei_savings_wei": "100000000000001"}
        ),
    )
    _mut(
        "cf_total_mismatch",
        lambda c: c["counterfactual_packed_gas_edge"]["0d_to_2d_total"].update(
            {"total_base_fee_savings_wei": "0"}
        ),
    )
    return cases


WAVE43_INFLOW_BACKTEST_CORRUPT_CASES = _corrupt_wave43_inflow_backtest_cases()


@pytest.mark.parametrize("case", sorted(WAVE43_INFLOW_BACKTEST_CORRUPT_CASES))
def test_wave43_inflow_backtest_corrupt_sections_fail_closed_across_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_inflow_backtest"] = WAVE43_INFLOW_BACKTEST_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-w43-ib-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def test_wave43_inflow_backtest_manifest_digest_mismatch_fails_closed(tmp_path: Path) -> None:
    report = _v2_report()
    report["reth_inflow_backtest"] = _valid_reth_inflow_backtest()
    run_dir, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w43-ib-manifest",
        report,
        manifest_overrides={"reth_inflow_backtest_sha256": "0" * 64},
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _sample_wave44_deposit_probe_cli_artifact() -> dict[str, Any]:
    """Build an unsealed Wave 44 oasis.reth-deposit-pool-inflow-probe.v1 CLI payload."""
    wad = 10**18
    coll = 12 * wad
    rate = 1_125_000_000_000_000_000
    burnable = (coll * wad) // rate
    evidence = [
        {
            "id": i,
            "stage": "probe",
            "method": "eth_call",
            "status_code": 200,
            "request_sha256": sha256_hex(f"w44-req-{i}".encode()),
            "response_sha256": sha256_hex(f"w44-resp-{i}".encode()),
        }
        for i in range(1, 11)
    ]
    return {
        "schema": "oasis.reth-deposit-pool-inflow-probe.v1",
        "provenance": {
            "chain_id": 1,
            "rpc_url_redacted": "https://ethereum-rpc.publicnode.com",
            "rocket_storage_address": "0x1d8f8f00cfa6758d7be78336684788fb0ee0fa46",
            "deposit_pool_address": "0xce15294273cfb9d9b628f4d61636623decdf4fdc",
            "reth_address": "0xae78736cd615f374d3085123a210448e74fc6393",
            "from_block": 22_000_901,
            "to_block": 22_001_000,
            "to_block_hash": "0x" + sha256_hex(b"w44-blk-22001000"),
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
        "evidence": evidence,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _valid_reth_deposit_probe() -> dict[str, Any]:
    """Build a valid normalized radar_report.json reth_deposit_probe section."""
    sealed = json.loads(
        _seal_artifact(_sample_wave44_deposit_probe_cli_artifact(), hash_key="report_sha256")
    )
    return {
        "available": True,
        "schema": sealed["schema"],
        "report_sha256": sealed["report_sha256"],
        "provenance": sealed["provenance"],
        "current_state": sealed["current_state"],
        "deposit_summary": sealed["deposit_summary"],
        "capture_lag_summary": sealed["capture_lag_summary"],
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def test_wave44_deposit_probe_cli_to_api_all_six_routes_200(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dp_body = _sample_wave44_deposit_probe_cli_artifact()
    dp_bytes = _seal_artifact(dp_body, hash_key="report_sha256")
    dp_sha = json.loads(dp_bytes)["report_sha256"]

    monkeypatch.setattr(
        radar_cli,
        "_run_rust_and_executor_engine",
        lambda **_kw: {"cycles_evaluated": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_evm_sync_and_liquidation_engine",
        lambda **_kw: {"sync_events_applied": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_cross_venue_and_aleph_engine",
        lambda **_kw: {
            "aleph_shm_v12": {"file_sha256": sha256_hex(b"stub-shm")},
            "execution_eligible": False,
        },
    )

    dp_p = tmp_path / "w44_deposit_probe.json"
    dp_p.write_bytes(dp_bytes)

    run_dir = tmp_path / "radar_w44_dp_api"
    rc = radar_cli.main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(run_dir),
            "--now-ms",
            str(NOW_MS),
            "--reth-deposit-probe-json",
            str(dp_p),
        ]
    )
    assert rc == 0

    manifest = json.loads((run_dir / "evidence_manifest.json").read_bytes())
    assert manifest["reth_deposit_probe_sha256"] == dp_sha

    with _radar_client(tmp_path, run_dir) as client:
        responses = {route: client.get(route) for route in RADAR_ROUTES}
        for route, resp in responses.items():
            assert resp.status_code == 200, f"{route} failed: {resp.text}"
        summary_data = responses["/api/v1/radar/summary"].json()
        engines_data = responses["/api/v1/radar/engines"].json()
        reth_data = responses["/api/v1/radar/reth-burn"].json()
        for container in (summary_data, engines_data["engines"], reth_data):
            dp = container["reth_deposit_probe"]
            assert dp["available"] is True
            assert dp["report_sha256"] == dp_sha
            assert (
                dp["provenance"]["deposit_pool_address"]
                == "0xce15294273cfb9d9b628f4d61636623decdf4fdc"
            )
            assert dp["deposit_summary"]["total_deposits"] == 4
            assert dp["deposit_summary"]["whale_deposits_ge_threshold"] == 3
            assert dp["capture_lag_summary"]["same_block_backrun_share_bps"] == 2_500
            assert dp["capture_lag_summary"]["within_1_block_capture_share_bps"] == 5_000
            assert dp["execution_eligible"] is False
            assert dp["release_permitted"] is False
            assert dp["promotion_evaluated"] is False
            assert dp["counts_toward_direct_5bps_gate"] is False
        etag = responses["/api/v1/radar/reth-burn"].headers["etag"]
        assert (
            client.get("/api/v1/radar/reth-burn", headers={"If-None-Match": etag}).status_code
            == 304
        )


def _corrupt_wave44_deposit_probe_cases() -> dict[str, dict[str, Any]]:
    base = _valid_reth_deposit_probe()
    cases: dict[str, dict[str, Any]] = {}

    def _mut(name: str, fn: Any) -> None:
        c = copy.deepcopy(base)
        fn(c)
        cases[name] = c

    _mut("bad_schema", lambda c: c.update({"schema": "oasis.reth-deposit-pool-inflow-probe.v99"}))
    _mut("unlock_execution_eligible", lambda c: c.update({"execution_eligible": True}))
    _mut("unlock_direct_gate", lambda c: c.update({"counts_toward_direct_5bps_gate": True}))
    _mut("float_requests", lambda c: c["provenance"].update({"requests_used": 10.5}))
    _mut("bool_count", lambda c: c["deposit_summary"].update({"total_deposits": True}))
    _mut(
        "zero_deposit_pool",
        lambda c: c["provenance"].update(
            {"deposit_pool_address": "0x0000000000000000000000000000000000000000"}
        ),
    )
    _mut("nonzero_rpc_cost", lambda c: c["provenance"].update({"rpc_cost_usd_micros": 1}))
    _mut(
        "bad_max_burnable",
        lambda c: c["current_state"].update({"max_burnable_reth_wei": "0"}),
    )
    _mut("h0_gt_w1", lambda c: c["capture_lag_summary"].update({"paired_same_block_h0": 3}))
    _mut("w1_gt_w5", lambda c: c["capture_lag_summary"].update({"paired_within_1_block": 4}))
    _mut("w5_gt_paired", lambda c: c["capture_lag_summary"].update({"paired_within_5_blocks": 4}))
    _mut(
        "paired_plus_unpaired_ne_total",
        lambda c: c["capture_lag_summary"].update({"unpaired_beyond_horizon": 2}),
    )
    _mut(
        "whale_gt_total",
        lambda c: c["deposit_summary"].update({"whale_deposits_ge_threshold": 5}),
    )
    _mut(
        "bad_share_bps",
        lambda c: c["capture_lag_summary"].update({"same_block_backrun_share_bps": 2_501}),
    )
    _mut(
        "bad_lag_stats_n",
        lambda c: c["capture_lag_summary"]["lag_blocks_stats"].update({"n": 2}),
    )
    _mut(
        "conflicting_unavailable",
        lambda c: c.update({"available": False}),
    )
    return cases


WAVE44_DEPOSIT_PROBE_CORRUPT_CASES = _corrupt_wave44_deposit_probe_cases()


@pytest.mark.parametrize("case", sorted(WAVE44_DEPOSIT_PROBE_CORRUPT_CASES))
def test_wave44_deposit_probe_corrupt_sections_fail_closed_across_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_deposit_probe"] = WAVE44_DEPOSIT_PROBE_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-w44-dp-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def test_wave44_deposit_probe_manifest_digest_mismatch_fails_closed(tmp_path: Path) -> None:
    report = _v2_report()
    report["reth_deposit_probe"] = _valid_reth_deposit_probe()
    run_dir, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w44-dp-manifest",
        report,
        manifest_overrides={"reth_deposit_probe_sha256": "0" * 64},
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _sample_wave45_minipool_scan_cli_artifact() -> dict[str, Any]:
    """Build an unsealed Wave 45 oasis.reth-active-minipool-scan.v1 CLI payload."""
    wad = 10**18
    coll = 12 * wad
    rate = 1_125_000_000_000_000_000
    existing_burnable = (coll * wad) // rate
    base_fee = 200_000_000
    evidence = [
        {
            "id": i,
            "stage": "scan",
            "method": "eth_call",
            "status_code": 200,
            "request_sha256": sha256_hex(f"w45-api-req-{i}".encode()),
            "response_sha256": sha256_hex(f"w45-api-resp-{i}".encode()),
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
    top8_reth = (tot_proto * wad) // rate
    min_share = 51_481 * base_fee * 100
    return {
        "schema": "oasis.reth-active-minipool-scan.v1",
        "provenance": {
            "chain_id": 1,
            "rpc_url_redacted": "https://ethereum-rpc.publicnode.com",
            "rocket_storage_address": "0x1d8f8f00cfa6758d7be78336684788fb0ee0fa46",
            "minipool_manager_address": "0x6293b8abc1f36afb22406be5f96d893072a8cf3a",
            "deposit_pool_address": "0xce15294273cfb9d9b628f4d61636623decdf4fdc",
            "reth_address": "0xae78736cd615f374d3085123a210448e74fc6393",
            "multicall3_address": "0xca11bde05977b3631167028862be2a173976ca11",
            "block_number": 26_742_100,
            "block_hash": "0x" + sha256_hex(b"w45-api-blk-26742100"),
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


def _valid_reth_minipool_scan() -> dict[str, Any]:
    """Build a valid normalized radar_report.json reth_minipool_scan section."""
    sealed = json.loads(
        _seal_artifact(_sample_wave45_minipool_scan_cli_artifact(), hash_key="report_sha256")
    )
    return {
        "available": True,
        "schema": sealed["schema"],
        "report_sha256": sealed["report_sha256"],
        "provenance": sealed["provenance"],
        "network_state": sealed["network_state"],
        "scan_summary": sealed["scan_summary"],
        "top_candidates": sealed["top_candidates"],
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _valid_wave45_dual_tier_inflow_backtest() -> dict[str, Any]:
    """Build a Wave 45 12-key dual-tier gas_model reth_inflow_backtest section."""
    ib = copy.deepcopy(_valid_reth_inflow_backtest())
    ib["gas_model"]["minipool_gas_increment"] = 51_481
    ib["gas_model"]["minipool_gas_increment_source"] = "pbs_drill"
    ib["gas_model"]["additional_minipool_gas_increment"] = 44_932
    ib["gas_model"]["additional_minipool_gas_increment_source"] = "pbs_drill"
    return ib


def test_wave45_dual_tier_inflow_backtest_api_happy_and_half_key_503(tmp_path: Path) -> None:
    report = _v2_report()
    report["reth_inflow_backtest"] = _valid_wave45_dual_tier_inflow_backtest()
    run_dir, _ = _write_radar_bundle(tmp_path / "radar-w45-dual-ib", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 200
        gm = client.get("/api/v1/radar/reth-burn").json()["reth_inflow_backtest"]["gas_model"]
        assert gm["minipool_gas_increment"] == 51_481
        assert gm["minipool_gas_increment_source"] == "pbs_drill"
        assert gm["additional_minipool_gas_increment"] == 44_932
        assert gm["additional_minipool_gas_increment_source"] == "pbs_drill"

    # Half-key or invalid dual-tier source must fail closed across all 6 routes with HTTP 503.
    bad_cases: tuple[tuple[str, Callable[[dict[str, Any]], Any]], ...] = (
        ("missing_add_src", lambda g: g.pop("additional_minipool_gas_increment_source")),
        ("missing_add_inc", lambda g: g.pop("additional_minipool_gas_increment")),
        ("bad_add_src", lambda g: g.update({"additional_minipool_gas_increment_source": "x"})),
        ("float_add_inc", lambda g: g.update({"additional_minipool_gas_increment": 44932.5})),
    )
    for case, fn in bad_cases:
        bad_report = _v2_report()
        bad_ib = _valid_wave45_dual_tier_inflow_backtest()
        fn(bad_ib["gas_model"])
        bad_report["reth_inflow_backtest"] = bad_ib
        bad_dir, _ = _write_radar_bundle(tmp_path / f"radar-w45-bad-ib-{case}", bad_report)
        with _radar_client(tmp_path, bad_dir) as client:
            for route in RADAR_ROUTES:
                resp = client.get(route)
                assert resp.status_code == 503
                assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def test_wave45_minipool_scan_cli_to_api_all_six_routes_200(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ms_body = _sample_wave45_minipool_scan_cli_artifact()
    ms_bytes = _seal_artifact(ms_body, hash_key="report_sha256")
    ms_sha = json.loads(ms_bytes)["report_sha256"]

    monkeypatch.setattr(
        radar_cli,
        "_run_rust_and_executor_engine",
        lambda **_kw: {"cycles_evaluated": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_evm_sync_and_liquidation_engine",
        lambda **_kw: {"sync_events_applied": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_cross_venue_and_aleph_engine",
        lambda **_kw: {
            "aleph_shm_v12": {"file_sha256": sha256_hex(b"stub-shm")},
            "execution_eligible": False,
        },
    )

    ms_p = tmp_path / "w45_minipool_scan.json"
    ms_p.write_bytes(ms_bytes)

    run_dir = tmp_path / "radar_w45_ms_api"
    rc = radar_cli.main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(run_dir),
            "--now-ms",
            str(NOW_MS),
            "--reth-minipool-scan-json",
            str(ms_p),
        ]
    )
    assert rc == 0

    manifest = json.loads((run_dir / "evidence_manifest.json").read_bytes())
    assert manifest["reth_minipool_scan_sha256"] == ms_sha

    with _radar_client(tmp_path, run_dir) as client:
        responses = {route: client.get(route) for route in RADAR_ROUTES}
        for route, resp in responses.items():
            assert resp.status_code == 200, f"{route} failed: {resp.text}"
        summary_data = responses["/api/v1/radar/summary"].json()
        engines_data = responses["/api/v1/radar/engines"].json()
        reth_data = responses["/api/v1/radar/reth-burn"].json()
        for container in (summary_data, engines_data["engines"], reth_data):
            ms = container["reth_minipool_scan"]
            assert ms["available"] is True
            assert ms["report_sha256"] == ms_sha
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
        etag = responses["/api/v1/radar/reth-burn"].headers["etag"]
        assert (
            client.get("/api/v1/radar/reth-burn", headers={"If-None-Match": etag}).status_code
            == 304
        )


def _corrupt_wave45_minipool_scan_cases() -> dict[str, dict[str, Any]]:
    base = _valid_reth_minipool_scan()
    cases: dict[str, dict[str, Any]] = {}

    def _mut(name: str, fn: Any) -> None:
        c = copy.deepcopy(base)
        fn(c)
        cases[name] = c

    _mut("bad_schema", lambda c: c.update({"schema": "oasis.reth-active-minipool-scan.v99"}))
    _mut("unlock_execution_eligible", lambda c: c.update({"execution_eligible": True}))
    _mut("unlock_direct_gate", lambda c: c.update({"counts_toward_direct_5bps_gate": True}))
    _mut("float_requests", lambda c: c["provenance"].update({"requests_used": 8.5}))
    _mut("bool_sampled", lambda c: c["scan_summary"].update({"minipools_sampled": True}))
    _mut(
        "zero_manager",
        lambda c: c["provenance"].update(
            {"minipool_manager_address": "0x0000000000000000000000000000000000000000"}
        ),
    )
    _mut("nonzero_rpc_cost", lambda c: c["provenance"].update({"rpc_cost_usd_micros": 1}))
    _mut(
        "bad_existing_burnable",
        lambda c: c["network_state"].update({"existing_max_burnable_reth_wei": "0"}),
    )
    _mut(
        "bad_partition",
        lambda c: c["scan_summary"].update({"excluded_refund_only_count": 5}),
    )
    _mut(
        "bad_top8_burnable",
        lambda c: c["scan_summary"].update({"top_8_max_additional_burnable_reth_wei": "0"}),
    )
    _mut(
        "wrong_empirical_1st_gas",
        lambda c: c["scan_summary"].update({"empirical_first_minipool_gas": 18_500}),
    )
    _mut(
        "wrong_breakeven_wei",
        lambda c: c["scan_summary"].update(
            {"min_protocol_share_to_cover_1st_mp_gas_at_100bps_wei": "1"}
        ),
    )
    _mut(
        "misordered_candidates",
        lambda c: c["top_candidates"].reverse(),
    )
    _mut(
        "bad_candidate_distributable",
        lambda c: c["top_candidates"][0].update({"distributable_balance_wei": "1"}),
    )
    _mut("conflicting_unavailable", lambda c: c.update({"available": False}))
    return cases


WAVE45_MINIPOOL_SCAN_CORRUPT_CASES = _corrupt_wave45_minipool_scan_cases()


@pytest.mark.parametrize("case", sorted(WAVE45_MINIPOOL_SCAN_CORRUPT_CASES))
def test_wave45_minipool_scan_corrupt_sections_fail_closed_across_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_minipool_scan"] = WAVE45_MINIPOOL_SCAN_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-w45-ms-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def test_wave45_minipool_scan_manifest_digest_mismatch_fails_closed(tmp_path: Path) -> None:
    report = _v2_report()
    report["reth_minipool_scan"] = _valid_reth_minipool_scan()
    run_dir, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w45-ms-manifest",
        report,
        manifest_overrides={"reth_minipool_scan_sha256": "0" * 64},
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _sample_wave46_eip4895_probe_cli_artifact() -> dict[str, Any]:
    """Build an unsealed Wave 46 oasis.reth-eip4895-withdrawal-probe.v1 CLI payload."""
    gwei = 10**9
    eth = 10**18
    from_blk = 26_743_825
    to_blk = 26_743_834
    from_hash = "0x" + sha256_hex(b"w46-api-blk-26743825")
    mid_hash = "0x" + sha256_hex(b"w46-api-blk-26743827")
    to_hash = "0x" + sha256_hex(b"w46-api-blk-26743834")
    evidence = [
        {
            "id": i,
            "stage": "probe",
            "method": "eth_getBlockByNumber" if i <= 12 else "eth_call",
            "status_code": 200,
            "request_sha256": sha256_hex(f"w46-api-req-{i}".encode()),
            "response_sha256": sha256_hex(f"w46-api-resp-{i}".encode()),
        }
        for i in range(1, 17)
    ]
    w1_gwei = 50_000_000
    w2_gwei = 120_000_000
    w3_gwei = 250_000_000
    w4_gwei = 8_000_000_000
    sweep_wei = (w1_gwei + w2_gwei + w3_gwei) * gwei
    total_wei = sweep_wei + w4_gwei * gwei
    return {
        "schema": "oasis.reth-eip4895-withdrawal-probe.v1",
        "provenance": {
            "chain_id": 1,
            "rpc_url_redacted": "https://ethereum-rpc.publicnode.com",
            "rocket_storage_address": "0x1d8f8f00cfa6758d7be78336684788fb0ee0fa46",
            "minipool_manager_address": "0xe54b8c6437f78979d4b587966f0c11b08e333c9e",
            "reth_address": "0xae78736cd615f374d3085123a210448e74fc6393",
            "multicall3_address": "0xca11bde05977b3631167028862be2a173976ca11",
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
                "paired_deposit_tx_hash": "0x" + sha256_hex(b"w46-api-tx-1"),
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
                "paired_deposit_tx_hash": "0x" + sha256_hex(b"w46-api-tx-2"),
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


def _valid_reth_eip4895_probe() -> dict[str, Any]:
    """Build a valid normalized radar_report.json reth_eip4895_probe section."""
    sealed = json.loads(
        _seal_artifact(_sample_wave46_eip4895_probe_cli_artifact(), hash_key="report_sha256")
    )
    return {
        "available": True,
        "schema": sealed["schema"],
        "report_sha256": sealed["report_sha256"],
        "provenance": sealed["provenance"],
        "withdrawal_summary": sealed["withdrawal_summary"],
        "cooccurrence_summary": sealed["cooccurrence_summary"],
        "capture_lag_summary": sealed["capture_lag_summary"],
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def test_wave46_eip4895_probe_cli_to_api_all_six_routes_200(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ep_body = _sample_wave46_eip4895_probe_cli_artifact()
    ep_bytes = _seal_artifact(ep_body, hash_key="report_sha256")
    ep_sha = json.loads(ep_bytes)["report_sha256"]

    monkeypatch.setattr(
        radar_cli,
        "_run_rust_and_executor_engine",
        lambda **_kw: {"cycles_evaluated": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_evm_sync_and_liquidation_engine",
        lambda **_kw: {"sync_events_applied": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_cross_venue_and_aleph_engine",
        lambda **_kw: {
            "aleph_shm_v12": {"file_sha256": sha256_hex(b"stub-shm")},
            "execution_eligible": False,
        },
    )

    ep_p = tmp_path / "w46_eip4895_probe.json"
    ep_p.write_bytes(ep_bytes)

    run_dir = tmp_path / "radar_w46_ep_api"
    rc = radar_cli.main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(run_dir),
            "--now-ms",
            str(NOW_MS),
            "--reth-eip4895-probe-json",
            str(ep_p),
        ]
    )
    assert rc == 0

    manifest = json.loads((run_dir / "evidence_manifest.json").read_bytes())
    assert manifest["reth_eip4895_probe_sha256"] == ep_sha

    with _radar_client(tmp_path, run_dir) as client:
        responses = {route: client.get(route) for route in RADAR_ROUTES}
        for route, resp in responses.items():
            assert resp.status_code == 200, f"{route} failed: {resp.text}"
        summary_data = responses["/api/v1/radar/summary"].json()
        engines_data = responses["/api/v1/radar/engines"].json()
        reth_data = responses["/api/v1/radar/reth-burn"].json()
        for container in (summary_data, engines_data["engines"], reth_data):
            ep = container["reth_eip4895_probe"]
            assert ep["available"] is True
            assert ep["report_sha256"] == ep_sha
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
        etag = responses["/api/v1/radar/reth-burn"].headers["etag"]
        assert (
            client.get("/api/v1/radar/reth-burn", headers={"If-None-Match": etag}).status_code
            == 304
        )


def test_wave46_eip4895_probe_omitted_legacy_compat_all_six_routes_200(tmp_path: Path) -> None:
    report = _v2_report()
    report["reth_minipool_scan"] = _valid_reth_minipool_scan()
    run_dir, _ = _write_radar_bundle(tmp_path / "radar-w46-legacy-no-eip4895", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 200
        assert "reth_eip4895_probe" not in client.get("/api/v1/radar/summary").json()
        assert "reth_eip4895_probe" not in client.get("/api/v1/radar/reth-burn").json()


def _corrupt_wave46_eip4895_probe_cases() -> dict[str, dict[str, Any]]:
    base = _valid_reth_eip4895_probe()
    cases: dict[str, dict[str, Any]] = {}

    def _mut(name: str, fn: Any) -> None:
        c = copy.deepcopy(base)
        fn(c)
        cases[name] = c

    _mut("bad_schema", lambda c: c.update({"schema": "oasis.reth-eip4895-withdrawal-probe.v99"}))
    _mut("unlock_execution_eligible", lambda c: c.update({"execution_eligible": True}))
    _mut("unlock_direct_gate", lambda c: c.update({"counts_toward_direct_5bps_gate": True}))
    _mut("float_requests", lambda c: c["provenance"].update({"requests_used": 16.5}))
    _mut("bool_block_count", lambda c: c["provenance"].update({"block_count": True}))
    _mut(
        "zero_manager",
        lambda c: c["provenance"].update(
            {"minipool_manager_address": "0x0000000000000000000000000000000000000000"}
        ),
    )
    _mut("nonzero_rpc_cost", lambda c: c["provenance"].update({"rpc_cost_usd_micros": 1}))
    _mut(
        "same_hash_multi_block",
        lambda c: c["provenance"].update({"from_block_hash": c["provenance"]["to_block_hash"]}),
    )
    _mut(
        "bad_gwei_wei_modulus",
        lambda c: c["withdrawal_summary"].update(
            {"rp_rewards_sweep_eth_wei": "420000000000000001"}
        ),
    )
    _mut(
        "bad_cooccurrence_sum",
        lambda c: c["cooccurrence_summary"].update({"blocks_with_0_rp_sweeps": 9}),
    )
    _mut(
        "bad_multi_sweep_ge_2",
        lambda c: c["cooccurrence_summary"].update({"multi_sweep_blocks_ge_2": 0}),
    )
    _mut(
        "bad_capture_share_bps",
        lambda c: c["capture_lag_summary"].update({"same_block_capture_share_bps": 9_999}),
    )
    _mut(
        "bad_lag_quantiles",
        lambda c: c["capture_lag_summary"]["lag_blocks_stats"].update({"max": 4}),
    )
    _mut(
        "same_tx_burn_exceeds_paired",
        lambda c: c["capture_lag_summary"].update({"same_tx_burn_paired_count": 3}),
    )
    _mut("conflicting_unavailable", lambda c: c.update({"available": False}))
    return cases


WAVE46_EIP4895_PROBE_CORRUPT_CASES = _corrupt_wave46_eip4895_probe_cases()


@pytest.mark.parametrize("case", sorted(WAVE46_EIP4895_PROBE_CORRUPT_CASES))
def test_wave46_eip4895_probe_corrupt_sections_fail_closed_across_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_eip4895_probe"] = WAVE46_EIP4895_PROBE_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-w46-ep-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def test_wave46_eip4895_probe_manifest_digest_mismatch_fails_closed(tmp_path: Path) -> None:
    report = _v2_report()
    report["reth_eip4895_probe"] = _valid_reth_eip4895_probe()
    run_dir, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w46-ep-manifest",
        report,
        manifest_overrides={"reth_eip4895_probe_sha256": "0" * 64},
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    # Manifest carries digest while section is absent from radar_report.json -> 503 on all routes!
    report_missing = _v2_report()
    run_dir_missing, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w46-ep-missing-section",
        report_missing,
        manifest_overrides={
            "reth_eip4895_probe_sha256": _valid_reth_eip4895_probe()["report_sha256"]
        },
    )
    with _radar_client(tmp_path, run_dir_missing) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _sample_wave47_inflow_taxonomy_cli_artifact() -> dict[str, Any]:
    """Build an unsealed Wave 47 oasis.reth-inflow-taxonomy-probe.v1 CLI payload."""
    eth = 10**18
    mm_addr = "0xe54b8c6437f78979d4b587966f0c11b08e333c9e"
    dp_addr = "0xdd3f50f8a6cafbe9b31a427582963f465e745af8"
    sp_addr = "0xd4e96ef8eee8678dbff4d535e033ed1a4f7605b7"
    mp_mgr = "0x7777777777777777777777777777777777777777"
    from_blk = 26_742_001
    to_blk = 26_744_000
    to_hash = "0x" + sha256_hex(b"w47-api-blk-26744000")
    evidence = [
        {
            "id": i,
            "stage": "probe",
            "method": "eth_call" if i in {4, 9} else "eth_getLogs",
            "status_code": 200,
            "request_sha256": sha256_hex(f"w47-api-req-{i}".encode()),
            "response_sha256": sha256_hex(f"w47-api-resp-{i}".encode()),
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
        "schema": "oasis.reth-inflow-taxonomy-probe.v1",
        "provenance": {
            "chain_id": 1,
            "rpc_url_redacted": "https://ethereum-rpc.publicnode.com",
            "rocket_storage_address": "0x1d8f8f00cfa6758d7be78336684788fb0ee0fa46",
            "minipool_manager_address": mm_addr,
            "deposit_pool_address": dp_addr,
            "smoothing_pool_address": sp_addr,
            "megapool_manager_address": mp_mgr,
            "reth_address": "0xae78736cd615f374d3085123a210448e74fc6393",
            "multicall3_address": "0xca11bde05977b3631167028862be2a173976ca11",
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


def _valid_reth_inflow_taxonomy() -> dict[str, Any]:
    artifact = _sample_wave47_inflow_taxonomy_cli_artifact()
    digest = sha256_hex(canonical_json(artifact))
    return {
        "available": True,
        "schema": "oasis.reth-inflow-taxonomy-probe.v1",
        "report_sha256": digest,
        "provenance": copy.deepcopy(artifact["provenance"]),
        "summary": copy.deepcopy(artifact["summary"]),
        "by_source_class": copy.deepcopy(artifact["by_source_class"]),
        "top_senders": copy.deepcopy(artifact["top_senders"]),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def test_wave47_inflow_taxonomy_served_across_all_six_routes_and_etag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wave 47 14th inflow taxonomy artifact serves identically across summary/engines/reth-burn."""
    artifact = _sample_wave47_inflow_taxonomy_cli_artifact()
    digest = sha256_hex(canonical_json(artifact))
    sealed = {**artifact, "report_sha256": digest}
    artifact_path = tmp_path / "inflow_taxonomy.json"
    artifact_path.write_bytes(canonical_json(sealed) + b"\n")

    monkeypatch.setattr(
        radar_cli,
        "_run_rust_and_executor_engine",
        lambda **_kw: {"cycles_evaluated": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_evm_sync_and_liquidation_engine",
        lambda **_kw: {"sync_events_applied": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_cross_venue_and_aleph_engine",
        lambda **_kw: {
            "aleph_shm_v12": {"file_sha256": sha256_hex(b"stub-shm")},
            "execution_eligible": False,
        },
    )

    run_dir = tmp_path / "radar-w47-e2e"
    rc = radar_cli.main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(run_dir),
            "--now-ms",
            str(NOW_MS),
            "--reth-inflow-taxonomy-json",
            str(artifact_path),
        ]
    )
    assert rc == 0
    manifest = json.loads((run_dir / "evidence_manifest.json").read_bytes())
    assert manifest["reth_inflow_taxonomy_sha256"] == digest

    with _radar_client(tmp_path, run_dir) as client:
        responses = {route: client.get(route) for route in RADAR_ROUTES}
        for route, resp in responses.items():
            assert resp.status_code == 200, f"{route}: {resp.text}"
        summary_it = responses["/api/v1/radar/summary"].json()["reth_inflow_taxonomy"]
        engines_it = responses["/api/v1/radar/engines"].json()["engines"]["reth_inflow_taxonomy"]
        burn_it = responses["/api/v1/radar/reth-burn"].json()["reth_inflow_taxonomy"]
        assert summary_it == engines_it == burn_it
        for it in (summary_it, engines_it, burn_it):
            assert it["available"] is True
            assert it["report_sha256"] == digest
            assert it["summary"]["total_ether_deposited_events"] == 10
            assert it["summary"]["distribute_noarg_events"] == 7
            assert it["summary"]["dominant_event_source"] == "megapool"
            assert it["summary"]["dominant_eth_source"] == "minipool_full_exit"
            assert it["execution_eligible"] is False
            assert it["release_permitted"] is False
            assert it["promotion_evaluated"] is False
            assert it["counts_toward_direct_5bps_gate"] is False
        etag = responses["/api/v1/radar/reth-burn"].headers["etag"]
        assert (
            client.get("/api/v1/radar/reth-burn", headers={"If-None-Match": etag}).status_code
            == 304
        )


def test_wave47_inflow_taxonomy_omitted_legacy_compat_all_six_routes_200(tmp_path: Path) -> None:
    report = _v2_report()
    report["reth_eip4895_probe"] = _valid_reth_eip4895_probe()
    run_dir, _ = _write_radar_bundle(tmp_path / "radar-w47-legacy-no-taxonomy", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 200
        assert "reth_inflow_taxonomy" not in client.get("/api/v1/radar/summary").json()
        assert "reth_inflow_taxonomy" not in client.get("/api/v1/radar/reth-burn").json()


def _corrupt_wave47_inflow_taxonomy_cases() -> dict[str, dict[str, Any]]:
    base = _valid_reth_inflow_taxonomy()
    cases: dict[str, dict[str, Any]] = {}

    def _mut(name: str, fn: Any) -> None:
        c = copy.deepcopy(base)
        fn(c)
        cases[name] = c

    _mut("bad_schema", lambda c: c.update({"schema": "oasis.reth-inflow-taxonomy-probe.v99"}))
    _mut("unlock_execution_eligible", lambda c: c.update({"execution_eligible": True}))
    _mut("unlock_direct_gate", lambda c: c.update({"counts_toward_direct_5bps_gate": True}))
    _mut("float_requests", lambda c: c["provenance"].update({"requests_used": 9.5}))
    _mut("bool_block_span", lambda c: c["provenance"].update({"block_span": True}))
    _mut(
        "zero_megapool_mgr",
        lambda c: c["provenance"].update(
            {"megapool_manager_address": "0x0000000000000000000000000000000000000000"}
        ),
    )
    _mut(
        "equal_dp_sp",
        lambda c: c["provenance"].update(
            {"smoothing_pool_address": c["provenance"]["deposit_pool_address"]}
        ),
    )
    _mut("nonzero_rpc_cost", lambda c: c["provenance"].update({"rpc_cost_usd_micros": 1}))
    _mut("bad_noarg_events", lambda c: c["summary"].update({"distribute_noarg_events": 6}))
    _mut(
        "bad_noarg_eth_share",
        lambda c: c["summary"].update({"distribute_noarg_eth_share_bps": 9_999}),
    )
    _mut("bad_dominant_event", lambda c: c["summary"].update({"dominant_event_source": "other"}))
    _mut("bad_dominant_eth", lambda c: c["summary"].update({"dominant_eth_source": "megapool"}))
    _mut(
        "bad_class_event_share",
        lambda c: c["by_source_class"]["megapool"].update({"event_share_bps": 9_999}),
    )
    _mut(
        "bad_top_sender_order",
        lambda c: c["top_senders"].reverse(),
    )
    _mut("conflicting_unavailable", lambda c: c.update({"available": False}))
    return cases


WAVE47_INFLOW_TAXONOMY_CORRUPT_CASES = _corrupt_wave47_inflow_taxonomy_cases()


@pytest.mark.parametrize("case", sorted(WAVE47_INFLOW_TAXONOMY_CORRUPT_CASES))
def test_wave47_inflow_taxonomy_corrupt_sections_fail_closed_across_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_inflow_taxonomy"] = WAVE47_INFLOW_TAXONOMY_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-w47-it-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def test_wave47_inflow_taxonomy_manifest_digest_mismatch_fails_closed(tmp_path: Path) -> None:
    report = _v2_report()
    report["reth_inflow_taxonomy"] = _valid_reth_inflow_taxonomy()
    run_dir, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w47-it-manifest",
        report,
        manifest_overrides={"reth_inflow_taxonomy_sha256": "0" * 64},
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    # Manifest carries digest while section is absent from radar_report.json -> 503 on all routes!
    report_missing = _v2_report()
    run_dir_missing, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w47-it-missing-section",
        report_missing,
        manifest_overrides={
            "reth_inflow_taxonomy_sha256": _valid_reth_inflow_taxonomy()["report_sha256"]
        },
    )
    with _radar_client(tmp_path, run_dir_missing) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _sample_wave48_saturn_scan_cli_artifact() -> dict[str, Any]:
    """Build an unsealed Wave 48 oasis.reth-saturn-inflow-scan.v1 CLI payload."""
    eth = 10**18
    mp_gas = 154_142
    nd_gas = 170_405
    nm_addr = "0xcf2d76a7499d3acb5a22ce83c027651e8d76e250"
    mpf_addr = "0xd5bffeaa9f373b9c367132772faa0b88e3f0e38b"
    ndf_addr = "0xe228017f77b3e0785e794e4c0a8a6b935bb4037c"
    dp_addr = "0xce15294273cfb9d9b628f4d61636623decdf4fdc"
    block_hash = "0x" + sha256_hex(b"w48-api-saturn-blk-26744300")
    evidence = [
        {
            "id": i,
            "stage": "scan",
            "method": "eth_call" if i >= 4 else "eth_getBlockByNumber",
            "status_code": 200,
            "request_sha256": sha256_hex(f"w48-api-sat-req-{i}".encode()),
            "response_sha256": sha256_hex(f"w48-api-sat-resp-{i}".encode()),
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
        "schema": "oasis.reth-saturn-inflow-scan.v1",
        "provenance": {
            "chain_id": 1,
            "rpc_url_redacted": "https://ethereum-rpc.publicnode.com",
            "rocket_storage_address": "0x1d8f8f00cfa6758d7be78336684788fb0ee0fa46",
            "node_manager_address": nm_addr,
            "megapool_factory_address": mpf_addr,
            "node_distributor_factory_address": ndf_addr,
            "deposit_pool_address": dp_addr,
            "reth_address": "0xae78736cd615f374d3085123a210448e74fc6393",
            "multicall3_address": "0xca11bde05977b3631167028862be2a173976ca11",
            "block_number": 26_744_300,
            "block_hash": block_hash,
            "block_timestamp": 1_795_300_000,
            "base_fee_per_gas_wei": "100000000",
            "scan_mode": "all",
            "skip_node_distributors": False,
            "megapool_gas_cost": mp_gas,
            "node_distributor_gas_cost": nd_gas,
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
                "gas_cost": mp_gas,
                "breakeven_base_fee_wei": _be(mp1_proto, mp_gas),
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
                "gas_cost": mp_gas,
                "breakeven_base_fee_wei": _be(mp2_proto, mp_gas),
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
                "gas_cost": nd_gas,
                "breakeven_base_fee_wei": _be(nd1_proto, nd_gas),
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
                "gas_cost": mp_gas,
                "breakeven_base_fee_wei": _be(mp3_proto, mp_gas),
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
                "gas_cost": mp_gas,
                "breakeven_base_fee_wei": _be(lock1_proto, mp_gas),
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
                "gas_cost": mp_gas,
                "breakeven_base_fee_wei": _be(lock2_proto, mp_gas),
                "lock_reason": "pending_validator_exit",
            },
        ],
        "evidence": evidence,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _valid_reth_saturn_scan() -> dict[str, Any]:
    artifact = _sample_wave48_saturn_scan_cli_artifact()
    digest = sha256_hex(canonical_json(artifact))
    return {
        "available": True,
        "schema": "oasis.reth-saturn-inflow-scan.v1",
        "report_sha256": digest,
        "provenance": copy.deepcopy(artifact["provenance"]),
        "protocol_state": copy.deepcopy(artifact["protocol_state"]),
        "summary": copy.deepcopy(artifact["summary"]),
        "candidates": copy.deepcopy(artifact["candidates"]),
        "exit_locked_megapools": copy.deepcopy(artifact["exit_locked_megapools"]),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def test_wave48_saturn_scan_served_across_all_six_routes_and_etag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wave 48 15th Saturn-1 scan artifact serves identically across summary/engines/reth-burn."""
    artifact = _sample_wave48_saturn_scan_cli_artifact()
    digest = sha256_hex(canonical_json(artifact))
    sealed = {**artifact, "report_sha256": digest}
    artifact_path = tmp_path / "saturn_scan.json"
    artifact_path.write_bytes(canonical_json(sealed) + b"\n")

    monkeypatch.setattr(
        radar_cli,
        "_run_rust_and_executor_engine",
        lambda **_kw: {"cycles_evaluated": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_evm_sync_and_liquidation_engine",
        lambda **_kw: {"sync_events_applied": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_cross_venue_and_aleph_engine",
        lambda **_kw: {
            "aleph_shm_v12": {"file_sha256": sha256_hex(b"stub-shm")},
            "execution_eligible": False,
        },
    )

    run_dir = tmp_path / "radar-w48-e2e"
    rc = radar_cli.main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(run_dir),
            "--now-ms",
            str(NOW_MS),
            "--reth-saturn-scan-json",
            str(artifact_path),
        ]
    )
    assert rc == 0
    manifest = json.loads((run_dir / "evidence_manifest.json").read_bytes())
    assert manifest["reth_saturn_scan_sha256"] == digest

    with _radar_client(tmp_path, run_dir) as client:
        responses = {route: client.get(route) for route in RADAR_ROUTES}
        for route, resp in responses.items():
            assert resp.status_code == 200, f"{route}: {resp.text}"
        summary_sat = responses["/api/v1/radar/summary"].json()["reth_saturn_scan"]
        engines_sat = responses["/api/v1/radar/engines"].json()["engines"]["reth_saturn_scan"]
        burn_sat = responses["/api/v1/radar/reth-burn"].json()["reth_saturn_scan"]
        assert summary_sat == engines_sat == burn_sat
        for sat in (summary_sat, engines_sat, burn_sat):
            assert sat["available"] is True
            assert sat["report_sha256"] == digest
            assert sat["protocol_state"]["nodes_scanned"] == 4_177
            assert sat["summary"]["total_distributable_candidates"] == 4
            assert sat["summary"]["megapools_exit_locked"] == 2
            assert sat["summary"]["megapool_exit_locked_protocol_share_eth_wei"] == str(
                8_000_000_000_000_000_000
            )
            assert len(sat["exit_locked_megapools"]) == 2
            assert sat["summary"]["candidates_exceeding_100bps_breakeven"] == 3
            assert sat["execution_eligible"] is False
            assert sat["release_permitted"] is False
            assert sat["promotion_evaluated"] is False
            assert sat["counts_toward_direct_5bps_gate"] is False
        etag = responses["/api/v1/radar/reth-burn"].headers["etag"]
        assert (
            client.get("/api/v1/radar/reth-burn", headers={"If-None-Match": etag}).status_code
            == 304
        )


def test_wave48_saturn_scan_omitted_legacy_compat_all_six_routes_200(tmp_path: Path) -> None:
    report = _v2_report()
    report["reth_inflow_taxonomy"] = _valid_reth_inflow_taxonomy()
    run_dir, _ = _write_radar_bundle(tmp_path / "radar-w48-legacy-no-saturn", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 200
        assert "reth_saturn_scan" not in client.get("/api/v1/radar/summary").json()
        assert "reth_saturn_scan" not in client.get("/api/v1/radar/reth-burn").json()


def _corrupt_wave48_saturn_scan_cases() -> dict[str, dict[str, Any]]:
    base = _valid_reth_saturn_scan()
    cases: dict[str, dict[str, Any]] = {}

    def _mut(name: str, fn: Any) -> None:
        c = copy.deepcopy(base)
        fn(c)
        cases[name] = c

    _mut("bad_schema", lambda c: c.update({"schema": "oasis.reth-saturn-inflow-scan.v99"}))
    _mut("unlock_execution_eligible", lambda c: c.update({"execution_eligible": True}))
    _mut("unlock_direct_gate", lambda c: c.update({"counts_toward_direct_5bps_gate": True}))
    _mut("float_requests", lambda c: c["provenance"].update({"requests_used": 10.5}))
    _mut("bool_gas", lambda c: c["provenance"].update({"megapool_gas_cost": True}))
    _mut(
        "zero_megapool_factory",
        lambda c: c["provenance"].update(
            {"megapool_factory_address": "0x0000000000000000000000000000000000000000"}
        ),
    )
    _mut(
        "colliding_registry_addrs",
        lambda c: c["provenance"].update(
            {"deposit_pool_address": c["provenance"]["node_manager_address"]}
        ),
    )
    _mut("nonzero_rpc_cost", lambda c: c["provenance"].update({"rpc_cost_usd_micros": 1}))
    _mut("nodes_scanned_gt_total", lambda c: c["protocol_state"].update({"nodes_scanned": 4_178}))
    _mut(
        "bad_total_candidates",
        lambda c: c["summary"].update({"total_distributable_candidates": 5}),
    )
    _mut(
        "bad_total_protocol_share",
        lambda c: c["summary"].update({"total_protocol_share_eth_wei": "1"}),
    )
    _mut(
        "bad_breakeven_count",
        lambda c: c["summary"].update({"candidates_exceeding_100bps_breakeven": 4}),
    )
    _mut(
        "bad_candidate_breakeven",
        lambda c: c["candidates"][0].update({"breakeven_base_fee_wei": "1"}),
    )
    _mut("bad_candidate_gas_cost", lambda c: c["candidates"][0].update({"gas_cost": 55_000}))
    _mut("bad_candidate_sort_order", lambda c: c["candidates"].reverse())
    _mut("nd_nonzero_refund", lambda c: c["candidates"][2].update({"refund_value_wei": "1"}))
    _mut(
        "candidate_nonzero_exiting",
        lambda c: c["candidates"][0].update({"exiting_validator_count": 1}),
    )
    _mut("exit_locked_count_mismatch", lambda c: c["summary"].update({"megapools_exit_locked": 1}))
    _mut(
        "exit_locked_zero_exiting",
        lambda c: c["exit_locked_megapools"][0].update({"exiting_validator_count": 0}),
    )
    _mut(
        "exit_locked_bad_reason",
        lambda c: c["exit_locked_megapools"][0].update({"lock_reason": "other"}),
    )
    _mut(
        "exit_locked_proto_sum_mismatch",
        lambda c: c["summary"].update({"megapool_exit_locked_protocol_share_eth_wei": "1"}),
    )
    _mut("exit_locked_sort_order", lambda c: c["exit_locked_megapools"].reverse())
    _mut(
        "exit_locked_addr_collision",
        lambda c: c["exit_locked_megapools"][0].update({"address": c["candidates"][0]["address"]}),
    )
    _mut("conflicting_unavailable", lambda c: c.update({"available": False}))
    return cases


WAVE48_SATURN_SCAN_CORRUPT_CASES = _corrupt_wave48_saturn_scan_cases()


@pytest.mark.parametrize("case", sorted(WAVE48_SATURN_SCAN_CORRUPT_CASES))
def test_wave48_saturn_scan_corrupt_sections_fail_closed_across_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_saturn_scan"] = WAVE48_SATURN_SCAN_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-w48-sat-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def test_wave48_saturn_scan_manifest_digest_mismatch_fails_closed(tmp_path: Path) -> None:
    report = _v2_report()
    report["reth_saturn_scan"] = _valid_reth_saturn_scan()
    run_dir, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w48-sat-manifest",
        report,
        manifest_overrides={"reth_saturn_scan_sha256": "0" * 64},
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    # Manifest carries digest while section is absent from radar_report.json -> 503 on all routes!
    report_missing = _v2_report()
    run_dir_missing, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w48-sat-missing-section",
        report_missing,
        manifest_overrides={"reth_saturn_scan_sha256": _valid_reth_saturn_scan()["report_sha256"]},
    )
    with _radar_client(tmp_path, run_dir_missing) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _sample_wave49_whale_exit_split_cli_artifact() -> dict[str, Any]:
    """Build a real sealed Wave 48 oasis.reth-whale-exit-split-analysis.v1 CLI payload."""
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
    return analyze_whale_exit_splits(
        cl_probe=cl_probe,
        exit_deposits_eth_wei=[24_004_459_000_000_000_000, 24_000_000_000_000_000_000],
        base_fees_wei=(50_000_000, 500_000_000),
        inventory_caps_reth_wei=(1_230_000_000_000_000_000, 25 * 10**18),
    )


def _valid_reth_whale_exit_split() -> dict[str, Any]:
    doc = _sample_wave49_whale_exit_split_cli_artifact()
    prov = doc["provenance"]
    s = doc["summary"]
    infl = s["optimal_inventory_cap_inflection_point"]
    dom_rows = [
        {
            "base_fee_wei": str(r["base_fee_wei"]),
            "dominant_strategy": str(r["dominant_strategy"]),
            "best_cell_inventory_cap_reth_wei": str(r["best_cell_inventory_cap_reth_wei"]),
            "best_cell_total_net_profit_wei": str(r["best_cell_total_net_profit_wei"]),
            "max_multivenue_split_gain_vs_single_wei": str(
                r["max_multivenue_split_gain_vs_single_wei"]
            ),
            "max_hybrid_gain_vs_inventory_only_wei": str(
                r["max_hybrid_gain_vs_inventory_only_wei"]
            ),
        }
        for r in s["dominant_strategy_by_base_fee"]
    ]
    max_sp = max(int(r["max_multivenue_split_gain_vs_single_wei"], 10) for r in dom_rows)
    max_hy = max(int(r["max_hybrid_gain_vs_inventory_only_wei"], 10) for r in dom_rows)
    return {
        "available": True,
        "schema": "oasis.reth-whale-exit-split-analysis.v1",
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
            "events_modeled": s["events_modeled"],
            "total_eth_collateral_modeled_wei": s["total_eth_collateral_modeled_wei"],
            "total_max_burnable_reth_wei": s["total_max_burnable_reth_wei"],
            "multivenue_split_beats_single_cells": infl["multivenue_split_beats_single_cells"],
            "total_regime_cells": infl["total_regime_cells"],
            "inventory_dominates_cells": infl["inventory_dominates_cells"],
            "hybrid_beats_inventory_only_cells": infl["hybrid_beats_inventory_only_cells"],
            "hybrid_beats_all_single_tx_cells": infl["hybrid_beats_all_single_tx_cells"],
            "optimal_winner_inventory_cap_reth_wei": infl["optimal_winner_inventory_cap_reth_wei"],
            "optimal_winner_aggregate_net_profit_wei": infl[
                "optimal_winner_aggregate_net_profit_wei"
            ],
            "max_multivenue_split_gain_vs_single_wei": str(max_sp),
            "max_hybrid_gain_vs_inventory_only_wei": str(max_hy),
            "average_optimal_burn_utilization_bps": s["average_optimal_burn_utilization_bps"],
            "wsteth_two_hop_enabled": s["wsteth_two_hop_enabled"],
        },
        "dominant_strategy_by_base_fee": dom_rows,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _sample_wave49_saturn_exit_unlocks_cli_artifact() -> dict[str, Any]:
    """Build an unsealed Wave 49 oasis.reth-saturn-exit-unlock-probe.v1 CLI payload."""
    eth = 10**18
    mp_gas = 154_142
    blk = 26_748_000
    base_blk = 26_747_000
    blk_hash = "0x" + sha256_hex(b"w49-api-unlock-blk-26748000")
    base_hash = "0x" + sha256_hex(b"w49-api-base-blk-26747000")
    base_sha = sha256_hex(b"w49-api-base-saturn-scan")
    evidence = [
        {
            "id": i,
            "stage": "probe",
            "method": "eth_call" if i >= 4 else "eth_getBlockByNumber",
            "status_code": 200,
            "request_sha256": sha256_hex(f"w49-api-unlk-req-{i}".encode()),
            "response_sha256": sha256_hex(f"w49-api-unlk-resp-{i}".encode()),
        }
        for i in range(1, 7)
    ]
    mp_call = "0x0000000000000000000000000000000000002003"
    mp_lock = "0x0000000000000000000000000000000000002001"
    mp_swept = "0x0000000000000000000000000000000000002004"

    def _be(proto: int) -> str:
        return str((proto * 100) // (10_000 * mp_gas))

    return {
        "schema": "oasis.reth-saturn-exit-unlock-probe.v1",
        "provenance": {
            "chain_id": 1,
            "rpc_url_redacted": "https://ethereum-rpc.publicnode.com",
            "reth_address": "0xae78736cd615f374d3085123a210448e74fc6393",
            "multicall3_address": "0xca11bde05977b3631167028862be2a173976ca11",
            "block_number": blk,
            "block_hash": blk_hash,
            "block_timestamp": 1_795_400_000,
            "base_fee_per_gas_wei": "100000000",
            "baseline_scan_schema": "oasis.reth-saturn-inflow-scan.v1",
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
                        "pubkey_hex": "0x" + "ab" * 48,
                        "exiting": True,
                        "locked": False,
                        "exit_balance": "32000000000",
                        "withdrawable_epoch": "410000",
                    },
                    {
                        "validator_id": 3,
                        "pubkey_hex": "0x" + "cd" * 48,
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


def _valid_reth_saturn_exit_unlocks() -> dict[str, Any]:
    artifact = _sample_wave49_saturn_exit_unlocks_cli_artifact()
    digest = sha256_hex(canonical_json(artifact))
    watched_compact = []
    for row in artifact["watched_megapools"]:
        item = {k: v for k, v in row.items() if k != "exiting_validators"}
        item["pubkeys_captured_count"] = sum(
            1 for v in row["exiting_validators"] if v["pubkey_hex"] is not None
        )
        watched_compact.append(item)
    w0 = watched_compact[0]
    top_imminent = {
        "address": w0["address"],
        "node_address": w0["node_address"],
        "exiting_validator_count": w0["exiting_validator_count"],
        "locked_validator_count": w0["locked_validator_count"],
        "distributable_balance_wei": w0["distributable_balance_wei"],
        "protocol_share_eth_wei": w0["protocol_share_eth_wei"],
        "breakeven_base_fee_wei": w0["breakeven_base_fee_wei"],
        "status": w0["status"],
        "unlocked_since_baseline": w0["unlocked_since_baseline"],
        "protocol_share_delta_wei": w0["protocol_share_delta_wei"],
        "protocol_share_per_1000_blocks_wei": w0["protocol_share_per_1000_blocks_wei"],
        "pubkeys_captured_count": w0["pubkeys_captured_count"],
    }
    return {
        "available": True,
        "schema": "oasis.reth-saturn-exit-unlock-probe.v1",
        "report_sha256": digest,
        "provenance": copy.deepcopy(artifact["provenance"]),
        "summary": copy.deepcopy(artifact["summary"]),
        "top_imminent_unlock": top_imminent,
        "watched_megapools": watched_compact,
        "unlock_events": copy.deepcopy(artifact["unlock_events"]),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def test_wave49_whale_exit_split_and_saturn_exit_unlocks_served_across_all_six_routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wave 49 16th & 17th artifacts serve identically across summary/engines/reth-burn + ETag."""
    wes_sealed = _sample_wave49_whale_exit_split_cli_artifact()
    wes_path = tmp_path / "w49_whale_exit_split.json"
    wes_path.write_bytes(canonical_json(wes_sealed) + b"\n")

    seu_body = _sample_wave49_saturn_exit_unlocks_cli_artifact()
    seu_digest = sha256_hex(canonical_json(seu_body))
    seu_sealed = {**seu_body, "report_sha256": seu_digest}
    seu_path = tmp_path / "w49_saturn_exit_unlocks.json"
    seu_path.write_bytes(canonical_json(seu_sealed) + b"\n")

    monkeypatch.setattr(
        radar_cli,
        "_run_rust_and_executor_engine",
        lambda **_kw: {"cycles_evaluated": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_evm_sync_and_liquidation_engine",
        lambda **_kw: {"sync_events_applied": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_cross_venue_and_aleph_engine",
        lambda **_kw: {
            "aleph_shm_v12": {"file_sha256": sha256_hex(b"stub-shm")},
            "execution_eligible": False,
        },
    )

    run_dir = tmp_path / "radar-w49-e2e"
    rc = radar_cli.main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(run_dir),
            "--now-ms",
            str(NOW_MS),
            "--reth-whale-exit-split-json",
            str(wes_path),
            "--reth-saturn-exit-unlocks-json",
            str(seu_path),
        ]
    )
    assert rc == 0
    manifest = json.loads((run_dir / "evidence_manifest.json").read_bytes())
    assert manifest["reth_whale_exit_split_sha256"] == wes_sealed["report_sha256"]
    assert manifest["reth_saturn_exit_unlocks_sha256"] == seu_digest

    with _radar_client(tmp_path, run_dir) as client:
        responses = {route: client.get(route) for route in RADAR_ROUTES}
        for route, resp in responses.items():
            assert resp.status_code == 200, f"{route}: {resp.text}"

        for key, expected_sha in (
            ("reth_whale_exit_split", wes_sealed["report_sha256"]),
            ("reth_saturn_exit_unlocks", seu_digest),
        ):
            s_sec = responses["/api/v1/radar/summary"].json()[key]
            e_sec = responses["/api/v1/radar/engines"].json()["engines"][key]
            b_sec = responses["/api/v1/radar/reth-burn"].json()[key]
            assert s_sec == e_sec == b_sec
            assert s_sec["available"] is True
            assert s_sec["report_sha256"] == expected_sha
            assert s_sec["execution_eligible"] is False
            assert s_sec["release_permitted"] is False
            assert s_sec["promotion_evaluated"] is False
            assert s_sec["counts_toward_direct_5bps_gate"] is False

        etag = responses["/api/v1/radar/reth-burn"].headers["etag"]
        assert (
            client.get("/api/v1/radar/reth-burn", headers={"If-None-Match": etag}).status_code
            == 304
        )


def _corrupt_wave49_whale_exit_split_cases() -> dict[str, dict[str, Any]]:
    base = _valid_reth_whale_exit_split()
    cases: dict[str, dict[str, Any]] = {}

    def _mut(name: str, fn: Any) -> None:
        c = copy.deepcopy(base)
        fn(c)
        cases[name] = c

    _mut("bad_schema", lambda c: c.update({"schema": "oasis.reth-whale-exit-split-analysis.v99"}))
    _mut("unlock_execution_eligible", lambda c: c.update({"execution_eligible": True}))
    _mut("unlock_direct_gate", lambda c: c.update({"counts_toward_direct_5bps_gate": True}))
    _mut("float_events", lambda c: c["summary"].update({"events_modeled": 2.5}))
    _mut("nonzero_rpc_cost", lambda c: c["provenance"].update({"rpc_cost_usd_micros": 1}))
    _mut(
        "wsteth_flag_conflict",
        lambda c: c["summary"].update({"wsteth_two_hop_enabled": True}),
    )
    _mut(
        "bad_max_burnable",
        lambda c: c["summary"].update({"total_max_burnable_reth_wei": "1"}),
    )
    _mut(
        "bad_split_gain_max",
        lambda c: c["summary"].update(
            {"max_multivenue_split_gain_vs_single_wei": "999999999999999999999"}
        ),
    )
    _mut(
        "bad_hybrid_gain_max",
        lambda c: c["summary"].update(
            {"max_hybrid_gain_vs_inventory_only_wei": "-999999999999999999999"}
        ),
    )
    _mut("bad_fee_order", lambda c: c["dominant_strategy_by_base_fee"].reverse())
    _mut("bad_total_cells", lambda c: c["summary"].update({"total_regime_cells": 3}))
    _mut("conflicting_unavailable", lambda c: c.update({"available": False}))
    return cases


def _corrupt_wave49_saturn_exit_unlocks_cases() -> dict[str, dict[str, Any]]:
    base = _valid_reth_saturn_exit_unlocks()
    cases: dict[str, dict[str, Any]] = {}

    def _mut(name: str, fn: Any) -> None:
        c = copy.deepcopy(base)
        fn(c)
        cases[name] = c

    _mut("bad_schema", lambda c: c.update({"schema": "oasis.reth-saturn-exit-unlock-probe.v99"}))
    _mut("unlock_execution_eligible", lambda c: c.update({"execution_eligible": True}))
    _mut("unlock_direct_gate", lambda c: c.update({"counts_toward_direct_5bps_gate": True}))
    _mut("float_requests", lambda c: c["provenance"].update({"requests_used": 6.5}))
    _mut("nonzero_rpc_cost", lambda c: c["provenance"].update({"rpc_cost_usd_micros": 1}))
    _mut("bad_log_span", lambda c: c["provenance"].update({"log_scan_blocks": 999}))
    _mut("bad_sort_order", lambda c: c["watched_megapools"].reverse())
    _mut(
        "bad_velocity",
        lambda c: c["watched_megapools"][0].update({"protocol_share_per_1000_blocks_wei": "1"}),
    )
    _mut(
        "bad_pubkeys_bounds",
        lambda c: c["watched_megapools"][1].update({"pubkeys_captured_count": 3}),
    )
    _mut("bad_top_imminent", lambda c: c["top_imminent_unlock"].update({"status": "idle"}))
    _mut(
        "bad_summary_delta", lambda c: c["summary"].update({"total_protocol_share_delta_wei": "0"})
    )
    _mut(
        "bad_event_mp",
        lambda c: c["unlock_events"][0].update(
            {"megapool_address": "0x0000000000000000000000000000000000009999"}
        ),
    )
    _mut("conflicting_unavailable", lambda c: c.update({"available": False}))
    return cases


WAVE49_WHALE_EXIT_SPLIT_CORRUPT_CASES = _corrupt_wave49_whale_exit_split_cases()
WAVE49_SATURN_EXIT_UNLOCKS_CORRUPT_CASES = _corrupt_wave49_saturn_exit_unlocks_cases()


@pytest.mark.parametrize("case", sorted(WAVE49_WHALE_EXIT_SPLIT_CORRUPT_CASES))
def test_wave49_whale_exit_split_corrupt_sections_fail_closed_across_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_whale_exit_split"] = WAVE49_WHALE_EXIT_SPLIT_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-w49-wes-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


@pytest.mark.parametrize("case", sorted(WAVE49_SATURN_EXIT_UNLOCKS_CORRUPT_CASES))
def test_wave49_saturn_exit_unlocks_corrupt_sections_fail_closed_across_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_saturn_exit_unlocks"] = WAVE49_SATURN_EXIT_UNLOCKS_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-w49-seu-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


@pytest.mark.parametrize(
    ("section_key", "manifest_key", "factory"),
    [
        ("reth_whale_exit_split", "reth_whale_exit_split_sha256", _valid_reth_whale_exit_split),
        (
            "reth_saturn_exit_unlocks",
            "reth_saturn_exit_unlocks_sha256",
            _valid_reth_saturn_exit_unlocks,
        ),
    ],
)
def test_wave49_manifest_digest_tamper_fails_closed_all_six_routes(
    tmp_path: Path,
    section_key: str,
    manifest_key: str,
    factory: Any,
) -> None:
    section = factory()
    report = _v2_report()
    report[section_key] = section
    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w49-man-{section_key}",
        report,
        manifest_overrides={manifest_key: "0" * 64},
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    # Manifest carries digest while section is absent -> 503 on all 6 routes!
    report_missing = _v2_report()
    run_dir_missing, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w49-missing-{section_key}",
        report_missing,
        manifest_overrides={manifest_key: section["report_sha256"]},
    )
    with _radar_client(tmp_path, run_dir_missing) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _sample_wave50_whale_osaka_drill_cli_artifact() -> dict[str, Any]:
    """Build an unsealed Wave 50 oasis.reth-whale-exit-osaka-drill.v1 CLI payload."""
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

    def _atomic(
        name: str, path_name: str, gas: int, cd: int, burn_w: int, owed_w: int, idx: int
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
            "tx_hash": "0x" + sha256_hex(f"w50-api-osaka-tx-{idx}".encode()),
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

    def _inv(name: str, gas: int, burn_w: int, repl_w: int, idx: int) -> dict[str, Any]:
        red_w = (burn_w * rate) // wad
        tx_fee = gas * exec_bf
        m = compute_inventory_replacement_metrics(
            eth_redeemed_wei=red_w,
            best_atomic_replacement_eth_cost_wei=repl_w,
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
            "tx_hash": "0x" + sha256_hex(f"w50-api-osaka-tx-{idx}".encode()),
            "gas_used": gas,
            "calldata_bytes": 33,
            "access_list_entries": 2,
            "tx_gas_fee_wei": str(tx_fee),
            "capital_deployed_reth_wei": str(burn_w),
            "reth_burned_wei": str(burn_w),
            "eth_redeemed_wei": str(red_w),
            "best_atomic_replacement_eth_cost_wei": str(repl_w),
            "raw_net_profit_at_execution_wei": str(m["raw_net_profit_wei"]),
            "replacement_gross_spread_wei": str(m["replacement_gross_spread_wei"]),
            "refill_surcharge_wei": str(m["refill_surcharge_wei"]),
            "replacement_adjusted_net_profit_0bps_at_execution_wei": str(
                m["replacement_adjusted_net_profit_0bps_wei"]
            ),
            "replacement_adjusted_net_profit_at_execution_wei": str(
                m["replacement_adjusted_net_profit_wei"]
            ),
            "zero_wei_residuals": True,
            "single_burn_verified": True,
            "tokens_burned_event_count": 1,
            "residuals_wei": {"reth": "0", "weth": "0"},
            "dust_sentinel_preserved": True,
        }

    light_burn = 1_230_000_000_000_000_000
    strategies = {
        "atomic_ekubo_single_0d": _atomic(
            "atomic_ekubo_single_0d",
            "executeAtomicBurnEkuboPacked",
            175_000,
            100,
            8 * eth,
            (8 * eth * rate) // wad - 30 * 10**15,
            1,
        ),
        "atomic_wsteth_two_hop_0d": _atomic(
            "atomic_wsteth_two_hop_0d",
            "executeAtomicBurnWstethTwoHopPacked",
            260_000,
            164,
            6 * eth,
            (6 * eth * rate) // wad - 25 * 10**15,
            2,
        ),
        "atomic_tri_split_0d": _atomic(
            "atomic_tri_split_0d",
            "executeAtomicBurnTriSplit",
            345_000,
            516,
            18 * eth,
            (18 * eth * rate) // wad - 85 * 10**15,
            3,
        ),
        "inventory_light_1_23_reth_0d": _inv(
            "inventory_light_1_23_reth_0d",
            98_000,
            light_burn,
            (light_burn * rate) // wad - 9 * 10**15,
            4,
        ),
        "inventory_full_whale_0d": _inv(
            "inventory_full_whale_0d",
            98_500,
            max_burn,
            (max_burn * rate) // wad - 75 * 10**15,
            5,
        ),
    }
    table = compute_multi_base_fee_comparison(
        strategies=strategies,
        base_fees_wei=base_fees,
        bribe_share_bps=bribe_share_bps,
        inventory_refill_cost_bps=refill_bps,
    )
    return {
        "schema": "oasis.reth-whale-exit-osaka-drill.v1",
        "generated_at_utc": "2026-12-31T03:00:00Z",
        "disclaimer": "Synthetic loopback Osaka Anvil drill.",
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
            "fork_block_hash": "0x" + sha256_hex(b"w50-api-fork-blk"),
            "fork_block_timestamp": 1_795_400_000,
            "fork_base_fee_wei": str(exec_bf),
            "state_block_number": 26_715_161,
            "state_block_hash": "0x" + sha256_hex(b"w50-api-state-blk"),
            "state_timestamp": 1_795_400_012,
            "execution_base_fee_wei": str(exec_bf),
            "reth_address": "0xae78736cd615f374d3085123a210448e74fc6393",
            "reth_code_sha256": sha256_hex(b"api-code-reth"),
            "ekubo_core_address": "0x00000000000014aa86c5d3c41765bb24e11bd701",
            "ekubo_code_sha256": sha256_hex(b"api-code-ekubo"),
            "univ4_pool_manager_address": "0x000000000004444c5dc75cb358380d2e3de08a90",
            "univ4_code_sha256": sha256_hex(b"api-code-univ4"),
            "univ3_pool_address": "0x553e9c493678d8606d6a5ba284643db2110df823",
            "univ3_code_sha256": sha256_hex(b"api-code-univ3"),
            "weth_address": "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",
            "weth_code_sha256": sha256_hex(b"api-code-weth"),
            "wsteth_address": "0x7f39c581f595b53c5cb19bd0b3f8da6c935e2ca0",
            "wsteth_code_sha256": sha256_hex(b"api-code-wsteth"),
            "atomic_executor_address": "0x000000000000000000000000000000000000a001",
            "inventory_executor_address": "0x000000000000000000000000000000000000a002",
            "inventory_reth_donor_address": "0x000000000000000000000000000000000000a003",
            "inventory_funding_reth_wei": str(max_burn),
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
            "tri_split_beats_ekubo_single_all_base_fees": all(
                int(r["tri_split_vs_ekubo_single_net_delta_wei"]) > 0 for r in table
            ),
            "tri_split_beats_inventory_light_all_base_fees": all(
                int(r["tri_split_vs_inventory_light_net_delta_wei"]) > 0 for r in table
            ),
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


def _valid_reth_whale_osaka_drill() -> dict[str, Any]:
    artifact = _sample_wave50_whale_osaka_drill_cli_artifact()
    digest = sha256_hex(canonical_json(artifact))
    prov = artifact["fork_provenance"]
    s = artifact["summary"]
    return {
        "available": True,
        "schema": "oasis.reth-whale-exit-osaka-drill.v1",
        "report_sha256": digest,
        "real_state_only": False,
        "shadow_only": True,
        "raw_signed_tx_redacted": True,
        "provenance": {
            "chain_id": 1,
            "hardfork": prov["hardfork"],
            "anvil_backend": prov["anvil_backend"],
            "fork_block_number": prov["fork_block_number"],
            "fork_block_hash": prov["fork_block_hash"],
            "state_block_number": prov["state_block_number"],
            "state_block_hash": prov["state_block_hash"],
            "execution_base_fee_wei": prov["execution_base_fee_wei"],
            "synthetic_whale_deposit_eth_wei": prov["synthetic_whale_exit_deposit_wei"],
            "exchange_rate_wad": prov["exchange_rate_wad"],
            "max_burnable_reth_wei": prov["max_burnable_reth_wei"],
            "inventory_refill_cost_bps": prov["inventory_refill_cost_bps"],
            "bribe_share_bps": prov["bribe_share_bps"],
        },
        "summary": {
            "all_strategies_passed": s["all_strategies_passed"],
            "all_invariants_passed": s["all_invariants_passed"],
            "strategies_executed_count": s["strategies_executed_count"],
            "strategies_passed_count": s["strategies_passed_count"],
            "all_zero_wei_residuals": s["all_zero_wei_residuals"],
            "all_single_tokens_burned_verified": s["all_single_tokens_burned_verified"],
            "tri_split_active_entrypoint": s["tri_split_active_entrypoint"],
            "tri_split_active_venues": list(s["tri_split_active_venues"]),
            "tri_split_beats_ekubo_single_all_base_fees": s[
                "tri_split_beats_ekubo_single_all_base_fees"
            ],
            "tri_split_beats_inventory_light_all_base_fees": s[
                "tri_split_beats_inventory_light_all_base_fees"
            ],
            "gas_used_by_strategy": dict(s["gas_used_by_strategy"]),
            "calldata_bytes_by_strategy": dict(s["calldata_bytes_by_strategy"]),
            "reth_burned_wei_by_strategy": dict(s["reth_burned_wei_by_strategy"]),
            "capital_deployed_reth_wei_by_strategy": dict(
                s["capital_deployed_reth_wei_by_strategy"]
            ),
            "winners_by_base_fee_wei": dict(s["winners_by_base_fee_wei"]),
        },
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _sample_wave50_beacon_countdown_cli_artifact() -> dict[str, Any]:
    """Build an unsealed Wave 50 oasis.reth-beacon-unlock-countdown.v1 CLI payload."""
    eth = 10**18
    gwei = 10**9
    genesis_time = 1_606_824_023
    genesis_root = "0x4b363db94e286120d76eb905340fdd4e54bfe9f06bf33ff6cf5ad27f511bfe95"
    head_epoch = 410_000
    head_slot = head_epoch * 32 + 10
    head_ts = genesis_time + head_slot * 12
    mp_ready = "0x0000000000000000000000000000000000003001"
    mp_imm = "0x0000000000000000000000000000000000003002"
    evidence = [
        {
            "id": 1,
            "stage": "genesis",
            "method": "GET",
            "endpoint": "/eth/v1/beacon/genesis",
            "status_code": 200,
            "request_sha256": sha256_hex(b"w50-api-bc-req-1"),
            "response_sha256": sha256_hex(b"w50-api-bc-resp-1"),
        },
        {
            "id": 2,
            "stage": "head_header",
            "method": "GET",
            "endpoint": "/eth/v1/beacon/headers/head",
            "status_code": 200,
            "request_sha256": sha256_hex(b"w50-api-bc-req-2"),
            "response_sha256": sha256_hex(b"w50-api-bc-resp-2"),
        },
        {
            "id": 3,
            "stage": "validators",
            "method": "POST",
            "endpoint": "/eth/v1/beacon/states/finalized/validators",
            "status_code": 200,
            "request_sha256": sha256_hex(b"w50-api-bc-req-3"),
            "response_sha256": sha256_hex(b"w50-api-bc-resp-3"),
        },
    ]
    ready_slot = head_epoch * 32
    ready_ts = genesis_time + ready_slot * 12
    imm_epoch = head_epoch + 50
    imm_slot = imm_epoch * 32
    imm_secs = (imm_slot - head_slot) * 12
    imm_ts = genesis_time + imm_slot * 12

    return {
        "schema": "oasis.reth-beacon-unlock-countdown.v1",
        "provenance": {
            "chain_id": 1,
            "beacon_url_redacted": "https://ethereum-beacon-api.publicnode.com",
            "state_id": "finalized",
            "genesis_time": genesis_time,
            "genesis_validators_root": genesis_root,
            "slots_per_epoch": 32,
            "seconds_per_slot": 12,
            "head_slot": head_slot,
            "head_epoch": head_epoch,
            "head_root": "0x" + sha256_hex(b"w50-api-head-root"),
            "head_timestamp_s": head_ts,
            "exit_unlocks_schema": "oasis.reth-saturn-exit-unlock-probe.v1",
            "exit_unlocks_sha256": sha256_hex(b"w50-api-exit-unlocks-src"),
            "exit_unlocks_block_number": 26_748_500,
            "exit_unlocks_block_hash": "0x" + sha256_hex(b"w50-api-exit-unlocks-blk"),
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
                        "pubkey_hex": "0x" + "11" * 48,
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
                        "pubkey_hex": "0x" + "22" * 48,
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


def _valid_reth_beacon_countdown() -> dict[str, Any]:
    artifact = _sample_wave50_beacon_countdown_cli_artifact()
    digest = sha256_hex(canonical_json(artifact))
    mps_compact = [
        {k: v for k, v in row.items() if k != "validators"} for row in artifact["megapools"]
    ]
    m0 = mps_compact[0]
    next_unlock = {
        "address": m0["address"],
        "unlock_readiness": m0["unlock_readiness"],
        "epochs_until_unlock": m0["epochs_until_unlock"],
        "seconds_until_unlock": m0["seconds_until_unlock"],
        "max_withdrawable_epoch": m0["max_withdrawable_epoch"],
        "slashed_count": m0["slashed_count"],
        "protocol_share_eth_wei": m0["protocol_share_eth_wei"],
    }
    return {
        "available": True,
        "schema": "oasis.reth-beacon-unlock-countdown.v1",
        "report_sha256": digest,
        "provenance": copy.deepcopy(artifact["provenance"]),
        "summary": copy.deepcopy(artifact["summary"]),
        "next_unlock": next_unlock,
        "megapools": mps_compact,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def test_wave50_whale_osaka_drill_and_beacon_countdown_served_across_all_six_routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wave 50 18th & 19th artifacts serve identically across summary/engines/reth-burn + ETag."""
    wod_body = _sample_wave50_whale_osaka_drill_cli_artifact()
    wod_digest = sha256_hex(canonical_json(wod_body))
    wod_sealed = {**wod_body, "report_sha256": wod_digest}
    wod_path = tmp_path / "w50_whale_osaka_drill.json"
    wod_path.write_bytes(canonical_json(wod_sealed) + b"\n")

    bcd_body = _sample_wave50_beacon_countdown_cli_artifact()
    bcd_digest = sha256_hex(canonical_json(bcd_body))
    bcd_sealed = {**bcd_body, "report_sha256": bcd_digest}
    bcd_path = tmp_path / "w50_beacon_countdown.json"
    bcd_path.write_bytes(canonical_json(bcd_sealed) + b"\n")

    monkeypatch.setattr(
        radar_cli,
        "_run_rust_and_executor_engine",
        lambda **_kw: {"cycles_evaluated": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_evm_sync_and_liquidation_engine",
        lambda **_kw: {"sync_events_applied": 1, "execution_eligible": False},
    )
    monkeypatch.setattr(
        radar_cli,
        "_run_cross_venue_and_aleph_engine",
        lambda **_kw: {
            "aleph_shm_v12": {"file_sha256": sha256_hex(b"stub-shm")},
            "execution_eligible": False,
        },
    )

    run_dir = tmp_path / "radar-w50-e2e"
    rc = radar_cli.main(
        [
            "--mode",
            "synthetic",
            "--out",
            str(run_dir),
            "--now-ms",
            str(NOW_MS),
            "--reth-whale-osaka-drill-json",
            str(wod_path),
            "--reth-beacon-countdown-json",
            str(bcd_path),
        ]
    )
    assert rc == 0
    manifest = json.loads((run_dir / "evidence_manifest.json").read_bytes())
    assert manifest["reth_whale_osaka_drill_sha256"] == wod_digest
    assert manifest["reth_beacon_countdown_sha256"] == bcd_digest

    with _radar_client(tmp_path, run_dir) as client:
        responses = {route: client.get(route) for route in RADAR_ROUTES}
        for route, resp in responses.items():
            assert resp.status_code == 200, f"{route}: {resp.text}"

        for key, expected_sha in (
            ("reth_whale_osaka_drill", wod_digest),
            ("reth_beacon_countdown", bcd_digest),
        ):
            s_sec = responses["/api/v1/radar/summary"].json()[key]
            e_sec = responses["/api/v1/radar/engines"].json()["engines"][key]
            b_sec = responses["/api/v1/radar/reth-burn"].json()[key]
            assert s_sec == e_sec == b_sec
            assert s_sec["available"] is True
            assert s_sec["report_sha256"] == expected_sha
            assert s_sec["execution_eligible"] is False
            assert s_sec["release_permitted"] is False
            assert s_sec["promotion_evaluated"] is False
            assert s_sec["counts_toward_direct_5bps_gate"] is False

        etag = responses["/api/v1/radar/reth-burn"].headers["etag"]
        assert (
            client.get("/api/v1/radar/reth-burn", headers={"If-None-Match": etag}).status_code
            == 304
        )


def _corrupt_wave50_whale_osaka_drill_cases() -> dict[str, dict[str, Any]]:
    base = _valid_reth_whale_osaka_drill()
    cases: dict[str, dict[str, Any]] = {}

    def _mut(name: str, fn: Any) -> None:
        c = copy.deepcopy(base)
        fn(c)
        cases[name] = c

    _mut("bad_schema", lambda c: c.update({"schema": "oasis.reth-whale-exit-osaka-drill.v99"}))
    _mut("unlock_execution_eligible", lambda c: c.update({"execution_eligible": True}))
    _mut("unlock_direct_gate", lambda c: c.update({"counts_toward_direct_5bps_gate": True}))
    _mut("real_state_true", lambda c: c.update({"real_state_only": True}))
    _mut("shadow_only_false", lambda c: c.update({"shadow_only": False}))
    _mut("raw_tx_unredacted", lambda c: c.update({"raw_signed_tx_redacted": False}))
    _mut(
        "float_gas",
        lambda c: c["summary"]["gas_used_by_strategy"].update({"atomic_ekubo_single_0d": 175000.5}),
    )
    _mut(
        "atomic_nonzero_capital",
        lambda c: c["summary"]["capital_deployed_reth_wei_by_strategy"].update(
            {"atomic_tri_split_0d": "1"}
        ),
    )
    _mut(
        "inventory_capital_mismatch",
        lambda c: c["summary"]["capital_deployed_reth_wei_by_strategy"].update(
            {"inventory_light_1_23_reth_0d": "1"}
        ),
    )
    _mut(
        "bad_entrypoint_venues",
        lambda c: c["summary"].update({"tri_split_active_venues": ["ekubo"]}),
    )
    _mut(
        "bad_winner",
        lambda c: c["summary"]["winners_by_base_fee_wei"].update({"50000000": "bogus"}),
    )
    _mut("bad_passed_count", lambda c: c["summary"].update({"strategies_passed_count": 4}))
    _mut("conflicting_unavailable", lambda c: c.update({"available": False}))
    return cases


def _corrupt_wave50_beacon_countdown_cases() -> dict[str, dict[str, Any]]:
    base = _valid_reth_beacon_countdown()
    cases: dict[str, dict[str, Any]] = {}

    def _mut(name: str, fn: Any) -> None:
        c = copy.deepcopy(base)
        fn(c)
        cases[name] = c

    _mut("bad_schema", lambda c: c.update({"schema": "oasis.reth-beacon-unlock-countdown.v99"}))
    _mut("unlock_execution_eligible", lambda c: c.update({"execution_eligible": True}))
    _mut("unlock_direct_gate", lambda c: c.update({"counts_toward_direct_5bps_gate": True}))
    _mut("float_head_slot", lambda c: c["provenance"].update({"head_slot": 13120010.5}))
    _mut("nonzero_rpc_cost", lambda c: c["provenance"].update({"rpc_cost_usd_micros": 1}))
    _mut("bad_head_epoch", lambda c: c["provenance"].update({"head_epoch": 410_001}))
    _mut("bad_head_ts", lambda c: c["provenance"].update({"head_timestamp_s": 1_795_000_000}))
    _mut("bad_sort_order", lambda c: c["megapools"].reverse())
    _mut("bad_readiness", lambda c: c["megapools"][1].update({"unlock_readiness": "ready_now"}))
    _mut(
        "bad_seconds_until_unlock",
        lambda c: c["megapools"][1].update({"seconds_until_unlock": 123}),
    )
    _mut("bad_next_unlock", lambda c: c["next_unlock"].update({"unlock_readiness": "near_lt_7d"}))
    _mut(
        "bad_summary_locked",
        lambda c: c["summary"].update({"total_locked_protocol_share_eth_wei": "0"}),
    )
    _mut("conflicting_unavailable", lambda c: c.update({"available": False}))
    return cases


WAVE50_WHALE_OSAKA_DRILL_CORRUPT_CASES = _corrupt_wave50_whale_osaka_drill_cases()
WAVE50_BEACON_COUNTDOWN_CORRUPT_CASES = _corrupt_wave50_beacon_countdown_cases()


@pytest.mark.parametrize("case", sorted(WAVE50_WHALE_OSAKA_DRILL_CORRUPT_CASES))
def test_wave50_whale_osaka_drill_corrupt_sections_fail_closed_across_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_whale_osaka_drill"] = WAVE50_WHALE_OSAKA_DRILL_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-w50-wod-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


@pytest.mark.parametrize("case", sorted(WAVE50_BEACON_COUNTDOWN_CORRUPT_CASES))
def test_wave50_beacon_countdown_corrupt_sections_fail_closed_across_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_beacon_countdown"] = WAVE50_BEACON_COUNTDOWN_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-w50-bcd-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


@pytest.mark.parametrize(
    ("section_key", "manifest_key", "factory"),
    [
        (
            "reth_whale_osaka_drill",
            "reth_whale_osaka_drill_sha256",
            _valid_reth_whale_osaka_drill,
        ),
        (
            "reth_beacon_countdown",
            "reth_beacon_countdown_sha256",
            _valid_reth_beacon_countdown,
        ),
    ],
)
def test_wave50_manifest_digest_tamper_fails_closed_all_six_routes(
    tmp_path: Path,
    section_key: str,
    manifest_key: str,
    factory: Any,
) -> None:
    section = factory()
    report = _v2_report()
    report[section_key] = section
    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w50-man-{section_key}",
        report,
        manifest_overrides={manifest_key: "0" * 64},
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    # Manifest carries digest while section is absent -> 503 on all 6 routes!
    report_missing = _v2_report()
    run_dir_missing, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w50-missing-{section_key}",
        report_missing,
        manifest_overrides={manifest_key: section["report_sha256"]},
    )
    with _radar_client(tmp_path, run_dir_missing) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _sample_wave51_dual_deep_whale_cli_artifact() -> dict[str, Any]:
    """Build a real sealed Wave 50 oasis.reth-dual-deep-whale-split.v1 CLI payload."""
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
    osaka_body = _sample_wave50_whale_osaka_drill_cli_artifact()
    osaka_sealed = {**osaka_body, "report_sha256": sha256_hex(canonical_json(osaka_body))}
    eth = 10**18
    return analyze_dual_deep_whale_splits(
        cl_probe=cl_probe,
        osaka_whale_drill=osaka_sealed,
        surge_deposits_eth_wei=(24 * eth, 48 * eth, 72 * eth),
        base_fees_wei=(50_000_000, 200_000_000, 1_000_000_000),
        split_grid_steps=10,
    )


def _valid_reth_dual_deep_whale() -> dict[str, Any]:
    doc = _sample_wave51_dual_deep_whale_cli_artifact()
    prov = doc["provenance"]
    params = doc["parameters"]
    cap = doc["capacity_diagnostics"]
    s = doc["summary"]
    return {
        "available": True,
        "schema": "oasis.reth-dual-deep-whale-split.v1",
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
            "wsteth_curve_source": s["wsteth_curve_source"],
            "surge_count": s["surge_count"],
            "base_fee_count": s["base_fee_count"],
            "total_cells": s["total_cells"],
            "winner_deployable_today_counts": dict(s["winner_deployable_today_counts"]),
            "winner_with_counterfactual_1tx_counts": dict(
                s["winner_with_counterfactual_1tx_counts"]
            ),
            "first_crossover_surge_eth_wei_by_base_fee": dict(
                s["first_crossover_surge_eth_wei_by_base_fee"]
            ),
            "first_counterfactual_1tx_crossover_surge_eth_wei_by_base_fee": dict(
                s["first_counterfactual_1tx_crossover_surge_eth_wei_by_base_fee"]
            ),
            "dual_2tx_wins_count": s["dual_2tx_wins_count"],
            "dual_1tx_wins_count": s["dual_1tx_wins_count"],
            "counterfactual_1tx_winner_flip_count": s["counterfactual_1tx_winner_flip_count"],
            "max_dual_2tx_gain_vs_single_wei": s["max_dual_2tx_gain_vs_single_wei"],
            "max_dual_1tx_gain_vs_single_wei": s["max_dual_1tx_gain_vs_single_wei"],
            "max_atomic_1tx_gas_savings_wei": s["max_atomic_1tx_gas_savings_wei"],
            "max_feasible_1tx_gas_savings_wei": s["max_feasible_1tx_gas_savings_wei"],
            "recommend_1tx_savings_threshold_wei": s["recommend_1tx_savings_threshold_wei"],
            "recommend_new_1tx_contract_entrypoint": s["recommend_new_1tx_contract_entrypoint"],
            "recommendation_rationale": s["recommendation_rationale"],
        },
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _sample_wave51_dual_deep_2tx_drill_cli_artifact() -> dict[str, Any]:
    """Build an unsealed Wave 51 oasis.reth-dual-deep-2tx-osaka-drill.v1 CLI payload."""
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
                "tx_hash": "0x" + sha256_hex(f"w51-api-ek-{idx}".encode()),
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
                "tx_hash": "0x" + sha256_hex(f"w51-api-ws-{idx}".encode()),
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
                    "tx_hash": "0x" + sha256_hex(f"w51-api-d1-{idx}".encode()),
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
                    "tx_hash": "0x" + sha256_hex(f"w51-api-d2-{idx}".encode()),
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
    return {
        "schema": "oasis.reth-dual-deep-2tx-osaka-drill.v1",
        "generated_at_utc": "2026-12-31T05:30:00Z",
        "disclaimer": "Synthetic loopback Osaka Anvil 2-tx drill.",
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
            "fork_block_hash": "0x" + sha256_hex(b"w51-api-fork-blk"),
            "fork_block_timestamp": 1_798_133_015,
            "fork_base_fee_wei": str(exec_bf),
            "state_block_number": 26_747_145,
            "state_block_hash": "0x" + sha256_hex(b"w51-api-state-blk"),
            "state_timestamp": 1_798_133_027,
            "execution_base_fee_wei": str(exec_bf),
            "reth_address": "0xae78736cd615f374d3085123a210448e74fc6393",
            "reth_code_sha256": sha256_hex(b"w51-api-code-reth"),
            "ekubo_core_address": "0x00000000000014aa86c5d3c41765bb24e11bd701",
            "ekubo_code_sha256": sha256_hex(b"w51-api-code-ekubo"),
            "univ4_pool_manager_address": "0x000000000004444c5dc75cb358380d2e3de08a90",
            "univ4_code_sha256": sha256_hex(b"w51-api-code-univ4"),
            "weth_address": "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",
            "weth_code_sha256": sha256_hex(b"w51-api-code-weth"),
            "wsteth_address": "0x7f39c581f595b53c5cb19bd0b3f8da6c935e2ca0",
            "wsteth_code_sha256": sha256_hex(b"w51-api-code-wsteth"),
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


def _valid_reth_dual_deep_2tx_drill() -> dict[str, Any]:
    body = _sample_wave51_dual_deep_2tx_drill_cli_artifact()
    digest = sha256_hex(canonical_json(body))
    prov = body["fork_provenance"]
    s = {
        k: v
        for k, v in body["summary"].items()
        if k
        not in {
            "shadow_only",
            "execution_eligible",
            "release_permitted",
            "promotion_evaluated",
            "counts_toward_direct_5bps_gate",
        }
    }
    return {
        "available": True,
        "schema": "oasis.reth-dual-deep-2tx-osaka-drill.v1",
        "report_sha256": digest,
        "real_state_only": False,
        "shadow_only": True,
        "raw_signed_tx_redacted": True,
        "provenance": {
            "chain_id": 1,
            "hardfork": prov["hardfork"],
            "anvil_backend": prov["anvil_backend"],
            "fork_block_number": prov["fork_block_number"],
            "fork_block_hash": prov["fork_block_hash"],
            "state_block_number": prov["state_block_number"],
            "state_block_hash": prov["state_block_hash"],
            "execution_base_fee_wei": prov["execution_base_fee_wei"],
            "exchange_rate_wad": prov["exchange_rate_wad"],
            "ekubo_direct_pool_id": prov["ekubo_direct_pool_id"],
            "wsteth_leg1_pool_id": prov["wsteth_leg1_pool_id"],
            "wsteth_leg2_pool_id": prov["wsteth_leg2_pool_id"],
            "pool_disjointness_verified": True,
            "surge_deposits_eth_wei": list(prov["surge_deposits_eth_wei"]),
            "base_fees_wei": list(prov["base_fees_wei"]),
            "bribe_share_bps": prov["bribe_share_bps"],
            "counterfactual_1tx_gas_estimate": prov["counterfactual_1tx_gas_estimate"],
            "counterfactual_only": True,
        },
        "summary": s,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _mutate_wave51_section(base: dict[str, Any], fn: Any) -> dict[str, Any]:
    out = copy.deepcopy(base)
    fn(out)
    return out


WAVE51_DUAL_DEEP_WHALE_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "bad_schema": _mutate_wave51_section(
        _valid_reth_dual_deep_whale(),
        lambda s: s.update({"schema": "oasis.reth-dual-deep-whale-split.v99"}),
    ),
    "unlock_execution_eligible": _mutate_wave51_section(
        _valid_reth_dual_deep_whale(), lambda s: s.update({"execution_eligible": True})
    ),
    "unlock_direct_gate": _mutate_wave51_section(
        _valid_reth_dual_deep_whale(), lambda s: s.update({"counts_toward_direct_5bps_gate": True})
    ),
    "shadow_false": _mutate_wave51_section(
        _valid_reth_dual_deep_whale(), lambda s: s.update({"shadow_only": False})
    ),
    "nonzero_rpc_cost": _mutate_wave51_section(
        _valid_reth_dual_deep_whale(), lambda s: s.update({"rpc_cost_usd_micros": 1})
    ),
    "float_gas": _mutate_wave51_section(
        _valid_reth_dual_deep_whale(), lambda s: s["parameters"].update({"ekubo_0d_gas": 175000.5})
    ),
    "bad_capacity_sum": _mutate_wave51_section(
        _valid_reth_dual_deep_whale(),
        lambda s: s["capacity_diagnostics"].update(
            {"combined_disjoint_max_fillable_reth_wei": "0"}
        ),
    ),
    "bad_win_count": _mutate_wave51_section(
        _valid_reth_dual_deep_whale(),
        lambda s: s["summary"].update({"dual_2tx_wins_count": 99}),
    ),
    "bad_recommend_1tx": _mutate_wave51_section(
        _valid_reth_dual_deep_whale(),
        lambda s: s["summary"].update(
            {
                "recommend_new_1tx_contract_entrypoint": not s["summary"][
                    "recommend_new_1tx_contract_entrypoint"
                ]
            }
        ),
    ),
}

WAVE51_DUAL_DEEP_2TX_DRILL_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "bad_schema": _mutate_wave51_section(
        _valid_reth_dual_deep_2tx_drill(),
        lambda s: s.update({"schema": "oasis.reth-dual-deep-2tx-osaka-drill.v99"}),
    ),
    "unlock_execution_eligible": _mutate_wave51_section(
        _valid_reth_dual_deep_2tx_drill(), lambda s: s.update({"execution_eligible": True})
    ),
    "unlock_direct_gate": _mutate_wave51_section(
        _valid_reth_dual_deep_2tx_drill(),
        lambda s: s.update({"counts_toward_direct_5bps_gate": True}),
    ),
    "real_state_true": _mutate_wave51_section(
        _valid_reth_dual_deep_2tx_drill(), lambda s: s.update({"real_state_only": True})
    ),
    "shadow_false": _mutate_wave51_section(
        _valid_reth_dual_deep_2tx_drill(), lambda s: s.update({"shadow_only": False})
    ),
    "raw_tx_unredacted": _mutate_wave51_section(
        _valid_reth_dual_deep_2tx_drill(), lambda s: s.update({"raw_signed_tx_redacted": False})
    ),
    "bad_pool_disjoint": _mutate_wave51_section(
        _valid_reth_dual_deep_2tx_drill(),
        lambda s: s["provenance"].update(
            {"wsteth_leg1_pool_id": s["provenance"]["ekubo_direct_pool_id"]}
        ),
    ),
    "cf_only_false": _mutate_wave51_section(
        _valid_reth_dual_deep_2tx_drill(),
        lambda s: s["provenance"].update({"counterfactual_only": False}),
    ),
    "float_gas": _mutate_wave51_section(
        _valid_reth_dual_deep_2tx_drill(),
        lambda s: s["summary"]["measured_gas_by_surge"][0].update(
            {"dual_2tx_tx1_gas_used": 225950.5}
        ),
    ),
    "bad_combined_gas": _mutate_wave51_section(
        _valid_reth_dual_deep_2tx_drill(),
        lambda s: s["summary"]["measured_gas_by_surge"][0].update(
            {"dual_2tx_combined_gas_used": 999_999}
        ),
    ),
    "bad_dual_wins": _mutate_wave51_section(
        _valid_reth_dual_deep_2tx_drill(),
        lambda s: s["summary"].update({"dual_2tx_wins_count": 0}),
    ),
}


def test_wave51_dual_deep_whale_and_2tx_drill_cli_to_api_all_six_routes(tmp_path: Path) -> None:
    whale_art = _sample_wave51_dual_deep_whale_cli_artifact()
    whale_path = tmp_path / "w51_ddw.json"
    whale_path.write_bytes(canonical_json(whale_art))

    drill_body = _sample_wave51_dual_deep_2tx_drill_cli_artifact()
    drill_sealed = {**drill_body, "report_sha256": sha256_hex(canonical_json(drill_body))}
    drill_path = tmp_path / "w51_dd2.json"
    drill_path.write_bytes(canonical_json(drill_sealed))

    run_dir = tmp_path / "radar-w51-e2e"
    manifest = radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_dir,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_dual_deep_whale_json=whale_path,
        reth_dual_deep_2tx_drill_json=drill_path,
    )
    assert manifest["reth_dual_deep_whale_sha256"] == whale_art["report_sha256"]
    assert manifest["reth_dual_deep_2tx_drill_sha256"] == drill_sealed["report_sha256"]

    with _radar_client(tmp_path, run_dir) as client:
        responses = {route: client.get(route) for route in RADAR_ROUTES}
        for route, resp in responses.items():
            assert resp.status_code == 200, route
        summary_j = responses["/api/v1/radar/summary"].json()
        engines_j = responses["/api/v1/radar/engines"].json()["engines"]
        reth_j = responses["/api/v1/radar/reth-burn"].json()
        for key in ("reth_dual_deep_whale", "reth_dual_deep_2tx_drill"):
            assert summary_j[key] == engines_j[key] == reth_j[key]
            assert summary_j[key]["available"] is True
            assert summary_j[key]["execution_eligible"] is False
            assert summary_j[key]["counts_toward_direct_5bps_gate"] is False


@pytest.mark.parametrize("case", sorted(WAVE51_DUAL_DEEP_WHALE_CORRUPT_CASES))
def test_wave51_dual_deep_whale_corrupt_sections_fail_closed_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_dual_deep_whale"] = WAVE51_DUAL_DEEP_WHALE_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-w51-ddw-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


@pytest.mark.parametrize("case", sorted(WAVE51_DUAL_DEEP_2TX_DRILL_CORRUPT_CASES))
def test_wave51_dual_deep_2tx_drill_corrupt_sections_fail_closed_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_dual_deep_2tx_drill"] = WAVE51_DUAL_DEEP_2TX_DRILL_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-w51-dd2-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


@pytest.mark.parametrize(
    ("section_key", "manifest_key", "factory"),
    [
        (
            "reth_dual_deep_whale",
            "reth_dual_deep_whale_sha256",
            _valid_reth_dual_deep_whale,
        ),
        (
            "reth_dual_deep_2tx_drill",
            "reth_dual_deep_2tx_drill_sha256",
            _valid_reth_dual_deep_2tx_drill,
        ),
    ],
)
def test_wave51_manifest_digest_tamper_fails_closed_all_six_routes(
    tmp_path: Path,
    section_key: str,
    manifest_key: str,
    factory: Any,
) -> None:
    section = factory()
    report = _v2_report()
    report[section_key] = section
    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w51-man-{section_key}",
        report,
        manifest_overrides={manifest_key: "0" * 64},
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    report_missing = _v2_report()
    run_dir_missing, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w51-missing-{section_key}",
        report_missing,
        manifest_overrides={manifest_key: section["report_sha256"]},
    )
    with _radar_client(tmp_path, run_dir_missing) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _sample_wave52_wsteth_pools_snapshot_cli_artifact(tmp_path: Path) -> dict[str, Any]:
    """Build a real sealed Wave 51 oasis.reth-wsteth-pools-snapshot.v1 CLI payload."""
    rpc = _MockWstethMainnetRpc()
    return probe_wsteth_pools_snapshot(
        ledger_path=tmp_path / "w52_api_wsteth_ledger.sqlite3",
        http_post=rpc,
        clock=_make_wsteth_tick_clock(),
        sleep_ms=lambda _ms: None,
    )


def _sample_wave52_saturn_unlock_calendar_cli_artifacts(
    tmp_path: Path,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build real sealed Wave 51 initial and transitioned Saturn unlock calendars."""
    eth = 10**18
    head_slot_0 = _CAL_HEAD_SLOT
    head_epoch_0 = head_slot_0 // 32
    mp_imm = _cal_addr(0x5211)
    mp_sched = _cal_addr(0x5212)
    pk_imm = _cal_pubkey(5211)
    pk_sched = _cal_pubkey(5212)

    exit_0 = _make_cal_exit_report(
        [
            {
                "address": mp_imm,
                "node_address": _cal_addr(0x9511),
                "protocol_share_eth_wei": 6 * eth,
                "baseline_exiting_validator_count": 1,
                "baseline_pending_rewards_wei": 5 * eth,
                "baseline_protocol_share_eth_wei": 5 * eth,
                "exiting_validators": [_cal_exit_val(0, pk_imm)],
            },
            {
                "address": mp_sched,
                "node_address": _cal_addr(0x9512),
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
                index=52_101,
                pubkey=pk_imm,
                withdrawal_credentials=_cal_cred_01(mp_imm),
                status="active_exiting",
                withdrawable_epoch=head_epoch_0 + 20,
            ),
            pk_sched: _cal_beacon_val(
                index=52_102,
                pubkey=pk_sched,
                withdrawal_credentials=_cal_cred_01(mp_sched),
                status="active_exiting",
                withdrawable_epoch=head_epoch_0 + 500,
            ),
        },
        head_slot=head_slot_0,
        tag="w52_api_cal0",
    )
    cal_initial = build_saturn_unlock_calendar(
        exit_unlocks=exit_0,
        beacon_countdown=beacon_0,
    )

    head_slot_1 = head_slot_0 + 640
    exit_1 = _make_cal_exit_report(
        [
            {
                "address": mp_imm,
                "node_address": _cal_addr(0x9511),
                "protocol_share_eth_wei": 6 * eth,
                "baseline_exiting_validator_count": 1,
                "baseline_pending_rewards_wei": 5 * eth,
                "baseline_protocol_share_eth_wei": 5 * eth,
                "exiting_validators": [],
            },
            {
                "address": mp_sched,
                "node_address": _cal_addr(0x9512),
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
                index=52_102,
                pubkey=pk_sched,
                withdrawal_credentials=_cal_cred_01(mp_sched),
                status="active_exiting",
                withdrawable_epoch=head_epoch_0 + 500,
            ),
        },
        head_slot=head_slot_1,
        tag="w52_api_cal1",
    )
    cal_transitioned = build_saturn_unlock_calendar(
        exit_unlocks=exit_1,
        beacon_countdown=beacon_1,
        previous_calendar=cal_initial,
    )
    return cal_initial, cal_transitioned


def _valid_reth_wsteth_pools_snapshot() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        raw = _sample_wave52_wsteth_pools_snapshot_cli_artifact(tmp_dir)
        path = tmp_dir / "snap.json"
        path.write_bytes(canonical_json(raw))
        return radar_cli._ingest_reth_wsteth_pools_snapshot(path)


def _valid_reth_saturn_unlock_calendar(*, with_transitions: bool = True) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        cal_init, cal_tr = _sample_wave52_saturn_unlock_calendar_cli_artifacts(tmp_dir)
        chosen = cal_tr if with_transitions else cal_init
        path = tmp_dir / "cal.json"
        path.write_bytes(canonical_json(chosen))
        return radar_cli._ingest_reth_saturn_unlock_calendar(path)


def _mutate_wave52_section(
    base: dict[str, Any], fn: Callable[[dict[str, Any]], Any]
) -> dict[str, Any]:
    out = copy.deepcopy(base)
    fn(out)
    return out


_W52_BASE_SNAP = _valid_reth_wsteth_pools_snapshot()
_W52_BASE_CAL_TR = _valid_reth_saturn_unlock_calendar(with_transitions=True)
_W52_BASE_CAL_INIT = _valid_reth_saturn_unlock_calendar(with_transitions=False)

WAVE52_WSTETH_POOLS_SNAPSHOT_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "bad_schema": _mutate_wave52_section(
        _W52_BASE_SNAP,
        lambda s: s.update({"schema": "oasis.reth-wsteth-pools-snapshot.v99"}),
    ),
    "unlock_execution_eligible": _mutate_wave52_section(
        _W52_BASE_SNAP, lambda s: s.update({"execution_eligible": True})
    ),
    "unlock_direct_gate": _mutate_wave52_section(
        _W52_BASE_SNAP, lambda s: s.update({"counts_toward_direct_5bps_gate": True})
    ),
    "shadow_false": _mutate_wave52_section(
        _W52_BASE_SNAP, lambda s: s.update({"shadow_only": False})
    ),
    "bad_chain_id": _mutate_wave52_section(_W52_BASE_SNAP, lambda s: s.update({"chain_id": 8453})),
    "nonzero_rpc_cost": _mutate_wave52_section(
        _W52_BASE_SNAP, lambda s: s["provenance"].update({"rpc_cost_usd_micros": 1})
    ),
    "float_ticks": _mutate_wave52_section(
        _W52_BASE_SNAP, lambda s: s["summary"].update({"ekubo_ticks_probed": 32.5})
    ),
    "bad_total_univ4_ticks_fetched": _mutate_wave52_section(
        _W52_BASE_SNAP, lambda s: s["summary"].update({"total_univ4_ticks_fetched": 999})
    ),
    "bad_subcall_pass3": _mutate_wave52_section(
        _W52_BASE_SNAP,
        lambda s: s["provenance"]["subcall_counts"].update({"pass3_ticks": 999}),
    ),
    "bad_ekubo_init_exceeds_probed": _mutate_wave52_section(
        _W52_BASE_SNAP, lambda s: s["summary"].update({"ekubo_initialized_ticks_found": 999})
    ),
    "bad_ladder_quoted_count": _mutate_wave52_section(
        _W52_BASE_SNAP, lambda s: s["summary"].update({"sample_ladder_quoted_count": 0})
    ),
    "bad_max_sample_quoted": _mutate_wave52_section(
        _W52_BASE_SNAP, lambda s: s["summary"].update({"max_sample_quoted_reth_wei": None})
    ),
    "bad_ladder_spread_wei": _mutate_wave52_section(
        _W52_BASE_SNAP,
        lambda s: s["summary"]["sample_quote_ladder"][0].update({"gross_spread_wei": "123456789"}),
    ),
}

WAVE52_SATURN_UNLOCK_CALENDAR_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "bad_schema": _mutate_wave52_section(
        _W52_BASE_CAL_TR,
        lambda s: s.update({"schema": "oasis.reth-saturn-unlock-calendar.v99"}),
    ),
    "unlock_execution_eligible": _mutate_wave52_section(
        _W52_BASE_CAL_TR, lambda s: s.update({"execution_eligible": True})
    ),
    "unlock_direct_gate": _mutate_wave52_section(
        _W52_BASE_CAL_TR, lambda s: s.update({"counts_toward_direct_5bps_gate": True})
    ),
    "shadow_false": _mutate_wave52_section(
        _W52_BASE_CAL_TR, lambda s: s.update({"shadow_only": False})
    ),
    "bad_chain_id": _mutate_wave52_section(_W52_BASE_CAL_TR, lambda s: s.update({"chain_id": 10})),
    "nonzero_rpc_cost": _mutate_wave52_section(
        _W52_BASE_CAL_TR, lambda s: s.update({"rpc_cost_usd_micros": 1})
    ),
    "float_poll": _mutate_wave52_section(
        _W52_BASE_CAL_TR,
        lambda s: s["schedule"].update({"recommended_next_poll_seconds": 12.5}),
    ),
    "bad_global_alert_level": _mutate_wave52_section(
        _W52_BASE_CAL_TR, lambda s: s["schedule"].update({"global_alert_level": "info"})
    ),
    "bad_megapools_tracked": _mutate_wave52_section(
        _W52_BASE_CAL_TR, lambda s: s["summary"].update({"megapools_tracked": 99})
    ),
    "bad_next_poll_utc": _mutate_wave52_section(
        _W52_BASE_CAL_TR,
        lambda s: s["schedule"].update({"recommended_next_poll_utc": "2099-01-01T00:00:00Z"}),
    ),
    "bad_state_counts": _mutate_wave52_section(
        _W52_BASE_CAL_TR,
        lambda s: s["summary"]["state_counts"].update({"distributed_or_drained": 9}),
    ),
    "bad_total_locked_wei": _mutate_wave52_section(
        _W52_BASE_CAL_TR,
        lambda s: s["summary"].update({"total_locked_protocol_share_eth_wei": "0"}),
    ),
    "bad_accrual_projection_only_false": _mutate_wave52_section(
        _W52_BASE_CAL_TR,
        lambda s: s["megapools"][0]["accrual_projection"].update({"projection_only": False}),
    ),
    "bad_transitions_elapsed_slots": _mutate_wave52_section(
        _W52_BASE_CAL_TR,
        lambda s: s["transitions"].update({"elapsed_slots": 999_999}),
    ),
    "bad_transitions_drift_flag": _mutate_wave52_section(
        _W52_BASE_CAL_TR,
        lambda s: s["transitions"].update({"countdown_drift_detected": True}),
    ),
    "bad_transitions_non_null_without_prev": _mutate_wave52_section(
        _W52_BASE_CAL_INIT,
        lambda s: s.update({"transitions": copy.deepcopy(_W52_BASE_CAL_TR["transitions"])}),
    ),
}


def test_wave52_wsteth_pools_snapshot_and_saturn_calendar_cli_to_api_all_six_routes(
    tmp_path: Path,
) -> None:
    snap_art = _sample_wave52_wsteth_pools_snapshot_cli_artifact(tmp_path)
    snap_path = tmp_path / "w52_snap.json"
    snap_path.write_bytes(canonical_json(snap_art))

    cal_init, cal_tr = _sample_wave52_saturn_unlock_calendar_cli_artifacts(tmp_path)
    cal_tr_path = tmp_path / "w52_cal_tr.json"
    cal_tr_path.write_bytes(canonical_json(cal_tr))

    run_dir = tmp_path / "radar-w52-e2e"
    manifest = radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_dir,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_wsteth_pools_snapshot_json=snap_path,
        reth_saturn_unlock_calendar_json=cal_tr_path,
    )
    assert manifest["reth_wsteth_pools_snapshot_sha256"] == snap_art["report_sha256"]
    assert manifest["reth_saturn_unlock_calendar_sha256"] == cal_tr["report_sha256"]

    with _radar_client(tmp_path, run_dir) as client:
        responses = {route: client.get(route) for route in RADAR_ROUTES}
        for route, resp in responses.items():
            assert resp.status_code == 200, route
        summary_j = responses["/api/v1/radar/summary"].json()
        engines_j = responses["/api/v1/radar/engines"].json()["engines"]
        reth_j = responses["/api/v1/radar/reth-burn"].json()
        for key in ("reth_wsteth_pools_snapshot", "reth_saturn_unlock_calendar"):
            assert summary_j[key] == engines_j[key] == reth_j[key]
            assert summary_j[key]["available"] is True
            assert summary_j[key]["chain_id"] == 1
            assert summary_j[key]["shadow_only"] is True
            assert summary_j[key]["execution_eligible"] is False
            assert summary_j[key]["release_permitted"] is False
            assert summary_j[key]["promotion_evaluated"] is False
            assert summary_j[key]["counts_toward_direct_5bps_gate"] is False
        assert summary_j["reth_saturn_unlock_calendar"]["transitions"] is not None

    # Initial calendar (transitions=None) also serves cleanly across all 6 routes.
    cal_init_path = tmp_path / "w52_cal_init.json"
    cal_init_path.write_bytes(canonical_json(cal_init))
    run_init = tmp_path / "radar-w52-init"
    radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_init,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_saturn_unlock_calendar_json=cal_init_path,
    )
    with _radar_client(tmp_path, run_init) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 200, route
        reth_init = client.get("/api/v1/radar/reth-burn").json()
        assert reth_init["reth_saturn_unlock_calendar"]["transitions"] is None
        assert "reth_wsteth_pools_snapshot" not in reth_init


@pytest.mark.parametrize("case", sorted(WAVE52_WSTETH_POOLS_SNAPSHOT_CORRUPT_CASES))
def test_wave52_wsteth_pools_snapshot_corrupt_sections_fail_closed_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_wsteth_pools_snapshot"] = WAVE52_WSTETH_POOLS_SNAPSHOT_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-w52-snap-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


@pytest.mark.parametrize("case", sorted(WAVE52_SATURN_UNLOCK_CALENDAR_CORRUPT_CASES))
def test_wave52_saturn_unlock_calendar_corrupt_sections_fail_closed_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_saturn_unlock_calendar"] = WAVE52_SATURN_UNLOCK_CALENDAR_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-w52-cal-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


@pytest.mark.parametrize(
    ("section_key", "manifest_key", "section"),
    [
        (
            "reth_wsteth_pools_snapshot",
            "reth_wsteth_pools_snapshot_sha256",
            _W52_BASE_SNAP,
        ),
        (
            "reth_saturn_unlock_calendar",
            "reth_saturn_unlock_calendar_sha256",
            _W52_BASE_CAL_TR,
        ),
    ],
)
def test_wave52_manifest_digest_tamper_fails_closed_all_six_routes(
    tmp_path: Path,
    section_key: str,
    manifest_key: str,
    section: dict[str, Any],
) -> None:
    report = _v2_report()
    report[section_key] = copy.deepcopy(section)
    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w52-man-{section_key}",
        report,
        manifest_overrides={manifest_key: "0" * 64},
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    report_missing = _v2_report()
    run_dir_missing, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w52-missing-{section_key}",
        report_missing,
        manifest_overrides={manifest_key: section["report_sha256"]},
    )
    with _radar_client(tmp_path, run_dir_missing) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _sample_wave53_dual_deep_multiblock_cli_artifacts() -> tuple[dict[str, Any], dict[str, Any]]:
    """Build real sealed Wave 52 multiblock replay reports (preserve & review verdicts)."""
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
    mb_review = aggregate_dual_deep_2tx_drills(
        drills_preserve[:2],
        source_file_sha256s=None,
        recommend_1tx_savings_threshold_wei=1,
    )
    return mb_preserve, mb_review


def _valid_reth_dual_deep_multiblock(*, review_verdict: bool = False) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        mb_preserve, mb_review = _sample_wave53_dual_deep_multiblock_cli_artifacts()
        chosen = mb_review if review_verdict else mb_preserve
        path = tmp_dir / "mb.json"
        path.write_bytes(canonical_json(chosen))
        return radar_cli._ingest_reth_dual_deep_multiblock(path)


_W53_BASE_MB = _valid_reth_dual_deep_multiblock(review_verdict=False)


def _tamper_sum_preserving_wins(sec: dict[str, Any]) -> None:
    sec["summary"]["dual_2tx_wins_total"] -= 1
    sec["summary"]["none_profitable_total"] += 1
    tot = sec["summary"]["total_cells_evaluated"]
    sec["summary"]["dual_2tx_win_rate_bps"] = (
        sec["summary"]["dual_2tx_wins_total"] * 10_000
    ) // tot


WAVE53_DUAL_DEEP_MULTIBLOCK_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "bad_schema": _mutate_wave52_section(
        _W53_BASE_MB,
        lambda s: s.update({"schema": "oasis.reth-dual-deep-multiblock-replay.v99"}),
    ),
    "unlock_execution_eligible": _mutate_wave52_section(
        _W53_BASE_MB, lambda s: s.update({"execution_eligible": True})
    ),
    "unlock_release_permitted": _mutate_wave52_section(
        _W53_BASE_MB, lambda s: s.update({"release_permitted": True})
    ),
    "unlock_promotion_evaluated": _mutate_wave52_section(
        _W53_BASE_MB, lambda s: s.update({"promotion_evaluated": True})
    ),
    "unlock_direct_gate": _mutate_wave52_section(
        _W53_BASE_MB, lambda s: s.update({"counts_toward_direct_5bps_gate": True})
    ),
    "shadow_false": _mutate_wave52_section(
        _W53_BASE_MB, lambda s: s.update({"shadow_only": False})
    ),
    "real_state_true": _mutate_wave52_section(
        _W53_BASE_MB, lambda s: s.update({"real_state_only": True})
    ),
    "raw_tx_unredacted": _mutate_wave52_section(
        _W53_BASE_MB, lambda s: s.update({"raw_signed_tx_redacted": False})
    ),
    "float_combined_gas_median": _mutate_wave52_section(
        _W53_BASE_MB,
        lambda s: s["summary"].update(
            {"combined_gas_median": s["summary"]["combined_gas_median"] + 0.5}
        ),
    ),
    "all_blocks_invariants_false": _mutate_wave52_section(
        _W53_BASE_MB,
        lambda s: s["summary"].update({"all_blocks_invariants_passed": False}),
    ),
    "bad_block_span": _mutate_wave52_section(
        _W53_BASE_MB, lambda s: s["summary"].update({"block_span": 41})
    ),
    "bad_total_cells_evaluated": _mutate_wave52_section(
        _W53_BASE_MB, lambda s: s["summary"].update({"total_cells_evaluated": 61})
    ),
    "bad_dual_2tx_wins_total": _mutate_wave52_section(
        _W53_BASE_MB, lambda s: s["summary"].update({"dual_2tx_wins_total": 0})
    ),
    "bad_dual_2tx_wins_sum_preserving_vs_blocks": _mutate_wave52_section(
        _W53_BASE_MB, _tamper_sum_preserving_wins
    ),
    "bad_dual_2tx_win_rate_bps": _mutate_wave52_section(
        _W53_BASE_MB, lambda s: s["summary"].update({"dual_2tx_win_rate_bps": 1})
    ),
    "bad_worst_case_gain_exceeds_best": _mutate_wave52_section(
        _W53_BASE_MB,
        lambda s: s["summary"].update({"worst_case_dual_2tx_gain_wei": "9999999999999999999999"}),
    ),
    "bad_worst_case_gain_mismatch_blocks": _mutate_wave52_section(
        _W53_BASE_MB,
        lambda s: s["summary"].update({"worst_case_dual_2tx_gain_wei": "-1"}),
    ),
    "bad_combined_gas_median_out_of_range": _mutate_wave52_section(
        _W53_BASE_MB,
        lambda s: s["summary"].update(
            {"combined_gas_median": s["summary"]["combined_gas_max"] + 1}
        ),
    ),
    "bad_counterfactual_only_false": _mutate_wave52_section(
        _W53_BASE_MB, lambda s: s["summary"].update({"counterfactual_only": False})
    ),
    "bad_architectural_verdict_flipped": _mutate_wave52_section(
        _W53_BASE_MB,
        lambda s: s["summary"].update({"architectural_verdict": "review_1tx_entrypoint"}),
    ),
    "bad_architectural_verdict_unknown": _mutate_wave52_section(
        _W53_BASE_MB,
        lambda s: s["summary"].update({"architectural_verdict": "deploy_1tx_now"}),
    ),
    "bad_recommend_1tx_mismatch": _mutate_wave52_section(
        _W53_BASE_MB,
        lambda s: s["summary"].update({"recommend_new_1tx_contract_entrypoint": True}),
    ),
    "bad_source_drills_digest_sha256": _mutate_wave52_section(
        _W53_BASE_MB,
        lambda s: s["provenance"].update({"source_drills_digest_sha256": "a" * 64}),
    ),
    "bad_non_ascending_blocks": _mutate_wave52_section(
        _W53_BASE_MB,
        lambda s: s["per_block_summaries"][1].update({"fork_block_number": 24_700_000}),
    ),
    "bad_extra_top_level_key": _mutate_wave52_section(
        _W53_BASE_MB, lambda s: s.update({"unexpected_key": 1})
    ),
    "bad_unavailable_with_payload": {
        "available": False,
        "schema": _W53_BASE_MB["schema"],
        "report_sha256": None,
        "real_state_only": None,
        "shadow_only": None,
        "raw_signed_tx_redacted": None,
        "provenance": None,
        "per_block_summaries": None,
        "summary": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    },
}


def test_wave53_dual_deep_multiblock_cli_to_api_all_six_routes(tmp_path: Path) -> None:
    mb_preserve, mb_review = _sample_wave53_dual_deep_multiblock_cli_artifacts()
    preserve_path = tmp_path / "w53_mb_preserve.json"
    preserve_path.write_bytes(canonical_json(mb_preserve))
    review_path = tmp_path / "w53_mb_review.json"
    review_path.write_bytes(canonical_json(mb_review))

    # 1. preserve_eip170_use_2tx (4 blocks, file sha256s populated) serves across all 6 routes.
    run_dir = tmp_path / "radar-w53-e2e-preserve"
    manifest = radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_dir,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_dual_deep_multiblock_json=preserve_path,
    )
    assert manifest["reth_dual_deep_multiblock_sha256"] == mb_preserve["report_sha256"]

    with _radar_client(tmp_path, run_dir) as client:
        responses = {route: client.get(route) for route in RADAR_ROUTES}
        for route, resp in responses.items():
            assert resp.status_code == 200, route
        summary_j = responses["/api/v1/radar/summary"].json()
        engines_j = responses["/api/v1/radar/engines"].json()["engines"]
        reth_j = responses["/api/v1/radar/reth-burn"].json()
        key = "reth_dual_deep_multiblock"
        assert summary_j[key] == engines_j[key] == reth_j[key]
        sec = summary_j[key]
        assert sec["available"] is True
        assert sec["shadow_only"] is True
        assert sec["real_state_only"] is False
        assert sec["raw_signed_tx_redacted"] is True
        assert sec["execution_eligible"] is False
        assert sec["release_permitted"] is False
        assert sec["promotion_evaluated"] is False
        assert sec["counts_toward_direct_5bps_gate"] is False
        assert sec["summary"]["blocks_evaluated_count"] == 4
        assert sec["summary"]["block_span"] == 40
        assert sec["summary"]["total_cells_evaluated"] == 60
        assert sec["summary"]["architectural_verdict"] == "preserve_eip170_use_2tx"

    # 2. review_1tx_entrypoint (2 blocks, source_drill_file_sha256s=None) also serves cleanly.
    run_rev = tmp_path / "radar-w53-e2e-review"
    radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_rev,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_dual_deep_multiblock_json=review_path,
    )
    with _radar_client(tmp_path, run_rev) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200, route
        reth_rev = client.get("/api/v1/radar/reth-burn").json()
        assert reth_rev["reth_dual_deep_multiblock"]["summary"]["architectural_verdict"] == (
            "review_1tx_entrypoint"
        )
        assert (
            reth_rev["reth_dual_deep_multiblock"]["provenance"]["source_drill_file_sha256s"] is None
        )

    # 3. Legacy bundle omitting 24th artifact remains 100% backwards-compatible.
    run_legacy = tmp_path / "radar-w53-legacy"
    radar_cli.run_radar(mode="synthetic", out_dir=run_legacy, now_ms=NOW_MS, bench_iters=5)
    with _radar_client(tmp_path, run_legacy) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200, route
        assert "reth_dual_deep_multiblock" not in client.get("/api/v1/radar/reth-burn").json()


@pytest.mark.parametrize("case", sorted(WAVE53_DUAL_DEEP_MULTIBLOCK_CORRUPT_CASES))
def test_wave53_dual_deep_multiblock_corrupt_sections_fail_closed_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    report = _v2_report()
    report["reth_dual_deep_multiblock"] = WAVE53_DUAL_DEEP_MULTIBLOCK_CORRUPT_CASES[case]
    run_dir, _ = _write_radar_bundle(tmp_path / f"radar-bad-w53-mb-{case}", report)
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def test_wave53_manifest_digest_tamper_fails_closed_all_six_routes(tmp_path: Path) -> None:
    report = _v2_report()
    report["reth_dual_deep_multiblock"] = copy.deepcopy(_W53_BASE_MB)
    run_dir, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w53-man-mismatch",
        report,
        manifest_overrides={"reth_dual_deep_multiblock_sha256": "0" * 64},
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    report_missing = _v2_report()
    run_dir_missing, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w53-man-missing",
        report_missing,
        manifest_overrides={"reth_dual_deep_multiblock_sha256": _W53_BASE_MB["report_sha256"]},
    )
    with _radar_client(tmp_path, run_dir_missing) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _sample_wave54_dual_deep_shadow_bundle_cli_artifacts() -> dict[str, dict[str, Any]]:
    """Build real sealed Wave 54 shadow bundle artifacts (live 2-tx, offline 1-tx, none)."""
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
    none_prof = build_dual_deep_2tx_shadow_bundle(
        cl_probe=probe,
        wsteth_pools=pools,
        bridge=None,
        allow_python_fallback=True,
        surge_deposit_eth_wei=24 * eth,
        base_fee_wei=50_000 * gwei,
        perf_counter_ns=_make_w54_perf_clock(),
    )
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
    return {
        "dual_live": dual_live,
        "ekubo_1tx": ekubo_1tx,
        "wsteth_1tx": wsteth_1tx,
        "none_prof": none_prof,
    }


def _valid_reth_dual_deep_shadow_bundle(*, variant: str = "dual_live") -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        chosen = _sample_wave54_dual_deep_shadow_bundle_cli_artifacts()[variant]
        path = tmp_dir / "shadow_bundle.json"
        path.write_bytes(canonical_json(chosen))
        return radar_cli._ingest_reth_dual_deep_shadow_bundle(path)


_W54_BASE_SB = _valid_reth_dual_deep_shadow_bundle(variant="dual_live")


def _reseal_w54_section(
    base: dict[str, Any],
    mutate_fn: Callable[[dict[str, Any]], Any],
    *,
    reseal_plan: bool = False,
    reseal_report: bool = True,
    sync_summary: bool = True,
) -> dict[str, Any]:
    """Mutate a Wave 54 section and optionally reseal plan_sha256, report_sha256 & summary."""
    sec = copy.deepcopy(base)
    mutate_fn(sec)
    if reseal_plan:
        plan = sec["plan"]
        plan_body = {k: v for k, v in plan.items() if k != "plan_sha256"}
        new_plan_sha = sha256_hex(canonical_json(plan_body))
        plan["plan_sha256"] = new_plan_sha
        sec["provenance"]["plan_sha256"] = new_plan_sha
    if reseal_report:
        underlying_body = {
            k: v for k, v in sec.items() if k not in ("available", "summary", "report_sha256")
        }
        sec["report_sha256"] = sha256_hex(canonical_json(underlying_body))
    if sync_summary:
        sec["summary"] = radar_cli._build_dual_deep_shadow_summary(sec)
    return sec


def _tamper_w54_selected_profit_full_reseal(sec: dict[str, Any]) -> None:
    sec["plan"]["selected_net_profit_wei"] += 1
    sec["plan"]["dual_2tx_net_profit_wei"] += 1
    sec["plan"]["dual_2tx_gain_vs_incumbent_wei"] += 1
    sec["anti_self_bid_ledger"]["incumbent_dominance_check"]["challenger_net_profit_wei"] += 1


def _tamper_w54_tx1_calldata(sec: dict[str, Any]) -> None:
    tx0 = sec["shadow_bundle"]["transactions"][0]
    raw = bytearray.fromhex(tx0["calldata_hex"][2:])
    raw[-1] ^= 0x01
    tx0["calldata_hex"] = "0x" + raw.hex()
    tx0["calldata_sha256"] = sha256_hex(bytes(raw))
    sec["shadow_bundle"]["bundle_calldata_sha256"] = sha256_hex(
        canonical_json([tx["calldata_sha256"] for tx in sec["shadow_bundle"]["transactions"]])
    )


WAVE54_DUAL_DEEP_SHADOW_BUNDLE_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "stale_report_sha_selected_net_profit": _reseal_w54_section(
        _W54_BASE_SB,
        lambda s: s["plan"].update(
            {"selected_net_profit_wei": s["plan"]["selected_net_profit_wei"] + 1}
        ),
        reseal_plan=False,
        reseal_report=False,
        sync_summary=False,
    ),
    "stale_report_sha_total_calldata_bytes": _reseal_w54_section(
        _W54_BASE_SB,
        lambda s: s["shadow_bundle"].update({"total_calldata_bytes": 260}),
        reseal_report=False,
        sync_summary=False,
    ),
    "bad_report_sha256_digest": _mutate_wave52_section(
        _W54_BASE_SB,
        lambda s: s.update({"report_sha256": "0" * 64}),
    ),
    "resealed_bad_schema": _reseal_w54_section(
        _W54_BASE_SB,
        lambda s: s.update({"schema": "oasis.reth-dual-deep-2tx-shadow-bundle.v99"}),
    ),
    "resealed_unlock_execution_eligible": _reseal_w54_section(
        _W54_BASE_SB, lambda s: s.update({"execution_eligible": True})
    ),
    "resealed_unlock_release_permitted": _reseal_w54_section(
        _W54_BASE_SB, lambda s: s.update({"release_permitted": True})
    ),
    "resealed_unlock_promotion_evaluated": _reseal_w54_section(
        _W54_BASE_SB, lambda s: s.update({"promotion_evaluated": True})
    ),
    "resealed_unlock_direct_gate": _reseal_w54_section(
        _W54_BASE_SB, lambda s: s.update({"counts_toward_direct_5bps_gate": True})
    ),
    "resealed_unlock_nested_bundle_exec_eligible": _reseal_w54_section(
        _W54_BASE_SB, lambda s: s["shadow_bundle"].update({"execution_eligible": True})
    ),
    "resealed_shadow_false": _reseal_w54_section(
        _W54_BASE_SB, lambda s: s.update({"shadow_only": False})
    ),
    "resealed_unsigned_only_false": _reseal_w54_section(
        _W54_BASE_SB, lambda s: s.update({"unsigned_only": False})
    ),
    "resealed_raw_signed_tx_present_true": _reseal_w54_section(
        _W54_BASE_SB, lambda s: s.update({"raw_signed_tx_present": True})
    ),
    "resealed_broadcast_attempted_true": _reseal_w54_section(
        _W54_BASE_SB, lambda s: s.update({"broadcast_attempted": True})
    ),
    "resealed_nonzero_rpc_cost": _reseal_w54_section(
        _W54_BASE_SB, lambda s: s.update({"rpc_cost_usd_micros": 1})
    ),
    "resealed_selected_net_profit_wei_full": _reseal_w54_section(
        _W54_BASE_SB,
        _tamper_w54_selected_profit_full_reseal,
        reseal_plan=True,
        reseal_report=True,
        sync_summary=True,
    ),
    "resealed_disjoint_pools_verified_false": _reseal_w54_section(
        _W54_BASE_SB,
        lambda s: s["anti_self_bid_ledger"].update({"disjoint_pools_verified": False}),
    ),
    "resealed_self_bid_collisions_admitted_nonzero": _reseal_w54_section(
        _W54_BASE_SB,
        lambda s: s["anti_self_bid_ledger"].update({"self_bid_collisions_admitted": 1}),
    ),
    "resealed_total_calldata_bytes_tamper": _reseal_w54_section(
        _W54_BASE_SB,
        lambda s: s["shadow_bundle"].update({"total_calldata_bytes": 260}),
    ),
    "resealed_total_compute_us_underflow": _reseal_w54_section(
        _W54_BASE_SB,
        lambda s: s["telemetry"].update({"rust_plan_us": s["telemetry"]["total_compute_us"] + 1}),
    ),
    "resealed_tx1_calldata_byte_flip": _reseal_w54_section(
        _W54_BASE_SB,
        _tamper_w54_tx1_calldata,
    ),
    "summary_drift_selected_net_profit": _mutate_wave52_section(
        _W54_BASE_SB,
        lambda s: s["summary"].update({"selected_net_profit_wei": "999999999999999999999"}),
    ),
    "summary_bool_for_int_collisions": _mutate_wave52_section(
        _W54_BASE_SB,
        lambda s: s["summary"].update({"self_bid_collisions_admitted": False}),
    ),
    "float_telemetry_total_compute_us": _mutate_wave52_section(
        _W54_BASE_SB,
        lambda s: s["telemetry"].update(
            {"total_compute_us": float(s["telemetry"]["total_compute_us"])}
        ),
    ),
    "extra_top_level_key": _mutate_wave52_section(
        _W54_BASE_SB, lambda s: s.update({"unexpected": 1})
    ),
    "conflicting_unavailable_with_payload": _mutate_wave52_section(
        _W54_BASE_SB, lambda s: s.update({"available": False})
    ),
}


def test_wave54_25th_dual_deep_shadow_bundle_e2e_api_routes(tmp_path: Path) -> None:
    """E2E: 25th shadow bundle artifact serves identically across summary/engines/reth-burn."""
    samples = _sample_wave54_dual_deep_shadow_bundle_cli_artifacts()
    live_path = tmp_path / "shadow_live.json"
    live_path.write_bytes(canonical_json(samples["dual_live"]))
    ekubo_path = tmp_path / "shadow_ekubo.json"
    ekubo_path.write_bytes(canonical_json(samples["ekubo_1tx"]))

    # 1. live_same_block_multicall3 (8 RPCs, 2-tx, 264 B) serves cleanly across all 6 routes.
    run_dir = tmp_path / "radar-w54-e2e-live"
    manifest = radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_dir,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_dual_deep_shadow_bundle_json=live_path,
    )
    assert manifest["reth_dual_deep_shadow_bundle_sha256"] == samples["dual_live"]["report_sha256"]

    with _radar_client(tmp_path, run_dir) as client:
        responses = {route: client.get(route) for route in RADAR_ROUTES}
        for route, resp in responses.items():
            assert resp.status_code == 200, route
        summary_j = responses["/api/v1/radar/summary"].json()
        engines_j = responses["/api/v1/radar/engines"].json()["engines"]
        reth_j = responses["/api/v1/radar/reth-burn"].json()
        key = "reth_dual_deep_shadow_bundle"
        assert summary_j[key] == engines_j[key] == reth_j[key]
        sec = reth_j[key]
        assert sec["available"] is True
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
        assert sec["summary"]["block_number"] == _W54_PINNED_BLOCK
        assert sec["summary"]["capture_mode"] == DUAL_DEEP_SHADOW_CAPTURE_LIVE
        assert sec["summary"]["capture_requests_used"] == 8
        assert sec["summary"]["selected_plan"] == "dual_deep_sequential_2tx"
        assert sec["summary"]["total_calldata_bytes"] == 264
        assert sec["summary"]["disjoint_pools_verified"] is True
        assert sec["summary"]["self_bid_collisions_admitted"] == 0

    # 2. offline_snapshots 1-tx Ekubo (100 B) serves cleanly across all 6 routes.
    run_ek = tmp_path / "radar-w54-e2e-ekubo"
    radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_ek,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_dual_deep_shadow_bundle_json=ekubo_path,
    )
    with _radar_client(tmp_path, run_ek) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200, route
        reth_ek = client.get("/api/v1/radar/reth-burn").json()
        assert reth_ek["reth_dual_deep_shadow_bundle"]["summary"]["selected_plan"] == (
            "ekubo_direct_only"
        )
        assert reth_ek["reth_dual_deep_shadow_bundle"]["summary"]["total_calldata_bytes"] == 100

    # 3. Explicit available=False empty section & legacy omission both remain 200 OK.
    report_empty = _v2_report()
    report_empty["reth_dual_deep_shadow_bundle"] = {
        "available": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    run_empty, _ = _write_radar_bundle(tmp_path / "radar-w54-empty", report_empty)
    with _radar_client(tmp_path, run_empty) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200, route
        assert (
            client.get("/api/v1/radar/reth-burn").json()["reth_dual_deep_shadow_bundle"][
                "available"
            ]
            is False
        )

    run_legacy = tmp_path / "radar-w54-legacy"
    radar_cli.run_radar(mode="synthetic", out_dir=run_legacy, now_ms=NOW_MS, bench_iters=5)
    with _radar_client(tmp_path, run_legacy) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200, route
        assert "reth_dual_deep_shadow_bundle" not in client.get("/api/v1/radar/reth-burn").json()


@pytest.mark.parametrize("case", sorted(WAVE54_DUAL_DEEP_SHADOW_BUNDLE_CORRUPT_CASES))
def test_wave54_dual_deep_shadow_bundle_corrupt_sections_fail_closed_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    """Manifest-resealed semantic tampers MUST return HTTP 503 across all 6 radar routes."""
    corrupt_sec = WAVE54_DUAL_DEEP_SHADOW_BUNDLE_CORRUPT_CASES[case]
    report = _v2_report()
    report["reth_dual_deep_shadow_bundle"] = corrupt_sec
    manifest_overrides: dict[str, Any] = {}
    if isinstance(corrupt_sec.get("report_sha256"), str):
        manifest_overrides["reth_dual_deep_shadow_bundle_sha256"] = corrupt_sec["report_sha256"]
    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w54-sb-{case}",
        report,
        manifest_overrides=manifest_overrides,
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503, (case, route)
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def test_wave54_raw_and_manifest_digest_tamper_fail_closed_all_six_routes(
    tmp_path: Path,
) -> None:
    """Raw radar_report.json tamper (un-resealed) & manifest digest mismatch fail closed 6/6."""
    # 1. Raw tamper on radar_report.json WITHOUT resealing radar_report_sha256.
    report = _v2_report()
    report["reth_dual_deep_shadow_bundle"] = copy.deepcopy(_W54_BASE_SB)
    run_raw, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w54-raw",
        report,
        manifest_overrides={"reth_dual_deep_shadow_bundle_sha256": _W54_BASE_SB["report_sha256"]},
    )
    raw_bytes = (run_raw / "radar_report.json").read_bytes()
    tampered_bytes = raw_bytes.replace(
        b'"total_calldata_bytes":264', b'"total_calldata_bytes":260', 1
    )
    assert tampered_bytes != raw_bytes
    (run_raw / "radar_report.json").write_bytes(tampered_bytes)
    with _radar_client(tmp_path, run_raw) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    # 2. Manifest digest mismatch against a valid embedded shadow bundle.
    run_mismatch, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w54-man-mismatch",
        report,
        manifest_overrides={"reth_dual_deep_shadow_bundle_sha256": "0" * 64},
    )
    with _radar_client(tmp_path, run_mismatch) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    # 3. Orphan manifest digest when shadow bundle section is absent from radar_report.json.
    report_missing = _v2_report()
    run_missing, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w54-man-missing",
        report_missing,
        manifest_overrides={"reth_dual_deep_shadow_bundle_sha256": _W54_BASE_SB["report_sha256"]},
    )
    with _radar_client(tmp_path, run_missing) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


# ---------------------------------------------------------------------------
# Wave 55: 26th Shadow Drift Monitor + 27th Saturn-1 Unlock Watcher (34 -> 36 keys)
# ---------------------------------------------------------------------------


def _sample_wave55_dual_deep_shadow_monitor_cli_artifacts() -> dict[str, dict[str, Any]]:
    with_parity = _build_w55_monitor_with_parity()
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
    p1 = _make_w55_monitor_shadow_bundle(
        block_number=_W55_MON_BASE_BLOCK + 200,
        base_fee_wei=100_000_000,
        exchange_rate_wad=_W55_MON_RATE_1,
        verify_python_parity=True,
        perf_step_ns=12_000_000,
    )
    all_parity_checked = aggregate_dual_deep_2tx_shadow_bundles([p1])
    return {
        "with_parity": with_parity,
        "no_parity": no_parity,
        "all_parity_checked": all_parity_checked,
    }


def _sample_wave55_saturn_unlock_watcher_cli_artifacts() -> dict[str, dict[str, Any]]:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        cal_t1, cal_t2, _, _ = _build_w55_saturn_three_cluster_pair(
            tmp_dir,
            slot_t0=_W55_SAT_SLOT_T1,
            slot_t1=15_991_812,
            tag="w55_api_horizon",
        )
        horizon_crossed = build_saturn_unlock_watcher_report(
            baseline_calendar=cal_t1,
            current_calendar=cal_t2,
        )
        cal_s0, cal_s1, _, _ = _build_w55_saturn_three_cluster_pair(
            tmp_dir,
            slot_t0=_W55_SAT_SLOT_T0,
            slot_t1=_W55_SAT_SLOT_T1,
            tag="w55_api_steady",
        )
        steady = build_saturn_unlock_watcher_report(
            baseline_calendar=cal_s0,
            current_calendar=cal_s1,
        )
    return {
        "horizon_crossed": horizon_crossed,
        "steady_countdown": steady,
    }


def _valid_reth_dual_deep_shadow_monitor(*, variant: str = "with_parity") -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "shadow_monitor.json"
        path.write_bytes(
            canonical_json(_sample_wave55_dual_deep_shadow_monitor_cli_artifacts()[variant])
        )
        return radar_cli._ingest_reth_dual_deep_shadow_monitor(path)


def _valid_reth_saturn_unlock_watcher(*, variant: str = "horizon_crossed") -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "saturn_watcher.json"
        path.write_bytes(
            canonical_json(_sample_wave55_saturn_unlock_watcher_cli_artifacts()[variant])
        )
        return radar_cli._ingest_reth_saturn_unlock_watcher(path)


_W55_BASE_MON = _valid_reth_dual_deep_shadow_monitor(variant="with_parity")
_W55_BASE_WATCH = _valid_reth_saturn_unlock_watcher(variant="horizon_crossed")


def _reseal_w55_monitor_section(
    base: dict[str, Any],
    mutate_fn: Callable[[dict[str, Any]], Any],
    *,
    reseal_report: bool = True,
    sync_summary: bool = True,
) -> dict[str, Any]:
    sec = copy.deepcopy(base)
    mutate_fn(sec)
    if reseal_report:
        underlying_body = {
            k: v for k, v in sec.items() if k not in ("available", "summary", "report_sha256")
        }
        sec["report_sha256"] = sha256_hex(canonical_json(underlying_body))
    if sync_summary:
        sec["summary"] = radar_cli._build_dual_deep_shadow_monitor_summary(sec)
    return sec


def _reseal_w55_watcher_section(
    base: dict[str, Any],
    mutate_fn: Callable[[dict[str, Any]], Any],
    *,
    reseal_report: bool = True,
) -> dict[str, Any]:
    sec = copy.deepcopy(base)
    mutate_fn(sec)
    if reseal_report:
        underlying_body = {k: v for k, v in sec.items() if k not in ("available", "report_sha256")}
        sec["report_sha256"] = sha256_hex(canonical_json(underlying_body))
    return sec


WAVE55_DUAL_DEEP_SHADOW_MONITOR_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "stale_report_sha_win_rate": _reseal_w55_monitor_section(
        _W55_BASE_MON,
        lambda s: s["window_summary"].update({"dual_2tx_win_rate_bps": 5_000}),
        reseal_report=False,
        sync_summary=False,
    ),
    "bad_report_sha256_digest": _mutate_wave52_section(
        _W55_BASE_MON, lambda s: s.update({"report_sha256": "0" * 64})
    ),
    "resealed_bad_schema": _reseal_w55_monitor_section(
        _W55_BASE_MON,
        lambda s: s.update({"schema": "oasis.reth-dual-deep-2tx-shadow-monitor.v99"}),
    ),
    "resealed_unlock_execution_eligible": _reseal_w55_monitor_section(
        _W55_BASE_MON, lambda s: s.update({"execution_eligible": True})
    ),
    "resealed_unlock_release_permitted": _reseal_w55_monitor_section(
        _W55_BASE_MON, lambda s: s.update({"release_permitted": True})
    ),
    "resealed_unlock_promotion_evaluated": _reseal_w55_monitor_section(
        _W55_BASE_MON, lambda s: s.update({"promotion_evaluated": True})
    ),
    "resealed_unlock_direct_gate": _reseal_w55_monitor_section(
        _W55_BASE_MON, lambda s: s.update({"counts_toward_direct_5bps_gate": True})
    ),
    "resealed_shadow_false": _reseal_w55_monitor_section(
        _W55_BASE_MON, lambda s: s.update({"shadow_only": False})
    ),
    "resealed_unsigned_only_false": _reseal_w55_monitor_section(
        _W55_BASE_MON, lambda s: s.update({"unsigned_only": False})
    ),
    "resealed_raw_signed_tx_present_true": _reseal_w55_monitor_section(
        _W55_BASE_MON, lambda s: s.update({"raw_signed_tx_present": True})
    ),
    "resealed_broadcast_attempted_true": _reseal_w55_monitor_section(
        _W55_BASE_MON, lambda s: s.update({"broadcast_attempted": True})
    ),
    "resealed_nonzero_rpc_cost": _reseal_w55_monitor_section(
        _W55_BASE_MON, lambda s: s.update({"rpc_cost_usd_micros": 1})
    ),
    "resealed_dual_2tx_win_rate_bps": _reseal_w55_monitor_section(
        _W55_BASE_MON,
        lambda s: s["window_summary"].update({"dual_2tx_win_rate_bps": 5_000}),
    ),
    "resealed_hotpath_total_compute_p50_us": _reseal_w55_monitor_section(
        _W55_BASE_MON,
        lambda s: s["latency_telemetry"]["hotpath_only_samples"]["total_compute_us"].update(
            {"p50": s["latency_telemetry"]["hotpath_only_samples"]["total_compute_us"]["p50"] + 1}
        ),
    ),
    "resealed_ekubo_share_drift_bps": _reseal_w55_monitor_section(
        _W55_BASE_MON,
        lambda s: s["drift_metrics"]["ekubo_share_bps"].update(
            {"drift_bps": s["drift_metrics"]["ekubo_share_bps"]["drift_bps"] + 1}
        ),
    ),
    "resealed_osaka_parity_status": _reseal_w55_monitor_section(
        _W55_BASE_MON,
        lambda s: s["osaka_anvil_parity"].update(
            {"parity_status": DUAL_DEEP_SHADOW_MONITOR_PARITY_EXCEEDED}
        ),
    ),
    "resealed_self_bid_collision_admitted": _reseal_w55_monitor_section(
        _W55_BASE_MON,
        lambda s: s["safety_invariants"].update({"total_self_bid_collisions_admitted": 1}),
    ),
    "summary_drift_hotpath_p50_us": _mutate_wave52_section(
        _W55_BASE_MON,
        lambda s: s["summary"].update(
            {"hotpath_total_compute_p50_us": s["summary"]["hotpath_total_compute_p50_us"] + 99}
        ),
    ),
    "summary_bool_for_int_collisions": _mutate_wave52_section(
        _W55_BASE_MON,
        lambda s: s["summary"].update({"total_self_bid_collisions_admitted": False}),
    ),
    "float_window_block_span": _mutate_wave52_section(
        _W55_BASE_MON,
        lambda s: s["window_summary"].update(
            {"block_span": float(s["window_summary"]["block_span"])}
        ),
    ),
    "extra_top_level_key": _mutate_wave52_section(
        _W55_BASE_MON, lambda s: s.update({"unexpected": 1})
    ),
    "conflicting_unavailable_with_payload": _mutate_wave52_section(
        _W55_BASE_MON, lambda s: s.update({"available": False})
    ),
}

WAVE55_SATURN_UNLOCK_WATCHER_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "stale_report_sha_verdict": _reseal_w55_watcher_section(
        _W55_BASE_WATCH,
        lambda s: s.update({"watcher_status_verdict": SATURN_WATCHER_VERDICT_STEADY}),
        reseal_report=False,
    ),
    "bad_report_sha256_digest": _mutate_wave52_section(
        _W55_BASE_WATCH, lambda s: s.update({"report_sha256": "0" * 64})
    ),
    "resealed_bad_schema": _reseal_w55_watcher_section(
        _W55_BASE_WATCH, lambda s: s.update({"schema": "oasis.reth-saturn-unlock-watcher.v99"})
    ),
    "resealed_unlock_execution_eligible": _reseal_w55_watcher_section(
        _W55_BASE_WATCH, lambda s: s.update({"execution_eligible": True})
    ),
    "resealed_unlock_release_permitted": _reseal_w55_watcher_section(
        _W55_BASE_WATCH, lambda s: s.update({"release_permitted": True})
    ),
    "resealed_unlock_promotion_evaluated": _reseal_w55_watcher_section(
        _W55_BASE_WATCH, lambda s: s.update({"promotion_evaluated": True})
    ),
    "resealed_unlock_direct_gate": _reseal_w55_watcher_section(
        _W55_BASE_WATCH, lambda s: s.update({"counts_toward_direct_5bps_gate": True})
    ),
    "resealed_shadow_false": _reseal_w55_watcher_section(
        _W55_BASE_WATCH, lambda s: s.update({"shadow_only": False})
    ),
    "resealed_observation_only_false": _reseal_w55_watcher_section(
        _W55_BASE_WATCH, lambda s: s.update({"observation_only": False})
    ),
    "resealed_nonzero_rpc_cost": _reseal_w55_watcher_section(
        _W55_BASE_WATCH, lambda s: s.update({"rpc_cost_usd_micros": 1})
    ),
    "resealed_watcher_status_verdict": _reseal_w55_watcher_section(
        _W55_BASE_WATCH,
        lambda s: (
            s.update({"watcher_status_verdict": SATURN_WATCHER_VERDICT_STEADY}),
            s["summary"].update({"watcher_status_verdict": SATURN_WATCHER_VERDICT_STEADY}),
        ),
    ),
    "resealed_head_slot_delta": _reseal_w55_watcher_section(
        _W55_BASE_WATCH,
        lambda s: s["beacon_delta"].update(
            {"head_slot_delta": s["beacon_delta"]["head_slot_delta"] + 1}
        ),
    ),
    "resealed_horizon_crossing_count": _reseal_w55_watcher_section(
        _W55_BASE_WATCH,
        lambda s: s["summary"].update({"horizon_crossing_count": 0}),
    ),
    "resealed_material_change_detected": _reseal_w55_watcher_section(
        _W55_BASE_WATCH,
        lambda s: (
            s.update({"material_change_detected": False}),
            s["summary"].update({"material_change_detected": False}),
        ),
    ),
    "resealed_slot_clock_drift_s": _reseal_w55_watcher_section(
        _W55_BASE_WATCH,
        lambda s: s["beacon_delta"].update({"slot_clock_drift_s": 5}),
    ),
    "resealed_summary_bool_for_int_crossings": _reseal_w55_watcher_section(
        _W55_BASE_WATCH,
        lambda s: s["summary"].update({"horizon_crossing_count": True}),
    ),
    "float_head_slot_delta": _mutate_wave52_section(
        _W55_BASE_WATCH,
        lambda s: s["beacon_delta"].update(
            {"head_slot_delta": float(s["beacon_delta"]["head_slot_delta"])}
        ),
    ),
    "extra_top_level_key": _mutate_wave52_section(
        _W55_BASE_WATCH, lambda s: s.update({"unexpected": 1})
    ),
    "conflicting_unavailable_with_payload": _mutate_wave52_section(
        _W55_BASE_WATCH, lambda s: s.update({"available": False})
    ),
}


def test_wave55_26th_and_27th_artifacts_e2e_api_routes(tmp_path: Path) -> None:
    """E2E: 26th & 27th artifacts serve identically across summary/engines/reth-burn (6/6 200)."""
    mon_samples = _sample_wave55_dual_deep_shadow_monitor_cli_artifacts()
    watch_samples = _sample_wave55_saturn_unlock_watcher_cli_artifacts()
    sb_samples = _sample_wave54_dual_deep_shadow_bundle_cli_artifacts()

    sb_path = tmp_path / "shadow_bundle_25.json"
    sb_path.write_bytes(canonical_json(sb_samples["dual_live"]))
    mon_path = tmp_path / "shadow_monitor_26.json"
    mon_path.write_bytes(canonical_json(mon_samples["with_parity"]))
    watch_path = tmp_path / "saturn_watcher_27.json"
    watch_path.write_bytes(canonical_json(watch_samples["horizon_crossed"]))

    # 1. Full Wave 55 bundle with 25th + 26th + 27th serves 6/6 HTTP 200 with exact parity.
    run_dir = tmp_path / "radar-w55-e2e-full"
    manifest = radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_dir,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_dual_deep_shadow_bundle_json=sb_path,
        reth_dual_deep_shadow_monitor_json=mon_path,
        reth_saturn_unlock_watcher_json=watch_path,
    )
    assert (
        manifest["reth_dual_deep_shadow_monitor_sha256"]
        == mon_samples["with_parity"]["report_sha256"]
    )
    assert (
        manifest["reth_saturn_unlock_watcher_sha256"]
        == watch_samples["horizon_crossed"]["report_sha256"]
    )

    with _radar_client(tmp_path, run_dir) as client:
        responses = {route: client.get(route) for route in RADAR_ROUTES}
        for route, resp in responses.items():
            assert resp.status_code == 200, route
        summary_j = responses["/api/v1/radar/summary"].json()
        engines_j = responses["/api/v1/radar/engines"].json()["engines"]
        reth_j = responses["/api/v1/radar/reth-burn"].json()

        mon_key = "reth_dual_deep_shadow_monitor"
        assert summary_j[mon_key] == engines_j[mon_key] == reth_j[mon_key]
        mon_sec = reth_j[mon_key]
        assert mon_sec["available"] is True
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
        assert mon_sec["summary"]["dual_2tx_win_rate_bps"] == 10_000
        assert mon_sec["summary"]["osaka_parity_status"] == DUAL_DEEP_SHADOW_MONITOR_PARITY_OK
        assert mon_sec["summary"]["total_self_bid_collisions_admitted"] == 0

        watch_key = "reth_saturn_unlock_watcher"
        assert summary_j[watch_key] == engines_j[watch_key] == reth_j[watch_key]
        watch_sec = reth_j[watch_key]
        assert watch_sec["available"] is True
        assert watch_sec["shadow_only"] is True
        assert watch_sec["observation_only"] is True
        assert watch_sec["rpc_cost_usd_micros"] == 0
        assert watch_sec["execution_eligible"] is False
        assert watch_sec["release_permitted"] is False
        assert watch_sec["promotion_evaluated"] is False
        assert watch_sec["counts_toward_direct_5bps_gate"] is False
        watch_underlying = {k: v for k, v in watch_sec.items() if k != "available"}
        assert verify_saturn_unlock_watcher_report(watch_underlying) is True
        assert watch_sec["watcher_status_verdict"] == SATURN_WATCHER_VERDICT_HORIZON_CROSSED
        assert watch_sec["material_change_detected"] is True
        assert watch_sec["beacon_delta"]["head_slot_delta"] == 2_436
        assert watch_sec["summary"]["horizon_crossing_count"] == 1
        assert watch_sec["horizon_crossings"][0]["megapool"] == _W55_SAT_MP_JAN14
        assert watch_sec["summary"]["earliest_cluster_megapool"] == _W55_SAT_MP_JAN12

    # 2. Alternate variants (no_parity / all_parity_checked / steady_countdown) return 6/6 200.
    mon_alt = tmp_path / "shadow_monitor_alt.json"
    mon_alt.write_bytes(canonical_json(mon_samples["all_parity_checked"]))
    watch_alt = tmp_path / "saturn_watcher_alt.json"
    watch_alt.write_bytes(canonical_json(watch_samples["steady_countdown"]))
    run_alt = tmp_path / "radar-w55-e2e-alt"
    radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_alt,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_dual_deep_shadow_monitor_json=mon_alt,
        reth_saturn_unlock_watcher_json=watch_alt,
    )
    with _radar_client(tmp_path, run_alt) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200, route
        reth_alt = client.get("/api/v1/radar/reth-burn").json()
        assert (
            reth_alt["reth_dual_deep_shadow_monitor"]["summary"]["osaka_parity_status"]
            == DUAL_DEEP_SHADOW_MONITOR_PARITY_NONE
        )
        assert (
            reth_alt["reth_dual_deep_shadow_monitor"]["summary"]["hotpath_total_compute_p50_us"]
            is None
        )
        assert (
            reth_alt["reth_saturn_unlock_watcher"]["watcher_status_verdict"]
            == SATURN_WATCHER_VERDICT_STEADY
        )

    # 3. Explicit available=False empty sections & legacy Wave 54 omission remain 6/6 200 OK.
    report_empty = _v2_report()
    for empty_key in ("reth_dual_deep_shadow_monitor", "reth_saturn_unlock_watcher"):
        report_empty[empty_key] = {
            "available": False,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        }
    run_empty, _ = _write_radar_bundle(tmp_path / "radar-w55-empty", report_empty)
    with _radar_client(tmp_path, run_empty) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200, route
        reth_empty = client.get("/api/v1/radar/reth-burn").json()
        assert reth_empty["reth_dual_deep_shadow_monitor"]["available"] is False
        assert reth_empty["reth_saturn_unlock_watcher"]["available"] is False

    run_w54_legacy = tmp_path / "radar-w55-legacy-w54"
    radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_w54_legacy,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_dual_deep_shadow_bundle_json=sb_path,
    )
    with _radar_client(tmp_path, run_w54_legacy) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200, route
        reth_leg = client.get("/api/v1/radar/reth-burn").json()
        assert "reth_dual_deep_shadow_bundle" in reth_leg
        assert "reth_dual_deep_shadow_monitor" not in reth_leg
        assert "reth_saturn_unlock_watcher" not in reth_leg


@pytest.mark.parametrize("case", sorted(WAVE55_DUAL_DEEP_SHADOW_MONITOR_CORRUPT_CASES))
def test_wave55_dual_deep_shadow_monitor_corrupt_sections_fail_closed_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    """Manifest-resealed semantic tampers on 26th MUST return HTTP 503 across all 6 routes."""
    corrupt_sec = WAVE55_DUAL_DEEP_SHADOW_MONITOR_CORRUPT_CASES[case]
    report = _v2_report()
    report["reth_dual_deep_shadow_monitor"] = corrupt_sec
    manifest_overrides: dict[str, Any] = {}
    if isinstance(corrupt_sec.get("report_sha256"), str):
        manifest_overrides["reth_dual_deep_shadow_monitor_sha256"] = corrupt_sec["report_sha256"]
    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w55-mon-{case}",
        report,
        manifest_overrides=manifest_overrides,
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503, (case, route)
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


@pytest.mark.parametrize("case", sorted(WAVE55_SATURN_UNLOCK_WATCHER_CORRUPT_CASES))
def test_wave55_saturn_unlock_watcher_corrupt_sections_fail_closed_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    """Manifest-resealed semantic tampers on 27th MUST return HTTP 503 across all 6 routes."""
    corrupt_sec = WAVE55_SATURN_UNLOCK_WATCHER_CORRUPT_CASES[case]
    report = _v2_report()
    report["reth_saturn_unlock_watcher"] = corrupt_sec
    manifest_overrides: dict[str, Any] = {}
    if isinstance(corrupt_sec.get("report_sha256"), str):
        manifest_overrides["reth_saturn_unlock_watcher_sha256"] = corrupt_sec["report_sha256"]
    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w55-watch-{case}",
        report,
        manifest_overrides=manifest_overrides,
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503, (case, route)
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def test_wave55_raw_and_manifest_digest_tamper_fail_closed_all_six_routes(
    tmp_path: Path,
) -> None:
    """Raw un-resealed tampers & manifest digest mismatches on 26th/27th fail closed 6/6."""
    report = _v2_report()
    report["reth_dual_deep_shadow_monitor"] = copy.deepcopy(_W55_BASE_MON)
    report["reth_saturn_unlock_watcher"] = copy.deepcopy(_W55_BASE_WATCH)
    base_manifest = {
        "reth_dual_deep_shadow_monitor_sha256": _W55_BASE_MON["report_sha256"],
        "reth_saturn_unlock_watcher_sha256": _W55_BASE_WATCH["report_sha256"],
    }

    # 1. Raw un-resealed tamper on 26th (dual_2tx_win_rate_bps).
    run_raw_mon, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w55-raw-mon",
        report,
        manifest_overrides=base_manifest,
    )
    raw_bytes = (run_raw_mon / "radar_report.json").read_bytes()
    tampered_mon = raw_bytes.replace(
        b'"dual_2tx_win_rate_bps":10000', b'"dual_2tx_win_rate_bps":5000', 1
    )
    assert tampered_mon != raw_bytes
    (run_raw_mon / "radar_report.json").write_bytes(tampered_mon)
    with _radar_client(tmp_path, run_raw_mon) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    # 2. Raw un-resealed tamper on 27th (horizon_crossed -> steady_countdown).
    run_raw_watch, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w55-raw-watch",
        report,
        manifest_overrides=base_manifest,
    )
    raw_watch_bytes = (run_raw_watch / "radar_report.json").read_bytes()
    tampered_watch = raw_watch_bytes.replace(
        b'"watcher_status_verdict":"horizon_crossed"',
        b'"watcher_status_verdict":"steady_countdown"',
        1,
    )
    assert tampered_watch != raw_watch_bytes
    (run_raw_watch / "radar_report.json").write_bytes(tampered_watch)
    with _radar_client(tmp_path, run_raw_watch) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    # 3. Manifest digest mismatches for 26th and 27th.
    for key in ("reth_dual_deep_shadow_monitor_sha256", "reth_saturn_unlock_watcher_sha256"):
        bad_manifest = dict(base_manifest)
        bad_manifest[key] = "0" * 64
        run_mm, _ = _write_radar_bundle(
            tmp_path / f"radar-bad-w55-mm-{key}",
            report,
            manifest_overrides=bad_manifest,
        )
        with _radar_client(tmp_path, run_mm) as client:
            for route in RADAR_ROUTES:
                resp = client.get(route)
                assert resp.status_code == 503
                assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    # 4. Orphan manifest digests when sections are absent from radar_report.json.
    for key, digest in base_manifest.items():
        run_orphan, _ = _write_radar_bundle(
            tmp_path / f"radar-bad-w55-orphan-{key}",
            _v2_report(),
            manifest_overrides={key: digest},
        )
        with _radar_client(tmp_path, run_orphan) as client:
            for route in RADAR_ROUTES:
                resp = client.get(route)
                assert resp.status_code == 503
                assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _sample_wave56_saturn_el_balance_watch_cli_artifacts() -> dict[str, dict[str, Any]]:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        exit_report, _, watcher_t1 = _build_w56_el_baseline_and_cl(tmp_dir, tag="w56_api_el")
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
                "request_sha256": sha256_hex(b"w56-api-el-req-1"),
                "response_sha256": sha256_hex(b"w56-api-el-resp-1"),
            },
            {
                "id": 2,
                "stage": "multicall3_el_state",
                "method": "eth_call",
                "status_code": 200,
                "request_sha256": sha256_hex(b"w56-api-el-req-2"),
                "response_sha256": sha256_hex(b"w56-api-el-resp-2"),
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
    return {
        "dp_surge_live": dp_surge_live,
        "credited_pre_window": credited_pre_window,
        "quiet_locked_offline": quiet_locked_offline,
    }


def _valid_reth_saturn_el_balance_watch(*, variant: str = "dp_surge_live") -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "saturn_el_balance_watch.json"
        path.write_bytes(
            canonical_json(_sample_wave56_saturn_el_balance_watch_cli_artifacts()[variant])
        )
        return radar_cli._ingest_reth_saturn_el_balance_watch(path)


_W56_BASE_EL_WATCH = _valid_reth_saturn_el_balance_watch(variant="credited_pre_window")


def _reseal_w56_el_watch_section(
    base: dict[str, Any],
    mutate_fn: Callable[[dict[str, Any]], Any],
    *,
    reseal_report: bool = True,
) -> dict[str, Any]:
    sec = copy.deepcopy(base)
    mutate_fn(sec)
    if reseal_report:
        underlying_body = {k: v for k, v in sec.items() if k not in ("available", "report_sha256")}
        sec["report_sha256"] = sha256_hex(canonical_json(underlying_body))
    return sec


WAVE56_SATURN_EL_BALANCE_WATCH_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "stale_report_sha_verdict": _reseal_w56_el_watch_section(
        _W56_BASE_EL_WATCH,
        lambda s: s.update({"el_watch_verdict": SATURN_EL_WATCH_VERDICT_QUIET}),
        reseal_report=False,
    ),
    "bad_report_sha256_digest": _mutate_wave52_section(
        _W56_BASE_EL_WATCH, lambda s: s.update({"report_sha256": "0" * 64})
    ),
    "resealed_bad_schema": _reseal_w56_el_watch_section(
        _W56_BASE_EL_WATCH, lambda s: s.update({"schema": "oasis.reth-saturn-el-balance-watch.v99"})
    ),
    "resealed_unlock_execution_eligible": _reseal_w56_el_watch_section(
        _W56_BASE_EL_WATCH, lambda s: s.update({"execution_eligible": True})
    ),
    "resealed_unlock_release_permitted": _reseal_w56_el_watch_section(
        _W56_BASE_EL_WATCH, lambda s: s.update({"release_permitted": True})
    ),
    "resealed_unlock_promotion_evaluated": _reseal_w56_el_watch_section(
        _W56_BASE_EL_WATCH, lambda s: s.update({"promotion_evaluated": True})
    ),
    "resealed_unlock_direct_gate": _reseal_w56_el_watch_section(
        _W56_BASE_EL_WATCH, lambda s: s.update({"counts_toward_direct_5bps_gate": True})
    ),
    "resealed_shadow_false": _reseal_w56_el_watch_section(
        _W56_BASE_EL_WATCH, lambda s: s.update({"shadow_only": False})
    ),
    "resealed_observation_only_false": _reseal_w56_el_watch_section(
        _W56_BASE_EL_WATCH, lambda s: s.update({"observation_only": False})
    ),
    "resealed_nonzero_rpc_cost": _reseal_w56_el_watch_section(
        _W56_BASE_EL_WATCH, lambda s: s.update({"rpc_cost_usd_micros": 1})
    ),
    "resealed_el_watch_verdict": _reseal_w56_el_watch_section(
        _W56_BASE_EL_WATCH,
        lambda s: (
            s.update({"el_watch_verdict": SATURN_EL_WATCH_VERDICT_QUIET}),
            s["summary"].update({"el_watch_verdict": SATURN_EL_WATCH_VERDICT_QUIET}),
        ),
    ),
    "resealed_deposit_pool_balance_wei": _reseal_w56_el_watch_section(
        _W56_BASE_EL_WATCH,
        lambda s: s["summary"].update({"deposit_pool_balance_wei": str(7 * _W56_EL_ETH)}),
    ),
    "resealed_deposit_pool_surge_detected": _reseal_w56_el_watch_section(
        _W56_BASE_EL_WATCH,
        lambda s: s["summary"].update({"deposit_pool_surge_detected": False}),
    ),
    "resealed_total_megapool_balance_delta_wei": _reseal_w56_el_watch_section(
        _W56_BASE_EL_WATCH,
        lambda s: s["summary"].update({"total_megapool_balance_delta_wei": "0"}),
    ),
    "resealed_early_pre_window_activity_count": _reseal_w56_el_watch_section(
        _W56_BASE_EL_WATCH,
        lambda s: s["summary"].update({"early_pre_window_activity_count": 0}),
    ),
    "resealed_current_block_number": _reseal_w56_el_watch_section(
        _W56_BASE_EL_WATCH,
        lambda s: s["current_el"].update({"block_number": s["current_el"]["block_number"] + 1}),
    ),
    "resealed_el_requests_used": _reseal_w56_el_watch_section(
        _W56_BASE_EL_WATCH,
        lambda s: s["provenance"].update({"el_requests_used": 3}),
    ),
    "resealed_summary_bool_for_int_credited": _reseal_w56_el_watch_section(
        _W56_BASE_EL_WATCH,
        lambda s: s["summary"].update({"credited_megapool_count": True}),
    ),
    "float_block_delta": _mutate_wave52_section(
        _W56_BASE_EL_WATCH,
        lambda s: s["el_delta"].update({"block_delta": float(s["el_delta"]["block_delta"])}),
    ),
    "extra_top_level_key": _mutate_wave52_section(
        _W56_BASE_EL_WATCH, lambda s: s.update({"unexpected": 1})
    ),
    "conflicting_unavailable_with_payload": _mutate_wave52_section(
        _W56_BASE_EL_WATCH, lambda s: s.update({"available": False})
    ),
}


def test_wave56_28th_saturn_el_balance_watch_e2e_api_routes(tmp_path: Path) -> None:
    """E2E: 28th artifact serves identically across summary/engines/reth-burn (6/6 HTTP 200)."""
    el_samples = _sample_wave56_saturn_el_balance_watch_cli_artifacts()
    watch_samples = _sample_wave55_saturn_unlock_watcher_cli_artifacts()

    watch_path = tmp_path / "saturn_watcher_27.json"
    watch_path.write_bytes(canonical_json(watch_samples["horizon_crossed"]))
    el_path = tmp_path / "saturn_el_watch_28.json"
    el_path.write_bytes(canonical_json(el_samples["dp_surge_live"]))

    # 1. Full Wave 56 bundle with 27th + 28th serves 6/6 HTTP 200 with exact parity.
    run_dir = tmp_path / "radar-w56-e2e-full"
    manifest = radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_dir,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_saturn_unlock_watcher_json=watch_path,
        reth_saturn_el_balance_watch_json=el_path,
    )
    assert (
        manifest["reth_saturn_el_balance_watch_sha256"]
        == el_samples["dp_surge_live"]["report_sha256"]
    )

    with _radar_client(tmp_path, run_dir) as client:
        responses = {route: client.get(route) for route in RADAR_ROUTES}
        for route, resp in responses.items():
            assert resp.status_code == 200, route
        summary_j = responses["/api/v1/radar/summary"].json()
        engines_j = responses["/api/v1/radar/engines"].json()["engines"]
        reth_j = responses["/api/v1/radar/reth-burn"].json()

        el_key = "reth_saturn_el_balance_watch"
        assert summary_j[el_key] == engines_j[el_key] == reth_j[el_key]
        el_sec = reth_j[el_key]
        assert el_sec["available"] is True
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
        assert el_sec["summary"]["deposit_pool_surge_detected"] is True
        assert el_sec["provenance"]["el_requests_used"] == 2
        assert el_sec["summary"]["earliest_cl_megapool"] == _W56_EL_MP_JAN12

    # 2. Alternate variants (credited_pre_window / quiet_locked_offline) serve 6/6 HTTP 200.
    for variant_name, expected_verdict in (
        ("credited_pre_window", SATURN_EL_WATCH_VERDICT_CREDITED),
        ("quiet_locked_offline", SATURN_EL_WATCH_VERDICT_QUIET),
    ):
        el_alt = tmp_path / f"saturn_el_watch_{variant_name}.json"
        el_alt.write_bytes(canonical_json(el_samples[variant_name]))
        run_alt = tmp_path / f"radar-w56-e2e-{variant_name}"
        radar_cli.run_radar(
            mode="synthetic",
            out_dir=run_alt,
            now_ms=NOW_MS,
            bench_iters=5,
            reth_saturn_el_balance_watch_json=el_alt,
        )
        with _radar_client(tmp_path, run_alt) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 200, (variant_name, route)
            reth_alt = client.get("/api/v1/radar/reth-burn").json()
            assert reth_alt["reth_saturn_el_balance_watch"]["el_watch_verdict"] == expected_verdict

    # 3. Explicit available=False empty section & legacy Wave 55 omission remain 6/6 HTTP 200.
    report_empty = _v2_report()
    report_empty["reth_saturn_el_balance_watch"] = {
        "available": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    run_empty, _ = _write_radar_bundle(tmp_path / "radar-w56-empty", report_empty)
    with _radar_client(tmp_path, run_empty) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200, route
        reth_empty = client.get("/api/v1/radar/reth-burn").json()
        assert reth_empty["reth_saturn_el_balance_watch"]["available"] is False

    run_w55_legacy = tmp_path / "radar-w56-legacy-w55"
    radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_w55_legacy,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_saturn_unlock_watcher_json=watch_path,
    )
    with _radar_client(tmp_path, run_w55_legacy) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200, route
        reth_leg = client.get("/api/v1/radar/reth-burn").json()
        assert "reth_saturn_unlock_watcher" in reth_leg
        assert "reth_saturn_el_balance_watch" not in reth_leg


@pytest.mark.parametrize("case", sorted(WAVE56_SATURN_EL_BALANCE_WATCH_CORRUPT_CASES))
def test_wave56_saturn_el_balance_watch_corrupt_sections_fail_closed_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    """Manifest-resealed semantic tampers on 28th MUST return HTTP 503 across all 6 routes."""
    corrupt_sec = WAVE56_SATURN_EL_BALANCE_WATCH_CORRUPT_CASES[case]
    report = _v2_report()
    report["reth_saturn_el_balance_watch"] = corrupt_sec
    manifest_overrides: dict[str, Any] = {}
    if isinstance(corrupt_sec.get("report_sha256"), str):
        manifest_overrides["reth_saturn_el_balance_watch_sha256"] = corrupt_sec["report_sha256"]
    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w56-el-{case}",
        report,
        manifest_overrides=manifest_overrides,
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503, (case, route)
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def test_wave56_raw_and_manifest_digest_tamper_fail_closed_all_six_routes(
    tmp_path: Path,
) -> None:
    """Raw un-resealed tampers & manifest digest mismatches on 28th fail closed 6/6."""
    report = _v2_report()
    report["reth_saturn_el_balance_watch"] = copy.deepcopy(_W56_BASE_EL_WATCH)
    base_manifest = {
        "reth_saturn_el_balance_watch_sha256": _W56_BASE_EL_WATCH["report_sha256"],
    }

    # 1. Raw un-resealed tamper on el_watch_verdict.
    run_raw_verdict, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w56-raw-verdict",
        report,
        manifest_overrides=base_manifest,
    )
    raw_bytes = (run_raw_verdict / "radar_report.json").read_bytes()
    tampered_verdict = raw_bytes.replace(
        b'"el_watch_verdict":"megapool_balance_credited"',
        b'"el_watch_verdict":"quiet_locked"',
        1,
    )
    assert tampered_verdict != raw_bytes
    (run_raw_verdict / "radar_report.json").write_bytes(tampered_verdict)
    with _radar_client(tmp_path, run_raw_verdict) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    # 2. Raw un-resealed tamper on deposit_pool_balance_wei.
    run_raw_dp, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w56-raw-dp",
        report,
        manifest_overrides=base_manifest,
    )
    raw_dp_bytes = (run_raw_dp / "radar_report.json").read_bytes()
    dp_str = f'"deposit_pool_balance_wei":"{6 * _W56_EL_ETH}"'.encode()
    tampered_dp = raw_dp_bytes.replace(
        dp_str,
        f'"deposit_pool_balance_wei":"{7 * _W56_EL_ETH}"'.encode(),
        1,
    )
    assert tampered_dp != raw_dp_bytes
    (run_raw_dp / "radar_report.json").write_bytes(tampered_dp)
    with _radar_client(tmp_path, run_raw_dp) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    # 3. Manifest digest mismatch for 28th.
    run_mm, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w56-mm",
        report,
        manifest_overrides={"reth_saturn_el_balance_watch_sha256": "0" * 64},
    )
    with _radar_client(tmp_path, run_mm) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    # 4. Orphan manifest digest when section is absent from radar_report.json.
    run_orphan, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w56-orphan",
        _v2_report(),
        manifest_overrides=base_manifest,
    )
    with _radar_client(tmp_path, run_orphan) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _sample_wave57_saturn_joint_watch_cli_artifacts() -> dict[str, dict[str, Any]]:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        specs, pks = _w57_joint_4mp_specs()
        exit_report = _make_w57_joint_exit_unlocks(specs)
        exit_path = tmp_dir / "w57_api_exit_unlocks.json"
        exit_path.write_bytes(canonical_json(exit_report) + b"\n")

        vals = _w57_joint_4mp_beacon_vals(pks)
        clock = _W57JointFakeClock()
        b0 = probe_beacon_unlock_countdown(
            exit_unlocks_json=exit_path,
            ledger_path=tmp_dir / "w57_api_b0.sqlite3",
            http_request=_make_w57_joint_beacon_http(vals, head_slot=_W57_JOINT_HEAD_SLOT_T0),
            clock=clock,
            sleep_ms=clock.sleep,
        )
        cal_t0 = build_saturn_unlock_calendar(exit_unlocks=exit_report, beacon_countdown=b0)
        b1 = probe_beacon_unlock_countdown(
            exit_unlocks_json=exit_path,
            ledger_path=tmp_dir / "w57_api_b1.sqlite3",
            http_request=_make_w57_joint_beacon_http(vals, head_slot=_W57_JOINT_HEAD_SLOT_T1),
            clock=clock,
            sleep_ms=clock.sleep,
        )
        cal_t1 = build_saturn_unlock_calendar(
            exit_unlocks=exit_report, beacon_countdown=b1, previous_calendar=cal_t0
        )
        b2 = probe_beacon_unlock_countdown(
            exit_unlocks_json=exit_path,
            ledger_path=tmp_dir / "w57_api_b2.sqlite3",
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
                "request_sha256": sha256_hex(b"w57-api-t1-req-1"),
                "response_sha256": sha256_hex(b"w57-api-t1-resp-1"),
            },
            {
                "id": 2,
                "stage": "multicall3_el_state",
                "method": "eth_call",
                "status_code": 200,
                "request_sha256": sha256_hex(b"w57-api-t1-req-2"),
                "response_sha256": sha256_hex(b"w57-api-t1-resp-2"),
            },
        ]
        el_ev_t2 = [
            {
                "id": 1,
                "stage": "header",
                "method": "eth_getBlockByNumber",
                "status_code": 200,
                "request_sha256": sha256_hex(b"w57-api-t2-req-1"),
                "response_sha256": sha256_hex(b"w57-api-t2-resp-1"),
            },
            {
                "id": 2,
                "stage": "multicall3_el_state",
                "method": "eth_call",
                "status_code": 200,
                "request_sha256": sha256_hex(b"w57-api-t2-req-2"),
                "response_sha256": sha256_hex(b"w57-api-t2-resp-2"),
            },
        ]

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
    return {
        "live_activity_t2": live_activity_t2,
        "live_dp_surge_t2": live_dp_surge_t2,
        "quiet_offline_t1": quiet_offline_t1,
    }


def _valid_reth_saturn_joint_watch(*, variant: str = "live_activity_t2") -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "saturn_joint_watch.json"
        path.write_bytes(canonical_json(_sample_wave57_saturn_joint_watch_cli_artifacts()[variant]))
        return radar_cli._ingest_reth_saturn_joint_watch(path)


_W57_BASE_JOINT_WATCH = _valid_reth_saturn_joint_watch(variant="live_activity_t2")
_W57_QUIET_JOINT_WATCH = _valid_reth_saturn_joint_watch(variant="quiet_offline_t1")


def _reseal_w57_joint_watch_section(
    base: dict[str, Any],
    mutate_fn: Callable[[dict[str, Any]], Any],
    *,
    reseal_report: bool = True,
) -> dict[str, Any]:
    sec = copy.deepcopy(base)
    mutate_fn(sec)
    if reseal_report:
        underlying_body = {k: v for k, v in sec.items() if k not in ("available", "report_sha256")}
        sec["report_sha256"] = sha256_hex(canonical_json(underlying_body))
    return sec


WAVE57_SATURN_JOINT_WATCH_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "stale_report_sha_verdict": _reseal_w57_joint_watch_section(
        _W57_BASE_JOINT_WATCH,
        lambda s: s.update({"joint_verdict": SATURN_JOINT_WATCH_VERDICT_QUIET}),
        reseal_report=False,
    ),
    "bad_report_sha256_digest": _mutate_wave52_section(
        _W57_BASE_JOINT_WATCH, lambda s: s.update({"report_sha256": "0" * 64})
    ),
    "resealed_bad_schema": _reseal_w57_joint_watch_section(
        _W57_BASE_JOINT_WATCH, lambda s: s.update({"schema": "oasis.reth-saturn-joint-watch.v99"})
    ),
    "resealed_unlock_execution_eligible": _reseal_w57_joint_watch_section(
        _W57_BASE_JOINT_WATCH, lambda s: s.update({"execution_eligible": True})
    ),
    "resealed_unlock_release_permitted": _reseal_w57_joint_watch_section(
        _W57_BASE_JOINT_WATCH, lambda s: s.update({"release_permitted": True})
    ),
    "resealed_unlock_promotion_evaluated": _reseal_w57_joint_watch_section(
        _W57_BASE_JOINT_WATCH, lambda s: s.update({"promotion_evaluated": True})
    ),
    "resealed_unlock_direct_gate": _reseal_w57_joint_watch_section(
        _W57_BASE_JOINT_WATCH, lambda s: s.update({"counts_toward_direct_5bps_gate": True})
    ),
    "resealed_shadow_false": _reseal_w57_joint_watch_section(
        _W57_BASE_JOINT_WATCH, lambda s: s.update({"shadow_only": False})
    ),
    "resealed_observation_only_false": _reseal_w57_joint_watch_section(
        _W57_BASE_JOINT_WATCH, lambda s: s.update({"observation_only": False})
    ),
    "resealed_nonzero_rpc_cost": _reseal_w57_joint_watch_section(
        _W57_BASE_JOINT_WATCH, lambda s: s.update({"rpc_cost_usd_micros": 1})
    ),
    "resealed_joint_verdict": _reseal_w57_joint_watch_section(
        _W57_BASE_JOINT_WATCH,
        lambda s: (
            s.update({"joint_verdict": SATURN_JOINT_WATCH_VERDICT_QUIET}),
            s["summary"].update({"joint_verdict": SATURN_JOINT_WATCH_VERDICT_QUIET}),
        ),
    ),
    "resealed_sequence_index": _reseal_w57_joint_watch_section(
        _W57_BASE_JOINT_WATCH,
        lambda s: (
            s.update({"sequence_index": 3}),
            s["summary"].update({"sequence_index": 3}),
        ),
    ),
    "resealed_rolling_history_count": _reseal_w57_joint_watch_section(
        _W57_BASE_JOINT_WATCH,
        lambda s: s["summary"].update({"rolling_history_count": 1}),
    ),
    "resealed_cumulative_head_slot_delta": _reseal_w57_joint_watch_section(
        _W57_BASE_JOINT_WATCH,
        lambda s: s["summary"].update(
            {"cumulative_head_slot_delta": s["summary"]["cumulative_head_slot_delta"] + 1}
        ),
    ),
    "resealed_cumulative_el_block_delta": _reseal_w57_joint_watch_section(
        _W57_BASE_JOINT_WATCH,
        lambda s: s["summary"].update(
            {"cumulative_el_block_delta": s["summary"]["cumulative_el_block_delta"] + 1}
        ),
    ),
    "resealed_deposit_pool_balance_wei": _reseal_w57_joint_watch_section(
        _W57_BASE_JOINT_WATCH,
        lambda s: s["summary"].update({"deposit_pool_balance_wei": str(7 * _W57_JOINT_ETH)}),
    ),
    "resealed_earliest_countdown_s": _reseal_w57_joint_watch_section(
        _W57_BASE_JOINT_WATCH,
        lambda s: s["summary"].update({"earliest_countdown_s": 0}),
    ),
    "resealed_total_requests_used": _reseal_w57_joint_watch_section(
        _W57_BASE_JOINT_WATCH,
        lambda s: s["provenance"].update({"total_requests_used": 7}),
    ),
    "resealed_summary_bool_for_int_credited": _reseal_w57_joint_watch_section(
        _W57_BASE_JOINT_WATCH,
        lambda s: s["summary"].update({"credited_megapool_count": True}),
    ),
    "resealed_summary_bool_for_int_seq_t1": _reseal_w57_joint_watch_section(
        _W57_QUIET_JOINT_WATCH,
        lambda s: s["summary"].update({"sequence_index": True}),
    ),
    "resealed_prov_bool_for_int_chain_id": _reseal_w57_joint_watch_section(
        _W57_BASE_JOINT_WATCH,
        lambda s: s["provenance"].update({"chain_id": True}),
    ),
    "resealed_origin_bool_for_int_seq": _reseal_w57_joint_watch_section(
        _W57_BASE_JOINT_WATCH,
        lambda s: s["series_origin"].update({"sequence_index": True}),
    ),
    "float_cumulative_el_block_delta": _mutate_wave52_section(
        _W57_BASE_JOINT_WATCH,
        lambda s: s["rolling_deltas"].update(
            {"cumulative_el_block_delta": float(s["rolling_deltas"]["cumulative_el_block_delta"])}
        ),
    ),
    "extra_top_level_key": _mutate_wave52_section(
        _W57_BASE_JOINT_WATCH, lambda s: s.update({"unexpected": 1})
    ),
    "conflicting_unavailable_with_payload": _mutate_wave52_section(
        _W57_BASE_JOINT_WATCH, lambda s: s.update({"available": False})
    ),
}


def test_wave57_29th_saturn_joint_watch_e2e_api_routes(tmp_path: Path) -> None:
    """E2E: 29th artifact serves identically across summary/engines/reth-burn (6/6 HTTP 200)."""
    joint_samples = _sample_wave57_saturn_joint_watch_cli_artifacts()
    el_samples = _sample_wave56_saturn_el_balance_watch_cli_artifacts()

    el_path = tmp_path / "saturn_el_watch_28.json"
    el_path.write_bytes(canonical_json(el_samples["dp_surge_live"]))
    joint_path = tmp_path / "saturn_joint_watch_29.json"
    joint_path.write_bytes(canonical_json(joint_samples["live_activity_t2"]))

    # 1. Full Wave 57 bundle with 28th + 29th serves 6/6 HTTP 200 with exact parity.
    run_dir = tmp_path / "radar-w57-e2e-full"
    manifest = radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_dir,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_saturn_el_balance_watch_json=el_path,
        reth_saturn_joint_watch_json=joint_path,
    )
    assert (
        manifest["reth_saturn_joint_watch_sha256"]
        == joint_samples["live_activity_t2"]["report_sha256"]
    )

    with _radar_client(tmp_path, run_dir) as client:
        responses = {route: client.get(route) for route in RADAR_ROUTES}
        for route, resp in responses.items():
            assert resp.status_code == 200, route
        summary_j = responses["/api/v1/radar/summary"].json()
        engines_j = responses["/api/v1/radar/engines"].json()["engines"]
        reth_j = responses["/api/v1/radar/reth-burn"].json()

        jw_key = "reth_saturn_joint_watch"
        assert summary_j[jw_key] == engines_j[jw_key] == reth_j[jw_key]
        jw_sec = reth_j[jw_key]
        assert jw_sec["available"] is True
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
        assert jw_sec["sequence_index"] == 2
        assert jw_sec["summary"]["rolling_history_count"] == 2
        assert jw_sec["summary"]["cumulative_head_slot_delta"] == 640
        assert jw_sec["summary"]["cumulative_el_block_delta"] == 120
        assert jw_sec["provenance"]["total_requests_used"] == 6
        assert jw_sec["summary"]["earliest_megapool"] == _W57_JOINT_MP_JAN12

    # 2. Alternate variants (live_dp_surge_t2 / quiet_offline_t1) serve 6/6 HTTP 200.
    for variant_name, expected_verdict in (
        ("live_dp_surge_t2", SATURN_JOINT_WATCH_VERDICT_DP_SURGE),
        ("quiet_offline_t1", SATURN_JOINT_WATCH_VERDICT_QUIET),
    ):
        jp = tmp_path / f"saturn_joint_watch_{variant_name}.json"
        jp.write_bytes(canonical_json(joint_samples[variant_name]))
        out_var = tmp_path / f"radar-w57-e2e-{variant_name}"
        radar_cli.run_radar(
            mode="synthetic",
            out_dir=out_var,
            now_ms=NOW_MS,
            bench_iters=5,
            reth_saturn_joint_watch_json=jp,
        )
        with _radar_client(tmp_path, out_var) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 200, (variant_name, route)
            summary_v = client.get("/api/v1/radar/summary").json()
            engines_v = client.get("/api/v1/radar/engines").json()["engines"]
            reth_v = client.get("/api/v1/radar/reth-burn").json()
            assert (
                summary_v["reth_saturn_joint_watch"]
                == engines_v["reth_saturn_joint_watch"]
                == reth_v["reth_saturn_joint_watch"]
            )
            assert reth_v["reth_saturn_joint_watch"]["joint_verdict"] == expected_verdict

    # 3. Legacy Wave 56 bundle omitting 29th serves 6/6 HTTP 200 cleanly without 29th key.
    run_w56_legacy = tmp_path / "radar-w57-legacy-w56"
    radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_w56_legacy,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_saturn_el_balance_watch_json=el_path,
    )
    with _radar_client(tmp_path, run_w56_legacy) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200, route
        reth_leg = client.get("/api/v1/radar/reth-burn").json()
        assert "reth_saturn_el_balance_watch" in reth_leg
        assert "reth_saturn_joint_watch" not in reth_leg


@pytest.mark.parametrize("case", sorted(WAVE57_SATURN_JOINT_WATCH_CORRUPT_CASES))
def test_wave57_saturn_joint_watch_corrupt_sections_fail_closed_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    """Manifest-resealed semantic tampers on 29th MUST return HTTP 503 across all 6 routes."""
    corrupt_sec = WAVE57_SATURN_JOINT_WATCH_CORRUPT_CASES[case]
    report = _v2_report()
    report["reth_saturn_joint_watch"] = corrupt_sec
    manifest_overrides: dict[str, Any] = {}
    if isinstance(corrupt_sec.get("report_sha256"), str):
        manifest_overrides["reth_saturn_joint_watch_sha256"] = corrupt_sec["report_sha256"]
    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w57-joint-{case}",
        report,
        manifest_overrides=manifest_overrides,
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503, (case, route)
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def test_wave57_raw_and_manifest_digest_tamper_fail_closed_all_six_routes(
    tmp_path: Path,
) -> None:
    """Raw un-resealed tampers & manifest digest mismatches on 29th fail closed 6/6."""
    report = _v2_report()
    report["reth_saturn_joint_watch"] = copy.deepcopy(_W57_BASE_JOINT_WATCH)
    base_manifest = {
        "reth_saturn_joint_watch_sha256": _W57_BASE_JOINT_WATCH["report_sha256"],
    }

    # 1. Raw un-resealed tamper on joint_verdict.
    run_raw_verdict, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w57-raw-verdict",
        report,
        manifest_overrides=base_manifest,
    )
    raw_bytes = (run_raw_verdict / "radar_report.json").read_bytes()
    tampered_verdict = raw_bytes.replace(
        b'"joint_verdict":"megapool_balance_activity"',
        b'"joint_verdict":"quiet_countdown"',
        1,
    )
    assert tampered_verdict != raw_bytes
    (run_raw_verdict / "radar_report.json").write_bytes(tampered_verdict)
    with _radar_client(tmp_path, run_raw_verdict) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    # 2. Raw un-resealed tamper on deposit_pool_balance_wei.
    run_raw_dp, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w57-raw-dp",
        report,
        manifest_overrides=base_manifest,
    )
    raw_dp_bytes = (run_raw_dp / "radar_report.json").read_bytes()
    dp_str = f'"deposit_pool_balance_wei":"{6 * _W57_JOINT_ETH}"'.encode()
    tampered_dp = raw_dp_bytes.replace(
        dp_str,
        f'"deposit_pool_balance_wei":"{7 * _W57_JOINT_ETH}"'.encode(),
        1,
    )
    assert tampered_dp != raw_dp_bytes
    (run_raw_dp / "radar_report.json").write_bytes(tampered_dp)
    with _radar_client(tmp_path, run_raw_dp) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    # 3. Manifest digest mismatch for 29th (even with valid radar_report_sha256).
    run_mm, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w57-mm",
        report,
        manifest_overrides={"reth_saturn_joint_watch_sha256": "0" * 64},
    )
    with _radar_client(tmp_path, run_mm) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    # 4. Orphan manifest digest when section is absent from radar_report.json.
    run_orphan, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w57-orphan",
        _v2_report(),
        manifest_overrides=base_manifest,
    )
    with _radar_client(tmp_path, run_orphan) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _w58_fixed_perf_counter(elapsed_us: int) -> Callable[[], int]:
    ticks = iter((1_000_000, 1_000_000 + elapsed_us * 1_000))
    return lambda: next(ticks)


def _sample_wave58_live_deposit_regime_cli_artifacts() -> dict[str, dict[str, Any]]:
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
    zero_deposit_pool = analyze_live_deposit_regime(
        base_probe,
        base_pools,
        live_deposit_pool_wei=0,
        ekubo_per_crossed_tick_gas=0,
        wsteth_per_crossed_tick_gas=0,
        allow_python_fallback=True,
        perf_counter_ns=_w58_fixed_perf_counter(75),
    )
    return {
        "dual_2tx_live_calibrated": dual_2tx_live_calibrated,
        "ekubo_single_live": ekubo_single_live,
        "unprofitable_high_bf": unprofitable_high_bf,
        "zero_deposit_pool": zero_deposit_pool,
    }


def _valid_reth_live_deposit_regime(*, variant: str = "dual_2tx_live_calibrated") -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "live_deposit_regime.json"
        path.write_bytes(
            canonical_json(_sample_wave58_live_deposit_regime_cli_artifacts()[variant])
        )
        return radar_cli._ingest_reth_live_deposit_regime(path)


_W58_BASE_REGIME = _valid_reth_live_deposit_regime(variant="dual_2tx_live_calibrated")
_W58_EKUBO_REGIME = _valid_reth_live_deposit_regime(variant="ekubo_single_live")
_W58_UNPROF_REGIME = _valid_reth_live_deposit_regime(variant="unprofitable_high_bf")
_W58_ZERO_REGIME = _valid_reth_live_deposit_regime(variant="zero_deposit_pool")


WAVE58_LIVE_DEPOSIT_REGIME_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "bad_report_sha256_format": _mutate_wave52_section(
        _W58_BASE_REGIME, lambda s: s.update({"report_sha256": "not-a-sha256"})
    ),
    "bad_schema": _mutate_wave52_section(
        _W58_BASE_REGIME, lambda s: s.update({"schema": "oasis.reth-live-deposit-regime.v99"})
    ),
    "unlock_execution_eligible": _mutate_wave52_section(
        _W58_BASE_REGIME, lambda s: s.update({"execution_eligible": True})
    ),
    "unlock_release_permitted": _mutate_wave52_section(
        _W58_BASE_REGIME, lambda s: s.update({"release_permitted": True})
    ),
    "unlock_promotion_evaluated": _mutate_wave52_section(
        _W58_BASE_REGIME, lambda s: s.update({"promotion_evaluated": True})
    ),
    "unlock_direct_gate": _mutate_wave52_section(
        _W58_BASE_REGIME, lambda s: s.update({"counts_toward_direct_5bps_gate": True})
    ),
    "shadow_false": _mutate_wave52_section(
        _W58_BASE_REGIME, lambda s: s.update({"shadow_only": False})
    ),
    "observation_only_false": _mutate_wave52_section(
        _W58_BASE_REGIME, lambda s: s.update({"observation_only": False})
    ),
    "nonzero_rpc_cost": _mutate_wave52_section(
        _W58_BASE_REGIME, lambda s: s.update({"rpc_cost_usd_micros": 1})
    ),
    "bad_capture_mode": _mutate_wave52_section(
        _W58_BASE_REGIME, lambda s: s.update({"capture_mode": "unknown_mode"})
    ),
    "offline_nonzero_requests": _mutate_wave52_section(
        _W58_EKUBO_REGIME, lambda s: s.update({"capture_requests_used": 1})
    ),
    "live_zero_requests": _mutate_wave52_section(
        _W58_BASE_REGIME, lambda s: s.update({"capture_requests_used": 0})
    ),
    "bad_deposit_pool_address": _mutate_wave52_section(
        _W58_BASE_REGIME, lambda s: s.update({"deposit_pool_address": "0x" + "11" * 20})
    ),
    "same_block_verified_false": _mutate_wave52_section(
        _W58_BASE_REGIME, lambda s: s.update({"same_block_verified": False})
    ),
    "dynamic_tick_gas_flag_mismatch": _mutate_wave52_section(
        _W58_BASE_REGIME, lambda s: s.update({"dynamic_tick_gas_enabled": False})
    ),
    "zero_tick_gas_but_dynamic_true": _mutate_wave52_section(
        _W58_ZERO_REGIME, lambda s: s.update({"dynamic_tick_gas_enabled": True})
    ),
    "low_ekubo_0d_gas": _mutate_wave52_section(
        _W58_BASE_REGIME, lambda s: s.update({"ekubo_0d_gas": 20_999})
    ),
    "low_seq_2tx_gas": _mutate_wave52_section(
        _W58_BASE_REGIME, lambda s: s.update({"sequential_2tx_gas": 41_999})
    ),
    "max_burnable_mismatch": _mutate_wave52_section(
        _W58_BASE_REGIME,
        lambda s: s.update({"max_burnable_reth_wei": str(int(s["max_burnable_reth_wei"], 10) + 1)}),
    ),
    "actionability_winner_mismatch": _mutate_wave52_section(
        _W58_BASE_REGIME,
        lambda s: s.update({"live_actionability": LIVE_DEPOSIT_REGIME_ACT_SINGLE_EKUBO}),
    ),
    "zero_deposit_with_nonzero_winner": _mutate_wave52_section(
        _W58_ZERO_REGIME,
        lambda s: s.update({"live_winner": "ekubo_direct_only"}),
    ),
    "dual_gain_arithmetic_tamper": _mutate_wave52_section(
        _W58_BASE_REGIME,
        lambda s: s.update(
            {
                "dual_2tx_gain_vs_best_single_wei": str(
                    int(s["dual_2tx_gain_vs_best_single_wei"], 10) + 1
                )
            }
        ),
    ),
    "live_net_profit_mismatch": _mutate_wave52_section(
        _W58_BASE_REGIME,
        lambda s: s.update({"live_net_profit_wei": str(int(s["live_net_profit_wei"], 10) + 1)}),
    ),
    "none_profitable_nonzero_gain": _mutate_wave52_section(
        _W58_UNPROF_REGIME,
        lambda s: s.update({"dual_2tx_gain_vs_best_single_wei": "1"}),
    ),
    "breakeven_max_mismatch": _mutate_wave52_section(
        _W58_BASE_REGIME,
        lambda s: s.update(
            {"breakeven_base_fee_wei": str(int(s["breakeven_base_fee_wei"], 10) + 1)}
        ),
    ),
    "crossover_bf_without_ref_route": _mutate_wave52_section(
        _W58_ZERO_REGIME,
        lambda s: s.update({"dual_vs_single_crossover_base_fee_wei": "100000000"}),
    ),
    "crossover_ref_mismatch_best_single": _mutate_wave52_section(
        _W58_EKUBO_REGIME,
        lambda s: s.update({"crossover_reference_single_route": "wsteth_two_hop_only"}),
    ),
    "small_dual_without_small_prof": _mutate_wave52_section(
        _W58_BASE_REGIME,
        lambda s: s.update({"smallest_profitable_reference_deposit_wei": None}),
    ),
    "small_dual_lt_small_prof": _mutate_wave52_section(
        _W58_BASE_REGIME,
        lambda s: s.update(
            {
                "smallest_profitable_reference_deposit_wei": str(
                    int(s["smallest_dual_2tx_winning_reference_deposit_wei"], 10) + 1
                )
            }
        ),
    ),
    "frontier_cell_product_mismatch": _mutate_wave52_section(
        _W58_BASE_REGIME,
        lambda s: s.update(
            {
                "frontier_cell_count": s["frontier_cell_count"] + 1,
                "unprofitable_frontier_cell_count": s["unprofitable_frontier_cell_count"] + 1,
            }
        ),
    ),
    "frontier_cell_sum_mismatch": _mutate_wave52_section(
        _W58_BASE_REGIME,
        lambda s: s.update(
            {"unprofitable_frontier_cell_count": s["unprofitable_frontier_cell_count"] + 1}
        ),
    ),
    "live_winner_zero_frontier_cells": _mutate_wave52_section(
        _W58_BASE_REGIME,
        lambda s: s.update(
            {
                "unprofitable_frontier_cell_count": (
                    s["unprofitable_frontier_cell_count"]
                    + s["dual_2tx_winning_frontier_cell_count"]
                ),
                "dual_2tx_winning_frontier_cell_count": 0,
                "smallest_dual_2tx_winning_reference_deposit_wei": None,
            }
        ),
    ),
    "deposit_count_gap_gt_1": _mutate_wave52_section(
        _W58_BASE_REGIME,
        lambda s: s.update({"reference_deposit_count": s["deposit_size_count"] - 2}),
    ),
    "float_rust_eval_elapsed_us": _mutate_wave52_section(
        _W58_BASE_REGIME, lambda s: s.update({"rust_eval_elapsed_us": 125.5})
    ),
    "bool_for_int_block_number": _mutate_wave52_section(
        _W58_BASE_REGIME, lambda s: s.update({"block_number": True})
    ),
    "extra_top_level_key": _mutate_wave52_section(
        _W58_BASE_REGIME, lambda s: s.update({"unexpected": 1})
    ),
    "missing_top_level_key": _mutate_wave52_section(
        _W58_BASE_REGIME, lambda s: s.pop("rust_eval_elapsed_us")
    ),
    "conflicting_unavailable_with_payload": _mutate_wave52_section(
        _W58_BASE_REGIME, lambda s: s.update({"available": False})
    ),
}


def test_wave58_30th_live_deposit_regime_e2e_api_routes(tmp_path: Path) -> None:
    """E2E: 30th artifact serves identically across summary/engines/reth-burn (6/6 HTTP 200)."""
    regime_samples = _sample_wave58_live_deposit_regime_cli_artifacts()
    joint_samples = _sample_wave57_saturn_joint_watch_cli_artifacts()

    joint_path = tmp_path / "saturn_joint_watch_29.json"
    joint_path.write_bytes(canonical_json(joint_samples["live_activity_t2"]))
    regime_path = tmp_path / "live_deposit_regime_30.json"
    regime_path.write_bytes(canonical_json(regime_samples["dual_2tx_live_calibrated"]))

    # 1. Full Wave 58 bundle with 29th + 30th serves 6/6 HTTP 200 with exact parity.
    run_dir = tmp_path / "radar-w58-e2e-full"
    manifest = radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_dir,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_saturn_joint_watch_json=joint_path,
        reth_live_deposit_regime_json=regime_path,
    )
    assert (
        manifest["reth_live_deposit_regime_sha256"]
        == regime_samples["dual_2tx_live_calibrated"]["report_sha256"]
    )

    with _radar_client(tmp_path, run_dir) as client:
        responses = {route: client.get(route) for route in RADAR_ROUTES}
        for route, resp in responses.items():
            assert resp.status_code == 200, route
        summary_j = responses["/api/v1/radar/summary"].json()
        engines_j = responses["/api/v1/radar/engines"].json()["engines"]
        reth_j = responses["/api/v1/radar/reth-burn"].json()

        key = "reth_live_deposit_regime"
        assert summary_j[key] == engines_j[key] == reth_j[key]
        sec = reth_j[key]
        assert sec["available"] is True
        assert sec["schema"] == LIVE_DEPOSIT_REGIME_SCHEMA
        assert sec["shadow_only"] is True
        assert sec["observation_only"] is True
        assert sec["rpc_cost_usd_micros"] == 0
        assert sec["execution_eligible"] is False
        assert sec["release_permitted"] is False
        assert sec["promotion_evaluated"] is False
        assert sec["counts_toward_direct_5bps_gate"] is False
        assert sec["live_actionability"] == LIVE_DEPOSIT_REGIME_ACT_DUAL_2TX
        assert sec["live_winner"] == "dual_deep_sequential_2tx"
        assert sec["dynamic_tick_gas_enabled"] is True
        assert sec["ekubo_per_crossed_tick_gas"] == _W58_REGIME_CALIBRATED_TICK_GAS
        assert sec["rust_eval_elapsed_us"] == 125

    # 2. Alternate variants serve 6/6 HTTP 200 with exact parity.
    for variant_name, expected_act in (
        ("ekubo_single_live", LIVE_DEPOSIT_REGIME_ACT_SINGLE_EKUBO),
        ("unprofitable_high_bf", LIVE_DEPOSIT_REGIME_ACT_UNPROFITABLE),
        ("zero_deposit_pool", LIVE_DEPOSIT_REGIME_ACT_ZERO_DP),
    ):
        rp = tmp_path / f"live_deposit_regime_{variant_name}.json"
        rp.write_bytes(canonical_json(regime_samples[variant_name]))
        out_var = tmp_path / f"radar-w58-e2e-{variant_name}"
        radar_cli.run_radar(
            mode="synthetic",
            out_dir=out_var,
            now_ms=NOW_MS,
            bench_iters=5,
            reth_live_deposit_regime_json=rp,
        )
        with _radar_client(tmp_path, out_var) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 200, (variant_name, route)
            summary_v = client.get("/api/v1/radar/summary").json()
            engines_v = client.get("/api/v1/radar/engines").json()["engines"]
            reth_v = client.get("/api/v1/radar/reth-burn").json()
            assert (
                summary_v["reth_live_deposit_regime"]
                == engines_v["reth_live_deposit_regime"]
                == reth_v["reth_live_deposit_regime"]
            )
            assert reth_v["reth_live_deposit_regime"]["live_actionability"] == expected_act

    # 3. Legacy Wave 57 bundle omitting 30th serves 6/6 HTTP 200 cleanly without 30th key.
    run_w57_legacy = tmp_path / "radar-w58-legacy-w57"
    radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_w57_legacy,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_saturn_joint_watch_json=joint_path,
    )
    with _radar_client(tmp_path, run_w57_legacy) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200, route
        reth_leg = client.get("/api/v1/radar/reth-burn").json()
        assert "reth_saturn_joint_watch" in reth_leg
        assert "reth_live_deposit_regime" not in reth_leg

    # 4. Explicit unavailable sentinel section serves 6/6 HTTP 200 cleanly.
    unavail_report = _v2_report()
    unavail_report["reth_live_deposit_regime"] = {
        "available": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    unavail_dir, _ = _write_radar_bundle(tmp_path / "radar-w58-unavail", unavail_report)
    with _radar_client(tmp_path, unavail_dir) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200, route
        reth_unavail = client.get("/api/v1/radar/reth-burn").json()
        assert reth_unavail["reth_live_deposit_regime"]["available"] is False
        assert reth_unavail["reth_live_deposit_regime"]["report_sha256"] is None


@pytest.mark.parametrize("case", sorted(WAVE58_LIVE_DEPOSIT_REGIME_CORRUPT_CASES))
def test_wave58_live_deposit_regime_corrupt_sections_fail_closed_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    """Manifest-resealed semantic tampers on 30th MUST return HTTP 503 across all 6 routes."""
    corrupt_sec = WAVE58_LIVE_DEPOSIT_REGIME_CORRUPT_CASES[case]
    report = _v2_report()
    report["reth_live_deposit_regime"] = corrupt_sec
    manifest_overrides: dict[str, Any] = {}
    if isinstance(corrupt_sec.get("report_sha256"), str):
        manifest_overrides["reth_live_deposit_regime_sha256"] = corrupt_sec["report_sha256"]
    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w58-regime-{case}",
        report,
        manifest_overrides=manifest_overrides,
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503, (case, route)
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def test_wave58_raw_and_manifest_digest_tamper_fail_closed_all_six_routes(
    tmp_path: Path,
) -> None:
    """Raw un-resealed tampers & manifest digest mismatches on 30th fail closed 6/6."""
    report = _v2_report()
    report["reth_live_deposit_regime"] = copy.deepcopy(_W58_BASE_REGIME)
    base_manifest = {
        "reth_live_deposit_regime_sha256": _W58_BASE_REGIME["report_sha256"],
    }

    # 1. Raw un-resealed tamper on live_actionability.
    run_raw_act, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w58-raw-act",
        report,
        manifest_overrides=base_manifest,
    )
    raw_bytes = (run_raw_act / "radar_report.json").read_bytes()
    tampered_act = raw_bytes.replace(
        b'"live_actionability":"profitable_dual_deep_2tx"',
        b'"live_actionability":"profitable_single_tx_ekubo"',
        1,
    )
    assert tampered_act != raw_bytes
    (run_raw_act / "radar_report.json").write_bytes(tampered_act)
    with _radar_client(tmp_path, run_raw_act) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    # 2. Raw un-resealed tamper on live_deposit_pool_wei.
    run_raw_dp, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w58-raw-dp",
        report,
        manifest_overrides=base_manifest,
    )
    raw_dp_bytes = (run_raw_dp / "radar_report.json").read_bytes()
    dp_str = f'"live_deposit_pool_wei":"{72 * LIVE_DEPOSIT_REGIME_WAD}"'.encode()
    tampered_dp = raw_dp_bytes.replace(
        dp_str,
        f'"live_deposit_pool_wei":"{73 * LIVE_DEPOSIT_REGIME_WAD}"'.encode(),
        1,
    )
    assert tampered_dp != raw_dp_bytes
    (run_raw_dp / "radar_report.json").write_bytes(tampered_dp)
    with _radar_client(tmp_path, run_raw_dp) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    # 3. Manifest digest mismatch for 30th (even with valid radar_report_sha256).
    run_mm, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w58-mm",
        report,
        manifest_overrides={"reth_live_deposit_regime_sha256": "0" * 64},
    )
    with _radar_client(tmp_path, run_mm) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    # 4. Orphan manifest digest when section is absent from radar_report.json.
    run_orphan, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w58-orphan",
        _v2_report(),
        manifest_overrides=base_manifest,
    )
    with _radar_client(tmp_path, run_orphan) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def _w59_fixed_perf_counter(elapsed_us: int) -> Callable[[], int]:
    ticks = iter((2_000_000, 2_000_000 + elapsed_us * 1_000))
    return lambda: next(ticks)


def _sample_wave59_burnable_collateral_regime_cli_artifacts() -> dict[str, dict[str, Any]]:
    split_probe = _make_w59_burnable_cl_probe(ekubo_liquidity=6_000 * LIVE_DEPOSIT_REGIME_WAD)
    deep_probe = _make_w59_burnable_cl_probe(ekubo_liquidity=60_000 * LIVE_DEPOSIT_REGIME_WAD)
    base_pools = _make_w59_burnable_wsteth_pools(multi_v4=True)
    drill = _make_w59_burnable_osaka_drill()

    saturn1_phantom_trap_live = analyze_burnable_collateral_regime(
        split_probe,
        base_pools,
        collateral_snapshot=_make_w59_burnable_snapshot(),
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
    dual_2tx_excess_unlocked = analyze_burnable_collateral_regime(
        split_probe,
        base_pools,
        collateral_snapshot=_make_w59_burnable_snapshot(
            resolved_dp=_W59_BURNABLE_SATURN1_DP,
            reth_eth_wei=2 * LIVE_DEPOSIT_REGIME_WAD,
            dp_balance_wei=70 * LIVE_DEPOSIT_REGIME_WAD,
            dp_excess_wei=70 * LIVE_DEPOSIT_REGIME_WAD,
            dp_node_balance_wei=0,
            legacy_excess_wei=None,
        ),
        osaka_whale_drill=drill,
        ekubo_per_crossed_tick_gas=_W59_BURNABLE_CALIBRATED_TICK_GAS,
        wsteth_per_crossed_tick_gas=_W59_BURNABLE_CALIBRATED_TICK_GAS,
        allow_python_fallback=True,
        capture_mode=BURNABLE_COLLATERAL_CAPTURE_OFFLINE,
        capture_requests_used=0,
        perf_counter_ns=_w59_fixed_perf_counter(118),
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
    return {
        "saturn1_phantom_trap_live": saturn1_phantom_trap_live,
        "dual_2tx_excess_unlocked": dual_2tx_excess_unlocked,
        "ekubo_single_legacy_not_upgraded": ekubo_single_legacy_not_upgraded,
        "zero_burnable_static_tick_gas": zero_burnable_static_tick_gas,
    }


def _valid_reth_burnable_collateral_regime(
    *, variant: str = "saturn1_phantom_trap_live"
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "burnable_collateral_regime.json"
        path.write_bytes(
            canonical_json(_sample_wave59_burnable_collateral_regime_cli_artifacts()[variant])
        )
        return radar_cli._ingest_reth_burnable_collateral_regime(path)


_W59_PHANTOM_REGIME = _valid_reth_burnable_collateral_regime(variant="saturn1_phantom_trap_live")
_W59_DUAL_REGIME = _valid_reth_burnable_collateral_regime(variant="dual_2tx_excess_unlocked")
_W59_EKUBO_LEGACY_REGIME = _valid_reth_burnable_collateral_regime(
    variant="ekubo_single_legacy_not_upgraded"
)
_W59_ZERO_REGIME = _valid_reth_burnable_collateral_regime(variant="zero_burnable_static_tick_gas")


WAVE59_BURNABLE_COLLATERAL_REGIME_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "bad_report_sha256_format": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.update({"report_sha256": "not-a-sha256"})
    ),
    "bad_schema": _mutate_wave52_section(
        _W59_PHANTOM_REGIME,
        lambda s: s.update({"schema": "oasis.reth-burnable-collateral-regime.v99"}),
    ),
    "unlock_execution_eligible": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.update({"execution_eligible": True})
    ),
    "unlock_release_permitted": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.update({"release_permitted": True})
    ),
    "unlock_promotion_evaluated": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.update({"promotion_evaluated": True})
    ),
    "unlock_direct_gate": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.update({"counts_toward_direct_5bps_gate": True})
    ),
    "shadow_false": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.update({"shadow_only": False})
    ),
    "observation_only_false": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.update({"observation_only": False})
    ),
    "nonzero_rpc_cost": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.update({"rpc_cost_usd_micros": 1})
    ),
    "bad_capture_mode": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.update({"capture_mode": "unknown_mode"})
    ),
    "offline_nonzero_requests": _mutate_wave52_section(
        _W59_DUAL_REGIME, lambda s: s.update({"capture_requests_used": 1})
    ),
    "live_zero_requests": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.update({"capture_requests_used": 0})
    ),
    "bad_collateral_source": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.update({"collateral_source": "unknown_source"})
    ),
    "bad_rocket_storage_address": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.update({"rocket_storage_address": "0x" + "11" * 20})
    ),
    "bad_legacy_deposit_pool_address": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.update({"legacy_deposit_pool_address": "0x" + "22" * 20})
    ),
    "bad_reth_token_address": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.update({"reth_token_address": "0x" + "33" * 20})
    ),
    "zero_resolved_deposit_pool_address": _mutate_wave52_section(
        _W59_PHANTOM_REGIME,
        lambda s: s.update({"resolved_deposit_pool_address": BURNABLE_COLLATERAL_ZERO_ADDRESS}),
    ),
    "upgraded_flag_mismatch": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.update({"deposit_pool_upgraded_from_legacy": False})
    ),
    "same_block_verified_false": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.update({"same_block_verified": False})
    ),
    "dynamic_tick_gas_flag_mismatch": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.update({"dynamic_tick_gas_enabled": False})
    ),
    "zero_tick_gas_but_dynamic_true": _mutate_wave52_section(
        _W59_ZERO_REGIME, lambda s: s.update({"dynamic_tick_gas_enabled": True})
    ),
    "low_ekubo_0d_gas": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.update({"ekubo_0d_gas": 20_999})
    ),
    "low_seq_2tx_gas": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.update({"sequential_2tx_gas": 41_999})
    ),
    "conservation_verified_false": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.update({"conservation_verified": False})
    ),
    "conservation_total_collateral_mismatch": _mutate_wave52_section(
        _W59_PHANTOM_REGIME,
        lambda s: s.update(
            {"reth_total_collateral_wei": str(int(s["reth_total_collateral_wei"], 10) + 1)}
        ),
    ),
    "conservation_immediately_burnable_mismatch": _mutate_wave52_section(
        _W59_PHANTOM_REGIME,
        lambda s: s.update(
            {"immediately_burnable_eth_wei": str(int(s["immediately_burnable_eth_wei"], 10) + 1)}
        ),
    ),
    "excess_exceeds_deposit_pool_balance": _mutate_wave52_section(
        _W59_PHANTOM_REGIME,
        lambda s: s.update(
            {
                "deposit_pool_excess_balance_wei": str(int(s["deposit_pool_balance_wei"], 10) + 1),
                "queue_locked_deposit_pool_wei": "0",
            }
        ),
    ),
    "queue_locked_arithmetic_tamper": _mutate_wave52_section(
        _W59_PHANTOM_REGIME,
        lambda s: s.update(
            {"queue_locked_deposit_pool_wei": str(int(s["queue_locked_deposit_pool_wei"], 10) - 1)}
        ),
    ),
    "legacy_phantom_arithmetic_tamper": _mutate_wave52_section(
        _W59_PHANTOM_REGIME,
        lambda s: s.update(
            {"legacy_excess_phantom_wei": str(int(s["legacy_excess_phantom_wei"], 10) - 1)}
        ),
    ),
    "legacy_phantom_nonnull_without_legacy_excess": _mutate_wave52_section(
        _W59_DUAL_REGIME,
        lambda s: s.update({"legacy_excess_phantom_wei": "1"}),
    ),
    "legacy_not_upgraded_excess_mismatch": _mutate_wave52_section(
        _W59_EKUBO_LEGACY_REGIME,
        lambda s: s.update(
            {
                "legacy_deposit_pool_excess_balance_wei": str(
                    int(s["deposit_pool_excess_balance_wei"], 10) + 1
                ),
                "legacy_excess_phantom_wei": "1",
            }
        ),
    ),
    "legacy_stale_flag_mismatch": _mutate_wave52_section(
        _W59_PHANTOM_REGIME,
        lambda s: s.update({"legacy_stale_address_phantom_detected": False}),
    ),
    "phantom_overstatement_arithmetic_tamper": _mutate_wave52_section(
        _W59_PHANTOM_REGIME,
        lambda s: s.update(
            {
                "phantom_profit_overstatement_wei": str(
                    int(s["phantom_profit_overstatement_wei"], 10) + 1
                )
            }
        ),
    ),
    "phantom_trap_flag_false_when_trapped": _mutate_wave52_section(
        _W59_PHANTOM_REGIME,
        lambda s: s.update({"phantom_liquidity_trap_detected": False}),
    ),
    "phantom_trap_flag_true_without_queue_lock": _mutate_wave52_section(
        _W59_DUAL_REGIME,
        lambda s: s.update({"phantom_liquidity_trap_detected": True}),
    ),
    "naive_none_profitable_nonzero_profit": _mutate_wave52_section(
        _W59_PHANTOM_REGIME,
        lambda s: s.update({"naive_deposit_pool_winner": "none_profitable"}),
    ),
    "max_burnable_mismatch": _mutate_wave52_section(
        _W59_DUAL_REGIME,
        lambda s: s.update({"max_burnable_reth_wei": str(int(s["max_burnable_reth_wei"], 10) + 1)}),
    ),
    "actionability_winner_mismatch": _mutate_wave52_section(
        _W59_DUAL_REGIME,
        lambda s: s.update({"immediate_actionability": BURNABLE_COLLATERAL_ACT_SINGLE_EKUBO}),
    ),
    "zero_burnable_with_nonzero_winner": _mutate_wave52_section(
        _W59_ZERO_REGIME,
        lambda s: s.update({"live_winner": "ekubo_direct_only"}),
    ),
    "dual_gain_arithmetic_tamper": _mutate_wave52_section(
        _W59_DUAL_REGIME,
        lambda s: s.update(
            {
                "dual_2tx_gain_vs_best_single_wei": str(
                    int(s["dual_2tx_gain_vs_best_single_wei"], 10) + 1
                )
            }
        ),
    ),
    "live_net_profit_mismatch": _mutate_wave52_section(
        _W59_DUAL_REGIME,
        lambda s: s.update({"live_net_profit_wei": str(int(s["live_net_profit_wei"], 10) + 1)}),
    ),
    "none_profitable_nonzero_gain": _mutate_wave52_section(
        _W59_PHANTOM_REGIME,
        lambda s: s.update({"dual_2tx_gain_vs_best_single_wei": "1"}),
    ),
    "breakeven_max_mismatch": _mutate_wave52_section(
        _W59_DUAL_REGIME,
        lambda s: s.update(
            {"breakeven_base_fee_wei": str(int(s["breakeven_base_fee_wei"], 10) + 1)}
        ),
    ),
    "crossover_bf_without_ref_route": _mutate_wave52_section(
        _W59_ZERO_REGIME,
        lambda s: s.update({"dual_vs_single_crossover_base_fee_wei": "100000000"}),
    ),
    "crossover_ref_mismatch_best_single": _mutate_wave52_section(
        _W59_EKUBO_LEGACY_REGIME,
        lambda s: s.update({"crossover_reference_single_route": "wsteth_two_hop_only"}),
    ),
    "small_dual_without_small_prof": _mutate_wave52_section(
        _W59_PHANTOM_REGIME,
        lambda s: s.update({"smallest_profitable_megapool_inflow_wei": None}),
    ),
    "small_dual_lt_small_prof": _mutate_wave52_section(
        _W59_PHANTOM_REGIME,
        lambda s: s.update(
            {
                "smallest_profitable_megapool_inflow_wei": str(
                    int(s["smallest_dual_2tx_winning_megapool_inflow_wei"], 10) + 1
                )
            }
        ),
    ),
    "frontier_cell_product_mismatch": _mutate_wave52_section(
        _W59_PHANTOM_REGIME,
        lambda s: s.update(
            {
                "frontier_cell_count": s["frontier_cell_count"] + 1,
                "unprofitable_frontier_cell_count": s["unprofitable_frontier_cell_count"] + 1,
            }
        ),
    ),
    "frontier_cell_sum_mismatch": _mutate_wave52_section(
        _W59_PHANTOM_REGIME,
        lambda s: s.update(
            {"unprofitable_frontier_cell_count": s["unprofitable_frontier_cell_count"] + 1}
        ),
    ),
    "live_winner_zero_frontier_cells": _mutate_wave52_section(
        _W59_DUAL_REGIME,
        lambda s: s.update(
            {
                "unprofitable_frontier_cell_count": (
                    s["unprofitable_frontier_cell_count"]
                    + s["dual_2tx_winning_frontier_cell_count"]
                ),
                "dual_2tx_winning_frontier_cell_count": 0,
                "smallest_dual_2tx_winning_megapool_inflow_wei": None,
            }
        ),
    ),
    "naive_winner_zero_frontier_cells": _mutate_wave52_section(
        _W59_PHANTOM_REGIME,
        lambda s: s.update(
            {
                "unprofitable_frontier_cell_count": (
                    s["unprofitable_frontier_cell_count"]
                    + s["dual_2tx_winning_frontier_cell_count"]
                    + s["ekubo_winning_frontier_cell_count"]
                    + s["wsteth_winning_frontier_cell_count"]
                ),
                "dual_2tx_winning_frontier_cell_count": 0,
                "ekubo_winning_frontier_cell_count": 0,
                "wsteth_winning_frontier_cell_count": 0,
                "smallest_profitable_megapool_inflow_wei": None,
                "smallest_dual_2tx_winning_megapool_inflow_wei": None,
            }
        ),
    ),
    "size_count_gap_gt_2": _mutate_wave52_section(
        _W59_PHANTOM_REGIME,
        lambda s: s.update({"reference_megapool_inflow_count": s["size_count"] - 3}),
    ),
    "zero_burn_unprofitable_cells_too_low": _mutate_wave52_section(
        _W59_ZERO_REGIME,
        lambda s: s.update(
            {
                "ekubo_winning_frontier_cell_count": (
                    s["ekubo_winning_frontier_cell_count"]
                    + s["unprofitable_frontier_cell_count"]
                    - (s["base_fee_count"] - 1)
                ),
                "unprofitable_frontier_cell_count": s["base_fee_count"] - 1,
            }
        ),
    ),
    "float_rust_eval_elapsed_us": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.update({"rust_eval_elapsed_us": 142.5})
    ),
    "bool_for_int_block_number": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.update({"block_number": True})
    ),
    "extra_top_level_key": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.update({"unexpected": 1})
    ),
    "missing_top_level_key": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.pop("rust_eval_elapsed_us")
    ),
    "conflicting_unavailable_with_payload": _mutate_wave52_section(
        _W59_PHANTOM_REGIME, lambda s: s.update({"available": False})
    ),
}


def test_wave59_31st_burnable_collateral_regime_e2e_api_routes(tmp_path: Path) -> None:
    """E2E: 31st artifact serves identically across summary/engines/reth-burn (6/6 HTTP 200)."""
    burnable_samples = _sample_wave59_burnable_collateral_regime_cli_artifacts()
    regime_samples = _sample_wave58_live_deposit_regime_cli_artifacts()

    regime_path = tmp_path / "live_deposit_regime_30.json"
    regime_path.write_bytes(canonical_json(regime_samples["dual_2tx_live_calibrated"]))
    burnable_path = tmp_path / "burnable_collateral_regime_31.json"
    burnable_path.write_bytes(canonical_json(burnable_samples["saturn1_phantom_trap_live"]))

    # 1. Full Wave 59 bundle with 30th + 31st serves 6/6 HTTP 200 with exact parity.
    run_dir = tmp_path / "radar-w59-e2e-full"
    manifest = radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_dir,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_live_deposit_regime_json=regime_path,
        reth_burnable_collateral_regime_json=burnable_path,
    )
    assert (
        manifest["reth_burnable_collateral_regime_sha256"]
        == burnable_samples["saturn1_phantom_trap_live"]["report_sha256"]
    )

    with _radar_client(tmp_path, run_dir) as client:
        responses = {route: client.get(route) for route in RADAR_ROUTES}
        for route, resp in responses.items():
            assert resp.status_code == 200, route
        summary_j = responses["/api/v1/radar/summary"].json()
        engines_j = responses["/api/v1/radar/engines"].json()["engines"]
        reth_j = responses["/api/v1/radar/reth-burn"].json()

        key = "reth_burnable_collateral_regime"
        assert summary_j[key] == engines_j[key] == reth_j[key]
        sec = reth_j[key]
        assert sec["available"] is True
        assert sec["schema"] == BURNABLE_COLLATERAL_REGIME_SCHEMA
        assert sec["shadow_only"] is True
        assert sec["observation_only"] is True
        assert sec["rpc_cost_usd_micros"] == 0
        assert sec["execution_eligible"] is False
        assert sec["release_permitted"] is False
        assert sec["promotion_evaluated"] is False
        assert sec["counts_toward_direct_5bps_gate"] is False
        assert sec["resolved_deposit_pool_address"] == _W59_BURNABLE_SATURN1_DP
        assert sec["deposit_pool_upgraded_from_legacy"] is True
        assert sec["conservation_verified"] is True
        assert sec["phantom_liquidity_trap_detected"] is True
        assert sec["legacy_stale_address_phantom_detected"] is True
        assert sec["immediate_actionability"] == BURNABLE_COLLATERAL_ACT_UNPROFITABLE
        assert sec["dynamic_tick_gas_enabled"] is True
        assert sec["rust_eval_elapsed_us"] == 142

    # 2. Alternate variants serve 6/6 HTTP 200 with exact parity.
    for variant_name, expected_act in (
        ("dual_2tx_excess_unlocked", BURNABLE_COLLATERAL_ACT_DUAL_2TX),
        ("ekubo_single_legacy_not_upgraded", BURNABLE_COLLATERAL_ACT_SINGLE_EKUBO),
        ("zero_burnable_static_tick_gas", BURNABLE_COLLATERAL_ACT_ZERO),
    ):
        bp = tmp_path / f"burnable_collateral_regime_{variant_name}.json"
        bp.write_bytes(canonical_json(burnable_samples[variant_name]))
        out_var = tmp_path / f"radar-w59-e2e-{variant_name}"
        radar_cli.run_radar(
            mode="synthetic",
            out_dir=out_var,
            now_ms=NOW_MS,
            bench_iters=5,
            reth_burnable_collateral_regime_json=bp,
        )
        with _radar_client(tmp_path, out_var) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 200, (variant_name, route)
            summary_v = client.get("/api/v1/radar/summary").json()
            engines_v = client.get("/api/v1/radar/engines").json()["engines"]
            reth_v = client.get("/api/v1/radar/reth-burn").json()
            assert (
                summary_v["reth_burnable_collateral_regime"]
                == engines_v["reth_burnable_collateral_regime"]
                == reth_v["reth_burnable_collateral_regime"]
            )
            assert (
                reth_v["reth_burnable_collateral_regime"]["immediate_actionability"] == expected_act
            )

    # 3. Legacy Wave 58 bundle omitting 31st serves 6/6 HTTP 200 cleanly without 31st key.
    run_w58_legacy = tmp_path / "radar-w59-legacy-w58"
    radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_w58_legacy,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_live_deposit_regime_json=regime_path,
    )
    with _radar_client(tmp_path, run_w58_legacy) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200, route
        reth_leg = client.get("/api/v1/radar/reth-burn").json()
        assert "reth_live_deposit_regime" in reth_leg
        assert "reth_burnable_collateral_regime" not in reth_leg

    # 4. Explicit unavailable sentinel section serves 6/6 HTTP 200 cleanly.
    unavail_report = _v2_report()
    unavail_report["reth_burnable_collateral_regime"] = {
        "available": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    unavail_dir, _ = _write_radar_bundle(tmp_path / "radar-w59-unavail", unavail_report)
    with _radar_client(tmp_path, unavail_dir) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200, route
        reth_unavail = client.get("/api/v1/radar/reth-burn").json()
        assert reth_unavail["reth_burnable_collateral_regime"]["available"] is False
        assert reth_unavail["reth_burnable_collateral_regime"]["report_sha256"] is None


@pytest.mark.parametrize("case", sorted(WAVE59_BURNABLE_COLLATERAL_REGIME_CORRUPT_CASES))
def test_wave59_burnable_collateral_regime_corrupt_sections_fail_closed_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    """Manifest-resealed semantic tampers on 31st MUST return HTTP 503 across all 6 routes."""
    assert len(WAVE59_BURNABLE_COLLATERAL_REGIME_CORRUPT_CASES) >= 35
    corrupt_sec = WAVE59_BURNABLE_COLLATERAL_REGIME_CORRUPT_CASES[case]
    report = _v2_report()
    report["reth_burnable_collateral_regime"] = corrupt_sec
    manifest_overrides: dict[str, Any] = {}
    if isinstance(corrupt_sec.get("report_sha256"), str):
        manifest_overrides["reth_burnable_collateral_regime_sha256"] = corrupt_sec["report_sha256"]
    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w59-burnable-{case}",
        report,
        manifest_overrides=manifest_overrides,
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503, (case, route)
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def test_wave59_raw_and_manifest_digest_tamper_fail_closed_all_six_routes(
    tmp_path: Path,
) -> None:
    """Raw un-resealed tampers & manifest digest mismatches on 31st fail closed 6/6."""
    report = _v2_report()
    report["reth_burnable_collateral_regime"] = copy.deepcopy(_W59_PHANTOM_REGIME)
    base_manifest = {
        "reth_burnable_collateral_regime_sha256": _W59_PHANTOM_REGIME["report_sha256"],
    }

    # 1. Raw un-resealed tamper on phantom_liquidity_trap_detected.
    run_raw_trap, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w59-raw-trap",
        report,
        manifest_overrides=base_manifest,
    )
    raw_bytes = (run_raw_trap / "radar_report.json").read_bytes()
    tampered_trap = raw_bytes.replace(
        b'"phantom_liquidity_trap_detected":true',
        b'"phantom_liquidity_trap_detected":false',
        1,
    )
    assert tampered_trap != raw_bytes
    (run_raw_trap / "radar_report.json").write_bytes(tampered_trap)
    with _radar_client(tmp_path, run_raw_trap) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    # 2. Raw un-resealed tamper on reth_total_collateral_wei.
    run_raw_coll, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w59-raw-coll",
        report,
        manifest_overrides=base_manifest,
    )
    raw_coll_bytes = (run_raw_coll / "radar_report.json").read_bytes()
    coll_str = f'"reth_total_collateral_wei":"{_W59_BURNABLE_RETH_ETH_WEI}"'.encode()
    tampered_coll = raw_coll_bytes.replace(
        coll_str,
        f'"reth_total_collateral_wei":"{_W59_BURNABLE_RETH_ETH_WEI + 1}"'.encode(),
        1,
    )
    assert tampered_coll != raw_coll_bytes
    (run_raw_coll / "radar_report.json").write_bytes(tampered_coll)
    with _radar_client(tmp_path, run_raw_coll) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    # 3. Manifest digest mismatch for 31st (even with valid radar_report_sha256).
    run_mm, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w59-mm",
        report,
        manifest_overrides={"reth_burnable_collateral_regime_sha256": "0" * 64},
    )
    with _radar_client(tmp_path, run_mm) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}

    # 4. Orphan manifest digest when section is absent from radar_report.json.
    run_orphan, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w59-orphan",
        _v2_report(),
        manifest_overrides=base_manifest,
    )
    with _radar_client(tmp_path, run_orphan) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def test_wave59_28th_saturn_el_balance_watch_rocket_storage_audit_e2e_and_tamper(
    tmp_path: Path,
) -> None:
    """E2E: 28th RocketStorage burnable audit returns 6/6 200 and 503 on tamper."""
    exit_report, _, watcher_t1 = _build_w56_el_baseline_and_cl(tmp_path, tag="w59_el_audit")
    dp_bal = 24_336_320_333_442_741_935
    resolved_dp = "0xce15294273cfb9d9b628f4d61636623decdf4fdc"
    snap = _make_w56_el_snapshot(
        exit_report,
        block_offset=120,
        ts_offset=1_440,
        deposit_pool_balance_wei=dp_bal,
        reth_exchange_rate_wad=_W56_EL_BASE_RATE_WAD + 2 * 10**12,
        include_parent_hash=False,
    )
    snap["deposit_pool_excess_wei"] = "0"
    audit = build_burnable_collateral_audit(
        resolved_deposit_pool_address=resolved_dp,
        deposit_pool_balance_wei=dp_bal,
        deposit_pool_excess_balance_wei=0,
        reth_contract_eth_balance_wei=1,
        reth_total_collateral_wei=1,
        deposit_pool_surge_detected=True,
        deposit_pool_surge_threshold_wei=5 * _W56_EL_ETH,
        deposit_pool_node_balance_wei=2_808 * _W56_EL_ETH,
        legacy_deposit_pool_excess_balance_wei=dp_bal,
    )

    enriched = build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=snap,
        optional_unlock_watcher=watcher_t1,
        burnable_collateral_audit=audit,
    )
    assert verify_saturn_el_balance_watch_report(enriched) is True
    el_path = tmp_path / "saturn_el_watch_28_audit.json"
    el_path.write_bytes(canonical_json(enriched))

    run_dir = tmp_path / "radar-w59-el-audit-e2e"
    manifest = radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_dir,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_saturn_el_balance_watch_json=el_path,
    )
    assert manifest["reth_saturn_el_balance_watch_sha256"] == enriched["report_sha256"]

    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 200, route
        reth_j = client.get("/api/v1/radar/reth-burn").json()
        sec = reth_j["reth_saturn_el_balance_watch"]
        assert sec["provenance"]["deposit_pool_address"] == resolved_dp
        assert sec["burnable_collateral_audit"]["deposit_pool_surge_is_queue_locked"] is True

    # Resealed conservation tamper inside burnable_collateral_audit must fail closed 6/6 HTTP 503.
    bad_dir = tmp_path / "radar-w59-el-audit-bad"
    bad_report = json.loads((run_dir / "radar_report.json").read_text())
    bad_report["reth_saturn_el_balance_watch"]["burnable_collateral_audit"][
        "reth_total_collateral_wei"
    ] = "999"
    bad_dir.mkdir(parents=True, exist_ok=True)
    raw_bad = canonical_json(bad_report)
    (bad_dir / "radar_report.json").write_bytes(raw_bad)
    bad_manifest = json.loads((run_dir / "evidence_manifest.json").read_text())
    bad_manifest["radar_report_sha256"] = sha256_hex(raw_bad)
    (bad_dir / "evidence_manifest.json").write_bytes(canonical_json(bad_manifest))
    with _radar_client(tmp_path, bad_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503, route
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


_W60_RESOLVED_DP = "0xce15294273cfb9d9b628f4d61636623decdf4fdc"
_W60_LEGACY_DP = BURNABLE_COLLATERAL_LEGACY_DP
_W60_QUEUE_LOCKED_DP_BAL = 24_336_320_333_442_741_935
_W60_SURGE_THRESH = 5 * _W56_EL_ETH


def _valid_reth_saturn_el_balance_watch_with_audit(
    *,
    scenario: str = "queue_locked_1wei",
) -> dict[str, Any]:
    """Build a verified 28th Saturn EL watch radar section carrying burnable_collateral_audit."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        exit_report, _, watcher_t1 = _build_w56_el_baseline_and_cl(
            tmp_dir, tag=f"w60_el_audit_{scenario}"
        )
        if scenario == "queue_locked_1wei":
            dp_bal = _W60_QUEUE_LOCKED_DP_BAL
            dp_excess = 0
            reth_eth = 1
            dp_node: int | None = 2_808 * _W56_EL_ETH
            legacy_excess: int | None = dp_bal
        elif scenario == "sub_micro_eth_730gwei":
            dp_bal = _W60_QUEUE_LOCKED_DP_BAL
            dp_excess = 0
            reth_eth = 730_182_629_195
            dp_node = None
            legacy_excess = None
        elif scenario == "real_burnable_surge":
            dp_bal = 12 * _W56_EL_ETH
            dp_excess = 10 * _W56_EL_ETH
            reth_eth = 2 * _W56_EL_ETH
            dp_node = 2 * _W56_EL_ETH
            legacy_excess = 10 * _W56_EL_ETH
        else:
            raise ValueError(f"unknown scenario: {scenario!r}")

        snap = _make_w56_el_snapshot(
            exit_report,
            block_offset=120,
            ts_offset=1_440,
            deposit_pool_balance_wei=dp_bal,
            reth_exchange_rate_wad=_W56_EL_BASE_RATE_WAD + 2 * 10**12,
            include_parent_hash=False,
        )
        snap["deposit_pool_excess_wei"] = str(dp_excess)
        audit = build_burnable_collateral_audit(
            resolved_deposit_pool_address=_W60_RESOLVED_DP,
            deposit_pool_balance_wei=dp_bal,
            deposit_pool_excess_balance_wei=dp_excess,
            reth_contract_eth_balance_wei=reth_eth,
            reth_total_collateral_wei=reth_eth + dp_excess,
            deposit_pool_surge_detected=True,
            deposit_pool_surge_threshold_wei=_W60_SURGE_THRESH,
            deposit_pool_node_balance_wei=dp_node,
            legacy_deposit_pool_excess_balance_wei=legacy_excess,
        )
        enriched = build_saturn_el_balance_watch_report(
            baseline_exit_unlocks=exit_report,
            current_el_snapshot=snap,
            optional_unlock_watcher=watcher_t1,
            burnable_collateral_audit=audit,
        )
        assert verify_saturn_el_balance_watch_report(enriched) is True
        el_path = tmp_dir / f"saturn_el_watch_w60_{scenario}.json"
        el_path.write_bytes(canonical_json(enriched))
        return radar_cli._ingest_reth_saturn_el_balance_watch(el_path)


def test_wave60_validate_burnable_collateral_audit_dict_valid_cases() -> None:
    """Defense-in-depth audit validator accepts queue-locked 1 wei, sub-micro, surge, legacy."""
    # 1. Queue-locked 1 wei case (Saturn-1 mainnet block 26,758,015 profile).
    audit_1wei = build_burnable_collateral_audit(
        resolved_deposit_pool_address=_W60_RESOLVED_DP,
        deposit_pool_balance_wei=_W60_QUEUE_LOCKED_DP_BAL,
        deposit_pool_excess_balance_wei=0,
        reth_contract_eth_balance_wei=1,
        reth_total_collateral_wei=1,
        deposit_pool_surge_detected=True,
        deposit_pool_surge_threshold_wei=_W60_SURGE_THRESH,
        deposit_pool_node_balance_wei=2_808 * _W56_EL_ETH,
        legacy_deposit_pool_excess_balance_wei=_W60_QUEUE_LOCKED_DP_BAL,
    )
    assert audit_1wei["deposit_pool_surge_is_queue_locked"] is True
    assert audit_1wei["immediate_burnable_surge_detected"] is False
    assert audit_1wei["legacy_stale_address_phantom_detected"] is True
    _validate_burnable_collateral_audit_dict(
        audit_1wei,
        expected_dp_balance_wei=_W60_QUEUE_LOCKED_DP_BAL,
        expected_surge_detected=True,
        expected_surge_threshold_wei=_W60_SURGE_THRESH,
        expected_resolved_dp_address=_W60_RESOLVED_DP,
        label="reth_saturn_el_balance_watch",
    )
    _validate_burnable_collateral_audit_dict(
        audit_1wei,
        expected_dp_balance_wei=_W60_QUEUE_LOCKED_DP_BAL,
        expected_surge_detected=True,
        expected_surge_threshold_wei=_W60_SURGE_THRESH,
        expected_resolved_dp_address=None,
        label="reth_saturn_joint_watch",
    )

    # 2. Real burnable surge case (immediately burnable >= surge threshold).
    audit_real_surge = build_burnable_collateral_audit(
        resolved_deposit_pool_address=_W60_RESOLVED_DP,
        deposit_pool_balance_wei=12 * _W56_EL_ETH,
        deposit_pool_excess_balance_wei=10 * _W56_EL_ETH,
        reth_contract_eth_balance_wei=2 * _W56_EL_ETH,
        reth_total_collateral_wei=12 * _W56_EL_ETH,
        deposit_pool_surge_detected=True,
        deposit_pool_surge_threshold_wei=_W60_SURGE_THRESH,
        deposit_pool_node_balance_wei=2 * _W56_EL_ETH,
        legacy_deposit_pool_excess_balance_wei=10 * _W56_EL_ETH,
    )
    assert audit_real_surge["deposit_pool_surge_is_queue_locked"] is False
    assert audit_real_surge["immediate_burnable_surge_detected"] is True
    assert audit_real_surge["legacy_stale_address_phantom_detected"] is False
    _validate_burnable_collateral_audit_dict(
        audit_real_surge,
        expected_dp_balance_wei=12 * _W56_EL_ETH,
        expected_surge_detected=True,
        expected_surge_threshold_wei=_W60_SURGE_THRESH,
        expected_resolved_dp_address=_W60_RESOLVED_DP,
        label="reth_saturn_el_balance_watch",
    )

    # 3. Non-upgraded legacy DepositPool with null optional fields.
    audit_legacy = build_burnable_collateral_audit(
        resolved_deposit_pool_address=_W60_LEGACY_DP,
        deposit_pool_balance_wei=3 * _W56_EL_ETH,
        deposit_pool_excess_balance_wei=1 * _W56_EL_ETH,
        reth_contract_eth_balance_wei=730_182_629_195,
        reth_total_collateral_wei=1 * _W56_EL_ETH + 730_182_629_195,
        deposit_pool_surge_detected=False,
        deposit_pool_surge_threshold_wei=_W60_SURGE_THRESH,
        deposit_pool_node_balance_wei=None,
        legacy_deposit_pool_excess_balance_wei=None,
    )
    assert audit_legacy["deposit_pool_upgraded_from_legacy"] is False
    assert audit_legacy["deposit_pool_surge_is_queue_locked"] is False
    assert audit_legacy["immediate_burnable_surge_detected"] is False
    _validate_burnable_collateral_audit_dict(
        audit_legacy,
        expected_dp_balance_wei=3 * _W56_EL_ETH,
        expected_surge_detected=False,
        expected_surge_threshold_wei=_W60_SURGE_THRESH,
        expected_resolved_dp_address=_W60_LEGACY_DP,
        label="reth_saturn_joint_watch",
    )


def _base_w60_queue_locked_audit() -> dict[str, Any]:
    return build_burnable_collateral_audit(
        resolved_deposit_pool_address=_W60_RESOLVED_DP,
        deposit_pool_balance_wei=_W60_QUEUE_LOCKED_DP_BAL,
        deposit_pool_excess_balance_wei=0,
        reth_contract_eth_balance_wei=1,
        reth_total_collateral_wei=1,
        deposit_pool_surge_detected=True,
        deposit_pool_surge_threshold_wei=_W60_SURGE_THRESH,
        deposit_pool_node_balance_wei=2_808 * _W56_EL_ETH,
        legacy_deposit_pool_excess_balance_wei=_W60_QUEUE_LOCKED_DP_BAL,
    )


_W60_AUDIT_TAMPER_CASES: dict[str, tuple[Callable[[dict[str, Any]], None], str | None]] = {
    "conservation_break_total_collateral": (
        lambda a: a.update({"reth_total_collateral_wei": "2", "immediately_burnable_eth_wei": "2"}),
        _W60_RESOLVED_DP,
    ),
    "conservation_break_immediately_burnable": (
        lambda a: a.update({"immediately_burnable_eth_wei": "2"}),
        _W60_RESOLVED_DP,
    ),
    "conservation_break_queue_locked": (
        lambda a: a.update({"queue_locked_deposit_pool_wei": str(_W60_QUEUE_LOCKED_DP_BAL - 1)}),
        _W60_RESOLVED_DP,
    ),
    "conservation_verified_false": (
        lambda a: a.update({"conservation_verified": False}),
        _W60_RESOLVED_DP,
    ),
    "excess_exceeds_dp_balance": (
        lambda a: a.update(
            {
                "deposit_pool_excess_balance_wei": str(_W60_QUEUE_LOCKED_DP_BAL + 1),
                "queue_locked_deposit_pool_wei": "0",
            }
        ),
        _W60_RESOLVED_DP,
    ),
    "dp_balance_disagrees_with_expected": (
        lambda a: a.update(
            {
                "deposit_pool_balance_wei": str(_W60_QUEUE_LOCKED_DP_BAL - 1),
                "queue_locked_deposit_pool_wei": str(_W60_QUEUE_LOCKED_DP_BAL - 1),
            }
        ),
        _W60_RESOLVED_DP,
    ),
    "queue_lock_bool_flip": (
        lambda a: a.update({"deposit_pool_surge_is_queue_locked": False}),
        _W60_RESOLVED_DP,
    ),
    "immediate_burnable_surge_flag_flip": (
        lambda a: a.update({"immediate_burnable_surge_detected": True}),
        _W60_RESOLVED_DP,
    ),
    "resolved_address_mismatch_provenance": (
        lambda _a: None,
        "0x1111111111111111111111111111111111111111",
    ),
    "resolved_address_zero": (
        lambda a: a.update({"resolved_deposit_pool_address": BURNABLE_COLLATERAL_ZERO_ADDRESS}),
        None,
    ),
    "resolved_address_non_canonical_uppercase": (
        lambda a: a.update({"resolved_deposit_pool_address": _W60_RESOLVED_DP.upper()}),
        None,
    ),
    "rocket_storage_address_mismatch": (
        lambda a: a.update(
            {"rocket_storage_address": "0x2222222222222222222222222222222222222222"}
        ),
        _W60_RESOLVED_DP,
    ),
    "rocket_deposit_pool_key_mismatch": (
        lambda a: a.update({"rocket_deposit_pool_key_bytes32": "0x" + "1" * 64}),
        _W60_RESOLVED_DP,
    ),
    "upgraded_from_legacy_bool_flip": (
        lambda a: a.update({"deposit_pool_upgraded_from_legacy": False}),
        _W60_RESOLVED_DP,
    ),
    "legacy_phantom_math_break": (
        lambda a: a.update({"legacy_excess_phantom_wei": str(_W60_QUEUE_LOCKED_DP_BAL - 1)}),
        _W60_RESOLVED_DP,
    ),
    "legacy_stale_phantom_flag_flip": (
        lambda a: a.update({"legacy_stale_address_phantom_detected": False}),
        _W60_RESOLVED_DP,
    ),
    "legacy_phantom_null_when_excess_present": (
        lambda a: a.update({"legacy_excess_phantom_wei": None}),
        _W60_RESOLVED_DP,
    ),
    "float_value_injected": (
        lambda a: a.update({"deposit_pool_balance_wei": 1.5}),
        _W60_RESOLVED_DP,
    ),
    "extra_key_injected": (
        lambda a: a.update({"unexpected_key": "1"}),
        _W60_RESOLVED_DP,
    ),
    "missing_key": (
        lambda a: a.pop("conservation_verified", None),
        _W60_RESOLVED_DP,
    ),
    "leading_zero_uint_str": (
        lambda a: a.update({"reth_contract_eth_balance_wei": "01"}),
        _W60_RESOLVED_DP,
    ),
    "uint256_overflow": (
        lambda a: a.update({"deposit_pool_node_balance_wei": str(1 << 256)}),
        _W60_RESOLVED_DP,
    ),
}


@pytest.mark.parametrize("case", sorted(_W60_AUDIT_TAMPER_CASES))
def test_wave60_validate_burnable_collateral_audit_dict_tamper_rejections(case: str) -> None:
    """Every tamper vector on the 19-key burnable_collateral_audit fails closed with ValueError."""
    mutate_fn, expected_resolved = _W60_AUDIT_TAMPER_CASES[case]
    audit = _base_w60_queue_locked_audit()
    mutate_fn(audit)
    with pytest.raises(ValueError):
        _validate_burnable_collateral_audit_dict(
            audit,
            expected_dp_balance_wei=_W60_QUEUE_LOCKED_DP_BAL,
            expected_surge_detected=True,
            expected_surge_threshold_wei=_W60_SURGE_THRESH,
            expected_resolved_dp_address=expected_resolved,
            label="reth_saturn_joint_watch",
        )


def test_wave60_build_reth_saturn_joint_watch_accepts_and_validates_audit_defense_in_depth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """29th joint watch builder accepts exact 25-key audit schema & enforces defense-in-depth."""
    assert (
        _SATURN_JOINT_WATCH_SECTION_KEYS | frozenset({"burnable_collateral_audit"})
    ) == _SATURN_JOINT_WATCH_SECTION_KEYS_WITH_AUDIT

    # Unavailable sections must reject a smuggled non-null burnable_collateral_audit.
    empty_el = {
        **routers_radar._empty_reth_saturn_el_balance_watch(),
        "burnable_collateral_audit": _base_w60_queue_locked_audit(),
    }
    with pytest.raises(ValueError, match="conflicting reth_saturn_el_balance_watch"):
        _build_reth_saturn_el_balance_watch(empty_el)

    empty_jw = {
        **routers_radar._empty_reth_saturn_joint_watch(),
        "burnable_collateral_audit": _base_w60_queue_locked_audit(),
    }
    with pytest.raises(ValueError, match="conflicting reth_saturn_joint_watch"):
        _build_reth_saturn_joint_watch(empty_jw)

    # Simulate Track 1 enriched 29th joint watch (dp_bal = 6 ETH, surge_thresh = 5 ETH, surge=True).
    base_jw = _valid_reth_saturn_joint_watch(variant="live_dp_surge_t2")
    jw_dp_bal = int(str(base_jw["el_snapshot"]["deposit_pool_balance_wei"]), 10)
    jw_surge_thresh = int(str(base_jw["parameters"]["el_deposit_pool_surge_threshold_wei"]), 10)
    valid_audit = build_burnable_collateral_audit(
        resolved_deposit_pool_address=_W60_RESOLVED_DP,
        deposit_pool_balance_wei=jw_dp_bal,
        deposit_pool_excess_balance_wei=0,
        reth_contract_eth_balance_wei=1,
        reth_total_collateral_wei=1,
        deposit_pool_surge_detected=True,
        deposit_pool_surge_threshold_wei=jw_surge_thresh,
        deposit_pool_node_balance_wei=2_808 * _W56_EL_ETH,
        legacy_deposit_pool_excess_balance_wei=jw_dp_bal,
    )
    enriched_jw = {**copy.deepcopy(base_jw), "burnable_collateral_audit": valid_audit}

    # Simulate Track 1 verify_saturn_joint_watch_report accepting the enriched schema.
    monkeypatch.setattr(routers_radar, "verify_saturn_joint_watch_report", lambda _doc: True)

    built = _build_reth_saturn_joint_watch(enriched_jw)
    assert built["available"] is True
    assert built["burnable_collateral_audit"] == valid_audit
    assert built["burnable_collateral_audit"]["deposit_pool_surge_is_queue_locked"] is True

    # Defense-in-depth rejects tampered audit even when verify_saturn_joint_watch_report passes.
    for tamper_fn in (
        lambda a: a.update({"reth_total_collateral_wei": "999"}),
        lambda a: a.update({"deposit_pool_surge_is_queue_locked": False}),
        lambda a: a.update({"immediate_burnable_surge_detected": True}),
        lambda a: a.update({"legacy_excess_phantom_wei": "0"}),
        lambda a: a.update({"deposit_pool_balance_wei": 1.25}),
    ):
        tampered = copy.deepcopy(enriched_jw)
        tamper_fn(tampered["burnable_collateral_audit"])
        with pytest.raises(ValueError):
            _build_reth_saturn_joint_watch(tampered)


_W61_FLOOR_01_RETH_WEI = 100_000_000_000_000_000  # 0.1 rETH


def _valid_reth_live_deposit_regime_with_floor(
    *,
    variant: str = "dual_2tx_live_calibrated",
    min_dual_leg_reth_wei: int = _W61_FLOOR_01_RETH_WEI,
) -> dict[str, Any]:
    """Build genuine Wave 61 30th section with optional min_dual_leg_reth_wei floor."""
    split_probe = _make_w58_regime_cl_probe(ekubo_liquidity=6_000 * LIVE_DEPOSIT_REGIME_WAD)
    base_probe = _make_w58_regime_cl_probe()
    base_pools = _make_w58_regime_wsteth_pools(multi_v4=True)
    drill = _make_w58_regime_osaka_drill()

    if variant == "dual_2tx_live_calibrated":
        report = analyze_live_deposit_regime(
            split_probe,
            base_pools,
            live_deposit_pool_wei=72 * LIVE_DEPOSIT_REGIME_WAD,
            osaka_whale_drill=drill,
            ekubo_per_crossed_tick_gas=_W58_REGIME_CALIBRATED_TICK_GAS,
            wsteth_per_crossed_tick_gas=_W58_REGIME_CALIBRATED_TICK_GAS,
            min_dual_leg_reth_wei=min_dual_leg_reth_wei,
            allow_python_fallback=True,
            capture_mode=LIVE_DEPOSIT_REGIME_CAPTURE_LIVE,
            capture_requests_used=4,
            capture_rpc_url_redacted="https://ethereum-rpc.publicnode.com",
            deposit_pool_source_override=LIVE_DEPOSIT_REGIME_DP_SRC_LIVE,
            perf_counter_ns=_w58_fixed_perf_counter(125),
        )
    elif variant == "zero_deposit_pool":
        report = analyze_live_deposit_regime(
            base_probe,
            base_pools,
            live_deposit_pool_wei=0,
            ekubo_per_crossed_tick_gas=0,
            wsteth_per_crossed_tick_gas=0,
            min_dual_leg_reth_wei=min_dual_leg_reth_wei,
            allow_python_fallback=True,
            perf_counter_ns=_w58_fixed_perf_counter(75),
        )
    else:
        raise ValueError(f"unsupported variant: {variant}")

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "live_deposit_regime_w61.json"
        path.write_bytes(canonical_json(report))
        return radar_cli._ingest_reth_live_deposit_regime(path)


def _valid_reth_burnable_collateral_regime_with_floor(
    *,
    variant: str = "dual_2tx_excess_unlocked",
    min_dual_leg_reth_wei: int = _W61_FLOOR_01_RETH_WEI,
) -> dict[str, Any]:
    """Build genuine Wave 61 31st section with optional min_dual_leg_reth_wei floor."""
    split_probe = _make_w59_burnable_cl_probe(ekubo_liquidity=6_000 * LIVE_DEPOSIT_REGIME_WAD)
    deep_probe = _make_w59_burnable_cl_probe(ekubo_liquidity=60_000 * LIVE_DEPOSIT_REGIME_WAD)
    base_pools = _make_w59_burnable_wsteth_pools(multi_v4=True)
    drill = _make_w59_burnable_osaka_drill()

    if variant == "dual_2tx_excess_unlocked":
        report = analyze_burnable_collateral_regime(
            split_probe,
            base_pools,
            collateral_snapshot=_make_w59_burnable_snapshot(
                resolved_dp=_W59_BURNABLE_SATURN1_DP,
                reth_eth_wei=2 * LIVE_DEPOSIT_REGIME_WAD,
                dp_balance_wei=70 * LIVE_DEPOSIT_REGIME_WAD,
                dp_excess_wei=70 * LIVE_DEPOSIT_REGIME_WAD,
                dp_node_balance_wei=0,
                legacy_excess_wei=None,
            ),
            osaka_whale_drill=drill,
            ekubo_per_crossed_tick_gas=_W59_BURNABLE_CALIBRATED_TICK_GAS,
            wsteth_per_crossed_tick_gas=_W59_BURNABLE_CALIBRATED_TICK_GAS,
            min_dual_leg_reth_wei=min_dual_leg_reth_wei,
            allow_python_fallback=True,
            capture_mode=BURNABLE_COLLATERAL_CAPTURE_OFFLINE,
            capture_requests_used=0,
            perf_counter_ns=_w59_fixed_perf_counter(118),
        )
    elif variant == "saturn1_phantom_trap_live":
        report = analyze_burnable_collateral_regime(
            split_probe,
            base_pools,
            collateral_snapshot=_make_w59_burnable_snapshot(),
            osaka_whale_drill=drill,
            ekubo_per_crossed_tick_gas=_W59_BURNABLE_CALIBRATED_TICK_GAS,
            wsteth_per_crossed_tick_gas=_W59_BURNABLE_CALIBRATED_TICK_GAS,
            min_dual_leg_reth_wei=min_dual_leg_reth_wei,
            allow_python_fallback=True,
            capture_mode=BURNABLE_COLLATERAL_CAPTURE_LIVE,
            capture_requests_used=10,
            capture_rpc_url_redacted="https://ethereum-rpc.publicnode.com",
            collateral_source_override=BURNABLE_COLLATERAL_SRC_LIVE,
            perf_counter_ns=_w59_fixed_perf_counter(142),
        )
    elif variant == "naive_dual_2tx_phantom_trap":
        report = analyze_burnable_collateral_regime(
            split_probe,
            base_pools,
            collateral_snapshot=_make_w59_burnable_snapshot(
                resolved_dp=_W59_BURNABLE_SATURN1_DP,
                reth_eth_wei=1 * LIVE_DEPOSIT_REGIME_WAD,
                dp_balance_wei=70 * LIVE_DEPOSIT_REGIME_WAD,
                dp_excess_wei=0,
                dp_node_balance_wei=70 * LIVE_DEPOSIT_REGIME_WAD,
                legacy_excess_wei=None,
            ),
            osaka_whale_drill=drill,
            ekubo_per_crossed_tick_gas=_W59_BURNABLE_CALIBRATED_TICK_GAS,
            wsteth_per_crossed_tick_gas=_W59_BURNABLE_CALIBRATED_TICK_GAS,
            min_dual_leg_reth_wei=min_dual_leg_reth_wei,
            allow_python_fallback=True,
            capture_mode=BURNABLE_COLLATERAL_CAPTURE_OFFLINE,
            capture_requests_used=0,
            perf_counter_ns=_w59_fixed_perf_counter(119),
        )
    elif variant == "ekubo_single_legacy_not_upgraded":
        report = analyze_burnable_collateral_regime(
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
            min_dual_leg_reth_wei=min_dual_leg_reth_wei,
            allow_python_fallback=True,
            perf_counter_ns=_w59_fixed_perf_counter(95),
        )
    else:
        raise ValueError(f"unsupported variant: {variant}")

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "burnable_collateral_regime_w61.json"
        path.write_bytes(canonical_json(report))
        return radar_cli._ingest_reth_burnable_collateral_regime(path)


_W61_LIVE_01_REGIME = _valid_reth_live_deposit_regime_with_floor(
    variant="dual_2tx_live_calibrated", min_dual_leg_reth_wei=_W61_FLOOR_01_RETH_WEI
)
_W61_BURNABLE_DUAL_01_REGIME = _valid_reth_burnable_collateral_regime_with_floor(
    variant="dual_2tx_excess_unlocked", min_dual_leg_reth_wei=_W61_FLOOR_01_RETH_WEI
)
_W61_BURNABLE_NAIVE_DUAL_01_REGIME = _valid_reth_burnable_collateral_regime_with_floor(
    variant="naive_dual_2tx_phantom_trap", min_dual_leg_reth_wei=_W61_FLOOR_01_RETH_WEI
)


def _w61_min_dual_leg_corrupt_cases(
    base_sec: dict[str, Any],
    *,
    include_naive_dual_tamper: bool = False,
) -> dict[str, dict[str, Any]]:
    max_burn = int(str(base_sec["max_burnable_reth_wei"]), 10)
    too_high_for_live_dual = str(max_burn // 2 + 1)
    assert int(too_high_for_live_dual, 10) <= MAX_MIN_DUAL_LEG_RETH_WEI

    cases: dict[str, dict[str, Any]] = {
        "zero_str": _mutate_wave52_section(
            base_sec, lambda s: s.update({"min_dual_leg_reth_wei": "0"})
        ),
        "negative_str": _mutate_wave52_section(
            base_sec, lambda s: s.update({"min_dual_leg_reth_wei": "-1"})
        ),
        "leading_zero_str": _mutate_wave52_section(
            base_sec, lambda s: s.update({"min_dual_leg_reth_wei": "0100000000000000000"})
        ),
        "empty_str": _mutate_wave52_section(
            base_sec, lambda s: s.update({"min_dual_leg_reth_wei": ""})
        ),
        "decimal_str": _mutate_wave52_section(
            base_sec, lambda s: s.update({"min_dual_leg_reth_wei": "0.1"})
        ),
        "int_not_str": _mutate_wave52_section(
            base_sec, lambda s: s.update({"min_dual_leg_reth_wei": _W61_FLOOR_01_RETH_WEI})
        ),
        "float_not_str": _mutate_wave52_section(
            base_sec, lambda s: s.update({"min_dual_leg_reth_wei": 0.1})
        ),
        "bool_not_str": _mutate_wave52_section(
            base_sec, lambda s: s.update({"min_dual_leg_reth_wei": True})
        ),
        "null_when_available": _mutate_wave52_section(
            base_sec, lambda s: s.update({"min_dual_leg_reth_wei": None})
        ),
        "exceeds_100_reth_max": _mutate_wave52_section(
            base_sec,
            lambda s: s.update({"min_dual_leg_reth_wei": str(MAX_MIN_DUAL_LEG_RETH_WEI + 1)}),
        ),
        "semantic_live_dual_2tx_below_2x_floor": _mutate_wave52_section(
            base_sec, lambda s: s.update({"min_dual_leg_reth_wei": too_high_for_live_dual})
        ),
        "extra_key_with_min_dual_leg": _mutate_wave52_section(
            base_sec, lambda s: s.update({"unexpected": "1"})
        ),
        "available_false_non_null_min_dual_leg": {
            "available": False,
            "min_dual_leg_reth_wei": str(_W61_FLOOR_01_RETH_WEI),
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        },
    }
    if include_naive_dual_tamper:
        naive_base = _W61_BURNABLE_NAIVE_DUAL_01_REGIME
        assert naive_base["live_winner"] != "dual_deep_sequential_2tx"
        assert naive_base["naive_deposit_pool_winner"] == "dual_deep_sequential_2tx"
        naive_max_burn = (
            int(str(naive_base["deposit_pool_balance_wei"]), 10) * LIVE_DEPOSIT_REGIME_WAD
        ) // int(str(naive_base["exchange_rate_wad"]), 10)
        too_high_for_naive_dual = str(naive_max_burn // 2 + 1)
        assert int(too_high_for_naive_dual, 10) <= MAX_MIN_DUAL_LEG_RETH_WEI
        cases["semantic_naive_dual_2tx_below_2x_floor"] = _mutate_wave52_section(
            naive_base, lambda s: s.update({"min_dual_leg_reth_wei": too_high_for_naive_dual})
        )
    return cases


WAVE61_30TH_MIN_DUAL_LEG_CORRUPT_CASES = _w61_min_dual_leg_corrupt_cases(_W61_LIVE_01_REGIME)
WAVE61_31ST_MIN_DUAL_LEG_CORRUPT_CASES = _w61_min_dual_leg_corrupt_cases(
    _W61_BURNABLE_DUAL_01_REGIME, include_naive_dual_tamper=True
)


def test_wave61_30th_and_31st_min_dual_leg_reth_wei_e2e_api_routes(tmp_path: Path) -> None:
    """Wave 61 serves optional min_dual_leg_reth_wei across all 6 routes with legacy compat."""
    assert MAX_MIN_DUAL_LEG_RETH_WEI == 100 * 10**18
    assert (
        _LIVE_DEPOSIT_REGIME_SECTION_KEYS | frozenset({"min_dual_leg_reth_wei"})
    ) == _LIVE_DEPOSIT_REGIME_SECTION_KEYS_WITH_MIN_DUAL_LEG
    assert (
        _BURNABLE_COLLATERAL_REGIME_SECTION_KEYS | frozenset({"min_dual_leg_reth_wei"})
    ) == _BURNABLE_COLLATERAL_REGIME_SECTION_KEYS_WITH_MIN_DUAL_LEG

    # 1. Both 30th and 31st WITH 0.1 rETH floor serve 6/6 HTTP 200 with exact cross-route parity.
    floor_report = _v2_report()
    floor_report["reth_live_deposit_regime"] = copy.deepcopy(_W61_LIVE_01_REGIME)
    floor_report["reth_burnable_collateral_regime"] = copy.deepcopy(_W61_BURNABLE_DUAL_01_REGIME)
    floor_dir, _ = _write_radar_bundle(
        tmp_path / "radar-w61-floor-01",
        floor_report,
        manifest_overrides={
            "reth_live_deposit_regime_sha256": _W61_LIVE_01_REGIME["report_sha256"],
            "reth_burnable_collateral_regime_sha256": _W61_BURNABLE_DUAL_01_REGIME["report_sha256"],
        },
    )
    with _radar_client(tmp_path, floor_dir) as client:
        resps = {route: client.get(route) for route in RADAR_ROUTES}
        for route, resp in resps.items():
            assert resp.status_code == 200, route
        summary_j = resps["/api/v1/radar/summary"].json()
        engines_j = resps["/api/v1/radar/engines"].json()["engines"]
        reth_j = resps["/api/v1/radar/reth-burn"].json()
        for key in ("reth_live_deposit_regime", "reth_burnable_collateral_regime"):
            assert summary_j[key] == engines_j[key] == reth_j[key]
            assert reth_j[key]["min_dual_leg_reth_wei"] == "100000000000000000"
            assert reth_j[key]["execution_eligible"] is False
            assert reth_j[key]["release_permitted"] is False
            assert reth_j[key]["promotion_evaluated"] is False
            assert reth_j[key]["counts_toward_direct_5bps_gate"] is False

    # 2. Legacy (omitted floor) omits min_dual_leg_reth_wei completely in normalized output.
    legacy_report = _v2_report()
    legacy_report["reth_live_deposit_regime"] = copy.deepcopy(_W58_BASE_REGIME)
    legacy_report["reth_burnable_collateral_regime"] = copy.deepcopy(_W59_DUAL_REGIME)
    legacy_dir, _ = _write_radar_bundle(
        tmp_path / "radar-w61-legacy-omitted",
        legacy_report,
        manifest_overrides={
            "reth_live_deposit_regime_sha256": _W58_BASE_REGIME["report_sha256"],
            "reth_burnable_collateral_regime_sha256": _W59_DUAL_REGIME["report_sha256"],
        },
    )
    with _radar_client(tmp_path, legacy_dir) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200, route
        reth_leg = client.get("/api/v1/radar/reth-burn").json()
        assert "min_dual_leg_reth_wei" not in reth_leg["reth_live_deposit_regime"]
        assert "min_dual_leg_reth_wei" not in reth_leg["reth_burnable_collateral_regime"]

    # 3. Exact boundary values: 1 wei and 100 rETH (MAX_MIN_DUAL_LEG_RETH_WEI) pass cleanly.
    for boundary_wei in (1, MAX_MIN_DUAL_LEG_RETH_WEI):
        sec_30 = _valid_reth_live_deposit_regime_with_floor(
            variant="zero_deposit_pool", min_dual_leg_reth_wei=boundary_wei
        )
        sec_31 = _valid_reth_burnable_collateral_regime_with_floor(
            variant="ekubo_single_legacy_not_upgraded", min_dual_leg_reth_wei=boundary_wei
        )
        built_30 = _build_reth_live_deposit_regime(sec_30)
        built_31 = _build_reth_burnable_collateral_regime(sec_31)
        assert built_30["min_dual_leg_reth_wei"] == str(boundary_wei)
        assert built_31["min_dual_leg_reth_wei"] == str(boundary_wei)

    # 4. Unavailable sentinel with null min_dual_leg_reth_wei normalizes cleanly without key.
    unavail_30 = _build_reth_live_deposit_regime(
        {
            "available": False,
            "min_dual_leg_reth_wei": None,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        }
    )
    unavail_31 = _build_reth_burnable_collateral_regime(
        {
            "available": False,
            "min_dual_leg_reth_wei": None,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        }
    )
    assert unavail_30["available"] is False and "min_dual_leg_reth_wei" not in unavail_30
    assert unavail_31["available"] is False and "min_dual_leg_reth_wei" not in unavail_31


@pytest.mark.parametrize("case", sorted(WAVE61_30TH_MIN_DUAL_LEG_CORRUPT_CASES))
def test_wave61_30th_min_dual_leg_corrupt_sections_fail_closed_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    """Every malformed or semantically tampered 30th min_dual_leg_reth_wei returns HTTP 503 6/6."""
    corrupt_sec = WAVE61_30TH_MIN_DUAL_LEG_CORRUPT_CASES[case]
    report = _v2_report()
    report["reth_live_deposit_regime"] = corrupt_sec
    manifest_overrides: dict[str, Any] = {}
    if isinstance(corrupt_sec.get("report_sha256"), str):
        manifest_overrides["reth_live_deposit_regime_sha256"] = corrupt_sec["report_sha256"]
    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w61-30th-{case}",
        report,
        manifest_overrides=manifest_overrides,
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503, (case, route)
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


@pytest.mark.parametrize("case", sorted(WAVE61_31ST_MIN_DUAL_LEG_CORRUPT_CASES))
def test_wave61_31st_min_dual_leg_corrupt_sections_fail_closed_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    """Every malformed or semantically tampered 31st min_dual_leg_reth_wei returns HTTP 503 6/6."""
    corrupt_sec = WAVE61_31ST_MIN_DUAL_LEG_CORRUPT_CASES[case]
    report = _v2_report()
    report["reth_burnable_collateral_regime"] = corrupt_sec
    manifest_overrides: dict[str, Any] = {}
    if isinstance(corrupt_sec.get("report_sha256"), str):
        manifest_overrides["reth_burnable_collateral_regime_sha256"] = corrupt_sec["report_sha256"]
    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w61-31st-{case}",
        report,
        manifest_overrides=manifest_overrides,
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503, (case, route)
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


# ---------------------------------------------------------------------------
# Wave 62: 32nd artifact (`reth_saturn_exit_settlement_forecast`, 41-key manifest)
# ---------------------------------------------------------------------------


def _sample_wave62_saturn_exit_settlement_forecast_cli_artifacts() -> dict[str, dict[str, Any]]:
    eth = 10**18
    with tempfile.TemporaryDirectory() as tmp:
        cal_rep, _ = _build_w62_exit_cl_artifacts(Path(tmp))

    snap_26759161 = copy.deepcopy(_make_w62_base_snapshot())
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
            "request_sha256": sha256_hex(b"w62-api-26759161-req-1"),
            "response_sha256": sha256_hex(b"w62-api-26759161-resp-1"),
        },
        {
            "id": 2,
            "stage": "multicall3_batch1_storage_and_megapools",
            "method": "eth_call",
            "status_code": 200,
            "request_sha256": sha256_hex(b"w62-api-26759161-req-2"),
            "response_sha256": sha256_hex(b"w62-api-26759161-resp-2"),
        },
        {
            "id": 3,
            "stage": "multicall3_batch2_resolved_settings",
            "method": "eth_call",
            "status_code": 200,
            "request_sha256": sha256_hex(b"w62-api-26759161-req-3"),
            "response_sha256": sha256_hex(b"w62-api-26759161-resp-3"),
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

    snap_zero_target = copy.deepcopy(snap_26759161)
    snap_zero_target["protocol_settings"]["target_collateral_rate_wad"] = "0"
    rpip71_full_sweep = build_saturn_exit_settlement_forecast_report(snapshot=snap_zero_target)

    snap_mixed_zero_exit = copy.deepcopy(snap_26759161)
    snap_mixed_zero_exit["megapools"] = {
        _W62_EXIT_MP_3FE4: snap_26759161["megapools"][_W62_EXIT_MP_3FE4],
        _W62_EXIT_MP_5061: {
            **snap_26759161["megapools"][_W62_EXIT_MP_5061],
            "exiting_validator_count": 0,
        },
    }
    mixed_zero_exit = build_saturn_exit_settlement_forecast_report(snapshot=snap_mixed_zero_exit)

    return {
        "block_26759161_live_queue_bypassed": block_26759161_live,
        "upgraded_v141_gloas_partial_sweep": upgraded_partial,
        "rpip71_zero_target_full_sweep": rpip71_full_sweep,
        "mixed_zero_exiting_megapool": mixed_zero_exit,
    }


_W62_EXIT_FORECAST_CLI_CACHE: dict[str, dict[str, Any]] = {}


def _valid_reth_saturn_exit_settlement_forecast(
    *,
    variant: str = "block_26759161_live_queue_bypassed",
) -> dict[str, Any]:
    if not _W62_EXIT_FORECAST_CLI_CACHE:
        _W62_EXIT_FORECAST_CLI_CACHE.update(
            _sample_wave62_saturn_exit_settlement_forecast_cli_artifacts()
        )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"saturn_exit_forecast_{variant}.json"
        path.write_bytes(canonical_json(_W62_EXIT_FORECAST_CLI_CACHE[variant]))
        return radar_cli._ingest_reth_saturn_exit_settlement_forecast(path)


_W62_LIVE_EXIT_FORECAST = _valid_reth_saturn_exit_settlement_forecast(
    variant="block_26759161_live_queue_bypassed"
)
_W62_UPGRADED_EXIT_FORECAST = _valid_reth_saturn_exit_settlement_forecast(
    variant="upgraded_v141_gloas_partial_sweep"
)

WAVE62_SATURN_EXIT_SETTLEMENT_FORECAST_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "missing_section_key": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.pop("abi_version")
    ),
    "extra_section_key": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"rogue": 1})
    ),
    "bad_schema": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"schema": "oasis.wrong.v1"})
    ),
    "bad_report_sha256": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"report_sha256": "not-a-sha256"})
    ),
    "bad_binding_sha256": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"forecast_binding_sha256": "ABCD" * 16})
    ),
    "bad_capture_mode": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"capture_mode": "mainnet_guess"})
    ),
    "live_el_requests_wrong": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"el_requests_used": 2})
    ),
    "offline_el_requests_nonzero": _mutate_wave52_section(
        _W62_UPGRADED_EXIT_FORECAST, lambda s: s.update({"el_requests_used": 3})
    ),
    "zero_block_number": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"block_number": 0})
    ),
    "zero_block_hash": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"block_hash": "0x" + "0" * 64})
    ),
    "bad_abi_version": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"abi_version": "v1.3_legacy"})
    ),
    "unlock_execution_eligible": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"execution_eligible": True})
    ),
    "unlock_release_permitted": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"release_permitted": True})
    ),
    "unlock_promotion_evaluated": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"promotion_evaluated": True})
    ),
    "unlock_direct_5bps_gate": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"counts_toward_direct_5bps_gate": True})
    ),
    "shadow_only_false": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"shadow_only": False})
    ),
    "observation_only_false": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"observation_only": False})
    ),
    "nonzero_rpc_cost": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"rpc_cost_usd_micros": 1})
    ),
    "float_block_number": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"block_number": 26_759_161.5})
    ),
    "broken_reth_conservation_sum": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"immediately_burnable_eth_wei": "59063753773"})
    ),
    "conservation_verified_false": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST,
        lambda s: s.update({"reth_total_collateral_conservation_verified": False}),
    ),
    "target_rate_exceeds_wad": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST,
        lambda s: s.update({"target_collateral_rate_wad": str(10**18 + 1)}),
    ),
    "zero_target_rate_nonzero_target_eth": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"target_collateral_rate_wad": "0"})
    ),
    "broken_collateral_shortfall": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"collateral_shortfall_eth_wei": "1"})
    ),
    "wrong_buffer_accepts_retention_flag": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"buffer_accepts_direct_retention": False})
    ),
    "broken_queue_total_demand": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"queue_total_demand_wei": "1"})
    ),
    "broken_dp_excess_identity": _mutate_wave52_section(
        _W62_UPGRADED_EXIT_FORECAST,
        lambda s: s.update(
            {
                "deposit_pool_excess_balance_wei": str(151 * 10**18),
                "immediately_burnable_eth_wei": str(161 * 10**18),
            }
        ),
    ),
    "broken_queue_deficit": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"queue_deficit_to_excess_wei": "0"})
    ),
    "dp_excess_identity_verified_false": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST,
        lambda s: s.update({"deposit_pool_excess_identity_verified": False}),
    ),
    "wrong_dp_queue_locked_flag": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"deposit_pool_is_queue_locked": False})
    ),
    "broken_exiting_principal_conservation": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"total_exiting_to_node_eth_wei": "0"})
    ),
    "debt_repaid_exceeds_to_user": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST,
        lambda s: s.update({"total_exiting_debt_repaid_eth_wei": str(1_933 * 10**18)}),
    ),
    "broken_retained_plus_swept": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST,
        lambda s: s.update({"aggregate_swept_to_deposit_pool_eth_wei": "1"}),
    ),
    "broken_retained_min_identity": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST,
        lambda s: s.update(
            {
                "aggregate_retained_burnable_eth_wei": str(1_000 * 10**18),
                "aggregate_swept_to_deposit_pool_eth_wei": str(932 * 10**18),
                "aggregate_bypasses_deposit_pool_queue": False,
            }
        ),
    ),
    "broken_remaining_shortfall": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST,
        lambda s: s.update({"remaining_collateral_shortfall_after_exits_wei": "0"}),
    ),
    "wrong_aggregate_bypasses_queue_flag": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST,
        lambda s: s.update({"aggregate_bypasses_deposit_pool_queue": False}),
    ),
    "broken_regime_zone_sum": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"dual_deep_2tx_zone_megapool_count": 3})
    ),
    "exiting_megapools_exceeds_tracked": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"megapools_with_exiting_validators": 5})
    ),
    "exiting_validators_exceeds_active": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"total_active_validator_count": 68})
    ),
    "broken_no_exclusive_window_seconds": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"no_exclusive_window_seconds": 604_801})
    ),
    "partial_cl_unlock_null_utc": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST, lambda s: s.update({"earliest_cl_unlock_utc": None})
    ),
    "invalid_calendar_cl_unlock_utc": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST,
        lambda s: s.update({"earliest_cl_unlock_utc": "2027-02-30T00:00:00Z"}),
    ),
    "zero_addr_cl_megapool": _mutate_wave52_section(
        _W62_LIVE_EXIT_FORECAST,
        lambda s: s.update({"earliest_cl_megapool": "0x" + "0" * 40}),
    ),
    "unavailable_with_nonnull_field": {
        "available": False,
        "block_number": 26_759_161,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    },
    "unavailable_with_rogue_extra_key": {
        "available": False,
        "rogue_key": None,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    },
}


def test_wave62_32nd_saturn_exit_settlement_forecast_e2e_api_routes(tmp_path: Path) -> None:
    """E2E: 32nd artifact serves identically across summary/engines/reth-burn (6/6 HTTP 200)."""
    assert len(_SATURN_EXIT_SETTLEMENT_FORECAST_SECTION_KEYS) == 54
    forecast_samples = _sample_wave62_saturn_exit_settlement_forecast_cli_artifacts()
    burnable_samples = _sample_wave59_burnable_collateral_regime_cli_artifacts()

    burnable_path = tmp_path / "burnable_collateral_regime_31.json"
    burnable_path.write_bytes(canonical_json(burnable_samples["saturn1_phantom_trap_live"]))
    forecast_path = tmp_path / "saturn_exit_settlement_forecast_32.json"
    forecast_path.write_bytes(
        canonical_json(forecast_samples["block_26759161_live_queue_bypassed"])
    )

    # 1. Full Wave 62 bundle (31st + 32nd) serves 6/6 HTTP 200 with exact cross-route parity.
    run_dir = tmp_path / "radar-w62-e2e-full"
    manifest = radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_dir,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_burnable_collateral_regime_json=burnable_path,
        reth_saturn_exit_settlement_forecast_json=forecast_path,
    )
    assert (
        manifest["reth_saturn_exit_settlement_forecast_sha256"]
        == forecast_samples["block_26759161_live_queue_bypassed"]["report_sha256"]
    )

    with _radar_client(tmp_path, run_dir) as client:
        responses = {route: client.get(route) for route in RADAR_ROUTES}
        for route, resp in responses.items():
            assert resp.status_code == 200, route
        summary_j = responses["/api/v1/radar/summary"].json()
        engines_j = responses["/api/v1/radar/engines"].json()["engines"]
        reth_j = responses["/api/v1/radar/reth-burn"].json()

        key = "reth_saturn_exit_settlement_forecast"
        assert summary_j[key] == engines_j[key] == reth_j[key]
        sec = reth_j[key]
        assert sec["available"] is True
        assert sec["schema"] == SATURN_EXIT_SETTLEMENT_FORECAST_SCHEMA
        assert sec["block_number"] == 26_759_161
        assert sec["abi_version"] == SATURN_EXIT_FORECAST_ABI_V14
        assert sec["immediately_burnable_eth_wei"] == "59063753772"
        assert sec["total_exiting_validator_count"] == 69
        assert sec["total_exiting_to_user_eth_wei"] == str(1_932 * 10**18)
        assert sec["aggregate_bypasses_deposit_pool_queue"] is True
        assert sec["no_exclusive_window_epochs"] == 1_575
        assert sec["no_exclusive_window_seconds"] == 604_800
        assert sec["shadow_only"] is True
        assert sec["observation_only"] is True
        assert sec["rpc_cost_usd_micros"] == 0
        assert sec["execution_eligible"] is False
        assert sec["release_permitted"] is False
        assert sec["promotion_evaluated"] is False
        assert sec["counts_toward_direct_5bps_gate"] is False

    # 2. Alternate variants serve 6/6 HTTP 200 cleanly.
    for variant_name, expected_abi, expected_bypass in (
        ("upgraded_v141_gloas_partial_sweep", SATURN_EXIT_FORECAST_ABI_UPGRADED, False),
        ("rpip71_zero_target_full_sweep", SATURN_EXIT_FORECAST_ABI_V14, False),
        ("mixed_zero_exiting_megapool", SATURN_EXIT_FORECAST_ABI_V14, True),
    ):
        fp = tmp_path / f"saturn_exit_forecast_{variant_name}.json"
        fp.write_bytes(canonical_json(forecast_samples[variant_name]))
        out_var = tmp_path / f"radar-w62-e2e-{variant_name}"
        radar_cli.run_radar(
            mode="synthetic",
            out_dir=out_var,
            now_ms=NOW_MS,
            bench_iters=5,
            reth_saturn_exit_settlement_forecast_json=fp,
        )
        with _radar_client(tmp_path, out_var) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 200, (variant_name, route)
            summary_v = client.get("/api/v1/radar/summary").json()
            engines_v = client.get("/api/v1/radar/engines").json()["engines"]
            reth_v = client.get("/api/v1/radar/reth-burn").json()
            assert (
                summary_v["reth_saturn_exit_settlement_forecast"]
                == engines_v["reth_saturn_exit_settlement_forecast"]
                == reth_v["reth_saturn_exit_settlement_forecast"]
            )
            vsec = reth_v["reth_saturn_exit_settlement_forecast"]
            assert vsec["abi_version"] == expected_abi
            assert vsec["aggregate_bypasses_deposit_pool_queue"] is expected_bypass
            assert vsec["capture_mode"] == SATURN_EXIT_FORECAST_CAPTURE_OFFLINE

    # 3. Legacy 40-key bundle omitting 32nd serves 6/6 HTTP 200 cleanly without 32nd key.
    run_legacy = tmp_path / "radar-w62-legacy-40key"
    radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_legacy,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_burnable_collateral_regime_json=burnable_path,
    )
    with _radar_client(tmp_path, run_legacy) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200, route
        reth_leg = client.get("/api/v1/radar/reth-burn").json()
        assert "reth_burnable_collateral_regime" in reth_leg
        assert "reth_saturn_exit_settlement_forecast" not in reth_leg

    # 4. Explicit unavailable sentinel serves 6/6 HTTP 200 normalized via empty builder.
    unavail_report = _v2_report()
    unavail_report["reth_saturn_exit_settlement_forecast"] = {
        "available": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    unavail_dir, _ = _write_radar_bundle(tmp_path / "radar-w62-unavail", unavail_report)
    with _radar_client(tmp_path, unavail_dir) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200, route
        reth_unavail = client.get("/api/v1/radar/reth-burn").json()
        unavail_sec = reth_unavail["reth_saturn_exit_settlement_forecast"]
        assert unavail_sec["available"] is False
        assert unavail_sec["report_sha256"] is None
        assert unavail_sec["abi_version"] is None
        assert set(unavail_sec) == _SATURN_EXIT_SETTLEMENT_FORECAST_SECTION_KEYS

    # Direct builder roundtrip verifies normalized keyset.
    built = _build_reth_saturn_exit_settlement_forecast(_W62_LIVE_EXIT_FORECAST)
    assert built == _W62_LIVE_EXIT_FORECAST


@pytest.mark.parametrize("case", sorted(WAVE62_SATURN_EXIT_SETTLEMENT_FORECAST_CORRUPT_CASES))
def test_wave62_saturn_exit_settlement_forecast_corrupt_sections_fail_closed_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    """Manifest-resealed semantic tampers on 32nd MUST return HTTP 503 across all 6 routes."""
    assert len(WAVE62_SATURN_EXIT_SETTLEMENT_FORECAST_CORRUPT_CASES) >= 40
    corrupt_sec = WAVE62_SATURN_EXIT_SETTLEMENT_FORECAST_CORRUPT_CASES[case]
    report = _v2_report()
    report["reth_saturn_exit_settlement_forecast"] = corrupt_sec
    manifest_overrides: dict[str, Any] = {}
    if isinstance(corrupt_sec.get("report_sha256"), str):
        manifest_overrides["reth_saturn_exit_settlement_forecast_sha256"] = corrupt_sec[
            "report_sha256"
        ]
    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w62-exit-forecast-{case}",
        report,
        manifest_overrides=manifest_overrides,
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503, (case, route)
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def test_wave62_raw_and_manifest_digest_tamper_fail_closed_all_six_routes(
    tmp_path: Path,
) -> None:
    """Raw un-resealed tampers & manifest digest mismatches on 32nd fail closed 6/6."""
    report = _v2_report()
    report["reth_saturn_exit_settlement_forecast"] = copy.deepcopy(_W62_LIVE_EXIT_FORECAST)
    base_manifest = {
        "reth_saturn_exit_settlement_forecast_sha256": _W62_LIVE_EXIT_FORECAST["report_sha256"],
    }

    # 1. Raw un-resealed tamper on aggregate_bypasses_deposit_pool_queue.
    run_raw, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w62-raw",
        report,
        manifest_overrides=base_manifest,
    )
    raw_bytes = (run_raw / "radar_report.json").read_bytes()
    tampered = raw_bytes.replace(
        b'"aggregate_bypasses_deposit_pool_queue":true',
        b'"aggregate_bypasses_deposit_pool_queue":false',
    )
    assert tampered != raw_bytes
    (run_raw / "radar_report.json").write_bytes(tampered)
    with _radar_client(tmp_path, run_raw) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 503, route

    # 2. Manifest 32nd SHA-256 mismatch with valid report body.
    run_bad_sha, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w62-manifest-sha",
        report,
        manifest_overrides={"reth_saturn_exit_settlement_forecast_sha256": "f" * 64},
    )
    with _radar_client(tmp_path, run_bad_sha) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 503, route

    # 3. Manifest declares 32nd SHA-256 when section is absent from radar_report.json.
    run_orphan_sha, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w62-orphan-sha",
        _v2_report(),
        manifest_overrides=base_manifest,
    )
    with _radar_client(tmp_path, run_orphan_sha) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 503, route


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


def _sample_wave63_curve_venues_probe_cli_artifacts() -> dict[str, dict[str, Any]]:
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

    offline_keep = build_reth_curve_venues_probe_report(
        snapshot=_make_w63_curve_snapshot(),
        optional_cl_probe=cl_probe,
        optional_wsteth_pools=ws_pools,
        capture_mode=CURVE_VENUES_CAPTURE_OFFLINE,
        el_requests_used=0,
    )
    assert verify_reth_curve_venues_probe_report(offline_keep) is True

    offline_null_tvl = build_reth_curve_venues_probe_report(
        snapshot=_make_w63_curve_snapshot(steth_per_token_wad=None),
        capture_mode=CURVE_VENUES_CAPTURE_OFFLINE,
        el_requests_used=0,
    )
    assert verify_reth_curve_venues_probe_report(offline_null_tvl) is True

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

    return {
        "live_3rpc_wsteth_win": live_3rpc_wsteth_win,
        "offline_keep_ekubo_only": offline_keep,
        "offline_null_tvl": offline_null_tvl,
        "live_2rpc_both": live_2rpc_both,
    }


def _sample_wave63_dual_deep_crossover_sweep_cli_artifacts() -> dict[str, dict[str, Any]]:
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

    return {
        "live_16_to_56_eth_osaka_agreed": live_agreed,
        "offline_no_osaka_standard_bribe": offline_no_osaka,
        "offline_osaka_winner_disagreed": offline_disagreed,
        "offline_no_crossover_all_single": offline_no_crossover,
    }


_W63_CURVE_CLI_CACHE: dict[str, dict[str, Any]] = {}
_W63_SWEEP_CLI_CACHE: dict[str, dict[str, Any]] = {}


def _valid_reth_curve_venues_probe(*, variant: str = "live_3rpc_wsteth_win") -> dict[str, Any]:
    if not _W63_CURVE_CLI_CACHE:
        _W63_CURVE_CLI_CACHE.update(_sample_wave63_curve_venues_probe_cli_artifacts())
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"curve_probe_{variant}.json"
        path.write_bytes(canonical_json(_W63_CURVE_CLI_CACHE[variant]))
        return radar_cli._ingest_reth_curve_venues_probe(path)


def _valid_reth_dual_deep_crossover_sweep(
    *, variant: str = "live_16_to_56_eth_osaka_agreed"
) -> dict[str, Any]:
    if not _W63_SWEEP_CLI_CACHE:
        _W63_SWEEP_CLI_CACHE.update(_sample_wave63_dual_deep_crossover_sweep_cli_artifacts())
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"crossover_sweep_{variant}.json"
        path.write_bytes(canonical_json(_W63_SWEEP_CLI_CACHE[variant]))
        return radar_cli._ingest_reth_dual_deep_crossover_sweep(path)


_W63_LIVE_CURVE = _valid_reth_curve_venues_probe(variant="live_3rpc_wsteth_win")
_W63_OFFLINE_CURVE = _valid_reth_curve_venues_probe(variant="offline_keep_ekubo_only")
_W63_LIVE_SWEEP = _valid_reth_dual_deep_crossover_sweep(variant="live_16_to_56_eth_osaka_agreed")
_W63_OFFLINE_SWEEP = _valid_reth_dual_deep_crossover_sweep(
    variant="offline_no_osaka_standard_bribe"
)
_W63_NOCROSS_SWEEP = _valid_reth_dual_deep_crossover_sweep(
    variant="offline_no_crossover_all_single"
)

WAVE63_CURVE_VENUES_PROBE_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "missing_section_key": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.pop("adapter_verdict")
    ),
    "extra_section_key": _mutate_wave52_section(_W63_LIVE_CURVE, lambda s: s.update({"rogue": 1})),
    "bad_status": _mutate_wave52_section(_W63_LIVE_CURVE, lambda s: s.update({"status": "ok"})),
    "bad_schema": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.update({"schema": "oasis.wrong.v1"})
    ),
    "bad_report_sha256": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.update({"report_sha256": "not-sha"})
    ),
    "bad_source_file_sha256": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.update({"source_file_sha256": "ABCD" * 16})
    ),
    "zero_block_number": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.update({"block_number": 0})
    ),
    "zero_block_hash": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.update({"block_hash": "0x" + "0" * 64})
    ),
    "bad_probe_mode": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.update({"probe_mode": "mainnet_guess"})
    ),
    "live_rpc_requests_wrong": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.update({"rpc_requests_used": 4})
    ),
    "offline_rpc_requests_nonzero": _mutate_wave52_section(
        _W63_OFFLINE_CURVE, lambda s: s.update({"rpc_requests_used": 2})
    ),
    "wrong_pool_count": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.update({"pool_count": 3, "verified_pool_count": 3})
    ),
    "verified_pool_count_mismatch": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.update({"verified_pool_count": 3})
    ),
    "bad_adapter_verdict": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.update({"adapter_verdict": "deploy_now"})
    ),
    "verdict_conflicts_with_qualifying": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.update({"adapter_verdict": CURVE_VERDICT_KEEP})
    ),
    "qualifying_duplicate_pool": _mutate_wave52_section(
        _W63_LIVE_CURVE,
        lambda s: s.update(
            {"qualifying_pool_keys": ["curve_wsteth_reth_crypto", "curve_wsteth_reth_crypto"]}
        ),
    ),
    "qualifying_out_of_canonical_order": _mutate_wave52_section(
        _W63_LIVE_CURVE,
        lambda s: s.update(
            {
                "qualifying_pool_keys": ["curve_wsteth_reth_crypto", "curve_reth_wsteth_stable"],
            }
        ),
    ),
    "qualifying_unknown_pool": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.update({"qualifying_pool_keys": ["curve_fake_pool"]})
    ),
    "qualifying_with_zero_reserve": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.update({"total_reth_reserve_wei": "0"})
    ),
    "direct_edge_without_pool": _mutate_wave52_section(
        _W63_LIVE_CURVE,
        lambda s: s.update({"best_direct_pool_key": None, "best_direct_edge_bps": -10}),
    ),
    "direct_pool_wrong_role": _mutate_wave52_section(
        _W63_LIVE_CURVE,
        lambda s: s.update(
            {"best_direct_pool_key": "curve_wsteth_reth_crypto", "best_direct_edge_bps": 10}
        ),
    ),
    "wsteth_pool_without_edge": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.update({"best_wsteth_edge_bps": None})
    ),
    "wsteth_edge_below_minus_10000": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.update({"best_wsteth_edge_bps": -10_001})
    ),
    "wrong_eip170_remaining_bytes": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.update({"eip170_remaining_bytes": 2_428})
    ),
    "float_block_number": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.update({"block_number": 26_761_003.5})
    ),
    "nonzero_rpc_cost": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.update({"rpc_cost_usd_micros": 1})
    ),
    "shadow_only_false": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.update({"shadow_only": False})
    ),
    "observation_only_false": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.update({"observation_only": False})
    ),
    "unlock_execution_eligible": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.update({"execution_eligible": True})
    ),
    "unlock_release_permitted": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.update({"release_permitted": True})
    ),
    "unlock_promotion_evaluated": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.update({"promotion_evaluated": True})
    ),
    "unlock_direct_5bps_gate": _mutate_wave52_section(
        _W63_LIVE_CURVE, lambda s: s.update({"counts_toward_direct_5bps_gate": True})
    ),
    "unavailable_with_nonnull_field": {
        "available": False,
        "block_number": 26_761_003,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    },
    "unavailable_with_rogue_key": {
        "available": False,
        "rogue_key": None,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    },
}

WAVE63_DUAL_DEEP_CROSSOVER_SWEEP_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "missing_section_key": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.pop("crossover_detected")
    ),
    "extra_section_key": _mutate_wave52_section(_W63_LIVE_SWEEP, lambda s: s.update({"rogue": 1})),
    "bad_status": _mutate_wave52_section(_W63_LIVE_SWEEP, lambda s: s.update({"status": "ok"})),
    "bad_schema": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"schema": "oasis.wrong.v1"})
    ),
    "bad_report_sha256": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"report_sha256": "bad"})
    ),
    "bad_source_file_sha256": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"source_file_sha256": "ABCD" * 16})
    ),
    "zero_block_number": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"block_number": 0})
    ),
    "zero_block_hash": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"block_hash": "0x" + "0" * 64})
    ),
    "bad_capture_mode": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"sweep_capture_mode": "mainnet_guess"})
    ),
    "offline_nonzero_rpcs": _mutate_wave52_section(
        _W63_OFFLINE_SWEEP, lambda s: s.update({"total_rpc_requests_used": 8})
    ),
    "two_osaka_invocations": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"osaka_drill_invocations": 2})
    ),
    "osaka_invocations_disagrees_with_eval": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"osaka_drill_invocations": 0})
    ),
    "osaka_not_eval_but_agreed_nonnull": _mutate_wave52_section(
        _W63_OFFLINE_SWEEP, lambda s: s.update({"all_osaka_winner_agreed": True})
    ),
    "osaka_not_eval_but_drift_nonnull": _mutate_wave52_section(
        _W63_OFFLINE_SWEEP, lambda s: s.update({"max_osaka_drift_bps": 0})
    ),
    "osaka_eval_but_agreed_null": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"all_osaka_winner_agreed": None})
    ),
    "osaka_eval_but_drift_null": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"max_osaka_drift_bps": None})
    ),
    "surge_count_below_min": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"surge_count": 1})
    ),
    "surge_count_above_max": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"surge_count": 17})
    ),
    "min_surge_ge_max_surge": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"min_surge_eth_wei": str(56 * 10**18)})
    ),
    "high_single_outside_range": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"highest_single_tx_surge_eth_wei": str(10 * 10**18)})
    ),
    "low_dual_outside_range": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"lowest_dual_2tx_surge_eth_wei": str(80 * 10**18)})
    ),
    "crossover_flag_disagrees_true": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"crossover_detected": False})
    ),
    "crossover_flag_disagrees_false": _mutate_wave52_section(
        _W63_NOCROSS_SWEEP, lambda s: s.update({"crossover_detected": True})
    ),
    "crossover_equal_boundaries": _mutate_wave52_section(
        _W63_LIVE_SWEEP,
        lambda s: s.update(
            {
                "highest_single_tx_surge_eth_wei": str(24 * 10**18),
                "lowest_dual_2tx_surge_eth_wei": str(24 * 10**18),
            }
        ),
    ),
    "monotonic_flag_inverted": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"monotonic_crossover": False})
    ),
    "no_crossover_monotonic_false": _mutate_wave52_section(
        _W63_NOCROSS_SWEEP, lambda s: s.update({"monotonic_crossover": False})
    ),
    "bribe_share_exceeds_10000": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"max_final_tx_bribe_share_bps": 10_001})
    ),
    "safety_invariants_false": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"all_safety_invariants_passed": False})
    ),
    "float_max_osaka_drift": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"max_osaka_drift_bps": 0.5})
    ),
    "nonzero_rpc_cost": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"rpc_cost_usd_micros": 1})
    ),
    "shadow_only_false": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"shadow_only": False})
    ),
    "unsigned_only_false": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"unsigned_only": False})
    ),
    "raw_signed_tx_present_true": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"raw_signed_tx_present": True})
    ),
    "broadcast_attempted_true": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"broadcast_attempted": True})
    ),
    "unlock_execution_eligible": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"execution_eligible": True})
    ),
    "unlock_release_permitted": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"release_permitted": True})
    ),
    "unlock_promotion_evaluated": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"promotion_evaluated": True})
    ),
    "unlock_direct_5bps_gate": _mutate_wave52_section(
        _W63_LIVE_SWEEP, lambda s: s.update({"counts_toward_direct_5bps_gate": True})
    ),
    "unavailable_with_nonnull_field": {
        "available": False,
        "surge_count": 5,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    },
    "unavailable_with_rogue_key": {
        "available": False,
        "rogue_key": None,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    },
}


def test_wave63_33rd_34th_curve_probe_and_crossover_sweep_e2e_api_routes(tmp_path: Path) -> None:
    """E2E: 33rd & 34th artifacts serve identically across summary/engines/reth-burn (6/6 200)."""
    assert len(_CURVE_VENUES_PROBE_SECTION_KEYS) == 27
    assert len(_DUAL_DEEP_CROSSOVER_SWEEP_SECTION_KEYS) == 34
    forecast_samples = _sample_wave62_saturn_exit_settlement_forecast_cli_artifacts()
    curve_samples = _sample_wave63_curve_venues_probe_cli_artifacts()
    sweep_samples = _sample_wave63_dual_deep_crossover_sweep_cli_artifacts()

    forecast_path = tmp_path / "saturn_exit_forecast_32.json"
    forecast_path.write_bytes(
        canonical_json(forecast_samples["block_26759161_live_queue_bypassed"])
    )
    curve_path = tmp_path / "curve_probe_33.json"
    curve_path.write_bytes(canonical_json(curve_samples["live_3rpc_wsteth_win"]))
    sweep_path = tmp_path / "crossover_sweep_34.json"
    sweep_path.write_bytes(canonical_json(sweep_samples["live_16_to_56_eth_osaka_agreed"]))

    run_dir = tmp_path / "radar-w63-e2e-full"
    manifest = radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_dir,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_saturn_exit_settlement_forecast_json=forecast_path,
        reth_curve_venues_probe_json=curve_path,
        reth_dual_deep_crossover_sweep_json=sweep_path,
    )
    assert (
        manifest["reth_curve_venues_probe_sha256"]
        == curve_samples["live_3rpc_wsteth_win"]["report_sha256"]
    )
    assert (
        manifest["reth_dual_deep_crossover_sweep_sha256"]
        == sweep_samples["live_16_to_56_eth_osaka_agreed"]["report_sha256"]
    )

    with _radar_client(tmp_path, run_dir) as client:
        responses = {route: client.get(route) for route in RADAR_ROUTES}
        for route, resp in responses.items():
            assert resp.status_code == 200, route
        summary_j = responses["/api/v1/radar/summary"].json()
        engines_j = responses["/api/v1/radar/engines"].json()["engines"]
        reth_j = responses["/api/v1/radar/reth-burn"].json()

        for key in ("reth_curve_venues_probe", "reth_dual_deep_crossover_sweep"):
            assert summary_j[key] == engines_j[key] == reth_j[key]

        csec = reth_j["reth_curve_venues_probe"]
        assert csec["available"] is True
        assert csec["schema"] == CURVE_VENUES_PROBE_SCHEMA
        assert csec["adapter_verdict"] == CURVE_VERDICT_WSTETH
        assert csec["qualifying_pool_keys"] == ["curve_wsteth_reth_crypto"]
        assert csec["eip170_remaining_bytes"] == EXECUTOR_EIP170_BYTECODE_MARGIN_BYTES
        assert csec["rpc_cost_usd_micros"] == 0
        assert csec["execution_eligible"] is False
        assert csec["release_permitted"] is False
        assert csec["promotion_evaluated"] is False
        assert csec["counts_toward_direct_5bps_gate"] is False

        ssec = reth_j["reth_dual_deep_crossover_sweep"]
        assert ssec["available"] is True
        assert ssec["schema"] == DUAL_DEEP_CROSSOVER_SWEEP_SCHEMA
        assert ssec["surge_count"] == 5
        assert ssec["concentrate_bribe_on_final_tx"] is True
        assert ssec["crossover_detected"] is True
        assert ssec["monotonic_crossover"] is True
        assert ssec["osaka_parity_evaluated"] is True
        assert ssec["all_osaka_winner_agreed"] is True
        assert ssec["max_final_tx_bribe_share_bps"] == 10_000
        assert ssec["all_safety_invariants_passed"] is True
        assert ssec["rpc_cost_usd_micros"] == 0
        assert ssec["execution_eligible"] is False
        assert ssec["release_permitted"] is False
        assert ssec["promotion_evaluated"] is False
        assert ssec["counts_toward_direct_5bps_gate"] is False

    for cv_name in ("offline_keep_ekubo_only", "offline_null_tvl", "live_2rpc_both"):
        cp = tmp_path / f"curve_e2e_{cv_name}.json"
        cp.write_bytes(canonical_json(curve_samples[cv_name]))
        out_v = tmp_path / f"radar-w63-e2e-curve-{cv_name}"
        radar_cli.run_radar(
            mode="synthetic",
            out_dir=out_v,
            now_ms=NOW_MS,
            bench_iters=5,
            reth_curve_venues_probe_json=cp,
        )
        with _radar_client(tmp_path, out_v) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 200, (cv_name, route)

    for sw_name in (
        "offline_no_osaka_standard_bribe",
        "offline_osaka_winner_disagreed",
        "offline_no_crossover_all_single",
    ):
        sp = tmp_path / f"sweep_e2e_{sw_name}.json"
        sp.write_bytes(canonical_json(sweep_samples[sw_name]))
        out_v = tmp_path / f"radar-w63-e2e-sweep-{sw_name}"
        radar_cli.run_radar(
            mode="synthetic",
            out_dir=out_v,
            now_ms=NOW_MS,
            bench_iters=5,
            reth_dual_deep_crossover_sweep_json=sp,
        )
        with _radar_client(tmp_path, out_v) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 200, (sw_name, route)

    run_legacy = tmp_path / "radar-w63-legacy-41key"
    radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_legacy,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_saturn_exit_settlement_forecast_json=forecast_path,
    )
    with _radar_client(tmp_path, run_legacy) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200, route
        reth_leg = client.get("/api/v1/radar/reth-burn").json()
        assert "reth_saturn_exit_settlement_forecast" in reth_leg
        assert "reth_curve_venues_probe" not in reth_leg
        assert "reth_dual_deep_crossover_sweep" not in reth_leg

    unavail_report = _v2_report()
    unavail_sentinel = {
        "available": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    unavail_report["reth_curve_venues_probe"] = dict(unavail_sentinel)
    unavail_report["reth_dual_deep_crossover_sweep"] = dict(unavail_sentinel)
    unavail_dir, _ = _write_radar_bundle(
        tmp_path / "radar-w63-unavail-null-manifest",
        unavail_report,
        manifest_overrides={
            "reth_curve_venues_probe_sha256": None,
            "reth_dual_deep_crossover_sweep_sha256": None,
        },
    )
    with _radar_client(tmp_path, unavail_dir) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200, route
        reth_u = client.get("/api/v1/radar/reth-burn").json()
        assert reth_u["reth_curve_venues_probe"]["available"] is False
        assert set(reth_u["reth_curve_venues_probe"]) == _CURVE_VENUES_PROBE_SECTION_KEYS
        assert reth_u["reth_dual_deep_crossover_sweep"]["available"] is False
        assert (
            set(reth_u["reth_dual_deep_crossover_sweep"]) == _DUAL_DEEP_CROSSOVER_SWEEP_SECTION_KEYS
        )

    assert _build_reth_curve_venues_probe(_W63_LIVE_CURVE) == _W63_LIVE_CURVE
    assert _build_reth_dual_deep_crossover_sweep(_W63_LIVE_SWEEP) == _W63_LIVE_SWEEP


@pytest.mark.parametrize("case", sorted(WAVE63_CURVE_VENUES_PROBE_CORRUPT_CASES))
def test_wave63_curve_venues_probe_corrupt_sections_fail_closed_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    """Manifest-resealed semantic tampers on 33rd MUST return HTTP 503 across all 6 routes."""
    assert len(WAVE63_CURVE_VENUES_PROBE_CORRUPT_CASES) >= 30
    corrupt_sec = WAVE63_CURVE_VENUES_PROBE_CORRUPT_CASES[case]
    report = _v2_report()
    report["reth_curve_venues_probe"] = corrupt_sec
    manifest_overrides: dict[str, Any] = {}
    if isinstance(corrupt_sec.get("report_sha256"), str):
        manifest_overrides["reth_curve_venues_probe_sha256"] = corrupt_sec["report_sha256"]
    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w63-curve-{case}",
        report,
        manifest_overrides=manifest_overrides,
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503, (case, route)
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


@pytest.mark.parametrize("case", sorted(WAVE63_DUAL_DEEP_CROSSOVER_SWEEP_CORRUPT_CASES))
def test_wave63_dual_deep_crossover_sweep_corrupt_sections_fail_closed_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    """Manifest-resealed semantic tampers on 34th MUST return HTTP 503 across all 6 routes."""
    assert len(WAVE63_DUAL_DEEP_CROSSOVER_SWEEP_CORRUPT_CASES) >= 35
    corrupt_sec = WAVE63_DUAL_DEEP_CROSSOVER_SWEEP_CORRUPT_CASES[case]
    report = _v2_report()
    report["reth_dual_deep_crossover_sweep"] = corrupt_sec
    manifest_overrides: dict[str, Any] = {}
    if isinstance(corrupt_sec.get("report_sha256"), str):
        manifest_overrides["reth_dual_deep_crossover_sweep_sha256"] = corrupt_sec["report_sha256"]
    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w63-sweep-{case}",
        report,
        manifest_overrides=manifest_overrides,
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503, (case, route)
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def test_wave63_raw_manifest_digest_and_null_conflict_fail_closed_all_six_routes(
    tmp_path: Path,
) -> None:
    """Raw tampers, digest mismatches, orphans, and null-on-available fail closed 6/6."""
    report = _v2_report()
    report["reth_curve_venues_probe"] = copy.deepcopy(_W63_LIVE_CURVE)
    report["reth_dual_deep_crossover_sweep"] = copy.deepcopy(_W63_LIVE_SWEEP)
    base_manifest = {
        "reth_curve_venues_probe_sha256": _W63_LIVE_CURVE["report_sha256"],
        "reth_dual_deep_crossover_sweep_sha256": _W63_LIVE_SWEEP["report_sha256"],
    }

    run_raw, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w63-raw",
        report,
        manifest_overrides=base_manifest,
    )
    raw_bytes = (run_raw / "radar_report.json").read_bytes()
    tampered = raw_bytes.replace(
        b'"concentrate_bribe_on_final_tx":true',
        b'"concentrate_bribe_on_final_tx":false',
    )
    assert tampered != raw_bytes
    (run_raw / "radar_report.json").write_bytes(tampered)
    with _radar_client(tmp_path, run_raw) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 503, route

    for bad_key in ("reth_curve_venues_probe_sha256", "reth_dual_deep_crossover_sweep_sha256"):
        bad_manifest = {**base_manifest, bad_key: "f" * 64}
        run_bad, _ = _write_radar_bundle(
            tmp_path / f"radar-bad-w63-sha-{bad_key}",
            report,
            manifest_overrides=bad_manifest,
        )
        with _radar_client(tmp_path, run_bad) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 503, (bad_key, route)

    for null_key in ("reth_curve_venues_probe_sha256", "reth_dual_deep_crossover_sweep_sha256"):
        bad_manifest = {**base_manifest, null_key: None}
        run_null, _ = _write_radar_bundle(
            tmp_path / f"radar-bad-w63-null-avail-{null_key}",
            report,
            manifest_overrides=bad_manifest,
        )
        with _radar_client(tmp_path, run_null) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 503, (null_key, route)

    for orphan_key, digest_val in base_manifest.items():
        run_orphan, _ = _write_radar_bundle(
            tmp_path / f"radar-bad-w63-orphan-{orphan_key}",
            _v2_report(),
            manifest_overrides={orphan_key: digest_val},
        )
        with _radar_client(tmp_path, run_orphan) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 503, (orphan_key, route)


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


def _sample_wave64_tri_deep_curve_eval_cli_artifacts() -> dict[str, dict[str, Any]]:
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

    return {
        "cross_block_drift_plus3_eval_bytecode": cross_block_eval,
        "bottleneck_after_fluid_firsthop": bottleneck_after_fluid,
        "same_block_tight_eip170_keep": same_block_tight_keep,
    }


def _sample_wave64_fluid_wsteth_probe_cli_artifacts() -> dict[str, dict[str, Any]]:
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

    offline_standalone = build_reth_fluid_wsteth_probe_report(
        snapshot=snap,
        optional_wsteth_pools=None,
        capture_mode=FLUID_WSTETH_CAPTURE_OFFLINE,
        el_requests_used=0,
    )
    assert verify_reth_fluid_wsteth_probe_report(offline_standalone) is True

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

    return {
        "live_2rpc_ekubo_56eth_crossover_112eth_cliff": live_2rpc_multi_exit,
        "live_2rpc_immediate_crossover": live_2rpc_immediate,
        "offline_standalone_no_ekubo": offline_standalone,
        "offline_zero_quotable": offline_zero_quotable,
    }


_W64_TRI_CLI_CACHE: dict[str, dict[str, Any]] = {}
_W64_FLUID_CLI_CACHE: dict[str, dict[str, Any]] = {}


def _valid_reth_tri_deep_curve_eval(
    *, variant: str = "cross_block_drift_plus3_eval_bytecode"
) -> dict[str, Any]:
    if not _W64_TRI_CLI_CACHE:
        _W64_TRI_CLI_CACHE.update(_sample_wave64_tri_deep_curve_eval_cli_artifacts())
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"tri_eval_{variant}.json"
        path.write_bytes(canonical_json(_W64_TRI_CLI_CACHE[variant]))
        return radar_cli._ingest_reth_tri_deep_curve_eval(path)


def _valid_reth_fluid_wsteth_probe(
    *, variant: str = "live_2rpc_ekubo_56eth_crossover_112eth_cliff"
) -> dict[str, Any]:
    if not _W64_FLUID_CLI_CACHE:
        _W64_FLUID_CLI_CACHE.update(_sample_wave64_fluid_wsteth_probe_cli_artifacts())
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"fluid_probe_{variant}.json"
        path.write_bytes(canonical_json(_W64_FLUID_CLI_CACHE[variant]))
        return radar_cli._ingest_reth_fluid_wsteth_probe(path)


_W64_TRI_EVAL = _valid_reth_tri_deep_curve_eval(variant="cross_block_drift_plus3_eval_bytecode")
_W64_TRI_TIGHT_KEEP = _valid_reth_tri_deep_curve_eval(variant="same_block_tight_eip170_keep")
_W64_FLUID_LIVE = _valid_reth_fluid_wsteth_probe(
    variant="live_2rpc_ekubo_56eth_crossover_112eth_cliff"
)
_W64_FLUID_STANDALONE = _valid_reth_fluid_wsteth_probe(variant="offline_standalone_no_ekubo")
_W64_FLUID_ZERO_Q = _valid_reth_fluid_wsteth_probe(variant="offline_zero_quotable")

WAVE64_TRI_DEEP_CURVE_EVAL_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "missing_section_key": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.pop("curve_adapter_contract_verdict")
    ),
    "extra_section_key": _mutate_wave52_section(_W64_TRI_EVAL, lambda s: s.update({"rogue": 1})),
    "bad_status": _mutate_wave52_section(_W64_TRI_EVAL, lambda s: s.update({"status": "ok"})),
    "bad_schema": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"schema": "oasis.wrong.v1"})
    ),
    "bad_report_sha256": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"report_sha256": "not-sha"})
    ),
    "bad_eval_binding_sha256": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"eval_binding_sha256": "z" * 64})
    ),
    "bad_source_file_sha256": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"source_file_sha256": "ABCD" * 16})
    ),
    "cl_block_zero": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"cl_probe_block_number": 0})
    ),
    "same_block_flag_true_with_drift": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"same_block_all_three": True})
    ),
    "same_block_flag_false_when_equal": _mutate_wave52_section(
        _W64_TRI_TIGHT_KEEP, lambda s: s.update({"same_block_all_three": False})
    ),
    "block_drift_disagrees": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"block_drift_curve_vs_cl": 2})
    ),
    "invalid_target_curve_pool_key": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"target_curve_pool_key": "curve_weth_reth_ng"})
    ),
    "total_cells_zero": _mutate_wave52_section(
        _W64_TRI_EVAL,
        lambda s: s.update(
            {
                "total_cells": 0,
                "incumbent_win_count": 0,
                "candidate_b_win_count": 0,
                "candidate_c_win_count": 0,
                "none_profitable_count": 0,
                "cells_any_curve_beats_incumbent": 0,
            }
        ),
    ),
    "winner_counts_sum_mismatch": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"incumbent_win_count": 1})
    ),
    "winner_counts_none_mismatch": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"none_profitable_count": 2})
    ),
    "cells_beats_exceeds_curve_wins": _mutate_wave52_section(
        _W64_TRI_EVAL,
        lambda s: s.update({"incumbent_win_count": 1, "candidate_c_win_count": 3}),
    ),
    "cells_beats_zero_with_positive_gain": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"cells_any_curve_beats_incumbent": 0})
    ),
    "max_gain_nonpositive_with_beating_cells": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"max_best_curve_gain_vs_incumbent_wei": "0"})
    ),
    "max_bps_below_minus_10000": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"max_best_curve_gain_bps_of_incumbent": -10_001})
    ),
    "max_bps_positive_with_zero_beats": _mutate_wave52_section(
        _W64_TRI_EVAL,
        lambda s: s.update(
            {
                "cells_any_curve_beats_incumbent": 0,
                "max_best_curve_gain_vs_incumbent_wei": "0",
                "max_best_curve_gain_bps_of_incumbent": 100,
            }
        ),
    ),
    "bad_verdict": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"curve_adapter_contract_verdict": "deploy_now"})
    ),
    "projected_margin_gt_remaining": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"projected_post_adapter_margin_bytes": 2_430})
    ),
    "projected_margin_eq_remaining": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"projected_post_adapter_margin_bytes": 2_429})
    ),
    "eip170_remaining_gt_24576": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"eip170_executor_remaining_bytes": 24_577})
    ),
    "negative_projected_margin_non_keep_verdict": _mutate_wave52_section(
        _W64_TRI_TIGHT_KEEP,
        lambda s: s.update({"curve_adapter_contract_verdict": TRI_DEEP_VERDICT_EVAL_BYTECODE}),
    ),
    "float_max_bps": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"max_best_curve_gain_bps_of_incumbent": 3808.5})
    ),
    "nonzero_rpc_cost": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"rpc_cost_usd_micros": 1})
    ),
    "shadow_only_false": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"shadow_only": False})
    ),
    "observation_only_false": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"observation_only": False})
    ),
    "unlock_execution_eligible": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"execution_eligible": True})
    ),
    "unlock_release_permitted": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"release_permitted": True})
    ),
    "unlock_promotion_evaluated": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"promotion_evaluated": True})
    ),
    "unlock_direct_5bps_gate": _mutate_wave52_section(
        _W64_TRI_EVAL, lambda s: s.update({"counts_toward_direct_5bps_gate": True})
    ),
    "unavailable_with_nonnull_field": {
        "available": False,
        "total_cells": 6,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    },
    "unavailable_with_rogue_key": {
        "available": False,
        "rogue_key": None,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    },
}

WAVE64_FLUID_WSTETH_PROBE_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "missing_section_key": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.pop("first_hop_adapter_verdict")
    ),
    "extra_section_key": _mutate_wave52_section(_W64_FLUID_LIVE, lambda s: s.update({"rogue": 1})),
    "bad_status": _mutate_wave52_section(_W64_FLUID_LIVE, lambda s: s.update({"status": "ok"})),
    "bad_schema": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"schema": "oasis.wrong.v1"})
    ),
    "bad_report_sha256": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"report_sha256": "not-sha"})
    ),
    "bad_probe_binding_sha256": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"probe_binding_sha256": "g" * 64})
    ),
    "bad_source_file_sha256": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"source_file_sha256": "ABCD" * 16})
    ),
    "block_number_zero": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"block_number": 0})
    ),
    "zero_block_hash": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"block_hash": "0x" + "0" * 64})
    ),
    "bad_capture_mode": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"capture_mode": "mainnet_live"})
    ),
    "offline_nonzero_requests": _mutate_wave52_section(
        _W64_FLUID_STANDALONE, lambda s: s.update({"el_requests_used": 2})
    ),
    "live_wrong_requests_3": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"el_requests_used": 3})
    ),
    "live_wrong_requests_0": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"el_requests_used": 0})
    ),
    "wrong_pool_key": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"pool_key": "fluid_fake_pool"})
    ),
    "wrong_pool_address": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"pool_address": "0x" + "11" * 20})
    ),
    "fee_pips_out_of_range": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"fee_pips": 1_000_000})
    ),
    "ladder_count_zero": _mutate_wave52_section(
        _W64_FLUID_ZERO_Q, lambda s: s.update({"ladder_count": 0})
    ),
    "fluid_quotable_gt_ladder": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"fluid_quotable_count": 8})
    ),
    "crossover_gross_gt_net": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"crossover_size_gross_eth": 112})
    ),
    "crossover_net_with_null_gross": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"crossover_size_gross_eth": None})
    ),
    "cliff_sizes_unsorted": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"ekubo_depth_cliff_sizes_eth": [112, 56]})
    ),
    "cliff_sizes_below_gross_crossover": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"ekubo_depth_cliff_sizes_eth": [28]})
    ),
    "cliff_sizes_exceed_max_eth": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"ekubo_depth_cliff_sizes_eth": [10_001]})
    ),
    "impact_millibps_gt_scale": _mutate_wave52_section(
        _W64_FLUID_LIVE,
        lambda s: s.update({"max_size_fluid_price_impact_vs_1eth_millibps": 10_000_001}),
    ),
    "bad_verdict": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"first_hop_adapter_verdict": "deploy_fluid"})
    ),
    "wrong_eip170_bytes": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"eip170_executor_remaining_bytes": 2_428})
    ),
    "standalone_with_crossover": _mutate_wave52_section(
        _W64_FLUID_STANDALONE,
        lambda s: s.update({"crossover_size_eth": 56, "crossover_size_gross_eth": 56}),
    ),
    "standalone_with_non_keep_verdict": _mutate_wave52_section(
        _W64_FLUID_STANDALONE,
        lambda s: s.update({"first_hop_adapter_verdict": FLUID_VERDICT_MULTI_EXIT}),
    ),
    "zero_quotable_with_impact": _mutate_wave52_section(
        _W64_FLUID_ZERO_Q,
        lambda s: s.update({"max_size_fluid_price_impact_vs_1eth_millibps": 23}),
    ),
    "null_crossover_with_non_keep_verdict": _mutate_wave52_section(
        _W64_FLUID_LIVE,
        lambda s: s.update({"crossover_size_eth": None}),
    ),
    "zero_wsteth_with_non_keep_verdict": _mutate_wave52_section(
        _W64_FLUID_LIVE,
        lambda s: s.update({"total_available_wsteth_wei": "0"}),
    ),
    "float_fee_pips": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"fee_pips": 100.5})
    ),
    "nonzero_rpc_cost": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"rpc_cost_usd_micros": 1})
    ),
    "shadow_only_false": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"shadow_only": False})
    ),
    "observation_only_false": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"observation_only": False})
    ),
    "unlock_execution_eligible": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"execution_eligible": True})
    ),
    "unlock_release_permitted": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"release_permitted": True})
    ),
    "unlock_promotion_evaluated": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"promotion_evaluated": True})
    ),
    "unlock_direct_5bps_gate": _mutate_wave52_section(
        _W64_FLUID_LIVE, lambda s: s.update({"counts_toward_direct_5bps_gate": True})
    ),
    "unavailable_with_nonnull_field": {
        "available": False,
        "fee_pips": 100,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    },
    "unavailable_with_rogue_key": {
        "available": False,
        "rogue_key": None,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    },
}


def test_wave64_35th_36th_tri_deep_curve_and_fluid_probe_e2e_api_routes(tmp_path: Path) -> None:
    """E2E: 35th & 36th artifacts serve identically across summary/engines/reth-burn (6/6 200)."""
    assert len(_TRI_DEEP_CURVE_EVAL_SECTION_KEYS) == 32
    assert len(_FLUID_WSTETH_PROBE_SECTION_KEYS) == 31
    forecast_samples = _sample_wave62_saturn_exit_settlement_forecast_cli_artifacts()
    curve_samples = _sample_wave63_curve_venues_probe_cli_artifacts()
    sweep_samples = _sample_wave63_dual_deep_crossover_sweep_cli_artifacts()
    tri_samples = _sample_wave64_tri_deep_curve_eval_cli_artifacts()
    fluid_samples = _sample_wave64_fluid_wsteth_probe_cli_artifacts()

    forecast_path = tmp_path / "saturn_exit_forecast_32.json"
    forecast_path.write_bytes(
        canonical_json(forecast_samples["block_26759161_live_queue_bypassed"])
    )
    curve_path = tmp_path / "curve_probe_33.json"
    curve_path.write_bytes(canonical_json(curve_samples["live_3rpc_wsteth_win"]))
    sweep_path = tmp_path / "crossover_sweep_34.json"
    sweep_path.write_bytes(canonical_json(sweep_samples["live_16_to_56_eth_osaka_agreed"]))
    tri_path = tmp_path / "tri_deep_curve_eval_35.json"
    tri_path.write_bytes(canonical_json(tri_samples["cross_block_drift_plus3_eval_bytecode"]))
    fluid_path = tmp_path / "fluid_wsteth_probe_36.json"
    fluid_path.write_bytes(
        canonical_json(fluid_samples["live_2rpc_ekubo_56eth_crossover_112eth_cliff"])
    )

    run_dir = tmp_path / "radar-w64-e2e-full"
    manifest = radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_dir,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_saturn_exit_settlement_forecast_json=forecast_path,
        reth_curve_venues_probe_json=curve_path,
        reth_dual_deep_crossover_sweep_json=sweep_path,
        reth_tri_deep_curve_eval_json=tri_path,
        reth_fluid_wsteth_probe_json=fluid_path,
    )
    assert (
        manifest["reth_tri_deep_curve_eval_sha256"]
        == tri_samples["cross_block_drift_plus3_eval_bytecode"]["report_sha256"]
    )
    assert (
        manifest["reth_fluid_wsteth_probe_sha256"]
        == fluid_samples["live_2rpc_ekubo_56eth_crossover_112eth_cliff"]["report_sha256"]
    )

    with _radar_client(tmp_path, run_dir) as client:
        responses = {route: client.get(route) for route in RADAR_ROUTES}
        for route, resp in responses.items():
            assert resp.status_code == 200, route
        summary_j = responses["/api/v1/radar/summary"].json()
        engines_j = responses["/api/v1/radar/engines"].json()["engines"]
        reth_j = responses["/api/v1/radar/reth-burn"].json()

        for key in ("reth_tri_deep_curve_eval", "reth_fluid_wsteth_probe"):
            assert summary_j[key] == engines_j[key] == reth_j[key]

        tsec = reth_j["reth_tri_deep_curve_eval"]
        assert tsec["available"] is True
        assert tsec["schema"] == TRI_DEEP_CURVE_EVAL_SCHEMA
        assert tsec["curve_adapter_contract_verdict"] == TRI_DEEP_VERDICT_EVAL_BYTECODE
        assert tsec["same_block_all_three"] is False
        assert tsec["block_drift_curve_vs_cl"] == 3
        assert tsec["eip170_executor_remaining_bytes"] == TRI_DEEP_CURVE_EIP170_MARGIN_BYTES
        assert tsec["projected_post_adapter_margin_bytes"] == TRI_DEEP_CURVE_PROJECTED_MARGIN_BYTES
        assert tsec["rpc_cost_usd_micros"] == 0
        assert tsec["execution_eligible"] is False
        assert tsec["release_permitted"] is False
        assert tsec["promotion_evaluated"] is False
        assert tsec["counts_toward_direct_5bps_gate"] is False

        fsec = reth_j["reth_fluid_wsteth_probe"]
        assert fsec["available"] is True
        assert fsec["schema"] == FLUID_WSTETH_PROBE_SCHEMA
        assert fsec["pool_key"] == FLUID_WSTETH_ETH_POOL_KEY
        assert fsec["pool_address"] == FLUID_WSTETH_ETH_POOL_ADDRESS
        assert fsec["el_requests_used"] == 2
        assert fsec["crossover_size_eth"] == 56
        assert fsec["ekubo_depth_cliff_sizes_eth"] == [112]
        assert fsec["first_hop_adapter_verdict"] == FLUID_VERDICT_MULTI_EXIT
        assert fsec["eip170_executor_remaining_bytes"] == FLUID_WSTETH_EIP170_MARGIN_BYTES
        assert fsec["rpc_cost_usd_micros"] == 0
        assert fsec["execution_eligible"] is False
        assert fsec["release_permitted"] is False
        assert fsec["promotion_evaluated"] is False
        assert fsec["counts_toward_direct_5bps_gate"] is False

    for tri_name in ("bottleneck_after_fluid_firsthop", "same_block_tight_eip170_keep"):
        tp = tmp_path / f"tri_e2e_{tri_name}.json"
        tp.write_bytes(canonical_json(tri_samples[tri_name]))
        out_v = tmp_path / f"radar-w64-e2e-tri-{tri_name}"
        radar_cli.run_radar(
            mode="synthetic",
            out_dir=out_v,
            now_ms=NOW_MS,
            bench_iters=5,
            reth_tri_deep_curve_eval_json=tp,
        )
        with _radar_client(tmp_path, out_v) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 200, (tri_name, route)

    for fl_name in (
        "live_2rpc_immediate_crossover",
        "offline_standalone_no_ekubo",
        "offline_zero_quotable",
    ):
        fp = tmp_path / f"fluid_e2e_{fl_name}.json"
        fp.write_bytes(canonical_json(fluid_samples[fl_name]))
        out_v = tmp_path / f"radar-w64-e2e-fluid-{fl_name}"
        radar_cli.run_radar(
            mode="synthetic",
            out_dir=out_v,
            now_ms=NOW_MS,
            bench_iters=5,
            reth_fluid_wsteth_probe_json=fp,
        )
        with _radar_client(tmp_path, out_v) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 200, (fl_name, route)

    # Legacy 40-key, 41-key, and 43-key manifest backward compatibility.
    for leg_name, leg_kwargs in (
        ("legacy-40key", {}),
        ("legacy-41key", {"reth_saturn_exit_settlement_forecast_json": forecast_path}),
        (
            "legacy-43key",
            {
                "reth_saturn_exit_settlement_forecast_json": forecast_path,
                "reth_curve_venues_probe_json": curve_path,
                "reth_dual_deep_crossover_sweep_json": sweep_path,
            },
        ),
    ):
        run_leg = tmp_path / f"radar-w64-{leg_name}"
        radar_cli.run_radar(
            mode="synthetic",
            out_dir=run_leg,
            now_ms=NOW_MS,
            bench_iters=5,
            **leg_kwargs,
        )
        with _radar_client(tmp_path, run_leg) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 200, (leg_name, route)
            reth_leg = client.get("/api/v1/radar/reth-burn").json()
            assert "reth_tri_deep_curve_eval" not in reth_leg
            assert "reth_fluid_wsteth_probe" not in reth_leg

    unavail_report = _v2_report()
    unavail_sentinel = {
        "available": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    unavail_report["reth_tri_deep_curve_eval"] = dict(unavail_sentinel)
    unavail_report["reth_fluid_wsteth_probe"] = dict(unavail_sentinel)
    unavail_dir, _ = _write_radar_bundle(
        tmp_path / "radar-w64-unavail-null-manifest",
        unavail_report,
        manifest_overrides={
            "reth_tri_deep_curve_eval_sha256": None,
            "reth_fluid_wsteth_probe_sha256": None,
        },
    )
    with _radar_client(tmp_path, unavail_dir) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200, route
        reth_u = client.get("/api/v1/radar/reth-burn").json()
        assert reth_u["reth_tri_deep_curve_eval"]["available"] is False
        assert set(reth_u["reth_tri_deep_curve_eval"]) == _TRI_DEEP_CURVE_EVAL_SECTION_KEYS
        assert reth_u["reth_fluid_wsteth_probe"]["available"] is False
        assert set(reth_u["reth_fluid_wsteth_probe"]) == _FLUID_WSTETH_PROBE_SECTION_KEYS

    assert _build_reth_tri_deep_curve_eval(_W64_TRI_EVAL) == _W64_TRI_EVAL
    assert _build_reth_fluid_wsteth_probe(_W64_FLUID_LIVE) == _W64_FLUID_LIVE


@pytest.mark.parametrize("case", sorted(WAVE64_TRI_DEEP_CURVE_EVAL_CORRUPT_CASES))
def test_wave64_tri_deep_curve_eval_corrupt_sections_fail_closed_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    """Manifest-resealed semantic tampers on 35th MUST return HTTP 503 across all 6 routes."""
    assert len(WAVE64_TRI_DEEP_CURVE_EVAL_CORRUPT_CASES) >= 35
    corrupt_sec = WAVE64_TRI_DEEP_CURVE_EVAL_CORRUPT_CASES[case]
    report = _v2_report()
    report["reth_tri_deep_curve_eval"] = corrupt_sec
    manifest_overrides: dict[str, Any] = {}
    if isinstance(corrupt_sec.get("report_sha256"), str):
        manifest_overrides["reth_tri_deep_curve_eval_sha256"] = corrupt_sec["report_sha256"]
    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w64-tri-{case}",
        report,
        manifest_overrides=manifest_overrides,
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503, (case, route)
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


@pytest.mark.parametrize("case", sorted(WAVE64_FLUID_WSTETH_PROBE_CORRUPT_CASES))
def test_wave64_fluid_wsteth_probe_corrupt_sections_fail_closed_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    """Manifest-resealed semantic tampers on 36th MUST return HTTP 503 across all 6 routes."""
    assert len(WAVE64_FLUID_WSTETH_PROBE_CORRUPT_CASES) >= 40
    corrupt_sec = WAVE64_FLUID_WSTETH_PROBE_CORRUPT_CASES[case]
    report = _v2_report()
    report["reth_fluid_wsteth_probe"] = corrupt_sec
    manifest_overrides: dict[str, Any] = {}
    if isinstance(corrupt_sec.get("report_sha256"), str):
        manifest_overrides["reth_fluid_wsteth_probe_sha256"] = corrupt_sec["report_sha256"]
    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w64-fluid-{case}",
        report,
        manifest_overrides=manifest_overrides,
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503, (case, route)
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def test_wave64_raw_manifest_digest_and_null_conflict_fail_closed_all_six_routes(
    tmp_path: Path,
) -> None:
    """Raw tampers, digest mismatches, orphans, and null-on-available fail closed 6/6."""
    report = _v2_report()
    report["reth_tri_deep_curve_eval"] = copy.deepcopy(_W64_TRI_EVAL)
    report["reth_fluid_wsteth_probe"] = copy.deepcopy(_W64_FLUID_LIVE)
    base_manifest = {
        "reth_tri_deep_curve_eval_sha256": _W64_TRI_EVAL["report_sha256"],
        "reth_fluid_wsteth_probe_sha256": _W64_FLUID_LIVE["report_sha256"],
    }

    run_raw, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w64-raw",
        report,
        manifest_overrides=base_manifest,
    )
    raw_bytes = (run_raw / "radar_report.json").read_bytes()
    tampered = raw_bytes.replace(
        b'"ekubo_baseline_available":true',
        b'"ekubo_baseline_available":false',
    )
    assert tampered != raw_bytes
    (run_raw / "radar_report.json").write_bytes(tampered)
    with _radar_client(tmp_path, run_raw) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 503, route

    for bad_key in ("reth_tri_deep_curve_eval_sha256", "reth_fluid_wsteth_probe_sha256"):
        bad_manifest = {**base_manifest, bad_key: "f" * 64}
        run_bad, _ = _write_radar_bundle(
            tmp_path / f"radar-bad-w64-sha-{bad_key}",
            report,
            manifest_overrides=bad_manifest,
        )
        with _radar_client(tmp_path, run_bad) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 503, (bad_key, route)

    for null_key in ("reth_tri_deep_curve_eval_sha256", "reth_fluid_wsteth_probe_sha256"):
        bad_manifest = {**base_manifest, null_key: None}
        run_null, _ = _write_radar_bundle(
            tmp_path / f"radar-bad-w64-null-avail-{null_key}",
            report,
            manifest_overrides=bad_manifest,
        )
        with _radar_client(tmp_path, run_null) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 503, (null_key, route)

    for orphan_key, digest_val in base_manifest.items():
        run_orphan, _ = _write_radar_bundle(
            tmp_path / f"radar-bad-w64-orphan-{orphan_key}",
            _v2_report(),
            manifest_overrides={orphan_key: digest_val},
        )
        with _radar_client(tmp_path, run_orphan) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 503, (orphan_key, route)


# ---------------------------------------------------------------------------
# Wave 65 Track 2: 37th (`reth_tri_deep_fluid_disjoint`) & 38th (`reth_tri_deep_3tx_shadow_bundle`)
# ---------------------------------------------------------------------------


def _sample_wave65_tri_deep_fluid_disjoint_cli_artifacts() -> dict[str, dict[str, Any]]:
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

    return {
        "live_same_block_companion_verdict": live_companion,
        "offline_cross_block_monolithic_expanded": offline_monolithic,
        "offline_keep_2tx_only": offline_keep,
    }


def _sample_wave65_tri_deep_3tx_shadow_bundle_cli_artifacts() -> dict[str, dict[str, Any]]:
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

    return {
        "fluid_disjoint_reverse_waterfall": fluid_rw,
        "fluid_disjoint_proportional": fluid_prop,
        "shared_ekubo_reverse_waterfall": shared_rw,
        "zero_bribe_fluid_disjoint": zero_bribe,
    }


_W65_DISJOINT_CLI_CACHE: dict[str, dict[str, Any]] = {}
_W65_PBS3_CLI_CACHE: dict[str, dict[str, Any]] = {}


def _valid_reth_tri_deep_fluid_disjoint(
    *, variant: str = "live_same_block_companion_verdict"
) -> dict[str, Any]:
    if not _W65_DISJOINT_CLI_CACHE:
        _W65_DISJOINT_CLI_CACHE.update(_sample_wave65_tri_deep_fluid_disjoint_cli_artifacts())
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"tri_disjoint_{variant}.json"
        path.write_bytes(canonical_json(_W65_DISJOINT_CLI_CACHE[variant]))
        return radar_cli._ingest_reth_tri_deep_fluid_disjoint(path)


def _valid_reth_tri_deep_3tx_shadow_bundle(
    *, variant: str = "fluid_disjoint_reverse_waterfall"
) -> dict[str, Any]:
    if not _W65_PBS3_CLI_CACHE:
        _W65_PBS3_CLI_CACHE.update(_sample_wave65_tri_deep_3tx_shadow_bundle_cli_artifacts())
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"tri_3tx_pbs_{variant}.json"
        path.write_bytes(canonical_json(_W65_PBS3_CLI_CACHE[variant]))
        return radar_cli._ingest_reth_tri_deep_3tx_shadow_bundle(path)


_W65_DISJOINT_LIVE = _valid_reth_tri_deep_fluid_disjoint(
    variant="live_same_block_companion_verdict"
)
_W65_DISJOINT_MONO = _valid_reth_tri_deep_fluid_disjoint(
    variant="offline_cross_block_monolithic_expanded"
)
_W65_DISJOINT_KEEP = _valid_reth_tri_deep_fluid_disjoint(variant="offline_keep_2tx_only")
_W65_PBS3_FLUID_RW = _valid_reth_tri_deep_3tx_shadow_bundle(
    variant="fluid_disjoint_reverse_waterfall"
)
_W65_PBS3_FLUID_PROP = _valid_reth_tri_deep_3tx_shadow_bundle(variant="fluid_disjoint_proportional")
_W65_PBS3_SHARED_RW = _valid_reth_tri_deep_3tx_shadow_bundle(
    variant="shared_ekubo_reverse_waterfall"
)
_W65_PBS3_ZERO = _valid_reth_tri_deep_3tx_shadow_bundle(variant="zero_bribe_fluid_disjoint")

WAVE65_TRI_DEEP_FLUID_DISJOINT_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "missing_section_key": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.pop("eip170_architecture_verdict")
    ),
    "extra_section_key": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"rogue": 1})
    ),
    "bad_status": _mutate_wave52_section(_W65_DISJOINT_LIVE, lambda s: s.update({"status": "ok"})),
    "bad_schema": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"schema": "oasis.wrong.v1"})
    ),
    "bad_report_sha256": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"report_sha256": "not-sha"})
    ),
    "bad_eval_binding_sha256": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"eval_binding_sha256": "z" * 64})
    ),
    "bad_source_file_sha256": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"source_file_sha256": "ABCD" * 16})
    ),
    "bad_capture_mode": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"capture_mode": "mainnet_live"})
    ),
    "live_zero_rpc_requests": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"rpc_requests_used": 0})
    ),
    "offline_nonzero_rpc_requests": _mutate_wave52_section(
        _W65_DISJOINT_MONO, lambda s: s.update({"rpc_requests_used": 1})
    ),
    "cl_block_zero": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"cl_probe_block_number": 0})
    ),
    "same_block_false_with_zero_drift": _mutate_wave52_section(
        _W65_DISJOINT_KEEP, lambda s: s.update({"same_block_all_four": False})
    ),
    "same_block_true_with_nonzero_drift": _mutate_wave52_section(
        _W65_DISJOINT_MONO, lambda s: s.update({"same_block_all_four": True})
    ),
    "live_same_block_with_drift": _mutate_wave52_section(
        _W65_DISJOINT_LIVE,
        lambda s: s.update({"same_block_all_four": False, "max_block_drift": 1}),
    ),
    "disjoint_verified_false": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"candidate_d_disjoint_pools_verified": False})
    ),
    "unique_pool_count_four": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"candidate_d_unique_pool_count": 4})
    ),
    "shared_pool_count_nonzero": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"candidate_d_shared_pool_count": 1})
    ),
    "total_cells_zero": _mutate_wave52_section(
        _W65_DISJOINT_LIVE,
        lambda s: s.update(
            {
                "total_cells": 0,
                "incumbent_win_count": 0,
                "candidate_b_win_count": 0,
                "candidate_c_win_count": 0,
                "candidate_d_win_count": 0,
                "none_profitable_count": 0,
                "cells_candidate_d_beats_incumbent": 0,
                "cells_candidate_d_beats_candidate_c": 0,
            }
        ),
    ),
    "winner_sum_mismatch_plus1": _mutate_wave52_section(
        _W65_DISJOINT_LIVE,
        lambda s: s.update({"incumbent_win_count": s["incumbent_win_count"] + 1}),
    ),
    "winner_sum_mismatch_none": _mutate_wave52_section(
        _W65_DISJOINT_LIVE,
        lambda s: s.update({"none_profitable_count": s["none_profitable_count"] + 1}),
    ),
    "d_beats_inc_exceeds_non_inc_wins": _mutate_wave52_section(
        _W65_DISJOINT_LIVE,
        lambda s: s.update(
            {
                "incumbent_win_count": s["total_cells"],
                "candidate_b_win_count": 0,
                "candidate_c_win_count": 0,
                "candidate_d_win_count": 0,
                "none_profitable_count": 0,
            }
        ),
    ),
    "d_beats_c_exceeds_non_c_wins": _mutate_wave52_section(
        _W65_DISJOINT_LIVE,
        lambda s: s.update(
            {
                "incumbent_win_count": 0,
                "candidate_b_win_count": 0,
                "candidate_c_win_count": s["total_cells"],
                "candidate_d_win_count": 0,
                "none_profitable_count": 0,
            }
        ),
    ),
    "max_d_inc_sign_conflict_zero": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"max_candidate_d_gain_vs_incumbent_wei": "0"})
    ),
    "max_d_c_sign_conflict_zero": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"max_candidate_d_gain_vs_candidate_c_wei": "0"})
    ),
    "max_d_bps_positive_with_zero_beats": _mutate_wave52_section(
        _W65_DISJOINT_LIVE,
        lambda s: s.update(
            {
                "cells_candidate_d_beats_incumbent": 0,
                "max_candidate_d_gain_vs_incumbent_wei": "0",
                "max_candidate_d_gain_vs_incumbent_bps": 100,
            }
        ),
    ),
    "max_d_bps_below_minus_10000": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"max_candidate_d_gain_vs_incumbent_bps": -10_001})
    ),
    "invalid_arch_verdict": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"eip170_architecture_verdict": "deploy_now"})
    ),
    "monolithic_margin_out_of_bounds": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"monolithic_post_margin_bytes": 24_576})
    ),
    "companion_margin_out_of_bounds": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"companion_post_margin_bytes": 24_576})
    ),
    "negative_monolithic_with_monolithic_verdict": _mutate_wave52_section(
        _W65_DISJOINT_MONO, lambda s: s.update({"monolithic_post_margin_bytes": -1})
    ),
    "negative_companion_with_companion_verdict": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"companion_post_margin_bytes": -1})
    ),
    "monolithic_verdict_without_d_beats_c": _mutate_wave52_section(
        _W65_DISJOINT_MONO,
        lambda s: s.update(
            {
                "cells_candidate_d_beats_candidate_c": 0,
                "max_candidate_d_gain_vs_candidate_c_wei": "0",
            }
        ),
    ),
    "all_none_profitable_with_non_keep_verdict": _mutate_wave52_section(
        _W65_DISJOINT_LIVE,
        lambda s: s.update(
            {
                "incumbent_win_count": 0,
                "candidate_b_win_count": 0,
                "candidate_c_win_count": 0,
                "candidate_d_win_count": 0,
                "none_profitable_count": s["total_cells"],
                "cells_candidate_d_beats_incumbent": 0,
                "cells_candidate_d_beats_candidate_c": 0,
                "max_candidate_d_gain_vs_incumbent_wei": "0",
                "max_candidate_d_gain_vs_incumbent_bps": None,
                "max_candidate_d_gain_vs_candidate_c_wei": "0",
            }
        ),
    ),
    "float_drift": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"max_block_drift": 0.0})
    ),
    "shadow_only_false": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"shadow_only": False})
    ),
    "observation_only_false": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"observation_only": False})
    ),
    "nonzero_rpc_cost": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"rpc_cost_usd_micros": 1})
    ),
    "unlock_execution_eligible": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"execution_eligible": True})
    ),
    "unlock_release_permitted": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"release_permitted": True})
    ),
    "unlock_promotion_evaluated": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"promotion_evaluated": True})
    ),
    "unlock_direct_gate": _mutate_wave52_section(
        _W65_DISJOINT_LIVE, lambda s: s.update({"counts_toward_direct_5bps_gate": True})
    ),
    "unavailable_with_non_null_field": {
        "available": False,
        "total_cells": 6,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    },
}

WAVE65_TRI_DEEP_3TX_SHADOW_BUNDLE_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "missing_section_key": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.pop("spec_sha256")
    ),
    "extra_section_key": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"rogue": 1})
    ),
    "bad_status": _mutate_wave52_section(_W65_PBS3_FLUID_RW, lambda s: s.update({"status": "ok"})),
    "bad_schema": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"schema": "oasis.wrong.v1"})
    ),
    "bad_report_sha256": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"report_sha256": "not-sha"})
    ),
    "bad_spec_sha256": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"spec_sha256": "z" * 64})
    ),
    "bad_source_file_sha256": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"source_file_sha256": "ABCD" * 16})
    ),
    "invalid_architecture_mode": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"architecture_mode": "tri_deep_unknown"})
    ),
    "invalid_bribe_policy": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"bribe_policy": "yolo_all_in"})
    ),
    "builder_count_zero": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"builder_count": 0})
    ),
    "builder_count_five": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"builder_count": 5})
    ),
    "tx_count_two": _mutate_wave52_section(_W65_PBS3_FLUID_RW, lambda s: s.update({"tx_count": 2})),
    "tx_count_four": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"tx_count": 4})
    ),
    "self_bid_collision_nonzero": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"self_bid_collisions_admitted": 1})
    ),
    "sequential_depletion_false": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"sequential_depletion_accounted": False})
    ),
    "fluid_mode_disjoint_false": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"all_legs_pool_disjoint": False})
    ),
    "fluid_mode_unique_pools_four": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"unique_pool_count": 4})
    ),
    "fluid_mode_overlap_one": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"pool_overlap_count": 1})
    ),
    "fluid_mode_null_fluid_gain": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"fluid_disjoint_net_gain_vs_shared_wei": None})
    ),
    "shared_mode_disjoint_true": _mutate_wave52_section(
        _W65_PBS3_SHARED_RW, lambda s: s.update({"all_legs_pool_disjoint": True})
    ),
    "shared_mode_unique_pools_five": _mutate_wave52_section(
        _W65_PBS3_SHARED_RW, lambda s: s.update({"unique_pool_count": 5})
    ),
    "shared_mode_overlap_zero": _mutate_wave52_section(
        _W65_PBS3_SHARED_RW, lambda s: s.update({"pool_overlap_count": 0})
    ),
    "shared_mode_non_null_fluid_gain": _mutate_wave52_section(
        _W65_PBS3_SHARED_RW, lambda s: s.update({"fluid_disjoint_net_gain_vs_shared_wei": "100"})
    ),
    "conservation_1wei_drift_bribe": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW,
        lambda s: s.update(
            {"total_policy_bribe_wei": str(int(s["total_policy_bribe_wei"], 10) + 1)}
        ),
    ),
    "conservation_1wei_drift_after": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW,
        lambda s: s.update(
            {
                "combined_net_profit_after_bribe_wei": str(
                    int(s["combined_net_profit_after_bribe_wei"], 10) + 1
                )
            }
        ),
    ),
    "negative_net_before_bribe": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"combined_net_before_bribe_wei": "-1"})
    ),
    "final_tx3_share_above_10000": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"final_tx3_bribe_share_bps": 10_001})
    ),
    "lift_bps_above_10000": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"bribe_concentration_lift_bps": 10_001})
    ),
    "lift_bps_negative": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"bribe_concentration_lift_bps": -1})
    ),
    "zero_bribe_nonzero_tx3_share": _mutate_wave52_section(
        _W65_PBS3_ZERO, lambda s: s.update({"final_tx3_bribe_share_bps": 1})
    ),
    "zero_bribe_nonzero_lift": _mutate_wave52_section(
        _W65_PBS3_ZERO, lambda s: s.update({"bribe_concentration_lift_bps": 1})
    ),
    "reverse_waterfall_share_below_lift": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW,
        lambda s: s.update({"final_tx3_bribe_share_bps": 100, "bribe_concentration_lift_bps": 200}),
    ),
    "proportional_share_plus_lift_exceeds_10000": _mutate_wave52_section(
        _W65_PBS3_FLUID_PROP,
        lambda s: s.update(
            {"final_tx3_bribe_share_bps": 8_000, "bribe_concentration_lift_bps": 2_001}
        ),
    ),
    "total_gas_too_small": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"total_gas_used": 2})
    ),
    "float_total_gas": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"total_gas_used": 968_455.0})
    ),
    "shadow_only_false": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"shadow_only": False})
    ),
    "observation_only_false": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"observation_only": False})
    ),
    "unsigned_only_false": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"unsigned_only": False})
    ),
    "raw_signed_tx_present_true": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"raw_signed_tx_present": True})
    ),
    "broadcast_attempted_true": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"broadcast_attempted": True})
    ),
    "nonzero_rpc_cost": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"rpc_cost_usd_micros": 1})
    ),
    "unlock_execution_eligible": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"execution_eligible": True})
    ),
    "unlock_release_permitted": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"release_permitted": True})
    ),
    "unlock_promotion_evaluated": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"promotion_evaluated": True})
    ),
    "unlock_direct_gate": _mutate_wave52_section(
        _W65_PBS3_FLUID_RW, lambda s: s.update({"counts_toward_direct_5bps_gate": True})
    ),
    "unavailable_with_non_null_field": {
        "available": False,
        "tx_count": 3,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    },
}


def test_wave65_37th_38th_disjoint_and_3tx_pbs_api_e2e_and_legacy_manifest_compat(
    tmp_path: Path,
) -> None:
    """Wave 65 E2E: CLI -> 47-key manifest -> FastAPI 6/6 routes + legacy 40/41/43/45 compat."""
    assert len(_TRI_DEEP_FLUID_DISJOINT_SECTION_KEYS) == 36
    assert len(_TRI_DEEP_3TX_SHADOW_BUNDLE_SECTION_KEYS) == 32
    forecast_samples = _sample_wave62_saturn_exit_settlement_forecast_cli_artifacts()
    curve_samples = _sample_wave63_curve_venues_probe_cli_artifacts()
    sweep_samples = _sample_wave63_dual_deep_crossover_sweep_cli_artifacts()
    tri_samples = _sample_wave64_tri_deep_curve_eval_cli_artifacts()
    fluid_samples = _sample_wave64_fluid_wsteth_probe_cli_artifacts()
    disjoint_samples = _sample_wave65_tri_deep_fluid_disjoint_cli_artifacts()
    pbs3_samples = _sample_wave65_tri_deep_3tx_shadow_bundle_cli_artifacts()

    forecast_path = tmp_path / "forecast_32.json"
    forecast_path.write_bytes(
        canonical_json(forecast_samples["block_26759161_live_queue_bypassed"])
    )
    curve_path = tmp_path / "curve_33.json"
    curve_path.write_bytes(canonical_json(curve_samples["live_3rpc_wsteth_win"]))
    sweep_path = tmp_path / "sweep_34.json"
    sweep_path.write_bytes(canonical_json(sweep_samples["live_16_to_56_eth_osaka_agreed"]))
    tri_path = tmp_path / "tri_35.json"
    tri_path.write_bytes(canonical_json(tri_samples["cross_block_drift_plus3_eval_bytecode"]))
    fluid_path = tmp_path / "fluid_36.json"
    fluid_path.write_bytes(
        canonical_json(fluid_samples["live_2rpc_ekubo_56eth_crossover_112eth_cliff"])
    )
    disjoint_path = tmp_path / "disjoint_37.json"
    disjoint_path.write_bytes(canonical_json(disjoint_samples["live_same_block_companion_verdict"]))
    pbs3_path = tmp_path / "pbs3_38.json"
    pbs3_path.write_bytes(canonical_json(pbs3_samples["fluid_disjoint_reverse_waterfall"]))

    run_dir = tmp_path / "radar-w65-e2e-live"
    manifest = radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_dir,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_saturn_exit_settlement_forecast_json=forecast_path,
        reth_curve_venues_probe_json=curve_path,
        reth_dual_deep_crossover_sweep_json=sweep_path,
        reth_tri_deep_curve_eval_json=tri_path,
        reth_fluid_wsteth_probe_json=fluid_path,
        reth_tri_deep_fluid_disjoint_json=disjoint_path,
        reth_tri_deep_3tx_shadow_bundle_json=pbs3_path,
    )
    assert (
        manifest["reth_tri_deep_fluid_disjoint_sha256"]
        == disjoint_samples["live_same_block_companion_verdict"]["report_sha256"]
    )
    assert (
        manifest["reth_tri_deep_3tx_shadow_bundle_sha256"]
        == pbs3_samples["fluid_disjoint_reverse_waterfall"]["report_sha256"]
    )

    with _radar_client(tmp_path, run_dir) as client:
        responses = {route: client.get(route) for route in RADAR_ROUTES}
        for route, resp in responses.items():
            assert resp.status_code == 200, route
        summary = responses["/api/v1/radar/summary"].json()
        engines = responses["/api/v1/radar/engines"].json()["engines"]
        reth = responses["/api/v1/radar/reth-burn"].json()

        for key in ("reth_tri_deep_fluid_disjoint", "reth_tri_deep_3tx_shadow_bundle"):
            assert summary[key] == engines[key] == reth[key]
            assert summary[key]["available"] is True
            assert summary[key]["execution_eligible"] is False
            assert summary[key]["release_permitted"] is False
            assert summary[key]["promotion_evaluated"] is False
            assert summary[key]["counts_toward_direct_5bps_gate"] is False
            assert summary[key]["rpc_cost_usd_micros"] == 0
            assert summary[key]["shadow_only"] is True
            assert summary[key]["observation_only"] is True

        d_out = reth["reth_tri_deep_fluid_disjoint"]
        assert d_out["schema"] == TRI_DEEP_FLUID_DISJOINT_SCHEMA
        assert d_out["same_block_all_four"] is True
        assert d_out["max_block_drift"] == 0
        assert d_out["candidate_d_disjoint_pools_verified"] is True
        assert d_out["candidate_d_unique_pool_count"] == 5
        assert d_out["candidate_d_shared_pool_count"] == 0
        assert d_out["eip170_architecture_verdict"] == TRI_DISJOINT_VERDICT_COMPANION

        b_out = reth["reth_tri_deep_3tx_shadow_bundle"]
        assert b_out["schema"] == TRI_DEEP_3TX_SHADOW_BUNDLE_SCHEMA
        assert b_out["tx_count"] == 3
        assert b_out["builder_count"] == 4
        assert b_out["unsigned_only"] is True
        assert b_out["raw_signed_tx_present"] is False
        assert b_out["broadcast_attempted"] is False
        assert int(b_out["combined_net_before_bribe_wei"], 10) == (
            int(b_out["total_policy_bribe_wei"], 10)
            + int(b_out["combined_net_profit_after_bribe_wei"], 10)
        )

    for dis_name in ("offline_cross_block_monolithic_expanded", "offline_keep_2tx_only"):
        dp = tmp_path / f"dis_e2e_{dis_name}.json"
        dp.write_bytes(canonical_json(disjoint_samples[dis_name]))
        out_v = tmp_path / f"radar-w65-e2e-dis-{dis_name}"
        radar_cli.run_radar(
            mode="synthetic",
            out_dir=out_v,
            now_ms=NOW_MS,
            bench_iters=5,
            reth_tri_deep_fluid_disjoint_json=dp,
        )
        with _radar_client(tmp_path, out_v) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 200, (dis_name, route)

    for pbs_name in (
        "fluid_disjoint_proportional",
        "shared_ekubo_reverse_waterfall",
        "zero_bribe_fluid_disjoint",
    ):
        bp = tmp_path / f"pbs3_e2e_{pbs_name}.json"
        bp.write_bytes(canonical_json(pbs3_samples[pbs_name]))
        out_v = tmp_path / f"radar-w65-e2e-pbs3-{pbs_name}"
        radar_cli.run_radar(
            mode="synthetic",
            out_dir=out_v,
            now_ms=NOW_MS,
            bench_iters=5,
            reth_tri_deep_3tx_shadow_bundle_json=bp,
        )
        with _radar_client(tmp_path, out_v) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 200, (pbs_name, route)

    # Legacy 40-key, 41-key, 43-key, and 45-key manifest backward compatibility.
    for leg_name, leg_kwargs in (
        ("legacy-40key", {}),
        ("legacy-41key", {"reth_saturn_exit_settlement_forecast_json": forecast_path}),
        (
            "legacy-43key",
            {
                "reth_saturn_exit_settlement_forecast_json": forecast_path,
                "reth_curve_venues_probe_json": curve_path,
                "reth_dual_deep_crossover_sweep_json": sweep_path,
            },
        ),
        (
            "legacy-45key",
            {
                "reth_saturn_exit_settlement_forecast_json": forecast_path,
                "reth_curve_venues_probe_json": curve_path,
                "reth_dual_deep_crossover_sweep_json": sweep_path,
                "reth_tri_deep_curve_eval_json": tri_path,
                "reth_fluid_wsteth_probe_json": fluid_path,
            },
        ),
    ):
        run_leg = tmp_path / f"radar-w65-{leg_name}"
        radar_cli.run_radar(
            mode="synthetic",
            out_dir=run_leg,
            now_ms=NOW_MS,
            bench_iters=5,
            **leg_kwargs,
        )
        with _radar_client(tmp_path, run_leg) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 200, (leg_name, route)
            reth_leg = client.get("/api/v1/radar/reth-burn").json()
            assert "reth_tri_deep_fluid_disjoint" not in reth_leg
            assert "reth_tri_deep_3tx_shadow_bundle" not in reth_leg

    unavail_report = _v2_report()
    unavail_sentinel = {
        "available": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    unavail_report["reth_tri_deep_fluid_disjoint"] = dict(unavail_sentinel)
    unavail_report["reth_tri_deep_3tx_shadow_bundle"] = dict(unavail_sentinel)
    unavail_dir, _ = _write_radar_bundle(
        tmp_path / "radar-w65-unavail-null-manifest",
        unavail_report,
        manifest_overrides={
            "reth_tri_deep_fluid_disjoint_sha256": None,
            "reth_tri_deep_3tx_shadow_bundle_sha256": None,
        },
    )
    with _radar_client(tmp_path, unavail_dir) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200, route
        reth_u = client.get("/api/v1/radar/reth-burn").json()
        assert reth_u["reth_tri_deep_fluid_disjoint"]["available"] is False
        assert set(reth_u["reth_tri_deep_fluid_disjoint"]) == (
            _TRI_DEEP_FLUID_DISJOINT_SECTION_KEYS
        )
        assert reth_u["reth_tri_deep_3tx_shadow_bundle"]["available"] is False
        assert set(reth_u["reth_tri_deep_3tx_shadow_bundle"]) == (
            _TRI_DEEP_3TX_SHADOW_BUNDLE_SECTION_KEYS
        )

    assert _build_reth_tri_deep_fluid_disjoint(_W65_DISJOINT_LIVE) == _W65_DISJOINT_LIVE
    assert _build_reth_tri_deep_3tx_shadow_bundle(_W65_PBS3_FLUID_RW) == _W65_PBS3_FLUID_RW


@pytest.mark.parametrize("case", sorted(WAVE65_TRI_DEEP_FLUID_DISJOINT_CORRUPT_CASES))
def test_wave65_tri_deep_fluid_disjoint_corrupt_sections_fail_closed_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    """Manifest-resealed semantic tampers on 37th MUST return HTTP 503 across all 6 routes."""
    assert len(WAVE65_TRI_DEEP_FLUID_DISJOINT_CORRUPT_CASES) >= 40
    corrupt_sec = WAVE65_TRI_DEEP_FLUID_DISJOINT_CORRUPT_CASES[case]
    report = _v2_report()
    report["reth_tri_deep_fluid_disjoint"] = corrupt_sec
    manifest_overrides: dict[str, Any] = {}
    if isinstance(corrupt_sec.get("report_sha256"), str):
        manifest_overrides["reth_tri_deep_fluid_disjoint_sha256"] = corrupt_sec["report_sha256"]
    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w65-disjoint-{case}",
        report,
        manifest_overrides=manifest_overrides,
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503, (case, route)
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


@pytest.mark.parametrize("case", sorted(WAVE65_TRI_DEEP_3TX_SHADOW_BUNDLE_CORRUPT_CASES))
def test_wave65_tri_deep_3tx_shadow_bundle_corrupt_sections_fail_closed_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    """Manifest-resealed semantic tampers on 38th MUST return HTTP 503 across all 6 routes."""
    assert len(WAVE65_TRI_DEEP_3TX_SHADOW_BUNDLE_CORRUPT_CASES) >= 45
    corrupt_sec = WAVE65_TRI_DEEP_3TX_SHADOW_BUNDLE_CORRUPT_CASES[case]
    report = _v2_report()
    report["reth_tri_deep_3tx_shadow_bundle"] = corrupt_sec
    manifest_overrides: dict[str, Any] = {}
    if isinstance(corrupt_sec.get("report_sha256"), str):
        manifest_overrides["reth_tri_deep_3tx_shadow_bundle_sha256"] = corrupt_sec["report_sha256"]
    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w65-pbs3-{case}",
        report,
        manifest_overrides=manifest_overrides,
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503, (case, route)
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def test_wave65_raw_manifest_digest_and_null_conflict_fail_closed_all_six_routes(
    tmp_path: Path,
) -> None:
    """Raw tampers, digest mismatches, orphans, and null-on-available fail closed 6/6."""
    report = _v2_report()
    report["reth_tri_deep_fluid_disjoint"] = copy.deepcopy(_W65_DISJOINT_LIVE)
    report["reth_tri_deep_3tx_shadow_bundle"] = copy.deepcopy(_W65_PBS3_FLUID_RW)
    base_manifest = {
        "reth_tri_deep_fluid_disjoint_sha256": _W65_DISJOINT_LIVE["report_sha256"],
        "reth_tri_deep_3tx_shadow_bundle_sha256": _W65_PBS3_FLUID_RW["report_sha256"],
    }

    run_raw, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w65-raw",
        report,
        manifest_overrides=base_manifest,
    )
    raw_bytes = (run_raw / "radar_report.json").read_bytes()
    tampered = raw_bytes.replace(
        b'"sequential_depletion_accounted":true',
        b'"sequential_depletion_accounted":false',
    )
    assert tampered != raw_bytes
    (run_raw / "radar_report.json").write_bytes(tampered)
    with _radar_client(tmp_path, run_raw) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 503, route

    for bad_key in (
        "reth_tri_deep_fluid_disjoint_sha256",
        "reth_tri_deep_3tx_shadow_bundle_sha256",
    ):
        bad_manifest = {**base_manifest, bad_key: "f" * 64}
        run_bad, _ = _write_radar_bundle(
            tmp_path / f"radar-bad-w65-sha-{bad_key}",
            report,
            manifest_overrides=bad_manifest,
        )
        with _radar_client(tmp_path, run_bad) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 503, (bad_key, route)

    for null_key in (
        "reth_tri_deep_fluid_disjoint_sha256",
        "reth_tri_deep_3tx_shadow_bundle_sha256",
    ):
        bad_manifest = {**base_manifest, null_key: None}
        run_null, _ = _write_radar_bundle(
            tmp_path / f"radar-bad-w65-null-avail-{null_key}",
            report,
            manifest_overrides=bad_manifest,
        )
        with _radar_client(tmp_path, run_null) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 503, (null_key, route)

    for orphan_key, digest_val in base_manifest.items():
        run_orphan, _ = _write_radar_bundle(
            tmp_path / f"radar-bad-w65-orphan-{orphan_key}",
            _v2_report(),
            manifest_overrides={orphan_key: digest_val},
        )
        with _radar_client(tmp_path, run_orphan) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 503, (orphan_key, route)


# ---------------------------------------------------------------------------
# Wave 66 Track 2: 39th (`reth_tri_deep_fluid_monitor`) API & 48-key tests
# ---------------------------------------------------------------------------


def _sample_wave66_tri_deep_fluid_monitor_cli_artifacts() -> dict[str, dict[str, Any]]:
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

    offline_hold = aggregate_reth_tri_deep_fluid_disjoint_reports(
        [
            _make_w66_monitor_keep_eval(26_761_800, same_block=True),
            _make_w66_monitor_keep_eval(26_761_810, same_block=True),
            _make_w66_monitor_keep_eval(26_761_820, same_block=True),
        ],
        monitor_capture_mode=TRI_MONITOR_CAPTURE_OFFLINE,
    )
    assert verify_reth_tri_deep_fluid_monitor_report(offline_hold) is True

    offline_insuff = aggregate_reth_tri_deep_fluid_disjoint_reports(
        [
            _make_w66_monitor_mono_eval(26_761_700, same_block=False),
            _make_w66_monitor_mono_eval(26_761_710, same_block=True),
        ],
        monitor_capture_mode=TRI_MONITOR_CAPTURE_OFFLINE,
    )
    assert verify_reth_tri_deep_fluid_monitor_report(offline_insuff) is True

    offline_all_cross = aggregate_reth_tri_deep_fluid_disjoint_reports(
        [
            _make_w66_monitor_mono_eval(26_761_600, same_block=False),
            _make_w66_monitor_mono_eval(26_761_610, same_block=False),
        ],
        monitor_capture_mode=TRI_MONITOR_CAPTURE_OFFLINE,
    )
    assert verify_reth_tri_deep_fluid_monitor_report(offline_all_cross) is True

    return {
        "live_3block_monolithic_first": live_mono,
        "mixed_4block_companion_tx3": mixed_comp,
        "offline_3block_hold_incumbent": offline_hold,
        "offline_2block_insufficient": offline_insuff,
        "offline_all_cross_block_insufficient": offline_all_cross,
    }


def _monitor_section_from_report(doc: dict[str, Any]) -> dict[str, Any]:
    prov = doc["provenance"]
    win = doc["window_summary"]
    dist = doc["depth_and_regime_distributions"]
    vb_sb = doc["verdict_breakdown"]["same_block_only"]
    safety = doc["safety_invariants"]
    return {
        "available": True,
        "status": "verified",
        "schema": TRI_DEEP_FLUID_MONITOR_SCHEMA,
        "report_sha256": str(doc["report_sha256"]),
        "monitor_binding_sha256": str(prov["monitor_binding_sha256"]),
        "source_file_sha256": sha256_hex(canonical_json(doc)),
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


_W66_MONITOR_CLI_CACHE: dict[str, dict[str, Any]] = {}


def _w66_monitor_cli_artifacts() -> dict[str, dict[str, Any]]:
    if not _W66_MONITOR_CLI_CACHE:
        _W66_MONITOR_CLI_CACHE.update(_sample_wave66_tri_deep_fluid_monitor_cli_artifacts())
    return _W66_MONITOR_CLI_CACHE


def _valid_reth_tri_deep_fluid_monitor(
    *,
    variant: str = "live_3block_monolithic_first",
) -> dict[str, Any]:
    return copy.deepcopy(_monitor_section_from_report(_w66_monitor_cli_artifacts()[variant]))


_W66_MON_LIVE = _valid_reth_tri_deep_fluid_monitor(variant="live_3block_monolithic_first")
_W66_MON_MIXED = _valid_reth_tri_deep_fluid_monitor(variant="mixed_4block_companion_tx3")
_W66_MON_HOLD = _valid_reth_tri_deep_fluid_monitor(variant="offline_3block_hold_incumbent")
_W66_MON_ALL_CROSS = _valid_reth_tri_deep_fluid_monitor(
    variant="offline_all_cross_block_insufficient"
)

WAVE66_TRI_DEEP_FLUID_MONITOR_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "unlock_execution_eligible": {**_W66_MON_LIVE, "execution_eligible": True},
    "unlock_release_permitted": {**_W66_MON_LIVE, "release_permitted": True},
    "unlock_promotion_evaluated": {**_W66_MON_LIVE, "promotion_evaluated": True},
    "unlock_direct_gate": {**_W66_MON_LIVE, "counts_toward_direct_5bps_gate": True},
    "shadow_only_false": {**_W66_MON_LIVE, "shadow_only": False},
    "observation_only_false": {**_W66_MON_LIVE, "observation_only": False},
    "nonzero_rpc_cost": {**_W66_MON_LIVE, "rpc_cost_usd_micros": 1},
    "bool_rpc_cost": {**_W66_MON_LIVE, "rpc_cost_usd_micros": False},
    "bad_status": {**_W66_MON_LIVE, "status": "ok"},
    "bad_schema": {**_W66_MON_LIVE, "schema": "oasis.reth-tri-deep-fluid-disjoint-monitor.v999"},
    "bad_report_sha256": {**_W66_MON_LIVE, "report_sha256": "not-a-sha"},
    "bad_binding_sha256": {**_W66_MON_LIVE, "monitor_binding_sha256": "A" * 64},
    "bad_source_file_sha256": {**_W66_MON_LIVE, "source_file_sha256": "1234"},
    "extra_key": {**_W66_MON_LIVE, "extra_field": 1},
    "missing_key": {k: v for k, v in _W66_MON_LIVE.items() if k != "block_span"},
    "available_not_bool": {**_W66_MON_LIVE, "available": 1},
    "unavail_with_non_null_field": {
        "available": False,
        "sample_count": 3,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    },
    "unavail_with_extra_key": {
        "available": False,
        "rogue_key": None,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    },
    "float_sample_count": {**_W66_MON_LIVE, "sample_count": 3.0},
    "float_block_span": {**_W66_MON_LIVE, "block_span": 20.5},
    "float_rate_bps": {**_W66_MON_LIVE, "monolithic_curve_only_same_block_rate_bps": 10000.0},
    "bad_capture_mode": {**_W66_MON_LIVE, "monitor_capture_mode": "paid_rpc"},
    "offline_nonzero_rpc": {**_W66_MON_HOLD, "total_monitor_rpc_requests_used": 1},
    "live_zero_rpc": {**_W66_MON_LIVE, "total_monitor_rpc_requests_used": 0},
    "live_with_cross_block": {
        **_W66_MON_MIXED,
        "monitor_capture_mode": TRI_MONITOR_CAPTURE_LIVE,
    },
    "live_non_strictly_increasing_span": {
        **_W66_MON_LIVE,
        "last_block_number": 26_762_001,
        "block_span": 1,
    },
    "mixed_zero_rpc": {**_W66_MON_MIXED, "total_monitor_rpc_requests_used": 0},
    "mixed_single_sample": {
        **_W66_MON_LIVE,
        "monitor_capture_mode": TRI_MONITOR_CAPTURE_MIXED,
        "sample_count": 1,
        "same_block_sample_count": 1,
        "cross_block_sample_count": 0,
        "last_block_number": 26_762_000,
        "block_span": 0,
        "monolithic_curve_only_same_block_count": 1,
        "monolithic_curve_only_same_block_rate_bps": 10_000,
        "samples_candidate_d_beats_c_count": 0,
        "samples_candidate_d_beats_c_rate_bps": 0,
    },
    "mixed_zero_same_block": {
        **_W66_MON_ALL_CROSS,
        "monitor_capture_mode": TRI_MONITOR_CAPTURE_MIXED,
        "total_monitor_rpc_requests_used": 15,
    },
    "sample_count_zero": {
        **_W66_MON_HOLD,
        "sample_count": 0,
        "same_block_sample_count": 0,
        "cross_block_sample_count": 0,
    },
    "sample_count_65": {
        **_W66_MON_HOLD,
        "sample_count": 65,
        "same_block_sample_count": 65,
        "cross_block_sample_count": 0,
    },
    "same_plus_cross_mismatch": {**_W66_MON_LIVE, "same_block_sample_count": 2},
    "first_block_zero": {
        **_W66_MON_HOLD,
        "first_block_number": 0,
        "block_span": _W66_MON_HOLD["last_block_number"],
    },
    "last_lt_first": {
        **_W66_MON_HOLD,
        "first_block_number": 26_761_830,
        "last_block_number": 26_761_820,
        "block_span": 0,
    },
    "block_span_mismatch": {**_W66_MON_LIVE, "block_span": 19},
    "zero_cross_nonzero_drift_all_same_false": {
        **_W66_MON_HOLD,
        "max_observed_block_drift": 1,
        "all_same_block_all_four": False,
    },
    "all_same_block_false_when_zero_drift": {
        **_W66_MON_LIVE,
        "all_same_block_all_four": False,
    },
    "all_same_block_true_when_cross_block": {
        **_W66_MON_MIXED,
        "all_same_block_all_four": True,
    },
    "mono_plus_comp_gt_same_block": {
        **_W66_MON_LIVE,
        "companion_tx3_same_block_count": 1,
        "companion_tx3_same_block_rate_bps": 3_333,
    },
    "tick_cap_gt_same_block": {
        **_W66_MON_LIVE,
        "ekubo_hit_tick_cap_same_block_count": 4,
    },
    "d_beats_c_gt_sample_count": {
        **_W66_MON_LIVE,
        "samples_candidate_d_beats_c_count": 4,
    },
    "mono_rate_bps_mismatch": {
        **_W66_MON_LIVE,
        "monolithic_curve_only_same_block_rate_bps": 9_999,
    },
    "comp_rate_bps_mismatch": {
        **_W66_MON_MIXED,
        "companion_tx3_same_block_rate_bps": 6_667,
    },
    "tick_cap_rate_bps_mismatch": {
        **_W66_MON_MIXED,
        "ekubo_hit_tick_cap_same_block_rate_bps": 6_667,
    },
    "d_beats_c_rate_bps_mismatch": {
        **_W66_MON_MIXED,
        "samples_candidate_d_beats_c_rate_bps": 5_001,
    },
    "bad_recommendation": {
        **_W66_MON_LIVE,
        "rolling_architecture_recommendation": "deploy_live_now",
    },
    "zero_same_block_not_insufficient": {
        **_W66_MON_ALL_CROSS,
        "rolling_architecture_recommendation": TRI_MONITOR_REC_HOLD,
    },
    "companion_rec_without_trigger": {
        **_W66_MON_LIVE,
        "rolling_architecture_recommendation": TRI_MONITOR_REC_COMPANION,
    },
    "monolithic_rec_without_count": {
        **_W66_MON_HOLD,
        "rolling_architecture_recommendation": TRI_MONITOR_REC_MONOLITHIC,
    },
    "full_mono_rate_with_hold_rec": {
        **_W66_MON_LIVE,
        "rolling_architecture_recommendation": TRI_MONITOR_REC_HOLD,
    },
    "negative_ekubo_median": {**_W66_MON_LIVE, "ekubo_capacity_median_wsteth_wei": "-1"},
    "leading_zero_fluid_median": {**_W66_MON_LIVE, "fluid_available_median_wsteth_wei": "0123"},
    "non_numeric_curve_median": {**_W66_MON_LIVE, "curve_reth_reserve_median_wei": "1e18"},
    "uint256_overflow_ekubo_median": {
        **_W66_MON_LIVE,
        "ekubo_capacity_median_wsteth_wei": str(1 << 256),
    },
    "uint256_overflow_cand_d_median": {
        **_W66_MON_LIVE,
        "candidate_d_gain_median_wei": str(-(1 << 256)),
    },
    "d_vs_c_median_positive_when_minority": {
        **_W66_MON_LIVE,
        "samples_candidate_d_beats_c_count": 0,
        "samples_candidate_d_beats_c_rate_bps": 0,
        "candidate_d_vs_c_gain_median_wei": "1",
    },
    "d_vs_c_median_zero_when_majority": {
        **_W66_MON_LIVE,
        "samples_candidate_d_beats_c_count": 2,
        "samples_candidate_d_beats_c_rate_bps": 6_666,
        "candidate_d_vs_c_gain_median_wei": "0",
    },
}


def test_wave66_39th_tri_deep_fluid_monitor_api_e2e_and_legacy_40_41_43_45_47_compat(
    tmp_path: Path,
) -> None:
    """Wave 66 39th monitor serves 200 across all 6 routes and stays backward-compatible."""
    forecast_doc = _sample_wave62_saturn_exit_settlement_forecast_cli_artifacts()[
        "block_26759161_live_queue_bypassed"
    ]
    forecast_path = tmp_path / "exit_settlement_forecast_32.json"
    forecast_path.write_bytes(canonical_json(forecast_doc))
    curve_doc = _sample_wave63_curve_venues_probe_cli_artifacts()["live_3rpc_wsteth_win"]
    curve_path = tmp_path / "curve_venues_probe_33.json"
    curve_path.write_bytes(canonical_json(curve_doc))
    sweep_doc = _sample_wave63_dual_deep_crossover_sweep_cli_artifacts()[
        "live_16_to_56_eth_osaka_agreed"
    ]
    sweep_path = tmp_path / "dual_deep_crossover_sweep_34.json"
    sweep_path.write_bytes(canonical_json(sweep_doc))
    tri_doc = _sample_wave64_tri_deep_curve_eval_cli_artifacts()[
        "cross_block_drift_plus3_eval_bytecode"
    ]
    tri_path = tmp_path / "tri_deep_curve_eval_35.json"
    tri_path.write_bytes(canonical_json(tri_doc))
    fluid_doc = _sample_wave64_fluid_wsteth_probe_cli_artifacts()[
        "live_2rpc_ekubo_56eth_crossover_112eth_cliff"
    ]
    fluid_path = tmp_path / "fluid_wsteth_probe_36.json"
    fluid_path.write_bytes(canonical_json(fluid_doc))
    disjoint_doc = _sample_wave65_tri_deep_fluid_disjoint_cli_artifacts()[
        "live_same_block_companion_verdict"
    ]
    disjoint_path = tmp_path / "tri_deep_fluid_disjoint_37.json"
    disjoint_path.write_bytes(canonical_json(disjoint_doc))
    pbs3_doc = _sample_wave65_tri_deep_3tx_shadow_bundle_cli_artifacts()[
        "fluid_disjoint_reverse_waterfall"
    ]
    pbs3_path = tmp_path / "tri_deep_3tx_shadow_bundle_38.json"
    pbs3_path.write_bytes(canonical_json(pbs3_doc))
    monitor_docs = _w66_monitor_cli_artifacts()
    monitor_path = tmp_path / "tri_deep_fluid_monitor_39.json"
    monitor_path.write_bytes(canonical_json(monitor_docs["live_3block_monolithic_first"]))

    run_full = tmp_path / "radar-w66-full-48key"
    manifest_full = radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_full,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_saturn_exit_settlement_forecast_json=forecast_path,
        reth_curve_venues_probe_json=curve_path,
        reth_dual_deep_crossover_sweep_json=sweep_path,
        reth_tri_deep_curve_eval_json=tri_path,
        reth_fluid_wsteth_probe_json=fluid_path,
        reth_tri_deep_fluid_disjoint_json=disjoint_path,
        reth_tri_deep_3tx_shadow_bundle_json=pbs3_path,
        reth_tri_deep_fluid_monitor_json=monitor_path,
    )
    assert (
        manifest_full["reth_tri_deep_fluid_monitor_sha256"]
        == monitor_docs["live_3block_monolithic_first"]["report_sha256"]
    )
    with _radar_client(tmp_path, run_full) as client:
        bodies = {}
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 200, route
            bodies[route] = resp.json()
        summary = bodies["/api/v1/radar/summary"]
        engines = bodies["/api/v1/radar/engines"]["engines"]
        reth_burn = bodies["/api/v1/radar/reth-burn"]
        msec = reth_burn["reth_tri_deep_fluid_monitor"]
        assert summary["reth_tri_deep_fluid_monitor"] == msec
        assert engines["reth_tri_deep_fluid_monitor"] == msec
        assert set(msec) == _TRI_DEEP_FLUID_MONITOR_SECTION_KEYS
        assert msec["available"] is True
        assert msec["status"] == "verified"
        assert msec["schema"] == TRI_DEEP_FLUID_MONITOR_SCHEMA
        assert msec["rolling_architecture_recommendation"] == TRI_MONITOR_REC_MONOLITHIC
        assert msec["first_block_number"] == 26_762_000
        assert msec["last_block_number"] == 26_762_020
        assert msec["block_span"] == 20
        assert msec["same_block_sample_count"] == 3
        assert msec["sample_count"] == 3
        assert msec["rpc_cost_usd_micros"] == 0
        assert msec["shadow_only"] is True
        assert msec["observation_only"] is True
        assert msec["execution_eligible"] is False
        assert msec["release_permitted"] is False
        assert msec["promotion_evaluated"] is False
        assert msec["counts_toward_direct_5bps_gate"] is False
        assert reth_burn["direct_quote_validation"]["available"] is False
        assert all(type(v) is not float for v in msec.values())

    for variant_name in (
        "mixed_4block_companion_tx3",
        "offline_3block_hold_incumbent",
        "offline_2block_insufficient",
        "offline_all_cross_block_insufficient",
    ):
        v_path = tmp_path / f"monitor_api_{variant_name}.json"
        v_path.write_bytes(canonical_json(monitor_docs[variant_name]))
        v_run = tmp_path / f"radar-w66-api-{variant_name}"
        radar_cli.run_radar(
            mode="synthetic",
            out_dir=v_run,
            now_ms=NOW_MS,
            bench_iters=5,
            reth_tri_deep_fluid_monitor_json=v_path,
        )
        with _radar_client(tmp_path, v_run) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 200, (variant_name, route)
            v_sec = client.get("/api/v1/radar/reth-burn").json()["reth_tri_deep_fluid_monitor"]
            assert v_sec["available"] is True
            assert (
                v_sec["rolling_architecture_recommendation"]
                == monitor_docs[variant_name]["window_summary"][
                    "rolling_architecture_recommendation"
                ]
            )

    for leg_name, leg_kwargs in (
        ("legacy-40key", {}),
        ("legacy-41key", {"reth_saturn_exit_settlement_forecast_json": forecast_path}),
        (
            "legacy-43key",
            {
                "reth_saturn_exit_settlement_forecast_json": forecast_path,
                "reth_curve_venues_probe_json": curve_path,
                "reth_dual_deep_crossover_sweep_json": sweep_path,
            },
        ),
        (
            "legacy-45key",
            {
                "reth_saturn_exit_settlement_forecast_json": forecast_path,
                "reth_curve_venues_probe_json": curve_path,
                "reth_dual_deep_crossover_sweep_json": sweep_path,
                "reth_tri_deep_curve_eval_json": tri_path,
                "reth_fluid_wsteth_probe_json": fluid_path,
            },
        ),
        (
            "legacy-47key",
            {
                "reth_saturn_exit_settlement_forecast_json": forecast_path,
                "reth_curve_venues_probe_json": curve_path,
                "reth_dual_deep_crossover_sweep_json": sweep_path,
                "reth_tri_deep_curve_eval_json": tri_path,
                "reth_fluid_wsteth_probe_json": fluid_path,
                "reth_tri_deep_fluid_disjoint_json": disjoint_path,
                "reth_tri_deep_3tx_shadow_bundle_json": pbs3_path,
            },
        ),
    ):
        run_leg = tmp_path / f"radar-w66-{leg_name}"
        radar_cli.run_radar(
            mode="synthetic",
            out_dir=run_leg,
            now_ms=NOW_MS,
            bench_iters=5,
            **leg_kwargs,
        )
        with _radar_client(tmp_path, run_leg) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 200, (leg_name, route)
            reth_leg = client.get("/api/v1/radar/reth-burn").json()
            assert "reth_tri_deep_fluid_monitor" not in reth_leg

    unavail_report = _v2_report()
    unavail_report["reth_tri_deep_fluid_monitor"] = {
        "available": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    unavail_dir, _ = _write_radar_bundle(
        tmp_path / "radar-w66-unavail-null-manifest",
        unavail_report,
        manifest_overrides={"reth_tri_deep_fluid_monitor_sha256": None},
    )
    with _radar_client(tmp_path, unavail_dir) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200, route
        reth_u = client.get("/api/v1/radar/reth-burn").json()
        assert reth_u["reth_tri_deep_fluid_monitor"]["available"] is False
        assert set(reth_u["reth_tri_deep_fluid_monitor"]) == _TRI_DEEP_FLUID_MONITOR_SECTION_KEYS

    assert _build_reth_tri_deep_fluid_monitor(_W66_MON_LIVE) == _W66_MON_LIVE
    assert _build_reth_tri_deep_fluid_monitor(_W66_MON_MIXED) == _W66_MON_MIXED
    assert _build_reth_tri_deep_fluid_monitor(_W66_MON_HOLD) == _W66_MON_HOLD
    assert _build_reth_tri_deep_fluid_monitor(_W66_MON_ALL_CROSS) == _W66_MON_ALL_CROSS


@pytest.mark.parametrize("case", sorted(WAVE66_TRI_DEEP_FLUID_MONITOR_CORRUPT_CASES))
def test_wave66_tri_deep_fluid_monitor_corrupt_sections_fail_closed_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    """Manifest-resealed semantic tampers on 39th MUST return HTTP 503 across all 6 routes."""
    assert len(WAVE66_TRI_DEEP_FLUID_MONITOR_CORRUPT_CASES) >= 50
    corrupt_sec = WAVE66_TRI_DEEP_FLUID_MONITOR_CORRUPT_CASES[case]
    report = _v2_report()
    report["reth_tri_deep_fluid_monitor"] = corrupt_sec
    manifest_overrides: dict[str, Any] = {}
    if isinstance(corrupt_sec.get("report_sha256"), str):
        manifest_overrides["reth_tri_deep_fluid_monitor_sha256"] = corrupt_sec["report_sha256"]
    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w66-monitor-{case}",
        report,
        manifest_overrides=manifest_overrides,
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503, (case, route)
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def test_wave66_raw_manifest_digest_and_null_conflict_fail_closed_all_six_routes(
    tmp_path: Path,
) -> None:
    """Raw tampers, digest mismatches, orphans, and null-on-available fail closed 6/6."""
    report = _v2_report()
    report["reth_tri_deep_fluid_monitor"] = copy.deepcopy(_W66_MON_LIVE)
    base_manifest = {"reth_tri_deep_fluid_monitor_sha256": _W66_MON_LIVE["report_sha256"]}

    run_raw, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w66-raw",
        report,
        manifest_overrides=base_manifest,
    )
    raw_bytes = (run_raw / "radar_report.json").read_bytes()
    tampered = raw_bytes.replace(
        b'"all_same_block_all_four":true',
        b'"all_same_block_all_four":false',
    )
    assert tampered != raw_bytes
    (run_raw / "radar_report.json").write_bytes(tampered)
    with _radar_client(tmp_path, run_raw) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 503, route

    run_bad_sha, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w66-sha",
        report,
        manifest_overrides={"reth_tri_deep_fluid_monitor_sha256": "f" * 64},
    )
    with _radar_client(tmp_path, run_bad_sha) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 503, route

    run_null_avail, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w66-null-avail",
        report,
        manifest_overrides={"reth_tri_deep_fluid_monitor_sha256": None},
    )
    with _radar_client(tmp_path, run_null_avail) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 503, route

    run_orphan, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w66-orphan",
        _v2_report(),
        manifest_overrides=base_manifest,
    )
    with _radar_client(tmp_path, run_orphan) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 503, route

    run_bad_hex, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w66-badhex",
        report,
        manifest_overrides={"reth_tri_deep_fluid_monitor_sha256": "not-a-digest"},
    )
    with _radar_client(tmp_path, run_bad_hex) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 503, route


# ---------------------------------------------------------------------------
# Wave 67 Finale Track 3: 40th (`reth_curve_osaka_gas_drill`) & 41st
# (`reth_curve_adapter_eip170_audit`) API & 50-key manifest tests
# ---------------------------------------------------------------------------


_W67_API_FORK_BLOCK = 26_762_000
_W67_API_FORK_HASH = "0x" + "11" * 32
_W67_API_FORK_PARENT = "0x" + "22" * 32
_W67_API_FORK_TS = 1_798_900_000
_W67_API_FORK_BASE_FEE = 250_000_000
_W67_API_STETH_RATE_WAD = 1_228_500_000_000_000_000
_W67_API_RETH_RATE_WAD = 1_179_000_000_000_000_000
_W67_API_CURVE_WSTETH_RES = 24_820_000_000_000_000_000
_W67_API_CURVE_RETH_RES = 47_340_000_000_000_000_000
_W67_API_DONOR_BAL = 1_250_000 * 10**18
_W67_API_CURVE_RETH_OUT: dict[int, int] = {
    1: 847_200_000_000_000_000,
    5: 4_224_000_000_000_000_000,
    10: 8_405_000_000_000_000_000,
    24: 19_920_000_000_000_000_000,
    28: 23_120_000_000_000_000_000,
    56: 43_800_000_000_000_000_000,
}


def _w67_api_make_curve_venues_ref() -> dict[str, Any]:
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
            _W67_API_CURVE_WSTETH_RES,
            _W67_API_CURVE_RETH_RES,
            6_890_000,
            _W67_API_CURVE_RETH_OUT,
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
                else compute_wsteth_input_wei(size_eth, _W67_API_STETH_RATE_WAD)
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
        "block_number": _W67_API_FORK_BLOCK,
        "block_hash": _W67_API_FORK_HASH,
        "parent_hash": _W67_API_FORK_PARENT,
        "block_timestamp": _W67_API_FORK_TS,
        "base_fee_wei": str(_W67_API_FORK_BASE_FEE),
        "reth_exchange_rate_wad": str(_W67_API_RETH_RATE_WAD),
        "steth_per_token_wad": str(_W67_API_STETH_RATE_WAD),
        "size_ladder_eth": list(CURVE_VENUES_DEFAULT_LADDER),
        "pools": pools,
    }
    ref = build_reth_curve_venues_probe_report(snapshot=snapshot)
    assert verify_reth_curve_venues_probe_report(ref) is True
    return ref


def _w67_api_make_drill_obs(
    *,
    sizes_eth: tuple[int, ...] = DEFAULT_DRILL_SIZES_ETH,
    exchange_gas_base: int = 192_000,
    exchange_gas_step: int = 1_500,
    burn_gas: int = 74_500,
    drift_wei_by_size: dict[int, int] | None = None,
    failed_sizes: dict[int, str] | None = None,
) -> list[CurveSizeDrillObservation]:
    out: list[CurveSizeDrillObservation] = []
    for idx, size_eth in enumerate(sizes_eth):
        dx = compute_curve_size_dx_wsteth_wei(size_eth, _W67_API_STETH_RATE_WAD)
        if failed_sizes and size_eth in failed_sizes:
            out.append(
                CurveSizeDrillObservation(
                    size_eth=size_eth,
                    dx_wsteth_wei=dx,
                    executed=False,
                    get_dy_reth_wei=_W67_API_CURVE_RETH_OUT[size_eth],
                    wsteth_approve_gas_used=46_200,
                    revert_reason=failed_sizes[size_eth],
                )
            )
            continue
        get_dy = _W67_API_CURVE_RETH_OUT[size_eth]
        drift = 0 if not drift_wei_by_size else drift_wei_by_size.get(size_eth, 0)
        evm_out = get_dy + drift
        eth_val = (evm_out * _W67_API_RETH_RATE_WAD) // 10**18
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


_W67_API_DRILL_CACHE: dict[str, dict[str, Any]] = {}
_W67_API_AUDIT_CACHE: dict[str, dict[str, Any]] = {}


def _w67_drill_cli_artifacts() -> dict[str, dict[str, Any]]:
    if _W67_API_DRILL_CACHE:
        return _W67_API_DRILL_CACHE
    curve_ref = _w67_api_make_curve_venues_ref()
    live_headroom = build_reth_curve_osaka_drill_report(
        capture_mode=CURVE_OSAKA_CAPTURE_LIVE,
        anvil_backend=CURVE_OSAKA_BACKEND_LOCAL,
        hardfork=DEFAULT_HARDFORK,
        chain_id=CURVE_VENUES_CHAIN_ID,
        fork_block_number=_W67_API_FORK_BLOCK,
        fork_block_hash=_W67_API_FORK_HASH,
        fork_parent_hash=_W67_API_FORK_PARENT,
        fork_block_timestamp=_W67_API_FORK_TS,
        fork_base_fee_wei=_W67_API_FORK_BASE_FEE,
        coin0_address=CURVE_WSTETH_ADDRESS,
        coin1_address=CURVE_RETH_ADDRESS,
        curve_wsteth_reserve_wei=_W67_API_CURVE_WSTETH_RES,
        curve_reth_reserve_wei=_W67_API_CURVE_RETH_RES,
        steth_per_token_wad=_W67_API_STETH_RATE_WAD,
        reth_exchange_rate_wad=_W67_API_RETH_RATE_WAD,
        donor_wsteth_balance_wei=_W67_API_DONOR_BAL,
        observations=_w67_api_make_drill_obs(),
        fork_url_redacted="https://ethereum-rpc.publicnode.com",
        curve_venues_report=curve_ref,
        curve_venues_file_sha256=sha256_hex(canonical_json(curve_ref)),
    )
    assert verify_reth_curve_osaka_drill_report(live_headroom) is True

    offline_exact = build_reth_curve_osaka_drill_report(
        capture_mode=CURVE_OSAKA_CAPTURE_OFFLINE,
        anvil_backend=CURVE_OSAKA_BACKEND_OFFLINE,
        hardfork=DEFAULT_HARDFORK,
        chain_id=CURVE_VENUES_CHAIN_ID,
        fork_block_number=_W67_API_FORK_BLOCK,
        fork_block_hash=_W67_API_FORK_HASH,
        fork_parent_hash=_W67_API_FORK_PARENT,
        fork_block_timestamp=_W67_API_FORK_TS,
        fork_base_fee_wei=_W67_API_FORK_BASE_FEE,
        coin0_address=CURVE_WSTETH_ADDRESS,
        coin1_address=CURVE_RETH_ADDRESS,
        curve_wsteth_reserve_wei=_W67_API_CURVE_WSTETH_RES,
        curve_reth_reserve_wei=_W67_API_CURVE_RETH_RES,
        steth_per_token_wad=_W67_API_STETH_RATE_WAD,
        reth_exchange_rate_wad=_W67_API_RETH_RATE_WAD,
        donor_wsteth_balance_wei=_W67_API_DONOR_BAL,
        observations=_w67_api_make_drill_obs(exchange_gas_base=258_000, exchange_gas_step=500),
        offline_fixture_file_sha256="aa" * 32,
    )
    assert verify_reth_curve_osaka_drill_report(offline_exact) is True

    offline_raise = build_reth_curve_osaka_drill_report(
        capture_mode=CURVE_OSAKA_CAPTURE_OFFLINE,
        anvil_backend=CURVE_OSAKA_BACKEND_OFFLINE,
        hardfork="prague",
        chain_id=CURVE_VENUES_CHAIN_ID,
        fork_block_number=_W67_API_FORK_BLOCK,
        fork_block_hash=_W67_API_FORK_HASH,
        fork_parent_hash=_W67_API_FORK_PARENT,
        fork_block_timestamp=_W67_API_FORK_TS,
        fork_base_fee_wei=_W67_API_FORK_BASE_FEE,
        coin0_address=CURVE_WSTETH_ADDRESS,
        coin1_address=CURVE_RETH_ADDRESS,
        curve_wsteth_reserve_wei=_W67_API_CURVE_WSTETH_RES,
        curve_reth_reserve_wei=_W67_API_CURVE_RETH_RES,
        steth_per_token_wad=_W67_API_STETH_RATE_WAD,
        reth_exchange_rate_wad=_W67_API_RETH_RATE_WAD,
        donor_wsteth_balance_wei=_W67_API_DONOR_BAL,
        observations=_w67_api_make_drill_obs(
            exchange_gas_base=270_000,
            exchange_gas_step=1_000,
            drift_wei_by_size={28: 1},
            failed_sizes={56: "curve_pool_slippage_revert"},
        ),
        offline_fixture_file_sha256="bb" * 32,
    )
    assert verify_reth_curve_osaka_drill_report(offline_raise) is True

    single_size = build_reth_curve_osaka_drill_report(
        capture_mode=CURVE_OSAKA_CAPTURE_OFFLINE,
        anvil_backend=CURVE_OSAKA_BACKEND_OFFLINE,
        hardfork="cancun",
        chain_id=CURVE_VENUES_CHAIN_ID,
        fork_block_number=_W67_API_FORK_BLOCK,
        fork_block_hash=_W67_API_FORK_HASH,
        fork_parent_hash=_W67_API_FORK_PARENT,
        fork_block_timestamp=_W67_API_FORK_TS,
        fork_base_fee_wei=_W67_API_FORK_BASE_FEE,
        coin0_address=CURVE_WSTETH_ADDRESS,
        coin1_address=CURVE_RETH_ADDRESS,
        curve_wsteth_reserve_wei=_W67_API_CURVE_WSTETH_RES,
        curve_reth_reserve_wei=_W67_API_CURVE_RETH_RES,
        steth_per_token_wad=_W67_API_STETH_RATE_WAD,
        reth_exchange_rate_wad=_W67_API_RETH_RATE_WAD,
        donor_wsteth_balance_wei=_W67_API_DONOR_BAL,
        observations=_w67_api_make_drill_obs(sizes_eth=(28,)),
        offline_fixture_file_sha256="cc" * 32,
    )
    assert verify_reth_curve_osaka_drill_report(single_size) is True

    _W67_API_DRILL_CACHE.update(
        {
            "live_osaka_headroom_with_probe": live_headroom,
            "offline_exact_470k_no_probe": offline_exact,
            "offline_raise_above_470k_partial_drift": offline_raise,
            "offline_single_size": single_size,
        }
    )
    return _W67_API_DRILL_CACHE


def _w67_api_make_executor_artifact(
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


def _w67_audit_cli_artifacts() -> dict[str, dict[str, Any]]:
    if _W67_API_AUDIT_CACHE:
        return _W67_API_AUDIT_CACHE
    mon_docs = _w66_monitor_cli_artifacts()
    ready = build_reth_curve_adapter_eip170_audit_report(
        _w67_api_make_executor_artifact(),
        monitor_report=mon_docs["live_3block_monolithic_first"],
        artifact_source="contracts/out/OasisAtomicRethBurnExecutor.sol/OasisAtomicRethBurnExecutor.json",
    )
    assert verify_reth_curve_adapter_eip170_audit_report(ready) is True

    hold_absent = build_reth_curve_adapter_eip170_audit_report(
        _w67_api_make_executor_artifact(),
        monitor_report=None,
    )
    assert verify_reth_curve_adapter_eip170_audit_report(hold_absent) is True

    defer_comp = build_reth_curve_adapter_eip170_audit_report(
        _w67_api_make_executor_artifact(),
        monitor_report=mon_docs["mixed_4block_companion_tx3"],
    )
    assert verify_reth_curve_adapter_eip170_audit_report(defer_comp) is True

    defer_breached = build_reth_curve_adapter_eip170_audit_report(
        _w67_api_make_executor_artifact(runtime_size=22_800, creation_size=23_500),
        monitor_report=mon_docs["live_3block_monolithic_first"],
    )
    assert verify_reth_curve_adapter_eip170_audit_report(defer_breached) is True

    hold_incumbent = build_reth_curve_adapter_eip170_audit_report(
        _w67_api_make_executor_artifact(),
        monitor_report=mon_docs["offline_3block_hold_incumbent"],
    )
    assert verify_reth_curve_adapter_eip170_audit_report(hold_incumbent) is True

    _W67_API_AUDIT_CACHE.update(
        {
            "ready_monolithic_with_monitor": ready,
            "hold_monitor_absent": hold_absent,
            "defer_companion_tx3_monitor": defer_comp,
            "defer_eip170_margin_breached": defer_breached,
            "hold_keep_incumbent_monitor": hold_incumbent,
        }
    )
    return _W67_API_AUDIT_CACHE


def _drill_section_from_report(doc: dict[str, Any]) -> dict[str, Any]:
    prov = doc["provenance"]
    params = doc["parameters"]
    summary = doc["summary"]
    return {
        "available": True,
        "status": "verified",
        "schema": CURVE_OSAKA_DRILL_SCHEMA,
        "report_sha256": str(doc["report_sha256"]),
        "source_file_sha256": sha256_hex(canonical_json(doc)),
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


def _audit_section_from_report(doc: dict[str, Any]) -> dict[str, Any]:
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
        "schema": CURVE_ADAPTER_EIP170_AUDIT_SCHEMA,
        "report_sha256": str(doc["report_sha256"]),
        "source_file_sha256": sha256_hex(canonical_json(doc)),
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


def _valid_reth_curve_osaka_gas_drill(
    *,
    variant: str = "live_osaka_headroom_with_probe",
) -> dict[str, Any]:
    return copy.deepcopy(_drill_section_from_report(_w67_drill_cli_artifacts()[variant]))


def _valid_reth_curve_adapter_eip170_audit(
    *,
    variant: str = "ready_monolithic_with_monitor",
) -> dict[str, Any]:
    return copy.deepcopy(_audit_section_from_report(_w67_audit_cli_artifacts()[variant]))


_W67_DRILL_LIVE = _valid_reth_curve_osaka_gas_drill(variant="live_osaka_headroom_with_probe")
_W67_DRILL_EXACT = _valid_reth_curve_osaka_gas_drill(variant="offline_exact_470k_no_probe")
_W67_DRILL_RAISE = _valid_reth_curve_osaka_gas_drill(
    variant="offline_raise_above_470k_partial_drift"
)
_W67_DRILL_SINGLE = _valid_reth_curve_osaka_gas_drill(variant="offline_single_size")

_W67_AUDIT_READY = _valid_reth_curve_adapter_eip170_audit(variant="ready_monolithic_with_monitor")
_W67_AUDIT_ABSENT = _valid_reth_curve_adapter_eip170_audit(variant="hold_monitor_absent")
_W67_AUDIT_COMP = _valid_reth_curve_adapter_eip170_audit(variant="defer_companion_tx3_monitor")
_W67_AUDIT_BREACHED = _valid_reth_curve_adapter_eip170_audit(variant="defer_eip170_margin_breached")
_W67_AUDIT_HOLD_INC = _valid_reth_curve_adapter_eip170_audit(variant="hold_keep_incumbent_monitor")


WAVE67_CURVE_OSAKA_GAS_DRILL_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "unlock_execution_eligible": {**_W67_DRILL_LIVE, "execution_eligible": True},
    "unlock_release_permitted": {**_W67_DRILL_LIVE, "release_permitted": True},
    "unlock_promotion_evaluated": {**_W67_DRILL_LIVE, "promotion_evaluated": True},
    "unlock_direct_gate": {**_W67_DRILL_LIVE, "counts_toward_direct_5bps_gate": True},
    "shadow_only_false": {**_W67_DRILL_LIVE, "shadow_only": False},
    "observation_only_false": {**_W67_DRILL_LIVE, "observation_only": False},
    "local_fork_only_false": {**_W67_DRILL_LIVE, "local_fork_only": False},
    "nonzero_rpc_cost": {**_W67_DRILL_LIVE, "rpc_cost_usd_micros": 1},
    "bool_rpc_cost": {**_W67_DRILL_LIVE, "rpc_cost_usd_micros": False},
    "bad_status": {**_W67_DRILL_LIVE, "status": "ok"},
    "bad_schema": {**_W67_DRILL_LIVE, "schema": "oasis.reth-curve-osaka-gas-drill.v999"},
    "bad_report_sha256": {**_W67_DRILL_LIVE, "report_sha256": "not-a-sha"},
    "bad_source_file_sha256": {**_W67_DRILL_LIVE, "source_file_sha256": "A" * 64},
    "extra_key": {**_W67_DRILL_LIVE, "extra_field": 1},
    "missing_key": {k: v for k, v in _W67_DRILL_LIVE.items() if k != "delta_vs_470k_gas"},
    "available_not_bool": {**_W67_DRILL_LIVE, "available": 1},
    "unavail_with_non_null_field": {
        "available": False,
        "local_fork_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    },
    "unavail_with_extra_key": {
        "available": False,
        "rogue_key": None,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    },
    "float_fork_block": {**_W67_DRILL_LIVE, "fork_block_number": 26_762_000.0},
    "float_recommended_gas": {
        **_W67_DRILL_LIVE,
        "recommended_calibrated_curve_tx_base_gas": 410_000.0,
    },
    "float_delta_gas": {**_W67_DRILL_LIVE, "delta_vs_470k_gas": -60_000.5},
    "bad_capture_mode": {**_W67_DRILL_LIVE, "capture_mode": "mainnet_live_broadcast"},
    "fork_block_zero": {**_W67_DRILL_LIVE, "fork_block_number": 0},
    "fork_block_hash_zero": {**_W67_DRILL_LIVE, "fork_block_hash": "0x" + "0" * 64},
    "fork_block_hash_upper": {**_W67_DRILL_LIVE, "fork_block_hash": "0x" + "A" * 64},
    "bad_hardfork": {**_W67_DRILL_LIVE, "hardfork": "shanghai"},
    "size_count_zero": {
        **_W67_DRILL_LIVE,
        "size_count": 0,
        "executed_size_count": 0,
        "failed_size_count": 0,
    },
    "size_count_17": {**_W67_DRILL_LIVE, "size_count": 17, "executed_size_count": 17},
    "executed_zero": {
        **_W67_DRILL_LIVE,
        "executed_size_count": 0,
        "failed_size_count": 6,
        "all_sizes_executed": False,
    },
    "executed_plus_failed_mismatch": {**_W67_DRILL_LIVE, "executed_size_count": 5},
    "all_sizes_executed_false_when_all_ran": {**_W67_DRILL_LIVE, "all_sizes_executed": False},
    "all_sizes_executed_true_when_failed": {**_W67_DRILL_RAISE, "all_sizes_executed": True},
    "all_exact_0wei_false_when_zero_drift": {**_W67_DRILL_LIVE, "all_exact_0wei_parity": False},
    "all_exact_0wei_true_when_nonzero_drift": {
        **_W67_DRILL_RAISE,
        "all_exact_0wei_parity": True,
    },
    "drift_wei_nonzero_but_bps_zero": {
        **_W67_DRILL_LIVE,
        "max_abs_evm_vs_get_dy_drift_wei": "1",
        "all_exact_0wei_parity": False,
    },
    "drift_wei_zero_but_bps_nonzero": {
        **_W67_DRILL_LIVE,
        "max_evm_vs_get_dy_drift_bps": 1,
        "all_exact_0wei_parity": False,
    },
    "within_1bps_false_when_drift_0": {**_W67_DRILL_LIVE, "all_within_1bps_parity": False},
    "within_1bps_true_when_drift_2": {
        **_W67_DRILL_RAISE,
        "max_evm_vs_get_dy_drift_bps": 2,
        "all_within_1bps_parity": True,
    },
    "probe_match_not_opt_bool": {**_W67_DRILL_LIVE, "all_probe_get_dy_match_0wei": "true"},
    "lb_conservative_not_opt_bool": {
        **_W67_DRILL_LIVE,
        "all_offline_lower_bound_conservative": 1,
    },
    "negative_drift_wei_str": {**_W67_DRILL_LIVE, "max_abs_evm_vs_get_dy_drift_wei": "-1"},
    "uint256_overflow_drift_wei": {
        **_W67_DRILL_LIVE,
        "max_abs_evm_vs_get_dy_drift_wei": str(1 << 256),
        "max_evm_vs_get_dy_drift_bps": 1,
        "all_exact_0wei_parity": False,
    },
    "median_exchange_below_21k": {**_W67_DRILL_LIVE, "median_curve_exchange_gas": 20_999},
    "max_exchange_lt_median": {
        **_W67_DRILL_LIVE,
        "max_curve_exchange_gas": _W67_DRILL_LIVE["median_curve_exchange_gas"] - 1,
    },
    "median_burn_below_21k": {**_W67_DRILL_LIVE, "median_reth_burn_gas": 20_999},
    "overhead_above_1m": {**_W67_DRILL_LIVE, "ekubo_first_hop_overhead_gas": 1_000_001},
    "max_calibrated_lt_median": {
        **_W67_DRILL_LIVE,
        "median_calibrated_curve_tx_total_gas": (
            _W67_DRILL_LIVE["max_calibrated_curve_tx_total_gas"] + 1
        ),
    },
    "max_calibrated_below_component_floor": {
        **_W67_DRILL_LIVE,
        "max_curve_exchange_gas": 500_000,
    },
    "single_size_gas_sum_mismatch": {
        **_W67_DRILL_SINGLE,
        "median_reth_burn_gas": _W67_DRILL_SINGLE["median_reth_burn_gas"] + 1,
    },
    "wrong_conservative_baseline": {
        **_W67_DRILL_LIVE,
        "conservative_baseline_gas": 465_000,
        "delta_vs_470k_gas": -55_000,
    },
    "recommended_gas_formula_mismatch": {
        **_W67_DRILL_LIVE,
        "recommended_calibrated_curve_tx_base_gas": 415_000,
        "delta_vs_470k_gas": -55_000,
    },
    "delta_vs_470k_mismatch": {**_W67_DRILL_LIVE, "delta_vs_470k_gas": -61_000},
    "delta_vs_470k_bool": {**_W67_DRILL_EXACT, "delta_vs_470k_gas": False},
    "verdict_wrong_for_headroom": {
        **_W67_DRILL_LIVE,
        "gas_calibration_verdict": CURVE_OSAKA_VERDICT_RAISE,
    },
    "verdict_wrong_for_exact": {
        **_W67_DRILL_EXACT,
        "gas_calibration_verdict": CURVE_OSAKA_VERDICT_HEADROOM,
    },
    "verdict_wrong_for_raise": {
        **_W67_DRILL_RAISE,
        "gas_calibration_verdict": CURVE_OSAKA_VERDICT_EXACT,
    },
    "unknown_verdict": {**_W67_DRILL_LIVE, "gas_calibration_verdict": "deploy_now"},
}


WAVE67_CURVE_ADAPTER_EIP170_AUDIT_CORRUPT_CASES: dict[str, dict[str, Any]] = {
    "unlock_execution_eligible": {**_W67_AUDIT_READY, "execution_eligible": True},
    "unlock_release_permitted": {**_W67_AUDIT_READY, "release_permitted": True},
    "unlock_promotion_evaluated": {**_W67_AUDIT_READY, "promotion_evaluated": True},
    "unlock_direct_gate": {**_W67_AUDIT_READY, "counts_toward_direct_5bps_gate": True},
    "shadow_only_false": {**_W67_AUDIT_READY, "shadow_only": False},
    "observation_only_false": {**_W67_AUDIT_READY, "observation_only": False},
    "contract_modified_true": {**_W67_AUDIT_READY, "contract_modified": True},
    "nonzero_rpc_requests": {**_W67_AUDIT_READY, "rpc_requests_used": 1},
    "bool_rpc_requests": {**_W67_AUDIT_READY, "rpc_requests_used": False},
    "nonzero_rpc_cost": {**_W67_AUDIT_READY, "rpc_cost_usd_micros": 1},
    "bool_rpc_cost": {**_W67_AUDIT_READY, "rpc_cost_usd_micros": False},
    "bad_status": {**_W67_AUDIT_READY, "status": "ok"},
    "bad_schema": {**_W67_AUDIT_READY, "schema": "oasis.reth-curve-adapter-eip170-audit.v999"},
    "bad_report_sha256": {**_W67_AUDIT_READY, "report_sha256": "not-a-sha"},
    "bad_source_file_sha256": {**_W67_AUDIT_READY, "source_file_sha256": "A" * 64},
    "extra_key": {**_W67_AUDIT_READY, "extra_field": 1},
    "missing_key": {k: v for k, v in _W67_AUDIT_READY.items() if k != "selector_hex"},
    "available_not_bool": {**_W67_AUDIT_READY, "available": 1},
    "unavail_with_non_null_field": {
        "available": False,
        "contract_modified": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    },
    "unavail_with_extra_key": {
        "available": False,
        "rogue_key": None,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    },
    "float_runtime_bytes": {**_W67_AUDIT_READY, "runtime_bytecode_bytes": 22_147.0},
    "float_projected_margin": {**_W67_AUDIT_READY, "projected_remaining_margin_bytes": 1_229.5},
    "runtime_bytes_zero": {
        **_W67_AUDIT_READY,
        "runtime_bytecode_bytes": 0,
        "remaining_eip170_margin_bytes": 24_576,
    },
    "wrong_eip170_limit": {
        **_W67_AUDIT_READY,
        "eip170_limit_bytes": 25_000,
        "remaining_eip170_margin_bytes": 25_000 - 22_147,
    },
    "eip170_margin_mismatch": {**_W67_AUDIT_READY, "remaining_eip170_margin_bytes": 2_430},
    "within_eip170_false_when_positive": {**_W67_AUDIT_READY, "within_eip170_limit": False},
    "creation_bytes_zero": {
        **_W67_AUDIT_READY,
        "creation_bytecode_bytes": 0,
        "remaining_eip3860_margin_bytes": 49_152,
    },
    "wrong_eip3860_limit": {
        **_W67_AUDIT_READY,
        "eip3860_initcode_limit_bytes": 50_000,
        "remaining_eip3860_margin_bytes": 50_000 - 22_980,
    },
    "eip3860_margin_mismatch": {**_W67_AUDIT_READY, "remaining_eip3860_margin_bytes": 26_173},
    "within_eip3860_false_when_positive": {**_W67_AUDIT_READY, "within_eip3860_limit": False},
    "bad_runtime_keccak": {**_W67_AUDIT_READY, "runtime_bytecode_keccak256": "0x" + "A" * 64},
    "adapter_bytes_too_low": {
        **_W67_AUDIT_READY,
        "estimated_curve_adapter_bytes": 6,
        "projected_runtime_bytes": 22_153,
        "projected_remaining_margin_bytes": 24_576 - 22_153,
    },
    "adapter_bytes_above_1200": {
        **_W67_AUDIT_READY,
        "estimated_curve_adapter_bytes": 1_201,
        "projected_runtime_bytes": 23_348,
        "projected_remaining_margin_bytes": 1_228,
    },
    "safe_floor_above_eip170": {**_W67_AUDIT_READY, "safe_margin_floor_bytes": 24_577},
    "projected_runtime_mismatch": {**_W67_AUDIT_READY, "projected_runtime_bytes": 23_348},
    "projected_margin_mismatch": {**_W67_AUDIT_READY, "projected_remaining_margin_bytes": 1_230},
    "fits_safely_false_when_above_floor": {
        **_W67_AUDIT_READY,
        "fits_within_eip170_safely": False,
        "contract_prototype_readiness": CURVE_ADAPTER_READINESS_DEFER,
        "readiness_reason": CURVE_ADAPTER_REASON_EIP170_BREACHED,
    },
    "fits_safely_true_when_below_floor": {
        **_W67_AUDIT_BREACHED,
        "fits_within_eip170_safely": True,
        "contract_prototype_readiness": CURVE_ADAPTER_READINESS_READY,
        "readiness_reason": CURVE_ADAPTER_REASON_READY,
    },
    "wrong_selector_hex": {**_W67_AUDIT_READY, "selector_hex": "0xdeadbeef"},
    "wrong_packed_calldata_bytes": {**_W67_AUDIT_READY, "packed_calldata_bytes": 164},
    "wrong_calldata_bytes_saved": {
        **_W67_AUDIT_READY,
        "calldata_bytes_saved_vs_standard_abi": 192,
    },
    "selector_non_collision_false": {
        **_W67_AUDIT_READY,
        "selector_non_collision_verified": False,
    },
    "eip2028_not_div_by_4": {**_W67_AUDIT_READY, "eip2028_calldata_gas": 1_617},
    "eip2028_mod3_token_invalid": {
        **_W67_AUDIT_READY,
        "eip2028_calldata_gas": 588,
        "eip7623_calldata_floor_gas": 1_470,
    },
    "eip2028_below_min": {
        **_W67_AUDIT_READY,
        "eip2028_calldata_gas": 580,
        "eip7623_calldata_floor_gas": 1_450,
    },
    "eip7623_floor_mismatch": {
        **_W67_AUDIT_READY,
        "eip7623_calldata_floor_gas": _W67_AUDIT_READY["eip7623_calldata_floor_gas"] + 10,
    },
    "monitor_verified_false_when_provided": {**_W67_AUDIT_READY, "monitor_verified": False},
    "monitor_verified_true_when_absent": {**_W67_AUDIT_ABSENT, "monitor_verified": True},
    "monitor_sha_null_when_provided": {**_W67_AUDIT_READY, "monitor_report_sha256": None},
    "monitor_sha_present_when_absent": {
        **_W67_AUDIT_ABSENT,
        "monitor_report_sha256": "a" * 64,
    },
    "monitor_sha_bad_hex": {**_W67_AUDIT_READY, "monitor_report_sha256": "not-a-sha"},
    "safety_invariants_false": {**_W67_AUDIT_READY, "safety_invariants_all_passed": False},
    "unknown_readiness": {**_W67_AUDIT_READY, "contract_prototype_readiness": "deploy_live"},
    "unknown_reason": {**_W67_AUDIT_READY, "readiness_reason": "trust_me"},
    "breached_floor_claims_ready": {
        **_W67_AUDIT_BREACHED,
        "contract_prototype_readiness": CURVE_ADAPTER_READINESS_READY,
        "readiness_reason": CURVE_ADAPTER_REASON_READY,
    },
    "breached_floor_wrong_defer_reason": {
        **_W67_AUDIT_BREACHED,
        "readiness_reason": CURVE_ADAPTER_REASON_COMPANION,
    },
    "absent_monitor_claims_ready": {
        **_W67_AUDIT_ABSENT,
        "contract_prototype_readiness": CURVE_ADAPTER_READINESS_READY,
        "readiness_reason": CURVE_ADAPTER_REASON_READY,
    },
    "absent_monitor_wrong_hold_reason": {
        **_W67_AUDIT_ABSENT,
        "readiness_reason": CURVE_ADAPTER_REASON_KEEP_INCUMBENT,
    },
    "ready_with_wrong_reason": {
        **_W67_AUDIT_READY,
        "readiness_reason": CURVE_ADAPTER_REASON_COMPANION,
    },
    "defer_with_safe_floor_wrong_reason": {
        **_W67_AUDIT_COMP,
        "readiness_reason": CURVE_ADAPTER_REASON_EIP170_BREACHED,
    },
    "hold_with_monitor_claims_absent_reason": {
        **_W67_AUDIT_HOLD_INC,
        "readiness_reason": CURVE_ADAPTER_REASON_MONITOR_ABSENT,
    },
}


def test_wave67_40th_and_41st_api_50key_e2e_and_legacy_40_41_43_45_47_48_compat(
    tmp_path: Path,
) -> None:
    """Wave 67 40th & 41st serve 200 across all 6 routes, hit 50-key manifest & keep compat."""
    forecast_doc = _sample_wave62_saturn_exit_settlement_forecast_cli_artifacts()[
        "block_26759161_live_queue_bypassed"
    ]
    forecast_path = tmp_path / "exit_settlement_forecast_32.json"
    forecast_path.write_bytes(canonical_json(forecast_doc))
    curve_doc = _sample_wave63_curve_venues_probe_cli_artifacts()["live_3rpc_wsteth_win"]
    curve_path = tmp_path / "curve_venues_probe_33.json"
    curve_path.write_bytes(canonical_json(curve_doc))
    sweep_doc = _sample_wave63_dual_deep_crossover_sweep_cli_artifacts()[
        "live_16_to_56_eth_osaka_agreed"
    ]
    sweep_path = tmp_path / "dual_deep_crossover_sweep_34.json"
    sweep_path.write_bytes(canonical_json(sweep_doc))
    tri_doc = _sample_wave64_tri_deep_curve_eval_cli_artifacts()[
        "cross_block_drift_plus3_eval_bytecode"
    ]
    tri_path = tmp_path / "tri_deep_curve_eval_35.json"
    tri_path.write_bytes(canonical_json(tri_doc))
    fluid_doc = _sample_wave64_fluid_wsteth_probe_cli_artifacts()[
        "live_2rpc_ekubo_56eth_crossover_112eth_cliff"
    ]
    fluid_path = tmp_path / "fluid_wsteth_probe_36.json"
    fluid_path.write_bytes(canonical_json(fluid_doc))
    disjoint_doc = _sample_wave65_tri_deep_fluid_disjoint_cli_artifacts()[
        "live_same_block_companion_verdict"
    ]
    disjoint_path = tmp_path / "tri_deep_fluid_disjoint_37.json"
    disjoint_path.write_bytes(canonical_json(disjoint_doc))
    pbs3_doc = _sample_wave65_tri_deep_3tx_shadow_bundle_cli_artifacts()[
        "fluid_disjoint_reverse_waterfall"
    ]
    pbs3_path = tmp_path / "tri_deep_3tx_shadow_bundle_38.json"
    pbs3_path.write_bytes(canonical_json(pbs3_doc))
    monitor_doc = _w66_monitor_cli_artifacts()["live_3block_monolithic_first"]
    monitor_path = tmp_path / "tri_deep_fluid_monitor_39.json"
    monitor_path.write_bytes(canonical_json(monitor_doc))

    drill_docs = _w67_drill_cli_artifacts()
    drill_path = tmp_path / "curve_osaka_gas_drill_40.json"
    drill_path.write_bytes(canonical_json(drill_docs["live_osaka_headroom_with_probe"]))
    audit_docs = _w67_audit_cli_artifacts()
    audit_path = tmp_path / "curve_adapter_eip170_audit_41.json"
    audit_path.write_bytes(canonical_json(audit_docs["ready_monolithic_with_monitor"]))

    run_full = tmp_path / "radar-w67-full-50key"
    manifest_full = radar_cli.run_radar(
        mode="synthetic",
        out_dir=run_full,
        now_ms=NOW_MS,
        bench_iters=5,
        reth_saturn_exit_settlement_forecast_json=forecast_path,
        reth_curve_venues_probe_json=curve_path,
        reth_dual_deep_crossover_sweep_json=sweep_path,
        reth_tri_deep_curve_eval_json=tri_path,
        reth_fluid_wsteth_probe_json=fluid_path,
        reth_tri_deep_fluid_disjoint_json=disjoint_path,
        reth_tri_deep_3tx_shadow_bundle_json=pbs3_path,
        reth_tri_deep_fluid_monitor_json=monitor_path,
        reth_curve_osaka_gas_drill_json=drill_path,
        reth_curve_adapter_eip170_audit_json=audit_path,
    )
    assert (
        manifest_full["reth_curve_osaka_gas_drill_sha256"]
        == drill_docs["live_osaka_headroom_with_probe"]["report_sha256"]
    )
    assert (
        manifest_full["reth_curve_adapter_eip170_audit_sha256"]
        == audit_docs["ready_monolithic_with_monitor"]["report_sha256"]
    )
    # Verify final 50-key manifest capacity: 9 base + 3 burn + 38 wave digest keys = 50!
    assert len(routers_radar._WAVE_RESEARCH_SECTION_KEYS) == 38
    assert 9 + 3 + len(routers_radar._WAVE_RESEARCH_SECTION_KEYS) == 50

    with _radar_client(tmp_path, run_full) as client:
        bodies = {}
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 200, route
            bodies[route] = resp.json()
        summary = bodies["/api/v1/radar/summary"]
        engines = bodies["/api/v1/radar/engines"]["engines"]
        reth_burn = bodies["/api/v1/radar/reth-burn"]

        dsec = reth_burn["reth_curve_osaka_gas_drill"]
        assert summary["reth_curve_osaka_gas_drill"] == dsec
        assert engines["reth_curve_osaka_gas_drill"] == dsec
        assert set(dsec) == _CURVE_OSAKA_GAS_DRILL_SECTION_KEYS
        assert dsec["available"] is True
        assert dsec["status"] == "verified"
        assert dsec["schema"] == CURVE_OSAKA_DRILL_SCHEMA
        assert dsec["gas_calibration_verdict"] == CURVE_OSAKA_VERDICT_HEADROOM
        assert dsec["recommended_calibrated_curve_tx_base_gas"] == 410_000
        assert dsec["delta_vs_470k_gas"] == -60_000
        assert dsec["local_fork_only"] is True
        assert dsec["rpc_cost_usd_micros"] == 0
        assert dsec["execution_eligible"] is False
        assert dsec["counts_toward_direct_5bps_gate"] is False
        assert all(type(v) is not float for v in dsec.values())

        asec = reth_burn["reth_curve_adapter_eip170_audit"]
        assert summary["reth_curve_adapter_eip170_audit"] == asec
        assert engines["reth_curve_adapter_eip170_audit"] == asec
        assert set(asec) == _CURVE_ADAPTER_EIP170_AUDIT_SECTION_KEYS
        assert asec["available"] is True
        assert asec["status"] == "verified"
        assert asec["schema"] == CURVE_ADAPTER_EIP170_AUDIT_SCHEMA
        assert asec["contract_prototype_readiness"] == CURVE_ADAPTER_READINESS_READY
        assert asec["fits_within_eip170_safely"] is True
        assert asec["packed_calldata_bytes"] == 146
        assert asec["selector_hex"] == "0xbb890557"
        assert asec["contract_modified"] is False
        assert asec["rpc_requests_used"] == 0
        assert asec["rpc_cost_usd_micros"] == 0
        assert asec["execution_eligible"] is False
        assert asec["counts_toward_direct_5bps_gate"] is False
        assert all(type(v) is not float for v in asec.values())

    for d_var in (
        "offline_exact_470k_no_probe",
        "offline_raise_above_470k_partial_drift",
        "offline_single_size",
    ):
        vp = tmp_path / f"drill_api_{d_var}.json"
        vp.write_bytes(canonical_json(drill_docs[d_var]))
        vr = tmp_path / f"radar-w67-api-drill-{d_var}"
        radar_cli.run_radar(
            mode="synthetic",
            out_dir=vr,
            now_ms=NOW_MS,
            bench_iters=5,
            reth_curve_osaka_gas_drill_json=vp,
        )
        with _radar_client(tmp_path, vr) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 200, (d_var, route)
            vs = client.get("/api/v1/radar/reth-burn").json()["reth_curve_osaka_gas_drill"]
            assert (
                vs["gas_calibration_verdict"]
                == drill_docs[d_var]["summary"]["gas_calibration_verdict"]
            )

    for a_var in (
        "hold_monitor_absent",
        "defer_companion_tx3_monitor",
        "defer_eip170_margin_breached",
        "hold_keep_incumbent_monitor",
    ):
        vp = tmp_path / f"audit_api_{a_var}.json"
        vp.write_bytes(canonical_json(audit_docs[a_var]))
        vr = tmp_path / f"radar-w67-api-audit-{a_var}"
        radar_cli.run_radar(
            mode="synthetic",
            out_dir=vr,
            now_ms=NOW_MS,
            bench_iters=5,
            reth_curve_adapter_eip170_audit_json=vp,
        )
        with _radar_client(tmp_path, vr) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 200, (a_var, route)
            vs = client.get("/api/v1/radar/reth-burn").json()["reth_curve_adapter_eip170_audit"]
            assert (
                vs["contract_prototype_readiness"]
                == audit_docs[a_var]["readiness_decision"]["contract_prototype_readiness"]
            )

    # Full backward compatibility across legacy 40/41/43/45/47/48-key manifests.
    for leg_name, leg_kwargs in (
        ("legacy-40key", {}),
        ("legacy-41key", {"reth_saturn_exit_settlement_forecast_json": forecast_path}),
        (
            "legacy-43key",
            {
                "reth_saturn_exit_settlement_forecast_json": forecast_path,
                "reth_curve_venues_probe_json": curve_path,
                "reth_dual_deep_crossover_sweep_json": sweep_path,
            },
        ),
        (
            "legacy-45key",
            {
                "reth_saturn_exit_settlement_forecast_json": forecast_path,
                "reth_curve_venues_probe_json": curve_path,
                "reth_dual_deep_crossover_sweep_json": sweep_path,
                "reth_tri_deep_curve_eval_json": tri_path,
                "reth_fluid_wsteth_probe_json": fluid_path,
            },
        ),
        (
            "legacy-47key",
            {
                "reth_saturn_exit_settlement_forecast_json": forecast_path,
                "reth_curve_venues_probe_json": curve_path,
                "reth_dual_deep_crossover_sweep_json": sweep_path,
                "reth_tri_deep_curve_eval_json": tri_path,
                "reth_fluid_wsteth_probe_json": fluid_path,
                "reth_tri_deep_fluid_disjoint_json": disjoint_path,
                "reth_tri_deep_3tx_shadow_bundle_json": pbs3_path,
            },
        ),
        (
            "legacy-48key",
            {
                "reth_saturn_exit_settlement_forecast_json": forecast_path,
                "reth_curve_venues_probe_json": curve_path,
                "reth_dual_deep_crossover_sweep_json": sweep_path,
                "reth_tri_deep_curve_eval_json": tri_path,
                "reth_fluid_wsteth_probe_json": fluid_path,
                "reth_tri_deep_fluid_disjoint_json": disjoint_path,
                "reth_tri_deep_3tx_shadow_bundle_json": pbs3_path,
                "reth_tri_deep_fluid_monitor_json": monitor_path,
            },
        ),
    ):
        run_leg = tmp_path / f"radar-w67-{leg_name}"
        radar_cli.run_radar(
            mode="synthetic",
            out_dir=run_leg,
            now_ms=NOW_MS,
            bench_iters=5,
            **leg_kwargs,
        )
        with _radar_client(tmp_path, run_leg) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 200, (leg_name, route)
            reth_leg = client.get("/api/v1/radar/reth-burn").json()
            assert "reth_curve_osaka_gas_drill" not in reth_leg
            assert "reth_curve_adapter_eip170_audit" not in reth_leg

    # Explicit unavailable sentinels + nullable manifest digests serve 200 cleanly.
    unavail_report = _v2_report()
    unavail_sentinel = {
        "available": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    unavail_report["reth_curve_osaka_gas_drill"] = dict(unavail_sentinel)
    unavail_report["reth_curve_adapter_eip170_audit"] = dict(unavail_sentinel)
    unavail_dir, _ = _write_radar_bundle(
        tmp_path / "radar-w67-unavail-null-manifest",
        unavail_report,
        manifest_overrides={
            "reth_curve_osaka_gas_drill_sha256": None,
            "reth_curve_adapter_eip170_audit_sha256": None,
        },
    )
    with _radar_client(tmp_path, unavail_dir) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 200, route
        reth_u = client.get("/api/v1/radar/reth-burn").json()
        assert reth_u["reth_curve_osaka_gas_drill"]["available"] is False
        assert set(reth_u["reth_curve_osaka_gas_drill"]) == _CURVE_OSAKA_GAS_DRILL_SECTION_KEYS
        assert reth_u["reth_curve_adapter_eip170_audit"]["available"] is False
        assert (
            set(reth_u["reth_curve_adapter_eip170_audit"])
            == _CURVE_ADAPTER_EIP170_AUDIT_SECTION_KEYS
        )

    assert _build_reth_curve_osaka_gas_drill(_W67_DRILL_LIVE) == _W67_DRILL_LIVE
    assert _build_reth_curve_osaka_gas_drill(_W67_DRILL_EXACT) == _W67_DRILL_EXACT
    assert _build_reth_curve_osaka_gas_drill(_W67_DRILL_RAISE) == _W67_DRILL_RAISE
    assert _build_reth_curve_osaka_gas_drill(_W67_DRILL_SINGLE) == _W67_DRILL_SINGLE
    assert _build_reth_curve_adapter_eip170_audit(_W67_AUDIT_READY) == _W67_AUDIT_READY
    assert _build_reth_curve_adapter_eip170_audit(_W67_AUDIT_ABSENT) == _W67_AUDIT_ABSENT
    assert _build_reth_curve_adapter_eip170_audit(_W67_AUDIT_COMP) == _W67_AUDIT_COMP
    assert _build_reth_curve_adapter_eip170_audit(_W67_AUDIT_BREACHED) == _W67_AUDIT_BREACHED
    assert _build_reth_curve_adapter_eip170_audit(_W67_AUDIT_HOLD_INC) == _W67_AUDIT_HOLD_INC


@pytest.mark.parametrize("case", sorted(WAVE67_CURVE_OSAKA_GAS_DRILL_CORRUPT_CASES))
def test_wave67_curve_osaka_gas_drill_corrupt_sections_fail_closed_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    """Manifest-resealed semantic tampers on 40th MUST return HTTP 503 across all 6 routes."""
    assert len(WAVE67_CURVE_OSAKA_GAS_DRILL_CORRUPT_CASES) >= 50
    corrupt_sec = WAVE67_CURVE_OSAKA_GAS_DRILL_CORRUPT_CASES[case]
    report = _v2_report()
    report["reth_curve_osaka_gas_drill"] = corrupt_sec
    manifest_overrides: dict[str, Any] = {}
    if isinstance(corrupt_sec.get("report_sha256"), str):
        manifest_overrides["reth_curve_osaka_gas_drill_sha256"] = corrupt_sec["report_sha256"]
    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w67-drill-{case}",
        report,
        manifest_overrides=manifest_overrides,
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503, (case, route)
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


@pytest.mark.parametrize("case", sorted(WAVE67_CURVE_ADAPTER_EIP170_AUDIT_CORRUPT_CASES))
def test_wave67_curve_adapter_eip170_audit_corrupt_sections_fail_closed_all_routes(
    tmp_path: Path,
    case: str,
) -> None:
    """Manifest-resealed semantic tampers on 41st MUST return HTTP 503 across all 6 routes."""
    assert len(WAVE67_CURVE_ADAPTER_EIP170_AUDIT_CORRUPT_CASES) >= 55
    corrupt_sec = WAVE67_CURVE_ADAPTER_EIP170_AUDIT_CORRUPT_CASES[case]
    report = _v2_report()
    report["reth_curve_adapter_eip170_audit"] = corrupt_sec
    manifest_overrides: dict[str, Any] = {}
    if isinstance(corrupt_sec.get("report_sha256"), str):
        manifest_overrides["reth_curve_adapter_eip170_audit_sha256"] = corrupt_sec["report_sha256"]
    run_dir, _ = _write_radar_bundle(
        tmp_path / f"radar-bad-w67-audit-{case}",
        report,
        manifest_overrides=manifest_overrides,
    )
    with _radar_client(tmp_path, run_dir) as client:
        for route in RADAR_ROUTES:
            resp = client.get(route)
            assert resp.status_code == 503, (case, route)
            assert resp.json() == {"detail": "opportunity radar bundle unavailable or corrupt"}


def test_wave67_raw_manifest_digest_and_null_conflict_fail_closed_all_six_routes(
    tmp_path: Path,
) -> None:
    """Raw tampers, digest mismatches, orphans, and null-on-available fail closed 6/6."""
    report = _v2_report()
    report["reth_curve_osaka_gas_drill"] = copy.deepcopy(_W67_DRILL_LIVE)
    report["reth_curve_adapter_eip170_audit"] = copy.deepcopy(_W67_AUDIT_READY)
    base_manifest = {
        "reth_curve_osaka_gas_drill_sha256": _W67_DRILL_LIVE["report_sha256"],
        "reth_curve_adapter_eip170_audit_sha256": _W67_AUDIT_READY["report_sha256"],
    }

    run_raw, _ = _write_radar_bundle(
        tmp_path / "radar-bad-w67-raw",
        report,
        manifest_overrides=base_manifest,
    )
    raw_bytes = (run_raw / "radar_report.json").read_bytes()
    tampered = raw_bytes.replace(
        b'"contract_modified":false',
        b'"contract_modified":true',
    )
    assert tampered != raw_bytes
    (run_raw / "radar_report.json").write_bytes(tampered)
    with _radar_client(tmp_path, run_raw) as client:
        for route in RADAR_ROUTES:
            assert client.get(route).status_code == 503, route

    for bad_key in (
        "reth_curve_osaka_gas_drill_sha256",
        "reth_curve_adapter_eip170_audit_sha256",
    ):
        run_bad_sha, _ = _write_radar_bundle(
            tmp_path / f"radar-bad-w67-sha-{bad_key}",
            report,
            manifest_overrides={**base_manifest, bad_key: "f" * 64},
        )
        with _radar_client(tmp_path, run_bad_sha) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 503, (bad_key, route)

        run_null, _ = _write_radar_bundle(
            tmp_path / f"radar-bad-w67-null-{bad_key}",
            report,
            manifest_overrides={**base_manifest, bad_key: None},
        )
        with _radar_client(tmp_path, run_null) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 503, (bad_key, route)

        run_orphan, _ = _write_radar_bundle(
            tmp_path / f"radar-bad-w67-orphan-{bad_key}",
            _v2_report(),
            manifest_overrides={bad_key: base_manifest[bad_key]},
        )
        with _radar_client(tmp_path, run_orphan) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 503, (bad_key, route)

        run_badhex, _ = _write_radar_bundle(
            tmp_path / f"radar-bad-w67-badhex-{bad_key}",
            report,
            manifest_overrides={**base_manifest, bad_key: "not-a-digest"},
        )
        with _radar_client(tmp_path, run_badhex) as client:
            for route in RADAR_ROUTES:
                assert client.get(route).status_code == 503, (bad_key, route)
