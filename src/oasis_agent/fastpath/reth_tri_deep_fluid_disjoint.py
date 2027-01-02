"""Pure-integer 4-strategy zero-shared-pool tri-deep evaluator & EIP-170 architecture verifier.

Wave 63 established two complementary live Ethereum Mainnet facts independently:

- ``reth_tri_deep_curve_eval.py`` proved ``tri_deep_sequential_3tx`` (sharing ``Ekubo ETH/wstETH``
  between ``tx2`` and ``tx3``) gains ``+0.120023 ETH`` (``+608 bps``) over
  ``dual_deep_sequential_2tx`` at ``112 ETH``, while losing ``+0.014343 ETH`` strictly to
  shared-pool marginal slippage on ``Ekubo ETH/wstETH`` (``hit_tick_cap=True`` at
  ``61.6859 wstETH``, unshared potential ``+0.134366 ETH``), with ``+3`` block drift between
  input snapshots.
- ``reth_fluid_wsteth_probe.py`` proved Fluid DEX Pool #1
  (``0x0b1a513ee24972daef112bc777a5610d4325c9e7``, ``9,939.79 wstETH`` available) crosses over
  ``Ekubo ETH/wstETH`` net of gas at ``56 ETH`` and eliminates Ekubo's ``112 ETH`` depth cliff
  (``+27.70 wstETH``).

This module (``oasis.reth-tri-deep-fluid-disjoint.v1``) couples all four fail-closed verified
artifacts (CL bitmap probe + wstETH pools snapshot + Curve venues probe + Fluid Pool #1 probe)
in BOTH 0-RPC offline mode and same-block live capture mode (``same_block_all_four == True`` and
``max_block_drift == 0``), comparing four strategies side-by-side in 100% pure Python integers:

1. **Incumbent A (``dual_deep_sequential_2tx``)**:
   ``tx1`` Ekubo Direct + ``tx2`` Ekubo ``ETH/wstETH`` -> UniV4 ``wstETH/rETH`` (0-wei parity
   with ``reth_tri_deep_curve_eval`` / ``reth_dual_deep_whale``).
2. **Candidate B (``ekubo_plus_curve_wsteth_2tx``)**:
   ``tx1`` Ekubo Direct + ``tx2`` Ekubo ``ETH/wstETH`` -> Curve ``0x2570f1bd...`` (conservative
   Curve piecewise-linear lower bound, zero extrapolation).
3. **Candidate C (``tri_deep_shared_ekubo_3tx``)**:
   ``tx1`` Ekubo Direct + ``tx2`` Ekubo ``ETH/wstETH`` -> UniV4 + ``tx3`` Ekubo ``ETH/wstETH`` ->
   Curve (exact shared-pool sequential depletion on ``Ekubo ETH/wstETH``).
4. **Candidate D (``tri_deep_fluid_disjoint_3tx`` — ZERO SHARED POOLS!)**:
   ``tx1`` Ekubo Direct + ``tx2`` Ekubo ``ETH/wstETH`` -> UniV4 + ``tx3`` Fluid DEX Pool #1
   ``ETH/wstETH`` -> Curve ``wstETH/rETH`` across five verified pairwise-disjoint pools, using a
   strictly conservative pure-integer piecewise-linear lower-bound Fluid ladder (ceiling ETH cost
   for exact-out ``wstETH``, strictly capped at BOTH ``max_quoted_size_eth`` and ``<= 90%`` of
   Fluid ``total_available_wsteth_wei``, zero extrapolation) and conservative
   ``DEFAULT_FLUID_CURVE_TX3_BASE_GAS = 515_000``.

Hard safety invariants:
- Observation & shadow only: ZERO private keys, ZERO signing, ZERO broadcasts, ZERO paid RPC
  (``rpc_cost_usd_micros: 0``), ZERO ``.env`` reads.
- 100% pure Python ``int`` arithmetic and verification (ZERO ``float``, ZERO ``assert``, ZERO
  true-division ``/``).
- Cross-block drift across all four pinned inputs is always recorded explicitly
  (``same_block_all_four``, ``max_block_drift``, and all six pairwise signed drifts) and NEVER
  masked; in ``live_same_block`` mode, ``same_block_all_four == True`` and ``max_block_drift == 0``
  are enforced fail-closed.
- Permanently locked non-authority flags everywhere:
  ``shadow_only: True``, ``observation_only: True``, ``rpc_cost_usd_micros: 0``,
  ``execution_eligible: False``, ``release_permitted: False``,
  ``promotion_evaluated: False``, ``counts_toward_direct_5bps_gate: False``.
"""

import re
from bisect import bisect_left
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlsplit

from oasis_agent.fastpath.burn_competition import MAINNET_CHAIN_ID
from oasis_agent.fastpath.cl_multitick_router import UINT256_MAX
from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_VENUE
from oasis_agent.fastpath.reth_curve_venues import (
    BPS_SCALE,
    CURVE_VENUES_PROBE_SCHEMA,
    EXECUTOR_EIP170_BYTECODE_MARGIN_BYTES,
    MAX_SAFE_RESERVE_UTILIZATION_BPS,
    UINT64_MAX,
    WAD,
    ZERO_HASH32,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    DEFAULT_BRIBE_SHARE_BPS,
    DEFAULT_EKUBO_0D_GAS,
    DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
    DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    DEFAULT_MIN_NET_PROFIT_WEI,
    DEFAULT_SPLIT_GRID_STEPS,
    DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
    DEFAULT_WSTETH_TWO_HOP_0D_GAS,
    MAX_MIN_DUAL_LEG_RETH_WEI,
    MAX_PER_CROSSED_TICK_GAS,
    MAX_SPLIT_GRID_STEPS,
    MIN_SPLIT_GRID_STEPS,
    MIN_TX_GAS,
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
    WSTETH_POOLS_SNAPSHOT_SCHEMA,
    _EkuboDirectOracle,
)
from oasis_agent.fastpath.reth_fluid_wsteth_probe import (
    DEFAULT_FLUID_VS_EKUBO_GAS_DELTA,
    FLUID_WSTETH_ETH_POOL_ADDRESS,
    FLUID_WSTETH_ETH_POOL_KEY,
    FLUID_WSTETH_PROBE_SCHEMA,
    verify_reth_fluid_wsteth_probe_report,
)
from oasis_agent.fastpath.reth_split_backtest import (
    PROBE_SCHEMA as CL_PROBE_SCHEMA,
)
from oasis_agent.fastpath.reth_split_backtest import (
    parse_probe_orderbook,
)
from oasis_agent.fastpath.reth_tri_deep_curve_eval import (
    CURVE_INTERPOLATION_MODE,
    DEFAULT_BASE_FEES_WEI,
    DEFAULT_CURVE_WSTETH_TX_BASE_GAS,
    DEFAULT_MAX_SAFE_RESERVE_UTILIZATION_BPS,
    DEFAULT_MIN_NET_GAIN_WEI_THRESHOLD,
    DEFAULT_SURGE_DEPOSITS_ETH_WEI,
    DEFAULT_TARGET_CURVE_POOL_KEY,
    DEFAULT_VERDICT_MIN_SURGE_ETH_WEI,
    DEFAULT_VERDICT_REFERENCE_BASE_FEE_WEI,
    REASON_CURVE_NO_SAFE_KNOTS,
    REASON_EKUBO_FIRST_HOP_EXHAUSTED,
    STRATEGY_CANDIDATE_B,
    WINNER_NONE_PROFITABLE,
    CurveLadderOracle,
    _CurveTwoHopOracle,
    _EkuboWstethFirstHopOracle,
    _extract_curve_ladder_oracle,
    _extract_verified_wsteth_pools,
    _infeasible_tri,
    _solve_candidate_b_ekubo_curve_2tx,
    _solve_candidate_c_tri_deep_3tx,
    _solve_incumbent_a_dual_2tx,
    _tri_rank,
    _TriAllocation,
    _UniV4SecondLegOracle,
)
from oasis_agent.fastpath.reth_wsteth_quoter import (
    EKUBO_ETH_WSTETH_POOL_ID,
    EKUBO_ETH_WSTETH_VENUE,
)
from oasis_agent.models.common import canonical_json, sha256_hex

TRI_DEEP_FLUID_DISJOINT_SCHEMA: Final[str] = "oasis.reth-tri-deep-fluid-disjoint.v1"

DISCLAIMER: Final[str] = (
    "Observation and shadow pure-integer 4-strategy zero-shared-pool tri-deep (Ekubo Direct + "
    "UniV4 + Fluid-First-Hop Curve) evaluator and EIP-170 Companion-Tx3 architecture verifier "
    "only. Non-executable: zero private keys, zero signing, zero broadcasts, zero paid RPC "
    "(rpc_cost_usd_micros: 0), and strictly excluded from the direct-pool 5 bps release gate."
)

# Capture modes (0-RPC offline vs USD 0 same-block live PublicNode capture).
CAPTURE_MODE_OFFLINE: Final[str] = "offline_four_artifacts"
CAPTURE_MODE_LIVE_SAME_BLOCK: Final[str] = "live_same_block"
CAPTURE_MODES: Final[frozenset[str]] = frozenset(
    {CAPTURE_MODE_OFFLINE, CAPTURE_MODE_LIVE_SAME_BLOCK}
)

# Four strategies compared side-by-side in every (surge_eth, base_fee_gwei) cell.
STRATEGY_INCUMBENT_A: Final[str] = STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
STRATEGY_CANDIDATE_C: Final[str] = "tri_deep_shared_ekubo_3tx"
STRATEGY_CANDIDATE_D: Final[str] = "tri_deep_fluid_disjoint_3tx"

EVALUATED_STRATEGIES: Final[tuple[str, ...]] = (
    STRATEGY_INCUMBENT_A,
    STRATEGY_CANDIDATE_B,
    STRATEGY_CANDIDATE_C,
    STRATEGY_CANDIDATE_D,
)
VALID_BEST_STRATEGIES: Final[frozenset[str]] = frozenset(
    (*EVALUATED_STRATEGIES, WINNER_NONE_PROFITABLE)
)

# Deterministic tie-break rank on equal net_profit_wei (higher wins):
# Incumbent A wins ties (0 bytecode cost), then 2-tx B, then 3-tx C, then 3-tx D.
_STRATEGY_TIE_RANK: Final[dict[str, int]] = {
    STRATEGY_INCUMBENT_A: 4,
    STRATEGY_CANDIDATE_B: 3,
    STRATEGY_CANDIDATE_C: 2,
    STRATEGY_CANDIDATE_D: 1,
}

# Conservative Fluid + Curve tx3 gas and capacity constants.
DEFAULT_FLUID_CURVE_TX3_BASE_GAS: Final[int] = (
    DEFAULT_CURVE_WSTETH_TX_BASE_GAS + DEFAULT_FLUID_VS_EKUBO_GAS_DELTA
)  # 470_000 + 45_000 = 515_000
DEFAULT_MAX_SAFE_FLUID_CAPACITY_UTILIZATION_BPS: Final[int] = MAX_SAFE_RESERVE_UTILIZATION_BPS
FLUID_INTERPOLATION_MODE: Final[str] = CURVE_INTERPOLATION_MODE

# Canonical 5-pool disjointness identifiers for Candidate D.
POOL_KEY_EKUBO_ETH_RETH: Final[str] = "ekubo_eth_reth"
POOL_KEY_EKUBO_ETH_WSTETH: Final[str] = "ekubo_eth_wsteth"
POOL_KEY_UNIV4_WSTETH_RETH: Final[str] = "univ4_wsteth_reth"
POOL_KEY_FLUID_WSTETH_ETH_DEX1: Final[str] = FLUID_WSTETH_ETH_POOL_KEY
POOL_KEY_CURVE_WSTETH_RETH_CRYPTO: Final[str] = DEFAULT_TARGET_CURVE_POOL_KEY

# EIP-170 Monolithic vs Companion-Tx3 architecture bytecode budget constants.
EIP170_MAX_CONTRACT_BYTES: Final[int] = 24_576
EIP170_EXECUTOR_REMAINING_BYTES: Final[int] = EXECUTOR_EIP170_BYTECODE_MARGIN_BYTES  # 2,429 B
ESTIMATED_CURVE_ADAPTER_BYTES: Final[int] = 1_200
ESTIMATED_FLUID_ADAPTER_BYTES: Final[int] = 900
MONOLITHIC_SAFE_MARGIN_FLOOR_BYTES: Final[int] = 1_024
COMPANION_EIP170_BUDGET_BYTES: Final[int] = EIP170_MAX_CONTRACT_BYTES  # 24,576 B
ESTIMATED_COMPANION_BYTECODE_BYTES: Final[int] = 6_500

# Minimum incremental net gain (D over C) required to justify Fluid first-hop architecture.
DEFAULT_MIN_FLUID_GAIN_OVER_C_WEI: Final[int] = 1_000_000_000_000_000  # 0.001 ETH

# Deterministic EIP-170 architecture verdicts.
ARCH_VERDICT_KEEP_DUAL_DEEP_2TX_ONLY: Final[str] = "keep_dual_deep_2tx_only"
ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID: Final[str] = "monolithic_curve_only_without_fluid"
ARCH_VERDICT_EVALUATE_COMPANION_TX3_FLUID_CURVE_EXECUTOR: Final[str] = (
    "evaluate_companion_tx3_fluid_curve_executor"
)
ARCH_VERDICT_EVALUATE_MONOLITHIC_IF_MARGIN_EXPANDED: Final[str] = (
    "evaluate_monolithic_if_margin_expanded"
)
VALID_ARCHITECTURE_VERDICTS: Final[frozenset[str]] = frozenset(
    {
        ARCH_VERDICT_KEEP_DUAL_DEEP_2TX_ONLY,
        ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID,
        ARCH_VERDICT_EVALUATE_COMPANION_TX3_FLUID_CURVE_EXECUTOR,
        ARCH_VERDICT_EVALUATE_MONOLITHIC_IF_MARGIN_EXPANDED,
    }
)

# Infeasible reason codes specific to Fluid disjoint 3-tx.
REASON_FLUID_NO_SAFE_KNOTS: Final[str] = "fluid_pool_no_safe_quoted_knots"

# Strict regex validators.
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_LOWER_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{40}$")
_LOWER_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_POS_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^[1-9][0-9]*$")
_SIGNED_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|-?[1-9][0-9]*)$")

_FALSE_AUTHORITY_KEYS: Final[tuple[str, ...]] = (
    "execution_eligible",
    "release_permitted",
    "promotion_evaluated",
    "counts_toward_direct_5bps_gate",
)
_TRUE_SHADOW_KEYS: Final[tuple[str, ...]] = (
    "shadow_only",
    "observation_only",
)

# Exact JSON schema keysets enforced fail-closed by verify_reth_tri_deep_fluid_disjoint_report.
_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "disclaimer",
        "provenance",
        "parameters",
        "curve_ladder_model",
        "fluid_ladder_model",
        "pool_disjointness_proof",
        "capacity_diagnostics",
        "per_surge_results",
        "eip170_architecture_verdict",
        "summary",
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

_PROVENANCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "capture_mode",
        "chain_id",
        "rpc_requests_used",
        "rpc_url_redacted",
        "pinned_block_number",
        "pinned_block_hash",
        "cl_probe_schema",
        "cl_probe_block_number",
        "cl_probe_block_hash",
        "cl_probe_report_sha256",
        "cl_probe_file_sha256",
        "cl_probe_exchange_rate_wad",
        "wsteth_pools_schema",
        "wsteth_pools_block_number",
        "wsteth_pools_block_hash",
        "wsteth_pools_report_sha256",
        "wsteth_pools_file_sha256",
        "curve_venues_schema",
        "curve_venues_block_number",
        "curve_venues_block_hash",
        "curve_venues_report_sha256",
        "curve_venues_file_sha256",
        "curve_venues_probe_binding_sha256",
        "curve_venues_reth_exchange_rate_wad",
        "curve_venues_steth_per_token_wad",
        "curve_venues_adapter_verdict",
        "fluid_probe_schema",
        "fluid_probe_block_number",
        "fluid_probe_block_hash",
        "fluid_probe_report_sha256",
        "fluid_probe_file_sha256",
        "fluid_probe_binding_sha256",
        "fluid_probe_steth_per_token_wad",
        "fluid_probe_adapter_verdict",
        "fluid_pool_key",
        "fluid_pool_address",
        "effective_exchange_rate_wad",
        "exchange_rate_overridden",
        "exchange_rate_drift_curve_vs_cl_wei",
        "same_block_all_four",
        "max_block_drift",
        "block_drift_wsteth_vs_cl",
        "block_drift_curve_vs_cl",
        "block_drift_fluid_vs_cl",
        "block_drift_curve_vs_wsteth",
        "block_drift_fluid_vs_wsteth",
        "block_drift_fluid_vs_curve",
        "cross_block_caveat_required",
        "ekubo_direct_venue",
        "ekubo_direct_pool_id",
        "ekubo_direct_ticks_available",
        "ekubo_eth_wsteth_pool_id",
        "ekubo_eth_wsteth_ticks_available",
        "univ4_wsteth_reth_pool_ids",
        "target_curve_pool_key",
        "target_curve_pool_address",
        "target_curve_pool_type",
        "target_curve_pool_get_dy_abi",
        "eval_binding_sha256",
    }
)

_PARAMETERS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "surge_deposits_eth_wei",
        "base_fees_wei",
        "ekubo_0d_gas",
        "wsteth_two_hop_0d_gas",
        "curve_wsteth_tx_base_gas",
        "fluid_curve_tx3_base_gas",
        "incumbent_2tx_base_gas",
        "candidate_b_2tx_base_gas",
        "candidate_c_3tx_base_gas",
        "candidate_d_3tx_base_gas",
        "ekubo_per_crossed_tick_gas",
        "wsteth_per_crossed_tick_gas",
        "min_dual_leg_reth_wei",
        "bribe_share_bps",
        "split_grid_steps",
        "min_net_profit_wei",
        "max_safe_reserve_utilization_bps",
        "max_safe_fluid_capacity_utilization_bps",
        "min_net_gain_wei_threshold",
        "min_fluid_gain_over_c_wei",
        "verdict_min_surge_eth_wei",
        "verdict_reference_base_fee_wei",
        "eip170_executor_remaining_bytes",
        "estimated_curve_adapter_bytes",
        "estimated_fluid_adapter_bytes",
        "monolithic_safe_margin_floor_bytes",
        "companion_eip170_budget_bytes",
        "estimated_companion_bytecode_bytes",
    }
)

_CURVE_LADDER_KEYS: Final[frozenset[str]] = frozenset(
    {
        "pool_key",
        "pool_address",
        "interpolation_mode",
        "extrapolation_permitted",
        "reth_reserve_wei",
        "max_safe_reserve_utilization_bps",
        "max_safe_reth_by_reserve_wei",
        "max_safe_size_eth",
        "safe_knot_count",
        "highest_safe_knot_wsteth_in_wei",
        "highest_safe_knot_reth_out_wei",
        "knots",
    }
)

_CURVE_KNOT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "size_eth",
        "wsteth_in_wei",
        "reth_out_wei",
        "reserve_utilization_bps",
    }
)

_FLUID_LADDER_KEYS: Final[frozenset[str]] = frozenset(
    {
        "pool_key",
        "pool_address",
        "interpolation_mode",
        "extrapolation_permitted",
        "total_available_wsteth_wei",
        "max_safe_capacity_utilization_bps",
        "max_safe_wsteth_by_capacity_wei",
        "max_quoted_size_eth",
        "max_safe_size_eth",
        "safe_knot_count",
        "highest_safe_knot_eth_in_wei",
        "highest_safe_knot_wsteth_out_wei",
        "knots",
    }
)

_FLUID_KNOT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "size_eth",
        "eth_in_wei",
        "wsteth_out_wei",
        "capacity_utilization_bps",
    }
)

_POOL_DISJOINTNESS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "tx1_pools",
        "tx2_pools",
        "tx3_pools",
        "tx1_tx2_overlap",
        "tx1_tx3_overlap",
        "tx2_tx3_overlap",
        "pool_identities",
        "candidate_d_unique_pool_count",
        "candidate_d_shared_pool_count",
        "candidate_d_disjoint_pools_verified",
    }
)

_CAPACITY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "max_surge_deposit_eth_wei",
        "max_surge_burnable_reth_wei",
        "ekubo_direct_max_fillable_reth_wei",
        "univ4_wsteth_reth_max_fillable_reth_wei",
        "wsteth_two_hop_max_fillable_reth_wei",
        "curve_safe_max_reth_wei",
        "curve_two_hop_max_fillable_reth_wei",
        "fluid_safe_max_wsteth_wei",
        "fluid_safe_max_eth_wei",
        "fluid_curve_two_hop_max_fillable_reth_wei",
        "ekubo_eth_wsteth_max_fillable_wsteth_wei",
        "ekubo_eth_wsteth_hit_tick_cap",
    }
)

_SURGE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "surge_id",
        "surge_deposit_eth_wei",
        "max_burnable_reth_wei",
        "regimes",
    }
)

_REGIME_KEYS: Final[frozenset[str]] = frozenset(
    {
        "base_fee_wei",
        "strategies",
        "best_strategy",
        "best_strategy_net_profit_wei",
        "incumbent_net_profit_wei",
        "candidate_b_net_profit_wei",
        "candidate_c_net_profit_wei",
        "candidate_d_net_profit_wei",
        "candidate_b_gain_vs_incumbent_wei",
        "candidate_c_gain_vs_incumbent_wei",
        "candidate_d_gain_vs_incumbent_wei",
        "candidate_d_gain_vs_incumbent_bps",
        "candidate_d_gain_vs_candidate_c_wei",
        "candidate_d_gain_vs_candidate_c_bps",
        "shared_first_hop_slippage_wei",
        "shared_first_hop_slippage_recovered_wei",
        "candidate_d_beats_incumbent_net_of_gas",
        "candidate_d_beats_c_net_of_gas",
        "ekubo_first_hop_bottleneck_hit",
    }
)

_STRATEGY_ENTRY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "strategy",
        "tx_count",
        "uses_curve_adapter",
        "uses_fluid_first_hop",
        "shares_ekubo_first_hop",
        "tx3_first_hop_venue",
        "feasible",
        "profitable",
        "infeasible_reason",
        "ekubo_direct_reth_burned_wei",
        "univ4_reth_burned_wei",
        "curve_reth_burned_wei",
        "total_reth_burned_wei",
        "ekubo_direct_share_bps",
        "univ4_share_bps",
        "curve_share_bps",
        "capacity_utilization_bps",
        "ekubo_direct_eth_in_wei",
        "univ4_wsteth_in_wei",
        "curve_wsteth_in_wei",
        "total_wsteth_first_hop_wei",
        "tx2_eth_in_wei",
        "tx3_eth_in_wei",
        "tx3_standalone_eth_in_wei",
        "ekubo_first_hop_eth_in_wei",
        "fluid_first_hop_eth_in_wei",
        "shared_first_hop_marginal_slippage_wei",
        "total_eth_in_wei",
        "univ4_leg2_venue",
        "curve_leg2_venue",
        "eth_redeemed_wei",
        "gross_profit_wei",
        "ekubo_direct_ticks_crossed",
        "ekubo_wsteth_ticks_crossed",
        "univ4_ticks_crossed",
        "gas_used",
        "gas_cost_wei",
        "net_profit_wei",
        "policy_max_bribe_wei",
        "breakeven_base_fee_wei",
    }
)

