"""Opportunity radar read model. GET-only; bundles are size-bounded and SHA-256 verified."""

import copy
import json
import math
import os
import re
import stat
from collections import Counter
from collections.abc import Mapping
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query

from ..fastpath.cl_multitick_router import UINT256_MAX as _LIVE_DEPOSIT_REGIME_UINT256_MAX
from ..fastpath.reth_burnable_collateral_regime import (
    CAPTURE_MODE_OFFLINE as _BURNABLE_COLLATERAL_CAPTURE_OFFLINE,
)
from ..fastpath.reth_burnable_collateral_regime import (
    LEGACY_ROCKET_DEPOSIT_POOL_ADDRESS as _BURNABLE_COLLATERAL_LEGACY_DP_ADDRESS,
)
from ..fastpath.reth_burnable_collateral_regime import (
    REPORT_SCHEMA as _BURNABLE_COLLATERAL_REGIME_SCHEMA,
)
from ..fastpath.reth_burnable_collateral_regime import (
    RETH_TOKEN_ADDRESS as _BURNABLE_COLLATERAL_RETH_TOKEN_ADDRESS,
)
from ..fastpath.reth_burnable_collateral_regime import (
    ROCKET_STORAGE_ADDRESS as _BURNABLE_COLLATERAL_ROCKET_STORAGE_ADDRESS,
)
from ..fastpath.reth_burnable_collateral_regime import (
    VALID_CAPTURE_MODES as _BURNABLE_COLLATERAL_CAPTURE_MODES,
)
from ..fastpath.reth_burnable_collateral_regime import (
    VALID_COLLATERAL_SOURCES as _BURNABLE_COLLATERAL_SOURCES,
)
from ..fastpath.reth_burnable_collateral_regime import (
    VALID_COMPUTE_BACKENDS as _BURNABLE_COLLATERAL_COMPUTE_BACKENDS,
)
from ..fastpath.reth_burnable_collateral_regime import (
    VALID_IMMEDIATE_ACTIONABILITIES as _BURNABLE_COLLATERAL_ACTIONABILITIES,
)
from ..fastpath.reth_burnable_collateral_regime import (
    ZERO_ADDRESS as _BURNABLE_COLLATERAL_ZERO_ADDRESS,
)
from ..fastpath.reth_burnable_collateral_regime import (
    classify_immediate_actionability as _classify_burnable_collateral_actionability,
)
from ..fastpath.reth_curve_adapter_spec import (
    ATOMIC_EKUBO_WSTETH_CURVE_PACKED_CALLDATA_BYTES as _CURVE_ADAPTER_PACKED_BYTES,
)
from ..fastpath.reth_curve_adapter_spec import (
    ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR_HEX as _CURVE_ADAPTER_SELECTOR_HEX,
)
from ..fastpath.reth_curve_adapter_spec import (
    CALLDATA_BYTES_SAVED_VS_STANDARD_ABI as _CURVE_ADAPTER_BYTES_SAVED,
)
from ..fastpath.reth_curve_adapter_spec import (
    EIP170_LIMIT_BYTES as _CURVE_ADAPTER_EIP170_LIMIT,
)
from ..fastpath.reth_curve_adapter_spec import (
    EIP3860_INITCODE_LIMIT_BYTES as _CURVE_ADAPTER_EIP3860_LIMIT,
)
from ..fastpath.reth_curve_adapter_spec import (
    MAX_CURVE_ADAPTER_BUDGET_BYTES as _CURVE_ADAPTER_MAX_BUDGET,
)
from ..fastpath.reth_curve_adapter_spec import (
    READINESS_DEFER_TO_COMPANION_TX3_DESIGN as _CURVE_ADAPTER_READINESS_DEFER,
)
from ..fastpath.reth_curve_adapter_spec import (
    READINESS_HOLD_PENDING_MULTIBLOCK_EVIDENCE as _CURVE_ADAPTER_READINESS_HOLD,
)
from ..fastpath.reth_curve_adapter_spec import (
    READINESS_READY_FOR_ISOLATED_ANVIL_PROTOTYPE as _CURVE_ADAPTER_READINESS_READY,
)
from ..fastpath.reth_curve_adapter_spec import (
    REASON_DEFER_EIP170_MARGIN_BREACHED as _CURVE_ADAPTER_REASON_EIP170_BREACHED,
)
from ..fastpath.reth_curve_adapter_spec import (
    REASON_DEFER_MONITOR_RECOMMENDS_COMPANION_TX3 as _CURVE_ADAPTER_REASON_COMPANION,
)
from ..fastpath.reth_curve_adapter_spec import (
    REASON_HOLD_MONITOR_ABSENT as _CURVE_ADAPTER_REASON_MONITOR_ABSENT,
)
from ..fastpath.reth_curve_adapter_spec import (
    REASON_HOLD_MONITOR_INSUFFICIENT_SAMPLES as _CURVE_ADAPTER_REASON_INSUFFICIENT,
)
from ..fastpath.reth_curve_adapter_spec import (
    REASON_HOLD_MONITOR_KEEP_INCUMBENT as _CURVE_ADAPTER_REASON_KEEP_INCUMBENT,
)
from ..fastpath.reth_curve_adapter_spec import (
    REASON_HOLD_MONITOR_SAME_BLOCK_SAMPLES_BELOW_FLOOR as _CURVE_ADAPTER_REASON_BELOW_FLOOR,
)
from ..fastpath.reth_curve_adapter_spec import (
    REASON_READY_EIP170_AND_MONOLITHIC_CONSENSUS as _CURVE_ADAPTER_REASON_READY,
)
from ..fastpath.reth_curve_adapter_spec import (
    RETH_CURVE_ADAPTER_EIP170_AUDIT_SCHEMA as _CURVE_ADAPTER_EIP170_AUDIT_SCHEMA,
)
from ..fastpath.reth_curve_adapter_spec import (
    VALID_CONTRACT_PROTOTYPE_READINESS as _CURVE_ADAPTER_VALID_READINESS,
)
from ..fastpath.reth_curve_adapter_spec import (
    VALID_READINESS_REASONS as _CURVE_ADAPTER_VALID_REASONS,
)
from ..fastpath.reth_curve_osaka_drill import (
    CONSERVATIVE_CURVE_WSTETH_TX_BASE_GAS as _CURVE_OSAKA_DRILL_BASELINE_GAS,
)
from ..fastpath.reth_curve_osaka_drill import (
    CURVE_OSAKA_DRILL_SCHEMA as _CURVE_OSAKA_DRILL_SCHEMA,
)
from ..fastpath.reth_curve_osaka_drill import (
    MAX_DRILL_SIZES_LEN as _CURVE_OSAKA_DRILL_MAX_SIZES,
)
from ..fastpath.reth_curve_osaka_drill import (
    MAX_EKUBO_FIRST_HOP_OVERHEAD_GAS as _CURVE_OSAKA_DRILL_MAX_OVERHEAD_GAS,
)
from ..fastpath.reth_curve_osaka_drill import (
    MAX_RECEIPT_GAS_USED as _CURVE_OSAKA_DRILL_MAX_RECEIPT_GAS,
)
from ..fastpath.reth_curve_osaka_drill import (
    MIN_DRILL_SIZES_LEN as _CURVE_OSAKA_DRILL_MIN_SIZES,
)
from ..fastpath.reth_curve_osaka_drill import (
    MIN_EKUBO_FIRST_HOP_OVERHEAD_GAS as _CURVE_OSAKA_DRILL_MIN_OVERHEAD_GAS,
)
from ..fastpath.reth_curve_osaka_drill import (
    MIN_RECEIPT_GAS_USED as _CURVE_OSAKA_DRILL_MIN_RECEIPT_GAS,
)
from ..fastpath.reth_curve_osaka_drill import (
    PARITY_TOLERANCE_BPS as _CURVE_OSAKA_DRILL_PARITY_TOL_BPS,
)
from ..fastpath.reth_curve_osaka_drill import (
    RECOMMENDED_GAS_BUFFER_STEP as _CURVE_OSAKA_DRILL_BUFFER_STEP,
)
from ..fastpath.reth_curve_osaka_drill import (
    SUPPORTED_HARDFORKS as _CURVE_OSAKA_DRILL_HARDFORKS,
)
from ..fastpath.reth_curve_osaka_drill import (
    VALID_CAPTURE_MODES as _CURVE_OSAKA_DRILL_CAPTURE_MODES,
)
from ..fastpath.reth_curve_osaka_drill import (
    VALID_GAS_CALIBRATION_VERDICTS as _CURVE_OSAKA_DRILL_VERDICTS,
)
from ..fastpath.reth_curve_osaka_drill import (
    classify_gas_calibration_verdict as _classify_curve_osaka_gas_verdict,
)
from ..fastpath.reth_curve_osaka_drill import (
    compute_recommended_curve_tx_base_gas as _compute_curve_osaka_rec_gas,
)
from ..fastpath.reth_curve_venues import (
    ADAPTER_VERDICT_SET as _CURVE_VENUES_ADAPTER_VERDICTS,
)
from ..fastpath.reth_curve_venues import (
    CANONICAL_CURVE_POOL_KEYS as _CURVE_VENUES_CANONICAL_POOL_KEYS,
)
from ..fastpath.reth_curve_venues import (
    CANONICAL_CURVE_POOLS as _CURVE_VENUES_CANONICAL_POOLS,
)
from ..fastpath.reth_curve_venues import (
    CAPTURE_MODE_OFFLINE_SNAPSHOT as _CURVE_VENUES_CAPTURE_OFFLINE,
)
from ..fastpath.reth_curve_venues import (
    CAPTURE_MODES as _CURVE_VENUES_CAPTURE_MODES,
)
from ..fastpath.reth_curve_venues import (
    CURVE_VENUES_PROBE_SCHEMA as _CURVE_VENUES_PROBE_SCHEMA,
)
from ..fastpath.reth_curve_venues import (
    EXECUTOR_EIP170_BYTECODE_MARGIN_BYTES as _CURVE_VENUES_EIP170_MARGIN_BYTES,
)
from ..fastpath.reth_curve_venues import (
    LIVE_THREE_RPC_EXPECTED_REQUESTS as _CURVE_VENUES_LIVE_3RPC,
)
from ..fastpath.reth_curve_venues import (
    LIVE_TWO_RPC_EXPECTED_REQUESTS as _CURVE_VENUES_LIVE_2RPC,
)
from ..fastpath.reth_curve_venues import (
    ROLE_DIRECT_WETH_RETH as _CURVE_VENUES_ROLE_DIRECT,
)
from ..fastpath.reth_curve_venues import (
    ROLE_SECOND_LEG_WSTETH_RETH as _CURVE_VENUES_ROLE_WSTETH,
)
from ..fastpath.reth_curve_venues import (
    compute_adapter_verdict as _compute_curve_adapter_verdict,
)
from ..fastpath.reth_dual_deep_multiblock import (
    DRILL_SCHEMA as _DUAL_DEEP_MB_DRILL_SCHEMA,
)
from ..fastpath.reth_dual_deep_multiblock import (
    MAX_BLOCKS as _DUAL_DEEP_MB_MAX_BLOCKS,
)
from ..fastpath.reth_dual_deep_multiblock import (
    MAX_SURGE_COUNT as _DUAL_DEEP_MB_MAX_SURGES,
)
from ..fastpath.reth_dual_deep_multiblock import (
    MEDIAN_FORMULA as _DUAL_DEEP_MB_MEDIAN_FORMULA,
)
from ..fastpath.reth_dual_deep_multiblock import (
    MIN_BLOCKS as _DUAL_DEEP_MB_MIN_BLOCKS,
)
from ..fastpath.reth_dual_deep_multiblock import (
    MIN_TX_GAS as _DUAL_DEEP_MB_MIN_TX_GAS,
)
from ..fastpath.reth_dual_deep_multiblock import (
    MULTIBLOCK_REPLAY_SCHEMA as _DUAL_DEEP_MULTIBLOCK_SCHEMA,
)
from ..fastpath.reth_dual_deep_multiblock import (
    VERDICT_PRESERVE_EIP170_USE_2TX as _DUAL_DEEP_MB_VERDICT_PRESERVE,
)
from ..fastpath.reth_dual_deep_multiblock import (
    VERDICT_REVIEW_1TX_ENTRYPOINT as _DUAL_DEEP_MB_VERDICT_REVIEW,
)
from ..fastpath.reth_dual_deep_multiblock import (
    WIN_RATE_BPS_FORMULA as _DUAL_DEEP_MB_WIN_RATE_FORMULA,
)
from ..fastpath.reth_dual_deep_shadow import (
    CAPTURE_MODE_OFFLINE as _DUAL_DEEP_SWEEP_CAPTURE_OFFLINE,
)
from ..fastpath.reth_dual_deep_shadow import (
    SHADOW_BUNDLE_SCHEMA as _DUAL_DEEP_SHADOW_BUNDLE_SCHEMA,
)
from ..fastpath.reth_dual_deep_shadow import (
    VALID_CAPTURE_MODES as _DUAL_DEEP_SWEEP_CAPTURE_MODES,
)
from ..fastpath.reth_dual_deep_shadow import (
    verify_dual_deep_2tx_shadow_bundle_report,
)
from ..fastpath.reth_dual_deep_shadow_monitor import (
    SHADOW_MONITOR_SCHEMA as _DUAL_DEEP_SHADOW_MONITOR_SCHEMA,
)
from ..fastpath.reth_dual_deep_shadow_monitor import (
    verify_dual_deep_2tx_shadow_monitor_report,
)
from ..fastpath.reth_dual_deep_whale import (
    MAX_MIN_DUAL_LEG_RETH_WEI,
)
from ..fastpath.reth_dual_deep_whale import (
    MAX_PER_CROSSED_TICK_GAS as _LIVE_DEPOSIT_REGIME_MAX_TICK_GAS,
)
from ..fastpath.reth_dual_deep_whale import (
    MAX_RUST_DUAL_DEEP_BASE_FEES as _LIVE_DEPOSIT_REGIME_MAX_BASE_FEES,
)
from ..fastpath.reth_dual_deep_whale import (
    MAX_RUST_DUAL_DEEP_SURGES as _LIVE_DEPOSIT_REGIME_MAX_SURGES,
)
from ..fastpath.reth_dual_deep_whale import (
    MIN_TX_GAS as _LIVE_DEPOSIT_REGIME_MIN_TX_GAS,
)
from ..fastpath.reth_dual_deep_whale import (
    SINGLE_VENUES as _LIVE_DEPOSIT_REGIME_SINGLE_VENUES,
)
from ..fastpath.reth_dual_deep_whale import (
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX as _DUAL_DEEP_SHADOW_PLAN_2TX,
)
from ..fastpath.reth_dual_deep_whale import (
    STRATEGY_EKUBO_DIRECT_ONLY as _DUAL_DEEP_SHADOW_PLAN_EKUBO,
)
from ..fastpath.reth_dual_deep_whale import (
    STRATEGY_WSTETH_TWO_HOP_ONLY as _DUAL_DEEP_SHADOW_PLAN_WSTETH,
)
from ..fastpath.reth_dual_deep_whale import (
    WAD as _DUAL_DEEP_SHADOW_WAD,
)
from ..fastpath.reth_dual_deep_whale import (
    WINNER_NONE_PROFITABLE as _DUAL_DEEP_SHADOW_PLAN_NONE,
)
from ..fastpath.reth_fluid_wsteth_probe import (
    ADAPTER_VERDICT_SET as _FLUID_WSTETH_ADAPTER_VERDICTS,
)
from ..fastpath.reth_fluid_wsteth_probe import (
    CAPTURE_MODE_OFFLINE_SNAPSHOT as _FLUID_WSTETH_CAPTURE_OFFLINE,
)
from ..fastpath.reth_fluid_wsteth_probe import (
    CAPTURE_MODES as _FLUID_WSTETH_CAPTURE_MODES,
)
from ..fastpath.reth_fluid_wsteth_probe import (
    EIP170_EXECUTOR_REMAINING_BYTES as _FLUID_WSTETH_EIP170_MARGIN_BYTES,
)
from ..fastpath.reth_fluid_wsteth_probe import (
    FLUID_WSTETH_ETH_POOL_ADDRESS as _FLUID_WSTETH_POOL_ADDRESS,
)
from ..fastpath.reth_fluid_wsteth_probe import (
    FLUID_WSTETH_ETH_POOL_KEY as _FLUID_WSTETH_POOL_KEY,
)
from ..fastpath.reth_fluid_wsteth_probe import (
    FLUID_WSTETH_PROBE_SCHEMA as _FLUID_WSTETH_PROBE_SCHEMA,
)
from ..fastpath.reth_fluid_wsteth_probe import (
    LIVE_TWO_RPC_EXPECTED_REQUESTS as _FLUID_WSTETH_LIVE_2RPC,
)
from ..fastpath.reth_fluid_wsteth_probe import (
    MAX_LADDER_LEN as _FLUID_WSTETH_MAX_LADDER_LEN,
)
from ..fastpath.reth_fluid_wsteth_probe import (
    MAX_LADDER_SIZE_ETH as _FLUID_WSTETH_MAX_SIZE_ETH,
)
from ..fastpath.reth_fluid_wsteth_probe import (
    MILLIBPS_SCALE as _FLUID_WSTETH_MILLIBPS_SCALE,
)
from ..fastpath.reth_fluid_wsteth_probe import (
    MIN_LADDER_LEN as _FLUID_WSTETH_MIN_LADDER_LEN,
)
from ..fastpath.reth_fluid_wsteth_probe import (
    PIPS_SCALE as _FLUID_WSTETH_PIPS_SCALE,
)
from ..fastpath.reth_fluid_wsteth_probe import (
    VERDICT_KEEP_EKUBO_FIRST_HOP_ONLY as _FLUID_WSTETH_VERDICT_KEEP,
)
from ..fastpath.reth_live_deposit_regime import (
    CAPTURE_MODE_OFFLINE as _LIVE_DEPOSIT_REGIME_CAPTURE_OFFLINE,
)
from ..fastpath.reth_live_deposit_regime import (
    REPORT_SCHEMA as _LIVE_DEPOSIT_REGIME_SCHEMA,
)
from ..fastpath.reth_live_deposit_regime import (
    VALID_CAPTURE_MODES as _LIVE_DEPOSIT_REGIME_CAPTURE_MODES,
)
from ..fastpath.reth_live_deposit_regime import (
    VALID_COMPUTE_BACKENDS as _LIVE_DEPOSIT_REGIME_COMPUTE_BACKENDS,
)
from ..fastpath.reth_live_deposit_regime import (
    VALID_DEPOSIT_POOL_SOURCES as _LIVE_DEPOSIT_REGIME_DEPOSIT_POOL_SOURCES,
)
from ..fastpath.reth_live_deposit_regime import (
    VALID_LIVE_ACTIONABILITIES as _LIVE_DEPOSIT_REGIME_ACTIONABILITIES,
)
from ..fastpath.reth_live_deposit_regime import (
    classify_live_actionability as _classify_live_deposit_regime_actionability,
)
from ..fastpath.reth_saturn_el_balance_watch import (
    EL_BALANCE_WATCH_SCHEMA as _SATURN_EL_BALANCE_WATCH_SCHEMA,
)
from ..fastpath.reth_saturn_el_balance_watch import (
    ROCKET_DEPOSIT_POOL_ADDRESS as _LIVE_DEPOSIT_REGIME_DEPOSIT_POOL_ADDRESS,
)
from ..fastpath.reth_saturn_el_balance_watch import (
    ROCKET_DEPOSIT_POOL_KEY_HEX as _SATURN_ROCKET_DEPOSIT_POOL_KEY_HEX,
)
from ..fastpath.reth_saturn_el_balance_watch import (
    compute_cl_window_approaching_or_crossed,
    determine_el_watch_verdict,
    verify_saturn_el_balance_watch_report,
)
from ..fastpath.reth_saturn_exit_settlement import (
    ABI_VERSION_SET as _SATURN_EXIT_FORECAST_ABI_VERSIONS,
)
from ..fastpath.reth_saturn_exit_settlement import (
    CAPTURE_MODE_OFFLINE_SNAPSHOT as _SATURN_EXIT_FORECAST_CAPTURE_OFFLINE,
)
from ..fastpath.reth_saturn_exit_settlement import (
    CAPTURE_MODES as _SATURN_EXIT_FORECAST_CAPTURE_MODES,
)
from ..fastpath.reth_saturn_exit_settlement import (
    EPOCH_SECONDS as _SATURN_EXIT_FORECAST_EPOCH_SECONDS,
)
from ..fastpath.reth_saturn_exit_settlement import (
    EXIT_SETTLEMENT_FORECAST_SCHEMA as _SATURN_EXIT_SETTLEMENT_FORECAST_SCHEMA,
)
from ..fastpath.reth_saturn_exit_settlement import (
    LIVE_FORECAST_EXPECTED_REQUESTS as _SATURN_EXIT_FORECAST_LIVE_REQUESTS,
)
from ..fastpath.reth_saturn_exit_settlement import (
    MAX_DELAY_EPOCHS as _SATURN_EXIT_FORECAST_MAX_DELAY_EPOCHS,
)
from ..fastpath.reth_saturn_exit_settlement import (
    MAX_DISSOLVE_SECONDS as _SATURN_EXIT_FORECAST_MAX_DISSOLVE_SECONDS,
)
from ..fastpath.reth_saturn_exit_settlement import (
    UINT64_MAX as _SATURN_EXIT_FORECAST_UINT64_MAX,
)
from ..fastpath.reth_saturn_exit_settlement import (
    UINT256_MAX as _SATURN_EXIT_FORECAST_UINT256_MAX,
)
from ..fastpath.reth_saturn_exit_settlement import (
    VALIDATOR_DEPOSIT_BALANCE_WEI as _SATURN_EXIT_FORECAST_VAL_DEPOSIT_WEI,
)
from ..fastpath.reth_saturn_joint_watch import (
    JOINT_WATCH_SCHEMA as _SATURN_JOINT_WATCH_SCHEMA,
)
from ..fastpath.reth_saturn_joint_watch import (
    VERDICT_QUIET_COUNTDOWN as _SATURN_JOINT_WATCH_VERDICT_QUIET,
)
from ..fastpath.reth_saturn_joint_watch import (
    determine_joint_watch_verdict,
    verify_saturn_joint_watch_report,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    ALERT_INFO as _SATURN_CAL_ALERT_INFO,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    ALERT_LEVEL_SET as _SATURN_CAL_ALERT_SET,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    ALERT_LEVELS_LOW_TO_HIGH as _SATURN_CAL_ALERT_LEVELS,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    BREAKEVEN_SPREAD_BPS as _SATURN_CAL_BREAKEVEN_SPREAD_BPS,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    CALENDAR_SCHEMA as _SATURN_UNLOCK_CALENDAR_SCHEMA,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    FAR_FUTURE_EPOCH as _SATURN_CAL_FAR_FUTURE_EPOCH,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    JS_MAX_SAFE_INT as _SATURN_CAL_JS_MAX_SAFE_INT,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    LIFECYCLE_STATE_SET as _SATURN_CAL_LIFECYCLE_SET,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    LIFECYCLE_STATES_ORDERED as _SATURN_CAL_LIFECYCLE_STATES,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    LOCKED_LIFECYCLE_STATES as _SATURN_CAL_LOCKED_STATES,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    MAX_ALLOWED_PROJECTED_ADDITIONAL_ETH_WEI as _SATURN_CAL_MAX_PROJ_ADD_WEI,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    MAX_ALLOWED_PROJECTION_HORIZON_SECONDS as _SATURN_CAL_MAX_PROJ_HORIZON_S,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    MAX_MEGAPOOL_1D_GAS as _SATURN_CAL_MAX_MP_1D_GAS,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    MAX_TRACKED_MEGAPOOLS as _SATURN_EXIT_FORECAST_MAX_MEGAPOOLS,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    MAX_VALIDATORS_PER_MEGAPOOL as _SATURN_EXIT_FORECAST_MAX_VALIDATORS_PER_MP,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    MILLIGWEI_WEI as _SATURN_CAL_MILLIGWEI_WEI,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    MIN_MEGAPOOL_1D_GAS as _SATURN_CAL_MIN_MP_1D_GAS,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    POLL_INTERVAL_DRAINED_S as _SATURN_CAL_POLL_DRAINED_S,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    STATE_BEACON_WITHDRAWABLE_AWAITING_FINAL_PROOF as _SATURN_CAL_STATE_AWAITING_PROOF,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    STATE_DISTRIBUTED_OR_DRAINED as _SATURN_CAL_STATE_DRAINED,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    STATE_EXECUTION_UNLOCKED_CALLABLE as _SATURN_CAL_STATE_UNLOCKED_CALLABLE,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    UINT64_MAX as _SATURN_CAL_UINT64_MAX,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    UNLOCKED_LIFECYCLE_STATES as _SATURN_CAL_UNLOCKED_STATES,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    WAD as _SATURN_EXIT_FORECAST_WAD,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    ZERO_ADDRESS as _SATURN_EXIT_FORECAST_ZERO_ADDRESS,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    ZERO_HASH32 as _SATURN_EXIT_FORECAST_ZERO_HASH32,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    ZERO_PUBKEY48 as _SATURN_CAL_ZERO_PUBKEY48,
)
from ..fastpath.reth_saturn_unlock_calendar import (
    classify_megapool_lifecycle_state,
    compute_bounded_accrual_projection,
    compute_breakeven_base_fee_wei,
    determine_alert_level,
    determine_recommended_poll_interval_s,
    format_utc_timestamp,
    megapool_calendar_sort_key,
)
from ..fastpath.reth_saturn_unlock_watcher import (
    WATCHER_SCHEMA as _SATURN_UNLOCK_WATCHER_SCHEMA,
)
from ..fastpath.reth_saturn_unlock_watcher import (
    verify_saturn_unlock_watcher_report,
)
from ..fastpath.reth_tri_deep_3tx_pbs import (
    BRIBE_POLICY_PROPORTIONAL as _TRI_DEEP_3TX_BRIBE_PROPORTIONAL,
)
from ..fastpath.reth_tri_deep_3tx_pbs import (
    BRIBE_POLICY_REVERSE_WATERFALL as _TRI_DEEP_3TX_BRIBE_REVERSE_WATERFALL,
)
from ..fastpath.reth_tri_deep_3tx_pbs import (
    CANONICAL_3TX_PBS_BUILDERS as _TRI_DEEP_3TX_PBS_BUILDERS,
)
from ..fastpath.reth_tri_deep_3tx_pbs import (
    MODE_TRI_DEEP_FLUID_DISJOINT_3TX as _TRI_DEEP_3TX_MODE_FLUID_DISJOINT,
)
from ..fastpath.reth_tri_deep_3tx_pbs import (
    SHADOW_BUNDLE_3TX_SCHEMA as _TRI_DEEP_3TX_SHADOW_BUNDLE_SCHEMA,
)
from ..fastpath.reth_tri_deep_3tx_pbs import (
    VALID_ARCHITECTURE_MODES as _TRI_DEEP_3TX_ARCH_MODES,
)
from ..fastpath.reth_tri_deep_3tx_pbs import (
    VALID_BRIBE_POLICIES as _TRI_DEEP_3TX_BRIBE_POLICIES,
)
from ..fastpath.reth_tri_deep_curve_eval import (
    TRI_DEEP_CURVE_EVAL_SCHEMA as _TRI_DEEP_CURVE_EVAL_SCHEMA,
)
from ..fastpath.reth_tri_deep_curve_eval import (
    VALID_CONTRACT_VERDICTS as _TRI_DEEP_CURVE_EVAL_VERDICTS,
)
from ..fastpath.reth_tri_deep_curve_eval import (
    VERDICT_KEEP_EKUBO_UNIV4_2TX_ONLY as _TRI_DEEP_CURVE_VERDICT_KEEP,
)
from ..fastpath.reth_tri_deep_fluid_disjoint import (
    ARCH_VERDICT_EVALUATE_COMPANION_TX3_FLUID_CURVE_EXECUTOR as _DISJOINT_VERDICT_COMPANION,
)
from ..fastpath.reth_tri_deep_fluid_disjoint import (
    ARCH_VERDICT_EVALUATE_MONOLITHIC_IF_MARGIN_EXPANDED as _DISJOINT_VERDICT_MONOLITHIC,
)
from ..fastpath.reth_tri_deep_fluid_disjoint import (
    ARCH_VERDICT_KEEP_DUAL_DEEP_2TX_ONLY as _DISJOINT_VERDICT_KEEP,
)
from ..fastpath.reth_tri_deep_fluid_disjoint import (
    CAPTURE_MODE_LIVE_SAME_BLOCK as _TRI_DEEP_DISJOINT_CAPTURE_LIVE,
)
from ..fastpath.reth_tri_deep_fluid_disjoint import (
    CAPTURE_MODE_OFFLINE as _TRI_DEEP_DISJOINT_CAPTURE_OFFLINE,
)
from ..fastpath.reth_tri_deep_fluid_disjoint import (
    CAPTURE_MODES as _TRI_DEEP_DISJOINT_CAPTURE_MODES,
)
from ..fastpath.reth_tri_deep_fluid_disjoint import (
    EIP170_MAX_CONTRACT_BYTES as _TRI_DEEP_DISJOINT_EIP170_MAX_BYTES,
)
from ..fastpath.reth_tri_deep_fluid_disjoint import (
    TRI_DEEP_FLUID_DISJOINT_SCHEMA as _TRI_DEEP_FLUID_DISJOINT_SCHEMA,
)
from ..fastpath.reth_tri_deep_fluid_disjoint import (
    VALID_ARCHITECTURE_VERDICTS as _TRI_DEEP_DISJOINT_VERDICTS,
)
from ..fastpath.reth_tri_deep_fluid_monitor import (
    MAX_SAMPLES as _TRI_DEEP_MONITOR_MAX_SAMPLES,
)
from ..fastpath.reth_tri_deep_fluid_monitor import (
    MIN_SAMPLES as _TRI_DEEP_MONITOR_MIN_SAMPLES,
)
from ..fastpath.reth_tri_deep_fluid_monitor import (
    MONITOR_CAPTURE_MODE_LIVE as _TRI_DEEP_MONITOR_CAPTURE_LIVE,
)
from ..fastpath.reth_tri_deep_fluid_monitor import (
    MONITOR_CAPTURE_MODE_MIXED as _TRI_DEEP_MONITOR_CAPTURE_MIXED,
)
from ..fastpath.reth_tri_deep_fluid_monitor import (
    MONITOR_CAPTURE_MODE_OFFLINE as _TRI_DEEP_MONITOR_CAPTURE_OFFLINE,
)
from ..fastpath.reth_tri_deep_fluid_monitor import (
    REC_HOLD_DUAL_DEEP_2TX_INCUMBENT as _TRI_DEEP_MONITOR_REC_HOLD,
)
from ..fastpath.reth_tri_deep_fluid_monitor import (
    REC_INSUFFICIENT_SAMPLES_CONTINUE_SHADOW as _TRI_DEEP_MONITOR_REC_INSUFFICIENT,
)
from ..fastpath.reth_tri_deep_fluid_monitor import (
    REC_PRIORITIZE_COMPANION_TX3_FLUID_CURVE_EXECUTOR as _TRI_DEEP_MONITOR_REC_COMPANION,
)
from ..fastpath.reth_tri_deep_fluid_monitor import (
    REC_PRIORITIZE_MONOLITHIC_CURVE_ONLY_FIRST as _TRI_DEEP_MONITOR_REC_MONOLITHIC,
)
from ..fastpath.reth_tri_deep_fluid_monitor import (
    TRI_DEEP_FLUID_MONITOR_SCHEMA as _TRI_DEEP_FLUID_MONITOR_SCHEMA,
)
from ..fastpath.reth_tri_deep_fluid_monitor import (
    VALID_MONITOR_CAPTURE_MODES as _TRI_DEEP_MONITOR_CAPTURE_MODES,
)
from ..fastpath.reth_tri_deep_fluid_monitor import (
    VALID_ROLLING_RECOMMENDATIONS as _TRI_DEEP_MONITOR_RECOMMENDATIONS,
)
from ..models.common import canonical_json, sha256_hex
from .console_contract import validate_projection
from .deps import AppState, State

router = APIRouter(prefix="/api/v1/radar", tags=["radar"])

_RADAR_SCHEMAS = ("oasis-opportunity-radar-v1", "oasis-opportunity-radar-v2")
_RADAR_JSON_LIMIT = 2 * 1024 * 1024
_METADATA_KEYS = frozenset({"schema_version", "mode", "observed_at_ms", "execution_eligible"})
_UNCONFIGURED_DETAIL = "opportunity radar run not configured"
_CORRUPT_DETAIL = "opportunity radar bundle unavailable or corrupt"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CANONICAL_UINT_STR_RE = re.compile(r"^(?:0|[1-9][0-9]*)$")
_CANONICAL_POS_UINT_STR_RE = re.compile(r"^[1-9][0-9]*$")
_CANONICAL_SIGNED_INT_STR_RE = re.compile(r"^(?:0|-?[1-9][0-9]*)$")
_CANONICAL_UTC_STR_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")
_GWEI_DECIMAL_STR_RE = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$")
_MINIPOOL_ORACLE_SCHEMA = "oasis.reth-minipool-oracle-backtest.v1"
_WSTETH_FORWARD_SCHEMA = "oasis.reth-wsteth-forward-replay.v1"
_ROUTE_ARBITER_ANALYSIS_SCHEMA = "oasis.reth-route-arbiter-analysis.v1"
_ROUTE_ARBITER_JOINT_REPLAY_SCHEMA = "oasis.reth-joint-arbiter-replay.v1"
_ROUTE_ARBITER_SCHEMAS = frozenset(
    {_ROUTE_ARBITER_ANALYSIS_SCHEMA, _ROUTE_ARBITER_JOINT_REPLAY_SCHEMA}
)
_OPPORTUNITY_LIFECYCLE_SCHEMA = "oasis.opportunity-lifecycle-report.v1"
_LIFECYCLE_TIERS = ("fast_only", "bounded_combo", "deep_combo", "insufficient_evidence")
_LIFECYCLE_TIER_SET = frozenset(_LIFECYCLE_TIERS)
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
_WHALE_EXIT_SPLIT_SCHEMA = "oasis.reth-whale-exit-split-analysis.v1"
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
_WHALE_EXIT_SPLIT_PROVENANCE_KEYS = frozenset(
    {
        "chain_id",
        "cl_probe_block_number",
        "cl_probe_block_hash",
        "cl_probe_report_sha256",
        "effective_exchange_rate_wad",
        "exit_input_mode",
        "inflow_taxonomy_report_sha256",
        "wsteth_source_sha256",
        "pbs_drill_report_sha256",
        "rpc_cost_usd_micros",
    }
)
_WHALE_EXIT_SPLIT_SUMMARY_KEYS = frozenset(
    {
        "events_modeled",
        "total_eth_collateral_modeled_wei",
        "total_max_burnable_reth_wei",
        "multivenue_split_beats_single_cells",
        "total_regime_cells",
        "inventory_dominates_cells",
        "hybrid_beats_inventory_only_cells",
        "hybrid_beats_all_single_tx_cells",
        "optimal_winner_inventory_cap_reth_wei",
        "optimal_winner_aggregate_net_profit_wei",
        "max_multivenue_split_gain_vs_single_wei",
        "max_hybrid_gain_vs_inventory_only_wei",
        "average_optimal_burn_utilization_bps",
        "wsteth_two_hop_enabled",
    }
)
_WHALE_EXIT_SPLIT_DOM_ROW_KEYS = frozenset(
    {
        "base_fee_wei",
        "dominant_strategy",
        "best_cell_inventory_cap_reth_wei",
        "best_cell_total_net_profit_wei",
        "max_multivenue_split_gain_vs_single_wei",
        "max_hybrid_gain_vs_inventory_only_wei",
    }
)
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
_SATURN_EXIT_UNLOCKS_TOP_KEYS = frozenset(
    {
        "address",
        "node_address",
        "exiting_validator_count",
        "locked_validator_count",
        "distributable_balance_wei",
        "protocol_share_eth_wei",
        "breakeven_base_fee_wei",
        "status",
        "unlocked_since_baseline",
        "protocol_share_delta_wei",
        "protocol_share_per_1000_blocks_wei",
        "pubkeys_captured_count",
    }
)
_SATURN_EXIT_UNLOCKS_WATCHED_KEYS = frozenset(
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
        "pubkeys_captured_count",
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
_WHALE_OSAKA_DRILL_PROVENANCE_KEYS = frozenset(
    {
        "chain_id",
        "hardfork",
        "anvil_backend",
        "fork_block_number",
        "fork_block_hash",
        "state_block_number",
        "state_block_hash",
        "execution_base_fee_wei",
        "synthetic_whale_deposit_eth_wei",
        "exchange_rate_wad",
        "max_burnable_reth_wei",
        "inventory_refill_cost_bps",
        "bribe_share_bps",
    }
)
_WHALE_OSAKA_DRILL_SUMMARY_KEYS = frozenset(
    {
        "all_strategies_passed",
        "all_invariants_passed",
        "strategies_executed_count",
        "strategies_passed_count",
        "all_zero_wei_residuals",
        "all_single_tokens_burned_verified",
        "tri_split_active_entrypoint",
        "tri_split_active_venues",
        "tri_split_beats_ekubo_single_all_base_fees",
        "tri_split_beats_inventory_light_all_base_fees",
        "gas_used_by_strategy",
        "calldata_bytes_by_strategy",
        "reth_burned_wei_by_strategy",
        "capital_deployed_reth_wei_by_strategy",
        "winners_by_base_fee_wei",
    }
)
_BEACON_COUNTDOWN_SCHEMA = "oasis.reth-beacon-unlock-countdown.v1"
_BEACON_COUNTDOWN_STATE_IDS = frozenset({"finalized", "head"})
_BEACON_COUNTDOWN_GENESIS_TIME = 1_606_824_023
_BEACON_COUNTDOWN_GENESIS_ROOT = (
    "0x4b363db94e286120d76eb905340fdd4e54bfe9f06bf33ff6cf5ad27f511bfe95"
)
_BEACON_COUNTDOWN_SLOTS_PER_EPOCH = 32
_BEACON_COUNTDOWN_SECONDS_PER_SLOT = 12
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
_BEACON_COUNTDOWN_NEXT_KEYS = frozenset(
    {
        "address",
        "unlock_readiness",
        "epochs_until_unlock",
        "seconds_until_unlock",
        "max_withdrawable_epoch",
        "slashed_count",
        "protocol_share_eth_wei",
    }
)
_BEACON_COUNTDOWN_MEGAPOOL_KEYS = frozenset(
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
    }
)
_DUAL_DEEP_WHALE_SCHEMA = "oasis.reth-dual-deep-whale-split.v1"
_DUAL_DEEP_WHALE_CURVE_SOURCES = frozenset(
    {
        "explicit_pool_snapshot",
        "quote_table",
        "osaka_drill_anchored_constant_product",
    }
)
_DUAL_DEEP_WHALE_DEPLOYABLE_WINNERS = frozenset(
    {
        "ekubo_direct_only",
        "wsteth_two_hop_only",
        "dual_deep_sequential_2tx",
        "none_profitable",
    }
)
_DUAL_DEEP_WHALE_CF_WINNERS = frozenset(
    {
        "ekubo_direct_only",
        "wsteth_two_hop_only",
        "dual_deep_sequential_2tx",
        "dual_deep_atomic_1tx_counterfactual",
        "none_profitable",
    }
)
_DUAL_DEEP_WHALE_PROVENANCE_KEYS = frozenset(
    {
        "chain_id",
        "cl_probe_block_number",
        "cl_probe_block_hash",
        "cl_probe_report_sha256",
        "effective_exchange_rate_wad",
        "ekubo_direct_pool_id",
        "wsteth_curve_source",
        "wsteth_source_schema",
        "wsteth_source_sha256",
        "osaka_whale_drill_report_sha256",
    }
)
_DUAL_DEEP_WHALE_PARAMETERS_KEYS = frozenset(
    {
        "surge_deposits_eth_wei",
        "base_fees_wei",
        "ekubo_0d_gas",
        "wsteth_two_hop_0d_gas",
        "sequential_2tx_gas",
        "atomic_1tx_counterfactual_gas",
        "bribe_share_bps",
        "split_grid_steps",
    }
)
_DUAL_DEEP_WHALE_CAPACITY_KEYS = frozenset(
    {
        "max_surge_deposit_eth_wei",
        "max_surge_burnable_reth_wei",
        "ekubo_direct_max_fillable_reth_wei",
        "wsteth_two_hop_max_fillable_reth_wei",
        "combined_disjoint_max_fillable_reth_wei",
    }
)
_DUAL_DEEP_WHALE_SUMMARY_KEYS = frozenset(
    {
        "wsteth_curve_source",
        "surge_count",
        "base_fee_count",
        "total_cells",
        "winner_deployable_today_counts",
        "winner_with_counterfactual_1tx_counts",
        "first_crossover_surge_eth_wei_by_base_fee",
        "first_counterfactual_1tx_crossover_surge_eth_wei_by_base_fee",
        "dual_2tx_wins_count",
        "dual_1tx_wins_count",
        "counterfactual_1tx_winner_flip_count",
        "max_dual_2tx_gain_vs_single_wei",
        "max_dual_1tx_gain_vs_single_wei",
        "max_atomic_1tx_gas_savings_wei",
        "max_feasible_1tx_gas_savings_wei",
        "recommend_1tx_savings_threshold_wei",
        "recommend_new_1tx_contract_entrypoint",
        "recommendation_rationale",
    }
)
_DUAL_DEEP_2TX_DRILL_SCHEMA = "oasis.reth-dual-deep-2tx-osaka-drill.v1"
_DUAL_DEEP_2TX_MAX_SURGES = 16
_DUAL_DEEP_2TX_WINNERS = frozenset(
    {
        "ekubo_direct_only_1tx",
        "wsteth_two_hop_only_1tx",
        "dual_deep_sequential_2tx",
        "none_profitable",
    }
)
_DUAL_DEEP_2TX_PROVENANCE_KEYS = frozenset(
    {
        "chain_id",
        "hardfork",
        "anvil_backend",
        "fork_block_number",
        "fork_block_hash",
        "state_block_number",
        "state_block_hash",
        "execution_base_fee_wei",
        "exchange_rate_wad",
        "ekubo_direct_pool_id",
        "wsteth_leg1_pool_id",
        "wsteth_leg2_pool_id",
        "pool_disjointness_verified",
        "surge_deposits_eth_wei",
        "base_fees_wei",
        "bribe_share_bps",
        "counterfactual_1tx_gas_estimate",
        "counterfactual_only",
    }
)
_DUAL_DEEP_2TX_SUMMARY_KEYS = frozenset(
    {
        "all_surges_passed",
        "all_invariants_passed",
        "surge_count",
        "base_fee_count",
        "total_cells",
        "surges_passed_count",
        "dual_splits_executed_count",
        "dual_splits_passed_count",
        "all_zero_wei_residuals",
        "all_pool_disjointness_verified",
        "all_same_block_verified",
        "all_two_tokens_burned_verified",
        "dual_2tx_wins_count",
        "winner_counts_by_strategy",
        "first_2tx_crossover_surge_eth_wei_by_base_fee",
        "max_dual_2tx_gain_vs_best_single_wei",
        "counterfactual_1tx_gas_estimate",
        "counterfactual_only",
        "max_counterfactual_1tx_gas_savings_wei",
        "measured_gas_by_surge",
    }
)
_DUAL_DEEP_2TX_MEASURED_GAS_KEYS = frozenset(
    {
        "surge_id",
        "synthetic_surge_deposit_eth_wei",
        "ekubo_1tx_gas_used",
        "wsteth_1tx_gas_used",
        "dual_2tx_tx1_gas_used",
        "dual_2tx_tx2_gas_used",
        "dual_2tx_combined_gas_used",
        "dual_split_executed",
    }
)
_WSTETH_POOLS_SNAPSHOT_SCHEMA = "oasis.reth-wsteth-pools-snapshot.v1"
_WSTETH_POOLS_SNAPSHOT_HEX_QTY_RE = re.compile(r"^0x[0-9a-fA-F]{1,64}$")
_WSTETH_POOLS_SNAPSHOT_EKUBO_MIN_TICK = -88_722_883
_WSTETH_POOLS_SNAPSHOT_EKUBO_MAX_TICK = 88_722_883
_WSTETH_POOLS_SNAPSHOT_UNIV4_MIN_TICK = -887_272
_WSTETH_POOLS_SNAPSHOT_UNIV4_MAX_TICK = 887_272
_WSTETH_POOLS_SNAPSHOT_REQUIRED_REQS = 4
_WSTETH_POOLS_SNAPSHOT_PASS1_SUBCALLS = 9
_WSTETH_POOLS_SNAPSHOT_MAX_REQS = 1_000
_WSTETH_POOLS_SNAPSHOT_MAX_WORDS = 32
_WSTETH_POOLS_SNAPSHOT_MAX_TICKS = 64
_WSTETH_POOLS_SNAPSHOT_MAX_EKUBO_STEPS = 64
_WSTETH_POOLS_SNAPSHOT_UNIV4_SPECS: dict[str, tuple[str, int]] = {
    "0xf24af07c4397096fc200645ae2f8b2676428fdea5e52bdef7772827b095b4f4d": (
        "univ4_wsteth_reth_f24af07c",
        1,
    ),
    "0x5a28ed79bed5ce2fd1eb1ba211e7bcba143f0e51df390366a69a60ace80b43cc": (
        "univ4_wsteth_reth_5a28ed79",
        25,
    ),
}
_WSTETH_POOLS_SNAPSHOT_SAMPLE_SIZES = (
    "1000000000000000000",
    "10000000000000000000",
    "20000000000000000000",
    "50000000000000000000",
    "80000000000000000000",
)
_WSTETH_POOLS_SNAPSHOT_PROVENANCE_KEYS = frozenset(
    {
        "chain_id",
        "rpc_url_redacted",
        "block_tag_requested",
        "block_number",
        "block_hash",
        "parent_hash",
        "block_timestamp",
        "base_fee_per_gas_wei",
        "exchange_rate_wad",
        "words_per_pool",
        "requested_max_ticks_per_pool",
        "ekubo_steps",
        "subcall_counts",
        "requests_used",
        "max_requests",
        "rpc_cost_usd_micros",
        "evidence_count",
        "evidence_digest_sha256",
    }
)
_WSTETH_POOLS_SNAPSHOT_SUBCALL_KEYS = frozenset({"pass1_state", "pass2_bitmap", "pass3_ticks"})
_WSTETH_POOLS_SNAPSHOT_SUMMARY_KEYS = frozenset(
    {
        "ekubo_pool_usable",
        "ekubo_active_tick",
        "ekubo_active_liquidity",
        "ekubo_ticks_probed",
        "ekubo_initialized_ticks_found",
        "univ4_usable_pool_count",
        "univ4_bitmap_summary",
        "total_univ4_initialized_ticks_discovered",
        "total_univ4_ticks_fetched",
        "sample_quote_sizes_reth_wei",
        "sample_quote_ladder",
        "sample_ladder_quoted_count",
        "max_sample_quoted_reth_wei",
    }
)
_WSTETH_POOLS_SNAPSHOT_BITMAP_KEYS = frozenset(
    {
        "venue",
        "usable",
        "tick_spacing",
        "active_tick",
        "active_liquidity",
        "words_scanned",
        "total_initialized_ticks_in_window",
        "ticks_fetched",
        "window_start_tick",
        "window_end_tick",
    }
)
_WSTETH_POOLS_SNAPSHOT_LADDER_KEYS = frozenset(
    {
        "reth_out_wei",
        "status",
        "selected_v4_pool_id",
        "selected_v4_venue",
        "eth_in_wei",
        "wsteth_intermediate_wei",
        "effective_eth_per_reth_wad",
        "eth_redeemed_wei",
        "gross_spread_wei",
        "gross_spread_bps",
        "leg1_ticks_crossed",
        "leg2_ticks_crossed",
        "total_ticks_crossed",
    }
)
_SATURN_CAL_LOWER_PUBKEY48_RE = re.compile(r"^0x[0-9a-f]{96}$")
_SATURN_CAL_ALERT_RANK: dict[str, int] = {
    level: idx for idx, level in enumerate(_SATURN_CAL_ALERT_LEVELS)
}
_SATURN_CAL_PROVENANCE_KEYS = frozenset(
    {
        "chain_id",
        "rpc_cost_usd_micros",
        "exit_unlocks_schema",
        "exit_unlocks_sha256",
        "exit_unlocks_block_number",
        "exit_unlocks_block_hash",
        "exit_unlocks_block_timestamp",
        "exit_unlocks_base_fee_per_gas_wei",
        "beacon_countdown_schema",
        "beacon_countdown_sha256",
        "beacon_state_id",
        "beacon_genesis_time",
        "beacon_genesis_validators_root",
        "beacon_source_exit_unlocks_sha256",
        "beacon_source_exit_unlocks_block_number",
        "beacon_head_slot",
        "beacon_head_epoch",
        "beacon_head_root",
        "beacon_head_timestamp_s",
        "beacon_head_utc",
        "allow_independent_snapshots",
        "snapshots_strictly_linked",
        "previous_calendar_schema",
        "previous_calendar_sha256",
        "previous_head_slot",
        "previous_head_epoch",
        "previous_head_timestamp_s",
        "previous_exit_unlocks_block_number",
    }
)
_SATURN_CAL_PARAMETERS_KEYS = frozenset(
    {
        "megapool_1d_gas",
        "breakeven_spread_bps",
        "accrual_projection_enabled",
        "max_projection_horizon_seconds",
        "max_projected_additional_eth_wei",
    }
)
_SATURN_CAL_SCHEDULE_KEYS = frozenset(
    {
        "global_alert_level",
        "recommended_next_poll_seconds",
        "recommended_next_poll_timestamp_s",
        "recommended_next_poll_utc",
        "next_unlock_window",
    }
)
_SATURN_CAL_NEXT_WINDOW_KEYS = frozenset(
    {
        "address",
        "lifecycle_state",
        "alert_level",
        "earliest_unlock_timestamp_s",
        "earliest_unlock_utc",
        "seconds_until_unlock",
        "max_withdrawable_epoch",
        "exiting_validator_count",
        "slashed_validator_count",
        "pending_protocol_share_eth_wei",
        "current_locked_protocol_share_eth_wei",
        "projected_protocol_share_at_unlock_wei",
        "current_breakeven_base_fee_gwei_x1000",
        "recommended_poll_interval_s",
    }
)
_SATURN_CAL_SUMMARY_KEYS = frozenset(
    {
        "megapools_tracked",
        "active_megapools_count",
        "state_counts",
        "alert_level_counts",
        "total_exiting_validators",
        "total_resolved_validators",
        "total_slashed_validators",
        "total_validators_ready_for_final_balance",
        "total_far_future_validators",
        "total_pending_protocol_share_eth_wei",
        "total_locked_protocol_share_eth_wei",
        "total_callable_protocol_share_eth_wei",
        "total_projected_additional_protocol_share_wei",
        "total_projected_protocol_share_at_unlock_wei",
        "global_alert_level",
        "recommended_next_poll_seconds",
        "recommended_next_poll_utc",
    }
)
_SATURN_CAL_MEGAPOOL_KEYS = frozenset(
    {
        "address",
        "node_address",
        "execution_watch_status",
        "beacon_unlock_readiness",
        "lifecycle_state",
        "alert_level",
        "recommended_poll_interval_s",
        "pending_protocol_share_eth_wei",
        "current_locked_protocol_share_eth_wei",
        "current_callable_protocol_share_eth_wei",
        "distributable_balance_wei",
        "eth_balance_wei",
        "protocol_share_per_1000_blocks_wei",
        "projected_additional_protocol_share_wei",
        "projected_protocol_share_at_unlock_wei",
        "accrual_projection",
        "megapool_1d_gas",
        "current_breakeven_base_fee_wei",
        "current_breakeven_base_fee_gwei_x1000",
        "exiting_validator_count",
        "locked_validator_count",
        "validator_count",
        "exiting_pubkeys_captured",
        "exiting_validators_resolved",
        "all_exiting_pubkeys_resolved",
        "slashed_validator_count",
        "validators_ready_for_final_balance",
        "far_future_validator_count",
        "max_withdrawable_epoch",
        "earliest_unlock_slot",
        "epochs_until_unlock",
        "seconds_until_unlock",
        "earliest_unlock_timestamp_s",
        "earliest_unlock_utc",
    }
)
_SATURN_CAL_ACCRUAL_KEYS = frozenset(
    {
        "projection_only",
        "enabled",
        "remaining_blocks_estimate",
        "effective_blocks_used",
        "clamped",
        "projected_additional_protocol_share_wei",
        "projected_protocol_share_at_unlock_wei",
    }
)
_SATURN_CAL_TRANSITIONS_KEYS = frozenset(
    {
        "previous_calendar_sha256",
        "previous_head_slot",
        "current_head_slot",
        "elapsed_slots",
        "elapsed_seconds",
        "elapsed_execution_blocks",
        "state_changes",
        "newly_ready_for_final_balance_validators",
        "newly_unlocked_megapools",
        "newly_slashed_validators",
        "added_megapools",
        "removed_megapools",
        "total_protocol_share_delta_wei",
        "total_locked_protocol_share_delta_wei",
        "countdown_drift_detected",
        "countdown_drifts",
    }
)
_SATURN_CAL_STATE_CHANGE_KEYS = frozenset({"megapool", "from_state", "to_state"})
_SATURN_CAL_VAL_EVENT_KEYS = frozenset(
    {
        "megapool",
        "validator_id",
        "pubkey_hex",
        "beacon_index",
        "status",
        "withdrawable_epoch",
    }
)
_SATURN_CAL_DRIFT_KEYS = frozenset(
    {
        "megapool",
        "previous_max_withdrawable_epoch",
        "current_max_withdrawable_epoch",
        "epoch_delta",
    }
)
_DUAL_DEEP_MB_VALID_VERDICTS = frozenset(
    {_DUAL_DEEP_MB_VERDICT_PRESERVE, _DUAL_DEEP_MB_VERDICT_REVIEW}
)
_DUAL_DEEP_MB_SECTION_KEYS = frozenset(
    {
        "available",
        "schema",
        "report_sha256",
        "real_state_only",
        "shadow_only",
        "raw_signed_tx_redacted",
        "provenance",
        "per_block_summaries",
        "summary",
        "counts_toward_direct_5bps_gate",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
    }
)
_DUAL_DEEP_MB_PROVENANCE_KEYS = frozenset(
    {
        "chain_id",
        "source_drill_schema",
        "source_drill_count",
        "source_drill_sha256s",
        "source_drill_file_sha256s",
        "source_drills_digest_sha256",
        "surge_deposits_eth_wei",
        "base_fees_wei",
        "counterfactual_1tx_gas_estimate",
        "counterfactual_only",
        "median_formula",
        "win_rate_bps_formula",
    }
)
_DUAL_DEEP_MB_BLOCK_SUMMARY_KEYS = frozenset(
    {
        "fork_block_number",
        "fork_block_hash",
        "source_drill_sha256",
        "source_drill_file_sha256",
        "hardfork",
        "anvil_backend",
        "exchange_rate_wad",
        "surges_passed_count",
        "dual_splits_executed_count",
        "dual_2tx_wins_count",
        "ekubo_1tx_wins_count",
        "wsteth_1tx_wins_count",
        "none_profitable_count",
        "total_cells_count",
        "dual_2tx_win_rate_bps",
        "max_dual_2tx_gain_vs_best_single_wei",
        "min_dual_2tx_gain_vs_best_single_wei",
        "max_counterfactual_1tx_gas_savings_wei",
        "combined_gas_min",
        "combined_gas_max",
    }
)
_DUAL_DEEP_MB_SUMMARY_KEYS = frozenset(
    {
        "blocks_evaluated_count",
        "block_number_min",
        "block_number_max",
        "block_span",
        "surge_count",
        "base_fee_count",
        "total_cells_evaluated",
        "dual_2tx_wins_total",
        "dual_2tx_win_rate_bps",
        "ekubo_1tx_wins_total",
        "wsteth_1tx_wins_total",
        "none_profitable_total",
        "all_blocks_invariants_passed",
        "combined_gas_min",
        "combined_gas_median",
        "combined_gas_max",
        "worst_case_dual_2tx_gain_wei",
        "best_case_dual_2tx_gain_wei",
        "counterfactual_only",
        "counterfactual_1tx_gas_estimate",
        "max_counterfactual_1tx_gas_savings_wei",
        "recommend_1tx_savings_threshold_wei",
        "recommend_new_1tx_contract_entrypoint",
        "architectural_verdict",
        "architectural_verdict_rationale",
    }
)
_DUAL_DEEP_SHADOW_REPORT_KEYS = frozenset(
    {
        "schema",
        "disclaimer",
        "shadow_only",
        "unsigned_only",
        "raw_signed_tx_present",
        "broadcast_attempted",
        "rpc_cost_usd_micros",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
        "block_binding",
        "provenance",
        "parameters",
        "plan",
        "anti_self_bid_ledger",
        "shadow_bundle",
        "telemetry",
        "report_sha256",
    }
)
_DUAL_DEEP_SHADOW_SECTION_KEYS = frozenset({"available", "summary"}) | _DUAL_DEEP_SHADOW_REPORT_KEYS
_DUAL_DEEP_SHADOW_PLAN_KEYS = frozenset(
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
_DUAL_DEEP_SHADOW_EMPTY_NON_AUTH_FIELDS = (
    "schema",
    "disclaimer",
    "report_sha256",
    "shadow_only",
    "unsigned_only",
    "raw_signed_tx_present",
    "broadcast_attempted",
    "rpc_cost_usd_micros",
    "block_binding",
    "provenance",
    "parameters",
    "plan",
    "anti_self_bid_ledger",
    "shadow_bundle",
    "telemetry",
    "summary",
)
_DUAL_DEEP_SHADOW_MONITOR_REPORT_KEYS = frozenset(
    {
        "schema",
        "disclaimer",
        "rpc_cost_usd_micros",
        "shadow_only",
        "unsigned_only",
        "raw_signed_tx_present",
        "broadcast_attempted",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
        "provenance",
        "window_summary",
        "drift_metrics",
        "latency_telemetry",
        "safety_invariants",
        "osaka_anvil_parity",
        "per_block_samples",
        "report_sha256",
    }
)
_DUAL_DEEP_SHADOW_MONITOR_SECTION_KEYS = (
    frozenset({"available", "summary"}) | _DUAL_DEEP_SHADOW_MONITOR_REPORT_KEYS
)
_DUAL_DEEP_SHADOW_MONITOR_EMPTY_NON_AUTH_FIELDS = (
    "schema",
    "disclaimer",
    "report_sha256",
    "shadow_only",
    "unsigned_only",
    "raw_signed_tx_present",
    "broadcast_attempted",
    "rpc_cost_usd_micros",
    "provenance",
    "window_summary",
    "drift_metrics",
    "latency_telemetry",
    "safety_invariants",
    "osaka_anvil_parity",
    "per_block_samples",
    "summary",
)
_SATURN_UNLOCK_WATCHER_REPORT_KEYS = frozenset(
    {
        "schema",
        "disclaimer",
        "provenance",
        "calendar_snapshots",
        "parameters",
        "beacon_delta",
        "watcher_status_verdict",
        "material_change_detected",
        "next_recommended_check_seconds",
        "next_recommended_check_timestamp_s",
        "next_recommended_check_utc",
        "summary",
        "queue_diff",
        "horizon_crossings",
        "megapool_diffs",
        "imminent_unlock_clusters",
        "rpc_cost_usd_micros",
        "shadow_only",
        "observation_only",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
        "report_sha256",
    }
)
_SATURN_UNLOCK_WATCHER_SECTION_KEYS = frozenset({"available"}) | _SATURN_UNLOCK_WATCHER_REPORT_KEYS
_SATURN_UNLOCK_WATCHER_EMPTY_NON_AUTH_FIELDS = (
    "schema",
    "disclaimer",
    "report_sha256",
    "shadow_only",
    "observation_only",
    "rpc_cost_usd_micros",
    "provenance",
    "calendar_snapshots",
    "parameters",
    "beacon_delta",
    "watcher_status_verdict",
    "material_change_detected",
    "next_recommended_check_seconds",
    "next_recommended_check_timestamp_s",
    "next_recommended_check_utc",
    "summary",
    "queue_diff",
    "horizon_crossings",
    "megapool_diffs",
    "imminent_unlock_clusters",
)
_SATURN_EL_BALANCE_WATCH_REPORT_KEYS = frozenset(
    {
        "schema",
        "disclaimer",
        "provenance",
        "parameters",
        "baseline_el",
        "current_el",
        "prior_el",
        "cl_context",
        "el_delta",
        "el_watch_verdict",
        "material_activity_detected",
        "summary",
        "megapools",
        "rpc_cost_usd_micros",
        "shadow_only",
        "observation_only",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
        "report_sha256",
    }
)
_SATURN_EL_BALANCE_WATCH_SECTION_KEYS = (
    frozenset({"available"}) | _SATURN_EL_BALANCE_WATCH_REPORT_KEYS
)
_SATURN_EL_BALANCE_WATCH_SECTION_KEYS_WITH_AUDIT = (
    _SATURN_EL_BALANCE_WATCH_SECTION_KEYS | frozenset({"burnable_collateral_audit"})
)
_SATURN_BURNABLE_COLLATERAL_AUDIT_KEYS = frozenset(
    {
        "rocket_storage_address",
        "rocket_deposit_pool_key_bytes32",
        "resolved_deposit_pool_address",
        "legacy_deposit_pool_address",
        "deposit_pool_upgraded_from_legacy",
        "reth_token_address",
        "deposit_pool_balance_wei",
        "deposit_pool_excess_balance_wei",
        "deposit_pool_node_balance_wei",
        "queue_locked_deposit_pool_wei",
        "reth_contract_eth_balance_wei",
        "reth_total_collateral_wei",
        "immediately_burnable_eth_wei",
        "conservation_verified",
        "legacy_deposit_pool_excess_balance_wei",
        "legacy_excess_phantom_wei",
        "legacy_stale_address_phantom_detected",
        "deposit_pool_surge_is_queue_locked",
        "immediate_burnable_surge_detected",
    }
)
_SATURN_EL_BALANCE_WATCH_EMPTY_NON_AUTH_FIELDS = (
    "schema",
    "disclaimer",
    "report_sha256",
    "shadow_only",
    "observation_only",
    "rpc_cost_usd_micros",
    "provenance",
    "parameters",
    "baseline_el",
    "current_el",
    "prior_el",
    "cl_context",
    "el_delta",
    "el_watch_verdict",
    "material_activity_detected",
    "summary",
    "megapools",
)
_SATURN_JOINT_WATCH_REPORT_KEYS = frozenset(
    {
        "schema",
        "disclaimer",
        "sequence_index",
        "provenance",
        "parameters",
        "cl_snapshot",
        "el_snapshot",
        "series_origin",
        "prior_joint",
        "rolling_deltas",
        "rolling_history",
        "joint_verdict",
        "material_activity_detected",
        "summary",
        "megapools",
        "rpc_cost_usd_micros",
        "shadow_only",
        "observation_only",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
        "report_sha256",
    }
)
_SATURN_JOINT_WATCH_SECTION_KEYS = frozenset({"available"}) | _SATURN_JOINT_WATCH_REPORT_KEYS
_SATURN_JOINT_WATCH_SECTION_KEYS_WITH_AUDIT = _SATURN_JOINT_WATCH_SECTION_KEYS | frozenset(
    {"burnable_collateral_audit"}
)
_SATURN_JOINT_WATCH_EMPTY_NON_AUTH_FIELDS = (
    "schema",
    "disclaimer",
    "report_sha256",
    "shadow_only",
    "observation_only",
    "rpc_cost_usd_micros",
    "sequence_index",
    "provenance",
    "parameters",
    "cl_snapshot",
    "el_snapshot",
    "series_origin",
    "prior_joint",
    "rolling_deltas",
    "rolling_history",
    "joint_verdict",
    "material_activity_detected",
    "summary",
    "megapools",
)
_LIVE_DEPOSIT_REGIME_DEPLOYABLE_WINNERS = frozenset(
    {
        _DUAL_DEEP_SHADOW_PLAN_EKUBO,
        _DUAL_DEEP_SHADOW_PLAN_WSTETH,
        _DUAL_DEEP_SHADOW_PLAN_2TX,
        _DUAL_DEEP_SHADOW_PLAN_NONE,
    }
)
_LIVE_DEPOSIT_REGIME_SINGLE_ROUTES = frozenset(
    {
        *_LIVE_DEPOSIT_REGIME_SINGLE_VENUES,
        _DUAL_DEEP_SHADOW_PLAN_NONE,
    }
)
_LIVE_DEPOSIT_REGIME_CROSSOVER_ROUTES = frozenset(_LIVE_DEPOSIT_REGIME_SINGLE_VENUES)
_LIVE_DEPOSIT_REGIME_EMPTY_NON_AUTH_FIELDS = (
    "schema",
    "report_sha256",
    "capture_mode",
    "compute_backend",
    "python_parity_verified",
    "deposit_pool_source",
    "deposit_pool_address",
    "capture_requests_used",
    "rpc_cost_usd_micros",
    "block_number",
    "block_hash",
    "block_timestamp",
    "effective_base_fee_wei",
    "pinned_base_fee_wei",
    "exchange_rate_wad",
    "same_block_verified",
    "dynamic_tick_gas_enabled",
    "ekubo_per_crossed_tick_gas",
    "wsteth_per_crossed_tick_gas",
    "ekubo_0d_gas",
    "wsteth_two_hop_0d_gas",
    "sequential_2tx_gas",
    "live_deposit_pool_wei",
    "max_burnable_reth_wei",
    "live_actionability",
    "live_winner",
    "live_net_profit_wei",
    "best_single_tx_route",
    "best_single_tx_net_profit_wei",
    "dual_2tx_net_profit_wei",
    "dual_2tx_gain_vs_best_single_wei",
    "ekubo_breakeven_base_fee_wei",
    "wsteth_breakeven_base_fee_wei",
    "dual_2tx_breakeven_base_fee_wei",
    "breakeven_base_fee_wei",
    "crossover_reference_single_route",
    "dual_vs_single_crossover_base_fee_wei",
    "smallest_profitable_reference_deposit_wei",
    "smallest_dual_2tx_winning_reference_deposit_wei",
    "deposit_size_count",
    "reference_deposit_count",
    "base_fee_count",
    "frontier_cell_count",
    "dual_2tx_winning_frontier_cell_count",
    "ekubo_winning_frontier_cell_count",
    "wsteth_winning_frontier_cell_count",
    "unprofitable_frontier_cell_count",
    "rust_eval_elapsed_us",
    "shadow_only",
    "observation_only",
)
_LIVE_DEPOSIT_REGIME_SECTION_KEYS = frozenset(
    {
        "available",
        *_LIVE_DEPOSIT_REGIME_EMPTY_NON_AUTH_FIELDS,
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    }
)
_LIVE_DEPOSIT_REGIME_SECTION_KEYS_WITH_MIN_DUAL_LEG = _LIVE_DEPOSIT_REGIME_SECTION_KEYS | frozenset(
    {"min_dual_leg_reth_wei"}
)
_BURNABLE_COLLATERAL_REGIME_EMPTY_NON_AUTH_FIELDS = (
    "schema",
    "report_sha256",
    "capture_mode",
    "compute_backend",
    "python_parity_verified",
    "collateral_source",
    "capture_requests_used",
    "rpc_cost_usd_micros",
    "block_number",
    "block_hash",
    "block_timestamp",
    "effective_base_fee_wei",
    "pinned_base_fee_wei",
    "exchange_rate_wad",
    "same_block_verified",
    "dynamic_tick_gas_enabled",
    "ekubo_per_crossed_tick_gas",
    "wsteth_per_crossed_tick_gas",
    "ekubo_0d_gas",
    "wsteth_two_hop_0d_gas",
    "sequential_2tx_gas",
    "rocket_storage_address",
    "resolved_deposit_pool_address",
    "legacy_deposit_pool_address",
    "deposit_pool_upgraded_from_legacy",
    "reth_token_address",
    "reth_contract_eth_balance_wei",
    "deposit_pool_balance_wei",
    "deposit_pool_excess_balance_wei",
    "deposit_pool_node_balance_wei",
    "reth_total_collateral_wei",
    "conservation_verified",
    "queue_locked_deposit_pool_wei",
    "immediately_burnable_eth_wei",
    "legacy_deposit_pool_excess_balance_wei",
    "legacy_excess_phantom_wei",
    "max_burnable_reth_wei",
    "immediate_actionability",
    "live_winner",
    "live_net_profit_wei",
    "best_single_tx_route",
    "best_single_tx_net_profit_wei",
    "dual_2tx_net_profit_wei",
    "dual_2tx_gain_vs_best_single_wei",
    "ekubo_breakeven_base_fee_wei",
    "wsteth_breakeven_base_fee_wei",
    "dual_2tx_breakeven_base_fee_wei",
    "breakeven_base_fee_wei",
    "crossover_reference_single_route",
    "dual_vs_single_crossover_base_fee_wei",
    "smallest_profitable_megapool_inflow_wei",
    "smallest_dual_2tx_winning_megapool_inflow_wei",
    "phantom_liquidity_trap_detected",
    "phantom_profit_overstatement_wei",
    "legacy_stale_address_phantom_detected",
    "naive_deposit_pool_winner",
    "naive_deposit_pool_net_profit_wei",
    "naive_deposit_pool_breakeven_base_fee_wei",
    "naive_deposit_pool_dual_vs_single_crossover_base_fee_wei",
    "size_count",
    "reference_megapool_inflow_count",
    "base_fee_count",
    "frontier_cell_count",
    "dual_2tx_winning_frontier_cell_count",
    "ekubo_winning_frontier_cell_count",
    "wsteth_winning_frontier_cell_count",
    "unprofitable_frontier_cell_count",
    "rust_eval_elapsed_us",
    "shadow_only",
    "observation_only",
)
_BURNABLE_COLLATERAL_REGIME_SECTION_KEYS = frozenset(
    {
        "available",
        *_BURNABLE_COLLATERAL_REGIME_EMPTY_NON_AUTH_FIELDS,
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    }
)
_BURNABLE_COLLATERAL_REGIME_SECTION_KEYS_WITH_MIN_DUAL_LEG = (
    _BURNABLE_COLLATERAL_REGIME_SECTION_KEYS | frozenset({"min_dual_leg_reth_wei"})
)
_SATURN_EXIT_SETTLEMENT_FORECAST_EMPTY_NON_AUTH_FIELDS = (
    "schema",
    "report_sha256",
    "forecast_binding_sha256",
    "capture_mode",
    "block_number",
    "block_hash",
    "abi_version",
    "el_requests_used",
    "rpc_cost_usd_micros",
    "target_collateral_rate_wad",
    "target_collateral_eth_wei",
    "reth_contract_eth_balance_wei",
    "deposit_pool_excess_balance_wei",
    "immediately_burnable_eth_wei",
    "collateral_shortfall_eth_wei",
    "reth_total_collateral_conservation_verified",
    "buffer_accepts_direct_retention",
    "deposit_pool_balance_wei",
    "deposit_pool_node_balance_wei",
    "minipool_queue_effective_capacity_wei",
    "requested_total_wei",
    "queue_total_demand_wei",
    "queue_deficit_to_excess_wei",
    "deposit_pool_excess_identity_verified",
    "deposit_pool_is_queue_locked",
    "tracked_megapool_count",
    "megapools_with_exiting_validators",
    "total_active_validator_count",
    "total_exiting_validator_count",
    "total_locked_validator_count",
    "total_exiting_to_user_eth_wei",
    "total_exiting_to_node_eth_wei",
    "total_exiting_debt_repaid_eth_wei",
    "aggregate_retained_burnable_eth_wei",
    "aggregate_swept_to_deposit_pool_eth_wei",
    "remaining_collateral_shortfall_after_exits_wei",
    "aggregate_bypasses_deposit_pool_queue",
    "dual_deep_2tx_zone_megapool_count",
    "ekubo_direct_zone_megapool_count",
    "below_min_profitable_megapool_count",
    "no_exclusive_window_epochs",
    "no_exclusive_window_seconds",
    "shortfall_delay_epochs",
    "time_before_dissolve_seconds",
    "earliest_cl_megapool",
    "earliest_cl_unlock_utc",
    "earliest_cl_seconds_until_unlock",
    "shadow_only",
    "observation_only",
)
_SATURN_EXIT_SETTLEMENT_FORECAST_SECTION_KEYS = frozenset(
    {
        "available",
        *_SATURN_EXIT_SETTLEMENT_FORECAST_EMPTY_NON_AUTH_FIELDS,
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    }
)
_CURVE_VENUES_PROBE_DIRECT_POOL_KEYS = frozenset(
    spec.pool_key
    for spec in _CURVE_VENUES_CANONICAL_POOLS
    if spec.leg_role == _CURVE_VENUES_ROLE_DIRECT
)
_CURVE_VENUES_PROBE_WSTETH_POOL_KEYS = frozenset(
    spec.pool_key
    for spec in _CURVE_VENUES_CANONICAL_POOLS
    if spec.leg_role == _CURVE_VENUES_ROLE_WSTETH
)
_CURVE_VENUES_PROBE_CANONICAL_ORDER = {
    key: idx for idx, key in enumerate(_CURVE_VENUES_CANONICAL_POOL_KEYS)
}
_CURVE_VENUES_PROBE_EDGE_BPS_MIN = -10_000
_CURVE_VENUES_PROBE_EDGE_BPS_MAX = 10_000_000
_CURVE_VENUES_PROBE_EMPTY_NON_AUTH_FIELDS = (
    "status",
    "schema",
    "report_sha256",
    "source_file_sha256",
    "block_number",
    "block_hash",
    "probe_mode",
    "rpc_requests_used",
    "pool_count",
    "verified_pool_count",
    "total_reth_reserve_wei",
    "total_tvl_eth_wei",
    "adapter_verdict",
    "best_direct_pool_key",
    "best_direct_edge_bps",
    "best_wsteth_pool_key",
    "best_wsteth_edge_bps",
    "qualifying_pool_keys",
    "eip170_remaining_bytes",
    "rpc_cost_usd_micros",
    "shadow_only",
    "observation_only",
)
_CURVE_VENUES_PROBE_SECTION_KEYS = frozenset(
    {
        "available",
        *_CURVE_VENUES_PROBE_EMPTY_NON_AUTH_FIELDS,
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    }
)
_DUAL_DEEP_CROSSOVER_SWEEP_SCHEMA = "oasis.reth-dual-deep-2tx-crossover-sweep.v1"
_DUAL_DEEP_CROSSOVER_SWEEP_MIN_SURGES = 2
_DUAL_DEEP_CROSSOVER_SWEEP_MAX_SURGES = 16
_DUAL_DEEP_CROSSOVER_SWEEP_EMPTY_NON_AUTH_FIELDS = (
    "status",
    "schema",
    "report_sha256",
    "source_file_sha256",
    "block_number",
    "block_hash",
    "sweep_capture_mode",
    "total_rpc_requests_used",
    "osaka_drill_invocations",
    "surge_count",
    "min_surge_eth_wei",
    "max_surge_eth_wei",
    "effective_base_fee_wei",
    "concentrate_bribe_on_final_tx",
    "crossover_detected",
    "highest_single_tx_surge_eth_wei",
    "lowest_dual_2tx_surge_eth_wei",
    "monotonic_crossover",
    "max_dual_2tx_gain_wei",
    "max_final_tx_bribe_share_bps",
    "osaka_parity_evaluated",
    "all_osaka_winner_agreed",
    "max_osaka_drift_bps",
    "all_safety_invariants_passed",
    "rpc_cost_usd_micros",
    "shadow_only",
    "unsigned_only",
    "raw_signed_tx_present",
    "broadcast_attempted",
)
_DUAL_DEEP_CROSSOVER_SWEEP_SECTION_KEYS = frozenset(
    {
        "available",
        *_DUAL_DEEP_CROSSOVER_SWEEP_EMPTY_NON_AUTH_FIELDS,
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    }
)
_TRI_DEEP_CURVE_EVAL_EIP170_MAX_BYTES = 24_576
_TRI_DEEP_CURVE_EVAL_EMPTY_NON_AUTH_FIELDS = (
    "status",
    "schema",
    "report_sha256",
    "eval_binding_sha256",
    "source_file_sha256",
    "cl_probe_block_number",
    "wsteth_pools_block_number",
    "curve_venues_block_number",
    "same_block_all_three",
    "block_drift_curve_vs_cl",
    "target_curve_pool_key",
    "total_cells",
    "incumbent_win_count",
    "candidate_b_win_count",
    "candidate_c_win_count",
    "none_profitable_count",
    "cells_any_curve_beats_incumbent",
    "max_best_curve_gain_vs_incumbent_wei",
    "max_best_curve_gain_bps_of_incumbent",
    "max_shared_first_hop_marginal_slippage_wei",
    "qualifying_max_c_unshared_potential_wei",
    "curve_adapter_contract_verdict",
    "eip170_executor_remaining_bytes",
    "projected_post_adapter_margin_bytes",
    "rpc_cost_usd_micros",
    "shadow_only",
    "observation_only",
)
_TRI_DEEP_CURVE_EVAL_SECTION_KEYS = frozenset(
    {
        "available",
        *_TRI_DEEP_CURVE_EVAL_EMPTY_NON_AUTH_FIELDS,
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    }
)
_FLUID_WSTETH_IMPACT_MILLIBPS_MIN = -1_000_000_000
_FLUID_WSTETH_IMPACT_MILLIBPS_MAX = _FLUID_WSTETH_MILLIBPS_SCALE
_FLUID_WSTETH_PROBE_EMPTY_NON_AUTH_FIELDS = (
    "status",
    "schema",
    "report_sha256",
    "probe_binding_sha256",
    "source_file_sha256",
    "block_number",
    "block_hash",
    "capture_mode",
    "el_requests_used",
    "pool_key",
    "pool_address",
    "fee_pips",
    "total_available_wsteth_wei",
    "total_available_eth_wei",
    "ladder_count",
    "fluid_quotable_count",
    "ekubo_baseline_available",
    "crossover_size_eth",
    "crossover_size_gross_eth",
    "ekubo_depth_cliff_sizes_eth",
    "max_size_fluid_price_impact_vs_1eth_millibps",
    "first_hop_adapter_verdict",
    "eip170_executor_remaining_bytes",
    "rpc_cost_usd_micros",
    "shadow_only",
    "observation_only",
)
_FLUID_WSTETH_PROBE_SECTION_KEYS = frozenset(
    {
        "available",
        *_FLUID_WSTETH_PROBE_EMPTY_NON_AUTH_FIELDS,
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    }
)
_TRI_DEEP_FLUID_DISJOINT_EMPTY_NON_AUTH_FIELDS = (
    "status",
    "schema",
    "report_sha256",
    "eval_binding_sha256",
    "source_file_sha256",
    "capture_mode",
    "rpc_requests_used",
    "cl_probe_block_number",
    "same_block_all_four",
    "max_block_drift",
    "candidate_d_disjoint_pools_verified",
    "candidate_d_unique_pool_count",
    "candidate_d_shared_pool_count",
    "total_cells",
    "incumbent_win_count",
    "candidate_b_win_count",
    "candidate_c_win_count",
    "candidate_d_win_count",
    "none_profitable_count",
    "cells_candidate_d_beats_incumbent",
    "cells_candidate_d_beats_candidate_c",
    "max_candidate_d_gain_vs_incumbent_wei",
    "max_candidate_d_gain_vs_incumbent_bps",
    "max_candidate_d_gain_vs_candidate_c_wei",
    "max_shared_first_hop_slippage_wei",
    "eip170_architecture_verdict",
    "monolithic_post_margin_bytes",
    "companion_post_margin_bytes",
    "rpc_cost_usd_micros",
    "shadow_only",
    "observation_only",
)
_TRI_DEEP_FLUID_DISJOINT_SECTION_KEYS = frozenset(
    {
        "available",
        *_TRI_DEEP_FLUID_DISJOINT_EMPTY_NON_AUTH_FIELDS,
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    }
)
_TRI_DEEP_3TX_SHADOW_BUNDLE_EMPTY_NON_AUTH_FIELDS = (
    "status",
    "schema",
    "report_sha256",
    "spec_sha256",
    "source_file_sha256",
    "architecture_mode",
    "bribe_policy",
    "builder_count",
    "tx_count",
    "all_legs_pool_disjoint",
    "unique_pool_count",
    "pool_overlap_count",
    "self_bid_collisions_admitted",
    "sequential_depletion_accounted",
    "combined_net_before_bribe_wei",
    "total_policy_bribe_wei",
    "combined_net_profit_after_bribe_wei",
    "final_tx3_bribe_share_bps",
    "bribe_concentration_lift_bps",
    "fluid_disjoint_net_gain_vs_shared_wei",
    "total_gas_used",
    "rpc_cost_usd_micros",
    "shadow_only",
    "observation_only",
    "unsigned_only",
    "raw_signed_tx_present",
    "broadcast_attempted",
)
_TRI_DEEP_3TX_SHADOW_BUNDLE_SECTION_KEYS = frozenset(
    {
        "available",
        *_TRI_DEEP_3TX_SHADOW_BUNDLE_EMPTY_NON_AUTH_FIELDS,
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    }
)
_TRI_DEEP_FLUID_MONITOR_EMPTY_NON_AUTH_FIELDS = (
    "status",
    "schema",
    "report_sha256",
    "monitor_binding_sha256",
    "source_file_sha256",
    "monitor_capture_mode",
    "total_monitor_rpc_requests_used",
    "sample_count",
    "same_block_sample_count",
    "cross_block_sample_count",
    "first_block_number",
    "last_block_number",
    "block_span",
    "max_observed_block_drift",
    "rolling_architecture_recommendation",
    "monolithic_curve_only_same_block_count",
    "monolithic_curve_only_same_block_rate_bps",
    "companion_tx3_same_block_count",
    "companion_tx3_same_block_rate_bps",
    "ekubo_hit_tick_cap_same_block_count",
    "ekubo_hit_tick_cap_same_block_rate_bps",
    "samples_candidate_d_beats_c_count",
    "samples_candidate_d_beats_c_rate_bps",
    "ekubo_capacity_median_wsteth_wei",
    "fluid_available_median_wsteth_wei",
    "curve_reth_reserve_median_wei",
    "candidate_c_gain_median_wei",
    "candidate_d_gain_median_wei",
    "candidate_d_vs_c_gain_median_wei",
    "all_same_block_all_four",
    "rpc_cost_usd_micros",
    "shadow_only",
    "observation_only",
)
_TRI_DEEP_FLUID_MONITOR_SECTION_KEYS = frozenset(
    {
        "available",
        *_TRI_DEEP_FLUID_MONITOR_EMPTY_NON_AUTH_FIELDS,
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    }
)
_CURVE_OSAKA_GAS_DRILL_EMPTY_NON_AUTH_FIELDS = (
    "status",
    "schema",
    "report_sha256",
    "source_file_sha256",
    "capture_mode",
    "fork_block_number",
    "fork_block_hash",
    "hardfork",
    "size_count",
    "executed_size_count",
    "failed_size_count",
    "all_sizes_executed",
    "all_exact_0wei_parity",
    "all_within_1bps_parity",
    "all_burn_eth_parity_0wei",
    "all_probe_get_dy_match_0wei",
    "all_offline_lower_bound_conservative",
    "max_abs_evm_vs_get_dy_drift_wei",
    "max_evm_vs_get_dy_drift_bps",
    "median_curve_exchange_gas",
    "max_curve_exchange_gas",
    "median_reth_burn_gas",
    "ekubo_first_hop_overhead_gas",
    "median_calibrated_curve_tx_total_gas",
    "max_calibrated_curve_tx_total_gas",
    "conservative_baseline_gas",
    "recommended_calibrated_curve_tx_base_gas",
    "gas_calibration_verdict",
    "delta_vs_470k_gas",
    "rpc_cost_usd_micros",
    "shadow_only",
    "observation_only",
    "local_fork_only",
)
_CURVE_OSAKA_GAS_DRILL_SECTION_KEYS = frozenset(
    {
        "available",
        *_CURVE_OSAKA_GAS_DRILL_EMPTY_NON_AUTH_FIELDS,
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    }
)
_CURVE_ADAPTER_MIN_COMPONENT_BYTES = 7
_CURVE_ADAPTER_HOLD_MONITOR_REASONS = frozenset(
    {
        _CURVE_ADAPTER_REASON_BELOW_FLOOR,
        _CURVE_ADAPTER_REASON_INSUFFICIENT,
        _CURVE_ADAPTER_REASON_KEEP_INCUMBENT,
    }
)
_CURVE_ADAPTER_EIP170_AUDIT_EMPTY_NON_AUTH_FIELDS = (
    "status",
    "schema",
    "report_sha256",
    "source_file_sha256",
    "runtime_bytecode_bytes",
    "eip170_limit_bytes",
    "remaining_eip170_margin_bytes",
    "within_eip170_limit",
    "creation_bytecode_bytes",
    "eip3860_initcode_limit_bytes",
    "remaining_eip3860_margin_bytes",
    "within_eip3860_limit",
    "runtime_bytecode_keccak256",
    "estimated_curve_adapter_bytes",
    "safe_margin_floor_bytes",
    "projected_runtime_bytes",
    "projected_remaining_margin_bytes",
    "fits_within_eip170_safely",
    "selector_hex",
    "packed_calldata_bytes",
    "calldata_bytes_saved_vs_standard_abi",
    "selector_non_collision_verified",
    "eip2028_calldata_gas",
    "eip7623_calldata_floor_gas",
    "monitor_provided",
    "monitor_verified",
    "monitor_report_sha256",
    "contract_prototype_readiness",
    "readiness_reason",
    "safety_invariants_all_passed",
    "contract_modified",
    "rpc_requests_used",
    "rpc_cost_usd_micros",
    "shadow_only",
    "observation_only",
)
_CURVE_ADAPTER_EIP170_AUDIT_SECTION_KEYS = frozenset(
    {
        "available",
        *_CURVE_ADAPTER_EIP170_AUDIT_EMPTY_NON_AUTH_FIELDS,
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    }
)
_NULLABLE_WAVE_MANIFEST_KEYS = frozenset(
    {
        "reth_curve_venues_probe_sha256",
        "reth_dual_deep_crossover_sweep_sha256",
        "reth_tri_deep_curve_eval_sha256",
        "reth_fluid_wsteth_probe_sha256",
        "reth_tri_deep_fluid_disjoint_sha256",
        "reth_tri_deep_3tx_shadow_bundle_sha256",
        "reth_tri_deep_fluid_monitor_sha256",
        "reth_curve_osaka_gas_drill_sha256",
        "reth_curve_adapter_eip170_audit_sha256",
    }
)
_BPS_DENOM = 10_000
_MINIPOOL_SHARE_SOURCES = frozenset(
    {"onchain_multicall_verified", "offline_protocol_formula_diagnostic", "mixed"}
)
_WAVE_RESEARCH_SECTION_KEYS = (
    "reth_minipool_oracle",
    "reth_wsteth_forward",
    "reth_route_arbiter",
    "opportunity_lifecycle",
    "reth_campaign_attribution",
    "reth_campaign_closeout",
    "reth_inflow_backtest",
    "reth_deposit_probe",
    "reth_minipool_scan",
    "reth_eip4895_probe",
    "reth_inflow_taxonomy",
    "reth_saturn_scan",
    "reth_whale_exit_split",
    "reth_saturn_exit_unlocks",
    "reth_whale_osaka_drill",
    "reth_beacon_countdown",
    "reth_dual_deep_whale",
    "reth_dual_deep_2tx_drill",
    "reth_wsteth_pools_snapshot",
    "reth_saturn_unlock_calendar",
    "reth_dual_deep_multiblock",
    "reth_dual_deep_shadow_bundle",
    "reth_dual_deep_shadow_monitor",
    "reth_saturn_unlock_watcher",
    "reth_saturn_el_balance_watch",
    "reth_saturn_joint_watch",
    "reth_live_deposit_regime",
    "reth_burnable_collateral_regime",
    "reth_saturn_exit_settlement_forecast",
    "reth_curve_venues_probe",
    "reth_dual_deep_crossover_sweep",
    "reth_tri_deep_curve_eval",
    "reth_fluid_wsteth_probe",
    "reth_tri_deep_fluid_disjoint",
    "reth_tri_deep_3tx_shadow_bundle",
    "reth_tri_deep_fluid_monitor",
    "reth_curve_osaka_gas_drill",
    "reth_curve_adapter_eip170_audit",
)
_DIRECT_QUOTE_STATUSES = frozenset(
    {"within_threshold", "outside_threshold", "insufficient_evidence"}
)


def _finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("non-finite radar number")
    return value


def _radar_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Validate every object, including engine payloads returned verbatim."""
    section = dict(pairs)
    if len(section) != len(pairs):
        raise ValueError("duplicate radar field")
    for key in ("execution_eligible", "release_permitted"):
        if key in section and section[key] is not False:
            raise ValueError(f"radar {key} must be false")
    return section


def _read_bounded_json(path: Path) -> tuple[dict[str, Any], bytes]:
    """Read and parse one non-symlink regular JSON object file within ``_RADAR_JSON_LIMIT``."""
    # Check the open descriptor, so a replacement between lstat and open cannot
    # redirect the read to a symlink or block a worker on a named pipe.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > _RADAR_JSON_LIMIT:
            raise ValueError("expected a bounded regular radar artifact")
        raw = handle.read(_RADAR_JSON_LIMIT + 1)
    if len(raw) > _RADAR_JSON_LIMIT:
        raise ValueError("radar artifact exceeds bounded size limit")
    parsed = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_radar_object,
        parse_constant=_finite_float,
        parse_float=_finite_float,
    )
    if not isinstance(parsed, dict):
        raise ValueError("radar artifact must be a JSON object")
    validate_projection(parsed)
    return parsed, raw


def _extract_engines(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Extract and validate top-level engine sections from a radar report."""
    engines: dict[str, dict[str, Any]] = {}
    for key, value in report.items():
        if key in _METADATA_KEYS:
            continue
        if not isinstance(key, str) or not isinstance(value, dict):
            raise ValueError("radar engine section must be a JSON object")
        engines[key] = value
    if not engines:
        raise ValueError("radar report must include at least one engine section")
    if "eqn_intelligence_and_launchpad_gate" in engines:
        _validate_catalysts(engines["eqn_intelligence_and_launchpad_gate"])
    allocator = engines.get("stage7_portfolio_allocator")
    if allocator is not None:
        total = _opt_int(allocator, "allocated_total_usd_micros", nonneg=True)
        legacy = _opt_int(allocator, "allocated_usd_micros", nonneg=True)
        if total is not None and legacy is not None and total != legacy:
            raise ValueError("conflicting radar portfolio allocation")
    if "reth_burn_research" in engines:
        _build_reth_burn_sections(engines["reth_burn_research"])
    if "reth_minipool_oracle" in engines:
        engines["reth_minipool_oracle"] = _build_reth_minipool_oracle(
            engines["reth_minipool_oracle"]
        )
    if "reth_wsteth_forward" in engines:
        engines["reth_wsteth_forward"] = _build_reth_wsteth_forward(engines["reth_wsteth_forward"])
    if "reth_route_arbiter" in engines:
        engines["reth_route_arbiter"] = _build_reth_route_arbiter(engines["reth_route_arbiter"])
    if "opportunity_lifecycle" in engines:
        engines["opportunity_lifecycle"] = _build_opportunity_lifecycle(
            engines["opportunity_lifecycle"]
        )
    if "reth_campaign_attribution" in engines:
        engines["reth_campaign_attribution"] = _build_reth_campaign_attribution(
            engines["reth_campaign_attribution"]
        )
    if "reth_campaign_closeout" in engines:
        engines["reth_campaign_closeout"] = _build_reth_campaign_closeout(
            engines["reth_campaign_closeout"]
        )
    if "reth_inflow_backtest" in engines:
        engines["reth_inflow_backtest"] = _build_reth_inflow_backtest(
            engines["reth_inflow_backtest"]
        )
    if "reth_deposit_probe" in engines:
        engines["reth_deposit_probe"] = _build_reth_deposit_probe(engines["reth_deposit_probe"])
    if "reth_minipool_scan" in engines:
        engines["reth_minipool_scan"] = _build_reth_minipool_scan(engines["reth_minipool_scan"])
    if "reth_eip4895_probe" in engines:
        engines["reth_eip4895_probe"] = _build_reth_eip4895_probe(engines["reth_eip4895_probe"])
    if "reth_inflow_taxonomy" in engines:
        engines["reth_inflow_taxonomy"] = _build_reth_inflow_taxonomy(
            engines["reth_inflow_taxonomy"]
        )
    if "reth_saturn_scan" in engines:
        engines["reth_saturn_scan"] = _build_reth_saturn_scan(engines["reth_saturn_scan"])
    if "reth_whale_exit_split" in engines:
        engines["reth_whale_exit_split"] = _build_reth_whale_exit_split(
            engines["reth_whale_exit_split"]
        )
    if "reth_saturn_exit_unlocks" in engines:
        engines["reth_saturn_exit_unlocks"] = _build_reth_saturn_exit_unlocks(
            engines["reth_saturn_exit_unlocks"]
        )
    if "reth_whale_osaka_drill" in engines:
        engines["reth_whale_osaka_drill"] = _build_reth_whale_osaka_drill(
            engines["reth_whale_osaka_drill"]
        )
    if "reth_beacon_countdown" in engines:
        engines["reth_beacon_countdown"] = _build_reth_beacon_countdown(
            engines["reth_beacon_countdown"]
        )
    if "reth_dual_deep_whale" in engines:
        engines["reth_dual_deep_whale"] = _build_reth_dual_deep_whale(
            engines["reth_dual_deep_whale"]
        )
    if "reth_dual_deep_2tx_drill" in engines:
        engines["reth_dual_deep_2tx_drill"] = _build_reth_dual_deep_2tx_drill(
            engines["reth_dual_deep_2tx_drill"]
        )
    if "reth_wsteth_pools_snapshot" in engines:
        engines["reth_wsteth_pools_snapshot"] = _build_reth_wsteth_pools_snapshot(
            engines["reth_wsteth_pools_snapshot"]
        )
    if "reth_saturn_unlock_calendar" in engines:
        engines["reth_saturn_unlock_calendar"] = _build_reth_saturn_unlock_calendar(
            engines["reth_saturn_unlock_calendar"]
        )
    if "reth_dual_deep_multiblock" in engines:
        engines["reth_dual_deep_multiblock"] = _build_reth_dual_deep_multiblock(
            engines["reth_dual_deep_multiblock"]
        )
    if "reth_dual_deep_shadow_bundle" in engines:
        engines["reth_dual_deep_shadow_bundle"] = _build_reth_dual_deep_shadow_bundle(
            engines["reth_dual_deep_shadow_bundle"]
        )
    if "reth_dual_deep_shadow_monitor" in engines:
        engines["reth_dual_deep_shadow_monitor"] = _build_reth_dual_deep_shadow_monitor(
            engines["reth_dual_deep_shadow_monitor"]
        )
    if "reth_saturn_unlock_watcher" in engines:
        engines["reth_saturn_unlock_watcher"] = _build_reth_saturn_unlock_watcher(
            engines["reth_saturn_unlock_watcher"]
        )
    if "reth_saturn_el_balance_watch" in engines:
        engines["reth_saturn_el_balance_watch"] = _build_reth_saturn_el_balance_watch(
            engines["reth_saturn_el_balance_watch"]
        )
    if "reth_saturn_joint_watch" in engines:
        engines["reth_saturn_joint_watch"] = _build_reth_saturn_joint_watch(
            engines["reth_saturn_joint_watch"]
        )
    if "reth_live_deposit_regime" in engines:
        engines["reth_live_deposit_regime"] = _build_reth_live_deposit_regime(
            engines["reth_live_deposit_regime"]
        )
    if "reth_burnable_collateral_regime" in engines:
        engines["reth_burnable_collateral_regime"] = _build_reth_burnable_collateral_regime(
            engines["reth_burnable_collateral_regime"]
        )
    if "reth_saturn_exit_settlement_forecast" in engines:
        engines["reth_saturn_exit_settlement_forecast"] = (
            _build_reth_saturn_exit_settlement_forecast(
                engines["reth_saturn_exit_settlement_forecast"]
            )
        )
    if "reth_curve_venues_probe" in engines:
        engines["reth_curve_venues_probe"] = _build_reth_curve_venues_probe(
            engines["reth_curve_venues_probe"]
        )
    if "reth_dual_deep_crossover_sweep" in engines:
        engines["reth_dual_deep_crossover_sweep"] = _build_reth_dual_deep_crossover_sweep(
            engines["reth_dual_deep_crossover_sweep"]
        )
    if "reth_tri_deep_curve_eval" in engines:
        engines["reth_tri_deep_curve_eval"] = _build_reth_tri_deep_curve_eval(
            engines["reth_tri_deep_curve_eval"]
        )
    if "reth_fluid_wsteth_probe" in engines:
        engines["reth_fluid_wsteth_probe"] = _build_reth_fluid_wsteth_probe(
            engines["reth_fluid_wsteth_probe"]
        )
    if "reth_tri_deep_fluid_disjoint" in engines:
        engines["reth_tri_deep_fluid_disjoint"] = _build_reth_tri_deep_fluid_disjoint(
            engines["reth_tri_deep_fluid_disjoint"]
        )
    if "reth_tri_deep_3tx_shadow_bundle" in engines:
        engines["reth_tri_deep_3tx_shadow_bundle"] = _build_reth_tri_deep_3tx_shadow_bundle(
            engines["reth_tri_deep_3tx_shadow_bundle"]
        )
    if "reth_tri_deep_fluid_monitor" in engines:
        engines["reth_tri_deep_fluid_monitor"] = _build_reth_tri_deep_fluid_monitor(
            engines["reth_tri_deep_fluid_monitor"]
        )
    if "reth_curve_osaka_gas_drill" in engines:
        engines["reth_curve_osaka_gas_drill"] = _build_reth_curve_osaka_gas_drill(
            engines["reth_curve_osaka_gas_drill"]
        )
    if "reth_curve_adapter_eip170_audit" in engines:
        engines["reth_curve_adapter_eip170_audit"] = _build_reth_curve_adapter_eip170_audit(
            engines["reth_curve_adapter_eip170_audit"]
        )
    return engines


def _load_verified_radar(
    state: AppState,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], str]:
    """Load and verify ``evidence_manifest.json`` and ``radar_report.json`` fail-closed."""
    radar_run = state.config.databases.radar_run
    if radar_run is None:
        raise HTTPException(status_code=404, detail=_UNCONFIGURED_DETAIL)
    try:
        manifest, _ = _read_bounded_json(radar_run / "evidence_manifest.json")
        report, report_bytes = _read_bounded_json(radar_run / "radar_report.json")
        digest = sha256_hex(report_bytes)
        expected_digest = manifest.get("radar_report_sha256")
        if not isinstance(expected_digest, str) or digest != expected_digest:
            raise ValueError("radar report SHA-256 mismatch")
        if report.get("execution_eligible") is not False:
            raise ValueError("radar report execution_eligible must be false")
        if manifest.get("execution_eligible") is not False:
            raise ValueError("radar manifest execution_eligible must be false")
        observed = report.get("observed_at_ms")
        if (
            manifest.get("schema_version") != "oasis-opportunity-radar-manifest-v1"
            or report.get("schema_version") not in _RADAR_SCHEMAS
            or report.get("mode") not in ("synthetic", "public-shadow")
            or manifest.get("mode") != report["mode"]
            or type(observed) is not int
            or observed <= 0
            or type(manifest.get("observed_at_ms")) is not int
            or manifest["observed_at_ms"] != observed
        ):
            raise ValueError("invalid or conflicting radar metadata")
        engines = _extract_engines(report)
        _validate_manifest_reth_digests(manifest, engines)
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        # UnicodeDecodeError and json.JSONDecodeError are ValueError subclasses.
        raise HTTPException(status_code=503, detail=_CORRUPT_DETAIL) from exc
    return report, engines, digest


def _opt_int(section: dict[str, Any], key: str, *, nonneg: bool = False) -> int | None:
    if key not in section or section[key] is None:
        return None
    value = section[key]
    if type(value) is not int:
        raise ValueError(f"{key} must be a strict integer")
    if nonneg and value < 0:
        raise ValueError(f"{key} must be non-negative")
    return value


def _opt_number(section: dict[str, Any], key: str) -> int | float | None:
    if key not in section or section[key] is None:
        return None
    value = section[key]
    if type(value) is bool or not isinstance(value, (int, float)):
        raise ValueError(f"{key} must be numeric")
    return value


def _opt_str(section: dict[str, Any], key: str) -> str | None:
    if key not in section or section[key] is None:
        return None
    value = section[key]
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    return value


def _opt_bool(section: dict[str, Any], key: str) -> bool | None:
    if key not in section or section[key] is None:
        return None
    value = section[key]
    if type(value) is not bool:
        raise ValueError(f"{key} must be a boolean")
    return value


def _opt_sha256(section: dict[str, Any], key: str) -> str | None:
    value = _opt_str(section, key)
    if value is not None and _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{key} must be a lowercase 64-hex SHA-256 digest")
    return value


def _empty_reth_campaign() -> dict[str, Any]:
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


def _empty_reth_direct_quote() -> dict[str, Any]:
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


def _empty_reth_split_routing() -> dict[str, Any]:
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


def _require_reth_subsection(raw: dict[str, Any], key: str) -> tuple[dict[str, Any] | None, bool]:
    """Validate a rETH subsection; return (active_dict_or_none, explicit_available_true)."""
    sub = raw.get(key)
    if sub is None:
        return None, False
    if not isinstance(sub, dict):
        raise ValueError(f"reth_burn_research.{key} must be a JSON object")
    if "promotion_evaluated" in sub and sub["promotion_evaluated"] is not False:
        raise ValueError(f"reth_burn_research.{key}.promotion_evaluated must be false")
    sub_available = _opt_bool(sub, "available")
    if sub_available is False:
        return None, False
    return sub, sub_available is True


def _build_reth_campaign(raw: dict[str, Any] | None) -> dict[str, Any]:
    if raw is None:
        return _empty_reth_campaign()
    dashboard_sha256 = _opt_sha256(raw, "dashboard_sha256")
    from_block = _opt_int(raw, "from_block", nonneg=True)
    to_block = _opt_int(raw, "to_block", nonneg=True)
    block_span = _opt_int(raw, "block_span", nonneg=True)
    if from_block is not None and to_block is not None:
        if to_block < from_block:
            raise ValueError("campaign to_block precedes from_block")
        if block_span is not None and block_span != to_block - from_block + 1:
            raise ValueError("campaign block_span conflicts with block range")
    input_slices = _opt_int(raw, "input_slices", nonneg=True)
    burns = _opt_int(raw, "burns", nonneg=True)
    receipts = _opt_int(raw, "receipts", nonneg=True)
    requests_used = _opt_int(raw, "requests_used", nonneg=True)
    gates_passed = _opt_int(raw, "phase1_gates_passed", nonneg=True)
    gates_total = _opt_int(raw, "phase1_gates_total", nonneg=True)
    if gates_passed is not None and gates_total is not None and gates_passed > gates_total:
        raise ValueError("campaign phase1_gates_passed exceeds total")
    raw_gates = raw.get("gates")
    gates: dict[str, dict[str, Any]] = {}
    if raw_gates is not None:
        if not isinstance(raw_gates, dict):
            raise ValueError("campaign gates must be a JSON object")
        for gate_name, gate_obj in raw_gates.items():
            if not isinstance(gate_name, str) or not gate_name.strip():
                raise ValueError("campaign gate name must be a non-empty string")
            if not isinstance(gate_obj, dict):
                raise ValueError("campaign gate entry must be a JSON object")
            passed = gate_obj.get("passed")
            if type(passed) is not bool:
                raise ValueError("campaign gate passed must be a boolean")
            detail = _opt_str(gate_obj, "detail")
            status = _opt_str(gate_obj, "status")
            val = gate_obj.get("value")
            if val is not None and type(val) is not int and not isinstance(val, str):
                raise ValueError("campaign gate value must be a strict int, string, or null")
            entry: dict[str, Any] = {"passed": passed}
            if status is not None:
                entry["status"] = status
            if detail is not None:
                entry["detail"] = detail
            if val is not None:
                entry["value"] = val
            gates[gate_name] = entry
        if gates:
            counted_total = len(gates)
            counted_passed = sum(1 for item in gates.values() if item["passed"] is True)
            if gates_total is not None and gates_total != counted_total:
                raise ValueError("campaign phase1_gates_total conflicts with gates")
            if gates_passed is not None and gates_passed != counted_passed:
                raise ValueError("campaign phase1_gates_passed conflicts with gates")
    return {
        "available": True,
        "dashboard_sha256": dashboard_sha256,
        "from_block": from_block,
        "to_block": to_block,
        "block_span": block_span,
        "input_slices": input_slices,
        "burns": burns,
        "receipts": receipts,
        "requests_used": requests_used,
        "phase1_gates_passed": gates_passed,
        "phase1_gates_total": gates_total,
        "gates": gates,
        "promotion_evaluated": False,
    }


def _build_reth_direct_quote(raw: dict[str, Any] | None) -> dict[str, Any]:
    if raw is None:
        return _empty_reth_direct_quote()
    report_sha256 = _opt_sha256(raw, "report_sha256")
    status = _opt_str(raw, "status")
    if status not in _DIRECT_QUOTE_STATUSES:
        raise ValueError("direct_quote_validation status invalid")
    plan_pin_matched = _opt_bool(raw, "plan_pin_matched")
    level_matches = _opt_int(raw, "level_matches", nonneg=True)
    curve_pairs = _opt_int(raw, "curve_pairs", nonneg=True)
    paired_transactions = _opt_int(raw, "paired_transactions", nonneg=True)
    known_direct = _opt_int(raw, "known_direct_transactions", nonneg=True)
    paired_share_bps = _opt_int(raw, "paired_share_of_known_direct_bps", nonneg=True)
    pooled_median_bps = _opt_int(raw, "pooled_median_abs_error_bps", nonneg=True)
    raw_blockers = raw.get("fixed_size_blockers")
    blockers: list[str] = []
    if raw_blockers is not None:
        if not isinstance(raw_blockers, list) or not all(
            isinstance(item, str) and item.strip() for item in raw_blockers
        ):
            raise ValueError("fixed_size_blockers must be a list of non-empty strings")
        blockers = list(raw_blockers)
    if (
        level_matches is not None
        and curve_pairs is not None
        and paired_transactions is not None
        and level_matches + curve_pairs != paired_transactions
    ):
        raise ValueError("direct_quote_validation paired_transactions mismatch")
    if (
        paired_transactions is not None
        and known_direct is not None
        and paired_transactions > known_direct
    ):
        raise ValueError("direct_quote_validation paired_transactions exceeds known direct")
    if paired_share_bps is not None and paired_share_bps > 10_000:
        raise ValueError("direct_quote_validation paired_share_of_known_direct_bps exceeds 10000")
    if status == "within_threshold" and blockers:
        raise ValueError("direct_quote_validation within_threshold cannot have blockers")
    return {
        "available": True,
        "report_sha256": report_sha256,
        "status": status,
        "plan_pin_matched": plan_pin_matched,
        "level_matches": level_matches,
        "curve_pairs": curve_pairs,
        "paired_transactions": paired_transactions,
        "known_direct_transactions": known_direct,
        "paired_share_of_known_direct_bps": paired_share_bps,
        "pooled_median_abs_error_bps": pooled_median_bps,
        "fixed_size_blockers": blockers,
    }


def _build_reth_split_routing(raw: dict[str, Any] | None) -> dict[str, Any]:
    if raw is None:
        return _empty_reth_split_routing()
    report_sha256 = _opt_sha256(raw, "report_sha256")
    burns_evaluated = _opt_int(raw, "burns_evaluated", nonneg=True)
    multitick_feasible = _opt_int(raw, "multitick_feasible", nonneg=True)
    single_tick_feasible = _opt_int(raw, "single_tick_feasible", nonneg=True)
    mega_burns_rescued = _opt_int(raw, "mega_burns_rescued", nonneg=True)
    split_wins_count = _opt_int(raw, "split_wins_count", nonneg=True)
    tri_split_3leg_gas = _opt_int(raw, "tri_split_3leg_gas", nonneg=True)
    savings_wei = _opt_int(raw, "savings_vs_best_single_wei", nonneg=True)
    rust_parity_mismatches = _opt_int(raw, "rust_parity_mismatches", nonneg=True)
    if burns_evaluated is not None:
        for count in (
            multitick_feasible,
            single_tick_feasible,
            mega_burns_rescued,
            split_wins_count,
        ):
            if count is not None and count > burns_evaluated:
                raise ValueError("split_routing count exceeds burns_evaluated")
    if multitick_feasible is not None:
        if mega_burns_rescued is not None and mega_burns_rescued > multitick_feasible:
            raise ValueError("split_routing mega_burns_rescued exceeds multitick_feasible")
        if split_wins_count is not None and split_wins_count > multitick_feasible:
            raise ValueError("split_routing split_wins_count exceeds multitick_feasible")
    if (
        burns_evaluated is not None
        and single_tick_feasible is not None
        and mega_burns_rescued is not None
        and single_tick_feasible + mega_burns_rescued > burns_evaluated
    ):
        raise ValueError(
            "split_routing single_tick_feasible + mega_burns_rescued exceeds burns_evaluated"
        )
    return {
        "available": True,
        "report_sha256": report_sha256,
        "burns_evaluated": burns_evaluated,
        "multitick_feasible": multitick_feasible,
        "single_tick_feasible": single_tick_feasible,
        "mega_burns_rescued": mega_burns_rescued,
        "split_wins_count": split_wins_count,
        "tri_split_3leg_gas": tri_split_3leg_gas,
        "savings_vs_best_single_wei": savings_wei,
        "rust_parity_mismatches": rust_parity_mismatches,
    }


def _build_reth_burn_sections(
    raw: dict[str, Any] | None,
) -> tuple[bool, dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Validate and normalize ``reth_burn_research`` fail-closed."""
    if raw is None:
        return (
            False,
            _empty_reth_campaign(),
            _empty_reth_direct_quote(),
            _empty_reth_split_routing(),
        )
    if raw.get("execution_eligible") is not False:
        raise ValueError("reth_burn_research execution_eligible must be false")
    if raw.get("release_permitted") is not False:
        raise ValueError("reth_burn_research release_permitted must be false")
    if "promotion_evaluated" in raw and raw["promotion_evaluated"] is not False:
        raise ValueError("reth_burn_research promotion_evaluated must be false")
    raw_available = _opt_bool(raw, "available")
    campaign_raw, campaign_explicit = _require_reth_subsection(raw, "campaign")
    direct_raw, direct_explicit = _require_reth_subsection(raw, "direct_quote_validation")
    split_raw, split_explicit = _require_reth_subsection(raw, "split_routing")
    if raw_available is False:
        if campaign_explicit or direct_explicit or split_explicit:
            raise ValueError("conflicting reth_burn_research availability")
        return (
            False,
            _empty_reth_campaign(),
            _empty_reth_direct_quote(),
            _empty_reth_split_routing(),
        )
    campaign = _build_reth_campaign(campaign_raw)
    direct_quote = _build_reth_direct_quote(direct_raw)
    split_routing = _build_reth_split_routing(split_raw)
    any_available = campaign["available"] or direct_quote["available"] or split_routing["available"]
    if raw_available is True and not any_available:
        raise ValueError("reth_burn_research marked available without any available subsection")
    return any_available, campaign, direct_quote, split_routing


def _reject_floats_and_authority(
    obj: Any,
    label: str,
    *,
    require_direct_gate_false: bool = True,
) -> None:
    """Recursively reject any Python float or authorizing/gate-bypass flag."""
    if type(obj) is float:
        raise ValueError(f"{label} forbids floating-point values")
    if isinstance(obj, dict):
        for flag in ("execution_eligible", "release_permitted", "promotion_evaluated"):
            if flag in obj and obj[flag] is not False:
                raise ValueError(f"{label}.{flag} must be false")
        if (
            require_direct_gate_false
            and "counts_toward_direct_5bps_gate" in obj
            and obj["counts_toward_direct_5bps_gate"] is not False
        ):
            raise ValueError(f"{label}.counts_toward_direct_5bps_gate must be false")
        for key, child in obj.items():
            if not isinstance(key, str):
                raise ValueError(f"{label} keys must be strings")
            _reject_floats_and_authority(
                child,
                f"{label}.{key}",
                require_direct_gate_false=require_direct_gate_false,
            )
    elif isinstance(obj, list):
        for idx, child in enumerate(obj):
            _reject_floats_and_authority(
                child,
                f"{label}[{idx}]",
                require_direct_gate_false=require_direct_gate_false,
            )


def _req_nonneg_int(section: dict[str, Any], key: str, label: str) -> int:
    value = section.get(key)
    if type(value) is not int or value < 0:
        raise ValueError(f"{label}.{key} must be a non-negative strict integer")
    return value


def _opt_bps_int(section: dict[str, Any], key: str, label: str) -> int | None:
    if key not in section or section[key] is None:
        return None
    value = section[key]
    if type(value) is not int or value < 0 or value > _BPS_DENOM:
        raise ValueError(f"{label}.{key} must be a strict integer in 0..{_BPS_DENOM}")
    return value


def _req_bps_int(section: dict[str, Any], key: str, label: str) -> int:
    value = section.get(key)
    if type(value) is not int or value < 0 or value > _BPS_DENOM:
        raise ValueError(f"{label}.{key} must be a strict integer in 0..{_BPS_DENOM}")
    return value


def _req_bool(section: dict[str, Any], key: str, label: str) -> bool:
    value = section.get(key)
    if type(value) is not bool:
        raise ValueError(f"{label}.{key} must be a boolean")
    return value


def _req_sha256(section: dict[str, Any], key: str, label: str) -> str:
    value = section.get(key)
    if type(value) is not str or _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{label}.{key} must be a lowercase 64-hex SHA-256 digest")
    return value


def _validate_clean_key(key: Any, label: str) -> str:
    if type(key) is not str or not key or key != key.strip() or any(ord(ch) < 32 for ch in key):
        raise ValueError(f"{label} keys must be non-empty printable strings")
    return key


def _parse_opt_ratio_dict(raw: Any, label: str) -> dict[str, str] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {"numerator", "denominator"}:
        raise ValueError(f"{label} must be a rational {{numerator, denominator}} object or null")
    num = raw["numerator"]
    den = raw["denominator"]
    if (
        type(num) is not str
        or _CANONICAL_UINT_STR_RE.fullmatch(num) is None
        or type(den) is not str
        or _CANONICAL_POS_UINT_STR_RE.fullmatch(den) is None
    ):
        raise ValueError(f"{label} carries invalid rational numerator/denominator")
    return {"numerator": num, "denominator": den}


def _require_wave_non_authority(raw: dict[str, Any], label: str) -> None:
    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        if raw.get(flag) is not False:
            raise ValueError(f"{label}.{flag} must be false")


def _empty_reth_minipool_oracle() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "report_sha256": None,
        "share_source": None,
        "strictly_causal_onchain_verified": None,
        "transactions": None,
        "floor_exact_hits": None,
        "any_candidate_exact_hits": None,
        "natural_32_exact_hits": None,
        "within_1_bps_hits": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_wsteth_forward() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "report_sha256": None,
        "blocks_verified": None,
        "timely_publication_confirmed_pairs": None,
        "total_two_hop_fills": None,
        "parent_predicted_exact_hits": None,
        "natural_v4_swap_validation": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_route_arbiter() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "report_sha256": None,
        "blocks_evaluated": None,
        "overlap_blocks_count": None,
        "route_win_counts": {},
        "self_bid_collisions_admitted": None,
        "crossover_medians_gwei": {},
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_opportunity_lifecycle() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "report_sha256": None,
        "model_sha256": None,
        "merged_blocks_count": None,
        "pool_count": None,
        "tier_counts": {},
        "slow_to_fast_flips": None,
        "pools_summary": {},
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_campaign_attribution() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "report_sha256": None,
        "chain_id": None,
        "requests_used": None,
        "runs_scanned": None,
        "raw_logs_verified_runs": None,
        "from_block": None,
        "to_block": None,
        "unique_receipts": None,
        "conservation_verified_count": None,
        "route_class_counts": {},
        "route_class_share_bps": {},
        "route_class_reth_burned_wei": {},
        "total_reth_burned_wei": None,
        "total_eth_redeemed_wei": None,
        "direct_pool_counts": {},
        "wsteth_pool_pair_counts": {},
        "base_fee_regime_matrix": {},
        "burn_size_matrix": {},
        "unknown_burn_size_count": None,
        "top_burners": [],
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_campaign_closeout() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "report_sha256": None,
        "chain_id": None,
        "requests_used": None,
        "campaign_progress": None,
        "empirical_regime_validation": None,
        "executor_gas_benchmarks": None,
        "safety_and_gate_status": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_inflow_backtest() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "report_sha256": None,
        "chain_id": None,
        "requests_used": None,
        "from_block": None,
        "to_block": None,
        "block_span": None,
        "panel_sha256": None,
        "gas_model": None,
        "inflow_dominance": None,
        "inflow_buckets": None,
        "burn_clustering": None,
        "counterfactual_packed_gas_edge": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_deposit_probe() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "report_sha256": None,
        "provenance": None,
        "current_state": None,
        "deposit_summary": None,
        "capture_lag_summary": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_minipool_scan() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "report_sha256": None,
        "provenance": None,
        "network_state": None,
        "scan_summary": None,
        "top_candidates": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_eip4895_probe() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "report_sha256": None,
        "provenance": None,
        "withdrawal_summary": None,
        "cooccurrence_summary": None,
        "capture_lag_summary": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_inflow_taxonomy() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "report_sha256": None,
        "provenance": None,
        "summary": None,
        "by_source_class": None,
        "top_senders": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_saturn_scan() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "report_sha256": None,
        "provenance": None,
        "protocol_state": None,
        "summary": None,
        "candidates": None,
        "exit_locked_megapools": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_whale_exit_split() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "report_sha256": None,
        "provenance": None,
        "summary": None,
        "dominant_strategy_by_base_fee": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_saturn_exit_unlocks() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "report_sha256": None,
        "provenance": None,
        "summary": None,
        "top_imminent_unlock": None,
        "watched_megapools": None,
        "unlock_events": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_whale_osaka_drill() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "report_sha256": None,
        "real_state_only": None,
        "shadow_only": None,
        "raw_signed_tx_redacted": None,
        "provenance": None,
        "summary": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_beacon_countdown() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "report_sha256": None,
        "provenance": None,
        "summary": None,
        "next_unlock": None,
        "megapools": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_dual_deep_whale() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "report_sha256": None,
        "shadow_only": None,
        "rpc_cost_usd_micros": None,
        "provenance": None,
        "parameters": None,
        "capacity_diagnostics": None,
        "summary": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_dual_deep_2tx_drill() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "report_sha256": None,
        "real_state_only": None,
        "shadow_only": None,
        "raw_signed_tx_redacted": None,
        "provenance": None,
        "summary": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_wsteth_pools_snapshot() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "report_sha256": None,
        "chain_id": None,
        "shadow_only": None,
        "block_number": None,
        "block_hash": None,
        "max_ticks_per_pool": None,
        "provenance": None,
        "summary": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_saturn_unlock_calendar() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "report_sha256": None,
        "chain_id": None,
        "shadow_only": None,
        "rpc_cost_usd_micros": None,
        "provenance": None,
        "parameters": None,
        "schedule": None,
        "summary": None,
        "megapools": None,
        "transitions": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_dual_deep_multiblock() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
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
    }


def _empty_reth_dual_deep_shadow_bundle() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "disclaimer": None,
        "report_sha256": None,
        "shadow_only": None,
        "unsigned_only": None,
        "raw_signed_tx_present": None,
        "broadcast_attempted": None,
        "rpc_cost_usd_micros": None,
        "block_binding": None,
        "provenance": None,
        "parameters": None,
        "plan": None,
        "anti_self_bid_ledger": None,
        "shadow_bundle": None,
        "telemetry": None,
        "summary": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_dual_deep_shadow_monitor() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "disclaimer": None,
        "report_sha256": None,
        "shadow_only": None,
        "unsigned_only": None,
        "raw_signed_tx_present": None,
        "broadcast_attempted": None,
        "rpc_cost_usd_micros": None,
        "provenance": None,
        "window_summary": None,
        "drift_metrics": None,
        "latency_telemetry": None,
        "safety_invariants": None,
        "osaka_anvil_parity": None,
        "per_block_samples": None,
        "summary": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_saturn_unlock_watcher() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "disclaimer": None,
        "report_sha256": None,
        "shadow_only": None,
        "observation_only": None,
        "rpc_cost_usd_micros": None,
        "provenance": None,
        "calendar_snapshots": None,
        "parameters": None,
        "beacon_delta": None,
        "watcher_status_verdict": None,
        "material_change_detected": None,
        "next_recommended_check_seconds": None,
        "next_recommended_check_timestamp_s": None,
        "next_recommended_check_utc": None,
        "summary": None,
        "queue_diff": None,
        "horizon_crossings": None,
        "megapool_diffs": None,
        "imminent_unlock_clusters": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_saturn_el_balance_watch() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "disclaimer": None,
        "report_sha256": None,
        "shadow_only": None,
        "observation_only": None,
        "rpc_cost_usd_micros": None,
        "provenance": None,
        "parameters": None,
        "baseline_el": None,
        "current_el": None,
        "prior_el": None,
        "cl_context": None,
        "el_delta": None,
        "el_watch_verdict": None,
        "material_activity_detected": None,
        "summary": None,
        "megapools": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_saturn_joint_watch() -> dict[str, Any]:
    return {
        "available": False,
        "schema": None,
        "disclaimer": None,
        "report_sha256": None,
        "shadow_only": None,
        "observation_only": None,
        "rpc_cost_usd_micros": None,
        "sequence_index": None,
        "provenance": None,
        "parameters": None,
        "cl_snapshot": None,
        "el_snapshot": None,
        "series_origin": None,
        "prior_joint": None,
        "rolling_deltas": None,
        "rolling_history": None,
        "joint_verdict": None,
        "material_activity_detected": None,
        "summary": None,
        "megapools": None,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_live_deposit_regime() -> dict[str, Any]:
    return {
        "available": False,
        **dict.fromkeys(_LIVE_DEPOSIT_REGIME_EMPTY_NON_AUTH_FIELDS, None),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_burnable_collateral_regime() -> dict[str, Any]:
    return {
        "available": False,
        **dict.fromkeys(_BURNABLE_COLLATERAL_REGIME_EMPTY_NON_AUTH_FIELDS, None),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_saturn_exit_settlement_forecast() -> dict[str, Any]:
    return {
        "available": False,
        **dict.fromkeys(_SATURN_EXIT_SETTLEMENT_FORECAST_EMPTY_NON_AUTH_FIELDS, None),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_curve_venues_probe() -> dict[str, Any]:
    return {
        "available": False,
        **dict.fromkeys(_CURVE_VENUES_PROBE_EMPTY_NON_AUTH_FIELDS, None),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_dual_deep_crossover_sweep() -> dict[str, Any]:
    return {
        "available": False,
        **dict.fromkeys(_DUAL_DEEP_CROSSOVER_SWEEP_EMPTY_NON_AUTH_FIELDS, None),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_tri_deep_curve_eval() -> dict[str, Any]:
    return {
        "available": False,
        **dict.fromkeys(_TRI_DEEP_CURVE_EVAL_EMPTY_NON_AUTH_FIELDS, None),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_fluid_wsteth_probe() -> dict[str, Any]:
    return {
        "available": False,
        **dict.fromkeys(_FLUID_WSTETH_PROBE_EMPTY_NON_AUTH_FIELDS, None),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_tri_deep_fluid_disjoint() -> dict[str, Any]:
    return {
        "available": False,
        **dict.fromkeys(_TRI_DEEP_FLUID_DISJOINT_EMPTY_NON_AUTH_FIELDS, None),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_tri_deep_3tx_shadow_bundle() -> dict[str, Any]:
    return {
        "available": False,
        **dict.fromkeys(_TRI_DEEP_3TX_SHADOW_BUNDLE_EMPTY_NON_AUTH_FIELDS, None),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_tri_deep_fluid_monitor() -> dict[str, Any]:
    return {
        "available": False,
        **dict.fromkeys(_TRI_DEEP_FLUID_MONITOR_EMPTY_NON_AUTH_FIELDS, None),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_curve_osaka_gas_drill() -> dict[str, Any]:
    return {
        "available": False,
        **dict.fromkeys(_CURVE_OSAKA_GAS_DRILL_EMPTY_NON_AUTH_FIELDS, None),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _empty_reth_curve_adapter_eip170_audit() -> dict[str, Any]:
    return {
        "available": False,
        **dict.fromkeys(_CURVE_ADAPTER_EIP170_AUDIT_EMPTY_NON_AUTH_FIELDS, None),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _is_canonical_utc_str(value: object) -> bool:
    if type(value) is not str or _CANONICAL_UTC_STR_RE.fullmatch(value) is None:
        return False
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return False
    return parsed.strftime("%Y-%m-%dT%H:%M:%SZ") == value


def _req_pos_uint_str(section: dict[str, Any], key: str, label: str) -> str:
    value = section.get(key)
    if type(value) is not str or _CANONICAL_POS_UINT_STR_RE.fullmatch(value) is None:
        raise ValueError(f"{label}.{key} must be a canonical positive decimal uint string")
    return value


def _req_signed_int_str(section: dict[str, Any], key: str, label: str) -> str:
    value = section.get(key)
    if type(value) is not str or _CANONICAL_SIGNED_INT_STR_RE.fullmatch(value) is None:
        raise ValueError(f"{label}.{key} must be a canonical signed decimal integer string")
    return value


def _req_uint_str(section: dict[str, Any], key: str, label: str) -> str:
    value = section.get(key)
    if type(value) is not str or _CANONICAL_UINT_STR_RE.fullmatch(value) is None:
        raise ValueError(f"{label}.{key} must be a canonical non-negative decimal uint string")
    return value


def _opt_uint_str(section: dict[str, Any], key: str, label: str) -> str | None:
    if key not in section or section[key] is None:
        return None
    return _req_uint_str(section, key, label)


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


def _build_direct_rust_parity(
    raw: Any,
    *,
    blocks_evaluated: int,
    label: str,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    if raw.get("mode") != "shadow":
        raise ValueError(f"{label}.mode must be 'shadow'")
    _require_wave_non_authority(raw, label)

    blocks_compared = _req_nonneg_int(raw, "blocks_compared", label)
    if blocks_compared > blocks_evaluated:
        raise ValueError(f"{label}.blocks_compared exceeds blocks_evaluated")
    blocks_exact = _req_nonneg_int(raw, "blocks_exact_zero_wei", label)
    if blocks_exact > blocks_compared:
        raise ValueError(f"{label}.blocks_exact_zero_wei exceeds blocks_compared")
    expected_mismatched = blocks_compared - blocks_exact
    blocks_mismatched = _req_nonneg_int(raw, "blocks_mismatched", label)
    if blocks_mismatched != expected_mismatched:
        raise ValueError(f"{label}.blocks_mismatched conflicts with blocks_compared")

    total_pools_compared = _req_nonneg_int(raw, "total_pools_compared", label)
    if blocks_compared == 0 and total_pools_compared != 0:
        raise ValueError(f"{label}.total_pools_compared must be 0 when blocks_compared=0")

    total_mismatches = _req_nonneg_int(raw, "total_mismatches", label)
    if (blocks_mismatched > 0) != (total_mismatches > 0):
        raise ValueError(f"{label}.total_mismatches conflicts with blocks_mismatched")
    if total_mismatches < blocks_mismatched:
        raise ValueError(f"{label}.total_mismatches is below blocks_mismatched")
    if total_mismatches > total_pools_compared:
        raise ValueError(f"{label}.total_mismatches exceeds total_pools_compared")

    max_abs_diff_wei = _req_uint_str(raw, "max_abs_diff_wei", label)
    if int(max_abs_diff_wei) > 0 and total_mismatches == 0:
        raise ValueError(f"{label}.max_abs_diff_wei > 0 conflicts with total_mismatches=0")

    all_zero_wei_matched = _req_bool(raw, "all_zero_wei_matched", label)
    expected_all = (
        blocks_compared > 0
        and blocks_mismatched == 0
        and total_mismatches == 0
        and max_abs_diff_wei == "0"
    )
    if all_zero_wei_matched is not expected_all:
        raise ValueError(f"{label}.all_zero_wei_matched conflicts with parity counts")

    median_python_us = _req_nonneg_int(raw, "median_python_us", label)
    median_rust_us = _req_nonneg_int(raw, "median_rust_us", label)
    total_python_us = _req_nonneg_int(raw, "total_python_us", label)
    total_rust_us = _req_nonneg_int(raw, "total_rust_us", label)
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


def _build_two_hop_rust_parity(
    raw: Any,
    *,
    blocks_evaluated: int,
    label: str,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    if raw.get("mode") != "shadow":
        raise ValueError(f"{label}.mode must be 'shadow'")
    _require_wave_non_authority(raw, label)

    blocks_compared = _req_nonneg_int(raw, "blocks_compared", label)
    if blocks_compared > blocks_evaluated:
        raise ValueError(f"{label}.blocks_compared exceeds blocks_evaluated")
    blocks_exact = _req_nonneg_int(raw, "blocks_exact_zero_wei", label)
    if blocks_exact > blocks_compared:
        raise ValueError(f"{label}.blocks_exact_zero_wei exceeds blocks_compared")
    expected_mismatched = blocks_compared - blocks_exact
    blocks_mismatched = _req_nonneg_int(raw, "blocks_mismatched", label)
    if blocks_mismatched != expected_mismatched:
        raise ValueError(f"{label}.blocks_mismatched conflicts with blocks_compared")

    total_mismatches = _req_nonneg_int(raw, "total_mismatches", label)
    if (blocks_mismatched > 0) != (total_mismatches > 0):
        raise ValueError(f"{label}.total_mismatches conflicts with blocks_mismatched")

    total_rungs_compared = _opt_int(raw, "total_rungs_compared", nonneg=True)
    if total_rungs_compared is not None and total_mismatches > total_rungs_compared:
        raise ValueError(f"{label}.total_mismatches exceeds total_rungs_compared")

    max_abs_diff_wei = _opt_uint_str(raw, "max_abs_diff_wei", label)
    if max_abs_diff_wei is not None and int(max_abs_diff_wei) > 0 and total_mismatches == 0:
        raise ValueError(f"{label}.max_abs_diff_wei > 0 conflicts with total_mismatches=0")

    all_zero_wei_matched = _req_bool(raw, "all_zero_wei_matched", label)
    expected_all = (
        blocks_compared > 0
        and blocks_mismatched == 0
        and total_mismatches == 0
        and (max_abs_diff_wei is None or max_abs_diff_wei == "0")
    )
    if all_zero_wei_matched is not expected_all:
        raise ValueError(f"{label}.all_zero_wei_matched conflicts with parity counts")

    median_python_us = _req_nonneg_int(raw, "median_python_us", label)
    median_rust_us = _req_nonneg_int(raw, "median_rust_us", label)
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


def _build_arbiter_rust_parity_engine(
    raw: Any,
    *,
    blocks_evaluated: int,
    label: str,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    if raw.get("mode") != "shadow":
        raise ValueError(f"{label}.mode must be 'shadow'")
    _require_wave_non_authority(raw, label)

    blocks_compared = _req_nonneg_int(raw, "blocks_compared", label)
    if blocks_compared > blocks_evaluated:
        raise ValueError(f"{label}.blocks_compared exceeds blocks_evaluated")
    blocks_exact = _req_nonneg_int(raw, "blocks_exact_sha256_matched", label)
    if blocks_exact > blocks_compared:
        raise ValueError(f"{label}.blocks_exact_sha256_matched exceeds blocks_compared")
    expected_mismatched = blocks_compared - blocks_exact
    blocks_mismatched = _req_nonneg_int(raw, "blocks_mismatched", label)
    if blocks_mismatched != expected_mismatched:
        raise ValueError(f"{label}.blocks_mismatched conflicts with blocks_compared")

    total_mismatches = _req_nonneg_int(raw, "total_mismatches", label)
    if (blocks_mismatched > 0) != (total_mismatches > 0):
        raise ValueError(f"{label}.total_mismatches conflicts with blocks_mismatched")

    total_stress = _opt_int(raw, "total_stress_regimes_compared", nonneg=True)
    total_crossovers = _opt_int(raw, "total_crossovers_compared", nonneg=True)

    all_exact_sha256_matched = _req_bool(raw, "all_exact_sha256_matched", label)
    expected_all = blocks_compared > 0 and blocks_mismatched == 0 and total_mismatches == 0
    if all_exact_sha256_matched is not expected_all:
        raise ValueError(f"{label}.all_exact_sha256_matched conflicts with parity counts")

    median_python_us = _req_nonneg_int(raw, "median_python_us", label)
    median_rust_us = _req_nonneg_int(raw, "median_rust_us", label)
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


def _build_joint_block_rust_parity(
    raw: Any,
    *,
    blocks_evaluated: int,
    label: str,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    if raw.get("mode") != "shadow":
        raise ValueError(f"{label}.mode must be 'shadow'")
    _require_wave_non_authority(raw, label)

    blocks_compared = _req_nonneg_int(raw, "blocks_compared", label)
    if blocks_compared > blocks_evaluated:
        raise ValueError(f"{label}.blocks_compared exceeds blocks_evaluated")
    blocks_all_exact = _req_nonneg_int(raw, "blocks_all_exact", label)
    if blocks_all_exact > blocks_compared:
        raise ValueError(f"{label}.blocks_all_exact exceeds blocks_compared")
    expected_mismatched = blocks_compared - blocks_all_exact
    blocks_mismatched = _req_nonneg_int(raw, "blocks_mismatched", label)
    if blocks_mismatched != expected_mismatched:
        raise ValueError(f"{label}.blocks_mismatched conflicts with blocks_compared")

    total_direct_pools_compared = _req_nonneg_int(raw, "total_direct_pools_compared", label)
    total_two_hop_rungs_compared = _req_nonneg_int(raw, "total_two_hop_rungs_compared", label)
    total_stress_regimes_compared = _req_nonneg_int(raw, "total_stress_regimes_compared", label)
    total_crossovers_compared = _req_nonneg_int(raw, "total_crossovers_compared", label)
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

    total_mismatches = _req_nonneg_int(raw, "total_mismatches", label)
    if (blocks_mismatched > 0) != (total_mismatches > 0):
        raise ValueError(f"{label}.total_mismatches conflicts with blocks_mismatched")
    if total_mismatches < blocks_mismatched:
        raise ValueError(f"{label}.total_mismatches is below blocks_mismatched")

    all_exact_matched = _req_bool(raw, "all_exact_matched", label)
    expected_all = blocks_compared > 0 and blocks_mismatched == 0 and total_mismatches == 0
    if all_exact_matched is not expected_all:
        raise ValueError(f"{label}.all_exact_matched conflicts with parity counts")

    median_python_us = _req_nonneg_int(raw, "median_python_us", label)
    median_rust_us = _req_nonneg_int(raw, "median_rust_us", label)
    total_python_us = _req_nonneg_int(raw, "total_python_us", label)
    total_rust_us = _req_nonneg_int(raw, "total_rust_us", label)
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


def _build_joint_verdict_rust_parity(
    raw: Any,
    *,
    blocks_evaluated: int,
    label: str,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    if raw.get("mode") != "shadow":
        raise ValueError(f"{label}.mode must be 'shadow'")
    _require_wave_non_authority(raw, label)

    blocks_compared = _req_nonneg_int(raw, "blocks_compared", label)
    if blocks_compared > blocks_evaluated:
        raise ValueError(f"{label}.blocks_compared exceeds blocks_evaluated")
    blocks_all_exact = _req_nonneg_int(raw, "blocks_all_exact", label)
    if blocks_all_exact > blocks_compared:
        raise ValueError(f"{label}.blocks_all_exact exceeds blocks_compared")
    expected_mismatched = blocks_compared - blocks_all_exact
    blocks_mismatched = _req_nonneg_int(raw, "blocks_mismatched", label)
    if blocks_mismatched != expected_mismatched:
        raise ValueError(f"{label}.blocks_mismatched conflicts with blocks_compared")

    total_stress_verdicts_compared = _req_nonneg_int(raw, "total_stress_verdicts_compared", label)
    total_crossovers_compared = _req_nonneg_int(raw, "total_crossovers_compared", label)
    if blocks_compared == 0 and (
        total_stress_verdicts_compared != 0 or total_crossovers_compared != 0
    ):
        raise ValueError(f"{label} comparison counts must be 0 when blocks_compared=0")

    total_mismatches = _req_nonneg_int(raw, "total_mismatches", label)
    if (blocks_mismatched > 0) != (total_mismatches > 0):
        raise ValueError(f"{label}.total_mismatches conflicts with blocks_mismatched")
    if total_mismatches < blocks_mismatched:
        raise ValueError(f"{label}.total_mismatches is below blocks_mismatched")

    all_exact_matched = _req_bool(raw, "all_exact_matched", label)
    expected_all = blocks_compared > 0 and blocks_mismatched == 0 and total_mismatches == 0
    if all_exact_matched is not expected_all:
        raise ValueError(f"{label}.all_exact_matched conflicts with parity counts")

    median_python_us = _req_nonneg_int(raw, "median_python_us", label)
    median_rust_us = _req_nonneg_int(raw, "median_rust_us", label)
    total_python_us = _req_nonneg_int(raw, "total_python_us", label)
    total_rust_us = _req_nonneg_int(raw, "total_rust_us", label)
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


def _build_size_sweep_rust_parity(
    raw: Any,
    *,
    blocks_evaluated: int,
    label: str,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    if raw.get("mode") != "shadow":
        raise ValueError(f"{label}.mode must be 'shadow'")
    _require_wave_non_authority(raw, label)

    blocks_compared = _req_nonneg_int(raw, "blocks_compared", label)
    if blocks_compared > blocks_evaluated:
        raise ValueError(f"{label}.blocks_compared exceeds blocks_evaluated")
    blocks_all_exact = _req_nonneg_int(raw, "blocks_all_exact", label)
    if blocks_all_exact > blocks_compared:
        raise ValueError(f"{label}.blocks_all_exact exceeds blocks_compared")
    expected_mismatched = blocks_compared - blocks_all_exact
    blocks_mismatched = _req_nonneg_int(raw, "blocks_mismatched", label)
    if blocks_mismatched != expected_mismatched:
        raise ValueError(f"{label}.blocks_mismatched conflicts with blocks_compared")

    total_sizes_compared = _req_nonneg_int(raw, "total_sizes_compared", label)
    total_mismatches = _req_nonneg_int(raw, "total_mismatches", label)
    if (blocks_mismatched > 0) != (total_mismatches > 0):
        raise ValueError(f"{label}.total_mismatches conflicts with blocks_mismatched")
    if total_mismatches < blocks_mismatched:
        raise ValueError(f"{label}.total_mismatches is below blocks_mismatched")

    all_exact_matched = _req_bool(raw, "all_exact_matched", label)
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
        optimal_route_win_counts[route_key] = _req_nonneg_int(
            raw_wins, route_key, f"{label}.optimal_route_win_counts"
        )
    if sum(optimal_route_win_counts.values()) != blocks_compared:
        raise ValueError(f"{label}.optimal_route_win_counts sum disagrees with blocks_compared")

    optimal_size_beats_fixed_probe_blocks = _req_nonneg_int(
        raw, "optimal_size_beats_fixed_probe_blocks", label
    )
    if optimal_size_beats_fixed_probe_blocks > blocks_compared:
        raise ValueError(f"{label}.optimal_size_beats_fixed_probe_blocks exceeds blocks_compared")
    eip4895_predicted_sizes_injected = _req_nonneg_int(
        raw, "eip4895_predicted_sizes_injected", label
    )

    median_python_us = _req_nonneg_int(raw, "median_python_us", label)
    median_rust_us = _req_nonneg_int(raw, "median_rust_us", label)
    total_python_us = _req_nonneg_int(raw, "total_python_us", label)
    total_rust_us = _req_nonneg_int(raw, "total_rust_us", label)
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
        blocks_capacity_exhausted = _req_nonneg_int(raw, "blocks_capacity_exhausted", label)
        blocks_unbounded_would_revert = _req_nonneg_int(raw, "blocks_unbounded_would_revert", label)
        capacity_cap_sizes_injected = _req_nonneg_int(raw, "capacity_cap_sizes_injected", label)
        total_sizes_filtered_by_capacity = _req_nonneg_int(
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


def _build_route_arbiter_rust_parity(
    raw: Any,
    *,
    blocks_evaluated: int,
) -> dict[str, Any] | None:
    if raw is None:
        return None
    label = "reth_route_arbiter.rust_parity"
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    if raw.get("mode") != "shadow":
        raise ValueError(f"{label}.mode must be 'shadow'")
    _require_wave_non_authority(raw, label)

    raw_direct = raw.get("direct")
    raw_two_hop = raw.get("two_hop")
    raw_arbiter = raw.get("arbiter")
    raw_joint_block = raw.get("joint_block")
    raw_joint_verdict = raw.get("joint_verdict")
    raw_size_sweep = raw.get("size_sweep")
    if (
        raw_direct is None
        and raw_two_hop is None
        and raw_arbiter is None
        and raw_joint_block is None
        and raw_joint_verdict is None
        and raw_size_sweep is None
    ):
        raise ValueError(
            f"{label} must include direct, two_hop, arbiter, joint_block, joint_verdict, "
            "and/or size_sweep telemetry"
        )

    direct = (
        _build_direct_rust_parity(
            raw_direct, blocks_evaluated=blocks_evaluated, label=f"{label}.direct"
        )
        if raw_direct is not None
        else None
    )
    two_hop = (
        _build_two_hop_rust_parity(
            raw_two_hop, blocks_evaluated=blocks_evaluated, label=f"{label}.two_hop"
        )
        if raw_two_hop is not None
        else None
    )
    arbiter = (
        _build_arbiter_rust_parity_engine(
            raw_arbiter, blocks_evaluated=blocks_evaluated, label=f"{label}.arbiter"
        )
        if raw_arbiter is not None
        else None
    )
    joint_block = (
        _build_joint_block_rust_parity(
            raw_joint_block, blocks_evaluated=blocks_evaluated, label=f"{label}.joint_block"
        )
        if raw_joint_block is not None
        else None
    )
    joint_verdict = (
        _build_joint_verdict_rust_parity(
            raw_joint_verdict, blocks_evaluated=blocks_evaluated, label=f"{label}.joint_verdict"
        )
        if raw_joint_verdict is not None
        else None
    )
    size_sweep = (
        _build_size_sweep_rust_parity(
            raw_size_sweep, blocks_evaluated=blocks_evaluated, label=f"{label}.size_sweep"
        )
        if raw_size_sweep is not None
        else None
    )
    expected_all_matched = (
        (direct["all_zero_wei_matched"] if direct is not None else True)
        and (two_hop["all_zero_wei_matched"] if two_hop is not None else True)
        and (arbiter["all_exact_sha256_matched"] if arbiter is not None else True)
        and (joint_block["all_exact_matched"] if joint_block is not None else True)
        and (joint_verdict["all_exact_matched"] if joint_verdict is not None else True)
        and (size_sweep["all_exact_matched"] if size_sweep is not None else True)
    )
    expected_mismatches = (
        (direct["total_mismatches"] if direct is not None else 0)
        + (two_hop["total_mismatches"] if two_hop is not None else 0)
        + (arbiter["total_mismatches"] if arbiter is not None else 0)
        + (joint_block["total_mismatches"] if joint_block is not None else 0)
        + (joint_verdict["total_mismatches"] if joint_verdict is not None else 0)
        + (size_sweep["total_mismatches"] if size_sweep is not None else 0)
    )
    all_matched = _req_bool(raw, "all_matched", label)
    if all_matched is not expected_all_matched:
        raise ValueError(f"{label}.all_matched conflicts with sub-engine parity")
    total_mismatches = _req_nonneg_int(raw, "total_mismatches", label)
    if total_mismatches != expected_mismatches:
        raise ValueError(f"{label}.total_mismatches conflicts with sub-engine parity")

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


def _build_lifecycle_rust_parity(
    raw: Any,
    *,
    model_sha256: str,
    pool_count: int,
    min_observations: int,
) -> dict[str, Any] | None:
    if raw is None:
        return None
    label = "opportunity_lifecycle.rust_parity"
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    if raw.get("mode") != "shadow":
        raise ValueError(f"{label}.mode must be 'shadow'")
    _require_wave_non_authority(raw, label)

    python_model_sha256 = _req_sha256(raw, "python_model_sha256", label)
    if python_model_sha256 != model_sha256:
        raise ValueError(f"{label}.python_model_sha256 conflicts with model_sha256")
    raw_rust_sha = raw.get("rust_model_sha256")
    rust_model_sha256: str | None = (
        None
        if raw_rust_sha is None
        else _validate_clean_key(raw_rust_sha, f"{label}.rust_model_sha256")
    )

    exact_model_sha256_matched = _req_bool(raw, "exact_model_sha256_matched", label)
    if exact_model_sha256_matched and (
        rust_model_sha256 is None
        or _SHA256_RE.fullmatch(rust_model_sha256) is None
        or rust_model_sha256 != python_model_sha256
    ):
        raise ValueError(f"{label}.exact_model_sha256_matched conflicts with digests")
    exact_dict_matched = _req_bool(raw, "exact_dict_matched", label)
    if exact_dict_matched and not exact_model_sha256_matched:
        raise ValueError(
            f"{label}.exact_dict_matched cannot be true when exact_model_sha256_matched is false"
        )

    observations_count = _req_nonneg_int(raw, "observations_count", label)
    if observations_count < min_observations:
        raise ValueError(f"{label}.observations_count is below pool observations sum")
    rust_pool_count = _req_nonneg_int(raw, "pool_count", label)
    if rust_pool_count != pool_count:
        raise ValueError(f"{label}.pool_count conflicts with pool_count")

    python_lifecycle_us = _req_nonneg_int(raw, "python_lifecycle_us", label)
    rust_lifecycle_us = _req_nonneg_int(raw, "rust_lifecycle_us", label)
    speedup_ratio = _parse_opt_int_speedup_ratio(raw.get("speedup_ratio"), f"{label}.speedup_ratio")

    mismatches_count = _req_nonneg_int(raw, "mismatches_count", label)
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


def _build_reth_minipool_oracle(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_minipool_oracle`` fail-closed."""
    _reject_floats_and_authority(raw, "reth_minipool_oracle", require_direct_gate_false=True)
    _require_wave_non_authority(raw, "reth_minipool_oracle")
    available = _opt_bool(raw, "available")
    if available is False:
        if any(
            raw.get(field) is not None
            for field in (
                "schema",
                "report_sha256",
                "share_source",
                "strictly_causal_onchain_verified",
                "transactions",
                "floor_exact_hits",
                "any_candidate_exact_hits",
                "natural_32_exact_hits",
                "within_1_bps_hits",
                "any_candidate_within_1_bps_hits",
            )
        ):
            raise ValueError("conflicting reth_minipool_oracle availability")
        return _empty_reth_minipool_oracle()

    if raw.get("schema") != _MINIPOOL_ORACLE_SCHEMA:
        raise ValueError(f"reth_minipool_oracle.schema must be {_MINIPOOL_ORACLE_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", "reth_minipool_oracle")
    share_source = raw.get("share_source")
    if type(share_source) is not str or share_source not in _MINIPOOL_SHARE_SOURCES:
        raise ValueError("reth_minipool_oracle.share_source invalid")
    strictly_causal = _req_bool(raw, "strictly_causal_onchain_verified", "reth_minipool_oracle")
    if strictly_causal and share_source != "onchain_multicall_verified":
        raise ValueError(
            "reth_minipool_oracle.strictly_causal_onchain_verified conflicts with share_source"
        )
    transactions = _req_nonneg_int(raw, "transactions", "reth_minipool_oracle")
    floor_exact_hits = _req_nonneg_int(raw, "floor_exact_hits", "reth_minipool_oracle")
    any_candidate_exact_hits = _req_nonneg_int(
        raw, "any_candidate_exact_hits", "reth_minipool_oracle"
    )
    natural_32_exact_hits = _req_nonneg_int(raw, "natural_32_exact_hits", "reth_minipool_oracle")
    within_1_bps_primary = _opt_int(raw, "within_1_bps_hits", nonneg=True)
    within_1_bps_alias = _opt_int(raw, "any_candidate_within_1_bps_hits", nonneg=True)
    if (
        within_1_bps_primary is not None
        and within_1_bps_alias is not None
        and within_1_bps_primary != within_1_bps_alias
    ):
        raise ValueError("reth_minipool_oracle conflicting within_1_bps_hits")
    within_1_bps_hits = (
        within_1_bps_primary if within_1_bps_primary is not None else within_1_bps_alias
    )
    if floor_exact_hits > any_candidate_exact_hits or any_candidate_exact_hits > transactions:
        raise ValueError("reth_minipool_oracle exact hit counts exceed bounds")
    if natural_32_exact_hits > transactions:
        raise ValueError("reth_minipool_oracle natural_32_exact_hits exceeds transactions")
    if within_1_bps_hits is not None and (
        within_1_bps_hits < any_candidate_exact_hits or within_1_bps_hits > transactions
    ):
        raise ValueError("reth_minipool_oracle within_1_bps_hits out of bounds")
    return {
        "available": True,
        "schema": _MINIPOOL_ORACLE_SCHEMA,
        "report_sha256": report_sha256,
        "share_source": share_source,
        "strictly_causal_onchain_verified": strictly_causal,
        "transactions": transactions,
        "floor_exact_hits": floor_exact_hits,
        "any_candidate_exact_hits": any_candidate_exact_hits,
        "natural_32_exact_hits": natural_32_exact_hits,
        "within_1_bps_hits": within_1_bps_hits,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _build_natural_v4_validation(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("reth_wsteth_forward.natural_v4_swap_validation must be a JSON object")
    for flag in (
        "counts_toward_direct_5bps_gate",
        "counts_toward_two_hop_threshold",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
    ):
        if raw.get(flag) is not False:
            raise ValueError(f"reth_wsteth_forward.natural_v4_swap_validation.{flag} must be false")
    total_natural_buys = _req_nonneg_int(
        raw, "total_natural_buys", "reth_wsteth_forward.natural_v4_swap_validation"
    )
    timely_paired_buys = _req_nonneg_int(
        raw, "timely_paired_buys", "reth_wsteth_forward.natural_v4_swap_validation"
    )
    if timely_paired_buys > total_natural_buys:
        raise ValueError(
            "reth_wsteth_forward.natural_v4_swap_validation timely_paired_buys exceeds total"
        )
    median_err = _parse_opt_ratio_dict(
        raw.get("median_leg2_error_bps"),
        "reth_wsteth_forward.natural_v4_swap_validation.median_leg2_error_bps",
    )
    max_err = _parse_opt_ratio_dict(
        raw.get("max_leg2_error_bps"),
        "reth_wsteth_forward.natural_v4_swap_validation.max_leg2_error_bps",
    )
    if timely_paired_buys == 0 and (median_err is not None or max_err is not None):
        raise ValueError(
            "reth_wsteth_forward.natural_v4_swap_validation errors must be null when 0"
        )
    if timely_paired_buys > 0 and (median_err is None or max_err is None):
        raise ValueError(
            "reth_wsteth_forward.natural_v4_swap_validation missing error metrics for paired buys"
        )

    by_pool: dict[str, dict[str, Any]] = {}
    raw_by_pool = raw.get("by_pool")
    if raw_by_pool is not None:
        if not isinstance(raw_by_pool, dict):
            raise ValueError(
                "reth_wsteth_forward.natural_v4_swap_validation.by_pool must be a JSON object"
            )
        for pool_id, entry in sorted(raw_by_pool.items()):
            clean_pool = _validate_clean_key(
                pool_id, "reth_wsteth_forward.natural_v4_swap_validation.by_pool"
            )
            if not isinstance(entry, dict):
                raise ValueError(
                    f"reth_wsteth_forward.natural_v4_swap_validation.by_pool[{clean_pool!r}] bad"
                )
            for flag in (
                "counts_toward_direct_5bps_gate",
                "counts_toward_two_hop_threshold",
                "execution_eligible",
                "release_permitted",
                "promotion_evaluated",
            ):
                if flag in entry and entry[flag] is not False:
                    raise ValueError(
                        f"reth_wsteth_forward.natural_v4_swap_validation.by_pool.{flag} bad"
                    )
            p_label = f"reth_wsteth_forward.natural_v4_swap_validation.by_pool[{clean_pool}]"
            p_total = _req_nonneg_int(entry, "total_natural_buys", p_label)
            p_paired = _req_nonneg_int(entry, "timely_paired_buys", p_label)
            if p_paired > p_total:
                raise ValueError(f"{p_label} timely_paired_buys exceeds total_natural_buys")
            p_median = _parse_opt_ratio_dict(
                entry.get("median_leg2_error_bps"), f"{p_label}.median_leg2_error_bps"
            )
            p_max = _parse_opt_ratio_dict(
                entry.get("max_leg2_error_bps"), f"{p_label}.max_leg2_error_bps"
            )
            if p_paired == 0 and (p_median is not None or p_max is not None):
                raise ValueError(f"{p_label} errors must be null when timely_paired_buys=0")
            if p_paired > 0 and (p_median is None or p_max is None):
                raise ValueError(f"{p_label} missing error metrics for paired buys")
            by_pool[clean_pool] = {
                "total_natural_buys": p_total,
                "timely_paired_buys": p_paired,
                "median_leg2_error_bps": p_median,
                "max_leg2_error_bps": p_max,
            }
        if by_pool:
            if sum(item["total_natural_buys"] for item in by_pool.values()) != total_natural_buys:
                raise ValueError(
                    "reth_wsteth_forward.natural_v4_swap_validation.by_pool total mismatch"
                )
            if sum(item["timely_paired_buys"] for item in by_pool.values()) != timely_paired_buys:
                raise ValueError(
                    "reth_wsteth_forward.natural_v4_swap_validation.by_pool paired mismatch"
                )

    return {
        "total_natural_buys": total_natural_buys,
        "timely_paired_buys": timely_paired_buys,
        "median_leg2_error_bps": median_err,
        "max_leg2_error_bps": max_err,
        "by_pool": by_pool,
        "counts_toward_direct_5bps_gate": False,
        "counts_toward_two_hop_threshold": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _build_reth_wsteth_forward(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_wsteth_forward`` fail-closed."""
    _reject_floats_and_authority(raw, "reth_wsteth_forward", require_direct_gate_false=True)
    _require_wave_non_authority(raw, "reth_wsteth_forward")
    available = _opt_bool(raw, "available")
    if available is False:
        if any(
            raw.get(field) is not None
            for field in (
                "schema",
                "report_sha256",
                "blocks_verified",
                "timely_publication_confirmed_pairs",
                "total_two_hop_fills",
                "parent_predicted_exact_hits",
                "natural_v4_swap_validation",
            )
        ):
            raise ValueError("conflicting reth_wsteth_forward availability")
        return _empty_reth_wsteth_forward()

    if raw.get("schema") != _WSTETH_FORWARD_SCHEMA:
        raise ValueError(f"reth_wsteth_forward.schema must be {_WSTETH_FORWARD_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", "reth_wsteth_forward")
    blocks_verified = _req_nonneg_int(raw, "blocks_verified", "reth_wsteth_forward")
    if blocks_verified < 1:
        raise ValueError("reth_wsteth_forward.blocks_verified must be >= 1")
    timely_pairs = _req_nonneg_int(raw, "timely_publication_confirmed_pairs", "reth_wsteth_forward")
    if timely_pairs > blocks_verified - 1:
        raise ValueError(
            "reth_wsteth_forward.timely_publication_confirmed_pairs exceeds blocks_verified - 1"
        )
    total_two_hop_fills = _req_nonneg_int(raw, "total_two_hop_fills", "reth_wsteth_forward")
    parent_predicted_exact_hits = _req_nonneg_int(
        raw, "parent_predicted_exact_hits", "reth_wsteth_forward"
    )
    if parent_predicted_exact_hits > total_two_hop_fills:
        raise ValueError(
            "reth_wsteth_forward.parent_predicted_exact_hits exceeds total_two_hop_fills"
        )
    natural_v4_summary = _build_natural_v4_validation(raw.get("natural_v4_swap_validation"))
    return {
        "available": True,
        "schema": _WSTETH_FORWARD_SCHEMA,
        "report_sha256": report_sha256,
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


def _build_reth_route_arbiter(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_route_arbiter`` fail-closed."""
    _reject_floats_and_authority(raw, "reth_route_arbiter", require_direct_gate_false=True)
    _require_wave_non_authority(raw, "reth_route_arbiter")
    available = _opt_bool(raw, "available")
    if available is False:
        if (
            any(
                raw.get(field) is not None
                for field in (
                    "schema",
                    "report_sha256",
                    "blocks_evaluated",
                    "overlap_blocks_count",
                    "self_bid_collisions_admitted",
                    "rust_parity",
                )
            )
            or raw.get("route_win_counts") not in (None, {})
            or raw.get("crossover_medians_gwei") not in (None, {})
        ):
            raise ValueError("conflicting reth_route_arbiter availability")
        return _empty_reth_route_arbiter()

    schema = raw.get("schema")
    if type(schema) is not str or schema not in _ROUTE_ARBITER_SCHEMAS:
        raise ValueError("reth_route_arbiter.schema invalid")
    report_sha256 = _req_sha256(raw, "report_sha256", "reth_route_arbiter")
    blocks_evaluated = _req_nonneg_int(raw, "blocks_evaluated", "reth_route_arbiter")
    overlap_blocks_count = _req_nonneg_int(raw, "overlap_blocks_count", "reth_route_arbiter")
    if overlap_blocks_count > blocks_evaluated:
        raise ValueError("reth_route_arbiter.overlap_blocks_count exceeds blocks_evaluated")

    raw_win_counts = raw.get("route_win_counts")
    if not isinstance(raw_win_counts, dict):
        raise ValueError("reth_route_arbiter.route_win_counts must be a JSON object")
    route_win_counts: dict[str, int] = {}
    for family, count in sorted(raw_win_counts.items()):
        clean_family = _validate_clean_key(family, "reth_route_arbiter.route_win_counts")
        if type(count) is not int or count < 0:
            raise ValueError(
                f"reth_route_arbiter.route_win_counts[{clean_family!r}] must be non-negative int"
            )
        route_win_counts[clean_family] = count
    total_wins = sum(route_win_counts.values())
    if total_wins > blocks_evaluated:
        raise ValueError("reth_route_arbiter.route_win_counts sum exceeds blocks_evaluated")
    if "none" in route_win_counts and total_wins != blocks_evaluated:
        raise ValueError("reth_route_arbiter.route_win_counts sum disagrees with blocks_evaluated")

    self_bid_collisions_admitted = _req_nonneg_int(
        raw, "self_bid_collisions_admitted", "reth_route_arbiter"
    )
    raw_crossovers = raw.get("crossover_medians_gwei")
    if not isinstance(raw_crossovers, dict):
        raise ValueError("reth_route_arbiter.crossover_medians_gwei must be a JSON object")
    crossover_medians_gwei: dict[str, str] = {}
    for pair_key, gwei_str in sorted(raw_crossovers.items()):
        clean_pair = _validate_clean_key(pair_key, "reth_route_arbiter.crossover_medians_gwei")
        if type(gwei_str) is not str or _GWEI_DECIMAL_STR_RE.fullmatch(gwei_str) is None:
            raise ValueError(
                f"reth_route_arbiter.crossover_medians_gwei[{clean_pair!r}] must be Gwei decimal"
            )
        crossover_medians_gwei[clean_pair] = gwei_str

    rust_parity = _build_route_arbiter_rust_parity(
        raw.get("rust_parity"), blocks_evaluated=blocks_evaluated
    )

    out: dict[str, Any] = {
        "available": True,
        "schema": schema,
        "report_sha256": report_sha256,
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


def _build_opportunity_lifecycle(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``opportunity_lifecycle`` fail-closed."""
    _reject_floats_and_authority(raw, "opportunity_lifecycle", require_direct_gate_false=True)
    _require_wave_non_authority(raw, "opportunity_lifecycle")
    if "requests_used" in raw and (
        type(raw["requests_used"]) is not int or raw["requests_used"] != 0
    ):
        raise ValueError("opportunity_lifecycle.requests_used must be 0")
    available = _opt_bool(raw, "available")
    if available is False:
        if (
            any(
                raw.get(field) is not None
                for field in (
                    "schema",
                    "report_sha256",
                    "model_sha256",
                    "merged_blocks_count",
                    "pool_count",
                    "slow_to_fast_flips",
                    "rust_parity",
                )
            )
            or raw.get("tier_counts") not in (None, {})
            or raw.get("pools_summary") not in (None, {})
        ):
            raise ValueError("conflicting opportunity_lifecycle availability")
        return _empty_opportunity_lifecycle()

    if raw.get("schema") != _OPPORTUNITY_LIFECYCLE_SCHEMA:
        raise ValueError(f"opportunity_lifecycle.schema must be {_OPPORTUNITY_LIFECYCLE_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", "opportunity_lifecycle")
    model_sha256 = _req_sha256(raw, "model_sha256", "opportunity_lifecycle")
    merged_blocks_count = _req_nonneg_int(raw, "merged_blocks_count", "opportunity_lifecycle")
    pool_count = _req_nonneg_int(raw, "pool_count", "opportunity_lifecycle")
    slow_to_fast_flips = _req_nonneg_int(raw, "slow_to_fast_flips", "opportunity_lifecycle")
    if slow_to_fast_flips > merged_blocks_count:
        raise ValueError("opportunity_lifecycle.slow_to_fast_flips exceeds merged_blocks_count")

    raw_tier_counts = raw.get("tier_counts")
    if not isinstance(raw_tier_counts, dict) or set(raw_tier_counts) != _LIFECYCLE_TIER_SET:
        raise ValueError("opportunity_lifecycle.tier_counts must carry exact scheduling tiers")
    tier_counts: dict[str, int] = {
        tier: _req_nonneg_int(raw_tier_counts, tier, "opportunity_lifecycle.tier_counts")
        for tier in _LIFECYCLE_TIERS
    }
    if sum(tier_counts.values()) != pool_count:
        raise ValueError("opportunity_lifecycle.tier_counts sum disagrees with pool_count")

    raw_pools = raw.get("pools_summary")
    if not isinstance(raw_pools, dict):
        raise ValueError("opportunity_lifecycle.pools_summary must be a JSON object")
    if len(raw_pools) != pool_count:
        raise ValueError("opportunity_lifecycle.pools_summary length disagrees with pool_count")

    pools_summary: dict[str, dict[str, Any]] = {}
    counted_tiers: dict[str, int] = dict.fromkeys(_LIFECYCLE_TIERS, 0)
    for pool_id, entry in sorted(raw_pools.items()):
        clean_pool = _validate_clean_key(pool_id, "opportunity_lifecycle.pools_summary")
        if not isinstance(entry, dict):
            raise ValueError(
                f"opportunity_lifecycle.pools_summary[{clean_pool!r}] must be a JSON object"
            )
        p_label = f"opportunity_lifecycle.pools_summary[{clean_pool}]"
        venue = _validate_clean_key(entry.get("venue"), f"{p_label}.venue")
        observations_count = _req_nonneg_int(entry, "observations_count", p_label)
        if observations_count < 1:
            raise ValueError(f"{p_label}.observations_count must be >= 1")
        if observations_count > merged_blocks_count:
            raise ValueError(f"{p_label}.observations_count exceeds merged_blocks_count")
        scheduling_tier = entry.get("scheduling_tier")
        if type(scheduling_tier) is not str or scheduling_tier not in _LIFECYCLE_TIER_SET:
            raise ValueError(f"{p_label}.scheduling_tier invalid")
        counted_tiers[scheduling_tier] += 1
        pools_summary[clean_pool] = {
            "venue": venue,
            "observations_count": observations_count,
            "scheduling_tier": scheduling_tier,
            "price_change_rate_bps": _opt_bps_int(entry, "price_change_rate_bps", p_label),
            "liquidity_change_rate_bps": _opt_bps_int(entry, "liquidity_change_rate_bps", p_label),
            "burn_competition_rate_bps": _req_bps_int(entry, "burn_competition_rate_bps", p_label),
            "lag1_survival_net_rate_bps": _opt_bps_int(
                entry, "lag1_survival_net_rate_bps", p_label
            ),
            "lag5_survival_net_rate_bps": _opt_bps_int(
                entry, "lag5_survival_net_rate_bps", p_label
            ),
        }

    if counted_tiers != tier_counts:
        raise ValueError("opportunity_lifecycle.tier_counts disagrees with pools_summary")

    min_observations = sum(item["observations_count"] for item in pools_summary.values())
    rust_parity = _build_lifecycle_rust_parity(
        raw.get("rust_parity"),
        model_sha256=model_sha256,
        pool_count=pool_count,
        min_observations=min_observations,
    )

    out: dict[str, Any] = {
        "available": True,
        "schema": _OPPORTUNITY_LIFECYCLE_SCHEMA,
        "report_sha256": report_sha256,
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


def _build_attribution_route_counts(
    raw: Any,
    *,
    expected_total: int,
    label: str,
) -> dict[str, int]:
    if not isinstance(raw, dict) or set(raw) != _ATTRIBUTION_ROUTE_CLASS_SET:
        raise ValueError(f"{label} must carry exact 5 route classes")
    counts = {rc: _req_nonneg_int(raw, rc, label) for rc in _ATTRIBUTION_ROUTE_CLASSES}
    if sum(counts.values()) != expected_total:
        raise ValueError(f"{label} sum disagrees with total receipts ({expected_total})")
    return counts


def _build_attribution_share_bps(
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
        bps = _req_bps_int(raw, rc, label)
        expected = (counts[rc] * _BPS_DENOM) // total if total > 0 else 0
        if bps != expected:
            raise ValueError(f"{label}.{rc} ({bps}) disagrees with floor bps ({expected})")
        shares[rc] = bps
    return shares


def _build_str_nonneg_int_map(raw: Any, label: str) -> dict[str, int]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    out: dict[str, int] = {}
    for key, count in sorted(raw.items()):
        clean_key = _validate_clean_key(key, label)
        if type(count) is not int or count < 0:
            raise ValueError(f"{label}[{clean_key!r}] must be a non-negative strict integer")
        out[clean_key] = count
    return out


def _build_attribution_matrix(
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
            min_wei = _req_uint_str(bucket, "min_wei", b_label)
            max_wei = _opt_uint_str(bucket, "max_wei_exclusive", b_label)
            if min_wei != exp_min or max_wei != exp_max:
                raise ValueError(f"{b_label} bucket bounds disagree with canonical regime")
        else:
            min_wei = _opt_uint_str(bucket, "min_wei", b_label)
            max_wei = _opt_uint_str(bucket, "max_wei_exclusive", b_label)
            if min_wei is not None and max_wei is not None and int(max_wei) <= int(min_wei):
                raise ValueError(f"{b_label}.max_wei_exclusive must exceed min_wei")
        total_receipts = _req_nonneg_int(bucket, "total_receipts", b_label)
        rc_counts = _build_attribution_route_counts(
            bucket.get("route_class_counts"),
            expected_total=total_receipts,
            label=f"{b_label}.route_class_counts",
        )
        rc_shares = _build_attribution_share_bps(
            bucket.get("route_class_share_bps"),
            counts=rc_counts,
            total=total_receipts,
            label=f"{b_label}.route_class_share_bps",
        )
        burned_wei = _req_uint_str(bucket, "total_reth_burned_wei", b_label)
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


def _build_bidding_channel_matrix(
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
        known = _req_nonneg_int(entry, "known_priority_fee_count", e_label)
        unknown = _req_nonneg_int(entry, "unknown_priority_fee_count", e_label)
        zero = _req_nonneg_int(entry, "zero_priority_fee_count", e_label)
        positive = _req_nonneg_int(entry, "positive_priority_fee_count", e_label)
        if known + unknown != route_class_counts[rc]:
            raise ValueError(
                f"{e_label} known+unknown ({known + unknown}) disagrees with route_class_counts"
            )
        if zero + positive != known:
            raise ValueError(f"{e_label} zero+positive ({zero + positive}) disagrees with known")
        zero_bps = _req_bps_int(entry, "zero_priority_share_bps", e_label)
        expected_zero_bps = (zero * _BPS_DENOM) // known if known > 0 else 0
        if zero_bps != expected_zero_bps:
            raise ValueError(
                f"{e_label}.zero_priority_share_bps ({zero_bps}) disagrees with floor bps "
                f"({expected_zero_bps})"
            )
        paid_sum_wei = _req_uint_str(entry, "priority_fee_paid_sum_wei", e_label)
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


def _build_gas_used_by_route_class(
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
        n = _req_nonneg_int(entry, "n", e_label)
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
            q_min = _req_nonneg_int(entry, "min", e_label)
            q_p25 = _req_nonneg_int(entry, "p25", e_label)
            q_median = _req_nonneg_int(entry, "median", e_label)
            q_p75 = _req_nonneg_int(entry, "p75", e_label)
            q_max = _req_nonneg_int(entry, "max", e_label)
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


def _build_reth_campaign_attribution(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_campaign_attribution`` fail-closed."""
    label = "reth_campaign_attribution"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if (
            any(
                raw.get(field) is not None
                for field in (
                    "schema",
                    "report_sha256",
                    "chain_id",
                    "requests_used",
                    "runs_scanned",
                    "raw_logs_verified_runs",
                    "from_block",
                    "to_block",
                    "unique_receipts",
                    "conservation_verified_count",
                    "total_reth_burned_wei",
                    "total_eth_redeemed_wei",
                    "unknown_burn_size_count",
                    "unknown_base_fee_count",
                )
            )
            or any(
                raw.get(field) not in (None, {})
                for field in (
                    "route_class_counts",
                    "route_class_share_bps",
                    "route_class_reth_burned_wei",
                    "direct_pool_counts",
                    "wsteth_pool_pair_counts",
                    "base_fee_regime_matrix",
                    "burn_size_matrix",
                    "true_base_fee_regime_matrix",
                    "bidding_channel_matrix",
                    "gas_used_by_route_class",
                )
            )
            or raw.get("top_burners") not in (None, [])
        ):
            raise ValueError("conflicting reth_campaign_attribution availability")
        return _empty_reth_campaign_attribution()

    if raw.get("schema") != _CAMPAIGN_ATTRIBUTION_SCHEMA:
        raise ValueError(f"{label}.schema must be {_CAMPAIGN_ATTRIBUTION_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    chain_id = _req_nonneg_int(raw, "chain_id", label)
    if chain_id != 1:
        raise ValueError(f"{label}.chain_id must be 1")
    requests_used = _req_nonneg_int(raw, "requests_used", label)
    if requests_used != 0:
        raise ValueError(f"{label}.requests_used must be 0")

    runs_scanned = _req_nonneg_int(raw, "runs_scanned", label)
    if runs_scanned < 1:
        raise ValueError(f"{label}.runs_scanned must be >= 1")
    raw_logs_verified_runs = _req_nonneg_int(raw, "raw_logs_verified_runs", label)
    if raw_logs_verified_runs > runs_scanned:
        raise ValueError(f"{label}.raw_logs_verified_runs exceeds runs_scanned")

    from_block = _opt_int(raw, "from_block", nonneg=True)
    to_block = _opt_int(raw, "to_block", nonneg=True)
    if (from_block is None) != (to_block is None):
        raise ValueError(f"{label}.from_block and to_block must match nullability")
    if from_block is not None and to_block is not None and to_block < from_block:
        raise ValueError(f"{label}.to_block precedes from_block")

    unique_receipts = _req_nonneg_int(raw, "unique_receipts", label)
    conservation_verified_count = _req_nonneg_int(raw, "conservation_verified_count", label)
    if conservation_verified_count > unique_receipts:
        raise ValueError(f"{label}.conservation_verified_count exceeds unique_receipts")

    route_class_counts = _build_attribution_route_counts(
        raw.get("route_class_counts"),
        expected_total=unique_receipts,
        label=f"{label}.route_class_counts",
    )
    route_class_share_bps = _build_attribution_share_bps(
        raw.get("route_class_share_bps"),
        counts=route_class_counts,
        total=unique_receipts,
        label=f"{label}.route_class_share_bps",
    )

    raw_rc_burned = raw.get("route_class_reth_burned_wei")
    if not isinstance(raw_rc_burned, dict) or set(raw_rc_burned) != _ATTRIBUTION_ROUTE_CLASS_SET:
        raise ValueError(f"{label}.route_class_reth_burned_wei must carry exact 5 route classes")
    route_class_reth_burned_wei = {
        rc: _req_uint_str(raw_rc_burned, rc, f"{label}.route_class_reth_burned_wei")
        for rc in _ATTRIBUTION_ROUTE_CLASSES
    }
    for rc in _ATTRIBUTION_ROUTE_CLASSES:
        if route_class_counts[rc] == 0 and route_class_reth_burned_wei[rc] != "0":
            raise ValueError(
                f"{label}.route_class_reth_burned_wei.{rc} must be '0' when count is 0"
            )
    total_reth_burned_wei = _req_uint_str(raw, "total_reth_burned_wei", label)
    total_reth_burned_int = int(total_reth_burned_wei)
    if sum(int(v) for v in route_class_reth_burned_wei.values()) != total_reth_burned_int:
        raise ValueError(f"{label}.route_class_reth_burned_wei sum disagrees with total")
    total_eth_redeemed_wei = _req_uint_str(raw, "total_eth_redeemed_wei", label)
    if unique_receipts == 0 and total_eth_redeemed_wei != "0":
        raise ValueError(f"{label}.total_eth_redeemed_wei must be '0' with 0 receipts")

    direct_pool_counts = _build_str_nonneg_int_map(
        raw.get("direct_pool_counts"), f"{label}.direct_pool_counts"
    )
    wsteth_pool_pair_counts = _build_str_nonneg_int_map(
        raw.get("wsteth_pool_pair_counts"), f"{label}.wsteth_pool_pair_counts"
    )

    (
        base_fee_regime_matrix,
        bf_total,
        bf_class_totals,
        bf_burned_sum,
    ) = _build_attribution_matrix(
        raw.get("base_fee_regime_matrix"),
        expected_keys=_ATTRIBUTION_BASE_FEE_BUCKETS,
        expected_key_set=_ATTRIBUTION_BASE_FEE_BUCKET_SET,
        label=f"{label}.base_fee_regime_matrix",
    )
    if bf_total != unique_receipts:
        raise ValueError(f"{label}.base_fee_regime_matrix total disagrees with unique_receipts")
    if bf_class_totals != route_class_counts:
        raise ValueError(f"{label}.base_fee_regime_matrix class sums disagree with summary")
    if bf_burned_sum != total_reth_burned_int:
        raise ValueError(f"{label}.base_fee_regime_matrix burned wei disagrees with total")

    unknown_burn_size_count = _req_nonneg_int(raw, "unknown_burn_size_count", label)
    if unknown_burn_size_count > unique_receipts:
        raise ValueError(f"{label}.unknown_burn_size_count exceeds unique_receipts")

    (
        burn_size_matrix,
        bs_total,
        bs_class_totals,
        bs_burned_sum,
    ) = _build_attribution_matrix(
        raw.get("burn_size_matrix"),
        expected_keys=_ATTRIBUTION_BURN_SIZE_BUCKETS,
        expected_key_set=_ATTRIBUTION_BURN_SIZE_BUCKET_SET,
        label=f"{label}.burn_size_matrix",
    )
    if bs_total != unique_receipts - unknown_burn_size_count:
        raise ValueError(f"{label}.burn_size_matrix total disagrees with known-size receipts")
    if any(bs_class_totals[rc] > route_class_counts[rc] for rc in _ATTRIBUTION_ROUTE_CLASSES):
        raise ValueError(f"{label}.burn_size_matrix route class exceeds total route_class_counts")
    if bs_burned_sum != total_reth_burned_int:
        raise ValueError(f"{label}.burn_size_matrix burned wei disagrees with total")

    raw_top_burners = raw.get("top_burners")
    if not isinstance(raw_top_burners, list) or len(raw_top_burners) > _MAX_ATTRIBUTION_TOP_BURNERS:
        raise ValueError(f"{label}.top_burners must be a bounded list")
    if unique_receipts == 0 and raw_top_burners:
        raise ValueError(f"{label}.top_burners must be empty with 0 receipts")

    top_burners: list[dict[str, Any]] = []
    seen_burners: set[str] = set()
    burners_receipt_sum = 0
    burners_wei_sum = 0
    for idx, entry in enumerate(raw_top_burners):
        b_label = f"{label}.top_burners[{idx}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{b_label} must be a JSON object")
        address = _validate_clean_key(entry.get("address"), f"{b_label}.address")
        if address in seen_burners:
            raise ValueError(f"{b_label} duplicates burner address {address!r}")
        seen_burners.add(address)
        receipt_count = _req_nonneg_int(entry, "receipt_count", b_label)
        if receipt_count < 1 or receipt_count > unique_receipts:
            raise ValueError(f"{b_label}.receipt_count out of bounds")
        share_bps = _req_bps_int(entry, "share_bps", b_label)
        expected_share = (receipt_count * _BPS_DENOM) // unique_receipts
        if abs(share_bps - expected_share) > 1:
            raise ValueError(f"{b_label}.share_bps conflicts with receipt_count / unique_receipts")
        burned_wei = _req_uint_str(entry, "total_reth_burned_wei", b_label)
        burned_wei_int = int(burned_wei)
        if burned_wei_int > total_reth_burned_int:
            raise ValueError(f"{b_label}.total_reth_burned_wei exceeds total_reth_burned_wei")
        raw_burner_rc = entry.get("route_class_counts")
        burner_rc = (
            _build_attribution_route_counts(
                raw_burner_rc,
                expected_total=receipt_count,
                label=f"{b_label}.route_class_counts",
            )
            if raw_burner_rc not in (None, {})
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
        raise ValueError(f"{label}.top_burners receipt sum exceeds total")
    if burners_wei_sum > total_reth_burned_int:
        raise ValueError(f"{label}.top_burners burned wei sum exceeds total")

    has_true_bf = "true_base_fee_regime_matrix" in raw
    has_unknown_bf = "unknown_base_fee_count" in raw
    if has_true_bf != has_unknown_bf:
        raise ValueError(
            f"{label}.true_base_fee_regime_matrix and unknown_base_fee_count must be present "
            "together"
        )
    true_base_fee_regime_matrix: dict[str, dict[str, Any]] | None = None
    unknown_base_fee_count: int | None = None
    if has_true_bf:
        unknown_base_fee_count = _req_nonneg_int(raw, "unknown_base_fee_count", label)
        if unknown_base_fee_count > unique_receipts:
            raise ValueError(f"{label}.unknown_base_fee_count exceeds unique_receipts")
        (
            true_base_fee_regime_matrix,
            tbf_total,
            tbf_class_totals,
            tbf_burned_sum,
        ) = _build_attribution_matrix(
            raw.get("true_base_fee_regime_matrix"),
            expected_keys=_ATTRIBUTION_BASE_FEE_BUCKETS,
            expected_key_set=_ATTRIBUTION_BASE_FEE_BUCKET_SET,
            label=f"{label}.true_base_fee_regime_matrix",
            expected_bounds=_ATTRIBUTION_BASE_FEE_BOUNDS,
        )
        if tbf_total + unknown_base_fee_count != unique_receipts:
            raise ValueError(
                f"{label}.true_base_fee_regime_matrix + unknown_base_fee_count disagrees with "
                "unique_receipts"
            )
        if unknown_base_fee_count == 0:
            if tbf_class_totals != route_class_counts:
                raise ValueError(
                    f"{label}.true_base_fee_regime_matrix class sums disagree with summary"
                )
            if tbf_burned_sum != total_reth_burned_int:
                raise ValueError(
                    f"{label}.true_base_fee_regime_matrix burned wei disagrees with total"
                )
        else:
            if any(
                tbf_class_totals[rc] > route_class_counts[rc] for rc in _ATTRIBUTION_ROUTE_CLASSES
            ):
                raise ValueError(
                    f"{label}.true_base_fee_regime_matrix class sum exceeds route_class_counts"
                )
            if tbf_burned_sum > total_reth_burned_int:
                raise ValueError(f"{label}.true_base_fee_regime_matrix burned wei exceeds total")

    bidding_channel_matrix: dict[str, dict[str, Any]] | None = None
    if "bidding_channel_matrix" in raw:
        bidding_channel_matrix = _build_bidding_channel_matrix(
            raw.get("bidding_channel_matrix"),
            route_class_counts=route_class_counts,
            label=f"{label}.bidding_channel_matrix",
        )
        if unknown_base_fee_count is not None:
            total_unknown_priority = sum(
                bidding_channel_matrix[rc]["unknown_priority_fee_count"]
                for rc in _ATTRIBUTION_ROUTE_CLASSES
            )
            if total_unknown_priority != unknown_base_fee_count:
                raise ValueError(
                    f"{label}.bidding_channel_matrix unknown_priority_fee_count sum disagrees "
                    "with unknown_base_fee_count"
                )

    gas_used_by_route_class: dict[str, dict[str, int | None]] | None = None
    if "gas_used_by_route_class" in raw:
        gas_used_by_route_class = _build_gas_used_by_route_class(
            raw.get("gas_used_by_route_class"),
            route_class_counts=route_class_counts,
            label=f"{label}.gas_used_by_route_class",
        )

    out: dict[str, Any] = {
        "available": True,
        "schema": _CAMPAIGN_ATTRIBUTION_SCHEMA,
        "report_sha256": report_sha256,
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
    return (count * _BPS_DENOM) // total


def _closeout_completion_bps(runs_completed: int, target_runs: int) -> int:
    return min(_BPS_DENOM, (runs_completed * _BPS_DENOM) // target_runs)


def _closeout_savings_bps(baseline_gas: int, executed_gas: int) -> int:
    return ((baseline_gas - executed_gas) * _BPS_DENOM) // baseline_gas


def _build_closeout_safety(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _CLOSEOUT_SAFETY_KEYS:
        raise ValueError(f"{label} must carry exact safety_and_gate_status keys")
    _require_wave_non_authority(raw, label)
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


def _build_closeout_progress(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must carry exact campaign_progress keys")
    raw_keys = set(raw)
    if raw_keys not in (_CLOSEOUT_LEGACY_PROGRESS_KEYS, _CLOSEOUT_PROGRESS_KEYS):
        raise ValueError(f"{label} must carry exact campaign_progress keys")
    runs_completed = _req_nonneg_int(raw, "runs_completed", label)
    target_runs = _req_nonneg_int(raw, "target_runs", label)
    if target_runs < 1:
        raise ValueError(f"{label}.target_runs must be >= 1")
    completion_bps = _req_bps_int(raw, "completion_bps", label)
    if completion_bps != _closeout_completion_bps(runs_completed, target_runs):
        raise ValueError(f"{label}.completion_bps disagrees with runs_completed / target_runs")
    campaign_complete = _req_bool(raw, "campaign_complete", label)
    if campaign_complete is not (runs_completed >= target_runs):
        raise ValueError(f"{label}.campaign_complete disagrees with runs_completed >= target_runs")
    from_block = _req_nonneg_int(raw, "from_block", label)
    to_block = _req_nonneg_int(raw, "to_block", label)
    if to_block < from_block:
        raise ValueError(f"{label}.to_block precedes from_block")
    blocks_span = _req_nonneg_int(raw, "blocks_span", label)
    if blocks_span != to_block - from_block + 1:
        raise ValueError(f"{label}.blocks_span disagrees with to_block - from_block + 1")
    zero_gap_verified = _req_bool(raw, "zero_gap_verified", label)
    unique_receipts = _req_nonneg_int(raw, "unique_receipts", label)
    conservation_verified_count = _req_nonneg_int(raw, "conservation_verified_count", label)
    if conservation_verified_count > unique_receipts:
        raise ValueError(f"{label}.conservation_verified_count exceeds unique_receipts")
    attribution_runs_scanned = _req_nonneg_int(raw, "attribution_runs_scanned", label)
    if attribution_runs_scanned < 1:
        raise ValueError(f"{label}.attribution_runs_scanned must be >= 1")
    attribution_raw_logs_verified_runs = _req_nonneg_int(
        raw, "attribution_raw_logs_verified_runs", label
    )
    if attribution_raw_logs_verified_runs > attribution_runs_scanned:
        raise ValueError(
            f"{label}.attribution_raw_logs_verified_runs exceeds attribution_runs_scanned"
        )
    total_reth_burned_wei = _req_uint_str(raw, "total_reth_burned_wei", label)
    total_eth_redeemed_wei = _req_uint_str(raw, "total_eth_redeemed_wei", label)
    requests_used = _req_nonneg_int(raw, "requests_used", label)
    rpc_cost_usd_micros = _req_nonneg_int(raw, "rpc_cost_usd_micros", label)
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
        raw_span = raw["forward_event_span_seconds"]
        if raw_span is not None and (type(raw_span) is not int or raw_span < 0):
            raise ValueError(
                f"{label}.forward_event_span_seconds must be a non-negative strict integer or null"
            )
        seven_day_window_satisfied = _req_bool(raw, "seven_day_window_satisfied", label)
        expected_seven_day = (
            runs_completed >= target_runs
            and zero_gap_verified is True
            and raw_span is not None
            and raw_span >= _SEVEN_DAY_WINDOW_SECONDS
        )
        if seven_day_window_satisfied is not expected_seven_day:
            raise ValueError(
                f"{label}.seven_day_window_satisfied conflicts with runs_completed, "
                "zero_gap_verified, and forward_event_span_seconds"
            )
        out["forward_event_span_seconds"] = raw_span
        out["seven_day_window_satisfied"] = seven_day_window_satisfied
    return out


def _build_closeout_empirical_regime(
    raw: Any,
    *,
    unique_receipts: int,
    label: str,
) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _CLOSEOUT_REGIME_KEYS:
        raise ValueError(f"{label} must carry exact empirical_regime_validation keys")
    unknown_base_fee_count = _req_nonneg_int(raw, "unknown_base_fee_count", label)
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
        tot = _req_nonneg_int(entry, "total_receipts", b_label)
        inv = _req_nonneg_int(entry, "inventory_only_count", b_label)
        direc = _req_nonneg_int(entry, "direct_eth_reth_count", b_label)
        wst = _req_nonneg_int(entry, "wsteth_two_hop_count", b_label)
        if inv + direc + wst > tot:
            raise ValueError(f"{b_label} route class counts exceed total_receipts")
        inv_bps = _opt_bps_int(entry, "inventory_only_share_bps", b_label)
        dir_bps = _opt_bps_int(entry, "direct_eth_reth_share_bps", b_label)
        wst_bps = _opt_bps_int(entry, "wsteth_two_hop_share_bps", b_label)
        if (
            inv_bps != _closeout_share_bps_or_none(inv, tot)
            or dir_bps != _closeout_share_bps_or_none(direc, tot)
            or wst_bps != _closeout_share_bps_or_none(wst, tot)
        ):
            raise ValueError(f"{b_label} share_bps conflicts with bucket counts")
        burned_wei = _req_uint_str(entry, "total_reth_burned_wei", b_label)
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

    low_share = _opt_bps_int(raw, "low_base_fee_inventory_share_bps", label)
    mid_share = _opt_bps_int(raw, "mid_base_fee_inventory_share_bps", label)
    high_share = _opt_bps_int(raw, "high_base_fee_inventory_share_bps", label)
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
    elev_share = _opt_bps_int(raw, "elevated_base_fee_inventory_share_bps", label)
    if elev_share != _closeout_share_bps_or_none(elev_inv, elev_tot):
        raise ValueError(f"{label}.elevated_base_fee_inventory_share_bps conflicts with buckets")

    expected_rises = (
        None if low_tot == 0 or elev_tot == 0 else (elev_inv * low_tot > low_inv * elev_tot)
    )
    inv_rises = _opt_bool(raw, "inventory_share_rises_with_base_fee")
    if inv_rises is not expected_rises:
        raise ValueError(f"{label}.inventory_share_rises_with_base_fee conflicts with buckets")

    above_0_6_tot = _req_nonneg_int(raw, "above_0_6_gwei_total_receipts", label)
    high_wst = _req_nonneg_int(raw, "high_base_fee_wsteth_receipts", label)
    if (
        above_0_6_tot != high_b["total_receipts"] + gte_1_5_b["total_receipts"]
        or high_wst != high_b["wsteth_two_hop_count"] + gte_1_5_b["wsteth_two_hop_count"]
    ):
        raise ValueError(f"{label} above_0_6_gwei counts conflict with buckets")
    expected_elim = None if above_0_6_tot == 0 else (high_wst == 0)
    wsteth_elim = _opt_bool(raw, "wsteth_eliminated_above_0_6_gwei")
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
        known = _req_nonneg_int(ch, "known_priority_fee_count", ch_label)
        unknown = _req_nonneg_int(ch, "unknown_priority_fee_count", ch_label)
        zero = _req_nonneg_int(ch, "zero_priority_fee_count", ch_label)
        pos = _req_nonneg_int(ch, "positive_priority_fee_count", ch_label)
        if zero + pos != known:
            raise ValueError(f"{ch_label} zero + positive conflicts with known_priority_fee_count")
        zero_bps = _opt_bps_int(ch, "zero_priority_share_bps", ch_label)
        if zero_bps != _closeout_share_bps_or_none(zero, known):
            raise ValueError(f"{ch_label}.zero_priority_share_bps conflicts with counts")
        tip_sum = _req_uint_str(ch, "priority_fee_paid_sum_wei", ch_label)
        med = _opt_int(ch, "median_priority_fee_wei", nonneg=True)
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

    inv_zero_bps = _opt_bps_int(raw, "inventory_zero_priority_share_bps", label)
    dir_zero_bps = _opt_bps_int(raw, "direct_zero_priority_share_bps", label)
    wst_zero_bps = _opt_bps_int(raw, "wsteth_zero_priority_share_bps", label)
    if (
        inv_zero_bps != bidding_channels["inventory_only"]["zero_priority_share_bps"]
        or dir_zero_bps != bidding_channels["direct_eth_reth"]["zero_priority_share_bps"]
        or wst_zero_bps != bidding_channels["wsteth_two_hop"]["zero_priority_share_bps"]
    ):
        raise ValueError(
            f"{label} zero_priority_share_bps summaries conflict with bidding_channels"
        )

    whale_tot = _req_nonneg_int(raw, "burn_size_whale_total_receipts", label)
    whale_dir = _req_nonneg_int(raw, "burn_size_whale_direct_receipts", label)
    if whale_dir > whale_tot or whale_tot > unique_receipts:
        raise ValueError(f"{label} burn_size_whale counts out of bounds")
    whale_bps = _opt_bps_int(raw, "burn_size_direct_whale_share_bps", label)
    if whale_bps != _closeout_share_bps_or_none(whale_dir, whale_tot):
        raise ValueError(f"{label}.burn_size_direct_whale_share_bps conflicts with whale counts")

    wsteth_wei_str = _req_uint_str(raw, "wsteth_reth_burned_wei", label)
    direct_wei_str = _req_uint_str(raw, "direct_reth_burned_wei", label)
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


def _build_closeout_gas_quantiles(raw: Any, label: str) -> dict[str, int | None]:
    if not isinstance(raw, dict) or set(raw) != _CLOSEOUT_GAS_QUANTILE_KEYS:
        raise ValueError(f"{label} must carry exact gas quantile keys")
    n = _req_nonneg_int(raw, "n", label)
    if n == 0:
        for q_key in _ATTRIBUTION_GAS_QUANTILE_KEYS:
            if raw[q_key] is not None:
                raise ValueError(f"{label}.{q_key} must be null when n=0")
        return {"n": 0, "min": None, "p25": None, "median": None, "p75": None, "max": None}
    g_min = _req_nonneg_int(raw, "min", label)
    g_p25 = _req_nonneg_int(raw, "p25", label)
    g_med = _req_nonneg_int(raw, "median", label)
    g_p75 = _req_nonneg_int(raw, "p75", label)
    g_max = _req_nonneg_int(raw, "max", label)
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


def _build_closeout_pbs_rust_consensus(raw: Any, label: str) -> dict[str, Any] | None:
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
        "enabled": _req_bool(raw, "enabled", label),
        "scenarios_verified": _req_nonneg_int(raw, "scenarios_verified", label),
        "all_sha256_matched": _req_bool(raw, "all_sha256_matched", label),
        "median_rust_arbiter_us": _opt_int(raw, "median_rust_arbiter_us", nonneg=True),
    }


def _build_closeout_pbs_lifecycle_calibration(raw: Any, label: str) -> dict[str, Any] | None:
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
    enabled = _req_bool(raw, "enabled", label)
    raw_sha = raw.get("model_sha256")
    model_sha256 = None if raw_sha is None else _req_sha256(raw, "model_sha256", label)
    if enabled and model_sha256 is None:
        raise ValueError(f"{label}.model_sha256 required when enabled=true")
    fast_lag = _opt_int(raw, "fast_lag_blocks", nonneg=True)
    if fast_lag is not None and fast_lag < 1:
        raise ValueError(f"{label}.fast_lag_blocks must be >= 1")
    slow_lag = _opt_int(raw, "slow_lag_blocks", nonneg=True)
    if slow_lag is not None and slow_lag < 1:
        raise ValueError(f"{label}.slow_lag_blocks must be >= 1")
    revert_share_bps = _opt_bps_int(raw, "revert_share_of_miss_bps", label)
    scenarios_calibrated = _opt_int(raw, "scenarios_calibrated", nonneg=True)
    winner_flips = _opt_int(raw, "raw_vs_calibrated_winner_flips", nonneg=True)
    return {
        "enabled": enabled,
        "model_sha256": model_sha256,
        "fast_lag_blocks": fast_lag,
        "slow_lag_blocks": slow_lag,
        "revert_share_of_miss_bps": revert_share_bps,
        "scenarios_calibrated": scenarios_calibrated,
        "raw_vs_calibrated_winner_flips": winner_flips,
    }


def _build_closeout_pbs_summary(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) not in (
        _CLOSEOUT_LEGACY_PBS_SUMMARY_KEYS,
        _CLOSEOUT_PBS_SUMMARY_KEYS,
    ):
        raise ValueError(f"{label} must carry exact pbs_drill_summary keys")
    has_wave38_fields = set(raw) == _CLOSEOUT_PBS_SUMMARY_KEYS
    if raw.get("schema") != _PBS_DRILL_SCHEMA:
        raise ValueError(f"{label}.schema must be {_PBS_DRILL_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    hardfork = _validate_clean_key(raw.get("hardfork"), f"{label}.hardfork")
    fork_block_number = _req_nonneg_int(raw, "fork_block_number", label)
    fork_block_hash = raw.get("fork_block_hash")
    if type(fork_block_hash) is not str or _HASH32_RE.fullmatch(fork_block_hash) is None:
        raise ValueError(f"{label}.fork_block_hash must be a 32-byte 0x-hex hash")
    probe_size_reth_wei = _req_uint_str(raw, "probe_size_reth_wei", label)
    all_scenarios_passed = _req_bool(raw, "all_scenarios_passed", label)
    all_invariants_passed = _req_bool(raw, "all_invariants_passed", label)
    self_bid_collisions_admitted = _req_nonneg_int(raw, "self_bid_collisions_admitted", label)
    self_bid_collisions_prevented = _req_nonneg_int(raw, "self_bid_collisions_prevented", label)
    dynamic_regime_switching_verified = _req_bool(raw, "dynamic_regime_switching_verified", label)
    both_executed = _req_bool(raw, "both_atomic_paths_executed_onchain", label)
    both_natural = _opt_bool(raw, "both_atomic_paths_selected_naturally")

    raw_exec_gas = raw.get("executed_atomic_gas_used")
    if not isinstance(raw_exec_gas, dict) or set(raw_exec_gas) != _CLOSEOUT_ATOMIC_MODE_SET:
        raise ValueError(f"{label}.executed_atomic_gas_used must carry exact atomic modes")
    executed_atomic_gas_used: dict[str, int | None] = {}
    for mode in _CLOSEOUT_ATOMIC_MODES:
        gas_val = _opt_int(raw_exec_gas, mode, nonneg=True)
        if gas_val is not None and gas_val < 1:
            raise ValueError(f"{label}.executed_atomic_gas_used.{mode} must be >= 1")
        executed_atomic_gas_used[mode] = gas_val
    expected_both = all(executed_atomic_gas_used[m] is not None for m in _CLOSEOUT_ATOMIC_MODES)
    if both_executed is not expected_both:
        raise ValueError(
            f"{label}.both_atomic_paths_executed_onchain conflicts with executed_atomic_gas_used"
        )
    rust_consensus = _build_closeout_pbs_rust_consensus(
        raw.get("rust_dual_engine_consensus"), f"{label}.rust_dual_engine_consensus"
    )
    lifecycle_calibration = _build_closeout_pbs_lifecycle_calibration(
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
        all_three_executed = _req_bool(raw, "all_three_paths_executed_onchain", label)
        executed_inv_gas = _opt_int(raw, "executed_inventory_gas_used", nonneg=True)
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


def _build_closeout_gas_comparison(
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
    executed_gas = _req_nonneg_int(raw, "executed_gas_used", label)
    if executed_gas != expected_gas:
        raise ValueError(f"{label}.executed_gas_used conflicts with pbs_drill_summary")
    raw_scenarios = raw.get("executed_scenarios")
    if not isinstance(raw_scenarios, list):
        raise ValueError(f"{label}.executed_scenarios must be a list")
    executed_scenarios = [
        _validate_clean_key(item, f"{label}.executed_scenarios[{idx}]")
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


def _build_closeout_executor_gas_benchmarks(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _CLOSEOUT_GAS_BENCHMARKS_KEYS:
        raise ValueError(f"{label} must carry exact executor_gas_benchmarks keys")
    raw_mainnet = raw.get("mainnet_gas_used_by_route_class")
    if not isinstance(raw_mainnet, dict) or set(raw_mainnet) != _CLOSEOUT_CORE_ROUTE_CLASS_SET:
        raise ValueError(
            f"{label}.mainnet_gas_used_by_route_class must carry exact 3 core route classes"
        )
    mainnet_gas: dict[str, dict[str, int | None]] = {
        rc: _build_closeout_gas_quantiles(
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
    pbs_summary = _build_closeout_pbs_summary(raw_pbs, f"{label}.pbs_drill_summary")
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
            osaka_vs_mainnet[mode] = _build_closeout_gas_comparison(
                entry,
                mode=mode,
                expected_gas=exec_gas,
                mainnet_quantiles=mainnet_gas[mainnet_rc],
                label=f"{label}.osaka_anvil_vs_mainnet.{mode}",
            )
    if expect_inventory_cmp and inv_gas is not None:
        osaka_vs_mainnet["inventory"] = _build_closeout_gas_comparison(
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


def _build_reth_campaign_closeout(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_campaign_closeout`` fail-closed."""
    label = "reth_campaign_closeout"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if any(
            raw.get(field) is not None
            for field in (
                "schema",
                "report_sha256",
                "chain_id",
                "requests_used",
                "campaign_progress",
                "empirical_regime_validation",
                "executor_gas_benchmarks",
                "safety_and_gate_status",
            )
        ):
            raise ValueError("conflicting reth_campaign_closeout availability")
        return _empty_reth_campaign_closeout()

    if raw.get("schema") != _CAMPAIGN_CLOSEOUT_SCHEMA:
        raise ValueError(f"{label}.schema must be {_CAMPAIGN_CLOSEOUT_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    chain_id = _req_nonneg_int(raw, "chain_id", label)
    if chain_id != 1:
        raise ValueError(f"{label}.chain_id must be 1")
    requests_used = _req_nonneg_int(raw, "requests_used", label)
    if requests_used != 0:
        raise ValueError(f"{label}.requests_used must be 0")

    safety_and_gate_status = _build_closeout_safety(
        raw.get("safety_and_gate_status"), f"{label}.safety_and_gate_status"
    )
    campaign_progress = _build_closeout_progress(
        raw.get("campaign_progress"), f"{label}.campaign_progress"
    )
    empirical_regime_validation = _build_closeout_empirical_regime(
        raw.get("empirical_regime_validation"),
        unique_receipts=campaign_progress["unique_receipts"],
        label=f"{label}.empirical_regime_validation",
    )
    executor_gas_benchmarks = _build_closeout_executor_gas_benchmarks(
        raw.get("executor_gas_benchmarks"), f"{label}.executor_gas_benchmarks"
    )

    return {
        "available": True,
        "schema": _CAMPAIGN_CLOSEOUT_SCHEMA,
        "report_sha256": report_sha256,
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
    return 0 if total == 0 else (count * _BPS_DENOM) // total


def _req_clean_nonempty_str(value: Any, label: str) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value


def _build_inflow_gas_model(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be an object")
    keys = set(raw)
    if keys not in (_INFLOW_GAS_MODEL_KEYS, _INFLOW_GAS_MODEL_DUAL_TIER_KEYS):
        raise ValueError(f"{label} must carry exact legacy 10-key or Wave 45 12-key gas_model keys")
    inv_gas = _req_nonneg_int(raw, "inventory_0d_gas", label)
    ekubo_gas = _req_nonneg_int(raw, "ekubo_0d_gas", label)
    wsteth_gas = _req_nonneg_int(raw, "wsteth_0d_gas", label)
    if inv_gas < 1 or ekubo_gas < 1 or wsteth_gas < 1:
        raise ValueError(f"{label} 0d gas values must be >= 1")
    mp_inc = _req_nonneg_int(raw, "minipool_gas_increment", label)
    inv_src = _req_clean_nonempty_str(
        raw.get("inventory_0d_gas_source"), f"{label}.inventory_0d_gas_source"
    )
    ekubo_src = _req_clean_nonempty_str(
        raw.get("ekubo_0d_gas_source"), f"{label}.ekubo_0d_gas_source"
    )
    wsteth_src = _req_clean_nonempty_str(
        raw.get("wsteth_0d_gas_source"), f"{label}.wsteth_0d_gas_source"
    )
    inc_src = _req_clean_nonempty_str(
        raw.get("minipool_gas_increment_source"), f"{label}.minipool_gas_increment_source"
    )
    if (
        inv_src not in _INFLOW_GAS_0D_SOURCES
        or ekubo_src not in _INFLOW_GAS_0D_SOURCES
        or wsteth_src not in _INFLOW_GAS_0D_SOURCES
        or inc_src not in _INFLOW_GAS_INC_SOURCES
    ):
        raise ValueError(f"{label} contains invalid gas source")
    elev_thresh = _req_nonneg_int(raw, "elevated_base_fee_threshold_wei", label)
    if elev_thresh != _INFLOW_ELEVATED_BASE_FEE_WEI:
        raise ValueError(
            f"{label}.elevated_base_fee_threshold_wei must be {_INFLOW_ELEVATED_BASE_FEE_WEI}"
        )
    caveat = _req_clean_nonempty_str(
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
        add_inc = _req_nonneg_int(raw, "additional_minipool_gas_increment", label)
        add_src = _req_clean_nonempty_str(
            raw.get("additional_minipool_gas_increment_source"),
            f"{label}.additional_minipool_gas_increment_source",
        )
        if add_src not in _INFLOW_GAS_INC_SOURCES:
            raise ValueError(f"{label}.additional_minipool_gas_increment_source invalid")
        out["additional_minipool_gas_increment"] = add_inc
        out["additional_minipool_gas_increment_source"] = add_src
    return out


def _build_inflow_buckets_and_dominance(
    raw_buckets: Any,
    raw_dom: Any,
    label: str,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    if not isinstance(raw_dom, dict) or set(raw_dom) != _INFLOW_DOMINANCE_KEYS:
        raise ValueError(f"{label}.inflow_dominance must carry exact keys")
    if not isinstance(raw_buckets, dict) or set(raw_buckets) != _INFLOW_BUCKET_SET:
        raise ValueError(f"{label}.inflow_buckets must carry exact 0d-4d_plus keys")

    total_receipts = _req_nonneg_int(raw_dom, "total_receipts", f"{label}.inflow_dominance")
    buckets_out: dict[str, dict[str, Any]] = {}
    counts: dict[str, int] = {}

    for b_name in _INFLOW_BUCKETS:
        b_label = f"{label}.inflow_buckets.{b_name}"
        b = raw_buckets[b_name]
        if not isinstance(b, dict) or set(b) != _INFLOW_BUCKET_KEYS:
            raise ValueError(f"{b_label} must carry exact bucket keys")
        rcount = _req_nonneg_int(b, "receipts_count", b_label)
        share_bps = _req_nonneg_int(b, "share_bps", b_label)
        if share_bps != _inflow_share_bps(rcount, total_receipts):
            raise ValueError(f"{b_label}.share_bps conflicts with receipts_count/total_receipts")
        reth_wei = _req_uint_str(b, "total_reth_burned_wei", b_label)
        eth_wei = _req_uint_str(b, "total_eth_redeemed_wei", b_label)
        prio_wei = _req_uint_str(b, "total_priority_fee_wei", b_label)
        gas_stats = _build_closeout_gas_quantiles(
            b.get("gas_used_stats"), f"{b_label}.gas_used_stats"
        )
        if gas_stats["n"] != rcount:
            raise ValueError(f"{b_label}.gas_used_stats.n conflicts with receipts_count")
        med_bf = _opt_int(b, "median_base_fee_wei", nonneg=True)
        med_pf = _opt_int(b, "median_priority_fee_wei", nonneg=True)
        tx0 = _req_nonneg_int(b, "top_of_block_tx_index_0_count", b_label)
        tx_le3 = _req_nonneg_int(b, "early_block_tx_index_le_3_count", b_label)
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

    zero_cnt = _req_nonneg_int(raw_dom, "zero_minipool_receipts", dom_label)
    zero_bps = _req_nonneg_int(raw_dom, "zero_minipool_share_bps", dom_label)
    bundled_cnt = _req_nonneg_int(raw_dom, "bundled_minipool_receipts", dom_label)
    bundled_bps = _req_nonneg_int(raw_dom, "bundled_minipool_share_bps", dom_label)
    single_cnt = _req_nonneg_int(raw_dom, "single_minipool_receipts", dom_label)
    single_bps = _req_nonneg_int(raw_dom, "single_minipool_share_bps", dom_label)
    cov01_cnt = _req_nonneg_int(raw_dom, "packed_0d_1d_coverage_receipts", dom_label)
    cov01_bps = _req_nonneg_int(raw_dom, "packed_0d_1d_coverage_bps", dom_label)
    cov012_cnt = _req_nonneg_int(raw_dom, "packed_0d_1d_2d_coverage_receipts", dom_label)
    cov012_bps = _req_nonneg_int(raw_dom, "packed_0d_1d_2d_coverage_bps", dom_label)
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


def _build_inflow_burn_clustering(
    raw: Any,
    *,
    expected_block_span: int,
    min_total_burns: int,
    label: str,
) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _INFLOW_BURN_CLUSTERING_KEYS:
        raise ValueError(f"{label} must carry exact burn_clustering keys")
    tb = _req_nonneg_int(raw, "total_burns", label)
    ub = _req_nonneg_int(raw, "unique_burn_blocks", label)
    mb = _req_nonneg_int(raw, "multi_burn_blocks", label)
    ti0 = _req_nonneg_int(raw, "tx_index_0_count", label)
    ti13 = _req_nonneg_int(raw, "tx_index_1_to_3_count", label)
    ti410 = _req_nonneg_int(raw, "tx_index_4_to_10_count", label)
    tigt10 = _req_nonneg_int(raw, "tx_index_gt_10_count", label)
    span = _req_nonneg_int(raw, "block_span", label)
    rate_bps = _req_nonneg_int(raw, "burns_per_1000_blocks_bps", label)
    if (
        tb < min_total_burns
        or span != expected_block_span
        or ub > tb
        or ub > span
        or mb > ub
        or ub + mb > tb
        or (tb > ub) != (mb > 0)
        or ti0 + ti13 + ti410 + tigt10 != tb
        or rate_bps != (tb * 1_000 * _BPS_DENOM) // span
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


def _build_inflow_counterfactual_entry(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _INFLOW_CF_ENTRY_KEYS:
        raise ValueError(f"{label} must carry exact counterfactual entry keys")
    evaluated = _req_nonneg_int(raw, "receipts_evaluated", label)
    beats = _req_nonneg_int(raw, "gas_beats_observed_count", label)
    share_bps = _req_nonneg_int(raw, "gas_beats_observed_share_bps", label)
    if beats > evaluated or share_bps != _inflow_share_bps(beats, evaluated):
        raise ValueError(f"{label} gas_beats_observed count/share inconsistent")
    med_delta = raw.get("median_gas_delta")
    if evaluated == 0:
        if med_delta is not None:
            raise ValueError(f"{label}.median_gas_delta must be null when receipts_evaluated=0")
    elif type(med_delta) is not int:
        raise ValueError(f"{label}.median_gas_delta must be a strict int")
    bf_str = _req_uint_str(raw, "total_base_fee_savings_wei", label)
    eff_str = _req_uint_str(raw, "total_effective_fee_savings_wei", label)
    elev_str = _req_uint_str(raw, "elevated_base_fee_ge_0_3_gwei_savings_wei", label)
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


def _build_inflow_counterfactual(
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
    disclaimer = _req_clean_nonempty_str(raw.get("disclaimer"), f"{label}.disclaimer")
    elev_thresh = _req_nonneg_int(raw, "elevated_base_fee_threshold_wei", label)
    if elev_thresh != _INFLOW_ELEVATED_BASE_FEE_WEI:
        raise ValueError(
            f"{label}.elevated_base_fee_threshold_wei must be {_INFLOW_ELEVATED_BASE_FEE_WEI}"
        )
    raw_rc = raw.get("route_class_evaluated_counts")
    if not isinstance(raw_rc, dict) or set(raw_rc) != _INFLOW_CF_ROUTE_CLASS_SET:
        raise ValueError(f"{label}.route_class_evaluated_counts must carry exact 3 route classes")
    rc_counts = {
        rc: _req_nonneg_int(raw_rc, rc, f"{label}.route_class_evaluated_counts")
        for rc in _INFLOW_CF_ROUTE_CLASSES
    }
    raw_by_bucket = raw.get("by_bucket")
    if not isinstance(raw_by_bucket, dict) or set(raw_by_bucket) != _INFLOW_PACKED_BUCKET_SET:
        raise ValueError(f"{label}.by_bucket must carry exact 0d/1d/2d keys")

    by_bucket_out: dict[str, dict[str, Any]] = {}
    sum_eval = sum_beats = sum_bf = sum_eff = sum_elev = 0
    for b_name in _INFLOW_PACKED_BUCKETS:
        entry = _build_inflow_counterfactual_entry(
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

    total_entry = _build_inflow_counterfactual_entry(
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


def _build_reth_inflow_backtest(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_inflow_backtest`` fail-closed."""
    label = "reth_inflow_backtest"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if any(
            raw.get(field) is not None
            for field in (
                "schema",
                "report_sha256",
                "chain_id",
                "requests_used",
                "from_block",
                "to_block",
                "block_span",
                "panel_sha256",
                "gas_model",
                "inflow_dominance",
                "inflow_buckets",
                "burn_clustering",
                "counterfactual_packed_gas_edge",
            )
        ):
            raise ValueError("conflicting reth_inflow_backtest availability")
        return _empty_reth_inflow_backtest()

    if raw.get("schema") != _INFLOW_BACKTEST_SCHEMA:
        raise ValueError(f"{label}.schema must be {_INFLOW_BACKTEST_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    chain_id = _req_nonneg_int(raw, "chain_id", label)
    if chain_id != 1:
        raise ValueError(f"{label}.chain_id must be 1")
    requests_used = _req_nonneg_int(raw, "requests_used", label)
    if requests_used != 0:
        raise ValueError(f"{label}.requests_used must be 0")
    from_block = _req_nonneg_int(raw, "from_block", label)
    to_block = _req_nonneg_int(raw, "to_block", label)
    block_span = _req_nonneg_int(raw, "block_span", label)
    if from_block > to_block or block_span != to_block - from_block + 1:
        raise ValueError(f"{label} invalid block bounds or block_span")
    panel_sha256 = _req_sha256(raw, "panel_sha256", label)

    gas_model = _build_inflow_gas_model(raw.get("gas_model"), f"{label}.gas_model")
    inflow_buckets, inflow_dominance = _build_inflow_buckets_and_dominance(
        raw.get("inflow_buckets"), raw.get("inflow_dominance"), label
    )
    burn_clustering = _build_inflow_burn_clustering(
        raw.get("burn_clustering"),
        expected_block_span=block_span,
        min_total_burns=inflow_dominance["total_receipts"],
        label=f"{label}.burn_clustering",
    )
    counterfactual = _build_inflow_counterfactual(
        raw.get("counterfactual_packed_gas_edge"),
        buckets=inflow_buckets,
        expected_cov_012=inflow_dominance["packed_0d_1d_2d_coverage_receipts"],
        label=f"{label}.counterfactual_packed_gas_edge",
    )

    return {
        "available": True,
        "schema": _INFLOW_BACKTEST_SCHEMA,
        "report_sha256": report_sha256,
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


def _build_deposit_probe_provenance(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _DEPOSIT_PROBE_PROVENANCE_KEYS:
        raise ValueError(f"{label} must carry exact provenance keys")
    chain_id = _req_nonneg_int(raw, "chain_id", label)
    if chain_id != 1:
        raise ValueError(f"{label}.chain_id must be 1")
    rpc_url = _req_clean_nonempty_str(raw.get("rpc_url_redacted"), f"{label}.rpc_url_redacted")
    if not rpc_url.startswith("https://") or any(ch.isspace() or ch in "?#@" for ch in rpc_url):
        raise ValueError(f"{label}.rpc_url_redacted must be a redacted https URL")
    if raw.get("rocket_storage_address") != _DEPOSIT_PROBE_ROCKET_STORAGE:
        raise ValueError(f"{label}.rocket_storage_address mismatch")
    dp_addr = raw.get("deposit_pool_address")
    if (
        type(dp_addr) is not str
        or _DEPOSIT_PROBE_ADDR_RE.fullmatch(dp_addr) is None
        or dp_addr == _DEPOSIT_PROBE_ZERO_ADDR
    ):
        raise ValueError(f"{label}.deposit_pool_address must be a non-zero lowercase hex address")
    if raw.get("reth_address") != _DEPOSIT_PROBE_RETH_ADDRESS:
        raise ValueError(f"{label}.reth_address mismatch")
    from_block = _req_nonneg_int(raw, "from_block", label)
    to_block = _req_nonneg_int(raw, "to_block", label)
    block_span = _req_nonneg_int(raw, "block_span", label)
    if from_block > to_block or block_span != to_block - from_block + 1:
        raise ValueError(f"{label} invalid block bounds or block_span")
    to_block_hash = raw.get("to_block_hash")
    if (
        type(to_block_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(to_block_hash) is None
        or to_block_hash == _DEPOSIT_PROBE_ZERO_HASH32
    ):
        raise ValueError(f"{label}.to_block_hash must be a non-zero lowercase 32-byte hex hash")
    to_block_ts = _req_nonneg_int(raw, "to_block_timestamp", label)
    if to_block_ts < 1:
        raise ValueError(f"{label}.to_block_timestamp must be >= 1")
    requests_used = _req_nonneg_int(raw, "requests_used", label)
    if requests_used < 1:
        raise ValueError(f"{label}.requests_used must be >= 1")
    rpc_cost = _req_nonneg_int(raw, "rpc_cost_usd_micros", label)
    if rpc_cost != 0:
        raise ValueError(f"{label}.rpc_cost_usd_micros must be 0")
    evidence_count = _req_nonneg_int(raw, "evidence_count", label)
    if not (1 <= evidence_count <= requests_used):
        raise ValueError(f"{label}.evidence_count out of bounds")
    evidence_digest = _req_sha256(raw, "evidence_digest_sha256", label)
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


def _build_deposit_probe_current_state(raw: Any, label: str) -> dict[str, str]:
    if not isinstance(raw, dict) or set(raw) != _DEPOSIT_PROBE_CURRENT_STATE_KEYS:
        raise ValueError(f"{label} must carry exact current_state keys")
    bal = _req_uint_str(raw, "deposit_pool_balance_wei", label)
    exc = _req_uint_str(raw, "deposit_pool_excess_balance_wei", label)
    coll = _req_uint_str(raw, "reth_total_collateral_wei", label)
    rate = _req_uint_str(raw, "exchange_rate_wad", label)
    burnable = _req_uint_str(raw, "max_burnable_reth_wei", label)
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


def _build_deposit_probe_summaries(
    raw_ds: Any, raw_lag: Any, label: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    ds_label = f"{label}.deposit_summary"
    lag_label = f"{label}.capture_lag_summary"
    if not isinstance(raw_ds, dict) or set(raw_ds) != _DEPOSIT_PROBE_DEPOSIT_SUMMARY_KEYS:
        raise ValueError(f"{ds_label} must carry exact keys")
    if not isinstance(raw_lag, dict) or set(raw_lag) != _DEPOSIT_PROBE_CAPTURE_LAG_KEYS:
        raise ValueError(f"{lag_label} must carry exact keys")

    total_dep = _req_nonneg_int(raw_ds, "total_deposits", ds_label)
    whale_dep = _req_nonneg_int(raw_ds, "whale_deposits_ge_threshold", ds_label)
    if whale_dep > total_dep:
        raise ValueError(f"{ds_label}.whale_deposits_ge_threshold exceeds total_deposits")
    whale_thresh_str = _req_uint_str(raw_ds, "whale_threshold_eth_wei", ds_label)
    whale_thresh = int(whale_thresh_str, 10)
    if whale_thresh < 1:
        raise ValueError(f"{ds_label}.whale_threshold_eth_wei must be >= 1")
    total_dep_eth_str = _req_uint_str(raw_ds, "total_deposit_eth_wei", ds_label)
    total_dep_eth = int(total_dep_eth_str, 10)
    med_dep_str = _opt_uint_str(raw_ds, "median_deposit_eth_wei", ds_label)
    max_dep_str = _opt_uint_str(raw_ds, "max_deposit_eth_wei", ds_label)
    total_burns = _req_nonneg_int(raw_ds, "total_burns_in_window", ds_label)
    total_burn_eth_str = _req_uint_str(raw_ds, "total_burn_eth_wei", ds_label)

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

    max_lag = _req_nonneg_int(raw_lag, "max_lag_blocks", lag_label)
    if not (_DEPOSIT_PROBE_MAX_LAG_MIN <= max_lag <= _DEPOSIT_PROBE_MAX_LAG_MAX):
        raise ValueError(
            f"{lag_label}.max_lag_blocks must be in "
            f"{_DEPOSIT_PROBE_MAX_LAG_MIN}..{_DEPOSIT_PROBE_MAX_LAG_MAX}"
        )
    paired = _req_nonneg_int(raw_lag, "paired_deposits", lag_label)
    unpaired = _req_nonneg_int(raw_lag, "unpaired_beyond_horizon", lag_label)
    h0 = _req_nonneg_int(raw_lag, "paired_same_block_h0", lag_label)
    w1 = _req_nonneg_int(raw_lag, "paired_within_1_block", lag_label)
    w5 = _req_nonneg_int(raw_lag, "paired_within_5_blocks", lag_label)
    h0_bps = _req_bps_int(raw_lag, "same_block_backrun_share_bps", lag_label)
    w1_bps = _req_bps_int(raw_lag, "within_1_block_capture_share_bps", lag_label)
    w5_bps = _req_bps_int(raw_lag, "within_5_block_capture_share_bps", lag_label)
    whale_h0 = _req_nonneg_int(raw_lag, "whale_paired_same_block_h0", lag_label)
    whale_h0_bps = _req_bps_int(raw_lag, "whale_same_block_share_bps", lag_label)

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

    lag_stats = _build_closeout_gas_quantiles(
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


def _build_reth_deposit_probe(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_deposit_probe`` fail-closed."""
    label = "reth_deposit_probe"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if any(
            raw.get(field) is not None
            for field in (
                "schema",
                "report_sha256",
                "provenance",
                "current_state",
                "deposit_summary",
                "capture_lag_summary",
            )
        ):
            raise ValueError("conflicting reth_deposit_probe availability")
        return _empty_reth_deposit_probe()

    if raw.get("schema") != _DEPOSIT_PROBE_SCHEMA:
        raise ValueError(f"{label}.schema must be {_DEPOSIT_PROBE_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    provenance = _build_deposit_probe_provenance(raw.get("provenance"), f"{label}.provenance")
    current_state = _build_deposit_probe_current_state(
        raw.get("current_state"), f"{label}.current_state"
    )
    deposit_summary, capture_lag_summary = _build_deposit_probe_summaries(
        raw.get("deposit_summary"), raw.get("capture_lag_summary"), label
    )
    return {
        "available": True,
        "schema": _DEPOSIT_PROBE_SCHEMA,
        "report_sha256": report_sha256,
        "provenance": provenance,
        "current_state": current_state,
        "deposit_summary": deposit_summary,
        "capture_lag_summary": capture_lag_summary,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _build_minipool_scan_provenance(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _MINIPOOL_SCAN_PROVENANCE_KEYS:
        raise ValueError(f"{label} must carry exact provenance keys")
    chain_id = _req_nonneg_int(raw, "chain_id", label)
    if chain_id != 1:
        raise ValueError(f"{label}.chain_id must be 1")
    rpc_url = _req_clean_nonempty_str(raw.get("rpc_url_redacted"), f"{label}.rpc_url_redacted")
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
    block_number = _req_nonneg_int(raw, "block_number", label)
    block_hash = raw.get("block_hash")
    if (
        type(block_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(block_hash) is None
        or block_hash == _DEPOSIT_PROBE_ZERO_HASH32
    ):
        raise ValueError(f"{label}.block_hash must be a non-zero lowercase 32-byte hex hash")
    block_ts = _req_nonneg_int(raw, "block_timestamp", label)
    if block_ts < 1:
        raise ValueError(f"{label}.block_timestamp must be >= 1")
    base_fee_str = _req_uint_str(raw, "base_fee_per_gas_wei", label)
    scan_mode = _req_clean_nonempty_str(raw.get("scan_mode"), f"{label}.scan_mode")
    if scan_mode not in _MINIPOOL_SCAN_MODES:
        raise ValueError(f"{label}.scan_mode must be 'latest' or 'strided'")
    sample_req = _req_nonneg_int(raw, "sample_count_requested", label)
    if not (_MINIPOOL_SCAN_SAMPLE_MIN <= sample_req <= _MINIPOOL_SCAN_SAMPLE_MAX):
        raise ValueError(
            f"{label}.sample_count_requested must be in "
            f"{_MINIPOOL_SCAN_SAMPLE_MIN}..{_MINIPOOL_SCAN_SAMPLE_MAX}"
        )
    requests_used = _req_nonneg_int(raw, "requests_used", label)
    if requests_used < 1:
        raise ValueError(f"{label}.requests_used must be >= 1")
    rpc_cost = _req_nonneg_int(raw, "rpc_cost_usd_micros", label)
    if rpc_cost != 0:
        raise ValueError(f"{label}.rpc_cost_usd_micros must be 0")
    evidence_count = _req_nonneg_int(raw, "evidence_count", label)
    if not (1 <= evidence_count <= requests_used):
        raise ValueError(f"{label}.evidence_count out of bounds")
    evidence_digest = _req_sha256(raw, "evidence_digest_sha256", label)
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


def _build_minipool_scan_network_state(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _MINIPOOL_SCAN_NETWORK_STATE_KEYS:
        raise ValueError(f"{label} must carry exact network_state keys")
    total_mp = _req_nonneg_int(raw, "total_minipools_on_chain", label)
    staking_mp = _req_nonneg_int(raw, "staking_minipools_on_chain", label)
    if staking_mp > total_mp:
        raise ValueError(f"{label}.staking_minipools_on_chain exceeds total_minipools_on_chain")
    dp_bal = _req_uint_str(raw, "deposit_pool_balance_wei", label)
    dp_exc = _req_uint_str(raw, "deposit_pool_excess_balance_wei", label)
    coll = _req_uint_str(raw, "reth_total_collateral_wei", label)
    rate = _req_uint_str(raw, "exchange_rate_wad", label)
    burnable = _req_uint_str(raw, "existing_max_burnable_reth_wei", label)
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


def _build_minipool_scan_summary_and_candidates(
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

    sampled = _req_nonneg_int(raw_ss, "minipools_sampled", ss_label)
    failures = _req_nonneg_int(raw_ss, "multicall_failures", ss_label)
    staking = _req_nonneg_int(raw_ss, "staking_sampled", ss_label)
    non_fin = _req_nonneg_int(raw_ss, "non_finalised_staking_sampled", ss_label)
    nonzero = _req_nonneg_int(raw_ss, "with_nonzero_eth_balance", ss_label)
    excl_refund = _req_nonneg_int(raw_ss, "excluded_refund_only_count", ss_label)
    excl_8eth = _req_nonneg_int(raw_ss, "excluded_above_8eth_count", ss_label)
    eligible = _req_nonneg_int(raw_ss, "eligible_rewards_only_count", ss_label)
    emp_1st = _req_nonneg_int(raw_ss, "empirical_first_minipool_gas", ss_label)
    emp_add = _req_nonneg_int(raw_ss, "empirical_additional_minipool_gas", ss_label)
    above_be = _req_nonneg_int(raw_ss, "candidates_above_1st_mp_gas_breakeven_100bps", ss_label)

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

    tot_dist_s = _req_uint_str(raw_ss, "total_distributable_eth_wei", ss_label)
    tot_proto_s = _req_uint_str(raw_ss, "total_protocol_share_eth_wei", ss_label)
    top_1_s = _req_uint_str(raw_ss, "top_1_protocol_share_eth_wei", ss_label)
    top_2_s = _req_uint_str(raw_ss, "top_2_protocol_share_eth_wei", ss_label)
    top_8_s = _req_uint_str(raw_ss, "top_8_protocol_share_eth_wei", ss_label)
    top_8_reth_s = _req_uint_str(raw_ss, "top_8_max_additional_burnable_reth_wei", ss_label)
    min_share_s = _req_uint_str(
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
        idx = _req_nonneg_int(row, "index", row_label)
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
        eth_s = _req_uint_str(row, "eth_balance_wei", row_label)
        ref_s = _req_uint_str(row, "node_refund_balance_wei", row_label)
        dist_s = _req_uint_str(row, "distributable_balance_wei", row_label)
        proto_s = _req_uint_str(row, "protocol_share_eth_wei", row_label)
        ndep_s = _req_uint_str(row, "node_deposit_wei", row_label)
        udep_s = _req_uint_str(row, "user_deposit_wei", row_label)
        fee_s = _req_uint_str(row, "node_fee_wad", row_label)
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


def _build_reth_minipool_scan(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_minipool_scan`` fail-closed."""
    label = "reth_minipool_scan"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if any(
            raw.get(field) is not None
            for field in (
                "schema",
                "report_sha256",
                "provenance",
                "network_state",
                "scan_summary",
                "top_candidates",
            )
        ):
            raise ValueError("conflicting reth_minipool_scan availability")
        return _empty_reth_minipool_scan()

    if raw.get("schema") != _MINIPOOL_SCAN_SCHEMA:
        raise ValueError(f"{label}.schema must be {_MINIPOOL_SCAN_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    provenance = _build_minipool_scan_provenance(raw.get("provenance"), f"{label}.provenance")
    network_state = _build_minipool_scan_network_state(
        raw.get("network_state"), f"{label}.network_state"
    )
    scan_summary, top_candidates = _build_minipool_scan_summary_and_candidates(
        raw.get("scan_summary"),
        raw.get("top_candidates"),
        sample_count_requested=provenance["sample_count_requested"],
        total_minipools_on_chain=network_state["total_minipools_on_chain"],
        base_fee_wei=int(provenance["base_fee_per_gas_wei"], 10),
        exchange_rate_wad=int(network_state["exchange_rate_wad"], 10),
        label=label,
    )
    return {
        "available": True,
        "schema": _MINIPOOL_SCAN_SCHEMA,
        "report_sha256": report_sha256,
        "provenance": provenance,
        "network_state": network_state,
        "scan_summary": scan_summary,
        "top_candidates": top_candidates,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _build_eip4895_probe_provenance(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _EIP4895_PROBE_PROVENANCE_KEYS:
        raise ValueError(f"{label} must carry exact provenance keys")
    chain_id = _req_nonneg_int(raw, "chain_id", label)
    if chain_id != 1:
        raise ValueError(f"{label}.chain_id must be 1")
    rpc_url = _req_clean_nonempty_str(raw.get("rpc_url_redacted"), f"{label}.rpc_url_redacted")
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
    from_block = _req_nonneg_int(raw, "from_block", label)
    to_block = _req_nonneg_int(raw, "to_block", label)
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
    to_ts = _req_nonneg_int(raw, "to_block_timestamp", label)
    if to_ts < 1:
        raise ValueError(f"{label}.to_block_timestamp must be >= 1")
    block_count = _req_nonneg_int(raw, "block_count", label)
    if (
        not (_EIP4895_PROBE_BLOCK_COUNT_MIN <= block_count <= _EIP4895_PROBE_BLOCK_COUNT_MAX)
        or block_count != to_block - from_block + 1
    ):
        raise ValueError(f"{label}.block_count invalid or conflicts with from_block..to_block")
    requests_used = _req_nonneg_int(raw, "requests_used", label)
    if requests_used < 1:
        raise ValueError(f"{label}.requests_used must be >= 1")
    rpc_cost = _req_nonneg_int(raw, "rpc_cost_usd_micros", label)
    if rpc_cost != 0:
        raise ValueError(f"{label}.rpc_cost_usd_micros must be 0")
    evidence_count = _req_nonneg_int(raw, "evidence_count", label)
    if evidence_count != requests_used:
        raise ValueError(f"{label}.evidence_count must equal requests_used")
    evidence_digest = _req_sha256(raw, "evidence_digest_sha256", label)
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


def _build_eip4895_probe_summaries(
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

    total_w = _req_nonneg_int(raw_ws, "total_eip4895_withdrawals", ws_label)
    uniq_addr = _req_nonneg_int(raw_ws, "unique_withdrawal_addresses", ws_label)
    rp_w = _req_nonneg_int(raw_ws, "rp_minipool_withdrawals", ws_label)
    rp_uniq = _req_nonneg_int(raw_ws, "rp_unique_minipools_hit", ws_label)
    rp_sweeps = _req_nonneg_int(raw_ws, "rp_rewards_sweep_count", ws_label)
    rp_exits = _req_nonneg_int(raw_ws, "rp_full_exit_ge_8eth_count", ws_label)
    rp_share_bps = _req_bps_int(raw_ws, "rp_withdrawal_share_bps", ws_label)
    tot_rp_wei_s = _req_uint_str(raw_ws, "total_rp_withdrawal_eth_wei", ws_label)
    sweep_wei_s = _req_uint_str(raw_ws, "rp_rewards_sweep_eth_wei", ws_label)
    med_sweep_s = _opt_uint_str(raw_ws, "median_rp_rewards_sweep_eth_wei", ws_label)
    max_sweep_s = _req_uint_str(raw_ws, "max_rp_rewards_sweep_eth_wei", ws_label)
    dep_logs = _req_nonneg_int(raw_ws, "total_ether_deposited_logs", ws_label)
    burn_logs = _req_nonneg_int(raw_ws, "total_tokens_burned_logs", ws_label)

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

    b0 = _req_nonneg_int(raw_co, "blocks_with_0_rp_sweeps", co_label)
    b1 = _req_nonneg_int(raw_co, "blocks_with_1_rp_sweep", co_label)
    b2 = _req_nonneg_int(raw_co, "blocks_with_2_rp_sweeps", co_label)
    b3 = _req_nonneg_int(raw_co, "blocks_with_3_rp_sweeps", co_label)
    b4 = _req_nonneg_int(raw_co, "blocks_with_4plus_rp_sweeps", co_label)
    max_in_blk = _req_nonneg_int(raw_co, "max_rp_sweeps_in_single_block", co_label)
    multi_ge_2 = _req_nonneg_int(raw_co, "multi_sweep_blocks_ge_2", co_label)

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

    max_lag = _req_nonneg_int(raw_lag, "max_lag_blocks", lag_label)
    if not (_EIP4895_PROBE_MAX_LAG_MIN <= max_lag <= _EIP4895_PROBE_MAX_LAG_MAX):
        raise ValueError(
            f"{lag_label}.max_lag_blocks must be in "
            f"{_EIP4895_PROBE_MAX_LAG_MIN}..{_EIP4895_PROBE_MAX_LAG_MAX}"
        )
    paired = _req_nonneg_int(raw_lag, "paired_rewards_sweeps", lag_label)
    unpaired = _req_nonneg_int(raw_lag, "unpaired_rewards_sweeps", lag_label)
    same_tx_burn = _req_nonneg_int(raw_lag, "same_tx_burn_paired_count", lag_label)
    h0 = _req_nonneg_int(raw_lag, "paired_same_block_h0", lag_label)
    w1 = _req_nonneg_int(raw_lag, "paired_within_1_block", lag_label)
    w5 = _req_nonneg_int(raw_lag, "paired_within_5_blocks", lag_label)
    h0_bps = _req_bps_int(raw_lag, "same_block_capture_share_bps", lag_label)
    w1_bps = _req_bps_int(raw_lag, "within_1_block_capture_share_bps", lag_label)
    w5_bps = _req_bps_int(raw_lag, "within_5_block_capture_share_bps", lag_label)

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

    lag_stats = _build_closeout_gas_quantiles(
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


def _build_reth_eip4895_probe(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_eip4895_probe`` fail-closed."""
    label = "reth_eip4895_probe"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if any(
            raw.get(field) is not None
            for field in (
                "schema",
                "report_sha256",
                "provenance",
                "withdrawal_summary",
                "cooccurrence_summary",
                "capture_lag_summary",
            )
        ):
            raise ValueError("conflicting reth_eip4895_probe availability")
        return _empty_reth_eip4895_probe()

    if raw.get("schema") != _EIP4895_PROBE_SCHEMA:
        raise ValueError(f"{label}.schema must be {_EIP4895_PROBE_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    provenance = _build_eip4895_probe_provenance(raw.get("provenance"), f"{label}.provenance")
    withdrawal_summary, cooccurrence_summary, capture_lag_summary = _build_eip4895_probe_summaries(
        raw.get("withdrawal_summary"),
        raw.get("cooccurrence_summary"),
        raw.get("capture_lag_summary"),
        block_count=provenance["block_count"],
        label=label,
    )
    return {
        "available": True,
        "schema": _EIP4895_PROBE_SCHEMA,
        "report_sha256": report_sha256,
        "provenance": provenance,
        "withdrawal_summary": withdrawal_summary,
        "cooccurrence_summary": cooccurrence_summary,
        "capture_lag_summary": capture_lag_summary,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _build_inflow_taxonomy_provenance(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _INFLOW_TAXONOMY_PROVENANCE_KEYS:
        raise ValueError(f"{label} must carry exact provenance keys")
    chain_id = _req_nonneg_int(raw, "chain_id", label)
    if chain_id != 1:
        raise ValueError(f"{label}.chain_id must be 1")
    rpc_url = _req_clean_nonempty_str(raw.get("rpc_url_redacted"), f"{label}.rpc_url_redacted")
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
    from_block = _req_nonneg_int(raw, "from_block", label)
    to_block = _req_nonneg_int(raw, "to_block", label)
    if from_block > to_block:
        raise ValueError(f"{label}.from_block exceeds to_block")
    to_hash = raw.get("to_block_hash")
    if (
        type(to_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(to_hash) is None
        or to_hash == _DEPOSIT_PROBE_ZERO_HASH32
    ):
        raise ValueError(f"{label}.to_block_hash must be a non-zero lowercase 32-byte hex hash")
    to_ts = _req_nonneg_int(raw, "to_block_timestamp", label)
    if to_ts < 1:
        raise ValueError(f"{label}.to_block_timestamp must be >= 1")
    block_span = _req_nonneg_int(raw, "block_span", label)
    if (
        not (_INFLOW_TAXONOMY_BLOCK_SPAN_MIN <= block_span <= _INFLOW_TAXONOMY_BLOCK_SPAN_MAX)
        or block_span != to_block - from_block + 1
    ):
        raise ValueError(f"{label}.block_span invalid or conflicts with from_block..to_block")
    requests_used = _req_nonneg_int(raw, "requests_used", label)
    if requests_used < 1:
        raise ValueError(f"{label}.requests_used must be >= 1")
    rpc_cost = _req_nonneg_int(raw, "rpc_cost_usd_micros", label)
    if rpc_cost != 0:
        raise ValueError(f"{label}.rpc_cost_usd_micros must be 0")
    evidence_count = _req_nonneg_int(raw, "evidence_count", label)
    if evidence_count != requests_used:
        raise ValueError(f"{label}.evidence_count must equal requests_used")
    evidence_digest = _req_sha256(raw, "evidence_digest_sha256", label)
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


def _build_inflow_taxonomy_body(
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

    total_events = _req_nonneg_int(raw_summary, "total_ether_deposited_events", s_label)
    total_unique = _req_nonneg_int(raw_summary, "total_unique_senders", s_label)
    total_dep_wei_s = _req_uint_str(raw_summary, "total_deposited_eth_wei", s_label)
    total_burn_events = _req_nonneg_int(raw_summary, "total_tokens_burned_events", s_label)
    total_burn_wei_s = _req_uint_str(raw_summary, "total_burned_eth_wei", s_label)
    same_tx_events = _req_nonneg_int(raw_summary, "same_tx_burn_bundled_events", s_label)
    same_tx_bps = _req_bps_int(raw_summary, "same_tx_burn_bundled_share_bps", s_label)
    same_blk_events = _req_nonneg_int(raw_summary, "same_block_burn_events", s_label)
    same_blk_bps = _req_bps_int(raw_summary, "same_block_burn_share_bps", s_label)
    noarg_events = _req_nonneg_int(raw_summary, "distribute_noarg_events", s_label)
    noarg_ev_bps = _req_bps_int(raw_summary, "distribute_noarg_event_share_bps", s_label)
    noarg_wei_s = _req_uint_str(raw_summary, "distribute_noarg_eth_wei", s_label)
    noarg_eth_bps = _req_bps_int(raw_summary, "distribute_noarg_eth_share_bps", s_label)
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
        ev_cnt = _req_nonneg_int(row, "events_count", r_label)
        u_cnt = _req_nonneg_int(row, "unique_senders", r_label)
        ev_bps = _req_bps_int(row, "event_share_bps", r_label)
        eth_s = _req_uint_str(row, "total_eth_wei", r_label)
        eth_bps = _req_bps_int(row, "eth_share_bps", r_label)
        tx_cnt = _req_nonneg_int(row, "same_tx_burn_bundled_count", r_label)
        tx_bps = _req_bps_int(row, "same_tx_burn_share_bps", r_label)
        blk_cnt = _req_nonneg_int(row, "same_block_burn_count", r_label)
        max_s = _req_uint_str(row, "max_event_eth_wei", r_label)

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
        ev_cnt = _req_nonneg_int(row, "events_count", r_label)
        eth_s = _req_uint_str(row, "total_eth_wei", r_label)
        tx_cnt = _req_nonneg_int(row, "same_tx_burn_bundled_count", r_label)
        max_s = _req_uint_str(row, "max_event_eth_wei", r_label)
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


def _build_reth_inflow_taxonomy(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_inflow_taxonomy`` fail-closed."""
    label = "reth_inflow_taxonomy"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if any(
            raw.get(field) is not None
            for field in (
                "schema",
                "report_sha256",
                "provenance",
                "summary",
                "by_source_class",
                "top_senders",
            )
        ):
            raise ValueError("conflicting reth_inflow_taxonomy availability")
        return _empty_reth_inflow_taxonomy()

    if raw.get("schema") != _INFLOW_TAXONOMY_SCHEMA:
        raise ValueError(f"{label}.schema must be {_INFLOW_TAXONOMY_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    provenance = _build_inflow_taxonomy_provenance(raw.get("provenance"), f"{label}.provenance")
    summary, by_source_class, top_senders = _build_inflow_taxonomy_body(
        raw.get("summary"),
        raw.get("by_source_class"),
        raw.get("top_senders"),
        deposit_pool_address=provenance["deposit_pool_address"],
        smoothing_pool_address=provenance["smoothing_pool_address"],
        label=label,
    )
    return {
        "available": True,
        "schema": _INFLOW_TAXONOMY_SCHEMA,
        "report_sha256": report_sha256,
        "provenance": provenance,
        "summary": summary,
        "by_source_class": by_source_class,
        "top_senders": top_senders,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _build_saturn_scan_provenance(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _SATURN_SCAN_PROVENANCE_KEYS:
        raise ValueError(f"{label} must carry exact provenance keys")
    chain_id = _req_nonneg_int(raw, "chain_id", label)
    if chain_id != 1:
        raise ValueError(f"{label}.chain_id must be 1")
    rpc_url = _req_clean_nonempty_str(raw.get("rpc_url_redacted"), f"{label}.rpc_url_redacted")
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
    block_number = _req_nonneg_int(raw, "block_number", label)
    block_hash = raw.get("block_hash")
    if (
        type(block_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(block_hash) is None
        or block_hash == _DEPOSIT_PROBE_ZERO_HASH32
    ):
        raise ValueError(f"{label}.block_hash must be a non-zero lowercase 32-byte hex hash")
    block_ts = _req_nonneg_int(raw, "block_timestamp", label)
    if block_ts < 1:
        raise ValueError(f"{label}.block_timestamp must be >= 1")
    base_fee_s = _req_uint_str(raw, "base_fee_per_gas_wei", label)
    scan_mode = raw.get("scan_mode")
    if type(scan_mode) is not str or scan_mode not in _SATURN_SCAN_MODES:
        raise ValueError(f"{label}.scan_mode must be one of {sorted(_SATURN_SCAN_MODES)}")
    skip_nd = raw.get("skip_node_distributors")
    if type(skip_nd) is not bool:
        raise ValueError(f"{label}.skip_node_distributors must be a strict bool")
    mp_gas = _req_nonneg_int(raw, "megapool_gas_cost", label)
    nd_gas = _req_nonneg_int(raw, "node_distributor_gas_cost", label)
    if not (_SATURN_SCAN_MIN_GAS_COST <= mp_gas <= _SATURN_SCAN_MAX_GAS_COST):
        raise ValueError(f"{label}.megapool_gas_cost out of range")
    if not (_SATURN_SCAN_MIN_GAS_COST <= nd_gas <= _SATURN_SCAN_MAX_GAS_COST):
        raise ValueError(f"{label}.node_distributor_gas_cost out of range")
    requests_used = _req_nonneg_int(raw, "requests_used", label)
    if requests_used < 1:
        raise ValueError(f"{label}.requests_used must be >= 1")
    rpc_cost = _req_nonneg_int(raw, "rpc_cost_usd_micros", label)
    if rpc_cost != 0:
        raise ValueError(f"{label}.rpc_cost_usd_micros must be 0")
    evidence_count = _req_nonneg_int(raw, "evidence_count", label)
    if evidence_count != requests_used:
        raise ValueError(f"{label}.evidence_count must equal requests_used")
    evidence_digest = _req_sha256(raw, "evidence_digest_sha256", label)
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


def _build_saturn_scan_protocol_state(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _SATURN_SCAN_PROTOCOL_STATE_KEYS:
        raise ValueError(f"{label} must carry exact protocol_state keys")
    coll_s = _req_uint_str(raw, "reth_total_collateral_wei", label)
    rate_s = _req_uint_str(raw, "reth_exchange_rate_wad", label)
    if int(rate_s, 10) < 1:
        raise ValueError(f"{label}.reth_exchange_rate_wad must be positive")
    dp_bal_s = _req_uint_str(raw, "deposit_pool_balance_wei", label)
    dp_exc_s = _req_uint_str(raw, "deposit_pool_excess_wei", label)
    total_nodes = _req_nonneg_int(raw, "total_nodes_onchain", label)
    nodes_scanned = _req_nonneg_int(raw, "nodes_scanned", label)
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


def _build_saturn_scan_body(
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

    mp_dep = _req_nonneg_int(raw_summary, "megapools_deployed", s_label)
    mp_val = _req_nonneg_int(raw_summary, "megapools_active_validators_total", s_label)
    mp_bal = _req_nonneg_int(raw_summary, "megapools_with_balance", s_label)
    mp_ref = _req_nonneg_int(raw_summary, "megapools_refund_only", s_label)
    mp_dist_cnt = _req_nonneg_int(raw_summary, "megapools_distributable", s_label)
    mp_dist_s = _req_uint_str(raw_summary, "megapool_distributable_eth_wei", s_label)
    mp_proto_s = _req_uint_str(raw_summary, "megapool_protocol_share_eth_wei", s_label)
    mp_lock_cnt = _req_nonneg_int(raw_summary, "megapools_exit_locked", s_label)
    mp_lock_dist_s = _req_uint_str(
        raw_summary, "megapool_exit_locked_distributable_eth_wei", s_label
    )
    mp_lock_proto_s = _req_uint_str(
        raw_summary, "megapool_exit_locked_protocol_share_eth_wei", s_label
    )
    mp_ref_s = _req_uint_str(raw_summary, "megapool_refund_balance_eth_wei", s_label)
    nd_init = _req_nonneg_int(raw_summary, "node_distributors_initialised", s_label)
    nd_bal = _req_nonneg_int(raw_summary, "node_distributors_with_balance", s_label)
    nd_dist_cnt = _req_nonneg_int(raw_summary, "node_distributors_distributable", s_label)
    nd_dist_s = _req_uint_str(raw_summary, "node_distributor_distributable_eth_wei", s_label)
    nd_proto_s = _req_uint_str(raw_summary, "node_distributor_protocol_share_eth_wei", s_label)
    tot_cands = _req_nonneg_int(raw_summary, "total_distributable_candidates", s_label)
    tot_proto_s = _req_uint_str(raw_summary, "total_protocol_share_eth_wei", s_label)
    be_cnt = _req_nonneg_int(raw_summary, "candidates_exceeding_100bps_breakeven", s_label)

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

        eth_s = _req_uint_str(row, "eth_balance_wei", r_label)
        dist_s = _req_uint_str(row, "distributable_balance_wei", r_label)
        proto_s = _req_uint_str(row, "protocol_share_eth_wei", r_label)
        ref_s = _req_uint_str(row, "refund_value_wei", r_label)
        active_val = _req_nonneg_int(row, "active_validator_count", r_label)
        exiting_val = _req_nonneg_int(row, "exiting_validator_count", r_label)
        debt_s = _req_uint_str(row, "debt_wei", r_label)
        gas_cost = _req_nonneg_int(row, "gas_cost", r_label)
        be_s = _req_uint_str(row, "breakeven_base_fee_wei", r_label)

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

        eth_s = _req_uint_str(row, "eth_balance_wei", r_label)
        dist_s = _req_uint_str(row, "distributable_balance_wei", r_label)
        proto_s = _req_uint_str(row, "protocol_share_eth_wei", r_label)
        ref_s = _req_uint_str(row, "refund_value_wei", r_label)
        active_val = _req_nonneg_int(row, "active_validator_count", r_label)
        exiting_val = _req_nonneg_int(row, "exiting_validator_count", r_label)
        debt_s = _req_uint_str(row, "debt_wei", r_label)
        gas_cost = _req_nonneg_int(row, "gas_cost", r_label)
        be_s = _req_uint_str(row, "breakeven_base_fee_wei", r_label)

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


def _build_reth_saturn_scan(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_saturn_scan`` fail-closed."""
    label = "reth_saturn_scan"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if any(
            raw.get(field) is not None
            for field in (
                "schema",
                "report_sha256",
                "provenance",
                "protocol_state",
                "summary",
                "candidates",
                "exit_locked_megapools",
            )
        ):
            raise ValueError("conflicting reth_saturn_scan availability")
        return _empty_reth_saturn_scan()

    if raw.get("schema") != _SATURN_SCAN_SCHEMA:
        raise ValueError(f"{label}.schema must be {_SATURN_SCAN_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    provenance = _build_saturn_scan_provenance(raw.get("provenance"), f"{label}.provenance")
    protocol_state = _build_saturn_scan_protocol_state(
        raw.get("protocol_state"), f"{label}.protocol_state"
    )
    summary, candidates, exit_locked_megapools = _build_saturn_scan_body(
        raw.get("summary"),
        raw.get("candidates"),
        raw.get("exit_locked_megapools"),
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
        "report_sha256": report_sha256,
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


def _build_whale_exit_split_provenance(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _WHALE_EXIT_SPLIT_PROVENANCE_KEYS:
        raise ValueError(f"{label} must carry exact provenance keys")
    if _req_nonneg_int(raw, "chain_id", label) != 1:
        raise ValueError(f"{label}.chain_id must be 1")
    cl_blk = _req_nonneg_int(raw, "cl_probe_block_number", label)
    cl_hash = raw.get("cl_probe_block_hash")
    if (
        type(cl_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(cl_hash) is None
        or cl_hash == _DEPOSIT_PROBE_ZERO_HASH32
    ):
        raise ValueError(f"{label}.cl_probe_block_hash must be non-zero lowercase 32-byte hex")
    cl_sha = _req_sha256(raw, "cl_probe_report_sha256", label)
    rate_s = _req_uint_str(raw, "effective_exchange_rate_wad", label)
    if int(rate_s, 10) < 1:
        raise ValueError(f"{label}.effective_exchange_rate_wad must be positive")
    exit_mode = raw.get("exit_input_mode")
    if type(exit_mode) is not str or exit_mode not in _WHALE_EXIT_SPLIT_EXIT_MODES:
        raise ValueError(f"{label}.exit_input_mode invalid")
    tax_sha = _opt_sha256(raw, "inflow_taxonomy_report_sha256")
    if (exit_mode == "inflow_taxonomy_probe") != (tax_sha is not None):
        raise ValueError(f"{label}.inflow_taxonomy_report_sha256 conflicts with exit_input_mode")
    wsteth_sha = _opt_sha256(raw, "wsteth_source_sha256")
    pbs_sha = _opt_sha256(raw, "pbs_drill_report_sha256")
    if _req_nonneg_int(raw, "rpc_cost_usd_micros", label) != 0:
        raise ValueError(f"{label}.rpc_cost_usd_micros must be 0")
    return {
        "chain_id": 1,
        "cl_probe_block_number": cl_blk,
        "cl_probe_block_hash": cl_hash,
        "cl_probe_report_sha256": cl_sha,
        "effective_exchange_rate_wad": rate_s,
        "exit_input_mode": exit_mode,
        "inflow_taxonomy_report_sha256": tax_sha,
        "wsteth_source_sha256": wsteth_sha,
        "pbs_drill_report_sha256": pbs_sha,
        "rpc_cost_usd_micros": 0,
    }


def _build_reth_whale_exit_split(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_whale_exit_split`` fail-closed."""
    label = "reth_whale_exit_split"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if any(
            raw.get(field) is not None
            for field in (
                "schema",
                "report_sha256",
                "provenance",
                "summary",
                "dominant_strategy_by_base_fee",
            )
        ):
            raise ValueError("conflicting reth_whale_exit_split availability")
        return _empty_reth_whale_exit_split()

    if raw.get("schema") != _WHALE_EXIT_SPLIT_SCHEMA:
        raise ValueError(f"{label}.schema must be {_WHALE_EXIT_SPLIT_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    prov = _build_whale_exit_split_provenance(raw.get("provenance"), f"{label}.provenance")

    raw_s = raw.get("summary")
    raw_dom = raw.get("dominant_strategy_by_base_fee")
    s_label = f"{label}.summary"
    d_label = f"{label}.dominant_strategy_by_base_fee"
    if not isinstance(raw_s, dict) or set(raw_s) != _WHALE_EXIT_SPLIT_SUMMARY_KEYS:
        raise ValueError(f"{s_label} must carry exact summary keys")
    if not isinstance(raw_dom, list) or not raw_dom:
        raise ValueError(f"{d_label} must be a non-empty list")

    events_modeled = _req_nonneg_int(raw_s, "events_modeled", s_label)
    if not (1 <= events_modeled <= _WHALE_EXIT_SPLIT_MAX_EVENTS):
        raise ValueError(f"{s_label}.events_modeled out of range")
    tot_eth_s = _req_uint_str(raw_s, "total_eth_collateral_modeled_wei", s_label)
    tot_burn_s = _req_uint_str(raw_s, "total_max_burnable_reth_wei", s_label)
    tot_eth = int(tot_eth_s, 10)
    tot_burn = int(tot_burn_s, 10)
    rate_wad = int(prov["effective_exchange_rate_wad"], 10)
    max_burn_upper = (tot_eth * _DEPOSIT_PROBE_WAD) // rate_wad
    if (
        tot_eth < 1
        or tot_burn < 1
        or not (max(1, max_burn_upper - events_modeled) <= tot_burn <= max_burn_upper)
    ):
        raise ValueError(
            f"{s_label}.total_max_burnable_reth_wei conflicts with ETH collateral/rate"
        )

    split_beats = _req_nonneg_int(raw_s, "multivenue_split_beats_single_cells", s_label)
    tot_cells = _req_nonneg_int(raw_s, "total_regime_cells", s_label)
    inv_dom = _req_nonneg_int(raw_s, "inventory_dominates_cells", s_label)
    hyb_beats_inv = _req_nonneg_int(raw_s, "hybrid_beats_inventory_only_cells", s_label)
    hyb_wins = _req_nonneg_int(raw_s, "hybrid_beats_all_single_tx_cells", s_label)
    opt_cap_s = _req_uint_str(raw_s, "optimal_winner_inventory_cap_reth_wei", s_label)
    opt_net_s = _req_uint_str(raw_s, "optimal_winner_aggregate_net_profit_wei", s_label)
    max_sp_s = _req_uint_str(raw_s, "max_multivenue_split_gain_vs_single_wei", s_label)
    max_hy_s = _req_signed_int_str(raw_s, "max_hybrid_gain_vs_inventory_only_wei", s_label)
    avg_util = _req_bps_int(raw_s, "average_optimal_burn_utilization_bps", s_label)
    wsteth_en = _req_bool(raw_s, "wsteth_two_hop_enabled", s_label)

    if wsteth_en is not (prov["wsteth_source_sha256"] is not None):
        raise ValueError(f"{s_label}.wsteth_two_hop_enabled conflicts with provenance")
    if (
        tot_cells < len(raw_dom)
        or (tot_cells % len(raw_dom)) != 0
        or split_beats > tot_cells
        or inv_dom > tot_cells
        or hyb_beats_inv > tot_cells
        or hyb_wins > tot_cells
        or inv_dom + hyb_wins > tot_cells
    ):
        raise ValueError(f"{s_label} regime cell counts inconsistent")

    dom_out: list[dict[str, Any]] = []
    prev_fee: int | None = None
    obs_max_sp: int | None = None
    obs_max_hy: int | None = None
    for idx, row in enumerate(raw_dom):
        rlabel = f"{d_label}[{idx}]"
        if not isinstance(row, dict) or set(row) != _WHALE_EXIT_SPLIT_DOM_ROW_KEYS:
            raise ValueError(f"{rlabel} must carry exact dominant strategy keys")
        fee_s = _req_uint_str(row, "base_fee_wei", rlabel)
        fee_v = int(fee_s, 10)
        if prev_fee is not None and fee_v <= prev_fee:
            raise ValueError(f"{rlabel}.base_fee_wei must be strictly ascending")
        prev_fee = fee_v
        dom_strat = row.get("dominant_strategy")
        if type(dom_strat) is not str or dom_strat not in _WHALE_EXIT_SPLIT_WINNER_STRATEGIES:
            raise ValueError(f"{rlabel}.dominant_strategy invalid")
        if not wsteth_en and dom_strat == "wsteth_two_hop_atomic":
            raise ValueError(f"{rlabel}.dominant_strategy uses disabled wsteth_two_hop_atomic")
        best_cap_s = _req_uint_str(row, "best_cell_inventory_cap_reth_wei", rlabel)
        best_net_s = _req_uint_str(row, "best_cell_total_net_profit_wei", rlabel)
        row_sp_s = _req_uint_str(row, "max_multivenue_split_gain_vs_single_wei", rlabel)
        row_hy_s = _req_signed_int_str(row, "max_hybrid_gain_vs_inventory_only_wei", rlabel)
        row_sp = int(row_sp_s, 10)
        row_hy = int(row_hy_s, 10)
        obs_max_sp = row_sp if obs_max_sp is None else max(obs_max_sp, row_sp)
        obs_max_hy = row_hy if obs_max_hy is None else max(obs_max_hy, row_hy)
        dom_out.append(
            {
                "base_fee_wei": fee_s,
                "dominant_strategy": dom_strat,
                "best_cell_inventory_cap_reth_wei": best_cap_s,
                "best_cell_total_net_profit_wei": best_net_s,
                "max_multivenue_split_gain_vs_single_wei": row_sp_s,
                "max_hybrid_gain_vs_inventory_only_wei": row_hy_s,
            }
        )

    max_sp = int(max_sp_s, 10)
    max_hy = int(max_hy_s, 10)
    if max_sp != obs_max_sp or max_hy != obs_max_hy:
        raise ValueError(f"{s_label} max split/hybrid gains conflict with base_fee rows")
    if (split_beats > 0) != (max_sp > 0):
        raise ValueError(f"{s_label}.multivenue_split_beats_single_cells conflicts with max gain")
    if (hyb_beats_inv > 0) != (max_hy > 0):
        raise ValueError(f"{s_label}.hybrid_beats_inventory_only_cells conflicts with max gain")

    return {
        "available": True,
        "schema": _WHALE_EXIT_SPLIT_SCHEMA,
        "report_sha256": report_sha256,
        "provenance": prov,
        "summary": {
            "events_modeled": events_modeled,
            "total_eth_collateral_modeled_wei": tot_eth_s,
            "total_max_burnable_reth_wei": tot_burn_s,
            "multivenue_split_beats_single_cells": split_beats,
            "total_regime_cells": tot_cells,
            "inventory_dominates_cells": inv_dom,
            "hybrid_beats_inventory_only_cells": hyb_beats_inv,
            "hybrid_beats_all_single_tx_cells": hyb_wins,
            "optimal_winner_inventory_cap_reth_wei": opt_cap_s,
            "optimal_winner_aggregate_net_profit_wei": opt_net_s,
            "max_multivenue_split_gain_vs_single_wei": max_sp_s,
            "max_hybrid_gain_vs_inventory_only_wei": max_hy_s,
            "average_optimal_burn_utilization_bps": avg_util,
            "wsteth_two_hop_enabled": wsteth_en,
        },
        "dominant_strategy_by_base_fee": dom_out,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _build_saturn_exit_unlocks_provenance(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _SATURN_EXIT_UNLOCKS_PROVENANCE_KEYS:
        raise ValueError(f"{label} must carry exact provenance keys")
    if _req_nonneg_int(raw, "chain_id", label) != 1:
        raise ValueError(f"{label}.chain_id must be 1")
    rpc_url = _req_clean_nonempty_str(raw.get("rpc_url_redacted"), f"{label}.rpc_url_redacted")
    if not rpc_url.startswith("https://") or any(ch.isspace() or ch in "?#@" for ch in rpc_url):
        raise ValueError(f"{label}.rpc_url_redacted must be a redacted https URL")
    if raw.get("reth_address") != _DEPOSIT_PROBE_RETH_ADDRESS:
        raise ValueError(f"{label}.reth_address mismatch")
    if raw.get("multicall3_address") != _MINIPOOL_SCAN_MULTICALL3:
        raise ValueError(f"{label}.multicall3_address mismatch")

    block_number = _req_nonneg_int(raw, "block_number", label)
    block_hash = raw.get("block_hash")
    if (
        type(block_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(block_hash) is None
        or block_hash == _DEPOSIT_PROBE_ZERO_HASH32
    ):
        raise ValueError(f"{label}.block_hash must be non-zero 32-byte lowercase hex")
    block_ts = _req_nonneg_int(raw, "block_timestamp", label)
    if block_ts < 1:
        raise ValueError(f"{label}.block_timestamp must be >= 1")
    base_fee_str = _req_uint_str(raw, "base_fee_per_gas_wei", label)

    mp_gas = _req_nonneg_int(raw, "megapool_gas_cost", label)
    if not (_SATURN_SCAN_MIN_GAS_COST <= mp_gas <= _SATURN_SCAN_MAX_GAS_COST):
        raise ValueError(f"{label}.megapool_gas_cost out of range")
    val_batch = _req_nonneg_int(raw, "validator_batch_size", label)
    if not (1 <= val_batch <= _SATURN_EXIT_UNLOCKS_MAX_VAL_BATCH):
        raise ValueError(f"{label}.validator_batch_size out of range")
    max_pk = _req_nonneg_int(raw, "max_pubkeys_per_megapool", label)
    if max_pk > _SATURN_EXIT_UNLOCKS_MAX_PUBKEYS:
        raise ValueError(f"{label}.max_pubkeys_per_megapool out of range")

    requests_used = _req_nonneg_int(raw, "requests_used", label)
    if requests_used < 1:
        raise ValueError(f"{label}.requests_used must be >= 1")
    if _req_nonneg_int(raw, "rpc_cost_usd_micros", label) != 0:
        raise ValueError(f"{label}.rpc_cost_usd_micros must be 0")
    evidence_count = _req_nonneg_int(raw, "evidence_count", label)
    if evidence_count != requests_used:
        raise ValueError(f"{label}.evidence_count must equal requests_used")
    evidence_digest = _req_sha256(raw, "evidence_digest_sha256", label)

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
        checked_base_sha = _req_sha256(raw, "baseline_scan_sha256", label)
        checked_base_blk = _req_nonneg_int(raw, "baseline_block_number", label)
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
    log_span = _req_nonneg_int(raw, "log_scan_blocks", label)
    if log_span > _SATURN_EXIT_UNLOCKS_MAX_LOOKBACK:
        raise ValueError(f"{label}.log_scan_blocks exceeds limit")
    if log_span == 0:
        if log_from is not None or log_to is not None:
            raise ValueError(f"{label} log bounds must be null when span == 0")
        checked_log_from: int | None = None
        checked_log_to: int | None = None
    else:
        checked_log_from = _req_nonneg_int(raw, "log_from_block", label)
        checked_log_to = _req_nonneg_int(raw, "log_to_block", label)
        if (
            checked_log_from > checked_log_to
            or checked_log_to > block_number
            or checked_log_to - checked_log_from + 1 != log_span
        ):
            raise ValueError(f"{label} invalid log block window")

    return {
        "chain_id": 1,
        "rpc_url_redacted": rpc_url,
        "reth_address": _DEPOSIT_PROBE_RETH_ADDRESS,
        "multicall3_address": _MINIPOOL_SCAN_MULTICALL3,
        "block_number": block_number,
        "block_hash": block_hash,
        "block_timestamp": block_ts,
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


def _build_reth_saturn_exit_unlocks(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_saturn_exit_unlocks`` fail-closed."""
    label = "reth_saturn_exit_unlocks"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if any(
            raw.get(field) is not None
            for field in (
                "schema",
                "report_sha256",
                "provenance",
                "summary",
                "top_imminent_unlock",
                "watched_megapools",
                "unlock_events",
            )
        ):
            raise ValueError("conflicting reth_saturn_exit_unlocks availability")
        return _empty_reth_saturn_exit_unlocks()

    if raw.get("schema") != _SATURN_EXIT_UNLOCKS_SCHEMA:
        raise ValueError(f"{label}.schema must be {_SATURN_EXIT_UNLOCKS_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    prov = _build_saturn_exit_unlocks_provenance(raw.get("provenance"), f"{label}.provenance")

    raw_summary = raw.get("summary")
    raw_top = raw.get("top_imminent_unlock")
    raw_watched = raw.get("watched_megapools")
    raw_events = raw.get("unlock_events")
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
        if not isinstance(row, dict) or set(row) != _SATURN_EXIT_UNLOCKS_WATCHED_KEYS:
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

        eth_s = _req_uint_str(row, "eth_balance_wei", rlabel)
        dist_s = _req_uint_str(row, "distributable_balance_wei", rlabel)
        proto_s = _req_uint_str(row, "protocol_share_eth_wei", rlabel)
        ref_s = _req_uint_str(row, "refund_value_wei", rlabel)
        debt_s = _req_uint_str(row, "debt_wei", rlabel)
        be_s = _req_uint_str(row, "breakeven_base_fee_wei", rlabel)
        active_cnt = _req_nonneg_int(row, "active_validator_count", rlabel)
        val_cnt = _req_nonneg_int(row, "validator_count", rlabel)
        exiting_cnt = _req_nonneg_int(row, "exiting_validator_count", rlabel)
        locked_cnt = _req_nonneg_int(row, "locked_validator_count", rlabel)
        gas_cost = _req_nonneg_int(row, "gas_cost", rlabel)
        status = row.get("status")
        unlocked_flag = _req_bool(row, "unlocked_since_baseline", rlabel)
        pk_cnt = _req_nonneg_int(row, "pubkeys_captured_count", rlabel)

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
            raise ValueError(f"{rlabel} validator counts out of bounds")
        if gas_cost != mp_gas:
            raise ValueError(f"{rlabel}.gas_cost must equal provenance.megapool_gas_cost")
        if int(be_s, 10) != (proto_wei * 100) // (10_000 * gas_cost):
            raise ValueError(f"{rlabel}.breakeven_base_fee_wei mismatch")
        if type(status) is not str or status not in _SATURN_EXIT_UNLOCKS_STATUSES:
            raise ValueError(f"{rlabel}.status invalid")

        pk_min = min(max(exiting_cnt, locked_cnt), max_pk)
        pk_max = min(exiting_cnt + locked_cnt, val_cnt, max_pk)
        if not (pk_min <= pk_cnt <= pk_max):
            raise ValueError(f"{rlabel}.pubkeys_captured_count out of bounds")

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
            checked_base_exit = _req_nonneg_int(row, "baseline_exiting_validator_count", rlabel)
            if checked_base_exit < 1:
                raise ValueError(f"{rlabel}.baseline_exiting_validator_count must be >= 1")
            checked_base_pend = _req_uint_str(row, "baseline_pending_rewards_wei", rlabel)
            checked_base_proto = _req_uint_str(row, "baseline_protocol_share_eth_wei", rlabel)
            checked_elapsed = _req_nonneg_int(row, "blocks_elapsed", rlabel)
            if checked_elapsed != block_number - baseline_block:
                raise ValueError(f"{rlabel}.blocks_elapsed mismatch")
            checked_pend_delta = _req_signed_int_str(row, "pending_rewards_delta_wei", rlabel)
            checked_proto_delta = _req_signed_int_str(row, "protocol_share_delta_wei", rlabel)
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
                checked_vel = _req_signed_int_str(row, "protocol_share_per_1000_blocks_wei", rlabel)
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
        ev_blk = _req_nonneg_int(ev, "block_number", elabel)
        ev_log_idx = _req_nonneg_int(ev, "log_index", elabel)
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
        ev_eth = _req_uint_str(ev, "eth_deposited_wei", elabel)
        ev_bundled = _req_bool(ev, "same_tx_burn_bundled", elabel)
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

    if not watched_out:
        if raw_top is not None:
            raise ValueError(f"{label}.top_imminent_unlock must be null when watched_count == 0")
        top_out: dict[str, Any] | None = None
    else:
        top0 = watched_out[0]
        expected_top = {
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
        if (
            not isinstance(raw_top, dict)
            or set(raw_top) != _SATURN_EXIT_UNLOCKS_TOP_KEYS
            or raw_top != expected_top
        ):
            raise ValueError(f"{label}.top_imminent_unlock conflicts with watched_megapools[0]")
        top_out = expected_top

    return {
        "available": True,
        "schema": _SATURN_EXIT_UNLOCKS_SCHEMA,
        "report_sha256": report_sha256,
        "provenance": prov,
        "summary": expected_summary,
        "top_imminent_unlock": top_out,
        "watched_megapools": watched_out,
        "unlock_events": events_out,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _build_whale_osaka_drill_provenance(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _WHALE_OSAKA_DRILL_PROVENANCE_KEYS:
        raise ValueError(f"{label} must carry exact provenance keys")
    if _req_nonneg_int(raw, "chain_id", label) != 1:
        raise ValueError(f"{label}.chain_id must be 1")
    hardfork = raw.get("hardfork")
    if type(hardfork) is not str or hardfork not in _WHALE_OSAKA_DRILL_HARDFORKS:
        raise ValueError(f"{label}.hardfork invalid")
    anvil_backend = raw.get("anvil_backend")
    if type(anvil_backend) is not str or anvil_backend not in _WHALE_OSAKA_DRILL_BACKENDS:
        raise ValueError(f"{label}.anvil_backend invalid")
    fork_block = _req_nonneg_int(raw, "fork_block_number", label)
    state_block = _req_nonneg_int(raw, "state_block_number", label)
    if fork_block < 1 or state_block < 1:
        raise ValueError(f"{label} block numbers must be >= 1")
    fork_hash = raw.get("fork_block_hash")
    state_hash = raw.get("state_block_hash")
    for hname, hval in (("fork_block_hash", fork_hash), ("state_block_hash", state_hash)):
        if (
            type(hval) is not str
            or _DEPOSIT_PROBE_HASH32_RE.fullmatch(hval) is None
            or hval == _DEPOSIT_PROBE_ZERO_HASH32
        ):
            raise ValueError(f"{label}.{hname} must be non-zero lowercase 32-byte hex")
    exec_bf_s = _req_pos_uint_str(raw, "execution_base_fee_wei", label)
    dep_s = _req_pos_uint_str(raw, "synthetic_whale_deposit_eth_wei", label)
    rate_s = _req_pos_uint_str(raw, "exchange_rate_wad", label)
    max_burn_s = _req_pos_uint_str(raw, "max_burnable_reth_wei", label)
    refill_bps = _req_bps_int(raw, "inventory_refill_cost_bps", label)
    bribe_share_bps = _req_bps_int(raw, "bribe_share_bps", label)
    return {
        "chain_id": 1,
        "hardfork": hardfork,
        "anvil_backend": anvil_backend,
        "fork_block_number": fork_block,
        "fork_block_hash": fork_hash,
        "state_block_number": state_block,
        "state_block_hash": state_hash,
        "execution_base_fee_wei": exec_bf_s,
        "synthetic_whale_deposit_eth_wei": dep_s,
        "exchange_rate_wad": rate_s,
        "max_burnable_reth_wei": max_burn_s,
        "inventory_refill_cost_bps": refill_bps,
        "bribe_share_bps": bribe_share_bps,
    }


def _build_reth_whale_osaka_drill(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_whale_osaka_drill`` fail-closed."""
    label = "reth_whale_osaka_drill"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if any(
            raw.get(field) is not None
            for field in (
                "schema",
                "report_sha256",
                "real_state_only",
                "shadow_only",
                "raw_signed_tx_redacted",
                "provenance",
                "summary",
            )
        ):
            raise ValueError("conflicting reth_whale_osaka_drill availability")
        return _empty_reth_whale_osaka_drill()

    if raw.get("schema") != _WHALE_OSAKA_DRILL_SCHEMA:
        raise ValueError(f"{label}.schema must be {_WHALE_OSAKA_DRILL_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    if raw.get("real_state_only") is not False:
        raise ValueError(f"{label}.real_state_only must be false")
    if raw.get("shadow_only") is not True:
        raise ValueError(f"{label}.shadow_only must be true")
    if raw.get("raw_signed_tx_redacted") is not True:
        raise ValueError(f"{label}.raw_signed_tx_redacted must be true")

    prov = _build_whale_osaka_drill_provenance(raw.get("provenance"), f"{label}.provenance")
    raw_s = raw.get("summary")
    slabel = f"{label}.summary"
    if not isinstance(raw_s, dict) or set(raw_s) != _WHALE_OSAKA_DRILL_SUMMARY_KEYS:
        raise ValueError(f"{slabel} must carry exact summary keys")

    all_passed = _req_bool(raw_s, "all_strategies_passed", slabel)
    all_inv = _req_bool(raw_s, "all_invariants_passed", slabel)
    exec_cnt = _req_nonneg_int(raw_s, "strategies_executed_count", slabel)
    pass_cnt = _req_nonneg_int(raw_s, "strategies_passed_count", slabel)
    all_zero_res = _req_bool(raw_s, "all_zero_wei_residuals", slabel)
    all_single_burn = _req_bool(raw_s, "all_single_tokens_burned_verified", slabel)
    tri_beats_ek = _req_bool(raw_s, "tri_split_beats_ekubo_single_all_base_fees", slabel)
    tri_beats_lt = _req_bool(raw_s, "tri_split_beats_inventory_light_all_base_fees", slabel)

    n_strats = len(_WHALE_OSAKA_DRILL_STRATEGY_NAMES)
    if exec_cnt > n_strats or pass_cnt > exec_cnt:
        raise ValueError(f"{slabel} strategy counts out of range")
    if all_passed is not (pass_cnt == n_strats):
        raise ValueError(f"{slabel}.all_strategies_passed conflicts with strategies_passed_count")
    if all_inv is not (all_passed and all_zero_res and all_single_burn):
        raise ValueError(f"{slabel}.all_invariants_passed conflicts with invariant flags")

    tri_ep = raw_s.get("tri_split_active_entrypoint")
    if type(tri_ep) is not str or tri_ep not in _WHALE_OSAKA_DRILL_ENTRYPOINT_VENUES:
        raise ValueError(f"{slabel}.tri_split_active_entrypoint invalid")
    tri_venues = raw_s.get("tri_split_active_venues")
    if tri_venues != _WHALE_OSAKA_DRILL_ENTRYPOINT_VENUES[tri_ep]:
        raise ValueError(f"{slabel}.tri_split_active_venues conflicts with entrypoint")

    raw_gas = raw_s.get("gas_used_by_strategy")
    raw_cd = raw_s.get("calldata_bytes_by_strategy")
    raw_burn = raw_s.get("reth_burned_wei_by_strategy")
    raw_cap = raw_s.get("capital_deployed_reth_wei_by_strategy")
    if (
        not isinstance(raw_gas, dict)
        or set(raw_gas) != _WHALE_OSAKA_DRILL_STRATEGY_SET
        or not isinstance(raw_cd, dict)
        or set(raw_cd) != _WHALE_OSAKA_DRILL_STRATEGY_SET
        or not isinstance(raw_burn, dict)
        or set(raw_burn) != _WHALE_OSAKA_DRILL_STRATEGY_SET
        or not isinstance(raw_cap, dict)
        or set(raw_cap) != _WHALE_OSAKA_DRILL_STRATEGY_SET
    ):
        raise ValueError(f"{slabel} per-strategy maps must carry exact 5 strategy keys")

    max_burn_int = int(prov["max_burnable_reth_wei"], 10)
    gas_out: dict[str, int] = {}
    cd_out: dict[str, int] = {}
    burn_out: dict[str, str] = {}
    cap_out: dict[str, str] = {}
    for name in _WHALE_OSAKA_DRILL_STRATEGY_NAMES:
        g_v = _req_nonneg_int(raw_gas, name, f"{slabel}.gas_used_by_strategy")
        c_v = _req_nonneg_int(raw_cd, name, f"{slabel}.calldata_bytes_by_strategy")
        b_s = _req_uint_str(raw_burn, name, f"{slabel}.reth_burned_wei_by_strategy")
        k_s = _req_uint_str(raw_cap, name, f"{slabel}.capital_deployed_reth_wei_by_strategy")
        if all_passed and (g_v < _WHALE_OSAKA_DRILL_MIN_TX_GAS or c_v < 4):
            raise ValueError(f"{slabel} strategy {name} gas/calldata below minimum")
        if int(b_s, 10) > max_burn_int:
            raise ValueError(f"{slabel} strategy {name} reth_burned_wei exceeds max_burnable")
        if name in _WHALE_OSAKA_DRILL_ATOMIC_STRATEGIES:
            if k_s != "0":
                raise ValueError(f"{slabel} atomic strategy {name} must deploy 0 rETH capital")
        elif k_s != b_s:
            raise ValueError(
                f"{slabel} inventory strategy {name} capital must equal reth_burned_wei"
            )
        gas_out[name] = g_v
        cd_out[name] = c_v
        burn_out[name] = b_s
        cap_out[name] = k_s

    raw_winners = raw_s.get("winners_by_base_fee_wei")
    if not isinstance(raw_winners, dict) or not raw_winners:
        raise ValueError(f"{slabel}.winners_by_base_fee_wei must be a non-empty object")
    winners_out: dict[str, str] = {}
    for bf_k, w_v in raw_winners.items():
        if type(bf_k) is not str or _CANONICAL_POS_UINT_STR_RE.fullmatch(bf_k) is None:
            raise ValueError(f"{slabel}.winners_by_base_fee_wei key must be positive uint str")
        if type(w_v) is not str or w_v not in _WHALE_OSAKA_DRILL_WINNERS:
            raise ValueError(f"{slabel}.winners_by_base_fee_wei invalid winner {w_v!r}")
        winners_out[bf_k] = w_v

    return {
        "available": True,
        "schema": _WHALE_OSAKA_DRILL_SCHEMA,
        "report_sha256": report_sha256,
        "real_state_only": False,
        "shadow_only": True,
        "raw_signed_tx_redacted": True,
        "provenance": prov,
        "summary": {
            "all_strategies_passed": all_passed,
            "all_invariants_passed": all_inv,
            "strategies_executed_count": exec_cnt,
            "strategies_passed_count": pass_cnt,
            "all_zero_wei_residuals": all_zero_res,
            "all_single_tokens_burned_verified": all_single_burn,
            "tri_split_active_entrypoint": tri_ep,
            "tri_split_active_venues": list(tri_venues),
            "tri_split_beats_ekubo_single_all_base_fees": tri_beats_ek,
            "tri_split_beats_inventory_light_all_base_fees": tri_beats_lt,
            "gas_used_by_strategy": gas_out,
            "calldata_bytes_by_strategy": cd_out,
            "reth_burned_wei_by_strategy": burn_out,
            "capital_deployed_reth_wei_by_strategy": cap_out,
            "winners_by_base_fee_wei": winners_out,
        },
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _build_beacon_countdown_provenance(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _BEACON_COUNTDOWN_PROVENANCE_KEYS:
        raise ValueError(f"{label} must carry exact provenance keys")
    if _req_nonneg_int(raw, "chain_id", label) != 1:
        raise ValueError(f"{label}.chain_id must be 1")
    beacon_url = _req_clean_nonempty_str(
        raw.get("beacon_url_redacted"), f"{label}.beacon_url_redacted"
    )
    if not beacon_url.startswith("https://") or any(
        ch.isspace() or ch in "?#@" for ch in beacon_url
    ):
        raise ValueError(f"{label}.beacon_url_redacted must be a redacted https URL")
    state_id = raw.get("state_id")
    if type(state_id) is not str or state_id not in _BEACON_COUNTDOWN_STATE_IDS:
        raise ValueError(f"{label}.state_id invalid")
    if _req_nonneg_int(raw, "genesis_time", label) != _BEACON_COUNTDOWN_GENESIS_TIME:
        raise ValueError(f"{label}.genesis_time mismatch")
    if raw.get("genesis_validators_root") != _BEACON_COUNTDOWN_GENESIS_ROOT:
        raise ValueError(f"{label}.genesis_validators_root mismatch")
    if _req_nonneg_int(raw, "slots_per_epoch", label) != _BEACON_COUNTDOWN_SLOTS_PER_EPOCH:
        raise ValueError(f"{label}.slots_per_epoch mismatch")
    if _req_nonneg_int(raw, "seconds_per_slot", label) != _BEACON_COUNTDOWN_SECONDS_PER_SLOT:
        raise ValueError(f"{label}.seconds_per_slot mismatch")

    head_slot = _req_nonneg_int(raw, "head_slot", label)
    if head_slot > _BEACON_COUNTDOWN_MAX_FINITE_EPOCH * _BEACON_COUNTDOWN_SLOTS_PER_EPOCH:
        raise ValueError(f"{label}.head_slot out of range")
    head_epoch = _req_nonneg_int(raw, "head_epoch", label)
    if head_epoch != head_slot // _BEACON_COUNTDOWN_SLOTS_PER_EPOCH:
        raise ValueError(f"{label}.head_epoch mismatch")
    head_root = raw.get("head_root")
    if (
        type(head_root) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(head_root) is None
        or head_root == _DEPOSIT_PROBE_ZERO_HASH32
    ):
        raise ValueError(f"{label}.head_root must be non-zero lowercase 32-byte hex")
    head_ts = _req_nonneg_int(raw, "head_timestamp_s", label)
    if head_ts != _BEACON_COUNTDOWN_GENESIS_TIME + head_slot * _BEACON_COUNTDOWN_SECONDS_PER_SLOT:
        raise ValueError(f"{label}.head_timestamp_s mismatch")

    if raw.get("exit_unlocks_schema") != _SATURN_EXIT_UNLOCKS_SCHEMA:
        raise ValueError(f"{label}.exit_unlocks_schema mismatch")
    ex_sha = _req_sha256(raw, "exit_unlocks_sha256", label)
    ex_blk = _req_nonneg_int(raw, "exit_unlocks_block_number", label)
    ex_hash = raw.get("exit_unlocks_block_hash")
    if (
        type(ex_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(ex_hash) is None
        or ex_hash == _DEPOSIT_PROBE_ZERO_HASH32
    ):
        raise ValueError(f"{label}.exit_unlocks_block_hash must be non-zero lowercase 32-byte hex")

    val_batch = _req_nonneg_int(raw, "validator_batch_size", label)
    if not (1 <= val_batch <= _BEACON_COUNTDOWN_MAX_BATCH):
        raise ValueError(f"{label}.validator_batch_size out of range")
    reqs_used = _req_nonneg_int(raw, "requests_used", label)
    if reqs_used < 2:
        raise ValueError(f"{label}.requests_used must be >= 2")
    if _req_nonneg_int(raw, "rpc_cost_usd_micros", label) != 0:
        raise ValueError(f"{label}.rpc_cost_usd_micros must be 0")
    ev_cnt = _req_nonneg_int(raw, "evidence_count", label)
    if ev_cnt != reqs_used:
        raise ValueError(f"{label}.evidence_count must equal requests_used")
    ev_digest = _req_sha256(raw, "evidence_digest_sha256", label)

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


def _build_reth_beacon_countdown(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_beacon_countdown`` fail-closed."""
    label = "reth_beacon_countdown"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if any(
            raw.get(field) is not None
            for field in (
                "schema",
                "report_sha256",
                "provenance",
                "summary",
                "next_unlock",
                "megapools",
            )
        ):
            raise ValueError("conflicting reth_beacon_countdown availability")
        return _empty_reth_beacon_countdown()

    if raw.get("schema") != _BEACON_COUNTDOWN_SCHEMA:
        raise ValueError(f"{label}.schema must be {_BEACON_COUNTDOWN_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    prov = _build_beacon_countdown_provenance(raw.get("provenance"), f"{label}.provenance")

    raw_summary = raw.get("summary")
    raw_next = raw.get("next_unlock")
    raw_mps = raw.get("megapools")
    if not isinstance(raw_summary, dict) or set(raw_summary) != _BEACON_COUNTDOWN_SUMMARY_KEYS:
        raise ValueError(f"{label}.summary must carry exact summary keys")
    if not isinstance(raw_mps, list) or len(raw_mps) > _BEACON_COUNTDOWN_MAX_MEGAPOOLS:
        raise ValueError(f"{label}.megapools invalid")

    head_slot = prov["head_slot"]
    head_epoch = prov["head_epoch"]
    seen_addrs: set[str] = set()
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
        if not isinstance(row, dict) or set(row) != _BEACON_COUNTDOWN_MEGAPOOL_KEYS:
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
        proto_s = _req_uint_str(row, "protocol_share_eth_wei", rlabel)
        dist_s = _req_uint_str(row, "distributable_balance_wei", rlabel)
        proto_wei = int(proto_s, 10)
        if proto_wei > int(dist_s, 10):
            raise ValueError(f"{rlabel}.protocol_share_eth_wei exceeds distributable")

        ex_cnt = _req_nonneg_int(row, "exiting_validator_count", rlabel)
        cap_cnt = _req_nonneg_int(row, "exiting_pubkeys_captured", rlabel)
        res_cnt = _req_nonneg_int(row, "exiting_validators_resolved", rlabel)
        if (
            ex_cnt > _BEACON_COUNTDOWN_MAX_VALIDATORS
            or not (0 <= res_cnt <= cap_cnt <= ex_cnt)
            or (watch_status == "exit_locked") != (ex_cnt > 0)
        ):
            raise ValueError(f"{rlabel} validator counts or watch_status inconsistent")
        all_res = _req_bool(row, "all_exiting_pubkeys_resolved", rlabel)
        if all_res is not (res_cnt == ex_cnt):
            raise ValueError(f"{rlabel}.all_exiting_pubkeys_resolved mismatch")

        sc = row.get("status_counts")
        if not isinstance(sc, dict) or list(sc.keys()) != sorted(sc.keys()):
            raise ValueError(f"{rlabel}.status_counts must be a sorted dict")
        sc_sum = 0
        sc_out: dict[str, int] = {}
        for sk, sv in sc.items():
            if type(sk) is not str or sk not in _BEACON_COUNTDOWN_VAL_STATUSES:
                raise ValueError(f"{rlabel}.status_counts invalid status {sk!r}")
            if type(sv) is not int or sv < 1:
                raise ValueError(f"{rlabel}.status_counts[{sk!r}] must be positive int")
            sc_sum += sv
            sc_out[sk] = sv
        if sc_sum != res_cnt:
            raise ValueError(
                f"{rlabel}.status_counts sum disagrees with exiting_validators_resolved"
            )

        sl_cnt = _req_nonneg_int(row, "slashed_count", rlabel)
        rd_cnt = _req_nonneg_int(row, "ready_for_final_balance_count", rlabel)
        ff_cnt = _req_nonneg_int(row, "far_future_exit_count", rlabel)
        bal_s = _req_uint_str(row, "total_validator_balance_gwei", rlabel)
        min_slashed = sc_out.get("active_slashed", 0) + sc_out.get("exited_slashed", 0)
        min_ready = sc_out.get("withdrawal_possible", 0) + sc_out.get("withdrawal_done", 0)
        if (
            sl_cnt < min_slashed
            or sl_cnt > res_cnt
            or rd_cnt < min_ready
            or rd_cnt > res_cnt
            or ff_cnt > res_cnt
            or (res_cnt == 0 and bal_s != "0")
        ):
            raise ValueError(f"{rlabel} validator summary counts out of bounds")

        max_w = row.get("max_withdrawable_epoch")
        e_slot = row.get("earliest_unlock_slot")
        ep_u = row.get("epochs_until_unlock")
        secs_u = row.get("seconds_until_unlock")
        e_ts = row.get("earliest_unlock_timestamp_s")
        readiness = row.get("unlock_readiness")
        if type(readiness) is not str or readiness not in _BEACON_COUNTDOWN_READINESS_STATES:
            raise ValueError(f"{rlabel}.unlock_readiness invalid")

        if ex_cnt == 0 or res_cnt == 0 or ff_cnt > 0:
            if any(x is not None for x in (max_w, e_slot, ep_u, secs_u, e_ts)):
                raise ValueError(f"{rlabel} horizon fields must be null")
            checked_max_w: int | None = None
            checked_slot: int | None = None
            checked_ep_u: int | None = None
            checked_secs: int | None = None
            checked_ts: int | None = None
        else:
            checked_max_w = _req_nonneg_int(row, "max_withdrawable_epoch", rlabel)
            if checked_max_w > _BEACON_COUNTDOWN_MAX_FINITE_EPOCH:
                raise ValueError(f"{rlabel}.max_withdrawable_epoch out of range")
            checked_slot = checked_max_w * _BEACON_COUNTDOWN_SLOTS_PER_EPOCH
            checked_ep_u = max(0, checked_max_w - head_epoch)
            checked_secs = max(0, checked_slot - head_slot) * _BEACON_COUNTDOWN_SECONDS_PER_SLOT
            checked_ts = (
                _BEACON_COUNTDOWN_GENESIS_TIME + checked_slot * _BEACON_COUNTDOWN_SECONDS_PER_SLOT
            )
            for k_name, actual, expected in (
                ("earliest_unlock_slot", e_slot, checked_slot),
                ("epochs_until_unlock", ep_u, checked_ep_u),
                ("seconds_until_unlock", secs_u, checked_secs),
                ("earliest_unlock_timestamp_s", e_ts, checked_ts),
            ):
                if actual != expected or type(actual) is not int:
                    raise ValueError(f"{rlabel}.{k_name} mismatch")
            if checked_max_w <= head_epoch and rd_cnt != res_cnt:
                raise ValueError(
                    f"{rlabel}.ready_for_final_balance_count must equal resolved when epoch <= head"
                )

        if ex_cnt == 0:
            exp_readiness = "already_unlocked"
        elif res_cnt == 0 or ff_cnt > 0 or checked_ep_u is None or checked_secs is None:
            exp_readiness = "unknown_far_future"
        elif checked_ep_u == 0 and all_res:
            exp_readiness = "ready_now"
        elif checked_secs <= _BEACON_COUNTDOWN_SECONDS_24H:
            exp_readiness = "imminent_lt_24h"
        elif checked_secs <= _BEACON_COUNTDOWN_SECONDS_7D:
            exp_readiness = "near_lt_7d"
        elif sl_cnt > 0:
            exp_readiness = "delayed_slashed"
        else:
            exp_readiness = "delayed_gt_7d"
        if readiness != exp_readiness:
            raise ValueError(f"{rlabel}.unlock_readiness expected {exp_readiness!r}")

        rank = (
            0
            if readiness == "ready_now"
            else 1
            if readiness == "imminent_lt_24h"
            else 2
            if readiness == "near_lt_7d"
            else 3
            if readiness == "delayed_gt_7d"
            else 4
            if readiness == "delayed_slashed"
            else 5
        )
        sort_key = (
            rank,
            _BEACON_COUNTDOWN_NONE_SECS if checked_secs is None else checked_secs,
            -proto_wei,
            addr,
        )
        if prev_sort is not None and not (prev_sort < sort_key):
            raise ValueError(f"{rlabel} megapools not sorted by soonest unlock")
        prev_sort = sort_key
        seen_addrs.add(addr)

        vals_req += cap_cnt
        vals_res += res_cnt
        slashed_tot += sl_cnt
        ready_tot += rd_cnt
        far_tot += ff_cnt
        if ex_cnt > 0:
            locked_proto += proto_wei
        if readiness == "ready_now":
            ready_now_c += 1
            ready_proto += proto_wei
        elif readiness == "imminent_lt_24h":
            imm_c += 1
            imm_proto += proto_wei
        elif readiness == "near_lt_7d":
            near_c += 1
        elif readiness == "delayed_slashed":
            del_sl_c += 1
        elif readiness == "delayed_gt_7d":
            del_gt7d_c += 1
        elif readiness == "unknown_far_future":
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
                "status_counts": sc_out,
                "slashed_count": sl_cnt,
                "ready_for_final_balance_count": rd_cnt,
                "far_future_exit_count": ff_cnt,
                "total_validator_balance_gwei": bal_s,
                "max_withdrawable_epoch": checked_max_w,
                "earliest_unlock_slot": checked_slot,
                "epochs_until_unlock": checked_ep_u,
                "seconds_until_unlock": checked_secs,
                "earliest_unlock_timestamp_s": checked_ts,
                "unlock_readiness": readiness,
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

    if not mps_out:
        if raw_next is not None:
            raise ValueError(f"{label}.next_unlock must be null when megapools is empty")
        next_out: dict[str, Any] | None = None
    else:
        mp0 = mps_out[0]
        expected_next = {
            "address": mp0["address"],
            "unlock_readiness": mp0["unlock_readiness"],
            "epochs_until_unlock": mp0["epochs_until_unlock"],
            "seconds_until_unlock": mp0["seconds_until_unlock"],
            "max_withdrawable_epoch": mp0["max_withdrawable_epoch"],
            "slashed_count": mp0["slashed_count"],
            "protocol_share_eth_wei": mp0["protocol_share_eth_wei"],
        }
        if (
            not isinstance(raw_next, dict)
            or set(raw_next) != _BEACON_COUNTDOWN_NEXT_KEYS
            or raw_next != expected_next
        ):
            raise ValueError(f"{label}.next_unlock conflicts with megapools[0]")
        next_out = expected_next

    return {
        "available": True,
        "schema": _BEACON_COUNTDOWN_SCHEMA,
        "report_sha256": report_sha256,
        "provenance": prov,
        "summary": expected_summary,
        "next_unlock": next_out,
        "megapools": mps_out,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _build_reth_dual_deep_whale(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_dual_deep_whale`` fail-closed."""
    label = "reth_dual_deep_whale"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if any(
            raw.get(field) is not None
            for field in (
                "schema",
                "report_sha256",
                "shadow_only",
                "rpc_cost_usd_micros",
                "provenance",
                "parameters",
                "capacity_diagnostics",
                "summary",
            )
        ):
            raise ValueError("conflicting reth_dual_deep_whale availability")
        return _empty_reth_dual_deep_whale()

    if raw.get("schema") != _DUAL_DEEP_WHALE_SCHEMA:
        raise ValueError(f"{label}.schema must be {_DUAL_DEEP_WHALE_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    if raw.get("shadow_only") is not True:
        raise ValueError(f"{label}.shadow_only must be true")
    if _req_nonneg_int(raw, "rpc_cost_usd_micros", label) != 0:
        raise ValueError(f"{label}.rpc_cost_usd_micros must be 0")

    prov = raw.get("provenance")
    plabel = f"{label}.provenance"
    if not isinstance(prov, dict) or set(prov) != _DUAL_DEEP_WHALE_PROVENANCE_KEYS:
        raise ValueError(f"{plabel} must carry exact provenance keys")
    if _req_nonneg_int(prov, "chain_id", plabel) != 1:
        raise ValueError(f"{plabel}.chain_id must be 1")
    cl_blk = _req_nonneg_int(prov, "cl_probe_block_number", plabel)
    cl_hash = prov.get("cl_probe_block_hash")
    ek_pid = prov.get("ekubo_direct_pool_id")
    for hname, hval in (("cl_probe_block_hash", cl_hash), ("ekubo_direct_pool_id", ek_pid)):
        if (
            type(hval) is not str
            or _DEPOSIT_PROBE_HASH32_RE.fullmatch(hval) is None
            or hval == _DEPOSIT_PROBE_ZERO_HASH32
        ):
            raise ValueError(f"{plabel}.{hname} must be non-zero lowercase 32-byte hex")
    cl_sha = _req_sha256(prov, "cl_probe_report_sha256", plabel)
    rate_s = _req_pos_uint_str(prov, "effective_exchange_rate_wad", plabel)
    rate_i = int(rate_s, 10)
    curve_src = prov.get("wsteth_curve_source")
    if type(curve_src) is not str or curve_src not in _DUAL_DEEP_WHALE_CURVE_SOURCES:
        raise ValueError(f"{plabel}.wsteth_curve_source invalid")
    ws_schema = _req_clean_nonempty_str(
        prov.get("wsteth_source_schema"), f"{plabel}.wsteth_source_schema"
    )
    ws_sha = _req_sha256(prov, "wsteth_source_sha256", plabel)
    osaka_sha = prov.get("osaka_whale_drill_report_sha256")
    if osaka_sha is not None and (
        type(osaka_sha) is not str or _SHA256_RE.fullmatch(osaka_sha) is None
    ):
        raise ValueError(f"{plabel}.osaka_whale_drill_report_sha256 must be SHA-256 or null")
    if curve_src == "osaka_drill_anchored_constant_product" and osaka_sha != ws_sha:
        raise ValueError(f"{plabel} anchored wstETH source SHA must equal osaka drill SHA")

    params = raw.get("parameters")
    pmlabel = f"{label}.parameters"
    if not isinstance(params, dict) or set(params) != _DUAL_DEEP_WHALE_PARAMETERS_KEYS:
        raise ValueError(f"{pmlabel} must carry exact parameters keys")
    raw_surges = params.get("surge_deposits_eth_wei")
    raw_bfs = params.get("base_fees_wei")
    if (
        not isinstance(raw_surges, list)
        or not raw_surges
        or not all(
            type(x) is str and _CANONICAL_POS_UINT_STR_RE.fullmatch(x) is not None
            for x in raw_surges
        )
    ):
        raise ValueError(f"{pmlabel}.surge_deposits_eth_wei invalid")
    if (
        not isinstance(raw_bfs, list)
        or not raw_bfs
        or not all(
            type(x) is str and _CANONICAL_UINT_STR_RE.fullmatch(x) is not None for x in raw_bfs
        )
    ):
        raise ValueError(f"{pmlabel}.base_fees_wei invalid")
    surges_ints = [int(x, 10) for x in raw_surges]
    bfs_ints = [int(x, 10) for x in raw_bfs]
    if surges_ints != sorted(set(surges_ints)) or bfs_ints != sorted(set(bfs_ints)):
        raise ValueError(f"{pmlabel} surges/base_fees must be strictly ascending")
    ek_gas = _req_nonneg_int(params, "ekubo_0d_gas", pmlabel)
    ws_gas = _req_nonneg_int(params, "wsteth_two_hop_0d_gas", pmlabel)
    seq_gas = _req_nonneg_int(params, "sequential_2tx_gas", pmlabel)
    cf_gas = _req_nonneg_int(params, "atomic_1tx_counterfactual_gas", pmlabel)
    if (
        ek_gas < _WHALE_OSAKA_DRILL_MIN_TX_GAS
        or ws_gas < _WHALE_OSAKA_DRILL_MIN_TX_GAS
        or seq_gas < 2 * _WHALE_OSAKA_DRILL_MIN_TX_GAS
        or cf_gas < _WHALE_OSAKA_DRILL_MIN_TX_GAS
    ):
        raise ValueError(f"{pmlabel} gas schedule below minimum")
    bribe_bps = _req_bps_int(params, "bribe_share_bps", pmlabel)
    grid_steps = _req_nonneg_int(params, "split_grid_steps", pmlabel)
    if not (4 <= grid_steps <= 100):
        raise ValueError(f"{pmlabel}.split_grid_steps out of range")

    cap = raw.get("capacity_diagnostics")
    clabel = f"{label}.capacity_diagnostics"
    if not isinstance(cap, dict) or set(cap) != _DUAL_DEEP_WHALE_CAPACITY_KEYS:
        raise ValueError(f"{clabel} must carry exact capacity_diagnostics keys")
    max_dep_s = _req_pos_uint_str(cap, "max_surge_deposit_eth_wei", clabel)
    max_burn_s = _req_pos_uint_str(cap, "max_surge_burnable_reth_wei", clabel)
    ek_fill_s = _req_uint_str(cap, "ekubo_direct_max_fillable_reth_wei", clabel)
    ws_fill_s = _req_uint_str(cap, "wsteth_two_hop_max_fillable_reth_wei", clabel)
    comb_fill_s = _req_uint_str(cap, "combined_disjoint_max_fillable_reth_wei", clabel)
    if (
        int(max_dep_s, 10) != surges_ints[-1]
        or int(max_burn_s, 10) != (surges_ints[-1] * _DEPOSIT_PROBE_WAD) // rate_i
        or int(comb_fill_s, 10) != int(ek_fill_s, 10) + int(ws_fill_s, 10)
    ):
        raise ValueError(f"{clabel} capacity arithmetic mismatch")

    s = raw.get("summary")
    slabel = f"{label}.summary"
    if not isinstance(s, dict) or set(s) != _DUAL_DEEP_WHALE_SUMMARY_KEYS:
        raise ValueError(f"{slabel} must carry exact summary keys")
    if s.get("wsteth_curve_source") != curve_src:
        raise ValueError(f"{slabel}.wsteth_curve_source conflicts with provenance")
    surge_cnt = _req_nonneg_int(s, "surge_count", slabel)
    bf_cnt = _req_nonneg_int(s, "base_fee_count", slabel)
    tot_cells = _req_nonneg_int(s, "total_cells", slabel)
    if surge_cnt != len(surges_ints) or bf_cnt != len(bfs_ints) or tot_cells != surge_cnt * bf_cnt:
        raise ValueError(f"{slabel} surge/base_fee/total_cells mismatch")

    dep_counts = s.get("winner_deployable_today_counts")
    cf_counts = s.get("winner_with_counterfactual_1tx_counts")
    if (
        not isinstance(dep_counts, dict)
        or set(dep_counts) != _DUAL_DEEP_WHALE_DEPLOYABLE_WINNERS
        or not isinstance(cf_counts, dict)
        or set(cf_counts) != _DUAL_DEEP_WHALE_CF_WINNERS
    ):
        raise ValueError(f"{slabel} winner count maps have invalid keys")
    dep_counts_out = {
        k: _req_nonneg_int(dep_counts, k, f"{slabel}.winner_deployable_today_counts")
        for k in sorted(dep_counts)
    }
    cf_counts_out = {
        k: _req_nonneg_int(cf_counts, k, f"{slabel}.winner_with_counterfactual_1tx_counts")
        for k in sorted(cf_counts)
    }
    if sum(dep_counts_out.values()) != tot_cells or sum(cf_counts_out.values()) != tot_cells:
        raise ValueError(f"{slabel} winner counts must sum to total_cells")

    dual_2tx_wins = _req_nonneg_int(s, "dual_2tx_wins_count", slabel)
    dual_1tx_wins = _req_nonneg_int(s, "dual_1tx_wins_count", slabel)
    flips = _req_nonneg_int(s, "counterfactual_1tx_winner_flip_count", slabel)
    if (
        dual_2tx_wins != dep_counts_out["dual_deep_sequential_2tx"]
        or dual_1tx_wins != cf_counts_out["dual_deep_atomic_1tx_counterfactual"]
        or flips > dual_1tx_wins
    ):
        raise ValueError(f"{slabel} dual win/flip counts inconsistent")

    surge_str_set = set(raw_surges)
    bf_str_set = set(raw_bfs)
    fc2_raw = s.get("first_crossover_surge_eth_wei_by_base_fee")
    fc1_raw = s.get("first_counterfactual_1tx_crossover_surge_eth_wei_by_base_fee")
    if not isinstance(fc2_raw, dict) or not isinstance(fc1_raw, dict):
        raise ValueError(f"{slabel} first crossover maps must be objects")
    for fname, fmap, win_cnt in (
        ("first_crossover_surge_eth_wei_by_base_fee", fc2_raw, dual_2tx_wins),
        ("first_counterfactual_1tx_crossover_surge_eth_wei_by_base_fee", fc1_raw, dual_1tx_wins),
    ):
        if set(fmap) != bf_str_set:
            raise ValueError(f"{slabel}.{fname} keys must match base_fees_wei")
        non_null = 0
        for fv in fmap.values():
            if fv is not None:
                if type(fv) is not str or fv not in surge_str_set:
                    raise ValueError(f"{slabel}.{fname} value must be in surge_deposits_eth_wei")
                non_null += 1
        if (win_cnt == 0 and non_null > 0) or (win_cnt > 0 and non_null == 0):
            raise ValueError(f"{slabel}.{fname} conflicts with win count")

    max_g2_s = _req_uint_str(s, "max_dual_2tx_gain_vs_single_wei", slabel)
    max_g1_s = _req_uint_str(s, "max_dual_1tx_gain_vs_single_wei", slabel)
    max_win_sav_s = _req_uint_str(s, "max_atomic_1tx_gas_savings_wei", slabel)
    max_feas_sav_s = _req_uint_str(s, "max_feasible_1tx_gas_savings_wei", slabel)
    thresh_s = _req_pos_uint_str(s, "recommend_1tx_savings_threshold_wei", slabel)
    rec_1tx = _req_bool(s, "recommend_new_1tx_contract_entrypoint", slabel)
    rationale = _req_clean_nonempty_str(
        s.get("recommendation_rationale"), f"{slabel}.recommendation_rationale"
    )
    max_win_sav_i = int(max_win_sav_s, 10)
    if max_win_sav_i > int(max_feas_sav_s, 10):
        raise ValueError(f"{slabel}.max_atomic_1tx_gas_savings_wei exceeds feasible max")
    exp_rec = bool(max_win_sav_i > 0 and (flips > 0 or max_win_sav_i >= int(thresh_s, 10)))
    if rec_1tx is not exp_rec:
        raise ValueError(f"{slabel}.recommend_new_1tx_contract_entrypoint conflicts with savings")

    return {
        "available": True,
        "schema": _DUAL_DEEP_WHALE_SCHEMA,
        "report_sha256": report_sha256,
        "shadow_only": True,
        "rpc_cost_usd_micros": 0,
        "provenance": {
            "chain_id": 1,
            "cl_probe_block_number": cl_blk,
            "cl_probe_block_hash": cl_hash,
            "cl_probe_report_sha256": cl_sha,
            "effective_exchange_rate_wad": rate_s,
            "ekubo_direct_pool_id": ek_pid,
            "wsteth_curve_source": curve_src,
            "wsteth_source_schema": ws_schema,
            "wsteth_source_sha256": ws_sha,
            "osaka_whale_drill_report_sha256": osaka_sha,
        },
        "parameters": {
            "surge_deposits_eth_wei": list(raw_surges),
            "base_fees_wei": list(raw_bfs),
            "ekubo_0d_gas": ek_gas,
            "wsteth_two_hop_0d_gas": ws_gas,
            "sequential_2tx_gas": seq_gas,
            "atomic_1tx_counterfactual_gas": cf_gas,
            "bribe_share_bps": bribe_bps,
            "split_grid_steps": grid_steps,
        },
        "capacity_diagnostics": {
            "max_surge_deposit_eth_wei": max_dep_s,
            "max_surge_burnable_reth_wei": max_burn_s,
            "ekubo_direct_max_fillable_reth_wei": ek_fill_s,
            "wsteth_two_hop_max_fillable_reth_wei": ws_fill_s,
            "combined_disjoint_max_fillable_reth_wei": comb_fill_s,
        },
        "summary": {
            "wsteth_curve_source": curve_src,
            "surge_count": surge_cnt,
            "base_fee_count": bf_cnt,
            "total_cells": tot_cells,
            "winner_deployable_today_counts": dep_counts_out,
            "winner_with_counterfactual_1tx_counts": cf_counts_out,
            "first_crossover_surge_eth_wei_by_base_fee": dict(fc2_raw),
            "first_counterfactual_1tx_crossover_surge_eth_wei_by_base_fee": dict(fc1_raw),
            "dual_2tx_wins_count": dual_2tx_wins,
            "dual_1tx_wins_count": dual_1tx_wins,
            "counterfactual_1tx_winner_flip_count": flips,
            "max_dual_2tx_gain_vs_single_wei": max_g2_s,
            "max_dual_1tx_gain_vs_single_wei": max_g1_s,
            "max_atomic_1tx_gas_savings_wei": max_win_sav_s,
            "max_feasible_1tx_gas_savings_wei": max_feas_sav_s,
            "recommend_1tx_savings_threshold_wei": thresh_s,
            "recommend_new_1tx_contract_entrypoint": rec_1tx,
            "recommendation_rationale": rationale,
        },
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _build_reth_dual_deep_2tx_drill(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_dual_deep_2tx_drill`` fail-closed."""
    label = "reth_dual_deep_2tx_drill"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if any(
            raw.get(field) is not None
            for field in (
                "schema",
                "report_sha256",
                "real_state_only",
                "shadow_only",
                "raw_signed_tx_redacted",
                "provenance",
                "summary",
            )
        ):
            raise ValueError("conflicting reth_dual_deep_2tx_drill availability")
        return _empty_reth_dual_deep_2tx_drill()

    if raw.get("schema") != _DUAL_DEEP_2TX_DRILL_SCHEMA:
        raise ValueError(f"{label}.schema must be {_DUAL_DEEP_2TX_DRILL_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    if raw.get("real_state_only") is not False:
        raise ValueError(f"{label}.real_state_only must be false")
    if raw.get("shadow_only") is not True:
        raise ValueError(f"{label}.shadow_only must be true")
    if raw.get("raw_signed_tx_redacted") is not True:
        raise ValueError(f"{label}.raw_signed_tx_redacted must be true")

    prov = raw.get("provenance")
    plabel = f"{label}.provenance"
    if not isinstance(prov, dict) or set(prov) != _DUAL_DEEP_2TX_PROVENANCE_KEYS:
        raise ValueError(f"{plabel} must carry exact provenance keys")
    if _req_nonneg_int(prov, "chain_id", plabel) != 1:
        raise ValueError(f"{plabel}.chain_id must be 1")
    hardfork = prov.get("hardfork")
    if type(hardfork) is not str or hardfork not in _WHALE_OSAKA_DRILL_HARDFORKS:
        raise ValueError(f"{plabel}.hardfork invalid")
    anvil_backend = prov.get("anvil_backend")
    if type(anvil_backend) is not str or anvil_backend not in _WHALE_OSAKA_DRILL_BACKENDS:
        raise ValueError(f"{plabel}.anvil_backend invalid")
    fork_block = _req_nonneg_int(prov, "fork_block_number", plabel)
    state_block = _req_nonneg_int(prov, "state_block_number", plabel)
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
    p_ek = str(prov["ekubo_direct_pool_id"])
    p_ws1 = str(prov["wsteth_leg1_pool_id"])
    p_ws2 = str(prov["wsteth_leg2_pool_id"])
    if prov.get("pool_disjointness_verified") is not True or len({p_ek, p_ws1, p_ws2}) != 3:
        raise ValueError(f"{plabel} pool disjointness proof invalid")
    exec_bf_s = _req_pos_uint_str(prov, "execution_base_fee_wei", plabel)
    rate_s = _req_pos_uint_str(prov, "exchange_rate_wad", plabel)
    bribe_bps = _req_bps_int(prov, "bribe_share_bps", plabel)
    cf_1tx_gas = _req_nonneg_int(prov, "counterfactual_1tx_gas_estimate", plabel)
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

    s = raw.get("summary")
    slabel = f"{label}.summary"
    if not isinstance(s, dict) or set(s) != _DUAL_DEEP_2TX_SUMMARY_KEYS:
        raise ValueError(f"{slabel} must carry exact summary keys")

    all_passed = _req_bool(s, "all_surges_passed", slabel)
    all_inv = _req_bool(s, "all_invariants_passed", slabel)
    surge_cnt = _req_nonneg_int(s, "surge_count", slabel)
    bf_cnt = _req_nonneg_int(s, "base_fee_count", slabel)
    tot_cells = _req_nonneg_int(s, "total_cells", slabel)
    passed_cnt = _req_nonneg_int(s, "surges_passed_count", slabel)
    dual_exec = _req_nonneg_int(s, "dual_splits_executed_count", slabel)
    dual_pass = _req_nonneg_int(s, "dual_splits_passed_count", slabel)
    all_zres = _req_bool(s, "all_zero_wei_residuals", slabel)
    all_disj = _req_bool(s, "all_pool_disjointness_verified", slabel)
    all_same = _req_bool(s, "all_same_block_verified", slabel)
    all_two = _req_bool(s, "all_two_tokens_burned_verified", slabel)
    dual_wins = _req_nonneg_int(s, "dual_2tx_wins_count", slabel)
    max_gain_s = _req_uint_str(s, "max_dual_2tx_gain_vs_best_single_wei", slabel)
    s_cf_gas = _req_nonneg_int(s, "counterfactual_1tx_gas_estimate", slabel)
    max_cf_sav_s = _req_uint_str(s, "max_counterfactual_1tx_gas_savings_wei", slabel)

    if (
        surge_cnt != len(surges_ints)
        or bf_cnt != len(bfs_ints)
        or tot_cells != surge_cnt * bf_cnt
        or passed_cnt > surge_cnt
        or dual_pass > dual_exec
        or dual_exec > surge_cnt
        or all_passed is not (passed_cnt == surge_cnt)
        or (dual_exec == 0 and (all_same or all_two))
        or all_inv is not (all_passed and all_zres and all_disj and all_same and all_two)
        or s.get("counterfactual_only") is not True
        or s_cf_gas != cf_1tx_gas
    ):
        raise ValueError(f"{slabel} summary invariant mismatch")

    w_counts = s.get("winner_counts_by_strategy")
    if not isinstance(w_counts, dict) or set(w_counts) != _DUAL_DEEP_2TX_WINNERS:
        raise ValueError(f"{slabel}.winner_counts_by_strategy invalid keys")
    w_counts_out = {
        k: _req_nonneg_int(w_counts, k, f"{slabel}.winner_counts_by_strategy")
        for k in sorted(w_counts)
    }
    if (
        sum(w_counts_out.values()) != tot_cells
        or w_counts_out["dual_deep_sequential_2tx"] != dual_wins
    ):
        raise ValueError(f"{slabel}.winner_counts_by_strategy totals mismatch")

    fc = s.get("first_2tx_crossover_surge_eth_wei_by_base_fee")
    if not isinstance(fc, dict) or set(fc) != set(raw_bfs):
        raise ValueError(
            f"{slabel}.first_2tx_crossover_surge_eth_wei_by_base_fee keys must match base_fees_wei"
        )
    surge_str_set = set(raw_surges)
    fc_non_null = 0
    for fv in fc.values():
        if fv is not None:
            if type(fv) is not str or fv not in surge_str_set:
                raise ValueError(f"{slabel} crossover surge must be in surge_deposits_eth_wei")
            fc_non_null += 1
    if (dual_wins == 0 and fc_non_null > 0) or (dual_wins > 0 and fc_non_null == 0):
        raise ValueError(f"{slabel} crossover map conflicts with dual_2tx_wins_count")

    raw_gas_rows = s.get("measured_gas_by_surge")
    if not isinstance(raw_gas_rows, list) or len(raw_gas_rows) != surge_cnt:
        raise ValueError(f"{slabel}.measured_gas_by_surge length mismatch")
    gas_rows_out: list[dict[str, Any]] = []
    counted_dual_exec = 0
    for idx, (grow, exp_dep_s) in enumerate(zip(raw_gas_rows, raw_surges, strict=True), 1):
        glabel = f"{slabel}.measured_gas_by_surge[{idx - 1}]"
        if not isinstance(grow, dict) or set(grow) != _DUAL_DEEP_2TX_MEASURED_GAS_KEYS:
            raise ValueError(f"{glabel} invalid keys")
        if (
            grow.get("surge_id") != f"surge_{idx:02d}"
            or grow.get("synthetic_surge_deposit_eth_wei") != exp_dep_s
        ):
            raise ValueError(f"{glabel} surge_id or deposit mismatch")
        ek_g = _req_nonneg_int(grow, "ekubo_1tx_gas_used", glabel)
        ws_g = _req_nonneg_int(grow, "wsteth_1tx_gas_used", glabel)
        t1_g = _req_nonneg_int(grow, "dual_2tx_tx1_gas_used", glabel)
        t2_g = _req_nonneg_int(grow, "dual_2tx_tx2_gas_used", glabel)
        cb_g = _req_nonneg_int(grow, "dual_2tx_combined_gas_used", glabel)
        d_ex = _req_bool(grow, "dual_split_executed", glabel)
        if cb_g != t1_g + t2_g:
            raise ValueError(f"{glabel}.dual_2tx_combined_gas_used mismatch")
        if d_ex:
            counted_dual_exec += 1
            if t1_g < _WHALE_OSAKA_DRILL_MIN_TX_GAS or t2_g < _WHALE_OSAKA_DRILL_MIN_TX_GAS:
                raise ValueError(f"{glabel} executed 2-tx gas below minimum")
        elif t1_g != 0 or t2_g != 0 or cb_g != 0:
            raise ValueError(f"{glabel} skipped 2-tx gas must be 0")
        gas_rows_out.append(
            {
                "surge_id": f"surge_{idx:02d}",
                "synthetic_surge_deposit_eth_wei": exp_dep_s,
                "ekubo_1tx_gas_used": ek_g,
                "wsteth_1tx_gas_used": ws_g,
                "dual_2tx_tx1_gas_used": t1_g,
                "dual_2tx_tx2_gas_used": t2_g,
                "dual_2tx_combined_gas_used": cb_g,
                "dual_split_executed": d_ex,
            }
        )
    if counted_dual_exec != dual_exec:
        raise ValueError(
            f"{slabel}.measured_gas_by_surge conflicts with dual_splits_executed_count"
        )

    return {
        "available": True,
        "schema": _DUAL_DEEP_2TX_DRILL_SCHEMA,
        "report_sha256": report_sha256,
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
            "ekubo_direct_pool_id": p_ek,
            "wsteth_leg1_pool_id": p_ws1,
            "wsteth_leg2_pool_id": p_ws2,
            "pool_disjointness_verified": True,
            "surge_deposits_eth_wei": list(raw_surges),
            "base_fees_wei": list(raw_bfs),
            "bribe_share_bps": bribe_bps,
            "counterfactual_1tx_gas_estimate": cf_1tx_gas,
            "counterfactual_only": True,
        },
        "summary": {
            "all_surges_passed": all_passed,
            "all_invariants_passed": all_inv,
            "surge_count": surge_cnt,
            "base_fee_count": bf_cnt,
            "total_cells": tot_cells,
            "surges_passed_count": passed_cnt,
            "dual_splits_executed_count": dual_exec,
            "dual_splits_passed_count": dual_pass,
            "all_zero_wei_residuals": all_zres,
            "all_pool_disjointness_verified": all_disj,
            "all_same_block_verified": all_same,
            "all_two_tokens_burned_verified": all_two,
            "dual_2tx_wins_count": dual_wins,
            "winner_counts_by_strategy": w_counts_out,
            "first_2tx_crossover_surge_eth_wei_by_base_fee": dict(fc),
            "max_dual_2tx_gain_vs_best_single_wei": max_gain_s,
            "counterfactual_1tx_gas_estimate": cf_1tx_gas,
            "counterfactual_only": True,
            "max_counterfactual_1tx_gas_savings_wei": max_cf_sav_s,
            "measured_gas_by_surge": gas_rows_out,
        },
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _build_reth_wsteth_pools_snapshot(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_wsteth_pools_snapshot`` fail-closed."""
    label = "reth_wsteth_pools_snapshot"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if any(
            raw.get(field) is not None
            for field in (
                "schema",
                "report_sha256",
                "chain_id",
                "shadow_only",
                "block_number",
                "block_hash",
                "max_ticks_per_pool",
                "provenance",
                "summary",
            )
        ):
            raise ValueError("conflicting reth_wsteth_pools_snapshot availability")
        return _empty_reth_wsteth_pools_snapshot()

    if raw.get("schema") != _WSTETH_POOLS_SNAPSHOT_SCHEMA:
        raise ValueError(f"{label}.schema must be {_WSTETH_POOLS_SNAPSHOT_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    if _req_nonneg_int(raw, "chain_id", label) != 1:
        raise ValueError(f"{label}.chain_id must be 1")
    if raw.get("shadow_only") is not True:
        raise ValueError(f"{label}.shadow_only must be true")
    block_number = _req_nonneg_int(raw, "block_number", label)
    if block_number < 1:
        raise ValueError(f"{label}.block_number must be >= 1")
    block_hash = raw.get("block_hash")
    if (
        type(block_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(block_hash) is None
        or block_hash == _DEPOSIT_PROBE_ZERO_HASH32
    ):
        raise ValueError(f"{label}.block_hash must be non-zero lowercase 32-byte hex")
    max_ticks = _req_nonneg_int(raw, "max_ticks_per_pool", label)
    if not (1 <= max_ticks <= _WSTETH_POOLS_SNAPSHOT_MAX_TICKS):
        raise ValueError(f"{label}.max_ticks_per_pool out of bounds")

    prov = raw.get("provenance")
    plabel = f"{label}.provenance"
    if not isinstance(prov, dict) or set(prov) != _WSTETH_POOLS_SNAPSHOT_PROVENANCE_KEYS:
        raise ValueError(f"{plabel} must carry exact provenance keys")
    if _req_nonneg_int(prov, "chain_id", plabel) != 1:
        raise ValueError(f"{plabel}.chain_id must be 1")
    rpc_url = prov.get("rpc_url_redacted")
    if (
        type(rpc_url) is not str
        or not rpc_url.startswith("https://")
        or any(ch.isspace() or ch in "?#@" for ch in rpc_url)
    ):
        raise ValueError(f"{plabel}.rpc_url_redacted invalid")
    req_tag = prov.get("block_tag_requested")
    if type(req_tag) is not str or (
        req_tag != "latest" and _WSTETH_POOLS_SNAPSHOT_HEX_QTY_RE.fullmatch(req_tag) is None
    ):
        raise ValueError(f"{plabel}.block_tag_requested invalid")
    parent_hash = prov.get("parent_hash")
    if (
        prov.get("block_number") != block_number
        or type(prov.get("block_number")) is not int
        or prov.get("block_hash") != block_hash
        or type(parent_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(parent_hash) is None
        or parent_hash == _DEPOSIT_PROBE_ZERO_HASH32
    ):
        raise ValueError(f"{plabel} block binding mismatch")
    block_ts = _req_nonneg_int(prov, "block_timestamp", plabel)
    if block_ts < 1:
        raise ValueError(f"{plabel}.block_timestamp must be >= 1")
    base_fee_s = _req_uint_str(prov, "base_fee_per_gas_wei", plabel)
    rate_s = _req_pos_uint_str(prov, "exchange_rate_wad", plabel)
    rate_i = int(rate_s, 10)
    words_per_pool = _req_nonneg_int(prov, "words_per_pool", plabel)
    req_max_ticks = _req_nonneg_int(prov, "requested_max_ticks_per_pool", plabel)
    ekubo_steps = _req_nonneg_int(prov, "ekubo_steps", plabel)
    if (
        not (1 <= words_per_pool <= _WSTETH_POOLS_SNAPSHOT_MAX_WORDS)
        or not (1 <= req_max_ticks <= _WSTETH_POOLS_SNAPSHOT_MAX_TICKS)
        or not (1 <= ekubo_steps <= _WSTETH_POOLS_SNAPSHOT_MAX_EKUBO_STEPS)
    ):
        raise ValueError(f"{plabel} discovery bounds invalid")
    subcalls = prov.get("subcall_counts")
    if not isinstance(subcalls, dict) or set(subcalls) != _WSTETH_POOLS_SNAPSHOT_SUBCALL_KEYS:
        raise ValueError(f"{plabel}.subcall_counts invalid keys")
    pass1_sc = _req_nonneg_int(subcalls, "pass1_state", f"{plabel}.subcall_counts")
    pass2_sc = _req_nonneg_int(subcalls, "pass2_bitmap", f"{plabel}.subcall_counts")
    pass3_sc = _req_nonneg_int(subcalls, "pass3_ticks", f"{plabel}.subcall_counts")
    if pass1_sc != _WSTETH_POOLS_SNAPSHOT_PASS1_SUBCALLS:
        raise ValueError(f"{plabel}.subcall_counts.pass1_state mismatch")
    reqs_used = _req_nonneg_int(prov, "requests_used", plabel)
    max_reqs = _req_nonneg_int(prov, "max_requests", plabel)
    rpc_cost = _req_nonneg_int(prov, "rpc_cost_usd_micros", plabel)
    ev_cnt = _req_nonneg_int(prov, "evidence_count", plabel)
    ev_sha = _req_sha256(prov, "evidence_digest_sha256", plabel)
    if (
        reqs_used != _WSTETH_POOLS_SNAPSHOT_REQUIRED_REQS
        or not (reqs_used <= max_reqs <= _WSTETH_POOLS_SNAPSHOT_MAX_REQS)
        or rpc_cost != 0
        or ev_cnt != reqs_used
    ):
        raise ValueError(f"{plabel} request budget/cost/evidence invariants failed")

    s = raw.get("summary")
    slabel = f"{label}.summary"
    if not isinstance(s, dict) or set(s) != _WSTETH_POOLS_SNAPSHOT_SUMMARY_KEYS:
        raise ValueError(f"{slabel} must carry exact summary keys")
    if s.get("ekubo_pool_usable") is not True:
        raise ValueError(f"{slabel}.ekubo_pool_usable must be true")
    ek_tick = s.get("ekubo_active_tick")
    if type(ek_tick) is not int or not (
        _WSTETH_POOLS_SNAPSHOT_EKUBO_MIN_TICK <= ek_tick < _WSTETH_POOLS_SNAPSHOT_EKUBO_MAX_TICK
    ):
        raise ValueError(f"{slabel}.ekubo_active_tick out of bounds")
    ek_liq = _req_uint_str(s, "ekubo_active_liquidity", slabel)
    ek_probed = _req_nonneg_int(s, "ekubo_ticks_probed", slabel)
    ek_init = _req_nonneg_int(s, "ekubo_initialized_ticks_found", slabel)
    if ek_probed > ekubo_steps or ek_init > ek_probed or max_ticks != max(req_max_ticks, ek_probed):
        raise ValueError(f"{slabel} Ekubo tick count invariants failed")

    bm_raw = s.get("univ4_bitmap_summary")
    if not isinstance(bm_raw, dict) or set(bm_raw) != set(_WSTETH_POOLS_SNAPSHOT_UNIV4_SPECS):
        raise ValueError(f"{slabel}.univ4_bitmap_summary must contain exact canonical UniV4 pools")
    bm_out: dict[str, dict[str, Any]] = {}
    usable_v4_cnt = 0
    total_words_scanned = 0
    total_disc = 0
    total_fetched = 0
    usable_v4_pids: set[str] = set()
    for pid in sorted(_WSTETH_POOLS_SNAPSHOT_UNIV4_SPECS):
        exp_venue, exp_spacing = _WSTETH_POOLS_SNAPSHOT_UNIV4_SPECS[pid]
        blabel = f"{slabel}.univ4_bitmap_summary[{pid}]"
        bm = bm_raw[pid]
        if not isinstance(bm, dict) or set(bm) != _WSTETH_POOLS_SNAPSHOT_BITMAP_KEYS:
            raise ValueError(f"{blabel} invalid keys")
        if bm.get("venue") != exp_venue or bm.get("tick_spacing") != exp_spacing:
            raise ValueError(f"{blabel} venue/tick_spacing mismatch")
        usable = _req_bool(bm, "usable", blabel)
        act_tick = bm.get("active_tick")
        act_liq = _req_uint_str(bm, "active_liquidity", blabel)
        w_scanned = _req_nonneg_int(bm, "words_scanned", blabel)
        init_in_win = _req_nonneg_int(bm, "total_initialized_ticks_in_window", blabel)
        t_fetched = _req_nonneg_int(bm, "ticks_fetched", blabel)
        win_start = bm.get("window_start_tick")
        win_end = bm.get("window_end_tick")
        if t_fetched > init_in_win or t_fetched > req_max_ticks:
            raise ValueError(f"{blabel} ticks_fetched exceeds discovered or max_ticks")
        if usable:
            usable_v4_cnt += 1
            usable_v4_pids.add(pid)
            if (
                type(act_tick) is not int
                or not (
                    _WSTETH_POOLS_SNAPSHOT_UNIV4_MIN_TICK
                    <= act_tick
                    < _WSTETH_POOLS_SNAPSHOT_UNIV4_MAX_TICK
                )
                or w_scanned > words_per_pool
                or type(win_start) is not int
                or not (
                    _WSTETH_POOLS_SNAPSHOT_UNIV4_MIN_TICK
                    <= win_start
                    <= _WSTETH_POOLS_SNAPSHOT_UNIV4_MAX_TICK
                )
            ):
                raise ValueError(f"{blabel} usable pool bitmap bounds invalid")
            if w_scanned > 0:
                if type(win_end) is not int or not (
                    _WSTETH_POOLS_SNAPSHOT_UNIV4_MIN_TICK <= win_end <= win_start
                ):
                    raise ValueError(f"{blabel}.window_end_tick invalid")
            elif win_end is not None:
                raise ValueError(f"{blabel}.window_end_tick must be null when words_scanned=0")
        else:
            if (
                (act_tick is not None and type(act_tick) is not int)
                or w_scanned != 0
                or init_in_win != 0
                or t_fetched != 0
                or win_start is not None
                or win_end is not None
            ):
                raise ValueError(f"{blabel} unusable pool carries non-empty bitmap stats")
        total_words_scanned += w_scanned
        total_disc += init_in_win
        total_fetched += t_fetched
        bm_out[pid] = {
            "venue": exp_venue,
            "usable": usable,
            "tick_spacing": exp_spacing,
            "active_tick": act_tick,
            "active_liquidity": act_liq,
            "words_scanned": w_scanned,
            "total_initialized_ticks_in_window": init_in_win,
            "ticks_fetched": t_fetched,
            "window_start_tick": win_start,
            "window_end_tick": win_end,
        }

    v4_usable_reported = _req_nonneg_int(s, "univ4_usable_pool_count", slabel)
    disc_reported = _req_nonneg_int(s, "total_univ4_initialized_ticks_discovered", slabel)
    fetched_reported = _req_nonneg_int(s, "total_univ4_ticks_fetched", slabel)
    if (
        usable_v4_cnt < 1
        or v4_usable_reported != usable_v4_cnt
        or disc_reported != total_disc
        or fetched_reported != total_fetched
        or pass2_sc != 2 + total_words_scanned
        or pass3_sc != 2 + total_fetched + (1 if ek_probed else 0)
    ):
        raise ValueError(f"{slabel} UniV4 bitmap / subcall count totals mismatch")

    sizes_raw = s.get("sample_quote_sizes_reth_wei")
    if sizes_raw != list(_WSTETH_POOLS_SNAPSHOT_SAMPLE_SIZES):
        raise ValueError(f"{slabel}.sample_quote_sizes_reth_wei mismatch")

    ladder_raw = s.get("sample_quote_ladder")
    if not isinstance(ladder_raw, list) or len(ladder_raw) != len(
        _WSTETH_POOLS_SNAPSHOT_SAMPLE_SIZES
    ):
        raise ValueError(f"{slabel}.sample_quote_ladder length mismatch")
    ladder_out: list[dict[str, Any]] = []
    quoted_sizes: list[str] = []
    for idx, (row, exp_size_s) in enumerate(
        zip(ladder_raw, _WSTETH_POOLS_SNAPSHOT_SAMPLE_SIZES, strict=True)
    ):
        rlabel = f"{slabel}.sample_quote_ladder[{idx}]"
        if not isinstance(row, dict) or set(row) != _WSTETH_POOLS_SNAPSHOT_LADDER_KEYS:
            raise ValueError(f"{rlabel} invalid keys")
        if row.get("reth_out_wei") != exp_size_s:
            raise ValueError(f"{rlabel}.reth_out_wei mismatch")
        status = _req_clean_nonempty_str(row.get("status"), f"{rlabel}.status")
        l1_cross = _req_nonneg_int(row, "leg1_ticks_crossed", rlabel)
        l2_cross = _req_nonneg_int(row, "leg2_ticks_crossed", rlabel)
        tot_cross = _req_nonneg_int(row, "total_ticks_crossed", rlabel)
        if status == "quoted":
            sel_pid = row.get("selected_v4_pool_id")
            sel_venue = row.get("selected_v4_venue")
            if (
                type(sel_pid) is not str
                or sel_pid not in usable_v4_pids
                or sel_venue != _WSTETH_POOLS_SNAPSHOT_UNIV4_SPECS[sel_pid][0]
            ):
                raise ValueError(f"{rlabel} selected_v4 pool/venue invalid")
            eth_in_s = _req_pos_uint_str(row, "eth_in_wei", rlabel)
            wsteth_s = _req_pos_uint_str(row, "wsteth_intermediate_wei", rlabel)
            eff_wad_s = _req_pos_uint_str(row, "effective_eth_per_reth_wad", rlabel)
            eth_red_s = _req_pos_uint_str(row, "eth_redeemed_wei", rlabel)
            spread_s = _req_signed_int_str(row, "gross_spread_wei", rlabel)
            spread_bps = row.get("gross_spread_bps")
            if type(spread_bps) is not int:
                raise ValueError(f"{rlabel}.gross_spread_bps must be strict int")
            size_i = int(exp_size_s, 10)
            eth_in_i = int(eth_in_s, 10)
            exp_red_i = (size_i * rate_i) // _DEPOSIT_PROBE_WAD
            exp_spread_i = exp_red_i - eth_in_i
            exp_bps_i = (exp_spread_i * _BPS_DENOM) // eth_in_i
            if (
                int(eth_red_s, 10) != exp_red_i
                or int(spread_s, 10) != exp_spread_i
                or spread_bps != exp_bps_i
                or tot_cross != l1_cross + l2_cross
            ):
                raise ValueError(f"{rlabel} quote arithmetic or ticks_crossed mismatch")
            quoted_sizes.append(exp_size_s)
            ladder_out.append(
                {
                    "reth_out_wei": exp_size_s,
                    "status": "quoted",
                    "selected_v4_pool_id": sel_pid,
                    "selected_v4_venue": sel_venue,
                    "eth_in_wei": eth_in_s,
                    "wsteth_intermediate_wei": wsteth_s,
                    "effective_eth_per_reth_wad": eff_wad_s,
                    "eth_redeemed_wei": eth_red_s,
                    "gross_spread_wei": spread_s,
                    "gross_spread_bps": spread_bps,
                    "leg1_ticks_crossed": l1_cross,
                    "leg2_ticks_crossed": l2_cross,
                    "total_ticks_crossed": tot_cross,
                }
            )
        else:
            if (
                any(
                    row.get(k) is not None
                    for k in (
                        "selected_v4_pool_id",
                        "selected_v4_venue",
                        "eth_in_wei",
                        "wsteth_intermediate_wei",
                        "effective_eth_per_reth_wad",
                        "eth_redeemed_wei",
                        "gross_spread_wei",
                        "gross_spread_bps",
                    )
                )
                or l1_cross != 0
                or l2_cross != 0
                or tot_cross != 0
            ):
                raise ValueError(f"{rlabel} unquoted row carries quoted fields")
            ladder_out.append(
                {
                    "reth_out_wei": exp_size_s,
                    "status": status,
                    "selected_v4_pool_id": None,
                    "selected_v4_venue": None,
                    "eth_in_wei": None,
                    "wsteth_intermediate_wei": None,
                    "effective_eth_per_reth_wad": None,
                    "eth_redeemed_wei": None,
                    "gross_spread_wei": None,
                    "gross_spread_bps": None,
                    "leg1_ticks_crossed": 0,
                    "leg2_ticks_crossed": 0,
                    "total_ticks_crossed": 0,
                }
            )

    quoted_cnt = _req_nonneg_int(s, "sample_ladder_quoted_count", slabel)
    max_quoted = s.get("max_sample_quoted_reth_wei")
    exp_max_quoted = quoted_sizes[-1] if quoted_sizes else None
    if quoted_cnt != len(quoted_sizes) or max_quoted != exp_max_quoted:
        raise ValueError(f"{slabel} sample ladder quoted summary mismatch")

    return {
        "available": True,
        "schema": _WSTETH_POOLS_SNAPSHOT_SCHEMA,
        "report_sha256": report_sha256,
        "chain_id": 1,
        "shadow_only": True,
        "block_number": block_number,
        "block_hash": block_hash,
        "max_ticks_per_pool": max_ticks,
        "provenance": {
            "chain_id": 1,
            "rpc_url_redacted": rpc_url,
            "block_tag_requested": req_tag,
            "block_number": block_number,
            "block_hash": block_hash,
            "parent_hash": parent_hash,
            "block_timestamp": block_ts,
            "base_fee_per_gas_wei": base_fee_s,
            "exchange_rate_wad": rate_s,
            "words_per_pool": words_per_pool,
            "requested_max_ticks_per_pool": req_max_ticks,
            "ekubo_steps": ekubo_steps,
            "subcall_counts": {
                "pass1_state": pass1_sc,
                "pass2_bitmap": pass2_sc,
                "pass3_ticks": pass3_sc,
            },
            "requests_used": reqs_used,
            "max_requests": max_reqs,
            "rpc_cost_usd_micros": 0,
            "evidence_count": ev_cnt,
            "evidence_digest_sha256": ev_sha,
        },
        "summary": {
            "ekubo_pool_usable": True,
            "ekubo_active_tick": ek_tick,
            "ekubo_active_liquidity": ek_liq,
            "ekubo_ticks_probed": ek_probed,
            "ekubo_initialized_ticks_found": ek_init,
            "univ4_usable_pool_count": usable_v4_cnt,
            "univ4_bitmap_summary": bm_out,
            "total_univ4_initialized_ticks_discovered": total_disc,
            "total_univ4_ticks_fetched": total_fetched,
            "sample_quote_sizes_reth_wei": list(_WSTETH_POOLS_SNAPSHOT_SAMPLE_SIZES),
            "sample_quote_ladder": ladder_out,
            "sample_ladder_quoted_count": quoted_cnt,
            "max_sample_quoted_reth_wei": exp_max_quoted,
        },
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _saturn_cal_safe_utc(ts_s: int, label: str) -> str:
    if ts_s < 1 or ts_s > 253_402_300_799:
        raise ValueError(f"{label} timestamp out of ISO-8601 UTC range")
    return format_utc_timestamp(ts_s)


def _saturn_cal_next_unlock_sort_key(row: dict[str, Any]) -> tuple[int, int, int, str]:
    state = str(row["lifecycle_state"])
    if state == _SATURN_CAL_STATE_UNLOCKED_CALLABLE:
        tier = 0
    elif state == _SATURN_CAL_STATE_AWAITING_PROOF:
        tier = 1
    elif row["seconds_until_unlock"] is not None:
        tier = 2
    else:
        tier = 3
    secs = row["seconds_until_unlock"]
    secs_key = 0 if tier in (0, 1) else (_BEACON_COUNTDOWN_NONE_SECS if secs is None else int(secs))
    return (
        tier,
        secs_key,
        -int(str(row["pending_protocol_share_eth_wei"]), 10),
        str(row["address"]),
    )


def _validate_saturn_cal_transitions(
    raw_tr: Any,
    *,
    prev_sha: str | None,
    prev_head_slot: int | None,
    prev_head_ts: int | None,
    prev_exit_blk: int | None,
    head_slot: int,
    head_ts: int,
    exit_blk: int,
    megapools_by_addr: dict[str, dict[str, Any]],
    label: str,
) -> dict[str, Any] | None:
    if prev_sha is None:
        if raw_tr is not None:
            raise ValueError(f"{label} must be null when previous_calendar_sha256 is null")
        return None
    if (
        prev_head_slot is None
        or prev_head_ts is None
        or prev_exit_blk is None
        or not isinstance(raw_tr, dict)
        or set(raw_tr) != _SATURN_CAL_TRANSITIONS_KEYS
    ):
        raise ValueError(f"{label} invalid keys or missing previous provenance")

    elapsed_slots = _req_nonneg_int(raw_tr, "elapsed_slots", label)
    elapsed_secs = _req_nonneg_int(raw_tr, "elapsed_seconds", label)
    elapsed_blks = _req_nonneg_int(raw_tr, "elapsed_execution_blocks", label)
    if (
        raw_tr.get("previous_calendar_sha256") != prev_sha
        or raw_tr.get("previous_head_slot") != prev_head_slot
        or type(raw_tr.get("previous_head_slot")) is not int
        or raw_tr.get("current_head_slot") != head_slot
        or type(raw_tr.get("current_head_slot")) is not int
        or elapsed_slots != head_slot - prev_head_slot
        or elapsed_secs != head_ts - prev_head_ts
        or elapsed_secs != elapsed_slots * _BEACON_COUNTDOWN_SECONDS_PER_SLOT
        or elapsed_blks != exit_blk - prev_exit_blk
    ):
        raise ValueError(f"{label} slot/time/block elapsed invariants failed")
    tot_delta_s = _req_signed_int_str(raw_tr, "total_protocol_share_delta_wei", label)
    locked_delta_s = _req_signed_int_str(raw_tr, "total_locked_protocol_share_delta_wei", label)
    drift_detected = _req_bool(raw_tr, "countdown_drift_detected", label)

    raw_sc = raw_tr.get("state_changes")
    raw_ready = raw_tr.get("newly_ready_for_final_balance_validators")
    raw_unlk = raw_tr.get("newly_unlocked_megapools")
    raw_slash = raw_tr.get("newly_slashed_validators")
    raw_add = raw_tr.get("added_megapools")
    raw_rem = raw_tr.get("removed_megapools")
    raw_drifts = raw_tr.get("countdown_drifts")
    if (
        not isinstance(raw_sc, list)
        or not isinstance(raw_ready, list)
        or not isinstance(raw_unlk, list)
        or not isinstance(raw_slash, list)
        or not isinstance(raw_add, list)
        or not isinstance(raw_rem, list)
        or not isinstance(raw_drifts, list)
    ):
        raise ValueError(f"{label} list fields must be lists")

    prev_sc_addr: str | None = None
    expected_unlocked: list[str] = []
    sc_out: list[dict[str, str]] = []
    for sc in raw_sc:
        if not isinstance(sc, dict) or set(sc) != _SATURN_CAL_STATE_CHANGE_KEYS:
            raise ValueError(f"{label}.state_changes entry invalid")
        mp = sc["megapool"]
        frm = sc["from_state"]
        to = sc["to_state"]
        if (
            type(mp) is not str
            or _DEPOSIT_PROBE_ADDR_RE.fullmatch(mp) is None
            or mp not in megapools_by_addr
            or (prev_sc_addr is not None and not (prev_sc_addr < mp))
            or type(frm) is not str
            or frm not in _SATURN_CAL_LIFECYCLE_SET
            or type(to) is not str
            or to not in _SATURN_CAL_LIFECYCLE_SET
            or frm == to
            or to != megapools_by_addr[mp]["lifecycle_state"]
        ):
            raise ValueError(f"{label}.state_changes semantic mismatch")
        if frm in _SATURN_CAL_LOCKED_STATES and to in _SATURN_CAL_UNLOCKED_STATES:
            expected_unlocked.append(mp)
        prev_sc_addr = mp
        sc_out.append({"megapool": mp, "from_state": frm, "to_state": to})

    if raw_unlk != expected_unlocked:
        raise ValueError(f"{label}.newly_unlocked_megapools mismatch")

    ev_lists_out: list[list[dict[str, Any]]] = []
    for ev_name, ev_list, mp_count_key in (
        (
            "newly_ready_for_final_balance_validators",
            raw_ready,
            "validators_ready_for_final_balance",
        ),
        ("newly_slashed_validators", raw_slash, "slashed_validator_count"),
    ):
        prev_ev_key: tuple[str, int, str] | None = None
        counts_by_mp: Counter[str] = Counter()
        cleaned: list[dict[str, Any]] = []
        for ev in ev_list:
            if not isinstance(ev, dict) or set(ev) != _SATURN_CAL_VAL_EVENT_KEYS:
                raise ValueError(f"{label}.{ev_name} entry invalid")
            mp = ev["megapool"]
            vid = _req_nonneg_int(ev, "validator_id", f"{label}.{ev_name}")
            pk = ev["pubkey_hex"]
            b_idx = _req_nonneg_int(ev, "beacon_index", f"{label}.{ev_name}")
            v_st = ev["status"]
            w_s = _req_uint_str(ev, "withdrawable_epoch", f"{label}.{ev_name}")
            w_i = int(w_s, 10)
            if (
                type(mp) is not str
                or _DEPOSIT_PROBE_ADDR_RE.fullmatch(mp) is None
                or mp not in megapools_by_addr
                or vid >= megapools_by_addr[mp]["validator_count"]
                or type(pk) is not str
                or _SATURN_CAL_LOWER_PUBKEY48_RE.fullmatch(pk) is None
                or pk == _SATURN_CAL_ZERO_PUBKEY48
                or b_idx > _SATURN_CAL_JS_MAX_SAFE_INT
                or type(v_st) is not str
                or v_st not in _BEACON_COUNTDOWN_VAL_STATUSES
                or w_i > _SATURN_CAL_UINT64_MAX
                or (
                    w_i != _SATURN_CAL_FAR_FUTURE_EPOCH and w_i > _BEACON_COUNTDOWN_MAX_FINITE_EPOCH
                )
            ):
                raise ValueError(f"{label}.{ev_name} validator event invalid")
            ev_key = (mp, vid, pk)
            if prev_ev_key is not None and not (prev_ev_key < ev_key):
                raise ValueError(f"{label}.{ev_name} not strictly sorted")
            prev_ev_key = ev_key
            counts_by_mp[mp] += 1
            cleaned.append(
                {
                    "megapool": mp,
                    "validator_id": vid,
                    "pubkey_hex": pk,
                    "beacon_index": b_idx,
                    "status": v_st,
                    "withdrawable_epoch": w_s,
                }
            )
        for mp, cnt in counts_by_mp.items():
            if cnt > megapools_by_addr[mp][mp_count_key]:
                raise ValueError(f"{label}.{ev_name} exceeds megapool count")
        ev_lists_out.append(cleaned)

    sc_addrs = {item["megapool"] for item in sc_out}
    prev_add: str | None = None
    added_out: list[str] = []
    for addr in raw_add:
        if (
            type(addr) is not str
            or _DEPOSIT_PROBE_ADDR_RE.fullmatch(addr) is None
            or addr == _DEPOSIT_PROBE_ZERO_ADDR
            or addr not in megapools_by_addr
            or addr in sc_addrs
            or (prev_add is not None and not (prev_add < addr))
        ):
            raise ValueError(f"{label}.added_megapools invalid")
        prev_add = addr
        added_out.append(addr)
    added_set = set(added_out)

    prev_rem: str | None = None
    removed_out: list[str] = []
    for addr in raw_rem:
        if (
            type(addr) is not str
            or _DEPOSIT_PROBE_ADDR_RE.fullmatch(addr) is None
            or addr == _DEPOSIT_PROBE_ZERO_ADDR
            or addr in megapools_by_addr
            or (prev_rem is not None and not (prev_rem < addr))
        ):
            raise ValueError(f"{label}.removed_megapools invalid")
        prev_rem = addr
        removed_out.append(addr)

    prev_dr_addr: str | None = None
    drifts_out: list[dict[str, Any]] = []
    for dr in raw_drifts:
        if not isinstance(dr, dict) or set(dr) != _SATURN_CAL_DRIFT_KEYS:
            raise ValueError(f"{label}.countdown_drifts entry invalid")
        mp = dr["megapool"]
        p_ep = dr["previous_max_withdrawable_epoch"]
        c_ep = dr["current_max_withdrawable_epoch"]
        delta = dr["epoch_delta"]
        if (
            type(mp) is not str
            or _DEPOSIT_PROBE_ADDR_RE.fullmatch(mp) is None
            or mp not in megapools_by_addr
            or mp in added_set
            or (prev_dr_addr is not None and not (prev_dr_addr < mp))
            or megapools_by_addr[mp]["exiting_validator_count"] == 0
            or (
                p_ep is not None
                and (type(p_ep) is not int or p_ep < 0 or p_ep > _BEACON_COUNTDOWN_MAX_FINITE_EPOCH)
            )
            or (
                c_ep is not None
                and (type(c_ep) is not int or c_ep < 0 or c_ep > _BEACON_COUNTDOWN_MAX_FINITE_EPOCH)
            )
            or p_ep == c_ep
            or c_ep != megapools_by_addr[mp]["max_withdrawable_epoch"]
        ):
            raise ValueError(f"{label}.countdown_drifts semantic mismatch")
        exp_delta: int | None = None if p_ep is None or c_ep is None else c_ep - p_ep
        if delta != exp_delta or type(delta) is not type(exp_delta):
            raise ValueError(f"{label}.countdown_drifts epoch_delta mismatch")
        prev_dr_addr = mp
        drifts_out.append(
            {
                "megapool": mp,
                "previous_max_withdrawable_epoch": p_ep,
                "current_max_withdrawable_epoch": c_ep,
                "epoch_delta": exp_delta,
            }
        )

    if drift_detected is not bool(drifts_out):
        raise ValueError(f"{label}.countdown_drift_detected conflicts with countdown_drifts")

    return {
        "previous_calendar_sha256": prev_sha,
        "previous_head_slot": prev_head_slot,
        "current_head_slot": head_slot,
        "elapsed_slots": elapsed_slots,
        "elapsed_seconds": elapsed_secs,
        "elapsed_execution_blocks": elapsed_blks,
        "state_changes": sc_out,
        "newly_ready_for_final_balance_validators": ev_lists_out[0],
        "newly_unlocked_megapools": expected_unlocked,
        "newly_slashed_validators": ev_lists_out[1],
        "added_megapools": added_out,
        "removed_megapools": removed_out,
        "total_protocol_share_delta_wei": tot_delta_s,
        "total_locked_protocol_share_delta_wei": locked_delta_s,
        "countdown_drift_detected": drift_detected,
        "countdown_drifts": drifts_out,
    }


def _build_reth_saturn_unlock_calendar(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_saturn_unlock_calendar`` fail-closed."""
    label = "reth_saturn_unlock_calendar"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if any(
            raw.get(field) is not None
            for field in (
                "schema",
                "report_sha256",
                "chain_id",
                "shadow_only",
                "rpc_cost_usd_micros",
                "provenance",
                "parameters",
                "schedule",
                "summary",
                "megapools",
                "transitions",
            )
        ):
            raise ValueError("conflicting reth_saturn_unlock_calendar availability")
        return _empty_reth_saturn_unlock_calendar()

    if raw.get("schema") != _SATURN_UNLOCK_CALENDAR_SCHEMA:
        raise ValueError(f"{label}.schema must be {_SATURN_UNLOCK_CALENDAR_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    if _req_nonneg_int(raw, "chain_id", label) != 1:
        raise ValueError(f"{label}.chain_id must be 1")
    if raw.get("shadow_only") is not True:
        raise ValueError(f"{label}.shadow_only must be true")
    if _req_nonneg_int(raw, "rpc_cost_usd_micros", label) != 0:
        raise ValueError(f"{label}.rpc_cost_usd_micros must be 0")

    prov = raw.get("provenance")
    plabel = f"{label}.provenance"
    if not isinstance(prov, dict) or set(prov) != _SATURN_CAL_PROVENANCE_KEYS:
        raise ValueError(f"{plabel} must carry exact provenance keys")
    if (
        _req_nonneg_int(prov, "chain_id", plabel) != 1
        or _req_nonneg_int(prov, "rpc_cost_usd_micros", plabel) != 0
        or prov.get("exit_unlocks_schema") != _SATURN_EXIT_UNLOCKS_SCHEMA
        or prov.get("beacon_countdown_schema") != _BEACON_COUNTDOWN_SCHEMA
    ):
        raise ValueError(f"{plabel} chain/cost/upstream schemas invalid")
    exit_sha = _req_sha256(prov, "exit_unlocks_sha256", plabel)
    exit_blk = _req_nonneg_int(prov, "exit_unlocks_block_number", plabel)
    exit_hash = prov.get("exit_unlocks_block_hash")
    if (
        type(exit_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(exit_hash) is None
        or exit_hash == _DEPOSIT_PROBE_ZERO_HASH32
    ):
        raise ValueError(f"{plabel}.exit_unlocks_block_hash invalid")
    exit_ts = _req_nonneg_int(prov, "exit_unlocks_block_timestamp", plabel)
    if exit_ts < 1:
        raise ValueError(f"{plabel}.exit_unlocks_block_timestamp must be >= 1")
    exit_bf_s = _req_uint_str(prov, "exit_unlocks_base_fee_per_gas_wei", plabel)
    beacon_sha = _req_sha256(prov, "beacon_countdown_sha256", plabel)
    beacon_state_id = prov.get("beacon_state_id")
    if type(beacon_state_id) is not str or beacon_state_id not in _BEACON_COUNTDOWN_STATE_IDS:
        raise ValueError(f"{plabel}.beacon_state_id invalid")
    genesis_time = _req_nonneg_int(prov, "beacon_genesis_time", plabel)
    if (
        genesis_time != _BEACON_COUNTDOWN_GENESIS_TIME
        or prov.get("beacon_genesis_validators_root") != _BEACON_COUNTDOWN_GENESIS_ROOT
    ):
        raise ValueError(f"{plabel} Beacon genesis mismatch")
    beacon_src_exit_sha = _req_sha256(prov, "beacon_source_exit_unlocks_sha256", plabel)
    beacon_src_exit_blk = _req_nonneg_int(prov, "beacon_source_exit_unlocks_block_number", plabel)
    head_slot = _req_nonneg_int(prov, "beacon_head_slot", plabel)
    head_epoch = _req_nonneg_int(prov, "beacon_head_epoch", plabel)
    head_root = prov.get("beacon_head_root")
    head_ts = _req_nonneg_int(prov, "beacon_head_timestamp_s", plabel)
    head_utc = prov.get("beacon_head_utc")
    if (
        head_slot > _BEACON_COUNTDOWN_MAX_FINITE_EPOCH * _BEACON_COUNTDOWN_SLOTS_PER_EPOCH
        or head_epoch != head_slot // _BEACON_COUNTDOWN_SLOTS_PER_EPOCH
        or type(head_root) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(head_root) is None
        or head_root == _DEPOSIT_PROBE_ZERO_HASH32
        or head_ts != genesis_time + head_slot * _BEACON_COUNTDOWN_SECONDS_PER_SLOT
        or head_utc != _saturn_cal_safe_utc(head_ts, f"{plabel}.beacon_head_timestamp_s")
    ):
        raise ValueError(f"{plabel} Beacon head invariants failed")
    allow_indep = _req_bool(prov, "allow_independent_snapshots", plabel)
    strictly_linked = _req_bool(prov, "snapshots_strictly_linked", plabel)
    if strictly_linked:
        if beacon_src_exit_sha != exit_sha or beacon_src_exit_blk != exit_blk:
            raise ValueError(f"{plabel} strictly linked snapshots mismatch")
    elif not allow_indep:
        raise ValueError(f"{plabel} unlinked snapshots require allow_independent_snapshots=true")

    prev_schema = prov["previous_calendar_schema"]
    prev_sha_raw = prov["previous_calendar_sha256"]
    prev_head_slot_raw = prov["previous_head_slot"]
    prev_head_epoch_raw = prov["previous_head_epoch"]
    prev_head_ts_raw = prov["previous_head_timestamp_s"]
    prev_exit_blk_raw = prov["previous_exit_unlocks_block_number"]
    prev_core = (
        prev_schema,
        prev_sha_raw,
        prev_head_slot_raw,
        prev_head_epoch_raw,
        prev_head_ts_raw,
        prev_exit_blk_raw,
    )
    if all(item is None for item in prev_core):
        prev_sha: str | None = None
        prev_head_slot: int | None = None
        prev_head_epoch: int | None = None
        prev_head_ts: int | None = None
        prev_exit_blk: int | None = None
    elif all(item is not None for item in prev_core):
        if prev_schema != _SATURN_UNLOCK_CALENDAR_SCHEMA:
            raise ValueError(f"{plabel}.previous_calendar_schema invalid")
        prev_sha = _req_sha256(prov, "previous_calendar_sha256", plabel)
        prev_head_slot = _req_nonneg_int(prov, "previous_head_slot", plabel)
        prev_head_epoch = _req_nonneg_int(prov, "previous_head_epoch", plabel)
        prev_head_ts = _req_nonneg_int(prov, "previous_head_timestamp_s", plabel)
        prev_exit_blk = _req_nonneg_int(prov, "previous_exit_unlocks_block_number", plabel)
        if (
            prev_head_slot > head_slot
            or prev_head_epoch != prev_head_slot // _BEACON_COUNTDOWN_SLOTS_PER_EPOCH
            or prev_head_ts != genesis_time + prev_head_slot * _BEACON_COUNTDOWN_SECONDS_PER_SLOT
            or prev_exit_blk > exit_blk
        ):
            raise ValueError(f"{plabel} previous calendar provenance non-monotonic or invalid")
    else:
        raise ValueError(f"{plabel} partial previous_calendar provenance")

    params = raw.get("parameters")
    pmlabel = f"{label}.parameters"
    if not isinstance(params, dict) or set(params) != _SATURN_CAL_PARAMETERS_KEYS:
        raise ValueError(f"{pmlabel} must carry exact parameters keys")
    mp_1d_gas = _req_nonneg_int(params, "megapool_1d_gas", pmlabel)
    be_bps = _req_nonneg_int(params, "breakeven_spread_bps", pmlabel)
    proj_enabled = _req_bool(params, "accrual_projection_enabled", pmlabel)
    max_horizon_s = _req_nonneg_int(params, "max_projection_horizon_seconds", pmlabel)
    max_add_s = _req_uint_str(params, "max_projected_additional_eth_wei", pmlabel)
    max_add_wei = int(max_add_s, 10)
    if (
        not (_SATURN_CAL_MIN_MP_1D_GAS <= mp_1d_gas <= _SATURN_CAL_MAX_MP_1D_GAS)
        or be_bps != _SATURN_CAL_BREAKEVEN_SPREAD_BPS
        or max_horizon_s > _SATURN_CAL_MAX_PROJ_HORIZON_S
        or max_add_wei > _SATURN_CAL_MAX_PROJ_ADD_WEI
    ):
        raise ValueError(f"{pmlabel} parameter bounds failed")

    raw_mps = raw.get("megapools")
    if not isinstance(raw_mps, list) or len(raw_mps) > _BEACON_COUNTDOWN_MAX_MEGAPOOLS:
        raise ValueError(f"{label}.megapools must be a bounded list")

    mps_out: list[dict[str, Any]] = []
    megapools_by_addr: dict[str, dict[str, Any]] = {}
    seen_addrs: set[str] = set()
    prev_sort: tuple[int, int, int, str] | None = None
    for idx, row in enumerate(raw_mps):
        rlabel = f"{label}.megapools[{idx}]"
        if not isinstance(row, dict) or set(row) != _SATURN_CAL_MEGAPOOL_KEYS:
            raise ValueError(f"{rlabel} must carry exact megapool keys")
        addr = row["address"]
        node_addr = row["node_address"]
        ex_status = row["execution_watch_status"]
        bc_ready = row["beacon_unlock_readiness"]
        lc_state = row["lifecycle_state"]
        alert_lvl = row["alert_level"]
        poll_s = _req_nonneg_int(row, "recommended_poll_interval_s", rlabel)
        if (
            type(addr) is not str
            or _DEPOSIT_PROBE_ADDR_RE.fullmatch(addr) is None
            or addr == _DEPOSIT_PROBE_ZERO_ADDR
            or addr in seen_addrs
            or (
                node_addr is not None
                and (
                    type(node_addr) is not str
                    or _DEPOSIT_PROBE_ADDR_RE.fullmatch(node_addr) is None
                    or node_addr == _DEPOSIT_PROBE_ZERO_ADDR
                )
            )
            or type(ex_status) is not str
            or ex_status not in _SATURN_EXIT_UNLOCKS_STATUSES
            or (
                bc_ready is not None
                and (
                    type(bc_ready) is not str or bc_ready not in _BEACON_COUNTDOWN_READINESS_STATES
                )
            )
            or (strictly_linked and bc_ready is None)
            or type(lc_state) is not str
            or lc_state not in _SATURN_CAL_LIFECYCLE_SET
            or type(alert_lvl) is not str
            or alert_lvl not in _SATURN_CAL_ALERT_SET
            or poll_s < 1
        ):
            raise ValueError(f"{rlabel} identity/status/alert invalid")

        pending_s = _req_uint_str(row, "pending_protocol_share_eth_wei", rlabel)
        locked_s = _req_uint_str(row, "current_locked_protocol_share_eth_wei", rlabel)
        callable_s = _req_uint_str(row, "current_callable_protocol_share_eth_wei", rlabel)
        dist_s = _req_uint_str(row, "distributable_balance_wei", rlabel)
        eth_s = _req_uint_str(row, "eth_balance_wei", rlabel)
        vel_raw = row["protocol_share_per_1000_blocks_wei"]
        if vel_raw is not None and (
            type(vel_raw) is not str or _CANONICAL_SIGNED_INT_STR_RE.fullmatch(vel_raw) is None
        ):
            raise ValueError(f"{rlabel}.protocol_share_per_1000_blocks_wei invalid")
        proj_add_s = _req_uint_str(row, "projected_additional_protocol_share_wei", rlabel)
        proj_unlk_s = _req_uint_str(row, "projected_protocol_share_at_unlock_wei", rlabel)
        accrual = row["accrual_projection"]
        if not isinstance(accrual, dict) or set(accrual) != _SATURN_CAL_ACCRUAL_KEYS:
            raise ValueError(f"{rlabel}.accrual_projection invalid keys")
        if row.get("megapool_1d_gas") != mp_1d_gas or type(row.get("megapool_1d_gas")) is not int:
            raise ValueError(f"{rlabel}.megapool_1d_gas mismatch")
        be_wei_s = _req_uint_str(row, "current_breakeven_base_fee_wei", rlabel)
        be_gwei_x1000 = _req_nonneg_int(row, "current_breakeven_base_fee_gwei_x1000", rlabel)
        exiting_cnt = _req_nonneg_int(row, "exiting_validator_count", rlabel)
        locked_cnt = _req_nonneg_int(row, "locked_validator_count", rlabel)
        val_cnt = _req_nonneg_int(row, "validator_count", rlabel)
        cap_cnt = _req_nonneg_int(row, "exiting_pubkeys_captured", rlabel)
        res_cnt = _req_nonneg_int(row, "exiting_validators_resolved", rlabel)
        all_res = _req_bool(row, "all_exiting_pubkeys_resolved", rlabel)
        slash_cnt = _req_nonneg_int(row, "slashed_validator_count", rlabel)
        ready_cnt = _req_nonneg_int(row, "validators_ready_for_final_balance", rlabel)
        ff_cnt = _req_nonneg_int(row, "far_future_validator_count", rlabel)

        if (
            val_cnt > _BEACON_COUNTDOWN_MAX_VALIDATORS
            or exiting_cnt > val_cnt
            or locked_cnt > val_cnt
            or not (0 <= res_cnt <= cap_cnt <= exiting_cnt)
            or all_res is not (res_cnt == exiting_cnt)
            or slash_cnt > res_cnt
            or ready_cnt > res_cnt
            or ff_cnt > res_cnt
        ):
            raise ValueError(f"{rlabel} validator count bounds invalid")

        pending_wei = int(pending_s, 10)
        locked_wei = int(locked_s, 10)
        callable_wei = int(callable_s, 10)
        dist_wei = int(dist_s, 10)
        eth_wei = int(eth_s, 10)
        if (
            not (0 <= pending_wei <= dist_wei <= eth_wei)
            or locked_wei + callable_wei != pending_wei
        ):
            raise ValueError(f"{rlabel} balance/share conservation failed")
        if exiting_cnt > 0:
            if locked_wei != pending_wei or callable_wei != 0 or ex_status != "exit_locked":
                raise ValueError(f"{rlabel} exit_locked accounting mismatch")
        else:
            if locked_wei != 0 or callable_wei != pending_wei:
                raise ValueError(f"{rlabel} unlocked accounting mismatch")
            if pending_wei > 0:
                if ex_status != "unlocked_callable":
                    raise ValueError(f"{rlabel} expected unlocked_callable")
            elif ex_status not in ("unlocked_swept", "idle"):
                raise ValueError(f"{rlabel} expected unlocked_swept or idle")

        exp_be_wei = compute_breakeven_base_fee_wei(pending_wei, mp_1d_gas)
        if (
            int(be_wei_s, 10) != exp_be_wei
            or be_gwei_x1000 != exp_be_wei // _SATURN_CAL_MILLIGWEI_WEI
        ):
            raise ValueError(f"{rlabel} breakeven base fee mismatch")

        max_w = row["max_withdrawable_epoch"]
        e_slot = row["earliest_unlock_slot"]
        ep_u = row["epochs_until_unlock"]
        secs_u = row["seconds_until_unlock"]
        e_ts = row["earliest_unlock_timestamp_s"]
        e_utc = row["earliest_unlock_utc"]
        if exiting_cnt == 0 or res_cnt == 0 or ff_cnt > 0:
            if any(x is not None for x in (max_w, e_slot, ep_u, secs_u, e_ts, e_utc)):
                raise ValueError(f"{rlabel} horizon fields must be null")
            chk_max_w: int | None = None
            chk_slot: int | None = None
            chk_ep_u: int | None = None
            chk_secs: int | None = None
            chk_ts: int | None = None
            chk_utc: str | None = None
        else:
            chk_max_w = _req_nonneg_int(row, "max_withdrawable_epoch", rlabel)
            if chk_max_w > _BEACON_COUNTDOWN_MAX_FINITE_EPOCH:
                raise ValueError(f"{rlabel}.max_withdrawable_epoch out of bounds")
            chk_slot = chk_max_w * _BEACON_COUNTDOWN_SLOTS_PER_EPOCH
            chk_ep_u = max(0, chk_max_w - head_epoch)
            chk_secs = max(0, chk_slot - head_slot) * _BEACON_COUNTDOWN_SECONDS_PER_SLOT
            chk_ts = genesis_time + chk_slot * _BEACON_COUNTDOWN_SECONDS_PER_SLOT
            chk_utc = _saturn_cal_safe_utc(chk_ts, f"{rlabel}.earliest_unlock_timestamp_s")
            for k_name, actual, expected in (
                ("earliest_unlock_slot", e_slot, chk_slot),
                ("epochs_until_unlock", ep_u, chk_ep_u),
                ("seconds_until_unlock", secs_u, chk_secs),
                ("earliest_unlock_timestamp_s", e_ts, chk_ts),
                ("earliest_unlock_utc", e_utc, chk_utc),
            ):
                if actual != expected or type(actual) is not type(expected):
                    raise ValueError(f"{rlabel}.{k_name} mismatch")
            if chk_max_w <= head_epoch and ready_cnt != res_cnt:
                raise ValueError(f"{rlabel} ready_for_final_balance mismatch at epoch <= head")

        exp_lc = classify_megapool_lifecycle_state(
            exiting_validator_count=exiting_cnt,
            pending_protocol_share_eth_wei=pending_wei,
            resolved_validator_count=res_cnt,
            all_exiting_pubkeys_resolved=all_res,
            far_future_validator_count=ff_cnt,
            slashed_validator_count=slash_cnt,
            max_withdrawable_epoch=chk_max_w,
            head_epoch=head_epoch,
            seconds_until_unlock=chk_secs,
        )
        exp_alert = determine_alert_level(lifecycle_state=exp_lc, seconds_until_unlock=chk_secs)
        exp_poll = determine_recommended_poll_interval_s(
            lifecycle_state=exp_lc, seconds_until_unlock=chk_secs
        )
        if lc_state != exp_lc or alert_lvl != exp_alert or poll_s != exp_poll:
            raise ValueError(f"{rlabel} lifecycle_state/alert_level/poll_interval mismatch")

        vel_int: int | None = None if vel_raw is None else int(vel_raw, 10)
        exp_accrual = compute_bounded_accrual_projection(
            pending_protocol_share_eth_wei=pending_wei,
            exiting_validator_count=exiting_cnt,
            seconds_until_unlock=chk_secs,
            velocity_per_1000_blocks_wei=vel_int,
            accrual_projection_enabled=proj_enabled,
            max_projection_horizon_seconds=max_horizon_s,
            max_projected_additional_eth_wei=max_add_wei,
        )
        if (
            accrual != exp_accrual
            or accrual.get("projection_only") is not True
            or proj_add_s != exp_accrual["projected_additional_protocol_share_wei"]
            or proj_unlk_s != exp_accrual["projected_protocol_share_at_unlock_wei"]
        ):
            raise ValueError(f"{rlabel}.accrual_projection mismatch")

        mp_clean: dict[str, Any] = {
            "address": addr,
            "node_address": node_addr,
            "execution_watch_status": ex_status,
            "beacon_unlock_readiness": bc_ready,
            "lifecycle_state": exp_lc,
            "alert_level": exp_alert,
            "recommended_poll_interval_s": exp_poll,
            "pending_protocol_share_eth_wei": pending_s,
            "current_locked_protocol_share_eth_wei": locked_s,
            "current_callable_protocol_share_eth_wei": callable_s,
            "distributable_balance_wei": dist_s,
            "eth_balance_wei": eth_s,
            "protocol_share_per_1000_blocks_wei": vel_raw,
            "projected_additional_protocol_share_wei": proj_add_s,
            "projected_protocol_share_at_unlock_wei": proj_unlk_s,
            "accrual_projection": exp_accrual,
            "megapool_1d_gas": mp_1d_gas,
            "current_breakeven_base_fee_wei": be_wei_s,
            "current_breakeven_base_fee_gwei_x1000": be_gwei_x1000,
            "exiting_validator_count": exiting_cnt,
            "locked_validator_count": locked_cnt,
            "validator_count": val_cnt,
            "exiting_pubkeys_captured": cap_cnt,
            "exiting_validators_resolved": res_cnt,
            "all_exiting_pubkeys_resolved": all_res,
            "slashed_validator_count": slash_cnt,
            "validators_ready_for_final_balance": ready_cnt,
            "far_future_validator_count": ff_cnt,
            "max_withdrawable_epoch": chk_max_w,
            "earliest_unlock_slot": chk_slot,
            "epochs_until_unlock": chk_ep_u,
            "seconds_until_unlock": chk_secs,
            "earliest_unlock_timestamp_s": chk_ts,
            "earliest_unlock_utc": chk_utc,
        }
        sort_key = megapool_calendar_sort_key(mp_clean)
        if prev_sort is not None and not (prev_sort < sort_key):
            raise ValueError(f"{rlabel} megapools not sorted by operational urgency")
        prev_sort = sort_key
        seen_addrs.add(addr)
        mps_out.append(mp_clean)
        megapools_by_addr[addr] = mp_clean

    # Recompute exact schedule & summary from validated megapools and reject any drift.
    if not mps_out:
        exp_global_alert = _SATURN_CAL_ALERT_INFO
        exp_next_poll_s = _SATURN_CAL_POLL_DRAINED_S
        exp_next_win: dict[str, Any] | None = None
    else:
        exp_global_alert = max(
            (str(m["alert_level"]) for m in mps_out),
            key=lambda lvl: _SATURN_CAL_ALERT_RANK[lvl],
        )
        active_mps = [m for m in mps_out if m["lifecycle_state"] != _SATURN_CAL_STATE_DRAINED]
        if active_mps:
            exp_next_poll_s = min(int(m["recommended_poll_interval_s"]) for m in active_mps)
            soonest = min(active_mps, key=_saturn_cal_next_unlock_sort_key)
            exp_next_win = {
                "address": soonest["address"],
                "lifecycle_state": soonest["lifecycle_state"],
                "alert_level": soonest["alert_level"],
                "earliest_unlock_timestamp_s": soonest["earliest_unlock_timestamp_s"],
                "earliest_unlock_utc": soonest["earliest_unlock_utc"],
                "seconds_until_unlock": soonest["seconds_until_unlock"],
                "max_withdrawable_epoch": soonest["max_withdrawable_epoch"],
                "exiting_validator_count": soonest["exiting_validator_count"],
                "slashed_validator_count": soonest["slashed_validator_count"],
                "pending_protocol_share_eth_wei": soonest["pending_protocol_share_eth_wei"],
                "current_locked_protocol_share_eth_wei": soonest[
                    "current_locked_protocol_share_eth_wei"
                ],
                "projected_protocol_share_at_unlock_wei": soonest[
                    "projected_protocol_share_at_unlock_wei"
                ],
                "current_breakeven_base_fee_gwei_x1000": soonest[
                    "current_breakeven_base_fee_gwei_x1000"
                ],
                "recommended_poll_interval_s": soonest["recommended_poll_interval_s"],
            }
        else:
            exp_next_poll_s = _SATURN_CAL_POLL_DRAINED_S
            exp_next_win = None

    exp_next_poll_ts = head_ts + exp_next_poll_s
    exp_next_poll_utc = _saturn_cal_safe_utc(
        exp_next_poll_ts, f"{label}.schedule.recommended_next_poll_timestamp_s"
    )
    expected_schedule: dict[str, Any] = {
        "global_alert_level": exp_global_alert,
        "recommended_next_poll_seconds": exp_next_poll_s,
        "recommended_next_poll_timestamp_s": exp_next_poll_ts,
        "recommended_next_poll_utc": exp_next_poll_utc,
        "next_unlock_window": exp_next_win,
    }
    raw_sched = raw.get("schedule")
    if (
        not isinstance(raw_sched, dict)
        or set(raw_sched) != _SATURN_CAL_SCHEDULE_KEYS
        or raw_sched != expected_schedule
    ):
        raise ValueError(f"{label}.schedule conflicts with megapools")
    if exp_next_win is not None and set(raw_sched["next_unlock_window"]) != (
        _SATURN_CAL_NEXT_WINDOW_KEYS
    ):
        raise ValueError(f"{label}.schedule.next_unlock_window invalid keys")

    state_counts = dict.fromkeys(_SATURN_CAL_LIFECYCLE_STATES, 0)
    alert_counts = dict.fromkeys(_SATURN_CAL_ALERT_LEVELS, 0)
    active_cnt = 0
    tot_ex = 0
    tot_res = 0
    tot_sl = 0
    tot_rd = 0
    tot_ff = 0
    tot_pend = 0
    tot_lock = 0
    tot_call = 0
    tot_padd = 0
    tot_punlk = 0
    for mp in mps_out:
        state_counts[mp["lifecycle_state"]] += 1
        alert_counts[mp["alert_level"]] += 1
        if mp["lifecycle_state"] != _SATURN_CAL_STATE_DRAINED:
            active_cnt += 1
        tot_ex += mp["exiting_validator_count"]
        tot_res += mp["exiting_validators_resolved"]
        tot_sl += mp["slashed_validator_count"]
        tot_rd += mp["validators_ready_for_final_balance"]
        tot_ff += mp["far_future_validator_count"]
        tot_pend += int(mp["pending_protocol_share_eth_wei"], 10)
        tot_lock += int(mp["current_locked_protocol_share_eth_wei"], 10)
        tot_call += int(mp["current_callable_protocol_share_eth_wei"], 10)
        tot_padd += int(mp["projected_additional_protocol_share_wei"], 10)
        tot_punlk += int(mp["projected_protocol_share_at_unlock_wei"], 10)

    expected_summary: dict[str, Any] = {
        "megapools_tracked": len(mps_out),
        "active_megapools_count": active_cnt,
        "state_counts": state_counts,
        "alert_level_counts": alert_counts,
        "total_exiting_validators": tot_ex,
        "total_resolved_validators": tot_res,
        "total_slashed_validators": tot_sl,
        "total_validators_ready_for_final_balance": tot_rd,
        "total_far_future_validators": tot_ff,
        "total_pending_protocol_share_eth_wei": str(tot_pend),
        "total_locked_protocol_share_eth_wei": str(tot_lock),
        "total_callable_protocol_share_eth_wei": str(tot_call),
        "total_projected_additional_protocol_share_wei": str(tot_padd),
        "total_projected_protocol_share_at_unlock_wei": str(tot_punlk),
        "global_alert_level": exp_global_alert,
        "recommended_next_poll_seconds": exp_next_poll_s,
        "recommended_next_poll_utc": exp_next_poll_utc,
    }
    raw_summary = raw.get("summary")
    if (
        not isinstance(raw_summary, dict)
        or set(raw_summary) != _SATURN_CAL_SUMMARY_KEYS
        or raw_summary != expected_summary
    ):
        raise ValueError(f"{label}.summary conflicts with megapools and schedule")

    transitions_out = _validate_saturn_cal_transitions(
        raw.get("transitions"),
        prev_sha=prev_sha,
        prev_head_slot=prev_head_slot,
        prev_head_ts=prev_head_ts,
        prev_exit_blk=prev_exit_blk,
        head_slot=head_slot,
        head_ts=head_ts,
        exit_blk=exit_blk,
        megapools_by_addr=megapools_by_addr,
        label=f"{label}.transitions",
    )

    return {
        "available": True,
        "schema": _SATURN_UNLOCK_CALENDAR_SCHEMA,
        "report_sha256": report_sha256,
        "chain_id": 1,
        "shadow_only": True,
        "rpc_cost_usd_micros": 0,
        "provenance": {
            "chain_id": 1,
            "rpc_cost_usd_micros": 0,
            "exit_unlocks_schema": _SATURN_EXIT_UNLOCKS_SCHEMA,
            "exit_unlocks_sha256": exit_sha,
            "exit_unlocks_block_number": exit_blk,
            "exit_unlocks_block_hash": exit_hash,
            "exit_unlocks_block_timestamp": exit_ts,
            "exit_unlocks_base_fee_per_gas_wei": exit_bf_s,
            "beacon_countdown_schema": _BEACON_COUNTDOWN_SCHEMA,
            "beacon_countdown_sha256": beacon_sha,
            "beacon_state_id": beacon_state_id,
            "beacon_genesis_time": genesis_time,
            "beacon_genesis_validators_root": _BEACON_COUNTDOWN_GENESIS_ROOT,
            "beacon_source_exit_unlocks_sha256": beacon_src_exit_sha,
            "beacon_source_exit_unlocks_block_number": beacon_src_exit_blk,
            "beacon_head_slot": head_slot,
            "beacon_head_epoch": head_epoch,
            "beacon_head_root": head_root,
            "beacon_head_timestamp_s": head_ts,
            "beacon_head_utc": head_utc,
            "allow_independent_snapshots": allow_indep,
            "snapshots_strictly_linked": strictly_linked,
            "previous_calendar_schema": prev_schema,
            "previous_calendar_sha256": prev_sha,
            "previous_head_slot": prev_head_slot,
            "previous_head_epoch": prev_head_epoch,
            "previous_head_timestamp_s": prev_head_ts,
            "previous_exit_unlocks_block_number": prev_exit_blk,
        },
        "parameters": {
            "megapool_1d_gas": mp_1d_gas,
            "breakeven_spread_bps": be_bps,
            "accrual_projection_enabled": proj_enabled,
            "max_projection_horizon_seconds": max_horizon_s,
            "max_projected_additional_eth_wei": max_add_s,
        },
        "schedule": expected_schedule,
        "summary": expected_summary,
        "megapools": mps_out,
        "transitions": transitions_out,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _check_ordered_triplet(lo: int, med: int, hi: int, *, n: int) -> bool:
    if not (lo <= med <= hi):
        return False
    if n == 1 and not (lo == med == hi):
        return False
    return not (n == 2 and med != (lo + hi) // 2)


def _build_reth_dual_deep_multiblock(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_dual_deep_multiblock`` fail-closed."""
    label = "reth_dual_deep_multiblock"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if any(
            raw.get(field) is not None
            for field in (
                "schema",
                "report_sha256",
                "real_state_only",
                "shadow_only",
                "raw_signed_tx_redacted",
                "provenance",
                "per_block_summaries",
                "summary",
            )
        ):
            raise ValueError("conflicting reth_dual_deep_multiblock availability")
        return _empty_reth_dual_deep_multiblock()
    if available is not True:
        raise ValueError(f"{label}.available must be a boolean")
    if set(raw) != _DUAL_DEEP_MB_SECTION_KEYS:
        raise ValueError(f"{label} must carry exact section keys")

    if raw.get("schema") != _DUAL_DEEP_MULTIBLOCK_SCHEMA:
        raise ValueError(f"{label}.schema must be {_DUAL_DEEP_MULTIBLOCK_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    if raw.get("real_state_only") is not False:
        raise ValueError(f"{label}.real_state_only must be false")
    if raw.get("shadow_only") is not True:
        raise ValueError(f"{label}.shadow_only must be true")
    if raw.get("raw_signed_tx_redacted") is not True:
        raise ValueError(f"{label}.raw_signed_tx_redacted must be true")

    prov = raw.get("provenance")
    plabel = f"{label}.provenance"
    if not isinstance(prov, dict) or set(prov) != _DUAL_DEEP_MB_PROVENANCE_KEYS:
        raise ValueError(f"{plabel} must carry exact provenance keys")
    if (
        _req_nonneg_int(prov, "chain_id", plabel) != 1
        or prov.get("source_drill_schema") != _DUAL_DEEP_MB_DRILL_SCHEMA
        or prov.get("counterfactual_only") is not True
        or prov.get("median_formula") != _DUAL_DEEP_MB_MEDIAN_FORMULA
        or prov.get("win_rate_bps_formula") != _DUAL_DEEP_MB_WIN_RATE_FORMULA
    ):
        raise ValueError(f"{plabel} chain/schema/formula/counterfactual invariants failed")

    n_blocks = _req_nonneg_int(prov, "source_drill_count", plabel)
    if not (_DUAL_DEEP_MB_MIN_BLOCKS <= n_blocks <= _DUAL_DEEP_MB_MAX_BLOCKS):
        raise ValueError(f"{plabel}.source_drill_count out of bounds")
    cf_gas = _req_nonneg_int(prov, "counterfactual_1tx_gas_estimate", plabel)
    if cf_gas < _DUAL_DEEP_MB_MIN_TX_GAS:
        raise ValueError(f"{plabel}.counterfactual_1tx_gas_estimate below minimum")

    drill_shas = prov.get("source_drill_sha256s")
    if (
        not isinstance(drill_shas, list)
        or len(drill_shas) != n_blocks
        or not all(type(s) is str and _SHA256_RE.fullmatch(s) is not None for s in drill_shas)
        or len(set(drill_shas)) != n_blocks
    ):
        raise ValueError(f"{plabel}.source_drill_sha256s invalid")
    drills_digest = _req_sha256(prov, "source_drills_digest_sha256", plabel)
    if drills_digest != sha256_hex(canonical_json(drill_shas)):
        raise ValueError(f"{plabel}.source_drills_digest_sha256 mismatch")

    file_shas = prov.get("source_drill_file_sha256s")
    if file_shas is not None and (
        not isinstance(file_shas, list)
        or len(file_shas) != n_blocks
        or not all(type(s) is str and _SHA256_RE.fullmatch(s) is not None for s in file_shas)
    ):
        raise ValueError(f"{plabel}.source_drill_file_sha256s invalid")

    raw_surges = prov.get("surge_deposits_eth_wei")
    raw_bfs = prov.get("base_fees_wei")
    if (
        not isinstance(raw_surges, list)
        or not (1 <= len(raw_surges) <= _DUAL_DEEP_MB_MAX_SURGES)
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

    surge_count = len(surges_ints)
    bf_count = len(bfs_ints)
    cells_per_block = surge_count * bf_count
    total_cells_expected = n_blocks * cells_per_block

    raw_blocks = raw.get("per_block_summaries")
    if not isinstance(raw_blocks, list) or len(raw_blocks) != n_blocks:
        raise ValueError(f"{label}.per_block_summaries length mismatch")

    prev_blk: int | None = None
    blk_dual_sum = 0
    blk_ek_sum = 0
    blk_ws_sum = 0
    blk_none_sum = 0
    blk_exec_splits_sum = 0
    blk_gain_mins: list[int] = []
    blk_gain_maxs: list[int] = []
    blk_cf_maxs: list[int] = []
    blk_gas_mins: list[int] = []
    blk_gas_maxs: list[int] = []
    blocks_out: list[dict[str, Any]] = []

    for idx, row in enumerate(raw_blocks):
        blabel = f"{label}.per_block_summaries[{idx}]"
        if not isinstance(row, dict) or set(row) != _DUAL_DEEP_MB_BLOCK_SUMMARY_KEYS:
            raise ValueError(f"{blabel} must carry exact block summary keys")
        blk_num = _req_nonneg_int(row, "fork_block_number", blabel)
        if blk_num < 1 or (prev_blk is not None and blk_num <= prev_blk):
            raise ValueError(f"{blabel}.fork_block_number must be strictly ascending >= 1")
        prev_blk = blk_num

        blk_hash = row.get("fork_block_hash")
        if (
            type(blk_hash) is not str
            or _DEPOSIT_PROBE_HASH32_RE.fullmatch(blk_hash) is None
            or blk_hash == _DEPOSIT_PROBE_ZERO_HASH32
        ):
            raise ValueError(f"{blabel}.fork_block_hash invalid")
        if row.get("source_drill_sha256") != drill_shas[idx]:
            raise ValueError(f"{blabel}.source_drill_sha256 mismatch")
        exp_fsha = None if file_shas is None else file_shas[idx]
        if row.get("source_drill_file_sha256") != exp_fsha:
            raise ValueError(f"{blabel}.source_drill_file_sha256 mismatch")
        hardfork = row.get("hardfork")
        anvil_backend = row.get("anvil_backend")
        if (
            type(hardfork) is not str
            or hardfork not in _WHALE_OSAKA_DRILL_HARDFORKS
            or type(anvil_backend) is not str
            or anvil_backend not in _WHALE_OSAKA_DRILL_BACKENDS
        ):
            raise ValueError(f"{blabel} hardfork/anvil_backend invalid")
        rate_s = _req_pos_uint_str(row, "exchange_rate_wad", blabel)

        surges_passed = _req_nonneg_int(row, "surges_passed_count", blabel)
        dual_exec = _req_nonneg_int(row, "dual_splits_executed_count", blabel)
        dual_wins = _req_nonneg_int(row, "dual_2tx_wins_count", blabel)
        ek_wins = _req_nonneg_int(row, "ekubo_1tx_wins_count", blabel)
        ws_wins = _req_nonneg_int(row, "wsteth_1tx_wins_count", blabel)
        none_cnt = _req_nonneg_int(row, "none_profitable_count", blabel)
        tot_cells = _req_nonneg_int(row, "total_cells_count", blabel)
        win_bps = _req_nonneg_int(row, "dual_2tx_win_rate_bps", blabel)
        g_lo = _req_nonneg_int(row, "combined_gas_min", blabel)
        g_hi = _req_nonneg_int(row, "combined_gas_max", blabel)

        if (
            surges_passed != surge_count
            or not (1 <= dual_exec <= surge_count)
            or tot_cells != cells_per_block
            or dual_wins + ek_wins + ws_wins + none_cnt != cells_per_block
            or win_bps != (dual_wins * _BPS_DENOM) // cells_per_block
        ):
            raise ValueError(f"{blabel} block counts/win-rate invariant failed")

        gmin_s = _req_signed_int_str(row, "min_dual_2tx_gain_vs_best_single_wei", blabel)
        gmax_s = _req_signed_int_str(row, "max_dual_2tx_gain_vs_best_single_wei", blabel)
        cf_s = _req_uint_str(row, "max_counterfactual_1tx_gas_savings_wei", blabel)
        b_gmin = int(gmin_s, 10)
        b_gmax = int(gmax_s, 10)
        b_cf = int(cf_s, 10)
        if b_gmin > b_gmax:
            raise ValueError(f"{blabel} min gain exceeds max gain")
        if g_lo < 2 * _DUAL_DEEP_MB_MIN_TX_GAS or g_lo > g_hi or (dual_exec == 1 and g_lo != g_hi):
            raise ValueError(f"{blabel} combined gas bounds invalid")
        exp_blk_cf = max(0, (g_hi - cf_gas) * bfs_ints[-1])
        if b_cf != exp_blk_cf:
            raise ValueError(f"{blabel}.max_counterfactual_1tx_gas_savings_wei mismatch")

        blk_dual_sum += dual_wins
        blk_ek_sum += ek_wins
        blk_ws_sum += ws_wins
        blk_none_sum += none_cnt
        blk_exec_splits_sum += dual_exec
        blk_gain_mins.append(b_gmin)
        blk_gain_maxs.append(b_gmax)
        blk_cf_maxs.append(b_cf)
        blk_gas_mins.append(g_lo)
        blk_gas_maxs.append(g_hi)
        blocks_out.append(
            {
                "fork_block_number": blk_num,
                "fork_block_hash": blk_hash,
                "source_drill_sha256": drill_shas[idx],
                "source_drill_file_sha256": exp_fsha,
                "hardfork": hardfork,
                "anvil_backend": anvil_backend,
                "exchange_rate_wad": rate_s,
                "surges_passed_count": surges_passed,
                "dual_splits_executed_count": dual_exec,
                "dual_2tx_wins_count": dual_wins,
                "ekubo_1tx_wins_count": ek_wins,
                "wsteth_1tx_wins_count": ws_wins,
                "none_profitable_count": none_cnt,
                "total_cells_count": tot_cells,
                "dual_2tx_win_rate_bps": win_bps,
                "max_dual_2tx_gain_vs_best_single_wei": gmax_s,
                "min_dual_2tx_gain_vs_best_single_wei": gmin_s,
                "max_counterfactual_1tx_gas_savings_wei": cf_s,
                "combined_gas_min": g_lo,
                "combined_gas_max": g_hi,
            }
        )

    s = raw.get("summary")
    slabel = f"{label}.summary"
    if not isinstance(s, dict) or set(s) != _DUAL_DEEP_MB_SUMMARY_KEYS:
        raise ValueError(f"{slabel} must carry exact summary keys")
    if (
        s.get("all_blocks_invariants_passed") is not True
        or s.get("counterfactual_only") is not True
    ):
        raise ValueError(f"{slabel} all_blocks_invariants_passed/counterfactual_only must be true")

    s_blocks = _req_nonneg_int(s, "blocks_evaluated_count", slabel)
    s_bmin = _req_nonneg_int(s, "block_number_min", slabel)
    s_bmax = _req_nonneg_int(s, "block_number_max", slabel)
    s_bspan = _req_nonneg_int(s, "block_span", slabel)
    s_surges = _req_nonneg_int(s, "surge_count", slabel)
    s_bfs = _req_nonneg_int(s, "base_fee_count", slabel)
    s_total = _req_nonneg_int(s, "total_cells_evaluated", slabel)
    s_dual = _req_nonneg_int(s, "dual_2tx_wins_total", slabel)
    s_wbps = _req_nonneg_int(s, "dual_2tx_win_rate_bps", slabel)
    s_ek = _req_nonneg_int(s, "ekubo_1tx_wins_total", slabel)
    s_ws = _req_nonneg_int(s, "wsteth_1tx_wins_total", slabel)
    s_none = _req_nonneg_int(s, "none_profitable_total", slabel)
    s_gmin = _req_nonneg_int(s, "combined_gas_min", slabel)
    s_gmed = _req_nonneg_int(s, "combined_gas_median", slabel)
    s_gmax = _req_nonneg_int(s, "combined_gas_max", slabel)
    s_cf_gas = _req_nonneg_int(s, "counterfactual_1tx_gas_estimate", slabel)

    exp_bmin = blocks_out[0]["fork_block_number"]
    exp_bmax = blocks_out[-1]["fork_block_number"]
    exp_gmin = min(blk_gas_mins)
    exp_gmax = max(blk_gas_maxs)
    exp_wbps = (blk_dual_sum * _BPS_DENOM) // total_cells_expected
    if (
        s_blocks != n_blocks
        or s_bmin != exp_bmin
        or s_bmax != exp_bmax
        or s_bspan != s_bmax - s_bmin
        or s_surges != surge_count
        or s_bfs != bf_count
        or s_total != total_cells_expected
        or s_dual != blk_dual_sum
        or s_ek != blk_ek_sum
        or s_ws != blk_ws_sum
        or s_none != blk_none_sum
        or s_dual + s_ek + s_ws + s_none != s_total
        or s_wbps != exp_wbps
        or s_gmin != exp_gmin
        or s_gmax != exp_gmax
        or not _check_ordered_triplet(s_gmin, s_gmed, s_gmax, n=blk_exec_splits_sum)
        or s_cf_gas != cf_gas
    ):
        raise ValueError(f"{slabel} summary metrics conflict with per_block_summaries")

    worst_s = _req_signed_int_str(s, "worst_case_dual_2tx_gain_wei", slabel)
    best_s = _req_signed_int_str(s, "best_case_dual_2tx_gain_wei", slabel)
    max_cf_s = _req_uint_str(s, "max_counterfactual_1tx_gas_savings_wei", slabel)
    thresh_s = _req_pos_uint_str(s, "recommend_1tx_savings_threshold_wei", slabel)
    worst_i = int(worst_s, 10)
    best_i = int(best_s, 10)
    max_cf_i = int(max_cf_s, 10)
    thresh_i = int(thresh_s, 10)
    if (
        worst_i > best_i
        or worst_i != min(blk_gain_mins)
        or best_i != max(blk_gain_maxs)
        or max_cf_i != max(blk_cf_maxs)
    ):
        raise ValueError(f"{slabel} tail gains or counterfactual max mismatch")

    rec_1tx = _req_bool(s, "recommend_new_1tx_contract_entrypoint", slabel)
    exp_rec = max_cf_i >= thresh_i
    verdict = s.get("architectural_verdict")
    exp_verdict = _DUAL_DEEP_MB_VERDICT_REVIEW if exp_rec else _DUAL_DEEP_MB_VERDICT_PRESERVE
    if (
        rec_1tx is not exp_rec
        or type(verdict) is not str
        or verdict not in _DUAL_DEEP_MB_VALID_VERDICTS
        or verdict != exp_verdict
    ):
        raise ValueError(f"{slabel} recommend_new_1tx_contract_entrypoint/verdict conflict")
    rationale = _req_clean_nonempty_str(
        s.get("architectural_verdict_rationale"), f"{slabel}.architectural_verdict_rationale"
    )

    return {
        "available": True,
        "schema": _DUAL_DEEP_MULTIBLOCK_SCHEMA,
        "report_sha256": report_sha256,
        "real_state_only": False,
        "shadow_only": True,
        "raw_signed_tx_redacted": True,
        "provenance": {
            "chain_id": 1,
            "source_drill_schema": _DUAL_DEEP_MB_DRILL_SCHEMA,
            "source_drill_count": n_blocks,
            "source_drill_sha256s": list(drill_shas),
            "source_drill_file_sha256s": None if file_shas is None else list(file_shas),
            "source_drills_digest_sha256": drills_digest,
            "surge_deposits_eth_wei": list(raw_surges),
            "base_fees_wei": list(raw_bfs),
            "counterfactual_1tx_gas_estimate": cf_gas,
            "counterfactual_only": True,
            "median_formula": _DUAL_DEEP_MB_MEDIAN_FORMULA,
            "win_rate_bps_formula": _DUAL_DEEP_MB_WIN_RATE_FORMULA,
        },
        "per_block_summaries": blocks_out,
        "summary": {
            "blocks_evaluated_count": s_blocks,
            "block_number_min": s_bmin,
            "block_number_max": s_bmax,
            "block_span": s_bspan,
            "surge_count": s_surges,
            "base_fee_count": s_bfs,
            "total_cells_evaluated": s_total,
            "dual_2tx_wins_total": s_dual,
            "dual_2tx_win_rate_bps": s_wbps,
            "ekubo_1tx_wins_total": s_ek,
            "wsteth_1tx_wins_total": s_ws,
            "none_profitable_total": s_none,
            "all_blocks_invariants_passed": True,
            "combined_gas_min": s_gmin,
            "combined_gas_median": s_gmed,
            "combined_gas_max": s_gmax,
            "worst_case_dual_2tx_gain_wei": worst_s,
            "best_case_dual_2tx_gain_wei": best_s,
            "counterfactual_only": True,
            "counterfactual_1tx_gas_estimate": cf_gas,
            "max_counterfactual_1tx_gas_savings_wei": max_cf_s,
            "recommend_1tx_savings_threshold_wei": thresh_s,
            "recommend_new_1tx_contract_entrypoint": rec_1tx,
            "architectural_verdict": verdict,
            "architectural_verdict_rationale": rationale,
        },
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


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
        exp_ek_bps, exp_ws_bps = _BPS_DENOM, 0
    elif ek_reth == 0:
        exp_ek_bps, exp_ws_bps = 0, _BPS_DENOM
    else:
        exp_ek_bps = (ek_reth * _BPS_DENOM) // tot_reth
        exp_ws_bps = _BPS_DENOM - exp_ek_bps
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

    exp_bribe = min(max(0, selected_net - min_profit), (selected_net * bribe_bps) // _BPS_DENOM)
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
            ek_reth == bundle["total_reth_amount_wei"] and ek_reth > 0 and ws_reth == 0
            if selected == _DUAL_DEEP_SHADOW_PLAN_EKUBO
            else ws_reth == bundle["total_reth_amount_wei"] and ws_reth > 0 and ek_reth == 0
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


def _build_reth_dual_deep_shadow_bundle(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_dual_deep_shadow_bundle`` fail-closed."""
    label = "reth_dual_deep_shadow_bundle"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if any(raw.get(field) is not None for field in _DUAL_DEEP_SHADOW_EMPTY_NON_AUTH_FIELDS):
            raise ValueError("conflicting reth_dual_deep_shadow_bundle availability")
        return _empty_reth_dual_deep_shadow_bundle()
    if available is not True:
        raise ValueError(f"{label}.available must be a boolean")
    if set(raw) != _DUAL_DEEP_SHADOW_SECTION_KEYS:
        raise ValueError(f"{label} must carry exact section keys")

    if raw.get("schema") != _DUAL_DEEP_SHADOW_BUNDLE_SCHEMA:
        raise ValueError(f"{label}.schema must be {_DUAL_DEEP_SHADOW_BUNDLE_SCHEMA!r}")
    if (
        raw.get("shadow_only") is not True
        or raw.get("unsigned_only") is not True
        or raw.get("raw_signed_tx_present") is not False
        or raw.get("broadcast_attempted") is not False
        or type(raw.get("rpc_cost_usd_micros")) is not int
        or raw.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock unsigned/shadow/zero-broadcast/USD-0")

    underlying = {k: v for k, v in raw.items() if k not in ("available", "summary")}
    if not verify_dual_deep_2tx_shadow_bundle_report(underlying):
        raise ValueError(f"{label} failed fail-closed 2-tx shadow bundle verification")
    _verify_dual_deep_shadow_plan_semantics(underlying, label)

    raw_summary = raw.get("summary")
    expected_summary = _build_dual_deep_shadow_summary(underlying)
    if (
        not isinstance(raw_summary, dict)
        or set(raw_summary) != set(expected_summary)
        or any(
            type(raw_summary[k]) is not type(exp_v) or raw_summary[k] != exp_v
            for k, exp_v in expected_summary.items()
        )
    ):
        raise ValueError(f"{label}.summary conflicts with verified shadow bundle payload")

    return {
        "available": True,
        **copy.deepcopy(underlying),
        "summary": expected_summary,
    }


def _verify_dual_deep_shadow_monitor_strict_types(doc: Mapping[str, Any], label: str) -> None:
    """Enforce strict Python ``int`` (never ``bool``) on monitor counters."""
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


def _build_reth_dual_deep_shadow_monitor(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_dual_deep_shadow_monitor`` fail-closed."""
    label = "reth_dual_deep_shadow_monitor"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if any(
            raw.get(field) is not None for field in _DUAL_DEEP_SHADOW_MONITOR_EMPTY_NON_AUTH_FIELDS
        ):
            raise ValueError("conflicting reth_dual_deep_shadow_monitor availability")
        return _empty_reth_dual_deep_shadow_monitor()
    if available is not True:
        raise ValueError(f"{label}.available must be a boolean")
    if set(raw) != _DUAL_DEEP_SHADOW_MONITOR_SECTION_KEYS:
        raise ValueError(f"{label} must carry exact section keys")

    if raw.get("schema") != _DUAL_DEEP_SHADOW_MONITOR_SCHEMA:
        raise ValueError(f"{label}.schema must be {_DUAL_DEEP_SHADOW_MONITOR_SCHEMA!r}")
    if (
        raw.get("shadow_only") is not True
        or raw.get("unsigned_only") is not True
        or raw.get("raw_signed_tx_present") is not False
        or raw.get("broadcast_attempted") is not False
        or type(raw.get("rpc_cost_usd_micros")) is not int
        or raw.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock unsigned/shadow/zero-broadcast/USD-0")

    underlying = {k: v for k, v in raw.items() if k not in ("available", "summary")}
    if not verify_dual_deep_2tx_shadow_monitor_report(underlying):
        raise ValueError(f"{label} failed fail-closed 2-tx shadow monitor verification")
    _verify_dual_deep_shadow_monitor_strict_types(underlying, label)

    raw_summary = raw.get("summary")
    expected_summary = _build_dual_deep_shadow_monitor_summary(underlying)
    if (
        not isinstance(raw_summary, dict)
        or set(raw_summary) != set(expected_summary)
        or any(
            type(raw_summary[k]) is not type(exp_v) or raw_summary[k] != exp_v
            for k, exp_v in expected_summary.items()
        )
    ):
        raise ValueError(f"{label}.summary conflicts with verified shadow monitor payload")

    return {
        "available": True,
        **copy.deepcopy(underlying),
        "summary": expected_summary,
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


def _build_reth_saturn_unlock_watcher(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_saturn_unlock_watcher`` fail-closed."""
    label = "reth_saturn_unlock_watcher"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if any(
            raw.get(field) is not None for field in _SATURN_UNLOCK_WATCHER_EMPTY_NON_AUTH_FIELDS
        ):
            raise ValueError("conflicting reth_saturn_unlock_watcher availability")
        return _empty_reth_saturn_unlock_watcher()
    if available is not True:
        raise ValueError(f"{label}.available must be a boolean")
    if set(raw) != _SATURN_UNLOCK_WATCHER_SECTION_KEYS:
        raise ValueError(f"{label} must carry exact section keys")

    if raw.get("schema") != _SATURN_UNLOCK_WATCHER_SCHEMA:
        raise ValueError(f"{label}.schema must be {_SATURN_UNLOCK_WATCHER_SCHEMA!r}")
    if (
        raw.get("shadow_only") is not True
        or raw.get("observation_only") is not True
        or type(raw.get("rpc_cost_usd_micros")) is not int
        or raw.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock shadow/observation-only/USD-0")

    underlying = {k: v for k, v in raw.items() if k != "available"}
    if not verify_saturn_unlock_watcher_report(underlying):
        raise ValueError(f"{label} failed fail-closed Saturn unlock watcher verification")

    raw_summary = underlying.get("summary")
    expected_summary = _build_saturn_unlock_watcher_expected_summary(underlying)
    if (
        not isinstance(raw_summary, dict)
        or set(raw_summary) != set(expected_summary)
        or any(
            type(raw_summary[k]) is not type(exp_v) or raw_summary[k] != exp_v
            for k, exp_v in expected_summary.items()
        )
    ):
        raise ValueError(f"{label}.summary conflicts with verified unlock watcher payload")

    return {
        "available": True,
        **copy.deepcopy(underlying),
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


def _validate_burnable_collateral_audit_dict(
    audit: Any,
    *,
    expected_dp_balance_wei: int,
    expected_surge_detected: bool,
    expected_surge_threshold_wei: int,
    expected_resolved_dp_address: str | None = None,
    label: str,
) -> None:
    """Defense-in-depth fail-closed validator for the 19-key ``burnable_collateral_audit`` block."""
    audit_label = f"{label}.burnable_collateral_audit"
    if (
        type(expected_dp_balance_wei) is not int
        or expected_dp_balance_wei < 0
        or expected_dp_balance_wei > _LIVE_DEPOSIT_REGIME_UINT256_MAX
    ):
        raise ValueError(f"{audit_label} invalid expected_dp_balance_wei")
    if type(expected_surge_detected) is not bool:
        raise ValueError(f"{audit_label} invalid expected_surge_detected")
    if (
        type(expected_surge_threshold_wei) is not int
        or expected_surge_threshold_wei < 1
        or expected_surge_threshold_wei > _LIVE_DEPOSIT_REGIME_UINT256_MAX
    ):
        raise ValueError(f"{audit_label} invalid expected_surge_threshold_wei")
    if expected_resolved_dp_address is not None and (
        type(expected_resolved_dp_address) is not str
        or _DEPOSIT_PROBE_ADDR_RE.fullmatch(expected_resolved_dp_address) is None
        or expected_resolved_dp_address == _DEPOSIT_PROBE_ZERO_ADDR
    ):
        raise ValueError(f"{audit_label} invalid expected_resolved_dp_address")

    if not isinstance(audit, dict):
        raise ValueError(f"{audit_label} must be a JSON object")
    _reject_floats_and_authority(audit, audit_label, require_direct_gate_false=True)
    if set(audit) != _SATURN_BURNABLE_COLLATERAL_AUDIT_KEYS:
        raise ValueError(f"{audit_label} must carry exact 19 audit keys")

    if (
        type(audit["rocket_storage_address"]) is not str
        or audit["rocket_storage_address"] != _BURNABLE_COLLATERAL_ROCKET_STORAGE_ADDRESS
    ):
        raise ValueError(f"{audit_label}.rocket_storage_address mismatch")
    if (
        type(audit["rocket_deposit_pool_key_bytes32"]) is not str
        or audit["rocket_deposit_pool_key_bytes32"] != _SATURN_ROCKET_DEPOSIT_POOL_KEY_HEX
    ):
        raise ValueError(f"{audit_label}.rocket_deposit_pool_key_bytes32 mismatch")

    resolved_dp = audit["resolved_deposit_pool_address"]
    if (
        type(resolved_dp) is not str
        or _DEPOSIT_PROBE_ADDR_RE.fullmatch(resolved_dp) is None
        or resolved_dp == _DEPOSIT_PROBE_ZERO_ADDR
    ):
        raise ValueError(
            f"{audit_label}.resolved_deposit_pool_address must be a non-zero lowercase address"
        )
    if expected_resolved_dp_address is not None and resolved_dp != expected_resolved_dp_address:
        raise ValueError(
            f"{audit_label}.resolved_deposit_pool_address disagrees with provenance address"
        )
    if (
        type(audit["legacy_deposit_pool_address"]) is not str
        or audit["legacy_deposit_pool_address"] != _BURNABLE_COLLATERAL_LEGACY_DP_ADDRESS
    ):
        raise ValueError(f"{audit_label}.legacy_deposit_pool_address mismatch")
    upgraded = resolved_dp != _BURNABLE_COLLATERAL_LEGACY_DP_ADDRESS
    if audit["deposit_pool_upgraded_from_legacy"] is not upgraded:
        raise ValueError(f"{audit_label}.deposit_pool_upgraded_from_legacy mismatch")
    if (
        type(audit["reth_token_address"]) is not str
        or audit["reth_token_address"] != _BURNABLE_COLLATERAL_RETH_TOKEN_ADDRESS
    ):
        raise ValueError(f"{audit_label}.reth_token_address mismatch")
    if audit["conservation_verified"] is not True:
        raise ValueError(f"{audit_label}.conservation_verified must be true")

    def _parse_uint256(key: str) -> int:
        raw_val = _req_uint_str(audit, key, audit_label)
        parsed = int(raw_val, 10)
        if parsed > _LIVE_DEPOSIT_REGIME_UINT256_MAX:
            raise ValueError(f"{audit_label}.{key} exceeds uint256 max")
        return parsed

    def _parse_opt_uint256(key: str) -> int | None:
        raw_val = _opt_uint_str(audit, key, audit_label)
        if raw_val is None:
            return None
        parsed = int(raw_val, 10)
        if parsed > _LIVE_DEPOSIT_REGIME_UINT256_MAX:
            raise ValueError(f"{audit_label}.{key} exceeds uint256 max")
        return parsed

    dp_bal = _parse_uint256("deposit_pool_balance_wei")
    dp_excess = _parse_uint256("deposit_pool_excess_balance_wei")
    _parse_opt_uint256("deposit_pool_node_balance_wei")
    queue_locked = _parse_uint256("queue_locked_deposit_pool_wei")
    reth_eth = _parse_uint256("reth_contract_eth_balance_wei")
    total_coll = _parse_uint256("reth_total_collateral_wei")
    imm_burn = _parse_uint256("immediately_burnable_eth_wei")

    if dp_bal != expected_dp_balance_wei:
        raise ValueError(
            f"{audit_label}.deposit_pool_balance_wei disagrees with verified DepositPool balance"
        )
    if dp_excess > dp_bal:
        raise ValueError(
            f"{audit_label}.deposit_pool_excess_balance_wei exceeds deposit_pool_balance_wei"
        )
    if queue_locked != dp_bal - dp_excess:
        raise ValueError(f"{audit_label}.queue_locked_deposit_pool_wei breaks conservation")
    if total_coll != reth_eth + dp_excess:
        raise ValueError(f"{audit_label}.reth_total_collateral_wei breaks 0-wei conservation")
    if imm_burn != total_coll:
        raise ValueError(
            f"{audit_label}.immediately_burnable_eth_wei disagrees with reth_total_collateral_wei"
        )

    legacy_excess = _parse_opt_uint256("legacy_deposit_pool_excess_balance_wei")
    legacy_phantom = _parse_opt_uint256("legacy_excess_phantom_wei")
    stale_phantom = audit["legacy_stale_address_phantom_detected"]
    if type(stale_phantom) is not bool:
        raise ValueError(f"{audit_label}.legacy_stale_address_phantom_detected must be a boolean")
    if legacy_excess is None:
        if legacy_phantom is not None:
            raise ValueError(
                f"{audit_label}.legacy_excess_phantom_wei must be null when legacy excess is null"
            )
        if stale_phantom is not False:
            raise ValueError(
                f"{audit_label}.legacy_stale_address_phantom_detected must be false "
                "when legacy excess is null"
            )
    else:
        if legacy_phantom is None:
            raise ValueError(
                f"{audit_label}.legacy_excess_phantom_wei must be set when legacy excess is set"
            )
        if not upgraded and legacy_excess != dp_excess:
            raise ValueError(
                f"{audit_label}.legacy_deposit_pool_excess_balance_wei disagrees with excess "
                "when resolved address equals legacy address"
            )
        expected_phantom = max(0, legacy_excess - dp_excess)
        if legacy_phantom != expected_phantom:
            raise ValueError(f"{audit_label}.legacy_excess_phantom_wei arithmetic mismatch")
        expected_stale_phantom = upgraded and expected_phantom > 0
        if stale_phantom is not expected_stale_phantom:
            raise ValueError(
                f"{audit_label}.legacy_stale_address_phantom_detected disagrees with phantom math"
            )

    expected_queue_locked_surge = (
        expected_surge_detected and imm_burn < expected_surge_threshold_wei and queue_locked > 0
    )
    if audit["deposit_pool_surge_is_queue_locked"] is not expected_queue_locked_surge:
        raise ValueError(f"{audit_label}.deposit_pool_surge_is_queue_locked mismatch")

    expected_imm_surge = imm_burn >= expected_surge_threshold_wei
    if audit["immediate_burnable_surge_detected"] is not expected_imm_surge:
        raise ValueError(f"{audit_label}.immediate_burnable_surge_detected mismatch")


def _build_reth_saturn_el_balance_watch(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_saturn_el_balance_watch`` fail-closed."""
    label = "reth_saturn_el_balance_watch"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if (
            any(
                raw.get(field) is not None
                for field in _SATURN_EL_BALANCE_WATCH_EMPTY_NON_AUTH_FIELDS
            )
            or raw.get("burnable_collateral_audit") is not None
        ):
            raise ValueError("conflicting reth_saturn_el_balance_watch availability")
        return _empty_reth_saturn_el_balance_watch()
    if available is not True:
        raise ValueError(f"{label}.available must be a boolean")
    if set(raw) not in (
        _SATURN_EL_BALANCE_WATCH_SECTION_KEYS,
        _SATURN_EL_BALANCE_WATCH_SECTION_KEYS_WITH_AUDIT,
    ):
        raise ValueError(f"{label} must carry exact section keys")

    if raw.get("schema") != _SATURN_EL_BALANCE_WATCH_SCHEMA:
        raise ValueError(f"{label}.schema must be {_SATURN_EL_BALANCE_WATCH_SCHEMA!r}")
    if (
        raw.get("shadow_only") is not True
        or raw.get("observation_only") is not True
        or type(raw.get("rpc_cost_usd_micros")) is not int
        or raw.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock shadow/observation-only/USD-0")

    underlying = {k: v for k, v in raw.items() if k != "available"}
    if not verify_saturn_el_balance_watch_report(underlying):
        raise ValueError(f"{label} failed fail-closed Saturn EL balance watch verification")

    raw_summary = underlying.get("summary")
    expected_summary = _build_saturn_el_balance_watch_expected_summary(underlying)
    if (
        not isinstance(raw_summary, dict)
        or set(raw_summary) != set(expected_summary)
        or any(
            type(raw_summary[k]) is not type(exp_v) or raw_summary[k] != exp_v
            for k, exp_v in expected_summary.items()
        )
    ):
        raise ValueError(f"{label}.summary conflicts with verified EL balance watch payload")

    if "burnable_collateral_audit" in underlying:
        _validate_burnable_collateral_audit_dict(
            underlying["burnable_collateral_audit"],
            expected_dp_balance_wei=int(str(expected_summary["deposit_pool_balance_wei"]), 10),
            expected_surge_detected=bool(expected_summary["deposit_pool_surge_detected"]),
            expected_surge_threshold_wei=int(
                str(underlying["parameters"]["deposit_pool_surge_threshold_wei"]), 10
            ),
            expected_resolved_dp_address=str(underlying["provenance"]["deposit_pool_address"]),
            label=label,
        )

    return {
        "available": True,
        **copy.deepcopy(underlying),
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


def _build_reth_saturn_joint_watch(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_saturn_joint_watch`` fail-closed."""
    label = "reth_saturn_joint_watch"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if (
            any(raw.get(field) is not None for field in _SATURN_JOINT_WATCH_EMPTY_NON_AUTH_FIELDS)
            or raw.get("burnable_collateral_audit") is not None
        ):
            raise ValueError("conflicting reth_saturn_joint_watch availability")
        return _empty_reth_saturn_joint_watch()
    if available is not True:
        raise ValueError(f"{label}.available must be a boolean")
    if set(raw) not in (
        _SATURN_JOINT_WATCH_SECTION_KEYS,
        _SATURN_JOINT_WATCH_SECTION_KEYS_WITH_AUDIT,
    ):
        raise ValueError(f"{label} must carry exact section keys")

    if raw.get("schema") != _SATURN_JOINT_WATCH_SCHEMA:
        raise ValueError(f"{label}.schema must be {_SATURN_JOINT_WATCH_SCHEMA!r}")
    if (
        raw.get("shadow_only") is not True
        or raw.get("observation_only") is not True
        or type(raw.get("rpc_cost_usd_micros")) is not int
        or raw.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock shadow/observation-only/USD-0")

    underlying = {k: v for k, v in raw.items() if k != "available"}
    if not verify_saturn_joint_watch_report(underlying):
        raise ValueError(f"{label} failed fail-closed Saturn joint watch verification")

    prov = underlying.get("provenance")
    origin = underlying.get("series_origin")
    if (
        not isinstance(prov, Mapping)
        or type(prov.get("chain_id")) is not int
        or prov.get("chain_id") != 1
        or not isinstance(origin, Mapping)
        or type(origin.get("sequence_index")) is not int
        or origin.get("sequence_index") != 1
    ):
        raise ValueError(f"{label} strict integer provenance/origin guard failed")

    raw_summary = underlying.get("summary")
    expected_summary = _build_saturn_joint_watch_expected_summary(underlying)
    if (
        not isinstance(raw_summary, dict)
        or set(raw_summary) != set(expected_summary)
        or any(
            type(raw_summary[k]) is not type(exp_v) or raw_summary[k] != exp_v
            for k, exp_v in expected_summary.items()
        )
    ):
        raise ValueError(f"{label}.summary conflicts with verified Saturn joint watch payload")

    if "burnable_collateral_audit" in underlying:
        _validate_burnable_collateral_audit_dict(
            underlying["burnable_collateral_audit"],
            expected_dp_balance_wei=int(str(expected_summary["deposit_pool_balance_wei"]), 10),
            expected_surge_detected=bool(expected_summary["deposit_pool_surge_detected"]),
            expected_surge_threshold_wei=int(
                str(underlying["parameters"]["el_deposit_pool_surge_threshold_wei"]), 10
            ),
            expected_resolved_dp_address=None,
            label=label,
        )

    return {
        "available": True,
        **copy.deepcopy(underlying),
    }


def _build_reth_live_deposit_regime(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_live_deposit_regime`` fail-closed."""
    label = "reth_live_deposit_regime"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if (
            any(raw.get(field) is not None for field in _LIVE_DEPOSIT_REGIME_EMPTY_NON_AUTH_FIELDS)
            or raw.get("min_dual_leg_reth_wei") is not None
        ):
            raise ValueError("conflicting reth_live_deposit_regime availability")
        return _empty_reth_live_deposit_regime()
    if available is not True:
        raise ValueError(f"{label}.available must be a boolean")
    if set(raw) not in (
        _LIVE_DEPOSIT_REGIME_SECTION_KEYS,
        _LIVE_DEPOSIT_REGIME_SECTION_KEYS_WITH_MIN_DUAL_LEG,
    ):
        raise ValueError(f"{label} must carry exact section keys")

    min_dual_leg_s: str | None = None
    min_dual_leg_wei: int | None = None
    if "min_dual_leg_reth_wei" in raw:
        min_dual_leg_s = _req_pos_uint_str(raw, "min_dual_leg_reth_wei", label)
        min_dual_leg_wei = int(min_dual_leg_s, 10)
        if min_dual_leg_wei > MAX_MIN_DUAL_LEG_RETH_WEI:
            raise ValueError(
                f"{label}.min_dual_leg_reth_wei exceeds maximum {MAX_MIN_DUAL_LEG_RETH_WEI}"
            )

    if raw.get("schema") != _LIVE_DEPOSIT_REGIME_SCHEMA:
        raise ValueError(f"{label}.schema must be {_LIVE_DEPOSIT_REGIME_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    if (
        raw.get("shadow_only") is not True
        or raw.get("observation_only") is not True
        or type(raw.get("rpc_cost_usd_micros")) is not int
        or raw.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock shadow/observation-only/USD-0")

    capture_mode = raw.get("capture_mode")
    compute_backend = raw.get("compute_backend")
    python_parity_verified = _req_bool(raw, "python_parity_verified", label)
    deposit_pool_source = raw.get("deposit_pool_source")
    deposit_pool_address = raw.get("deposit_pool_address")
    capture_requests_used = _req_nonneg_int(raw, "capture_requests_used", label)
    if (
        type(capture_mode) is not str
        or capture_mode not in _LIVE_DEPOSIT_REGIME_CAPTURE_MODES
        or type(compute_backend) is not str
        or compute_backend not in _LIVE_DEPOSIT_REGIME_COMPUTE_BACKENDS
        or type(deposit_pool_source) is not str
        or deposit_pool_source not in _LIVE_DEPOSIT_REGIME_DEPOSIT_POOL_SOURCES
        or deposit_pool_address != _LIVE_DEPOSIT_REGIME_DEPOSIT_POOL_ADDRESS
    ):
        raise ValueError(f"{label} provenance fields invalid")
    if capture_mode == _LIVE_DEPOSIT_REGIME_CAPTURE_OFFLINE:
        if capture_requests_used != 0:
            raise ValueError(f"{label} offline capture_mode requires capture_requests_used == 0")
    elif capture_requests_used < 1:
        raise ValueError(f"{label} live capture_mode requires capture_requests_used >= 1")

    block_number = _req_nonneg_int(raw, "block_number", label)
    block_hash = raw.get("block_hash")
    block_timestamp = raw.get("block_timestamp")
    same_block_verified = _req_bool(raw, "same_block_verified", label)
    if (
        block_number < 1
        or type(block_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(block_hash) is None
        or block_hash == _DEPOSIT_PROBE_ZERO_HASH32
        or (
            block_timestamp is not None
            and (type(block_timestamp) is not int or block_timestamp < 1)
        )
        or same_block_verified is not True
    ):
        raise ValueError(f"{label} block binding fields invalid")

    effective_base_fee_s = _req_uint_str(raw, "effective_base_fee_wei", label)
    pinned_base_fee_s = _opt_uint_str(raw, "pinned_base_fee_wei", label)
    exchange_rate_s = _req_pos_uint_str(raw, "exchange_rate_wad", label)
    effective_base_fee = int(effective_base_fee_s, 10)
    exchange_rate_wad = int(exchange_rate_s, 10)
    if (
        effective_base_fee > _LIVE_DEPOSIT_REGIME_UINT256_MAX
        or (
            pinned_base_fee_s is not None
            and int(pinned_base_fee_s, 10) > _LIVE_DEPOSIT_REGIME_UINT256_MAX
        )
        or exchange_rate_wad > _LIVE_DEPOSIT_REGIME_UINT256_MAX
    ):
        raise ValueError(f"{label} block binding numeric fields exceed uint256 max")

    dynamic_tick_gas_enabled = _req_bool(raw, "dynamic_tick_gas_enabled", label)
    ek_tick_gas = _req_nonneg_int(raw, "ekubo_per_crossed_tick_gas", label)
    ws_tick_gas = _req_nonneg_int(raw, "wsteth_per_crossed_tick_gas", label)
    ek_0d_gas = _req_nonneg_int(raw, "ekubo_0d_gas", label)
    ws_0d_gas = _req_nonneg_int(raw, "wsteth_two_hop_0d_gas", label)
    seq_2tx_gas = _req_nonneg_int(raw, "sequential_2tx_gas", label)
    if (
        ek_tick_gas > _LIVE_DEPOSIT_REGIME_MAX_TICK_GAS
        or ws_tick_gas > _LIVE_DEPOSIT_REGIME_MAX_TICK_GAS
        or dynamic_tick_gas_enabled is not (ek_tick_gas > 0 or ws_tick_gas > 0)
        or ek_0d_gas < _LIVE_DEPOSIT_REGIME_MIN_TX_GAS
        or ws_0d_gas < _LIVE_DEPOSIT_REGIME_MIN_TX_GAS
        or seq_2tx_gas < 2 * _LIVE_DEPOSIT_REGIME_MIN_TX_GAS
    ):
        raise ValueError(f"{label} gas model / dynamic tick-gas invariants failed")

    live_dp_s = _req_uint_str(raw, "live_deposit_pool_wei", label)
    max_burn_s = _req_uint_str(raw, "max_burnable_reth_wei", label)
    live_dp = int(live_dp_s, 10)
    max_burn = int(max_burn_s, 10)
    if live_dp > _LIVE_DEPOSIT_REGIME_UINT256_MAX or max_burn > _LIVE_DEPOSIT_REGIME_UINT256_MAX:
        raise ValueError(f"{label} deposit/burnable amounts exceed uint256 max")
    if max_burn != (live_dp * _DUAL_DEEP_SHADOW_WAD) // exchange_rate_wad:
        raise ValueError(f"{label}.max_burnable_reth_wei conflicts with live_deposit_pool_wei")

    live_actionability = raw.get("live_actionability")
    live_winner = raw.get("live_winner")
    best_single_route = raw.get("best_single_tx_route")
    if (
        type(live_actionability) is not str
        or live_actionability not in _LIVE_DEPOSIT_REGIME_ACTIONABILITIES
        or type(live_winner) is not str
        or live_winner not in _LIVE_DEPOSIT_REGIME_DEPLOYABLE_WINNERS
        or type(best_single_route) is not str
        or best_single_route not in _LIVE_DEPOSIT_REGIME_SINGLE_ROUTES
    ):
        raise ValueError(f"{label} actionability or route enum invalid")
    if (
        min_dual_leg_wei is not None
        and live_winner == _DUAL_DEEP_SHADOW_PLAN_2TX
        and max_burn < 2 * min_dual_leg_wei
    ):
        raise ValueError(
            f"{label} dual_2tx winner requires max_burnable_reth_wei >= 2 * min_dual_leg_reth_wei"
        )
    expected_actionability = _classify_live_deposit_regime_actionability(
        live_deposit_pool_wei=live_dp,
        max_burnable_reth_wei=max_burn,
        live_winner=live_winner,
    )
    if live_actionability != expected_actionability:
        raise ValueError(f"{label}.live_actionability conflicts with live_winner/deposit")

    live_net_s = _req_uint_str(raw, "live_net_profit_wei", label)
    bs_net_s = _req_uint_str(raw, "best_single_tx_net_profit_wei", label)
    dual_net_s = _req_signed_int_str(raw, "dual_2tx_net_profit_wei", label)
    dual_gain_s = _req_signed_int_str(raw, "dual_2tx_gain_vs_best_single_wei", label)
    live_net = int(live_net_s, 10)
    bs_net = int(bs_net_s, 10)
    dual_net = int(dual_net_s, 10)
    dual_gain = int(dual_gain_s, 10)

    if best_single_route == _DUAL_DEEP_SHADOW_PLAN_NONE and bs_net != 0:
        raise ValueError(f"{label} none_profitable single route must carry 0 net profit")
    if live_winner == _DUAL_DEEP_SHADOW_PLAN_NONE:
        if (
            best_single_route != _DUAL_DEEP_SHADOW_PLAN_NONE
            or live_net != 0
            or bs_net != 0
            or dual_gain != 0
        ):
            raise ValueError(f"{label} none_profitable winner conflicts with profit/gain fields")
    elif live_winner == _DUAL_DEEP_SHADOW_PLAN_2TX:
        if (
            live_net != dual_net
            or dual_gain != dual_net - bs_net
            or (best_single_route != _DUAL_DEEP_SHADOW_PLAN_NONE and dual_gain <= 0)
        ):
            raise ValueError(f"{label} dual_2tx winner conflicts with net profit or gain")
    else:
        if (
            best_single_route != live_winner
            or live_net != bs_net
            or dual_net > bs_net
            or (dual_net < 0 and dual_gain != -bs_net)
            or (dual_net >= 0 and dual_gain not in (dual_net - bs_net, -bs_net))
        ):
            raise ValueError(f"{label} single-tx winner conflicts with net profit or dual gain")

    ek_be_s = _req_uint_str(raw, "ekubo_breakeven_base_fee_wei", label)
    ws_be_s = _req_uint_str(raw, "wsteth_breakeven_base_fee_wei", label)
    dual_be_s = _req_uint_str(raw, "dual_2tx_breakeven_base_fee_wei", label)
    overall_be_s = _req_uint_str(raw, "breakeven_base_fee_wei", label)
    ek_be = int(ek_be_s, 10)
    ws_be = int(ws_be_s, 10)
    dual_be = int(dual_be_s, 10)
    overall_be = int(overall_be_s, 10)
    if overall_be != max(ek_be, ws_be, dual_be) or overall_be > _LIVE_DEPOSIT_REGIME_UINT256_MAX:
        raise ValueError(f"{label}.breakeven_base_fee_wei conflicts with per-route breakevens")

    crossover_ref = raw.get("crossover_reference_single_route")
    if crossover_ref is not None and (
        type(crossover_ref) is not str or crossover_ref not in _LIVE_DEPOSIT_REGIME_CROSSOVER_ROUTES
    ):
        raise ValueError(f"{label}.crossover_reference_single_route invalid")
    if (
        best_single_route in _LIVE_DEPOSIT_REGIME_CROSSOVER_ROUTES
        and crossover_ref != best_single_route
    ):
        raise ValueError(
            f"{label}.crossover_reference_single_route conflicts with best_single_tx_route"
        )
    crossover_bf_s = _opt_uint_str(raw, "dual_vs_single_crossover_base_fee_wei", label)
    if crossover_ref is None and crossover_bf_s is not None:
        raise ValueError(
            f"{label}.dual_vs_single_crossover_base_fee_wei must be null without reference route"
        )
    if crossover_bf_s is not None and int(crossover_bf_s, 10) > _LIVE_DEPOSIT_REGIME_UINT256_MAX:
        raise ValueError(f"{label}.dual_vs_single_crossover_base_fee_wei exceeds uint256 max")

    if max_burn == 0 and (
        live_winner != _DUAL_DEEP_SHADOW_PLAN_NONE
        or dual_net != 0
        or overall_be != 0
        or crossover_ref is not None
        or crossover_bf_s is not None
    ):
        raise ValueError(f"{label} zero-burnable deposit conflicts with non-zero live assessment")

    raw_small_prof = raw.get("smallest_profitable_reference_deposit_wei")
    raw_small_dual = raw.get("smallest_dual_2tx_winning_reference_deposit_wei")
    small_prof_s = (
        None
        if raw_small_prof is None
        else _req_pos_uint_str(raw, "smallest_profitable_reference_deposit_wei", label)
    )
    small_dual_s = (
        None
        if raw_small_dual is None
        else _req_pos_uint_str(raw, "smallest_dual_2tx_winning_reference_deposit_wei", label)
    )
    if small_prof_s is not None and int(small_prof_s, 10) > _LIVE_DEPOSIT_REGIME_UINT256_MAX:
        raise ValueError(f"{label}.smallest_profitable_reference_deposit_wei exceeds uint256 max")
    if small_dual_s is not None and (
        int(small_dual_s, 10) > _LIVE_DEPOSIT_REGIME_UINT256_MAX
        or small_prof_s is None
        or int(small_prof_s, 10) > int(small_dual_s, 10)
    ):
        raise ValueError(f"{label} smallest reference deposit thresholds are inconsistent")

    dep_count = _req_nonneg_int(raw, "deposit_size_count", label)
    ref_dep_count = _req_nonneg_int(raw, "reference_deposit_count", label)
    bf_count = _req_nonneg_int(raw, "base_fee_count", label)
    frontier_cells = _req_nonneg_int(raw, "frontier_cell_count", label)
    dual_cells = _req_nonneg_int(raw, "dual_2tx_winning_frontier_cell_count", label)
    ek_cells = _req_nonneg_int(raw, "ekubo_winning_frontier_cell_count", label)
    ws_cells = _req_nonneg_int(raw, "wsteth_winning_frontier_cell_count", label)
    unprof_cells = _req_nonneg_int(raw, "unprofitable_frontier_cell_count", label)
    rust_elapsed_us = _req_nonneg_int(raw, "rust_eval_elapsed_us", label)

    max_dep_count = (
        _LIVE_DEPOSIT_REGIME_MAX_SURGES + 1 if max_burn == 0 else _LIVE_DEPOSIT_REGIME_MAX_SURGES
    )
    if (
        ref_dep_count < 1
        or dep_count < ref_dep_count
        or dep_count > ref_dep_count + 1
        or dep_count > max_dep_count
        or bf_count < 1
        or bf_count > _LIVE_DEPOSIT_REGIME_MAX_BASE_FEES
        or frontier_cells != dep_count * bf_count
        or dual_cells + ek_cells + ws_cells + unprof_cells != frontier_cells
    ):
        raise ValueError(f"{label} frontier cell counts are inconsistent")

    if (
        (live_winner == _DUAL_DEEP_SHADOW_PLAN_2TX and dual_cells < 1)
        or (live_winner == _DUAL_DEEP_SHADOW_PLAN_EKUBO and ek_cells < 1)
        or (live_winner == _DUAL_DEEP_SHADOW_PLAN_WSTETH and ws_cells < 1)
        or (live_winner == _DUAL_DEEP_SHADOW_PLAN_NONE and unprof_cells < 1)
        or (max_burn == 0 and unprof_cells < bf_count)
        or (small_dual_s is not None and dual_cells < 1)
        or (small_prof_s is not None and dual_cells + ek_cells + ws_cells < 1)
    ):
        raise ValueError(f"{label} frontier winner cell counts conflict with live/ref winners")

    normalized: dict[str, Any] = {
        "available": True,
        "schema": _LIVE_DEPOSIT_REGIME_SCHEMA,
        "report_sha256": report_sha256,
        "capture_mode": capture_mode,
        "compute_backend": compute_backend,
        "python_parity_verified": python_parity_verified,
        "deposit_pool_source": deposit_pool_source,
        "deposit_pool_address": deposit_pool_address,
        "capture_requests_used": capture_requests_used,
        "rpc_cost_usd_micros": 0,
        "block_number": block_number,
        "block_hash": block_hash,
        "block_timestamp": block_timestamp,
        "effective_base_fee_wei": effective_base_fee_s,
        "pinned_base_fee_wei": pinned_base_fee_s,
        "exchange_rate_wad": exchange_rate_s,
        "same_block_verified": True,
        "dynamic_tick_gas_enabled": dynamic_tick_gas_enabled,
        "ekubo_per_crossed_tick_gas": ek_tick_gas,
        "wsteth_per_crossed_tick_gas": ws_tick_gas,
        "ekubo_0d_gas": ek_0d_gas,
        "wsteth_two_hop_0d_gas": ws_0d_gas,
        "sequential_2tx_gas": seq_2tx_gas,
        "live_deposit_pool_wei": live_dp_s,
        "max_burnable_reth_wei": max_burn_s,
        "live_actionability": live_actionability,
        "live_winner": live_winner,
        "live_net_profit_wei": live_net_s,
        "best_single_tx_route": best_single_route,
        "best_single_tx_net_profit_wei": bs_net_s,
        "dual_2tx_net_profit_wei": dual_net_s,
        "dual_2tx_gain_vs_best_single_wei": dual_gain_s,
        "ekubo_breakeven_base_fee_wei": ek_be_s,
        "wsteth_breakeven_base_fee_wei": ws_be_s,
        "dual_2tx_breakeven_base_fee_wei": dual_be_s,
        "breakeven_base_fee_wei": overall_be_s,
        "crossover_reference_single_route": crossover_ref,
        "dual_vs_single_crossover_base_fee_wei": crossover_bf_s,
        "smallest_profitable_reference_deposit_wei": small_prof_s,
        "smallest_dual_2tx_winning_reference_deposit_wei": small_dual_s,
        "deposit_size_count": dep_count,
        "reference_deposit_count": ref_dep_count,
        "base_fee_count": bf_count,
        "frontier_cell_count": frontier_cells,
        "dual_2tx_winning_frontier_cell_count": dual_cells,
        "ekubo_winning_frontier_cell_count": ek_cells,
        "wsteth_winning_frontier_cell_count": ws_cells,
        "unprofitable_frontier_cell_count": unprof_cells,
        "rust_eval_elapsed_us": rust_elapsed_us,
        "shadow_only": True,
        "observation_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    if min_dual_leg_s is not None:
        normalized["min_dual_leg_reth_wei"] = min_dual_leg_s
    return normalized


def _build_reth_burnable_collateral_regime(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_burnable_collateral_regime`` fail-closed."""
    label = "reth_burnable_collateral_regime"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if (
            any(
                raw.get(field) is not None
                for field in _BURNABLE_COLLATERAL_REGIME_EMPTY_NON_AUTH_FIELDS
            )
            or raw.get("min_dual_leg_reth_wei") is not None
        ):
            raise ValueError("conflicting reth_burnable_collateral_regime availability")
        return _empty_reth_burnable_collateral_regime()
    if available is not True:
        raise ValueError(f"{label}.available must be a boolean")
    if set(raw) not in (
        _BURNABLE_COLLATERAL_REGIME_SECTION_KEYS,
        _BURNABLE_COLLATERAL_REGIME_SECTION_KEYS_WITH_MIN_DUAL_LEG,
    ):
        raise ValueError(f"{label} must carry exact section keys")

    min_dual_leg_s: str | None = None
    min_dual_leg_wei: int | None = None
    if "min_dual_leg_reth_wei" in raw:
        min_dual_leg_s = _req_pos_uint_str(raw, "min_dual_leg_reth_wei", label)
        min_dual_leg_wei = int(min_dual_leg_s, 10)
        if min_dual_leg_wei > MAX_MIN_DUAL_LEG_RETH_WEI:
            raise ValueError(
                f"{label}.min_dual_leg_reth_wei exceeds maximum {MAX_MIN_DUAL_LEG_RETH_WEI}"
            )

    if raw.get("schema") != _BURNABLE_COLLATERAL_REGIME_SCHEMA:
        raise ValueError(f"{label}.schema must be {_BURNABLE_COLLATERAL_REGIME_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    if (
        raw.get("shadow_only") is not True
        or raw.get("observation_only") is not True
        or type(raw.get("rpc_cost_usd_micros")) is not int
        or raw.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock shadow/observation-only/USD-0")

    capture_mode = raw.get("capture_mode")
    compute_backend = raw.get("compute_backend")
    python_parity_verified = _req_bool(raw, "python_parity_verified", label)
    collateral_source = raw.get("collateral_source")
    capture_requests_used = _req_nonneg_int(raw, "capture_requests_used", label)
    if (
        type(capture_mode) is not str
        or capture_mode not in _BURNABLE_COLLATERAL_CAPTURE_MODES
        or type(compute_backend) is not str
        or compute_backend not in _BURNABLE_COLLATERAL_COMPUTE_BACKENDS
        or type(collateral_source) is not str
        or collateral_source not in _BURNABLE_COLLATERAL_SOURCES
    ):
        raise ValueError(f"{label} provenance fields invalid")
    if capture_mode == _BURNABLE_COLLATERAL_CAPTURE_OFFLINE:
        if capture_requests_used != 0:
            raise ValueError(f"{label} offline capture_mode requires capture_requests_used == 0")
    elif capture_requests_used < 1:
        raise ValueError(f"{label} live capture_mode requires capture_requests_used >= 1")

    block_number = _req_nonneg_int(raw, "block_number", label)
    block_hash = raw.get("block_hash")
    block_timestamp = raw.get("block_timestamp")
    same_block_verified = _req_bool(raw, "same_block_verified", label)
    if (
        block_number < 1
        or type(block_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(block_hash) is None
        or block_hash == _DEPOSIT_PROBE_ZERO_HASH32
        or (
            block_timestamp is not None
            and (type(block_timestamp) is not int or block_timestamp < 1)
        )
        or same_block_verified is not True
    ):
        raise ValueError(f"{label} block binding fields invalid")

    effective_base_fee_s = _req_uint_str(raw, "effective_base_fee_wei", label)
    pinned_base_fee_s = _opt_uint_str(raw, "pinned_base_fee_wei", label)
    exchange_rate_s = _req_pos_uint_str(raw, "exchange_rate_wad", label)
    effective_base_fee = int(effective_base_fee_s, 10)
    exchange_rate_wad = int(exchange_rate_s, 10)
    if (
        effective_base_fee > _LIVE_DEPOSIT_REGIME_UINT256_MAX
        or (
            pinned_base_fee_s is not None
            and int(pinned_base_fee_s, 10) > _LIVE_DEPOSIT_REGIME_UINT256_MAX
        )
        or exchange_rate_wad > _LIVE_DEPOSIT_REGIME_UINT256_MAX
    ):
        raise ValueError(f"{label} block binding numeric fields exceed uint256 max")

    dynamic_tick_gas_enabled = _req_bool(raw, "dynamic_tick_gas_enabled", label)
    ek_tick_gas = _req_nonneg_int(raw, "ekubo_per_crossed_tick_gas", label)
    ws_tick_gas = _req_nonneg_int(raw, "wsteth_per_crossed_tick_gas", label)
    ek_0d_gas = _req_nonneg_int(raw, "ekubo_0d_gas", label)
    ws_0d_gas = _req_nonneg_int(raw, "wsteth_two_hop_0d_gas", label)
    seq_2tx_gas = _req_nonneg_int(raw, "sequential_2tx_gas", label)
    if (
        ek_tick_gas > _LIVE_DEPOSIT_REGIME_MAX_TICK_GAS
        or ws_tick_gas > _LIVE_DEPOSIT_REGIME_MAX_TICK_GAS
        or dynamic_tick_gas_enabled is not (ek_tick_gas > 0 or ws_tick_gas > 0)
        or ek_0d_gas < _LIVE_DEPOSIT_REGIME_MIN_TX_GAS
        or ws_0d_gas < _LIVE_DEPOSIT_REGIME_MIN_TX_GAS
        or seq_2tx_gas < 2 * _LIVE_DEPOSIT_REGIME_MIN_TX_GAS
    ):
        raise ValueError(f"{label} gas model / dynamic tick-gas invariants failed")

    rocket_storage_addr = raw.get("rocket_storage_address")
    resolved_dp_addr = raw.get("resolved_deposit_pool_address")
    legacy_dp_addr = raw.get("legacy_deposit_pool_address")
    dp_upgraded = _req_bool(raw, "deposit_pool_upgraded_from_legacy", label)
    reth_token_addr = raw.get("reth_token_address")
    if (
        rocket_storage_addr != _BURNABLE_COLLATERAL_ROCKET_STORAGE_ADDRESS
        or type(resolved_dp_addr) is not str
        or _DEPOSIT_PROBE_ADDR_RE.fullmatch(resolved_dp_addr) is None
        or resolved_dp_addr == _BURNABLE_COLLATERAL_ZERO_ADDRESS
        or legacy_dp_addr != _BURNABLE_COLLATERAL_LEGACY_DP_ADDRESS
        or dp_upgraded is not (resolved_dp_addr != legacy_dp_addr)
        or reth_token_addr != _BURNABLE_COLLATERAL_RETH_TOKEN_ADDRESS
    ):
        raise ValueError(f"{label} RocketStorage / DepositPool / rETH address invariants failed")

    reth_eth_s = _req_uint_str(raw, "reth_contract_eth_balance_wei", label)
    dp_bal_s = _req_uint_str(raw, "deposit_pool_balance_wei", label)
    dp_excess_s = _req_uint_str(raw, "deposit_pool_excess_balance_wei", label)
    dp_node_s = _opt_uint_str(raw, "deposit_pool_node_balance_wei", label)
    total_coll_s = _req_uint_str(raw, "reth_total_collateral_wei", label)
    conservation_verified = _req_bool(raw, "conservation_verified", label)
    queue_locked_s = _req_uint_str(raw, "queue_locked_deposit_pool_wei", label)
    imm_burn_s = _req_uint_str(raw, "immediately_burnable_eth_wei", label)
    legacy_excess_s = _opt_uint_str(raw, "legacy_deposit_pool_excess_balance_wei", label)
    legacy_phantom_s = _opt_uint_str(raw, "legacy_excess_phantom_wei", label)

    reth_eth = int(reth_eth_s, 10)
    dp_bal = int(dp_bal_s, 10)
    dp_excess = int(dp_excess_s, 10)
    dp_node = None if dp_node_s is None else int(dp_node_s, 10)
    total_coll = int(total_coll_s, 10)
    queue_locked = int(queue_locked_s, 10)
    imm_burn = int(imm_burn_s, 10)
    legacy_excess = None if legacy_excess_s is None else int(legacy_excess_s, 10)
    legacy_phantom = None if legacy_phantom_s is None else int(legacy_phantom_s, 10)
    if (
        reth_eth > _LIVE_DEPOSIT_REGIME_UINT256_MAX
        or dp_bal > _LIVE_DEPOSIT_REGIME_UINT256_MAX
        or dp_excess > _LIVE_DEPOSIT_REGIME_UINT256_MAX
        or (dp_node is not None and dp_node > _LIVE_DEPOSIT_REGIME_UINT256_MAX)
        or total_coll > _LIVE_DEPOSIT_REGIME_UINT256_MAX
        or queue_locked > _LIVE_DEPOSIT_REGIME_UINT256_MAX
        or imm_burn > _LIVE_DEPOSIT_REGIME_UINT256_MAX
        or (legacy_excess is not None and legacy_excess > _LIVE_DEPOSIT_REGIME_UINT256_MAX)
        or (legacy_phantom is not None and legacy_phantom > _LIVE_DEPOSIT_REGIME_UINT256_MAX)
    ):
        raise ValueError(f"{label} collateral balance fields exceed uint256 max")
    if (
        conservation_verified is not True
        or dp_excess > dp_bal
        or total_coll != reth_eth + dp_excess
        or queue_locked != dp_bal - dp_excess
        or imm_burn != total_coll
    ):
        raise ValueError(f"{label} 0-wei collateral conservation invariant failed")
    if legacy_excess is None:
        if legacy_phantom is not None:
            raise ValueError(
                f"{label}.legacy_excess_phantom_wei must be null without legacy excess"
            )
    else:
        if legacy_phantom is None:
            raise ValueError(
                f"{label}.legacy_excess_phantom_wei missing for non-null legacy excess"
            )
        if not dp_upgraded and legacy_excess != dp_excess:
            raise ValueError(
                f"{label}.legacy_deposit_pool_excess_balance_wei conflicts when not upgraded"
            )
        if legacy_phantom != max(0, legacy_excess - dp_excess):
            raise ValueError(f"{label}.legacy_excess_phantom_wei arithmetic mismatch")

    max_burn_s = _req_uint_str(raw, "max_burnable_reth_wei", label)
    max_burn = int(max_burn_s, 10)
    if max_burn > _LIVE_DEPOSIT_REGIME_UINT256_MAX:
        raise ValueError(f"{label}.max_burnable_reth_wei exceeds uint256 max")
    if max_burn != (imm_burn * _DUAL_DEEP_SHADOW_WAD) // exchange_rate_wad:
        raise ValueError(
            f"{label}.max_burnable_reth_wei conflicts with immediately_burnable_eth_wei"
        )

    immediate_actionability = raw.get("immediate_actionability")
    live_winner = raw.get("live_winner")
    best_single_route = raw.get("best_single_tx_route")
    if (
        type(immediate_actionability) is not str
        or immediate_actionability not in _BURNABLE_COLLATERAL_ACTIONABILITIES
        or type(live_winner) is not str
        or live_winner not in _LIVE_DEPOSIT_REGIME_DEPLOYABLE_WINNERS
        or type(best_single_route) is not str
        or best_single_route not in _LIVE_DEPOSIT_REGIME_SINGLE_ROUTES
    ):
        raise ValueError(f"{label} immediate actionability or route enum invalid")
    if (
        min_dual_leg_wei is not None
        and live_winner == _DUAL_DEEP_SHADOW_PLAN_2TX
        and max_burn < 2 * min_dual_leg_wei
    ):
        raise ValueError(
            f"{label} dual_2tx winner requires max_burnable_reth_wei >= 2 * min_dual_leg_reth_wei"
        )
    expected_actionability = _classify_burnable_collateral_actionability(
        immediately_burnable_eth_wei=imm_burn,
        max_burnable_reth_wei=max_burn,
        live_winner=live_winner,
    )
    if immediate_actionability != expected_actionability:
        raise ValueError(
            f"{label}.immediate_actionability conflicts with live_winner/immediately_burnable"
        )

    live_net_s = _req_uint_str(raw, "live_net_profit_wei", label)
    bs_net_s = _req_uint_str(raw, "best_single_tx_net_profit_wei", label)
    dual_net_s = _req_signed_int_str(raw, "dual_2tx_net_profit_wei", label)
    dual_gain_s = _req_signed_int_str(raw, "dual_2tx_gain_vs_best_single_wei", label)
    live_net = int(live_net_s, 10)
    bs_net = int(bs_net_s, 10)
    dual_net = int(dual_net_s, 10)
    dual_gain = int(dual_gain_s, 10)
    if live_net > _LIVE_DEPOSIT_REGIME_UINT256_MAX or bs_net > _LIVE_DEPOSIT_REGIME_UINT256_MAX:
        raise ValueError(f"{label} live profit fields exceed uint256 max")

    if best_single_route == _DUAL_DEEP_SHADOW_PLAN_NONE and bs_net != 0:
        raise ValueError(f"{label} none_profitable single route must carry 0 net profit")
    if live_winner == _DUAL_DEEP_SHADOW_PLAN_NONE:
        if (
            best_single_route != _DUAL_DEEP_SHADOW_PLAN_NONE
            or live_net != 0
            or bs_net != 0
            or dual_gain != 0
        ):
            raise ValueError(f"{label} none_profitable winner conflicts with profit/gain fields")
    elif live_winner == _DUAL_DEEP_SHADOW_PLAN_2TX:
        if (
            live_net != dual_net
            or dual_gain != dual_net - bs_net
            or (best_single_route != _DUAL_DEEP_SHADOW_PLAN_NONE and dual_gain <= 0)
        ):
            raise ValueError(f"{label} dual_2tx winner conflicts with net profit or gain")
    else:
        if (
            best_single_route != live_winner
            or live_net != bs_net
            or dual_net > bs_net
            or (dual_net < 0 and dual_gain != -bs_net)
            or (dual_net >= 0 and dual_gain not in (dual_net - bs_net, -bs_net))
        ):
            raise ValueError(f"{label} single-tx winner conflicts with net profit or dual gain")

    ek_be_s = _req_uint_str(raw, "ekubo_breakeven_base_fee_wei", label)
    ws_be_s = _req_uint_str(raw, "wsteth_breakeven_base_fee_wei", label)
    dual_be_s = _req_uint_str(raw, "dual_2tx_breakeven_base_fee_wei", label)
    overall_be_s = _req_uint_str(raw, "breakeven_base_fee_wei", label)
    ek_be = int(ek_be_s, 10)
    ws_be = int(ws_be_s, 10)
    dual_be = int(dual_be_s, 10)
    overall_be = int(overall_be_s, 10)
    if overall_be != max(ek_be, ws_be, dual_be) or overall_be > _LIVE_DEPOSIT_REGIME_UINT256_MAX:
        raise ValueError(f"{label}.breakeven_base_fee_wei conflicts with per-route breakevens")

    crossover_ref = raw.get("crossover_reference_single_route")
    if crossover_ref is not None and (
        type(crossover_ref) is not str or crossover_ref not in _LIVE_DEPOSIT_REGIME_CROSSOVER_ROUTES
    ):
        raise ValueError(f"{label}.crossover_reference_single_route invalid")
    if (
        best_single_route in _LIVE_DEPOSIT_REGIME_CROSSOVER_ROUTES
        and crossover_ref != best_single_route
    ):
        raise ValueError(
            f"{label}.crossover_reference_single_route conflicts with best_single_tx_route"
        )
    crossover_bf_s = _opt_uint_str(raw, "dual_vs_single_crossover_base_fee_wei", label)
    if crossover_ref is None and crossover_bf_s is not None:
        raise ValueError(
            f"{label}.dual_vs_single_crossover_base_fee_wei must be null without reference route"
        )
    if crossover_bf_s is not None and int(crossover_bf_s, 10) > _LIVE_DEPOSIT_REGIME_UINT256_MAX:
        raise ValueError(f"{label}.dual_vs_single_crossover_base_fee_wei exceeds uint256 max")

    if max_burn == 0 and (
        live_winner != _DUAL_DEEP_SHADOW_PLAN_NONE
        or dual_net != 0
        or overall_be != 0
        or crossover_ref is not None
        or crossover_bf_s is not None
    ):
        raise ValueError(
            f"{label} zero-burnable collateral conflicts with non-zero live assessment"
        )

    raw_small_prof = raw.get("smallest_profitable_megapool_inflow_wei")
    raw_small_dual = raw.get("smallest_dual_2tx_winning_megapool_inflow_wei")
    small_prof_s = (
        None
        if raw_small_prof is None
        else _req_pos_uint_str(raw, "smallest_profitable_megapool_inflow_wei", label)
    )
    small_dual_s = (
        None
        if raw_small_dual is None
        else _req_pos_uint_str(raw, "smallest_dual_2tx_winning_megapool_inflow_wei", label)
    )
    if small_prof_s is not None and int(small_prof_s, 10) > _LIVE_DEPOSIT_REGIME_UINT256_MAX:
        raise ValueError(f"{label}.smallest_profitable_megapool_inflow_wei exceeds uint256 max")
    if small_dual_s is not None and (
        int(small_dual_s, 10) > _LIVE_DEPOSIT_REGIME_UINT256_MAX
        or small_prof_s is None
        or int(small_prof_s, 10) > int(small_dual_s, 10)
    ):
        raise ValueError(f"{label} smallest megapool inflow thresholds are inconsistent")

    phantom_trap = _req_bool(raw, "phantom_liquidity_trap_detected", label)
    phantom_overstatement_s = _req_uint_str(raw, "phantom_profit_overstatement_wei", label)
    legacy_stale_phantom = _req_bool(raw, "legacy_stale_address_phantom_detected", label)
    naive_winner = raw.get("naive_deposit_pool_winner")
    naive_net_s = _req_uint_str(raw, "naive_deposit_pool_net_profit_wei", label)
    naive_be_s = _req_uint_str(raw, "naive_deposit_pool_breakeven_base_fee_wei", label)
    naive_crossover_bf_s = _opt_uint_str(
        raw, "naive_deposit_pool_dual_vs_single_crossover_base_fee_wei", label
    )
    if type(naive_winner) is not str or naive_winner not in _LIVE_DEPOSIT_REGIME_DEPLOYABLE_WINNERS:
        raise ValueError(f"{label}.naive_deposit_pool_winner invalid")
    phantom_overstatement = int(phantom_overstatement_s, 10)
    naive_net = int(naive_net_s, 10)
    naive_be = int(naive_be_s, 10)
    if (
        phantom_overstatement > _LIVE_DEPOSIT_REGIME_UINT256_MAX
        or naive_net > _LIVE_DEPOSIT_REGIME_UINT256_MAX
        or naive_be > _LIVE_DEPOSIT_REGIME_UINT256_MAX
        or (
            naive_crossover_bf_s is not None
            and int(naive_crossover_bf_s, 10) > _LIVE_DEPOSIT_REGIME_UINT256_MAX
        )
    ):
        raise ValueError(f"{label} phantom comparison fields exceed uint256 max")
    if naive_winner == _DUAL_DEEP_SHADOW_PLAN_NONE and naive_net != 0:
        raise ValueError(f"{label} naive none_profitable winner must carry 0 net profit")
    naive_max_burn = (dp_bal * _DUAL_DEEP_SHADOW_WAD) // exchange_rate_wad
    if (
        min_dual_leg_wei is not None
        and naive_winner == _DUAL_DEEP_SHADOW_PLAN_2TX
        and naive_max_burn < 2 * min_dual_leg_wei
    ):
        raise ValueError(
            f"{label} naive dual_2tx winner requires naive max burnable "
            ">= 2 * min_dual_leg_reth_wei"
        )
    if naive_max_burn == 0 and (
        naive_winner != _DUAL_DEEP_SHADOW_PLAN_NONE
        or naive_net != 0
        or naive_be != 0
        or naive_crossover_bf_s is not None
    ):
        raise ValueError(f"{label} zero-burnable naive deposit pool conflicts with non-zero fields")
    if dp_bal == imm_burn and (
        naive_winner != live_winner
        or naive_net != live_net
        or naive_be != overall_be
        or naive_crossover_bf_s != crossover_bf_s
    ):
        raise ValueError(
            f"{label} naive comparison conflicts with immediate assessment when balances match"
        )
    expected_overstatement = max(0, naive_net - live_net)
    if phantom_overstatement != expected_overstatement:
        raise ValueError(f"{label}.phantom_profit_overstatement_wei arithmetic mismatch")
    expected_phantom_trap = queue_locked > 0 and (
        naive_net > live_net
        or (
            naive_winner != _DUAL_DEEP_SHADOW_PLAN_NONE
            and live_winner == _DUAL_DEEP_SHADOW_PLAN_NONE
        )
    )
    if phantom_trap is not expected_phantom_trap:
        raise ValueError(f"{label}.phantom_liquidity_trap_detected semantic mismatch")
    expected_legacy_stale = dp_upgraded and legacy_phantom is not None and legacy_phantom > 0
    if legacy_stale_phantom is not expected_legacy_stale:
        raise ValueError(f"{label}.legacy_stale_address_phantom_detected semantic mismatch")

    size_count = _req_nonneg_int(raw, "size_count", label)
    ref_inflow_count = _req_nonneg_int(raw, "reference_megapool_inflow_count", label)
    bf_count = _req_nonneg_int(raw, "base_fee_count", label)
    frontier_cells = _req_nonneg_int(raw, "frontier_cell_count", label)
    dual_cells = _req_nonneg_int(raw, "dual_2tx_winning_frontier_cell_count", label)
    ek_cells = _req_nonneg_int(raw, "ekubo_winning_frontier_cell_count", label)
    ws_cells = _req_nonneg_int(raw, "wsteth_winning_frontier_cell_count", label)
    unprof_cells = _req_nonneg_int(raw, "unprofitable_frontier_cell_count", label)
    rust_elapsed_us = _req_nonneg_int(raw, "rust_eval_elapsed_us", label)

    zero_burn_sizes = len(
        {sz for sz in (imm_burn, dp_bal) if (sz * _DUAL_DEEP_SHADOW_WAD) // exchange_rate_wad == 0}
    )
    max_distinct_added = 1 if imm_burn == dp_bal else 2
    max_size_count = _LIVE_DEPOSIT_REGIME_MAX_SURGES + zero_burn_sizes
    if (
        ref_inflow_count < 1
        or size_count < ref_inflow_count + zero_burn_sizes
        or size_count > ref_inflow_count + max_distinct_added
        or size_count > max_size_count
        or bf_count < 1
        or bf_count > _LIVE_DEPOSIT_REGIME_MAX_BASE_FEES
        or frontier_cells != size_count * bf_count
        or dual_cells + ek_cells + ws_cells + unprof_cells != frontier_cells
    ):
        raise ValueError(f"{label} frontier cell counts are inconsistent")

    if (
        (
            (
                live_winner == _DUAL_DEEP_SHADOW_PLAN_2TX
                or naive_winner == _DUAL_DEEP_SHADOW_PLAN_2TX
            )
            and dual_cells < 1
        )
        or (
            (
                live_winner == _DUAL_DEEP_SHADOW_PLAN_EKUBO
                or naive_winner == _DUAL_DEEP_SHADOW_PLAN_EKUBO
            )
            and ek_cells < 1
        )
        or (
            (
                live_winner == _DUAL_DEEP_SHADOW_PLAN_WSTETH
                or naive_winner == _DUAL_DEEP_SHADOW_PLAN_WSTETH
            )
            and ws_cells < 1
        )
        or (
            (
                live_winner == _DUAL_DEEP_SHADOW_PLAN_NONE
                or naive_winner == _DUAL_DEEP_SHADOW_PLAN_NONE
            )
            and unprof_cells < 1
        )
        or (zero_burn_sizes > 0 and unprof_cells < zero_burn_sizes * bf_count)
        or (small_dual_s is not None and dual_cells < 1)
        or (small_prof_s is not None and dual_cells + ek_cells + ws_cells < 1)
    ):
        raise ValueError(
            f"{label} frontier winner cell counts conflict with live/naive/ref winners"
        )

    normalized: dict[str, Any] = {
        "available": True,
        "schema": _BURNABLE_COLLATERAL_REGIME_SCHEMA,
        "report_sha256": report_sha256,
        "capture_mode": capture_mode,
        "compute_backend": compute_backend,
        "python_parity_verified": python_parity_verified,
        "collateral_source": collateral_source,
        "capture_requests_used": capture_requests_used,
        "rpc_cost_usd_micros": 0,
        "block_number": block_number,
        "block_hash": block_hash,
        "block_timestamp": block_timestamp,
        "effective_base_fee_wei": effective_base_fee_s,
        "pinned_base_fee_wei": pinned_base_fee_s,
        "exchange_rate_wad": exchange_rate_s,
        "same_block_verified": True,
        "dynamic_tick_gas_enabled": dynamic_tick_gas_enabled,
        "ekubo_per_crossed_tick_gas": ek_tick_gas,
        "wsteth_per_crossed_tick_gas": ws_tick_gas,
        "ekubo_0d_gas": ek_0d_gas,
        "wsteth_two_hop_0d_gas": ws_0d_gas,
        "sequential_2tx_gas": seq_2tx_gas,
        "rocket_storage_address": rocket_storage_addr,
        "resolved_deposit_pool_address": resolved_dp_addr,
        "legacy_deposit_pool_address": legacy_dp_addr,
        "deposit_pool_upgraded_from_legacy": dp_upgraded,
        "reth_token_address": reth_token_addr,
        "reth_contract_eth_balance_wei": reth_eth_s,
        "deposit_pool_balance_wei": dp_bal_s,
        "deposit_pool_excess_balance_wei": dp_excess_s,
        "deposit_pool_node_balance_wei": dp_node_s,
        "reth_total_collateral_wei": total_coll_s,
        "conservation_verified": True,
        "queue_locked_deposit_pool_wei": queue_locked_s,
        "immediately_burnable_eth_wei": imm_burn_s,
        "legacy_deposit_pool_excess_balance_wei": legacy_excess_s,
        "legacy_excess_phantom_wei": legacy_phantom_s,
        "max_burnable_reth_wei": max_burn_s,
        "immediate_actionability": immediate_actionability,
        "live_winner": live_winner,
        "live_net_profit_wei": live_net_s,
        "best_single_tx_route": best_single_route,
        "best_single_tx_net_profit_wei": bs_net_s,
        "dual_2tx_net_profit_wei": dual_net_s,
        "dual_2tx_gain_vs_best_single_wei": dual_gain_s,
        "ekubo_breakeven_base_fee_wei": ek_be_s,
        "wsteth_breakeven_base_fee_wei": ws_be_s,
        "dual_2tx_breakeven_base_fee_wei": dual_be_s,
        "breakeven_base_fee_wei": overall_be_s,
        "crossover_reference_single_route": crossover_ref,
        "dual_vs_single_crossover_base_fee_wei": crossover_bf_s,
        "smallest_profitable_megapool_inflow_wei": small_prof_s,
        "smallest_dual_2tx_winning_megapool_inflow_wei": small_dual_s,
        "phantom_liquidity_trap_detected": phantom_trap,
        "phantom_profit_overstatement_wei": phantom_overstatement_s,
        "legacy_stale_address_phantom_detected": legacy_stale_phantom,
        "naive_deposit_pool_winner": naive_winner,
        "naive_deposit_pool_net_profit_wei": naive_net_s,
        "naive_deposit_pool_breakeven_base_fee_wei": naive_be_s,
        "naive_deposit_pool_dual_vs_single_crossover_base_fee_wei": naive_crossover_bf_s,
        "size_count": size_count,
        "reference_megapool_inflow_count": ref_inflow_count,
        "base_fee_count": bf_count,
        "frontier_cell_count": frontier_cells,
        "dual_2tx_winning_frontier_cell_count": dual_cells,
        "ekubo_winning_frontier_cell_count": ek_cells,
        "wsteth_winning_frontier_cell_count": ws_cells,
        "unprofitable_frontier_cell_count": unprof_cells,
        "rust_eval_elapsed_us": rust_elapsed_us,
        "shadow_only": True,
        "observation_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    if min_dual_leg_s is not None:
        normalized["min_dual_leg_reth_wei"] = min_dual_leg_s
    return normalized


def _build_reth_saturn_exit_settlement_forecast(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_saturn_exit_settlement_forecast`` fail-closed."""
    label = "reth_saturn_exit_settlement_forecast"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if not set(raw).issubset(_SATURN_EXIT_SETTLEMENT_FORECAST_SECTION_KEYS) or any(
            raw.get(field) is not None
            for field in _SATURN_EXIT_SETTLEMENT_FORECAST_EMPTY_NON_AUTH_FIELDS
        ):
            raise ValueError("conflicting reth_saturn_exit_settlement_forecast availability")
        return _empty_reth_saturn_exit_settlement_forecast()
    if available is not True:
        raise ValueError(f"{label}.available must be a boolean")
    if set(raw) != _SATURN_EXIT_SETTLEMENT_FORECAST_SECTION_KEYS:
        raise ValueError(f"{label} must carry exact section keys")

    if raw.get("schema") != _SATURN_EXIT_SETTLEMENT_FORECAST_SCHEMA:
        raise ValueError(f"{label}.schema must be {_SATURN_EXIT_SETTLEMENT_FORECAST_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    forecast_binding_sha256 = _req_sha256(raw, "forecast_binding_sha256", label)
    if (
        raw.get("shadow_only") is not True
        or raw.get("observation_only") is not True
        or type(raw.get("rpc_cost_usd_micros")) is not int
        or raw.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock shadow/observation-only/USD-0")

    capture_mode = raw.get("capture_mode")
    el_requests_used = _req_nonneg_int(raw, "el_requests_used", label)
    if type(capture_mode) is not str or capture_mode not in _SATURN_EXIT_FORECAST_CAPTURE_MODES:
        raise ValueError(f"{label}.capture_mode invalid")
    if capture_mode == _SATURN_EXIT_FORECAST_CAPTURE_OFFLINE:
        if el_requests_used != 0:
            raise ValueError(f"{label} offline capture_mode requires el_requests_used == 0")
    elif el_requests_used != _SATURN_EXIT_FORECAST_LIVE_REQUESTS:
        raise ValueError(
            f"{label} live capture_mode requires el_requests_used == "
            f"{_SATURN_EXIT_FORECAST_LIVE_REQUESTS}"
        )

    block_number = _req_nonneg_int(raw, "block_number", label)
    block_hash = raw.get("block_hash")
    abi_version = raw.get("abi_version")
    if (
        block_number < 1
        or block_number > _SATURN_EXIT_FORECAST_UINT64_MAX
        or type(block_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(block_hash) is None
        or block_hash == _SATURN_EXIT_FORECAST_ZERO_HASH32
        or type(abi_version) is not str
        or abi_version not in _SATURN_EXIT_FORECAST_ABI_VERSIONS
    ):
        raise ValueError(f"{label} block binding or abi_version invalid")

    target_rate_s = _req_uint_str(raw, "target_collateral_rate_wad", label)
    target_eth_s = _req_uint_str(raw, "target_collateral_eth_wei", label)
    reth_bal_s = _req_uint_str(raw, "reth_contract_eth_balance_wei", label)
    dp_excess_s = _req_uint_str(raw, "deposit_pool_excess_balance_wei", label)
    imm_burn_s = _req_uint_str(raw, "immediately_burnable_eth_wei", label)
    shortfall_s = _req_uint_str(raw, "collateral_shortfall_eth_wei", label)
    conservation_verified = _req_bool(raw, "reth_total_collateral_conservation_verified", label)
    buffer_accepts = _req_bool(raw, "buffer_accepts_direct_retention", label)

    target_rate = int(target_rate_s, 10)
    target_eth = int(target_eth_s, 10)
    reth_bal = int(reth_bal_s, 10)
    dp_excess = int(dp_excess_s, 10)
    imm_burn = int(imm_burn_s, 10)
    shortfall = int(shortfall_s, 10)
    if (
        target_rate > _SATURN_EXIT_FORECAST_WAD
        or target_eth > _SATURN_EXIT_FORECAST_UINT256_MAX
        or reth_bal > _SATURN_EXIT_FORECAST_UINT256_MAX
        or dp_excess > _SATURN_EXIT_FORECAST_UINT256_MAX
        or imm_burn > _SATURN_EXIT_FORECAST_UINT256_MAX
        or shortfall > _SATURN_EXIT_FORECAST_UINT256_MAX
    ):
        raise ValueError(f"{label} collateral buffer numeric fields exceed bounds")
    if target_rate == 0 and target_eth != 0:
        raise ValueError(f"{label}.target_collateral_eth_wei must be 0 when target rate is 0")
    if (
        conservation_verified is not True
        or imm_burn != reth_bal + dp_excess
        or shortfall != max(0, target_eth - reth_bal)
        or buffer_accepts is not (shortfall > 0)
    ):
        raise ValueError(f"{label} 0-wei collateral buffer / conservation invariant failed")

    dp_bal_s = _req_uint_str(raw, "deposit_pool_balance_wei", label)
    dp_node_s = _opt_uint_str(raw, "deposit_pool_node_balance_wei", label)
    mq_cap_s = _req_uint_str(raw, "minipool_queue_effective_capacity_wei", label)
    req_total_s = _req_uint_str(raw, "requested_total_wei", label)
    q_demand_s = _req_uint_str(raw, "queue_total_demand_wei", label)
    q_deficit_s = _req_uint_str(raw, "queue_deficit_to_excess_wei", label)
    dp_excess_id_verified = _req_bool(raw, "deposit_pool_excess_identity_verified", label)
    dp_is_queue_locked = _req_bool(raw, "deposit_pool_is_queue_locked", label)

    dp_bal = int(dp_bal_s, 10)
    dp_node = None if dp_node_s is None else int(dp_node_s, 10)
    mq_cap = int(mq_cap_s, 10)
    req_total = int(req_total_s, 10)
    q_demand = int(q_demand_s, 10)
    q_deficit = int(q_deficit_s, 10)
    if (
        dp_bal > _SATURN_EXIT_FORECAST_UINT256_MAX
        or (dp_node is not None and dp_node > _SATURN_EXIT_FORECAST_UINT256_MAX)
        or mq_cap > _SATURN_EXIT_FORECAST_UINT256_MAX
        or req_total > _SATURN_EXIT_FORECAST_UINT256_MAX
        or q_demand > _SATURN_EXIT_FORECAST_UINT256_MAX
        or q_deficit > _SATURN_EXIT_FORECAST_UINT256_MAX
    ):
        raise ValueError(f"{label} deposit pool queue fields exceed uint256 max")
    if (
        dp_excess_id_verified is not True
        or q_demand != mq_cap + req_total
        or dp_excess != max(0, dp_bal - q_demand)
        or q_deficit != max(0, q_demand - dp_bal)
        or dp_is_queue_locked is not (dp_excess == 0 and q_demand > 0)
    ):
        raise ValueError(f"{label} 0-wei DepositPool queue demand / excess identity failed")

    tracked_mps = _req_nonneg_int(raw, "tracked_megapool_count", label)
    exiting_mps = _req_nonneg_int(raw, "megapools_with_exiting_validators", label)
    total_active = _req_nonneg_int(raw, "total_active_validator_count", label)
    total_exiting = _req_nonneg_int(raw, "total_exiting_validator_count", label)
    total_locked = _req_nonneg_int(raw, "total_locked_validator_count", label)
    if (
        tracked_mps > _SATURN_EXIT_FORECAST_MAX_MEGAPOOLS
        or exiting_mps > tracked_mps
        or total_active > tracked_mps * _SATURN_EXIT_FORECAST_MAX_VALIDATORS_PER_MP
        or total_exiting > total_active
        or total_locked > total_active
        or (exiting_mps > 0) != (total_exiting > 0)
        or total_exiting < exiting_mps
    ):
        raise ValueError(f"{label} Megapool / validator count invariants failed")

    to_user_s = _req_uint_str(raw, "total_exiting_to_user_eth_wei", label)
    to_node_s = _req_uint_str(raw, "total_exiting_to_node_eth_wei", label)
    debt_repaid_s = _req_uint_str(raw, "total_exiting_debt_repaid_eth_wei", label)
    agg_retained_s = _req_uint_str(raw, "aggregate_retained_burnable_eth_wei", label)
    agg_swept_s = _req_uint_str(raw, "aggregate_swept_to_deposit_pool_eth_wei", label)
    rem_shortfall_s = _req_uint_str(raw, "remaining_collateral_shortfall_after_exits_wei", label)
    agg_bypasses = _req_bool(raw, "aggregate_bypasses_deposit_pool_queue", label)

    to_user = int(to_user_s, 10)
    to_node = int(to_node_s, 10)
    debt_repaid = int(debt_repaid_s, 10)
    agg_retained = int(agg_retained_s, 10)
    agg_swept = int(agg_swept_s, 10)
    rem_shortfall = int(rem_shortfall_s, 10)
    if (
        to_user > _SATURN_EXIT_FORECAST_UINT256_MAX
        or to_node > _SATURN_EXIT_FORECAST_UINT256_MAX
        or debt_repaid > _SATURN_EXIT_FORECAST_UINT256_MAX
        or agg_retained > _SATURN_EXIT_FORECAST_UINT256_MAX
        or agg_swept > _SATURN_EXIT_FORECAST_UINT256_MAX
        or rem_shortfall > _SATURN_EXIT_FORECAST_UINT256_MAX
    ):
        raise ValueError(f"{label} exiting principal / retention fields exceed uint256 max")
    if (
        to_user + to_node != total_exiting * _SATURN_EXIT_FORECAST_VAL_DEPOSIT_WEI
        or debt_repaid > to_user
        or agg_retained + agg_swept != to_user
        or agg_retained != min(to_user, shortfall)
        or rem_shortfall != shortfall - agg_retained
        or agg_bypasses is not (agg_swept == 0 and to_user > 0)
    ):
        raise ValueError(f"{label} exiting principal / retention / sweep invariants failed")

    dual_2tx_mps = _req_nonneg_int(raw, "dual_deep_2tx_zone_megapool_count", label)
    ekubo_mps = _req_nonneg_int(raw, "ekubo_direct_zone_megapool_count", label)
    below_min_mps = _req_nonneg_int(raw, "below_min_profitable_megapool_count", label)
    if dual_2tx_mps + ekubo_mps + below_min_mps != tracked_mps:
        raise ValueError(f"{label} regime zone Megapool counts must sum to tracked_megapool_count")

    no_ex_epochs = _req_nonneg_int(raw, "no_exclusive_window_epochs", label)
    no_ex_sec = _req_nonneg_int(raw, "no_exclusive_window_seconds", label)
    sf_epochs = _req_nonneg_int(raw, "shortfall_delay_epochs", label)
    dissolve_sec = _req_nonneg_int(raw, "time_before_dissolve_seconds", label)
    if (
        no_ex_epochs > _SATURN_EXIT_FORECAST_MAX_DELAY_EPOCHS
        or no_ex_sec != no_ex_epochs * _SATURN_EXIT_FORECAST_EPOCH_SECONDS
        or sf_epochs > _SATURN_EXIT_FORECAST_MAX_DELAY_EPOCHS
        or dissolve_sec > _SATURN_EXIT_FORECAST_MAX_DISSOLVE_SECONDS
    ):
        raise ValueError(f"{label} protocol timing delay invariants failed")

    earliest_mp = raw.get("earliest_cl_megapool")
    earliest_utc = raw.get("earliest_cl_unlock_utc")
    earliest_secs = raw.get("earliest_cl_seconds_until_unlock")
    if earliest_mp is None:
        if earliest_utc is not None or earliest_secs is not None:
            raise ValueError(f"{label} earliest CL unlock fields must all be null together")
    else:
        if (
            tracked_mps < 1
            or type(earliest_mp) is not str
            or _DEPOSIT_PROBE_ADDR_RE.fullmatch(earliest_mp) is None
            or earliest_mp == _SATURN_EXIT_FORECAST_ZERO_ADDRESS
            or not _is_canonical_utc_str(earliest_utc)
            or type(earliest_secs) is not int
            or earliest_secs < 0
            or earliest_secs > _SATURN_EXIT_FORECAST_UINT64_MAX
        ):
            raise ValueError(f"{label} earliest CL unlock fields invalid")

    return {
        "available": True,
        "schema": _SATURN_EXIT_SETTLEMENT_FORECAST_SCHEMA,
        "report_sha256": report_sha256,
        "forecast_binding_sha256": forecast_binding_sha256,
        "capture_mode": capture_mode,
        "block_number": block_number,
        "block_hash": block_hash,
        "abi_version": abi_version,
        "el_requests_used": el_requests_used,
        "rpc_cost_usd_micros": 0,
        "target_collateral_rate_wad": target_rate_s,
        "target_collateral_eth_wei": target_eth_s,
        "reth_contract_eth_balance_wei": reth_bal_s,
        "deposit_pool_excess_balance_wei": dp_excess_s,
        "immediately_burnable_eth_wei": imm_burn_s,
        "collateral_shortfall_eth_wei": shortfall_s,
        "reth_total_collateral_conservation_verified": True,
        "buffer_accepts_direct_retention": buffer_accepts,
        "deposit_pool_balance_wei": dp_bal_s,
        "deposit_pool_node_balance_wei": dp_node_s,
        "minipool_queue_effective_capacity_wei": mq_cap_s,
        "requested_total_wei": req_total_s,
        "queue_total_demand_wei": q_demand_s,
        "queue_deficit_to_excess_wei": q_deficit_s,
        "deposit_pool_excess_identity_verified": True,
        "deposit_pool_is_queue_locked": dp_is_queue_locked,
        "tracked_megapool_count": tracked_mps,
        "megapools_with_exiting_validators": exiting_mps,
        "total_active_validator_count": total_active,
        "total_exiting_validator_count": total_exiting,
        "total_locked_validator_count": total_locked,
        "total_exiting_to_user_eth_wei": to_user_s,
        "total_exiting_to_node_eth_wei": to_node_s,
        "total_exiting_debt_repaid_eth_wei": debt_repaid_s,
        "aggregate_retained_burnable_eth_wei": agg_retained_s,
        "aggregate_swept_to_deposit_pool_eth_wei": agg_swept_s,
        "remaining_collateral_shortfall_after_exits_wei": rem_shortfall_s,
        "aggregate_bypasses_deposit_pool_queue": agg_bypasses,
        "dual_deep_2tx_zone_megapool_count": dual_2tx_mps,
        "ekubo_direct_zone_megapool_count": ekubo_mps,
        "below_min_profitable_megapool_count": below_min_mps,
        "no_exclusive_window_epochs": no_ex_epochs,
        "no_exclusive_window_seconds": no_ex_sec,
        "shortfall_delay_epochs": sf_epochs,
        "time_before_dissolve_seconds": dissolve_sec,
        "earliest_cl_megapool": earliest_mp,
        "earliest_cl_unlock_utc": earliest_utc,
        "earliest_cl_seconds_until_unlock": earliest_secs,
        "shadow_only": True,
        "observation_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _build_reth_curve_venues_probe(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_curve_venues_probe`` fail-closed."""
    label = "reth_curve_venues_probe"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if not set(raw).issubset(_CURVE_VENUES_PROBE_SECTION_KEYS) or any(
            raw.get(field) is not None for field in _CURVE_VENUES_PROBE_EMPTY_NON_AUTH_FIELDS
        ):
            raise ValueError("conflicting reth_curve_venues_probe availability")
        return _empty_reth_curve_venues_probe()
    if available is not True:
        raise ValueError(f"{label}.available must be a boolean")
    if set(raw) != _CURVE_VENUES_PROBE_SECTION_KEYS:
        raise ValueError(f"{label} must carry exact section keys")

    if raw.get("status") != "verified":
        raise ValueError(f"{label}.status must be 'verified'")
    if raw.get("schema") != _CURVE_VENUES_PROBE_SCHEMA:
        raise ValueError(f"{label}.schema must be {_CURVE_VENUES_PROBE_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    source_file_sha256 = _req_sha256(raw, "source_file_sha256", label)
    if (
        raw.get("shadow_only") is not True
        or raw.get("observation_only") is not True
        or type(raw.get("rpc_cost_usd_micros")) is not int
        or raw.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock shadow/observation-only/USD-0")

    block_number = _req_nonneg_int(raw, "block_number", label)
    block_hash = raw.get("block_hash")
    probe_mode = raw.get("probe_mode")
    rpc_requests_used = _req_nonneg_int(raw, "rpc_requests_used", label)
    if (
        block_number < 1
        or block_number > _SATURN_EXIT_FORECAST_UINT64_MAX
        or type(block_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(block_hash) is None
        or block_hash == _SATURN_EXIT_FORECAST_ZERO_HASH32
        or type(probe_mode) is not str
        or probe_mode not in _CURVE_VENUES_CAPTURE_MODES
    ):
        raise ValueError(f"{label} block binding or probe_mode invalid")
    if probe_mode == _CURVE_VENUES_CAPTURE_OFFLINE:
        if rpc_requests_used != 0:
            raise ValueError(f"{label} offline probe_mode requires rpc_requests_used == 0")
    elif rpc_requests_used not in (_CURVE_VENUES_LIVE_2RPC, _CURVE_VENUES_LIVE_3RPC):
        raise ValueError(f"{label} live probe_mode requires rpc_requests_used in (2, 3)")

    pool_count = _req_nonneg_int(raw, "pool_count", label)
    verified_pool_count = _req_nonneg_int(raw, "verified_pool_count", label)
    expected_pools = len(_CURVE_VENUES_CANONICAL_POOLS)
    if pool_count != expected_pools or verified_pool_count != pool_count:
        raise ValueError(f"{label} pool counts must equal {expected_pools}")

    total_reth_s = _req_uint_str(raw, "total_reth_reserve_wei", label)
    total_tvl_s = _opt_uint_str(raw, "total_tvl_eth_wei", label)
    total_reth = int(total_reth_s, 10)
    total_tvl = None if total_tvl_s is None else int(total_tvl_s, 10)
    if total_reth > _SATURN_EXIT_FORECAST_UINT256_MAX or (
        total_tvl is not None and total_tvl > _SATURN_EXIT_FORECAST_UINT256_MAX
    ):
        raise ValueError(f"{label} reserve or TVL exceeds uint256 max")

    adapter_verdict = raw.get("adapter_verdict")
    if type(adapter_verdict) is not str or adapter_verdict not in _CURVE_VENUES_ADAPTER_VERDICTS:
        raise ValueError(f"{label}.adapter_verdict invalid")

    raw_qualifying = raw.get("qualifying_pool_keys")
    if not isinstance(raw_qualifying, list) or any(
        type(k) is not str or k not in _CURVE_VENUES_PROBE_CANONICAL_ORDER for k in raw_qualifying
    ):
        raise ValueError(f"{label}.qualifying_pool_keys must be a list of canonical pool keys")
    qualifying_pool_keys = [str(k) for k in raw_qualifying]
    if len(set(qualifying_pool_keys)) != len(qualifying_pool_keys):
        raise ValueError(f"{label}.qualifying_pool_keys contains duplicate entries")
    canonical_orders = [_CURVE_VENUES_PROBE_CANONICAL_ORDER[k] for k in qualifying_pool_keys]
    if canonical_orders != sorted(canonical_orders):
        raise ValueError(f"{label}.qualifying_pool_keys must preserve canonical pool order")
    qualifying_direct = [
        k for k in qualifying_pool_keys if k in _CURVE_VENUES_PROBE_DIRECT_POOL_KEYS
    ]
    qualifying_wsteth = [
        k for k in qualifying_pool_keys if k in _CURVE_VENUES_PROBE_WSTETH_POOL_KEYS
    ]
    expected_verdict = _compute_curve_adapter_verdict(
        qualifying_direct_pools=qualifying_direct,
        qualifying_wsteth_second_leg_pools=qualifying_wsteth,
    )
    if adapter_verdict != expected_verdict:
        raise ValueError(f"{label}.adapter_verdict conflicts with qualifying_pool_keys")
    if qualifying_pool_keys and total_reth == 0:
        raise ValueError(f"{label} qualifying pools require positive total_reth_reserve_wei")

    best_direct_pool = raw.get("best_direct_pool_key")
    best_direct_edge = raw.get("best_direct_edge_bps")
    if best_direct_pool is None:
        if best_direct_edge is not None:
            raise ValueError(f"{label} best_direct_edge_bps must be null when pool is null")
    else:
        if (
            type(best_direct_pool) is not str
            or best_direct_pool not in _CURVE_VENUES_PROBE_DIRECT_POOL_KEYS
            or type(best_direct_edge) is not int
            or not (
                _CURVE_VENUES_PROBE_EDGE_BPS_MIN
                <= best_direct_edge
                <= _CURVE_VENUES_PROBE_EDGE_BPS_MAX
            )
        ):
            raise ValueError(f"{label} best_direct pool or edge invalid")

    best_wsteth_pool = raw.get("best_wsteth_pool_key")
    best_wsteth_edge = raw.get("best_wsteth_edge_bps")
    if best_wsteth_pool is None:
        if best_wsteth_edge is not None:
            raise ValueError(f"{label} best_wsteth_edge_bps must be null when pool is null")
    else:
        if (
            type(best_wsteth_pool) is not str
            or best_wsteth_pool not in _CURVE_VENUES_PROBE_WSTETH_POOL_KEYS
            or type(best_wsteth_edge) is not int
            or not (
                _CURVE_VENUES_PROBE_EDGE_BPS_MIN
                <= best_wsteth_edge
                <= _CURVE_VENUES_PROBE_EDGE_BPS_MAX
            )
        ):
            raise ValueError(f"{label} best_wsteth pool or edge invalid")

    eip170_remaining = _req_nonneg_int(raw, "eip170_remaining_bytes", label)
    if eip170_remaining != _CURVE_VENUES_EIP170_MARGIN_BYTES:
        raise ValueError(
            f"{label}.eip170_remaining_bytes must be {_CURVE_VENUES_EIP170_MARGIN_BYTES}"
        )

    return {
        "available": True,
        "status": "verified",
        "schema": _CURVE_VENUES_PROBE_SCHEMA,
        "report_sha256": report_sha256,
        "source_file_sha256": source_file_sha256,
        "block_number": block_number,
        "block_hash": block_hash,
        "probe_mode": probe_mode,
        "rpc_requests_used": rpc_requests_used,
        "pool_count": pool_count,
        "verified_pool_count": verified_pool_count,
        "total_reth_reserve_wei": total_reth_s,
        "total_tvl_eth_wei": total_tvl_s,
        "adapter_verdict": adapter_verdict,
        "best_direct_pool_key": best_direct_pool,
        "best_direct_edge_bps": best_direct_edge,
        "best_wsteth_pool_key": best_wsteth_pool,
        "best_wsteth_edge_bps": best_wsteth_edge,
        "qualifying_pool_keys": qualifying_pool_keys,
        "eip170_remaining_bytes": eip170_remaining,
        "rpc_cost_usd_micros": 0,
        "shadow_only": True,
        "observation_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _build_reth_dual_deep_crossover_sweep(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_dual_deep_crossover_sweep`` fail-closed."""
    label = "reth_dual_deep_crossover_sweep"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if not set(raw).issubset(_DUAL_DEEP_CROSSOVER_SWEEP_SECTION_KEYS) or any(
            raw.get(field) is not None for field in _DUAL_DEEP_CROSSOVER_SWEEP_EMPTY_NON_AUTH_FIELDS
        ):
            raise ValueError("conflicting reth_dual_deep_crossover_sweep availability")
        return _empty_reth_dual_deep_crossover_sweep()
    if available is not True:
        raise ValueError(f"{label}.available must be a boolean")
    if set(raw) != _DUAL_DEEP_CROSSOVER_SWEEP_SECTION_KEYS:
        raise ValueError(f"{label} must carry exact section keys")

    if raw.get("status") != "verified":
        raise ValueError(f"{label}.status must be 'verified'")
    if raw.get("schema") != _DUAL_DEEP_CROSSOVER_SWEEP_SCHEMA:
        raise ValueError(f"{label}.schema must be {_DUAL_DEEP_CROSSOVER_SWEEP_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    source_file_sha256 = _req_sha256(raw, "source_file_sha256", label)
    if (
        raw.get("shadow_only") is not True
        or raw.get("unsigned_only") is not True
        or raw.get("raw_signed_tx_present") is not False
        or raw.get("broadcast_attempted") is not False
        or raw.get("all_safety_invariants_passed") is not True
        or type(raw.get("rpc_cost_usd_micros")) is not int
        or raw.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock unsigned/shadow/zero-broadcast/USD-0")

    block_number = _req_nonneg_int(raw, "block_number", label)
    block_hash = raw.get("block_hash")
    sweep_capture_mode = raw.get("sweep_capture_mode")
    total_rpc_requests = _req_nonneg_int(raw, "total_rpc_requests_used", label)
    if (
        block_number < 1
        or block_number > _SATURN_EXIT_FORECAST_UINT64_MAX
        or type(block_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(block_hash) is None
        or block_hash == _SATURN_EXIT_FORECAST_ZERO_HASH32
        or type(sweep_capture_mode) is not str
        or sweep_capture_mode not in _DUAL_DEEP_SWEEP_CAPTURE_MODES
        or total_rpc_requests > _SATURN_EXIT_FORECAST_UINT64_MAX
    ):
        raise ValueError(f"{label} block binding or capture mode invalid")
    if sweep_capture_mode == _DUAL_DEEP_SWEEP_CAPTURE_OFFLINE and total_rpc_requests != 0:
        raise ValueError(f"{label} offline capture mode requires total_rpc_requests_used == 0")

    surge_count = _req_nonneg_int(raw, "surge_count", label)
    if not (
        _DUAL_DEEP_CROSSOVER_SWEEP_MIN_SURGES
        <= surge_count
        <= _DUAL_DEEP_CROSSOVER_SWEEP_MAX_SURGES
    ):
        raise ValueError(f"{label}.surge_count out of bounds")

    min_surge_s = _req_pos_uint_str(raw, "min_surge_eth_wei", label)
    max_surge_s = _req_pos_uint_str(raw, "max_surge_eth_wei", label)
    base_fee_s = _req_uint_str(raw, "effective_base_fee_wei", label)
    min_surge = int(min_surge_s, 10)
    max_surge = int(max_surge_s, 10)
    base_fee = int(base_fee_s, 10)
    if (
        min_surge > _SATURN_EXIT_FORECAST_UINT256_MAX
        or max_surge > _SATURN_EXIT_FORECAST_UINT256_MAX
        or base_fee > _SATURN_EXIT_FORECAST_UINT256_MAX
        or min_surge >= max_surge
    ):
        raise ValueError(f"{label} surge range or effective_base_fee_wei invalid")

    concentrate_bribe = _req_bool(raw, "concentrate_bribe_on_final_tx", label)
    crossover_detected = _req_bool(raw, "crossover_detected", label)
    monotonic_crossover = _req_bool(raw, "monotonic_crossover", label)

    high_single_raw = raw.get("highest_single_tx_surge_eth_wei")
    if high_single_raw is None:
        high_single_s: str | None = None
        high_single: int | None = None
    else:
        high_single_s = _req_pos_uint_str(raw, "highest_single_tx_surge_eth_wei", label)
        high_single = int(high_single_s, 10)
        if not (min_surge <= high_single <= max_surge):
            raise ValueError(f"{label}.highest_single_tx_surge_eth_wei outside sweep range")

    low_dual_raw = raw.get("lowest_dual_2tx_surge_eth_wei")
    if low_dual_raw is None:
        low_dual_s: str | None = None
        low_dual: int | None = None
    else:
        low_dual_s = _req_pos_uint_str(raw, "lowest_dual_2tx_surge_eth_wei", label)
        low_dual = int(low_dual_s, 10)
        if not (min_surge <= low_dual <= max_surge):
            raise ValueError(f"{label}.lowest_dual_2tx_surge_eth_wei outside sweep range")

    expected_crossover = high_single is not None and low_dual is not None
    if crossover_detected is not expected_crossover:
        raise ValueError(f"{label}.crossover_detected disagrees with boundary surges")
    if expected_crossover:
        if (
            high_single is None
            or low_dual is None
            or high_single == low_dual
            or monotonic_crossover is not (high_single < low_dual)
        ):
            raise ValueError(f"{label} crossover monotonicity invariant failed")
    elif monotonic_crossover is not True:
        raise ValueError(f"{label}.monotonic_crossover must be true when crossover_detected=false")

    max_gain_s = _req_signed_int_str(raw, "max_dual_2tx_gain_wei", label)
    max_gain = int(max_gain_s, 10)
    if abs(max_gain) > _SATURN_EXIT_FORECAST_UINT256_MAX:
        raise ValueError(f"{label}.max_dual_2tx_gain_wei exceeds uint256 magnitude")

    max_bribe_share_bps = _req_nonneg_int(raw, "max_final_tx_bribe_share_bps", label)
    if max_bribe_share_bps > _BPS_DENOM:
        raise ValueError(f"{label}.max_final_tx_bribe_share_bps exceeds {_BPS_DENOM}")

    osaka_invocations = _req_nonneg_int(raw, "osaka_drill_invocations", label)
    osaka_evaluated = _req_bool(raw, "osaka_parity_evaluated", label)
    all_winner_agreed = raw.get("all_osaka_winner_agreed")
    max_drift_bps = raw.get("max_osaka_drift_bps")
    if osaka_invocations not in (0, 1) or osaka_evaluated is not (osaka_invocations == 1):
        raise ValueError(f"{label} osaka_drill_invocations conflicts with osaka_parity_evaluated")
    if not osaka_evaluated:
        if all_winner_agreed is not None or max_drift_bps is not None:
            raise ValueError(
                f"{label} Osaka parity fields must be null when osaka_parity_evaluated=false"
            )
    elif (
        type(all_winner_agreed) is not bool
        or type(max_drift_bps) is not int
        or max_drift_bps < 0
        or max_drift_bps > _SATURN_EXIT_FORECAST_UINT64_MAX
    ):
        raise ValueError(f"{label} Osaka parity fields invalid when osaka_parity_evaluated=true")

    return {
        "available": True,
        "status": "verified",
        "schema": _DUAL_DEEP_CROSSOVER_SWEEP_SCHEMA,
        "report_sha256": report_sha256,
        "source_file_sha256": source_file_sha256,
        "block_number": block_number,
        "block_hash": block_hash,
        "sweep_capture_mode": sweep_capture_mode,
        "total_rpc_requests_used": total_rpc_requests,
        "osaka_drill_invocations": osaka_invocations,
        "surge_count": surge_count,
        "min_surge_eth_wei": min_surge_s,
        "max_surge_eth_wei": max_surge_s,
        "effective_base_fee_wei": base_fee_s,
        "concentrate_bribe_on_final_tx": concentrate_bribe,
        "crossover_detected": crossover_detected,
        "highest_single_tx_surge_eth_wei": high_single_s,
        "lowest_dual_2tx_surge_eth_wei": low_dual_s,
        "monotonic_crossover": monotonic_crossover,
        "max_dual_2tx_gain_wei": max_gain_s,
        "max_final_tx_bribe_share_bps": max_bribe_share_bps,
        "osaka_parity_evaluated": osaka_evaluated,
        "all_osaka_winner_agreed": all_winner_agreed,
        "max_osaka_drift_bps": max_drift_bps,
        "all_safety_invariants_passed": True,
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


def _build_reth_tri_deep_curve_eval(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_tri_deep_curve_eval`` fail-closed."""
    label = "reth_tri_deep_curve_eval"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if not set(raw).issubset(_TRI_DEEP_CURVE_EVAL_SECTION_KEYS) or any(
            raw.get(field) is not None for field in _TRI_DEEP_CURVE_EVAL_EMPTY_NON_AUTH_FIELDS
        ):
            raise ValueError("conflicting reth_tri_deep_curve_eval availability")
        return _empty_reth_tri_deep_curve_eval()
    if available is not True:
        raise ValueError(f"{label}.available must be a boolean")
    if set(raw) != _TRI_DEEP_CURVE_EVAL_SECTION_KEYS:
        raise ValueError(f"{label} must carry exact section keys")

    if raw.get("status") != "verified":
        raise ValueError(f"{label}.status must be 'verified'")
    if raw.get("schema") != _TRI_DEEP_CURVE_EVAL_SCHEMA:
        raise ValueError(f"{label}.schema must be {_TRI_DEEP_CURVE_EVAL_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    eval_binding_sha256 = _req_sha256(raw, "eval_binding_sha256", label)
    source_file_sha256 = _req_sha256(raw, "source_file_sha256", label)
    if (
        raw.get("shadow_only") is not True
        or raw.get("observation_only") is not True
        or type(raw.get("rpc_cost_usd_micros")) is not int
        or raw.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock shadow/observation-only/USD-0")

    cl_blk = _req_nonneg_int(raw, "cl_probe_block_number", label)
    ws_blk = _req_nonneg_int(raw, "wsteth_pools_block_number", label)
    cv_blk = _req_nonneg_int(raw, "curve_venues_block_number", label)
    if (
        cl_blk < 1
        or cl_blk > _SATURN_EXIT_FORECAST_UINT64_MAX
        or ws_blk < 1
        or ws_blk > _SATURN_EXIT_FORECAST_UINT64_MAX
        or cv_blk < 1
        or cv_blk > _SATURN_EXIT_FORECAST_UINT64_MAX
    ):
        raise ValueError(f"{label} block numbers out of uint64 positive range")

    same_block_all = _req_bool(raw, "same_block_all_three", label)
    block_drift = raw.get("block_drift_curve_vs_cl")
    if type(block_drift) is not int or block_drift != cv_blk - cl_blk:
        raise ValueError(f"{label}.block_drift_curve_vs_cl disagrees with block numbers")
    if same_block_all is not (cl_blk == ws_blk == cv_blk):
        raise ValueError(f"{label}.same_block_all_three disagrees with block numbers")

    target_pool = raw.get("target_curve_pool_key")
    if type(target_pool) is not str or target_pool not in _CURVE_VENUES_PROBE_WSTETH_POOL_KEYS:
        raise ValueError(f"{label}.target_curve_pool_key invalid")

    total_cells = _req_nonneg_int(raw, "total_cells", label)
    if total_cells < 1 or total_cells > _SATURN_EXIT_FORECAST_UINT64_MAX:
        raise ValueError(f"{label}.total_cells out of bounds")
    incumbent_wins = _req_nonneg_int(raw, "incumbent_win_count", label)
    cand_b_wins = _req_nonneg_int(raw, "candidate_b_win_count", label)
    cand_c_wins = _req_nonneg_int(raw, "candidate_c_win_count", label)
    none_wins = _req_nonneg_int(raw, "none_profitable_count", label)
    if incumbent_wins + cand_b_wins + cand_c_wins + none_wins != total_cells:
        raise ValueError(f"{label} winner counts do not sum to total_cells")

    cells_curve_beats = _req_nonneg_int(raw, "cells_any_curve_beats_incumbent", label)
    if cells_curve_beats > total_cells or cells_curve_beats > cand_b_wins + cand_c_wins:
        raise ValueError(f"{label}.cells_any_curve_beats_incumbent inconsistent with win counts")

    max_gain_s = _req_signed_int_str(raw, "max_best_curve_gain_vs_incumbent_wei", label)
    max_gain = int(max_gain_s, 10)
    if abs(max_gain) > _SATURN_EXIT_FORECAST_UINT256_MAX:
        raise ValueError(f"{label}.max_best_curve_gain_vs_incumbent_wei exceeds uint256 magnitude")
    if (max_gain > 0) is not (cells_curve_beats > 0):
        raise ValueError(
            f"{label}.max_best_curve_gain_vs_incumbent_wei sign conflicts with beating cells"
        )

    max_bps = raw.get("max_best_curve_gain_bps_of_incumbent")
    if max_bps is not None:
        if (
            type(max_bps) is not int
            or max_bps < -_BPS_DENOM
            or max_bps > _SATURN_EXIT_FORECAST_UINT64_MAX
        ):
            raise ValueError(f"{label}.max_best_curve_gain_bps_of_incumbent out of bounds")
        if max_bps > 0 and cells_curve_beats == 0:
            raise ValueError(
                f"{label}.max_best_curve_gain_bps_of_incumbent positive with 0 beating cells"
            )

    max_slip_s = _req_signed_int_str(raw, "max_shared_first_hop_marginal_slippage_wei", label)
    max_unshared_s = _req_signed_int_str(raw, "qualifying_max_c_unshared_potential_wei", label)
    if (
        abs(int(max_slip_s, 10)) > _SATURN_EXIT_FORECAST_UINT256_MAX
        or abs(int(max_unshared_s, 10)) > _SATURN_EXIT_FORECAST_UINT256_MAX
    ):
        raise ValueError(f"{label} slippage or unshared potential exceeds uint256 magnitude")

    contract_verdict = raw.get("curve_adapter_contract_verdict")
    if type(contract_verdict) is not str or contract_verdict not in _TRI_DEEP_CURVE_EVAL_VERDICTS:
        raise ValueError(f"{label}.curve_adapter_contract_verdict invalid")

    eip_rem = _req_nonneg_int(raw, "eip170_executor_remaining_bytes", label)
    proj_margin = raw.get("projected_post_adapter_margin_bytes")
    if (
        eip_rem > _TRI_DEEP_CURVE_EVAL_EIP170_MAX_BYTES
        or type(proj_margin) is not int
        or proj_margin >= eip_rem
        or eip_rem - proj_margin > _TRI_DEEP_CURVE_EVAL_EIP170_MAX_BYTES
    ):
        raise ValueError(f"{label} EIP-170 remaining/projected bytecode margin inconsistent")
    if proj_margin < 0 and contract_verdict != _TRI_DEEP_CURVE_VERDICT_KEEP:
        raise ValueError(
            f"{label} negative projected EIP-170 margin requires {_TRI_DEEP_CURVE_VERDICT_KEEP!r}"
        )

    return {
        "available": True,
        "status": "verified",
        "schema": _TRI_DEEP_CURVE_EVAL_SCHEMA,
        "report_sha256": report_sha256,
        "eval_binding_sha256": eval_binding_sha256,
        "source_file_sha256": source_file_sha256,
        "cl_probe_block_number": cl_blk,
        "wsteth_pools_block_number": ws_blk,
        "curve_venues_block_number": cv_blk,
        "same_block_all_three": same_block_all,
        "block_drift_curve_vs_cl": block_drift,
        "target_curve_pool_key": target_pool,
        "total_cells": total_cells,
        "incumbent_win_count": incumbent_wins,
        "candidate_b_win_count": cand_b_wins,
        "candidate_c_win_count": cand_c_wins,
        "none_profitable_count": none_wins,
        "cells_any_curve_beats_incumbent": cells_curve_beats,
        "max_best_curve_gain_vs_incumbent_wei": max_gain_s,
        "max_best_curve_gain_bps_of_incumbent": max_bps,
        "max_shared_first_hop_marginal_slippage_wei": max_slip_s,
        "qualifying_max_c_unshared_potential_wei": max_unshared_s,
        "curve_adapter_contract_verdict": contract_verdict,
        "eip170_executor_remaining_bytes": eip_rem,
        "projected_post_adapter_margin_bytes": proj_margin,
        "rpc_cost_usd_micros": 0,
        "shadow_only": True,
        "observation_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _build_reth_fluid_wsteth_probe(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_fluid_wsteth_probe`` fail-closed."""
    label = "reth_fluid_wsteth_probe"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if not set(raw).issubset(_FLUID_WSTETH_PROBE_SECTION_KEYS) or any(
            raw.get(field) is not None for field in _FLUID_WSTETH_PROBE_EMPTY_NON_AUTH_FIELDS
        ):
            raise ValueError("conflicting reth_fluid_wsteth_probe availability")
        return _empty_reth_fluid_wsteth_probe()
    if available is not True:
        raise ValueError(f"{label}.available must be a boolean")
    if set(raw) != _FLUID_WSTETH_PROBE_SECTION_KEYS:
        raise ValueError(f"{label} must carry exact section keys")

    if raw.get("status") != "verified":
        raise ValueError(f"{label}.status must be 'verified'")
    if raw.get("schema") != _FLUID_WSTETH_PROBE_SCHEMA:
        raise ValueError(f"{label}.schema must be {_FLUID_WSTETH_PROBE_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    probe_binding_sha256 = _req_sha256(raw, "probe_binding_sha256", label)
    source_file_sha256 = _req_sha256(raw, "source_file_sha256", label)
    if (
        raw.get("shadow_only") is not True
        or raw.get("observation_only") is not True
        or type(raw.get("rpc_cost_usd_micros")) is not int
        or raw.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock shadow/observation-only/USD-0")

    block_number = _req_nonneg_int(raw, "block_number", label)
    block_hash = raw.get("block_hash")
    capture_mode = raw.get("capture_mode")
    el_requests_used = _req_nonneg_int(raw, "el_requests_used", label)
    if (
        block_number < 1
        or block_number > _SATURN_EXIT_FORECAST_UINT64_MAX
        or type(block_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(block_hash) is None
        or block_hash == _SATURN_EXIT_FORECAST_ZERO_HASH32
        or type(capture_mode) is not str
        or capture_mode not in _FLUID_WSTETH_CAPTURE_MODES
    ):
        raise ValueError(f"{label} block binding or capture_mode invalid")
    if capture_mode == _FLUID_WSTETH_CAPTURE_OFFLINE:
        if el_requests_used != 0:
            raise ValueError(f"{label} offline capture_mode requires el_requests_used == 0")
    elif el_requests_used != _FLUID_WSTETH_LIVE_2RPC:
        raise ValueError(
            f"{label} live capture_mode requires el_requests_used == {_FLUID_WSTETH_LIVE_2RPC}"
        )

    if raw.get("pool_key") != _FLUID_WSTETH_POOL_KEY:
        raise ValueError(f"{label}.pool_key must be {_FLUID_WSTETH_POOL_KEY!r}")
    if raw.get("pool_address") != _FLUID_WSTETH_POOL_ADDRESS:
        raise ValueError(f"{label}.pool_address must be {_FLUID_WSTETH_POOL_ADDRESS!r}")

    fee_pips = _req_nonneg_int(raw, "fee_pips", label)
    if fee_pips >= _FLUID_WSTETH_PIPS_SCALE:
        raise ValueError(f"{label}.fee_pips out of 1e6 scale bounds")

    total_wsteth_s = _req_uint_str(raw, "total_available_wsteth_wei", label)
    total_eth_s = _req_uint_str(raw, "total_available_eth_wei", label)
    total_wsteth = int(total_wsteth_s, 10)
    total_eth = int(total_eth_s, 10)
    if (
        total_wsteth > _SATURN_EXIT_FORECAST_UINT256_MAX
        or total_eth > _SATURN_EXIT_FORECAST_UINT256_MAX
    ):
        raise ValueError(f"{label} available liquidity exceeds uint256 max")

    ladder_count = _req_nonneg_int(raw, "ladder_count", label)
    fluid_quotable_count = _req_nonneg_int(raw, "fluid_quotable_count", label)
    if not (_FLUID_WSTETH_MIN_LADDER_LEN <= ladder_count <= _FLUID_WSTETH_MAX_LADDER_LEN):
        raise ValueError(f"{label}.ladder_count out of bounds")
    if fluid_quotable_count > ladder_count:
        raise ValueError(f"{label}.fluid_quotable_count exceeds ladder_count")

    ekubo_avail = _req_bool(raw, "ekubo_baseline_available", label)

    crossover_net = raw.get("crossover_size_eth")
    if crossover_net is not None and (
        type(crossover_net) is not int or not (1 <= crossover_net <= _FLUID_WSTETH_MAX_SIZE_ETH)
    ):
        raise ValueError(f"{label}.crossover_size_eth invalid")

    crossover_gross = raw.get("crossover_size_gross_eth")
    if crossover_gross is not None and (
        type(crossover_gross) is not int or not (1 <= crossover_gross <= _FLUID_WSTETH_MAX_SIZE_ETH)
    ):
        raise ValueError(f"{label}.crossover_size_gross_eth invalid")

    raw_cliffs = raw.get("ekubo_depth_cliff_sizes_eth")
    if not isinstance(raw_cliffs, list):
        raise ValueError(f"{label}.ekubo_depth_cliff_sizes_eth must be a list")
    cliff_sizes: list[int] = []
    prev_cliff = 0
    for item in raw_cliffs:
        if type(item) is not int or not (1 <= item <= _FLUID_WSTETH_MAX_SIZE_ETH):
            raise ValueError(f"{label}.ekubo_depth_cliff_sizes_eth entry invalid")
        if item <= prev_cliff:
            raise ValueError(f"{label}.ekubo_depth_cliff_sizes_eth must be strictly ascending")
        cliff_sizes.append(item)
        prev_cliff = item
    if len(cliff_sizes) > fluid_quotable_count:
        raise ValueError(f"{label}.ekubo_depth_cliff_sizes_eth exceeds fluid_quotable_count")

    max_impact_mbps = raw.get("max_size_fluid_price_impact_vs_1eth_millibps")
    if max_impact_mbps is not None and (
        type(max_impact_mbps) is not int
        or not (
            _FLUID_WSTETH_IMPACT_MILLIBPS_MIN
            <= max_impact_mbps
            <= _FLUID_WSTETH_IMPACT_MILLIBPS_MAX
        )
    ):
        raise ValueError(f"{label}.max_size_fluid_price_impact_vs_1eth_millibps out of bounds")

    adapter_verdict = raw.get("first_hop_adapter_verdict")
    if type(adapter_verdict) is not str or adapter_verdict not in _FLUID_WSTETH_ADAPTER_VERDICTS:
        raise ValueError(f"{label}.first_hop_adapter_verdict invalid")

    eip_rem = _req_nonneg_int(raw, "eip170_executor_remaining_bytes", label)
    if eip_rem != _FLUID_WSTETH_EIP170_MARGIN_BYTES:
        raise ValueError(
            f"{label}.eip170_executor_remaining_bytes must be {_FLUID_WSTETH_EIP170_MARGIN_BYTES}"
        )

    if fluid_quotable_count == 0 and (
        max_impact_mbps is not None
        or crossover_net is not None
        or crossover_gross is not None
        or bool(cliff_sizes)
        or adapter_verdict != _FLUID_WSTETH_VERDICT_KEEP
    ):
        raise ValueError(f"{label} zero fluid_quotable_count conflicts with quotes/verdict")

    if not ekubo_avail and (
        crossover_net is not None
        or crossover_gross is not None
        or bool(cliff_sizes)
        or adapter_verdict != _FLUID_WSTETH_VERDICT_KEEP
    ):
        raise ValueError(f"{label} standalone probe conflicts with Ekubo crossover/cliff/verdict")

    if crossover_net is not None and (crossover_gross is None or crossover_gross > crossover_net):
        raise ValueError(f"{label} crossover_size_gross_eth must be <= crossover_size_eth")

    if cliff_sizes and (crossover_gross is None or crossover_gross > cliff_sizes[0]):
        raise ValueError(f"{label} ekubo_depth_cliff_sizes_eth conflicts with gross crossover")

    if crossover_net is None and adapter_verdict != _FLUID_WSTETH_VERDICT_KEEP:
        raise ValueError(f"{label} non-keep verdict requires crossover_size_eth")

    if adapter_verdict != _FLUID_WSTETH_VERDICT_KEEP and total_wsteth == 0:
        raise ValueError(f"{label} non-keep verdict requires positive total_available_wsteth_wei")

    return {
        "available": True,
        "status": "verified",
        "schema": _FLUID_WSTETH_PROBE_SCHEMA,
        "report_sha256": report_sha256,
        "probe_binding_sha256": probe_binding_sha256,
        "source_file_sha256": source_file_sha256,
        "block_number": block_number,
        "block_hash": block_hash,
        "capture_mode": capture_mode,
        "el_requests_used": el_requests_used,
        "pool_key": _FLUID_WSTETH_POOL_KEY,
        "pool_address": _FLUID_WSTETH_POOL_ADDRESS,
        "fee_pips": fee_pips,
        "total_available_wsteth_wei": total_wsteth_s,
        "total_available_eth_wei": total_eth_s,
        "ladder_count": ladder_count,
        "fluid_quotable_count": fluid_quotable_count,
        "ekubo_baseline_available": ekubo_avail,
        "crossover_size_eth": crossover_net,
        "crossover_size_gross_eth": crossover_gross,
        "ekubo_depth_cliff_sizes_eth": cliff_sizes,
        "max_size_fluid_price_impact_vs_1eth_millibps": max_impact_mbps,
        "first_hop_adapter_verdict": adapter_verdict,
        "eip170_executor_remaining_bytes": eip_rem,
        "rpc_cost_usd_micros": 0,
        "shadow_only": True,
        "observation_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _build_reth_tri_deep_fluid_disjoint(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_tri_deep_fluid_disjoint`` fail-closed."""
    label = "reth_tri_deep_fluid_disjoint"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if not set(raw).issubset(_TRI_DEEP_FLUID_DISJOINT_SECTION_KEYS) or any(
            raw.get(field) is not None for field in _TRI_DEEP_FLUID_DISJOINT_EMPTY_NON_AUTH_FIELDS
        ):
            raise ValueError("conflicting reth_tri_deep_fluid_disjoint availability")
        return _empty_reth_tri_deep_fluid_disjoint()
    if available is not True:
        raise ValueError(f"{label}.available must be a boolean")
    if set(raw) != _TRI_DEEP_FLUID_DISJOINT_SECTION_KEYS:
        raise ValueError(f"{label} must carry exact section keys")

    if raw.get("status") != "verified":
        raise ValueError(f"{label}.status must be 'verified'")
    if raw.get("schema") != _TRI_DEEP_FLUID_DISJOINT_SCHEMA:
        raise ValueError(f"{label}.schema must be {_TRI_DEEP_FLUID_DISJOINT_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    eval_binding_sha256 = _req_sha256(raw, "eval_binding_sha256", label)
    source_file_sha256 = _req_sha256(raw, "source_file_sha256", label)
    if (
        raw.get("shadow_only") is not True
        or raw.get("observation_only") is not True
        or type(raw.get("rpc_cost_usd_micros")) is not int
        or raw.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock shadow/observation-only/USD-0")

    capture_mode = raw.get("capture_mode")
    if type(capture_mode) is not str or capture_mode not in _TRI_DEEP_DISJOINT_CAPTURE_MODES:
        raise ValueError(f"{label}.capture_mode invalid")
    rpc_reqs = _req_nonneg_int(raw, "rpc_requests_used", label)
    if rpc_reqs > _SATURN_EXIT_FORECAST_UINT64_MAX:
        raise ValueError(f"{label}.rpc_requests_used out of uint64 range")
    if capture_mode == _TRI_DEEP_DISJOINT_CAPTURE_OFFLINE:
        if rpc_reqs != 0:
            raise ValueError(f"{label} offline mode requires rpc_requests_used == 0")
    elif rpc_reqs < 1:
        raise ValueError(f"{label} live_same_block mode requires rpc_requests_used >= 1")

    cl_blk = _req_nonneg_int(raw, "cl_probe_block_number", label)
    if cl_blk < 1 or cl_blk > _SATURN_EXIT_FORECAST_UINT64_MAX:
        raise ValueError(f"{label}.cl_probe_block_number out of uint64 positive range")

    same_block = _req_bool(raw, "same_block_all_four", label)
    max_drift = _req_nonneg_int(raw, "max_block_drift", label)
    if max_drift > _SATURN_EXIT_FORECAST_UINT64_MAX:
        raise ValueError(f"{label}.max_block_drift out of uint64 range")
    if same_block is not (max_drift == 0):
        raise ValueError(f"{label}.same_block_all_four disagrees with max_block_drift")
    if capture_mode == _TRI_DEEP_DISJOINT_CAPTURE_LIVE and (not same_block or max_drift != 0):
        raise ValueError(f"{label} live_same_block mode requires same_block_all_four and 0 drift")

    disjoint_verified = _req_bool(raw, "candidate_d_disjoint_pools_verified", label)
    unique_pools = _req_nonneg_int(raw, "candidate_d_unique_pool_count", label)
    shared_pools = _req_nonneg_int(raw, "candidate_d_shared_pool_count", label)
    if disjoint_verified is not True or unique_pools != 5 or shared_pools != 0:
        raise ValueError(f"{label} 5-pool Candidate D disjointness proof inconsistent")

    total_cells = _req_nonneg_int(raw, "total_cells", label)
    if total_cells < 1 or total_cells > _SATURN_EXIT_FORECAST_UINT64_MAX:
        raise ValueError(f"{label}.total_cells out of bounds")
    inc_wins = _req_nonneg_int(raw, "incumbent_win_count", label)
    cand_b_wins = _req_nonneg_int(raw, "candidate_b_win_count", label)
    cand_c_wins = _req_nonneg_int(raw, "candidate_c_win_count", label)
    cand_d_wins = _req_nonneg_int(raw, "candidate_d_win_count", label)
    none_wins = _req_nonneg_int(raw, "none_profitable_count", label)
    if inc_wins + cand_b_wins + cand_c_wins + cand_d_wins + none_wins != total_cells:
        raise ValueError(f"{label} winner counts do not sum to total_cells")

    cells_d_beats_inc = _req_nonneg_int(raw, "cells_candidate_d_beats_incumbent", label)
    cells_d_beats_c = _req_nonneg_int(raw, "cells_candidate_d_beats_candidate_c", label)
    if cells_d_beats_inc > cand_b_wins + cand_c_wins + cand_d_wins:
        raise ValueError(f"{label}.cells_candidate_d_beats_incumbent conflicts with win counts")
    if cells_d_beats_c > inc_wins + cand_b_wins + cand_d_wins:
        raise ValueError(f"{label}.cells_candidate_d_beats_candidate_c conflicts with win counts")

    max_d_inc_s = _req_signed_int_str(raw, "max_candidate_d_gain_vs_incumbent_wei", label)
    max_d_inc = int(max_d_inc_s, 10)
    if abs(max_d_inc) > _SATURN_EXIT_FORECAST_UINT256_MAX:
        raise ValueError(f"{label}.max_candidate_d_gain_vs_incumbent_wei exceeds uint256 magnitude")
    if (max_d_inc > 0) is not (cells_d_beats_inc > 0):
        raise ValueError(
            f"{label}.max_candidate_d_gain_vs_incumbent_wei sign conflicts with beating cells"
        )
    if cand_d_wins > 0 and max_d_inc < 0:
        raise ValueError(
            f"{label}.max_candidate_d_gain_vs_incumbent_wei negative despite Candidate D wins"
        )

    max_d_bps = raw.get("max_candidate_d_gain_vs_incumbent_bps")
    if max_d_bps is not None:
        if (
            type(max_d_bps) is not int
            or max_d_bps < -_BPS_DENOM
            or max_d_bps > _SATURN_EXIT_FORECAST_UINT64_MAX
        ):
            raise ValueError(f"{label}.max_candidate_d_gain_vs_incumbent_bps out of bounds")
        if max_d_bps > 0 and cells_d_beats_inc == 0:
            raise ValueError(
                f"{label}.max_candidate_d_gain_vs_incumbent_bps positive with 0 beating cells"
            )

    max_d_c_s = _req_signed_int_str(raw, "max_candidate_d_gain_vs_candidate_c_wei", label)
    max_d_c = int(max_d_c_s, 10)
    if abs(max_d_c) > _SATURN_EXIT_FORECAST_UINT256_MAX:
        raise ValueError(
            f"{label}.max_candidate_d_gain_vs_candidate_c_wei exceeds uint256 magnitude"
        )
    if (max_d_c > 0) is not (cells_d_beats_c > 0):
        raise ValueError(
            f"{label}.max_candidate_d_gain_vs_candidate_c_wei sign conflicts with beating cells"
        )
    if cand_d_wins > 0 and max_d_c < 0:
        raise ValueError(
            f"{label}.max_candidate_d_gain_vs_candidate_c_wei negative despite Candidate D wins"
        )

    max_slip_s = _req_signed_int_str(raw, "max_shared_first_hop_slippage_wei", label)
    if abs(int(max_slip_s, 10)) > _SATURN_EXIT_FORECAST_UINT256_MAX:
        raise ValueError(f"{label}.max_shared_first_hop_slippage_wei exceeds uint256 magnitude")

    arch_verdict = raw.get("eip170_architecture_verdict")
    if type(arch_verdict) is not str or arch_verdict not in _TRI_DEEP_DISJOINT_VERDICTS:
        raise ValueError(f"{label}.eip170_architecture_verdict invalid")

    mono_margin = raw.get("monolithic_post_margin_bytes")
    comp_margin = raw.get("companion_post_margin_bytes")
    if (
        type(mono_margin) is not int
        or mono_margin < -2 * _TRI_DEEP_DISJOINT_EIP170_MAX_BYTES
        or mono_margin > _TRI_DEEP_DISJOINT_EIP170_MAX_BYTES - 2
    ):
        raise ValueError(f"{label}.monolithic_post_margin_bytes out of EIP-170 bounds")
    if (
        type(comp_margin) is not int
        or comp_margin < 1 - _TRI_DEEP_DISJOINT_EIP170_MAX_BYTES
        or comp_margin > _TRI_DEEP_DISJOINT_EIP170_MAX_BYTES - 1
    ):
        raise ValueError(f"{label}.companion_post_margin_bytes out of EIP-170 bounds")
    if mono_margin < 0 and arch_verdict == _DISJOINT_VERDICT_MONOLITHIC:
        raise ValueError(f"{label} negative monolithic margin conflicts with monolithic verdict")
    if comp_margin < 0 and arch_verdict == _DISJOINT_VERDICT_COMPANION:
        raise ValueError(f"{label} negative companion margin conflicts with companion verdict")
    if arch_verdict == _DISJOINT_VERDICT_MONOLITHIC and (
        cells_d_beats_c == 0 or cells_d_beats_inc == 0
    ):
        raise ValueError(f"{label} monolithic Fluid verdict requires Candidate D beating C and A")
    if none_wins == total_cells and arch_verdict != _DISJOINT_VERDICT_KEEP:
        raise ValueError(f"{label} zero profitable cells requires {_DISJOINT_VERDICT_KEEP!r}")

    return {
        "available": True,
        "status": "verified",
        "schema": _TRI_DEEP_FLUID_DISJOINT_SCHEMA,
        "report_sha256": report_sha256,
        "eval_binding_sha256": eval_binding_sha256,
        "source_file_sha256": source_file_sha256,
        "capture_mode": capture_mode,
        "rpc_requests_used": rpc_reqs,
        "cl_probe_block_number": cl_blk,
        "same_block_all_four": same_block,
        "max_block_drift": max_drift,
        "candidate_d_disjoint_pools_verified": True,
        "candidate_d_unique_pool_count": 5,
        "candidate_d_shared_pool_count": 0,
        "total_cells": total_cells,
        "incumbent_win_count": inc_wins,
        "candidate_b_win_count": cand_b_wins,
        "candidate_c_win_count": cand_c_wins,
        "candidate_d_win_count": cand_d_wins,
        "none_profitable_count": none_wins,
        "cells_candidate_d_beats_incumbent": cells_d_beats_inc,
        "cells_candidate_d_beats_candidate_c": cells_d_beats_c,
        "max_candidate_d_gain_vs_incumbent_wei": max_d_inc_s,
        "max_candidate_d_gain_vs_incumbent_bps": max_d_bps,
        "max_candidate_d_gain_vs_candidate_c_wei": max_d_c_s,
        "max_shared_first_hop_slippage_wei": max_slip_s,
        "eip170_architecture_verdict": arch_verdict,
        "monolithic_post_margin_bytes": mono_margin,
        "companion_post_margin_bytes": comp_margin,
        "rpc_cost_usd_micros": 0,
        "shadow_only": True,
        "observation_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _build_reth_tri_deep_3tx_shadow_bundle(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_tri_deep_3tx_shadow_bundle`` fail-closed."""
    label = "reth_tri_deep_3tx_shadow_bundle"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if not set(raw).issubset(_TRI_DEEP_3TX_SHADOW_BUNDLE_SECTION_KEYS) or any(
            raw.get(field) is not None
            for field in _TRI_DEEP_3TX_SHADOW_BUNDLE_EMPTY_NON_AUTH_FIELDS
        ):
            raise ValueError("conflicting reth_tri_deep_3tx_shadow_bundle availability")
        return _empty_reth_tri_deep_3tx_shadow_bundle()
    if available is not True:
        raise ValueError(f"{label}.available must be a boolean")
    if set(raw) != _TRI_DEEP_3TX_SHADOW_BUNDLE_SECTION_KEYS:
        raise ValueError(f"{label} must carry exact section keys")

    if raw.get("status") != "verified":
        raise ValueError(f"{label}.status must be 'verified'")
    if raw.get("schema") != _TRI_DEEP_3TX_SHADOW_BUNDLE_SCHEMA:
        raise ValueError(f"{label}.schema must be {_TRI_DEEP_3TX_SHADOW_BUNDLE_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    spec_sha256 = _req_sha256(raw, "spec_sha256", label)
    source_file_sha256 = _req_sha256(raw, "source_file_sha256", label)
    if (
        raw.get("shadow_only") is not True
        or raw.get("observation_only") is not True
        or raw.get("unsigned_only") is not True
        or raw.get("raw_signed_tx_present") is not False
        or raw.get("broadcast_attempted") is not False
        or type(raw.get("rpc_cost_usd_micros")) is not int
        or raw.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(
            f"{label} safety flags must lock shadow/observation/unsigned-only/no-broadcast/USD-0"
        )

    arch_mode = raw.get("architecture_mode")
    if type(arch_mode) is not str or arch_mode not in _TRI_DEEP_3TX_ARCH_MODES:
        raise ValueError(f"{label}.architecture_mode invalid")
    bribe_policy = raw.get("bribe_policy")
    if type(bribe_policy) is not str or bribe_policy not in _TRI_DEEP_3TX_BRIBE_POLICIES:
        raise ValueError(f"{label}.bribe_policy invalid")

    builder_count = _req_nonneg_int(raw, "builder_count", label)
    if builder_count < 1 or builder_count > len(_TRI_DEEP_3TX_PBS_BUILDERS):
        raise ValueError(f"{label}.builder_count out of canonical builder bounds")
    tx_count = _req_nonneg_int(raw, "tx_count", label)
    if tx_count != 3:
        raise ValueError(f"{label}.tx_count must be 3")

    all_disjoint = _req_bool(raw, "all_legs_pool_disjoint", label)
    unique_pools = _req_nonneg_int(raw, "unique_pool_count", label)
    overlap_pools = _req_nonneg_int(raw, "pool_overlap_count", label)
    self_bid_collisions = _req_nonneg_int(raw, "self_bid_collisions_admitted", label)
    seq_depletion = _req_bool(raw, "sequential_depletion_accounted", label)
    if self_bid_collisions != 0 or seq_depletion is not True:
        raise ValueError(
            f"{label} requires 0 admitted self-bid collisions and sequential depletion accounted"
        )

    raw_fluid_gain = raw.get("fluid_disjoint_net_gain_vs_shared_wei")
    fluid_gain_s: str | None
    if arch_mode == _TRI_DEEP_3TX_MODE_FLUID_DISJOINT:
        if all_disjoint is not True or unique_pools != 5 or overlap_pools != 0:
            raise ValueError(f"{label} fluid disjoint mode requires 5 unique / 0 overlap pools")
        if raw_fluid_gain is None:
            raise ValueError(
                f"{label} fluid disjoint mode requires fluid_disjoint_net_gain_vs_shared_wei"
            )
        fluid_gain_s = _req_signed_int_str(raw, "fluid_disjoint_net_gain_vs_shared_wei", label)
        if abs(int(fluid_gain_s, 10)) > _SATURN_EXIT_FORECAST_UINT256_MAX:
            raise ValueError(
                f"{label}.fluid_disjoint_net_gain_vs_shared_wei exceeds uint256 magnitude"
            )
    else:
        if all_disjoint is not False or unique_pools != 4 or overlap_pools != 1:
            raise ValueError(f"{label} shared Ekubo mode requires 4 unique / 1 overlap pools")
        if raw_fluid_gain is not None:
            raise ValueError(
                f"{label} shared Ekubo mode must have null fluid_disjoint_net_gain_vs_shared_wei"
            )
        fluid_gain_s = None

    net_pre_s = _req_uint_str(raw, "combined_net_before_bribe_wei", label)
    bribe_s = _req_uint_str(raw, "total_policy_bribe_wei", label)
    net_post_s = _req_uint_str(raw, "combined_net_profit_after_bribe_wei", label)
    net_pre = int(net_pre_s, 10)
    bribe_w = int(bribe_s, 10)
    net_post = int(net_post_s, 10)
    if (
        net_pre > _SATURN_EXIT_FORECAST_UINT256_MAX
        or bribe_w > _SATURN_EXIT_FORECAST_UINT256_MAX
        or net_post > _SATURN_EXIT_FORECAST_UINT256_MAX
    ):
        raise ValueError(f"{label} wei accounting fields exceed uint256 range")
    if net_pre != bribe_w + net_post:
        raise ValueError(
            f"{label} violates 0-wei conservation: net_before != total_bribe + net_after"
        )

    final_share_bps = _req_bps_int(raw, "final_tx3_bribe_share_bps", label)
    lift_bps = _req_bps_int(raw, "bribe_concentration_lift_bps", label)
    if bribe_w == 0 and (final_share_bps != 0 or lift_bps != 0):
        raise ValueError(f"{label} zero total_policy_bribe_wei requires 0 share and 0 lift bps")
    if bribe_policy == _TRI_DEEP_3TX_BRIBE_REVERSE_WATERFALL and final_share_bps < lift_bps:
        raise ValueError(
            f"{label} reverse-waterfall final_tx3_bribe_share_bps cannot be below lift bps"
        )
    if bribe_policy == _TRI_DEEP_3TX_BRIBE_PROPORTIONAL and (
        final_share_bps + lift_bps > _BPS_DENOM
    ):
        raise ValueError(f"{label} proportional share + concentration lift exceeds 10,000 bps")

    total_gas = _req_nonneg_int(raw, "total_gas_used", label)
    if total_gas < 3 or total_gas > _SATURN_EXIT_FORECAST_UINT64_MAX:
        raise ValueError(f"{label}.total_gas_used out of bounds")

    return {
        "available": True,
        "status": "verified",
        "schema": _TRI_DEEP_3TX_SHADOW_BUNDLE_SCHEMA,
        "report_sha256": report_sha256,
        "spec_sha256": spec_sha256,
        "source_file_sha256": source_file_sha256,
        "architecture_mode": arch_mode,
        "bribe_policy": bribe_policy,
        "builder_count": builder_count,
        "tx_count": 3,
        "all_legs_pool_disjoint": all_disjoint,
        "unique_pool_count": unique_pools,
        "pool_overlap_count": overlap_pools,
        "self_bid_collisions_admitted": 0,
        "sequential_depletion_accounted": True,
        "combined_net_before_bribe_wei": net_pre_s,
        "total_policy_bribe_wei": bribe_s,
        "combined_net_profit_after_bribe_wei": net_post_s,
        "final_tx3_bribe_share_bps": final_share_bps,
        "bribe_concentration_lift_bps": lift_bps,
        "fluid_disjoint_net_gain_vs_shared_wei": fluid_gain_s,
        "total_gas_used": total_gas,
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


def _build_reth_tri_deep_fluid_monitor(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_tri_deep_fluid_monitor`` fail-closed."""
    label = "reth_tri_deep_fluid_monitor"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if not set(raw).issubset(_TRI_DEEP_FLUID_MONITOR_SECTION_KEYS) or any(
            raw.get(field) is not None for field in _TRI_DEEP_FLUID_MONITOR_EMPTY_NON_AUTH_FIELDS
        ):
            raise ValueError("conflicting reth_tri_deep_fluid_monitor availability")
        return _empty_reth_tri_deep_fluid_monitor()
    if available is not True:
        raise ValueError(f"{label}.available must be a boolean")
    if set(raw) != _TRI_DEEP_FLUID_MONITOR_SECTION_KEYS:
        raise ValueError(f"{label} must carry exact section keys")

    if raw.get("status") != "verified":
        raise ValueError(f"{label}.status must be 'verified'")
    if raw.get("schema") != _TRI_DEEP_FLUID_MONITOR_SCHEMA:
        raise ValueError(f"{label}.schema must be {_TRI_DEEP_FLUID_MONITOR_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    monitor_binding_sha256 = _req_sha256(raw, "monitor_binding_sha256", label)
    source_file_sha256 = _req_sha256(raw, "source_file_sha256", label)
    if (
        raw.get("shadow_only") is not True
        or raw.get("observation_only") is not True
        or type(raw.get("rpc_cost_usd_micros")) is not int
        or raw.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock shadow/observation-only/USD-0")

    capture_mode = raw.get("monitor_capture_mode")
    if type(capture_mode) is not str or capture_mode not in _TRI_DEEP_MONITOR_CAPTURE_MODES:
        raise ValueError(f"{label}.monitor_capture_mode invalid")
    total_rpc_reqs = _req_nonneg_int(raw, "total_monitor_rpc_requests_used", label)
    if total_rpc_reqs > _SATURN_EXIT_FORECAST_UINT64_MAX:
        raise ValueError(f"{label}.total_monitor_rpc_requests_used out of uint64 range")

    sample_count = _req_nonneg_int(raw, "sample_count", label)
    if not (_TRI_DEEP_MONITOR_MIN_SAMPLES <= sample_count <= _TRI_DEEP_MONITOR_MAX_SAMPLES):
        raise ValueError(f"{label}.sample_count out of bounds")
    same_block_count = _req_nonneg_int(raw, "same_block_sample_count", label)
    cross_block_count = _req_nonneg_int(raw, "cross_block_sample_count", label)
    if same_block_count + cross_block_count != sample_count:
        raise ValueError(
            f"{label} same_block_sample_count + cross_block_sample_count != sample_count"
        )

    first_blk = _req_nonneg_int(raw, "first_block_number", label)
    last_blk = _req_nonneg_int(raw, "last_block_number", label)
    block_span = _req_nonneg_int(raw, "block_span", label)
    if (
        first_blk < 1
        or first_blk > _SATURN_EXIT_FORECAST_UINT64_MAX
        or last_blk < first_blk
        or last_blk > _SATURN_EXIT_FORECAST_UINT64_MAX
        or last_blk - first_blk != block_span
    ):
        raise ValueError(f"{label} block range/span inconsistent")

    max_drift = _req_nonneg_int(raw, "max_observed_block_drift", label)
    if max_drift > _SATURN_EXIT_FORECAST_UINT64_MAX:
        raise ValueError(f"{label}.max_observed_block_drift out of uint64 range")
    all_same_block = _req_bool(raw, "all_same_block_all_four", label)
    if cross_block_count == 0 and max_drift != 0:
        raise ValueError(f"{label} zero cross-block samples requires max_observed_block_drift == 0")
    if all_same_block is not (cross_block_count == 0 and max_drift == 0):
        raise ValueError(
            f"{label}.all_same_block_all_four disagrees with cross-block count and drift"
        )

    if capture_mode == _TRI_DEEP_MONITOR_CAPTURE_OFFLINE:
        if total_rpc_reqs != 0:
            raise ValueError(f"{label} offline mode requires total_monitor_rpc_requests_used == 0")
    elif capture_mode == _TRI_DEEP_MONITOR_CAPTURE_LIVE:
        if (
            total_rpc_reqs < 1
            or cross_block_count != 0
            or max_drift != 0
            or all_same_block is not True
            or block_span < sample_count - 1
        ):
            raise ValueError(
                f"{label} live_multi_block mode requires >=1 RPC, zero drift, strictly increasing"
            )
    elif capture_mode == _TRI_DEEP_MONITOR_CAPTURE_MIXED and (
        total_rpc_reqs < 1 or sample_count < 2 or same_block_count < 1
    ):
        raise ValueError(
            f"{label} mixed_offline_and_live mode requires >=1 RPC, >=2 samples, >=1 same-block"
        )

    mono_count = _req_nonneg_int(raw, "monolithic_curve_only_same_block_count", label)
    mono_bps = _req_bps_int(raw, "monolithic_curve_only_same_block_rate_bps", label)
    comp_count = _req_nonneg_int(raw, "companion_tx3_same_block_count", label)
    comp_bps = _req_bps_int(raw, "companion_tx3_same_block_rate_bps", label)
    tick_cap_count = _req_nonneg_int(raw, "ekubo_hit_tick_cap_same_block_count", label)
    tick_cap_bps = _req_bps_int(raw, "ekubo_hit_tick_cap_same_block_rate_bps", label)
    d_beats_c_count = _req_nonneg_int(raw, "samples_candidate_d_beats_c_count", label)
    d_beats_c_bps = _req_bps_int(raw, "samples_candidate_d_beats_c_rate_bps", label)

    if mono_count + comp_count > same_block_count:
        raise ValueError(
            f"{label} monolithic + companion same-block counts exceed same_block_sample_count"
        )
    if tick_cap_count > same_block_count:
        raise ValueError(
            f"{label}.ekubo_hit_tick_cap_same_block_count exceeds same_block_sample_count"
        )
    if d_beats_c_count > sample_count:
        raise ValueError(f"{label}.samples_candidate_d_beats_c_count exceeds sample_count")

    exp_mono_bps = 0 if same_block_count == 0 else (mono_count * _BPS_DENOM) // same_block_count
    exp_comp_bps = 0 if same_block_count == 0 else (comp_count * _BPS_DENOM) // same_block_count
    exp_tick_cap_bps = (
        0 if same_block_count == 0 else (tick_cap_count * _BPS_DENOM) // same_block_count
    )
    exp_d_beats_c_bps = (d_beats_c_count * _BPS_DENOM) // sample_count
    if (
        mono_bps != exp_mono_bps
        or comp_bps != exp_comp_bps
        or tick_cap_bps != exp_tick_cap_bps
        or d_beats_c_bps != exp_d_beats_c_bps
    ):
        raise ValueError(f"{label} rate bps mismatch against exact floor integer formula")

    rec = raw.get("rolling_architecture_recommendation")
    if type(rec) is not str or rec not in _TRI_DEEP_MONITOR_RECOMMENDATIONS:
        raise ValueError(f"{label}.rolling_architecture_recommendation invalid")
    if same_block_count == 0 and rec != _TRI_DEEP_MONITOR_REC_INSUFFICIENT:
        raise ValueError(
            f"{label} zero same-block samples requires {_TRI_DEEP_MONITOR_REC_INSUFFICIENT!r}"
        )
    if rec == _TRI_DEEP_MONITOR_REC_COMPANION and comp_count == 0 and tick_cap_count == 0:
        raise ValueError(f"{label} companion recommendation requires companion or tick-cap trigger")
    if rec == _TRI_DEEP_MONITOR_REC_MONOLITHIC and mono_count + comp_count == 0:
        raise ValueError(f"{label} monolithic recommendation requires mono+companion count > 0")
    if (comp_bps == _BPS_DENOM or tick_cap_bps == _BPS_DENOM) and rec not in (
        _TRI_DEEP_MONITOR_REC_INSUFFICIENT,
        _TRI_DEEP_MONITOR_REC_COMPANION,
    ):
        raise ValueError(f"{label} 100% companion or tick-cap rate conflicts with recommendation")
    if mono_bps + comp_bps >= _BPS_DENOM and rec == _TRI_DEEP_MONITOR_REC_HOLD:
        raise ValueError(f"{label} 100% curve+companion rate conflicts with hold recommendation")

    ekubo_med_s = _req_uint_str(raw, "ekubo_capacity_median_wsteth_wei", label)
    fluid_med_s = _req_uint_str(raw, "fluid_available_median_wsteth_wei", label)
    curve_med_s = _req_uint_str(raw, "curve_reth_reserve_median_wei", label)
    cand_c_med_s = _req_signed_int_str(raw, "candidate_c_gain_median_wei", label)
    cand_d_med_s = _req_signed_int_str(raw, "candidate_d_gain_median_wei", label)
    d_vs_c_med_s = _req_signed_int_str(raw, "candidate_d_vs_c_gain_median_wei", label)

    if (
        int(ekubo_med_s, 10) > _SATURN_EXIT_FORECAST_UINT256_MAX
        or int(fluid_med_s, 10) > _SATURN_EXIT_FORECAST_UINT256_MAX
        or int(curve_med_s, 10) > _SATURN_EXIT_FORECAST_UINT256_MAX
        or abs(int(cand_c_med_s, 10)) > _SATURN_EXIT_FORECAST_UINT256_MAX
        or abs(int(cand_d_med_s, 10)) > _SATURN_EXIT_FORECAST_UINT256_MAX
        or abs(int(d_vs_c_med_s, 10)) > _SATURN_EXIT_FORECAST_UINT256_MAX
    ):
        raise ValueError(f"{label} median wei fields exceed uint256 range")

    if (int(d_vs_c_med_s, 10) > 0) is not (d_beats_c_count >= (sample_count // 2) + 1):
        raise ValueError(
            f"{label}.candidate_d_vs_c_gain_median_wei sign conflicts with "
            "samples_candidate_d_beats_c_count"
        )

    return {
        "available": True,
        "status": "verified",
        "schema": _TRI_DEEP_FLUID_MONITOR_SCHEMA,
        "report_sha256": report_sha256,
        "monitor_binding_sha256": monitor_binding_sha256,
        "source_file_sha256": source_file_sha256,
        "monitor_capture_mode": capture_mode,
        "total_monitor_rpc_requests_used": total_rpc_reqs,
        "sample_count": sample_count,
        "same_block_sample_count": same_block_count,
        "cross_block_sample_count": cross_block_count,
        "first_block_number": first_blk,
        "last_block_number": last_blk,
        "block_span": block_span,
        "max_observed_block_drift": max_drift,
        "rolling_architecture_recommendation": rec,
        "monolithic_curve_only_same_block_count": mono_count,
        "monolithic_curve_only_same_block_rate_bps": mono_bps,
        "companion_tx3_same_block_count": comp_count,
        "companion_tx3_same_block_rate_bps": comp_bps,
        "ekubo_hit_tick_cap_same_block_count": tick_cap_count,
        "ekubo_hit_tick_cap_same_block_rate_bps": tick_cap_bps,
        "samples_candidate_d_beats_c_count": d_beats_c_count,
        "samples_candidate_d_beats_c_rate_bps": d_beats_c_bps,
        "ekubo_capacity_median_wsteth_wei": ekubo_med_s,
        "fluid_available_median_wsteth_wei": fluid_med_s,
        "curve_reth_reserve_median_wei": curve_med_s,
        "candidate_c_gain_median_wei": cand_c_med_s,
        "candidate_d_gain_median_wei": cand_d_med_s,
        "candidate_d_vs_c_gain_median_wei": d_vs_c_med_s,
        "all_same_block_all_four": all_same_block,
        "rpc_cost_usd_micros": 0,
        "shadow_only": True,
        "observation_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _build_reth_curve_osaka_gas_drill(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_curve_osaka_gas_drill`` fail-closed."""
    label = "reth_curve_osaka_gas_drill"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if not set(raw).issubset(_CURVE_OSAKA_GAS_DRILL_SECTION_KEYS) or any(
            raw.get(field) is not None for field in _CURVE_OSAKA_GAS_DRILL_EMPTY_NON_AUTH_FIELDS
        ):
            raise ValueError("conflicting reth_curve_osaka_gas_drill availability")
        return _empty_reth_curve_osaka_gas_drill()
    if available is not True:
        raise ValueError(f"{label}.available must be a boolean")
    if set(raw) != _CURVE_OSAKA_GAS_DRILL_SECTION_KEYS:
        raise ValueError(f"{label} must carry exact section keys")

    if raw.get("status") != "verified":
        raise ValueError(f"{label}.status must be 'verified'")
    if raw.get("schema") != _CURVE_OSAKA_DRILL_SCHEMA:
        raise ValueError(f"{label}.schema must be {_CURVE_OSAKA_DRILL_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    source_file_sha256 = _req_sha256(raw, "source_file_sha256", label)
    if (
        raw.get("shadow_only") is not True
        or raw.get("observation_only") is not True
        or raw.get("local_fork_only") is not True
        or type(raw.get("rpc_cost_usd_micros")) is not int
        or raw.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(f"{label} safety flags must lock shadow/observation/local-fork-only/USD-0")

    capture_mode = raw.get("capture_mode")
    if type(capture_mode) is not str or capture_mode not in _CURVE_OSAKA_DRILL_CAPTURE_MODES:
        raise ValueError(f"{label}.capture_mode invalid")
    fork_block_number = _req_nonneg_int(raw, "fork_block_number", label)
    if fork_block_number < 1 or fork_block_number > _SATURN_EXIT_FORECAST_UINT64_MAX:
        raise ValueError(f"{label}.fork_block_number out of bounds")
    fork_block_hash = raw.get("fork_block_hash")
    if (
        type(fork_block_hash) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(fork_block_hash) is None
        or fork_block_hash == _DEPOSIT_PROBE_ZERO_HASH32
    ):
        raise ValueError(f"{label}.fork_block_hash must be a non-zero lowercase 32-byte hex hash")
    hardfork = raw.get("hardfork")
    if type(hardfork) is not str or hardfork not in _CURVE_OSAKA_DRILL_HARDFORKS:
        raise ValueError(f"{label}.hardfork invalid")

    size_count = _req_nonneg_int(raw, "size_count", label)
    if not (_CURVE_OSAKA_DRILL_MIN_SIZES <= size_count <= _CURVE_OSAKA_DRILL_MAX_SIZES):
        raise ValueError(f"{label}.size_count out of bounds")
    executed_size_count = _req_nonneg_int(raw, "executed_size_count", label)
    failed_size_count = _req_nonneg_int(raw, "failed_size_count", label)
    if executed_size_count < 1 or executed_size_count + failed_size_count != size_count:
        raise ValueError(f"{label} executed_size_count + failed_size_count != size_count")
    all_sizes_executed = _req_bool(raw, "all_sizes_executed", label)
    if all_sizes_executed is not (failed_size_count == 0 and executed_size_count == size_count):
        raise ValueError(f"{label}.all_sizes_executed inconsistent with counts")

    all_exact_0wei_parity = _req_bool(raw, "all_exact_0wei_parity", label)
    all_within_1bps_parity = _req_bool(raw, "all_within_1bps_parity", label)
    all_burn_eth_parity_0wei = _req_bool(raw, "all_burn_eth_parity_0wei", label)
    all_probe_get_dy_match = _opt_bool(raw, "all_probe_get_dy_match_0wei")
    all_lb_conservative = _opt_bool(raw, "all_offline_lower_bound_conservative")

    max_abs_drift_wei = _req_uint_str(raw, "max_abs_evm_vs_get_dy_drift_wei", label)
    if int(max_abs_drift_wei, 10) > _SATURN_EXIT_FORECAST_UINT256_MAX:
        raise ValueError(f"{label}.max_abs_evm_vs_get_dy_drift_wei exceeds uint256 range")
    max_drift_bps = _req_nonneg_int(raw, "max_evm_vs_get_dy_drift_bps", label)
    if max_drift_bps > _SATURN_EXIT_FORECAST_UINT64_MAX:
        raise ValueError(f"{label}.max_evm_vs_get_dy_drift_bps out of uint64 range")
    if (max_abs_drift_wei == "0") is not (max_drift_bps == 0):
        raise ValueError(
            f"{label} max_abs_evm_vs_get_dy_drift_wei zero-state conflicts with drift bps"
        )
    if all_exact_0wei_parity is not (max_abs_drift_wei == "0" and max_drift_bps == 0):
        raise ValueError(f"{label}.all_exact_0wei_parity conflicts with max drift fields")
    if all_within_1bps_parity is not (max_drift_bps <= _CURVE_OSAKA_DRILL_PARITY_TOL_BPS):
        raise ValueError(f"{label}.all_within_1bps_parity conflicts with drift bps")

    med_exchange_gas = _req_nonneg_int(raw, "median_curve_exchange_gas", label)
    max_exchange_gas = _req_nonneg_int(raw, "max_curve_exchange_gas", label)
    med_burn_gas = _req_nonneg_int(raw, "median_reth_burn_gas", label)
    ekubo_overhead_gas = _req_nonneg_int(raw, "ekubo_first_hop_overhead_gas", label)
    med_calibrated_gas = _req_nonneg_int(raw, "median_calibrated_curve_tx_total_gas", label)
    max_calibrated_gas = _req_nonneg_int(raw, "max_calibrated_curve_tx_total_gas", label)
    conservative_baseline = _req_nonneg_int(raw, "conservative_baseline_gas", label)
    recommended_gas = _req_nonneg_int(raw, "recommended_calibrated_curve_tx_base_gas", label)

    if not (
        _CURVE_OSAKA_DRILL_MIN_RECEIPT_GAS <= med_exchange_gas <= _CURVE_OSAKA_DRILL_MAX_RECEIPT_GAS
    ):
        raise ValueError(f"{label}.median_curve_exchange_gas out of receipt gas range")
    if not (med_exchange_gas <= max_exchange_gas <= _CURVE_OSAKA_DRILL_MAX_RECEIPT_GAS):
        raise ValueError(f"{label}.max_curve_exchange_gas inconsistent with median/cap")
    if not (
        _CURVE_OSAKA_DRILL_MIN_RECEIPT_GAS <= med_burn_gas <= _CURVE_OSAKA_DRILL_MAX_RECEIPT_GAS
    ):
        raise ValueError(f"{label}.median_reth_burn_gas out of receipt gas range")
    if not (
        _CURVE_OSAKA_DRILL_MIN_OVERHEAD_GAS
        <= ekubo_overhead_gas
        <= _CURVE_OSAKA_DRILL_MAX_OVERHEAD_GAS
    ):
        raise ValueError(f"{label}.ekubo_first_hop_overhead_gas out of range")
    min_calibrated_possible = ekubo_overhead_gas + 2 * _CURVE_OSAKA_DRILL_MIN_RECEIPT_GAS
    min_max_calibrated = ekubo_overhead_gas + max_exchange_gas + _CURVE_OSAKA_DRILL_MIN_RECEIPT_GAS
    max_max_calibrated = ekubo_overhead_gas + max_exchange_gas + _CURVE_OSAKA_DRILL_MAX_RECEIPT_GAS
    if med_calibrated_gas < min_calibrated_possible or max_calibrated_gas < med_calibrated_gas:
        raise ValueError(f"{label} calibrated total gas bounds inconsistent")
    if not (min_max_calibrated <= max_calibrated_gas <= max_max_calibrated):
        raise ValueError(f"{label}.max_calibrated_curve_tx_total_gas inconsistent with components")
    if executed_size_count == 1 and (
        max_exchange_gas != med_exchange_gas
        or max_calibrated_gas != med_calibrated_gas
        or max_calibrated_gas != ekubo_overhead_gas + med_exchange_gas + med_burn_gas
    ):
        raise ValueError(f"{label} single-size gas aggregates inconsistent")

    if conservative_baseline != _CURVE_OSAKA_DRILL_BASELINE_GAS:
        raise ValueError(
            f"{label}.conservative_baseline_gas must be {_CURVE_OSAKA_DRILL_BASELINE_GAS}"
        )
    exp_recommended = _compute_curve_osaka_rec_gas(
        max_calibrated_gas, step=_CURVE_OSAKA_DRILL_BUFFER_STEP
    )
    if recommended_gas != exp_recommended:
        raise ValueError(f"{label}.recommended_calibrated_curve_tx_base_gas formula mismatch")

    delta_vs_470k = raw.get("delta_vs_470k_gas")
    if type(delta_vs_470k) is not int or delta_vs_470k != recommended_gas - conservative_baseline:
        raise ValueError(f"{label}.delta_vs_470k_gas must equal recommended - baseline")

    verdict = raw.get("gas_calibration_verdict")
    exp_verdict = _classify_curve_osaka_gas_verdict(
        recommended_gas, conservative_baseline_gas=conservative_baseline
    )
    if (
        type(verdict) is not str
        or verdict not in _CURVE_OSAKA_DRILL_VERDICTS
        or verdict != exp_verdict
    ):
        raise ValueError(f"{label}.gas_calibration_verdict conflicts with calibrated gas")

    return {
        "available": True,
        "status": "verified",
        "schema": _CURVE_OSAKA_DRILL_SCHEMA,
        "report_sha256": report_sha256,
        "source_file_sha256": source_file_sha256,
        "capture_mode": capture_mode,
        "fork_block_number": fork_block_number,
        "fork_block_hash": fork_block_hash,
        "hardfork": hardfork,
        "size_count": size_count,
        "executed_size_count": executed_size_count,
        "failed_size_count": failed_size_count,
        "all_sizes_executed": all_sizes_executed,
        "all_exact_0wei_parity": all_exact_0wei_parity,
        "all_within_1bps_parity": all_within_1bps_parity,
        "all_burn_eth_parity_0wei": all_burn_eth_parity_0wei,
        "all_probe_get_dy_match_0wei": all_probe_get_dy_match,
        "all_offline_lower_bound_conservative": all_lb_conservative,
        "max_abs_evm_vs_get_dy_drift_wei": max_abs_drift_wei,
        "max_evm_vs_get_dy_drift_bps": max_drift_bps,
        "median_curve_exchange_gas": med_exchange_gas,
        "max_curve_exchange_gas": max_exchange_gas,
        "median_reth_burn_gas": med_burn_gas,
        "ekubo_first_hop_overhead_gas": ekubo_overhead_gas,
        "median_calibrated_curve_tx_total_gas": med_calibrated_gas,
        "max_calibrated_curve_tx_total_gas": max_calibrated_gas,
        "conservative_baseline_gas": conservative_baseline,
        "recommended_calibrated_curve_tx_base_gas": recommended_gas,
        "gas_calibration_verdict": verdict,
        "delta_vs_470k_gas": delta_vs_470k,
        "rpc_cost_usd_micros": 0,
        "shadow_only": True,
        "observation_only": True,
        "local_fork_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _build_reth_curve_adapter_eip170_audit(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``reth_curve_adapter_eip170_audit`` fail-closed."""
    label = "reth_curve_adapter_eip170_audit"
    _reject_floats_and_authority(raw, label, require_direct_gate_false=True)
    _require_wave_non_authority(raw, label)
    available = _opt_bool(raw, "available")
    if available is False:
        if not set(raw).issubset(_CURVE_ADAPTER_EIP170_AUDIT_SECTION_KEYS) or any(
            raw.get(field) is not None
            for field in _CURVE_ADAPTER_EIP170_AUDIT_EMPTY_NON_AUTH_FIELDS
        ):
            raise ValueError("conflicting reth_curve_adapter_eip170_audit availability")
        return _empty_reth_curve_adapter_eip170_audit()
    if available is not True:
        raise ValueError(f"{label}.available must be a boolean")
    if set(raw) != _CURVE_ADAPTER_EIP170_AUDIT_SECTION_KEYS:
        raise ValueError(f"{label} must carry exact section keys")

    if raw.get("status") != "verified":
        raise ValueError(f"{label}.status must be 'verified'")
    if raw.get("schema") != _CURVE_ADAPTER_EIP170_AUDIT_SCHEMA:
        raise ValueError(f"{label}.schema must be {_CURVE_ADAPTER_EIP170_AUDIT_SCHEMA!r}")
    report_sha256 = _req_sha256(raw, "report_sha256", label)
    source_file_sha256 = _req_sha256(raw, "source_file_sha256", label)
    if (
        raw.get("shadow_only") is not True
        or raw.get("observation_only") is not True
        or raw.get("contract_modified") is not False
        or type(raw.get("rpc_requests_used")) is not int
        or raw.get("rpc_requests_used") != 0
        or type(raw.get("rpc_cost_usd_micros")) is not int
        or raw.get("rpc_cost_usd_micros") != 0
    ):
        raise ValueError(
            f"{label} safety flags must lock shadow/observation-only/contract_modified=false/0-RPC"
        )

    runtime_bytes = _req_nonneg_int(raw, "runtime_bytecode_bytes", label)
    if runtime_bytes < 1 or runtime_bytes > _SATURN_EXIT_FORECAST_UINT64_MAX:
        raise ValueError(f"{label}.runtime_bytecode_bytes out of bounds")
    eip170_limit = _req_nonneg_int(raw, "eip170_limit_bytes", label)
    if eip170_limit != _CURVE_ADAPTER_EIP170_LIMIT:
        raise ValueError(f"{label}.eip170_limit_bytes must be {_CURVE_ADAPTER_EIP170_LIMIT}")
    rem_eip170 = raw.get("remaining_eip170_margin_bytes")
    if type(rem_eip170) is not int or rem_eip170 != eip170_limit - runtime_bytes:
        raise ValueError(f"{label}.remaining_eip170_margin_bytes arithmetic mismatch")
    within_eip170 = _req_bool(raw, "within_eip170_limit", label)
    if within_eip170 is not (rem_eip170 >= 0):
        raise ValueError(f"{label}.within_eip170_limit disagrees with margin")

    creation_bytes = _req_nonneg_int(raw, "creation_bytecode_bytes", label)
    if creation_bytes < 1 or creation_bytes > _SATURN_EXIT_FORECAST_UINT64_MAX:
        raise ValueError(f"{label}.creation_bytecode_bytes out of bounds")
    eip3860_limit = _req_nonneg_int(raw, "eip3860_initcode_limit_bytes", label)
    if eip3860_limit != _CURVE_ADAPTER_EIP3860_LIMIT:
        raise ValueError(
            f"{label}.eip3860_initcode_limit_bytes must be {_CURVE_ADAPTER_EIP3860_LIMIT}"
        )
    rem_eip3860 = raw.get("remaining_eip3860_margin_bytes")
    if type(rem_eip3860) is not int or rem_eip3860 != eip3860_limit - creation_bytes:
        raise ValueError(f"{label}.remaining_eip3860_margin_bytes arithmetic mismatch")
    within_eip3860 = _req_bool(raw, "within_eip3860_limit", label)
    if within_eip3860 is not (rem_eip3860 >= 0):
        raise ValueError(f"{label}.within_eip3860_limit disagrees with margin")

    runtime_keccak = raw.get("runtime_bytecode_keccak256")
    if (
        type(runtime_keccak) is not str
        or _DEPOSIT_PROBE_HASH32_RE.fullmatch(runtime_keccak) is None
    ):
        raise ValueError(f"{label}.runtime_bytecode_keccak256 must be lowercase 0x 32-byte hex")

    est_adapter_bytes = _req_nonneg_int(raw, "estimated_curve_adapter_bytes", label)
    if not (_CURVE_ADAPTER_MIN_COMPONENT_BYTES <= est_adapter_bytes <= _CURVE_ADAPTER_MAX_BUDGET):
        raise ValueError(f"{label}.estimated_curve_adapter_bytes out of budget range")
    safe_margin_floor = _req_nonneg_int(raw, "safe_margin_floor_bytes", label)
    if safe_margin_floor > _CURVE_ADAPTER_EIP170_LIMIT:
        raise ValueError(f"{label}.safe_margin_floor_bytes exceeds EIP-170 limit")
    proj_runtime = _req_nonneg_int(raw, "projected_runtime_bytes", label)
    if proj_runtime != runtime_bytes + est_adapter_bytes:
        raise ValueError(f"{label}.projected_runtime_bytes arithmetic mismatch")
    proj_rem_margin = raw.get("projected_remaining_margin_bytes")
    if type(proj_rem_margin) is not int or proj_rem_margin != eip170_limit - proj_runtime:
        raise ValueError(f"{label}.projected_remaining_margin_bytes arithmetic mismatch")
    fits_safely = _req_bool(raw, "fits_within_eip170_safely", label)
    if fits_safely is not (proj_rem_margin >= safe_margin_floor):
        raise ValueError(f"{label}.fits_within_eip170_safely disagrees with margin/floor")

    selector_hex = raw.get("selector_hex")
    if type(selector_hex) is not str or selector_hex != _CURVE_ADAPTER_SELECTOR_HEX:
        raise ValueError(f"{label}.selector_hex must be {_CURVE_ADAPTER_SELECTOR_HEX!r}")
    packed_bytes = _req_nonneg_int(raw, "packed_calldata_bytes", label)
    if packed_bytes != _CURVE_ADAPTER_PACKED_BYTES:
        raise ValueError(f"{label}.packed_calldata_bytes must be {_CURVE_ADAPTER_PACKED_BYTES}")
    bytes_saved = _req_nonneg_int(raw, "calldata_bytes_saved_vs_standard_abi", label)
    if bytes_saved != _CURVE_ADAPTER_BYTES_SAVED:
        raise ValueError(
            f"{label}.calldata_bytes_saved_vs_standard_abi must be {_CURVE_ADAPTER_BYTES_SAVED}"
        )
    selector_non_collision = _req_bool(raw, "selector_non_collision_verified", label)
    if selector_non_collision is not True:
        raise ValueError(f"{label}.selector_non_collision_verified must be true")

    eip2028_gas = _req_nonneg_int(raw, "eip2028_calldata_gas", label)
    eip7623_floor_gas = _req_nonneg_int(raw, "eip7623_calldata_floor_gas", label)
    if eip2028_gas % 4 != 0:
        raise ValueError(f"{label}.eip2028_calldata_gas must be a multiple of 4")
    eip7623_tokens = eip2028_gas // 4
    if (
        not (packed_bytes <= eip7623_tokens <= packed_bytes * 4)
        or (eip7623_tokens - packed_bytes) % 3 != 0
        or eip7623_floor_gas != eip7623_tokens * 10
    ):
        raise ValueError(f"{label} EIP-2028 / EIP-7623 calldata gas relation invalid")

    monitor_provided = _req_bool(raw, "monitor_provided", label)
    monitor_verified = _req_bool(raw, "monitor_verified", label)
    if monitor_verified is not monitor_provided:
        raise ValueError(f"{label}.monitor_verified must agree with monitor_provided")
    monitor_report_sha256: str | None
    if monitor_provided:
        monitor_report_sha256 = _req_sha256(raw, "monitor_report_sha256", label)
    else:
        if raw.get("monitor_report_sha256") is not None:
            raise ValueError(f"{label}.monitor_report_sha256 must be null when monitor absent")
        monitor_report_sha256 = None

    safety_all_passed = _req_bool(raw, "safety_invariants_all_passed", label)
    if safety_all_passed is not True:
        raise ValueError(f"{label}.safety_invariants_all_passed must be true")

    readiness = raw.get("contract_prototype_readiness")
    reason = raw.get("readiness_reason")
    if (
        type(readiness) is not str
        or readiness not in _CURVE_ADAPTER_VALID_READINESS
        or type(reason) is not str
        or reason not in _CURVE_ADAPTER_VALID_REASONS
    ):
        raise ValueError(f"{label} readiness or readiness_reason invalid")

    if not fits_safely:
        if (
            readiness != _CURVE_ADAPTER_READINESS_DEFER
            or reason != _CURVE_ADAPTER_REASON_EIP170_BREACHED
        ):
            raise ValueError(f"{label} breached EIP-170 floor must defer with breach reason")
    elif not monitor_provided:
        if (
            readiness != _CURVE_ADAPTER_READINESS_HOLD
            or reason != _CURVE_ADAPTER_REASON_MONITOR_ABSENT
        ):
            raise ValueError(f"{label} absent monitor must hold with monitor_report_absent")
    elif readiness == _CURVE_ADAPTER_READINESS_READY:
        if reason != _CURVE_ADAPTER_REASON_READY:
            raise ValueError(f"{label} ready verdict requires consensus readiness_reason")
    elif readiness == _CURVE_ADAPTER_READINESS_DEFER:
        if reason != _CURVE_ADAPTER_REASON_COMPANION:
            raise ValueError(f"{label} defer verdict with safe EIP-170 requires companion reason")
    elif reason not in _CURVE_ADAPTER_HOLD_MONITOR_REASONS:
        raise ValueError(f"{label} hold verdict with monitor present has invalid reason")

    return {
        "available": True,
        "status": "verified",
        "schema": _CURVE_ADAPTER_EIP170_AUDIT_SCHEMA,
        "report_sha256": report_sha256,
        "source_file_sha256": source_file_sha256,
        "runtime_bytecode_bytes": runtime_bytes,
        "eip170_limit_bytes": eip170_limit,
        "remaining_eip170_margin_bytes": rem_eip170,
        "within_eip170_limit": within_eip170,
        "creation_bytecode_bytes": creation_bytes,
        "eip3860_initcode_limit_bytes": eip3860_limit,
        "remaining_eip3860_margin_bytes": rem_eip3860,
        "within_eip3860_limit": within_eip3860,
        "runtime_bytecode_keccak256": runtime_keccak,
        "estimated_curve_adapter_bytes": est_adapter_bytes,
        "safe_margin_floor_bytes": safe_margin_floor,
        "projected_runtime_bytes": proj_runtime,
        "projected_remaining_margin_bytes": proj_rem_margin,
        "fits_within_eip170_safely": fits_safely,
        "selector_hex": selector_hex,
        "packed_calldata_bytes": packed_bytes,
        "calldata_bytes_saved_vs_standard_abi": bytes_saved,
        "selector_non_collision_verified": selector_non_collision,
        "eip2028_calldata_gas": eip2028_gas,
        "eip7623_calldata_floor_gas": eip7623_floor_gas,
        "monitor_provided": monitor_provided,
        "monitor_verified": monitor_verified,
        "monitor_report_sha256": monitor_report_sha256,
        "contract_prototype_readiness": readiness,
        "readiness_reason": reason,
        "safety_invariants_all_passed": safety_all_passed,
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


def _validate_manifest_reth_digests(
    manifest: dict[str, Any],
    engines: dict[str, dict[str, Any]],
) -> None:
    """Cross-check optional rETH artifact SHA-256 digests in ``evidence_manifest.json``."""
    reth_burn_raw = engines.get("reth_burn_research")
    if reth_burn_raw is not None:
        _, campaign, direct_quote, split_routing = _build_reth_burn_sections(reth_burn_raw)
    else:
        campaign = _empty_reth_campaign()
        direct_quote = _empty_reth_direct_quote()
        split_routing = _empty_reth_split_routing()

    burn_digest_checks: tuple[tuple[str, dict[str, Any], str], ...] = (
        ("reth_dashboard_sha256", campaign, "dashboard_sha256"),
        ("reth_direct_replay_sha256", direct_quote, "report_sha256"),
        ("reth_split_backtest_sha256", split_routing, "report_sha256"),
    )
    for manifest_key, section, section_hash_key in burn_digest_checks:
        if manifest_key not in manifest:
            continue
        expected = _req_sha256(manifest, manifest_key, "evidence_manifest")
        if not section["available"] or section.get(section_hash_key) != expected:
            raise ValueError(f"manifest {manifest_key} conflicts with radar_report.json")

    wave_digest_checks: tuple[tuple[str, str], ...] = (
        ("reth_minipool_oracle_sha256", "reth_minipool_oracle"),
        ("reth_wsteth_forward_sha256", "reth_wsteth_forward"),
        ("reth_route_arbiter_sha256", "reth_route_arbiter"),
        ("opportunity_lifecycle_sha256", "opportunity_lifecycle"),
        ("reth_campaign_attribution_sha256", "reth_campaign_attribution"),
        ("reth_campaign_closeout_sha256", "reth_campaign_closeout"),
        ("reth_inflow_backtest_sha256", "reth_inflow_backtest"),
        ("reth_deposit_probe_sha256", "reth_deposit_probe"),
        ("reth_minipool_scan_sha256", "reth_minipool_scan"),
        ("reth_eip4895_probe_sha256", "reth_eip4895_probe"),
        ("reth_inflow_taxonomy_sha256", "reth_inflow_taxonomy"),
        ("reth_saturn_scan_sha256", "reth_saturn_scan"),
        ("reth_whale_exit_split_sha256", "reth_whale_exit_split"),
        ("reth_saturn_exit_unlocks_sha256", "reth_saturn_exit_unlocks"),
        ("reth_whale_osaka_drill_sha256", "reth_whale_osaka_drill"),
        ("reth_beacon_countdown_sha256", "reth_beacon_countdown"),
        ("reth_dual_deep_whale_sha256", "reth_dual_deep_whale"),
        ("reth_dual_deep_2tx_drill_sha256", "reth_dual_deep_2tx_drill"),
        ("reth_wsteth_pools_snapshot_sha256", "reth_wsteth_pools_snapshot"),
        ("reth_saturn_unlock_calendar_sha256", "reth_saturn_unlock_calendar"),
        ("reth_dual_deep_multiblock_sha256", "reth_dual_deep_multiblock"),
        ("reth_dual_deep_shadow_bundle_sha256", "reth_dual_deep_shadow_bundle"),
        ("reth_dual_deep_shadow_monitor_sha256", "reth_dual_deep_shadow_monitor"),
        ("reth_saturn_unlock_watcher_sha256", "reth_saturn_unlock_watcher"),
        ("reth_saturn_el_balance_watch_sha256", "reth_saturn_el_balance_watch"),
        ("reth_saturn_joint_watch_sha256", "reth_saturn_joint_watch"),
        ("reth_live_deposit_regime_sha256", "reth_live_deposit_regime"),
        ("reth_burnable_collateral_regime_sha256", "reth_burnable_collateral_regime"),
        (
            "reth_saturn_exit_settlement_forecast_sha256",
            "reth_saturn_exit_settlement_forecast",
        ),
        ("reth_curve_venues_probe_sha256", "reth_curve_venues_probe"),
        ("reth_dual_deep_crossover_sweep_sha256", "reth_dual_deep_crossover_sweep"),
        ("reth_tri_deep_curve_eval_sha256", "reth_tri_deep_curve_eval"),
        ("reth_fluid_wsteth_probe_sha256", "reth_fluid_wsteth_probe"),
        ("reth_tri_deep_fluid_disjoint_sha256", "reth_tri_deep_fluid_disjoint"),
        ("reth_tri_deep_3tx_shadow_bundle_sha256", "reth_tri_deep_3tx_shadow_bundle"),
        ("reth_tri_deep_fluid_monitor_sha256", "reth_tri_deep_fluid_monitor"),
        ("reth_curve_osaka_gas_drill_sha256", "reth_curve_osaka_gas_drill"),
        ("reth_curve_adapter_eip170_audit_sha256", "reth_curve_adapter_eip170_audit"),
    )
    for manifest_key, section_key in wave_digest_checks:
        if manifest_key not in manifest:
            continue
        wave_section = engines.get(section_key)
        if manifest_key in _NULLABLE_WAVE_MANIFEST_KEYS and manifest[manifest_key] is None:
            if wave_section is not None and wave_section.get("available") is True:
                raise ValueError(f"manifest {manifest_key} conflicts with radar_report.json")
            continue
        expected = _req_sha256(manifest, manifest_key, "evidence_manifest")
        if (
            wave_section is None
            or wave_section.get("available") is not True
            or wave_section.get("report_sha256") != expected
        ):
            raise ValueError(f"manifest {manifest_key} conflicts with radar_report.json")


def _extract_reth_burn_payload(
    report: dict[str, Any],
    engine_sections: dict[str, dict[str, Any]],
    digest: str,
) -> dict[str, Any]:
    available, campaign, direct_quote, split_routing = _build_reth_burn_sections(
        engine_sections.get("reth_burn_research")
    )
    payload: dict[str, Any] = {
        "available": available,
        "schema_version": report.get("schema_version"),
        "mode": report.get("mode"),
        "observed_at_ms": report.get("observed_at_ms"),
        "radar_report_sha256": digest,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "campaign": campaign,
        "direct_quote_validation": direct_quote,
        "split_routing": split_routing,
    }
    for section_key in _WAVE_RESEARCH_SECTION_KEYS:
        if section_key in engine_sections:
            payload[section_key] = engine_sections[section_key]
    return payload


def _validate_catalysts(engine: dict[str, Any]) -> None:
    """Check full-source counts against the retained subset before API filters or limits."""
    news = engine.get("eqn_news", {})
    if not isinstance(news, dict) or not isinstance(engine.get("launchpad_safety_gate", {}), dict):
        raise ValueError("invalid radar news or launchpad gate")
    items = news.get("top_items", [])
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ValueError("invalid radar news items")
    count = _opt_int(news, "item_count", nonneg=True)
    if count is not None and len(items) > count:
        raise ValueError("retained items exceed source count")
    if "counts_by_kind" in news:
        counts = news["counts_by_kind"]
        if not isinstance(counts, dict) or any(
            type(n) is not int or n < 0 for n in counts.values()
        ):
            raise ValueError("invalid radar news counts")
        retained = Counter(_opt_str(item, "kind") for item in items)
        if (count is not None and sum(counts.values()) != count) or any(
            n > counts.get(kind, 0) for kind, n in retained.items()
        ):
            raise ValueError("inconsistent radar news counts")

    freezes = _opt_int(news, "risk_freeze_count", nonneg=True)
    frozen = unfrozen = 0
    for item in items:
        confidence = _opt_int(item, "confidence_bps", nonneg=True)
        if confidence is not None and confidence > 10_000:
            raise ValueError("invalid confidence")
        flag = _opt_bool(item, "risk_freeze")
        frozen += flag is True
        unfrozen += flag is False
    if freezes is not None and (
        frozen > freezes or (count is not None and unfrozen + freezes > count)
    ):
        raise ValueError("inconsistent radar freeze counts")


def _find_section(
    sources: tuple[dict[str, Any] | None, ...],
    keys: tuple[str, ...],
) -> object | None:
    for src in sources:
        if src is None:
            continue
        for key in keys:
            if key in src and src[key] is not None:
                val: object = src[key]
                return val
    return None


def _require_dict_section(raw: object, label: str) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    return None if _opt_bool(raw, "available") is False else raw


def _build_capital_policy(raw_policy: dict[str, Any] | None) -> dict[str, Any]:
    available = raw_policy is not None
    raw_policy = raw_policy or {}
    return {
        "available": available,
        "schema_version": _opt_str(raw_policy, "schema_version"),
        "total_capital_usd_micros": _opt_int(raw_policy, "total_capital_usd_micros", nonneg=True),
        "max_daily_loss_usd_micros": _opt_int(raw_policy, "max_daily_loss_usd_micros", nonneg=True),
        "max_cumulative_loss_usd_micros": _opt_int(
            raw_policy, "max_cumulative_loss_usd_micros", nonneg=True
        ),
        "reserve_buffer_bps": _opt_int(raw_policy, "reserve_buffer_bps", nonneg=True),
        "max_single_clip_share_bps": _opt_int(raw_policy, "max_single_clip_share_bps", nonneg=True),
        "min_clip_usd_micros": _opt_int(raw_policy, "min_clip_usd_micros", nonneg=True),
        "assumed_tail_stress_bps": _opt_int(raw_policy, "assumed_tail_stress_bps", nonneg=True),
        "max_feed_age_seconds": _opt_int(raw_policy, "max_feed_age_seconds", nonneg=True),
        "config_sha256": _opt_str(raw_policy, "config_sha256"),
    }


def _build_headroom(raw_headroom: dict[str, Any] | None) -> dict[str, Any]:
    available = raw_headroom is not None
    raw_headroom = raw_headroom or {}
    deployable_capital = _opt_int(raw_headroom, "deployable_capital_usd_micros", nonneg=True)
    # A historical peak clip and a capital balance do not establish notional
    # headroom for this snapshot. Keep absent measurements unknown.
    max_clip = _opt_int(raw_headroom, "max_clip_usd_micros", nonneg=True)
    deployable_notional = _opt_int(raw_headroom, "deployable_notional_usd_micros", nonneg=True)

    remaining_daily = _opt_int(raw_headroom, "remaining_daily_loss_usd_micros", nonneg=True)
    if remaining_daily is None:
        remaining_daily = _opt_int(
            raw_headroom, "final_remaining_daily_loss_usd_micros", nonneg=True
        )
    remaining_cum = _opt_int(raw_headroom, "remaining_cumulative_loss_usd_micros", nonneg=True)
    if remaining_cum is None:
        remaining_cum = _opt_int(
            raw_headroom, "final_remaining_cumulative_loss_usd_micros", nonneg=True
        )
    can_deploy = _opt_bool(raw_headroom, "can_deploy")
    blocked_reason = _opt_str(raw_headroom, "blocked_reason")
    if blocked_reason is None:
        blocked_reason = _opt_str(raw_headroom, "block_reason")
    return {
        "available": available,
        "deployable_capital_usd_micros": deployable_capital,
        "deployable_notional_usd_micros": deployable_notional,
        "max_clip_usd_micros": max_clip,
        "min_clip_usd_micros": _opt_int(raw_headroom, "min_clip_usd_micros", nonneg=True),
        "reserve_floor_usd_micros": _opt_int(raw_headroom, "reserve_floor_usd_micros", nonneg=True),
        "remaining_daily_loss_usd_micros": remaining_daily,
        "remaining_cumulative_loss_usd_micros": remaining_cum,
        "locked_inventory_usd_micros": _opt_int(
            raw_headroom, "locked_inventory_usd_micros", nonneg=True
        ),
        "pending_commitments_usd_micros": _opt_int(
            raw_headroom, "pending_commitments_usd_micros", nonneg=True
        ),
        "can_deploy": False if can_deploy is None else can_deploy,
        "blocked_reason": blocked_reason if available else "headroom_unavailable",
    }


def _build_oos_telemetry(raw_oos: dict[str, Any] | None) -> dict[str, Any]:
    available = raw_oos is not None
    raw_oos = raw_oos or {}
    return {
        "available": available,
        "oos_trades_count": _opt_int(raw_oos, "oos_trades_count", nonneg=True),
        "oos_positive_trades_count": _opt_int(raw_oos, "oos_positive_trades_count", nonneg=True),
        "oos_lcb_net_edge_bps": _opt_number(raw_oos, "oos_lcb_net_edge_bps"),
        "oos_mean_net_edge_bps": _opt_number(raw_oos, "oos_mean_net_edge_bps"),
        "oos_total_net_profit_usd": _opt_number(raw_oos, "oos_total_net_profit_usd"),
        "oos_total_net_profit_usd_micros": _opt_int(raw_oos, "oos_total_net_profit_usd_micros"),
        "oos_max_drawdown_usd": _opt_number(raw_oos, "oos_max_drawdown_usd"),
        "ticks_completed": _opt_int(raw_oos, "ticks_completed", nonneg=True),
        "window_label": _opt_str(raw_oos, "window_label"),
    }


def _build_pair_capacities(raw_pairs: object | None) -> dict[str, Any]:
    if raw_pairs is None or (
        isinstance(raw_pairs, dict) and _opt_bool(raw_pairs, "available") is False
    ):
        return {"available": False, "pair_count": 0, "items": []}
    items: list[dict[str, Any]] = []
    if isinstance(raw_pairs, dict) and "items" in raw_pairs:
        raw_pairs = raw_pairs["items"]
        if not isinstance(raw_pairs, list):
            raise ValueError("pair_capacities.items must be a list")
    if isinstance(raw_pairs, list):
        for idx, entry in enumerate(raw_pairs):
            if not isinstance(entry, dict):
                raise ValueError(f"pair_capacities[{idx}] must be a JSON object")
            items.append(dict(entry))
    elif isinstance(raw_pairs, dict):
        skip_keys = frozenset({"available", "execution_eligible", "release_permitted"})
        for pair_name, entry in sorted(raw_pairs.items()):
            if pair_name in skip_keys:
                continue
            if not isinstance(entry, dict) or entry.get("pair", pair_name) != pair_name:
                raise ValueError("invalid or conflicting pair capacity")
            items.append({"pair": pair_name, **entry})
    else:
        raise ValueError("pair_capacities must be a JSON object or list")

    return {
        "available": True,
        "pair_count": len(items),
        "items": items,
    }


def _extract_capacity_payload(
    report: dict[str, Any],
    engine_sections: dict[str, dict[str, Any]],
    digest: str,
) -> dict[str, Any]:
    capacity_container = _require_dict_section(
        _find_section(
            (engine_sections,),
            ("capacity_and_readiness", "profit_capacity", "profit_engine_capacity"),
        ),
        "capacity_and_readiness",
    )
    shadow_container = _require_dict_section(
        _find_section(
            (engine_sections,),
            ("multicall_shadow_campaign", "shadow_campaign", "shadow_summary"),
        ),
        "shadow_campaign",
    )
    cross_venue_container = _require_dict_section(
        engine_sections.get("aleph_cross_venue_and_saga"),
        "aleph_cross_venue_and_saga",
    )
    sources = (capacity_container, shadow_container, engine_sections, cross_venue_container)

    raw_policy = _require_dict_section(
        _find_section(sources, ("capital_policy", "risk_policy")),
        "capital_policy",
    )
    raw_headroom = _require_dict_section(
        _find_section(sources, ("headroom", "headroom_summary")),
        "headroom",
    )
    raw_oos = _require_dict_section(
        _find_section(sources, ("oos_telemetry", "oos_execution")),
        "oos_telemetry",
    )
    raw_pairs = _find_section(sources, ("pair_capacities",))
    raw_freshness = _require_dict_section(
        _find_section(sources, ("freshness",)),
        "freshness",
    )

    capital_policy = _build_capital_policy(raw_policy)
    headroom = _build_headroom(raw_headroom)
    oos_telemetry = _build_oos_telemetry(raw_oos)
    pair_capacities = _build_pair_capacities(raw_pairs)

    stale_flag = False
    freshness_status = "verified_snapshot"
    max_age_seconds = capital_policy["max_feed_age_seconds"]
    if raw_freshness is not None:
        parsed_stale = _opt_bool(raw_freshness, "stale")
        if parsed_stale is not None:
            stale_flag = parsed_stale
        parsed_status = _opt_str(raw_freshness, "status")
        if parsed_status is not None:
            freshness_status = parsed_status
        parsed_max_age = _opt_int(raw_freshness, "max_age_seconds", nonneg=True)
        if parsed_max_age is not None:
            max_age_seconds = parsed_max_age

    return {
        "schema_version": report.get("schema_version"),
        "mode": report.get("mode"),
        "observed_at_ms": report.get("observed_at_ms"),
        "radar_report_sha256": digest,
        "execution_eligible": False,
        "release_permitted": False,
        "integrity": {
            "status": "verified",
            "manifest_verified": True,
            "radar_report_sha256": digest,
        },
        "freshness": {
            "status": freshness_status,
            "observed_at_ms": report.get("observed_at_ms"),
            "max_age_seconds": max_age_seconds,
            "stale": stale_flag,
        },
        "capital_policy": capital_policy,
        "headroom": headroom,
        "oos_telemetry": oos_telemetry,
        "pair_capacities": pair_capacities,
    }


@router.get("/summary")
def summary(state: State) -> dict[str, Any]:
    """Return verified radar report metadata, engine inventory, and availability flags."""
    report, engine_sections, digest = _load_verified_radar(state)
    eqn_block = engine_sections.get("eqn_intelligence_and_launchpad_gate")
    eqn_news_raw = eqn_block.get("eqn_news") if isinstance(eqn_block, dict) else None
    eqn_news_summary = eqn_news_raw if isinstance(eqn_news_raw, dict) else None
    payload: dict[str, Any] = {
        "schema_version": report.get("schema_version"),
        "mode": report.get("mode"),
        "observed_at_ms": report.get("observed_at_ms"),
        "radar_report_sha256": digest,
        "execution_eligible": False,
        "engine_count": len(engine_sections),
        "engine_names": sorted(engine_sections.keys()),
        "eqn_news_summary": eqn_news_summary,
        "portfolio_available": "stage7_portfolio_allocator" in engine_sections,
    }
    for section_key in _WAVE_RESEARCH_SECTION_KEYS:
        if section_key in engine_sections:
            payload[section_key] = engine_sections[section_key]
    return payload


@router.get("/catalysts")
def catalysts(
    state: State,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    actionable_only: bool = False,
) -> dict[str, Any]:
    """Return bounded EQN catalyst items and LaunchpadSafetyGate decisions."""
    _, engine_sections, digest = _load_verified_radar(state)
    eqn_block = engine_sections.get("eqn_intelligence_and_launchpad_gate", {})
    eqn_news = eqn_block.get("eqn_news", {})
    gate = eqn_block.get("launchpad_safety_gate", {})
    raw_items = eqn_news.get("top_items", [])
    filtered = (
        [item for item in raw_items if item.get("actionable") is True]
        if actionable_only
        else list(raw_items)
    )
    items = filtered[:limit]
    return {
        "execution_eligible": False,
        "radar_report_sha256": digest,
        "status": eqn_news.get("status"),
        "item_count": eqn_news.get("item_count"),
        "counts_by_kind": eqn_news.get("counts_by_kind", {}),
        "risk_freeze_count": eqn_news.get("risk_freeze_count"),
        "nominated_verified_addresses": eqn_news.get("nominated_verified_addresses", []),
        "frozen_symbols": eqn_news.get("frozen_symbols", []),
        "matching_count": len(filtered),
        "truncated": len(filtered) > len(items),
        "items": items,
        "launchpad_safety_gate": gate,
    }


@router.get("/engines")
def engines(state: State, name: str | None = None) -> dict[str, Any]:
    """Return all verified radar engine sections or a single named engine."""
    report, engine_sections, digest = _load_verified_radar(state)
    if name is not None:
        if name not in engine_sections:
            raise HTTPException(status_code=404, detail="radar engine not found")
        selected: dict[str, dict[str, Any]] = {name: engine_sections[name]}
    else:
        selected = engine_sections
    return {
        "execution_eligible": False,
        "radar_report_sha256": digest,
        "schema_version": report.get("schema_version"),
        "engines": selected,
    }


@router.get("/portfolio")
def portfolio(state: State) -> dict[str, Any]:
    """Return Stage 7 portfolio allocator details when present in the verified radar bundle."""
    _, engine_sections, digest = _load_verified_radar(state)
    allocator = engine_sections.get("stage7_portfolio_allocator")
    return {
        "available": allocator is not None,
        "execution_eligible": False,
        "radar_report_sha256": digest,
        "portfolio": allocator,
    }


@router.get("/capacity")
def capacity(state: State) -> dict[str, Any]:
    """Return verified capital policy, headroom, OOS telemetry, and pair capacity metrics."""
    report, engine_sections, digest = _load_verified_radar(state)
    try:
        return _extract_capacity_payload(report, engine_sections, digest)
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(status_code=503, detail=_CORRUPT_DETAIL) from exc


@router.get("/reth-burn")
def reth_burn(state: State) -> dict[str, Any]:
    """Return verified read-only rETH burn campaign, direct-quote, and split-routing telemetry."""
    report, engine_sections, digest = _load_verified_radar(state)
    try:
        return _extract_reth_burn_payload(report, engine_sections, digest)
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(status_code=503, detail=_CORRUPT_DETAIL) from exc
