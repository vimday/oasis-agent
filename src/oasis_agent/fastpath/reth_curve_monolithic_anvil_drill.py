"""Monolithic Single-Tx ``ekubo_wsteth_curve_2hop`` (``0xbb890557``) Osaka Anvil Drill Engine.

Pure-integer, 0-RPC core engine, ABI/calldata/log codecs, EIP-170/EIP-3860 artifact verifier,
0-RPC calibrated gas backfill sensitivity matrix (with optional Wave 64/65
``oasis.reth-tri-deep-fluid-disjoint.v1`` ranking cell-flip check), fail-closed report verifier,
and zero-float Markdown renderer (``schema = "oasis.reth-curve-monolithic-anvil-drill.v1"``).

What this engine calibrates and proves:
1. **Real Single-Tx Monolithic EVM Execution on Local Loopback Osaka Anvil**:
   - Inspects the compiled Foundry ``OasisAtomicRethBurnExecutor`` artifact, verifying EIP-170
     runtime (``<= 24,576 B``) and EIP-3860 creation (``<= 49,152 B``) bounds and recording exact
     ``runtime_bytecode_bytes``, ``remaining_eip170_margin_bytes``, and
     ``runtime_bytecode_keccak256``.
   - Evaluates single-transaction ``146 B`` tight-packed ``0xbb890557`` executions
     (``Ekubo ETH -> wstETH -> Curve wstETH -> rETH -> RocketTokenRETH.burn -> Ekubo settle``)
     across ``DEFAULT_MONOLITHIC_DRILL_SIZES_ETH = (1, 5, 10, 24, 28, 40)`` ETH with ZERO price
     subsidy (``synthetic_price_subsidy_applied: False``; sizes where Curve slippage pushes
     ``burn_eth_value < eth_flash_in`` cleanly record ``executed: False``).
   - Verifies end-to-end 0-wei accounting for every executed size:
     - exact ``146 B`` ``0xbb890557`` wire encoding + EIP-2028/EIP-7623 calldata metrics,
     - exact single ``TokensBurned`` event matching ``rethBurned`` return value,
     - 0-wei / 1 bps ``rethBurned`` parity against independent pre-tx
       ``Curve.get_dy(0, 1, actual_wsteth_out)``,
     - 0-wei ``rETH.burn`` ETH redemption parity against ``RocketTokenRETH.getEthValue``,
     - 0-wei builder ``block.coinbase`` bribe delivery & 0-wei executor ETH profit delta,
     - exact post-tx zero allowance & zero residual token balances
       (``wstETH.allowance(executor, curvePool) == 0``,
       ``wstETH.balanceOf(executor) == 0``, ``rETH.balanceOf(executor) == 0``), and
     - conservative offline ``CurveLadderOracle`` lower bound when ``curve_venues_reference`` is
       attached.
   - Compares measured monolithic ``gasUsed`` against Wave 66 standalone dual-tx peak
     (``491,974`` gas), Wave 66 calibrated standalone base (``495,000`` gas), and Wave 63-65
     conservative ``470,000`` gas assumption, computing ``recommended_monolithic_tx_base_gas``
     (rounded up to a ``5,000``-gas step after adding a ``5,000``-gas safety buffer),
     ``gas_savings_vs_standalone_495k``, and objective ``gas_verdict``.

2. **0-RPC Calibrated Gas Backfill Sensitivity Engine**:
   - Computes an exact pure-integer matrix across
     ``sizes_eth = (16, 28, 40, 56, 80, 112)`` x
     ``base_fees_gwei_hundredths = (5, 10, 25, 50, 100, 200)`` (``0.05..2.00 Gwei``) comparing
     ``470,000``, ``495,000``, and ``recommended_monolithic_tx_base_gas`` in exact wei and bps.
   - Optionally ingests a fail-closed verified ``oasis.reth-tri-deep-fluid-disjoint.v1`` report to
     re-evaluate every ``(surge, base_fee)`` cell under ``recommended_monolithic_tx_base_gas``
     and prove how many cells flip (e.g. ``0/30``) in Candidate C vs Incumbent A / Candidate D
     rankings and whether the EIP-170 architecture verdict stays unchanged.

Hard safety invariants:
- Local loopback fork & offline observation ONLY: ZERO private keys, ZERO signing, ZERO mainnet
  broadcasts, ZERO paid RPC (``rpc_cost_usd_micros: 0``), ZERO ``.env`` reads, ZERO network
  imports in this core engine.
- Explicitly discloses ``real_state_only: False`` and ``synthetic_fork_funding: True``.
- 100% pure Python ``int`` arithmetic (ZERO ``float``, ZERO ``assert``, ZERO true-division).
- Permanently locked non-authority flags everywhere:
  ``shadow_only: True``, ``observation_only: True``, ``local_fork_only: True``,
  ``rpc_cost_usd_micros: 0``, ``execution_eligible: False``, ``release_permitted: False``,
  ``promotion_evaluated: False``, ``counts_toward_direct_5bps_gate: False``.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode
from eth_hash.auto import keccak

from oasis_agent.fastpath.reth_curve_adapter_spec import (
    ATOMIC_EKUBO_WSTETH_CURVE_PACKED_CALLDATA_BYTES,
    ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR,
    ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR_HEX,
    DEFAULT_EXECUTOR_ARTIFACT_RELPATH,
    EIP170_LIMIT_BYTES,
    EIP3860_INITCODE_LIMIT_BYTES,
    INCUMBENT_EXECUTOR_CONTRACT_NAME,
    UINT128_MAX,
    EkuboWstethCurvePackedIntent,
    compute_calldata_gas_metrics,
    encode_packed_ekubo_wsteth_curve_calldata,
    measure_executor_bytecode_from_artifact,
)
from oasis_agent.fastpath.reth_curve_osaka_drill import (
    ANVIL_BACKEND_DOCKER,
    ANVIL_BACKEND_LOCAL,
    ANVIL_BACKEND_OFFLINE,
    CAPTURE_MODE_LIVE_OSAKA_FORK,
    CAPTURE_MODE_OFFLINE_FIXTURE,
    CURVE_COINS_RETH_INDEX,
    CURVE_COINS_WSTETH_INDEX,
    CURVE_POOL_KEY,
    DEFAULT_HARDFORK,
    MAX_DRILL_SIZE_ETH,
    MAX_DRILL_SIZES_LEN,
    MAX_RECEIPT_GAS_USED,
    MIN_DRILL_SIZES_LEN,
    MIN_RECEIPT_GAS_USED,
    PARITY_TOLERANCE_BPS,
    SUPPORTED_HARDFORKS,
    VALID_ANVIL_BACKENDS,
    VALID_CAPTURE_MODES,
    CurveVenuesReference,
    compute_parity_drift_bps,
    decode_address_return,
    decode_uint256_return,
    encode_curve_balances_calldata,
    encode_curve_coins_calldata,
    encode_curve_get_dy_calldata,
    encode_erc20_balance_of_calldata,
    encode_reth_get_eth_value_calldata,
    encode_reth_get_exchange_rate_calldata,
    encode_steth_per_token_calldata,
    extract_curve_venues_reference,
    parse_drill_sizes_eth_csv,
    validate_drill_sizes_eth,
    validate_loopback_rpc_url,
)
from oasis_agent.fastpath.reth_curve_venues import (
    BPS_SCALE,
    CHAIN_ID,
    CURVE_VENUES_PROBE_SCHEMA,
    CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
    MAX_SAFE_RESERVE_UTILIZATION_BPS,
    RETH_ADDRESS,
    UINT64_MAX,
    UINT256_MAX,
    WAD,
    WSTETH_ADDRESS,
    ZERO_ADDRESS,
    ZERO_HASH32,
    compute_wsteth_input_wei,
)
from oasis_agent.fastpath.reth_dual_deep_whale import MIN_TX_GAS
from oasis_agent.fastpath.reth_saturn_unlock_calendar import format_utc_timestamp
from oasis_agent.fastpath.reth_tri_deep_curve_eval import (
    CURVE_INTERPOLATION_MODE,
    DEFAULT_CURVE_WSTETH_TX_BASE_GAS,
    STRATEGY_CANDIDATE_B,
    WINNER_NONE_PROFITABLE,
    CurveLadderKnot,
    CurveLadderOracle,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_disjoint import (
    EVALUATED_STRATEGIES,
    STRATEGY_CANDIDATE_C,
    STRATEGY_CANDIDATE_D,
    STRATEGY_INCUMBENT_A,
    TRI_DEEP_FLUID_DISJOINT_SCHEMA,
    VALID_ARCHITECTURE_VERDICTS,
    VALID_BEST_STRATEGIES,
    compute_eip170_architecture_verdict,
    verify_reth_tri_deep_fluid_disjoint_report,
)
from oasis_agent.fastpath.reth_wsteth_quoter import EKUBO_ETH_WSTETH_POOL_CONFIG
from oasis_agent.models.common import canonical_json, sha256_hex

MONOLITHIC_DRILL_SCHEMA: Final[str] = "oasis.reth-curve-monolithic-anvil-drill.v1"
DRILL_SCHEMA: Final[str] = MONOLITHIC_DRILL_SCHEMA

DISCLAIMER: Final[str] = (
    "Local loopback Osaka Anvil Ethereum Mainnet-fork monolithic single-tx "
    "ekubo_wsteth_curve_2hop (0xbb890557) execution drill and 0-RPC calibrated gas backfill "
    "sensitivity engine only. Uses anvil_impersonateAccount and anvil_setBalance strictly on "
    "local 127.0.0.1 loopback forks (real_state_only: false, synthetic_fork_funding: true). "
    "Non-executable on mainnet: zero private keys, zero signing, zero broadcasts, zero paid RPC "
    "(rpc_cost_usd_micros: 0), and strictly excluded from the direct-pool 5 bps release gate."
)

# Canonical lowercase Ethereum Mainnet protocol addresses.
EKUBO_CORE_ADDRESS: Final[str] = "0x00000000000014aa86c5d3c41765bb24e11bd701"
UNIV4_POOL_MANAGER_ADDRESS: Final[str] = "0x000000000004444c5dc75cb358380d2e3de08a90"
MAX_INT128_U128: Final[int] = (1 << 127) - 1

# Deterministic ephemeral local-fork-only addresses (ZERO private keys; loopback Anvil ONLY).
DEFAULT_FORK_OWNER_ADDRESS: Final[str] = "0x1000000000000000000000000000000000000011"
DEFAULT_FORK_OPERATOR_ADDRESS: Final[str] = "0x1000000000000000000000000000000000000012"
DEFAULT_FORK_GUARDIAN_ADDRESS: Final[str] = "0x1000000000000000000000000000000000000013"
DEFAULT_FORK_TREASURY_ADDRESS: Final[str] = "0x1000000000000000000000000000000000000014"
DEFAULT_FORK_REVENUE_SINK_ADDRESS: Final[str] = "0x1000000000000000000000000000000000000015"
DEFAULT_FORK_COINBASE_ADDRESS: Final[str] = "0x1000000000000000000000000000000000000016"

# Dynamically computed Solidity/ERC-20/Curve/rETH 4-byte selectors & event topics.
SEL_SET_OPERATOR: Final[bytes] = keccak(b"setOperator(address,bool)")[:4]
SEL_SET_MAX_BRIBE_WEI: Final[bytes] = keccak(b"setMaxBribeWei(uint256)")[:4]
SEL_SET_APPROVED_EKUBO_TWOHOP_POOL: Final[bytes] = keccak(
    b"setApprovedEkuboTwoHopPool(address,bytes32,bool)"
)[:4]
SEL_SET_APPROVED_CURVE_POOL: Final[bytes] = keccak(
    b"setApprovedCurvePool(address,address,uint8,uint8)"
)[:4]
SEL_IS_OPERATOR: Final[bytes] = keccak(b"isOperator(address)")[:4]
SEL_MAX_BRIBE_WEI: Final[bytes] = keccak(b"maxBribeWei()")[:4]
SEL_APPROVED_EKUBO_TWOHOP_POOLS: Final[bytes] = keccak(b"approvedEkuboTwoHopPools(bytes32)")[:4]
SEL_APPROVED_CURVE_POOLS: Final[bytes] = keccak(b"approvedCurvePools(address)")[:4]
SEL_ERC20_ALLOWANCE: Final[bytes] = keccak(b"allowance(address,address)")[:4]

ERR_SEL_INSUFFICIENT_BURN_PROCEEDS_HEX: Final[str] = (
    "0x" + keccak(b"InsufficientBurnProceeds(uint256,uint256)")[:4].hex()
)
ERR_SEL_INSUFFICIENT_NET_ETH_AFTER_BRIBE_HEX: Final[str] = (
    "0x" + keccak(b"InsufficientNetEthAfterBribe(uint256,uint256,uint256)")[:4].hex()
)

TOPIC_ERC20_TRANSFER: Final[str] = "0x" + keccak(b"Transfer(address,address,uint256)").hex()
TOPIC_TOKENS_BURNED: Final[str] = (
    "0x" + keccak(b"TokensBurned(address,uint256,uint256,uint256)").hex()
)

CANONICAL_SELECTOR_HEX: Final[dict[str, str]] = {
    "packed_ekubo_wsteth_curve": ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR_HEX,
    "set_operator": "0x" + SEL_SET_OPERATOR.hex(),
    "set_max_bribe_wei": "0x" + SEL_SET_MAX_BRIBE_WEI.hex(),
    "set_approved_ekubo_twohop_pool": "0x" + SEL_SET_APPROVED_EKUBO_TWOHOP_POOL.hex(),
    "set_approved_curve_pool": "0x" + SEL_SET_APPROVED_CURVE_POOL.hex(),
    "is_operator": "0x" + SEL_IS_OPERATOR.hex(),
    "max_bribe_wei": "0x" + SEL_MAX_BRIBE_WEI.hex(),
    "approved_ekubo_twohop_pools": "0x" + SEL_APPROVED_EKUBO_TWOHOP_POOLS.hex(),
    "approved_curve_pools": "0x" + SEL_APPROVED_CURVE_POOLS.hex(),
    "erc20_allowance": "0x" + SEL_ERC20_ALLOWANCE.hex(),
}

# Canonical drill sizing, bribe, top-up, gas calibration & backfill constants.
DEFAULT_MONOLITHIC_DRILL_SIZES_ETH: Final[tuple[int, ...]] = (1, 5, 10, 24, 28, 40)
WAVE63_65_CONSERVATIVE_BASE_GAS: Final[int] = DEFAULT_CURVE_WSTETH_TX_BASE_GAS  # 470_000
WAVE66_STANDALONE_PEAK_GAS: Final[int] = 491_974
WAVE66_STANDALONE_CALIBRATED_BASE_GAS: Final[int] = 495_000
RECOMMENDED_GAS_SAFETY_BUFFER: Final[int] = 5_000
RECOMMENDED_GAS_STEP: Final[int] = 5_000

DEFAULT_EXECUTOR_MAX_BRIBE_WEI: Final[int] = 10 * WAD  # 10 ETH
DEFAULT_DRILL_COINBASE_BRIBE_WEI: Final[int] = 1_000_000_000_000_000  # 0.001 ETH
DEFAULT_BRIBE_MIN_GROSS_PROFIT_WEI: Final[int] = 2_000_000_000_000_000  # 0.002 ETH
DEFAULT_RETH_TOPUP_ETH_WEI: Final[int] = 1_000 * WAD  # 1,000 ETH local fork top-up
DEFAULT_DEADLINE_OFFSET_S: Final[int] = 3_600

# 0-RPC Calibrated Gas Backfill Sensitivity Engine defaults.
GWEI_HUNDREDTH_WEI: Final[int] = 10_000_000  # 0.01 Gwei = 10^7 wei
BPS_X100_SCALE: Final[int] = 1_000_000  # 100 * 10_000 (0.01 bps = 1 ppm)
DEFAULT_BACKFILL_SIZES_ETH: Final[tuple[int, ...]] = (16, 28, 40, 56, 80, 112)
DEFAULT_BACKFILL_BASE_FEES_GWEI_HUNDREDTHS: Final[tuple[int, ...]] = (5, 10, 25, 50, 100, 200)
MAX_BACKFILL_LEN: Final[int] = 32
MAX_BACKFILL_BASE_FEE_GWEI_HUNDREDTHS: Final[int] = 100_000  # 1,000.00 Gwei

# Gas calibration verdicts comparing monolithic single-tx against 470k & 495k benchmarks.
GAS_VERDICT_BEATS_470K: Final[str] = "monolithic_beats_470k_assumption"
GAS_VERDICT_WITHIN_470K_TO_495K: Final[str] = "monolithic_within_470k_to_495k"
GAS_VERDICT_EXCEEDS_495K: Final[str] = "monolithic_exceeds_495k"
VALID_GAS_VERDICTS: Final[frozenset[str]] = frozenset(
    {
        GAS_VERDICT_BEATS_470K,
        GAS_VERDICT_WITHIN_470K_TO_495K,
        GAS_VERDICT_EXCEEDS_495K,
    }
)

REVERT_REASON_CURVE_DEPTH_EXHAUSTED: Final[str] = "insufficient_burn_proceeds_curve_depth_exhausted"

# Deterministic strategy tie-break rank matching ``reth_tri_deep_fluid_disjoint``.
_STRATEGY_TIE_RANK: Final[dict[str, int]] = {
    STRATEGY_INCUMBENT_A: 4,
    STRATEGY_CANDIDATE_B: 3,
    STRATEGY_CANDIDATE_C: 2,
    STRATEGY_CANDIDATE_D: 1,
}

# Strict regex validators.
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_LOWER_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{40}$")
_LOWER_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_POS_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^[1-9][0-9]*$")
_SIGNED_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|-?[1-9][0-9]*)$")
_REDACTED_FORK_URL_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:https|http)://[A-Za-z0-9._:\[\]-]+(?:/<redacted>)?$"
)

# Exact fail-closed schema keysets.
_FALSE_AUTHORITY_KEYS: Final[tuple[str, ...]] = (
    "execution_eligible",
    "release_permitted",
    "promotion_evaluated",
    "counts_toward_direct_5bps_gate",
)
_TRUE_SHADOW_KEYS: Final[tuple[str, ...]] = (
    "shadow_only",
    "observation_only",
    "local_fork_only",
)

_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "disclaimer",
        "provenance",
        "executor_artifact",
        "parameters",
        "protocol_state",
        "curve_venues_reference",
        "size_drills",
        "summary",
        "gas_backfill_sensitivity",
        *_TRUE_SHADOW_KEYS,
        "rpc_cost_usd_micros",
        *_FALSE_AUTHORITY_KEYS,
        "report_sha256",
    }
)

_PROVENANCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "capture_mode",
        "anvil_backend",
        "hardfork",
        "chain_id",
        "fork_block_number",
        "fork_block_hash",
        "fork_parent_hash",
        "fork_block_timestamp",
        "fork_block_utc",
        "fork_base_fee_wei",
        "fork_url_redacted",
        "offline_fixture_file_sha256",
        "artifact_file_sha256",
        "ekubo_core_address",
        "univ4_pool_manager_address",
        "ekubo_eth_wsteth_pool_config",
        "ekubo_eth_wsteth_pool_id",
        "curve_pool_key",
        "curve_pool_address",
        "wsteth_address",
        "reth_address",
        "deployed_executor_address",
        "fork_owner_address",
        "fork_operator_address",
        "fork_guardian_address",
        "fork_treasury_address",
        "fork_revenue_sink_address",
        "fork_coinbase_address",
        "packed_selector_hex",
        "packed_calldata_bytes",
        "selectors",
        "real_state_only",
        "synthetic_fork_funding",
        "impersonation_loopback_only",
        "synthetic_reth_topup_applied",
        "synthetic_price_subsidy_applied",
        "drill_binding_sha256",
    }
)

_EXECUTOR_ARTIFACT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "contract_name",
        "runtime_bytecode_bytes",
        "eip170_limit_bytes",
        "remaining_eip170_margin_bytes",
        "within_eip170_limit",
        "creation_bytecode_bytes",
        "eip3860_initcode_limit_bytes",
        "remaining_eip3860_margin_bytes",
        "within_eip3860_limit",
        "runtime_bytecode_keccak256",
        "runtime_bytecode_sha256",
        "creation_bytecode_keccak256",
        "creation_bytecode_sha256",
        "deploy_gas_used",
        "owner_setup_verified",
    }
)

_PARAMETERS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "sizes_eth",
        "wave63_65_conservative_base_gas",
        "wave66_standalone_peak_gas",
        "wave66_standalone_calibrated_base_gas",
        "recommended_gas_safety_buffer",
        "recommended_gas_step",
        "parity_tolerance_bps",
        "executor_max_bribe_wei",
        "drill_coinbase_bribe_wei",
        "bribe_min_gross_profit_wei",
        "backfill_sizes_eth",
        "backfill_base_fees_gwei_hundredths",
    }
)

_PROTOCOL_STATE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "coin0_address",
        "coin1_address",
        "coin_identity_verified",
        "curve_wsteth_reserve_wei",
        "curve_reth_reserve_wei",
        "steth_per_token_wad",
        "reth_exchange_rate_wad",
        "reth_collateral_before_topup_wei",
        "reth_collateral_topup_added_wei",
        "reth_collateral_after_topup_wei",
    }
)

_CURVE_VENUES_REF_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "report_sha256",
        "file_sha256",
        "block_number",
        "block_hash",
        "same_block_as_fork",
        "block_drift_vs_fork",
        "pool_key",
        "pool_address",
        "probe_steth_per_token_wad",
        "steth_per_token_match_0wei",
        "curve_ladder_model",
    }
)

_SIZE_DRILL_ROW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "size_eth",
        "eth_flash_in_wei",
        "executed",
        "natural_spread_positive",
        "revert_reason",
        "calldata_bytes",
        "calldata_selector_hex",
        "calldata_zero_bytes",
        "calldata_non_zero_bytes",
        "eip2028_calldata_gas",
        "eip7623_tx_gas_floor",
        "min_wsteth_out_wei",
        "min_reth_out_wei",
        "reth_burn_wei",
        "coinbase_bribe_wei",
        "deadline",
        "min_profit_wei",
        "monolithic_tx_gas_used",
        "gas_delta_vs_470k",
        "gas_savings_vs_standalone_peak_491974",
        "gas_savings_vs_standalone_495k",
        "actual_wsteth_out_wei",
        "curve_get_dy_reth_wei",
        "reth_burned_wei",
        "reth_vs_get_dy_drift_wei",
        "reth_vs_get_dy_drift_bps",
        "exact_0wei_curve_parity",
        "within_1bps_curve_parity",
        "reth_get_eth_value_wei",
        "evm_eth_redeemed_wei",
        "burn_eth_drift_wei",
        "burn_eth_parity_0wei",
        "eth_owed_wei",
        "eth_profit_wei",
        "executor_eth_delta_wei",
        "executor_eth_profit_match_0wei",
        "coinbase_eth_delta_wei",
        "coinbase_bribe_match_0wei",
        "tokens_burned_event_count",
        "post_tx_wsteth_allowance_wei",
        "post_tx_executor_wsteth_balance_wei",
        "post_tx_executor_reth_balance_wei",
        "zero_allowance_and_residual_verified",
        "offline_lower_bound_reth_wei",
        "offline_lower_bound_conservative",
    }
)

_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "total_size_count",
        "executed_size_count",
        "failed_size_count",
        "all_sizes_executed",
        "all_natural_spread_positive",
        "all_exact_0wei_curve_parity",
        "all_within_1bps_curve_parity",
        "all_burn_eth_parity_0wei",
        "all_executor_profit_match_0wei",
        "all_coinbase_bribe_match_0wei",
        "all_zero_allowance_and_residual_verified",
        "all_single_tokens_burned_event",
        "max_reth_vs_get_dy_drift_bps",
        "max_abs_reth_vs_get_dy_drift_wei",
        "min_monolithic_tx_gas_used",
        "median_monolithic_tx_gas_used",
        "max_monolithic_tx_gas_used",
        "max_gas_delta_vs_470k",
        "max_gas_savings_vs_standalone_peak_491974",
        "recommended_monolithic_tx_base_gas",
        "recommended_gas_delta_vs_470k",
        "gas_savings_vs_standalone_495k",
        "gas_verdict",
        "offline_lower_bound_compared_count",
        "all_offline_lower_bound_conservative",
    }
)

_BACKFILL_CELL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "size_eth",
        "size_eth_wei",
        "base_fee_gwei_hundredths",
        "base_fee_wei",
        "cost_470k_wei",
        "cost_495k_wei",
        "cost_monolithic_wei",
        "delta_monolithic_vs_470k_wei",
        "savings_monolithic_vs_470k_wei",
        "delta_monolithic_vs_495k_wei",
        "savings_monolithic_vs_495k_wei",
        "delta_495k_vs_470k_wei",
        "savings_vs_470k_bps_x100",
        "savings_vs_495k_bps_x100",
        "abs_delta_vs_470k_bps_ceil",
        "abs_delta_vs_495k_bps_ceil",
    }
)

_BACKFILL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "conservative_470k_gas",
        "standalone_495k_gas",
        "recommended_monolithic_tx_base_gas",
        "gas_delta_monolithic_vs_470k",
        "gas_savings_monolithic_vs_495k",
        "sizes_eth",
        "base_fees_gwei_hundredths",
        "total_matrix_cells",
        "matrix",
        "max_abs_delta_vs_470k_wei",
        "max_abs_delta_vs_495k_wei",
        "max_abs_delta_vs_470k_bps_ceil",
        "max_abs_delta_vs_495k_bps_ceil",
        "disjoint_eval_backfill",
    }
)

_DISJOINT_EVAL_BACKFILL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "disjoint_eval_schema",
        "disjoint_eval_report_sha256",
        "disjoint_eval_file_sha256",
        "original_curve_wsteth_tx_base_gas",
        "calibrated_monolithic_tx_base_gas",
        "curve_gas_delta_vs_eval",
        "total_cells",
        "best_strategy_flipped_count",
        "c_vs_incumbent_a_flipped_count",
        "c_vs_candidate_d_flipped_count",
        "any_ranking_flipped_count",
        "zero_cells_flipped",
        "original_architecture_verdict",
        "recomputed_architecture_verdict",
        "architecture_verdict_unchanged",
        "max_abs_c_net_profit_shift_wei",
        "flipped_cells",
    }
)

_FLIPPED_CELL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "surge_id",
        "surge_deposit_eth_wei",
        "base_fee_wei",
        "old_best_strategy",
        "new_best_strategy",
        "best_strategy_flipped",
        "old_c_beats_a",
        "new_c_beats_a",
        "c_vs_a_flipped",
        "old_d_beats_c",
        "new_d_beats_c",
        "c_vs_d_flipped",
    }
)


# ---------------------------------------------------------------------------
# Strict pure-integer validation & formatting helpers
# ---------------------------------------------------------------------------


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
            if key == "real_state_only" and value is not False:
                return True
            if key == "synthetic_price_subsidy_applied" and value is not False:
                return True
            if _has_unlocked_nested_authority(value):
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
        raise ValueError(f"{name} must be a strict int, got {type(value).__name__}")
    if low is not None and value < low:
        raise ValueError(f"{name} must be >= {low}, got {value}")
    if high is not None and value > high:
        raise ValueError(f"{name} must be <= {high}, got {value}")
    return value


def _strict_uint256(value: object, name: str, *, allow_zero: bool = True) -> int:
    low = 0 if allow_zero else 1
    return _strict_int(value, name, low=low, high=UINT256_MAX)


def _is_strict_int(
    value: object,
    *,
    low: int | None = None,
    high: int | None = None,
) -> bool:
    if type(value) is not int:
        return False
    if low is not None and value < low:
        return False
    return not (high is not None and value > high)


def _normalize_lower_address(value: object, name: str, *, allow_zero: bool = False) -> str:
    if type(value) is not str:
        raise ValueError(f"{name} must be a string address")
    lower = value.strip().lower()
    if _LOWER_ADDR_RE.fullmatch(lower) is None:
        raise ValueError(f"{name} must be a valid 20-byte 0x hex address, got {value!r}")
    if not allow_zero and lower == ZERO_ADDRESS:
        raise ValueError(f"{name} must not be the zero address")
    return lower


def _normalize_hash32(value: object, name: str, *, allow_zero: bool = False) -> str:
    if type(value) is not str:
        raise ValueError(f"{name} must be a 32-byte 0x hex hash string")
    lower = value.strip().lower()
    if _LOWER_HASH32_RE.fullmatch(lower) is None:
        raise ValueError(f"{name} must be a 32-byte 0x hex hash, got {value!r}")
    if not allow_zero and lower == ZERO_HASH32:
        raise ValueError(f"{name} must not be the zero hash")
    return lower


def _normalize_sha256(value: object, name: str) -> str:
    if type(value) is not str or _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a 64-char lowercase hex sha256")
    return value


def _normalize_sha256_opt(value: object, name: str) -> str | None:
    if value is None:
        return None
    return _normalize_sha256(value, name)


def _parse_dec_str(
    value: object,
    *,
    signed: bool = False,
    positive: bool = False,
) -> int | None:
    if type(value) is not str:
        return None
    pattern = _SIGNED_DEC_RE if signed else (_POS_DEC_RE if positive else _NONNEG_DEC_RE)
    if pattern.fullmatch(value) is None:
        return None
    return int(value, 10)


def _ceil_div(numerator: int, denominator: int) -> int:
    num = _strict_int(numerator, "numerator", low=0)
    den = _strict_int(denominator, "denominator", low=1)
    if num == 0:
        return 0
    return (num + den - 1) // den


def _signed_trunc_scaled(numerator: int, denominator: int, scale: int) -> int:
    num = _strict_int(numerator, "numerator")
    den = _strict_int(denominator, "denominator", low=1)
    sc = _strict_int(scale, "scale", low=1)
    if num >= 0:
        return (num * sc) // den
    return -(((-num) * sc) // den)


def _lower_median(values: Sequence[int]) -> int:
    if not values:
        raise ValueError("cannot compute median of empty sequence")
    ordered = sorted(values)
    return ordered[(len(ordered) - 1) // 2]


def _format_fixed_decimal(value: int, scale_digits: int, *, signed: bool = False) -> str:
    sign = ""
    mag = value
    if value < 0:
        sign = "-"
        mag = -value
    elif signed and value > 0:
        sign = "+"
    scale = 10**scale_digits
    whole, frac = divmod(mag, scale)
    return f"{sign}{whole}.{frac:0{scale_digits}d}"


def _format_wei_eth6(wei: int, *, signed: bool = False) -> str:
    sign = ""
    mag = wei
    if wei < 0:
        sign = "-"
        mag = -wei
    elif signed and wei > 0:
        sign = "+"
    micro_eth = mag // 10**12
    whole, frac = divmod(micro_eth, 10**6)
    return f"{sign}{whole}.{frac:06d}"


def _validate_positive_strict_increasing_ints(
    values: Sequence[int],
    name: str,
    *,
    min_len: int,
    max_len: int,
    max_value: int,
) -> tuple[int, ...]:
    if isinstance(values, str | bytes) or not isinstance(values, Sequence):
        raise ValueError(f"{name} must be a sequence of integers")
    if len(values) < min_len or len(values) > max_len:
        raise ValueError(f"{name} length must be in {min_len}..{max_len}, got {len(values)}")
    out: list[int] = []
    prev = 0
    for idx, item in enumerate(values):
        val = _strict_int(item, f"{name}[{idx}]", low=1, high=max_value)
        if val <= prev:
            raise ValueError(f"{name} must be strictly increasing with no duplicates")
        out.append(val)
        prev = val
    return tuple(out)


# ---------------------------------------------------------------------------
# Gas calibration formulas & verdict classification
# ---------------------------------------------------------------------------


def compute_recommended_monolithic_tx_base_gas(
    max_monolithic_tx_gas_used: int,
    *,
    safety_buffer: int = RECOMMENDED_GAS_SAFETY_BUFFER,
    step: int = RECOMMENDED_GAS_STEP,
) -> int:
    """Round ``max_monolithic_tx_gas_used + safety_buffer`` up to the nearest ``step``."""
    peak = _strict_int(
        max_monolithic_tx_gas_used,
        "max_monolithic_tx_gas_used",
        low=MIN_RECEIPT_GAS_USED,
        high=MAX_RECEIPT_GAS_USED,
    )
    buf = _strict_int(safety_buffer, "safety_buffer", low=0, high=1_000_000)
    st = _strict_int(step, "step", low=1, high=1_000_000)
    return _ceil_div(peak + buf, st) * st


def classify_monolithic_gas_verdict(
    recommended_monolithic_tx_base_gas: int,
    *,
    conservative_470k_gas: int = WAVE63_65_CONSERVATIVE_BASE_GAS,
    standalone_495k_gas: int = WAVE66_STANDALONE_CALIBRATED_BASE_GAS,
) -> str:
    """Classify recommended monolithic base gas vs 470,000 assumption and 495,000 benchmark."""
    rec = _strict_int(recommended_monolithic_tx_base_gas, "recommended_monolithic_tx_base_gas")
    base_470k = _strict_int(conservative_470k_gas, "conservative_470k_gas", low=1)
    bench_495k = _strict_int(standalone_495k_gas, "standalone_495k_gas", low=base_470k)
    if rec < base_470k:
        return GAS_VERDICT_BEATS_470K
    if rec <= bench_495k:
        return GAS_VERDICT_WITHIN_470K_TO_495K
    return GAS_VERDICT_EXCEEDS_495K


# ---------------------------------------------------------------------------
# Pure-Python ABI encoders, decoders & receipt log extractors
# ---------------------------------------------------------------------------


def derive_ekubo_twohop_pool_id(
    intermediate_token: str = WSTETH_ADDRESS,
    pool_config: str = EKUBO_ETH_WSTETH_POOL_CONFIG,
) -> str:
    """Derive canonical ``keccak256(abi.encode(address(0), intermediateToken, poolConfig))``."""
    token = _normalize_lower_address(intermediate_token, "intermediate_token")
    cfg = _normalize_hash32(pool_config, "pool_config", allow_zero=False)
    encoded = abi_encode(
        ["address", "address", "bytes32"],
        [ZERO_ADDRESS, token, bytes.fromhex(cfg[2:])],
    )
    return "0x" + keccak(encoded).hex()


def encode_executor_deployment_data(
    creation_bytecode: bytes,
    *,
    reth_token: str = RETH_ADDRESS,
    ekubo_core: str = EKUBO_CORE_ADDRESS,
    univ4_pool_manager: str = UNIV4_POOL_MANAGER_ADDRESS,
    owner: str = DEFAULT_FORK_OWNER_ADDRESS,
    guardian: str = DEFAULT_FORK_GUARDIAN_ADDRESS,
    treasury: str = DEFAULT_FORK_TREASURY_ADDRESS,
    revenue_sink: str = DEFAULT_FORK_REVENUE_SINK_ADDRESS,
) -> bytes:
    """Encode EIP-3860 bounded deployment initcode + 7-address constructor args."""
    if not isinstance(creation_bytecode, bytes) or not creation_bytecode:
        raise ValueError("creation_bytecode must be non-empty bytes")
    if len(creation_bytecode) > EIP3860_INITCODE_LIMIT_BYTES:
        raise ValueError(
            f"creation_bytecode exceeds EIP-3860 limit ({len(creation_bytecode)} > "
            f"{EIP3860_INITCODE_LIMIT_BYTES})"
        )
    addrs = [
        _normalize_lower_address(reth_token, "reth_token"),
        _normalize_lower_address(ekubo_core, "ekubo_core"),
        _normalize_lower_address(univ4_pool_manager, "univ4_pool_manager"),
        _normalize_lower_address(owner, "owner"),
        _normalize_lower_address(guardian, "guardian"),
        _normalize_lower_address(treasury, "treasury"),
        _normalize_lower_address(revenue_sink, "revenue_sink"),
    ]
    deploy_data = creation_bytecode + abi_encode(["address"] * 7, addrs)
    if len(deploy_data) > EIP3860_INITCODE_LIMIT_BYTES:
        raise ValueError(
            f"encoded deployment initcode exceeds EIP-3860 limit ({len(deploy_data)} > "
            f"{EIP3860_INITCODE_LIMIT_BYTES})"
        )
    return deploy_data


def encode_set_operator_calldata(operator: str, allowed: bool) -> bytes:
    op = _normalize_lower_address(operator, "operator")
    if type(allowed) is not bool:
        raise ValueError("allowed must be a bool")
    return SEL_SET_OPERATOR + abi_encode(["address", "bool"], [op, allowed])


def encode_set_max_bribe_wei_calldata(max_bribe_wei: int) -> bytes:
    bribe = _strict_int(max_bribe_wei, "max_bribe_wei", low=0, high=UINT64_MAX)
    return SEL_SET_MAX_BRIBE_WEI + abi_encode(["uint256"], [bribe])


def encode_set_approved_ekubo_twohop_pool_calldata(
    intermediate_token: str,
    pool_config: str,
    allowed: bool,
) -> bytes:
    token = _normalize_lower_address(intermediate_token, "intermediate_token")
    cfg = _normalize_hash32(pool_config, "pool_config", allow_zero=False)
    if type(allowed) is not bool:
        raise ValueError("allowed must be a bool")
    return SEL_SET_APPROVED_EKUBO_TWOHOP_POOL + abi_encode(
        ["address", "bytes32", "bool"],
        [token, bytes.fromhex(cfg[2:]), allowed],
    )


def encode_set_approved_curve_pool_calldata(
    curve_pool: str,
    intermediate_token: str,
    i_index: int = CURVE_COINS_WSTETH_INDEX,
    j_index: int = CURVE_COINS_RETH_INDEX,
) -> bytes:
    pool = _normalize_lower_address(curve_pool, "curve_pool")
    token = _normalize_lower_address(intermediate_token, "intermediate_token", allow_zero=True)
    i_val = _strict_int(i_index, "i_index", low=0, high=255)
    j_val = _strict_int(j_index, "j_index", low=0, high=255)
    return SEL_SET_APPROVED_CURVE_POOL + abi_encode(
        ["address", "address", "uint8", "uint8"],
        [pool, token, i_val, j_val],
    )


def encode_is_operator_calldata(operator: str) -> bytes:
    op = _normalize_lower_address(operator, "operator")
    return SEL_IS_OPERATOR + abi_encode(["address"], [op])


def encode_max_bribe_wei_calldata() -> bytes:
    return SEL_MAX_BRIBE_WEI


def encode_approved_ekubo_twohop_pools_calldata(pool_id: str) -> bytes:
    pid = _normalize_hash32(pool_id, "pool_id", allow_zero=False)
    return SEL_APPROVED_EKUBO_TWOHOP_POOLS + abi_encode(["bytes32"], [bytes.fromhex(pid[2:])])


def encode_approved_curve_pools_calldata(curve_pool: str) -> bytes:
    pool = _normalize_lower_address(curve_pool, "curve_pool")
    return SEL_APPROVED_CURVE_POOLS + abi_encode(["address"], [pool])


def encode_erc20_allowance_calldata(owner: str, spender: str) -> bytes:
    own = _normalize_lower_address(owner, "owner")
    sp = _normalize_lower_address(spender, "spender")
    return SEL_ERC20_ALLOWANCE + abi_encode(["address", "address"], [own, sp])


def decode_bool_return(raw: bytes, label: str = "bool") -> bool:
    if len(raw) != 32:
        raise ValueError(f"{label} return data must be 32 bytes, got {len(raw)}")
    val = int.from_bytes(raw, "big")
    if val not in (0, 1):
        raise ValueError(f"{label} return data must be 0 or 1, got {val}")
    return val == 1


def decode_monolithic_return_tuple(raw: bytes) -> tuple[int, int]:
    """Decode 64-byte ABI-encoded ``(uint256 rethBurned, uint256 ethProfit)``."""
    if not isinstance(raw, bytes) or len(raw) != 64:
        raise ValueError(
            f"monolithic 0xbb890557 return data must be exactly 64 bytes, got "
            f"{len(raw) if isinstance(raw, bytes) else type(raw).__name__}"
        )
    reth_burned, eth_profit = abi_decode(["uint256", "uint256"], raw)
    return int(reth_burned), int(eth_profit)


def _decode_topic_address(topic: object, label: str) -> str:
    if type(topic) is not str or _LOWER_HASH32_RE.fullmatch(topic.lower()) is None:
        raise ValueError(f"{label} must be a 32-byte 0x hex topic")
    raw = bytes.fromhex(topic.lower()[2:])
    if raw[:12] != b"\x00" * 12:
        raise ValueError(f"{label} has non-zero upper 12 address padding bytes")
    return "0x" + raw[12:].hex()


def extract_erc20_transfer_amount(
    logs: Sequence[Mapping[str, Any]],
    *,
    token_address: str,
    from_address: str,
    to_address: str,
) -> int | None:
    """Extract the transferred uint256 amount for a matching ERC-20 ``Transfer`` receipt log."""
    tok = _normalize_lower_address(token_address, "token_address")
    src = _normalize_lower_address(from_address, "from_address")
    dst = _normalize_lower_address(to_address, "to_address")
    for entry in logs:
        if not isinstance(entry, Mapping):
            continue
        raw_addr = entry.get("address")
        if type(raw_addr) is not str or raw_addr.lower() != tok:
            continue
        topics = entry.get("topics")
        if not isinstance(topics, Sequence) or isinstance(topics, str | bytes) or len(topics) < 3:
            continue
        t0 = topics[0]
        if type(t0) is not str or t0.lower() != TOPIC_ERC20_TRANSFER:
            continue
        try:
            log_from = _decode_topic_address(topics[1], "Transfer.from")
            log_to = _decode_topic_address(topics[2], "Transfer.to")
        except ValueError:
            continue
        if log_from != src or log_to != dst:
            continue
        raw_data = entry.get("data")
        if type(raw_data) is not str or not raw_data.lower().startswith("0x"):
            raise ValueError("malformed ERC-20 Transfer log data")
        data_bytes = bytes.fromhex(raw_data[2:])
        if len(data_bytes) != 32:
            raise ValueError(f"ERC-20 Transfer log data must be 32 bytes, got {len(data_bytes)}")
        return int.from_bytes(data_bytes, "big")
    return None


def extract_tokens_burned_events(
    logs: Sequence[Mapping[str, Any]],
    *,
    reth_address: str = RETH_ADDRESS,
    burner_address: str,
) -> list[tuple[int, int, int]]:
    """Extract every matching RocketTokenRETH ``TokensBurned`` log as ``(reth, eth, time)``."""
    reth = _normalize_lower_address(reth_address, "reth_address")
    burner = _normalize_lower_address(burner_address, "burner_address")
    matches: list[tuple[int, int, int]] = []
    for entry in logs:
        if not isinstance(entry, Mapping):
            continue
        raw_addr = entry.get("address")
        if type(raw_addr) is not str or raw_addr.lower() != reth:
            continue
        topics = entry.get("topics")
        if not isinstance(topics, Sequence) or isinstance(topics, str | bytes) or len(topics) < 2:
            continue
        t0 = topics[0]
        if type(t0) is not str or t0.lower() != TOPIC_TOKENS_BURNED:
            continue
        log_burner = _decode_topic_address(topics[1], "TokensBurned.from")
        if log_burner != burner:
            continue
        raw_data = entry.get("data")
        if type(raw_data) is not str or not raw_data.lower().startswith("0x"):
            raise ValueError("malformed TokensBurned log data")
        data_bytes = bytes.fromhex(raw_data[2:])
        if len(data_bytes) != 96:
            raise ValueError(f"TokensBurned log data must be 96 bytes, got {len(data_bytes)}")
        reth_amt, eth_amt, burn_ts = abi_decode(["uint256", "uint256", "uint256"], data_bytes)
        matches.append((int(reth_amt), int(eth_amt), int(burn_ts)))
    return matches


# ---------------------------------------------------------------------------
# Input observation dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ExecutorArtifactSnapshot:
    """Validated compiled Foundry ``OasisAtomicRethBurnExecutor`` bytecode measurement."""

    runtime_bytecode_bytes: int
    creation_bytecode_bytes: int
    runtime_bytecode_keccak256: str
    runtime_bytecode_sha256: str
    creation_bytecode_keccak256: str
    creation_bytecode_sha256: str
    deploy_gas_used: int
    owner_setup_verified: bool = True
    contract_name: str = INCUMBENT_EXECUTOR_CONTRACT_NAME

    def __post_init__(self) -> None:
        if self.contract_name != INCUMBENT_EXECUTOR_CONTRACT_NAME:
            raise ValueError(
                f"contract_name must be {INCUMBENT_EXECUTOR_CONTRACT_NAME!r}, "
                f"got {self.contract_name!r}"
            )
        _strict_int(self.runtime_bytecode_bytes, "runtime_bytecode_bytes", low=1)
        if self.runtime_bytecode_bytes > EIP170_LIMIT_BYTES:
            raise ValueError(
                f"runtime_bytecode_bytes ({self.runtime_bytecode_bytes}) exceeds EIP-170 limit "
                f"({EIP170_LIMIT_BYTES})"
            )
        _strict_int(self.creation_bytecode_bytes, "creation_bytecode_bytes", low=1)
        if self.creation_bytecode_bytes > EIP3860_INITCODE_LIMIT_BYTES:
            raise ValueError(
                f"creation_bytecode_bytes ({self.creation_bytecode_bytes}) exceeds EIP-3860 limit "
                f"({EIP3860_INITCODE_LIMIT_BYTES})"
            )
        object.__setattr__(
            self,
            "runtime_bytecode_keccak256",
            _normalize_hash32(self.runtime_bytecode_keccak256, "runtime_bytecode_keccak256"),
        )
        object.__setattr__(
            self,
            "runtime_bytecode_sha256",
            _normalize_sha256(self.runtime_bytecode_sha256, "runtime_bytecode_sha256"),
        )
        object.__setattr__(
            self,
            "creation_bytecode_keccak256",
            _normalize_hash32(self.creation_bytecode_keccak256, "creation_bytecode_keccak256"),
        )
        object.__setattr__(
            self,
            "creation_bytecode_sha256",
            _normalize_sha256(self.creation_bytecode_sha256, "creation_bytecode_sha256"),
        )
        _strict_int(
            self.deploy_gas_used,
            "deploy_gas_used",
            low=MIN_RECEIPT_GAS_USED,
            high=MAX_RECEIPT_GAS_USED,
        )
        if self.owner_setup_verified is not True:
            raise ValueError("owner_setup_verified must be True")

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_name": self.contract_name,
            "runtime_bytecode_bytes": self.runtime_bytecode_bytes,
            "eip170_limit_bytes": EIP170_LIMIT_BYTES,
            "remaining_eip170_margin_bytes": EIP170_LIMIT_BYTES - self.runtime_bytecode_bytes,
            "within_eip170_limit": self.runtime_bytecode_bytes <= EIP170_LIMIT_BYTES,
            "creation_bytecode_bytes": self.creation_bytecode_bytes,
            "eip3860_initcode_limit_bytes": EIP3860_INITCODE_LIMIT_BYTES,
            "remaining_eip3860_margin_bytes": (
                EIP3860_INITCODE_LIMIT_BYTES - self.creation_bytecode_bytes
            ),
            "within_eip3860_limit": self.creation_bytecode_bytes <= EIP3860_INITCODE_LIMIT_BYTES,
            "runtime_bytecode_keccak256": self.runtime_bytecode_keccak256,
            "runtime_bytecode_sha256": self.runtime_bytecode_sha256,
            "creation_bytecode_keccak256": self.creation_bytecode_keccak256,
            "creation_bytecode_sha256": self.creation_bytecode_sha256,
            "deploy_gas_used": self.deploy_gas_used,
            "owner_setup_verified": self.owner_setup_verified,
        }


def snapshot_from_foundry_artifact(
    artifact: Mapping[str, Any] | str,
    *,
    deploy_gas_used: int,
    artifact_file_sha256: str | None = None,
    owner_setup_verified: bool = True,
) -> ExecutorArtifactSnapshot:
    """Build a validated ``ExecutorArtifactSnapshot`` from a Foundry artifact."""
    measured = measure_executor_bytecode_from_artifact(
        artifact,
        contract_name=INCUMBENT_EXECUTOR_CONTRACT_NAME,
        artifact_file_sha256=artifact_file_sha256,
    )
    return ExecutorArtifactSnapshot(
        runtime_bytecode_bytes=int(measured["runtime_bytecode_bytes"]),
        creation_bytecode_bytes=int(measured["creation_bytecode_bytes"]),
        runtime_bytecode_keccak256=str(measured["runtime_bytecode_keccak256"]),
        runtime_bytecode_sha256=str(measured["runtime_bytecode_sha256"]),
        creation_bytecode_keccak256=str(measured["creation_bytecode_keccak256"]),
        creation_bytecode_sha256=str(measured["creation_bytecode_sha256"]),
        deploy_gas_used=deploy_gas_used,
        owner_setup_verified=owner_setup_verified,
    )


@dataclass(frozen=True, slots=True)
class MonolithicSizeDrillObservation:
    """Single-size monolithic ``0xbb890557`` local Osaka Anvil execution observation."""

    size_eth: int
    executed: bool
    natural_spread_positive: bool
    deadline: int
    coinbase_bribe_wei: int = 0
    min_profit_wei: int = 0
    min_wsteth_out_wei: int = 1
    min_reth_out_wei: int = 1
    reth_burn_wei: int = UINT128_MAX
    monolithic_tx_gas_used: int | None = None
    actual_wsteth_out_wei: int | None = None
    curve_get_dy_reth_wei: int | None = None
    reth_burned_wei: int | None = None
    reth_get_eth_value_wei: int | None = None
    evm_eth_redeemed_wei: int | None = None
    eth_profit_wei: int | None = None
    executor_eth_delta_wei: int | None = None
    coinbase_eth_delta_wei: int | None = None
    tokens_burned_event_count: int | None = None
    post_tx_wsteth_allowance_wei: int | None = None
    post_tx_executor_wsteth_balance_wei: int | None = None
    post_tx_executor_reth_balance_wei: int | None = None
    revert_reason: str | None = None


# ---------------------------------------------------------------------------
# Subsystem 2: 0-RPC Calibrated Gas Backfill Sensitivity Engine
# ---------------------------------------------------------------------------


def _actionable_net_wei(entry: Mapping[str, Any]) -> int:
    return int(entry["net_profit_wei"], 10) if entry["profitable"] is True else 0


def _select_best_disjoint_strategy(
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


def _evaluate_disjoint_eval_backfill(
    *,
    existing_disjoint_eval_report: Mapping[str, Any],
    existing_disjoint_eval_file_sha256: str | None,
    recommended_monolithic_tx_base_gas: int,
) -> dict[str, Any]:
    """Fail-closed 0-RPC re-ranking check against ``oasis.reth-tri-deep-fluid-disjoint.v1``."""
    if not verify_reth_tri_deep_fluid_disjoint_report(existing_disjoint_eval_report):
        raise ValueError(
            "existing_disjoint_eval_report failed verify_reth_tri_deep_fluid_disjoint_report"
        )
    file_sha = _normalize_sha256_opt(
        existing_disjoint_eval_file_sha256, "existing_disjoint_eval_file_sha256"
    )
    params = existing_disjoint_eval_report["parameters"]
    arch = existing_disjoint_eval_report["eip170_architecture_verdict"]
    orig_curve_gas = int(params["curve_wsteth_tx_base_gas"])
    min_net_profit_wei = int(params["min_net_profit_wei"], 10)
    min_net_gain_threshold = int(params["min_net_gain_wei_threshold"], 10)
    min_fluid_gain_over_c = int(params["min_fluid_gain_over_c_wei"], 10)
    verdict_min_surge = int(params["verdict_min_surge_eth_wei"], 10)
    verdict_ref_bf = int(params["verdict_reference_base_fee_wei"], 10)

    curve_gas_delta = recommended_monolithic_tx_base_gas - orig_curve_gas

    total_cells = 0
    best_flipped_count = 0
    c_vs_a_flipped_count = 0
    c_vs_d_flipped_count = 0
    any_flipped_count = 0
    max_abs_c_shift_wei = 0
    flipped_cells: list[dict[str, Any]] = []

    qualifying_max_b: list[int] = []
    qualifying_max_c: list[int] = []
    qualifying_max_d: list[int] = []
    qualifying_max_d_vs_c: list[int] = []
    qualifying_any_d_beats_c = False

    for surge_row in existing_disjoint_eval_report["per_surge_results"]:
        surge_id = str(surge_row["surge_id"])
        dep_wei = int(surge_row["surge_deposit_eth_wei"], 10)
        for cell in surge_row["regimes"]:
            total_cells += 1
            bf_wei = int(cell["base_fee_wei"], 10)
            old_strats = cell["strategies"]
            old_best = str(cell["best_strategy"])
            old_a = old_strats[STRATEGY_INCUMBENT_A]
            old_c = old_strats[STRATEGY_CANDIDATE_C]
            old_d = old_strats[STRATEGY_CANDIDATE_D]
            old_act_a = _actionable_net_wei(old_a)
            old_act_c = _actionable_net_wei(old_c)
            old_act_d = _actionable_net_wei(old_d)
            old_c_beats_a = (old_c["profitable"] is True) and (old_act_c > old_act_a)
            old_d_beats_c = (old_d["profitable"] is True) and (old_act_d > old_act_c)

            new_strats: dict[str, dict[str, Any]] = {}
            for strat_name in EVALUATED_STRATEGIES:
                entry = old_strats[strat_name]
                # Monolithic Ekubo+Curve tx shifts B & C; Incumbent A (no Curve) and Companion-Tx3
                # Candidate D (Fluid+Curve) remain at their recorded gas benchmarks.
                delta_g = (
                    curve_gas_delta
                    if strat_name in {STRATEGY_CANDIDATE_B, STRATEGY_CANDIDATE_C}
                    else 0
                )
                old_gas = int(entry["gas_used"])
                new_gas = old_gas + delta_g
                if new_gas < MIN_TX_GAS:
                    raise ValueError(
                        f"calibrated gas adjustment pushed {strat_name} below MIN_TX_GAS: {new_gas}"
                    )
                new_gas_cost = new_gas * bf_wei
                if entry["feasible"] is True:
                    gross = int(entry["gross_profit_wei"], 10)
                    new_net = gross - new_gas_cost
                    new_prof = new_net >= min_net_profit_wei
                else:
                    new_net = -new_gas_cost
                    new_prof = False
                new_strats[strat_name] = {
                    "profitable": new_prof,
                    "net_profit_wei": str(new_net),
                }

            c_shift = abs(
                int(new_strats[STRATEGY_CANDIDATE_C]["net_profit_wei"], 10)
                - int(old_c["net_profit_wei"], 10)
            )
            if c_shift > max_abs_c_shift_wei:
                max_abs_c_shift_wei = c_shift

            new_best, _ = _select_best_disjoint_strategy(new_strats)
            new_act_a = _actionable_net_wei(new_strats[STRATEGY_INCUMBENT_A])
            new_act_b = _actionable_net_wei(new_strats[STRATEGY_CANDIDATE_B])
            new_act_c = _actionable_net_wei(new_strats[STRATEGY_CANDIDATE_C])
            new_act_d = _actionable_net_wei(new_strats[STRATEGY_CANDIDATE_D])
            new_c_beats_a = (new_strats[STRATEGY_CANDIDATE_C]["profitable"] is True) and (
                new_act_c > new_act_a
            )
            new_d_beats_c = (new_strats[STRATEGY_CANDIDATE_D]["profitable"] is True) and (
                new_act_d > new_act_c
            )

            best_flipped = new_best != old_best
            c_vs_a_flipped = new_c_beats_a != old_c_beats_a
            c_vs_d_flipped = new_d_beats_c != old_d_beats_c
            if best_flipped:
                best_flipped_count += 1
            if c_vs_a_flipped:
                c_vs_a_flipped_count += 1
            if c_vs_d_flipped:
                c_vs_d_flipped_count += 1
            if best_flipped or c_vs_a_flipped or c_vs_d_flipped:
                any_flipped_count += 1
                flipped_cells.append(
                    {
                        "surge_id": surge_id,
                        "surge_deposit_eth_wei": str(dep_wei),
                        "base_fee_wei": str(bf_wei),
                        "old_best_strategy": old_best,
                        "new_best_strategy": new_best,
                        "best_strategy_flipped": best_flipped,
                        "old_c_beats_a": old_c_beats_a,
                        "new_c_beats_a": new_c_beats_a,
                        "c_vs_a_flipped": c_vs_a_flipped,
                        "old_d_beats_c": old_d_beats_c,
                        "new_d_beats_c": new_d_beats_c,
                        "c_vs_d_flipped": c_vs_d_flipped,
                    }
                )

            if bf_wei == verdict_ref_bf and dep_wei >= verdict_min_surge:
                qualifying_max_b.append(new_act_b - new_act_a)
                qualifying_max_c.append(new_act_c - new_act_a)
                qualifying_max_d.append(new_act_d - new_act_a)
                qualifying_max_d_vs_c.append(new_act_d - new_act_c)
                if new_d_beats_c:
                    qualifying_any_d_beats_c = True

    orig_verdict = str(arch["verdict"])
    mono_info = arch["monolithic_executor"]
    comp_info = arch["companion_tx3_executor"]
    recomputed_verdict = compute_eip170_architecture_verdict(
        qualifying_cell_count=len(qualifying_max_c),
        qualifying_max_candidate_b_gain_wei=max(qualifying_max_b) if qualifying_max_b else 0,
        qualifying_max_candidate_c_gain_wei=max(qualifying_max_c) if qualifying_max_c else 0,
        qualifying_max_candidate_d_gain_wei=max(qualifying_max_d) if qualifying_max_d else 0,
        qualifying_max_candidate_d_vs_c_gain_wei=(
            max(qualifying_max_d_vs_c) if qualifying_max_d_vs_c else 0
        ),
        qualifying_any_candidate_d_beats_c=qualifying_any_d_beats_c,
        min_net_gain_wei_threshold=min_net_gain_threshold,
        min_fluid_gain_over_c_wei=min_fluid_gain_over_c,
        monolithic_fits_safely=bool(mono_info["monolithic_fits_safely"]),
        monolithic_curve_only_fits_safely=bool(mono_info["monolithic_curve_only_fits_safely"]),
        companion_fits_safely=bool(comp_info["companion_fits_safely"]),
    )

    return {
        "disjoint_eval_schema": TRI_DEEP_FLUID_DISJOINT_SCHEMA,
        "disjoint_eval_report_sha256": str(existing_disjoint_eval_report["report_sha256"]),
        "disjoint_eval_file_sha256": file_sha,
        "original_curve_wsteth_tx_base_gas": orig_curve_gas,
        "calibrated_monolithic_tx_base_gas": recommended_monolithic_tx_base_gas,
        "curve_gas_delta_vs_eval": curve_gas_delta,
        "total_cells": total_cells,
        "best_strategy_flipped_count": best_flipped_count,
        "c_vs_incumbent_a_flipped_count": c_vs_a_flipped_count,
        "c_vs_candidate_d_flipped_count": c_vs_d_flipped_count,
        "any_ranking_flipped_count": any_flipped_count,
        "zero_cells_flipped": any_flipped_count == 0,
        "original_architecture_verdict": orig_verdict,
        "recomputed_architecture_verdict": recomputed_verdict,
        "architecture_verdict_unchanged": orig_verdict == recomputed_verdict,
        "max_abs_c_net_profit_shift_wei": str(max_abs_c_shift_wei),
        "flipped_cells": flipped_cells,
    }


def compute_calibrated_gas_backfill_sensitivity(
    *,
    recommended_monolithic_tx_base_gas: int,
    conservative_470k_gas: int = WAVE63_65_CONSERVATIVE_BASE_GAS,
    standalone_495k_gas: int = WAVE66_STANDALONE_CALIBRATED_BASE_GAS,
    sizes_eth: Sequence[int] = DEFAULT_BACKFILL_SIZES_ETH,
    base_fees_gwei_hundredths: Sequence[int] = DEFAULT_BACKFILL_BASE_FEES_GWEI_HUNDREDTHS,
    existing_disjoint_eval_report: Mapping[str, Any] | None = None,
    existing_disjoint_eval_file_sha256: str | None = None,
) -> dict[str, Any]:
    """Compute 0-RPC pure-integer gas backfill sensitivity matrix & optional cell-flip audit."""
    rec_gas = _strict_int(
        recommended_monolithic_tx_base_gas,
        "recommended_monolithic_tx_base_gas",
        low=MIN_RECEIPT_GAS_USED,
        high=MAX_RECEIPT_GAS_USED,
    )
    base_470k = _strict_int(conservative_470k_gas, "conservative_470k_gas", low=MIN_TX_GAS)
    bench_495k = _strict_int(standalone_495k_gas, "standalone_495k_gas", low=base_470k)

    validated_sizes = _validate_positive_strict_increasing_ints(
        sizes_eth,
        "backfill_sizes_eth",
        min_len=1,
        max_len=MAX_BACKFILL_LEN,
        max_value=MAX_DRILL_SIZE_ETH,
    )
    validated_fees = _validate_positive_strict_increasing_ints(
        base_fees_gwei_hundredths,
        "backfill_base_fees_gwei_hundredths",
        min_len=1,
        max_len=MAX_BACKFILL_LEN,
        max_value=MAX_BACKFILL_BASE_FEE_GWEI_HUNDREDTHS,
    )

    matrix: list[dict[str, Any]] = []
    max_abs_delta_470k_wei = 0
    max_abs_delta_495k_wei = 0
    max_abs_delta_470k_bps_ceil = 0
    max_abs_delta_495k_bps_ceil = 0

    for size_eth in validated_sizes:
        size_eth_wei = size_eth * WAD
        for bf_hundredths in validated_fees:
            bf_wei = bf_hundredths * GWEI_HUNDREDTH_WEI
            cost_470k = base_470k * bf_wei
            cost_495k = bench_495k * bf_wei
            cost_mono = rec_gas * bf_wei

            delta_vs_470k = cost_mono - cost_470k
            savings_vs_470k = cost_470k - cost_mono
            delta_vs_495k = cost_mono - cost_495k
            savings_vs_495k = cost_495k - cost_mono
            delta_495k_vs_470k = cost_495k - cost_470k

            sav_470k_bps_x100 = _signed_trunc_scaled(savings_vs_470k, size_eth_wei, BPS_X100_SCALE)
            sav_495k_bps_x100 = _signed_trunc_scaled(savings_vs_495k, size_eth_wei, BPS_X100_SCALE)
            abs_470k_bps_ceil = _ceil_div(abs(delta_vs_470k) * BPS_SCALE, size_eth_wei)
            abs_495k_bps_ceil = _ceil_div(abs(delta_vs_495k) * BPS_SCALE, size_eth_wei)

            max_abs_delta_470k_wei = max(max_abs_delta_470k_wei, abs(delta_vs_470k))
            max_abs_delta_495k_wei = max(max_abs_delta_495k_wei, abs(delta_vs_495k))
            max_abs_delta_470k_bps_ceil = max(max_abs_delta_470k_bps_ceil, abs_470k_bps_ceil)
            max_abs_delta_495k_bps_ceil = max(max_abs_delta_495k_bps_ceil, abs_495k_bps_ceil)

            matrix.append(
                {
                    "size_eth": size_eth,
                    "size_eth_wei": str(size_eth_wei),
                    "base_fee_gwei_hundredths": bf_hundredths,
                    "base_fee_wei": str(bf_wei),
                    "cost_470k_wei": str(cost_470k),
                    "cost_495k_wei": str(cost_495k),
                    "cost_monolithic_wei": str(cost_mono),
                    "delta_monolithic_vs_470k_wei": str(delta_vs_470k),
                    "savings_monolithic_vs_470k_wei": str(savings_vs_470k),
                    "delta_monolithic_vs_495k_wei": str(delta_vs_495k),
                    "savings_monolithic_vs_495k_wei": str(savings_vs_495k),
                    "delta_495k_vs_470k_wei": str(delta_495k_vs_470k),
                    "savings_vs_470k_bps_x100": sav_470k_bps_x100,
                    "savings_vs_495k_bps_x100": sav_495k_bps_x100,
                    "abs_delta_vs_470k_bps_ceil": abs_470k_bps_ceil,
                    "abs_delta_vs_495k_bps_ceil": abs_495k_bps_ceil,
                }
            )

    disjoint_eval_backfill: dict[str, Any] | None = None
    if existing_disjoint_eval_report is not None:
        disjoint_eval_backfill = _evaluate_disjoint_eval_backfill(
            existing_disjoint_eval_report=existing_disjoint_eval_report,
            existing_disjoint_eval_file_sha256=existing_disjoint_eval_file_sha256,
            recommended_monolithic_tx_base_gas=rec_gas,
        )

    return {
        "conservative_470k_gas": base_470k,
        "standalone_495k_gas": bench_495k,
        "recommended_monolithic_tx_base_gas": rec_gas,
        "gas_delta_monolithic_vs_470k": rec_gas - base_470k,
        "gas_savings_monolithic_vs_495k": bench_495k - rec_gas,
        "sizes_eth": list(validated_sizes),
        "base_fees_gwei_hundredths": list(validated_fees),
        "total_matrix_cells": len(matrix),
        "matrix": matrix,
        "max_abs_delta_vs_470k_wei": str(max_abs_delta_470k_wei),
        "max_abs_delta_vs_495k_wei": str(max_abs_delta_495k_wei),
        "max_abs_delta_vs_470k_bps_ceil": max_abs_delta_470k_bps_ceil,
        "max_abs_delta_vs_495k_bps_ceil": max_abs_delta_495k_bps_ceil,
        "disjoint_eval_backfill": disjoint_eval_backfill,
    }


# ---------------------------------------------------------------------------
# Report binding digest, builder & canonical sealing
# ---------------------------------------------------------------------------


def compute_monolithic_drill_binding_sha256(
    *,
    chain_id: int,
    fork_block_number: int,
    fork_block_hash: str,
    deployed_executor_address: str,
    runtime_bytecode_keccak256: str,
    curve_pool_address: str,
    ekubo_eth_wsteth_pool_config: str,
    sizes_eth: Sequence[int],
    curve_venues_report_sha256: str | None,
    disjoint_eval_report_sha256: str | None,
) -> str:
    """Compute canonical provenance binding digest for monolithic drill & backfill inputs."""
    payload = {
        "chain_id": chain_id,
        "fork_block_number": fork_block_number,
        "fork_block_hash": fork_block_hash,
        "deployed_executor_address": deployed_executor_address,
        "runtime_bytecode_keccak256": runtime_bytecode_keccak256,
        "curve_pool_address": curve_pool_address,
        "ekubo_eth_wsteth_pool_config": ekubo_eth_wsteth_pool_config,
        "packed_selector_hex": ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR_HEX,
        "sizes_eth": list(sizes_eth),
        "curve_venues_report_sha256": curve_venues_report_sha256,
        "disjoint_eval_report_sha256": disjoint_eval_report_sha256,
    }
    return sha256_hex(canonical_json(payload))


def _build_size_drill_row(
    obs: MonolithicSizeDrillObservation,
    *,
    curve_ref: CurveVenuesReference | None,
) -> dict[str, Any]:
    size_eth = _strict_int(obs.size_eth, "obs.size_eth", low=1, high=MAX_DRILL_SIZE_ETH)
    eth_flash_in_wei = size_eth * WAD
    if eth_flash_in_wei > MAX_INT128_U128:
        raise ValueError(f"eth_flash_in_wei {eth_flash_in_wei} exceeds int128 max")
    if type(obs.executed) is not bool:
        raise ValueError("obs.executed must be bool")
    if type(obs.natural_spread_positive) is not bool:
        raise ValueError("obs.natural_spread_positive must be bool")

    min_wsteth = _strict_int(
        obs.min_wsteth_out_wei, "obs.min_wsteth_out_wei", low=1, high=UINT128_MAX
    )
    min_reth = _strict_int(obs.min_reth_out_wei, "obs.min_reth_out_wei", low=1, high=UINT128_MAX)
    reth_burn_cap = _strict_int(
        obs.reth_burn_wei, "obs.reth_burn_wei", low=min_reth, high=UINT128_MAX
    )
    bribe_wei = _strict_int(
        obs.coinbase_bribe_wei, "obs.coinbase_bribe_wei", low=0, high=UINT64_MAX
    )
    deadline = _strict_int(obs.deadline, "obs.deadline", low=1, high=UINT64_MAX)
    min_profit = _strict_int(obs.min_profit_wei, "obs.min_profit_wei", low=0, high=UINT64_MAX)

    intent = EkuboWstethCurvePackedIntent(
        eth_flash_in_wei=eth_flash_in_wei,
        min_wsteth_out_wei=min_wsteth,
        min_reth_out_wei=min_reth,
        reth_burn_wei=reth_burn_cap,
        coinbase_bribe_wei=bribe_wei,
        deadline=deadline,
        min_profit_wei=min_profit,
        ekubo_pool_config=EKUBO_ETH_WSTETH_POOL_CONFIG,
        curve_pool_address=CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
        i_index=CURVE_COINS_WSTETH_INDEX,
        j_index=CURVE_COINS_RETH_INDEX,
    )
    calldata = encode_packed_ekubo_wsteth_curve_calldata(intent)
    cd_metrics = compute_calldata_gas_metrics(calldata)

    if not obs.executed:
        if type(obs.revert_reason) is not str or not obs.revert_reason.strip():
            raise ValueError(f"size {size_eth} ETH not executed: revert_reason must be non-empty")
        if bribe_wei != 0:
            raise ValueError(f"unexecuted size {size_eth} ETH must record coinbase_bribe_wei == 0")
        diag_get_dy: str | None = None
        if obs.curve_get_dy_reth_wei is not None:
            diag_get_dy = str(_strict_uint256(obs.curve_get_dy_reth_wei, "curve_get_dy_reth_wei"))
        diag_eth_val: str | None = None
        if obs.reth_get_eth_value_wei is not None:
            diag_eth_val = str(
                _strict_uint256(obs.reth_get_eth_value_wei, "reth_get_eth_value_wei")
            )
        return {
            "size_eth": size_eth,
            "eth_flash_in_wei": str(eth_flash_in_wei),
            "executed": False,
            "natural_spread_positive": obs.natural_spread_positive,
            "revert_reason": obs.revert_reason.strip(),
            "calldata_bytes": int(cd_metrics["calldata_bytes"]),
            "calldata_selector_hex": ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR_HEX,
            "calldata_zero_bytes": int(cd_metrics["calldata_zero_bytes"]),
            "calldata_non_zero_bytes": int(cd_metrics["calldata_non_zero_bytes"]),
            "eip2028_calldata_gas": int(cd_metrics["eip2028_calldata_gas"]),
            "eip7623_tx_gas_floor": int(cd_metrics["eip7623_tx_gas_floor"]),
            "min_wsteth_out_wei": str(min_wsteth),
            "min_reth_out_wei": str(min_reth),
            "reth_burn_wei": str(reth_burn_cap),
            "coinbase_bribe_wei": str(bribe_wei),
            "deadline": deadline,
            "min_profit_wei": str(min_profit),
            "monolithic_tx_gas_used": None,
            "gas_delta_vs_470k": None,
            "gas_savings_vs_standalone_peak_491974": None,
            "gas_savings_vs_standalone_495k": None,
            "actual_wsteth_out_wei": None,
            "curve_get_dy_reth_wei": diag_get_dy,
            "reth_burned_wei": None,
            "reth_vs_get_dy_drift_wei": None,
            "reth_vs_get_dy_drift_bps": None,
            "exact_0wei_curve_parity": None,
            "within_1bps_curve_parity": None,
            "reth_get_eth_value_wei": diag_eth_val,
            "evm_eth_redeemed_wei": None,
            "burn_eth_drift_wei": None,
            "burn_eth_parity_0wei": None,
            "eth_owed_wei": None,
            "eth_profit_wei": None,
            "executor_eth_delta_wei": None,
            "executor_eth_profit_match_0wei": None,
            "coinbase_eth_delta_wei": None,
            "coinbase_bribe_match_0wei": None,
            "tokens_burned_event_count": None,
            "post_tx_wsteth_allowance_wei": None,
            "post_tx_executor_wsteth_balance_wei": None,
            "post_tx_executor_reth_balance_wei": None,
            "zero_allowance_and_residual_verified": None,
            "offline_lower_bound_reth_wei": None,
            "offline_lower_bound_conservative": None,
        }

    if obs.revert_reason is not None:
        raise ValueError(f"executed size {size_eth} ETH must have revert_reason=None")
    if obs.natural_spread_positive is not True:
        raise ValueError(
            f"executed size {size_eth} ETH must have natural_spread_positive=True "
            "(zero price subsidy permitted)"
        )

    tx_gas = _strict_int(
        obs.monolithic_tx_gas_used,
        f"size {size_eth} monolithic_tx_gas_used",
        low=MIN_RECEIPT_GAS_USED,
        high=MAX_RECEIPT_GAS_USED,
    )
    wsteth_out = _strict_uint256(
        obs.actual_wsteth_out_wei, f"size {size_eth} actual_wsteth_out_wei", allow_zero=False
    )
    get_dy = _strict_uint256(
        obs.curve_get_dy_reth_wei, f"size {size_eth} curve_get_dy_reth_wei", allow_zero=False
    )
    reth_burned = _strict_uint256(
        obs.reth_burned_wei, f"size {size_eth} reth_burned_wei", allow_zero=False
    )
    eth_value = _strict_uint256(
        obs.reth_get_eth_value_wei, f"size {size_eth} reth_get_eth_value_wei", allow_zero=False
    )
    eth_redeemed = _strict_uint256(
        obs.evm_eth_redeemed_wei, f"size {size_eth} evm_eth_redeemed_wei", allow_zero=False
    )
    eth_profit = _strict_uint256(
        obs.eth_profit_wei, f"size {size_eth} eth_profit_wei", allow_zero=True
    )
    exec_delta = _strict_uint256(
        obs.executor_eth_delta_wei, f"size {size_eth} executor_eth_delta_wei", allow_zero=True
    )
    cb_delta = _strict_uint256(
        obs.coinbase_eth_delta_wei, f"size {size_eth} coinbase_eth_delta_wei", allow_zero=True
    )
    burn_events = _strict_int(
        obs.tokens_burned_event_count,
        f"size {size_eth} tokens_burned_event_count",
        low=0,
        high=64,
    )
    post_allow = _strict_uint256(
        obs.post_tx_wsteth_allowance_wei,
        f"size {size_eth} post_tx_wsteth_allowance_wei",
        allow_zero=True,
    )
    post_wsteth = _strict_uint256(
        obs.post_tx_executor_wsteth_balance_wei,
        f"size {size_eth} post_tx_executor_wsteth_balance_wei",
        allow_zero=True,
    )
    post_reth = _strict_uint256(
        obs.post_tx_executor_reth_balance_wei,
        f"size {size_eth} post_tx_executor_reth_balance_wei",
        allow_zero=True,
    )

    if wsteth_out < min_wsteth:
        raise ValueError(f"size {size_eth} actual_wsteth_out_wei < min_wsteth_out_wei")
    if reth_burned < min_reth:
        raise ValueError(f"size {size_eth} reth_burned_wei < min_reth_out_wei")
    if eth_profit < min_profit:
        raise ValueError(f"size {size_eth} eth_profit_wei < min_profit_wei")

    eth_owed = eth_redeemed - bribe_wei - eth_profit
    if eth_owed <= 0 or eth_owed > eth_flash_in_wei:
        raise ValueError(
            f"size {size_eth} derived eth_owed_wei ({eth_owed}) out of bounds "
            f"(1..{eth_flash_in_wei})"
        )

    reth_drift_wei = reth_burned - get_dy
    reth_drift_bps = compute_parity_drift_bps(abs(reth_drift_wei), get_dy)
    burn_drift_wei = eth_redeemed - eth_value

    offline_lb_int: int | None = (
        None if curve_ref is None else curve_ref.oracle.quote_exact_in(wsteth_out)
    )
    offline_lb_conservative: bool | None = (
        None if offline_lb_int is None else (offline_lb_int <= reth_burned)
    )

    return {
        "size_eth": size_eth,
        "eth_flash_in_wei": str(eth_flash_in_wei),
        "executed": True,
        "natural_spread_positive": True,
        "revert_reason": None,
        "calldata_bytes": int(cd_metrics["calldata_bytes"]),
        "calldata_selector_hex": ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR_HEX,
        "calldata_zero_bytes": int(cd_metrics["calldata_zero_bytes"]),
        "calldata_non_zero_bytes": int(cd_metrics["calldata_non_zero_bytes"]),
        "eip2028_calldata_gas": int(cd_metrics["eip2028_calldata_gas"]),
        "eip7623_tx_gas_floor": int(cd_metrics["eip7623_tx_gas_floor"]),
        "min_wsteth_out_wei": str(min_wsteth),
        "min_reth_out_wei": str(min_reth),
        "reth_burn_wei": str(reth_burn_cap),
        "coinbase_bribe_wei": str(bribe_wei),
        "deadline": deadline,
        "min_profit_wei": str(min_profit),
        "monolithic_tx_gas_used": tx_gas,
        "gas_delta_vs_470k": tx_gas - WAVE63_65_CONSERVATIVE_BASE_GAS,
        "gas_savings_vs_standalone_peak_491974": WAVE66_STANDALONE_PEAK_GAS - tx_gas,
        "gas_savings_vs_standalone_495k": WAVE66_STANDALONE_CALIBRATED_BASE_GAS - tx_gas,
        "actual_wsteth_out_wei": str(wsteth_out),
        "curve_get_dy_reth_wei": str(get_dy),
        "reth_burned_wei": str(reth_burned),
        "reth_vs_get_dy_drift_wei": str(reth_drift_wei),
        "reth_vs_get_dy_drift_bps": reth_drift_bps,
        "exact_0wei_curve_parity": reth_drift_wei == 0,
        "within_1bps_curve_parity": reth_drift_bps <= PARITY_TOLERANCE_BPS,
        "reth_get_eth_value_wei": str(eth_value),
        "evm_eth_redeemed_wei": str(eth_redeemed),
        "burn_eth_drift_wei": str(burn_drift_wei),
        "burn_eth_parity_0wei": burn_drift_wei == 0,
        "eth_owed_wei": str(eth_owed),
        "eth_profit_wei": str(eth_profit),
        "executor_eth_delta_wei": str(exec_delta),
        "executor_eth_profit_match_0wei": exec_delta == eth_profit,
        "coinbase_eth_delta_wei": str(cb_delta),
        "coinbase_bribe_match_0wei": cb_delta == bribe_wei,
        "tokens_burned_event_count": burn_events,
        "post_tx_wsteth_allowance_wei": str(post_allow),
        "post_tx_executor_wsteth_balance_wei": str(post_wsteth),
        "post_tx_executor_reth_balance_wei": str(post_reth),
        "zero_allowance_and_residual_verified": (
            post_allow == 0 and post_wsteth == 0 and post_reth == 0
        ),
        "offline_lower_bound_reth_wei": (None if offline_lb_int is None else str(offline_lb_int)),
        "offline_lower_bound_conservative": offline_lb_conservative,
    }


def _compute_summary(size_rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    total_count = len(size_rows)
    executed_rows = [row for row in size_rows if row["executed"] is True]
    executed_count = len(executed_rows)
    failed_count = total_count - executed_count
    if executed_count == 0:
        raise ValueError(
            "at least one monolithic drill size must execute cleanly to calibrate gas and parity"
        )

    tx_gases = [int(row["monolithic_tx_gas_used"]) for row in executed_rows]
    drift_bps_list = [int(row["reth_vs_get_dy_drift_bps"]) for row in executed_rows]
    abs_drift_wei_list = [abs(int(row["reth_vs_get_dy_drift_wei"], 10)) for row in executed_rows]

    min_gas = min(tx_gases)
    median_gas = _lower_median(tx_gases)
    max_gas = max(tx_gases)
    recommended_gas = compute_recommended_monolithic_tx_base_gas(
        max_gas,
        safety_buffer=RECOMMENDED_GAS_SAFETY_BUFFER,
        step=RECOMMENDED_GAS_STEP,
    )
    verdict = classify_monolithic_gas_verdict(
        recommended_gas,
        conservative_470k_gas=WAVE63_65_CONSERVATIVE_BASE_GAS,
        standalone_495k_gas=WAVE66_STANDALONE_CALIBRATED_BASE_GAS,
    )

    lb_results = [
        bool(row["offline_lower_bound_conservative"])
        for row in executed_rows
        if row["offline_lower_bound_conservative"] is not None
    ]

    return {
        "total_size_count": total_count,
        "executed_size_count": executed_count,
        "failed_size_count": failed_count,
        "all_sizes_executed": executed_count == total_count,
        "all_natural_spread_positive": all(
            row["natural_spread_positive"] is True for row in size_rows
        ),
        "all_exact_0wei_curve_parity": all(
            row["exact_0wei_curve_parity"] is True for row in executed_rows
        ),
        "all_within_1bps_curve_parity": all(
            row["within_1bps_curve_parity"] is True for row in executed_rows
        ),
        "all_burn_eth_parity_0wei": all(
            row["burn_eth_parity_0wei"] is True for row in executed_rows
        ),
        "all_executor_profit_match_0wei": all(
            row["executor_eth_profit_match_0wei"] is True for row in executed_rows
        ),
        "all_coinbase_bribe_match_0wei": all(
            row["coinbase_bribe_match_0wei"] is True for row in executed_rows
        ),
        "all_zero_allowance_and_residual_verified": all(
            row["zero_allowance_and_residual_verified"] is True for row in executed_rows
        ),
        "all_single_tokens_burned_event": all(
            row["tokens_burned_event_count"] == 1 for row in executed_rows
        ),
        "max_reth_vs_get_dy_drift_bps": max(drift_bps_list),
        "max_abs_reth_vs_get_dy_drift_wei": str(max(abs_drift_wei_list)),
        "min_monolithic_tx_gas_used": min_gas,
        "median_monolithic_tx_gas_used": median_gas,
        "max_monolithic_tx_gas_used": max_gas,
        "max_gas_delta_vs_470k": max_gas - WAVE63_65_CONSERVATIVE_BASE_GAS,
        "max_gas_savings_vs_standalone_peak_491974": WAVE66_STANDALONE_PEAK_GAS - max_gas,
        "recommended_monolithic_tx_base_gas": recommended_gas,
        "recommended_gas_delta_vs_470k": recommended_gas - WAVE63_65_CONSERVATIVE_BASE_GAS,
        "gas_savings_vs_standalone_495k": WAVE66_STANDALONE_CALIBRATED_BASE_GAS - recommended_gas,
        "gas_verdict": verdict,
        "offline_lower_bound_compared_count": len(lb_results),
        "all_offline_lower_bound_conservative": None if not lb_results else all(lb_results),
    }


def build_reth_curve_monolithic_anvil_drill_report(
    *,
    capture_mode: str,
    anvil_backend: str,
    hardfork: str,
    chain_id: int,
    fork_block_number: int,
    fork_block_hash: str,
    fork_parent_hash: str,
    fork_block_timestamp: int,
    fork_base_fee_wei: int,
    deployed_executor_address: str,
    executor_artifact: ExecutorArtifactSnapshot,
    coin0_address: str,
    coin1_address: str,
    curve_wsteth_reserve_wei: int,
    curve_reth_reserve_wei: int,
    steth_per_token_wad: int,
    reth_exchange_rate_wad: int,
    reth_collateral_before_topup_wei: int,
    reth_collateral_topup_added_wei: int,
    observations: Sequence[MonolithicSizeDrillObservation],
    fork_owner_address: str = DEFAULT_FORK_OWNER_ADDRESS,
    fork_operator_address: str = DEFAULT_FORK_OPERATOR_ADDRESS,
    fork_guardian_address: str = DEFAULT_FORK_GUARDIAN_ADDRESS,
    fork_treasury_address: str = DEFAULT_FORK_TREASURY_ADDRESS,
    fork_revenue_sink_address: str = DEFAULT_FORK_REVENUE_SINK_ADDRESS,
    fork_coinbase_address: str = DEFAULT_FORK_COINBASE_ADDRESS,
    executor_max_bribe_wei: int = DEFAULT_EXECUTOR_MAX_BRIBE_WEI,
    drill_coinbase_bribe_wei: int = DEFAULT_DRILL_COINBASE_BRIBE_WEI,
    bribe_min_gross_profit_wei: int = DEFAULT_BRIBE_MIN_GROSS_PROFIT_WEI,
    backfill_sizes_eth: Sequence[int] = DEFAULT_BACKFILL_SIZES_ETH,
    backfill_base_fees_gwei_hundredths: Sequence[int] = DEFAULT_BACKFILL_BASE_FEES_GWEI_HUNDREDTHS,
    fork_url_redacted: str | None = None,
    offline_fixture_file_sha256: str | None = None,
    artifact_file_sha256: str | None = None,
    curve_venues_report: Mapping[str, Any] | None = None,
    curve_venues_file_sha256: str | None = None,
    existing_disjoint_eval_report: Mapping[str, Any] | None = None,
    existing_disjoint_eval_file_sha256: str | None = None,
) -> dict[str, Any]:
    """Build and canonically seal an ``oasis.reth-curve-monolithic-anvil-drill.v1`` report."""
    if capture_mode not in VALID_CAPTURE_MODES:
        raise ValueError(f"unsupported capture_mode: {capture_mode!r}")
    if anvil_backend not in VALID_ANVIL_BACKENDS:
        raise ValueError(f"unsupported anvil_backend: {anvil_backend!r}")
    if capture_mode == CAPTURE_MODE_OFFLINE_FIXTURE:
        if anvil_backend != ANVIL_BACKEND_OFFLINE:
            raise ValueError("offline_fixture capture_mode requires anvil_backend='offline'")
        if fork_url_redacted is not None:
            raise ValueError("offline_fixture capture_mode requires fork_url_redacted=None")
    else:
        if anvil_backend == ANVIL_BACKEND_OFFLINE:
            raise ValueError("live_osaka_fork capture_mode requires anvil_backend in local|docker")
        if (
            type(fork_url_redacted) is not str
            or _REDACTED_FORK_URL_RE.fullmatch(fork_url_redacted) is None
        ):
            raise ValueError(
                f"live_osaka_fork requires valid redacted fork_url, got {fork_url_redacted!r}"
            )
        if offline_fixture_file_sha256 is not None:
            raise ValueError(
                "live_osaka_fork capture_mode requires offline_fixture_file_sha256=None"
            )

    if hardfork not in SUPPORTED_HARDFORKS:
        raise ValueError(f"unsupported hardfork: {hardfork!r}")
    chain_id_int = _strict_int(chain_id, "chain_id", low=CHAIN_ID, high=CHAIN_ID)
    block_num = _strict_int(fork_block_number, "fork_block_number", low=1, high=UINT64_MAX)
    block_hash_norm = _normalize_hash32(fork_block_hash, "fork_block_hash", allow_zero=False)
    parent_hash_norm = _normalize_hash32(fork_parent_hash, "fork_parent_hash", allow_zero=True)
    block_ts = _strict_int(fork_block_timestamp, "fork_block_timestamp", low=0, high=UINT64_MAX)
    base_fee = _strict_uint256(fork_base_fee_wei, "fork_base_fee_wei", allow_zero=True)

    if not isinstance(executor_artifact, ExecutorArtifactSnapshot):
        raise TypeError("executor_artifact must be an ExecutorArtifactSnapshot")
    exec_addr = _normalize_lower_address(deployed_executor_address, "deployed_executor_address")
    owner_addr = _normalize_lower_address(fork_owner_address, "fork_owner_address")
    operator_addr = _normalize_lower_address(fork_operator_address, "fork_operator_address")
    guardian_addr = _normalize_lower_address(fork_guardian_address, "fork_guardian_address")
    treasury_addr = _normalize_lower_address(fork_treasury_address, "fork_treasury_address")
    rev_sink_addr = _normalize_lower_address(fork_revenue_sink_address, "fork_revenue_sink_address")
    coinbase_addr = _normalize_lower_address(fork_coinbase_address, "fork_coinbase_address")
    role_addrs = (
        exec_addr,
        owner_addr,
        operator_addr,
        guardian_addr,
        treasury_addr,
        rev_sink_addr,
        coinbase_addr,
    )
    if len(set(role_addrs)) != len(role_addrs):
        raise ValueError("executor and local-fork role addresses must all be pairwise distinct")
    protocol_addrs = {
        RETH_ADDRESS,
        WSTETH_ADDRESS,
        CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
        EKUBO_CORE_ADDRESS,
        UNIV4_POOL_MANAGER_ADDRESS,
    }
    if any(addr in protocol_addrs for addr in role_addrs):
        raise ValueError("executor and local-fork role addresses must not collide with protocols")

    coin0_norm = _normalize_lower_address(coin0_address, "coin0_address")
    coin1_norm = _normalize_lower_address(coin1_address, "coin1_address")
    if coin0_norm != WSTETH_ADDRESS or coin1_norm != RETH_ADDRESS:
        raise ValueError(
            f"Curve pool {CURVE_WSTETH_RETH_CRYPTO_ADDRESS} coin identity mismatch: "
            f"got ({coin0_norm}, {coin1_norm}), expected ({WSTETH_ADDRESS}, {RETH_ADDRESS})"
        )

    wsteth_res = _strict_uint256(curve_wsteth_reserve_wei, "curve_wsteth_reserve_wei")
    reth_res = _strict_uint256(curve_reth_reserve_wei, "curve_reth_reserve_wei")
    steth_rate = _strict_uint256(steth_per_token_wad, "steth_per_token_wad", allow_zero=False)
    reth_rate = _strict_uint256(reth_exchange_rate_wad, "reth_exchange_rate_wad", allow_zero=False)
    reth_before = _strict_uint256(
        reth_collateral_before_topup_wei, "reth_collateral_before_topup_wei"
    )
    reth_added = _strict_uint256(reth_collateral_topup_added_wei, "reth_collateral_topup_added_wei")
    reth_after = reth_before + reth_added
    if reth_after > UINT256_MAX:
        raise ValueError("reth_collateral_after_topup_wei exceeds uint256 max")
    topup_applied = reth_added > 0

    max_bribe = _strict_int(
        executor_max_bribe_wei, "executor_max_bribe_wei", low=0, high=UINT64_MAX
    )
    drill_bribe = _strict_int(
        drill_coinbase_bribe_wei, "drill_coinbase_bribe_wei", low=0, high=max_bribe
    )
    min_gross_bribe = _strict_uint256(
        bribe_min_gross_profit_wei, "bribe_min_gross_profit_wei", allow_zero=True
    )

    fixture_sha = _normalize_sha256_opt(offline_fixture_file_sha256, "offline_fixture_file_sha256")
    art_sha = _normalize_sha256_opt(artifact_file_sha256, "artifact_file_sha256")

    if not observations:
        raise ValueError("observations must be non-empty")
    sizes_eth = validate_drill_sizes_eth([obs.size_eth for obs in observations])

    curve_ref: CurveVenuesReference | None = None
    curve_ref_section: dict[str, Any] | None = None
    if curve_venues_report is not None:
        curve_ref = extract_curve_venues_reference(
            curve_venues_report,
            file_sha256=curve_venues_file_sha256,
            target_pool_key=CURVE_POOL_KEY,
        )
        same_block = curve_ref.block_number == block_num
        if same_block and curve_ref.block_hash != block_hash_norm:
            raise ValueError(
                f"same-block hash mismatch between fork ({block_hash_norm}) and "
                f"curve_venues_report ({curve_ref.block_hash})"
            )
        rate_match: bool | None = (
            None
            if curve_ref.probe_steth_per_token_wad is None
            else (curve_ref.probe_steth_per_token_wad == steth_rate)
        )
        curve_ref_section = {
            "schema": CURVE_VENUES_PROBE_SCHEMA,
            "report_sha256": curve_ref.report_sha256,
            "file_sha256": curve_ref.file_sha256,
            "block_number": curve_ref.block_number,
            "block_hash": curve_ref.block_hash,
            "same_block_as_fork": same_block,
            "block_drift_vs_fork": block_num - curve_ref.block_number,
            "pool_key": curve_ref.pool_key,
            "pool_address": curve_ref.pool_address,
            "probe_steth_per_token_wad": (
                None
                if curve_ref.probe_steth_per_token_wad is None
                else str(curve_ref.probe_steth_per_token_wad)
            ),
            "steth_per_token_match_0wei": rate_match,
            "curve_ladder_model": curve_ref.oracle.to_model_dict(),
        }

    size_rows = [_build_size_drill_row(obs, curve_ref=curve_ref) for obs in observations]
    summary = _compute_summary(size_rows)

    backfill = compute_calibrated_gas_backfill_sensitivity(
        recommended_monolithic_tx_base_gas=int(summary["recommended_monolithic_tx_base_gas"]),
        conservative_470k_gas=WAVE63_65_CONSERVATIVE_BASE_GAS,
        standalone_495k_gas=WAVE66_STANDALONE_CALIBRATED_BASE_GAS,
        sizes_eth=backfill_sizes_eth,
        base_fees_gwei_hundredths=backfill_base_fees_gwei_hundredths,
        existing_disjoint_eval_report=existing_disjoint_eval_report,
        existing_disjoint_eval_file_sha256=existing_disjoint_eval_file_sha256,
    )
    disjoint_sha: str | None = (
        None
        if backfill["disjoint_eval_backfill"] is None
        else str(backfill["disjoint_eval_backfill"]["disjoint_eval_report_sha256"])
    )

    ekubo_pool_id = derive_ekubo_twohop_pool_id(WSTETH_ADDRESS, EKUBO_ETH_WSTETH_POOL_CONFIG)
    binding_sha = compute_monolithic_drill_binding_sha256(
        chain_id=chain_id_int,
        fork_block_number=block_num,
        fork_block_hash=block_hash_norm,
        deployed_executor_address=exec_addr,
        runtime_bytecode_keccak256=executor_artifact.runtime_bytecode_keccak256,
        curve_pool_address=CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
        ekubo_eth_wsteth_pool_config=EKUBO_ETH_WSTETH_POOL_CONFIG,
        sizes_eth=sizes_eth,
        curve_venues_report_sha256=None if curve_ref is None else curve_ref.report_sha256,
        disjoint_eval_report_sha256=disjoint_sha,
    )

    body: dict[str, Any] = {
        "schema": MONOLITHIC_DRILL_SCHEMA,
        "disclaimer": DISCLAIMER,
        "provenance": {
            "capture_mode": capture_mode,
            "anvil_backend": anvil_backend,
            "hardfork": hardfork,
            "chain_id": chain_id_int,
            "fork_block_number": block_num,
            "fork_block_hash": block_hash_norm,
            "fork_parent_hash": parent_hash_norm,
            "fork_block_timestamp": block_ts,
            "fork_block_utc": format_utc_timestamp(block_ts),
            "fork_base_fee_wei": str(base_fee),
            "fork_url_redacted": fork_url_redacted,
            "offline_fixture_file_sha256": fixture_sha,
            "artifact_file_sha256": art_sha,
            "ekubo_core_address": EKUBO_CORE_ADDRESS,
            "univ4_pool_manager_address": UNIV4_POOL_MANAGER_ADDRESS,
            "ekubo_eth_wsteth_pool_config": EKUBO_ETH_WSTETH_POOL_CONFIG,
            "ekubo_eth_wsteth_pool_id": ekubo_pool_id,
            "curve_pool_key": CURVE_POOL_KEY,
            "curve_pool_address": CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
            "wsteth_address": WSTETH_ADDRESS,
            "reth_address": RETH_ADDRESS,
            "deployed_executor_address": exec_addr,
            "fork_owner_address": owner_addr,
            "fork_operator_address": operator_addr,
            "fork_guardian_address": guardian_addr,
            "fork_treasury_address": treasury_addr,
            "fork_revenue_sink_address": rev_sink_addr,
            "fork_coinbase_address": coinbase_addr,
            "packed_selector_hex": ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR_HEX,
            "packed_calldata_bytes": ATOMIC_EKUBO_WSTETH_CURVE_PACKED_CALLDATA_BYTES,
            "selectors": dict(CANONICAL_SELECTOR_HEX),
            "real_state_only": False,
            "synthetic_fork_funding": True,
            "impersonation_loopback_only": True,
            "synthetic_reth_topup_applied": topup_applied,
            "synthetic_price_subsidy_applied": False,
            "drill_binding_sha256": binding_sha,
        },
        "executor_artifact": executor_artifact.to_dict(),
        "parameters": {
            "sizes_eth": list(sizes_eth),
            "wave63_65_conservative_base_gas": WAVE63_65_CONSERVATIVE_BASE_GAS,
            "wave66_standalone_peak_gas": WAVE66_STANDALONE_PEAK_GAS,
            "wave66_standalone_calibrated_base_gas": WAVE66_STANDALONE_CALIBRATED_BASE_GAS,
            "recommended_gas_safety_buffer": RECOMMENDED_GAS_SAFETY_BUFFER,
            "recommended_gas_step": RECOMMENDED_GAS_STEP,
            "parity_tolerance_bps": PARITY_TOLERANCE_BPS,
            "executor_max_bribe_wei": str(max_bribe),
            "drill_coinbase_bribe_wei": str(drill_bribe),
            "bribe_min_gross_profit_wei": str(min_gross_bribe),
            "backfill_sizes_eth": list(backfill["sizes_eth"]),
            "backfill_base_fees_gwei_hundredths": list(backfill["base_fees_gwei_hundredths"]),
        },
        "protocol_state": {
            "coin0_address": WSTETH_ADDRESS,
            "coin1_address": RETH_ADDRESS,
            "coin_identity_verified": True,
            "curve_wsteth_reserve_wei": str(wsteth_res),
            "curve_reth_reserve_wei": str(reth_res),
            "steth_per_token_wad": str(steth_rate),
            "reth_exchange_rate_wad": str(reth_rate),
            "reth_collateral_before_topup_wei": str(reth_before),
            "reth_collateral_topup_added_wei": str(reth_added),
            "reth_collateral_after_topup_wei": str(reth_after),
        },
        "curve_venues_reference": curve_ref_section,
        "size_drills": size_rows,
        "summary": summary,
        "gas_backfill_sensitivity": backfill,
        "shadow_only": True,
        "observation_only": True,
        "local_fork_only": True,
        "rpc_cost_usd_micros": 0,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    if _contains_float(body):
        raise RuntimeError("internal float contamination detected while sealing report")
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


# ---------------------------------------------------------------------------
# Fail-closed verifier
# ---------------------------------------------------------------------------


def _verify_curve_venues_reference_section(
    ref: object,
    *,
    fork_block_number: int,
    fork_block_hash: str,
    steth_per_token_wad: int,
) -> tuple[bool, CurveLadderOracle | None, str | None]:
    if ref is None:
        return True, None, None
    if not isinstance(ref, Mapping) or set(ref.keys()) != _CURVE_VENUES_REF_KEYS:
        return False, None, None
    if (
        ref["schema"] != CURVE_VENUES_PROBE_SCHEMA
        or type(ref["report_sha256"]) is not str
        or _SHA256_RE.fullmatch(ref["report_sha256"]) is None
    ):
        return False, None, None
    file_sha = ref["file_sha256"]
    if file_sha is not None and (
        type(file_sha) is not str or _SHA256_RE.fullmatch(file_sha) is None
    ):
        return False, None, None
    ref_block = ref["block_number"]
    ref_hash = ref["block_hash"]
    if (
        not _is_strict_int(ref_block, low=1, high=UINT64_MAX)
        or type(ref_hash) is not str
        or _LOWER_HASH32_RE.fullmatch(ref_hash) is None
        or ref_hash == ZERO_HASH32
    ):
        return False, None, None
    same_block = ref_block == fork_block_number
    if (
        ref["same_block_as_fork"] is not same_block
        or not _is_strict_int(ref["block_drift_vs_fork"])
        or ref["block_drift_vs_fork"] != fork_block_number - ref_block
        or (same_block and ref_hash != fork_block_hash)
    ):
        return False, None, None
    if ref["pool_key"] != CURVE_POOL_KEY or ref["pool_address"] != CURVE_WSTETH_RETH_CRYPTO_ADDRESS:
        return False, None, None

    probe_rate_raw = ref["probe_steth_per_token_wad"]
    if probe_rate_raw is None:
        if ref["steth_per_token_match_0wei"] is not None:
            return False, None, None
    else:
        probe_rate_int = _parse_dec_str(probe_rate_raw, positive=True)
        if probe_rate_int is None or probe_rate_int > UINT256_MAX:
            return False, None, None
        if ref["steth_per_token_match_0wei"] is not (probe_rate_int == steth_per_token_wad):
            return False, None, None

    model = ref["curve_ladder_model"]
    if not isinstance(model, Mapping):
        return False, None, None
    expected_model_keys = {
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
    if set(model.keys()) != expected_model_keys:
        return False, None, None
    if (
        model["pool_key"] != CURVE_POOL_KEY
        or model["pool_address"] != CURVE_WSTETH_RETH_CRYPTO_ADDRESS
        or model["interpolation_mode"] != CURVE_INTERPOLATION_MODE
        or model["extrapolation_permitted"] is not False
    ):
        return False, None, None
    reth_res = _parse_dec_str(model["reth_reserve_wei"])
    max_util = model["max_safe_reserve_utilization_bps"]
    max_safe_size = model["max_safe_size_eth"]
    raw_knots = model["knots"]
    if (
        reth_res is None
        or reth_res > UINT256_MAX
        or not _is_strict_int(max_util, low=1, high=MAX_SAFE_RESERVE_UTILIZATION_BPS)
        or (max_safe_size is not None and not _is_strict_int(max_safe_size, low=1))
        or not isinstance(raw_knots, list)
        or not raw_knots
    ):
        return False, None, None
    if raw_knots[0] != {
        "size_eth": 0,
        "wsteth_in_wei": "0",
        "reth_out_wei": "0",
        "reserve_utilization_bps": 0,
    }:
        return False, None, None

    safe_knots: list[CurveLadderKnot] = []
    for k in raw_knots[1:]:
        if not isinstance(k, Mapping):
            return False, None, None
        if set(k.keys()) != {
            "size_eth",
            "wsteth_in_wei",
            "reth_out_wei",
            "reserve_utilization_bps",
        }:
            return False, None, None
        k_size = k["size_eth"]
        k_in = _parse_dec_str(k["wsteth_in_wei"], positive=True)
        k_out = _parse_dec_str(k["reth_out_wei"], positive=True)
        k_util = k["reserve_utilization_bps"]
        if (
            not _is_strict_int(k_size, low=1, high=MAX_DRILL_SIZE_ETH)
            or k_in is None
            or k_out is None
            or k_in > UINT256_MAX
            or k_out > UINT256_MAX
            or reth_res == 0
            or not _is_strict_int(k_util, low=0, high=max_util)
            or k_util != (k_out * BPS_SCALE) // reth_res
        ):
            return False, None, None
        safe_knots.append(
            CurveLadderKnot(
                size_eth=k_size,
                wsteth_in_wei=k_in,
                reth_out_wei=k_out,
                reserve_utilization_bps=k_util,
            )
        )
    try:
        rebuilt_oracle = CurveLadderOracle(
            pool_key=CURVE_POOL_KEY,
            pool_address=CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
            pool_type="cryptoswap_ng_2coin",
            get_dy_abi="get_dy(uint256,uint256,uint256)",
            reth_reserve_wei=reth_res,
            max_safe_reserve_utilization_bps=max_util,
            max_safe_size_eth=max_safe_size,
            safe_knots=safe_knots,
        )
    except ValueError:
        return False, None, None
    if rebuilt_oracle.to_model_dict() != dict(model):
        return False, None, None
    return True, rebuilt_oracle, str(ref["report_sha256"])


def _verify_executor_artifact_section(art: object) -> bool:
    if not isinstance(art, Mapping) or set(art.keys()) != _EXECUTOR_ARTIFACT_KEYS:
        return False
    rt_bytes = art["runtime_bytecode_bytes"]
    cr_bytes = art["creation_bytecode_bytes"]
    deploy_gas = art["deploy_gas_used"]
    return not (
        art["contract_name"] != INCUMBENT_EXECUTOR_CONTRACT_NAME
        or not _is_strict_int(rt_bytes, low=1, high=EIP170_LIMIT_BYTES)
        or not _is_strict_int(art["eip170_limit_bytes"])
        or art["eip170_limit_bytes"] != EIP170_LIMIT_BYTES
        or not _is_strict_int(art["remaining_eip170_margin_bytes"])
        or art["remaining_eip170_margin_bytes"] != EIP170_LIMIT_BYTES - rt_bytes
        or art["within_eip170_limit"] is not True
        or not _is_strict_int(cr_bytes, low=1, high=EIP3860_INITCODE_LIMIT_BYTES)
        or not _is_strict_int(art["eip3860_initcode_limit_bytes"])
        or art["eip3860_initcode_limit_bytes"] != EIP3860_INITCODE_LIMIT_BYTES
        or not _is_strict_int(art["remaining_eip3860_margin_bytes"])
        or art["remaining_eip3860_margin_bytes"] != EIP3860_INITCODE_LIMIT_BYTES - cr_bytes
        or art["within_eip3860_limit"] is not True
        or type(art["runtime_bytecode_keccak256"]) is not str
        or _LOWER_HASH32_RE.fullmatch(art["runtime_bytecode_keccak256"]) is None
        or art["runtime_bytecode_keccak256"] == ZERO_HASH32
        or type(art["runtime_bytecode_sha256"]) is not str
        or _SHA256_RE.fullmatch(art["runtime_bytecode_sha256"]) is None
        or type(art["creation_bytecode_keccak256"]) is not str
        or _LOWER_HASH32_RE.fullmatch(art["creation_bytecode_keccak256"]) is None
        or art["creation_bytecode_keccak256"] == ZERO_HASH32
        or type(art["creation_bytecode_sha256"]) is not str
        or _SHA256_RE.fullmatch(art["creation_bytecode_sha256"]) is None
        or not _is_strict_int(deploy_gas, low=MIN_RECEIPT_GAS_USED, high=MAX_RECEIPT_GAS_USED)
        or art["owner_setup_verified"] is not True
    )


def _verify_size_row(
    row: object,
    *,
    expected_size_eth: int,
    oracle: CurveLadderOracle | None,
) -> bool:
    if not isinstance(row, Mapping) or set(row.keys()) != _SIZE_DRILL_ROW_KEYS:
        return False
    if not _is_strict_int(row["size_eth"]) or row["size_eth"] != expected_size_eth:
        return False
    eth_flash = expected_size_eth * WAD
    if row["eth_flash_in_wei"] != str(eth_flash) or eth_flash > MAX_INT128_U128:
        return False
    if type(row["executed"]) is not bool or type(row["natural_spread_positive"]) is not bool:
        return False

    min_wsteth = _parse_dec_str(row["min_wsteth_out_wei"], positive=True)
    min_reth = _parse_dec_str(row["min_reth_out_wei"], positive=True)
    reth_burn_cap = _parse_dec_str(row["reth_burn_wei"], positive=True)
    bribe_wei = _parse_dec_str(row["coinbase_bribe_wei"])
    deadline = row["deadline"]
    min_profit = _parse_dec_str(row["min_profit_wei"])
    if (
        min_wsteth is None
        or min_reth is None
        or reth_burn_cap is None
        or bribe_wei is None
        or min_profit is None
        or min_wsteth > UINT128_MAX
        or min_reth > UINT128_MAX
        or reth_burn_cap > UINT128_MAX
        or reth_burn_cap < min_reth
        or bribe_wei > UINT64_MAX
        or not _is_strict_int(deadline, low=1, high=UINT64_MAX)
        or min_profit > UINT64_MAX
    ):
        return False

    # Re-encode exact 146 B packed calldata and verify EIP-2028/EIP-7623 gas metrics.
    try:
        intent = EkuboWstethCurvePackedIntent(
            eth_flash_in_wei=eth_flash,
            min_wsteth_out_wei=min_wsteth,
            min_reth_out_wei=min_reth,
            reth_burn_wei=reth_burn_cap,
            coinbase_bribe_wei=bribe_wei,
            deadline=deadline,
            min_profit_wei=min_profit,
            ekubo_pool_config=EKUBO_ETH_WSTETH_POOL_CONFIG,
            curve_pool_address=CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
            i_index=CURVE_COINS_WSTETH_INDEX,
            j_index=CURVE_COINS_RETH_INDEX,
        )
        cd_metrics = compute_calldata_gas_metrics(encode_packed_ekubo_wsteth_curve_calldata(intent))
    except ValueError, RuntimeError:
        return False

    if (
        not _is_strict_int(row["calldata_bytes"])
        or row["calldata_bytes"] != cd_metrics["calldata_bytes"]
        or row["calldata_selector_hex"] != ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR_HEX
        or not _is_strict_int(row["calldata_zero_bytes"])
        or row["calldata_zero_bytes"] != cd_metrics["calldata_zero_bytes"]
        or not _is_strict_int(row["calldata_non_zero_bytes"])
        or row["calldata_non_zero_bytes"] != cd_metrics["calldata_non_zero_bytes"]
        or not _is_strict_int(row["eip2028_calldata_gas"])
        or row["eip2028_calldata_gas"] != cd_metrics["eip2028_calldata_gas"]
        or not _is_strict_int(row["eip7623_tx_gas_floor"])
        or row["eip7623_tx_gas_floor"] != cd_metrics["eip7623_tx_gas_floor"]
    ):
        return False

    if row["executed"] is False:
        reason = row["revert_reason"]
        if type(reason) is not str or not reason.strip() or bribe_wei != 0:
            return False
        for opt_diag in ("curve_get_dy_reth_wei", "reth_get_eth_value_wei"):
            val = row[opt_diag]
            if val is not None:
                parsed = _parse_dec_str(val)
                if parsed is None or parsed > UINT256_MAX:
                    return False
        must_be_none = (
            "monolithic_tx_gas_used",
            "gas_delta_vs_470k",
            "gas_savings_vs_standalone_peak_491974",
            "gas_savings_vs_standalone_495k",
            "actual_wsteth_out_wei",
            "reth_burned_wei",
            "reth_vs_get_dy_drift_wei",
            "reth_vs_get_dy_drift_bps",
            "exact_0wei_curve_parity",
            "within_1bps_curve_parity",
            "evm_eth_redeemed_wei",
            "burn_eth_drift_wei",
            "burn_eth_parity_0wei",
            "eth_owed_wei",
            "eth_profit_wei",
            "executor_eth_delta_wei",
            "executor_eth_profit_match_0wei",
            "coinbase_eth_delta_wei",
            "coinbase_bribe_match_0wei",
            "tokens_burned_event_count",
            "post_tx_wsteth_allowance_wei",
            "post_tx_executor_wsteth_balance_wei",
            "post_tx_executor_reth_balance_wei",
            "zero_allowance_and_residual_verified",
            "offline_lower_bound_reth_wei",
            "offline_lower_bound_conservative",
        )
        return all(row[k] is None for k in must_be_none)

    if row["revert_reason"] is not None or row["natural_spread_positive"] is not True:
        return False

    tx_gas = row["monolithic_tx_gas_used"]
    if not _is_strict_int(tx_gas, low=MIN_RECEIPT_GAS_USED, high=MAX_RECEIPT_GAS_USED):
        return False
    if (
        not _is_strict_int(row["gas_delta_vs_470k"])
        or row["gas_delta_vs_470k"] != tx_gas - WAVE63_65_CONSERVATIVE_BASE_GAS
        or not _is_strict_int(row["gas_savings_vs_standalone_peak_491974"])
        or row["gas_savings_vs_standalone_peak_491974"] != WAVE66_STANDALONE_PEAK_GAS - tx_gas
        or not _is_strict_int(row["gas_savings_vs_standalone_495k"])
        or row["gas_savings_vs_standalone_495k"] != WAVE66_STANDALONE_CALIBRATED_BASE_GAS - tx_gas
    ):
        return False

    wsteth_out = _parse_dec_str(row["actual_wsteth_out_wei"], positive=True)
    get_dy = _parse_dec_str(row["curve_get_dy_reth_wei"], positive=True)
    reth_burned = _parse_dec_str(row["reth_burned_wei"], positive=True)
    eth_val = _parse_dec_str(row["reth_get_eth_value_wei"], positive=True)
    eth_red = _parse_dec_str(row["evm_eth_redeemed_wei"], positive=True)
    eth_owed = _parse_dec_str(row["eth_owed_wei"], positive=True)
    eth_profit = _parse_dec_str(row["eth_profit_wei"])
    exec_delta = _parse_dec_str(row["executor_eth_delta_wei"])
    cb_delta = _parse_dec_str(row["coinbase_eth_delta_wei"])
    post_allow = _parse_dec_str(row["post_tx_wsteth_allowance_wei"])
    post_wsteth = _parse_dec_str(row["post_tx_executor_wsteth_balance_wei"])
    post_reth = _parse_dec_str(row["post_tx_executor_reth_balance_wei"])
    burn_cnt = row["tokens_burned_event_count"]

    if (
        wsteth_out is None
        or get_dy is None
        or reth_burned is None
        or eth_val is None
        or eth_red is None
        or eth_owed is None
        or eth_profit is None
        or exec_delta is None
        or cb_delta is None
        or post_allow is None
        or post_wsteth is None
        or post_reth is None
        or any(
            x > UINT256_MAX
            for x in (
                wsteth_out,
                get_dy,
                reth_burned,
                eth_val,
                eth_red,
                eth_owed,
                eth_profit,
                exec_delta,
                cb_delta,
                post_allow,
                post_wsteth,
                post_reth,
            )
        )
        or not _is_strict_int(burn_cnt, low=0, high=64)
        or wsteth_out < min_wsteth
        or reth_burned < min_reth
        or eth_profit < min_profit
        or eth_owed > eth_flash
        or eth_owed != eth_red - bribe_wei - eth_profit
    ):
        return False

    reth_drift = reth_burned - get_dy
    reth_drift_bps = compute_parity_drift_bps(abs(reth_drift), get_dy)
    burn_drift = eth_red - eth_val
    if (
        row["reth_vs_get_dy_drift_wei"] != str(reth_drift)
        or not _is_strict_int(row["reth_vs_get_dy_drift_bps"])
        or row["reth_vs_get_dy_drift_bps"] != reth_drift_bps
        or row["exact_0wei_curve_parity"] is not (reth_drift == 0)
        or row["within_1bps_curve_parity"] is not (reth_drift_bps <= PARITY_TOLERANCE_BPS)
        or row["burn_eth_drift_wei"] != str(burn_drift)
        or row["burn_eth_parity_0wei"] is not (burn_drift == 0)
        or row["executor_eth_profit_match_0wei"] is not (exec_delta == eth_profit)
        or row["coinbase_bribe_match_0wei"] is not (cb_delta == bribe_wei)
        or row["zero_allowance_and_residual_verified"]
        is not (post_allow == 0 and post_wsteth == 0 and post_reth == 0)
    ):
        return False

    expected_lb = None if oracle is None else oracle.quote_exact_in(wsteth_out)
    if expected_lb is None:
        if (
            row["offline_lower_bound_reth_wei"] is not None
            or row["offline_lower_bound_conservative"] is not None
        ):
            return False
    else:
        if row["offline_lower_bound_reth_wei"] != str(expected_lb) or (
            row["offline_lower_bound_conservative"] is not (expected_lb <= reth_burned)
        ):
            return False
    return True


def _verify_disjoint_eval_backfill_section(
    section: object,
    *,
    expected_monolithic_base_gas: int,
) -> tuple[bool, str | None]:
    if section is None:
        return True, None
    if not isinstance(section, Mapping) or set(section.keys()) != _DISJOINT_EVAL_BACKFILL_KEYS:
        return False, None
    if (
        section["disjoint_eval_schema"] != TRI_DEEP_FLUID_DISJOINT_SCHEMA
        or type(section["disjoint_eval_report_sha256"]) is not str
        or _SHA256_RE.fullmatch(section["disjoint_eval_report_sha256"]) is None
    ):
        return False, None
    file_sha = section["disjoint_eval_file_sha256"]
    if file_sha is not None and (
        type(file_sha) is not str or _SHA256_RE.fullmatch(file_sha) is None
    ):
        return False, None

    orig_gas = section["original_curve_wsteth_tx_base_gas"]
    cal_gas = section["calibrated_monolithic_tx_base_gas"]
    delta_gas = section["curve_gas_delta_vs_eval"]
    total_cells = section["total_cells"]
    best_cnt = section["best_strategy_flipped_count"]
    c_a_cnt = section["c_vs_incumbent_a_flipped_count"]
    c_d_cnt = section["c_vs_candidate_d_flipped_count"]
    any_cnt = section["any_ranking_flipped_count"]
    orig_v = section["original_architecture_verdict"]
    recomp_v = section["recomputed_architecture_verdict"]
    max_shift = _parse_dec_str(section["max_abs_c_net_profit_shift_wei"])
    flipped = section["flipped_cells"]

    if (
        not _is_strict_int(orig_gas, low=MIN_TX_GAS, high=MAX_RECEIPT_GAS_USED)
        or not _is_strict_int(cal_gas)
        or cal_gas != expected_monolithic_base_gas
        or not _is_strict_int(delta_gas)
        or delta_gas != cal_gas - orig_gas
        or not _is_strict_int(total_cells, low=1, high=10_000)
        or not _is_strict_int(best_cnt, low=0, high=total_cells)
        or not _is_strict_int(c_a_cnt, low=0, high=total_cells)
        or not _is_strict_int(c_d_cnt, low=0, high=total_cells)
        or not _is_strict_int(any_cnt, low=0, high=total_cells)
        or section["zero_cells_flipped"] is not (any_cnt == 0)
        or orig_v not in VALID_ARCHITECTURE_VERDICTS
        or recomp_v not in VALID_ARCHITECTURE_VERDICTS
        or section["architecture_verdict_unchanged"] is not (orig_v == recomp_v)
        or max_shift is None
        or max_shift > UINT256_MAX
        or (delta_gas == 0 and max_shift != 0)
        or not isinstance(flipped, list)
        or len(flipped) != any_cnt
    ):
        return False, None

    sum_best = 0
    sum_ca = 0
    sum_cd = 0
    for item in flipped:
        if not isinstance(item, Mapping) or set(item.keys()) != _FLIPPED_CELL_KEYS:
            return False, None
        if (
            type(item["surge_id"]) is not str
            or not item["surge_id"]
            or _parse_dec_str(item["surge_deposit_eth_wei"], positive=True) is None
            or _parse_dec_str(item["base_fee_wei"]) is None
            or item["old_best_strategy"] not in VALID_BEST_STRATEGIES
            or item["new_best_strategy"] not in VALID_BEST_STRATEGIES
            or type(item["best_strategy_flipped"]) is not bool
            or item["best_strategy_flipped"]
            is not (item["old_best_strategy"] != item["new_best_strategy"])
            or type(item["old_c_beats_a"]) is not bool
            or type(item["new_c_beats_a"]) is not bool
            or type(item["c_vs_a_flipped"]) is not bool
            or item["c_vs_a_flipped"] is not (item["old_c_beats_a"] != item["new_c_beats_a"])
            or type(item["old_d_beats_c"]) is not bool
            or type(item["new_d_beats_c"]) is not bool
            or type(item["c_vs_d_flipped"]) is not bool
            or item["c_vs_d_flipped"] is not (item["old_d_beats_c"] != item["new_d_beats_c"])
        ):
            return False, None
        if not (item["best_strategy_flipped"] or item["c_vs_a_flipped"] or item["c_vs_d_flipped"]):
            return False, None
        if item["best_strategy_flipped"]:
            sum_best += 1
        if item["c_vs_a_flipped"]:
            sum_ca += 1
        if item["c_vs_d_flipped"]:
            sum_cd += 1

    if sum_best != best_cnt or sum_ca != c_a_cnt or sum_cd != c_d_cnt:
        return False, None
    return True, str(section["disjoint_eval_report_sha256"])


def verify_reth_curve_monolithic_anvil_drill_report(report: Mapping[str, Any]) -> bool:
    """Fail-closed verifier for ``oasis.reth-curve-monolithic-anvil-drill.v1`` reports."""
    if not isinstance(report, Mapping) or _contains_float(report):
        return False
    if _has_unlocked_nested_authority(report):
        return False
    if set(report.keys()) != _REPORT_KEYS:
        return False

    # 1. Schema, disclaimer, and locked non-authority flags.
    if (
        report["schema"] != MONOLITHIC_DRILL_SCHEMA
        or report["disclaimer"] != DISCLAIMER
        or report["shadow_only"] is not True
        or report["observation_only"] is not True
        or report["local_fork_only"] is not True
        or not _is_strict_int(report["rpc_cost_usd_micros"])
        or report["rpc_cost_usd_micros"] != 0
        or report["execution_eligible"] is not False
        or report["release_permitted"] is not False
        or report["promotion_evaluated"] is not False
        or report["counts_toward_direct_5bps_gate"] is not False
    ):
        return False

    # 2. Canonical SHA-256 seal.
    digest = report["report_sha256"]
    if type(digest) is not str or _SHA256_RE.fullmatch(digest) is None:
        return False
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != digest:
        return False

    # 3. Executor artifact validation.
    art = report["executor_artifact"]
    if not _verify_executor_artifact_section(art):
        return False

    # 4. Provenance validation.
    prov = report["provenance"]
    if not isinstance(prov, Mapping) or set(prov.keys()) != _PROVENANCE_KEYS:
        return False
    capture_mode = prov["capture_mode"]
    backend = prov["anvil_backend"]
    if capture_mode not in VALID_CAPTURE_MODES or backend not in VALID_ANVIL_BACKENDS:
        return False
    if capture_mode == CAPTURE_MODE_OFFLINE_FIXTURE:
        if backend != ANVIL_BACKEND_OFFLINE or prov["fork_url_redacted"] is not None:
            return False
    else:
        if (
            backend == ANVIL_BACKEND_OFFLINE
            or type(prov["fork_url_redacted"]) is not str
            or _REDACTED_FORK_URL_RE.fullmatch(prov["fork_url_redacted"]) is None
            or prov["offline_fixture_file_sha256"] is not None
        ):
            return False

    for sha_field in ("offline_fixture_file_sha256", "artifact_file_sha256"):
        val = prov[sha_field]
        if val is not None and (type(val) is not str or _SHA256_RE.fullmatch(val) is None):
            return False

    ekubo_pool_id = derive_ekubo_twohop_pool_id(WSTETH_ADDRESS, EKUBO_ETH_WSTETH_POOL_CONFIG)
    if (
        prov["hardfork"] not in SUPPORTED_HARDFORKS
        or not _is_strict_int(prov["chain_id"])
        or prov["chain_id"] != CHAIN_ID
        or not _is_strict_int(prov["fork_block_number"], low=1, high=UINT64_MAX)
        or type(prov["fork_block_hash"]) is not str
        or _LOWER_HASH32_RE.fullmatch(prov["fork_block_hash"]) is None
        or prov["fork_block_hash"] == ZERO_HASH32
        or type(prov["fork_parent_hash"]) is not str
        or _LOWER_HASH32_RE.fullmatch(prov["fork_parent_hash"]) is None
        or not _is_strict_int(prov["fork_block_timestamp"], low=0, high=UINT64_MAX)
        or prov["fork_block_utc"] != format_utc_timestamp(prov["fork_block_timestamp"])
        or _parse_dec_str(prov["fork_base_fee_wei"]) is None
        or prov["ekubo_core_address"] != EKUBO_CORE_ADDRESS
        or prov["univ4_pool_manager_address"] != UNIV4_POOL_MANAGER_ADDRESS
        or prov["ekubo_eth_wsteth_pool_config"] != EKUBO_ETH_WSTETH_POOL_CONFIG
        or prov["ekubo_eth_wsteth_pool_id"] != ekubo_pool_id
        or prov["curve_pool_key"] != CURVE_POOL_KEY
        or prov["curve_pool_address"] != CURVE_WSTETH_RETH_CRYPTO_ADDRESS
        or prov["wsteth_address"] != WSTETH_ADDRESS
        or prov["reth_address"] != RETH_ADDRESS
        or prov["packed_selector_hex"] != ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR_HEX
        or not _is_strict_int(prov["packed_calldata_bytes"])
        or prov["packed_calldata_bytes"] != ATOMIC_EKUBO_WSTETH_CURVE_PACKED_CALLDATA_BYTES
        or prov["selectors"] != CANONICAL_SELECTOR_HEX
        or prov["real_state_only"] is not False
        or prov["synthetic_fork_funding"] is not True
        or prov["impersonation_loopback_only"] is not True
        or type(prov["synthetic_reth_topup_applied"]) is not bool
        or prov["synthetic_price_subsidy_applied"] is not False
    ):
        return False

    role_keys = (
        "deployed_executor_address",
        "fork_owner_address",
        "fork_operator_address",
        "fork_guardian_address",
        "fork_treasury_address",
        "fork_revenue_sink_address",
        "fork_coinbase_address",
    )
    role_addrs: list[str] = []
    protocol_addrs = {
        RETH_ADDRESS,
        WSTETH_ADDRESS,
        CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
        EKUBO_CORE_ADDRESS,
        UNIV4_POOL_MANAGER_ADDRESS,
    }
    for rk in role_keys:
        val = prov[rk]
        if (
            type(val) is not str
            or _LOWER_ADDR_RE.fullmatch(val) is None
            or val == ZERO_ADDRESS
            or val in protocol_addrs
        ):
            return False
        role_addrs.append(val)
    if len(set(role_addrs)) != len(role_addrs):
        return False

    # 5. Parameters validation.
    params = report["parameters"]
    if not isinstance(params, Mapping) or set(params.keys()) != _PARAMETERS_KEYS:
        return False
    raw_sizes = params["sizes_eth"]
    raw_bf_sizes = params["backfill_sizes_eth"]
    raw_bf_fees = params["backfill_base_fees_gwei_hundredths"]
    if (
        not isinstance(raw_sizes, list)
        or not isinstance(raw_bf_sizes, list)
        or not isinstance(raw_bf_fees, list)
    ):
        return False
    try:
        sizes_eth = validate_drill_sizes_eth(raw_sizes)
        bf_sizes = _validate_positive_strict_increasing_ints(
            raw_bf_sizes,
            "backfill_sizes_eth",
            min_len=1,
            max_len=MAX_BACKFILL_LEN,
            max_value=MAX_DRILL_SIZE_ETH,
        )
        bf_fees = _validate_positive_strict_increasing_ints(
            raw_bf_fees,
            "backfill_base_fees_gwei_hundredths",
            min_len=1,
            max_len=MAX_BACKFILL_LEN,
            max_value=MAX_BACKFILL_BASE_FEE_GWEI_HUNDREDTHS,
        )
    except ValueError:
        return False

    max_bribe = _parse_dec_str(params["executor_max_bribe_wei"])
    drill_bribe = _parse_dec_str(params["drill_coinbase_bribe_wei"])
    min_gross = _parse_dec_str(params["bribe_min_gross_profit_wei"])
    if (
        not _is_strict_int(params["wave63_65_conservative_base_gas"])
        or params["wave63_65_conservative_base_gas"] != WAVE63_65_CONSERVATIVE_BASE_GAS
        or not _is_strict_int(params["wave66_standalone_peak_gas"])
        or params["wave66_standalone_peak_gas"] != WAVE66_STANDALONE_PEAK_GAS
        or not _is_strict_int(params["wave66_standalone_calibrated_base_gas"])
        or params["wave66_standalone_calibrated_base_gas"] != WAVE66_STANDALONE_CALIBRATED_BASE_GAS
        or not _is_strict_int(params["recommended_gas_safety_buffer"])
        or params["recommended_gas_safety_buffer"] != RECOMMENDED_GAS_SAFETY_BUFFER
        or not _is_strict_int(params["recommended_gas_step"])
        or params["recommended_gas_step"] != RECOMMENDED_GAS_STEP
        or not _is_strict_int(params["parity_tolerance_bps"])
        or params["parity_tolerance_bps"] != PARITY_TOLERANCE_BPS
        or max_bribe is None
        or max_bribe > UINT64_MAX
        or drill_bribe is None
        or drill_bribe > max_bribe
        or min_gross is None
        or min_gross > UINT256_MAX
    ):
        return False

    # 6. Protocol state validation.
    state = report["protocol_state"]
    if not isinstance(state, Mapping) or set(state.keys()) != _PROTOCOL_STATE_KEYS:
        return False
    wsteth_res = _parse_dec_str(state["curve_wsteth_reserve_wei"])
    reth_res = _parse_dec_str(state["curve_reth_reserve_wei"])
    steth_rate = _parse_dec_str(state["steth_per_token_wad"], positive=True)
    reth_rate = _parse_dec_str(state["reth_exchange_rate_wad"], positive=True)
    reth_before = _parse_dec_str(state["reth_collateral_before_topup_wei"])
    reth_added = _parse_dec_str(state["reth_collateral_topup_added_wei"])
    reth_after = _parse_dec_str(state["reth_collateral_after_topup_wei"])
    if (
        state["coin0_address"] != WSTETH_ADDRESS
        or state["coin1_address"] != RETH_ADDRESS
        or state["coin_identity_verified"] is not True
        or wsteth_res is None
        or reth_res is None
        or steth_rate is None
        or reth_rate is None
        or reth_before is None
        or reth_added is None
        or reth_after is None
        or any(
            x > UINT256_MAX
            for x in (
                wsteth_res,
                reth_res,
                steth_rate,
                reth_rate,
                reth_before,
                reth_added,
                reth_after,
            )
        )
        or reth_after != reth_before + reth_added
        or prov["synthetic_reth_topup_applied"] is not (reth_added > 0)
    ):
        return False

    # 7. Optional Curve venues reference validation.
    ref_ok, oracle, ref_report_sha = _verify_curve_venues_reference_section(
        report["curve_venues_reference"],
        fork_block_number=prov["fork_block_number"],
        fork_block_hash=prov["fork_block_hash"],
        steth_per_token_wad=steth_rate,
    )
    if not ref_ok:
        return False

    # 8. Per-size rows exact verification.
    rows = report["size_drills"]
    if not isinstance(rows, list) or len(rows) != len(sizes_eth):
        return False
    for row, size_eth in zip(rows, sizes_eth, strict=True):
        if not _verify_size_row(row, expected_size_eth=size_eth, oracle=oracle):
            return False

    # 9. Summary exact recomputation.
    summary = report["summary"]
    if not isinstance(summary, Mapping) or set(summary.keys()) != _SUMMARY_KEYS:
        return False
    try:
        expected_summary = _compute_summary(rows)
    except ValueError:
        return False
    if dict(summary) != expected_summary:
        return False

    # 10. 0-RPC gas backfill sensitivity exact recomputation + optional disjoint-eval check.
    gbs = report["gas_backfill_sensitivity"]
    if not isinstance(gbs, Mapping) or set(gbs.keys()) != _BACKFILL_KEYS:
        return False
    rec_gas = int(summary["recommended_monolithic_tx_base_gas"])
    disjoint_ok, disjoint_sha = _verify_disjoint_eval_backfill_section(
        gbs["disjoint_eval_backfill"],
        expected_monolithic_base_gas=rec_gas,
    )
    if not disjoint_ok:
        return False
    expected_gbs = compute_calibrated_gas_backfill_sensitivity(
        recommended_monolithic_tx_base_gas=rec_gas,
        conservative_470k_gas=WAVE63_65_CONSERVATIVE_BASE_GAS,
        standalone_495k_gas=WAVE66_STANDALONE_CALIBRATED_BASE_GAS,
        sizes_eth=bf_sizes,
        base_fees_gwei_hundredths=bf_fees,
    )
    gbs_no_disjoint = {k: v for k, v in gbs.items() if k != "disjoint_eval_backfill"}
    expected_no_disjoint = {k: v for k, v in expected_gbs.items() if k != "disjoint_eval_backfill"}
    if gbs_no_disjoint != expected_no_disjoint:
        return False

    # 11. Provenance binding digest exact verification.
    expected_binding = compute_monolithic_drill_binding_sha256(
        chain_id=CHAIN_ID,
        fork_block_number=prov["fork_block_number"],
        fork_block_hash=prov["fork_block_hash"],
        deployed_executor_address=prov["deployed_executor_address"],
        runtime_bytecode_keccak256=art["runtime_bytecode_keccak256"],
        curve_pool_address=CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
        ekubo_eth_wsteth_pool_config=EKUBO_ETH_WSTETH_POOL_CONFIG,
        sizes_eth=sizes_eth,
        curve_venues_report_sha256=ref_report_sha,
        disjoint_eval_report_sha256=disjoint_sha,
    )
    return bool(prov["drill_binding_sha256"] == expected_binding)


# ---------------------------------------------------------------------------
# Zero-float Markdown renderer
# ---------------------------------------------------------------------------


def render_reth_curve_monolithic_anvil_drill_markdown(report: Mapping[str, Any]) -> str:
    """Render a fail-closed verified ``oasis.reth-curve-monolithic-anvil-drill.v1`` report."""
    if not verify_reth_curve_monolithic_anvil_drill_report(report):
        raise ValueError("cannot render unverified or tampered monolithic Curve Anvil drill report")

    prov = report["provenance"]
    art = report["executor_artifact"]
    state = report["protocol_state"]
    summary = report["summary"]
    rows = report["size_drills"]
    gbs = report["gas_backfill_sensitivity"]
    disjoint = gbs["disjoint_eval_backfill"]

    steth_rate_fmt = _format_fixed_decimal(int(state["steth_per_token_wad"], 10) // 10**12, 6)
    reth_rate_fmt = _format_fixed_decimal(int(state["reth_exchange_rate_wad"], 10) // 10**12, 6)

    lines: list[str] = [
        (
            "# Monolithic Single-Tx `ekubo_wsteth_curve_2hop` (`0xbb890557`) Osaka Anvil Drill "
            "& Calibrated Gas Backfill Sensitivity"
        ),
        "",
        f"> **Schema**: `{report['schema']}`  ",
        f"> **Report SHA-256**: `{report['report_sha256']}`  ",
        f"> **Gas Verdict**: `{summary['gas_verdict']}`  ",
        (
            "> **Non-Authority**: `shadow_only=True`, `observation_only=True`, "
            "`local_fork_only=True`, `rpc_cost_usd_micros=0`, `execution_eligible=False`, "
            "`release_permitted=False`, `promotion_evaluated=False`, "
            "`counts_toward_direct_5bps_gate=False`"
        ),
        (
            f"> **Fork Funding Disclosure**: `real_state_only={prov['real_state_only']}`, "
            f"`synthetic_fork_funding={prov['synthetic_fork_funding']}`, "
            f"`synthetic_reth_topup_applied={prov['synthetic_reth_topup_applied']}`, "
            f"`synthetic_price_subsidy_applied={prov['synthetic_price_subsidy_applied']}`"
        ),
        "",
        "## Executive Summary",
        "",
        (
            f"- **Fork Block**: `{prov['fork_block_number']:,}` (`{prov['fork_block_hash']}`) "
            f"on `{prov['hardfork']}` ({prov['capture_mode']} / backend `{prov['anvil_backend']}`)"
        ),
        (
            f"- **Compiled Executor (`{art['contract_name']}`)**: "
            f"runtime `{art['runtime_bytecode_bytes']:,} B` "
            f"(EIP-170 remaining margin `{art['remaining_eip170_margin_bytes']:,} B`), "
            f"creation `{art['creation_bytecode_bytes']:,} B` "
            f"(EIP-3860 remaining margin `{art['remaining_eip3860_margin_bytes']:,} B`), "
            f"runtime keccak256 `{art['runtime_bytecode_keccak256']}`, "
            f"deploy gas `{art['deploy_gas_used']:,}`"
        ),
        (
            f"- **Curve Pool & Protocol State**: `{prov['curve_pool_key']}` "
            f"(`{prov['curve_pool_address']}`), "
            f"`{_format_wei_eth6(int(state['curve_wsteth_reserve_wei'], 10))}` wstETH / "
            f"`{_format_wei_eth6(int(state['curve_reth_reserve_wei'], 10))}` rETH, "
            f"`stEthPerToken={steth_rate_fmt}`, `rETH/ETH={reth_rate_fmt}`, "
            f"`rETH` ETH before top-up "
            f"`{_format_wei_eth6(int(state['reth_collateral_before_topup_wei'], 10))}` ETH "
            f"(+`{_format_wei_eth6(int(state['reth_collateral_topup_added_wei'], 10))}` ETH)"
        ),
        (
            f"- **Sizes Executed**: "
            f"`{summary['executed_size_count']}/{summary['total_size_count']}` "
            f"(`all_sizes_executed={summary['all_sizes_executed']}`, "
            f"`all_natural_spread_positive={summary['all_natural_spread_positive']}`)"
        ),
        (
            f"- **Measured Single-Tx Monolithic Gas**: "
            f"min `{summary['min_monolithic_tx_gas_used']:,}`, "
            f"median `{summary['median_monolithic_tx_gas_used']:,}`, "
            f"max `{summary['max_monolithic_tx_gas_used']:,}` "
            f"(vs Wave 66 standalone peak `491,974`: "
            f"`{summary['max_gas_savings_vs_standalone_peak_491974']:+,}` gas saved)"
        ),
        (
            f"- **Recommended Monolithic Base Gas** (+5,000 safety buffer, 5,000-gas step): "
            f"`{summary['recommended_monolithic_tx_base_gas']:,}` "
            f"(vs `470,000`: `{summary['recommended_gas_delta_vs_470k']:+,}`; "
            f"savings vs `495,000` standalone: `{summary['gas_savings_vs_standalone_495k']:+,}`)"
        ),
        (
            f"- **End-to-End 0-Wei Invariants**: "
            f"Curve 0-wei=`{summary['all_exact_0wei_curve_parity']}` "
            f"(<=1 bps=`{summary['all_within_1bps_curve_parity']}`, "
            f"max drift=`{summary['max_reth_vs_get_dy_drift_bps']}` bps), "
            f"Burn ETH 0-wei=`{summary['all_burn_eth_parity_0wei']}`, "
            f"Executor profit 0-wei=`{summary['all_executor_profit_match_0wei']}`, "
            f"Coinbase bribe 0-wei=`{summary['all_coinbase_bribe_match_0wei']}`, "
            f"Zero allowance & residuals=`{summary['all_zero_allowance_and_residual_verified']}`, "
            f"Single TokensBurned=`{summary['all_single_tokens_burned_event']}`"
        ),
        "",
        "## Per-Size Monolithic `0xbb890557` Execution Results",
        "",
        (
            "| Size (ETH) | Executed | Gas Used | vs 470k | Saved vs 495k "
            "| `wstETH` Out | `rETH` Burned | Curve Drift (wei / bps) "
            "| ETH Profit | Bribe | Zero Allow/Resid |"
        ),
        "|---:|:---:|---:|---:|---:|---:|---:|---:|---:|---:|:---:|",
    ]

    for row in rows:
        if row["executed"] is not True:
            lines.append(
                f"| {row['size_eth']} | NO (`{row['revert_reason']}`) | - | - | - "
                "| - | - | - | - | 0.000000 | - |"
            )
            continue
        lines.append(
            f"| {row['size_eth']} | YES | {row['monolithic_tx_gas_used']:,} "
            f"| {row['gas_delta_vs_470k']:+,} "
            f"| {row['gas_savings_vs_standalone_495k']:+,} "
            f"| {_format_wei_eth6(int(row['actual_wsteth_out_wei'], 10))} "
            f"| {_format_wei_eth6(int(row['reth_burned_wei'], 10))} "
            f"| {row['reth_vs_get_dy_drift_wei']} / {row['reth_vs_get_dy_drift_bps']} bps "
            f"| {_format_wei_eth6(int(row['eth_profit_wei'], 10))} "
            f"| {_format_wei_eth6(int(row['coinbase_bribe_wei'], 10))} "
            f"| {row['zero_allowance_and_residual_verified']} |"
        )

    lines.extend(
        [
            "",
            "## 0-RPC Calibrated Gas Backfill Sensitivity Matrix",
            "",
            (
                f"- **Benchmarks**: `470,000` (Wave 63-65) vs `495,000` (Wave 66 standalone) vs "
                f"`{gbs['recommended_monolithic_tx_base_gas']:,}` (recommended monolithic; "
                f"`{gbs['gas_delta_monolithic_vs_470k']:+,}` vs 470k, "
                f"`{gbs['gas_savings_monolithic_vs_495k']:+,}` saved vs 495k)"
            ),
            (
                f"- **Worst-Case Impact across {gbs['total_matrix_cells']} cells**: "
                f"max |delta vs 470k| = "
                f"`{_format_wei_eth6(int(gbs['max_abs_delta_vs_470k_wei'], 10))}` ETH "
                f"(<= `{gbs['max_abs_delta_vs_470k_bps_ceil']}` bps), "
                f"max |delta vs 495k| = "
                f"`{_format_wei_eth6(int(gbs['max_abs_delta_vs_495k_wei'], 10))}` ETH "
                f"(<= `{gbs['max_abs_delta_vs_495k_bps_ceil']}` bps)"
            ),
            "",
            (
                "| Size (ETH) | Base Fee (Gwei) | Cost 470k (ETH) | Cost 495k (ETH) "
                "| Cost Monolithic (ETH) | Savings vs 470k (ETH / bps) "
                "| Savings vs 495k (ETH / bps) |"
            ),
            "|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )

    for cell in gbs["matrix"]:
        bf_fmt = _format_fixed_decimal(int(cell["base_fee_gwei_hundredths"]), 2)
        s470_eth = _format_wei_eth6(int(cell["savings_monolithic_vs_470k_wei"], 10), signed=True)
        s470_bps = _format_fixed_decimal(int(cell["savings_vs_470k_bps_x100"]), 2, signed=True)
        s495_eth = _format_wei_eth6(int(cell["savings_monolithic_vs_495k_wei"], 10), signed=True)
        s495_bps = _format_fixed_decimal(int(cell["savings_vs_495k_bps_x100"]), 2, signed=True)
        lines.append(
            f"| {cell['size_eth']} | {bf_fmt} "
            f"| {_format_wei_eth6(int(cell['cost_470k_wei'], 10))} "
            f"| {_format_wei_eth6(int(cell['cost_495k_wei'], 10))} "
            f"| {_format_wei_eth6(int(cell['cost_monolithic_wei'], 10))} "
            f"| {s470_eth} / {s470_bps} bps "
            f"| {s495_eth} / {s495_bps} bps |"
        )

    if disjoint is not None:
        lines.extend(
            [
                "",
                "## Wave 64/65 Disjoint-Eval Ranking Stability Check",
                "",
                (
                    f"- **Source Report**: `{disjoint['disjoint_eval_schema']}` "
                    f"(`{disjoint['disjoint_eval_report_sha256']}`)"
                ),
                (
                    f"- **Gas Adjustment**: `{disjoint['original_curve_wsteth_tx_base_gas']:,}` -> "
                    f"`{disjoint['calibrated_monolithic_tx_base_gas']:,}` "
                    f"(`{disjoint['curve_gas_delta_vs_eval']:+,}` gas)"
                ),
                (
                    f"- **Ranking Stability**: "
                    f"`{disjoint['any_ranking_flipped_count']}/{disjoint['total_cells']}` cells "
                    f"flipped (`zero_cells_flipped={disjoint['zero_cells_flipped']}`; "
                    f"best={disjoint['best_strategy_flipped_count']}, "
                    f"C vs A={disjoint['c_vs_incumbent_a_flipped_count']}, "
                    f"C vs D={disjoint['c_vs_candidate_d_flipped_count']})"
                ),
                (
                    f"- **Architecture Verdict**: `{disjoint['original_architecture_verdict']}` "
                    f"-> `{disjoint['recomputed_architecture_verdict']}` "
                    f"(`unchanged={disjoint['architecture_verdict_unchanged']}`)"
                ),
            ]
        )

    lines.extend(
        [
            "",
            "## Safety & Non-Authority Disclosure",
            "",
            f"- **Disclaimer**: {report['disclaimer']}",
            "",
        ]
    )
    return "\n".join(lines)


__all__ = [
    "ANVIL_BACKEND_DOCKER",
    "ANVIL_BACKEND_LOCAL",
    "ANVIL_BACKEND_OFFLINE",
    "ATOMIC_EKUBO_WSTETH_CURVE_PACKED_CALLDATA_BYTES",
    "ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR",
    "ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR_HEX",
    "BPS_SCALE",
    "BPS_X100_SCALE",
    "CANONICAL_SELECTOR_HEX",
    "CAPTURE_MODE_LIVE_OSAKA_FORK",
    "CAPTURE_MODE_OFFLINE_FIXTURE",
    "CHAIN_ID",
    "CURVE_COINS_RETH_INDEX",
    "CURVE_COINS_WSTETH_INDEX",
    "CURVE_POOL_KEY",
    "CURVE_WSTETH_RETH_CRYPTO_ADDRESS",
    "DEFAULT_BACKFILL_BASE_FEES_GWEI_HUNDREDTHS",
    "DEFAULT_BACKFILL_SIZES_ETH",
    "DEFAULT_BRIBE_MIN_GROSS_PROFIT_WEI",
    "DEFAULT_DEADLINE_OFFSET_S",
    "DEFAULT_DRILL_COINBASE_BRIBE_WEI",
    "DEFAULT_EXECUTOR_ARTIFACT_RELPATH",
    "DEFAULT_EXECUTOR_MAX_BRIBE_WEI",
    "DEFAULT_FORK_COINBASE_ADDRESS",
    "DEFAULT_FORK_GUARDIAN_ADDRESS",
    "DEFAULT_FORK_OPERATOR_ADDRESS",
    "DEFAULT_FORK_OWNER_ADDRESS",
    "DEFAULT_FORK_REVENUE_SINK_ADDRESS",
    "DEFAULT_FORK_TREASURY_ADDRESS",
    "DEFAULT_HARDFORK",
    "DEFAULT_MONOLITHIC_DRILL_SIZES_ETH",
    "DEFAULT_RETH_TOPUP_ETH_WEI",
    "DISCLAIMER",
    "DRILL_SCHEMA",
    "EIP170_LIMIT_BYTES",
    "EIP3860_INITCODE_LIMIT_BYTES",
    "EKUBO_CORE_ADDRESS",
    "EKUBO_ETH_WSTETH_POOL_CONFIG",
    "ERR_SEL_INSUFFICIENT_BURN_PROCEEDS_HEX",
    "ERR_SEL_INSUFFICIENT_NET_ETH_AFTER_BRIBE_HEX",
    "GAS_VERDICT_BEATS_470K",
    "GAS_VERDICT_EXCEEDS_495K",
    "GAS_VERDICT_WITHIN_470K_TO_495K",
    "GWEI_HUNDREDTH_WEI",
    "INCUMBENT_EXECUTOR_CONTRACT_NAME",
    "MAX_DRILL_SIZES_LEN",
    "MAX_DRILL_SIZE_ETH",
    "MAX_INT128_U128",
    "MAX_RECEIPT_GAS_USED",
    "MIN_DRILL_SIZES_LEN",
    "MIN_RECEIPT_GAS_USED",
    "MONOLITHIC_DRILL_SCHEMA",
    "PARITY_TOLERANCE_BPS",
    "RECOMMENDED_GAS_SAFETY_BUFFER",
    "RECOMMENDED_GAS_STEP",
    "RETH_ADDRESS",
    "REVERT_REASON_CURVE_DEPTH_EXHAUSTED",
    "SEL_APPROVED_CURVE_POOLS",
    "SEL_APPROVED_EKUBO_TWOHOP_POOLS",
    "SEL_ERC20_ALLOWANCE",
    "SEL_IS_OPERATOR",
    "SEL_MAX_BRIBE_WEI",
    "SEL_SET_APPROVED_CURVE_POOL",
    "SEL_SET_APPROVED_EKUBO_TWOHOP_POOL",
    "SEL_SET_MAX_BRIBE_WEI",
    "SEL_SET_OPERATOR",
    "SUPPORTED_HARDFORKS",
    "TOPIC_ERC20_TRANSFER",
    "TOPIC_TOKENS_BURNED",
    "UINT64_MAX",
    "UINT128_MAX",
    "UINT256_MAX",
    "UNIV4_POOL_MANAGER_ADDRESS",
    "VALID_ANVIL_BACKENDS",
    "VALID_CAPTURE_MODES",
    "VALID_GAS_VERDICTS",
    "WAD",
    "WAVE63_65_CONSERVATIVE_BASE_GAS",
    "WAVE66_STANDALONE_CALIBRATED_BASE_GAS",
    "WAVE66_STANDALONE_PEAK_GAS",
    "WSTETH_ADDRESS",
    "ZERO_ADDRESS",
    "ZERO_HASH32",
    "ExecutorArtifactSnapshot",
    "MonolithicSizeDrillObservation",
    "build_reth_curve_monolithic_anvil_drill_report",
    "classify_monolithic_gas_verdict",
    "compute_calibrated_gas_backfill_sensitivity",
    "compute_monolithic_drill_binding_sha256",
    "compute_parity_drift_bps",
    "compute_recommended_monolithic_tx_base_gas",
    "compute_wsteth_input_wei",
    "decode_address_return",
    "decode_bool_return",
    "decode_monolithic_return_tuple",
    "decode_uint256_return",
    "derive_ekubo_twohop_pool_id",
    "encode_approved_curve_pools_calldata",
    "encode_approved_ekubo_twohop_pools_calldata",
    "encode_curve_balances_calldata",
    "encode_curve_coins_calldata",
    "encode_curve_get_dy_calldata",
    "encode_erc20_allowance_calldata",
    "encode_erc20_balance_of_calldata",
    "encode_executor_deployment_data",
    "encode_is_operator_calldata",
    "encode_max_bribe_wei_calldata",
    "encode_reth_get_eth_value_calldata",
    "encode_reth_get_exchange_rate_calldata",
    "encode_set_approved_curve_pool_calldata",
    "encode_set_approved_ekubo_twohop_pool_calldata",
    "encode_set_max_bribe_wei_calldata",
    "encode_set_operator_calldata",
    "encode_steth_per_token_calldata",
    "extract_erc20_transfer_amount",
    "extract_tokens_burned_events",
    "parse_drill_sizes_eth_csv",
    "render_reth_curve_monolithic_anvil_drill_markdown",
    "snapshot_from_foundry_artifact",
    "validate_drill_sizes_eth",
    "validate_loopback_rpc_url",
    "verify_reth_curve_monolithic_anvil_drill_report",
]