_MONOLITHIC_KEYS: Final[frozenset[str]] = frozenset(
    {
        "eip170_executor_remaining_bytes",
        "estimated_curve_adapter_bytes",
        "estimated_fluid_adapter_bytes",
        "combined_adapter_bytes",
        "monolithic_post_margin_bytes",
        "monolithic_curve_only_post_margin_bytes",
        "safe_margin_floor_bytes",
        "monolithic_fits_safely",
        "monolithic_curve_only_fits_safely",
    }
)

_COMPANION_KEYS: Final[frozenset[str]] = frozenset(
    {
        "companion_eip170_budget_bytes",
        "estimated_companion_bytecode_bytes",
        "companion_post_margin_bytes",
        "safe_margin_floor_bytes",
        "companion_fits_safely",
        "main_executor_untouched_margin_bytes",
    }
)

_EIP170_ARCH_VERDICT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "verdict",
        "monolithic_executor",
        "companion_tx3_executor",
        "min_net_gain_wei_threshold",
        "min_fluid_gain_over_c_wei",
        "verdict_min_surge_eth_wei",
        "verdict_reference_base_fee_wei",
        "qualifying_cell_count",
        "qualifying_max_candidate_b_gain_wei",
        "qualifying_max_candidate_c_gain_wei",
        "qualifying_max_candidate_d_gain_wei",
        "qualifying_max_candidate_d_vs_c_gain_wei",
        "qualifying_any_candidate_d_beats_c",
        "qualifying_any_ekubo_first_hop_bottleneck",
        "main_executor_bytecode_margin_protected",
    }
)

_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "surge_count",
        "base_fee_count",
        "total_cells",
        "incumbent_win_count",
        "candidate_b_win_count",
        "candidate_c_win_count",
        "candidate_d_win_count",
        "none_profitable_count",
        "cells_candidate_d_beats_incumbent",
        "cells_candidate_d_beats_candidate_c",
        "cells_ekubo_first_hop_bottleneck_hit",
        "max_candidate_b_gain_vs_incumbent_wei",
        "max_candidate_c_gain_vs_incumbent_wei",
        "max_candidate_d_gain_vs_incumbent_wei",
        "max_candidate_d_gain_vs_incumbent_bps",
        "max_candidate_d_gain_vs_candidate_c_wei",
        "max_shared_first_hop_slippage_wei",
        "max_shared_first_hop_slippage_recovered_wei",
        "first_surge_candidate_d_beats_c_eth_wei",
        "same_block_all_four",
        "max_block_drift",
        "candidate_d_disjoint_pools_verified",
        "candidate_d_unique_pool_count",
        "candidate_d_shared_pool_count",
        "eip170_architecture_verdict",
    }
)


# ---------------------------------------------------------------------------
# Strict pure-integer validation & authority helpers
# ---------------------------------------------------------------------------


