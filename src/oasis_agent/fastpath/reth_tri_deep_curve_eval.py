"""Pure-integer 0-RPC three-deep-pool Curve second-leg & EIP-170 bytecode economic evaluator.

Wave 62 live Ethereum Mainnet probing (``oasis.reth-curve-venues-probe.v1``, block
``26,761,120``) proved that ``curve_wsteth_reth_crypto``
(``0x2570f1bd5d2735314fc102eb12fc1afe9e6e7193``, ``47.34 rETH``) outperformed live Uniswap v4
``wstETH/rETH`` by ``+9 bps`` at ``24 ETH``, triggering
``adapter_verdict = evaluate_curve_wsteth_second_leg_adapter``.

Before spending any of ``OasisAtomicRethBurnExecutor``'s remaining ``2,429 B`` EIP-170
contract bytecode margin, this module provides a fail-closed, 100% pure-integer, 0-RPC
offline economic analyzer (``oasis.reth-tri-deep-curve-eval.v1``) comparing three strategies
side-by-side across every ``(surge_deposit_eth, base_fee_gwei)`` cell from three pinned,
verified input artifacts:

1. **Incumbent A (``dual_deep_sequential_2tx``)**:
   ``tx1`` Ekubo Direct (``ETH -> rETH -> burn``) + ``tx2`` Ekubo ``ETH/wstETH`` -> UniV4
   ``wstETH/rETH -> burn``, reusing canonical ``reth_dual_deep_whale`` / ``reth_wsteth_quoter``
   math, gas schedules, per-crossed-tick gas, and optional ``min_dual_leg_reth_wei`` dust floor.
2. **Candidate B (``ekubo_plus_curve_wsteth_2tx``)**:
   ``tx1`` Ekubo Direct + ``tx2`` Ekubo ``ETH/wstETH`` -> ``curve_wsteth_reth_crypto``
   (``wstETH -> rETH -> burn``), using strictly conservative piecewise-linear lower-bound
   interpolation between ``(0, 0)`` and verified safe quoted Curve ladder knots, strictly capped
   at ``max_safe_size_eth`` and ``<= 90%`` reserve utilization (NEVER extrapolating beyond the
   highest safe quoted knot) with realistic conservative Curve CryptoSwap gas overhead
   (``DEFAULT_CURVE_WSTETH_TX_BASE_GAS = 470_000``).
3. **Candidate C (``tri_deep_sequential_3tx``)**:
   ``tx1`` Ekubo Direct + ``tx2`` Ekubo ``ETH/wstETH`` -> UniV4 ``wstETH/rETH`` + ``tx3``
   Ekubo ``ETH/wstETH`` -> ``curve_wsteth_reth_crypto`` (``wstETH -> rETH``), **EXACTLY
   modeling shared-pool sequential depletion on the shared ``Ekubo ETH/wstETH`` first hop**:
   when ``tx2`` requires ``W_v4`` ``wstETH`` and ``tx3`` requires ``W_curve`` ``wstETH``,
   total first-hop ``ETH`` cost is quoted via
   ``quote_ekubo_eth_wsteth_exact_out(..., W_v4 + W_curve)``, so ``tx3`` pays the true marginal
   post-``tx2`` cost ``cost(W_v4 + W_curve) - cost(W_v4)`` and shared pool depth is NEVER
   double-counted.

Hard safety invariants:
- Observation & shadow only: ZERO private keys, ZERO signing, ZERO broadcasts, ZERO RPC
  (``rpc_cost_usd_micros: 0``), ZERO ``.env`` reads.
- 100% pure Python ``int`` arithmetic and verification (ZERO ``float``, ZERO ``assert``,
  ZERO true-division ``/``).
- Cross-block drift between the three pinned inputs is recorded explicitly
  (``same_block_all_three``, ``block_drift_curve_vs_cl``, ``block_drift_wsteth_vs_cl``,
  ``block_drift_curve_vs_wsteth``) and NEVER silently masked.
- Permanently locked non-authority flags everywhere:
  ``shadow_only: True``, ``observation_only: True``, ``rpc_cost_usd_micros: 0``,
  ``execution_eligible: False``, ``release_permitted: False``,
  ``promotion_evaluated: False``, ``counts_toward_direct_5bps_gate: False``.
"""

import re
from bisect import bisect_left
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Any, Final

from oasis_agent.fastpath.burn_competition import MAINNET_CHAIN_ID
from oasis_agent.fastpath.cl_multitick_router import UINT256_MAX
from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_VENUE
from oasis_agent.fastpath.reth_curve_venues import (
    BPS_SCALE,
    CURVE_VENUES_PROBE_SCHEMA,
    EXECUTOR_EIP170_BYTECODE_MARGIN_BYTES,
    MAX_SAFE_RESERVE_UTILIZATION_BPS,
    ROLE_SECOND_LEG_WSTETH_RETH,
    UINT64_MAX,
    WAD,
    ZERO_HASH32,
    verify_reth_curve_venues_probe_report,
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
    WstethDeepOracle,
    _EkuboDirectOracle,
    _optimize_dual_disjoint_split,
    _optimize_ekubo_single,
    _optimize_wsteth_single,
    parse_wsteth_pools_snapshot,
)
from oasis_agent.fastpath.reth_split_backtest import (
    PROBE_SCHEMA as CL_PROBE_SCHEMA,
)
from oasis_agent.fastpath.reth_split_backtest import (
    parse_probe_orderbook,
)
from oasis_agent.fastpath.reth_wsteth_quoter import (
    CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS,
    EKUBO_ETH_WSTETH_POOL_ID,
    MAX_TICKS_PER_POOL,
    MIN_TICKS_PER_POOL,
    quote_ekubo_eth_wsteth_exact_out,
    quote_univ4_wsteth_reth_exact_out,
)
from oasis_agent.models.common import canonical_json, sha256_hex

TRI_DEEP_CURVE_EVAL_SCHEMA: Final[str] = "oasis.reth-tri-deep-curve-eval.v1"

DISCLAIMER: Final[str] = (
    "Offline zero-RPC pure-integer three-deep-pool Curve second-leg economic and EIP-170 "
    "bytecode evaluator only. Non-executable: zero private keys, zero signing, zero broadcasts, "
    "zero RPC (rpc_cost_usd_micros: 0), and strictly excluded from the direct-pool 5 bps "
    "release gate."
)

# Canonical default evaluation grid: 1x..4x Saturn-1 28 ETH exits + 24 ETH crossover
# crossed with 0.05..2.0 Gwei (100% pure integer wei, zero floats).
DEFAULT_SURGE_DEPOSITS_ETH: Final[tuple[int, ...]] = (24, 28, 56, 84, 112)
DEFAULT_SURGE_DEPOSITS_ETH_STR: Final[str] = "24,28,56,84,112"
DEFAULT_SURGE_DEPOSITS_ETH_WEI: Final[tuple[int, ...]] = tuple(
    size * WAD for size in DEFAULT_SURGE_DEPOSITS_ETH
)
DEFAULT_BASE_FEES_GWEI_STR: Final[str] = "0.05,0.1,0.25,0.5,1.0,2.0"
DEFAULT_BASE_FEES_WEI: Final[tuple[int, ...]] = (
    50_000_000,
    100_000_000,
    250_000_000,
    500_000_000,
    1_000_000_000,
    2_000_000_000,
)

# Gas & EIP-170 bytecode constants.
DEFAULT_TARGET_CURVE_POOL_KEY: Final[str] = "curve_wsteth_reth_crypto"
DEFAULT_CURVE_WSTETH_TX_BASE_GAS: Final[int] = 470_000
EIP170_EXECUTOR_REMAINING_BYTES: Final[int] = EXECUTOR_EIP170_BYTECODE_MARGIN_BYTES  # 2,429 B
ESTIMATED_CURVE_ADAPTER_BYTECODE_BYTES: Final[int] = 1_200
PROJECTED_POST_ADAPTER_MARGIN_BYTES: Final[int] = (
    EIP170_EXECUTOR_REMAINING_BYTES - ESTIMATED_CURVE_ADAPTER_BYTECODE_BYTES
)  # 1,229 B

DEFAULT_MIN_NET_GAIN_WEI_THRESHOLD: Final[int] = 5_000_000_000_000_000  # 0.005 ETH
DEFAULT_VERDICT_MIN_SURGE_ETH_WEI: Final[int] = 28 * WAD
DEFAULT_VERDICT_REFERENCE_BASE_FEE_WEI: Final[int] = 250_000_000  # 0.25 Gwei
DEFAULT_MAX_SAFE_RESERVE_UTILIZATION_BPS: Final[int] = MAX_SAFE_RESERVE_UTILIZATION_BPS  # 9,000

CURVE_INTERPOLATION_MODE: Final[str] = "conservative_piecewise_linear_lower_bound"

# Three strategies compared side-by-side in every (surge_eth, base_fee_gwei) cell.
STRATEGY_INCUMBENT_A: Final[str] = STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
STRATEGY_CANDIDATE_B: Final[str] = "ekubo_plus_curve_wsteth_2tx"
STRATEGY_CANDIDATE_C: Final[str] = "tri_deep_sequential_3tx"
WINNER_NONE_PROFITABLE: Final[str] = "none_profitable"

EVALUATED_STRATEGIES: Final[tuple[str, ...]] = (
    STRATEGY_INCUMBENT_A,
    STRATEGY_CANDIDATE_B,
    STRATEGY_CANDIDATE_C,
)
VALID_BEST_STRATEGIES: Final[frozenset[str]] = frozenset(
    (*EVALUATED_STRATEGIES, WINNER_NONE_PROFITABLE)
)
CURVE_CANDIDATE_STRATEGIES: Final[tuple[str, ...]] = (
    STRATEGY_CANDIDATE_B,
    STRATEGY_CANDIDATE_C,
)

# Deterministic tie-break rank on equal net_profit_wei (higher wins):
# Incumbent A wins ties (0 bytecode cost), then 2-tx B over 3-tx C.
_STRATEGY_TIE_RANK: Final[dict[str, int]] = {
    STRATEGY_INCUMBENT_A: 3,
    STRATEGY_CANDIDATE_B: 2,
    STRATEGY_CANDIDATE_C: 1,
}

# Objective EIP-170 contract bytecode verdicts.
VERDICT_KEEP_EKUBO_UNIV4_2TX_ONLY: Final[str] = "keep_ekubo_univ4_2tx_only"
VERDICT_CONSIDER_CURVE_2TX_SWAP_IN_FUTURE: Final[str] = "consider_curve_2tx_swap_in_future"
VERDICT_CONSIDER_CURVE_3TX_ADAPTER_AFTER_FLUID_FIRSTHOP: Final[str] = (
    "consider_curve_3tx_adapter_after_fluid_firsthop"
)
VERDICT_EVALUATE_CURVE_ADAPTER_BYTECODE_BUDGET: Final[str] = (
    "evaluate_curve_adapter_bytecode_budget"
)
VALID_CONTRACT_VERDICTS: Final[frozenset[str]] = frozenset(
    {
        VERDICT_KEEP_EKUBO_UNIV4_2TX_ONLY,
        VERDICT_CONSIDER_CURVE_2TX_SWAP_IN_FUTURE,
        VERDICT_CONSIDER_CURVE_3TX_ADAPTER_AFTER_FLUID_FIRSTHOP,
        VERDICT_EVALUATE_CURVE_ADAPTER_BYTECODE_BUDGET,
    }
)

# Infeasible reason codes.
REASON_CURVE_NO_SAFE_KNOTS: Final[str] = "curve_pool_no_safe_quoted_knots"
REASON_EKUBO_FIRST_HOP_EXHAUSTED: Final[str] = "ekubo_first_hop_depth_exhausted"

# Bottleneck utilization threshold (95% of verified tick-capped Ekubo ETH/wstETH depth).
_BOTTLENECK_UTILIZATION_BPS: Final[int] = 9_500

# Maximum byte budget bounds (EIP-170 Spurious Dragon limit = 24,576 B).
_EIP170_MAX_CONTRACT_BYTES: Final[int] = 24_576

# Normalization keys matching reth_dual_deep_whale.py.
_EKUBO_WSTETH_INT_KEYS: Final[frozenset[str]] = frozenset(
    {"liquidity", "sqrt_ratio_raw", "fixed_sqrt_ratio_x128", "fee_u64", "tick_spacing"}
)
_UNIV4_WSTETH_INT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "liquidity",
        "sqrt_price_x96",
        "lp_fee_pips",
        "fee_pips",
        "lp_fee",
        "protocol_fee",
        "swap_fee_pips",
        "tick_spacing",
    }
)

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

# Exact JSON schema keysets enforced fail-closed by verify_reth_tri_deep_curve_eval_report.
_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "disclaimer",
        "provenance",
        "parameters",
        "curve_ladder_model",
        "capacity_diagnostics",
        "per_surge_results",
        "eip170_verdict",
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
        "chain_id",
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
        "effective_exchange_rate_wad",
        "exchange_rate_overridden",
        "exchange_rate_drift_curve_vs_cl_wei",
        "same_block_cl_and_wsteth",
        "same_block_all_three",
        "block_drift_wsteth_vs_cl",
        "block_drift_curve_vs_cl",
        "block_drift_curve_vs_wsteth",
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
        "incumbent_2tx_base_gas",
        "candidate_b_2tx_base_gas",
        "candidate_c_3tx_base_gas",
        "ekubo_per_crossed_tick_gas",
        "wsteth_per_crossed_tick_gas",
        "min_dual_leg_reth_wei",
        "bribe_share_bps",
        "split_grid_steps",
        "min_net_profit_wei",
        "max_safe_reserve_utilization_bps",
        "min_net_gain_wei_threshold",
        "verdict_min_surge_eth_wei",
        "verdict_reference_base_fee_wei",
        "eip170_executor_remaining_bytes",
        "estimated_curve_adapter_bytecode_bytes",
        "projected_post_adapter_margin_bytes",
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

_CAPACITY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "max_surge_deposit_eth_wei",
        "max_surge_burnable_reth_wei",
        "ekubo_direct_max_fillable_reth_wei",
        "univ4_wsteth_reth_max_fillable_reth_wei",
        "wsteth_two_hop_max_fillable_reth_wei",
        "curve_safe_max_reth_wei",
        "curve_two_hop_max_fillable_reth_wei",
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
        "candidate_b_gain_vs_incumbent_wei",
        "candidate_c_gain_vs_incumbent_wei",
        "best_curve_strategy",
        "best_curve_gain_vs_incumbent_wei",
        "best_curve_gain_bps_of_incumbent",
        "shared_first_hop_marginal_slippage_wei",
        "ekubo_first_hop_bottleneck_hit",
    }
)

_STRATEGY_ENTRY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "strategy",
        "tx_count",
        "uses_curve_adapter",
        "shares_ekubo_first_hop",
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
        "shared_first_hop_eth_in_wei",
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

_EIP170_VERDICT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "curve_adapter_contract_verdict",
        "eip170_executor_remaining_bytes",
        "estimated_curve_adapter_bytecode_bytes",
        "projected_post_adapter_margin_bytes",
        "min_net_gain_wei_threshold",
        "verdict_min_surge_eth_wei",
        "verdict_reference_base_fee_wei",
        "qualifying_cell_count",
        "qualifying_max_candidate_b_gain_wei",
        "qualifying_max_candidate_c_gain_wei",
        "qualifying_max_best_curve_gain_wei",
        "qualifying_max_c_unshared_potential_wei",
        "qualifying_any_ekubo_first_hop_bottleneck",
        "bytecode_margin_protected",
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
        "none_profitable_count",
        "cells_candidate_b_beats_incumbent",
        "cells_candidate_c_beats_incumbent",
        "cells_any_curve_beats_incumbent",
        "cells_ekubo_first_hop_bottleneck_hit",
        "max_candidate_b_gain_vs_incumbent_wei",
        "max_candidate_c_gain_vs_incumbent_wei",
        "max_best_curve_gain_vs_incumbent_wei",
        "max_best_curve_gain_bps_of_incumbent",
        "max_shared_first_hop_marginal_slippage_wei",
        "first_surge_curve_beats_incumbent_eth_wei",
        "same_block_all_three",
        "block_drift_curve_vs_cl",
        "curve_adapter_contract_verdict",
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


def _decimal_int(
    value: object,
    name: str,
    *,
    low: int | None = 0,
    high: int | None = None,
    signed: bool = False,
) -> int:
    if type(value) is int:
        parsed = value
    elif type(value) is str:
        pattern = _SIGNED_DEC_RE if signed else _NONNEG_DEC_RE
        if pattern.fullmatch(value) is None:
            raise ValueError(f"{name} must be a canonical base-10 integer string")
        parsed = int(value, 10)
    else:
        raise TypeError(f"{name} must be an int or base-10 integer string")
    return _strict_int(parsed, name, low=low, high=high)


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


def compute_eval_binding_sha256(
    *,
    chain_id: int,
    cl_probe_report_sha256: str,
    wsteth_pools_report_sha256: str,
    curve_venues_report_sha256: str,
    cl_probe_block_number: int,
    wsteth_pools_block_number: int,
    curve_venues_block_number: int,
    target_curve_pool_key: str,
    effective_exchange_rate_wad: int,
) -> str:
    """Compute canonical provenance binding SHA-256 across all three pinned inputs."""
    payload = {
        "schema": TRI_DEEP_CURVE_EVAL_SCHEMA,
        "chain_id": chain_id,
        "cl_probe_report_sha256": cl_probe_report_sha256,
        "wsteth_pools_report_sha256": wsteth_pools_report_sha256,
        "curve_venues_report_sha256": curve_venues_report_sha256,
        "cl_probe_block_number": cl_probe_block_number,
        "wsteth_pools_block_number": wsteth_pools_block_number,
        "curve_venues_block_number": curve_venues_block_number,
        "target_curve_pool_key": target_curve_pool_key,
        "effective_exchange_rate_wad": str(effective_exchange_rate_wad),
    }
    return sha256_hex(canonical_json(payload))


