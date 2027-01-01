"""Saturn-1 Burnable Collateral & Queue-Lock Regime Analyzer.

Resolves the live ``RocketDepositPool`` address dynamically through ``RocketStorage``
(``0x1d8f8f00cfa6758d7be78336684788fb0ee0fa46``), enforces exact 0-wei collateral conservation::

    reth_total_collateral_wei == reth_contract_eth_balance_wei + deposit_pool_excess_balance_wei
    deposit_pool_excess_balance_wei <= deposit_pool_balance_wei

separates truly immediately burnable ETH (``RocketTokenRETH.getTotalCollateral()``) from
queue-locked ``RocketDepositPool`` ETH (``getBalance() - getExcessBalance()``) and stale legacy
``0xdd3f50f8...`` phantom excess, evaluates the entire deduplicated size x base-fee matrix in ONE
compiled Rust FFI call via :func:`evaluate_dual_deep_whale_splits_rust`, and classifies immediate
actionability, phantom-liquidity traps, and direct Megapool inflow frontiers
(``oasis.reth-burnable-collateral-regime.v1``).

Hard safety & engineering invariants:
- 100% pure Python ``int`` accounting and verification (ZERO ``float``, ZERO ``assert``,
  ZERO true-division ``/``).
- All ABI selectors and the ``RocketStorage`` key are computed dynamically via
  ``eth_hash.auto.keccak`` (zero hardcoded selector typos).
- Strict JSON parser rejecting duplicate keys, float literals, and non-finite constants.
- Fail-closed same-block binding across ``cl_probe``, ``wsteth_pools``, and optional
  ``collateral_snapshot`` (``chain_id == 1``, identical ``block_number``, ``block_hash``,
  ``block_timestamp``, ``base_fee_wei``, and ``exchange_rate_wad``).
- Permanently locked non-authority flags everywhere:
  ``shadow_only: True``, ``observation_only: True``, ``execution_eligible: False``,
  ``release_permitted: False``, ``promotion_evaluated: False``,
  ``counts_toward_direct_5bps_gate: False``, ``rpc_cost_usd_micros: 0``, canonically sealed with
  ``report_sha256``.
"""

import json
import re
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Final
from urllib.parse import urlsplit

from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode
from eth_abi.exceptions import DecodingError
from eth_hash.auto import keccak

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
from oasis_agent.fastpath.reth_split_backtest import (
    PROBE_SCHEMA as CL_PROBE_SCHEMA,
)
from oasis_agent.fastpath.reth_split_backtest import (
    parse_probe_orderbook,
)
from oasis_agent.models.common import canonical_json, sha256_hex

REPORT_SCHEMA: Final[str] = "oasis.reth-burnable-collateral-regime.v1"
COLLATERAL_SNAPSHOT_SCHEMA: Final[str] = "oasis.reth-burnable-collateral-snapshot.v1"

DISCLAIMER: Final[str] = (
    "Observation and shadow Saturn-1 burnable-collateral & queue-lock regime analyzer only: "
    "enforces 0-wei RocketTokenRETH collateral conservation and separates truly immediately "
    "burnable ETH from queue-locked RocketDepositPool balance and stale legacy address phantom "
    "excess over same-block Mainnet pool snapshots. Contains ZERO private keys, ZERO signing, "
    "ZERO broadcasts, ZERO paid RPC (rpc_cost_usd_micros: 0), and grants ZERO execution, "
    "capital, deployment, or direct-pool 5 bps release authority."
)

MAX_JSON_BYTES: Final[int] = 32 * 1024 * 1024

# Canonical Ethereum Mainnet Rocket Pool & Multicall3 addresses (all lowercase).
ROCKET_STORAGE_ADDRESS: Final[str] = "0x1d8f8f00cfa6758d7be78336684788fb0ee0fa46"
LEGACY_ROCKET_DEPOSIT_POOL_ADDRESS: Final[str] = "0xdd3f50f8a6cafbe9b31a427582963f465e745af8"
RETH_TOKEN_ADDRESS: Final[str] = "0xae78736cd615f374d3085123a210448e74fc6393"
MULTICALL3_ADDRESS: Final[str] = "0xcA11bde05977b3631167028862bE2a173976CA11".lower()

# Dynamically computed RocketStorage key & canonical ABI selectors (zero hardcoded typos).
ROCKET_DEPOSIT_POOL_KEY_BYTES32: Final[bytes] = keccak(b"contract.addressrocketDepositPool")
ROCKET_DEPOSIT_POOL_KEY_HEX: Final[str] = "0x" + ROCKET_DEPOSIT_POOL_KEY_BYTES32.hex()

SEL_GET_ADDRESS: Final[bytes] = keccak(b"getAddress(bytes32)")[:4]
SEL_GET_BALANCE: Final[bytes] = keccak(b"getBalance()")[:4]
SEL_GET_EXCESS_BALANCE: Final[bytes] = keccak(b"getExcessBalance()")[:4]
SEL_GET_NODE_BALANCE: Final[bytes] = keccak(b"getNodeBalance()")[:4]
SEL_GET_TOTAL_COLLATERAL: Final[bytes] = keccak(b"getTotalCollateral()")[:4]
SEL_GET_EXCHANGE_RATE: Final[bytes] = keccak(b"getExchangeRate()")[:4]
SEL_GET_ETH_BALANCE: Final[bytes] = keccak(b"getEthBalance(address)")[:4]
SEL_GET_CHAIN_ID: Final[bytes] = keccak(b"getChainId()")[:4]
SEL_GET_BLOCK_NUMBER: Final[bytes] = keccak(b"getBlockNumber()")[:4]
SEL_GET_LAST_BLOCK_HASH: Final[bytes] = keccak(b"getLastBlockHash()")[:4]
SEL_AGGREGATE3: Final[bytes] = keccak(b"aggregate3((address,bool,bytes)[])")[:4]

# Default direct Megapool inflow ladder (includes 7 ETH matching whale Megapool 0x39c3911c's
# ~6.95 ETH distributeBalance() unlock).
DEFAULT_REFERENCE_MEGAPOOL_INFLOWS_ETH_STR: Final[str] = "1,5,7,10,16,24,48,72"
DEFAULT_REFERENCE_MEGAPOOL_INFLOWS_ETH_WEI: Final[tuple[int, ...]] = (
    1 * WAD,
    5 * WAD,
    7 * WAD,
    10 * WAD,
    16 * WAD,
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

COLLATERAL_SOURCE_EXPLICIT: Final[str] = "explicit_parameters"
COLLATERAL_SOURCE_SNAPSHOT_JSON: Final[str] = "collateral_snapshot_json"
COLLATERAL_SOURCE_LIVE_MULTICALL3: Final[str] = "live_rocket_storage_multicall3"
VALID_COLLATERAL_SOURCES: Final[frozenset[str]] = frozenset(
    {
        COLLATERAL_SOURCE_EXPLICIT,
        COLLATERAL_SOURCE_SNAPSHOT_JSON,
        COLLATERAL_SOURCE_LIVE_MULTICALL3,
    }
)

BASE_FEE_SOURCE_PINNED_HEADER: Final[str] = "pinned_block_header"
BASE_FEE_SOURCE_EXPLICIT: Final[str] = "explicit_override"
VALID_BASE_FEE_SOURCES: Final[frozenset[str]] = frozenset(
    {BASE_FEE_SOURCE_PINNED_HEADER, BASE_FEE_SOURCE_EXPLICIT}
)

ACTIONABILITY_ZERO_BURNABLE_COLLATERAL: Final[str] = "zero_burnable_collateral"
ACTIONABILITY_UNPROFITABLE_AT_LIVE_BASE_FEE: Final[str] = "unprofitable_at_live_base_fee"
ACTIONABILITY_PROFITABLE_SINGLE_TX_EKUBO: Final[str] = "profitable_single_tx_ekubo"
ACTIONABILITY_PROFITABLE_SINGLE_TX_WSTETH: Final[str] = "profitable_single_tx_wsteth"
ACTIONABILITY_PROFITABLE_DUAL_DEEP_2TX: Final[str] = "profitable_dual_deep_2tx"

VALID_IMMEDIATE_ACTIONABILITIES: Final[frozenset[str]] = frozenset(
    {
        ACTIONABILITY_ZERO_BURNABLE_COLLATERAL,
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

ZERO_ADDRESS: Final[str] = "0x" + "0" * 40
_ZERO_HASH32: Final[str] = "0x" + "0" * 64
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_LOWER_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{40}$")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_HEX_BYTES_RE: Final[re.Pattern[str]] = re.compile(r"^0x(?:[0-9a-fA-F]{2})*$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_POS_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^[1-9][0-9]*$")
_SIGNED_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|-?[1-9][0-9]*)$")
_SIZE_ID_RE: Final[re.Pattern[str]] = re.compile(r"^size_[0-9]{2,}$")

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
        "collateral_state",
        "provenance",
        "parameters",
        "gas_model",
        "capacity_diagnostics",
        "base_fee_ladder",
        "megapool_inflow_frontier",
        "immediate_burnable_assessment",
        "phantom_deposit_pool_comparison",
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

_COLLATERAL_STATE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "rocket_storage_address",
        "rocket_deposit_pool_key_bytes32",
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
        "collateral_source",
        "collateral_snapshot_schema",
        "collateral_snapshot_report_sha256",
        "collateral_snapshot_file_sha256",
        "cl_probe_schema",
        "cl_probe_report_sha256",
        "cl_probe_file_sha256",
        "wsteth_pools_schema",
        "wsteth_pools_report_sha256",
        "wsteth_pools_file_sha256",
        "osaka_whale_drill_schema",
        "osaka_whale_drill_report_sha256",
        "osaka_whale_drill_file_sha256",
        "rpc_cost_usd_micros",
    }
)

_PARAMETERS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "immediately_burnable_eth_wei",
        "deposit_pool_balance_wei",
        "reference_megapool_inflows_eth_wei",
        "evaluated_size_sweep_eth_wei",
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

_SIZE_ROW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "size_id",
        "size_eth_wei",
        "max_burnable_reth_wei",
        "is_immediate_burnable_size",
        "is_naive_deposit_pool_size",
        "is_reference_megapool_inflow",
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

