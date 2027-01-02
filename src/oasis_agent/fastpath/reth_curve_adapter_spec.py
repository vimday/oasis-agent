"""Pre-Contract Formal EIP-170 Bytecode Audit, Packed Calldata Codec & Monitor-Gated Readiness.

Read-only, 100% pure-integer pre-contract engineering specification and verification module for
evaluating a ``curve_wsteth_reth_crypto`` (``0x2570f1bd5d2735314fc102eb12fc1afe9e6e7193``)
second-leg adapter on ``OasisAtomicRethBurnExecutor`` BEFORE modifying any Solidity contract.

Core capabilities (``schema = "oasis.reth-curve-adapter-eip170-audit.v1"``):

1. **Read-Only Foundry Artifact Bytecode Measurement**
   (``measure_executor_bytecode_from_artifact``):
   - Reads an existing Foundry compiled JSON artifact (default
     ``contracts/out/OasisAtomicRethBurnExecutor.sol/OasisAtomicRethBurnExecutor.json``) or an
     in-memory mapping fixture without compiling or mutating any contract.
   - Strictly validates ``deployedBytecode.object`` and ``bytecode.object`` hex encoding (rejecting
     empty payloads, odd-length hex, non-hex characters, and unlinked library references).
   - Computes exact EIP-170 runtime size & margin (``24,576 B`` limit), EIP-3860 initcode size &
     margin (``49,152 B`` limit), and cryptographic runtime/creation identities (``keccak256`` and
     ``sha256``), with ``contract_modified`` permanently locked to ``False``.

2. **Exact Zero-ABI-Overhead Packed Calldata Codec for ``ekubo_wsteth_curve_2hop``**
   (``encode_packed_ekubo_wsteth_curve_calldata`` /
   ``decode_packed_ekubo_wsteth_curve_calldata``):
   - Fixed-width ``146 B`` raw packed wire layout (saving ``210 B`` vs ``356 B`` standard ABI
     encoding and ``18 B`` tighter than the incumbent ``164 B`` packed two-hop entrypoint):
     ``[0..4)`` unique non-colliding 4-byte selector (``0xbb890557``),
     ``[4..36)`` hookless concentrated ``ekubo_pool_config`` (``bytes32``),
     ``[36..56)`` pinned ``curve_pool_address`` (``0x2570f1bd5d2735314fc102eb12fc1afe9e6e7193``),
     ``[56..57)`` ``i_index = 0`` (``wstETH``),
     ``[57..58)`` ``j_index = 1`` (``rETH``),
     ``[58..74)`` ``eth_flash_in_wei`` (``uint128``),
     ``[74..90)`` ``min_wsteth_out_wei`` (``uint128``),
     ``[90..106)`` ``min_reth_out_wei`` (``uint128``),
     ``[106..122)`` ``reth_burn_wei`` (``uint128``),
     ``[122..130)`` ``coinbase_bribe_wei`` (``uint64``),
     ``[130..138)`` ``deadline`` (``uint64``),
     ``[138..146)`` ``min_profit_wei`` (``uint64``).
   - Computes exact ``calldata_zero_bytes``, ``calldata_non_zero_bytes``, EIP-2028 calldata gas
     (``4 * zero + 16 * non_zero``), and EIP-7623 Pectra/Osaka calldata gas floor
     (``10 * (zero + 4 * non_zero)`` plus ``21,000`` tx base gas).

3. **Component-Level EIP-170 Bytecode Budget & Monitor-Gated Readiness Verdict**:
   - Sums 7 structured pure-integer bytecode components (capped ``<= 1,200 B``), computes
     ``projected_runtime_bytes``, ``projected_remaining_margin_bytes``, and
     ``fits_within_eip170_safely = (projected_remaining_margin_bytes >= safe_margin_floor_bytes)``
     (default floor ``1,024 B``).
   - Optionally ingests a fail-closed verified ``oasis.reth-tri-deep-fluid-disjoint-monitor.v1``
     report via ``verify_reth_tri_deep_fluid_monitor_report`` to emit the deterministic
     ``contract_prototype_readiness`` verdict:
     ``ready_for_isolated_anvil_prototype``, ``defer_to_companion_tx3_design``, or
     ``hold_pending_multiblock_evidence``.
   - Exposes fail-closed ``verify_reth_curve_adapter_eip170_audit_report`` and zero-float Markdown
     renderer ``render_reth_curve_adapter_eip170_audit_markdown``.

Hard safety invariants:
- ZERO contract modifications (``contract_modified: False``), ZERO compilation, ZERO RPC
  (``rpc_requests_used: 0``, ``rpc_cost_usd_micros: 0``), ZERO private keys, ZERO signing, ZERO
  broadcasts, ZERO ``.env`` reads.
- 100% pure Python ``int`` arithmetic and verification (ZERO ``float``, ZERO ``assert``, ZERO
  true-division).
- Permanently locked non-authority flags everywhere:
  ``shadow_only: True``, ``observation_only: True``, ``execution_eligible: False``,
  ``release_permitted: False``, ``promotion_evaluated: False``,
  ``counts_toward_direct_5bps_gate: False``.
"""

import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from eth_hash.auto import keccak

from oasis_agent.fastpath.burn_competition import MAINNET_CHAIN_ID
from oasis_agent.fastpath.pbs_bundle import (
    ATOMIC_EKUBO_PACKED_1D_SIGNATURE,
    ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
    ATOMIC_EKUBO_PACKED_SIGNATURE,
    ATOMIC_WSTETH_TWO_HOP_PACKED1_SIGNATURE,
    ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
    ATOMIC_WSTETH_TWO_HOP_PACKED_SIGNATURE,
    INVENTORY_PACKED_0D_SIGNATURE,
    INVENTORY_PACKED_1D_SIGNATURE,
    INVENTORY_PACKED_2D_SIGNATURE,
    WSTETH_TWO_HOP_FUNCTION_SIGNATURE,
)
from oasis_agent.fastpath.reth_curve_venues import (
    CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
    RETH_ADDRESS,
    WSTETH_ADDRESS,
)
from oasis_agent.fastpath.reth_saturn_unlock_calendar import strict_json_loads
from oasis_agent.fastpath.reth_tri_deep_fluid_disjoint import (
    EIP170_MAX_CONTRACT_BYTES,
    ESTIMATED_CURVE_ADAPTER_BYTES,
    MONOLITHIC_SAFE_MARGIN_FLOOR_BYTES,
)
from oasis_agent.fastpath.reth_tri_deep_fluid_monitor import (
    REC_HOLD_DUAL_DEEP_2TX_INCUMBENT,
    REC_INSUFFICIENT_SAMPLES_CONTINUE_SHADOW,
    REC_PRIORITIZE_COMPANION_TX3_FLUID_CURVE_EXECUTOR,
    REC_PRIORITIZE_MONOLITHIC_CURVE_ONLY_FIRST,
    TRI_DEEP_FLUID_MONITOR_SCHEMA,
    VALID_MONITOR_CAPTURE_MODES,
    VALID_ROLLING_RECOMMENDATIONS,
    verify_reth_tri_deep_fluid_monitor_report,
)
from oasis_agent.fastpath.reth_wsteth_quoter import (
    EKUBO_ETH_WSTETH_POOL_CONFIG,
)
from oasis_agent.models.common import canonical_json, normalize_address, sha256_hex

RETH_CURVE_ADAPTER_EIP170_AUDIT_SCHEMA: Final[str] = "oasis.reth-curve-adapter-eip170-audit.v1"

DISCLAIMER: Final[str] = (
    "Read-only pre-contract EIP-170/EIP-3860 bytecode audit, packed calldata codec specification, "
    "and monitor-gated readiness proof for curve_wsteth_reth_crypto second-leg adapter only. "
    "Zero Solidity edits (contract_modified: False), zero compilation, zero RPC "
    "(rpc_requests_used: 0, rpc_cost_usd_micros: 0), zero private keys, zero signing, zero "
    "broadcasts, and strictly excluded from the direct-pool 5 bps release gate."
)

# Canonical contract & artifact identity.
INCUMBENT_EXECUTOR_CONTRACT_NAME: Final[str] = "OasisAtomicRethBurnExecutor"
INCUMBENT_EXECUTOR_SOURCE_PATH: Final[str] = "contracts/src/OasisAtomicRethBurnExecutor.sol"
DEFAULT_EXECUTOR_ARTIFACT_RELPATH: Final[Path] = Path("contracts").joinpath(
    "out",
    "OasisAtomicRethBurnExecutor.sol",
    "OasisAtomicRethBurnExecutor.json",
)
MAX_ARTIFACT_FILE_BYTES: Final[int] = 32 * 1024 * 1024

# EIP-170 & EIP-3860 byte limits and bytecode safety floor.
EIP170_LIMIT_BYTES: Final[int] = EIP170_MAX_CONTRACT_BYTES  # 24_576
EIP3860_INITCODE_LIMIT_BYTES: Final[int] = 49_152
SAFE_MARGIN_FLOOR_BYTES: Final[int] = MONOLITHIC_SAFE_MARGIN_FLOOR_BYTES  # 1_024
MAX_CURVE_ADAPTER_BUDGET_BYTES: Final[int] = ESTIMATED_CURVE_ADAPTER_BYTES  # 1_200

# Default structured pure-integer component budget summing to 1,200 B.
DEFAULT_DISPATCH_AND_DECODE_BYTES: Final[int] = 220
DEFAULT_EKUBO_FIRST_HOP_REUSE_BYTES: Final[int] = 140
DEFAULT_CURVE_APPROVE_AND_EXCHANGE_BYTES: Final[int] = 360
DEFAULT_RETH_DELTA_AND_BURN_REUSE_BYTES: Final[int] = 120
DEFAULT_PROFIT_GUARD_AND_BRIBE_REUSE_BYTES: Final[int] = 80
DEFAULT_REVERT_ERROR_SELECTORS_BYTES: Final[int] = 90
DEFAULT_COMPILER_OPTIMIZER_CONTINGENCY_BYTES: Final[int] = 190

# Canonical integer bounds.
WAD: Final[int] = 10**18
BPS_SCALE: Final[int] = 10_000
UINT64_MAX: Final[int] = (1 << 64) - 1
UINT128_MAX: Final[int] = (1 << 128) - 1
EKUBO_CONCENTRATED_BIT: Final[int] = 0x8000_0000
EKUBO_TICK_SPACING_MASK: Final[int] = 0x7FFF_FFFF

# Pinned Curve wstETH/rETH CryptoSwap pool & coin indices.
CURVE_ADAPTER_MODE_NAME: Final[str] = "ekubo_wsteth_curve_2hop"
PINNED_CURVE_POOL_ADDRESS: Final[str] = CURVE_WSTETH_RETH_CRYPTO_ADDRESS
PINNED_CURVE_I_INDEX: Final[int] = 0  # wstETH
PINNED_CURVE_J_INDEX: Final[int] = 1  # rETH
PINNED_INPUT_TOKEN_ADDRESS: Final[str] = WSTETH_ADDRESS
PINNED_OUTPUT_TOKEN_ADDRESS: Final[str] = RETH_ADDRESS
CURVE_EXCHANGE_UINT256_SIGNATURE: Final[str] = "exchange(uint256,uint256,uint256,uint256)"
CURVE_EXCHANGE_UINT256_SELECTOR: Final[bytes] = keccak(
    CURVE_EXCHANGE_UINT256_SIGNATURE.encode("ascii")
)[:4]
CURVE_EXCHANGE_UINT256_SELECTOR_HEX: Final[str] = "0x" + CURVE_EXCHANGE_UINT256_SELECTOR.hex()

# Zero-ABI-overhead fixed-width packed calldata codec specification (146 B exact).
ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SIGNATURE: Final[str] = (
    "executeAtomicBurnEkuboWstethCurvePacked("
    "bytes32,address,uint8,uint8,uint128,uint128,uint128,uint128,uint64,uint64,uint64)"
)
ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR: Final[bytes] = keccak(
    ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SIGNATURE.encode("ascii")
)[:4]
ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR_HEX: Final[str] = (
    "0x" + ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR.hex()
)
ATOMIC_EKUBO_WSTETH_CURVE_PACKED_CALLDATA_BYTES: Final[int] = 146
STANDARD_ABI_EKUBO_WSTETH_CURVE_CALLDATA_BYTES: Final[int] = 356  # 4 + 11 * 32
CALLDATA_BYTES_SAVED_VS_STANDARD_ABI: Final[int] = (
    STANDARD_ABI_EKUBO_WSTETH_CURVE_CALLDATA_BYTES - ATOMIC_EKUBO_WSTETH_CURVE_PACKED_CALLDATA_BYTES
)  # 210

# Exact EIP-2028 & EIP-7623 (Pectra/Osaka) calldata gas parameters.
EIP2028_ZERO_BYTE_GAS: Final[int] = 4
EIP2028_NON_ZERO_BYTE_GAS: Final[int] = 16
EIP7623_TX_BASE_GAS: Final[int] = 21_000
EIP7623_ZERO_BYTE_TOKENS: Final[int] = 1
EIP7623_NON_ZERO_BYTE_TOKENS: Final[int] = 4
EIP7623_STANDARD_TOKEN_COST: Final[int] = 4
EIP7623_FLOOR_TOKEN_COST: Final[int] = 10