# ---------------------------------------------------------------------------
# Strictly conservative piecewise-linear Curve ladder oracle (ZERO extrapolation)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CurveLadderKnot:
    """One verified safe ladder knot on a Curve ``wstETH -> rETH`` pool."""

    size_eth: int
    wsteth_in_wei: int
    reth_out_wei: int
    reserve_utilization_bps: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "size_eth": self.size_eth,
            "wsteth_in_wei": str(self.wsteth_in_wei),
            "reth_out_wei": str(self.reth_out_wei),
            "reserve_utilization_bps": self.reserve_utilization_bps,
        }


class CurveLadderOracle:
    """Strictly conservative piecewise-linear Curve ``wstETH -> rETH`` oracle.

    Constructed exclusively from ``(0, 0)`` and verified safe quoted ladder knots
    ``(wsteth_in_wei, reth_out_wei)`` capped at ``max_safe_size_eth`` and
    ``<= max_safe_reserve_utilization_bps`` (default 90%).

    - Exact-in (``wstETH -> rETH``): piecewise-linear secant chord with floor division,
      yielding a conservative lower bound on ``reth_out_wei`` for concave AMM curves.
    - Exact-out (``rETH -> required wstETH``): exact inverse of the secant chord with
      ceiling division, yielding a conservative upper bound on required ``wsteth_in_wei``
      so ``quote_exact_in(quote_exact_out(r)) >= r`` for every integer ``1 <= r <= max_reth``.
    - NEVER extrapolates beyond the highest safe quoted knot: any query above
      ``max_safe_reth_out_wei`` (or ``max_safe_wsteth_in_wei``) returns ``None``.
    """

    def __init__(
        self,
        *,
        pool_key: str,
        pool_address: str,
        pool_type: str,
        get_dy_abi: str,
        reth_reserve_wei: int,
        max_safe_reserve_utilization_bps: int,
        max_safe_size_eth: int | None,
        safe_knots: Sequence[CurveLadderKnot],
    ) -> None:
        self.pool_key = pool_key
        self.pool_address = pool_address
        self.pool_type = pool_type
        self.get_dy_abi = get_dy_abi
        self.reth_reserve_wei = _strict_int(
            reth_reserve_wei, "reth_reserve_wei", low=0, high=UINT256_MAX
        )
        self.max_safe_reserve_utilization_bps = _strict_int(
            max_safe_reserve_utilization_bps,
            "max_safe_reserve_utilization_bps",
            low=1,
            high=MAX_SAFE_RESERVE_UTILIZATION_BPS,
        )
        self.max_safe_reth_by_reserve_wei = (
            self.reth_reserve_wei * self.max_safe_reserve_utilization_bps
        ) // BPS_SCALE

        origin = CurveLadderKnot(
            size_eth=0,
            wsteth_in_wei=0,
            reth_out_wei=0,
            reserve_utilization_bps=0,
        )
        checked_knots: list[CurveLadderKnot] = [origin]
        prev_size = 0
        prev_w = 0
        prev_r = 0
        for knot in safe_knots:
            if knot.size_eth <= prev_size:
                raise ValueError("Curve ladder knots must have strictly increasing size_eth")
            if knot.wsteth_in_wei <= prev_w:
                raise ValueError("Curve ladder knots must have strictly increasing wsteth_in_wei")
            if knot.reth_out_wei <= prev_r:
                raise ValueError("Curve ladder knots must have strictly increasing reth_out_wei")
            if knot.reth_out_wei > self.max_safe_reth_by_reserve_wei:
                raise ValueError("Curve ladder knot exceeds max_safe_reth_by_reserve_wei cap")
            if knot.reserve_utilization_bps > self.max_safe_reserve_utilization_bps:
                raise ValueError("Curve ladder knot exceeds max_safe_reserve_utilization_bps")
            checked_knots.append(knot)
            prev_size = knot.size_eth
            prev_w = knot.wsteth_in_wei
            prev_r = knot.reth_out_wei

        self.knots: tuple[CurveLadderKnot, ...] = tuple(checked_knots)
        self.safe_knot_count = len(self.knots) - 1
        self.max_safe_size_eth: int | None = (
            None if self.safe_knot_count == 0 else self.knots[-1].size_eth
        )
        if (
            max_safe_size_eth is not None
            and self.max_safe_size_eth is not None
            and self.max_safe_size_eth > max_safe_size_eth
        ):
            raise ValueError("highest safe knot size_eth exceeds pool max_safe_size_eth")
        self._w_points: tuple[int, ...] = tuple(k.wsteth_in_wei for k in self.knots)
        self._r_points: tuple[int, ...] = tuple(k.reth_out_wei for k in self.knots)
        self.max_safe_wsteth_in_wei = self._w_points[-1]
        self.max_safe_reth_out_wei = self._r_points[-1]

    @property
    def safe_reth_knot_values(self) -> tuple[int, ...]:
        """Return strictly positive safe knot ``reth_out_wei`` values in ascending order."""
        return self._r_points[1:]

    def quote_exact_in(self, wsteth_in_wei: int) -> int | None:
        """Strictly conservative floor lower bound on ``reth_out_wei`` for ``wsteth_in_wei``."""
        w = _strict_int(wsteth_in_wei, "wsteth_in_wei", low=0, high=UINT256_MAX)
        if w <= 0 or w > self.max_safe_wsteth_in_wei or self.safe_knot_count == 0:
            return None
        idx = bisect_left(self._w_points, w)
        if self._w_points[idx] == w:
            return self._r_points[idx]
        w0 = self._w_points[idx - 1]
        w1 = self._w_points[idx]
        r0 = self._r_points[idx - 1]
        r1 = self._r_points[idx]
        return r0 + ((w - w0) * (r1 - r0)) // (w1 - w0)

    def quote_exact_out(self, reth_out_wei: int) -> int | None:
        """Strictly conservative ceil upper bound on ``wsteth_in_wei`` for ``reth_out_wei``."""
        r = _strict_int(reth_out_wei, "reth_out_wei", low=0, high=UINT256_MAX)
        if r <= 0 or r > self.max_safe_reth_out_wei or self.safe_knot_count == 0:
            return None
        idx = bisect_left(self._r_points, r)
        if self._r_points[idx] == r:
            return self._w_points[idx]
        r0 = self._r_points[idx - 1]
        r1 = self._r_points[idx]
        w0 = self._w_points[idx - 1]
        w1 = self._w_points[idx]
        return w0 + _ceil_div((r - r0) * (w1 - w0), r1 - r0)

    def to_model_dict(self) -> dict[str, Any]:
        return {
            "pool_key": self.pool_key,
            "pool_address": self.pool_address,
            "interpolation_mode": CURVE_INTERPOLATION_MODE,
            "extrapolation_permitted": False,
            "reth_reserve_wei": str(self.reth_reserve_wei),
            "max_safe_reserve_utilization_bps": self.max_safe_reserve_utilization_bps,
            "max_safe_reth_by_reserve_wei": str(self.max_safe_reth_by_reserve_wei),
            "max_safe_size_eth": self.max_safe_size_eth,
            "safe_knot_count": self.safe_knot_count,
            "highest_safe_knot_wsteth_in_wei": str(self.max_safe_wsteth_in_wei),
            "highest_safe_knot_reth_out_wei": str(self.max_safe_reth_out_wei),
            "knots": [k.to_dict() for k in self.knots],
        }


def _extract_curve_ladder_oracle(
    curve_venues_report: Mapping[str, Any],
    *,
    target_curve_pool_key: str,
    max_safe_reserve_utilization_bps: int,
) -> tuple[CurveLadderOracle, dict[str, Any]]:
    """Fail-closed verify ``oasis.reth-curve-venues-probe.v1`` & extract target Curve ladder."""
    raw = _require_mapping(curve_venues_report, "curve_venues")
    if not verify_reth_curve_venues_probe_report(raw):
        raise ValueError("curve_venues failed verify_reth_curve_venues_probe_report")

    prov = raw["provenance"]
    params = raw["parameters"]
    rates = raw["protocol_rates"]
    decision = raw["adapter_decision"]
    probe_max_util_bps = int(params["max_safe_reserve_utilization_bps"])
    effective_max_util_bps = min(max_safe_reserve_utilization_bps, probe_max_util_bps)

    target_pool: Mapping[str, Any] | None = None
    for pool in raw["pools"]:
        if pool["pool_key"] == target_curve_pool_key:
            target_pool = pool
            break
    if target_pool is None:
        raise ValueError(f"curve_venues does not contain pool_key {target_curve_pool_key!r}")
    if target_pool["leg_role"] != ROLE_SECOND_LEG_WSTETH_RETH:
        raise ValueError(
            f"target Curve pool {target_curve_pool_key!r} must have leg_role "
            f"{ROLE_SECOND_LEG_WSTETH_RETH!r}"
        )
    if target_pool["input_symbol"] != "wstETH":
        raise ValueError(f"target Curve pool {target_curve_pool_key!r} must take wstETH input")

    reth_reserve_wei = int(target_pool["reth_reserve_wei"], 10)
    max_safe_reth_by_reserve_wei = (reth_reserve_wei * effective_max_util_bps) // BPS_SCALE
    raw_max_safe_size = target_pool["max_safe_size_eth"]
    pool_max_safe_size_eth: int | None = (
        None if raw_max_safe_size is None else int(raw_max_safe_size)
    )

    safe_knots: list[CurveLadderKnot] = []
    if pool_max_safe_size_eth is not None and reth_reserve_wei > 0:
        for row in target_pool["quotes"]:
            size_eth = int(row["size_eth"])
            if size_eth > pool_max_safe_size_eth:
                continue
            if row["quotable"] is not True or row["reserve_exhausted_gt_90pct"] is not False:
                continue
            raw_in = row["input_amount_wei"]
            raw_out = row["reth_out_wei"]
            if raw_in is None or raw_out is None:
                continue
            w_in = int(raw_in, 10)
            r_out = int(raw_out, 10)
            if w_in <= 0 or r_out <= 0:
                continue
            util_bps = (r_out * BPS_SCALE) // reth_reserve_wei
            if r_out > max_safe_reth_by_reserve_wei or util_bps > effective_max_util_bps:
                continue
            safe_knots.append(
                CurveLadderKnot(
                    size_eth=size_eth,
                    wsteth_in_wei=w_in,
                    reth_out_wei=r_out,
                    reserve_utilization_bps=util_bps,
                )
            )

    oracle = CurveLadderOracle(
        pool_key=str(target_pool["pool_key"]),
        pool_address=str(target_pool["address"]),
        pool_type=str(target_pool["pool_type"]),
        get_dy_abi=str(target_pool["get_dy_abi"]),
        reth_reserve_wei=reth_reserve_wei,
        max_safe_reserve_utilization_bps=effective_max_util_bps,
        max_safe_size_eth=pool_max_safe_size_eth,
        safe_knots=safe_knots,
    )
    meta = {
        "block_number": int(prov["block_number"]),
        "block_hash": str(prov["block_hash"]),
        "report_sha256": str(raw["report_sha256"]),
        "probe_binding_sha256": str(prov["probe_binding_sha256"]),
        "reth_exchange_rate_wad": int(rates["reth_exchange_rate_wad"], 10),
        "steth_per_token_wad": (
            None if rates["steth_per_token_wad"] is None else int(rates["steth_per_token_wad"], 10)
        ),
        "adapter_verdict": str(decision["adapter_verdict"]),
    }
    return oracle, meta


# ---------------------------------------------------------------------------
# Verified wstETH multi-tick pool decomposition & shared first-hop oracles
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _VerifiedWstethPools:
    oracle: WstethDeepOracle
    block_number: int
    block_hash: str
    report_sha256: str
    max_ticks_per_pool: int
    ekubo_pool: Mapping[str, Any]
    ekubo_ticks: tuple[dict[str, Any], ...]
    v4_pools: tuple[dict[str, Any], ...]
    v4_ticks_by_pool: Mapping[str, tuple[dict[str, Any], ...]]


def _normalize_pool_state(
    raw_pool: Mapping[str, Any],
    *,
    is_ekubo: bool,
) -> dict[str, Any]:
    pool = dict(raw_pool)
    keys = _EKUBO_WSTETH_INT_KEYS if is_ekubo else _UNIV4_WSTETH_INT_KEYS
    for key in keys:
        if key in pool and pool[key] is not None:
            pool[key] = _decimal_int(pool[key], f"pool.{key}", low=0)
    if "tick" in pool and pool["tick"] is not None:
        pool["tick"] = _decimal_int(pool["tick"], "pool.tick", low=None, signed=True)
    return pool


def _normalize_ticks(raw_ticks: Sequence[Mapping[str, Any]] | None) -> tuple[dict[str, Any], ...]:
    if not raw_ticks:
        return ()
    out: list[dict[str, Any]] = []
    for entry in raw_ticks:
        item = dict(entry)
        item["tick"] = _strict_int(item.get("tick"), "tick.tick")
        item["liquidity_net"] = _decimal_int(
            item.get("liquidity_net"), "tick.liquidity_net", low=None, signed=True
        )
        if "liquidity_gross" in item and item["liquidity_gross"] is not None:
            item["liquidity_gross"] = _decimal_int(
                item["liquidity_gross"], "tick.liquidity_gross", low=0
            )
        out.append(item)
    return tuple(out)


def _extract_verified_wsteth_pools(
    wsteth_pools_doc: Mapping[str, Any],
    *,
    verify_report_sha256: bool,
) -> _VerifiedWstethPools:
    """Fail-closed verify ``oasis.reth-wsteth-pools-snapshot.v1`` and expose Leg 1 & Leg 2."""
    raw = _require_mapping(wsteth_pools_doc, "wsteth_pools")
    oracle = parse_wsteth_pools_snapshot(raw, verify_report_sha256=verify_report_sha256)

    block_number = _strict_int(
        raw.get("block_number"),
        "wsteth_pools.block_number",
        low=1,
        high=UINT64_MAX,
    )
    block_hash = raw.get("block_hash")
    if not _is_lower_hash32(block_hash):
        raise ValueError("wsteth_pools.block_hash must be a non-zero lowercase 32-byte hash")
    max_ticks = _strict_int(
        raw.get("max_ticks_per_pool", MAX_TICKS_PER_POOL),
        "wsteth_pools.max_ticks_per_pool",
        low=MIN_TICKS_PER_POOL,
        high=MAX_TICKS_PER_POOL,
    )

    ek_pool = _normalize_pool_state(
        _require_mapping(raw.get("ekubo_eth_wsteth_pool"), "wsteth_pools.ekubo_eth_wsteth_pool"),
        is_ekubo=True,
    )
    ek_ticks = _normalize_ticks(raw.get("ekubo_eth_wsteth_ticks"))

    v4_pools: list[dict[str, Any]] = []
    v4_ticks_by_pool: dict[str, tuple[dict[str, Any], ...]] = {}
    if raw.get("univ4_wsteth_reth_pool") is not None:
        v4_single = _normalize_pool_state(
            _require_mapping(raw["univ4_wsteth_reth_pool"], "wsteth_pools.univ4_wsteth_reth_pool"),
            is_ekubo=False,
        )
        pid = str(v4_single["pool_id"])
        v4_pools.append(v4_single)
        v4_ticks_by_pool[pid] = _normalize_ticks(raw.get("univ4_wsteth_reth_ticks"))
    else:
        v4_pools.extend(
            _normalize_pool_state(item, is_ekubo=False) for item in raw["univ4_wsteth_reth_pools"]
        )
        raw_tmap = raw.get("univ4_wsteth_reth_ticks_by_pool") or {}
        for pid, raw_t in raw_tmap.items():
            v4_ticks_by_pool[str(pid)] = _normalize_ticks(raw_t)

    # Sort v4_pools deterministically by canonical pool_id for tie-break stability.
    v4_pools.sort(key=lambda p: str(p["pool_id"]))

    return _VerifiedWstethPools(
        oracle=oracle,
        block_number=block_number,
        block_hash=str(block_hash),
        report_sha256=oracle.source_sha256,
        max_ticks_per_pool=max_ticks,
        ekubo_pool=ek_pool,
        ekubo_ticks=ek_ticks,
        v4_pools=tuple(v4_pools),
        v4_ticks_by_pool=v4_ticks_by_pool,
    )


@dataclass(frozen=True, slots=True)
class _EkuboFirstHopQuote:
    wsteth_out_wei: int
    eth_in_wei: int
    ticks_crossed: int


class _EkuboWstethFirstHopOracle:
    """Memoized exact-output oracle for shared Leg 1 ``Ekubo ETH -> wstETH``."""

    def __init__(
        self,
        ekubo_pool: Mapping[str, Any],
        ekubo_ticks: Sequence[Mapping[str, Any]],
        *,
        max_ticks: int,
    ) -> None:
        self._pool = ekubo_pool
        self._ticks = tuple(ekubo_ticks)
        self._max_ticks = max_ticks
        self._cache: dict[int, _EkuboFirstHopQuote | None] = {}

    def quote_exact_out(self, wsteth_out_wei: int) -> _EkuboFirstHopQuote | None:
        w = _strict_int(wsteth_out_wei, "wsteth_out_wei", low=1, high=UINT256_MAX)
        if w not in self._cache:
            res = quote_ekubo_eth_wsteth_exact_out(
                self._pool,
                self._ticks,
                w,
                max_ticks=self._max_ticks,
            )
            if res.get("status") == "quoted" and type(res.get("eth_in_wei")) is int:
                raw_ticks = res.get("ticks_crossed", 0)
                ticks = raw_ticks if type(raw_ticks) is int and raw_ticks >= 0 else 0
                self._cache[w] = _EkuboFirstHopQuote(
                    wsteth_out_wei=w,
                    eth_in_wei=int(res["eth_in_wei"]),
                    ticks_crossed=ticks,
                )
            else:
                self._cache[w] = None
        return self._cache[w]

    def max_fillable_up_to(self, cap_wsteth_wei: int) -> tuple[int, bool]:
        """Return ``(max_fillable_wsteth_wei, hit_tick_cap)`` via exact integer bisection."""
        cap = _strict_int(cap_wsteth_wei, "cap_wsteth_wei", low=1, high=UINT256_MAX)
        if self.quote_exact_out(cap) is not None:
            return cap, False
        if self.quote_exact_out(1) is None:
            return 0, True
        lo = 1
        hi = cap
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if self.quote_exact_out(mid) is not None:
                lo = mid
            else:
                hi = mid
        return lo, True


