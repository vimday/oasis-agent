"""End-to-end single-block read-only 2-tx dual-deep rETH burn shadow bundle orchestrator.

Chains same-block Ethereum Mainnet ``Multicall3`` pool snapshots (or sealed offline snapshots)
through the compiled single-FFI Rust ``select_single_vs_dual_deep_2tx_plan`` arbitrator,
bidirectional ``AntiSelfBidLedger`` pool-disjointness & strict-dominance admission accounting,
and unsigned, zero-key, zero-broadcast packed calldata construction matching unmodified
``OasisAtomicRethBurnExecutor`` byte-for-byte:

- ``tx1`` (``nonce_offset = 0``): ``executeAtomicBurnEkuboPacked(bytes32,uint256,uint256)`` —
  exact **100 B** packed calldata targeting Ekubo Core ``ETH/rETH`` (``0x964a1828...``).
- ``tx2`` (``nonce_offset = 1``):
  ``executeAtomicBurnWstethTwoHopPacked(bytes32,uint256,uint256,uint256,uint256)`` —
  exact **164 B** packed calldata targeting Ekubo Core ``ETH/wstETH`` (``0xb89fdd4f...``) +
  Uniswap v4 ``wstETH/rETH`` (``0xf24af07c...`` or ``0x5a28ed79...``), 100% disjoint pools.
- Combined 2-tx shadow bundle calldata: exact **264 B** (`100 B + 164 B`), with exact
  conservation ``tx1.bribe_wei + tx2.bribe_wei == policy_max_bribe_wei``.

Bribe allocation policy (standard atomic-bundle back-loading with per-tx on-chain solvency):
- Back-loads the full ``policy_max_bribe_wei`` onto ``tx2`` (``tx1.bribe_wei = 0``,
  ``tx2.bribe_wei = policy_max_bribe_wei``, policy ``"tx2_backloaded_full"``) whenever ``tx2``'s
  gross spread covers the full bribe so the builder is only paid if BOTH legs succeed.
- When ``policy_max_bribe_wei`` exceeds ``tx2``'s standalone gross spread (which would otherwise
  revert ``OasisAtomicRethBurnExecutor.InsufficientNetEthAfterBribe`` on ``tx2``), back-loads
  the maximum solvent bribe onto ``tx2`` and places only the exact remainder onto ``tx1``
  (policy ``"tx2_backloaded_solvent_split"``), preserving both on-chain per-tx solvency and
  exact ``tx1.bribe_wei + tx2.bribe_wei == policy_max_bribe_wei``.

Hard safety & authority invariants:
- 100% pure Python ``int`` accounting and verification (ZERO ``float``, ZERO ``assert``).
- Strict same-block binding: ``cl_probe`` and ``wsteth_pools`` MUST match on both
  ``block_number`` and ``block_hash`` (fail-closed ``ValueError`` on drift or mismatch).
- Zero private keys, zero signing, zero raw signed transaction hex, zero broadcast authority.
- Locks ``shadow_only: True``, ``unsigned_only: True``, ``raw_signed_tx_present: False``,
  ``broadcast_attempted: False``, ``execution_eligible: False``, ``release_permitted: False``,
  ``promotion_evaluated: False``, ``counts_toward_direct_5bps_gate: False``, and
  ``rpc_cost_usd_micros: 0``, sealed with canonical ``report_sha256``.
"""

import re
import time
from collections.abc import Callable, Mapping
from typing import Any, Final

from eth_abi.abi import decode as abi_decode
from eth_abi.exceptions import DecodingError

from oasis_agent.fastpath.bridge import FastpathBridge, FastpathUnavailableError
from oasis_agent.fastpath.burn_competition import MAINNET_CHAIN_ID
from oasis_agent.fastpath.cl_multitick_router import UINT256_MAX
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_ETH_RETH_FEE_U64,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_RETH_VENUE,
)
from oasis_agent.fastpath.pbs_bundle import (
    ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
    ATOMIC_EKUBO_PACKED_MAX_SKIP_AHEAD,
    ATOMIC_EKUBO_PACKED_MAX_UINT64,
    ATOMIC_EKUBO_PACKED_MAX_UINT96,
    ATOMIC_EKUBO_PACKED_SELECTOR,
    ATOMIC_EKUBO_PACKED_SIGNATURE,
    ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
    ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_SKIP_AHEAD,
    ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64,
    ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT96,
    ATOMIC_WSTETH_TWO_HOP_PACKED_SELECTOR,
    ATOMIC_WSTETH_TWO_HOP_PACKED_SIGNATURE,
    ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MAX_SQRT_PRICE_X96,
    ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MIN_SQRT_PRICE_X96,
    DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG,
    AtomicEkuboBurnPackedIntent,
    AtomicWstethTwoHopBurnPackedIntent,
    build_unsigned_sequential_2tx_pbs_bundle_spec,
    encode_atomic_ekubo_burn_packed_calldata,
    encode_atomic_wsteth_two_hop_packed_calldata,
    pack_atomic_ekubo_burn_words,
    pack_atomic_wsteth_two_hop_words,
    verify_unsigned_sequential_2tx_pbs_bundle_spec,
)
from oasis_agent.fastpath.reth_burn_arbiter import (
    AntiSelfBidLedger,
    RethBurnRouteCandidate,
    arbitrate_reth_burn_routes,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    BPS_SCALE,
    DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS,
    DEFAULT_BRIBE_SHARE_BPS,
    DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
    DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    DEFAULT_MIN_NET_PROFIT_WEI,
    DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI,
    DEFAULT_SPLIT_GRID_STEPS,
    DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
    DUAL_DEEP_2TX_PLAN_SCHEMA,
    EXTERNAL_SINGLE_TX_INCUMBENT,
    MAX_MIN_DUAL_LEG_RETH_WEI,
    MAX_PER_CROSSED_TICK_GAS,
    MAX_SPLIT_GRID_STEPS,
    MIN_SPLIT_GRID_STEPS,
    MIN_TX_GAS,
    OSAKA_WHALE_DRILL_SCHEMA,
    RUST_DUAL_DEEP_2TX_SCHEMA,
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
    STRATEGY_EKUBO_DIRECT_ONLY,
    STRATEGY_WSTETH_TWO_HOP_ONLY,
    WAD,
    WINNER_NONE_PROFITABLE,
    WSTETH_POOLS_SNAPSHOT_SCHEMA,
    RustDualDeep2TxBridge,
    analyze_dual_deep_whale_splits,
    parse_osaka_whale_drill,
    parse_wsteth_pools_snapshot,
    select_single_vs_dual_deep_2tx_plan,
)
from oasis_agent.fastpath.reth_split_backtest import (
    PROBE_SCHEMA as CL_PROBE_SCHEMA,
)
from oasis_agent.fastpath.reth_split_backtest import (
    parse_probe_orderbook,
)
from oasis_agent.fastpath.reth_wsteth_hop import WSTETH_TOKEN, ZERO_ADDRESS
from oasis_agent.fastpath.reth_wsteth_quoter import (
    CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS,
    EKUBO_ETH_WSTETH_POOL_ID,
    UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
    UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
    UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
    UNIV4_WSTETH_RETH_PRIMARY_VENUE,
    UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
    UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
    UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
    UNIV4_WSTETH_RETH_SECONDARY_VENUE,
)
from oasis_agent.models.common import canonical_json, normalize_address, sha256_hex

SHADOW_BUNDLE_SCHEMA: Final[str] = "oasis.reth-dual-deep-2tx-shadow-bundle.v1"

DEFAULT_SHADOW_EXECUTOR_ADDRESS: Final[str] = "0x000000000000000000000000000000000000beef"
DEFAULT_SURGE_DEPOSIT_ETH_WEI: Final[int] = 72 * WAD
DEFAULT_DEADLINE_OFFSET_S: Final[int] = 24
MIN_DEADLINE_OFFSET_S: Final[int] = 1
MAX_DEADLINE_OFFSET_S: Final[int] = 300
DEFAULT_SLIPPAGE_BPS: Final[int] = 0
MIN_SLIPPAGE_BPS: Final[int] = 0
MAX_SLIPPAGE_BPS: Final[int] = 500

# Canonical Ekubo Direct ETH/rETH pool config (0.05% fee, tick_spacing = 1000, zero extension).
EKUBO_ETH_RETH_TICK_SPACING: Final[int] = 1_000
EKUBO_ETH_RETH_POOL_CONFIG_INT: Final[int] = (
    (EKUBO_ETH_RETH_FEE_U64 << 32) | 0x80000000 | EKUBO_ETH_RETH_TICK_SPACING
)
EKUBO_ETH_RETH_POOL_CONFIG: Final[str] = f"0x{EKUBO_ETH_RETH_POOL_CONFIG_INT:064x}"

# Canonical packed Ekubo sqrtRatioLimit & UniV4 sqrtPriceLimitX96 matching Wave 40-52 Osaka drills.
DEFAULT_EKUBO_SQRT_RATIO_LIMIT: Final[int] = 4_611_797_787_733_700_135
DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96: Final[int] = 4_295_128_740

DUAL_2TX_TOTAL_CALLDATA_BYTES: Final[int] = (
    ATOMIC_EKUBO_PACKED_CALLDATA_BYTES + ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES
)
EKUBO_PACKED_SELECTOR_HEX: Final[str] = "0x" + ATOMIC_EKUBO_PACKED_SELECTOR.hex()
WSTETH_PACKED_SELECTOR_HEX: Final[str] = "0x" + ATOMIC_WSTETH_TWO_HOP_PACKED_SELECTOR.hex()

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

BRIBE_POLICY_TX2_FULL: Final[str] = "tx2_backloaded_full"
BRIBE_POLICY_TX2_SOLVENT_SPLIT: Final[str] = "tx2_backloaded_solvent_split"
BRIBE_POLICY_SINGLE_TX: Final[str] = "single_tx_full"
BRIBE_POLICY_NONE: Final[str] = "none"
VALID_BRIBE_POLICIES: Final[frozenset[str]] = frozenset(
    {
        BRIBE_POLICY_TX2_FULL,
        BRIBE_POLICY_TX2_SOLVENT_SPLIT,
        BRIBE_POLICY_SINGLE_TX,
        BRIBE_POLICY_NONE,
    }
)
BRIBE_CONCENTRATION_MODE_FINAL_TX: Final[str] = "concentrate_on_final_tx"

TIMESTAMP_SOURCE_PINNED_HEADER: Final[str] = "pinned_block_header"
TIMESTAMP_SOURCE_EXPLICIT: Final[str] = "explicit_override"
TIMESTAMP_SOURCE_SYNTHETIC_BLOCK: Final[str] = "synthetic_block_derived"
VALID_TIMESTAMP_SOURCES: Final[frozenset[str]] = frozenset(
    {
        TIMESTAMP_SOURCE_PINNED_HEADER,
        TIMESTAMP_SOURCE_EXPLICIT,
        TIMESTAMP_SOURCE_SYNTHETIC_BLOCK,
    }
)

BASE_FEE_SOURCE_PINNED_HEADER: Final[str] = "pinned_block_header"
BASE_FEE_SOURCE_EXPLICIT: Final[str] = "explicit_override"
VALID_BASE_FEE_SOURCES: Final[frozenset[str]] = frozenset(
    {BASE_FEE_SOURCE_PINNED_HEADER, BASE_FEE_SOURCE_EXPLICIT}
)

# Deterministic beacon-genesis anchor for fixtures omitting header timestamp (zero wall clock).
_SYNTHETIC_GENESIS_TIMESTAMP_S: Final[int] = 1_606_824_023
_SYNTHETIC_SLOT_SECONDS: Final[int] = 12
_UINT64_MAX: Final[int] = (1 << 64) - 1
_UINT96_MASK: Final[int] = (1 << 96) - 1
_UINT64_MASK: Final[int] = (1 << 64) - 1
_UINT160_MASK: Final[int] = (1 << 160) - 1
_UINT24_MASK: Final[int] = (1 << 24) - 1
_UINT31_MASK: Final[int] = (1 << 31) - 1
_ZERO_HASH32: Final[str] = "0x" + "0" * 64
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_HEX_BYTES_RE: Final[re.Pattern[str]] = re.compile(r"^0x(?:[0-9a-f]{2})+$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")

# Canonical Leg 2 UniV4 wstETH/rETH venue metadata: venue -> (pool_id, lp_fee, tick_spacing).
_UNIV4_LEG2_BY_VENUE: Final[dict[str, tuple[str, int, int]]] = {
    UNIV4_WSTETH_RETH_PRIMARY_VENUE: (
        UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
        UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
        UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
    ),
    UNIV4_WSTETH_RETH_SECONDARY_VENUE: (
        UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
        UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
        UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
    ),
}

_AUTHORITY_FLAG_KEYS: Final[tuple[str, ...]] = (
    "execution_eligible",
    "release_permitted",
    "promotion_evaluated",
    "counts_toward_direct_5bps_gate",
)

DISCLAIMER: Final[str] = (
    "Read-only single-block 2-tx disjoint dual-deep rETH burn shadow bundle: chains same-block "
    "CL tick-bitmap and wstETH two-hop pool snapshots through compiled Rust "
    "select_single_vs_dual_deep_2tx_plan, AntiSelfBidLedger pool-disjointness and dominance "
    "accounting, and unsigned 100B + 164B packed calldata construction for unmodified "
    "OasisAtomicRethBurnExecutor. Contains ZERO private keys, ZERO signatures, ZERO raw signed "
    "transactions, and ZERO broadcast, capital, deployment, or release authority."
)

_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "disclaimer",
        "shadow_only",
        "unsigned_only",
        "raw_signed_tx_present",
        "broadcast_attempted",
        "rpc_cost_usd_micros",
        *_AUTHORITY_FLAG_KEYS,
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
_BLOCK_BINDING_KEYS: Final[frozenset[str]] = frozenset(
    {
        "chain_id",
        "block_number",
        "block_hash",
        "same_block_verified",
        "block_timestamp",
        "reference_timestamp",
        "timestamp_source",
        "deadline_offset_s",
        "deadline",
        "pinned_base_fee_wei",
        "effective_base_fee_wei",
        "base_fee_source",
        "exchange_rate_wad",
        "exchange_rate_overridden",
    }
)
_PROVENANCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "capture_mode",
        "capture_requests_used",
        "capture_rpc_url_redacted",
        "cl_probe_schema",
        "cl_probe_report_sha256",
        "cl_probe_file_sha256",
        "wsteth_pools_schema",
        "wsteth_pools_report_sha256",
        "wsteth_pools_file_sha256",
        "osaka_whale_drill_schema",
        "osaka_whale_drill_report_sha256",
        "osaka_whale_drill_file_sha256",
        "compute_backend",
        "rust_kernel_used",
        "python_parity_verified",
        "rust_result_sha256",
        "plan_sha256",
    }
)
_PARAMETERS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "surge_deposit_eth_wei",
        "base_fee_wei",
        "executor_address",
        "executor_shadow_placeholder",
        "deadline_offset_s",
        "slippage_bps",
        "bribe_share_bps",
        "split_grid_steps",
        "min_net_profit_wei",
        "ekubo_0d_gas",
        "wsteth_two_hop_0d_gas",
        "sequential_2tx_gas",
        "single_tx_best_net_profit_wei",
        "single_tx_incumbent_route",
    }
)
_PARAMETERS_KEYS_DYNAMIC_TICK_GAS: Final[frozenset[str]] = frozenset(
    {
        *_PARAMETERS_KEYS,
        "ekubo_per_crossed_tick_gas",
        "wsteth_per_crossed_tick_gas",
    }
)
_PARAMETERS_KEYS_MIN_DUAL_LEG: Final[frozenset[str]] = frozenset(
    {
        *_PARAMETERS_KEYS,
        "min_dual_leg_reth_wei",
    }
)
_PARAMETERS_KEYS_DYNAMIC_TICK_GAS_AND_MIN_DUAL_LEG: Final[frozenset[str]] = frozenset(
    {
        *_PARAMETERS_KEYS_DYNAMIC_TICK_GAS,
        "min_dual_leg_reth_wei",
    }
)
_VALID_PARAMETERS_KEY_SETS: Final[tuple[frozenset[str], ...]] = (
    _PARAMETERS_KEYS,
    _PARAMETERS_KEYS_DYNAMIC_TICK_GAS,
    _PARAMETERS_KEYS_MIN_DUAL_LEG,
    _PARAMETERS_KEYS_DYNAMIC_TICK_GAS_AND_MIN_DUAL_LEG,
)
_LEDGER_KEYS: Final[frozenset[str]] = frozenset(
    {
        "disjoint_pools_verified",
        "tx1_pools",
        "tx2_pools",
        "pool_intersection_count",
        "pool_intersection",
        "anti_self_bid_passed",
        "self_bid_collisions_admitted",
        "disjoint_leg_admission",
        "incumbent_dominance_check",
        *_AUTHORITY_FLAG_KEYS,
    }
)
_DISJOINT_ADMISSION_KEYS: Final[frozenset[str]] = frozenset(
    {
        "applicable",
        "tx1_admitted",
        "tx1_action",
        "tx1_reason",
        "tx2_admitted",
        "tx2_action",
        "tx2_reason",
        "both_legs_admitted",
        "conflicting_pool_ids",
        "ledger_summary",
    }
)
_DOMINANCE_CHECK_KEYS: Final[frozenset[str]] = frozenset(
    {
        "collateral_epoch_id",
        "incumbent_route",
        "incumbent_net_profit_wei",
        "incumbent_admitted",
        "incumbent_action",
        "challenger_route",
        "challenger_net_profit_wei",
        "challenger_admitted",
        "challenger_action",
        "challenger_reason",
        "active_winner_route",
        "locked_submitted",
        "ledger_summary",
    }
)
_SHADOW_BUNDLE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "selected_plan",
        "tx_count",
        "skip_reason",
        "executor_address",
        "executor_shadow_placeholder",
        "deadline",
        "slippage_bps",
        "bribe_allocation_policy",
        "policy_max_bribe_wei",
        "total_bribe_wei",
        "total_reth_amount_wei",
        "total_quoted_eth_in_wei",
        "total_max_eth_in_wei",
        "total_eth_redeemed_wei",
        "total_estimated_gas",
        "total_calldata_bytes",
        "bundle_calldata_sha256",
        "transactions",
        "unsigned_only",
        "raw_signed_tx_present",
        "broadcast_attempted",
        "shadow_only",
        *_AUTHORITY_FLAG_KEYS,
    }
)
_SHADOW_BUNDLE_KEYS_WITH_PBS_SPEC: Final[frozenset[str]] = _SHADOW_BUNDLE_KEYS | frozenset(
    {"pbs_bundle_spec"}
)
_SHADOW_BUNDLE_KEYS_WITH_BRIBE_CONC: Final[frozenset[str]] = _SHADOW_BUNDLE_KEYS | frozenset(
    {"bribe_concentration_policy"}
)
_SHADOW_BUNDLE_KEYS_WITH_PBS_AND_BRIBE_CONC: Final[frozenset[str]] = (
    _SHADOW_BUNDLE_KEYS_WITH_PBS_SPEC | _SHADOW_BUNDLE_KEYS_WITH_BRIBE_CONC
)
_VALID_DUAL_SHADOW_BUNDLE_KEY_SETS: Final[tuple[frozenset[str], ...]] = (
    _SHADOW_BUNDLE_KEYS,
    _SHADOW_BUNDLE_KEYS_WITH_PBS_SPEC,
    _SHADOW_BUNDLE_KEYS_WITH_BRIBE_CONC,
    _SHADOW_BUNDLE_KEYS_WITH_PBS_AND_BRIBE_CONC,
)
_BRIBE_CONCENTRATION_POLICY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "mode",
        "combined_bribe_wei",
        "tx1_bribe_wei",
        "tx2_bribe_wei",
        "tx2_max_bribe_headroom_wei",
        "fully_concentrated_on_final_tx",
        "final_tx_bribe_share_bps",
    }
)
_EKUBO_TX_KEYS: Final[frozenset[str]] = frozenset(
    {
        "tx_index",
        "nonce_offset",
        "route",
        "entrypoint",
        "function_signature",
        "selector_hex",
        "to",
        "value_wei",
        "pool_ids",
        "ekubo_pool_config",
        "reth_amount_wei",
        "quoted_eth_in_wei",
        "max_eth_in_wei",
        "eth_redeemed_wei",
        "expected_gross_profit_wei",
        "bribe_wei",
        "min_net_eth_after_bribe_wei",
        "deadline",
        "estimated_gas",
        "sqrt_ratio_limit",
        "skip_ahead",
        "packed_words",
        "calldata_hex",
        "calldata_bytes",
        "calldata_sha256",
        "unsigned_only",
        "raw_signed_tx_present",
    }
)
_WSTETH_TX_KEYS: Final[frozenset[str]] = frozenset(
    {
        "tx_index",
        "nonce_offset",
        "route",
        "entrypoint",
        "function_signature",
        "selector_hex",
        "to",
        "value_wei",
        "pool_ids",
        "ekubo_pool_config",
        "intermediate_token",
        "univ4_leg2_venue",
        "univ4_leg2_pool_id",
        "univ4_fee",
        "univ4_tick_spacing",
        "univ4_hooks",
        "reth_amount_wei",
        "quoted_eth_in_wei",
        "max_eth_in_wei",
        "wsteth_intermediate_wei",
        "eth_redeemed_wei",
        "expected_gross_profit_wei",
        "bribe_wei",
        "min_net_eth_after_bribe_wei",
        "deadline",
        "estimated_gas",
        "ekubo_sqrt_ratio_limit",
        "univ4_sqrt_price_limit_x96",
        "ekubo_skip_ahead",
        "packed_words",
        "calldata_hex",
        "calldata_bytes",
        "calldata_sha256",
        "unsigned_only",
        "raw_signed_tx_present",
    }
)
_TELEMETRY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "rust_plan_us",
        "calldata_encode_us",
        "ledger_admit_us",
        "total_compute_us",
    }
)