_IMMEDIATE_ASSESSMENT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "immediately_burnable_eth_wei",
        "max_burnable_reth_wei",
        "effective_base_fee_wei",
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
    }
)

_PHANTOM_COMPARISON_KEYS: Final[frozenset[str]] = frozenset(
    {
        "deposit_pool_balance_wei",
        "deposit_pool_excess_balance_wei",
        "queue_locked_deposit_pool_wei",
        "immediately_burnable_eth_wei",
        "immediate_burnable_winner",
        "immediate_burnable_net_profit_wei",
        "naive_deposit_pool_winner",
        "naive_deposit_pool_net_profit_wei",
        "naive_deposit_pool_breakeven_base_fee_wei",
        "naive_deposit_pool_dual_vs_single_crossover_base_fee_wei",
        "phantom_liquidity_trap_detected",
        "phantom_profit_overstatement_wei",
        "legacy_deposit_pool_excess_balance_wei",
        "legacy_excess_phantom_wei",
        "legacy_stale_address_phantom_detected",
    }
)

_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "size_sweep_count",
        "reference_megapool_inflow_count",
        "base_fee_count",
        "frontier_cell_count",
        "immediate_actionability",
        "phantom_liquidity_trap_detected",
        "legacy_stale_address_phantom_detected",
        "deposit_pool_upgraded_from_legacy",
        "profitable_megapool_inflow_count_at_live_base_fee",
        "dual_2tx_winning_megapool_inflow_count_at_live_base_fee",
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

_SEALED_SNAPSHOT_REQUIRED_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "chain_id",
        "block_number",
        "block_hash",
        "parent_hash",
        "exchange_rate_wad",
        "collateral_state",
        "rpc_evidence",
        "shadow_only",
        "observation_only",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
        "rpc_cost_usd_micros",
        "report_sha256",
    }
)

_UNSEALED_SNAPSHOT_ALLOWED_KEYS: Final[frozenset[str]] = frozenset(
    {
        "chain_id",
        "block_number",
        "block_hash",
        "parent_hash",
        "exchange_rate_wad",
        "rocket_storage_address",
        "resolved_deposit_pool_address",
        "legacy_deposit_pool_address",
        "reth_token_address",
        "reth_contract_eth_balance_wei",
        "deposit_pool_balance_wei",
        "deposit_pool_excess_balance_wei",
        "deposit_pool_node_balance_wei",
        "reth_total_collateral_wei",
        "legacy_deposit_pool_excess_balance_wei",
    }
)


class StrictJsonError(ValueError):
    """Raised when JSON violates strict integer-only, duplicate-free parsing rules."""


class CollateralAbiDecodeError(ValueError):
    """Raised when RocketStorage or Multicall3 return data fails strict ABI verification."""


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


def _require_nonzero_lower_address(value: object, name: str) -> str:
    if type(value) is not str or _LOWER_ADDR_RE.fullmatch(value) is None or value == ZERO_ADDRESS:
        raise ValueError(f"{name} must be a non-zero 20-byte lowercase 0x hex address")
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


def _is_nonzero_lower_address(value: object) -> bool:
    return (
        type(value) is str and _LOWER_ADDR_RE.fullmatch(value) is not None and value != ZERO_ADDRESS
    )


def _is_nonneg_dec_str(value: object) -> bool:
    return type(value) is str and _NONNEG_DEC_RE.fullmatch(value) is not None


def _is_opt_nonneg_dec_str(value: object) -> bool:
    return value is None or _is_nonneg_dec_str(value)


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
# Canonical RocketStorage & Multicall3.aggregate3 ABI helpers
# ---------------------------------------------------------------------------


def encode_get_address_calldata(key_bytes32: bytes = ROCKET_DEPOSIT_POOL_KEY_BYTES32) -> str:
    """Encode ``RocketStorage.getAddress(bytes32)`` 0x-prefixed hex calldata (36 bytes)."""
    if not isinstance(key_bytes32, bytes) or len(key_bytes32) != 32:
        raise ValueError("key_bytes32 must be exactly 32 bytes")
    return "0x" + (SEL_GET_ADDRESS + key_bytes32).hex()


def decode_address_word(data: bytes, label: str = "address") -> str:
    """Decode a canonical 32-byte ABI address word, rejecting dirty upper bytes and zero."""
    if not isinstance(data, bytes) or len(data) != 32:
        raise CollateralAbiDecodeError(f"{label} must return exactly 32 bytes")
    if data[:12] != b"\x00" * 12:
        raise CollateralAbiDecodeError(f"{label} has non-zero upper 12 padding bytes")
    addr = "0x" + data[12:].hex()
    if addr == ZERO_ADDRESS:
        raise CollateralAbiDecodeError(f"{label} resolved to zero address")
    return addr


def decode_get_address_return(result: object, label: str = "RocketStorage.getAddress") -> str:
    """Decode a standalone JSON-RPC ``eth_call`` hex return for ``getAddress(bytes32)``."""
    if type(result) is not str or _HEX_BYTES_RE.fullmatch(result) is None:
        raise CollateralAbiDecodeError(f"{label} return must be 0x-prefixed even-length hex")
    raw = bytes.fromhex(result[2:])
    return decode_address_word(raw, label)


def decode_uint256_word(data: bytes, label: str) -> int:
    """Decode a 32-byte unsigned big-endian uint256 word."""
    if not isinstance(data, bytes) or len(data) != 32:
        raise CollateralAbiDecodeError(f"{label} must return exactly 32 bytes, got {len(data)}")
    return int.from_bytes(data, "big", signed=False)


def decode_hash32_word(data: bytes, label: str) -> str:
    """Decode a 32-byte bytes32 hash word to lowercase 0x-prefixed hex."""
    if not isinstance(data, bytes) or len(data) != 32:
        raise CollateralAbiDecodeError(f"{label} must return exactly 32 bytes, got {len(data)}")
    return "0x" + data.hex()


def encode_get_eth_balance_calldata(address: str) -> bytes:
    """Encode ``Multicall3.getEthBalance(address)`` calldata (36 bytes)."""
    checked = _require_nonzero_lower_address(address, "address")
    return SEL_GET_ETH_BALANCE + (b"\x00" * 12) + bytes.fromhex(checked[2:])


def encode_aggregate3_calldata(calls: Sequence[tuple[str, bool, bytes]]) -> str:
    """Encode ``Multicall3.aggregate3((address,bool,bytes)[])`` 0x-prefixed hex calldata."""
    packed: list[tuple[str, bool, bytes]] = []
    for target, allow_failure, data in calls:
        checked_target = _require_nonzero_lower_address(target, "multicall target")
        if type(allow_failure) is not bool:
            raise TypeError("allow_failure must be a strict bool")
        if not isinstance(data, bytes):
            raise TypeError("calldata must be bytes")
        packed.append((checked_target, allow_failure, data))
    encoded = abi_encode(["(address,bool,bytes)[]"], [packed])
    return "0x" + (SEL_AGGREGATE3 + encoded).hex()


def decode_aggregate3_return(result: object, expected_count: int) -> list[tuple[bool, bytes]]:
    """Decode ``Multicall3.aggregate3`` return data fail-closed with canonical ABI verification."""
    _strict_int(expected_count, "expected_count", low=0)
    if type(result) is not str or _HEX_BYTES_RE.fullmatch(result) is None:
        raise CollateralAbiDecodeError("aggregate3 return must be 0x-prefixed even-length hex")
    raw = bytes.fromhex(result[2:])
    try:
        (items,) = abi_decode(["(bool,bytes)[]"], raw, strict=True)
    except (DecodingError, ValueError, OverflowError) as exc:
        raise CollateralAbiDecodeError(
            f"aggregate3 return undecodable: {type(exc).__name__}"
        ) from exc
    if abi_encode(["(bool,bytes)[]"], [list(items)]) != raw:
        raise CollateralAbiDecodeError("aggregate3 return is not canonically ABI-encoded")
    if len(items) != expected_count:
        raise CollateralAbiDecodeError(
            f"aggregate3 returned {len(items)} results, expected {expected_count}"
        )
    out: list[tuple[bool, bytes]] = []
    for success, data in items:
        if type(success) is not bool or not isinstance(data, bytes):
            raise CollateralAbiDecodeError("aggregate3 item has non-canonical types")
        out.append((success, data))
    return out


def build_collateral_state_multicall3_calls(
    resolved_deposit_pool_address: str,
) -> tuple[tuple[str, bool, bytes], ...]:
    """Build the canonical 10-subcall pinned ``Multicall3.aggregate3`` batch for Saturn-1 state."""
    resolved_dp = _require_nonzero_lower_address(
        resolved_deposit_pool_address, "resolved_deposit_pool_address"
    )
    return (
        (MULTICALL3_ADDRESS, False, SEL_GET_CHAIN_ID),
        (MULTICALL3_ADDRESS, False, SEL_GET_BLOCK_NUMBER),
        (MULTICALL3_ADDRESS, False, SEL_GET_LAST_BLOCK_HASH),
        (resolved_dp, False, SEL_GET_BALANCE),
        (resolved_dp, False, SEL_GET_EXCESS_BALANCE),
        (resolved_dp, True, SEL_GET_NODE_BALANCE),
        (RETH_TOKEN_ADDRESS, False, SEL_GET_TOTAL_COLLATERAL),
        (RETH_TOKEN_ADDRESS, False, SEL_GET_EXCHANGE_RATE),
        (MULTICALL3_ADDRESS, False, encode_get_eth_balance_calldata(RETH_TOKEN_ADDRESS)),
        (LEGACY_ROCKET_DEPOSIT_POOL_ADDRESS, True, SEL_GET_EXCESS_BALANCE),
    )