def _locked_non_authority_fields() -> dict[str, Any]:
    return {
        "rpc_cost_usd_micros": 0,
        "shadow_only": True,
        "observation_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _contains_float(obj: object) -> bool:
    if type(obj) is float:
        return True
    if isinstance(obj, Mapping):
        return any(_contains_float(k) or _contains_float(v) for k, v in obj.items())
    if isinstance(obj, list | tuple | set | frozenset):
        return any(_contains_float(item) for item in obj)
    return False


def _has_unlocked_nested_authority(obj: object) -> bool:
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            if key in _FALSE_AUTHORITY_KEYS and value is not False:
                return True
            if key in _TRUE_SHADOW_KEYS and value is not True:
                return True
            if key == "rpc_cost_usd_micros" and (type(value) is not int or value != 0):
                return True
            if _has_unlocked_nested_authority(value):
                return True
        return False
    if isinstance(obj, list | tuple):
        return any(_has_unlocked_nested_authority(item) for item in obj)
    return False


def _is_int(value: object) -> bool:
    return type(value) is int


def _is_nonneg_int(value: object) -> bool:
    return type(value) is int and value >= 0


def _is_pos_int(value: object) -> bool:
    return type(value) is int and value > 0


def _is_sha256(value: object) -> bool:
    return type(value) is str and _SHA256_RE.fullmatch(value) is not None


def _is_opt_sha256(value: object) -> bool:
    return value is None or _is_sha256(value)


def _is_lower_addr(value: object) -> bool:
    return type(value) is str and _LOWER_ADDR_RE.fullmatch(value) is not None


def _is_lower_hash32(value: object) -> bool:
    return (
        type(value) is str
        and _LOWER_HASH32_RE.fullmatch(value) is not None
        and value != ZERO_HASH32
    )


def _is_nonneg_dec_str(value: object) -> bool:
    return type(value) is str and _NONNEG_DEC_RE.fullmatch(value) is not None


def _is_pos_dec_str(value: object) -> bool:
    return type(value) is str and _POS_DEC_RE.fullmatch(value) is not None


def _is_signed_dec_str(value: object) -> bool:
    return type(value) is str and _SIGNED_DEC_RE.fullmatch(value) is not None


def _is_valid_redacted_https_url(value: object) -> bool:
    if type(value) is not str or not value.startswith("https://"):
        return False
    if any(ch.isspace() or ord(ch) < 32 or ch in "?#@" for ch in value):
        return False
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname:
        return False
    try:
        _ = parts.port
    except ValueError:
        return False
    return True


def _strict_int(
    value: object,
    name: str,
    *,
    low: int | None = None,
    high: int | None = None,
) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be an int (got {type(value).__name__})")
    if low is not None and value < low:
        raise ValueError(f"{name} must be >= {low} (got {value})")
    if high is not None and value > high:
        raise ValueError(f"{name} must be <= {high} (got {value})")
    return value


def _require_mapping(value: object, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{name} must be a mapping")
    return value


def _require_sha256(value: object, name: str) -> str:
    if not _is_sha256(value):
        raise ValueError(f"{name} must be a 64-char lowercase hex sha256")
    return str(value)


def _ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return (numerator + denominator - 1) // denominator


def compute_disjoint_eval_binding_sha256(
    *,
    capture_mode: str,
    chain_id: int,
    cl_probe_report_sha256: str,
    wsteth_pools_report_sha256: str,
    curve_venues_report_sha256: str,
    fluid_probe_report_sha256: str,
    cl_probe_block_number: int,
    wsteth_pools_block_number: int,
    curve_venues_block_number: int,
    fluid_probe_block_number: int,
    cl_probe_block_hash: str,
    wsteth_pools_block_hash: str,
    curve_venues_block_hash: str,
    fluid_probe_block_hash: str,
    target_curve_pool_key: str,
    fluid_pool_address: str,
    effective_exchange_rate_wad: int,
) -> str:
    """Compute canonical provenance binding SHA-256 across all four pinned inputs."""
    payload = {
        "schema": TRI_DEEP_FLUID_DISJOINT_SCHEMA,
        "capture_mode": capture_mode,
        "chain_id": chain_id,
        "cl_probe_report_sha256": cl_probe_report_sha256,
        "wsteth_pools_report_sha256": wsteth_pools_report_sha256,
        "curve_venues_report_sha256": curve_venues_report_sha256,
        "fluid_probe_report_sha256": fluid_probe_report_sha256,
        "cl_probe_block_number": cl_probe_block_number,
        "wsteth_pools_block_number": wsteth_pools_block_number,
        "curve_venues_block_number": curve_venues_block_number,
        "fluid_probe_block_number": fluid_probe_block_number,
        "cl_probe_block_hash": cl_probe_block_hash,
        "wsteth_pools_block_hash": wsteth_pools_block_hash,
        "curve_venues_block_hash": curve_venues_block_hash,
        "fluid_probe_block_hash": fluid_probe_block_hash,
        "target_curve_pool_key": target_curve_pool_key,
        "fluid_pool_address": fluid_pool_address,
        "effective_exchange_rate_wad": str(effective_exchange_rate_wad),
    }
    return sha256_hex(canonical_json(payload))


# ---------------------------------------------------------------------------
# Strictly conservative piecewise-linear Fluid first-hop oracle (ZERO extrapolation)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FluidLadderKnot:
    """One verified safe ladder knot on Fluid DEX Pool #1 ``ETH -> wstETH``."""

    size_eth: int
    eth_in_wei: int
    wsteth_out_wei: int
    capacity_utilization_bps: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "size_eth": self.size_eth,
            "eth_in_wei": str(self.eth_in_wei),
            "wsteth_out_wei": str(self.wsteth_out_wei),
            "capacity_utilization_bps": self.capacity_utilization_bps,
        }


class FluidLadderOracle:
    """Strictly conservative piecewise-linear Fluid DEX Pool #1 ``ETH -> wstETH`` oracle.

    Constructed exclusively from ``(0, 0)`` and verified contiguous quotable ladder knots
    ``(eth_in_wei, wsteth_out_wei)``, strictly capped at BOTH ``max_quoted_size_eth`` AND
    ``<= max_safe_capacity_utilization_bps`` (default 90%) of Fluid
    ``total_available_wsteth_wei``.

    - Exact-in (``ETH -> wstETH``): piecewise-linear secant chord with floor division,
      yielding a strictly conservative lower bound on ``wsteth_out_wei`` for concave curves.
    - Exact-out (``wstETH -> required ETH``): exact inverse of the secant chord with
      ceiling division, yielding a strictly conservative upper bound on required ``eth_in_wei``
      so ``quote_exact_in(quote_exact_out(w)) >= w`` for every integer
      ``1 <= w <= max_safe_wsteth_out_wei``.
    - ZERO extrapolation: any query above ``max_safe_eth_in_wei`` or ``max_safe_wsteth_out_wei``
      returns ``None``.
    """

    def __init__(
        self,
        *,
        pool_key: str,
        pool_address: str,
        total_available_wsteth_wei: int,
        max_safe_capacity_utilization_bps: int,
        max_quoted_size_eth: int | None,
        safe_knots: Sequence[FluidLadderKnot],
    ) -> None:
        self.pool_key = pool_key
        self.pool_address = pool_address
        self.total_available_wsteth_wei = _strict_int(
            total_available_wsteth_wei,
            "total_available_wsteth_wei",
            low=0,
            high=UINT256_MAX,
        )
        self.max_safe_capacity_utilization_bps = _strict_int(
            max_safe_capacity_utilization_bps,
            "max_safe_capacity_utilization_bps",
            low=1,
            high=MAX_SAFE_RESERVE_UTILIZATION_BPS,
        )
        self.max_safe_wsteth_by_capacity_wei = (
            self.total_available_wsteth_wei * self.max_safe_capacity_utilization_bps
        ) // BPS_SCALE
        self.max_quoted_size_eth: int | None = (
            None
            if max_quoted_size_eth is None
            else _strict_int(max_quoted_size_eth, "max_quoted_size_eth", low=1)
        )

        origin = FluidLadderKnot(
            size_eth=0,
            eth_in_wei=0,
            wsteth_out_wei=0,
            capacity_utilization_bps=0,
        )
        checked_knots: list[FluidLadderKnot] = [origin]
        prev_size = 0
        prev_e = 0
        prev_w = 0
        for knot in safe_knots:
            if knot.size_eth <= prev_size:
                raise ValueError("Fluid ladder knots must have strictly increasing size_eth")
            if knot.eth_in_wei != knot.size_eth * WAD:
                raise ValueError("Fluid ladder knot eth_in_wei must equal size_eth * WAD")
            if knot.eth_in_wei <= prev_e:
                raise ValueError("Fluid ladder knots must have strictly increasing eth_in_wei")
            if knot.wsteth_out_wei <= prev_w:
                raise ValueError("Fluid ladder knots must have strictly increasing wsteth_out_wei")
            if knot.wsteth_out_wei > self.max_safe_wsteth_by_capacity_wei:
                raise ValueError("Fluid ladder knot exceeds max_safe_wsteth_by_capacity_wei cap")
            if knot.capacity_utilization_bps > self.max_safe_capacity_utilization_bps:
                raise ValueError("Fluid ladder knot exceeds max_safe_capacity_utilization_bps")
            if self.max_quoted_size_eth is not None and knot.size_eth > self.max_quoted_size_eth:
                raise ValueError("Fluid ladder knot exceeds max_quoted_size_eth")
            checked_knots.append(knot)
            prev_size = knot.size_eth
            prev_e = knot.eth_in_wei
            prev_w = knot.wsteth_out_wei

        self.knots: tuple[FluidLadderKnot, ...] = tuple(checked_knots)
        self.safe_knot_count = len(self.knots) - 1
        self.max_safe_size_eth: int | None = (
            None if self.safe_knot_count == 0 else self.knots[-1].size_eth
        )
        self._e_points: tuple[int, ...] = tuple(k.eth_in_wei for k in self.knots)
        self._w_points: tuple[int, ...] = tuple(k.wsteth_out_wei for k in self.knots)
        self.max_safe_eth_in_wei = self._e_points[-1]
        self.max_safe_wsteth_out_wei = self._w_points[-1]

    @property
    def safe_wsteth_knot_values(self) -> tuple[int, ...]:
        """Return strictly positive safe knot ``wsteth_out_wei`` values in ascending order."""
        return self._w_points[1:]

    def quote_exact_in(self, eth_in_wei: int) -> int | None:
        """Strictly conservative floor lower bound on ``wsteth_out_wei`` for ``eth_in_wei``."""
        e = _strict_int(eth_in_wei, "eth_in_wei", low=0, high=UINT256_MAX)
        if e <= 0 or e > self.max_safe_eth_in_wei or self.safe_knot_count == 0:
            return None
        idx = bisect_left(self._e_points, e)
        if self._e_points[idx] == e:
            return self._w_points[idx]
        e0 = self._e_points[idx - 1]
        e1 = self._e_points[idx]
        w0 = self._w_points[idx - 1]
        w1 = self._w_points[idx]
        return w0 + ((e - e0) * (w1 - w0)) // (e1 - e0)

    def quote_exact_out(self, wsteth_out_wei: int) -> int | None:
        """Strictly conservative ceil upper bound on ``eth_in_wei`` for ``wsteth_out_wei``."""
        w = _strict_int(wsteth_out_wei, "wsteth_out_wei", low=0, high=UINT256_MAX)
        if w <= 0 or w > self.max_safe_wsteth_out_wei or self.safe_knot_count == 0:
            return None
        idx = bisect_left(self._w_points, w)
        if self._w_points[idx] == w:
            return self._e_points[idx]
        w0 = self._w_points[idx - 1]
        w1 = self._w_points[idx]
        e0 = self._e_points[idx - 1]
        e1 = self._e_points[idx]
        return e0 + _ceil_div((w - w0) * (e1 - e0), w1 - w0)

    def to_model_dict(self) -> dict[str, Any]:
        return {
            "pool_key": self.pool_key,
            "pool_address": self.pool_address,
            "interpolation_mode": FLUID_INTERPOLATION_MODE,
            "extrapolation_permitted": False,
            "total_available_wsteth_wei": str(self.total_available_wsteth_wei),
            "max_safe_capacity_utilization_bps": self.max_safe_capacity_utilization_bps,
            "max_safe_wsteth_by_capacity_wei": str(self.max_safe_wsteth_by_capacity_wei),
            "max_quoted_size_eth": self.max_quoted_size_eth,
            "max_safe_size_eth": self.max_safe_size_eth,
            "safe_knot_count": self.safe_knot_count,
            "highest_safe_knot_eth_in_wei": str(self.max_safe_eth_in_wei),
            "highest_safe_knot_wsteth_out_wei": str(self.max_safe_wsteth_out_wei),
            "knots": [k.to_dict() for k in self.knots],
        }


def _extract_fluid_ladder_oracle(
    fluid_probe_report: Mapping[str, Any],
    *,
    max_safe_capacity_utilization_bps: int,
) -> tuple[FluidLadderOracle, dict[str, Any]]:
    """Fail-closed verify ``oasis.reth-fluid-wsteth-probe.v1`` & extract Fluid first-hop ladder."""
    raw = _require_mapping(fluid_probe_report, "fluid_probe")
    if not verify_reth_fluid_wsteth_probe_report(raw):
        raise ValueError("fluid_probe failed verify_reth_fluid_wsteth_probe_report")

    prov = raw["provenance"]
    rates = raw["protocol_rates"]
    pool = raw["fluid_pool"]
    verdict = raw["first_hop_adapter_verdict"]
    summary = raw["summary"]

    pool_key = str(pool["pool_key"])
    pool_address = str(pool["address"])
    if pool_key != FLUID_WSTETH_ETH_POOL_KEY or pool_address != FLUID_WSTETH_ETH_POOL_ADDRESS:
        raise ValueError("fluid_probe pool identity mismatch against canonical Fluid DEX Pool #1")

    total_avail_wsteth = int(pool["total_available_wsteth_wei"], 10)
    max_safe_wsteth = (total_avail_wsteth * max_safe_capacity_utilization_bps) // BPS_SCALE
    raw_max_quoted = summary["max_fluid_quotable_size_eth"]
    max_quoted_size_eth: int | None = None if raw_max_quoted is None else int(raw_max_quoted)

    safe_knots: list[FluidLadderKnot] = []
    if total_avail_wsteth > 0 and max_quoted_size_eth is not None:
        prev_w = 0
        for row in raw["ladder_quotes"]:
            size_eth = int(row["size_eth"])
            if size_eth > max_quoted_size_eth:
                break
            if row["quotable"] is not True or row["fluid_wsteth_out_wei"] is None:
                # Never interpolate across an unquotable gap.
                break
            eth_in = int(row["size_eth_wei"], 10)
            w_out = int(row["fluid_wsteth_out_wei"], 10)
            if w_out <= prev_w:
                break
            util_bps = (w_out * BPS_SCALE) // total_avail_wsteth
            if w_out > max_safe_wsteth or util_bps > max_safe_capacity_utilization_bps:
                break
            safe_knots.append(
                FluidLadderKnot(
                    size_eth=size_eth,
                    eth_in_wei=eth_in,
                    wsteth_out_wei=w_out,
                    capacity_utilization_bps=util_bps,
                )
            )
            prev_w = w_out

    oracle = FluidLadderOracle(
        pool_key=pool_key,
        pool_address=pool_address,
        total_available_wsteth_wei=total_avail_wsteth,
        max_safe_capacity_utilization_bps=max_safe_capacity_utilization_bps,
        max_quoted_size_eth=max_quoted_size_eth,
        safe_knots=safe_knots,
    )
    meta = {
        "block_number": int(prov["block_number"]),
        "block_hash": str(prov["block_hash"]),
        "report_sha256": str(raw["report_sha256"]),
        "probe_binding_sha256": str(prov["probe_binding_sha256"]),
        "steth_per_token_wad": int(rates["steth_per_token_wad"], 10),
        "adapter_verdict": str(verdict["verdict"]),
        "pool_key": pool_key,
        "pool_address": pool_address,
    }
    return oracle, meta


@dataclass(frozen=True, slots=True)
class _FluidCurveTwoHopQuote:
    reth_out_wei: int
    wsteth_in_wei: int
    eth_in_wei: int


class _FluidCurveTwoHopOracle:
    """Memoized exact-output oracle for ``Fluid Pool #1 ETH/wstETH -> Curve wstETH/rETH``."""

    def __init__(
        self,
        fluid_ladder: FluidLadderOracle,
        curve_ladder: CurveLadderOracle,
    ) -> None:
        self._fluid = fluid_ladder
        self._curve = curve_ladder
        self._cache: dict[int, _FluidCurveTwoHopQuote | None] = {}

    def quote_exact_out(self, reth_out_wei: int) -> _FluidCurveTwoHopQuote | None:
        out = _strict_int(reth_out_wei, "reth_out_wei", low=1, high=UINT256_MAX)
        if out not in self._cache:
            w_in = self._curve.quote_exact_out(out)
            if w_in is None:
                self._cache[out] = None
            else:
                eth_in = self._fluid.quote_exact_out(w_in)
                if eth_in is None:
                    self._cache[out] = None
                else:
                    self._cache[out] = _FluidCurveTwoHopQuote(
                        reth_out_wei=out,
                        wsteth_in_wei=w_in,
                        eth_in_wei=eth_in,
                    )
        return self._cache[out]

    def max_fillable_up_to(self, cap_reth_wei: int) -> int:
        cap = min(
            _strict_int(cap_reth_wei, "cap_reth_wei", low=1, high=UINT256_MAX),
            self._curve.max_safe_reth_out_wei,
        )
        if cap <= 0 or self._fluid.safe_knot_count == 0:
            return 0
        if self.quote_exact_out(cap) is not None:
            return cap
        if self.quote_exact_out(1) is None:
            return 0
        lo = 1
        hi = cap
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if self.quote_exact_out(mid) is not None:
                lo = mid
            else:
                hi = mid
        return lo


# ---------------------------------------------------------------------------
# 5-Pool Disjointness Proof (Candidate D: zero shared pools across tx1, tx2, tx3)
# ---------------------------------------------------------------------------


def build_candidate_d_pool_disjointness_proof(
    *,
    ekubo_direct_pool_id: str,
    ekubo_eth_wsteth_pool_id: str,
    univ4_wsteth_reth_pool_ids: Sequence[str],
    fluid_pool_key: str,
    fluid_pool_address: str,
    target_curve_pool_key: str,
    target_curve_pool_address: str,
) -> dict[str, Any]:
    """Programmatically verify Candidate D uses 5 pairwise-disjoint pools (0 shared pools)."""
    tx1_pools = [POOL_KEY_EKUBO_ETH_RETH]
    tx2_pools = [POOL_KEY_EKUBO_ETH_WSTETH, POOL_KEY_UNIV4_WSTETH_RETH]
    tx3_pools = [fluid_pool_key, target_curve_pool_key]

    s1 = set(tx1_pools)
    s2 = set(tx2_pools)
    s3 = set(tx3_pools)
    ov_12 = sorted(s1 & s2)
    ov_13 = sorted(s1 & s3)
    ov_23 = sorted(s2 & s3)

    all_listed = [*tx1_pools, *tx2_pools, *tx3_pools]
    unique_keys = set(all_listed)
    unique_count = len(unique_keys)
    shared_count = len(all_listed) - unique_count

    # Verify underlying on-chain pool identities are also pairwise distinct.
    v4_ids = sorted(str(pid) for pid in univ4_wsteth_reth_pool_ids)
    identity_tokens: list[str] = [
        f"ekubo:{ekubo_direct_pool_id}",
        f"ekubo:{ekubo_eth_wsteth_pool_id}",
        *[f"univ4:{pid}" for pid in v4_ids],
        f"fluid:{fluid_pool_address}",
        f"curve:{target_curve_pool_address}",
    ]
    identities_distinct = (
        bool(v4_ids)
        and ekubo_direct_pool_id != ekubo_eth_wsteth_pool_id
        and fluid_pool_address != target_curve_pool_address
        and len(set(identity_tokens)) == len(identity_tokens)
    )

    verified = (
        shared_count == 0
        and unique_count == 5
        and not ov_12
        and not ov_13
        and not ov_23
        and identities_distinct
    )

    return {
        "tx1_pools": tx1_pools,
        "tx2_pools": tx2_pools,
        "tx3_pools": tx3_pools,
        "tx1_tx2_overlap": ov_12,
        "tx1_tx3_overlap": ov_13,
        "tx2_tx3_overlap": ov_23,
        "pool_identities": {
            POOL_KEY_EKUBO_ETH_RETH: ekubo_direct_pool_id,
            POOL_KEY_EKUBO_ETH_WSTETH: ekubo_eth_wsteth_pool_id,
            POOL_KEY_UNIV4_WSTETH_RETH: v4_ids,
            fluid_pool_key: fluid_pool_address,
            target_curve_pool_key: target_curve_pool_address,
        },
        "candidate_d_unique_pool_count": unique_count,
        "candidate_d_shared_pool_count": shared_count,
        "candidate_d_disjoint_pools_verified": verified,
    }


# ---------------------------------------------------------------------------
# Candidate D exact pure-integer 5-pool-disjoint 3-tx optimizer
# ---------------------------------------------------------------------------


def _solve_candidate_d_fluid_disjoint_3tx(
    *,
    ekubo_direct: _EkuboDirectOracle,
    ekubo_first_hop: _EkuboWstethFirstHopOracle,
    v4_second_leg: _UniV4SecondLegOracle,
    fluid_ladder: FluidLadderOracle,
    curve_ladder: CurveLadderOracle,
    fluid_curve_two_hop: _FluidCurveTwoHopOracle,
    max_burnable_reth_wei: int,
    ekubo_max_fillable_wei: int,
    wsteth_two_hop_max_fillable_wei: int,
    fluid_curve_max_fillable_wei: int,
    incumbent_a: _TriAllocation,
    candidate_b: _TriAllocation,
    candidate_c: _TriAllocation,
    ekubo_single_opt_reth: int,
    exchange_rate_wad: int,
    grid_steps: int,
    ekubo_per_crossed_tick_gas: int,
    wsteth_per_crossed_tick_gas: int,
    base_fee_wei: int,
    min_dual_leg_reth_wei: int,
) -> _TriAllocation:
    """Exact separable 5-pool-disjoint 3-tx optimizer: Ekubo + UniV4(Ekubo) + Curve(Fluid)."""
    if curve_ladder.safe_knot_count == 0 or curve_ladder.max_safe_reth_out_wei <= 0:
        return _infeasible_tri(REASON_CURVE_NO_SAFE_KNOTS)
    if fluid_ladder.safe_knot_count == 0 or fluid_ladder.max_safe_wsteth_out_wei <= 0:
        return _infeasible_tri(REASON_FLUID_NO_SAFE_KNOTS)

    has_floor = min_dual_leg_reth_wei > 0
    min_leg = min_dual_leg_reth_wei if has_floor else 1
    three_min_leg = 3 * min_leg
    if max_burnable_reth_wei < three_min_leg:
        return _infeasible_tri(
            "max_burnable_below_min_tri_leg_floor"
            if has_floor
            else "max_burnable_too_small_for_fluid_disjoint_3tx"
        )

    cap_e = min(max_burnable_reth_wei - 2 * min_leg, ekubo_max_fillable_wei)
    cap_v4 = min(max_burnable_reth_wei - 2 * min_leg, wsteth_two_hop_max_fillable_wei)
    cap_c = min(max_burnable_reth_wei - 2 * min_leg, fluid_curve_max_fillable_wei)
    if cap_e < min_leg or cap_v4 < min_leg or cap_c < min_leg:
        return _infeasible_tri("venue_fillable_depth_below_min_tri_leg_floor")

    tx2_cache: dict[int, tuple[int, int, str, int, int] | None] = {}

    def _quote_tx2(q_v4: int) -> tuple[int, int, str, int, int] | None:
        """Return ``(wsteth_in, tx2_eth_in, v4_venue, ek_ticks, v4_ticks)`` for unshared tx2."""
        if q_v4 not in tx2_cache:
            v4_q = v4_second_leg.quote_exact_out(q_v4)
            if v4_q is None:
                tx2_cache[q_v4] = None
            else:
                ek_l1 = ekubo_first_hop.quote_exact_out(v4_q.wsteth_in_wei)
                if ek_l1 is None:
                    tx2_cache[q_v4] = None
                else:
                    tx2_cache[q_v4] = (
                        v4_q.wsteth_in_wei,
                        ek_l1.eth_in_wei,
                        v4_q.venue,
                        ek_l1.ticks_crossed,
                        v4_q.ticks_crossed,
                    )
        return tx2_cache[q_v4]

    def _eval_triple(q_e: int, q_v4: int, q_c: int) -> _TriAllocation | None:
        if (
            q_e < min_leg
            or q_v4 < min_leg
            or q_c < min_leg
            or q_e > cap_e
            or q_v4 > cap_v4
            or q_c > cap_c
            or q_e + q_v4 + q_c > max_burnable_reth_wei
        ):
            return None
        eq = ekubo_direct.quote_filled(q_e)
        if eq is None:
            return None
        tx2_q = _quote_tx2(q_v4)
        if tx2_q is None:
            return None
        fc_q = fluid_curve_two_hop.quote_exact_out(q_c)
        if fc_q is None:
            return None

        w_v4, tx2_eth, v4_venue, ek_ws_ticks, v4_ticks = tx2_q
        total_reth = q_e + q_v4 + q_c
        redeemed = (total_reth * exchange_rate_wad) // WAD
        total_eth_in = eq.eth_in_wei + tx2_eth + fc_q.eth_in_wei
        gross = redeemed - total_eth_in
        extra_tick_gas = (
            eq.ticks_crossed * ekubo_per_crossed_tick_gas
            + (ek_ws_ticks + v4_ticks) * wsteth_per_crossed_tick_gas
        )
        return _TriAllocation(
            feasible=True,
            infeasible_reason=None,
            ekubo_direct_reth_burned_wei=q_e,
            univ4_reth_burned_wei=q_v4,
            curve_reth_burned_wei=q_c,
            ekubo_direct_eth_in_wei=eq.eth_in_wei,
            univ4_wsteth_in_wei=w_v4,
            curve_wsteth_in_wei=fc_q.wsteth_in_wei,
            tx2_eth_in_wei=tx2_eth,
            tx3_eth_in_wei=fc_q.eth_in_wei,
            tx3_standalone_eth_in_wei=fc_q.eth_in_wei,
            univ4_leg2_venue=v4_venue,
            curve_leg2_venue=curve_ladder.pool_key,
            eth_redeemed_wei=redeemed,
            gross_profit_wei=gross,
            objective_wei=gross - extra_tick_gas * base_fee_wei,
            ekubo_direct_ticks_crossed=eq.ticks_crossed,
            ekubo_wsteth_ticks_crossed=ek_ws_ticks,
            univ4_ticks_crossed=v4_ticks,
        )

    best: _TriAllocation | None = None

    def _consider(cand: _TriAllocation | None) -> None:
        nonlocal best
        if cand is not None and (best is None or _tri_rank(cand) > _tri_rank(best)):
            best = cand

    surplus = max_burnable_reth_wei - three_min_leg
    if surplus == 0:
        only_cand = _eval_triple(min_leg, min_leg, min_leg)
        return (
            only_cand
            if only_cand is not None
            else _infeasible_tri("fluid_disjoint_3tx_no_feasible_triple")
        )

    # Stage 1: Separable 1D tables + exact Curve & Fluid knot vertices + O(N^2) prefix-max scan.
    e_pts: set[int] = {min_leg, cap_e}
    v4_pts: set[int] = {min_leg, cap_v4}
    c_pts: set[int] = {min_leg, cap_c}

    step_e = max(1, (cap_e - min_leg) // grid_steps) if cap_e > min_leg else 1
    step_v4 = max(1, (cap_v4 - min_leg) // grid_steps) if cap_v4 > min_leg else 1
    step_c = max(1, (cap_c - min_leg) // grid_steps) if cap_c > min_leg else 1
    for k in range(1, grid_steps):
        qe = min_leg + k * step_e
        if qe < cap_e:
            e_pts.add(qe)
        qv = min_leg + k * step_v4
        if qv < cap_v4:
            v4_pts.add(qv)
        qc = min_leg + k * step_c
        if qc < cap_c:
            c_pts.add(qc)

    for knot_r in curve_ladder.safe_reth_knot_values:
        if min_leg <= knot_r <= cap_c:
            c_pts.add(knot_r)
    for knot_w in fluid_ladder.safe_wsteth_knot_values:
        mapped_r = curve_ladder.quote_exact_in(knot_w)
        if mapped_r is not None and min_leg <= mapped_r <= cap_c:
            c_pts.add(mapped_r)

    if ekubo_single_opt_reth > 0:
        e_pts.add(max(min_leg, min(cap_e, ekubo_single_opt_reth)))
    for ref_alloc in (incumbent_a, candidate_b, candidate_c):
        if not ref_alloc.feasible:
            continue
        if ref_alloc.ekubo_direct_reth_burned_wei >= min_leg:
            e_pts.add(min(cap_e, ref_alloc.ekubo_direct_reth_burned_wei))
        if ref_alloc.univ4_reth_burned_wei >= min_leg:
            v4_pts.add(min(cap_v4, ref_alloc.univ4_reth_burned_wei))
        if ref_alloc.curve_reth_burned_wei >= min_leg:
            c_pts.add(min(cap_c, ref_alloc.curve_reth_burned_wei))

    ek_table: list[tuple[int, int, int]] = []
    for qe in sorted(e_pts):
        eq = ekubo_direct.quote_filled(qe)
        if eq is not None:
            ek_table.append((qe, eq.eth_in_wei, eq.ticks_crossed))

    v4_table: list[tuple[int, int, int]] = []
    for qv in sorted(v4_pts):
        tx2_q = _quote_tx2(qv)
        if tx2_q is not None:
            v4_table.append((qv, tx2_q[1], tx2_q[3] + tx2_q[4]))

    c_table: list[tuple[int, int]] = []
    for qc in sorted(c_pts):
        fc_q = fluid_curve_two_hop.quote_exact_out(qc)
        if fc_q is not None:
            c_table.append((qc, fc_q.eth_in_wei))

    # Build prefix-best lookup over sorted c_table by separable net value (qc*rate//WAD - eth_in).
    c_sorted_q: list[int] = []
    c_prefix_best_q: list[int] = []
    c_prefix_best_eth: list[int] = []
    best_c_val: tuple[int, int] | None = None
    best_c_pair: tuple[int, int] = (0, 0)
    for qc, c_eth in c_table:
        val_rank = ((qc * exchange_rate_wad) // WAD - c_eth, -qc)
        if best_c_val is None or val_rank > best_c_val:
            best_c_val = val_rank
            best_c_pair = (qc, c_eth)
        c_sorted_q.append(qc)
        c_prefix_best_q.append(best_c_pair[0])
        c_prefix_best_eth.append(best_c_pair[1])

    # Scan (q_e, q_v4) with O(log |c_table|) prefix-best q_c AND exact remaining-cap q_c!
    best_grid_triple: tuple[int, int, int] | None = None
    best_grid_rank: tuple[int, int, int, int] | None = None
    if c_sorted_q:
        for qe, ek_eth, ek_ticks in ek_table:
            ek_gas_cost = ek_ticks * ekubo_per_crossed_tick_gas * base_fee_wei
            for qv, v4_eth, ws_ticks in v4_table:
                rem_c = max_burnable_reth_wei - qe - qv
                if rem_c < c_sorted_q[0]:
                    continue
                pos = bisect_left(c_sorted_q, rem_c + 1) - 1
                if pos < 0:
                    continue
                ws_gas_cost = ws_ticks * wsteth_per_crossed_tick_gas * base_fee_wei
                # Check both prefix-best q_c <= rem_c and largest grid q_c <= rem_c.
                cand_cs = (
                    (c_prefix_best_q[pos], c_prefix_best_eth[pos]),
                    c_table[pos],
                )
                for qc, c_eth in cand_cs:
                    total_q = qe + qv + qc
                    redeemed = (total_q * exchange_rate_wad) // WAD
                    obj = redeemed - ek_eth - v4_eth - c_eth - ek_gas_cost - ws_gas_cost
                    rank = (obj, -total_q, qe, qv)
                    if best_grid_rank is None or rank > best_grid_rank:
                        best_grid_rank = rank
                        best_grid_triple = (qe, qv, qc)

    if best_grid_triple is not None:
        _consider(_eval_triple(*best_grid_triple))

    # Warm-start seeds from Candidate C, Incumbent A, Candidate B, and boundary projections.
    seed_triples: list[tuple[int, int, int]] = [(min_leg, min_leg, min_leg)]
    if candidate_c.feasible:
        c_e = max(min_leg, min(cap_e, candidate_c.ekubo_direct_reth_burned_wei))
        c_v = max(min_leg, min(cap_v4, candidate_c.univ4_reth_burned_wei))
        c_c = max(min_leg, min(cap_c, candidate_c.curve_reth_burned_wei))
        seed_triples.append((c_e, c_v, c_c))
        rem_cap_c = min(cap_c, max_burnable_reth_wei - c_e - c_v)
        if rem_cap_c >= min_leg:
            seed_triples.append((c_e, c_v, rem_cap_c))
    if incumbent_a.feasible:
        a_e = max(min_leg, min(cap_e, incumbent_a.ekubo_direct_reth_burned_wei))
        a_v = max(min_leg, min(cap_v4, incumbent_a.univ4_reth_burned_wei))
        if a_v > min_leg:
            seed_triples.append((a_e, max(min_leg, a_v - min_leg), min_leg))
        rem_c = min(cap_c, max_burnable_reth_wei - a_e - a_v)
        if rem_c >= min_leg:
            seed_triples.append((a_e, a_v, rem_c))
        for knot_r in curve_ladder.safe_reth_knot_values:
            if min_leg <= knot_r <= cap_c:
                v_adj = min(cap_v4, max(min_leg, max_burnable_reth_wei - a_e - knot_r))
                if a_e + v_adj + knot_r <= max_burnable_reth_wei:
                    seed_triples.append((a_e, v_adj, knot_r))
    if candidate_b.feasible:
        b_e = max(min_leg, min(cap_e, candidate_b.ekubo_direct_reth_burned_wei))
        b_c = max(min_leg, min(cap_c, candidate_b.curve_reth_burned_wei))
        if b_c > min_leg:
            seed_triples.append((b_e, min_leg, max(min_leg, b_c - min_leg)))
        rem_v4 = min(cap_v4, max_burnable_reth_wei - b_e - b_c)
        if rem_v4 >= min_leg:
            seed_triples.append((b_e, rem_v4, b_c))

    for te, tv, tc in seed_triples:
        _consider(_eval_triple(te, tv, tc))

    if best is None:
        return _infeasible_tri("fluid_disjoint_3tx_no_feasible_triple")

    # Stage 2: Exact pure-integer 3D coordinate & pairwise-transfer refinement.
    delta = max(1, surplus // (2 * grid_steps))
    min_delta = max(1, surplus // BPS_SCALE)
    for _ in range(128):
        ce = best.ekubo_direct_reth_burned_wei
        cv = best.univ4_reth_burned_wei
        cc = best.curve_reth_burned_wei
        se = min(delta, ce - min_leg) if ce > min_leg else 0
        sv = min(delta, cv - min_leg) if cv > min_leg else 0
        sc = min(delta, cc - min_leg) if cc > min_leg else 0
        rem = max_burnable_reth_wei - (ce + cv + cc)

        neighbors: list[tuple[int, int, int]] = [
            (ce + delta, cv, cc),
            (ce, cv + delta, cc),
            (ce, cv, cc + delta),
        ]
        if se > 0:
            neighbors.extend(
                [
                    (ce - se, cv, cc),
                    (ce - se, cv + se, cc),
                    (ce - se, cv, cc + se),
                ]
            )
        if sv > 0:
            neighbors.extend(
                [
                    (ce, cv - sv, cc),
                    (ce + sv, cv - sv, cc),
                    (ce, cv - sv, cc + sv),
                ]
            )
        if sc > 0:
            neighbors.extend(
                [
                    (ce, cv, cc - sc),
                    (ce + sc, cv, cc - sc),
                    (ce, cv + sc, cc - sc),
                ]
            )
        if rem > 0:
            neighbors.extend(
                [
                    (min(cap_e, ce + rem), cv, cc),
                    (ce, min(cap_v4, cv + rem), cc),
                    (ce, cv, min(cap_c, cc + rem)),
                ]
            )

        improved = False
        for ne, nv, nc in neighbors:
            if ne == ce and nv == cv and nc == cc:
                continue
            cand = _eval_triple(ne, nv, nc)
            if cand is not None and _tri_rank(cand) > _tri_rank(best):
                best = cand
                improved = True
        if improved:
            continue
        if delta <= min_delta:
            break
        delta = max(min_delta, delta // 2)

    return best


# ---------------------------------------------------------------------------
# Strategy serialization, EIP-170 architecture verdict, aggregation & sealing
# ---------------------------------------------------------------------------


def _compute_three_way_shares_bps(
    ekubo_reth: int,
    univ4_reth: int,
    curve_reth: int,
) -> tuple[int, int, int]:
    total = ekubo_reth + univ4_reth + curve_reth
    if total <= 0:
        return 0, 0, 0
    if univ4_reth == 0 and curve_reth == 0:
        return BPS_SCALE, 0, 0
    if curve_reth == 0:
        ek_bps = (ekubo_reth * BPS_SCALE) // total
        return ek_bps, BPS_SCALE - ek_bps, 0
    if univ4_reth == 0:
        ek_bps = (ekubo_reth * BPS_SCALE) // total
        return ek_bps, 0, BPS_SCALE - ek_bps
    ek_bps = (ekubo_reth * BPS_SCALE) // total
    v4_bps = (univ4_reth * BPS_SCALE) // total
    return ek_bps, v4_bps, BPS_SCALE - ek_bps - v4_bps


def _compute_policy_max_bribe_wei(
    *,
    profitable: bool,
    net_profit_wei: int,
    bribe_share_bps: int,
    min_net_profit_wei: int,
) -> int:
    if not profitable or net_profit_wei <= 0:
        return 0
    raw_cap = max(0, net_profit_wei - min_net_profit_wei)
    share_cap = (net_profit_wei * bribe_share_bps) // BPS_SCALE
    return min(raw_cap, share_cap)


def _compute_breakeven_base_fee_wei(
    *,
    feasible: bool,
    gross_profit_wei: int,
    gas_used: int,
    min_net_profit_wei: int,
) -> int:
    if not feasible or gas_used <= 0 or gross_profit_wei < min_net_profit_wei:
        return 0
    return (gross_profit_wei - min_net_profit_wei) // gas_used


def _build_strategy_entry(
    *,
    strategy: str,
    alloc: _TriAllocation,
    max_burnable_reth_wei: int,
    base_gas: int,
    ekubo_per_crossed_tick_gas: int,
    wsteth_per_crossed_tick_gas: int,
    base_fee_wei: int,
    bribe_share_bps: int,
    min_net_profit_wei: int,
) -> dict[str, Any]:
    tx_count = 3 if strategy in {STRATEGY_CANDIDATE_C, STRATEGY_CANDIDATE_D} else 2
    uses_curve = strategy in {STRATEGY_CANDIDATE_B, STRATEGY_CANDIDATE_C, STRATEGY_CANDIDATE_D}
    uses_fluid = strategy == STRATEGY_CANDIDATE_D
    shares_first_hop = strategy == STRATEGY_CANDIDATE_C

    tx3_first_hop_venue: str | None = None
    if alloc.feasible:
        if strategy == STRATEGY_CANDIDATE_C:
            tx3_first_hop_venue = EKUBO_ETH_WSTETH_VENUE
        elif strategy == STRATEGY_CANDIDATE_D:
            tx3_first_hop_venue = FLUID_WSTETH_ETH_POOL_KEY

    if uses_fluid:
        ekubo_first_hop_eth = alloc.tx2_eth_in_wei
        fluid_first_hop_eth = alloc.tx3_eth_in_wei
    else:
        ekubo_first_hop_eth = alloc.tx2_eth_in_wei + alloc.tx3_eth_in_wei
        fluid_first_hop_eth = 0

    if alloc.feasible:
        gas_used = (
            base_gas
            + alloc.ekubo_direct_ticks_crossed * ekubo_per_crossed_tick_gas
            + (alloc.ekubo_wsteth_ticks_crossed + alloc.univ4_ticks_crossed)
            * wsteth_per_crossed_tick_gas
        )
        gas_cost_wei = gas_used * base_fee_wei
        net_profit_wei = alloc.gross_profit_wei - gas_cost_wei
        profitable = net_profit_wei >= min_net_profit_wei
        ek_bps, v4_bps, c_bps = _compute_three_way_shares_bps(
            alloc.ekubo_direct_reth_burned_wei,
            alloc.univ4_reth_burned_wei,
            alloc.curve_reth_burned_wei,
        )
        util_bps = (alloc.total_reth_burned_wei * BPS_SCALE) // max_burnable_reth_wei
    else:
        gas_used = base_gas
        gas_cost_wei = gas_used * base_fee_wei
        net_profit_wei = -gas_cost_wei
        profitable = False
        ek_bps, v4_bps, c_bps = 0, 0, 0
        util_bps = 0

    max_bribe = _compute_policy_max_bribe_wei(
        profitable=profitable,
        net_profit_wei=net_profit_wei,
        bribe_share_bps=bribe_share_bps,
        min_net_profit_wei=min_net_profit_wei,
    )
    breakeven_bf = _compute_breakeven_base_fee_wei(
        feasible=alloc.feasible,
        gross_profit_wei=alloc.gross_profit_wei,
        gas_used=gas_used,
        min_net_profit_wei=min_net_profit_wei,
    )

    return {
        "strategy": strategy,
        "tx_count": tx_count,
        "uses_curve_adapter": uses_curve,
        "uses_fluid_first_hop": uses_fluid,
        "shares_ekubo_first_hop": shares_first_hop,
        "tx3_first_hop_venue": tx3_first_hop_venue,
        "feasible": alloc.feasible,
        "profitable": profitable,
        "infeasible_reason": alloc.infeasible_reason,
        "ekubo_direct_reth_burned_wei": str(alloc.ekubo_direct_reth_burned_wei),
        "univ4_reth_burned_wei": str(alloc.univ4_reth_burned_wei),
        "curve_reth_burned_wei": str(alloc.curve_reth_burned_wei),
        "total_reth_burned_wei": str(alloc.total_reth_burned_wei),
        "ekubo_direct_share_bps": ek_bps,
        "univ4_share_bps": v4_bps,
        "curve_share_bps": c_bps,
        "capacity_utilization_bps": util_bps,
        "ekubo_direct_eth_in_wei": str(alloc.ekubo_direct_eth_in_wei),
        "univ4_wsteth_in_wei": str(alloc.univ4_wsteth_in_wei),
        "curve_wsteth_in_wei": str(alloc.curve_wsteth_in_wei),
        "total_wsteth_first_hop_wei": str(alloc.total_wsteth_first_hop_wei),
        "tx2_eth_in_wei": str(alloc.tx2_eth_in_wei),
        "tx3_eth_in_wei": str(alloc.tx3_eth_in_wei),
        "tx3_standalone_eth_in_wei": str(alloc.tx3_standalone_eth_in_wei),
        "ekubo_first_hop_eth_in_wei": str(ekubo_first_hop_eth),
        "fluid_first_hop_eth_in_wei": str(fluid_first_hop_eth),
        "shared_first_hop_marginal_slippage_wei": str(alloc.shared_first_hop_marginal_slippage_wei),
        "total_eth_in_wei": str(alloc.total_eth_in_wei),
        "univ4_leg2_venue": alloc.univ4_leg2_venue,
        "curve_leg2_venue": alloc.curve_leg2_venue,
        "eth_redeemed_wei": str(alloc.eth_redeemed_wei),
        "gross_profit_wei": str(alloc.gross_profit_wei),
        "ekubo_direct_ticks_crossed": alloc.ekubo_direct_ticks_crossed,
        "ekubo_wsteth_ticks_crossed": alloc.ekubo_wsteth_ticks_crossed,
        "univ4_ticks_crossed": alloc.univ4_ticks_crossed,
        "gas_used": gas_used,
        "gas_cost_wei": str(gas_cost_wei),
        "net_profit_wei": str(net_profit_wei),
        "policy_max_bribe_wei": str(max_bribe),
        "breakeven_base_fee_wei": str(breakeven_bf),
    }


def _actionable_net(entry: Mapping[str, Any]) -> int:
    return int(entry["net_profit_wei"], 10) if entry["profitable"] is True else 0


def _select_best_strategy(
    strategies: Mapping[str, Mapping[str, Any]],
) -> tuple[str, int]:
    best_name = WINNER_NONE_PROFITABLE
    best_rank: tuple[int, int] | None = None
    best_net = 0
    for name in EVALUATED_STRATEGIES:
        entry = strategies[name]
        if entry["profitable"] is not True:
            continue
        net = int(entry["net_profit_wei"], 10)
        rank = (net, _STRATEGY_TIE_RANK[name])
        if best_rank is None or rank > best_rank:
            best_rank = rank
            best_name = name
            best_net = net
    return best_name, best_net


def _select_verdict_reference_base_fee_wei(sorted_base_fees_wei: Sequence[int]) -> int:
    """Select exact 0.25 Gwei when present, else highest <= 0.25 Gwei, else lowest configured."""
    if DEFAULT_VERDICT_REFERENCE_BASE_FEE_WEI in sorted_base_fees_wei:
        return DEFAULT_VERDICT_REFERENCE_BASE_FEE_WEI
    le_target = [f for f in sorted_base_fees_wei if f <= DEFAULT_VERDICT_REFERENCE_BASE_FEE_WEI]
    if le_target:
        return le_target[-1]
    return sorted_base_fees_wei[0]


def compute_eip170_architecture_verdict(
    *,
    qualifying_cell_count: int,
    qualifying_max_candidate_b_gain_wei: int,
    qualifying_max_candidate_c_gain_wei: int,
    qualifying_max_candidate_d_gain_wei: int,
    qualifying_max_candidate_d_vs_c_gain_wei: int,
    qualifying_any_candidate_d_beats_c: bool,
    min_net_gain_wei_threshold: int,
    min_fluid_gain_over_c_wei: int,
    monolithic_fits_safely: bool,
    monolithic_curve_only_fits_safely: bool,
    companion_fits_safely: bool,
) -> str:
    """Compute objective, deterministic EIP-170 monolithic vs companion-tx3 verdict."""
    if qualifying_cell_count <= 0:
        return ARCH_VERDICT_KEEP_DUAL_DEEP_2TX_ONLY

    best_alt_gain = max(
        qualifying_max_candidate_b_gain_wei,
        qualifying_max_candidate_c_gain_wei,
        qualifying_max_candidate_d_gain_wei,
    )
    if best_alt_gain < min_net_gain_wei_threshold:
        return ARCH_VERDICT_KEEP_DUAL_DEEP_2TX_ONLY

    fluid_justified = (
        qualifying_max_candidate_d_gain_wei >= min_net_gain_wei_threshold
        and qualifying_any_candidate_d_beats_c
        and qualifying_max_candidate_d_vs_c_gain_wei >= min_fluid_gain_over_c_wei
        and qualifying_max_candidate_d_gain_wei
        >= max(qualifying_max_candidate_b_gain_wei, qualifying_max_candidate_c_gain_wei)
    )
    if fluid_justified:
        if monolithic_fits_safely:
            return ARCH_VERDICT_EVALUATE_MONOLITHIC_IF_MARGIN_EXPANDED
        if companion_fits_safely:
            return ARCH_VERDICT_EVALUATE_COMPANION_TX3_FLUID_CURVE_EXECUTOR
        if (
            monolithic_curve_only_fits_safely
            and max(qualifying_max_candidate_b_gain_wei, qualifying_max_candidate_c_gain_wei)
            >= min_net_gain_wei_threshold
        ):
            return ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID
        return ARCH_VERDICT_KEEP_DUAL_DEEP_2TX_ONLY

    if (
        max(qualifying_max_candidate_b_gain_wei, qualifying_max_candidate_c_gain_wei)
        >= min_net_gain_wei_threshold
    ):
        if monolithic_curve_only_fits_safely:
            return ARCH_VERDICT_MONOLITHIC_CURVE_ONLY_WITHOUT_FLUID
        if companion_fits_safely:
            return ARCH_VERDICT_EVALUATE_COMPANION_TX3_FLUID_CURVE_EXECUTOR
    return ARCH_VERDICT_KEEP_DUAL_DEEP_2TX_ONLY


def _compute_verdict_and_summary(
    *,
    per_surge_results: Sequence[Mapping[str, Any]],
    sorted_base_fees_wei: Sequence[int],
    min_net_gain_wei_threshold: int,
    min_fluid_gain_over_c_wei: int,
    verdict_min_surge_eth_wei: int,
    verdict_reference_base_fee_wei: int,
    eip170_executor_remaining_bytes: int,
    estimated_curve_adapter_bytes: int,
    estimated_fluid_adapter_bytes: int,
    monolithic_safe_margin_floor_bytes: int,
    companion_eip170_budget_bytes: int,
    estimated_companion_bytecode_bytes: int,
    same_block_all_four: bool,
    max_block_drift: int,
    pool_disjointness_proof: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    combined_adapter_bytes = estimated_curve_adapter_bytes + estimated_fluid_adapter_bytes
    mono_post_margin = eip170_executor_remaining_bytes - combined_adapter_bytes
    mono_curve_only_post_margin = eip170_executor_remaining_bytes - estimated_curve_adapter_bytes
    mono_fits_safely = mono_post_margin >= monolithic_safe_margin_floor_bytes
    mono_curve_only_fits_safely = mono_curve_only_post_margin >= monolithic_safe_margin_floor_bytes
    comp_post_margin = companion_eip170_budget_bytes - estimated_companion_bytecode_bytes
    comp_fits_safely = comp_post_margin >= monolithic_safe_margin_floor_bytes

    qualifying_cells: list[Mapping[str, Any]] = []
    incumbent_wins = 0
    cand_b_wins = 0
    cand_c_wins = 0
    cand_d_wins = 0
    none_wins = 0
    cells_d_beats_inc = 0
    cells_d_beats_c = 0
    cells_bottleneck = 0

    max_b_gain: int | None = None
    max_c_gain: int | None = None
    max_d_gain: int | None = None
    max_d_gain_bps: int | None = None
    max_d_vs_c: int | None = None
    max_shared_slip: int | None = None
    max_recovered_slip: int | None = None
    first_surge_d_beats_c: str | None = None

    for surge_row in per_surge_results:
        dep_wei = int(surge_row["surge_deposit_eth_wei"], 10)
        for cell in surge_row["regimes"]:
            bf_wei = int(cell["base_fee_wei"], 10)
            best_strat = str(cell["best_strategy"])
            if best_strat == STRATEGY_INCUMBENT_A:
                incumbent_wins += 1
            elif best_strat == STRATEGY_CANDIDATE_B:
                cand_b_wins += 1
            elif best_strat == STRATEGY_CANDIDATE_C:
                cand_c_wins += 1
            elif best_strat == STRATEGY_CANDIDATE_D:
                cand_d_wins += 1
            else:
                none_wins += 1

            gb = int(cell["candidate_b_gain_vs_incumbent_wei"], 10)
            gc = int(cell["candidate_c_gain_vs_incumbent_wei"], 10)
            gd = int(cell["candidate_d_gain_vs_incumbent_wei"], 10)
            gd_bps = cell["candidate_d_gain_vs_incumbent_bps"]
            gd_vs_c = int(cell["candidate_d_gain_vs_candidate_c_wei"], 10)
            slip = int(cell["shared_first_hop_slippage_wei"], 10)
            recov = int(cell["shared_first_hop_slippage_recovered_wei"], 10)
            d_beats_inc = cell["candidate_d_beats_incumbent_net_of_gas"] is True
            d_beats_c = cell["candidate_d_beats_c_net_of_gas"] is True
            bneck = cell["ekubo_first_hop_bottleneck_hit"] is True

            if d_beats_inc:
                cells_d_beats_inc += 1
            if d_beats_c:
                cells_d_beats_c += 1
            if bneck:
                cells_bottleneck += 1

            max_b_gain = gb if max_b_gain is None else max(max_b_gain, gb)
            max_c_gain = gc if max_c_gain is None else max(max_c_gain, gc)
            max_d_gain = gd if max_d_gain is None else max(max_d_gain, gd)
            if type(gd_bps) is int:
                max_d_gain_bps = gd_bps if max_d_gain_bps is None else max(max_d_gain_bps, gd_bps)
            max_d_vs_c = gd_vs_c if max_d_vs_c is None else max(max_d_vs_c, gd_vs_c)
            max_shared_slip = slip if max_shared_slip is None else max(max_shared_slip, slip)
            max_recovered_slip = (
                recov if max_recovered_slip is None else max(max_recovered_slip, recov)
            )

            if bf_wei == verdict_reference_base_fee_wei:
                if first_surge_d_beats_c is None and d_beats_c:
                    first_surge_d_beats_c = str(dep_wei)
                if dep_wei >= verdict_min_surge_eth_wei:
                    qualifying_cells.append(cell)

    if qualifying_cells:
        q_max_b = max(int(c["candidate_b_gain_vs_incumbent_wei"], 10) for c in qualifying_cells)
        q_max_c = max(int(c["candidate_c_gain_vs_incumbent_wei"], 10) for c in qualifying_cells)
        q_max_d = max(int(c["candidate_d_gain_vs_incumbent_wei"], 10) for c in qualifying_cells)
        q_max_d_vs_c = max(
            int(c["candidate_d_gain_vs_candidate_c_wei"], 10) for c in qualifying_cells
        )
        q_any_d_beats_c = any(c["candidate_d_beats_c_net_of_gas"] is True for c in qualifying_cells)
        q_any_bottleneck = any(
            c["ekubo_first_hop_bottleneck_hit"] is True for c in qualifying_cells
        )
    else:
        q_max_b = 0
        q_max_c = 0
        q_max_d = 0
        q_max_d_vs_c = 0
        q_any_d_beats_c = False
        q_any_bottleneck = False

    verdict = compute_eip170_architecture_verdict(
        qualifying_cell_count=len(qualifying_cells),
        qualifying_max_candidate_b_gain_wei=q_max_b,
        qualifying_max_candidate_c_gain_wei=q_max_c,
        qualifying_max_candidate_d_gain_wei=q_max_d,
        qualifying_max_candidate_d_vs_c_gain_wei=q_max_d_vs_c,
        qualifying_any_candidate_d_beats_c=q_any_d_beats_c,
        min_net_gain_wei_threshold=min_net_gain_wei_threshold,
        min_fluid_gain_over_c_wei=min_fluid_gain_over_c_wei,
        monolithic_fits_safely=mono_fits_safely,
        monolithic_curve_only_fits_safely=mono_curve_only_fits_safely,
        companion_fits_safely=comp_fits_safely,
    )

    arch_verdict: dict[str, Any] = {
        "verdict": verdict,
        "monolithic_executor": {
            "eip170_executor_remaining_bytes": eip170_executor_remaining_bytes,
            "estimated_curve_adapter_bytes": estimated_curve_adapter_bytes,
            "estimated_fluid_adapter_bytes": estimated_fluid_adapter_bytes,
            "combined_adapter_bytes": combined_adapter_bytes,
            "monolithic_post_margin_bytes": mono_post_margin,
            "monolithic_curve_only_post_margin_bytes": mono_curve_only_post_margin,
            "safe_margin_floor_bytes": monolithic_safe_margin_floor_bytes,
            "monolithic_fits_safely": mono_fits_safely,
            "monolithic_curve_only_fits_safely": mono_curve_only_fits_safely,
        },
        "companion_tx3_executor": {
            "companion_eip170_budget_bytes": companion_eip170_budget_bytes,
            "estimated_companion_bytecode_bytes": estimated_companion_bytecode_bytes,
            "companion_post_margin_bytes": comp_post_margin,
            "safe_margin_floor_bytes": monolithic_safe_margin_floor_bytes,
            "companion_fits_safely": comp_fits_safely,
            "main_executor_untouched_margin_bytes": eip170_executor_remaining_bytes,
        },
        "min_net_gain_wei_threshold": str(min_net_gain_wei_threshold),
        "min_fluid_gain_over_c_wei": str(min_fluid_gain_over_c_wei),
        "verdict_min_surge_eth_wei": str(verdict_min_surge_eth_wei),
        "verdict_reference_base_fee_wei": str(verdict_reference_base_fee_wei),
        "qualifying_cell_count": len(qualifying_cells),
        "qualifying_max_candidate_b_gain_wei": str(q_max_b),
        "qualifying_max_candidate_c_gain_wei": str(q_max_c),
        "qualifying_max_candidate_d_gain_wei": str(q_max_d),
        "qualifying_max_candidate_d_vs_c_gain_wei": str(q_max_d_vs_c),
        "qualifying_any_candidate_d_beats_c": q_any_d_beats_c,
        "qualifying_any_ekubo_first_hop_bottleneck": q_any_bottleneck,
        "main_executor_bytecode_margin_protected": verdict
        in {
            ARCH_VERDICT_KEEP_DUAL_DEEP_2TX_ONLY,
            ARCH_VERDICT_EVALUATE_COMPANION_TX3_FLUID_CURVE_EXECUTOR,
        },
    }

    surge_count = len(per_surge_results)
    base_fee_count = len(sorted_base_fees_wei)
    summary: dict[str, Any] = {
        "surge_count": surge_count,
        "base_fee_count": base_fee_count,
        "total_cells": surge_count * base_fee_count,
        "incumbent_win_count": incumbent_wins,
        "candidate_b_win_count": cand_b_wins,
        "candidate_c_win_count": cand_c_wins,
        "candidate_d_win_count": cand_d_wins,
        "none_profitable_count": none_wins,
        "cells_candidate_d_beats_incumbent": cells_d_beats_inc,
        "cells_candidate_d_beats_candidate_c": cells_d_beats_c,
        "cells_ekubo_first_hop_bottleneck_hit": cells_bottleneck,
        "max_candidate_b_gain_vs_incumbent_wei": str(0 if max_b_gain is None else max_b_gain),
        "max_candidate_c_gain_vs_incumbent_wei": str(0 if max_c_gain is None else max_c_gain),
        "max_candidate_d_gain_vs_incumbent_wei": str(0 if max_d_gain is None else max_d_gain),
        "max_candidate_d_gain_vs_incumbent_bps": max_d_gain_bps,
        "max_candidate_d_gain_vs_candidate_c_wei": str(0 if max_d_vs_c is None else max_d_vs_c),
        "max_shared_first_hop_slippage_wei": str(0 if max_shared_slip is None else max_shared_slip),
        "max_shared_first_hop_slippage_recovered_wei": str(
            0 if max_recovered_slip is None else max_recovered_slip
        ),
        "first_surge_candidate_d_beats_c_eth_wei": first_surge_d_beats_c,
        "same_block_all_four": same_block_all_four,
        "max_block_drift": max_block_drift,
        "candidate_d_disjoint_pools_verified": bool(
            pool_disjointness_proof["candidate_d_disjoint_pools_verified"]
        ),
        "candidate_d_unique_pool_count": int(
            pool_disjointness_proof["candidate_d_unique_pool_count"]
        ),
        "candidate_d_shared_pool_count": int(
            pool_disjointness_proof["candidate_d_shared_pool_count"]
        ),
        "eip170_architecture_verdict": verdict,
    }
    return arch_verdict, summary


def seal_reth_tri_deep_fluid_disjoint_report(body: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` to a tri-deep Fluid-disjoint report body."""
    if _contains_float(body):
        raise ValueError("cannot seal report containing floats")
    clean_body = {k: v for k, v in body.items() if k != "report_sha256"}
    return {**clean_body, "report_sha256": sha256_hex(canonical_json(clean_body))}


# ---------------------------------------------------------------------------
# Main 4-strategy pure-integer evaluator entrypoint
# ---------------------------------------------------------------------------


def evaluate_reth_tri_deep_fluid_disjoint(
    *,
    cl_probe: Mapping[str, Any],
    wsteth_pools: Mapping[str, Any],
    curve_venues: Mapping[str, Any],
    fluid_probe: Mapping[str, Any],
    capture_mode: str = CAPTURE_MODE_OFFLINE,
    rpc_requests_used: int = 0,
    rpc_url_redacted: str | None = None,
    pinned_block_number: int | None = None,
    pinned_block_hash: str | None = None,
    target_curve_pool_key: str = DEFAULT_TARGET_CURVE_POOL_KEY,
    exchange_rate_wad_override: int | None = None,
    surge_deposits_eth_wei: Sequence[int] = DEFAULT_SURGE_DEPOSITS_ETH_WEI,
    base_fees_wei: Sequence[int] = DEFAULT_BASE_FEES_WEI,
    ekubo_0d_gas: int = DEFAULT_EKUBO_0D_GAS,
    wsteth_two_hop_0d_gas: int = DEFAULT_WSTETH_TWO_HOP_0D_GAS,
    curve_wsteth_tx_base_gas: int = DEFAULT_CURVE_WSTETH_TX_BASE_GAS,
    fluid_curve_tx3_base_gas: int = DEFAULT_FLUID_CURVE_TX3_BASE_GAS,
    ekubo_per_crossed_tick_gas: int = DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
    wsteth_per_crossed_tick_gas: int = DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
    min_dual_leg_reth_wei: int = DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    bribe_share_bps: int = DEFAULT_BRIBE_SHARE_BPS,
    split_grid_steps: int = DEFAULT_SPLIT_GRID_STEPS,
    min_net_profit_wei: int = DEFAULT_MIN_NET_PROFIT_WEI,
    max_safe_reserve_utilization_bps: int = DEFAULT_MAX_SAFE_RESERVE_UTILIZATION_BPS,
    max_safe_fluid_capacity_utilization_bps: int = DEFAULT_MAX_SAFE_FLUID_CAPACITY_UTILIZATION_BPS,
    min_net_gain_wei_threshold: int = DEFAULT_MIN_NET_GAIN_WEI_THRESHOLD,
    min_fluid_gain_over_c_wei: int = DEFAULT_MIN_FLUID_GAIN_OVER_C_WEI,
    verdict_min_surge_eth_wei: int = DEFAULT_VERDICT_MIN_SURGE_ETH_WEI,
    eip170_executor_remaining_bytes: int = EIP170_EXECUTOR_REMAINING_BYTES,
    estimated_curve_adapter_bytes: int = ESTIMATED_CURVE_ADAPTER_BYTES,
    estimated_fluid_adapter_bytes: int = ESTIMATED_FLUID_ADAPTER_BYTES,
    monolithic_safe_margin_floor_bytes: int = MONOLITHIC_SAFE_MARGIN_FLOOR_BYTES,
    companion_eip170_budget_bytes: int = COMPANION_EIP170_BUDGET_BYTES,
    estimated_companion_bytecode_bytes: int = ESTIMATED_COMPANION_BYTECODE_BYTES,
    verify_input_sha256: bool = True,
    cl_probe_file_sha256: str | None = None,
    wsteth_pools_file_sha256: str | None = None,
    curve_venues_file_sha256: str | None = None,
    fluid_probe_file_sha256: str | None = None,
) -> dict[str, Any]:
    """Run fail-closed pure-integer 4-strategy tri-deep Fluid-disjoint evaluation."""
    if type(verify_input_sha256) is not bool:
        raise TypeError("verify_input_sha256 must be a bool")
    if capture_mode not in CAPTURE_MODES:
        raise ValueError(f"unsupported capture_mode: {capture_mode!r}")
    checked_rpc_reqs = _strict_int(rpc_requests_used, "rpc_requests_used", low=0, high=UINT64_MAX)
    if capture_mode == CAPTURE_MODE_OFFLINE:
        if checked_rpc_reqs != 0:
            raise ValueError("offline mode requires rpc_requests_used == 0")
        if rpc_url_redacted is not None:
            raise ValueError("offline mode requires rpc_url_redacted is None")
        if pinned_block_number is not None or pinned_block_hash is not None:
            raise ValueError("offline mode requires pinned_block_number and pinned_block_hash None")
    else:
        if checked_rpc_reqs < 1:
            raise ValueError("live_same_block mode requires rpc_requests_used >= 1")
        if not _is_valid_redacted_https_url(rpc_url_redacted):
            raise ValueError("live_same_block mode requires valid redacted https rpc_url_redacted")
        _strict_int(pinned_block_number, "pinned_block_number", low=1, high=UINT64_MAX)
        if not _is_lower_hash32(pinned_block_hash):
            raise ValueError("live_same_block mode requires non-zero lowercase pinned_block_hash")

    if type(target_curve_pool_key) is not str or not target_curve_pool_key:
        raise ValueError("target_curve_pool_key must be a non-empty string")

    checked_ekubo_gas = _strict_int(ekubo_0d_gas, "ekubo_0d_gas", low=MIN_TX_GAS)
    checked_wsteth_gas = _strict_int(wsteth_two_hop_0d_gas, "wsteth_two_hop_0d_gas", low=MIN_TX_GAS)
    checked_curve_gas = _strict_int(
        curve_wsteth_tx_base_gas, "curve_wsteth_tx_base_gas", low=MIN_TX_GAS
    )
    checked_fluid_curve_gas = _strict_int(
        fluid_curve_tx3_base_gas, "fluid_curve_tx3_base_gas", low=MIN_TX_GAS
    )
    checked_ek_tick_gas = _strict_int(
        ekubo_per_crossed_tick_gas,
        "ekubo_per_crossed_tick_gas",
        low=0,
        high=MAX_PER_CROSSED_TICK_GAS,
    )
    checked_ws_tick_gas = _strict_int(
        wsteth_per_crossed_tick_gas,
        "wsteth_per_crossed_tick_gas",
        low=0,
        high=MAX_PER_CROSSED_TICK_GAS,
    )
    checked_min_dual_leg = _strict_int(
        min_dual_leg_reth_wei,
        "min_dual_leg_reth_wei",
        low=0,
        high=MAX_MIN_DUAL_LEG_RETH_WEI,
    )
    checked_bribe_bps = _strict_int(bribe_share_bps, "bribe_share_bps", low=0, high=BPS_SCALE)
    checked_grid_steps = _strict_int(
        split_grid_steps,
        "split_grid_steps",
        low=MIN_SPLIT_GRID_STEPS,
        high=MAX_SPLIT_GRID_STEPS,
    )
    checked_min_profit = _strict_int(
        min_net_profit_wei, "min_net_profit_wei", low=0, high=UINT256_MAX
    )
    checked_max_curve_util = _strict_int(
        max_safe_reserve_utilization_bps,
        "max_safe_reserve_utilization_bps",
        low=1,
        high=MAX_SAFE_RESERVE_UTILIZATION_BPS,
    )
    checked_max_fluid_util = _strict_int(
        max_safe_fluid_capacity_utilization_bps,
        "max_safe_fluid_capacity_utilization_bps",
        low=1,
        high=MAX_SAFE_RESERVE_UTILIZATION_BPS,
    )
    checked_min_gain_thresh = _strict_int(
        min_net_gain_wei_threshold,
        "min_net_gain_wei_threshold",
        low=1,
        high=UINT256_MAX,
    )
    checked_min_fluid_gain = _strict_int(
        min_fluid_gain_over_c_wei,
        "min_fluid_gain_over_c_wei",
        low=1,
        high=UINT256_MAX,
    )
    checked_verdict_min_surge = _strict_int(
        verdict_min_surge_eth_wei,
        "verdict_min_surge_eth_wei",
        low=1,
        high=UINT256_MAX,
    )
    checked_eip_rem = _strict_int(
        eip170_executor_remaining_bytes,
        "eip170_executor_remaining_bytes",
        low=0,
        high=EIP170_MAX_CONTRACT_BYTES,
    )
    checked_curve_bytes = _strict_int(
        estimated_curve_adapter_bytes,
        "estimated_curve_adapter_bytes",
        low=1,
        high=EIP170_MAX_CONTRACT_BYTES,
    )
    checked_fluid_bytes = _strict_int(
        estimated_fluid_adapter_bytes,
        "estimated_fluid_adapter_bytes",
        low=1,
        high=EIP170_MAX_CONTRACT_BYTES,
    )
    checked_safe_floor = _strict_int(
        monolithic_safe_margin_floor_bytes,
        "monolithic_safe_margin_floor_bytes",
        low=0,
        high=EIP170_MAX_CONTRACT_BYTES,
    )
    checked_comp_budget = _strict_int(
        companion_eip170_budget_bytes,
        "companion_eip170_budget_bytes",
        low=1,
        high=EIP170_MAX_CONTRACT_BYTES,
    )
    checked_comp_est = _strict_int(
        estimated_companion_bytecode_bytes,
        "estimated_companion_bytecode_bytes",
        low=1,
        high=EIP170_MAX_CONTRACT_BYTES,
    )

    if not surge_deposits_eth_wei:
        raise ValueError("surge_deposits_eth_wei must be non-empty")
    checked_surges = tuple(
        _strict_int(dep, f"surge_deposits_eth_wei[{idx}]", low=1, high=UINT256_MAX)
        for idx, dep in enumerate(surge_deposits_eth_wei)
    )
    if len(set(checked_surges)) != len(checked_surges):
        raise ValueError("surge_deposits_eth_wei must contain unique values")
    sorted_surges = tuple(sorted(checked_surges))

    if not base_fees_wei:
        raise ValueError("base_fees_wei must be non-empty")
    checked_fees = tuple(
        _strict_int(fee, f"base_fees_wei[{idx}]", low=0, high=UINT256_MAX)
        for idx, fee in enumerate(base_fees_wei)
    )
    if len(set(checked_fees)) != len(checked_fees):
        raise ValueError("base_fees_wei must contain unique values")
    sorted_fees = tuple(sorted(checked_fees))

    for file_sha_val, label in (
        (cl_probe_file_sha256, "cl_probe_file_sha256"),
        (wsteth_pools_file_sha256, "wsteth_pools_file_sha256"),
        (curve_venues_file_sha256, "curve_venues_file_sha256"),
        (fluid_probe_file_sha256, "fluid_probe_file_sha256"),
    ):
        if file_sha_val is not None:
            _require_sha256(file_sha_val, label)

    # 1. Fail-closed verification of ALL FOUR pinned inputs.
    book = parse_probe_orderbook(cl_probe, verify_report_sha256=verify_input_sha256)
    effective_rate = (
        book.exchange_rate_wad
        if exchange_rate_wad_override is None
        else _strict_int(
            exchange_rate_wad_override,
            "exchange_rate_wad_override",
            low=1,
            high=UINT256_MAX,
        )
    )
    ws_verified = _extract_verified_wsteth_pools(
        wsteth_pools, verify_report_sha256=verify_input_sha256
    )
    curve_ladder, curve_meta = _extract_curve_ladder_oracle(
        curve_venues,
        target_curve_pool_key=target_curve_pool_key,
        max_safe_reserve_utilization_bps=checked_max_curve_util,
    )
    fluid_ladder, fluid_meta = _extract_fluid_ladder_oracle(
        fluid_probe,
        max_safe_capacity_utilization_bps=checked_max_fluid_util,
    )

    # 2. Cross-input block-hash coherence & explicit 4-way drift accounting.
    cl_block = book.block_number
    ws_block = ws_verified.block_number
    cv_block = int(curve_meta["block_number"])
    fl_block = int(fluid_meta["block_number"])
    cl_hash = book.block_hash
    ws_hash = ws_verified.block_hash
    cv_hash = str(curve_meta["block_hash"])
    fl_hash = str(fluid_meta["block_hash"])

    block_tuples = (
        ("cl_probe", cl_block, cl_hash),
        ("wsteth_pools", ws_block, ws_hash),
        ("curve_venues", cv_block, cv_hash),
        ("fluid_probe", fl_block, fl_hash),
    )
    for i in range(len(block_tuples)):
        for j in range(i + 1, len(block_tuples)):
            name_a, num_a, hash_a = block_tuples[i]
            name_b, num_b, hash_b = block_tuples[j]
            if num_a == num_b and hash_a != hash_b:
                raise ValueError(
                    f"conflicting block_hash at identical block_number {num_a} "
                    f"between {name_a} and {name_b}"
                )

    all_blocks = (cl_block, ws_block, cv_block, fl_block)
    all_hashes = (cl_hash, ws_hash, cv_hash, fl_hash)
    max_block_drift = max(all_blocks) - min(all_blocks)
    same_block_all_four = len(set(all_blocks)) == 1 and len(set(all_hashes)) == 1

    if capture_mode == CAPTURE_MODE_LIVE_SAME_BLOCK:
        if not same_block_all_four or max_block_drift != 0:
            raise ValueError(
                f"live_same_block mode requires same_block_all_four == True and "
                f"max_block_drift == 0 (got blocks={all_blocks})"
            )
        if cl_block != pinned_block_number or cl_hash != pinned_block_hash:
            raise ValueError(
                f"live_same_block inputs ({cl_block}, {cl_hash}) != pinned "
                f"({pinned_block_number}, {pinned_block_hash})"
            )

    drift_ws_vs_cl = ws_block - cl_block
    drift_cv_vs_cl = cv_block - cl_block
    drift_fl_vs_cl = fl_block - cl_block
    drift_cv_vs_ws = cv_block - ws_block
    drift_fl_vs_ws = fl_block - ws_block
    drift_fl_vs_cv = fl_block - cv_block
    exchange_rate_drift_wei = int(curve_meta["reth_exchange_rate_wad"]) - book.exchange_rate_wad

    # 3. Build memoized pure-integer oracles & 5-pool disjointness proof.
    ekubo_direct = _EkuboDirectOracle(book, exchange_rate_wad=effective_rate)
    ekubo_first_hop = _EkuboWstethFirstHopOracle(
        ws_verified.ekubo_pool,
        ws_verified.ekubo_ticks,
        max_ticks=ws_verified.max_ticks_per_pool,
    )
    v4_second_leg = _UniV4SecondLegOracle(
        ws_verified.v4_pools,
        ws_verified.v4_ticks_by_pool,
        max_ticks=ws_verified.max_ticks_per_pool,
    )
    curve_two_hop = _CurveTwoHopOracle(ekubo_first_hop, curve_ladder)
    fluid_curve_two_hop = _FluidCurveTwoHopOracle(fluid_ladder, curve_ladder)

    v4_pool_ids = [str(p["pool_id"]) for p in ws_verified.v4_pools]
    pool_disjointness_proof = build_candidate_d_pool_disjointness_proof(
        ekubo_direct_pool_id=ekubo_direct.pool_id,
        ekubo_eth_wsteth_pool_id=EKUBO_ETH_WSTETH_POOL_ID,
        univ4_wsteth_reth_pool_ids=v4_pool_ids,
        fluid_pool_key=fluid_ladder.pool_key,
        fluid_pool_address=fluid_ladder.pool_address,
        target_curve_pool_key=curve_ladder.pool_key,
        target_curve_pool_address=curve_ladder.pool_address,
    )
    if pool_disjointness_proof["candidate_d_disjoint_pools_verified"] is not True:
        raise ValueError("Candidate D 5-pool disjointness invariant failed")

    max_burnables: list[int] = []
    for dep in sorted_surges:
        max_b = (dep * WAD) // effective_rate
        if max_b <= 0:
            raise ValueError(
                f"surge deposit {dep} yields 0 max_burnable_reth_wei at rate {effective_rate}"
            )
        max_burnables.append(max_b)

    max_global_burnable = max(max_burnables)
    ekubo_max_fillable = ekubo_direct.max_fillable_up_to(max_global_burnable)
    v4_max_fillable = v4_second_leg.max_fillable_up_to(max_global_burnable)
    wsteth_two_hop_max_fillable = ws_verified.oracle.max_fillable_up_to(max_global_burnable)
    curve_two_hop_max_fillable = curve_two_hop.max_fillable_up_to(max_global_burnable)
    fluid_curve_max_fillable = fluid_curve_two_hop.max_fillable_up_to(max_global_burnable)

    max_v4_w = 0
    if v4_max_fillable > 0:
        v4_top = v4_second_leg.quote_exact_out(v4_max_fillable)
        if v4_top is not None:
            max_v4_w = v4_top.wsteth_in_wei
    probe_wsteth_cap = max(
        1,
        max_v4_w + curve_ladder.max_safe_wsteth_in_wei,
        max_global_burnable,
    )
    ek_first_hop_max_wsteth, ek_first_hop_hit_tick_cap = ekubo_first_hop.max_fillable_up_to(
        probe_wsteth_cap
    )

    incumbent_base_gas = checked_ekubo_gas + checked_wsteth_gas
    candidate_b_base_gas = checked_ekubo_gas + checked_curve_gas
    candidate_c_base_gas = checked_ekubo_gas + checked_wsteth_gas + checked_curve_gas
    candidate_d_base_gas = checked_ekubo_gas + checked_wsteth_gas + checked_fluid_curve_gas
    dynamic_tick_gas = checked_ek_tick_gas > 0 or checked_ws_tick_gas > 0

    # 4. Evaluate all 4 strategies across every (surge, base_fee) cell.
    per_surge_results: list[dict[str, Any]] = []
    for idx, (dep_wei, max_burn) in enumerate(zip(sorted_surges, max_burnables, strict=True), 1):
        static_solution: (
            tuple[_TriAllocation, _TriAllocation, _TriAllocation, _TriAllocation, bool] | None
        ) = None
        if not dynamic_tick_gas:
            alloc_a, ek_single_reth = _solve_incumbent_a_dual_2tx(
                ekubo_direct=ekubo_direct,
                wsteth_deep=ws_verified.oracle,
                ekubo_first_hop=ekubo_first_hop,
                v4_second_leg=v4_second_leg,
                max_burnable_reth_wei=max_burn,
                ekubo_max_fillable_wei=ekubo_max_fillable,
                wsteth_max_fillable_wei=wsteth_two_hop_max_fillable,
                exchange_rate_wad=effective_rate,
                grid_steps=checked_grid_steps,
                ekubo_per_crossed_tick_gas=0,
                wsteth_per_crossed_tick_gas=0,
                base_fee_wei=0,
                min_dual_leg_reth_wei=checked_min_dual_leg,
            )
            alloc_b = _solve_candidate_b_ekubo_curve_2tx(
                ekubo_direct=ekubo_direct,
                curve_two_hop=curve_two_hop,
                curve_ladder=curve_ladder,
                max_burnable_reth_wei=max_burn,
                ekubo_max_fillable_wei=ekubo_max_fillable,
                curve_two_hop_max_fillable_wei=curve_two_hop_max_fillable,
                ekubo_single_opt_reth=ek_single_reth,
                exchange_rate_wad=effective_rate,
                grid_steps=checked_grid_steps,
                ekubo_per_crossed_tick_gas=0,
                wsteth_per_crossed_tick_gas=0,
                base_fee_wei=0,
                min_dual_leg_reth_wei=checked_min_dual_leg,
            )
            alloc_c, c_bottleneck = _solve_candidate_c_tri_deep_3tx(
                ekubo_direct=ekubo_direct,
                ekubo_first_hop=ekubo_first_hop,
                v4_second_leg=v4_second_leg,
                curve_ladder=curve_ladder,
                max_burnable_reth_wei=max_burn,
                ekubo_max_fillable_wei=ekubo_max_fillable,
                v4_max_fillable_wei=v4_max_fillable,
                ekubo_eth_wsteth_max_fillable_wsteth_wei=ek_first_hop_max_wsteth,
                ekubo_eth_wsteth_hit_tick_cap=ek_first_hop_hit_tick_cap,
                incumbent_a=alloc_a,
                candidate_b=alloc_b,
                ekubo_single_opt_reth=ek_single_reth,
                exchange_rate_wad=effective_rate,
                grid_steps=checked_grid_steps,
                ekubo_per_crossed_tick_gas=0,
                wsteth_per_crossed_tick_gas=0,
                base_fee_wei=0,
                min_dual_leg_reth_wei=checked_min_dual_leg,
            )
            alloc_d = _solve_candidate_d_fluid_disjoint_3tx(
                ekubo_direct=ekubo_direct,
                ekubo_first_hop=ekubo_first_hop,
                v4_second_leg=v4_second_leg,
                fluid_ladder=fluid_ladder,
                curve_ladder=curve_ladder,
                fluid_curve_two_hop=fluid_curve_two_hop,
                max_burnable_reth_wei=max_burn,
                ekubo_max_fillable_wei=ekubo_max_fillable,
                wsteth_two_hop_max_fillable_wei=wsteth_two_hop_max_fillable,
                fluid_curve_max_fillable_wei=fluid_curve_max_fillable,
                incumbent_a=alloc_a,
                candidate_b=alloc_b,
                candidate_c=alloc_c,
                ekubo_single_opt_reth=ek_single_reth,
                exchange_rate_wad=effective_rate,
                grid_steps=checked_grid_steps,
                ekubo_per_crossed_tick_gas=0,
                wsteth_per_crossed_tick_gas=0,
                base_fee_wei=0,
                min_dual_leg_reth_wei=checked_min_dual_leg,
            )
            static_solution = (alloc_a, alloc_b, alloc_c, alloc_d, c_bottleneck)

        regimes: list[dict[str, Any]] = []
        for fee in sorted_fees:
            if static_solution is not None:
                cur_a, cur_b, cur_c, cur_d, cur_bottleneck = static_solution
            else:
                cur_a, ek_single_reth = _solve_incumbent_a_dual_2tx(
                    ekubo_direct=ekubo_direct,
                    wsteth_deep=ws_verified.oracle,
                    ekubo_first_hop=ekubo_first_hop,
                    v4_second_leg=v4_second_leg,
                    max_burnable_reth_wei=max_burn,
                    ekubo_max_fillable_wei=ekubo_max_fillable,
                    wsteth_max_fillable_wei=wsteth_two_hop_max_fillable,
                    exchange_rate_wad=effective_rate,
                    grid_steps=checked_grid_steps,
                    ekubo_per_crossed_tick_gas=checked_ek_tick_gas,
                    wsteth_per_crossed_tick_gas=checked_ws_tick_gas,
                    base_fee_wei=fee,
                    min_dual_leg_reth_wei=checked_min_dual_leg,
                )
                cur_b = _solve_candidate_b_ekubo_curve_2tx(
                    ekubo_direct=ekubo_direct,
                    curve_two_hop=curve_two_hop,
                    curve_ladder=curve_ladder,
                    max_burnable_reth_wei=max_burn,
                    ekubo_max_fillable_wei=ekubo_max_fillable,
                    curve_two_hop_max_fillable_wei=curve_two_hop_max_fillable,
                    ekubo_single_opt_reth=ek_single_reth,
                    exchange_rate_wad=effective_rate,
                    grid_steps=checked_grid_steps,
                    ekubo_per_crossed_tick_gas=checked_ek_tick_gas,
                    wsteth_per_crossed_tick_gas=checked_ws_tick_gas,
                    base_fee_wei=fee,
                    min_dual_leg_reth_wei=checked_min_dual_leg,
                )
                cur_c, cur_bottleneck = _solve_candidate_c_tri_deep_3tx(
                    ekubo_direct=ekubo_direct,
                    ekubo_first_hop=ekubo_first_hop,
                    v4_second_leg=v4_second_leg,
                    curve_ladder=curve_ladder,
                    max_burnable_reth_wei=max_burn,
                    ekubo_max_fillable_wei=ekubo_max_fillable,
                    v4_max_fillable_wei=v4_max_fillable,
                    ekubo_eth_wsteth_max_fillable_wsteth_wei=ek_first_hop_max_wsteth,
                    ekubo_eth_wsteth_hit_tick_cap=ek_first_hop_hit_tick_cap,
                    incumbent_a=cur_a,
                    candidate_b=cur_b,
                    ekubo_single_opt_reth=ek_single_reth,
                    exchange_rate_wad=effective_rate,
                    grid_steps=checked_grid_steps,
                    ekubo_per_crossed_tick_gas=checked_ek_tick_gas,
                    wsteth_per_crossed_tick_gas=checked_ws_tick_gas,
                    base_fee_wei=fee,
                    min_dual_leg_reth_wei=checked_min_dual_leg,
                )
                cur_d = _solve_candidate_d_fluid_disjoint_3tx(
                    ekubo_direct=ekubo_direct,
                    ekubo_first_hop=ekubo_first_hop,
                    v4_second_leg=v4_second_leg,
                    fluid_ladder=fluid_ladder,
                    curve_ladder=curve_ladder,
                    fluid_curve_two_hop=fluid_curve_two_hop,
                    max_burnable_reth_wei=max_burn,
                    ekubo_max_fillable_wei=ekubo_max_fillable,
                    wsteth_two_hop_max_fillable_wei=wsteth_two_hop_max_fillable,
                    fluid_curve_max_fillable_wei=fluid_curve_max_fillable,
                    incumbent_a=cur_a,
                    candidate_b=cur_b,
                    candidate_c=cur_c,
                    ekubo_single_opt_reth=ek_single_reth,
                    exchange_rate_wad=effective_rate,
                    grid_steps=checked_grid_steps,
                    ekubo_per_crossed_tick_gas=checked_ek_tick_gas,
                    wsteth_per_crossed_tick_gas=checked_ws_tick_gas,
                    base_fee_wei=fee,
                    min_dual_leg_reth_wei=checked_min_dual_leg,
                )

            entry_a = _build_strategy_entry(
                strategy=STRATEGY_INCUMBENT_A,
                alloc=cur_a,
                max_burnable_reth_wei=max_burn,
                base_gas=incumbent_base_gas,
                ekubo_per_crossed_tick_gas=checked_ek_tick_gas,
                wsteth_per_crossed_tick_gas=checked_ws_tick_gas,
                base_fee_wei=fee,
                bribe_share_bps=checked_bribe_bps,
                min_net_profit_wei=checked_min_profit,
            )
            entry_b = _build_strategy_entry(
                strategy=STRATEGY_CANDIDATE_B,
                alloc=cur_b,
                max_burnable_reth_wei=max_burn,
                base_gas=candidate_b_base_gas,
                ekubo_per_crossed_tick_gas=checked_ek_tick_gas,
                wsteth_per_crossed_tick_gas=checked_ws_tick_gas,
                base_fee_wei=fee,
                bribe_share_bps=checked_bribe_bps,
                min_net_profit_wei=checked_min_profit,
            )
            entry_c = _build_strategy_entry(
                strategy=STRATEGY_CANDIDATE_C,
                alloc=cur_c,
                max_burnable_reth_wei=max_burn,
                base_gas=candidate_c_base_gas,
                ekubo_per_crossed_tick_gas=checked_ek_tick_gas,
                wsteth_per_crossed_tick_gas=checked_ws_tick_gas,
                base_fee_wei=fee,
                bribe_share_bps=checked_bribe_bps,
                min_net_profit_wei=checked_min_profit,
            )
            entry_d = _build_strategy_entry(
                strategy=STRATEGY_CANDIDATE_D,
                alloc=cur_d,
                max_burnable_reth_wei=max_burn,
                base_gas=candidate_d_base_gas,
                ekubo_per_crossed_tick_gas=checked_ek_tick_gas,
                wsteth_per_crossed_tick_gas=checked_ws_tick_gas,
                base_fee_wei=fee,
                bribe_share_bps=checked_bribe_bps,
                min_net_profit_wei=checked_min_profit,
            )
            strats: dict[str, dict[str, Any]] = {
                STRATEGY_INCUMBENT_A: entry_a,
                STRATEGY_CANDIDATE_B: entry_b,
                STRATEGY_CANDIDATE_C: entry_c,
                STRATEGY_CANDIDATE_D: entry_d,
            }

            best_strat, best_net = _select_best_strategy(strats)
            act_a = _actionable_net(entry_a)
            act_b = _actionable_net(entry_b)
            act_c = _actionable_net(entry_c)
            act_d = _actionable_net(entry_d)
            gain_b = act_b - act_a
            gain_c = act_c - act_a
            gain_d = act_d - act_a
            gain_d_bps: int | None = (gain_d * BPS_SCALE) // act_a if act_a > 0 else None
            gain_d_vs_c = act_d - act_c
            gain_d_vs_c_bps: int | None = (gain_d_vs_c * BPS_SCALE) // act_c if act_c > 0 else None
            d_beats_inc = (entry_d["profitable"] is True) and (act_d > act_a)
            d_beats_c = (entry_d["profitable"] is True) and (act_d > act_c)

            regimes.append(
                {
                    "base_fee_wei": str(fee),
                    "strategies": strats,
                    "best_strategy": best_strat,
                    "best_strategy_net_profit_wei": str(best_net),
                    "incumbent_net_profit_wei": str(act_a),
                    "candidate_b_net_profit_wei": str(act_b),
                    "candidate_c_net_profit_wei": str(act_c),
                    "candidate_d_net_profit_wei": str(act_d),
                    "candidate_b_gain_vs_incumbent_wei": str(gain_b),
                    "candidate_c_gain_vs_incumbent_wei": str(gain_c),
                    "candidate_d_gain_vs_incumbent_wei": str(gain_d),
                    "candidate_d_gain_vs_incumbent_bps": gain_d_bps,
                    "candidate_d_gain_vs_candidate_c_wei": str(gain_d_vs_c),
                    "candidate_d_gain_vs_candidate_c_bps": gain_d_vs_c_bps,
                    "shared_first_hop_slippage_wei": entry_c[
                        "shared_first_hop_marginal_slippage_wei"
                    ],
                    "shared_first_hop_slippage_recovered_wei": str(gain_d_vs_c),
                    "candidate_d_beats_incumbent_net_of_gas": d_beats_inc,
                    "candidate_d_beats_c_net_of_gas": d_beats_c,
                    "ekubo_first_hop_bottleneck_hit": cur_bottleneck,
                }
            )

        per_surge_results.append(
            {
                "surge_id": f"surge_{idx:02d}",
                "surge_deposit_eth_wei": str(dep_wei),
                "max_burnable_reth_wei": str(max_burn),
                "regimes": regimes,
            }
        )

    verdict_ref_bf = _select_verdict_reference_base_fee_wei(sorted_fees)
    arch_verdict, summary = _compute_verdict_and_summary(
        per_surge_results=per_surge_results,
        sorted_base_fees_wei=sorted_fees,
        min_net_gain_wei_threshold=checked_min_gain_thresh,
        min_fluid_gain_over_c_wei=checked_min_fluid_gain,
        verdict_min_surge_eth_wei=checked_verdict_min_surge,
        verdict_reference_base_fee_wei=verdict_ref_bf,
        eip170_executor_remaining_bytes=checked_eip_rem,
        estimated_curve_adapter_bytes=checked_curve_bytes,
        estimated_fluid_adapter_bytes=checked_fluid_bytes,
        monolithic_safe_margin_floor_bytes=checked_safe_floor,
        companion_eip170_budget_bytes=checked_comp_budget,
        estimated_companion_bytecode_bytes=checked_comp_est,
        same_block_all_four=same_block_all_four,
        max_block_drift=max_block_drift,
        pool_disjointness_proof=pool_disjointness_proof,
    )

    eval_binding_sha = compute_disjoint_eval_binding_sha256(
        capture_mode=capture_mode,
        chain_id=MAINNET_CHAIN_ID,
        cl_probe_report_sha256=book.report_sha256,
        wsteth_pools_report_sha256=ws_verified.report_sha256,
        curve_venues_report_sha256=str(curve_meta["report_sha256"]),
        fluid_probe_report_sha256=str(fluid_meta["report_sha256"]),
        cl_probe_block_number=cl_block,
        wsteth_pools_block_number=ws_block,
        curve_venues_block_number=cv_block,
        fluid_probe_block_number=fl_block,
        cl_probe_block_hash=cl_hash,
        wsteth_pools_block_hash=ws_hash,
        curve_venues_block_hash=cv_hash,
        fluid_probe_block_hash=fl_hash,
        target_curve_pool_key=curve_ladder.pool_key,
        fluid_pool_address=fluid_ladder.pool_address,
        effective_exchange_rate_wad=effective_rate,
    )

    body: dict[str, Any] = {
        "schema": TRI_DEEP_FLUID_DISJOINT_SCHEMA,
        "disclaimer": DISCLAIMER,
        "provenance": {
            "capture_mode": capture_mode,
            "chain_id": MAINNET_CHAIN_ID,
            "rpc_requests_used": checked_rpc_reqs,
            "rpc_url_redacted": rpc_url_redacted,
            "pinned_block_number": pinned_block_number,
            "pinned_block_hash": pinned_block_hash,
            "cl_probe_schema": CL_PROBE_SCHEMA,
            "cl_probe_block_number": cl_block,
            "cl_probe_block_hash": cl_hash,
            "cl_probe_report_sha256": book.report_sha256,
            "cl_probe_file_sha256": cl_probe_file_sha256,
            "cl_probe_exchange_rate_wad": str(book.exchange_rate_wad),
            "wsteth_pools_schema": WSTETH_POOLS_SNAPSHOT_SCHEMA,
            "wsteth_pools_block_number": ws_block,
            "wsteth_pools_block_hash": ws_hash,
            "wsteth_pools_report_sha256": ws_verified.report_sha256,
            "wsteth_pools_file_sha256": wsteth_pools_file_sha256,
            "curve_venues_schema": CURVE_VENUES_PROBE_SCHEMA,
            "curve_venues_block_number": cv_block,
            "curve_venues_block_hash": cv_hash,
            "curve_venues_report_sha256": str(curve_meta["report_sha256"]),
            "curve_venues_file_sha256": curve_venues_file_sha256,
            "curve_venues_probe_binding_sha256": str(curve_meta["probe_binding_sha256"]),
            "curve_venues_reth_exchange_rate_wad": str(curve_meta["reth_exchange_rate_wad"]),
            "curve_venues_steth_per_token_wad": (
                None
                if curve_meta["steth_per_token_wad"] is None
                else str(curve_meta["steth_per_token_wad"])
            ),
            "curve_venues_adapter_verdict": str(curve_meta["adapter_verdict"]),
            "fluid_probe_schema": FLUID_WSTETH_PROBE_SCHEMA,
            "fluid_probe_block_number": fl_block,
            "fluid_probe_block_hash": fl_hash,
            "fluid_probe_report_sha256": str(fluid_meta["report_sha256"]),
            "fluid_probe_file_sha256": fluid_probe_file_sha256,
            "fluid_probe_binding_sha256": str(fluid_meta["probe_binding_sha256"]),
            "fluid_probe_steth_per_token_wad": str(fluid_meta["steth_per_token_wad"]),
            "fluid_probe_adapter_verdict": str(fluid_meta["adapter_verdict"]),
            "fluid_pool_key": fluid_ladder.pool_key,
            "fluid_pool_address": fluid_ladder.pool_address,
            "effective_exchange_rate_wad": str(effective_rate),
            "exchange_rate_overridden": exchange_rate_wad_override is not None,
            "exchange_rate_drift_curve_vs_cl_wei": str(exchange_rate_drift_wei),
            "same_block_all_four": same_block_all_four,
            "max_block_drift": max_block_drift,
            "block_drift_wsteth_vs_cl": drift_ws_vs_cl,
            "block_drift_curve_vs_cl": drift_cv_vs_cl,
            "block_drift_fluid_vs_cl": drift_fl_vs_cl,
            "block_drift_curve_vs_wsteth": drift_cv_vs_ws,
            "block_drift_fluid_vs_wsteth": drift_fl_vs_ws,
            "block_drift_fluid_vs_curve": drift_fl_vs_cv,
            "cross_block_caveat_required": not same_block_all_four,
            "ekubo_direct_venue": EKUBO_ETH_RETH_VENUE,
            "ekubo_direct_pool_id": ekubo_direct.pool_id,
            "ekubo_direct_ticks_available": ekubo_direct.ticks_available,
            "ekubo_eth_wsteth_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
            "ekubo_eth_wsteth_ticks_available": len(ws_verified.ekubo_ticks),
            "univ4_wsteth_reth_pool_ids": v4_pool_ids,
            "target_curve_pool_key": curve_ladder.pool_key,
            "target_curve_pool_address": curve_ladder.pool_address,
            "target_curve_pool_type": curve_ladder.pool_type,
            "target_curve_pool_get_dy_abi": curve_ladder.get_dy_abi,
            "eval_binding_sha256": eval_binding_sha,
        },
        "parameters": {
            "surge_deposits_eth_wei": [str(d) for d in sorted_surges],
            "base_fees_wei": [str(f) for f in sorted_fees],
            "ekubo_0d_gas": checked_ekubo_gas,
            "wsteth_two_hop_0d_gas": checked_wsteth_gas,
            "curve_wsteth_tx_base_gas": checked_curve_gas,
            "fluid_curve_tx3_base_gas": checked_fluid_curve_gas,
            "incumbent_2tx_base_gas": incumbent_base_gas,
            "candidate_b_2tx_base_gas": candidate_b_base_gas,
            "candidate_c_3tx_base_gas": candidate_c_base_gas,
            "candidate_d_3tx_base_gas": candidate_d_base_gas,
            "ekubo_per_crossed_tick_gas": checked_ek_tick_gas,
            "wsteth_per_crossed_tick_gas": checked_ws_tick_gas,
            "min_dual_leg_reth_wei": str(checked_min_dual_leg),
            "bribe_share_bps": checked_bribe_bps,
            "split_grid_steps": checked_grid_steps,
            "min_net_profit_wei": str(checked_min_profit),
            "max_safe_reserve_utilization_bps": curve_ladder.max_safe_reserve_utilization_bps,
            "max_safe_fluid_capacity_utilization_bps": (
                fluid_ladder.max_safe_capacity_utilization_bps
            ),
            "min_net_gain_wei_threshold": str(checked_min_gain_thresh),
            "min_fluid_gain_over_c_wei": str(checked_min_fluid_gain),
            "verdict_min_surge_eth_wei": str(checked_verdict_min_surge),
            "verdict_reference_base_fee_wei": str(verdict_ref_bf),
            "eip170_executor_remaining_bytes": checked_eip_rem,
            "estimated_curve_adapter_bytes": checked_curve_bytes,
            "estimated_fluid_adapter_bytes": checked_fluid_bytes,
            "monolithic_safe_margin_floor_bytes": checked_safe_floor,
            "companion_eip170_budget_bytes": checked_comp_budget,
            "estimated_companion_bytecode_bytes": checked_comp_est,
        },
        "curve_ladder_model": curve_ladder.to_model_dict(),
        "fluid_ladder_model": fluid_ladder.to_model_dict(),
        "pool_disjointness_proof": pool_disjointness_proof,
        "capacity_diagnostics": {
            "max_surge_deposit_eth_wei": str(sorted_surges[-1]),
            "max_surge_burnable_reth_wei": str(max_global_burnable),
            "ekubo_direct_max_fillable_reth_wei": str(ekubo_max_fillable),
            "univ4_wsteth_reth_max_fillable_reth_wei": str(v4_max_fillable),
            "wsteth_two_hop_max_fillable_reth_wei": str(wsteth_two_hop_max_fillable),
            "curve_safe_max_reth_wei": str(curve_ladder.max_safe_reth_out_wei),
            "curve_two_hop_max_fillable_reth_wei": str(curve_two_hop_max_fillable),
            "fluid_safe_max_wsteth_wei": str(fluid_ladder.max_safe_wsteth_out_wei),
            "fluid_safe_max_eth_wei": str(fluid_ladder.max_safe_eth_in_wei),
            "fluid_curve_two_hop_max_fillable_reth_wei": str(fluid_curve_max_fillable),
            "ekubo_eth_wsteth_max_fillable_wsteth_wei": str(ek_first_hop_max_wsteth),
            "ekubo_eth_wsteth_hit_tick_cap": ek_first_hop_hit_tick_cap,
        },
        "per_surge_results": per_surge_results,
        "eip170_architecture_verdict": arch_verdict,
        "summary": summary,
        **_locked_non_authority_fields(),
    }
    return seal_reth_tri_deep_fluid_disjoint_report(body)


# ---------------------------------------------------------------------------
# Fail-closed verifier (0-wei algebraic, 5-pool disjointness & provenance checks)
# ---------------------------------------------------------------------------


def _verify_provenance_section(prov: object) -> dict[str, Any] | None:
    if not isinstance(prov, Mapping) or set(prov) != _PROVENANCE_KEYS:
        return None
    capture_mode = prov["capture_mode"]
    if (
        capture_mode not in CAPTURE_MODES
        or not _is_pos_int(prov["chain_id"])
        or prov["chain_id"] != MAINNET_CHAIN_ID
        or not _is_nonneg_int(prov["rpc_requests_used"])
        or prov["cl_probe_schema"] != CL_PROBE_SCHEMA
        or prov["wsteth_pools_schema"] != WSTETH_POOLS_SNAPSHOT_SCHEMA
        or prov["curve_venues_schema"] != CURVE_VENUES_PROBE_SCHEMA
        or prov["fluid_probe_schema"] != FLUID_WSTETH_PROBE_SCHEMA
    ):
        return None

    for blk_key in (
        "cl_probe_block_number",
        "wsteth_pools_block_number",
        "curve_venues_block_number",
        "fluid_probe_block_number",
    ):
        val = prov[blk_key]
        if not _is_pos_int(val) or val > UINT64_MAX:
            return None

    for hash_key in (
        "cl_probe_block_hash",
        "wsteth_pools_block_hash",
        "curve_venues_block_hash",
        "fluid_probe_block_hash",
        "ekubo_direct_pool_id",
        "ekubo_eth_wsteth_pool_id",
    ):
        if not _is_lower_hash32(prov[hash_key]):
            return None

    for sha_key in (
        "cl_probe_report_sha256",
        "wsteth_pools_report_sha256",
        "curve_venues_report_sha256",
        "curve_venues_probe_binding_sha256",
        "fluid_probe_report_sha256",
        "fluid_probe_binding_sha256",
        "eval_binding_sha256",
    ):
        if not _is_sha256(prov[sha_key]):
            return None

    for opt_sha_key in (
        "cl_probe_file_sha256",
        "wsteth_pools_file_sha256",
        "curve_venues_file_sha256",
        "fluid_probe_file_sha256",
    ):
        if not _is_opt_sha256(prov[opt_sha_key]):
            return None

    for rate_key in (
        "cl_probe_exchange_rate_wad",
        "curve_venues_reth_exchange_rate_wad",
        "fluid_probe_steth_per_token_wad",
        "effective_exchange_rate_wad",
    ):
        if not _is_pos_dec_str(prov[rate_key]):
            return None

    if prov["curve_venues_steth_per_token_wad"] is not None and not _is_pos_dec_str(
        prov["curve_venues_steth_per_token_wad"]
    ):
        return None
    if not _is_signed_dec_str(prov["exchange_rate_drift_curve_vs_cl_wei"]):
        return None

    cl_rate = int(prov["cl_probe_exchange_rate_wad"], 10)
    cv_rate = int(prov["curve_venues_reth_exchange_rate_wad"], 10)
    eff_rate = int(prov["effective_exchange_rate_wad"], 10)
    if cl_rate > UINT256_MAX or cv_rate > UINT256_MAX or eff_rate > UINT256_MAX:
        return None
    if int(prov["exchange_rate_drift_curve_vs_cl_wei"], 10) != cv_rate - cl_rate:
        return None
    if type(prov["exchange_rate_overridden"]) is not bool:
        return None
    if prov["exchange_rate_overridden"] is False and eff_rate != cl_rate:
        return None

    cl_blk = int(prov["cl_probe_block_number"])
    ws_blk = int(prov["wsteth_pools_block_number"])
    cv_blk = int(prov["curve_venues_block_number"])
    fl_blk = int(prov["fluid_probe_block_number"])
    cl_h = str(prov["cl_probe_block_hash"])
    ws_h = str(prov["wsteth_pools_block_hash"])
    cv_h = str(prov["curve_venues_block_hash"])
    fl_h = str(prov["fluid_probe_block_hash"])

    pairs = ((cl_blk, cl_h), (ws_blk, ws_h), (cv_blk, cv_h), (fl_blk, fl_h))
    for i in range(4):
        for j in range(i + 1, 4):
            if pairs[i][0] == pairs[j][0] and pairs[i][1] != pairs[j][1]:
                return None

    exp_same_four = (
        len({cl_blk, ws_blk, cv_blk, fl_blk}) == 1 and len({cl_h, ws_h, cv_h, fl_h}) == 1
    )
    exp_max_drift = max(cl_blk, ws_blk, cv_blk, fl_blk) - min(cl_blk, ws_blk, cv_blk, fl_blk)
    if (
        type(prov["same_block_all_four"]) is not bool
        or prov["same_block_all_four"] is not exp_same_four
        or not _is_nonneg_int(prov["max_block_drift"])
        or prov["max_block_drift"] != exp_max_drift
        or not _is_int(prov["block_drift_wsteth_vs_cl"])
        or prov["block_drift_wsteth_vs_cl"] != ws_blk - cl_blk
        or not _is_int(prov["block_drift_curve_vs_cl"])
        or prov["block_drift_curve_vs_cl"] != cv_blk - cl_blk
        or not _is_int(prov["block_drift_fluid_vs_cl"])
        or prov["block_drift_fluid_vs_cl"] != fl_blk - cl_blk
        or not _is_int(prov["block_drift_curve_vs_wsteth"])
        or prov["block_drift_curve_vs_wsteth"] != cv_blk - ws_blk
        or not _is_int(prov["block_drift_fluid_vs_wsteth"])
        or prov["block_drift_fluid_vs_wsteth"] != fl_blk - ws_blk
        or not _is_int(prov["block_drift_fluid_vs_curve"])
        or prov["block_drift_fluid_vs_curve"] != fl_blk - cv_blk
        or type(prov["cross_block_caveat_required"]) is not bool
        or prov["cross_block_caveat_required"] is not (not exp_same_four)
    ):
        return None

    if capture_mode == CAPTURE_MODE_OFFLINE:
        if (
            prov["rpc_requests_used"] != 0
            or prov["rpc_url_redacted"] is not None
            or prov["pinned_block_number"] is not None
            or prov["pinned_block_hash"] is not None
        ):
            return None
    else:
        if (
            prov["rpc_requests_used"] < 1
            or not _is_valid_redacted_https_url(prov["rpc_url_redacted"])
            or not exp_same_four
            or exp_max_drift != 0
            or prov["pinned_block_number"] != cl_blk
            or prov["pinned_block_hash"] != cl_h
        ):
            return None

    v4_ids = prov["univ4_wsteth_reth_pool_ids"]
    if (
        not isinstance(v4_ids, list)
        or not v4_ids
        or any(not _is_lower_hash32(pid) for pid in v4_ids)
        or len(set(v4_ids)) != len(v4_ids)
    ):
        return None

    if (
        prov["ekubo_direct_venue"] != EKUBO_ETH_RETH_VENUE
        or not _is_nonneg_int(prov["ekubo_direct_ticks_available"])
        or not _is_nonneg_int(prov["ekubo_eth_wsteth_ticks_available"])
        or prov["fluid_pool_key"] != FLUID_WSTETH_ETH_POOL_KEY
        or prov["fluid_pool_address"] != FLUID_WSTETH_ETH_POOL_ADDRESS
        or type(prov["target_curve_pool_key"]) is not str
        or not prov["target_curve_pool_key"]
        or not _is_lower_addr(prov["target_curve_pool_address"])
        or type(prov["target_curve_pool_type"]) is not str
        or not prov["target_curve_pool_type"]
        or type(prov["target_curve_pool_get_dy_abi"]) is not str
        or not prov["target_curve_pool_get_dy_abi"]
        or type(prov["curve_venues_adapter_verdict"]) is not str
        or not prov["curve_venues_adapter_verdict"]
        or type(prov["fluid_probe_adapter_verdict"]) is not str
        or not prov["fluid_probe_adapter_verdict"]
    ):
        return None

    expected_binding = compute_disjoint_eval_binding_sha256(
        capture_mode=capture_mode,
        chain_id=MAINNET_CHAIN_ID,
        cl_probe_report_sha256=str(prov["cl_probe_report_sha256"]),
        wsteth_pools_report_sha256=str(prov["wsteth_pools_report_sha256"]),
        curve_venues_report_sha256=str(prov["curve_venues_report_sha256"]),
        fluid_probe_report_sha256=str(prov["fluid_probe_report_sha256"]),
        cl_probe_block_number=cl_blk,
        wsteth_pools_block_number=ws_blk,
        curve_venues_block_number=cv_blk,
        fluid_probe_block_number=fl_blk,
        cl_probe_block_hash=cl_h,
        wsteth_pools_block_hash=ws_h,
        curve_venues_block_hash=cv_h,
        fluid_probe_block_hash=fl_h,
        target_curve_pool_key=str(prov["target_curve_pool_key"]),
        fluid_pool_address=str(prov["fluid_pool_address"]),
        effective_exchange_rate_wad=eff_rate,
    )
    if prov["eval_binding_sha256"] != expected_binding:
        return None

    return {
        "effective_rate": eff_rate,
        "same_block_all_four": exp_same_four,
        "max_block_drift": exp_max_drift,
        "ekubo_direct_pool_id": str(prov["ekubo_direct_pool_id"]),
        "ekubo_eth_wsteth_pool_id": str(prov["ekubo_eth_wsteth_pool_id"]),
        "v4_pool_ids": [str(pid) for pid in v4_ids],
        "fluid_pool_key": str(prov["fluid_pool_key"]),
        "fluid_pool_address": str(prov["fluid_pool_address"]),
        "target_curve_pool_key": str(prov["target_curve_pool_key"]),
        "target_curve_pool_address": str(prov["target_curve_pool_address"]),
    }


def _verify_parameters_section(params: object) -> dict[str, Any] | None:
    if not isinstance(params, Mapping) or set(params) != _PARAMETERS_KEYS:
        return None
    raw_surges = params["surge_deposits_eth_wei"]
    raw_fees = params["base_fees_wei"]
    if (
        not isinstance(raw_surges, list)
        or not raw_surges
        or any(not _is_pos_dec_str(x) for x in raw_surges)
        or not isinstance(raw_fees, list)
        or not raw_fees
        or any(not _is_nonneg_dec_str(x) for x in raw_fees)
    ):
        return None
    surges = [int(x, 10) for x in raw_surges]
    fees = [int(x, 10) for x in raw_fees]
    if surges != sorted(set(surges)) or fees != sorted(set(fees)):
        return None
    if any(s > UINT256_MAX for s in surges) or any(f > UINT256_MAX for f in fees):
        return None

    ek_gas = params["ekubo_0d_gas"]
    ws_gas = params["wsteth_two_hop_0d_gas"]
    cv_gas = params["curve_wsteth_tx_base_gas"]
    fc_gas = params["fluid_curve_tx3_base_gas"]
    if (
        not _is_pos_int(ek_gas)
        or ek_gas < MIN_TX_GAS
        or not _is_pos_int(ws_gas)
        or ws_gas < MIN_TX_GAS
        or not _is_pos_int(cv_gas)
        or cv_gas < MIN_TX_GAS
        or not _is_pos_int(fc_gas)
        or fc_gas < MIN_TX_GAS
        or params["incumbent_2tx_base_gas"] != ek_gas + ws_gas
        or params["candidate_b_2tx_base_gas"] != ek_gas + cv_gas
        or params["candidate_c_3tx_base_gas"] != ek_gas + ws_gas + cv_gas
        or params["candidate_d_3tx_base_gas"] != ek_gas + ws_gas + fc_gas
    ):
        return None

    ek_tick_gas = params["ekubo_per_crossed_tick_gas"]
    ws_tick_gas = params["wsteth_per_crossed_tick_gas"]
    bribe_bps = params["bribe_share_bps"]
    grid_steps = params["split_grid_steps"]
    max_curve_util = params["max_safe_reserve_utilization_bps"]
    max_fluid_util = params["max_safe_fluid_capacity_utilization_bps"]
    eip_rem = params["eip170_executor_remaining_bytes"]
    curve_b = params["estimated_curve_adapter_bytes"]
    fluid_b = params["estimated_fluid_adapter_bytes"]
    safe_floor = params["monolithic_safe_margin_floor_bytes"]
    comp_budget = params["companion_eip170_budget_bytes"]
    comp_est = params["estimated_companion_bytecode_bytes"]

    if (
        not _is_nonneg_int(ek_tick_gas)
        or ek_tick_gas > MAX_PER_CROSSED_TICK_GAS
        or not _is_nonneg_int(ws_tick_gas)
        or ws_tick_gas > MAX_PER_CROSSED_TICK_GAS
        or not _is_nonneg_int(bribe_bps)
        or bribe_bps > BPS_SCALE
        or not _is_pos_int(grid_steps)
        or not (MIN_SPLIT_GRID_STEPS <= grid_steps <= MAX_SPLIT_GRID_STEPS)
        or not _is_pos_int(max_curve_util)
        or max_curve_util > MAX_SAFE_RESERVE_UTILIZATION_BPS
        or not _is_pos_int(max_fluid_util)
        or max_fluid_util > MAX_SAFE_RESERVE_UTILIZATION_BPS
        or not _is_nonneg_int(eip_rem)
        or eip_rem > EIP170_MAX_CONTRACT_BYTES
        or not _is_pos_int(curve_b)
        or curve_b > EIP170_MAX_CONTRACT_BYTES
        or not _is_pos_int(fluid_b)
        or fluid_b > EIP170_MAX_CONTRACT_BYTES
        or not _is_nonneg_int(safe_floor)
        or safe_floor > EIP170_MAX_CONTRACT_BYTES
        or not _is_pos_int(comp_budget)
        or comp_budget > EIP170_MAX_CONTRACT_BYTES
        or not _is_pos_int(comp_est)
        or comp_est > EIP170_MAX_CONTRACT_BYTES
    ):
        return None

    for key in ("min_dual_leg_reth_wei", "min_net_profit_wei", "verdict_reference_base_fee_wei"):
        if not _is_nonneg_dec_str(params[key]):
            return None
    for key in (
        "min_net_gain_wei_threshold",
        "min_fluid_gain_over_c_wei",
        "verdict_min_surge_eth_wei",
    ):
        if not _is_pos_dec_str(params[key]):
            return None

    min_dual_leg = int(params["min_dual_leg_reth_wei"], 10)
    min_profit = int(params["min_net_profit_wei"], 10)
    min_gain_thresh = int(params["min_net_gain_wei_threshold"], 10)
    min_fluid_gain = int(params["min_fluid_gain_over_c_wei"], 10)
    verdict_min_surge = int(params["verdict_min_surge_eth_wei"], 10)
    verdict_ref_bf = int(params["verdict_reference_base_fee_wei"], 10)
    if (
        min_dual_leg > MAX_MIN_DUAL_LEG_RETH_WEI
        or min_profit > UINT256_MAX
        or min_gain_thresh > UINT256_MAX
        or min_fluid_gain > UINT256_MAX
        or verdict_min_surge > UINT256_MAX
        or verdict_ref_bf != _select_verdict_reference_base_fee_wei(fees)
    ):
        return None

    return {
        "surges": surges,
        "fees": fees,
        "inc_gas": ek_gas + ws_gas,
        "b_gas": ek_gas + cv_gas,
        "c_gas": ek_gas + ws_gas + cv_gas,
        "d_gas": ek_gas + ws_gas + fc_gas,
        "ek_tick_gas": ek_tick_gas,
        "ws_tick_gas": ws_tick_gas,
        "min_dual_leg": min_dual_leg,
        "bribe_bps": bribe_bps,
        "min_profit": min_profit,
        "max_curve_util": max_curve_util,
        "max_fluid_util": max_fluid_util,
        "min_gain_thresh": min_gain_thresh,
        "min_fluid_gain": min_fluid_gain,
        "verdict_min_surge": verdict_min_surge,
        "verdict_ref_bf": verdict_ref_bf,
        "eip_rem": eip_rem,
        "curve_bytes": curve_b,
        "fluid_bytes": fluid_b,
        "safe_floor": safe_floor,
        "comp_budget": comp_budget,
        "comp_est": comp_est,
    }


def _verify_curve_ladder_section(
    ladder: object,
    *,
    expected_pool_key: str,
    expected_pool_address: str,
    expected_max_util_bps: int,
) -> tuple[bool, int]:
    if not isinstance(ladder, Mapping) or set(ladder) != _CURVE_LADDER_KEYS:
        return False, 0
    if (
        ladder["pool_key"] != expected_pool_key
        or ladder["pool_address"] != expected_pool_address
        or ladder["interpolation_mode"] != CURVE_INTERPOLATION_MODE
        or ladder["extrapolation_permitted"] is not False
        or not _is_nonneg_dec_str(ladder["reth_reserve_wei"])
        or ladder["max_safe_reserve_utilization_bps"] != expected_max_util_bps
        or not _is_nonneg_dec_str(ladder["max_safe_reth_by_reserve_wei"])
        or not _is_nonneg_int(ladder["safe_knot_count"])
        or not _is_nonneg_dec_str(ladder["highest_safe_knot_wsteth_in_wei"])
        or not _is_nonneg_dec_str(ladder["highest_safe_knot_reth_out_wei"])
    ):
        return False, 0

    reserve_wei = int(ladder["reth_reserve_wei"], 10)
    max_by_res = int(ladder["max_safe_reth_by_reserve_wei"], 10)
    if max_by_res != (reserve_wei * expected_max_util_bps) // BPS_SCALE:
        return False, 0

    knots = ladder["knots"]
    if not isinstance(knots, list) or len(knots) != ladder["safe_knot_count"] + 1:
        return False, 0
    prev_size = -1
    prev_w = -1
    prev_r = -1
    for idx, knot in enumerate(knots):
        if not isinstance(knot, Mapping) or set(knot) != _CURVE_KNOT_KEYS:
            return False, 0
        if (
            not _is_nonneg_int(knot["size_eth"])
            or not _is_nonneg_dec_str(knot["wsteth_in_wei"])
            or not _is_nonneg_dec_str(knot["reth_out_wei"])
            or not _is_nonneg_int(knot["reserve_utilization_bps"])
        ):
            return False, 0
        sz = int(knot["size_eth"])
        w_val = int(knot["wsteth_in_wei"], 10)
        r_val = int(knot["reth_out_wei"], 10)
        u_bps = int(knot["reserve_utilization_bps"])
        if idx == 0:
            if sz != 0 or w_val != 0 or r_val != 0 or u_bps != 0:
                return False, 0
        else:
            if sz <= prev_size or w_val <= prev_w or r_val <= prev_r:
                return False, 0
            if reserve_wei <= 0 or r_val > max_by_res or u_bps > expected_max_util_bps:
                return False, 0
            if u_bps != (r_val * BPS_SCALE) // reserve_wei:
                return False, 0
        prev_size, prev_w, prev_r = sz, w_val, r_val

    exp_max_sz: int | None = None if ladder["safe_knot_count"] == 0 else prev_size
    if (
        ladder["max_safe_size_eth"] != exp_max_sz
        or int(ladder["highest_safe_knot_wsteth_in_wei"], 10) != prev_w
        or int(ladder["highest_safe_knot_reth_out_wei"], 10) != prev_r
    ):
        return False, 0
    return True, prev_r


def _verify_fluid_ladder_section(
    ladder: object,
    *,
    expected_pool_key: str,
    expected_pool_address: str,
    expected_max_util_bps: int,
) -> tuple[bool, int, int]:
    """Return ``(ok, max_safe_wsteth_out_wei, max_safe_eth_in_wei)``."""
    if not isinstance(ladder, Mapping) or set(ladder) != _FLUID_LADDER_KEYS:
        return False, 0, 0
    if (
        ladder["pool_key"] != expected_pool_key
        or ladder["pool_address"] != expected_pool_address
        or ladder["interpolation_mode"] != FLUID_INTERPOLATION_MODE
        or ladder["extrapolation_permitted"] is not False
        or not _is_nonneg_dec_str(ladder["total_available_wsteth_wei"])
        or ladder["max_safe_capacity_utilization_bps"] != expected_max_util_bps
        or not _is_nonneg_dec_str(ladder["max_safe_wsteth_by_capacity_wei"])
        or not _is_nonneg_int(ladder["safe_knot_count"])
        or not _is_nonneg_dec_str(ladder["highest_safe_knot_eth_in_wei"])
        or not _is_nonneg_dec_str(ladder["highest_safe_knot_wsteth_out_wei"])
    ):
        return False, 0, 0

    max_quoted = ladder["max_quoted_size_eth"]
    if max_quoted is not None and not _is_pos_int(max_quoted):
        return False, 0, 0

    total_avail = int(ladder["total_available_wsteth_wei"], 10)
    max_by_cap = int(ladder["max_safe_wsteth_by_capacity_wei"], 10)
    if max_by_cap != (total_avail * expected_max_util_bps) // BPS_SCALE:
        return False, 0, 0

    knots = ladder["knots"]
    if not isinstance(knots, list) or len(knots) != ladder["safe_knot_count"] + 1:
        return False, 0, 0
    prev_size = -1
    prev_e = -1
    prev_w = -1
    for idx, knot in enumerate(knots):
        if not isinstance(knot, Mapping) or set(knot) != _FLUID_KNOT_KEYS:
            return False, 0, 0
        if (
            not _is_nonneg_int(knot["size_eth"])
            or not _is_nonneg_dec_str(knot["eth_in_wei"])
            or not _is_nonneg_dec_str(knot["wsteth_out_wei"])
            or not _is_nonneg_int(knot["capacity_utilization_bps"])
        ):
            return False, 0, 0
        sz = int(knot["size_eth"])
        e_val = int(knot["eth_in_wei"], 10)
        w_val = int(knot["wsteth_out_wei"], 10)
        u_bps = int(knot["capacity_utilization_bps"])
        if idx == 0:
            if sz != 0 or e_val != 0 or w_val != 0 or u_bps != 0:
                return False, 0, 0
        else:
            if e_val != sz * WAD:
                return False, 0, 0
            if sz <= prev_size or e_val <= prev_e or w_val <= prev_w:
                return False, 0, 0
            if max_quoted is None or sz > max_quoted:
                return False, 0, 0
            if total_avail <= 0 or w_val > max_by_cap or u_bps > expected_max_util_bps:
                return False, 0, 0
            if u_bps != (w_val * BPS_SCALE) // total_avail:
                return False, 0, 0
        prev_size, prev_e, prev_w = sz, e_val, w_val

    exp_max_sz: int | None = None if ladder["safe_knot_count"] == 0 else prev_size
    if (
        ladder["max_safe_size_eth"] != exp_max_sz
        or int(ladder["highest_safe_knot_eth_in_wei"], 10) != prev_e
        or int(ladder["highest_safe_knot_wsteth_out_wei"], 10) != prev_w
    ):
        return False, 0, 0
    return True, prev_w, prev_e


def _verify_pool_disjointness_section(
    proof: object,
    *,
    prov_meta: Mapping[str, Any],
) -> bool:
    if not isinstance(proof, Mapping) or set(proof) != _POOL_DISJOINTNESS_KEYS:
        return False
    expected = build_candidate_d_pool_disjointness_proof(
        ekubo_direct_pool_id=str(prov_meta["ekubo_direct_pool_id"]),
        ekubo_eth_wsteth_pool_id=str(prov_meta["ekubo_eth_wsteth_pool_id"]),
        univ4_wsteth_reth_pool_ids=prov_meta["v4_pool_ids"],
        fluid_pool_key=str(prov_meta["fluid_pool_key"]),
        fluid_pool_address=str(prov_meta["fluid_pool_address"]),
        target_curve_pool_key=str(prov_meta["target_curve_pool_key"]),
        target_curve_pool_address=str(prov_meta["target_curve_pool_address"]),
    )
    return (
        dict(proof) == expected
        and proof["candidate_d_disjoint_pools_verified"] is True
        and proof["candidate_d_unique_pool_count"] == 5
        and proof["candidate_d_shared_pool_count"] == 0
    )


def _verify_strategy_entry(
    entry: object,
    *,
    strategy: str,
    max_burnable_reth_wei: int,
    effective_rate: int,
    base_gas: int,
    ek_tick_gas: int,
    ws_tick_gas: int,
    base_fee_wei: int,
    bribe_bps: int,
    min_profit_wei: int,
    curve_pool_key: str,
    curve_safe_max_reth_wei: int,
    fluid_safe_max_wsteth_wei: int,
    fluid_safe_max_eth_wei: int,
) -> bool:
    if not isinstance(entry, Mapping) or set(entry) != _STRATEGY_ENTRY_KEYS:
        return False
    exp_tx_count = 3 if strategy in {STRATEGY_CANDIDATE_C, STRATEGY_CANDIDATE_D} else 2
    exp_uses_curve = strategy in {STRATEGY_CANDIDATE_B, STRATEGY_CANDIDATE_C, STRATEGY_CANDIDATE_D}
    exp_uses_fluid = strategy == STRATEGY_CANDIDATE_D
    exp_shares_first_hop = strategy == STRATEGY_CANDIDATE_C
    if (
        entry["strategy"] != strategy
        or entry["tx_count"] != exp_tx_count
        or entry["uses_curve_adapter"] is not exp_uses_curve
        or entry["uses_fluid_first_hop"] is not exp_uses_fluid
        or entry["shares_ekubo_first_hop"] is not exp_shares_first_hop
        or type(entry["feasible"]) is not bool
        or type(entry["profitable"]) is not bool
    ):
        return False

    feasible = entry["feasible"] is True
    exp_tx3_fh: str | None = None
    if feasible:
        if strategy == STRATEGY_CANDIDATE_C:
            exp_tx3_fh = EKUBO_ETH_WSTETH_VENUE
        elif strategy == STRATEGY_CANDIDATE_D:
            exp_tx3_fh = FLUID_WSTETH_ETH_POOL_KEY
    if entry["tx3_first_hop_venue"] != exp_tx3_fh:
        return False

    if feasible:
        if entry["infeasible_reason"] is not None:
            return False
    elif type(entry["infeasible_reason"]) is not str or not entry["infeasible_reason"]:
        return False

    for dec_key in (
        "ekubo_direct_reth_burned_wei",
        "univ4_reth_burned_wei",
        "curve_reth_burned_wei",
        "total_reth_burned_wei",
        "ekubo_direct_eth_in_wei",
        "univ4_wsteth_in_wei",
        "curve_wsteth_in_wei",
        "total_wsteth_first_hop_wei",
        "tx2_eth_in_wei",
        "tx3_eth_in_wei",
        "tx3_standalone_eth_in_wei",
        "ekubo_first_hop_eth_in_wei",
        "fluid_first_hop_eth_in_wei",
        "total_eth_in_wei",
        "eth_redeemed_wei",
        "gas_cost_wei",
        "policy_max_bribe_wei",
        "breakeven_base_fee_wei",
    ):
        if not _is_nonneg_dec_str(entry[dec_key]):
            return False
    for sdec_key in (
        "shared_first_hop_marginal_slippage_wei",
        "gross_profit_wei",
        "net_profit_wei",
    ):
        if not _is_signed_dec_str(entry[sdec_key]):
            return False
    for int_key in (
        "ekubo_direct_share_bps",
        "univ4_share_bps",
        "curve_share_bps",
        "capacity_utilization_bps",
        "ekubo_direct_ticks_crossed",
        "ekubo_wsteth_ticks_crossed",
        "univ4_ticks_crossed",
        "gas_used",
    ):
        if not _is_nonneg_int(entry[int_key]):
            return False

    ek_r = int(entry["ekubo_direct_reth_burned_wei"], 10)
    v4_r = int(entry["univ4_reth_burned_wei"], 10)
    cv_r = int(entry["curve_reth_burned_wei"], 10)
    tot_r = int(entry["total_reth_burned_wei"], 10)
    ek_e = int(entry["ekubo_direct_eth_in_wei"], 10)
    v4_w = int(entry["univ4_wsteth_in_wei"], 10)
    cv_w = int(entry["curve_wsteth_in_wei"], 10)
    tot_w = int(entry["total_wsteth_first_hop_wei"], 10)
    tx2_e = int(entry["tx2_eth_in_wei"], 10)
    tx3_e = int(entry["tx3_eth_in_wei"], 10)
    tx3_st = int(entry["tx3_standalone_eth_in_wei"], 10)
    ek_fh_e = int(entry["ekubo_first_hop_eth_in_wei"], 10)
    fl_fh_e = int(entry["fluid_first_hop_eth_in_wei"], 10)
    slip = int(entry["shared_first_hop_marginal_slippage_wei"], 10)
    tot_e = int(entry["total_eth_in_wei"], 10)
    redeemed = int(entry["eth_redeemed_wei"], 10)
    gross = int(entry["gross_profit_wei"], 10)
    ek_t = int(entry["ekubo_direct_ticks_crossed"])
    ek_ws_t = int(entry["ekubo_wsteth_ticks_crossed"])
    v4_t = int(entry["univ4_ticks_crossed"])
    gas_used = int(entry["gas_used"])
    gas_cost = int(entry["gas_cost_wei"], 10)
    net = int(entry["net_profit_wei"], 10)
    max_bribe = int(entry["policy_max_bribe_wei"], 10)
    be_bf = int(entry["breakeven_base_fee_wei"], 10)

    exp_ek_fh_e = tx2_e if exp_uses_fluid else tx2_e + tx3_e
    exp_fl_fh_e = tx3_e if exp_uses_fluid else 0
    if (
        tot_r != ek_r + v4_r + cv_r
        or tot_r > max_burnable_reth_wei
        or tot_w != v4_w + cv_w
        or ek_fh_e != exp_ek_fh_e
        or fl_fh_e != exp_fl_fh_e
        or slip != tx3_e - tx3_st
        or tot_e != ek_e + tx2_e + tx3_e
        or tot_e != ek_e + ek_fh_e + fl_fh_e
        or redeemed != (tot_r * effective_rate) // WAD
        or gross != redeemed - tot_e
    ):
        return False

    if not exp_shares_first_hop and slip != 0:
        return False
    if cv_r > curve_safe_max_reth_wei:
        return False
    if exp_uses_fluid and (cv_w > fluid_safe_max_wsteth_wei or tx3_e > fluid_safe_max_eth_wei):
        return False

    if not feasible:
        return (
            tot_r == 0
            and tot_e == 0
            and tot_w == 0
            and ek_t == 0
            and ek_ws_t == 0
            and v4_t == 0
            and entry["univ4_leg2_venue"] is None
            and entry["curve_leg2_venue"] is None
            and gas_used == base_gas
            and gas_cost == gas_used * base_fee_wei
            and net == -gas_cost
            and entry["profitable"] is False
            and entry["ekubo_direct_share_bps"] == 0
            and entry["univ4_share_bps"] == 0
            and entry["curve_share_bps"] == 0
            and entry["capacity_utilization_bps"] == 0
            and max_bribe == 0
            and be_bf == 0
        )

    if strategy == STRATEGY_INCUMBENT_A:
        if (
            ek_r <= 0
            or v4_r <= 0
            or cv_r != 0
            or cv_w != 0
            or tx3_e != 0
            or tx3_st != 0
            or type(entry["univ4_leg2_venue"]) is not str
            or not entry["univ4_leg2_venue"]
            or entry["curve_leg2_venue"] is not None
        ):
            return False
    elif strategy == STRATEGY_CANDIDATE_B:
        if (
            ek_r <= 0
            or v4_r != 0
            or cv_r <= 0
            or v4_w != 0
            or tx3_e != 0
            or tx3_st != 0
            or v4_t != 0
            or entry["univ4_leg2_venue"] is not None
            or entry["curve_leg2_venue"] != curve_pool_key
        ):
            return False
    else:
        if (
            ek_r <= 0
            or v4_r <= 0
            or cv_r <= 0
            or v4_w <= 0
            or cv_w <= 0
            or tx2_e <= 0
            or tx3_e <= 0
            or tx3_st <= 0
            or type(entry["univ4_leg2_venue"]) is not str
            or not entry["univ4_leg2_venue"]
            or entry["curve_leg2_venue"] != curve_pool_key
        ):
            return False

    exp_gas = base_gas + ek_t * ek_tick_gas + (ek_ws_t + v4_t) * ws_tick_gas
    exp_gas_cost = exp_gas * base_fee_wei
    exp_net = gross - exp_gas_cost
    exp_profitable = exp_net >= min_profit_wei
    exp_ek_bps, exp_v4_bps, exp_cv_bps = _compute_three_way_shares_bps(ek_r, v4_r, cv_r)
    exp_util = (tot_r * BPS_SCALE) // max_burnable_reth_wei
    exp_bribe = _compute_policy_max_bribe_wei(
        profitable=exp_profitable,
        net_profit_wei=exp_net,
        bribe_share_bps=bribe_bps,
        min_net_profit_wei=min_profit_wei,
    )
    exp_be = _compute_breakeven_base_fee_wei(
        feasible=True,
        gross_profit_wei=gross,
        gas_used=exp_gas,
        min_net_profit_wei=min_profit_wei,
    )
    return (
        gas_used == exp_gas
        and gas_cost == exp_gas_cost
        and net == exp_net
        and entry["profitable"] is exp_profitable
        and entry["ekubo_direct_share_bps"] == exp_ek_bps
        and entry["univ4_share_bps"] == exp_v4_bps
        and entry["curve_share_bps"] == exp_cv_bps
        and entry["capacity_utilization_bps"] == exp_util
        and max_bribe == exp_bribe
        and be_bf == exp_be
    )


def verify_reth_tri_deep_fluid_disjoint_report(report: object) -> bool:
    """Fail-closed pure-integer verification of ``oasis.reth-tri-deep-fluid-disjoint.v1``."""
    if not isinstance(report, Mapping):
        return False
    if _contains_float(report) or _has_unlocked_nested_authority(report):
        return False
    if set(report) != _REPORT_KEYS:
        return False
    if (
        report["schema"] != TRI_DEEP_FLUID_DISJOINT_SCHEMA
        or report["disclaimer"] != DISCLAIMER
        or report["rpc_cost_usd_micros"] != 0
        or type(report["rpc_cost_usd_micros"]) is not int
        or report["shadow_only"] is not True
        or report["observation_only"] is not True
        or any(report[k] is not False for k in _FALSE_AUTHORITY_KEYS)
        or not _is_sha256(report["report_sha256"])
    ):
        return False

    body_no_sha = {k: v for k, v in report.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body_no_sha)) != report["report_sha256"]:
        return False

    prov_meta = _verify_provenance_section(report["provenance"])
    if prov_meta is None:
        return False

    params = _verify_parameters_section(report["parameters"])
    if params is None:
        return False

    curve_ok, curve_safe_max = _verify_curve_ladder_section(
        report["curve_ladder_model"],
        expected_pool_key=str(prov_meta["target_curve_pool_key"]),
        expected_pool_address=str(prov_meta["target_curve_pool_address"]),
        expected_max_util_bps=int(params["max_curve_util"]),
    )
    if not curve_ok:
        return False

    fluid_ok, fluid_safe_max_w, fluid_safe_max_e = _verify_fluid_ladder_section(
        report["fluid_ladder_model"],
        expected_pool_key=str(prov_meta["fluid_pool_key"]),
        expected_pool_address=str(prov_meta["fluid_pool_address"]),
        expected_max_util_bps=int(params["max_fluid_util"]),
    )
    if not fluid_ok:
        return False

    if not _verify_pool_disjointness_section(
        report["pool_disjointness_proof"],
        prov_meta=prov_meta,
    ):
        return False

    eff_rate = int(prov_meta["effective_rate"])
    surges: list[int] = params["surges"]
    fees: list[int] = params["fees"]

    cap = report["capacity_diagnostics"]
    if not isinstance(cap, Mapping) or set(cap) != _CAPACITY_KEYS:
        return False
    for dec_key in (
        "max_surge_deposit_eth_wei",
        "max_surge_burnable_reth_wei",
        "ekubo_direct_max_fillable_reth_wei",
        "univ4_wsteth_reth_max_fillable_reth_wei",
        "wsteth_two_hop_max_fillable_reth_wei",
        "curve_safe_max_reth_wei",
        "curve_two_hop_max_fillable_reth_wei",
        "fluid_safe_max_wsteth_wei",
        "fluid_safe_max_eth_wei",
        "fluid_curve_two_hop_max_fillable_reth_wei",
        "ekubo_eth_wsteth_max_fillable_wsteth_wei",
    ):
        if not _is_nonneg_dec_str(cap[dec_key]):
            return False
    if type(cap["ekubo_eth_wsteth_hit_tick_cap"]) is not bool:
        return False

    max_global_burn = (surges[-1] * WAD) // eff_rate
    if (
        int(cap["max_surge_deposit_eth_wei"], 10) != surges[-1]
        or int(cap["max_surge_burnable_reth_wei"], 10) != max_global_burn
        or int(cap["curve_safe_max_reth_wei"], 10) != curve_safe_max
        or int(cap["curve_two_hop_max_fillable_reth_wei"], 10) > curve_safe_max
        or int(cap["fluid_safe_max_wsteth_wei"], 10) != fluid_safe_max_w
        or int(cap["fluid_safe_max_eth_wei"], 10) != fluid_safe_max_e
        or int(cap["fluid_curve_two_hop_max_fillable_reth_wei"], 10) > curve_safe_max
        or int(cap["wsteth_two_hop_max_fillable_reth_wei"], 10)
        > int(cap["univ4_wsteth_reth_max_fillable_reth_wei"], 10)
    ):
        return False

    per_surge = report["per_surge_results"]
    if not isinstance(per_surge, list) or len(per_surge) != len(surges):
        return False

    base_gas_by_strategy = {
        STRATEGY_INCUMBENT_A: int(params["inc_gas"]),
        STRATEGY_CANDIDATE_B: int(params["b_gas"]),
        STRATEGY_CANDIDATE_C: int(params["c_gas"]),
        STRATEGY_CANDIDATE_D: int(params["d_gas"]),
    }

    for s_idx, (surge_row, expected_dep) in enumerate(zip(per_surge, surges, strict=True), 1):
        if not isinstance(surge_row, Mapping) or set(surge_row) != _SURGE_KEYS:
            return False
        expected_max_burn = (expected_dep * WAD) // eff_rate
        if (
            surge_row["surge_id"] != f"surge_{s_idx:02d}"
            or not _is_pos_dec_str(surge_row["surge_deposit_eth_wei"])
            or int(surge_row["surge_deposit_eth_wei"], 10) != expected_dep
            or not _is_pos_dec_str(surge_row["max_burnable_reth_wei"])
            or int(surge_row["max_burnable_reth_wei"], 10) != expected_max_burn
        ):
            return False

        regimes = surge_row["regimes"]
        if not isinstance(regimes, list) or len(regimes) != len(fees):
            return False

        for cell, expected_fee in zip(regimes, fees, strict=True):
            if not isinstance(cell, Mapping) or set(cell) != _REGIME_KEYS:
                return False
            if (
                not _is_nonneg_dec_str(cell["base_fee_wei"])
                or int(cell["base_fee_wei"], 10) != expected_fee
            ):
                return False

            strats = cell["strategies"]
            if not isinstance(strats, Mapping) or set(strats) != set(EVALUATED_STRATEGIES):
                return False
            for strat_name in EVALUATED_STRATEGIES:
                if not _verify_strategy_entry(
                    strats[strat_name],
                    strategy=strat_name,
                    max_burnable_reth_wei=expected_max_burn,
                    effective_rate=eff_rate,
                    base_gas=base_gas_by_strategy[strat_name],
                    ek_tick_gas=int(params["ek_tick_gas"]),
                    ws_tick_gas=int(params["ws_tick_gas"]),
                    base_fee_wei=expected_fee,
                    bribe_bps=int(params["bribe_bps"]),
                    min_profit_wei=int(params["min_profit"]),
                    curve_pool_key=str(prov_meta["target_curve_pool_key"]),
                    curve_safe_max_reth_wei=curve_safe_max,
                    fluid_safe_max_wsteth_wei=fluid_safe_max_w,
                    fluid_safe_max_eth_wei=fluid_safe_max_e,
                ):
                    return False

            exp_best, exp_best_net = _select_best_strategy(strats)
            act_a = _actionable_net(strats[STRATEGY_INCUMBENT_A])
            act_b = _actionable_net(strats[STRATEGY_CANDIDATE_B])
            act_c = _actionable_net(strats[STRATEGY_CANDIDATE_C])
            act_d = _actionable_net(strats[STRATEGY_CANDIDATE_D])
            exp_gain_b = act_b - act_a
            exp_gain_c = act_c - act_a
            exp_gain_d = act_d - act_a
            exp_gain_d_bps = (exp_gain_d * BPS_SCALE) // act_a if act_a > 0 else None
            exp_gain_d_vs_c = act_d - act_c
            exp_gain_d_vs_c_bps = (exp_gain_d_vs_c * BPS_SCALE) // act_c if act_c > 0 else None
            exp_d_beats_inc = (strats[STRATEGY_CANDIDATE_D]["profitable"] is True) and (
                act_d > act_a
            )
            exp_d_beats_c = (strats[STRATEGY_CANDIDATE_D]["profitable"] is True) and (act_d > act_c)

            if (
                cell["best_strategy"] != exp_best
                or cell["best_strategy"] not in VALID_BEST_STRATEGIES
                or not _is_nonneg_dec_str(cell["best_strategy_net_profit_wei"])
                or int(cell["best_strategy_net_profit_wei"], 10) != exp_best_net
                or not _is_nonneg_dec_str(cell["incumbent_net_profit_wei"])
                or int(cell["incumbent_net_profit_wei"], 10) != act_a
                or not _is_nonneg_dec_str(cell["candidate_b_net_profit_wei"])
                or int(cell["candidate_b_net_profit_wei"], 10) != act_b
                or not _is_nonneg_dec_str(cell["candidate_c_net_profit_wei"])
                or int(cell["candidate_c_net_profit_wei"], 10) != act_c
                or not _is_nonneg_dec_str(cell["candidate_d_net_profit_wei"])
                or int(cell["candidate_d_net_profit_wei"], 10) != act_d
                or not _is_signed_dec_str(cell["candidate_b_gain_vs_incumbent_wei"])
                or int(cell["candidate_b_gain_vs_incumbent_wei"], 10) != exp_gain_b
                or not _is_signed_dec_str(cell["candidate_c_gain_vs_incumbent_wei"])
                or int(cell["candidate_c_gain_vs_incumbent_wei"], 10) != exp_gain_c
                or not _is_signed_dec_str(cell["candidate_d_gain_vs_incumbent_wei"])
                or int(cell["candidate_d_gain_vs_incumbent_wei"], 10) != exp_gain_d
                or cell["candidate_d_gain_vs_incumbent_bps"] != exp_gain_d_bps
                or (
                    cell["candidate_d_gain_vs_incumbent_bps"] is not None
                    and not _is_int(cell["candidate_d_gain_vs_incumbent_bps"])
                )
                or not _is_signed_dec_str(cell["candidate_d_gain_vs_candidate_c_wei"])
                or int(cell["candidate_d_gain_vs_candidate_c_wei"], 10) != exp_gain_d_vs_c
                or cell["candidate_d_gain_vs_candidate_c_bps"] != exp_gain_d_vs_c_bps
                or (
                    cell["candidate_d_gain_vs_candidate_c_bps"] is not None
                    and not _is_int(cell["candidate_d_gain_vs_candidate_c_bps"])
                )
                or cell["shared_first_hop_slippage_wei"]
                != strats[STRATEGY_CANDIDATE_C]["shared_first_hop_marginal_slippage_wei"]
                or not _is_signed_dec_str(cell["shared_first_hop_slippage_recovered_wei"])
                or int(cell["shared_first_hop_slippage_recovered_wei"], 10) != exp_gain_d_vs_c
                or cell["candidate_d_beats_incumbent_net_of_gas"] is not exp_d_beats_inc
                or cell["candidate_d_beats_c_net_of_gas"] is not exp_d_beats_c
                or type(cell["ekubo_first_hop_bottleneck_hit"]) is not bool
            ):
                return False
            if (
                strats[STRATEGY_CANDIDATE_C]["infeasible_reason"]
                == REASON_EKUBO_FIRST_HOP_EXHAUSTED
                and cell["ekubo_first_hop_bottleneck_hit"] is not True
            ):
                return False

    expected_verdict, expected_summary = _compute_verdict_and_summary(
        per_surge_results=per_surge,
        sorted_base_fees_wei=fees,
        min_net_gain_wei_threshold=int(params["min_gain_thresh"]),
        min_fluid_gain_over_c_wei=int(params["min_fluid_gain"]),
        verdict_min_surge_eth_wei=int(params["verdict_min_surge"]),
        verdict_reference_base_fee_wei=int(params["verdict_ref_bf"]),
        eip170_executor_remaining_bytes=int(params["eip_rem"]),
        estimated_curve_adapter_bytes=int(params["curve_bytes"]),
        estimated_fluid_adapter_bytes=int(params["fluid_bytes"]),
        monolithic_safe_margin_floor_bytes=int(params["safe_floor"]),
        companion_eip170_budget_bytes=int(params["comp_budget"]),
        estimated_companion_bytecode_bytes=int(params["comp_est"]),
        same_block_all_four=bool(prov_meta["same_block_all_four"]),
        max_block_drift=int(prov_meta["max_block_drift"]),
        pool_disjointness_proof=report["pool_disjointness_proof"],
    )

    verdict_obj = report["eip170_architecture_verdict"]
    if (
        not isinstance(verdict_obj, Mapping)
        or set(verdict_obj) != _EIP170_ARCH_VERDICT_KEYS
        or not isinstance(verdict_obj["monolithic_executor"], Mapping)
        or set(verdict_obj["monolithic_executor"]) != _MONOLITHIC_KEYS
        or not isinstance(verdict_obj["companion_tx3_executor"], Mapping)
        or set(verdict_obj["companion_tx3_executor"]) != _COMPANION_KEYS
        or dict(verdict_obj) != expected_verdict
        or verdict_obj["verdict"] not in VALID_ARCHITECTURE_VERDICTS
    ):
        return False

    summary_obj = report["summary"]
    return (
        isinstance(summary_obj, Mapping)
        and set(summary_obj) == _SUMMARY_KEYS
        and dict(summary_obj) == expected_summary
    )


# ---------------------------------------------------------------------------
# Pure-integer Markdown renderer (ZERO float, ZERO true division)
# ---------------------------------------------------------------------------


def _fmt_scaled_int(value: int, *, decimals: int, frac_digits: int, signed: bool = False) -> str:
    sign = "-" if value < 0 else ("+" if signed and value > 0 else "")
    mag = abs(value)
    scale = 10**decimals
    whole = mag // scale
    rem = mag % scale
    if frac_digits <= 0:
        return f"{sign}{whole}"
    if frac_digits <= decimals:
        frac = rem // (10 ** (decimals - frac_digits))
    else:
        frac = rem * (10 ** (frac_digits - decimals))
    return f"{sign}{whole}.{frac:0{frac_digits}d}"


def _fmt_eth(wei: int, *, frac_digits: int = 6, signed: bool = False) -> str:
    return f"{_fmt_scaled_int(wei, decimals=18, frac_digits=frac_digits, signed=signed)} ETH"


def _fmt_token(wei: int, symbol: str, *, frac_digits: int = 4) -> str:
    return f"{_fmt_scaled_int(wei, decimals=18, frac_digits=frac_digits)} {symbol}"


def _fmt_gwei(wei: int) -> str:
    return f"{_fmt_scaled_int(wei, decimals=9, frac_digits=2)} Gwei"


def _fmt_bps(bps: int | None, *, signed: bool = True) -> str:
    if bps is None:
        return "n/a"
    sign = "+" if signed and bps > 0 else ""
    return f"{sign}{bps} bps"


def _fmt_pct_bps(bps: int) -> str:
    return f"{_fmt_scaled_int(bps, decimals=2, frac_digits=2)}%"


def render_reth_tri_deep_fluid_disjoint_markdown(report: Mapping[str, Any]) -> str:
    """Render a verified ``oasis.reth-tri-deep-fluid-disjoint.v1`` report as zero-float Markdown."""
    if not verify_reth_tri_deep_fluid_disjoint_report(report):
        raise ValueError("refusing to render unverified tri-deep Fluid-disjoint report")

    prov = report["provenance"]
    params = report["parameters"]
    c_lad = report["curve_ladder_model"]
    f_lad = report["fluid_ladder_model"]
    disj = report["pool_disjointness_proof"]
    cap = report["capacity_diagnostics"]
    arch = report["eip170_architecture_verdict"]
    mono = arch["monolithic_executor"]
    comp = arch["companion_tx3_executor"]
    summary = report["summary"]

    cl_sha_short = str(prov["cl_probe_report_sha256"])[:16]
    ws_sha_short = str(prov["wsteth_pools_report_sha256"])[:16]
    cv_sha_short = str(prov["curve_venues_report_sha256"])[:16]
    fl_sha_short = str(prov["fluid_probe_report_sha256"])[:16]

    min_surge_fmt = _fmt_eth(int(arch["verdict_min_surge_eth_wei"], 10), frac_digits=0)
    ref_bf_fmt = _fmt_gwei(int(arch["verdict_reference_base_fee_wei"], 10))
    thresh_fmt = _fmt_eth(int(arch["min_net_gain_wei_threshold"], 10), frac_digits=4)
    q_c_fmt = _fmt_eth(int(arch["qualifying_max_candidate_c_gain_wei"], 10), signed=True)
    q_d_fmt = _fmt_eth(int(arch["qualifying_max_candidate_d_gain_wei"], 10), signed=True)
    q_dc_fmt = _fmt_eth(int(arch["qualifying_max_candidate_d_vs_c_gain_wei"], 10), signed=True)

    c_res_fmt = _fmt_token(int(c_lad["reth_reserve_wei"], 10), "rETH")
    c_hi_fmt = _fmt_token(int(c_lad["highest_safe_knot_reth_out_wei"], 10), "rETH")
    c_cap_pct = _fmt_pct_bps(int(c_lad["max_safe_reserve_utilization_bps"]))
    f_avail_fmt = _fmt_token(int(f_lad["total_available_wsteth_wei"], 10), "wstETH")
    f_hi_fmt = _fmt_token(int(f_lad["highest_safe_knot_wsteth_out_wei"], 10), "wstETH")
    f_cap_pct = _fmt_pct_bps(int(f_lad["max_safe_capacity_utilization_bps"]))

    ek_cap_fmt = _fmt_token(int(cap["ekubo_direct_max_fillable_reth_wei"], 10), "rETH")
    ws_cap_fmt = _fmt_token(int(cap["wsteth_two_hop_max_fillable_reth_wei"], 10), "rETH")
    fc_cap_fmt = _fmt_token(int(cap["fluid_curve_two_hop_max_fillable_reth_wei"], 10), "rETH")
    fh_cap_fmt = _fmt_token(int(cap["ekubo_eth_wsteth_max_fillable_wsteth_wei"], 10), "wstETH")
    max_d_gain_fmt = _fmt_eth(
        int(summary["max_candidate_d_gain_vs_incumbent_wei"], 10), signed=True
    )
    max_d_bps_fmt = _fmt_bps(summary["max_candidate_d_gain_vs_incumbent_bps"])
    max_slip_fmt = _fmt_eth(int(summary["max_shared_first_hop_slippage_wei"], 10), signed=True)
    max_rec_fmt = _fmt_eth(
        int(summary["max_shared_first_hop_slippage_recovered_wei"], 10), signed=True
    )

    lines: list[str] = [
        "# Zero-Shared-Pool Three-Deep-Pool (Ekubo + UniV4 + Fluid-Curve) 4-Strategy Evaluation",
        "",
        f"> **Non-Executable Shadow Evaluation:** {report['disclaimer']}",
        "",
        "## 1. Provenance & Four-Artifact Block Alignment",
        "",
        f"- **Schema:** `{report['schema']}`",
        (
            f"- **Capture Mode:** `{prov['capture_mode']}` "
            f"(`rpc_requests_used={prov['rpc_requests_used']}`)"
        ),
        f"- **Report SHA-256:** `{report['report_sha256']}`",
        f"- **Eval Binding SHA-256:** `{prov['eval_binding_sha256']}`",
        (
            f"- **CL Probe (`{CL_PROBE_SCHEMA}`):** block `{prov['cl_probe_block_number']}` "
            f"(`{cl_sha_short}...`)"
        ),
        (
            f"- **wstETH Pools (`{WSTETH_POOLS_SNAPSHOT_SCHEMA}`):** "
            f"block `{prov['wsteth_pools_block_number']}` (`{ws_sha_short}...`)"
        ),
        (
            f"- **Curve Venues (`{CURVE_VENUES_PROBE_SCHEMA}`):** "
            f"block `{prov['curve_venues_block_number']}` (`{cv_sha_short}...`)"
        ),
        (
            f"- **Fluid Pool #1 (`{FLUID_WSTETH_PROBE_SCHEMA}`):** "
            f"block `{prov['fluid_probe_block_number']}` (`{fl_sha_short}...`)"
        ),
        (
            f"- **Same Block (All Four):** `{prov['same_block_all_four']}` | "
            f"**Max Block Drift:** `{prov['max_block_drift']}` | "
            f"**Cross-Block Caveat Required:** `{prov['cross_block_caveat_required']}`"
        ),
        (
            f"- **Pairwise Block Drifts:** ws-cl `{prov['block_drift_wsteth_vs_cl']:+d}`, "
            f"curve-cl `{prov['block_drift_curve_vs_cl']:+d}`, "
            f"fluid-cl `{prov['block_drift_fluid_vs_cl']:+d}`, "
            f"curve-ws `{prov['block_drift_curve_vs_wsteth']:+d}`, "
            f"fluid-ws `{prov['block_drift_fluid_vs_wsteth']:+d}`, "
            f"fluid-curve `{prov['block_drift_fluid_vs_curve']:+d}`"
        ),
        (
            f"- **Non-Authority Flags:** `shadow_only={report['shadow_only']}`, "
            f"`observation_only={report['observation_only']}`, "
            f"`rpc_cost_usd_micros={report['rpc_cost_usd_micros']}`, "
            f"`execution_eligible={report['execution_eligible']}`, "
            f"`release_permitted={report['release_permitted']}`, "
            f"`promotion_evaluated={report['promotion_evaluated']}`, "
            f"`counts_toward_direct_5bps_gate={report['counts_toward_direct_5bps_gate']}`"
        ),
        "",
        "## 2. Five-Pool Disjointness Proof (Candidate D)",
        "",
        (
            f"- **Verified:** `{disj['candidate_d_disjoint_pools_verified']}` | "
            f"**Unique Pools:** `{disj['candidate_d_unique_pool_count']}` | "
            f"**Shared Pools:** `{disj['candidate_d_shared_pool_count']}`"
        ),
        f"- **tx1 Pools:** `{', '.join(disj['tx1_pools'])}`",
        f"- **tx2 Pools:** `{', '.join(disj['tx2_pools'])}`",
        f"- **tx3 Pools:** `{', '.join(disj['tx3_pools'])}`",
        "",
        "## 3. EIP-170 Monolithic vs Companion-Tx3 Architecture Verdict",
        "",
        f"- **Verdict:** `{arch['verdict']}`",
        (
            f"- **Monolithic Executor:** remaining `{mono['eip170_executor_remaining_bytes']} B` "
            f"- (Curve `{mono['estimated_curve_adapter_bytes']} B` + Fluid "
            f"`{mono['estimated_fluid_adapter_bytes']} B` = `{mono['combined_adapter_bytes']} B`) "
            f"= `{mono['monolithic_post_margin_bytes']} B` vs safe floor "
            f"`{mono['safe_margin_floor_bytes']} B` "
            f"(`monolithic_fits_safely={mono['monolithic_fits_safely']}`)"
        ),
        (
            f"- **Companion-Tx3 Executor:** EIP-170 budget "
            f"`{comp['companion_eip170_budget_bytes']} B` - estimated companion "
            f"`{comp['estimated_companion_bytecode_bytes']} B` = "
            f"`{comp['companion_post_margin_bytes']} B` "
            f"(`companion_fits_safely={comp['companion_fits_safely']}`, "
            f"main executor untouched at `{comp['main_executor_untouched_margin_bytes']} B`)"
        ),
        (
            f"- **Qualifying Window:** `>= {min_surge_fmt}` at `{ref_bf_fmt}` "
            f"(`{arch['qualifying_cell_count']}` cells, threshold `{thresh_fmt}`)"
        ),
        (
            f"- **Qualifying Max Gains:** Cand C `{q_c_fmt}` | Cand D `{q_d_fmt}` | "
            f"Cand D vs C `{q_dc_fmt}` "
            f"(`any_d_beats_c={arch['qualifying_any_candidate_d_beats_c']}`)"
        ),
        "",
        "## 4. Conservative Fluid & Curve Ladders and Gas Schedule",
        "",
        (
            f"- **Fluid First-Hop Ladder:** `{f_lad['interpolation_mode']}` "
            f"(`extrapolation_permitted={f_lad['extrapolation_permitted']}`, "
            f"available `{f_avail_fmt}`, safe cap `{f_cap_pct}`, highest safe knot `{f_hi_fmt}` "
            f"at `max_safe_size_eth={f_lad['max_safe_size_eth']}`)"
        ),
        (
            f"- **Curve Second-Leg Ladder:** `{c_lad['interpolation_mode']}` "
            f"(`extrapolation_permitted={c_lad['extrapolation_permitted']}`, "
            f"reserve `{c_res_fmt}`, safe cap `{c_cap_pct}`, highest safe knot `{c_hi_fmt}` "
            f"at `max_safe_size_eth={c_lad['max_safe_size_eth']}`)"
        ),
        (
            f"- **Capacities:** Ekubo Direct `{ek_cap_fmt}` | wstETH 2-Hop `{ws_cap_fmt}` | "
            f"Fluid->Curve 2-Hop `{fc_cap_fmt}` | Shared Ekubo ETH/wstETH `{fh_cap_fmt}` "
            f"(`hit_tick_cap={cap['ekubo_eth_wsteth_hit_tick_cap']}`)"
        ),
        (
            f"- **Base Gas Schedule:** A `{params['incumbent_2tx_base_gas']}` | "
            f"B `{params['candidate_b_2tx_base_gas']}` | "
            f"C `{params['candidate_c_3tx_base_gas']}` | "
            f"D `{params['candidate_d_3tx_base_gas']}`"
        ),
        "",
        "## 5. Per-Cell 4-Strategy Comparison",
        "",
        (
            "| Surge | Base Fee | Best Strategy | Incumbent A | Cand B | Cand C | Cand D | "
            "D vs A | D vs C (Recovered) | Shared Slippage | D Beats C |"
        ),
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]

    for surge_row in report["per_surge_results"]:
        dep_str = _fmt_eth(int(surge_row["surge_deposit_eth_wei"], 10), frac_digits=0)
        for cell in surge_row["regimes"]:
            bf_str = _fmt_gwei(int(cell["base_fee_wei"], 10))
            a_str = _fmt_eth(int(cell["incumbent_net_profit_wei"], 10))
            b_str = _fmt_eth(int(cell["candidate_b_net_profit_wei"], 10))
            c_str = _fmt_eth(int(cell["candidate_c_net_profit_wei"], 10))
            d_str = _fmt_eth(int(cell["candidate_d_net_profit_wei"], 10))
            d_vs_a = _fmt_eth(int(cell["candidate_d_gain_vs_incumbent_wei"], 10), signed=True)
            d_vs_c = _fmt_eth(int(cell["shared_first_hop_slippage_recovered_wei"], 10), signed=True)
            slip_str = _fmt_eth(int(cell["shared_first_hop_slippage_wei"], 10), signed=True)
            lines.append(
                f"| {dep_str} | {bf_str} | `{cell['best_strategy']}` | {a_str} | {b_str} | "
                f"{c_str} | {d_str} | {d_vs_a} | {d_vs_c} | {slip_str} | "
                f"`{cell['candidate_d_beats_c_net_of_gas']}` |"
            )

    lines.extend(
        [
            "",
            "## 6. Grid Summary",
            "",
            (
                f"- **Total Cells:** `{summary['total_cells']}` "
                f"(`{summary['surge_count']}` surges x `{summary['base_fee_count']}` base fees)"
            ),
            (
                f"- **Winners:** A `{summary['incumbent_win_count']}` | "
                f"B `{summary['candidate_b_win_count']}` | "
                f"C `{summary['candidate_c_win_count']}` | "
                f"D `{summary['candidate_d_win_count']}` | "
                f"None `{summary['none_profitable_count']}`"
            ),
            (
                f"- **Candidate D Dominance:** beats A in "
                f"`{summary['cells_candidate_d_beats_incumbent']}` cells, beats C in "
                f"`{summary['cells_candidate_d_beats_candidate_c']}` cells"
            ),
            f"- **Max Candidate D Gain vs A:** `{max_d_gain_fmt}` ({max_d_bps_fmt})",
            (
                f"- **Max Shared Slippage / Recovered:** `{max_slip_fmt}` / `{max_rec_fmt}` "
                f"(`bottleneck_cells={summary['cells_ekubo_first_hop_bottleneck_hit']}`)"
            ),
            "",
        ]
    )
    return "\n".join(lines)