# Canonical default packed calldata sample vector (28 ETH flash input).
DEFAULT_SAMPLE_ETH_FLASH_IN_WEI: Final[int] = 28 * WAD
DEFAULT_SAMPLE_MIN_WSTETH_OUT_WEI: Final[int] = 22_700_000_000_000_000_000
DEFAULT_SAMPLE_MIN_RETH_OUT_WEI: Final[int] = 23_600_000_000_000_000_000
DEFAULT_SAMPLE_RETH_BURN_WEI: Final[int] = 23_600_000_000_000_000_000
DEFAULT_SAMPLE_COINBASE_BRIBE_WEI: Final[int] = 10_000_000_000_000_000
DEFAULT_SAMPLE_DEADLINE: Final[int] = 1_800_000_000
DEFAULT_SAMPLE_MIN_PROFIT_WEI: Final[int] = 1_000_000_000_000_000

# Monitor-gated prototype readiness outcomes & threshold.
MIN_MONITOR_SAME_BLOCK_SAMPLES: Final[int] = 3
READINESS_READY_FOR_ISOLATED_ANVIL_PROTOTYPE: Final[str] = "ready_for_isolated_anvil_prototype"
READINESS_DEFER_TO_COMPANION_TX3_DESIGN: Final[str] = "defer_to_companion_tx3_design"
READINESS_HOLD_PENDING_MULTIBLOCK_EVIDENCE: Final[str] = "hold_pending_multiblock_evidence"
VALID_CONTRACT_PROTOTYPE_READINESS: Final[frozenset[str]] = frozenset(
    {
        READINESS_READY_FOR_ISOLATED_ANVIL_PROTOTYPE,
        READINESS_DEFER_TO_COMPANION_TX3_DESIGN,
        READINESS_HOLD_PENDING_MULTIBLOCK_EVIDENCE,
    }
)

REASON_READY_EIP170_AND_MONOLITHIC_CONSENSUS: Final[str] = (
    "eip170_safe_headroom_and_multiblock_monolithic_curve_consensus"
)
REASON_DEFER_EIP170_MARGIN_BREACHED: Final[str] = "eip170_safe_margin_floor_breached"
REASON_DEFER_MONITOR_RECOMMENDS_COMPANION_TX3: Final[str] = (
    "monitor_recommends_companion_tx3_fluid_curve_executor"
)
REASON_HOLD_MONITOR_ABSENT: Final[str] = "monitor_report_absent"
REASON_HOLD_MONITOR_SAME_BLOCK_SAMPLES_BELOW_FLOOR: Final[str] = (
    "monitor_same_block_sample_count_below_minimum_floor"
)
REASON_HOLD_MONITOR_INSUFFICIENT_SAMPLES: Final[str] = (
    "monitor_recommends_insufficient_samples_continue_shadow"
)
REASON_HOLD_MONITOR_KEEP_INCUMBENT: Final[str] = "monitor_recommends_hold_dual_deep_2tx_incumbent"

VALID_READINESS_REASONS: Final[frozenset[str]] = frozenset(
    {
        REASON_READY_EIP170_AND_MONOLITHIC_CONSENSUS,
        REASON_DEFER_EIP170_MARGIN_BREACHED,
        REASON_DEFER_MONITOR_RECOMMENDS_COMPANION_TX3,
        REASON_HOLD_MONITOR_ABSENT,
        REASON_HOLD_MONITOR_SAME_BLOCK_SAMPLES_BELOW_FLOOR,
        REASON_HOLD_MONITOR_INSUFFICIENT_SAMPLES,
        REASON_HOLD_MONITOR_KEEP_INCUMBENT,
    }
)

# Complete registry of all existing selectors in OasisAtomicRethBurnExecutor.sol (incl. Ownable2Step
# inherited selectors and public state/immutable/constant getters) + pbs_bundle.py packed selectors.
EXISTING_EXECUTOR_AND_PBS_SIGNATURES: Final[tuple[str, ...]] = (
    # Ownable / Ownable2Step
    "owner()",
    "pendingOwner()",
    "transferOwnership(address)",
    "acceptOwnership()",
    "renounceOwnership()",
    # Public constants, immutables, and state variable getters
    "ROCKET_MINIPOOL_V3_CODEHASH()",
    "ROCKET_MINIPOOL_LEGACY_CODEHASH()",
    "ROCKET_MEGAPOOL_CODEHASH()",
    "ROCKET_NODE_DISTRIBUTOR_CODEHASH()",
    "RETH_TOKEN()",
    "EKUBO_CORE()",
    "UNIV4_POOL_MANAGER()",
    "TREASURY()",
    "REVENUE_SINK()",
    "guardian()",
    "isOperator(address)",
    "approvedMinipools(address)",
    "approvedUniV3Pools(address)",
    "approvedEkuboTwoHopPools(bytes32)",
    "approvedUniV4Pools(bytes32)",
    "approvedCurvePools(address)",
    # External view & admin
    "paused()",
    "enforceMinipoolAllowlist()",
    "allowCanonicalMinipoolCodehash()",
    "maxBribeWei()",
    "setGuardian(address)",
    "setPaused(bool)",
    "setOperator(address,bool)",
    "setApprovedMinipool(address,bool)",
    "setApprovedUniV3Pool(address,address)",
    "setApprovedEkuboTwoHopPool(address,bytes32,bool)",
    "setApprovedUniV4Pool((address,address,uint24,int24,address),bool)",
    "setApprovedCurvePool(address,address,uint8,uint8)",
    "setEnforceMinipoolAllowlist(bool)",
    "setAllowCanonicalMinipoolCodehash(bool)",
    "setMaxBribeWei(uint256)",
    # Atomic execution entrypoints (including pbs_bundle packed signatures)
    "executeAtomicBurnEkubo((uint64,bytes32,uint96,int128,uint32,uint256,uint256,uint256,address[]))",
    ATOMIC_EKUBO_PACKED_SIGNATURE,
    ATOMIC_EKUBO_PACKED_1D_SIGNATURE,
    (
        "executeAtomicBurnEkuboUniV4Split("
        "(uint64,bytes32,uint96,int128,uint32,(address,address,uint24,int24,address),"
        "int256,uint160,uint256,uint256,uint256,address[]))"
    ),
    (
        "executeAtomicBurnTriSplit("
        "(uint64,bytes32,uint96,int128,uint32,(address,address,uint24,int24,address),"
        "int256,uint160,address,uint128,uint160,uint256,uint256,uint256,uint256,address[]))"
    ),
    (
        "executeAtomicBurnUniV4UniV3Split("
        "(uint64,(address,address,uint24,int24,address),int256,uint160,address,"
        "uint128,uint160,uint256,uint256,uint256,uint256,address[]))"
    ),
    WSTETH_TWO_HOP_FUNCTION_SIGNATURE,
    ATOMIC_WSTETH_TWO_HOP_PACKED_SIGNATURE,
    ATOMIC_WSTETH_TWO_HOP_PACKED1_SIGNATURE,
    (
        "executeAtomicBurnUniV4("
        "(uint64,(address,address,uint24,int24,address),int256,uint160,"
        "uint256,uint256,uint256,address[]))"
    ),
    # Protocol callbacks
    "locked_6416899205(uint256)",
    "unlockCallback(bytes)",
    "uniswapV3SwapCallback(int256,int256,bytes)",
    # Sweeps & rescues
    "sweepProfitToRevenueSink(address,uint256)",
    "sweepEthToRevenueSink(uint256)",
    "emergencyRescueToken(address,uint256)",
    "emergencyRescueEth(uint256)",
    # OasisInventoryBurnExecutor packed entrypoints from pbs_bundle.py
    INVENTORY_PACKED_0D_SIGNATURE,
    INVENTORY_PACKED_1D_SIGNATURE,
    INVENTORY_PACKED_2D_SIGNATURE,
)

EXISTING_EXECUTOR_AND_PBS_SELECTORS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "0x" + keccak(sig.encode("ascii"))[:4].hex(): sig
        for sig in EXISTING_EXECUTOR_AND_PBS_SIGNATURES
    }
)

# Canonical 12-field zero-ABI-overhead packed wire layout (sum = 146 B).
PACKED_CALLDATA_FIELD_LAYOUT: Final[tuple[Mapping[str, Any], ...]] = (
    MappingProxyType(
        {
            "name": "selector",
            "offset_bytes": 0,
            "size_bytes": 4,
            "solidity_type": "bytes4",
            "constraint": f"fixed_{ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR_HEX}",
        }
    ),
    MappingProxyType(
        {
            "name": "ekubo_pool_config",
            "offset_bytes": 4,
            "size_bytes": 32,
            "solidity_type": "bytes32",
            "constraint": "hookless_zero_extension_concentrated_tick_spacing_positive",
        }
    ),
    MappingProxyType(
        {
            "name": "curve_pool_address",
            "offset_bytes": 36,
            "size_bytes": 20,
            "solidity_type": "address",
            "constraint": f"pinned_{PINNED_CURVE_POOL_ADDRESS}",
        }
    ),
    MappingProxyType(
        {
            "name": "i_index",
            "offset_bytes": 56,
            "size_bytes": 1,
            "solidity_type": "uint8",
            "constraint": "pinned_0_wsteth",
        }
    ),
    MappingProxyType(
        {
            "name": "j_index",
            "offset_bytes": 57,
            "size_bytes": 1,
            "solidity_type": "uint8",
            "constraint": "pinned_1_reth",
        }
    ),
    MappingProxyType(
        {
            "name": "eth_flash_in_wei",
            "offset_bytes": 58,
            "size_bytes": 16,
            "solidity_type": "uint128",
            "constraint": "positive_uint128",
        }
    ),
    MappingProxyType(
        {
            "name": "min_wsteth_out_wei",
            "offset_bytes": 74,
            "size_bytes": 16,
            "solidity_type": "uint128",
            "constraint": "positive_uint128",
        }
    ),
    MappingProxyType(
        {
            "name": "min_reth_out_wei",
            "offset_bytes": 90,
            "size_bytes": 16,
            "solidity_type": "uint128",
            "constraint": "positive_uint128",
        }
    ),
    MappingProxyType(
        {
            "name": "reth_burn_wei",
            "offset_bytes": 106,
            "size_bytes": 16,
            "solidity_type": "uint128",
            "constraint": "positive_uint128",
        }
    ),
    MappingProxyType(
        {
            "name": "coinbase_bribe_wei",
            "offset_bytes": 122,
            "size_bytes": 8,
            "solidity_type": "uint64",
            "constraint": "non_negative_uint64",
        }
    ),
    MappingProxyType(
        {
            "name": "deadline",
            "offset_bytes": 130,
            "size_bytes": 8,
            "solidity_type": "uint64",
            "constraint": "positive_uint64",
        }
    ),
    MappingProxyType(
        {
            "name": "min_profit_wei",
            "offset_bytes": 138,
            "size_bytes": 8,
            "solidity_type": "uint64",
            "constraint": "non_negative_uint64",
        }
    ),
)

_HEX_EVEN_RE: Final[re.Pattern[str]] = re.compile(r"^0x(?:[0-9a-fA-F]{2})+$")
_HEX_EVEN_LOWER_RE: Final[re.Pattern[str]] = re.compile(r"^0x(?:[0-9a-f]{2})+$")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{64}$")
_LOWER_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_SELECTOR4_LOWER_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{8}$")
_METHOD_ID_HEX_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0x)?[0-9a-fA-F]{8}$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_POS_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^[1-9][0-9]*$")

_FALSE_AUTHORITY_KEYS: Final[tuple[str, ...]] = (
    "execution_eligible",
    "release_permitted",
    "promotion_evaluated",
    "counts_toward_direct_5bps_gate",
    "contract_modified",
)
_TRUE_SHADOW_KEYS: Final[tuple[str, ...]] = (
    "shadow_only",
    "observation_only",
)

_BUDGET_COMPONENT_KEYS: Final[tuple[str, ...]] = (
    "dispatch_and_decode_bytes",
    "ekubo_first_hop_reuse_bytes",
    "curve_approve_and_exchange_bytes",
    "reth_delta_and_burn_reuse_bytes",
    "profit_guard_and_bribe_reuse_bytes",
    "revert_error_selectors_bytes",
    "compiler_optimizer_contingency_bytes",
)

_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "disclaimer",
        "contract_modified",
        "rpc_requests_used",
        "rpc_cost_usd_micros",
        *_TRUE_SHADOW_KEYS,
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
        "provenance",
        "bytecode_measurement",
        "packed_calldata_codec",
        "eip170_bytecode_budget",
        "monitor_gate",
        "readiness_decision",
        "safety_invariants",
        "report_sha256",
    }
)

_PROVENANCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "chain_id",
        "incumbent_contract_name",
        "incumbent_contract_source_path",
        "artifact_source",
        "artifact_file_sha256",
        "monitor_attached",
        "monitor_schema",
        "monitor_report_sha256",
        "monitor_binding_sha256",
        "monitor_file_sha256",
        "audit_binding_sha256",
    }
)

_BYTECODE_MEASUREMENT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "contract_name",
        "contract_modified",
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
        "artifact_method_selector_count",
    }
)

_CODEC_KEYS: Final[frozenset[str]] = frozenset(
    {
        "mode_name",
        "function_signature",
        "selector_hex",
        "selector_non_collision_verified",
        "checked_existing_selector_count",
        "pinned_curve_pool_address",
        "curve_exchange_signature",
        "curve_exchange_selector_hex",
        "pinned_i_index",
        "pinned_j_index",
        "pinned_input_token_address",
        "pinned_output_token_address",
        "packed_calldata_bytes",
        "standard_abi_calldata_bytes",
        "calldata_bytes_saved_vs_standard_abi",
        "ekubo_direct_packed_reference_bytes",
        "wsteth_two_hop_packed_reference_bytes",
        "field_layout",
        "sample_vector",
    }
)

