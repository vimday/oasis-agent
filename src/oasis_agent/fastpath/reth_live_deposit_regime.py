"""Live DepositPool exact-size regime & breakeven base-fee frontier analyzer.

Anchors a deterministic small/medium/whale deposit sweep directly to the exact live
``RocketDepositPool.getBalance()`` balance alongside a base-fee ladder (including the block's
exact pinned ``effective_base_fee_wei``), evaluates single-tx (``ekubo_direct_only``,
``wsteth_two_hop_only``) vs ``dual_deep_sequential_2tx`` in ONE compiled Rust FFI call via
:func:`evaluate_dual_deep_whale_splits_rust`, computes exact integer breakeven and 2-tx crossover
base-fee frontiers, and classifies live actionability (``oasis.reth-live-deposit-regime.v1``).

Hard safety & engineering invariants:
- 100% pure Python ``int`` accounting and verification (ZERO ``float``, ZERO ``assert``,
  ZERO true-division ``/``).
- Strict JSON parser rejecting duplicate keys, float literals, and non-finite constants.
- Fail-closed same-block binding across ``cl_probe`` and ``wsteth_pools``
  (``chain_id == 1``, identical ``block_number``, ``block_hash``, ``exchange_rate_wad``,
  ``block_timestamp``, and ``base_fee_wei``) plus optional fail-closed linkage to
  ``oasis.reth-saturn-el-balance-watch.v1`` and ``oasis.reth-whale-exit-osaka-drill.v1``.
- Permanently locked non-authority flags everywhere:
  ``execution_eligible: False``, ``release_permitted: False``, ``promotion_evaluated: False``,
  ``counts_toward_direct_5bps_gate: False``, ``shadow_only: True``, ``observation_only: True``,
  ``rpc_cost_usd_micros: 0``, canonically sealed with ``report_sha256``.
"""

import json
import re
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Final
from urllib.parse import urlsplit

from oasis_agent.fastpath.bridge import FastpathBridge, FastpathUnavailableError
from oasis_agent.fastpath.burn_competition import MAINNET_CHAIN_ID
from oasis_agent.fastpath.cl_multitick_router import UINT256_MAX
from oasis_agent.fastpath.reth_dual_deep_whale import (
    BPS_SCALE,
    DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS,
    DEFAULT_BRIBE_SHARE_BPS,
    DEFAULT_EKUBO_0D_GAS,
    DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
    DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    DEFAULT_MIN_NET_PROFIT_WEI,
    DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI,
    DEFAULT_SPLIT_GRID_STEPS,
    DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
    DEFAULT_WSTETH_TWO_HOP_0D_GAS,
    DEPLOYABLE_STRATEGIES,
    GWEI,
    MAX_MIN_DUAL_LEG_RETH_WEI,
    MAX_PER_CROSSED_TICK_GAS,
    MAX_RUST_DUAL_DEEP_BASE_FEES,
    MAX_RUST_DUAL_DEEP_SURGES,
    MAX_SPLIT_GRID_STEPS,
    MIN_SPLIT_GRID_STEPS,
    MIN_TX_GAS,
    OSAKA_WHALE_DRILL_SCHEMA,
    RUST_DUAL_DEEP_2TX_SCHEMA,
    SINGLE_VENUES,
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
    STRATEGY_EKUBO_DIRECT_ONLY,
    STRATEGY_WSTETH_TWO_HOP_ONLY,
    WAD,
    WINNER_NONE_PROFITABLE,
    WSTETH_POOLS_SNAPSHOT_SCHEMA,
    RustDualDeep2TxBridge,
    analyze_dual_deep_whale_splits,
    evaluate_dual_deep_whale_splits_rust,
    parse_osaka_whale_drill,
    parse_wsteth_pools_snapshot,
)
from oasis_agent.fastpath.reth_saturn_el_balance_watch import (
    EL_BALANCE_WATCH_SCHEMA,
    ROCKET_DEPOSIT_POOL_ADDRESS,
    verify_saturn_el_balance_watch_report,
)
from oasis_agent.fastpath.reth_split_backtest import (
    PROBE_SCHEMA as CL_PROBE_SCHEMA,
)
from oasis_agent.fastpath.reth_split_backtest import (
    parse_probe_orderbook,
)
from oasis_agent.models.common import canonical_json, sha256_hex

REPORT_SCHEMA: Final[str] = "oasis.reth-live-deposit-regime.v1"

DISCLAIMER: Final[str] = (
    "Observation and shadow regime analyzer only: anchors a pure-integer deposit-size and "
    "base-fee frontier sweep to the exact live RocketDepositPool balance over same-block "
    "Mainnet pool snapshots. Contains ZERO private keys, ZERO signing, ZERO broadcasts, "
    "ZERO paid RPC (rpc_cost_usd_micros: 0), and grants ZERO execution, capital, deployment, "
    "or direct-pool 5 bps release authority."
)

MAX_JSON_BYTES: Final[int] = 32 * 1024 * 1024

DEFAULT_REFERENCE_SURGES_ETH_STR: Final[str] = "1,5,10,24,48,72"
DEFAULT_REFERENCE_SURGES_ETH_WEI: Final[tuple[int, ...]] = (
    1 * WAD,
    5 * WAD,
    10 * WAD,
    24 * WAD,
    48 * WAD,
    72 * WAD,
)
DEFAULT_BASE_FEES_GWEI_STR: Final[str] = "0.05,0.2,0.5,1.0,2.0,5.0,10.0"
DEFAULT_BASE_FEES_WEI: Final[tuple[int, ...]] = (
    50_000_000,
    200_000_000,
    500_000_000,
    1_000_000_000,
    2_000_000_000,
    5_000_000_000,
    10_000_000_000,
)

CAPTURE_MODE_OFFLINE: Final[str] = "offline_snapshots"
CAPTURE_MODE_LIVE_MULTICALL3: Final[str] = "live_same_block_multicall3"
VALID_CAPTURE_MODES: Final[frozenset[str]] = frozenset(
    {CAPTURE_MODE_OFFLINE, CAPTURE_MODE_LIVE_MULTICALL3}
)

COMPUTE_BACKEND_RUST: Final[str] = "rust_compiled_ffi"
COMPUTE_BACKEND_PYTHON_FALLBACK: Final[str] = "python_fallback"
VALID_COMPUTE_BACKENDS: Final[frozenset[str]] = frozenset(
    {COMPUTE_BACKEND_RUST, COMPUTE_BACKEND_PYTHON_FALLBACK}
)

DEPOSIT_POOL_SOURCE_EXPLICIT: Final[str] = "explicit_parameter"
DEPOSIT_POOL_SOURCE_EL_BALANCE_WATCH: Final[str] = "el_balance_watch_report"
DEPOSIT_POOL_SOURCE_LIVE_MULTICALL3: Final[str] = "live_multicall3_get_balance"
VALID_DEPOSIT_POOL_SOURCES: Final[frozenset[str]] = frozenset(
    {
        DEPOSIT_POOL_SOURCE_EXPLICIT,
        DEPOSIT_POOL_SOURCE_EL_BALANCE_WATCH,
        DEPOSIT_POOL_SOURCE_LIVE_MULTICALL3,
    }
)

BASE_FEE_SOURCE_PINNED_HEADER: Final[str] = "pinned_block_header"
BASE_FEE_SOURCE_EXPLICIT: Final[str] = "explicit_override"
VALID_BASE_FEE_SOURCES: Final[frozenset[str]] = frozenset(
    {BASE_FEE_SOURCE_PINNED_HEADER, BASE_FEE_SOURCE_EXPLICIT}
)

ACTIONABILITY_ZERO_DEPOSIT_POOL: Final[str] = "zero_deposit_pool"
ACTIONABILITY_UNPROFITABLE_AT_LIVE_BASE_FEE: Final[str] = "unprofitable_at_live_base_fee"
ACTIONABILITY_PROFITABLE_SINGLE_TX_EKUBO: Final[str] = "profitable_single_tx_ekubo"
ACTIONABILITY_PROFITABLE_SINGLE_TX_WSTETH: Final[str] = "profitable_single_tx_wsteth"
ACTIONABILITY_PROFITABLE_DUAL_DEEP_2TX: Final[str] = "profitable_dual_deep_2tx"

VALID_LIVE_ACTIONABILITIES: Final[frozenset[str]] = frozenset(
    {
        ACTIONABILITY_ZERO_DEPOSIT_POOL,
        ACTIONABILITY_UNPROFITABLE_AT_LIVE_BASE_FEE,
        ACTIONABILITY_PROFITABLE_SINGLE_TX_EKUBO,
        ACTIONABILITY_PROFITABLE_SINGLE_TX_WSTETH,
        ACTIONABILITY_PROFITABLE_DUAL_DEEP_2TX,
    }
)

_SINGLE_GAS_SOURCES: Final[frozenset[str]] = frozenset(
    {"explicit_override", "osaka_whale_drill_calibrated", "wave49_osaka_default"}
)
_SEQ_2TX_GAS_SOURCES: Final[frozenset[str]] = frozenset(
    {"explicit_override", "sum_of_single_venue_0d_gas"}
)
_DEPLOYABLE_WINNER_SET: Final[frozenset[str]] = frozenset(
    (*DEPLOYABLE_STRATEGIES, WINNER_NONE_PROFITABLE)
)
_SINGLE_WINNER_SET: Final[frozenset[str]] = frozenset((*SINGLE_VENUES, WINNER_NONE_PROFITABLE))
_STRATEGY_TIE_RANK: Final[dict[str, int]] = {
    STRATEGY_EKUBO_DIRECT_ONLY: 3,
    STRATEGY_WSTETH_TWO_HOP_ONLY: 2,
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX: 1,
}

_ZERO_HASH32: Final[str] = "0x" + "0" * 64
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_POS_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^[1-9][0-9]*$")
_SIGNED_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|-?[1-9][0-9]*)$")
_DEPOSIT_ID_RE: Final[re.Pattern[str]] = re.compile(r"^deposit_[0-9]{2,}$")

_FALSE_AUTHORITY_KEYS: Final[tuple[str, ...]] = (
    "execution_eligible",
    "release_permitted",
    "promotion_evaluated",
    "counts_toward_direct_5bps_gate",
)

_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "disclaimer",
        "shadow_only",
        "observation_only",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
        "rpc_cost_usd_micros",
        "block_binding",
        "provenance",
        "parameters",
        "gas_model",
        "capacity_diagnostics",
        "base_fee_ladder",
        "deposit_sweep",
        "live_deposit_pool_assessment",
        "summary",
        "telemetry",
        "report_sha256",
    }
)

_BLOCK_BINDING_KEYS: Final[frozenset[str]] = frozenset(
    {
        "chain_id",
        "block_number",
        "block_hash",
        "same_block_verified",
        "block_timestamp",
        "pinned_base_fee_wei",
        "effective_base_fee_wei",
        "base_fee_source",
        "cl_probe_exchange_rate_wad",
        "exchange_rate_wad",
        "exchange_rate_overridden",
    }
)

_PROVENANCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "capture_mode",
        "capture_requests_used",
        "capture_rpc_url_redacted",
        "compute_backend",
        "rust_kernel_schema",
        "rust_result_sha256",
        "python_parity_verified",
        "deposit_pool_source",
        "deposit_pool_address",
        "cl_probe_schema",
        "cl_probe_report_sha256",
        "cl_probe_file_sha256",
        "wsteth_pools_schema",
        "wsteth_pools_report_sha256",
        "wsteth_pools_file_sha256",
        "osaka_whale_drill_schema",
        "osaka_whale_drill_report_sha256",
        "osaka_whale_drill_file_sha256",
        "el_balance_watch_schema",
        "el_balance_watch_report_sha256",
        "el_balance_watch_file_sha256",
        "el_balance_watch_block_number",
        "el_balance_watch_block_hash",
        "el_balance_watch_same_block_as_pools",
        "el_balance_watch_block_delta",
        "rpc_cost_usd_micros",
    }
)

_PARAMETERS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "live_deposit_pool_wei",
        "reference_surges_eth_wei",
        "deposit_sweep_eth_wei",
        "reference_base_fees_wei",
        "base_fee_sweep_wei",
        "bribe_share_bps",
        "split_grid_steps",
        "min_net_profit_wei",
        "ekubo_per_crossed_tick_gas",
        "wsteth_per_crossed_tick_gas",
        "dynamic_tick_gas_enabled",
    }
)

_PARAMETERS_KEYS_MIN_DUAL_LEG: Final[frozenset[str]] = _PARAMETERS_KEYS | frozenset(
    {"min_dual_leg_reth_wei"}
)

_GAS_MODEL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "ekubo_0d_gas",
        "ekubo_0d_gas_source",
        "wsteth_two_hop_0d_gas",
        "wsteth_two_hop_0d_gas_source",
        "sequential_2tx_gas",
        "sequential_2tx_gas_source",
        "atomic_1tx_counterfactual_gas",
        "ekubo_per_crossed_tick_gas",
        "wsteth_per_crossed_tick_gas",
    }
)

_CAPACITY_DIAG_KEYS: Final[frozenset[str]] = frozenset(
    {
        "max_surge_deposit_eth_wei",
        "max_surge_burnable_reth_wei",
        "ekubo_direct_max_fillable_reth_wei",
        "wsteth_two_hop_max_fillable_reth_wei",
        "combined_disjoint_max_fillable_reth_wei",
    }
)

_BASE_FEE_LADDER_ROW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "base_fee_wei",
        "is_live_base_fee",
        "is_reference_base_fee",
    }
)

_FRONTIER_LEG_KEYS: Final[frozenset[str]] = frozenset(
    {
        "feasible",
        "profitable",
        "reth_burned_wei",
        "gross_spread_wei",
        "effective_gas",
        "gas_cost_wei",
        "net_profit_wei",
        "policy_max_bribe_wei",
        "breakeven_base_fee_wei",
        "ekubo_ticks_crossed",
        "wsteth_ticks_crossed",
    }
)

_FRONTIER_DUAL_LEG_KEYS: Final[frozenset[str]] = _FRONTIER_LEG_KEYS | frozenset(
    {
        "ekubo_reth_burned_wei",
        "wsteth_reth_burned_wei",
        "ekubo_share_bps",
        "wsteth_share_bps",
    }
)

_FRONTIER_ROW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "base_fee_wei",
        "is_live_base_fee",
        "is_reference_base_fee",
        "winner",
        "winner_net_profit_wei",
        "winner_policy_max_bribe_wei",
        "best_single_venue",
        "best_single_net_profit_wei",
        "dual_2tx_gain_vs_best_single_wei",
        STRATEGY_EKUBO_DIRECT_ONLY,
        STRATEGY_WSTETH_TWO_HOP_ONLY,
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
    }
)

