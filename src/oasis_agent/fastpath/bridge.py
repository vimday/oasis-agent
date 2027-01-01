import ctypes
import hashlib
import itertools
import json
import operator
import os
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

import pydantic_core

from oasis_agent.errors import OasisError

LIB_ENV_VAR: Final[str] = "OASIS_CORE_LIB_PATH"
_REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[3]


class FastpathUnavailableError(OasisError):
    """Raised when the native oasis-core shared library cannot be found or loaded."""


class FastpathCallError(OasisError):
    """Raised when the native oasis-core FFI boundary returns an error or invalid payload."""


def _default_lib_filename() -> str:
    if sys.platform == "darwin":
        return "liboasis_core.dylib"
    if sys.platform == "win32":
        return "oasis_core.dll"
    return "liboasis_core.so"


def resolve_lib_path(explicit_path: Path | None = None) -> Path:
    """Resolve the oasis-core shared library path from argument, env, or cargo target dirs."""
    if explicit_path is not None:
        if not explicit_path.is_file():
            raise FastpathUnavailableError(f"native library not found at {explicit_path}")
        return explicit_path

    env_override = os.environ.get(LIB_ENV_VAR)
    if env_override:
        candidate = Path(env_override).expanduser()
        if not candidate.is_file():
            raise FastpathUnavailableError(f"{LIB_ENV_VAR} points to missing library: {candidate}")
        return candidate

    lib_name = _default_lib_filename()
    release_path = _REPO_ROOT / "crates" / "target" / "release" / lib_name
    if release_path.is_file():
        return release_path
    debug_path = _REPO_ROOT / "crates" / "target" / "debug" / lib_name
    if debug_path.is_file():
        return debug_path

    raise FastpathUnavailableError(
        f"native oasis-core library not built; expected {release_path} or {debug_path}"
    )


def require_int(value: int, name: str, *, non_negative: bool = False) -> int:
    """Validate that a value is a true Python int (never bool or float)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if non_negative and value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


_I64_MIN: Final[int] = -(1 << 63)
_U64_MAX: Final[int] = (1 << 64) - 1
_U256_MAX: Final[int] = (1 << 256) - 1
_RETH_BURN_BOOL_KEYS: Final[frozenset[str]] = frozenset({"use_lower_bound"})
_RETH_BURN_REGIME_INT_STR_KEYS: Final[tuple[str, ...]] = (
    "recommended_inventory_reth_wei",
    "recommended_atomic_reth_wei",
    "gross_spread_wei",
    "atomic_gas_cost_wei",
    "inventory_gas_cost_wei",
    "gas_advantage_wei",
    "amortized_rebal_cost_wei",
    "net_carry_and_risk_wei",
    "atomic_max_bribe_wei",
    "inventory_max_bribe_wei",
    "bid_advantage_wei",
    "base_fee_flip_wei",
    "recommended_bribe_wei",
    "expected_net_profit_wei",
)
_RETH_BURN_DECISION_INT_STR_KEYS: Final[tuple[str, ...]] = (
    "inventory_ev_wei",
    "atomic_ev_wei",
    "inventory_net_wei",
    "atomic_net_wei",
    "revert_cost_wei",
    "opportunity_cost_wei",
    "recommended_inventory_reth_wei",
    "recommended_atomic_reth_wei",
    "recommended_bribe_wei",
    "expected_net_profit_wei",
)
_RETH_BURN_PPM_KEYS: Final[tuple[str, ...]] = (
    "inventory_win_ppm",
    "inventory_lower_ppm",
    "inventory_upper_ppm",
    "inventory_win_used_ppm",
    "atomic_win_ppm",
    "atomic_lower_ppm",
    "atomic_upper_ppm",
)
_RETH_BURN_STR_KEYS: Final[tuple[str, ...]] = (
    "mode",
    "regime_mode",
    "inventory_win_level",
    "atomic_win_level",
)
_CL_DEPTH_BOOL_KEYS: Final[frozenset[str]] = frozenset({"usable"})
_CL_DEPTH_QUOTE_INT_STR_KEYS: Final[tuple[str, ...]] = (
    "reth_out_wei",
    "liquidity",
    "max_in_tick_reth_wei",
    "marginal_effective_cost_wad",
)
_CL_DEPTH_QUOTE_OPT_INT_STR_KEYS: Final[tuple[str, ...]] = (
    "eth_in_no_fee_wei",
    "eth_in_wei",
    "effective_cost_wad",
    "sqrt_price_next",
)
_CL_DEPTH_QUOTE_INT_KEYS: Final[tuple[str, ...]] = (
    "tick",
    "tick_spacing",
    "active_tick_bound",
    "active_tick_fill_bps",
)
_CL_DEPTH_QUOTE_OPT_INT_KEYS: Final[tuple[str, ...]] = (
    "price_impact_bps",
    "spread_bps",
)
_CL_DEPTH_QUOTE_STR_KEYS: Final[tuple[str, ...]] = (
    "venue",
    "orientation",
    "protocol",
)
_CL_DEPTH_QUOTE_BOOL_KEYS: Final[tuple[str, ...]] = (
    "executable_in_active_tick",
    "crosses_active_tick",
)
_CL_SPLIT_PROTOCOLS: Final[frozenset[str]] = frozenset({"ekubo", "univ4", "univ3"})
_CL_SPLIT_LEG_INT_STR_KEYS: Final[tuple[str, ...]] = (
    "reth_out_wei",
    "eth_in_wei",
    "effective_cost_wad",
    "marginal_gas_wei",
)
_CL_SPLIT_PLAN_INT_STR_KEYS: Final[tuple[str, ...]] = (
    "total_reth_out_wei",
    "total_extra_gas_wei",
    "savings_vs_best_single_wei",
)
_CL_SPLIT_PLAN_OPT_INT_STR_KEYS: Final[tuple[str, ...]] = (
    "total_eth_in_wei",
    "total_all_in_cost_wei",
    "effective_cost_wad",
    "best_single_all_in_cost_wei",
)
_CL_SPLIT_PLAN_BOOL_KEYS: Final[tuple[str, ...]] = (
    "is_split",
    "feasible",
)
_CL_BITMAP_ORIENTATIONS: Final[frozenset[str]] = frozenset({"eth_reth", "reth_weth"})
_RETH_BLOCK_SCHEMA: Final[str] = "oasis.rust-reth-block-eval.v1"
_RETH_BLOCK_BOOL_KEYS: Final[frozenset[str]] = frozenset({"usable", "use_lower_bound"})
_RETH_BLOCK_BRIBE_SOURCES: Final[frozenset[str]] = frozenset({"static_share", "empirical_traces"})
_WSTETH_TWO_HOP_SCHEMA: Final[str] = "oasis.rust-wsteth-two-hop-eval.v1"
_WSTETH_TWO_HOP_COMPACT_SCHEMA: Final[str] = "oasis.rust-wsteth-two-hop-eval.compact.v1"
_WSTETH_TWO_HOP_BOOL_KEYS: Final[frozenset[str]] = frozenset({"usable", "initialized"})
_WSTETH_TWO_HOP_ETH_UNIT: Final[str] = "ETH_wei"
_WSTETH_TWO_HOP_WSTETH_UNIT: Final[str] = "wstETH_wei"
_WSTETH_TWO_HOP_RETH_UNIT: Final[str] = "rETH_wei"
_WSTETH_TWO_HOP_ISOLATION_KEYS: Final[tuple[str, ...]] = (
    "counts_toward_direct_5bps_gate",
    "execution_eligible",
    "release_permitted",
    "promotion_evaluated",
)
_WSTETH_TWO_HOP_FAILED_LEGS: Final[frozenset[str]] = frozenset({"leg1", "leg2"})
_WSTETH_TWO_HOP_LEG1_KEYS: Final[frozenset[str]] = frozenset(
    {
        "pool_id",
        "venue",
        "protocol",
        "input_unit",
        "output_unit",
        "wsteth_out_wei",
        "eth_in_wei",
        "fee_u64",
        "ticks_crossed",
        "segments_used",
        "final_tick",
        "final_sqrt_price",
        "status",
        *_WSTETH_TWO_HOP_ISOLATION_KEYS,
    }
)
_WSTETH_TWO_HOP_LEG2_KEYS: Final[frozenset[str]] = frozenset(
    {
        "pool_id",
        "venue",
        "protocol",
        "input_unit",
        "output_unit",
        "reth_out_wei",
        "wsteth_in_wei",
        "swap_fee_pips",
        "ticks_crossed",
        "segments_used",
        "final_tick",
        "final_sqrt_price",
        "status",
        *_WSTETH_TWO_HOP_ISOLATION_KEYS,
    }
)
_WSTETH_TWO_HOP_POOL_QUOTE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "eth_in_unit",
        "wsteth_intermediate_unit",
        "reth_out_unit",
        "leg1_pool_id",
        "leg1_venue",
        "leg2_pool_id",
        "leg2_venue",
        "reth_out_wei",
        "wsteth_intermediate_wei",
        "eth_in_wei",
        "effective_eth_per_reth_wad",
        "leg1_ticks_crossed",
        "leg2_ticks_crossed",
        "total_ticks_crossed",
        "leg1",
        "leg2",
        "exchange_rate_wad",
        "eth_redeemed_wei",
        "gross_spread_wei",
        "gross_spread_bps",
        "gas_used",
        "base_fee_wei",
        "gas_cost_wei",
        "net_before_bribe_wei",
        "gas_share_of_gross_bps",
        "status",
        "failed_leg",
        *_WSTETH_TWO_HOP_ISOLATION_KEYS,
    }
)
_WSTETH_TWO_HOP_BREAKEVEN_KEYS: Final[frozenset[str]] = frozenset(
    {
        "eth_in_unit",
        "reth_out_unit",
        "reth_out_wei",
        "eth_in_wei",
        "gross_spread_wei",
        "base_fee_wei",
        "atomic_gas_used",
        "competitor_gas_used",
        "atomic_gas_cost_wei",
        "competitor_gas_cost_wei",
        "gas_savings_wei",
        "atomic_net_before_bribe_wei",
        "competitor_net_before_bribe_wei",
        "atomic_breakeven_spread_bps",
        "competitor_breakeven_spread_bps",
        "atomic_profitable",
        "competitor_profitable",
        *_WSTETH_TWO_HOP_ISOLATION_KEYS,
    }
)
_WSTETH_TWO_HOP_SELECTION_KEYS: Final[frozenset[str]] = frozenset(
    {
        "eth_in_unit",
        "wsteth_intermediate_unit",
        "reth_out_unit",
        "reth_out_wei",
        "selected_v4_pool_id",
        "selected_v4_venue",
        "eth_in_wei",
        "wsteth_intermediate_wei",
        "selected_quote",
        "pool_quotes",
        "gas_breakeven",
        "quoted_pool_count",
        "evaluated_pool_count",
        "status",
        *_WSTETH_TWO_HOP_ISOLATION_KEYS,
    }
)
_WSTETH_TWO_HOP_RESPONSE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "eth_in_unit",
        "wsteth_intermediate_unit",
        "reth_out_unit",
        "leg1_pool_id",
        "leg2_pool_ids",
        "max_ticks",
        "results",
        *_WSTETH_TWO_HOP_ISOLATION_KEYS,
    }
)
_WSTETH_TWO_HOP_COMPACT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "eth_in_unit",
        "wsteth_intermediate_unit",
        "reth_out_unit",
        "leg1_pool_id",
        "leg1_venue",
        "leg1_fee_u64",
        "leg2_pool_ids",
        "leg2_venues",
        "max_ticks",
        "meta",
        "rows",
        *_WSTETH_TWO_HOP_ISOLATION_KEYS,
    }
)
_RETH_ARBITER_SCHEMA: Final[str] = "oasis.rust-reth-arbiter-eval.v1"
_RETH_ARBITER_COMPACT_SCHEMA: Final[str] = "oasis.rust-reth-arbiter-eval.compact.v1"
_RETH_ARBITER_DECISION_SCHEMA: Final[str] = "oasis.reth-burn-route-arbiter.v1"
_RETH_ARBITER_BOOL_KEYS: Final[frozenset[str]] = frozenset(
    {"run_bidirectional_audit", "mark_submitted"}
)
_RETH_ARBITER_ISOLATION_KEYS: Final[tuple[str, ...]] = (
    "execution_eligible",
    "release_permitted",
    "promotion_evaluated",
    "counts_toward_direct_5bps_gate",
)
_RETH_ARBITER_ROUTE_FAMILIES: Final[frozenset[str]] = frozenset(
    {"direct_single", "direct_split", "wsteth_two_hop", "light_inventory"}
)
_RETH_ARBITER_PATH_TIERS: Final[frozenset[str]] = frozenset({"fast", "slow"})
_RETH_ARBITER_DOMINANCES: Final[frozenset[str]] = frozenset(
    {"always_a", "always_b", "crossover", "identical"}
)
_RETH_ARBITER_ADMISSION_ACTIONS: Final[frozenset[str]] = frozenset(
    {"admitted", "replaced", "rejected"}
)
_RETH_ARBITER_REPLAY_OPS: Final[frozenset[str]] = frozenset(
    {"try_admit", "lock_submitted", "release"}
)
_RETH_ARBITER_RATIONAL_KEYS: Final[frozenset[str]] = frozenset({"numerator", "denominator"})
_RETH_ARBITER_CANDIDATE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "route_id",
        "route_family",
        "path_tier",
        "venue",
        "pool_ids",
        "reth_burn_wei",
        "eth_in_wei",
        "gas_used",
        "bribe_wei",
        "extra_cost_wei",
        "opportunity_cost_wei",
        "win_prob_bps",
        "revert_prob_bps",
        "revert_gas_used",
        "effective_revert_gas_used",
        "requires_inventory_reth_wei",
    }
)
_RETH_ARBITER_EVALUATED_KEYS: Final[frozenset[str]] = frozenset(
    {
        "route_id",
        "route_family",
        "path_tier",
        "venue",
        "pool_ids",
        "candidate",
        "eth_redeemed_wei",
        "gross_spread_wei",
        "gas_cost_wei",
        "net_before_bribe_wei",
        "net_after_bribe_wei",
        "raw_max_bid_capacity_wei",
        "policy_max_bribe_wei",
        "max_bid_capacity_wei",
        "bribe_within_policy_cap",
        "effective_revert_gas_used",
        "revert_gas_cost_wei",
        "ev_exact",
        "ev_floor_wei",
        "inventory_ok",
        "eligible",
        "rejection_reason",
    }
)
_RETH_ARBITER_CROSSOVER_KEYS: Final[frozenset[str]] = frozenset(
    {
        "crossover_base_fee_wei",
        "crossover_exact_wei",
        "lower_gas_route_id",
        "higher_gas_route_id",
        "dominance",
        "delta_gas",
        "delta_non_gas_cost_wei",
    }
)
_RETH_ARBITER_PAIR_CROSSOVER_KEYS: Final[frozenset[str]] = frozenset(
    {"route_id_a", "route_id_b", "crossover"}
)
_RETH_ARBITER_DECISION_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "block_number",
        "block_hash",
        "collateral_epoch_id",
        "reth_burn_wei",
        "exchange_rate_wad",
        "base_fee_wei",
        "inventory_reth_wei",
        "min_net_profit_wei",
        "max_bribe_share_bps",
        "eth_redeemed_wei",
        "has_eligible_route",
        "selected_route_id",
        "selected_route_family",
        "selected",
        "ranked_eligible",
        "rejected",
        "runner_up_crossover",
        "decision_sha256",
        *_RETH_ARBITER_ISOLATION_KEYS,
    }
)
_RETH_ARBITER_RESERVATION_KEYS: Final[frozenset[str]] = frozenset(
    {
        "block_number",
        "collateral_epoch_id",
        "route_id",
        "route_family",
        "path_tier",
        "pool_ids",
        "ev_exact",
        "ev_floor_wei",
        "decision_sha256",
        "submitted_locked",
    }
)
_RETH_ARBITER_ADMISSION_KEYS: Final[frozenset[str]] = frozenset(
    {
        "admitted",
        "action",
        "reason",
        "block_number",
        "collateral_epoch_id",
        "route_id",
        "replaced_route_id",
        "incumbent_route_id",
        "conflicting_pool_ids",
        "submitted_locked",
        *_RETH_ARBITER_ISOLATION_KEYS,
    }
)
_RETH_ARBITER_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "admitted_count",
        "replaced_count",
        "locked_count",
        "released_count",
        "active_reservations",
        "active_pool_locks",
        "rejected_counts",
        "self_bid_collisions_prevented",
        "self_bid_collisions_admitted",
        *_RETH_ARBITER_ISOLATION_KEYS,
    }
)
_RETH_ARBITER_BIDIR_SCENARIO_KEYS: Final[frozenset[str]] = frozenset(
    {"applicable", "first_admission", "challenger_admission", "summary"}
)
_RETH_ARBITER_BIDIR_AUDIT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "min_replacement_gain_wei",
        "fast_route_id",
        "slow_route_id",
        "fast_first_unlocked",
        "slow_first_unlocked",
        "fast_first_locked",
        "slow_first_locked",
        "all_locked_self_bids_blocked",
        *_RETH_ARBITER_ISOLATION_KEYS,
    }
)
_RETH_ARBITER_REPLAY_STEP_KEYS: Final[frozenset[str]] = frozenset(
    {"op", "admission", "reservation"}
)
_RETH_ARBITER_REPLAY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "steps",
        "active_reservations",
        "summary",
        *_RETH_ARBITER_ISOLATION_KEYS,
    }
)
_RETH_ARBITER_AUDIT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "bidirectional",
        "events_replay",
        *_RETH_ARBITER_ISOLATION_KEYS,
    }
)
_RETH_ARBITER_ROOT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "decision",
        "stress_decisions",
        "family_crossovers",
        "pair_crossovers",
        "anti_self_bid_audit",
        *_RETH_ARBITER_ISOLATION_KEYS,
    }
)
_RETH_ARBITER_COMPACT_ROOT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "meta",
        "candidates",
        "decision",
        "stress_decisions",
        "family_crossovers",
        "pair_crossovers",
        "anti_self_bid_audit",
        *_RETH_ARBITER_ISOLATION_KEYS,
    }
)
_LIFECYCLE_MODEL_SCHEMA: Final[str] = "oasis.opportunity-lifecycle-model.v1"
_LIFECYCLE_BPS_DENOM: Final[int] = 10_000
_LIFECYCLE_BOOL_KEYS: Final[frozenset[str]] = frozenset({"burn_observed"})
_LIFECYCLE_ROUTE_FAMILIES: Final[frozenset[str]] = frozenset(
    {"direct_single", "wsteth_two_hop", "direct_split", "other"}
)
_LIFECYCLE_SCHEDULING_TIERS: Final[tuple[str, ...]] = (
    "fast_only",
    "bounded_combo",
    "deep_combo",
    "insufficient_evidence",
)
_LIFECYCLE_SCHEDULING_TIER_SET: Final[frozenset[str]] = frozenset(_LIFECYCLE_SCHEDULING_TIERS)
_LIFECYCLE_REQ_ALLOWED_KEYS: Final[frozenset[str]] = frozenset(
    {"observations", "lags", "min_samples"}
)
_LIFECYCLE_RATIO_KEYS: Final[frozenset[str]] = frozenset({"numerator", "denominator"})
_LIFECYCLE_LAG_KEYS: Final[frozenset[str]] = frozenset(
    {
        "lag_blocks",
        "total_lag_pairs",
        "positive_spread_opportunities",
        "survived_gross_count",
        "survival_gross_rate_bps",
        "survival_gross_exact",
        "positive_net_opportunities",
        "survived_net_count",
        "survival_net_rate_bps",
        "survival_net_exact",
        "median_residual_net_retention_bps",
    }
)
_LIFECYCLE_POOL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "pool_id",
        "venue",
        "route_family",
        "observations_count",
        "first_block_number",
        "last_block_number",
        "block_gaps_count",
        "contiguous_step_pairs",
        "price_change_count",
        "price_change_rate_bps",
        "price_change_rate_exact",
        "liquidity_change_count",
        "liquidity_change_rate_bps",
        "liquidity_change_rate_exact",
        "median_abs_price_delta_bps",
        "p95_abs_price_delta_bps",
        "burn_competition_blocks",
        "burn_competition_rate_bps",
        "burn_competition_rate_exact",
        "lag_metrics",
        "lag1_positive_net_opportunities",
        "lag1_survival_net_rate_bps",
        "min_samples",
        "sufficient_samples",
        "scheduling_tier",
        "classification_reason",
    }
)
_LIFECYCLE_ROOT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "lags",
        "min_samples",
        "total_observations",
        "pool_count",
        "tier_counts",
        "pools",
        "model_sha256",
        *_RETH_ARBITER_ISOLATION_KEYS,
    }
)
_LIFECYCLE_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_HEX32_LOWER_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_SAFE_JSON_ASCII_RE: Final[re.Pattern[str]] = re.compile(r"^[ -!#-\[\]-~]*$")
_LIFECYCLE_INT_STR_TYPES: Final[frozenset[type[object]]] = frozenset({int, str})
_LIFECYCLE_INT_ONLY: Final[frozenset[type[object]]] = frozenset({int})
_LIFECYCLE_BOOL_ONLY: Final[frozenset[type[object]]] = frozenset({bool})
_LIFECYCLE_DICT_ONLY: Final[frozenset[type[object]]] = frozenset({dict})
_LIFECYCLE_GET_BN = operator.itemgetter("block_number")
_LIFECYCLE_GET_PID = operator.itemgetter("pool_id")
_LIFECYCLE_GET_VEN = operator.itemgetter("venue")
_LIFECYCLE_GET_RF = operator.itemgetter("route_family")
_LIFECYCLE_GET_PW = operator.itemgetter("price_wad")
_LIFECYCLE_GET_LQ = operator.itemgetter("liquidity")
_LIFECYCLE_GET_GS = operator.itemgetter("gross_spread_wei")
_LIFECYCLE_GET_NB = operator.itemgetter("net_before_bribe_wei")
_LIFECYCLE_GET_OM = operator.itemgetter("observed_at_ms")
_LIFECYCLE_GET_BO = operator.itemgetter("burn_observed")
_CANONICAL_JSON_ENCODER: Final[json.JSONEncoder] = json.JSONEncoder(
    sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
)
_RETH_JOINT_BLOCK_SCHEMA: Final[str] = "oasis.rust-reth-joint-block.v1"
_RETH_JOINT_BLOCK_COMPACT_SCHEMA: Final[str] = "oasis.rust-reth-joint-block.compact.v1"
_RETH_JOINT_BLOCK_VERDICT_SCHEMA: Final[str] = "oasis.rust-reth-joint-block-verdict.v1"
_RETH_JOINT_BLOCK_VERDICT_ROOT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "chain_id",
        "block_number",
        "base_fee_wei",
        "probe_size_reth_wei",
        "decision_sha256",
        "has_winner",
        "winner",
        "winning_quote",
        "stress_verdicts",
        "crossovers",
        *_RETH_ARBITER_ISOLATION_KEYS,
    }
)
_RETH_JOINT_BLOCK_VERDICT_WINNER_KEYS: Final[frozenset[str]] = frozenset(
    {
        "route_family",
        "route_id",
        "venue",
        "path_tier",
        "gross_profit_wei",
        "gas_cost_wei",
        "expected_net_profit_wei",
        "max_bid_capacity_wei",
        "policy_max_bribe_wei",
        "estimated_gas",
        "is_eligible",
        "lifecycle_calibrated",
    }
)
_RETH_JOINT_BLOCK_VERDICT_QUOTE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "direct_best_pool_id",
        "direct_best_eth_in_wei",
        "direct_pools_quoted",
        "two_hop_probe_eth_in_wei",
        "two_hop_probe_wsteth_wei",
        "two_hop_rungs_quoted",
        "eth_redeemed_wei",
    }
)
_RETH_JOINT_BLOCK_VERDICT_STRESS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "base_fee_wei",
        "decision_sha256",
        "winner_route_family",
        "winner_route_id",
        "winner_expected_net_profit_wei",
        "winner_policy_max_bribe_wei",
    }
)
_RETH_JOINT_BLOCK_VERDICT_CROSSOVER_KEYS: Final[frozenset[str]] = frozenset(
    {
        "family_a",
        "family_b",
        "crossover_base_fee_wei",
    }
)
_RETH_JOINT_BLOCK_SIZE_SWEEP_SCHEMA: Final[str] = "oasis.rust-reth-joint-block-size-sweep.v1"
_RETH_JOINT_BLOCK_MAX_SWEEP_SIZES: Final[int] = 32
_RETH_JOINT_BLOCK_SIZE_SWEEP_ROOT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "chain_id",
        "block_number",
        "base_fee_wei",
        "sizes_evaluated",
        "eligible_sizes_count",
        "has_optimal",
        "best_size_reth_wei",
        "best_decision_sha256",
        "best_route_family",
        "best_route_id",
        "best_expected_net_profit_wei",
        "best_policy_max_bribe_wei",
        "capacity_bounded",
        "max_collateral_eth_wei",
        "max_burnable_reth_wei",
        "sizes_filtered_by_capacity",
        "unbounded_best_size_reth_wei",
        "unbounded_best_expected_net_profit_wei",
        "unbounded_would_exceed_capacity",
        "results",
        *_RETH_ARBITER_ISOLATION_KEYS,
    }
)
_RETH_JOINT_BLOCK_SIZE_SWEEP_ENTRY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "size_reth_wei",
        "decision_sha256",
        "has_winner",
        "winner_route_family",
        "winner_route_id",
        "winner_venue",
        "winner_expected_net_profit_wei",
        "winner_max_bid_capacity_wei",
        "winner_policy_max_bribe_wei",
        "winner_estimated_gas",
        "direct_best_eth_in_wei",
        "two_hop_eth_in_wei",
        "eth_redeemed_wei",
        "capacity_eligible",
    }
)
_RETH_JOINT_BLOCK_BOOL_KEYS: Final[frozenset[str]] = frozenset(
    {"usable", "initialized", "include_crossovers"}
)
_RETH_HETERO_BATCH_SCHEMA: Final[str] = "oasis.rust-reth-heterogeneous-batch.v1"
_RETH_HETERO_SCHEDULE_SCHEMA: Final[str] = "oasis.reth-heterogeneous-inflow-schedule.v1"
_RETH_HETERO_BATCH_BOOL_KEYS: Final[frozenset[str]] = _RETH_JOINT_BLOCK_BOOL_KEYS | frozenset(
    {"allowlisted"}
)
_RETH_HETERO_SOURCE_KINDS: Final[frozenset[str]] = frozenset(
    {"minipool_v3", "minipool_legacy", "megapool", "node_distributor"}
)
_RETH_HETERO_CALL_STYLES: Final[frozenset[str]] = frozenset(
    {"packed_0d", "packed_1d", "packed_2d", "struct_multi_d"}
)
_RETH_HETERO_LOWER_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{40}$")
_RETH_HETERO_ZERO_ADDR: Final[str] = "0x" + "00" * 40
_RETH_HETERO_GAS_PROFILE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "inventory_0d_gas",
        "ekubo_0d_gas",
        "wsteth_0d_gas",
        "inventory_packed_to_struct_overhead_gas",
        "ekubo_packed_to_struct_overhead_gas",
        "wsteth_packed_to_struct_overhead_gas",
        "first_minipool_cold_overhead_gas",
        "minipool_marginal_gas",
        "megapool_marginal_gas",
        "megapool_cold_overhead_gas",
        "node_distributor_marginal_gas",
        "node_distributor_cold_overhead_gas",
    }
)
_RETH_HETERO_EVAL_POINT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "k",
        "selected_addresses",
        "selected_source_kinds",
        "source_kind_counts",
        "cumulative_collateral_eth_wei",
        "max_burnable_reth_wei",
        "extra_inflow_gas",
        "subsets_considered",
        "pareto_subsets_evaluated",
        "has_optimal",
        "optimal_burn_size_reth_wei",
        "optimal_route_family",
        "selected_call_style",
        "expected_net_profit_wei",
        "policy_max_bribe_wei",
        "decision_sha256",
        "capacity_exhausted",
        "unbounded_would_exceed_capacity",
        "greedy_prefix_addresses",
        "greedy_prefix_extra_inflow_gas",
        "greedy_prefix_expected_net_profit_wei",
        "subset_beats_greedy",
    }
)
_RETH_HETERO_BATCH_ROOT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "schedule_schema",
        "schedule_sha256",
        "block_number",
        "existing_collateral_eth_wei",
        "exchange_rate_wad",
        "base_fee_wei",
        "gas_profile",
        "candidates_submitted",
        "candidates_eligible",
        "exact_search_pool_size",
        "max_k_evaluated",
        "total_subsets_considered",
        "total_pareto_subsets_evaluated",
        "subsets_pruned_by_dominance",
        "has_optimal",
        "optimal_k",
        "selected_addresses",
        "selected_source_kinds",
        "selected_source_kind_counts",
        "selected_call_style",
        "cumulative_collateral_eth_wei",
        "max_burnable_reth_wei",
        "extra_inflow_gas",
        "optimal_burn_size_reth_wei",
        "optimal_route_family",
        "expected_net_profit_wei",
        "policy_max_bribe_wei",
        "decision_sha256",
        "greedy_optimal_k",
        "greedy_expected_net_profit_wei",
        "exact_vs_greedy_profit_gain_wei",
        "skipped_higher_ranked_candidate",
        "evaluations_by_k",
        *_RETH_ARBITER_ISOLATION_KEYS,
    }
)
_RETH_DUAL_DEEP_2TX_SCHEMA: Final[str] = "oasis.rust-reth-dual-deep-2tx.v1"
_RETH_DUAL_DEEP_2TX_BOOL_KEYS: Final[frozenset[str]] = frozenset({"usable", "initialized"})
_RETH_DUAL_DEEP_2TX_ROOT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "shadow_only",
        "parameters",
        "capacity_diagnostics",
        "per_surge_results",
        "summary",
        "result_sha256",
        *_RETH_ARBITER_ISOLATION_KEYS,
    }
)
_RETH_DUAL_DEEP_2TX_PARAM_KEYS: Final[frozenset[str]] = frozenset(
    {
        "exchange_rate_wad",
        "max_ticks_per_pool",
        "surge_deposits_eth_wei",
        "base_fees_wei",
        "ekubo_0d_gas",
        "wsteth_two_hop_0d_gas",
        "sequential_2tx_gas",
        "atomic_1tx_counterfactual_gas",
        "bribe_share_bps",
        "split_grid_steps",
        "min_net_profit_wei",
        "recommend_1tx_savings_threshold_wei",
    }
)
_RETH_DUAL_DEEP_2TX_MAX_PER_CROSSED_TICK_GAS: Final[int] = 200_000
_RETH_DUAL_DEEP_2TX_MAX_MIN_DUAL_LEG_RETH_WEI: Final[int] = 100 * 10**18
_RETH_DUAL_DEEP_2TX_PARAM_KEYS_DYNAMIC_TICK_GAS: Final[frozenset[str]] = (
    _RETH_DUAL_DEEP_2TX_PARAM_KEYS
    | {
        "ekubo_per_crossed_tick_gas",
        "wsteth_per_crossed_tick_gas",
    }
)
_RETH_DUAL_DEEP_2TX_PARAM_KEYS_MIN_DUAL_LEG: Final[frozenset[str]] = (
    _RETH_DUAL_DEEP_2TX_PARAM_KEYS | {"min_dual_leg_reth_wei"}
)
_RETH_DUAL_DEEP_2TX_PARAM_KEYS_DYNAMIC_TICK_GAS_AND_MIN_DUAL_LEG: Final[frozenset[str]] = (
    _RETH_DUAL_DEEP_2TX_PARAM_KEYS_DYNAMIC_TICK_GAS | {"min_dual_leg_reth_wei"}
)
_RETH_DUAL_DEEP_2TX_VALID_PARAM_KEY_SETS: Final[tuple[frozenset[str], ...]] = (
    _RETH_DUAL_DEEP_2TX_PARAM_KEYS,
    _RETH_DUAL_DEEP_2TX_PARAM_KEYS_DYNAMIC_TICK_GAS,
    _RETH_DUAL_DEEP_2TX_PARAM_KEYS_MIN_DUAL_LEG,
    _RETH_DUAL_DEEP_2TX_PARAM_KEYS_DYNAMIC_TICK_GAS_AND_MIN_DUAL_LEG,
)
_RETH_DUAL_DEEP_2TX_CAP_KEYS: Final[frozenset[str]] = frozenset(
    {
        "max_surge_deposit_eth_wei",
        "max_surge_burnable_reth_wei",
        "ekubo_direct_max_fillable_reth_wei",
        "wsteth_two_hop_max_fillable_reth_wei",
        "combined_disjoint_max_fillable_reth_wei",
    }
)
_RETH_DUAL_DEEP_2TX_SURGE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "surge_id",
        "surge_deposit_eth_wei",
        "max_burnable_reth_wei",
        "regimes",
    }
)
_RETH_DUAL_DEEP_2TX_REGIME_KEYS: Final[frozenset[str]] = frozenset(
    {
        "base_fee_wei",
        "strategies",
        "best_single_venue",
        "best_single_net_profit_wei",
        "dual_2tx_gain_vs_best_single_wei",
        "dual_1tx_gain_vs_best_single_wei",
        "atomic_1tx_vs_2tx_gas_savings_wei",
        "atomic_1tx_vs_2tx_actionable_net_gain_wei",
        "winner_deployable_today",
        "winner_deployable_today_net_profit_wei",
        "winner_deployable_today_policy_max_bribe_wei",
        "winner_with_counterfactual_1tx",
        "winner_with_counterfactual_1tx_net_profit_wei",
        "winner_with_counterfactual_1tx_policy_max_bribe_wei",
        "counterfactual_1tx_flips_winner",
    }
)
_RETH_DUAL_DEEP_2TX_STRATEGY_NAMES: Final[frozenset[str]] = frozenset(
    {
        "ekubo_direct_only",
        "wsteth_two_hop_only",
        "dual_deep_sequential_2tx",
        "dual_deep_atomic_1tx_counterfactual",
    }
)
_RETH_DUAL_DEEP_2TX_DEPLOYABLE_WINNERS: Final[frozenset[str]] = frozenset(
    {
        "ekubo_direct_only",
        "wsteth_two_hop_only",
        "dual_deep_sequential_2tx",
        "none_profitable",
    }
)
_RETH_DUAL_DEEP_2TX_CF_WINNERS: Final[frozenset[str]] = _RETH_DUAL_DEEP_2TX_DEPLOYABLE_WINNERS | {
    "dual_deep_atomic_1tx_counterfactual"
}
_RETH_DUAL_DEEP_2TX_SINGLE_WINNERS: Final[frozenset[str]] = frozenset(
    {"ekubo_direct_only", "wsteth_two_hop_only", "none_profitable"}
)
_RETH_DUAL_DEEP_2TX_STRATEGY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "strategy",
        "deployable_today",
        "counterfactual_only",
        "tx_count",
        "feasible",
        "profitable",
        "infeasible_reason",
        "ekubo_reth_burned_wei",
        "wsteth_reth_burned_wei",
        "total_reth_burned_wei",
        "ekubo_share_bps",
        "wsteth_share_bps",
        "capacity_utilization_bps",
        "ekubo_eth_in_wei",
        "wsteth_eth_in_wei",
        "wsteth_intermediate_wei",
        "wsteth_leg2_venue",
        "total_eth_in_wei",
        "eth_redeemed_wei",
        "gross_profit_wei",
        "gas_used",
        "gas_cost_wei",
        "net_profit_wei",
        "policy_max_bribe_wei",
        "breakeven_base_fee_wei",
        "ekubo_ticks_crossed",
    }
)
_RETH_DUAL_DEEP_2TX_STRATEGY_KEYS_DYNAMIC_TICK_GAS: Final[frozenset[str]] = (
    _RETH_DUAL_DEEP_2TX_STRATEGY_KEYS | {"wsteth_ticks_crossed"}
)
_RETH_DUAL_DEEP_2TX_BEST_CELL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "surge_deposit_eth_wei",
        "base_fee_wei",
        "dual_2tx_gain_vs_best_single_wei",
        "net_profit_wei",
        "ekubo_share_bps",
        "wsteth_share_bps",
    }
)
_RETH_DUAL_DEEP_2TX_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "shadow_only",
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
        "best_dual_2tx_cell",
        "recommend_1tx_savings_threshold_wei",
        "recommend_new_1tx_contract_entrypoint",
        "recommendation_rationale",
        *_RETH_ARBITER_ISOLATION_KEYS,
    }
)
_RETH_JOINT_BLOCK_DIRECT_STATUSES: Final[frozenset[str]] = frozenset(
    {"quoted", "multi_tick_boundary", "pool_unusable"}
)
_RETH_JOINT_BLOCK_DIRECT_QUOTE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "pool_id",
        "venue",
        "reth_out_wei",
        "eth_in_wei",
        "status",
        "executable_in_active_tick",
        "crosses_active_tick",
        "effective_cost_wad",
        "spread_bps",
        "max_in_tick_reth_wei",
        "sqrt_price_next",
        *_RETH_ARBITER_ISOLATION_KEYS,
    }
)
_RETH_JOINT_BLOCK_ROOT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "block_number",
        "block_hash",
        "collateral_epoch_id",
        "probe_size_reth_wei",
        "exchange_rate_wad",
        "base_fee_wei",
        "inventory_reth_wei",
        "inventory_refill_cost_bps",
        "min_net_profit_wei",
        "max_bribe_share_bps",
        "direct_quotes",
        "wsteth_two_hop",
        "candidates",
        "decision",
        "stress_regimes",
        "family_crossovers",
        "lifecycle_adjusted_pool_ids",
        *_RETH_ARBITER_ISOLATION_KEYS,
    }
)
_RETH_JOINT_BLOCK_COMPACT_ROOT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "strs",
        "meta",
        "direct_quotes",
        "wsteth_two_hop",
        "arbiter",
        "lifecycle_adjusted_pool_ids",
        *_RETH_ARBITER_ISOLATION_KEYS,
    }
)
_JB_STR_ONLY: Final[frozenset[type[object]]] = frozenset({str})
_JB_INT_ONLY: Final[frozenset[type[object]]] = frozenset({int})
_JB_INT_OR_NONE: Final[frozenset[type[object]]] = frozenset({int, type(None)})
_PYDANTIC_TO_JSON = pydantic_core.to_json
_PYDANTIC_FROM_JSON = pydantic_core.from_json
_CTYPES_CAST = ctypes.cast
_CTYPES_CHAR_P = ctypes.c_char_p
_JB_DQ_TMPL: Final[dict[str, Any]] = {
    "pool_id": "",
    "venue": "",
    "reth_out_wei": 0,
    "eth_in_wei": None,
    "status": "",
    "executable_in_active_tick": False,
    "crosses_active_tick": False,
    "effective_cost_wad": None,
    "spread_bps": None,
    "max_in_tick_reth_wei": None,
    "sqrt_price_next": None,
    "execution_eligible": False,
    "release_permitted": False,
    "promotion_evaluated": False,
    "counts_toward_direct_5bps_gate": False,
}
_JB_L1_TMPL: Final[dict[str, Any]] = {
    "pool_id": "",
    "venue": "",
    "protocol": "ekubo",
    "input_unit": _WSTETH_TWO_HOP_ETH_UNIT,
    "output_unit": _WSTETH_TWO_HOP_WSTETH_UNIT,
    "wsteth_out_wei": 0,
    "eth_in_wei": 0,
    "fee_u64": 0,
    "ticks_crossed": 0,
    "segments_used": 1,
    "final_tick": None,
    "final_sqrt_price": None,
    "status": "quoted",
    "counts_toward_direct_5bps_gate": False,
    "execution_eligible": False,
    "release_permitted": False,
    "promotion_evaluated": False,
}
_JB_L2_TMPL: Final[dict[str, Any]] = {
    "pool_id": "",
    "venue": "",
    "protocol": "univ4",
    "input_unit": _WSTETH_TWO_HOP_WSTETH_UNIT,
    "output_unit": _WSTETH_TWO_HOP_RETH_UNIT,
    "reth_out_wei": 0,
    "wsteth_in_wei": 0,
    "swap_fee_pips": None,
    "ticks_crossed": 0,
    "segments_used": 1,
    "final_tick": None,
    "final_sqrt_price": None,
    "status": "quoted",
    "counts_toward_direct_5bps_gate": False,
    "execution_eligible": False,
    "release_permitted": False,
    "promotion_evaluated": False,
}
_JB_L2_FAIL_TMPL: Final[dict[str, Any]] = {
    "pool_id": "",
    "venue": "",
    "protocol": "univ4",
    "input_unit": _WSTETH_TWO_HOP_WSTETH_UNIT,
    "output_unit": _WSTETH_TWO_HOP_RETH_UNIT,
    "reth_out_wei": 0,
    "wsteth_in_wei": None,
    "swap_fee_pips": None,
    "ticks_crossed": 0,
    "segments_used": 0,
    "final_tick": None,
    "final_sqrt_price": None,
    "status": "",
    "counts_toward_direct_5bps_gate": False,
    "execution_eligible": False,
    "release_permitted": False,
    "promotion_evaluated": False,
}
_JB_PQ_TMPL: Final[dict[str, Any]] = {
    "eth_in_unit": _WSTETH_TWO_HOP_ETH_UNIT,
    "wsteth_intermediate_unit": _WSTETH_TWO_HOP_WSTETH_UNIT,
    "reth_out_unit": _WSTETH_TWO_HOP_RETH_UNIT,
    "leg1_pool_id": "",
    "leg1_venue": "",
    "leg2_pool_id": "",
    "leg2_venue": "",
    "reth_out_wei": 0,
    "wsteth_intermediate_wei": 0,
    "eth_in_wei": 0,
    "effective_eth_per_reth_wad": 0,
    "leg1_ticks_crossed": 0,
    "leg2_ticks_crossed": 0,
    "total_ticks_crossed": 0,
    "leg1": None,
    "leg2": None,
    "exchange_rate_wad": None,
    "eth_redeemed_wei": None,
    "gross_spread_wei": None,
    "gross_spread_bps": None,
    "gas_used": None,
    "base_fee_wei": None,
    "gas_cost_wei": None,
    "net_before_bribe_wei": None,
    "gas_share_of_gross_bps": None,
    "status": "quoted",
    "failed_leg": None,
    "counts_toward_direct_5bps_gate": False,
    "execution_eligible": False,
    "release_permitted": False,
    "promotion_evaluated": False,
}
_JB_PQ_FAIL_TMPL: Final[dict[str, Any]] = {
    "eth_in_unit": _WSTETH_TWO_HOP_ETH_UNIT,
    "wsteth_intermediate_unit": _WSTETH_TWO_HOP_WSTETH_UNIT,
    "reth_out_unit": _WSTETH_TWO_HOP_RETH_UNIT,
    "leg1_pool_id": "",
    "leg1_venue": "",
    "leg2_pool_id": "",
    "leg2_venue": "",
    "reth_out_wei": 0,
    "wsteth_intermediate_wei": None,
    "eth_in_wei": None,
    "effective_eth_per_reth_wad": None,
    "leg1_ticks_crossed": 0,
    "leg2_ticks_crossed": 0,
    "total_ticks_crossed": 0,
    "leg1": None,
    "leg2": None,
    "exchange_rate_wad": None,
    "eth_redeemed_wei": None,
    "gross_spread_wei": None,
    "gross_spread_bps": None,
    "gas_used": None,
    "base_fee_wei": None,
    "gas_cost_wei": None,
    "net_before_bribe_wei": None,
    "gas_share_of_gross_bps": None,
    "status": "",
    "failed_leg": None,
    "counts_toward_direct_5bps_gate": False,
    "execution_eligible": False,
    "release_permitted": False,
    "promotion_evaluated": False,
}
_JB_BE_TMPL: Final[dict[str, Any]] = {
    "eth_in_unit": _WSTETH_TWO_HOP_ETH_UNIT,
    "reth_out_unit": _WSTETH_TWO_HOP_RETH_UNIT,
    "reth_out_wei": 0,
    "eth_in_wei": 0,
    "gross_spread_wei": 0,
    "base_fee_wei": None,
    "atomic_gas_used": None,
    "competitor_gas_used": None,
    "atomic_gas_cost_wei": None,
    "competitor_gas_cost_wei": None,
    "gas_savings_wei": None,
    "atomic_net_before_bribe_wei": 0,
    "competitor_net_before_bribe_wei": 0,
    "atomic_breakeven_spread_bps": 0,
    "competitor_breakeven_spread_bps": 0,
    "atomic_profitable": True,
    "competitor_profitable": True,
    "counts_toward_direct_5bps_gate": False,
    "execution_eligible": False,
    "release_permitted": False,
    "promotion_evaluated": False,
}
_JB_ROW_TMPL: Final[dict[str, Any]] = {
    "eth_in_unit": _WSTETH_TWO_HOP_ETH_UNIT,
    "wsteth_intermediate_unit": _WSTETH_TWO_HOP_WSTETH_UNIT,
    "reth_out_unit": _WSTETH_TWO_HOP_RETH_UNIT,
    "reth_out_wei": 0,
    "selected_v4_pool_id": None,
    "selected_v4_venue": None,
    "eth_in_wei": None,
    "wsteth_intermediate_wei": None,
    "selected_quote": None,
    "pool_quotes": None,
    "gas_breakeven": None,
    "quoted_pool_count": 2,
    "evaluated_pool_count": 2,
    "status": "quoted",
    "counts_toward_direct_5bps_gate": False,
    "execution_eligible": False,
    "release_permitted": False,
    "promotion_evaluated": False,
}
_JB_CAND_TMPL: Final[dict[str, Any]] = {
    "route_id": "",
    "route_family": "",
    "path_tier": "",
    "venue": "",
    "pool_ids": None,
    "reth_burn_wei": 0,
    "eth_in_wei": 0,
    "gas_used": 0,
    "bribe_wei": 0,
    "extra_cost_wei": 0,
    "opportunity_cost_wei": 0,
    "win_prob_bps": 10_000,
    "revert_prob_bps": 0,
    "revert_gas_used": 0,
    "effective_revert_gas_used": 0,
    "requires_inventory_reth_wei": 0,
}
_JB_EVAL_TMPL: Final[dict[str, Any]] = {
    "route_id": "",
    "route_family": "",
    "path_tier": "",
    "venue": "",
    "pool_ids": None,
    "candidate": None,
    "eth_redeemed_wei": 0,
    "gross_spread_wei": 0,
    "gas_cost_wei": 0,
    "net_before_bribe_wei": 0,
    "net_after_bribe_wei": 0,
    "raw_max_bid_capacity_wei": 0,
    "policy_max_bribe_wei": 0,
    "max_bid_capacity_wei": 0,
    "bribe_within_policy_cap": True,
    "effective_revert_gas_used": 0,
    "revert_gas_cost_wei": 0,
    "ev_exact": None,
    "ev_floor_wei": 0,
    "inventory_ok": False,
    "eligible": True,
    "rejection_reason": None,
}
_JB_DEC_TMPL: Final[dict[str, Any]] = {
    "schema": _RETH_ARBITER_DECISION_SCHEMA,
    "block_number": 0,
    "block_hash": "",
    "collateral_epoch_id": "",
    "reth_burn_wei": 0,
    "exchange_rate_wad": 0,
    "base_fee_wei": 0,
    "inventory_reth_wei": 0,
    "min_net_profit_wei": 0,
    "max_bribe_share_bps": 0,
    "eth_redeemed_wei": 0,
    "has_eligible_route": False,
    "selected_route_id": None,
    "selected_route_family": None,
    "selected": None,
    "ranked_eligible": None,
    "rejected": None,
    "runner_up_crossover": None,
    "execution_eligible": False,
    "release_permitted": False,
    "promotion_evaluated": False,
    "counts_toward_direct_5bps_gate": False,
    "decision_sha256": "",
}
_EMPTY_BOOL_KEYS: Final[frozenset[str]] = frozenset()
_COMPACT_JSON_ENCODER: Final[json.JSONEncoder] = json.JSONEncoder(
    separators=(",", ":"), allow_nan=False
)
_SANITIZE_FALLBACK: Final[object] = object()


def parse_int_str(value: object, name: str) -> int:
    """Parse an integer encoded strictly as a base-10 string in FFI responses."""
    if type(value) is not str and not isinstance(value, str):
        raise FastpathCallError(f"expected integer string for {name}, got {type(value).__name__}")
    try:
        return int(value, 10)
    except ValueError as exc:
        raise FastpathCallError(f"invalid integer string for {name}: {value!r}") from exc


def _sanitize_value_slow(
    value: object,
    path: str,
    bool_keys: frozenset[str],
    *,
    key_name: str | None = None,
) -> object:
    """Reference path-tracking sanitizer preserving exact fail-closed TypeError diagnostics."""
    if isinstance(value, float):
        raise TypeError(f"{path} contains float value; strict integers only")
    if isinstance(value, bool):
        if key_name in bool_keys:
            return value
        raise TypeError(f"{path} must not be a boolean")
    if isinstance(value, int):
        if value < _I64_MIN or value > _U64_MAX:
            return str(value)
        return value
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        out: dict[str, object] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise TypeError(f"{path} keys must be strings")
            out[k] = _sanitize_value_slow(v, f"{path}.{k}", bool_keys, key_name=k)
        return out
    if isinstance(value, (list, tuple)):
        return [
            _sanitize_value_slow(item, f"{path}[{idx}]", bool_keys)
            for idx, item in enumerate(value)
        ]
    raise TypeError(f"{path} has unsupported value type {type(value).__name__}")


def _sanitize_fast(
    value: object,
    bool_keys: frozenset[str],
    *,
    key_name: str | None = None,
) -> object:
    """Zero-fstring, copy-on-write strict sanitizer using exact pointer type checks.

    Returns `_SANITIZE_FALLBACK` on any non-standard type, float, disallowed bool, or non-str
    dict key so the caller immediately delegates to `_sanitize_value_slow` with full path context.
    """
    _type = type
    _int = int
    _str = str
    _dict = dict
    _list = list
    _tuple = tuple
    _bool = bool
    u64_max = _U64_MAX
    i64_min = _I64_MIN
    t = _type(value)
    if t is _int:
        int_val: Any = value
        return _str(int_val) if (int_val > u64_max or int_val < i64_min) else int_val
    if t is _str or value is None:
        return value
    if t is _dict:
        dict_val: Any = value
        out_dict: dict[str, object] | None = None
        for k, v in dict_val.items():
            if _type(k) is not _str:
                return _SANITIZE_FALLBACK
            vt = _type(v)
            if vt is _int:
                if v > u64_max or v < i64_min:
                    if out_dict is None:
                        out_dict = _dict(dict_val)
                    out_dict[k] = _str(v)
            elif vt is _str or v is None:
                continue
            elif vt is _bool:
                if k not in bool_keys:
                    return _SANITIZE_FALLBACK
            elif vt is _dict or vt is _list or vt is _tuple:
                sv = _sanitize_fast(v, bool_keys)
                if sv is _SANITIZE_FALLBACK:
                    return _SANITIZE_FALLBACK
                if sv is not v:
                    if out_dict is None:
                        out_dict = _dict(dict_val)
                    out_dict[k] = sv
            else:
                return _SANITIZE_FALLBACK
        return dict_val if out_dict is None else out_dict
    if t is _list or t is _tuple:
        seq_val: Any = value
        out_list: list[object] | None = None
        for idx, item in enumerate(seq_val):
            it = _type(item)
            if it is _int:
                if item > u64_max or item < i64_min:
                    if out_list is None:
                        out_list = _list(seq_val)
                    out_list[idx] = _str(item)
            elif it is _str or item is None:
                continue
            elif it is _dict or it is _list or it is _tuple:
                si = _sanitize_fast(item, bool_keys)
                if si is _SANITIZE_FALLBACK:
                    return _SANITIZE_FALLBACK
                if si is not item:
                    if out_list is None:
                        out_list = _list(seq_val)
                    out_list[idx] = si
            else:
                return _SANITIZE_FALLBACK
        return seq_val if out_list is None else out_list
    if t is _bool:
        return value if key_name in bool_keys else _SANITIZE_FALLBACK
    return _SANITIZE_FALLBACK


def _sanitize_strict(
    value: object,
    path: str,
    bool_keys: frozenset[str],
    *,
    key_name: str | None = None,
) -> object:
    res = _sanitize_fast(value, bool_keys, key_name=key_name)
    if res is _SANITIZE_FALLBACK:
        return _sanitize_value_slow(value, path, bool_keys, key_name=key_name)
    return res


def _sanitize_reth_burn_value(value: object, path: str, *, key_name: str | None = None) -> object:
    """Recursively validate strict non-float inputs and encode >u64/<i64 ints as base-10 strings."""
    return _sanitize_strict(value, path, _RETH_BURN_BOOL_KEYS, key_name=key_name)


def _parse_str_list(value: object, name: str) -> list[str]:
    if type(value) is not list and not isinstance(value, list):
        raise FastpathCallError(f"expected list of strings for {name}")
    for item in value:
        if type(item) is not str and not isinstance(item, str):
            raise FastpathCallError(f"expected list of strings for {name}")
    return list(value)


def _decode_reth_burn_result(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode and strictly validate an `oasis_evaluate_reth_burn_json` result payload."""
    raw_get = raw.get
    if raw_get("execution_eligible") is not False or raw_get("release_permitted") is not False:
        raise FastpathCallError(
            "reth_burn FFI response violated fail-closed execution_eligible/release_permitted"
        )

    raw_regime = raw_get("regime")
    if type(raw_regime) is not dict and not isinstance(raw_regime, Mapping):
        raise FastpathCallError("reth_burn FFI response missing regime object")
    reg_get = raw_regime.get
    regime_mode = reg_get("mode")
    if type(regime_mode) is not str and not isinstance(regime_mode, str):
        raise FastpathCallError("reth_burn FFI response regime.mode must be a string")
    regime: dict[str, Any] = {
        "mode": regime_mode,
        "rejection_reasons": _parse_str_list(
            reg_get("rejection_reasons"), "regime.rejection_reasons"
        ),
    }
    for key in _RETH_BURN_REGIME_INT_STR_KEYS:
        val = reg_get(key)
        if type(val) is str:
            try:
                regime[key] = int(val, 10)
            except ValueError as exc:
                raise FastpathCallError(
                    f"invalid integer string for regime.{key}: {val!r}"
                ) from exc
        else:
            regime[key] = parse_int_str(val, f"regime.{key}")

    decoded: dict[str, Any] = {
        "regime": regime,
        "reasons": _parse_str_list(raw_get("reasons"), "reasons"),
        "execution_eligible": False,
        "release_permitted": False,
    }
    for key in _RETH_BURN_STR_KEYS:
        val = raw_get(key)
        if type(val) is not str and not isinstance(val, str):
            raise FastpathCallError(f"reth_burn FFI response {key} must be a string")
        decoded[key] = val
    for key in _RETH_BURN_DECISION_INT_STR_KEYS:
        val = raw_get(key)
        if type(val) is str:
            try:
                decoded[key] = int(val, 10)
            except ValueError as exc:
                raise FastpathCallError(f"invalid integer string for {key}: {val!r}") from exc
        else:
            decoded[key] = parse_int_str(val, key)
    for key in _RETH_BURN_PPM_KEYS:
        ppm = raw_get(key)
        if type(ppm) is int:
            if ppm < 0:
                raise FastpathCallError(f"reth_burn FFI response {key} must be a non-negative int")
        elif isinstance(ppm, bool) or not isinstance(ppm, int) or ppm < 0:
            raise FastpathCallError(f"reth_burn FFI response {key} must be a non-negative int")
        decoded[key] = ppm

    raw_bribe_override = raw_get("bribe_override_wei")
    decoded["bribe_override_wei"] = (
        None
        if raw_bribe_override is None
        else parse_int_str(raw_bribe_override, "bribe_override_wei")
    )
    return decoded


def _sanitize_cl_depth_value(value: object, path: str, *, key_name: str | None = None) -> object:
    """Recursively validate strict non-float CL depth inputs and encode large ints as strings."""
    return _sanitize_strict(value, path, _CL_DEPTH_BOOL_KEYS, key_name=key_name)


def _require_strict_int_field(
    raw: Mapping[str, Any],
    key: str,
    prefix: str,
    *,
    non_negative: bool = False,
) -> int:
    val = raw.get(key)
    if type(val) is not int and (isinstance(val, bool) or not isinstance(val, int)):
        raise FastpathCallError(f"cl_depth FFI response {prefix}.{key} must be an int")
    if non_negative and val < 0:
        raise FastpathCallError(f"cl_depth FFI response {prefix}.{key} must be non-negative")
    return val


def _require_strict_bool_field(raw: Mapping[str, Any], key: str, prefix: str) -> bool:
    val = raw.get(key)
    if type(val) is not bool:
        raise FastpathCallError(f"cl_depth FFI response {prefix}.{key} must be a bool")
    return val


def _decode_cl_depth_quote(raw: object, prefix: str) -> dict[str, Any]:
    """Decode and strictly validate one `ClDepthQuote` payload from Rust FFI."""
    if not isinstance(raw, Mapping):
        raise FastpathCallError(f"cl_depth FFI response {prefix} must be a JSON object")
    if raw.get("execution_eligible") is not False or raw.get("release_permitted") is not False:
        raise FastpathCallError(f"cl_depth FFI response {prefix} violated fail-closed safety flags")

    decoded: dict[str, Any] = {
        "execution_eligible": False,
        "release_permitted": False,
    }
    for key in _CL_DEPTH_QUOTE_STR_KEYS:
        val = raw.get(key)
        if not isinstance(val, str) or not val:
            raise FastpathCallError(
                f"cl_depth FFI response {prefix}.{key} must be a non-empty string"
            )
        decoded[key] = val
    for key in _CL_DEPTH_QUOTE_INT_STR_KEYS:
        decoded[key] = parse_int_str(raw.get(key), f"{prefix}.{key}")
    for key in _CL_DEPTH_QUOTE_OPT_INT_STR_KEYS:
        opt_val = raw.get(key)
        decoded[key] = None if opt_val is None else parse_int_str(opt_val, f"{prefix}.{key}")
    for key in _CL_DEPTH_QUOTE_INT_KEYS:
        decoded[key] = _require_strict_int_field(
            raw, key, prefix, non_negative=(key in {"tick_spacing", "active_tick_fill_bps"})
        )
    for key in _CL_DEPTH_QUOTE_OPT_INT_KEYS:
        opt_int = raw.get(key)
        if opt_int is None:
            decoded[key] = None
        else:
            decoded[key] = _require_strict_int_field(
                raw, key, prefix, non_negative=(key == "price_impact_bps")
            )
    for key in _CL_DEPTH_QUOTE_BOOL_KEYS:
        decoded[key] = _require_strict_bool_field(raw, key, prefix)
    return decoded


def _decode_cl_depth_selection(raw: object, idx: int) -> dict[str, Any]:
    """Decode and strictly validate one `VenueSelectionForSize` entry from Rust FFI."""
    prefix = f"ladder[{idx}]"
    if not isinstance(raw, Mapping):
        raise FastpathCallError(f"cl_depth FFI response {prefix} must be a JSON object")
    if raw.get("execution_eligible") is not False or raw.get("release_permitted") is not False:
        raise FastpathCallError(f"cl_depth FFI response {prefix} violated fail-closed safety flags")

    selected_venue = raw.get("selected_venue")
    if selected_venue is not None and not isinstance(selected_venue, str):
        raise FastpathCallError(
            f"cl_depth FFI response {prefix}.selected_venue must be str or null"
        )
    marginal_best_venue = raw.get("marginal_best_venue")
    if marginal_best_venue is not None and not isinstance(marginal_best_venue, str):
        raise FastpathCallError(
            f"cl_depth FFI response {prefix}.marginal_best_venue must be str or null"
        )

    raw_eff = raw.get("effective_cost_wad")
    raw_marg_eff = raw.get("marginal_best_effective_cost_wad")
    raw_spread = raw.get("spread_bps")
    raw_selected_quote = raw.get("selected_quote")
    raw_quotes = raw.get("quotes")
    if not isinstance(raw_quotes, list):
        raise FastpathCallError(f"cl_depth FFI response {prefix}.quotes must be a list")

    return {
        "reth_out_wei": parse_int_str(raw.get("reth_out_wei"), f"{prefix}.reth_out_wei"),
        "exchange_rate_wad": parse_int_str(
            raw.get("exchange_rate_wad"), f"{prefix}.exchange_rate_wad"
        ),
        "selected_venue": selected_venue,
        "effective_cost_wad": (
            None if raw_eff is None else parse_int_str(raw_eff, f"{prefix}.effective_cost_wad")
        ),
        "spread_bps": (
            None if raw_spread is None else _require_strict_int_field(raw, "spread_bps", prefix)
        ),
        "liquidity": parse_int_str(raw.get("liquidity"), f"{prefix}.liquidity"),
        "all_venues_cross_tick": _require_strict_bool_field(raw, "all_venues_cross_tick", prefix),
        "executable_venues_count": _require_strict_int_field(
            raw, "executable_venues_count", prefix, non_negative=True
        ),
        "usable_venues_count": _require_strict_int_field(
            raw, "usable_venues_count", prefix, non_negative=True
        ),
        "marginal_best_venue": marginal_best_venue,
        "marginal_best_effective_cost_wad": (
            None
            if raw_marg_eff is None
            else parse_int_str(raw_marg_eff, f"{prefix}.marginal_best_effective_cost_wad")
        ),
        "depth_overrode_marginal": _require_strict_bool_field(
            raw, "depth_overrode_marginal", prefix
        ),
        "selected_quote": (
            None
            if raw_selected_quote is None
            else _decode_cl_depth_quote(raw_selected_quote, f"{prefix}.selected_quote")
        ),
        "quotes": [
            _decode_cl_depth_quote(quote, f"{prefix}.quotes[{q_idx}]")
            for q_idx, quote in enumerate(raw_quotes)
        ],
        "execution_eligible": False,
        "release_permitted": False,
    }


def _decode_cl_depth_result(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode and strictly validate an `oasis_evaluate_cl_depth_json` result payload."""
    if raw.get("execution_eligible") is not False or raw.get("release_permitted") is not False:
        raise FastpathCallError(
            "cl_depth FFI response violated fail-closed execution_eligible/release_permitted"
        )
    raw_ladder = raw.get("ladder")
    if not isinstance(raw_ladder, list):
        raise FastpathCallError("cl_depth FFI response missing ladder list")
    return {
        "exchange_rate_wad": parse_int_str(raw.get("exchange_rate_wad"), "exchange_rate_wad"),
        "ladder": [_decode_cl_depth_selection(entry, idx) for idx, entry in enumerate(raw_ladder)],
        "execution_eligible": False,
        "release_permitted": False,
    }


def _decode_cl_split_leg(raw: object, prefix: str) -> dict[str, Any]:
    """Decode and strictly validate one `VenueSplitLeg` payload from Rust FFI."""
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"cl_split FFI response {prefix} must be a JSON object")
    raw_get = raw.get

    venue = raw_get("venue")
    if (type(venue) is not str and not isinstance(venue, str)) or not venue:
        raise FastpathCallError(f"cl_split FFI response {prefix}.venue must be a non-empty string")
    protocol = raw_get("protocol")
    if (
        type(protocol) is not str and not isinstance(protocol, str)
    ) or protocol not in _CL_SPLIT_PROTOCOLS:
        raise FastpathCallError(
            f"cl_split FFI response {prefix}.protocol must be ekubo, univ4, or univ3"
        )

    decoded: dict[str, Any] = {
        "venue": venue,
        "protocol": protocol,
        "ticks_crossed": _require_strict_int_field(raw, "ticks_crossed", prefix, non_negative=True),
    }
    for key in _CL_SPLIT_LEG_INT_STR_KEYS:
        val = raw_get(key)
        if type(val) is str:
            try:
                decoded[key] = int(val, 10)
            except ValueError as exc:
                raise FastpathCallError(
                    f"invalid integer string for {prefix}.{key}: {val!r}"
                ) from exc
        else:
            decoded[key] = parse_int_str(val, f"{prefix}.{key}")
    return decoded


def _decode_cl_split_plan(raw: object, idx: int) -> dict[str, Any]:
    """Decode and strictly validate one `MultiVenueSplitPlan` entry from Rust FFI."""
    prefix = f"ladder[{idx}]"
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"cl_split FFI response {prefix} must be a JSON object")
    raw_get = raw.get
    if raw_get("execution_eligible") is not False or raw_get("release_permitted") is not False:
        raise FastpathCallError(f"cl_split FFI response {prefix} violated fail-closed safety flags")

    best_single_venue = raw_get("best_single_venue")
    if best_single_venue is not None and (
        (type(best_single_venue) is not str and not isinstance(best_single_venue, str))
        or not best_single_venue
    ):
        raise FastpathCallError(
            f"cl_split FFI response {prefix}.best_single_venue must be a non-empty string or null"
        )

    raw_legs = raw_get("legs")
    if type(raw_legs) is not list and not isinstance(raw_legs, list):
        raise FastpathCallError(f"cl_split FFI response {prefix}.legs must be a list")

    raw_spread = raw_get("spread_bps")
    decoded: dict[str, Any] = {
        "spread_bps": (
            None if raw_spread is None else _require_strict_int_field(raw, "spread_bps", prefix)
        ),
        "legs": [
            _decode_cl_split_leg(leg, f"{prefix}.legs[{leg_idx}]")
            for leg_idx, leg in enumerate(raw_legs)
        ],
        "best_single_venue": best_single_venue,
        "reasons": _parse_str_list(raw_get("reasons"), f"{prefix}.reasons"),
        "execution_eligible": False,
        "release_permitted": False,
    }
    for key in _CL_SPLIT_PLAN_INT_STR_KEYS:
        val = raw_get(key)
        if type(val) is str:
            try:
                decoded[key] = int(val, 10)
            except ValueError as exc:
                raise FastpathCallError(
                    f"invalid integer string for {prefix}.{key}: {val!r}"
                ) from exc
        else:
            decoded[key] = parse_int_str(val, f"{prefix}.{key}")
    for key in _CL_SPLIT_PLAN_OPT_INT_STR_KEYS:
        opt_val = raw_get(key)
        if opt_val is None:
            decoded[key] = None
        elif type(opt_val) is str:
            try:
                decoded[key] = int(opt_val, 10)
            except ValueError as exc:
                raise FastpathCallError(
                    f"invalid integer string for {prefix}.{key}: {opt_val!r}"
                ) from exc
        else:
            decoded[key] = parse_int_str(opt_val, f"{prefix}.{key}")
    for key in _CL_SPLIT_PLAN_BOOL_KEYS:
        decoded[key] = _require_strict_bool_field(raw, key, prefix)
    return decoded


def _decode_cl_split_result(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode and strictly validate an `oasis_optimize_cl_split_json` result payload."""
    raw_get = raw.get
    if raw_get("execution_eligible") is not False or raw_get("release_permitted") is not False:
        raise FastpathCallError(
            "cl_split FFI response violated fail-closed execution_eligible/release_permitted"
        )
    raw_ladder = raw_get("ladder")
    if type(raw_ladder) is not list and not isinstance(raw_ladder, list):
        raise FastpathCallError("cl_split FFI response missing ladder list")
    return {
        "exchange_rate_wad": parse_int_str(raw_get("exchange_rate_wad"), "exchange_rate_wad"),
        "base_fee_wei": parse_int_str(raw_get("base_fee_wei"), "base_fee_wei"),
        "ladder": [_decode_cl_split_plan(entry, idx) for idx, entry in enumerate(raw_ladder)],
        "execution_eligible": False,
        "release_permitted": False,
    }


def _sanitize_cl_bitmap_value(value: object, path: str) -> object:
    """Recursively validate strict non-float, non-bool bitmap inputs and stringify large ints."""
    return _sanitize_strict(value, path, _EMPTY_BOOL_KEYS)


def _decode_cl_bitmap_venue_result(raw: object, idx: int) -> dict[str, Any]:
    """Decode and strictly validate one `VenueBitmapScanResult` entry from Rust FFI."""
    prefix = f"results[{idx}]"
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"cl_bitmap FFI response {prefix} must be a JSON object")
    raw_get = raw.get
    if raw_get("execution_eligible") is not False or raw_get("release_permitted") is not False:
        raise FastpathCallError(
            f"cl_bitmap FFI response {prefix} violated fail-closed safety flags"
        )

    venue = raw_get("venue")
    if (type(venue) is not str and not isinstance(venue, str)) or not venue:
        raise FastpathCallError(f"cl_bitmap FFI response {prefix}.venue must be a non-empty string")
    orientation = raw_get("orientation")
    if (
        type(orientation) is not str and not isinstance(orientation, str)
    ) or orientation not in _CL_BITMAP_ORIENTATIONS:
        raise FastpathCallError(
            f"cl_bitmap FFI response {prefix}.orientation must be eth_reth or reth_weth"
        )

    raw_ticks = raw_get("initialized_ticks")
    if type(raw_ticks) is not list and not isinstance(raw_ticks, list):
        raise FastpathCallError(f"cl_bitmap FFI response {prefix}.initialized_ticks must be a list")
    initialized_ticks: list[int] = []
    for tick_idx, tick_val in enumerate(raw_ticks):
        if type(tick_val) is not int and (
            isinstance(tick_val, bool) or not isinstance(tick_val, int)
        ):
            raise FastpathCallError(
                f"cl_bitmap FFI response {prefix}.initialized_ticks[{tick_idx}] must be an int"
            )
        initialized_ticks.append(tick_val)

    raw_end = raw_get("window_end_tick")
    window_end_tick = (
        None if raw_end is None else _require_strict_int_field(raw, "window_end_tick", prefix)
    )

    raw_liq_path = raw_get("liquidity_path")
    liquidity_path: list[int] | None
    if raw_liq_path is None:
        liquidity_path = None
    elif type(raw_liq_path) is list or isinstance(raw_liq_path, list):
        liquidity_path = [
            parse_int_str(item, f"{prefix}.liquidity_path[{liq_idx}]")
            for liq_idx, item in enumerate(raw_liq_path)
        ]
    else:
        raise FastpathCallError(
            f"cl_bitmap FFI response {prefix}.liquidity_path must be a list or null"
        )

    raw_cliff = raw_get("liquidity_cliff_tick")
    liquidity_cliff_tick = (
        None
        if raw_cliff is None
        else _require_strict_int_field(raw, "liquidity_cliff_tick", prefix)
    )

    return {
        "venue": venue,
        "orientation": orientation,
        "tick": _require_strict_int_field(raw, "tick", prefix),
        "tick_spacing": _require_strict_int_field(raw, "tick_spacing", prefix, non_negative=True),
        "start_word_pos": _require_strict_int_field(raw, "start_word_pos", prefix),
        "start_bit_pos": _require_strict_int_field(raw, "start_bit_pos", prefix, non_negative=True),
        "words_scanned": _require_strict_int_field(raw, "words_scanned", prefix, non_negative=True),
        "total_initialized_ticks_in_window": _require_strict_int_field(
            raw, "total_initialized_ticks_in_window", prefix, non_negative=True
        ),
        "initialized_ticks": initialized_ticks,
        "window_start_tick": _require_strict_int_field(raw, "window_start_tick", prefix),
        "window_end_tick": window_end_tick,
        "liquidity_path": liquidity_path,
        "liquidity_cliff_tick": liquidity_cliff_tick,
        "execution_eligible": False,
        "release_permitted": False,
    }


def _decode_cl_bitmap_result(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode and strictly validate an `oasis_scan_tick_bitmaps_json` result payload."""
    raw_get = raw.get
    if raw_get("execution_eligible") is not False or raw_get("release_permitted") is not False:
        raise FastpathCallError(
            "cl_bitmap FFI response violated fail-closed execution_eligible/release_permitted"
        )
    raw_results = raw_get("results")
    if type(raw_results) is not list and not isinstance(raw_results, list):
        raise FastpathCallError("cl_bitmap FFI response missing results list")
    return {
        "results": [
            _decode_cl_bitmap_venue_result(entry, idx) for idx, entry in enumerate(raw_results)
        ],
        "execution_eligible": False,
        "release_permitted": False,
    }


def _sanitize_reth_block_value(value: object, path: str, *, key_name: str | None = None) -> object:
    """Recursively validate strict non-float unified block inputs and stringify large ints."""
    return _sanitize_strict(value, path, _RETH_BLOCK_BOOL_KEYS, key_name=key_name)


def _decode_reth_block_decision(raw: object, prefix: str) -> dict[str, Any]:
    """Decode and strictly validate one `RethBlockBurnDecision` from Rust FFI."""
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"reth_block FFI response {prefix} must be a JSON object")
    decoded = _decode_reth_burn_result(raw)
    raw_get = raw.get
    bribe_source = raw_get("bribe_source")
    if (
        type(bribe_source) is not str and not isinstance(bribe_source, str)
    ) or bribe_source not in _RETH_BLOCK_BRIBE_SOURCES:
        raise FastpathCallError(
            f"reth_block FFI response {prefix}.bribe_source must be "
            "static_share or empirical_traces"
        )
    raw_emp_inv = raw_get("empirical_inventory_bribe_wei")
    raw_emp_atm = raw_get("empirical_atomic_bribe_wei")
    decoded["bribe_source"] = bribe_source
    decoded["empirical_inventory_bribe_wei"] = (
        None
        if raw_emp_inv is None
        else parse_int_str(raw_emp_inv, f"{prefix}.empirical_inventory_bribe_wei")
    )
    decoded["empirical_atomic_bribe_wei"] = (
        None
        if raw_emp_atm is None
        else parse_int_str(raw_emp_atm, f"{prefix}.empirical_atomic_bribe_wei")
    )
    return decoded


def _decode_reth_block_size_decision(raw: object, idx: int) -> dict[str, Any]:
    """Decode and strictly validate one `RethBlockSizeDecision` entry from Rust FFI."""
    prefix = f"size_decisions[{idx}]"
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"reth_block FFI response {prefix} must be a JSON object")
    raw_get = raw.get

    raw_atomic_gas = raw_get("atomic_gas")
    atomic_gas = (
        None
        if raw_atomic_gas is None
        else _require_strict_int_field(raw, "atomic_gas", prefix, non_negative=True)
    )
    raw_dex_rate = raw_get("dex_rate_wad")
    dex_rate_wad = (
        None if raw_dex_rate is None else parse_int_str(raw_dex_rate, f"{prefix}.dex_rate_wad")
    )
    raw_spread = raw_get("spread_bps")
    spread_bps = (
        None if raw_spread is None else _require_strict_int_field(raw, "spread_bps", prefix)
    )
    raw_decision = raw_get("decision")
    decision = (
        None
        if raw_decision is None
        else _decode_reth_block_decision(raw_decision, f"{prefix}.decision")
    )

    return {
        "reth_out_wei": parse_int_str(raw_get("reth_out_wei"), f"{prefix}.reth_out_wei"),
        "feasible": _require_strict_bool_field(raw, "feasible", prefix),
        "leg_count": _require_strict_int_field(raw, "leg_count", prefix, non_negative=True),
        "atomic_gas": atomic_gas,
        "dex_rate_wad": dex_rate_wad,
        "spread_bps": spread_bps,
        "selected_ev_wei": parse_int_str(raw_get("selected_ev_wei"), f"{prefix}.selected_ev_wei"),
        "decision": decision,
    }


def _decode_reth_block_result(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode and strictly validate an `oasis_evaluate_reth_block_json` result payload."""
    raw_get = raw.get
    if raw_get("execution_eligible") is not False or raw_get("release_permitted") is not False:
        raise FastpathCallError(
            "reth_block FFI response violated fail-closed execution_eligible/release_permitted"
        )
    if raw_get("schema") != _RETH_BLOCK_SCHEMA:
        raise FastpathCallError(
            f"reth_block FFI response schema must be {_RETH_BLOCK_SCHEMA!r}, "
            f"got {raw_get('schema')!r}"
        )

    raw_bitmap = raw_get("bitmap_scan")
    bitmap_scan: dict[str, Any] | None
    if raw_bitmap is None:
        bitmap_scan = None
    elif type(raw_bitmap) is dict or isinstance(raw_bitmap, Mapping):
        bitmap_scan = _decode_cl_bitmap_result(raw_bitmap)
    else:
        raise FastpathCallError("reth_block FFI response bitmap_scan must be an object or null")

    raw_ladder = raw_get("ladder")
    if type(raw_ladder) is not dict and not isinstance(raw_ladder, Mapping):
        raise FastpathCallError("reth_block FFI response missing ladder object")
    ladder = _decode_cl_split_result(raw_ladder)

    raw_size_decisions = raw_get("size_decisions")
    if type(raw_size_decisions) is not list and not isinstance(raw_size_decisions, list):
        raise FastpathCallError("reth_block FFI response missing size_decisions list")
    size_decisions = [
        _decode_reth_block_size_decision(entry, idx) for idx, entry in enumerate(raw_size_decisions)
    ]

    raw_best_size = raw_get("best_size_reth_wei")
    best_size_reth_wei = (
        None if raw_best_size is None else parse_int_str(raw_best_size, "best_size_reth_wei")
    )
    best_mode = raw_get("best_mode")
    if (type(best_mode) is not str and not isinstance(best_mode, str)) or not best_mode:
        raise FastpathCallError("reth_block FFI response best_mode must be a non-empty string")

    return {
        "schema": _RETH_BLOCK_SCHEMA,
        "block_number": _require_strict_int_field(raw, "block_number", "root", non_negative=True),
        "base_fee_wei": parse_int_str(raw_get("base_fee_wei"), "base_fee_wei"),
        "protocol_rate_wad": parse_int_str(raw_get("protocol_rate_wad"), "protocol_rate_wad"),
        "bitmap_scan": bitmap_scan,
        "ladder": ladder,
        "size_decisions": size_decisions,
        "best_size_reth_wei": best_size_reth_wei,
        "best_mode": best_mode,
        "best_ev_wei": parse_int_str(raw_get("best_ev_wei"), "best_ev_wei"),
        "execution_eligible": False,
        "release_permitted": False,
    }


def _sanitize_wsteth_two_hop_value(
    value: object, path: str, *, key_name: str | None = None
) -> object:
    """Validate strict non-float wstETH 2-hop inputs and stringify large ints."""
    return _sanitize_strict(value, path, _WSTETH_TWO_HOP_BOOL_KEYS, key_name=key_name)


def _parse_canonical_dec_str(value: object, name: str, *, non_negative: bool = False) -> int:
    if type(value) is not str:
        raise FastpathCallError(f"expected integer string for {name}, got {type(value).__name__}")
    if not value:
        raise FastpathCallError(f"empty integer string for {name}")
    first = value[0]
    if first == "-":
        digits = value[1:]
        if non_negative or not digits or digits == "0" or (len(digits) > 1 and digits[0] == "0"):
            raise FastpathCallError(f"invalid integer string for {name}: {value!r}")
        if not digits.isascii() or not digits.isdigit():
            raise FastpathCallError(f"invalid integer string for {name}: {value!r}")
        return int(value, 10)
    if (len(value) > 1 and first == "0") or not value.isascii() or not value.isdigit():
        raise FastpathCallError(f"invalid integer string for {name}: {value!r}")
    return int(value, 10)


def _require_wsteth_exact_keys(
    raw: Mapping[str, Any], expected: frozenset[str], prefix: str
) -> None:
    if len(raw) != len(expected) or not expected.issuperset(raw):
        keys = frozenset(raw.keys())
        extra = sorted(keys - expected)
        missing = sorted(expected - keys)
        raise FastpathCallError(
            f"wsteth_two_hop FFI response {prefix} key mismatch: "
            f"missing={missing!r} extra={extra!r}"
        )


def _require_wsteth_isolation_flags(raw: Mapping[str, Any], prefix: str) -> None:
    if (
        raw.get("counts_toward_direct_5bps_gate") is False
        and raw.get("execution_eligible") is False
        and raw.get("release_permitted") is False
        and raw.get("promotion_evaluated") is False
    ):
        return
    for flag in _WSTETH_TWO_HOP_ISOLATION_KEYS:
        if raw.get(flag) is not False:
            raise FastpathCallError(
                f"wsteth_two_hop FFI response {prefix} violated fail-closed {flag}"
            )


def _require_wsteth_nonempty_str(raw: Mapping[str, Any], key: str, prefix: str) -> str:
    val = raw.get(key)
    if type(val) is not str or not val:
        raise FastpathCallError(
            f"wsteth_two_hop FFI response {prefix}.{key} must be a non-empty string"
        )
    return val


def _require_wsteth_unit(raw: Mapping[str, Any], key: str, expected: str, prefix: str) -> str:
    val = raw.get(key)
    if val != expected:
        raise FastpathCallError(
            f"wsteth_two_hop FFI response {prefix}.{key} must be {expected!r}, got {val!r}"
        )
    return expected


def _require_wsteth_int(
    raw: Mapping[str, Any],
    key: str,
    prefix: str,
    *,
    non_negative: bool = False,
) -> int:
    val = raw.get(key)
    if type(val) is not int:
        raise FastpathCallError(f"wsteth_two_hop FFI response {prefix}.{key} must be a strict int")
    if non_negative and val < 0:
        raise FastpathCallError(f"wsteth_two_hop FFI response {prefix}.{key} must be non-negative")
    return val


def _decode_wsteth_leg1(raw: object, prefix: str) -> dict[str, Any]:
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"wsteth_two_hop FFI response {prefix} must be a JSON object")
    _require_wsteth_exact_keys(raw, _WSTETH_TWO_HOP_LEG1_KEYS, prefix)
    _require_wsteth_isolation_flags(raw, prefix)
    if raw.get("protocol") != "ekubo":
        raise FastpathCallError(f"wsteth_two_hop FFI response {prefix}.protocol must be 'ekubo'")
    raw_eth_in = raw.get("eth_in_wei")
    raw_fee_u64 = raw.get("fee_u64")
    raw_final_tick = raw.get("final_tick")
    raw_final_sqrt = raw.get("final_sqrt_price")
    return {
        "pool_id": _require_wsteth_nonempty_str(raw, "pool_id", prefix),
        "venue": _require_wsteth_nonempty_str(raw, "venue", prefix),
        "protocol": "ekubo",
        "input_unit": _require_wsteth_unit(raw, "input_unit", _WSTETH_TWO_HOP_ETH_UNIT, prefix),
        "output_unit": _require_wsteth_unit(
            raw, "output_unit", _WSTETH_TWO_HOP_WSTETH_UNIT, prefix
        ),
        "wsteth_out_wei": _parse_canonical_dec_str(
            raw.get("wsteth_out_wei"), f"{prefix}.wsteth_out_wei", non_negative=True
        ),
        "eth_in_wei": (
            None
            if raw_eth_in is None
            else _parse_canonical_dec_str(raw_eth_in, f"{prefix}.eth_in_wei", non_negative=True)
        ),
        "fee_u64": (
            None
            if raw_fee_u64 is None
            else _require_wsteth_int(raw, "fee_u64", prefix, non_negative=True)
        ),
        "ticks_crossed": _require_wsteth_int(raw, "ticks_crossed", prefix, non_negative=True),
        "segments_used": _require_wsteth_int(raw, "segments_used", prefix, non_negative=True),
        "final_tick": (
            None if raw_final_tick is None else _require_wsteth_int(raw, "final_tick", prefix)
        ),
        "final_sqrt_price": (
            None
            if raw_final_sqrt is None
            else _parse_canonical_dec_str(
                raw_final_sqrt, f"{prefix}.final_sqrt_price", non_negative=True
            )
        ),
        "status": _require_wsteth_nonempty_str(raw, "status", prefix),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _decode_wsteth_leg2(raw: object, prefix: str) -> dict[str, Any]:
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"wsteth_two_hop FFI response {prefix} must be a JSON object")
    _require_wsteth_exact_keys(raw, _WSTETH_TWO_HOP_LEG2_KEYS, prefix)
    _require_wsteth_isolation_flags(raw, prefix)
    if raw.get("protocol") != "univ4":
        raise FastpathCallError(f"wsteth_two_hop FFI response {prefix}.protocol must be 'univ4'")
    raw_wsteth_in = raw.get("wsteth_in_wei")
    raw_swap_fee = raw.get("swap_fee_pips")
    raw_final_tick = raw.get("final_tick")
    raw_final_sqrt = raw.get("final_sqrt_price")
    return {
        "pool_id": _require_wsteth_nonempty_str(raw, "pool_id", prefix),
        "venue": _require_wsteth_nonempty_str(raw, "venue", prefix),
        "protocol": "univ4",
        "input_unit": _require_wsteth_unit(raw, "input_unit", _WSTETH_TWO_HOP_WSTETH_UNIT, prefix),
        "output_unit": _require_wsteth_unit(raw, "output_unit", _WSTETH_TWO_HOP_RETH_UNIT, prefix),
        "reth_out_wei": _parse_canonical_dec_str(
            raw.get("reth_out_wei"), f"{prefix}.reth_out_wei", non_negative=True
        ),
        "wsteth_in_wei": (
            None
            if raw_wsteth_in is None
            else _parse_canonical_dec_str(
                raw_wsteth_in, f"{prefix}.wsteth_in_wei", non_negative=True
            )
        ),
        "swap_fee_pips": (
            None
            if raw_swap_fee is None
            else _require_wsteth_int(raw, "swap_fee_pips", prefix, non_negative=True)
        ),
        "ticks_crossed": _require_wsteth_int(raw, "ticks_crossed", prefix, non_negative=True),
        "segments_used": _require_wsteth_int(raw, "segments_used", prefix, non_negative=True),
        "final_tick": (
            None if raw_final_tick is None else _require_wsteth_int(raw, "final_tick", prefix)
        ),
        "final_sqrt_price": (
            None
            if raw_final_sqrt is None
            else _parse_canonical_dec_str(
                raw_final_sqrt, f"{prefix}.final_sqrt_price", non_negative=True
            )
        ),
        "status": _require_wsteth_nonempty_str(raw, "status", prefix),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _decode_wsteth_pool_quote(raw: object, prefix: str) -> dict[str, Any]:
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"wsteth_two_hop FFI response {prefix} must be a JSON object")
    _require_wsteth_exact_keys(raw, _WSTETH_TWO_HOP_POOL_QUOTE_KEYS, prefix)
    _require_wsteth_isolation_flags(raw, prefix)

    raw_leg1 = raw.get("leg1")
    raw_leg2 = raw.get("leg2")
    raw_failed_leg = raw.get("failed_leg")
    if raw_failed_leg is not None and (
        type(raw_failed_leg) is not str or raw_failed_leg not in _WSTETH_TWO_HOP_FAILED_LEGS
    ):
        raise FastpathCallError(
            f"wsteth_two_hop FFI response {prefix}.failed_leg must be 'leg1', 'leg2', or null"
        )

    def _opt_uint(key: str) -> int | None:
        val = raw.get(key)
        return (
            None
            if val is None
            else _parse_canonical_dec_str(val, f"{prefix}.{key}", non_negative=True)
        )

    def _opt_signed(key: str) -> int | None:
        val = raw.get(key)
        return None if val is None else _parse_canonical_dec_str(val, f"{prefix}.{key}")

    raw_gross_bps = raw.get("gross_spread_bps")
    raw_gas_used = raw.get("gas_used")
    raw_gas_share = raw.get("gas_share_of_gross_bps")

    return {
        "eth_in_unit": _require_wsteth_unit(raw, "eth_in_unit", _WSTETH_TWO_HOP_ETH_UNIT, prefix),
        "wsteth_intermediate_unit": _require_wsteth_unit(
            raw, "wsteth_intermediate_unit", _WSTETH_TWO_HOP_WSTETH_UNIT, prefix
        ),
        "reth_out_unit": _require_wsteth_unit(
            raw, "reth_out_unit", _WSTETH_TWO_HOP_RETH_UNIT, prefix
        ),
        "leg1_pool_id": _require_wsteth_nonempty_str(raw, "leg1_pool_id", prefix),
        "leg1_venue": _require_wsteth_nonempty_str(raw, "leg1_venue", prefix),
        "leg2_pool_id": _require_wsteth_nonempty_str(raw, "leg2_pool_id", prefix),
        "leg2_venue": _require_wsteth_nonempty_str(raw, "leg2_venue", prefix),
        "reth_out_wei": _parse_canonical_dec_str(
            raw.get("reth_out_wei"), f"{prefix}.reth_out_wei", non_negative=True
        ),
        "wsteth_intermediate_wei": _opt_uint("wsteth_intermediate_wei"),
        "eth_in_wei": _opt_uint("eth_in_wei"),
        "effective_eth_per_reth_wad": _opt_uint("effective_eth_per_reth_wad"),
        "leg1_ticks_crossed": _require_wsteth_int(
            raw, "leg1_ticks_crossed", prefix, non_negative=True
        ),
        "leg2_ticks_crossed": _require_wsteth_int(
            raw, "leg2_ticks_crossed", prefix, non_negative=True
        ),
        "total_ticks_crossed": _require_wsteth_int(
            raw, "total_ticks_crossed", prefix, non_negative=True
        ),
        "leg1": None if raw_leg1 is None else _decode_wsteth_leg1(raw_leg1, f"{prefix}.leg1"),
        "leg2": None if raw_leg2 is None else _decode_wsteth_leg2(raw_leg2, f"{prefix}.leg2"),
        "exchange_rate_wad": _opt_uint("exchange_rate_wad"),
        "eth_redeemed_wei": _opt_uint("eth_redeemed_wei"),
        "gross_spread_wei": _opt_signed("gross_spread_wei"),
        "gross_spread_bps": (
            None if raw_gross_bps is None else _require_wsteth_int(raw, "gross_spread_bps", prefix)
        ),
        "gas_used": (
            None
            if raw_gas_used is None
            else _require_wsteth_int(raw, "gas_used", prefix, non_negative=True)
        ),
        "base_fee_wei": _opt_uint("base_fee_wei"),
        "gas_cost_wei": _opt_uint("gas_cost_wei"),
        "net_before_bribe_wei": _opt_signed("net_before_bribe_wei"),
        "gas_share_of_gross_bps": (
            None
            if raw_gas_share is None
            else _require_wsteth_int(raw, "gas_share_of_gross_bps", prefix, non_negative=True)
        ),
        "status": _require_wsteth_nonempty_str(raw, "status", prefix),
        "failed_leg": raw_failed_leg,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _decode_wsteth_gas_breakeven(raw: object, prefix: str) -> dict[str, Any]:
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"wsteth_two_hop FFI response {prefix} must be a JSON object")
    _require_wsteth_exact_keys(raw, _WSTETH_TWO_HOP_BREAKEVEN_KEYS, prefix)
    _require_wsteth_isolation_flags(raw, prefix)
    return {
        "eth_in_unit": _require_wsteth_unit(raw, "eth_in_unit", _WSTETH_TWO_HOP_ETH_UNIT, prefix),
        "reth_out_unit": _require_wsteth_unit(
            raw, "reth_out_unit", _WSTETH_TWO_HOP_RETH_UNIT, prefix
        ),
        "reth_out_wei": _parse_canonical_dec_str(
            raw.get("reth_out_wei"), f"{prefix}.reth_out_wei", non_negative=True
        ),
        "eth_in_wei": _parse_canonical_dec_str(
            raw.get("eth_in_wei"), f"{prefix}.eth_in_wei", non_negative=True
        ),
        "gross_spread_wei": _parse_canonical_dec_str(
            raw.get("gross_spread_wei"), f"{prefix}.gross_spread_wei"
        ),
        "base_fee_wei": _parse_canonical_dec_str(
            raw.get("base_fee_wei"), f"{prefix}.base_fee_wei", non_negative=True
        ),
        "atomic_gas_used": _require_wsteth_int(raw, "atomic_gas_used", prefix, non_negative=True),
        "competitor_gas_used": _require_wsteth_int(
            raw, "competitor_gas_used", prefix, non_negative=True
        ),
        "atomic_gas_cost_wei": _parse_canonical_dec_str(
            raw.get("atomic_gas_cost_wei"), f"{prefix}.atomic_gas_cost_wei", non_negative=True
        ),
        "competitor_gas_cost_wei": _parse_canonical_dec_str(
            raw.get("competitor_gas_cost_wei"),
            f"{prefix}.competitor_gas_cost_wei",
            non_negative=True,
        ),
        "gas_savings_wei": _parse_canonical_dec_str(
            raw.get("gas_savings_wei"), f"{prefix}.gas_savings_wei"
        ),
        "atomic_net_before_bribe_wei": _parse_canonical_dec_str(
            raw.get("atomic_net_before_bribe_wei"), f"{prefix}.atomic_net_before_bribe_wei"
        ),
        "competitor_net_before_bribe_wei": _parse_canonical_dec_str(
            raw.get("competitor_net_before_bribe_wei"),
            f"{prefix}.competitor_net_before_bribe_wei",
        ),
        "atomic_breakeven_spread_bps": _require_wsteth_int(
            raw, "atomic_breakeven_spread_bps", prefix, non_negative=True
        ),
        "competitor_breakeven_spread_bps": _require_wsteth_int(
            raw, "competitor_breakeven_spread_bps", prefix, non_negative=True
        ),
        "atomic_profitable": _require_strict_bool_field(raw, "atomic_profitable", prefix),
        "competitor_profitable": _require_strict_bool_field(raw, "competitor_profitable", prefix),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _decode_wsteth_size_selection(raw: object, idx: int) -> dict[str, Any]:
    prefix = f"results[{idx}]"
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"wsteth_two_hop FFI response {prefix} must be a JSON object")
    _require_wsteth_exact_keys(raw, _WSTETH_TWO_HOP_SELECTION_KEYS, prefix)
    _require_wsteth_isolation_flags(raw, prefix)

    selected_pid = raw.get("selected_v4_pool_id")
    if selected_pid is not None and (type(selected_pid) is not str or not selected_pid):
        raise FastpathCallError(
            f"wsteth_two_hop FFI response {prefix}.selected_v4_pool_id must be str or null"
        )
    selected_venue = raw.get("selected_v4_venue")
    if selected_venue is not None and (type(selected_venue) is not str or not selected_venue):
        raise FastpathCallError(
            f"wsteth_two_hop FFI response {prefix}.selected_v4_venue must be str or null"
        )

    raw_eth_in = raw.get("eth_in_wei")
    raw_wsteth_in = raw.get("wsteth_intermediate_wei")
    raw_selected = raw.get("selected_quote")
    raw_breakeven = raw.get("gas_breakeven")
    raw_pool_quotes = raw.get("pool_quotes")
    if type(raw_pool_quotes) is not dict and not isinstance(raw_pool_quotes, Mapping):
        raise FastpathCallError(
            f"wsteth_two_hop FFI response {prefix}.pool_quotes must be a JSON object"
        )
    pool_quotes: dict[str, dict[str, Any]] = {}
    for pid, q_val in raw_pool_quotes.items():
        if type(pid) is not str or not pid:
            raise FastpathCallError(
                f"wsteth_two_hop FFI response {prefix}.pool_quotes keys must be non-empty strings"
            )
        pool_quotes[pid] = _decode_wsteth_pool_quote(q_val, f"{prefix}.pool_quotes[{pid}]")

    if raw_selected is None:
        selected_quote: dict[str, Any] | None = None
    elif (
        selected_pid is not None
        and selected_pid in raw_pool_quotes
        and raw_selected == raw_pool_quotes[selected_pid]
    ):
        selected_quote = pool_quotes[selected_pid]
    else:
        selected_quote = _decode_wsteth_pool_quote(raw_selected, f"{prefix}.selected_quote")

    return {
        "eth_in_unit": _require_wsteth_unit(raw, "eth_in_unit", _WSTETH_TWO_HOP_ETH_UNIT, prefix),
        "wsteth_intermediate_unit": _require_wsteth_unit(
            raw, "wsteth_intermediate_unit", _WSTETH_TWO_HOP_WSTETH_UNIT, prefix
        ),
        "reth_out_unit": _require_wsteth_unit(
            raw, "reth_out_unit", _WSTETH_TWO_HOP_RETH_UNIT, prefix
        ),
        "reth_out_wei": _parse_canonical_dec_str(
            raw.get("reth_out_wei"), f"{prefix}.reth_out_wei", non_negative=True
        ),
        "selected_v4_pool_id": selected_pid,
        "selected_v4_venue": selected_venue,
        "eth_in_wei": (
            None
            if raw_eth_in is None
            else _parse_canonical_dec_str(raw_eth_in, f"{prefix}.eth_in_wei", non_negative=True)
        ),
        "wsteth_intermediate_wei": (
            None
            if raw_wsteth_in is None
            else _parse_canonical_dec_str(
                raw_wsteth_in, f"{prefix}.wsteth_intermediate_wei", non_negative=True
            )
        ),
        "selected_quote": selected_quote,
        "pool_quotes": pool_quotes,
        "gas_breakeven": (
            None
            if raw_breakeven is None
            else _decode_wsteth_gas_breakeven(raw_breakeven, f"{prefix}.gas_breakeven")
        ),
        "quoted_pool_count": _require_wsteth_int(
            raw, "quoted_pool_count", prefix, non_negative=True
        ),
        "evaluated_pool_count": _require_wsteth_int(
            raw, "evaluated_pool_count", prefix, non_negative=True
        ),
        "status": _require_wsteth_nonempty_str(raw, "status", prefix),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _decode_wsteth_two_hop_result_inplace(root: dict[str, Any]) -> dict[str, Any] | None:
    """Zero-allocation strict in-place validator for freshly JSON-parsed FFI responses.

    Enforces the exact same fail-closed invariants as `_decode_wsteth_two_hop_result`
    (exact key counts + every required key checked, strict `False` isolation flags, exact
    asset unit tags, strict `int`/`str`/`bool` types, canonical base-10 integer strings).
    Returns `None` on any anomaly so the caller falls back to `_decode_wsteth_two_hop_result`
    on a clean copy for full path-attributed `FastpathCallError` diagnostics.
    """
    _type = type
    _int = int
    _len = len
    _str = str
    _dict = dict
    _bool = bool
    _list = list
    eth_u = _WSTETH_TWO_HOP_ETH_UNIT
    wst_u = _WSTETH_TWO_HOP_WSTETH_UNIT
    ret_u = _WSTETH_TWO_HOP_RETH_UNIT
    failed_legs = _WSTETH_TWO_HOP_FAILED_LEGS

    u_cache: dict[str, int] = {}
    s_cache: dict[str, int] = {}
    u_get = u_cache.get
    s_get = s_cache.get

    def _parse_u_miss(val: object) -> int | None:
        if (
            type(val) is not str
            or not val.isascii()
            or not val.isdigit()
            or (_len(val) > 1 and val[0] == "0")
        ):
            return None
        parsed = _int(val, 10)
        u_cache[val] = parsed
        return parsed

    def _parse_s_miss(val: object) -> int | None:
        if type(val) is not str or not val:
            return None
        if val[0] == "-":
            digits = val[1:]
            if not digits or digits[0] == "0" or not digits.isascii() or not digits.isdigit():
                return None
        elif (_len(val) > 1 and val[0] == "0") or not val.isascii() or not val.isdigit():
            return None
        parsed = _int(val, 10)
        s_cache[val] = parsed
        return parsed

    try:
        if (
            _type(root) is not _dict
            or _len(root) != 12
            or root["counts_toward_direct_5bps_gate"] is not False
            or root["execution_eligible"] is not False
            or root["release_permitted"] is not False
            or root["promotion_evaluated"] is not False
            or root["schema"] != _WSTETH_TWO_HOP_SCHEMA
            or root["eth_in_unit"] != eth_u
            or root["wsteth_intermediate_unit"] != wst_u
            or root["reth_out_unit"] != ret_u
        ):
            return None
        l1_pid = root["leg1_pool_id"]
        if _type(l1_pid) is not _str or not l1_pid:
            return None
        max_ticks = root["max_ticks"]
        if _type(max_ticks) is not _int or max_ticks < 0:
            return None
        l2_pids = root["leg2_pool_ids"]
        if _type(l2_pids) is not _list:
            return None
        for item in l2_pids:
            if _type(item) is not _str or not item:
                return None
        results = root["results"]
        if _type(results) is not _list:
            return None

        for row in results:
            if (
                _type(row) is not _dict
                or _len(row) != 18
                or row["counts_toward_direct_5bps_gate"] is not False
                or row["execution_eligible"] is not False
                or row["release_permitted"] is not False
                or row["promotion_evaluated"] is not False
                or row["eth_in_unit"] != eth_u
                or row["wsteth_intermediate_unit"] != wst_u
                or row["reth_out_unit"] != ret_u
            ):
                return None
            spid = row["selected_v4_pool_id"]
            if spid is not None and (_type(spid) is not _str or not spid):
                return None
            svenue = row["selected_v4_venue"]
            if svenue is not None and (_type(svenue) is not _str or not svenue):
                return None
            rstat = row["status"]
            if _type(rstat) is not _str or not rstat:
                return None
            qcount = row["quoted_pool_count"]
            ecount = row["evaluated_pool_count"]
            if _type(qcount) is not _int or qcount < 0 or _type(ecount) is not _int or ecount < 0:
                return None

            v = row["reth_out_wei"]
            n = u_get(v)
            if n is None:
                n = _parse_u_miss(v)
                if n is None:
                    return None
            row["reth_out_wei"] = n
            v = row["eth_in_wei"]
            if v is not None:
                n = u_get(v)
                if n is None:
                    n = _parse_u_miss(v)
                    if n is None:
                        return None
                row["eth_in_wei"] = n
            v = row["wsteth_intermediate_wei"]
            if v is not None:
                n = u_get(v)
                if n is None:
                    n = _parse_u_miss(v)
                    if n is None:
                        return None
                row["wsteth_intermediate_wei"] = n

            pqs = row["pool_quotes"]
            if _type(pqs) is not _dict:
                return None
            raw_sq = row["selected_quote"]
            sq_matches_pool = (
                raw_sq is not None and spid is not None and spid in pqs and raw_sq == pqs[spid]
            )

            for pid, pq in pqs.items():
                if _type(pid) is not _str or not pid:
                    return None
                if (
                    _type(pq) is not _dict
                    or _len(pq) != 31
                    or pq["counts_toward_direct_5bps_gate"] is not False
                    or pq["execution_eligible"] is not False
                    or pq["release_permitted"] is not False
                    or pq["promotion_evaluated"] is not False
                    or pq["eth_in_unit"] != eth_u
                    or pq["wsteth_intermediate_unit"] != wst_u
                    or pq["reth_out_unit"] != ret_u
                ):
                    return None
                s1 = pq["leg1_pool_id"]
                s2 = pq["leg1_venue"]
                s3 = pq["leg2_pool_id"]
                s4 = pq["leg2_venue"]
                s5 = pq["status"]
                if (
                    _type(s1) is not _str
                    or not s1
                    or _type(s2) is not _str
                    or not s2
                    or _type(s3) is not _str
                    or not s3
                    or _type(s4) is not _str
                    or not s4
                    or _type(s5) is not _str
                    or not s5
                ):
                    return None
                fl = pq["failed_leg"]
                if fl is not None and (_type(fl) is not _str or fl not in failed_legs):
                    return None
                tc1 = pq["leg1_ticks_crossed"]
                tc2 = pq["leg2_ticks_crossed"]
                tct = pq["total_ticks_crossed"]
                if (
                    _type(tc1) is not _int
                    or tc1 < 0
                    or _type(tc2) is not _int
                    or tc2 < 0
                    or _type(tct) is not _int
                    or tct < 0
                ):
                    return None
                v = pq["gross_spread_bps"]
                if v is not None and _type(v) is not _int:
                    return None
                v = pq["gas_used"]
                if v is not None and (_type(v) is not _int or v < 0):
                    return None
                v = pq["gas_share_of_gross_bps"]
                if v is not None and (_type(v) is not _int or v < 0):
                    return None

                v = pq["reth_out_wei"]
                n = u_get(v)
                if n is None:
                    n = _parse_u_miss(v)
                    if n is None:
                        return None
                pq["reth_out_wei"] = n
                v = pq["wsteth_intermediate_wei"]
                if v is not None:
                    n = u_get(v)
                    if n is None:
                        n = _parse_u_miss(v)
                        if n is None:
                            return None
                    pq["wsteth_intermediate_wei"] = n
                v = pq["eth_in_wei"]
                if v is not None:
                    n = u_get(v)
                    if n is None:
                        n = _parse_u_miss(v)
                        if n is None:
                            return None
                    pq["eth_in_wei"] = n
                v = pq["effective_eth_per_reth_wad"]
                if v is not None:
                    n = u_get(v)
                    if n is None:
                        n = _parse_u_miss(v)
                        if n is None:
                            return None
                    pq["effective_eth_per_reth_wad"] = n
                v = pq["exchange_rate_wad"]
                if v is not None:
                    n = u_get(v)
                    if n is None:
                        n = _parse_u_miss(v)
                        if n is None:
                            return None
                    pq["exchange_rate_wad"] = n
                v = pq["eth_redeemed_wei"]
                if v is not None:
                    n = u_get(v)
                    if n is None:
                        n = _parse_u_miss(v)
                        if n is None:
                            return None
                    pq["eth_redeemed_wei"] = n
                v = pq["base_fee_wei"]
                if v is not None:
                    n = u_get(v)
                    if n is None:
                        n = _parse_u_miss(v)
                        if n is None:
                            return None
                    pq["base_fee_wei"] = n
                v = pq["gas_cost_wei"]
                if v is not None:
                    n = u_get(v)
                    if n is None:
                        n = _parse_u_miss(v)
                        if n is None:
                            return None
                    pq["gas_cost_wei"] = n
                v = pq["gross_spread_wei"]
                if v is not None:
                    n = s_get(v)
                    if n is None:
                        n = _parse_s_miss(v)
                        if n is None:
                            return None
                    pq["gross_spread_wei"] = n
                v = pq["net_before_bribe_wei"]
                if v is not None:
                    n = s_get(v)
                    if n is None:
                        n = _parse_s_miss(v)
                        if n is None:
                            return None
                    pq["net_before_bribe_wei"] = n

                l1 = pq["leg1"]
                if l1 is not None:
                    if (
                        _type(l1) is not _dict
                        or _len(l1) != 17
                        or l1["counts_toward_direct_5bps_gate"] is not False
                        or l1["execution_eligible"] is not False
                        or l1["release_permitted"] is not False
                        or l1["promotion_evaluated"] is not False
                        or l1["protocol"] != "ekubo"
                        or l1["input_unit"] != eth_u
                        or l1["output_unit"] != wst_u
                    ):
                        return None
                    lp1 = l1["pool_id"]
                    lv1 = l1["venue"]
                    ls1 = l1["status"]
                    if (
                        _type(lp1) is not _str
                        or not lp1
                        or _type(lv1) is not _str
                        or not lv1
                        or _type(ls1) is not _str
                        or not ls1
                    ):
                        return None
                    lf1 = l1["fee_u64"]
                    lt1 = l1["ticks_crossed"]
                    lg1 = l1["segments_used"]
                    if (
                        (lf1 is not None and (_type(lf1) is not _int or lf1 < 0))
                        or _type(lt1) is not _int
                        or lt1 < 0
                        or _type(lg1) is not _int
                        or lg1 < 0
                    ):
                        return None
                    ft1 = l1["final_tick"]
                    if ft1 is not None and _type(ft1) is not _int:
                        return None
                    v = l1["wsteth_out_wei"]
                    n = u_get(v)
                    if n is None:
                        n = _parse_u_miss(v)
                        if n is None:
                            return None
                    l1["wsteth_out_wei"] = n
                    v = l1["eth_in_wei"]
                    if v is not None:
                        n = u_get(v)
                        if n is None:
                            n = _parse_u_miss(v)
                            if n is None:
                                return None
                        l1["eth_in_wei"] = n
                    v = l1["final_sqrt_price"]
                    if v is not None:
                        n = u_get(v)
                        if n is None:
                            n = _parse_u_miss(v)
                            if n is None:
                                return None
                        l1["final_sqrt_price"] = n

                l2 = pq["leg2"]
                if l2 is not None:
                    if (
                        _type(l2) is not _dict
                        or _len(l2) != 17
                        or l2["counts_toward_direct_5bps_gate"] is not False
                        or l2["execution_eligible"] is not False
                        or l2["release_permitted"] is not False
                        or l2["promotion_evaluated"] is not False
                        or l2["protocol"] != "univ4"
                        or l2["input_unit"] != wst_u
                        or l2["output_unit"] != ret_u
                    ):
                        return None
                    lp2 = l2["pool_id"]
                    lv2 = l2["venue"]
                    ls2 = l2["status"]
                    if (
                        _type(lp2) is not _str
                        or not lp2
                        or _type(lv2) is not _str
                        or not lv2
                        or _type(ls2) is not _str
                        or not ls2
                    ):
                        return None
                    sf2 = l2["swap_fee_pips"]
                    if sf2 is not None and (_type(sf2) is not _int or sf2 < 0):
                        return None
                    lt2 = l2["ticks_crossed"]
                    lg2 = l2["segments_used"]
                    if _type(lt2) is not _int or lt2 < 0 or _type(lg2) is not _int or lg2 < 0:
                        return None
                    ft2 = l2["final_tick"]
                    if ft2 is not None and _type(ft2) is not _int:
                        return None
                    v = l2["reth_out_wei"]
                    n = u_get(v)
                    if n is None:
                        n = _parse_u_miss(v)
                        if n is None:
                            return None
                    l2["reth_out_wei"] = n
                    v = l2["wsteth_in_wei"]
                    if v is not None:
                        n = u_get(v)
                        if n is None:
                            n = _parse_u_miss(v)
                            if n is None:
                                return None
                        l2["wsteth_in_wei"] = n
                    v = l2["final_sqrt_price"]
                    if v is not None:
                        n = u_get(v)
                        if n is None:
                            n = _parse_u_miss(v)
                            if n is None:
                                return None
                        l2["final_sqrt_price"] = n

            if raw_sq is not None:
                if sq_matches_pool:
                    row["selected_quote"] = pqs[spid]
                else:
                    return None

            be = row["gas_breakeven"]
            if be is not None:
                if (
                    _type(be) is not _dict
                    or _len(be) != 21
                    or be["counts_toward_direct_5bps_gate"] is not False
                    or be["execution_eligible"] is not False
                    or be["release_permitted"] is not False
                    or be["promotion_evaluated"] is not False
                    or be["eth_in_unit"] != eth_u
                    or be["reth_out_unit"] != ret_u
                    or _type(be["atomic_gas_used"]) is not _int
                    or be["atomic_gas_used"] < 0
                    or _type(be["competitor_gas_used"]) is not _int
                    or be["competitor_gas_used"] < 0
                    or _type(be["atomic_breakeven_spread_bps"]) is not _int
                    or be["atomic_breakeven_spread_bps"] < 0
                    or _type(be["competitor_breakeven_spread_bps"]) is not _int
                    or be["competitor_breakeven_spread_bps"] < 0
                    or _type(be["atomic_profitable"]) is not _bool
                    or _type(be["competitor_profitable"]) is not _bool
                ):
                    return None
                v = be["reth_out_wei"]
                n = u_get(v)
                if n is None:
                    n = _parse_u_miss(v)
                    if n is None:
                        return None
                be["reth_out_wei"] = n
                v = be["eth_in_wei"]
                n = u_get(v)
                if n is None:
                    n = _parse_u_miss(v)
                    if n is None:
                        return None
                be["eth_in_wei"] = n
                v = be["base_fee_wei"]
                n = u_get(v)
                if n is None:
                    n = _parse_u_miss(v)
                    if n is None:
                        return None
                be["base_fee_wei"] = n
                v = be["atomic_gas_cost_wei"]
                n = u_get(v)
                if n is None:
                    n = _parse_u_miss(v)
                    if n is None:
                        return None
                be["atomic_gas_cost_wei"] = n
                v = be["competitor_gas_cost_wei"]
                n = u_get(v)
                if n is None:
                    n = _parse_u_miss(v)
                    if n is None:
                        return None
                be["competitor_gas_cost_wei"] = n
                v = be["gross_spread_wei"]
                n = s_get(v)
                if n is None:
                    n = _parse_s_miss(v)
                    if n is None:
                        return None
                be["gross_spread_wei"] = n
                v = be["gas_savings_wei"]
                n = s_get(v)
                if n is None:
                    n = _parse_s_miss(v)
                    if n is None:
                        return None
                be["gas_savings_wei"] = n
                v = be["atomic_net_before_bribe_wei"]
                n = s_get(v)
                if n is None:
                    n = _parse_s_miss(v)
                    if n is None:
                        return None
                be["atomic_net_before_bribe_wei"] = n
                v = be["competitor_net_before_bribe_wei"]
                n = s_get(v)
                if n is None:
                    n = _parse_s_miss(v)
                    if n is None:
                        return None
                be["competitor_net_before_bribe_wei"] = n
        return root
    except KeyError, TypeError:
        return None


def _decode_wsteth_two_hop_compact(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode and strictly validate a compact `oasis.rust-wsteth-two-hop-eval.compact.v1` payload.

    Expands the compact positional wire format back into the exact public
    `oasis.rust-wsteth-two-hop-eval.v1` dictionary shape while strictly enforcing
    exact keys, fail-closed isolation flags, explicit asset units, exact types,
    and canonical base-10 integer strings on every single field.
    """
    _type = type
    _int = int
    _len = len
    _str = str
    _list = list
    _bool = bool
    eth_u = _WSTETH_TWO_HOP_ETH_UNIT
    wst_u = _WSTETH_TWO_HOP_WSTETH_UNIT
    ret_u = _WSTETH_TWO_HOP_RETH_UNIT
    failed_legs = _WSTETH_TWO_HOP_FAILED_LEGS

    if _type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError("wsteth_two_hop compact FFI response must be a JSON object")
    if _len(raw) != 16 or not _WSTETH_TWO_HOP_COMPACT_KEYS.issuperset(raw):
        _require_wsteth_exact_keys(raw, _WSTETH_TWO_HOP_COMPACT_KEYS, "root")
    if (
        raw["counts_toward_direct_5bps_gate"] is not False
        or raw["execution_eligible"] is not False
        or raw["release_permitted"] is not False
        or raw["promotion_evaluated"] is not False
    ):
        _require_wsteth_isolation_flags(raw, "root")
    if raw["schema"] != _WSTETH_TWO_HOP_COMPACT_SCHEMA:
        raise FastpathCallError(
            f"wsteth_two_hop compact FFI response schema must be "
            f"{_WSTETH_TWO_HOP_COMPACT_SCHEMA!r}, got {raw['schema']!r}"
        )
    if raw["eth_in_unit"] != eth_u:
        raise FastpathCallError(f"wsteth_two_hop FFI response root.eth_in_unit must be {eth_u!r}")
    if raw["wsteth_intermediate_unit"] != wst_u:
        raise FastpathCallError(
            f"wsteth_two_hop FFI response root.wsteth_intermediate_unit must be {wst_u!r}"
        )
    if raw["reth_out_unit"] != ret_u:
        raise FastpathCallError(f"wsteth_two_hop FFI response root.reth_out_unit must be {ret_u!r}")

    l1_pid = raw["leg1_pool_id"]
    l1_ven = raw["leg1_venue"]
    l1_fee = raw["leg1_fee_u64"]
    max_ticks = raw["max_ticks"]
    if _type(l1_pid) is not _str or not l1_pid:
        raise FastpathCallError("wsteth_two_hop FFI response root.leg1_pool_id must be str")
    if _type(l1_ven) is not _str or not l1_ven:
        raise FastpathCallError("wsteth_two_hop FFI response root.leg1_venue must be str")
    if _type(l1_fee) is not _int or l1_fee < 0:
        raise FastpathCallError("wsteth_two_hop FFI response root.leg1_fee_u64 must be uint")
    if _type(max_ticks) is not _int or max_ticks < 0:
        raise FastpathCallError("wsteth_two_hop FFI response root.max_ticks must be uint")

    l2_pids = raw["leg2_pool_ids"]
    l2_vens = raw["leg2_venues"]
    if _type(l2_pids) is not _list or _len(l2_pids) != 2:
        raise FastpathCallError("wsteth_two_hop FFI response root.leg2_pool_ids must be 2 strs")
    if _type(l2_vens) is not _list or _len(l2_vens) != 2:
        raise FastpathCallError("wsteth_two_hop FFI response root.leg2_venues must be 2 strs")
    p0_id, p1_id = l2_pids[0], l2_pids[1]
    p0_ven, p1_ven = l2_vens[0], l2_vens[1]
    if (
        _type(p0_id) is not _str
        or not p0_id
        or _type(p1_id) is not _str
        or not p1_id
        or _type(p0_ven) is not _str
        or not p0_ven
        or _type(p1_ven) is not _str
        or not p1_ven
    ):
        raise FastpathCallError("wsteth_two_hop FFI response root leg2 ids/venues must be strs")

    meta = raw["meta"]
    if _type(meta) is not _list or _len(meta) != 9:
        raise FastpathCallError("wsteth_two_hop FFI response root.meta must be a 9-element list")

    raw_rows = raw["rows"]
    if _type(raw_rows) is not _list:
        raise FastpathCallError("wsteth_two_hop FFI response root.rows must be a list")

    def _pu(val: object, name: str) -> int:
        if (
            type(val) is not str
            or not val.isascii()
            or not val.isdigit()
            or (_len(val) > 1 and val[0] == "0")
        ):
            raise FastpathCallError(f"invalid unsigned integer string for {name}: {val!r}")
        return _int(val, 10)

    def _ps(val: object, name: str) -> int:
        if type(val) is not str or not val:
            raise FastpathCallError(f"invalid signed integer string for {name}: {val!r}")
        if val[0] == "-":
            digits = val[1:]
            if not digits or digits[0] == "0" or not digits.isascii() or not digits.isdigit():
                raise FastpathCallError(f"invalid signed integer string for {name}: {val!r}")
        elif (_len(val) > 1 and val[0] == "0") or not val.isascii() or not val.isdigit():
            raise FastpathCallError(f"invalid signed integer string for {name}: {val!r}")
        return _int(val, 10)

    m0, m1, m2, m3, m4, m5, m6, m7, m8 = meta
    ex_rate = None if m0 is None else _pu(m0, "meta.exchange_rate_wad")
    if m1 is not None and (_type(m1) is not _int or m1 < 0):
        raise FastpathCallError("wsteth_two_hop FFI response meta.gas_used must be uint or null")
    gas_used: int | None = m1
    base_fee = None if m2 is None else _pu(m2, "meta.base_fee_wei")
    gas_cost = None if m3 is None else _pu(m3, "meta.gas_cost_wei")
    if m4 is not None and (_type(m4) is not _int or m4 < 0):
        raise FastpathCallError("wsteth_two_hop FFI response meta.atomic_gas_used must be uint")
    if m5 is not None and (_type(m5) is not _int or m5 < 0):
        raise FastpathCallError("wsteth_two_hop FFI response meta.competitor_gas_used must be uint")
    atm_gas: int | None = m4
    cmp_gas: int | None = m5
    atm_gc = None if m6 is None else _pu(m6, "meta.atomic_gas_cost_wei")
    cmp_gc = None if m7 is None else _pu(m7, "meta.competitor_gas_cost_wei")
    gas_sav = None if m8 is None else _ps(m8, "meta.gas_savings_wei")

    out_rows: list[dict[str, Any]] = []
    for row in raw_rows:
        if _type(row) is not _list or _len(row) != 8:
            raise FastpathCallError("wsteth_two_hop compact row must be an 8-element list")
        r_out_s, sel_slot, q_cnt, r_stat, pe0, pe1, eth_red_s, be_c = row
        reth_out = _pu(r_out_s, "row.reth_out_wei")
        if sel_slot is not None and (_type(sel_slot) is not _int or sel_slot not in (0, 1)):
            raise FastpathCallError(
                "wsteth_two_hop compact row.selected_slot must be 0, 1, or null"
            )
        if _type(q_cnt) is not _int or q_cnt < 0:
            raise FastpathCallError("wsteth_two_hop compact row.quoted_pool_count must be uint")
        if _type(r_stat) is not _str or not r_stat:
            raise FastpathCallError("wsteth_two_hop compact row.status must be non-empty str")
        eth_red = None if eth_red_s is None else _pu(eth_red_s, "row.eth_redeemed_wei")

        pool_quotes: dict[str, dict[str, Any]] = {}
        for pid, pven, pe in ((p0_id, p0_ven, pe0), (p1_id, p1_ven, pe1)):
            if _type(pe) is not _list:
                raise FastpathCallError("wsteth_two_hop compact pool entry must be a list")
            n_pe = _len(pe)
            if n_pe == 16:
                (
                    wst_s,
                    eth_s,
                    eff_s,
                    gs_s,
                    gs_b,
                    nbb_s,
                    gsh_b,
                    l1_tc,
                    l1_sg,
                    l1_ft,
                    l1_fs_s,
                    l2_sf,
                    l2_tc,
                    l2_sg,
                    l2_ft,
                    l2_fs_s,
                ) = pe
                wst_i = _pu(wst_s, "pq.wsteth_intermediate_wei")
                eth_i = _pu(eth_s, "pq.eth_in_wei")
                eff_w = _pu(eff_s, "pq.effective_eth_per_reth_wad")
                gs_w = None if gs_s is None else _ps(gs_s, "pq.gross_spread_wei")
                if gs_b is not None and _type(gs_b) is not _int:
                    raise FastpathCallError("pq.gross_spread_bps must be int or null")
                nbb_w = None if nbb_s is None else _ps(nbb_s, "pq.net_before_bribe_wei")
                if gsh_b is not None and (_type(gsh_b) is not _int or gsh_b < 0):
                    raise FastpathCallError("pq.gas_share_of_gross_bps must be uint or null")
                if (
                    _type(l1_tc) is not _int
                    or l1_tc < 0
                    or _type(l1_sg) is not _int
                    or l1_sg < 0
                    or (l1_ft is not None and _type(l1_ft) is not _int)
                    or (l2_sf is not None and (_type(l2_sf) is not _int or l2_sf < 0))
                    or _type(l2_tc) is not _int
                    or l2_tc < 0
                    or _type(l2_sg) is not _int
                    or l2_sg < 0
                    or (l2_ft is not None and _type(l2_ft) is not _int)
                ):
                    raise FastpathCallError("wsteth_two_hop compact quoted leg int check failed")
                l1_fs = None if l1_fs_s is None else _pu(l1_fs_s, "leg1.final_sqrt_price")
                l2_fs = None if l2_fs_s is None else _pu(l2_fs_s, "leg2.final_sqrt_price")
                pool_quotes[pid] = {
                    "eth_in_unit": eth_u,
                    "wsteth_intermediate_unit": wst_u,
                    "reth_out_unit": ret_u,
                    "leg1_pool_id": l1_pid,
                    "leg1_venue": l1_ven,
                    "leg2_pool_id": pid,
                    "leg2_venue": pven,
                    "reth_out_wei": reth_out,
                    "wsteth_intermediate_wei": wst_i,
                    "eth_in_wei": eth_i,
                    "effective_eth_per_reth_wad": eff_w,
                    "leg1_ticks_crossed": l1_tc,
                    "leg2_ticks_crossed": l2_tc,
                    "total_ticks_crossed": l1_tc + l2_tc,
                    "leg1": {
                        "pool_id": l1_pid,
                        "venue": l1_ven,
                        "protocol": "ekubo",
                        "input_unit": eth_u,
                        "output_unit": wst_u,
                        "wsteth_out_wei": wst_i,
                        "eth_in_wei": eth_i,
                        "fee_u64": l1_fee,
                        "ticks_crossed": l1_tc,
                        "segments_used": l1_sg,
                        "final_tick": l1_ft,
                        "final_sqrt_price": l1_fs,
                        "status": "quoted",
                        "counts_toward_direct_5bps_gate": False,
                        "execution_eligible": False,
                        "release_permitted": False,
                        "promotion_evaluated": False,
                    },
                    "leg2": {
                        "pool_id": pid,
                        "venue": pven,
                        "protocol": "univ4",
                        "input_unit": wst_u,
                        "output_unit": ret_u,
                        "reth_out_wei": reth_out,
                        "wsteth_in_wei": wst_i,
                        "swap_fee_pips": l2_sf,
                        "ticks_crossed": l2_tc,
                        "segments_used": l2_sg,
                        "final_tick": l2_ft,
                        "final_sqrt_price": l2_fs,
                        "status": "quoted",
                        "counts_toward_direct_5bps_gate": False,
                        "execution_eligible": False,
                        "release_permitted": False,
                        "promotion_evaluated": False,
                    },
                    "exchange_rate_wad": ex_rate,
                    "eth_redeemed_wei": eth_red,
                    "gross_spread_wei": gs_w,
                    "gross_spread_bps": gs_b,
                    "gas_used": gas_used,
                    "base_fee_wei": base_fee,
                    "gas_cost_wei": gas_cost,
                    "net_before_bribe_wei": nbb_w,
                    "gas_share_of_gross_bps": gsh_b,
                    "status": "quoted",
                    "failed_leg": None,
                    "counts_toward_direct_5bps_gate": False,
                    "execution_eligible": False,
                    "release_permitted": False,
                    "promotion_evaluated": False,
                }
            elif n_pe == 4:
                p_stat, f_leg, l2_sf, l2_stat = pe
                if (
                    _type(p_stat) is not _str
                    or not p_stat
                    or (
                        f_leg is not None and (_type(f_leg) is not _str or f_leg not in failed_legs)
                    )
                    or (l2_sf is not None and (_type(l2_sf) is not _int or l2_sf < 0))
                    or _type(l2_stat) is not _str
                    or not l2_stat
                ):
                    raise FastpathCallError("wsteth_two_hop compact leg2-failed entry invalid")
                pool_quotes[pid] = {
                    "eth_in_unit": eth_u,
                    "wsteth_intermediate_unit": wst_u,
                    "reth_out_unit": ret_u,
                    "leg1_pool_id": l1_pid,
                    "leg1_venue": l1_ven,
                    "leg2_pool_id": pid,
                    "leg2_venue": pven,
                    "reth_out_wei": reth_out,
                    "wsteth_intermediate_wei": None,
                    "eth_in_wei": None,
                    "effective_eth_per_reth_wad": None,
                    "leg1_ticks_crossed": 0,
                    "leg2_ticks_crossed": 0,
                    "total_ticks_crossed": 0,
                    "leg1": None,
                    "leg2": {
                        "pool_id": pid,
                        "venue": pven,
                        "protocol": "univ4",
                        "input_unit": wst_u,
                        "output_unit": ret_u,
                        "reth_out_wei": reth_out,
                        "wsteth_in_wei": None,
                        "swap_fee_pips": l2_sf,
                        "ticks_crossed": 0,
                        "segments_used": 0,
                        "final_tick": None,
                        "final_sqrt_price": None,
                        "status": l2_stat,
                        "counts_toward_direct_5bps_gate": False,
                        "execution_eligible": False,
                        "release_permitted": False,
                        "promotion_evaluated": False,
                    },
                    "exchange_rate_wad": ex_rate,
                    "eth_redeemed_wei": None,
                    "gross_spread_wei": None,
                    "gross_spread_bps": None,
                    "gas_used": gas_used,
                    "base_fee_wei": base_fee,
                    "gas_cost_wei": None,
                    "net_before_bribe_wei": None,
                    "gas_share_of_gross_bps": None,
                    "status": p_stat,
                    "failed_leg": f_leg,
                    "counts_toward_direct_5bps_gate": False,
                    "execution_eligible": False,
                    "release_permitted": False,
                    "promotion_evaluated": False,
                }
            elif n_pe == 2:
                p_stat, f_leg = pe
                if (
                    _type(p_stat) is not _str
                    or not p_stat
                    or (
                        f_leg is not None and (_type(f_leg) is not _str or f_leg not in failed_legs)
                    )
                ):
                    raise FastpathCallError("wsteth_two_hop compact placeholder entry invalid")
                pool_quotes[pid] = {
                    "eth_in_unit": eth_u,
                    "wsteth_intermediate_unit": wst_u,
                    "reth_out_unit": ret_u,
                    "leg1_pool_id": l1_pid,
                    "leg1_venue": l1_ven,
                    "leg2_pool_id": pid,
                    "leg2_venue": pven,
                    "reth_out_wei": reth_out,
                    "wsteth_intermediate_wei": None,
                    "eth_in_wei": None,
                    "effective_eth_per_reth_wad": None,
                    "leg1_ticks_crossed": 0,
                    "leg2_ticks_crossed": 0,
                    "total_ticks_crossed": 0,
                    "leg1": None,
                    "leg2": None,
                    "exchange_rate_wad": ex_rate,
                    "eth_redeemed_wei": None,
                    "gross_spread_wei": None,
                    "gross_spread_bps": None,
                    "gas_used": gas_used,
                    "base_fee_wei": base_fee,
                    "gas_cost_wei": None,
                    "net_before_bribe_wei": None,
                    "gas_share_of_gross_bps": None,
                    "status": p_stat,
                    "failed_leg": f_leg,
                    "counts_toward_direct_5bps_gate": False,
                    "execution_eligible": False,
                    "release_permitted": False,
                    "promotion_evaluated": False,
                }
            elif n_pe == 11:
                (
                    p_stat,
                    f_leg,
                    wst_s,
                    l2_sf,
                    l2_tc,
                    l2_sg,
                    l2_ft,
                    l2_fs_s,
                    l2_stat,
                    l1_stat,
                    l1_fee_opt,
                ) = pe
                if (
                    _type(p_stat) is not _str
                    or not p_stat
                    or (
                        f_leg is not None and (_type(f_leg) is not _str or f_leg not in failed_legs)
                    )
                    or (l2_sf is not None and (_type(l2_sf) is not _int or l2_sf < 0))
                    or _type(l2_tc) is not _int
                    or l2_tc < 0
                    or _type(l2_sg) is not _int
                    or l2_sg < 0
                    or (l2_ft is not None and _type(l2_ft) is not _int)
                    or _type(l2_stat) is not _str
                    or not l2_stat
                    or _type(l1_stat) is not _str
                    or not l1_stat
                    or (
                        l1_fee_opt is not None and (_type(l1_fee_opt) is not _int or l1_fee_opt < 0)
                    )
                ):
                    raise FastpathCallError("wsteth_two_hop compact leg1-failed entry invalid")
                wst_i = _pu(wst_s, "pq.wsteth_intermediate_wei")
                l2_fs = None if l2_fs_s is None else _pu(l2_fs_s, "leg2.final_sqrt_price")
                pool_quotes[pid] = {
                    "eth_in_unit": eth_u,
                    "wsteth_intermediate_unit": wst_u,
                    "reth_out_unit": ret_u,
                    "leg1_pool_id": l1_pid,
                    "leg1_venue": l1_ven,
                    "leg2_pool_id": pid,
                    "leg2_venue": pven,
                    "reth_out_wei": reth_out,
                    "wsteth_intermediate_wei": wst_i,
                    "eth_in_wei": None,
                    "effective_eth_per_reth_wad": None,
                    "leg1_ticks_crossed": 0,
                    "leg2_ticks_crossed": l2_tc,
                    "total_ticks_crossed": 0,
                    "leg1": {
                        "pool_id": l1_pid,
                        "venue": l1_ven,
                        "protocol": "ekubo",
                        "input_unit": eth_u,
                        "output_unit": wst_u,
                        "wsteth_out_wei": wst_i,
                        "eth_in_wei": None,
                        "fee_u64": l1_fee_opt,
                        "ticks_crossed": 0,
                        "segments_used": 0,
                        "final_tick": None,
                        "final_sqrt_price": None,
                        "status": l1_stat,
                        "counts_toward_direct_5bps_gate": False,
                        "execution_eligible": False,
                        "release_permitted": False,
                        "promotion_evaluated": False,
                    },
                    "leg2": {
                        "pool_id": pid,
                        "venue": pven,
                        "protocol": "univ4",
                        "input_unit": wst_u,
                        "output_unit": ret_u,
                        "reth_out_wei": reth_out,
                        "wsteth_in_wei": wst_i,
                        "swap_fee_pips": l2_sf,
                        "ticks_crossed": l2_tc,
                        "segments_used": l2_sg,
                        "final_tick": l2_ft,
                        "final_sqrt_price": l2_fs,
                        "status": l2_stat,
                        "counts_toward_direct_5bps_gate": False,
                        "execution_eligible": False,
                        "release_permitted": False,
                        "promotion_evaluated": False,
                    },
                    "exchange_rate_wad": ex_rate,
                    "eth_redeemed_wei": None,
                    "gross_spread_wei": None,
                    "gross_spread_bps": None,
                    "gas_used": gas_used,
                    "base_fee_wei": base_fee,
                    "gas_cost_wei": None,
                    "net_before_bribe_wei": None,
                    "gas_share_of_gross_bps": None,
                    "status": p_stat,
                    "failed_leg": f_leg,
                    "counts_toward_direct_5bps_gate": False,
                    "execution_eligible": False,
                    "release_permitted": False,
                    "promotion_evaluated": False,
                }
            else:
                raise FastpathCallError(
                    f"wsteth_two_hop compact pool entry has invalid length {n_pe}"
                )

        if sel_slot is None:
            sel_pid: str | None = None
            sel_ven: str | None = None
            sel_q: dict[str, Any] | None = None
            sel_eth: int | None = None
            sel_wst: int | None = None
        else:
            sel_pid = p0_id if sel_slot == 0 else p1_id
            sel_ven = p0_ven if sel_slot == 0 else p1_ven
            sel_q = pool_quotes[sel_pid]
            sel_eth = sel_q["eth_in_wei"]
            sel_wst = sel_q["wsteth_intermediate_wei"]
            if sel_eth is None or sel_wst is None:
                raise FastpathCallError(
                    "wsteth_two_hop compact selected_slot points to unquoted pool"
                )

        if be_c is None:
            be_out: dict[str, Any] | None = None
        else:
            if (
                _type(be_c) is not _list
                or _len(be_c) != 6
                or sel_q is None
                or sel_eth is None
                or sel_q["gross_spread_wei"] is None
                or base_fee is None
                or atm_gas is None
                or cmp_gas is None
                or atm_gc is None
                or cmp_gc is None
                or gas_sav is None
            ):
                raise FastpathCallError("wsteth_two_hop compact gas_breakeven invalid")
            a_net_s, c_net_s, a_be_bps, c_be_bps, a_prof, c_prof = be_c
            if (
                _type(a_be_bps) is not _int
                or a_be_bps < 0
                or _type(c_be_bps) is not _int
                or c_be_bps < 0
                or _type(a_prof) is not _bool
                or _type(c_prof) is not _bool
            ):
                raise FastpathCallError("wsteth_two_hop compact gas_breakeven field type invalid")
            be_out = {
                "eth_in_unit": eth_u,
                "reth_out_unit": ret_u,
                "reth_out_wei": reth_out,
                "eth_in_wei": sel_eth,
                "gross_spread_wei": sel_q["gross_spread_wei"],
                "base_fee_wei": base_fee,
                "atomic_gas_used": atm_gas,
                "competitor_gas_used": cmp_gas,
                "atomic_gas_cost_wei": atm_gc,
                "competitor_gas_cost_wei": cmp_gc,
                "gas_savings_wei": gas_sav,
                "atomic_net_before_bribe_wei": _ps(a_net_s, "be.atomic_net_before_bribe_wei"),
                "competitor_net_before_bribe_wei": _ps(
                    c_net_s, "be.competitor_net_before_bribe_wei"
                ),
                "atomic_breakeven_spread_bps": a_be_bps,
                "competitor_breakeven_spread_bps": c_be_bps,
                "atomic_profitable": a_prof,
                "competitor_profitable": c_prof,
                "counts_toward_direct_5bps_gate": False,
                "execution_eligible": False,
                "release_permitted": False,
                "promotion_evaluated": False,
            }

        out_rows.append(
            {
                "eth_in_unit": eth_u,
                "wsteth_intermediate_unit": wst_u,
                "reth_out_unit": ret_u,
                "reth_out_wei": reth_out,
                "selected_v4_pool_id": sel_pid,
                "selected_v4_venue": sel_ven,
                "eth_in_wei": sel_eth,
                "wsteth_intermediate_wei": sel_wst,
                "selected_quote": sel_q,
                "pool_quotes": pool_quotes,
                "gas_breakeven": be_out,
                "quoted_pool_count": q_cnt,
                "evaluated_pool_count": 2,
                "status": r_stat,
                "counts_toward_direct_5bps_gate": False,
                "execution_eligible": False,
                "release_permitted": False,
                "promotion_evaluated": False,
            }
        )

    return {
        "schema": _WSTETH_TWO_HOP_SCHEMA,
        "eth_in_unit": eth_u,
        "wsteth_intermediate_unit": wst_u,
        "reth_out_unit": ret_u,
        "leg1_pool_id": l1_pid,
        "leg2_pool_ids": [p0_id, p1_id],
        "max_ticks": max_ticks,
        "results": out_rows,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _decode_wsteth_two_hop_result(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode and strictly validate an `oasis_evaluate_wsteth_two_hop_json` result payload."""
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError("wsteth_two_hop FFI response must be a JSON object")
    _require_wsteth_exact_keys(raw, _WSTETH_TWO_HOP_RESPONSE_KEYS, "root")
    _require_wsteth_isolation_flags(raw, "root")
    if raw.get("schema") != _WSTETH_TWO_HOP_SCHEMA:
        raise FastpathCallError(
            f"wsteth_two_hop FFI response schema must be {_WSTETH_TWO_HOP_SCHEMA!r}, "
            f"got {raw.get('schema')!r}"
        )
    raw_results = raw.get("results")
    if type(raw_results) is not list:
        raise FastpathCallError("wsteth_two_hop FFI response results must be a list")
    return {
        "schema": _WSTETH_TWO_HOP_SCHEMA,
        "eth_in_unit": _require_wsteth_unit(raw, "eth_in_unit", _WSTETH_TWO_HOP_ETH_UNIT, "root"),
        "wsteth_intermediate_unit": _require_wsteth_unit(
            raw, "wsteth_intermediate_unit", _WSTETH_TWO_HOP_WSTETH_UNIT, "root"
        ),
        "reth_out_unit": _require_wsteth_unit(
            raw, "reth_out_unit", _WSTETH_TWO_HOP_RETH_UNIT, "root"
        ),
        "leg1_pool_id": _require_wsteth_nonempty_str(raw, "leg1_pool_id", "root"),
        "leg2_pool_ids": _parse_str_list(raw.get("leg2_pool_ids"), "leg2_pool_ids"),
        "max_ticks": _require_wsteth_int(raw, "max_ticks", "root", non_negative=True),
        "results": [
            _decode_wsteth_size_selection(entry, idx) for idx, entry in enumerate(raw_results)
        ],
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _sanitize_reth_arbiter_value(
    value: object, path: str, *, key_name: str | None = None
) -> object:
    """Validate strict non-float rETH arbiter inputs and stringify >u64/<i64 ints."""
    return _sanitize_strict(value, path, _RETH_ARBITER_BOOL_KEYS, key_name=key_name)


def _require_arbiter_exact_keys(
    raw: Mapping[str, Any], expected: frozenset[str], prefix: str
) -> None:
    if len(raw) != len(expected) or not expected.issuperset(raw):
        keys = frozenset(raw.keys())
        extra = sorted(keys - expected)
        missing = sorted(expected - keys)
        raise FastpathCallError(
            f"reth_arbiter FFI response {prefix} key mismatch: missing={missing!r} extra={extra!r}"
        )


def _require_arbiter_isolation_flags(raw: Mapping[str, Any], prefix: str) -> None:
    if (
        raw.get("execution_eligible") is False
        and raw.get("release_permitted") is False
        and raw.get("promotion_evaluated") is False
        and raw.get("counts_toward_direct_5bps_gate") is False
    ):
        return
    for flag in _RETH_ARBITER_ISOLATION_KEYS:
        if raw.get(flag) is not False:
            raise FastpathCallError(
                f"reth_arbiter FFI response {prefix} violated fail-closed {flag}"
            )


def _require_arbiter_str(raw: Mapping[str, Any], key: str, prefix: str) -> str:
    val = raw.get(key)
    if type(val) is not str or not val:
        raise FastpathCallError(
            f"reth_arbiter FFI response {prefix}.{key} must be a non-empty string"
        )
    return val


def _require_arbiter_opt_str(raw: Mapping[str, Any], key: str, prefix: str) -> str | None:
    val = raw.get(key)
    if val is None:
        return None
    if type(val) is not str or not val:
        raise FastpathCallError(
            f"reth_arbiter FFI response {prefix}.{key} must be a non-empty string or null"
        )
    return val


def _require_arbiter_int(raw: Mapping[str, Any], key: str, prefix: str, *, low: int = 0) -> int:
    val = raw.get(key)
    if type(val) is not int or val < low:
        raise FastpathCallError(
            f"reth_arbiter FFI response {prefix}.{key} must be a strict int >= {low}"
        )
    return val


def _require_arbiter_bool(raw: Mapping[str, Any], key: str, prefix: str) -> bool:
    val = raw.get(key)
    if type(val) is not bool:
        raise FastpathCallError(f"reth_arbiter FFI response {prefix}.{key} must be a strict bool")
    return val


def _decode_arbiter_rational(raw: object, prefix: str) -> dict[str, int]:
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"reth_arbiter FFI response {prefix} must be a JSON object")
    _require_arbiter_exact_keys(raw, _RETH_ARBITER_RATIONAL_KEYS, prefix)
    num = _parse_canonical_dec_str(raw.get("numerator"), f"{prefix}.numerator")
    den = _parse_canonical_dec_str(
        raw.get("denominator"), f"{prefix}.denominator", non_negative=True
    )
    if den <= 0:
        raise FastpathCallError(f"reth_arbiter FFI response {prefix}.denominator must be > 0")
    return {"numerator": num, "denominator": den}


def _decode_arbiter_candidate(raw: object, prefix: str) -> dict[str, Any]:
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"reth_arbiter FFI response {prefix} must be a JSON object")
    _require_arbiter_exact_keys(raw, _RETH_ARBITER_CANDIDATE_KEYS, prefix)
    family = _require_arbiter_str(raw, "route_family", prefix)
    if family not in _RETH_ARBITER_ROUTE_FAMILIES:
        raise FastpathCallError(
            f"reth_arbiter FFI response {prefix}.route_family invalid: {family!r}"
        )
    tier = _require_arbiter_str(raw, "path_tier", prefix)
    if tier not in _RETH_ARBITER_PATH_TIERS:
        raise FastpathCallError(f"reth_arbiter FFI response {prefix}.path_tier invalid: {tier!r}")
    return {
        "route_id": _require_arbiter_str(raw, "route_id", prefix),
        "route_family": family,
        "path_tier": tier,
        "venue": _require_arbiter_str(raw, "venue", prefix),
        "pool_ids": _parse_str_list(raw.get("pool_ids"), f"{prefix}.pool_ids"),
        "reth_burn_wei": _parse_canonical_dec_str(
            raw.get("reth_burn_wei"), f"{prefix}.reth_burn_wei", non_negative=True
        ),
        "eth_in_wei": _parse_canonical_dec_str(
            raw.get("eth_in_wei"), f"{prefix}.eth_in_wei", non_negative=True
        ),
        "gas_used": _require_arbiter_int(raw, "gas_used", prefix, low=1),
        "bribe_wei": _parse_canonical_dec_str(
            raw.get("bribe_wei"), f"{prefix}.bribe_wei", non_negative=True
        ),
        "extra_cost_wei": _parse_canonical_dec_str(
            raw.get("extra_cost_wei"), f"{prefix}.extra_cost_wei", non_negative=True
        ),
        "opportunity_cost_wei": _parse_canonical_dec_str(
            raw.get("opportunity_cost_wei"), f"{prefix}.opportunity_cost_wei", non_negative=True
        ),
        "win_prob_bps": _require_arbiter_int(raw, "win_prob_bps", prefix),
        "revert_prob_bps": _require_arbiter_int(raw, "revert_prob_bps", prefix),
        "revert_gas_used": _require_arbiter_int(raw, "revert_gas_used", prefix),
        "effective_revert_gas_used": _require_arbiter_int(raw, "effective_revert_gas_used", prefix),
        "requires_inventory_reth_wei": _parse_canonical_dec_str(
            raw.get("requires_inventory_reth_wei"),
            f"{prefix}.requires_inventory_reth_wei",
            non_negative=True,
        ),
    }


def _decode_arbiter_evaluated(raw: object, prefix: str) -> dict[str, Any]:
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"reth_arbiter FFI response {prefix} must be a JSON object")
    _require_arbiter_exact_keys(raw, _RETH_ARBITER_EVALUATED_KEYS, prefix)
    family = _require_arbiter_str(raw, "route_family", prefix)
    if family not in _RETH_ARBITER_ROUTE_FAMILIES:
        raise FastpathCallError(
            f"reth_arbiter FFI response {prefix}.route_family invalid: {family!r}"
        )
    tier = _require_arbiter_str(raw, "path_tier", prefix)
    if tier not in _RETH_ARBITER_PATH_TIERS:
        raise FastpathCallError(f"reth_arbiter FFI response {prefix}.path_tier invalid: {tier!r}")
    return {
        "route_id": _require_arbiter_str(raw, "route_id", prefix),
        "route_family": family,
        "path_tier": tier,
        "venue": _require_arbiter_str(raw, "venue", prefix),
        "pool_ids": _parse_str_list(raw.get("pool_ids"), f"{prefix}.pool_ids"),
        "candidate": _decode_arbiter_candidate(raw.get("candidate"), f"{prefix}.candidate"),
        "eth_redeemed_wei": _parse_canonical_dec_str(
            raw.get("eth_redeemed_wei"), f"{prefix}.eth_redeemed_wei", non_negative=True
        ),
        "gross_spread_wei": _parse_canonical_dec_str(
            raw.get("gross_spread_wei"), f"{prefix}.gross_spread_wei"
        ),
        "gas_cost_wei": _parse_canonical_dec_str(
            raw.get("gas_cost_wei"), f"{prefix}.gas_cost_wei", non_negative=True
        ),
        "net_before_bribe_wei": _parse_canonical_dec_str(
            raw.get("net_before_bribe_wei"), f"{prefix}.net_before_bribe_wei"
        ),
        "net_after_bribe_wei": _parse_canonical_dec_str(
            raw.get("net_after_bribe_wei"), f"{prefix}.net_after_bribe_wei"
        ),
        "raw_max_bid_capacity_wei": _parse_canonical_dec_str(
            raw.get("raw_max_bid_capacity_wei"),
            f"{prefix}.raw_max_bid_capacity_wei",
            non_negative=True,
        ),
        "policy_max_bribe_wei": _parse_canonical_dec_str(
            raw.get("policy_max_bribe_wei"), f"{prefix}.policy_max_bribe_wei", non_negative=True
        ),
        "max_bid_capacity_wei": _parse_canonical_dec_str(
            raw.get("max_bid_capacity_wei"), f"{prefix}.max_bid_capacity_wei", non_negative=True
        ),
        "bribe_within_policy_cap": _require_arbiter_bool(raw, "bribe_within_policy_cap", prefix),
        "effective_revert_gas_used": _require_arbiter_int(raw, "effective_revert_gas_used", prefix),
        "revert_gas_cost_wei": _parse_canonical_dec_str(
            raw.get("revert_gas_cost_wei"), f"{prefix}.revert_gas_cost_wei", non_negative=True
        ),
        "ev_exact": _decode_arbiter_rational(raw.get("ev_exact"), f"{prefix}.ev_exact"),
        "ev_floor_wei": _parse_canonical_dec_str(raw.get("ev_floor_wei"), f"{prefix}.ev_floor_wei"),
        "inventory_ok": _require_arbiter_bool(raw, "inventory_ok", prefix),
        "eligible": _require_arbiter_bool(raw, "eligible", prefix),
        "rejection_reason": _require_arbiter_opt_str(raw, "rejection_reason", prefix),
    }


def _decode_arbiter_crossover(raw: object, prefix: str) -> dict[str, Any]:
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"reth_arbiter FFI response {prefix} must be a JSON object")
    _require_arbiter_exact_keys(raw, _RETH_ARBITER_CROSSOVER_KEYS, prefix)
    dom = _require_arbiter_str(raw, "dominance", prefix)
    if dom not in _RETH_ARBITER_DOMINANCES:
        raise FastpathCallError(f"reth_arbiter FFI response {prefix}.dominance invalid: {dom!r}")
    raw_c_wei = raw.get("crossover_base_fee_wei")
    raw_c_exact = raw.get("crossover_exact_wei")
    return {
        "crossover_base_fee_wei": (
            None
            if raw_c_wei is None
            else _parse_canonical_dec_str(
                raw_c_wei, f"{prefix}.crossover_base_fee_wei", non_negative=True
            )
        ),
        "crossover_exact_wei": (
            None
            if raw_c_exact is None
            else _decode_arbiter_rational(raw_c_exact, f"{prefix}.crossover_exact_wei")
        ),
        "lower_gas_route_id": _require_arbiter_str(raw, "lower_gas_route_id", prefix),
        "higher_gas_route_id": _require_arbiter_str(raw, "higher_gas_route_id", prefix),
        "dominance": dom,
        "delta_gas": _parse_canonical_dec_str(raw.get("delta_gas"), f"{prefix}.delta_gas"),
        "delta_non_gas_cost_wei": _parse_canonical_dec_str(
            raw.get("delta_non_gas_cost_wei"), f"{prefix}.delta_non_gas_cost_wei"
        ),
    }


def _decode_arbiter_decision(raw: object, prefix: str) -> dict[str, Any]:
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"reth_arbiter FFI response {prefix} must be a JSON object")
    _require_arbiter_exact_keys(raw, _RETH_ARBITER_DECISION_KEYS, prefix)
    _require_arbiter_isolation_flags(raw, prefix)
    if raw.get("schema") != _RETH_ARBITER_DECISION_SCHEMA:
        raise FastpathCallError(
            f"reth_arbiter FFI response {prefix}.schema must be "
            f"{_RETH_ARBITER_DECISION_SCHEMA!r}, got {raw.get('schema')!r}"
        )
    sel_fam = _require_arbiter_opt_str(raw, "selected_route_family", prefix)
    if sel_fam is not None and sel_fam not in _RETH_ARBITER_ROUTE_FAMILIES:
        raise FastpathCallError(
            f"reth_arbiter FFI response {prefix}.selected_route_family invalid: {sel_fam!r}"
        )
    raw_ranked = raw.get("ranked_eligible")
    if type(raw_ranked) is not list:
        raise FastpathCallError(f"reth_arbiter FFI response {prefix}.ranked_eligible must be list")
    raw_rejected = raw.get("rejected")
    if type(raw_rejected) is not list:
        raise FastpathCallError(f"reth_arbiter FFI response {prefix}.rejected must be list")
    ranked = [
        _decode_arbiter_evaluated(item, f"{prefix}.ranked_eligible[{idx}]")
        for idx, item in enumerate(raw_ranked)
    ]
    rejected = [
        _decode_arbiter_evaluated(item, f"{prefix}.rejected[{idx}]")
        for idx, item in enumerate(raw_rejected)
    ]
    raw_sel = raw.get("selected")
    selected = None if raw_sel is None else _decode_arbiter_evaluated(raw_sel, f"{prefix}.selected")
    raw_xover = raw.get("runner_up_crossover")
    xover = (
        None
        if raw_xover is None
        else _decode_arbiter_crossover(raw_xover, f"{prefix}.runner_up_crossover")
    )
    return {
        "schema": _RETH_ARBITER_DECISION_SCHEMA,
        "block_number": _require_arbiter_int(raw, "block_number", prefix),
        "block_hash": _require_arbiter_str(raw, "block_hash", prefix),
        "collateral_epoch_id": _require_arbiter_str(raw, "collateral_epoch_id", prefix),
        "reth_burn_wei": _parse_canonical_dec_str(
            raw.get("reth_burn_wei"), f"{prefix}.reth_burn_wei", non_negative=True
        ),
        "exchange_rate_wad": _parse_canonical_dec_str(
            raw.get("exchange_rate_wad"), f"{prefix}.exchange_rate_wad", non_negative=True
        ),
        "base_fee_wei": _parse_canonical_dec_str(
            raw.get("base_fee_wei"), f"{prefix}.base_fee_wei", non_negative=True
        ),
        "inventory_reth_wei": _parse_canonical_dec_str(
            raw.get("inventory_reth_wei"), f"{prefix}.inventory_reth_wei", non_negative=True
        ),
        "min_net_profit_wei": _parse_canonical_dec_str(
            raw.get("min_net_profit_wei"), f"{prefix}.min_net_profit_wei", non_negative=True
        ),
        "max_bribe_share_bps": _require_arbiter_int(raw, "max_bribe_share_bps", prefix),
        "eth_redeemed_wei": _parse_canonical_dec_str(
            raw.get("eth_redeemed_wei"), f"{prefix}.eth_redeemed_wei", non_negative=True
        ),
        "has_eligible_route": _require_arbiter_bool(raw, "has_eligible_route", prefix),
        "selected_route_id": _require_arbiter_opt_str(raw, "selected_route_id", prefix),
        "selected_route_family": sel_fam,
        "selected": selected,
        "ranked_eligible": ranked,
        "rejected": rejected,
        "runner_up_crossover": xover,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
        "decision_sha256": _require_arbiter_str(raw, "decision_sha256", prefix),
    }


def _decode_arbiter_reservation(raw: object, prefix: str) -> dict[str, Any]:
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"reth_arbiter FFI response {prefix} must be a JSON object")
    _require_arbiter_exact_keys(raw, _RETH_ARBITER_RESERVATION_KEYS, prefix)
    family = _require_arbiter_str(raw, "route_family", prefix)
    if family not in _RETH_ARBITER_ROUTE_FAMILIES:
        raise FastpathCallError(
            f"reth_arbiter FFI response {prefix}.route_family invalid: {family!r}"
        )
    tier = _require_arbiter_str(raw, "path_tier", prefix)
    if tier not in _RETH_ARBITER_PATH_TIERS:
        raise FastpathCallError(f"reth_arbiter FFI response {prefix}.path_tier invalid: {tier!r}")
    return {
        "block_number": _require_arbiter_int(raw, "block_number", prefix),
        "collateral_epoch_id": _require_arbiter_str(raw, "collateral_epoch_id", prefix),
        "route_id": _require_arbiter_str(raw, "route_id", prefix),
        "route_family": family,
        "path_tier": tier,
        "pool_ids": _parse_str_list(raw.get("pool_ids"), f"{prefix}.pool_ids"),
        "ev_exact": _decode_arbiter_rational(raw.get("ev_exact"), f"{prefix}.ev_exact"),
        "ev_floor_wei": _parse_canonical_dec_str(raw.get("ev_floor_wei"), f"{prefix}.ev_floor_wei"),
        "decision_sha256": _require_arbiter_str(raw, "decision_sha256", prefix),
        "submitted_locked": _require_arbiter_bool(raw, "submitted_locked", prefix),
    }


def _decode_arbiter_admission(raw: object, prefix: str) -> dict[str, Any]:
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"reth_arbiter FFI response {prefix} must be a JSON object")
    _require_arbiter_exact_keys(raw, _RETH_ARBITER_ADMISSION_KEYS, prefix)
    _require_arbiter_isolation_flags(raw, prefix)
    action = _require_arbiter_str(raw, "action", prefix)
    if action not in _RETH_ARBITER_ADMISSION_ACTIONS:
        raise FastpathCallError(f"reth_arbiter FFI response {prefix}.action invalid: {action!r}")
    return {
        "admitted": _require_arbiter_bool(raw, "admitted", prefix),
        "action": action,
        "reason": _require_arbiter_opt_str(raw, "reason", prefix),
        "block_number": _require_arbiter_int(raw, "block_number", prefix),
        "collateral_epoch_id": _require_arbiter_str(raw, "collateral_epoch_id", prefix),
        "route_id": _require_arbiter_opt_str(raw, "route_id", prefix),
        "replaced_route_id": _require_arbiter_opt_str(raw, "replaced_route_id", prefix),
        "incumbent_route_id": _require_arbiter_opt_str(raw, "incumbent_route_id", prefix),
        "conflicting_pool_ids": _parse_str_list(
            raw.get("conflicting_pool_ids"), f"{prefix}.conflicting_pool_ids"
        ),
        "submitted_locked": _require_arbiter_bool(raw, "submitted_locked", prefix),
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _decode_arbiter_summary(raw: object, prefix: str) -> dict[str, Any]:
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"reth_arbiter FFI response {prefix} must be a JSON object")
    _require_arbiter_exact_keys(raw, _RETH_ARBITER_SUMMARY_KEYS, prefix)
    _require_arbiter_isolation_flags(raw, prefix)
    raw_rej = raw.get("rejected_counts")
    if type(raw_rej) is not dict and not isinstance(raw_rej, Mapping):
        raise FastpathCallError(
            f"reth_arbiter FFI response {prefix}.rejected_counts must be a JSON object"
        )
    rej_counts: dict[str, int] = {}
    for k, v in raw_rej.items():
        if type(k) is not str or not k:
            raise FastpathCallError(
                f"reth_arbiter FFI response {prefix}.rejected_counts keys must be non-empty strs"
            )
        if type(v) is not int or v < 0:
            raise FastpathCallError(
                f"reth_arbiter FFI response {prefix}.rejected_counts[{k!r}] must be uint"
            )
        rej_counts[k] = v
    admitted_collisions = _require_arbiter_int(raw, "self_bid_collisions_admitted", prefix)
    if admitted_collisions != 0:
        raise FastpathCallError(
            f"reth_arbiter FFI response {prefix}.self_bid_collisions_admitted must be 0"
        )
    return {
        "admitted_count": _require_arbiter_int(raw, "admitted_count", prefix),
        "replaced_count": _require_arbiter_int(raw, "replaced_count", prefix),
        "locked_count": _require_arbiter_int(raw, "locked_count", prefix),
        "released_count": _require_arbiter_int(raw, "released_count", prefix),
        "active_reservations": _require_arbiter_int(raw, "active_reservations", prefix),
        "active_pool_locks": _require_arbiter_int(raw, "active_pool_locks", prefix),
        "rejected_counts": rej_counts,
        "self_bid_collisions_prevented": _require_arbiter_int(
            raw, "self_bid_collisions_prevented", prefix
        ),
        "self_bid_collisions_admitted": 0,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _decode_arbiter_bidir_scenario(raw: object, prefix: str) -> dict[str, Any]:
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"reth_arbiter FFI response {prefix} must be a JSON object")
    _require_arbiter_exact_keys(raw, _RETH_ARBITER_BIDIR_SCENARIO_KEYS, prefix)
    raw_first = raw.get("first_admission")
    raw_chall = raw.get("challenger_admission")
    return {
        "applicable": _require_arbiter_bool(raw, "applicable", prefix),
        "first_admission": (
            None
            if raw_first is None
            else _decode_arbiter_admission(raw_first, f"{prefix}.first_admission")
        ),
        "challenger_admission": (
            None
            if raw_chall is None
            else _decode_arbiter_admission(raw_chall, f"{prefix}.challenger_admission")
        ),
        "summary": _decode_arbiter_summary(raw.get("summary"), f"{prefix}.summary"),
    }


def _decode_arbiter_audit(raw: object, prefix: str) -> dict[str, Any]:
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"reth_arbiter FFI response {prefix} must be a JSON object")
    _require_arbiter_exact_keys(raw, _RETH_ARBITER_AUDIT_KEYS, prefix)
    _require_arbiter_isolation_flags(raw, prefix)

    raw_bidir = raw.get("bidirectional")
    bidirectional: dict[str, Any] | None
    if raw_bidir is None:
        bidirectional = None
    else:
        bp = f"{prefix}.bidirectional"
        if type(raw_bidir) is not dict and not isinstance(raw_bidir, Mapping):
            raise FastpathCallError(f"reth_arbiter FFI response {bp} must be a JSON object")
        _require_arbiter_exact_keys(raw_bidir, _RETH_ARBITER_BIDIR_AUDIT_KEYS, bp)
        _require_arbiter_isolation_flags(raw_bidir, bp)
        bidirectional = {
            "min_replacement_gain_wei": _parse_canonical_dec_str(
                raw_bidir.get("min_replacement_gain_wei"),
                f"{bp}.min_replacement_gain_wei",
                non_negative=True,
            ),
            "fast_route_id": _require_arbiter_opt_str(raw_bidir, "fast_route_id", bp),
            "slow_route_id": _require_arbiter_opt_str(raw_bidir, "slow_route_id", bp),
            "fast_first_unlocked": _decode_arbiter_bidir_scenario(
                raw_bidir.get("fast_first_unlocked"), f"{bp}.fast_first_unlocked"
            ),
            "slow_first_unlocked": _decode_arbiter_bidir_scenario(
                raw_bidir.get("slow_first_unlocked"), f"{bp}.slow_first_unlocked"
            ),
            "fast_first_locked": _decode_arbiter_bidir_scenario(
                raw_bidir.get("fast_first_locked"), f"{bp}.fast_first_locked"
            ),
            "slow_first_locked": _decode_arbiter_bidir_scenario(
                raw_bidir.get("slow_first_locked"), f"{bp}.slow_first_locked"
            ),
            "all_locked_self_bids_blocked": _require_arbiter_bool(
                raw_bidir, "all_locked_self_bids_blocked", bp
            ),
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        }

    raw_replay = raw.get("events_replay")
    events_replay: dict[str, Any] | None
    if raw_replay is None:
        events_replay = None
    else:
        rp = f"{prefix}.events_replay"
        if type(raw_replay) is not dict and not isinstance(raw_replay, Mapping):
            raise FastpathCallError(f"reth_arbiter FFI response {rp} must be a JSON object")
        _require_arbiter_exact_keys(raw_replay, _RETH_ARBITER_REPLAY_KEYS, rp)
        _require_arbiter_isolation_flags(raw_replay, rp)
        raw_steps = raw_replay.get("steps")
        if type(raw_steps) is not list:
            raise FastpathCallError(f"reth_arbiter FFI response {rp}.steps must be list")
        steps: list[dict[str, Any]] = []
        for idx, step in enumerate(raw_steps):
            sp = f"{rp}.steps[{idx}]"
            if type(step) is not dict and not isinstance(step, Mapping):
                raise FastpathCallError(f"reth_arbiter FFI response {sp} must be a JSON object")
            _require_arbiter_exact_keys(step, _RETH_ARBITER_REPLAY_STEP_KEYS, sp)
            op = _require_arbiter_str(step, "op", sp)
            if op not in _RETH_ARBITER_REPLAY_OPS:
                raise FastpathCallError(f"reth_arbiter FFI response {sp}.op invalid: {op!r}")
            raw_adm = step.get("admission")
            raw_res = step.get("reservation")
            steps.append(
                {
                    "op": op,
                    "admission": (
                        None
                        if raw_adm is None
                        else _decode_arbiter_admission(raw_adm, f"{sp}.admission")
                    ),
                    "reservation": (
                        None
                        if raw_res is None
                        else _decode_arbiter_reservation(raw_res, f"{sp}.reservation")
                    ),
                }
            )
        raw_active = raw_replay.get("active_reservations")
        if type(raw_active) is not list:
            raise FastpathCallError(
                f"reth_arbiter FFI response {rp}.active_reservations must be list"
            )
        events_replay = {
            "steps": steps,
            "active_reservations": [
                _decode_arbiter_reservation(item, f"{rp}.active_reservations[{idx}]")
                for idx, item in enumerate(raw_active)
            ],
            "summary": _decode_arbiter_summary(raw_replay.get("summary"), f"{rp}.summary"),
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        }

    return {
        "bidirectional": bidirectional,
        "events_replay": events_replay,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _decode_reth_arbiter_result(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode and strictly validate an `oasis_arbitrate_reth_burn_json` result payload."""
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError("reth_arbiter FFI response must be a JSON object")
    _require_arbiter_exact_keys(raw, _RETH_ARBITER_ROOT_KEYS, "root")
    _require_arbiter_isolation_flags(raw, "root")
    if raw.get("schema") != _RETH_ARBITER_SCHEMA:
        raise FastpathCallError(
            f"reth_arbiter FFI response schema must be {_RETH_ARBITER_SCHEMA!r}, "
            f"got {raw.get('schema')!r}"
        )

    raw_stress = raw.get("stress_decisions")
    if type(raw_stress) is not list:
        raise FastpathCallError("reth_arbiter FFI response stress_decisions must be a list")

    raw_fam_x = raw.get("family_crossovers")
    if type(raw_fam_x) is not dict and not isinstance(raw_fam_x, Mapping):
        raise FastpathCallError("reth_arbiter FFI response family_crossovers must be a JSON object")
    family_crossovers: dict[str, dict[str, Any]] = {}
    for pair_key, xval in raw_fam_x.items():
        if type(pair_key) is not str or not pair_key:
            raise FastpathCallError(
                "reth_arbiter FFI response family_crossovers keys must be non-empty strings"
            )
        family_crossovers[pair_key] = _decode_arbiter_crossover(
            xval, f"family_crossovers[{pair_key}]"
        )

    raw_pair_x = raw.get("pair_crossovers")
    if type(raw_pair_x) is not list:
        raise FastpathCallError("reth_arbiter FFI response pair_crossovers must be a list")
    pair_crossovers: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_pair_x):
        pp = f"pair_crossovers[{idx}]"
        if type(entry) is not dict and not isinstance(entry, Mapping):
            raise FastpathCallError(f"reth_arbiter FFI response {pp} must be a JSON object")
        _require_arbiter_exact_keys(entry, _RETH_ARBITER_PAIR_CROSSOVER_KEYS, pp)
        pair_crossovers.append(
            {
                "route_id_a": _require_arbiter_str(entry, "route_id_a", pp),
                "route_id_b": _require_arbiter_str(entry, "route_id_b", pp),
                "crossover": _decode_arbiter_crossover(entry.get("crossover"), f"{pp}.crossover"),
            }
        )

    raw_audit = raw.get("anti_self_bid_audit")
    return {
        "schema": _RETH_ARBITER_SCHEMA,
        "decision": _decode_arbiter_decision(raw.get("decision"), "decision"),
        "stress_decisions": [
            _decode_arbiter_decision(item, f"stress_decisions[{idx}]")
            for idx, item in enumerate(raw_stress)
        ],
        "family_crossovers": family_crossovers,
        "pair_crossovers": pair_crossovers,
        "anti_self_bid_audit": (
            None if raw_audit is None else _decode_arbiter_audit(raw_audit, "anti_self_bid_audit")
        ),
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _decode_reth_arbiter_result_inplace(root: dict[str, Any]) -> dict[str, Any] | None:
    """Fast zero-allocation fail-closed in-place validator for freshly parsed arbiter FFI JSON.

    Enforces exact key counts + every required key, strict `False` isolation flags, exact enums,
    and canonical base-10 integer strings. Returns `None` on any anomaly so the caller falls back
    to `_decode_reth_arbiter_result` on clean bytes for full path-attributed diagnostics.
    """
    _type = type
    _int = int
    _len = len
    _str = str
    _dict = dict
    _list = list
    _bool = bool
    families = _RETH_ARBITER_ROUTE_FAMILIES
    tiers = _RETH_ARBITER_PATH_TIERS
    dominances = _RETH_ARBITER_DOMINANCES

    u_cache: dict[str, int] = {"0": 0, "1": 1}
    s_cache: dict[str, int] = {"0": 0, "1": 1}
    u_get = u_cache.get
    s_get = s_cache.get

    def _pu(val: object) -> int | None:
        if type(val) is not str:
            return None
        cached = u_get(val)
        if cached is not None:
            return cached
        if not val.isascii() or not val.isdigit() or (_len(val) > 1 and val[0] == "0"):
            return None
        parsed = _int(val, 10)
        u_cache[val] = parsed
        return parsed

    def _ps(val: object) -> int | None:
        if type(val) is not str or not val:
            return None
        cached = s_get(val)
        if cached is not None:
            return cached
        if val[0] == "-":
            digits = val[1:]
            if not digits or digits[0] == "0" or not digits.isascii() or not digits.isdigit():
                return None
        elif (_len(val) > 1 and val[0] == "0") or not val.isascii() or not val.isdigit():
            return None
        parsed = _int(val, 10)
        s_cache[val] = parsed
        return parsed

    def _rat(r: Any) -> bool:
        if _type(r) is not _dict or _len(r) != 2:
            return False
        n = _ps(r["numerator"])
        d = _pu(r["denominator"])
        if n is None or d is None or d <= 0:
            return False
        r["numerator"] = n
        r["denominator"] = d
        return True

    def _xover(x: Any) -> bool:
        if _type(x) is not _dict or _len(x) != 7:
            return False
        dom = x["dominance"]
        lo = x["lower_gas_route_id"]
        hi = x["higher_gas_route_id"]
        if (
            _type(dom) is not _str
            or dom not in dominances
            or _type(lo) is not _str
            or not lo
            or _type(hi) is not _str
            or not hi
        ):
            return False
        cw = x["crossover_base_fee_wei"]
        if cw is not None:
            n = _pu(cw)
            if n is None:
                return False
            x["crossover_base_fee_wei"] = n
        ce = x["crossover_exact_wei"]
        if ce is not None and not _rat(ce):
            return False
        dg = _ps(x["delta_gas"])
        dc = _ps(x["delta_non_gas_cost_wei"])
        if dg is None or dc is None:
            return False
        x["delta_gas"] = dg
        x["delta_non_gas_cost_wei"] = dc
        return True

    def _cand(c: Any) -> bool:
        if _type(c) is not _dict or _len(c) != 16:
            return False
        rid = c["route_id"]
        fam = c["route_family"]
        tier = c["path_tier"]
        ven = c["venue"]
        pids = c["pool_ids"]
        if (
            _type(rid) is not _str
            or not rid
            or _type(fam) is not _str
            or fam not in families
            or _type(tier) is not _str
            or tier not in tiers
            or _type(ven) is not _str
            or not ven
            or _type(pids) is not _list
        ):
            return False
        for p in pids:
            if _type(p) is not _str:
                return False
        g = c["gas_used"]
        wp = c["win_prob_bps"]
        rp = c["revert_prob_bps"]
        rg = c["revert_gas_used"]
        erg = c["effective_revert_gas_used"]
        if (
            _type(g) is not _int
            or g < 1
            or _type(wp) is not _int
            or wp < 0
            or _type(rp) is not _int
            or rp < 0
            or _type(rg) is not _int
            or rg < 0
            or _type(erg) is not _int
            or erg < 0
        ):
            return False
        for k in (
            "reth_burn_wei",
            "eth_in_wei",
            "bribe_wei",
            "extra_cost_wei",
            "opportunity_cost_wei",
            "requires_inventory_reth_wei",
        ):
            n = _pu(c[k])
            if n is None:
                return False
            c[k] = n
        return True

    def _eval(e: Any) -> bool:
        if _type(e) is not _dict or _len(e) != 22:
            return False
        rid = e["route_id"]
        fam = e["route_family"]
        tier = e["path_tier"]
        ven = e["venue"]
        pids = e["pool_ids"]
        rej = e["rejection_reason"]
        if (
            _type(rid) is not _str
            or not rid
            or _type(fam) is not _str
            or fam not in families
            or _type(tier) is not _str
            or tier not in tiers
            or _type(ven) is not _str
            or not ven
            or _type(pids) is not _list
            or (rej is not None and (_type(rej) is not _str or not rej))
            or _type(e["bribe_within_policy_cap"]) is not _bool
            or _type(e["inventory_ok"]) is not _bool
            or _type(e["eligible"]) is not _bool
            or _type(e["effective_revert_gas_used"]) is not _int
            or e["effective_revert_gas_used"] < 0
        ):
            return False
        for p in pids:
            if _type(p) is not _str:
                return False
        if not _cand(e["candidate"]) or not _rat(e["ev_exact"]):
            return False
        for k in (
            "eth_redeemed_wei",
            "gas_cost_wei",
            "raw_max_bid_capacity_wei",
            "policy_max_bribe_wei",
            "max_bid_capacity_wei",
            "revert_gas_cost_wei",
        ):
            n = _pu(e[k])
            if n is None:
                return False
            e[k] = n
        for k in (
            "gross_spread_wei",
            "net_before_bribe_wei",
            "net_after_bribe_wei",
            "ev_floor_wei",
        ):
            n = _ps(e[k])
            if n is None:
                return False
            e[k] = n
        return True

    def _dec(d: Any) -> bool:
        if (
            _type(d) is not _dict
            or _len(d) != 23
            or d["schema"] != _RETH_ARBITER_DECISION_SCHEMA
            or d["execution_eligible"] is not False
            or d["release_permitted"] is not False
            or d["promotion_evaluated"] is not False
            or d["counts_toward_direct_5bps_gate"] is not False
        ):
            return False
        bn = d["block_number"]
        bh = d["block_hash"]
        ep = d["collateral_epoch_id"]
        mb = d["max_bribe_share_bps"]
        sh = d["decision_sha256"]
        if (
            _type(bn) is not _int
            or bn < 0
            or _type(bh) is not _str
            or not bh
            or _type(ep) is not _str
            or not ep
            or _type(mb) is not _int
            or mb < 0
            or _type(sh) is not _str
            or not sh
            or _type(d["has_eligible_route"]) is not _bool
        ):
            return False
        srid = d["selected_route_id"]
        sfam = d["selected_route_family"]
        if (srid is not None and (_type(srid) is not _str or not srid)) or (
            sfam is not None and (_type(sfam) is not _str or sfam not in families)
        ):
            return False
        for k in (
            "reth_burn_wei",
            "exchange_rate_wad",
            "base_fee_wei",
            "inventory_reth_wei",
            "min_net_profit_wei",
            "eth_redeemed_wei",
        ):
            n = _pu(d[k])
            if n is None:
                return False
            d[k] = n
        ranked = d["ranked_eligible"]
        rejected = d["rejected"]
        if _type(ranked) is not _list or _type(rejected) is not _list:
            return False
        raw_sel = d["selected"]
        sel_matches_first = raw_sel is not None and bool(ranked) and raw_sel == ranked[0]
        for item in ranked:
            if not _eval(item):
                return False
        for item in rejected:
            if not _eval(item):
                return False
        if raw_sel is not None:
            if sel_matches_first:
                d["selected"] = ranked[0]
            elif not _eval(raw_sel):
                return False
        rx = d["runner_up_crossover"]
        return not (rx is not None and not _xover(rx))

    try:
        if (
            _type(root) is not _dict
            or _len(root) != 10
            or root["schema"] != _RETH_ARBITER_SCHEMA
            or root["execution_eligible"] is not False
            or root["release_permitted"] is not False
            or root["promotion_evaluated"] is not False
            or root["counts_toward_direct_5bps_gate"] is not False
        ):
            return None
        if not _dec(root["decision"]):
            return None
        stress = root["stress_decisions"]
        if _type(stress) is not _list:
            return None
        for sd in stress:
            if not _dec(sd):
                return None
        fam_x = root["family_crossovers"]
        if _type(fam_x) is not _dict:
            return None
        for pk, xv in fam_x.items():
            if _type(pk) is not _str or not pk or not _xover(xv):
                return None
        pair_x = root["pair_crossovers"]
        if _type(pair_x) is not _list:
            return None
        for entry in pair_x:
            if _type(entry) is not _dict or _len(entry) != 3:
                return None
            ra = entry["route_id_a"]
            rb = entry["route_id_b"]
            if _type(ra) is not _str or not ra or _type(rb) is not _str or not rb:
                return None
            if not _xover(entry["crossover"]):
                return None
        audit = root["anti_self_bid_audit"]
        if audit is not None:
            root["anti_self_bid_audit"] = _decode_arbiter_audit(audit, "anti_self_bid_audit")
        return root
    except KeyError, TypeError, FastpathCallError:
        return None


def _decode_reth_arbiter_compact_with_candidates(
    raw: Mapping[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Decode compact `oasis.rust-reth-arbiter-eval.compact.v1` and also return decoded candidates.

    Expands the positional compact wire format back into the exact public
    `oasis.rust-reth-arbiter-eval.v1` dictionary shape while strictly enforcing
    exact keys, fail-closed isolation flags, exact enums, strict int/bool/str types,
    and canonical base-10 integer strings on every field.
    """
    _type = type
    _int = int
    _len = len
    _str = str
    _list = list
    _bool = bool
    _dict = dict
    dominances = _RETH_ARBITER_DOMINANCES

    if _type(raw) is not _dict and not isinstance(raw, Mapping):
        raise FastpathCallError("reth_arbiter compact FFI response must be a JSON object")
    if _len(raw) != 12 or not _RETH_ARBITER_COMPACT_ROOT_KEYS.issuperset(raw):
        _require_arbiter_exact_keys(raw, _RETH_ARBITER_COMPACT_ROOT_KEYS, "root")
    if (
        raw["execution_eligible"] is not False
        or raw["release_permitted"] is not False
        or raw["promotion_evaluated"] is not False
        or raw["counts_toward_direct_5bps_gate"] is not False
    ):
        _require_arbiter_isolation_flags(raw, "root")
    if raw["schema"] != _RETH_ARBITER_COMPACT_SCHEMA:
        raise FastpathCallError(
            f"reth_arbiter compact FFI response schema must be "
            f"{_RETH_ARBITER_COMPACT_SCHEMA!r}, got {raw['schema']!r}"
        )

    u_cache: dict[str, int] = {"0": 0, "1": 1}
    s_cache: dict[str, int] = {"0": 0, "1": 1}
    u_get = u_cache.get
    s_get = s_cache.get
    families = _RETH_ARBITER_ROUTE_FAMILIES
    tiers = _RETH_ARBITER_PATH_TIERS

    def _pu(val: object) -> int:
        if type(val) is str:
            cached = u_get(val)
            if cached is not None:
                return cached
            if val.isascii() and val.isdigit() and (_len(val) == 1 or val[0] != "0"):
                parsed = _int(val, 10)
                u_cache[val] = parsed
                return parsed
        raise FastpathCallError(f"invalid unsigned integer string in compact response: {val!r}")

    def _ps(val: object) -> int:
        if type(val) is str and val:
            cached = s_get(val)
            if cached is not None:
                return cached
            if val[0] == "-":
                digits = val[1:]
                if digits and digits[0] != "0" and digits.isascii() and digits.isdigit():
                    parsed = _int(val, 10)
                    s_cache[val] = parsed
                    return parsed
            elif (_len(val) == 1 or val[0] != "0") and val.isascii() and val.isdigit():
                parsed = _int(val, 10)
                s_cache[val] = parsed
                return parsed
        raise FastpathCallError(f"invalid signed integer string in compact response: {val!r}")

    meta = raw["meta"]
    if _type(meta) is not _list or _len(meta) != 9:
        raise FastpathCallError("reth_arbiter compact root.meta must be a 9-element list")
    bn, bh, epoch_id, burn_s, rate_s, inv_s, minp_s, max_bps, red_s = meta
    if (
        _type(bn) is not _int
        or bn < 0
        or _type(bh) is not _str
        or not bh
        or _type(epoch_id) is not _str
        or not epoch_id
        or _type(max_bps) is not _int
        or max_bps < 0
    ):
        raise FastpathCallError("reth_arbiter compact root.meta scalar check failed")
    burn_wei = _pu(burn_s)
    rate_wad = _pu(rate_s)
    inv_wei = _pu(inv_s)
    minp_wei = _pu(minp_s)
    eth_red = _pu(red_s)

    raw_cands = raw["candidates"]
    if _type(raw_cands) is not _list:
        raise FastpathCallError("reth_arbiter compact root.candidates must be a list")
    cand_meta: list[tuple[str, str, str, str, list[str], dict[str, Any], int]] = []
    for idx, c in enumerate(raw_cands):
        if _type(c) is not _dict or _len(c) != 16:
            decoded_c = _decode_arbiter_candidate(c, f"candidates[{idx}]")
        else:
            try:
                rid = c["route_id"]
                rfam = c["route_family"]
                ptier = c["path_tier"]
                ven = c["venue"]
                pids = c["pool_ids"]
                g = c["gas_used"]
                wp = c["win_prob_bps"]
                rp = c["revert_prob_bps"]
                rg = c["revert_gas_used"]
                erg = c["effective_revert_gas_used"]
                if (
                    _type(rid) is not _str
                    or not rid
                    or _type(rfam) is not _str
                    or rfam not in families
                    or _type(ptier) is not _str
                    or ptier not in tiers
                    or _type(ven) is not _str
                    or not ven
                    or _type(pids) is not _list
                    or _type(g) is not _int
                    or g < 1
                    or _type(wp) is not _int
                    or wp < 0
                    or _type(rp) is not _int
                    or rp < 0
                    or _type(rg) is not _int
                    or rg < 0
                    or _type(erg) is not _int
                    or erg < 0
                ):
                    decoded_c = _decode_arbiter_candidate(c, f"candidates[{idx}]")
                else:
                    for p in pids:
                        if _type(p) is not _str:
                            _decode_arbiter_candidate(c, f"candidates[{idx}]")
                    decoded_c = {
                        "route_id": rid,
                        "route_family": rfam,
                        "path_tier": ptier,
                        "venue": ven,
                        "pool_ids": pids,
                        "reth_burn_wei": _pu(c["reth_burn_wei"]),
                        "eth_in_wei": _pu(c["eth_in_wei"]),
                        "gas_used": g,
                        "bribe_wei": _pu(c["bribe_wei"]),
                        "extra_cost_wei": _pu(c["extra_cost_wei"]),
                        "opportunity_cost_wei": _pu(c["opportunity_cost_wei"]),
                        "win_prob_bps": wp,
                        "revert_prob_bps": rp,
                        "revert_gas_used": rg,
                        "effective_revert_gas_used": erg,
                        "requires_inventory_reth_wei": _pu(c["requires_inventory_reth_wei"]),
                    }
            except KeyError:
                decoded_c = _decode_arbiter_candidate(c, f"candidates[{idx}]")
        cand_meta.append(
            (
                decoded_c["route_id"],
                decoded_c["route_family"],
                decoded_c["path_tier"],
                decoded_c["venue"],
                decoded_c["pool_ids"],
                decoded_c,
                decoded_c["effective_revert_gas_used"],
            )
        )
    n_cands = _len(cand_meta)

    def _xover(row: Any) -> dict[str, Any]:
        if _type(row) is not _list or _len(row) != 8:
            raise FastpathCallError("reth_arbiter compact crossover must be an 8-element list")
        cw_s, en_s, ed_s, lo, hi, dom, dg_s, dc_s = row
        if (
            _type(lo) is not _str
            or not lo
            or _type(hi) is not _str
            or not hi
            or _type(dom) is not _str
            or dom not in dominances
        ):
            raise FastpathCallError("reth_arbiter compact crossover route/dominance invalid")
        cw = None if cw_s is None else (u_get(cw_s) if _type(cw_s) is _str else None)
        if cw_s is not None and cw is None:
            cw = _pu(cw_s)
        if en_s is None and ed_s is None:
            ce: dict[str, int] | None = None
        elif en_s is not None and ed_s is not None:
            den_v = _pu(ed_s)
            if den_v <= 0:
                raise FastpathCallError("reth_arbiter compact crossover denominator must be > 0")
            ce = {"numerator": _ps(en_s), "denominator": den_v}
        else:
            raise FastpathCallError("reth_arbiter compact crossover_exact_wei half-null")
        return {
            "crossover_base_fee_wei": cw,
            "crossover_exact_wei": ce,
            "lower_gas_route_id": lo,
            "higher_gas_route_id": hi,
            "dominance": dom,
            "delta_gas": _ps(dg_s),
            "delta_non_gas_cost_wei": _ps(dc_s),
        }

    def _eval_row(row: Any) -> dict[str, Any]:
        if _type(row) is not _list or _len(row) != 15:
            raise FastpathCallError("reth_arbiter compact eval row must be a 15-element list")
        (
            c_idx,
            gs_s,
            gc_s,
            nbb_s,
            nab_s,
            rmb_s,
            pmb_s,
            bcap,
            rgc_s,
            evn_s,
            evd_s,
            evf_s,
            inv_ok,
            elig,
            rej,
        ) = row
        if (
            _type(c_idx) is not _int
            or c_idx < 0
            or c_idx >= n_cands
            or _type(bcap) is not _bool
            or _type(inv_ok) is not _bool
            or _type(elig) is not _bool
            or (rej is not None and (_type(rej) is not _str or not rej))
        ):
            raise FastpathCallError("reth_arbiter compact eval row field check failed")
        rid, rfam, ptier, ven, pids, cand, eff_rgas = cand_meta[c_idx]
        ev_den = u_get(evd_s) if _type(evd_s) is _str else None
        if ev_den is None:
            ev_den = _pu(evd_s)
        if ev_den <= 0:
            raise FastpathCallError("reth_arbiter compact ev_exact.denominator must be > 0")
        raw_bid = u_get(rmb_s) if _type(rmb_s) is _str else None
        if raw_bid is None:
            raw_bid = _pu(rmb_s)
        gs_v = s_get(gs_s) if _type(gs_s) is _str else None
        if gs_v is None:
            gs_v = _ps(gs_s)
        gc_v = u_get(gc_s) if _type(gc_s) is _str else None
        if gc_v is None:
            gc_v = _pu(gc_s)
        nbb_v = s_get(nbb_s) if _type(nbb_s) is _str else None
        if nbb_v is None:
            nbb_v = _ps(nbb_s)
        nab_v = s_get(nab_s) if _type(nab_s) is _str else None
        if nab_v is None:
            nab_v = _ps(nab_s)
        pmb_v = u_get(pmb_s) if _type(pmb_s) is _str else None
        if pmb_v is None:
            pmb_v = _pu(pmb_s)
        rgc_v = u_get(rgc_s) if _type(rgc_s) is _str else None
        if rgc_v is None:
            rgc_v = _pu(rgc_s)
        evn_v = s_get(evn_s) if _type(evn_s) is _str else None
        if evn_v is None:
            evn_v = _ps(evn_s)
        evf_v = s_get(evf_s) if _type(evf_s) is _str else None
        if evf_v is None:
            evf_v = _ps(evf_s)
        return {
            "route_id": rid,
            "route_family": rfam,
            "path_tier": ptier,
            "venue": ven,
            "pool_ids": pids,
            "candidate": cand,
            "eth_redeemed_wei": eth_red,
            "gross_spread_wei": gs_v,
            "gas_cost_wei": gc_v,
            "net_before_bribe_wei": nbb_v,
            "net_after_bribe_wei": nab_v,
            "raw_max_bid_capacity_wei": raw_bid,
            "policy_max_bribe_wei": pmb_v,
            "max_bid_capacity_wei": raw_bid,
            "bribe_within_policy_cap": bcap,
            "effective_revert_gas_used": eff_rgas,
            "revert_gas_cost_wei": rgc_v,
            "ev_exact": {"numerator": evn_v, "denominator": ev_den},
            "ev_floor_wei": evf_v,
            "inventory_ok": inv_ok,
            "eligible": elig,
            "rejection_reason": rej,
        }

    def _dec_row(row: Any) -> dict[str, Any]:
        if _type(row) is not _list or _len(row) != 5:
            raise FastpathCallError("reth_arbiter compact decision must be a 5-element list")
        bf_s, r_elig, r_rej, r_xover, d_sha = row
        if (
            _type(r_elig) is not _list
            or _type(r_rej) is not _list
            or _type(d_sha) is not _str
            or not d_sha
        ):
            raise FastpathCallError("reth_arbiter compact decision structure invalid")
        ranked = [_eval_row(item) for item in r_elig]
        rejected = [_eval_row(item) for item in r_rej]
        selected = ranked[0] if ranked else None
        return {
            "schema": _RETH_ARBITER_DECISION_SCHEMA,
            "block_number": bn,
            "block_hash": bh,
            "collateral_epoch_id": epoch_id,
            "reth_burn_wei": burn_wei,
            "exchange_rate_wad": rate_wad,
            "base_fee_wei": _pu(bf_s),
            "inventory_reth_wei": inv_wei,
            "min_net_profit_wei": minp_wei,
            "max_bribe_share_bps": max_bps,
            "eth_redeemed_wei": eth_red,
            "has_eligible_route": selected is not None,
            "selected_route_id": None if selected is None else selected["route_id"],
            "selected_route_family": None if selected is None else selected["route_family"],
            "selected": selected,
            "ranked_eligible": ranked,
            "rejected": rejected,
            "runner_up_crossover": None if r_xover is None else _xover(r_xover),
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
            "decision_sha256": d_sha,
        }

    raw_stress = raw["stress_decisions"]
    if _type(raw_stress) is not _list:
        raise FastpathCallError("reth_arbiter compact stress_decisions must be a list")

    raw_fam_x = raw["family_crossovers"]
    if _type(raw_fam_x) is not _dict:
        raise FastpathCallError("reth_arbiter compact family_crossovers must be a JSON object")
    fam_x: dict[str, dict[str, Any]] = {}
    for pk, xv in raw_fam_x.items():
        if _type(pk) is not _str or not pk:
            raise FastpathCallError("reth_arbiter compact family_crossovers keys must be strs")
        fam_x[pk] = _xover(xv)

    raw_pair_x = raw["pair_crossovers"]
    if _type(raw_pair_x) is not _list:
        raise FastpathCallError("reth_arbiter compact pair_crossovers must be a list")
    pair_x: list[dict[str, Any]] = []
    for entry in raw_pair_x:
        if _type(entry) is not _list or _len(entry) != 3:
            raise FastpathCallError("reth_arbiter compact pair_crossovers entry invalid")
        ra, rb, rx = entry
        if _type(ra) is not _str or not ra or _type(rb) is not _str or not rb:
            raise FastpathCallError("reth_arbiter compact pair_crossovers route ids invalid")
        pair_x.append({"route_id_a": ra, "route_id_b": rb, "crossover": _xover(rx)})

    raw_audit = raw["anti_self_bid_audit"]
    decoded_arbiter: dict[str, Any] = {
        "schema": _RETH_ARBITER_SCHEMA,
        "decision": _dec_row(raw["decision"]),
        "stress_decisions": [_dec_row(sd) for sd in raw_stress],
        "family_crossovers": fam_x,
        "pair_crossovers": pair_x,
        "anti_self_bid_audit": (
            None if raw_audit is None else _decode_arbiter_audit(raw_audit, "anti_self_bid_audit")
        ),
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    return decoded_arbiter, [entry[5] for entry in cand_meta]


def _decode_reth_arbiter_compact(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode and strictly validate a compact `oasis.rust-reth-arbiter-eval.compact.v1` payload."""
    return _decode_reth_arbiter_compact_with_candidates(raw)[0]


def _sanitize_reth_joint_block_value(
    value: object, path: str, *, key_name: str | None = None
) -> object:
    """Validate strict non-float rETH joint-block inputs and stringify >u64/<i64 ints."""
    return _sanitize_strict(value, path, _RETH_JOINT_BLOCK_BOOL_KEYS, key_name=key_name)


def _require_joint_block_exact_keys(
    raw: Mapping[str, Any], expected: frozenset[str], prefix: str
) -> None:
    if len(raw) != len(expected) or not expected.issuperset(raw):
        keys = frozenset(raw.keys())
        extra = sorted(keys - expected)
        missing = sorted(expected - keys)
        raise FastpathCallError(
            f"reth_joint_block FFI response {prefix} key mismatch: "
            f"missing={missing!r} extra={extra!r}"
        )


def _require_joint_block_isolation_flags(raw: Mapping[str, Any], prefix: str) -> None:
    if (
        raw.get("execution_eligible") is False
        and raw.get("release_permitted") is False
        and raw.get("promotion_evaluated") is False
        and raw.get("counts_toward_direct_5bps_gate") is False
    ):
        return
    for flag in _RETH_ARBITER_ISOLATION_KEYS:
        if raw.get(flag) is not False:
            raise FastpathCallError(
                f"reth_joint_block FFI response {prefix} violated fail-closed {flag}"
            )


def _canonical_crossover_json(x: Mapping[str, Any], encode: Any) -> str:
    cw = x["crossover_base_fee_wei"]
    cw_s = "null" if cw is None else str(cw)
    ce = x["crossover_exact_wei"]
    ce_s = (
        "null"
        if ce is None
        else f'{{"denominator":{ce["denominator"]},"numerator":{ce["numerator"]}}}'
    )
    return (
        f'{{"crossover_base_fee_wei":{cw_s},'
        f'"crossover_exact_wei":{ce_s},'
        f'"delta_gas":{x["delta_gas"]},'
        f'"delta_non_gas_cost_wei":{x["delta_non_gas_cost_wei"]},'
        f'"dominance":"{x["dominance"]}",'
        f'"higher_gas_route_id":{encode(x["higher_gas_route_id"])},'
        f'"lower_gas_route_id":{encode(x["lower_gas_route_id"])}}}'
    )


def _verify_joint_block_decision_seal(
    decision: Mapping[str, Any],
    prefix: str,
    *,
    cand_cache: Mapping[str, tuple[str, str, str, str]] | None = None,
    shared_meta: tuple[str, str, str] | None = None,
) -> None:
    digest = decision.get("decision_sha256")
    if type(digest) is not str or _LIFECYCLE_SHA256_RE.fullmatch(digest) is None:
        raise FastpathCallError(
            f"reth_joint_block FFI response {prefix} has invalid decision_sha256: {digest!r}"
        )
    encode = _CANONICAL_JSON_ENCODER.encode
    if cand_cache is None or shared_meta is None:
        body = {k: v for k, v in decision.items() if k != "decision_sha256"}
        expected = hashlib.sha256(encode(body).encode("utf-8")).hexdigest()
        if expected != digest:
            raise FastpathCallError(
                f"reth_joint_block FFI response {prefix} decision_sha256 verification failed"
            )
        return

    bh_json, epoch_json, tail_meta = shared_meta

    def _ev_json(ev: Mapping[str, Any]) -> str:
        rid = ev["route_id"]
        cached = cand_cache.get(rid)
        if cached is not None:
            cand_j, pids_j, rid_j, ven_j = cached
        else:
            cand_j = encode(ev["candidate"])
            pids_j = encode(ev["pool_ids"])
            rid_j = encode(rid)
            ven_j = encode(ev["venue"])
        evx = ev["ev_exact"]
        rej = ev["rejection_reason"]
        rej_j = "null" if rej is None else encode(rej)
        bcap = "true" if ev["bribe_within_policy_cap"] else "false"
        elig = "true" if ev["eligible"] else "false"
        inv_ok = "true" if ev["inventory_ok"] else "false"
        return (
            f'{{"bribe_within_policy_cap":{bcap},'
            f'"candidate":{cand_j},'
            f'"effective_revert_gas_used":{ev["effective_revert_gas_used"]},'
            f'"eligible":{elig},'
            f'"eth_redeemed_wei":{ev["eth_redeemed_wei"]},'
            f'"ev_exact":{{"denominator":{evx["denominator"]},"numerator":{evx["numerator"]}}},'
            f'"ev_floor_wei":{ev["ev_floor_wei"]},'
            f'"gas_cost_wei":{ev["gas_cost_wei"]},'
            f'"gross_spread_wei":{ev["gross_spread_wei"]},'
            f'"inventory_ok":{inv_ok},'
            f'"max_bid_capacity_wei":{ev["max_bid_capacity_wei"]},'
            f'"net_after_bribe_wei":{ev["net_after_bribe_wei"]},'
            f'"net_before_bribe_wei":{ev["net_before_bribe_wei"]},'
            f'"path_tier":"{ev["path_tier"]}",'
            f'"policy_max_bribe_wei":{ev["policy_max_bribe_wei"]},'
            f'"pool_ids":{pids_j},'
            f'"raw_max_bid_capacity_wei":{ev["raw_max_bid_capacity_wei"]},'
            f'"rejection_reason":{rej_j},'
            f'"revert_gas_cost_wei":{ev["revert_gas_cost_wei"]},'
            f'"route_family":"{ev["route_family"]}",'
            f'"route_id":{rid_j},'
            f'"venue":{ven_j}}}'
        )

    ranked_list = decision["ranked_eligible"]
    ranked_jsons = [_ev_json(ev) for ev in ranked_list]
    rej_jsons = [_ev_json(ev) for ev in decision["rejected"]]
    has_elig = "true" if decision["has_eligible_route"] else "false"
    sel_j = ranked_jsons[0] if ranked_jsons else "null"
    sel_fam = decision["selected_route_family"]
    sel_fam_j = "null" if sel_fam is None else f'"{sel_fam}"'
    sel_rid = decision["selected_route_id"]
    if sel_rid is None:
        sel_rid_j = "null"
    else:
        cached_sel = cand_cache.get(sel_rid)
        sel_rid_j = cached_sel[2] if cached_sel is not None else encode(sel_rid)
    rx = decision["runner_up_crossover"]
    rx_j = "null" if rx is None else _canonical_crossover_json(rx, encode)

    canonical_str = (
        f'{{"base_fee_wei":{decision["base_fee_wei"]},'
        f'"block_hash":{bh_json},'
        f'"block_number":{decision["block_number"]},'
        f'"collateral_epoch_id":{epoch_json},'
        f'"counts_toward_direct_5bps_gate":false,'
        f'"eth_redeemed_wei":{decision["eth_redeemed_wei"]},'
        f'"exchange_rate_wad":{decision["exchange_rate_wad"]},'
        f'"execution_eligible":false,'
        f'"has_eligible_route":{has_elig},'
        f"{tail_meta}"
        f'"ranked_eligible":[{",".join(ranked_jsons)}],'
        f'"rejected":[{",".join(rej_jsons)}],'
        f'"release_permitted":false,'
        f'"reth_burn_wei":{decision["reth_burn_wei"]},'
        f'"runner_up_crossover":{rx_j},'
        f'"schema":"{_RETH_ARBITER_DECISION_SCHEMA}",'
        f'"selected":{sel_j},'
        f'"selected_route_family":{sel_fam_j},'
        f'"selected_route_id":{sel_rid_j}}}'
    )
    expected = hashlib.sha256(canonical_str.encode("utf-8")).hexdigest()
    if expected != digest:
        raise FastpathCallError(
            f"reth_joint_block FFI response {prefix} decision_sha256 verification failed"
        )


def _validate_joint_block_direct_quote_fields(
    *,
    pool_id: object,
    venue: object,
    reth_out_wei: int,
    eth_in_wei: int | None,
    status: object,
    exec_ok: object,
    crosses: object,
    effective_cost_wad: int | None,
    spread_bps: object,
    max_in_tick_reth_wei: int | None,
    sqrt_price_next: int | None,
    prefix: str,
) -> dict[str, Any]:
    if type(pool_id) is not str or not pool_id:
        raise FastpathCallError(f"reth_joint_block FFI response {prefix}.pool_id must be str")
    if type(venue) is not str or not venue:
        raise FastpathCallError(f"reth_joint_block FFI response {prefix}.venue must be str")
    if type(status) is not str or status not in _RETH_JOINT_BLOCK_DIRECT_STATUSES:
        raise FastpathCallError(
            f"reth_joint_block FFI response {prefix}.status invalid: {status!r}"
        )
    if type(exec_ok) is not bool or type(crosses) is not bool:
        raise FastpathCallError(
            f"reth_joint_block FFI response {prefix} active-tick flags must be strict bools"
        )
    if spread_bps is not None and type(spread_bps) is not int:
        raise FastpathCallError(
            f"reth_joint_block FFI response {prefix}.spread_bps must be strict int or null"
        )
    if status == "quoted":
        if not exec_ok or crosses or eth_in_wei is None or eth_in_wei <= 0:
            raise FastpathCallError(
                f"reth_joint_block FFI response {prefix} quoted entry failed consistency check"
            )
    elif status == "multi_tick_boundary":
        if exec_ok or not crosses or eth_in_wei is not None:
            raise FastpathCallError(
                f"reth_joint_block FFI response {prefix} boundary entry failed consistency check"
            )
    elif exec_ok or crosses or eth_in_wei is not None:
        raise FastpathCallError(
            f"reth_joint_block FFI response {prefix} pool_unusable entry failed consistency check"
        )
    return {
        "pool_id": pool_id,
        "venue": venue,
        "reth_out_wei": reth_out_wei,
        "eth_in_wei": eth_in_wei,
        "status": status,
        "executable_in_active_tick": exec_ok,
        "crosses_active_tick": crosses,
        "effective_cost_wad": effective_cost_wad,
        "spread_bps": spread_bps,
        "max_in_tick_reth_wei": max_in_tick_reth_wei,
        "sqrt_price_next": sqrt_price_next,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _decode_joint_block_direct_quote(raw: object, prefix: str) -> dict[str, Any]:
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"reth_joint_block FFI response {prefix} must be a JSON object")
    _require_joint_block_exact_keys(raw, _RETH_JOINT_BLOCK_DIRECT_QUOTE_KEYS, prefix)
    _require_joint_block_isolation_flags(raw, prefix)
    reth_out_wei = _parse_canonical_dec_str(
        raw["reth_out_wei"], f"{prefix}.reth_out_wei", non_negative=True
    )
    eth_in_raw = raw["eth_in_wei"]
    eth_in_wei = (
        None
        if eth_in_raw is None
        else _parse_canonical_dec_str(eth_in_raw, f"{prefix}.eth_in_wei", non_negative=True)
    )
    eff_raw = raw["effective_cost_wad"]
    eff_wad = (
        None
        if eff_raw is None
        else _parse_canonical_dec_str(eff_raw, f"{prefix}.effective_cost_wad", non_negative=True)
    )
    max_raw = raw["max_in_tick_reth_wei"]
    max_in_tick = (
        None
        if max_raw is None
        else _parse_canonical_dec_str(max_raw, f"{prefix}.max_in_tick_reth_wei", non_negative=True)
    )
    sqrt_raw = raw["sqrt_price_next"]
    sqrt_next = (
        None
        if sqrt_raw is None
        else _parse_canonical_dec_str(sqrt_raw, f"{prefix}.sqrt_price_next", non_negative=True)
    )
    return _validate_joint_block_direct_quote_fields(
        pool_id=raw["pool_id"],
        venue=raw["venue"],
        reth_out_wei=reth_out_wei,
        eth_in_wei=eth_in_wei,
        status=raw["status"],
        exec_ok=raw["executable_in_active_tick"],
        crosses=raw["crosses_active_tick"],
        effective_cost_wad=eff_wad,
        spread_bps=raw["spread_bps"],
        max_in_tick_reth_wei=max_in_tick,
        sqrt_price_next=sqrt_next,
        prefix=prefix,
    )


def _verify_joint_block_decision_context(
    decision: Mapping[str, Any],
    *,
    block_number: int,
    block_hash: str,
    collateral_epoch_id: str,
    probe_size_reth_wei: int,
    exchange_rate_wad: int,
    inventory_reth_wei: int,
    min_net_profit_wei: int,
    max_bribe_share_bps: int,
    expected_base_fee_wei: int | None,
    prefix: str,
) -> None:
    if (
        decision.get("block_number") != block_number
        or decision.get("block_hash") != block_hash
        or decision.get("collateral_epoch_id") != collateral_epoch_id
        or decision.get("reth_burn_wei") != probe_size_reth_wei
        or decision.get("exchange_rate_wad") != exchange_rate_wad
        or decision.get("inventory_reth_wei") != inventory_reth_wei
        or decision.get("min_net_profit_wei") != min_net_profit_wei
        or decision.get("max_bribe_share_bps") != max_bribe_share_bps
    ):
        raise FastpathCallError(
            f"reth_joint_block FFI response {prefix} metadata disagrees with root context"
        )
    if expected_base_fee_wei is not None and decision.get("base_fee_wei") != expected_base_fee_wei:
        raise FastpathCallError(
            f"reth_joint_block FFI response {prefix}.base_fee_wei disagrees with root base_fee_wei"
        )


def _decode_reth_joint_block_result(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode and strictly validate a verbose `oasis.rust-reth-joint-block.v1` response."""
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError("reth_joint_block FFI response must be a JSON object")
    _require_joint_block_exact_keys(raw, _RETH_JOINT_BLOCK_ROOT_KEYS, "root")
    _require_joint_block_isolation_flags(raw, "root")
    if raw["schema"] != _RETH_JOINT_BLOCK_SCHEMA:
        raise FastpathCallError(
            f"reth_joint_block FFI response schema must be {_RETH_JOINT_BLOCK_SCHEMA!r}, "
            f"got {raw['schema']!r}"
        )

    bn = raw["block_number"]
    bh = raw["block_hash"]
    epoch_id = raw["collateral_epoch_id"]
    refill_bps = raw["inventory_refill_cost_bps"]
    max_bps = raw["max_bribe_share_bps"]
    if (
        type(bn) is not int
        or bn < 0
        or type(bh) is not str
        or not bh
        or type(epoch_id) is not str
        or not epoch_id
        or type(refill_bps) is not int
        or refill_bps < 0
        or refill_bps > 10_000
        or type(max_bps) is not int
        or max_bps < 0
        or max_bps > 10_000
    ):
        raise FastpathCallError("reth_joint_block FFI response root scalar validation failed")

    probe_wei = _parse_canonical_dec_str(
        raw["probe_size_reth_wei"], "root.probe_size_reth_wei", non_negative=True
    )
    rate_wad = _parse_canonical_dec_str(
        raw["exchange_rate_wad"], "root.exchange_rate_wad", non_negative=True
    )
    bf_wei = _parse_canonical_dec_str(raw["base_fee_wei"], "root.base_fee_wei", non_negative=True)
    inv_wei = _parse_canonical_dec_str(
        raw["inventory_reth_wei"], "root.inventory_reth_wei", non_negative=True
    )
    minp_wei = _parse_canonical_dec_str(
        raw["min_net_profit_wei"], "root.min_net_profit_wei", non_negative=True
    )
    if probe_wei <= 0 or rate_wad <= 0:
        raise FastpathCallError(
            "reth_joint_block FFI response probe_size_reth_wei and exchange_rate_wad must be >= 1"
        )

    raw_direct = raw["direct_quotes"]
    if type(raw_direct) is not list:
        raise FastpathCallError("reth_joint_block FFI response direct_quotes must be a list")
    direct_quotes: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_direct):
        dq = _decode_joint_block_direct_quote(item, f"direct_quotes[{idx}]")
        if dq["reth_out_wei"] != probe_wei:
            raise FastpathCallError(
                f"reth_joint_block FFI response direct_quotes[{idx}].reth_out_wei disagrees "
                "with probe_size_reth_wei"
            )
        direct_quotes.append(dq)

    raw_wst = raw["wsteth_two_hop"]
    if type(raw_wst) is not dict and not isinstance(raw_wst, Mapping):
        raise FastpathCallError(
            "reth_joint_block FFI response wsteth_two_hop must be a JSON object"
        )
    wsteth_two_hop = _decode_wsteth_two_hop_result(raw_wst)

    raw_cands = raw["candidates"]
    if type(raw_cands) is not list:
        raise FastpathCallError("reth_joint_block FFI response candidates must be a list")
    candidates = [
        _decode_arbiter_candidate(c, f"candidates[{idx}]") for idx, c in enumerate(raw_cands)
    ]

    decision = _decode_arbiter_decision(raw["decision"], "decision")
    _verify_joint_block_decision_context(
        decision,
        block_number=bn,
        block_hash=bh,
        collateral_epoch_id=epoch_id,
        probe_size_reth_wei=probe_wei,
        exchange_rate_wad=rate_wad,
        inventory_reth_wei=inv_wei,
        min_net_profit_wei=minp_wei,
        max_bribe_share_bps=max_bps,
        expected_base_fee_wei=bf_wei,
        prefix="decision",
    )
    _verify_joint_block_decision_seal(decision, "decision")

    raw_stress = raw["stress_regimes"]
    if type(raw_stress) is not list:
        raise FastpathCallError("reth_joint_block FFI response stress_regimes must be a list")
    stress_regimes: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_stress):
        sd = _decode_arbiter_decision(item, f"stress_regimes[{idx}]")
        _verify_joint_block_decision_context(
            sd,
            block_number=bn,
            block_hash=bh,
            collateral_epoch_id=epoch_id,
            probe_size_reth_wei=probe_wei,
            exchange_rate_wad=rate_wad,
            inventory_reth_wei=inv_wei,
            min_net_profit_wei=minp_wei,
            max_bribe_share_bps=max_bps,
            expected_base_fee_wei=None,
            prefix=f"stress_regimes[{idx}]",
        )
        _verify_joint_block_decision_seal(sd, f"stress_regimes[{idx}]")
        stress_regimes.append(sd)

    raw_fx = raw["family_crossovers"]
    if type(raw_fx) is not dict and not isinstance(raw_fx, Mapping):
        raise FastpathCallError(
            "reth_joint_block FFI response family_crossovers must be a JSON object"
        )
    family_crossovers: dict[str, dict[str, Any]] = {}
    for pk, xv in raw_fx.items():
        if type(pk) is not str or not pk:
            raise FastpathCallError(
                "reth_joint_block FFI response family_crossovers keys must be non-empty strs"
            )
        family_crossovers[pk] = _decode_arbiter_crossover(xv, f"family_crossovers[{pk}]")

    raw_adj = raw["lifecycle_adjusted_pool_ids"]
    if type(raw_adj) is not list:
        raise FastpathCallError(
            "reth_joint_block FFI response lifecycle_adjusted_pool_ids must be a list"
        )
    adjusted_ids: list[str] = []
    for idx, pid in enumerate(raw_adj):
        if type(pid) is not str or not pid:
            raise FastpathCallError(
                f"reth_joint_block FFI response lifecycle_adjusted_pool_ids[{idx}] must be str"
            )
        adjusted_ids.append(pid)

    return {
        "schema": _RETH_JOINT_BLOCK_SCHEMA,
        "block_number": bn,
        "block_hash": bh,
        "collateral_epoch_id": epoch_id,
        "probe_size_reth_wei": probe_wei,
        "exchange_rate_wad": rate_wad,
        "base_fee_wei": bf_wei,
        "inventory_reth_wei": inv_wei,
        "inventory_refill_cost_bps": refill_bps,
        "min_net_profit_wei": minp_wei,
        "max_bribe_share_bps": max_bps,
        "direct_quotes": direct_quotes,
        "wsteth_two_hop": wsteth_two_hop,
        "candidates": candidates,
        "decision": decision,
        "stress_regimes": stress_regimes,
        "family_crossovers": family_crossovers,
        "lifecycle_adjusted_pool_ids": adjusted_ids,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _jb_gs_err(idx: object, name: str) -> str:
    raise FastpathCallError(
        f"reth_joint_block compact invalid string table index for {name}: {idx!r}"
    )


def _jb_cu_slow(val: object, name: str) -> int:
    if type(val) is int:
        if val >= 0:
            return val
    elif type(val) is str and val.isascii() and val.isdigit() and (len(val) == 1 or val[0] != "0"):
        return int(val, 10)
    raise FastpathCallError(
        f"reth_joint_block compact invalid unsigned integer for {name}: {val!r}"
    )


def _jb_cs_slow(val: object, name: str) -> int:
    if type(val) is int:
        return val
    if type(val) is str and val:
        if val[0] == "-":
            digits = val[1:]
            if digits and digits[0] != "0" and digits.isascii() and digits.isdigit():
                return int(val, 10)
        elif (len(val) == 1 or val[0] != "0") and val.isascii() and val.isdigit():
            return int(val, 10)
    raise FastpathCallError(f"reth_joint_block compact invalid signed integer for {name}: {val!r}")


def _jb_opt_cu(val: object, name: str) -> int | None:
    return None if val is None else _jb_cu_slow(val, name)


def _jb_opt_cs(val: object, name: str) -> int | None:
    return None if val is None else _jb_cs_slow(val, name)


def _jb_parse_u_list_slow(vals: list[Any], name: str) -> list[int]:
    return [_jb_cu_slow(v, f"{name}[{i}]") for i, v in enumerate(vals)]


def _jb_parse_opt_u_list_slow(vals: list[Any], name: str) -> list[int | None]:
    return [None if v is None else _jb_cu_slow(v, f"{name}[{i}]") for i, v in enumerate(vals)]


def _jb_parse_s_list_slow(vals: list[Any], name: str) -> list[int]:
    return [_jb_cs_slow(v, f"{name}[{i}]") for i, v in enumerate(vals)]


def _jb_parse_opt_s_list_slow(vals: list[Any], name: str) -> list[int | None]:
    return [None if v is None else _jb_cs_slow(v, f"{name}[{i}]") for i, v in enumerate(vals)]


def _jb_decode_xover(
    row: Any,
    strs: list[str],
    str_jsons: list[str],
    n_strs: int,
) -> tuple[dict[str, Any], str]:
    _type = type
    _int = int
    if _type(row) is not list or len(row) != 8:
        raise FastpathCallError("reth_joint_block compact crossover must be an 8-element list")
    cw, en, ed, lo_si, hi_si, dom_si, dg, dc = row
    if (
        _type(lo_si) is not _int
        or not (0 <= lo_si < n_strs)
        or _type(hi_si) is not _int
        or not (0 <= hi_si < n_strs)
        or _type(dom_si) is not _int
        or not (0 <= dom_si < n_strs)
    ):
        raise FastpathCallError("reth_joint_block compact crossover invalid string table index")
    lo = strs[lo_si]
    hi = strs[hi_si]
    dom = strs[dom_si]
    if dom not in _RETH_ARBITER_DOMINANCES:
        raise FastpathCallError(f"reth_joint_block compact crossover dominance invalid: {dom!r}")
    if cw is not None and (_type(cw) is not _int or cw < 0):
        cw = _jb_cu_slow(cw, "crossover.crossover_base_fee_wei")
    if en is None and ed is None:
        ce: dict[str, int] | None = None
        ce_j = "null"
    elif en is not None and ed is not None:
        if _type(ed) is not _int or ed <= 0 or _type(en) is not _int:
            ed = _jb_cu_slow(ed, "crossover.denominator")
            if ed <= 0:
                raise FastpathCallError(
                    "reth_joint_block compact crossover denominator must be > 0"
                )
            en = _jb_cs_slow(en, "crossover.numerator")
        ce = {"numerator": en, "denominator": ed}
        ce_j = f'{{"denominator":{ed},"numerator":{en}}}'
    else:
        raise FastpathCallError("reth_joint_block compact crossover_exact_wei half-null")
    if _type(dg) is not _int or _type(dc) is not _int:
        dg = _jb_cs_slow(dg, "crossover.delta_gas")
        dc = _jb_cs_slow(dc, "crossover.delta_non_gas_cost_wei")
    xd: dict[str, Any] = {
        "crossover_base_fee_wei": cw,
        "crossover_exact_wei": ce,
        "lower_gas_route_id": lo,
        "higher_gas_route_id": hi,
        "dominance": dom,
        "delta_gas": dg,
        "delta_non_gas_cost_wei": dc,
    }
    cw_j = "null" if cw is None else f"{cw}"
    xj = (
        f'{{"crossover_base_fee_wei":{cw_j},'
        f'"crossover_exact_wei":{ce_j},'
        f'"delta_gas":{dg},'
        f'"delta_non_gas_cost_wei":{dc},'
        f'"dominance":"{dom}",'
        f'"higher_gas_route_id":{str_jsons[hi_si]},'
        f'"lower_gas_route_id":{str_jsons[lo_si]}}}'
    )
    return xd, xj


def _decode_reth_joint_block_compact(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode and strictly validate a turbo `oasis.rust-reth-joint-block.compact.v1` payload.

    Expands the string/crossover-interned, native-int positional compact wire format back into
    the exact public `oasis.rust-reth-joint-block.v1` dictionary shape while strictly enforcing
    exact keys, fail-closed isolation flags, string-table & crossover-table bounds, exact types
    (rejecting floats and bools), canonical decimal string fallback, metadata consistency, and
    cryptographic `decision_sha256` seals on primary + every stress regime in one zero-closure pass.
    """
    _type = type
    _len = len
    _str = str
    _list = list
    _dict = dict
    _int = int
    _bool = bool

    if _type(raw) is not _dict and not isinstance(raw, Mapping):
        raise FastpathCallError("reth_joint_block compact FFI response must be a JSON object")
    if _len(raw) != 11 or not _RETH_JOINT_BLOCK_COMPACT_ROOT_KEYS.issuperset(raw):
        _require_joint_block_exact_keys(raw, _RETH_JOINT_BLOCK_COMPACT_ROOT_KEYS, "root")
    if (
        raw["execution_eligible"] is not False
        or raw["release_permitted"] is not False
        or raw["promotion_evaluated"] is not False
        or raw["counts_toward_direct_5bps_gate"] is not False
    ):
        _require_joint_block_isolation_flags(raw, "root")
    if raw["schema"] != _RETH_JOINT_BLOCK_COMPACT_SCHEMA:
        raise FastpathCallError(
            f"reth_joint_block compact FFI response schema must be "
            f"{_RETH_JOINT_BLOCK_COMPACT_SCHEMA!r}, got {raw['schema']!r}"
        )

    raw_strs = raw["strs"]
    if _type(raw_strs) is not _list or not (
        set(map(_type, raw_strs)) <= _JB_STR_ONLY and all(raw_strs)
    ):
        raise FastpathCallError(
            "reth_joint_block compact root.strs must be a list of non-empty strs"
        )
    strs: list[str] = raw_strs
    n_strs = _len(strs)

    # 1. Decode root meta (11 elements).
    meta = raw["meta"]
    if _type(meta) is not _list or _len(meta) != 11:
        raise FastpathCallError("reth_joint_block compact root.meta must be an 11-element list")
    (
        bn,
        bh_si,
        epoch_si,
        probe_wei,
        rate_wad,
        bf_wei,
        inv_wei,
        refill_bps,
        minp_wei,
        max_bps,
        eth_red,
    ) = meta
    if (
        _type(bn) is not _int
        or bn < 0
        or _type(bh_si) is not _int
        or not (0 <= bh_si < n_strs)
        or _type(epoch_si) is not _int
        or not (0 <= epoch_si < n_strs)
        or _type(refill_bps) is not _int
        or not (0 <= refill_bps <= 10_000)
        or _type(max_bps) is not _int
        or not (0 <= max_bps <= 10_000)
    ):
        if _type(bh_si) is not _int or not (0 <= bh_si < n_strs):
            _jb_gs_err(bh_si, "meta.block_hash")
        if _type(epoch_si) is not _int or not (0 <= epoch_si < n_strs):
            _jb_gs_err(epoch_si, "meta.collateral_epoch_id")
        raise FastpathCallError("reth_joint_block compact root.meta scalar check failed")
    bh = strs[bh_si]
    epoch_id = strs[epoch_si]
    if (
        _type(probe_wei) is not _int
        or probe_wei <= 0
        or _type(rate_wad) is not _int
        or rate_wad <= 0
        or _type(bf_wei) is not _int
        or bf_wei < 0
        or _type(inv_wei) is not _int
        or inv_wei < 0
        or _type(minp_wei) is not _int
        or minp_wei < 0
        or _type(eth_red) is not _int
        or eth_red < 0
    ):
        probe_wei = _jb_cu_slow(probe_wei, "meta.probe_size_reth_wei")
        rate_wad = _jb_cu_slow(rate_wad, "meta.exchange_rate_wad")
        bf_wei = _jb_cu_slow(bf_wei, "meta.base_fee_wei")
        inv_wei = _jb_cu_slow(inv_wei, "meta.inventory_reth_wei")
        minp_wei = _jb_cu_slow(minp_wei, "meta.min_net_profit_wei")
        eth_red = _jb_cu_slow(eth_red, "meta.eth_redeemed_wei")
        if probe_wei <= 0 or rate_wad <= 0:
            raise FastpathCallError(
                "reth_joint_block compact probe_size_reth_wei and exchange_rate_wad must be >= 1"
            )

    # 2. Decode direct_quotes (list of 10-element tuples) via module template copy.
    raw_direct = raw["direct_quotes"]
    if _type(raw_direct) is not _list:
        raise FastpathCallError("reth_joint_block compact direct_quotes must be a list")
    direct_statuses = _RETH_JOINT_BLOCK_DIRECT_STATUSES
    dq_base = _JB_DQ_TMPL.copy()
    dq_base["reth_out_wei"] = probe_wei
    dq_copy = dq_base.copy
    direct_quotes: list[dict[str, Any]] = []
    for idx, row in enumerate(raw_direct):
        if _type(row) is not _list or _len(row) != 10:
            raise FastpathCallError(
                f"reth_joint_block compact direct_quotes[{idx}] must be a 10-element list"
            )
        (
            pid_si,
            ven_si,
            eth_in_wei,
            stat_si,
            exec_ok,
            crosses,
            eff_wad,
            spread_bps,
            max_in_tick,
            sqrt_next,
        ) = row
        if (
            _type(pid_si) is not _int
            or not (0 <= pid_si < n_strs)
            or _type(ven_si) is not _int
            or not (0 <= ven_si < n_strs)
            or _type(stat_si) is not _int
            or not (0 <= stat_si < n_strs)
        ):
            raise FastpathCallError(
                f"reth_joint_block compact direct_quotes[{idx}] invalid string table index"
            )
        pid = strs[pid_si]
        ven = strs[ven_si]
        status = strs[stat_si]
        if status not in direct_statuses:
            raise FastpathCallError(
                f"reth_joint_block FFI response direct_quotes[{idx}].status invalid: {status!r}"
            )
        if _type(exec_ok) is not _bool or _type(crosses) is not _bool:
            raise FastpathCallError(
                f"reth_joint_block FFI response direct_quotes[{idx}] "
                f"active-tick flags must be strict bools"
            )
        if spread_bps is not None and _type(spread_bps) is not _int:
            raise FastpathCallError(
                f"reth_joint_block FFI response direct_quotes[{idx}].spread_bps "
                f"must be strict int or null"
            )
        if (
            (eth_in_wei is not None and (_type(eth_in_wei) is not _int or eth_in_wei < 0))
            or (eff_wad is not None and (_type(eff_wad) is not _int or eff_wad < 0))
            or (max_in_tick is not None and (_type(max_in_tick) is not _int or max_in_tick < 0))
            or (sqrt_next is not None and (_type(sqrt_next) is not _int or sqrt_next < 0))
        ):
            eth_in_wei = _jb_opt_cu(eth_in_wei, f"direct_quotes[{idx}].eth_in_wei")
            eff_wad = _jb_opt_cu(eff_wad, f"direct_quotes[{idx}].effective_cost_wad")
            max_in_tick = _jb_opt_cu(max_in_tick, f"direct_quotes[{idx}].max_in_tick_reth_wei")
            sqrt_next = _jb_opt_cu(sqrt_next, f"direct_quotes[{idx}].sqrt_price_next")
        if status == "quoted":
            if not exec_ok or crosses or eth_in_wei is None or eth_in_wei <= 0:
                raise FastpathCallError(
                    f"reth_joint_block FFI response direct_quotes[{idx}] "
                    f"quoted entry failed consistency check"
                )
        elif status == "multi_tick_boundary":
            if exec_ok or not crosses or eth_in_wei is not None:
                raise FastpathCallError(
                    f"reth_joint_block FFI response direct_quotes[{idx}] "
                    f"boundary entry failed consistency check"
                )
        elif exec_ok or crosses or eth_in_wei is not None:
            raise FastpathCallError(
                f"reth_joint_block FFI response direct_quotes[{idx}] "
                f"pool_unusable entry failed consistency check"
            )
        dq = dq_copy()
        dq["pool_id"] = pid
        dq["venue"] = ven
        dq["eth_in_wei"] = eth_in_wei
        dq["status"] = status
        dq["executable_in_active_tick"] = exec_ok
        dq["crosses_active_tick"] = crosses
        dq["effective_cost_wad"] = eff_wad
        dq["spread_bps"] = spread_bps
        dq["max_in_tick_reth_wei"] = max_in_tick
        dq["sqrt_price_next"] = sqrt_next
        direct_quotes.append(dq)

    # 3. Decode flat wsteth_two_hop (18-element tuple with bulk C-validated integer buffers).
    raw_wst = raw["wsteth_two_hop"]
    if _type(raw_wst) is not _list or _len(raw_wst) != 18:
        raise FastpathCallError(
            "reth_joint_block compact wsteth_two_hop must be an 18-element list"
        )
    (
        eth_u_si,
        wst_u_si,
        ret_u_si,
        l1_pid_si,
        l1_ven_si,
        l1_fee,
        p0_pid_si,
        p1_pid_si,
        p0_ven_si,
        p1_ven_si,
        max_ticks,
        w_meta,
        w_rm,
        w_u,
        w_ou,
        w_s,
        w_os,
        w_fs,
    ) = raw_wst
    if (
        _type(eth_u_si) is not _int
        or not (0 <= eth_u_si < n_strs)
        or _type(wst_u_si) is not _int
        or not (0 <= wst_u_si < n_strs)
        or _type(ret_u_si) is not _int
        or not (0 <= ret_u_si < n_strs)
        or _type(l1_pid_si) is not _int
        or not (0 <= l1_pid_si < n_strs)
        or _type(l1_ven_si) is not _int
        or not (0 <= l1_ven_si < n_strs)
        or _type(p0_pid_si) is not _int
        or not (0 <= p0_pid_si < n_strs)
        or _type(p1_pid_si) is not _int
        or not (0 <= p1_pid_si < n_strs)
        or _type(p0_ven_si) is not _int
        or not (0 <= p0_ven_si < n_strs)
        or _type(p1_ven_si) is not _int
        or not (0 <= p1_ven_si < n_strs)
    ):
        raise FastpathCallError(
            "reth_joint_block compact wsteth_two_hop invalid string table index"
        )
    eth_u = strs[eth_u_si]
    wst_u = strs[wst_u_si]
    ret_u = strs[ret_u_si]
    if (
        eth_u != _WSTETH_TWO_HOP_ETH_UNIT
        or wst_u != _WSTETH_TWO_HOP_WSTETH_UNIT
        or ret_u != _WSTETH_TWO_HOP_RETH_UNIT
    ):
        raise FastpathCallError("reth_joint_block compact wsteth_two_hop unit mismatch")
    l1_pid = strs[l1_pid_si]
    l1_ven = strs[l1_ven_si]
    p0_id = strs[p0_pid_si]
    p1_id = strs[p1_pid_si]
    p0_ven = strs[p0_ven_si]
    p1_ven = strs[p1_ven_si]
    if _type(l1_fee) is not _int or l1_fee < 0 or _type(max_ticks) is not _int or max_ticks < 0:
        raise FastpathCallError("reth_joint_block compact wsteth_two_hop scalar check failed")
    if (
        _type(w_meta) is not _list
        or _len(w_meta) != 9
        or _type(w_rm) is not _list
        or _type(w_u) is not _list
        or _type(w_ou) is not _list
        or _type(w_s) is not _list
        or _type(w_os) is not _list
        or _type(w_fs) is not _list
    ):
        raise FastpathCallError("reth_joint_block compact wsteth_two_hop meta/buffers invalid")

    n_rm = _len(w_rm)
    if n_rm % 6 != 0 or not (set(map(_type, w_rm)) <= _JB_INT_ONLY):
        raise FastpathCallError("reth_joint_block compact wsteth w_rm descriptor array invalid")
    if not (set(map(_type, w_fs)) <= _JB_INT_OR_NONE):
        raise FastpathCallError("reth_joint_block compact wsteth w_fs string-index array invalid")
    if not (set(map(_type, w_u)) <= _JB_INT_ONLY and (not w_u or min(w_u) >= 0)):
        w_u = _jb_parse_u_list_slow(w_u, "wst.w_u")
    if not (set(map(_type, w_ou)) <= _JB_INT_OR_NONE and min(filter(None, w_ou), default=0) >= 0):
        w_ou = _jb_parse_opt_u_list_slow(w_ou, "wst.w_ou")
    if not (set(map(_type, w_s)) <= _JB_INT_ONLY):
        w_s = _jb_parse_s_list_slow(w_s, "wst.w_s")
    if not (set(map(_type, w_os)) <= _JB_INT_OR_NONE):
        w_os = _jb_parse_opt_s_list_slow(w_os, "wst.w_os")

    ex_rate, gas_used, base_fee, gas_cost, atm_gas, cmp_gas, atm_gc, cmp_gc, gas_sav = w_meta
    if (
        (gas_used is not None and (_type(gas_used) is not _int or gas_used < 0))
        or (atm_gas is not None and (_type(atm_gas) is not _int or atm_gas < 0))
        or (cmp_gas is not None and (_type(cmp_gas) is not _int or cmp_gas < 0))
    ):
        raise FastpathCallError("reth_joint_block compact wst gas metadata invalid")
    if (
        (ex_rate is not None and (_type(ex_rate) is not _int or ex_rate < 0))
        or (base_fee is not None and (_type(base_fee) is not _int or base_fee < 0))
        or (gas_cost is not None and (_type(gas_cost) is not _int or gas_cost < 0))
        or (atm_gc is not None and (_type(atm_gc) is not _int or atm_gc < 0))
        or (cmp_gc is not None and (_type(cmp_gc) is not _int or cmp_gc < 0))
        or (gas_sav is not None and _type(gas_sav) is not _int)
    ):
        ex_rate = _jb_opt_cu(ex_rate, "wst.exchange_rate_wad")
        base_fee = _jb_opt_cu(base_fee, "wst.base_fee_wei")
        gas_cost = _jb_opt_cu(gas_cost, "wst.gas_cost_wei")
        atm_gc = _jb_opt_cu(atm_gc, "wst.atomic_gas_cost_wei")
        cmp_gc = _jb_opt_cu(cmp_gc, "wst.competitor_gas_cost_wei")
        gas_sav = _jb_opt_cs(gas_sav, "wst.gas_savings_wei")

    l1_base = _JB_L1_TMPL.copy()
    l1_base["pool_id"] = l1_pid
    l1_base["venue"] = l1_ven
    l1_base["fee_u64"] = l1_fee
    l2_base0 = _JB_L2_TMPL.copy()
    l2_base0["pool_id"] = p0_id
    l2_base0["venue"] = p0_ven
    l2_base1 = _JB_L2_TMPL.copy()
    l2_base1["pool_id"] = p1_id
    l2_base1["venue"] = p1_ven
    pq_base0 = _JB_PQ_TMPL.copy()
    pq_base0["leg1_pool_id"] = l1_pid
    pq_base0["leg1_venue"] = l1_ven
    pq_base0["leg2_pool_id"] = p0_id
    pq_base0["leg2_venue"] = p0_ven
    pq_base0["exchange_rate_wad"] = ex_rate
    pq_base0["gas_used"] = gas_used
    pq_base0["base_fee_wei"] = base_fee
    pq_base0["gas_cost_wei"] = gas_cost
    pq_base1 = pq_base0.copy()
    pq_base1["leg2_pool_id"] = p1_id
    pq_base1["leg2_venue"] = p1_ven
    be_base = _JB_BE_TMPL.copy()
    be_base["base_fee_wei"] = base_fee
    be_base["atomic_gas_used"] = atm_gas
    be_base["competitor_gas_used"] = cmp_gas
    be_base["atomic_gas_cost_wei"] = atm_gc
    be_base["competitor_gas_cost_wei"] = cmp_gc
    be_base["gas_savings_wei"] = gas_sav

    l1_copy = l1_base.copy
    l2_c0 = l2_base0.copy
    l2_c1 = l2_base1.copy
    pq_c0 = pq_base0.copy
    pq_c1 = pq_base1.copy
    be_copy = be_base.copy
    row_copy = _JB_ROW_TMPL.copy
    l2_f0: Any = None
    pq_f0: Any = None
    l2_f1: Any = None
    pq_f1: Any = None
    failed_legs = _WSTETH_TWO_HOP_FAILED_LEGS
    be_meta_ok = (
        base_fee is not None
        and atm_gas is not None
        and cmp_gas is not None
        and atm_gc is not None
        and cmp_gc is not None
        and gas_sav is not None
    )

    ui = 0
    oui = 0
    si = 0
    osi = 0
    fsi = 0
    out_rows: list[dict[str, Any]] = []
    out_rows_append = out_rows.append
    try:
        for ri in range(0, n_rm, 6):
            sel_enc = w_rm[ri]
            q_cnt = w_rm[ri + 1]
            r_stat_si = w_rm[ri + 2]
            m0 = w_rm[ri + 3]
            m1 = w_rm[ri + 4]
            be_fl = w_rm[ri + 5]
            if (
                sel_enc < -1
                or sel_enc > 1
                or q_cnt < 0
                or not (0 <= r_stat_si < n_strs)
                or be_fl < -1
                or be_fl > 3
            ):
                if not (0 <= r_stat_si < n_strs):
                    _jb_gs_err(r_stat_si, "wst.row.status")
                raise FastpathCallError("reth_joint_block compact wsteth row descriptor invalid")

            reth_out = w_u[ui]
            ui += 1
            row_eth_red = w_ou[oui]
            oui += 1

            # Unrolled slot 0
            if m0 == 0:
                wst_i = w_u[ui]
                eth_i = w_u[ui + 1]
                eff_w = w_u[ui + 2]
                l1_tc = w_u[ui + 3]
                l1_sg = w_u[ui + 4]
                l2_tc = w_u[ui + 5]
                l2_sg = w_u[ui + 6]
                ui += 7
                gsh_b = w_ou[oui]
                l1_fs = w_ou[oui + 1]
                l2_sf = w_ou[oui + 2]
                l2_fs = w_ou[oui + 3]
                oui += 4
                gs_w = w_os[osi]
                gs_b = w_os[osi + 1]
                nbb_w = w_os[osi + 2]
                l1_ft = w_os[osi + 3]
                l2_ft = w_os[osi + 4]
                osi += 5
                l1_d = l1_copy()
                l1_d["wsteth_out_wei"] = wst_i
                l1_d["eth_in_wei"] = eth_i
                l1_d["ticks_crossed"] = l1_tc
                l1_d["segments_used"] = l1_sg
                l1_d["final_tick"] = l1_ft
                l1_d["final_sqrt_price"] = l1_fs
                l2_d = l2_c0()
                l2_d["reth_out_wei"] = reth_out
                l2_d["wsteth_in_wei"] = wst_i
                l2_d["swap_fee_pips"] = l2_sf
                l2_d["ticks_crossed"] = l2_tc
                l2_d["segments_used"] = l2_sg
                l2_d["final_tick"] = l2_ft
                l2_d["final_sqrt_price"] = l2_fs
                pq0 = pq_c0()
                pq0["reth_out_wei"] = reth_out
                pq0["wsteth_intermediate_wei"] = wst_i
                pq0["eth_in_wei"] = eth_i
                pq0["effective_eth_per_reth_wad"] = eff_w
                pq0["leg1_ticks_crossed"] = l1_tc
                pq0["leg2_ticks_crossed"] = l2_tc
                pq0["total_ticks_crossed"] = l1_tc + l2_tc
                pq0["leg1"] = l1_d
                pq0["leg2"] = l2_d
                pq0["eth_redeemed_wei"] = row_eth_red
                pq0["gross_spread_wei"] = gs_w
                pq0["gross_spread_bps"] = gs_b
                pq0["net_before_bribe_wei"] = nbb_w
                pq0["gas_share_of_gross_bps"] = gsh_b
            else:
                if pq_f0 is None:
                    l2_fail0 = _JB_L2_FAIL_TMPL.copy()
                    l2_fail0["pool_id"] = p0_id
                    l2_fail0["venue"] = p0_ven
                    l2_f0 = l2_fail0.copy
                    pq_fail0 = _JB_PQ_FAIL_TMPL.copy()
                    pq_fail0["leg1_pool_id"] = l1_pid
                    pq_fail0["leg1_venue"] = l1_ven
                    pq_fail0["leg2_pool_id"] = p0_id
                    pq_fail0["leg2_venue"] = p0_ven
                    pq_fail0["exchange_rate_wad"] = ex_rate
                    pq_fail0["gas_used"] = gas_used
                    pq_fail0["base_fee_wei"] = base_fee
                    pq_f0 = pq_fail0.copy
                if m0 == 1:
                    p_stat_si = w_fs[fsi]
                    f_leg_si = w_fs[fsi + 1]
                    l2_stat_si = w_fs[fsi + 2]
                    fsi += 3
                    l2_sf = w_ou[oui]
                    oui += 1
                    if (
                        p_stat_si is None
                        or not (0 <= p_stat_si < n_strs)
                        or l2_stat_si is None
                        or not (0 <= l2_stat_si < n_strs)
                        or (f_leg_si is not None and not (0 <= f_leg_si < n_strs))
                    ):
                        raise FastpathCallError(
                            "reth_joint_block compact wsteth leg2-failed invalid string table index"
                        )
                    f_leg = None if f_leg_si is None else strs[f_leg_si]
                    if f_leg is not None and f_leg not in failed_legs:
                        raise FastpathCallError(
                            "reth_joint_block compact wsteth leg2-failed entry invalid"
                        )
                    l2_fd = l2_f0()
                    l2_fd["reth_out_wei"] = reth_out
                    l2_fd["swap_fee_pips"] = l2_sf
                    l2_fd["status"] = strs[l2_stat_si]
                    pq0 = pq_f0()
                    pq0["reth_out_wei"] = reth_out
                    pq0["leg2"] = l2_fd
                    pq0["status"] = strs[p_stat_si]
                    pq0["failed_leg"] = f_leg
                elif m0 == 2:
                    p_stat_si = w_fs[fsi]
                    f_leg_si = w_fs[fsi + 1]
                    fsi += 2
                    if (
                        p_stat_si is None
                        or not (0 <= p_stat_si < n_strs)
                        or (f_leg_si is not None and not (0 <= f_leg_si < n_strs))
                    ):
                        raise FastpathCallError(
                            "reth_joint_block compact wsteth placeholder invalid string table index"
                        )
                    f_leg = None if f_leg_si is None else strs[f_leg_si]
                    if f_leg is not None and f_leg not in failed_legs:
                        raise FastpathCallError(
                            "reth_joint_block compact wsteth placeholder entry invalid"
                        )
                    pq0 = pq_f0()
                    pq0["reth_out_wei"] = reth_out
                    pq0["status"] = strs[p_stat_si]
                    pq0["failed_leg"] = f_leg
                elif m0 == 3:
                    p_stat_si = w_fs[fsi]
                    f_leg_si = w_fs[fsi + 1]
                    l2_stat_si = w_fs[fsi + 2]
                    l1_stat_si = w_fs[fsi + 3]
                    fsi += 4
                    l2_tc = w_u[ui]
                    l2_sg = w_u[ui + 1]
                    ui += 2
                    wst_i_opt = w_ou[oui]
                    l2_sf = w_ou[oui + 1]
                    l2_fs = w_ou[oui + 2]
                    l1_fee_opt = w_ou[oui + 3]
                    oui += 4
                    l2_ft = w_os[osi]
                    osi += 1
                    if (
                        p_stat_si is None
                        or not (0 <= p_stat_si < n_strs)
                        or l2_stat_si is None
                        or not (0 <= l2_stat_si < n_strs)
                        or l1_stat_si is None
                        or not (0 <= l1_stat_si < n_strs)
                        or (f_leg_si is not None and not (0 <= f_leg_si < n_strs))
                    ):
                        raise FastpathCallError(
                            "reth_joint_block compact wsteth leg1-failed invalid string table index"
                        )
                    f_leg = None if f_leg_si is None else strs[f_leg_si]
                    if (f_leg is not None and f_leg not in failed_legs) or wst_i_opt is None:
                        raise FastpathCallError(
                            "reth_joint_block compact wsteth leg1-failed entry invalid"
                        )
                    l1_fd = l1_copy()
                    l1_fd["wsteth_out_wei"] = wst_i_opt
                    l1_fd["eth_in_wei"] = None
                    l1_fd["fee_u64"] = l1_fee_opt
                    l1_fd["segments_used"] = 0
                    l1_fd["status"] = strs[l1_stat_si]
                    l2_fd2 = l2_c0()
                    l2_fd2["reth_out_wei"] = reth_out
                    l2_fd2["wsteth_in_wei"] = wst_i_opt
                    l2_fd2["swap_fee_pips"] = l2_sf
                    l2_fd2["ticks_crossed"] = l2_tc
                    l2_fd2["segments_used"] = l2_sg
                    l2_fd2["final_tick"] = l2_ft
                    l2_fd2["final_sqrt_price"] = l2_fs
                    l2_fd2["status"] = strs[l2_stat_si]
                    pq0 = pq_f0()
                    pq0["reth_out_wei"] = reth_out
                    pq0["wsteth_intermediate_wei"] = wst_i_opt
                    pq0["leg2_ticks_crossed"] = l2_tc
                    pq0["leg1"] = l1_fd
                    pq0["leg2"] = l2_fd2
                    pq0["status"] = strs[p_stat_si]
                    pq0["failed_leg"] = f_leg
                else:
                    raise FastpathCallError(
                        f"reth_joint_block compact wsteth invalid pool mode {m0}"
                    )

            # Unrolled slot 1
            if m1 == 0:
                wst_i = w_u[ui]
                eth_i = w_u[ui + 1]
                eff_w = w_u[ui + 2]
                l1_tc = w_u[ui + 3]
                l1_sg = w_u[ui + 4]
                l2_tc = w_u[ui + 5]
                l2_sg = w_u[ui + 6]
                ui += 7
                gsh_b = w_ou[oui]
                l1_fs = w_ou[oui + 1]
                l2_sf = w_ou[oui + 2]
                l2_fs = w_ou[oui + 3]
                oui += 4
                gs_w = w_os[osi]
                gs_b = w_os[osi + 1]
                nbb_w = w_os[osi + 2]
                l1_ft = w_os[osi + 3]
                l2_ft = w_os[osi + 4]
                osi += 5
                l1_d = l1_copy()
                l1_d["wsteth_out_wei"] = wst_i
                l1_d["eth_in_wei"] = eth_i
                l1_d["ticks_crossed"] = l1_tc
                l1_d["segments_used"] = l1_sg
                l1_d["final_tick"] = l1_ft
                l1_d["final_sqrt_price"] = l1_fs
                l2_d = l2_c1()
                l2_d["reth_out_wei"] = reth_out
                l2_d["wsteth_in_wei"] = wst_i
                l2_d["swap_fee_pips"] = l2_sf
                l2_d["ticks_crossed"] = l2_tc
                l2_d["segments_used"] = l2_sg
                l2_d["final_tick"] = l2_ft
                l2_d["final_sqrt_price"] = l2_fs
                pq1 = pq_c1()
                pq1["reth_out_wei"] = reth_out
                pq1["wsteth_intermediate_wei"] = wst_i
                pq1["eth_in_wei"] = eth_i
                pq1["effective_eth_per_reth_wad"] = eff_w
                pq1["leg1_ticks_crossed"] = l1_tc
                pq1["leg2_ticks_crossed"] = l2_tc
                pq1["total_ticks_crossed"] = l1_tc + l2_tc
                pq1["leg1"] = l1_d
                pq1["leg2"] = l2_d
                pq1["eth_redeemed_wei"] = row_eth_red
                pq1["gross_spread_wei"] = gs_w
                pq1["gross_spread_bps"] = gs_b
                pq1["net_before_bribe_wei"] = nbb_w
                pq1["gas_share_of_gross_bps"] = gsh_b
            else:
                if pq_f1 is None:
                    l2_fail1 = _JB_L2_FAIL_TMPL.copy()
                    l2_fail1["pool_id"] = p1_id
                    l2_fail1["venue"] = p1_ven
                    l2_f1 = l2_fail1.copy
                    pq_fail1 = _JB_PQ_FAIL_TMPL.copy()
                    pq_fail1["leg1_pool_id"] = l1_pid
                    pq_fail1["leg1_venue"] = l1_ven
                    pq_fail1["leg2_pool_id"] = p1_id
                    pq_fail1["leg2_venue"] = p1_ven
                    pq_fail1["exchange_rate_wad"] = ex_rate
                    pq_fail1["gas_used"] = gas_used
                    pq_fail1["base_fee_wei"] = base_fee
                    pq_f1 = pq_fail1.copy
                if m1 == 1:
                    p_stat_si = w_fs[fsi]
                    f_leg_si = w_fs[fsi + 1]
                    l2_stat_si = w_fs[fsi + 2]
                    fsi += 3
                    l2_sf = w_ou[oui]
                    oui += 1
                    if (
                        p_stat_si is None
                        or not (0 <= p_stat_si < n_strs)
                        or l2_stat_si is None
                        or not (0 <= l2_stat_si < n_strs)
                        or (f_leg_si is not None and not (0 <= f_leg_si < n_strs))
                    ):
                        raise FastpathCallError(
                            "reth_joint_block compact wsteth leg2-failed invalid string table index"
                        )
                    f_leg = None if f_leg_si is None else strs[f_leg_si]
                    if f_leg is not None and f_leg not in failed_legs:
                        raise FastpathCallError(
                            "reth_joint_block compact wsteth leg2-failed entry invalid"
                        )
                    l2_fd = l2_f1()
                    l2_fd["reth_out_wei"] = reth_out
                    l2_fd["swap_fee_pips"] = l2_sf
                    l2_fd["status"] = strs[l2_stat_si]
                    pq1 = pq_f1()
                    pq1["reth_out_wei"] = reth_out
                    pq1["leg2"] = l2_fd
                    pq1["status"] = strs[p_stat_si]
                    pq1["failed_leg"] = f_leg
                elif m1 == 2:
                    p_stat_si = w_fs[fsi]
                    f_leg_si = w_fs[fsi + 1]
                    fsi += 2
                    if (
                        p_stat_si is None
                        or not (0 <= p_stat_si < n_strs)
                        or (f_leg_si is not None and not (0 <= f_leg_si < n_strs))
                    ):
                        raise FastpathCallError(
                            "reth_joint_block compact wsteth placeholder invalid string table index"
                        )
                    f_leg = None if f_leg_si is None else strs[f_leg_si]
                    if f_leg is not None and f_leg not in failed_legs:
                        raise FastpathCallError(
                            "reth_joint_block compact wsteth placeholder entry invalid"
                        )
                    pq1 = pq_f1()
                    pq1["reth_out_wei"] = reth_out
                    pq1["status"] = strs[p_stat_si]
                    pq1["failed_leg"] = f_leg
                elif m1 == 3:
                    p_stat_si = w_fs[fsi]
                    f_leg_si = w_fs[fsi + 1]
                    l2_stat_si = w_fs[fsi + 2]
                    l1_stat_si = w_fs[fsi + 3]
                    fsi += 4
                    l2_tc = w_u[ui]
                    l2_sg = w_u[ui + 1]
                    ui += 2
                    wst_i_opt = w_ou[oui]
                    l2_sf = w_ou[oui + 1]
                    l2_fs = w_ou[oui + 2]
                    l1_fee_opt = w_ou[oui + 3]
                    oui += 4
                    l2_ft = w_os[osi]
                    osi += 1
                    if (
                        p_stat_si is None
                        or not (0 <= p_stat_si < n_strs)
                        or l2_stat_si is None
                        or not (0 <= l2_stat_si < n_strs)
                        or l1_stat_si is None
                        or not (0 <= l1_stat_si < n_strs)
                        or (f_leg_si is not None and not (0 <= f_leg_si < n_strs))
                    ):
                        raise FastpathCallError(
                            "reth_joint_block compact wsteth leg1-failed invalid string table index"
                        )
                    f_leg = None if f_leg_si is None else strs[f_leg_si]
                    if (f_leg is not None and f_leg not in failed_legs) or wst_i_opt is None:
                        raise FastpathCallError(
                            "reth_joint_block compact wsteth leg1-failed entry invalid"
                        )
                    l1_fd = l1_copy()
                    l1_fd["wsteth_out_wei"] = wst_i_opt
                    l1_fd["eth_in_wei"] = None
                    l1_fd["fee_u64"] = l1_fee_opt
                    l1_fd["segments_used"] = 0
                    l1_fd["status"] = strs[l1_stat_si]
                    l2_fd2 = l2_c1()
                    l2_fd2["reth_out_wei"] = reth_out
                    l2_fd2["wsteth_in_wei"] = wst_i_opt
                    l2_fd2["swap_fee_pips"] = l2_sf
                    l2_fd2["ticks_crossed"] = l2_tc
                    l2_fd2["segments_used"] = l2_sg
                    l2_fd2["final_tick"] = l2_ft
                    l2_fd2["final_sqrt_price"] = l2_fs
                    l2_fd2["status"] = strs[l2_stat_si]
                    pq1 = pq_f1()
                    pq1["reth_out_wei"] = reth_out
                    pq1["wsteth_intermediate_wei"] = wst_i_opt
                    pq1["leg2_ticks_crossed"] = l2_tc
                    pq1["leg1"] = l1_fd
                    pq1["leg2"] = l2_fd2
                    pq1["status"] = strs[p_stat_si]
                    pq1["failed_leg"] = f_leg
                else:
                    raise FastpathCallError(
                        f"reth_joint_block compact wsteth invalid pool mode {m1}"
                    )

            if sel_enc == -1:
                sel_pid: str | None = None
                sel_ven: str | None = None
                sel_q: dict[str, Any] | None = None
                sel_eth: int | None = None
                sel_wst: int | None = None
            elif sel_enc == 0:
                sel_pid = p0_id
                sel_ven = p0_ven
                sel_q = pq0
                sel_eth = pq0["eth_in_wei"]
                sel_wst = pq0["wsteth_intermediate_wei"]
                if sel_eth is None or sel_wst is None:
                    raise FastpathCallError(
                        "reth_joint_block compact wsteth selected_slot points to unquoted pool"
                    )
            else:
                sel_pid = p1_id
                sel_ven = p1_ven
                sel_q = pq1
                sel_eth = pq1["eth_in_wei"]
                sel_wst = pq1["wsteth_intermediate_wei"]
                if sel_eth is None or sel_wst is None:
                    raise FastpathCallError(
                        "reth_joint_block compact wsteth selected_slot points to unquoted pool"
                    )

            if be_fl == -1:
                be_out: dict[str, Any] | None = None
            else:
                if (
                    not be_meta_ok
                    or sel_q is None
                    or sel_eth is None
                    or sel_q["gross_spread_wei"] is None
                ):
                    raise FastpathCallError("reth_joint_block compact wsteth gas_breakeven invalid")
                a_net = w_s[si]
                c_net = w_s[si + 1]
                si += 2
                a_be_bps = w_u[ui]
                c_be_bps = w_u[ui + 1]
                ui += 2
                be_d = be_copy()
                be_d["reth_out_wei"] = reth_out
                be_d["eth_in_wei"] = sel_eth
                be_d["gross_spread_wei"] = sel_q["gross_spread_wei"]
                be_d["atomic_net_before_bribe_wei"] = a_net
                be_d["competitor_net_before_bribe_wei"] = c_net
                be_d["atomic_breakeven_spread_bps"] = a_be_bps
                be_d["competitor_breakeven_spread_bps"] = c_be_bps
                be_d["atomic_profitable"] = (be_fl & 1) != 0
                be_d["competitor_profitable"] = (be_fl & 2) != 0
                be_out = be_d

            row_d = row_copy()
            row_d["reth_out_wei"] = reth_out
            row_d["selected_v4_pool_id"] = sel_pid
            row_d["selected_v4_venue"] = sel_ven
            row_d["eth_in_wei"] = sel_eth
            row_d["wsteth_intermediate_wei"] = sel_wst
            row_d["selected_quote"] = sel_q
            row_d["pool_quotes"] = {p0_id: pq0, p1_id: pq1}
            row_d["gas_breakeven"] = be_out
            row_d["quoted_pool_count"] = q_cnt
            row_d["status"] = strs[r_stat_si]
            out_rows_append(row_d)
    except IndexError as exc:
        raise FastpathCallError("reth_joint_block compact wsteth truncated flat buffer") from exc

    if (
        ui != _len(w_u)
        or oui != _len(w_ou)
        or si != _len(w_s)
        or osi != _len(w_os)
        or fsi != _len(w_fs)
    ):
        raise FastpathCallError("reth_joint_block compact wsteth flat buffer length mismatch")

    wsteth_two_hop: dict[str, Any] = {
        "schema": _WSTETH_TWO_HOP_SCHEMA,
        "eth_in_unit": eth_u,
        "wsteth_intermediate_unit": wst_u,
        "reth_out_unit": ret_u,
        "leg1_pool_id": l1_pid,
        "leg2_pool_ids": [p0_id, p1_id],
        "max_ticks": max_ticks,
        "results": out_rows,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }

    # 4. Decode arbiter (7-element flat tuple: [cands, xovers, a_decs, a_eu, a_es, a_ef, fam_x]).
    raw_arb = raw["arbiter"]
    if _type(raw_arb) is not _list or _len(raw_arb) != 7:
        raise FastpathCallError("reth_joint_block compact arbiter must be a 7-element list")
    raw_cands, raw_xovers, a_decs, a_eu, a_es, a_ef, raw_fam_x = raw_arb
    if (
        _type(raw_cands) is not _list
        or _type(raw_xovers) is not _list
        or _type(a_decs) is not _list
        or not a_decs
        or _type(a_eu) is not _list
        or _type(a_es) is not _list
        or _type(a_ef) is not _list
        or _type(raw_fam_x) is not _list
    ):
        raise FastpathCallError("reth_joint_block compact arbiter section types invalid")

    if _len(a_ef) % 2 != 0 or not (set(map(_type, a_ef)) <= _JB_INT_ONLY):
        raise FastpathCallError("reth_joint_block compact arbiter a_ef flag array invalid")
    if not (set(map(_type, a_eu)) <= _JB_INT_ONLY and (not a_eu or min(a_eu) >= 0)):
        a_eu = _jb_parse_u_list_slow(a_eu, "arb.a_eu")
    if not (set(map(_type, a_es)) <= _JB_INT_ONLY):
        a_es = _jb_parse_s_list_slow(a_es, "arb.a_es")

    joined_s = " ".join(strs)
    if (
        joined_s.isascii()
        and '"' not in joined_s
        and "\\" not in joined_s
        and joined_s.isprintable()
    ):
        str_jsons = [f'"{s}"' for s in strs]
    else:
        encode = _CANONICAL_JSON_ENCODER.encode
        str_jsons = [
            f'"{s}"'
            if (s.isascii() and '"' not in s and "\\" not in s and s.isprintable())
            else _str(encode(s))
            for s in strs
        ]

    families = _RETH_ARBITER_ROUTE_FAMILIES
    tiers = _RETH_ARBITER_PATH_TIERS
    cand_tmpl_copy = _JB_CAND_TMPL.copy
    eval_tmpl_copy = _JB_EVAL_TMPL.copy

    candidates: list[dict[str, Any]] = []
    # Per-candidate hot tuple:
    # (eval_copy, h_tt1, h_tf1, cand_j, erg, f_gs_inv, fp, fpids, ftail_clean, ftail, fam_j, rid_j)
    cand_hot: list[tuple[Any, str, str, str, int, str, str, str, str, str, str, str]] = []
    for idx, rc in enumerate(raw_cands):
        if _type(rc) is not _list or _len(rc) != 17:
            raise FastpathCallError(
                f"reth_joint_block compact arbiter.candidates[{idx}] must be a 17-element list"
            )
        (
            rid_si,
            rfam_si,
            ptier_si,
            ven_si,
            pid_sis,
            c_eth_in,
            gas_u,
            c_bribe,
            c_extra,
            c_opp,
            wp,
            rp,
            rg,
            erg,
            c_req_inv,
            c_gs,
            c_inv_ok,
        ) = rc
        if (
            _type(rid_si) is not _int
            or not (0 <= rid_si < n_strs)
            or _type(rfam_si) is not _int
            or not (0 <= rfam_si < n_strs)
            or _type(ptier_si) is not _int
            or not (0 <= ptier_si < n_strs)
            or _type(ven_si) is not _int
            or not (0 <= ven_si < n_strs)
            or _type(pid_sis) is not _list
        ):
            raise FastpathCallError(
                f"reth_joint_block compact arbiter.candidates[{idx}] invalid string table index"
            )
        rid = strs[rid_si]
        rfam = strs[rfam_si]
        ptier = strs[ptier_si]
        ven = strs[ven_si]
        if (
            rfam not in families
            or ptier not in tiers
            or _type(gas_u) is not _int
            or gas_u < 1
            or _type(wp) is not _int
            or wp < 0
            or _type(rp) is not _int
            or rp < 0
            or _type(rg) is not _int
            or rg < 0
            or _type(erg) is not _int
            or erg < 0
            or _type(c_inv_ok) is not _bool
        ):
            raise FastpathCallError(
                f"reth_joint_block compact arbiter.candidates[{idx}] scalar/enum check failed"
            )
        if (
            _type(c_eth_in) is not _int
            or c_eth_in < 0
            or _type(c_bribe) is not _int
            or c_bribe < 0
            or _type(c_extra) is not _int
            or c_extra < 0
            or _type(c_opp) is not _int
            or c_opp < 0
            or _type(c_req_inv) is not _int
            or c_req_inv < 0
            or _type(c_gs) is not _int
        ):
            c_eth_in = _jb_cu_slow(c_eth_in, f"candidates[{idx}].eth_in_wei")
            c_bribe = _jb_cu_slow(c_bribe, f"candidates[{idx}].bribe_wei")
            c_extra = _jb_cu_slow(c_extra, f"candidates[{idx}].extra_cost_wei")
            c_opp = _jb_cu_slow(c_opp, f"candidates[{idx}].opportunity_cost_wei")
            c_req_inv = _jb_cu_slow(c_req_inv, f"candidates[{idx}].requires_inventory_reth_wei")
            c_gs = _jb_cs_slow(c_gs, f"candidates[{idx}].gross_spread_wei")

        pids: list[str] = []
        pid_js: list[str] = []
        for pi in pid_sis:
            if _type(pi) is not _int or not (0 <= pi < n_strs):
                raise FastpathCallError(
                    f"reth_joint_block compact arbiter.candidates[{idx}].pool_ids "
                    f"invalid string table index: {pi!r}"
                )
            pids.append(strs[pi])
            pid_js.append(str_jsons[pi])

        cand_d = cand_tmpl_copy()
        cand_d["route_id"] = rid
        cand_d["route_family"] = rfam
        cand_d["path_tier"] = ptier
        cand_d["venue"] = ven
        cand_d["pool_ids"] = pids
        cand_d["reth_burn_wei"] = probe_wei
        cand_d["eth_in_wei"] = c_eth_in
        cand_d["gas_used"] = gas_u
        cand_d["bribe_wei"] = c_bribe
        cand_d["extra_cost_wei"] = c_extra
        cand_d["opportunity_cost_wei"] = c_opp
        cand_d["win_prob_bps"] = wp
        cand_d["revert_prob_bps"] = rp
        cand_d["revert_gas_used"] = rg
        cand_d["effective_revert_gas_used"] = erg
        cand_d["requires_inventory_reth_wei"] = c_req_inv
        candidates.append(cand_d)

        eval_base = eval_tmpl_copy()
        eval_base["route_id"] = rid
        eval_base["route_family"] = rfam
        eval_base["path_tier"] = ptier
        eval_base["venue"] = ven
        eval_base["pool_ids"] = pids
        eval_base["candidate"] = cand_d
        eval_base["eth_redeemed_wei"] = eth_red
        eval_base["gross_spread_wei"] = c_gs
        eval_base["effective_revert_gas_used"] = erg
        eval_base["inventory_ok"] = c_inv_ok

        n_pids = _len(pid_js)
        pids_j = (
            "[]" if n_pids == 0 else (f"[{pid_js[0]}]" if n_pids == 1 else f"[{','.join(pid_js)}]")
        )
        rid_j = str_jsons[rid_si]
        ven_j = str_jsons[ven_si]
        cand_j = (
            f'{{"bribe_wei":{c_bribe},'
            f'"effective_revert_gas_used":{erg},'
            f'"eth_in_wei":{c_eth_in},'
            f'"extra_cost_wei":{c_extra},'
            f'"gas_used":{gas_u},'
            f'"opportunity_cost_wei":{c_opp},'
            f'"path_tier":"{ptier}",'
            f'"pool_ids":{pids_j},'
            f'"requires_inventory_reth_wei":{c_req_inv},'
            f'"reth_burn_wei":{probe_wei},'
            f'"revert_gas_used":{rg},'
            f'"revert_prob_bps":{rp},'
            f'"route_family":"{rfam}",'
            f'"route_id":{rid_j},'
            f'"venue":{ven_j},'
            f'"win_prob_bps":{wp}}}'
        )
        h_pre = (
            f'{{"bribe_within_policy_cap":true,"candidate":{cand_j},'
            f'"effective_revert_gas_used":{erg},"eligible":'
        )
        h_tt1 = (
            f'{h_pre}true,"eth_redeemed_wei":{eth_red},"ev_exact":{{"denominator":1,"numerator":'
        )
        h_tf1 = (
            f'{h_pre}false,"eth_redeemed_wei":{eth_red},"ev_exact":{{"denominator":1,"numerator":'
        )
        ftail = f',"route_family":"{rfam}","route_id":{rid_j},"venue":{ven_j}}}'
        cand_hot.append(
            (
                eval_base.copy,
                h_tt1,
                h_tf1,
                cand_j,
                erg,
                (
                    f',"gross_spread_wei":{c_gs},'
                    f'"inventory_ok":{"true" if c_inv_ok else "false"},'
                    f'"max_bid_capacity_wei":'
                ),
                f',"path_tier":"{ptier}","policy_max_bribe_wei":',
                f',"pool_ids":{pids_j},"raw_max_bid_capacity_wei":',
                f',"rejection_reason":null,"revert_gas_cost_wei":0{ftail}',
                ftail,
                f'"{rfam}"',
                rid_j,
            )
        )
    n_cands = _len(cand_hot)

    # Decode interned crossovers table ONCE.
    xover_dicts: list[dict[str, Any]] = []
    xover_jsons: list[str] = []
    for xrow in raw_xovers:
        xd, xj = _jb_decode_xover(xrow, strs, str_jsons, n_strs)
        xover_dicts.append(xd)
        xover_jsons.append(xj)
    n_xovers = _len(xover_dicts)

    dec_base = _JB_DEC_TMPL.copy()
    dec_base["block_number"] = bn
    dec_base["block_hash"] = bh
    dec_base["collateral_epoch_id"] = epoch_id
    dec_base["reth_burn_wei"] = probe_wei
    dec_base["exchange_rate_wad"] = rate_wad
    dec_base["inventory_reth_wei"] = inv_wei
    dec_base["min_net_profit_wei"] = minp_wei
    dec_base["max_bribe_share_bps"] = max_bps
    dec_base["eth_redeemed_wei"] = eth_red
    dec_copy = dec_base.copy

    sha256 = hashlib.sha256
    meta_prefix = (
        f'"block_hash":{str_jsons[bh_si]},'
        f'"block_number":{bn},'
        f'"collateral_epoch_id":{str_jsons[epoch_si]},'
        f'"counts_toward_direct_5bps_gate":false,'
        f'"eth_redeemed_wei":{eth_red},'
        f'"exchange_rate_wad":{rate_wad},'
        f'"execution_eligible":false,'
    )
    meta_mid = (
        f'"inventory_reth_wei":{inv_wei},'
        f'"max_bribe_share_bps":{max_bps},'
        f'"min_net_profit_wei":{minp_wei},'
        f'"promotion_evaluated":false,'
    )
    meta_tail = f'"release_permitted":false,"reth_burn_wei":{probe_wei},'
    schema_mid = f',"schema":"{_RETH_ARBITER_DECISION_SCHEMA}","selected":'

    # Fused flat decision decode + cryptographic SHA-256 verification across primary + stress.
    eui = 0
    esi = 0
    efi = 0
    decoded_decs: list[dict[str, Any]] = []
    try:
        for dec_idx, drow in enumerate(a_decs):
            if _type(drow) is not _list or _len(drow) != 5:
                raise FastpathCallError(
                    "reth_joint_block compact arbiter decision must be a 5-element list"
                )
            bf_d, n_elig, n_rej, r_xover_idx, d_sha = drow
            if _type(n_elig) is not _int or n_elig < 0 or _type(n_rej) is not _int or n_rej < 0:
                raise FastpathCallError("reth_joint_block compact arbiter decision counts invalid")
            if _type(d_sha) is not _str or not d_sha:
                prefix = "decision" if dec_idx == 0 else f"stress_regimes[{dec_idx - 1}]"
                raise FastpathCallError(
                    f"reth_joint_block FFI response {prefix} has invalid decision_sha256: {d_sha!r}"
                )
            if _type(bf_d) is not _int or bf_d < 0:
                bf_d = _jb_cu_slow(bf_d, "decision.base_fee_wei")
            if dec_idx == 0 and bf_d != bf_wei:
                raise FastpathCallError(
                    "reth_joint_block FFI response decision metadata disagrees with root context"
                )

            ranked: list[dict[str, Any]] = []
            ranked_jsons: list[str] = []
            ranked_append = ranked.append
            rjs_append = ranked_jsons.append
            sel_c_idx = -1
            for k in range(n_elig):
                fl = a_ef[efi]
                rej_enc = a_ef[efi + 1]
                efi += 2
                if fl == 7 and rej_enc == -1:
                    c_idx = a_eu[eui]
                    gc = a_eu[eui + 1]
                    rmb = a_eu[eui + 2]
                    pmb = a_eu[eui + 3]
                    eui += 4
                    nab = a_es[esi]
                    esi += 1
                    if c_idx >= n_cands:
                        raise FastpathCallError(
                            f"reth_joint_block compact eval candidate index out of range: {c_idx}"
                        )
                    if k == 0:
                        sel_c_idx = c_idx
                    (
                        ev_copy,
                        h_tt1,
                        _,
                        _,
                        _,
                        f_gs_inv,
                        frag_path,
                        frag_pids,
                        ftail_clean,
                        _,
                        _,
                        _,
                    ) = cand_hot[c_idx]
                    ev_d = ev_copy()
                    ev_d["gas_cost_wei"] = gc
                    ev_d["net_before_bribe_wei"] = nab
                    ev_d["net_after_bribe_wei"] = nab
                    ev_d["raw_max_bid_capacity_wei"] = rmb
                    ev_d["policy_max_bribe_wei"] = pmb
                    ev_d["max_bid_capacity_wei"] = rmb
                    ev_d["ev_exact"] = {"numerator": nab, "denominator": 1}
                    ev_d["ev_floor_wei"] = nab
                    ranked_append(ev_d)
                    nab_s = _str(nab)
                    rmb_s = _str(rmb)
                    rjs_append(
                        f'{h_tt1}{nab_s}}},"ev_floor_wei":{nab_s},"gas_cost_wei":{gc}'
                        f'{f_gs_inv}{rmb_s},"net_after_bribe_wei":{nab_s},"net_before_bribe_wei":{nab_s}'
                        f"{frag_path}{pmb}{frag_pids}{rmb_s}{ftail_clean}"
                    )
                else:
                    if fl < 0 or fl > 7:
                        raise FastpathCallError(
                            f"reth_joint_block compact eval invalid flags: {fl}"
                        )
                    if rej_enc == -1:
                        rej: str | None = None
                        rej_j = "null"
                    elif 0 <= rej_enc < n_strs:
                        rej = strs[rej_enc]
                        rej_j = str_jsons[rej_enc]
                    else:
                        raise FastpathCallError(
                            f"reth_joint_block compact eval rejection_reason "
                            f"invalid string table index: {rej_enc!r}"
                        )
                    bcap = (fl & 1) != 0
                    elig = (fl & 2) != 0
                    if (fl & 4) != 0:
                        c_idx = a_eu[eui]
                        gc = a_eu[eui + 1]
                        rmb = a_eu[eui + 2]
                        pmb = a_eu[eui + 3]
                        eui += 4
                        rgc = 0
                        evd = 1
                        nab = a_es[esi]
                        esi += 1
                        nbb = nab
                        evn = nab
                        evf = nab
                    else:
                        c_idx = a_eu[eui]
                        gc = a_eu[eui + 1]
                        rmb = a_eu[eui + 2]
                        pmb = a_eu[eui + 3]
                        rgc = a_eu[eui + 4]
                        evd = a_eu[eui + 5]
                        eui += 6
                        nbb = a_es[esi]
                        nab = a_es[esi + 1]
                        evn = a_es[esi + 2]
                        evf = a_es[esi + 3]
                        esi += 4
                        if evd <= 0:
                            raise FastpathCallError(
                                "reth_joint_block compact ev_exact.denominator must be > 0"
                            )
                    if c_idx >= n_cands:
                        raise FastpathCallError(
                            f"reth_joint_block compact eval candidate index out of range: {c_idx}"
                        )
                    if k == 0:
                        sel_c_idx = c_idx
                    (
                        ev_copy,
                        _,
                        _,
                        cand_j,
                        erg,
                        f_gs_inv,
                        frag_path,
                        frag_pids,
                        _,
                        frag_tail,
                        _,
                        _,
                    ) = cand_hot[c_idx]
                    ev_d = ev_copy()
                    ev_d["gas_cost_wei"] = gc
                    ev_d["net_before_bribe_wei"] = nbb
                    ev_d["net_after_bribe_wei"] = nab
                    ev_d["raw_max_bid_capacity_wei"] = rmb
                    ev_d["policy_max_bribe_wei"] = pmb
                    ev_d["max_bid_capacity_wei"] = rmb
                    ev_d["bribe_within_policy_cap"] = bcap
                    ev_d["revert_gas_cost_wei"] = rgc
                    ev_d["ev_exact"] = {"numerator": evn, "denominator": evd}
                    ev_d["ev_floor_wei"] = evf
                    ev_d["eligible"] = elig
                    ev_d["rejection_reason"] = rej
                    ranked_append(ev_d)
                    rmb_s = _str(rmb)
                    rjs_append(
                        f'{{"bribe_within_policy_cap":{"true" if bcap else "false"},'
                        f'"candidate":{cand_j},"effective_revert_gas_used":{erg},'
                        f'"eligible":{"true" if elig else "false"},"eth_redeemed_wei":{eth_red},'
                        f'"ev_exact":{{"denominator":{evd},"numerator":{evn}}},'
                        f'"ev_floor_wei":{evf},"gas_cost_wei":{gc}'
                        f'{f_gs_inv}{rmb_s},"net_after_bribe_wei":{nab},"net_before_bribe_wei":{nbb}'
                        f'{frag_path}{pmb}{frag_pids}{rmb_s},"rejection_reason":{rej_j},'
                        f'"revert_gas_cost_wei":{rgc}{frag_tail}'
                    )

            rejected: list[dict[str, Any]] = []
            rej_jsons: list[str] = []
            rej_append = rejected.append
            rejs_append = rej_jsons.append
            for _ in range(n_rej):
                fl = a_ef[efi]
                rej_enc = a_ef[efi + 1]
                efi += 2
                if fl == 5 and 0 <= rej_enc < n_strs:
                    c_idx = a_eu[eui]
                    gc = a_eu[eui + 1]
                    rmb = a_eu[eui + 2]
                    pmb = a_eu[eui + 3]
                    eui += 4
                    nab = a_es[esi]
                    esi += 1
                    if c_idx >= n_cands:
                        raise FastpathCallError(
                            f"reth_joint_block compact eval candidate index out of range: {c_idx}"
                        )
                    (
                        ev_copy,
                        _,
                        h_tf1,
                        _,
                        _,
                        f_gs_inv,
                        frag_path,
                        frag_pids,
                        _,
                        frag_tail,
                        _,
                        _,
                    ) = cand_hot[c_idx]
                    ev_d = ev_copy()
                    ev_d["gas_cost_wei"] = gc
                    ev_d["net_before_bribe_wei"] = nab
                    ev_d["net_after_bribe_wei"] = nab
                    ev_d["raw_max_bid_capacity_wei"] = rmb
                    ev_d["policy_max_bribe_wei"] = pmb
                    ev_d["max_bid_capacity_wei"] = rmb
                    ev_d["ev_exact"] = {"numerator": nab, "denominator": 1}
                    ev_d["ev_floor_wei"] = nab
                    ev_d["eligible"] = False
                    ev_d["rejection_reason"] = strs[rej_enc]
                    rej_append(ev_d)
                    nab_s = _str(nab)
                    rmb_s = _str(rmb)
                    rejs_append(
                        f'{h_tf1}{nab_s}}},"ev_floor_wei":{nab_s},"gas_cost_wei":{gc}'
                        f'{f_gs_inv}{rmb_s},"net_after_bribe_wei":{nab_s},"net_before_bribe_wei":{nab_s}'
                        f'{frag_path}{pmb}{frag_pids}{rmb_s},"rejection_reason":{str_jsons[rej_enc]},'
                        f'"revert_gas_cost_wei":0{frag_tail}'
                    )
                else:
                    if fl < 0 or fl > 7:
                        raise FastpathCallError(
                            f"reth_joint_block compact eval invalid flags: {fl}"
                        )
                    if rej_enc == -1:
                        rej = None
                        rej_j = "null"
                    elif 0 <= rej_enc < n_strs:
                        rej = strs[rej_enc]
                        rej_j = str_jsons[rej_enc]
                    else:
                        raise FastpathCallError(
                            f"reth_joint_block compact eval rejection_reason "
                            f"invalid string table index: {rej_enc!r}"
                        )
                    bcap = (fl & 1) != 0
                    elig = (fl & 2) != 0
                    if (fl & 4) != 0:
                        c_idx = a_eu[eui]
                        gc = a_eu[eui + 1]
                        rmb = a_eu[eui + 2]
                        pmb = a_eu[eui + 3]
                        eui += 4
                        rgc = 0
                        evd = 1
                        nab = a_es[esi]
                        esi += 1
                        nbb = nab
                        evn = nab
                        evf = nab
                    else:
                        c_idx = a_eu[eui]
                        gc = a_eu[eui + 1]
                        rmb = a_eu[eui + 2]
                        pmb = a_eu[eui + 3]
                        rgc = a_eu[eui + 4]
                        evd = a_eu[eui + 5]
                        eui += 6
                        nbb = a_es[esi]
                        nab = a_es[esi + 1]
                        evn = a_es[esi + 2]
                        evf = a_es[esi + 3]
                        esi += 4
                        if evd <= 0:
                            raise FastpathCallError(
                                "reth_joint_block compact ev_exact.denominator must be > 0"
                            )
                    if c_idx >= n_cands:
                        raise FastpathCallError(
                            f"reth_joint_block compact eval candidate index out of range: {c_idx}"
                        )
                    (
                        ev_copy,
                        _,
                        _,
                        cand_j,
                        erg,
                        f_gs_inv,
                        frag_path,
                        frag_pids,
                        _,
                        frag_tail,
                        _,
                        _,
                    ) = cand_hot[c_idx]
                    ev_d = ev_copy()
                    ev_d["gas_cost_wei"] = gc
                    ev_d["net_before_bribe_wei"] = nbb
                    ev_d["net_after_bribe_wei"] = nab
                    ev_d["raw_max_bid_capacity_wei"] = rmb
                    ev_d["policy_max_bribe_wei"] = pmb
                    ev_d["max_bid_capacity_wei"] = rmb
                    ev_d["bribe_within_policy_cap"] = bcap
                    ev_d["revert_gas_cost_wei"] = rgc
                    ev_d["ev_exact"] = {"numerator": evn, "denominator": evd}
                    ev_d["ev_floor_wei"] = evf
                    ev_d["eligible"] = elig
                    ev_d["rejection_reason"] = rej
                    rej_append(ev_d)
                    rmb_s = _str(rmb)
                    rejs_append(
                        f'{{"bribe_within_policy_cap":{"true" if bcap else "false"},'
                        f'"candidate":{cand_j},"effective_revert_gas_used":{erg},'
                        f'"eligible":{"true" if elig else "false"},"eth_redeemed_wei":{eth_red},'
                        f'"ev_exact":{{"denominator":{evd},"numerator":{evn}}},'
                        f'"ev_floor_wei":{evf},"gas_cost_wei":{gc}'
                        f'{f_gs_inv}{rmb_s},"net_after_bribe_wei":{nab},"net_before_bribe_wei":{nbb}'
                        f'{frag_path}{pmb}{frag_pids}{rmb_s},"rejection_reason":{rej_j},'
                        f'"revert_gas_cost_wei":{rgc}{frag_tail}'
                    )

            if ranked:
                sel_row = ranked[0]
                selected: dict[str, Any] | None = sel_row
                has_elig_s = "true"
                sel_j = ranked_jsons[0]
                sel_hot = cand_hot[sel_c_idx]
                sel_fam_j = sel_hot[10]
                sel_rid_j = sel_hot[11]
                sel_rid = sel_row["route_id"]
                sel_rfam = sel_row["route_family"]
            else:
                selected = None
                has_elig_s = "false"
                sel_j = "null"
                sel_fam_j = "null"
                sel_rid_j = "null"
                sel_rid = None
                sel_rfam = None

            if r_xover_idx is None:
                rx_d: dict[str, Any] | None = None
                rx_j = "null"
            elif _type(r_xover_idx) is _int and 0 <= r_xover_idx < n_xovers:
                base_xd = xover_dicts[r_xover_idx]
                rx_d = base_xd.copy()
                ce_orig = base_xd["crossover_exact_wei"]
                if ce_orig is not None:
                    rx_d["crossover_exact_wei"] = ce_orig.copy()
                rx_j = xover_jsons[r_xover_idx]
            else:
                raise FastpathCallError(
                    f"reth_joint_block compact decision invalid crossover table index: "
                    f"{r_xover_idx!r}"
                )

            canonical_str = (
                f'{{"base_fee_wei":{bf_d},'
                f"{meta_prefix}"
                f'"has_eligible_route":{has_elig_s},'
                f"{meta_mid}"
                f'"ranked_eligible":[{",".join(ranked_jsons)}],'
                f'"rejected":[{",".join(rej_jsons)}],'
                f"{meta_tail}"
                f'"runner_up_crossover":{rx_j}'
                f"{schema_mid}{sel_j},"
                f'"selected_route_family":{sel_fam_j},'
                f'"selected_route_id":{sel_rid_j}}}'
            )
            if sha256(canonical_str.encode("utf-8")).hexdigest() != d_sha:
                prefix = "decision" if dec_idx == 0 else f"stress_regimes[{dec_idx - 1}]"
                if _LIFECYCLE_SHA256_RE.fullmatch(d_sha) is None:
                    raise FastpathCallError(
                        f"reth_joint_block FFI response {prefix} "
                        f"has invalid decision_sha256: {d_sha!r}"
                    )
                raise FastpathCallError(
                    f"reth_joint_block FFI response {prefix} decision_sha256 verification failed"
                )

            dec_d = dec_copy()
            dec_d["base_fee_wei"] = bf_d
            dec_d["has_eligible_route"] = selected is not None
            dec_d["selected_route_id"] = sel_rid
            dec_d["selected_route_family"] = sel_rfam
            dec_d["selected"] = selected
            dec_d["ranked_eligible"] = ranked
            dec_d["rejected"] = rejected
            dec_d["runner_up_crossover"] = rx_d
            dec_d["decision_sha256"] = d_sha
            decoded_decs.append(dec_d)
    except IndexError as exc:
        raise FastpathCallError("reth_joint_block compact arbiter truncated flat buffer") from exc

    if eui != _len(a_eu) or esi != _len(a_es) or efi != _len(a_ef):
        raise FastpathCallError("reth_joint_block compact arbiter flat buffer length mismatch")

    decision = decoded_decs[0]
    stress_regimes = decoded_decs[1:]

    family_crossovers: dict[str, dict[str, Any]] = {}
    for entry in raw_fam_x:
        if _type(entry) is not _list or _len(entry) != 2:
            raise FastpathCallError(
                "reth_joint_block compact family_crossovers entry must be a 2-element list"
            )
        pk_si, x_idx = entry
        if _type(pk_si) is not _int or not (0 <= pk_si < n_strs):
            raise FastpathCallError(
                f"reth_joint_block compact family_crossovers invalid string table index: {pk_si!r}"
            )
        if _type(x_idx) is not _int or not (0 <= x_idx < n_xovers):
            raise FastpathCallError(
                f"reth_joint_block compact family_crossovers "
                f"invalid crossover table index: {x_idx!r}"
            )
        pk = strs[pk_si]
        if pk in family_crossovers:
            raise FastpathCallError(
                f"reth_joint_block compact duplicate family_crossovers key: {pk!r}"
            )
        base_fx = xover_dicts[x_idx]
        fx_d = base_fx.copy()
        ce_fx = base_fx["crossover_exact_wei"]
        if ce_fx is not None:
            fx_d["crossover_exact_wei"] = ce_fx.copy()
        family_crossovers[pk] = fx_d

    # 5. Decode lifecycle_adjusted_pool_ids.
    raw_adj = raw["lifecycle_adjusted_pool_ids"]
    if _type(raw_adj) is not _list:
        raise FastpathCallError(
            "reth_joint_block compact lifecycle_adjusted_pool_ids must be a list"
        )
    adjusted_ids: list[str] = []
    for idx, pid_si in enumerate(raw_adj):
        if _type(pid_si) is not _int or not (0 <= pid_si < n_strs):
            raise FastpathCallError(
                f"reth_joint_block compact lifecycle_adjusted_pool_ids[{idx}] "
                f"invalid string table index: {pid_si!r}"
            )
        adjusted_ids.append(strs[pid_si])

    return {
        "schema": _RETH_JOINT_BLOCK_SCHEMA,
        "block_number": bn,
        "block_hash": bh,
        "collateral_epoch_id": epoch_id,
        "probe_size_reth_wei": probe_wei,
        "exchange_rate_wad": rate_wad,
        "base_fee_wei": bf_wei,
        "inventory_reth_wei": inv_wei,
        "inventory_refill_cost_bps": refill_bps,
        "min_net_profit_wei": minp_wei,
        "max_bribe_share_bps": max_bps,
        "direct_quotes": direct_quotes,
        "wsteth_two_hop": wsteth_two_hop,
        "candidates": candidates,
        "decision": decision,
        "stress_regimes": stress_regimes,
        "family_crossovers": family_crossovers,
        "lifecycle_adjusted_pool_ids": adjusted_ids,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _decode_reth_joint_block_verdict(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode and strictly validate a hot-path `oasis.rust-reth-joint-block-verdict.v1` payload.

    Enforces exact keys at every level, fail-closed authority flags, strict non-float/non-bool
    integer types (with canonical base-10 string fallback), lowercase 64-hex `decision_sha256`
    format, winner/quote/stress/crossover consistency invariants, and zero extra allocations on
    the native-integer hot path.
    """
    _type = type
    _len = len
    _dict = dict
    _list = list
    _str = str
    _int = int
    _bool = bool
    sha_match = _LIFECYCLE_SHA256_RE.fullmatch
    hex32_match = _HEX32_LOWER_RE.fullmatch
    families = _RETH_ARBITER_ROUTE_FAMILIES
    tiers = _RETH_ARBITER_PATH_TIERS

    if _type(raw) is not _dict and not isinstance(raw, Mapping):
        raise FastpathCallError("reth_joint_block verdict FFI response must be a JSON object")
    if _len(raw) != 15 or not _RETH_JOINT_BLOCK_VERDICT_ROOT_KEYS.issuperset(raw):
        _require_joint_block_exact_keys(raw, _RETH_JOINT_BLOCK_VERDICT_ROOT_KEYS, "verdict.root")
    if (
        raw["execution_eligible"] is not False
        or raw["release_permitted"] is not False
        or raw["promotion_evaluated"] is not False
        or raw["counts_toward_direct_5bps_gate"] is not False
    ):
        _require_joint_block_isolation_flags(raw, "verdict.root")
    if raw["schema"] != _RETH_JOINT_BLOCK_VERDICT_SCHEMA:
        raise FastpathCallError(
            f"reth_joint_block verdict schema must be {_RETH_JOINT_BLOCK_VERDICT_SCHEMA!r}, "
            f"got {raw['schema']!r}"
        )

    mutated = _type(raw) is not _dict
    chain_id = raw["chain_id"]
    if _type(chain_id) is not _int or chain_id != 1:
        raise FastpathCallError(f"reth_joint_block verdict chain_id must be 1, got {chain_id!r}")
    block_number = raw["block_number"]
    if _type(block_number) is not _int or block_number < 0:
        raise FastpathCallError(
            f"reth_joint_block verdict block_number must be non-negative int, got {block_number!r}"
        )
    base_fee_wei = raw["base_fee_wei"]
    if _type(base_fee_wei) is not _int or base_fee_wei < 0:
        base_fee_wei = _jb_cu_slow(base_fee_wei, "verdict.base_fee_wei")
        mutated = True
    probe_size_reth_wei = raw["probe_size_reth_wei"]
    if _type(probe_size_reth_wei) is not _int or probe_size_reth_wei <= 0:
        probe_size_reth_wei = _jb_cu_slow(probe_size_reth_wei, "verdict.probe_size_reth_wei")
        if probe_size_reth_wei <= 0:
            raise FastpathCallError("reth_joint_block verdict probe_size_reth_wei must be >= 1")
        mutated = True
    decision_sha256 = raw["decision_sha256"]
    if _type(decision_sha256) is not _str or sha_match(decision_sha256) is None:
        raise FastpathCallError(
            f"reth_joint_block verdict has invalid decision_sha256: {decision_sha256!r}"
        )
    has_winner = raw["has_winner"]
    if _type(has_winner) is not _bool:
        raise FastpathCallError(
            f"reth_joint_block verdict has_winner must be bool, got {has_winner!r}"
        )

    # 1. Validate winner.
    raw_winner = raw["winner"]
    winner_out: dict[str, Any] | None
    if not has_winner:
        if raw_winner is not None:
            raise FastpathCallError(
                "reth_joint_block verdict winner must be null when has_winner is False"
            )
        winner_out = None
    else:
        if _type(raw_winner) is not _dict and not isinstance(raw_winner, Mapping):
            raise FastpathCallError(
                "reth_joint_block verdict winner must be a JSON object when has_winner is True"
            )
        if _len(raw_winner) != 12 or not _RETH_JOINT_BLOCK_VERDICT_WINNER_KEYS.issuperset(
            raw_winner
        ):
            _require_joint_block_exact_keys(
                raw_winner, _RETH_JOINT_BLOCK_VERDICT_WINNER_KEYS, "verdict.winner"
            )
        w_fam = raw_winner["route_family"]
        w_rid = raw_winner["route_id"]
        w_ven = raw_winner["venue"]
        w_tier = raw_winner["path_tier"]
        w_elig = raw_winner["is_eligible"]
        w_cal = raw_winner["lifecycle_calibrated"]
        if (
            _type(w_fam) is not _str
            or w_fam not in families
            or _type(w_rid) is not _str
            or not w_rid
            or _type(w_ven) is not _str
            or not w_ven
            or _type(w_tier) is not _str
            or w_tier not in tiers
            or w_elig is not True
            or _type(w_cal) is not _bool
        ):
            raise FastpathCallError("reth_joint_block verdict winner metadata check failed")
        w_gross = raw_winner["gross_profit_wei"]
        w_gas = raw_winner["gas_cost_wei"]
        w_net = raw_winner["expected_net_profit_wei"]
        w_cap = raw_winner["max_bid_capacity_wei"]
        w_bribe = raw_winner["policy_max_bribe_wei"]
        w_est_gas = raw_winner["estimated_gas"]
        if (
            _type(w_gross) is _int
            and _type(w_gas) is _int
            and w_gas >= 0
            and _type(w_net) is _int
            and _type(w_cap) is _int
            and w_cap >= 0
            and _type(w_bribe) is _int
            and w_bribe >= 0
            and _type(w_est_gas) is _int
            and w_est_gas > 0
            and _type(raw_winner) is _dict
        ):
            winner_out = raw_winner
        else:
            w_gross = _jb_cs_slow(w_gross, "verdict.winner.gross_profit_wei")
            w_gas = _jb_cu_slow(w_gas, "verdict.winner.gas_cost_wei")
            w_net = _jb_cs_slow(w_net, "verdict.winner.expected_net_profit_wei")
            w_cap = _jb_cu_slow(w_cap, "verdict.winner.max_bid_capacity_wei")
            w_bribe = _jb_cu_slow(w_bribe, "verdict.winner.policy_max_bribe_wei")
            w_est_gas = _jb_cu_slow(w_est_gas, "verdict.winner.estimated_gas")
            if w_est_gas <= 0:
                raise FastpathCallError("reth_joint_block verdict winner.estimated_gas must be > 0")
            winner_out = {
                "route_family": w_fam,
                "route_id": w_rid,
                "venue": w_ven,
                "path_tier": w_tier,
                "gross_profit_wei": w_gross,
                "gas_cost_wei": w_gas,
                "expected_net_profit_wei": w_net,
                "max_bid_capacity_wei": w_cap,
                "policy_max_bribe_wei": w_bribe,
                "estimated_gas": w_est_gas,
                "is_eligible": True,
                "lifecycle_calibrated": w_cal,
            }
            mutated = True

    # 2. Validate winning_quote.
    raw_wq = raw["winning_quote"]
    if _type(raw_wq) is not _dict and not isinstance(raw_wq, Mapping):
        raise FastpathCallError("reth_joint_block verdict winning_quote must be a JSON object")
    if _len(raw_wq) != 7 or not _RETH_JOINT_BLOCK_VERDICT_QUOTE_KEYS.issuperset(raw_wq):
        _require_joint_block_exact_keys(
            raw_wq, _RETH_JOINT_BLOCK_VERDICT_QUOTE_KEYS, "verdict.winning_quote"
        )
    wq_dpid = raw_wq["direct_best_pool_id"]
    wq_deth = raw_wq["direct_best_eth_in_wei"]
    wq_dcnt = raw_wq["direct_pools_quoted"]
    wq_2eth = raw_wq["two_hop_probe_eth_in_wei"]
    wq_2wst = raw_wq["two_hop_probe_wsteth_wei"]
    wq_2cnt = raw_wq["two_hop_rungs_quoted"]
    wq_red = raw_wq["eth_redeemed_wei"]

    if _type(wq_dcnt) is not _int or wq_dcnt < 0 or _type(wq_2cnt) is not _int or wq_2cnt < 0:
        raise FastpathCallError("reth_joint_block verdict winning_quote counts must be >= 0 int")
    wq_mut = _type(raw_wq) is not _dict
    if wq_dcnt == 0:
        if wq_dpid is not None or wq_deth is not None:
            raise FastpathCallError(
                "reth_joint_block verdict winning_quote direct fields must be null when 0 quoted"
            )
    else:
        if _type(wq_dpid) is not _str or hex32_match(wq_dpid) is None:
            raise FastpathCallError(
                f"reth_joint_block verdict winning_quote.direct_best_pool_id invalid: {wq_dpid!r}"
            )
        if _type(wq_deth) is not _int or wq_deth <= 0:
            wq_deth = _jb_cu_slow(wq_deth, "verdict.winning_quote.direct_best_eth_in_wei")
            if wq_deth <= 0:
                raise FastpathCallError(
                    "reth_joint_block verdict winning_quote.direct_best_eth_in_wei must be >= 1"
                )
            wq_mut = True

    if wq_2eth is None and wq_2wst is None:
        pass
    elif wq_2eth is not None and wq_2wst is not None:
        if wq_2cnt <= 0:
            raise FastpathCallError(
                "reth_joint_block verdict winning_quote.two_hop_rungs_quoted must be >= 1"
            )
        if _type(wq_2eth) is not _int or wq_2eth <= 0:
            wq_2eth = _jb_cu_slow(wq_2eth, "verdict.winning_quote.two_hop_probe_eth_in_wei")
            if wq_2eth <= 0:
                raise FastpathCallError(
                    "reth_joint_block verdict winning_quote.two_hop_probe_eth_in_wei must be >= 1"
                )
            wq_mut = True
        if _type(wq_2wst) is not _int or wq_2wst <= 0:
            wq_2wst = _jb_cu_slow(wq_2wst, "verdict.winning_quote.two_hop_probe_wsteth_wei")
            if wq_2wst <= 0:
                raise FastpathCallError(
                    "reth_joint_block verdict winning_quote.two_hop_probe_wsteth_wei must be >= 1"
                )
            wq_mut = True
    else:
        raise FastpathCallError("reth_joint_block verdict winning_quote two_hop probe half-null")

    if _type(wq_red) is not _int or wq_red < 0:
        wq_red = _jb_cu_slow(wq_red, "verdict.winning_quote.eth_redeemed_wei")
        wq_mut = True

    if wq_mut:
        wq_out: dict[str, Any] = {
            "direct_best_pool_id": wq_dpid,
            "direct_best_eth_in_wei": wq_deth,
            "direct_pools_quoted": wq_dcnt,
            "two_hop_probe_eth_in_wei": wq_2eth,
            "two_hop_probe_wsteth_wei": wq_2wst,
            "two_hop_rungs_quoted": wq_2cnt,
            "eth_redeemed_wei": wq_red,
        }
        mutated = True
    else:
        wq_out = raw_wq

    # 3. Validate stress_verdicts.
    raw_stress = raw["stress_verdicts"]
    if _type(raw_stress) is not _list:
        raise FastpathCallError("reth_joint_block verdict stress_verdicts must be a list")
    stress_out: list[dict[str, Any]] | None = None
    for idx, item in enumerate(raw_stress):
        if _type(item) is not _dict and not isinstance(item, Mapping):
            raise FastpathCallError(
                f"reth_joint_block verdict stress_verdicts[{idx}] must be a JSON object"
            )
        if _len(item) != 6 or not _RETH_JOINT_BLOCK_VERDICT_STRESS_KEYS.issuperset(item):
            _require_joint_block_exact_keys(
                item, _RETH_JOINT_BLOCK_VERDICT_STRESS_KEYS, f"verdict.stress_verdicts[{idx}]"
            )
        s_bf = item["base_fee_wei"]
        s_sha = item["decision_sha256"]
        s_fam = item["winner_route_family"]
        s_rid = item["winner_route_id"]
        s_net = item["winner_expected_net_profit_wei"]
        s_bribe = item["winner_policy_max_bribe_wei"]
        if _type(s_sha) is not _str or sha_match(s_sha) is None:
            raise FastpathCallError(
                f"reth_joint_block verdict stress_verdicts[{idx}] invalid decision_sha256: "
                f"{s_sha!r}"
            )
        s_mut = _type(item) is not _dict
        if _type(s_bf) is not _int or s_bf < 0:
            s_bf = _jb_cu_slow(s_bf, f"verdict.stress_verdicts[{idx}].base_fee_wei")
            s_mut = True
        if s_fam is None and s_rid is None and s_net is None and s_bribe is None:
            pass
        elif s_fam is not None and s_rid is not None and s_net is not None and s_bribe is not None:
            if (
                _type(s_fam) is not _str
                or s_fam not in families
                or _type(s_rid) is not _str
                or not s_rid
            ):
                raise FastpathCallError(
                    f"reth_joint_block verdict stress_verdicts[{idx}] winner metadata invalid"
                )
            if _type(s_net) is not _int:
                s_net = _jb_cs_slow(
                    s_net, f"verdict.stress_verdicts[{idx}].winner_expected_net_profit_wei"
                )
                s_mut = True
            if _type(s_bribe) is not _int or s_bribe < 0:
                s_bribe = _jb_cu_slow(
                    s_bribe, f"verdict.stress_verdicts[{idx}].winner_policy_max_bribe_wei"
                )
                s_mut = True
        else:
            raise FastpathCallError(
                f"reth_joint_block verdict stress_verdicts[{idx}] winner fields partially null"
            )
        if s_mut:
            if stress_out is None:
                stress_out = list(raw_stress[:idx])
            stress_out.append(
                {
                    "base_fee_wei": s_bf,
                    "decision_sha256": s_sha,
                    "winner_route_family": s_fam,
                    "winner_route_id": s_rid,
                    "winner_expected_net_profit_wei": s_net,
                    "winner_policy_max_bribe_wei": s_bribe,
                }
            )
            mutated = True
        elif stress_out is not None:
            stress_out.append(item)

    # 4. Validate crossovers.
    raw_xovers = raw["crossovers"]
    if _type(raw_xovers) is not _list:
        raise FastpathCallError("reth_joint_block verdict crossovers must be a list")
    xovers_out: list[dict[str, Any]] | None = None
    seen_pairs: set[tuple[str, str]] = set()
    for idx, item in enumerate(raw_xovers):
        if _type(item) is not _dict and not isinstance(item, Mapping):
            raise FastpathCallError(
                f"reth_joint_block verdict crossovers[{idx}] must be a JSON object"
            )
        if _len(item) != 3 or not _RETH_JOINT_BLOCK_VERDICT_CROSSOVER_KEYS.issuperset(item):
            _require_joint_block_exact_keys(
                item, _RETH_JOINT_BLOCK_VERDICT_CROSSOVER_KEYS, f"verdict.crossovers[{idx}]"
            )
        fa = item["family_a"]
        fb = item["family_b"]
        if (
            _type(fa) is not _str
            or fa not in families
            or _type(fb) is not _str
            or fb not in families
            or fa == fb
        ):
            raise FastpathCallError(
                f"reth_joint_block verdict crossovers[{idx}] invalid family pair: {fa!r}, {fb!r}"
            )
        pair = (fa, fb)
        if pair in seen_pairs:
            raise FastpathCallError(
                f"reth_joint_block verdict crossovers[{idx}] duplicate family pair: {pair!r}"
            )
        seen_pairs.add(pair)
        cb = item["crossover_base_fee_wei"]
        x_mut = _type(item) is not _dict
        cb_out: dict[str, int] | None
        if cb is None:
            cb_out = None
        else:
            if _type(cb) is not _dict and not isinstance(cb, Mapping):
                raise FastpathCallError(
                    f"reth_joint_block verdict crossovers[{idx}].crossover_base_fee_wei "
                    "must be null or a JSON object"
                )
            if _len(cb) != 2 or not _RETH_ARBITER_RATIONAL_KEYS.issuperset(cb):
                _require_joint_block_exact_keys(
                    cb,
                    _RETH_ARBITER_RATIONAL_KEYS,
                    f"verdict.crossovers[{idx}].crossover_base_fee_wei",
                )
            num = cb["numerator"]
            den = cb["denominator"]
            if _type(num) is _int and _type(den) is _int and den > 0 and _type(cb) is _dict:
                cb_out = cb
            else:
                num = _jb_cs_slow(num, f"verdict.crossovers[{idx}].numerator")
                den = _jb_cu_slow(den, f"verdict.crossovers[{idx}].denominator")
                if den <= 0:
                    raise FastpathCallError(
                        f"reth_joint_block verdict crossovers[{idx}].denominator must be > 0"
                    )
                cb_out = {"numerator": num, "denominator": den}
                x_mut = True
        if x_mut:
            if xovers_out is None:
                xovers_out = list(raw_xovers[:idx])
            xovers_out.append(
                {
                    "family_a": fa,
                    "family_b": fb,
                    "crossover_base_fee_wei": cb_out,
                }
            )
            mutated = True
        elif xovers_out is not None:
            xovers_out.append(item)

    if not mutated and _type(raw) is _dict and isinstance(raw, dict):
        return raw

    return {
        "schema": _RETH_JOINT_BLOCK_VERDICT_SCHEMA,
        "chain_id": 1,
        "block_number": block_number,
        "base_fee_wei": base_fee_wei,
        "probe_size_reth_wei": probe_size_reth_wei,
        "decision_sha256": decision_sha256,
        "has_winner": has_winner,
        "winner": winner_out,
        "winning_quote": wq_out,
        "stress_verdicts": raw_stress if stress_out is None else stress_out,
        "crossovers": raw_xovers if xovers_out is None else xovers_out,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _decode_reth_joint_block_size_sweep(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode and strictly validate an `oasis.rust-reth-joint-block-size-sweep.v1` payload.

    Enforces exact keys at every level, fail-closed non-authority flags, strict non-float/non-bool
    integers (with canonical base-10 string fallback), lowercase 64-hex `decision_sha256` format,
    strictly ascending unique `size_reth_wei` entries, exact `eligible_sizes_count` consistency,
    and deterministic global argmax consistency for all `best_*` summary fields.
    """
    _type = type
    _len = len
    _dict = dict
    _list = list
    _str = str
    _int = int
    _bool = bool
    sha_match = _LIFECYCLE_SHA256_RE.fullmatch
    families = _RETH_ARBITER_ROUTE_FAMILIES

    if _type(raw) is not _dict and not isinstance(raw, Mapping):
        raise FastpathCallError("reth_joint_block size_sweep FFI response must be a JSON object")
    if _len(raw) != 25 or not _RETH_JOINT_BLOCK_SIZE_SWEEP_ROOT_KEYS.issuperset(raw):
        _require_joint_block_exact_keys(
            raw, _RETH_JOINT_BLOCK_SIZE_SWEEP_ROOT_KEYS, "size_sweep.root"
        )
    if (
        raw["execution_eligible"] is not False
        or raw["release_permitted"] is not False
        or raw["promotion_evaluated"] is not False
        or raw["counts_toward_direct_5bps_gate"] is not False
    ):
        _require_joint_block_isolation_flags(raw, "size_sweep.root")
    if raw["schema"] != _RETH_JOINT_BLOCK_SIZE_SWEEP_SCHEMA:
        raise FastpathCallError(
            f"reth_joint_block size_sweep schema must be {_RETH_JOINT_BLOCK_SIZE_SWEEP_SCHEMA!r}, "
            f"got {raw['schema']!r}"
        )

    mutated = _type(raw) is not _dict
    chain_id = raw["chain_id"]
    if _type(chain_id) is not _int or chain_id != 1:
        raise FastpathCallError(f"reth_joint_block size_sweep chain_id must be 1, got {chain_id!r}")
    block_number = raw["block_number"]
    if _type(block_number) is not _int or block_number < 0:
        raise FastpathCallError(
            "reth_joint_block size_sweep block_number must be non-negative int, "
            f"got {block_number!r}"
        )
    base_fee_wei = raw["base_fee_wei"]
    if _type(base_fee_wei) is not _int or base_fee_wei < 0:
        base_fee_wei = _jb_cu_slow(base_fee_wei, "size_sweep.base_fee_wei")
        mutated = True

    sizes_evaluated = raw["sizes_evaluated"]
    if (
        _type(sizes_evaluated) is not _int
        or sizes_evaluated < 1
        or sizes_evaluated > _RETH_JOINT_BLOCK_MAX_SWEEP_SIZES
    ):
        raise FastpathCallError(
            "reth_joint_block size_sweep sizes_evaluated must be in "
            f"1..={_RETH_JOINT_BLOCK_MAX_SWEEP_SIZES}, got {sizes_evaluated!r}"
        )
    eligible_sizes_count = raw["eligible_sizes_count"]
    if (
        _type(eligible_sizes_count) is not _int
        or eligible_sizes_count < 0
        or eligible_sizes_count > sizes_evaluated
    ):
        raise FastpathCallError(
            "reth_joint_block size_sweep eligible_sizes_count out of range: "
            f"{eligible_sizes_count!r}"
        )
    has_optimal = raw["has_optimal"]
    if _type(has_optimal) is not _bool or has_optimal != (eligible_sizes_count > 0):
        raise FastpathCallError(
            "reth_joint_block size_sweep has_optimal inconsistent with eligible_sizes_count"
        )

    capacity_bounded = raw["capacity_bounded"]
    if _type(capacity_bounded) is not _bool:
        raise FastpathCallError(
            f"reth_joint_block size_sweep capacity_bounded must be bool, got {capacity_bounded!r}"
        )

    u256_max = _U256_MAX
    max_collateral_eth_wei: int | None
    max_burnable_reth_wei: int | None
    raw_max_collat = raw["max_collateral_eth_wei"]
    raw_max_burn = raw["max_burnable_reth_wei"]
    if not capacity_bounded:
        if raw_max_collat is not None or raw_max_burn is not None:
            raise FastpathCallError(
                "reth_joint_block size_sweep max_collateral_eth_wei and max_burnable_reth_wei "
                "must be null when capacity_bounded is False"
            )
        max_collateral_eth_wei = None
        max_burnable_reth_wei = None
    else:
        if raw_max_collat is None or raw_max_burn is None:
            raise FastpathCallError(
                "reth_joint_block size_sweep max_collateral_eth_wei and max_burnable_reth_wei "
                "must be non-null when capacity_bounded is True"
            )
        if _type(raw_max_collat) is _int and 0 <= raw_max_collat <= u256_max:
            max_collateral_eth_wei = raw_max_collat
        else:
            max_collateral_eth_wei = _jb_cu_slow(
                raw_max_collat, "size_sweep.max_collateral_eth_wei"
            )
            if max_collateral_eth_wei > u256_max:
                raise FastpathCallError(
                    "reth_joint_block size_sweep max_collateral_eth_wei exceeds U256::MAX"
                )
            mutated = True
        if _type(raw_max_burn) is _int and 0 <= raw_max_burn <= u256_max:
            max_burnable_reth_wei = raw_max_burn
        else:
            max_burnable_reth_wei = _jb_cu_slow(raw_max_burn, "size_sweep.max_burnable_reth_wei")
            if max_burnable_reth_wei > u256_max:
                raise FastpathCallError(
                    "reth_joint_block size_sweep max_burnable_reth_wei exceeds U256::MAX"
                )
            mutated = True
        if max_collateral_eth_wei == 0 and max_burnable_reth_wei != 0:
            raise FastpathCallError(
                "reth_joint_block size_sweep max_burnable_reth_wei must be 0 when "
                "max_collateral_eth_wei is 0"
            )

    sizes_filtered_by_capacity = raw["sizes_filtered_by_capacity"]
    if (
        _type(sizes_filtered_by_capacity) is not _int
        or sizes_filtered_by_capacity < 0
        or sizes_filtered_by_capacity > sizes_evaluated
    ):
        raise FastpathCallError(
            "reth_joint_block size_sweep sizes_filtered_by_capacity out of range: "
            f"{sizes_filtered_by_capacity!r}"
        )
    if not capacity_bounded and sizes_filtered_by_capacity != 0:
        raise FastpathCallError(
            "reth_joint_block size_sweep sizes_filtered_by_capacity must be 0 when "
            "capacity_bounded is False"
        )

    unbounded_would_exceed_capacity = raw["unbounded_would_exceed_capacity"]
    if _type(unbounded_would_exceed_capacity) is not _bool:
        raise FastpathCallError(
            "reth_joint_block size_sweep unbounded_would_exceed_capacity must be bool, "
            f"got {unbounded_would_exceed_capacity!r}"
        )
    if not capacity_bounded and unbounded_would_exceed_capacity:
        raise FastpathCallError(
            "reth_joint_block size_sweep unbounded_would_exceed_capacity must be False when "
            "capacity_bounded is False"
        )

    raw_results = raw["results"]
    if _type(raw_results) is not _list or _len(raw_results) != sizes_evaluated:
        raise FastpathCallError(
            "reth_joint_block size_sweep results must be a list of length sizes_evaluated"
        )

    results_out: list[dict[str, Any]] | None = None
    prev_size: int | None = None
    actual_eligible = 0
    actual_filtered = 0
    # (size_reth_wei, decision_sha256, route_family, route_id, net_profit, max_bid_cap, max_bribe)
    expected_best: tuple[int, str, str, str, int, int, int] | None = None
    # (size_reth_wei, route_id, net_profit, max_bid_cap, capacity_eligible)
    expected_unbounded_best: tuple[int, str, int, int, bool] | None = None

    for idx, item in enumerate(raw_results):
        if _type(item) is not _dict and not isinstance(item, Mapping):
            raise FastpathCallError(
                f"reth_joint_block size_sweep results[{idx}] must be a JSON object"
            )
        if _len(item) != 14 or not _RETH_JOINT_BLOCK_SIZE_SWEEP_ENTRY_KEYS.issuperset(item):
            _require_joint_block_exact_keys(
                item, _RETH_JOINT_BLOCK_SIZE_SWEEP_ENTRY_KEYS, f"size_sweep.results[{idx}]"
            )

        e_mut = _type(item) is not _dict
        e_size = item["size_reth_wei"]
        if _type(e_size) is not _int or e_size <= 0:
            e_size = _jb_cu_slow(e_size, f"size_sweep.results[{idx}].size_reth_wei")
            if e_size <= 0:
                raise FastpathCallError(
                    f"reth_joint_block size_sweep results[{idx}].size_reth_wei must be >= 1"
                )
            e_mut = True
        if prev_size is not None and e_size <= prev_size:
            raise FastpathCallError(
                f"reth_joint_block size_sweep results[{idx}].size_reth_wei must be strictly "
                f"ascending and unique (prev={prev_size}, cur={e_size})"
            )
        prev_size = e_size

        e_sha = item["decision_sha256"]
        if _type(e_sha) is not _str or sha_match(e_sha) is None:
            raise FastpathCallError(
                f"reth_joint_block size_sweep results[{idx}] invalid decision_sha256: {e_sha!r}"
            )
        e_has_win = item["has_winner"]
        if _type(e_has_win) is not _bool:
            raise FastpathCallError(
                f"reth_joint_block size_sweep results[{idx}].has_winner must be bool"
            )
        e_cap_elig = item["capacity_eligible"]
        if _type(e_cap_elig) is not _bool:
            raise FastpathCallError(
                f"reth_joint_block size_sweep results[{idx}].capacity_eligible must be bool"
            )

        e_red = item["eth_redeemed_wei"]
        if _type(e_red) is not _int or e_red < 0:
            e_red = _jb_cu_slow(e_red, f"size_sweep.results[{idx}].eth_redeemed_wei")
            e_mut = True

        expected_cap_elig = (
            True if max_collateral_eth_wei is None else (e_red <= max_collateral_eth_wei)
        )
        if e_cap_elig is not expected_cap_elig:
            raise FastpathCallError(
                f"reth_joint_block size_sweep results[{idx}].capacity_eligible ({e_cap_elig}) "
                f"inconsistent with eth_redeemed_wei ({e_red}) and "
                f"max_collateral_eth_wei ({max_collateral_eth_wei})"
            )
        if not e_cap_elig:
            actual_filtered += 1

        e_fam = item["winner_route_family"]
        e_rid = item["winner_route_id"]
        e_ven = item["winner_venue"]
        e_net = item["winner_expected_net_profit_wei"]
        e_cap = item["winner_max_bid_capacity_wei"]
        e_bribe = item["winner_policy_max_bribe_wei"]
        e_gas = item["winner_estimated_gas"]

        if not e_has_win:
            if (
                e_fam is not None
                or e_rid is not None
                or e_ven is not None
                or e_net is not None
                or e_cap is not None
                or e_bribe is not None
                or e_gas is not None
            ):
                raise FastpathCallError(
                    f"reth_joint_block size_sweep results[{idx}] winner fields must be null "
                    "when has_winner is False"
                )
        else:
            if (
                _type(e_fam) is not _str
                or e_fam not in families
                or _type(e_rid) is not _str
                or not e_rid
                or _type(e_ven) is not _str
                or not e_ven
            ):
                raise FastpathCallError(
                    f"reth_joint_block size_sweep results[{idx}] winner metadata invalid"
                )
            if _type(e_net) is not _int:
                e_net = _jb_cs_slow(
                    e_net, f"size_sweep.results[{idx}].winner_expected_net_profit_wei"
                )
                e_mut = True
            if _type(e_cap) is not _int or e_cap < 0:
                e_cap = _jb_cu_slow(e_cap, f"size_sweep.results[{idx}].winner_max_bid_capacity_wei")
                e_mut = True
            if _type(e_bribe) is not _int or e_bribe < 0:
                e_bribe = _jb_cu_slow(
                    e_bribe, f"size_sweep.results[{idx}].winner_policy_max_bribe_wei"
                )
                e_mut = True
            if _type(e_gas) is not _int or e_gas <= 0:
                e_gas = _jb_cu_slow(e_gas, f"size_sweep.results[{idx}].winner_estimated_gas")
                if e_gas <= 0:
                    raise FastpathCallError(
                        f"reth_joint_block size_sweep results[{idx}].winner_estimated_gas "
                        "must be > 0"
                    )
                e_mut = True

            if expected_unbounded_best is None:
                expected_unbounded_best = (e_size, e_rid, e_net, e_cap, e_cap_elig)
            else:
                ub_size_cur, ub_rid_cur, ub_net_cur, ub_cap_cur, _ = expected_unbounded_best
                if (
                    e_net > ub_net_cur
                    or (e_net == ub_net_cur and e_cap > ub_cap_cur)
                    or (e_net == ub_net_cur and e_cap == ub_cap_cur and e_size < ub_size_cur)
                    or (
                        e_net == ub_net_cur
                        and e_cap == ub_cap_cur
                        and e_size == ub_size_cur
                        and e_rid < ub_rid_cur
                    )
                ):
                    expected_unbounded_best = (e_size, e_rid, e_net, e_cap, e_cap_elig)

            if e_cap_elig:
                actual_eligible += 1
                if expected_best is None:
                    expected_best = (e_size, e_sha, e_fam, e_rid, e_net, e_cap, e_bribe)
                else:
                    b_size_cur, _, _, b_rid_cur, b_net_cur, b_cap_cur, _ = expected_best
                    if (
                        e_net > b_net_cur
                        or (e_net == b_net_cur and e_cap > b_cap_cur)
                        or (e_net == b_net_cur and e_cap == b_cap_cur and e_size < b_size_cur)
                        or (
                            e_net == b_net_cur
                            and e_cap == b_cap_cur
                            and e_size == b_size_cur
                            and e_rid < b_rid_cur
                        )
                    ):
                        expected_best = (e_size, e_sha, e_fam, e_rid, e_net, e_cap, e_bribe)

        e_dir = item["direct_best_eth_in_wei"]
        if e_dir is not None and (_type(e_dir) is not _int or e_dir <= 0):
            e_dir = _jb_cu_slow(e_dir, f"size_sweep.results[{idx}].direct_best_eth_in_wei")
            if e_dir <= 0:
                raise FastpathCallError(
                    f"reth_joint_block size_sweep results[{idx}].direct_best_eth_in_wei "
                    "must be >= 1"
                )
            e_mut = True

        e_2h = item["two_hop_eth_in_wei"]
        if e_2h is not None and (_type(e_2h) is not _int or e_2h <= 0):
            e_2h = _jb_cu_slow(e_2h, f"size_sweep.results[{idx}].two_hop_eth_in_wei")
            if e_2h <= 0:
                raise FastpathCallError(
                    f"reth_joint_block size_sweep results[{idx}].two_hop_eth_in_wei must be >= 1"
                )
            e_mut = True

        if e_mut:
            if results_out is None:
                results_out = list(raw_results[:idx])
            results_out.append(
                {
                    "size_reth_wei": e_size,
                    "decision_sha256": e_sha,
                    "has_winner": e_has_win,
                    "winner_route_family": e_fam,
                    "winner_route_id": e_rid,
                    "winner_venue": e_ven,
                    "winner_expected_net_profit_wei": e_net,
                    "winner_max_bid_capacity_wei": e_cap,
                    "winner_policy_max_bribe_wei": e_bribe,
                    "winner_estimated_gas": e_gas,
                    "direct_best_eth_in_wei": e_dir,
                    "two_hop_eth_in_wei": e_2h,
                    "eth_redeemed_wei": e_red,
                    "capacity_eligible": e_cap_elig,
                }
            )
            mutated = True
        elif results_out is not None:
            results_out.append(item)

    if actual_eligible != eligible_sizes_count:
        raise FastpathCallError(
            "reth_joint_block size_sweep eligible_sizes_count mismatch: "
            f"declared={eligible_sizes_count}, actual={actual_eligible}"
        )
    if actual_filtered != sizes_filtered_by_capacity:
        raise FastpathCallError(
            "reth_joint_block size_sweep sizes_filtered_by_capacity mismatch: "
            f"declared={sizes_filtered_by_capacity}, actual={actual_filtered}"
        )

    b_size = raw["best_size_reth_wei"]
    b_sha = raw["best_decision_sha256"]
    b_fam = raw["best_route_family"]
    b_rid = raw["best_route_id"]
    b_net = raw["best_expected_net_profit_wei"]
    b_bribe = raw["best_policy_max_bribe_wei"]

    if expected_best is None:
        if (
            b_size is not None
            or b_sha is not None
            or b_fam is not None
            or b_rid is not None
            or b_net is not None
            or b_bribe is not None
        ):
            raise FastpathCallError(
                "reth_joint_block size_sweep best_* fields must be null when has_optimal is False"
            )
    else:
        exp_size, exp_sha, exp_fam, exp_rid, exp_net, _exp_cap, exp_bribe = expected_best
        if _type(b_size) is not _int or b_size <= 0:
            b_size = _jb_cu_slow(b_size, "size_sweep.best_size_reth_wei")
            mutated = True
        if _type(b_sha) is not _str or sha_match(b_sha) is None:
            raise FastpathCallError(
                f"reth_joint_block size_sweep invalid best_decision_sha256: {b_sha!r}"
            )
        if (
            _type(b_fam) is not _str
            or b_fam not in families
            or _type(b_rid) is not _str
            or not b_rid
        ):
            raise FastpathCallError("reth_joint_block size_sweep best route metadata invalid")
        if _type(b_net) is not _int:
            b_net = _jb_cs_slow(b_net, "size_sweep.best_expected_net_profit_wei")
            mutated = True
        if _type(b_bribe) is not _int or b_bribe < 0:
            b_bribe = _jb_cu_slow(b_bribe, "size_sweep.best_policy_max_bribe_wei")
            mutated = True

        if (
            b_size != exp_size
            or b_sha != exp_sha
            or b_fam != exp_fam
            or b_rid != exp_rid
            or b_net != exp_net
            or b_bribe != exp_bribe
        ):
            raise FastpathCallError(
                "reth_joint_block size_sweep best_* fields inconsistent with deterministic "
                "argmax over results"
            )

    ub_size = raw["unbounded_best_size_reth_wei"]
    ub_net = raw["unbounded_best_expected_net_profit_wei"]
    if expected_unbounded_best is None:
        if ub_size is not None or ub_net is not None:
            raise FastpathCallError(
                "reth_joint_block size_sweep unbounded_best_* fields must be null when "
                "no size has a winner"
            )
        if unbounded_would_exceed_capacity:
            raise FastpathCallError(
                "reth_joint_block size_sweep unbounded_would_exceed_capacity must be False "
                "when no size has a winner"
            )
    else:
        exp_ub_size, _, exp_ub_net, _, exp_ub_cap_elig = expected_unbounded_best
        if _type(ub_size) is not _int or ub_size <= 0:
            ub_size = _jb_cu_slow(ub_size, "size_sweep.unbounded_best_size_reth_wei")
            mutated = True
        if _type(ub_net) is not _int:
            ub_net = _jb_cs_slow(ub_net, "size_sweep.unbounded_best_expected_net_profit_wei")
            mutated = True
        if ub_size != exp_ub_size or ub_net != exp_ub_net:
            raise FastpathCallError(
                "reth_joint_block size_sweep unbounded_best_* fields inconsistent with "
                "deterministic unbounded argmax over results"
            )
        exp_exceed = capacity_bounded and (not exp_ub_cap_elig)
        if unbounded_would_exceed_capacity is not exp_exceed:
            raise FastpathCallError(
                "reth_joint_block size_sweep unbounded_would_exceed_capacity inconsistent "
                f"with unbounded optimal capacity eligibility "
                f"(got {unbounded_would_exceed_capacity}, expected {exp_exceed})"
            )

    if not mutated and _type(raw) is _dict and isinstance(raw, dict):
        return raw

    return {
        "schema": _RETH_JOINT_BLOCK_SIZE_SWEEP_SCHEMA,
        "chain_id": 1,
        "block_number": block_number,
        "base_fee_wei": base_fee_wei,
        "sizes_evaluated": sizes_evaluated,
        "eligible_sizes_count": eligible_sizes_count,
        "has_optimal": has_optimal,
        "best_size_reth_wei": b_size,
        "best_decision_sha256": b_sha,
        "best_route_family": b_fam,
        "best_route_id": b_rid,
        "best_expected_net_profit_wei": b_net,
        "best_policy_max_bribe_wei": b_bribe,
        "capacity_bounded": capacity_bounded,
        "max_collateral_eth_wei": max_collateral_eth_wei,
        "max_burnable_reth_wei": max_burnable_reth_wei,
        "sizes_filtered_by_capacity": sizes_filtered_by_capacity,
        "unbounded_best_size_reth_wei": ub_size,
        "unbounded_best_expected_net_profit_wei": ub_net,
        "unbounded_would_exceed_capacity": unbounded_would_exceed_capacity,
        "results": raw_results if results_out is None else results_out,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _sanitize_reth_hetero_batch_value(
    value: object, path: str, *, key_name: str | None = None
) -> object:
    """Validate strict non-float heterogeneous batch inputs and stringify >u64/<i64 ints."""
    return _sanitize_strict(value, path, _RETH_HETERO_BATCH_BOOL_KEYS, key_name=key_name)


def _decode_hetero_uint(value: object, name: str, *, low: int = 0, high: int | None = None) -> int:
    parsed = value if type(value) is int and value >= 0 else _jb_cu_slow(value, name)
    if parsed < low:
        raise FastpathCallError(f"reth_hetero_batch {name} must be >= {low}, got {parsed}")
    if high is not None and parsed > high:
        raise FastpathCallError(f"reth_hetero_batch {name} must be <= {high}, got {parsed}")
    return parsed


def _decode_hetero_opt_uint(
    value: object, name: str, *, low: int = 0, high: int | None = None
) -> int | None:
    if value is None:
        return None
    return _decode_hetero_uint(value, name, low=low, high=high)


def _decode_hetero_addr_list(value: object, expected_len: int, name: str) -> list[str]:
    if type(value) is not list or len(value) != expected_len:
        raise FastpathCallError(f"reth_hetero_batch {name} must be list of length {expected_len}")
    seen: set[str] = set()
    out: list[str] = []
    for idx, addr in enumerate(value):
        if (
            type(addr) is not str
            or _RETH_HETERO_LOWER_ADDR_RE.fullmatch(addr) is None
            or addr == _RETH_HETERO_ZERO_ADDR
            or addr in seen
        ):
            raise FastpathCallError(f"reth_hetero_batch {name}[{idx}] invalid address: {addr!r}")
        seen.add(addr)
        out.append(addr)
    return out


def _decode_hetero_source_kinds(value: object, expected_len: int, name: str) -> list[str]:
    if type(value) is not list or len(value) != expected_len:
        raise FastpathCallError(f"reth_hetero_batch {name} must be list of length {expected_len}")
    out: list[str] = []
    for idx, kind in enumerate(value):
        if type(kind) is not str or kind not in _RETH_HETERO_SOURCE_KINDS:
            raise FastpathCallError(
                f"reth_hetero_batch {name}[{idx}] invalid source_kind: {kind!r}"
            )
        out.append(kind)
    return out


def _decode_hetero_source_kind_counts(
    value: object, expected_kinds: Sequence[str], name: str
) -> dict[str, int]:
    if not isinstance(value, Mapping) or set(value.keys()) != _RETH_HETERO_SOURCE_KINDS:
        raise FastpathCallError(f"reth_hetero_batch {name} must have exact 4 source_kind keys")
    expected: dict[str, int] = dict.fromkeys(_RETH_HETERO_SOURCE_KINDS, 0)
    for kind in expected_kinds:
        expected[kind] += 1
    out: dict[str, int] = {}
    for key, exp_count in expected.items():
        raw_cnt = value[key]
        if type(raw_cnt) is not int or raw_cnt != exp_count:
            raise FastpathCallError(
                f"reth_hetero_batch {name}[{key!r}] mismatch: got {raw_cnt!r}, expected {exp_count}"
            )
        out[key] = raw_cnt
    return out


def _decode_reth_heterogeneous_batch(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode and strictly validate an `oasis.rust-reth-heterogeneous-batch.v1` payload."""
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError("reth_hetero_batch FFI response must be a JSON object")
    if len(raw) != len(_RETH_HETERO_BATCH_ROOT_KEYS) or not _RETH_HETERO_BATCH_ROOT_KEYS.issuperset(
        raw
    ):
        _require_joint_block_exact_keys(raw, _RETH_HETERO_BATCH_ROOT_KEYS, "hetero_batch.root")
    _require_joint_block_isolation_flags(raw, "hetero_batch.root")

    if raw["schema"] != _RETH_HETERO_BATCH_SCHEMA:
        raise FastpathCallError(
            f"reth_hetero_batch schema must be {_RETH_HETERO_BATCH_SCHEMA!r}, got {raw['schema']!r}"
        )
    if raw["schedule_schema"] != _RETH_HETERO_SCHEDULE_SCHEMA:
        raise FastpathCallError(
            f"reth_hetero_batch schedule_schema must be {_RETH_HETERO_SCHEDULE_SCHEMA!r}, "
            f"got {raw['schedule_schema']!r}"
        )

    sha_match = _LIFECYCLE_SHA256_RE.fullmatch
    schedule_sha = raw["schedule_sha256"]
    if type(schedule_sha) is not str or sha_match(schedule_sha) is None:
        raise FastpathCallError(f"reth_hetero_batch invalid schedule_sha256: {schedule_sha!r}")

    block_number = _decode_hetero_uint(raw["block_number"], "block_number", low=0, high=_U64_MAX)
    existing_collat = _decode_hetero_uint(
        raw["existing_collateral_eth_wei"], "existing_collateral_eth_wei", low=0, high=_U256_MAX
    )
    exchange_rate_wad = _decode_hetero_uint(
        raw["exchange_rate_wad"], "exchange_rate_wad", low=1, high=_U256_MAX
    )
    base_fee_wei = _decode_hetero_uint(raw["base_fee_wei"], "base_fee_wei", low=0, high=_U256_MAX)

    raw_profile = raw["gas_profile"]
    if not isinstance(raw_profile, Mapping) or set(raw_profile.keys()) != (
        _RETH_HETERO_GAS_PROFILE_KEYS
    ):
        raise FastpathCallError("reth_hetero_batch gas_profile key mismatch")
    gas_profile: dict[str, int] = {}
    for pkey in _RETH_HETERO_GAS_PROFILE_KEYS:
        gas_profile[pkey] = _decode_hetero_uint(
            raw_profile[pkey], f"gas_profile.{pkey}", low=0, high=_U64_MAX
        )

    candidates_submitted = _decode_hetero_uint(
        raw["candidates_submitted"], "candidates_submitted", low=0
    )
    candidates_eligible = _decode_hetero_uint(
        raw["candidates_eligible"], "candidates_eligible", low=0, high=candidates_submitted
    )
    exact_search_pool_size = _decode_hetero_uint(
        raw["exact_search_pool_size"],
        "exact_search_pool_size",
        low=0,
        high=min(12, candidates_eligible),
    )
    max_k_evaluated = _decode_hetero_uint(
        raw["max_k_evaluated"], "max_k_evaluated", low=0, high=min(8, candidates_eligible)
    )
    total_considered = _decode_hetero_uint(
        raw["total_subsets_considered"], "total_subsets_considered", low=1
    )
    total_pareto = _decode_hetero_uint(
        raw["total_pareto_subsets_evaluated"],
        "total_pareto_subsets_evaluated",
        low=1,
        high=total_considered,
    )
    subsets_pruned = _decode_hetero_uint(
        raw["subsets_pruned_by_dominance"], "subsets_pruned_by_dominance", low=0
    )
    if subsets_pruned != total_considered - total_pareto:
        raise FastpathCallError(
            "reth_hetero_batch subsets_pruned_by_dominance inconsistent with subset totals"
        )

    raw_evals = raw["evaluations_by_k"]
    if type(raw_evals) is not list or len(raw_evals) != max_k_evaluated + 1:
        raise FastpathCallError(
            "reth_hetero_batch evaluations_by_k must be list of length max_k_evaluated + 1"
        )

    decoded_evals: list[dict[str, Any]] = []
    for idx, pt in enumerate(raw_evals):
        if (
            not isinstance(pt, Mapping)
            or len(pt) != len(_RETH_HETERO_EVAL_POINT_KEYS)
            or not (_RETH_HETERO_EVAL_POINT_KEYS.issuperset(pt))
        ):
            _require_joint_block_exact_keys(
                pt if isinstance(pt, Mapping) else {},
                _RETH_HETERO_EVAL_POINT_KEYS,
                f"hetero_batch.evaluations_by_k[{idx}]",
            )
        pt_k = _decode_hetero_uint(pt["k"], f"evaluations_by_k[{idx}].k", low=0, high=8)
        if pt_k != idx:
            raise FastpathCallError(f"reth_hetero_batch evaluations_by_k[{idx}].k={pt_k} != {idx}")
        sel_addrs = _decode_hetero_addr_list(
            pt["selected_addresses"], idx, f"evaluations_by_k[{idx}].selected_addresses"
        )
        sel_kinds = _decode_hetero_source_kinds(
            pt["selected_source_kinds"], idx, f"evaluations_by_k[{idx}].selected_source_kinds"
        )
        kind_counts = _decode_hetero_source_kind_counts(
            pt["source_kind_counts"], sel_kinds, f"evaluations_by_k[{idx}].source_kind_counts"
        )
        greedy_addrs = _decode_hetero_addr_list(
            pt["greedy_prefix_addresses"], idx, f"evaluations_by_k[{idx}].greedy_prefix_addresses"
        )
        pt_collat = _decode_hetero_uint(
            pt["cumulative_collateral_eth_wei"],
            f"evaluations_by_k[{idx}].cumulative_collateral_eth_wei",
            low=0,
            high=_U256_MAX,
        )
        pt_max_burn = _decode_hetero_uint(
            pt["max_burnable_reth_wei"],
            f"evaluations_by_k[{idx}].max_burnable_reth_wei",
            low=0,
            high=_U256_MAX,
        )
        pt_extra_gas = _decode_hetero_uint(
            pt["extra_inflow_gas"],
            f"evaluations_by_k[{idx}].extra_inflow_gas",
            low=0,
            high=_U64_MAX,
        )
        pt_greedy_gas = _decode_hetero_uint(
            pt["greedy_prefix_extra_inflow_gas"],
            f"evaluations_by_k[{idx}].greedy_prefix_extra_inflow_gas",
            low=0,
            high=_U64_MAX,
        )
        pt_considered = _decode_hetero_uint(
            pt["subsets_considered"], f"evaluations_by_k[{idx}].subsets_considered", low=1
        )
        pt_pareto = _decode_hetero_uint(
            pt["pareto_subsets_evaluated"],
            f"evaluations_by_k[{idx}].pareto_subsets_evaluated",
            low=1,
            high=pt_considered,
        )

        pt_has_opt = pt["has_optimal"]
        pt_cap_exh = pt["capacity_exhausted"]
        pt_unbounded = pt["unbounded_would_exceed_capacity"]
        pt_beats = pt["subset_beats_greedy"]
        if (
            type(pt_has_opt) is not bool
            or type(pt_cap_exh) is not bool
            or type(pt_unbounded) is not bool
            or type(pt_beats) is not bool
        ):
            raise FastpathCallError(
                f"reth_hetero_batch evaluations_by_k[{idx}] boolean flags must be bool"
            )

        pt_greedy_profit = _decode_hetero_opt_uint(
            pt["greedy_prefix_expected_net_profit_wei"],
            f"evaluations_by_k[{idx}].greedy_prefix_expected_net_profit_wei",
            low=1,
        )
        if not pt_has_opt:
            if (
                pt["optimal_burn_size_reth_wei"] is not None
                or pt["optimal_route_family"] is not None
                or pt["selected_call_style"] is not None
                or pt["expected_net_profit_wei"] is not None
                or pt["policy_max_bribe_wei"] is not None
                or pt["decision_sha256"] is not None
            ):
                raise FastpathCallError(
                    f"reth_hetero_batch evaluations_by_k[{idx}] winner fields must be null "
                    "when has_optimal is False"
                )
            pt_burn: int | None = None
            pt_fam: str | None = None
            pt_style: str | None = None
            pt_profit: int | None = None
            pt_bribe: int | None = None
            pt_sha: str | None = None
        else:
            pt_burn = _decode_hetero_uint(
                pt["optimal_burn_size_reth_wei"],
                f"evaluations_by_k[{idx}].optimal_burn_size_reth_wei",
                low=1,
                high=pt_max_burn,
            )
            raw_fam = pt["optimal_route_family"]
            if type(raw_fam) is not str or raw_fam not in _RETH_ARBITER_ROUTE_FAMILIES:
                raise FastpathCallError(
                    f"reth_hetero_batch evaluations_by_k[{idx}] invalid route_family: {raw_fam!r}"
                )
            pt_fam = raw_fam
            raw_style = pt["selected_call_style"]
            if type(raw_style) is not str or raw_style not in _RETH_HETERO_CALL_STYLES:
                raise FastpathCallError(
                    f"reth_hetero_batch evaluations_by_k[{idx}] invalid call_style: {raw_style!r}"
                )
            pt_style = raw_style
            pt_profit = _decode_hetero_uint(
                pt["expected_net_profit_wei"],
                f"evaluations_by_k[{idx}].expected_net_profit_wei",
                low=1,
            )
            pt_bribe = _decode_hetero_uint(
                pt["policy_max_bribe_wei"],
                f"evaluations_by_k[{idx}].policy_max_bribe_wei",
                low=0,
            )
            raw_sha = pt["decision_sha256"]
            if type(raw_sha) is not str or sha_match(raw_sha) is None:
                raise FastpathCallError(
                    f"reth_hetero_batch evaluations_by_k[{idx}] invalid decision_sha256: "
                    f"{raw_sha!r}"
                )
            pt_sha = raw_sha

        decoded_evals.append(
            {
                "k": pt_k,
                "selected_addresses": sel_addrs,
                "selected_source_kinds": sel_kinds,
                "source_kind_counts": kind_counts,
                "cumulative_collateral_eth_wei": pt_collat,
                "max_burnable_reth_wei": pt_max_burn,
                "extra_inflow_gas": pt_extra_gas,
                "subsets_considered": pt_considered,
                "pareto_subsets_evaluated": pt_pareto,
                "has_optimal": pt_has_opt,
                "optimal_burn_size_reth_wei": pt_burn,
                "optimal_route_family": pt_fam,
                "selected_call_style": pt_style,
                "expected_net_profit_wei": pt_profit,
                "policy_max_bribe_wei": pt_bribe,
                "decision_sha256": pt_sha,
                "capacity_exhausted": pt_cap_exh,
                "unbounded_would_exceed_capacity": pt_unbounded,
                "greedy_prefix_addresses": greedy_addrs,
                "greedy_prefix_extra_inflow_gas": pt_greedy_gas,
                "greedy_prefix_expected_net_profit_wei": pt_greedy_profit,
                "subset_beats_greedy": pt_beats,
            }
        )

    has_optimal = raw["has_optimal"]
    skipped_higher = raw["skipped_higher_ranked_candidate"]
    if type(has_optimal) is not bool or type(skipped_higher) is not bool:
        raise FastpathCallError("reth_hetero_batch root boolean flags must be bool")

    greedy_optimal_k = _decode_hetero_opt_uint(
        raw["greedy_optimal_k"], "greedy_optimal_k", low=0, high=max_k_evaluated
    )
    greedy_profit = _decode_hetero_opt_uint(
        raw["greedy_expected_net_profit_wei"], "greedy_expected_net_profit_wei", low=1
    )
    exact_gain = _decode_hetero_uint(
        raw["exact_vs_greedy_profit_gain_wei"], "exact_vs_greedy_profit_gain_wei", low=0
    )

    if not has_optimal:
        optimal_k: int | None = None
        sel_len = 0
        sel_style: str | None = None
        opt_burn: int | None = None
        opt_fam: str | None = None
        opt_profit: int | None = None
        opt_bribe: int | None = None
        opt_sha: str | None = None
        if (
            raw["optimal_k"] is not None
            or raw["selected_call_style"] is not None
            or raw["optimal_burn_size_reth_wei"] is not None
            or raw["optimal_route_family"] is not None
            or raw["expected_net_profit_wei"] is not None
            or raw["policy_max_bribe_wei"] is not None
            or raw["decision_sha256"] is not None
        ):
            raise FastpathCallError(
                "reth_hetero_batch root winner fields must be null when has_optimal is False"
            )
    else:
        optimal_k = _decode_hetero_uint(raw["optimal_k"], "optimal_k", low=0, high=max_k_evaluated)
        sel_len = optimal_k
        raw_root_style = raw["selected_call_style"]
        if type(raw_root_style) is not str or raw_root_style not in _RETH_HETERO_CALL_STYLES:
            raise FastpathCallError(
                f"reth_hetero_batch invalid selected_call_style: {raw_root_style!r}"
            )
        sel_style = raw_root_style
        opt_burn = _decode_hetero_uint(
            raw["optimal_burn_size_reth_wei"],
            "optimal_burn_size_reth_wei",
            low=1,
            high=_U256_MAX,
        )
        raw_root_fam = raw["optimal_route_family"]
        if type(raw_root_fam) is not str or raw_root_fam not in _RETH_ARBITER_ROUTE_FAMILIES:
            raise FastpathCallError(
                f"reth_hetero_batch invalid optimal_route_family: {raw_root_fam!r}"
            )
        opt_fam = raw_root_fam
        opt_profit = _decode_hetero_uint(
            raw["expected_net_profit_wei"], "expected_net_profit_wei", low=1
        )
        opt_bribe = _decode_hetero_uint(raw["policy_max_bribe_wei"], "policy_max_bribe_wei", low=0)
        raw_root_sha = raw["decision_sha256"]
        if type(raw_root_sha) is not str or sha_match(raw_root_sha) is None:
            raise FastpathCallError(f"reth_hetero_batch invalid decision_sha256: {raw_root_sha!r}")
        opt_sha = raw_root_sha

    root_sel_addrs = _decode_hetero_addr_list(
        raw["selected_addresses"], sel_len, "selected_addresses"
    )
    root_sel_kinds = _decode_hetero_source_kinds(
        raw["selected_source_kinds"], sel_len, "selected_source_kinds"
    )
    root_kind_counts = _decode_hetero_source_kind_counts(
        raw["selected_source_kind_counts"], root_sel_kinds, "selected_source_kind_counts"
    )
    root_collat = _decode_hetero_uint(
        raw["cumulative_collateral_eth_wei"],
        "cumulative_collateral_eth_wei",
        low=0,
        high=_U256_MAX,
    )
    root_max_burn = _decode_hetero_uint(
        raw["max_burnable_reth_wei"], "max_burnable_reth_wei", low=0, high=_U256_MAX
    )
    root_extra_gas = _decode_hetero_uint(
        raw["extra_inflow_gas"], "extra_inflow_gas", low=0, high=_U64_MAX
    )

    return {
        "schema": _RETH_HETERO_BATCH_SCHEMA,
        "schedule_schema": _RETH_HETERO_SCHEDULE_SCHEMA,
        "schedule_sha256": schedule_sha,
        "block_number": block_number,
        "existing_collateral_eth_wei": existing_collat,
        "exchange_rate_wad": exchange_rate_wad,
        "base_fee_wei": base_fee_wei,
        "gas_profile": gas_profile,
        "candidates_submitted": candidates_submitted,
        "candidates_eligible": candidates_eligible,
        "exact_search_pool_size": exact_search_pool_size,
        "max_k_evaluated": max_k_evaluated,
        "total_subsets_considered": total_considered,
        "total_pareto_subsets_evaluated": total_pareto,
        "subsets_pruned_by_dominance": subsets_pruned,
        "has_optimal": has_optimal,
        "optimal_k": optimal_k,
        "selected_addresses": root_sel_addrs,
        "selected_source_kinds": root_sel_kinds,
        "selected_source_kind_counts": root_kind_counts,
        "selected_call_style": sel_style,
        "cumulative_collateral_eth_wei": root_collat,
        "max_burnable_reth_wei": root_max_burn,
        "extra_inflow_gas": root_extra_gas,
        "optimal_burn_size_reth_wei": opt_burn,
        "optimal_route_family": opt_fam,
        "expected_net_profit_wei": opt_profit,
        "policy_max_bribe_wei": opt_bribe,
        "decision_sha256": opt_sha,
        "greedy_optimal_k": greedy_optimal_k,
        "greedy_expected_net_profit_wei": greedy_profit,
        "exact_vs_greedy_profit_gain_wei": exact_gain,
        "skipped_higher_ranked_candidate": skipped_higher,
        "evaluations_by_k": decoded_evals,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _sanitize_reth_dual_deep_2tx_value(
    value: object, path: str, *, key_name: str | None = None
) -> object:
    """Validate strict non-float dual-deep 2-tx inputs and stringify >u64/<i64 ints."""
    return _sanitize_strict(value, path, _RETH_DUAL_DEEP_2TX_BOOL_KEYS, key_name=key_name)


def _dual_deep_require_dec_str(
    value: object, name: str, *, signed: bool = False, positive: bool = False
) -> str:
    parsed = _parse_canonical_dec_str(value, name, non_negative=not signed)
    if positive and parsed <= 0:
        raise FastpathCallError(f"reth_dual_deep_2tx {name} must be positive, got {value!r}")
    return str(value)


def _dual_deep_require_strict_int(
    value: object, name: str, *, low: int = 0, high: int | None = None
) -> int:
    if type(value) is not int:
        raise FastpathCallError(
            f"reth_dual_deep_2tx {name} must be a strict int, got {type(value).__name__}"
        )
    if value < low:
        raise FastpathCallError(f"reth_dual_deep_2tx {name} must be >= {low}, got {value}")
    if high is not None and value > high:
        raise FastpathCallError(f"reth_dual_deep_2tx {name} must be <= {high}, got {value}")
    return value


def _dual_deep_require_bool(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise FastpathCallError(
            f"reth_dual_deep_2tx {name} must be a bool, got {type(value).__name__}"
        )
    return value


def _decode_reth_dual_deep_2tx_strategy(
    raw: object,
    expected_name: str,
    prefix: str,
    *,
    expect_dynamic_tick_gas: bool = False,
    min_dual_leg_reth_wei: int = 0,
) -> dict[str, Any]:
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"reth_dual_deep_2tx {prefix} must be a JSON object")
    expected_keys = (
        _RETH_DUAL_DEEP_2TX_STRATEGY_KEYS_DYNAMIC_TICK_GAS
        if expect_dynamic_tick_gas
        else _RETH_DUAL_DEEP_2TX_STRATEGY_KEYS
    )
    if len(raw) != len(expected_keys) or not expected_keys.issuperset(raw):
        _require_joint_block_exact_keys(raw, expected_keys, prefix)
    if raw["strategy"] != expected_name:
        raise FastpathCallError(
            f"reth_dual_deep_2tx {prefix}.strategy mismatch: "
            f"{raw['strategy']!r} != {expected_name!r}"
        )
    expected_cf = expected_name == "dual_deep_atomic_1tx_counterfactual"
    expected_tx = 2 if expected_name == "dual_deep_sequential_2tx" else 1
    if (
        raw["counterfactual_only"] is not expected_cf
        or raw["deployable_today"] is not (not expected_cf)
        or _dual_deep_require_strict_int(raw["tx_count"], f"{prefix}.tx_count", low=1, high=2)
        != expected_tx
    ):
        raise FastpathCallError(f"reth_dual_deep_2tx {prefix} metadata mismatch")

    feasible = _dual_deep_require_bool(raw["feasible"], f"{prefix}.feasible")
    profitable = _dual_deep_require_bool(raw["profitable"], f"{prefix}.profitable")
    reason = raw["infeasible_reason"]
    if feasible:
        if reason is not None:
            raise FastpathCallError(f"reth_dual_deep_2tx {prefix}.infeasible_reason must be null")
    elif type(reason) is not str or not reason:
        raise FastpathCallError(
            f"reth_dual_deep_2tx {prefix}.infeasible_reason must be non-empty str"
        )

    raw_inter = raw["wsteth_intermediate_wei"]
    inter_str = (
        None
        if raw_inter is None
        else _dual_deep_require_dec_str(
            raw_inter, f"{prefix}.wsteth_intermediate_wei", positive=True
        )
    )
    raw_venue = raw["wsteth_leg2_venue"]
    if raw_venue is not None and (type(raw_venue) is not str or not raw_venue):
        raise FastpathCallError(
            f"reth_dual_deep_2tx {prefix}.wsteth_leg2_venue must be str or null"
        )

    ek_bps = _dual_deep_require_strict_int(
        raw["ekubo_share_bps"], f"{prefix}.ekubo_share_bps", low=0, high=10_000
    )
    ws_bps = _dual_deep_require_strict_int(
        raw["wsteth_share_bps"], f"{prefix}.wsteth_share_bps", low=0, high=10_000
    )
    util_bps = _dual_deep_require_strict_int(
        raw["capacity_utilization_bps"], f"{prefix}.capacity_utilization_bps", low=0, high=10_000
    )
    gas_used = _dual_deep_require_strict_int(
        raw["gas_used"], f"{prefix}.gas_used", low=21_000, high=_U64_MAX
    )
    ticks_crossed = _dual_deep_require_strict_int(
        raw["ekubo_ticks_crossed"], f"{prefix}.ekubo_ticks_crossed", low=0
    )

    decoded: dict[str, Any] = {
        "breakeven_base_fee_wei": _dual_deep_require_dec_str(
            raw["breakeven_base_fee_wei"], f"{prefix}.breakeven_base_fee_wei"
        ),
        "capacity_utilization_bps": util_bps,
        "counterfactual_only": expected_cf,
        "deployable_today": not expected_cf,
        "ekubo_eth_in_wei": _dual_deep_require_dec_str(
            raw["ekubo_eth_in_wei"], f"{prefix}.ekubo_eth_in_wei"
        ),
        "ekubo_reth_burned_wei": _dual_deep_require_dec_str(
            raw["ekubo_reth_burned_wei"], f"{prefix}.ekubo_reth_burned_wei"
        ),
        "ekubo_share_bps": ek_bps,
        "ekubo_ticks_crossed": ticks_crossed,
        "eth_redeemed_wei": _dual_deep_require_dec_str(
            raw["eth_redeemed_wei"], f"{prefix}.eth_redeemed_wei"
        ),
        "feasible": feasible,
        "gas_cost_wei": _dual_deep_require_dec_str(raw["gas_cost_wei"], f"{prefix}.gas_cost_wei"),
        "gas_used": gas_used,
        "gross_profit_wei": _dual_deep_require_dec_str(
            raw["gross_profit_wei"], f"{prefix}.gross_profit_wei", signed=True
        ),
        "infeasible_reason": reason,
        "net_profit_wei": _dual_deep_require_dec_str(
            raw["net_profit_wei"], f"{prefix}.net_profit_wei", signed=True
        ),
        "policy_max_bribe_wei": _dual_deep_require_dec_str(
            raw["policy_max_bribe_wei"], f"{prefix}.policy_max_bribe_wei"
        ),
        "profitable": profitable,
        "strategy": expected_name,
        "total_eth_in_wei": _dual_deep_require_dec_str(
            raw["total_eth_in_wei"], f"{prefix}.total_eth_in_wei"
        ),
        "total_reth_burned_wei": _dual_deep_require_dec_str(
            raw["total_reth_burned_wei"], f"{prefix}.total_reth_burned_wei"
        ),
        "tx_count": expected_tx,
        "wsteth_eth_in_wei": _dual_deep_require_dec_str(
            raw["wsteth_eth_in_wei"], f"{prefix}.wsteth_eth_in_wei"
        ),
        "wsteth_intermediate_wei": inter_str,
        "wsteth_leg2_venue": raw_venue,
        "wsteth_reth_burned_wei": _dual_deep_require_dec_str(
            raw["wsteth_reth_burned_wei"], f"{prefix}.wsteth_reth_burned_wei"
        ),
        "wsteth_share_bps": ws_bps,
    }
    if expect_dynamic_tick_gas:
        decoded["wsteth_ticks_crossed"] = _dual_deep_require_strict_int(
            raw["wsteth_ticks_crossed"], f"{prefix}.wsteth_ticks_crossed", low=0
        )
    if (
        min_dual_leg_reth_wei > 0
        and feasible
        and expected_name in ("dual_deep_sequential_2tx", "dual_deep_atomic_1tx_counterfactual")
    ):
        ek_reth_val = int(decoded["ekubo_reth_burned_wei"], 10)
        ws_reth_val = int(decoded["wsteth_reth_burned_wei"], 10)
        if ek_reth_val < min_dual_leg_reth_wei or ws_reth_val < min_dual_leg_reth_wei:
            raise FastpathCallError(
                f"reth_dual_deep_2tx {prefix} dual leg below min_dual_leg_reth_wei "
                f"({ek_reth_val}, {ws_reth_val} < {min_dual_leg_reth_wei})"
            )
    return decoded


def _decode_reth_dual_deep_2tx_result(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode, validate fail-closed, and SHA-256 verify `oasis.rust-reth-dual-deep-2tx.v1`."""
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError("reth_dual_deep_2tx FFI response must be a JSON object")
    if len(raw) != len(_RETH_DUAL_DEEP_2TX_ROOT_KEYS) or not (
        _RETH_DUAL_DEEP_2TX_ROOT_KEYS.issuperset(raw)
    ):
        _require_joint_block_exact_keys(raw, _RETH_DUAL_DEEP_2TX_ROOT_KEYS, "dual_deep_2tx.root")
    _require_joint_block_isolation_flags(raw, "dual_deep_2tx.root")
    if raw["schema"] != _RETH_DUAL_DEEP_2TX_SCHEMA:
        raise FastpathCallError(
            f"reth_dual_deep_2tx schema must be {_RETH_DUAL_DEEP_2TX_SCHEMA!r}, "
            f"got {raw['schema']!r}"
        )
    if raw["shadow_only"] is not True:
        raise FastpathCallError("reth_dual_deep_2tx shadow_only must be True")

    result_sha = raw["result_sha256"]
    if type(result_sha) is not str or _LIFECYCLE_SHA256_RE.fullmatch(result_sha) is None:
        raise FastpathCallError(f"reth_dual_deep_2tx invalid result_sha256: {result_sha!r}")

    raw_params = raw["parameters"]
    if not isinstance(raw_params, Mapping):
        _require_joint_block_exact_keys(
            {}, _RETH_DUAL_DEEP_2TX_PARAM_KEYS, "dual_deep_2tx.parameters"
        )
    matched_param_set: frozenset[str] | None = None
    for candidate_keys in _RETH_DUAL_DEEP_2TX_VALID_PARAM_KEY_SETS:
        if len(raw_params) == len(candidate_keys) and candidate_keys.issuperset(raw_params):
            matched_param_set = candidate_keys
            break
    if matched_param_set is None:
        _require_joint_block_exact_keys(
            raw_params,
            _RETH_DUAL_DEEP_2TX_PARAM_KEYS,
            "dual_deep_2tx.parameters",
        )
    dynamic_tick_gas = "ekubo_per_crossed_tick_gas" in raw_params
    has_min_dual_leg = "min_dual_leg_reth_wei" in raw_params
    raw_surges_p = raw_params["surge_deposits_eth_wei"]
    raw_fees_p = raw_params["base_fees_wei"]
    if type(raw_surges_p) is not list or not (1 <= len(raw_surges_p) <= 32):
        raise FastpathCallError("reth_dual_deep_2tx parameters.surge_deposits_eth_wei invalid")
    if type(raw_fees_p) is not list or not (1 <= len(raw_fees_p) <= 16):
        raise FastpathCallError("reth_dual_deep_2tx parameters.base_fees_wei invalid")
    param_surges = [
        _dual_deep_require_dec_str(s, f"parameters.surge_deposits_eth_wei[{i}]", positive=True)
        for i, s in enumerate(raw_surges_p)
    ]
    param_fees = [
        _dual_deep_require_dec_str(f, f"parameters.base_fees_wei[{i}]")
        for i, f in enumerate(raw_fees_p)
    ]
    # Strict A-Z key insertion order for canonical `_PYDANTIC_TO_JSON` SHA-256 verification.
    parameters: dict[str, Any] = {
        "atomic_1tx_counterfactual_gas": _dual_deep_require_strict_int(
            raw_params["atomic_1tx_counterfactual_gas"],
            "parameters.atomic_1tx_counterfactual_gas",
            low=21_000,
            high=_U64_MAX,
        ),
        "base_fees_wei": param_fees,
        "bribe_share_bps": _dual_deep_require_strict_int(
            raw_params["bribe_share_bps"], "parameters.bribe_share_bps", low=0, high=10_000
        ),
        "ekubo_0d_gas": _dual_deep_require_strict_int(
            raw_params["ekubo_0d_gas"], "parameters.ekubo_0d_gas", low=21_000, high=_U64_MAX
        ),
    }
    ek_tick_gas = 0
    ws_tick_gas = 0
    if dynamic_tick_gas:
        ek_tick_gas = _dual_deep_require_strict_int(
            raw_params["ekubo_per_crossed_tick_gas"],
            "parameters.ekubo_per_crossed_tick_gas",
            low=0,
            high=_RETH_DUAL_DEEP_2TX_MAX_PER_CROSSED_TICK_GAS,
        )
        parameters["ekubo_per_crossed_tick_gas"] = ek_tick_gas
    parameters["exchange_rate_wad"] = _dual_deep_require_dec_str(
        raw_params["exchange_rate_wad"], "parameters.exchange_rate_wad", positive=True
    )
    parameters["max_ticks_per_pool"] = _dual_deep_require_strict_int(
        raw_params["max_ticks_per_pool"], "parameters.max_ticks_per_pool", low=1, high=64
    )
    min_dual_leg_val = 0
    if has_min_dual_leg:
        min_dual_leg_str = _dual_deep_require_dec_str(
            raw_params["min_dual_leg_reth_wei"],
            "parameters.min_dual_leg_reth_wei",
            positive=True,
        )
        min_dual_leg_val = int(min_dual_leg_str, 10)
        if min_dual_leg_val > _RETH_DUAL_DEEP_2TX_MAX_MIN_DUAL_LEG_RETH_WEI:
            raise FastpathCallError(
                f"reth_dual_deep_2tx parameters.min_dual_leg_reth_wei exceeds maximum "
                f"{_RETH_DUAL_DEEP_2TX_MAX_MIN_DUAL_LEG_RETH_WEI}, got {min_dual_leg_val}"
            )
        parameters["min_dual_leg_reth_wei"] = min_dual_leg_str
    parameters["min_net_profit_wei"] = _dual_deep_require_dec_str(
        raw_params["min_net_profit_wei"], "parameters.min_net_profit_wei"
    )
    parameters["recommend_1tx_savings_threshold_wei"] = _dual_deep_require_dec_str(
        raw_params["recommend_1tx_savings_threshold_wei"],
        "parameters.recommend_1tx_savings_threshold_wei",
        positive=True,
    )
    parameters["sequential_2tx_gas"] = _dual_deep_require_strict_int(
        raw_params["sequential_2tx_gas"],
        "parameters.sequential_2tx_gas",
        low=42_000,
        high=_U64_MAX,
    )
    parameters["split_grid_steps"] = _dual_deep_require_strict_int(
        raw_params["split_grid_steps"], "parameters.split_grid_steps", low=4, high=100
    )
    parameters["surge_deposits_eth_wei"] = param_surges
    if dynamic_tick_gas:
        ws_tick_gas = _dual_deep_require_strict_int(
            raw_params["wsteth_per_crossed_tick_gas"],
            "parameters.wsteth_per_crossed_tick_gas",
            low=0,
            high=_RETH_DUAL_DEEP_2TX_MAX_PER_CROSSED_TICK_GAS,
        )
        if ek_tick_gas == 0 and ws_tick_gas == 0:
            raise FastpathCallError(
                "reth_dual_deep_2tx dynamic per-crossed-tick gas fields require at least one > 0"
            )
        parameters["wsteth_per_crossed_tick_gas"] = ws_tick_gas
    parameters["wsteth_two_hop_0d_gas"] = _dual_deep_require_strict_int(
        raw_params["wsteth_two_hop_0d_gas"],
        "parameters.wsteth_two_hop_0d_gas",
        low=21_000,
        high=_U64_MAX,
    )

    raw_cap = raw["capacity_diagnostics"]
    if (
        not isinstance(raw_cap, Mapping)
        or len(raw_cap) != len(_RETH_DUAL_DEEP_2TX_CAP_KEYS)
        or not _RETH_DUAL_DEEP_2TX_CAP_KEYS.issuperset(raw_cap)
    ):
        _require_joint_block_exact_keys(
            raw_cap if isinstance(raw_cap, Mapping) else {},
            _RETH_DUAL_DEEP_2TX_CAP_KEYS,
            "dual_deep_2tx.capacity_diagnostics",
        )
    capacity_diagnostics: dict[str, Any] = {
        "combined_disjoint_max_fillable_reth_wei": _dual_deep_require_dec_str(
            raw_cap["combined_disjoint_max_fillable_reth_wei"],
            "capacity_diagnostics.combined_disjoint_max_fillable_reth_wei",
        ),
        "ekubo_direct_max_fillable_reth_wei": _dual_deep_require_dec_str(
            raw_cap["ekubo_direct_max_fillable_reth_wei"],
            "capacity_diagnostics.ekubo_direct_max_fillable_reth_wei",
        ),
        "max_surge_burnable_reth_wei": _dual_deep_require_dec_str(
            raw_cap["max_surge_burnable_reth_wei"],
            "capacity_diagnostics.max_surge_burnable_reth_wei",
            positive=True,
        ),
        "max_surge_deposit_eth_wei": _dual_deep_require_dec_str(
            raw_cap["max_surge_deposit_eth_wei"],
            "capacity_diagnostics.max_surge_deposit_eth_wei",
            positive=True,
        ),
        "wsteth_two_hop_max_fillable_reth_wei": _dual_deep_require_dec_str(
            raw_cap["wsteth_two_hop_max_fillable_reth_wei"],
            "capacity_diagnostics.wsteth_two_hop_max_fillable_reth_wei",
        ),
    }

    raw_per_surge = raw["per_surge_results"]
    if type(raw_per_surge) is not list or len(raw_per_surge) != len(param_surges):
        raise FastpathCallError("reth_dual_deep_2tx per_surge_results length mismatch")

    per_surge_results: list[dict[str, Any]] = []
    for s_idx, s_raw in enumerate(raw_per_surge):
        s_pref = f"per_surge_results[{s_idx}]"
        if (
            not isinstance(s_raw, Mapping)
            or len(s_raw) != len(_RETH_DUAL_DEEP_2TX_SURGE_KEYS)
            or not _RETH_DUAL_DEEP_2TX_SURGE_KEYS.issuperset(s_raw)
        ):
            _require_joint_block_exact_keys(
                s_raw if isinstance(s_raw, Mapping) else {}, _RETH_DUAL_DEEP_2TX_SURGE_KEYS, s_pref
            )
        surge_id = s_raw["surge_id"]
        if type(surge_id) is not str or not surge_id:
            raise FastpathCallError(f"reth_dual_deep_2tx {s_pref}.surge_id must be non-empty str")
        raw_regs = s_raw["regimes"]
        if type(raw_regs) is not list or len(raw_regs) != len(param_fees):
            raise FastpathCallError(f"reth_dual_deep_2tx {s_pref}.regimes length mismatch")

        regimes: list[dict[str, Any]] = []
        for r_idx, r_raw in enumerate(raw_regs):
            r_pref = f"{s_pref}.regimes[{r_idx}]"
            if (
                not isinstance(r_raw, Mapping)
                or len(r_raw) != len(_RETH_DUAL_DEEP_2TX_REGIME_KEYS)
                or not _RETH_DUAL_DEEP_2TX_REGIME_KEYS.issuperset(r_raw)
            ):
                _require_joint_block_exact_keys(
                    r_raw if isinstance(r_raw, Mapping) else {},
                    _RETH_DUAL_DEEP_2TX_REGIME_KEYS,
                    r_pref,
                )
            bs_venue = r_raw["best_single_venue"]
            w_dep = r_raw["winner_deployable_today"]
            w_cf = r_raw["winner_with_counterfactual_1tx"]
            if type(bs_venue) is not str or bs_venue not in _RETH_DUAL_DEEP_2TX_SINGLE_WINNERS:
                raise FastpathCallError(f"reth_dual_deep_2tx {r_pref}.best_single_venue invalid")
            if type(w_dep) is not str or w_dep not in _RETH_DUAL_DEEP_2TX_DEPLOYABLE_WINNERS:
                raise FastpathCallError(
                    f"reth_dual_deep_2tx {r_pref}.winner_deployable_today invalid"
                )
            if type(w_cf) is not str or w_cf not in _RETH_DUAL_DEEP_2TX_CF_WINNERS:
                raise FastpathCallError(
                    f"reth_dual_deep_2tx {r_pref}.winner_with_counterfactual_1tx invalid"
                )

            raw_strats = r_raw["strategies"]
            if (
                not isinstance(raw_strats, Mapping)
                or len(raw_strats) != len(_RETH_DUAL_DEEP_2TX_STRATEGY_NAMES)
                or not _RETH_DUAL_DEEP_2TX_STRATEGY_NAMES.issuperset(raw_strats)
            ):
                _require_joint_block_exact_keys(
                    raw_strats if isinstance(raw_strats, Mapping) else {},
                    _RETH_DUAL_DEEP_2TX_STRATEGY_NAMES,
                    f"{r_pref}.strategies",
                )
            strategies = {
                s_name: _decode_reth_dual_deep_2tx_strategy(
                    raw_strats[s_name],
                    s_name,
                    f"{r_pref}.strategies.{s_name}",
                    expect_dynamic_tick_gas=dynamic_tick_gas,
                    min_dual_leg_reth_wei=min_dual_leg_val,
                )
                for s_name in (
                    "dual_deep_atomic_1tx_counterfactual",
                    "dual_deep_sequential_2tx",
                    "ekubo_direct_only",
                    "wsteth_two_hop_only",
                )
            }
            regimes.append(
                {
                    "atomic_1tx_vs_2tx_actionable_net_gain_wei": _dual_deep_require_dec_str(
                        r_raw["atomic_1tx_vs_2tx_actionable_net_gain_wei"],
                        f"{r_pref}.atomic_1tx_vs_2tx_actionable_net_gain_wei",
                        signed=True,
                    ),
                    "atomic_1tx_vs_2tx_gas_savings_wei": _dual_deep_require_dec_str(
                        r_raw["atomic_1tx_vs_2tx_gas_savings_wei"],
                        f"{r_pref}.atomic_1tx_vs_2tx_gas_savings_wei",
                        signed=True,
                    ),
                    "base_fee_wei": _dual_deep_require_dec_str(
                        r_raw["base_fee_wei"], f"{r_pref}.base_fee_wei"
                    ),
                    "best_single_net_profit_wei": _dual_deep_require_dec_str(
                        r_raw["best_single_net_profit_wei"],
                        f"{r_pref}.best_single_net_profit_wei",
                    ),
                    "best_single_venue": bs_venue,
                    "counterfactual_1tx_flips_winner": _dual_deep_require_bool(
                        r_raw["counterfactual_1tx_flips_winner"],
                        f"{r_pref}.counterfactual_1tx_flips_winner",
                    ),
                    "dual_1tx_gain_vs_best_single_wei": _dual_deep_require_dec_str(
                        r_raw["dual_1tx_gain_vs_best_single_wei"],
                        f"{r_pref}.dual_1tx_gain_vs_best_single_wei",
                        signed=True,
                    ),
                    "dual_2tx_gain_vs_best_single_wei": _dual_deep_require_dec_str(
                        r_raw["dual_2tx_gain_vs_best_single_wei"],
                        f"{r_pref}.dual_2tx_gain_vs_best_single_wei",
                        signed=True,
                    ),
                    "strategies": strategies,
                    "winner_deployable_today": w_dep,
                    "winner_deployable_today_net_profit_wei": _dual_deep_require_dec_str(
                        r_raw["winner_deployable_today_net_profit_wei"],
                        f"{r_pref}.winner_deployable_today_net_profit_wei",
                    ),
                    "winner_deployable_today_policy_max_bribe_wei": _dual_deep_require_dec_str(
                        r_raw["winner_deployable_today_policy_max_bribe_wei"],
                        f"{r_pref}.winner_deployable_today_policy_max_bribe_wei",
                    ),
                    "winner_with_counterfactual_1tx": w_cf,
                    "winner_with_counterfactual_1tx_net_profit_wei": _dual_deep_require_dec_str(
                        r_raw["winner_with_counterfactual_1tx_net_profit_wei"],
                        f"{r_pref}.winner_with_counterfactual_1tx_net_profit_wei",
                    ),
                    "winner_with_counterfactual_1tx_policy_max_bribe_wei": (
                        _dual_deep_require_dec_str(
                            r_raw["winner_with_counterfactual_1tx_policy_max_bribe_wei"],
                            f"{r_pref}.winner_with_counterfactual_1tx_policy_max_bribe_wei",
                        )
                    ),
                }
            )
        per_surge_results.append(
            {
                "max_burnable_reth_wei": _dual_deep_require_dec_str(
                    s_raw["max_burnable_reth_wei"],
                    f"{s_pref}.max_burnable_reth_wei",
                    positive=True,
                ),
                "regimes": regimes,
                "surge_deposit_eth_wei": _dual_deep_require_dec_str(
                    s_raw["surge_deposit_eth_wei"],
                    f"{s_pref}.surge_deposit_eth_wei",
                    positive=True,
                ),
                "surge_id": surge_id,
            }
        )

    raw_sum = raw["summary"]
    if (
        not isinstance(raw_sum, Mapping)
        or len(raw_sum) != len(_RETH_DUAL_DEEP_2TX_SUMMARY_KEYS)
        or not _RETH_DUAL_DEEP_2TX_SUMMARY_KEYS.issuperset(raw_sum)
    ):
        _require_joint_block_exact_keys(
            raw_sum if isinstance(raw_sum, Mapping) else {},
            _RETH_DUAL_DEEP_2TX_SUMMARY_KEYS,
            "dual_deep_2tx.summary",
        )
    _require_joint_block_isolation_flags(raw_sum, "dual_deep_2tx.summary")
    if raw_sum["shadow_only"] is not True:
        raise FastpathCallError("reth_dual_deep_2tx summary.shadow_only must be True")
    if raw_sum["wsteth_curve_source"] != "explicit_pool_snapshot":
        raise FastpathCallError(
            "reth_dual_deep_2tx summary.wsteth_curve_source must be 'explicit_pool_snapshot'"
        )

    def _decode_counts(val: object, expected_keys: frozenset[str], name: str) -> dict[str, int]:
        if (
            not isinstance(val, Mapping)
            or len(val) != len(expected_keys)
            or not expected_keys.issuperset(val)
        ):
            raise FastpathCallError(f"reth_dual_deep_2tx {name} keys mismatch")
        return {
            k: _dual_deep_require_strict_int(val[k], f"{name}.{k}", low=0)
            for k in sorted(expected_keys)
        }

    sorted_fee_keys = sorted(param_fees)

    def _decode_crossover_map(val: object, name: str) -> dict[str, str | None]:
        if not isinstance(val, Mapping) or set(val.keys()) != set(sorted_fee_keys):
            raise FastpathCallError(f"reth_dual_deep_2tx {name} keys mismatch")
        out: dict[str, str | None] = {}
        for bf_k in sorted_fee_keys:
            v = val[bf_k]
            out[bf_k] = (
                None
                if v is None
                else _dual_deep_require_dec_str(v, f"{name}[{bf_k}]", positive=True)
            )
        return out

    raw_best_cell = raw_sum["best_dual_2tx_cell"]
    best_dual_2tx_cell: dict[str, Any] | None
    if raw_best_cell is None:
        best_dual_2tx_cell = None
    elif (
        isinstance(raw_best_cell, Mapping)
        and len(raw_best_cell) == len(_RETH_DUAL_DEEP_2TX_BEST_CELL_KEYS)
        and _RETH_DUAL_DEEP_2TX_BEST_CELL_KEYS.issuperset(raw_best_cell)
    ):
        best_dual_2tx_cell = {
            "base_fee_wei": _dual_deep_require_dec_str(
                raw_best_cell["base_fee_wei"], "summary.best_dual_2tx_cell.base_fee_wei"
            ),
            "dual_2tx_gain_vs_best_single_wei": _dual_deep_require_dec_str(
                raw_best_cell["dual_2tx_gain_vs_best_single_wei"],
                "summary.best_dual_2tx_cell.dual_2tx_gain_vs_best_single_wei",
                positive=True,
            ),
            "ekubo_share_bps": _dual_deep_require_strict_int(
                raw_best_cell["ekubo_share_bps"],
                "summary.best_dual_2tx_cell.ekubo_share_bps",
                low=0,
                high=10_000,
            ),
            "net_profit_wei": _dual_deep_require_dec_str(
                raw_best_cell["net_profit_wei"],
                "summary.best_dual_2tx_cell.net_profit_wei",
                signed=True,
            ),
            "surge_deposit_eth_wei": _dual_deep_require_dec_str(
                raw_best_cell["surge_deposit_eth_wei"],
                "summary.best_dual_2tx_cell.surge_deposit_eth_wei",
                positive=True,
            ),
            "wsteth_share_bps": _dual_deep_require_strict_int(
                raw_best_cell["wsteth_share_bps"],
                "summary.best_dual_2tx_cell.wsteth_share_bps",
                low=0,
                high=10_000,
            ),
        }
    else:
        raise FastpathCallError("reth_dual_deep_2tx summary.best_dual_2tx_cell invalid")

    rationale = raw_sum["recommendation_rationale"]
    if type(rationale) is not str or not rationale:
        raise FastpathCallError(
            "reth_dual_deep_2tx summary.recommendation_rationale must be non-empty str"
        )

    summary: dict[str, Any] = {
        "base_fee_count": _dual_deep_require_strict_int(
            raw_sum["base_fee_count"], "summary.base_fee_count", low=1, high=16
        ),
        "best_dual_2tx_cell": best_dual_2tx_cell,
        "counterfactual_1tx_winner_flip_count": _dual_deep_require_strict_int(
            raw_sum["counterfactual_1tx_winner_flip_count"],
            "summary.counterfactual_1tx_winner_flip_count",
            low=0,
        ),
        "counts_toward_direct_5bps_gate": False,
        "dual_1tx_wins_count": _dual_deep_require_strict_int(
            raw_sum["dual_1tx_wins_count"], "summary.dual_1tx_wins_count", low=0
        ),
        "dual_2tx_wins_count": _dual_deep_require_strict_int(
            raw_sum["dual_2tx_wins_count"], "summary.dual_2tx_wins_count", low=0
        ),
        "execution_eligible": False,
        "first_counterfactual_1tx_crossover_surge_eth_wei_by_base_fee": _decode_crossover_map(
            raw_sum["first_counterfactual_1tx_crossover_surge_eth_wei_by_base_fee"],
            "summary.first_counterfactual_1tx_crossover_surge_eth_wei_by_base_fee",
        ),
        "first_crossover_surge_eth_wei_by_base_fee": _decode_crossover_map(
            raw_sum["first_crossover_surge_eth_wei_by_base_fee"],
            "summary.first_crossover_surge_eth_wei_by_base_fee",
        ),
        "max_atomic_1tx_gas_savings_wei": _dual_deep_require_dec_str(
            raw_sum["max_atomic_1tx_gas_savings_wei"],
            "summary.max_atomic_1tx_gas_savings_wei",
        ),
        "max_dual_1tx_gain_vs_single_wei": _dual_deep_require_dec_str(
            raw_sum["max_dual_1tx_gain_vs_single_wei"],
            "summary.max_dual_1tx_gain_vs_single_wei",
        ),
        "max_dual_2tx_gain_vs_single_wei": _dual_deep_require_dec_str(
            raw_sum["max_dual_2tx_gain_vs_single_wei"],
            "summary.max_dual_2tx_gain_vs_single_wei",
        ),
        "max_feasible_1tx_gas_savings_wei": _dual_deep_require_dec_str(
            raw_sum["max_feasible_1tx_gas_savings_wei"],
            "summary.max_feasible_1tx_gas_savings_wei",
        ),
        "promotion_evaluated": False,
        "recommend_1tx_savings_threshold_wei": _dual_deep_require_dec_str(
            raw_sum["recommend_1tx_savings_threshold_wei"],
            "summary.recommend_1tx_savings_threshold_wei",
            positive=True,
        ),
        "recommend_new_1tx_contract_entrypoint": _dual_deep_require_bool(
            raw_sum["recommend_new_1tx_contract_entrypoint"],
            "summary.recommend_new_1tx_contract_entrypoint",
        ),
        "recommendation_rationale": rationale,
        "release_permitted": False,
        "shadow_only": True,
        "surge_count": _dual_deep_require_strict_int(
            raw_sum["surge_count"], "summary.surge_count", low=1, high=32
        ),
        "total_cells": _dual_deep_require_strict_int(
            raw_sum["total_cells"], "summary.total_cells", low=1
        ),
        "winner_deployable_today_counts": _decode_counts(
            raw_sum["winner_deployable_today_counts"],
            _RETH_DUAL_DEEP_2TX_DEPLOYABLE_WINNERS,
            "summary.winner_deployable_today_counts",
        ),
        "winner_with_counterfactual_1tx_counts": _decode_counts(
            raw_sum["winner_with_counterfactual_1tx_counts"],
            _RETH_DUAL_DEEP_2TX_CF_WINNERS,
            "summary.winner_with_counterfactual_1tx_counts",
        ),
        "wsteth_curve_source": "explicit_pool_snapshot",
    }

    body: dict[str, Any] = {
        "capacity_diagnostics": capacity_diagnostics,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "parameters": parameters,
        "per_surge_results": per_surge_results,
        "promotion_evaluated": False,
        "release_permitted": False,
        "schema": _RETH_DUAL_DEEP_2TX_SCHEMA,
        "shadow_only": True,
        "summary": summary,
    }
    expected_sha = hashlib.sha256(_PYDANTIC_TO_JSON(body)).hexdigest()
    if expected_sha != result_sha:
        raise FastpathCallError(
            f"reth_dual_deep_2tx result_sha256 mismatch: expected {expected_sha}, got {result_sha}"
        )
    return {**body, "result_sha256": result_sha}


def _sanitize_opportunity_lifecycle_value(
    value: object,
    path: str,
    *,
    key_name: str | None = None,
) -> object:
    """Strictly validate non-float lifecycle inputs and encode >u64/<i64 ints as base-10 strings."""
    return _sanitize_strict(value, path, _LIFECYCLE_BOOL_KEYS, key_name=key_name)


def _pack_opportunity_lifecycle_compact_wire(request: Mapping[str, Any]) -> dict[str, Any] | None:
    """Pure-C RLE columnar packer for homogeneous observation dicts; None triggers slow fallback."""
    if type(request) is not dict:
        return None
    req_keys = set(request)
    if "observations" not in req_keys or not (req_keys <= _LIFECYCLE_REQ_ALLOWED_KEYS):
        return None

    obs = request["observations"]
    if type(obs) is not list or not obs:
        return None
    if set(map(type, obs)) != _LIFECYCLE_DICT_ONLY:
        return None

    obs_lens = set(map(len, obs))
    if len(obs_lens) != 1:
        return None
    obs_len = next(iter(obs_lens))
    if obs_len not in (8, 9, 10):
        return None

    wire: dict[str, Any] = {}
    if "lags" in request:
        lags = request["lags"]
        if type(lags) not in (list, tuple) or not (
            set(map(type, lags)) <= _LIFECYCLE_INT_STR_TYPES
        ):
            return None
        wire["lags"] = list(lags)
    if "min_samples" in request:
        min_samples = request["min_samples"]
        if type(min_samples) not in _LIFECYCLE_INT_STR_TYPES:
            return None
        wire["min_samples"] = min_samples

    _groupby = itertools.groupby
    _len = len
    _list = list
    _map = map
    _str = str

    try:
        lq = _list(_map(_LIFECYCLE_GET_LQ, obs))
        if not (set(_map(type, lq)) <= _LIFECYCLE_INT_STR_TYPES):
            return None
        lq_rle = [(_str(k), _len(_list(g))) for k, g in _groupby(lq)]

        bn = _list(_map(_LIFECYCLE_GET_BN, obs))
        pid_rle = [(k, _len(_list(g))) for k, g in _groupby(_map(_LIFECYCLE_GET_PID, obs))]
        ven_rle = [(k, _len(_list(g))) for k, g in _groupby(_map(_LIFECYCLE_GET_VEN, obs))]
        rf_rle = [(k, _len(_list(g))) for k, g in _groupby(_map(_LIFECYCLE_GET_RF, obs))]
        pw = _list(_map(_LIFECYCLE_GET_PW, obs))
        gs = _list(_map(_LIFECYCLE_GET_GS, obs))
        nb = _list(_map(_LIFECYCLE_GET_NB, obs))

        if obs_len == 10:
            om_raw = _list(_map(_LIFECYCLE_GET_OM, obs))
            om: list[Any] | None = (
                None
                if (
                    set(_map(type, om_raw)) == _LIFECYCLE_INT_ONLY
                    and min(om_raw) >= 1
                    and max(om_raw) <= _U64_MAX
                )
                else om_raw
            )
            bo_raw = _list(_map(_LIFECYCLE_GET_BO, obs))
            if not (set(_map(type, bo_raw)) <= _LIFECYCLE_BOOL_ONLY):
                return None
            bo: list[Any] | None = [(k, _len(_list(g))) for k, g in _groupby(bo_raw)]
        elif obs_len == 8:
            om = None
            bo = None
        else:
            first = obs[0]
            if "observed_at_ms" in first:
                om_raw = _list(_map(_LIFECYCLE_GET_OM, obs))
                om = (
                    None
                    if (
                        set(_map(type, om_raw)) == _LIFECYCLE_INT_ONLY
                        and min(om_raw) >= 1
                        and max(om_raw) <= _U64_MAX
                    )
                    else om_raw
                )
                bo = None
            elif "burn_observed" in first:
                om = None
                bo_raw = _list(_map(_LIFECYCLE_GET_BO, obs))
                if not (set(_map(type, bo_raw)) <= _LIFECYCLE_BOOL_ONLY):
                    return None
                bo = [(k, _len(_list(g))) for k, g in _groupby(bo_raw)]
            else:
                return None
    except KeyError:
        return None

    wire["compact_columns"] = [bn, pid_rle, ven_rle, rf_rle, pw, lq_rle, gs, nb, om, bo]
    return wire


def _require_lifecycle_exact_keys(
    raw: Mapping[str, Any],
    expected: frozenset[str],
    prefix: str,
) -> None:
    keys = set(raw.keys())
    if keys != expected:
        extra = sorted(keys - expected)
        missing = sorted(expected - keys)
        raise FastpathCallError(
            f"opportunity_lifecycle FFI response {prefix} key mismatch "
            f"(extra={extra}, missing={missing})"
        )


def _require_lifecycle_isolation_flags(raw: Mapping[str, Any], prefix: str) -> None:
    for flag in _RETH_ARBITER_ISOLATION_KEYS:
        if raw.get(flag) is not False:
            raise FastpathCallError(
                f"opportunity_lifecycle FFI response {prefix}.{flag} must be strictly False"
            )


def _parse_lifecycle_int(
    value: object,
    name: str,
    *,
    low: int | None = None,
    high: int | None = None,
) -> int:
    if type(value) is int:
        parsed = value
    elif type(value) is str:
        parsed = _parse_canonical_dec_str(value, name, non_negative=(low is not None and low >= 0))
    else:
        raise FastpathCallError(
            f"opportunity_lifecycle FFI response {name} must be an int or canonical decimal str, "
            f"got {type(value).__name__}"
        )
    if low is not None and parsed < low:
        raise FastpathCallError(
            f"opportunity_lifecycle FFI response {name} must be >= {low}, got {parsed}"
        )
    if high is not None and parsed > high:
        raise FastpathCallError(
            f"opportunity_lifecycle FFI response {name} must be <= {high}, got {parsed}"
        )
    return parsed


def _parse_lifecycle_opt_int(
    value: object,
    name: str,
    *,
    low: int | None = None,
    high: int | None = None,
) -> int | None:
    if value is None:
        return None
    return _parse_lifecycle_int(value, name, low=low, high=high)


def _parse_lifecycle_str(raw: Mapping[str, Any], key: str, prefix: str) -> str:
    val = raw.get(key)
    if type(val) is not str or not val or val != val.strip():
        raise FastpathCallError(
            f"opportunity_lifecycle FFI response {prefix}.{key} must be a non-empty trimmed str"
        )
    if any(ord(ch) < 32 for ch in val):
        raise FastpathCallError(
            f"opportunity_lifecycle FFI response {prefix}.{key} contains control characters"
        )
    return val


def _parse_lifecycle_ratio(raw: object, prefix: str) -> dict[str, int]:
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(
            f"opportunity_lifecycle FFI response {prefix} must be a JSON object"
        )
    _require_lifecycle_exact_keys(raw, _LIFECYCLE_RATIO_KEYS, prefix)
    return {
        "numerator": _parse_lifecycle_int(raw.get("numerator"), f"{prefix}.numerator", low=0),
        "denominator": _parse_lifecycle_int(raw.get("denominator"), f"{prefix}.denominator", low=1),
    }


def _parse_lifecycle_opt_ratio(raw: object, prefix: str) -> dict[str, int] | None:
    if raw is None:
        return None
    return _parse_lifecycle_ratio(raw, prefix)


def _decode_lifecycle_lag_metrics(
    raw: object,
    expected_lag: int,
    prefix: str,
) -> dict[str, Any]:
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(
            f"opportunity_lifecycle FFI response {prefix} must be a JSON object"
        )
    _require_lifecycle_exact_keys(raw, _LIFECYCLE_LAG_KEYS, prefix)
    lag_blocks = _parse_lifecycle_int(raw.get("lag_blocks"), f"{prefix}.lag_blocks", low=1)
    if lag_blocks != expected_lag:
        raise FastpathCallError(
            f"opportunity_lifecycle FFI response {prefix}.lag_blocks={lag_blocks} "
            f"does not match key {expected_lag}"
        )
    return {
        "lag_blocks": lag_blocks,
        "total_lag_pairs": _parse_lifecycle_int(
            raw.get("total_lag_pairs"), f"{prefix}.total_lag_pairs", low=0
        ),
        "positive_spread_opportunities": _parse_lifecycle_int(
            raw.get("positive_spread_opportunities"),
            f"{prefix}.positive_spread_opportunities",
            low=0,
        ),
        "survived_gross_count": _parse_lifecycle_int(
            raw.get("survived_gross_count"), f"{prefix}.survived_gross_count", low=0
        ),
        "survival_gross_rate_bps": _parse_lifecycle_opt_int(
            raw.get("survival_gross_rate_bps"),
            f"{prefix}.survival_gross_rate_bps",
            low=0,
            high=_LIFECYCLE_BPS_DENOM,
        ),
        "survival_gross_exact": _parse_lifecycle_opt_ratio(
            raw.get("survival_gross_exact"), f"{prefix}.survival_gross_exact"
        ),
        "positive_net_opportunities": _parse_lifecycle_int(
            raw.get("positive_net_opportunities"), f"{prefix}.positive_net_opportunities", low=0
        ),
        "survived_net_count": _parse_lifecycle_int(
            raw.get("survived_net_count"), f"{prefix}.survived_net_count", low=0
        ),
        "survival_net_rate_bps": _parse_lifecycle_opt_int(
            raw.get("survival_net_rate_bps"),
            f"{prefix}.survival_net_rate_bps",
            low=0,
            high=_LIFECYCLE_BPS_DENOM,
        ),
        "survival_net_exact": _parse_lifecycle_opt_ratio(
            raw.get("survival_net_exact"), f"{prefix}.survival_net_exact"
        ),
        "median_residual_net_retention_bps": _parse_lifecycle_opt_int(
            raw.get("median_residual_net_retention_bps"),
            f"{prefix}.median_residual_net_retention_bps",
            low=0,
            high=_LIFECYCLE_BPS_DENOM,
        ),
    }


def _decode_lifecycle_pool_profile(
    raw: object,
    expected_pool_id: str,
    expected_lags: list[int],
    prefix: str,
) -> dict[str, Any]:
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(
            f"opportunity_lifecycle FFI response {prefix} must be a JSON object"
        )
    _require_lifecycle_exact_keys(raw, _LIFECYCLE_POOL_KEYS, prefix)

    pool_id = _parse_lifecycle_str(raw, "pool_id", prefix)
    if pool_id != expected_pool_id or pool_id != pool_id.lower():
        raise FastpathCallError(
            f"opportunity_lifecycle FFI response {prefix}.pool_id mismatch: {pool_id!r}"
        )
    venue = _parse_lifecycle_str(raw, "venue", prefix)
    route_family = _parse_lifecycle_str(raw, "route_family", prefix)
    if route_family not in _LIFECYCLE_ROUTE_FAMILIES:
        raise FastpathCallError(
            f"opportunity_lifecycle FFI response {prefix}.route_family invalid: {route_family!r}"
        )
    scheduling_tier = _parse_lifecycle_str(raw, "scheduling_tier", prefix)
    if scheduling_tier not in _LIFECYCLE_SCHEDULING_TIER_SET:
        raise FastpathCallError(
            f"opportunity_lifecycle FFI response {prefix}.scheduling_tier invalid: "
            f"{scheduling_tier!r}"
        )
    classification_reason = _parse_lifecycle_str(raw, "classification_reason", prefix)

    sufficient_samples = raw.get("sufficient_samples")
    if type(sufficient_samples) is not bool:
        raise FastpathCallError(
            f"opportunity_lifecycle FFI response {prefix}.sufficient_samples must be a strict bool"
        )

    raw_lags = raw.get("lag_metrics")
    if type(raw_lags) is not dict and not isinstance(raw_lags, Mapping):
        raise FastpathCallError(
            f"opportunity_lifecycle FFI response {prefix}.lag_metrics must be a JSON object"
        )
    expected_lag_keys = frozenset(str(lag) for lag in expected_lags)
    _require_lifecycle_exact_keys(raw_lags, expected_lag_keys, f"{prefix}.lag_metrics")
    lag_metrics = {
        str(lag): _decode_lifecycle_lag_metrics(
            raw_lags[str(lag)], lag, f"{prefix}.lag_metrics[{lag}]"
        )
        for lag in expected_lags
    }

    return {
        "pool_id": pool_id,
        "venue": venue,
        "route_family": route_family,
        "observations_count": _parse_lifecycle_int(
            raw.get("observations_count"), f"{prefix}.observations_count", low=1
        ),
        "first_block_number": _parse_lifecycle_int(
            raw.get("first_block_number"), f"{prefix}.first_block_number", low=1
        ),
        "last_block_number": _parse_lifecycle_int(
            raw.get("last_block_number"), f"{prefix}.last_block_number", low=1
        ),
        "block_gaps_count": _parse_lifecycle_int(
            raw.get("block_gaps_count"), f"{prefix}.block_gaps_count", low=0
        ),
        "contiguous_step_pairs": _parse_lifecycle_int(
            raw.get("contiguous_step_pairs"), f"{prefix}.contiguous_step_pairs", low=0
        ),
        "price_change_count": _parse_lifecycle_int(
            raw.get("price_change_count"), f"{prefix}.price_change_count", low=0
        ),
        "price_change_rate_bps": _parse_lifecycle_opt_int(
            raw.get("price_change_rate_bps"),
            f"{prefix}.price_change_rate_bps",
            low=0,
            high=_LIFECYCLE_BPS_DENOM,
        ),
        "price_change_rate_exact": _parse_lifecycle_opt_ratio(
            raw.get("price_change_rate_exact"), f"{prefix}.price_change_rate_exact"
        ),
        "liquidity_change_count": _parse_lifecycle_int(
            raw.get("liquidity_change_count"), f"{prefix}.liquidity_change_count", low=0
        ),
        "liquidity_change_rate_bps": _parse_lifecycle_opt_int(
            raw.get("liquidity_change_rate_bps"),
            f"{prefix}.liquidity_change_rate_bps",
            low=0,
            high=_LIFECYCLE_BPS_DENOM,
        ),
        "liquidity_change_rate_exact": _parse_lifecycle_opt_ratio(
            raw.get("liquidity_change_rate_exact"), f"{prefix}.liquidity_change_rate_exact"
        ),
        "median_abs_price_delta_bps": _parse_lifecycle_opt_int(
            raw.get("median_abs_price_delta_bps"), f"{prefix}.median_abs_price_delta_bps", low=0
        ),
        "p95_abs_price_delta_bps": _parse_lifecycle_opt_int(
            raw.get("p95_abs_price_delta_bps"), f"{prefix}.p95_abs_price_delta_bps", low=0
        ),
        "burn_competition_blocks": _parse_lifecycle_int(
            raw.get("burn_competition_blocks"), f"{prefix}.burn_competition_blocks", low=0
        ),
        "burn_competition_rate_bps": _parse_lifecycle_int(
            raw.get("burn_competition_rate_bps"),
            f"{prefix}.burn_competition_rate_bps",
            low=0,
            high=_LIFECYCLE_BPS_DENOM,
        ),
        "burn_competition_rate_exact": _parse_lifecycle_ratio(
            raw.get("burn_competition_rate_exact"), f"{prefix}.burn_competition_rate_exact"
        ),
        "lag_metrics": lag_metrics,
        "lag1_positive_net_opportunities": _parse_lifecycle_int(
            raw.get("lag1_positive_net_opportunities"),
            f"{prefix}.lag1_positive_net_opportunities",
            low=0,
        ),
        "lag1_survival_net_rate_bps": _parse_lifecycle_opt_int(
            raw.get("lag1_survival_net_rate_bps"),
            f"{prefix}.lag1_survival_net_rate_bps",
            low=0,
            high=_LIFECYCLE_BPS_DENOM,
        ),
        "min_samples": _parse_lifecycle_int(raw.get("min_samples"), f"{prefix}.min_samples", low=1),
        "sufficient_samples": sufficient_samples,
        "scheduling_tier": scheduling_tier,
        "classification_reason": classification_reason,
    }


def _decode_opportunity_lifecycle_result(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode, validate fail-closed, and verify the SHA-256 seal of a lifecycle FFI payload."""
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError("opportunity_lifecycle FFI response must be a JSON object")
    _require_lifecycle_exact_keys(raw, _LIFECYCLE_ROOT_KEYS, "root")
    _require_lifecycle_isolation_flags(raw, "root")

    if raw.get("schema") != _LIFECYCLE_MODEL_SCHEMA:
        raise FastpathCallError(
            f"opportunity_lifecycle FFI response schema must be {_LIFECYCLE_MODEL_SCHEMA!r}, "
            f"got {raw.get('schema')!r}"
        )

    raw_lags = raw.get("lags")
    if type(raw_lags) is not list or not raw_lags:
        raise FastpathCallError("opportunity_lifecycle FFI response lags must be a non-empty list")
    lags: list[int] = []
    prev_lag = 0
    for idx, item in enumerate(raw_lags):
        lag = _parse_lifecycle_int(item, f"lags[{idx}]", low=1)
        if lag <= prev_lag:
            raise FastpathCallError(
                f"opportunity_lifecycle FFI response lags must be strictly ascending: {raw_lags!r}"
            )
        prev_lag = lag
        lags.append(lag)

    min_samples = _parse_lifecycle_int(raw.get("min_samples"), "min_samples", low=1)
    total_observations = _parse_lifecycle_int(
        raw.get("total_observations"), "total_observations", low=1
    )
    pool_count = _parse_lifecycle_int(raw.get("pool_count"), "pool_count", low=1)

    raw_tier_counts = raw.get("tier_counts")
    if type(raw_tier_counts) is not dict and not isinstance(raw_tier_counts, Mapping):
        raise FastpathCallError(
            "opportunity_lifecycle FFI response tier_counts must be a JSON object"
        )
    _require_lifecycle_exact_keys(raw_tier_counts, _LIFECYCLE_SCHEDULING_TIER_SET, "tier_counts")
    tier_counts = {
        tier: _parse_lifecycle_int(raw_tier_counts[tier], f"tier_counts.{tier}", low=0)
        for tier in _LIFECYCLE_SCHEDULING_TIERS
    }
    if sum(tier_counts.values()) != pool_count:
        raise FastpathCallError(
            "opportunity_lifecycle FFI response tier_counts sum does not match pool_count"
        )

    raw_pools = raw.get("pools")
    if type(raw_pools) is not dict and not isinstance(raw_pools, Mapping):
        raise FastpathCallError("opportunity_lifecycle FFI response pools must be a JSON object")
    if len(raw_pools) != pool_count:
        raise FastpathCallError(
            f"opportunity_lifecycle FFI response pools count ({len(raw_pools)}) "
            f"does not match pool_count ({pool_count})"
        )
    pools: dict[str, dict[str, Any]] = {}
    for pool_id in sorted(raw_pools):
        if type(pool_id) is not str or not pool_id or pool_id != pool_id.lower():
            raise FastpathCallError(
                f"opportunity_lifecycle FFI response invalid pool key: {pool_id!r}"
            )
        pools[pool_id] = _decode_lifecycle_pool_profile(
            raw_pools[pool_id], pool_id, lags, f"pools[{pool_id}]"
        )

    digest = raw.get("model_sha256")
    if type(digest) is not str or _LIFECYCLE_SHA256_RE.fullmatch(digest) is None:
        raise FastpathCallError(
            f"opportunity_lifecycle FFI response invalid model_sha256: {digest!r}"
        )

    unsigned_body: dict[str, Any] = {
        "schema": _LIFECYCLE_MODEL_SCHEMA,
        "lags": lags,
        "min_samples": min_samples,
        "total_observations": total_observations,
        "pool_count": pool_count,
        "tier_counts": tier_counts,
        "pools": pools,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    expected_sha256 = hashlib.sha256(
        _CANONICAL_JSON_ENCODER.encode(unsigned_body).encode("utf-8")
    ).hexdigest()
    if expected_sha256 != digest:
        raise FastpathCallError(
            "opportunity_lifecycle FFI response model_sha256 verification failed"
        )

    return {**unsigned_body, "model_sha256": digest}


_LIFECYCLE_WIRE_PREFIX: Final[bytes] = b'{"ok":true,"result":'
_LIFECYCLE_WIRE_MID: Final[bytes] = b',"model_sha256":"'
_LIFECYCLE_WIRE_SUFFIX: Final[bytes] = b'"}}'


def _decode_opportunity_lifecycle_result_fast(
    raw_bytes: bytes,
    root: dict[str, Any],
) -> dict[str, Any] | None:
    """Zero-allocation fail-closed validator for freshly parsed Rust lifecycle FFI JSON.

    Verifies exact key counts, locked False authority flags, enums, integer ranges, and
    cryptographic SHA-256 seal directly over the canonical wire body; returns None on any
    anomaly so the caller falls back to `_decode_opportunity_lifecycle_result` for diagnostics.
    """
    _type = type
    _int = int
    _str = str
    _dict = dict
    _list = list
    _bool = bool
    _len = len
    bps_max = _LIFECYCLE_BPS_DENOM
    fams = _LIFECYCLE_ROUTE_FAMILIES
    tiers = _LIFECYCLE_SCHEDULING_TIER_SET

    if (
        _len(root) != 12
        or root.get("schema") != _LIFECYCLE_MODEL_SCHEMA
        or root.get("execution_eligible") is not False
        or root.get("release_permitted") is not False
        or root.get("promotion_evaluated") is not False
        or root.get("counts_toward_direct_5bps_gate") is not False
    ):
        return None

    digest: Any = root.get("model_sha256")
    if _type(digest) is not _str or _len(digest) != 64:
        return None

    # Verify cryptographic SHA-256 over the exact canonical unsigned JSON body bytes.
    if (
        _len(raw_bytes) <= 105
        or not raw_bytes.startswith(_LIFECYCLE_WIRE_PREFIX)
        or not raw_bytes.endswith(_LIFECYCLE_WIRE_SUFFIX)
        or raw_bytes[-84:-67] != _LIFECYCLE_WIRE_MID
    ):
        return None
    digest_bytes = raw_bytes[-67:-3]
    if digest_bytes != digest.encode("ascii", "ignore"):
        return None
    h = hashlib.sha256(raw_bytes[20:-84])
    h.update(b"}")
    if h.hexdigest() != digest:
        return None

    lags: Any = root.get("lags")
    if _type(lags) is not _list or not lags:
        return None
    prev_lag = 0
    lag_strs: list[str] = []
    for item in lags:
        if _type(item) is not _int or item <= prev_lag:
            return None
        prev_lag = item
        lag_strs.append(_str(item))
    n_lags = _len(lags)

    min_samples: Any = root.get("min_samples")
    total_obs: Any = root.get("total_observations")
    pool_count: Any = root.get("pool_count")
    if (
        _type(min_samples) is not _int
        or min_samples < 1
        or _type(total_obs) is not _int
        or total_obs < 1
        or _type(pool_count) is not _int
        or pool_count < 1
    ):
        return None

    tc: Any = root.get("tier_counts")
    if _type(tc) is not _dict or _len(tc) != 4:
        return None
    tc_sum = 0
    try:
        for tname in _LIFECYCLE_SCHEDULING_TIERS:
            v = tc[tname]
            if _type(v) is not _int or v < 0:
                return None
            tc_sum += v
    except KeyError:
        return None
    if tc_sum != pool_count:
        return None

    pools: Any = root.get("pools")
    if _type(pools) is not _dict or _len(pools) != pool_count:
        return None

    def _ok_ratio(r: Any) -> bool:
        if _type(r) is not _dict or _len(r) != 2:
            return False
        n = r.get("numerator")
        d = r.get("denominator")
        return _type(n) is _int and n >= 0 and _type(d) is _int and d >= 1

    try:
        for pid, p in pools.items():
            if (
                _type(pid) is not _str
                or not pid
                or pid != pid.lower()
                or _type(p) is not _dict
                or _len(p) != 26
            ):
                return None
            if (
                p["pool_id"] != pid
                or _type(p["venue"]) is not _str
                or not p["venue"]
                or p["route_family"] not in fams
                or p["scheduling_tier"] not in tiers
                or _type(p["classification_reason"]) is not _str
                or not p["classification_reason"]
                or _type(p["sufficient_samples"]) is not _bool
            ):
                return None
            if (
                _type(p["observations_count"]) is not _int
                or p["observations_count"] < 1
                or _type(p["first_block_number"]) is not _int
                or p["first_block_number"] < 1
                or _type(p["last_block_number"]) is not _int
                or p["last_block_number"] < 1
                or _type(p["min_samples"]) is not _int
                or p["min_samples"] < 1
                or _type(p["block_gaps_count"]) is not _int
                or p["block_gaps_count"] < 0
                or _type(p["contiguous_step_pairs"]) is not _int
                or p["contiguous_step_pairs"] < 0
                or _type(p["price_change_count"]) is not _int
                or p["price_change_count"] < 0
                or _type(p["liquidity_change_count"]) is not _int
                or p["liquidity_change_count"] < 0
                or _type(p["burn_competition_blocks"]) is not _int
                or p["burn_competition_blocks"] < 0
                or _type(p["burn_competition_rate_bps"]) is not _int
                or not (0 <= p["burn_competition_rate_bps"] <= bps_max)
                or _type(p["lag1_positive_net_opportunities"]) is not _int
                or p["lag1_positive_net_opportunities"] < 0
                or not _ok_ratio(p["burn_competition_rate_exact"])
            ):
                return None
            for k in (
                "price_change_rate_bps",
                "liquidity_change_rate_bps",
                "lag1_survival_net_rate_bps",
            ):
                ov = p[k]
                if ov is not None and (_type(ov) is not _int or not (0 <= ov <= bps_max)):
                    return None
            for k in ("median_abs_price_delta_bps", "p95_abs_price_delta_bps"):
                ov = p[k]
                if ov is not None and (_type(ov) is not _int or ov < 0):
                    return None
            for k in ("price_change_rate_exact", "liquidity_change_rate_exact"):
                rv = p[k]
                if rv is not None and not _ok_ratio(rv):
                    return None
            lm = p["lag_metrics"]
            if _type(lm) is not _dict or _len(lm) != n_lags:
                return None
            for lag_val, lag_key in zip(lags, lag_strs, strict=True):
                m = lm[lag_key]
                if _type(m) is not _dict or _len(m) != 11 or m["lag_blocks"] != lag_val:
                    return None
                if (
                    _type(m["total_lag_pairs"]) is not _int
                    or m["total_lag_pairs"] < 0
                    or _type(m["positive_spread_opportunities"]) is not _int
                    or m["positive_spread_opportunities"] < 0
                    or _type(m["survived_gross_count"]) is not _int
                    or m["survived_gross_count"] < 0
                    or _type(m["positive_net_opportunities"]) is not _int
                    or m["positive_net_opportunities"] < 0
                    or _type(m["survived_net_count"]) is not _int
                    or m["survived_net_count"] < 0
                ):
                    return None
                for k in (
                    "survival_gross_rate_bps",
                    "survival_net_rate_bps",
                    "median_residual_net_retention_bps",
                ):
                    ov = m[k]
                    if ov is not None and (_type(ov) is not _int or not (0 <= ov <= bps_max)):
                        return None
                for k in ("survival_gross_exact", "survival_net_exact"):
                    rv = m[k]
                    if rv is not None and not _ok_ratio(rv):
                        return None
    except KeyError:
        return None

    return root


class FastpathBridge:
    """Thread-safe ctypes JSON FFI bridge to the Rust `oasis_core` shared library."""

    def __init__(self, lib_path: Path | None = None) -> None:
        self._lib_path = resolve_lib_path(lib_path)
        try:
            cdll = ctypes.CDLL(str(self._lib_path))
        except OSError as exc:
            raise FastpathUnavailableError(
                f"failed to load native library {self._lib_path}: {exc}"
            ) from exc

        try:
            eval_fn = cdll.oasis_core_eval_json
            free_fn = cdll.oasis_core_free_str
        except AttributeError as exc:
            raise FastpathUnavailableError(
                f"native library {self._lib_path} is missing expected FFI exports: {exc}"
            ) from exc

        eval_fn.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
        eval_fn.restype = ctypes.c_void_p
        free_fn.argtypes = [ctypes.c_void_p]
        free_fn.restype = None

        eval_reth_burn_fn = getattr(cdll, "oasis_evaluate_reth_burn_json", None)
        if eval_reth_burn_fn is not None:
            eval_reth_burn_fn.argtypes = [ctypes.c_char_p]
            eval_reth_burn_fn.restype = ctypes.c_void_p

        eval_cl_depth_fn = getattr(cdll, "oasis_evaluate_cl_depth_json", None)
        if eval_cl_depth_fn is not None:
            eval_cl_depth_fn.argtypes = [ctypes.c_char_p]
            eval_cl_depth_fn.restype = ctypes.c_void_p

        optimize_cl_split_fn = getattr(cdll, "oasis_optimize_cl_split_json", None)
        if optimize_cl_split_fn is not None:
            optimize_cl_split_fn.argtypes = [ctypes.c_char_p]
            optimize_cl_split_fn.restype = ctypes.c_void_p

        optimize_cl_split_ladder_fn = getattr(cdll, "oasis_optimize_cl_split_ladder_json", None)
        if optimize_cl_split_ladder_fn is not None:
            optimize_cl_split_ladder_fn.argtypes = [ctypes.c_char_p]
            optimize_cl_split_ladder_fn.restype = ctypes.c_void_p

        scan_tick_bitmaps_fn = getattr(cdll, "oasis_scan_tick_bitmaps_json", None)
        if scan_tick_bitmaps_fn is not None:
            scan_tick_bitmaps_fn.argtypes = [ctypes.c_char_p]
            scan_tick_bitmaps_fn.restype = ctypes.c_void_p

        eval_reth_block_fn = getattr(cdll, "oasis_evaluate_reth_block_json", None)
        if eval_reth_block_fn is not None:
            eval_reth_block_fn.argtypes = [ctypes.c_char_p]
            eval_reth_block_fn.restype = ctypes.c_void_p

        eval_wsteth_two_hop_fn = getattr(cdll, "oasis_evaluate_wsteth_two_hop_json", None)
        if eval_wsteth_two_hop_fn is not None:
            eval_wsteth_two_hop_fn.argtypes = [ctypes.c_char_p]
            eval_wsteth_two_hop_fn.restype = ctypes.c_void_p

        arbitrate_reth_burn_fn = getattr(cdll, "oasis_arbitrate_reth_burn_json", None)
        if arbitrate_reth_burn_fn is not None:
            arbitrate_reth_burn_fn.argtypes = [ctypes.c_char_p]
            arbitrate_reth_burn_fn.restype = ctypes.c_void_p

        calibrate_opportunity_lifecycle_fn = getattr(
            cdll, "oasis_calibrate_opportunity_lifecycle_json", None
        )
        if calibrate_opportunity_lifecycle_fn is not None:
            calibrate_opportunity_lifecycle_fn.argtypes = [ctypes.c_char_p]
            calibrate_opportunity_lifecycle_fn.restype = ctypes.c_void_p

        eval_reth_joint_block_fn = getattr(cdll, "oasis_evaluate_reth_joint_block_json", None)
        if eval_reth_joint_block_fn is not None:
            eval_reth_joint_block_fn.argtypes = [ctypes.c_char_p]
            eval_reth_joint_block_fn.restype = ctypes.c_void_p

        eval_reth_joint_block_verdict_fn = getattr(
            cdll, "oasis_evaluate_reth_joint_block_verdict_json", None
        )
        if eval_reth_joint_block_verdict_fn is not None:
            eval_reth_joint_block_verdict_fn.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
            eval_reth_joint_block_verdict_fn.restype = ctypes.c_void_p

        eval_reth_joint_block_size_sweep_fn = getattr(
            cdll, "oasis_evaluate_reth_joint_block_size_sweep_json", None
        )
        if eval_reth_joint_block_size_sweep_fn is not None:
            eval_reth_joint_block_size_sweep_fn.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
            eval_reth_joint_block_size_sweep_fn.restype = ctypes.c_void_p

        schedule_reth_heterogeneous_batch_fn = getattr(
            cdll, "oasis_schedule_reth_heterogeneous_batch_json", None
        )
        if schedule_reth_heterogeneous_batch_fn is not None:
            schedule_reth_heterogeneous_batch_fn.argtypes = [ctypes.c_char_p]
            schedule_reth_heterogeneous_batch_fn.restype = ctypes.c_void_p

        eval_reth_dual_deep_2tx_fn = getattr(cdll, "oasis_evaluate_reth_dual_deep_2tx_json", None)
        if eval_reth_dual_deep_2tx_fn is not None:
            eval_reth_dual_deep_2tx_fn.argtypes = [ctypes.c_char_p]
            eval_reth_dual_deep_2tx_fn.restype = ctypes.c_void_p

        self._cdll = cdll
        self._eval_fn = eval_fn
        self._free_fn = free_fn
        self._eval_reth_burn_fn = eval_reth_burn_fn
        self._eval_cl_depth_fn = eval_cl_depth_fn
        self._optimize_cl_split_fn = optimize_cl_split_fn
        self._optimize_cl_split_ladder_fn = optimize_cl_split_ladder_fn
        self._scan_tick_bitmaps_fn = scan_tick_bitmaps_fn
        self._eval_reth_block_fn = eval_reth_block_fn
        self._eval_wsteth_two_hop_fn = eval_wsteth_two_hop_fn
        self._arbitrate_reth_burn_fn = arbitrate_reth_burn_fn
        self._calibrate_opportunity_lifecycle_fn = calibrate_opportunity_lifecycle_fn
        self._eval_reth_joint_block_fn = eval_reth_joint_block_fn
        self._eval_reth_joint_block_verdict_fn = eval_reth_joint_block_verdict_fn
        self._eval_reth_joint_block_size_sweep_fn = eval_reth_joint_block_size_sweep_fn
        self._schedule_reth_heterogeneous_batch_fn = schedule_reth_heterogeneous_batch_fn
        self._eval_reth_dual_deep_2tx_fn = eval_reth_dual_deep_2tx_fn
        self._v4_bitmap_steps_confirmed = False
        self._legacy_bitmap_steps_confirmed = False

    @property
    def lib_path(self) -> Path:
        return self._lib_path

    def require_v4_bitmap_steps(self) -> None:
        if not self._v4_bitmap_steps_confirmed:
            caps = self.eval_json({"cmd": "graph_session_capabilities"}).get("capabilities")
            if not isinstance(caps, list) or "v4_bitmap_steps" not in caps:
                raise FastpathCallError("native graph lacks V4 bitmap-step support")
            self._v4_bitmap_steps_confirmed = True

    def require_legacy_bitmap_steps(self) -> None:
        if not self._legacy_bitmap_steps_confirmed:
            caps = self.eval_json({"cmd": "graph_session_capabilities"}).get("capabilities")
            if not isinstance(caps, list) or "legacy_bitmap_steps" not in caps:
                raise FastpathCallError("native graph lacks legacy bitmap-step support")
            self._legacy_bitmap_steps_confirmed = True

    def eval_json(self, command: Mapping[str, object]) -> dict[str, Any]:
        """Send one JSON command to `oasis_core_eval_json` and unwrap the response."""
        try:
            payload = json.dumps(command, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(f"invalid FFI request payload: {exc}") from exc

        ptr: int | None = self._eval_fn(payload, len(payload))
        if not ptr:
            raise FastpathCallError("oasis_core_eval_json returned null pointer")

        try:
            raw_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
        finally:
            self._free_fn(ptr)

        if raw_bytes is None:
            raise FastpathCallError("oasis_core_eval_json returned empty C string")

        try:
            decoded: object = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FastpathCallError(f"invalid JSON from oasis_core_eval_json: {exc}") from exc

        if not isinstance(decoded, dict):
            raise FastpathCallError("FFI response must be a JSON object")
        if decoded.get("ok") is not True:
            raise FastpathCallError(str(decoded.get("error", "unknown fastpath error")))

        result = decoded.get("result")
        if not isinstance(result, dict):
            raise FastpathCallError("FFI response result must be a JSON object")
        return result

    def ping(self) -> dict[str, str]:
        result = self.eval_json({"cmd": "ping"})
        return {str(k): str(v) for k, v in result.items()}

    def sqrt_price_at_tick(self, tick: int) -> int:
        checked_tick = require_int(tick, "tick")
        result = self.eval_json({"cmd": "sqrt_price_at_tick", "tick": checked_tick})
        return parse_int_str(result.get("sqrt_price_x96"), "sqrt_price_x96")

    def amount_deltas(
        self,
        sqrt_price_a_x96: int,
        sqrt_price_b_x96: int,
        liquidity: int,
        *,
        round_up: bool,
    ) -> tuple[int, int]:
        a = require_int(sqrt_price_a_x96, "sqrt_price_a_x96", non_negative=True)
        b = require_int(sqrt_price_b_x96, "sqrt_price_b_x96", non_negative=True)
        liq = require_int(liquidity, "liquidity", non_negative=True)
        if not isinstance(round_up, bool):
            raise TypeError("round_up must be a boolean")
        result = self.eval_json(
            {
                "cmd": "amount_deltas",
                "sqrt_price_a_x96": str(a),
                "sqrt_price_b_x96": str(b),
                "liquidity": str(liq),
                "round_up": round_up,
            }
        )
        return (
            parse_int_str(result.get("amount0"), "amount0"),
            parse_int_str(result.get("amount1"), "amount1"),
        )

    def amount0_delta(
        self,
        sqrt_price_a_x96: int,
        sqrt_price_b_x96: int,
        liquidity: int,
        *,
        round_up: bool,
    ) -> int:
        amount0, _ = self.amount_deltas(
            sqrt_price_a_x96,
            sqrt_price_b_x96,
            liquidity,
            round_up=round_up,
        )
        return amount0

    def amount1_delta(
        self,
        sqrt_price_a_x96: int,
        sqrt_price_b_x96: int,
        liquidity: int,
        *,
        round_up: bool,
    ) -> int:
        _, amount1 = self.amount_deltas(
            sqrt_price_a_x96,
            sqrt_price_b_x96,
            liquidity,
            round_up=round_up,
        )
        return amount1

    def amounts_for_liquidity(
        self,
        sqrt_price_x96: int,
        sqrt_price_lower_x96: int,
        sqrt_price_upper_x96: int,
        liquidity: int,
        *,
        round_up: bool = False,
    ) -> tuple[int, int]:
        p = require_int(sqrt_price_x96, "sqrt_price_x96", non_negative=True)
        lo = require_int(sqrt_price_lower_x96, "sqrt_price_lower_x96", non_negative=True)
        hi = require_int(sqrt_price_upper_x96, "sqrt_price_upper_x96", non_negative=True)
        liq = require_int(liquidity, "liquidity", non_negative=True)
        if not isinstance(round_up, bool):
            raise TypeError("round_up must be a boolean")
        result = self.eval_json(
            {
                "cmd": "amounts_for_liquidity",
                "sqrt_price_x96": str(p),
                "sqrt_price_lower_x96": str(lo),
                "sqrt_price_upper_x96": str(hi),
                "liquidity": str(liq),
                "round_up": round_up,
            }
        )
        return (
            parse_int_str(result.get("amount0"), "amount0"),
            parse_int_str(result.get("amount1"), "amount1"),
        )

    def read_aleph_bbo(
        self,
        path: Path,
        num_symbols: int,
        symbol_id: int,
        exchange_id: int,
    ) -> dict[str, Any]:
        return self.eval_json(
            {
                "cmd": "read_aleph_bbo",
                "path": str(path),
                "num_symbols": require_int(num_symbols, "num_symbols", non_negative=True),
                "symbol_id": require_int(symbol_id, "symbol_id", non_negative=True),
                "exchange_id": require_int(exchange_id, "exchange_id", non_negative=True),
            }
        )

    def write_synthetic_aleph_shm(
        self,
        path: Path,
        num_symbols: int,
        updates: Sequence[Mapping[str, object]],
    ) -> int:
        result = self.eval_json(
            {
                "cmd": "write_synthetic_aleph_shm",
                "path": str(path),
                "num_symbols": require_int(num_symbols, "num_symbols", non_negative=True),
                "updates": list(updates),
            }
        )
        written = result.get("written")
        if isinstance(written, bool) or not isinstance(written, int):
            raise FastpathCallError("invalid written count from write_synthetic_aleph_shm")
        return written

    def audit_ring_init(self, path: Path) -> dict[str, Any]:
        return self.eval_json({"cmd": "audit_ring_init", "path": str(path)})

    def evaluate_reth_burn(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Evaluate an rETH burn regime + EV request via `oasis_evaluate_reth_burn_json`."""
        if self._eval_reth_burn_fn is None:
            raise FastpathCallError(
                f"native library {self._lib_path} lacks oasis_evaluate_reth_burn_json export"
            )
        if not isinstance(payload, Mapping):
            raise TypeError("payload must be a mapping")

        sanitized = _sanitize_reth_burn_value(payload, "payload")
        try:
            encoded = json.dumps(sanitized, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(f"invalid rETH burn FFI request payload: {exc}") from exc
        if b"\x00" in encoded:
            raise FastpathCallError("rETH burn FFI request payload contains interior NUL byte")

        ptr: int | None = self._eval_reth_burn_fn(encoded)
        if not ptr:
            raise FastpathCallError("oasis_evaluate_reth_burn_json returned null pointer")

        try:
            raw_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
        finally:
            self._free_fn(ptr)

        if raw_bytes is None:
            raise FastpathCallError("oasis_evaluate_reth_burn_json returned empty C string")

        try:
            decoded: object = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FastpathCallError(
                f"invalid JSON from oasis_evaluate_reth_burn_json: {exc}"
            ) from exc

        if not isinstance(decoded, dict):
            raise FastpathCallError("rETH burn FFI response must be a JSON object")
        if decoded.get("ok") is not True:
            raise FastpathCallError(str(decoded.get("error", "unknown rETH burn fastpath error")))

        result = decoded.get("result")
        if not isinstance(result, dict):
            raise FastpathCallError("rETH burn FFI response result must be a JSON object")
        return _decode_reth_burn_result(result)

    def evaluate_cl_depth(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Evaluate a CL depth & venue size-ladder request via `oasis_evaluate_cl_depth_json`."""
        if self._eval_cl_depth_fn is None:
            raise FastpathCallError(
                f"native library {self._lib_path} lacks oasis_evaluate_cl_depth_json export"
            )
        if not isinstance(request, Mapping):
            raise TypeError("request must be a mapping")

        sanitized = _sanitize_cl_depth_value(request, "request")
        try:
            encoded = json.dumps(sanitized, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(f"invalid CL depth FFI request payload: {exc}") from exc
        if b"\x00" in encoded:
            raise FastpathCallError("CL depth FFI request payload contains interior NUL byte")

        ptr: int | None = self._eval_cl_depth_fn(encoded)
        if not ptr:
            raise FastpathCallError("oasis_evaluate_cl_depth_json returned null pointer")

        try:
            raw_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
        finally:
            self._free_fn(ptr)

        if raw_bytes is None:
            raise FastpathCallError("oasis_evaluate_cl_depth_json returned empty C string")

        try:
            decoded: object = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FastpathCallError(
                f"invalid JSON from oasis_evaluate_cl_depth_json: {exc}"
            ) from exc

        if not isinstance(decoded, dict):
            raise FastpathCallError("CL depth FFI response must be a JSON object")
        if decoded.get("ok") is not True:
            raise FastpathCallError(str(decoded.get("error", "unknown CL depth fastpath error")))

        result = decoded.get("result")
        if not isinstance(result, dict):
            raise FastpathCallError("CL depth FFI response result must be a JSON object")
        return _decode_cl_depth_result(result)

    def optimize_cl_split(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Evaluate a multi-tick CL gas-aware split ladder via `oasis_optimize_cl_split_json`."""
        if self._optimize_cl_split_fn is None:
            raise FastpathCallError(
                f"native library {self._lib_path} lacks oasis_optimize_cl_split_json export"
            )
        if not isinstance(request, Mapping):
            raise TypeError("request must be a mapping")

        sanitized = _sanitize_cl_depth_value(request, "request")
        try:
            encoded = json.dumps(sanitized, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(f"invalid CL split FFI request payload: {exc}") from exc
        if b"\x00" in encoded:
            raise FastpathCallError("CL split FFI request payload contains interior NUL byte")

        ptr: int | None = self._optimize_cl_split_fn(encoded)
        if not ptr:
            raise FastpathCallError("oasis_optimize_cl_split_json returned null pointer")

        try:
            raw_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
        finally:
            self._free_fn(ptr)

        if raw_bytes is None:
            raise FastpathCallError("oasis_optimize_cl_split_json returned empty C string")

        try:
            decoded: object = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FastpathCallError(
                f"invalid JSON from oasis_optimize_cl_split_json: {exc}"
            ) from exc

        if not isinstance(decoded, dict):
            raise FastpathCallError("CL split FFI response must be a JSON object")
        if decoded.get("ok") is not True:
            raise FastpathCallError(str(decoded.get("error", "unknown CL split fastpath error")))

        result = decoded.get("result")
        if not isinstance(result, dict):
            raise FastpathCallError("CL split FFI response result must be a JSON object")
        return _decode_cl_split_result(result)

    def _call_json_c_abi(self, fn: Any, symbol: str, encoded: bytes) -> dict[str, Any]:
        """Invoke a single-arg C-string JSON FFI export, freeing the returned pointer safely."""
        if b"\x00" in encoded:
            raise FastpathCallError(f"{symbol} request payload contains interior NUL byte")

        ptr: int | None = fn(encoded)
        if not ptr:
            raise FastpathCallError(f"{symbol} returned null pointer")

        try:
            raw_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
        finally:
            self._free_fn(ptr)

        if raw_bytes is None:
            raise FastpathCallError(f"{symbol} returned empty C string")

        try:
            decoded: object = json.loads(raw_bytes)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FastpathCallError(f"invalid JSON from {symbol}: {exc}") from exc

        if type(decoded) is not dict:
            raise FastpathCallError(f"{symbol} response must be a JSON object")
        if decoded.get("ok") is not True:
            raise FastpathCallError(str(decoded.get("error", f"unknown {symbol} error")))

        result = decoded.get("result")
        if type(result) is not dict:
            raise FastpathCallError(f"{symbol} response result must be a JSON object")
        return result

    def optimize_cl_split_ladder(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Solve a batched multi-size CL split ladder in ONE C-ABI call via Rust."""
        symbol = "oasis_optimize_cl_split_ladder_json"
        if self._optimize_cl_split_ladder_fn is None:
            raise FastpathCallError(f"native library {self._lib_path} lacks {symbol} export")
        if type(request) is not dict and not isinstance(request, Mapping):
            raise TypeError("request must be a mapping")

        sanitized = _sanitize_cl_depth_value(request, "request")
        try:
            encoded = _COMPACT_JSON_ENCODER.encode(sanitized).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(f"invalid CL split ladder FFI request payload: {exc}") from exc

        result = self._call_json_c_abi(self._optimize_cl_split_ladder_fn, symbol, encoded)
        return _decode_cl_split_result(result)

    def scan_tick_bitmaps(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Scan Uniswap v3/v4 tickBitmap words into exact aligned ticks via Rust."""
        symbol = "oasis_scan_tick_bitmaps_json"
        if self._scan_tick_bitmaps_fn is None:
            raise FastpathCallError(f"native library {self._lib_path} lacks {symbol} export")
        if type(request) is not dict and not isinstance(request, Mapping):
            raise TypeError("request must be a mapping")

        sanitized = _sanitize_cl_bitmap_value(request, "request")
        try:
            encoded = _COMPACT_JSON_ENCODER.encode(sanitized).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(f"invalid tick bitmap FFI request payload: {exc}") from exc

        result = self._call_json_c_abi(self._scan_tick_bitmaps_fn, symbol, encoded)
        return _decode_cl_bitmap_result(result)

    def evaluate_reth_block(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Evaluate full-block bitmap scan + split ladder + per-size EV in ONE C-ABI call."""
        symbol = "oasis_evaluate_reth_block_json"
        if self._eval_reth_block_fn is None:
            raise FastpathCallError(f"native library {self._lib_path} lacks {symbol} export")
        if type(request) is not dict and not isinstance(request, Mapping):
            raise TypeError("request must be a mapping")

        sanitized = _sanitize_reth_block_value(request, "request")
        try:
            encoded = _COMPACT_JSON_ENCODER.encode(sanitized).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(f"invalid rETH block FFI request payload: {exc}") from exc

        result = self._call_json_c_abi(self._eval_reth_block_fn, symbol, encoded)
        return _decode_reth_block_result(result)

    def evaluate_wsteth_two_hop(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Evaluate batched ETH -> wstETH -> rETH 2-hop multi-tick quotes in ONE C-ABI call."""
        symbol = "oasis_evaluate_wsteth_two_hop_json"
        if self._eval_wsteth_two_hop_fn is None:
            raise FastpathCallError(f"native library {self._lib_path} lacks {symbol} export")
        if type(request) is not dict and not isinstance(request, Mapping):
            raise TypeError("request must be a mapping")
        if "compact_wire" in request:
            raise FastpathCallError("unknown field `compact_wire` in wsteth_two_hop request")

        sanitized = _sanitize_wsteth_two_hop_value(request, "request")
        if type(sanitized) is not dict:
            raise TypeError("request must be a mapping")
        wire_payload = dict(sanitized)
        wire_payload["compact_wire"] = True
        try:
            encoded = pydantic_core.to_json(wire_payload)
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(f"invalid wstETH two-hop FFI request payload: {exc}") from exc

        if b"\x00" in encoded:
            raise FastpathCallError(f"{symbol} request payload contains interior NUL byte")

        ptr: int | None = self._eval_wsteth_two_hop_fn(encoded)
        if not ptr:
            raise FastpathCallError(f"{symbol} returned null pointer")

        try:
            raw_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
        finally:
            self._free_fn(ptr)

        if raw_bytes is None:
            raise FastpathCallError(f"{symbol} returned empty C string")

        try:
            decoded: object = pydantic_core.from_json(
                raw_bytes, allow_inf_nan=False, cache_strings="all"
            )
        except (UnicodeDecodeError, ValueError) as exc:
            raise FastpathCallError(f"invalid JSON from {symbol}: {exc}") from exc

        if type(decoded) is not dict:
            raise FastpathCallError(f"{symbol} response must be a JSON object")
        if decoded.get("ok") is not True:
            raise FastpathCallError(str(decoded.get("error", f"unknown {symbol} error")))

        result = decoded.get("result")
        if type(result) is not dict:
            raise FastpathCallError(f"{symbol} response result must be a JSON object")

        if result.get("schema") == _WSTETH_TWO_HOP_COMPACT_SCHEMA:
            return _decode_wsteth_two_hop_compact(result)

        validated = _decode_wsteth_two_hop_result_inplace(result)
        if validated is not None:
            return validated

        # Re-parse clean unmutated bytes so the reference decoder reports exact field diagnostics.
        clean_decoded: Any = pydantic_core.from_json(raw_bytes, allow_inf_nan=False)
        return _decode_wsteth_two_hop_result(clean_decoded["result"])

    def arbitrate_reth_burn(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Evaluate unified rETH burn route arbitration, stress sweep, crossovers,
        and optional bidirectional anti-self-bid audit in ONE C-ABI call via Rust."""
        symbol = "oasis_arbitrate_reth_burn_json"
        if self._arbitrate_reth_burn_fn is None:
            raise FastpathCallError(f"native library {self._lib_path} lacks {symbol} export")
        if type(request) is not dict and not isinstance(request, Mapping):
            raise TypeError("request must be a mapping")
        if "compact_wire" in request:
            raise FastpathCallError("unknown field `compact_wire` in reth_arbiter request")

        sanitized = _sanitize_reth_arbiter_value(request, "request")
        if type(sanitized) is not dict:
            raise TypeError("request must be a mapping")
        wire_payload = dict(sanitized)
        wire_payload["compact_wire"] = True
        try:
            encoded = pydantic_core.to_json(wire_payload)
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(f"invalid rETH arbiter FFI request payload: {exc}") from exc

        if b"\x00" in encoded:
            raise FastpathCallError(f"{symbol} request payload contains interior NUL byte")

        ptr: int | None = self._arbitrate_reth_burn_fn(encoded)
        if not ptr:
            raise FastpathCallError(f"{symbol} returned null pointer")

        try:
            raw_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
        finally:
            self._free_fn(ptr)

        if raw_bytes is None:
            raise FastpathCallError(f"{symbol} returned empty C string")

        try:
            decoded: object = pydantic_core.from_json(
                raw_bytes, allow_inf_nan=False, cache_strings="all"
            )
        except (UnicodeDecodeError, ValueError) as exc:
            raise FastpathCallError(f"invalid JSON from {symbol}: {exc}") from exc

        if type(decoded) is not dict:
            raise FastpathCallError(f"{symbol} response must be a JSON object")
        if decoded.get("ok") is not True:
            raise FastpathCallError(str(decoded.get("error", f"unknown {symbol} error")))

        result = decoded.get("result")
        if type(result) is not dict:
            raise FastpathCallError(f"{symbol} response result must be a JSON object")

        if result.get("schema") == _RETH_ARBITER_COMPACT_SCHEMA:
            return _decode_reth_arbiter_compact(result)

        validated = _decode_reth_arbiter_result_inplace(result)
        if validated is not None:
            return validated

        # Re-parse clean unmutated bytes so the reference decoder reports exact field diagnostics.
        clean_decoded: Any = pydantic_core.from_json(raw_bytes, allow_inf_nan=False)
        return _decode_reth_arbiter_result(clean_decoded["result"])

    def calibrate_opportunity_lifecycle(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Calibrate empirical pool lifecycles, decay, churn & 4-tier scheduling in Rust."""
        symbol = "oasis_calibrate_opportunity_lifecycle_json"
        if self._calibrate_opportunity_lifecycle_fn is None:
            raise FastpathCallError(f"native library {self._lib_path} lacks {symbol} export")
        if type(request) is not dict and not isinstance(request, Mapping):
            raise TypeError("request must be a mapping")
        if "compact_columns" in request:
            raise FastpathCallError(
                "unknown field `compact_columns` in opportunity_lifecycle request"
            )

        compact_wire = _pack_opportunity_lifecycle_compact_wire(request)
        if compact_wire is not None:
            wire_payload: object = compact_wire
            used_compact = True
        else:
            wire_payload = _sanitize_opportunity_lifecycle_value(request, "request")
            used_compact = False

        try:
            encoded = pydantic_core.to_json(wire_payload)
        except (TypeError, ValueError) as exc:
            if used_compact:
                _sanitize_opportunity_lifecycle_value(request, "request")
            raise FastpathCallError(
                f"invalid opportunity_lifecycle FFI request payload: {exc}"
            ) from exc

        if b"\x00" in encoded:
            raise FastpathCallError(f"{symbol} request payload contains interior NUL byte")

        ptr: int | None = self._calibrate_opportunity_lifecycle_fn(encoded)
        if not ptr:
            raise FastpathCallError(f"{symbol} returned null pointer")

        try:
            raw_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
        finally:
            self._free_fn(ptr)

        if raw_bytes is None:
            raise FastpathCallError(f"{symbol} returned empty C string")

        try:
            decoded: object = pydantic_core.from_json(
                raw_bytes, allow_inf_nan=False, cache_strings="all"
            )
        except (UnicodeDecodeError, ValueError) as exc:
            raise FastpathCallError(f"invalid JSON from {symbol}: {exc}") from exc

        if type(decoded) is not dict:
            raise FastpathCallError(f"{symbol} response must be a JSON object")
        if decoded.get("ok") is not True:
            if used_compact:
                # Re-run strict sanitizer on error so floats/disallowed bools raise TypeError.
                _sanitize_opportunity_lifecycle_value(request, "request")
            raise FastpathCallError(str(decoded.get("error", f"unknown {symbol} error")))

        result = decoded.get("result")
        if type(result) is not dict:
            raise FastpathCallError(f"{symbol} response result must be a JSON object")
        validated = _decode_opportunity_lifecycle_result_fast(raw_bytes, result)
        if validated is not None:
            return validated
        return _decode_opportunity_lifecycle_result(result)

    def evaluate_reth_joint_block(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Evaluate direct CL depth pools + 19-size wstETH 2-hop ladder + route arbitration,
        stress sweep, and pairwise crossovers in ONE unified Rust C-ABI call."""
        symbol = "oasis_evaluate_reth_joint_block_json"
        if self._eval_reth_joint_block_fn is None:
            raise FastpathCallError(f"native library {self._lib_path} lacks {symbol} export")
        if type(request) is not dict and not isinstance(request, Mapping):
            raise TypeError("request must be a mapping")
        if "compact_wire" in request:
            raise FastpathCallError("unknown field `compact_wire` in reth_joint_block request")
        raw_wsteth = request.get("wsteth_two_hop")
        if (
            type(raw_wsteth) is dict or isinstance(raw_wsteth, Mapping)
        ) and "compact_wire" in raw_wsteth:
            raise FastpathCallError(
                "unknown field `compact_wire` in reth_joint_block.wsteth_two_hop request"
            )

        if "max_collateral_eth_wei" in request:
            raw_cap = request["max_collateral_eth_wei"]
            if raw_cap is not None and (
                type(raw_cap) is not int or raw_cap < 0 or raw_cap > _U256_MAX
            ):
                raise FastpathCallError(
                    "max_collateral_eth_wei must be a non-negative uint256 int or None, "
                    f"got {raw_cap!r}"
                )

        sanitized = _sanitize_reth_joint_block_value(request, "request")
        if type(sanitized) is not dict:
            raise TypeError("request must be a mapping")
        wire_payload = dict(sanitized) if sanitized is request else sanitized
        wire_payload["compact_wire"] = True
        try:
            encoded = _PYDANTIC_TO_JSON(wire_payload)
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(f"invalid rETH joint-block FFI request payload: {exc}") from exc

        if b"\x00" in encoded or b"\\u0000" in encoded:
            raise FastpathCallError(f"{symbol} request payload contains interior NUL byte")

        ptr: int | None = self._eval_reth_joint_block_fn(encoded)
        if not ptr:
            raise FastpathCallError(f"{symbol} returned null pointer")

        try:
            raw_bytes = _CTYPES_CAST(ptr, _CTYPES_CHAR_P).value
        finally:
            self._free_fn(ptr)

        if raw_bytes is None:
            raise FastpathCallError(f"{symbol} returned empty C string")

        try:
            decoded: object = _PYDANTIC_FROM_JSON(
                raw_bytes, allow_inf_nan=False, cache_strings="none"
            )
        except (UnicodeDecodeError, ValueError) as exc:
            raise FastpathCallError(f"invalid JSON from {symbol}: {exc}") from exc

        if type(decoded) is not dict:
            raise FastpathCallError(f"{symbol} response must be a JSON object")
        if decoded.get("ok") is not True:
            raise FastpathCallError(str(decoded.get("error", f"unknown {symbol} error")))

        result = decoded.get("result")
        if type(result) is not dict:
            raise FastpathCallError(f"{symbol} response result must be a JSON object")

        if result.get("schema") == _RETH_JOINT_BLOCK_COMPACT_SCHEMA:
            return _decode_reth_joint_block_compact(result)
        return _decode_reth_joint_block_result(result)

    def evaluate_reth_joint_block_verdict(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Evaluate all three rETH joint-block stages in Rust and return ONLY the compact
        zero-float slim verdict (`oasis.rust-reth-joint-block-verdict.v1`)."""
        symbol = "oasis_evaluate_reth_joint_block_verdict_json"
        verdict_fn = self._eval_reth_joint_block_verdict_fn
        if verdict_fn is None:
            raise FastpathCallError(f"native library {self._lib_path} lacks {symbol} export")
        if type(request) is not dict and not isinstance(request, Mapping):
            raise TypeError("request must be a mapping")
        if "compact_wire" in request:
            raise FastpathCallError("unknown field `compact_wire` in reth_joint_block request")
        raw_wsteth = request.get("wsteth_two_hop")
        if (
            type(raw_wsteth) is dict or isinstance(raw_wsteth, Mapping)
        ) and "compact_wire" in raw_wsteth:
            raise FastpathCallError(
                "unknown field `compact_wire` in reth_joint_block.wsteth_two_hop request"
            )

        if "max_collateral_eth_wei" in request:
            raw_cap = request["max_collateral_eth_wei"]
            if raw_cap is not None and (
                type(raw_cap) is not int or raw_cap < 0 or raw_cap > _U256_MAX
            ):
                raise FastpathCallError(
                    "max_collateral_eth_wei must be a non-negative uint256 int or None, "
                    f"got {raw_cap!r}"
                )

        sanitized = _sanitize_reth_joint_block_value(request, "request")
        if type(sanitized) is not dict:
            raise TypeError("request must be a mapping")
        try:
            encoded = _PYDANTIC_TO_JSON(sanitized)
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(
                f"invalid rETH joint-block verdict FFI request payload: {exc}"
            ) from exc

        if b"\x00" in encoded or b"\\u0000" in encoded:
            raise FastpathCallError(f"{symbol} request payload contains interior NUL byte")

        ptr: int | None = verdict_fn(encoded, len(encoded))
        if not ptr:
            raise FastpathCallError(f"{symbol} returned null pointer")

        try:
            raw_bytes = _CTYPES_CAST(ptr, _CTYPES_CHAR_P).value
        finally:
            self._free_fn(ptr)

        if raw_bytes is None:
            raise FastpathCallError(f"{symbol} returned empty C string")

        try:
            decoded: object = _PYDANTIC_FROM_JSON(
                raw_bytes, allow_inf_nan=False, cache_strings="keys"
            )
        except (UnicodeDecodeError, ValueError) as exc:
            raise FastpathCallError(f"invalid JSON from {symbol}: {exc}") from exc

        if type(decoded) is not dict:
            raise FastpathCallError(f"{symbol} response must be a JSON object")
        if decoded.get("ok") is not True:
            raise FastpathCallError(str(decoded.get("error", f"unknown {symbol} error")))

        result = decoded.get("result")
        if type(result) is not dict:
            raise FastpathCallError(f"{symbol} response result must be a JSON object")

        return _decode_reth_joint_block_verdict(result)

    def evaluate_reth_joint_block_size_sweep(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Evaluate a multi-size (1..=32 unique sizes) rETH burn-size & route sweep in ONE
        Rust C-ABI call (`oasis.rust-reth-joint-block-size-sweep.v1`)."""
        symbol = "oasis_evaluate_reth_joint_block_size_sweep_json"
        sweep_fn = self._eval_reth_joint_block_size_sweep_fn
        if sweep_fn is None:
            raise FastpathCallError(f"native library {self._lib_path} lacks {symbol} export")
        if type(request) is not dict and not isinstance(request, Mapping):
            raise TypeError("request must be a mapping")
        if "compact_wire" in request:
            raise FastpathCallError(
                "unknown field `compact_wire` in reth_joint_block size_sweep request"
            )
        raw_wsteth = request.get("wsteth_two_hop")
        if (
            type(raw_wsteth) is dict or isinstance(raw_wsteth, Mapping)
        ) and "compact_wire" in raw_wsteth:
            raise FastpathCallError(
                "unknown field `compact_wire` in reth_joint_block.wsteth_two_hop request"
            )

        if "max_collateral_eth_wei" in request:
            raw_cap = request["max_collateral_eth_wei"]
            if raw_cap is not None and (
                type(raw_cap) is not int or raw_cap < 0 or raw_cap > _U256_MAX
            ):
                raise FastpathCallError(
                    "max_collateral_eth_wei must be a non-negative uint256 int or None, "
                    f"got {raw_cap!r}"
                )

        sanitized = _sanitize_reth_joint_block_value(request, "request")
        if type(sanitized) is not dict:
            raise TypeError("request must be a mapping")
        try:
            encoded = _PYDANTIC_TO_JSON(sanitized)
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(
                f"invalid rETH joint-block size_sweep FFI request payload: {exc}"
            ) from exc

        if b"\x00" in encoded or b"\\u0000" in encoded:
            raise FastpathCallError(f"{symbol} request payload contains interior NUL byte")

        ptr: int | None = sweep_fn(encoded, len(encoded))
        if not ptr:
            raise FastpathCallError(f"{symbol} returned null pointer")

        try:
            raw_bytes = _CTYPES_CAST(ptr, _CTYPES_CHAR_P).value
        finally:
            self._free_fn(ptr)

        if raw_bytes is None:
            raise FastpathCallError(f"{symbol} returned empty C string")

        try:
            decoded: object = _PYDANTIC_FROM_JSON(
                raw_bytes, allow_inf_nan=False, cache_strings="keys"
            )
        except (UnicodeDecodeError, ValueError) as exc:
            raise FastpathCallError(f"invalid JSON from {symbol}: {exc}") from exc

        if type(decoded) is not dict:
            raise FastpathCallError(f"{symbol} response must be a JSON object")
        if decoded.get("ok") is not True:
            raise FastpathCallError(str(decoded.get("error", f"unknown {symbol} error")))

        result = decoded.get("result")
        if type(result) is not dict:
            raise FastpathCallError(f"{symbol} response result must be a JSON object")

        return _decode_reth_joint_block_size_sweep(result)

    def schedule_reth_heterogeneous_batch(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Execute the full 3-class heterogeneous k=0..8 Pareto-pruned inflow batch scheduler
        in ONE compiled Rust C-ABI call (`oasis.rust-reth-heterogeneous-batch.v1`)."""
        symbol = "oasis_schedule_reth_heterogeneous_batch_json"
        batch_fn = self._schedule_reth_heterogeneous_batch_fn
        if batch_fn is None:
            raise FastpathCallError(f"native library {self._lib_path} lacks {symbol} export")
        if type(request) is not dict and not isinstance(request, Mapping):
            raise TypeError("request must be a mapping")
        if "compact_wire" in request:
            raise FastpathCallError("unknown field `compact_wire` in heterogeneous batch request")
        raw_base = request.get("base_request")
        if type(raw_base) is dict or isinstance(raw_base, Mapping):
            if "compact_wire" in raw_base:
                raise FastpathCallError(
                    "unknown field `compact_wire` in heterogeneous batch base_request"
                )
            raw_wsteth = raw_base.get("wsteth_two_hop")
            if (
                type(raw_wsteth) is dict or isinstance(raw_wsteth, Mapping)
            ) and "compact_wire" in raw_wsteth:
                raise FastpathCallError(
                    "unknown field `compact_wire` in heterogeneous batch "
                    "base_request.wsteth_two_hop"
                )

        sanitized = _sanitize_reth_hetero_batch_value(request, "request")
        if type(sanitized) is not dict:
            raise TypeError("request must be a mapping")
        try:
            encoded = _PYDANTIC_TO_JSON(sanitized)
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(
                f"invalid rETH heterogeneous batch FFI request payload: {exc}"
            ) from exc

        if b"\x00" in encoded or b"\\u0000" in encoded:
            raise FastpathCallError(f"{symbol} request payload contains interior NUL byte")

        ptr: int | None = batch_fn(encoded)
        if not ptr:
            raise FastpathCallError(f"{symbol} returned null pointer")

        try:
            raw_bytes = _CTYPES_CAST(ptr, _CTYPES_CHAR_P).value
        finally:
            self._free_fn(ptr)

        if raw_bytes is None:
            raise FastpathCallError(f"{symbol} returned empty C string")

        try:
            decoded: object = _PYDANTIC_FROM_JSON(
                raw_bytes, allow_inf_nan=False, cache_strings="keys"
            )
        except (UnicodeDecodeError, ValueError) as exc:
            raise FastpathCallError(f"invalid JSON from {symbol}: {exc}") from exc

        if type(decoded) is not dict:
            raise FastpathCallError(f"{symbol} response must be a JSON object")
        if decoded.get("ok") is not True:
            raise FastpathCallError(str(decoded.get("error", f"unknown {symbol} error")))

        result = decoded.get("result")
        if type(result) is not dict:
            raise FastpathCallError(f"{symbol} response result must be a JSON object")

        return _decode_reth_heterogeneous_batch(result)

    def evaluate_reth_dual_deep_2tx(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Evaluate all (surge x base_fee) disjoint dual-deep 2-tx whale splits in ONE
        compiled pure-integer Rust C-ABI call (`oasis.rust-reth-dual-deep-2tx.v1`)."""
        symbol = "oasis_evaluate_reth_dual_deep_2tx_json"
        eval_fn = self._eval_reth_dual_deep_2tx_fn
        if eval_fn is None:
            raise FastpathCallError(f"native library {self._lib_path} lacks {symbol} export")
        if type(request) is not dict and not isinstance(request, Mapping):
            raise TypeError("request must be a mapping")

        sanitized = _sanitize_reth_dual_deep_2tx_value(request, "request")
        if type(sanitized) is not dict:
            raise TypeError("request must be a mapping")
        if "min_dual_leg_reth_wei" in sanitized:
            raw_min_leg = sanitized["min_dual_leg_reth_wei"]
            if type(raw_min_leg) is int:
                if raw_min_leg < 0:
                    raise FastpathCallError(
                        f"reth_dual_deep_2tx request.min_dual_leg_reth_wei must be >= 0, "
                        f"got {raw_min_leg}"
                    )
                min_leg_parsed = raw_min_leg
            elif type(raw_min_leg) is str:
                min_leg_parsed = _parse_canonical_dec_str(
                    raw_min_leg, "request.min_dual_leg_reth_wei", non_negative=True
                )
            else:
                raise FastpathCallError(
                    "reth_dual_deep_2tx request.min_dual_leg_reth_wei must be int or "
                    f"canonical decimal string, got {type(raw_min_leg).__name__}"
                )
            if min_leg_parsed > _RETH_DUAL_DEEP_2TX_MAX_MIN_DUAL_LEG_RETH_WEI:
                raise FastpathCallError(
                    "reth_dual_deep_2tx request.min_dual_leg_reth_wei must be <= "
                    f"{_RETH_DUAL_DEEP_2TX_MAX_MIN_DUAL_LEG_RETH_WEI}, got {min_leg_parsed}"
                )
            if min_leg_parsed == 0:
                del sanitized["min_dual_leg_reth_wei"]
            else:
                sanitized["min_dual_leg_reth_wei"] = str(min_leg_parsed)
        try:
            encoded = _PYDANTIC_TO_JSON(sanitized)
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(
                f"invalid rETH dual-deep 2-tx FFI request payload: {exc}"
            ) from exc

        if b"\x00" in encoded or b"\\u0000" in encoded:
            raise FastpathCallError(f"{symbol} request payload contains interior NUL byte")

        ptr: int | None = eval_fn(encoded)
        if not ptr:
            raise FastpathCallError(f"{symbol} returned null pointer")

        try:
            raw_bytes = _CTYPES_CAST(ptr, _CTYPES_CHAR_P).value
        finally:
            self._free_fn(ptr)

        if raw_bytes is None:
            raise FastpathCallError(f"{symbol} returned empty C string")

        try:
            decoded: object = _PYDANTIC_FROM_JSON(
                raw_bytes, allow_inf_nan=False, cache_strings="keys"
            )
        except (UnicodeDecodeError, ValueError) as exc:
            raise FastpathCallError(f"invalid JSON from {symbol}: {exc}") from exc

        if type(decoded) is not dict:
            raise FastpathCallError(f"{symbol} response must be a JSON object")
        if decoded.get("ok") is not True:
            raise FastpathCallError(str(decoded.get("error", f"unknown {symbol} error")))

        result = decoded.get("result")
        if type(result) is not dict:
            raise FastpathCallError(f"{symbol} response result must be a JSON object")

        return _decode_reth_dual_deep_2tx_result(result)