_SAMPLE_VECTOR_KEYS: Final[frozenset[str]] = frozenset(
    {
        "ekubo_pool_config",
        "ekubo_fee_u64",
        "ekubo_tick_spacing",
        "curve_pool_address",
        "i_index",
        "j_index",
        "eth_flash_in_wei",
        "min_wsteth_out_wei",
        "min_reth_out_wei",
        "reth_burn_wei",
        "coinbase_bribe_wei",
        "deadline",
        "min_profit_wei",
        "encoded_calldata_hex",
        "encoded_calldata_sha256",
        "roundtrip_decode_exact_match",
        "calldata_bytes",
        "calldata_zero_bytes",
        "calldata_non_zero_bytes",
        "eip2028_calldata_gas",
        "eip7623_calldata_tokens",
        "eip7623_calldata_floor_gas",
        "eip7623_tx_gas_floor",
    }
)

_BUDGET_KEYS: Final[frozenset[str]] = frozenset(
    {
        *_BUDGET_COMPONENT_KEYS,
        "max_adapter_budget_bytes",
        "estimated_curve_adapter_bytes",
        "projected_runtime_bytes",
        "projected_remaining_margin_bytes",
        "safe_margin_floor_bytes",
        "margin_surplus_over_floor_bytes",
        "fits_within_eip170_safely",
        "projected_creation_bytes",
        "projected_remaining_eip3860_margin_bytes",
        "fits_within_eip3860",
    }
)

_MONITOR_GATE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "monitor_provided",
        "monitor_verified",
        "monitor_report_sha256",
        "monitor_binding_sha256",
        "monitor_capture_mode",
        "sample_count",
        "same_block_sample_count",
        "required_same_block_sample_count",
        "first_block_number",
        "last_block_number",
        "rolling_architecture_recommendation",
        "same_block_monolithic_curve_only_rate_bps",
        "same_block_companion_verdict_rate_bps",
        "same_block_ekubo_hit_tick_cap_rate_bps",
    }
)

_READINESS_DECISION_KEYS: Final[frozenset[str]] = frozenset(
    {
        "contract_prototype_readiness",
        "readiness_reason",
        "fits_within_eip170_safely",
        "monitor_meets_sample_floor",
        "monitor_recommends_monolithic_curve_only",
        "monitor_recommends_companion_tx3",
        "contract_modified",
        "rpc_cost_usd_micros",
        *_TRUE_SHADOW_KEYS,
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    }
)

_SAFETY_INVARIANTS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "zero_unrestricted_approvals",
        "exact_allowance_reset_required",
        "pinned_curve_pool_immutable_or_allowlisted",
        "strict_balance_delta_accounting",
        "strict_min_reth_and_min_profit_guards",
        "no_delegatecall",
        "no_arbitrary_call_target",
        "eip170_and_eip3860_checked",
        "contract_unmodified_verified",
        "selector_non_collision_verified",
        "packed_codec_roundtrip_verified",
        "all_non_authority_flags_locked",
    }
)


# ---------------------------------------------------------------------------
# Strict pure-integer validation & symlink-safe artifact reading helpers
# ---------------------------------------------------------------------------


