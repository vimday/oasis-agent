"""Fail-closed, pure-integer 0-RPC 3-tx sequential PBS bundle specification & bribe engine.

Wave 61/62 established the non-splitting 2-tx PBS bundle discipline
(``UnsignedSequential2TxPbsBundleSpec``, canonical 4-builder catalog,
``revertingTxHashes: []``, ``droppingTxHashes: []``, ``canRevert: [false, false]``, and opt-in
final-tx bribe concentration). Wave 63 proved that 3-tx multi-exit surges (``56 / 84 / 112 ETH``)
unlock substantial incremental net profit via Curve ``wstETH/rETH`` and that Fluid DEX Pool #1
(``fluid_wsteth_eth_dex1``) eliminates the shared ``Ekubo ETH/wstETH`` first-hop bottleneck.

This module implements the standalone, 100% pure-integer, 0-RPC **3-Tx Disjoint Sequential PBS
Bundle Specification, 5-Pool Disjointness Ledger & Reverse-Waterfall Bribe Concentration Engine**
(``oasis.reth-tri-deep-3tx-shadow-bundle.v1``):

1. **Two explicitly distinguished & validated 3-leg execution architectures**:
   - ``tri_deep_fluid_disjoint_3tx``:
     - ``tx1`` (``nonce = base_nonce``): Ekubo Direct (``ekubo_eth_reth``)
     - ``tx2`` (``nonce = base_nonce + 1``): Ekubo ``ETH/wstETH`` (``ekubo_eth_wsteth``) +
       UniV4 ``wstETH/rETH`` (``univ4_wsteth_reth``)
     - ``tx3`` (``nonce = base_nonce + 2``): Fluid DEX Pool #1 (``fluid_wsteth_eth_dex1``) +
       Curve CryptoSwap (``curve_wsteth_reth_crypto``)
     - Enforces the **5-Pool Disjointness Invariant**: ``unique_pool_count == 5``,
       ``pool_overlap_count == 0``, ``all_legs_pool_disjoint == True``,
       ``self_bid_collisions_admitted == 0``, backed by ``AntiSelfBidLedger`` 3/3 co-admission.
   - ``tri_deep_shared_ekubo_3tx``:
     - ``tx1``: ``ekubo_eth_reth``
     - ``tx2``: ``ekubo_eth_wsteth`` + ``univ4_wsteth_reth``
     - ``tx3``: ``ekubo_eth_wsteth`` + ``curve_wsteth_reth_crypto``
     - Enforces **Explicit Shared-Pool Accounting**: ``unique_pool_count == 4``,
       ``shared_pools == ["ekubo_eth_wsteth"]``, ``pool_overlap_count == 1``,
       ``all_legs_pool_disjoint == False``, ``sequential_depletion_accounted == True`` (refuses
       naive independent quoting!), and proves via ``AntiSelfBidLedger`` that uncoordinated
       parallel self-bidding is blocked (``self_bid_collisions_admitted == 0``).

2. **Non-splitting 3-tx PBS builder bundle specification** (``UnsignedSequential3TxPbsBundleSpec``):
   - Supports all 4 canonical builders (``titan``, ``beaverbuild``, ``buildernet``, ``flashbots``),
     reusing verified endpoint metadata from ``pbs_bundle.DEFAULT_PBS_BUILDERS_BY_NAME``.
   - Enforces across ALL builders: ``tx_count == 3``, ``revertingTxHashes == []``,
     ``droppingTxHashes == []``, ``canRevert == [False, False, False]``,
     ``allow_partial_inclusion == False``, ``strict_sequential_nonces == True``
     (``base_nonce, base_nonce + 1, base_nonce + 2``), and final-tx refund alignment
     (Titan ``refundIndex == 2`` and Beaverbuild ``refundTxHashes == [tx3_placeholder_hash]``).

3. **Exact pure-integer bribe allocation policies with 0-wei conservation**:
   - ``proportional_net_profit`` (default): allocates
     ``total_policy_bribe_wei = (combined_net_before_bribe_wei * bribe_share_bps) // 10_000``
     proportionally across ``(tx1, tx2, tx3)`` capped by each tx's independent net-after-gas
     solvency headroom and ``UINT64_MAX``, preserving exact 0-wei conservation.
   - ``reverse_waterfall_final_tx`` (``tx3 -> tx2 -> tx1``): concentrates as much of
     ``total_policy_bribe_wei`` as safely solvent onto ``tx3`` first
     (``min(remaining, tx3_headroom, UINT64_MAX)``), spilling any remainder onto ``tx2`` then
     ``tx1``, maximizing Titan/Beaverbuild final-tx refund efficiency while guaranteeing exact
     0-wei conservation, per-tx solvency (``tx_i_net_profit_after_bribe_wei >= 0``), and exact
     ``bribe_concentration_lift_bps``
     (``reverse_waterfall_tx3_share_bps - proportional_tx3_share_bps``).

Hard safety invariants:
- Observation, shadow, and unsigned specification ONLY: ZERO private keys, ZERO signing,
  ZERO raw signed transactions, ZERO broadcasts, ZERO RPC (``rpc_cost_usd_micros: 0``).
- 100% pure Python ``int`` arithmetic and verification (ZERO ``float``, ZERO ``assert``,
  ZERO true-division ``/``).
- Permanently locks ``shadow_only: True``, ``observation_only: True``, ``unsigned_only: True``,
  ``raw_signed_tx_present: False``, ``broadcast_attempted: False``, ``rpc_cost_usd_micros: 0``,
  ``execution_eligible: False``, ``release_permitted: False``, ``promotion_evaluated: False``,
  and ``counts_toward_direct_5bps_gate: False``.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_VENUE
from oasis_agent.fastpath.pbs_bundle import (
    ALLOWED_SIMULATION_METHODS,
    BPS_SCALE,
    DEFAULT_PBS_BUILDERS_BY_NAME,
    ETHEREUM_MAINNET_CHAIN_ID,
    FORBIDDEN_SUBMISSION_METHODS,
)
from oasis_agent.fastpath.reth_burn_arbiter import (
    AntiSelfBidLedger,
    RethBurnRouteCandidate,
    arbitrate_reth_burn_routes,
)
from oasis_agent.fastpath.reth_dual_deep_whale import DEFAULT_BRIBE_SHARE_BPS
from oasis_agent.fastpath.reth_fluid_wsteth_probe import (
    FLUID_WSTETH_ETH_POOL_ADDRESS,
    FLUID_WSTETH_ETH_POOL_KEY,
    FLUID_WSTETH_PROBE_SCHEMA,
    verify_reth_fluid_wsteth_probe_report,
)
from oasis_agent.fastpath.reth_tri_deep_curve_eval import (
    STRATEGY_CANDIDATE_C,
    TRI_DEEP_CURVE_EVAL_SCHEMA,
    verify_reth_tri_deep_curve_eval_report,
)
from oasis_agent.fastpath.reth_wsteth_quoter import (
    UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
    UNIV4_WSTETH_RETH_PRIMARY_VENUE,
    UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
    UNIV4_WSTETH_RETH_SECONDARY_VENUE,
)
from oasis_agent.models.common import canonical_json, sha256_hex

SHADOW_BUNDLE_3TX_SCHEMA: Final[str] = "oasis.reth-tri-deep-3tx-shadow-bundle.v1"
UNSIGNED_SEQUENTIAL_3TX_PBS_SPEC_SCHEMA: Final[str] = "oasis.pbs-unsigned-sequential-3tx-spec.v1"

DISCLAIMER: Final[str] = (
    "Offline zero-RPC pure-integer unsigned 3-tx sequential PBS bundle specification, "
    "5-pool disjointness ledger, and reverse-waterfall bribe concentration report only. "
    "Non-executable: zero private keys, zero signing, zero raw signed transactions, "
    "zero broadcasts, zero RPC (rpc_cost_usd_micros: 0), and strictly excluded from the "
    "direct-pool 5 bps release gate."
)

# Canonical Ethereum Mainnet integer scales & bounds.
CHAIN_ID: Final[int] = ETHEREUM_MAINNET_CHAIN_ID
WAD: Final[int] = 10**18
GWEI: Final[int] = 10**9
UINT64_MAX: Final[int] = (1 << 64) - 1
MAX_BASE_NONCE: Final[int] = UINT64_MAX - 2
SYNTHETIC_GENESIS_TIMESTAMP_S: Final[int] = 1_606_824_023
SYNTHETIC_SLOT_SECONDS: Final[int] = 12

# Execution architecture modes.
MODE_TRI_DEEP_FLUID_DISJOINT_3TX: Final[str] = "tri_deep_fluid_disjoint_3tx"
MODE_TRI_DEEP_SHARED_EKUBO_3TX: Final[str] = "tri_deep_shared_ekubo_3tx"
VALID_ARCHITECTURE_MODES: Final[frozenset[str]] = frozenset(
    {
        MODE_TRI_DEEP_FLUID_DISJOINT_3TX,
        MODE_TRI_DEEP_SHARED_EKUBO_3TX,
    }
)

# Canonical logical pool keys across the 3 legs.
POOL_KEY_EKUBO_ETH_RETH: Final[str] = "ekubo_eth_reth"
POOL_KEY_EKUBO_ETH_WSTETH: Final[str] = "ekubo_eth_wsteth"
POOL_KEY_UNIV4_WSTETH_RETH: Final[str] = "univ4_wsteth_reth"
POOL_KEY_FLUID_WSTETH_ETH_DEX1: Final[str] = FLUID_WSTETH_ETH_POOL_KEY
POOL_KEY_CURVE_WSTETH_RETH_CRYPTO: Final[str] = "curve_wsteth_reth_crypto"

TX_ORDER_FLUID_DISJOINT_3TX: Final[tuple[str, str, str]] = (
    "ekubo_direct",
    "ekubo_wsteth_univ4",
    "fluid_wsteth_curve",
)
TX_ORDER_SHARED_EKUBO_3TX: Final[tuple[str, str, str]] = (
    "ekubo_direct",
    "ekubo_wsteth_univ4",
    "ekubo_wsteth_curve",
)
SEQUENTIAL_3TX_NONCE_OFFSETS: Final[tuple[int, int, int]] = (0, 1, 2)
SEQUENTIAL_3TX_LABELS: Final[tuple[str, str, str]] = ("tx1", "tx2", "tx3")
TOTAL_POOL_SLOTS_3TX: Final[int] = 5

FLUID_DISJOINT_3TX_POOL_KEYS: Final[tuple[tuple[str, ...], ...]] = (
    (POOL_KEY_EKUBO_ETH_RETH,),
    (POOL_KEY_EKUBO_ETH_WSTETH, POOL_KEY_UNIV4_WSTETH_RETH),
    (POOL_KEY_FLUID_WSTETH_ETH_DEX1, POOL_KEY_CURVE_WSTETH_RETH_CRYPTO),
)
SHARED_EKUBO_3TX_POOL_KEYS: Final[tuple[tuple[str, ...], ...]] = (
    (POOL_KEY_EKUBO_ETH_RETH,),
    (POOL_KEY_EKUBO_ETH_WSTETH, POOL_KEY_UNIV4_WSTETH_RETH),
    (POOL_KEY_EKUBO_ETH_WSTETH, POOL_KEY_CURVE_WSTETH_RETH_CRYPTO),
)

# Canonical 4 PBS builders reusing pbs_bundle.DEFAULT_PBS_BUILDERS_BY_NAME metadata.
CANONICAL_3TX_PBS_BUILDERS: Final[tuple[str, ...]] = (
    "titan",
    "beaverbuild",
    "buildernet",
    "flashbots",
)
CANONICAL_3TX_PBS_BUILDER_SET: Final[frozenset[str]] = frozenset(CANONICAL_3TX_PBS_BUILDERS)
FINAL_TX_REFUND_INDEX: Final[int] = 2

# Bribe allocation policies.
BRIBE_POLICY_PROPORTIONAL: Final[str] = "proportional_net_profit"
BRIBE_POLICY_REVERSE_WATERFALL: Final[str] = "reverse_waterfall_final_tx"
VALID_BRIBE_POLICIES: Final[frozenset[str]] = frozenset(
    {
        BRIBE_POLICY_PROPORTIONAL,
        BRIBE_POLICY_REVERSE_WATERFALL,
    }
)
DEFAULT_BRIBE_POLICY: Final[str] = BRIBE_POLICY_PROPORTIONAL

# Refund alignment classifications.
REFUND_ALIGNMENT_ZERO_BRIBE: Final[str] = "zero_bribe_no_coinbase_payment"
REFUND_ALIGNMENT_FULLY_CONCENTRATED_TX3: Final[str] = "fully_concentrated_on_final_tx3"
REFUND_ALIGNMENT_TAIL_SPILL_TX3_TX2: Final[str] = "tail_spill_tx3_then_tx2"
REFUND_ALIGNMENT_DISTRIBUTED_3TX: Final[str] = "distributed_across_three_txs"

# Fluid first-hop interpolation mode.
FLUID_INTERPOLATION_MODE: Final[str] = "conservative_piecewise_linear_upper_bound_cost"

# Timestamp sources.
TIMESTAMP_SOURCE_EXPLICIT: Final[str] = "explicit_override"
TIMESTAMP_SOURCE_FLUID_HEADER: Final[str] = "fluid_probe_block_header"
TIMESTAMP_SOURCE_SYNTHETIC_BLOCK: Final[str] = "synthetic_block_derived"
VALID_TIMESTAMP_SOURCES: Final[frozenset[str]] = frozenset(
    {
        TIMESTAMP_SOURCE_EXPLICIT,
        TIMESTAMP_SOURCE_FLUID_HEADER,
        TIMESTAMP_SOURCE_SYNTHETIC_BLOCK,
    }
)

_UNIV4_POOL_ID_BY_VENUE: Final[dict[str, str]] = {
    UNIV4_WSTETH_RETH_PRIMARY_VENUE: UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
    UNIV4_WSTETH_RETH_SECONDARY_VENUE: UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
}

# Strict regex validators.
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_LOWER_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{40}$")
_POOL_ID_RE: Final[re.Pattern[str]] = re.compile(r"^0x(?:[0-9a-f]{40}|[0-9a-f]{64})$")

# Locked non-authority keys and forbidden signing/submission keys.
_MUST_BE_TRUE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "shadow_only",
        "observation_only",
        "unsigned_only",
    }
)
_MUST_BE_FALSE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "raw_signed_tx_present",
        "broadcast_attempted",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    }
)
_FORBIDDEN_KEY_NAMES: Final[frozenset[str]] = frozenset(
    {
        "raw_signed_tx",
        "raw_tx",
        "raw_txs",
        "signed_tx",
        "signed_txs",
        "signing_key",
        f"private{'_'}key",
        "mnemonic",
        "seed_phrase",
    }
)

# Exact schema key sets for fail-closed verification.
_SPEC_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "chain_id",
        "architecture_mode",
        "tx_count",
        "tx_order",
        "base_nonce",
        "nonce_offsets",
        "tx1_nonce",
        "tx2_nonce",
        "tx3_nonce",
        "tx_nonces",
        "strict_sequential_nonces",
        "allow_partial_inclusion",
        "state_block_number",
        "target_block_number",
        "timestamp",
        "tx1_intent_sha256",
        "tx2_intent_sha256",
        "tx3_intent_sha256",
        "tx1_placeholder_hash",
        "tx2_placeholder_hash",
        "tx3_placeholder_hash",
        "revertingTxHashes",
        "droppingTxHashes",
        "canRevert",
        "bribe_policy",
        "tx1_bribe_wei",
        "tx2_bribe_wei",
        "tx3_bribe_wei",
        "total_policy_bribe_wei",
        "final_tx3_bribe_share_bps",
        "refund_recipient_alignment",
        "builder_targets",
        "eth_call_bundle_preview",
        "mev_sim_bundle_preview",
        "builder_previews",
        "shadow_only",
        "observation_only",
        "unsigned_only",
        "raw_signed_tx_present",
        "broadcast_attempted",
        "rpc_cost_usd_micros",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
        "spec_sha256",
    }
)
_REFUND_ALIGNMENT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "refundIndex",
        "refundTxHashes",
        "titan_refund_index",
        "beaverbuild_refund_tx_hashes",
        "final_tx_index",
        "final_tx_bribe_share_bps",
        "bribe_fully_concentrated_on_tx3",
        "alignment_status",
    }
)
_ETH_CALL_PREVIEW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "method",
        "tx_placeholders",
        "tx_nonces",
        "blockNumber",
        "stateBlockNumber",
        "timestamp",
        "revertingTxHashes",
        "droppingTxHashes",
        "canRevert",
        "refundIndex",
        "refundTxHashes",
    }
)
_MEV_SIM_PREVIEW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "method",
        "version",
        "tx_nonces",
        "inclusion",
        "body",
        "revertingTxHashes",
        "droppingTxHashes",
        "canRevert",
        "privacy",
    }
)
_MEV_SIM_INCLUSION_KEYS: Final[frozenset[str]] = frozenset({"block", "maxBlock"})
_MEV_SIM_BODY_ITEM_KEYS: Final[frozenset[str]] = frozenset({"tx_placeholder", "canRevert"})
_MEV_SIM_PRIVACY_KEYS: Final[frozenset[str]] = frozenset({"hints", "builders"})
_TITAN_PREVIEW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "builder",
        "rpc_url",
        "protocol",
        "method",
        "tx_placeholders",
        "tx_nonces",
        "blockNumber",
        "stateBlockNumber",
        "timestamp",
        "revertingTxHashes",
        "droppingTxHashes",
        "canRevert",
        "refundIndex",
        "allow_partial_inclusion",
        "unsigned_only",
        "broadcast_attempted",
    }
)
_BEAVER_PREVIEW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "builder",
        "rpc_url",
        "protocol",
        "method",
        "tx_placeholders",
        "tx_nonces",
        "blockNumber",
        "stateBlockNumber",
        "timestamp",
        "revertingTxHashes",
        "droppingTxHashes",
        "canRevert",
        "refundTxHashes",
        "allow_partial_inclusion",
        "unsigned_only",
        "broadcast_attempted",
    }
)
_MEV_BUILDER_PREVIEW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "builder",
        "rpc_url",
        "protocol",
        "method",
        "version",
        "tx_nonces",
        "inclusion",
        "body",
        "revertingTxHashes",
        "droppingTxHashes",
        "canRevert",
        "privacy",
        "allow_partial_inclusion",
        "unsigned_only",
        "broadcast_attempted",
    }
)
_LEDGER_KEYS: Final[frozenset[str]] = frozenset(
    {
        "architecture_mode",
        "total_pool_slots",
        "unique_pool_count",
        "pool_overlap_count",
        "all_legs_pool_disjoint",
        "shared_pools",
        "requires_shared_pool_sequential_depletion",
        "sequential_depletion_accounted",
        "self_bid_collisions_admitted",
        "anti_self_bid_ledger_verified",
        "tx_pool_assignments",
        "unique_pool_keys",
        "unique_pool_ids",
    }
)
_TX_POOL_ASSIGNMENT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "tx_index",
        "tx_label",
        "leg_key",
        "pool_keys",
        "pool_ids",
        "anti_self_bid_admitted",
        "anti_self_bid_action",
        "anti_self_bid_reason",
        "conflicting_pool_keys",
    }
)
_BRIBE_ALLOCATION_KEYS: Final[frozenset[str]] = frozenset(
    {
        "policy",
        "bribe_share_bps",
        "tx1_net_before_bribe_wei",
        "tx2_net_before_bribe_wei",
        "tx3_net_before_bribe_wei",
        "combined_net_before_bribe_wei",
        "tx1_headroom_wei",
        "tx2_headroom_wei",
        "tx3_headroom_wei",
        "total_policy_bribe_wei",
        "tx1_bribe_wei",
        "tx2_bribe_wei",
        "tx3_bribe_wei",
        "sum_tx_bribes_wei",
        "conservation_drift_wei",
        "tx1_net_profit_after_bribe_wei",
        "tx2_net_profit_after_bribe_wei",
        "tx3_net_profit_after_bribe_wei",
        "combined_net_profit_after_bribe_wei",
        "all_txs_solvent_after_bribe",
        "final_tx3_bribe_share_bps",
        "fully_concentrated_on_tx3",
    }
)
_BRIBE_COMPARISON_KEYS: Final[frozenset[str]] = frozenset(
    {
        "proportional_tx1_bribe_wei",
        "proportional_tx2_bribe_wei",
        "proportional_tx3_bribe_wei",
        "proportional_tx3_share_bps",
        "reverse_waterfall_tx1_bribe_wei",
        "reverse_waterfall_tx2_bribe_wei",
        "reverse_waterfall_tx3_bribe_wei",
        "reverse_waterfall_tx3_share_bps",
        "bribe_concentration_lift_bps",
        "reverse_waterfall_tx3_bribe_delta_wei",
    }
)
_FLUID_MODEL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "pool_key",
        "pool_address",
        "interpolation_mode",
        "extrapolation_permitted",
        "quotable_knot_count",
        "max_quotable_wsteth_out_wei",
        "total_available_wsteth_wei",
        "curve_wsteth_in_wei",
        "lower_knot_wsteth_out_wei",
        "lower_knot_eth_in_wei",
        "upper_knot_wsteth_out_wei",
        "upper_knot_eth_in_wei",
        "fluid_disjoint_tx3_eth_in_wei",
        "shared_ekubo_tx3_eth_in_wei",
        "shared_ekubo_marginal_slippage_wei",
        "tx3_first_hop_eth_savings_vs_shared_wei",
        "fluid_vs_ekubo_gas_delta",
        "fluid_extra_gas_cost_wei",
        "fluid_disjoint_net_gain_vs_shared_wei",
    }
)
_LEG_KEYS: Final[frozenset[str]] = frozenset(
    {
        "tx_index",
        "tx_label",
        "leg_key",
        "nonce_offset",
        "nonce",
        "pool_keys",
        "pool_ids",
        "reth_burned_wei",
        "wsteth_intermediate_wei",
        "eth_in_wei",
        "eth_redeemed_wei",
        "gross_profit_wei",
        "gas_used",
        "gas_cost_wei",
        "net_before_bribe_wei",
        "bribe_headroom_wei",
        "bribe_wei",
        "net_profit_after_bribe_wei",
        "intent_sha256",
        "placeholder_hash",
    }
)
_PROVENANCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "chain_id",
        "tri_deep_eval_schema",
        "tri_deep_eval_report_sha256",
        "tri_deep_eval_file_sha256",
        "tri_deep_eval_binding_sha256",
        "cl_probe_block_number",
        "cl_probe_block_hash",
        "wsteth_pools_block_number",
        "wsteth_pools_block_hash",
        "curve_venues_block_number",
        "curve_venues_block_hash",
        "fluid_probe_included",
        "fluid_probe_schema",
        "fluid_probe_report_sha256",
        "fluid_probe_file_sha256",
        "fluid_probe_binding_sha256",
        "fluid_probe_block_number",
        "fluid_probe_block_hash",
        "state_block_number",
        "target_block_number",
        "reference_timestamp",
        "timestamp_source",
        "effective_exchange_rate_wad",
        "same_block_all_inputs",
        "block_drift_curve_vs_cl",
        "block_drift_wsteth_vs_cl",
        "block_drift_fluid_vs_cl",
        "block_drift_fluid_vs_curve",
        "cross_block_caveat_required",
        "bundle_binding_sha256",
    }
)
_PARAMETERS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "surge_id",
        "surge_deposit_eth_wei",
        "base_fee_wei",
        "bribe_policy",
        "bribe_share_bps",
        "base_nonce",
        "builder_targets",
        "ekubo_0d_gas",
        "wsteth_two_hop_0d_gas",
        "curve_wsteth_tx_base_gas",
        "fluid_vs_ekubo_gas_delta",
        "tx1_gas_used",
        "tx2_gas_used",
        "tx3_gas_used",
        "total_gas_used",
    }
)
_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "architecture_mode",
        "bribe_policy",
        "tx_count",
        "unique_pool_count",
        "pool_overlap_count",
        "all_legs_pool_disjoint",
        "sequential_depletion_accounted",
        "self_bid_collisions_admitted",
        "total_reth_burned_wei",
        "total_eth_in_wei",
        "combined_eth_redeemed_wei",
        "eval_aggregate_rounding_dust_wei",
        "combined_gross_profit_wei",
        "total_gas_used",
        "total_gas_cost_wei",
        "combined_net_before_bribe_wei",
        "total_policy_bribe_wei",
        "combined_net_profit_after_bribe_wei",
        "final_tx3_bribe_share_bps",
        "bribe_concentration_lift_bps",
        "builder_count",
        "shared_first_hop_marginal_slippage_wei",
        "fluid_disjoint_net_gain_vs_shared_wei",
    }
)
_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "disclaimer",
        "architecture_mode",
        "provenance",
        "parameters",
        "disjointness_ledger",
        "fluid_first_hop_model",
        "legs",
        "bribe_allocation",
        "bribe_policy_comparison",
        "pbs_bundle_spec",
        "summary",
        "shadow_only",
        "observation_only",
        "unsigned_only",
        "raw_signed_tx_present",
        "broadcast_attempted",
        "rpc_cost_usd_micros",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
        "report_sha256",
    }
)


# ---------------------------------------------------------------------------
# Strict pure-integer, non-float, and non-authority validation helpers
# ---------------------------------------------------------------------------


def _locked_non_authority_fields() -> dict[str, Any]:
    return {
        "shadow_only": True,
        "observation_only": True,
        "unsigned_only": True,
        "raw_signed_tx_present": False,
        "broadcast_attempted": False,
        "rpc_cost_usd_micros": 0,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _contains_float(value: object) -> bool:
    if type(value) is float:
        return True
    if isinstance(value, Mapping):
        return any(_contains_float(k) or _contains_float(v) for k, v in value.items())
    if isinstance(value, list | tuple):
        return any(_contains_float(item) for item in value)
    return False


def _has_unlocked_nested_authority(value: object) -> bool:
    if type(value) is str and value in FORBIDDEN_SUBMISSION_METHODS:
        return True
    if isinstance(value, Mapping):
        for k, v in value.items():
            if type(k) is str:
                if k in _FORBIDDEN_KEY_NAMES:
                    return True
                if k in _MUST_BE_TRUE_KEYS and v is not True:
                    return True
                if k in _MUST_BE_FALSE_KEYS and v is not False:
                    return True
                if k == "rpc_cost_usd_micros" and (type(v) is not int or v != 0):
                    return True
            if _has_unlocked_nested_authority(v):
                return True
        return False
    if isinstance(value, list | tuple):
        return any(_has_unlocked_nested_authority(item) for item in value)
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


def _is_hash32(value: object) -> bool:
    return type(value) is str and _HASH32_RE.fullmatch(value) is not None


def _is_pool_id(value: object) -> bool:
    return type(value) is str and _POOL_ID_RE.fullmatch(value) is not None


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
    if not _is_sha256(value):
        raise ValueError(f"{name} must be a lowercase 64-hex sha256 digest, got {value!r}")
    return str(value)


def _require_hash32(value: object, name: str) -> str:
    if not _is_hash32(value):
        raise ValueError(f"{name} must be a lowercase 32-byte 0x-prefixed hex hash, got {value!r}")
    return str(value)


def _require_pool_id(value: object, name: str) -> str:
    if not _is_pool_id(value):
        raise ValueError(
            f"{name} must be a lowercase 20-byte address or 32-byte pool id, got {value!r}"
        )
    return str(value)


def _ceil_div(numerator: int, denominator: int) -> int:
    return (numerator + denominator - 1) // denominator


def _tx_order_for_mode(architecture_mode: str) -> tuple[str, str, str]:
    if architecture_mode == MODE_TRI_DEEP_FLUID_DISJOINT_3TX:
        return TX_ORDER_FLUID_DISJOINT_3TX
    if architecture_mode == MODE_TRI_DEEP_SHARED_EKUBO_3TX:
        return TX_ORDER_SHARED_EKUBO_3TX
    raise ValueError(
        f"architecture_mode must be one of {sorted(VALID_ARCHITECTURE_MODES)}, "
        f"got {architecture_mode!r}"
    )


def _expected_pool_keys_for_mode(architecture_mode: str) -> tuple[tuple[str, ...], ...]:
    if architecture_mode == MODE_TRI_DEEP_FLUID_DISJOINT_3TX:
        return FLUID_DISJOINT_3TX_POOL_KEYS
    if architecture_mode == MODE_TRI_DEEP_SHARED_EKUBO_3TX:
        return SHARED_EKUBO_3TX_POOL_KEYS
    raise ValueError(
        f"architecture_mode must be one of {sorted(VALID_ARCHITECTURE_MODES)}, "
        f"got {architecture_mode!r}"
    )


def _validate_builder_targets(builder_targets: object) -> tuple[str, ...]:
    if isinstance(builder_targets, str | bytes) or not isinstance(builder_targets, Sequence):
        raise TypeError("builder_targets must be a sequence of canonical PBS builder names")
    if len(builder_targets) == 0:
        raise ValueError("builder_targets must not be empty")
    seen: set[str] = set()
    validated: list[str] = []
    for idx, item in enumerate(builder_targets):
        if (
            type(item) is not str
            or item not in CANONICAL_3TX_PBS_BUILDER_SET
            or item not in DEFAULT_PBS_BUILDERS_BY_NAME
        ):
            raise ValueError(
                f"builder_targets[{idx}] must be one of {list(CANONICAL_3TX_PBS_BUILDERS)}, "
                f"got {item!r}"
            )
        if item in seen:
            raise ValueError(f"duplicate builder {item!r} in builder_targets")
        seen.add(item)
        validated.append(item)
    return tuple(validated)


def derive_unsigned_tx_placeholder_hash(tx_index: int, intent_sha256: str) -> str:
    """Derive deterministic 32-byte unsigned placeholder hash for ``tx_index`` (0, 1, 2)."""
    idx = _strict_int(tx_index, "tx_index", low=0, high=2)
    sha = _require_sha256(intent_sha256, "intent_sha256")
    return "0x" + sha256_hex(f"oasis-unsigned-3tx-placeholder:{idx}:{sha}".encode("ascii"))


def _compute_leg_intent_sha256(
    *,
    architecture_mode: str,
    state_block_number: int,
    target_block_number: int,
    tx_index: int,
    leg_key: str,
    nonce: int,
    pool_keys: Sequence[str],
    pool_ids: Sequence[str],
    reth_burned_wei: int,
    wsteth_intermediate_wei: int | None,
    eth_in_wei: int,
    gas_used: int,
    bribe_wei: int,
) -> str:
    intent_doc: dict[str, Any] = {
        "schema": "oasis.reth-tri-deep-3tx-unsigned-leg-intent.v1",
        "chain_id": CHAIN_ID,
        "architecture_mode": architecture_mode,
        "state_block_number": state_block_number,
        "target_block_number": target_block_number,
        "tx_index": tx_index,
        "leg_key": leg_key,
        "nonce": nonce,
        "pool_keys": list(pool_keys),
        "pool_ids": list(pool_ids),
        "reth_burned_wei": reth_burned_wei,
        "wsteth_intermediate_wei": wsteth_intermediate_wei,
        "eth_in_wei": eth_in_wei,
        "gas_used": gas_used,
        "bribe_wei": bribe_wei,
        "unsigned_only": True,
        "shadow_only": True,
        "broadcast_attempted": False,
    }
    return sha256_hex(canonical_json(intent_doc))


def compute_bundle_binding_sha256(
    *,
    chain_id: int,
    architecture_mode: str,
    tri_deep_eval_report_sha256: str,
    fluid_probe_report_sha256: str | None,
    surge_deposit_eth_wei: int,
    base_fee_wei: int,
    bribe_policy: str,
    bribe_share_bps: int,
    base_nonce: int,
    pbs_spec_sha256: str,
) -> str:
    """Compute canonical SHA-256 binding inputs, parameters, and unsigned 3-tx PBS spec."""
    payload: dict[str, Any] = {
        "schema": SHADOW_BUNDLE_3TX_SCHEMA,
        "chain_id": chain_id,
        "architecture_mode": architecture_mode,
        "tri_deep_eval_report_sha256": tri_deep_eval_report_sha256,
        "fluid_probe_report_sha256": fluid_probe_report_sha256,
        "surge_deposit_eth_wei": surge_deposit_eth_wei,
        "base_fee_wei": base_fee_wei,
        "bribe_policy": bribe_policy,
        "bribe_share_bps": bribe_share_bps,
        "base_nonce": base_nonce,
        "pbs_spec_sha256": pbs_spec_sha256,
    }
    return sha256_hex(canonical_json(payload))


# ---------------------------------------------------------------------------
# Subsystem 1: Exact Pure-Integer Bribe Allocation Engine (0-wei Conservation)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BribeAllocation3Tx:
    """Verified, 0-wei conserved 3-tx bribe allocation with per-tx solvency proofs."""

    policy: str
    bribe_share_bps: int
    tx1_net_before_bribe_wei: int
    tx2_net_before_bribe_wei: int
    tx3_net_before_bribe_wei: int
    combined_net_before_bribe_wei: int
    tx1_headroom_wei: int
    tx2_headroom_wei: int
    tx3_headroom_wei: int
    total_policy_bribe_wei: int
    tx1_bribe_wei: int
    tx2_bribe_wei: int
    tx3_bribe_wei: int
    sum_tx_bribes_wei: int
    conservation_drift_wei: int
    tx1_net_profit_after_bribe_wei: int
    tx2_net_profit_after_bribe_wei: int
    tx3_net_profit_after_bribe_wei: int
    combined_net_profit_after_bribe_wei: int
    all_txs_solvent_after_bribe: bool
    final_tx3_bribe_share_bps: int
    fully_concentrated_on_tx3: bool

    def __post_init__(self) -> None:
        if type(self.policy) is not str or self.policy not in VALID_BRIBE_POLICIES:
            raise ValueError(
                f"policy must be one of {sorted(VALID_BRIBE_POLICIES)}, got {self.policy!r}"
            )
        bps = _strict_int(self.bribe_share_bps, "bribe_share_bps", low=0, high=BPS_SCALE)
        n1 = _strict_int(self.tx1_net_before_bribe_wei, "tx1_net_before_bribe_wei", low=0)
        n2 = _strict_int(self.tx2_net_before_bribe_wei, "tx2_net_before_bribe_wei", low=0)
        n3 = _strict_int(self.tx3_net_before_bribe_wei, "tx3_net_before_bribe_wei", low=0)
        combined = _strict_int(
            self.combined_net_before_bribe_wei, "combined_net_before_bribe_wei", low=0
        )
        if combined != n1 + n2 + n3:
            raise ValueError("combined_net_before_bribe_wei does not equal sum of tx pre-bribe net")

        h1 = _strict_int(self.tx1_headroom_wei, "tx1_headroom_wei", low=0, high=UINT64_MAX)
        h2 = _strict_int(self.tx2_headroom_wei, "tx2_headroom_wei", low=0, high=UINT64_MAX)
        h3 = _strict_int(self.tx3_headroom_wei, "tx3_headroom_wei", low=0, high=UINT64_MAX)
        if h1 > n1 or h2 > n2 or h3 > n3:
            raise ValueError("tx headroom cannot exceed tx net_before_bribe_wei")

        total = _strict_int(self.total_policy_bribe_wei, "total_policy_bribe_wei", low=0)
        expected_total = (combined * bps) // BPS_SCALE
        if total != expected_total:
            raise ValueError(f"total_policy_bribe_wei ({total}) must equal {expected_total}")

        b1 = _strict_int(self.tx1_bribe_wei, "tx1_bribe_wei", low=0, high=h1)
        b2 = _strict_int(self.tx2_bribe_wei, "tx2_bribe_wei", low=0, high=h2)
        b3 = _strict_int(self.tx3_bribe_wei, "tx3_bribe_wei", low=0, high=h3)
        sum_b = _strict_int(self.sum_tx_bribes_wei, "sum_tx_bribes_wei", low=0)
        drift = _strict_int(self.conservation_drift_wei, "conservation_drift_wei")
        if sum_b != b1 + b2 + b3 or sum_b != total or drift != 0:
            raise ValueError("exact 0-wei bribe conservation invariant violated")

        a1 = _strict_int(
            self.tx1_net_profit_after_bribe_wei, "tx1_net_profit_after_bribe_wei", low=0
        )
        a2 = _strict_int(
            self.tx2_net_profit_after_bribe_wei, "tx2_net_profit_after_bribe_wei", low=0
        )
        a3 = _strict_int(
            self.tx3_net_profit_after_bribe_wei, "tx3_net_profit_after_bribe_wei", low=0
        )
        comb_after = _strict_int(
            self.combined_net_profit_after_bribe_wei, "combined_net_profit_after_bribe_wei", low=0
        )
        if a1 != n1 - b1 or a2 != n2 - b2 or a3 != n3 - b3 or comb_after != combined - total:
            raise ValueError("post-bribe net profit conservation mismatch")

        if (
            _strict_bool(self.all_txs_solvent_after_bribe, "all_txs_solvent_after_bribe")
            is not True
        ):
            raise ValueError("all_txs_solvent_after_bribe must be True")

        expected_share = (b3 * BPS_SCALE) // total if total > 0 else 0
        share = _strict_int(
            self.final_tx3_bribe_share_bps, "final_tx3_bribe_share_bps", low=0, high=BPS_SCALE
        )
        if share != expected_share:
            raise ValueError(f"final_tx3_bribe_share_bps ({share}) must equal {expected_share}")

        expected_full = b1 == 0 and b2 == 0 and b3 > 0
        if (
            _strict_bool(self.fully_concentrated_on_tx3, "fully_concentrated_on_tx3")
            is not expected_full
        ):
            raise ValueError(f"fully_concentrated_on_tx3 must be {expected_full}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy": self.policy,
            "bribe_share_bps": self.bribe_share_bps,
            "tx1_net_before_bribe_wei": self.tx1_net_before_bribe_wei,
            "tx2_net_before_bribe_wei": self.tx2_net_before_bribe_wei,
            "tx3_net_before_bribe_wei": self.tx3_net_before_bribe_wei,
            "combined_net_before_bribe_wei": self.combined_net_before_bribe_wei,
            "tx1_headroom_wei": self.tx1_headroom_wei,
            "tx2_headroom_wei": self.tx2_headroom_wei,
            "tx3_headroom_wei": self.tx3_headroom_wei,
            "total_policy_bribe_wei": self.total_policy_bribe_wei,
            "tx1_bribe_wei": self.tx1_bribe_wei,
            "tx2_bribe_wei": self.tx2_bribe_wei,
            "tx3_bribe_wei": self.tx3_bribe_wei,
            "sum_tx_bribes_wei": self.sum_tx_bribes_wei,
            "conservation_drift_wei": self.conservation_drift_wei,
            "tx1_net_profit_after_bribe_wei": self.tx1_net_profit_after_bribe_wei,
            "tx2_net_profit_after_bribe_wei": self.tx2_net_profit_after_bribe_wei,
            "tx3_net_profit_after_bribe_wei": self.tx3_net_profit_after_bribe_wei,
            "combined_net_profit_after_bribe_wei": self.combined_net_profit_after_bribe_wei,
            "all_txs_solvent_after_bribe": self.all_txs_solvent_after_bribe,
            "final_tx3_bribe_share_bps": self.final_tx3_bribe_share_bps,
            "fully_concentrated_on_tx3": self.fully_concentrated_on_tx3,
        }


def _allocate_proportional_3tx_exact(
    total_bribe_wei: int,
    nets: tuple[int, int, int],
    headrooms: tuple[int, int, int],
) -> tuple[int, int, int]:
    """Proportional pure-integer allocation capped by per-tx headroom with 0-wei conservation."""
    if total_bribe_wei == 0:
        return (0, 0, 0)
    combined = nets[0] + nets[1] + nets[2]
    if combined <= 0:
        raise ValueError("combined net profit must be positive when total_bribe_wei > 0")

    bribes = [min((total_bribe_wei * nets[i]) // combined, headrooms[i]) for i in range(3)]
    remaining = total_bribe_wei - sum(bribes)

    # Exact iterative water-filling on uncapped legs followed by Hamilton largest-remainder
    # rounding dust assignment (tie-broken tx3 -> tx2 -> tx1).
    while remaining > 0:
        active = [i for i in range(3) if bribes[i] < headrooms[i]]
        if not active:
            raise ValueError("proportional bribe exceeded combined per-tx headroom")
        active_weight = sum(nets[i] for i in active)
        if active_weight <= 0:
            raise ValueError("active uncapped legs have non-positive net profit weight")
        added_total = 0
        for i in active:
            slack = headrooms[i] - bribes[i]
            share = min(slack, (remaining * nets[i]) // active_weight)
            if share > 0:
                bribes[i] += share
                added_total += share
        remaining -= added_total
        if added_total == 0:
            # Remaining is strictly < len(active) <= 3 wei of integer floor dust.
            ranked = sorted(
                active,
                key=lambda i: ((total_bribe_wei * nets[i]) % combined, i),
                reverse=True,
            )
            for i in ranked:
                if remaining == 0:
                    break
                bribes[i] += 1
                remaining -= 1

    return (bribes[0], bribes[1], bribes[2])


def _allocate_reverse_waterfall_3tx_exact(
    total_bribe_wei: int,
    headrooms: tuple[int, int, int],
) -> tuple[int, int, int]:
    """Reverse-waterfall (tx3 -> tx2 -> tx1) pure-integer allocation with 0-wei conservation."""
    tx3_bribe = min(total_bribe_wei, headrooms[2])
    rem_after_tx3 = total_bribe_wei - tx3_bribe
    tx2_bribe = min(rem_after_tx3, headrooms[1])
    rem_after_tx2 = rem_after_tx3 - tx2_bribe
    tx1_bribe = min(rem_after_tx2, headrooms[0])
    if tx1_bribe + tx2_bribe + tx3_bribe != total_bribe_wei:
        raise ValueError("reverse-waterfall bribe exceeded combined per-tx headroom")
    return (tx1_bribe, tx2_bribe, tx3_bribe)


def allocate_tri_3tx_bribe(
    *,
    tx1_net_before_bribe_wei: int,
    tx2_net_before_bribe_wei: int,
    tx3_net_before_bribe_wei: int,
    bribe_share_bps: int,
    policy: str = DEFAULT_BRIBE_POLICY,
    max_bribe_per_tx_wei: int = UINT64_MAX,
) -> BribeAllocation3Tx:
    """Allocate 3-tx bundle bribe with exact 0-wei conservation and per-tx solvency guarantees."""
    if type(policy) is not str or policy not in VALID_BRIBE_POLICIES:
        raise ValueError(f"policy must be one of {sorted(VALID_BRIBE_POLICIES)}, got {policy!r}")
    bps = _strict_int(bribe_share_bps, "bribe_share_bps", low=0, high=BPS_SCALE)
    cap_per_tx = _strict_int(max_bribe_per_tx_wei, "max_bribe_per_tx_wei", low=1, high=UINT64_MAX)
    n1 = _strict_int(tx1_net_before_bribe_wei, "tx1_net_before_bribe_wei", low=0)
    n2 = _strict_int(tx2_net_before_bribe_wei, "tx2_net_before_bribe_wei", low=0)
    n3 = _strict_int(tx3_net_before_bribe_wei, "tx3_net_before_bribe_wei", low=0)

    combined = n1 + n2 + n3
    h1 = min(n1, cap_per_tx)
    h2 = min(n2, cap_per_tx)
    h3 = min(n3, cap_per_tx)
    total_policy_bribe = (combined * bps) // BPS_SCALE

    if total_policy_bribe > h1 + h2 + h3:
        raise ValueError(
            f"total_policy_bribe_wei ({total_policy_bribe}) exceeds combined per-tx "
            f"uint64/solvency headroom ({h1 + h2 + h3})"
        )

    if policy == BRIBE_POLICY_PROPORTIONAL:
        b1, b2, b3 = _allocate_proportional_3tx_exact(
            total_policy_bribe, (n1, n2, n3), (h1, h2, h3)
        )
    else:
        b1, b2, b3 = _allocate_reverse_waterfall_3tx_exact(total_policy_bribe, (h1, h2, h3))

    sum_b = b1 + b2 + b3
    drift = total_policy_bribe - sum_b
    a1 = n1 - b1
    a2 = n2 - b2
    a3 = n3 - b3
    final_share_bps = (b3 * BPS_SCALE) // total_policy_bribe if total_policy_bribe > 0 else 0
    fully_conc = b1 == 0 and b2 == 0 and b3 > 0

    return BribeAllocation3Tx(
        policy=policy,
        bribe_share_bps=bps,
        tx1_net_before_bribe_wei=n1,
        tx2_net_before_bribe_wei=n2,
        tx3_net_before_bribe_wei=n3,
        combined_net_before_bribe_wei=combined,
        tx1_headroom_wei=h1,
        tx2_headroom_wei=h2,
        tx3_headroom_wei=h3,
        total_policy_bribe_wei=total_policy_bribe,
        tx1_bribe_wei=b1,
        tx2_bribe_wei=b2,
        tx3_bribe_wei=b3,
        sum_tx_bribes_wei=sum_b,
        conservation_drift_wei=drift,
        tx1_net_profit_after_bribe_wei=a1,
        tx2_net_profit_after_bribe_wei=a2,
        tx3_net_profit_after_bribe_wei=a3,
        combined_net_profit_after_bribe_wei=combined - total_policy_bribe,
        all_txs_solvent_after_bribe=True,
        final_tx3_bribe_share_bps=final_share_bps,
        fully_concentrated_on_tx3=fully_conc,
    )


def compare_tri_3tx_bribe_policies(
    *,
    tx1_net_before_bribe_wei: int,
    tx2_net_before_bribe_wei: int,
    tx3_net_before_bribe_wei: int,
    bribe_share_bps: int,
    max_bribe_per_tx_wei: int = UINT64_MAX,
) -> dict[str, Any]:
    """Compare ``proportional_net_profit`` vs ``reverse_waterfall_final_tx`` on identical legs."""
    prop = allocate_tri_3tx_bribe(
        tx1_net_before_bribe_wei=tx1_net_before_bribe_wei,
        tx2_net_before_bribe_wei=tx2_net_before_bribe_wei,
        tx3_net_before_bribe_wei=tx3_net_before_bribe_wei,
        bribe_share_bps=bribe_share_bps,
        policy=BRIBE_POLICY_PROPORTIONAL,
        max_bribe_per_tx_wei=max_bribe_per_tx_wei,
    )
    rw = allocate_tri_3tx_bribe(
        tx1_net_before_bribe_wei=tx1_net_before_bribe_wei,
        tx2_net_before_bribe_wei=tx2_net_before_bribe_wei,
        tx3_net_before_bribe_wei=tx3_net_before_bribe_wei,
        bribe_share_bps=bribe_share_bps,
        policy=BRIBE_POLICY_REVERSE_WATERFALL,
        max_bribe_per_tx_wei=max_bribe_per_tx_wei,
    )
    lift_bps = rw.final_tx3_bribe_share_bps - prop.final_tx3_bribe_share_bps
    if lift_bps < 0 or rw.tx3_bribe_wei < prop.tx3_bribe_wei:
        raise RuntimeError("reverse-waterfall invariant violated: tx3 share below proportional")
    return {
        "proportional_tx1_bribe_wei": prop.tx1_bribe_wei,
        "proportional_tx2_bribe_wei": prop.tx2_bribe_wei,
        "proportional_tx3_bribe_wei": prop.tx3_bribe_wei,
        "proportional_tx3_share_bps": prop.final_tx3_bribe_share_bps,
        "reverse_waterfall_tx1_bribe_wei": rw.tx1_bribe_wei,
        "reverse_waterfall_tx2_bribe_wei": rw.tx2_bribe_wei,
        "reverse_waterfall_tx3_bribe_wei": rw.tx3_bribe_wei,
        "reverse_waterfall_tx3_share_bps": rw.final_tx3_bribe_share_bps,
        "bribe_concentration_lift_bps": lift_bps,
        "reverse_waterfall_tx3_bribe_delta_wei": rw.tx3_bribe_wei - prop.tx3_bribe_wei,
    }


def verify_bribe_allocation_3tx(
    allocation: object,
    *,
    max_bribe_per_tx_wei: int = UINT64_MAX,
) -> bool:
    """Fail-closed verifier for a serialized ``BribeAllocation3Tx`` dict."""
    if not isinstance(allocation, Mapping) or _contains_float(allocation):
        return False
    if set(allocation.keys()) != _BRIBE_ALLOCATION_KEYS:
        return False
    policy = allocation["policy"]
    bps = allocation["bribe_share_bps"]
    n1 = allocation["tx1_net_before_bribe_wei"]
    n2 = allocation["tx2_net_before_bribe_wei"]
    n3 = allocation["tx3_net_before_bribe_wei"]
    if (
        type(policy) is not str
        or policy not in VALID_BRIBE_POLICIES
        or not _is_nonneg_int(bps)
        or bps > BPS_SCALE
        or not _is_nonneg_int(n1)
        or not _is_nonneg_int(n2)
        or not _is_nonneg_int(n3)
    ):
        return False
    try:
        recomputed = allocate_tri_3tx_bribe(
            tx1_net_before_bribe_wei=n1,
            tx2_net_before_bribe_wei=n2,
            tx3_net_before_bribe_wei=n3,
            bribe_share_bps=bps,
            policy=policy,
            max_bribe_per_tx_wei=max_bribe_per_tx_wei,
        ).to_dict()
    except ValueError, TypeError:
        return False
    for key in _BRIBE_ALLOCATION_KEYS:
        val = allocation[key]
        exp = recomputed[key]
        if type(val) is not type(exp) or val != exp:
            return False
    return True


# ---------------------------------------------------------------------------
# Subsystem 2: Non-Splitting 3-Tx PBS Builder Bundle Spec
# ---------------------------------------------------------------------------


def _refund_alignment_status_3tx(
    tx1_bribe_wei: int,
    tx2_bribe_wei: int,
    tx3_bribe_wei: int,
) -> str:
    combined = tx1_bribe_wei + tx2_bribe_wei + tx3_bribe_wei
    if combined == 0:
        return REFUND_ALIGNMENT_ZERO_BRIBE
    if tx1_bribe_wei == 0 and tx2_bribe_wei == 0 and tx3_bribe_wei == combined:
        return REFUND_ALIGNMENT_FULLY_CONCENTRATED_TX3
    if tx1_bribe_wei == 0 and tx2_bribe_wei > 0 and tx3_bribe_wei > 0:
        return REFUND_ALIGNMENT_TAIL_SPILL_TX3_TX2
    return REFUND_ALIGNMENT_DISTRIBUTED_3TX


def _build_eth_call_bundle_preview_3tx(
    *,
    state_block_number: int,
    target_block_number: int,
    timestamp: int,
    tx_placeholders: Sequence[str],
    tx_nonces: Sequence[int],
    tx3_placeholder_hash: str,
) -> dict[str, Any]:
    return {
        "method": "eth_callBundle",
        "tx_placeholders": list(tx_placeholders),
        "tx_nonces": list(tx_nonces),
        "blockNumber": hex(target_block_number),
        "stateBlockNumber": hex(state_block_number),
        "timestamp": timestamp,
        "revertingTxHashes": [],
        "droppingTxHashes": [],
        "canRevert": [False, False, False],
        "refundIndex": FINAL_TX_REFUND_INDEX,
        "refundTxHashes": [tx3_placeholder_hash],
    }


def _build_mev_sim_bundle_preview_3tx(
    *,
    target_block_number: int,
    tx_placeholders: Sequence[str],
    tx_nonces: Sequence[int],
    builder_targets: Sequence[str],
) -> dict[str, Any]:
    return {
        "method": "mev_simBundle",
        "version": "v0.1",
        "tx_nonces": list(tx_nonces),
        "inclusion": {
            "block": hex(target_block_number),
            "maxBlock": hex(target_block_number),
        },
        "body": [{"tx_placeholder": ph, "canRevert": False} for ph in tx_placeholders],
        "revertingTxHashes": [],
        "droppingTxHashes": [],
        "canRevert": [False, False, False],
        "privacy": {
            "hints": [],
            "builders": list(builder_targets),
        },
    }


def _build_per_builder_previews_3tx(
    *,
    state_block_number: int,
    target_block_number: int,
    timestamp: int,
    tx_placeholders: Sequence[str],
    tx_nonces: Sequence[int],
    tx3_placeholder_hash: str,
    builder_targets: Sequence[str],
) -> dict[str, dict[str, Any]]:
    previews: dict[str, dict[str, Any]] = {}
    for builder in builder_targets:
        endpoint = DEFAULT_PBS_BUILDERS_BY_NAME[builder]
        if builder == "titan":
            previews[builder] = {
                "builder": builder,
                "rpc_url": endpoint.rpc_url,
                "protocol": endpoint.protocol,
                "method": endpoint.protocol,
                "tx_placeholders": list(tx_placeholders),
                "tx_nonces": list(tx_nonces),
                "blockNumber": hex(target_block_number),
                "stateBlockNumber": hex(state_block_number),
                "timestamp": timestamp,
                "revertingTxHashes": [],
                "droppingTxHashes": [],
                "canRevert": [False, False, False],
                "refundIndex": FINAL_TX_REFUND_INDEX,
                "allow_partial_inclusion": False,
                "unsigned_only": True,
                "broadcast_attempted": False,
            }
        elif builder == "beaverbuild":
            previews[builder] = {
                "builder": builder,
                "rpc_url": endpoint.rpc_url,
                "protocol": endpoint.protocol,
                "method": endpoint.protocol,
                "tx_placeholders": list(tx_placeholders),
                "tx_nonces": list(tx_nonces),
                "blockNumber": hex(target_block_number),
                "stateBlockNumber": hex(state_block_number),
                "timestamp": timestamp,
                "revertingTxHashes": [],
                "droppingTxHashes": [],
                "canRevert": [False, False, False],
                "refundTxHashes": [tx3_placeholder_hash],
                "allow_partial_inclusion": False,
                "unsigned_only": True,
                "broadcast_attempted": False,
            }
        else:
            # buildernet and flashbots: mev_simBundle v0.1 with zero-revert body & empty drops.
            previews[builder] = {
                "builder": builder,
                "rpc_url": endpoint.rpc_url,
                "protocol": endpoint.protocol,
                "method": endpoint.protocol,
                "version": "v0.1",
                "tx_nonces": list(tx_nonces),
                "inclusion": {
                    "block": hex(target_block_number),
                    "maxBlock": hex(target_block_number),
                },
                "body": [{"tx_placeholder": ph, "canRevert": False} for ph in tx_placeholders],
                "revertingTxHashes": [],
                "droppingTxHashes": [],
                "canRevert": [False, False, False],
                "privacy": {
                    "hints": [],
                    "builders": list(builder_targets),
                },
                "allow_partial_inclusion": False,
                "unsigned_only": True,
                "broadcast_attempted": False,
            }
    return previews


@dataclass(frozen=True, slots=True)
class UnsignedSequential3TxPbsBundleSpec:
    """Unsigned, non-splitting 3-tx sequential PBS bundle specification across 4 builders.

    Structurally distinct from signed envelopes: never holds keys, signatures, or raw signed
    transactions, and enforces non-splitting guarantees across Titan, Beaverbuild, BuilderNet,
    and Flashbots (``revertingTxHashes == []``, ``droppingTxHashes == []``,
    ``canRevert == [False, False, False]``, ``strict_sequential_nonces == True``,
    ``refundIndex == 2``, and ``refundTxHashes == [tx3_placeholder_hash]``).
    """

    architecture_mode: str
    state_block_number: int
    target_block_number: int
    timestamp: int
    base_nonce: int
    tx1_intent_sha256: str
    tx2_intent_sha256: str
    tx3_intent_sha256: str
    bribe_policy: str
    tx1_bribe_wei: int
    tx2_bribe_wei: int
    tx3_bribe_wei: int
    total_policy_bribe_wei: int
    final_tx3_bribe_share_bps: int
    builder_targets: tuple[str, ...] = CANONICAL_3TX_PBS_BUILDERS
    chain_id: int = CHAIN_ID
    schema: str = UNSIGNED_SEQUENTIAL_3TX_PBS_SPEC_SCHEMA
    tx_count: int = 3
    tx_order: tuple[str, ...] = ()
    nonce_offsets: tuple[int, int, int] = SEQUENTIAL_3TX_NONCE_OFFSETS
    tx1_nonce: int = -1
    tx2_nonce: int = -1
    tx3_nonce: int = -1
    strict_sequential_nonces: bool = True
    allow_partial_inclusion: bool = False
    revertingTxHashes: tuple[str, ...] = ()
    droppingTxHashes: tuple[str, ...] = ()
    canRevert: tuple[bool, bool, bool] = (False, False, False)
    shadow_only: bool = True
    observation_only: bool = True
    unsigned_only: bool = True
    raw_signed_tx_present: bool = False
    broadcast_attempted: bool = False
    rpc_cost_usd_micros: int = 0
    execution_eligible: bool = False
    release_permitted: bool = False
    promotion_evaluated: bool = False
    counts_toward_direct_5bps_gate: bool = False
    spec_sha256: str = ""

    def __post_init__(self) -> None:
        if type(self.schema) is not str or self.schema != UNSIGNED_SEQUENTIAL_3TX_PBS_SPEC_SCHEMA:
            raise ValueError(
                f"schema must be {UNSIGNED_SEQUENTIAL_3TX_PBS_SPEC_SCHEMA!r}, got {self.schema!r}"
            )
        chain = _strict_int(self.chain_id, "chain_id", low=CHAIN_ID, high=CHAIN_ID)
        if chain != CHAIN_ID:
            raise ValueError(f"chain_id must be {CHAIN_ID}")
        expected_order = _tx_order_for_mode(self.architecture_mode)
        if self.tx_order == ():
            object.__setattr__(self, "tx_order", expected_order)
        elif type(self.tx_order) is not tuple or self.tx_order != expected_order:
            raise ValueError(
                f"tx_order for {self.architecture_mode!r} must be {expected_order!r}, "
                f"got {self.tx_order!r}"
            )

        tx_count = _strict_int(self.tx_count, "tx_count", low=3, high=3)
        if tx_count != 3:
            raise ValueError("tx_count must be 3")

        base_n = _strict_int(self.base_nonce, "base_nonce", low=0, high=MAX_BASE_NONCE)
        if (
            type(self.nonce_offsets) is not tuple
            or len(self.nonce_offsets) != 3
            or any(type(v) is not int for v in self.nonce_offsets)
            or self.nonce_offsets != SEQUENTIAL_3TX_NONCE_OFFSETS
        ):
            raise ValueError(f"nonce_offsets must be {SEQUENTIAL_3TX_NONCE_OFFSETS!r}")

        if self.tx1_nonce == -1 and self.tx2_nonce == -1 and self.tx3_nonce == -1:
            object.__setattr__(self, "tx1_nonce", base_n)
            object.__setattr__(self, "tx2_nonce", base_n + 1)
            object.__setattr__(self, "tx3_nonce", base_n + 2)
        else:
            n1 = _strict_int(self.tx1_nonce, "tx1_nonce", low=0, high=UINT64_MAX)
            n2 = _strict_int(self.tx2_nonce, "tx2_nonce", low=0, high=UINT64_MAX)
            n3 = _strict_int(self.tx3_nonce, "tx3_nonce", low=0, high=UINT64_MAX)
            if (n1, n2, n3) != (base_n, base_n + 1, base_n + 2):
                raise ValueError(
                    f"nonces ({n1}, {n2}, {n3}) violate strict sequential order "
                    f"({base_n}, {base_n + 1}, {base_n + 2})"
                )

        if _strict_bool(self.strict_sequential_nonces, "strict_sequential_nonces") is not True:
            raise ValueError("strict_sequential_nonces must be True")
        if _strict_bool(self.allow_partial_inclusion, "allow_partial_inclusion") is not False:
            raise ValueError("allow_partial_inclusion must be False")

        state_blk = _strict_int(self.state_block_number, "state_block_number", low=1)
        target_blk = _strict_int(self.target_block_number, "target_block_number", low=1)
        if target_blk != state_blk + 1:
            raise ValueError(
                f"target_block_number ({target_blk}) must equal state_block_number + 1 "
                f"({state_blk + 1})"
            )
        _strict_int(self.timestamp, "timestamp", low=1)
        _require_sha256(self.tx1_intent_sha256, "tx1_intent_sha256")
        _require_sha256(self.tx2_intent_sha256, "tx2_intent_sha256")
        _require_sha256(self.tx3_intent_sha256, "tx3_intent_sha256")

        if type(self.revertingTxHashes) is not tuple or len(self.revertingTxHashes) != 0:
            raise ValueError("revertingTxHashes must be empty () (non-splitting invariant)")
        if type(self.droppingTxHashes) is not tuple or len(self.droppingTxHashes) != 0:
            raise ValueError("droppingTxHashes must be empty () (non-splitting invariant)")
        if (
            type(self.canRevert) is not tuple
            or len(self.canRevert) != 3
            or any(flag is not False for flag in self.canRevert)
        ):
            raise ValueError("canRevert must be (False, False, False)")

        if type(self.bribe_policy) is not str or self.bribe_policy not in VALID_BRIBE_POLICIES:
            raise ValueError(
                f"bribe_policy must be one of {sorted(VALID_BRIBE_POLICIES)}, "
                f"got {self.bribe_policy!r}"
            )
        b1 = _strict_int(self.tx1_bribe_wei, "tx1_bribe_wei", low=0, high=UINT64_MAX)
        b2 = _strict_int(self.tx2_bribe_wei, "tx2_bribe_wei", low=0, high=UINT64_MAX)
        b3 = _strict_int(self.tx3_bribe_wei, "tx3_bribe_wei", low=0, high=UINT64_MAX)
        total = _strict_int(self.total_policy_bribe_wei, "total_policy_bribe_wei", low=0)
        if total != b1 + b2 + b3:
            raise ValueError(
                f"total_policy_bribe_wei ({total}) must equal tx1+tx2+tx3 ({b1 + b2 + b3})"
            )
        expected_share = (b3 * BPS_SCALE) // total if total > 0 else 0
        share = _strict_int(
            self.final_tx3_bribe_share_bps, "final_tx3_bribe_share_bps", low=0, high=BPS_SCALE
        )
        if share != expected_share:
            raise ValueError(f"final_tx3_bribe_share_bps ({share}) must equal {expected_share}")

        validated_builders = _validate_builder_targets(self.builder_targets)
        object.__setattr__(self, "builder_targets", validated_builders)

        if _strict_bool(self.shadow_only, "shadow_only") is not True:
            raise ValueError("shadow_only must be True")
        if _strict_bool(self.observation_only, "observation_only") is not True:
            raise ValueError("observation_only must be True")
        if _strict_bool(self.unsigned_only, "unsigned_only") is not True:
            raise ValueError("unsigned_only must be True")
        if _strict_bool(self.raw_signed_tx_present, "raw_signed_tx_present") is not False:
            raise ValueError("raw_signed_tx_present must be False")
        if _strict_bool(self.broadcast_attempted, "broadcast_attempted") is not False:
            raise ValueError("broadcast_attempted must be False")
        if _strict_int(self.rpc_cost_usd_micros, "rpc_cost_usd_micros", low=0, high=0) != 0:
            raise ValueError("rpc_cost_usd_micros must be 0")
        if _strict_bool(self.execution_eligible, "execution_eligible") is not False:
            raise ValueError("execution_eligible must be False")
        if _strict_bool(self.release_permitted, "release_permitted") is not False:
            raise ValueError("release_permitted must be False")
        if _strict_bool(self.promotion_evaluated, "promotion_evaluated") is not False:
            raise ValueError("promotion_evaluated must be False")
        if (
            _strict_bool(self.counts_toward_direct_5bps_gate, "counts_toward_direct_5bps_gate")
            is not False
        ):
            raise ValueError("counts_toward_direct_5bps_gate must be False")

        computed_sha = sha256_hex(canonical_json(self._body_dict()))
        if self.spec_sha256 == "":
            object.__setattr__(self, "spec_sha256", computed_sha)
        else:
            _require_sha256(self.spec_sha256, "spec_sha256")
            if self.spec_sha256 != computed_sha:
                raise ValueError("spec_sha256 does not match canonical spec body digest")

    @property
    def tx1_placeholder_hash(self) -> str:
        return derive_unsigned_tx_placeholder_hash(0, self.tx1_intent_sha256)

    @property
    def tx2_placeholder_hash(self) -> str:
        return derive_unsigned_tx_placeholder_hash(1, self.tx2_intent_sha256)

    @property
    def tx3_placeholder_hash(self) -> str:
        return derive_unsigned_tx_placeholder_hash(2, self.tx3_intent_sha256)

    @property
    def tx_placeholders(self) -> tuple[str, str, str]:
        return (
            f"unsigned_tx0:{self.tx1_intent_sha256}",
            f"unsigned_tx1:{self.tx2_intent_sha256}",
            f"unsigned_tx2:{self.tx3_intent_sha256}",
        )

    @property
    def tx_nonces(self) -> tuple[int, int, int]:
        return (self.tx1_nonce, self.tx2_nonce, self.tx3_nonce)

    @property
    def refund_recipient_alignment(self) -> dict[str, Any]:
        tx3_hash = self.tx3_placeholder_hash
        return {
            "refundIndex": FINAL_TX_REFUND_INDEX,
            "refundTxHashes": [tx3_hash],
            "titan_refund_index": FINAL_TX_REFUND_INDEX,
            "beaverbuild_refund_tx_hashes": [tx3_hash],
            "final_tx_index": FINAL_TX_REFUND_INDEX,
            "final_tx_bribe_share_bps": self.final_tx3_bribe_share_bps,
            "bribe_fully_concentrated_on_tx3": (
                self.tx1_bribe_wei == 0 and self.tx2_bribe_wei == 0 and self.tx3_bribe_wei > 0
            ),
            "alignment_status": _refund_alignment_status_3tx(
                self.tx1_bribe_wei,
                self.tx2_bribe_wei,
                self.tx3_bribe_wei,
            ),
        }

    @property
    def eth_call_bundle_preview(self) -> dict[str, Any]:
        return _build_eth_call_bundle_preview_3tx(
            state_block_number=self.state_block_number,
            target_block_number=self.target_block_number,
            timestamp=self.timestamp,
            tx_placeholders=self.tx_placeholders,
            tx_nonces=self.tx_nonces,
            tx3_placeholder_hash=self.tx3_placeholder_hash,
        )

    @property
    def mev_sim_bundle_preview(self) -> dict[str, Any]:
        return _build_mev_sim_bundle_preview_3tx(
            target_block_number=self.target_block_number,
            tx_placeholders=self.tx_placeholders,
            tx_nonces=self.tx_nonces,
            builder_targets=self.builder_targets,
        )

    @property
    def builder_previews(self) -> dict[str, dict[str, Any]]:
        return _build_per_builder_previews_3tx(
            state_block_number=self.state_block_number,
            target_block_number=self.target_block_number,
            timestamp=self.timestamp,
            tx_placeholders=self.tx_placeholders,
            tx_nonces=self.tx_nonces,
            tx3_placeholder_hash=self.tx3_placeholder_hash,
            builder_targets=self.builder_targets,
        )

    def _body_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "chain_id": self.chain_id,
            "architecture_mode": self.architecture_mode,
            "tx_count": self.tx_count,
            "tx_order": list(self.tx_order),
            "base_nonce": self.base_nonce,
            "nonce_offsets": list(self.nonce_offsets),
            "tx1_nonce": self.tx1_nonce,
            "tx2_nonce": self.tx2_nonce,
            "tx3_nonce": self.tx3_nonce,
            "tx_nonces": list(self.tx_nonces),
            "strict_sequential_nonces": True,
            "allow_partial_inclusion": False,
            "state_block_number": self.state_block_number,
            "target_block_number": self.target_block_number,
            "timestamp": self.timestamp,
            "tx1_intent_sha256": self.tx1_intent_sha256,
            "tx2_intent_sha256": self.tx2_intent_sha256,
            "tx3_intent_sha256": self.tx3_intent_sha256,
            "tx1_placeholder_hash": self.tx1_placeholder_hash,
            "tx2_placeholder_hash": self.tx2_placeholder_hash,
            "tx3_placeholder_hash": self.tx3_placeholder_hash,
            "revertingTxHashes": [],
            "droppingTxHashes": [],
            "canRevert": [False, False, False],
            "bribe_policy": self.bribe_policy,
            "tx1_bribe_wei": self.tx1_bribe_wei,
            "tx2_bribe_wei": self.tx2_bribe_wei,
            "tx3_bribe_wei": self.tx3_bribe_wei,
            "total_policy_bribe_wei": self.total_policy_bribe_wei,
            "final_tx3_bribe_share_bps": self.final_tx3_bribe_share_bps,
            "refund_recipient_alignment": self.refund_recipient_alignment,
            "builder_targets": list(self.builder_targets),
            "eth_call_bundle_preview": self.eth_call_bundle_preview,
            "mev_sim_bundle_preview": self.mev_sim_bundle_preview,
            "builder_previews": self.builder_previews,
            **_locked_non_authority_fields(),
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._body_dict(), "spec_sha256": self.spec_sha256}


def build_unsigned_sequential_3tx_pbs_bundle_spec(
    *,
    architecture_mode: str,
    state_block_number: int,
    timestamp: int,
    base_nonce: int,
    tx1_intent_sha256: str,
    tx2_intent_sha256: str,
    tx3_intent_sha256: str,
    bribe_policy: str,
    tx1_bribe_wei: int,
    tx2_bribe_wei: int,
    tx3_bribe_wei: int,
    target_block_number: int | None = None,
    builder_targets: Sequence[str] = CANONICAL_3TX_PBS_BUILDERS,
    chain_id: int = CHAIN_ID,
) -> UnsignedSequential3TxPbsBundleSpec:
    """Construct and self-verify an unsigned non-splitting 3-tx sequential PBS bundle spec."""
    state_blk = _strict_int(state_block_number, "state_block_number", low=1)
    target_blk = (
        state_blk + 1
        if target_block_number is None
        else _strict_int(target_block_number, "target_block_number", low=1)
    )
    ts = _strict_int(timestamp, "timestamp", low=1)
    base_n = _strict_int(base_nonce, "base_nonce", low=0, high=MAX_BASE_NONCE)
    sha1 = _require_sha256(tx1_intent_sha256, "tx1_intent_sha256")
    sha2 = _require_sha256(tx2_intent_sha256, "tx2_intent_sha256")
    sha3 = _require_sha256(tx3_intent_sha256, "tx3_intent_sha256")
    b1 = _strict_int(tx1_bribe_wei, "tx1_bribe_wei", low=0, high=UINT64_MAX)
    b2 = _strict_int(tx2_bribe_wei, "tx2_bribe_wei", low=0, high=UINT64_MAX)
    b3 = _strict_int(tx3_bribe_wei, "tx3_bribe_wei", low=0, high=UINT64_MAX)
    total = b1 + b2 + b3
    final_share_bps = (b3 * BPS_SCALE) // total if total > 0 else 0
    targets_tuple = _validate_builder_targets(builder_targets)

    spec = UnsignedSequential3TxPbsBundleSpec(
        architecture_mode=architecture_mode,
        state_block_number=state_blk,
        target_block_number=target_blk,
        timestamp=ts,
        base_nonce=base_n,
        tx1_intent_sha256=sha1,
        tx2_intent_sha256=sha2,
        tx3_intent_sha256=sha3,
        bribe_policy=bribe_policy,
        tx1_bribe_wei=b1,
        tx2_bribe_wei=b2,
        tx3_bribe_wei=b3,
        total_policy_bribe_wei=total,
        final_tx3_bribe_share_bps=final_share_bps,
        builder_targets=targets_tuple,
        chain_id=chain_id,
    )
    if not verify_unsigned_sequential_3tx_pbs_bundle_spec(spec.to_dict()):
        raise RuntimeError("internal self-verification failed for unsigned sequential 3-tx spec")
    return spec


def _verify_mev_body_and_privacy(
    preview: Mapping[str, Any],
    *,
    expected_placeholders: list[str],
    expected_builders: list[str],
    expected_target_hex: str,
) -> bool:
    inclusion = preview["inclusion"]
    if (
        not isinstance(inclusion, Mapping)
        or set(inclusion.keys()) != _MEV_SIM_INCLUSION_KEYS
        or inclusion["block"] != expected_target_hex
        or inclusion["maxBlock"] != expected_target_hex
    ):
        return False
    body = preview["body"]
    if type(body) is not list or len(body) != 3:
        return False
    for idx, expected_ph in enumerate(expected_placeholders):
        entry = body[idx]
        if (
            not isinstance(entry, Mapping)
            or set(entry.keys()) != _MEV_SIM_BODY_ITEM_KEYS
            or entry["tx_placeholder"] != expected_ph
            or entry["canRevert"] is not False
        ):
            return False
    privacy = preview["privacy"]
    return (
        isinstance(privacy, Mapping)
        and set(privacy.keys()) == _MEV_SIM_PRIVACY_KEYS
        and type(privacy["hints"]) is list
        and len(privacy["hints"]) == 0
        and type(privacy["builders"]) is list
        and privacy["builders"] == expected_builders
    )


def verify_unsigned_sequential_3tx_pbs_bundle_spec(spec_dict: object) -> bool:
    """Fail-closed verifier for ``oasis.pbs-unsigned-sequential-3tx-spec.v1`` dicts."""
    if not isinstance(spec_dict, Mapping) or _contains_float(spec_dict):
        return False
    if _has_unlocked_nested_authority(spec_dict):
        return False
    if set(spec_dict.keys()) != _SPEC_KEYS:
        return False

    digest = spec_dict["spec_sha256"]
    if not _is_sha256(digest):
        return False
    body = {k: v for k, v in spec_dict.items() if k != "spec_sha256"}
    if sha256_hex(canonical_json(body)) != digest:
        return False

    arch = spec_dict["architecture_mode"]
    if (
        spec_dict["schema"] != UNSIGNED_SEQUENTIAL_3TX_PBS_SPEC_SCHEMA
        or type(spec_dict["chain_id"]) is not int
        or spec_dict["chain_id"] != CHAIN_ID
        or type(arch) is not str
        or arch not in VALID_ARCHITECTURE_MODES
        or type(spec_dict["tx_count"]) is not int
        or spec_dict["tx_count"] != 3
    ):
        return False

    expected_order = list(_tx_order_for_mode(arch))
    tx_order = spec_dict["tx_order"]
    nonce_offsets = spec_dict["nonce_offsets"]
    base_n = spec_dict["base_nonce"]
    n1 = spec_dict["tx1_nonce"]
    n2 = spec_dict["tx2_nonce"]
    n3 = spec_dict["tx3_nonce"]
    tx_nonces = spec_dict["tx_nonces"]
    if (
        type(tx_order) is not list
        or tx_order != expected_order
        or type(nonce_offsets) is not list
        or len(nonce_offsets) != 3
        or any(type(v) is not int for v in nonce_offsets)
        or nonce_offsets != list(SEQUENTIAL_3TX_NONCE_OFFSETS)
        or not _is_nonneg_int(base_n)
        or base_n > MAX_BASE_NONCE
        or type(n1) is not int
        or type(n2) is not int
        or type(n3) is not int
        or (n1, n2, n3) != (base_n, base_n + 1, base_n + 2)
        or type(tx_nonces) is not list
        or len(tx_nonces) != 3
        or any(type(v) is not int for v in tx_nonces)
        or tx_nonces != [n1, n2, n3]
        or spec_dict["strict_sequential_nonces"] is not True
        or spec_dict["allow_partial_inclusion"] is not False
    ):
        return False

    state_blk = spec_dict["state_block_number"]
    target_blk = spec_dict["target_block_number"]
    ts = spec_dict["timestamp"]
    if (
        not _is_pos_int(state_blk)
        or not _is_pos_int(target_blk)
        or target_blk != state_blk + 1
        or not _is_pos_int(ts)
    ):
        return False

    sha1 = spec_dict["tx1_intent_sha256"]
    sha2 = spec_dict["tx2_intent_sha256"]
    sha3 = spec_dict["tx3_intent_sha256"]
    if not (_is_sha256(sha1) and _is_sha256(sha2) and _is_sha256(sha3)):
        return False
    exp_h1 = derive_unsigned_tx_placeholder_hash(0, sha1)
    exp_h2 = derive_unsigned_tx_placeholder_hash(1, sha2)
    exp_h3 = derive_unsigned_tx_placeholder_hash(2, sha3)
    if (
        spec_dict["tx1_placeholder_hash"] != exp_h1
        or spec_dict["tx2_placeholder_hash"] != exp_h2
        or spec_dict["tx3_placeholder_hash"] != exp_h3
    ):
        return False

    rev = spec_dict["revertingTxHashes"]
    drop = spec_dict["droppingTxHashes"]
    can_rev = spec_dict["canRevert"]
    if (
        type(rev) is not list
        or len(rev) != 0
        or type(drop) is not list
        or len(drop) != 0
        or type(can_rev) is not list
        or len(can_rev) != 3
        or any(flag is not False for flag in can_rev)
    ):
        return False

    for k, expected in _locked_non_authority_fields().items():
        if type(spec_dict[k]) is not type(expected) or spec_dict[k] != expected:
            return False

    bribe_policy = spec_dict["bribe_policy"]
    b1 = spec_dict["tx1_bribe_wei"]
    b2 = spec_dict["tx2_bribe_wei"]
    b3 = spec_dict["tx3_bribe_wei"]
    total = spec_dict["total_policy_bribe_wei"]
    share = spec_dict["final_tx3_bribe_share_bps"]
    if (
        type(bribe_policy) is not str
        or bribe_policy not in VALID_BRIBE_POLICIES
        or not _is_nonneg_int(b1)
        or b1 > UINT64_MAX
        or not _is_nonneg_int(b2)
        or b2 > UINT64_MAX
        or not _is_nonneg_int(b3)
        or b3 > UINT64_MAX
        or not _is_nonneg_int(total)
        or total != b1 + b2 + b3
        or not _is_nonneg_int(share)
    ):
        return False
    exp_share = (b3 * BPS_SCALE) // total if total > 0 else 0
    if share != exp_share:
        return False

    # Refund alignment invariants.
    refund = spec_dict["refund_recipient_alignment"]
    if not isinstance(refund, Mapping) or set(refund.keys()) != _REFUND_ALIGNMENT_KEYS:
        return False
    exp_conc = b1 == 0 and b2 == 0 and b3 > 0
    if (
        type(refund["refundIndex"]) is not int
        or refund["refundIndex"] != FINAL_TX_REFUND_INDEX
        or type(refund["titan_refund_index"]) is not int
        or refund["titan_refund_index"] != FINAL_TX_REFUND_INDEX
        or type(refund["final_tx_index"]) is not int
        or refund["final_tx_index"] != FINAL_TX_REFUND_INDEX
        or type(refund["refundTxHashes"]) is not list
        or refund["refundTxHashes"] != [exp_h3]
        or type(refund["beaverbuild_refund_tx_hashes"]) is not list
        or refund["beaverbuild_refund_tx_hashes"] != [exp_h3]
        or type(refund["final_tx_bribe_share_bps"]) is not int
        or refund["final_tx_bribe_share_bps"] != exp_share
        or refund["bribe_fully_concentrated_on_tx3"] is not exp_conc
        or refund["alignment_status"] != _refund_alignment_status_3tx(b1, b2, b3)
    ):
        return False

    builders = spec_dict["builder_targets"]
    if type(builders) is not list or len(builders) == 0:
        return False
    if any(type(b) is not str or b not in CANONICAL_3TX_PBS_BUILDER_SET for b in builders):
        return False
    if len(set(builders)) != len(builders):
        return False

    expected_placeholders = [
        f"unsigned_tx0:{sha1}",
        f"unsigned_tx1:{sha2}",
        f"unsigned_tx2:{sha3}",
    ]
    target_hex = hex(target_blk)
    state_hex = hex(state_blk)

    # Verify eth_call_bundle_preview.
    eth_prev = spec_dict["eth_call_bundle_preview"]
    if not isinstance(eth_prev, Mapping) or set(eth_prev.keys()) != _ETH_CALL_PREVIEW_KEYS:
        return False
    if (
        eth_prev["method"] != "eth_callBundle"
        or eth_prev["method"] not in ALLOWED_SIMULATION_METHODS
        or eth_prev["method"] in FORBIDDEN_SUBMISSION_METHODS
        or type(eth_prev["tx_placeholders"]) is not list
        or eth_prev["tx_placeholders"] != expected_placeholders
        or type(eth_prev["tx_nonces"]) is not list
        or any(type(v) is not int for v in eth_prev["tx_nonces"])
        or eth_prev["tx_nonces"] != [n1, n2, n3]
        or eth_prev["blockNumber"] != target_hex
        or eth_prev["stateBlockNumber"] != state_hex
        or type(eth_prev["timestamp"]) is not int
        or eth_prev["timestamp"] != ts
        or type(eth_prev["revertingTxHashes"]) is not list
        or len(eth_prev["revertingTxHashes"]) != 0
        or type(eth_prev["droppingTxHashes"]) is not list
        or len(eth_prev["droppingTxHashes"]) != 0
        or type(eth_prev["canRevert"]) is not list
        or len(eth_prev["canRevert"]) != 3
        or any(flag is not False for flag in eth_prev["canRevert"])
        or type(eth_prev["refundIndex"]) is not int
        or eth_prev["refundIndex"] != FINAL_TX_REFUND_INDEX
        or type(eth_prev["refundTxHashes"]) is not list
        or eth_prev["refundTxHashes"] != [exp_h3]
    ):
        return False

    # Verify mev_sim_bundle_preview.
    mev_prev = spec_dict["mev_sim_bundle_preview"]
    if not isinstance(mev_prev, Mapping) or set(mev_prev.keys()) != _MEV_SIM_PREVIEW_KEYS:
        return False
    if (
        mev_prev["method"] != "mev_simBundle"
        or mev_prev["method"] not in ALLOWED_SIMULATION_METHODS
        or mev_prev["method"] in FORBIDDEN_SUBMISSION_METHODS
        or mev_prev["version"] != "v0.1"
        or type(mev_prev["tx_nonces"]) is not list
        or any(type(v) is not int for v in mev_prev["tx_nonces"])
        or mev_prev["tx_nonces"] != [n1, n2, n3]
        or type(mev_prev["revertingTxHashes"]) is not list
        or len(mev_prev["revertingTxHashes"]) != 0
        or type(mev_prev["droppingTxHashes"]) is not list
        or len(mev_prev["droppingTxHashes"]) != 0
        or type(mev_prev["canRevert"]) is not list
        or len(mev_prev["canRevert"]) != 3
        or any(flag is not False for flag in mev_prev["canRevert"])
    ):
        return False
    if not _verify_mev_body_and_privacy(
        mev_prev,
        expected_placeholders=expected_placeholders,
        expected_builders=builders,
        expected_target_hex=target_hex,
    ):
        return False

    # Verify every per-builder preview against DEFAULT_PBS_BUILDERS_BY_NAME.
    builder_previews = spec_dict["builder_previews"]
    if not isinstance(builder_previews, Mapping) or set(builder_previews.keys()) != set(builders):
        return False
    for builder in builders:
        bp = builder_previews[builder]
        endpoint = DEFAULT_PBS_BUILDERS_BY_NAME[builder]
        if not isinstance(bp, Mapping):
            return False
        if (
            bp.get("builder") != builder
            or bp.get("rpc_url") != endpoint.rpc_url
            or bp.get("protocol") != endpoint.protocol
            or bp.get("method") != endpoint.protocol
            or bp.get("method") not in ALLOWED_SIMULATION_METHODS
            or bp.get("method") in FORBIDDEN_SUBMISSION_METHODS
            or type(bp.get("tx_nonces")) is not list
            or any(type(v) is not int for v in bp["tx_nonces"])
            or bp["tx_nonces"] != [n1, n2, n3]
            or type(bp.get("revertingTxHashes")) is not list
            or len(bp["revertingTxHashes"]) != 0
            or type(bp.get("droppingTxHashes")) is not list
            or len(bp["droppingTxHashes"]) != 0
            or type(bp.get("canRevert")) is not list
            or len(bp["canRevert"]) != 3
            or any(flag is not False for flag in bp["canRevert"])
            or bp.get("allow_partial_inclusion") is not False
            or bp.get("unsigned_only") is not True
            or bp.get("broadcast_attempted") is not False
        ):
            return False
        if builder == "titan":
            if (
                set(bp.keys()) != _TITAN_PREVIEW_KEYS
                or type(bp["tx_placeholders"]) is not list
                or bp["tx_placeholders"] != expected_placeholders
                or bp["blockNumber"] != target_hex
                or bp["stateBlockNumber"] != state_hex
                or type(bp["timestamp"]) is not int
                or bp["timestamp"] != ts
                or type(bp["refundIndex"]) is not int
                or bp["refundIndex"] != FINAL_TX_REFUND_INDEX
            ):
                return False
        elif builder == "beaverbuild":
            if (
                set(bp.keys()) != _BEAVER_PREVIEW_KEYS
                or type(bp["tx_placeholders"]) is not list
                or bp["tx_placeholders"] != expected_placeholders
                or bp["blockNumber"] != target_hex
                or bp["stateBlockNumber"] != state_hex
                or type(bp["timestamp"]) is not int
                or bp["timestamp"] != ts
                or type(bp["refundTxHashes"]) is not list
                or bp["refundTxHashes"] != [exp_h3]
            ):
                return False
        else:
            if (
                set(bp.keys()) != _MEV_BUILDER_PREVIEW_KEYS
                or bp["version"] != "v0.1"
                or not _verify_mev_body_and_privacy(
                    bp,
                    expected_placeholders=expected_placeholders,
                    expected_builders=builders,
                    expected_target_hex=target_hex,
                )
            ):
                return False

    return True


# ---------------------------------------------------------------------------
# Subsystem 3: 5-Pool Disjointness Ledger & Anti-Self-Bid Audit
# ---------------------------------------------------------------------------


def build_5pool_disjointness_ledger(
    *,
    architecture_mode: str,
    tx1_pool_keys: Sequence[str],
    tx2_pool_keys: Sequence[str],
    tx3_pool_keys: Sequence[str],
    tx1_pool_ids: Sequence[str],
    tx2_pool_ids: Sequence[str],
    tx3_pool_ids: Sequence[str],
    sequential_depletion_accounted: bool,
    block_number: int,
    block_hash: str,
    exchange_rate_wad: int,
    base_fee_wei: int,
    bribe_share_bps: int,
    tx1_reth_burned_wei: int,
    tx1_eth_in_wei: int,
    tx1_gas_used: int,
    tx2_reth_burned_wei: int,
    tx2_eth_in_wei: int,
    tx2_gas_used: int,
    tx3_reth_burned_wei: int,
    tx3_eth_in_wei: int,
    tx3_gas_used: int,
) -> dict[str, Any]:
    """Construct and verify the 5-pool disjointness ledger & ``AntiSelfBidLedger`` audit."""
    expected_keys = _expected_pool_keys_for_mode(architecture_mode)
    expected_order = _tx_order_for_mode(architecture_mode)
    seq_depletion = _strict_bool(sequential_depletion_accounted, "sequential_depletion_accounted")

    blk = _strict_int(block_number, "block_number", low=1)
    blk_hash = _require_hash32(block_hash, "block_hash")
    rate = _strict_int(exchange_rate_wad, "exchange_rate_wad", low=1)
    base_fee = _strict_int(base_fee_wei, "base_fee_wei", low=0)
    bps = _strict_int(bribe_share_bps, "bribe_share_bps", low=0, high=BPS_SCALE)

    raw_keys = (tuple(tx1_pool_keys), tuple(tx2_pool_keys), tuple(tx3_pool_keys))
    if raw_keys != expected_keys:
        raise ValueError(
            f"pool_keys for {architecture_mode!r} must be {expected_keys!r}, got {raw_keys!r}"
        )

    raw_ids = (
        tuple(_require_pool_id(p, f"tx1_pool_ids[{i}]") for i, p in enumerate(tx1_pool_ids)),
        tuple(_require_pool_id(p, f"tx2_pool_ids[{i}]") for i, p in enumerate(tx2_pool_ids)),
        tuple(_require_pool_id(p, f"tx3_pool_ids[{i}]") for i, p in enumerate(tx3_pool_ids)),
    )
    for idx in range(3):
        if len(raw_ids[idx]) != len(raw_keys[idx]):
            raise ValueError(f"tx{idx + 1}_pool_ids length must match pool_keys length")
        if len(set(raw_ids[idx])) != len(raw_ids[idx]):
            raise ValueError(f"duplicate pool_id within tx{idx + 1}")

    all_key_slots = [k for leg_k in raw_keys for k in leg_k]
    all_id_slots = [pid for leg_ids in raw_ids for pid in leg_ids]
    unique_keys = sorted(set(all_key_slots))
    unique_ids = sorted(set(all_id_slots))

    key_counts: dict[str, int] = {}
    for k in all_key_slots:
        key_counts[k] = key_counts.get(k, 0) + 1
    shared_pools = sorted(k for k, count in key_counts.items() if count > 1)
    pool_overlap_count = len(all_key_slots) - len(unique_keys)
    id_overlap_count = len(all_id_slots) - len(unique_ids)

    if architecture_mode == MODE_TRI_DEEP_FLUID_DISJOINT_3TX:
        if (
            len(unique_keys) != TOTAL_POOL_SLOTS_3TX
            or len(unique_ids) != TOTAL_POOL_SLOTS_3TX
            or pool_overlap_count != 0
            or id_overlap_count != 0
            or shared_pools
        ):
            raise ValueError(
                "tri_deep_fluid_disjoint_3tx violates 5-pool disjointness invariant: "
                f"unique_keys={len(unique_keys)}, unique_ids={len(unique_ids)}"
            )
        requires_depletion = False
        all_disjoint = True
        effective_depletion_accounted = True
    else:
        if not seq_depletion:
            raise ValueError(
                "tri_deep_shared_ekubo_3tx requires sequential_depletion_accounted=True; "
                "naive independent quoting on shared ekubo_eth_wsteth is rejected"
            )
        if (
            len(unique_keys) != 4
            or len(unique_ids) != 4
            or pool_overlap_count != 1
            or id_overlap_count != 1
            or shared_pools != [POOL_KEY_EKUBO_ETH_WSTETH]
            or raw_ids[1][0] != raw_ids[2][0]
        ):
            raise ValueError(
                "tri_deep_shared_ekubo_3tx must have exactly 1 shared pool (ekubo_eth_wsteth) "
                "with identical on-chain pool ID across tx2 and tx3"
            )
        requires_depletion = True
        all_disjoint = False
        effective_depletion_accounted = True

    # Run AntiSelfBidLedger audit across all 3 legs in the same block.
    ledger = AntiSelfBidLedger(min_replacement_gain_wei=1)
    leg_specs: tuple[tuple[str, str, str, int, int, int], ...] = (
        (
            "direct_single",
            "fast",
            EKUBO_ETH_RETH_VENUE,
            tx1_reth_burned_wei,
            tx1_eth_in_wei,
            tx1_gas_used,
        ),
        (
            "wsteth_two_hop",
            "slow",
            UNIV4_WSTETH_RETH_PRIMARY_VENUE,
            tx2_reth_burned_wei,
            tx2_eth_in_wei,
            tx2_gas_used,
        ),
        (
            "wsteth_two_hop",
            "slow",
            POOL_KEY_CURVE_WSTETH_RETH_CRYPTO,
            tx3_reth_burned_wei,
            tx3_eth_in_wei,
            tx3_gas_used,
        ),
    )

    tx_assignments: list[dict[str, Any]] = []
    collisions_admitted = 0
    for idx in range(3):
        route_family, path_tier, venue, burn_wei, eth_in, gas_used = leg_specs[idx]
        cand = RethBurnRouteCandidate(
            route_id=f"tri_3tx_leg{idx + 1}_{expected_order[idx]}",
            route_family=route_family,  # type: ignore[arg-type]
            path_tier=path_tier,  # type: ignore[arg-type]
            venue=venue,
            pool_ids=raw_keys[idx],
            reth_burn_wei=_strict_int(burn_wei, f"tx{idx + 1}_reth_burned_wei", low=1),
            eth_in_wei=_strict_int(eth_in, f"tx{idx + 1}_eth_in_wei", low=1),
            gas_used=_strict_int(gas_used, f"tx{idx + 1}_gas_used", low=1),
        )
        decision = arbitrate_reth_burn_routes(
            block_number=blk,
            block_hash=blk_hash,
            collateral_epoch_id=f"block-{blk}-tri-3tx-leg{idx + 1}",
            reth_burn_wei=burn_wei,
            exchange_rate_wad=rate,
            base_fee_wei=base_fee,
            candidates=(cand,),
            min_net_profit_wei=1,
            max_bribe_share_bps=bps,
        )
        if not decision.has_eligible_route:
            raise ValueError(
                f"tx{idx + 1} ({expected_order[idx]}) is not individually profitable before bribe "
                f"(net_before_bribe must be >= 1 wei for 3-tx admission audit)"
            )
        adm = ledger.try_admit(decision, mark_submitted=False)
        if adm.admitted and adm.conflicting_pool_ids:
            collisions_admitted += 1
        tx_assignments.append(
            {
                "tx_index": idx,
                "tx_label": SEQUENTIAL_3TX_LABELS[idx],
                "leg_key": expected_order[idx],
                "pool_keys": list(raw_keys[idx]),
                "pool_ids": list(raw_ids[idx]),
                "anti_self_bid_admitted": adm.admitted,
                "anti_self_bid_action": adm.action,
                "anti_self_bid_reason": adm.reason,
                "conflicting_pool_keys": list(adm.conflicting_pool_ids),
            }
        )

    # Verify AntiSelfBidLedger behavior matches the architecture mode.
    if architecture_mode == MODE_TRI_DEEP_FLUID_DISJOINT_3TX:
        if any(
            not item["anti_self_bid_admitted"]
            or item["anti_self_bid_action"] != "admitted"
            or item["conflicting_pool_keys"]
            for item in tx_assignments
        ):
            raise RuntimeError(
                "AntiSelfBidLedger rejected a leg in 5-pool disjoint fluid 3-tx mode"
            )
    else:
        if (
            not tx_assignments[0]["anti_self_bid_admitted"]
            or not tx_assignments[1]["anti_self_bid_admitted"]
            or tx_assignments[2]["anti_self_bid_admitted"] is not False
            or tx_assignments[2]["anti_self_bid_action"] != "rejected"
            or tx_assignments[2]["anti_self_bid_reason"] != "shared_pool_contention"
            or tx_assignments[2]["conflicting_pool_keys"] != [POOL_KEY_EKUBO_ETH_WSTETH]
        ):
            raise RuntimeError(
                "AntiSelfBidLedger failed to flag shared_pool_contention on ekubo_eth_wsteth"
            )

    result: dict[str, Any] = {
        "architecture_mode": architecture_mode,
        "total_pool_slots": TOTAL_POOL_SLOTS_3TX,
        "unique_pool_count": len(unique_keys),
        "pool_overlap_count": pool_overlap_count,
        "all_legs_pool_disjoint": all_disjoint,
        "shared_pools": shared_pools,
        "requires_shared_pool_sequential_depletion": requires_depletion,
        "sequential_depletion_accounted": effective_depletion_accounted,
        "self_bid_collisions_admitted": collisions_admitted,
        "anti_self_bid_ledger_verified": True,
        "tx_pool_assignments": tx_assignments,
        "unique_pool_keys": unique_keys,
        "unique_pool_ids": unique_ids,
    }
    if not verify_5pool_disjointness_ledger(result):
        raise RuntimeError("internal self-verification failed for 5-pool disjointness ledger")
    return result


def verify_5pool_disjointness_ledger(ledger: object) -> bool:
    """Fail-closed verifier for the 3-tx 5-pool disjointness & shared-pool accounting ledger."""
    if not isinstance(ledger, Mapping) or _contains_float(ledger):
        return False
    if set(ledger.keys()) != _LEDGER_KEYS:
        return False

    mode = ledger["architecture_mode"]
    if type(mode) is not str or mode not in VALID_ARCHITECTURE_MODES:
        return False

    expected_keys = _expected_pool_keys_for_mode(mode)
    expected_order = _tx_order_for_mode(mode)

    if (
        type(ledger["total_pool_slots"]) is not int
        or ledger["total_pool_slots"] != TOTAL_POOL_SLOTS_3TX
        or type(ledger["self_bid_collisions_admitted"]) is not int
        or ledger["self_bid_collisions_admitted"] != 0
        or ledger["anti_self_bid_ledger_verified"] is not True
        or ledger["sequential_depletion_accounted"] is not True
    ):
        return False

    assignments = ledger["tx_pool_assignments"]
    if type(assignments) is not list or len(assignments) != 3:
        return False

    all_key_slots: list[str] = []
    all_id_slots: list[str] = []
    leg_ids: list[list[str]] = []
    for idx, entry in enumerate(assignments):
        if not isinstance(entry, Mapping) or set(entry.keys()) != _TX_POOL_ASSIGNMENT_KEYS:
            return False
        if (
            type(entry["tx_index"]) is not int
            or entry["tx_index"] != idx
            or entry["tx_label"] != SEQUENTIAL_3TX_LABELS[idx]
            or entry["leg_key"] != expected_order[idx]
            or type(entry["pool_keys"]) is not list
            or entry["pool_keys"] != list(expected_keys[idx])
            or type(entry["pool_ids"]) is not list
            or len(entry["pool_ids"]) != len(expected_keys[idx])
            or any(not _is_pool_id(pid) for pid in entry["pool_ids"])
            or len(set(entry["pool_ids"])) != len(entry["pool_ids"])
            or type(entry["anti_self_bid_admitted"]) is not bool
            or type(entry["anti_self_bid_action"]) is not str
            or type(entry["conflicting_pool_keys"]) is not list
        ):
            return False
        all_key_slots.extend(entry["pool_keys"])
        all_id_slots.extend(entry["pool_ids"])
        leg_ids.append(list(entry["pool_ids"]))

    unique_keys = sorted(set(all_key_slots))
    unique_ids = sorted(set(all_id_slots))
    if (
        type(ledger["unique_pool_keys"]) is not list
        or ledger["unique_pool_keys"] != unique_keys
        or type(ledger["unique_pool_ids"]) is not list
        or ledger["unique_pool_ids"] != unique_ids
    ):
        return False

    if mode == MODE_TRI_DEEP_FLUID_DISJOINT_3TX:
        if (
            type(ledger["unique_pool_count"]) is not int
            or ledger["unique_pool_count"] != 5
            or len(unique_keys) != 5
            or len(unique_ids) != 5
            or type(ledger["pool_overlap_count"]) is not int
            or ledger["pool_overlap_count"] != 0
            or ledger["all_legs_pool_disjoint"] is not True
            or type(ledger["shared_pools"]) is not list
            or ledger["shared_pools"] != []
            or ledger["requires_shared_pool_sequential_depletion"] is not False
        ):
            return False
        for entry in assignments:
            if (
                entry["anti_self_bid_admitted"] is not True
                or entry["anti_self_bid_action"] != "admitted"
                or entry["conflicting_pool_keys"] != []
            ):
                return False
    else:
        if (
            type(ledger["unique_pool_count"]) is not int
            or ledger["unique_pool_count"] != 4
            or len(unique_keys) != 4
            or len(unique_ids) != 4
            or type(ledger["pool_overlap_count"]) is not int
            or ledger["pool_overlap_count"] != 1
            or ledger["all_legs_pool_disjoint"] is not False
            or type(ledger["shared_pools"]) is not list
            or ledger["shared_pools"] != [POOL_KEY_EKUBO_ETH_WSTETH]
            or ledger["requires_shared_pool_sequential_depletion"] is not True
            or leg_ids[1][0] != leg_ids[2][0]
        ):
            return False
        if (
            assignments[0]["anti_self_bid_admitted"] is not True
            or assignments[0]["anti_self_bid_action"] != "admitted"
            or assignments[0]["conflicting_pool_keys"] != []
            or assignments[1]["anti_self_bid_admitted"] is not True
            or assignments[1]["anti_self_bid_action"] != "admitted"
            or assignments[1]["conflicting_pool_keys"] != []
            or assignments[2]["anti_self_bid_admitted"] is not False
            or assignments[2]["anti_self_bid_action"] != "rejected"
            or assignments[2]["anti_self_bid_reason"] != "shared_pool_contention"
            or assignments[2]["conflicting_pool_keys"] != [POOL_KEY_EKUBO_ETH_WSTETH]
        ):
            return False

    return True


# ---------------------------------------------------------------------------
# Subsystem 4: Conservative Pure-Integer Fluid First-Hop Cost Oracle
# ---------------------------------------------------------------------------


def quote_fluid_first_hop_conservative_eth_in_wei(
    fluid_probe: Mapping[str, Any],
    *,
    wsteth_needed_wei: int,
    verify_probe: bool = True,
) -> dict[str, Any]:
    """Compute conservative pure-integer upper-bound ETH cost for ``wsteth_needed_wei`` on Fluid.

    Uses verified quotable ``(fluid_wsteth_out_wei, size_eth_wei)`` ladder knots from
    ``oasis.reth-fluid-wsteth-probe.v1`` with ceiling-rounded piecewise-linear interpolation
    (secant upper bound on convex ETH cost, never extrapolating beyond the highest verified
    knot or available wstETH pool capacity).
    """
    if not isinstance(fluid_probe, Mapping):
        raise TypeError("fluid_probe must be a mapping")
    if verify_probe and not verify_reth_fluid_wsteth_probe_report(fluid_probe):
        raise ValueError("fluid_probe failed fail-closed verification")
    needed = _strict_int(wsteth_needed_wei, "wsteth_needed_wei", low=1)

    pool_sec = fluid_probe["fluid_pool"]
    total_avail_wsteth = int(str(pool_sec["total_available_wsteth_wei"]), 10)
    if needed > total_avail_wsteth:
        raise ValueError(
            f"wsteth_needed_wei ({needed}) exceeds Fluid total_available_wsteth_wei "
            f"({total_avail_wsteth})"
        )

    knots: list[tuple[int, int]] = [(0, 0)]
    for row in fluid_probe["ladder_quotes"]:
        if row.get("quotable") is True and row.get("fluid_wsteth_out_wei") is not None:
            eth_in = int(str(row["size_eth_wei"]), 10)
            ws_out = int(str(row["fluid_wsteth_out_wei"]), 10)
            if eth_in <= 0 or ws_out <= 0:
                raise ValueError("quotable Fluid ladder knot must have positive eth_in and ws_out")
            knots.append((ws_out, eth_in))

    if len(knots) < 2:
        raise ValueError("fluid_probe contains zero quotable Fluid DEX ladder knots")

    # Sort by eth_in and verify strict monotonicity in both ETH input and wstETH output.
    knots.sort(key=lambda pair: pair[1])
    for idx in range(1, len(knots)):
        prev_w, prev_e = knots[idx - 1]
        cur_w, cur_e = knots[idx]
        if cur_w <= prev_w or cur_e <= prev_e:
            raise ValueError("fluid_probe quotable ladder knots are not strictly monotonic")

    max_quotable_w = knots[-1][0]
    if needed > max_quotable_w:
        raise ValueError(
            f"wsteth_needed_wei ({needed}) exceeds highest verified Fluid ladder knot "
            f"({max_quotable_w}); extrapolation is forbidden"
        )

    # Locate exact bracketing interval [lo, hi] with lo_w <= needed <= hi_w.
    lo_w, lo_e = knots[0]
    hi_w, hi_e = knots[-1]
    for idx in range(1, len(knots)):
        cand_w, cand_e = knots[idx]
        if needed <= cand_w:
            lo_w, lo_e = knots[idx - 1]
            hi_w, hi_e = cand_w, cand_e
            break

    if needed == hi_w:
        conservative_eth_in = hi_e
    elif needed == lo_w:
        conservative_eth_in = lo_e
    else:
        dw = hi_w - lo_w
        de = hi_e - lo_e
        conservative_eth_in = lo_e + _ceil_div((needed - lo_w) * de, dw)

    return {
        "pool_key": str(pool_sec["pool_key"]),
        "pool_address": str(pool_sec["address"]),
        "interpolation_mode": FLUID_INTERPOLATION_MODE,
        "extrapolation_permitted": False,
        "quotable_knot_count": len(knots) - 1,
        "max_quotable_wsteth_out_wei": max_quotable_w,
        "total_available_wsteth_wei": total_avail_wsteth,
        "curve_wsteth_in_wei": needed,
        "lower_knot_wsteth_out_wei": lo_w,
        "lower_knot_eth_in_wei": lo_e,
        "upper_knot_wsteth_out_wei": hi_w,
        "upper_knot_eth_in_wei": hi_e,
        "fluid_disjoint_tx3_eth_in_wei": conservative_eth_in,
        "fluid_vs_ekubo_gas_delta": int(fluid_probe["parameters"]["fluid_vs_ekubo_gas_delta"]),
    }


# ---------------------------------------------------------------------------
# Subsystem 5: End-to-End 0-RPC 3-Tx Shadow Bundle Builder
# ---------------------------------------------------------------------------


def _resolve_univ4_pool_id(
    univ4_leg2_venue: object,
    provenance_pool_ids: Sequence[str],
) -> str:
    if type(univ4_leg2_venue) is str and univ4_leg2_venue in _UNIV4_POOL_ID_BY_VENUE:
        candidate = _UNIV4_POOL_ID_BY_VENUE[univ4_leg2_venue]
        if candidate in provenance_pool_ids:
            return candidate
        return candidate
    if provenance_pool_ids:
        return _require_pool_id(provenance_pool_ids[0], "univ4_wsteth_reth_pool_ids[0]")
    return UNIV4_WSTETH_RETH_PRIMARY_POOL_ID


def _locate_eval_cell(
    tri_deep_eval: Mapping[str, Any],
    *,
    surge_deposit_eth_wei: int,
    base_fee_wei: int,
) -> tuple[str, Mapping[str, Any]]:
    target_surge_str = str(surge_deposit_eth_wei)
    target_fee_str = str(base_fee_wei)

    available_surges: list[str] = []
    matched_surge: Mapping[str, Any] | None = None
    for surge_row in tri_deep_eval["per_surge_results"]:
        dep_str = str(surge_row["surge_deposit_eth_wei"])
        available_surges.append(dep_str)
        if dep_str == target_surge_str:
            matched_surge = surge_row
            break

    if matched_surge is None:
        raise ValueError(
            f"surge_deposit_eth_wei={surge_deposit_eth_wei} not found in tri_deep_eval "
            f"(available: {available_surges})"
        )

    available_fees: list[str] = []
    matched_regime: Mapping[str, Any] | None = None
    for regime_row in matched_surge["regimes"]:
        fee_str = str(regime_row["base_fee_wei"])
        available_fees.append(fee_str)
        if fee_str == target_fee_str:
            matched_regime = regime_row
            break

    if matched_regime is None:
        raise ValueError(
            f"base_fee_wei={base_fee_wei} not found for surge {matched_surge['surge_id']} "
            f"(available: {available_fees})"
        )

    return str(matched_surge["surge_id"]), matched_regime


def build_tri_deep_3tx_shadow_bundle_from_eval(
    *,
    tri_deep_eval: Mapping[str, Any],
    surge_deposit_eth_wei: int,
    base_fee_wei: int,
    fluid_probe: Mapping[str, Any] | None = None,
    architecture_mode: str | None = None,
    bribe_policy: str = DEFAULT_BRIBE_POLICY,
    bribe_share_bps: int | None = None,
    base_nonce: int = 0,
    builder_targets: Sequence[str] = CANONICAL_3TX_PBS_BUILDERS,
    reference_timestamp_override: int | None = None,
    tri_deep_eval_file_sha256: str | None = None,
    fluid_probe_file_sha256: str | None = None,
) -> dict[str, Any]:
    """Build & fail-closed verify an ``oasis.reth-tri-deep-3tx-shadow-bundle.v1`` report.

    - Supplying a verified ``fluid_probe`` (``oasis.reth-fluid-wsteth-probe.v1``) activates
      ``tri_deep_fluid_disjoint_3tx`` mode with 5-pool disjointness and conservative
      Fluid-disjoint ``tx3`` ETH cost & headroom.
    - Omitting ``fluid_probe`` activates ``tri_deep_shared_ekubo_3tx`` mode with explicit
      shared ``ekubo_eth_wsteth`` sequential-depletion accounting.
    """
    if not isinstance(tri_deep_eval, Mapping):
        raise TypeError("tri_deep_eval must be a mapping")
    if not verify_reth_tri_deep_curve_eval_report(tri_deep_eval):
        raise ValueError("tri_deep_eval failed fail-closed verification")

    if tri_deep_eval_file_sha256 is not None:
        _require_sha256(tri_deep_eval_file_sha256, "tri_deep_eval_file_sha256")
    if fluid_probe_file_sha256 is not None:
        if fluid_probe is None:
            raise ValueError("fluid_probe_file_sha256 cannot be supplied without fluid_probe")
        _require_sha256(fluid_probe_file_sha256, "fluid_probe_file_sha256")

    if fluid_probe is not None:
        if not isinstance(fluid_probe, Mapping):
            raise TypeError("fluid_probe must be a mapping when provided")
        if not verify_reth_fluid_wsteth_probe_report(fluid_probe):
            raise ValueError("fluid_probe failed fail-closed verification")
        resolved_mode = MODE_TRI_DEEP_FLUID_DISJOINT_3TX
    else:
        resolved_mode = MODE_TRI_DEEP_SHARED_EKUBO_3TX

    if architecture_mode is not None:
        if type(architecture_mode) is not str or architecture_mode not in VALID_ARCHITECTURE_MODES:
            raise ValueError(
                f"architecture_mode must be one of {sorted(VALID_ARCHITECTURE_MODES)}, "
                f"got {architecture_mode!r}"
            )
        if architecture_mode != resolved_mode:
            raise ValueError(
                f"architecture_mode={architecture_mode!r} conflicts with fluid_probe presence "
                f"(expected {resolved_mode!r})"
            )

    if type(bribe_policy) is not str or bribe_policy not in VALID_BRIBE_POLICIES:
        raise ValueError(
            f"bribe_policy must be one of {sorted(VALID_BRIBE_POLICIES)}, got {bribe_policy!r}"
        )

    dep_wei = _strict_int(surge_deposit_eth_wei, "surge_deposit_eth_wei", low=1)
    fee_wei = _strict_int(base_fee_wei, "base_fee_wei", low=0)
    base_n = _strict_int(base_nonce, "base_nonce", low=0, high=MAX_BASE_NONCE)
    validated_builders = _validate_builder_targets(builder_targets)

    eval_params = tri_deep_eval["parameters"]
    eval_prov = tri_deep_eval["provenance"]
    effective_bribe_bps = (
        int(eval_params["bribe_share_bps"])
        if bribe_share_bps is None
        else _strict_int(bribe_share_bps, "bribe_share_bps", low=0, high=BPS_SCALE)
    )

    surge_id, regime = _locate_eval_cell(
        tri_deep_eval,
        surge_deposit_eth_wei=dep_wei,
        base_fee_wei=fee_wei,
    )
    entry_c = regime["strategies"][STRATEGY_CANDIDATE_C]
    if entry_c["feasible"] is not True or entry_c["profitable"] is not True:
        raise ValueError(
            f"Candidate C ({STRATEGY_CANDIDATE_C}) is not feasible and profitable at "
            f"surge={dep_wei}, base_fee={fee_wei} "
            f"(feasible={entry_c['feasible']}, profitable={entry_c['profitable']})"
        )

    effective_rate = int(str(eval_prov["effective_exchange_rate_wad"]), 10)
    q_e = int(str(entry_c["ekubo_direct_reth_burned_wei"]), 10)
    q_v4 = int(str(entry_c["univ4_reth_burned_wei"]), 10)
    q_c = int(str(entry_c["curve_reth_burned_wei"]), 10)
    total_reth_eval = int(str(entry_c["total_reth_burned_wei"]), 10)
    if q_e <= 0 or q_v4 <= 0 or q_c <= 0 or q_e + q_v4 + q_c != total_reth_eval:
        raise ValueError("Candidate C per-leg rETH burned quantities are invalid or non-conserved")

    w_v4 = int(str(entry_c["univ4_wsteth_in_wei"]), 10)
    w_c = int(str(entry_c["curve_wsteth_in_wei"]), 10)
    if w_v4 <= 0 or w_c <= 0:
        raise ValueError("Candidate C wstETH intermediate amounts must be positive")

    tx1_eth_in = int(str(entry_c["ekubo_direct_eth_in_wei"]), 10)
    tx2_eth_in = int(str(entry_c["tx2_eth_in_wei"]), 10)
    shared_tx3_eth_in = int(str(entry_c["tx3_eth_in_wei"]), 10)
    tx3_standalone_eth_in = int(str(entry_c["tx3_standalone_eth_in_wei"]), 10)
    shared_marginal_slippage = int(str(entry_c["shared_first_hop_marginal_slippage_wei"]), 10)
    eval_total_eth_in = int(str(entry_c["total_eth_in_wei"]), 10)
    if (
        shared_tx3_eth_in - tx3_standalone_eth_in != shared_marginal_slippage
        or shared_marginal_slippage < 0
        or tx1_eth_in + tx2_eth_in + shared_tx3_eth_in != eval_total_eth_in
    ):
        raise ValueError("Candidate C shared-pool sequential depletion accounting is inconsistent")

    ekubo_0d_gas = int(eval_params["ekubo_0d_gas"])
    wsteth_0d_gas = int(eval_params["wsteth_two_hop_0d_gas"])
    curve_base_gas = int(eval_params["curve_wsteth_tx_base_gas"])
    ek_tick_gas = int(eval_params["ekubo_per_crossed_tick_gas"])
    ws_tick_gas = int(eval_params["wsteth_per_crossed_tick_gas"])

    tx1_gas = ekubo_0d_gas + int(entry_c["ekubo_direct_ticks_crossed"]) * ek_tick_gas
    tx2_gas = (
        wsteth_0d_gas
        + (int(entry_c["ekubo_wsteth_ticks_crossed"]) + int(entry_c["univ4_ticks_crossed"]))
        * ws_tick_gas
    )

    fluid_model: dict[str, Any] | None = None
    if resolved_mode == MODE_TRI_DEEP_FLUID_DISJOINT_3TX and fluid_probe is not None:
        fluid_q = quote_fluid_first_hop_conservative_eth_in_wei(
            fluid_probe,
            wsteth_needed_wei=w_c,
            verify_probe=False,  # already verified above
        )
        tx3_eth_in = int(fluid_q["fluid_disjoint_tx3_eth_in_wei"])
        fluid_gas_delta = int(fluid_q["fluid_vs_ekubo_gas_delta"])
        tx3_gas = curve_base_gas + fluid_gas_delta
        eth_savings_vs_shared = shared_tx3_eth_in - tx3_eth_in
        extra_gas_cost = fluid_gas_delta * fee_wei
        fluid_net_gain_vs_shared: int | None = eth_savings_vs_shared - extra_gas_cost
        fluid_model = {
            "pool_key": fluid_q["pool_key"],
            "pool_address": fluid_q["pool_address"],
            "interpolation_mode": fluid_q["interpolation_mode"],
            "extrapolation_permitted": False,
            "quotable_knot_count": fluid_q["quotable_knot_count"],
            "max_quotable_wsteth_out_wei": fluid_q["max_quotable_wsteth_out_wei"],
            "total_available_wsteth_wei": fluid_q["total_available_wsteth_wei"],
            "curve_wsteth_in_wei": w_c,
            "lower_knot_wsteth_out_wei": fluid_q["lower_knot_wsteth_out_wei"],
            "lower_knot_eth_in_wei": fluid_q["lower_knot_eth_in_wei"],
            "upper_knot_wsteth_out_wei": fluid_q["upper_knot_wsteth_out_wei"],
            "upper_knot_eth_in_wei": fluid_q["upper_knot_eth_in_wei"],
            "fluid_disjoint_tx3_eth_in_wei": tx3_eth_in,
            "shared_ekubo_tx3_eth_in_wei": shared_tx3_eth_in,
            "shared_ekubo_marginal_slippage_wei": shared_marginal_slippage,
            "tx3_first_hop_eth_savings_vs_shared_wei": eth_savings_vs_shared,
            "fluid_vs_ekubo_gas_delta": fluid_gas_delta,
            "fluid_extra_gas_cost_wei": extra_gas_cost,
            "fluid_disjoint_net_gain_vs_shared_wei": fluid_net_gain_vs_shared,
        }
    else:
        tx3_eth_in = shared_tx3_eth_in
        fluid_gas_delta = 0
        tx3_gas = curve_base_gas
        fluid_net_gain_vs_shared = None

    total_gas = tx1_gas + tx2_gas + tx3_gas

    # Per-tx redeemed ETH, gross profit, gas cost, and pre-bribe net profit (100% pure int).
    tx1_redeemed = (q_e * effective_rate) // WAD
    tx2_redeemed = (q_v4 * effective_rate) // WAD
    tx3_redeemed = (q_c * effective_rate) // WAD
    combined_redeemed = tx1_redeemed + tx2_redeemed + tx3_redeemed
    eval_redeemed = int(str(entry_c["eth_redeemed_wei"]), 10)
    rounding_dust = eval_redeemed - combined_redeemed
    if rounding_dust < 0 or rounding_dust > 2:
        raise ValueError(
            f"unexpected rETH burn per-tx rounding dust: {rounding_dust} (expected 0..2 wei)"
        )

    tx1_gross = tx1_redeemed - tx1_eth_in
    tx2_gross = tx2_redeemed - tx2_eth_in
    tx3_gross = tx3_redeemed - tx3_eth_in
    tx1_gas_cost = tx1_gas * fee_wei
    tx2_gas_cost = tx2_gas * fee_wei
    tx3_gas_cost = tx3_gas * fee_wei
    tx1_net = tx1_gross - tx1_gas_cost
    tx2_net = tx2_gross - tx2_gas_cost
    tx3_net = tx3_gross - tx3_gas_cost

    for label, net_val in (("tx1", tx1_net), ("tx2", tx2_net), ("tx3", tx3_net)):
        if net_val < 1:
            raise ValueError(
                f"{label} is individually insolvent before bribe ({net_val} wei); "
                "all 3 legs must have strictly positive independent net profit (>= 1 wei)"
            )

    # Provenance block numbers & cross-block drift disclosure (never masked).
    cl_block = int(eval_prov["cl_probe_block_number"])
    ws_block = int(eval_prov["wsteth_pools_block_number"])
    curve_block = int(eval_prov["curve_venues_block_number"])
    cl_hash = _require_hash32(eval_prov["cl_probe_block_hash"], "cl_probe_block_hash")
    ws_hash = _require_hash32(eval_prov["wsteth_pools_block_hash"], "wsteth_pools_block_hash")
    curve_hash = _require_hash32(eval_prov["curve_venues_block_hash"], "curve_venues_block_hash")

    fluid_block: int | None = None
    fluid_hash: str | None = None
    fluid_schema: str | None = None
    fluid_report_sha: str | None = None
    fluid_binding_sha: str | None = None
    drift_fluid_vs_cl: int | None = None
    drift_fluid_vs_curve: int | None = None
    if fluid_probe is not None:
        fp_prov = fluid_probe["provenance"]
        fluid_block = int(fp_prov["block_number"])
        fluid_hash = _require_hash32(fp_prov["block_hash"], "fluid_probe.block_hash")
        fluid_schema = FLUID_WSTETH_PROBE_SCHEMA
        fluid_report_sha = _require_sha256(
            fluid_probe["report_sha256"], "fluid_probe.report_sha256"
        )
        fluid_binding_sha = _require_sha256(
            fp_prov["probe_binding_sha256"], "fluid_probe.probe_binding_sha256"
        )
        drift_fluid_vs_cl = fluid_block - cl_block
        drift_fluid_vs_curve = fluid_block - curve_block
        state_block = max(cl_block, ws_block, curve_block, fluid_block)
        same_block_all = cl_block == ws_block == curve_block == fluid_block
    else:
        state_block = max(cl_block, ws_block, curve_block)
        same_block_all = cl_block == ws_block == curve_block
    target_block = state_block + 1

    if reference_timestamp_override is not None:
        ref_timestamp = _strict_int(
            reference_timestamp_override, "reference_timestamp_override", low=1, high=UINT64_MAX
        )
        ts_source = TIMESTAMP_SOURCE_EXPLICIT
    elif fluid_probe is not None:
        ref_timestamp = int(fluid_probe["provenance"]["block_timestamp"])
        ts_source = TIMESTAMP_SOURCE_FLUID_HEADER
    else:
        ref_timestamp = SYNTHETIC_GENESIS_TIMESTAMP_S + state_block * SYNTHETIC_SLOT_SECONDS
        ts_source = TIMESTAMP_SOURCE_SYNTHETIC_BLOCK

    # Canonical on-chain pool IDs per leg.
    ekubo_direct_pid = _require_pool_id(eval_prov["ekubo_direct_pool_id"], "ekubo_direct_pool_id")
    ekubo_wsteth_pid = _require_pool_id(
        eval_prov["ekubo_eth_wsteth_pool_id"], "ekubo_eth_wsteth_pool_id"
    )
    univ4_pid = _resolve_univ4_pool_id(
        entry_c["univ4_leg2_venue"],
        eval_prov["univ4_wsteth_reth_pool_ids"],
    )
    curve_addr = _require_pool_id(
        eval_prov["target_curve_pool_address"], "target_curve_pool_address"
    )
    tx3_first_hop_pid = (
        FLUID_WSTETH_ETH_POOL_ADDRESS
        if resolved_mode == MODE_TRI_DEEP_FLUID_DISJOINT_3TX
        else ekubo_wsteth_pid
    )
    expected_pool_keys = _expected_pool_keys_for_mode(resolved_mode)
    leg_pool_ids = (
        (ekubo_direct_pid,),
        (ekubo_wsteth_pid, univ4_pid),
        (tx3_first_hop_pid, curve_addr),
    )

    # 1. Build & verify 5-pool disjointness ledger & AntiSelfBidLedger audit.
    disjointness_ledger = build_5pool_disjointness_ledger(
        architecture_mode=resolved_mode,
        tx1_pool_keys=expected_pool_keys[0],
        tx2_pool_keys=expected_pool_keys[1],
        tx3_pool_keys=expected_pool_keys[2],
        tx1_pool_ids=leg_pool_ids[0],
        tx2_pool_ids=leg_pool_ids[1],
        tx3_pool_ids=leg_pool_ids[2],
        sequential_depletion_accounted=True,
        block_number=state_block,
        block_hash=fluid_hash if fluid_hash is not None else curve_hash,
        exchange_rate_wad=effective_rate,
        base_fee_wei=fee_wei,
        bribe_share_bps=effective_bribe_bps,
        tx1_reth_burned_wei=q_e,
        tx1_eth_in_wei=tx1_eth_in,
        tx1_gas_used=tx1_gas,
        tx2_reth_burned_wei=q_v4,
        tx2_eth_in_wei=tx2_eth_in,
        tx2_gas_used=tx2_gas,
        tx3_reth_burned_wei=q_c,
        tx3_eth_in_wei=tx3_eth_in,
        tx3_gas_used=tx3_gas,
    )

    # 2. Allocate bribes (selected policy + full comparison).
    bribe_alloc = allocate_tri_3tx_bribe(
        tx1_net_before_bribe_wei=tx1_net,
        tx2_net_before_bribe_wei=tx2_net,
        tx3_net_before_bribe_wei=tx3_net,
        bribe_share_bps=effective_bribe_bps,
        policy=bribe_policy,
    )
    bribe_comparison = compare_tri_3tx_bribe_policies(
        tx1_net_before_bribe_wei=tx1_net,
        tx2_net_before_bribe_wei=tx2_net,
        tx3_net_before_bribe_wei=tx3_net,
        bribe_share_bps=effective_bribe_bps,
    )

    # 3. Assemble per-leg unsigned records and deterministic intent digests.
    tx_order = _tx_order_for_mode(resolved_mode)
    leg_inputs: tuple[tuple[int, int | None, int, int, int, int, int, int, int, int, int], ...] = (
        (
            q_e,
            None,
            tx1_eth_in,
            tx1_redeemed,
            tx1_gross,
            tx1_gas,
            tx1_gas_cost,
            tx1_net,
            bribe_alloc.tx1_headroom_wei,
            bribe_alloc.tx1_bribe_wei,
            bribe_alloc.tx1_net_profit_after_bribe_wei,
        ),
        (
            q_v4,
            w_v4,
            tx2_eth_in,
            tx2_redeemed,
            tx2_gross,
            tx2_gas,
            tx2_gas_cost,
            tx2_net,
            bribe_alloc.tx2_headroom_wei,
            bribe_alloc.tx2_bribe_wei,
            bribe_alloc.tx2_net_profit_after_bribe_wei,
        ),
        (
            q_c,
            w_c,
            tx3_eth_in,
            tx3_redeemed,
            tx3_gross,
            tx3_gas,
            tx3_gas_cost,
            tx3_net,
            bribe_alloc.tx3_headroom_wei,
            bribe_alloc.tx3_bribe_wei,
            bribe_alloc.tx3_net_profit_after_bribe_wei,
        ),
    )

    legs: list[dict[str, Any]] = []
    for idx in range(3):
        (
            reth_b,
            ws_inter,
            eth_in,
            redeemed,
            gross,
            gas_u,
            gas_c,
            net_pre,
            headroom,
            bribe_w,
            net_post,
        ) = leg_inputs[idx]
        nonce = base_n + idx
        intent_sha = _compute_leg_intent_sha256(
            architecture_mode=resolved_mode,
            state_block_number=state_block,
            target_block_number=target_block,
            tx_index=idx,
            leg_key=tx_order[idx],
            nonce=nonce,
            pool_keys=expected_pool_keys[idx],
            pool_ids=leg_pool_ids[idx],
            reth_burned_wei=reth_b,
            wsteth_intermediate_wei=ws_inter,
            eth_in_wei=eth_in,
            gas_used=gas_u,
            bribe_wei=bribe_w,
        )
        ph_hash = derive_unsigned_tx_placeholder_hash(idx, intent_sha)
        legs.append(
            {
                "tx_index": idx,
                "tx_label": SEQUENTIAL_3TX_LABELS[idx],
                "leg_key": tx_order[idx],
                "nonce_offset": idx,
                "nonce": nonce,
                "pool_keys": list(expected_pool_keys[idx]),
                "pool_ids": list(leg_pool_ids[idx]),
                "reth_burned_wei": reth_b,
                "wsteth_intermediate_wei": ws_inter,
                "eth_in_wei": eth_in,
                "eth_redeemed_wei": redeemed,
                "gross_profit_wei": gross,
                "gas_used": gas_u,
                "gas_cost_wei": gas_c,
                "net_before_bribe_wei": net_pre,
                "bribe_headroom_wei": headroom,
                "bribe_wei": bribe_w,
                "net_profit_after_bribe_wei": net_post,
                "intent_sha256": intent_sha,
                "placeholder_hash": ph_hash,
            }
        )

    # 4. Build & verify non-splitting 3-tx PBS bundle spec across all selected builders.
    pbs_spec = build_unsigned_sequential_3tx_pbs_bundle_spec(
        architecture_mode=resolved_mode,
        state_block_number=state_block,
        target_block_number=target_block,
        timestamp=ref_timestamp,
        base_nonce=base_n,
        tx1_intent_sha256=legs[0]["intent_sha256"],
        tx2_intent_sha256=legs[1]["intent_sha256"],
        tx3_intent_sha256=legs[2]["intent_sha256"],
        bribe_policy=bribe_policy,
        tx1_bribe_wei=bribe_alloc.tx1_bribe_wei,
        tx2_bribe_wei=bribe_alloc.tx2_bribe_wei,
        tx3_bribe_wei=bribe_alloc.tx3_bribe_wei,
        builder_targets=validated_builders,
    )

    eval_report_sha = _require_sha256(tri_deep_eval["report_sha256"], "tri_deep_eval.report_sha256")
    eval_binding_sha = _require_sha256(
        eval_prov["eval_binding_sha256"], "tri_deep_eval.eval_binding_sha256"
    )
    bundle_binding_sha = compute_bundle_binding_sha256(
        chain_id=CHAIN_ID,
        architecture_mode=resolved_mode,
        tri_deep_eval_report_sha256=eval_report_sha,
        fluid_probe_report_sha256=fluid_report_sha,
        surge_deposit_eth_wei=dep_wei,
        base_fee_wei=fee_wei,
        bribe_policy=bribe_policy,
        bribe_share_bps=effective_bribe_bps,
        base_nonce=base_n,
        pbs_spec_sha256=pbs_spec.spec_sha256,
    )

    total_eth_in = tx1_eth_in + tx2_eth_in + tx3_eth_in
    combined_gross = tx1_gross + tx2_gross + tx3_gross
    total_gas_cost = tx1_gas_cost + tx2_gas_cost + tx3_gas_cost

    body: dict[str, Any] = {
        "schema": SHADOW_BUNDLE_3TX_SCHEMA,
        "disclaimer": DISCLAIMER,
        "architecture_mode": resolved_mode,
        "provenance": {
            "chain_id": CHAIN_ID,
            "tri_deep_eval_schema": TRI_DEEP_CURVE_EVAL_SCHEMA,
            "tri_deep_eval_report_sha256": eval_report_sha,
            "tri_deep_eval_file_sha256": tri_deep_eval_file_sha256,
            "tri_deep_eval_binding_sha256": eval_binding_sha,
            "cl_probe_block_number": cl_block,
            "cl_probe_block_hash": cl_hash,
            "wsteth_pools_block_number": ws_block,
            "wsteth_pools_block_hash": ws_hash,
            "curve_venues_block_number": curve_block,
            "curve_venues_block_hash": curve_hash,
            "fluid_probe_included": fluid_probe is not None,
            "fluid_probe_schema": fluid_schema,
            "fluid_probe_report_sha256": fluid_report_sha,
            "fluid_probe_file_sha256": fluid_probe_file_sha256,
            "fluid_probe_binding_sha256": fluid_binding_sha,
            "fluid_probe_block_number": fluid_block,
            "fluid_probe_block_hash": fluid_hash,
            "state_block_number": state_block,
            "target_block_number": target_block,
            "reference_timestamp": ref_timestamp,
            "timestamp_source": ts_source,
            "effective_exchange_rate_wad": effective_rate,
            "same_block_all_inputs": same_block_all,
            "block_drift_curve_vs_cl": curve_block - cl_block,
            "block_drift_wsteth_vs_cl": ws_block - cl_block,
            "block_drift_fluid_vs_cl": drift_fluid_vs_cl,
            "block_drift_fluid_vs_curve": drift_fluid_vs_curve,
            "cross_block_caveat_required": not same_block_all,
            "bundle_binding_sha256": bundle_binding_sha,
        },
        "parameters": {
            "surge_id": surge_id,
            "surge_deposit_eth_wei": dep_wei,
            "base_fee_wei": fee_wei,
            "bribe_policy": bribe_policy,
            "bribe_share_bps": effective_bribe_bps,
            "base_nonce": base_n,
            "builder_targets": list(validated_builders),
            "ekubo_0d_gas": ekubo_0d_gas,
            "wsteth_two_hop_0d_gas": wsteth_0d_gas,
            "curve_wsteth_tx_base_gas": curve_base_gas,
            "fluid_vs_ekubo_gas_delta": fluid_gas_delta,
            "tx1_gas_used": tx1_gas,
            "tx2_gas_used": tx2_gas,
            "tx3_gas_used": tx3_gas,
            "total_gas_used": total_gas,
        },
        "disjointness_ledger": disjointness_ledger,
        "fluid_first_hop_model": fluid_model,
        "legs": legs,
        "bribe_allocation": bribe_alloc.to_dict(),
        "bribe_policy_comparison": bribe_comparison,
        "pbs_bundle_spec": pbs_spec.to_dict(),
        "summary": {
            "architecture_mode": resolved_mode,
            "bribe_policy": bribe_policy,
            "tx_count": 3,
            "unique_pool_count": disjointness_ledger["unique_pool_count"],
            "pool_overlap_count": disjointness_ledger["pool_overlap_count"],
            "all_legs_pool_disjoint": disjointness_ledger["all_legs_pool_disjoint"],
            "sequential_depletion_accounted": disjointness_ledger["sequential_depletion_accounted"],
            "self_bid_collisions_admitted": disjointness_ledger["self_bid_collisions_admitted"],
            "total_reth_burned_wei": total_reth_eval,
            "total_eth_in_wei": total_eth_in,
            "combined_eth_redeemed_wei": combined_redeemed,
            "eval_aggregate_rounding_dust_wei": rounding_dust,
            "combined_gross_profit_wei": combined_gross,
            "total_gas_used": total_gas,
            "total_gas_cost_wei": total_gas_cost,
            "combined_net_before_bribe_wei": bribe_alloc.combined_net_before_bribe_wei,
            "total_policy_bribe_wei": bribe_alloc.total_policy_bribe_wei,
            "combined_net_profit_after_bribe_wei": bribe_alloc.combined_net_profit_after_bribe_wei,
            "final_tx3_bribe_share_bps": bribe_alloc.final_tx3_bribe_share_bps,
            "bribe_concentration_lift_bps": bribe_comparison["bribe_concentration_lift_bps"],
            "builder_count": len(validated_builders),
            "shared_first_hop_marginal_slippage_wei": shared_marginal_slippage,
            "fluid_disjoint_net_gain_vs_shared_wei": fluid_net_gain_vs_shared,
        },
        **_locked_non_authority_fields(),
    }

    if _contains_float(body) or _has_unlocked_nested_authority(body):
        raise RuntimeError("internal invariant violated: float or unlocked authority flag")

    report: dict[str, Any] = {**body, "report_sha256": sha256_hex(canonical_json(body))}
    if not verify_tri_deep_3tx_shadow_bundle_report(report):
        raise RuntimeError("internal self-verification failed for tri-deep 3-tx shadow bundle")
    return report


# ---------------------------------------------------------------------------
# Fail-Closed Report Verifier (detects raw AND resealed tampering)
# ---------------------------------------------------------------------------


def _verify_provenance(
    prov: object,
    *,
    architecture_mode: str,
    params: Mapping[str, Any],
    pbs_spec: Mapping[str, Any],
) -> bool:
    if not isinstance(prov, Mapping) or set(prov.keys()) != _PROVENANCE_KEYS:
        return False
    if (
        type(prov["chain_id"]) is not int
        or prov["chain_id"] != CHAIN_ID
        or prov["tri_deep_eval_schema"] != TRI_DEEP_CURVE_EVAL_SCHEMA
        or not _is_sha256(prov["tri_deep_eval_report_sha256"])
        or not _is_opt_sha256(prov["tri_deep_eval_file_sha256"])
        or not _is_sha256(prov["tri_deep_eval_binding_sha256"])
        or not _is_pos_int(prov["cl_probe_block_number"])
        or not _is_hash32(prov["cl_probe_block_hash"])
        or not _is_pos_int(prov["wsteth_pools_block_number"])
        or not _is_hash32(prov["wsteth_pools_block_hash"])
        or not _is_pos_int(prov["curve_venues_block_number"])
        or not _is_hash32(prov["curve_venues_block_hash"])
        or not _is_pos_int(prov["state_block_number"])
        or not _is_pos_int(prov["target_block_number"])
        or prov["target_block_number"] != prov["state_block_number"] + 1
        or not _is_pos_int(prov["reference_timestamp"])
        or type(prov["timestamp_source"]) is not str
        or prov["timestamp_source"] not in VALID_TIMESTAMP_SOURCES
        or not _is_pos_int(prov["effective_exchange_rate_wad"])
        or type(prov["same_block_all_inputs"]) is not bool
        or not _is_int(prov["block_drift_curve_vs_cl"])
        or not _is_int(prov["block_drift_wsteth_vs_cl"])
        or type(prov["cross_block_caveat_required"]) is not bool
        or not _is_sha256(prov["bundle_binding_sha256"])
    ):
        return False

    cl_blk = prov["cl_probe_block_number"]
    ws_blk = prov["wsteth_pools_block_number"]
    cv_blk = prov["curve_venues_block_number"]
    if (
        prov["block_drift_curve_vs_cl"] != cv_blk - cl_blk
        or prov["block_drift_wsteth_vs_cl"] != ws_blk - cl_blk
    ):
        return False

    expect_fluid = architecture_mode == MODE_TRI_DEEP_FLUID_DISJOINT_3TX
    if prov["fluid_probe_included"] is not expect_fluid:
        return False

    if expect_fluid:
        fl_blk = prov["fluid_probe_block_number"]
        if (
            prov["fluid_probe_schema"] != FLUID_WSTETH_PROBE_SCHEMA
            or not _is_sha256(prov["fluid_probe_report_sha256"])
            or not _is_opt_sha256(prov["fluid_probe_file_sha256"])
            or not _is_sha256(prov["fluid_probe_binding_sha256"])
            or not _is_pos_int(fl_blk)
            or not _is_hash32(prov["fluid_probe_block_hash"])
            or not _is_int(prov["block_drift_fluid_vs_cl"])
            or prov["block_drift_fluid_vs_cl"] != fl_blk - cl_blk
            or not _is_int(prov["block_drift_fluid_vs_curve"])
            or prov["block_drift_fluid_vs_curve"] != fl_blk - cv_blk
            or prov["state_block_number"] != max(cl_blk, ws_blk, cv_blk, fl_blk)
        ):
            return False
        exp_same = cl_blk == ws_blk == cv_blk == fl_blk
    else:
        if (
            prov["fluid_probe_schema"] is not None
            or prov["fluid_probe_report_sha256"] is not None
            or prov["fluid_probe_file_sha256"] is not None
            or prov["fluid_probe_binding_sha256"] is not None
            or prov["fluid_probe_block_number"] is not None
            or prov["fluid_probe_block_hash"] is not None
            or prov["block_drift_fluid_vs_cl"] is not None
            or prov["block_drift_fluid_vs_curve"] is not None
            or prov["state_block_number"] != max(cl_blk, ws_blk, cv_blk)
        ):
            return False
        exp_same = cl_blk == ws_blk == cv_blk

    if prov["same_block_all_inputs"] is not exp_same or prov["cross_block_caveat_required"] is not (
        not exp_same
    ):
        return False

    expected_binding = compute_bundle_binding_sha256(
        chain_id=CHAIN_ID,
        architecture_mode=architecture_mode,
        tri_deep_eval_report_sha256=prov["tri_deep_eval_report_sha256"],
        fluid_probe_report_sha256=prov["fluid_probe_report_sha256"],
        surge_deposit_eth_wei=params["surge_deposit_eth_wei"],
        base_fee_wei=params["base_fee_wei"],
        bribe_policy=params["bribe_policy"],
        bribe_share_bps=params["bribe_share_bps"],
        base_nonce=params["base_nonce"],
        pbs_spec_sha256=pbs_spec["spec_sha256"],
    )
    return bool(prov["bundle_binding_sha256"] == expected_binding)


def _verify_parameters(params: object, *, architecture_mode: str) -> bool:
    if not isinstance(params, Mapping) or set(params.keys()) != _PARAMETERS_KEYS:
        return False
    if (
        type(params["surge_id"]) is not str
        or not params["surge_id"]
        or not _is_pos_int(params["surge_deposit_eth_wei"])
        or not _is_nonneg_int(params["base_fee_wei"])
        or type(params["bribe_policy"]) is not str
        or params["bribe_policy"] not in VALID_BRIBE_POLICIES
        or not _is_nonneg_int(params["bribe_share_bps"])
        or params["bribe_share_bps"] > BPS_SCALE
        or not _is_nonneg_int(params["base_nonce"])
        or params["base_nonce"] > MAX_BASE_NONCE
        or not _is_pos_int(params["ekubo_0d_gas"])
        or not _is_pos_int(params["wsteth_two_hop_0d_gas"])
        or not _is_pos_int(params["curve_wsteth_tx_base_gas"])
        or not _is_nonneg_int(params["fluid_vs_ekubo_gas_delta"])
        or not _is_pos_int(params["tx1_gas_used"])
        or not _is_pos_int(params["tx2_gas_used"])
        or not _is_pos_int(params["tx3_gas_used"])
        or not _is_pos_int(params["total_gas_used"])
    ):
        return False
    builders = params["builder_targets"]
    if (
        type(builders) is not list
        or not builders
        or any(type(b) is not str or b not in CANONICAL_3TX_PBS_BUILDER_SET for b in builders)
        or len(set(builders)) != len(builders)
    ):
        return False
    if (
        architecture_mode == MODE_TRI_DEEP_SHARED_EKUBO_3TX
        and params["fluid_vs_ekubo_gas_delta"] != 0
    ):
        return False
    if (
        params["tx3_gas_used"]
        != params["curve_wsteth_tx_base_gas"] + params["fluid_vs_ekubo_gas_delta"]
    ):
        return False
    return bool(
        params["total_gas_used"]
        == params["tx1_gas_used"] + params["tx2_gas_used"] + params["tx3_gas_used"]
    )


def _verify_fluid_model(
    model: object,
    *,
    architecture_mode: str,
    params: Mapping[str, Any],
    tx3_leg: Mapping[str, Any],
) -> bool:
    if architecture_mode == MODE_TRI_DEEP_SHARED_EKUBO_3TX:
        return model is None
    if not isinstance(model, Mapping) or set(model.keys()) != _FLUID_MODEL_KEYS:
        return False
    if (
        model["pool_key"] != POOL_KEY_FLUID_WSTETH_ETH_DEX1
        or model["pool_address"] != FLUID_WSTETH_ETH_POOL_ADDRESS
        or model["interpolation_mode"] != FLUID_INTERPOLATION_MODE
        or model["extrapolation_permitted"] is not False
        or not _is_pos_int(model["quotable_knot_count"])
        or not _is_pos_int(model["max_quotable_wsteth_out_wei"])
        or not _is_pos_int(model["total_available_wsteth_wei"])
        or not _is_pos_int(model["curve_wsteth_in_wei"])
        or not _is_nonneg_int(model["lower_knot_wsteth_out_wei"])
        or not _is_nonneg_int(model["lower_knot_eth_in_wei"])
        or not _is_pos_int(model["upper_knot_wsteth_out_wei"])
        or not _is_pos_int(model["upper_knot_eth_in_wei"])
        or not _is_pos_int(model["fluid_disjoint_tx3_eth_in_wei"])
        or not _is_pos_int(model["shared_ekubo_tx3_eth_in_wei"])
        or not _is_nonneg_int(model["shared_ekubo_marginal_slippage_wei"])
        or not _is_int(model["tx3_first_hop_eth_savings_vs_shared_wei"])
        or not _is_nonneg_int(model["fluid_vs_ekubo_gas_delta"])
        or not _is_nonneg_int(model["fluid_extra_gas_cost_wei"])
        or not _is_int(model["fluid_disjoint_net_gain_vs_shared_wei"])
    ):
        return False

    w_c = model["curve_wsteth_in_wei"]
    lo_w = model["lower_knot_wsteth_out_wei"]
    lo_e = model["lower_knot_eth_in_wei"]
    hi_w = model["upper_knot_wsteth_out_wei"]
    hi_e = model["upper_knot_eth_in_wei"]
    if (
        w_c != tx3_leg["wsteth_intermediate_wei"]
        or w_c > model["max_quotable_wsteth_out_wei"]
        or w_c > model["total_available_wsteth_wei"]
        or hi_w <= lo_w
        or hi_e <= lo_e
        or not (lo_w <= w_c <= hi_w)
    ):
        return False

    if w_c == hi_w:
        expected_eth_in = hi_e
    elif w_c == lo_w:
        expected_eth_in = lo_e
    else:
        expected_eth_in = lo_e + _ceil_div((w_c - lo_w) * (hi_e - lo_e), hi_w - lo_w)

    expected_savings = model["shared_ekubo_tx3_eth_in_wei"] - expected_eth_in
    expected_gas_cost = model["fluid_vs_ekubo_gas_delta"] * params["base_fee_wei"]
    expected_net_gain = expected_savings - expected_gas_cost
    return bool(
        model["fluid_disjoint_tx3_eth_in_wei"] == expected_eth_in
        and model["fluid_disjoint_tx3_eth_in_wei"] == tx3_leg["eth_in_wei"]
        and model["fluid_vs_ekubo_gas_delta"] == params["fluid_vs_ekubo_gas_delta"]
        and model["tx3_first_hop_eth_savings_vs_shared_wei"] == expected_savings
        and model["fluid_extra_gas_cost_wei"] == expected_gas_cost
        and model["fluid_disjoint_net_gain_vs_shared_wei"] == expected_net_gain
    )


def _verify_legs(
    legs: object,
    *,
    architecture_mode: str,
    prov: Mapping[str, Any],
    params: Mapping[str, Any],
    ledger: Mapping[str, Any],
    bribe_alloc: Mapping[str, Any],
) -> bool:
    if type(legs) is not list or len(legs) != 3:
        return False
    expected_order = _tx_order_for_mode(architecture_mode)
    expected_pool_keys = _expected_pool_keys_for_mode(architecture_mode)
    base_n = params["base_nonce"]
    rate = prov["effective_exchange_rate_wad"]
    base_fee = params["base_fee_wei"]
    expected_gas = (params["tx1_gas_used"], params["tx2_gas_used"], params["tx3_gas_used"])
    expected_bribes = (
        bribe_alloc["tx1_bribe_wei"],
        bribe_alloc["tx2_bribe_wei"],
        bribe_alloc["tx3_bribe_wei"],
    )
    expected_headrooms = (
        bribe_alloc["tx1_headroom_wei"],
        bribe_alloc["tx2_headroom_wei"],
        bribe_alloc["tx3_headroom_wei"],
    )
    expected_net_pre = (
        bribe_alloc["tx1_net_before_bribe_wei"],
        bribe_alloc["tx2_net_before_bribe_wei"],
        bribe_alloc["tx3_net_before_bribe_wei"],
    )
    expected_net_post = (
        bribe_alloc["tx1_net_profit_after_bribe_wei"],
        bribe_alloc["tx2_net_profit_after_bribe_wei"],
        bribe_alloc["tx3_net_profit_after_bribe_wei"],
    )
    assignments = ledger["tx_pool_assignments"]

    for idx, leg in enumerate(legs):
        if not isinstance(leg, Mapping) or set(leg.keys()) != _LEG_KEYS:
            return False
        if (
            type(leg["tx_index"]) is not int
            or leg["tx_index"] != idx
            or leg["tx_label"] != SEQUENTIAL_3TX_LABELS[idx]
            or leg["leg_key"] != expected_order[idx]
            or type(leg["nonce_offset"]) is not int
            or leg["nonce_offset"] != idx
            or type(leg["nonce"]) is not int
            or leg["nonce"] != base_n + idx
            or type(leg["pool_keys"]) is not list
            or leg["pool_keys"] != list(expected_pool_keys[idx])
            or type(leg["pool_ids"]) is not list
            or leg["pool_ids"] != assignments[idx]["pool_ids"]
            or not _is_pos_int(leg["reth_burned_wei"])
            or not _is_pos_int(leg["eth_in_wei"])
            or not _is_pos_int(leg["eth_redeemed_wei"])
            or not _is_int(leg["gross_profit_wei"])
            or not _is_pos_int(leg["gas_used"])
            or leg["gas_used"] != expected_gas[idx]
            or not _is_nonneg_int(leg["gas_cost_wei"])
            or not _is_pos_int(leg["net_before_bribe_wei"])
            or not _is_nonneg_int(leg["bribe_headroom_wei"])
            or not _is_nonneg_int(leg["bribe_wei"])
            or not _is_nonneg_int(leg["net_profit_after_bribe_wei"])
            or not _is_sha256(leg["intent_sha256"])
            or not _is_hash32(leg["placeholder_hash"])
        ):
            return False
        ws_inter = leg["wsteth_intermediate_wei"]
        if idx == 0:
            if ws_inter is not None:
                return False
        elif not _is_pos_int(ws_inter):
            return False

        exp_redeemed = (leg["reth_burned_wei"] * rate) // WAD
        exp_gross = exp_redeemed - leg["eth_in_wei"]
        exp_gas_cost = leg["gas_used"] * base_fee
        exp_net_pre = exp_gross - exp_gas_cost
        exp_headroom = min(exp_net_pre, UINT64_MAX)
        if (
            leg["eth_redeemed_wei"] != exp_redeemed
            or leg["gross_profit_wei"] != exp_gross
            or leg["gas_cost_wei"] != exp_gas_cost
            or leg["net_before_bribe_wei"] != exp_net_pre
            or leg["net_before_bribe_wei"] != expected_net_pre[idx]
            or leg["bribe_headroom_wei"] != exp_headroom
            or leg["bribe_headroom_wei"] != expected_headrooms[idx]
            or leg["bribe_wei"] != expected_bribes[idx]
            or leg["net_profit_after_bribe_wei"] != exp_net_pre - expected_bribes[idx]
            or leg["net_profit_after_bribe_wei"] != expected_net_post[idx]
            or leg["net_profit_after_bribe_wei"] < 0
        ):
            return False

        exp_intent_sha = _compute_leg_intent_sha256(
            architecture_mode=architecture_mode,
            state_block_number=prov["state_block_number"],
            target_block_number=prov["target_block_number"],
            tx_index=idx,
            leg_key=leg["leg_key"],
            nonce=leg["nonce"],
            pool_keys=leg["pool_keys"],
            pool_ids=leg["pool_ids"],
            reth_burned_wei=leg["reth_burned_wei"],
            wsteth_intermediate_wei=ws_inter,
            eth_in_wei=leg["eth_in_wei"],
            gas_used=leg["gas_used"],
            bribe_wei=leg["bribe_wei"],
        )
        exp_ph_hash = derive_unsigned_tx_placeholder_hash(idx, exp_intent_sha)
        if leg["intent_sha256"] != exp_intent_sha or leg["placeholder_hash"] != exp_ph_hash:
            return False

    return True


def verify_tri_deep_3tx_shadow_bundle_report(payload: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-tri-deep-3tx-shadow-bundle.v1`` reports."""
    if not isinstance(payload, Mapping) or _contains_float(payload):
        return False
    if _has_unlocked_nested_authority(payload):
        return False
    if set(payload.keys()) != _REPORT_KEYS:
        return False

    digest = payload["report_sha256"]
    if not _is_sha256(digest):
        return False
    body = {k: v for k, v in payload.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != digest:
        return False

    if (
        payload["schema"] != SHADOW_BUNDLE_3TX_SCHEMA
        or type(payload["disclaimer"]) is not str
        or not payload["disclaimer"]
    ):
        return False
    for k, expected in _locked_non_authority_fields().items():
        if type(payload[k]) is not type(expected) or payload[k] != expected:
            return False

    arch = payload["architecture_mode"]
    if type(arch) is not str or arch not in VALID_ARCHITECTURE_MODES:
        return False

    params = payload["parameters"]
    if not _verify_parameters(params, architecture_mode=arch):
        return False

    pbs_spec = payload["pbs_bundle_spec"]
    if not verify_unsigned_sequential_3tx_pbs_bundle_spec(pbs_spec):
        return False

    prov = payload["provenance"]
    if not _verify_provenance(prov, architecture_mode=arch, params=params, pbs_spec=pbs_spec):
        return False

    ledger = payload["disjointness_ledger"]
    if not verify_5pool_disjointness_ledger(ledger) or ledger["architecture_mode"] != arch:
        return False

    bribe_alloc = payload["bribe_allocation"]
    if not verify_bribe_allocation_3tx(bribe_alloc):
        return False
    if (
        bribe_alloc["policy"] != params["bribe_policy"]
        or bribe_alloc["bribe_share_bps"] != params["bribe_share_bps"]
    ):
        return False

    # Verify bribe_policy_comparison against recomputed proportional & reverse waterfall.
    bribe_cmp = payload["bribe_policy_comparison"]
    if not isinstance(bribe_cmp, Mapping) or set(bribe_cmp.keys()) != _BRIBE_COMPARISON_KEYS:
        return False
    try:
        exp_cmp = compare_tri_3tx_bribe_policies(
            tx1_net_before_bribe_wei=bribe_alloc["tx1_net_before_bribe_wei"],
            tx2_net_before_bribe_wei=bribe_alloc["tx2_net_before_bribe_wei"],
            tx3_net_before_bribe_wei=bribe_alloc["tx3_net_before_bribe_wei"],
            bribe_share_bps=bribe_alloc["bribe_share_bps"],
        )
    except ValueError, TypeError, RuntimeError:
        return False
    for key in _BRIBE_COMPARISON_KEYS:
        if type(bribe_cmp[key]) is not int or bribe_cmp[key] != exp_cmp[key]:
            return False

    legs = payload["legs"]
    if not _verify_legs(
        legs,
        architecture_mode=arch,
        prov=prov,
        params=params,
        ledger=ledger,
        bribe_alloc=bribe_alloc,
    ):
        return False

    fluid_model = payload["fluid_first_hop_model"]
    if not _verify_fluid_model(
        fluid_model,
        architecture_mode=arch,
        params=params,
        tx3_leg=legs[2],
    ):
        return False

    # Cross-check pbs_bundle_spec against provenance, parameters, legs, and bribe_allocation.
    if (
        pbs_spec["architecture_mode"] != arch
        or pbs_spec["state_block_number"] != prov["state_block_number"]
        or pbs_spec["target_block_number"] != prov["target_block_number"]
        or pbs_spec["timestamp"] != prov["reference_timestamp"]
        or pbs_spec["base_nonce"] != params["base_nonce"]
        or pbs_spec["builder_targets"] != params["builder_targets"]
        or pbs_spec["bribe_policy"] != bribe_alloc["policy"]
        or pbs_spec["tx1_bribe_wei"] != bribe_alloc["tx1_bribe_wei"]
        or pbs_spec["tx2_bribe_wei"] != bribe_alloc["tx2_bribe_wei"]
        or pbs_spec["tx3_bribe_wei"] != bribe_alloc["tx3_bribe_wei"]
        or pbs_spec["total_policy_bribe_wei"] != bribe_alloc["total_policy_bribe_wei"]
        or pbs_spec["final_tx3_bribe_share_bps"] != bribe_alloc["final_tx3_bribe_share_bps"]
        or pbs_spec["tx1_intent_sha256"] != legs[0]["intent_sha256"]
        or pbs_spec["tx2_intent_sha256"] != legs[1]["intent_sha256"]
        or pbs_spec["tx3_intent_sha256"] != legs[2]["intent_sha256"]
        or pbs_spec["tx1_placeholder_hash"] != legs[0]["placeholder_hash"]
        or pbs_spec["tx2_placeholder_hash"] != legs[1]["placeholder_hash"]
        or pbs_spec["tx3_placeholder_hash"] != legs[2]["placeholder_hash"]
    ):
        return False

    # Verify summary section against exact recomputed values.
    summary = payload["summary"]
    if not isinstance(summary, Mapping) or set(summary.keys()) != _SUMMARY_KEYS:
        return False

    total_reth = sum(leg["reth_burned_wei"] for leg in legs)
    total_eth_in = sum(leg["eth_in_wei"] for leg in legs)
    combined_redeemed = sum(leg["eth_redeemed_wei"] for leg in legs)
    eval_redeemed = (total_reth * prov["effective_exchange_rate_wad"]) // WAD
    exp_dust = eval_redeemed - combined_redeemed
    combined_gross = sum(leg["gross_profit_wei"] for leg in legs)
    total_gas_cost = sum(leg["gas_cost_wei"] for leg in legs)
    exp_fluid_gain = (
        None if fluid_model is None else fluid_model["fluid_disjoint_net_gain_vs_shared_wei"]
    )
    return not (
        summary["architecture_mode"] != arch
        or summary["bribe_policy"] != bribe_alloc["policy"]
        or type(summary["tx_count"]) is not int
        or summary["tx_count"] != 3
        or summary["unique_pool_count"] != ledger["unique_pool_count"]
        or summary["pool_overlap_count"] != ledger["pool_overlap_count"]
        or summary["all_legs_pool_disjoint"] is not ledger["all_legs_pool_disjoint"]
        or summary["sequential_depletion_accounted"] is not True
        or type(summary["self_bid_collisions_admitted"]) is not int
        or summary["self_bid_collisions_admitted"] != 0
        or type(summary["total_reth_burned_wei"]) is not int
        or summary["total_reth_burned_wei"] != total_reth
        or type(summary["total_eth_in_wei"]) is not int
        or summary["total_eth_in_wei"] != total_eth_in
        or type(summary["combined_eth_redeemed_wei"]) is not int
        or summary["combined_eth_redeemed_wei"] != combined_redeemed
        or type(summary["eval_aggregate_rounding_dust_wei"]) is not int
        or summary["eval_aggregate_rounding_dust_wei"] != exp_dust
        or type(summary["combined_gross_profit_wei"]) is not int
        or summary["combined_gross_profit_wei"] != combined_gross
        or type(summary["total_gas_used"]) is not int
        or summary["total_gas_used"] != params["total_gas_used"]
        or type(summary["total_gas_cost_wei"]) is not int
        or summary["total_gas_cost_wei"] != total_gas_cost
        or type(summary["combined_net_before_bribe_wei"]) is not int
        or summary["combined_net_before_bribe_wei"] != bribe_alloc["combined_net_before_bribe_wei"]
        or type(summary["total_policy_bribe_wei"]) is not int
        or summary["total_policy_bribe_wei"] != bribe_alloc["total_policy_bribe_wei"]
        or type(summary["combined_net_profit_after_bribe_wei"]) is not int
        or summary["combined_net_profit_after_bribe_wei"]
        != bribe_alloc["combined_net_profit_after_bribe_wei"]
        or type(summary["final_tx3_bribe_share_bps"]) is not int
        or summary["final_tx3_bribe_share_bps"] != bribe_alloc["final_tx3_bribe_share_bps"]
        or type(summary["bribe_concentration_lift_bps"]) is not int
        or summary["bribe_concentration_lift_bps"] != bribe_cmp["bribe_concentration_lift_bps"]
        or type(summary["builder_count"]) is not int
        or summary["builder_count"] != len(params["builder_targets"])
        or not _is_nonneg_int(summary["shared_first_hop_marginal_slippage_wei"])
        or (
            fluid_model is not None
            and summary["shared_first_hop_marginal_slippage_wei"]
            != fluid_model["shared_ekubo_marginal_slippage_wei"]
        )
        or summary["fluid_disjoint_net_gain_vs_shared_wei"] != exp_fluid_gain
    )


# ---------------------------------------------------------------------------
# Zero-Float Pure-Integer Markdown Renderer
# ---------------------------------------------------------------------------


def _fmt_scaled_int(value: int, *, scale_decimals: int, frac_digits: int) -> str:
    sign = "-" if value < 0 else ""
    abs_val = -value if value < 0 else value
    if frac_digits <= scale_decimals:
        divisor = 10 ** (scale_decimals - frac_digits)
        scaled = abs_val // divisor
    else:
        scaled = abs_val * (10 ** (frac_digits - scale_decimals))
    whole_div = 10**frac_digits
    whole = scaled // whole_div
    frac = scaled % whole_div
    if frac_digits == 0:
        return f"{sign}{whole:,}"
    return f"{sign}{whole:,}.{frac:0{frac_digits}d}"


def _fmt_eth(wei: int) -> str:
    return f"{_fmt_scaled_int(wei, scale_decimals=18, frac_digits=6)} ETH"


def _fmt_reth(wei: int) -> str:
    return f"{_fmt_scaled_int(wei, scale_decimals=18, frac_digits=6)} rETH"


def _fmt_gwei(wei: int) -> str:
    return f"{_fmt_scaled_int(wei, scale_decimals=9, frac_digits=4)} Gwei"


def _fmt_bps(bps: int) -> str:
    pct = _fmt_scaled_int(bps, scale_decimals=2, frac_digits=2)
    return f"{bps:,} bps ({pct}%)"


def render_tri_deep_3tx_shadow_bundle_markdown(report: Mapping[str, Any]) -> str:
    """Render a zero-float Markdown report from a verified 3-tx PBS shadow bundle report."""
    if not verify_tri_deep_3tx_shadow_bundle_report(report):
        raise ValueError("refusing to render unverified or tampered 3-tx shadow bundle report")

    arch = str(report["architecture_mode"])
    prov = report["provenance"]
    params = report["parameters"]
    ledger = report["disjointness_ledger"]
    bribe = report["bribe_allocation"]
    cmp_doc = report["bribe_policy_comparison"]
    pbs = report["pbs_bundle_spec"]
    summary = report["summary"]
    fluid_model = report["fluid_first_hop_model"]

    lines: list[str] = [
        "# Wave 64 Track 3 — 3-Tx Non-Splitting Sequential PBS Shadow Bundle Spec",
        "",
        f"- **Schema**: `{report['schema']}`",
        f"- **Report SHA-256**: `{report['report_sha256']}`",
        f"- **PBS Spec SHA-256**: `{pbs['spec_sha256']}`",
        f"- **Architecture Mode**: `{arch}`",
        f"- **Bribe Policy**: `{bribe['policy']}` (`{bribe['bribe_share_bps']}` bps)",
        (
            f"- **Surge / Base Fee**: `{_fmt_eth(params['surge_deposit_eth_wei'])}` "
            f"(`{params['surge_id']}`) @ `{_fmt_gwei(params['base_fee_wei'])}`"
        ),
        (
            f"- **Blocks**: state `{prov['state_block_number']:,}` -> target "
            f"`{prov['target_block_number']:,}` "
            f"(`same_block_all_inputs={prov['same_block_all_inputs']}`)"
        ),
        (
            f"- **Non-Authority Locks**: `shadow_only={report['shadow_only']}`, "
            f"`observation_only={report['observation_only']}`, "
            f"`unsigned_only={report['unsigned_only']}`, "
            f"`raw_signed_tx_present={report['raw_signed_tx_present']}`, "
            f"`broadcast_attempted={report['broadcast_attempted']}`, "
            f"`rpc_cost_usd_micros={report['rpc_cost_usd_micros']}`, "
            f"`execution_eligible={report['execution_eligible']}`, "
            f"`release_permitted={report['release_permitted']}`, "
            f"`promotion_evaluated={report['promotion_evaluated']}`, "
            f"`counts_toward_direct_5bps_gate={report['counts_toward_direct_5bps_gate']}`"
        ),
        "",
    ]

    if prov["cross_block_caveat_required"]:
        lines.extend(
            [
                (
                    "> **Cross-Block Provenance Caveat**: Pinned offline inputs span distinct "
                    f"blocks (CL `{prov['cl_probe_block_number']:,}`, "
                    f"wstETH `{prov['wsteth_pools_block_number']:,}`, "
                    f"Curve `{prov['curve_venues_block_number']:,}`, "
                    f"Fluid `{prov['fluid_probe_block_number']}`)."
                ),
                "",
            ]
        )

    lines.extend(
        [
            "## 1. 5-Pool Disjointness Ledger & Anti-Self-Bid Audit",
            "",
            f"- **Total Pool Slots**: `{ledger['total_pool_slots']}`",
            f"- **Unique Pools**: `{ledger['unique_pool_count']}`",
            f"- **Pool Overlap Count**: `{ledger['pool_overlap_count']}`",
            f"- **All Legs Pool Disjoint**: `{ledger['all_legs_pool_disjoint']}`",
            f"- **Shared Pools**: `{ledger['shared_pools']}`",
            f"- **Sequential Depletion Accounted**: `{ledger['sequential_depletion_accounted']}`",
            f"- **Self-Bid Collisions Admitted**: `{ledger['self_bid_collisions_admitted']}`",
            "",
            "| Tx | Leg | Pools | Anti-Self-Bid Action | Conflicting Pools |",
            "| --- | --- | --- | --- | --- |",
        ]
    )
    for item in ledger["tx_pool_assignments"]:
        pools_str = ", ".join(f"`{k}`" for k in item["pool_keys"])
        conflicts = ", ".join(f"`{c}`" for c in item["conflicting_pool_keys"]) or "none"
        lines.append(
            f"| `{item['tx_label']}` | `{item['leg_key']}` | {pools_str} | "
            f"`{item['anti_self_bid_action']}` (`{item['anti_self_bid_reason']}`) | {conflicts} |"
        )

    lines.extend(
        [
            "",
            "## 2. Per-Leg 3-Tx Execution & Solvency Breakdown",
            "",
            (
                "| Tx | Nonce | Leg | rETH Burned | ETH In | Gas | "
                "Net Pre-Bribe | Bribe | Net Post-Bribe |"
            ),
            "| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    lines.extend(
        f"| `{leg['tx_label']}` | `{leg['nonce']}` | `{leg['leg_key']}` | "
        f"`{_fmt_reth(leg['reth_burned_wei'])}` | `{_fmt_eth(leg['eth_in_wei'])}` | "
        f"`{leg['gas_used']:,}` | `{_fmt_eth(leg['net_before_bribe_wei'])}` | "
        f"`{_fmt_eth(leg['bribe_wei'])}` | `{_fmt_eth(leg['net_profit_after_bribe_wei'])}` |"
        for leg in report["legs"]
    )
    lines.append(
        f"| **Total** | `0..2` | `3-tx` | "
        f"`{_fmt_reth(summary['total_reth_burned_wei'])}` | "
        f"`{_fmt_eth(summary['total_eth_in_wei'])}` | "
        f"`{summary['total_gas_used']:,}` | "
        f"`{_fmt_eth(summary['combined_net_before_bribe_wei'])}` | "
        f"`{_fmt_eth(summary['total_policy_bribe_wei'])}` | "
        f"`{_fmt_eth(summary['combined_net_profit_after_bribe_wei'])}` |"
    )

    lines.extend(
        [
            "",
            "## 3. Bribe Policy Comparison & Final-Tx Concentration Lift",
            "",
            f"- **Conservation Drift**: `{bribe['conservation_drift_wei']} wei` (exact 0-wei)",
            f"- **All Txs Solvent After Bribe**: `{bribe['all_txs_solvent_after_bribe']}`",
            (
                "- **Bribe Concentration Lift (`reverse_waterfall - proportional`)**: "
                f"`+{_fmt_bps(cmp_doc['bribe_concentration_lift_bps'])}` "
                f"(`+{_fmt_eth(cmp_doc['reverse_waterfall_tx3_bribe_delta_wei'])}` "
                "shifted onto `tx3`)"
            ),
            "",
            "| Policy | tx1 Bribe | tx2 Bribe | tx3 Bribe | Final tx3 Share |",
            "| --- | ---: | ---: | ---: | ---: |",
            (
                "| `proportional_net_profit` | "
                f"`{_fmt_eth(cmp_doc['proportional_tx1_bribe_wei'])}` | "
                f"`{_fmt_eth(cmp_doc['proportional_tx2_bribe_wei'])}` | "
                f"`{_fmt_eth(cmp_doc['proportional_tx3_bribe_wei'])}` | "
                f"`{_fmt_bps(cmp_doc['proportional_tx3_share_bps'])}` |"
            ),
            (
                "| `reverse_waterfall_final_tx` | "
                f"`{_fmt_eth(cmp_doc['reverse_waterfall_tx1_bribe_wei'])}` | "
                f"`{_fmt_eth(cmp_doc['reverse_waterfall_tx2_bribe_wei'])}` | "
                f"`{_fmt_eth(cmp_doc['reverse_waterfall_tx3_bribe_wei'])}` | "
                f"`{_fmt_bps(cmp_doc['reverse_waterfall_tx3_share_bps'])}` |"
            ),
        ]
    )

    if fluid_model is not None:
        fluid_tx3_fmt = _fmt_eth(fluid_model["fluid_disjoint_tx3_eth_in_wei"])
        shared_tx3_fmt = _fmt_eth(fluid_model["shared_ekubo_tx3_eth_in_wei"])
        lines.extend(
            [
                "",
                "## 4. Conservative Fluid DEX Pool #1 First-Hop Impact",
                "",
                f"- **Fluid Pool**: `{fluid_model['pool_key']}` (`{fluid_model['pool_address']}`)",
                (
                    f"- **Interpolation**: `{fluid_model['interpolation_mode']}` "
                    f"(`extrapolation_permitted={fluid_model['extrapolation_permitted']}`)"
                ),
                (
                    f"- **Fluid-Disjoint tx3 ETH In**: `{fluid_tx3_fmt}` "
                    f"vs Shared Ekubo `{shared_tx3_fmt}`"
                ),
                (
                    "- **First-Hop ETH Savings vs Shared**: "
                    f"`{_fmt_eth(fluid_model['tx3_first_hop_eth_savings_vs_shared_wei'])}`"
                ),
                (
                    f"- **Fluid Extra Gas Cost (`+{fluid_model['fluid_vs_ekubo_gas_delta']:,}` "
                    f"gas)**: `{_fmt_eth(fluid_model['fluid_extra_gas_cost_wei'])}`"
                ),
                (
                    "- **Net Fluid-Disjoint Gain vs Shared**: "
                    f"`{_fmt_eth(fluid_model['fluid_disjoint_net_gain_vs_shared_wei'])}`"
                ),
            ]
        )

    refund = pbs["refund_recipient_alignment"]
    section_num = 5 if fluid_model is not None else 4
    lines.extend(
        [
            "",
            f"## {section_num}. Non-Splitting 3-Tx PBS Builder Specification",
            "",
            (
                f"- **Non-Splitting Locks**: `tx_count={pbs['tx_count']}`, "
                "`revertingTxHashes=[]`, `droppingTxHashes=[]`, "
                "`canRevert=[False, False, False]`, "
                f"`strict_sequential_nonces={pbs['strict_sequential_nonces']}` "
                f"(`{pbs['tx_nonces']}`)"
            ),
            (
                f"- **Refund Alignment**: Titan `refundIndex={refund['refundIndex']}`, "
                f"Beaverbuild `refundTxHashes=['{refund['refundTxHashes'][0]}']` "
                f"(`{refund['alignment_status']}`)"
            ),
            "",
            "| Builder | Protocol | Endpoint | Non-Splitting | Refund Target |",
            "| --- | --- | --- | --- | --- |",
        ]
    )
    for builder in pbs["builder_targets"]:
        bp = pbs["builder_previews"][builder]
        if builder == "titan":
            refund_col = f"`refundIndex={bp['refundIndex']}`"
        elif builder == "beaverbuild":
            refund_col = f"`refundTxHashes=[{bp['refundTxHashes'][0][:14]}...]`"
        else:
            refund_col = "`canRevert=[False, False, False]`"
        lines.append(
            f"| `{builder}` | `{bp['protocol']}` | `{bp['rpc_url']}` | "
            f"`rev=[] drop=[]` | {refund_col} |"
        )
    lines.append("")
    return "\n".join(lines)


__all__ = [
    "BRIBE_POLICY_PROPORTIONAL",
    "BRIBE_POLICY_REVERSE_WATERFALL",
    "CANONICAL_3TX_PBS_BUILDERS",
    "CANONICAL_3TX_PBS_BUILDER_SET",
    "CHAIN_ID",
    "DEFAULT_BRIBE_POLICY",
    "DEFAULT_BRIBE_SHARE_BPS",
    "DISCLAIMER",
    "FINAL_TX_REFUND_INDEX",
    "FLUID_DISJOINT_3TX_POOL_KEYS",
    "FLUID_INTERPOLATION_MODE",
    "GWEI",
    "MAX_BASE_NONCE",
    "MODE_TRI_DEEP_FLUID_DISJOINT_3TX",
    "MODE_TRI_DEEP_SHARED_EKUBO_3TX",
    "POOL_KEY_CURVE_WSTETH_RETH_CRYPTO",
    "POOL_KEY_EKUBO_ETH_RETH",
    "POOL_KEY_EKUBO_ETH_WSTETH",
    "POOL_KEY_FLUID_WSTETH_ETH_DEX1",
    "POOL_KEY_UNIV4_WSTETH_RETH",
    "REFUND_ALIGNMENT_DISTRIBUTED_3TX",
    "REFUND_ALIGNMENT_FULLY_CONCENTRATED_TX3",
    "REFUND_ALIGNMENT_TAIL_SPILL_TX3_TX2",
    "REFUND_ALIGNMENT_ZERO_BRIBE",
    "SEQUENTIAL_3TX_LABELS",
    "SEQUENTIAL_3TX_NONCE_OFFSETS",
    "SHADOW_BUNDLE_3TX_SCHEMA",
    "SHARED_EKUBO_3TX_POOL_KEYS",
    "TIMESTAMP_SOURCE_EXPLICIT",
    "TIMESTAMP_SOURCE_FLUID_HEADER",
    "TIMESTAMP_SOURCE_SYNTHETIC_BLOCK",
    "TOTAL_POOL_SLOTS_3TX",
    "TX_ORDER_FLUID_DISJOINT_3TX",
    "TX_ORDER_SHARED_EKUBO_3TX",
    "UINT64_MAX",
    "UNSIGNED_SEQUENTIAL_3TX_PBS_SPEC_SCHEMA",
    "VALID_ARCHITECTURE_MODES",
    "VALID_BRIBE_POLICIES",
    "VALID_TIMESTAMP_SOURCES",
    "WAD",
    "BribeAllocation3Tx",
    "UnsignedSequential3TxPbsBundleSpec",
    "allocate_tri_3tx_bribe",
    "build_5pool_disjointness_ledger",
    "build_tri_deep_3tx_shadow_bundle_from_eval",
    "build_unsigned_sequential_3tx_pbs_bundle_spec",
    "compare_tri_3tx_bribe_policies",
    "compute_bundle_binding_sha256",
    "derive_unsigned_tx_placeholder_hash",
    "quote_fluid_first_hop_conservative_eth_in_wei",
    "render_tri_deep_3tx_shadow_bundle_markdown",
    "verify_5pool_disjointness_ledger",
    "verify_bribe_allocation_3tx",
    "verify_tri_deep_3tx_shadow_bundle_report",
    "verify_unsigned_sequential_3tx_pbs_bundle_spec",
]