_DEPOSIT_ROW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "deposit_id",
        "deposit_eth_wei",
        "max_burnable_reth_wei",
        "is_live_deposit_pool_size",
        "is_reference_size",
        "live_winner",
        "live_net_profit_wei",
        "live_ekubo_only_net_profit_wei",
        "live_wsteth_only_net_profit_wei",
        "live_dual_2tx_net_profit_wei",
        "live_dual_2tx_gain_vs_best_single_wei",
        "live_best_single_venue",
        "live_best_single_net_profit_wei",
        "live_ekubo_share_bps",
        "live_effective_gas",
        "live_ekubo_ticks_crossed",
        "live_wsteth_ticks_crossed",
        "ekubo_breakeven_base_fee_wei",
        "wsteth_breakeven_base_fee_wei",
        "dual_2tx_breakeven_base_fee_wei",
        "breakeven_base_fee_wei",
        "crossover_reference_single_route",
        "dual_vs_single_crossover_base_fee_wei",
        "frontier",
    }
)

_LIVE_ASSESSMENT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "live_deposit_pool_wei",
        "max_burnable_reth_wei",
        "effective_base_fee_wei",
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
    }
)

_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "deposit_size_count",
        "reference_deposit_count",
        "base_fee_count",
        "frontier_cell_count",
        "live_actionability",
        "profitable_reference_deposit_count_at_live_base_fee",
        "dual_2tx_winning_reference_deposit_count_at_live_base_fee",
        "dual_2tx_winning_frontier_cell_count",
        "ekubo_winning_frontier_cell_count",
        "wsteth_winning_frontier_cell_count",
        "unprofitable_frontier_cell_count",
    }
)

_TELEMETRY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "rust_eval_elapsed_us",
        "evaluated_surges_count",
        "evaluated_base_fees_count",
        "evaluated_cells_count",
    }
)


class StrictJsonError(ValueError):
    """Raised when JSON violates strict integer-only, duplicate-free parsing rules."""


# ---------------------------------------------------------------------------
# Strict JSON parser (zero floats, zero duplicate keys, zero NaN/Infinity)
# ---------------------------------------------------------------------------


def _reject_json_float(token: str) -> object:
    raise StrictJsonError(f"float JSON literal {token!r} is forbidden; use exact integers")


def _reject_json_constant(token: str) -> object:
    raise StrictJsonError(f"non-finite JSON constant {token!r} is forbidden")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise StrictJsonError(f"duplicate JSON key {key!r}")
        out[key] = value
    return out