def _locked_non_authority_fields() -> dict[str, Any]:
    return {
        "contract_modified": False,
        "rpc_cost_usd_micros": 0,
        "shadow_only": True,
        "observation_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _contains_float(obj: object) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, Mapping):
        return any(_contains_float(k) or _contains_float(v) for k, v in obj.items())
    if isinstance(obj, list | tuple):
        return any(_contains_float(item) for item in obj)
    return False


def _has_unlocked_nested_authority(obj: object) -> bool:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if k in _FALSE_AUTHORITY_KEYS and v is not False:
                return True
            if k in _TRUE_SHADOW_KEYS and v is not True:
                return True
            if _has_unlocked_nested_authority(v):
                return True
        return False
    if isinstance(obj, list | tuple):
        return any(_has_unlocked_nested_authority(item) for item in obj)
    return False


def _check_strict_int(
    value: object,
    name: str,
    *,
    low: int | None = None,
    high: int | None = None,
) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a strict int, got {type(value).__name__}")
    if low is not None and value < low:
        raise ValueError(f"{name} ({value}) must be >= {low}")
    if high is not None and value > high:
        raise ValueError(f"{name} ({value}) must be <= {high}")
    return value


def _check_strict_bool(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise TypeError(f"{name} must be a strict bool, got {type(value).__name__}")
    return value


def _is_sha256(value: object) -> bool:
    return type(value) is str and _SHA256_RE.fullmatch(value) is not None


def _is_opt_sha256(value: object) -> bool:
    return value is None or _is_sha256(value)


def _is_lower_hash32(value: object) -> bool:
    return type(value) is str and _LOWER_HASH32_RE.fullmatch(value) is not None


def _is_macos_system_alias(part: Path) -> bool:
    return (
        sys.platform == "darwin"
        and part.parent == Path("/")
        and part.name in {"var", "tmp"}
        and part.resolve() == Path("/private").joinpath(part.name)
    )


def _reject_symlink_ancestors(path: Path, label: str) -> None:
    for part in (path, *path.absolute().parents):
        if part.is_symlink() and not _is_macos_system_alias(part):
            raise ValueError(f"refusing symlink component in {label}: {part}")


# ---------------------------------------------------------------------------
# Subsystem 1: Read-Only Foundry Compiled Bytecode Measurement
# ---------------------------------------------------------------------------


def _decode_strict_bytecode_hex(raw_obj: object, label: str) -> bytes:
    if type(raw_obj) is not str or _HEX_EVEN_RE.fullmatch(raw_obj) is None:
        raise ValueError(
            f"{label} must be a non-empty even-length 0x-prefixed hex string without placeholders"
        )
    return bytes.fromhex(raw_obj[2:])


def _extract_artifact_method_selectors(artifact: Mapping[str, Any]) -> dict[str, str]:
    raw_methods = artifact.get("methodIdentifiers")
    if raw_methods is None:
        return {}
    if not isinstance(raw_methods, Mapping):
        raise ValueError("artifact methodIdentifiers must be a mapping when present")
    selectors: dict[str, str] = {}
    for sig, sel in raw_methods.items():
        if type(sig) is not str or not sig:
            raise ValueError("artifact methodIdentifiers keys must be non-empty strings")
        if type(sel) is not str or _METHOD_ID_HEX_RE.fullmatch(sel) is None:
            raise ValueError(f"invalid 4-byte method selector for {sig!r}: {sel!r}")
        norm = sel.lower() if sel.lower().startswith("0x") else "0x" + sel.lower()
        selectors[norm] = sig
    return selectors


def _validate_bytecode_section(section: object, label: str) -> bytes:
    if not isinstance(section, Mapping):
        raise ValueError(f"artifact {label} must be a JSON object")
    link_refs = section.get("linkReferences")
    if link_refs is not None:
        if not isinstance(link_refs, Mapping):
            raise ValueError(f"artifact {label}.linkReferences must be a mapping")
        if len(link_refs) != 0:
            raise ValueError(f"artifact {label} contains unlinked library references")
    return _decode_strict_bytecode_hex(section.get("object"), f"{label}.object")


def measure_executor_bytecode_from_artifact(
    artifact: Mapping[str, Any] | Path | str,
    *,
    artifact_file_sha256: str | None = None,
    contract_name: str = INCUMBENT_EXECUTOR_CONTRACT_NAME,
) -> dict[str, Any]:
    """Read-only measurement of EIP-170 runtime & EIP-3860 initcode sizes from a Foundry artifact.

    Accepts either an in-memory Foundry JSON mapping (for pure unit tests) or a filesystem path
    to a compiled artifact (e.g.
    ``contracts/out/OasisAtomicRethBurnExecutor.sol/OasisAtomicRethBurnExecutor.json``).
    NEVER invokes ``forge`` or modifies any contract file.
    """
    if type(contract_name) is not str or not contract_name:
        raise ValueError("contract_name must be a non-empty string")
    if artifact_file_sha256 is not None and not _is_sha256(artifact_file_sha256):
        raise ValueError("artifact_file_sha256 must be a lowercase 64-hex sha256 string or None")

    resolved_mapping: Mapping[str, Any]
    if isinstance(artifact, Path | str):
        path = Path(artifact)
        _reject_symlink_ancestors(path, "artifact_json")
        if path.is_symlink() or not path.exists() or not path.is_file():
            raise FileNotFoundError(
                f"compiled executor artifact must be an existing regular non-symlink file: {path}"
            )
        size = path.stat().st_size
        if size > MAX_ARTIFACT_FILE_BYTES:
            raise ValueError(
                f"compiled executor artifact exceeds max size ({size} > {MAX_ARTIFACT_FILE_BYTES})"
            )
        raw_bytes = path.read_bytes()
        computed_file_sha = sha256_hex(raw_bytes)
        if artifact_file_sha256 is not None and artifact_file_sha256 != computed_file_sha:
            raise ValueError("artifact_file_sha256 mismatch against raw artifact bytes")
        parsed = strict_json_loads(raw_bytes)
        if not isinstance(parsed, Mapping):
            raise ValueError("compiled executor artifact root must be a JSON object")
        resolved_mapping = parsed
    elif isinstance(artifact, Mapping):
        if _contains_float(artifact):
            raise ValueError("compiled executor artifact must not contain float values")
        resolved_mapping = artifact
    else:
        raise TypeError(f"artifact must be a Mapping, Path, or str, got {type(artifact).__name__}")

    runtime_bytes = _validate_bytecode_section(
        resolved_mapping.get("deployedBytecode"), "deployedBytecode"
    )
    creation_bytes = _validate_bytecode_section(resolved_mapping.get("bytecode"), "bytecode")
    artifact_selectors = _extract_artifact_method_selectors(resolved_mapping)

    runtime_len = len(runtime_bytes)
    creation_len = len(creation_bytes)

    return {
        "contract_name": contract_name,
        "contract_modified": False,
        "runtime_bytecode_bytes": runtime_len,
        "eip170_limit_bytes": EIP170_LIMIT_BYTES,
        "remaining_eip170_margin_bytes": EIP170_LIMIT_BYTES - runtime_len,
        "within_eip170_limit": runtime_len <= EIP170_LIMIT_BYTES,
        "creation_bytecode_bytes": creation_len,
        "eip3860_initcode_limit_bytes": EIP3860_INITCODE_LIMIT_BYTES,
        "remaining_eip3860_margin_bytes": EIP3860_INITCODE_LIMIT_BYTES - creation_len,
        "within_eip3860_limit": creation_len <= EIP3860_INITCODE_LIMIT_BYTES,
        "runtime_bytecode_keccak256": "0x" + keccak(runtime_bytes).hex(),
        "runtime_bytecode_sha256": sha256_hex(runtime_bytes),
        "creation_bytecode_keccak256": "0x" + keccak(creation_bytes).hex(),
        "creation_bytecode_sha256": sha256_hex(creation_bytes),
        "artifact_method_selector_count": len(artifact_selectors),
    }


def extract_artifact_method_selectors(artifact: Mapping[str, Any] | Path | str) -> dict[str, str]:
    """Return validated ``{selector_hex: signature}`` map from an artifact mapping or file."""
    if isinstance(artifact, Path | str):
        path = Path(artifact)
        _reject_symlink_ancestors(path, "artifact_json")
        if path.is_symlink() or not path.exists() or not path.is_file():
            raise FileNotFoundError(
                f"compiled executor artifact must be an existing regular non-symlink file: {path}"
            )
        if path.stat().st_size > MAX_ARTIFACT_FILE_BYTES:
            raise ValueError("compiled executor artifact exceeds max size")
        parsed = strict_json_loads(path.read_bytes())
        if not isinstance(parsed, Mapping):
            raise ValueError("compiled executor artifact root must be a JSON object")
        return _extract_artifact_method_selectors(parsed)
    if isinstance(artifact, Mapping):
        return _extract_artifact_method_selectors(artifact)
    raise TypeError(f"artifact must be a Mapping, Path, or str, got {type(artifact).__name__}")


# ---------------------------------------------------------------------------
# Subsystem 2: Exact Zero-ABI-Overhead Packed Calldata Codec (146 B)
# ---------------------------------------------------------------------------


def encode_ekubo_pool_config(ekubo_fee_u64: int, ekubo_tick_spacing: int) -> str:
    """Encode a hookless concentrated Ekubo ``PoolConfig`` ``bytes32`` hex string."""
    fee = _check_strict_int(ekubo_fee_u64, "ekubo_fee_u64", low=0, high=UINT64_MAX)
    spacing = _check_strict_int(
        ekubo_tick_spacing, "ekubo_tick_spacing", low=1, high=EKUBO_TICK_SPACING_MASK
    )
    packed = (fee << 32) | EKUBO_CONCENTRATED_BIT | spacing
    return f"0x{packed:064x}"


def decode_ekubo_pool_config(ekubo_pool_config: object) -> tuple[int, int]:
    """Validate and decode a hookless concentrated Ekubo ``PoolConfig`` into ``(fee, spacing)``."""
    if type(ekubo_pool_config) is not str or _HASH32_RE.fullmatch(ekubo_pool_config) is None:
        raise ValueError("ekubo_pool_config must be a 32-byte 0x-prefixed hex string")
    normalized = ekubo_pool_config.lower()
    raw = bytes.fromhex(normalized[2:])
    if raw == b"\x00" * 32:
        raise ValueError("ekubo_pool_config must not be all-zero")
    if raw[:20] != b"\x00" * 20:
        raise ValueError("ekubo_pool_config top 20 bytes (extension address) must be zero")
    fee_u64 = int.from_bytes(raw[20:28], "big")
    tail_u32 = int.from_bytes(raw[28:32], "big")
    if (tail_u32 & EKUBO_CONCENTRATED_BIT) == 0:
        raise ValueError("ekubo_pool_config concentrated pool flag bit 31 must be set")
    tick_spacing = tail_u32 & EKUBO_TICK_SPACING_MASK
    if tick_spacing <= 0:
        raise ValueError("ekubo_pool_config tick_spacing must be positive")
    return fee_u64, tick_spacing


def verify_selector_non_collision(
    selector_hex: str,
    *,
    artifact_method_identifiers: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Prove ``selector_hex`` does not collide with any incumbent executor or PBS selector."""
    if type(selector_hex) is not str or _SELECTOR4_LOWER_RE.fullmatch(selector_hex) is None:
        raise ValueError("selector_hex must be a lowercase 4-byte 0x-prefixed hex string")
    if selector_hex == "0x00000000":
        raise ValueError("selector_hex collides with Ekubo Core locked_6416899205 (0x00000000)")

    combined: dict[str, str] = dict(EXISTING_EXECUTOR_AND_PBS_SELECTORS)
    if artifact_method_identifiers is not None:
        if not isinstance(artifact_method_identifiers, Mapping):
            raise TypeError("artifact_method_identifiers must be a Mapping or None")
        for key, val in artifact_method_identifiers.items():
            if type(key) is not str or type(val) is not str:
                raise TypeError("artifact_method_identifiers entries must be strings")
            # Support both {selector: sig} and Foundry's {sig: selector} layouts.
            if _METHOD_ID_HEX_RE.fullmatch(key) is not None:
                norm_sel = key.lower() if key.lower().startswith("0x") else "0x" + key.lower()
                combined[norm_sel] = val
            elif _METHOD_ID_HEX_RE.fullmatch(val) is not None:
                norm_sel = val.lower() if val.lower().startswith("0x") else "0x" + val.lower()
                combined[norm_sel] = key
            else:
                raise ValueError(f"invalid artifact method identifier entry: {key!r}: {val!r}")

    if selector_hex in combined:
        raise ValueError(
            f"selector {selector_hex} collides with existing entrypoint {combined[selector_hex]!r}"
        )

    return {
        "selector_hex": selector_hex,
        "non_colliding": True,
        "checked_existing_selector_count": len(combined),
    }


@dataclass(frozen=True, slots=True)
class EkuboWstethCurvePackedIntent:
    """Validated pure-integer intent for ``ekubo_wsteth_curve_2hop`` 146 B packed calldata.

    Enforces strict uint width bounds, pinned Curve ``wstETH/rETH`` CryptoSwap pool address
    (``0x2570f1bd5d2735314fc102eb12fc1afe9e6e7193``), pinned coin indices ``(i=0, j=1)``,
    hookless concentrated Ekubo ``PoolConfig``, strictly positive swap/burn/deadline fields,
    and permanently locked non-authority flags.
    """

    eth_flash_in_wei: int
    min_wsteth_out_wei: int
    min_reth_out_wei: int
    reth_burn_wei: int
    coinbase_bribe_wei: int
    deadline: int
    min_profit_wei: int
    ekubo_pool_config: str = EKUBO_ETH_WSTETH_POOL_CONFIG
    curve_pool_address: str = PINNED_CURVE_POOL_ADDRESS
    i_index: int = PINNED_CURVE_I_INDEX
    j_index: int = PINNED_CURVE_J_INDEX
    shadow_only: bool = True
    observation_only: bool = True
    execution_eligible: bool = False
    release_permitted: bool = False
    promotion_evaluated: bool = False
    counts_toward_direct_5bps_gate: bool = False

    def __post_init__(self) -> None:
        decode_ekubo_pool_config(self.ekubo_pool_config)
        object.__setattr__(self, "ekubo_pool_config", self.ekubo_pool_config.lower())

        if type(self.curve_pool_address) is not str or not self.curve_pool_address:
            raise ValueError("curve_pool_address must be a 20-byte 0x-prefixed hex address")
        norm_curve = normalize_address(self.curve_pool_address)
        if norm_curve != PINNED_CURVE_POOL_ADDRESS:
            raise ValueError(
                f"curve_pool_address must be strictly pinned to {PINNED_CURVE_POOL_ADDRESS}, "
                f"got {norm_curve}"
            )
        object.__setattr__(self, "curve_pool_address", norm_curve)

        i_val = _check_strict_int(self.i_index, "i_index", low=0, high=255)
        j_val = _check_strict_int(self.j_index, "j_index", low=0, high=255)
        if (i_val, j_val) != (PINNED_CURVE_I_INDEX, PINNED_CURVE_J_INDEX):
            raise ValueError(
                f"Curve coin indices must be strictly (i=0, j=1) for wstETH->rETH, "
                f"got ({i_val}, {j_val})"
            )

        _check_strict_int(self.eth_flash_in_wei, "eth_flash_in_wei", low=1, high=UINT128_MAX)
        _check_strict_int(self.min_wsteth_out_wei, "min_wsteth_out_wei", low=1, high=UINT128_MAX)
        _check_strict_int(self.min_reth_out_wei, "min_reth_out_wei", low=1, high=UINT128_MAX)
        _check_strict_int(self.reth_burn_wei, "reth_burn_wei", low=1, high=UINT128_MAX)
        _check_strict_int(self.coinbase_bribe_wei, "coinbase_bribe_wei", low=0, high=UINT64_MAX)
        _check_strict_int(self.deadline, "deadline", low=1, high=UINT64_MAX)
        _check_strict_int(self.min_profit_wei, "min_profit_wei", low=0, high=UINT64_MAX)

        if _check_strict_bool(self.shadow_only, "shadow_only") is not True:
            raise ValueError("shadow_only must be True")
        if _check_strict_bool(self.observation_only, "observation_only") is not True:
            raise ValueError("observation_only must be True")
        if _check_strict_bool(self.execution_eligible, "execution_eligible") is not False:
            raise ValueError("execution_eligible must be False")
        if _check_strict_bool(self.release_permitted, "release_permitted") is not False:
            raise ValueError("release_permitted must be False")
        if _check_strict_bool(self.promotion_evaluated, "promotion_evaluated") is not False:
            raise ValueError("promotion_evaluated must be False")
        if (
            _check_strict_bool(
                self.counts_toward_direct_5bps_gate, "counts_toward_direct_5bps_gate"
            )
            is not False
        ):
            raise ValueError("counts_toward_direct_5bps_gate must be False")


def _revalidate_packed_intent(intent: EkuboWstethCurvePackedIntent) -> EkuboWstethCurvePackedIntent:
    """Defense-in-depth re-validation against bypassed ``object.__new__`` instances."""
    if not isinstance(intent, EkuboWstethCurvePackedIntent):
        raise TypeError(
            f"intent must be an EkuboWstethCurvePackedIntent, got {type(intent).__name__}"
        )
    return EkuboWstethCurvePackedIntent(
        ekubo_pool_config=intent.ekubo_pool_config,
        curve_pool_address=intent.curve_pool_address,
        i_index=intent.i_index,
        j_index=intent.j_index,
        eth_flash_in_wei=intent.eth_flash_in_wei,
        min_wsteth_out_wei=intent.min_wsteth_out_wei,
        min_reth_out_wei=intent.min_reth_out_wei,
        reth_burn_wei=intent.reth_burn_wei,
        coinbase_bribe_wei=intent.coinbase_bribe_wei,
        deadline=intent.deadline,
        min_profit_wei=intent.min_profit_wei,
        shadow_only=intent.shadow_only,
        observation_only=intent.observation_only,
        execution_eligible=intent.execution_eligible,
        release_permitted=intent.release_permitted,
        promotion_evaluated=intent.promotion_evaluated,
        counts_toward_direct_5bps_gate=intent.counts_toward_direct_5bps_gate,
    )


def encode_packed_ekubo_wsteth_curve_calldata(intent: EkuboWstethCurvePackedIntent) -> bytes:
    """Encode ``EkuboWstethCurvePackedIntent`` into exact 146 B zero-ABI-overhead calldata."""
    validated = _revalidate_packed_intent(intent)
    encoded = b"".join(
        (
            ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR,
            bytes.fromhex(validated.ekubo_pool_config[2:]),
            bytes.fromhex(validated.curve_pool_address[2:]),
            validated.i_index.to_bytes(1, "big"),
            validated.j_index.to_bytes(1, "big"),
            validated.eth_flash_in_wei.to_bytes(16, "big"),
            validated.min_wsteth_out_wei.to_bytes(16, "big"),
            validated.min_reth_out_wei.to_bytes(16, "big"),
            validated.reth_burn_wei.to_bytes(16, "big"),
            validated.coinbase_bribe_wei.to_bytes(8, "big"),
            validated.deadline.to_bytes(8, "big"),
            validated.min_profit_wei.to_bytes(8, "big"),
        )
    )
    if len(encoded) != ATOMIC_EKUBO_WSTETH_CURVE_PACKED_CALLDATA_BYTES:
        raise RuntimeError(
            f"unexpected packed calldata length: {len(encoded)} "
            f"(expected {ATOMIC_EKUBO_WSTETH_CURVE_PACKED_CALLDATA_BYTES})"
        )
    return encoded


def _coerce_calldata_bytes(calldata: bytes | bytearray | str) -> bytes:
    if isinstance(calldata, bytes):
        return calldata
    if isinstance(calldata, bytearray):
        return bytes(calldata)
    if type(calldata) is str:
        if _HEX_EVEN_RE.fullmatch(calldata) is None:
            raise ValueError("calldata hex string must be a non-empty even-length 0x-prefixed hex")
        return bytes.fromhex(calldata[2:])
    raise TypeError(
        f"calldata must be bytes, bytearray, or 0x-hex str, got {type(calldata).__name__}"
    )


def decode_packed_ekubo_wsteth_curve_calldata(
    calldata: bytes | bytearray | str,
) -> EkuboWstethCurvePackedIntent:
    """Fail-closed decoder for exact 146 B ``ekubo_wsteth_curve_2hop`` packed calldata."""
    raw = _coerce_calldata_bytes(calldata)
    if len(raw) != ATOMIC_EKUBO_WSTETH_CURVE_PACKED_CALLDATA_BYTES:
        raise ValueError(
            f"packed calldata must be exactly {ATOMIC_EKUBO_WSTETH_CURVE_PACKED_CALLDATA_BYTES} "
            f"bytes, got {len(raw)}"
        )
    selector = raw[0:4]
    if selector != ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR:
        raise ValueError(
            f"unexpected packed calldata selector 0x{selector.hex()} "
            f"(expected {ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR_HEX})"
        )
    ekubo_pool_config = "0x" + raw[4:36].hex()
    curve_pool_address = "0x" + raw[36:56].hex()
    i_index = raw[56]
    j_index = raw[57]
    eth_flash_in_wei = int.from_bytes(raw[58:74], "big")
    min_wsteth_out_wei = int.from_bytes(raw[74:90], "big")
    min_reth_out_wei = int.from_bytes(raw[90:106], "big")
    reth_burn_wei = int.from_bytes(raw[106:122], "big")
    coinbase_bribe_wei = int.from_bytes(raw[122:130], "big")
    deadline = int.from_bytes(raw[130:138], "big")
    min_profit_wei = int.from_bytes(raw[138:146], "big")
    return EkuboWstethCurvePackedIntent(
        ekubo_pool_config=ekubo_pool_config,
        curve_pool_address=curve_pool_address,
        i_index=i_index,
        j_index=j_index,
        eth_flash_in_wei=eth_flash_in_wei,
        min_wsteth_out_wei=min_wsteth_out_wei,
        min_reth_out_wei=min_reth_out_wei,
        reth_burn_wei=reth_burn_wei,
        coinbase_bribe_wei=coinbase_bribe_wei,
        deadline=deadline,
        min_profit_wei=min_profit_wei,
    )


def compute_calldata_gas_metrics(calldata: bytes | bytearray | str) -> dict[str, Any]:
    """Compute exact pure-integer EIP-2028 & EIP-7623 calldata gas metrics for valid 146 B wire."""
    raw = _coerce_calldata_bytes(calldata)
    # Fail-closed: validate complete packed wire before reporting gas metrics.
    decode_packed_ekubo_wsteth_curve_calldata(raw)
    zero_bytes = raw.count(0)
    non_zero_bytes = len(raw) - zero_bytes
    eip2028_gas = zero_bytes * EIP2028_ZERO_BYTE_GAS + non_zero_bytes * EIP2028_NON_ZERO_BYTE_GAS
    eip7623_tokens = (
        zero_bytes * EIP7623_ZERO_BYTE_TOKENS + non_zero_bytes * EIP7623_NON_ZERO_BYTE_TOKENS
    )
    eip7623_calldata_floor_gas = eip7623_tokens * EIP7623_FLOOR_TOKEN_COST
    eip7623_tx_gas_floor = EIP7623_TX_BASE_GAS + eip7623_calldata_floor_gas
    return {
        "calldata_bytes": len(raw),
        "calldata_zero_bytes": zero_bytes,
        "calldata_non_zero_bytes": non_zero_bytes,
        "eip2028_calldata_gas": eip2028_gas,
        "eip7623_calldata_tokens": eip7623_tokens,
        "eip7623_calldata_floor_gas": eip7623_calldata_floor_gas,
        "eip7623_tx_gas_floor": eip7623_tx_gas_floor,
        "encoded_calldata_hex": "0x" + raw.hex(),
        "encoded_calldata_sha256": sha256_hex(raw),
    }


# ---------------------------------------------------------------------------
# Subsystem 3: Component-Level EIP-170 Bytecode Budget & Monitor-Gated Verdict
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CurveAdapterBytecodeBudget:
    """Structured pure-integer EIP-170 component bytecode budget (<= 1,200 B total)."""

    dispatch_and_decode_bytes: int = DEFAULT_DISPATCH_AND_DECODE_BYTES
    ekubo_first_hop_reuse_bytes: int = DEFAULT_EKUBO_FIRST_HOP_REUSE_BYTES
    curve_approve_and_exchange_bytes: int = DEFAULT_CURVE_APPROVE_AND_EXCHANGE_BYTES
    reth_delta_and_burn_reuse_bytes: int = DEFAULT_RETH_DELTA_AND_BURN_REUSE_BYTES
    profit_guard_and_bribe_reuse_bytes: int = DEFAULT_PROFIT_GUARD_AND_BRIBE_REUSE_BYTES
    revert_error_selectors_bytes: int = DEFAULT_REVERT_ERROR_SELECTORS_BYTES
    compiler_optimizer_contingency_bytes: int = DEFAULT_COMPILER_OPTIMIZER_CONTINGENCY_BYTES

    def __post_init__(self) -> None:
        total = 0
        for field_name in _BUDGET_COMPONENT_KEYS:
            val = _check_strict_int(
                getattr(self, field_name),
                field_name,
                low=1,
                high=MAX_CURVE_ADAPTER_BUDGET_BYTES,
            )
            total += val
        if total > MAX_CURVE_ADAPTER_BUDGET_BYTES:
            raise ValueError(
                f"estimated_curve_adapter_bytes ({total}) exceeds maximum budget "
                f"({MAX_CURVE_ADAPTER_BUDGET_BYTES})"
            )

    @property
    def estimated_curve_adapter_bytes(self) -> int:
        return (
            self.dispatch_and_decode_bytes
            + self.ekubo_first_hop_reuse_bytes
            + self.curve_approve_and_exchange_bytes
            + self.reth_delta_and_burn_reuse_bytes
            + self.profit_guard_and_bribe_reuse_bytes
            + self.revert_error_selectors_bytes
            + self.compiler_optimizer_contingency_bytes
        )


def _compute_readiness_decision(
    *,
    fits_within_eip170_safely: bool,
    monitor_provided: bool,
    same_block_sample_count: int | None,
    rolling_recommendation: str | None,
) -> dict[str, Any]:
    monitor_meets_sample_floor = (
        monitor_provided
        and same_block_sample_count is not None
        and same_block_sample_count >= MIN_MONITOR_SAME_BLOCK_SAMPLES
    )
    monitor_recommends_monolithic = (
        monitor_provided and rolling_recommendation == REC_PRIORITIZE_MONOLITHIC_CURVE_ONLY_FIRST
    )
    monitor_recommends_companion = (
        monitor_provided
        and rolling_recommendation == REC_PRIORITIZE_COMPANION_TX3_FLUID_CURVE_EXECUTOR
    )

    if not fits_within_eip170_safely:
        readiness = READINESS_DEFER_TO_COMPANION_TX3_DESIGN
        reason = REASON_DEFER_EIP170_MARGIN_BREACHED
    elif monitor_recommends_companion:
        readiness = READINESS_DEFER_TO_COMPANION_TX3_DESIGN
        reason = REASON_DEFER_MONITOR_RECOMMENDS_COMPANION_TX3
    elif not monitor_provided:
        readiness = READINESS_HOLD_PENDING_MULTIBLOCK_EVIDENCE
        reason = REASON_HOLD_MONITOR_ABSENT
    elif monitor_recommends_monolithic and monitor_meets_sample_floor:
        readiness = READINESS_READY_FOR_ISOLATED_ANVIL_PROTOTYPE
        reason = REASON_READY_EIP170_AND_MONOLITHIC_CONSENSUS
    elif monitor_recommends_monolithic and not monitor_meets_sample_floor:
        readiness = READINESS_HOLD_PENDING_MULTIBLOCK_EVIDENCE
        reason = REASON_HOLD_MONITOR_SAME_BLOCK_SAMPLES_BELOW_FLOOR
    elif rolling_recommendation == REC_INSUFFICIENT_SAMPLES_CONTINUE_SHADOW:
        readiness = READINESS_HOLD_PENDING_MULTIBLOCK_EVIDENCE
        reason = REASON_HOLD_MONITOR_INSUFFICIENT_SAMPLES
    elif rolling_recommendation == REC_HOLD_DUAL_DEEP_2TX_INCUMBENT:
        readiness = READINESS_HOLD_PENDING_MULTIBLOCK_EVIDENCE
        reason = REASON_HOLD_MONITOR_KEEP_INCUMBENT
    else:
        raise ValueError(
            f"unsupported rolling_architecture_recommendation: {rolling_recommendation!r}"
        )

    return {
        "contract_prototype_readiness": readiness,
        "readiness_reason": reason,
        "fits_within_eip170_safely": fits_within_eip170_safely,
        "monitor_meets_sample_floor": monitor_meets_sample_floor,
        "monitor_recommends_monolithic_curve_only": monitor_recommends_monolithic,
        "monitor_recommends_companion_tx3": monitor_recommends_companion,
        **_locked_non_authority_fields(),
    }


def _compute_audit_binding_sha256(
    *,
    runtime_bytecode_keccak256: str,
    runtime_bytecode_sha256: str,
    creation_bytecode_sha256: str,
    selector_hex: str,
    packed_calldata_bytes: int,
    estimated_curve_adapter_bytes: int,
    projected_runtime_bytes: int,
    safe_margin_floor_bytes: int,
    monitor_report_sha256: str | None,
    contract_prototype_readiness: str,
) -> str:
    payload = {
        "chain_id": MAINNET_CHAIN_ID,
        "contract_modified": False,
        "runtime_bytecode_keccak256": runtime_bytecode_keccak256,
        "runtime_bytecode_sha256": runtime_bytecode_sha256,
        "creation_bytecode_sha256": creation_bytecode_sha256,
        "selector_hex": selector_hex,
        "packed_calldata_bytes": packed_calldata_bytes,
        "estimated_curve_adapter_bytes": estimated_curve_adapter_bytes,
        "projected_runtime_bytes": projected_runtime_bytes,
        "safe_margin_floor_bytes": safe_margin_floor_bytes,
        "monitor_report_sha256": monitor_report_sha256,
        "contract_prototype_readiness": contract_prototype_readiness,
    }
    return sha256_hex(canonical_json(payload))


def _canonical_field_layout_dicts() -> list[dict[str, Any]]:
    return [dict(item) for item in PACKED_CALLDATA_FIELD_LAYOUT]


def build_default_sample_packed_intent() -> EkuboWstethCurvePackedIntent:
    """Return the canonical 28 ETH sample intent for ``ekubo_wsteth_curve_2hop``."""
    return EkuboWstethCurvePackedIntent(
        ekubo_pool_config=EKUBO_ETH_WSTETH_POOL_CONFIG,
        curve_pool_address=PINNED_CURVE_POOL_ADDRESS,
        i_index=PINNED_CURVE_I_INDEX,
        j_index=PINNED_CURVE_J_INDEX,
        eth_flash_in_wei=DEFAULT_SAMPLE_ETH_FLASH_IN_WEI,
        min_wsteth_out_wei=DEFAULT_SAMPLE_MIN_WSTETH_OUT_WEI,
        min_reth_out_wei=DEFAULT_SAMPLE_MIN_RETH_OUT_WEI,
        reth_burn_wei=DEFAULT_SAMPLE_RETH_BURN_WEI,
        coinbase_bribe_wei=DEFAULT_SAMPLE_COINBASE_BRIBE_WEI,
        deadline=DEFAULT_SAMPLE_DEADLINE,
        min_profit_wei=DEFAULT_SAMPLE_MIN_PROFIT_WEI,
    )


def seal_reth_curve_adapter_eip170_audit_report(report: Mapping[str, Any]) -> dict[str, Any]:
    """Compute canonical ``report_sha256`` over an unsealed audit report body (rejecting floats)."""
    if not isinstance(report, Mapping):
        raise TypeError("report must be a Mapping")
    if _contains_float(report):
        raise ValueError("audit report must not contain floats")
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    digest = sha256_hex(canonical_json(body))
    return {**body, "report_sha256": digest}


def build_reth_curve_adapter_eip170_audit_report(
    artifact: Mapping[str, Any] | Path | str,
    *,
    monitor_report: Mapping[str, Any] | None = None,
    budget: CurveAdapterBytecodeBudget | None = None,
    sample_intent: EkuboWstethCurvePackedIntent | None = None,
    safe_margin_floor_bytes: int = SAFE_MARGIN_FLOOR_BYTES,
    artifact_source: str | None = None,
    artifact_file_sha256: str | None = None,
    monitor_file_sha256: str | None = None,
) -> dict[str, Any]:
    """Build and canonically seal a pre-contract EIP-170 audit & codec readiness report."""
    floor_bytes = _check_strict_int(
        safe_margin_floor_bytes,
        "safe_margin_floor_bytes",
        low=0,
        high=EIP170_LIMIT_BYTES,
    )
    resolved_budget = CurveAdapterBytecodeBudget() if budget is None else budget
    if not isinstance(resolved_budget, CurveAdapterBytecodeBudget):
        raise TypeError("budget must be a CurveAdapterBytecodeBudget or None")

    resolved_intent = (
        build_default_sample_packed_intent()
        if sample_intent is None
        else _revalidate_packed_intent(sample_intent)
    )

    if artifact_file_sha256 is not None and not _is_sha256(artifact_file_sha256):
        raise ValueError("artifact_file_sha256 must be a lowercase 64-hex sha256 string or None")
    if monitor_file_sha256 is not None and not _is_sha256(monitor_file_sha256):
        raise ValueError("monitor_file_sha256 must be a lowercase 64-hex sha256 string or None")

    computed_artifact_file_sha = artifact_file_sha256
    if isinstance(artifact, Path | str):
        art_path = Path(artifact)
        _reject_symlink_ancestors(art_path, "artifact_json")
        if art_path.is_symlink() or not art_path.exists() or not art_path.is_file():
            raise FileNotFoundError(
                f"compiled executor artifact must be an existing regular non-symlink file: "
                f"{art_path}"
            )
        if art_path.stat().st_size > MAX_ARTIFACT_FILE_BYTES:
            raise ValueError("compiled executor artifact exceeds max size")
        raw_art = art_path.read_bytes()
        computed_artifact_file_sha = sha256_hex(raw_art)
        if artifact_file_sha256 is not None and artifact_file_sha256 != computed_artifact_file_sha:
            raise ValueError("artifact_file_sha256 mismatch against raw artifact bytes")
        resolved_source = str(art_path) if artifact_source is None else artifact_source
        parsed_artifact = strict_json_loads(raw_art)
        if not isinstance(parsed_artifact, Mapping):
            raise ValueError("compiled executor artifact root must be a JSON object")
        bytecode_measurement = measure_executor_bytecode_from_artifact(parsed_artifact)
        artifact_selectors = _extract_artifact_method_selectors(parsed_artifact)
    elif isinstance(artifact, Mapping):
        resolved_source = "in_memory_artifact" if artifact_source is None else artifact_source
        bytecode_measurement = measure_executor_bytecode_from_artifact(artifact)
        artifact_selectors = _extract_artifact_method_selectors(artifact)
    else:
        raise TypeError(f"artifact must be a Mapping, Path, or str, got {type(artifact).__name__}")

    if type(resolved_source) is not str or not resolved_source:
        raise ValueError("artifact_source must be a non-empty string")

    # Verify non-collision of packed selector against static executor + PBS + compiled artifact.
    selector_proof = verify_selector_non_collision(
        ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR_HEX,
        artifact_method_identifiers=artifact_selectors,
    )

    # Encode, round-trip decode, and measure exact EIP-2028 / EIP-7623 gas for sample vector.
    encoded_bytes = encode_packed_ekubo_wsteth_curve_calldata(resolved_intent)
    decoded_intent = decode_packed_ekubo_wsteth_curve_calldata(encoded_bytes)
    if decoded_intent != resolved_intent:
        raise RuntimeError("internal packed calldata round-trip mismatch")
    gas_metrics = compute_calldata_gas_metrics(encoded_bytes)
    ekubo_fee_u64, ekubo_tick_spacing = decode_ekubo_pool_config(resolved_intent.ekubo_pool_config)

    sample_vector: dict[str, Any] = {
        "ekubo_pool_config": resolved_intent.ekubo_pool_config,
        "ekubo_fee_u64": ekubo_fee_u64,
        "ekubo_tick_spacing": ekubo_tick_spacing,
        "curve_pool_address": resolved_intent.curve_pool_address,
        "i_index": resolved_intent.i_index,
        "j_index": resolved_intent.j_index,
        "eth_flash_in_wei": str(resolved_intent.eth_flash_in_wei),
        "min_wsteth_out_wei": str(resolved_intent.min_wsteth_out_wei),
        "min_reth_out_wei": str(resolved_intent.min_reth_out_wei),
        "reth_burn_wei": str(resolved_intent.reth_burn_wei),
        "coinbase_bribe_wei": str(resolved_intent.coinbase_bribe_wei),
        "deadline": resolved_intent.deadline,
        "min_profit_wei": str(resolved_intent.min_profit_wei),
        "encoded_calldata_hex": gas_metrics["encoded_calldata_hex"],
        "encoded_calldata_sha256": gas_metrics["encoded_calldata_sha256"],
        "roundtrip_decode_exact_match": True,
        "calldata_bytes": gas_metrics["calldata_bytes"],
        "calldata_zero_bytes": gas_metrics["calldata_zero_bytes"],
        "calldata_non_zero_bytes": gas_metrics["calldata_non_zero_bytes"],
        "eip2028_calldata_gas": gas_metrics["eip2028_calldata_gas"],
        "eip7623_calldata_tokens": gas_metrics["eip7623_calldata_tokens"],
        "eip7623_calldata_floor_gas": gas_metrics["eip7623_calldata_floor_gas"],
        "eip7623_tx_gas_floor": gas_metrics["eip7623_tx_gas_floor"],
    }

    packed_calldata_codec: dict[str, Any] = {
        "mode_name": CURVE_ADAPTER_MODE_NAME,
        "function_signature": ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SIGNATURE,
        "selector_hex": ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR_HEX,
        "selector_non_collision_verified": selector_proof["non_colliding"],
        "checked_existing_selector_count": selector_proof["checked_existing_selector_count"],
        "pinned_curve_pool_address": PINNED_CURVE_POOL_ADDRESS,
        "curve_exchange_signature": CURVE_EXCHANGE_UINT256_SIGNATURE,
        "curve_exchange_selector_hex": CURVE_EXCHANGE_UINT256_SELECTOR_HEX,
        "pinned_i_index": PINNED_CURVE_I_INDEX,
        "pinned_j_index": PINNED_CURVE_J_INDEX,
        "pinned_input_token_address": PINNED_INPUT_TOKEN_ADDRESS,
        "pinned_output_token_address": PINNED_OUTPUT_TOKEN_ADDRESS,
        "packed_calldata_bytes": ATOMIC_EKUBO_WSTETH_CURVE_PACKED_CALLDATA_BYTES,
        "standard_abi_calldata_bytes": STANDARD_ABI_EKUBO_WSTETH_CURVE_CALLDATA_BYTES,
        "calldata_bytes_saved_vs_standard_abi": CALLDATA_BYTES_SAVED_VS_STANDARD_ABI,
        "ekubo_direct_packed_reference_bytes": ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
        "wsteth_two_hop_packed_reference_bytes": ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
        "field_layout": _canonical_field_layout_dicts(),
        "sample_vector": sample_vector,
    }

    # Component-level EIP-170 & EIP-3860 projection.
    runtime_len = int(bytecode_measurement["runtime_bytecode_bytes"])
    creation_len = int(bytecode_measurement["creation_bytecode_bytes"])
    adapter_bytes = resolved_budget.estimated_curve_adapter_bytes
    projected_runtime = runtime_len + adapter_bytes
    projected_margin = EIP170_LIMIT_BYTES - projected_runtime
    fits_safely = projected_margin >= floor_bytes
    projected_creation = creation_len + adapter_bytes
    projected_eip3860_margin = EIP3860_INITCODE_LIMIT_BYTES - projected_creation

    eip170_bytecode_budget: dict[str, Any] = {
        "dispatch_and_decode_bytes": resolved_budget.dispatch_and_decode_bytes,
        "ekubo_first_hop_reuse_bytes": resolved_budget.ekubo_first_hop_reuse_bytes,
        "curve_approve_and_exchange_bytes": resolved_budget.curve_approve_and_exchange_bytes,
        "reth_delta_and_burn_reuse_bytes": resolved_budget.reth_delta_and_burn_reuse_bytes,
        "profit_guard_and_bribe_reuse_bytes": resolved_budget.profit_guard_and_bribe_reuse_bytes,
        "revert_error_selectors_bytes": resolved_budget.revert_error_selectors_bytes,
        "compiler_optimizer_contingency_bytes": (
            resolved_budget.compiler_optimizer_contingency_bytes
        ),
        "max_adapter_budget_bytes": MAX_CURVE_ADAPTER_BUDGET_BYTES,
        "estimated_curve_adapter_bytes": adapter_bytes,
        "projected_runtime_bytes": projected_runtime,
        "projected_remaining_margin_bytes": projected_margin,
        "safe_margin_floor_bytes": floor_bytes,
        "margin_surplus_over_floor_bytes": projected_margin - floor_bytes,
        "fits_within_eip170_safely": fits_safely,
        "projected_creation_bytes": projected_creation,
        "projected_remaining_eip3860_margin_bytes": projected_eip3860_margin,
        "fits_within_eip3860": projected_creation <= EIP3860_INITCODE_LIMIT_BYTES,
    }

    # Optional fail-closed Wave 65 monitor ingestion.
    if monitor_report is not None:
        if not verify_reth_tri_deep_fluid_monitor_report(monitor_report):
            raise ValueError(
                "monitor_report failed fail-closed verify_reth_tri_deep_fluid_monitor_report"
            )
        mon_prov = monitor_report["provenance"]
        mon_win = monitor_report["window_summary"]
        mon_dec = monitor_report["rolling_architecture_decision"]
        monitor_gate: dict[str, Any] = {
            "monitor_provided": True,
            "monitor_verified": True,
            "monitor_report_sha256": str(monitor_report["report_sha256"]),
            "monitor_binding_sha256": str(mon_prov["monitor_binding_sha256"]),
            "monitor_capture_mode": str(mon_prov["monitor_capture_mode"]),
            "sample_count": int(mon_win["sample_count"]),
            "same_block_sample_count": int(mon_win["same_block_sample_count"]),
            "required_same_block_sample_count": MIN_MONITOR_SAME_BLOCK_SAMPLES,
            "first_block_number": int(mon_win["first_block_number"]),
            "last_block_number": int(mon_win["last_block_number"]),
            "rolling_architecture_recommendation": str(
                mon_dec["rolling_architecture_recommendation"]
            ),
            "same_block_monolithic_curve_only_rate_bps": int(
                mon_dec["same_block_monolithic_curve_only_rate_bps"]
            ),
            "same_block_companion_verdict_rate_bps": int(
                mon_dec["same_block_companion_verdict_rate_bps"]
            ),
            "same_block_ekubo_hit_tick_cap_rate_bps": int(
                mon_dec["same_block_ekubo_hit_tick_cap_rate_bps"]
            ),
        }
    else:
        if monitor_file_sha256 is not None:
            raise ValueError("monitor_file_sha256 must be None when monitor_report is absent")
        monitor_gate = {
            "monitor_provided": False,
            "monitor_verified": False,
            "monitor_report_sha256": None,
            "monitor_binding_sha256": None,
            "monitor_capture_mode": None,
            "sample_count": None,
            "same_block_sample_count": None,
            "required_same_block_sample_count": MIN_MONITOR_SAME_BLOCK_SAMPLES,
            "first_block_number": None,
            "last_block_number": None,
            "rolling_architecture_recommendation": None,
            "same_block_monolithic_curve_only_rate_bps": None,
            "same_block_companion_verdict_rate_bps": None,
            "same_block_ekubo_hit_tick_cap_rate_bps": None,
        }

    readiness_decision = _compute_readiness_decision(
        fits_within_eip170_safely=fits_safely,
        monitor_provided=bool(monitor_gate["monitor_provided"]),
        same_block_sample_count=(
            None
            if monitor_gate["same_block_sample_count"] is None
            else int(monitor_gate["same_block_sample_count"])
        ),
        rolling_recommendation=(
            None
            if monitor_gate["rolling_architecture_recommendation"] is None
            else str(monitor_gate["rolling_architecture_recommendation"])
        ),
    )

    audit_binding_sha256 = _compute_audit_binding_sha256(
        runtime_bytecode_keccak256=str(bytecode_measurement["runtime_bytecode_keccak256"]),
        runtime_bytecode_sha256=str(bytecode_measurement["runtime_bytecode_sha256"]),
        creation_bytecode_sha256=str(bytecode_measurement["creation_bytecode_sha256"]),
        selector_hex=ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR_HEX,
        packed_calldata_bytes=ATOMIC_EKUBO_WSTETH_CURVE_PACKED_CALLDATA_BYTES,
        estimated_curve_adapter_bytes=adapter_bytes,
        projected_runtime_bytes=projected_runtime,
        safe_margin_floor_bytes=floor_bytes,
        monitor_report_sha256=monitor_gate["monitor_report_sha256"],
        contract_prototype_readiness=str(readiness_decision["contract_prototype_readiness"]),
    )

    provenance: dict[str, Any] = {
        "chain_id": MAINNET_CHAIN_ID,
        "incumbent_contract_name": INCUMBENT_EXECUTOR_CONTRACT_NAME,
        "incumbent_contract_source_path": INCUMBENT_EXECUTOR_SOURCE_PATH,
        "artifact_source": resolved_source,
        "artifact_file_sha256": computed_artifact_file_sha,
        "monitor_attached": bool(monitor_gate["monitor_provided"]),
        "monitor_schema": (
            TRI_DEEP_FLUID_MONITOR_SCHEMA if monitor_gate["monitor_provided"] else None
        ),
        "monitor_report_sha256": monitor_gate["monitor_report_sha256"],
        "monitor_binding_sha256": monitor_gate["monitor_binding_sha256"],
        "monitor_file_sha256": monitor_file_sha256,
        "audit_binding_sha256": audit_binding_sha256,
    }

    safety_invariants: dict[str, bool] = {
        "zero_unrestricted_approvals": True,
        "exact_allowance_reset_required": True,
        "pinned_curve_pool_immutable_or_allowlisted": True,
        "strict_balance_delta_accounting": True,
        "strict_min_reth_and_min_profit_guards": True,
        "no_delegatecall": True,
        "no_arbitrary_call_target": True,
        "eip170_and_eip3860_checked": True,
        "contract_unmodified_verified": True,
        "selector_non_collision_verified": True,
        "packed_codec_roundtrip_verified": True,
        "all_non_authority_flags_locked": True,
    }

    unsealed: dict[str, Any] = {
        "schema": RETH_CURVE_ADAPTER_EIP170_AUDIT_SCHEMA,
        "disclaimer": DISCLAIMER,
        "rpc_requests_used": 0,
        **_locked_non_authority_fields(),
        "provenance": provenance,
        "bytecode_measurement": bytecode_measurement,
        "packed_calldata_codec": packed_calldata_codec,
        "eip170_bytecode_budget": eip170_bytecode_budget,
        "monitor_gate": monitor_gate,
        "readiness_decision": readiness_decision,
        "safety_invariants": safety_invariants,
    }
    return seal_reth_curve_adapter_eip170_audit_report(unsealed)


# ---------------------------------------------------------------------------
# Fail-Closed Verifier
# ---------------------------------------------------------------------------


def _verify_bytecode_measurement_section(bm: object) -> bool:
    if not isinstance(bm, Mapping) or set(bm) != _BYTECODE_MEASUREMENT_KEYS:
        return False
    if (
        bm["contract_name"] != INCUMBENT_EXECUTOR_CONTRACT_NAME
        or bm["contract_modified"] is not False
    ):
        return False
    rt = bm["runtime_bytecode_bytes"]
    cr = bm["creation_bytecode_bytes"]
    lim170 = bm["eip170_limit_bytes"]
    rem170 = bm["remaining_eip170_margin_bytes"]
    lim3860 = bm["eip3860_initcode_limit_bytes"]
    rem3860 = bm["remaining_eip3860_margin_bytes"]
    sel_cnt = bm["artifact_method_selector_count"]
    if (
        type(rt) is not int
        or rt < 1
        or type(cr) is not int
        or cr < 1
        or type(lim170) is not int
        or lim170 != EIP170_LIMIT_BYTES
        or type(rem170) is not int
        or rem170 != EIP170_LIMIT_BYTES - rt
        or type(bm["within_eip170_limit"]) is not bool
        or bm["within_eip170_limit"] is not (rt <= EIP170_LIMIT_BYTES)
        or type(lim3860) is not int
        or lim3860 != EIP3860_INITCODE_LIMIT_BYTES
        or type(rem3860) is not int
        or rem3860 != EIP3860_INITCODE_LIMIT_BYTES - cr
        or type(bm["within_eip3860_limit"]) is not bool
        or bm["within_eip3860_limit"] is not (cr <= EIP3860_INITCODE_LIMIT_BYTES)
        or type(sel_cnt) is not int
        or sel_cnt < 0
    ):
        return False
    return (
        _is_lower_hash32(bm["runtime_bytecode_keccak256"])
        and _is_sha256(bm["runtime_bytecode_sha256"])
        and _is_lower_hash32(bm["creation_bytecode_keccak256"])
        and _is_sha256(bm["creation_bytecode_sha256"])
    )


def _verify_sample_vector_section(sv: object) -> bool:
    if not isinstance(sv, Mapping) or set(sv) != _SAMPLE_VECTOR_KEYS:
        return False
    for pos_dec_key in (
        "eth_flash_in_wei",
        "min_wsteth_out_wei",
        "min_reth_out_wei",
        "reth_burn_wei",
    ):
        val = sv[pos_dec_key]
        if type(val) is not str or _POS_DEC_RE.fullmatch(val) is None:
            return False
    for nonneg_dec_key in ("coinbase_bribe_wei", "min_profit_wei"):
        val = sv[nonneg_dec_key]
        if type(val) is not str or _NONNEG_DEC_RE.fullmatch(val) is None:
            return False
    if (
        type(sv["deadline"]) is not int
        or type(sv["i_index"]) is not int
        or type(sv["j_index"]) is not int
        or type(sv["ekubo_fee_u64"]) is not int
        or type(sv["ekubo_tick_spacing"]) is not int
        or sv["roundtrip_decode_exact_match"] is not True
    ):
        return False
    try:
        fee_u64, tick_spacing = decode_ekubo_pool_config(sv["ekubo_pool_config"])
        intent = EkuboWstethCurvePackedIntent(
            ekubo_pool_config=str(sv["ekubo_pool_config"]),
            curve_pool_address=str(sv["curve_pool_address"]),
            i_index=sv["i_index"],
            j_index=sv["j_index"],
            eth_flash_in_wei=int(sv["eth_flash_in_wei"], 10),
            min_wsteth_out_wei=int(sv["min_wsteth_out_wei"], 10),
            min_reth_out_wei=int(sv["min_reth_out_wei"], 10),
            reth_burn_wei=int(sv["reth_burn_wei"], 10),
            coinbase_bribe_wei=int(sv["coinbase_bribe_wei"], 10),
            deadline=sv["deadline"],
            min_profit_wei=int(sv["min_profit_wei"], 10),
        )
        encoded = encode_packed_ekubo_wsteth_curve_calldata(intent)
        decoded = decode_packed_ekubo_wsteth_curve_calldata(encoded)
        metrics = compute_calldata_gas_metrics(encoded)
    except ValueError, TypeError, RuntimeError:
        return False

    if decoded != intent:
        return False
    if sv["ekubo_pool_config"] != intent.ekubo_pool_config:
        return False
    if sv["curve_pool_address"] != intent.curve_pool_address:
        return False
    if sv["ekubo_fee_u64"] != fee_u64 or sv["ekubo_tick_spacing"] != tick_spacing:
        return False
    if (
        type(sv["encoded_calldata_hex"]) is not str
        or _HEX_EVEN_LOWER_RE.fullmatch(sv["encoded_calldata_hex"]) is None
        or sv["encoded_calldata_hex"] != metrics["encoded_calldata_hex"]
        or sv["encoded_calldata_sha256"] != metrics["encoded_calldata_sha256"]
    ):
        return False
    for int_key in (
        "calldata_bytes",
        "calldata_zero_bytes",
        "calldata_non_zero_bytes",
        "eip2028_calldata_gas",
        "eip7623_calldata_tokens",
        "eip7623_calldata_floor_gas",
        "eip7623_tx_gas_floor",
    ):
        if type(sv[int_key]) is not int or sv[int_key] != metrics[int_key]:
            return False
    return True


def _verify_codec_section(codec: object) -> bool:
    if not isinstance(codec, Mapping) or set(codec) != _CODEC_KEYS:
        return False
    if (
        codec["mode_name"] != CURVE_ADAPTER_MODE_NAME
        or codec["function_signature"] != ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SIGNATURE
        or codec["selector_hex"] != ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR_HEX
        or codec["selector_non_collision_verified"] is not True
        or type(codec["checked_existing_selector_count"]) is not int
        or codec["checked_existing_selector_count"] < len(EXISTING_EXECUTOR_AND_PBS_SELECTORS)
        or codec["pinned_curve_pool_address"] != PINNED_CURVE_POOL_ADDRESS
        or codec["curve_exchange_signature"] != CURVE_EXCHANGE_UINT256_SIGNATURE
        or codec["curve_exchange_selector_hex"] != CURVE_EXCHANGE_UINT256_SELECTOR_HEX
        or type(codec["pinned_i_index"]) is not int
        or codec["pinned_i_index"] != PINNED_CURVE_I_INDEX
        or type(codec["pinned_j_index"]) is not int
        or codec["pinned_j_index"] != PINNED_CURVE_J_INDEX
        or codec["pinned_input_token_address"] != PINNED_INPUT_TOKEN_ADDRESS
        or codec["pinned_output_token_address"] != PINNED_OUTPUT_TOKEN_ADDRESS
        or type(codec["packed_calldata_bytes"]) is not int
        or codec["packed_calldata_bytes"] != ATOMIC_EKUBO_WSTETH_CURVE_PACKED_CALLDATA_BYTES
        or type(codec["standard_abi_calldata_bytes"]) is not int
        or codec["standard_abi_calldata_bytes"] != STANDARD_ABI_EKUBO_WSTETH_CURVE_CALLDATA_BYTES
        or type(codec["calldata_bytes_saved_vs_standard_abi"]) is not int
        or codec["calldata_bytes_saved_vs_standard_abi"] != CALLDATA_BYTES_SAVED_VS_STANDARD_ABI
        or type(codec["ekubo_direct_packed_reference_bytes"]) is not int
        or codec["ekubo_direct_packed_reference_bytes"] != ATOMIC_EKUBO_PACKED_CALLDATA_BYTES
        or type(codec["wsteth_two_hop_packed_reference_bytes"]) is not int
        or codec["wsteth_two_hop_packed_reference_bytes"]
        != ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES
    ):
        return False
    if ATOMIC_EKUBO_WSTETH_CURVE_PACKED_SELECTOR_HEX in EXISTING_EXECUTOR_AND_PBS_SELECTORS:
        return False
    layout = codec["field_layout"]
    if not isinstance(layout, list) or layout != _canonical_field_layout_dicts():
        return False
    return _verify_sample_vector_section(codec["sample_vector"])


def _verify_budget_section(budget: object, *, runtime_len: int, creation_len: int) -> bool:
    if not isinstance(budget, Mapping) or set(budget) != _BUDGET_KEYS:
        return False
    comp_sum = 0
    for key in _BUDGET_COMPONENT_KEYS:
        val = budget[key]
        if type(val) is not int or val < 1 or val > MAX_CURVE_ADAPTER_BUDGET_BYTES:
            return False
        comp_sum += val
    if (
        type(budget["max_adapter_budget_bytes"]) is not int
        or budget["max_adapter_budget_bytes"] != MAX_CURVE_ADAPTER_BUDGET_BYTES
        or type(budget["estimated_curve_adapter_bytes"]) is not int
        or budget["estimated_curve_adapter_bytes"] != comp_sum
        or comp_sum > MAX_CURVE_ADAPTER_BUDGET_BYTES
    ):
        return False
    floor = budget["safe_margin_floor_bytes"]
    if type(floor) is not int or not (0 <= floor <= EIP170_LIMIT_BYTES):
        return False
    exp_proj_rt = runtime_len + comp_sum
    exp_proj_margin = EIP170_LIMIT_BYTES - exp_proj_rt
    exp_surplus = exp_proj_margin - floor
    exp_fits = exp_proj_margin >= floor
    exp_proj_cr = creation_len + comp_sum
    exp_proj_3860_margin = EIP3860_INITCODE_LIMIT_BYTES - exp_proj_cr
    exp_fits_3860 = exp_proj_cr <= EIP3860_INITCODE_LIMIT_BYTES
    return (
        type(budget["projected_runtime_bytes"]) is int
        and budget["projected_runtime_bytes"] == exp_proj_rt
        and type(budget["projected_remaining_margin_bytes"]) is int
        and budget["projected_remaining_margin_bytes"] == exp_proj_margin
        and type(budget["margin_surplus_over_floor_bytes"]) is int
        and budget["margin_surplus_over_floor_bytes"] == exp_surplus
        and type(budget["fits_within_eip170_safely"]) is bool
        and budget["fits_within_eip170_safely"] is exp_fits
        and type(budget["projected_creation_bytes"]) is int
        and budget["projected_creation_bytes"] == exp_proj_cr
        and type(budget["projected_remaining_eip3860_margin_bytes"]) is int
        and budget["projected_remaining_eip3860_margin_bytes"] == exp_proj_3860_margin
        and type(budget["fits_within_eip3860"]) is bool
        and budget["fits_within_eip3860"] is exp_fits_3860
    )


def _verify_monitor_gate_section(mg: object) -> bool:
    if not isinstance(mg, Mapping) or set(mg) != _MONITOR_GATE_KEYS:
        return False
    if (
        type(mg["monitor_provided"]) is not bool
        or type(mg["monitor_verified"]) is not bool
        or type(mg["required_same_block_sample_count"]) is not int
        or mg["required_same_block_sample_count"] != MIN_MONITOR_SAME_BLOCK_SAMPLES
    ):
        return False
    if mg["monitor_provided"] is False:
        if mg["monitor_verified"] is not False:
            return False
        for opt_key in (
            "monitor_report_sha256",
            "monitor_binding_sha256",
            "monitor_capture_mode",
            "sample_count",
            "same_block_sample_count",
            "first_block_number",
            "last_block_number",
            "rolling_architecture_recommendation",
            "same_block_monolithic_curve_only_rate_bps",
            "same_block_companion_verdict_rate_bps",
            "same_block_ekubo_hit_tick_cap_rate_bps",
        ):
            if mg[opt_key] is not None:
                return False
        return True

    if mg["monitor_verified"] is not True:
        return False
    if (
        not _is_sha256(mg["monitor_report_sha256"])
        or not _is_sha256(mg["monitor_binding_sha256"])
        or mg["monitor_capture_mode"] not in VALID_MONITOR_CAPTURE_MODES
        or mg["rolling_architecture_recommendation"] not in VALID_ROLLING_RECOMMENDATIONS
    ):
        return False
    sc = mg["sample_count"]
    sb = mg["same_block_sample_count"]
    fb = mg["first_block_number"]
    lb = mg["last_block_number"]
    if (
        type(sc) is not int
        or sc < 1
        or type(sb) is not int
        or not (0 <= sb <= sc)
        or type(fb) is not int
        or fb < 1
        or type(lb) is not int
        or lb < fb
    ):
        return False
    for bps_key in (
        "same_block_monolithic_curve_only_rate_bps",
        "same_block_companion_verdict_rate_bps",
        "same_block_ekubo_hit_tick_cap_rate_bps",
    ):
        val = mg[bps_key]
        if type(val) is not int or not (0 <= val <= BPS_SCALE):
            return False
    return True


def verify_reth_curve_adapter_eip170_audit_report(report: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-curve-adapter-eip170-audit.v1`` reports."""
    if not isinstance(report, Mapping):
        return False
    if _contains_float(report) or _has_unlocked_nested_authority(report):
        return False
    if set(report) != _REPORT_KEYS:
        return False
    if (
        report["schema"] != RETH_CURVE_ADAPTER_EIP170_AUDIT_SCHEMA
        or report["disclaimer"] != DISCLAIMER
        or type(report["rpc_requests_used"]) is not int
        or report["rpc_requests_used"] != 0
        or type(report["rpc_cost_usd_micros"]) is not int
        or report["rpc_cost_usd_micros"] != 0
        or report["contract_modified"] is not False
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
    expected_sha = sha256_hex(
        canonical_json({k: v for k, v in report.items() if k != "report_sha256"})
    )
    if report["report_sha256"] != expected_sha:
        return False

    bm = report["bytecode_measurement"]
    if not _verify_bytecode_measurement_section(bm):
        return False

    codec = report["packed_calldata_codec"]
    if not _verify_codec_section(codec):
        return False

    budget = report["eip170_bytecode_budget"]
    if not _verify_budget_section(
        budget,
        runtime_len=int(bm["runtime_bytecode_bytes"]),
        creation_len=int(bm["creation_bytecode_bytes"]),
    ):
        return False

    mg = report["monitor_gate"]
    if not _verify_monitor_gate_section(mg):
        return False

    expected_readiness = _compute_readiness_decision(
        fits_within_eip170_safely=bool(budget["fits_within_eip170_safely"]),
        monitor_provided=bool(mg["monitor_provided"]),
        same_block_sample_count=(
            None if mg["same_block_sample_count"] is None else int(mg["same_block_sample_count"])
        ),
        rolling_recommendation=(
            None
            if mg["rolling_architecture_recommendation"] is None
            else str(mg["rolling_architecture_recommendation"])
        ),
    )
    rd = report["readiness_decision"]
    if (
        not isinstance(rd, Mapping)
        or set(rd) != _READINESS_DECISION_KEYS
        or dict(rd) != expected_readiness
        or rd["contract_prototype_readiness"] not in VALID_CONTRACT_PROTOTYPE_READINESS
        or rd["readiness_reason"] not in VALID_READINESS_REASONS
        or type(rd["rpc_cost_usd_micros"]) is not int
    ):
        return False
    for bool_key in (
        "fits_within_eip170_safely",
        "monitor_meets_sample_floor",
        "monitor_recommends_monolithic_curve_only",
        "monitor_recommends_companion_tx3",
        "contract_modified",
        "shadow_only",
        "observation_only",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        if type(rd[bool_key]) is not bool:
            return False

    safety = report["safety_invariants"]
    if not isinstance(safety, Mapping) or set(safety) != _SAFETY_INVARIANTS_KEYS:
        return False
    for key in _SAFETY_INVARIANTS_KEYS:
        if safety[key] is not True:
            return False

    prov = report["provenance"]
    if not isinstance(prov, Mapping) or set(prov) != _PROVENANCE_KEYS:
        return False
    if (
        type(prov["chain_id"]) is not int
        or prov["chain_id"] != MAINNET_CHAIN_ID
        or prov["incumbent_contract_name"] != INCUMBENT_EXECUTOR_CONTRACT_NAME
        or prov["incumbent_contract_source_path"] != INCUMBENT_EXECUTOR_SOURCE_PATH
        or type(prov["artifact_source"]) is not str
        or not prov["artifact_source"]
        or not _is_opt_sha256(prov["artifact_file_sha256"])
        or type(prov["monitor_attached"]) is not bool
        or prov["monitor_attached"] is not bool(mg["monitor_provided"])
    ):
        return False
    if prov["monitor_attached"] is True:
        if (
            prov["monitor_schema"] != TRI_DEEP_FLUID_MONITOR_SCHEMA
            or prov["monitor_report_sha256"] != mg["monitor_report_sha256"]
            or prov["monitor_binding_sha256"] != mg["monitor_binding_sha256"]
            or not _is_opt_sha256(prov["monitor_file_sha256"])
        ):
            return False
    else:
        if (
            prov["monitor_schema"] is not None
            or prov["monitor_report_sha256"] is not None
            or prov["monitor_binding_sha256"] is not None
            or prov["monitor_file_sha256"] is not None
        ):
            return False

    expected_binding = _compute_audit_binding_sha256(
        runtime_bytecode_keccak256=str(bm["runtime_bytecode_keccak256"]),
        runtime_bytecode_sha256=str(bm["runtime_bytecode_sha256"]),
        creation_bytecode_sha256=str(bm["creation_bytecode_sha256"]),
        selector_hex=str(codec["selector_hex"]),
        packed_calldata_bytes=int(codec["packed_calldata_bytes"]),
        estimated_curve_adapter_bytes=int(budget["estimated_curve_adapter_bytes"]),
        projected_runtime_bytes=int(budget["projected_runtime_bytes"]),
        safe_margin_floor_bytes=int(budget["safe_margin_floor_bytes"]),
        monitor_report_sha256=mg["monitor_report_sha256"],
        contract_prototype_readiness=str(rd["contract_prototype_readiness"]),
    )
    return (
        type(prov["audit_binding_sha256"]) is str
        and prov["audit_binding_sha256"] == expected_binding
    )


# ---------------------------------------------------------------------------
# Zero-Float Pure-Integer Markdown Renderer
# ---------------------------------------------------------------------------


def _fmt_scaled_int(value: int, decimals: int, frac_digits: int) -> str:
    sign = "-" if value < 0 else ""
    mag = -value if value < 0 else value
    scale = 10**decimals
    whole = mag // scale
    rem = mag % scale
    if frac_digits == 0:
        return f"{sign}{whole:,}"
    drop = decimals - frac_digits
    frac = rem // (10**drop) if drop >= 0 else rem * (10 ** (-drop))
    return f"{sign}{whole:,}.{frac:0{frac_digits}d}"


def _fmt_pct_bps(bps: int) -> str:
    return f"{_fmt_scaled_int(bps, 2, 2)}% ({bps} bps)"


def render_reth_curve_adapter_eip170_audit_markdown(report: Mapping[str, Any]) -> str:
    """Render a verified ``oasis.reth-curve-adapter-eip170-audit.v1`` report as Markdown."""
    if not verify_reth_curve_adapter_eip170_audit_report(report):
        raise ValueError("cannot render Markdown for unverified Curve EIP-170 codec audit report")

    prov = report["provenance"]
    bm = report["bytecode_measurement"]
    codec = report["packed_calldata_codec"]
    sv = codec["sample_vector"]
    budget = report["eip170_bytecode_budget"]
    mg = report["monitor_gate"]
    rd = report["readiness_decision"]
    safety = report["safety_invariants"]
    layout: Sequence[Mapping[str, Any]] = codec["field_layout"]

    lines: list[str] = [
        (
            "# Pre-Contract EIP-170 Bytecode Audit & Packed Calldata Codec Spec "
            "(`curve_wsteth_reth_crypto`)"
        ),
        "",
        f"> **Non-Authority Notice**: {report['disclaimer']}",
        "",
        "## 1. Executive Verdict & Provenance",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Schema | `{report['schema']}` |",
        (
            f"| Incumbent Contract | `{prov['incumbent_contract_name']}` "
            f"(`{prov['incumbent_contract_source_path']}`) |"
        ),
        f"| Contract Modified | `{report['contract_modified']}` |",
        f"| Contract Prototype Readiness | **`{rd['contract_prototype_readiness']}`** |",
        f"| Readiness Reason | `{rd['readiness_reason']}` |",
        f"| Artifact Source | `{prov['artifact_source']}` |",
        (
            f"| RPC Requests / Cost | `{report['rpc_requests_used']}` / "
            f"`{report['rpc_cost_usd_micros']} USD micros` |"
        ),
        (
            f"| Locked Non-Authority Flags | "
            f"`shadow_only={report['shadow_only']}`, "
            f"`observation_only={report['observation_only']}`, "
            f"`execution_eligible={report['execution_eligible']}`, "
            f"`release_permitted={report['release_permitted']}`, "
            f"`promotion_evaluated={report['promotion_evaluated']}`, "
            f"`counts_toward_direct_5bps_gate={report['counts_toward_direct_5bps_gate']}` |"
        ),
        f"| Report SHA-256 | `{report['report_sha256']}` |",
        f"| Audit Binding SHA-256 | `{prov['audit_binding_sha256']}` |",
        "",
        "## 2. Live Compiled Bytecode Measurement (EIP-170 & EIP-3860)",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Runtime Bytecode Size | `{bm['runtime_bytecode_bytes']:,} B` |",
        f"| EIP-170 Runtime Limit | `{bm['eip170_limit_bytes']:,} B` |",
        f"| Remaining EIP-170 Margin | `{bm['remaining_eip170_margin_bytes']:,} B` |",
        f"| Within EIP-170 Limit | `{bm['within_eip170_limit']}` |",
        f"| Creation Bytecode Size | `{bm['creation_bytecode_bytes']:,} B` |",
        f"| EIP-3860 Initcode Limit | `{bm['eip3860_initcode_limit_bytes']:,} B` |",
        f"| Remaining EIP-3860 Margin | `{bm['remaining_eip3860_margin_bytes']:,} B` |",
        f"| Within EIP-3860 Limit | `{bm['within_eip3860_limit']}` |",
        f"| Runtime Bytecode Keccak-256 | `{bm['runtime_bytecode_keccak256']}` |",
        f"| Runtime Bytecode SHA-256 | `{bm['runtime_bytecode_sha256']}` |",
        f"| Creation Bytecode SHA-256 | `{bm['creation_bytecode_sha256']}` |",
        "",
        "## 3. Component-Level EIP-170 Bytecode Budget Projection",
        "",
        "| Component | Budget (Bytes) |",
        "| --- | ---: |",
        f"| `dispatch_and_decode_bytes` | `{budget['dispatch_and_decode_bytes']:,} B` |",
        f"| `ekubo_first_hop_reuse_bytes` | `{budget['ekubo_first_hop_reuse_bytes']:,} B` |",
        (
            f"| `curve_approve_and_exchange_bytes` | "
            f"`{budget['curve_approve_and_exchange_bytes']:,} B` |"
        ),
        (
            f"| `reth_delta_and_burn_reuse_bytes` | "
            f"`{budget['reth_delta_and_burn_reuse_bytes']:,} B` |"
        ),
        (
            f"| `profit_guard_and_bribe_reuse_bytes` | "
            f"`{budget['profit_guard_and_bribe_reuse_bytes']:,} B` |"
        ),
        f"| `revert_error_selectors_bytes` | `{budget['revert_error_selectors_bytes']:,} B` |",
        (
            f"| `compiler_optimizer_contingency_bytes` | "
            f"`{budget['compiler_optimizer_contingency_bytes']:,} B` |"
        ),
        (
            f"| **Total `estimated_curve_adapter_bytes` "
            f"(cap `{budget['max_adapter_budget_bytes']:,} B`)** | "
            f"**`{budget['estimated_curve_adapter_bytes']:,} B`** |"
        ),
        f"| Projected Runtime Bytecode | `{budget['projected_runtime_bytes']:,} B` |",
        (
            f"| Projected Remaining EIP-170 Margin | "
            f"`{budget['projected_remaining_margin_bytes']:,} B` |"
        ),
        f"| Safe Margin Floor | `{budget['safe_margin_floor_bytes']:,} B` |",
        f"| Surplus Over Safe Floor | `{budget['margin_surplus_over_floor_bytes']:,} B` |",
        f"| Fits Within EIP-170 Safely | **`{budget['fits_within_eip170_safely']}`** |",
        (
            f"| Projected Creation Bytecode (EIP-3860) | "
            f"`{budget['projected_creation_bytes']:,} B` "
            f"(fits: `{budget['fits_within_eip3860']}`) |"
        ),
        "",
        "## 4. Exact Zero-ABI-Overhead Packed Calldata Codec (`ekubo_wsteth_curve_2hop`)",
        "",
        f"- **Function Signature**: `{codec['function_signature']}`",
        (
            f"- **Unique 4-Byte Selector**: `{codec['selector_hex']}` "
            f"(non-collision verified across `{codec['checked_existing_selector_count']}` "
            "incumbent selectors)"
        ),
        (
            f"- **Pinned Curve Pool**: `{codec['pinned_curve_pool_address']}` "
            f"(`{codec['curve_exchange_signature']}` -> `{codec['curve_exchange_selector_hex']}`, "
            f"`i={codec['pinned_i_index']}` wstETH -> `j={codec['pinned_j_index']}` rETH)"
        ),
        (
            f"- **Wire Length**: `{codec['packed_calldata_bytes']} B` fixed "
            f"(saves `{codec['calldata_bytes_saved_vs_standard_abi']} B` vs "
            f"`{codec['standard_abi_calldata_bytes']} B` standard ABI; references: "
            f"`ekubo_direct={codec['ekubo_direct_packed_reference_bytes']} B`, "
            f"`wsteth_two_hop={codec['wsteth_two_hop_packed_reference_bytes']} B`)"
        ),
        "",
        "| Field | Offset | Size | Solidity Type | Constraint |",
        "| --- | ---: | ---: | --- | --- |",
    ]
    lines.extend(
        f"| `{item['name']}` | `{item['offset_bytes']}` | `{item['size_bytes']} B` | "
        f"`{item['solidity_type']}` | `{item['constraint']}` |"
        for item in layout
    )

    lines.extend(
        [
            "",
            "### Sample Vector Calldata Gas (EIP-2028 & EIP-7623)",
            "",
            "| Metric | Value |",
            "| --- | ---: |",
            (
                f"| Sample ETH Flash Input | "
                f"`{_fmt_scaled_int(int(sv['eth_flash_in_wei'], 10), 18, 6)} ETH` |"
            ),
            (
                f"| Encoded Calldata Length | `{sv['calldata_bytes']} B` "
                f"(round-trip verified: `{sv['roundtrip_decode_exact_match']}`) |"
            ),
            (
                f"| Zero / Non-Zero Bytes | `{sv['calldata_zero_bytes']}` / "
                f"`{sv['calldata_non_zero_bytes']}` |"
            ),
            f"| EIP-2028 Calldata Gas | `{sv['eip2028_calldata_gas']:,} gas` |",
            f"| EIP-7623 Calldata Tokens | `{sv['eip7623_calldata_tokens']:,} tokens` |",
            f"| EIP-7623 Calldata Gas Floor | `{sv['eip7623_calldata_floor_gas']:,} gas` |",
            (
                f"| EIP-7623 Transaction Gas Floor (`21,000 + floor`) | "
                f"`{sv['eip7623_tx_gas_floor']:,} gas` |"
            ),
            f"| Sample Calldata SHA-256 | `{sv['encoded_calldata_sha256']}` |",
            "",
            "## 5. Monitor-Gated Readiness Evidence",
            "",
        ]
    )

    if mg["monitor_provided"]:
        lines.extend(
            [
                "| Field | Value |",
                "| --- | --- |",
                f"| Monitor Report SHA-256 | `{mg['monitor_report_sha256']}` |",
                f"| Monitor Capture Mode | `{mg['monitor_capture_mode']}` |",
                (
                    f"| Samples (Total / Same-Block / Required) | "
                    f"`{mg['sample_count']}` / `{mg['same_block_sample_count']}` / "
                    f"`{mg['required_same_block_sample_count']}` |"
                ),
                (
                    f"| Block Window | `{mg['first_block_number']:,}` .. "
                    f"`{mg['last_block_number']:,}` |"
                ),
                f"| Rolling Recommendation | `{mg['rolling_architecture_recommendation']}` |",
                (
                    f"| Same-Block Monolithic Curve-Only Rate | "
                    f"{_fmt_pct_bps(int(mg['same_block_monolithic_curve_only_rate_bps']))} |"
                ),
                (
                    f"| Same-Block Companion-Tx3 Rate | "
                    f"{_fmt_pct_bps(int(mg['same_block_companion_verdict_rate_bps']))} |"
                ),
                (
                    f"| Same-Block Ekubo Tick-Cap Cliff Rate | "
                    f"{_fmt_pct_bps(int(mg['same_block_ekubo_hit_tick_cap_rate_bps']))} |"
                ),
            ]
        )
    else:
        lines.append(
            "- No Wave 65 rolling monitor JSON attached "
            f"(`monitor_provided=False`; readiness gated to "
            f"`{rd['contract_prototype_readiness']}`)."
        )

    lines.extend(
        [
            "",
            "## 6. Pre-Contract Safety-Invariant Checklist",
            "",
            "| Safety Invariant | Verified |",
            "| --- | --- |",
        ]
    )
    lines.extend(
        f"| `{inv_key}` | `{safety[inv_key]}` |" for inv_key in sorted(_SAFETY_INVARIANTS_KEYS)
    )

    return "\n".join(lines) + "\n"