# ---------------------------------------------------------------------------
# Strict pure-integer validation & formatting helpers
# ---------------------------------------------------------------------------


def _authority_flags() -> dict[str, bool]:
    return dict.fromkeys(_AUTHORITY_FLAG_KEYS, False)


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
        for key, value in obj.items():
            if key in _AUTHORITY_FLAG_KEYS and value is not False:
                return True
            if key in ("raw_signed_tx_present", "broadcast_attempted") and value is not False:
                return True
            if key in ("shadow_only", "unsigned_only") and value is not True:
                return True
            if _has_unlocked_nested_authority(value):
                return True
    elif isinstance(obj, list | tuple):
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
        raise TypeError(f"{name} must be a strict bool, got {type(value).__name__}")
    return value


def _require_sha256(value: object, name: str) -> str:
    if type(value) is not str or _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a lowercase 64-hex SHA-256 digest")
    return value


def _require_hash32(value: object, name: str) -> str:
    if type(value) is not str or _HASH32_RE.fullmatch(value) is None or value == _ZERO_HASH32:
        raise ValueError(f"{name} must be a non-zero lowercase 0x-prefixed 32-byte hex hash")
    return value


def _parse_nonneg_decimal_or_int(value: object, name: str) -> int:
    if type(value) is int:
        if value < 0:
            raise ValueError(f"{name} must be non-negative")
        return value
    if type(value) is str and _NONNEG_DEC_RE.fullmatch(value) is not None:
        return int(value, 10)
    raise ValueError(f"{name} must be a non-negative int or canonical decimal string")