@dataclass(frozen=True, slots=True)
class _UniV4SecondLegQuote:
    reth_out_wei: int
    wsteth_in_wei: int
    pool_id: str
    venue: str
    ticks_crossed: int


class _UniV4SecondLegOracle:
    """Memoized exact-output oracle for Leg 2a ``UniV4 wstETH -> rETH`` across canonical pools."""

    def __init__(
        self,
        v4_pools: Sequence[Mapping[str, Any]],
        v4_ticks_by_pool: Mapping[str, Sequence[Mapping[str, Any]]],
        *,
        max_ticks: int,
    ) -> None:
        self._pools = tuple(v4_pools)
        self._ticks_by_pool = {pid: tuple(t) for pid, t in v4_ticks_by_pool.items()}
        self._max_ticks = max_ticks
        self._cache: dict[int, _UniV4SecondLegQuote | None] = {}
        self._by_venue_cache: dict[tuple[int, str], _UniV4SecondLegQuote | None] = {}

    def quote_exact_out(
        self,
        reth_out_wei: int,
        *,
        venue_filter: str | None = None,
    ) -> _UniV4SecondLegQuote | None:
        out = _strict_int(reth_out_wei, "reth_out_wei", low=1, high=UINT256_MAX)
        if venue_filter is not None:
            key = (out, venue_filter)
            if key not in self._by_venue_cache:
                matched: _UniV4SecondLegQuote | None = None
                for pool in self._pools:
                    if str(pool.get("venue")) != venue_filter:
                        continue
                    pid = str(pool["pool_id"])
                    res = quote_univ4_wsteth_reth_exact_out(
                        pool,
                        self._ticks_by_pool.get(pid, ()),
                        out,
                        max_ticks=self._max_ticks,
                    )
                    if res.get("status") == "quoted" and type(res.get("wsteth_in_wei")) is int:
                        matched = _UniV4SecondLegQuote(
                            reth_out_wei=out,
                            wsteth_in_wei=int(res["wsteth_in_wei"]),
                            pool_id=pid,
                            venue=str(res["venue"]),
                            ticks_crossed=int(res["ticks_crossed"]),
                        )
                    break
                self._by_venue_cache[key] = matched
            return self._by_venue_cache[key]

        if out not in self._cache:
            best: _UniV4SecondLegQuote | None = None
            for pool in self._pools:
                pid = str(pool["pool_id"])
                res = quote_univ4_wsteth_reth_exact_out(
                    pool,
                    self._ticks_by_pool.get(pid, ()),
                    out,
                    max_ticks=self._max_ticks,
                )
                if res.get("status") != "quoted" or type(res.get("wsteth_in_wei")) is not int:
                    continue
                cand = _UniV4SecondLegQuote(
                    reth_out_wei=out,
                    wsteth_in_wei=int(res["wsteth_in_wei"]),
                    pool_id=pid,
                    venue=str(res["venue"]),
                    ticks_crossed=int(res["ticks_crossed"]),
                )
                if best is None or (cand.wsteth_in_wei, cand.pool_id) < (
                    best.wsteth_in_wei,
                    best.pool_id,
                ):
                    best = cand
            self._cache[out] = best
        return self._cache[out]

    def max_fillable_up_to(self, cap_reth_wei: int) -> int:
        cap = _strict_int(cap_reth_wei, "cap_reth_wei", low=1, high=UINT256_MAX)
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


@dataclass(frozen=True, slots=True)
class _CurveTwoHopQuote:
    reth_out_wei: int
    wsteth_in_wei: int
    eth_in_wei: int
    ekubo_wsteth_ticks_crossed: int


class _CurveTwoHopOracle:
    """Memoized exact-output oracle for ``Ekubo ETH/wstETH -> Curve wstETH/rETH`` (2-hop)."""

    def __init__(
        self,
        ekubo_first_hop: _EkuboWstethFirstHopOracle,
        curve_ladder: CurveLadderOracle,
    ) -> None:
        self._first_hop = ekubo_first_hop
        self._curve = curve_ladder
        self._cache: dict[int, _CurveTwoHopQuote | None] = {}

    def quote_exact_out(self, reth_out_wei: int) -> _CurveTwoHopQuote | None:
        out = _strict_int(reth_out_wei, "reth_out_wei", low=1, high=UINT256_MAX)
        if out not in self._cache:
            w_in = self._curve.quote_exact_out(out)
            if w_in is None:
                self._cache[out] = None
            else:
                ek_q = self._first_hop.quote_exact_out(w_in)
                if ek_q is None:
                    self._cache[out] = None
                else:
                    self._cache[out] = _CurveTwoHopQuote(
                        reth_out_wei=out,
                        wsteth_in_wei=w_in,
                        eth_in_wei=ek_q.eth_in_wei,
                        ekubo_wsteth_ticks_crossed=ek_q.ticks_crossed,
                    )
        return self._cache[out]

    def max_fillable_up_to(self, cap_reth_wei: int) -> int:
        cap = min(
            _strict_int(cap_reth_wei, "cap_reth_wei", low=1, high=UINT256_MAX),
            self._curve.max_safe_reth_out_wei,
        )
        if cap <= 0:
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
# Pure-integer allocation representation & exact optimizers (A, B, C)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _TriAllocation:
    feasible: bool
    infeasible_reason: str | None
    ekubo_direct_reth_burned_wei: int
    univ4_reth_burned_wei: int
    curve_reth_burned_wei: int
    ekubo_direct_eth_in_wei: int
    univ4_wsteth_in_wei: int
    curve_wsteth_in_wei: int
    tx2_eth_in_wei: int
    tx3_eth_in_wei: int
    tx3_standalone_eth_in_wei: int
    univ4_leg2_venue: str | None
    curve_leg2_venue: str | None
    eth_redeemed_wei: int
    gross_profit_wei: int
    objective_wei: int
    ekubo_direct_ticks_crossed: int
    ekubo_wsteth_ticks_crossed: int
    univ4_ticks_crossed: int

    @property
    def total_reth_burned_wei(self) -> int:
        return (
            self.ekubo_direct_reth_burned_wei
            + self.univ4_reth_burned_wei
            + self.curve_reth_burned_wei
        )

    @property
    def total_wsteth_first_hop_wei(self) -> int:
        return self.univ4_wsteth_in_wei + self.curve_wsteth_in_wei

    @property
    def shared_first_hop_eth_in_wei(self) -> int:
        return self.tx2_eth_in_wei + self.tx3_eth_in_wei

    @property
    def shared_first_hop_marginal_slippage_wei(self) -> int:
        return self.tx3_eth_in_wei - self.tx3_standalone_eth_in_wei

    @property
    def total_eth_in_wei(self) -> int:
        return self.ekubo_direct_eth_in_wei + self.shared_first_hop_eth_in_wei


def _infeasible_tri(reason: str) -> _TriAllocation:
    return _TriAllocation(
        feasible=False,
        infeasible_reason=reason,
        ekubo_direct_reth_burned_wei=0,
        univ4_reth_burned_wei=0,
        curve_reth_burned_wei=0,
        ekubo_direct_eth_in_wei=0,
        univ4_wsteth_in_wei=0,
        curve_wsteth_in_wei=0,
        tx2_eth_in_wei=0,
        tx3_eth_in_wei=0,
        tx3_standalone_eth_in_wei=0,
        univ4_leg2_venue=None,
        curve_leg2_venue=None,
        eth_redeemed_wei=0,
        gross_profit_wei=0,
        objective_wei=0,
        ekubo_direct_ticks_crossed=0,
        ekubo_wsteth_ticks_crossed=0,
        univ4_ticks_crossed=0,
    )


def _tri_rank(alloc: _TriAllocation) -> tuple[int, int, int, int]:
    """Deterministic ranking: max objective_wei, smaller total volume, larger Ekubo, larger V4."""
    return (
        alloc.objective_wei,
        -alloc.total_reth_burned_wei,
        alloc.ekubo_direct_reth_burned_wei,
        alloc.univ4_reth_burned_wei,
    )


def _solve_incumbent_a_dual_2tx(
    *,
    ekubo_direct: _EkuboDirectOracle,
    wsteth_deep: WstethDeepOracle,
    ekubo_first_hop: _EkuboWstethFirstHopOracle,
    v4_second_leg: _UniV4SecondLegOracle,
    max_burnable_reth_wei: int,
    ekubo_max_fillable_wei: int,
    wsteth_max_fillable_wei: int,
    exchange_rate_wad: int,
    grid_steps: int,
    ekubo_per_crossed_tick_gas: int,
    wsteth_per_crossed_tick_gas: int,
    base_fee_wei: int,
    min_dual_leg_reth_wei: int,
) -> tuple[_TriAllocation, int]:
    """Solve Incumbent A using canonical ``reth_dual_deep_whale`` exact optimizers."""
    ek_single = _optimize_ekubo_single(
        ekubo_direct,
        max_burnable_reth_wei=max_burnable_reth_wei,
        ekubo_max_fillable_wei=ekubo_max_fillable_wei,
        exchange_rate_wad=exchange_rate_wad,
        grid_steps=grid_steps,
        ekubo_per_crossed_tick_gas=ekubo_per_crossed_tick_gas,
        base_fee_wei=base_fee_wei,
    )
    ws_single = _optimize_wsteth_single(
        wsteth_deep,
        max_burnable_reth_wei=max_burnable_reth_wei,
        wsteth_max_fillable_wei=wsteth_max_fillable_wei,
        exchange_rate_wad=exchange_rate_wad,
        grid_steps=grid_steps,
        wsteth_per_crossed_tick_gas=wsteth_per_crossed_tick_gas,
        base_fee_wei=base_fee_wei,
    )
    raw = _optimize_dual_disjoint_split(
        ekubo_direct,
        wsteth_deep,
        max_burnable_reth_wei=max_burnable_reth_wei,
        ekubo_max_fillable_wei=ekubo_max_fillable_wei,
        wsteth_max_fillable_wei=wsteth_max_fillable_wei,
        ekubo_single_opt=ek_single,
        wsteth_single_opt=ws_single,
        exchange_rate_wad=exchange_rate_wad,
        grid_steps=grid_steps,
        ekubo_per_crossed_tick_gas=ekubo_per_crossed_tick_gas,
        wsteth_per_crossed_tick_gas=wsteth_per_crossed_tick_gas,
        base_fee_wei=base_fee_wei,
        min_dual_leg_reth_wei=min_dual_leg_reth_wei,
    )
    ek_single_opt_reth = ek_single.ekubo_reth_burned_wei if ek_single.feasible else 0
    if not raw.feasible:
        reason = raw.infeasible_reason or "incumbent_dual_infeasible"
        return _infeasible_tri(reason), ek_single_opt_reth

    v4_q = v4_second_leg.quote_exact_out(
        raw.wsteth_reth_burned_wei, venue_filter=raw.wsteth_leg2_venue
    )
    if v4_q is None:
        raise RuntimeError("incumbent UniV4 leg decomposition failed on verified allocation")
    ek_l1 = ekubo_first_hop.quote_exact_out(v4_q.wsteth_in_wei)
    if ek_l1 is None:
        raise RuntimeError("incumbent Ekubo ETH/wstETH leg decomposition failed")
    if ek_l1.eth_in_wei != raw.wsteth_eth_in_wei:
        raise RuntimeError("incumbent ETH/wstETH decomposition mismatch vs WstethDeepOracle")
    if ek_l1.ticks_crossed + v4_q.ticks_crossed != raw.wsteth_ticks_crossed:
        raise RuntimeError("incumbent crossed-tick decomposition mismatch vs WstethDeepOracle")

    alloc = _TriAllocation(
        feasible=True,
        infeasible_reason=None,
        ekubo_direct_reth_burned_wei=raw.ekubo_reth_burned_wei,
        univ4_reth_burned_wei=raw.wsteth_reth_burned_wei,
        curve_reth_burned_wei=0,
        ekubo_direct_eth_in_wei=raw.ekubo_eth_in_wei,
        univ4_wsteth_in_wei=v4_q.wsteth_in_wei,
        curve_wsteth_in_wei=0,
        tx2_eth_in_wei=ek_l1.eth_in_wei,
        tx3_eth_in_wei=0,
        tx3_standalone_eth_in_wei=0,
        univ4_leg2_venue=v4_q.venue,
        curve_leg2_venue=None,
        eth_redeemed_wei=raw.eth_redeemed_wei,
        gross_profit_wei=raw.gross_profit_wei,
        objective_wei=raw.objective_wei,
        ekubo_direct_ticks_crossed=raw.ekubo_ticks_crossed,
        ekubo_wsteth_ticks_crossed=ek_l1.ticks_crossed,
        univ4_ticks_crossed=v4_q.ticks_crossed,
    )
    return alloc, ek_single_opt_reth