def decode_collateral_state_multicall3_return(
    result: object,
    *,
    resolved_deposit_pool_address: str,
) -> dict[str, Any]:
    """Decode the 10-subcall pinned ``Multicall3.aggregate3`` collateral-state batch fail-closed."""
    resolved_dp = _require_nonzero_lower_address(
        resolved_deposit_pool_address, "resolved_deposit_pool_address"
    )
    items = decode_aggregate3_return(result, 10)
    required_indices = (0, 1, 2, 3, 4, 6, 7, 8)
    for idx in required_indices:
        if items[idx][0] is not True:
            raise CollateralAbiDecodeError(f"required subcall[{idx}] returned success=false")

    chain_id = decode_uint256_word(items[0][1], "Multicall3.getChainId")
    block_number = decode_uint256_word(items[1][1], "Multicall3.getBlockNumber")
    last_block_hash = decode_hash32_word(items[2][1], "Multicall3.getLastBlockHash")
    deposit_pool_balance_wei = decode_uint256_word(items[3][1], "resolved_dp.getBalance")
    deposit_pool_excess_balance_wei = decode_uint256_word(
        items[4][1], "resolved_dp.getExcessBalance"
    )

    node_ok, node_raw = items[5]
    deposit_pool_node_balance_wei: int | None = (
        decode_uint256_word(node_raw, "resolved_dp.getNodeBalance") if node_ok else None
    )

    reth_total_collateral_wei = decode_uint256_word(
        items[6][1], "RocketTokenRETH.getTotalCollateral"
    )
    exchange_rate_wad = decode_uint256_word(items[7][1], "RocketTokenRETH.getExchangeRate")
    reth_contract_eth_balance_wei = decode_uint256_word(
        items[8][1], "Multicall3.getEthBalance(RocketTokenRETH)"
    )

    legacy_ok, legacy_raw = items[9]
    legacy_deposit_pool_excess_balance_wei: int | None = (
        decode_uint256_word(legacy_raw, "legacy_dp.getExcessBalance") if legacy_ok else None
    )

    collateral_state = build_collateral_state(
        resolved_deposit_pool_address=resolved_dp,
        reth_contract_eth_balance_wei=reth_contract_eth_balance_wei,
        deposit_pool_balance_wei=deposit_pool_balance_wei,
        deposit_pool_excess_balance_wei=deposit_pool_excess_balance_wei,
        reth_total_collateral_wei=reth_total_collateral_wei,
        deposit_pool_node_balance_wei=deposit_pool_node_balance_wei,
        legacy_deposit_pool_excess_balance_wei=legacy_deposit_pool_excess_balance_wei,
    )
    return {
        "chain_id": chain_id,
        "block_number": block_number,
        "last_block_hash": last_block_hash,
        "exchange_rate_wad": exchange_rate_wad,
        "collateral_state": collateral_state,
    }


# ---------------------------------------------------------------------------
# Fail-closed collateral state construction & conservation verification
# ---------------------------------------------------------------------------


def build_collateral_state(
    *,
    resolved_deposit_pool_address: str,
    reth_contract_eth_balance_wei: int,
    deposit_pool_balance_wei: int,
    deposit_pool_excess_balance_wei: int,
    reth_total_collateral_wei: int,
    deposit_pool_node_balance_wei: int | None = None,
    legacy_deposit_pool_excess_balance_wei: int | None = None,
) -> dict[str, Any]:
    """Build and fail-closed verify Saturn-1 collateral state and 0-wei conservation."""
    resolved_dp = _require_nonzero_lower_address(
        resolved_deposit_pool_address, "resolved_deposit_pool_address"
    )
    reth_eth = _strict_int(
        reth_contract_eth_balance_wei, "reth_contract_eth_balance_wei", low=0, high=UINT256_MAX
    )
    dp_bal = _strict_int(
        deposit_pool_balance_wei, "deposit_pool_balance_wei", low=0, high=UINT256_MAX
    )
    dp_excess = _strict_int(
        deposit_pool_excess_balance_wei,
        "deposit_pool_excess_balance_wei",
        low=0,
        high=UINT256_MAX,
    )
    total_coll = _strict_int(
        reth_total_collateral_wei, "reth_total_collateral_wei", low=0, high=UINT256_MAX
    )
    dp_node = (
        None
        if deposit_pool_node_balance_wei is None
        else _strict_int(
            deposit_pool_node_balance_wei,
            "deposit_pool_node_balance_wei",
            low=0,
            high=UINT256_MAX,
        )
    )
    legacy_excess = (
        None
        if legacy_deposit_pool_excess_balance_wei is None
        else _strict_int(
            legacy_deposit_pool_excess_balance_wei,
            "legacy_deposit_pool_excess_balance_wei",
            low=0,
            high=UINT256_MAX,
        )
    )

    if dp_excess > dp_bal:
        raise ValueError(
            f"collateral conservation failed: deposit_pool_excess_balance_wei ({dp_excess}) > "
            f"deposit_pool_balance_wei ({dp_bal})"
        )
    expected_total = reth_eth + dp_excess
    if total_coll != expected_total:
        raise ValueError(
            f"collateral conservation failed: reth_total_collateral_wei ({total_coll}) != "
            f"reth_contract_eth_balance_wei ({reth_eth}) + "
            f"deposit_pool_excess_balance_wei ({dp_excess}) = {expected_total}"
        )

    upgraded = resolved_dp != LEGACY_ROCKET_DEPOSIT_POOL_ADDRESS
    if not upgraded and legacy_excess is not None and legacy_excess != dp_excess:
        raise ValueError(
            f"legacy_deposit_pool_excess_balance_wei ({legacy_excess}) disagrees with "
            f"deposit_pool_excess_balance_wei ({dp_excess}) when resolved == legacy"
        )

    queue_locked = dp_bal - dp_excess
    legacy_phantom: int | None = (
        None if legacy_excess is None else max(0, legacy_excess - dp_excess)
    )

    return {
        "rocket_storage_address": ROCKET_STORAGE_ADDRESS,
        "rocket_deposit_pool_key_bytes32": ROCKET_DEPOSIT_POOL_KEY_HEX,
        "resolved_deposit_pool_address": resolved_dp,
        "legacy_deposit_pool_address": LEGACY_ROCKET_DEPOSIT_POOL_ADDRESS,
        "deposit_pool_upgraded_from_legacy": upgraded,
        "reth_token_address": RETH_TOKEN_ADDRESS,
        "reth_contract_eth_balance_wei": str(reth_eth),
        "deposit_pool_balance_wei": str(dp_bal),
        "deposit_pool_excess_balance_wei": str(dp_excess),
        "deposit_pool_node_balance_wei": None if dp_node is None else str(dp_node),
        "reth_total_collateral_wei": str(total_coll),
        "conservation_verified": True,
        "queue_locked_deposit_pool_wei": str(queue_locked),
        "immediately_burnable_eth_wei": str(total_coll),
        "legacy_deposit_pool_excess_balance_wei": (
            None if legacy_excess is None else str(legacy_excess)
        ),
        "legacy_excess_phantom_wei": None if legacy_phantom is None else str(legacy_phantom),
    }


def _verify_collateral_state_mapping(
    state: object,
) -> tuple[int, int, int, int, bool, int | None] | None:
    if not isinstance(state, Mapping) or set(state) != _COLLATERAL_STATE_KEYS:
        return None
    if (
        state["rocket_storage_address"] != ROCKET_STORAGE_ADDRESS
        or state["rocket_deposit_pool_key_bytes32"] != ROCKET_DEPOSIT_POOL_KEY_HEX
        or not _is_nonzero_lower_address(state["resolved_deposit_pool_address"])
        or state["legacy_deposit_pool_address"] != LEGACY_ROCKET_DEPOSIT_POOL_ADDRESS
        or type(state["deposit_pool_upgraded_from_legacy"]) is not bool
        or state["reth_token_address"] != RETH_TOKEN_ADDRESS
        or not _is_nonneg_dec_str(state["reth_contract_eth_balance_wei"])
        or not _is_nonneg_dec_str(state["deposit_pool_balance_wei"])
        or not _is_nonneg_dec_str(state["deposit_pool_excess_balance_wei"])
        or not _is_opt_nonneg_dec_str(state["deposit_pool_node_balance_wei"])
        or not _is_nonneg_dec_str(state["reth_total_collateral_wei"])
        or state["conservation_verified"] is not True
        or not _is_nonneg_dec_str(state["queue_locked_deposit_pool_wei"])
        or not _is_nonneg_dec_str(state["immediately_burnable_eth_wei"])
        or not _is_opt_nonneg_dec_str(state["legacy_deposit_pool_excess_balance_wei"])
        or not _is_opt_nonneg_dec_str(state["legacy_excess_phantom_wei"])
    ):
        return None

    resolved_dp = str(state["resolved_deposit_pool_address"])
    upgraded = resolved_dp != LEGACY_ROCKET_DEPOSIT_POOL_ADDRESS
    if state["deposit_pool_upgraded_from_legacy"] is not upgraded:
        return None

    reth_eth = int(state["reth_contract_eth_balance_wei"], 10)
    dp_bal = int(state["deposit_pool_balance_wei"], 10)
    dp_excess = int(state["deposit_pool_excess_balance_wei"], 10)
    total_coll = int(state["reth_total_collateral_wei"], 10)
    queue_locked = int(state["queue_locked_deposit_pool_wei"], 10)
    imm_burn = int(state["immediately_burnable_eth_wei"], 10)

    if dp_excess > dp_bal:
        return None
    if total_coll != reth_eth + dp_excess:
        return None
    if queue_locked != dp_bal - dp_excess:
        return None
    if imm_burn != total_coll:
        return None

    raw_legacy_excess = state["legacy_deposit_pool_excess_balance_wei"]
    raw_legacy_phantom = state["legacy_excess_phantom_wei"]
    legacy_phantom: int | None
    if raw_legacy_excess is None:
        if raw_legacy_phantom is not None:
            return None
        legacy_phantom = None
    else:
        if raw_legacy_phantom is None:
            return None
        legacy_excess = int(raw_legacy_excess, 10)
        if not upgraded and legacy_excess != dp_excess:
            return None
        expected_phantom = max(0, legacy_excess - dp_excess)
        if int(raw_legacy_phantom, 10) != expected_phantom:
            return None
        legacy_phantom = expected_phantom

    return imm_burn, dp_bal, dp_excess, queue_locked, upgraded, legacy_phantom