def _ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return -((-numerator) // denominator)


def _apply_slippage_max_eth_in_wei(quoted_eth_in_wei: int, slippage_bps: int) -> int:
    return _ceil_div(quoted_eth_in_wei * (BPS_SCALE + slippage_bps), BPS_SCALE)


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


def _is_valid_effective_tx_gas(
    actual_gas: object,
    *,
    base_gas: int,
    per_crossed_tick_gas: int,
) -> bool:
    if type(actual_gas) is not int or actual_gas < 1:
        return False
    if per_crossed_tick_gas == 0:
        return actual_gas == base_gas
    if actual_gas < base_gas:
        return False
    return (actual_gas - base_gas) % per_crossed_tick_gas == 0


def _validate_executor_address(executor_address: str | None) -> tuple[str, bool]:
    if executor_address is None:
        return DEFAULT_SHADOW_EXECUTOR_ADDRESS, True
    if type(executor_address) is not str or not executor_address:
        raise ValueError("executor_address must be a non-empty 20-byte 0x hex address")
    normalized = normalize_address(executor_address)
    if normalized == ZERO_ADDRESS:
        raise ValueError("executor_address must not be the zero address")
    return normalized, normalized == DEFAULT_SHADOW_EXECUTOR_ADDRESS


# ---------------------------------------------------------------------------
# Internal bridges: single-FFI capturing proxy + explicit opt-in Python fallback
# ---------------------------------------------------------------------------


class _CapturingRustBridge:
    """Transparent single-FFI proxy capturing the exact verified evaluation payload."""

    def __init__(self, inner: RustDualDeep2TxBridge) -> None:
        self._inner = inner
        self.last_result: dict[str, Any] | None = None

    def evaluate_reth_dual_deep_2tx(self, request: Mapping[str, Any]) -> dict[str, Any]:
        result = self._inner.evaluate_reth_dual_deep_2tx(request)
        self.last_result = result
        return result


class _PythonFallbackDualDeep2TxBridge:
    """Pure-Python fallback implementing ``RustDualDeep2TxBridge`` when explicitly requested."""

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
        ek_tick_gas = _strict_int(
            request.get("ekubo_per_crossed_tick_gas", 0),
            "request.ekubo_per_crossed_tick_gas",
            low=0,
            high=MAX_PER_CROSSED_TICK_GAS,
        )
        ws_tick_gas = _strict_int(
            request.get("wsteth_per_crossed_tick_gas", 0),
            "request.wsteth_per_crossed_tick_gas",
            low=0,
            high=MAX_PER_CROSSED_TICK_GAS,
        )
        raw_min_leg = request.get("min_dual_leg_reth_wei", "0")
        if type(raw_min_leg) is int:
            min_dual_leg = _strict_int(
                raw_min_leg,
                "request.min_dual_leg_reth_wei",
                low=0,
                high=MAX_MIN_DUAL_LEG_RETH_WEI,
            )
        elif type(raw_min_leg) is str and _NONNEG_DEC_RE.fullmatch(raw_min_leg) is not None:
            min_dual_leg = _strict_int(
                int(raw_min_leg, 10),
                "request.min_dual_leg_reth_wei",
                low=0,
                high=MAX_MIN_DUAL_LEG_RETH_WEI,
            )
        else:
            raise ValueError(
                f"request.min_dual_leg_reth_wei must be int or canonical decimal string, "
                f"got {raw_min_leg!r}"
            )
        dynamic_tick_gas = ek_tick_gas > 0 or ws_tick_gas > 0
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
        params_body: dict[str, Any] = {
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
            params_body["ekubo_per_crossed_tick_gas"] = ek_tick_gas
            params_body["wsteth_per_crossed_tick_gas"] = ws_tick_gas
        if min_dual_leg > 0:
            params_body["min_dual_leg_reth_wei"] = str(min_dual_leg)
        body: dict[str, Any] = {
            "schema": RUST_DUAL_DEEP_2TX_SCHEMA,
            "shadow_only": True,
            **_authority_flags(),
            "parameters": params_body,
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
) -> tuple[RustDualDeep2TxBridge, str, bool]:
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
        return bridge, COMPUTE_BACKEND_RUST, True

    if allow_python_fallback:
        fallback = _PythonFallbackDualDeep2TxBridge(
            cl_probe=cl_probe,
            wsteth_pools=wsteth_pools,
            osaka_whale_drill=osaka_whale_drill,
            verify_input_sha256=verify_input_sha256,
        )
        return fallback, COMPUTE_BACKEND_PYTHON_FALLBACK, False

    compiled = FastpathBridge()
    if getattr(compiled, "_eval_reth_dual_deep_2tx_fn", None) is None:
        raise FastpathUnavailableError(
            f"native library {compiled.lib_path} lacks "
            "oasis_evaluate_reth_dual_deep_2tx_json export"
        )
    return compiled, COMPUTE_BACKEND_RUST, True


# ---------------------------------------------------------------------------
# Pure-integer packed calldata decoders (for audit & tamper verification)
# ---------------------------------------------------------------------------


def decode_atomic_ekubo_packed_calldata(calldata_hex: str) -> dict[str, Any]:
    """Decode 100 B ``executeAtomicBurnEkuboPacked(bytes32,uint256,uint256)`` calldata strictly."""
    if type(calldata_hex) is not str or _HEX_BYTES_RE.fullmatch(calldata_hex) is None:
        raise ValueError("calldata_hex must be lowercase 0x even-length hex")
    raw = bytes.fromhex(calldata_hex[2:])
    if len(raw) != ATOMIC_EKUBO_PACKED_CALLDATA_BYTES:
        raise ValueError(
            f"expected {ATOMIC_EKUBO_PACKED_CALLDATA_BYTES} bytes, got {len(raw)} bytes"
        )
    if raw[:4] != ATOMIC_EKUBO_PACKED_SELECTOR:
        raise ValueError(
            f"selector mismatch: expected {EKUBO_PACKED_SELECTOR_HEX}, got 0x{raw[:4].hex()}"
        )
    try:
        pool_cfg_bytes, word0, word1 = abi_decode(["bytes32", "uint256", "uint256"], raw[4:])
    except DecodingError, ValueError, OverflowError:
        raise ValueError("failed to ABI-decode 100B packed Ekubo calldata") from None
    if (word1 >> 255) != 0:
        raise ValueError("word1 reserved bit [255] must be zero")
    return {
        "selector_hex": "0x" + raw[:4].hex(),
        "pool_config": "0x" + bytes(pool_cfg_bytes).hex(),
        "word0": int(word0),
        "word1": int(word1),
        "abs_swap_amount_wei": int(word0) & _UINT96_MASK,
        "sqrt_ratio_limit": (int(word0) >> 96) & _UINT96_MASK,
        "bribe_wei": (int(word0) >> 192) & _UINT64_MASK,
        "min_reth_out_wei": int(word1) & _UINT96_MASK,
        "deadline": (int(word1) >> 96) & _UINT64_MASK,
        "min_net_eth_after_bribe_wei": (int(word1) >> 160) & _UINT64_MASK,
        "skip_ahead": (int(word1) >> 224) & _UINT31_MASK,
    }


def decode_atomic_wsteth_two_hop_packed_calldata(calldata_hex: str) -> dict[str, Any]:
    """Decode 164 B ``executeAtomicBurnWstethTwoHopPacked(...)`` calldata strictly."""
    if type(calldata_hex) is not str or _HEX_BYTES_RE.fullmatch(calldata_hex) is None:
        raise ValueError("calldata_hex must be lowercase 0x even-length hex")
    raw = bytes.fromhex(calldata_hex[2:])
    if len(raw) != ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES:
        raise ValueError(
            f"expected {ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES} bytes, got {len(raw)} bytes"
        )
    if raw[:4] != ATOMIC_WSTETH_TWO_HOP_PACKED_SELECTOR:
        raise ValueError(
            f"selector mismatch: expected {WSTETH_PACKED_SELECTOR_HEX}, got 0x{raw[:4].hex()}"
        )
    try:
        pool_cfg_bytes, word0, word1, word2, word3 = abi_decode(
            ["bytes32", "uint256", "uint256", "uint256", "uint256"],
            raw[4:],
        )
    except DecodingError, ValueError, OverflowError:
        raise ValueError("failed to ABI-decode 164B packed wstETH two-hop calldata") from None
    if (word0 >> 239) != 0:
        raise ValueError("word0 reserved bits [239..255] must be zero")
    if (word3 >> 224) != 0:
        raise ValueError("word3 reserved bits [224..255] must be zero")
    interm_int = int(word0) & _UINT160_MASK
    return {
        "selector_hex": "0x" + raw[:4].hex(),
        "ekubo_pool_config": "0x" + bytes(pool_cfg_bytes).hex(),
        "word0": int(word0),
        "word1": int(word1),
        "word2": int(word2),
        "word3": int(word3),
        "intermediate_token": f"0x{interm_int:040x}",
        "univ4_fee": (int(word0) >> 160) & _UINT24_MASK,
        "univ4_tick_spacing": (int(word0) >> 184) & _UINT24_MASK,
        "ekubo_skip_ahead": (int(word0) >> 208) & _UINT31_MASK,
        "reth_out_wei": int(word1) & _UINT96_MASK,
        "ekubo_sqrt_ratio_limit": (int(word1) >> 96) & _UINT96_MASK,
        "bribe_wei": (int(word1) >> 192) & _UINT64_MASK,
        "max_eth_owed_wei": int(word2) & _UINT96_MASK,
        "min_reth_out_wei": (int(word2) >> 96) & _UINT96_MASK,
        "deadline": (int(word2) >> 192) & _UINT64_MASK,
        "univ4_sqrt_price_limit_x96": int(word3) & _UINT160_MASK,
        "min_net_eth_after_bribe_wei": (int(word3) >> 160) & _UINT64_MASK,
    }


# ---------------------------------------------------------------------------
# Block binding, bribe allocation, calldata encoding & AntiSelfBidLedger trace
# ---------------------------------------------------------------------------


def _extract_and_bind_same_block(
    *,
    cl_probe: Mapping[str, Any],
    wsteth_pools: Mapping[str, Any],
    verify_input_sha256: bool,
    base_fee_wei_override: int | None,
    exchange_rate_wad_override: int | None,
    deadline_offset_s: int,
    reference_timestamp_override: int | None,
) -> tuple[dict[str, Any], str, str, str]:
    """Strictly verify both snapshots and enforce identical ``block_number`` & ``block_hash``."""
    book = parse_probe_orderbook(cl_probe, verify_report_sha256=verify_input_sha256)
    wsteth_oracle = parse_wsteth_pools_snapshot(
        wsteth_pools, verify_report_sha256=verify_input_sha256
    )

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
    if ws_prov is not None:
        if not isinstance(ws_prov, Mapping):
            raise TypeError("wsteth_pools.provenance must be a mapping when present")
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
            ws_timestamp = _strict_int(
                raw_ws_ts,
                "wsteth_pools.provenance.block_timestamp",
                low=1,
                high=_UINT64_MAX - MAX_DEADLINE_OFFSET_S,
            )
        raw_ws_bf = ws_prov.get("base_fee_per_gas_wei")
        if raw_ws_bf is not None:
            ws_base_fee = _parse_nonneg_decimal_or_int(
                raw_ws_bf, "wsteth_pools.provenance.base_fee_per_gas_wei"
            )

    cl_block_raw = cl_probe.get("block")
    cl_timestamp: int | None = None
    if isinstance(cl_block_raw, Mapping) and cl_block_raw.get("timestamp") is not None:
        cl_timestamp = _strict_int(
            cl_block_raw["timestamp"],
            "cl_probe.block.timestamp",
            low=1,
            high=_UINT64_MAX - MAX_DEADLINE_OFFSET_S,
        )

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
            base_fee_wei_override, "base_fee_wei", low=0, high=UINT256_MAX
        )
        base_fee_source = BASE_FEE_SOURCE_EXPLICIT
    elif pinned_base_fee is not None:
        effective_base_fee = pinned_base_fee
        base_fee_source = BASE_FEE_SOURCE_PINNED_HEADER
    else:
        raise ValueError(
            "base_fee_wei omitted and neither cl_probe nor wsteth_pools specifies a block base fee"
        )

    if reference_timestamp_override is not None:
        reference_timestamp = _strict_int(
            reference_timestamp_override,
            "reference_timestamp",
            low=1,
            high=_UINT64_MAX - MAX_DEADLINE_OFFSET_S,
        )
        timestamp_source = TIMESTAMP_SOURCE_EXPLICIT
    elif block_timestamp is not None:
        reference_timestamp = block_timestamp
        timestamp_source = TIMESTAMP_SOURCE_PINNED_HEADER
    else:
        reference_timestamp = (
            _SYNTHETIC_GENESIS_TIMESTAMP_S + book.block_number * _SYNTHETIC_SLOT_SECONDS
        )
        timestamp_source = TIMESTAMP_SOURCE_SYNTHETIC_BLOCK

    deadline = reference_timestamp + deadline_offset_s
    if deadline > _UINT64_MAX:
        raise ValueError("computed deadline exceeds uint64 max")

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

    # Determine default fallback UniV4 Leg 2 venue from verified wstETH snapshot pools.
    default_v4_venue = UNIV4_WSTETH_RETH_PRIMARY_VENUE
    for v4_pool in wsteth_oracle._v4_pools:
        venue = v4_pool.get("venue")
        if v4_pool.get("usable") is True and type(venue) is str and venue in _UNIV4_LEG2_BY_VENUE:
            default_v4_venue = venue
            break

    block_binding: dict[str, Any] = {
        "chain_id": MAINNET_CHAIN_ID,
        "block_number": book.block_number,
        "block_hash": book.block_hash,
        "same_block_verified": True,
        "block_timestamp": block_timestamp,
        "reference_timestamp": reference_timestamp,
        "timestamp_source": timestamp_source,
        "deadline_offset_s": deadline_offset_s,
        "deadline": deadline,
        "pinned_base_fee_wei": pinned_base_fee,
        "effective_base_fee_wei": effective_base_fee,
        "base_fee_source": base_fee_source,
        "exchange_rate_wad": effective_rate,
        "exchange_rate_overridden": exchange_rate_wad_override is not None,
    }
    return block_binding, book.report_sha256, wsteth_oracle.source_sha256, default_v4_venue


def _resolve_leg2_pool_spec(
    raw_venue: object,
    fallback_venue: str,
) -> tuple[str, str, int, int]:
    venue = raw_venue if type(raw_venue) is str and raw_venue in _UNIV4_LEG2_BY_VENUE else None
    resolved_venue = fallback_venue if venue is None else venue
    pool_id, lp_fee, tick_spacing = _UNIV4_LEG2_BY_VENUE[resolved_venue]
    return resolved_venue, pool_id, lp_fee, tick_spacing


def _allocate_dual_2tx_bribe(
    *,
    policy_max_bribe_wei: int,
    tx1_gross_profit_wei: int,
    tx2_gross_profit_wei: int,
) -> tuple[int, int, str]:
    """Allocate ``policy_max_bribe_wei`` across ``(tx1, tx2)`` maximizing ``tx2`` back-loading.

    Standard atomic-bundle best practice back-loads the full bribe onto ``tx2`` so the builder
    is paid only if BOTH legs succeed. Whenever ``policy_max_bribe_wei`` exceeds ``tx2``'s
    standalone gross profit (which would revert ``InsufficientNetEthAfterBribe`` on ``tx2``),
    back-loads the maximum solvent share onto ``tx2`` and places only the exact remainder on
    ``tx1``, guaranteeing ``tx1_bribe + tx2_bribe == policy_max_bribe_wei`` and per-tx solvency.
    """
    if policy_max_bribe_wei == 0:
        return 0, 0, BRIBE_POLICY_TX2_FULL

    tx1_cap = max(0, tx1_gross_profit_wei)
    tx2_cap = max(0, tx2_gross_profit_wei)
    if policy_max_bribe_wei > tx1_cap + tx2_cap:
        raise ValueError(
            f"policy_max_bribe_wei ({policy_max_bribe_wei}) exceeds combined per-leg gross "
            f"profit ({tx1_cap + tx2_cap})"
        )

    if (
        policy_max_bribe_wei <= tx2_cap
        and policy_max_bribe_wei <= ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64
    ):
        return 0, policy_max_bribe_wei, BRIBE_POLICY_TX2_FULL

    tx2_with_cushion = min(
        max(0, tx2_gross_profit_wei - 1), ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64
    )
    tx1_with_cushion = min(max(0, tx1_gross_profit_wei - 1), ATOMIC_EKUBO_PACKED_MAX_UINT64)
    if policy_max_bribe_wei <= tx2_with_cushion + tx1_with_cushion:
        tx2_bribe = min(policy_max_bribe_wei, tx2_with_cushion)
        tx1_bribe = policy_max_bribe_wei - tx2_bribe
    else:
        tx2_bribe = min(policy_max_bribe_wei, tx2_cap, ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64)
        tx1_bribe = policy_max_bribe_wei - tx2_bribe

    if tx1_bribe > tx1_cap or tx1_bribe > ATOMIC_EKUBO_PACKED_MAX_UINT64:
        raise ValueError("tx1 bribe exceeds per-leg solvency or uint64 packed limit")
    if tx2_bribe > tx2_cap or tx2_bribe > ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64:
        raise ValueError("tx2 bribe exceeds per-leg solvency or uint64 packed limit")
    return tx1_bribe, tx2_bribe, BRIBE_POLICY_TX2_SOLVENT_SPLIT


def _allocate_dual_2tx_bribe_concentrated_final_tx(
    *,
    combined_bribe_wei: int,
    tx1_gross_profit_wei: int,
    tx1_gas_cost_wei: int,
    tx2_gross_profit_wei: int,
    tx2_gas_cost_wei: int,
) -> tuple[int, int, str, dict[str, Any]]:
    """Shift as much of ``combined_bribe_wei`` as safely possible onto final ``tx2`` (wstETH).

    Caps ``tx2_bribe_wei`` at ``tx2``'s exact pre-bribe net profit headroom
    ``min(max(0, tx2_gross_profit_wei - tx2_gas_cost_wei), uint64_max)`` so ``tx2`` NEVER
    becomes unprofitable after gas or violates ``minNetEthAfterBribe``, while maximizing
    ``final_tx_bribe_share_bps`` for Titan ``refundIndex`` / Beaverbuild ``refundTxHashes``
    final-tx refund alignment and preserving exact 0-wei sum conservation.
    """
    tx1_max_bribe_wei = min(
        max(0, tx1_gross_profit_wei - tx1_gas_cost_wei),
        ATOMIC_EKUBO_PACKED_MAX_UINT64,
    )
    tx2_max_bribe_wei = min(
        max(0, tx2_gross_profit_wei - tx2_gas_cost_wei),
        ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64,
    )
    tx2_bribe_wei = min(combined_bribe_wei, tx2_max_bribe_wei)
    tx1_bribe_wei = combined_bribe_wei - tx2_bribe_wei

    if tx1_bribe_wei > tx1_max_bribe_wei:
        raise ValueError(
            f"tx1_bribe_wei ({tx1_bribe_wei}) exceeds tx1 safe net bribe headroom "
            f"({tx1_max_bribe_wei}) while conserving combined_bribe_wei ({combined_bribe_wei})"
        )
    if tx1_bribe_wei > max(0, tx1_gross_profit_wei) or tx2_bribe_wei > max(0, tx2_gross_profit_wei):
        raise ValueError("concentrated bribe exceeds per-leg gross profit solvency")
    if tx1_bribe_wei + tx2_bribe_wei != combined_bribe_wei:
        raise RuntimeError("concentrated dual 2-tx bribe conservation violated")

    fully_concentrated = tx1_bribe_wei == 0 and tx2_bribe_wei > 0
    final_tx_bribe_share_bps = (
        (tx2_bribe_wei * BPS_SCALE) // combined_bribe_wei if combined_bribe_wei > 0 else 0
    )
    bribe_policy = BRIBE_POLICY_TX2_FULL if tx1_bribe_wei == 0 else BRIBE_POLICY_TX2_SOLVENT_SPLIT
    metadata: dict[str, Any] = {
        "mode": BRIBE_CONCENTRATION_MODE_FINAL_TX,
        "combined_bribe_wei": combined_bribe_wei,
        "tx1_bribe_wei": tx1_bribe_wei,
        "tx2_bribe_wei": tx2_bribe_wei,
        "tx2_max_bribe_headroom_wei": tx2_max_bribe_wei,
        "fully_concentrated_on_final_tx": fully_concentrated,
        "final_tx_bribe_share_bps": final_tx_bribe_share_bps,
    }
    return tx1_bribe_wei, tx2_bribe_wei, bribe_policy, metadata


def _compute_min_net_eth_after_bribe(
    *,
    eth_redeemed_wei: int,
    quoted_eth_in_wei: int,
    max_eth_in_wei: int,
    bribe_wei: int,
    max_uint64: int,
) -> int:
    quoted_net_after_bribe = eth_redeemed_wei - quoted_eth_in_wei - bribe_wei
    slippage_net_after_bribe = eth_redeemed_wei - max_eth_in_wei - bribe_wei
    floor_net = 1 if quoted_net_after_bribe >= 1 else 0
    return min(max_uint64, max(floor_net, slippage_net_after_bribe))


def _build_ekubo_packed_tx(
    *,
    tx_index: int,
    nonce_offset: int,
    executor_address: str,
    reth_amount_wei: int,
    quoted_eth_in_wei: int,
    slippage_bps: int,
    exchange_rate_wad: int,
    bribe_wei: int,
    deadline: int,
    estimated_gas: int,
) -> dict[str, Any]:
    eth_redeemed_wei = (reth_amount_wei * exchange_rate_wad) // WAD
    expected_gross_profit_wei = eth_redeemed_wei - quoted_eth_in_wei
    max_eth_in_wei = _apply_slippage_max_eth_in_wei(quoted_eth_in_wei, slippage_bps)
    min_net_after_bribe = _compute_min_net_eth_after_bribe(
        eth_redeemed_wei=eth_redeemed_wei,
        quoted_eth_in_wei=quoted_eth_in_wei,
        max_eth_in_wei=max_eth_in_wei,
        bribe_wei=bribe_wei,
        max_uint64=ATOMIC_EKUBO_PACKED_MAX_UINT64,
    )
    intent = AtomicEkuboBurnPackedIntent(
        pool_config=EKUBO_ETH_RETH_POOL_CONFIG,
        abs_swap_amount_wei=reth_amount_wei,
        sqrt_ratio_limit=DEFAULT_EKUBO_SQRT_RATIO_LIMIT,
        bribe_wei=bribe_wei,
        min_reth_out_wei=reth_amount_wei,
        deadline=deadline,
        min_net_eth_after_bribe_wei=min_net_after_bribe,
        skip_ahead=0,
        minipools=(),
    )
    word0, word1 = pack_atomic_ekubo_burn_words(intent)
    raw_calldata = encode_atomic_ekubo_burn_packed_calldata(intent)
    if len(raw_calldata) != ATOMIC_EKUBO_PACKED_CALLDATA_BYTES:
        raise RuntimeError("packed Ekubo calldata length invariant violated")
    calldata_hex = "0x" + raw_calldata.hex()
    return {
        "tx_index": tx_index,
        "nonce_offset": nonce_offset,
        "route": "ekubo_direct",
        "entrypoint": "executeAtomicBurnEkuboPacked",
        "function_signature": ATOMIC_EKUBO_PACKED_SIGNATURE,
        "selector_hex": EKUBO_PACKED_SELECTOR_HEX,
        "to": executor_address,
        "value_wei": 0,
        "pool_ids": [EKUBO_ETH_RETH_POOL_ID],
        "ekubo_pool_config": EKUBO_ETH_RETH_POOL_CONFIG,
        "reth_amount_wei": reth_amount_wei,
        "quoted_eth_in_wei": quoted_eth_in_wei,
        "max_eth_in_wei": max_eth_in_wei,
        "eth_redeemed_wei": eth_redeemed_wei,
        "expected_gross_profit_wei": expected_gross_profit_wei,
        "bribe_wei": bribe_wei,
        "min_net_eth_after_bribe_wei": min_net_after_bribe,
        "deadline": deadline,
        "estimated_gas": estimated_gas,
        "sqrt_ratio_limit": DEFAULT_EKUBO_SQRT_RATIO_LIMIT,
        "skip_ahead": 0,
        "packed_words": [str(word0), str(word1)],
        "calldata_hex": calldata_hex,
        "calldata_bytes": ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
        "calldata_sha256": sha256_hex(raw_calldata),
        "unsigned_only": True,
        "raw_signed_tx_present": False,
    }


def _build_wsteth_packed_tx(
    *,
    tx_index: int,
    nonce_offset: int,
    executor_address: str,
    reth_amount_wei: int,
    quoted_eth_in_wei: int,
    wsteth_intermediate_wei: int | None,
    leg2_venue: str,
    leg2_pool_id: str,
    leg2_lp_fee: int,
    leg2_tick_spacing: int,
    slippage_bps: int,
    exchange_rate_wad: int,
    bribe_wei: int,
    deadline: int,
    estimated_gas: int,
) -> dict[str, Any]:
    eth_redeemed_wei = (reth_amount_wei * exchange_rate_wad) // WAD
    expected_gross_profit_wei = eth_redeemed_wei - quoted_eth_in_wei
    max_eth_in_wei = _apply_slippage_max_eth_in_wei(quoted_eth_in_wei, slippage_bps)
    min_net_after_bribe = _compute_min_net_eth_after_bribe(
        eth_redeemed_wei=eth_redeemed_wei,
        quoted_eth_in_wei=quoted_eth_in_wei,
        max_eth_in_wei=max_eth_in_wei,
        bribe_wei=bribe_wei,
        max_uint64=ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64,
    )
    intent = AtomicWstethTwoHopBurnPackedIntent(
        ekubo_pool_config=DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG,
        intermediate_token=WSTETH_TOKEN,
        univ4_fee=leg2_lp_fee,
        univ4_tick_spacing=leg2_tick_spacing,
        ekubo_skip_ahead=0,
        reth_out_wei=reth_amount_wei,
        ekubo_sqrt_ratio_limit=DEFAULT_EKUBO_SQRT_RATIO_LIMIT,
        bribe_wei=bribe_wei,
        max_eth_owed_wei=max_eth_in_wei,
        min_reth_out_wei=reth_amount_wei,
        deadline=deadline,
        univ4_sqrt_price_limit_x96=DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96,
        min_net_eth_after_bribe_wei=min_net_after_bribe,
        univ4_hooks=ZERO_ADDRESS,
        minipools=(),
    )
    word0, word1, word2, word3 = pack_atomic_wsteth_two_hop_words(intent)
    raw_calldata = encode_atomic_wsteth_two_hop_packed_calldata(intent)
    if len(raw_calldata) != ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES:
        raise RuntimeError("packed wstETH two-hop calldata length invariant violated")
    calldata_hex = "0x" + raw_calldata.hex()
    return {
        "tx_index": tx_index,
        "nonce_offset": nonce_offset,
        "route": "wsteth_two_hop",
        "entrypoint": "executeAtomicBurnWstethTwoHopPacked",
        "function_signature": ATOMIC_WSTETH_TWO_HOP_PACKED_SIGNATURE,
        "selector_hex": WSTETH_PACKED_SELECTOR_HEX,
        "to": executor_address,
        "value_wei": 0,
        "pool_ids": [EKUBO_ETH_WSTETH_POOL_ID, leg2_pool_id],
        "ekubo_pool_config": DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG,
        "intermediate_token": WSTETH_TOKEN,
        "univ4_leg2_venue": leg2_venue,
        "univ4_leg2_pool_id": leg2_pool_id,
        "univ4_fee": leg2_lp_fee,
        "univ4_tick_spacing": leg2_tick_spacing,
        "univ4_hooks": ZERO_ADDRESS,
        "reth_amount_wei": reth_amount_wei,
        "quoted_eth_in_wei": quoted_eth_in_wei,
        "max_eth_in_wei": max_eth_in_wei,
        "wsteth_intermediate_wei": wsteth_intermediate_wei,
        "eth_redeemed_wei": eth_redeemed_wei,
        "expected_gross_profit_wei": expected_gross_profit_wei,
        "bribe_wei": bribe_wei,
        "min_net_eth_after_bribe_wei": min_net_after_bribe,
        "deadline": deadline,
        "estimated_gas": estimated_gas,
        "ekubo_sqrt_ratio_limit": DEFAULT_EKUBO_SQRT_RATIO_LIMIT,
        "univ4_sqrt_price_limit_x96": DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96,
        "ekubo_skip_ahead": 0,
        "packed_words": [str(word0), str(word1), str(word2), str(word3)],
        "calldata_hex": calldata_hex,
        "calldata_bytes": ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
        "calldata_sha256": sha256_hex(raw_calldata),
        "unsigned_only": True,
        "raw_signed_tx_present": False,
    }


def _run_anti_self_bid_ledger_checks(
    *,
    block_number: int,
    block_hash: str,
    surge_deposit_eth_wei: int,
    effective_rate: int,
    effective_base_fee: int,
    min_net_profit_wei: int,
    bribe_share_bps: int,
    plan: Mapping[str, Any],
    strategies: Mapping[str, Mapping[str, Any]],
    ekubo_single_gas: int,
    wsteth_single_gas: int,
    dual_tx1_gas: int,
    dual_tx2_gas: int,
    dual_2tx_gas: int,
    leg2_venue: str,
    leg2_pool_id: str,
    ws_single_leg2_venue: str,
    ws_single_leg2_pool_id: str,
) -> dict[str, Any]:
    """Run ``AntiSelfBidLedger`` disjoint-pool co-admission & incumbent dominance verification."""
    tx1_pools = [EKUBO_ETH_RETH_POOL_ID]
    tx2_pools = [EKUBO_ETH_WSTETH_POOL_ID, leg2_pool_id]
    pool_intersection = sorted(set(tx1_pools) & set(tx2_pools))
    if pool_intersection:
        raise ValueError(f"dual-deep pools are not disjoint: intersection={pool_intersection}")

    selected_plan = str(plan["selected_plan"])
    s_ek = strategies[STRATEGY_EKUBO_DIRECT_ONLY]
    s_ws = strategies[STRATEGY_WSTETH_TWO_HOP_ONLY]
    s_2tx = strategies[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]

    # 1. Disjoint-pool admission audit on a dedicated same-block AntiSelfBidLedger.
    disjoint_ledger = AntiSelfBidLedger(min_replacement_gain_wei=1)
    tx1_admitted: bool | None = None
    tx1_action: str | None = None
    tx1_reason: str | None = None
    tx2_admitted: bool | None = None
    tx2_action: str | None = None
    tx2_reason: str | None = None
    conflicting_pools: list[str] = []

    if selected_plan == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
        ek_reth = int(s_2tx["ekubo_reth_burned_wei"], 10)
        ek_eth_in = int(s_2tx["ekubo_eth_in_wei"], 10)
        ws_reth = int(s_2tx["wsteth_reth_burned_wei"], 10)
        ws_eth_in = int(s_2tx["wsteth_eth_in_wei"], 10)

        tx1_cand = RethBurnRouteCandidate(
            route_id="dual_2tx_leg1_ekubo_direct",
            route_family="direct_single",
            path_tier="fast",
            venue=EKUBO_ETH_RETH_VENUE,
            pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
            reth_burn_wei=ek_reth,
            eth_in_wei=ek_eth_in,
            gas_used=dual_tx1_gas,
        )
        tx1_dec = arbitrate_reth_burn_routes(
            block_number=block_number,
            block_hash=block_hash,
            collateral_epoch_id=f"block-{block_number}-dual-2tx-leg1",
            reth_burn_wei=ek_reth,
            exchange_rate_wad=effective_rate,
            base_fee_wei=effective_base_fee,
            candidates=(tx1_cand,),
            min_net_profit_wei=1,
            max_bribe_share_bps=bribe_share_bps,
        )
        adm1 = disjoint_ledger.try_admit(tx1_dec, mark_submitted=False)
        tx1_admitted = adm1.admitted
        tx1_action = adm1.action
        tx1_reason = adm1.reason
        conflicting_pools.extend(adm1.conflicting_pool_ids)

        tx2_cand = RethBurnRouteCandidate(
            route_id="dual_2tx_leg2_wsteth_two_hop",
            route_family="wsteth_two_hop",
            path_tier="slow",
            venue=leg2_venue,
            pool_ids=(EKUBO_ETH_WSTETH_POOL_ID, leg2_pool_id),
            reth_burn_wei=ws_reth,
            eth_in_wei=ws_eth_in,
            gas_used=dual_tx2_gas,
        )
        tx2_dec = arbitrate_reth_burn_routes(
            block_number=block_number,
            block_hash=block_hash,
            collateral_epoch_id=f"block-{block_number}-dual-2tx-leg2",
            reth_burn_wei=ws_reth,
            exchange_rate_wad=effective_rate,
            base_fee_wei=effective_base_fee,
            candidates=(tx2_cand,),
            min_net_profit_wei=1,
            max_bribe_share_bps=bribe_share_bps,
        )
        adm2 = disjoint_ledger.try_admit(tx2_dec, mark_submitted=False)
        tx2_admitted = adm2.admitted
        tx2_action = adm2.action
        tx2_reason = adm2.reason
        conflicting_pools.extend(adm2.conflicting_pool_ids)
        if adm1.conflicting_pool_ids or adm2.conflicting_pool_ids:
            raise ValueError("unexpected pool contention between disjoint dual-deep legs")
    elif selected_plan == STRATEGY_EKUBO_DIRECT_ONLY:
        ek_reth = int(s_ek["ekubo_reth_burned_wei"], 10)
        ek_eth_in = int(s_ek["ekubo_eth_in_wei"], 10)
        tx1_cand = RethBurnRouteCandidate(
            route_id=STRATEGY_EKUBO_DIRECT_ONLY,
            route_family="direct_single",
            path_tier="fast",
            venue=EKUBO_ETH_RETH_VENUE,
            pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
            reth_burn_wei=ek_reth,
            eth_in_wei=ek_eth_in,
            gas_used=ekubo_single_gas,
        )
        tx1_dec = arbitrate_reth_burn_routes(
            block_number=block_number,
            block_hash=block_hash,
            collateral_epoch_id=f"block-{block_number}-single-ekubo",
            reth_burn_wei=ek_reth,
            exchange_rate_wad=effective_rate,
            base_fee_wei=effective_base_fee,
            candidates=(tx1_cand,),
            min_net_profit_wei=min_net_profit_wei,
            max_bribe_share_bps=bribe_share_bps,
        )
        adm1 = disjoint_ledger.try_admit(tx1_dec, mark_submitted=False)
        tx1_admitted = adm1.admitted
        tx1_action = adm1.action
        tx1_reason = adm1.reason
    elif selected_plan == STRATEGY_WSTETH_TWO_HOP_ONLY:
        ws_reth = int(s_ws["wsteth_reth_burned_wei"], 10)
        ws_eth_in = int(s_ws["wsteth_eth_in_wei"], 10)
        tx2_cand = RethBurnRouteCandidate(
            route_id=STRATEGY_WSTETH_TWO_HOP_ONLY,
            route_family="wsteth_two_hop",
            path_tier="slow",
            venue=ws_single_leg2_venue,
            pool_ids=(EKUBO_ETH_WSTETH_POOL_ID, ws_single_leg2_pool_id),
            reth_burn_wei=ws_reth,
            eth_in_wei=ws_eth_in,
            gas_used=wsteth_single_gas,
        )
        tx2_dec = arbitrate_reth_burn_routes(
            block_number=block_number,
            block_hash=block_hash,
            collateral_epoch_id=f"block-{block_number}-single-wsteth",
            reth_burn_wei=ws_reth,
            exchange_rate_wad=effective_rate,
            base_fee_wei=effective_base_fee,
            candidates=(tx2_cand,),
            min_net_profit_wei=min_net_profit_wei,
            max_bribe_share_bps=bribe_share_bps,
        )
        adm2 = disjoint_ledger.try_admit(tx2_dec, mark_submitted=False)
        tx2_admitted = adm2.admitted
        tx2_action = adm2.action
        tx2_reason = adm2.reason

    disjoint_summary = disjoint_ledger.summary()
    disjoint_leg_admission: dict[str, Any] = {
        "applicable": selected_plan == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
        "tx1_admitted": tx1_admitted,
        "tx1_action": tx1_action,
        "tx1_reason": tx1_reason,
        "tx2_admitted": tx2_admitted,
        "tx2_action": tx2_action,
        "tx2_reason": tx2_reason,
        "both_legs_admitted": bool(tx1_admitted is True and tx2_admitted is True),
        "conflicting_pool_ids": sorted(set(conflicting_pools)),
        "ledger_summary": disjoint_summary,
    }

    # 2. Strict incumbent dominance check on the surge collateral epoch.
    epoch_id = f"block-{block_number}-surge-{surge_deposit_eth_wei}"
    dominance_ledger = AntiSelfBidLedger(min_replacement_gain_wei=1)
    inc_route = str(plan["incumbent_single_tx_route"])
    inc_net = int(plan["incumbent_single_tx_net_profit_wei"])
    dual_profitable = bool(plan["dual_2tx_profitable"])
    dual_net = int(plan["dual_2tx_net_profit_wei"])
    max_burn = int(plan["max_burnable_reth_wei"])

    incumbent_admitted = False
    incumbent_action: str | None = None
    if inc_route != WINNER_NONE_PROFITABLE and inc_net >= min_net_profit_wei:
        if inc_route == STRATEGY_EKUBO_DIRECT_ONLY:
            inc_burn = int(s_ek["ekubo_reth_burned_wei"], 10)
            inc_cand = RethBurnRouteCandidate(
                route_id=inc_route,
                route_family="direct_single",
                path_tier="fast",
                venue=EKUBO_ETH_RETH_VENUE,
                pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
                reth_burn_wei=inc_burn,
                eth_in_wei=int(s_ek["ekubo_eth_in_wei"], 10),
                gas_used=ekubo_single_gas,
            )
            inc_inv = 0
        elif inc_route == STRATEGY_WSTETH_TWO_HOP_ONLY:
            inc_burn = int(s_ws["wsteth_reth_burned_wei"], 10)
            inc_cand = RethBurnRouteCandidate(
                route_id=inc_route,
                route_family="wsteth_two_hop",
                path_tier="slow",
                venue=ws_single_leg2_venue,
                pool_ids=(EKUBO_ETH_WSTETH_POOL_ID, ws_single_leg2_pool_id),
                reth_burn_wei=inc_burn,
                eth_in_wei=int(s_ws["wsteth_eth_in_wei"], 10),
                gas_used=wsteth_single_gas,
            )
            inc_inv = 0
        else:
            # External single-tx incumbent (e.g., light_inventory) calibrated to exact inc_net.
            inc_gas = 1
            inc_burn = max(
                max_burn,
                _ceil_div((inc_net + effective_base_fee + 2) * WAD, effective_rate),
            )
            inc_redeemed = (inc_burn * effective_rate) // WAD
            inc_eth_in = inc_redeemed - inc_net - inc_gas * effective_base_fee
            inc_cand = RethBurnRouteCandidate(
                route_id=inc_route,
                route_family="light_inventory",
                path_tier="fast",
                venue=inc_route,
                pool_ids=(),
                reth_burn_wei=inc_burn,
                eth_in_wei=inc_eth_in,
                gas_used=inc_gas,
                requires_inventory_reth_wei=inc_burn,
            )
            inc_inv = inc_burn

        inc_dec = arbitrate_reth_burn_routes(
            block_number=block_number,
            block_hash=block_hash,
            collateral_epoch_id=epoch_id,
            reth_burn_wei=inc_burn,
            exchange_rate_wad=effective_rate,
            base_fee_wei=effective_base_fee,
            candidates=(inc_cand,),
            inventory_reth_wei=inc_inv,
            min_net_profit_wei=min_net_profit_wei,
            max_bribe_share_bps=bribe_share_bps,
        )
        inc_adm = dominance_ledger.try_admit(inc_dec, mark_submitted=False)
        incumbent_admitted = inc_adm.admitted
        incumbent_action = inc_adm.action

    challenger_route: str | None = None
    challenger_admitted: bool | None = None
    challenger_action: str | None = None
    challenger_reason: str | None = None
    if dual_profitable:
        challenger_route = STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
        dual_burn = int(s_2tx["total_reth_burned_wei"], 10)
        dual_cand = RethBurnRouteCandidate(
            route_id=STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
            route_family="direct_split",
            path_tier="slow",
            venue="dual_deep_ekubo_wsteth",
            pool_ids=(EKUBO_ETH_RETH_POOL_ID, EKUBO_ETH_WSTETH_POOL_ID, leg2_pool_id),
            reth_burn_wei=dual_burn,
            eth_in_wei=int(s_2tx["total_eth_in_wei"], 10),
            gas_used=dual_2tx_gas,
        )
        dual_dec = arbitrate_reth_burn_routes(
            block_number=block_number,
            block_hash=block_hash,
            collateral_epoch_id=epoch_id,
            reth_burn_wei=dual_burn,
            exchange_rate_wad=effective_rate,
            base_fee_wei=effective_base_fee,
            candidates=(dual_cand,),
            min_net_profit_wei=min_net_profit_wei,
            max_bribe_share_bps=bribe_share_bps,
        )
        chal_adm = dominance_ledger.try_admit(dual_dec, mark_submitted=False)
        challenger_admitted = chal_adm.admitted
        challenger_action = chal_adm.action
        challenger_reason = chal_adm.reason

    active_res = dominance_ledger.get_reservation(block_number, epoch_id)
    locked_submitted = False
    if active_res is not None:
        dominance_ledger.lock_submitted(block_number, epoch_id)
        locked_submitted = True
        active_winner = active_res.route_id
    else:
        active_winner = WINNER_NONE_PROFITABLE

    if active_winner != selected_plan:
        raise ValueError(
            f"AntiSelfBidLedger active winner ({active_winner!r}) disagrees with "
            f"plan selected_plan ({selected_plan!r})"
        )

    dominance_summary = dominance_ledger.summary()
    total_collisions = int(disjoint_summary["self_bid_collisions_admitted"]) + int(
        dominance_summary["self_bid_collisions_admitted"]
    )
    if total_collisions != 0:
        raise ValueError("AntiSelfBidLedger reported non-zero self_bid_collisions_admitted")

    incumbent_dominance_check: dict[str, Any] = {
        "collateral_epoch_id": epoch_id,
        "incumbent_route": inc_route,
        "incumbent_net_profit_wei": inc_net,
        "incumbent_admitted": incumbent_admitted,
        "incumbent_action": incumbent_action,
        "challenger_route": challenger_route,
        "challenger_net_profit_wei": dual_net,
        "challenger_admitted": challenger_admitted,
        "challenger_action": challenger_action,
        "challenger_reason": challenger_reason,
        "active_winner_route": active_winner,
        "locked_submitted": locked_submitted,
        "ledger_summary": dominance_summary,
    }

    return {
        "disjoint_pools_verified": True,
        "tx1_pools": tx1_pools,
        "tx2_pools": tx2_pools,
        "pool_intersection_count": 0,
        "pool_intersection": [],
        "anti_self_bid_passed": True,
        "self_bid_collisions_admitted": 0,
        "disjoint_leg_admission": disjoint_leg_admission,
        "incumbent_dominance_check": incumbent_dominance_check,
        **_authority_flags(),
    }


# ---------------------------------------------------------------------------
# Main orchestrator entry point
# ---------------------------------------------------------------------------


def build_dual_deep_2tx_shadow_bundle(
    *,
    cl_probe: Mapping[str, Any],
    wsteth_pools: Mapping[str, Any],
    surge_deposit_eth_wei: int,
    base_fee_wei: int | None = None,
    osaka_whale_drill: Mapping[str, Any] | None = None,
    bridge: RustDualDeep2TxBridge | None = None,
    allow_python_fallback: bool = False,
    executor_address: str | None = None,
    deadline_offset_s: int = DEFAULT_DEADLINE_OFFSET_S,
    slippage_bps: int = DEFAULT_SLIPPAGE_BPS,
    bribe_share_bps: int = DEFAULT_BRIBE_SHARE_BPS,
    single_tx_best_net_profit_wei: int | None = None,
    single_tx_incumbent_route: str = EXTERNAL_SINGLE_TX_INCUMBENT,
    single_tx_incumbent_policy_max_bribe_wei: int | None = None,
    exchange_rate_wad_override: int | None = None,
    ekubo_0d_gas_override: int | None = None,
    wsteth_two_hop_0d_gas_override: int | None = None,
    sequential_2tx_gas_override: int | None = None,
    ekubo_per_crossed_tick_gas: int = DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
    wsteth_per_crossed_tick_gas: int = DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
    split_grid_steps: int = DEFAULT_SPLIT_GRID_STEPS,
    min_net_profit_wei: int = DEFAULT_MIN_NET_PROFIT_WEI,
    min_dual_leg_reth_wei: int = DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    reference_timestamp_override: int | None = None,
    verify_input_sha256: bool = True,
    verify_python_parity: bool = False,
    cl_probe_file_sha256: str | None = None,
    wsteth_pools_file_sha256: str | None = None,
    osaka_whale_drill_file_sha256: str | None = None,
    capture_mode: str = CAPTURE_MODE_OFFLINE,
    capture_requests_used: int = 0,
    capture_rpc_url_redacted: str | None = None,
    include_pbs_bundle_spec: bool = False,
    concentrate_bribe_on_final_tx: bool = False,
    perf_counter_ns: Callable[[], int] = time.perf_counter_ns,
) -> dict[str, Any]:
    """Build a sealed, read-only, zero-key 2-tx dual-deep shadow bundle report."""
    total_start_ns = perf_counter_ns()

    dep = _strict_int(surge_deposit_eth_wei, "surge_deposit_eth_wei", low=1, high=UINT256_MAX)
    checked_deadline_offset = _strict_int(
        deadline_offset_s,
        "deadline_offset_s",
        low=MIN_DEADLINE_OFFSET_S,
        high=MAX_DEADLINE_OFFSET_S,
    )
    checked_slippage_bps = _strict_int(
        slippage_bps, "slippage_bps", low=MIN_SLIPPAGE_BPS, high=MAX_SLIPPAGE_BPS
    )
    checked_bribe_bps = _strict_int(bribe_share_bps, "bribe_share_bps", low=0, high=BPS_SCALE)
    checked_grid_steps = _strict_int(
        split_grid_steps,
        "split_grid_steps",
        low=MIN_SPLIT_GRID_STEPS,
        high=MAX_SPLIT_GRID_STEPS,
    )
    checked_min_profit = _strict_int(
        min_net_profit_wei, "min_net_profit_wei", low=1, high=UINT256_MAX
    )
    checked_min_dual_leg = _strict_int(
        min_dual_leg_reth_wei,
        "min_dual_leg_reth_wei",
        low=0,
        high=MAX_MIN_DUAL_LEG_RETH_WEI,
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
    _strict_bool(allow_python_fallback, "allow_python_fallback")
    _strict_bool(verify_input_sha256, "verify_input_sha256")
    _strict_bool(verify_python_parity, "verify_python_parity")
    checked_include_pbs_spec = _strict_bool(include_pbs_bundle_spec, "include_pbs_bundle_spec")
    checked_concentrate_bribe = _strict_bool(
        concentrate_bribe_on_final_tx, "concentrate_bribe_on_final_tx"
    )

    if capture_mode not in VALID_CAPTURE_MODES:
        raise ValueError(f"capture_mode must be one of {sorted(VALID_CAPTURE_MODES)}")
    checked_cap_reqs = _strict_int(capture_requests_used, "capture_requests_used", low=0)
    if capture_mode == CAPTURE_MODE_OFFLINE and checked_cap_reqs != 0:
        raise ValueError("capture_requests_used must be 0 in offline_snapshots mode")
    if capture_rpc_url_redacted is not None and (
        type(capture_rpc_url_redacted) is not str or not capture_rpc_url_redacted
    ):
        raise ValueError("capture_rpc_url_redacted must be a non-empty string or None")

    for sha_val, label in (
        (cl_probe_file_sha256, "cl_probe_file_sha256"),
        (wsteth_pools_file_sha256, "wsteth_pools_file_sha256"),
        (osaka_whale_drill_file_sha256, "osaka_whale_drill_file_sha256"),
    ):
        if sha_val is not None:
            _require_sha256(sha_val, label)

    norm_executor, is_shadow_placeholder = _validate_executor_address(executor_address)

    if type(single_tx_incumbent_route) is not str or not single_tx_incumbent_route:
        raise ValueError("single_tx_incumbent_route must be a non-empty string")
    if single_tx_best_net_profit_wei is not None:
        _strict_int(single_tx_best_net_profit_wei, "single_tx_best_net_profit_wei")
    if single_tx_incumbent_policy_max_bribe_wei is not None:
        _strict_int(
            single_tx_incumbent_policy_max_bribe_wei,
            "single_tx_incumbent_policy_max_bribe_wei",
            low=0,
            high=UINT256_MAX,
        )

    # Validate optional Osaka whale drill upfront for provenance.
    osaka_drill_sha: str | None = None
    if osaka_whale_drill is not None:
        parsed_drill = parse_osaka_whale_drill(
            osaka_whale_drill, verify_report_sha256=verify_input_sha256
        )
        osaka_drill_sha = parsed_drill.report_sha256

    # Strict same-block verification on cl_probe & wsteth_pools (fail-closed on drift/mismatch).
    block_binding, cl_probe_sha, wsteth_pools_sha, default_v4_venue = _extract_and_bind_same_block(
        cl_probe=cl_probe,
        wsteth_pools=wsteth_pools,
        verify_input_sha256=verify_input_sha256,
        base_fee_wei_override=base_fee_wei,
        exchange_rate_wad_override=exchange_rate_wad_override,
        deadline_offset_s=checked_deadline_offset,
        reference_timestamp_override=reference_timestamp_override,
    )
    block_number = int(block_binding["block_number"])
    block_hash = str(block_binding["block_hash"])
    effective_base_fee = int(block_binding["effective_base_fee_wei"])
    effective_rate = int(block_binding["exchange_rate_wad"])
    deadline = int(block_binding["deadline"])

    active_bridge, compute_backend, rust_kernel_used = _resolve_active_bridge(
        bridge=bridge,
        allow_python_fallback=allow_python_fallback,
        cl_probe=cl_probe,
        wsteth_pools=wsteth_pools,
        osaka_whale_drill=osaka_whale_drill,
        verify_input_sha256=verify_input_sha256,
    )
    capturing_bridge = _CapturingRustBridge(active_bridge)

    # Step 1: Invoke single-FFI Rust (or explicit Python fallback) plan selection.
    plan_start_ns = perf_counter_ns()
    plan = select_single_vs_dual_deep_2tx_plan(
        capturing_bridge,
        cl_probe=cl_probe,
        wsteth_pools=wsteth_pools,
        surge_deposit_eth_wei=dep,
        base_fee_wei=effective_base_fee,
        single_tx_best_net_profit_wei=single_tx_best_net_profit_wei,
        single_tx_incumbent_route=single_tx_incumbent_route,
        single_tx_incumbent_policy_max_bribe_wei=single_tx_incumbent_policy_max_bribe_wei,
        osaka_whale_drill=osaka_whale_drill,
        exchange_rate_wad_override=exchange_rate_wad_override,
        ekubo_0d_gas_override=ekubo_0d_gas_override,
        wsteth_two_hop_0d_gas_override=wsteth_two_hop_0d_gas_override,
        sequential_2tx_gas_override=sequential_2tx_gas_override,
        atomic_1tx_counterfactual_gas=DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS,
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
    rust_plan_us = max(0, (perf_counter_ns() - plan_start_ns) // 1_000)

    raw_eval = capturing_bridge.last_result
    if raw_eval is None or raw_eval.get("result_sha256") != plan["rust_result_sha256"]:
        raise RuntimeError("captured evaluation payload missing or mismatched rust_result_sha256")

    eval_params = raw_eval["parameters"]
    ekubo_0d_gas = int(eval_params["ekubo_0d_gas"])
    wsteth_two_hop_0d_gas = int(eval_params["wsteth_two_hop_0d_gas"])
    sequential_2tx_gas = int(eval_params["sequential_2tx_gas"])

    strategies = raw_eval["per_surge_results"][0]["regimes"][0]["strategies"]
    s_ek = strategies[STRATEGY_EKUBO_DIRECT_ONLY]
    s_ws = strategies[STRATEGY_WSTETH_TWO_HOP_ONLY]
    s_2tx = strategies[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]

    ek_single_effective_gas = int(s_ek["gas_used"])
    ws_single_effective_gas = int(s_ws["gas_used"])
    dual_2tx_effective_gas = int(s_2tx["gas_used"])
    dual_tx1_effective_gas = ekubo_0d_gas + int(s_2tx["ekubo_ticks_crossed"]) * checked_ek_tick_gas
    dual_tx2_effective_gas = (
        wsteth_two_hop_0d_gas + int(s_2tx.get("wsteth_ticks_crossed", 0)) * checked_ws_tick_gas
    )
    if dual_2tx_effective_gas != sequential_2tx_gas + (dual_tx1_effective_gas - ekubo_0d_gas) + (
        dual_tx2_effective_gas - wsteth_two_hop_0d_gas
    ):
        raise RuntimeError("internal invariant violated: dynamic 2-tx gas accounting mismatch")

    ws_single_venue, ws_single_pid, ws_single_fee, ws_single_ts = _resolve_leg2_pool_spec(
        s_ws.get("wsteth_leg2_venue"), default_v4_venue
    )
    dual_leg2_venue, dual_leg2_pid, dual_leg2_fee, dual_leg2_ts = _resolve_leg2_pool_spec(
        s_2tx.get("wsteth_leg2_venue"), ws_single_venue
    )

    selected_plan = str(plan["selected_plan"])
    active_leg2_venue = (
        ws_single_venue if selected_plan == STRATEGY_WSTETH_TWO_HOP_ONLY else dual_leg2_venue
    )
    active_leg2_pid = (
        ws_single_pid if selected_plan == STRATEGY_WSTETH_TWO_HOP_ONLY else dual_leg2_pid
    )

    # Step 2: Run AntiSelfBidLedger disjoint-pool & incumbent-dominance accounting.
    ledger_start_ns = perf_counter_ns()
    anti_self_bid_ledger = _run_anti_self_bid_ledger_checks(
        block_number=block_number,
        block_hash=block_hash,
        surge_deposit_eth_wei=dep,
        effective_rate=effective_rate,
        effective_base_fee=effective_base_fee,
        min_net_profit_wei=checked_min_profit,
        bribe_share_bps=checked_bribe_bps,
        plan=plan,
        strategies=strategies,
        ekubo_single_gas=ek_single_effective_gas,
        wsteth_single_gas=ws_single_effective_gas,
        dual_tx1_gas=dual_tx1_effective_gas,
        dual_tx2_gas=dual_tx2_effective_gas,
        dual_2tx_gas=dual_2tx_effective_gas,
        leg2_venue=active_leg2_venue,
        leg2_pool_id=active_leg2_pid,
        ws_single_leg2_venue=ws_single_venue,
        ws_single_leg2_pool_id=ws_single_pid,
    )
    ledger_admit_us = max(0, (perf_counter_ns() - ledger_start_ns) // 1_000)

    # Step 3: Construct unsigned, zero-key, zero-broadcast packed calldata shadow bundle.
    calldata_start_ns = perf_counter_ns()
    policy_max_bribe_wei = int(plan["policy_max_bribe_wei"])
    transactions: list[dict[str, Any]] = []
    skip_reason: str | None = None
    bribe_policy = BRIBE_POLICY_NONE
    bribe_concentration_policy: dict[str, Any] | None = None
    total_estimated_gas = 0

    if selected_plan == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
        ek_reth = int(plan["ekubo_reth_wei"])
        ws_reth = int(plan["wsteth_reth_wei"])
        ek_eth_in = int(s_2tx["ekubo_eth_in_wei"], 10)
        ws_eth_in = int(s_2tx["wsteth_eth_in_wei"], 10)
        raw_ws_inter = s_2tx.get("wsteth_intermediate_wei")
        ws_inter = None if raw_ws_inter is None else int(str(raw_ws_inter), 10)

        tx1_gross = (ek_reth * effective_rate) // WAD - ek_eth_in
        tx2_gross = (ws_reth * effective_rate) // WAD - ws_eth_in
        if checked_concentrate_bribe:
            tx1_bribe, tx2_bribe, bribe_policy, bribe_concentration_policy = (
                _allocate_dual_2tx_bribe_concentrated_final_tx(
                    combined_bribe_wei=policy_max_bribe_wei,
                    tx1_gross_profit_wei=tx1_gross,
                    tx1_gas_cost_wei=dual_tx1_effective_gas * effective_base_fee,
                    tx2_gross_profit_wei=tx2_gross,
                    tx2_gas_cost_wei=dual_tx2_effective_gas * effective_base_fee,
                )
            )
        else:
            tx1_bribe, tx2_bribe, bribe_policy = _allocate_dual_2tx_bribe(
                policy_max_bribe_wei=policy_max_bribe_wei,
                tx1_gross_profit_wei=tx1_gross,
                tx2_gross_profit_wei=tx2_gross,
            )
        if tx1_bribe + tx2_bribe != policy_max_bribe_wei:
            raise RuntimeError("dual 2-tx bribe conservation violated")

        tx1 = _build_ekubo_packed_tx(
            tx_index=0,
            nonce_offset=0,
            executor_address=norm_executor,
            reth_amount_wei=ek_reth,
            quoted_eth_in_wei=ek_eth_in,
            slippage_bps=checked_slippage_bps,
            exchange_rate_wad=effective_rate,
            bribe_wei=tx1_bribe,
            deadline=deadline,
            estimated_gas=dual_tx1_effective_gas,
        )
        tx2 = _build_wsteth_packed_tx(
            tx_index=1,
            nonce_offset=1,
            executor_address=norm_executor,
            reth_amount_wei=ws_reth,
            quoted_eth_in_wei=ws_eth_in,
            wsteth_intermediate_wei=ws_inter,
            leg2_venue=dual_leg2_venue,
            leg2_pool_id=dual_leg2_pid,
            leg2_lp_fee=dual_leg2_fee,
            leg2_tick_spacing=dual_leg2_ts,
            slippage_bps=checked_slippage_bps,
            exchange_rate_wad=effective_rate,
            bribe_wei=tx2_bribe,
            deadline=deadline,
            estimated_gas=dual_tx2_effective_gas,
        )
        transactions = [tx1, tx2]
        total_estimated_gas = dual_2tx_effective_gas
    elif selected_plan == STRATEGY_EKUBO_DIRECT_ONLY:
        ek_reth = int(plan["ekubo_reth_wei"])
        ek_eth_in = int(s_ek["ekubo_eth_in_wei"], 10)
        bribe_policy = BRIBE_POLICY_SINGLE_TX
        tx1 = _build_ekubo_packed_tx(
            tx_index=0,
            nonce_offset=0,
            executor_address=norm_executor,
            reth_amount_wei=ek_reth,
            quoted_eth_in_wei=ek_eth_in,
            slippage_bps=checked_slippage_bps,
            exchange_rate_wad=effective_rate,
            bribe_wei=policy_max_bribe_wei,
            deadline=deadline,
            estimated_gas=ek_single_effective_gas,
        )
        transactions = [tx1]
        total_estimated_gas = ek_single_effective_gas
    elif selected_plan == STRATEGY_WSTETH_TWO_HOP_ONLY:
        ws_reth = int(plan["wsteth_reth_wei"])
        ws_eth_in = int(s_ws["wsteth_eth_in_wei"], 10)
        raw_ws_inter = s_ws.get("wsteth_intermediate_wei")
        ws_inter = None if raw_ws_inter is None else int(str(raw_ws_inter), 10)
        bribe_policy = BRIBE_POLICY_SINGLE_TX
        tx1 = _build_wsteth_packed_tx(
            tx_index=0,
            nonce_offset=0,
            executor_address=norm_executor,
            reth_amount_wei=ws_reth,
            quoted_eth_in_wei=ws_eth_in,
            wsteth_intermediate_wei=ws_inter,
            leg2_venue=ws_single_venue,
            leg2_pool_id=ws_single_pid,
            leg2_lp_fee=ws_single_fee,
            leg2_tick_spacing=ws_single_ts,
            slippage_bps=checked_slippage_bps,
            exchange_rate_wad=effective_rate,
            bribe_wei=policy_max_bribe_wei,
            deadline=deadline,
            estimated_gas=ws_single_effective_gas,
        )
        transactions = [tx1]
        total_estimated_gas = ws_single_effective_gas
    elif selected_plan == WINNER_NONE_PROFITABLE:
        skip_reason = "no_profitable_plan"
    else:
        skip_reason = f"external_incumbent_preserved:{selected_plan}"

    total_calldata_bytes = sum(int(tx["calldata_bytes"]) for tx in transactions)
    bundle_calldata_sha256: str | None = (
        sha256_hex(canonical_json([tx["calldata_sha256"] for tx in transactions]))
        if transactions
        else None
    )
    shadow_bundle: dict[str, Any] = {
        "selected_plan": selected_plan,
        "tx_count": len(transactions),
        "skip_reason": skip_reason,
        "executor_address": norm_executor,
        "executor_shadow_placeholder": is_shadow_placeholder,
        "deadline": deadline,
        "slippage_bps": checked_slippage_bps,
        "bribe_allocation_policy": bribe_policy,
        "policy_max_bribe_wei": policy_max_bribe_wei,
        "total_bribe_wei": sum(int(tx["bribe_wei"]) for tx in transactions),
        "total_reth_amount_wei": sum(int(tx["reth_amount_wei"]) for tx in transactions),
        "total_quoted_eth_in_wei": sum(int(tx["quoted_eth_in_wei"]) for tx in transactions),
        "total_max_eth_in_wei": sum(int(tx["max_eth_in_wei"]) for tx in transactions),
        "total_eth_redeemed_wei": sum(int(tx["eth_redeemed_wei"]) for tx in transactions),
        "total_estimated_gas": total_estimated_gas,
        "total_calldata_bytes": total_calldata_bytes,
        "bundle_calldata_sha256": bundle_calldata_sha256,
        "transactions": transactions,
        "unsigned_only": True,
        "raw_signed_tx_present": False,
        "broadcast_attempted": False,
        "shadow_only": True,
        **_authority_flags(),
    }
    if bribe_concentration_policy is not None:
        shadow_bundle["bribe_concentration_policy"] = bribe_concentration_policy
    if checked_include_pbs_spec and selected_plan == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
        shadow_bundle["pbs_bundle_spec"] = build_unsigned_sequential_2tx_pbs_bundle_spec(
            state_block_number=block_number,
            timestamp=int(block_binding["reference_timestamp"]),
            tx1_calldata_sha256=str(transactions[0]["calldata_sha256"]),
            tx2_calldata_sha256=str(transactions[1]["calldata_sha256"]),
            tx1_bribe_wei=int(transactions[0]["bribe_wei"]),
            tx2_bribe_wei=int(transactions[1]["bribe_wei"]),
        ).to_dict()
    calldata_encode_us = max(0, (perf_counter_ns() - calldata_start_ns) // 1_000)

    total_compute_us = max(
        rust_plan_us + calldata_encode_us + ledger_admit_us,
        (perf_counter_ns() - total_start_ns) // 1_000,
    )
    telemetry: dict[str, int] = {
        "rust_plan_us": rust_plan_us,
        "calldata_encode_us": calldata_encode_us,
        "ledger_admit_us": ledger_admit_us,
        "total_compute_us": total_compute_us,
    }

    parameters_doc: dict[str, Any] = {
        "surge_deposit_eth_wei": dep,
        "base_fee_wei": effective_base_fee,
        "executor_address": norm_executor,
        "executor_shadow_placeholder": is_shadow_placeholder,
        "deadline_offset_s": checked_deadline_offset,
        "slippage_bps": checked_slippage_bps,
        "bribe_share_bps": checked_bribe_bps,
        "split_grid_steps": checked_grid_steps,
        "min_net_profit_wei": checked_min_profit,
        "ekubo_0d_gas": ekubo_0d_gas,
        "wsteth_two_hop_0d_gas": wsteth_two_hop_0d_gas,
        "sequential_2tx_gas": sequential_2tx_gas,
        "single_tx_best_net_profit_wei": single_tx_best_net_profit_wei,
        "single_tx_incumbent_route": single_tx_incumbent_route,
    }
    if dynamic_tick_gas:
        parameters_doc["ekubo_per_crossed_tick_gas"] = checked_ek_tick_gas
        parameters_doc["wsteth_per_crossed_tick_gas"] = checked_ws_tick_gas
    if checked_min_dual_leg > 0:
        parameters_doc["min_dual_leg_reth_wei"] = checked_min_dual_leg

    body: dict[str, Any] = {
        "schema": SHADOW_BUNDLE_SCHEMA,
        "disclaimer": DISCLAIMER,
        "shadow_only": True,
        "unsigned_only": True,
        "raw_signed_tx_present": False,
        "broadcast_attempted": False,
        "rpc_cost_usd_micros": 0,
        **_authority_flags(),
        "block_binding": block_binding,
        "provenance": {
            "capture_mode": capture_mode,
            "capture_requests_used": checked_cap_reqs,
            "capture_rpc_url_redacted": capture_rpc_url_redacted,
            "cl_probe_schema": CL_PROBE_SCHEMA,
            "cl_probe_report_sha256": cl_probe_sha,
            "cl_probe_file_sha256": cl_probe_file_sha256,
            "wsteth_pools_schema": WSTETH_POOLS_SNAPSHOT_SCHEMA,
            "wsteth_pools_report_sha256": wsteth_pools_sha,
            "wsteth_pools_file_sha256": wsteth_pools_file_sha256,
            "osaka_whale_drill_schema": (
                None if osaka_drill_sha is None else OSAKA_WHALE_DRILL_SCHEMA
            ),
            "osaka_whale_drill_report_sha256": osaka_drill_sha,
            "osaka_whale_drill_file_sha256": osaka_whale_drill_file_sha256,
            "compute_backend": compute_backend,
            "rust_kernel_used": rust_kernel_used,
            "python_parity_verified": verify_python_parity,
            "rust_result_sha256": plan["rust_result_sha256"],
            "plan_sha256": plan["plan_sha256"],
        },
        "parameters": parameters_doc,
        "plan": plan,
        "anti_self_bid_ledger": anti_self_bid_ledger,
        "shadow_bundle": shadow_bundle,
        "telemetry": telemetry,
    }
    if _contains_float(body) or _has_unlocked_nested_authority(body):
        raise RuntimeError("internal invariant violated: float or unlocked authority flag")

    report: dict[str, Any] = {**body, "report_sha256": sha256_hex(canonical_json(body))}
    if not verify_dual_deep_2tx_shadow_bundle_report(report):
        raise RuntimeError("internal self-verification failed for shadow bundle report")
    return report


# ---------------------------------------------------------------------------
# Fail-closed verifier (detects raw & resealed tampering across every section)
# ---------------------------------------------------------------------------


def _verify_ekubo_tx(
    tx: object,
    *,
    expected_index: int,
    expected_nonce_offset: int,
    expected_executor: str,
    expected_reth: int,
    expected_deadline: int,
    expected_slippage_bps: int,
    expected_rate: int,
    base_gas: int,
    per_crossed_tick_gas: int,
) -> bool:
    if not isinstance(tx, Mapping) or set(tx.keys()) != _EKUBO_TX_KEYS:
        return False
    if (
        tx["tx_index"] != expected_index
        or tx["nonce_offset"] != expected_nonce_offset
        or tx["route"] != "ekubo_direct"
        or tx["entrypoint"] != "executeAtomicBurnEkuboPacked"
        or tx["function_signature"] != ATOMIC_EKUBO_PACKED_SIGNATURE
        or tx["selector_hex"] != EKUBO_PACKED_SELECTOR_HEX
        or tx["to"] != expected_executor
        or tx["value_wei"] != 0
        or type(tx["value_wei"]) is not int
        or tx["pool_ids"] != [EKUBO_ETH_RETH_POOL_ID]
        or tx["ekubo_pool_config"] != EKUBO_ETH_RETH_POOL_CONFIG
        or tx["reth_amount_wei"] != expected_reth
        or not _is_pos_int(tx["reth_amount_wei"])
        or tx["reth_amount_wei"] > ATOMIC_EKUBO_PACKED_MAX_UINT96
        or not _is_pos_int(tx["quoted_eth_in_wei"])
        or not _is_pos_int(tx["max_eth_in_wei"])
        or not _is_pos_int(tx["eth_redeemed_wei"])
        or type(tx["expected_gross_profit_wei"]) is not int
        or not _is_nonneg_int(tx["bribe_wei"])
        or tx["bribe_wei"] > ATOMIC_EKUBO_PACKED_MAX_UINT64
        or not _is_nonneg_int(tx["min_net_eth_after_bribe_wei"])
        or tx["min_net_eth_after_bribe_wei"] > ATOMIC_EKUBO_PACKED_MAX_UINT64
        or tx["deadline"] != expected_deadline
        or not _is_valid_effective_tx_gas(
            tx["estimated_gas"],
            base_gas=base_gas,
            per_crossed_tick_gas=per_crossed_tick_gas,
        )
        or tx["sqrt_ratio_limit"] != DEFAULT_EKUBO_SQRT_RATIO_LIMIT
        or tx["skip_ahead"] != 0
        or type(tx["skip_ahead"]) is not int
        or tx["calldata_bytes"] != ATOMIC_EKUBO_PACKED_CALLDATA_BYTES
        or not _is_sha256(tx["calldata_sha256"])
        or tx["unsigned_only"] is not True
        or tx["raw_signed_tx_present"] is not False
    ):
        return False

    if tx["max_eth_in_wei"] != _apply_slippage_max_eth_in_wei(
        tx["quoted_eth_in_wei"], expected_slippage_bps
    ):
        return False
    if tx["eth_redeemed_wei"] != (tx["reth_amount_wei"] * expected_rate) // WAD:
        return False
    if tx["expected_gross_profit_wei"] != tx["eth_redeemed_wei"] - tx["quoted_eth_in_wei"]:
        return False
    if tx["bribe_wei"] > max(0, tx["expected_gross_profit_wei"]):
        return False
    expected_min_net = _compute_min_net_eth_after_bribe(
        eth_redeemed_wei=tx["eth_redeemed_wei"],
        quoted_eth_in_wei=tx["quoted_eth_in_wei"],
        max_eth_in_wei=tx["max_eth_in_wei"],
        bribe_wei=tx["bribe_wei"],
        max_uint64=ATOMIC_EKUBO_PACKED_MAX_UINT64,
    )
    if tx["min_net_eth_after_bribe_wei"] != expected_min_net:
        return False

    try:
        decoded = decode_atomic_ekubo_packed_calldata(tx["calldata_hex"])
    except TypeError, ValueError:
        return False
    raw_bytes = bytes.fromhex(tx["calldata_hex"][2:])
    if sha256_hex(raw_bytes) != tx["calldata_sha256"]:
        return False
    if tx["packed_words"] != [str(decoded["word0"]), str(decoded["word1"])]:
        return False
    if (
        decoded["pool_config"] != EKUBO_ETH_RETH_POOL_CONFIG
        or decoded["abs_swap_amount_wei"] != tx["reth_amount_wei"]
        or decoded["sqrt_ratio_limit"] != tx["sqrt_ratio_limit"]
        or decoded["bribe_wei"] != tx["bribe_wei"]
        or decoded["min_reth_out_wei"] != tx["reth_amount_wei"]
        or decoded["deadline"] != tx["deadline"]
        or decoded["min_net_eth_after_bribe_wei"] != tx["min_net_eth_after_bribe_wei"]
        or decoded["skip_ahead"] != tx["skip_ahead"]
        or decoded["skip_ahead"] > ATOMIC_EKUBO_PACKED_MAX_SKIP_AHEAD
    ):
        return False

    # Byte-exact re-encoding check via pbs_bundle.
    try:
        intent = AtomicEkuboBurnPackedIntent(
            pool_config=tx["ekubo_pool_config"],
            abs_swap_amount_wei=tx["reth_amount_wei"],
            sqrt_ratio_limit=tx["sqrt_ratio_limit"],
            bribe_wei=tx["bribe_wei"],
            min_reth_out_wei=tx["reth_amount_wei"],
            deadline=tx["deadline"],
            min_net_eth_after_bribe_wei=tx["min_net_eth_after_bribe_wei"],
            skip_ahead=tx["skip_ahead"],
            minipools=(),
        )
        reencoded = encode_atomic_ekubo_burn_packed_calldata(intent)
    except TypeError, ValueError:
        return False
    return reencoded == raw_bytes


def _verify_wsteth_tx(
    tx: object,
    *,
    expected_index: int,
    expected_nonce_offset: int,
    expected_executor: str,
    expected_reth: int,
    expected_deadline: int,
    expected_slippage_bps: int,
    expected_rate: int,
    base_gas: int,
    per_crossed_tick_gas: int,
    expected_tx2_pools: list[str],
) -> bool:
    if not isinstance(tx, Mapping) or set(tx.keys()) != _WSTETH_TX_KEYS:
        return False
    venue = tx["univ4_leg2_venue"]
    if type(venue) is not str or venue not in _UNIV4_LEG2_BY_VENUE:
        return False
    exp_pid, exp_fee, exp_ts = _UNIV4_LEG2_BY_VENUE[venue]
    if (
        tx["tx_index"] != expected_index
        or tx["nonce_offset"] != expected_nonce_offset
        or tx["route"] != "wsteth_two_hop"
        or tx["entrypoint"] != "executeAtomicBurnWstethTwoHopPacked"
        or tx["function_signature"] != ATOMIC_WSTETH_TWO_HOP_PACKED_SIGNATURE
        or tx["selector_hex"] != WSTETH_PACKED_SELECTOR_HEX
        or tx["to"] != expected_executor
        or tx["value_wei"] != 0
        or type(tx["value_wei"]) is not int
        or tx["pool_ids"] != [EKUBO_ETH_WSTETH_POOL_ID, exp_pid]
        or tx["pool_ids"] != expected_tx2_pools
        or tx["ekubo_pool_config"] != DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG
        or tx["intermediate_token"] != WSTETH_TOKEN
        or tx["univ4_leg2_pool_id"] != exp_pid
        or tx["univ4_fee"] != exp_fee
        or tx["univ4_tick_spacing"] != exp_ts
        or tx["univ4_hooks"] != ZERO_ADDRESS
        or tx["reth_amount_wei"] != expected_reth
        or not _is_pos_int(tx["reth_amount_wei"])
        or tx["reth_amount_wei"] > ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT96
        or not _is_pos_int(tx["quoted_eth_in_wei"])
        or not _is_pos_int(tx["max_eth_in_wei"])
        or tx["max_eth_in_wei"] > ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT96
        or (
            tx["wsteth_intermediate_wei"] is not None
            and not _is_pos_int(tx["wsteth_intermediate_wei"])
        )
        or not _is_pos_int(tx["eth_redeemed_wei"])
        or type(tx["expected_gross_profit_wei"]) is not int
        or not _is_nonneg_int(tx["bribe_wei"])
        or tx["bribe_wei"] > ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64
        or not _is_nonneg_int(tx["min_net_eth_after_bribe_wei"])
        or tx["min_net_eth_after_bribe_wei"] > ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64
        or tx["deadline"] != expected_deadline
        or not _is_valid_effective_tx_gas(
            tx["estimated_gas"],
            base_gas=base_gas,
            per_crossed_tick_gas=per_crossed_tick_gas,
        )
        or tx["ekubo_sqrt_ratio_limit"] != DEFAULT_EKUBO_SQRT_RATIO_LIMIT
        or tx["univ4_sqrt_price_limit_x96"] != DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96
        or not (
            ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MIN_SQRT_PRICE_X96
            < tx["univ4_sqrt_price_limit_x96"]
            < ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MAX_SQRT_PRICE_X96
        )
        or tx["ekubo_skip_ahead"] != 0
        or type(tx["ekubo_skip_ahead"]) is not int
        or tx["calldata_bytes"] != ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES
        or not _is_sha256(tx["calldata_sha256"])
        or tx["unsigned_only"] is not True
        or tx["raw_signed_tx_present"] is not False
    ):
        return False

    if tx["max_eth_in_wei"] != _apply_slippage_max_eth_in_wei(
        tx["quoted_eth_in_wei"], expected_slippage_bps
    ):
        return False
    if tx["eth_redeemed_wei"] != (tx["reth_amount_wei"] * expected_rate) // WAD:
        return False
    if tx["expected_gross_profit_wei"] != tx["eth_redeemed_wei"] - tx["quoted_eth_in_wei"]:
        return False
    if tx["bribe_wei"] > max(0, tx["expected_gross_profit_wei"]):
        return False
    expected_min_net = _compute_min_net_eth_after_bribe(
        eth_redeemed_wei=tx["eth_redeemed_wei"],
        quoted_eth_in_wei=tx["quoted_eth_in_wei"],
        max_eth_in_wei=tx["max_eth_in_wei"],
        bribe_wei=tx["bribe_wei"],
        max_uint64=ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64,
    )
    if tx["min_net_eth_after_bribe_wei"] != expected_min_net:
        return False

    try:
        decoded = decode_atomic_wsteth_two_hop_packed_calldata(tx["calldata_hex"])
    except TypeError, ValueError:
        return False
    raw_bytes = bytes.fromhex(tx["calldata_hex"][2:])
    if sha256_hex(raw_bytes) != tx["calldata_sha256"]:
        return False
    if tx["packed_words"] != [
        str(decoded["word0"]),
        str(decoded["word1"]),
        str(decoded["word2"]),
        str(decoded["word3"]),
    ]:
        return False
    if (
        decoded["ekubo_pool_config"] != DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG
        or decoded["intermediate_token"] != WSTETH_TOKEN
        or decoded["univ4_fee"] != exp_fee
        or decoded["univ4_tick_spacing"] != exp_ts
        or decoded["ekubo_skip_ahead"] != tx["ekubo_skip_ahead"]
        or decoded["ekubo_skip_ahead"] > ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_SKIP_AHEAD
        or decoded["reth_out_wei"] != tx["reth_amount_wei"]
        or decoded["ekubo_sqrt_ratio_limit"] != tx["ekubo_sqrt_ratio_limit"]
        or decoded["bribe_wei"] != tx["bribe_wei"]
        or decoded["max_eth_owed_wei"] != tx["max_eth_in_wei"]
        or decoded["min_reth_out_wei"] != tx["reth_amount_wei"]
        or decoded["deadline"] != tx["deadline"]
        or decoded["univ4_sqrt_price_limit_x96"] != tx["univ4_sqrt_price_limit_x96"]
        or decoded["min_net_eth_after_bribe_wei"] != tx["min_net_eth_after_bribe_wei"]
    ):
        return False

    try:
        intent = AtomicWstethTwoHopBurnPackedIntent(
            ekubo_pool_config=tx["ekubo_pool_config"],
            intermediate_token=tx["intermediate_token"],
            univ4_fee=tx["univ4_fee"],
            univ4_tick_spacing=tx["univ4_tick_spacing"],
            ekubo_skip_ahead=tx["ekubo_skip_ahead"],
            reth_out_wei=tx["reth_amount_wei"],
            ekubo_sqrt_ratio_limit=tx["ekubo_sqrt_ratio_limit"],
            bribe_wei=tx["bribe_wei"],
            max_eth_owed_wei=tx["max_eth_in_wei"],
            min_reth_out_wei=tx["reth_amount_wei"],
            deadline=tx["deadline"],
            univ4_sqrt_price_limit_x96=tx["univ4_sqrt_price_limit_x96"],
            min_net_eth_after_bribe_wei=tx["min_net_eth_after_bribe_wei"],
            univ4_hooks=ZERO_ADDRESS,
            minipools=(),
        )
        reencoded = encode_atomic_wsteth_two_hop_packed_calldata(intent)
    except TypeError, ValueError:
        return False
    return reencoded == raw_bytes


def _verify_bribe_concentration_policy(
    conc: object,
    *,
    bundle: Mapping[str, Any],
    tx1: Mapping[str, Any],
    tx2: Mapping[str, Any],
    base_fee_wei: int,
) -> bool:
    """Fail-closed verifier for optional ``shadow_bundle.bribe_concentration_policy``."""
    if not isinstance(conc, Mapping) or set(conc.keys()) != _BRIBE_CONCENTRATION_POLICY_KEYS:
        return False
    if conc["mode"] != BRIBE_CONCENTRATION_MODE_FINAL_TX:
        return False
    if (
        not _is_nonneg_int(conc["combined_bribe_wei"])
        or not _is_nonneg_int(conc["tx1_bribe_wei"])
        or not _is_nonneg_int(conc["tx2_bribe_wei"])
        or not _is_nonneg_int(conc["tx2_max_bribe_headroom_wei"])
        or type(conc["fully_concentrated_on_final_tx"]) is not bool
        or not _is_nonneg_int(conc["final_tx_bribe_share_bps"])
        or conc["final_tx_bribe_share_bps"] > BPS_SCALE
    ):
        return False

    tx1_gas_cost = int(tx1["estimated_gas"]) * base_fee_wei
    tx2_gas_cost = int(tx2["estimated_gas"]) * base_fee_wei
    expected_tx1_headroom = min(
        max(0, int(tx1["expected_gross_profit_wei"]) - tx1_gas_cost),
        ATOMIC_EKUBO_PACKED_MAX_UINT64,
    )
    expected_tx2_headroom = min(
        max(0, int(tx2["expected_gross_profit_wei"]) - tx2_gas_cost),
        ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64,
    )
    combined = int(bundle["policy_max_bribe_wei"])
    expected_tx2_bribe = min(combined, expected_tx2_headroom)
    expected_tx1_bribe = combined - expected_tx2_bribe
    if expected_tx1_bribe > expected_tx1_headroom:
        return False

    expected_full = expected_tx1_bribe == 0 and expected_tx2_bribe > 0
    expected_share_bps = (expected_tx2_bribe * BPS_SCALE) // combined if combined > 0 else 0
    expected_policy = (
        BRIBE_POLICY_TX2_FULL if expected_tx1_bribe == 0 else BRIBE_POLICY_TX2_SOLVENT_SPLIT
    )

    if (
        conc["combined_bribe_wei"] != combined
        or conc["tx2_max_bribe_headroom_wei"] != expected_tx2_headroom
        or conc["tx2_bribe_wei"] != expected_tx2_bribe
        or conc["tx1_bribe_wei"] != expected_tx1_bribe
        or conc["tx1_bribe_wei"] + conc["tx2_bribe_wei"] != conc["combined_bribe_wei"]
        or conc["fully_concentrated_on_final_tx"] is not expected_full
        or conc["final_tx_bribe_share_bps"] != expected_share_bps
        or tx1["bribe_wei"] != expected_tx1_bribe
        or tx2["bribe_wei"] != expected_tx2_bribe
        or bundle["total_bribe_wei"] != combined
        or bundle["bribe_allocation_policy"] != expected_policy
    ):
        return False

    if "pbs_bundle_spec" in bundle:
        pbs_spec = bundle["pbs_bundle_spec"]
        if not isinstance(pbs_spec, Mapping):
            return False
        if (
            pbs_spec.get("tx1_bribe_wei") != conc["tx1_bribe_wei"]
            or pbs_spec.get("tx2_bribe_wei") != conc["tx2_bribe_wei"]
            or pbs_spec.get("combined_bribe_wei") != conc["combined_bribe_wei"]
            or pbs_spec.get("final_tx_bribe_share_bps") != conc["final_tx_bribe_share_bps"]
            or pbs_spec.get("bribe_concentrated_on_final_tx")
            is not conc["fully_concentrated_on_final_tx"]
        ):
            return False
    return True


def verify_dual_deep_2tx_shadow_bundle_report(payload: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-dual-deep-2tx-shadow-bundle.v1`` reports."""
    if not isinstance(payload, Mapping) or _contains_float(payload):
        return False
    if _has_unlocked_nested_authority(payload):
        return False
    if set(payload.keys()) != _REPORT_KEYS:
        return False
    if (
        payload["schema"] != SHADOW_BUNDLE_SCHEMA
        or type(payload["disclaimer"]) is not str
        or not payload["disclaimer"]
        or payload["shadow_only"] is not True
        or payload["unsigned_only"] is not True
        or payload["raw_signed_tx_present"] is not False
        or payload["broadcast_attempted"] is not False
        or type(payload["rpc_cost_usd_micros"]) is not int
        or payload["rpc_cost_usd_micros"] != 0
        or any(payload[flag] is not False for flag in _AUTHORITY_FLAG_KEYS)
    ):
        return False

    digest = payload["report_sha256"]
    if not _is_sha256(digest):
        return False
    body = {k: v for k, v in payload.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != digest:
        return False

    # 1. block_binding
    blk = payload["block_binding"]
    if not isinstance(blk, Mapping) or set(blk.keys()) != _BLOCK_BINDING_KEYS:
        return False
    if (
        blk["chain_id"] != MAINNET_CHAIN_ID
        or not _is_pos_int(blk["block_number"])
        or not _is_hash32(blk["block_hash"])
        or blk["same_block_verified"] is not True
        or (blk["block_timestamp"] is not None and not _is_pos_int(blk["block_timestamp"]))
        or not _is_pos_int(blk["reference_timestamp"])
        or blk["timestamp_source"] not in VALID_TIMESTAMP_SOURCES
        or type(blk["deadline_offset_s"]) is not int
        or not (MIN_DEADLINE_OFFSET_S <= blk["deadline_offset_s"] <= MAX_DEADLINE_OFFSET_S)
        or type(blk["deadline"]) is not int
        or blk["deadline"] != blk["reference_timestamp"] + blk["deadline_offset_s"]
        or blk["deadline"] > _UINT64_MAX
        or (
            blk["pinned_base_fee_wei"] is not None
            and not _is_nonneg_int(blk["pinned_base_fee_wei"])
        )
        or not _is_nonneg_int(blk["effective_base_fee_wei"])
        or blk["base_fee_source"] not in VALID_BASE_FEE_SOURCES
        or not _is_pos_int(blk["exchange_rate_wad"])
        or type(blk["exchange_rate_overridden"]) is not bool
    ):
        return False
    if (
        blk["base_fee_source"] == BASE_FEE_SOURCE_PINNED_HEADER
        and blk["effective_base_fee_wei"] != blk["pinned_base_fee_wei"]
    ):
        return False

    # 2. parameters
    params = payload["parameters"]
    if not isinstance(params, Mapping):
        return False
    param_keys = set(params.keys())
    if param_keys not in _VALID_PARAMETERS_KEY_SETS:
        return False
    dynamic_tick_gas = "ekubo_per_crossed_tick_gas" in params
    has_min_dual_leg = "min_dual_leg_reth_wei" in params
    ek_tick_gas = 0
    ws_tick_gas = 0
    if dynamic_tick_gas:
        raw_ek_tg = params["ekubo_per_crossed_tick_gas"]
        raw_ws_tg = params["wsteth_per_crossed_tick_gas"]
        if (
            type(raw_ek_tg) is not int
            or not (0 <= raw_ek_tg <= MAX_PER_CROSSED_TICK_GAS)
            or type(raw_ws_tg) is not int
            or not (0 <= raw_ws_tg <= MAX_PER_CROSSED_TICK_GAS)
            or (raw_ek_tg == 0 and raw_ws_tg == 0)
        ):
            return False
        ek_tick_gas = raw_ek_tg
        ws_tick_gas = raw_ws_tg
    min_dual_leg = 0
    if has_min_dual_leg:
        raw_min_leg = params["min_dual_leg_reth_wei"]
        if type(raw_min_leg) is not int or not (1 <= raw_min_leg <= MAX_MIN_DUAL_LEG_RETH_WEI):
            return False
        min_dual_leg = raw_min_leg
    raw_exec = params["executor_address"]
    if type(raw_exec) is not str:
        return False
    try:
        norm_exec = normalize_address(raw_exec)
    except ValueError:
        return False
    if norm_exec != raw_exec or norm_exec == ZERO_ADDRESS:
        return False
    if (
        not _is_pos_int(params["surge_deposit_eth_wei"])
        or params["base_fee_wei"] != blk["effective_base_fee_wei"]
        or type(params["executor_shadow_placeholder"]) is not bool
        or params["executor_shadow_placeholder"] != (norm_exec == DEFAULT_SHADOW_EXECUTOR_ADDRESS)
        or params["deadline_offset_s"] != blk["deadline_offset_s"]
        or type(params["slippage_bps"]) is not int
        or not (MIN_SLIPPAGE_BPS <= params["slippage_bps"] <= MAX_SLIPPAGE_BPS)
        or type(params["bribe_share_bps"]) is not int
        or not (0 <= params["bribe_share_bps"] <= BPS_SCALE)
        or type(params["split_grid_steps"]) is not int
        or not (MIN_SPLIT_GRID_STEPS <= params["split_grid_steps"] <= MAX_SPLIT_GRID_STEPS)
        or not _is_pos_int(params["min_net_profit_wei"])
        or not _is_pos_int(params["ekubo_0d_gas"])
        or params["ekubo_0d_gas"] < MIN_TX_GAS
        or not _is_pos_int(params["wsteth_two_hop_0d_gas"])
        or params["wsteth_two_hop_0d_gas"] < MIN_TX_GAS
        or not _is_pos_int(params["sequential_2tx_gas"])
        or params["sequential_2tx_gas"] < 2 * MIN_TX_GAS
        or (
            params["single_tx_best_net_profit_wei"] is not None
            and type(params["single_tx_best_net_profit_wei"]) is not int
        )
        or type(params["single_tx_incumbent_route"]) is not str
        or not params["single_tx_incumbent_route"]
    ):
        return False

    # 3. plan (independent canonical plan_sha256 & consistency verification)
    plan = payload["plan"]
    if not isinstance(plan, Mapping):
        return False
    if (
        plan.get("schema") != DUAL_DEEP_2TX_PLAN_SCHEMA
        or plan.get("shadow_only") is not True
        or any(plan.get(flag) is not False for flag in _AUTHORITY_FLAG_KEYS)
        or plan.get("anti_self_bid_passed") is not True
        or plan.get("surge_deposit_eth_wei") != params["surge_deposit_eth_wei"]
        or plan.get("base_fee_wei") != params["base_fee_wei"]
        or not _is_sha256(plan.get("plan_sha256"))
        or not _is_sha256(plan.get("rust_result_sha256"))
    ):
        return False
    plan_body = {k: v for k, v in plan.items() if k != "plan_sha256"}
    if sha256_hex(canonical_json(plan_body)) != plan["plan_sha256"]:
        return False
    selected_plan = plan.get("selected_plan")
    if type(selected_plan) is not str or not selected_plan:
        return False
    if not _is_nonneg_int(plan.get("policy_max_bribe_wei")):
        return False
    if min_dual_leg > 0:
        if selected_plan == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
            plan_ek_reth = plan.get("ekubo_reth_wei")
            plan_ws_reth = plan.get("wsteth_reth_wei")
            if (
                type(plan_ek_reth) is not int
                or type(plan_ws_reth) is not int
                or plan_ek_reth < min_dual_leg
                or plan_ws_reth < min_dual_leg
            ):
                return False
        if plan.get("dual_2tx_feasible") is True:
            dual_ek_reth = plan.get("dual_2tx_ekubo_reth_wei")
            dual_ws_reth = plan.get("dual_2tx_wsteth_reth_wei")
            if (
                type(dual_ek_reth) is not int
                or type(dual_ws_reth) is not int
                or dual_ek_reth < min_dual_leg
                or dual_ws_reth < min_dual_leg
            ):
                return False

    # 4. provenance
    prov = payload["provenance"]
    if not isinstance(prov, Mapping) or set(prov.keys()) != _PROVENANCE_KEYS:
        return False
    if (
        prov["capture_mode"] not in VALID_CAPTURE_MODES
        or not _is_nonneg_int(prov["capture_requests_used"])
        or (prov["capture_mode"] == CAPTURE_MODE_OFFLINE and prov["capture_requests_used"] != 0)
        or (
            prov["capture_rpc_url_redacted"] is not None
            and (
                type(prov["capture_rpc_url_redacted"]) is not str
                or not prov["capture_rpc_url_redacted"]
            )
        )
        or prov["cl_probe_schema"] != CL_PROBE_SCHEMA
        or not _is_sha256(prov["cl_probe_report_sha256"])
        or not _is_opt_sha256(prov["cl_probe_file_sha256"])
        or prov["wsteth_pools_schema"] != WSTETH_POOLS_SNAPSHOT_SCHEMA
        or not _is_sha256(prov["wsteth_pools_report_sha256"])
        or not _is_opt_sha256(prov["wsteth_pools_file_sha256"])
        or not _is_opt_sha256(prov["osaka_whale_drill_report_sha256"])
        or not _is_opt_sha256(prov["osaka_whale_drill_file_sha256"])
        or (
            (prov["osaka_whale_drill_schema"] is None)
            != (prov["osaka_whale_drill_report_sha256"] is None)
        )
        or (
            prov["osaka_whale_drill_schema"] is not None
            and prov["osaka_whale_drill_schema"] != OSAKA_WHALE_DRILL_SCHEMA
        )
        or prov["compute_backend"] not in VALID_COMPUTE_BACKENDS
        or type(prov["rust_kernel_used"]) is not bool
        or prov["rust_kernel_used"] != (prov["compute_backend"] == COMPUTE_BACKEND_RUST)
        or type(prov["python_parity_verified"]) is not bool
        or prov["rust_result_sha256"] != plan["rust_result_sha256"]
        or prov["plan_sha256"] != plan["plan_sha256"]
    ):
        return False

    # 5. anti_self_bid_ledger
    ledger = payload["anti_self_bid_ledger"]
    if not isinstance(ledger, Mapping) or set(ledger.keys()) != _LEDGER_KEYS:
        return False
    tx1_pools = ledger["tx1_pools"]
    tx2_pools = ledger["tx2_pools"]
    if (
        ledger["disjoint_pools_verified"] is not True
        or tx1_pools != [EKUBO_ETH_RETH_POOL_ID]
        or not isinstance(tx2_pools, list)
        or len(tx2_pools) != 2
        or tx2_pools[0] != EKUBO_ETH_WSTETH_POOL_ID
        or tx2_pools[1] not in CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS
        or set(tx1_pools) & set(tx2_pools)
        or ledger["pool_intersection_count"] != 0
        or type(ledger["pool_intersection_count"]) is not int
        or ledger["pool_intersection"] != []
        or ledger["anti_self_bid_passed"] is not True
        or ledger["self_bid_collisions_admitted"] != 0
        or type(ledger["self_bid_collisions_admitted"]) is not int
        or any(ledger[flag] is not False for flag in _AUTHORITY_FLAG_KEYS)
    ):
        return False

    disjoint_adm = ledger["disjoint_leg_admission"]
    if (
        not isinstance(disjoint_adm, Mapping)
        or set(disjoint_adm.keys()) != _DISJOINT_ADMISSION_KEYS
    ):
        return False
    disjoint_sum = disjoint_adm["ledger_summary"]
    if (
        not isinstance(disjoint_sum, Mapping)
        or disjoint_sum.get("self_bid_collisions_admitted") != 0
        or type(disjoint_sum.get("self_bid_collisions_admitted")) is not int
        or disjoint_adm["conflicting_pool_ids"] != []
        or disjoint_adm["applicable"] is not (selected_plan == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX)
    ):
        return False

    dom = ledger["incumbent_dominance_check"]
    if not isinstance(dom, Mapping) or set(dom.keys()) != _DOMINANCE_CHECK_KEYS:
        return False
    dom_sum = dom["ledger_summary"]
    if (
        not isinstance(dom_sum, Mapping)
        or dom_sum.get("self_bid_collisions_admitted") != 0
        or type(dom_sum.get("self_bid_collisions_admitted")) is not int
        or dom["active_winner_route"] != selected_plan
        or dom["incumbent_route"] != plan["incumbent_single_tx_route"]
        or dom["incumbent_net_profit_wei"] != plan["incumbent_single_tx_net_profit_wei"]
        or dom["challenger_net_profit_wei"] != plan["dual_2tx_net_profit_wei"]
        or type(dom["locked_submitted"]) is not bool
        or dom["locked_submitted"] != (selected_plan != WINNER_NONE_PROFITABLE)
    ):
        return False

    # 6. shadow_bundle & full calldata decode/re-encode verification
    bundle = payload["shadow_bundle"]
    if not isinstance(bundle, Mapping):
        return False
    bundle_keys = set(bundle.keys())
    if selected_plan == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
        if bundle_keys not in _VALID_DUAL_SHADOW_BUNDLE_KEY_SETS:
            return False
    elif bundle_keys != _SHADOW_BUNDLE_KEYS:
        return False
    if (
        bundle["selected_plan"] != selected_plan
        or bundle["executor_address"] != norm_exec
        or bundle["executor_shadow_placeholder"] != params["executor_shadow_placeholder"]
        or bundle["deadline"] != blk["deadline"]
        or bundle["slippage_bps"] != params["slippage_bps"]
        or bundle["bribe_allocation_policy"] not in VALID_BRIBE_POLICIES
        or bundle["policy_max_bribe_wei"] != plan["policy_max_bribe_wei"]
        or bundle["unsigned_only"] is not True
        or bundle["raw_signed_tx_present"] is not False
        or bundle["broadcast_attempted"] is not False
        or bundle["shadow_only"] is not True
        or any(bundle[flag] is not False for flag in _AUTHORITY_FLAG_KEYS)
    ):
        return False

    txs = bundle["transactions"]
    if (
        not isinstance(txs, list)
        or type(bundle["tx_count"]) is not int
        or len(txs) != bundle["tx_count"]
    ):
        return False

    if selected_plan == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
        if (
            bundle["tx_count"] != 2
            or bundle["skip_reason"] is not None
            or bundle["bribe_allocation_policy"]
            not in (BRIBE_POLICY_TX2_FULL, BRIBE_POLICY_TX2_SOLVENT_SPLIT)
            or bundle["total_calldata_bytes"] != DUAL_2TX_TOTAL_CALLDATA_BYTES
            or not _is_pos_int(bundle["total_estimated_gas"])
        ):
            return False
        if not _verify_ekubo_tx(
            txs[0],
            expected_index=0,
            expected_nonce_offset=0,
            expected_executor=norm_exec,
            expected_reth=plan["ekubo_reth_wei"],
            expected_deadline=blk["deadline"],
            expected_slippage_bps=params["slippage_bps"],
            expected_rate=blk["exchange_rate_wad"],
            base_gas=params["ekubo_0d_gas"],
            per_crossed_tick_gas=ek_tick_gas,
        ):
            return False
        if not _verify_wsteth_tx(
            txs[1],
            expected_index=1,
            expected_nonce_offset=1,
            expected_executor=norm_exec,
            expected_reth=plan["wsteth_reth_wei"],
            expected_deadline=blk["deadline"],
            expected_slippage_bps=params["slippage_bps"],
            expected_rate=blk["exchange_rate_wad"],
            base_gas=params["wsteth_two_hop_0d_gas"],
            per_crossed_tick_gas=ws_tick_gas,
            expected_tx2_pools=tx2_pools,
        ):
            return False
        expected_total_gas = (
            params["sequential_2tx_gas"]
            + (txs[0]["estimated_gas"] - params["ekubo_0d_gas"])
            + (txs[1]["estimated_gas"] - params["wsteth_two_hop_0d_gas"])
        )
        if bundle["total_estimated_gas"] != expected_total_gas:
            return False
        if bundle["bribe_allocation_policy"] == BRIBE_POLICY_TX2_FULL and txs[0]["bribe_wei"] != 0:
            return False
        if txs[0]["bribe_wei"] + txs[1]["bribe_wei"] != bundle["policy_max_bribe_wei"]:
            return False
        if "bribe_concentration_policy" in bundle and not _verify_bribe_concentration_policy(
            bundle["bribe_concentration_policy"],
            bundle=bundle,
            tx1=txs[0],
            tx2=txs[1],
            base_fee_wei=params["base_fee_wei"],
        ):
            return False
        if "pbs_bundle_spec" in bundle:
            pbs_spec = bundle["pbs_bundle_spec"]
            if not verify_unsigned_sequential_2tx_pbs_bundle_spec(pbs_spec):
                return False
            if (
                pbs_spec["chain_id"] != blk["chain_id"]
                or pbs_spec["state_block_number"] != blk["block_number"]
                or pbs_spec["target_block_number"] != blk["block_number"] + 1
                or pbs_spec["timestamp"] != blk["reference_timestamp"]
                or pbs_spec["tx1_calldata_sha256"] != txs[0]["calldata_sha256"]
                or pbs_spec["tx2_calldata_sha256"] != txs[1]["calldata_sha256"]
                or pbs_spec["tx1_bribe_wei"] != txs[0]["bribe_wei"]
                or pbs_spec["tx2_bribe_wei"] != txs[1]["bribe_wei"]
                or pbs_spec["combined_bribe_wei"] != bundle["total_bribe_wei"]
            ):
                return False
    elif selected_plan == STRATEGY_EKUBO_DIRECT_ONLY:
        if (
            bundle["tx_count"] != 1
            or bundle["skip_reason"] is not None
            or bundle["bribe_allocation_policy"] != BRIBE_POLICY_SINGLE_TX
            or bundle["total_calldata_bytes"] != ATOMIC_EKUBO_PACKED_CALLDATA_BYTES
            or not _is_pos_int(bundle["total_estimated_gas"])
        ):
            return False
        if not _verify_ekubo_tx(
            txs[0],
            expected_index=0,
            expected_nonce_offset=0,
            expected_executor=norm_exec,
            expected_reth=plan["ekubo_reth_wei"],
            expected_deadline=blk["deadline"],
            expected_slippage_bps=params["slippage_bps"],
            expected_rate=blk["exchange_rate_wad"],
            base_gas=params["ekubo_0d_gas"],
            per_crossed_tick_gas=ek_tick_gas,
        ):
            return False
        if bundle["total_estimated_gas"] != txs[0]["estimated_gas"]:
            return False
        if txs[0]["bribe_wei"] != bundle["policy_max_bribe_wei"]:
            return False
    elif selected_plan == STRATEGY_WSTETH_TWO_HOP_ONLY:
        if (
            bundle["tx_count"] != 1
            or bundle["skip_reason"] is not None
            or bundle["bribe_allocation_policy"] != BRIBE_POLICY_SINGLE_TX
            or bundle["total_calldata_bytes"] != ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES
            or not _is_pos_int(bundle["total_estimated_gas"])
        ):
            return False
        if not _verify_wsteth_tx(
            txs[0],
            expected_index=0,
            expected_nonce_offset=0,
            expected_executor=norm_exec,
            expected_reth=plan["wsteth_reth_wei"],
            expected_deadline=blk["deadline"],
            expected_slippage_bps=params["slippage_bps"],
            expected_rate=blk["exchange_rate_wad"],
            base_gas=params["wsteth_two_hop_0d_gas"],
            per_crossed_tick_gas=ws_tick_gas,
            expected_tx2_pools=tx2_pools,
        ):
            return False
        if bundle["total_estimated_gas"] != txs[0]["estimated_gas"]:
            return False
        if txs[0]["bribe_wei"] != bundle["policy_max_bribe_wei"]:
            return False
    else:
        if (
            bundle["tx_count"] != 0
            or txs != []
            or type(bundle["skip_reason"]) is not str
            or not bundle["skip_reason"]
            or bundle["bribe_allocation_policy"] != BRIBE_POLICY_NONE
            or bundle["total_calldata_bytes"] != 0
            or bundle["total_estimated_gas"] != 0
            or bundle["total_bribe_wei"] != 0
            or bundle["bundle_calldata_sha256"] is not None
        ):
            return False

    if (
        bundle["total_bribe_wei"] != sum(int(tx["bribe_wei"]) for tx in txs)
        or bundle["total_reth_amount_wei"] != sum(int(tx["reth_amount_wei"]) for tx in txs)
        or bundle["total_quoted_eth_in_wei"] != sum(int(tx["quoted_eth_in_wei"]) for tx in txs)
        or bundle["total_max_eth_in_wei"] != sum(int(tx["max_eth_in_wei"]) for tx in txs)
        or bundle["total_eth_redeemed_wei"] != sum(int(tx["eth_redeemed_wei"]) for tx in txs)
        or bundle["total_calldata_bytes"] != sum(int(tx["calldata_bytes"]) for tx in txs)
    ):
        return False
    if txs:
        expected_bundle_sha = sha256_hex(canonical_json([tx["calldata_sha256"] for tx in txs]))
        if bundle["bundle_calldata_sha256"] != expected_bundle_sha:
            return False

        gas_cost_wei = bundle["total_estimated_gas"] * params["base_fee_wei"]
        if selected_plan == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
            joint_redeemed = (bundle["total_reth_amount_wei"] * blk["exchange_rate_wad"]) // WAD
            expected_net = joint_redeemed - bundle["total_quoted_eth_in_wei"] - gas_cost_wei
            if (
                plan.get("selected_net_profit_wei") != expected_net
                or plan.get("dual_2tx_net_profit_wei") != expected_net
                or expected_net < params["min_net_profit_wei"]
            ):
                return False
        else:
            expected_net = (
                bundle["total_eth_redeemed_wei"] - bundle["total_quoted_eth_in_wei"] - gas_cost_wei
            )
            if (
                plan.get("selected_net_profit_wei") != expected_net
                or plan.get("incumbent_single_tx_net_profit_wei") != expected_net
                or expected_net < params["min_net_profit_wei"]
            ):
                return False
        expected_bribe = min(
            max(0, expected_net - params["min_net_profit_wei"]),
            (expected_net * params["bribe_share_bps"]) // BPS_SCALE,
        )
        if plan["policy_max_bribe_wei"] != expected_bribe:
            return False

    # 7. telemetry
    tel = payload["telemetry"]
    if not isinstance(tel, Mapping) or set(tel.keys()) != _TELEMETRY_KEYS:
        return False
    if any(not _is_nonneg_int(tel[key]) for key in _TELEMETRY_KEYS):
        return False
    return bool(
        tel["total_compute_us"]
        >= tel["rust_plan_us"] + tel["calldata_encode_us"] + tel["ledger_admit_us"]
    )


# ---------------------------------------------------------------------------
# Deterministic zero-float Markdown renderer
# ---------------------------------------------------------------------------


def _fmt_scaled_int(value: int, decimals: int, frac_digits: int) -> str:
    sign = "-" if value < 0 else ""
    magnitude = abs(value)
    scale: int = 10**decimals
    whole, rem = divmod(magnitude, scale)
    frac_full = f"{rem:0{decimals}d}"
    return f"{sign}{whole:,}.{frac_full[:frac_digits]}"


def _fmt_eth(wei: int) -> str:
    return _fmt_scaled_int(wei, 18, 6)


def _fmt_gwei(wei: int) -> str:
    return _fmt_scaled_int(wei, 9, 4)


def _fmt_bps_pct(bps: int) -> str:
    whole, rem = divmod(bps, 100)
    return f"{whole}.{rem:02d}%"


def render_dual_deep_2tx_shadow_bundle_markdown(report: Mapping[str, Any]) -> str:
    """Render a deterministic, zero-float Markdown summary of a verified shadow bundle report."""
    if not verify_dual_deep_2tx_shadow_bundle_report(report):
        raise ValueError("refusing to render unverified dual-deep 2-tx shadow bundle report")

    blk = report["block_binding"]
    prov = report["provenance"]
    params = report["parameters"]
    plan = report["plan"]
    ledger = report["anti_self_bid_ledger"]
    bundle = report["shadow_bundle"]
    tel = report["telemetry"]

    lines: list[str] = [
        "# Single-Block Disjoint Dual-Deep 2-tx Shadow Bundle Report",
        "",
        (
            "> Read-only shadow bundle (`shadow_only=true`, `unsigned_only=true`, "
            "`raw_signed_tx_present=false`, `broadcast_attempted=false`, "
            "`execution_eligible=false`, `release_permitted=false`, "
            "`promotion_evaluated=false`, `counts_toward_direct_5bps_gate=false`, "
            "`rpc_cost_usd_micros=0`)."
        ),
        "",
        "## 1. Same-Block Provenance & Telemetry",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Schema | `{report['schema']}` |",
        f"| Report SHA-256 | `{report['report_sha256']}` |",
        f"| Pinned Block | `{blk['block_number']:,}` (`{blk['block_hash']}`) |",
        f"| Same-Block Verified | `{blk['same_block_verified']}` |",
        (
            f"| Effective Base Fee | `{_fmt_gwei(blk['effective_base_fee_wei'])} gwei` "
            f"(`{blk['base_fee_source']}`) |"
        ),
        (
            f"| rETH Exchange Rate | `{_fmt_eth(blk['exchange_rate_wad'])} ETH/rETH` "
            f"(`{blk['exchange_rate_wad']}` WAD) |"
        ),
        (
            f"| Deadline | `{blk['deadline']}` "
            f"(`ref={blk['reference_timestamp']} + {blk['deadline_offset_s']}s`, "
            f"`{blk['timestamp_source']}`) |"
        ),
        (
            f"| Capture Mode / Calls | `{prov['capture_mode']}` "
            f"(`{prov['capture_requests_used']}` free RPC calls, `USD 0`) |"
        ),
        (
            f"| Compute Backend | `{prov['compute_backend']}` "
            f"(`rust_kernel_used={prov['rust_kernel_used']}`, "
            f"`python_parity_verified={prov['python_parity_verified']}`) |"
        ),
        (
            f"| Timings (us) | `rust_plan={tel['rust_plan_us']}`, "
            f"`ledger_admit={tel['ledger_admit_us']}`, "
            f"`calldata_encode={tel['calldata_encode_us']}`, "
            f"`total={tel['total_compute_us']}` |"
        ),
        "",
        "## 2. Plan Selection & Anti-Self-Bid Audit",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Surge Deposit | `{_fmt_eth(params['surge_deposit_eth_wei'])} ETH` |",
        *(
            (
                (
                    f"| Min Dual-Leg Floor | `{_fmt_eth(params['min_dual_leg_reth_wei'])} rETH` "
                    f"(`{params['min_dual_leg_reth_wei']}` wei) |"
                ),
            )
            if "min_dual_leg_reth_wei" in params
            else ()
        ),
        f"| Selected Plan | `{plan['selected_plan']}` (`tx_count={bundle['tx_count']}`) |",
        f"| Selected Net Profit | `{_fmt_eth(plan['selected_net_profit_wei'])} ETH` |",
        f"| Policy Max Bribe | `{_fmt_eth(plan['policy_max_bribe_wei'])} ETH` |",
        (
            f"| Split Share (Ekubo / wstETH) | "
            f"`{_fmt_bps_pct(plan['ekubo_share_bps'])}` / "
            f"`{_fmt_bps_pct(plan['wsteth_share_bps'])}` |"
        ),
        (
            f"| Dual 2-tx Gain vs Incumbent | "
            f"`{_fmt_eth(plan['dual_2tx_gain_vs_incumbent_wei'])} ETH` "
            f"(`incumbent={plan['incumbent_single_tx_route']}`) |"
        ),
        f"| Anti-Self-Bid Reason | `{plan['anti_self_bid_reason']}` |",
        (
            f"| Disjoint Pools Verified | `{ledger['disjoint_pools_verified']}` "
            f"(`intersection_count={ledger['pool_intersection_count']}`) |"
        ),
        f"| `tx1` Pools | `{', '.join(ledger['tx1_pools'])}` |",
        f"| `tx2` Pools | `{', '.join(ledger['tx2_pools'])}` |",
        (f"| Self-Bid Collisions Admitted | `{ledger['self_bid_collisions_admitted']}` |"),
        "",
        "## 3. Unsigned Packed Shadow Bundle",
        "",
        "| Field | Value |",
        "| --- | --- |",
        (
            f"| Executor Target | `{bundle['executor_address']}` "
            f"(`shadow_placeholder={bundle['executor_shadow_placeholder']}`) |"
        ),
        f"| Bribe Allocation Policy | `{bundle['bribe_allocation_policy']}` |",
        *(
            (
                (
                    f"| Final-Tx Bribe Concentration | "
                    f"`{bundle['bribe_concentration_policy']['mode']}` "
                    f"(`tx1="
                    f"{_fmt_eth(bundle['bribe_concentration_policy']['tx1_bribe_wei'])} ETH`, "
                    f"`tx2="
                    f"{_fmt_eth(bundle['bribe_concentration_policy']['tx2_bribe_wei'])} ETH`, "
                    f"`tx2_headroom="
                    f"{_fmt_eth(bundle['bribe_concentration_policy']['tx2_max_bribe_headroom_wei'])}"
                    f" ETH`, "
                    f"`final_share="
                    f"{_fmt_bps_pct(bundle['bribe_concentration_policy']['final_tx_bribe_share_bps'])}"
                    f"`, "
                    f"`fully_concentrated="
                    f"{bundle['bribe_concentration_policy']['fully_concentrated_on_final_tx']}"
                    f"`) |"
                ),
            )
            if "bribe_concentration_policy" in bundle
            else ()
        ),
        f"| Total Bribe | `{_fmt_eth(bundle['total_bribe_wei'])} ETH` |",
        *(
            (
                (
                    f"| Dynamic Cross-Tick Gas Calibration | "
                    f"Ekubo `+{params['ekubo_per_crossed_tick_gas']:,} gas/tick`, "
                    f"wstETH `+{params['wsteth_per_crossed_tick_gas']:,} gas/tick` |"
                ),
                (
                    f"| Total Estimated Gas | `{bundle['total_estimated_gas']:,}` "
                    f"(base 2-tx `{params['sequential_2tx_gas']:,}`) |"
                ),
            )
            if "ekubo_per_crossed_tick_gas" in params
            else ()
        ),
        f"| Total Calldata Bytes | `{bundle['total_calldata_bytes']} B` |",
        f"| Bundle Calldata SHA-256 | `{bundle['bundle_calldata_sha256']}` |",
        *(
            (
                (
                    f"| PBS Bundle Spec (Non-Splitting) | "
                    f"`{bundle['pbs_bundle_spec']['schema']}` "
                    f"(`spec_sha256={bundle['pbs_bundle_spec']['spec_sha256'][:16]}...`, "
                    f"`revertingTxHashes=[]`, `droppingTxHashes=[]`, "
                    f"`canRevert=[False, False]`, "
                    f"`{bundle['pbs_bundle_spec']['builder_refund_alignment_note']}`) |"
                ),
            )
            if "pbs_bundle_spec" in bundle
            else ()
        ),
        f"| Skip Reason | `{bundle['skip_reason']}` |",
        "",
    ]

    if bundle["transactions"]:
        lines.extend(
            [
                (
                    "| Nonce Offset | Entrypoint | Selector | Calldata | rETH Amount | "
                    "Max ETH In | Bribe | Min Net After Bribe | Calldata SHA-256 |"
                ),
                "| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | --- |",
            ]
        )
        lines.extend(
            f"| `{tx['nonce_offset']}` | `{tx['entrypoint']}` | `{tx['selector_hex']}` | "
            f"`{tx['calldata_bytes']} B` | `{_fmt_eth(tx['reth_amount_wei'])} rETH` | "
            f"`{_fmt_eth(tx['max_eth_in_wei'])} ETH` | `{_fmt_eth(tx['bribe_wei'])} ETH` | "
            f"`{_fmt_eth(tx['min_net_eth_after_bribe_wei'])} ETH` | "
            f"`{tx['calldata_sha256'][:16]}...` |"
            for tx in bundle["transactions"]
        )
        lines.append("")

    return "\n".join(lines) + "\n"


__all__ = [
    "BASE_FEE_SOURCE_EXPLICIT",
    "BASE_FEE_SOURCE_PINNED_HEADER",
    "BRIBE_CONCENTRATION_MODE_FINAL_TX",
    "BRIBE_POLICY_NONE",
    "BRIBE_POLICY_SINGLE_TX",
    "BRIBE_POLICY_TX2_FULL",
    "BRIBE_POLICY_TX2_SOLVENT_SPLIT",
    "CAPTURE_MODE_LIVE_MULTICALL3",
    "CAPTURE_MODE_OFFLINE",
    "COMPUTE_BACKEND_PYTHON_FALLBACK",
    "COMPUTE_BACKEND_RUST",
    "DEFAULT_DEADLINE_OFFSET_S",
    "DEFAULT_EKUBO_SQRT_RATIO_LIMIT",
    "DEFAULT_SHADOW_EXECUTOR_ADDRESS",
    "DEFAULT_SLIPPAGE_BPS",
    "DEFAULT_SURGE_DEPOSIT_ETH_WEI",
    "DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96",
    "DISCLAIMER",
    "DUAL_2TX_TOTAL_CALLDATA_BYTES",
    "EKUBO_ETH_RETH_POOL_CONFIG",
    "EKUBO_ETH_RETH_POOL_CONFIG_INT",
    "EKUBO_ETH_RETH_TICK_SPACING",
    "EKUBO_PACKED_SELECTOR_HEX",
    "MAX_DEADLINE_OFFSET_S",
    "MAX_SLIPPAGE_BPS",
    "MIN_DEADLINE_OFFSET_S",
    "MIN_SLIPPAGE_BPS",
    "SHADOW_BUNDLE_SCHEMA",
    "TIMESTAMP_SOURCE_EXPLICIT",
    "TIMESTAMP_SOURCE_PINNED_HEADER",
    "TIMESTAMP_SOURCE_SYNTHETIC_BLOCK",
    "VALID_BRIBE_POLICIES",
    "VALID_CAPTURE_MODES",
    "VALID_COMPUTE_BACKENDS",
    "WSTETH_PACKED_SELECTOR_HEX",
    "build_dual_deep_2tx_shadow_bundle",
    "decode_atomic_ekubo_packed_calldata",
    "decode_atomic_wsteth_two_hop_packed_calldata",
    "render_dual_deep_2tx_shadow_bundle_markdown",
    "verify_dual_deep_2tx_shadow_bundle_report",
]