def _solve_candidate_b_ekubo_curve_2tx(
    *,
    ekubo_direct: _EkuboDirectOracle,
    curve_two_hop: _CurveTwoHopOracle,
    curve_ladder: CurveLadderOracle,
    max_burnable_reth_wei: int,
    ekubo_max_fillable_wei: int,
    curve_two_hop_max_fillable_wei: int,
    ekubo_single_opt_reth: int,
    exchange_rate_wad: int,
    grid_steps: int,
    ekubo_per_crossed_tick_gas: int,
    wsteth_per_crossed_tick_gas: int,
    base_fee_wei: int,
    min_dual_leg_reth_wei: int,
) -> _TriAllocation:
    """Exact pure-integer 2D disjoint split: Ekubo Direct + Ekubo ETH/wstETH -> Curve."""
    if curve_ladder.safe_knot_count == 0 or curve_ladder.max_safe_reth_out_wei <= 0:
        return _infeasible_tri(REASON_CURVE_NO_SAFE_KNOTS)

    has_floor = min_dual_leg_reth_wei > 0
    min_leg = min_dual_leg_reth_wei if has_floor else 1
    two_min_leg = 2 * min_leg
    if max_burnable_reth_wei < two_min_leg:
        return _infeasible_tri(
            "max_burnable_below_min_dual_leg_floor"
            if has_floor
            else "max_burnable_too_small_for_curve_2tx"
        )
    if ekubo_max_fillable_wei < 1 or curve_two_hop_max_fillable_wei < 1:
        return _infeasible_tri("one_or_both_venues_zero_fillable_depth")
    cap_e = min(max_burnable_reth_wei - min_leg, ekubo_max_fillable_wei)
    cap_c = min(max_burnable_reth_wei - min_leg, curve_two_hop_max_fillable_wei)
    if cap_e < min_leg or cap_c < min_leg:
        return _infeasible_tri("venue_fillable_depth_below_min_dual_leg_floor")

    def _eval_pair(q_e: int, q_c: int) -> _TriAllocation | None:
        if (
            q_e < min_leg
            or q_c < min_leg
            or q_e > cap_e
            or q_c > cap_c
            or q_e + q_c > max_burnable_reth_wei
        ):
            return None
        eq = ekubo_direct.quote_filled(q_e)
        if eq is None:
            return None
        cq = curve_two_hop.quote_exact_out(q_c)
        if cq is None:
            return None
        total_reth = q_e + q_c
        redeemed = (total_reth * exchange_rate_wad) // WAD
        total_eth_in = eq.eth_in_wei + cq.eth_in_wei
        gross = redeemed - total_eth_in
        extra_tick_gas = (
            eq.ticks_crossed * ekubo_per_crossed_tick_gas
            + cq.ekubo_wsteth_ticks_crossed * wsteth_per_crossed_tick_gas
        )
        return _TriAllocation(
            feasible=True,
            infeasible_reason=None,
            ekubo_direct_reth_burned_wei=q_e,
            univ4_reth_burned_wei=0,
            curve_reth_burned_wei=q_c,
            ekubo_direct_eth_in_wei=eq.eth_in_wei,
            univ4_wsteth_in_wei=0,
            curve_wsteth_in_wei=cq.wsteth_in_wei,
            tx2_eth_in_wei=cq.eth_in_wei,
            tx3_eth_in_wei=0,
            tx3_standalone_eth_in_wei=0,
            univ4_leg2_venue=None,
            curve_leg2_venue=curve_ladder.pool_key,
            eth_redeemed_wei=redeemed,
            gross_profit_wei=gross,
            objective_wei=gross - extra_tick_gas * base_fee_wei,
            ekubo_direct_ticks_crossed=eq.ticks_crossed,
            ekubo_wsteth_ticks_crossed=cq.ekubo_wsteth_ticks_crossed,
            univ4_ticks_crossed=0,
        )

    best: _TriAllocation | None = None

    def _consider(cand: _TriAllocation | None) -> None:
        nonlocal best
        if cand is not None and (best is None or _tri_rank(cand) > _tri_rank(best)):
            best = cand

    surplus = max_burnable_reth_wei - two_min_leg
    if surplus == 0:
        only_cand = _eval_pair(min_leg, min_leg)
        return only_cand if only_cand is not None else _infeasible_tri("curve_2tx_no_feasible_pair")

    # Stage 1: Grid + exact Curve knot vertices + boundary seeds.
    e_points_set: set[int] = {min_leg, cap_e}
    c_points_set: set[int] = {min_leg, cap_c}
    step_e = max(1, (cap_e - min_leg) // grid_steps) if cap_e > min_leg else 1
    step_c = max(1, (cap_c - min_leg) // grid_steps) if cap_c > min_leg else 1
    for k in range(1, grid_steps):
        qe = min_leg + k * step_e
        if qe < cap_e:
            e_points_set.add(qe)
        qc = min_leg + k * step_c
        if qc < cap_c:
            c_points_set.add(qc)
    for knot_r in curve_ladder.safe_reth_knot_values:
        if min_leg <= knot_r <= cap_c:
            c_points_set.add(knot_r)
            rem_e = min(cap_e, max_burnable_reth_wei - knot_r)
            if rem_e >= min_leg:
                e_points_set.add(rem_e)
    if ekubo_single_opt_reth > 0:
        pe = max(min_leg, min(cap_e, ekubo_single_opt_reth))
        e_points_set.add(pe)
        rem_c = min(cap_c, max_burnable_reth_wei - pe)
        if rem_c >= min_leg:
            c_points_set.add(rem_c)

    ek_cache: dict[int, tuple[int, int]] = {}
    for qe in sorted(e_points_set):
        eq = ekubo_direct.quote_filled(qe)
        if eq is not None:
            ek_cache[qe] = (eq.eth_in_wei, eq.ticks_crossed)

    c_cache: dict[int, _CurveTwoHopQuote] = {}
    for qc in sorted(c_points_set):
        cq = curve_two_hop.quote_exact_out(qc)
        if cq is not None:
            c_cache[qc] = cq

    best_pair: tuple[int, int] | None = None
    best_grid_rank: tuple[int, int, int] | None = None
    for qe, (ek_eth, ek_ticks) in ek_cache.items():
        for qc, cq in c_cache.items():
            total_q = qe + qc
            if total_q > max_burnable_reth_wei:
                continue
            redeemed = (total_q * exchange_rate_wad) // WAD
            gross = redeemed - ek_eth - cq.eth_in_wei
            extra_gas = (
                ek_ticks * ekubo_per_crossed_tick_gas
                + cq.ekubo_wsteth_ticks_crossed * wsteth_per_crossed_tick_gas
            )
            rank = (gross - extra_gas * base_fee_wei, -total_q, qe)
            if best_grid_rank is None or rank > best_grid_rank:
                best_grid_rank = rank
                best_pair = (qe, qc)

    if best_pair is not None:
        _consider(_eval_pair(best_pair[0], best_pair[1]))
    for qe in ek_cache:
        rem_c = min(cap_c, max_burnable_reth_wei - qe)
        if rem_c >= min_leg:
            _consider(_eval_pair(qe, rem_c))
    for qc in c_cache:
        rem_e = min(cap_e, max_burnable_reth_wei - qc)
        if rem_e >= min_leg:
            _consider(_eval_pair(rem_e, qc))

    if best is None:
        return _infeasible_tri("curve_2tx_no_feasible_pair")

    # Stage 2: Exact pure-integer 2D coordinate & transfer refinement with floor clamping.
    delta = max(1, surplus // (2 * grid_steps))
    min_delta = max(1, surplus // BPS_SCALE)
    for _ in range(128):
        cur_e = best.ekubo_direct_reth_burned_wei
        cur_c = best.curve_reth_burned_wei
        shift_e = min(delta, cur_e - min_leg) if cur_e > min_leg else 0
        shift_c = min(delta, cur_c - min_leg) if cur_c > min_leg else 0
        neighbors: list[tuple[int, int]] = [
            (cur_e + delta, cur_c),
            (cur_e, cur_c + delta),
            (cur_e, min(cap_c, max_burnable_reth_wei - cur_e)),
            (min(cap_e, max_burnable_reth_wei - cur_c), cur_c),
        ]
        if shift_e > 0:
            neighbors.append((cur_e - shift_e, cur_c))
            neighbors.append((cur_e - shift_e, cur_c + shift_e))
        if shift_c > 0:
            neighbors.append((cur_e, cur_c - shift_c))
            neighbors.append((cur_e + shift_c, cur_c - shift_c))
        improved = False
        for n_e, n_c in neighbors:
            if n_e == cur_e and n_c == cur_c:
                continue
            cand = _eval_pair(n_e, n_c)
            if cand is not None and _tri_rank(cand) > _tri_rank(best):
                best = cand
                improved = True
        if improved:
            continue
        if delta <= min_delta:
            break
        delta = max(min_delta, delta // 2)

    return best


def _optimize_min_combined_wsteth_split(
    *,
    v4_second_leg: _UniV4SecondLegOracle,
    curve_ladder: CurveLadderOracle,
    total_ws_reth: int,
    min_leg: int,
    cap_v4: int,
    cap_c: int,
) -> tuple[int, int, int] | None:
    """Find ``(q_v4, q_c, W_v4 + W_curve)`` minimizing combined ``wstETH`` demand."""
    lo_c = max(min_leg, total_ws_reth - cap_v4)
    hi_c = min(cap_c, total_ws_reth - min_leg)
    if lo_c > hi_c:
        return None

    def _eval_c(q_c: int) -> tuple[int, int, int] | None:
        q_v4 = total_ws_reth - q_c
        if q_v4 < min_leg or q_v4 > cap_v4 or q_c < min_leg or q_c > cap_c:
            return None
        w_c = curve_ladder.quote_exact_out(q_c)
        if w_c is None:
            return None
        v4_q = v4_second_leg.quote_exact_out(q_v4)
        if v4_q is None:
            return None
        return (q_v4, q_c, v4_q.wsteth_in_wei + w_c)

    best: tuple[int, int, int] | None = None

    def _consider(res: tuple[int, int, int] | None) -> None:
        nonlocal best
        if res is None:
            return
        if best is None or (res[2], -res[0]) < (best[2], -best[0]):
            best = res

    # Always test endpoints and every Curve knot inside [lo_c, hi_c].
    seed_cs: list[int] = [lo_c, hi_c]
    seed_cs.extend(knot_r for knot_r in curve_ladder.safe_reth_knot_values if lo_c < knot_r < hi_c)
    seed_cs = sorted(set(seed_cs))
    for sc in seed_cs:
        _consider(_eval_c(sc))

    # Ternary search within each piecewise-linear Curve segment inside [lo_c, hi_c].
    tol = max(1, (hi_c - lo_c) // BPS_SCALE)
    for seg_lo, seg_hi in pairwise(seed_cs):
        a = seg_lo
        b = seg_hi
        while b - a > tol:
            m1 = a + (b - a) // 3
            m2 = b - (b - a) // 3
            r1 = _eval_c(m1)
            r2 = _eval_c(m2)
            _consider(r1)
            _consider(r2)
            if r1 is None and r2 is None:
                break
            if r2 is None or (r1 is not None and r1[2] <= r2[2]):
                b = m2
            else:
                a = m1
        _consider(_eval_c((a + b) // 2))

    return best


def _solve_candidate_c_tri_deep_3tx(
    *,
    ekubo_direct: _EkuboDirectOracle,
    ekubo_first_hop: _EkuboWstethFirstHopOracle,
    v4_second_leg: _UniV4SecondLegOracle,
    curve_ladder: CurveLadderOracle,
    max_burnable_reth_wei: int,
    ekubo_max_fillable_wei: int,
    v4_max_fillable_wei: int,
    ekubo_eth_wsteth_max_fillable_wsteth_wei: int,
    ekubo_eth_wsteth_hit_tick_cap: bool,
    incumbent_a: _TriAllocation,
    candidate_b: _TriAllocation,
    ekubo_single_opt_reth: int,
    exchange_rate_wad: int,
    grid_steps: int,
    ekubo_per_crossed_tick_gas: int,
    wsteth_per_crossed_tick_gas: int,
    base_fee_wei: int,
    min_dual_leg_reth_wei: int,
) -> tuple[_TriAllocation, bool]:
    """Exact shared-pool 3-tx optimizer: Ekubo Direct + (UniV4 & Curve sharing Ekubo ETH/wstETH).

    Returns ``(allocation, ekubo_first_hop_bottleneck_hit)``.
    """
    if curve_ladder.safe_knot_count == 0 or curve_ladder.max_safe_reth_out_wei <= 0:
        return _infeasible_tri(REASON_CURVE_NO_SAFE_KNOTS), False

    has_floor = min_dual_leg_reth_wei > 0
    min_leg = min_dual_leg_reth_wei if has_floor else 1
    three_min_leg = 3 * min_leg
    if max_burnable_reth_wei < three_min_leg:
        return (
            _infeasible_tri(
                "max_burnable_below_min_tri_leg_floor"
                if has_floor
                else "max_burnable_too_small_for_tri_split"
            ),
            False,
        )

    cap_e = min(max_burnable_reth_wei - 2 * min_leg, ekubo_max_fillable_wei)
    cap_v4 = min(max_burnable_reth_wei - 2 * min_leg, v4_max_fillable_wei)
    cap_c = min(max_burnable_reth_wei - 2 * min_leg, curve_ladder.max_safe_reth_out_wei)
    if cap_e < min_leg or cap_v4 < min_leg or cap_c < min_leg:
        return _infeasible_tri("venue_fillable_depth_below_min_tri_leg_floor"), False

    # Check whether even the minimum (min_leg, min_leg) pair exhausts Ekubo ETH/wstETH first hop.
    min_v4_q = v4_second_leg.quote_exact_out(min_leg)
    min_c_w = curve_ladder.quote_exact_out(min_leg)
    if min_v4_q is None or min_c_w is None:
        return _infeasible_tri("second_leg_unquotable_at_min_leg"), False
    if ekubo_first_hop.quote_exact_out(min_v4_q.wsteth_in_wei + min_c_w) is None:
        return _infeasible_tri(REASON_EKUBO_FIRST_HOP_EXHAUSTED), True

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
        v4_q = v4_second_leg.quote_exact_out(q_v4)
        if v4_q is None:
            return None
        w_c = curve_ladder.quote_exact_out(q_c)
        if w_c is None:
            return None
        w_v4 = v4_q.wsteth_in_wei
        w_total = w_v4 + w_c
        # EXACT shared-pool sequential depletion on Ekubo ETH/wstETH!
        ek_comb = ekubo_first_hop.quote_exact_out(w_total)
        if ek_comb is None:
            return None
        ek_v4_only = ekubo_first_hop.quote_exact_out(w_v4)
        ek_c_only = ekubo_first_hop.quote_exact_out(w_c)
        if ek_v4_only is None or ek_c_only is None:
            return None

        tx2_eth = ek_v4_only.eth_in_wei
        tx3_marginal_eth = ek_comb.eth_in_wei - tx2_eth
        tx3_standalone_eth = ek_c_only.eth_in_wei
        total_reth = q_e + q_v4 + q_c
        redeemed = (total_reth * exchange_rate_wad) // WAD
        total_eth_in = eq.eth_in_wei + ek_comb.eth_in_wei
        gross = redeemed - total_eth_in
        extra_tick_gas = (
            eq.ticks_crossed * ekubo_per_crossed_tick_gas
            + (ek_comb.ticks_crossed + v4_q.ticks_crossed) * wsteth_per_crossed_tick_gas
        )
        return _TriAllocation(
            feasible=True,
            infeasible_reason=None,
            ekubo_direct_reth_burned_wei=q_e,
            univ4_reth_burned_wei=q_v4,
            curve_reth_burned_wei=q_c,
            ekubo_direct_eth_in_wei=eq.eth_in_wei,
            univ4_wsteth_in_wei=w_v4,
            curve_wsteth_in_wei=w_c,
            tx2_eth_in_wei=tx2_eth,
            tx3_eth_in_wei=tx3_marginal_eth,
            tx3_standalone_eth_in_wei=tx3_standalone_eth,
            univ4_leg2_venue=v4_q.venue,
            curve_leg2_venue=curve_ladder.pool_key,
            eth_redeemed_wei=redeemed,
            gross_profit_wei=gross,
            objective_wei=gross - extra_tick_gas * base_fee_wei,
            ekubo_direct_ticks_crossed=eq.ticks_crossed,
            ekubo_wsteth_ticks_crossed=ek_comb.ticks_crossed,
            univ4_ticks_crossed=v4_q.ticks_crossed,
        )

    best: _TriAllocation | None = None

    def _consider(cand: _TriAllocation | None) -> None:
        nonlocal best
        if cand is not None and (best is None or _tri_rank(cand) > _tri_rank(best)):
            best = cand

    surplus = max_burnable_reth_wei - three_min_leg
    if surplus == 0:
        only_cand = _eval_triple(min_leg, min_leg, min_leg)
        if only_cand is None:
            return _infeasible_tri("tri_split_no_feasible_triple"), False
        hit = ekubo_eth_wsteth_hit_tick_cap and (
            (only_cand.total_wsteth_first_hop_wei * BPS_SCALE)
            >= ekubo_eth_wsteth_max_fillable_wsteth_wei * _BOTTLENECK_UTILIZATION_BPS
        )
        return only_cand, hit

    # Stage 1: Build exact minimum-wstETH 1D frontier over Q_ws = q_v4 + q_c.
    max_q_ws = min(max_burnable_reth_wei - min_leg, cap_v4 + cap_c)
    min_q_ws = 2 * min_leg
    max_q_ws_feasible = max_q_ws

    # Check if the top of the second-leg capacity hits Ekubo ETH/wstETH tick cap.
    top_split = _optimize_min_combined_wsteth_split(
        v4_second_leg=v4_second_leg,
        curve_ladder=curve_ladder,
        total_ws_reth=max_q_ws,
        min_leg=min_leg,
        cap_v4=cap_v4,
        cap_c=cap_c,
    )
    cell_first_hop_capped = False
    if top_split is None or ekubo_first_hop.quote_exact_out(top_split[2]) is None:
        cell_first_hop_capped = True
        # Exact integer binary search for highest Q_ws whose minimum-W split fits on Ekubo Leg 1.
        lo_ws = min_q_ws
        hi_ws = max_q_ws
        ws_cap_tol = max(1, (max_q_ws - min_q_ws) // BPS_SCALE)
        while hi_ws - lo_ws > ws_cap_tol:
            mid_ws = (lo_ws + hi_ws) // 2
            ms = _optimize_min_combined_wsteth_split(
                v4_second_leg=v4_second_leg,
                curve_ladder=curve_ladder,
                total_ws_reth=mid_ws,
                min_leg=min_leg,
                cap_v4=cap_v4,
                cap_c=cap_c,
            )
            if ms is not None and ekubo_first_hop.quote_exact_out(ms[2]) is not None:
                lo_ws = mid_ws
            else:
                hi_ws = mid_ws
        max_q_ws_feasible = lo_ws

    ws_grid_set: set[int] = {min_q_ws, max_q_ws_feasible}
    ws_span = max_q_ws_feasible - min_q_ws
    ws_step = max(1, ws_span // grid_steps) if ws_span > 0 else 1
    for k in range(1, grid_steps):
        q_ws = min_q_ws + k * ws_step
        if q_ws < max_q_ws_feasible:
            ws_grid_set.add(q_ws)
    for knot_r in curve_ladder.safe_reth_knot_values:
        if min_leg <= knot_r <= cap_c:
            for cand_ws in (knot_r + min_leg, min(max_q_ws_feasible, knot_r + cap_v4)):
                if min_q_ws <= cand_ws <= max_q_ws_feasible:
                    ws_grid_set.add(cand_ws)

    # Precompute 1D Ekubo Direct table.
    e_grid_set: set[int] = {min_leg, cap_e}
    e_span = cap_e - min_leg
    e_step = max(1, e_span // grid_steps) if e_span > 0 else 1
    for k in range(1, grid_steps):
        qe = min_leg + k * e_step
        if qe < cap_e:
            e_grid_set.add(qe)
    if ekubo_single_opt_reth > 0:
        e_grid_set.add(max(min_leg, min(cap_e, ekubo_single_opt_reth)))
    if incumbent_a.feasible:
        e_grid_set.add(max(min_leg, min(cap_e, incumbent_a.ekubo_direct_reth_burned_wei)))
    if candidate_b.feasible:
        e_grid_set.add(max(min_leg, min(cap_e, candidate_b.ekubo_direct_reth_burned_wei)))
    for q_ws in ws_grid_set:
        rem_e = min(cap_e, max_burnable_reth_wei - q_ws)
        if rem_e >= min_leg:
            e_grid_set.add(rem_e)

    ek_direct_table: dict[int, tuple[int, int]] = {}
    for qe in sorted(e_grid_set):
        eq = ekubo_direct.quote_filled(qe)
        if eq is not None:
            ek_direct_table[qe] = (eq.eth_in_wei, eq.ticks_crossed)

    # Precompute 1D shared wstETH frontier table: Q_ws -> (q_v4, q_c, eth_in, ws_ticks).
    ws_frontier: dict[int, tuple[int, int, int, int]] = {}
    for q_ws in sorted(ws_grid_set):
        split = _optimize_min_combined_wsteth_split(
            v4_second_leg=v4_second_leg,
            curve_ladder=curve_ladder,
            total_ws_reth=q_ws,
            min_leg=min_leg,
            cap_v4=cap_v4,
            cap_c=cap_c,
        )
        if split is None:
            continue
        q_v4, q_c, w_tot = split
        ek_comb = ekubo_first_hop.quote_exact_out(w_tot)
        v4_q = v4_second_leg.quote_exact_out(q_v4)
        if ek_comb is None or v4_q is None:
            continue
        ws_frontier[q_ws] = (
            q_v4,
            q_c,
            ek_comb.eth_in_wei,
            ek_comb.ticks_crossed + v4_q.ticks_crossed,
        )

    # 2D outer scan over (q_e, Q_ws) with zero extra pool calls.
    best_grid_triple: tuple[int, int, int] | None = None
    best_grid_rank: tuple[int, int, int, int] | None = None
    for qe, (ek_eth, ek_ticks) in ek_direct_table.items():
        for q_ws, (q_v4, q_c, ws_eth, ws_ticks) in ws_frontier.items():
            total_q = qe + q_ws
            if total_q > max_burnable_reth_wei:
                continue
            redeemed = (total_q * exchange_rate_wad) // WAD
            gross = redeemed - ek_eth - ws_eth
            extra_gas = (
                ek_ticks * ekubo_per_crossed_tick_gas + ws_ticks * wsteth_per_crossed_tick_gas
            )
            rank = (gross - extra_gas * base_fee_wei, -total_q, qe, q_v4)
            if best_grid_rank is None or rank > best_grid_rank:
                best_grid_rank = rank
                best_grid_triple = (qe, q_v4, q_c)

    if best_grid_triple is not None:
        _consider(_eval_triple(*best_grid_triple))

    # Warm-start seeds from Incumbent A, Candidate B, and boundary projections.
    seed_triples: list[tuple[int, int, int]] = [(min_leg, min_leg, min_leg)]
    if incumbent_a.feasible:
        a_e = max(min_leg, min(cap_e, incumbent_a.ekubo_direct_reth_burned_wei))
        a_v4 = max(min_leg, min(cap_v4, incumbent_a.univ4_reth_burned_wei))
        if a_v4 > min_leg:
            seed_triples.append((a_e, max(min_leg, a_v4 - min_leg), min_leg))
        rem_c = min(cap_c, max_burnable_reth_wei - a_e - a_v4)
        if rem_c >= min_leg:
            seed_triples.append((a_e, a_v4, rem_c))
        for knot_r in curve_ladder.safe_reth_knot_values:
            if min_leg <= knot_r <= cap_c:
                v4_adj = min(cap_v4, max(min_leg, max_burnable_reth_wei - a_e - knot_r))
                if a_e + v4_adj + knot_r <= max_burnable_reth_wei:
                    seed_triples.append((a_e, v4_adj, knot_r))
    if candidate_b.feasible:
        b_e = max(min_leg, min(cap_e, candidate_b.ekubo_direct_reth_burned_wei))
        b_c = max(min_leg, min(cap_c, candidate_b.curve_reth_burned_wei))
        if b_c > min_leg:
            seed_triples.append((b_e, min_leg, max(min_leg, b_c - min_leg)))
        rem_v4 = min(cap_v4, max_burnable_reth_wei - b_e - b_c)
        if rem_v4 >= min_leg:
            seed_triples.append((b_e, rem_v4, b_c))

    for qe in (min_leg, cap_e, max(min_leg, min(cap_e, ekubo_single_opt_reth))):
        rem_ws = min(max_q_ws_feasible, max_burnable_reth_wei - qe)
        if rem_ws >= min_q_ws:
            sp = _optimize_min_combined_wsteth_split(
                v4_second_leg=v4_second_leg,
                curve_ladder=curve_ladder,
                total_ws_reth=rem_ws,
                min_leg=min_leg,
                cap_v4=cap_v4,
                cap_c=cap_c,
            )
            if sp is not None:
                seed_triples.append((qe, sp[0], sp[1]))

    for t_e, t_v4, t_c in seed_triples:
        _consider(_eval_triple(t_e, t_v4, t_c))

    if best is None:
        return _infeasible_tri("tri_split_no_feasible_triple"), cell_first_hop_capped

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

    # Determine objectively whether the shared Ekubo ETH/wstETH first hop bottlenecked this cell.
    bottleneck_hit = False
    if cell_first_hop_capped and ekubo_eth_wsteth_hit_tick_cap:
        if ekubo_eth_wsteth_max_fillable_wsteth_wei > 0 and (
            best.total_wsteth_first_hop_wei * BPS_SCALE
            >= ekubo_eth_wsteth_max_fillable_wsteth_wei * _BOTTLENECK_UTILIZATION_BPS
        ):
            bottleneck_hit = True
        else:
            # Check if a small expansion on UniV4 or Curve is blocked specifically by Ekubo Leg 1.
            probe_step = max(1, max_burnable_reth_wei // 1_000)
            for dq_v4, dq_c in ((probe_step, 0), (0, probe_step)):
                nv = best.univ4_reth_burned_wei + dq_v4
                nc = best.curve_reth_burned_wei + dq_c
                if nv <= cap_v4 and nc <= cap_c:
                    v4_probe = v4_second_leg.quote_exact_out(nv)
                    c_probe = curve_ladder.quote_exact_out(nc)
                    if (
                        v4_probe is not None
                        and c_probe is not None
                        and ekubo_first_hop.quote_exact_out(v4_probe.wsteth_in_wei + c_probe)
                        is None
                    ):
                        bottleneck_hit = True
                        break

    return best, bottleneck_hit


# ---------------------------------------------------------------------------
# Strategy serialization, verdict computation, aggregation & sealing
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
    tx_count = 3 if strategy == STRATEGY_CANDIDATE_C else 2
    uses_curve = strategy in CURVE_CANDIDATE_STRATEGIES
    shares_first_hop = strategy == STRATEGY_CANDIDATE_C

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
        "shares_ekubo_first_hop": shares_first_hop,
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
        "shared_first_hop_eth_in_wei": str(alloc.shared_first_hop_eth_in_wei),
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
    candidate_names: Sequence[str],
) -> tuple[str, int]:
    best_name = WINNER_NONE_PROFITABLE
    best_rank: tuple[int, int] | None = None
    best_net = 0
    for name in candidate_names:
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


def compute_curve_adapter_contract_verdict(
    *,
    qualifying_cell_count: int,
    qualifying_max_candidate_b_gain_wei: int,
    qualifying_max_candidate_c_gain_wei: int,
    qualifying_max_c_unshared_potential_wei: int,
    qualifying_any_ekubo_first_hop_bottleneck: bool,
    min_net_gain_wei_threshold: int,
    projected_post_adapter_margin_bytes: int,
) -> str:
    """Compute objective, deterministic EIP-170 Curve adapter contract verdict."""
    if qualifying_cell_count <= 0 or projected_post_adapter_margin_bytes < 0:
        return VERDICT_KEEP_EKUBO_UNIV4_2TX_ONLY
    if (
        qualifying_max_candidate_c_gain_wei >= min_net_gain_wei_threshold
        and qualifying_max_candidate_c_gain_wei > qualifying_max_candidate_b_gain_wei
    ):
        if qualifying_any_ekubo_first_hop_bottleneck:
            return VERDICT_CONSIDER_CURVE_3TX_ADAPTER_AFTER_FLUID_FIRSTHOP
        return VERDICT_EVALUATE_CURVE_ADAPTER_BYTECODE_BUDGET
    if qualifying_max_candidate_b_gain_wei >= min_net_gain_wei_threshold:
        return VERDICT_CONSIDER_CURVE_2TX_SWAP_IN_FUTURE
    if (
        qualifying_any_ekubo_first_hop_bottleneck and qualifying_max_candidate_c_gain_wei > 0
    ) or qualifying_max_c_unshared_potential_wei >= min_net_gain_wei_threshold:
        return VERDICT_CONSIDER_CURVE_3TX_ADAPTER_AFTER_FLUID_FIRSTHOP
    return VERDICT_KEEP_EKUBO_UNIV4_2TX_ONLY


def _compute_verdict_and_summary(
    *,
    per_surge_results: Sequence[Mapping[str, Any]],
    sorted_base_fees_wei: Sequence[int],
    min_net_gain_wei_threshold: int,
    verdict_min_surge_eth_wei: int,
    verdict_reference_base_fee_wei: int,
    eip170_executor_remaining_bytes: int,
    estimated_curve_adapter_bytecode_bytes: int,
    same_block_all_three: bool,
    block_drift_curve_vs_cl: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    projected_margin = eip170_executor_remaining_bytes - estimated_curve_adapter_bytecode_bytes

    qualifying_cells: list[Mapping[str, Any]] = []
    incumbent_wins = 0
    cand_b_wins = 0
    cand_c_wins = 0
    none_wins = 0
    cells_b_beats = 0
    cells_c_beats = 0
    cells_any_beats = 0
    cells_bottleneck = 0
    max_b_gain: int | None = None
    max_c_gain: int | None = None
    max_best_curve_gain: int | None = None
    max_best_curve_bps: int | None = None
    max_shared_slippage: int | None = None
    first_surge_curve_beats: str | None = None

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
            else:
                none_wins += 1

            gb = int(cell["candidate_b_gain_vs_incumbent_wei"], 10)
            gc = int(cell["candidate_c_gain_vs_incumbent_wei"], 10)
            gbest = int(cell["best_curve_gain_vs_incumbent_wei"], 10)
            gbps = cell["best_curve_gain_bps_of_incumbent"]
            slip = int(cell["shared_first_hop_marginal_slippage_wei"], 10)
            bneck = cell["ekubo_first_hop_bottleneck_hit"] is True

            if gb > 0:
                cells_b_beats += 1
            if gc > 0:
                cells_c_beats += 1
            if gbest > 0:
                cells_any_beats += 1
            if bneck:
                cells_bottleneck += 1

            max_b_gain = gb if max_b_gain is None else max(max_b_gain, gb)
            max_c_gain = gc if max_c_gain is None else max(max_c_gain, gc)
            max_best_curve_gain = (
                gbest if max_best_curve_gain is None else max(max_best_curve_gain, gbest)
            )
            if type(gbps) is int:
                max_best_curve_bps = (
                    gbps if max_best_curve_bps is None else max(max_best_curve_bps, gbps)
                )
            max_shared_slippage = (
                slip if max_shared_slippage is None else max(max_shared_slippage, slip)
            )

            if bf_wei == verdict_reference_base_fee_wei:
                if first_surge_curve_beats is None and gbest > 0:
                    first_surge_curve_beats = str(dep_wei)
                if dep_wei >= verdict_min_surge_eth_wei:
                    qualifying_cells.append(cell)

    if qualifying_cells:
        q_max_b = max(int(c["candidate_b_gain_vs_incumbent_wei"], 10) for c in qualifying_cells)
        q_max_c = max(int(c["candidate_c_gain_vs_incumbent_wei"], 10) for c in qualifying_cells)
        q_max_best = max(int(c["best_curve_gain_vs_incumbent_wei"], 10) for c in qualifying_cells)
        q_max_c_unshared = max(
            int(c["candidate_c_gain_vs_incumbent_wei"], 10)
            + max(0, int(c["shared_first_hop_marginal_slippage_wei"], 10))
            for c in qualifying_cells
        )
        q_any_bottleneck = any(
            c["ekubo_first_hop_bottleneck_hit"] is True for c in qualifying_cells
        )
    else:
        q_max_b = 0
        q_max_c = 0
        q_max_best = 0
        q_max_c_unshared = 0
        q_any_bottleneck = False

    verdict = compute_curve_adapter_contract_verdict(
        qualifying_cell_count=len(qualifying_cells),
        qualifying_max_candidate_b_gain_wei=q_max_b,
        qualifying_max_candidate_c_gain_wei=q_max_c,
        qualifying_max_c_unshared_potential_wei=q_max_c_unshared,
        qualifying_any_ekubo_first_hop_bottleneck=q_any_bottleneck,
        min_net_gain_wei_threshold=min_net_gain_wei_threshold,
        projected_post_adapter_margin_bytes=projected_margin,
    )

    eip170_verdict: dict[str, Any] = {
        "curve_adapter_contract_verdict": verdict,
        "eip170_executor_remaining_bytes": eip170_executor_remaining_bytes,
        "estimated_curve_adapter_bytecode_bytes": estimated_curve_adapter_bytecode_bytes,
        "projected_post_adapter_margin_bytes": projected_margin,
        "min_net_gain_wei_threshold": str(min_net_gain_wei_threshold),
        "verdict_min_surge_eth_wei": str(verdict_min_surge_eth_wei),
        "verdict_reference_base_fee_wei": str(verdict_reference_base_fee_wei),
        "qualifying_cell_count": len(qualifying_cells),
        "qualifying_max_candidate_b_gain_wei": str(q_max_b),
        "qualifying_max_candidate_c_gain_wei": str(q_max_c),
        "qualifying_max_best_curve_gain_wei": str(q_max_best),
        "qualifying_max_c_unshared_potential_wei": str(q_max_c_unshared),
        "qualifying_any_ekubo_first_hop_bottleneck": q_any_bottleneck,
        "bytecode_margin_protected": verdict != VERDICT_EVALUATE_CURVE_ADAPTER_BYTECODE_BUDGET,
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
        "none_profitable_count": none_wins,
        "cells_candidate_b_beats_incumbent": cells_b_beats,
        "cells_candidate_c_beats_incumbent": cells_c_beats,
        "cells_any_curve_beats_incumbent": cells_any_beats,
        "cells_ekubo_first_hop_bottleneck_hit": cells_bottleneck,
        "max_candidate_b_gain_vs_incumbent_wei": str(0 if max_b_gain is None else max_b_gain),
        "max_candidate_c_gain_vs_incumbent_wei": str(0 if max_c_gain is None else max_c_gain),
        "max_best_curve_gain_vs_incumbent_wei": str(
            0 if max_best_curve_gain is None else max_best_curve_gain
        ),
        "max_best_curve_gain_bps_of_incumbent": max_best_curve_bps,
        "max_shared_first_hop_marginal_slippage_wei": str(
            0 if max_shared_slippage is None else max_shared_slippage
        ),
        "first_surge_curve_beats_incumbent_eth_wei": first_surge_curve_beats,
        "same_block_all_three": same_block_all_three,
        "block_drift_curve_vs_cl": block_drift_curve_vs_cl,
        "curve_adapter_contract_verdict": verdict,
    }
    return eip170_verdict, summary


def seal_reth_tri_deep_curve_eval_report(body: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` to a tri-deep Curve evaluation report body."""
    if _contains_float(body):
        raise ValueError("cannot seal report containing floats")
    clean_body = {k: v for k, v in body.items() if k != "report_sha256"}
    return {**clean_body, "report_sha256": sha256_hex(canonical_json(clean_body))}


# ---------------------------------------------------------------------------
# Main 0-RPC pure-integer evaluator entrypoint
# ---------------------------------------------------------------------------


def evaluate_reth_tri_deep_curve_eval(
    *,
    cl_probe: Mapping[str, Any],
    wsteth_pools: Mapping[str, Any],
    curve_venues: Mapping[str, Any],
    target_curve_pool_key: str = DEFAULT_TARGET_CURVE_POOL_KEY,
    exchange_rate_wad_override: int | None = None,
    surge_deposits_eth_wei: Sequence[int] = DEFAULT_SURGE_DEPOSITS_ETH_WEI,
    base_fees_wei: Sequence[int] = DEFAULT_BASE_FEES_WEI,
    ekubo_0d_gas: int = DEFAULT_EKUBO_0D_GAS,
    wsteth_two_hop_0d_gas: int = DEFAULT_WSTETH_TWO_HOP_0D_GAS,
    curve_wsteth_tx_base_gas: int = DEFAULT_CURVE_WSTETH_TX_BASE_GAS,
    ekubo_per_crossed_tick_gas: int = DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
    wsteth_per_crossed_tick_gas: int = DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
    min_dual_leg_reth_wei: int = DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    bribe_share_bps: int = DEFAULT_BRIBE_SHARE_BPS,
    split_grid_steps: int = DEFAULT_SPLIT_GRID_STEPS,
    min_net_profit_wei: int = DEFAULT_MIN_NET_PROFIT_WEI,
    max_safe_reserve_utilization_bps: int = DEFAULT_MAX_SAFE_RESERVE_UTILIZATION_BPS,
    min_net_gain_wei_threshold: int = DEFAULT_MIN_NET_GAIN_WEI_THRESHOLD,
    verdict_min_surge_eth_wei: int = DEFAULT_VERDICT_MIN_SURGE_ETH_WEI,
    eip170_executor_remaining_bytes: int = EIP170_EXECUTOR_REMAINING_BYTES,
    estimated_curve_adapter_bytecode_bytes: int = ESTIMATED_CURVE_ADAPTER_BYTECODE_BYTES,
    verify_input_sha256: bool = True,
    cl_probe_file_sha256: str | None = None,
    wsteth_pools_file_sha256: str | None = None,
    curve_venues_file_sha256: str | None = None,
) -> dict[str, Any]:
    """Run fail-closed, 0-RPC pure-integer three-deep-pool Curve second-leg evaluation."""
    if type(verify_input_sha256) is not bool:
        raise TypeError("verify_input_sha256 must be a bool")
    if type(target_curve_pool_key) is not str or not target_curve_pool_key:
        raise ValueError("target_curve_pool_key must be a non-empty string")

    checked_ekubo_gas = _strict_int(ekubo_0d_gas, "ekubo_0d_gas", low=MIN_TX_GAS)
    checked_wsteth_gas = _strict_int(wsteth_two_hop_0d_gas, "wsteth_two_hop_0d_gas", low=MIN_TX_GAS)
    checked_curve_gas = _strict_int(
        curve_wsteth_tx_base_gas, "curve_wsteth_tx_base_gas", low=MIN_TX_GAS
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
    checked_max_util_bps = _strict_int(
        max_safe_reserve_utilization_bps,
        "max_safe_reserve_utilization_bps",
        low=1,
        high=MAX_SAFE_RESERVE_UTILIZATION_BPS,
    )
    checked_min_gain_thresh = _strict_int(
        min_net_gain_wei_threshold,
        "min_net_gain_wei_threshold",
        low=1,
        high=UINT256_MAX,
    )
    checked_verdict_min_surge = _strict_int(
        verdict_min_surge_eth_wei,
        "verdict_min_surge_eth_wei",
        low=1,
        high=UINT256_MAX,
    )
    checked_eip170_rem = _strict_int(
        eip170_executor_remaining_bytes,
        "eip170_executor_remaining_bytes",
        low=0,
        high=_EIP170_MAX_CONTRACT_BYTES,
    )
    checked_adapter_est = _strict_int(
        estimated_curve_adapter_bytecode_bytes,
        "estimated_curve_adapter_bytecode_bytes",
        low=1,
        high=_EIP170_MAX_CONTRACT_BYTES,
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
    ):
        if file_sha_val is not None:
            _require_sha256(file_sha_val, label)

    # 1. Fail-closed verification of all three pinned inputs.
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
        max_safe_reserve_utilization_bps=checked_max_util_bps,
    )

    # 2. Enforce cross-input block-hash coherence (same block number MUST share block hash).
    block_pairs = (
        ("cl_probe", book.block_number, book.block_hash),
        ("wsteth_pools", ws_verified.block_number, ws_verified.block_hash),
        ("curve_venues", int(curve_meta["block_number"]), str(curve_meta["block_hash"])),
    )
    for i in range(len(block_pairs)):
        for j in range(i + 1, len(block_pairs)):
            name_a, num_a, hash_a = block_pairs[i]
            name_b, num_b, hash_b = block_pairs[j]
            if num_a == num_b and hash_a != hash_b:
                raise ValueError(
                    f"conflicting block_hash at identical block_number {num_a} "
                    f"between {name_a} and {name_b}"
                )

    cl_block = book.block_number
    ws_block = ws_verified.block_number
    curve_block = int(curve_meta["block_number"])
    same_block_cl_and_wsteth = cl_block == ws_block and book.block_hash == ws_verified.block_hash
    same_block_all_three = (
        same_block_cl_and_wsteth
        and cl_block == curve_block
        and book.block_hash == str(curve_meta["block_hash"])
    )
    block_drift_wsteth_vs_cl = ws_block - cl_block
    block_drift_curve_vs_cl = curve_block - cl_block
    block_drift_curve_vs_wsteth = curve_block - ws_block
    exchange_rate_drift_wei = int(curve_meta["reth_exchange_rate_wad"]) - book.exchange_rate_wad

    # 3. Build memoized pure-integer oracles over all pools.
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

    # Probe shared Ekubo ETH/wstETH first hop up to worst-case combined UniV4 + Curve demand.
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
    dynamic_tick_gas = checked_ek_tick_gas > 0 or checked_ws_tick_gas > 0

    # 4. Evaluate Incumbent A, Candidate B, and Candidate C across every (surge, base_fee) cell.
    per_surge_results: list[dict[str, Any]] = []
    for idx, (dep_wei, max_burn) in enumerate(zip(sorted_surges, max_burnables, strict=True), 1):
        static_solution: tuple[_TriAllocation, _TriAllocation, _TriAllocation, bool] | None = None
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
            static_solution = (alloc_a, alloc_b, alloc_c, c_bottleneck)

        regimes: list[dict[str, Any]] = []
        for fee in sorted_fees:
            if static_solution is not None:
                cur_a, cur_b, cur_c, cur_bottleneck = static_solution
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
            strats: dict[str, dict[str, Any]] = {
                STRATEGY_INCUMBENT_A: entry_a,
                STRATEGY_CANDIDATE_B: entry_b,
                STRATEGY_CANDIDATE_C: entry_c,
            }

            best_strat, best_net = _select_best_strategy(strats, EVALUATED_STRATEGIES)
            best_curve_name_raw, _ = _select_best_strategy(strats, CURVE_CANDIDATE_STRATEGIES)
            best_curve_strat: str | None = (
                None if best_curve_name_raw == WINNER_NONE_PROFITABLE else best_curve_name_raw
            )

            act_a = _actionable_net(entry_a)
            act_b = _actionable_net(entry_b)
            act_c = _actionable_net(entry_c)
            gain_b = act_b - act_a
            gain_c = act_c - act_a
            best_curve_gain = max(gain_b, gain_c)
            best_curve_gain_bps: int | None = (
                (best_curve_gain * BPS_SCALE) // act_a if act_a > 0 else None
            )

            regimes.append(
                {
                    "base_fee_wei": str(fee),
                    "strategies": strats,
                    "best_strategy": best_strat,
                    "best_strategy_net_profit_wei": str(best_net),
                    "incumbent_net_profit_wei": str(act_a),
                    "candidate_b_gain_vs_incumbent_wei": str(gain_b),
                    "candidate_c_gain_vs_incumbent_wei": str(gain_c),
                    "best_curve_strategy": best_curve_strat,
                    "best_curve_gain_vs_incumbent_wei": str(best_curve_gain),
                    "best_curve_gain_bps_of_incumbent": best_curve_gain_bps,
                    "shared_first_hop_marginal_slippage_wei": entry_c[
                        "shared_first_hop_marginal_slippage_wei"
                    ],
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
    eip170_verdict, summary = _compute_verdict_and_summary(
        per_surge_results=per_surge_results,
        sorted_base_fees_wei=sorted_fees,
        min_net_gain_wei_threshold=checked_min_gain_thresh,
        verdict_min_surge_eth_wei=checked_verdict_min_surge,
        verdict_reference_base_fee_wei=verdict_ref_bf,
        eip170_executor_remaining_bytes=checked_eip170_rem,
        estimated_curve_adapter_bytecode_bytes=checked_adapter_est,
        same_block_all_three=same_block_all_three,
        block_drift_curve_vs_cl=block_drift_curve_vs_cl,
    )

    eval_binding_sha = compute_eval_binding_sha256(
        chain_id=MAINNET_CHAIN_ID,
        cl_probe_report_sha256=book.report_sha256,
        wsteth_pools_report_sha256=ws_verified.report_sha256,
        curve_venues_report_sha256=str(curve_meta["report_sha256"]),
        cl_probe_block_number=cl_block,
        wsteth_pools_block_number=ws_block,
        curve_venues_block_number=curve_block,
        target_curve_pool_key=curve_ladder.pool_key,
        effective_exchange_rate_wad=effective_rate,
    )

    body: dict[str, Any] = {
        "schema": TRI_DEEP_CURVE_EVAL_SCHEMA,
        "disclaimer": DISCLAIMER,
        "provenance": {
            "chain_id": MAINNET_CHAIN_ID,
            "cl_probe_schema": CL_PROBE_SCHEMA,
            "cl_probe_block_number": cl_block,
            "cl_probe_block_hash": book.block_hash,
            "cl_probe_report_sha256": book.report_sha256,
            "cl_probe_file_sha256": cl_probe_file_sha256,
            "cl_probe_exchange_rate_wad": str(book.exchange_rate_wad),
            "wsteth_pools_schema": WSTETH_POOLS_SNAPSHOT_SCHEMA,
            "wsteth_pools_block_number": ws_block,
            "wsteth_pools_block_hash": ws_verified.block_hash,
            "wsteth_pools_report_sha256": ws_verified.report_sha256,
            "wsteth_pools_file_sha256": wsteth_pools_file_sha256,
            "curve_venues_schema": CURVE_VENUES_PROBE_SCHEMA,
            "curve_venues_block_number": curve_block,
            "curve_venues_block_hash": str(curve_meta["block_hash"]),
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
            "effective_exchange_rate_wad": str(effective_rate),
            "exchange_rate_overridden": exchange_rate_wad_override is not None,
            "exchange_rate_drift_curve_vs_cl_wei": str(exchange_rate_drift_wei),
            "same_block_cl_and_wsteth": same_block_cl_and_wsteth,
            "same_block_all_three": same_block_all_three,
            "block_drift_wsteth_vs_cl": block_drift_wsteth_vs_cl,
            "block_drift_curve_vs_cl": block_drift_curve_vs_cl,
            "block_drift_curve_vs_wsteth": block_drift_curve_vs_wsteth,
            "cross_block_caveat_required": not same_block_all_three,
            "ekubo_direct_venue": EKUBO_ETH_RETH_VENUE,
            "ekubo_direct_pool_id": ekubo_direct.pool_id,
            "ekubo_direct_ticks_available": ekubo_direct.ticks_available,
            "ekubo_eth_wsteth_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
            "ekubo_eth_wsteth_ticks_available": len(ws_verified.ekubo_ticks),
            "univ4_wsteth_reth_pool_ids": [str(p["pool_id"]) for p in ws_verified.v4_pools],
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
            "incumbent_2tx_base_gas": incumbent_base_gas,
            "candidate_b_2tx_base_gas": candidate_b_base_gas,
            "candidate_c_3tx_base_gas": candidate_c_base_gas,
            "ekubo_per_crossed_tick_gas": checked_ek_tick_gas,
            "wsteth_per_crossed_tick_gas": checked_ws_tick_gas,
            "min_dual_leg_reth_wei": str(checked_min_dual_leg),
            "bribe_share_bps": checked_bribe_bps,
            "split_grid_steps": checked_grid_steps,
            "min_net_profit_wei": str(checked_min_profit),
            "max_safe_reserve_utilization_bps": curve_ladder.max_safe_reserve_utilization_bps,
            "min_net_gain_wei_threshold": str(checked_min_gain_thresh),
            "verdict_min_surge_eth_wei": str(checked_verdict_min_surge),
            "verdict_reference_base_fee_wei": str(verdict_ref_bf),
            "eip170_executor_remaining_bytes": checked_eip170_rem,
            "estimated_curve_adapter_bytecode_bytes": checked_adapter_est,
            "projected_post_adapter_margin_bytes": checked_eip170_rem - checked_adapter_est,
        },
        "curve_ladder_model": curve_ladder.to_model_dict(),
        "capacity_diagnostics": {
            "max_surge_deposit_eth_wei": str(sorted_surges[-1]),
            "max_surge_burnable_reth_wei": str(max_global_burnable),
            "ekubo_direct_max_fillable_reth_wei": str(ekubo_max_fillable),
            "univ4_wsteth_reth_max_fillable_reth_wei": str(v4_max_fillable),
            "wsteth_two_hop_max_fillable_reth_wei": str(wsteth_two_hop_max_fillable),
            "curve_safe_max_reth_wei": str(curve_ladder.max_safe_reth_out_wei),
            "curve_two_hop_max_fillable_reth_wei": str(curve_two_hop_max_fillable),
            "ekubo_eth_wsteth_max_fillable_wsteth_wei": str(ek_first_hop_max_wsteth),
            "ekubo_eth_wsteth_hit_tick_cap": ek_first_hop_hit_tick_cap,
        },
        "per_surge_results": per_surge_results,
        "eip170_verdict": eip170_verdict,
        "summary": summary,
        **_locked_non_authority_fields(),
    }
    return seal_reth_tri_deep_curve_eval_report(body)


# ---------------------------------------------------------------------------
# Fail-closed verifier (0-wei algebraic & provenance verification)
# ---------------------------------------------------------------------------


def _verify_provenance_section(
    prov: object,
) -> tuple[bool, int, bool, int, str, str]:
    """Return ``(ok, effective_rate, same_block_all_three, drift_curve_vs_cl, pool_key, addr)``."""
    fail = (False, 0, False, 0, "", "")
    if not isinstance(prov, Mapping) or set(prov) != _PROVENANCE_KEYS:
        return fail
    if (
        not _is_pos_int(prov["chain_id"])
        or prov["chain_id"] != MAINNET_CHAIN_ID
        or prov["cl_probe_schema"] != CL_PROBE_SCHEMA
        or prov["wsteth_pools_schema"] != WSTETH_POOLS_SNAPSHOT_SCHEMA
        or prov["curve_venues_schema"] != CURVE_VENUES_PROBE_SCHEMA
    ):
        return fail
    for blk_key in (
        "cl_probe_block_number",
        "wsteth_pools_block_number",
        "curve_venues_block_number",
    ):
        val = prov[blk_key]
        if not _is_pos_int(val) or val > UINT64_MAX:
            return fail
    for hash_key in (
        "cl_probe_block_hash",
        "wsteth_pools_block_hash",
        "curve_venues_block_hash",
        "ekubo_direct_pool_id",
        "ekubo_eth_wsteth_pool_id",
    ):
        if not _is_lower_hash32(prov[hash_key]):
            return fail
    for sha_key in (
        "cl_probe_report_sha256",
        "wsteth_pools_report_sha256",
        "curve_venues_report_sha256",
        "curve_venues_probe_binding_sha256",
        "eval_binding_sha256",
    ):
        if not _is_sha256(prov[sha_key]):
            return fail
    for opt_sha_key in (
        "cl_probe_file_sha256",
        "wsteth_pools_file_sha256",
        "curve_venues_file_sha256",
    ):
        if not _is_opt_sha256(prov[opt_sha_key]):
            return fail
    for rate_key in (
        "cl_probe_exchange_rate_wad",
        "curve_venues_reth_exchange_rate_wad",
        "effective_exchange_rate_wad",
    ):
        if not _is_pos_dec_str(prov[rate_key]):
            return fail
    if prov["curve_venues_steth_per_token_wad"] is not None and not _is_pos_dec_str(
        prov["curve_venues_steth_per_token_wad"]
    ):
        return fail
    if not _is_signed_dec_str(prov["exchange_rate_drift_curve_vs_cl_wei"]):
        return fail

    cl_rate = int(prov["cl_probe_exchange_rate_wad"], 10)
    curve_rate = int(prov["curve_venues_reth_exchange_rate_wad"], 10)
    eff_rate = int(prov["effective_exchange_rate_wad"], 10)
    if cl_rate > UINT256_MAX or curve_rate > UINT256_MAX or eff_rate > UINT256_MAX:
        return fail
    if int(prov["exchange_rate_drift_curve_vs_cl_wei"], 10) != curve_rate - cl_rate:
        return fail
    if type(prov["exchange_rate_overridden"]) is not bool:
        return fail
    if prov["exchange_rate_overridden"] is False and eff_rate != cl_rate:
        return fail

    cl_blk = int(prov["cl_probe_block_number"])
    ws_blk = int(prov["wsteth_pools_block_number"])
    cv_blk = int(prov["curve_venues_block_number"])
    cl_h = str(prov["cl_probe_block_hash"])
    ws_h = str(prov["wsteth_pools_block_hash"])
    cv_h = str(prov["curve_venues_block_hash"])

    # Enforce same-block-number hash coherence.
    if (
        (cl_blk == ws_blk and cl_h != ws_h)
        or (cl_blk == cv_blk and cl_h != cv_h)
        or (ws_blk == cv_blk and ws_h != cv_h)
    ):
        return fail

    exp_same_cl_ws = cl_blk == ws_blk and cl_h == ws_h
    exp_same_all = exp_same_cl_ws and cl_blk == cv_blk and cl_h == cv_h
    exp_drift_ws_cl = ws_blk - cl_blk
    exp_drift_cv_cl = cv_blk - cl_blk
    exp_drift_cv_ws = cv_blk - ws_blk
    if (
        prov["same_block_cl_and_wsteth"] is not exp_same_cl_ws
        or prov["same_block_all_three"] is not exp_same_all
        or not _is_int(prov["block_drift_wsteth_vs_cl"])
        or prov["block_drift_wsteth_vs_cl"] != exp_drift_ws_cl
        or not _is_int(prov["block_drift_curve_vs_cl"])
        or prov["block_drift_curve_vs_cl"] != exp_drift_cv_cl
        or not _is_int(prov["block_drift_curve_vs_wsteth"])
        or prov["block_drift_curve_vs_wsteth"] != exp_drift_cv_ws
        or prov["cross_block_caveat_required"] is not (not exp_same_all)
    ):
        return fail

    if (
        prov["ekubo_direct_venue"] != EKUBO_ETH_RETH_VENUE
        or prov["ekubo_eth_wsteth_pool_id"] != EKUBO_ETH_WSTETH_POOL_ID
        or not _is_nonneg_int(prov["ekubo_direct_ticks_available"])
        or not _is_nonneg_int(prov["ekubo_eth_wsteth_ticks_available"])
    ):
        return fail

    v4_pids = prov["univ4_wsteth_reth_pool_ids"]
    if (
        not isinstance(v4_pids, list)
        or not v4_pids
        or any(type(p) is not str or p not in CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS for p in v4_pids)
        or len(set(v4_pids)) != len(v4_pids)
        or v4_pids != sorted(v4_pids)
    ):
        return fail

    pool_key = prov["target_curve_pool_key"]
    pool_addr = prov["target_curve_pool_address"]
    if (
        type(pool_key) is not str
        or not pool_key
        or not _is_lower_addr(pool_addr)
        or type(prov["target_curve_pool_type"]) is not str
        or not prov["target_curve_pool_type"]
        or type(prov["target_curve_pool_get_dy_abi"]) is not str
        or not prov["target_curve_pool_get_dy_abi"]
        or type(prov["curve_venues_adapter_verdict"]) is not str
        or not prov["curve_venues_adapter_verdict"]
    ):
        return fail

    expected_binding = compute_eval_binding_sha256(
        chain_id=MAINNET_CHAIN_ID,
        cl_probe_report_sha256=str(prov["cl_probe_report_sha256"]),
        wsteth_pools_report_sha256=str(prov["wsteth_pools_report_sha256"]),
        curve_venues_report_sha256=str(prov["curve_venues_report_sha256"]),
        cl_probe_block_number=cl_blk,
        wsteth_pools_block_number=ws_blk,
        curve_venues_block_number=cv_blk,
        target_curve_pool_key=pool_key,
        effective_exchange_rate_wad=eff_rate,
    )
    if prov["eval_binding_sha256"] != expected_binding:
        return fail

    return True, eff_rate, exp_same_all, exp_drift_cv_cl, pool_key, str(pool_addr)


def _verify_parameters_section(params: object) -> tuple[bool, dict[str, Any]]:
    if not isinstance(params, Mapping) or set(params) != _PARAMETERS_KEYS:
        return False, {}

    raw_surges = params["surge_deposits_eth_wei"]
    raw_fees = params["base_fees_wei"]
    if not isinstance(raw_surges, list) or not raw_surges:
        return False, {}
    if not isinstance(raw_fees, list) or not raw_fees:
        return False, {}

    surges: list[int] = []
    for s in raw_surges:
        if not _is_pos_dec_str(s):
            return False, {}
        val = int(s, 10)
        if val > UINT256_MAX or (surges and val <= surges[-1]):
            return False, {}
        surges.append(val)

    fees: list[int] = []
    for f in raw_fees:
        if not _is_nonneg_dec_str(f):
            return False, {}
        val = int(f, 10)
        if val > UINT256_MAX or (fees and val <= fees[-1]):
            return False, {}
        fees.append(val)

    ek_gas = params["ekubo_0d_gas"]
    ws_gas = params["wsteth_two_hop_0d_gas"]
    cv_gas = params["curve_wsteth_tx_base_gas"]
    if (
        not _is_pos_int(ek_gas)
        or ek_gas < MIN_TX_GAS
        or not _is_pos_int(ws_gas)
        or ws_gas < MIN_TX_GAS
        or not _is_pos_int(cv_gas)
        or cv_gas < MIN_TX_GAS
    ):
        return False, {}
    if (
        not _is_pos_int(params["incumbent_2tx_base_gas"])
        or params["incumbent_2tx_base_gas"] != ek_gas + ws_gas
        or not _is_pos_int(params["candidate_b_2tx_base_gas"])
        or params["candidate_b_2tx_base_gas"] != ek_gas + cv_gas
        or not _is_pos_int(params["candidate_c_3tx_base_gas"])
        or params["candidate_c_3tx_base_gas"] != ek_gas + ws_gas + cv_gas
    ):
        return False, {}

    ek_tick = params["ekubo_per_crossed_tick_gas"]
    ws_tick = params["wsteth_per_crossed_tick_gas"]
    if (
        not _is_nonneg_int(ek_tick)
        or ek_tick > MAX_PER_CROSSED_TICK_GAS
        or not _is_nonneg_int(ws_tick)
        or ws_tick > MAX_PER_CROSSED_TICK_GAS
    ):
        return False, {}

    if not _is_nonneg_dec_str(params["min_dual_leg_reth_wei"]):
        return False, {}
    min_dual_leg = int(params["min_dual_leg_reth_wei"], 10)
    if min_dual_leg > MAX_MIN_DUAL_LEG_RETH_WEI:
        return False, {}

    bribe_bps = params["bribe_share_bps"]
    grid_steps = params["split_grid_steps"]
    max_util_bps = params["max_safe_reserve_utilization_bps"]
    if (
        not _is_nonneg_int(bribe_bps)
        or bribe_bps > BPS_SCALE
        or not _is_pos_int(grid_steps)
        or grid_steps < MIN_SPLIT_GRID_STEPS
        or grid_steps > MAX_SPLIT_GRID_STEPS
        or not _is_pos_int(max_util_bps)
        or max_util_bps > MAX_SAFE_RESERVE_UTILIZATION_BPS
    ):
        return False, {}

    if (
        not _is_nonneg_dec_str(params["min_net_profit_wei"])
        or not _is_pos_dec_str(params["min_net_gain_wei_threshold"])
        or not _is_pos_dec_str(params["verdict_min_surge_eth_wei"])
        or not _is_nonneg_dec_str(params["verdict_reference_base_fee_wei"])
    ):
        return False, {}

    min_profit = int(params["min_net_profit_wei"], 10)
    min_gain_thresh = int(params["min_net_gain_wei_threshold"], 10)
    verdict_min_surge = int(params["verdict_min_surge_eth_wei"], 10)
    verdict_ref_bf = int(params["verdict_reference_base_fee_wei"], 10)
    if (
        min_profit > UINT256_MAX
        or min_gain_thresh > UINT256_MAX
        or verdict_min_surge > UINT256_MAX
        or verdict_ref_bf != _select_verdict_reference_base_fee_wei(fees)
    ):
        return False, {}

    eip_rem = params["eip170_executor_remaining_bytes"]
    adapter_est = params["estimated_curve_adapter_bytecode_bytes"]
    proj_margin = params["projected_post_adapter_margin_bytes"]
    if (
        not _is_nonneg_int(eip_rem)
        or eip_rem > _EIP170_MAX_CONTRACT_BYTES
        or not _is_pos_int(adapter_est)
        or adapter_est > _EIP170_MAX_CONTRACT_BYTES
        or not _is_int(proj_margin)
        or proj_margin != eip_rem - adapter_est
    ):
        return False, {}

    return True, {
        "surges": surges,
        "fees": fees,
        "incumbent_base_gas": ek_gas + ws_gas,
        "candidate_b_base_gas": ek_gas + cv_gas,
        "candidate_c_base_gas": ek_gas + ws_gas + cv_gas,
        "ek_tick_gas": ek_tick,
        "ws_tick_gas": ws_tick,
        "min_dual_leg": min_dual_leg,
        "bribe_bps": bribe_bps,
        "min_profit": min_profit,
        "max_util_bps": max_util_bps,
        "min_gain_thresh": min_gain_thresh,
        "verdict_min_surge": verdict_min_surge,
        "verdict_ref_bf": verdict_ref_bf,
        "eip_rem": eip_rem,
        "adapter_est": adapter_est,
    }


def _verify_curve_ladder_model(
    model: object,
    *,
    expected_pool_key: str,
    expected_pool_address: str,
    expected_max_util_bps: int,
) -> tuple[bool, CurveLadderOracle | None]:
    if not isinstance(model, Mapping) or set(model) != _CURVE_LADDER_KEYS:
        return False, None
    if (
        model["pool_key"] != expected_pool_key
        or model["pool_address"] != expected_pool_address
        or model["interpolation_mode"] != CURVE_INTERPOLATION_MODE
        or model["extrapolation_permitted"] is not False
    ):
        return False, None
    if (
        not _is_nonneg_dec_str(model["reth_reserve_wei"])
        or not _is_nonneg_dec_str(model["max_safe_reth_by_reserve_wei"])
        or not _is_nonneg_dec_str(model["highest_safe_knot_wsteth_in_wei"])
        or not _is_nonneg_dec_str(model["highest_safe_knot_reth_out_wei"])
        or not _is_pos_int(model["max_safe_reserve_utilization_bps"])
        or model["max_safe_reserve_utilization_bps"] != expected_max_util_bps
        or not _is_nonneg_int(model["safe_knot_count"])
    ):
        return False, None

    reth_reserve = int(model["reth_reserve_wei"], 10)
    expected_cap_by_res = (reth_reserve * expected_max_util_bps) // BPS_SCALE
    if int(model["max_safe_reth_by_reserve_wei"], 10) != expected_cap_by_res:
        return False, None

    raw_knots = model["knots"]
    if not isinstance(raw_knots, list) or not raw_knots:
        return False, None
    if len(raw_knots) - 1 != model["safe_knot_count"]:
        return False, None

    parsed_safe: list[CurveLadderKnot] = []
    for idx, k_obj in enumerate(raw_knots):
        if not isinstance(k_obj, Mapping) or set(k_obj) != _CURVE_KNOT_KEYS:
            return False, None
        if (
            not _is_nonneg_int(k_obj["size_eth"])
            or not _is_nonneg_dec_str(k_obj["wsteth_in_wei"])
            or not _is_nonneg_dec_str(k_obj["reth_out_wei"])
            or not _is_nonneg_int(k_obj["reserve_utilization_bps"])
        ):
            return False, None
        s_eth = int(k_obj["size_eth"])
        w_in = int(k_obj["wsteth_in_wei"], 10)
        r_out = int(k_obj["reth_out_wei"], 10)
        u_bps = int(k_obj["reserve_utilization_bps"])
        if idx == 0:
            if s_eth != 0 or w_in != 0 or r_out != 0 or u_bps != 0:
                return False, None
            continue
        if reth_reserve <= 0:
            return False, None
        if u_bps != (r_out * BPS_SCALE) // reth_reserve:
            return False, None
        parsed_safe.append(
            CurveLadderKnot(
                size_eth=s_eth,
                wsteth_in_wei=w_in,
                reth_out_wei=r_out,
                reserve_utilization_bps=u_bps,
            )
        )

    raw_max_size = model["max_safe_size_eth"]
    if raw_max_size is not None and not _is_pos_int(raw_max_size):
        return False, None

    try:
        rebuilt = CurveLadderOracle(
            pool_key=expected_pool_key,
            pool_address=expected_pool_address,
            pool_type="verified",
            get_dy_abi="verified",
            reth_reserve_wei=reth_reserve,
            max_safe_reserve_utilization_bps=expected_max_util_bps,
            max_safe_size_eth=raw_max_size,
            safe_knots=parsed_safe,
        )
    except ValueError:
        return False, None

    if (
        rebuilt.max_safe_size_eth != raw_max_size
        or str(rebuilt.max_safe_wsteth_in_wei) != model["highest_safe_knot_wsteth_in_wei"]
        or str(rebuilt.max_safe_reth_out_wei) != model["highest_safe_knot_reth_out_wei"]
    ):
        return False, None
    return True, rebuilt


def _verify_strategy_entry(
    entry: object,
    *,
    expected_strategy: str,
    max_burnable_reth_wei: int,
    effective_rate_wad: int,
    base_gas: int,
    ek_tick_gas: int,
    ws_tick_gas: int,
    base_fee_wei: int,
    bribe_bps: int,
    min_profit: int,
    min_dual_leg: int,
    curve_ladder: CurveLadderOracle,
) -> bool:
    if not isinstance(entry, Mapping) or set(entry) != _STRATEGY_ENTRY_KEYS:
        return False
    expected_tx_count = 3 if expected_strategy == STRATEGY_CANDIDATE_C else 2
    expected_uses_curve = expected_strategy in CURVE_CANDIDATE_STRATEGIES
    expected_shares_first_hop = expected_strategy == STRATEGY_CANDIDATE_C
    if (
        entry["strategy"] != expected_strategy
        or not _is_pos_int(entry["tx_count"])
        or entry["tx_count"] != expected_tx_count
        or entry["uses_curve_adapter"] is not expected_uses_curve
        or entry["shares_ekubo_first_hop"] is not expected_shares_first_hop
        or type(entry["feasible"]) is not bool
        or type(entry["profitable"]) is not bool
    ):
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
        "shared_first_hop_eth_in_wei",
        "total_eth_in_wei",
        "eth_redeemed_wei",
        "gas_cost_wei",
        "policy_max_bribe_wei",
        "breakeven_base_fee_wei",
    ):
        if not _is_nonneg_dec_str(entry[dec_key]):
            return False
    for signed_key in (
        "shared_first_hop_marginal_slippage_wei",
        "gross_profit_wei",
        "net_profit_wei",
    ):
        if not _is_signed_dec_str(entry[signed_key]):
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

    q_e = int(entry["ekubo_direct_reth_burned_wei"], 10)
    q_v4 = int(entry["univ4_reth_burned_wei"], 10)
    q_c = int(entry["curve_reth_burned_wei"], 10)
    tot_r = int(entry["total_reth_burned_wei"], 10)
    ek_eth = int(entry["ekubo_direct_eth_in_wei"], 10)
    w_v4 = int(entry["univ4_wsteth_in_wei"], 10)
    w_c = int(entry["curve_wsteth_in_wei"], 10)
    w_tot = int(entry["total_wsteth_first_hop_wei"], 10)
    tx2_eth = int(entry["tx2_eth_in_wei"], 10)
    tx3_eth = int(entry["tx3_eth_in_wei"], 10)
    tx3_solo = int(entry["tx3_standalone_eth_in_wei"], 10)
    shared_eth = int(entry["shared_first_hop_eth_in_wei"], 10)
    shared_slip = int(entry["shared_first_hop_marginal_slippage_wei"], 10)
    tot_eth = int(entry["total_eth_in_wei"], 10)
    redeemed = int(entry["eth_redeemed_wei"], 10)
    gross = int(entry["gross_profit_wei"], 10)
    gas_used = int(entry["gas_used"])
    gas_cost = int(entry["gas_cost_wei"], 10)
    net = int(entry["net_profit_wei"], 10)
    bribe = int(entry["policy_max_bribe_wei"], 10)
    breakeven = int(entry["breakeven_base_fee_wei"], 10)
    ek_t = int(entry["ekubo_direct_ticks_crossed"])
    ws_t = int(entry["ekubo_wsteth_ticks_crossed"])
    v4_t = int(entry["univ4_ticks_crossed"])

    feasible = entry["feasible"]
    if not feasible:
        return not (
            type(entry["infeasible_reason"]) is not str
            or not entry["infeasible_reason"]
            or entry["profitable"] is not False
            or q_e != 0
            or q_v4 != 0
            or q_c != 0
            or tot_r != 0
            or ek_eth != 0
            or w_v4 != 0
            or w_c != 0
            or w_tot != 0
            or tx2_eth != 0
            or tx3_eth != 0
            or tx3_solo != 0
            or shared_eth != 0
            or shared_slip != 0
            or tot_eth != 0
            or redeemed != 0
            or gross != 0
            or ek_t != 0
            or ws_t != 0
            or v4_t != 0
            or entry["ekubo_direct_share_bps"] != 0
            or entry["univ4_share_bps"] != 0
            or entry["curve_share_bps"] != 0
            or entry["capacity_utilization_bps"] != 0
            or entry["univ4_leg2_venue"] is not None
            or entry["curve_leg2_venue"] is not None
            or gas_used != base_gas
            or gas_cost != base_gas * base_fee_wei
            or net != -gas_cost
            or bribe != 0
            or breakeven != 0
        )

    if entry["infeasible_reason"] is not None:
        return False

    min_leg = min_dual_leg if min_dual_leg > 0 else 1
    if q_e < min_leg or tot_r != q_e + q_v4 + q_c or tot_r > max_burnable_reth_wei:
        return False

    if expected_strategy == STRATEGY_INCUMBENT_A:
        if (
            q_v4 < min_leg
            or q_c != 0
            or w_v4 <= 0
            or w_c != 0
            or tx3_eth != 0
            or tx3_solo != 0
            or shared_slip != 0
            or type(entry["univ4_leg2_venue"]) is not str
            or not entry["univ4_leg2_venue"]
            or entry["curve_leg2_venue"] is not None
        ):
            return False
    elif expected_strategy == STRATEGY_CANDIDATE_B:
        if (
            q_v4 != 0
            or q_c < min_leg
            or w_v4 != 0
            or w_c <= 0
            or tx3_eth != 0
            or tx3_solo != 0
            or shared_slip != 0
            or v4_t != 0
            or entry["univ4_leg2_venue"] is not None
            or entry["curve_leg2_venue"] != curve_ladder.pool_key
        ):
            return False
    else:
        if (
            q_v4 < min_leg
            or q_c < min_leg
            or w_v4 <= 0
            or w_c <= 0
            or tx2_eth <= 0
            or tx3_eth <= 0
            or tx3_solo <= 0
            or shared_slip != tx3_eth - tx3_solo
            or type(entry["univ4_leg2_venue"]) is not str
            or not entry["univ4_leg2_venue"]
            or entry["curve_leg2_venue"] != curve_ladder.pool_key
        ):
            return False

    # 0-wei Curve conservative interpolation & NO-extrapolation check.
    if q_c > 0:
        if q_c > curve_ladder.max_safe_reth_out_wei:
            return False
        exp_w_c = curve_ladder.quote_exact_out(q_c)
        if exp_w_c is None or w_c != exp_w_c:
            return False

    if (
        w_tot != w_v4 + w_c
        or shared_eth != tx2_eth + tx3_eth
        or tot_eth != ek_eth + shared_eth
        or ek_eth <= 0
        or shared_eth <= 0
        or redeemed != (tot_r * effective_rate_wad) // WAD
        or gross != redeemed - tot_eth
    ):
        return False

    exp_ek_bps, exp_v4_bps, exp_c_bps = _compute_three_way_shares_bps(q_e, q_v4, q_c)
    exp_util_bps = (tot_r * BPS_SCALE) // max_burnable_reth_wei
    exp_gas_used = base_gas + ek_t * ek_tick_gas + (ws_t + v4_t) * ws_tick_gas
    exp_gas_cost = exp_gas_used * base_fee_wei
    exp_net = gross - exp_gas_cost
    exp_prof = exp_net >= min_profit
    exp_bribe = _compute_policy_max_bribe_wei(
        profitable=exp_prof,
        net_profit_wei=exp_net,
        bribe_share_bps=bribe_bps,
        min_net_profit_wei=min_profit,
    )
    exp_be = _compute_breakeven_base_fee_wei(
        feasible=True,
        gross_profit_wei=gross,
        gas_used=exp_gas_used,
        min_net_profit_wei=min_profit,
    )

    return (
        entry["ekubo_direct_share_bps"] == exp_ek_bps
        and entry["univ4_share_bps"] == exp_v4_bps
        and entry["curve_share_bps"] == exp_c_bps
        and entry["capacity_utilization_bps"] == exp_util_bps
        and gas_used == exp_gas_used
        and gas_cost == exp_gas_cost
        and net == exp_net
        and entry["profitable"] is exp_prof
        and bribe == exp_bribe
        and breakeven == exp_be
    )


def verify_reth_tri_deep_curve_eval_report(report: Mapping[str, Any]) -> bool:
    """Fail-closed verifier for ``oasis.reth-tri-deep-curve-eval.v1`` reports."""
    if not isinstance(report, Mapping):
        return False
    if _contains_float(report) or _has_unlocked_nested_authority(report):
        return False
    if set(report) != _REPORT_KEYS:
        return False
    if (
        report["schema"] != TRI_DEEP_CURVE_EVAL_SCHEMA
        or report["disclaimer"] != DISCLAIMER
        or type(report["rpc_cost_usd_micros"]) is not int
        or report["rpc_cost_usd_micros"] != 0
        or report["shadow_only"] is not True
        or report["observation_only"] is not True
        or report["execution_eligible"] is not False
        or report["release_permitted"] is not False
        or report["promotion_evaluated"] is not False
        or report["counts_toward_direct_5bps_gate"] is not False
    ):
        return False
    if not _is_sha256(report["report_sha256"]):
        return False
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != report["report_sha256"]:
        return False

    (
        prov_ok,
        eff_rate,
        same_block_all,
        drift_cv_cl,
        pool_key,
        pool_addr,
    ) = _verify_provenance_section(report["provenance"])
    if not prov_ok:
        return False

    params_ok, params = _verify_parameters_section(report["parameters"])
    if not params_ok:
        return False

    ladder_ok, curve_ladder = _verify_curve_ladder_model(
        report["curve_ladder_model"],
        expected_pool_key=pool_key,
        expected_pool_address=pool_addr,
        expected_max_util_bps=int(params["max_util_bps"]),
    )
    if not ladder_ok or curve_ladder is None:
        return False

    cap = report["capacity_diagnostics"]
    if not isinstance(cap, Mapping) or set(cap) != _CAPACITY_KEYS:
        return False
    for k in (
        "max_surge_deposit_eth_wei",
        "max_surge_burnable_reth_wei",
        "ekubo_direct_max_fillable_reth_wei",
        "univ4_wsteth_reth_max_fillable_reth_wei",
        "wsteth_two_hop_max_fillable_reth_wei",
        "curve_safe_max_reth_wei",
        "curve_two_hop_max_fillable_reth_wei",
        "ekubo_eth_wsteth_max_fillable_wsteth_wei",
    ):
        if not _is_nonneg_dec_str(cap[k]):
            return False
    if type(cap["ekubo_eth_wsteth_hit_tick_cap"]) is not bool:
        return False

    surges: list[int] = params["surges"]
    fees: list[int] = params["fees"]
    max_global_burn = (surges[-1] * WAD) // eff_rate
    if (
        int(cap["max_surge_deposit_eth_wei"], 10) != surges[-1]
        or int(cap["max_surge_burnable_reth_wei"], 10) != max_global_burn
        or int(cap["curve_safe_max_reth_wei"], 10) != curve_ladder.max_safe_reth_out_wei
        or int(cap["curve_two_hop_max_fillable_reth_wei"], 10) > curve_ladder.max_safe_reth_out_wei
        or int(cap["wsteth_two_hop_max_fillable_reth_wei"], 10)
        > int(cap["univ4_wsteth_reth_max_fillable_reth_wei"], 10)
    ):
        return False

    per_surge = report["per_surge_results"]
    if not isinstance(per_surge, list) or len(per_surge) != len(surges):
        return False

    base_gas_by_strat = {
        STRATEGY_INCUMBENT_A: int(params["incumbent_base_gas"]),
        STRATEGY_CANDIDATE_B: int(params["candidate_b_base_gas"]),
        STRATEGY_CANDIDATE_C: int(params["candidate_c_base_gas"]),
    }

    for idx, (surge_row, expected_dep) in enumerate(zip(per_surge, surges, strict=True), 1):
        if not isinstance(surge_row, Mapping) or set(surge_row) != _SURGE_KEYS:
            return False
        expected_burn = (expected_dep * WAD) // eff_rate
        if (
            surge_row["surge_id"] != f"surge_{idx:02d}"
            or not _is_pos_dec_str(surge_row["surge_deposit_eth_wei"])
            or int(surge_row["surge_deposit_eth_wei"], 10) != expected_dep
            or not _is_pos_dec_str(surge_row["max_burnable_reth_wei"])
            or int(surge_row["max_burnable_reth_wei"], 10) != expected_burn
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

            for s_name in EVALUATED_STRATEGIES:
                if not _verify_strategy_entry(
                    strats[s_name],
                    expected_strategy=s_name,
                    max_burnable_reth_wei=expected_burn,
                    effective_rate_wad=eff_rate,
                    base_gas=base_gas_by_strat[s_name],
                    ek_tick_gas=int(params["ek_tick_gas"]),
                    ws_tick_gas=int(params["ws_tick_gas"]),
                    base_fee_wei=expected_fee,
                    bribe_bps=int(params["bribe_bps"]),
                    min_profit=int(params["min_profit"]),
                    min_dual_leg=int(params["min_dual_leg"]),
                    curve_ladder=curve_ladder,
                ):
                    return False

            exp_best, exp_best_net = _select_best_strategy(strats, EVALUATED_STRATEGIES)
            exp_curve_raw, _ = _select_best_strategy(strats, CURVE_CANDIDATE_STRATEGIES)
            exp_best_curve: str | None = (
                None if exp_curve_raw == WINNER_NONE_PROFITABLE else exp_curve_raw
            )
            act_a = _actionable_net(strats[STRATEGY_INCUMBENT_A])
            act_b = _actionable_net(strats[STRATEGY_CANDIDATE_B])
            act_c = _actionable_net(strats[STRATEGY_CANDIDATE_C])
            exp_gain_b = act_b - act_a
            exp_gain_c = act_c - act_a
            exp_best_gain = max(exp_gain_b, exp_gain_c)
            exp_best_bps: int | None = (exp_best_gain * BPS_SCALE) // act_a if act_a > 0 else None

            if (
                cell["best_strategy"] != exp_best
                or cell["best_strategy"] not in VALID_BEST_STRATEGIES
                or not _is_nonneg_dec_str(cell["best_strategy_net_profit_wei"])
                or int(cell["best_strategy_net_profit_wei"], 10) != exp_best_net
                or not _is_nonneg_dec_str(cell["incumbent_net_profit_wei"])
                or int(cell["incumbent_net_profit_wei"], 10) != act_a
                or not _is_signed_dec_str(cell["candidate_b_gain_vs_incumbent_wei"])
                or int(cell["candidate_b_gain_vs_incumbent_wei"], 10) != exp_gain_b
                or not _is_signed_dec_str(cell["candidate_c_gain_vs_incumbent_wei"])
                or int(cell["candidate_c_gain_vs_incumbent_wei"], 10) != exp_gain_c
                or cell["best_curve_strategy"] != exp_best_curve
                or not _is_signed_dec_str(cell["best_curve_gain_vs_incumbent_wei"])
                or int(cell["best_curve_gain_vs_incumbent_wei"], 10) != exp_best_gain
                or cell["best_curve_gain_bps_of_incumbent"] != exp_best_bps
                or (
                    cell["best_curve_gain_bps_of_incumbent"] is not None
                    and not _is_int(cell["best_curve_gain_bps_of_incumbent"])
                )
                or cell["shared_first_hop_marginal_slippage_wei"]
                != strats[STRATEGY_CANDIDATE_C]["shared_first_hop_marginal_slippage_wei"]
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
        verdict_min_surge_eth_wei=int(params["verdict_min_surge"]),
        verdict_reference_base_fee_wei=int(params["verdict_ref_bf"]),
        eip170_executor_remaining_bytes=int(params["eip_rem"]),
        estimated_curve_adapter_bytecode_bytes=int(params["adapter_est"]),
        same_block_all_three=same_block_all,
        block_drift_curve_vs_cl=drift_cv_cl,
    )

    verdict_obj = report["eip170_verdict"]
    if (
        not isinstance(verdict_obj, Mapping)
        or set(verdict_obj) != _EIP170_VERDICT_KEYS
        or dict(verdict_obj) != expected_verdict
        or verdict_obj["curve_adapter_contract_verdict"] not in VALID_CONTRACT_VERDICTS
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


def render_reth_tri_deep_curve_eval_markdown(report: Mapping[str, Any]) -> str:
    """Render a verified ``oasis.reth-tri-deep-curve-eval.v1`` report as zero-float Markdown."""
    if not verify_reth_tri_deep_curve_eval_report(report):
        raise ValueError("refusing to render unverified tri-deep Curve evaluation report")

    prov = report["provenance"]
    params = report["parameters"]
    ladder = report["curve_ladder_model"]
    cap = report["capacity_diagnostics"]
    verdict = report["eip170_verdict"]
    summary = report["summary"]

    cl_sha_short = str(prov["cl_probe_report_sha256"])[:16]
    ws_sha_short = str(prov["wsteth_pools_report_sha256"])[:16]
    cv_sha_short = str(prov["curve_venues_report_sha256"])[:16]
    min_surge_fmt = _fmt_eth(int(verdict["verdict_min_surge_eth_wei"], 10), frac_digits=0)
    ref_bf_fmt = _fmt_gwei(int(verdict["verdict_reference_base_fee_wei"], 10))
    thresh_fmt = _fmt_eth(int(verdict["min_net_gain_wei_threshold"], 10), frac_digits=4)
    q_b_fmt = _fmt_eth(int(verdict["qualifying_max_candidate_b_gain_wei"], 10), signed=True)
    q_c_fmt = _fmt_eth(int(verdict["qualifying_max_candidate_c_gain_wei"], 10), signed=True)
    q_c_unsh_fmt = _fmt_eth(
        int(verdict["qualifying_max_c_unshared_potential_wei"], 10), signed=True
    )
    res_fmt = _fmt_token(int(ladder["reth_reserve_wei"], 10), "rETH")
    cap_res_fmt = _fmt_token(int(ladder["max_safe_reth_by_reserve_wei"], 10), "rETH")
    knot_hi_fmt = _fmt_token(int(ladder["highest_safe_knot_reth_out_wei"], 10), "rETH")
    util_cap_fmt = _fmt_pct_bps(int(ladder["max_safe_reserve_utilization_bps"]))
    max_surge_fmt = _fmt_eth(int(cap["max_surge_deposit_eth_wei"], 10), frac_digits=0)
    ek_cap_fmt = _fmt_token(int(cap["ekubo_direct_max_fillable_reth_wei"], 10), "rETH")
    v4_cap_fmt = _fmt_token(int(cap["univ4_wsteth_reth_max_fillable_reth_wei"], 10), "rETH")
    ws_cap_fmt = _fmt_token(int(cap["wsteth_two_hop_max_fillable_reth_wei"], 10), "rETH")
    cv_cap_fmt = _fmt_token(int(cap["curve_two_hop_max_fillable_reth_wei"], 10), "rETH")
    fh_cap_fmt = _fmt_token(int(cap["ekubo_eth_wsteth_max_fillable_wsteth_wei"], 10), "wstETH")
    floor_fmt = _fmt_token(int(params["min_dual_leg_reth_wei"], 10), "rETH")
    max_gain_fmt = _fmt_eth(int(summary["max_best_curve_gain_vs_incumbent_wei"], 10), signed=True)
    max_gain_bps_fmt = _fmt_bps(summary["max_best_curve_gain_bps_of_incumbent"])
    max_slip_fmt = _fmt_eth(
        int(summary["max_shared_first_hop_marginal_slippage_wei"], 10), signed=True
    )

    lines: list[str] = [
        "# Three-Deep-Pool Curve Second-Leg & EIP-170 Bytecode Economic Evaluation",
        "",
        f"> **Non-Executable Shadow Evaluation:** {report['disclaimer']}",
        "",
        "## 1. Provenance & Cross-Block Alignment",
        "",
        f"- **Schema:** `{report['schema']}`",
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
            f"- **Same Block (All Three):** `{prov['same_block_all_three']}` | "
            f"**Block Drift (Curve vs CL):** `{prov['block_drift_curve_vs_cl']:+d}` | "
            f"**Block Drift (wstETH vs CL):** `{prov['block_drift_wsteth_vs_cl']:+d}`"
        ),
        f"- **Cross-Block Caveat Required:** `{prov['cross_block_caveat_required']}`",
        (
            f"- **Target Curve Pool:** `{prov['target_curve_pool_key']}` "
            f"(`{prov['target_curve_pool_address']}`, `{prov['target_curve_pool_type']}`)"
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
        "## 2. Objective EIP-170 Contract Verdict",
        "",
        f"- **Verdict:** `{verdict['curve_adapter_contract_verdict']}`",
        (
            f"- **EIP-170 Bytecode Margin:** remaining "
            f"`{verdict['eip170_executor_remaining_bytes']} B` - estimated adapter "
            f"`{verdict['estimated_curve_adapter_bytecode_bytes']} B` = projected "
            f"`{verdict['projected_post_adapter_margin_bytes']} B` "
            f"(`bytecode_margin_protected={verdict['bytecode_margin_protected']}`)"
        ),
        (
            f"- **Qualifying Window:** `>= {min_surge_fmt}` at `{ref_bf_fmt}` "
            f"(`{verdict['qualifying_cell_count']}` cells, threshold `{thresh_fmt}`)"
        ),
        f"- **Qualifying Max Candidate B Gain:** `{q_b_fmt}`",
        (
            f"- **Qualifying Max Candidate C Gain:** `{q_c_fmt}` "
            f"(unshared first-hop potential: `{q_c_unsh_fmt}`)"
        ),
        (
            "- **Qualifying Ekubo First-Hop Bottleneck Hit:** "
            f"`{verdict['qualifying_any_ekubo_first_hop_bottleneck']}`"
        ),
        "",
        "## 3. Curve Conservative Piecewise-Linear Ladder & Capacity Diagnostics",
        "",
        (
            f"- **Interpolation Mode:** `{ladder['interpolation_mode']}` "
            f"(`extrapolation_permitted={ladder['extrapolation_permitted']}`)"
        ),
        (
            f"- **Curve Reserve & Safe Cap:** `{res_fmt}` (max safe `{util_cap_fmt}` = "
            f"`{cap_res_fmt}`, highest safe knot = `{knot_hi_fmt}` at "
            f"`max_safe_size_eth={ladder['max_safe_size_eth']}`)"
        ),
        (
            f"- **Max Fillable Capacities (at max surge `{max_surge_fmt}`):** "
            f"Ekubo Direct `{ek_cap_fmt}`, UniV4 Leg 2 `{v4_cap_fmt}`, "
            f"wstETH 2-Hop `{ws_cap_fmt}`, Curve 2-Hop `{cv_cap_fmt}`, "
            f"Shared Ekubo ETH/wstETH `{fh_cap_fmt}` "
            f"(`hit_tick_cap={cap['ekubo_eth_wsteth_hit_tick_cap']}`)"
        ),
        (
            f"- **Gas Schedule:** Incumbent A `{params['incumbent_2tx_base_gas']}` | "
            f"Candidate B `{params['candidate_b_2tx_base_gas']}` | "
            f"Candidate C `{params['candidate_c_3tx_base_gas']}` "
            f"(per-tick: Ekubo `{params['ekubo_per_crossed_tick_gas']}`, "
            f"wstETH `{params['wsteth_per_crossed_tick_gas']}`, dust floor `{floor_fmt}`)"
        ),
        "",
        "## 4. Per-Cell Strategy Comparison",
        "",
        (
            "| Surge | Base Fee | Best Strategy | Incumbent A Net | Cand B Gain | "
            "Cand C Gain | Best Curve Gain (bps) | Shared 1st-Hop Slippage | "
            "1st-Hop Bottleneck |"
        ),
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]

    for surge_row in report["per_surge_results"]:
        dep_str = _fmt_eth(int(surge_row["surge_deposit_eth_wei"], 10), frac_digits=0)
        for cell in surge_row["regimes"]:
            bf_str = _fmt_gwei(int(cell["base_fee_wei"], 10))
            inc_str = _fmt_eth(int(cell["incumbent_net_profit_wei"], 10))
            gb_str = _fmt_eth(int(cell["candidate_b_gain_vs_incumbent_wei"], 10), signed=True)
            gc_str = _fmt_eth(int(cell["candidate_c_gain_vs_incumbent_wei"], 10), signed=True)
            gbest_bps = _fmt_bps(cell["best_curve_gain_bps_of_incumbent"])
            slip_str = _fmt_eth(
                int(cell["shared_first_hop_marginal_slippage_wei"], 10), signed=True
            )
            lines.append(
                f"| {dep_str} | {bf_str} | `{cell['best_strategy']}` | {inc_str} | "
                f"{gb_str} | {gc_str} | {gbest_bps} | {slip_str} | "
                f"`{cell['ekubo_first_hop_bottleneck_hit']}` |"
            )

    lines.extend(
        [
            "",
            "## 5. Grid Summary",
            "",
            (
                f"- **Total Cells:** `{summary['total_cells']}` "
                f"(`{summary['surge_count']}` surges x `{summary['base_fee_count']}` base fees)"
            ),
            (
                f"- **Winners:** Incumbent A `{summary['incumbent_win_count']}` | "
                f"Candidate B `{summary['candidate_b_win_count']}` | "
                f"Candidate C `{summary['candidate_c_win_count']}` | "
                f"None `{summary['none_profitable_count']}`"
            ),
            (
                f"- **Cells Curve Beats Incumbent:** any "
                f"`{summary['cells_any_curve_beats_incumbent']}` "
                f"(B: `{summary['cells_candidate_b_beats_incumbent']}`, "
                f"C: `{summary['cells_candidate_c_beats_incumbent']}`)"
            ),
            f"- **Max Curve Gain vs Incumbent:** `{max_gain_fmt}` ({max_gain_bps_fmt})",
            (
                f"- **Max Shared First-Hop Marginal Slippage:** `{max_slip_fmt}` "
                f"(`bottleneck_cells={summary['cells_ekubo_first_hop_bottleneck_hit']}`)"
            ),
            "",
        ]
    )
    return "\n".join(lines)