def seal_collateral_snapshot(body: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` to a pure-integer collateral snapshot body."""
    if not isinstance(body, Mapping):
        raise TypeError("collateral snapshot body must be a mapping")
    if _contains_float(body):
        raise ValueError("collateral snapshot body must not contain floats")
    clean = {k: v for k, v in body.items() if k != "report_sha256"}
    return {**clean, "report_sha256": sha256_hex(canonical_json(clean))}


def verify_collateral_snapshot(snapshot: object) -> bool:
    """Fail-closed verifier for sealed ``oasis.reth-burnable-collateral-snapshot.v1`` artifacts."""
    if not isinstance(snapshot, Mapping):
        return False
    if _contains_float(snapshot) or _has_unlocked_nested_authority(snapshot):
        return False
    if set(snapshot) != _SEALED_SNAPSHOT_REQUIRED_KEYS:
        return False
    if snapshot["schema"] != COLLATERAL_SNAPSHOT_SCHEMA:
        return False
    if snapshot["shadow_only"] is not True or snapshot["observation_only"] is not True:
        return False
    for flag in _FALSE_AUTHORITY_KEYS:
        if snapshot[flag] is not False:
            return False
    if type(snapshot["rpc_cost_usd_micros"]) is not int or snapshot["rpc_cost_usd_micros"] != 0:
        return False
    if (
        type(snapshot["chain_id"]) is not int
        or snapshot["chain_id"] != MAINNET_CHAIN_ID
        or not _is_pos_int(snapshot["block_number"])
        or not _is_hash32(snapshot["block_hash"])
        or not _is_hash32(snapshot["parent_hash"])
        or not _is_pos_dec_str(snapshot["exchange_rate_wad"])
        or not isinstance(snapshot["rpc_evidence"], list)
    ):
        return False
    report_sha = snapshot["report_sha256"]
    if not _is_sha256(report_sha):
        return False
    body = {k: v for k, v in snapshot.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != report_sha:
        return False
    return _verify_collateral_state_mapping(snapshot["collateral_state"]) is not None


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
    """Exact integer 2-tx vs single-tx crossover base fee threshold."""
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


def classify_immediate_actionability(
    *,
    immediately_burnable_eth_wei: int,
    max_burnable_reth_wei: int,
    live_winner: str,
) -> str:
    """Deterministically classify immediate burnable-collateral actionability into 5 regimes."""
    _strict_int(immediately_burnable_eth_wei, "immediately_burnable_eth_wei", low=0)
    _strict_int(max_burnable_reth_wei, "max_burnable_reth_wei", low=0)
    if immediately_burnable_eth_wei == 0 or max_burnable_reth_wei == 0:
        return ACTIONABILITY_ZERO_BURNABLE_COLLATERAL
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
# Fail-closed same-block binding across cl_probe, wsteth_pools, and collateral
# ---------------------------------------------------------------------------


def _extract_and_bind_same_block(
    *,
    cl_probe: Mapping[str, Any],
    wsteth_pools: Mapping[str, Any],
    verify_input_sha256: bool,
    base_fee_wei_override: int | None,
    exchange_rate_wad_override: int | None,
) -> tuple[dict[str, Any], str, str, int, str | None]:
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
    ws_parent_hash: str | None = None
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
        raw_ws_parent = ws_prov.get("parent_hash")
        if raw_ws_parent is not None:
            ws_parent_hash = _require_hash32(raw_ws_parent, "wsteth_pools.provenance.parent_hash")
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
    return (
        block_binding,
        book.report_sha256,
        wsteth_oracle.source_sha256,
        effective_base_fee,
        ws_parent_hash,
    )


def _resolve_and_bind_collateral_state(
    *,
    collateral_snapshot: Mapping[str, Any] | None,
    resolved_deposit_pool_address: str | None,
    reth_contract_eth_balance_wei: int | None,
    deposit_pool_balance_wei: int | None,
    deposit_pool_excess_balance_wei: int | None,
    reth_total_collateral_wei: int | None,
    deposit_pool_node_balance_wei: int | None,
    legacy_deposit_pool_excess_balance_wei: int | None,
    pinned_block_number: int,
    pinned_block_hash: str,
    pinned_parent_hash: str | None,
    cl_probe_rate: int,
    collateral_source_override: str | None,
    collateral_snapshot_file_sha256: str | None,
) -> tuple[dict[str, Any], str, str | None, str | None]:
    explicit_fields = (
        resolved_deposit_pool_address,
        reth_contract_eth_balance_wei,
        deposit_pool_balance_wei,
        deposit_pool_excess_balance_wei,
        reth_total_collateral_wei,
        deposit_pool_node_balance_wei,
        legacy_deposit_pool_excess_balance_wei,
    )
    has_explicit = any(val is not None for val in explicit_fields)

    if collateral_snapshot is not None and has_explicit:
        raise ValueError(
            "provide either collateral_snapshot or explicit collateral state arguments, not both"
        )
    if collateral_snapshot is None and not has_explicit:
        raise ValueError("must provide collateral_snapshot or explicit collateral state arguments")

    if collateral_snapshot is not None:
        if not isinstance(collateral_snapshot, Mapping):
            raise TypeError("collateral_snapshot must be a mapping")
        if _contains_float(collateral_snapshot):
            raise ValueError("collateral_snapshot must not contain floats")
        if _has_unlocked_nested_authority(collateral_snapshot):
            raise ValueError("collateral_snapshot contains unlocked authority flags")

        is_sealed = "schema" in collateral_snapshot or "report_sha256" in collateral_snapshot
        if is_sealed:
            if not verify_collateral_snapshot(collateral_snapshot):
                raise ValueError("collateral_snapshot failed fail-closed verification")
            snap_blk = int(collateral_snapshot["block_number"])
            snap_hash = str(collateral_snapshot["block_hash"])
            snap_parent = str(collateral_snapshot["parent_hash"])
            snap_rate = int(collateral_snapshot["exchange_rate_wad"], 10)
            if snap_blk != pinned_block_number or snap_hash != pinned_block_hash:
                raise ValueError(
                    f"collateral_snapshot same-block mismatch: "
                    f"snapshot=({snap_blk}, {snap_hash}) != "
                    f"pools=({pinned_block_number}, {pinned_block_hash})"
                )
            if pinned_parent_hash is not None and snap_parent != pinned_parent_hash:
                raise ValueError(
                    f"collateral_snapshot parent_hash mismatch: "
                    f"{snap_parent} != {pinned_parent_hash}"
                )
            if snap_rate != cl_probe_rate:
                raise ValueError(
                    f"collateral_snapshot exchange_rate_wad mismatch: "
                    f"{snap_rate} != {cl_probe_rate}"
                )
            collateral_state = dict(collateral_snapshot["collateral_state"])
            snap_schema: str | None = COLLATERAL_SNAPSHOT_SCHEMA
            snap_sha: str | None = str(collateral_snapshot["report_sha256"])
        else:
            extra_keys = set(collateral_snapshot) - _UNSEALED_SNAPSHOT_ALLOWED_KEYS
            if extra_keys:
                raise ValueError(
                    f"unsealed collateral_snapshot has unknown keys: {sorted(extra_keys)}"
                )
            if "chain_id" in collateral_snapshot and (
                type(collateral_snapshot["chain_id"]) is not int
                or collateral_snapshot["chain_id"] != MAINNET_CHAIN_ID
            ):
                raise ValueError(f"collateral_snapshot.chain_id must be {MAINNET_CHAIN_ID}")
            if "block_number" in collateral_snapshot:
                snap_blk = _strict_int(
                    collateral_snapshot["block_number"], "collateral_snapshot.block_number", low=1
                )
                if snap_blk != pinned_block_number:
                    raise ValueError(
                        f"collateral_snapshot block_number ({snap_blk}) != "
                        f"pinned block_number ({pinned_block_number})"
                    )
            if "block_hash" in collateral_snapshot:
                snap_hash = _require_hash32(
                    collateral_snapshot["block_hash"], "collateral_snapshot.block_hash"
                )
                if snap_hash != pinned_block_hash:
                    raise ValueError(
                        f"collateral_snapshot block_hash ({snap_hash}) != "
                        f"pinned block_hash ({pinned_block_hash})"
                    )
            if "parent_hash" in collateral_snapshot:
                snap_parent = _require_hash32(
                    collateral_snapshot["parent_hash"], "collateral_snapshot.parent_hash"
                )
                if pinned_parent_hash is not None and snap_parent != pinned_parent_hash:
                    raise ValueError(
                        f"collateral_snapshot parent_hash ({snap_parent}) != "
                        f"pinned parent_hash ({pinned_parent_hash})"
                    )
            if "exchange_rate_wad" in collateral_snapshot:
                snap_rate = _parse_pos_decimal_or_int(
                    collateral_snapshot["exchange_rate_wad"],
                    "collateral_snapshot.exchange_rate_wad",
                )
                if snap_rate != cl_probe_rate:
                    raise ValueError(
                        f"collateral_snapshot exchange_rate_wad ({snap_rate}) != "
                        f"cl_probe ({cl_probe_rate})"
                    )
            if (
                "rocket_storage_address" in collateral_snapshot
                and collateral_snapshot["rocket_storage_address"] != ROCKET_STORAGE_ADDRESS
            ):
                raise ValueError("collateral_snapshot.rocket_storage_address mismatch")
            if (
                "legacy_deposit_pool_address" in collateral_snapshot
                and collateral_snapshot["legacy_deposit_pool_address"]
                != LEGACY_ROCKET_DEPOSIT_POOL_ADDRESS
            ):
                raise ValueError("collateral_snapshot.legacy_deposit_pool_address mismatch")
            if (
                "reth_token_address" in collateral_snapshot
                and collateral_snapshot["reth_token_address"] != RETH_TOKEN_ADDRESS
            ):
                raise ValueError("collateral_snapshot.reth_token_address mismatch")

            raw_node = collateral_snapshot.get("deposit_pool_node_balance_wei")
            raw_legacy_ex = collateral_snapshot.get("legacy_deposit_pool_excess_balance_wei")
            collateral_state = build_collateral_state(
                resolved_deposit_pool_address=_require_nonzero_lower_address(
                    collateral_snapshot.get("resolved_deposit_pool_address"),
                    "collateral_snapshot.resolved_deposit_pool_address",
                ),
                reth_contract_eth_balance_wei=_parse_nonneg_decimal_or_int(
                    collateral_snapshot.get("reth_contract_eth_balance_wei"),
                    "collateral_snapshot.reth_contract_eth_balance_wei",
                ),
                deposit_pool_balance_wei=_parse_nonneg_decimal_or_int(
                    collateral_snapshot.get("deposit_pool_balance_wei"),
                    "collateral_snapshot.deposit_pool_balance_wei",
                ),
                deposit_pool_excess_balance_wei=_parse_nonneg_decimal_or_int(
                    collateral_snapshot.get("deposit_pool_excess_balance_wei"),
                    "collateral_snapshot.deposit_pool_excess_balance_wei",
                ),
                reth_total_collateral_wei=_parse_nonneg_decimal_or_int(
                    collateral_snapshot.get("reth_total_collateral_wei"),
                    "collateral_snapshot.reth_total_collateral_wei",
                ),
                deposit_pool_node_balance_wei=(
                    None
                    if raw_node is None
                    else _parse_nonneg_decimal_or_int(
                        raw_node, "collateral_snapshot.deposit_pool_node_balance_wei"
                    )
                ),
                legacy_deposit_pool_excess_balance_wei=(
                    None
                    if raw_legacy_ex is None
                    else _parse_nonneg_decimal_or_int(
                        raw_legacy_ex, "collateral_snapshot.legacy_deposit_pool_excess_balance_wei"
                    )
                ),
            )
            snap_schema = None
            snap_sha = None

        source = (
            COLLATERAL_SOURCE_SNAPSHOT_JSON
            if collateral_source_override is None
            else collateral_source_override
        )
    else:
        if collateral_snapshot_file_sha256 is not None:
            raise ValueError("collateral_snapshot_file_sha256 requires collateral_snapshot")
        if (
            resolved_deposit_pool_address is None
            or reth_contract_eth_balance_wei is None
            or deposit_pool_balance_wei is None
            or deposit_pool_excess_balance_wei is None
            or reth_total_collateral_wei is None
        ):
            raise ValueError(
                "explicit collateral mode requires resolved_deposit_pool_address, "
                "reth_contract_eth_balance_wei, deposit_pool_balance_wei, "
                "deposit_pool_excess_balance_wei, and reth_total_collateral_wei"
            )
        collateral_state = build_collateral_state(
            resolved_deposit_pool_address=resolved_deposit_pool_address,
            reth_contract_eth_balance_wei=reth_contract_eth_balance_wei,
            deposit_pool_balance_wei=deposit_pool_balance_wei,
            deposit_pool_excess_balance_wei=deposit_pool_excess_balance_wei,
            reth_total_collateral_wei=reth_total_collateral_wei,
            deposit_pool_node_balance_wei=deposit_pool_node_balance_wei,
            legacy_deposit_pool_excess_balance_wei=legacy_deposit_pool_excess_balance_wei,
        )
        snap_schema = None
        snap_sha = None
        source = (
            COLLATERAL_SOURCE_EXPLICIT
            if collateral_source_override is None
            else collateral_source_override
        )

    if source not in VALID_COLLATERAL_SOURCES:
        raise ValueError(f"unsupported collateral_source: {source!r}")
    if source == COLLATERAL_SOURCE_SNAPSHOT_JSON and collateral_snapshot is None:
        raise ValueError("collateral_snapshot_json source requires collateral_snapshot")

    return collateral_state, source, snap_schema, snap_sha


# ---------------------------------------------------------------------------
# Frontier, size-row, immediate assessment, and phantom-comparison builders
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


def _build_size_row_from_frontier(
    *,
    size_id: str,
    size_eth_wei: int,
    max_burnable_reth_wei: int,
    is_immediate_burnable_size: bool,
    is_naive_deposit_pool_size: bool,
    is_reference_megapool_inflow: bool,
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
        "size_id": size_id,
        "size_eth_wei": str(size_eth_wei),
        "max_burnable_reth_wei": str(max_burnable_reth_wei),
        "is_immediate_burnable_size": is_immediate_burnable_size,
        "is_naive_deposit_pool_size": is_naive_deposit_pool_size,
        "is_reference_megapool_inflow": is_reference_megapool_inflow,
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


def _compute_immediate_burnable_assessment(
    *,
    megapool_inflow_frontier: Sequence[Mapping[str, Any]],
    effective_base_fee_wei: int,
) -> dict[str, Any]:
    imm_rows = [
        row for row in megapool_inflow_frontier if row["is_immediate_burnable_size"] is True
    ]
    if len(imm_rows) != 1:
        raise ValueError(
            "megapool_inflow_frontier must contain exactly one is_immediate_burnable_size row"
        )
    imm_row = imm_rows[0]

    imm_wei = int(imm_row["size_eth_wei"], 10)
    imm_max_burn = int(imm_row["max_burnable_reth_wei"], 10)
    live_winner = str(imm_row["live_winner"])
    actionability = classify_immediate_actionability(
        immediately_burnable_eth_wei=imm_wei,
        max_burnable_reth_wei=imm_max_burn,
        live_winner=live_winner,
    )

    smallest_prof_inflow: str | None = None
    smallest_dual_inflow: str | None = None
    for row in megapool_inflow_frontier:
        if row["is_reference_megapool_inflow"] is not True:
            continue
        winner = row["live_winner"]
        if smallest_prof_inflow is None and winner != WINNER_NONE_PROFITABLE:
            smallest_prof_inflow = str(row["size_eth_wei"])
        if smallest_dual_inflow is None and winner == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
            smallest_dual_inflow = str(row["size_eth_wei"])

    return {
        "immediately_burnable_eth_wei": str(imm_wei),
        "max_burnable_reth_wei": str(imm_max_burn),
        "effective_base_fee_wei": str(effective_base_fee_wei),
        "immediate_actionability": actionability,
        "live_winner": live_winner,
        "live_net_profit_wei": str(imm_row["live_net_profit_wei"]),
        "best_single_tx_route": str(imm_row["live_best_single_venue"]),
        "best_single_tx_net_profit_wei": str(imm_row["live_best_single_net_profit_wei"]),
        "dual_2tx_net_profit_wei": str(imm_row["live_dual_2tx_net_profit_wei"]),
        "dual_2tx_gain_vs_best_single_wei": str(imm_row["live_dual_2tx_gain_vs_best_single_wei"]),
        "ekubo_breakeven_base_fee_wei": str(imm_row["ekubo_breakeven_base_fee_wei"]),
        "wsteth_breakeven_base_fee_wei": str(imm_row["wsteth_breakeven_base_fee_wei"]),
        "dual_2tx_breakeven_base_fee_wei": str(imm_row["dual_2tx_breakeven_base_fee_wei"]),
        "breakeven_base_fee_wei": str(imm_row["breakeven_base_fee_wei"]),
        "crossover_reference_single_route": imm_row["crossover_reference_single_route"],
        "dual_vs_single_crossover_base_fee_wei": imm_row["dual_vs_single_crossover_base_fee_wei"],
        "smallest_profitable_megapool_inflow_wei": smallest_prof_inflow,
        "smallest_dual_2tx_winning_megapool_inflow_wei": smallest_dual_inflow,
    }


def _compute_phantom_deposit_pool_comparison(
    *,
    collateral_state: Mapping[str, Any],
    megapool_inflow_frontier: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    imm_rows = [
        row for row in megapool_inflow_frontier if row["is_immediate_burnable_size"] is True
    ]
    naive_rows = [
        row for row in megapool_inflow_frontier if row["is_naive_deposit_pool_size"] is True
    ]
    if len(imm_rows) != 1 or len(naive_rows) != 1:
        raise ValueError(
            "megapool_inflow_frontier must contain exactly one immediate and one naive row"
        )
    imm_row = imm_rows[0]
    naive_row = naive_rows[0]

    queue_locked_wei = int(collateral_state["queue_locked_deposit_pool_wei"], 10)
    imm_winner = str(imm_row["live_winner"])
    imm_net = int(imm_row["live_net_profit_wei"], 10)
    naive_winner = str(naive_row["live_winner"])
    naive_net = int(naive_row["live_net_profit_wei"], 10)

    naive_profitable = naive_winner != WINNER_NONE_PROFITABLE
    imm_profitable = imm_winner != WINNER_NONE_PROFITABLE
    phantom_trap = queue_locked_wei > 0 and (
        naive_net > imm_net or (naive_profitable and not imm_profitable)
    )
    overstatement = max(0, naive_net - imm_net)

    raw_legacy_phantom = collateral_state["legacy_excess_phantom_wei"]
    legacy_stale_phantom_detected = (
        collateral_state["deposit_pool_upgraded_from_legacy"] is True
        and raw_legacy_phantom is not None
        and int(raw_legacy_phantom, 10) > 0
    )

    return {
        "deposit_pool_balance_wei": str(collateral_state["deposit_pool_balance_wei"]),
        "deposit_pool_excess_balance_wei": str(collateral_state["deposit_pool_excess_balance_wei"]),
        "queue_locked_deposit_pool_wei": str(queue_locked_wei),
        "immediately_burnable_eth_wei": str(collateral_state["immediately_burnable_eth_wei"]),
        "immediate_burnable_winner": imm_winner,
        "immediate_burnable_net_profit_wei": str(imm_net),
        "naive_deposit_pool_winner": naive_winner,
        "naive_deposit_pool_net_profit_wei": str(naive_net),
        "naive_deposit_pool_breakeven_base_fee_wei": str(naive_row["breakeven_base_fee_wei"]),
        "naive_deposit_pool_dual_vs_single_crossover_base_fee_wei": naive_row[
            "dual_vs_single_crossover_base_fee_wei"
        ],
        "phantom_liquidity_trap_detected": phantom_trap,
        "phantom_profit_overstatement_wei": str(overstatement),
        "legacy_deposit_pool_excess_balance_wei": collateral_state[
            "legacy_deposit_pool_excess_balance_wei"
        ],
        "legacy_excess_phantom_wei": raw_legacy_phantom,
        "legacy_stale_address_phantom_detected": legacy_stale_phantom_detected,
    }


def _compute_summary(
    *,
    megapool_inflow_frontier: Sequence[Mapping[str, Any]],
    base_fee_ladder: Sequence[Mapping[str, Any]],
    immediate_actionability: str,
    phantom_liquidity_trap_detected: bool,
    legacy_stale_address_phantom_detected: bool,
    deposit_pool_upgraded_from_legacy: bool,
) -> dict[str, Any]:
    ref_count = sum(
        1 for row in megapool_inflow_frontier if row["is_reference_megapool_inflow"] is True
    )
    prof_ref_count = sum(
        1
        for row in megapool_inflow_frontier
        if row["is_reference_megapool_inflow"] is True
        and row["live_winner"] != WINNER_NONE_PROFITABLE
    )
    dual_ref_count = sum(
        1
        for row in megapool_inflow_frontier
        if row["is_reference_megapool_inflow"] is True
        and row["live_winner"] == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
    )
    dual_cells = 0
    ek_cells = 0
    ws_cells = 0
    unprof_cells = 0
    for row in megapool_inflow_frontier:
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
        "size_sweep_count": len(megapool_inflow_frontier),
        "reference_megapool_inflow_count": ref_count,
        "base_fee_count": len(base_fee_ladder),
        "frontier_cell_count": len(megapool_inflow_frontier) * len(base_fee_ladder),
        "immediate_actionability": immediate_actionability,
        "phantom_liquidity_trap_detected": phantom_liquidity_trap_detected,
        "legacy_stale_address_phantom_detected": legacy_stale_address_phantom_detected,
        "deposit_pool_upgraded_from_legacy": deposit_pool_upgraded_from_legacy,
        "profitable_megapool_inflow_count_at_live_base_fee": prof_ref_count,
        "dual_2tx_winning_megapool_inflow_count_at_live_base_fee": dual_ref_count,
        "dual_2tx_winning_frontier_cell_count": dual_cells,
        "ekubo_winning_frontier_cell_count": ek_cells,
        "wsteth_winning_frontier_cell_count": ws_cells,
        "unprofitable_frontier_cell_count": unprof_cells,
    }


def seal_burnable_collateral_regime_report(body: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` to a pure-integer burnable collateral regime body."""
    if not isinstance(body, Mapping):
        raise TypeError("report body must be a mapping")
    if _contains_float(body):
        raise ValueError("report body must not contain floats")
    clean = {k: v for k, v in body.items() if k != "report_sha256"}
    return {**clean, "report_sha256": sha256_hex(canonical_json(clean))}


# ---------------------------------------------------------------------------
# Main analyzer entrypoint
# ---------------------------------------------------------------------------


def analyze_burnable_collateral_regime(
    cl_probe: Mapping[str, Any],
    wsteth_pools: Mapping[str, Any],
    *,
    collateral_snapshot: Mapping[str, Any] | None = None,
    resolved_deposit_pool_address: str | None = None,
    reth_contract_eth_balance_wei: int | None = None,
    deposit_pool_balance_wei: int | None = None,
    deposit_pool_excess_balance_wei: int | None = None,
    reth_total_collateral_wei: int | None = None,
    deposit_pool_node_balance_wei: int | None = None,
    legacy_deposit_pool_excess_balance_wei: int | None = None,
    osaka_whale_drill: Mapping[str, Any] | None = None,
    reference_megapool_inflows_eth_wei: Sequence[int] = DEFAULT_REFERENCE_MEGAPOOL_INFLOWS_ETH_WEI,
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
    collateral_snapshot_file_sha256: str | None = None,
    capture_mode: str = CAPTURE_MODE_OFFLINE,
    capture_requests_used: int = 0,
    capture_rpc_url_redacted: str | None = None,
    collateral_source_override: str | None = None,
    perf_counter_ns: Callable[[], int] = time.perf_counter_ns,
) -> dict[str, Any]:
    """Run Saturn-1 Burnable Collateral & Queue-Lock Regime analysis (pure integer, 1 Rust call).

    Enforces fail-closed same-block Mainnet binding across ``cl_probe``, ``wsteth_pools``, and
    ``collateral_snapshot``, verifies exact 0-wei collateral conservation, evaluates all positive
    sizes across ``{immediately_burnable_eth_wei, deposit_pool_balance_wei}`` union
    ``reference_megapool_inflows_eth_wei`` in ONE compiled Rust FFI call, detects queue-lock and
    stale-legacy phantom liquidity traps, and seals the report with ``report_sha256``.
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
        (collateral_snapshot_file_sha256, "collateral_snapshot_file_sha256"),
    ):
        if file_sha_val is not None:
            _require_sha256(file_sha_val, label)

    if not reference_megapool_inflows_eth_wei:
        raise ValueError("reference_megapool_inflows_eth_wei must be non-empty")
    checked_ref_inflows = [
        _strict_int(sz, f"reference_megapool_inflows_eth_wei[{idx}]", low=1, high=UINT256_MAX)
        for idx, sz in enumerate(reference_megapool_inflows_eth_wei)
    ]
    sorted_ref_inflows = tuple(sorted(set(checked_ref_inflows)))
    ref_inflows_set = frozenset(sorted_ref_inflows)

    if not base_fees_wei:
        raise ValueError("base_fees_wei must be non-empty")
    checked_ref_fees = [
        _strict_int(fee, f"base_fees_wei[{idx}]", low=0, high=UINT256_MAX)
        for idx, fee in enumerate(base_fees_wei)
    ]
    sorted_ref_fees = tuple(sorted(set(checked_ref_fees)))
    ref_fees_set = frozenset(sorted_ref_fees)

    # Same-block binding across cl_probe and wsteth_pools.
    (
        block_binding,
        cl_probe_sha,
        wsteth_pools_sha,
        effective_base_fee_wei,
        pinned_parent_hash,
    ) = _extract_and_bind_same_block(
        cl_probe=cl_probe,
        wsteth_pools=wsteth_pools,
        verify_input_sha256=verify_input_sha256,
        base_fee_wei_override=base_fee_wei_override,
        exchange_rate_wad_override=exchange_rate_wad_override,
    )
    effective_rate = int(block_binding["exchange_rate_wad"], 10)
    cl_probe_rate = int(block_binding["cl_probe_exchange_rate_wad"], 10)
    pinned_block_number = int(block_binding["block_number"])
    pinned_block_hash = str(block_binding["block_hash"])

    # Fail-closed collateral state binding & 0-wei conservation check.
    collateral_state, collateral_source, coll_snap_schema, coll_snap_sha = (
        _resolve_and_bind_collateral_state(
            collateral_snapshot=collateral_snapshot,
            resolved_deposit_pool_address=resolved_deposit_pool_address,
            reth_contract_eth_balance_wei=reth_contract_eth_balance_wei,
            deposit_pool_balance_wei=deposit_pool_balance_wei,
            deposit_pool_excess_balance_wei=deposit_pool_excess_balance_wei,
            reth_total_collateral_wei=reth_total_collateral_wei,
            deposit_pool_node_balance_wei=deposit_pool_node_balance_wei,
            legacy_deposit_pool_excess_balance_wei=legacy_deposit_pool_excess_balance_wei,
            pinned_block_number=pinned_block_number,
            pinned_block_hash=pinned_block_hash,
            pinned_parent_hash=pinned_parent_hash,
            cl_probe_rate=cl_probe_rate,
            collateral_source_override=collateral_source_override,
            collateral_snapshot_file_sha256=collateral_snapshot_file_sha256,
        )
    )
    immediately_burnable_wei = int(collateral_state["immediately_burnable_eth_wei"], 10)
    dp_balance_wei = int(collateral_state["deposit_pool_balance_wei"], 10)

    # Optional fail-closed Osaka whale drill gas calibration.
    parsed_drill = (
        None
        if osaka_whale_drill is None
        else parse_osaka_whale_drill(osaka_whale_drill, verify_report_sha256=verify_input_sha256)
    )
    if parsed_drill is None and osaka_whale_drill_file_sha256 is not None:
        raise ValueError("osaka_whale_drill_file_sha256 requires osaka_whale_drill")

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

    # Build sorted deduplicated size sweep & base-fee ladder.
    for inflow in sorted_ref_inflows:
        if (inflow * WAD) // effective_rate <= 0:
            raise ValueError(
                f"reference megapool inflow {inflow} yields 0 max_burnable_reth_wei "
                f"at rate {effective_rate}"
            )

    sorted_all_sizes = tuple(
        sorted({*sorted_ref_inflows, immediately_burnable_wei, dp_balance_wei})
    )
    rust_surges_wei = tuple(sz for sz in sorted_all_sizes if (sz * WAD) // effective_rate >= 1)
    if not (1 <= len(rust_surges_wei) <= MAX_RUST_DUAL_DEEP_SURGES):
        raise ValueError(
            f"evaluated size sweep count must be in 1..={MAX_RUST_DUAL_DEEP_SURGES}, "
            f"got {len(rust_surges_wei)}"
        )

    sorted_all_fees = tuple(sorted({*sorted_ref_fees, effective_base_fee_wei}))
    if not (1 <= len(sorted_all_fees) <= MAX_RUST_DUAL_DEEP_BASE_FEES):
        raise ValueError(
            f"base_fee sweep size must be in 1..={MAX_RUST_DUAL_DEEP_BASE_FEES}, "
            f"got {len(sorted_all_fees)}"
        )

    # Single compiled Rust FFI evaluation across the entire deduplicated matrix!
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

    surge_by_eth_wei: dict[int, Mapping[str, Any]] = {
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

    megapool_inflow_frontier: list[dict[str, Any]] = []
    for idx, sz_wei in enumerate(sorted_all_sizes, start=1):
        size_id = f"size_{idx:02d}"
        max_burn = (sz_wei * WAD) // effective_rate
        is_imm = sz_wei == immediately_burnable_wei
        is_naive = sz_wei == dp_balance_wei
        is_ref = sz_wei in ref_inflows_set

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
            surge_rec = surge_by_eth_wei[sz_wei]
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

        megapool_inflow_frontier.append(
            _build_size_row_from_frontier(
                size_id=size_id,
                size_eth_wei=sz_wei,
                max_burnable_reth_wei=max_burn,
                is_immediate_burnable_size=is_imm,
                is_naive_deposit_pool_size=is_naive,
                is_reference_megapool_inflow=is_ref,
                frontier=frontier,
            )
        )

    immediate_assessment = _compute_immediate_burnable_assessment(
        megapool_inflow_frontier=megapool_inflow_frontier,
        effective_base_fee_wei=effective_base_fee_wei,
    )
    phantom_comparison = _compute_phantom_deposit_pool_comparison(
        collateral_state=collateral_state,
        megapool_inflow_frontier=megapool_inflow_frontier,
    )
    summary = _compute_summary(
        megapool_inflow_frontier=megapool_inflow_frontier,
        base_fee_ladder=base_fee_ladder,
        immediate_actionability=str(immediate_assessment["immediate_actionability"]),
        phantom_liquidity_trap_detected=bool(phantom_comparison["phantom_liquidity_trap_detected"]),
        legacy_stale_address_phantom_detected=bool(
            phantom_comparison["legacy_stale_address_phantom_detected"]
        ),
        deposit_pool_upgraded_from_legacy=bool(
            collateral_state["deposit_pool_upgraded_from_legacy"]
        ),
    )

    parameters_doc: dict[str, Any] = {
        "immediately_burnable_eth_wei": str(immediately_burnable_wei),
        "deposit_pool_balance_wei": str(dp_balance_wei),
        "reference_megapool_inflows_eth_wei": [str(sz) for sz in sorted_ref_inflows],
        "evaluated_size_sweep_eth_wei": [str(sz) for sz in sorted_all_sizes],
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
        "collateral_state": collateral_state,
        "provenance": {
            "capture_mode": capture_mode,
            "capture_requests_used": checked_requests,
            "capture_rpc_url_redacted": capture_rpc_url_redacted,
            "compute_backend": compute_backend,
            "rust_kernel_schema": RUST_DUAL_DEEP_2TX_SCHEMA,
            "rust_result_sha256": str(rust_result["result_sha256"]),
            "python_parity_verified": verify_python_parity,
            "collateral_source": collateral_source,
            "collateral_snapshot_schema": coll_snap_schema,
            "collateral_snapshot_report_sha256": coll_snap_sha,
            "collateral_snapshot_file_sha256": collateral_snapshot_file_sha256,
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
        "megapool_inflow_frontier": megapool_inflow_frontier,
        "immediate_burnable_assessment": immediate_assessment,
        "phantom_deposit_pool_comparison": phantom_comparison,
        "summary": summary,
        "telemetry": {
            "rust_eval_elapsed_us": elapsed_us,
            "evaluated_surges_count": len(rust_surges_wei),
            "evaluated_base_fees_count": len(sorted_all_fees),
            "evaluated_cells_count": len(rust_surges_wei) * len(sorted_all_fees),
        },
    }
    return seal_burnable_collateral_regime_report(body)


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


def _verify_provenance(prov: object) -> bool | None:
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
        or prov["collateral_source"] not in VALID_COLLATERAL_SOURCES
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

    has_sealed_snap = prov["collateral_snapshot_schema"] is not None
    if has_sealed_snap:
        if (
            prov["collateral_snapshot_schema"] != COLLATERAL_SNAPSHOT_SCHEMA
            or not _is_sha256(prov["collateral_snapshot_report_sha256"])
            or not _is_opt_sha256(prov["collateral_snapshot_file_sha256"])
        ):
            return None
    else:
        if prov["collateral_snapshot_report_sha256"] is not None:
            return None
        if not _is_opt_sha256(prov["collateral_snapshot_file_sha256"]):
            return None
        if (
            prov["collateral_source"] == COLLATERAL_SOURCE_EXPLICIT
            and prov["collateral_snapshot_file_sha256"] is not None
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

    return has_drill


def verify_burnable_collateral_regime_report(report: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-burnable-collateral-regime.v1`` reports."""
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
    _, _, effective_base_fee_wei, exchange_rate_wad, _ = blk_info

    coll_info = _verify_collateral_state_mapping(report["collateral_state"])
    if coll_info is None:
        return False
    imm_burn_wei, dp_bal_wei, _, _, dp_upgraded, _ = coll_info

    has_drill = _verify_provenance(report["provenance"])
    if has_drill is None:
        return False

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
        not _is_nonneg_dec_str(params["immediately_burnable_eth_wei"])
        or int(params["immediately_burnable_eth_wei"], 10) != imm_burn_wei
        or not _is_nonneg_dec_str(params["deposit_pool_balance_wei"])
        or int(params["deposit_pool_balance_wei"], 10) != dp_bal_wei
        or not isinstance(params["reference_megapool_inflows_eth_wei"], list)
        or not params["reference_megapool_inflows_eth_wei"]
        or not isinstance(params["evaluated_size_sweep_eth_wei"], list)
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

    bribe_bps = int(params["bribe_share_bps"])
    min_profit_wei = int(params["min_net_profit_wei"], 10)
    ek_tick_gas = int(params["ekubo_per_crossed_tick_gas"])
    ws_tick_gas = int(params["wsteth_per_crossed_tick_gas"])
    dynamic_tick_gas = ek_tick_gas > 0 or ws_tick_gas > 0
    if params["dynamic_tick_gas_enabled"] is not dynamic_tick_gas:
        return False

    ref_inflows_raw = params["reference_megapool_inflows_eth_wei"]
    if not all(_is_pos_dec_str(item) for item in ref_inflows_raw):
        return False
    ref_inflows = [int(item, 10) for item in ref_inflows_raw]
    if ref_inflows != sorted(set(ref_inflows)):
        return False
    ref_inflows_set = frozenset(ref_inflows)

    expected_size_sweep = sorted({*ref_inflows, imm_burn_wei, dp_bal_wei})
    size_sweep_raw = params["evaluated_size_sweep_eth_wei"]
    if not all(_is_nonneg_dec_str(item) for item in size_sweep_raw):
        return False
    if [int(item, 10) for item in size_sweep_raw] != expected_size_sweep:
        return False

    evaluated_surges = [sz for sz in expected_size_sweep if (sz * WAD) // exchange_rate_wad >= 1]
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
    max_eval_sz = evaluated_surges[-1]
    if (
        int(cap_diag["max_surge_deposit_eth_wei"], 10) != max_eval_sz
        or int(cap_diag["max_surge_burnable_reth_wei"], 10)
        != (max_eval_sz * WAD) // exchange_rate_wad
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

    inflow_frontier = report["megapool_inflow_frontier"]
    if not isinstance(inflow_frontier, list) or len(inflow_frontier) != len(expected_size_sweep):
        return False

    base_gas_by_strategy = {
        STRATEGY_EKUBO_DIRECT_ONLY: ek_0d_gas,
        STRATEGY_WSTETH_TWO_HOP_ONLY: ws_0d_gas,
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX: seq_2tx_gas,
    }
    for idx, (sz_row, exp_sz) in enumerate(
        zip(inflow_frontier, expected_size_sweep, strict=True), 1
    ):
        if not isinstance(sz_row, Mapping) or set(sz_row) != _SIZE_ROW_KEYS:
            return False
        exp_id = f"size_{idx:02d}"
        exp_max_burn = (exp_sz * WAD) // exchange_rate_wad
        if (
            type(sz_row["size_id"]) is not str
            or _SIZE_ID_RE.fullmatch(sz_row["size_id"]) is None
            or sz_row["size_id"] != exp_id
            or sz_row["size_eth_wei"] != str(exp_sz)
            or sz_row["max_burnable_reth_wei"] != str(exp_max_burn)
            or sz_row["is_immediate_burnable_size"] is not (exp_sz == imm_burn_wei)
            or sz_row["is_naive_deposit_pool_size"] is not (exp_sz == dp_bal_wei)
            or sz_row["is_reference_megapool_inflow"] is not (exp_sz in ref_inflows_set)
        ):
            return False

        frontier = sz_row["frontier"]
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

        recomputed_row = _build_size_row_from_frontier(
            size_id=exp_id,
            size_eth_wei=exp_sz,
            max_burnable_reth_wei=exp_max_burn,
            is_immediate_burnable_size=exp_sz == imm_burn_wei,
            is_naive_deposit_pool_size=exp_sz == dp_bal_wei,
            is_reference_megapool_inflow=exp_sz in ref_inflows_set,
            frontier=frontier,
        )
        if dict(sz_row) != recomputed_row:
            return False

    expected_assessment = _compute_immediate_burnable_assessment(
        megapool_inflow_frontier=inflow_frontier,
        effective_base_fee_wei=effective_base_fee_wei,
    )
    if (
        not isinstance(report["immediate_burnable_assessment"], Mapping)
        or set(report["immediate_burnable_assessment"]) != _IMMEDIATE_ASSESSMENT_KEYS
        or dict(report["immediate_burnable_assessment"]) != expected_assessment
    ):
        return False

    expected_phantom = _compute_phantom_deposit_pool_comparison(
        collateral_state=report["collateral_state"],
        megapool_inflow_frontier=inflow_frontier,
    )
    if (
        not isinstance(report["phantom_deposit_pool_comparison"], Mapping)
        or set(report["phantom_deposit_pool_comparison"]) != _PHANTOM_COMPARISON_KEYS
        or dict(report["phantom_deposit_pool_comparison"]) != expected_phantom
    ):
        return False

    expected_summary = _compute_summary(
        megapool_inflow_frontier=inflow_frontier,
        base_fee_ladder=bf_ladder,
        immediate_actionability=str(expected_assessment["immediate_actionability"]),
        phantom_liquidity_trap_detected=bool(expected_phantom["phantom_liquidity_trap_detected"]),
        legacy_stale_address_phantom_detected=bool(
            expected_phantom["legacy_stale_address_phantom_detected"]
        ),
        deposit_pool_upgraded_from_legacy=dp_upgraded,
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


def _fmt_opt_wei_eth(wei_str: str | None, *, decimals: int = 6) -> str:
    if wei_str is None:
        return "n/a"
    return f"{_fmt_wei_eth(wei_str, decimals=decimals)} ETH"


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


def render_burnable_collateral_regime_markdown(report: Mapping[str, Any]) -> str:
    """Render a deterministic zero-float Markdown summary after fail-closed verification."""
    if not verify_burnable_collateral_regime_report(report):
        raise ValueError("cannot render unverified or tampered burnable collateral regime report")

    blk = report["block_binding"]
    coll = report["collateral_state"]
    prov = report["provenance"]
    params = report["parameters"]
    gas = report["gas_model"]
    assess = report["immediate_burnable_assessment"]
    phantom = report["phantom_deposit_pool_comparison"]
    summary = report["summary"]
    tel = report["telemetry"]

    lines: list[str] = [
        "# Saturn-1 Burnable Collateral & Queue-Lock Regime Analysis",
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
        f"| Collateral Source | `{prov['collateral_source']}` |",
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
        "## Saturn-1 Collateral Conservation & Queue-Lock State",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| RocketStorage | `{coll['rocket_storage_address']}` |",
        (
            f"| Resolved RocketDepositPool | `{coll['resolved_deposit_pool_address']}` "
            f"(upgraded from legacy `{coll['deposit_pool_upgraded_from_legacy']}`) |"
        ),
        f"| Legacy RocketDepositPool | `{coll['legacy_deposit_pool_address']}` |",
        (
            f"| DepositPool getBalance() | `{_fmt_wei_eth(coll['deposit_pool_balance_wei'])} ETH` "
            f"(`{coll['deposit_pool_balance_wei']}` wei) |"
        ),
        (
            f"| DepositPool getNodeBalance() | "
            f"`{_fmt_opt_wei_eth(coll['deposit_pool_node_balance_wei'])}` |"
        ),
        (
            f"| DepositPool getExcessBalance() | "
            f"`{_fmt_wei_eth(coll['deposit_pool_excess_balance_wei'])} ETH` "
            f"(`{coll['deposit_pool_excess_balance_wei']}` wei) |"
        ),
        (
            f"| Queue-Locked DepositPool ETH | "
            f"`{_fmt_wei_eth(coll['queue_locked_deposit_pool_wei'])} ETH` "
            f"(`{coll['queue_locked_deposit_pool_wei']}` wei) |"
        ),
        (
            f"| RocketTokenRETH Direct ETH Balance | "
            f"`{_fmt_wei_eth(coll['reth_contract_eth_balance_wei'])} ETH` "
            f"(`{coll['reth_contract_eth_balance_wei']}` wei) |"
        ),
        (
            f"| RocketTokenRETH getTotalCollateral() (Immediately Burnable) | "
            f"`{_fmt_wei_eth(coll['reth_total_collateral_wei'])} ETH` "
            f"(`{coll['reth_total_collateral_wei']}` wei, 0-wei conservation "
            f"`{coll['conservation_verified']}`) |"
        ),
        (
            f"| Legacy DepositPool getExcessBalance() | "
            f"`{_fmt_opt_wei_eth(coll['legacy_deposit_pool_excess_balance_wei'])}` "
            f"(phantom `{_fmt_opt_wei_eth(coll['legacy_excess_phantom_wei'])}`) |"
        ),
        "",
        "## Immediate Burnable Assessment vs Phantom DepositPool Trap",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Immediate Actionability | **`{assess['immediate_actionability']}`** |",
        (
            f"| Immediately Burnable ETH | "
            f"`{_fmt_wei_eth(assess['immediately_burnable_eth_wei'])} ETH` "
            f"(`{assess['immediately_burnable_eth_wei']}` wei) |"
        ),
        f"| Immediate Max Burnable rETH | `{_fmt_wei_eth(assess['max_burnable_reth_wei'])} rETH` |",
        (
            f"| Immediate Winner @ Pinned Base Fee | `{assess['live_winner']}` "
            f"(`{_fmt_signed_wei_eth(assess['live_net_profit_wei'])} ETH`) |"
        ),
        (
            f"| Immediate Breakeven (Overall / Ekubo / wstETH / 2-tx) | "
            f"`{_fmt_wei_gwei(assess['breakeven_base_fee_wei'])}` / "
            f"`{_fmt_wei_gwei(assess['ekubo_breakeven_base_fee_wei'])}` / "
            f"`{_fmt_wei_gwei(assess['wsteth_breakeven_base_fee_wei'])}` / "
            f"`{_fmt_wei_gwei(assess['dual_2tx_breakeven_base_fee_wei'])} Gwei` |"
        ),
        (
            f"| Naive DepositPool Winner @ Balance | `{phantom['naive_deposit_pool_winner']}` "
            f"(`{_fmt_signed_wei_eth(phantom['naive_deposit_pool_net_profit_wei'])} ETH`) |"
        ),
        (
            f"| Phantom Liquidity Trap Detected | "
            f"**`{phantom['phantom_liquidity_trap_detected']}`** "
            f"(overstatement `{_fmt_wei_eth(phantom['phantom_profit_overstatement_wei'])} ETH`) |"
        ),
        (
            f"| Legacy Stale-Address Phantom Detected | "
            f"**`{phantom['legacy_stale_address_phantom_detected']}`** |"
        ),
        (
            f"| Smallest Profitable Megapool Inflow | "
            f"`{_fmt_opt_wei_eth(assess['smallest_profitable_megapool_inflow_wei'])}` |"
        ),
        (
            f"| Smallest Dual-2tx Winning Megapool Inflow | "
            f"`{_fmt_opt_wei_eth(assess['smallest_dual_2tx_winning_megapool_inflow_wei'])}` |"
        ),
        "",
        "## Direct Megapool Inflow & Collateral Size Frontier (Pinned Live Base Fee)",
        "",
        (
            "| Size (ETH) | Tag | Live Winner | Net (ETH) | Ekubo Net | wstETH Net | "
            "2-tx Net | 2-tx Gain | Ekubo Share | Eff Gas | Ticks (Ek/Ws) | "
            "Breakeven (Gwei) | 2-tx Crossover |"
        ),
        "| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | ---: | ---: |",
    ]

    for row in report["megapool_inflow_frontier"]:
        tags: list[str] = []
        if row["is_immediate_burnable_size"]:
            tags.append("BURNABLE")
        if row["is_naive_deposit_pool_size"]:
            tags.append("NAIVE_DP")
        if row["is_reference_megapool_inflow"]:
            tags.append("INFLOW")
        tag_str = "+".join(tags)
        ws_tick_str = (
            "n/a"
            if row["live_wsteth_ticks_crossed"] is None
            else str(row["live_wsteth_ticks_crossed"])
        )
        lines.append(
            f"| `{_fmt_wei_eth(row['size_eth_wei'])}` | `{tag_str}` | "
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
                f"- Frontier grid: `{summary['size_sweep_count']}` sizes x "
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
    "ACTIONABILITY_ZERO_BURNABLE_COLLATERAL",
    "BASE_FEE_SOURCE_EXPLICIT",
    "BASE_FEE_SOURCE_PINNED_HEADER",
    "CAPTURE_MODE_LIVE_MULTICALL3",
    "CAPTURE_MODE_OFFLINE",
    "COLLATERAL_SNAPSHOT_SCHEMA",
    "COLLATERAL_SOURCE_EXPLICIT",
    "COLLATERAL_SOURCE_LIVE_MULTICALL3",
    "COLLATERAL_SOURCE_SNAPSHOT_JSON",
    "COMPUTE_BACKEND_PYTHON_FALLBACK",
    "COMPUTE_BACKEND_RUST",
    "DEFAULT_BASE_FEES_GWEI_STR",
    "DEFAULT_BASE_FEES_WEI",
    "DEFAULT_REFERENCE_MEGAPOOL_INFLOWS_ETH_STR",
    "DEFAULT_REFERENCE_MEGAPOOL_INFLOWS_ETH_WEI",
    "DISCLAIMER",
    "GWEI",
    "LEGACY_ROCKET_DEPOSIT_POOL_ADDRESS",
    "MAX_JSON_BYTES",
    "MULTICALL3_ADDRESS",
    "REPORT_SCHEMA",
    "RETH_TOKEN_ADDRESS",
    "ROCKET_DEPOSIT_POOL_KEY_BYTES32",
    "ROCKET_DEPOSIT_POOL_KEY_HEX",
    "ROCKET_STORAGE_ADDRESS",
    "SEL_AGGREGATE3",
    "SEL_GET_ADDRESS",
    "SEL_GET_BALANCE",
    "SEL_GET_BLOCK_NUMBER",
    "SEL_GET_CHAIN_ID",
    "SEL_GET_ETH_BALANCE",
    "SEL_GET_EXCESS_BALANCE",
    "SEL_GET_EXCHANGE_RATE",
    "SEL_GET_LAST_BLOCK_HASH",
    "SEL_GET_NODE_BALANCE",
    "SEL_GET_TOTAL_COLLATERAL",
    "VALID_BASE_FEE_SOURCES",
    "VALID_CAPTURE_MODES",
    "VALID_COLLATERAL_SOURCES",
    "VALID_COMPUTE_BACKENDS",
    "VALID_IMMEDIATE_ACTIONABILITIES",
    "WAD",
    "ZERO_ADDRESS",
    "CollateralAbiDecodeError",
    "StrictJsonError",
    "analyze_burnable_collateral_regime",
    "build_collateral_state",
    "build_collateral_state_multicall3_calls",
    "classify_immediate_actionability",
    "compute_breakeven_base_fee_wei",
    "compute_dual_vs_single_crossover_base_fee_wei",
    "decode_address_word",
    "decode_aggregate3_return",
    "decode_collateral_state_multicall3_return",
    "decode_get_address_return",
    "decode_hash32_word",
    "decode_uint256_word",
    "encode_aggregate3_calldata",
    "encode_get_address_calldata",
    "encode_get_eth_balance_calldata",
    "render_burnable_collateral_regime_markdown",
    "seal_burnable_collateral_regime_report",
    "seal_collateral_snapshot",
    "strict_json_loads",
    "verify_burnable_collateral_regime_report",
    "verify_collateral_snapshot",
]