def strict_json_loads(raw: bytes | str) -> Any:
    """Parse JSON strictly, rejecting floats, NaN/Infinity, and duplicate object keys."""
    if isinstance(raw, bytes):
        if len(raw) > MAX_JSON_BYTES:
            raise StrictJsonError(f"JSON payload exceeds max size ({len(raw)} > {MAX_JSON_BYTES})")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise StrictJsonError(f"JSON payload is not valid UTF-8: {exc}") from exc
    elif isinstance(raw, str):
        if len(raw) > MAX_JSON_BYTES:
            raise StrictJsonError(f"JSON payload exceeds max size ({len(raw)} > {MAX_JSON_BYTES})")
        text = raw
    else:
        raise TypeError(f"JSON payload must be bytes or str, got {type(raw).__name__}")
    try:
        return json.loads(
            text,
            parse_float=_reject_json_float,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except json.JSONDecodeError as exc:
        raise StrictJsonError(f"malformed JSON: {exc}") from exc


# ---------------------------------------------------------------------------
# Authority, scalar, and format validation helpers (pure integer, zero float)
# ---------------------------------------------------------------------------


def _authority_flags() -> dict[str, Any]:
    return {
        "shadow_only": True,
        "observation_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
        "rpc_cost_usd_micros": 0,
    }


def _contains_float(value: object) -> bool:
    if type(value) is float:
        return True
    if isinstance(value, Mapping):
        return any(_contains_float(k) or _contains_float(v) for k, v in value.items())
    if isinstance(value, list | tuple):
        return any(_contains_float(item) for item in value)
    return False


def _has_unlocked_nested_authority(obj: object) -> bool:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if k in _FALSE_AUTHORITY_KEYS and v is not False:
                return True
            if k in {"shadow_only", "observation_only"} and v is not True:
                return True
            if k == "rpc_cost_usd_micros" and (type(v) is not int or v != 0):
                return True
            if _has_unlocked_nested_authority(v):
                return True
        return False
    if isinstance(obj, list | tuple):
        return any(_has_unlocked_nested_authority(item) for item in obj)
    return False


def _strict_int(
    value: object,
    name: str,
    *,
    low: int | None = None,
    high: int | None = None,
) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a strict int, got {type(value).__name__}")
    if low is not None and value < low:
        raise ValueError(f"{name} must be >= {low}, got {value}")
    if high is not None and value > high:
        raise ValueError(f"{name} must be <= {high}, got {value}")
    return value


def _strict_bool(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise TypeError(f"{name} must be a bool, got {type(value).__name__}")
    return value


def _require_sha256(value: object, name: str) -> str:
    if type(value) is not str or _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a 64-char lowercase hex SHA-256")
    return value


def _require_hash32(value: object, name: str) -> str:
    if type(value) is not str or _HASH32_RE.fullmatch(value) is None or value == _ZERO_HASH32:
        raise ValueError(f"{name} must be a non-zero lowercase 0x 64-hex hash")
    return value


def _parse_nonneg_decimal_or_int(value: object, name: str) -> int:
    if type(value) is int:
        return _strict_int(value, name, low=0, high=UINT256_MAX)
    if type(value) is str and _NONNEG_DEC_RE.fullmatch(value) is not None:
        parsed = int(value, 10)
        if parsed > UINT256_MAX:
            raise ValueError(f"{name} exceeds uint256 max")
        return parsed
    raise ValueError(f"{name} must be a non-negative int or base-10 string")


def _parse_pos_decimal_or_int(value: object, name: str) -> int:
    parsed = _parse_nonneg_decimal_or_int(value, name)
    if parsed < 1:
        raise ValueError(f"{name} must be >= 1, got {parsed}")
    return parsed


def _is_nonneg_int(value: object) -> bool:
    return type(value) is int and value >= 0


def _is_pos_int(value: object) -> bool:
    return type(value) is int and value >= 1


def _is_sha256(value: object) -> bool:
    return type(value) is str and _SHA256_RE.fullmatch(value) is not None


def _is_opt_sha256(value: object) -> bool:
    return value is None or _is_sha256(value)


def _is_hash32(value: object) -> bool:
    return type(value) is str and _HASH32_RE.fullmatch(value) is not None and value != _ZERO_HASH32


def _is_nonneg_dec_str(value: object) -> bool:
    return type(value) is str and _NONNEG_DEC_RE.fullmatch(value) is not None


def _is_pos_dec_str(value: object) -> bool:
    return type(value) is str and _POS_DEC_RE.fullmatch(value) is not None


def _is_signed_dec_str(value: object) -> bool:
    return type(value) is str and _SIGNED_DEC_RE.fullmatch(value) is not None


def _is_valid_redacted_https_url(value: object) -> bool:
    if type(value) is not str or not value:
        return False
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname:
        return False
    if parts.username is not None or parts.password is not None:
        return False
    if parts.query or parts.fragment:
        return False
    return parts.path in {"", "/", "/<redacted>"}


# ---------------------------------------------------------------------------
# Pure-integer breakeven, crossover, and actionability math
# ---------------------------------------------------------------------------


def compute_breakeven_base_fee_wei(
    *,
    feasible: bool,
    gross_spread_wei: int,
    effective_gas: int,
) -> int:
    """Exact integer breakeven base fee: ``gross_spread_wei // effective_gas`` if > 0 else 0."""
    _strict_bool(feasible, "feasible")
    _strict_int(gross_spread_wei, "gross_spread_wei")
    _strict_int(effective_gas, "effective_gas", low=0)
    if not feasible or effective_gas <= 0 or gross_spread_wei <= 0:
        return 0
    return gross_spread_wei // effective_gas


def compute_dual_vs_single_crossover_base_fee_wei(
    *,
    dual_feasible: bool,
    dual_gross_spread_wei: int,
    dual_effective_gas: int,
    single_feasible: bool,
    single_gross_spread_wei: int,
    single_effective_gas: int,
) -> int | None:
    """Exact integer 2-tx vs single-tx crossover base fee threshold.

    When ``dual_deep_sequential_2tx`` achieves strictly higher gross spread AND uses strictly
    more gas than the reference best single-tx leg, returns::

        (dual_gross_spread_wei - single_gross_spread_wei)
            // (dual_effective_gas - single_effective_gas)

    Below this base fee ``dual_2tx`` strictly dominates the single-tx leg; above it the
    single-tx leg strictly dominates. Returns ``None`` when no crossover exists.
    """
    _strict_bool(dual_feasible, "dual_feasible")
    _strict_bool(single_feasible, "single_feasible")
    _strict_int(dual_gross_spread_wei, "dual_gross_spread_wei")
    _strict_int(single_gross_spread_wei, "single_gross_spread_wei")
    _strict_int(dual_effective_gas, "dual_effective_gas", low=0)
    _strict_int(single_effective_gas, "single_effective_gas", low=0)
    if not dual_feasible or not single_feasible:
        return None
    if dual_gross_spread_wei <= single_gross_spread_wei:
        return None
    if dual_effective_gas <= single_effective_gas:
        return None
    return (dual_gross_spread_wei - single_gross_spread_wei) // (
        dual_effective_gas - single_effective_gas
    )


def classify_live_actionability(
    *,
    live_deposit_pool_wei: int,
    max_burnable_reth_wei: int,
    live_winner: str,
) -> str:
    """Deterministically classify live DepositPool actionability into one of 5 regimes."""
    _strict_int(live_deposit_pool_wei, "live_deposit_pool_wei", low=0)
    _strict_int(max_burnable_reth_wei, "max_burnable_reth_wei", low=0)
    if live_deposit_pool_wei == 0 or max_burnable_reth_wei == 0:
        return ACTIONABILITY_ZERO_DEPOSIT_POOL
    if live_winner == WINNER_NONE_PROFITABLE:
        return ACTIONABILITY_UNPROFITABLE_AT_LIVE_BASE_FEE
    if live_winner == STRATEGY_EKUBO_DIRECT_ONLY:
        return ACTIONABILITY_PROFITABLE_SINGLE_TX_EKUBO
    if live_winner == STRATEGY_WSTETH_TWO_HOP_ONLY:
        return ACTIONABILITY_PROFITABLE_SINGLE_TX_WSTETH
    if live_winner == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
        return ACTIONABILITY_PROFITABLE_DUAL_DEEP_2TX
    raise ValueError(f"unsupported live_winner: {live_winner!r}")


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


def _select_frontier_winner(
    legs: Mapping[str, Mapping[str, Any]],
    candidates: Sequence[str],
) -> tuple[str, int, int]:
    best_name = WINNER_NONE_PROFITABLE
    best_rank: tuple[int, int] | None = None
    best_net = 0
    best_bribe = 0
    for name in candidates:
        entry = legs[name]
        if entry["profitable"] is not True:
            continue
        net = int(entry["net_profit_wei"], 10)
        rank = (net, _STRATEGY_TIE_RANK[name])
        if best_rank is None or rank > best_rank:
            best_rank = rank
            best_name = name
            best_net = net
            best_bribe = int(entry["policy_max_bribe_wei"], 10)
    return best_name, best_net, best_bribe


def _select_crossover_reference_single_route(
    live_frontier_row: Mapping[str, Any],
) -> str | None:
    """Select the single-tx reference leg for the 2-tx crossover computation.

    Uses ``best_single_venue`` when a single-tx leg is profitable at the pinned base fee;
    otherwise selects the feasible single-tx leg with highest signed ``net_profit_wei``
    at the pinned base fee (tie-breaking ``ekubo_direct_only`` ahead of ``wsteth_two_hop_only``).
    """
    best_single = live_frontier_row["best_single_venue"]
    if best_single in SINGLE_VENUES:
        return str(best_single)
    chosen_name: str | None = None
    chosen_rank: tuple[int, int] | None = None
    for name in SINGLE_VENUES:
        leg = live_frontier_row[name]
        if leg["feasible"] is not True:
            continue
        net = int(leg["net_profit_wei"], 10)
        rank = (net, _STRATEGY_TIE_RANK[name])
        if chosen_rank is None or rank > chosen_rank:
            chosen_rank = rank
            chosen_name = name
    return chosen_name


# ---------------------------------------------------------------------------
# Bridge resolution (compiled Rust FFI default + explicit opt-in Python fallback)
# ---------------------------------------------------------------------------


class _PythonFallbackDualDeep2TxBridge:
    """Explicit opt-in pure-Python fallback forwarding cross-tick dynamic gas & dual-leg floor."""

    def __init__(
        self,
        *,
        cl_probe: Mapping[str, Any],
        wsteth_pools: Mapping[str, Any],
        osaka_whale_drill: Mapping[str, Any] | None,
        verify_input_sha256: bool,
    ) -> None:
        self._cl_probe = cl_probe
        self._wsteth_pools = wsteth_pools
        self._osaka_whale_drill = osaka_whale_drill
        self._verify_input_sha256 = verify_input_sha256

    def evaluate_reth_dual_deep_2tx(self, request: Mapping[str, Any]) -> dict[str, Any]:
        surges = tuple(int(item, 10) for item in request["surge_deposits_eth_wei"])
        fees = tuple(int(item, 10) for item in request["base_fees_wei"])
        ek_tick_gas = int(request.get("ekubo_per_crossed_tick_gas", 0))
        ws_tick_gas = int(request.get("wsteth_per_crossed_tick_gas", 0))
        dynamic_tick_gas = ek_tick_gas > 0 or ws_tick_gas > 0
        min_dual_leg = _parse_nonneg_decimal_or_int(
            request.get("min_dual_leg_reth_wei", "0"),
            "request.min_dual_leg_reth_wei",
        )
        if min_dual_leg > MAX_MIN_DUAL_LEG_RETH_WEI:
            raise ValueError(
                f"request.min_dual_leg_reth_wei must be <= {MAX_MIN_DUAL_LEG_RETH_WEI}, "
                f"got {min_dual_leg}"
            )
        py_report = analyze_dual_deep_whale_splits(
            cl_probe=self._cl_probe,
            wsteth_pools=self._wsteth_pools,
            osaka_whale_drill=self._osaka_whale_drill,
            exchange_rate_wad_override=int(request["exchange_rate_wad"], 10),
            surge_deposits_eth_wei=surges,
            base_fees_wei=fees,
            ekubo_0d_gas_override=int(request["ekubo_0d_gas"]),
            wsteth_two_hop_0d_gas_override=int(request["wsteth_two_hop_0d_gas"]),
            sequential_2tx_gas_override=int(request["sequential_2tx_gas"]),
            atomic_1tx_counterfactual_gas=int(request["atomic_1tx_counterfactual_gas"]),
            ekubo_per_crossed_tick_gas=ek_tick_gas,
            wsteth_per_crossed_tick_gas=ws_tick_gas,
            bribe_share_bps=int(request["bribe_share_bps"]),
            split_grid_steps=int(request["split_grid_steps"]),
            min_net_profit_wei=int(request["min_net_profit_wei"], 10),
            min_dual_leg_reth_wei=min_dual_leg,
            recommend_1tx_savings_threshold_wei=int(
                request["recommend_1tx_savings_threshold_wei"], 10
            ),
            verify_input_sha256=self._verify_input_sha256,
        )
        params_wire: dict[str, Any] = {
            "exchange_rate_wad": str(request["exchange_rate_wad"]),
            "max_ticks_per_pool": int(request["max_ticks_per_pool"]),
            "surge_deposits_eth_wei": list(request["surge_deposits_eth_wei"]),
            "base_fees_wei": list(request["base_fees_wei"]),
            "ekubo_0d_gas": int(request["ekubo_0d_gas"]),
            "wsteth_two_hop_0d_gas": int(request["wsteth_two_hop_0d_gas"]),
            "sequential_2tx_gas": int(request["sequential_2tx_gas"]),
            "atomic_1tx_counterfactual_gas": int(request["atomic_1tx_counterfactual_gas"]),
            "bribe_share_bps": int(request["bribe_share_bps"]),
            "split_grid_steps": int(request["split_grid_steps"]),
            "min_net_profit_wei": str(request["min_net_profit_wei"]),
            "recommend_1tx_savings_threshold_wei": str(
                request["recommend_1tx_savings_threshold_wei"]
            ),
        }
        if dynamic_tick_gas:
            params_wire["ekubo_per_crossed_tick_gas"] = ek_tick_gas
            params_wire["wsteth_per_crossed_tick_gas"] = ws_tick_gas
        if min_dual_leg > 0:
            params_wire["min_dual_leg_reth_wei"] = str(min_dual_leg)
        body: dict[str, Any] = {
            "schema": RUST_DUAL_DEEP_2TX_SCHEMA,
            "shadow_only": True,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
            "parameters": params_wire,
            "capacity_diagnostics": py_report["capacity_diagnostics"],
            "per_surge_results": py_report["per_surge_results"],
            "summary": py_report["summary"],
        }
        return {**body, "result_sha256": sha256_hex(canonical_json(body))}


def _resolve_active_bridge(
    *,
    bridge: RustDualDeep2TxBridge | None,
    allow_python_fallback: bool,
    cl_probe: Mapping[str, Any],
    wsteth_pools: Mapping[str, Any],
    osaka_whale_drill: Mapping[str, Any] | None,
    verify_input_sha256: bool,
) -> tuple[RustDualDeep2TxBridge, str]:
    if bridge is not None:
        if not callable(getattr(bridge, "evaluate_reth_dual_deep_2tx", None)):
            raise TypeError("bridge must expose callable evaluate_reth_dual_deep_2tx")
        if (
            isinstance(bridge, FastpathBridge)
            and getattr(bridge, "_eval_reth_dual_deep_2tx_fn", None) is None
        ):
            raise FastpathUnavailableError(
                f"native library {bridge.lib_path} lacks "
                "oasis_evaluate_reth_dual_deep_2tx_json export"
            )
        return bridge, COMPUTE_BACKEND_RUST

    if allow_python_fallback:
        return (
            _PythonFallbackDualDeep2TxBridge(
                cl_probe=cl_probe,
                wsteth_pools=wsteth_pools,
                osaka_whale_drill=osaka_whale_drill,
                verify_input_sha256=verify_input_sha256,
            ),
            COMPUTE_BACKEND_PYTHON_FALLBACK,
        )

    compiled = FastpathBridge()
    if getattr(compiled, "_eval_reth_dual_deep_2tx_fn", None) is None:
        raise FastpathUnavailableError(
            f"native library {compiled.lib_path} lacks "
            "oasis_evaluate_reth_dual_deep_2tx_json export"
        )
    return compiled, COMPUTE_BACKEND_RUST


# ---------------------------------------------------------------------------
# Fail-closed same-block binding across cl_probe, wsteth_pools, and el_watch
# ---------------------------------------------------------------------------


def _extract_and_bind_same_block(
    *,
    cl_probe: Mapping[str, Any],
    wsteth_pools: Mapping[str, Any],
    verify_input_sha256: bool,
    base_fee_wei_override: int | None,
    exchange_rate_wad_override: int | None,
) -> tuple[dict[str, Any], str, str, int]:
    """Fail-closed verify both pool snapshots and enforce exact same-block Mainnet binding."""
    if not isinstance(cl_probe, Mapping):
        raise TypeError("cl_probe must be a mapping")
    if not isinstance(wsteth_pools, Mapping):
        raise TypeError("wsteth_pools must be a mapping")
    if _contains_float(cl_probe) or _contains_float(wsteth_pools):
        raise ValueError("input pool snapshots must not contain floats")

    if cl_probe.get("chain_id") != MAINNET_CHAIN_ID:
        raise ValueError(f"cl_probe.chain_id must be {MAINNET_CHAIN_ID}")

    book = parse_probe_orderbook(cl_probe, verify_report_sha256=verify_input_sha256)
    wsteth_oracle = parse_wsteth_pools_snapshot(
        wsteth_pools, verify_report_sha256=verify_input_sha256
    )

    ws_chain = wsteth_pools.get("chain_id")
    if ws_chain is not None and (type(ws_chain) is not int or ws_chain != MAINNET_CHAIN_ID):
        raise ValueError(f"wsteth_pools.chain_id must be {MAINNET_CHAIN_ID}")

    ws_block_num = _strict_int(wsteth_pools.get("block_number"), "wsteth_pools.block_number", low=1)
    ws_block_hash = _require_hash32(wsteth_pools.get("block_hash"), "wsteth_pools.block_hash")

    if book.block_number != ws_block_num:
        raise ValueError(
            f"same-block binding failed: cl_probe block_number ({book.block_number}) != "
            f"wsteth_pools block_number ({ws_block_num})"
        )
    if book.block_hash != ws_block_hash:
        raise ValueError(
            f"same-block binding failed: cl_probe block_hash ({book.block_hash}) != "
            f"wsteth_pools block_hash ({ws_block_hash})"
        )

    ws_prov = wsteth_pools.get("provenance")
    ws_timestamp: int | None = None
    ws_base_fee: int | None = None
    ws_exchange_rate: int | None = None
    if ws_prov is not None:
        if not isinstance(ws_prov, Mapping):
            raise TypeError("wsteth_pools.provenance must be a mapping when present")
        prov_chain = ws_prov.get("chain_id")
        if prov_chain is not None and (
            type(prov_chain) is not int or prov_chain != MAINNET_CHAIN_ID
        ):
            raise ValueError(f"wsteth_pools.provenance.chain_id must be {MAINNET_CHAIN_ID}")
        prov_blk = _strict_int(
            ws_prov.get("block_number"), "wsteth_pools.provenance.block_number", low=1
        )
        prov_hash = _require_hash32(ws_prov.get("block_hash"), "wsteth_pools.provenance.block_hash")
        if prov_blk != ws_block_num or prov_hash != ws_block_hash:
            raise ValueError(
                "wsteth_pools.provenance block_number/block_hash disagrees with root block fields"
            )
        raw_ws_ts = ws_prov.get("block_timestamp")
        if raw_ws_ts is not None:
            ws_timestamp = _strict_int(raw_ws_ts, "wsteth_pools.provenance.block_timestamp", low=1)
        raw_ws_bf = ws_prov.get("base_fee_per_gas_wei")
        if raw_ws_bf is not None:
            ws_base_fee = _parse_nonneg_decimal_or_int(
                raw_ws_bf, "wsteth_pools.provenance.base_fee_per_gas_wei"
            )
        raw_ws_rate = ws_prov.get("exchange_rate_wad")
        if raw_ws_rate is not None:
            ws_exchange_rate = _parse_pos_decimal_or_int(
                raw_ws_rate, "wsteth_pools.provenance.exchange_rate_wad"
            )

    if ws_exchange_rate is not None and ws_exchange_rate != book.exchange_rate_wad:
        raise ValueError(
            f"same-block exchange_rate_wad mismatch: cl_probe ({book.exchange_rate_wad}) != "
            f"wsteth_pools ({ws_exchange_rate})"
        )

    cl_block_raw = cl_probe.get("block")
    cl_timestamp: int | None = None
    if isinstance(cl_block_raw, Mapping) and cl_block_raw.get("timestamp") is not None:
        cl_timestamp = _strict_int(cl_block_raw["timestamp"], "cl_probe.block.timestamp", low=1)

    if cl_timestamp is not None and ws_timestamp is not None and cl_timestamp != ws_timestamp:
        raise ValueError(
            f"same-block timestamp mismatch: cl_probe ({cl_timestamp}) != "
            f"wsteth_pools ({ws_timestamp})"
        )
    if (
        book.probe_base_fee_wei is not None
        and ws_base_fee is not None
        and book.probe_base_fee_wei != ws_base_fee
    ):
        raise ValueError(
            f"same-block base_fee mismatch: cl_probe ({book.probe_base_fee_wei}) != "
            f"wsteth_pools ({ws_base_fee})"
        )

    block_timestamp = cl_timestamp if cl_timestamp is not None else ws_timestamp
    pinned_base_fee = (
        book.probe_base_fee_wei if book.probe_base_fee_wei is not None else ws_base_fee
    )

    if base_fee_wei_override is not None:
        effective_base_fee = _strict_int(
            base_fee_wei_override, "base_fee_wei_override", low=0, high=UINT256_MAX
        )
        base_fee_source = BASE_FEE_SOURCE_EXPLICIT
    elif pinned_base_fee is not None:
        effective_base_fee = pinned_base_fee
        base_fee_source = BASE_FEE_SOURCE_PINNED_HEADER
    else:
        raise ValueError(
            "neither cl_probe nor wsteth_pools specifies a block base fee and "
            "base_fee_wei_override was omitted"
        )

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

    block_binding: dict[str, Any] = {
        "chain_id": MAINNET_CHAIN_ID,
        "block_number": book.block_number,
        "block_hash": book.block_hash,
        "same_block_verified": True,
        "block_timestamp": block_timestamp,
        "pinned_base_fee_wei": None if pinned_base_fee is None else str(pinned_base_fee),
        "effective_base_fee_wei": str(effective_base_fee),
        "base_fee_source": base_fee_source,
        "cl_probe_exchange_rate_wad": str(book.exchange_rate_wad),
        "exchange_rate_wad": str(effective_rate),
        "exchange_rate_overridden": exchange_rate_wad_override is not None,
    }
    return block_binding, book.report_sha256, wsteth_oracle.source_sha256, effective_base_fee


# ---------------------------------------------------------------------------
# Frontier & deposit-row construction
# ---------------------------------------------------------------------------


def _build_frontier_leg(
    entry: Mapping[str, Any],
    *,
    strategy: str,
    dynamic_tick_gas: bool,
) -> dict[str, Any]:
    feasible = bool(entry["feasible"])
    gross_wei = int(entry["gross_profit_wei"], 10)
    eff_gas = int(entry["gas_used"])
    be_bf = compute_breakeven_base_fee_wei(
        feasible=feasible,
        gross_spread_wei=gross_wei,
        effective_gas=eff_gas,
    )
    ek_ticks = int(entry["ekubo_ticks_crossed"])
    ws_ticks: int | None
    if strategy == STRATEGY_EKUBO_DIRECT_ONLY:
        ws_ticks = 0
    elif dynamic_tick_gas:
        ws_ticks = int(entry["wsteth_ticks_crossed"])
    else:
        ws_ticks = None

    leg: dict[str, Any] = {
        "feasible": feasible,
        "profitable": bool(entry["profitable"]),
        "reth_burned_wei": str(entry["total_reth_burned_wei"]),
        "gross_spread_wei": str(gross_wei),
        "effective_gas": eff_gas,
        "gas_cost_wei": str(entry["gas_cost_wei"]),
        "net_profit_wei": str(entry["net_profit_wei"]),
        "policy_max_bribe_wei": str(entry["policy_max_bribe_wei"]),
        "breakeven_base_fee_wei": str(be_bf),
        "ekubo_ticks_crossed": ek_ticks,
        "wsteth_ticks_crossed": ws_ticks,
    }
    if strategy == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
        leg["ekubo_reth_burned_wei"] = str(entry["ekubo_reth_burned_wei"])
        leg["wsteth_reth_burned_wei"] = str(entry["wsteth_reth_burned_wei"])
        leg["ekubo_share_bps"] = int(entry["ekubo_share_bps"])
        leg["wsteth_share_bps"] = int(entry["wsteth_share_bps"])
    return leg


def _build_zero_frontier_leg(*, is_dual: bool) -> dict[str, Any]:
    leg: dict[str, Any] = {
        "feasible": False,
        "profitable": False,
        "reth_burned_wei": "0",
        "gross_spread_wei": "0",
        "effective_gas": 0,
        "gas_cost_wei": "0",
        "net_profit_wei": "0",
        "policy_max_bribe_wei": "0",
        "breakeven_base_fee_wei": "0",
        "ekubo_ticks_crossed": 0,
        "wsteth_ticks_crossed": 0,
    }
    if is_dual:
        leg["ekubo_reth_burned_wei"] = "0"
        leg["wsteth_reth_burned_wei"] = "0"
        leg["ekubo_share_bps"] = 0
        leg["wsteth_share_bps"] = 0
    return leg


def _build_deposit_row_from_frontier(
    *,
    deposit_id: str,
    deposit_eth_wei: int,
    max_burnable_reth_wei: int,
    is_live_deposit_pool_size: bool,
    is_reference_size: bool,
    frontier: list[dict[str, Any]],
) -> dict[str, Any]:
    live_rows = [row for row in frontier if row["is_live_base_fee"] is True]
    if len(live_rows) != 1:
        raise ValueError("frontier must contain exactly one is_live_base_fee row")
    live_row = live_rows[0]

    ek_leg = live_row[STRATEGY_EKUBO_DIRECT_ONLY]
    ws_leg = live_row[STRATEGY_WSTETH_TWO_HOP_ONLY]
    dual_leg = live_row[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]

    live_winner = str(live_row["winner"])
    live_net_str = str(live_row["winner_net_profit_wei"])
    if live_winner == WINNER_NONE_PROFITABLE:
        live_ekubo_share_bps = 0
        live_effective_gas = 0
        live_ekubo_ticks_crossed = 0
        live_wsteth_ticks_crossed: int | None = 0
    elif live_winner == STRATEGY_EKUBO_DIRECT_ONLY:
        live_ekubo_share_bps = BPS_SCALE
        live_effective_gas = int(ek_leg["effective_gas"])
        live_ekubo_ticks_crossed = int(ek_leg["ekubo_ticks_crossed"])
        live_wsteth_ticks_crossed = 0
    elif live_winner == STRATEGY_WSTETH_TWO_HOP_ONLY:
        live_ekubo_share_bps = 0
        live_effective_gas = int(ws_leg["effective_gas"])
        live_ekubo_ticks_crossed = int(ws_leg["ekubo_ticks_crossed"])
        live_wsteth_ticks_crossed = ws_leg["wsteth_ticks_crossed"]
    else:
        live_ekubo_share_bps = int(dual_leg["ekubo_share_bps"])
        live_effective_gas = int(dual_leg["effective_gas"])
        live_ekubo_ticks_crossed = int(dual_leg["ekubo_ticks_crossed"])
        live_wsteth_ticks_crossed = dual_leg["wsteth_ticks_crossed"]

    ek_be = int(ek_leg["breakeven_base_fee_wei"], 10)
    ws_be = int(ws_leg["breakeven_base_fee_wei"], 10)
    dual_be = int(dual_leg["breakeven_base_fee_wei"], 10)
    overall_be = max(ek_be, ws_be, dual_be)

    ref_single_route = _select_crossover_reference_single_route(live_row)
    crossover_bf: int | None = None
    if ref_single_route is not None:
        ref_single_leg = live_row[ref_single_route]
        crossover_bf = compute_dual_vs_single_crossover_base_fee_wei(
            dual_feasible=bool(dual_leg["feasible"]),
            dual_gross_spread_wei=int(dual_leg["gross_spread_wei"], 10),
            dual_effective_gas=int(dual_leg["effective_gas"]),
            single_feasible=bool(ref_single_leg["feasible"]),
            single_gross_spread_wei=int(ref_single_leg["gross_spread_wei"], 10),
            single_effective_gas=int(ref_single_leg["effective_gas"]),
        )

    return {
        "deposit_id": deposit_id,
        "deposit_eth_wei": str(deposit_eth_wei),
        "max_burnable_reth_wei": str(max_burnable_reth_wei),
        "is_live_deposit_pool_size": is_live_deposit_pool_size,
        "is_reference_size": is_reference_size,
        "live_winner": live_winner,
        "live_net_profit_wei": live_net_str,
        "live_ekubo_only_net_profit_wei": str(ek_leg["net_profit_wei"]),
        "live_wsteth_only_net_profit_wei": str(ws_leg["net_profit_wei"]),
        "live_dual_2tx_net_profit_wei": str(dual_leg["net_profit_wei"]),
        "live_dual_2tx_gain_vs_best_single_wei": str(live_row["dual_2tx_gain_vs_best_single_wei"]),
        "live_best_single_venue": str(live_row["best_single_venue"]),
        "live_best_single_net_profit_wei": str(live_row["best_single_net_profit_wei"]),
        "live_ekubo_share_bps": live_ekubo_share_bps,
        "live_effective_gas": live_effective_gas,
        "live_ekubo_ticks_crossed": live_ekubo_ticks_crossed,
        "live_wsteth_ticks_crossed": live_wsteth_ticks_crossed,
        "ekubo_breakeven_base_fee_wei": str(ek_be),
        "wsteth_breakeven_base_fee_wei": str(ws_be),
        "dual_2tx_breakeven_base_fee_wei": str(dual_be),
        "breakeven_base_fee_wei": str(overall_be),
        "crossover_reference_single_route": ref_single_route,
        "dual_vs_single_crossover_base_fee_wei": (
            None if crossover_bf is None else str(crossover_bf)
        ),
        "frontier": frontier,
    }


def _compute_live_assessment(
    *,
    deposit_sweep: Sequence[Mapping[str, Any]],
    effective_base_fee_wei: int,
) -> dict[str, Any]:
    live_rows = [row for row in deposit_sweep if row["is_live_deposit_pool_size"] is True]
    if len(live_rows) != 1:
        raise ValueError("deposit_sweep must contain exactly one is_live_deposit_pool_size row")
    live_row = live_rows[0]

    live_dep_wei = int(live_row["deposit_eth_wei"], 10)
    live_max_burn = int(live_row["max_burnable_reth_wei"], 10)
    live_winner = str(live_row["live_winner"])
    actionability = classify_live_actionability(
        live_deposit_pool_wei=live_dep_wei,
        max_burnable_reth_wei=live_max_burn,
        live_winner=live_winner,
    )

    smallest_prof_ref: str | None = None
    smallest_dual_ref: str | None = None
    for row in deposit_sweep:
        if row["is_reference_size"] is not True:
            continue
        winner = row["live_winner"]
        if smallest_prof_ref is None and winner != WINNER_NONE_PROFITABLE:
            smallest_prof_ref = str(row["deposit_eth_wei"])
        if smallest_dual_ref is None and winner == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
            smallest_dual_ref = str(row["deposit_eth_wei"])

    return {
        "live_deposit_pool_wei": str(live_dep_wei),
        "max_burnable_reth_wei": str(live_max_burn),
        "effective_base_fee_wei": str(effective_base_fee_wei),
        "live_actionability": actionability,
        "live_winner": live_winner,
        "live_net_profit_wei": str(live_row["live_net_profit_wei"]),
        "best_single_tx_route": str(live_row["live_best_single_venue"]),
        "best_single_tx_net_profit_wei": str(live_row["live_best_single_net_profit_wei"]),
        "dual_2tx_net_profit_wei": str(live_row["live_dual_2tx_net_profit_wei"]),
        "dual_2tx_gain_vs_best_single_wei": str(live_row["live_dual_2tx_gain_vs_best_single_wei"]),
        "ekubo_breakeven_base_fee_wei": str(live_row["ekubo_breakeven_base_fee_wei"]),
        "wsteth_breakeven_base_fee_wei": str(live_row["wsteth_breakeven_base_fee_wei"]),
        "dual_2tx_breakeven_base_fee_wei": str(live_row["dual_2tx_breakeven_base_fee_wei"]),
        "breakeven_base_fee_wei": str(live_row["breakeven_base_fee_wei"]),
        "crossover_reference_single_route": live_row["crossover_reference_single_route"],
        "dual_vs_single_crossover_base_fee_wei": live_row["dual_vs_single_crossover_base_fee_wei"],
        "smallest_profitable_reference_deposit_wei": smallest_prof_ref,
        "smallest_dual_2tx_winning_reference_deposit_wei": smallest_dual_ref,
    }


def _compute_summary(
    *,
    deposit_sweep: Sequence[Mapping[str, Any]],
    base_fee_ladder: Sequence[Mapping[str, Any]],
    live_actionability: str,
) -> dict[str, Any]:
    ref_count = sum(1 for row in deposit_sweep if row["is_reference_size"] is True)
    prof_ref_count = sum(
        1
        for row in deposit_sweep
        if row["is_reference_size"] is True and row["live_winner"] != WINNER_NONE_PROFITABLE
    )
    dual_ref_count = sum(
        1
        for row in deposit_sweep
        if row["is_reference_size"] is True
        and row["live_winner"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    )
    dual_cells = 0
    ek_cells = 0
    ws_cells = 0
    unprof_cells = 0
    for row in deposit_sweep:
        for cell in row["frontier"]:
            winner = cell["winner"]
            if winner == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
                dual_cells += 1
            elif winner == STRATEGY_EKUBO_DIRECT_ONLY:
                ek_cells += 1
            elif winner == STRATEGY_WSTETH_TWO_HOP_ONLY:
                ws_cells += 1
            else:
                unprof_cells += 1

    return {
        "deposit_size_count": len(deposit_sweep),
        "reference_deposit_count": ref_count,
        "base_fee_count": len(base_fee_ladder),
        "frontier_cell_count": len(deposit_sweep) * len(base_fee_ladder),
        "live_actionability": live_actionability,
        "profitable_reference_deposit_count_at_live_base_fee": prof_ref_count,
        "dual_2tx_winning_reference_deposit_count_at_live_base_fee": dual_ref_count,
        "dual_2tx_winning_frontier_cell_count": dual_cells,
        "ekubo_winning_frontier_cell_count": ek_cells,
        "wsteth_winning_frontier_cell_count": ws_cells,
        "unprofitable_frontier_cell_count": unprof_cells,
    }


def seal_live_deposit_regime_report(body: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` to a pure-integer live deposit regime body."""
    if not isinstance(body, Mapping):
        raise TypeError("report body must be a mapping")
    if _contains_float(body):
        raise ValueError("report body must not contain floats")
    clean = {k: v for k, v in body.items() if k != "report_sha256"}
    return {**clean, "report_sha256": sha256_hex(canonical_json(clean))}


# ---------------------------------------------------------------------------
# Main analyzer entrypoint
# ---------------------------------------------------------------------------


def analyze_live_deposit_regime(
    cl_probe: Mapping[str, Any],
    wsteth_pools: Mapping[str, Any],
    *,
    live_deposit_pool_wei: int | None = None,
    osaka_whale_drill: Mapping[str, Any] | None = None,
    el_balance_watch: Mapping[str, Any] | None = None,
    reference_surges_eth_wei: Sequence[int] = DEFAULT_REFERENCE_SURGES_ETH_WEI,
    base_fees_wei: Sequence[int] = DEFAULT_BASE_FEES_WEI,
    base_fee_wei_override: int | None = None,
    exchange_rate_wad_override: int | None = None,
    ekubo_0d_gas_override: int | None = None,
    wsteth_two_hop_0d_gas_override: int | None = None,
    sequential_2tx_gas_override: int | None = None,
    atomic_1tx_counterfactual_gas: int = DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS,
    ekubo_per_crossed_tick_gas: int = DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
    wsteth_per_crossed_tick_gas: int = DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
    bribe_share_bps: int = DEFAULT_BRIBE_SHARE_BPS,
    split_grid_steps: int = DEFAULT_SPLIT_GRID_STEPS,
    min_net_profit_wei: int = DEFAULT_MIN_NET_PROFIT_WEI,
    min_dual_leg_reth_wei: int = DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    bridge: RustDualDeep2TxBridge | None = None,
    allow_python_fallback: bool = False,
    verify_input_sha256: bool = True,
    verify_python_parity: bool = False,
    cl_probe_file_sha256: str | None = None,
    wsteth_pools_file_sha256: str | None = None,
    osaka_whale_drill_file_sha256: str | None = None,
    el_balance_watch_file_sha256: str | None = None,
    capture_mode: str = CAPTURE_MODE_OFFLINE,
    capture_requests_used: int = 0,
    capture_rpc_url_redacted: str | None = None,
    deposit_pool_source_override: str | None = None,
    perf_counter_ns: Callable[[], int] = time.perf_counter_ns,
) -> dict[str, Any]:
    """Run pure-integer Live DepositPool Exact-Size Regime & Breakeven Base-Fee Frontier analysis.

    Verifies ``cl_probe`` & ``wsteth_pools`` fail-closed under strict same-block Mainnet binding,
    optionally links and verifies ``el_balance_watch`` and ``osaka_whale_drill``, evaluates the
    entire deduplicated ``deposit_sweep x base_fee_sweep`` matrix in ONE compiled Rust FFI call,
    computes exact integer breakeven and 2-tx crossover base-fee thresholds, classifies live
    actionability, and seals the report with canonical ``report_sha256``.
    """
    _strict_bool(allow_python_fallback, "allow_python_fallback")
    _strict_bool(verify_input_sha256, "verify_input_sha256")
    _strict_bool(verify_python_parity, "verify_python_parity")

    if capture_mode not in VALID_CAPTURE_MODES:
        raise ValueError(f"unsupported capture_mode: {capture_mode!r}")
    checked_requests = _strict_int(capture_requests_used, "capture_requests_used", low=0)
    if capture_mode == CAPTURE_MODE_OFFLINE:
        if checked_requests != 0:
            raise ValueError("offline capture_mode requires capture_requests_used == 0")
        if capture_rpc_url_redacted is not None:
            raise ValueError("offline capture_mode requires capture_rpc_url_redacted to be None")
    else:
        if checked_requests < 1:
            raise ValueError("live capture_mode requires capture_requests_used >= 1")
        if not _is_valid_redacted_https_url(capture_rpc_url_redacted):
            raise ValueError("live capture_mode requires a valid redacted plain HTTPS RPC URL")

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
    checked_min_dual_leg = _strict_int(
        min_dual_leg_reth_wei,
        "min_dual_leg_reth_wei",
        low=0,
        high=MAX_MIN_DUAL_LEG_RETH_WEI,
    )
    checked_1tx_gas = _strict_int(
        atomic_1tx_counterfactual_gas, "atomic_1tx_counterfactual_gas", low=MIN_TX_GAS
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
    dynamic_tick_gas = checked_ek_tick_gas > 0 or checked_ws_tick_gas > 0

    for file_sha_val, label in (
        (cl_probe_file_sha256, "cl_probe_file_sha256"),
        (wsteth_pools_file_sha256, "wsteth_pools_file_sha256"),
        (osaka_whale_drill_file_sha256, "osaka_whale_drill_file_sha256"),
        (el_balance_watch_file_sha256, "el_balance_watch_file_sha256"),
    ):
        if file_sha_val is not None:
            _require_sha256(file_sha_val, label)

    if not reference_surges_eth_wei:
        raise ValueError("reference_surges_eth_wei must be non-empty")
    checked_ref_surges = [
        _strict_int(dep, f"reference_surges_eth_wei[{idx}]", low=1, high=UINT256_MAX)
        for idx, dep in enumerate(reference_surges_eth_wei)
    ]
    sorted_ref_surges = tuple(sorted(set(checked_ref_surges)))
    ref_surges_set = frozenset(sorted_ref_surges)

    if not base_fees_wei:
        raise ValueError("base_fees_wei must be non-empty")
    checked_ref_fees = [
        _strict_int(fee, f"base_fees_wei[{idx}]", low=0, high=UINT256_MAX)
        for idx, fee in enumerate(base_fees_wei)
    ]
    sorted_ref_fees = tuple(sorted(set(checked_ref_fees)))
    ref_fees_set = frozenset(sorted_ref_fees)

    # Same-block binding across cl_probe and wsteth_pools.
    block_binding, cl_probe_sha, wsteth_pools_sha, effective_base_fee_wei = (
        _extract_and_bind_same_block(
            cl_probe=cl_probe,
            wsteth_pools=wsteth_pools,
            verify_input_sha256=verify_input_sha256,
            base_fee_wei_override=base_fee_wei_override,
            exchange_rate_wad_override=exchange_rate_wad_override,
        )
    )
    effective_rate = int(block_binding["exchange_rate_wad"], 10)
    cl_probe_rate = int(block_binding["cl_probe_exchange_rate_wad"], 10)
    pinned_block_number = int(block_binding["block_number"])
    pinned_block_hash = str(block_binding["block_hash"])
    pinned_block_ts = block_binding["block_timestamp"]
    pinned_base_fee_str = block_binding["pinned_base_fee_wei"]

    # Optional fail-closed Osaka whale drill gas calibration.
    parsed_drill = (
        None
        if osaka_whale_drill is None
        else parse_osaka_whale_drill(osaka_whale_drill, verify_report_sha256=verify_input_sha256)
    )
    if parsed_drill is None and osaka_whale_drill_file_sha256 is not None:
        raise ValueError("osaka_whale_drill_file_sha256 requires osaka_whale_drill")

    # Optional fail-closed el_balance_watch linkage + exact live_deposit_pool_wei resolution.
    if el_balance_watch is None and live_deposit_pool_wei is None:
        raise ValueError("must provide live_deposit_pool_wei or el_balance_watch")
    if el_balance_watch is None and el_balance_watch_file_sha256 is not None:
        raise ValueError("el_balance_watch_file_sha256 requires el_balance_watch")

    el_watch_schema: str | None = None
    el_watch_sha: str | None = None
    el_watch_block_number: int | None = None
    el_watch_block_hash: str | None = None
    el_watch_same_block: bool | None = None
    el_watch_block_delta: int | None = None

    if el_balance_watch is not None:
        if not verify_saturn_el_balance_watch_report(el_balance_watch):
            raise ValueError("el_balance_watch failed fail-closed verification")
        watch_current = el_balance_watch["current_el"]
        watch_dep_wei = _parse_nonneg_decimal_or_int(
            watch_current["deposit_pool_balance_wei"],
            "el_balance_watch.current_el.deposit_pool_balance_wei",
        )
        if live_deposit_pool_wei is not None:
            checked_live_dep = _strict_int(
                live_deposit_pool_wei, "live_deposit_pool_wei", low=0, high=UINT256_MAX
            )
            if checked_live_dep != watch_dep_wei:
                raise ValueError(
                    f"live_deposit_pool_wei ({checked_live_dep}) disagrees with "
                    f"el_balance_watch current_el.deposit_pool_balance_wei ({watch_dep_wei})"
                )
        effective_live_dep_wei = watch_dep_wei
        el_watch_schema = EL_BALANCE_WATCH_SCHEMA
        el_watch_sha = str(el_balance_watch["report_sha256"])
        el_watch_block_number = int(watch_current["block_number"])
        el_watch_block_hash = str(watch_current["block_hash"])
        el_watch_block_delta = el_watch_block_number - pinned_block_number
        if el_watch_block_number == pinned_block_number:
            if el_watch_block_hash != pinned_block_hash:
                raise ValueError(
                    f"el_balance_watch same-height block_hash mismatch: "
                    f"pools={pinned_block_hash} != el_watch={el_watch_block_hash}"
                )
            watch_rate = int(watch_current["reth_exchange_rate_wad"], 10)
            if watch_rate != cl_probe_rate:
                raise ValueError(
                    f"el_balance_watch same-block exchange_rate_wad mismatch: "
                    f"pools={cl_probe_rate} != el_watch={watch_rate}"
                )
            if pinned_base_fee_str is not None:
                watch_bf = int(watch_current["base_fee_wei"], 10)
                if watch_bf != int(pinned_base_fee_str, 10):
                    raise ValueError(
                        f"el_balance_watch same-block base_fee_wei mismatch: "
                        f"pools={pinned_base_fee_str} != el_watch={watch_bf}"
                    )
            if pinned_block_ts is not None and int(watch_current["block_timestamp"]) != int(
                pinned_block_ts
            ):
                raise ValueError(
                    f"el_balance_watch same-block timestamp mismatch: "
                    f"pools={pinned_block_ts} != el_watch={watch_current['block_timestamp']}"
                )
            el_watch_same_block = True
        else:
            el_watch_same_block = False
        deposit_pool_source = (
            DEPOSIT_POOL_SOURCE_EL_BALANCE_WATCH
            if deposit_pool_source_override is None
            else deposit_pool_source_override
        )
    else:
        effective_live_dep_wei = _strict_int(
            live_deposit_pool_wei, "live_deposit_pool_wei", low=0, high=UINT256_MAX
        )
        deposit_pool_source = (
            DEPOSIT_POOL_SOURCE_EXPLICIT
            if deposit_pool_source_override is None
            else deposit_pool_source_override
        )

    if deposit_pool_source not in VALID_DEPOSIT_POOL_SOURCES:
        raise ValueError(f"unsupported deposit_pool_source: {deposit_pool_source!r}")
    if deposit_pool_source == DEPOSIT_POOL_SOURCE_EL_BALANCE_WATCH and el_balance_watch is None:
        raise ValueError("el_balance_watch_report source requires el_balance_watch")

    # Resolve gas schedule with exact provenance.
    if ekubo_0d_gas_override is not None:
        ekubo_gas = _strict_int(ekubo_0d_gas_override, "ekubo_0d_gas_override", low=MIN_TX_GAS)
        ekubo_gas_src = "explicit_override"
    elif parsed_drill is not None:
        ekubo_gas = parsed_drill.ekubo_0d_gas
        ekubo_gas_src = "osaka_whale_drill_calibrated"
    else:
        ekubo_gas = DEFAULT_EKUBO_0D_GAS
        ekubo_gas_src = "wave49_osaka_default"

    if wsteth_two_hop_0d_gas_override is not None:
        wsteth_gas = _strict_int(
            wsteth_two_hop_0d_gas_override, "wsteth_two_hop_0d_gas_override", low=MIN_TX_GAS
        )
        wsteth_gas_src = "explicit_override"
    elif parsed_drill is not None:
        wsteth_gas = parsed_drill.wsteth_two_hop_0d_gas
        wsteth_gas_src = "osaka_whale_drill_calibrated"
    else:
        wsteth_gas = DEFAULT_WSTETH_TWO_HOP_0D_GAS
        wsteth_gas_src = "wave49_osaka_default"

    if sequential_2tx_gas_override is not None:
        seq_2tx_gas = _strict_int(
            sequential_2tx_gas_override, "sequential_2tx_gas_override", low=2 * MIN_TX_GAS
        )
        seq_2tx_gas_src = "explicit_override"
    else:
        seq_2tx_gas = ekubo_gas + wsteth_gas
        seq_2tx_gas_src = "sum_of_single_venue_0d_gas"

    # Build sorted deduplicated deposit sweep & base-fee ladder.
    for dep in sorted_ref_surges:
        if (dep * WAD) // effective_rate <= 0:
            raise ValueError(
                f"reference surge {dep} yields 0 max_burnable_reth_wei at rate {effective_rate}"
            )

    live_max_burnable = (effective_live_dep_wei * WAD) // effective_rate
    sorted_all_deposits = tuple(sorted({*sorted_ref_surges, effective_live_dep_wei}))
    rust_surges_wei: tuple[int, ...] = (
        sorted_all_deposits if live_max_burnable >= 1 else sorted_ref_surges
    )
    if not (1 <= len(rust_surges_wei) <= MAX_RUST_DUAL_DEEP_SURGES):
        raise ValueError(
            f"evaluated deposit sweep size must be in 1..={MAX_RUST_DUAL_DEEP_SURGES}, "
            f"got {len(rust_surges_wei)}"
        )

    sorted_all_fees = tuple(sorted({*sorted_ref_fees, effective_base_fee_wei}))
    if not (1 <= len(sorted_all_fees) <= MAX_RUST_DUAL_DEEP_BASE_FEES):
        raise ValueError(
            f"base_fee sweep size must be in 1..={MAX_RUST_DUAL_DEEP_BASE_FEES}, "
            f"got {len(sorted_all_fees)}"
        )

    # Single compiled Rust FFI evaluation across the entire matrix!
    active_bridge, compute_backend = _resolve_active_bridge(
        bridge=bridge,
        allow_python_fallback=allow_python_fallback,
        cl_probe=cl_probe,
        wsteth_pools=wsteth_pools,
        osaka_whale_drill=osaka_whale_drill,
        verify_input_sha256=verify_input_sha256,
    )
    t0_ns = perf_counter_ns()
    rust_result = evaluate_dual_deep_whale_splits_rust(
        active_bridge,
        cl_probe=cl_probe,
        wsteth_pools=wsteth_pools,
        osaka_whale_drill=osaka_whale_drill,
        exchange_rate_wad_override=exchange_rate_wad_override,
        surge_deposits_eth_wei=rust_surges_wei,
        base_fees_wei=sorted_all_fees,
        ekubo_0d_gas_override=ekubo_gas,
        wsteth_two_hop_0d_gas_override=wsteth_gas,
        sequential_2tx_gas_override=seq_2tx_gas,
        atomic_1tx_counterfactual_gas=checked_1tx_gas,
        ekubo_per_crossed_tick_gas=checked_ek_tick_gas,
        wsteth_per_crossed_tick_gas=checked_ws_tick_gas,
        bribe_share_bps=checked_bribe_bps,
        split_grid_steps=checked_grid_steps,
        min_net_profit_wei=checked_min_profit,
        min_dual_leg_reth_wei=checked_min_dual_leg,
        recommend_1tx_savings_threshold_wei=DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI,
        verify_input_sha256=verify_input_sha256,
        verify_python_parity=verify_python_parity,
    )
    elapsed_us = max(0, (perf_counter_ns() - t0_ns) // 1_000)

    # Index evaluated surge records by exact deposit wei.
    surge_by_dep_wei: dict[int, Mapping[str, Any]] = {
        int(rec["surge_deposit_eth_wei"], 10): rec for rec in rust_result["per_surge_results"]
    }

    base_fee_ladder: list[dict[str, Any]] = [
        {
            "base_fee_wei": str(fee),
            "is_live_base_fee": fee == effective_base_fee_wei,
            "is_reference_base_fee": fee in ref_fees_set,
        }
        for fee in sorted_all_fees
    ]

    deposit_sweep: list[dict[str, Any]] = []
    for idx, dep_wei in enumerate(sorted_all_deposits, start=1):
        dep_id = f"deposit_{idx:02d}"
        max_burn = (dep_wei * WAD) // effective_rate
        is_live_dep = dep_wei == effective_live_dep_wei
        is_ref_dep = dep_wei in ref_surges_set

        frontier: list[dict[str, Any]] = []
        if max_burn == 0:
            frontier.extend(
                {
                    "base_fee_wei": str(fee),
                    "is_live_base_fee": fee == effective_base_fee_wei,
                    "is_reference_base_fee": fee in ref_fees_set,
                    "winner": WINNER_NONE_PROFITABLE,
                    "winner_net_profit_wei": "0",
                    "winner_policy_max_bribe_wei": "0",
                    "best_single_venue": WINNER_NONE_PROFITABLE,
                    "best_single_net_profit_wei": "0",
                    "dual_2tx_gain_vs_best_single_wei": "0",
                    STRATEGY_EKUBO_DIRECT_ONLY: _build_zero_frontier_leg(is_dual=False),
                    STRATEGY_WSTETH_TWO_HOP_ONLY: _build_zero_frontier_leg(is_dual=False),
                    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX: _build_zero_frontier_leg(is_dual=True),
                }
                for fee in sorted_all_fees
            )
        else:
            surge_rec = surge_by_dep_wei[dep_wei]
            for reg, fee in zip(surge_rec["regimes"], sorted_all_fees, strict=True):
                strats = reg["strategies"]
                ek_leg = _build_frontier_leg(
                    strats[STRATEGY_EKUBO_DIRECT_ONLY],
                    strategy=STRATEGY_EKUBO_DIRECT_ONLY,
                    dynamic_tick_gas=dynamic_tick_gas,
                )
                ws_leg = _build_frontier_leg(
                    strats[STRATEGY_WSTETH_TWO_HOP_ONLY],
                    strategy=STRATEGY_WSTETH_TWO_HOP_ONLY,
                    dynamic_tick_gas=dynamic_tick_gas,
                )
                dual_leg = _build_frontier_leg(
                    strats[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX],
                    strategy=STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
                    dynamic_tick_gas=dynamic_tick_gas,
                )
                frontier.append(
                    {
                        "base_fee_wei": str(fee),
                        "is_live_base_fee": fee == effective_base_fee_wei,
                        "is_reference_base_fee": fee in ref_fees_set,
                        "winner": str(reg["winner_deployable_today"]),
                        "winner_net_profit_wei": str(reg["winner_deployable_today_net_profit_wei"]),
                        "winner_policy_max_bribe_wei": str(
                            reg["winner_deployable_today_policy_max_bribe_wei"]
                        ),
                        "best_single_venue": str(reg["best_single_venue"]),
                        "best_single_net_profit_wei": str(reg["best_single_net_profit_wei"]),
                        "dual_2tx_gain_vs_best_single_wei": str(
                            reg["dual_2tx_gain_vs_best_single_wei"]
                        ),
                        STRATEGY_EKUBO_DIRECT_ONLY: ek_leg,
                        STRATEGY_WSTETH_TWO_HOP_ONLY: ws_leg,
                        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX: dual_leg,
                    }
                )

        deposit_sweep.append(
            _build_deposit_row_from_frontier(
                deposit_id=dep_id,
                deposit_eth_wei=dep_wei,
                max_burnable_reth_wei=max_burn,
                is_live_deposit_pool_size=is_live_dep,
                is_reference_size=is_ref_dep,
                frontier=frontier,
            )
        )

    live_assessment = _compute_live_assessment(
        deposit_sweep=deposit_sweep,
        effective_base_fee_wei=effective_base_fee_wei,
    )
    summary = _compute_summary(
        deposit_sweep=deposit_sweep,
        base_fee_ladder=base_fee_ladder,
        live_actionability=str(live_assessment["live_actionability"]),
    )

    parameters_doc: dict[str, Any] = {
        "live_deposit_pool_wei": str(effective_live_dep_wei),
        "reference_surges_eth_wei": [str(dep) for dep in sorted_ref_surges],
        "deposit_sweep_eth_wei": [str(dep) for dep in sorted_all_deposits],
        "reference_base_fees_wei": [str(fee) for fee in sorted_ref_fees],
        "base_fee_sweep_wei": [str(fee) for fee in sorted_all_fees],
        "bribe_share_bps": checked_bribe_bps,
        "split_grid_steps": checked_grid_steps,
        "min_net_profit_wei": str(checked_min_profit),
        "ekubo_per_crossed_tick_gas": checked_ek_tick_gas,
        "wsteth_per_crossed_tick_gas": checked_ws_tick_gas,
        "dynamic_tick_gas_enabled": dynamic_tick_gas,
    }
    if checked_min_dual_leg > 0:
        parameters_doc["min_dual_leg_reth_wei"] = str(checked_min_dual_leg)

    body: dict[str, Any] = {
        "schema": REPORT_SCHEMA,
        "disclaimer": DISCLAIMER,
        **_authority_flags(),
        "block_binding": block_binding,
        "provenance": {
            "capture_mode": capture_mode,
            "capture_requests_used": checked_requests,
            "capture_rpc_url_redacted": capture_rpc_url_redacted,
            "compute_backend": compute_backend,
            "rust_kernel_schema": RUST_DUAL_DEEP_2TX_SCHEMA,
            "rust_result_sha256": str(rust_result["result_sha256"]),
            "python_parity_verified": verify_python_parity,
            "deposit_pool_source": deposit_pool_source,
            "deposit_pool_address": ROCKET_DEPOSIT_POOL_ADDRESS,
            "cl_probe_schema": CL_PROBE_SCHEMA,
            "cl_probe_report_sha256": cl_probe_sha,
            "cl_probe_file_sha256": cl_probe_file_sha256,
            "wsteth_pools_schema": WSTETH_POOLS_SNAPSHOT_SCHEMA,
            "wsteth_pools_report_sha256": wsteth_pools_sha,
            "wsteth_pools_file_sha256": wsteth_pools_file_sha256,
            "osaka_whale_drill_schema": (
                None if parsed_drill is None else OSAKA_WHALE_DRILL_SCHEMA
            ),
            "osaka_whale_drill_report_sha256": (
                None if parsed_drill is None else parsed_drill.report_sha256
            ),
            "osaka_whale_drill_file_sha256": osaka_whale_drill_file_sha256,
            "el_balance_watch_schema": el_watch_schema,
            "el_balance_watch_report_sha256": el_watch_sha,
            "el_balance_watch_file_sha256": el_balance_watch_file_sha256,
            "el_balance_watch_block_number": el_watch_block_number,
            "el_balance_watch_block_hash": el_watch_block_hash,
            "el_balance_watch_same_block_as_pools": el_watch_same_block,
            "el_balance_watch_block_delta": el_watch_block_delta,
            "rpc_cost_usd_micros": 0,
        },
        "parameters": parameters_doc,
        "gas_model": {
            "ekubo_0d_gas": ekubo_gas,
            "ekubo_0d_gas_source": ekubo_gas_src,
            "wsteth_two_hop_0d_gas": wsteth_gas,
            "wsteth_two_hop_0d_gas_source": wsteth_gas_src,
            "sequential_2tx_gas": seq_2tx_gas,
            "sequential_2tx_gas_source": seq_2tx_gas_src,
            "atomic_1tx_counterfactual_gas": checked_1tx_gas,
            "ekubo_per_crossed_tick_gas": checked_ek_tick_gas,
            "wsteth_per_crossed_tick_gas": checked_ws_tick_gas,
        },
        "capacity_diagnostics": dict(rust_result["capacity_diagnostics"]),
        "base_fee_ladder": base_fee_ladder,
        "deposit_sweep": deposit_sweep,
        "live_deposit_pool_assessment": live_assessment,
        "summary": summary,
        "telemetry": {
            "rust_eval_elapsed_us": elapsed_us,
            "evaluated_surges_count": len(rust_surges_wei),
            "evaluated_base_fees_count": len(sorted_all_fees),
            "evaluated_cells_count": len(rust_surges_wei) * len(sorted_all_fees),
        },
    }
    return seal_live_deposit_regime_report(body)


# ---------------------------------------------------------------------------
# Fail-closed verifier
# ---------------------------------------------------------------------------


def _verify_frontier_leg(
    leg: object,
    *,
    strategy: str,
    zero_capacity: bool,
    max_burnable_reth_wei: int,
    base_0d_gas: int,
    base_fee_wei: int,
    bribe_share_bps: int,
    min_net_profit_wei: int,
    ekubo_per_crossed_tick_gas: int,
    wsteth_per_crossed_tick_gas: int,
    dynamic_tick_gas: bool,
    min_dual_leg_reth_wei: int = 0,
) -> bool:
    is_dual = strategy == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    expected_keys = _FRONTIER_DUAL_LEG_KEYS if is_dual else _FRONTIER_LEG_KEYS
    if not isinstance(leg, Mapping) or set(leg) != expected_keys:
        return False
    if type(leg["feasible"]) is not bool or type(leg["profitable"]) is not bool:
        return False
    if (
        not _is_nonneg_dec_str(leg["reth_burned_wei"])
        or not _is_signed_dec_str(leg["gross_spread_wei"])
        or not _is_nonneg_int(leg["effective_gas"])
        or not _is_nonneg_dec_str(leg["gas_cost_wei"])
        or not _is_signed_dec_str(leg["net_profit_wei"])
        or not _is_nonneg_dec_str(leg["policy_max_bribe_wei"])
        or not _is_nonneg_dec_str(leg["breakeven_base_fee_wei"])
        or not _is_nonneg_int(leg["ekubo_ticks_crossed"])
    ):
        return False

    feasible = leg["feasible"]
    profitable = leg["profitable"]
    reth_burned = int(leg["reth_burned_wei"], 10)
    gross_wei = int(leg["gross_spread_wei"], 10)
    eff_gas = leg["effective_gas"]
    gas_cost = int(leg["gas_cost_wei"], 10)
    net_wei = int(leg["net_profit_wei"], 10)
    bribe_wei = int(leg["policy_max_bribe_wei"], 10)
    be_bf = int(leg["breakeven_base_fee_wei"], 10)
    ek_ticks = leg["ekubo_ticks_crossed"]
    ws_ticks = leg["wsteth_ticks_crossed"]

    if zero_capacity:
        if (
            feasible is not False
            or profitable is not False
            or reth_burned != 0
            or gross_wei != 0
            or eff_gas != 0
            or gas_cost != 0
            or net_wei != 0
            or bribe_wei != 0
            or be_bf != 0
            or ek_ticks != 0
            or ws_ticks != 0
            or type(ws_ticks) is not int
        ):
            return False
        return not (
            is_dual
            and (
                leg["ekubo_reth_burned_wei"] != "0"
                or leg["wsteth_reth_burned_wei"] != "0"
                or type(leg["ekubo_share_bps"]) is not int
                or type(leg["wsteth_share_bps"]) is not int
                or leg["ekubo_share_bps"] != 0
                or leg["wsteth_share_bps"] != 0
            )
        )

    if strategy == STRATEGY_EKUBO_DIRECT_ONLY:
        if type(ws_ticks) is not int or ws_ticks != 0:
            return False
        expected_gas = base_0d_gas + ek_ticks * ekubo_per_crossed_tick_gas
    elif strategy == STRATEGY_WSTETH_TWO_HOP_ONLY:
        if ek_ticks != 0:
            return False
        if dynamic_tick_gas:
            if not _is_nonneg_int(ws_ticks):
                return False
            expected_gas = base_0d_gas + int(ws_ticks) * wsteth_per_crossed_tick_gas
        else:
            if ws_ticks is not None:
                return False
            expected_gas = base_0d_gas
    else:
        if dynamic_tick_gas:
            if not _is_nonneg_int(ws_ticks):
                return False
            expected_gas = (
                base_0d_gas
                + ek_ticks * ekubo_per_crossed_tick_gas
                + int(ws_ticks) * wsteth_per_crossed_tick_gas
            )
        else:
            if ws_ticks is not None:
                return False
            expected_gas = base_0d_gas

    if eff_gas != expected_gas:
        return False
    if gas_cost != eff_gas * base_fee_wei:
        return False

    if feasible:
        if reth_burned < 1 or reth_burned > max_burnable_reth_wei:
            return False
        expected_net = gross_wei - gas_cost
        expected_prof = expected_net >= min_net_profit_wei
    else:
        if reth_burned != 0 or gross_wei != 0 or ek_ticks != 0:
            return False
        if type(ws_ticks) is int and ws_ticks != 0:
            return False
        expected_net = -gas_cost
        expected_prof = False

    if net_wei != expected_net or profitable is not expected_prof:
        return False

    expected_bribe = _compute_policy_max_bribe_wei(
        profitable=profitable,
        net_profit_wei=net_wei,
        bribe_share_bps=bribe_share_bps,
        min_net_profit_wei=min_net_profit_wei,
    )
    if bribe_wei != expected_bribe:
        return False

    expected_be = compute_breakeven_base_fee_wei(
        feasible=feasible,
        gross_spread_wei=gross_wei,
        effective_gas=eff_gas,
    )
    if be_bf != expected_be:
        return False

    if is_dual:
        if (
            not _is_nonneg_dec_str(leg["ekubo_reth_burned_wei"])
            or not _is_nonneg_dec_str(leg["wsteth_reth_burned_wei"])
            or not _is_nonneg_int(leg["ekubo_share_bps"])
            or not _is_nonneg_int(leg["wsteth_share_bps"])
        ):
            return False
        ek_reth = int(leg["ekubo_reth_burned_wei"], 10)
        ws_reth = int(leg["wsteth_reth_burned_wei"], 10)
        if ek_reth + ws_reth != reth_burned:
            return False
        if feasible:
            if ek_reth < 1 or ws_reth < 1:
                return False
            if min_dual_leg_reth_wei > 0 and (
                max_burnable_reth_wei < 2 * min_dual_leg_reth_wei
                or ek_reth < min_dual_leg_reth_wei
                or ws_reth < min_dual_leg_reth_wei
            ):
                return False
        if reth_burned == 0:
            exp_ek_bps, exp_ws_bps = 0, 0
        elif ws_reth == 0:
            exp_ek_bps, exp_ws_bps = BPS_SCALE, 0
        elif ek_reth == 0:
            exp_ek_bps, exp_ws_bps = 0, BPS_SCALE
        else:
            exp_ek_bps = (ek_reth * BPS_SCALE) // reth_burned
            exp_ws_bps = BPS_SCALE - exp_ek_bps
        if leg["ekubo_share_bps"] != exp_ek_bps or leg["wsteth_share_bps"] != exp_ws_bps:
            return False

    return True


def _verify_block_binding(blk: object) -> tuple[int, str, int, int, int] | None:
    if not isinstance(blk, Mapping) or set(blk) != _BLOCK_BINDING_KEYS:
        return None
    if (
        type(blk["chain_id"]) is not int
        or blk["chain_id"] != MAINNET_CHAIN_ID
        or not _is_pos_int(blk["block_number"])
        or not _is_hash32(blk["block_hash"])
        or blk["same_block_verified"] is not True
        or (blk["block_timestamp"] is not None and not _is_pos_int(blk["block_timestamp"]))
        or blk["base_fee_source"] not in VALID_BASE_FEE_SOURCES
        or not _is_nonneg_dec_str(blk["effective_base_fee_wei"])
        or not _is_pos_dec_str(blk["cl_probe_exchange_rate_wad"])
        or not _is_pos_dec_str(blk["exchange_rate_wad"])
        or type(blk["exchange_rate_overridden"]) is not bool
    ):
        return None
    pinned_bf = blk["pinned_base_fee_wei"]
    if pinned_bf is not None and not _is_nonneg_dec_str(pinned_bf):
        return None
    if blk["base_fee_source"] == BASE_FEE_SOURCE_PINNED_HEADER and (
        pinned_bf is None or pinned_bf != blk["effective_base_fee_wei"]
    ):
        return None
    if (
        blk["exchange_rate_overridden"] is False
        and blk["exchange_rate_wad"] != blk["cl_probe_exchange_rate_wad"]
    ):
        return None
    return (
        int(blk["block_number"]),
        str(blk["block_hash"]),
        int(blk["effective_base_fee_wei"], 10),
        int(blk["exchange_rate_wad"], 10),
        int(blk["cl_probe_exchange_rate_wad"], 10),
    )


def _verify_provenance(
    prov: object,
    *,
    block_number: int,
    block_hash: str,
) -> tuple[bool, bool] | None:
    if not isinstance(prov, Mapping) or set(prov) != _PROVENANCE_KEYS:
        return None
    capture_mode = prov["capture_mode"]
    if capture_mode not in VALID_CAPTURE_MODES:
        return None
    req_used = prov["capture_requests_used"]
    rpc_url = prov["capture_rpc_url_redacted"]
    if not _is_nonneg_int(req_used):
        return None
    if capture_mode == CAPTURE_MODE_OFFLINE:
        if req_used != 0 or rpc_url is not None:
            return None
    else:
        if req_used < 1 or not _is_valid_redacted_https_url(rpc_url):
            return None

    if (
        prov["compute_backend"] not in VALID_COMPUTE_BACKENDS
        or prov["rust_kernel_schema"] != RUST_DUAL_DEEP_2TX_SCHEMA
        or not _is_sha256(prov["rust_result_sha256"])
        or type(prov["python_parity_verified"]) is not bool
        or prov["deposit_pool_source"] not in VALID_DEPOSIT_POOL_SOURCES
        or prov["deposit_pool_address"] != ROCKET_DEPOSIT_POOL_ADDRESS
        or prov["cl_probe_schema"] != CL_PROBE_SCHEMA
        or not _is_sha256(prov["cl_probe_report_sha256"])
        or not _is_opt_sha256(prov["cl_probe_file_sha256"])
        or prov["wsteth_pools_schema"] != WSTETH_POOLS_SNAPSHOT_SCHEMA
        or not _is_sha256(prov["wsteth_pools_report_sha256"])
        or not _is_opt_sha256(prov["wsteth_pools_file_sha256"])
        or type(prov["rpc_cost_usd_micros"]) is not int
        or prov["rpc_cost_usd_micros"] != 0
    ):
        return None

    has_drill = prov["osaka_whale_drill_schema"] is not None
    if has_drill:
        if (
            prov["osaka_whale_drill_schema"] != OSAKA_WHALE_DRILL_SCHEMA
            or not _is_sha256(prov["osaka_whale_drill_report_sha256"])
            or not _is_opt_sha256(prov["osaka_whale_drill_file_sha256"])
        ):
            return None
    elif (
        prov["osaka_whale_drill_report_sha256"] is not None
        or prov["osaka_whale_drill_file_sha256"] is not None
    ):
        return None

    has_el_watch = prov["el_balance_watch_schema"] is not None
    if has_el_watch:
        el_blk = prov["el_balance_watch_block_number"]
        el_hash = prov["el_balance_watch_block_hash"]
        el_same = prov["el_balance_watch_same_block_as_pools"]
        el_delta = prov["el_balance_watch_block_delta"]
        if (
            prov["el_balance_watch_schema"] != EL_BALANCE_WATCH_SCHEMA
            or not _is_sha256(prov["el_balance_watch_report_sha256"])
            or not _is_opt_sha256(prov["el_balance_watch_file_sha256"])
            or not _is_pos_int(el_blk)
            or not _is_hash32(el_hash)
            or type(el_same) is not bool
            or type(el_delta) is not int
            or el_delta != el_blk - block_number
        ):
            return None
        if el_blk == block_number and el_hash != block_hash:
            return None
        if el_same is not (el_blk == block_number and el_hash == block_hash):
            return None
    else:
        if prov["deposit_pool_source"] == DEPOSIT_POOL_SOURCE_EL_BALANCE_WATCH:
            return None
        for key in (
            "el_balance_watch_report_sha256",
            "el_balance_watch_file_sha256",
            "el_balance_watch_block_number",
            "el_balance_watch_block_hash",
            "el_balance_watch_same_block_as_pools",
            "el_balance_watch_block_delta",
        ):
            if prov[key] is not None:
                return None

    return has_drill, has_el_watch


def verify_live_deposit_regime_report(report: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-live-deposit-regime.v1`` reports.

    Verifies canonical ``report_sha256``, zero floats, locked authority flags, same-block
    provenance, gas calibration, dynamic cross-tick gas formulas, every frontier cell's
    accounting & winner selection, exact breakeven and 2-tx crossover base-fee equations,
    ``live_deposit_pool_assessment``, and ``summary``.
    """
    if not isinstance(report, Mapping):
        return False
    if _contains_float(report) or _has_unlocked_nested_authority(report):
        return False
    if set(report) != _REPORT_KEYS:
        return False
    if report["schema"] != REPORT_SCHEMA or report["disclaimer"] != DISCLAIMER:
        return False
    if report["shadow_only"] is not True or report["observation_only"] is not True:
        return False
    for flag in _FALSE_AUTHORITY_KEYS:
        if report[flag] is not False:
            return False
    if type(report["rpc_cost_usd_micros"]) is not int or report["rpc_cost_usd_micros"] != 0:
        return False

    report_sha = report["report_sha256"]
    if not _is_sha256(report_sha):
        return False
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != report_sha:
        return False

    blk_info = _verify_block_binding(report["block_binding"])
    if blk_info is None:
        return False
    block_number, block_hash, effective_base_fee_wei, exchange_rate_wad, _ = blk_info

    prov_info = _verify_provenance(
        report["provenance"], block_number=block_number, block_hash=block_hash
    )
    if prov_info is None:
        return False
    has_drill, _ = prov_info

    params = report["parameters"]
    if not isinstance(params, Mapping) or set(params) not in (
        _PARAMETERS_KEYS,
        _PARAMETERS_KEYS_MIN_DUAL_LEG,
    ):
        return False
    min_dual_leg_wei = 0
    if "min_dual_leg_reth_wei" in params:
        raw_min_dual_leg = params["min_dual_leg_reth_wei"]
        if not _is_pos_dec_str(raw_min_dual_leg):
            return False
        min_dual_leg_wei = int(raw_min_dual_leg, 10)
        if min_dual_leg_wei > MAX_MIN_DUAL_LEG_RETH_WEI:
            return False
    if (
        not _is_nonneg_dec_str(params["live_deposit_pool_wei"])
        or not isinstance(params["reference_surges_eth_wei"], list)
        or not params["reference_surges_eth_wei"]
        or not isinstance(params["deposit_sweep_eth_wei"], list)
        or not isinstance(params["reference_base_fees_wei"], list)
        or not params["reference_base_fees_wei"]
        or not isinstance(params["base_fee_sweep_wei"], list)
        or not _is_nonneg_int(params["bribe_share_bps"])
        or params["bribe_share_bps"] > BPS_SCALE
        or not _is_pos_int(params["split_grid_steps"])
        or not (MIN_SPLIT_GRID_STEPS <= params["split_grid_steps"] <= MAX_SPLIT_GRID_STEPS)
        or not _is_nonneg_dec_str(params["min_net_profit_wei"])
        or not _is_nonneg_int(params["ekubo_per_crossed_tick_gas"])
        or params["ekubo_per_crossed_tick_gas"] > MAX_PER_CROSSED_TICK_GAS
        or not _is_nonneg_int(params["wsteth_per_crossed_tick_gas"])
        or params["wsteth_per_crossed_tick_gas"] > MAX_PER_CROSSED_TICK_GAS
        or type(params["dynamic_tick_gas_enabled"]) is not bool
    ):
        return False

    live_dep_wei = int(params["live_deposit_pool_wei"], 10)
    bribe_bps = int(params["bribe_share_bps"])
    min_profit_wei = int(params["min_net_profit_wei"], 10)
    ek_tick_gas = int(params["ekubo_per_crossed_tick_gas"])
    ws_tick_gas = int(params["wsteth_per_crossed_tick_gas"])
    dynamic_tick_gas = ek_tick_gas > 0 or ws_tick_gas > 0
    if params["dynamic_tick_gas_enabled"] is not dynamic_tick_gas:
        return False

    ref_surges_raw = params["reference_surges_eth_wei"]
    if not all(_is_pos_dec_str(item) for item in ref_surges_raw):
        return False
    ref_surges = [int(item, 10) for item in ref_surges_raw]
    if ref_surges != sorted(set(ref_surges)):
        return False
    ref_surges_set = frozenset(ref_surges)

    expected_dep_sweep = sorted({*ref_surges, live_dep_wei})
    dep_sweep_raw = params["deposit_sweep_eth_wei"]
    if not all(_is_nonneg_dec_str(item) for item in dep_sweep_raw):
        return False
    if [int(item, 10) for item in dep_sweep_raw] != expected_dep_sweep:
        return False

    evaluated_surges = [dep for dep in expected_dep_sweep if (dep * WAD) // exchange_rate_wad >= 1]
    if not (1 <= len(evaluated_surges) <= MAX_RUST_DUAL_DEEP_SURGES):
        return False

    ref_fees_raw = params["reference_base_fees_wei"]
    if not all(_is_nonneg_dec_str(item) for item in ref_fees_raw):
        return False
    ref_fees = [int(item, 10) for item in ref_fees_raw]
    if ref_fees != sorted(set(ref_fees)):
        return False
    ref_fees_set = frozenset(ref_fees)

    expected_fee_sweep = sorted({*ref_fees, effective_base_fee_wei})
    if not (1 <= len(expected_fee_sweep) <= MAX_RUST_DUAL_DEEP_BASE_FEES):
        return False
    fee_sweep_raw = params["base_fee_sweep_wei"]
    if not all(_is_nonneg_dec_str(item) for item in fee_sweep_raw):
        return False
    if [int(item, 10) for item in fee_sweep_raw] != expected_fee_sweep:
        return False

    gas_model = report["gas_model"]
    if not isinstance(gas_model, Mapping) or set(gas_model) != _GAS_MODEL_KEYS:
        return False
    if (
        not _is_pos_int(gas_model["ekubo_0d_gas"])
        or gas_model["ekubo_0d_gas"] < MIN_TX_GAS
        or gas_model["ekubo_0d_gas_source"] not in _SINGLE_GAS_SOURCES
        or not _is_pos_int(gas_model["wsteth_two_hop_0d_gas"])
        or gas_model["wsteth_two_hop_0d_gas"] < MIN_TX_GAS
        or gas_model["wsteth_two_hop_0d_gas_source"] not in _SINGLE_GAS_SOURCES
        or not _is_pos_int(gas_model["sequential_2tx_gas"])
        or gas_model["sequential_2tx_gas"] < 2 * MIN_TX_GAS
        or gas_model["sequential_2tx_gas_source"] not in _SEQ_2TX_GAS_SOURCES
        or not _is_pos_int(gas_model["atomic_1tx_counterfactual_gas"])
        or gas_model["atomic_1tx_counterfactual_gas"] < MIN_TX_GAS
        or gas_model["ekubo_per_crossed_tick_gas"] != ek_tick_gas
        or gas_model["wsteth_per_crossed_tick_gas"] != ws_tick_gas
    ):
        return False
    if (
        gas_model["sequential_2tx_gas_source"] == "sum_of_single_venue_0d_gas"
        and gas_model["sequential_2tx_gas"]
        != gas_model["ekubo_0d_gas"] + gas_model["wsteth_two_hop_0d_gas"]
    ):
        return False
    if not has_drill and (
        gas_model["ekubo_0d_gas_source"] == "osaka_whale_drill_calibrated"
        or gas_model["wsteth_two_hop_0d_gas_source"] == "osaka_whale_drill_calibrated"
    ):
        return False

    ek_0d_gas = int(gas_model["ekubo_0d_gas"])
    ws_0d_gas = int(gas_model["wsteth_two_hop_0d_gas"])
    seq_2tx_gas = int(gas_model["sequential_2tx_gas"])

    cap_diag = report["capacity_diagnostics"]
    if not isinstance(cap_diag, Mapping) or set(cap_diag) != _CAPACITY_DIAG_KEYS:
        return False
    if not all(_is_nonneg_dec_str(cap_diag[k]) for k in _CAPACITY_DIAG_KEYS):
        return False
    max_eval_dep = evaluated_surges[-1]
    if (
        int(cap_diag["max_surge_deposit_eth_wei"], 10) != max_eval_dep
        or int(cap_diag["max_surge_burnable_reth_wei"], 10)
        != (max_eval_dep * WAD) // exchange_rate_wad
        or int(cap_diag["combined_disjoint_max_fillable_reth_wei"], 10)
        != int(cap_diag["ekubo_direct_max_fillable_reth_wei"], 10)
        + int(cap_diag["wsteth_two_hop_max_fillable_reth_wei"], 10)
    ):
        return False

    bf_ladder = report["base_fee_ladder"]
    if not isinstance(bf_ladder, list) or len(bf_ladder) != len(expected_fee_sweep):
        return False
    for row, exp_fee in zip(bf_ladder, expected_fee_sweep, strict=True):
        if not isinstance(row, Mapping) or set(row) != _BASE_FEE_LADDER_ROW_KEYS:
            return False
        if (
            row["base_fee_wei"] != str(exp_fee)
            or row["is_live_base_fee"] is not (exp_fee == effective_base_fee_wei)
            or row["is_reference_base_fee"] is not (exp_fee in ref_fees_set)
        ):
            return False

    dep_sweep = report["deposit_sweep"]
    if not isinstance(dep_sweep, list) or len(dep_sweep) != len(expected_dep_sweep):
        return False

    base_gas_by_strategy = {
        STRATEGY_EKUBO_DIRECT_ONLY: ek_0d_gas,
        STRATEGY_WSTETH_TWO_HOP_ONLY: ws_0d_gas,
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX: seq_2tx_gas,
    }
    for idx, (dep_row, exp_dep) in enumerate(zip(dep_sweep, expected_dep_sweep, strict=True), 1):
        if not isinstance(dep_row, Mapping) or set(dep_row) != _DEPOSIT_ROW_KEYS:
            return False
        exp_id = f"deposit_{idx:02d}"
        exp_max_burn = (exp_dep * WAD) // exchange_rate_wad
        if (
            type(dep_row["deposit_id"]) is not str
            or _DEPOSIT_ID_RE.fullmatch(dep_row["deposit_id"]) is None
            or dep_row["deposit_id"] != exp_id
            or dep_row["deposit_eth_wei"] != str(exp_dep)
            or dep_row["max_burnable_reth_wei"] != str(exp_max_burn)
            or dep_row["is_live_deposit_pool_size"] is not (exp_dep == live_dep_wei)
            or dep_row["is_reference_size"] is not (exp_dep in ref_surges_set)
        ):
            return False

        frontier = dep_row["frontier"]
        if not isinstance(frontier, list) or len(frontier) != len(expected_fee_sweep):
            return False

        zero_cap = exp_max_burn == 0
        for cell, exp_fee in zip(frontier, expected_fee_sweep, strict=True):
            if not isinstance(cell, Mapping) or set(cell) != _FRONTIER_ROW_KEYS:
                return False
            if (
                cell["base_fee_wei"] != str(exp_fee)
                or cell["is_live_base_fee"] is not (exp_fee == effective_base_fee_wei)
                or cell["is_reference_base_fee"] is not (exp_fee in ref_fees_set)
                or cell["winner"] not in _DEPLOYABLE_WINNER_SET
                or cell["best_single_venue"] not in _SINGLE_WINNER_SET
                or not _is_nonneg_dec_str(cell["winner_net_profit_wei"])
                or not _is_nonneg_dec_str(cell["winner_policy_max_bribe_wei"])
                or not _is_nonneg_dec_str(cell["best_single_net_profit_wei"])
                or not _is_signed_dec_str(cell["dual_2tx_gain_vs_best_single_wei"])
            ):
                return False
            for strat in DEPLOYABLE_STRATEGIES:
                if not _verify_frontier_leg(
                    cell[strat],
                    strategy=strat,
                    zero_capacity=zero_cap,
                    max_burnable_reth_wei=exp_max_burn,
                    base_0d_gas=base_gas_by_strategy[strat],
                    base_fee_wei=exp_fee,
                    bribe_share_bps=bribe_bps,
                    min_net_profit_wei=min_profit_wei,
                    ekubo_per_crossed_tick_gas=ek_tick_gas,
                    wsteth_per_crossed_tick_gas=ws_tick_gas,
                    dynamic_tick_gas=dynamic_tick_gas,
                    min_dual_leg_reth_wei=min_dual_leg_wei,
                ):
                    return False

            exp_bs, exp_bs_net, _ = _select_frontier_winner(cell, SINGLE_VENUES)
            exp_win, exp_win_net, exp_win_bribe = _select_frontier_winner(
                cell, DEPLOYABLE_STRATEGIES
            )
            dual_leg = cell[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
            act_dual = int(dual_leg["net_profit_wei"], 10) if dual_leg["profitable"] is True else 0
            exp_gain = act_dual - exp_bs_net
            if (
                cell["best_single_venue"] != exp_bs
                or int(cell["best_single_net_profit_wei"], 10) != exp_bs_net
                or cell["winner"] != exp_win
                or int(cell["winner_net_profit_wei"], 10) != exp_win_net
                or int(cell["winner_policy_max_bribe_wei"], 10) != exp_win_bribe
                or int(cell["dual_2tx_gain_vs_best_single_wei"], 10) != exp_gain
            ):
                return False

        recomputed_row = _build_deposit_row_from_frontier(
            deposit_id=exp_id,
            deposit_eth_wei=exp_dep,
            max_burnable_reth_wei=exp_max_burn,
            is_live_deposit_pool_size=exp_dep == live_dep_wei,
            is_reference_size=exp_dep in ref_surges_set,
            frontier=frontier,
        )
        if dict(dep_row) != recomputed_row:
            return False

    expected_assessment = _compute_live_assessment(
        deposit_sweep=dep_sweep,
        effective_base_fee_wei=effective_base_fee_wei,
    )
    if (
        not isinstance(report["live_deposit_pool_assessment"], Mapping)
        or set(report["live_deposit_pool_assessment"]) != _LIVE_ASSESSMENT_KEYS
        or dict(report["live_deposit_pool_assessment"]) != expected_assessment
    ):
        return False

    expected_summary = _compute_summary(
        deposit_sweep=dep_sweep,
        base_fee_ladder=bf_ladder,
        live_actionability=str(expected_assessment["live_actionability"]),
    )
    if (
        not isinstance(report["summary"], Mapping)
        or set(report["summary"]) != _SUMMARY_KEYS
        or dict(report["summary"]) != expected_summary
    ):
        return False

    tel = report["telemetry"]
    if not isinstance(tel, Mapping) or set(tel) != _TELEMETRY_KEYS:
        return False
    return not (
        not _is_nonneg_int(tel["rust_eval_elapsed_us"])
        or type(tel["evaluated_surges_count"]) is not int
        or tel["evaluated_surges_count"] != len(evaluated_surges)
        or type(tel["evaluated_base_fees_count"]) is not int
        or tel["evaluated_base_fees_count"] != len(expected_fee_sweep)
        or type(tel["evaluated_cells_count"]) is not int
        or tel["evaluated_cells_count"] != len(evaluated_surges) * len(expected_fee_sweep)
    )


# ---------------------------------------------------------------------------
# Deterministic zero-float Markdown renderer
# ---------------------------------------------------------------------------


def _fmt_scaled_int(value: int, *, decimals: int, display_decimals: int) -> str:
    sign = "-" if value < 0 else ""
    mag = -value if value < 0 else value
    scale: int = 10**decimals
    whole = mag // scale
    rem = mag % scale
    if display_decimals <= 0:
        return f"{sign}{whole}"
    if display_decimals <= decimals:
        drop: int = 10 ** (decimals - display_decimals)
        frac = rem // drop
    else:
        frac = rem * (10 ** (display_decimals - decimals))
    return f"{sign}{whole}.{frac:0{display_decimals}d}"


def _fmt_wei_eth(wei_str: str, *, decimals: int = 6) -> str:
    return _fmt_scaled_int(int(wei_str, 10), decimals=18, display_decimals=decimals)


def _fmt_signed_wei_eth(wei_str: str, *, decimals: int = 6) -> str:
    val = int(wei_str, 10)
    prefix = "+" if val > 0 else ""
    return f"{prefix}{_fmt_scaled_int(val, decimals=18, display_decimals=decimals)}"


def _fmt_wei_gwei(wei_str: str, *, decimals: int = 3) -> str:
    return _fmt_scaled_int(int(wei_str, 10), decimals=9, display_decimals=decimals)


def _fmt_opt_gwei(wei_str: str | None) -> str:
    if wei_str is None:
        return "n/a"
    return f"{_fmt_wei_gwei(wei_str)} Gwei"


def _fmt_bps_pct(bps: int) -> str:
    return f"{bps // 100}.{bps % 100:02d}%"


def render_live_deposit_regime_markdown(report: Mapping[str, Any]) -> str:
    """Render a deterministic zero-float Markdown summary after fail-closed verification."""
    if not verify_live_deposit_regime_report(report):
        raise ValueError("cannot render unverified or tampered live deposit regime report")

    blk = report["block_binding"]
    prov = report["provenance"]
    params = report["parameters"]
    gas = report["gas_model"]
    assess = report["live_deposit_pool_assessment"]
    summary = report["summary"]
    tel = report["telemetry"]

    smallest_prof_str = (
        "n/a"
        if assess["smallest_profitable_reference_deposit_wei"] is None
        else f"{_fmt_wei_eth(assess['smallest_profitable_reference_deposit_wei'])} ETH"
    )
    smallest_dual_str = (
        "n/a"
        if assess["smallest_dual_2tx_winning_reference_deposit_wei"] is None
        else f"{_fmt_wei_eth(assess['smallest_dual_2tx_winning_reference_deposit_wei'])} ETH"
    )

    lines: list[str] = [
        "# Live DepositPool Exact-Size Regime & Breakeven Base-Fee Frontier",
        "",
        f"> **Disclaimer**: {report['disclaimer']}",
        "",
        "## Block Binding & Provenance",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Schema | `{report['schema']}` |",
        f"| Chain ID | `{blk['chain_id']}` (Ethereum Mainnet) |",
        f"| Pinned Block | `{blk['block_number']}` (`{blk['block_hash']}`) |",
        (
            f"| Effective Base Fee | `{_fmt_wei_gwei(blk['effective_base_fee_wei'])} Gwei` "
            f"(`{blk['effective_base_fee_wei']}` wei, source `{blk['base_fee_source']}`) |"
        ),
        (
            f"| rETH Exchange Rate | `{_fmt_wei_eth(blk['exchange_rate_wad'])} ETH/rETH` "
            f"(`{blk['exchange_rate_wad']}` WAD) |"
        ),
        (
            f"| Capture Mode | `{prov['capture_mode']}` (`{prov['capture_requests_used']}` "
            f"RPC calls, cost `USD 0` / `{report['rpc_cost_usd_micros']}` micros) |"
        ),
        (
            f"| Compute Backend | `{prov['compute_backend']}` (`{tel['rust_eval_elapsed_us']}` "
            f"us, `{tel['evaluated_cells_count']}` cells, "
            f"python parity `{prov['python_parity_verified']}`) |"
        ),
        (
            f"| DepositPool Source | `{prov['deposit_pool_source']}` "
            f"(`{prov['deposit_pool_address']}`) |"
        ),
        (
            f"| Dynamic Cross-Tick Gas | ekubo `{gas['ekubo_per_crossed_tick_gas']}` gas/tick, "
            f"wstETH `{gas['wsteth_per_crossed_tick_gas']}` gas/tick "
            f"(enabled `{params['dynamic_tick_gas_enabled']}`) |"
        ),
        *(
            (
                (
                    f"| Min Dual-Leg Floor | "
                    f"`{_fmt_wei_eth(params['min_dual_leg_reth_wei'])} rETH` "
                    f"(`{params['min_dual_leg_reth_wei']}` wei) |"
                ),
            )
            if "min_dual_leg_reth_wei" in params
            else ()
        ),
        (
            f"| Base 0d Gas Schedule | Ekubo `{gas['ekubo_0d_gas']}`, "
            f"wstETH `{gas['wsteth_two_hop_0d_gas']}`, 2-tx `{gas['sequential_2tx_gas']}` |"
        ),
        f"| Report SHA-256 | `{report['report_sha256']}` |",
        "",
        "## Live DepositPool Assessment",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Live Actionability | **`{assess['live_actionability']}`** |",
        (
            f"| Live DepositPool Balance | `{_fmt_wei_eth(assess['live_deposit_pool_wei'])} ETH` "
            f"(`{assess['live_deposit_pool_wei']}` wei) |"
        ),
        f"| Max Burnable rETH | `{_fmt_wei_eth(assess['max_burnable_reth_wei'])} rETH` |",
        (
            f"| Live Winner @ Pinned Base Fee | `{assess['live_winner']}` "
            f"(`{_fmt_signed_wei_eth(assess['live_net_profit_wei'])} ETH`) |"
        ),
        (
            f"| Best Single-Tx Route | `{assess['best_single_tx_route']}` "
            f"(`{_fmt_signed_wei_eth(assess['best_single_tx_net_profit_wei'])} ETH`) |"
        ),
        (
            f"| Dual 2-Tx Net Profit | `{_fmt_signed_wei_eth(assess['dual_2tx_net_profit_wei'])} "
            f"ETH` (gain vs single "
            f"`{_fmt_signed_wei_eth(assess['dual_2tx_gain_vs_best_single_wei'])} ETH`) |"
        ),
        (
            f"| Breakeven Base Fee (Overall / Ekubo / wstETH / 2-tx) | "
            f"`{_fmt_wei_gwei(assess['breakeven_base_fee_wei'])}` / "
            f"`{_fmt_wei_gwei(assess['ekubo_breakeven_base_fee_wei'])}` / "
            f"`{_fmt_wei_gwei(assess['wsteth_breakeven_base_fee_wei'])}` / "
            f"`{_fmt_wei_gwei(assess['dual_2tx_breakeven_base_fee_wei'])} Gwei` |"
        ),
        (
            f"| 2-Tx vs Single-Tx Crossover Base Fee | "
            f"`{_fmt_opt_gwei(assess['dual_vs_single_crossover_base_fee_wei'])}` "
            f"(ref single `{assess['crossover_reference_single_route']}`) |"
        ),
        f"| Smallest Profitable Reference Deposit | `{smallest_prof_str}` |",
        f"| Smallest Dual-2tx Winning Reference Deposit | `{smallest_dual_str}` |",
        "",
        "## Deposit Size Sweep at Pinned Live Base Fee",
        "",
        (
            "| Deposit (ETH) | Tag | Live Winner | Net (ETH) | Ekubo Net | wstETH Net | "
            "2-tx Net | 2-tx Gain | Ekubo Share | Eff Gas | Ticks (Ek/Ws) | "
            "Breakeven (Gwei) | 2-tx Crossover |"
        ),
        "| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | ---: | ---: |",
    ]

    for row in report["deposit_sweep"]:
        tags: list[str] = []
        if row["is_live_deposit_pool_size"]:
            tags.append("LIVE")
        if row["is_reference_size"]:
            tags.append("REF")
        tag_str = "+".join(tags)
        ws_tick_str = (
            "n/a"
            if row["live_wsteth_ticks_crossed"] is None
            else str(row["live_wsteth_ticks_crossed"])
        )
        lines.append(
            f"| `{_fmt_wei_eth(row['deposit_eth_wei'])}` | `{tag_str}` | "
            f"`{row['live_winner']}` | `{_fmt_signed_wei_eth(row['live_net_profit_wei'])}` | "
            f"`{_fmt_signed_wei_eth(row['live_ekubo_only_net_profit_wei'])}` | "
            f"`{_fmt_signed_wei_eth(row['live_wsteth_only_net_profit_wei'])}` | "
            f"`{_fmt_signed_wei_eth(row['live_dual_2tx_net_profit_wei'])}` | "
            f"`{_fmt_signed_wei_eth(row['live_dual_2tx_gain_vs_best_single_wei'])}` | "
            f"`{_fmt_bps_pct(row['live_ekubo_share_bps'])}` | `{row['live_effective_gas']}` | "
            f"`{row['live_ekubo_ticks_crossed']}/{ws_tick_str}` | "
            f"`{_fmt_wei_gwei(row['breakeven_base_fee_wei'])}` | "
            f"`{_fmt_opt_gwei(row['dual_vs_single_crossover_base_fee_wei'])}` |"
        )

    lines.extend(
        [
            "",
            "## Frontier Summary",
            "",
            (
                f"- Frontier grid: `{summary['deposit_size_count']}` deposits x "
                f"`{summary['base_fee_count']}` base fees = "
                f"`{summary['frontier_cell_count']}` cells."
            ),
            (
                f"- Frontier winners: "
                f"`ekubo_direct_only={summary['ekubo_winning_frontier_cell_count']}`, "
                f"`wsteth_two_hop_only={summary['wsteth_winning_frontier_cell_count']}`, "
                f"`dual_deep_sequential_2tx={summary['dual_2tx_winning_frontier_cell_count']}`, "
                f"`none_profitable={summary['unprofitable_frontier_cell_count']}`."
            ),
            (
                "- Authority flags locked: `shadow_only=true`, `observation_only=true`, "
                "`execution_eligible=false`, `release_permitted=false`, "
                "`promotion_evaluated=false`, `counts_toward_direct_5bps_gate=false`, "
                "`rpc_cost_usd_micros=0`."
            ),
            "",
        ]
    )
    return "\n".join(lines)


__all__ = [
    "ACTIONABILITY_PROFITABLE_DUAL_DEEP_2TX",
    "ACTIONABILITY_PROFITABLE_SINGLE_TX_EKUBO",
    "ACTIONABILITY_PROFITABLE_SINGLE_TX_WSTETH",
    "ACTIONABILITY_UNPROFITABLE_AT_LIVE_BASE_FEE",
    "ACTIONABILITY_ZERO_DEPOSIT_POOL",
    "BASE_FEE_SOURCE_EXPLICIT",
    "BASE_FEE_SOURCE_PINNED_HEADER",
    "CAPTURE_MODE_LIVE_MULTICALL3",
    "CAPTURE_MODE_OFFLINE",
    "COMPUTE_BACKEND_PYTHON_FALLBACK",
    "COMPUTE_BACKEND_RUST",
    "DEFAULT_BASE_FEES_GWEI_STR",
    "DEFAULT_BASE_FEES_WEI",
    "DEFAULT_REFERENCE_SURGES_ETH_STR",
    "DEFAULT_REFERENCE_SURGES_ETH_WEI",
    "DEPOSIT_POOL_SOURCE_EL_BALANCE_WATCH",
    "DEPOSIT_POOL_SOURCE_EXPLICIT",
    "DEPOSIT_POOL_SOURCE_LIVE_MULTICALL3",
    "DISCLAIMER",
    "GWEI",
    "MAX_JSON_BYTES",
    "REPORT_SCHEMA",
    "VALID_BASE_FEE_SOURCES",
    "VALID_CAPTURE_MODES",
    "VALID_COMPUTE_BACKENDS",
    "VALID_DEPOSIT_POOL_SOURCES",
    "VALID_LIVE_ACTIONABILITIES",
    "WAD",
    "StrictJsonError",
    "analyze_live_deposit_regime",
    "classify_live_actionability",
    "compute_breakeven_base_fee_wei",
    "compute_dual_vs_single_crossover_base_fee_wei",
    "render_live_deposit_regime_markdown",
    "seal_live_deposit_regime_report",
    "strict_json_loads",
    "verify_live_deposit_regime_report",
]
